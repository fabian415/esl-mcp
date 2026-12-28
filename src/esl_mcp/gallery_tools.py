"""Upload pictures to an item group's Gallery: request_upload_images (changes nothing) -> user -> confirm_action.

What the server does (ESL-Server WebApp/.../rest/esl/ImageMgmt.uploadFiles):
- POST /esl/v1/images/files/{itemgroup}, multipart, every file in a part named 'files'.
- The item group must already have items (404 otherwise): upload the item data first.
- A file whose name is already in the gallery REPLACES that picture (labels and templates showing it
  change); here that needs replace=true and ESL_WRITE=update.
- Files over 2 MB are re-encoded as JPEG and shrunk to fit 3200x1800, keeping their file name.
- The file name is decoded as UTF-8, then URL-decoded: '%' and '+' in a name would be mangled, so such
  names are refused.
- The answer is 200 with {"result": false, "reason": "...these files cannot be uploaded: a, b"} when some
  files failed; the others were stored.
- Item data refers to a picture by its file name (an image field holds e.g. "alishan-1.jpg").
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image as PILImage
from PIL import UnidentifiedImageError
from pydantic import Field

from .client import EslError, item_data
from .deps import Deps
from .image_tools import allowed
from .items_tools import IMAGE_EXT
from .save_tools import register_confirm
from .tools import ALWAYS_LOAD, _ro

audit = logging.getLogger("esl_mcp.audit")

ACTION = "upload_images"
FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "BMP": "image/bmp"}   # what the Gallery page accepts
EXTS = {".jpg", ".jpeg", ".png", ".bmp"}
MAX_FILE_BYTES = 30 * 1024 * 1024
MAX_FILES = 500
SERVER_RESIZE_BYTES = 2 * 1024 * 1024
BATCH_BYTES = 16 * 1024 * 1024
BATCH_FILES = 20
BAD_NAME = re.compile(r"[\\/%+?#*:\"<>|\x00-\x1f]")
INSTRUCTION = ("Nothing was uploaded. Show the user this summary and ask. Call confirm_action with this "
               "confirm_token ONLY after the user explicitly agrees, in this conversation.")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def collect(paths: list[str], roots: list[str]) -> tuple[list[Path], list[str]]:
    """Files given directly, plus the image files (non-recursive) of folders given."""
    files: list[Path] = []
    errors: list[str] = []
    for raw in paths:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            errors.append(f"{raw}: path must be absolute (on the machine running esl-mcp)")
            continue
        p = p.resolve()
        if not allowed(p, roots):
            errors.append(f"{p}: outside the folders allowed by ESL_IMAGE_DIRS")
        elif p.is_dir():
            found = sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in EXTS)
            if not found:
                errors.append(f"{p}: no .jpg/.jpeg/.png/.bmp files in this folder")
            files.extend(found)
        elif p.is_file():
            files.append(p)
        else:
            errors.append(f"{p}: no such file or folder")
    return files, errors


def check_file(p: Path) -> tuple[bytes | None, dict, str | None]:
    """-> (bytes, facts, error)."""
    name = p.name
    if BAD_NAME.search(name):
        return None, {}, f"{name}: the server mangles '%', '+' and characters not allowed in file names; rename it"
    if len(name) > 200:
        return None, {}, f"{name[:40]}…: file name longer than 200 characters"
    if p.suffix.lower() not in EXTS:
        return None, {}, f"{name}: only .jpg, .jpeg, .png and .bmp files (what the Gallery page accepts)"
    size = p.stat().st_size
    if size > MAX_FILE_BYTES:
        return None, {}, f"{name}: {size / 1e6:.1f} MB, over the {MAX_FILE_BYTES // 2**20} MB limit"
    data = p.read_bytes()
    try:
        img = PILImage.open(p)
        img.load()
    except (UnidentifiedImageError, OSError) as ex:
        return None, {}, f"{name}: not a readable image ({ex})"
    fmt = (img.format or "").upper()
    if fmt not in FORMATS:
        return None, {}, f"{name}: the file is {fmt or 'unknown'}, not JPEG/PNG/BMP; convert it first"
    return data, {"name": name, "file": str(p), "bytes": len(data), "width": img.width, "height": img.height,
                  "mime": FORMATS[fmt]}, None


def _referenced(items: list[dict]) -> dict[str, list[str]]:
    """Picture file name -> codes of the items whose fields name it."""
    refs: dict[str, list[str]] = {}
    for it in items:
        for v in item_data(it).values():
            if isinstance(v, str) and IMAGE_EXT.search(v):
                refs.setdefault(v, []).append(str(it.get("code")))
    return refs


def register_gallery(mcp: FastMCP, deps: Deps) -> None:
    client = deps.client

    @mcp.tool(annotations=_ro("Prepare uploading pictures to the Gallery"), meta=ALWAYS_LOAD)
    async def request_upload_images(
        item_group: Annotated[str, Field(description="Item group (data source) whose Gallery gets the pictures. It must already have items.")],
        paths: Annotated[list[str], Field(description="Absolute paths of .jpg/.jpeg/.png/.bmp files, or of folders (their image files are taken, not sub-folders), on the machine running esl-mcp.")],
        replace: Annotated[bool, Field(description="Allow replacing pictures that already have the same file name in this Gallery (needs ESL_WRITE=update).")] = False,
    ) -> dict:
        """Prepare uploading picture files to an item group's Gallery (the pictures image fields refer to
        by file name, e.g. an item field Photo = "alishan-1.jpg"). Changes nothing: checks the files and
        returns a summary, which items refer to each picture, item pictures still missing, and a
        confirm_token. Upload with confirm_action(token) only after the user agrees. The file names are
        kept exactly; they must match the item data."""
        group = item_group.strip()
        files, errors = collect(paths, deps.settings.image_dirs)
        if len(files) > MAX_FILES:
            raise ToolError(f"{len(files)} files; upload at most {MAX_FILES} at a time")
        try:
            items = await client.items(group=group, limit=20000)
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        items = [i for i in items if i.get("name") == group] or items
        if not items:
            raise ToolError(f"item group {group!r} has no items; the server only takes pictures for an existing "
                            "group: upload the item data first (request_upload_items)")
        checked: list[dict] = []
        names: dict[str, str] = {}
        for p in files:
            data, facts, err = check_file(p)
            if err:
                errors.append(err)
                continue
            key = facts["name"].lower()
            if key in names:
                errors.append(f"{facts['name']}: given twice ({names[key]} and {p})")
                continue
            names[key] = str(p)
            facts["sha256"] = _sha(data)
            checked.append(facts)
        if errors:
            raise ToolError("nothing was prepared:\n- " + "\n- ".join(errors[:30]))
        if not checked:
            raise ToolError("no picture files to upload")
        try:
            gallery = set(await client.image_files(group))
        except EslError as ex:
            raise ToolError(f"cannot read the Gallery of {group!r}: {ex}") from ex
        existing = sorted(f["name"] for f in checked if f["name"] in gallery)
        if existing and not replace:
            raise ToolError(f"{len(existing)} picture(s) already in the Gallery of {group!r} would be replaced: "
                            f"{existing[:10]}. Rename them, or pass replace=true (needs ESL_WRITE=update) if the "
                            "user wants to replace them.")
        if existing and deps.settings.write_mode != "update":
            raise ToolError("replacing Gallery pictures needs ESL_WRITE=update")
        refs = _referenced(items)
        uploaded = {f["name"] for f in checked}
        warnings: list[str] = []
        not_used = sorted(uploaded - set(refs))
        if not_used:
            warnings.append(f"{len(not_used)} picture(s) are not named by any item of {group!r} (e.g. {not_used[0]}); "
                            "check the file names match the item data exactly (case included)")
        still_missing = sorted(set(refs) - uploaded - gallery)
        if still_missing:
            warnings.append(f"{len(still_missing)} picture(s) named by items are still not in the Gallery after this "
                            f"upload (e.g. {still_missing[0]}, item {refs[still_missing[0]][0]})")
        big = [f["name"] for f in checked if f["bytes"] > SERVER_RESIZE_BYTES]
        if big:
            warnings.append(f"{len(big)} file(s) over 2 MB will be re-encoded by the server as JPEG and shrunk to fit "
                            f"3200x1800 (names kept): {big[:5]}")
        total = sum(f["bytes"] for f in checked)
        summary = {
            "action": "Replace and add Gallery pictures" if existing else "Add pictures to the Gallery",
            "item_group": group, "files": len(checked), "total_mb": round(total / 2**20, 2),
            "names": [f"{f['name']} ({f['width']}x{f['height']}, {f['bytes'] // 1024} KB)" for f in checked][:30]
                     + (["…"] if len(checked) > 30 else []),
            "replaces": existing, "already_in_gallery": len(gallery),
            "named_by_items": sum(1 for n in uploaded if n in refs),
        }
        token = deps.confirm.issue(ACTION, {"group": group, "files": checked, "replace": bool(existing),
                                            "replace_allowed": replace}, summary)
        audit.info("image upload requested group=%r files=%d", group, len(checked))
        return {"confirm_token": token, "expires_in_sec": deps.confirm.ttl_sec, "summary": summary,
                "warnings": warnings, "instruction": INSTRUCTION}

    deps.actions[ACTION] = execute_upload_images
    register_confirm(mcp, deps)


async def execute_upload_images(deps: Deps, pending) -> list:
    client, p = deps.client, pending.params
    group = p["group"]
    batch: list[tuple[str, bytes, str]] = []
    payload: list[list[tuple[str, bytes, str]]] = []
    size = 0
    for f in p["files"]:
        path = Path(f["file"])
        data = path.read_bytes() if path.is_file() else None
        if data is None or _sha(data) != f["sha256"]:
            raise ToolError(f"{f['name']} changed or disappeared since the request; nothing was uploaded. "
                            "Call request_upload_images again.")
        if batch and (len(batch) >= BATCH_FILES or size + len(data) > BATCH_BYTES):
            payload.append(batch)
            batch, size = [], 0
        batch.append((f["name"], data, f["mime"]))
        size += len(data)
    if batch:
        payload.append(batch)
    gallery = set(await client.image_files(group))
    clash = sorted(f["name"] for f in p["files"] if f["name"] in gallery)
    if clash and not p["replace_allowed"]:
        raise ToolError(f"{clash[:10]} were added to the Gallery in the meantime; nothing was uploaded. "
                        "Call request_upload_images again.")
    failed: list[str] = []
    errors: list[str] = []
    done = 0
    for part in payload:
        try:
            res = await client.upload_images(group, part)
        except EslError as ex:
            errors.append(str(ex))
            failed.extend(n for n, _, _ in part)
            continue
        if isinstance(res, dict) and res.get("result") is False:
            reason = str(res.get("reason") or "")
            bad = [n for n, _, _ in part if n in reason] or [n for n, _, _ in part]
            failed.extend(bad)
            errors.append(reason)
        done += 1
    after = set(await client.image_files(group))
    names = [f["name"] for f in p["files"]]
    present = [n for n in names if n in after]
    missing = [n for n in names if n not in after]
    audit.info("images uploaded group=%r present=%d missing=%d", group, len(present), len(missing))
    result: dict[str, Any] = {"action": pending.summary.get("action"), "item_group": group,
                              "uploaded": len(present), "missing_after_upload": missing,
                              "requests": len(payload)}
    if errors:
        result["server_errors"] = errors[:5]
    if missing and not present:
        raise ToolError(f"the server did not take the pictures: {'; '.join(errors[:3]) or 'not in the Gallery afterwards'}")
    result["next"] = ("The pictures are in the Gallery: image fields that name them now show them in "
                      "render_preview and the server's preview." if not missing else
                      "Some pictures are missing: see missing_after_upload and server_errors; retry those files.")
    return [result]
