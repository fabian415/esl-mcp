"""Text layout as the ESL server draws it (ESLLib ImageItem, cases LABEL / TEXT / TIME).

- The whole text fits in the box width -> one line, vertically centered:
    baseline = top + (height + fontHeight/2) / 2          (integer math)
    x = left | left + width - textWidth - 7 | left + width/2 - textWidth/2
- Otherwise LineBreakMeasurer wraps it at the box width, starting at the box top:
    per line: y += ascent; draw; y += descent + leading + 0.2 * fontSize
- Nothing is clipped: wrapped lines that do not fit keep going below the box.

Measurements use the server's own font files, so widths are close but not pixel exact
(Java2D vs FreeType hinting, synthetic bold).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .fonts import FontChoice, FontStore, char_class, font_for_char

CLOSE_PUNCT = set("，。、．,.!?！？:：;；)）]］}｝」』》〉%％ー～")
OPEN_PUNCT = set("(（[［{｛「『《〈")


def bold_extra(size: int) -> int:
    """Extra stroke / advance for fontweight 'bold'.

    Zero: the server only has regular font files and Font.deriveFont(BOLD) draws them unchanged
    (checked against the server preview of a bold 16px Noto Serif TC item)."""
    return 0


@dataclass
class LineBox:
    text: str
    x: float
    baseline: float
    width: float
    runs: list[tuple[str, str]] = field(default_factory=list)  # (text, font name)


@dataclass
class TextBox:
    lines: list[LineBox]
    wrapped: bool
    # Ink bounds (x0, y0, x1, y1) in template pixels; None when fonts are unavailable
    ink: tuple[float, float, float, float] | None
    line_height: float
    measured: bool = True
    # Width of the text on one line (what the box needs to avoid wrapping)
    one_line_width: float = 0.0


def split_runs(text: str, choice: FontChoice) -> list[tuple[str, str]]:
    runs: list[tuple[str, str]] = []
    for ch in text:
        name = font_for_char(choice, ch)
        if runs and runs[-1][1] == name:
            runs[-1] = (runs[-1][0] + ch, name)
        else:
            runs.append((ch, name))
    return runs


def _breakable(ch: str) -> bool:
    return not ch.isspace() and char_class(ch) != 0 and ord(ch) >= 0x2E80


def segments(text: str) -> list[str]:
    """Pieces between line-break opportunities (approximates java.text.BreakIterator line rules)."""
    segs: list[str] = []
    cur = ""
    for ch in text:
        if cur:
            prev = cur[-1]
            brk = (
                (prev.isspace() and not ch.isspace())
                or (prev == "-" and not ch.isspace())
                or (_breakable(ch) and ch not in CLOSE_PUNCT and prev not in OPEN_PUNCT)
                or (_breakable(prev) and prev not in OPEN_PUNCT and ch not in CLOSE_PUNCT and not ch.isspace())
            )
            if brk:
                segs.append(cur)
                cur = ""
        cur += ch
    if cur:
        segs.append(cur)
    return segs


class Measurer:
    def __init__(self, store: FontStore, choice: FontChoice, size: int, bold: bool):
        self.store, self.choice, self.size, self.bold = store, choice, size, bold
        self.extra = bold_extra(size) if bold else 0

    def faces_ok(self) -> bool:
        return all(self.store.face(n, self.size) is not None for n in self.choice.names())

    def width(self, text: str) -> float:
        total = 0.0
        for run, name in split_runs(text, self.choice):
            face = self.store.face(name, self.size)
            if face:
                total += face.getlength(run)
            else:  # no font file: rough estimate (Latin ~0.55 em, CJK 1 em)
                total += sum(self.size * (0.55 if char_class(c) == 0 else 1.0) for c in run)
        return total + self.extra * len(text)

    def metrics(self, text: str) -> tuple[float, float]:
        asc = desc = 0.0
        for _, name in split_runs(text or "x", self.choice):
            face = self.store.face(name, self.size)
            if face:
                a, d = face.getmetrics()
                asc, desc = max(asc, a), max(desc, d)
        return (asc or self.size * 0.88, desc or self.size * 0.24)

    def ink(self, line: LineBox) -> tuple[float, float, float, float]:
        x = line.x
        x0 = y0 = float("inf")
        x1 = y1 = float("-inf")
        for run, name in line.runs:
            face = self.store.face(name, self.size)
            if not face:
                continue
            l, t, r, b = face.getbbox(run, anchor="ls", stroke_width=self.extra)
            if r > l:
                x0, x1 = min(x0, x + l), max(x1, x + r)
            y0, y1 = min(y0, line.baseline + t), max(y1, line.baseline + b)
            x += face.getlength(run) + self.extra * len(run)
        if x0 == float("inf"):
            return (line.x, line.baseline, line.x, line.baseline)
        return (x0, y0, x1, y1)


def _fit_prefix(m: Measurer, text: str, width: float) -> int:
    """Longest prefix (at least one char) that fits; LineBreakMeasurer breaks inside a word if it must."""
    n = 1
    while n < len(text) and m.width(text[: n + 1]) <= width:
        n += 1
    return n


def wrap(m: Measurer, text: str, width: float) -> list[str]:
    lines: list[str] = []
    cur = ""
    for seg in segments(text):
        if not cur:
            cur = seg
        elif m.width((cur + seg).rstrip()) <= width:
            cur += seg
        else:
            lines.append(cur)
            cur = seg
        while cur and m.width(cur.rstrip()) > width and len(cur.rstrip()) > 1:
            n = _fit_prefix(m, cur, width)
            lines.append(cur[:n])
            cur = cur[n:]
    if cur:
        lines.append(cur)
    return lines


def layout(store: FontStore, text: str, box: tuple[int, int, int, int], size: int, bold: bool,
           align: str, choice: FontChoice) -> TextBox:
    left, top, width, height = box
    m = Measurer(store, choice, size, bold)
    measured = m.faces_ok()
    align = (align or "left").lower()
    full = m.width(text)
    if full <= width:
        asc, desc = m.metrics(text)
        font_height = int(asc + desc)
        if align == "right":
            x = left + width - int(full) - 7
        elif align == "center":
            x = (left + width // 2) - (int(full) // 2)
        else:
            x = left
        baseline = top + (height + font_height // 2) // 2
        line = LineBox(text, x, baseline, full, split_runs(text, choice))
        lines, wrapped, line_h = [line], False, asc + desc
    else:
        lines, wrapped = [], True
        y = float(top)
        line_h = 0.0
        for part in wrap(m, text, width):
            asc, desc = m.metrics(part)
            y += asc
            w = m.width(part)
            dx = width - w if align == "right" else (width - w) / 2 if align == "center" else 0
            # trailing spaces hang past the edge (as in LineBreakMeasurer) and draw nothing
            lines.append(LineBox(part, left + dx, y, w, split_runs(part.rstrip(), choice)))
            step = asc + desc + 0.2 * size
            line_h = max(line_h, step)
            y += desc + 0.2 * size
    ink = None
    if measured and lines:
        boxes = [m.ink(ln) for ln in lines]
        ink = (min(b[0] for b in boxes), min(b[1] for b in boxes),
               max(b[2] for b in boxes), max(b[3] for b in boxes))
    return TextBox(lines, wrapped, ink, line_h, measured, one_line_width=full)
