"""EslClient: answers that do not come from the ESL server."""

from __future__ import annotations

import httpx
import pytest

from esl_mcp.client import EslClient, EslError
from esl_mcp.config import Settings


@pytest.mark.parametrize("call", [
    lambda c: c.fonts(),
    lambda c: c.items(),
    lambda c: c.font_file(1),
    lambda c: c.replace_group_items("G", [{"code": "A", "name": "G", "content": "{}"}]),
    lambda c: c.upload_font("F", "", "f.ttf", b"x"),
])
async def test_redirect_is_an_error_not_an_empty_answer(call):
    def block(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://fw.test:6080/php/urlblock.php?args=SECRET"})

    client = EslClient(Settings(base_url="http://esl.test", username="u", password="p"),
                       transport=httpx.MockTransport(block))
    try:
        with pytest.raises(EslError, match="urlblock.php") as err:
            await call(client)
    finally:
        await client.aclose()
    assert err.value.status == 302
    assert "SECRET" not in str(err.value)
