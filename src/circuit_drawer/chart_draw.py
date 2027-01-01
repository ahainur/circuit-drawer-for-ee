"""What the data figures share: rich text and its width, axes and their numbers, series marks, keys and tags.

Everything is in printed centimetres.  Colours and line widths come in as the ``plot`` table of a look
(``chart_look``); what stays here is room and distance, which decide whether a figure can be read.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re

from .compile import GREEK
from .waveforms import (OTHER_GLYPH_EM, PT_CM, SCRIPT_SCALE, TEX_ESCAPES, TIMES_EM, TITLE_EDGE_CM, TITLE_TICK_GAP_CM, nice_ticks,
                        tick_label)

TICK_CM = .06
TICK_GAP_CM = .05             # tick number to the end of its mark
TEXT_LINE = 1.2               # line pitch over type size (emit.preamble)
#: characters of a label that text mode does not have, in either font
SYMBOLS = {**GREEK, "μ": r"\mu", "µ": r"\mu", "Ω": r"\Omega", "Ω": r"\Omega", "°": r"^{\circ}", "²": "^{2}", "³": "^{3}",
           "×": r"\times", "·": r"\cdot", "±": r"\pm", "≤": r"\leq", "≥": r"\geq", "−": "-", "→": r"\rightarrow", "∞": r"\infty"}
_LETTERS = "A-Za-z" + "".join(GREEK) + "μµΩ"
_RICH = re.compile(rf"([{_LETTERS}]+)_(?:\{{([^{{}}]*)\}}|([A-Za-z0-9]+))"      # i_L, V_{in,max}
                   rf"|\^(?:\{{([^{{}}]*)\}}|(-?[0-9]+))")                       # 10^3
SMALL = .35                   # width (em) of the raised and turned signs above
MARKERS = ("circle", "square", "triangle", "diamond", "down", "cross")
DASH = {"solid": "", "dashed": ",dash pattern=on 3pt off 1.6pt", "dotted": ",dash pattern=on .8pt off 1.4pt",
        "dashdot": ",dash pattern=on 4pt off 1.5pt on .8pt off 1.5pt"}
KEY_LINE_CM, KEY_GAP_CM = .55, .1
KEY_SPACE_CM = .3
DESCENDER_CM = .05            # what the g and p of a turned title reach beyond its line's em
MINUS = "$-$"
FLAT = 1e-6                   # a spread below this share of the values is solver noise: the axis does not blow it up


class ChartError(ValueError):
    pass


def _word(text: str) -> tuple[str, float]:
    out, em = [], 0.
    for c in text:
        if c in SYMBOLS:
            out.append(rf"\ensuremath{{{SYMBOLS[c]}}}")
            em += SMALL if c in "°²³·" else OTHER_GLYPH_EM
        else:
            out.append(TEX_ESCAPES.get(c, c))
            em += TIMES_EM.get(c, 1. if ord(c) > 0x2e7f else OTHER_GLYPH_EM)
    return "".join(out), em


def rich(text: str) -> tuple[str, float]:
    """(TeX, width in em) of a label as people type it: ``V_in = 12 V``, ``η``, ``f_{sw,max}``, ``10^3``.

    Labels are data: every character TeX would act on is escaped, and only these forms are typeset."""
    out, em, at = [], 0., 0
    for m in _RICH.finditer(text):
        tex, width = _word(text[at:m.start()])
        out.append(tex)
        em += width
        at = m.end()
        if m[1]:
            base, wide = _word(m[1])
            sub, small = _word(m[2] if m[2] is not None else m[3])
            # one letter is a quantity and slants; a word before the subscript is a name and does not
            base = m[1] if len(m[1]) == 1 and m[1].isascii() else base if len(m[1]) == 1 else rf"\textrm{{{base}}}"
            out.append(rf"${base}_{{\textrm{{{sub}}}}}$")
            em += wide + SCRIPT_SCALE * small
        else:
            sup, small = _word(m[4] if m[4] is not None else m[5])
            out.append(rf"$^{{\textrm{{{sup.replace('-', MINUS)}}}}}$")
            em += SCRIPT_SCALE * small
    tex, width = _word(text[at:])
    return "".join([*out, tex]), em + width


def width_cm(text: str, font_pt: float) -> float:
    return rich(text)[1] * font_pt * PT_CM


def wrap(text: str, room: float, font_pt: float, lines: int = 2) -> list[str]:
    """A title on as few lines as its room allows, broken at spaces."""
    words, out = text.split(" "), []
    while words:
        n = len(words)
        while n > 1 and width_cm(" ".join(words[:n]), font_pt) > room:
            n -= 1
        out.append(" ".join(words[:n]))
        words = words[n:]
    if len(out) > lines or max(width_cm(t, font_pt) for t in out) > room * 1.001:
        raise ChartError(f"坐标轴标题“{text}”太长，{lines} 行放不下，请缩短或加大 height_cm")
    return out


def titled(label: str, unit: str) -> str:
    return label + (f" [{unit}]" if unit not in ("", "1") else "")


# ---------------------------------------------------------------- axes
@dataclass
class Scale:
    """One axis: its range, its numbers and where a value falls between 0 and 1."""
    low: float
    high: float
    log: bool = False
    ticks: list[float] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    minor: list[float] = field(default_factory=list)
    power: int = 0               # the numbers are to be multiplied by 10 to this

    def at(self, value: float) -> float:
        if self.log:
            return (math.log10(value) - math.log10(self.low)) / (math.log10(self.high) - math.log10(self.low))
        return (value - self.low) / (self.high - self.low)

    def holds(self, value: float) -> bool:
        return -1e-9 <= self.at(value) <= 1 + 1e-9


def plain(value: float) -> str:
    """A number as a person writes it, at most six digits."""
    text = f"{value:.6g}"
    if "e" in text:
        mantissa, power = text.split("e")
        return rf"{mantissa}$\times10^{{{int(power)}}}$"
    return text.replace("-", MINUS)


def scale(values, *, log=False, limits=None, ticks=None, count=5, pad=.06, floor=None, name="坐标轴") -> Scale:
    """A range that holds ``values`` and round numbers in it.

    ``limits`` is the caller's own range (either end may be None).  ``floor`` is a value the automatic range starts at
    exactly (the foot of stems and bars)."""
    values = [v for v in values if v is not None]
    low, high = limits or (None, None)
    if log:
        if any(v <= 0 for v in values) or any(v is not None and v <= 0 for v in (low, high)):
            raise ChartError(f"{name}是对数坐标，数据里有零或负数，画不出来；改用线性坐标或去掉这些点")
        turn, back = math.log10, lambda v: 10 ** v
    else:
        turn = back = lambda v: v
    if low is None or high is None:
        if not values:
            raise ChartError(f"{name}没有可画的数，定不出范围")
        a, b = turn(min(values)), turn(max(values))
        if floor is not None and not log:
            a, b = min(a, floor), max(b, floor)
        room = (b - a) * pad if b - a > (1e-12 if log else FLAT) * max(abs(a), abs(b), 1e-300) else (.5 if log else abs(b) * .05 or 1.)
        if low is None:
            low = back(a if floor is not None and not log and a == floor else a - room)
        if high is None:
            high = back(b if floor is not None and not log and b == floor else b + room)
    if not low < high:
        raise ChartError(f"{name}的范围 {low:g}～{high:g} 不对：起点要小于终点")
    out = Scale(low, high, log)
    if ticks is not None:
        out.ticks = sorted(ticks)
        if not all(out.holds(v) for v in out.ticks):
            raise ChartError(f"{name}的 ticks 有的在范围 {low:g}～{high:g} 以外")
        out.labels = [plain(v) for v in out.ticks]
        return out
    if log and math.log10(high / low) >= .95:
        first, last = math.ceil(math.log10(low) - 1e-9), math.floor(math.log10(high) + 1e-9)
        step = max(1, math.ceil((last - first + 1) / (count + 2)))
        powers = list(range(first, last + 1, step))
        out.ticks = [10. ** n for n in powers]
        out.minor = [m * 10. ** n for n in range(first - 1, last + 1) for m in range(2, 10) if low <= m * 10. ** n <= high]
        if len(powers) == 1:                    # a decade and a bit: 2 and 5 have numbers too
            out.ticks = sorted({m * 10. ** n for n in range(first - 1, last + 1) for m in (1, 2, 5) if low <= m * 10. ** n <= high})
            powers = []
        small = min(out.ticks) >= .01 and max(out.ticks) <= 10000
        out.labels = [plain(v) for v in out.ticks] if small or not powers else [rf"$10^{{{n}}}$" for n in powers]
        return out
    for more in range(3):                       # 60 and 80 alone do not carry a scale: one step finer where that fits
        out.ticks = nice_ticks(low, high, count + more)
        if len(out.ticks) >= count - 1:
            break
    top = max(abs(v) for v in out.ticks)
    if top >= 1e5 or 0 < top < 1e-3:
        out.power = 3 * math.floor(math.log10(top) / 3)
    shown = [v / 10. ** out.power for v in out.ticks]
    out.labels = [tick_label(v, shown).replace("-", MINUS) for v in shown]
    return out


def label_width(label: str, font_pt: float) -> float:
    """Printed width of an axis number."""
    m = re.fullmatch(r"\$10\^\{(-?\d+)\}\$", label)
    text = "10" + (m[1] if m else "") if m else label.replace(MINUS, "+").replace(r"$\times10^{", "x10").replace("}$", "")
    return sum(TIMES_EM.get(c, OTHER_GLYPH_EM) for c in text) * font_pt * PT_CM * (.92 if m else 1)


def left_margin(scales: list[Scale], titles: list[list[str]], font_pt: float) -> tuple[float, float]:
    """(left edge of the plot, centre of the value-axis titles), in cm: the numbers decide how far out a title sits."""
    em = font_pt * PT_CM
    numbers = max(label_width(t, font_pt) for s in scales for t in s.labels)
    lines = max(map(len, titles))
    half = (em + (lines - 1) * em * TEXT_LINE) / 2
    centre = TICK_CM + TICK_GAP_CM + numbers + TITLE_TICK_GAP_CM + DESCENDER_CM + half
    return centre + half + TITLE_EDGE_CM, -centre


# ---------------------------------------------------------------- marks
def marker(shape: str, x: float, y: float, r: float, edge: float, *, ink="trace", hollow=False, paper="white") -> str:
    """A data point's sign of radius ``r``.  An open one, drawn with a line of ``edge`` pt, is a value whose reading is
    not confirmed: no series starts out open."""
    fill = paper if hollow else ink
    style = rf"\filldraw[draw={ink},fill={fill},line width={edge * (1 if hollow else .5):g}pt,line join=round]"
    at = lambda *ps: " -- ".join(f"({x + r * a:.5f},{y + r * b:.5f})" for a, b in ps)
    if shape == "circle":
        return rf"{style} ({x:.5f},{y:.5f}) circle[radius={r:g}cm];"
    if shape == "cross":
        return rf"\draw[draw={ink},line width={edge * (1 if hollow else 11 / 6):g}pt] {at((-.85, -.85), (.85, .85))} {at((-.85, .85), (.85, -.85))};"
    corners = {"square": ((-.88, -.88), (.88, -.88), (.88, .88), (-.88, .88)),
               "triangle": ((-1.08, -.75), (1.08, -.75), (0, 1.15)),
               "down": ((-1.08, .75), (1.08, .75), (0, -1.15)),
               "diamond": ((-1.2, 0), (0, -1.2), (1.2, 0), (0, 1.2))}[shape]
    return rf"{style} {at(*corners)} -- cycle;"


def polyline(points) -> str:
    return " -- ".join(f"({x:.5f},{y:.5f})" for x, y in points)


def clip_line(points, box) -> list[list[tuple[float, float]]]:
    """The parts of a line inside a box (Liang-Barsky): TeX cannot hold a point far outside the paper."""
    x0, y0, x1, y1 = box
    parts, now = [], []
    for (ax, ay), (bx, by) in zip(points, points[1:]):
        lo, hi, dx, dy = 0., 1., bx - ax, by - ay
        for p, q in ((-dx, ax - x0), (dx, x1 - ax), (-dy, ay - y0), (dy, y1 - ay)):
            if p == 0:
                if q < 0:
                    lo, hi = 1., 0.
            elif p < 0:
                lo = max(lo, q / p)
            else:
                hi = min(hi, q / p)
        if lo > hi:
            now = []
            continue
        a, b = (ax + dx * lo, ay + dy * lo), (ax + dx * hi, ay + dy * hi)
        if now and lo == 0:
            now.append(b)
        else:
            now = [a, b]
            parts.append(now)
        if hi < 1:
            now = []
    return parts


def thin(points: list, width: float, columns: int = 700) -> list:
    """A long record as the first, lowest, highest and last point of every printed column: no spike is lost."""
    if len(points) <= 4 * columns:
        return points
    kept, cell, bucket = [], None, []

    def flush():
        if bucket:
            pick = {0, len(bucket) - 1, min(range(len(bucket)), key=lambda i: bucket[i][1]),
                    max(range(len(bucket)), key=lambda i: bucket[i][1])}
            kept.extend(bucket[i] for i in sorted(pick))

    for p in points:
        here = math.floor(p[0] / width * columns)
        if here != cell:
            flush()
            cell, bucket = here, []
        bucket.append(p)
    flush()
    return kept


def keys(entries: list[dict], room: float, font_pt: float) -> tuple[list[dict], float]:
    """Places of the colour keys above an axis (``at``: left end, height over the axis' top) and the height they take."""
    if not entries:
        return [], 0.
    line = font_pt * TEXT_LINE * PT_CM + .04
    x, row = 0., 0
    for e in entries:
        wide = e.get("sample_cm", KEY_LINE_CM) + KEY_GAP_CM + width_cm(e["text"], font_pt)
        if wide > room + 1e-9:
            raise ChartError(f"图例“{e['text']}”太长，请缩短")
        if x and x + wide > room:
            x, row = 0., row + 1
        e["at"] = [x, row]
        x += wide + KEY_SPACE_CM
    for e in entries:
        e["at"][1] = (row - e["at"][1] + .5) * line
    return entries, (row + 1) * line


def key_tex(entry: dict, x: float, y: float, ink: str, plot: dict) -> list[str]:
    """One key: a short piece of its line, its sign, and its name in black."""
    length = entry.get("sample_cm", KEY_LINE_CM)
    out = []
    if entry.get("line"):
        out.append(rf"\draw[draw={ink},line width={plot['curve_pt']:g}pt{entry.get('dash', '')}] ({x:.4f},{y:.4f}) -- ({x + length:.4f},{y:.4f});")
    if entry.get("swatch"):
        out.append(rf"\fill[fill={ink}] ({x:.4f},{y - .07:.4f}) rectangle ({x + length:.4f},{y + .07:.4f});")
    if entry.get("marker"):
        out.append(marker(entry["marker"], x + length / 2, y, plot["marker_mm"] / 20, plot["open_pt"], ink=ink, hollow=entry.get("hollow", False)))
    out.append(rf"\node[anchor=west,inner sep=0pt] at ({x + length + KEY_GAP_CM:.4f},{y:.4f}) {{\strut {rich(entry['text'])[0]}}};")
    return out


def color(name: str, value: str) -> str:
    return rf"\definecolor{{{name}}}{{HTML}}{{{value[1:].upper()}}}"


def tag_size(text: str, font_pt: float, plot: dict) -> tuple[float, float]:
    """Width and height of a name in its box (cm), its edge included."""
    edge = 2 * plot["label_pad_mm"] / 10 + plot["label_border_pt"] * PT_CM
    return width_cm(text, font_pt) + edge, font_pt * PT_CM * (1.12 if "_" in text or "^" in text else .95) + edge


def tag_box(plot: dict, ink: str) -> tuple[list[str], str]:
    """The colours of a name's box, as definitions, and its TikZ options."""
    fill, border = plot["label_fill"], {"series": ink, "ink": plot["ink"], None: None}[plot["label_border"]]
    colors = ([color("tagfill", fill)] if fill else []) + ([color("tagedge", border)] if border else [])
    return colors, (f"draw={'tagedge' if border else 'none'}" + (",fill=tagfill" if fill else "")
                    + f",line width={plot['label_border_pt']:g}pt,rounded corners={plot['label_corner_mm'] / 10:g}cm")


def tag_tex(x: float, y: float, text: str, ink: str, font_pt: float, plot: dict) -> list[str]:
    """A name in its box, centred on a point; the box is drawn to its computed size, so that nothing it was kept off is touched."""
    w, h = (v - plot["label_border_pt"] * PT_CM for v in tag_size(text, font_pt, plot))
    colors, look = tag_box(plot, ink)
    return [*colors, rf"\path[{look}] ({x - w / 2:.4f},{y - h / 2:.4f}) rectangle ({x + w / 2:.4f},{y + h / 2:.4f});",
            rf"\node[inner sep=0pt] at ({x:.4f},{y:.4f}) {{{rich(text)[0]}}};"]
