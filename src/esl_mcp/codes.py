"""Barcode / QR code geometry as the ESL server draws them (zxing, see ESLLib ImageItem).

1-D barcodes are NOT stretched to the box: zxing encodes at 1 px per module, the server
clears (codeWidth + 10) x boxHeight to white and draws bars at (left + 5, top + 5) with
height boxHeight - 10. A long value therefore runs past the right edge of its box.

QR codes use error level L, no quiet zone, and are scaled by an integer factor to fit the
box (centered). A box smaller than the symbol is overrun.
"""

from __future__ import annotations

import re

import segno

BARCODE_TYPES = ("code39", "code128", "ean13", "ean8", "upc", "upce", "int25")

_CODE39_CHARS = set("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-. $/+%")


def _ean_checksum_ok(digits: str) -> bool:
    body, check = digits[:-1], int(digits[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def _code128_codes(value: str) -> int:
    """Number of symbol codes zxing's Code128Writer emits (start + data + switches + check)."""
    codes = 1  # start
    i, current = 0, None
    n = len(value)
    while i < n:
        run = len(re.match(r"\d*", value[i:]).group(0))
        use_c = run >= 4 or (run >= 2 and run == n - i and run % 2 == 0 and current in (None, "C"))
        if use_c:
            if current not in (None, "C"):
                codes += 1
            current = "C"
            pairs = run // 2
            codes += pairs
            i += pairs * 2
        else:
            if current not in (None, "B"):
                codes += 1
            current = "B"
            codes += 1
            i += 1
    return codes + 1  # check symbol


def barcode_width(kind: str, value: str) -> tuple[int | None, str | None]:
    """(drawn bar width in px, error). Width excludes the 5 px padding on each side."""
    kind = (kind or "").lower()
    v = value or ""
    if kind == "code39":
        if len(v) > 80:
            return None, "code39 holds at most 80 characters"
        # characters outside the basic set use 2 symbols (full-ASCII mode)
        length = sum(1 if c in _CODE39_CHARS else 2 for c in v)
        if any(ord(c) > 127 for c in v):
            return None, "code39 cannot encode non-ASCII characters"
        return 24 + 1 + 13 * length + 1, None
    if kind == "code128":
        if any(ord(c) > 127 for c in v):
            return None, "code128 cannot encode non-ASCII characters"
        if len(v) > 80:
            return None, "code128 holds at most 80 characters"
        return 11 * _code128_codes(v) + 13 + 1, None
    if kind in ("ean13", "upc", "ean8", "upce"):
        if not v.isdigit():
            return None, f"{kind} needs digits only"
        lengths = {"ean13": (12, 13), "upc": (11, 12), "ean8": (7, 8), "upce": (7, 8)}[kind]
        if len(v) not in lengths:
            return None, f"{kind} needs {lengths[0]} or {lengths[1]} digits (got {len(v)})"
        full = lengths[1]
        if len(v) == full:
            check = ("0" + v) if kind == "upc" else v
            if kind != "upce" and not _ean_checksum_ok(check):
                return None, f"{kind} check digit is wrong"
        if kind == "upce" and v[0] not in "01":
            return None, "upce must start with 0 or 1"
        return {"ean13": 95, "upc": 95, "ean8": 67, "upce": 51}[kind] + 1, None
    if kind == "int25":
        if not v.isdigit() or len(v) % 2:
            return None, "int25 (ITF) needs an even number of digits"
        return 9 + 9 * len(v) + 1, None
    return None, f"unsupported barcodetype '{kind}' (use one of {', '.join(BARCODE_TYPES)})"


def qr_modules(value: str) -> int | None:
    """QR symbol width in modules at error level L (None when the value is too long)."""
    try:
        return segno.make_qr(value or " ", error="l", boost_error=False).symbol_size(border=0)[0]
    except Exception:  # noqa: BLE001 - segno raises DataOverflowError and friends
        return None


def qr_matrix(value: str) -> list[list[bool]] | None:
    try:
        q = segno.make_qr(value or " ", error="l", boost_error=False)
    except Exception:  # noqa: BLE001
        return None
    return [[bool(c) for c in row] for row in q.matrix_iter(border=0)]


def barcode_modules(kind: str, value: str) -> list[bool] | None:
    """Bar pattern for drawing (python-barcode), or None to draw a generic pattern."""
    try:
        import barcode as pybarcode
        name = {"code39": "code39", "code128": "code128", "ean13": "ean13", "ean8": "ean8",
                "upc": "upca", "int25": "itf"}.get(kind)
        if not name:
            return None
        cls = pybarcode.get_barcode_class(name)
        code = cls(value, add_checksum=False) if name == "code39" else cls(value)
        bits = "".join(code.build())
        return [b == "1" for b in bits]
    except Exception:  # noqa: BLE001
        return None
