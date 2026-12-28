"""Google Fonts: search / preview, and installing a font on the ESL server in two steps."""

from __future__ import annotations

import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from esl_mcp.font_tools import coverage, inspect_font
from esl_mcp.google_fonts import parse_static, pick_static, weights_of
from esl_mcp.theme import make_theme

from fake_esl import FONT_PATH, PANELS, good_template, text_item
from fake_google import CJK, LATIN, MISSING_CJK, build_font

needs_font = pytest.mark.skipif(not FONT_PATH, reason="no TrueType font on this machine (set ESL_TEST_FONT)")


def _blocks(res):
    return res[0] if isinstance(res, tuple) else res


def _json(res) -> dict:
    return json.loads(_blocks(res)[0].text)


async def call(app, tool, **kw):
    return _json(await app.call_tool(tool, kw))


# ---- catalogue -------------------------------------------------------------------------------------

async def test_search_filters_by_script_and_category(app):
    tc = await call(app, "search_google_fonts", script="zh-Hant")
    assert [f["family"] for f in tc["fonts"]] == ["Test Sans TC"]
    assert tc["fonts"][0]["weights"] == [400, 700] and tc["fonts"][0]["scripts"] == ["chinese-traditional", "latin"]
    hand = await call(app, "search_google_fonts", category="handwriting")
    assert [f["family"] for f in hand["fonts"]] == ["Test Script"]
    allf = await call(app, "search_google_fonts")
    assert [f["family"] for f in allf["fonts"]] == ["Test Grotesk", "Test Sans TC", "Test Script"]  # by popularity
    assert allf["fonts"][0]["italic"] is True
    with pytest.raises(ToolError, match="category"):
        await call(app, "search_google_fonts", category="fancy")


async def test_search_exact_name_first_and_metadata_cached(app, google, deps):
    res = await call(app, "search_google_fonts", query="test sans tc")
    assert res["fonts"][0]["family"] == "Test Sans TC"
    await call(app, "search_google_fonts", query="grotesk")
    assert sum(1 for r in google.requests if r.url.path == "/metadata/fonts") == 1
    # a new client reads the disk cache, even offline
    from esl_mcp.google_fonts import GoogleFonts
    google.offline = True
    gf = GoogleFonts(deps.settings.cache_dir, transport=google.transport())
    assert await gf.family("test script")
    await gf.aclose()


async def test_search_reports_installed(app, fake):
    fake.fonts.append({"fid": 9, "filename": "TestGrotesk-Bold.ttf", "name": "Test Grotesk Bold", "embedded": False})
    res = await call(app, "search_google_fonts", query="grotesk")
    assert res["fonts"][0]["installed_as"] == ["Test Grotesk Bold"]


async def test_offline_is_a_clear_error(app, google):
    google.offline = True
    with pytest.raises(ToolError, match="cannot reach Google Fonts"):
        await call(app, "search_google_fonts")


async def test_preview_draws_and_reports_missing(app):
    res = _blocks(await app.call_tool("preview_google_fonts", {"families": ["Test Sans TC", "Test Script", "Nope"],
                                                              "text": "鮮乳 @ " + MISSING_CJK}))
    data = json.loads(res[0].text)
    by = {f["family"]: f for f in data["fonts"]}
    assert by["Test Sans TC"]["missing_in_text"] == {"cjk": MISSING_CJK}
    assert by["Test Script"]["missing_in_text"]["latin"] == "@"
    assert "error" in by["Nope"]
    assert res[1].type == "image"


async def test_preview_uses_nearest_weight(app):
    data = _json(await app.call_tool("preview_google_fonts", {"families": ["Test Script"], "weight": 700}))
    assert data["fonts"][0]["weight"] == 400 and "no Bold" in data["fonts"][0]["note"]


# ---- installing ----------------------------------------------------------------------------------

async def test_install_in_two_steps(app, fake, deps):
    res = _blocks(await app.call_tool("request_install_google_font", {"family": "test sans tc", "weight": 700,
                                                                      "item_group": "Demo"}))
    req = json.loads(res[0].text)
    s = req["summary"]
    assert s["name"] == "Test Sans TC Bold" and s["file"] == "TestSansTC-Bold.ttf"
    assert s["covers"] == "Latin and Chinese" and s["license"] == "SIL Open Font License 1.1"
    assert s["fontfamily_example"] == '"Test Sans TC Bold", "Test Sans TC Bold", "Test Sans TC Bold"'
    assert "bold" in s and res[1].type == "image"
    assert not [w for w in fake.writes if "font" in w]          # nothing installed yet
    done = await call(app, "confirm_action", confirm_token=req["confirm_token"])
    assert done["name"] == "Test Sans TC Bold" and done["file_read_back_identical"] is True
    assert "warning" not in done
    added = fake.fonts[-1]
    assert added["name"] == "Test Sans TC Bold" and added["filename"] == "TestSansTC-Bold.ttf"
    assert added["description"].startswith("Google Fonts: Test Sans TC Bold (SIL Open Font License 1.1)")
    assert deps.fonts.cmap("Test Sans TC Bold") and ord("鮮") in deps.fonts.cmap("Test Sans TC Bold")
    with pytest.raises(ToolError):
        await call(app, "confirm_action", confirm_token=req["confirm_token"])  # single use


async def test_latin_font_example_and_smallest_optical_size(app):
    req = await call(app, "request_install_google_font", family="Test Grotesk", weight=700)
    assert req["summary"]["file"] == "TestGrotesk_18pt-Bold.ttf"
    assert req["summary"]["fontfamily_example"] == '"Test Grotesk Bold", "Noto Sans TC", "Noto Sans TC"'
    assert req["summary"]["covers"] == "Latin"


async def test_install_warns_about_missing_characters(app):
    req = await call(app, "request_install_google_font", family="Test Sans TC", text="特價 " + MISSING_CJK)
    assert any(MISSING_CJK in w and "empty boxes" in w for w in req["warnings"])
    script = await call(app, "request_install_google_font", family="Test Script")
    assert any("ASCII" in w for w in script["warnings"])


async def test_already_installed_is_no_op(app, fake):
    fake.fonts.append({"fid": 9, "filename": "x.ttf", "name": "Test Script", "embedded": False})
    res = await call(app, "request_install_google_font", family="Test Script")
    assert res["already_installed"] is True and "confirm_token" not in res


async def test_refuses_a_file_name_in_use(app, fake):
    fake.fonts.append({"fid": 9, "filename": "TestScript-Regular.ttf", "name": "Script", "embedded": False})
    with pytest.raises(ToolError, match="overwrite"):
        await call(app, "request_install_google_font", family="Test Script")


@pytest.mark.parametrize("kw,match", [
    ({"family": "Nope"}, "not on Google Fonts"),
    ({"family": "Test Script", "weight": 700}, "has no static Bold"),
    ({"family": "Test Script", "weight": 450}, "weight must be"),
    ({"family": "Test Script", "name": "A, B"}, "font name"),
])
async def test_install_refusals(app, kw, match):
    with pytest.raises(ToolError, match=match):
        await call(app, "request_install_google_font", **kw)


async def test_ftp_failure_still_registers_and_warns(app, fake):
    fake.font_ftp_fails = True
    req = await call(app, "request_install_google_font", family="Test Script")
    done = await call(app, "confirm_action", confirm_token=req["confirm_token"])
    assert done["name"] == "Test Script" and "FTP" in done["warning"]


async def test_name_taken_between_request_and_confirm(app, fake):
    req = await call(app, "request_install_google_font", family="Test Script")
    fake.fonts.append({"fid": 9, "filename": "other.ttf", "name": "Test Script", "embedded": False})
    with pytest.raises(ToolError, match="in the meantime"):
        await call(app, "confirm_action", confirm_token=req["confirm_token"])
    assert not [w for w in fake.writes if "font" in w]


@pytest.mark.parametrize("write_mode", ["off"])
async def test_read_only_server_has_search_but_no_install(app):
    names = {t.name for t in await app.list_tools()}
    assert {"search_google_fonts", "preview_google_fonts"} <= names
    assert "request_install_google_font" not in names


# ---- using installed fonts -----------------------------------------------------------------------

@needs_font
async def test_compose_uses_bold_font_for_weight_bold(app):
    req = await call(app, "request_install_google_font", family="Test Sans TC", weight=700)
    await call(app, "confirm_action", confirm_token=req["confirm_token"])
    spec = {"panel_type": "EPD-232", "item_group": "Demo", "theme": {"bold_cjk_font": "Test Sans TC Bold"},
            "layout": {"column": [{"text": "{{Name}}", "role": "title", "weight": "bold"},
                                  {"text": "{{Price}}", "role": "body"}]}}
    res = _json(await app.call_tool("compose_template", {"spec": spec, "preview": False}))
    fams = [it["fontfamily"] for it in res["content"]["items"]]
    assert fams[0] == '"Test Sans TC Bold", "Test Sans TC Bold", "Test Sans TC Bold"'
    assert fams[1] == '"Open Sans", "Noto Sans TC", "Noto Sans TC"'


@needs_font
async def test_compose_warns_when_no_bold_font(app):
    spec = {"panel_type": "EPD-232", "item_group": "Demo",
            "layout": {"column": [{"text": "{{Name}}", "role": "title", "weight": "bold"}]}}
    res = _json(await app.call_tool("compose_template", {"spec": spec, "preview": False}))
    assert any("request_install_google_font" in w for w in res["compose_warnings"])
    assert res["content"]["items"][0]["fontfamily"] == '"Open Sans", "Noto Sans TC", "Noto Sans TC"'


def test_theme_finds_installed_bold_fonts():
    t = make_theme(PANELS["EPD-232"], "landscape", {"Open Sans", "Noto Sans TC", "Noto Sans TC Bold"})
    assert t.bold_family == '"Noto Sans TC Bold", "Noto Sans TC Bold", "Noto Sans TC Bold"'
    t2 = make_theme(PANELS["EPD-232"], "landscape", {"Open Sans", "Noto Sans TC", "Open Sans Bold", "Noto Sans TC Bold"})
    assert t2.bold_family == '"Open Sans Bold", "Noto Sans TC Bold", "Noto Sans TC Bold"'
    assert make_theme(PANELS["EPD-232"], "landscape", {"Open Sans", "Noto Sans TC"}).bold_family is None


@needs_font
async def test_validate_reports_missing_glyphs(app):
    content = good_template()
    content["items"].append(text_item("Price \ue000", 4, 100, 200, 20, kind="eslLabel"))
    res = _json(await app.call_tool("validate_template", {"content": content}))
    codes = [i for i in res["issues"] if i["code"] == "GLYPH_MISSING"]
    assert codes and "\ue000" in codes[0]["message"]


# ---- units ---------------------------------------------------------------------------------------

def test_static_file_parsing():
    assert parse_static("static/Inter_18pt-SemiBoldItalic.ttf", "u").weight == 600
    assert parse_static("static/Inter_18pt-SemiBoldItalic.ttf", "u").italic is True
    assert parse_static("static/Inter_24pt-Italic.ttf", "u").weight == 400
    assert parse_static("Inter-VariableFont_opsz,wght.ttf", "u") is None
    assert parse_static("OFL.txt", "u") is None
    files = [parse_static(f, f) for f in ("static/A_28pt-Bold.ttf", "static/A_18pt-Bold.ttf", "static/A-Regular.ttf")]
    assert pick_static(files, 700, False).opsz == 18
    assert pick_static(files, 300, False) is None


def test_weights_from_dict_or_repr():
    assert weights_of({"fonts": {"700": {}, "400": {}, "400i": {}}}) == ["400", "700", "400i"]
    assert weights_of({"fonts": "{'400': {'thickness': None}, '700i': {'thickness': 4}}"}) == ["400", "700i"]


def test_inspect_refuses_variable_and_web_fonts():
    with pytest.raises(ValueError, match="variable"):
        inspect_font(build_font("V", "Regular", 400, tuple(LATIN), variable=True))
    with pytest.raises(ValueError, match="WOFF"):
        inspect_font(b"wOF2" + b"\0" * 64)
    with pytest.raises(ValueError, match="collection"):
        inspect_font(b"ttcf" + b"\0" * 64)
    facts = inspect_font(build_font("Test Sans TC", "Bold", 700, tuple(CJK)))
    assert facts["family"] == "Test Sans TC" and facts["weight_class"] == 700
    cov = coverage(facts["cmap"], set("Aa 鮮" + MISSING_CJK + "é"))
    assert cov["covers_ascii"] and cov["missing"] == {"cjk": MISSING_CJK, "other": "é"}
