"""compose_template: a layout description (rows, columns, roles) -> template JSON in pixels.

The model describes structure and intent; this module decides coordinates and font sizes, measuring
the real item data with the server's fonts, so text fits and edges line up.

Spec:
  {"panel_type": "EPD-232", "direction": "landscape", "item_group": "Retail", "name": "...",
   "background": "background", "theme": {"font": "sans", "scale": 1.0, "accent": "red", ...},
   "layout": <node>}

Nodes (exactly one kind key each):
  {"column": [nodes]} / {"row": [nodes]}   children stacked top->bottom / left->right
      gap, padding, fill (background color), border (outline color), border_width, show
  {"text": "{{Field}}" | "fixed" | "NT$ {{Price}}"}  role, align, color, max_lines, size, fit, sample
  {"barcode": "{{Field}}"}  type (code128 default), align, caption (show the value under the bars)
  {"qr": "{{Field}}"}       align, valign
  {"image": "{{Field}}" | "blob:..." | "data:..."}  aspect (width/height), align, valign
  {"line": true | {"color": ..., "width": n}}  a divider across the parent
  {"spacer": true}
Size of a child along its parent's direction: "height" in a column, "width" in a row:
  number (px) | "30%" | "auto" (fit content) | "fill" | "2fr".
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from PIL import Image as PILImage

from .codes import BARCODE_TYPES, barcode_width, qr_modules
from .context import Context, sample_values
from .fonts import FontChoice, parse_font_family
from .schema import USER_DEFINED
from .textlayout import Measurer, layout
from .theme import GROW_ROLES, ROLE_DEFAULT_COLOR, ROLE_SCALE, Theme

KINDS = ("column", "row", "text", "barcode", "qr", "image", "line", "spacer")
FIELD = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(px|%|fr)?\s*$")
RIGHT_PAD = 7  # the server draws right-aligned text at left + width - textWidth - 7


class SpecError(ValueError):
    pass


@dataclass
class Rect:
    x: int
    y: int
    w: int
    h: int

    def s(self) -> str:
        return f"{self.x},{self.y} {self.w}x{self.h}"


@dataclass
class Scope:
    path: str
    fill: str | None  # nearest background color behind this node
    show: str | None


@dataclass
class Result:
    items: list[dict] = field(default_factory=list)
    report: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def kind_of(node: Any, path: str) -> str:
    if not isinstance(node, dict):
        raise SpecError(f"{path}: a node must be an object like {{\"text\": \"{{{{Name}}}}\"}}")
    kinds = [k for k in KINDS if k in node]
    if len(kinds) != 1:
        raise SpecError(f"{path}: a node needs exactly one of {', '.join(KINDS)} (got {sorted(node)})")
    return kinds[0]


def parse_size(v: Any, path: str) -> tuple[str, float]:
    """-> ('px'|'pct'|'auto'|'fr', number)"""
    if v is None:
        return ("default", 0)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return ("px", float(v))
    if isinstance(v, str):
        s = v.strip().lower()
        if s == "auto":
            return ("auto", 0)
        if s == "fill":
            return ("fr", 1)
        m = SIZE.match(s)
        if m:
            n, unit = float(m.group(1)), m.group(2) or "px"
            return {"px": ("px", n), "%": ("pct", n), "fr": ("fr", n)}[unit]
    raise SpecError(f"{path}: size {v!r} must be a number (px), '30%', 'auto', 'fill' or '2fr'")


def split_text(value: str) -> list[tuple[str, str]]:
    """'NT$ {{Price}}' -> [('lit', 'NT$ '), ('field', 'Price')]"""
    parts: list[tuple[str, str]] = []
    pos = 0
    for m in FIELD.finditer(value):
        if m.start() > pos:
            parts.append(("lit", value[pos:m.start()]))
        parts.append(("field", m.group(1)))
        pos = m.end()
    if pos < len(value):
        parts.append(("lit", value[pos:]))
    return parts


def field_ref(value: Any, path: str) -> tuple[str | None, str | None]:
    """'{{Field}}' -> (field, None); 'blob:..'/'data:..' -> (None, sample)."""
    if not isinstance(value, str):
        raise SpecError(f"{path}: value must be a string like '{{{{Field}}}}'")
    v = value.strip()
    m = FIELD.fullmatch(v)
    if m:
        return m.group(1), None
    if v.startswith(("blob:", "data:")):
        return None, v
    return None, v  # a fixed value (user-defined barcode / QR)


class Composer:
    def __init__(self, ctx: Context, theme: Theme, blobs=None):
        self.ctx, self.t, self.blobs = ctx, theme, blobs
        self.choice: FontChoice = parse_font_family(theme.family)
        self.family = theme.family
        self._bold_warned = False
        self.out = Result()
        self.margin = 0
        self.root_is_row = False
        self.texts: list[dict] = []
        self._ratio_cache: dict[tuple, tuple[float, float]] = {}

    # ---- measuring ---------------------------------------------------------
    @contextmanager
    def weight(self, node: dict, path: str):
        """Measure and write a text node with the theme's Bold fonts when it asks for weight: bold."""
        w = node.get("weight", "normal")
        if w not in ("normal", "bold"):
            raise SpecError(f"{path}: weight must be normal or bold")
        if w == "normal" or not self.t.bold_family:
            if w == "bold" and not self._bold_warned:
                self._bold_warned = True
                self.out.warnings.append(
                    f"{path}: weight: bold needs a Bold font on the server (e.g. '{self.t.cjk} Bold'); none is "
                    f"installed, so it is drawn regular. Install one with request_install_google_font(family="
                    f"'{self.t.cjk}', weight=700), or set theme.bold_font / bold_cjk_font.")
            yield
            return
        saved = self.choice, self.family
        self.family = self.t.bold_family
        self.choice = parse_font_family(self.family)
        try:
            yield
        finally:
            self.choice, self.family = saved

    def m(self, size: int) -> Measurer:
        return Measurer(self.ctx.store, self.choice, size, False)

    def metrics(self, size: int, texts: list[str] | None = None) -> tuple[float, float]:
        """Ascent / descent of the fonts the texts use (Latin-only text is shorter than CJK)."""
        key = (size, "".join(sorted({self._script(t) for t in texts})) if texts else "*")
        if key not in self._ratio_cache:
            if texts:
                ms = [self.m(size).metrics(t) for t in texts if t]
                self._ratio_cache[key] = (max(a for a, _ in ms), max(d for _, d in ms)) if ms else \
                    self.m(size).metrics("Ag國")
            else:
                self._ratio_cache[key] = self.m(size).metrics("Ag國")
        return self._ratio_cache[key]

    def _script(self, text: str) -> str:
        return "".join(sorted({self.choice.latin if ord(c) < 0x2E80 else self.choice.cjk for c in text}))

    def line_h(self, size: int, texts: list[str] | None = None) -> int:
        a, d = self.metrics(size, texts)
        return int(a + d) + 1

    def block_h(self, size: int, lines: int, texts: list[str] | None = None) -> int:
        a, d = self.metrics(size, texts)
        return int(round(lines * (a + d) + (lines - 1) * 0.2 * size)) + 1

    def samples(self, fld: str, node: dict) -> list[str]:
        vals = [v for _, v in sample_values(self.ctx, fld)]
        if node.get("sample") is not None:
            vals.append(str(node["sample"]))
        if not vals:
            vals = ["8" * int(node.get("max_chars", 8))]
        return vals

    def text_values(self, node: dict, path: str) -> tuple[list[tuple[str, str]], list[str]]:
        """(parts, full strings to fit: prefix + each sample value + suffix)."""
        value = node.get("text")
        if not isinstance(value, str) or value == "":
            raise SpecError(f"{path}: text must be a non-empty string")
        parts = split_text(value)
        fields = [p for k, p in parts if k == "field"]
        if len(fields) > 1:
            raise SpecError(f"{path}: one text node can show one field; use a row with a text node per field")
        if not fields:
            return parts, [value]
        fld = fields[0]
        self.check_field(fld, path)
        pre = "".join(p for k, p in parts[: [k for k, _ in parts].index("field")] if k == "lit")
        post = "".join(p for k, p in parts[[k for k, _ in parts].index("field") + 1:] if k == "lit")
        return parts, [pre + v + post for v in self.samples(fld, node)]

    def check_field(self, fld: str, path: str) -> None:
        if self.ctx.group_found and fld not in self.ctx.fields:
            raise SpecError(f"{path}: field '{fld}' does not exist in item group '{self.ctx.group}'; "
                            f"fields: {sorted(self.ctx.fields)}")

    def role(self, node: dict, path: str) -> str:
        r = node.get("role", "body")
        if r not in ROLE_SCALE:
            raise SpecError(f"{path}: role must be one of {', '.join(ROLE_SCALE)}")
        return r

    def start_size(self, node: dict, path: str) -> int:
        if node.get("size") is not None:
            k, n = parse_size(node["size"], path + ".size")
            if k != "px":
                raise SpecError(f"{path}: size is the font size in px")
            return int(n)
        return self.t.role_size(self.role(node, path))

    def max_lines(self, node: dict) -> int:
        return max(1, int(node.get("max_lines", 1)))

    # ---- intrinsic sizes (for 'auto') ---------------------------------------
    def intrinsic(self, node: dict, kind: str, horizontal: bool, cross: int | None, path: str,
                  minimum: bool = False) -> int:
        """Preferred length along one axis; minimum=True: the least it can live with (text at the
        smallest readable size, a QR at 2px per module, images shrink freely)."""
        t = self.t
        if kind == "text":
            with self.weight(node, path):
                return self._intrinsic_text(node, horizontal, path, minimum)
        return self._intrinsic_other(node, kind, horizontal, cross, path, minimum)

    def _intrinsic_text(self, node: dict, horizontal: bool, path: str, minimum: bool) -> int:
        t = self.t
        size = self.start_size(node, path)
        if minimum and node.get("fit", "shrink") != "none":
            size = max(t.min_font, int(node.get("min_size", t.min_font)))
        elif self.role(node, path) in GROW_ROLES and node.get("size") is None:
            size = t.role_size("title")  # a hero grows into whatever space it gets
        _, texts = self.text_values(node, path)
        if horizontal:
            m, lines = self.m(size), self.max_lines(node)
            w = max(m.width(s) for s in texts)
            if lines > 1:  # it may wrap: about 1/lines of its length, but never less than its longest word
                words = [wd for s in texts for wd in s.split()] or [""]
                w = max(w / lines * 1.15, max(m.width(wd) for wd in words))
            return int(w) + 2 + (RIGHT_PAD if node.get("align") == "right" else 0)
        return self.block_h(size, self.max_lines(node), texts)

    def _intrinsic_other(self, node: dict, kind: str, horizontal: bool, cross: int | None, path: str,
                         minimum: bool) -> int:
        t = self.t
        if kind == "barcode":
            if horizontal:
                w = self.barcode_need(node, path)[0]
                fld, _ = field_ref(node.get("barcode"), path)
                if node.get("caption") and fld:
                    size = t.min_font if minimum else t.role_size("caption")
                    w = max(w, 5 + int(max(self.m(size).width(v) for v in self.samples(fld, node))) + 2)
                return w
            cap = self.line_h(t.min_font if minimum else t.role_size("caption")) if node.get("caption") else 0
            return (30 if minimum else t.barcode_h) + cap
        if kind == "qr":
            if minimum:
                fld, sample = field_ref(node.get("qr"), path)
                vals = self.samples(fld, node) if fld else [sample or ""]
                return 2 * max([qr_modules(v) or 21 for v in vals] or [21])
            return cross if cross else round(min(t.canvas) * 0.4)
        if kind == "image":
            if minimum:
                return 0
            aspect = self.image_aspect(node, path)
            if aspect and cross:
                return round(cross * aspect) if horizontal else round(cross / aspect)
            return cross or 0
        if kind == "line":
            return self.line_width(node)
        if kind == "spacer":
            return 0
        children = node[kind]
        pad = 2 * self.padding(node)
        along = (kind == "row") == horizontal
        sub = [self.intrinsic(c, kind_of(c, f"{path}.{kind}[{i}]"), horizontal, None, f"{path}.{kind}[{i}]", minimum)
               for i, c in enumerate(children)]
        if along:
            return pad + self.gap(node) * max(0, len(children) - 1) + sum(sub)
        return pad + max(sub or [0])

    def padding(self, node: dict) -> int:
        if "padding" in node:
            return int(node["padding"])
        return self.t.pad if (node.get("fill") or node.get("border")) else 0

    def gap(self, node: dict) -> int:
        return int(node.get("gap", self.t.gap))

    def line_width(self, node: dict) -> int:
        spec = node.get("line")
        if isinstance(spec, dict) and spec.get("width") is not None:
            return max(1, int(spec["width"]))
        return self.t.line

    def barcode_need(self, node: dict, path: str) -> tuple[int, str]:
        kind = str(node.get("type", "code128")).lower()
        if kind not in BARCODE_TYPES:
            raise SpecError(f"{path}: barcode type must be one of {', '.join(BARCODE_TYPES)}")
        fld, sample = field_ref(node.get("barcode"), path)
        values = self.samples(fld, node) if fld else [sample or ""]
        if fld:
            self.check_field(fld, path)
        widest, worst = 0, ""
        for v in values:
            bw, err = barcode_width(kind, v)
            if err:
                self.out.warnings.append(f"{path}: {v!r} cannot be encoded as {kind}: {err}")
                continue
            if bw > widest:
                widest, worst = bw, v
        return widest + 10, worst

    def image_aspect(self, node: dict, path: str) -> float | None:
        if node.get("aspect") is not None:
            a = float(node["aspect"])
            if a <= 0:
                raise SpecError(f"{path}: aspect is width / height and must be positive")
            return a
        _, sample = field_ref(node.get("image"), path)
        if sample:
            data = self.blobs.resolve(sample) if self.blobs else sample
            img = _decode_data_uri(data)
            if img:
                return img.width / img.height
        return None

    def default_size(self, kind: str, horizontal: bool, node: dict) -> tuple[str, float]:
        if kind in ("line",):
            return ("auto", 0)
        if horizontal:  # child of a row
            if kind in ("barcode", "qr"):
                return ("auto", 0)
            if kind == "image" and node.get("aspect") is not None:
                return ("auto", 0)
            return ("fr", 1)
        if kind == "text" and node.get("role") in GROW_ROLES:
            return ("fr", 1)
        if kind in ("text", "barcode", "row"):
            return ("auto", 0)
        return ("fr", 1)

    # ---- layout ---------------------------------------------------------------
    def place(self, node: dict, rect: Rect, scope: Scope, bleed: str = "", margin: int = 0) -> None:
        """bleed: canvas edges ('l', 't', 'r', 'b') the node's background extends to, past the margin."""
        kind = kind_of(node, scope.path)
        show = node.get("show", scope.show)
        if show is not None and not isinstance(show, str):
            raise SpecError(f"{scope.path}: show must be a string like '[Promo] > 0'")
        fill = scope.fill
        if kind in ("row", "column"):
            outer = Rect(rect.x - (margin if "l" in bleed else 0), rect.y - (margin if "t" in bleed else 0),
                         rect.w + margin * (("l" in bleed) + ("r" in bleed)),
                         rect.h + margin * (("t" in bleed) + ("b" in bleed)))
            if node.get("fill") or node.get("border"):
                fill = self.shape(node, outer, scope, show)
            p = self.padding(node)
            # across the stacking direction content stays aligned with the rest of the layout (inset by the
            # margin it bled over); along it, normal padding
            across = "lr" if scope.path.count(".") == 1 and not self.root_is_row else "tb"
            il = max(margin, p) if ("l" in bleed and "l" in across) else p
            ir = max(margin, p) if ("r" in bleed and "r" in across) else p
            it = max(margin, p) if ("t" in bleed and "t" in across) else p
            ib = max(margin, p) if ("b" in bleed and "b" in across) else p
            inner = Rect(outer.x + il, outer.y + it, outer.w - il - ir, outer.h - it - ib)
            self.place_children(node, kind, inner, Scope(scope.path, fill, show))
            return
        here = Scope(scope.path, fill, show)
        {"text": self.place_text, "barcode": self.place_barcode, "qr": self.place_qr,
         "image": self.place_image, "line": self.place_line, "spacer": lambda *_: None}[kind](node, rect, here)

    def place_children(self, node: dict, kind: str, inner: Rect, scope: Scope) -> None:
        children = node[kind]
        if not isinstance(children, list) or not children:
            raise SpecError(f"{scope.path}: '{kind}' must be a non-empty list of nodes")
        horizontal = kind == "row"
        is_root = scope.path == "layout"
        gap = self.gap(node)
        main = inner.w if horizontal else inner.h
        cross = inner.h if horizontal else inner.w
        key = "width" if horizontal else "height"
        paths = [f"{scope.path}.{kind}[{i}]" for i in range(len(children))]
        kinds = [kind_of(c, pth) for c, pth in zip(children, paths)]
        avail = main - gap * (len(children) - 1)
        last = len(children) - 1
        bleeds = []
        for n, (c, k, pth) in enumerate(zip(children, kinds, paths)):
            bleed = ""
            if c.get("bleed"):
                if not is_root or k not in ("row", "column"):
                    raise SpecError(f"{pth}: bleed is for rows/columns directly inside the root layout")
                bleed = ("tb" if horizontal else "lr") + (("l" if horizontal else "t") if n == 0 else "") \
                    + (("r" if horizontal else "b") if n == last else "")
            bleeds.append(bleed)
        sizes: list[float] = []
        fr: list[float] = []
        mins: list[float] = []   # least each child can live with
        prefs: list[float] = []  # what it needs at its role sizes
        explicit: list[bool] = []
        for c, k, pth, bl in zip(children, kinds, paths, bleeds):
            sk, n = parse_size(c.get(key), f"{pth}.{key}")
            explicit.append(sk in ("px", "pct"))
            if sk == "default":
                sk, n = self.default_size(k, horizontal, c)
            # a band that bleeds over the margin at its outer edge gets that margin as extra room
            along = sum(e in bl for e in (("l", "r") if horizontal else ("t", "b")))
            bonus = self.margin * along
            if sk in ("px", "pct"):
                v = n if sk == "px" else main * n / 100
                sizes.append(v), fr.append(0), mins.append(v), prefs.append(v)
                continue
            if k == "spacer":
                lo = hi = 0.0
            else:
                lo = max(0.0, self.intrinsic(c, k, horizontal, cross, pth, minimum=True) - bonus)
                hi = max(lo, self.intrinsic(c, k, horizontal, cross, pth) - bonus)
            mins.append(lo), prefs.append(hi)
            sizes.append(hi if sk == "auto" else 0.0)
            fr.append(0 if sk == "auto" else n)
        fixed = sum(sz for sz, e in zip(sizes, explicit) if e)
        dim = "width" if horizontal else "height"
        floors = list(prefs)
        if fixed + sum(p for p, e in zip(prefs, explicit) if not e) > avail + 0.5:
            soft = [i for i in range(len(children)) if not explicit[i]]
            slack = sum(prefs[i] - mins[i] for i in soft)
            spare = avail - fixed - sum(mins[i] for i in soft)
            if spare >= 0 and slack > 0:
                # tight: everything flexible gives up the same share of its preferred size (smaller text)
                f = spare / slack
                for i in soft:
                    floors[i] = sizes[i] = mins[i] + f * (prefs[i] - mins[i])
                fr = [0.0] * len(children)
                self.out.notes.append(f"{scope.path}: tight on {dim}; content was set {int((1 - f) * 100)}% of "
                                      "the way from its role size down to the minimum readable size")
            else:
                need_total = sum(mins)
                parts = ", ".join(f"[{i}] {kinds[i]} {int(mins[i])}" for i in range(len(children)) if mins[i] >= 1)
                self.out.warnings.append(
                    f"{scope.path}: even at the smallest readable size the content needs {int(need_total)}px "
                    f"{dim} but {int(avail)}px is available (after gaps) -> squeezed, things will not fit. "
                    f"Needs: {parts}. Remove or shorten something, or give this {kind} more {dim}")
                flexible = [i for i in range(len(children)) if not explicit[i] and kinds[i] != "line"]
                rigid = sum(mins[i] for i in range(len(children)) if i not in flexible)
                flex_need = sum(mins[i] for i in flexible)
                k = max(0.0, (avail - rigid) / flex_need) if flex_need else 0.0
                for i in flexible:
                    floors[i] = sizes[i] = mins[i] * k
                fr = [0.0] * len(children)
        mins = floors
        free = max(0.0, avail - sum(sz for sz, f in zip(sizes, fr) if not f))
        total_fr = sum(fr)
        if total_fr:
            # share the free space by weight, but never below what a child's content needs
            pool, open_ = free, [i for i, f in enumerate(fr) if f]
            for i in open_:
                sizes[i] = 0
            while open_:
                w = sum(fr[i] for i in open_)
                short = [i for i in open_ if pool * fr[i] / w < mins[i]]
                if not short:
                    for i in open_:
                        sizes[i] = pool * fr[i] / w
                    break
                for i in short:
                    sizes[i] = mins[i]
                    pool -= mins[i]
                    open_.remove(i)
        offset = 0.0
        free_left = avail - sum(sizes)
        if free_left > 0.5:
            j = node.get("justify", "start")
            if j not in ("start", "center", "end", "space-between"):
                raise SpecError(f"{scope.path}: justify must be start, center, end or space-between")
            offset = {"center": free_left / 2, "end": free_left}.get(j, 0.0)
            if j == "space-between" and len(children) > 1:
                gap += free_left / (len(children) - 1)
        pos = (inner.x if horizontal else inner.y) + offset
        for c, k, pth, sz, bleed in zip(children, kinds, paths, sizes, bleeds):
            a, b = round(pos), round(pos + sz)
            r = Rect(a, inner.y, b - a, inner.h) if horizontal else Rect(inner.x, a, inner.w, b - a)
            if r.w > 0 and r.h > 0:
                self.place(c, r, Scope(pth, scope.fill, scope.show), bleed, self.margin)
            elif k not in ("spacer",):
                self.out.warnings.append(f"{pth}: got no space and was left out")
            pos += sz + gap

    # ---- items -----------------------------------------------------------------
    def emit(self, item: dict, show: str | None, path: str, info: dict | None = None) -> int:
        item["show"] = show if show else "true"
        self.out.items.append(item)
        idx = len(self.out.items) - 1
        entry = {"item": idx, "path": path, "type": item["type"],
                 "box": f"{item['left'][:-2]},{item['top'][:-2]} {item['width'][:-2]}x{item['height'][:-2]}"}
        if info:
            entry.update(info)
        self.out.report.append(entry)
        return idx

    def shape(self, node: dict, rect: Rect, scope: Scope, show: str | None) -> str | None:
        warn = self.out.warnings
        fill = self.t.color(node["fill"], warn, scope.path + ".fill") if node.get("fill") else None
        border = self.t.color(node["border"], warn, scope.path + ".border") if node.get("border") else None
        bw = int(node.get("border_width", max(1, self.t.line))) if border else 1
        self.emit({"type": "eslShape", "value": "rectangle", **_geom(rect),
                   "color": border or fill, "backgroundcolor": fill or "transparent",
                   "filledcolor": fill or "transparent", "lineWidth": str(bw)}, show, scope.path)
        return fill or scope.fill

    def text_color(self, node: dict, role: str, scope: Scope, path: str) -> str:
        bg = scope.fill or self.t.colors["background"]
        if node.get("color"):
            c = self.t.color(node["color"], self.out.warnings, path + ".color")
        elif scope.fill:
            return self.t.on(bg)
        else:
            c = self.t.colors[ROLE_DEFAULT_COLOR.get(role, "text")]
        if c.lower() == bg.lower():
            alt = self.t.on(bg)
            self.out.warnings.append(f"{path}: color {c} is the same as its background; using {alt}")
            return alt
        return c

    def fits(self, texts: list[str], size: int, w: int, h: int, lines: int, align: str) -> tuple[bool, str]:
        m = self.m(size)
        a, d = self.metrics(size, texts)
        if lines == 1:
            room = w - (RIGHT_PAD if align == "right" else 0)
            if a + d > h + 1:
                return False, "<height>"
            for s in texts:
                if m.width(s) > room:
                    return False, s
            return True, ""
        for s in texts:
            tb = layout(self.ctx.store, s, (0, 0, w, h), size, False, align, self.choice)
            if not tb.wrapped:
                if a + d > h + 1:
                    return False, s
                continue
            last = tb.lines[-1]
            if len(tb.lines) > lines or last.baseline + d > h + 1:
                return False, s
        return True, ""

    def fit_size(self, node: dict, texts: list[str], w: int, h: int, path: str) -> tuple[int, bool, str]:
        role = self.role(node, path)
        lines = self.max_lines(node)
        align = node.get("align", "left")
        size = self.start_size(node, path)
        mode = node.get("fit", "grow" if role in GROW_ROLES and node.get("size") is None else "shrink")
        if mode not in ("grow", "shrink", "none"):
            raise SpecError(f"{path}: fit must be grow, shrink or none")
        if mode == "none":
            ok, worst = self.fits(texts, size, w, h, lines, align)
            return size, ok, worst
        if mode == "grow":
            a, d = self.metrics(100, texts)
            size = max(size, int(h * 100 / (a + d)))
            if node.get("max_size"):
                size = min(size, int(node["max_size"]))
        floor = max(self.t.min_font, int(node.get("min_size", self.t.min_font)))
        worst = ""
        while size >= floor:
            ok, worst = self.fits(texts, size, w, h, lines, align)
            if ok:
                return size, True, ""
            size -= max(1, round(size * 0.04))
        return floor, False, worst

    def place_text(self, node: dict, rect: Rect, scope: Scope) -> None:
        with self.weight(node, scope.path):
            self._place_text(node, rect, scope)

    def _place_text(self, node: dict, rect: Rect, scope: Scope) -> None:
        path = scope.path
        parts, texts = self.text_values(node, path)
        role = self.role(node, path)
        align = node.get("align", "left")
        if align not in ("left", "center", "right"):
            raise SpecError(f"{path}: align must be left, center or right")
        size, ok, worst = self.fit_size(node, texts, rect.w, rect.h, path)
        color = self.text_color(node, role, scope, path)
        info = {"role": role, "font_px": size}
        if not ok:
            if worst == "<height>":
                msg = (f"{path}: the box is {rect.h}px tall but one line of {size}px text needs "
                       f"{self.line_h(size, texts)}px; give it more height or remove something nearby")
            else:
                need = int(self.m(size).width(worst))
                msg = (f"{path}: {worst!r} does not fit in {rect.w}x{rect.h} even at {size}px (one line needs "
                       f"{need}px); " + ("allow max_lines: 2, " if self.max_lines(node) == 1 else "")
                       + "give it more width/height or use a shorter field")
            self.out.warnings.append(msg)
            info["fits"] = False
        fields = [p for k, p in parts if k == "field"]
        entry = {"group": (path.rsplit(".", 1)[0], role), "size": size, "texts": texts, "align": align,
                 "grow": node.get("fit", "grow" if role in GROW_ROLES and node.get("size") is None else "shrink")
                 != "shrink" or node.get("size") is not None, "lines": self.max_lines(node), "choice": self.choice}
        start = len(self.out.items)
        if not fields:
            self.emit(self.text_item("eslLabel", parts[0][1] if len(parts) == 1 else node["text"], rect, size,
                                     align, color), scope.show, path, info)
        elif len(parts) == 1:
            info["longest"] = max(texts, key=lambda s: self.m(size).width(s))[:40]
            self.emit(self.text_item("eslText", fields[0], rect, size, align, color), scope.show, path, info)
        else:
            entry["inline"] = self.place_inline(parts, texts, rect, size, align, color, scope, info)
        entry["items"] = list(range(start, len(self.out.items)))
        self.texts.append(entry)

    def place_inline(self, parts, texts, rect: Rect, size: int, align: str, color: str, scope: Scope,
                     info: dict) -> None:
        """'NT$ {{Price}} /kg': fixed labels around a field, all at one font size and baseline."""
        m = self.m(size)
        fi = [k for k, _ in parts].index("field")
        pre = "".join(p for k, p in parts[:fi])
        post = "".join(p for k, p in parts[fi + 1:])
        pw = int(round(m.width(pre))) if pre else 0
        sw = int(round(m.width(post))) + 1 if post else 0
        values = [s[len(pre): len(s) - len(post) if post else None] for s in texts]
        fw = int(max(m.width(v) for v in values)) + 2
        field_align = "right" if post and not pre else "left"
        if field_align == "right":
            fw += RIGHT_PAD
        total = pw + fw + sw - (RIGHT_PAD if field_align == "right" else 0)
        if align == "right":
            x = rect.x + rect.w - total
        elif align == "center":
            x = rect.x + (rect.w - total) // 2
        else:
            x = rect.x
        if not post:  # nothing after the field: let its box run to the cell edge
            fw = max(fw, rect.x + rect.w - (x + pw))
        x = max(rect.x, x)
        info = dict(info, longest=max(texts, key=lambda s: m.width(s))[:40])
        ids: dict[str, Any] = {"pre": pre, "post": post, "values": values}
        if pre:
            ids["prefix"] = len(self.out.items)
            self.emit(self.text_item("eslLabel", pre.rstrip() if pre.endswith(" ") else pre,
                                     Rect(x, rect.y, pw, rect.h), size, "left", color), scope.show, scope.path,
                      dict(info, part="prefix"))
        ids["field"] = len(self.out.items)
        self.emit(self.text_item("eslText", parts[fi][1], Rect(x + pw, rect.y, fw, rect.h), size, field_align,
                                 color), scope.show, scope.path, dict(info, part="field"))
        if post:
            ids["suffix"] = len(self.out.items)
            sx = x + pw + fw - (RIGHT_PAD if field_align == "right" else 0)
            self.emit(self.text_item("eslLabel", post, Rect(sx, rect.y, max(sw, 1), rect.h), size,
                                     "left", color), scope.show, scope.path, dict(info, part="suffix"))
        return ids

    # ---- consistency pass --------------------------------------------------------
    def harmonize(self) -> None:
        """Siblings with the same role get the same font size (the smallest that fits all of them), and
        'Label {{Field}}' siblings get one value column."""
        groups: dict[tuple, list[dict]] = {}
        for e in self.texts:
            if not e["grow"]:
                groups.setdefault(e["group"], []).append(e)
        for es in groups.values():
            size = min(e["size"] for e in es)
            for e in es:
                if e["size"] != size:
                    e["size"] = size
                    for idx in e["items"]:
                        self.out.items[idx]["fontsize"] = f"{size}px"
                        self.out.report[idx]["font_px"] = size
            column = [e for e in es if e.get("inline") and "prefix" in e["inline"] and "suffix" not in e["inline"]
                      and e["align"] == "left"]
            if len(column) < 2:
                continue
            ms = {id(e): Measurer(self.ctx.store, e["choice"], size, False) for e in column}
            label_w = max(int(round(ms[id(e)].width(e["inline"]["pre"]))) for e in column)
            for e in column:
                pre_it = self.out.items[e["inline"]["prefix"]]
                fld_it = self.out.items[e["inline"]["field"]]
                x0 = int(pre_it["left"][:-2])
                right = int(fld_it["left"][:-2]) + int(fld_it["width"][:-2])
                pre_it["width"] = f"{label_w}px"
                fld_it["left"] = f"{x0 + label_w}px"
                fld_it["width"] = f"{max(1, right - x0 - label_w)}px"
                for idx in (e["inline"]["prefix"], e["inline"]["field"]):
                    it = self.out.items[idx]
                    self.out.report[idx]["box"] = f"{it['left'][:-2]},{it['top'][:-2]} {it['width'][:-2]}x{it['height'][:-2]}"
                room = right - x0 - label_w
                m = ms[id(e)]
                widest = max(e["inline"]["values"], key=m.width)
                if m.width(widest) > room:
                    self.out.warnings.append(f"{self.out.report[e['items'][0]]['path']}: after aligning the value "
                                             f"column, {widest!r} needs {int(m.width(widest))}px but has {room}px")

    def text_item(self, kind: str, value: str, r: Rect, size: int, align: str, color: str) -> dict:
        it = {"type": kind, "value": value, **_geom(r), "fontsize": f"{size}px", "fontfamily": self.family,
              "fontweight": "normal", "textalign": align, "color": color, "backgroundcolor": "transparent"}
        if kind == "eslText":
            it["setData"] = "false"
        return it

    def place_barcode(self, node: dict, rect: Rect, scope: Scope) -> None:
        path = scope.path
        need, worst = self.barcode_need(node, path)
        kind = str(node.get("type", "code128")).lower()
        fld, sample = field_ref(node.get("barcode"), path)
        cap_h = self.line_h(self.t.role_size("caption")) if node.get("caption") else 0
        h = rect.h - cap_h
        w = min(need, rect.w)
        if need > rect.w:
            hint = "" if kind == "code128" else "; code128 is usually narrower"
            self.out.warnings.append(f"{path}: barcode for {worst!r} needs {need}px width but has {rect.w}px "
                                     f"(bars are 1px per module and are not stretched){hint}")
        x = _align_x(rect, w, node.get("align", "left"))
        it = {"type": "eslBarcode", "value": fld or USER_DEFINED, "barcodetype": kind, **_geom(Rect(x, rect.y, w, h))}
        if sample is not None:
            it["sample"] = sample
        if h - 10 < 20:
            self.out.warnings.append(f"{path}: bars are only {h - 10}px tall; give the barcode 30px+ height")
        self.emit(it, scope.show, path, {"needs_px": need, "longest": worst[:40]})
        if cap_h and fld:
            cap = Rect(x + 5, rect.y + h, rect.x + rect.w - (x + 5), cap_h)
            calign = "left"
            if node.get("align") in ("center", "right"):
                cap, calign = Rect(rect.x, rect.y + h, rect.w, cap_h), node["align"]
            cnode = {"text": "{{%s}}" % fld, "role": "caption", "align": calign}
            texts = self.samples(fld, node)
            size, ok, _ = self.fit_size(cnode, texts, cap.w, cap.h, path + ".caption")
            if not ok:
                self.out.warnings.append(f"{path}.caption: the value does not fit under the barcode")
            self.emit(self.text_item("eslText", fld, cap, size, calign, self.text_color({}, "caption", scope, path)),
                      scope.show, path + ".caption", {"font_px": size})
        mm = self.t.module_mm
        if mm and mm < 0.19:
            self.out.warnings.append(
                f"{path}: on this panel one barcode module (1px) is about {mm:.2f}mm; most scanners need 0.25mm+. "
                "Prefer a QR code here, or check that the barcode scans")

    def place_qr(self, node: dict, rect: Rect, scope: Scope) -> None:
        path = scope.path
        fld, sample = field_ref(node.get("qr"), path)
        if fld:
            self.check_field(fld, path)
        side = min(rect.w, rect.h)
        values = self.samples(fld, node) if fld else [sample or ""]
        mods = max([qr_modules(v) or 0 for v in values] or [0])
        if mods and side >= mods:
            side = side // mods * mods  # whole pixels per module: no empty ring inside the box
        x = _align_x(rect, side, node.get("align", "center"))
        y = _align_y(rect, side, node.get("valign", "center"))
        it = {"type": "eslQrcode", "value": fld or USER_DEFINED, **_geom(Rect(x, y, side, side))}
        if sample is not None:
            it["sample"] = sample
        info = {"modules": mods, "px_per_module": side // mods if mods else None}
        if mods and side // mods < 2:
            self.out.warnings.append(f"{path}: QR code has {side // mods}px per module ({mods} modules in "
                                     f"{side}px); give it about {mods * 3}px for reliable scanning")
        self.emit(it, scope.show, path, info)

    def place_image(self, node: dict, rect: Rect, scope: Scope) -> None:
        path = scope.path
        fld, sample = field_ref(node.get("image"), path)
        if fld:
            self.check_field(fld, path)
        aspect = self.image_aspect(node, path)
        r = rect
        if aspect:
            w, h = rect.w, round(rect.w / aspect)
            if h > rect.h:
                h, w = rect.h, round(rect.h * aspect)
            r = Rect(_align_x(rect, w, node.get("align", "center")), _align_y(rect, h, node.get("valign", "center")),
                     w, h)
        it = {"type": "eslImage", "value": fld or USER_DEFINED, **_geom(r), "dithering": False}
        if sample is not None:
            it["sample"] = sample
        info = {} if aspect else {"note": "aspect unknown: the server stretches the picture to this box; "
                                          "pass aspect (width/height) to keep its shape"}
        self.emit(it, scope.show, path, info)

    def place_line(self, node: dict, rect: Rect, scope: Scope, horizontal: bool | None = None) -> None:
        spec = node.get("line") if isinstance(node.get("line"), dict) else {}
        lw = self.line_width(node)
        color = self.t.color(spec.get("color", "text"), self.out.warnings, scope.path + ".color")
        if scope.fill and color.lower() == scope.fill.lower():
            color = self.t.on(scope.fill)
        vertical = rect.h > rect.w  # a divider runs across its parent: thin in the parent's direction
        if vertical:
            r = Rect(rect.x + (rect.w - lw) // 2, rect.y, lw, rect.h)
            it = {"type": "eslLine", "value": "eslLine", "direction": "vertical", **_geom(r)}
        else:
            r = Rect(rect.x, rect.y + (rect.h - lw) // 2, rect.w, lw)
            it = {"type": "eslLine", "value": "eslLine", "direction": "horizontal", **_geom(r)}
        it.update({"lineWidth": str(lw), "color": color})
        self.emit(it, scope.show, scope.path)


def _geom(r: Rect) -> dict:
    return {"left": f"{r.x}px", "top": f"{r.y}px", "width": f"{max(1, r.w)}px", "height": f"{max(1, r.h)}px"}


def _align_x(rect: Rect, w: int, align: str) -> int:
    if align == "right":
        return rect.x + rect.w - w
    if align == "center":
        return rect.x + (rect.w - w) // 2
    return rect.x


def _align_y(rect: Rect, h: int, valign: str) -> int:
    if valign == "bottom":
        return rect.y + rect.h - h
    if valign == "top":
        return rect.y
    return rect.y + (rect.h - h) // 2


def _decode_data_uri(s: str | None) -> PILImage.Image | None:
    if not s or not s.startswith("data:") or "," not in s:
        return None
    import base64
    import io
    try:
        return PILImage.open(io.BytesIO(base64.b64decode(s.split(",", 1)[1])))
    except Exception:  # noqa: BLE001 - not a picture we can read
        return None


def compose(ctx: Context, theme: Theme, spec: dict, blobs=None) -> tuple[dict, Result]:
    """Spec -> (template content, result). ctx.content must already carry the panel, direction, group."""
    layout_node = spec.get("layout")
    if layout_node is None:
        raise SpecError("spec.layout is required: the root node, usually {\"column\": [...]}")
    comp = Composer(ctx, theme, blobs)
    cw, ch = theme.canvas
    margin = int(spec.get("margin", theme.margin))
    comp.margin = margin
    comp.root_is_row = isinstance(layout_node, dict) and "row" in layout_node
    root = Rect(margin, margin, cw - 2 * margin, ch - 2 * margin)
    bg = theme.color(spec.get("background", "background"), comp.out.warnings, "background")
    comp.out.warnings.extend(theme.notes)
    comp.place(layout_node, root, Scope("layout", bg if bg != theme.colors["background"] else None, None))
    comp.harmonize()
    content = dict(ctx.content)
    content["backgroundcolor"] = bg
    content["items"] = comp.out.items
    return content, comp.out
