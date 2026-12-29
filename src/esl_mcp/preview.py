"""Short-lived links to preview pictures, for chat clients that cannot show a picture in a tool result.

GET /preview/<random>.png serves a picture kept in memory. Whoever has the link can see that picture until
it expires, and nothing else. Off unless ESL_PUBLIC_URL is set and the transport is HTTP.
"""

from __future__ import annotations

import base64
import json
import secrets
import threading
import time
from collections import OrderedDict
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

MAX_PICTURES = 100
MAX_BYTES = 50 * 1024 * 1024
HINT = ("Give the user preview_url as a clickable link, and also show it as a Markdown image. "
        "It expires in {minutes} minutes. If you cannot see the picture yourself, say so: do not claim "
        "that you checked how it looks.")


class PreviewStore:
    def __init__(self, public_url: str, ttl_sec: int = 1800, clock=time.monotonic):
        self.public_url = public_url.rstrip("/")
        self.ttl_sec = ttl_sec
        self._clock = clock
        self._items: OrderedDict[str, tuple[float, bytes]] = OrderedDict()   # oldest first
        self._lock = threading.Lock()

    def add(self, png: bytes) -> str:
        name = secrets.token_urlsafe(24)
        with self._lock:
            self._items[name] = (self._clock() + self.ttl_sec, png)
            self._purge()
        return f"{self.public_url}/preview/{name}.png"

    def get(self, name: str) -> bytes | None:
        with self._lock:
            self._purge()
            item = self._items.get(name)
        return item[1] if item else None

    def _purge(self) -> None:
        now = self._clock()
        size = sum(len(png) for _, png in self._items.values())
        while self._items:
            expires, png = next(iter(self._items.values()))
            # the newest picture always stays, whatever its size
            full = len(self._items) > 1 and (len(self._items) > MAX_PICTURES or size > MAX_BYTES)
            if expires > now and not full:
                return
            self._items.popitem(last=False)
            size -= len(png)

    def add_links(self, result: Any) -> Any:
        """Put preview_url into the JSON object of a tool result that carries pictures."""
        if not isinstance(result, (list, tuple)):
            return result
        pictures = [b for b in result if getattr(b, "type", "") == "image" and b.mimeType == "image/png"]
        if not pictures:
            return result
        for i, block in enumerate(result):
            if getattr(block, "type", "") != "text":
                continue
            try:
                data = json.loads(block.text)
            except ValueError:
                return result
            if not isinstance(data, dict):
                return result
            urls = [self.add(base64.b64decode(p.data)) for p in pictures]
            data["preview_url"] = urls[0]
            if len(urls) > 1:
                data["preview_urls"] = urls
            data["preview_hint"] = HINT.format(minutes=max(1, self.ttl_sec // 60))
            out = list(result)
            out[i] = block.model_copy(update={"text": json.dumps(data, ensure_ascii=False, indent=2)})
            return out
        return result

    async def serve(self, request: Request) -> Response:
        png = self.get(request.path_params["name"])
        if png is None:
            return Response("This preview has expired. Ask for a new one.", status_code=404, media_type="text/plain")
        return Response(png, media_type="image/png", headers={
            "Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"})
