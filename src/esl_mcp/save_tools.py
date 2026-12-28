"""Phase 3 tools: save a template to the ESL server, only after the user agreed.

request_save_template (changes nothing) -> show the summary and preview, ask the user
-> confirm_action(token) saves, reads the template back and shows the server's own preview.

ESL_WRITE controls what may be saved: 'create' (default) only new templates, 'update' also
replacing existing ones, 'off' registers no save tools at all.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .client import EslError
from .context import build_context
from .deps import Deps
from .render import for_viewing, load_images, png_bytes, render
from .save import (LARGE_PAYLOAD, check_name, content_hash, diff, editor_ready, same_content, save_checks,
                   serialize)
from .schema import bound_field
from .tools import ALWAYS_LOAD, _content_arg, resolve_template, server_preview
from .validate import validate

audit = logging.getLogger("esl_mcp.audit")

ACTION = "save_template"
ASK = ("Nothing has been saved yet. Show the user the summary, the warnings and the preview image, and ask "
       "whether to save. Call confirm_action with this token ONLY after the user explicitly agrees in this "
       "conversation; if they decline or ask for changes, do not call it.")


def _issue_text(issues: list[dict], limit: int = 8) -> str:
    lines = [f"- [{i['code']}] {i['message']}" for i in issues[:limit]]
    if len(issues) > limit:
        lines.append(f"- ... and {len(issues) - limit} more")
    return "\n".join(lines)


async def _find(deps: Deps, name: str) -> dict | None:
    simple = await deps.client.templates_simple()
    return next((t for t in simple if t.get("name") == name), None)


def register_save(mcp: FastMCP, deps: Deps) -> None:
    client = deps.client
    mode = deps.settings.write_mode

    @mcp.tool(annotations=ToolAnnotations(title="Request saving a template (step 1 of 2)", readOnlyHint=True,
                                          openWorldHint=False), meta=ALWAYS_LOAD)
    async def request_save_template(
        content: Annotated[dict | str, Field(description="Template JSON: compose_template's 'content', or an edited copy")],
        name: Annotated[str | None, Field(description="Name to save under; default: content.name. Names are unique on the server.")] = None,
        replace: Annotated[str | None, Field(description="Id or name of an existing template to overwrite. Omit to create a new template.")] = None,
        item_code: Annotated[str | None, Field(description="Item for the preview image (default: the group's first)")] = None,
    ) -> list:
        """Prepare saving a template to the ESL server. Changes nothing: it checks the template (rendering
        with real item data, server and editor rules, name), makes it ready for the template editor, and
        returns a summary, a preview image and a confirm_token. Show these to the user and ask; save with
        confirm_action(token) only after they agree.

        Creates a new template unless `replace` names one to overwrite (only if the server allows it). Fix
        every validation error first; warnings are shown to the user with the summary."""
        if replace is not None and mode != "update":
            raise ToolError("Overwriting existing templates is turned off on this server (ESL_WRITE=create). "
                            "Save under a new name instead, e.g. with a version suffix.")
        c = _content_arg(deps, content)
        try:
            name_ = check_name(name if name is not None else c.get("name"))
        except ValueError as ex:
            raise ToolError(str(ex)) from ex
        c["name"] = name_
        try:
            panels = await client.panel_types()
            simple = await client.templates_simple()
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        panel = panels.get(c.get("value")) if isinstance(c.get("value"), str) else None
        if not panel:
            raise ToolError(f"unknown panel type {c.get('value')!r}; see list_panel_types")

        warnings: list[str] = []
        old: dict | None = None
        if replace is None:
            same = next((t for t in simple if t.get("name") == name_), None)
            if same:
                raise ToolError(f"a template named {name_!r} already exists (tid {same.get('tid')}); choose another "
                                "name" + (", or pass replace to overwrite it" if mode == "update" else ""))
            near = [t["name"] for t in simple if str(t.get("name", "")).lower() == name_.lower()]
            if near:
                warnings.append(f"name differs only in upper/lower case from existing {near[0]!r}")
        else:
            old = await resolve_template(deps, replace)
            other = next((t for t in simple if t.get("name") == name_ and t.get("tid") != old.get("tid")), None)
            if other:
                raise ToolError(f"another template is already named {name_!r} (tid {other.get('tid')})")

        try:
            ctx = await build_context(client, deps.fonts, c, item_code=item_code, sample_limit=30)
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        if not ctx.group_found:
            warnings.append(f"item group {c.get('itemGroup')!r} has no items yet; text fitting was not checked "
                            "against real data")
        report = await validate(ctx)
        if report["errors"]:
            errs = [i for i in report["issues"] if i["severity"] == "error"]
            raise ToolError("Not saved: fix these validation errors first (validate_template shows them all):\n"
                            + _issue_text(errs))
        ready, editor_notes = await editor_ready(c, ctx, client)
        checks = save_checks(ready, panel)
        blocking = [i for i in checks if i["severity"] == "error"]
        if blocking:
            raise ToolError("Not saved:\n" + _issue_text(blocking))
        payload = serialize(ready)
        if len(payload.encode("utf-8")) > LARGE_PAYLOAD:
            warnings.append(f"the template is {len(payload.encode('utf-8')) // 1024} KB (mostly embedded pictures); "
                            "large templates are slow to load and send")

        summary: dict[str, Any] = {
            "action": "Create a new template" if old is None else "Overwrite an existing template",
            "name": name_,
            "panel": panel.get("display_name") or panel.get("type"),
            "panel_type": c.get("value"),
            "direction": c.get("direction"),
            "item_group": c.get("itemGroup"),
            "items": len(ready.get("items") or []),
            "fields_shown": sorted({f for f in (bound_field(it) for it in ready.get("items") or []) if f}),
            "size_kb": round(len(payload.encode("utf-8")) / 1024, 1),
        }
        if old is not None:
            summary["replaces"] = {"tid": old.get("tid"), "name": old.get("name"), "owner": old.get("owner")}
            summary["changes"] = diff(old["content"], ready)
            try:
                tags = await client.tags()
                using = [t for t in tags if (t.get("template") or {}).get("tid") == old.get("tid")]
                summary["labels_using_it"] = len(using)
                if using:
                    summary["labels_using_it_examples"] = [t.get("name") for t in using[:5]]
                    warnings.append(f"{len(using)} label(s) use this template; they show the new design the next "
                                    "time they are updated with it")
            except EslError as ex:
                warnings.append(f"could not check which labels use this template: {ex}")
        val_warn = [i["message"] for i in report["issues"] if i["severity"] == "warning"]
        warnings += [i["message"] for i in checks if i["severity"] == "warning"]

        token = deps.confirm.issue(ACTION, {
            "mode": "create" if old is None else "update",
            "tid": old.get("tid") if old else None,
            "old_hash": content_hash(old["content"]) if old else None,
            "name": name_, "panel_type": c.get("value"), "item_group": c.get("itemGroup") or "",
            "content": ready,
        }, summary)
        audit.info("save requested name=%r mode=%s tid=%s", name_, "create" if old is None else "update",
                   old.get("tid") if old else None)
        out: dict[str, Any] = {
            "confirm_token": token,
            "expires_in_sec": deps.confirm.ttl_sec,
            "summary": summary,
            "validation": {"warnings": report["warnings"], "messages": val_warn[:8]},
            "warnings": warnings,
            "instruction": ASK,
        }
        if editor_notes:
            out["editor_notes"] = editor_notes
        code, data = ctx.samples[0] if ctx.samples else ("", {})
        images = await load_images(client, ctx, data)
        img, _ = render(ctx, data, images)
        view, scale = for_viewing(img)
        out["preview"] = {"source": "local", "item_code": code or None, "shown_at_scale": round(scale, 3)}
        return [out, Image(data=png_bytes(view), format="png")]

    deps.actions[ACTION] = execute_save
    register_confirm(mcp, deps)


def register_confirm(mcp: FastMCP, deps: Deps) -> None:
    """The one confirm tool for every request_* tool (saving templates, uploading item data)."""
    if getattr(deps, "_confirm_registered", False):
        return
    deps._confirm_registered = True
    mode = deps.settings.write_mode

    @mcp.tool(annotations=ToolAnnotations(title="Confirm action (step 2 of 2)", readOnlyHint=False,
                                          destructiveHint=(mode == "update" or deps.settings.delete_enabled), idempotentHint=False,
                                          openWorldHint=False), meta=ALWAYS_LOAD)
    async def confirm_action(
        confirm_token: Annotated[str, Field(description="Token from a request_* tool (save, upload, delete)")],
    ) -> list:
        """Carry out what a request_* tool prepared (request_save_template, request_upload_items,
        request_upload_images, request_install_google_font, request_delete_template, request_delete_items, request_delete_images, request_delete_font). Only call after the user explicitly agreed in this
        conversation to exactly that action. Tokens are single-use and expire after a few minutes.

        Saving a template: reads it back to check it was stored unchanged and returns the ESL server's own
        preview (the exact rendering). Uploading item data: reads the group back and compares. Deleting:
        re-checks that nothing changed, writes a local backup, deletes and checks it is gone. Look at the
        result and tell the user."""
        try:
            pending = deps.confirm.consume(confirm_token)
        except KeyError as ex:
            raise ToolError(f"{ex.args[0]}. Call the request_* tool again.") from ex
        execute = deps.actions.get(pending.action)
        if execute is None:
            raise ToolError(f"no handler for action {pending.action!r}")
        return await execute(deps, pending)


async def execute_save(deps: Deps, pending) -> list:
    client = deps.client
    mode = deps.settings.write_mode
    p = pending.params
    sent = p["content"]
    payload = serialize(sent)
    name = p["name"]
    result: dict[str, Any] = {"action": pending.summary.get("action"), "name": name}
    audit.info("save confirmed name=%r mode=%s tid=%s", name, p["mode"], p["tid"])

    if p["mode"] == "create":
        if await _find(deps, name):
            raise ToolError(f"a template named {name!r} was created in the meantime; nothing was saved. "
                            "Choose another name and call request_save_template again.")
        try:
            await client.create_template(name, p["panel_type"], p["item_group"], payload)
        except EslError as ex:
            if not await _find(deps, name):
                audit.warning("save failed name=%r: %s", name, ex)
                raise ToolError(f"The server did not save the template: {ex}") from ex
            result["server_error_after_save"] = (
                f"The template was saved, but the server then reported: {ex}. This usually comes from the "
                "server copying the template to its FTP storage (used by deploy-template panels); ask an "
                "administrator to check the server's storage settings.")
    else:
        try:
            current = await client.template(int(p["tid"]))
        except EslError as ex:
            raise ToolError(f"template {p['tid']} can no longer be read: {ex}. Nothing was saved.") from ex
        if content_hash(current["content"]) != p["old_hash"]:
            raise ToolError("The template was changed by someone else after the request; nothing was saved. "
                            "Call get_template and request_save_template again.")
        try:
            await client.update_template(int(p["tid"]), name, p["panel_type"], p["item_group"], payload)
        except EslError as ex:
            try:
                now = await client.template(int(p["tid"]))
                stored_ok = same_content(sent, now["content"])[0]
            except EslError:
                stored_ok = False
            if not stored_ok:
                audit.warning("save failed name=%r tid=%s: %s", name, p["tid"], ex)
                raise ToolError(f"The server did not save the template: {ex}") from ex
            result["server_error_after_save"] = (
                f"The template was saved, but the server then reported: {ex}. This usually comes from the "
                "server copying the template to its FTP storage; ask an administrator to check it.")

    rec = await _find(deps, name)
    if not rec:
        raise ToolError(f"The server answered OK, but no template named {name!r} can be found. Check list_templates.")
    result["tid"] = rec.get("tid")
    result["saved"] = True
    audit.info("saved name=%r tid=%s", name, rec.get("tid"))
    try:
        stored = await client.template(int(rec["tid"]))
        ok, problems = same_content(sent, stored.get("content"))
        result["stored_unchanged"] = ok
        if problems:
            result["stored_differences"] = problems
    except EslError as ex:
        result["stored_unchanged"] = None
        result["read_back_error"] = str(ex)

    out: list = [result]
    try:
        img, rotated = await server_preview(client, name, sent)
        view, scale = for_viewing(img)
        result["preview"] = {"source": "server", "size": f"{img.width}x{img.height}",
                             "shown_at_scale": round(scale, 3), "rotated_upright": rotated}
        out.append(Image(data=png_bytes(view), format="png"))
    except EslError as ex:
        result["preview_error"] = str(ex)
    result["next"] = ("Show the user the server preview. The template can be opened and fine-tuned in the "
                      "template editor; to change it here, edit and save under a new name"
                      + (" or with replace" if mode == "update" else "") + ".")
    return out
