"""An attached picture becomes a background plus live fields."""

import base64
import io
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image, ImageDraw

from esl_mcp import photo_tools
from esl_mcp.photo_tools import register_photo
from esl_mcp.toollog import _args
from fake_esl import FONT_PATH, good_template

needs_font = pytest.mark.skipif(FONT_PATH is None, reason="no TrueType font for text measurement")
URL = "https://files.example.com/x?sig=s3cret"


def picture(size=(592, 256)):
    img = Image.new("RGB", size, (250, 240, 200))
    ImageDraw.Draw(img).rectangle((60, 60, 199, 119), fill=(0, 0, 0))       # the "old price"
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class Web(httpx.AsyncBaseTransport):
    def __init__(self, *responses):
        self.responses, self.seen = list(responses), []

    async def handle_async_request(self, request):
        self.seen.append(request)
        return self.responses.pop(0)


@pytest.fixture
def dns(monkeypatch):
    table = {"files.example.com": "93.184.216.34", "intranet.example.com": "172.22.20.203"}

    async def resolve(host, port):
        return [table.get(host, host)]
    monkeypatch.setattr(photo_tools, "_resolve", resolve)


def app(deps, web=None):
    mcp = FastMCP("t")
    register_photo(mcp, deps, web)
    return mcp


async def test_tool_declares_the_file_parameter_the_way_chatgpt_requires(deps):
    tool = next(t for t in await app(deps).list_tools() if t.name == "load_attached_image")
    assert tool.meta["openai/fileParams"] == ["file"]
    f = tool.inputSchema["$defs"]["OpenAIFile"]
    assert set(f["properties"]) == {"download_url", "file_id", "mime_type", "file_name"}
    assert set(f["required"]) == {"download_url", "file_id"} and f["additionalProperties"] is False
    assert all(p["type"] == "string" for p in f["properties"].values())


async def attach(deps, *responses, url=URL):
    web = Web(*responses)
    res = await app(deps, web).call_tool("load_attached_image", {"file": {"download_url": url, "file_id": "f", "file_name": None}})
    return json.loads(res[0].text), web


async def test_attachment_is_loaded_from_the_checked_address(deps, dns):
    out, web = await attach(deps, httpx.Response(302, headers={"location": "/y"}), httpx.Response(200, content=picture()))
    assert out["image"].startswith("blob:") and (out["width"], out["height"]) == (592, 256)
    assert web.seen[1].url.host == "93.184.216.34" and web.seen[1].headers["host"] == "files.example.com"


@pytest.mark.parametrize("url", ["http://files.example.com/x", "https://intranet.example.com/", "https://127.0.0.1/",
                                 "https://169.254.169.254/", "https://files.example.com:8443/", "file:///etc/passwd"])
async def test_private_or_odd_addresses_are_refused(deps, dns, url):
    with pytest.raises(ToolError, match="refused|plain https"):
        await attach(deps, url=url)


async def test_redirect_into_the_intranet_is_refused(deps, dns):
    with pytest.raises(ToolError, match="refused"):
        await attach(deps, httpx.Response(302, headers={"location": "https://intranet.example.com/"}))


async def test_errors_and_size_limit(deps, dns, monkeypatch):
    with pytest.raises(ToolError, match="HTTP 403") as ex:
        await attach(deps, httpx.Response(403))
    assert "s3cret" not in str(ex.value)
    with pytest.raises(ToolError, match="not a readable image"):
        await attach(deps, httpx.Response(200, content=b"<html>"))
    monkeypatch.setattr(photo_tools, "MAX_FILE_BYTES", 10)
    with pytest.raises(ToolError, match="larger than"):
        await attach(deps, httpx.Response(200, content=picture()))


def test_signed_link_is_not_logged():
    text = _args({"file": {"download_url": URL}}, 1000)
    assert "files.example.com" in text and "s3cret" not in text


async def rebuild(deps, regions, **kw):
    token = deps.blobs.add("data:image/png;base64," + base64.b64encode(picture()).decode())
    t = good_template()
    args = {"image": token, "panel_type": t["value"], "item_group": t["itemGroup"], "regions": regions, **kw}
    res = await app(deps).call_tool("recreate_from_image", args)
    return json.loads(res[0].text), res[1]


@needs_font
async def test_old_text_is_erased_and_fields_take_its_place(deps):
    field = next(i["value"] for i in good_template()["items"] if i["type"] == "eslText")
    box = [60 / 592, 60 / 256, 200 / 592, 120 / 256]
    out, image = await rebuild(deps, [
        {"box": box, "text": "{{%s}}" % field, "style": "a"},
        {"box": [0.5, 0.5, 0.95, 0.95], "text": "Hi", "style": "a"},
        {"box": [0.5, 0.05, 0.6, 0.2]}])
    bg, live, fixed = out["content"]["items"]
    assert (bg["type"], bg["left"], bg["top"]) == ("eslImage", "0px", "0px") and bg["sample"].startswith("blob:")
    assert live["type"] == "eslText" and live["value"] == field and fixed["type"] == "eslLabel"
    assert live["fontsize"] == fixed["fontsize"]                       # same style, same size
    assert out["validation"]["errors"] == 0 and image.type == "image"
    pic = Image.open(io.BytesIO(base64.b64decode(deps.blobs.resolve(bg["sample"]).split(",", 1)[1])))
    x, y = (int(live[a][:-2]) + int(live[b][:-2]) // 2 for a, b in (("left", "width"), ("top", "height")))
    assert min(pic.getpixel((x, y))) > 180                             # the black block is gone


@pytest.mark.parametrize("regions, message", [
    ([], "1 to"), ([{"box": [10, 10, 50, 50], "text": "a"}], "fractions"), ([{"text": "a"}], "box must be"),
    ([{"box": [0, 0, 1, 1], "text": "a", "qr": "b"}], "one of text"), ([{"box": [0, 0, 0.001, 1]}], "only")])
async def test_bad_regions_say_what_is_wrong(deps, regions, message):
    with pytest.raises(ToolError, match=message):
        await rebuild(deps, regions)


async def test_unknown_token(deps):
    with pytest.raises(ToolError, match="load the picture again"):
        await app(deps).call_tool("recreate_from_image", {"image": "blob:gone", "panel_type": "x", "regions": []})
