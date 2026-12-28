"""Thin async client for the ESL server REST API (/esl/v1/...).

Read endpoints, plus creating / replacing a template (used only by confirm_action, after the
user approved). Shapes were checked against a live server, the apidoc in
ESL-EI-WebApp/static/RMM/apidoc and ESL-Server WebApp/.../rest/esl/TemplateMgmt.java.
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
        if resp.is_redirect:
            # The API never redirects: this is a firewall block page, a login portal or a proxy. Its empty
            # body must not pass for "no data" or for a successful write.
            target = resp.headers.get("location", "").split("?", 1)[0]
            raise EslError(resp.status_code, f"{method} {path} was redirected to {target}, so the ESL server did not "
                           "answer. A firewall, proxy or login page is probably in between: check the network / VPN "
                           "and ESL_BASE_URL (http or https)")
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

    async def create_template(self, name: str, panel_type: str, item_group: str, content: str) -> Any:
        """POST /esl/v1/templates. The answer is only {result: true}, without the new tid.

        The server inserts into the database first and then copies the template to its FTP storage;
        when that copy fails the call returns an error although the template was saved."""
        body = {"templates": [{"name": name, "paneltype": panel_type, "itemgroup": item_group, "content": content}]}
        return await self._json("POST", "/esl/v1/templates", json=body)

    async def update_template(self, tid: int, name: str, panel_type: str, item_group: str, content: str) -> Any:
        """PUT /esl/v1/templates/{tid}: replaces name, panel type, item group and the whole content."""
        body = {"name": name, "paneltype": panel_type, "itemgroup": item_group, "content": content}
        return await self._json("PUT", f"/esl/v1/templates/{int(tid)}", json=body)

    async def delete_template(self, tid: int) -> Any:
        """DELETE /esl/v1/templates/{tid}: the database row, then the FTP file (an FTP failure answers an
        error although the row is gone)."""
        return await self._json("DELETE", f"/esl/v1/templates/{int(tid)}")

    async def tags(self, limit: int = 5000, page_size: int = 500) -> list[dict]:
        """GET /esl/v1/tags: labels with the template each one shows ({template: {tid, name}}, ...)."""
        out: list[dict] = []
        page = 1
        while len(out) < limit:
            data = await self._json("GET", "/esl/v1/tags", params={"pageSize": page_size, "no": page})
            batch = (data or {}).get("tags") or []
            out.extend(batch)
            if len(batch) < page_size:
                break
            page += 1
        return out[:limit]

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

    async def replace_group_items(self, group: str, items: list[dict]) -> Any:
        """POST /esl/v1/items/name/{group}: DELETES every item of the group, then adds `items`.

        The delete and the add are separate transactions: when the add fails (e.g. an item code that
        another group already uses; codes are unique server-wide) the group is left empty. Never use
        POST /esl/v1/items, which deletes the items of every group."""
        return await self._json("POST", f"/esl/v1/items/name/{_seg(group)}", json={"items": items})

    async def delete_items(self, iids: list[int]) -> Any:
        """DELETE /esl/v1/items {"items": [{"iid": ..}]}: one transaction, all or none."""
        return await self._json("DELETE", "/esl/v1/items", json={"items": [{"iid": int(i)} for i in iids]})

    async def upload_font(self, name: str, description: str, filename: str, data: bytes) -> Any:
        """POST /esl/v1/fonts (multipart 'file', 'name', 'description'): registers a font by name.

        The server answers 400 for a name in use or a file Java cannot load, and 503 / result false when
        copying the file to its FTP storage failed (the font is registered all the same)."""
        return await self._json("POST", "/esl/v1/fonts", data={"name": name, "description": description},
                                files=[("file", (filename, data, "application/octet-stream"))],
                                timeout=max(300, self._http.timeout.read or 30))

    async def delete_font(self, fid: int) -> Any:
        """DELETE /esl/v1/fonts/{fid} (FontMgmt.deleteFont): 400 for an embedded (built-in) font. It removes
        the database row, then the FTP copy: 503 for an FTP failure although the font is gone. The file in
        the server's local font folder stays."""
        return await self._json("DELETE", f"/esl/v1/fonts/{int(fid)}")

    async def upload_images(self, item_group: str, files: list[tuple[str, bytes, str]]) -> Any:
        """POST /esl/v1/images/files/{group} (multipart 'files'): adds pictures, replacing same names.

        Answers 200 {"result": false, "reason": "...cannot be uploaded: a, b"} when some files failed."""
        parts = [("files", (name, data, mime)) for name, data, mime in files]
        return await self._json("POST", f"/esl/v1/images/files/{_seg(item_group)}", files=parts,
                                timeout=max(120, self._http.timeout.read or 30))

    async def delete_images(self, item_group: str, files: list[str]) -> Any:
        """DELETE /esl/v1/images/files: always answers result: true (names it lacks are ignored)."""
        return await self._json("DELETE", "/esl/v1/images/files", json={"itemgroup": item_group, "files": files})

    async def image_files(self, item_group: str) -> list[str]:
        """GET /esl/v1/images/files/{group}: file names in the group's picture gallery."""
        data = await self._json("GET", f"/esl/v1/images/files/{_seg(item_group)}")
        return (data or {}).get("filenames") or []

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
