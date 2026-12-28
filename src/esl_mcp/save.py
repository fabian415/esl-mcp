"""Phase 3: saving a template to the ESL server.

Saving is two steps (see save_tools.py): request_save_template runs everything below that does
not change the server and returns a confirm token; confirm_action sends the template.

What the server and the editor need, beyond what validate.py checks for rendering
(ESL-Server TemplateMgmt.addTemplate / putTemplate, ESL-EI-WebApp frmEsltemplate.js):
- Template names are unique across the server (database constraint UK_ESLTEMPLATE_NAME). The name
  also becomes a URL path segment (preview) and a file name (FTP copy for deploy-template panels).
- POST answers only {result: true}; the new tid is found by name afterwards.
- POST writes the database first, then copies to FTP storage; an FTP failure returns an error after
  the template was saved, so after any error we look the template up again before reporting.
- PUT replaces name, panel type, item group and the whole content.
- Panels with support_deploy_template refuse templates with more than 30 'set data' objects.
- The editor (eslJson2HTML) loads label text with .html() and saves it with .text(): '<', '>' and
  HTML entities do not survive a round trip through the editor.
- The editor draws barcodes / QR codes from 'sample' (a real value for field-bound codes) and checks
  it when saving: EAN-13 13 digits, EAN-8 8, UPC-A 12, UPC-E 8, ITF even digits, code39/128 <= 80.
- Field-bound images keep 'itemgroup' and a picture in 'sample' for the editor canvas.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import re
import uuid
from typing import Any

from PIL import Image as PILImage

from .codes import barcode_width
from .context import Context, sample_values
from .schema import USER_DEFINED, bound_field, box

NAME_MAX = 100
# Path separators and characters that break the preview URL or the FTP file name.
NAME_FORBIDDEN = set('/\\?#%<>:"|*')
SET_DATA_LIMIT = 30
LARGE_PAYLOAD = 5_000_000

# The editor's own placeholder values (frmEsltemplate.js strSampleBarcode*).
EDITOR_DEFAULT_SAMPLE = {"ean13": "9780201379624", "ean8": "90311017", "upc": "725272730706",
                         "upce": "01234565", "int25": "1234567890", "code39": "CAR001", "code128": "CAR001"}
EDITOR_SAMPLE_RULE = {
    "ean13": re.compile(r"^\d{13}$"), "ean8": re.compile(r"^\d{8}$"), "upc": re.compile(r"^\d{12}$"),
    "upce": re.compile(r"^\d{8}$"), "int25": re.compile(r"^(\d\d)*$"),
}
ENTITY = re.compile(r"&(#\d+|#x[0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")


def check_name(name: Any) -> str:
    """The template name to save under; ValueError with the reason when it is not usable."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("a template name is required")
    n = name.strip()
    if len(n) > NAME_MAX:
        raise ValueError(f"template name is {len(n)} characters; keep it to {NAME_MAX}")
    bad = sorted({ch for ch in n if ch in NAME_FORBIDDEN or ord(ch) < 32})
    if bad:
        shown = " ".join(repr(c) for c in bad)
        raise ValueError(f"template name contains {shown}; these break the preview URL or the server's "
                         "file copy of the template")
    return n


def editor_sample_ok(kind: str, value: Any) -> bool:
    if not isinstance(value, str) or value == "":
        return False
    rule = EDITOR_SAMPLE_RULE.get(kind)
    if rule:
        return bool(rule.match(value))
    return len(value) <= 80  # code39 / code128


def content_hash(content: dict) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def serialize(content: dict) -> str:
    """The 'content' string sent to the server (the editor sends JSON.stringify(content))."""
    return json.dumps(content, ensure_ascii=False, separators=(",", ":"))


def _thumbnail(raw: bytes, size: tuple[int, int]) -> str | None:
    try:
        img = PILImage.open(io.BytesIO(raw))
        img.load()
    except Exception:  # noqa: BLE001 - not an image the editor could show either
        return None
    img = img.convert("RGBA") if img.mode in ("P", "LA", "RGBA") else img.convert("RGB")
    w, h = size
    if w > 0 and h > 0 and (img.width > w * 2 or img.height > h * 2):
        img.thumbnail((w * 2, h * 2))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


async def editor_ready(content: dict, ctx: Context, client) -> tuple[dict, list[str]]:
    """A copy of the template with what the template editor expects of a saved template:
    an id and 'show' on every item, a real 'sample' on field-bound barcodes / QR codes, and
    'itemgroup' plus a sample picture on images. The server's rendering is unchanged."""
    c = copy.deepcopy(content)
    notes: list[str] = []
    group = c.get("itemGroup") or ""
    pictures: dict[str, str | None] = {}
    for i, it in enumerate(c.get("items") or []):
        if not isinstance(it, dict):
            continue
        it.setdefault("id", str(uuid.uuid4()))
        if it.get("show") in (None, ""):
            it["show"] = "true"
        t = it.get("type")
        fld = bound_field(it)
        if t == "eslBarcode" and fld:
            kind = str(it.get("barcodetype") or "").lower()
            if not editor_sample_ok(kind, it.get("sample")):
                good = [v for _, v in sample_values(ctx, fld)
                        if editor_sample_ok(kind, v) and barcode_width(kind, v)[1] is None]
                it["sample"] = good[0] if good else EDITOR_DEFAULT_SAMPLE.get(kind, "CAR001")
                if not good:
                    notes.append(f"items[{i}] barcode '{fld}': no item value is a valid {kind}; the editor shows "
                                 f"its placeholder {it['sample']!r}")
        elif t == "eslQrcode" and fld and not it.get("sample"):
            vals = [v for _, v in sample_values(ctx, fld) if v]
            it["sample"] = vals[0] if vals else "sample"
        elif t == "eslImage":
            it["itemgroup"] = group
            if fld and not it.get("sample"):
                name = next((v for _, v in sample_values(ctx, fld) if v), None)
                if name and name not in pictures:
                    try:
                        b = box(it) or (0, 0, 0, 0)
                        pictures[name] = _thumbnail(await client.image(group, name), (b[2], b[3]))
                    except Exception:  # noqa: BLE001 - the editor then shows an empty box
                        pictures[name] = None
                if name and pictures.get(name):
                    it["sample"] = pictures[name]
                else:
                    notes.append(f"items[{i}] image '{fld}': no picture found for the editor preview; the label "
                                 "itself still shows each item's picture")
    return c, notes


def save_checks(content: dict, panel: dict | None) -> list[dict]:
    """Problems that stop the save (error) or that the user should know about (warning)."""
    out: list[dict] = []

    def add(sev: str, code: str, msg: str, item: int | None = None) -> None:
        issue: dict[str, Any] = {"severity": sev, "code": code}
        if item is not None:
            issue["item"] = item
        issue["message"] = msg
        out.append(issue)

    if not content.get("itemGroup"):
        add("error", "NO_ITEM_GROUP", "itemGroup is empty; the server refuses templates without an item group")
    set_data = 0
    for i, it in enumerate(content.get("items") or []):
        if not isinstance(it, dict):
            continue
        t, v = it.get("type"), it.get("value")
        if t == "eslLabel" and isinstance(v, str):
            if "<" in v or ">" in v:
                add("error", "LABEL_HTML", f"items[{i}] label {v[:40]!r} contains '<' or '>': the template editor "
                    "loads label text as HTML, so it would be shown (and saved again) differently", i)
            elif ENTITY.search(v):
                add("warning", "LABEL_ENTITY", f"items[{i}] label {v[:40]!r} contains an HTML entity; after opening "
                    "and saving in the template editor it becomes the character it stands for", i)
        if t == "eslBarcode" and v == USER_DEFINED:
            kind = str(it.get("barcodetype") or "").lower()
            if not editor_sample_ok(kind, it.get("sample")):
                add("error", "BARCODE_SAMPLE", f"items[{i}] fixed {kind} barcode {it.get('sample')!r}: the template "
                    "editor refuses to save this value (EAN-13 needs 13 digits, EAN-8 8, UPC-A 12, UPC-E 8, "
                    "ITF an even number of digits, code39/128 at most 80 characters)", i)
        if t == "eslText" and str(it.get("setData", "")).lower() == "true":
            set_data += 1
        elif t == "eslImage" and v != USER_DEFINED:
            set_data += 1
    if panel and panel.get("support_deploy_template") and set_data > SET_DATA_LIMIT:
        add("error", "SET_DATA_LIMIT", f"{set_data} set-data objects (texts with setData, field images); panels "
            f"of type {panel.get('type')} take at most {SET_DATA_LIMIT}")
    return out


def diff(old: dict, new: dict) -> dict:
    """What replacing `old` with `new` changes, for the confirmation summary."""
    out: dict[str, Any] = {}
    for key, label in (("name", "name"), ("value", "panel_type"), ("itemGroup", "item_group"),
                       ("direction", "direction"), ("backgroundcolor", "background")):
        if old.get(key) != new.get(key):
            out[label] = {"from": old.get(key), "to": new.get(key)}

    def fields(c: dict) -> set[str]:
        return {f for f in (bound_field(it) for it in c.get("items") or [] if isinstance(it, dict)) if f}

    def labels(c: dict) -> set[str]:
        return {str(it.get("value")) for it in c.get("items") or []
                if isinstance(it, dict) and it.get("type") == "eslLabel"}

    out["items"] = {"from": len(old.get("items") or []), "to": len(new.get("items") or [])}
    f_old, f_new = fields(old), fields(new)
    if f_old != f_new:
        out["fields_added"] = sorted(f_new - f_old)
        out["fields_removed"] = sorted(f_old - f_new)
    l_old, l_new = labels(old), labels(new)
    if l_old != l_new:
        out["labels_added"] = sorted(l_new - l_old)[:10]
        out["labels_removed"] = sorted(l_old - l_new)[:10]
    return out


def same_content(sent: dict, stored: Any) -> tuple[bool, list[str]]:
    """Compare what was sent with what the server returns, key by key."""
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except ValueError:
            return False, ["stored content is not JSON"]
    if not isinstance(stored, dict):
        return False, ["stored content is not an object"]
    problems: list[str] = []
    for k in sorted(set(sent) | set(stored)):
        if k == "items":
            continue
        if sent.get(k) != stored.get(k):
            problems.append(f"{k}: sent {sent.get(k)!r}, stored {stored.get(k)!r}")
    a, b = sent.get("items") or [], stored.get("items") or []
    if len(a) != len(b):
        problems.append(f"items: sent {len(a)}, stored {len(b)}")
    else:
        for i, (x, y) in enumerate(zip(a, b)):
            if x != y:
                keys = sorted(k for k in set(x) | set(y) if x.get(k) != y.get(k))
                problems.append(f"items[{i}] differs in {', '.join(keys[:6])}")
    return not problems, problems[:10]
