"""Deleting templates and item data: request_delete_* -> confirm_action, against the fake server."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError


@pytest.fixture
def delete_on() -> bool:
    return True


def _blocks(res):
    return res[0] if isinstance(res, tuple) else res


def _json(res) -> dict:
    return json.loads(_blocks(res)[0].text)


async def call(app, tool, **kw):
    return _json(await app.call_tool(tool, kw))


async def confirm(app, token):
    return await call(app, "confirm_action", confirm_token=token)


# ---- templates -----------------------------------------------------------------------

async def test_delete_template_two_steps_with_backup(app, fake):
    res = _blocks(await app.call_tool("request_delete_template", {"template": "Logo"}))
    req = json.loads(res[0].text)
    assert fake.writes == []                                   # step 1 deletes nothing
    s = req["summary"]
    assert (s["tid"], s["name"], s["labels_using"]) == (2, "Logo", []) and "cannot undo" in s["action"]
    assert "ONLY after the user" in req["instruction"]
    assert any(b.type == "image" for b in res)                 # the server's preview of what goes away
    done = await confirm(app, req["confirm_token"])
    assert done["deleted"] is True and 2 not in fake.templates
    backup = json.loads(Path(done["backup_file"]).read_text(encoding="utf-8"))
    assert backup["name"] == "Logo" and backup["items"][0]["type"] == "eslImage"   # importable template JSON
    with pytest.raises(ToolError, match="unknown, already used, or expired"):
        await confirm(app, req["confirm_token"])


async def test_template_in_use_is_refused_unless_allowed(app, fake):
    with pytest.raises(ToolError, match="used by 2 label"):
        await call(app, "request_delete_template", template="1")
    req = await call(app, "request_delete_template", template="1", allow_in_use=True)
    assert req["summary"]["labels_using"] == ["EPD-Tag-0001", "EPD-Tag-0002"] and req["warnings"]
    await confirm(app, req["confirm_token"])
    assert 1 not in fake.templates


async def test_similar_names_are_listed(app, fake):
    fake.templates[9] = {**fake.templates[2], "tid": 9, "name": "Logo-v2",
                         "content": {**fake.templates[2]["content"], "name": "Logo-v2"}}
    req = await call(app, "request_delete_template", template="Logo")
    assert req["summary"]["similar_names_kept"] == ["Logo-v2"]


async def test_template_changed_or_newly_used_after_the_request_is_kept(app, fake):
    req = await call(app, "request_delete_template", template="Logo")
    fake.templates[2]["content"] = {**fake.templates[2]["content"], "backgroundcolor": "#000000"}
    with pytest.raises(ToolError, match="changed since the request"):
        await confirm(app, req["confirm_token"])
    req = await call(app, "request_delete_template", template="Logo")
    fake.tags.append({"did": 9, "name": "EPD-Tag-0009", "template": {"tid": 2, "name": "Logo"}})
    with pytest.raises(ToolError, match="used by 1 label"):
        await confirm(app, req["confirm_token"])
    assert 2 in fake.templates and not any(w["method"] == "DELETE" for w in fake.writes)


async def test_ftp_error_after_the_row_is_gone_counts_as_deleted(app, fake):
    req = await call(app, "request_delete_template", template="Poster")
    fake.ftp_fails = True
    done = await confirm(app, req["confirm_token"])
    assert done["deleted"] is True and "FTP" in done["server_error_after_delete"]


async def test_database_error_is_reported(app, fake):
    req = await call(app, "request_delete_template", template="Poster")
    fake.db_fails = True
    with pytest.raises(ToolError, match="did not delete"):
        await confirm(app, req["confirm_token"])
    assert 3 in fake.templates


# ---- items ---------------------------------------------------------------------------

async def test_delete_some_items(app, fake):
    req = await call(app, "request_delete_items", item_group="ChipOrder", codes=["634-JG12B500FGM48C"])
    s = req["summary"]
    assert (s["items_to_delete"], s["items_in_group"], s["action"].startswith("Delete items")) == (1, 3, True)
    assert fake.writes == []
    done = await confirm(app, req["confirm_token"])
    assert done["deleted"] == 1 and done["items_left_in_group"] == 2 and done["still_on_server"] == []
    assert fake.writes[-1]["items"] == {"items": [{"iid": 2}]}
    backup = json.loads(Path(done["backup_file"]).read_text(encoding="utf-8"))
    assert backup[0]["code"] == "634-JG12B500FGM48C" and "Desc" in backup[0]["fields"]


async def test_delete_whole_group_warns_about_bound_templates(app, fake):
    req = await call(app, "request_delete_items", item_group="ChipOrder")
    s = req["summary"]
    assert s["action"].startswith("Delete the WHOLE item group") and s["items_to_delete"] == 3
    assert "Good" in s["templates_bound_to_group"] and any("no items left" in w for w in req["warnings"])
    await confirm(app, req["confirm_token"])
    assert not any(i["name"] == "ChipOrder" for i in fake.items)
    assert any(i["name"] == "Demo" for i in fake.items)       # other groups untouched


async def test_items_shown_on_labels_are_refused_unless_allowed(app, fake):
    with pytest.raises(ToolError, match="used by 1 label"):
        await call(app, "request_delete_items", item_group="Demo", codes=["D-100"])
    req = await call(app, "request_delete_items", item_group="Demo", codes=["D-200"])   # not on a label
    assert req["summary"]["labels_using"] == []
    req = await call(app, "request_delete_items", item_group="Demo", codes=["D-100"], allow_in_use=True)
    assert req["summary"]["labels_using"] == ["EPD-Tag-0001"]


async def test_bad_item_requests(app):
    with pytest.raises(ToolError, match="has no items"):
        await call(app, "request_delete_items", item_group="Nope")
    with pytest.raises(ToolError, match="not in group"):
        await call(app, "request_delete_items", item_group="ChipOrder", codes=["D-200"])
    with pytest.raises(ToolError, match="codes is empty"):
        await call(app, "request_delete_items", item_group="ChipOrder", codes=[])


async def test_items_changed_after_the_request_are_kept(app, fake):
    req = await call(app, "request_delete_items", item_group="ChipOrder", codes=["634-JG12B500FGM48C"])
    next(i for i in fake.items if i["code"] == "634-JG12B500FGM48C")["content"] = json.dumps({"Desc": "new"})
    with pytest.raises(ToolError, match="changed since the request"):
        await confirm(app, req["confirm_token"])
    req = await call(app, "request_delete_items", item_group="ChipOrder")
    fake.items.append({**fake.items[0], "iid": 99, "code": "NEW-1"})
    with pytest.raises(ToolError, match="gained items"):
        await confirm(app, req["confirm_token"])
    assert not any(w["method"] == "DELETE" for w in fake.writes)


# ---- registration ---------------------------------------------------------------------

async def test_delete_tools_only_with_esl_delete(app):
    names = {t.name for t in await app.list_tools()}
    assert {"request_delete_template", "request_delete_items", "request_delete_images", "request_delete_font"} <= names
    confirm_tool = next(t for t in await app.list_tools() if t.name == "confirm_action")
    assert confirm_tool.annotations.destructiveHint is True


@pytest.mark.parametrize("delete_on", [False])
async def test_no_delete_tools_by_default(app):
    names = {t.name for t in await app.list_tools()}
    assert not names & {"request_delete_template", "request_delete_items", "request_delete_font"}


def test_instructions_mention_delete_only_when_on():
    from esl_mcp.server import instructions_for
    assert "request_delete_template" in instructions_for("create", True)
    assert "request_delete_template" not in instructions_for("create", False)
    assert "request_delete_template" not in instructions_for("off", True)


# ---- Gallery pictures -----------------------------------------------------------------

async def test_delete_unused_pictures_with_backup(app, fake):
    fake.gallery["Demo"] = ["milk.png", "old-1.jpg", "old-2.jpg"]
    req = await call(app, "request_delete_images", item_group="Demo", files=["old-1.jpg", "old-2.jpg"])
    s = req["summary"]
    assert (s["files_to_delete"], s["files_in_gallery"], s["named_by_items"]) == (2, 3, {})
    assert not any(w.get("images") for w in fake.writes)
    done = await confirm(app, req["confirm_token"])
    assert done["deleted"] == 2 and done["still_in_gallery"] == [] and fake.gallery["Demo"] == ["milk.png"]
    assert sorted(p.name for p in Path(done["backup_folder"]).iterdir()) == ["old-1.jpg", "old-2.jpg"]


async def test_pictures_named_by_items_are_refused_unless_allowed(app, fake):
    with pytest.raises(ToolError, match="still named by 3 item"):
        await call(app, "request_delete_images", item_group="Demo", files=["milk.png"])
    req = await call(app, "request_delete_images", item_group="Demo", files=["milk.png"], allow_in_use=True)
    assert req["summary"]["labels_affected"] == ["EPD-Tag-0001"] and req["warnings"]
    assert sorted(req["summary"]["named_by_items"]["milk.png"]) == ["D-100", "D-200", "D-3000-XL"]


async def test_whole_gallery_and_bad_names(app, fake):
    fake.gallery["ChipOrder"] = ["spare.png", "a+b.png"]
    with pytest.raises(ToolError, match="delete a different file"):
        await call(app, "request_delete_images", item_group="ChipOrder")
    fake.gallery["ChipOrder"] = ["spare.png"]
    req = await call(app, "request_delete_images", item_group="ChipOrder")
    assert req["summary"]["action"].startswith("Delete EVERY picture")
    with pytest.raises(ToolError, match="case-sensitive"):
        await call(app, "request_delete_images", item_group="ChipOrder", files=["SPARE.png"])
    with pytest.raises(ToolError, match="has no pictures"):
        await call(app, "request_delete_images", item_group="Nope")


async def test_server_saying_true_but_keeping_a_picture_is_reported(app, fake):
    fake.gallery["ChipOrder"] = ["spare.png", "keep.png"]
    fake.image_delete_sticks = {"keep.png"}
    req = await call(app, "request_delete_images", item_group="ChipOrder")
    done = await confirm(app, req["confirm_token"])
    assert done["deleted"] == 1 and done["still_in_gallery"] == ["keep.png"]


async def test_picture_named_after_the_request_is_kept(app, fake):
    fake.gallery["ChipOrder"] = ["spare.png"]
    req = await call(app, "request_delete_images", item_group="ChipOrder", files=["spare.png"])
    item = next(i for i in fake.items if i["name"] == "ChipOrder")
    item["content"] = json.dumps({**json.loads(item["content"]), "Image": "spare.png"})
    with pytest.raises(ToolError, match="items now name"):
        await confirm(app, req["confirm_token"])
    assert fake.gallery["ChipOrder"] == ["spare.png"]


async def test_each_delete_gets_its_own_backup(app, fake):
    fake.gallery["ChipOrder"] = ["a.png", "b.png"]
    r1 = await call(app, "request_delete_images", item_group="ChipOrder", files=["a.png"])
    r2 = await call(app, "request_delete_images", item_group="ChipOrder", files=["b.png"])
    d1, d2 = await confirm(app, r1["confirm_token"]), await confirm(app, r2["confirm_token"])
    assert d1["backup_folder"] != d2["backup_folder"]
    assert [p.name for p in Path(d2["backup_folder"]).iterdir()] == ["b.png"]


# ---- fonts ----------------------------------------------------------------------------

def _add_font(fake, fid=10, name="Test Sans TC Bold", filename="TestSansTC-Bold.ttf", data=b"FONTDATA"):
    fake.fonts.append({"fid": fid, "name": name, "filename": filename, "description": "Google Fonts", "embedded": False})
    fake.font_files[fid] = data


def _use_font(fake, tid, name):
    c = fake.templates[tid]["content"]
    c = json.loads(c) if isinstance(c, str) else c
    for it in c["items"]:
        if "fontfamily" in it:
            it["fontfamily"] = f'"{name}", "{name}", "{name}"'
            break
    else:
        raise AssertionError("template has no text element")
    fake.templates[tid]["content"] = c


async def test_delete_unused_font_with_backup(app, fake, deps):
    _add_font(fake)
    req = await call(app, "request_delete_font", font="Test Sans TC Bold")
    assert not any(w["method"] == "DELETE" for w in fake.writes)          # step 1 deletes nothing
    s = req["summary"]
    assert (s["fid"], s["file"], s["templates_using"]) == (10, "TestSansTC-Bold.ttf", {})
    assert "Noto Sans TC" in s["built_in_fonts_kept"] and req["warnings"] == []
    done = await confirm(app, req["confirm_token"])
    assert done["deleted"] is True and {"method": "DELETE", "fid": 10} in fake.writes
    assert all(f["fid"] != 10 for f in fake.fonts)
    backup = Path(done["backup_file"])
    assert backup.read_bytes() == b"FONTDATA" and json.loads((backup.parent / "font.json").read_text("utf-8"))["fid"] == 10


async def test_delete_font_by_fid(app, fake):
    _add_font(fake, fid=11, name="Oswald Bold", filename="Oswald-Bold.ttf")
    req = await call(app, "request_delete_font", font="11")
    assert req["summary"]["name"] == "Oswald Bold"


@pytest.mark.parametrize("font", ["Noto Sans TC", "noto sans tc", "1", "Open Sans", "3"])
async def test_built_in_fonts_are_never_deleted(app, fake, font):
    with pytest.raises(ToolError, match="built-in"):
        await call(app, "request_delete_font", font=font)
    assert not any(w["method"] == "DELETE" for w in fake.writes)


async def test_built_in_name_protected_even_if_server_says_not_embedded(app, fake):
    fake.fonts.append({"fid": 12, "name": "Noto Serif TC", "filename": "NotoSerifCJKtc-Regular.otf", "embedded": False})
    with pytest.raises(ToolError, match="built-in"):
        await call(app, "request_delete_font", font="Noto Serif TC")


async def test_font_without_embedded_flag_is_protected(app, fake):
    fake.fonts.append({"fid": 13, "name": "Mystery", "filename": "m.ttf"})
    with pytest.raises(ToolError, match="does not say"):
        await call(app, "request_delete_font", font="Mystery")


async def test_font_used_by_template_refused_unless_allowed(app, fake):
    _add_font(fake)
    _use_font(fake, 1, "Test Sans TC Bold")                     # template Good is shown on EPD-Tag-0001
    with pytest.raises(ToolError, match=r"used by 1 template.*Good.*2 label"):
        await call(app, "request_delete_font", font="Test Sans TC Bold")
    req = await call(app, "request_delete_font", font="Test Sans TC Bold", allow_in_use=True)
    assert req["summary"]["templates_using"] == {"Good": 1} and "Noto Sans TC" in req["warnings"][0]
    done = await confirm(app, req["confirm_token"])
    assert done["deleted"] is True


async def test_font_used_after_request_is_not_deleted(app, fake):
    _add_font(fake)
    req = await call(app, "request_delete_font", font="Test Sans TC Bold")
    _use_font(fake, 1, "Test Sans TC Bold")
    with pytest.raises(ToolError, match="nothing was deleted"):
        await confirm(app, req["confirm_token"])
    assert any(f["fid"] == 10 for f in fake.fonts)


async def test_font_replaced_after_request_is_not_deleted(app, fake):
    _add_font(fake)
    req = await call(app, "request_delete_font", font="Test Sans TC Bold")
    fake.fonts[-1]["filename"] = "Other.ttf"
    with pytest.raises(ToolError, match="changed or is gone"):
        await confirm(app, req["confirm_token"])


async def test_font_ftp_error_after_row_is_gone_counts_as_deleted(app, fake):
    _add_font(fake)
    req = await call(app, "request_delete_font", font="Test Sans TC Bold")
    fake.font_ftp_fails = True
    done = await confirm(app, req["confirm_token"])
    assert done["deleted"] is True and "server_error_after_delete" in done


async def test_unknown_font(app):
    with pytest.raises(ToolError, match="no font"):
        await call(app, "request_delete_font", font="Nope")
