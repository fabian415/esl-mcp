import logging

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from esl_mcp.toollog import LoggedFastMCP


@pytest.fixture
def app():
    mcp = LoggedFastMCP("t")

    @mcp.tool()
    def compose(spec: dict) -> dict:
        if "layout" not in spec:
            raise ToolError("spec.layout is required")
        return {"validation": {"errors": 0, "warnings": 2}}

    @mcp.tool()
    def confirm_action(confirm_token: str) -> str:
        raise ToolError("expired")

    return mcp


async def test_success_is_logged(app, caplog):
    caplog.set_level(logging.INFO, "esl_mcp.toolcall")
    await app.call_tool("compose", {"spec": {"layout": {}}})
    assert "compose ok" in caplog.text and "validation_warnings=2" in caplog.text


async def test_failure_keeps_error_and_arguments(app, caplog):
    with pytest.raises(ToolError):
        await app.call_tool("compose", {"spec": {"panel_type": "EPM-1"}})
    assert "compose FAILED" in caplog.text and "layout is required" in caplog.text and "EPM-1" in caplog.text


async def test_token_is_masked_and_long_values_are_cut(app, caplog):
    with pytest.raises(ToolError):
        await app.call_tool("confirm_action", {"confirm_token": "s3cret", "x": '{"confirm_token": "s3cret"}', "y": "a" * 9000})
    assert "s3cret" not in caplog.text and "9000 chars" in caplog.text


@pytest.mark.parametrize("on, client, structured", [(True, "chatgpt", True), (True, "claude-code", False), (False, "chatgpt", False)])
async def test_picture_results_get_structured_content(on, client, structured):
    from mcp.server.fastmcp import Image
    from mcp.shared.memory import create_connected_server_and_client_session as connect
    from mcp.types import Implementation

    mcp = LoggedFastMCP("t")
    mcp.structured_images = on

    @mcp.tool()
    def draw() -> list:
        return [{"content": {"items": [1]}}, Image(data=b"png", format="png")]

    async with connect(mcp._mcp_server, client_info=Implementation(name=client, version="1")) as s:
        r = await s.call_tool("draw", {})
    assert [c.type for c in r.content] == ["text", "image"] and not r.isError
    assert r.structuredContent == ({"content": {"items": [1]}} if structured else None)
