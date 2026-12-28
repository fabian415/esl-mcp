"""In-process fake of fonts.google.com (metadata + download list) and fonts.gstatic.com (files).

Fonts are built with fontTools so the tests need no network: every glyph is a box, but the character
maps are real, which is what the coverage checks read.
"""

from __future__ import annotations

import functools
import io
import json

import httpx
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen

LATIN = list(range(0x20, 0x7F))
# A Chinese font: ASCII plus the first 1500 unified ideographs and the characters the tests use
CJK = sorted(set(LATIN) | set(range(0x4E00, 0x4E00 + 1500)) | {ord(c) for c in "鮮乳坊全脂特價"})
MISSING_CJK = "龘"   # not in the fake Chinese font


@functools.lru_cache(maxsize=None)
def build_font(family: str, style: str, weight: int, chars: tuple[int, ...], variable: bool = False) -> bytes:
    fb = FontBuilder(1000, isTTF=True)
    names = [".notdef"] + [f"u{c:04X}" for c in chars]
    fb.setupGlyphOrder(names)
    fb.setupCharacterMap({c: f"u{c:04X}" for c in chars})
    glyphs = {}
    for n in names:
        pen = TTGlyphPen(None)
        if n != "u0020":
            pen.moveTo((100, 0))
            pen.lineTo((100, 700))
            pen.lineTo((500 if weight < 600 else 560, 700))
            pen.lineTo((500 if weight < 600 else 560, 0))
            pen.closePath()
        glyphs[n] = pen.glyph()
    fb.setupGlyf(glyphs)
    fb.setupHorizontalMetrics({n: (600, 100) for n in names})
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    fb.setupNameTable({"familyName": family, "styleName": style})
    fb.setupOS2(usWeightClass=weight, sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    fb.setupPost()
    if variable:
        fb.setupFvar(axes=[("wght", 100, 400, 900, "Weight")], instances=[])
    buf = io.BytesIO()
    fb.save(buf)
    return buf.getvalue()


# family -> (category, subsets, popularity, {file name in the download list: (style, weight)}, chars)
FAMILIES = {
    "Test Sans TC": ("Sans Serif", ["menu", "chinese-traditional", "latin"], 5,
                     {"static/TestSansTC-Regular.ttf": ("Regular", 400), "static/TestSansTC-Bold.ttf": ("Bold", 700),
                      "TestSansTC-VariableFont_wght.ttf": ("Regular", 400)}, tuple(CJK)),
    "Test Grotesk": ("Sans Serif", ["menu", "latin", "latin-ext"], 2,
                     {"static/TestGrotesk_18pt-Bold.ttf": ("Bold", 700), "static/TestGrotesk_24pt-Bold.ttf": ("Bold", 700),
                      "static/TestGrotesk_18pt-Regular.ttf": ("Regular", 400),
                      "static/TestGrotesk_18pt-Italic.ttf": ("Italic", 400)}, tuple(LATIN)),
    "Test Script": ("Handwriting", ["menu", "latin"], 90,
                    {"TestScript-Regular.ttf": ("Regular", 400)}, tuple(c for c in LATIN if c != ord("@"))),
}


def _url(family: str, filename: str) -> str:
    return f"https://fonts.gstatic.com/s/{family.replace(' ', '').lower()}/v1/{filename.rsplit('/', 1)[-1]}"


class FakeGoogle:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.offline = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def metadata(self) -> dict:
        fams = []
        for fam, (cat, subsets, pop, files, _chars) in FAMILIES.items():
            weights = sorted({str(w) + ("i" if "Italic" in s else "") for s, w in files.values()})
            # Like the real feed, 'fonts' is sometimes a dict and sometimes its Python repr
            fonts = {w: {"thickness": None} for w in weights}
            fams.append({"family": fam, "displayName": None, "category": cat, "subsets": subsets,
                         "fonts": fonts if pop % 2 else repr(fonts).replace("None", "None"),
                         "axes": [{"tag": "wght", "min": 100.0, "max": 900.0, "defaultValue": 400.0}],
                         "designers": ["Test"], "popularity": pop, "size": 1_000_000, "isOpenSource": True})
        return {"axisRegistry": [], "familyMetadataList": fams, "promotedScript": None}

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        url = request.url
        if url.host == "fonts.google.com" and url.path == "/metadata/fonts":
            return httpx.Response(200, text=json.dumps(self.metadata()))
        if url.host == "fonts.google.com" and url.path == "/download/list":
            fam = url.params.get("family")
            if fam not in FAMILIES:
                return httpx.Response(400, text="bad family")
            files = FAMILIES[fam][3]
            man = {"files": [{"filename": "OFL.txt", "contents": "SIL Open Font License"}],
                   "fileRefs": [{"filename": fn, "url": _url(fam, fn)} for fn in files]}
            return httpx.Response(200, text=")]}'\n" + json.dumps({"zipName": f"{fam}.zip", "manifest": man}))
        if url.host == "fonts.gstatic.com":
            for fam, (_c, _s, _p, files, chars) in FAMILIES.items():
                for fn, (style, weight) in files.items():
                    if _url(fam, fn) == str(url):
                        return httpx.Response(200, content=build_font(fam, style, weight, chars,
                                                                      variable="VariableFont" in fn))
        return httpx.Response(404, text="not found")
