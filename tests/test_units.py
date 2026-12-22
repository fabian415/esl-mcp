"""Pure functions that mirror server behaviour."""

from __future__ import annotations

from esl_mcp.codes import barcode_width, qr_modules
from esl_mcp.fonts import DEFAULT_FONT, css_font_family, parse_font_family
from esl_mcp.panels import canvas_size, min_readable_font, palette
from esl_mcp.schema import BlobStore, field_text, parse_content, parse_show, px, show_passes
from esl_mcp.textlayout import segments

from fake_esl import PANELS


def test_px_follows_server_parsing():
    assert px("12px") == 12
    assert px("12.7px") == 12  # (int) Float.valueOf
    assert px("-3px") == -3
    assert px(12) is None  # getString would throw
    assert px("12") is None
    assert px("abcpx") is None


def test_font_family_rules():
    c = parse_font_family('"Open Sans", "Noto Sans TC", "Noto Serif TC"')
    assert (c.latin, c.cjk, c.other, c.as_written) == ("Open Sans", "Noto Sans TC", "Noto Serif TC", True)
    c = parse_font_family('"Open Sans", "Noto Serif TC"')
    assert (c.latin, c.cjk, c.other) == ("Open Sans", "Noto Serif TC", DEFAULT_FONT)
    c = parse_font_family("Open Sans")  # one name: the server ignores it
    assert c.as_written is False and c.latin == DEFAULT_FONT
    assert css_font_family("Open Sans", "Noto Sans TC") == '"Open Sans", "Noto Sans TC", "Noto Sans TC"'


def test_show_condition_parsing_and_server_quirks():
    assert parse_show("true")[0] == "always"
    assert parse_show(None)[0] == "always"
    assert parse_show("false")[0] == "never"
    assert parse_show("[Amount] > 5") == ("condition", "Amount", ">", "5")
    assert parse_show("Amount > 5")[0] == "invalid"
    assert show_passes("[Amount] > 5", {"Amount": 6})
    assert not show_passes("[Amount] > 5", {"Amount": 2})
    # Java '==' on boxed numbers: works inside the Integer cache, never for larger ints or doubles
    assert show_passes("[Amount] == 6", {"Amount": 6})
    assert not show_passes("[Amount] == 300", {"Amount": 300})
    assert show_passes("[Amount] != 300", {"Amount": 300})
    assert not show_passes("[Price] == 2.5", {"Price": 2.5})
    assert show_passes("[Tag] == SALE", {"Tag": "sale"})  # equalsIgnoreCase
    assert not show_passes("[Missing] > 1", {})


def test_field_text_matches_java_tostring():
    assert field_text({"a": 6}, "a") == "6"
    assert field_text({"a": 6.0}, "a") == "6.0"
    assert field_text({"a": True}, "a") == "true"
    assert field_text({"a": None}, "a") == "null"
    assert field_text({}, "a") is None


def test_blob_store_roundtrip():
    store = BlobStore()
    big = "data:image/png;base64," + "A" * 1000
    content = {"items": [{"type": "eslImage", "sample": big}, {"type": "eslLabel", "value": "x"}]}
    small, n = store.shrink(content)
    assert n == 1 and small["items"][0]["sample"].startswith("blob:")
    assert content["items"][0]["sample"] == big  # original untouched
    back, missing = store.expand(small)
    assert back == content and not missing
    _, missing = BlobStore().expand(small)
    assert missing


def test_parse_content_accepts_record_and_string():
    c = {"name": "x", "items": []}
    assert parse_content(c) is c
    assert parse_content('{"name": "x", "items": []}') == c
    assert parse_content({"tid": 1, "content": c}) == c


def test_barcode_widths_match_zxing():
    # code39: 24 + 1 + 13 * len, + 1 px margin (ChipDemo2 barcode on the live server)
    assert barcode_width("code39", "771-FS32K146HNT0VLLGG") == (24 + 1 + 13 * 21 + 1, None)
    w39, _ = barcode_width("code39", "12345678")
    w128, _ = barcode_width("code128", "12345678")
    assert w128 < w39  # code C packs digit pairs
    assert barcode_width("ean13", "4006381333931") == (96, None)
    assert barcode_width("ean13", "4006381333932")[1]  # bad check digit
    assert barcode_width("ean13", "40063813339")[1]  # too short
    assert barcode_width("int25", "123")[1]  # odd length
    assert barcode_width("pdf417", "x")[1]


def test_qr_modules():
    assert qr_modules("A") == 21  # version 1
    assert qr_modules("https://www.mouser.tw/advantech/featured-products/") > 21
    assert qr_modules("x" * 5000) is None


def test_panel_rules():
    assert palette(PANELS["EPD-232"]) == ["#ffffff", "#000000", "#ff0000"]
    assert palette(PANELS["EPD-765"]) is None
    assert canvas_size(PANELS["EPD-765"], "portrait") == (1800, 3200)
    assert canvas_size(PANELS["EPD-232"], "landscape") == (296, 128)
    assert min_readable_font(PANELS["EPD-232"]) == 10
    assert min_readable_font(PANELS["EPD-765"]) == 43


def test_line_break_segments():
    assert segments("MCU ARM Cortex") == ["MCU ", "ARM ", "Cortex"]
    assert segments("晶片訂單") == ["晶", "片", "訂", "單"]
    assert segments("價格：100元") == ["價", "格：", "100", "元"]
