"""Thin async client for the ESL server REST API (/esl/v1/...).

Only read endpoints are wrapped (phase 1). Shapes were checked against a live server
and the apidoc in ESL-EI-WebApp/static/RMM/apidoc.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any
from urllib.parse import quote

import httpx

from .config import Settings


class EslError(Exception):
    def __init__(self, status: int, message: str, body: Any = None):
        detail = ""
        if isinstance(body, dict):
            parts = [str(body.get(k)) for k in ("ErrorCode", "Description", "FieldValue") if body.get(k)]
            detail = " (" + "; ".join(parts) + ")" if parts else ""
        super().__init__(f"ESL API error {status}: {message}{detail}")
        self.status = status
        self.body = body


def _seg(value: str) -> str:
    """One URL path segment (template names and item codes may contain spaces or slashes)."""
    return quote(str(value), safe="")


class EslClient:
    # Panel types change only when an admin edits Settings; cache them briefly.
    PANEL_TTL_SEC = 300

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        headers = {"Accept": "application/json"}
        if settings.token:
            headers["Authorization"] = f"Bearer {settings.token}"
        else:
            raw = f"{settings.username}:{settings.password}".encode("utf-8")
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
        self._http = httpx.AsyncClient(
            base_url=settings.base_url,
            headers=headers,
            verify=settings.verify_tls,
            timeout=settings.timeout_sec,
            transport=transport,
        )
        self._panels: dict | None = None
        self._panels_at = 0.0
        self._fonts: list[dict] | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as ex:
            raise EslError(0, f"{method} {path} failed: {ex}") from ex
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = resp.text
            raise EslError(resp.status_code, f"{method} {path}", body)
        return resp

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        resp = await self._send(method, path, **kwargs)
        if not resp.content:
            return None
        return resp.json()

    async def _bytes(self, path: str, **kwargs: Any) -> bytes:
        # The server answers 406 to image / font requests that only accept JSON.
        resp = await self._send("GET", path, headers={"Accept": "*/*"}, **kwargs)
        # Some errors come back as a JSON body with an image content type; image bytes never start with '{'.
        if resp.content[:1] == b"{":
            try:
                body = resp.json()
            except ValueError:
                body = None
            if isinstance(body, dict) and ("ErrorCode" in body or "Description" in body):
                raise EslError(resp.status_code, f"GET {path}", body)
        return resp.content

    # ---- account / settings ------------------------------------------

    async def login(self) -> dict:
        """GET /esl/v1/accounts/login -> {result, rid, aid, ...}; checks the credentials."""
        return await self._json("GET", "/esl/v1/accounts/login")

    async def panel_types(self, refresh: bool = False) -> dict[str, dict]:
        """Panel models from Settings Custom.Config.panelType (same source as the template editor)."""
        if not refresh and self._panels is not None and time.monotonic() - self._panels_at < self.PANEL_TTL_SEC:
            return self._panels
        data = await self._json("GET", "/esl/v1/settings")
        try:
            raw = data["Custom"]["Config"]["panelType"]
            model = (json.loads(raw) if isinstance(raw, str) else raw)["model"]
        except (KeyError, TypeError, ValueError) as ex:
            raise EslError(0, "settings has no Custom.Config.panelType model list") from ex
        self._panels = model
        self._panels_at = time.monotonic()
        return model

    # ---- fonts ---------------------------------------------------------

    async def fonts(self, refresh: bool = False) -> list[dict]:
        """GET /esl/v1/fonts -> [{fid, name, filename, description, embedded}]."""
        if self._fonts is None or refresh:
            data = await self._json("GET", "/esl/v1/fonts")
            self._fonts = (data or {}).get("fonts") or []
        return self._fonts

    async def font_file(self, fid: int, timeout: float | None = None) -> bytes:
        """Font file bytes (CJK fonts are 15-25 MB, so callers pass a longer timeout)."""
        kwargs = {"timeout": timeout} if timeout else {}
        return await self._bytes(f"/esl/v1/fonts/file/{int(fid)}", **kwargs)

    # ---- templates -----------------------------------------------------

    async def templates_simple(self) -> list[dict]:
        """GET /esl/v1/templates/simple -> [{tid, name, itemgroup, paneltype}] (no content)."""
        data = await self._json("GET", "/esl/v1/templates/simple")
        return (data or {}).get("templates") or []

    async def template(self, tid: int) -> dict:
        """GET /esl/v1/templates/{tid} -> {tid, name, owner, content}; content is parsed JSON."""
        data = await self._json("GET", f"/esl/v1/templates/{int(tid)}")
        if not data:
            raise EslError(404, f"template {tid} not found")
        content = data.get("content")
        if isinstance(content, str):
            data["content"] = json.loads(content)
        return data

    async def preview_first(self, name: str, item_group: str) -> bytes:
        """Server-rendered preview of a saved template with the first item of the group (JPEG bytes)."""
        return await self._bytes(f"/esl/v1/templates/preview/{_seg(name)}/{_seg(item_group)}")

    async def preview_item(self, name: str, item_code: str) -> bytes:
        """Server-rendered preview of a saved template filled with one item (JPEG bytes)."""
        return await self._bytes(f"/esl/v1/templates/preview/image/{_seg(name)}/{_seg(item_code)}")

    # ---- items / images -----------------------------------------------

    async def items_page(self, page_size: int, page_no: int, group: str | None = None) -> list[dict]:
        params = {"pageSize": page_size, "no": page_no, "orderBy": "iid", "orderType": "asc"}
        path = f"/esl/v1/items/name/{_seg(group)}" if group else "/esl/v1/items"
        data = await self._json("GET", path, params=params)
        return (data or {}).get("items") or []

    async def items(self, group: str | None = None, limit: int = 5000, page_size: int = 500) -> list[dict]:
        """Items (all groups or one), up to `limit`. The API returns no total, so page until short."""
        page_size = max(1, min(page_size, limit))
        out: list[dict] = []
        page = 1
        while len(out) < limit:
            batch = await self.items_page(page_size, page, group)
            out.extend(batch)
            if len(batch) < page_size:
                break
            page += 1
        return out[:limit]

    async def item_by_code(self, code: str) -> dict | None:
        data = await self._json("GET", f"/esl/v1/items/itemcode/{_seg(code)}")
        items = (data or {}).get("items") if isinstance(data, dict) else None
        if items:
            return items[0]
        return data if isinstance(data, dict) and "content" in data else None

    async def image(self, item_group: str, filename: str) -> bytes:
        """Gallery image used by eslImage items bound to a field."""
        return await self._bytes(f"/esl/v1/images/{_seg(item_group)}/{_seg(filename)}")


def item_data(item: dict) -> dict:
    """An item's field values (its 'content' is a JSON string)."""
    content = item.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return {}
    return content if isinstance(content, dict) else {}
