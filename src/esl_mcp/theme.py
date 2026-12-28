"""Design tokens per panel: font scale, spacing, colors.

Font sizes follow the canvas' short side, not the panel's 'initialFontSize' (that setting differs a lot
between panels of the same size, e.g. 16 on the 7.5" BW and 48 on the 7.3" 7-color):

    body = 14 * (short_side / 128) ** 0.557     128 -> 14, 240 -> 20, 448 -> 28, 1200 -> 49, 1440 -> 54

Other roles are multiples of body; nothing goes below the panel's minimum readable size.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from . import panels
from .fonts import DEFAULT_FONT, css_font_family

ROLE_SCALE = {
    "caption": 0.75,   # units, dates, secondary info
    "label": 0.85,     # field captions such as "QTY", "Price"
    "body": 1.0,       # descriptions, specs
    "subtitle": 1.2,
    "title": 1.45,     # product / room name
    "display": 2.1,    # a big number with a fixed size
    "hero": 2.6,       # the key value (price, quantity): grows to fill its box
}
GROW_ROLES = {"hero"}
ROLE_DEFAULT_COLOR = {"caption": "muted", "label": "muted"}

COLOR_WORDS = {
    "black": "#000000", "white": "#ffffff", "red": "#ff0000", "yellow": "#ffff00", "green": "#00ff00",
    "blue": "#0000ff", "orange": "#ff8000", "gray": "#999999", "grey": "#999999",
    "lightgray": "#cccccc", "lightgrey": "#cccccc", "darkgray": "#666666", "darkgrey": "#666666",
}
# On FULL panels the pure primaries look harsh; use print-like tones.
FULL_TONES = {"red": "#d7141a", "yellow": "#ffd400", "green": "#1a8f3c", "blue": "#1f4e9c",
              "orange": "#f07800", "gray": "#8c8c8c", "grey": "#8c8c8c"}

SERIF = "Noto Serif TC"


def _hex_rgb(c: str) -> tuple[int, int, int]:
    return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)


def _lum(c: str) -> float:
    def ch(v: int) -> float:
        s = v / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4
    r, g, b = _hex_rgb(c)
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def nearest(c: str, pal: list[str]) -> str:
    r, g, b = _hex_rgb(c)
    return min(pal, key=lambda p: sum((x - y) ** 2 for x, y in zip((r, g, b), _hex_rgb(p))))


@dataclass
class Theme:
    panel: dict
    canvas: tuple[int, int]
    palette: list[str] | None
    body: int
    min_font: int
    margin: int
    gap: int
    pad: int
    line: int
    barcode_h: int
    latin: str
    cjk: str
    colors: dict[str, str]
    notes: list[str] = field(default_factory=list)
    # Size of one pixel in mm, from the diagonal in the panel's display name (None if unknown)
    module_mm: float | None = None
    # Fonts for weight: "bold" text (installed Bold faces), None when the server has none
    bold_latin: str | None = None
    bold_cjk: str | None = None

    @property
    def family(self) -> str:
        return css_font_family(self.latin, self.cjk, self.cjk)

    @property
    def bold_family(self) -> str | None:
        if not (self.bold_latin or self.bold_cjk):
            return None
        return css_font_family(self.bold_latin or self.latin, self.bold_cjk or self.cjk, self.bold_cjk or self.cjk)

    def role_size(self, role: str) -> int:
        return max(self.min_font, round(self.body * ROLE_SCALE.get(role, 1.0)))

    def color(self, value: Any, warn: list[str] | None = None, where: str = "") -> str:
        """A theme role ('text', 'accent', ...), a color word or '#rrggbb' -> a color the panel shows."""
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{where}: color must be a string")
        v = value.strip().lower()
        if v in self.colors:
            return self.colors[v]
        if self.palette is None and v in FULL_TONES:
            return FULL_TONES[v]
        if v in COLOR_WORDS:
            v = COLOR_WORDS[v]
        if not (v.startswith("#") and len(v) == 7):
            raise ValueError(f"{where}: unknown color {value!r}; use a theme color ({', '.join(self.colors)}), "
                             f"a color word or #rrggbb")
        try:
            _hex_rgb(v)
        except ValueError:
            raise ValueError(f"{where}: bad color {value!r}") from None
        if self.palette and v not in self.palette:
            near = nearest(v, self.palette)
            if warn is not None:
                warn.append(f"{where}: {value} is not available on {self.panel.get('color')} panels; "
                            f"using {near}")
            return near
        return v

    def on(self, background: str) -> str:
        """Text color with the best contrast on a background."""
        options = [self.colors["text"], self.colors["background"], "#000000", "#ffffff"]
        if self.palette:
            options = [o for o in options if o in self.palette] or self.palette
        return max(options, key=lambda o: contrast(o, background))

    def summary(self) -> dict:
        return {"body_px": self.body, "sizes_px": {r: self.role_size(r) for r in ROLE_SCALE if r != "hero"},
                "hero": "grows to fill its box", "min_font_px": self.min_font, "margin_px": self.margin,
                "gap_px": self.gap, "line_px": self.line, "fontfamily": self.family,
                "fontfamily_bold": self.bold_family or "none installed (weight: bold is drawn regular)",
                "colors": self.colors}


def pixel_mm(panel: dict) -> float | None:
    """'EPD-232 (2.9" RBW)' -> mm per pixel from the diagonal."""
    m = re.search(r'(\d+(?:\.\d+)?)\s*"', str(panel.get("display_name") or ""))
    if not m:
        return None
    diag_px = (int(panel["width"]) ** 2 + int(panel["height"]) ** 2) ** 0.5
    return float(m.group(1)) * 25.4 / diag_px


def _bold_fonts(o: dict, latin: str, cjk: str, font_names: set[str], notes: list[str]) -> tuple[str | None, str | None]:
    """Bold faces: theme.bold_font / bold_cjk_font, else installed fonts named '<font> Bold'. A Chinese
    Bold font also draws Latin text, so it stands in for a missing Latin one."""
    def pick(key: str, base: str) -> str | None:
        if o.get(key):
            name = str(o[key])
            if not font_names or name in font_names:
                return name
            notes.append(f"theme.{key} '{name}' is not installed on the server; ignored")
            return None
        auto = f"{base} Bold"
        return auto if auto in font_names else None
    bold_cjk = pick("bold_cjk_font", cjk)
    bold_latin = pick("bold_font", latin) or bold_cjk
    return bold_latin, bold_cjk


def make_theme(panel: dict, direction: str, font_names: set[str], overrides: dict | None = None) -> Theme:
    o = dict(overrides or {})
    notes: list[str] = []
    cw, ch = panels.canvas_size(panel, direction)
    short = min(cw, ch)
    scale = float(o.get("scale", 1.0))
    if not 0.5 <= scale <= 2.0:
        raise ValueError("theme.scale must be between 0.5 and 2.0")
    min_font = panels.min_readable_font(panel)
    body = max(min_font, round(14 * (short / 128) ** 0.557 * scale))
    margin = int(o.get("margin", max(3, round(short * 0.05))))
    gap = int(o.get("gap", max(2, round(short * 0.03))))
    pad = max(2, round(gap * 0.75))
    line = int(o.get("line_width", max(1, round(short / 200))))
    barcode_h = max(36, round(short * 0.24))

    pal = panels.palette(panel)
    mode = (panel.get("color") or "").upper()
    if pal is None:
        accent, accent2, muted = FULL_TONES["red"], FULL_TONES["yellow"], "#555555"
    else:
        accent = "#ff0000" if "#ff0000" in pal else "#000000"
        accent2 = "#ffff00" if "#ffff00" in pal else accent
        muted = "#666666" if mode == "GRAY" else "#000000"
    colors = {"text": "#000000", "background": "#ffffff", "accent": accent, "accent2": accent2, "muted": muted}
    if mode == "GRAY":
        colors["subtle"] = "#cccccc"
    elif pal is None:
        colors["subtle"] = "#eeeeee"
    else:
        colors["subtle"] = colors["background"]

    font = str(o.get("font", "sans"))
    if font == "serif":
        latin = cjk = SERIF
    elif font == "sans":
        latin, cjk = "Open Sans", DEFAULT_FONT
    else:
        latin, cjk = font, str(o.get("cjk_font", DEFAULT_FONT))
    for name in (latin, cjk):
        if font_names and name not in font_names:
            notes.append(f"font '{name}' is not installed on the server; using {DEFAULT_FONT}")
    if font_names:
        latin = latin if latin in font_names else DEFAULT_FONT
        cjk = cjk if cjk in font_names else DEFAULT_FONT

    bold_latin, bold_cjk = _bold_fonts(o, latin, cjk, font_names, notes)
    t = Theme(panel, (cw, ch), pal, body, min_font, margin, gap, pad, line, barcode_h, latin, cjk, colors, notes,
              pixel_mm(panel), bold_latin, bold_cjk)
    for key in ("text", "background", "accent", "accent2", "muted"):
        if key in o:
            colors[key] = t.color(o[key], notes, f"theme.{key}")
    return t
