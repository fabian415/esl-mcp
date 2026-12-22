from __future__ import annotations

import pytest

from esl_mcp.client import EslClient
from esl_mcp.config import Settings
from esl_mcp.deps import Deps
from esl_mcp.fonts import FontStore
from esl_mcp.server import INSTRUCTIONS
from esl_mcp.tools import register
from mcp.server.fastmcp import FastMCP

from fake_esl import FakeEsl


@pytest.fixture
def fake() -> FakeEsl:
    return FakeEsl()


@pytest.fixture
async def deps(fake: FakeEsl, tmp_path):
    settings = Settings(base_url="http://esl.test", username="root", password="secret", cache_dir=str(tmp_path))
    client = EslClient(settings, transport=fake.transport())
    d = Deps(settings=settings, client=client, fonts=FontStore(client, settings.cache_dir))
    yield d
    await client.aclose()


@pytest.fixture
def app(deps: Deps) -> FastMCP:
    mcp = FastMCP("esl-test", instructions=INSTRUCTIONS)
    register(mcp, deps)
    return mcp
