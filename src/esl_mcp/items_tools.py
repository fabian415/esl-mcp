"""Upload sample item data (an item group) so templates can be designed and previewed with it.

request_upload_items (changes nothing) -> show the summary, ask -> confirm_action uploads.

What the server does (ESL-Server WebApp/.../rest/esl/ItemMgmt.addItemWithGroup, EslBean):
- An item group is nothing but the 'name' of its items; there is no separate group object.
- POST /esl/v1/items/name/{group} DELETES all items of that group, then adds the new ones, in two
  separate transactions. Item codes are unique server-wide (UK_ESLITEM_CODE): a code used by another
  group makes the add fail after the delete, which leaves the group empty.
- POST /esl/v1/items (without a group) deletes the items of EVERY group: never used here.
- Each item: code, name (= group), location (used to find labels by location), content (JSON string of
  the field values). The Item Data page uses the first column as code and the second as location.
- A template bound to a field that an item lacks fails to render completely, so every item must have
  every field.

Creating a new group is allowed with ESL_WRITE=create; replacing the items of an existing group needs
ESL_WRITE=update, lists the labels and templates that use it, and restores the old items when the
upload fails.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .client import EslError, item_data
from .deps import Deps
from .save import NAME_FORBIDDEN
from .save_tools import register_confirm
from .schema import bound_field
from .tools import ALWAYS_LOAD

audit = logging.getLogger("esl_mcp.audit")

ACTION = "upload_items"
MAX_ITEMS = 1000
IMAGE_EXT = re.compile(r"\.(png|jpe?g|bmp|gif)$", re.I)
EAN_NAME = re.compile(r"barcode|ean|jan|upc|gtin|條碼", re.I)
ASK = ("Nothing has been uploaded yet. Show the user the summary and warnings (and, when replacing, what will "
       "be deleted) and ask whether to upload. Call confirm_action with this token ONLY after the user "
       "explicitly agrees in this conversation.")


def check_group_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("an item group name is required")
    n = name.strip()
    if len(n) > 100:
        raise ValueError("keep the item group name to 100 characters")
    bad = sorted({ch for ch in n if ch in NAME_FORBIDDEN or ord(ch) < 32})
    if bad:
        raise ValueError(f"item group name contains {' '.join(repr(c) for c in bad)}; it becomes part of URLs")
    return n


def check_digit(body: str) -> str:
    """EAN-13 / EAN-8 / UPC-A check digit for the digits without it."""
    s = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return str((10 - s % 10) % 10)


def fix_check_digit(value: Any) -> tuple[str | None, str | None]:
    """(fixed value or None if unchanged, problem or None). 7 / 11 / 12 digits get a check digit appended
    (EAN-8 / UPC-A / EAN-13); 8 / 13 digits get the last digit corrected. 12 digits are read as EAN-13
    without its check digit, so give UPC-A codes as 11 digits."""
    v = str(value).strip()
    if not v.isdigit():
        return None, f"{v!r} is not all digits"
    if len(v) in (7, 11, 12):
        return v + check_digit(v), None
    if len(v) in (8, 13):
        good = v[:-1] + check_digit(v[:-1])
        return (good if good != v else None), None
    return None, f"{v!r} has {len(v)} digits (EAN-13 13, UPC-A 12, EAN-8 8)"


def ean_ok(value: Any) -> bool:
    v = str(value).strip()
    return v.isdigit() and len(v) in (8, 12, 13) and v[-1] == check_digit(v[:-1])


def _hash_items(items: list[dict]) -> str:
    rows = sorted((str(i.get("code")), json.dumps(item_data(i), sort_keys=True, ensure_ascii=False)) for i in items)
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()


def _short(v: Any, n: int = 40) -> Any:
    return v[: n - 1] + "…" if isinstance(v, str) and len(v) > n else v


def register_items(mcp: FastMCP, deps: Deps) -> None:
    client = deps.client
    mode = deps.settings.write_mode

    @mcp.tool(annotations=ToolAnnotations(title="Request uploading item data (step 1 of 2)", readOnlyHint=True,
                                          openWorldHint=False), meta=ALWAYS_LOAD)
    async def request_upload_items(
        item_group: Annotated[str, Field(description="Item group (data source) name. New by default.")],
        items: Annotated[list[dict[str, Any]], Field(description="One object per item: field name -> value. Every item must have the same fields.")],
        code_field: Annotated[str | None, Field(description="Field whose value is the item code (unique on the whole server). Default: the first field.")] = None,
        location_field: Annotated[str | None, Field(description="Field used as the item's location mark. Default: none.")] = None,
        fix_check_digits: Annotated[list[str] | None, Field(description="Barcode fields whose check digit the server computes: give EAN-13 as 12 digits, UPC-A as 11, EAN-8 as 7 (full 13 / 8 digit codes get the last digit corrected).")] = None,
        replace: Annotated[bool, Field(description="Replace ALL items of an existing group (needs ESL_WRITE=update).")] = False,
    ) -> dict:
        """Prepare uploading item data (e.g. realistic sample data for designing a template) as an item group.
        Changes nothing: checks the data and returns a summary and a confirm_token; upload with
        confirm_action(token) only after the user agrees. Afterwards list_item_groups, compose_template and
        the server's own preview use this data.

        Good sample data looks real and covers the worst cases the label must survive: 5-20 items, the
        field names and value formats the customer's system will send (prices as plain numbers like "1280"
        unless the system sends currency text, dates in its format), at least one item with the longest
        realistic values (long product names, many-digit prices), one with short values, and optional
        fields left empty where that happens. Barcodes must be valid: list those fields in fix_check_digits.
        Item codes must be unique on the whole server: use a clear prefix (e.g. 'DEMO-001')."""
        try:
            group = check_group_name(item_group)
        except ValueError as ex:
            raise ToolError(str(ex)) from ex
        if not items:
            raise ToolError("items is empty")
        if len(items) > MAX_ITEMS:
            raise ToolError(f"{len(items)} items; upload at most {MAX_ITEMS} at a time")
        if replace and mode != "update":
            raise ToolError("Replacing the items of an existing group is turned off on this server (ESL_WRITE="
                            f"{mode}). Upload the sample data as a new item group instead.")

        errors: list[str] = []
        warnings: list[str] = []
        fields = list(items[0].keys())
        if not fields:
            raise ToolError("items[0] has no fields")
        for i, it in enumerate(items):
            if not isinstance(it, dict):
                errors.append(f"items[{i}] is not an object")
                continue
            missing = [f for f in fields if f not in it]
            extra = [f for f in it if f not in fields]
            if missing or extra:
                errors.append(f"items[{i}]: every item needs the same fields (a template bound to a missing field "
                              f"fails to render); missing {missing}, extra {extra}")
            for k, v in it.items():
                if isinstance(v, (dict, list)):
                    errors.append(f"items[{i}].{k}: values must be text or numbers, not {type(v).__name__}")
                elif isinstance(v, float) and v.is_integer():
                    warnings.append(f"items[{i}].{k} = {v}: the server shows it as {v!r}; send {int(v)} or text")
        code_field = code_field or fields[0]
        for f, label in ((code_field, "code_field"), (location_field, "location_field")):
            if f is not None and f not in fields:
                errors.append(f"{label} {f!r} is not a field; fields: {fields}")
        if errors:
            raise ToolError("Not uploaded:\n- " + "\n- ".join(errors[:10]))

        rows = [dict(it) for it in items]
        fixes: list[str] = []
        for f in fix_check_digits or []:
            if f not in fields:
                raise ToolError(f"fix_check_digits: {f!r} is not a field")
            for i, r in enumerate(rows):
                if r[f] in (None, ""):
                    continue
                fixed, problem = fix_check_digit(r[f])
                if problem:
                    raise ToolError(f"items[{i}].{f}: {problem}")
                if fixed:
                    fixes.append(f"items[{i}].{f}: {r[f]} -> {fixed}")
                    r[f] = fixed
        for f in fields:
            if f in (fix_check_digits or []) or not EAN_NAME.search(f):
                continue
            bad = [str(r[f]) for r in rows if str(r[f]).isdigit() and len(str(r[f])) in (8, 13) and not ean_ok(r[f])]
            if bad:
                warnings.append(f"{f}: {len(bad)} value(s) have a wrong check digit for EAN/UPC (e.g. {bad[0]}); "
                                f"pass fix_check_digits=['{f}'] or the barcode will not be drawn")

        codes = [str(r[code_field]).strip() for r in rows]
        if any(not c for c in codes):
            raise ToolError(f"every item needs a value in the code field {code_field!r}")
        dup = sorted({c for c in codes if codes.count(c) > 1})
        if dup:
            raise ToolError(f"item codes must be unique; repeated: {dup[:5]}")

        try:
            everything = await client.items(limit=20000)
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        existing = [it for it in everything if it.get("name") == group]
        taken = {str(it.get("code")): it.get("name") for it in everything if it.get("name") != group}
        clash = [c for c in codes if c in taken]
        if clash:
            raise ToolError(f"item code(s) already used by another group: {', '.join(f'{c} ({taken[c]})' for c in clash[:5])}. "
                            "Codes are unique on the whole server; use another prefix.")
        if existing and not replace:
            raise ToolError(f"item group {group!r} already has {len(existing)} item(s). Use a new group name for "
                            "sample data" + (", or replace=True to delete and replace all of them" if mode == "update" else ""))

        summary: dict[str, Any] = {
            "action": "Replace ALL items of an existing item group" if existing else "Create a new item group",
            "item_group": group, "items": len(rows), "code_field": code_field, "location_field": location_field,
            "fields": [{"name": f, "type": type(rows[0][f]).__name__,
                        "example": _short(str(rows[0][f])),
                        "longest": _short(max((str(r[f]) for r in rows), key=len))} for f in fields],
            "first_items": [{k: _short(str(v), 30) for k, v in r.items()} for r in rows[:3]],
        }
        if fixes:
            summary["check_digits_fixed"] = fixes[:20]
        if existing:
            old_fields = set().union(*(item_data(it).keys() for it in existing))
            summary["deletes"] = {"items": len(existing), "codes": [str(it.get("code")) for it in existing][:10]}
            gone = sorted(old_fields - set(fields))
            if gone:
                summary["fields_removed"] = gone
            try:
                tags = await client.tags()
                old_codes = {str(it.get("code")) for it in existing}
                bound = [t for t in tags if str((t.get("item") or {}).get("code")) in old_codes]
                lost = [t for t in bound if str((t.get("item") or {}).get("code")) not in set(codes)]
                summary["labels_bound_to_its_items"] = len(bound)
                if lost:
                    warnings.append(f"{len(lost)} label(s) are bound to item codes that the new data does not "
                                    f"contain (e.g. {lost[0].get('name')}); they lose their item")
                tpls = [t for t in await client.templates_simple() if t.get("itemgroup") == group]
                summary["templates_using_it"] = [t.get("name") for t in tpls][:10]
                for t in tpls:
                    c = (await client.template(int(t["tid"])))["content"]
                    broken = sorted({f for f in (bound_field(x) for x in c.get("items") or [] if isinstance(x, dict))
                                     if f and f not in fields})
                    if broken:
                        warnings.append(f"template {t.get('name')!r} uses field(s) {broken} that the new data lacks: "
                                        "it will no longer render")
            except EslError as ex:
                warnings.append(f"could not check labels and templates that use this group: {ex}")

        images = [f for f in fields if any(IMAGE_EXT.search(str(r[f])) for r in rows)]
        if images:
            try:
                gallery = set(await client.image_files(group))
            except EslError:
                gallery = set()
            for f in images:
                missing_pics = sorted({str(r[f]) for r in rows if r[f] and str(r[f]) not in gallery})
                if missing_pics:
                    warnings.append(f"{f}: {len(missing_pics)} picture(s) are not in the gallery of {group!r} "
                                    f"(e.g. {missing_pics[0]}); upload them on the Gallery page, or image items show nothing")
        if len(rows) < 3:
            warnings.append("fewer than 3 items: include one with the longest realistic values so text fitting is tested")

        payload = [{"code": c, "name": group,
                    "location": str(r[location_field]) if location_field else "",
                    "content": json.dumps(r, ensure_ascii=False)} for c, r in zip(codes, rows)]
        token = deps.confirm.issue(ACTION, {
            "group": group, "items": payload, "replace": bool(existing),
            "old_hash": _hash_items(existing) if existing else None,
            "backup": [{"code": it.get("code"), "name": group, "location": it.get("location") or "",
                        "content": it.get("content") if isinstance(it.get("content"), str)
                        else json.dumps(it.get("content"), ensure_ascii=False)} for it in existing],
        }, summary)
        audit.info("upload requested group=%r items=%d replace=%s", group, len(rows), bool(existing))
        return {"confirm_token": token, "expires_in_sec": deps.confirm.ttl_sec, "summary": summary,
                "warnings": warnings, "instruction": ASK}

    deps.actions[ACTION] = execute_upload
    register_confirm(mcp, deps)


async def execute_upload(deps: Deps, pending) -> list:
    client = deps.client
    p = pending.params
    group = p["group"]
    audit.info("upload confirmed group=%r items=%d replace=%s", group, len(p["items"]), p["replace"])
    everything = await client.items(limit=20000)
    current = [it for it in everything if it.get("name") == group]
    if not p["replace"] and current:
        raise ToolError(f"item group {group!r} was created in the meantime; nothing was uploaded.")
    if p["replace"] and _hash_items(current) != p["old_hash"]:
        raise ToolError(f"the items of {group!r} changed after the request; nothing was uploaded. Request again.")
    codes = {i["code"] for i in p["items"]}
    clash = [str(it.get("code")) for it in everything if it.get("name") != group and str(it.get("code")) in codes]
    if clash:
        raise ToolError(f"item code(s) {clash[:5]} were taken by another group in the meantime; nothing was uploaded.")

    result: dict[str, Any] = {"action": pending.summary.get("action"), "item_group": group}
    try:
        await client.replace_group_items(group, p["items"])
    except EslError as ex:
        audit.warning("upload failed group=%r: %s", group, ex)
        msg = f"The server did not take the item data: {ex}."
        if p["backup"]:
            try:
                await client.replace_group_items(group, p["backup"])
                msg += f" The previous {len(p['backup'])} item(s) of {group!r} were restored."
            except EslError as ex2:
                msg += (f" Restoring the previous items also failed ({ex2}); the group may now be empty. "
                        "Re-import its data on the Item Data page.")
        raise ToolError(msg) from ex

    back = await client.items(group=group, limit=MAX_ITEMS + 10)
    stored = {str(it.get("code")): item_data(it) for it in back}
    sent = {i["code"]: json.loads(i["content"]) for i in p["items"]}
    differ = [c for c in sent if stored.get(c) != sent[c]]
    result.update({"uploaded": True, "items_stored": len(back), "stored_unchanged": not differ and len(back) == len(sent)})
    if differ:
        result["stored_differences"] = differ[:10]
    audit.info("uploaded group=%r items=%d", group, len(back))
    result["next"] = (f"Item group {group!r} is ready: compose_template / validate_template measure text with this "
                      "data, and saved templates bound to it get a server preview.")
    return [result]
