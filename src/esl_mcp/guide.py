"""Design guidance and layout examples for compose_template (served as a tool, resources and a prompt)."""

from __future__ import annotations

import copy

DESIGN_GUIDE = """\
# Designing e-paper (ESL) templates

The reader stands 0.5-2 m away and glances for a second or two. Design for that glance.

1. One hero. Decide the single most important value (price, quantity, room status) and make it by far
   the largest thing (role "hero" grows to fill its box). Everything else supports it.
2. At most three text sizes: hero, title, body/caption. Use roles, not pixel sizes; the theme scales
   them to the panel. Never go below the panel's minimum readable size.
3. Hierarchy top-to-bottom, left-to-right: identity (name) -> key value -> details -> codes.
4. Color is a signal, not decoration. On black/white/red panels red means "price" or "promotion"; use
   it for one thing. Yellow (4-color) works as a background block with black text, never as text on
   white. Gray panels: use 'subtle' / 'muted' for secondary information.
5. Contrast: black on white, white on black or on red, black on yellow. Nothing else for text.
6. Whitespace: keep the theme margin; let one region (usually the hero) take the remaining space
   ('fill'); don't spread small items evenly over the whole label.
7. Align edges: everything in one column shares its left edge; numbers align right.
8. Bold needs a Bold font file: the server draws fontweight 'bold' as regular. If the theme shows a
   fontfamily_bold, put weight: "bold" on the title, the hero or the price (not on body text). If it
   says none is installed and bold matters, install one (request_install_google_font(family=
   'Noto Sans TC', weight=700) -> ask -> confirm_action); otherwise emphasize with size, a filled bar
   (fill: "text" with white text, or fill: "accent"), or the accent color.
9. Barcodes need width (1px per module, not stretched): code128 for alphanumeric codes, ean13 for
   13-digit product codes. Give them a full-width row near the bottom. QR codes need ~3px per module.
10. Long names: allow max_lines: 2 for titles; size the box for the longest real value (the composer
    measures every sample item and shrinks the font if needed).
11. Conditional content (sale badge, low-stock warning): put it in a row with show: "[Field] > 0".
    Numeric '==' / '!=' only work for whole numbers -128..127; prefer < > <= >=.
12. The server centers a value that fits on one line vertically in its box, and starts wrapped text at
    the top: in a max_lines: 2 box, short values sit in the middle. Fine for titles; for tight stacks
    keep max_lines: 1.
13. "NT$ {{Price}}" keeps the currency next to the number, positioned for the longest price. If prices
    vary a lot in length and must align right, put the currency in its own small text above or beside.
14. Large panels (13"+ signage) are posters: generous margins, very few elements, big type. Small
    shelf labels (2-3"): 3-5 elements total.
"""

LAYOUT_SPEC = """\
# compose_template layout spec

{"panel_type": "EPD-232",            # from list_panel_types
 "direction": "landscape",           # optional, default: the panel's default direction
 "item_group": "Retail",             # from list_item_groups; fields are written {{Field}}
 "name": "Retail-Price-29",          # optional
 "background": "background",         # optional theme color
 "margin": 6,                        # optional px, default ~5% of the short side
 "theme": {"font": "sans" | "serif" | "<installed Latin font>", "cjk_font": "<installed CJK font>",
           "bold_font": ..., "bold_cjk_font": ...,  # default: installed '<font> Bold'
           "scale": 1.0, "accent": "red", "text": "black", "background": "white"},   # all optional
 "layout": <node>}

Nodes: exactly one kind key per node.
  {"column": [nodes]}  stack top -> bottom      {"row": [nodes]}  left -> right
      gap (px, default theme gap), padding (px), fill (background color), border (outline color),
      border_width, justify (start|center|end|space-between, when nothing fills), show,
      bleed: true (only for children of the root: background runs to the canvas edges)
  {"text": "{{Name}}"}          a field                       -> eslText
  {"text": "SALE"}              fixed text                    -> eslLabel
  {"text": "NT$ {{Price}}"}     fixed text around ONE field, same size and baseline
      role: caption | label | body | subtitle | title | display | hero (default body)
      align: left | center | right     color: theme color, color word or #rrggbb
      weight: normal | bold (uses the theme's Bold fonts; see rule 8)
      max_lines (default 1), size (fixed font px, rarely needed), fit: grow | shrink | none,
      min_size, max_size, sample (extra text to size for), max_chars (when there is no item data)
  {"barcode": "{{Code}}", "type": "code128" | "ean13" | "code39" | ..., "caption": true, "align": ...}
  {"qr": "{{Url}}", "align": ..., "valign": top | center | bottom}
  {"image": "{{Logo}}" | "blob:..." , "aspect": 2.5, "align": ..., "valign": ...}
  {"line": true}  or  {"line": {"color": "accent", "width": 2}}   divider across the parent
  {"spacer": true}

Size of a child along its parent ("height" in a column, "width" in a row):
  number (px) | "30%" | "auto" (fit content) | "fill" | "2fr"
  Defaults: in a column text/barcode/row are auto, everything else fill; in a row text/image/column
  fill, barcode/qr auto (a QR is square: its row height).

Theme colors: text, background, accent, accent2, muted, subtle. Text on a fill gets the most
readable color automatically. hero text grows to its box: give it a 'fill' share of the space.
"""

# Field names in the examples are placeholders: map them to the real fields of the item group.
EXAMPLES: dict[str, dict] = {
    "retail_price_tag": {
        "use": "2.1-3.7\" shelf label, 3-color: name, spec, big red price, barcode",
        "spec": {
            "panel_type": "EPD-232", "item_group": "<group>",
            "layout": {"column": [
                {"text": "{{Name}}", "role": "title", "max_lines": 2},
                {"row": [
                    {"column": [
                        {"text": "{{Spec}}", "role": "caption", "max_lines": 2},
                        {"spacer": True},
                        {"barcode": "{{Barcode}}", "type": "ean13"},
                    ], "width": "auto", "gap": 2},
                    {"column": [
                        {"text": "${{Price}}", "role": "hero", "align": "right", "color": "accent"},
                        {"text": "{{Unit}}", "role": "caption", "align": "right"},
                    ], "gap": 0},
                ], "height": "fill"},
            ]},
        },
    },
    "promo_price_tag": {
        "use": "shelf label with a sale bar that only shows during a promotion",
        "spec": {
            "panel_type": "EPD-232", "item_group": "<group>",
            "layout": {"column": [
                {"row": [
                    {"text": "SALE", "role": "label"},
                    {"text": "until {{PromoEnd}}", "role": "caption", "align": "right"},
                ], "fill": "accent", "bleed": True, "show": "[PromoPrice] > 0"},
                {"text": "{{Name}}", "role": "title", "max_lines": 2},
                {"row": [
                    {"text": "was {{Price}}", "role": "caption", "width": "35%"},
                    {"text": "{{PromoPrice}}", "role": "hero", "align": "right", "color": "accent"},
                ], "height": "fill"},
            ]},
        },
    },
    "warehouse_bin_label": {
        "use": "parts / warehouse label: inverted header with the part number, description, qty, barcode",
        "spec": {
            "panel_type": "EPD-232", "item_group": "<group>",
            "layout": {"column": [
                {"row": [
                    {"text": "{{PartNo}}", "role": "subtitle"},
                    {"text": "{{Location}}", "role": "label", "align": "right", "width": "auto"},
                ], "fill": "text", "bleed": True},
                {"row": [
                    {"text": "{{Desc}}", "role": "body", "max_lines": 2},
                    {"column": [
                        {"text": "QTY", "role": "label", "align": "center"},
                        {"text": "{{Qty}}", "role": "hero", "align": "center", "color": "accent"},
                    ], "width": "28%"},
                ], "height": "fill"},
                {"barcode": "{{PartNo}}", "type": "code128"},
            ]},
        },
    },
    "meeting_room_sign": {
        "use": "13\"+ portrait signage: room name bar, current meeting, time, QR to book",
        "spec": {
            "panel_type": "EPD-770", "item_group": "<group>",
            "layout": {"column": [
                {"row": [{"text": "{{Room}}", "role": "title"}], "fill": "text", "bleed": True, "height": "12%"},
                {"spacer": True, "height": "6%"},
                {"text": "{{Time}}", "role": "hero", "height": "22%"},
                {"text": "{{Subject}}", "role": "title", "max_lines": 3},
                {"text": "{{Organizer}}", "role": "body", "color": "muted"},
                {"spacer": True},
                {"line": True},
                {"row": [
                    {"text": "Scan to book", "role": "body"},
                    {"qr": "{{BookingUrl}}"},
                ], "height": "18%"},
            ]},
        },
    },
}


def examples(name: str | None = None) -> dict:
    if name:
        if name not in EXAMPLES:
            raise KeyError(name)
        return {name: copy.deepcopy(EXAMPLES[name])}
    return copy.deepcopy(EXAMPLES)
