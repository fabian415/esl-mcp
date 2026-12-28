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
    "EPD-304": {"no": 6, "color": "FOUR", "type": "EPD-304", "width": 416, "height": 240,
                "display_name": "EPD-304 (3.7\" RBWY)", "default_direction": "landscape", "max_page": 20,
                "template_parameter": {"initialFontSize": 16, "templateSizeRatio": 1, "timeCarousel": False}},
    "EPD-770": {"no": 16, "color": "GRAY", "type": "EPD-770", "width": 1600, "height": 1200,
                "display_name": "EPD-770 (26.6\" Gray)", "default_direction": "portrait", "max_page": 20,
                "template_parameter": {"initialFontSize": 60, "templateSizeRatio": 0.5, "timeCarousel": False,
                                       "defaultPrint": {"landscape": "down", "portrait": "up"}}},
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


def _demo(iid, code, **over):
    data = {"Name": "Organic Whole Milk", "Spec": "1L, keep refrigerated", "Barcode": "4710088412348",
            "Price": "89", "Unit": "per bottle", "PromoPrice": 79, "PromoEnd": "12/31", "PartNo": code,
            "Desc": "Aluminium electrolytic capacitor 470uF 25V", "Location": "B2-07", "Qty": 120,
            "Room": "Room 701", "Time": "14:00 - 15:30", "Subject": "Quarterly business review",
            "Organizer": "Alex Lin", "Image": "milk.png", "BookingUrl": f"https://rooms.example.com/{iid}"}
    data.update(over)
    return {"iid": iid, "code": code, "name": "Demo", "location": "A1", "aid": 1, "content": json.dumps(data)}


ITEMS = [
    _item(1, "771-FS32K148UAT0VLQT", 6),
    _item(2, "634-JG12B500FGM48C", 20, desc="MCU ARM Cortex-M3 with a very long description text"),
    _item(3, "771-FS32K146HNT0VLLGG", 300),
    _demo(11, "D-100"),
    _demo(12, "D-200", Name="Extra Creamy Organic Whole Milk Family Size", Price="1299", PromoPrice=1199,
          Subject="Annual planning workshop with the regional sales and marketing teams"),
    _demo(13, "D-3000-XL", Price="5", Qty=7, Barcode="4710088412355"),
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


def _content(t: dict) -> dict:
    c = t["content"]
    return json.loads(c) if isinstance(c, str) else c


def _error(status: int, code: int, desc: str) -> httpx.Response:
    return httpx.Response(status, json={"ErrorCode": code, "Description": desc})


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
        self.items = [dict(i) for i in ITEMS]
        self.gallery = {"ChipOrder": ["chip.png"], "Demo": ["milk.png"]}
        self.gallery_data: dict[tuple[str, str], bytes] = {}
        self.image_upload_fails: set[str] = set()     # file names the fake upload refuses
        self.image_delete_sticks: set[str] = set()    # file names the fake delete silently keeps
        self.fonts = [dict(f) for f in FONTS]
        self.font_files: dict[int, bytes] = {}        # fid -> bytes of fonts uploaded to the fake
        self.font_ftp_fails = False                   # POST /fonts registers the font, then answers 503
        self.tags = [{"did": 1, "name": "EPD-Tag-0001", "panel_type": "EPD-232", "template": {"tid": 1, "name": "Good"},
                      "item": {"code": "D-100", "name": "Demo"}},
                     {"did": 2, "name": "EPD-Tag-0002", "panel_type": "EPD-232", "template": {"tid": 1, "name": "Good"}},
                     {"did": 3, "name": "EPD-Tag-0003", "panel_type": "EPD-230", "template": {}}]
        # Failure knobs for the save tests
        self.ftp_fails = False      # POST/PUT write the database, then answer 503 (FTP copy failed)
        self.db_fails = False       # POST/PUT answer 500 and store nothing
        self.writes: list[dict] = []

    def _store(self, tid: int, data: dict) -> None:
        # Like the server: content is kept (and returned) as the JSON string that was sent.
        self.templates[tid] = {"tid": tid, "name": data["name"], "owner": "root", "content": data["content"]}

    def _create(self, body: dict) -> httpx.Response:
        self.writes.append({"method": "POST", "body": body})
        if self.db_fails:
            return _error(500, 1500, "database error")
        for data in body["templates"]:
            if any(t["name"] == data["name"] for t in self.templates.values()):
                return _error(500, 1500, 'duplicate key value violates unique constraint "UK_ESLTEMPLATE_NAME"')
            json.loads(data["content"])
            self._store(max(self.templates, default=0) + 1, data)
        if self.ftp_fails:
            return _error(503, 1102, "FTP Connection No response")
        return httpx.Response(200, json={"result": True})

    def _update(self, tid: int, body: dict) -> httpx.Response:
        self.writes.append({"method": "PUT", "tid": tid, "body": body})
        if tid not in self.templates:
            return _error(404, 1304, "DB Object Not Found")
        if self.db_fails:
            return _error(500, 1500, "database error")
        self._store(tid, body)
        if self.ftp_fails:
            return _error(503, 1102, "FTP Connection No response")
        return httpx.Response(200, json={"result": True})

    def _replace_group(self, group: str, body: dict) -> httpx.Response:
        """Like ItemMgmt.addItemWithGroup: delete the group's items, then add (separate transactions)."""
        self.writes.append({"method": "POST", "group": group, "body": body})
        if self.db_fails:
            return _error(500, 1500, "database error")
        self.items = [i for i in self.items if i["name"] != group]
        codes = {i["code"] for i in self.items}
        new = body["items"]
        if any(n["code"] in codes for n in new) or len({n["code"] for n in new}) < len(new):
            return _error(500, 1500, 'duplicate key value violates unique constraint "UK_ESLITEM_CODE"')
        iid = max((i["iid"] for i in self.items), default=0)
        for n in new:
            iid += 1
            self.items.append({"iid": iid, "code": n["code"], "name": n.get("name", ""), "location": n.get("location", ""),
                               "aid": 1, "content": n["content"]})
        return httpx.Response(200, json={"result": True})

    def _delete_template(self, tid: int) -> httpx.Response:
        """Like TemplateMgmt.deleteTemplate: the database row first, then the FTP file."""
        self.writes.append({"method": "DELETE", "tid": tid})
        if tid not in self.templates:
            return _error(404, 1304, "DB Object Not Found")
        if self.db_fails:
            return _error(500, 1500, "database error")
        del self.templates[tid]
        if self.ftp_fails:
            return _error(503, 1102, "FTP Connection No response")
        return httpx.Response(200, json={"result": True})

    def _delete_items(self, body: dict) -> httpx.Response:
        """Like ItemMgmt.deleteItems: every iid must exist; one transaction."""
        self.writes.append({"method": "DELETE", "items": body})
        iids = [int(i["iid"]) for i in body["items"]]
        if any(not any(it["iid"] == iid for it in self.items) for iid in iids):
            return _error(404, 1304, "DB Object Not Found")
        if self.db_fails:
            return _error(500, 1500, "database error")
        self.items = [it for it in self.items if it["iid"] not in iids]
        return httpx.Response(200, json={"result": True})

    def _upload_images(self, group: str, request: httpx.Request) -> httpx.Response:
        """Like ImageMgmt.uploadFiles: the group must have items; same names replace; partial failures
        answer 200 {"result": false, "reason": ...}."""
        if not any(i["name"] == group for i in self.items):
            return _error(404, 1304, "item group not found")
        boundary = request.headers["content-type"].split("boundary=")[1].encode()
        names = []
        for part in request.content.split(b"--" + boundary)[1:-1]:
            head, _, body = part.partition(b"\r\n\r\n")
            m = re.search(rb'filename="([^"]*)"', head)
            names.append((m.group(1).decode("utf-8"), body[:-2]))
        self.writes.append({"method": "POST", "images": group, "names": [n for n, _ in names]})
        failed = [n for n, _ in names if n in self.image_upload_fails]
        g = self.gallery.setdefault(group, [])
        for n, data in names:
            if n not in failed:
                if n not in g:
                    g.append(n)
                self.gallery_data[(group, n)] = data
        if failed:
            return httpx.Response(200, json={"result": False, "reduced_size": 0, "reduced_size_unit": "MB",
                                             "reason": "Due to certain reasons, these files cannot be uploaded: "
                                                       + ", ".join(failed)})
        return httpx.Response(200, json={"result": True, "reduced_size": 0, "reduced_size_unit": "MB"})

    def _upload_font(self, request: httpx.Request) -> httpx.Response:
        """Like FontMgmt.addFont: multipart file / name / description; a used name is 400; a file Java cannot
        load is 400 (here: one fontTools cannot read); then the row; FTP failure answers 503."""
        boundary = request.headers["content-type"].split("boundary=")[1].encode()
        fields: dict[str, tuple[str | None, bytes]] = {}
        for part in request.content.split(b"--" + boundary)[1:-1]:
            head, _, body = part.partition(b"\r\n\r\n")
            name = re.search(rb'name="([^"]*)"', head).group(1).decode()
            fn = re.search(rb'filename="([^"]*)"', head)
            fields[name] = (fn.group(1).decode("utf-8") if fn else None, body[:-2])
        name = fields["name"][1].decode("utf-8").strip()
        filename, data = fields["file"]
        self.writes.append({"method": "POST", "font": name, "filename": filename})
        if any(f["name"] == name for f in self.fonts):
            return _error(400, 1000, "name is duplicated")
        try:
            from fontTools.ttLib import TTFont
            TTFont(io.BytesIO(data), lazy=True).getBestCmap()
        except Exception:  # noqa: BLE001
            return _error(400, 1000, f"file format incorrect [{filename}]")
        fid = max(f["fid"] for f in self.fonts) + 1
        self.fonts.append({"fid": fid, "filename": filename, "name": name,
                           "description": fields["description"][1].decode("utf-8"), "embedded": False})
        self.font_files[fid] = data
        if self.font_ftp_fails:
            return _error(503, 1007, "FTP no response")
        return httpx.Response(200, json={"result": True})

    def _delete_font(self, fid: int) -> httpx.Response:
        """Like FontMgmt.deleteFont: embedded fonts refused; the row first, then the FTP copy."""
        self.writes.append({"method": "DELETE", "fid": fid})
        font = next((f for f in self.fonts if f["fid"] == fid), None)
        if font is None:
            return _error(404, 1304, "fid not found")
        if font.get("embedded"):
            return _error(400, 1000, "embeded cannot be deleted")
        self.fonts.remove(font)
        if self.font_ftp_fails:
            return _error(503, 1007, "FTP no response")
        return httpx.Response(200, json={"result": True})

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
        m = re.fullmatch(r"/esl/v1/fonts/(\d+)", path)
        if m and request.method == "DELETE":
            return self._delete_font(int(m.group(1)))
        if path == "/esl/v1/fonts" and request.method == "POST":
            return self._upload_font(request)
        if path == "/esl/v1/fonts":
            return httpx.Response(200, json={"fonts": self.fonts})
        m = re.fullmatch(r"/esl/v1/fonts/file/(\d+)", path)
        if m:
            if "json" in accept and "*/*" not in accept:
                return httpx.Response(406, json={"ErrorCode": "406"})
            if int(m.group(1)) in self.font_files:
                return httpx.Response(200, content=self.font_files[int(m.group(1))],
                                      headers={"content-type": "text/plain"})
            if not FONT_PATH:
                return httpx.Response(404, json={"ErrorCode": "1304", "Description": "no font"})
            return httpx.Response(200, content=open(FONT_PATH, "rb").read(),
                                  headers={"content-type": "text/plain"})
        if path == "/esl/v1/templates/simple":
            return httpx.Response(200, json={"templates": [
                {"tid": t["tid"], "name": t["name"], "itemgroup": _content(t)["itemGroup"],
                 "paneltype": _content(t)["value"]} for t in self.templates.values()]})
        if path in ("/esl/v1/templates", "/esl/v1/templates/") and request.method == "POST":
            return self._create(json.loads(request.content))
        m = re.fullmatch(r"/esl/v1/templates/(\d+)", path)
        if m and request.method == "PUT":
            return self._update(int(m.group(1)), json.loads(request.content))
        if m and request.method == "DELETE":
            return self._delete_template(int(m.group(1)))
        if path == "/esl/v1/tags":
            size, no = int(q.get("pageSize", 20)), int(q.get("no", 1))
            return httpx.Response(200, json={"tags": self.tags[(no - 1) * size: no * size]})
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
            panel = PANELS[_content(t)["value"]]
            return httpx.Response(200, content=_jpeg(panel["width"] // 10 if panel["width"] > 1000 else panel["width"],
                                                     panel["height"] // 10 if panel["width"] > 1000 else panel["height"]),
                                  headers={"content-type": "image/png"})
        m = re.fullmatch(r"/esl/v1/items/name/([^/]+)", path)
        if m and request.method == "POST":
            return self._replace_group(m.group(1), json.loads(request.content))
        if path == "/esl/v1/items" and request.method == "DELETE":
            return self._delete_items(json.loads(request.content))
        if path == "/esl/v1/items" and request.method != "GET":
            return _error(405, 405, "the fake server does not take this")
        if path == "/esl/v1/images/files" and request.method == "DELETE":
            body = json.loads(request.content)       # like ImageMgmt.deleteFiles: unknown names ignored, always true
            self.writes.append({"method": "DELETE", "images": body["itemgroup"], "names": body["files"]})
            g = self.gallery.get(body["itemgroup"], [])
            self.gallery[body["itemgroup"]] = [n for n in g if n not in body["files"] or n in self.image_delete_sticks]
            return httpx.Response(200, json={"result": True})
        m = re.fullmatch(r"/esl/v1/images/files/([^/]+)", path)
        if m and request.method == "POST":
            return self._upload_images(m.group(1), request)
        if m:
            return httpx.Response(200, json={"filenames": self.gallery.get(m.group(1), [])})
        if path == "/esl/v1/items" or path.startswith("/esl/v1/items/name/"):
            group = path.rsplit("/", 1)[1] if path.startswith("/esl/v1/items/name/") else None
            rows = [i for i in self.items if group is None or i["name"] == group]
            size, no = int(q.get("pageSize", 20)), int(q.get("no", 1))
            return httpx.Response(200, json={"items": rows[(no - 1) * size: no * size]})
        m = re.fullmatch(r"/esl/v1/items/itemcode/(.+)", path)
        if m:
            rows = [i for i in self.items if i["code"] == m.group(1)]
            return httpx.Response(200, json={"items": rows})
        m = re.fullmatch(r"/esl/v1/images/([^/]+)/([^/]+)", path)
        if m:
            return httpx.Response(200, content=base64.b64decode(TINY_PNG), headers={"content-type": "image/png"})
        return httpx.Response(404, json={"ErrorCode": "404", "Description": f"no route {path}"})
