from __future__ import annotations

import pytest

from esl_mcp.client import EslClient
from esl_mcp.config import Settings
from esl_mcp.deps import Deps
from esl_mcp.fonts import FontStore
from esl_mcp.delete_tools import register_delete
from esl_mcp.font_tools import register_fonts
from esl_mcp.google_fonts import GoogleFonts
from esl_mcp.gallery_tools import register_gallery
from esl_mcp.image_tools import register_images
from esl_mcp.items_tools import register_items
from esl_mcp.save_tools import register_save
from esl_mcp.server import INSTRUCTIONS
from esl_mcp.compose_tools import register_compose, register_guides
from esl_mcp.tools import register
from mcp.server.fastmcp import FastMCP

from fake_esl import FakeEsl
from fake_google import FakeGoogle


@pytest.fixture
def fake() -> FakeEsl:
    return FakeEsl()


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


@pytest.fixture
def write_mode() -> str:
    """Override in a test module (or with pytest.mark.parametrize) to test other ESL_WRITE modes."""
    return "create"


@pytest.fixture
def delete_on() -> bool:
    """Override (e.g. in test_delete.py) to register the delete tools (ESL_DELETE=on)."""
    return False


@pytest.fixture
async def deps(fake: FakeEsl, google: FakeGoogle, tmp_path, write_mode: str, delete_on: bool):
    settings = Settings(base_url="http://esl.test", username="root", password="secret", cache_dir=str(tmp_path),
                        write_mode=write_mode, delete_enabled=delete_on)
    client = EslClient(settings, transport=fake.transport())
    d = Deps(settings=settings, client=client, fonts=FontStore(client, settings.cache_dir))
    d.gfonts = GoogleFonts(settings.cache_dir, transport=google.transport())
    yield d
    await d.gfonts.aclose()
    await client.aclose()


@pytest.fixture
def app(deps: Deps) -> FastMCP:
    mcp = FastMCP("esl-test", instructions=INSTRUCTIONS)
    register(mcp, deps)
    register_compose(mcp, deps)
    register_guides(mcp)
    register_images(mcp, deps)
    if deps.settings.google_fonts:
        register_fonts(mcp, deps)
    if deps.settings.write_mode != "off":
        register_save(mcp, deps)
        register_items(mcp, deps)
        register_gallery(mcp, deps)
        if deps.settings.delete_enabled:
            register_delete(mcp, deps)
    return mcp
