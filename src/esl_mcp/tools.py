"""Phase 1 tools: read the server's building blocks, check a template, see it rendered.

All tools here are read-only; saving is in save_tools.py.
"""

from __future__ import annotations

import io
from collections import defaultdict
from typing import Any

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from PIL import Image as PILImage

from . import panels
from .client import EslError, item_data
from .context import build_context
from .deps import Deps
from .render import for_viewing, load_images, png_bytes, render
from .schema import parse_content
from .validate import validate

ALWAYS_LOAD = {"anthropic/alwaysLoad": True}


def _ro(title: str) -> ToolAnnotations:
    return ToolAnnotations(title=title, readOnlyHint=True, openWorldHint=False)


def _short(v: Any, n: int = 40) -> Any:
    if isinstance(v, str) and len(v) > n:
        return v[: n - 1] + "…"
    return v


async def resolve_template(deps: Deps, template: str | int) -> dict:
    """A saved template by id or name -> {tid, name, owner, content}."""
    ref = str(template).strip()
    try:
        if ref.isdigit():
            return await deps.client.template(int(ref))
        simple = await deps.client.templates_simple()
        match = [t for t in simple if t.get("name") == ref] or \
                [t for t in simple if str(t.get("name", "")).lower() == ref.lower()]
        if not match:
            raise ToolError(f"no template named '{ref}'; see list_templates")
        return await deps.client.template(int(match[0]["tid"]))
    except EslError as ex:
        raise ToolError(str(ex)) from ex


async def server_preview(client, name: str, content: dict, item_code: str | None = None):
    """The ESL server's own rendering of a saved template -> (RGB image upright, rotated?)."""
    if item_code:
        raw = await client.preview_item(name, item_code)
    else:
        raw = await client.preview_first(name, content.get("itemGroup") or "")
    img = PILImage.open(io.BytesIO(raw)).convert("RGB")
    rotated = content.get("direction") == "portrait" and img.width > img.height
    if rotated:  # the server draws portrait templates rotated onto the landscape panel
        img = img.transpose(PILImage.Transpose.ROTATE_270)
    return img, rotated


def _content_arg(deps: Deps, content: Any) -> dict:
    try:
        c = parse_content(content)
    except (ValueError, TypeError) as ex:
        raise ToolError(f"content is not valid template JSON: {ex}") from ex
    expanded, missing = deps.blobs.expand(c)
    if missing:
        raise ToolError(f"unknown image token(s) {missing}: they expire when the server restarts; "
                        "call get_template again")
    return expanded


def register(mcp: FastMCP, deps: Deps) -> None:
    client = deps.client

    @mcp.tool(annotations=_ro("List panel types"), meta=ALWAYS_LOAD)
    async def list_panel_types(query: str | None = None) -> dict:
        """List the ESL panel types (label models) configured on the server: size in pixels, canvas size per
        direction, allowed colors, default and minimum readable font size.

        A template is made for exactly one panel type ('value' in the template JSON). Pick the panel first:
        its canvas size and colors decide the whole layout. query filters by type or display name
        (e.g. '2.9', 'RBW', 'EPD-232')."""
        try:
            model = await client.panel_types(refresh=True)
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        rows = sorted(model.values(), key=lambda p: p.get("no", 0))
        if query:
            q = query.lower()
            rows = [p for p in rows if q in str(p.get("type", "")).lower() or q in str(p.get("display_name", "")).lower()]
        return {"panel_types": [panels.summarize(p) for p in rows]}

    @mcp.tool(annotations=_ro("List fonts"))
    async def list_fonts() -> dict:
        """List the fonts installed on the ESL server, and how to write 'fontfamily' in a template.

        Text items use fontfamily '"<Latin font>", "<CJK font>", "<other>"': Latin letters and digits use
        the first font, Chinese the second, other scripts the third."""
        try:
            fonts = await client.fonts(refresh=True)
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        return {
            "fonts": [{"name": f.get("name"), "file": f.get("filename"), "built_in": bool(f.get("embedded"))}
                      for f in fonts],
            "fontfamily_format": '"Open Sans", "Noto Sans TC", "Noto Sans TC"',
            "notes": [
                "Write exactly 2 or 3 quoted names separated by ', '; any other form makes the server use "
                "Noto Sans TC for everything.",
                "fontweight 'bold' is drawn as regular: one font name is one face. Bold text needs a Bold "
                "font such as 'Noto Sans TC Bold' in fontfamily; if none is listed, install one "
                "(request_install_google_font, weight 700) or use size, a filled block or the accent color.",
                "Each character is drawn with the font of its slot and no fallback: a character the font lacks "
                "is an empty box (validate_template reports GLYPH_MISSING).",
            ],
        }

    @mcp.tool(annotations=_ro("List item groups"), meta=ALWAYS_LOAD)
    async def list_item_groups(max_items: int = 3000) -> dict:
        """List item groups (product data sets) and their fields: name, value type, an example, and the
        longest value length.

        A template binds to one item group ('itemGroup'); eslText / eslBarcode / eslQrcode / eslImage items
        name a field of it in 'value'. Use the longest lengths to size text boxes."""
        try:
            items = await client.items(limit=max(1, min(max_items, 20000)))
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        groups: dict[str, dict] = defaultdict(lambda: {"items": 0, "fields": {}})
        for it in items:
            g = groups[str(it.get("name"))]
            g["items"] += 1
            for k, v in item_data(it).items():
                f = g["fields"].setdefault(k, {"type": type(v).__name__, "example": None, "max_length": 0})
                s = "" if v is None else str(v)
                f["max_length"] = max(f["max_length"], len(s))
                if f["example"] in (None, "") and s:
                    f["example"] = _short(s)
        out = []
        for name, g in sorted(groups.items()):
            out.append({"item_group": name, "items": g["items"],
                        "fields": [{"name": k, **v} for k, v in g["fields"].items()]})
        result: dict[str, Any] = {"item_groups": out}
        if len(items) >= max_items:
            result["note"] = f"scanned the first {len(items)} items only; counts may be incomplete"
        return result

    @mcp.tool(annotations=_ro("Get items"))
    async def get_items(item_group: str, limit: int = 5) -> dict:
        """Get sample items (item code + field values) of an item group, to see real data before designing
        and to pick an item_code for render_preview."""
        try:
            items = await client.items(group=item_group, limit=max(1, min(limit, 100)))
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        return {"item_group": item_group,
                "items": [{"item_code": it.get("code"), "data": {k: _short(v, 120) for k, v in item_data(it).items()}}
                          for it in items]}

    @mcp.tool(annotations=_ro("List templates"), meta=ALWAYS_LOAD)
    async def list_templates(panel_type: str | None = None, item_group: str | None = None,
                             query: str | None = None) -> dict:
        """List saved templates (id, name, panel type, item group). Filter by panel_type, item_group, or a
        name substring (query). Use get_template to read one; existing templates are good references."""
        try:
            rows = await client.templates_simple()
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        if panel_type:
            rows = [t for t in rows if str(t.get("paneltype", "")).lower() == panel_type.lower()]
        if item_group:
            rows = [t for t in rows if str(t.get("itemgroup", "")).lower() == item_group.lower()]
        if query:
            rows = [t for t in rows if query.lower() in str(t.get("name", "")).lower()]
        return {"templates": [{"tid": t.get("tid"), "name": t.get("name"), "panel_type": t.get("paneltype"),
                               "item_group": t.get("itemgroup")} for t in rows]}

    @mcp.tool(annotations=_ro("Get template"))
    async def get_template(template: str) -> dict:
        """Read a saved template's JSON by id or name.

        Inline images ('sample' data URIs) are replaced by 'blob:…' tokens to save space; keep the tokens
        unchanged when passing the JSON to validate_template or render_preview."""
        rec = await resolve_template(deps, template)
        content, n = deps.blobs.shrink(rec.get("content") or {})
        out = {"tid": rec.get("tid"), "name": rec.get("name"), "owner": rec.get("owner"), "content": content}
        if n:
            out["note"] = f"{n} inline image(s) replaced by blob: tokens"
        return out

    @mcp.tool(annotations=_ro("Validate template"), meta=ALWAYS_LOAD)
    async def validate_template(content: dict | str | None = None, template: str | None = None,
                                item_code: str | None = None) -> dict:
        """Check a template the way the ESL server will render it: structure the server needs (or it fails),
        colors the panel cannot show, text that overflows its box with real item data and the server's
        fonts, barcodes wider than their box, QR codes too small to scan, overlapping items, low contrast.

        Pass a draft as `content` (template JSON), or a saved template by id/name as `template`. Text
        lengths are checked against up to 30 items of the template's item group (item_code puts that item
        first). Fix every error and warning, then look at render_preview."""
        if content is None and template is None:
            raise ToolError("pass content (template JSON) or template (id or name)")
        c = _content_arg(deps, content) if content is not None else (await resolve_template(deps, template))["content"]
        try:
            ctx = await build_context(client, deps.fonts, c, item_code=item_code)
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        return await validate(ctx)

    @mcp.tool(annotations=_ro("Render preview"), meta=ALWAYS_LOAD)
    async def render_preview(template: str | None = None, content: dict | str | None = None,
                             item_code: str | None = None, compare_local: bool = False) -> list:
        """Show what a template looks like on the label, as an image, filled with one item's data.

        - template (id or name of a saved template): the ESL server's own preview (exact).
        - content (draft JSON, not saved): a local rendering that follows the server's rules and fonts
          (close, not pixel exact), mapped to the panel's colors.
        item_code picks the item (default: the group's first). Small labels are enlarged for viewing.
        Look at the image critically: hierarchy, alignment, spacing, cut-off text, legibility."""
        if (template is None) == (content is None):
            raise ToolError("pass exactly one of template (saved, id or name) or content (draft JSON)")
        results: list = []
        if template is not None:
            rec = await resolve_template(deps, template)
            c = rec["content"]
            try:
                img, rotated = await server_preview(client, rec["name"], c, item_code)
            except EslError as ex:
                raise ToolError(f"server preview failed: {ex}") from ex
            view, scale = for_viewing(img)
            results.append({"source": "server", "template": rec["name"], "item_code": item_code or "first item",
                            "size": f"{img.width}x{img.height}", "shown_at_scale": round(scale, 3),
                            "rotated_upright": rotated})
            results.append(Image(data=png_bytes(view), format="png"))
            if not compare_local:
                return results
        else:
            c = _content_arg(deps, content)
        try:
            ctx = await build_context(client, deps.fonts, c, item_code=item_code, sample_limit=30)
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        if not ctx.panel:
            raise ToolError(f"unknown panel type '{c.get('value')}'; see list_panel_types")
        code, data = ctx.samples[0] if ctx.samples else ("", {})
        images = await load_images(client, ctx, data)
        img, notes = render(ctx, data, images)
        report = await validate(ctx)
        view, scale = for_viewing(img)
        info = {"source": "local", "item_code": code or None, "size": f"{img.width}x{img.height}",
                "shown_at_scale": round(scale, 3),
                "validation": {"errors": report["errors"], "warnings": report["warnings"],
                               "top_issues": [i["message"] for i in report["issues"]
                                              if i["severity"] != "info"][:6]}}
        if notes:
            info["render_notes"] = notes
        results.append(info)
        results.append(Image(data=png_bytes(view), format="png"))
        return results
