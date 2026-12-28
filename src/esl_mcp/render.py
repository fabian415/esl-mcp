"""Local approximation of the ESL server's renderer, for drafts that are not saved yet.

Follows ESLLib ImageItem.render item by item (same defaults, layout rules and code sizes),
then maps the result to the panel's colors. Text uses the server's font files; small
differences from the real preview (hinting, synthetic bold, dithering) are expected.
"""

from __future__ import annotations

import base64
import io
import logging
from datetime import datetime

from PIL import Image, ImageDraw

from .client import EslError
from .codes import barcode_modules, barcode_width, qr_matrix
from .context import Context
from .fonts import parse_font_family
from .schema import TEXT_TYPES, USER_DEFINED, box, field_text, px, show_passes
from .textlayout import bold_extra, layout

log = logging.getLogger("esl_mcp.render")

GRAY16 = [f"#{v:02x}{v:02x}{v:02x}" for v in range(0, 256, 17)]


def _hex(c: str | None) -> tuple[int, int, int] | None:
    if not c or c == "transparent":
        return None
    try:
        h = c.lstrip("#")
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except (ValueError, IndexError):
        return None


async def load_images(client, ctx: Context, data: dict) -> dict[int, Image.Image | None]:
    """Images for eslImage items: inline samples or gallery files named by the item's field."""
    out: dict[int, Image.Image | None] = {}
    for i, it in enumerate(ctx.content.get("items") or []):
        if not isinstance(it, dict) or it.get("type") != "eslImage":
            continue
        raw = None
        try:
            if it.get("value") == USER_DEFINED:
                s = str(it.get("sample") or "")
                if "," in s:
                    raw = base64.b64decode(s.split(",", 1)[1])
            else:
                name = field_text(data, str(it.get("value")))
                if name:
                    raw = await client.image(it.get("itemgroup") or ctx.group or "", name)
            out[i] = Image.open(io.BytesIO(raw)).convert("RGBA") if raw else None
        except (EslError, OSError, ValueError) as ex:
            log.info("image for items[%d] unavailable: %s", i, ex)
            out[i] = None
    return out


def _paste_rgba(canvas: Image.Image, img: Image.Image, xy: tuple[int, int]) -> None:
    canvas.paste(img.convert("RGB"), xy, img if img.mode == "RGBA" else None)


def render(ctx: Context, data: dict, images: dict[int, Image.Image | None]) -> tuple[Image.Image, list[str]]:
    """Returns (RGB image in template coordinates, notes)."""
    notes: list[str] = []
    cw, ch = ctx.canvas or (296, 128)
    bg = _hex(ctx.content.get("backgroundcolor")) or (255, 255, 255)
    img = Image.new("RGB", (cw, ch), bg)
    draw = ImageDraw.Draw(img)
    # Java2D's default (the server sets no RenderingHints): text without anti-aliasing
    draw.fontmode = "1"
    template_bg = ctx.content.get("backgroundcolor") or "#ffffff"

    for i, it in enumerate(ctx.content.get("items") or []):
        if not isinstance(it, dict):
            continue
        b = box(it)
        if b is None:
            continue
        if not show_passes(it.get("show"), data):
            continue
        left, top, w, h = b
        t = it.get("type")
        bgc = it.get("backgroundcolor", template_bg)
        fg = _hex(it.get("color", "#000000")) or (0, 0, 0)
        item_bg = _hex(bgc)
        fill = _hex(it.get("filledcolor")) if "filledcolor" in it else item_bg

        if t in TEXT_TYPES:
            if t == "eslLabel":
                text = str(it.get("value") or "")
            elif t == "eslTime":
                text = datetime.now().strftime("%H:%M")
            else:
                text = field_text(data, str(it.get("value")))
                if text is None:
                    notes.append(f"items[{i}]: field '{it.get('value')}' missing in the item data "
                                 "(the server would fail to render)")
                    continue
            if not text:
                continue
            if item_bg:
                draw.rectangle([left, top, left + w - 1, top + h - 1], fill=item_bg)
            size = px(it.get("fontsize")) if "fontsize" in it else 16
            if not size:
                continue
            bold = str(it.get("fontweight", "normal")).lower() == "bold"
            fam = it.get("fontfamily") if isinstance(it.get("fontfamily"), str) else None
            choice = parse_font_family(fam)
            tb = layout(ctx.store, text, b, size, bold, str(it.get("textalign", "left")), choice)
            stroke = bold_extra(size) if bold else 0
            for line in tb.lines:
                x = line.x
                for run, name in line.runs:
                    face = ctx.store.face(name, size)
                    if face is None:
                        draw.text((x, line.baseline), run, fill=fg, anchor="ls")
                        x += len(run) * size * 0.6
                        continue
                    draw.text((x, line.baseline), run, font=face, fill=fg, anchor="ls",
                              stroke_width=stroke, stroke_fill=fg)
                    x += face.getlength(run) + stroke * len(run)
        elif t == "eslLine":
            lw = int(it.get("lineWidth") or 1) if str(it.get("lineWidth", "1")).isdigit() else 1
            if it.get("direction", "horizontal") == "vertical":
                draw.rectangle([left, top, left + lw - 1, top + h - lw - 1], fill=fg)
            else:
                draw.rectangle([left, top, left + w - lw - 1, top + lw - 1], fill=fg)
        elif t == "eslShape":
            lw = int(it.get("lineWidth") or 1) if str(it.get("lineWidth", "1")).isdigit() else 1
            if item_bg:
                draw.rectangle([left, top, left + w - 1, top + h - 1], fill=item_bg)
            shape = it.get("value")
            if shape == "rectangle":
                draw.rectangle([left, top, left + w - 1, top + h - 1], fill=fill, outline=fg, width=lw)
            elif shape == "circle":
                draw.ellipse([left, top, left + w - 1, top + h - 1], fill=fill, outline=fg, width=lw)
            elif shape == "triangle":
                pts = [(left + w / 2, top + lw), (left + lw, top + h - lw / 2), (left + w - lw, top + h - lw / 2)]
                draw.polygon(pts, fill=fill, outline=fg, width=lw)
        elif t == "eslBarcode":
            value = it.get("sample") if it.get("value") == USER_DEFINED else field_text(data, str(it.get("value")))
            kind = str(it.get("barcodetype") or "").lower()
            bw, err = barcode_width(kind, value or "")
            if err or not value:
                notes.append(f"items[{i}]: barcode not drawn ({err or 'empty value'})")
                continue
            draw.rectangle([left, top, left + bw + 10 - 1, top + h - 1], fill=(255, 255, 255))
            bars = barcode_modules(kind, value)
            bar_h = max(1, h - 10)
            if bars:
                for x in range(bw - 1):
                    if bars[min(len(bars) - 1, x * len(bars) // max(1, bw - 1))]:
                        draw.line([(left + 5 + x, top + 5), (left + 5 + x, top + 5 + bar_h - 1)], fill=fg)
            else:  # no pattern available: same footprint, generic bars
                for x in range(0, bw - 1, 3):
                    draw.line([(left + 5 + x, top + 5), (left + 5 + x, top + 5 + bar_h - 1)], fill=fg)
        elif t == "eslQrcode":
            value = it.get("sample") if it.get("value") == USER_DEFINED else field_text(data, str(it.get("value")))
            draw.rectangle([left, top, left + w - 1, top + h - 1], fill=(255, 255, 255))
            matrix = qr_matrix(value or "")
            if not matrix:
                notes.append(f"items[{i}]: QR code not drawn")
                continue
            n = len(matrix)
            out_w, out_h = max(w, n), max(h, n)
            mult = max(1, min(out_w // n, out_h // n))
            pad_x, pad_y = (out_w - n * mult) // 2, (out_h - n * mult) // 2
            for y, row in enumerate(matrix):
                for x, on in enumerate(row):
                    if on:
                        x0, y0 = left + pad_x + x * mult, top + pad_y + y * mult
                        draw.rectangle([x0, y0, x0 + mult - 1, y0 + mult - 1], fill=fg)
        elif t == "eslImage":
            pic = images.get(i)
            if pic is None:
                draw.rectangle([left, top, left + w - 1, top + h - 1], fill=(255, 255, 255), outline=(0, 0, 0))
                draw.line([(left, top), (left + w - 1, top + h - 1)], fill=(0, 0, 0))
                draw.line([(left, top + h - 1), (left + w - 1, top)], fill=(0, 0, 0))
                notes.append(f"items[{i}]: image not found (the server draws a 'not found' picture)")
                continue
            # the server stretches the picture to the box, ignoring its aspect ratio
            pw, ph = pic.size
            if pw and ph and h and abs((pw / ph) / (w / h) - 1) > 0.1:
                notes.append(f"items[{i}]: image {pw}x{ph} is stretched to {w}x{h} "
                             f"({(pw / ph):.2f} vs {(w / h):.2f} aspect)")
            if it.get("dithering") is True:
                img.paste((255, 255, 255), (left, top, left + w, top + h))
            _paste_rgba(img, pic.resize((max(1, w), max(1, h))), (left, top))
        elif t == "eslCars":
            draw.rectangle([left, top, left + w - 1, top + h - 1], outline=(128, 128, 128))
            draw.text((left + 4, top + 4), "carousel", fill=(128, 128, 128))
    return to_panel_colors(img, ctx), notes


def to_panel_colors(img: Image.Image, ctx: Context) -> Image.Image:
    """Map to the colors the panel can show (nearest color; FULL panels unchanged)."""
    mode = ((ctx.panel or {}).get("color") or "").upper()
    if mode == "FULL" or not ctx.panel:
        return img
    colors = GRAY16 if mode == "GRAY" else (ctx.palette or ["#ffffff", "#000000"])
    pal_img = Image.new("P", (1, 1))
    flat: list[int] = []
    for c in colors:
        flat.extend(_hex(c) or (0, 0, 0))
    flat.extend(flat[:3] * (256 - len(colors)))
    pal_img.putpalette(flat)
    return img.quantize(palette=pal_img, dither=Image.Dither.NONE).convert("RGB")


def for_viewing(img: Image.Image, min_side: int = 360, max_side: int = 1600) -> tuple[Image.Image, float]:
    """Scale up small labels (crisp pixels) and down huge posters so the model can read them."""
    w, h = img.size
    scale = 1.0
    if max(w, h) > max_side:
        scale = max_side / max(w, h)
        return img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS), scale
    if max(w, h) < min_side:
        scale = float(max(2, min(4, min_side // max(w, h) + 1)))
        return img.resize((int(w * scale), int(h * scale)), Image.Resampling.NEAREST), scale
    return img, scale


def png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
