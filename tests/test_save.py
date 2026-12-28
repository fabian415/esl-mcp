"""Saving templates: request_save_template -> confirm_action, against the fake server."""

from __future__ import annotations

import base64
import copy
import io
import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image

from esl_mcp.confirm import ConfirmStore
from esl_mcp.save import check_name, editor_sample_ok, same_content
from esl_mcp.server import instructions_for
from fake_esl import FONT_PATH, PANELS, good_template, text_item

needs_font = pytest.mark.skipif(FONT_PATH is None, reason="no TrueType font for text measurement")


def _blocks(res):
    return res[0] if isinstance(res, tuple) else res


def _json(res) -> dict:
    return json.loads(_blocks(res)[0].text)


def _images(res) -> list[Image.Image]:
    return [Image.open(io.BytesIO(base64.b64decode(b.data))) for b in _blocks(res) if b.type == "image"]


async def request(app, content, **kw):
    res = await app.call_tool("request_save_template", {"content": content, **kw})
    return _json(res), _images(res)


async def confirm(app, token):
    res = await app.call_tool("confirm_action", {"confirm_token": token})
    return _json(res), _images(res)


def stored(fake, name) -> dict:
    t = next(t for t in fake.templates.values() if t["name"] == name)
    return json.loads(t["content"]) if isinstance(t["content"], str) else t["content"]


# ---- create ----------------------------------------------------------------------

@needs_font
async def test_request_changes_nothing_then_confirm_saves(app, fake):
    req, imgs = await request(app, good_template("Shelf A"))
    assert fake.writes == []                         # step 1 never writes
    assert req["confirm_token"] and "ONLY after the user explicitly agrees" in req["instruction"]
    s = req["summary"]
    assert s["action"] == "Create a new template" and s["name"] == "Shelf A" and s["panel_type"] == "EPD-232"
    assert s["fields_shown"] == ["Amount", "Desc", "Part No", "Url"]
    assert len(imgs) == 1                            # local preview of what will be saved

    res, imgs = await confirm(app, req["confirm_token"])
    assert res["saved"] is True and res["stored_unchanged"] is True
    assert res["tid"] == max(fake.templates) and len(imgs) == 1  # the server's own preview
    body = fake.writes[0]["body"]["templates"][0]
    assert body["name"] == "Shelf A" and body["paneltype"] == "EPD-232" and body["itemgroup"] == "ChipOrder"
    assert isinstance(body["content"], str)          # content travels as a JSON string, like the editor's

    c = stored(fake, "Shelf A")
    assert c["name"] == "Shelf A"
    assert all(it.get("id") and it.get("show") for it in c["items"])
    qr = next(it for it in c["items"] if it["type"] == "eslQrcode")
    assert qr["sample"] == "https://e.co/1"          # the editor draws codes from a real value


@needs_font
async def test_token_is_single_use(app, fake):
    req, _ = await request(app, good_template("Once"))
    await confirm(app, req["confirm_token"])
    with pytest.raises(ToolError, match="unknown, already used, or expired"):
        await confirm(app, req["confirm_token"])
    with pytest.raises(ToolError, match="unknown"):
        await confirm(app, "made-up")
    assert len(fake.writes) == 1


def test_tokens_expire():
    now = [0.0]
    store = ConfirmStore(ttl_sec=60, clock=lambda: now[0])
    token = store.issue("save_template", {})
    now[0] = 61
    with pytest.raises(KeyError):
        store.consume(token)


async def test_existing_name_is_refused(app, fake):
    with pytest.raises(ToolError, match="already exists"):
        await request(app, good_template("Good"))
    assert fake.writes == []


async def test_replace_needs_update_mode(app, fake):
    with pytest.raises(ToolError, match="turned off"):
        await request(app, good_template("Good"), replace="Good")


@pytest.mark.parametrize("name", ["", "   ", "a/b", "50%", "x" * 101, "tab\tname"])
def test_bad_names(name):
    with pytest.raises(ValueError):
        check_name(name)


async def test_name_argument_overrides_content_name(app, fake):
    req, _ = await request(app, good_template("Draft"), name="  Final v2 ")
    assert req["summary"]["name"] == "Final v2"


@needs_font
async def test_validation_errors_block(app, fake):
    c = good_template("Broken")
    c["items"][1]["fontsize"] = 14                   # the server reads it with getString() and fails
    with pytest.raises(ToolError, match="fix these validation errors"):
        await request(app, c)


@needs_font
async def test_label_html_blocks(app, fake):
    c = good_template("Html")
    c["items"].append(text_item("<b>SALE</b>", 120, 80, 60, 20, kind="eslLabel"))
    with pytest.raises(ToolError, match="LABEL_HTML"):
        await request(app, c)


@needs_font
async def test_fixed_barcode_must_pass_editor_rules(app, fake):
    c = good_template("Ean")
    c["items"].append({"type": "eslBarcode", "value": "__userDefined__", "barcodetype": "ean13",
                       "sample": "471008841234", "left": "100px", "top": "76px", "width": "110px",
                       "height": "50px", "show": "true"})  # 12 digits: the server draws it, the editor refuses
    with pytest.raises(ToolError, match="BARCODE_SAMPLE"):
        await request(app, c)


def test_editor_sample_rules():
    assert editor_sample_ok("ean13", "4710088412348") and not editor_sample_ok("ean13", "471008841234")
    assert editor_sample_ok("int25", "1234") and not editor_sample_ok("int25", "123")
    assert editor_sample_ok("code128", "A" * 80) and not editor_sample_ok("code128", "A" * 81)
    assert not editor_sample_ok("code39", "")


async def test_set_data_limit_on_deploy_panels(app, fake, monkeypatch):
    monkeypatch.setitem(PANELS, "EPD-232", {**PANELS["EPD-232"], "support_deploy_template": True})
    c = good_template("Many")
    c["items"] = [text_item("Desc", 0, i * 4, 10, 4, 4, setData="true") for i in range(31)]
    with pytest.raises(ToolError, match="SET_DATA_LIMIT"):
        await request(app, c)


@needs_font
async def test_ftp_failure_after_save_is_reported_as_saved(app, fake):
    fake.ftp_fails = True
    req, _ = await request(app, good_template("Ftp"))
    res, _ = await confirm(app, req["confirm_token"])
    assert res["saved"] is True and "FTP" in res["server_error_after_save"]


@needs_font
async def test_database_failure_saves_nothing(app, fake):
    fake.db_fails = True
    req, _ = await request(app, good_template("Db"))
    with pytest.raises(ToolError, match="did not save"):
        await confirm(app, req["confirm_token"])
    assert not any(t["name"] == "Db" for t in fake.templates.values())


@needs_font
async def test_name_taken_between_request_and_confirm(app, fake):
    req, _ = await request(app, good_template("Race"))
    fake._store(99, {"name": "Race", "content": json.dumps(good_template("Race"))})
    with pytest.raises(ToolError, match="in the meantime"):
        await confirm(app, req["confirm_token"])
    assert fake.writes == []


# ---- composed templates are made ready for the editor ------------------------------

@needs_font
async def test_composed_template_gets_editor_samples(app, fake):
    spec = {"panel_type": "EPD-304", "item_group": "Demo", "layout": {"row": [
        {"column": [{"text": "{{Name}}", "role": "title"}, {"barcode": "{{Barcode}}", "type": "ean13"}]},
        {"image": "{{Image}}", "width": 60},
    ]}}
    res = _blocks(await app.call_tool("compose_template", {"spec": spec, "preview": False}))
    content = json.loads(res[0].text)["content"]
    req, _ = await request(app, content, name="Composed")
    await confirm(app, req["confirm_token"])
    c = stored(fake, "Composed")
    bc = next(it for it in c["items"] if it["type"] == "eslBarcode")
    assert bc["sample"] == "4710088412348"
    img = next(it for it in c["items"] if it["type"] == "eslImage")
    assert img["itemgroup"] == "Demo"


# ---- overwrite (ESL_WRITE=update) ---------------------------------------------------

@needs_font
@pytest.mark.parametrize("write_mode", ["update"])
async def test_replace_shows_changes_and_labels(app, fake, write_mode):
    c = good_template("Good")
    c["items"] = c["items"][:3]                       # drop Amount and the QR code
    req, _ = await request(app, c, replace="Good")
    s = req["summary"]
    assert s["action"] == "Overwrite an existing template" and s["replaces"]["tid"] == 1
    assert s["labels_using_it"] == 2 and s["changes"]["fields_removed"] == ["Amount", "Url"]
    assert any("2 label(s)" in w for w in req["warnings"])
    res, _ = await confirm(app, req["confirm_token"])
    assert res["tid"] == 1 and fake.writes[0]["method"] == "PUT"
    assert len(stored(fake, "Good")["items"]) == 3


@needs_font
@pytest.mark.parametrize("write_mode", ["update"])
async def test_replace_refuses_when_changed_meanwhile(app, fake, write_mode):
    req, _ = await request(app, good_template("Good"), replace="Good")
    edited = good_template("Good")
    edited["backgroundcolor"] = "#ff0000"
    fake.templates[1]["content"] = edited                 # someone saved in the editor
    with pytest.raises(ToolError, match="changed by someone else"):
        await confirm(app, req["confirm_token"])
    assert fake.writes == []


@pytest.mark.parametrize("write_mode", ["update"])
async def test_rename_onto_another_template_is_refused(app, fake, write_mode):
    with pytest.raises(ToolError, match="already named"):
        await request(app, good_template("Logo"), replace="Good")


@pytest.mark.parametrize("write_mode", ["off"])
async def test_off_mode_has_no_save_tools(app, write_mode):
    names = {t.name for t in await app.list_tools()}
    assert "request_save_template" not in names and "confirm_action" not in names
    assert "read-only" in instructions_for("off")


def test_same_content_reports_differences():
    a = good_template("A")
    b = copy.deepcopy(a)
    b["items"][1]["fontsize"] = "15px"
    ok, problems = same_content(a, json.dumps(b))
    assert not ok and problems == ["items[1] differs in fontsize"]
    assert same_content(a, json.dumps(a)) == (True, [])
