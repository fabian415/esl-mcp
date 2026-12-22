"""Panel-type rules: canvas size, allowed colors, readable font sizes.

Allowed colors mirror the template editor's color pickers (frmEsltemplate.js, per config.color).
FULL panels get a free color picker in the editor, so any #rrggbb is allowed there.
"""

from __future__ import annotations

WHITE, BLACK, RED, YELLOW = "#ffffff", "#000000", "#ff0000", "#ffff00"
GREEN, BLUE, ORANGE = "#00ff00", "#0000ff", "#ff8000"

PALETTES: dict[str, list[str]] = {
    "BW": [WHITE, BLACK],
    "RBW": [WHITE, BLACK, RED],
    "FOUR": [WHITE, BLACK, RED, YELLOW],
    "SEVEN": [WHITE, BLACK, RED, GREEN, BLUE, YELLOW, ORANGE],
    "S6": [WHITE, BLACK, RED, GREEN, BLUE, YELLOW],
    "GRAY": [WHITE, BLACK, "#cccccc", "#999999", "#666666", "#323232"],
}

COLOR_NAMES = {
    "BW": "black / white",
    "RBW": "black / white / red",
    "FOUR": "black / white / red / yellow",
    "SEVEN": "7 colors (black, white, red, green, blue, yellow, orange)",
    "S6": "6 colors (black, white, red, green, blue, yellow)",
    "GRAY": "grayscale (white, black, 4 grays)",
    "FULL": "full color (any #rrggbb)",
}


def palette(panel: dict) -> list[str] | None:
    """Allowed colors for the panel, or None when any color is allowed (FULL)."""
    mode = (panel.get("color") or "BW").upper()
    if mode == "FULL":
        return None
    return PALETTES.get(mode, PALETTES["BW"])


def canvas_size(panel: dict, direction: str) -> tuple[int, int]:
    """Drawing area (width, height) in template coordinates.

    A template always stores the panel's native width x height (width is the long side for
    landscape panels); for portrait the editor and the server swap them."""
    w, h = int(panel["width"]), int(panel["height"])
    return (h, w) if direction == "portrait" else (w, h)


def editor_scale(panel: dict) -> float:
    return float((panel.get("template_parameter") or {}).get("templateSizeRatio") or 1)


def default_font_size(panel: dict) -> int:
    return int((panel.get("template_parameter") or {}).get("initialFontSize") or 16)


def min_readable_font(panel: dict) -> int:
    """Smallest font size we accept without a warning: 60% of the editor's default size
    (16 -> 10 px on 2.9"; 72 -> 43 px on 25-40" panels)."""
    return max(9, round(default_font_size(panel) * 0.6))


def summarize(panel: dict) -> dict:
    w, h = int(panel["width"]), int(panel["height"])
    direction = panel.get("default_direction") or "landscape"
    tp = panel.get("template_parameter") or {}
    out = {
        "type": panel.get("type"),
        "display_name": panel.get("display_name"),
        "native_size": f"{w}x{h}",
        "default_direction": direction,
        "canvas_landscape": "%dx%d" % canvas_size(panel, "landscape"),
        "canvas_portrait": "%dx%d" % canvas_size(panel, "portrait"),
        "color_mode": panel.get("color"),
        "colors": COLOR_NAMES.get((panel.get("color") or "").upper(), panel.get("color")),
        "allowed_colors": palette(panel) or "any #rrggbb",
        "default_font_px": default_font_size(panel),
        "min_readable_font_px": min_readable_font(panel),
        "max_pages": panel.get("max_page"),
    }
    if tp.get("timeCarousel"):
        out["supports"] = ["eslTime", "eslCars"]
    return out
