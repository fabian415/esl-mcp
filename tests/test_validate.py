"""validate() against the fake server: real item data, real (system) font metrics."""

from __future__ import annotations

import copy

import pytest

from esl_mcp.context import build_context
from esl_mcp.validate import validate

from fake_esl import FONT_PATH, good_template, text_item

needs_font = pytest.mark.skipif(FONT_PATH is None, reason="no TrueType font on this machine")


async def check(deps, content, **kw):
    ctx = await build_context(deps.client, deps.fonts, content, **kw)
    return await validate(ctx)


def codes(report, severity=None):
    return {i["code"] for i in report["issues"] if severity is None or i["severity"] == severity}


@needs_font
async def test_good_template_is_clean(deps):
    report = await check(deps, good_template())
    assert report["ok"], report
    assert not codes(report, "warning"), report["issues"]
    assert report["canvas"] == "296x128"


async def test_structure_errors(deps):
    c = good_template()
    c["width"] = "128px"  # swapped
    c["items"][1]["lineWidth"] = 2  # must be a string
    c["items"][2]["value"] = "No Such Field"
    c["items"].append({"type": "eslWidget", "left": "0px", "top": "0px", "width": "1px", "height": "1px"})
    c["items"].append({"type": "eslLabel", "value": "x", "left": 5, "top": "0px", "width": "10px", "height": "10px"})
    report = await check(deps, c)
    assert not report["ok"]
    assert {"SIZE", "NOT_STRING", "FIELD_MISSING", "ITEM_TYPE", "GEOMETRY"} <= codes(report, "error")


async def test_unknown_panel(deps):
    c = good_template(panel="EPD-999")
    report = await check(deps, c)
    assert "PANEL_UNKNOWN" in codes(report, "error")


async def test_colors_the_panel_cannot_show(deps):
    c = good_template(panel="EPD-230")  # black / white only; the template uses red
    report = await check(deps, c)
    off = [i for i in report["issues"] if i["code"] == "OFF_PALETTE"]
    assert off and "#ff0000" in off[0]["message"] and "#000000" in off[0]["message"]  # nearest shown


async def test_invisible_and_low_contrast_text(deps):
    c = good_template()
    c["items"][1]["color"] = "#000000"  # black text on the black header bar
    c["items"].append(text_item("Desc", 8, 100, 100, 20, 12, kind="eslLabel", color="#ffff00"))
    report = await check(deps, c)
    assert "INVISIBLE" in codes(report, "error")
    assert "LOW_CONTRAST" in codes(report, "warning")


@needs_font
async def test_text_overflow_uses_longest_item(deps):
    c = good_template()
    c["items"][2] = text_item("Desc", 8, 30, 120, 18, 14)  # one line high, too narrow for the long description
    report = await check(deps, c)
    issue = next(i for i in report["issues"] if i["code"] == "TEXT_OVERFLOW")
    assert "very long description" in issue["message"]
    assert "wraps to" in issue["message"]


@needs_font
async def test_overlap_between_text_items(deps):
    c = good_template()
    c["items"].append(text_item("Part No", 8, 32, 200, 24, 16))  # on top of Desc
    report = await check(deps, c)
    assert "OVERLAP" in codes(report, "warning")


async def test_barcode_and_qr_sizes(deps):
    c = good_template()
    c["items"].append({"type": "eslBarcode", "value": "Part No", "barcodetype": "code39", "left": "4px",
                       "top": "80px", "width": "150px", "height": "24px", "show": "true"})
    c["items"][4]["width"] = c["items"][4]["height"] = "20px"
    report = await check(deps, c)
    got = codes(report)
    assert {"BARCODE_OVERFLOW", "BARCODE_SHORT", "QR_OVERFLOW"} <= got
    msg = next(i for i in report["issues"] if i["code"] == "BARCODE_OVERFLOW")["message"]
    assert "771-FS32K146HNT0VLLGG" in msg  # the widest value, not the first


async def test_qr_with_too_few_pixels_per_module(deps):
    c = good_template()
    c["items"][4]["value"] = "__userDefined__"
    c["items"][4]["sample"] = "https://www.mouser.tw/advantech/featured-products/"
    report = await check(deps, c)
    assert "QR_SMALL" in codes(report, "warning")


async def test_invalid_barcode_value(deps):
    c = good_template()
    c["items"].append({"type": "eslBarcode", "value": "Part No", "barcodetype": "ean13", "left": "4px",
                       "top": "80px", "width": "150px", "height": "40px", "show": "true"})
    report = await check(deps, c)
    assert "BARCODE_INVALID" in codes(report)


async def test_show_numeric_equality_warning(deps):
    c = good_template()
    c["items"][3]["show"] = "[Amount] == 300"
    report = await check(deps, c)
    issue = next(i for i in report["issues"] if i["code"] == "SHOW_NUMERIC_EQUALITY")
    assert "<=" in issue["fix"]


async def test_font_family_problems(deps):
    c = good_template()
    c["items"][1]["fontfamily"] = "Open Sans"
    c["items"][2]["fontfamily"] = '"Comic Sans", "Noto Sans TC", "Noto Sans TC"'
    report = await check(deps, c)
    assert "FONT_LIST" in codes(report, "warning")
    assert "FONT_UNKNOWN" in codes(report, "error")


async def test_bold_is_reported_as_no_effect(deps):
    c = good_template()
    c["items"][3]["fontweight"] = "bold"
    report = await check(deps, c)
    assert "BOLD_NO_EFFECT" in codes(report, "info")


async def test_out_of_bounds_and_small_font(deps):
    c = good_template()
    c["items"].append(text_item("Desc", 250, 110, 80, 30, 8))
    report = await check(deps, c)
    assert {"OUT_OF_BOUNDS", "FONT_SMALL"} <= codes(report, "warning")


async def test_item_code_is_checked_first(deps):
    report = await check(deps, good_template(), item_code="771-FS32K146HNT0VLLGG")
    assert report["checked_with_items"][0] == "771-FS32K146HNT0VLLGG"


async def test_does_not_mutate_input(deps):
    c = good_template()
    before = copy.deepcopy(c)
    await check(deps, c)
    assert c == before
