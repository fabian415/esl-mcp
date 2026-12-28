"""Fonts as the ESL server uses them.

The server (ESLLib ImageItem) reads `fontfamily` as a CSS list and picks a font per character:
  '"A", "B"'       -> Latin: A, CJK: B, other: Noto Sans TC
  '"A", "B", "C"'  -> Latin: A, CJK: B, other (Korean, Japanese kana, symbols): C
  anything else    -> Noto Sans TC for everything
fontweight 'bold' draws the regular face unchanged (Font.deriveFont(BOLD) on a regular font file).

Font files are downloaded from the ESL server (/esl/v1/fonts/file/{fid}) into the cache dir,
so measurements use the exact faces the server renders with.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass

from PIL import ImageFont

log = logging.getLogger("esl_mcp.fonts")

DEFAULT_FONT = "Noto Sans TC"
FONT_DOWNLOAD_TIMEOUT_SEC = 300


@dataclass(frozen=True)
class FontChoice:
    latin: str
    cjk: str
    other: str
    # False when the server would ignore the given list and use Noto Sans TC for everything
    as_written: bool = True

    def names(self) -> set[str]:
        return {self.latin, self.cjk, self.other}


def parse_font_family(css: str | None) -> FontChoice:
    if not css:
        return FontChoice(DEFAULT_FONT, DEFAULT_FONT, DEFAULT_FONT, as_written=css is None)
    # The server splits on ", " exactly (findAllOccurence(", ", ...)).
    parts = [p.replace('"', "").strip() for p in css.split(", ")]
    if len(parts) == 2:
        return FontChoice(parts[0], parts[1], DEFAULT_FONT)
    if len(parts) == 3:
        return FontChoice(parts[0], parts[1], parts[2])
    return FontChoice(DEFAULT_FONT, DEFAULT_FONT, DEFAULT_FONT, as_written=False)


def css_font_family(latin: str, cjk: str | None = None, other: str | None = None) -> str:
    """The value the template editor writes, e.g. '"Open Sans", "Noto Sans TC", "Noto Sans TC"'."""
    return ", ".join(f'"{n}"' for n in (latin, cjk or latin, other or cjk or latin))


# Character classes, as ImageItem.checkEachFont: 0 Latin, 1 CJK, 2/3 other
_CJK_RANGES = (
    (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0x3400, 0x4DBF), (0x20000, 0x2A6DF),
    (0x3000, 0x303F), (0xFF00, 0xFFEF), (0x2000, 0x206F),
)


def char_class(ch: str) -> int:
    cp = ord(ch)
    if cp < 0x80:
        return 0
    for lo, hi in _CJK_RANGES:
        if lo <= cp <= hi:
            return 1
    return 2


def font_for_char(choice: FontChoice, ch: str) -> str:
    c = char_class(ch)
    return choice.latin if c == 0 else choice.cjk if c == 1 else choice.other


class FontStore:
    """Resolves font names to local files (downloading from the server once) and Pillow fonts."""

    def __init__(self, client, cache_dir: str):
        self._client = client
        self._dir = os.path.join(cache_dir, "fonts") if cache_dir else ""
        self._paths: dict[str, str | None] = {}
        self._faces: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}
        self._cmaps: dict[str, set[int] | None] = {}
        self._lock = asyncio.Lock()

    async def known_names(self) -> list[str]:
        return [f.get("name") for f in await self._client.fonts() if f.get("name")]

    async def ensure(self, names: set[str]) -> dict[str, str | None]:
        """Download missing font files; returns name -> local path (None if unavailable)."""
        async with self._lock:
            fonts = {f.get("name"): f for f in await self._client.fonts()}
            for name in names:
                if name in self._paths:
                    continue
                meta = fonts.get(name)
                if not meta or not self._dir:
                    self._paths[name] = None
                    continue
                filename = re.sub(r"[^\w.\-]", "_", meta.get("filename") or f"font{meta.get('fid')}")
                path = os.path.join(self._dir, f"{meta.get('fid')}_{filename}")
                if not os.path.exists(path):
                    try:
                        log.info("downloading font %s (%s)", name, filename)
                        data = await self._client.font_file(meta["fid"], timeout=FONT_DOWNLOAD_TIMEOUT_SEC)
                        os.makedirs(self._dir, exist_ok=True)
                        tmp = path + ".part"
                        with open(tmp, "wb") as fh:
                            fh.write(data)
                        os.replace(tmp, path)
                    except Exception as ex:  # noqa: BLE001 - measurement degrades, it does not fail
                        log.warning("font %s unavailable: %s", name, ex)
                        self._paths[name] = None
                        continue
                self._paths[name] = path
            return {n: self._paths.get(n) for n in names}

    def adopt(self, name: str, meta: dict, data: bytes) -> None:
        """A font just installed on the server: keep its file under the name ensure() would use."""
        if not self._dir:
            self._paths.pop(name, None)
            return
        filename = re.sub(r"[^\w.\-]", "_", meta.get("filename") or f"font{meta.get('fid')}")
        path = os.path.join(self._dir, f"{meta.get('fid')}_{filename}")
        os.makedirs(self._dir, exist_ok=True)
        with open(path + ".part", "wb") as fh:
            fh.write(data)
        os.replace(path + ".part", path)
        self._paths[name] = path

    def forget(self, name: str) -> None:
        """A font deleted on the server: drop its cached file, so measuring falls back like the server."""
        path = self._paths.pop(name, None)
        self._cmaps.pop(path, None)
        for key in [k for k in self._faces if k[0] == path]:
            del self._faces[key]
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def cmap(self, name: str) -> set[int] | None:
        """Code points a font passed to ensure() has (None if its file is unavailable)."""
        path = self._paths.get(name)
        if not path:
            return None
        if path not in self._cmaps:
            try:
                from fontTools.ttLib import TTFont
                with TTFont(path, lazy=True) as f:   # closes the file: Windows locks open files
                    self._cmaps[path] = set(f.getBestCmap() or {})
            except Exception as ex:  # noqa: BLE001 - a check, not a failure
                log.warning("cannot read the character map of %s: %s", path, ex)
                self._cmaps[path] = None
        return self._cmaps[path]

    def face(self, name: str, size: int) -> ImageFont.FreeTypeFont | None:
        """Pillow font for a name already passed to ensure(); falls back to the default font."""
        path = self._paths.get(name) or self._paths.get(DEFAULT_FONT)
        if not path or size <= 0:
            return None
        key = (path, size)
        if key not in self._faces:
            self._faces[key] = ImageFont.truetype(path, size)
        return self._faces[key]
