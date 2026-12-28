"""Template JSON as stored by the editor (eslHTML2Json) and read by the server (ESLLib).

Template:
  {name, value: <panel type>, direction: landscape|portrait, printDirection: up|down,
   itemGroup, gridLine: yes|no, width: "<n>px", height: "<n>px", backgroundcolor: "#rrggbb",
   items: [...]}
Items are absolutely positioned; left/top/width/height/fontsize are strings with a "px" suffix.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

ITEM_TYPES = ("eslLabel", "eslText", "eslImage", "eslShape", "eslLine", "eslBarcode", "eslQrcode",
              "eslTime", "eslCars", "eslGroup")
TEXT_TYPES = ("eslLabel", "eslText", "eslTime")
# Items whose value names an item field (eslImage / barcode / QR may instead use "__userDefined__" + sample)
BOUND_TYPES = ("eslText", "eslBarcode", "eslQrcode", "eslImage", "eslCars")
USER_DEFINED = "__userDefined__"
SHAPES = ("rectangle", "circle", "triangle")

# Keys the server reads with JSONObject.getString(): a number or boolean there makes rendering fail.
STRING_KEYS = ("type", "top", "left", "width", "height", "fontsize", "fontfamily", "textalign", "fontweight",
               "backgroundcolor", "color", "filledcolor", "lineWidth", "direction", "sample", "itemgroup",
               "setData", "show", "barcodetype", "ditheringMethod")
PX_KEYS = ("left", "top", "width", "height")


def px(value: Any) -> int | None:
    """Server parsing (ImageTemplate.getPixel): strip the last two characters, float, truncate."""
    if not isinstance(value, str) or not value.endswith("px"):
        return None
    try:
        return int(float(value[:-2]))
    except ValueError:
        return None


def box(item: dict) -> tuple[int, int, int, int] | None:
    vals = [px(item.get(k)) for k in PX_KEYS]
    if any(v is None for v in vals):
        return None
    return tuple(vals)  # type: ignore[return-value]


def parse_content(arg: Any) -> dict:
    """Accept a template content dict, its JSON string, or a whole template record {tid, name, content}."""
    if isinstance(arg, str):
        arg = json.loads(arg)
    if not isinstance(arg, dict):
        raise ValueError("template content must be a JSON object")
    if "items" not in arg and isinstance(arg.get("content"), (dict, str)):
        return parse_content(arg["content"])
    return arg


class BlobStore:
    """Keeps big inline images (data: URIs in 'sample') out of the model's context.

    shrink() swaps them for 'blob:<id>' tokens; expand() puts them back before rendering or saving."""

    MIN_LEN = 256

    def __init__(self) -> None:
        self._blobs: dict[str, str] = {}

    def shrink(self, content: dict) -> tuple[dict, int]:
        out = copy.deepcopy(content)
        n = 0
        for item in out.get("items") or []:
            s = item.get("sample")
            if isinstance(s, str) and s.startswith("data:") and len(s) >= self.MIN_LEN:
                key = "blob:" + hashlib.sha1(s.encode("utf-8")).hexdigest()[:12]
                self._blobs[key] = s
                item["sample"] = key
                n += 1
        return out, n

    def add(self, data_uri: str) -> str:
        """Keep a data URI (e.g. a picture load_image read from a file) and return its token."""
        key = "blob:" + hashlib.sha1(data_uri.encode("utf-8")).hexdigest()[:12]
        self._blobs[key] = data_uri
        return key

    def resolve(self, value: str) -> str | None:
        """A 'blob:' token -> its data URI (other values unchanged); None for an unknown token."""
        if isinstance(value, str) and value.startswith("blob:"):
            return self._blobs.get(value)
        return value

    def expand(self, content: dict) -> tuple[dict, list[str]]:
        out = copy.deepcopy(content)
        missing = []
        for item in out.get("items") or []:
            s = item.get("sample")
            if isinstance(s, str) and s.startswith("blob:"):
                if s in self._blobs:
                    item["sample"] = self._blobs[s]
                else:
                    missing.append(s)
        return out, missing


def bound_field(item: dict) -> str | None:
    """Item field an element reads, or None (labels, shapes, user-defined barcodes/images)."""
    t = item.get("type")
    if t not in BOUND_TYPES:
        return None
    v = item.get("value")
    if not isinstance(v, str) or not v or v == USER_DEFINED:
        return None
    return v


def field_text(data: dict, key: str) -> str | None:
    """data.get(key).toString() as Java's org.json would print it; None when the key is missing."""
    if key not in data:
        return None
    v = data[key]
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return repr(v)  # org.json keeps 6.0 as Double -> "6.0"
    return str(v)


def parse_show(show: Any) -> tuple[str, str | None, str | None, str | None]:
    """('always'|'never'|'condition'|'invalid', field, operator, operand) like ImageTemplate.addItemstoTemplate."""
    if show is None:
        return ("always", None, None, None)
    if not isinstance(show, str):
        return ("invalid", None, None, None)
    s = show.strip()
    if s == "" or s.lower() == "true":
        return ("always", None, None, None)
    parts = s.split("]")
    if len(parts) == 2:
        head = parts[0].split("[")
        if len(head) == 2:
            rest = [p for p in parts[1].split(" ") if p]
            if len(rest) == 2:
                return ("condition", head[1], rest[0], rest[1])
    return ("never" if s.lower() == "false" else "invalid", None, None, None)


def numeric_equality_works(v: Any) -> bool:
    """The server compares numbers in show conditions with Java '==' on boxed objects (identity).
    That only works for Integers in the JVM's cache range (-128..127); Doubles never compare equal."""
    return isinstance(v, int) and not isinstance(v, bool) and -128 <= v <= 127


def show_passes(show: Any, data: dict) -> bool:
    """Whether the server draws the item for this data (including its quirks)."""
    kind, key, op, ans = parse_show(show)
    if kind == "always":
        return True
    if kind != "condition" or key not in data:
        return False
    v = data[key]
    if isinstance(v, bool):
        # value == ans compares object identity in Java: Boolean.valueOf is cached, so == works
        b = ans.lower() == "true"
        return (op == "==" and v == b) or (op == "!=" and v != b)
    if isinstance(v, (int, float)):
        try:
            a = int(ans) if isinstance(v, int) else float(ans)
        except ValueError:
            return False  # Integer.parseInt / Double.parseDouble fails -> item not drawn
        if numeric_equality_works(v):
            eq = v == a
        else:
            eq = False  # boxed objects compared by identity
        return {">": v > a, "<": v < a, ">=": v >= a, "<=": v <= a, "==": eq, "!=": not eq}.get(op, False)
    if isinstance(v, str):
        if op == "==":
            return v.lower() == ans.lower()
        if op == "!=":
            return v.lower() != ans.lower()
    return False
