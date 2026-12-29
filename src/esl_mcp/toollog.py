"""Log every tool call: name, arguments, result or error, time and size.

Tells a server fault from a bad call by the model: the error text here is what the model was sent.
Confirmation tokens are masked (they authorize a write) and long values are cut.
"""

from __future__ import annotations

import itertools
import json
import logging
import re
import time
from typing import Any

from mcp.server.fastmcp import FastMCP

from .preview import PreviewStore

log = logging.getLogger("esl_mcp.toolcall")

ARGS_OK = 300        # characters of arguments kept for a call that worked
ARGS_ERROR = 4000    # ... and for one that failed: enough to replay it
VALUE_MAX = 1000     # one string inside the arguments (pictures arrive as long data: URLs)
_ids = itertools.count(1)
_TOKEN_IN_TEXT = re.compile(r'("confirm_token"\s*:\s*")[^"]*')


def _clean(value: Any, key: str = "") -> Any:
    if "token" in key.lower():
        return "***"
    if key == "download_url":
        return re.sub(r"(//[^/]+).*", r"\1/***", str(value))   # signed link: whoever has it has the file
    if isinstance(value, dict):
        return {k: _clean(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, str):
        value = _TOKEN_IN_TEXT.sub(r"\1***", value)   # JSON sent as a string
        if len(value) > VALUE_MAX:
            return f"{value[:VALUE_MAX]}...({len(value)} chars)"
    return value


def _args(arguments: Any, limit: int) -> str:
    text = json.dumps(_clean(arguments), ensure_ascii=False, default=str)
    return text if len(text) <= limit else f"{text[:limit]}...({len(text)} chars)"


def _summary(result: Any) -> str:
    """Sizes of what goes back, plus the validation counts that compose/validate report."""
    blocks = result[0] if isinstance(result, tuple) else result
    if not isinstance(blocks, (list, tuple)):
        return ""
    texts = [b.text for b in blocks if getattr(b, "type", "") == "text"]
    images = [len(b.data) for b in blocks if getattr(b, "type", "") == "image"]
    out = f"text={sum(map(len, texts))} images={len(images)} image_b64={sum(images)}"
    try:
        first = json.loads(texts[0]) if texts else None
    except ValueError:
        first = None
    if isinstance(first, dict):
        report = first.get("validation") if isinstance(first.get("validation"), dict) else first
        for key in ("errors", "warnings"):
            if key in report:
                v = report[key]
                out += f" validation_{key}={len(v) if isinstance(v, (list, dict)) else v}"
    return out


def _with_structured(result: Any) -> Any:
    """Add structuredContent to a result that carries a picture.

    ChatGPT showed its model an empty object {} for our text + image results. The content blocks stay
    as they are; the JSON object in the first text block is repeated as structuredContent."""
    if not isinstance(result, (list, tuple)) or not any(getattr(b, "type", "") == "image" for b in result):
        return result
    for block in result:
        if getattr(block, "type", "") == "text":
            try:
                data = json.loads(block.text)
            except ValueError:
                return result
            return (list(result), data) if isinstance(data, dict) else result
    return result


class LoggedFastMCP(FastMCP):
    # Set for HTTP only: other clients may show structuredContent instead of the picture.
    structured_images = False
    previews: PreviewStore | None = None

    def enable_previews(self, store: PreviewStore) -> None:
        self.previews = store
        self.custom_route("/preview/{name}.png", methods=["GET"])(store.serve)

    def _client(self) -> str:
        try:
            return self.get_context().session.client_params.clientInfo.name
        except (AttributeError, ValueError, LookupError):
            return "unknown"

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        n = next(_ids)
        start = time.monotonic()
        client = self._client()
        log.info("#%d %s start client=%s", n, name, client)
        try:
            result = await super().call_tool(name, arguments)
        except Exception as ex:
            log.warning("#%d %s FAILED %.2fs error=%s args=%s", n, name, time.monotonic() - start,
                        json.dumps(str(ex)[:1500], ensure_ascii=False), _args(arguments, ARGS_ERROR))
            raise
        try:
            log.info("#%d %s ok %.2fs %s args=%s", n, name, time.monotonic() - start, _summary(result),
                     _args(arguments, ARGS_OK))
        except Exception:  # noqa: BLE001 - logging must never break a call that worked
            log.exception("#%d %s ok, but its summary could not be logged", n, name)
        if self.previews:
            result = self.previews.add_links(result)
        if self.structured_images and not client.lower().startswith("claude"):
            result = _with_structured(result)
        return result
