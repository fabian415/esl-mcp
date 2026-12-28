"""compose_template: layout spec -> template JSON, against the fake server."""

from __future__ import annotations

import copy
import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from esl_mcp import guide
from esl_mcp.compose import SpecError, parse_size, split_text
from fake_esl import FONT_PATH, PANELS

needs_font = pytest.mark.skipif(FONT_PATH is None, reason="no TrueType font for text measurement")


def _blocks(res):
    return res[0] if isinstance(res, tuple) else res


async def compose(app, spec, **kw) -> dict:
    res = _blocks(await app.call_tool("compose_template", {"spec": spec, "preview": False, **kw}))
    return json.loads(res[0].text)


def px(v: str) -> int:
    return int(v[:-2])


def by_value(content, value, kind=None):
    return [it for it in content["items"] if it["value"] == value and (kind is None or it["type"] == kind)]


def spec(layout, panel="EPD-232", group="Demo", **kw):
    return {"panel_type": panel, "item_group": group, "layout": layout, **kw}


# ---- pure helpers -------------------------------------------------------------

def test_split_text_and_sizes():
    assert split_text("NT$ {{Price}} /kg") == [("lit", "NT$ "), ("field", "Price"), ("lit", " /kg")]
    assert split_text("{{ Name }}") == [("field", "Name")]
    assert parse_size("30%", "") == ("pct", 30)
    assert parse_size("fill", "") == ("fr", 1)
    assert parse_size("2fr", "") == ("fr", 2)
    assert parse_size(40, "") == ("px", 40)
    with pytest.raises(SpecError):
        parse_size("big", "x")


# ---- examples ----------------------------------------------------------------

@needs_font
@pytest.mark.parametrize("name", sorted(guide.EXAMPLES))
async def test_examples_compose_clean(app, name):
    s = copy.deepcopy(guide.EXAMPLES[name]["spec"])
    s["item_group"] = "Demo"
    data = await compose(app, s)
    assert data["compose_warnings"] == []
    assert data["validation"]["errors"] == 0
    assert data["validation"]["warnings"] == 0, data["validation"]["issues"]
    c = data["content"]
    panel = PANELS[s["panel_type"]]
    assert (c["width"], c["height"]) == (f"{panel['width']}px", f"{panel['height']}px")


# ---- layout behaviour ----------------------------------------------------------

@needs_font
async def test_hero_grows_and_inline_price(app):
    data = await compose(app, spec({"column": [
        {"text": "{{Name}}", "role": "title"},
        {"text": "NT$ {{Price}}", "role": "hero", "align": "right", "color": "accent"},
    ]}))
    c = data["content"]
    title = by_value(c, "Name")[0]
    label, price = by_value(c, "NT$", "eslLabel")[0], by_value(c, "Price", "eslText")[0]
    assert px(price["fontsize"]) > px(title["fontsize"]) * 1.5
    assert label["fontsize"] == price["fontsize"] and label["top"] == price["top"]
    assert price["color"] == "#ff0000" and label["color"] == "#ff0000"
    # right aligned group: the price box ends at the right margin
    assert px(price["left"]) + px(price["width"]) == 296 - data["theme"]["margin_px"]


@needs_font
async def test_bleed_header_aligns_with_body(app):
    data = await compose(app, spec({"column": [
        {"row": [{"text": "{{PartNo}}", "role": "subtitle"}], "fill": "text", "bleed": True},
        {"text": "{{Desc}}", "max_lines": 2},
    ]}))
    c = data["content"]
    m = data["theme"]["margin_px"]
    bar = c["items"][0]
    assert bar["type"] == "eslShape" and (bar["left"], bar["top"], bar["width"]) == ("0px", "0px", "296px")
    head, body = by_value(c, "PartNo")[0], by_value(c, "Desc")[0]
    assert head["left"] == body["left"] == f"{m}px"
    assert head["color"] == "#ffffff"  # readable on the black bar
    assert data["validation"]["warnings"] == 0


@needs_font
async def test_siblings_share_size_and_value_column(app):
    data = await compose(app, spec({"column": [
        {"text": "Part {{PartNo}}"},
        {"text": "Location {{Location}}"},
        {"text": "Qty {{Qty}}"},
    ]}, panel="EPD-304"))
    c = data["content"]
    fields = [by_value(c, f, "eslText")[0] for f in ("PartNo", "Location", "Qty")]
    assert len({f["fontsize"] for f in fields}) == 1
    assert len({f["left"] for f in fields}) == 1  # values start in one column


@needs_font
async def test_codes_sized_for_data(app):
    data = await compose(app, spec({"column": [
        {"text": "{{Name}}"},
        {"row": [{"barcode": "{{Barcode}}", "type": "ean13"}, {"spacer": True}, {"qr": "{{BookingUrl}}"}],
         "height": "fill"},
    ]}, panel="EPD-304"))
    c = data["content"]
    bc = by_value(c, "Barcode")[0]
    qr = by_value(c, "BookingUrl")[0]
    assert px(bc["width"]) >= 95 + 10  # ean13: 95 modules + the server's 5px padding on each side
    assert qr["width"] == qr["height"]
    entry = next(e for e in data["layout"] if e["type"] == "eslQrcode")
    assert entry["px_per_module"] >= 2 and px(qr["width"]) % entry["modules"] == 0
    assert data["validation"]["warnings"] == 0


@needs_font
async def test_overfull_spec_warns(app):
    data = await compose(app, spec({"column": [{"text": "{{Subject}}", "role": "title", "max_lines": 3}] * 6}))
    assert any("smallest readable size" in w for w in data["compose_warnings"])


async def test_palette_mapping(app):
    data = await compose(app, spec({"column": [{"text": "SALE", "color": "accent"},
                                               {"text": "NEW", "color": "yellow"}]}, panel="EPD-230"))
    c = data["content"]
    assert by_value(c, "SALE")[0]["color"] == "#000000"  # BW panel: accent falls back to black
    assert by_value(c, "NEW")[0]["color"] in ("#000000", "#ffffff")
    assert any("yellow" in w for w in data["compose_warnings"])


@needs_font
async def test_portrait_canvas(app):
    data = await compose(app, spec({"column": [{"text": "{{Room}}", "role": "title"},
                                               {"text": "{{Time}}", "role": "hero"}]}, panel="EPD-770"))
    c = data["content"]
    assert c["direction"] == "portrait" and (c["width"], c["height"]) == ("1600px", "1200px")
    assert c["printDirection"] == "up"
    for it in c["items"]:
        assert px(it["left"]) + px(it["width"]) <= 1200 and px(it["top"]) + px(it["height"]) <= 1600


async def test_spec_errors(app):
    with pytest.raises(ToolError, match="does not exist"):
        await compose(app, spec({"column": [{"text": "{{Nope}}"}]}))
    with pytest.raises(ToolError, match="exactly one of"):
        await compose(app, spec({"column": [{"text": "a", "barcode": "b"}]}))
    with pytest.raises(ToolError, match="unknown panel_type"):
        await compose(app, spec({"text": "x"}, panel="EPD-999"))
    with pytest.raises(ToolError, match="one field"):
        await compose(app, spec({"text": "{{Name}} {{Price}}"}))
    with pytest.raises(ToolError, match="bleed"):
        await compose(app, spec({"column": [{"row": [{"text": "x", "bleed": True}]}]}))


async def test_compose_preview_image(app):
    res = _blocks(await app.call_tool("compose_template", {"spec": spec({"text": "{{Name}}", "role": "title"})}))
    data = json.loads(res[0].text)
    assert data["preview"]["size"] == "296x128"
    assert any(b.type == "image" for b in res)


async def test_design_guide(app):
    res = _blocks(await app.call_tool("get_design_guide", {"panel_type": "EPD-770"}))
    data = json.loads(res[0].text)
    assert set(data["examples"]) == set(guide.EXAMPLES)
    assert data["theme"]["portrait"]["body_px"] > data["theme"]["landscape"]["body_px"] * 0  # both present
    assert data["theme"]["landscape"]["min_font_px"] == 36
    with pytest.raises(ToolError):
        await app.call_tool("get_design_guide", {"example": "nope"})


async def test_prompt_and_resources(app):
    prompts = await app.list_prompts()
    assert [p.name for p in prompts] == ["design_template"]
    msg = await app.get_prompt("design_template", {"requirement": "牛奶價格標"})
    assert "牛奶價格標" in msg.messages[0].content.text
    uris = {str(r.uri) for r in await app.list_resources()}
    assert {"esl://guide/design", "esl://guide/layout-spec", "esl://guide/examples"} <= uris


async def test_field_image_keeps_its_aspect(app):
    # the fake gallery picture is 40x10
    data = await compose(app, spec({"row": [{"image": "{{Image}}"}, {"text": "{{Desc}}"}]}, group="ChipOrder"))
    img = next(it for it in data["content"]["items"] if it["type"] == "eslImage")
    assert abs(px(img["width"]) / px(img["height"]) - 4) < 0.15
    assert any("aspect 4.0" in n for n in data["compose_notes"])


@needs_font
async def test_local_text_is_not_antialiased(deps):
    """Java2D's default (the server sets no hints) draws text without anti-aliasing. A FULL-color panel is
    not quantized, so only the pure text and background colors may appear."""
    from esl_mcp.context import build_context
    from esl_mcp.render import render
    from fake_esl import text_item
    content = {"name": "T", "value": "EPD-765", "direction": "landscape", "itemGroup": "ChipOrder",
               "width": "3200px", "height": "1800px", "backgroundcolor": "#ffffff",
               "items": [text_item("Desc", 100, 100, 2000, 200, 120)]}
    ctx = await build_context(deps.client, deps.fonts, content)
    img, _ = render(ctx, ctx.samples[0][1], {})
    assert {c for _, c in img.getcolors(1 << 22)} == {(0, 0, 0), (255, 255, 255)}
