import base64
import json

import httpx
import pytest
from mcp.server.fastmcp import Image

from esl_mcp import preview
from esl_mcp.config import Settings
from esl_mcp.preview import PreviewStore
from esl_mcp.toollog import LoggedFastMCP

HOST = "https://mcp.example.com"


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def app(store=None):
    mcp = LoggedFastMCP("t")
    if store:
        mcp.enable_previews(store)

    @mcp.tool()
    def draw(n: int = 1) -> list:
        return [{"content": "慢時光"}] + [Image(data=b"png%d" % i, format="png") for i in range(n)]

    return mcp


async def fetch(mcp, url):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(mcp.streamable_http_app()), base_url="http://127.0.0.1:8766") as c:
        return await c.get(url.removeprefix(HOST))


async def test_link_serves_the_picture_until_it_expires():
    clock = Clock()
    mcp = app(PreviewStore(HOST + "/", 60, clock))
    text, image = await mcp.call_tool("draw", {})
    data = json.loads(text.text)
    assert data["content"] == "慢時光" and data["preview_url"].startswith(HOST + "/preview/")
    assert base64.b64decode(image.data) == b"png0"      # the picture itself is still sent
    r = await fetch(mcp, data["preview_url"])
    assert (r.status_code, r.content, r.headers["content-type"]) == (200, b"png0", "image/png")
    clock.now = 61
    assert (await fetch(mcp, data["preview_url"])).status_code == 404


async def test_every_picture_gets_a_link_also_in_structured_content():
    mcp = app(PreviewStore(HOST))
    mcp.structured_images = True
    _, structured = await mcp.call_tool("draw", {"n": 2})
    assert len(set(structured["preview_urls"])) == 2 and structured["preview_url"] == structured["preview_urls"][0]


async def test_off_and_no_picture():
    assert "preview_url" not in (await app().call_tool("draw", {}))[0].text
    assert "preview_url" not in (await app(PreviewStore(HOST)).call_tool("draw", {"n": 0}))[0].text


def test_store_is_bounded(monkeypatch):
    monkeypatch.setattr(preview, "MAX_PICTURES", 2)
    s = PreviewStore(HOST)
    names = [s.add(bytes([i])).rsplit("/", 1)[1][:-4] for i in range(3)]
    assert [s.get(n) for n in names] == [None, b"\x01", b"\x02"]


@pytest.mark.parametrize("url, ok", [(HOST, True), (HOST + "/", True), ("", True), (HOST + "/secret/mcp", False), ("mcp.example.com", False)])
def test_public_url_must_not_carry_a_path(monkeypatch, url, ok):
    for k, v in {"ESL_BASE_URL": "http://e", "ESL_USERNAME": "u", "ESL_PASSWORD": "p", "ESL_PUBLIC_URL": url}.items():
        monkeypatch.setenv(k, v)
    if ok:
        assert Settings.from_env().public_url == url.rstrip("/")
    else:
        with pytest.raises(RuntimeError, match="ESL_PUBLIC_URL"):
            Settings.from_env()
