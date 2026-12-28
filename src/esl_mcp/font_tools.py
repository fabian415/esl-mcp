"""Find fonts on Google Fonts and install them on the ESL server.

search_google_fonts / preview_google_fonts read Google Fonts only. request_install_google_font changes
nothing either: it downloads the font, checks it and returns a summary and a confirm_token; the font is
uploaded by confirm_action after the user agrees.

What the server does (ESL-Server WebApp/.../rest/esl/FontMgmt.addFont, ESLLib .../image/ImageFont):
- POST /esl/v1/fonts, multipart: 'file', 'name', 'description'. The name must be new (400 otherwise).
- The file is written to the server's font folder under its own file name, OVERWRITING a file of that
  name (another font's file), and is deleted again when Java's Font.createFont(TRUETYPE_FONT) cannot
  load it: a file name already used by another font is therefore refused here.
- Then the database row, then a copy to the FTP storage, from which the ESL workers on other machines
  load fonts by name. An FTP failure answers 503 (or result false) although the font is registered.
- One font name = one face: a template's fontfamily names fonts, and fontweight 'bold' does not
  embolden them. Real bold needs a Bold font file installed under its own name ("Noto Sans TC Bold").
- Drawing picks the font per character class (ASCII -> 1st name, CJK -> 2nd, other -> 3rd) with no
  fallback: a character the chosen font lacks comes out as an empty box.
- The template editor loads every installed font into the browser each time it opens.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
from typing import Annotated, Any

from fontTools.ttLib import TTFont, TTLibError
from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont
from pydantic import Field

from .client import EslError, item_data
from .deps import Deps
from .fonts import char_class
from .google_fonts import (CATEGORIES, CJK_SUBSETS, SCRIPTS, SPECIMEN_URL, WEIGHT_NAMES, FontFile, GoogleFonts,
                           GoogleFontsError, font_name, pick_static, scripts_of, weights_of)
from .save_tools import register_confirm
from .tools import ALWAYS_LOAD

audit = logging.getLogger("esl_mcp.audit")

ACTION = "install_font"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}$")
BIG_FONT_BYTES = 5 * 1024 * 1024
ASCII = set(range(0x20, 0x7F))
CJK_SAMPLE = "鮮乳坊 全脂鮮乳 特價 NT$ 89 0123456789"
LATIN_SAMPLE = "Fresh Milk 946ml SALE $3.49 0123456789"
INSTRUCTION = ("Nothing was installed. Show the user this summary and the sample, and ask. Call confirm_action "
               "with this confirm_token ONLY after the user explicitly agrees, in this conversation.")


def _web(title: str) -> ToolAnnotations:
    """Reads Google Fonts (the internet); changes nothing anywhere."""
    return ToolAnnotations(title=title, readOnlyHint=True, openWorldHint=True)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---- font files ----------------------------------------------------------------------------------

def inspect_font(data: bytes) -> dict:
    """Facts the server cares about; ValueError for files it cannot use as one face."""
    magic = data[:4]
    if magic == b"ttcf":
        raise ValueError("a font collection (.ttc): the server would load only its first face")
    if magic in (b"wOFF", b"wOF2"):
        raise ValueError("a WOFF web font: the server loads only TrueType / OpenType (.ttf / .otf)")
    try:
        f = TTFont(io.BytesIO(data), lazy=True)
        if "fvar" in f:
            raise ValueError("a variable font: the server would draw only its default instance; use a static file")
        if "cmap" not in f or not any(t in f for t in ("glyf", "CFF ", "CFF2")):
            raise ValueError("not a usable TrueType / OpenType font (no character map or outlines)")
        cmap = set(f.getBestCmap() or {})
        names = f["name"]
        return {"cmap": cmap, "family": names.getBestFamilyName(), "style": names.getBestSubFamilyName(),
                "weight_class": f["OS/2"].usWeightClass if "OS/2" in f else None}
    except (TTLibError, KeyError, AssertionError, OSError) as ex:
        raise ValueError(f"not a readable font file ({ex})") from ex


def coverage(cmap: set[int], chars: set[str]) -> dict:
    """Which of the characters a font lacks, by the slot of fontfamily that would draw them."""
    missing: dict[str, list[str]] = {"latin": [], "cjk": [], "other": []}
    for ch in sorted(chars):
        if ch.isspace() or ord(ch) < 0x20 or ord(ch) in cmap:
            continue
        missing[("latin", "cjk", "other")[min(char_class(ch), 2)]].append(ch)
    return {
        "covers_ascii": not (ASCII - cmap),
        "cjk_characters": sum(1 for c in cmap if 0x4E00 <= c <= 0x9FFF),
        "missing": {k: "".join(v[:60]) + ("…" if len(v) > 60 else "") for k, v in missing.items() if v},
    }


async def text_chars(client, item_group: str | None, text: str | None) -> tuple[set[str], str]:
    """Characters of an item group's values (and extra text): what the font must draw."""
    chars: set[str] = set(text or "")
    source = []
    if text:
        source.append("the given text")
    if item_group:
        try:
            items = await client.items(group=item_group, limit=5000)
        except EslError as ex:
            raise ToolError(f"cannot read item group {item_group!r}: {ex}") from ex
        items = [i for i in items if i.get("name") == item_group] or items
        if not items:
            raise ToolError(f"item group {item_group!r} has no items")
        for it in items:
            for v in item_data(it).values():
                if isinstance(v, (str, int, float)) and not isinstance(v, bool):
                    chars.update(str(v))
        source.append(f"{len(items)} item(s) of {item_group!r}")
    return chars, " and ".join(source)


def _label_font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def sample_image(rows: list[dict], width: int = 960) -> bytes:
    """One band per font: its name, then the sample text large and at label size. Drawn without
    anti-aliasing, as the server draws text on e-paper."""
    label = _label_font(15)
    bands = []
    for r in rows:
        big, small = ImageFont.truetype(r["path"], 40), ImageFont.truetype(r["path"], 18)
        h = 22 + 56 + 28 + 10
        img = PILImage.new("RGB", (width, h), "white")
        d = ImageDraw.Draw(img)
        d.fontmode = "1"
        d.text((12, 4), r["label"], fill="#666666", font=label)
        d.text((12, 26), r["text"], fill="black", font=big)
        d.text((12, 26 + 56), r["text"], fill="black", font=small)
        d.line([(0, h - 1), (width, h - 1)], fill="#cccccc")
        bands.append(img)
    out = PILImage.new("RGB", (width, sum(b.height for b in bands) or 1), "white")
    y = 0
    for b in bands:
        out.paste(b, (0, y))
        y += b.height
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


def _installed(fonts: list[dict], family: str) -> list[str]:
    fam = family.lower()
    return sorted(f["name"] for f in fonts if f.get("name") and
                  (f["name"].lower() == fam or f["name"].lower().startswith(fam + " ")))


def _sample_text(meta: dict, text: str | None) -> str:
    if text:
        return text.replace("\n", " ")[:60]
    return CJK_SAMPLE if CJK_SUBSETS & set(scripts_of(meta)) else LATIN_SAMPLE


async def _static_file(gf: GoogleFonts, meta: dict, weight: int, italic: bool, nearest: bool) -> tuple[FontFile, str, str]:
    """(file, license, note) for a family's weight; nearest=True picks the closest weight it has."""
    family = meta["family"]
    files, lic = await gf.files(family)
    f = pick_static(files, weight, italic)
    note = ""
    if f is None and nearest:
        same = [x for x in files if x.italic == italic] or files
        if same:
            w = min({x.weight for x in same}, key=lambda x: (abs(x - weight), x))
            f = pick_static(same, w, italic if any(x.italic == italic for x in same) else not italic)
            note = f"no {WEIGHT_NAMES.get(weight, weight)} weight; showing {WEIGHT_NAMES.get(w, w)}"
    if f is None:
        have = sorted({(x.weight, x.italic) for x in files})
        raise ToolError(f"{family} has no static {WEIGHT_NAMES.get(weight, weight)}{' Italic' if italic else ''} "
                        f"file; it has: {[WEIGHT_NAMES.get(w, w) + (' Italic' if i else '') for w, i in have] or 'none'}")
    return f, lic, note


# ---- tools ---------------------------------------------------------------------------------------

def gfonts(deps: Deps) -> GoogleFonts:
    if deps.gfonts is None:
        deps.gfonts = GoogleFonts(deps.settings.cache_dir)
    return deps.gfonts


def register_fonts(mcp: FastMCP, deps: Deps) -> None:
    client = deps.client

    @mcp.tool(annotations=_web("Search Google Fonts"), meta=ALWAYS_LOAD)
    async def search_google_fonts(
        query: Annotated[str | None, Field(description="Part of a family name, e.g. 'Noto Sans', 'WenKai', 'Oswald'. Omit to list the most popular.")] = None,
        script: Annotated[str | None, Field(description="Script the font must cover: zh-Hant (Traditional Chinese), zh-Hans, ja, ko, latin, vi, thai, ...")] = None,
        category: Annotated[str | None, Field(description="sans, serif, display, handwriting or monospace")] = None,
        limit: Annotated[int, Field(description="Results, most popular first (1-40)")] = 12,
    ) -> dict:
        """Search the Google Fonts catalogue (about 1,900 open-source families) for fonts to install on the
        ESL server: family, category, scripts covered, weights available, popularity, and whether it is
        already installed. Look at the shortlist with preview_google_fonts, then install with
        request_install_google_font."""
        sub = None
        if script:
            sub = SCRIPTS.get(script.strip().lower(), script.strip().lower())
        cat = None
        if category:
            cat = CATEGORIES.get(category.strip().lower())
            if cat is None:
                raise ToolError("category must be sans, serif, display, handwriting or monospace")
        try:
            fams = await gfonts(deps).families()
        except GoogleFontsError as ex:
            raise ToolError(str(ex)) from ex
        words = (query or "").lower().split()
        hits = []
        for f in fams:
            name = str(f.get("family", ""))
            hay = f"{name} {f.get('displayName') or ''}".lower()
            if words and not all(w in hay for w in words):
                continue
            if sub and sub not in (f.get("subsets") or []):
                continue
            if cat and f.get("category") != cat:
                continue
            hits.append(f)
        q = (query or "").strip().lower()
        hits.sort(key=lambda f: (str(f.get("family", "")).lower() != q, f.get("popularity") or 99999))
        try:
            installed = await client.fonts(refresh=True)
        except EslError:
            installed = []
        out = []
        for f in hits[: max(1, min(int(limit), 40))]:
            ws = weights_of(f)
            out.append({
                "family": f.get("family"), "category": f.get("category"),
                "scripts": scripts_of(f)[:10],
                "weights": sorted({int(w.rstrip("i")) for w in ws if w.rstrip("i").isdigit()}),
                "italic": any(w.endswith("i") for w in ws),
                "popularity_rank": f.get("popularity"),
                "approx_file_mb": round((f.get("size") or 0) / 2**20, 1),
                "installed_as": _installed(installed, str(f.get("family"))),
            })
        notes = ["Shortlist 2-4 and look at them with preview_google_fonts (with the real text) before choosing.",
                 "fontfamily is '\"Latin font\", \"CJK font\", \"other\"': a Latin-only font can be the first name "
                 "with a Chinese font second. Chinese text needs a font whose scripts include chinese-traditional.",
                 "Chinese fonts are 5-25 MB; every template editor session downloads every installed font."]
        if not out:
            notes.insert(0, "No match: try fewer words, another script or no category.")
        return {"found": len(hits), "fonts": out, "notes": notes}

    @mcp.tool(annotations=_web("Preview Google Fonts"), meta=ALWAYS_LOAD)
    async def preview_google_fonts(
        families: Annotated[list[str], Field(description="1-6 Google Fonts family names, exactly as search_google_fonts gives them")],
        text: Annotated[str | None, Field(description="Sample text, e.g. a real product name and price. Default: a short Chinese or English price-label text.")] = None,
        weight: Annotated[int, Field(description="100-900; 400 regular, 700 bold. The nearest weight a family has is used.")] = 400,
    ) -> list:
        """Draw sample text in Google Fonts families side by side (large, and at label size, without
        anti-aliasing as on e-paper), and report characters of the text each font lacks (drawn as boxes on
        the label). Downloads the font files (Chinese fonts take a while); installs nothing."""
        if not families or len(families) > 6:
            raise ToolError("give 1 to 6 families")
        gf = gfonts(deps)
        rows, report = [], []
        for fam in families:
            try:
                meta = await gf.family(fam)
                if meta is None:
                    report.append({"family": fam, "error": "not on Google Fonts (check the exact name with search_google_fonts)"})
                    continue
                f, lic, note = await _static_file(gf, meta, int(weight), False, nearest=True)
                data, path = await gf.download(f)
                facts = inspect_font(data)
            except (GoogleFontsError, ValueError, ToolError) as ex:
                report.append({"family": fam, "error": str(ex)})
                continue
            sample = _sample_text(meta, text)
            cov = coverage(facts["cmap"], set(sample))
            label = f"{meta['family']} {WEIGHT_NAMES.get(f.weight, f.weight)}  ({f.basename}, {len(data) / 2**20:.1f} MB)"
            if cov["missing"]:   # the label font cannot draw them either: count them
                n = sum(len(v.rstrip("…")) for v in cov["missing"].values())
                label += f"  lacks {n} character(s) of the text (drawn as boxes)"
            rows.append({"label": label, "path": path, "text": sample})
            entry = {"family": meta["family"], "weight": f.weight, "file": f.basename,
                     "file_mb": round(len(data) / 2**20, 1), "license": lic,
                     "missing_in_text": cov["missing"] or None, "specimen": SPECIMEN_URL + meta["family"].replace(" ", "+")}
            if note:
                entry["note"] = note
            report.append(entry)
        out: list[Any] = [{"fonts": report,
                           "next": "Install the chosen one with request_install_google_font(family, weight)."}]
        if rows:
            out.append(Image(data=sample_image(rows), format="png"))
        return out

    if deps.settings.write_mode == "off":
        return

    @mcp.tool(annotations=_web("Prepare installing a Google Font on the ESL server"), meta=ALWAYS_LOAD)
    async def request_install_google_font(
        family: Annotated[str, Field(description="Google Fonts family, exactly as search_google_fonts gives it, e.g. 'Noto Sans TC'")],
        weight: Annotated[int, Field(description="100-900: 400 regular, 700 bold. Each weight is a separate font on the server.")] = 400,
        italic: bool = False,
        name: Annotated[str | None, Field(description="Font name on the ESL server (letters, digits, space . _ -). Default: the family for Regular, 'Family Bold' etc. for other weights; keep the default so compose_template finds Bold fonts.")] = None,
        item_group: Annotated[str | None, Field(description="Check the font has every character used in this item group's data")] = None,
        text: Annotated[str | None, Field(description="Extra text to check, e.g. the template's fixed labels")] = None,
    ) -> list:
        """Prepare installing one Google Fonts face (one weight) on the ESL server, so templates can use it
        in fontfamily. Changes nothing: downloads the static font file, checks the server can load it and
        that it has every character of the item data / text, and returns a summary, a sample image and a
        confirm_token. Install with confirm_action(token) only after the user agrees.

        Bold text: the server does not embolden fonts; install the Bold weight (weight=700) as its own font,
        e.g. 'Noto Sans TC Bold', and compose_template's weight: "bold" uses it."""
        if weight not in WEIGHT_NAMES:
            raise ToolError("weight must be 100, 200, ... 900")
        gf = gfonts(deps)
        try:
            meta = await gf.family(family)
        except GoogleFontsError as ex:
            raise ToolError(str(ex)) from ex
        if meta is None:
            raise ToolError(f"{family!r} is not on Google Fonts; check the exact name with search_google_fonts")
        fam = meta["family"]
        font_label = (name or font_name(fam, weight, italic)).strip()
        if not NAME_RE.match(font_label):
            raise ToolError(f"font name {font_label!r}: use 1-80 letters, digits, spaces, '.', '_' or '-' "
                            "(fontfamily is a quoted, comma-separated list)")
        try:
            installed = await client.fonts(refresh=True)
        except EslError as ex:
            raise ToolError(str(ex)) from ex
        same = next((f for f in installed if str(f.get("name", "")).lower() == font_label.lower()), None)
        if same:
            return [{"already_installed": True, "name": same["name"], "file": same.get("filename"),
                     "note": "Nothing to do: use this name in fontfamily."}]
        try:
            f, lic, _ = await _static_file(gf, meta, weight, italic, nearest=False)
            data, _path = await gf.download(f)
        except GoogleFontsError as ex:
            raise ToolError(str(ex)) from ex
        try:
            facts = inspect_font(data)
        except ValueError as ex:
            raise ToolError(f"{f.basename}: {ex}") from ex
        filename = re.sub(r"[^A-Za-z0-9._-]", "_", f.basename)
        clash = next((x for x in installed if str(x.get("filename", "")).lower() == filename.lower()), None)
        if clash:
            raise ToolError(f"the server already has a font file named {filename} (font {clash.get('name')!r}); "
                            f"it is most likely this same font: use {clash.get('name')!r} in fontfamily. Installing "
                            "it again would overwrite that file.")
        chars, source = await text_chars(client, item_group, text)
        cov = coverage(facts["cmap"], chars)
        cjk = cov["cjk_characters"] > 1000
        warnings: list[str] = []
        if not cov["covers_ascii"]:
            warnings.append("the font lacks some ASCII letters, digits or punctuation: do not use it as the first "
                            "(Latin) name of fontfamily")
        for slot, miss in cov["missing"].items():
            if slot == "cjk" and not cjk:
                continue  # a Latin font is not meant for the CJK slot
            warnings.append(f"{source} use {len(miss.rstrip('…'))} character(s) the font lacks ({miss}); used as the "
                            f"{slot} font they would be drawn as empty boxes")
        if len(data) > BIG_FONT_BYTES:
            warnings.append(f"{len(data) / 2**20:.1f} MB: the template editor downloads every installed font each time "
                            "it opens; install only the faces templates use")
        style = WEIGHT_NAMES[weight] + (" Italic" if italic else "")
        description = f"Google Fonts: {fam} {style} ({lic}), added by esl-mcp"
        use = (f'"{font_label}", "{font_label}", "{font_label}"' if cjk
               else f'"{font_label}", "Noto Sans TC", "Noto Sans TC"')
        summary = {
            "action": "Install a font on the ESL server", "name": font_label,
            "google_family": fam, "style": style, "file": filename, "file_mb": round(len(data) / 2**20, 2),
            "license": lic, "source": SPECIMEN_URL + fam.replace(" ", "+"), "description": description,
            "covers": "Latin and Chinese" if cjk and cov["covers_ascii"] else ("Chinese" if cjk else "Latin"),
            "checked_against": source or None,
            "fontfamily_example": use,
        }
        if weight >= 600:
            summary["bold"] = ("compose_template uses this font for text nodes with weight: \"bold\" when its name is "
                               "'<theme font> Bold' (or set theme.bold_font / bold_cjk_font)")
        token = deps.confirm.issue(ACTION, {"name": font_label, "filename": filename, "path": _path,
                                            "sha256": _sha(data), "description": description}, summary)
        audit.info("font install requested name=%r file=%s", font_label, filename)
        sample = _sample_text(meta, text)
        img = sample_image([{"label": f"{font_label}  ({filename})", "path": _path, "text": sample}])
        return [{"confirm_token": token, "expires_in_sec": deps.confirm.ttl_sec, "summary": summary,
                 "warnings": warnings, "instruction": INSTRUCTION}, Image(data=img, format="png")]

    deps.actions[ACTION] = execute_install_font
    register_confirm(mcp, deps)


async def execute_install_font(deps: Deps, pending) -> list:
    client, p = deps.client, pending.params
    name, filename = p["name"], p["filename"]
    try:
        with open(p["path"], "rb") as fh:
            data = fh.read()
    except OSError:
        data = b""
    if _sha(data) != p["sha256"]:
        raise ToolError("the downloaded font file changed or disappeared; nothing was installed. "
                        "Call request_install_google_font again.")
    fonts = await client.fonts(refresh=True)
    if any(str(f.get("name", "")).lower() == name.lower() for f in fonts):
        raise ToolError(f"a font named {name!r} was added in the meantime; nothing was installed")
    if any(str(f.get("filename", "")).lower() == filename.lower() for f in fonts):
        raise ToolError(f"a font file named {filename} was added in the meantime; nothing was installed")
    error: str | None = None
    res: Any = None
    try:
        res = await client.upload_font(name, p["description"], filename, data)
    except EslError as ex:
        error = str(ex)
    fonts = await client.fonts(refresh=True)
    meta = next((f for f in fonts if f.get("name") == name), None)
    if meta is None:
        raise ToolError(f"the server did not install the font: {error or res}")
    try:
        back = await client.font_file(meta["fid"], timeout=300)
        same = _sha(back) == p["sha256"]
    except EslError:
        same = None
    deps.fonts.adopt(name, meta, data)
    audit.info("font installed name=%r fid=%s verified=%s error=%s", name, meta.get("fid"), same, bool(error))
    result: dict[str, Any] = {"action": pending.summary.get("action"), "name": name, "fid": meta.get("fid"),
                              "file": meta.get("filename"), "file_read_back_identical": same,
                              "fontfamily_example": pending.summary.get("fontfamily_example")}
    reported_false = isinstance(res, dict) and res.get("result") is False
    if error or reported_false:
        result["warning"] = ("The font is registered and the server's preview can use it, but the server reported "
                             f"an error ({error or 'result false'}), most likely copying it to its FTP storage. ESL "
                             "workers on other machines load fonts from there and would draw Noto Sans TC instead: "
                             "check the font on the template editor's Font page.")
    result["next"] = ("Use the name in fontfamily (compose_template theme font / cjk_font / bold_font), then check the "
                      "server's preview after saving.")
    return [result]
