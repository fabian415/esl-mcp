"""load_image: bring a picture from a local file into a template without passing it through the model.

A template keeps pictures inline (a data: URI in the image element's 'sample'); a full-panel background
is easily 500 KB-1 MB, far more than a model can write into a tool call. load_image reads the file
here, keeps the data URI in the blob store and returns a short 'blob:' token that compose_template,
validate_template, render_preview and request_save_template accept in its place.

Read-only: nothing is sent to the ESL server until request_save_template -> user -> confirm_action.
"""

from __future__ import annotations

import base64
import io
import os
from pathlib import Path
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image as PILImage
from PIL import UnidentifiedImageError
from pydantic import Field

from .deps import Deps
from .tools import ALWAYS_LOAD, _ro

MAX_FILE_BYTES = 30 * 1024 * 1024
MAX_SIDE = 8000
FORMATS = {"JPEG", "PNG", "GIF", "BMP", "WEBP", "TIFF"}
KEEP_AS_IS = {"JPEG": "image/jpeg", "PNG": "image/png"}   # formats the server and the editor both take
THUMB = 480
BIG_URI = 1_500_000


def allowed(path: Path, roots: list[str]) -> bool:
    if not roots:
        return True
    for r in roots:
        try:
            path.relative_to(Path(r).resolve())
            return True
        except ValueError:
            continue
    return False


def load(path_arg: str, roots: list[str], max_width: int | None = None,
         max_height: int | None = None) -> tuple[str, dict[str, Any], PILImage.Image]:
    """Read and check an image file -> (data URI, facts, decoded image)."""
    p = Path(path_arg).expanduser()
    if not p.is_absolute():
        raise ToolError(f"path must be absolute (a file on the machine running esl-mcp): {path_arg!r}")
    p = p.resolve()
    if not allowed(p, roots):
        raise ToolError(f"{p} is outside the folders allowed by ESL_IMAGE_DIRS ({os.pathsep.join(roots)})")
    if not p.is_file():
        raise ToolError(f"no such file: {p}")
    size = p.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ToolError(f"{p.name} is {size / 1e6:.1f} MB; the limit is {MAX_FILE_BYTES // 2**20} MB")
    uri, facts, img = prepare(p.read_bytes(), p.name, max_width, max_height)
    return uri, {"file": str(p), **facts}, img


def prepare(raw: bytes, name: str, max_width: int | None,
            max_height: int | None) -> tuple[str, dict[str, Any], PILImage.Image]:
    """Check, shrink and encode picture bytes -> (data URI, facts, decoded image)."""
    try:
        img = PILImage.open(io.BytesIO(raw))
        img.load()
    except (UnidentifiedImageError, OSError) as ex:
        raise ToolError(f"{name} is not a readable image: {ex}") from ex
    fmt = (img.format or "").upper()
    if fmt not in FORMATS:
        raise ToolError(f"{name}: format {fmt or 'unknown'} is not supported (use JPEG or PNG)")
    if max(img.size) > MAX_SIDE:
        raise ToolError(f"{name} is {img.width}x{img.height}; pass max_width/max_height to shrink it "
                        f"(no side may exceed {MAX_SIDE} px)")
    w0, h0 = img.size
    resized = False
    if max_width or max_height:
        scale = min((max_width or w0) / w0, (max_height or h0) / h0, 1.0)
        if scale < 1.0:
            img = img.resize((max(1, round(w0 * scale)), max(1, round(h0 * scale))), PILImage.Resampling.LANCZOS)
            resized = True
    if fmt in KEEP_AS_IS and not resized:
        data, mime = raw, KEEP_AS_IS[fmt]
    else:
        # re-encode: photos stay JPEG, anything with transparency or few colors becomes PNG
        has_alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
        buf = io.BytesIO()
        if fmt == "JPEG" or (not has_alpha and fmt in ("WEBP", "TIFF")):
            img.convert("RGB").save(buf, "JPEG", quality=90, optimize=True)
            mime = "image/jpeg"
        else:
            img.save(buf, "PNG", optimize=True)
            mime = "image/png"
        data = buf.getvalue()
    uri = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
    facts = {"width": img.width, "height": img.height, "aspect": round(img.width / img.height, 4),
             "format": mime.split("/")[1], "bytes": len(data)}
    if resized:
        facts["resized_from"] = f"{w0}x{h0}"
    return uri, facts, img


def thumbnail(img: PILImage.Image) -> bytes:
    thumb = img.convert("RGB")
    thumb.thumbnail((THUMB, THUMB))
    buf = io.BytesIO()
    thumb.save(buf, "PNG")
    return buf.getvalue()


def register_images(mcp: FastMCP, deps: Deps) -> None:
    @mcp.tool(annotations=_ro("Load an image file"), meta=ALWAYS_LOAD)
    async def load_image(
        path: Annotated[str, Field(description="Absolute path of a JPEG/PNG (also GIF, BMP, WEBP, TIFF) file on the machine running esl-mcp.")],
        max_width: Annotated[int | None, Field(description="Shrink to fit this width in px (keeps the aspect ratio; never enlarges). Use the size of the box it is drawn in.")] = None,
        max_height: Annotated[int | None, Field(description="Shrink to fit this height in px.")] = None,
    ) -> list:
        """Load a picture from a local file (a logo, a product photo, a full-panel background) for use in a
        template, WITHOUT writing its data yourself. Returns a short 'blob:…' token and the image size.

        Use the token wherever an inline picture goes:
        - compose_template: {"image": "blob:…", "aspect": <aspect>}
        - template JSON: {"type": "eslImage", "value": "__userDefined__", "sample": "blob:…", left/top/width/height}
          (a background is an eslImage at 0,0 with the canvas size, first in 'items' so text is drawn on top).
        validate_template, render_preview and request_save_template put the real picture back; the saved
        template contains the full image. Never paste base64 image data into a tool call: it is slow, costly
        and breaks on large images. Tokens last until esl-mcp restarts. The server shows pictures in the
        panel's colors only: check render_preview."""
        uri, facts, img = load(path, deps.settings.image_dirs, max_width, max_height)
        token = deps.blobs.add(uri)
        out: dict[str, Any] = {"image": token, **facts}
        notes = []
        if len(uri) > BIG_URI:
            notes.append(f"the image adds {len(uri) / 1e6:.1f} MB to the template; if it is drawn smaller than "
                         f"{img.width}x{img.height}, load it again with max_width/max_height set to its box")
        if notes:
            out["notes"] = notes
        return [out, Image(data=thumbnail(img), format="png")]
