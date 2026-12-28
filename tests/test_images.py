"""load_image: pictures from local files reach the saved template without passing through the model."""

from __future__ import annotations

import base64
import dataclasses
import io
import json

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image

from fake_esl import FONT_PATH, good_template

needs_font = pytest.mark.skipif(FONT_PATH is None, reason="no TrueType font for text measurement")


def _blocks(res):
    return res[0] if isinstance(res, tuple) else res


def _json(res) -> dict:
    return json.loads(_blocks(res)[0].text)


def _image_file(path, size=(296, 128), fmt="PNG", color=(200, 30, 30)):
    Image.new("RGB", size, color).save(path, fmt)
    return str(path)


def _decode(uri: str) -> Image.Image:
    return Image.open(io.BytesIO(base64.b64decode(uri.split(",", 1)[1])))


async def load(app, **kw) -> tuple[dict, list]:
    res = _blocks(await app.call_tool("load_image", kw))
    return json.loads(res[0].text), [b for b in res if b.type == "image"]


async def test_load_image_returns_a_token_and_a_thumbnail(app, deps, tmp_path):
    out, imgs = await load(app, path=_image_file(tmp_path / "bg.png", (1200, 600)))
    assert out["image"].startswith("blob:") and len(out["image"]) < 20
    assert (out["width"], out["height"], out["aspect"], out["format"]) == (1200, 600, 2.0, "png")
    assert len(imgs) == 1
    uri = deps.blobs.resolve(out["image"])
    assert uri.startswith("data:image/png;base64,") and _decode(uri).size == (1200, 600)


async def test_original_jpeg_bytes_are_kept(app, deps, tmp_path):
    path = _image_file(tmp_path / "photo.jpg", fmt="JPEG")
    out, _ = await load(app, path=path)
    uri = deps.blobs.resolve(out["image"])
    assert uri.startswith("data:image/jpeg;base64,")
    assert base64.b64decode(uri.split(",", 1)[1]) == open(path, "rb").read()


async def test_shrinks_to_the_box_and_converts_other_formats(app, deps, tmp_path):
    out, _ = await load(app, path=_image_file(tmp_path / "big.bmp", (2000, 1000), fmt="BMP"), max_width=500)
    assert (out["width"], out["height"], out["resized_from"]) == (500, 250, "2000x1000")
    assert _decode(deps.blobs.resolve(out["image"])).format == "PNG"
    out, _ = await load(app, path=_image_file(tmp_path / "small.png", (100, 50)), max_width=500)
    assert "resized_from" not in out                 # never enlarged


async def test_bad_paths_are_refused(app, deps, tmp_path):
    with pytest.raises(ToolError, match="absolute"):
        await load(app, path="bg.png")
    with pytest.raises(ToolError, match="no such file"):
        await load(app, path=str(tmp_path / "missing.png"))
    (tmp_path / "notes.png").write_text("not a picture")
    with pytest.raises(ToolError, match="not a readable image"):
        await load(app, path=str(tmp_path / "notes.png"))
    allowed = tmp_path / "assets"
    allowed.mkdir()
    deps.settings = dataclasses.replace(deps.settings, image_dirs=[str(allowed)])
    with pytest.raises(ToolError, match="ESL_IMAGE_DIRS"):
        await load(app, path=_image_file(tmp_path / "outside.png"))
    out, _ = await load(app, path=_image_file(allowed / "inside.png"))
    assert out["image"].startswith("blob:")


@needs_font
async def test_background_token_is_saved_as_the_full_picture(app, deps, fake, tmp_path):
    out, _ = await load(app, path=_image_file(tmp_path / "bg.png", (296, 128), color=(255, 0, 0)))
    content = good_template("With background")
    content["items"].insert(0, {"type": "eslImage", "value": "__userDefined__", "left": "0px", "top": "0px",
                                "width": "296px", "height": "128px", "sample": out["image"]})
    preview = _blocks(await app.call_tool("render_preview", {"content": content}))
    assert any(b.type == "image" for b in preview)
    req = _json(await app.call_tool("request_save_template", {"content": content}))
    await app.call_tool("confirm_action", {"confirm_token": req["confirm_token"]})
    saved = next(t for t in fake.templates.values() if t["name"] == "With background")
    saved = json.loads(saved["content"]) if isinstance(saved["content"], str) else saved["content"]
    bg = saved["items"][0]
    assert bg["sample"] == deps.blobs.resolve(out["image"])    # the picture itself, not the token
    assert _decode(bg["sample"]).size == (296, 128)


@needs_font
async def test_compose_accepts_a_loaded_image(app, tmp_path):
    out, _ = await load(app, path=_image_file(tmp_path / "logo.png", (200, 100)))
    spec = {"panel_type": "EPD-232", "item_group": "Demo",
            "layout": {"row": [{"image": out["image"], "aspect": out["aspect"], "width": 80}, {"text": "{{Name}}"}]}}
    res = _blocks(await app.call_tool("compose_template", {"spec": spec, "preview": True}))
    data = json.loads(res[0].text)
    img = next(i for i in data["content"]["items"] if i["type"] == "eslImage")
    assert img["sample"] == out["image"]             # still a short token in what the model sees
    assert data["validation"]["errors"] == 0
    assert any(b.type == "image" for b in res)
