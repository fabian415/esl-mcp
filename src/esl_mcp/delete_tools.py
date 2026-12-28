"""Delete templates and item data, always in two steps: request_delete_* (changes nothing) -> user -> confirm_action.

Only registered with ESL_DELETE=on (and ESL_WRITE not off).

What the server does (ESL-Server WebApp/.../rest/esl/TemplateMgmt.deleteTemplate, ItemMgmt.deleteItems):
- DELETE /esl/v1/templates/{tid}: removes the database row, then the file in the FTP storage
  (/home/ftp/templates/{itemgroup}); an FTP failure answers an error although the row is gone.
- DELETE /esl/v1/items {"items": [{"iid": ..}, ...]}: removes the items in ONE transaction (all or none).
- Only the owner, or an account with a higher role than the owner, may delete.
- Nothing protects labels: tags keep the tid / iid of what they show (no foreign keys), so a label whose
  template or item is deleted can no longer be drawn. These tools refuse that unless allow_in_use.
- DELETE /esl/v1/images/files {"itemgroup": g, "files": [names]} (ImageMgmt.deleteFiles): deletes each
  file from FTP and the local cache, ignores names it does not have and ALWAYS answers result: true, so
  the Gallery is read back afterwards. It checks no permission. Names are URL-decoded: 'a+b.png' would
  delete 'a b.png', so names with '%' or '+' are refused. Item data names pictures by file name.
- DELETE /esl/v1/fonts/{fid} (FontMgmt.deleteFont): refuses embedded fonts, removes the database row,
  tells the workers to drop the font, then deletes the FTP copy (503 when FTP fails, although the font is
  gone). Its file stays in the server's local font folder. A template that names a deleted font is drawn
  with Noto Sans TC instead (ImageFont.getFontByName). The built-in fonts (Noto Sans TC, Noto Serif TC,
  Open Sans; ImageItem uses them by name) are never deleted by this tool, whatever the server says.
- There is no undo on the server. Before deleting, a JSON backup is written to <ESL_CACHE_DIR>/deleted/:
  a template backup is the template JSON (import it in the template editor); an item backup lists the
  items' code, location and fields.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field

from .client import EslError, item_data
from .fonts import DEFAULT_FONT, parse_font_family
from .deps import Deps
from .render import png_bytes
from .save_tools import register_confirm
from .tools import ALWAYS_LOAD, _ro, resolve_template, server_preview

audit = logging.getLogger("esl_mcp.audit")

DELETE_TEMPLATE = "delete_template"
DELETE_ITEMS = "delete_items"
DELETE_IMAGES = "delete_images"
DELETE_FONT = "delete_font"
# The fonts the server ships with; ImageItem looks some of them up by name. Never deleted.
BUILTIN_FONTS = {DEFAULT_FONT, "Noto Serif TC", "Open Sans"}
MAX_GROUP_ITEMS = 20000
INSTRUCTION = ("Nothing was deleted. Show the user this summary (and the preview) and say plainly that the "
               "server cannot undo it. Call confirm_action with this confirm_token ONLY after the user "
               "explicitly agrees to delete exactly this, in this conversation.")


def _hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _safe(name: str) -> str:
    return re.sub(r"[^\w.-]+", "_", name, flags=re.UNICODE)[:60] or "unnamed"


def backup_dir(deps: Deps) -> Path:
    d = Path(deps.settings.cache_dir or ".") / "deleted"
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_backup(deps: Deps, kind: str, name: str, data: Any) -> str:
    base = backup_dir(deps) / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{kind}-{_safe(name)}"
    path, n = base.with_suffix(".json"), 1
    while path.exists():
        n += 1
        path = base.with_name(f"{base.name}-{n}.json")
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return str(path)


def _labels(tags: list[dict], *, tid: int | None = None, codes: set[str] | None = None) -> list[str]:
    out = []
    for t in tags:
        if tid is not None and str((t.get("template") or {}).get("tid")) == str(tid):
            out.append(str(t.get("name") or t.get("did")))
        elif codes is not None and str((t.get("item") or {}).get("code")) in codes:
            out.append(str(t.get("name") or t.get("did")))
    return out


def _in_use_error(what: str, labels: list[str], fix: str) -> ToolError:
    shown = ", ".join(labels[:10]) + (f" … (+{len(labels) - 10})" if len(labels) > 10 else "")
    return ToolError(f"{what} is used by {len(labels)} label(s): {shown}. A label whose {fix} is deleted can "
                     "no longer be drawn. Reassign those labels first, or pass allow_in_use=true if the user "
                     "accepts that.")


def protected_font(meta: dict) -> str | None:
    """Why a font must not be deleted, or None."""
    name = str(meta.get("name") or "")
    if name.lower() in {b.lower() for b in BUILTIN_FONTS}:
        return f"{name!r} is one of the server's built-in fonts"
    if "embedded" not in meta:
        return f"the server does not say whether {name!r} is a built-in font"
    if meta.get("embedded") not in (False, "false", 0):
        return f"{name!r} is a built-in (embedded) font of the server"
    return None


async def _find_font(client, font: str) -> dict:
    fonts = await client.fonts(refresh=True)
    key = str(font).strip()
    hit = [f for f in fonts if str(f.get("fid")) == key] or [f for f in fonts if f.get("name") == key] \
        or [f for f in fonts if str(f.get("name", "")).lower() == key.lower()]
    if not hit:
        raise ToolError(f"no font {font!r} on the server; installed: {[f.get('name') for f in fonts]}")
    return hit[0]


async def _font_users(client, name: str) -> dict[str, int]:
    """Template name -> number of its elements whose fontfamily names this font."""
    users: dict[str, int] = {}
    for t in await client.templates_simple():
        try:
            content = (await client.template(int(t["tid"]))).get("content") or {}
        except EslError:
            continue
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                continue
        n = sum(1 for it in content.get("items") or []
                if it.get("fontfamily") and name in parse_font_family(it.get("fontfamily")).names())
        if n:
            users[str(t.get("name"))] = n
    return users


def register_delete(mcp: FastMCP, deps: Deps) -> None:
    client = deps.client

    @mcp.tool(annotations=_ro("Prepare deleting a template"), meta=ALWAYS_LOAD)
    async def request_delete_template(
        template: Annotated[str, Field(description="Template id (tid) or exact name, see list_templates.")],
        allow_in_use: Annotated[bool, Field(description="Allow deleting a template that labels still show (they can no longer be drawn). Only when the user accepts that.")] = False,
    ) -> list:
        """Prepare deleting a saved template. Changes nothing: returns what would be deleted (with the
        server's preview of it), the labels that use it, and a confirm_token. Delete with
        confirm_action(token) only after the user explicitly agrees. The server cannot undo a delete; a
        JSON backup is kept locally. Check names carefully: 'Menu' and 'Menu-v2' are different templates."""
        rec = await resolve_template(deps, template)
        tid, name, content = int(rec["tid"]), rec.get("name") or "", rec.get("content") or {}
        try:
            tags = await client.tags()
        except EslError as ex:
            raise ToolError(f"cannot check which labels use template {name!r}: {ex}") from ex
        labels = _labels(tags, tid=tid)
        warnings: list[str] = []
        if labels and not allow_in_use:
            raise _in_use_error(f"Template {name!r} (tid {tid})", labels, "template")
        if labels:
            warnings.append(f"{len(labels)} label(s) show this template and can no longer be drawn after the delete: "
                            + ", ".join(labels[:10]))
        others = [t for t in await client.templates_simple() if t.get("name") != name]
        similar = [t["name"] for t in others if name.lower() in str(t.get("name", "")).lower()
                   or str(t.get("name", "")).lower() in name.lower()]
        panel = (await client.panel_types()).get(content.get("value") or "")
        summary = {
            "action": "Delete a template (the server cannot undo this)",
            "tid": tid, "name": name, "owner": rec.get("owner"),
            "panel": (panel.get("display_name") or panel.get("type")) if panel else content.get("value"),
            "item_group": content.get("itemGroup"), "elements": len(content.get("items") or []),
            "labels_using": labels, "similar_names_kept": similar[:10],
            "backup": f"the template JSON is written to {backup_dir(deps)} before deleting",
        }
        token = deps.confirm.issue(DELETE_TEMPLATE, {"tid": tid, "name": name, "hash": _hash(content),
                                                     "allow_in_use": allow_in_use}, summary)
        audit.info("template delete requested tid=%s name=%r", tid, name)
        out: dict[str, Any] = {"confirm_token": token, "expires_in_sec": deps.confirm.ttl_sec, "summary": summary,
                               "warnings": warnings, "instruction": INSTRUCTION}
        result: list = [out]
        try:
            img, _ = await server_preview(client, name, content)
            result.append(Image(data=png_bytes(img), format="png"))
        except Exception:  # noqa: BLE001 - the preview only helps the user recognise it
            out["preview"] = "the server could not draw this template"
        return result

    @mcp.tool(annotations=_ro("Prepare deleting item data"), meta=ALWAYS_LOAD)
    async def request_delete_items(
        item_group: Annotated[str, Field(description="Item group (data source) name, see list_item_groups.")],
        codes: Annotated[list[str] | None, Field(description="Item codes to delete. Omit to delete the WHOLE group.")] = None,
        allow_in_use: Annotated[bool, Field(description="Allow deleting items that labels still show (they can no longer be drawn). Only when the user accepts that.")] = False,
    ) -> dict:
        """Prepare deleting item data: some items of a group (codes) or the whole group (codes omitted;
        an item group exists only through its items). Changes nothing: returns what would be deleted, the
        labels showing those items, the templates bound to the group, and a confirm_token. Delete with
        confirm_action(token) only after the user explicitly agrees. The server cannot undo it; a JSON
        backup is kept locally."""
        group = item_group.strip()
        try:
            items = await client.items(group=group, limit=MAX_GROUP_ITEMS)
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        items = [i for i in items if i.get("name") == group] or items
        if not items:
            raise ToolError(f"item group {group!r} has no items; see list_item_groups")
        whole = codes is None
        if whole:
            chosen = items
        else:
            want = [str(c) for c in codes]
            if not want:
                raise ToolError("codes is empty: give the item codes to delete, or omit codes to delete the whole group")
            by_code = {str(i.get("code")): i for i in items}
            missing = [c for c in want if c not in by_code]
            if missing:
                raise ToolError(f"item code(s) {missing[:10]} are not in group {group!r}")
            chosen = [by_code[c] for c in dict.fromkeys(want)]
            whole = len(chosen) == len(items)
        chosen_codes = {str(i.get("code")) for i in chosen}
        try:
            tags = await client.tags()
        except EslError as ex:
            raise ToolError(f"cannot check which labels show these items: {ex}") from ex
        labels = _labels(tags, codes=chosen_codes)
        warnings: list[str] = []
        if labels and not allow_in_use:
            raise _in_use_error(f"{'Group' if whole else 'These items of'} {group!r}", labels, "item")
        if labels:
            warnings.append(f"{len(labels)} label(s) show these items and can no longer be drawn: " + ", ".join(labels[:10]))
        templates = [t["name"] for t in await client.templates_simple() if t.get("itemgroup") == group]
        if whole and templates:
            warnings.append(f"template(s) {templates[:10]} are bound to {group!r}; with no items left they have no "
                            "data to preview or show (delete or rebind them as needed)")
        summary = {
            "action": ("Delete the WHOLE item group" if whole else "Delete items") + " (the server cannot undo this)",
            "item_group": group, "items_to_delete": len(chosen), "items_in_group": len(items),
            "codes": sorted(chosen_codes)[:20] + (["…"] if len(chosen_codes) > 20 else []),
            "labels_using": labels, "templates_bound_to_group": templates,
            "backup": f"the items are written to {backup_dir(deps)} before deleting",
        }
        token = deps.confirm.issue(DELETE_ITEMS, {
            "group": group, "iids": [i.get("iid") for i in chosen], "codes": sorted(chosen_codes),
            "hash": _hash(sorted((str(i.get("code")), str(i.get("content"))) for i in chosen)),
            "allow_in_use": allow_in_use, "whole": whole,
        }, summary)
        audit.info("items delete requested group=%r count=%d", group, len(chosen))
        return {"confirm_token": token, "expires_in_sec": deps.confirm.ttl_sec, "summary": summary,
                "warnings": warnings, "instruction": INSTRUCTION}

    @mcp.tool(annotations=_ro("Prepare deleting Gallery pictures"), meta=ALWAYS_LOAD)
    async def request_delete_images(
        item_group: Annotated[str, Field(description="Item group (data source) whose Gallery holds the pictures.")],
        files: Annotated[list[str] | None, Field(description="File names to delete, exactly as the Gallery lists them. Omit to delete EVERY picture of this Gallery.")] = None,
        allow_in_use: Annotated[bool, Field(description="Allow deleting pictures that item data still names (those items then show no picture). Only when the user accepts that.")] = False,
    ) -> dict:
        """Prepare deleting pictures from an item group's Gallery. Changes nothing: returns the pictures that
        would be deleted, the items (and labels) that still name them, and a confirm_token. Delete with
        confirm_action(token) only after the user explicitly agrees. The server cannot undo it; the
        pictures are downloaded to a local backup folder first."""
        group = item_group.strip()
        try:
            gallery = await client.image_files(group)
        except EslError as ex:
            raise ToolError(f"cannot read the Gallery of {group!r}: {ex}") from ex
        if not gallery:
            raise ToolError(f"the Gallery of {group!r} has no pictures")
        if files is None:
            chosen = list(gallery)
        else:
            if not files:
                raise ToolError("files is empty: give the file names to delete, or omit files to delete every picture")
            missing = [f for f in files if f not in gallery]
            if missing:
                hint = [g for g in gallery if g.lower() in {m.lower() for m in missing}]
                raise ToolError(f"not in the Gallery of {group!r}: {missing[:10]}"
                                + (f" (names are case-sensitive; the Gallery has {hint[:5]})" if hint else ""))
            chosen = list(dict.fromkeys(files))
        mangled = [f for f in chosen if "%" in f or "+" in f]
        if mangled:
            raise ToolError(f"{mangled[:5]}: the server URL-decodes names, so deleting a name with '%' or '+' would "
                            "delete a different file (e.g. 'a+b.png' -> 'a b.png'). Delete these on the Gallery page "
                            "after checking, or leave them.")
        refs = await _picture_refs(client, group, set(chosen))
        users = sorted({c for codes in refs.values() for c in codes})
        warnings: list[str] = []
        labels: list[str] = []
        if users:
            try:
                labels = _labels(await client.tags(), codes=set(users))
            except EslError:
                labels = []
            if not allow_in_use:
                example = next(iter(refs))
                raise ToolError(f"{len(refs)} of these picture(s) are still named by {len(users)} item(s) of {group!r} "
                                f"(e.g. {example} by item {refs[example][0]}); those items would show no picture"
                                + (f", on {len(labels)} label(s)" if labels else "")
                                + ". Change or delete those items first, or pass allow_in_use=true if the user accepts that.")
            warnings.append(f"{len(users)} item(s) still name these pictures and will show none"
                            + (f"; {len(labels)} label(s) show those items" if labels else ""))
        whole = len(chosen) == len(gallery)
        summary = {
            "action": ("Delete EVERY picture of the Gallery" if whole else "Delete Gallery pictures")
                      + " (the server cannot undo this)",
            "item_group": group, "files_to_delete": len(chosen), "files_in_gallery": len(gallery),
            "names": chosen[:30] + (["…"] if len(chosen) > 30 else []),
            "named_by_items": {k: v[:5] for k, v in list(refs.items())[:10]}, "labels_affected": labels[:20],
            "backup": f"the pictures are downloaded to {backup_dir(deps)} before deleting",
        }
        token = deps.confirm.issue(DELETE_IMAGES, {"group": group, "files": chosen, "allow_in_use": allow_in_use},
                                   summary)
        audit.info("image delete requested group=%r files=%d", group, len(chosen))
        return {"confirm_token": token, "expires_in_sec": deps.confirm.ttl_sec, "summary": summary,
                "warnings": warnings, "instruction": INSTRUCTION}

    @mcp.tool(annotations=_ro("Prepare deleting a font"), meta=ALWAYS_LOAD)
    async def request_delete_font(
        font: Annotated[str, Field(description="Font id (fid) or exact name, see list_fonts.")],
        allow_in_use: Annotated[bool, Field(description="Allow deleting a font that templates still name (that text is then drawn in Noto Sans TC). Only when the user accepts that.")] = False,
    ) -> dict:
        """Prepare deleting an installed font (e.g. one added with request_install_google_font). Changes
        nothing: returns the font, the templates that still use it and a confirm_token. Delete with
        confirm_action(token) only after the user explicitly agrees. The server's built-in fonts (Noto Sans
        TC, Noto Serif TC, Open Sans, and any font the server marks embedded) are never deleted. The font
        file is downloaded to a local backup first."""
        meta = await _find_font(client, font)
        name = str(meta.get("name"))
        why = protected_font(meta)
        if why:
            raise ToolError(f"{why}: it cannot be deleted. Only fonts added later (embedded: false) can.")
        users = await _font_users(client, name)
        labels: list[str] = []
        if users:
            tids = {str(t.get("tid")) for t in await client.templates_simple() if str(t.get("name")) in users}
            try:
                labels = [str(t.get("name") or t.get("did")) for t in await client.tags()
                          if str((t.get("template") or {}).get("tid")) in tids]
            except EslError:
                labels = []
            if not allow_in_use:
                shown = ", ".join(f"{k} ({v} element(s))" for k, v in list(users.items())[:10])
                raise ToolError(f"font {name!r} is used by {len(users)} template(s): {shown}"
                                + (f", shown on {len(labels)} label(s)" if labels else "")
                                + ". After the delete that text is drawn in Noto Sans TC. Change those templates "
                                "first, or pass allow_in_use=true if the user accepts that.")
        warnings = ([f"{len(users)} template(s) name this font; their text will be drawn in Noto Sans TC"
                     + (f" (on {len(labels)} label(s))" if labels else "")] if users else [])
        summary = {
            "action": "Delete an installed font (the server cannot undo this)",
            "fid": meta.get("fid"), "name": name, "file": meta.get("filename"),
            "description": meta.get("description"), "templates_using": users, "labels_affected": labels[:20],
            "built_in_fonts_kept": sorted(BUILTIN_FONTS),
            "backup": f"the font file is downloaded to {backup_dir(deps)} before deleting",
        }
        token = deps.confirm.issue(DELETE_FONT, {"fid": meta.get("fid"), "name": name,
                                                 "filename": meta.get("filename"), "allow_in_use": allow_in_use},
                                   summary)
        audit.info("font delete requested fid=%s name=%r", meta.get("fid"), name)
        return {"confirm_token": token, "expires_in_sec": deps.confirm.ttl_sec, "summary": summary,
                "warnings": warnings, "instruction": INSTRUCTION}

    deps.actions[DELETE_TEMPLATE] = execute_delete_template
    deps.actions[DELETE_FONT] = execute_delete_font
    deps.actions[DELETE_ITEMS] = execute_delete_items
    deps.actions[DELETE_IMAGES] = execute_delete_images
    register_confirm(mcp, deps)


async def execute_delete_template(deps: Deps, pending) -> list:
    client, p = deps.client, pending.params
    tid, name = p["tid"], p["name"]
    try:
        rec = await client.template(tid)
    except EslError as ex:
        raise ToolError(f"template {name!r} (tid {tid}) is no longer on the server; nothing was deleted") from ex
    if rec.get("name") != name or _hash(rec.get("content") or {}) != p["hash"]:
        raise ToolError(f"template {tid} changed since the request (now {rec.get('name')!r}); nothing was deleted. "
                        "Call request_delete_template again.")
    if not p["allow_in_use"]:
        labels = _labels(await client.tags(), tid=tid)
        if labels:
            raise _in_use_error(f"Template {name!r}", labels, "template")
    backup = write_backup(deps, "template", name, rec.get("content") or {})
    result: dict[str, Any] = {"action": pending.summary.get("action"), "tid": tid, "name": name, "backup_file": backup}
    try:
        await client.delete_template(tid)
    except EslError as ex:
        # The server removes the database row before the FTP file: an error may still mean "deleted".
        try:
            await client.template(tid)
            still = True
        except EslError:
            still = False
        if still:
            audit.warning("template delete failed tid=%s: %s", tid, ex)
            raise ToolError(f"the server did not delete template {name!r}: {ex}") from ex
        result["server_error_after_delete"] = str(ex)
    gone = not any(int(t.get("tid", -1)) == tid for t in await client.templates_simple())
    audit.info("template deleted tid=%s name=%r gone=%s", tid, name, gone)
    result["deleted"] = gone
    result["next"] = ("Deleted. To bring it back, import the backup file in the template editor."
                      if gone else "The server still lists this template; check the template editor.")
    return [result]


async def execute_delete_items(deps: Deps, pending) -> list:
    client, p = deps.client, pending.params
    group = p["group"]
    items = await client.items(group=group, limit=MAX_GROUP_ITEMS)
    by_code = {str(i.get("code")): i for i in items if i.get("name") == group or not i.get("name")}
    chosen = [by_code.get(c) for c in p["codes"]]
    if any(c is None for c in chosen) or \
            _hash(sorted((str(i.get("code")), str(i.get("content"))) for i in chosen)) != p["hash"]:
        raise ToolError(f"the items of {group!r} changed since the request; nothing was deleted. "
                        "Call request_delete_items again.")
    if p["whole"] and len(by_code) != len(chosen):
        raise ToolError(f"{group!r} gained items since the request; nothing was deleted. Call request_delete_items again.")
    if not p["allow_in_use"]:
        labels = _labels(await client.tags(), codes=set(p["codes"]))
        if labels:
            raise _in_use_error(f"Items of {group!r}", labels, "item")
    backup = write_backup(deps, "items", group, [
        {"code": i.get("code"), "location": i.get("location") or "", "fields": item_data(i)} for i in chosen])
    try:
        await client.delete_items([int(i["iid"]) for i in chosen])
    except EslError as ex:
        audit.warning("items delete failed group=%r: %s", group, ex)
        raise ToolError(f"the server did not delete the items (it deletes all or none): {ex}") from ex
    left = await client.items(group=group, limit=MAX_GROUP_ITEMS)
    left_codes = {str(i.get("code")) for i in left if i.get("name") == group or not i.get("name")}
    still = sorted(set(p["codes"]) & left_codes)
    audit.info("items deleted group=%r count=%d still=%d", group, len(chosen), len(still))
    return [{"action": pending.summary.get("action"), "item_group": group, "deleted": len(chosen) - len(still),
             "still_on_server": still, "items_left_in_group": len(left_codes), "backup_file": backup,
             "next": "Deleted. The backup file lists every deleted item's code, location and fields "
                     "(re-upload with request_upload_items if needed)."}]


async def _picture_refs(client, group: str, names: set[str]) -> dict[str, list[str]]:
    """Picture name -> codes of the group's items whose fields name it (only for `names`)."""
    refs: dict[str, list[str]] = {}
    for it in await client.items(group=group, limit=MAX_GROUP_ITEMS):
        if it.get("name") not in (group, None, ""):
            continue
        for v in item_data(it).values():
            if isinstance(v, str) and v in names:
                refs.setdefault(v, []).append(str(it.get("code")))
    return refs


async def execute_delete_images(deps: Deps, pending) -> list:
    client, p = deps.client, pending.params
    group, files = p["group"], p["files"]
    gallery = set(await client.image_files(group))
    gone = [f for f in files if f not in gallery]
    if gone:
        raise ToolError(f"{gone[:10]} are no longer in the Gallery; nothing was deleted. Call request_delete_images again.")
    if not p["allow_in_use"]:
        refs = await _picture_refs(client, group, set(files))
        if refs:
            raise ToolError(f"items now name {sorted(refs)[:5]}; nothing was deleted. Call request_delete_images again.")
    base = backup_dir(deps) / f"{dt.datetime.now():%Y%m%d-%H%M%S}-gallery-{_safe(group)}"
    folder, n = base, 1
    while folder.exists():          # one folder per delete, even within the same second
        n += 1
        folder = base.with_name(f"{base.name}-{n}")
    folder.mkdir(parents=True)
    not_backed_up = []
    for f in files:
        try:
            (folder / Path(f).name).write_bytes(await client.image(group, f))
        except (EslError, OSError):
            not_backed_up.append(f)
    if not_backed_up:
        raise ToolError(f"could not back up {not_backed_up[:5]} before deleting; nothing was deleted")
    try:
        await client.delete_images(group, files)
    except EslError as ex:
        audit.warning("image delete failed group=%r: %s", group, ex)
        raise ToolError(f"the server did not delete the pictures: {ex}") from ex
    after = set(await client.image_files(group))
    still = [f for f in files if f in after]
    audit.info("images deleted group=%r deleted=%d still=%d", group, len(files) - len(still), len(still))
    return [{"action": pending.summary.get("action"), "item_group": group, "deleted": len(files) - len(still),
             "still_in_gallery": still, "pictures_left": len(after), "backup_folder": str(folder),
             "next": "Deleted. The backup folder holds the original files (re-upload with request_upload_images)."
                     if not still else "Some pictures are still in the Gallery (the server reports success "
                     "regardless): see still_in_gallery."}]


async def execute_delete_font(deps: Deps, pending) -> list:
    client, p = deps.client, pending.params
    fid, name = p["fid"], p["name"]
    now = [f for f in await client.fonts(refresh=True) if str(f.get("fid")) == str(fid)]
    if not now or now[0].get("name") != name or now[0].get("filename") != p["filename"]:
        raise ToolError(f"font {name!r} (fid {fid}) changed or is gone since the request; nothing was deleted. "
                        "Call request_delete_font again.")
    why = protected_font(now[0])
    if why:                          # checked again: never delete a built-in font
        raise ToolError(f"{why}: nothing was deleted")
    if not p["allow_in_use"] and await _font_users(client, name):
        raise ToolError(f"templates now use font {name!r}; nothing was deleted. Call request_delete_font again.")
    try:
        data = await client.font_file(int(fid), timeout=300)
    except EslError as ex:
        raise ToolError(f"could not back up the font file before deleting; nothing was deleted: {ex}") from ex
    base = backup_dir(deps) / f"{dt.datetime.now():%Y%m%d-%H%M%S}-font-{_safe(name)}"
    folder, n = base, 1
    while folder.exists():
        n += 1
        folder = base.with_name(f"{base.name}-{n}")
    folder.mkdir(parents=True)
    backup = folder / (Path(str(p["filename"] or "font.ttf")).name)
    backup.write_bytes(data)
    (folder / "font.json").write_text(json.dumps(now[0], ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    result: dict[str, Any] = {"action": pending.summary.get("action"), "fid": fid, "name": name,
                              "backup_file": str(backup)}
    try:
        await client.delete_font(int(fid))
    except EslError as ex:
        # The server removes the database row before the FTP copy: an error may still mean "deleted".
        if any(str(f.get("fid")) == str(fid) for f in await client.fonts(refresh=True)):
            audit.warning("font delete failed fid=%s: %s", fid, ex)
            raise ToolError(f"the server did not delete font {name!r}: {ex}") from ex
        result["server_error_after_delete"] = str(ex)
    gone = not any(str(f.get("fid")) == str(fid) for f in await client.fonts(refresh=True))
    if gone and deps.fonts is not None:
        deps.fonts.forget(name)
    audit.info("font deleted fid=%s name=%r gone=%s", fid, name, gone)
    result["deleted"] = gone
    result["next"] = (f"Deleted. To bring it back, install it again (request_install_google_font) or upload "
                      f"{backup.name} on the font page." if gone else
                      "The server still lists this font; check the font page.")
    return [result]
