"""Google Fonts catalogue and font files, without an API key.

- https://fonts.google.com/metadata/fonts: every family (category, subsets = scripts, weights,
  popularity). About 2.7 MB; cached on disk for a day.
- https://fonts.google.com/download/list?family=X: what the site's "Download family" button
  fetches: license text and the font files, including static instances of variable families
  (static/NotoSansTC-Bold.ttf). The ESL server loads one face per font name with Java's
  Font.createFont, so only static files are used: a variable file would be drawn at its default
  instance whatever weight was meant.

Both answer JSON behind an anti-XSSI prefix ")]}'". All Google Fonts families are open source
(SIL Open Font License, Apache 2.0 or Ubuntu Font Licence): installing them on a server is allowed.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

META_URL = "https://fonts.google.com/metadata/fonts"
LIST_URL = "https://fonts.google.com/download/list"
SPECIMEN_URL = "https://fonts.google.com/specimen/"
META_TTL_SEC = 24 * 3600
MAX_FONT_BYTES = 40 * 1024 * 1024

WEIGHT_NAMES = {100: "Thin", 200: "ExtraLight", 300: "Light", 400: "Regular", 500: "Medium",
                600: "SemiBold", 700: "Bold", 800: "ExtraBold", 900: "Black"}
_STYLE_WEIGHT = {v: k for k, v in WEIGHT_NAMES.items()}

# User words -> Google subset names
SCRIPTS = {
    "zh-hant": "chinese-traditional", "zh-tw": "chinese-traditional", "traditional-chinese": "chinese-traditional",
    "chinese-traditional": "chinese-traditional", "tc": "chinese-traditional", "繁體": "chinese-traditional",
    "zh-hans": "chinese-simplified", "zh-cn": "chinese-simplified", "simplified-chinese": "chinese-simplified",
    "chinese-simplified": "chinese-simplified", "sc": "chinese-simplified", "简体": "chinese-simplified",
    "zh-hk": "chinese-hongkong", "chinese-hongkong": "chinese-hongkong",
    "ja": "japanese", "japanese": "japanese", "ko": "korean", "korean": "korean",
    "latin": "latin", "en": "latin", "latin-ext": "latin-ext", "vietnamese": "vietnamese", "vi": "vietnamese",
    "cyrillic": "cyrillic", "greek": "greek", "thai": "thai", "th": "thai", "arabic": "arabic",
    "hebrew": "hebrew", "devanagari": "devanagari",
}
CJK_SUBSETS = {"chinese-traditional", "chinese-simplified", "chinese-hongkong", "japanese", "korean"}
CATEGORIES = {"sans serif": "Sans Serif", "sans": "Sans Serif", "sans-serif": "Sans Serif", "serif": "Serif",
              "display": "Display", "handwriting": "Handwriting", "monospace": "Monospace", "mono": "Monospace"}
LICENSES = {"OFL.txt": "SIL Open Font License 1.1", "LICENSE.txt": "Apache License 2.0",
            "UFL.txt": "Ubuntu Font Licence 1.0"}


class GoogleFontsError(Exception):
    pass


def _strip_xssi(text: str) -> Any:
    i = text.find("{")
    if i < 0:
        raise GoogleFontsError("unexpected answer from Google Fonts (no JSON)")
    return json.loads(text[i:])


def weights_of(meta: dict) -> list[str]:
    """'fonts' is a dict, or (for some families) its Python repr as a string: keys like '400', '700i'."""
    fonts = meta.get("fonts")
    if isinstance(fonts, str):
        try:
            fonts = ast.literal_eval(fonts)
        except (ValueError, SyntaxError):
            return sorted(set(re.findall(r"'(\d{3}i?)'", fonts)), key=lambda k: (k.endswith("i"), k))
    if not isinstance(fonts, dict):
        return []
    return sorted(fonts, key=lambda k: (k.endswith("i"), k))


def scripts_of(meta: dict) -> list[str]:
    return [s for s in meta.get("subsets") or [] if s != "menu"]


def font_name(family: str, weight: int, italic: bool) -> str:
    """Default ESL font name: the family for Regular, else 'Family Bold', 'Family Light Italic'."""
    if weight == 400:
        return f"{family} Italic" if italic else family
    return f"{family} {WEIGHT_NAMES.get(weight, str(weight))}" + (" Italic" if italic else "")


@dataclass(frozen=True)
class FontFile:
    filename: str           # as in the download list, e.g. static/NotoSansTC-Bold.ttf
    url: str
    weight: int
    italic: bool
    opsz: int | None        # Inter_18pt-Bold.ttf -> 18

    @property
    def basename(self) -> str:
        return self.filename.rsplit("/", 1)[-1]


def parse_static(filename: str, url: str) -> FontFile | None:
    """static/Family-BoldItalic.ttf -> FontFile; None for variable fonts and non-font files."""
    base = filename.rsplit("/", 1)[-1]
    if not base.lower().endswith((".ttf", ".otf")) or "VariableFont" in base or "[" in base:
        return None
    stem = base.rsplit(".", 1)[0]
    if "-" not in stem:
        return None
    fam, style = stem.rsplit("-", 1)
    italic = style.endswith("Italic")
    style = style[: -len("Italic")] if italic else style
    weight = _STYLE_WEIGHT.get(style or "Regular")
    if weight is None:
        return None
    m = re.search(r"_(\d+)pt$", fam)
    return FontFile(filename, url, weight, italic, int(m.group(1)) if m else None)


def pick_static(files: list[FontFile], weight: int, italic: bool) -> FontFile | None:
    """The file for a weight; of optical-size variants (Inter_18pt / _24pt / _28pt) the smallest, which
    is drawn for text sizes and holds up best on small labels."""
    cands = [f for f in files if f.weight == weight and f.italic == italic]
    if not cands:
        return None
    return min(cands, key=lambda f: (f.opsz is not None, f.opsz or 0))


class GoogleFonts:
    def __init__(self, cache_dir: str, transport: httpx.AsyncBaseTransport | None = None,
                 timeout_sec: float = 60):
        self._dir = os.path.join(cache_dir, "google-fonts") if cache_dir else ""
        self._http = httpx.AsyncClient(timeout=timeout_sec, follow_redirects=True, transport=transport,
                                       headers={"User-Agent": "esl-mcp"})
        self._families: list[dict] | None = None
        self._lists: dict[str, dict] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(self, url: str, **kwargs: Any) -> httpx.Response:
        try:
            resp = await self._http.get(url, **kwargs)
        except httpx.HTTPError as ex:
            raise GoogleFontsError(f"cannot reach Google Fonts ({url}): {ex}") from ex
        if resp.status_code >= 400:
            raise GoogleFontsError(f"Google Fonts answered {resp.status_code} for {url}")
        return resp

    async def families(self) -> list[dict]:
        if self._families is not None:
            return self._families
        path = os.path.join(self._dir, "metadata.json") if self._dir else ""
        fresh = path and os.path.exists(path) and time.time() - os.path.getmtime(path) < META_TTL_SEC
        data = None
        if not fresh:
            try:
                data = _strip_xssi((await self._get(META_URL)).text)
                if path:
                    os.makedirs(self._dir, exist_ok=True)
                    with open(path + ".part", "w", encoding="utf-8") as fh:
                        json.dump(data, fh)
                    os.replace(path + ".part", path)
            except GoogleFontsError:
                if not (path and os.path.exists(path)):
                    raise
        if data is None:  # fresh cache, or offline with an old one
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        self._families = list(data.get("familyMetadataList") or [])
        return self._families

    async def family(self, name: str) -> dict | None:
        want = name.strip().lower()
        for f in await self.families():
            if str(f.get("family", "")).lower() == want:
                return f
        return None

    async def files(self, family: str) -> tuple[list[FontFile], str]:
        """(static font files, license name) of a family."""
        if family not in self._lists:
            resp = await self._get(LIST_URL, params={"family": family})
            self._lists[family] = _strip_xssi(resp.text).get("manifest") or {}
        man = self._lists[family]
        files = [f for r in man.get("fileRefs") or []
                 if (f := parse_static(str(r.get("filename", "")), str(r.get("url", ""))))]
        lic = next((LICENSES[f.get("filename")] for f in man.get("files") or [] if f.get("filename") in LICENSES),
                   "open source (see fonts.google.com)")
        return files, lic

    async def download(self, f: FontFile) -> tuple[bytes, str]:
        """(bytes, local path) of a font file; cached by URL (Google versions its URLs)."""
        key = hashlib.sha1(f.url.encode("utf-8")).hexdigest()[:16]
        path = os.path.join(self._dir, "files", f"{key}_{f.basename}") if self._dir else ""
        if path and os.path.exists(path):
            with open(path, "rb") as fh:
                return fh.read(), path
        resp = await self._get(f.url, timeout=300)
        data = resp.content
        if len(data) > MAX_FONT_BYTES:
            raise GoogleFontsError(f"{f.basename} is {len(data) / 2**20:.0f} MB, over {MAX_FONT_BYTES // 2**20} MB")
        if not path:
            raise GoogleFontsError("no cache folder (ESL_CACHE_DIR) to keep downloaded fonts in")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".part", "wb") as fh:
            fh.write(data)
        os.replace(path + ".part", path)
        return data, path
