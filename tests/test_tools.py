"""Tools through the MCP layer (FastMCP.call_tool), against the fake server."""

from __future__ import annotations

import base64
import io
import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image

from fake_esl import good_template


def _blocks(res):
    return res[0] if isinstance(res, tuple) else res


def _json(res) -> dict:
    return json.loads(_blocks(res)[0].text)


def _image(res, n=1) -> Image.Image:
    block = [b for b in _blocks(res) if b.type == "image"][n - 1]
    return Image.open(io.BytesIO(base64.b64decode(block.data)))


READ_TOOLS = {"list_panel_types", "list_fonts", "list_item_groups", "get_items", "list_templates",
              "get_template", "validate_template", "render_preview", "get_design_guide", "compose_template", "load_image",
              "search_google_fonts", "preview_google_fonts"}


async def test_only_confirm_action_writes(app):
    tools = await app.list_tools()
    names = {t.name for t in tools}
    assert names == READ_TOOLS | {"request_save_template", "request_upload_items", "request_upload_images",
                                  "request_install_google_font",
                     "confirm_action"}
    writers = {t.name for t in tools if not (t.annotations and t.annotations.readOnlyHint)}
    assert writers == {"confirm_action"}


async def test_list_panel_types_filter(app):
    data = _json(await app.call_tool("list_panel_types", {"query": "RBW"}))
    assert [p["type"] for p in data["panel_types"]] == ["EPD-232", "EPD-304"]  # "RBWY" matches too
    p = data["panel_types"][0]
    assert p["allowed_colors"] == ["#ffffff", "#000000", "#ff0000"] and p["canvas_portrait"] == "128x296"


async def test_list_item_groups_reports_fields_and_lengths(app):
    data = _json(await app.call_tool("list_item_groups", {}))
    g = data["item_groups"][0]
    assert g["item_group"] == "ChipOrder" and g["items"] == 3
    fields = {f["name"]: f for f in g["fields"]}
    assert fields["Amount"]["type"] == "int"
    assert fields["Part No"]["max_length"] == len("771-FS32K146HNT0VLLGG")


async def test_get_items_and_templates(app):
    items = _json(await app.call_tool("get_items", {"item_group": "ChipOrder", "limit": 2}))
    assert len(items["items"]) == 2 and items["items"][0]["item_code"] == "771-FS32K148UAT0VLQT"
    tpl = _json(await app.call_tool("list_templates", {"panel_type": "epd-232"}))
    assert {t["name"] for t in tpl["templates"]} == {"Good", "Logo"}


async def test_get_template_hides_inline_images_and_validate_accepts_tokens(app):
    rec = _json(await app.call_tool("get_template", {"template": "Logo"}))
    sample = rec["content"]["items"][0]["sample"]
    assert sample.startswith("blob:") and "note" in rec
    report = _json(await app.call_tool("validate_template", {"content": rec["content"]}))
    assert "SAMPLE_MISSING" not in {i["code"] for i in report["issues"]}
    res = await app.call_tool("render_preview", {"content": rec["content"]})
    assert _image(res).size[0] >= 296


async def test_unknown_blob_token_is_an_error(app):
    c = good_template()
    c["items"].append({"type": "eslImage", "value": "__userDefined__", "sample": "blob:000000000000",
                       "left": "0px", "top": "0px", "width": "10px", "height": "10px"})
    with pytest.raises(ToolError, match="get_template again"):
        await app.call_tool("validate_template", {"content": c})


async def test_validate_saved_template_by_id(app):
    report = _json(await app.call_tool("validate_template", {"template": "1"}))
    assert report["panel"].startswith("EPD-232")


async def test_render_draft_locally(app):
    res = await app.call_tool("render_preview", {"content": json.dumps(good_template()), "item_code":
                                                 "771-FS32K146HNT0VLLGG"})
    info = _json(res)
    assert info["source"] == "local" and info["item_code"] == "771-FS32K146HNT0VLLGG"
    img = _image(res)
    assert img.size == (296 * 2, 128 * 2)  # small labels are enlarged
    colors = {c for _, c in img.convert("RGB").getcolors(1 << 20)}
    assert colors <= {(255, 255, 255), (0, 0, 0), (255, 0, 0)}  # mapped to the RBW panel


async def test_render_saved_template_uses_server_preview(app, fake):
    res = await app.call_tool("render_preview", {"template": "Good", "item_code": "634-JG12B500FGM48C"})
    info = _json(res)
    assert info["source"] == "server"
    assert any("/templates/preview/image/Good/634-JG12B500FGM48C" in str(r.url) for r in fake.requests)
    assert all(r.headers["accept"] == "*/*" for r in fake.requests if "/preview/" in str(r.url))


async def test_portrait_server_preview_is_turned_upright(app):
    res = await app.call_tool("render_preview", {"template": "Poster"})
    info = _json(res)
    assert info["rotated_upright"] is True
    w, h = _image(res).size
    assert h > w


async def test_compare_local_returns_two_images(app):
    res = await app.call_tool("render_preview", {"template": "Good", "compare_local": True})
    assert len([b for b in _blocks(res) if b.type == "image"]) == 2


async def test_render_preview_argument_checks(app):
    with pytest.raises(ToolError, match="exactly one"):
        await app.call_tool("render_preview", {})
    with pytest.raises(ToolError, match="no template named"):
        await app.call_tool("render_preview", {"template": "Nope"})
