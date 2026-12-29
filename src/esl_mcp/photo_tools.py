"""From a picture attached in the chat to a template: ChatGPT attachment -> background + live fields.

load_attached_image receives the file ChatGPT hands over (openai/fileParams) and returns a 'blob:' token.
recreate_from_image paints over the parts of the picture that become live, fits the picture to the panel
and places fields, fixed text and codes in the same boxes. Both are read-only.
"""

from __future__ import annotations

import asyncio
import base64
import io
import ipaddress
import socket
from typing import Annotated, Any

import httpx
from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image as PILImage
from PIL import ImageDraw, ImageStat
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .client import EslError
from .compose import Composer, Rect, Scope, SpecError
from .compose_tools import _panel
from .context import build_context
from .deps import Deps
from .image_tools import MAX_FILE_BYTES, prepare, thumbnail
from .render import for_viewing, load_images, png_bytes, render
from .theme import make_theme
from .tools import ALWAYS_LOAD, _ro
from .validate import validate

MAX_REGIONS = 300
UNEVEN = 28          # spread of the colors around a box above which painting it over will show
DOWNLOAD_SEC = 40

INSTRUCTIONS = """
The user attached a picture (a menu, a price tag, a poster) and wants it as a template:
1. load_attached_image(file) -> 'blob:' token. A path on the user's computer or under /mnt/data can never be
   read by load_image: do not try, and do not ask the user to copy the file to the server.
2. Read the picture. List the texts, prices and codes you read, and have the user check them. Say which
   ones you are not sure of; never guess a price.
3. Data: ONE item holding the values that will change, one field each (Coffee1_Name, Coffee1_Price, ...):
   request_upload_items as a NEW item group -> user agrees -> confirm_action.
4. recreate_from_image(image, panel_type, item_group, regions): one region per text that becomes live, with
   its box in the picture. Leave logos, photos, decoration, and QR codes whose content you do not know
   in the picture. Pick the panel whose shape and colors are closest to the picture.
5. Give the user preview_url and ask them to compare it with the original; adjust the boxes as they say.
6. request_save_template(content, name) -> user agrees -> confirm_action.
"""


class OpenAIFile(BaseModel):
    """A file the user attached in the chat."""
    model_config = ConfigDict(json_schema_extra={"additionalProperties": False})

    download_url: str
    file_id: str
    mime_type: str = ""
    file_name: str = ""

    @field_validator("mime_type", "file_name", mode="before")
    @classmethod
    def _none(cls, v: Any) -> Any:
        return v or ""


# ---- download ----------------------------------------------------------------------
async def _resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [i[4][0].split("%")[0] for i in infos]


async def _public_ip(host: str, port: int) -> str:
    """Resolve host; refuse anything but public addresses (the caller must not reach the intranet through us)."""
    try:
        ips = [ipaddress.ip_address(a) for a in await _resolve(host, port)]
    except OSError as ex:
        raise ToolError(f"cannot resolve the attachment's host {host}") from ex
    if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
        raise ToolError(f"attachment host {host} is not a public address; refused")
    return str(next((ip for ip in ips if ip.version == 4), ips[0]))


async def _download(url: str, transport: httpx.AsyncBaseTransport) -> bytes:
    current = httpx.URL(url)
    for _ in range(4):
        host = current.host
        if current.scheme != "https" or not host or current.port not in (None, 443) or current.userinfo:
            raise ToolError("download_url must be a plain https URL")
        ip = await _public_ip(host, 443)
        # Connect to the address that was checked (a second lookup could answer differently). The transport is
        # used directly: httpx.Client would write the signed URL to the log.
        t = {"connect": 10, "read": 20, "write": 10, "pool": 10}
        request = httpx.Request("GET", current.copy_with(host=ip), headers={"Host": host, "Accept": "image/*"},
                                extensions={"sni_hostname": host, "timeout": t})
        response = await transport.handle_async_request(request)
        try:
            if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
                current = current.join(response.headers["location"])
                continue
            if response.status_code != 200:
                raise ToolError(f"downloading the attachment from {host} failed: HTTP {response.status_code}; "
                                "the link may have expired: ask the user to attach the picture again")
            data = bytearray()
            async for chunk in response.stream:
                data += chunk
                if len(data) > MAX_FILE_BYTES:
                    raise ToolError(f"the attachment is larger than {MAX_FILE_BYTES // 2**20} MB")
            return bytes(data)
        finally:
            await response.aclose()
    raise ToolError("too many redirects while downloading the attachment")


async def download(url: str, transport: httpx.AsyncBaseTransport | None = None) -> bytes:
    own = transport or httpx.AsyncHTTPTransport()
    try:
        return await asyncio.wait_for(_download(url, own), DOWNLOAD_SEC)
    except (httpx.HTTPError, httpx.InvalidURL, asyncio.TimeoutError) as ex:
        raise ToolError(f"downloading the attachment failed ({type(ex).__name__})") from ex
    finally:
        if transport is None:
            await own.aclose()


# ---- background --------------------------------------------------------------------
def _box(region: dict, path: str) -> tuple[float, float, float, float]:
    b = region.get("box")
    if not (isinstance(b, (list, tuple)) and len(b) == 4
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in b)):
        raise SpecError(f"{path}.box must be [left, top, right, bottom]")
    l, t, r, btm = (float(v) for v in b)
    if not (0 <= l < r <= 1 and 0 <= t < btm <= 1):
        raise SpecError(f"{path}.box must be fractions of the picture from 0 to 1 with left < right and "
                        f"top < bottom, not {list(b)}")
    return l, t, r, btm


def fit_picture(img: PILImage.Image, canvas: tuple[int, int], fit: str) -> tuple[PILImage.Image, tuple]:
    """-> (canvas-sized picture, (x, y, w, h) where the source picture landed on it)."""
    cw, ch = canvas
    if fit == "stretch":
        return img.resize(canvas, PILImage.Resampling.LANCZOS), (0, 0, cw, ch)
    scale = min(cw / img.width, ch / img.height)
    w, h = max(1, round(img.width * scale)), max(1, round(img.height * scale))
    x, y = (cw - w) // 2, (ch - h) // 2
    small = img.resize((w, h), PILImage.Resampling.LANCZOS)
    out = PILImage.new("RGB", canvas, _around(small, (0, 0, w, h), inside=True)[0])
    out.paste(small, (x, y))
    return out, (x, y, w, h)


def _around(img: PILImage.Image, box: tuple[int, int, int, int], inside: bool = False) -> tuple[tuple, float]:
    """Median color of a thin frame around (or just inside) a box, and how uneven that frame is."""
    l, t, r, b = box
    d = max(2, min(r - l, b - t) // 12)
    o = (l, t, r, b) if inside else (max(0, l - d), max(0, t - d), min(img.width, r + d), min(img.height, b + d))
    i = (l + d, t + d, r - d, b - d) if inside else box
    mask = PILImage.new("L", (o[2] - o[0], o[3] - o[1]), 255)
    if i[2] > i[0] and i[3] > i[1]:
        ImageDraw.Draw(mask).rectangle((i[0] - o[0], i[1] - o[1], i[2] - o[0] - 1, i[3] - o[1] - 1), fill=0)
    if not mask.getbbox():
        mask.paste(255, (0, 0, *mask.size))    # the box fills the whole picture
    st = ImageStat.Stat(img.crop(o), mask)
    return tuple(int(v) for v in st.median), max(st.stddev)


def _data_uri(img: PILImage.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def recreate(ctx, theme, blobs, source: PILImage.Image, regions: list[dict], fit: str):
    comp = Composer(ctx, theme, blobs)
    comp.margin, comp.root_is_row = 0, False
    comp.out.warnings.extend(theme.notes)
    cw, ch = theme.canvas
    picture, (px, py, pw, ph) = fit_picture(source.convert("RGB"), (cw, ch), fit)
    clean = picture.copy()
    draw = ImageDraw.Draw(clean)
    placed = []
    for n, region in enumerate(regions):
        path = f"regions[{n}]"
        if not isinstance(region, dict):
            raise SpecError(f"{path} must be an object")
        l, t, r, b = _box(region, path)
        box = (px + round(l * pw), py + round(t * ph), px + round(r * pw), py + round(b * ph))
        if box[2] - box[0] < 4 or box[3] - box[1] < 4:
            raise SpecError(f"{path}.box is only {box[2] - box[0]}x{box[3] - box[1]}px on the panel")
        color, uneven = _around(picture, box)
        if region.get("fill"):
            v = theme.color(region["fill"], comp.out.warnings, f"{path}.fill").lstrip("#")
            color = tuple(int(v[k:k + 2], 16) for k in (0, 2, 4))
        elif region.get("erase", True) and uneven > UNEVEN:
            comp.out.warnings.append(f"{path}: the picture around this box is not one plain color, so the painted "
                                     "box may show; tighten the box, set fill, or leave this part in the picture")
        if region.get("erase", True):
            draw.rectangle((box[0], box[1], box[2] - 1, box[3] - 1), fill=color)
        node = {k: v for k, v in region.items() if k not in ("box", "erase", "fill", "style")}
        kinds = [k for k in ("text", "barcode", "qr") if k in node]
        if len(kinds) > 1 or (node and not kinds):
            raise SpecError(f"{path}: give one of text, barcode or qr (or only a box, to erase it)")
        if kinds:
            rect = Rect(box[0], box[1], box[2] - box[0], box[3] - box[1])
            scope = Scope(path, "#%02x%02x%02x" % color, None)
            placed.append((node, rect, scope, kinds[0], region.get("style")))

    # Text grows to its box; regions sharing a style get one size, the smallest that fits them all.
    sizes: dict[Any, int] = {}
    fitted = []
    for node, rect, scope, kind, style in placed:
        size = None
        if kind == "text" and node.get("size") is None:
            node.setdefault("fit", "grow")
            with comp.weight(node, scope.path):
                _, texts = comp.text_values(node, scope.path)
                size = comp.fit_size(node, texts, rect.w, rect.h, scope.path)[0]
            if style is not None:
                sizes[style] = min(size, sizes.get(style, size))
        fitted.append((node, rect, scope, size, style))
    uri = _data_uri(clean)
    comp.place_image({"image": uri}, Rect(0, 0, cw, ch), Scope("background", None, None))
    for node, rect, scope, size, style in fitted:
        if size is not None:
            node = {**node, "size": sizes.get(style, size) if style is not None else size, "fit": "none"}
        comp.place(node, rect, scope)
    return {**ctx.content, "backgroundcolor": theme.colors["background"], "items": comp.out.items}, comp.out


# ---- tools -------------------------------------------------------------------------
def register_photo(mcp: FastMCP, deps: Deps, transport: httpx.AsyncBaseTransport | None = None) -> None:
    client = deps.client

    @mcp.tool(annotations=_ro("Load an attached picture"),
              meta={**ALWAYS_LOAD, "openai/fileParams": ["file"]})
    async def load_attached_image(file: OpenAIFile) -> list:
        """Load a picture the user attached in this chat (JPEG, PNG, WEBP, GIF, BMP, TIFF). Always use this for
        attachments: load_image only reads files that are already on the server. Returns a 'blob:' token for
        recreate_from_image, or for an image in compose_template. Tokens last until esl-mcp restarts."""
        raw = await download(file.download_url, transport)
        uri, facts, img = prepare(raw, file.file_name or "attachment", None, None)
        return [{"image": deps.blobs.add(uri), "file": file.file_name or None, **facts},
                Image(data=thumbnail(img), format="png")]

    @mcp.tool(annotations=_ro("Recreate a picture as a template"), meta=ALWAYS_LOAD)
    async def recreate_from_image(
        image: Annotated[str, Field(description="'blob:' token from load_attached_image or load_image.")],
        panel_type: str,
        regions: Annotated[list[dict], Field(description="Parts of the picture that become live; see the tool description.")],
        item_group: str = "",
        direction: Annotated[str | None, Field(description="landscape or portrait; default: the picture's own shape.")] = None,
        name: str | None = None,
        fit: Annotated[str, Field(description="contain (keep the picture's shape, pad the rest) or stretch.")] = "contain",
        theme: dict | None = None,
        item_code: str | None = None,
    ) -> list:
        """Turn a picture into a template that looks the same but has live data: paints over the given boxes to
        make the background, then puts fields, text or codes in the same boxes, sized to fit. Returns the template
        JSON (for request_save_template), validation and a preview.

        regions: [{"box": [left, top, right, bottom], ...}], box as fractions 0-1 of the ORIGINAL picture, tight
        around the old text but covering all of it. Then one of:
          "text": "{{Price}}" | "NT$ {{Price}}" | "fixed"   with align, color, weight, max_lines, size
          "qr": "{{Url}}"   |   "barcode": "{{Code}}"
          nothing: the box is only erased.
        "style": "price"  regions with the same style get the same font size (use it for lists).
        "fill": "#ffffff"  color to paint with (default: the color around the box). "erase": false keeps the picture.
        Everything outside the boxes stays exactly as in the picture and cannot change with the data."""
        uri = deps.blobs.resolve(image) if isinstance(image, str) and image.startswith("blob:") else None
        if not uri:
            raise ToolError("image must be a 'blob:' token from load_attached_image or load_image "
                            "(tokens are lost when esl-mcp restarts: load the picture again)")
        if not regions or len(regions) > MAX_REGIONS:
            raise ToolError(f"regions must hold 1 to {MAX_REGIONS} boxes")
        if fit not in ("contain", "stretch"):
            raise ToolError("fit must be contain or stretch")
        source = PILImage.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1])))
        panel = await _panel(deps, panel_type)
        direction = direction or ("landscape" if source.width >= source.height else "portrait")
        if direction not in ("landscape", "portrait"):
            raise ToolError("direction must be landscape or portrait")
        tp = panel.get("template_parameter") or {}
        skeleton = {
            "name": name or f"AI-Draft-{item_group or 'NoGroup'}-{panel['type']}", "value": panel["type"],
            "direction": direction, "printDirection": ((tp.get("defaultPrint") or {}).get(direction)) or "down",
            "itemGroup": item_group, "gridLine": "no", "width": f"{int(panel['width'])}px",
            "height": f"{int(panel['height'])}px", "backgroundcolor": "#ffffff", "items": [],
        }
        try:
            ctx = await build_context(client, deps.fonts, skeleton, item_code=item_code)
            fonts = ctx.font_names
            th = make_theme(panel, direction, fonts, theme)
            await deps.fonts.ensure({n for n in (th.latin, th.cjk, th.bold_latin, th.bold_cjk) if n and n in fonts})
            content, result = await asyncio.to_thread(recreate, ctx, th, deps.blobs, source, regions, fit)
        except (SpecError, ValueError) as ex:
            raise ToolError(f"regions: {ex}") from ex
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        cw, ch = th.canvas
        if fit == "contain" and abs(source.width / source.height / (cw / ch) - 1) > 0.03:
            result.notes.append(f"the picture ({source.width}x{source.height}) has another shape than the panel "
                                f"({cw}x{ch}), so there is a plain border on two sides")
        if ctx.palette:
            result.notes.append("this panel shows only a few colors: photos and gradients will look rough")
        if item_group and not ctx.group_found:
            result.warnings.append(f"item group '{item_group}' has no items: upload the data first, or the fields "
                                   "stay empty and text cannot be sized")
        ctx.content = content
        report = await validate(ctx)
        shown, _ = deps.blobs.shrink(content)
        code, data = ctx.samples[0] if ctx.samples else ("", {})
        view, scale = for_viewing(render(ctx, data, await load_images(client, ctx, data))[0])
        out = {
            "content": shown, "compose_warnings": result.warnings, "compose_notes": result.notes,
            "validation": {"errors": report["errors"], "warnings": report["warnings"],
                           "issues": [i for i in report["issues"] if i["severity"] != "info"][:10]},
            "preview": {"item_code": code or None, "shown_at_scale": round(scale, 3)},
            "note": "the background is a blob: token; pass the content back unchanged",
        }
        return [out, Image(data=png_bytes(view), format="png")]
