"""Template checks, based on how the ESL server actually renders (ESLLib ImageTemplate / ImageItem).

Severity:
  error   - the server fails to render, or draws something clearly wrong / invisible
  warning - visible defects: overflowing or overlapping content, colors the panel cannot show,
            hard-to-read text, codes that will not scan
  info    - layout hints
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from . import panels
from .codes import BARCODE_TYPES, barcode_width, qr_modules
from .context import Context, sample_values
from .fonts import font_for_char, parse_font_family
from .schema import (ITEM_TYPES, SHAPES, STRING_KEYS, TEXT_TYPES, USER_DEFINED, box, bound_field,
                     numeric_equality_works, parse_show, px)
from .textlayout import layout

HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
TOL = 1  # px of slack for rounding differences between Java2D and FreeType


class Report:
    def __init__(self) -> None:
        self.issues: list[dict] = []

    def add(self, severity: str, code: str, message: str, item: int | None = None, fix: str | None = None,
            **extra: Any) -> None:
        issue: dict[str, Any] = {"severity": severity, "code": code}
        if item is not None:
            issue["item"] = item
        issue["message"] = message
        if fix:
            issue["fix"] = fix
        issue.update(extra)
        self.issues.append(issue)

    def result(self, ctx: Context) -> dict:
        self.issues.sort(key=lambda i: (SEVERITY_ORDER[i["severity"]], i.get("item", -1)))
        counts = Counter(i["severity"] for i in self.issues)
        out = {
            "ok": counts["error"] == 0,
            "errors": counts["error"],
            "warnings": counts["warning"],
            "infos": counts["info"],
            "canvas": "%dx%d" % ctx.canvas if ctx.canvas else None,
            "panel": ctx.panel.get("display_name") if ctx.panel else None,
            "checked_with_items": [c for c, _ in ctx.samples[:30]][:5] + (["..."] if len(ctx.samples) > 5 else []),
            "issues": self.issues,
        }
        if ctx.notes:
            out["notes"] = ctx.notes
        return out


def ref(i: int, it: dict) -> str:
    v = it.get("value")
    label = f" '{v}'" if isinstance(v, str) and 0 < len(v) <= 40 else ""
    return f"items[{i}] {it.get('type')}{label}"


def rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def nearest(hex_color: str, palette: list[str]) -> str:
    r, g, b = rgb(hex_color)
    return min(palette, key=lambda p: sum((a - c) ** 2 for a, c in zip(rgb(p), (r, g, b))))


def luminance(hex_color: str) -> float:
    def ch(c: int) -> float:
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = rgb(hex_color)
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _rect(b: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """(left, top, width, height) -> (x0, y0, x1, y1)."""
    return (b[0], b[1], b[0] + b[2], b[1] + b[3])


def _inter(a, b) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0.0


def _contains(outer, inner, tol: float = TOL) -> bool:
    return (outer[0] - tol <= inner[0] and outer[1] - tol <= inner[1]
            and inner[2] <= outer[2] + tol and inner[3] <= outer[3] + tol)


def _color_ok(value: Any, allow_transparent: bool) -> bool:
    if allow_transparent and value == "transparent":
        return True
    return isinstance(value, str) and bool(HEX.match(value))


def effective_colors(it: dict, template_bg: str) -> dict[str, str | None]:
    """Colors the server uses (ImageItem constructor defaults)."""
    bg = it.get("backgroundcolor", template_bg)
    bg = None if bg == "transparent" else bg
    fill = it.get("filledcolor", bg if "filledcolor" not in it else None)
    fill = None if fill == "transparent" else fill
    return {"fg": it.get("color", "#000000"), "bg": bg, "fill": fill}


async def validate(ctx: Context) -> dict:
    r = Report()
    c = ctx.content
    panel, canvas, pal = ctx.panel, ctx.canvas, ctx.palette

    # ---- template level ------------------------------------------------
    if not panel:
        r.add("error", "PANEL_UNKNOWN", f"panel type (value) '{c.get('value')}' is not configured on this server",
              fix="use a type from list_panel_types")
    if c.get("direction") not in ("landscape", "portrait"):
        r.add("error", "DIRECTION", f"direction must be 'landscape' or 'portrait' (got {c.get('direction')!r})")
    if not isinstance(c.get("name"), str) or not c.get("name"):
        r.add("error", "NAME", "template name is missing")
    if panel:
        want_w, want_h = f"{int(panel['width'])}px", f"{int(panel['height'])}px"
        if c.get("width") != want_w or c.get("height") != want_h:
            r.add("error", "SIZE", f"width/height must be the panel's native size {want_w} x {want_h} "
                  f"(got {c.get('width')} x {c.get('height')}); for portrait keep them as is, the canvas is "
                  f"{canvas[0]}x{canvas[1]}", fix=f'"width": "{want_w}", "height": "{want_h}"')
    bg = c.get("backgroundcolor")
    if not _color_ok(bg, allow_transparent=False):
        r.add("error", "BG_COLOR", f"backgroundcolor must be '#rrggbb' (got {bg!r})")
        bg = "#ffffff"
    elif pal and bg.lower() not in pal:
        r.add("warning", "OFF_PALETTE", f"template backgroundcolor {bg} is not available on {panel.get('color')} "
              f"panels; it will show as {nearest(bg, pal)}", fix=f"use one of {pal}")
    bg = bg.lower()
    if not ctx.group:
        r.add("warning", "NO_ITEM_GROUP", "itemGroup is empty: fields cannot be bound or checked")
    elif not ctx.group_found:
        r.add("warning", "ITEM_GROUP_EMPTY", f"item group '{ctx.group}' has no items on this server; field "
              "names and text lengths were not checked")
    if c.get("printDirection") not in (None, "up", "down"):
        r.add("warning", "PRINT_DIRECTION", "printDirection should be 'up' or 'down'")

    items = c.get("items")
    if not isinstance(items, list):
        r.add("error", "ITEMS", "items must be a list")
        return r.result(ctx)
    if not items:
        r.add("warning", "EMPTY", "the template has no items")

    tp = (panel or {}).get("template_parameter") or {}
    min_font = panels.min_readable_font(panel) if panel else 10
    ids = Counter(it.get("id") for it in items if isinstance(it, dict) and it.get("id"))
    for dup, n in ids.items():
        if n > 1:
            r.add("warning", "DUPLICATE_ID", f"id {dup} is used by {n} items; the editor selects items by id")

    drawn: list[dict] = []  # per item: index, type, rect actually painted, opaque, colors
    first = ctx.samples[0][1] if ctx.samples else {}

    for i, it in enumerate(items):
        if not isinstance(it, dict):
            r.add("error", "ITEM", f"items[{i}] is not an object", i)
            continue
        t = it.get("type")
        if t not in ITEM_TYPES:
            r.add("error", "ITEM_TYPE", f"items[{i}] type {t!r} is not supported (server stops rendering)", i,
                  fix=f"use one of {', '.join(ITEM_TYPES)}")
            continue
        name = ref(i, it)
        for k in STRING_KEYS:
            if k in it and not isinstance(it[k], str):
                r.add("error", "NOT_STRING", f"{name}: '{k}' must be a string (got {type(it[k]).__name__} "
                      f"{it[k]!r}); the server reads it with getString", i, fix=f'"{k}": "{it[k]}"')
        b = box(it)
        if b is None:
            bad = {k: it.get(k) for k in ("left", "top", "width", "height") if px(it.get(k)) is None}
            r.add("error", "GEOMETRY", f"{name}: position/size must be strings like \"12px\" (bad: {bad})", i)
            continue
        left, top, w, h = b
        if w <= 0 or h <= 0:
            r.add("error", "SIZE_ZERO", f"{name}: width and height must be positive", i)
            continue
        if "textalign" in it and str(it["textalign"]).lower() not in ("left", "right", "center"):
            r.add("error", "TEXT_ALIGN", f"{name}: textalign must be left, center or right", i)
        if "fontweight" in it and str(it["fontweight"]).lower() not in ("normal", "bold"):
            r.add("error", "FONT_WEIGHT", f"{name}: fontweight must be 'normal' or 'bold'", i)

        # colors
        for key, transp in (("color", False), ("backgroundcolor", True), ("filledcolor", True)):
            if key not in it:
                continue
            v = it[key]
            if not _color_ok(v, transp):
                r.add("error", "COLOR", f"{name}: {key} must be '#rrggbb'" + (" or 'transparent'" if transp else "")
                      + f" (got {v!r})", i)
            elif pal and v != "transparent" and v.lower() not in pal:
                r.add("warning", "OFF_PALETTE", f"{name}: {key} {v} is not available on {panel.get('color')} "
                      f"panels; it will show as {nearest(v, pal)}", i, fix=f"use one of {pal}")
        if "lineWidth" in it and isinstance(it["lineWidth"], str) and not it["lineWidth"].strip().isdigit():
            r.add("error", "LINE_WIDTH", f"{name}: lineWidth must be an integer string like \"2\"", i)

        # bounds
        rect = _rect(b)
        if canvas:
            cw, ch = canvas
            if rect[2] <= 0 or rect[3] <= 0 or rect[0] >= cw or rect[1] >= ch:
                r.add("warning", "OUTSIDE", f"{name} is completely outside the {cw}x{ch} canvas", i)
            elif rect[0] < -TOL or rect[1] < -TOL or rect[2] > cw + TOL or rect[3] > ch + TOL:
                r.add("warning", "OUT_OF_BOUNDS", f"{name} box {left},{top} {w}x{h} extends past the {cw}x{ch} "
                      "canvas", i, fix="move or shrink it inside the canvas")

        # bound field
        fld = bound_field(it)
        if fld and ctx.group_found and fld not in ctx.fields:
            r.add("error", "FIELD_MISSING", f"{name}: field '{fld}' does not exist in item group '{ctx.group}' "
                  "(the server fails to render the whole template)", i,
                  fix=f"use one of {sorted(ctx.fields)}")
        if t in ("eslImage", "eslBarcode", "eslQrcode") and it.get("value") == USER_DEFINED and not it.get("sample"):
            r.add("error", "SAMPLE_MISSING", f"{name}: value is __userDefined__ but 'sample' is empty", i)

        # show condition
        kind, skey, op, ans = parse_show(it.get("show"))
        if kind == "never":
            r.add("info", "HIDDEN", f"{name} has show=false and is never drawn", i)
        elif kind == "invalid":
            r.add("warning", "SHOW_INVALID", f"{name}: show {it.get('show')!r} is not 'true' or '[field] op value'; "
                  "the item is never drawn", i)
        elif kind == "condition":
            if ctx.group_found and skey not in ctx.fields:
                r.add("warning", "SHOW_FIELD", f"{name}: show condition field '{skey}' does not exist; never drawn", i)
            elif op not in (">", "<", ">=", "<=", "==", "!="):
                r.add("warning", "SHOW_OP", f"{name}: show operator '{op}' is not supported; never drawn", i)
            elif op in ("==", "!="):
                vals = [d.get(skey) for _, d in ctx.samples if skey in d]
                if any(isinstance(v, float) or (isinstance(v, int) and not isinstance(v, bool)
                                                and not numeric_equality_works(v)) for v in vals):
                    r.add("warning", "SHOW_NUMERIC_EQUALITY", f"{name}: '{op}' on numeric field '{skey}' only works "
                          "for whole numbers from -128 to 127 (server compares Java objects); with other values "
                          f"'==' never matches and '!=' always does", i,
                          fix="use < / > / <= / >= (e.g. '[Amount] <= 0' instead of '[Amount] == 0')")

        colors = effective_colors(it, bg)
        entry = {"i": i, "type": t, "rect": rect, "box": rect, "opaque": False, "colors": colors, "item": it}

        if t in TEXT_TYPES:
            _check_text(ctx, r, i, it, name, b, colors, bg, min_font, first, entry, drawn, tp)
        elif t == "eslBarcode":
            _check_barcode(ctx, r, i, it, name, b, entry)
        elif t == "eslQrcode":
            _check_qr(ctx, r, i, it, name, b)
            entry["opaque"] = True
        elif t == "eslShape":
            if it.get("value") not in SHAPES:
                r.add("warning", "SHAPE", f"{name}: shape must be one of {SHAPES}; nothing is drawn", i)
            entry["opaque"] = colors["bg"] is not None or colors["fill"] is not None
        elif t == "eslLine":
            if it.get("direction", "horizontal") not in ("horizontal", "vertical"):
                r.add("warning", "LINE_DIRECTION", f"{name}: direction must be horizontal or vertical", i)
        elif t == "eslImage":
            entry["opaque"] = True
        elif t in ("eslCars",) and not tp.get("timeCarousel"):
            r.add("warning", "NOT_SUPPORTED", f"{name}: carousels are not available on this panel", i)
        if t == "eslGroup":
            continue  # editor-only frame; the server does not draw it
        drawn.append(entry)

    _check_overlaps(r, drawn)
    _check_alignment(r, drawn)
    return r.result(ctx)


def _glyphs(r: Report, ctx, choice, texts: list[tuple[str, str]], name: str, i: int) -> None:
    """Characters the slot's font lacks: the server has no fallback and draws an empty box."""
    missing: dict[str, dict[str, str]] = {}   # font -> char -> first item code
    for code, text in texts:
        for ch in set(text):
            if ch.isspace() or ord(ch) < 0x20:
                continue
            font = font_for_char(choice, ch)
            cmap = ctx.store.cmap(font)
            if cmap is not None and ord(ch) not in cmap:
                missing.setdefault(font, {}).setdefault(ch, code)
    for font, chars in missing.items():
        shown = "".join(sorted(chars)[:20])
        where = next(iter(chars.values()))
        r.add("warning", "GLYPH_MISSING", f"{name}: font '{font}' has no glyph for {shown!r}"
              + (f" (e.g. item {where})" if where else "") + "; the server draws an empty box", i,
              fix="use a font that has these characters for that slot of fontfamily (ASCII: 1st name, Chinese: 2nd, "
                  "other: 3rd), or change the text")


def _check_text(ctx, r, i, it, name, b, colors, bg, min_font, first, entry, drawn, tp) -> None:
    t = it.get("type")
    size = px(it.get("fontsize")) if "fontsize" in it else 16
    if size is None or size <= 0:
        r.add("error", "FONT_SIZE", f"{name}: fontsize must be a string like \"16px\"", i)
        return
    if size < min_font:
        r.add("warning", "FONT_SMALL", f"{name}: {size}px text is hard to read on this panel (minimum about "
              f"{min_font}px)", i)
    fam = it.get("fontfamily") if isinstance(it.get("fontfamily"), str) else None
    choice = parse_font_family(fam)
    if fam and not choice.as_written:
        r.add("warning", "FONT_LIST", f"{name}: fontfamily {fam!r} needs 2 or 3 names ('\"Latin\", \"CJK\", "
              "\"Other\"'); with any other count the server uses Noto Sans TC for everything", i,
              fix='e.g. "\\"Open Sans\\", \\"Noto Sans TC\\", \\"Noto Sans TC\\""')
    unknown = sorted(n for n in choice.names() if n not in ctx.font_names)
    if unknown:
        r.add("error", "FONT_UNKNOWN", f"{name}: font(s) {unknown} are not installed on the server", i,
              fix=f"use one of {sorted(ctx.font_names)}")
    if str(it.get("fontweight", "normal")).lower() == "bold":
        bolds = sorted(n for n in ctx.font_names if n.endswith(" Bold"))
        r.add("info", "BOLD_NO_EFFECT", f"{name}: fontweight 'bold' is drawn as regular by the server (a font name "
              "is one face)", i,
              fix=(f"use fontweight 'normal' with a Bold font in fontfamily ({', '.join(bolds[:4])})" if bolds else
                   "install a Bold font (request_install_google_font, weight 700) or use size, a filled block or "
                   "the accent color"))
    if t == "eslTime" and not tp.get("timeCarousel"):
        r.add("warning", "NOT_SUPPORTED", f"{name}: eslTime is not available on this panel", i)

    # texts to measure
    if t == "eslLabel":
        texts = [("", str(it.get("value") or ""))]
        if "\n" in texts[0][1]:
            r.add("warning", "NEWLINE", f"{name}: line breaks are not supported (drawn as a missing glyph); "
                  "use separate labels", i)
    elif t == "eslTime":
        texts = [("", "88:88")]
    else:
        fld = bound_field(it)
        texts = sample_values(ctx, fld) if fld else []
        empty = [code for code, v in texts if v == ""]
        if empty and len(empty) == len(texts):
            r.add("info", "EMPTY_VALUE", f"{name}: field '{fld}' is empty in the sample items; nothing is drawn", i)
        texts = [(code, v) for code, v in texts if v != ""]
    if not texts:
        return

    _glyphs(r, ctx, choice, texts, name, i)
    bold = str(it.get("fontweight", "normal")).lower() == "bold"
    align = str(it.get("textalign", "left"))
    item_rect = _rect(b)
    overflow, wraps, outside = [], [], []
    first_ink = None
    for n, (code, text) in enumerate(texts):
        tb = layout(ctx.store, text, b, size, bold, align, choice)
        if tb.wrapped:
            wraps.append((code, text, len(tb.lines)))
        if not tb.ink:
            continue
        ink = tb.ink
        if n == 0:
            first_ink = ink  # preview item: used for overlap checks
        if (ink[0] < item_rect[0] - TOL - 1 or ink[2] > item_rect[2] + TOL + 1
                or ink[1] < item_rect[1] - TOL - 1 or ink[3] > item_rect[3] + TOL + 1):
            overflow.append((code, text, ink, tb))
        if ctx.canvas and (ink[0] < 0 or ink[1] < 0 or ink[2] > ctx.canvas[0] or ink[3] > ctx.canvas[1]):
            outside.append((code, text))
    measured_note = "" if ctx.store.face(choice.latin, size) else " (estimated: font file unavailable)"
    src = "label" if t != "eslText" else f"{len(texts)} sample item(s)"
    if overflow:
        code, text, ink, tb = max(overflow, key=lambda o: (o[3].one_line_width, o[2][3] - o[2][1]))
        where = f" (item {code})" if code else ""
        if tb.wrapped:
            detail = (f"it wraps to {len(tb.lines)} lines and runs {int(ink[3] - item_rect[3] + 0.999)}px below "
                      f"the box; on one line it needs {int(tb.one_line_width + 0.999)}px of width")
        else:
            detail = (f"its ink spans {int(ink[0])}..{int(ink[2] + 0.999)} x {int(ink[1])}..{int(ink[3] + 0.999)} "
                      f"but the box is {item_rect[0]}..{item_rect[2]} x {item_rect[1]}..{item_rect[3]}")
        r.add("warning", "TEXT_OVERFLOW", f"{name}: text spills out of its {b[2]}x{b[3]} box in "
              f"{len(overflow)} of {src}{measured_note}; longest {text!r}{where}: {detail}", i,
              fix="widen or heighten the box, use a smaller fontsize, or shorten the text")
    elif wraps and t == "eslText":
        code, text, n = max(wraps, key=lambda w: w[2])
        r.add("info", "TEXT_WRAPS", f"{name}: long values wrap to up to {n} lines (e.g. {text!r})", i)
    if outside:
        r.add("warning", "TEXT_OFF_CANVAS", f"{name}: text is cut off at the canvas edge for {len(outside)} of {src}", i)

    # contrast against what is underneath
    fg = colors["fg"]
    under = colors["bg"] or _background_under(drawn, item_rect, bg)
    if isinstance(fg, str) and HEX.match(fg) and under and HEX.match(under):
        cr = contrast(fg, under)
        if fg.lower() == under.lower():
            r.add("error", "INVISIBLE", f"{name}: text color {fg} is the same as the background under it", i)
        elif cr < 3:
            r.add("warning", "LOW_CONTRAST", f"{name}: text {fg} on {under} has low contrast ({cr:.1f}:1)", i,
                  fix="use black or white text on this background")

    # painted area: an opaque background clears the whole box; a transparent one paints only the ink
    entry["ink"] = first_ink
    entry["opaque"] = colors["bg"] is not None
    entry["rect"] = item_rect if entry["opaque"] else (first_ink or item_rect)


def _background_under(drawn: list[dict], rect, template_bg: str) -> str:
    """Color of the topmost earlier item that covers the middle of rect."""
    cx, cy = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
    for e in reversed(drawn):
        x0, y0, x1, y1 = e["box"]
        if not (x0 <= cx <= x1 and y0 <= cy <= y1):
            continue
        cols = e["colors"]
        if e["type"] == "eslShape":
            if cols["fill"]:
                return cols["fill"]
            if cols["bg"]:
                return cols["bg"]
        elif e["type"] in TEXT_TYPES and cols["bg"]:
            return cols["bg"]
        elif e["type"] in ("eslBarcode", "eslQrcode"):
            return "#ffffff"
    return template_bg


def _check_barcode(ctx, r, i, it, name, b, entry) -> None:
    kind = str(it.get("barcodetype") or "").lower()
    if kind not in BARCODE_TYPES:
        r.add("error", "BARCODE_TYPE", f"{name}: barcodetype {it.get('barcodetype')!r} is not supported "
              f"(server stops rendering)", i, fix=f"use one of {', '.join(BARCODE_TYPES)}")
        return
    if it.get("value") == USER_DEFINED:
        values = [("", str(it.get("sample") or ""))]
    else:
        fld = bound_field(it)
        values = sample_values(ctx, fld) if fld else []
    left, top, w, h = b
    bad, wide = [], []
    widest = 0
    for code, v in values:
        bw, err = barcode_width(kind, v)
        if err:
            bad.append((code, v, err))
        else:
            widest = max(widest, bw)
            if bw + 10 > w + TOL:
                wide.append((code, v, bw))
    if bad:
        code, v, err = bad[0]
        r.add("warning", "BARCODE_INVALID", f"{name}: {len(bad)} of {len(values)} value(s) cannot be encoded as "
              f"{kind}, so no barcode is drawn; e.g. {v!r}: {err}", i)
    if wide:
        code, v, bw = max(wide, key=lambda x: x[2])
        cut = ""
        if ctx.canvas and left + bw + 10 > ctx.canvas[0]:
            cut = " and is cut off at the canvas edge, so scanners may not read it"
        r.add("warning", "BARCODE_OVERFLOW", f"{name}: bars are drawn 1px per module, not stretched; {v!r} is "
              f"{bw + 10}px wide but the box is {w}px{cut}", i,
              fix=f"give it {bw + 10}px of width" + ("" if kind == "code128" else
                                                       ", or use code128 (narrower, especially for digits)"))
    if h - 10 < 20:
        r.add("warning", "BARCODE_SHORT", f"{name}: bars are only {h - 10}px tall (box height - 10); "
              "aim for 30px or more so scanners read it", i)
    entry["opaque"] = True
    if widest:
        entry["rect"] = (left, top, left + widest + 10, top + h)


def _check_qr(ctx, r, i, it, name, b) -> None:
    if it.get("value") == USER_DEFINED:
        values = [("", str(it.get("sample") or ""))]
    else:
        fld = bound_field(it)
        values = sample_values(ctx, fld) if fld else []
    w, h = b[2], b[3]
    side = min(w, h)
    worst = None
    for code, v in values:
        n = qr_modules(v)
        if n is None:
            r.add("warning", "QR_TOO_LONG", f"{name}: value of item {code} is too long for a QR code", i)
            continue
        if worst is None or n > worst[0]:
            worst = (n, v)
    if worst:
        n, v = worst
        if side < n:
            r.add("warning", "QR_OVERFLOW", f"{name}: QR code needs at least {n}x{n}px for {v[:40]!r} but the "
                  f"box is {w}x{h}", i, fix=f"use a box of {n * 3}x{n * 3}px or more")
        elif side // n < 2:
            r.add("warning", "QR_SMALL", f"{name}: only {side // n}px per module; phones read 2-3px per module "
                  f"or more reliably", i, fix=f"use a box of about {n * 3}x{n * 3}px")
    if abs(w - h) > 2:
        r.add("info", "QR_NOT_SQUARE", f"{name}: box is {w}x{h}; the code is square, so part of the box "
              "stays empty (and is painted white)", i)


def _visible(e: dict) -> tuple:
    """What the viewer should be able to see of an item: the text ink, or the painted area."""
    if e["type"] in TEXT_TYPES:
        return e.get("ink") or e["box"]
    return e["rect"]


def _check_overlaps(r: Report, drawn: list[dict]) -> None:
    """A later item (b) is drawn over an earlier one (a). Only a conflict when b's painted area covers
    something visible of a, and a is not a background b was placed on."""
    for a_idx in range(len(drawn)):
        a = drawn[a_idx]
        for b_idx in range(a_idx + 1, len(drawn)):
            b = drawn[b_idx]
            ta, tb = a["type"], b["type"]
            if _inter(_visible(a), b["rect"]) <= 0:
                continue
            # content placed on a background shape / image
            if ta in ("eslShape", "eslImage") and _contains(a["box"], b["rect"]):
                continue
            # lines and shapes are drawn together to build frames and dividers
            if {ta, tb} <= {"eslLine", "eslShape"}:
                continue
            # an outline-only shape drawn around earlier content
            if tb == "eslShape" and not b["opaque"] and _contains(b["box"], _visible(a)):
                continue
            if b["opaque"]:
                msg = (f"items[{b['i']}] {tb} is painted over part of items[{a['i']}] {ta} "
                       "(its box is filled, hiding what is underneath)")
            else:
                msg = f"items[{a['i']}] {ta} and items[{b['i']}] {tb} overlap"
            r.add("warning", "OVERLAP", msg, b["i"], fix="move them apart, or make the top item's background "
                  "'transparent'", other=a["i"])


def _check_alignment(r: Report, drawn: list[dict]) -> None:
    """Left edges that are 1-3 px apart look like a mistake."""
    edges = sorted((e["box"][0], e["i"]) for e in drawn if e["type"] in TEXT_TYPES + ("eslBarcode", "eslQrcode",
                                                                                      "eslImage"))
    for (x1, i1), (x2, i2) in zip(edges, edges[1:]):
        if 0 < x2 - x1 <= 3:
            r.add("info", "NEAR_ALIGNED", f"items[{i1}] and items[{i2}] left edges differ by {x2 - x1:g}px; "
                  "align them exactly", i2)
