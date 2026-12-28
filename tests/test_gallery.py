"""Uploading pictures to an item group's Gallery: request_upload_images -> confirm_action."""

from __future__ import annotations

import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image


def _json(res) -> dict:
    return json.loads((res[0] if isinstance(res, tuple) else res)[0].text)


async def call(app, tool, **kw):
    return _json(await app.call_tool(tool, kw))


def pic(folder, name, size=(64, 32), fmt=None):
    path = folder / name
    Image.new("RGB", size, (10, 120, 200)).save(path, fmt)
    return path


async def test_folder_upload_in_two_steps(app, fake, tmp_path):
    pic(tmp_path, "milk.jpg", fmt="JPEG")
    pic(tmp_path, "阿里山-1.png")
    (tmp_path / "notes.txt").write_text("not a picture")          # ignored: not an image extension
    req = await call(app, "request_upload_images", item_group="Demo", paths=[str(tmp_path)])
    assert not any(w.get("images") for w in fake.writes)          # step 1 uploads nothing
    s = req["summary"]
    assert (s["files"], s["replaces"], s["action"]) == (2, [], "Add pictures to the Gallery")
    assert any("not named by any item" in w for w in req["warnings"])   # items name milk.png, not these
    done = await call(app, "confirm_action", confirm_token=req["confirm_token"])
    assert done["uploaded"] == 2 and done["missing_after_upload"] == []
    assert {"milk.jpg", "阿里山-1.png"} <= set(fake.gallery["Demo"])     # UTF-8 names survive
    assert fake.gallery_data[("Demo", "milk.jpg")] == (tmp_path / "milk.jpg").read_bytes()


async def test_pictures_named_by_items_are_matched(app, fake, tmp_path):
    fake.gallery["Demo"] = []
    req = await call(app, "request_upload_images", item_group="Demo", paths=[str(pic(tmp_path, "milk.png"))])
    assert req["summary"]["named_by_items"] == 1 and req["warnings"] == []


async def test_existing_names_need_replace_and_update_mode(app, tmp_path):
    path = str(pic(tmp_path, "milk.png"))
    with pytest.raises(ToolError, match="would be replaced"):
        await call(app, "request_upload_images", item_group="Demo", paths=[path])
    with pytest.raises(ToolError, match="ESL_WRITE=update"):
        await call(app, "request_upload_images", item_group="Demo", paths=[path], replace=True)


@pytest.mark.parametrize("write_mode", ["update"])
async def test_replace_in_update_mode(app, fake, tmp_path):
    req = await call(app, "request_upload_images", item_group="Demo", paths=[str(pic(tmp_path, "milk.png"))],
                     replace=True)
    assert req["summary"]["replaces"] == ["milk.png"] and req["summary"]["action"].startswith("Replace")
    done = await call(app, "confirm_action", confirm_token=req["confirm_token"])
    assert done["uploaded"] == 1


async def test_bad_files_are_refused(app, tmp_path):
    (tmp_path / "fake.png").write_text("not a picture")
    pic(tmp_path, "50%off.png")
    pic(tmp_path, "a+b.png")
    gif = pic(tmp_path, "anim.gif", fmt="GIF")
    with pytest.raises(ToolError) as ex:
        await call(app, "request_upload_images", item_group="Demo",
                    paths=[str(tmp_path / "fake.png"), str(tmp_path / "50%off.png"), str(tmp_path / "a+b.png"),
                           str(gif), "relative.png", str(tmp_path / "missing.png")])
    msg = str(ex.value)
    for part in ("fake.png: not a readable image", "50%off.png: the server mangles", "a+b.png", "anim.gif: only",
                 "relative.png: path must be absolute", "no such file"):
        assert part in msg


async def test_group_must_have_items(app, tmp_path):
    with pytest.raises(ToolError, match="upload the item data first"):
        await call(app, "request_upload_images", item_group="Nope", paths=[str(pic(tmp_path, "x.png"))])


async def test_same_name_twice_is_refused(app, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    with pytest.raises(ToolError, match="given twice"):
        await call(app, "request_upload_images", item_group="Demo",
                    paths=[str(pic(a, "Same.png")), str(pic(b, "same.png"))])


async def test_file_changed_after_request_is_not_uploaded(app, fake, tmp_path):
    path = pic(tmp_path, "new.png")
    req = await call(app, "request_upload_images", item_group="Demo", paths=[str(path)])
    pic(tmp_path, "new.png", size=(10, 10))
    with pytest.raises(ToolError, match="changed or disappeared"):
        await call(app, "confirm_action", confirm_token=req["confirm_token"])
    assert "new.png" not in fake.gallery["Demo"]


async def test_partial_failure_is_reported(app, fake, tmp_path):
    pic(tmp_path, "ok.png")
    pic(tmp_path, "bad.png")
    fake.image_upload_fails = {"bad.png"}
    req = await call(app, "request_upload_images", item_group="Demo", paths=[str(tmp_path)])
    done = await call(app, "confirm_action", confirm_token=req["confirm_token"])
    assert done["uploaded"] == 1 and done["missing_after_upload"] == ["bad.png"]
    assert "bad.png" in done["server_errors"][0]


async def test_many_files_go_in_batches(app, fake, tmp_path):
    for i in range(45):
        pic(tmp_path, f"p{i:02}.png", size=(8, 8))
    req = await call(app, "request_upload_images", item_group="Demo", paths=[str(tmp_path)])
    done = await call(app, "confirm_action", confirm_token=req["confirm_token"])
    assert done["uploaded"] == 45 and done["requests"] == 3


@pytest.mark.parametrize("write_mode", ["off"])
async def test_no_upload_tool_when_read_only(app):
    assert "request_upload_images" not in {t.name for t in await app.list_tools()}
