"""In-process fake of the ESL server REST API (shapes checked against a live v3.2 server)."""

from __future__ import annotations

import base64
import io
import json
import os
import re
from urllib.parse import unquote

import httpx
from PIL import Image

# A real TrueType font so text measurement runs as in production; tests needing it skip without one.
FONT_CANDIDATES = [
    os.environ.get("ESL_TEST_FONT", ""),
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/Library/Fonts/Arial.ttf",
]
FONT_PATH = next((p for p in FONT_CANDIDATES if p and os.path.exists(p)), None)

PANELS = {
    "EPD-230": {"no": 2, "color": "BW", "type": "EPD-230", "width": 296, "height": 128,
                "display_name": "EPD-230 (2.9\" BW)", "default_direction": "landscape", "max_page": 20,
                "template_parameter": {"initialFontSize": 16, "templateSizeRatio": 1, "timeCarousel": False}},
    "EPD-232": {"no": 3, "color": "RBW", "type": "EPD-232", "width": 296, "height": 128,
                "display_name": "EPD-232 (2.9\" RBW)", "default_direction": "landscape", "max_page": 20,
                "template_parameter": {"initialFontSize": 16, "templateSizeRatio": 1, "timeCarousel": False}},
    "EPD-765": {"no": 21, "color": "FULL", "type": "EPD-765", "width": 3200, "height": 1800,
                "display_name": "EPD-765 (25.3\" Full)", "default_direction": "portrait", "max_page": 20,
                "template_parameter": {"initialFontSize": 72, "templateSizeRatio": 0.3, "timeCarousel": False}},
}
FONTS = [
    {"fid": 1, "filename": "NotoSansCJKtc-Regular.otf", "name": "Noto Sans TC", "embedded": True},
    {"fid": 3, "filename": "OpenSans-Regular.ttf", "name": "Open Sans", "embedded": True},
]
FAMILY = '"Open Sans", "Noto Sans TC", "Noto Sans TC"'


def _item(iid, code, amount, desc="MCU ARM Cortex-M3", price=12.5):
    data = {"Part No": code, "Desc": desc, "Amount": amount, "Price": price, "Image": "chip.png",
            "Url": f"https://e.co/{iid}"}
    return {"iid": iid, "code": code, "name": "ChipOrder", "location": "A1", "aid": 1, "content": json.dumps(data)}


ITEMS = [
    _item(1, "771-FS32K148UAT0VLQT", 6),
    _item(2, "634-JG12B500FGM48C", 20, desc="MCU ARM Cortex-M3 with a very long description text"),
    _item(3, "771-FS32K146HNT0VLLGG", 300),
]


def text_item(value, left, top, width, height, size=16, kind="eslText", **kw):
    it = {"type": kind, "value": value, "left": f"{left}px", "top": f"{top}px", "width": f"{width}px",
          "height": f"{height}px", "fontsize": f"{size}px", "fontfamily": FAMILY, "fontweight": "normal",
          "textalign": "left", "color": "#000000", "backgroundcolor": "transparent", "show": "true"}
    it.update(kw)
    return it


def good_template(name="Good", panel="EPD-232"):
    return {
        "name": name, "value": panel, "direction": "landscape", "printDirection": "down", "itemGroup": "ChipOrder",
        "gridLine": "no", "width": "296px", "height": "128px", "backgroundcolor": "#ffffff",
        "items": [
            {"type": "eslShape", "value": "rectangle", "left": "0px", "top": "0px", "width": "296px",
             "height": "26px", "color": "#000000", "backgroundcolor": "#000000", "filledcolor": "#000000",
             "lineWidth": "1", "show": "true"},
            text_item("Part No", 8, 2, 280, 22, 14, color="#ffffff"),
            text_item("Desc", 8, 30, 280, 44, 12),
            text_item("Amount", 200, 76, 88, 40, 26, textalign="right", color="#ff0000"),
            {"type": "eslQrcode", "value": "Url", "left": "8px", "top": "78px", "width": "48px", "height": "48px",
             "show": "true"},
        ],
    }


TINY_PNG = base64.b64encode(
    (lambda b: (Image.new("RGB", (40, 10), (0, 0, 0)).save(b, "PNG"), b.getvalue())[1])(io.BytesIO())
).decode()


def _jpeg(w=296, h=128) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (255, 255, 255)).save(buf, "JPEG")
    return buf.getvalue()


class FakeEsl:
    def __init__(self) -> None:
        self.templates = {
            1: {"tid": 1, "name": "Good", "owner": "root", "content": good_template()},
            2: {"tid": 2, "name": "Logo", "owner": "root", "content": {
                **good_template("Logo"), "items": [
                    {"type": "eslImage", "value": "__userDefined__", "sample": "data:image/png;base64," + TINY_PNG * 4,
                     "left": "4px", "top": "4px", "width": "80px", "height": "20px", "show": "true"}]}},
            3: {"tid": 3, "name": "Poster", "owner": "root", "content": {
                **good_template("Poster", "EPD-765"), "direction": "portrait", "width": "3200px", "height": "1800px",
                "items": [text_item("Desc", 100, 100, 1600, 120, 80)]}},
        }
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = unquote(request.url.path)
        q = dict(request.url.params)
        accept = request.headers.get("accept", "")
        if path == "/esl/v1/accounts/login":
            return httpx.Response(200, json={"result": True, "rid": 1, "aid": 1})
        if path == "/esl/v1/settings":
            return httpx.Response(200, json={"Custom": {"Config": {"panelType": json.dumps({"model": PANELS})}}})
        if path == "/esl/v1/fonts":
            return httpx.Response(200, json={"fonts": FONTS})
        m = re.fullmatch(r"/esl/v1/fonts/file/(\d+)", path)
        if m:
            if "json" in accept and "*/*" not in accept:
                return httpx.Response(406, json={"ErrorCode": "406"})
            if not FONT_PATH:
                return httpx.Response(404, json={"ErrorCode": "1304", "Description": "no font"})
            return httpx.Response(200, content=open(FONT_PATH, "rb").read(),
                                  headers={"content-type": "text/plain"})
        if path == "/esl/v1/templates/simple":
            return httpx.Response(200, json={"templates": [
                {"tid": t["tid"], "name": t["name"], "itemgroup": t["content"]["itemGroup"],
                 "paneltype": t["content"]["value"]} for t in self.templates.values()]})
        m = re.fullmatch(r"/esl/v1/templates/(\d+)", path)
        if m:
            t = self.templates.get(int(m.group(1)))
            return httpx.Response(200, json=t) if t else httpx.Response(404, json={"ErrorCode": "1304"})
        m = re.fullmatch(r"/esl/v1/templates/preview(?:/image)?/([^/]+)/([^/]+)", path)
        if m:
            t = next((t for t in self.templates.values() if t["name"] == m.group(1)), None)
            if not t:
                return httpx.Response(404, json={"Field": "esltemplate", "ErrorCode": "1304",
                                                 "Description": "DB Object Not Found"},
                                      headers={"content-type": "image/png"})
            panel = PANELS[t["content"]["value"]]
            return httpx.Response(200, content=_jpeg(panel["width"] // 10 if panel["width"] > 1000 else panel["width"],
                                                     panel["height"] // 10 if panel["width"] > 1000 else panel["height"]),
                                  headers={"content-type": "image/png"})
        if path == "/esl/v1/items" or path.startswith("/esl/v1/items/name/"):
            group = path.rsplit("/", 1)[1] if path.startswith("/esl/v1/items/name/") else None
            rows = [i for i in ITEMS if group is None or i["name"] == group]
            size, no = int(q.get("pageSize", 20)), int(q.get("no", 1))
            return httpx.Response(200, json={"items": rows[(no - 1) * size: no * size]})
        m = re.fullmatch(r"/esl/v1/items/itemcode/(.+)", path)
        if m:
            rows = [i for i in ITEMS if i["code"] == m.group(1)]
            return httpx.Response(200, json={"items": rows})
        m = re.fullmatch(r"/esl/v1/images/([^/]+)/([^/]+)", path)
        if m:
            return httpx.Response(200, content=base64.b64decode(TINY_PNG), headers={"content-type": "image/png"})
        return httpx.Response(404, json={"ErrorCode": "404", "Description": f"no route {path}"})
