"""Control diagram checker: resolves ports and links at the printed scale and
judges the table.  The emitter draws from the same ``Geometry``, so what the
checker passed is exactly what gets printed.

Small symbols (sum circles, switch contacts, arrowheads, signs) and all text
have absolute printed sizes, like circuit symbols; boxes, link corners and
regions are in layout units and scale with the figure.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from ..geometry import (_CMD, EPS, WIDE_GLYPH, Box, Scale, centred, font_of, is_wide,
                        region_label_box, region_rect, text_size)
from ..profiles import Profile
from ..regions import LINE_HEAD
from .model import (BOX_TYPES, CIRCLE_TYPES, LABEL_GAP, POLE, PORT_LABEL_KEY, SELECT, SIDES, TAG_STYLE, Block,
                    Diagram, End, Link,
                    parse_lenient)

SUM_R = 0.16           # cm: radius of a sum / multiply / divide circle
CONTACT_R = 0.05       # cm: a switch contact's open circle
SLASH_HALF = 0.1       # cm: half-length of a bus slash across a signal line
VECTOR_GAP = 0.05      # cm between the two strokes of a vector (double) signal line
SIGN_GAP = 0.1         # cm beyond the circle to the centre of a + / - sign
SIGN_LIFT = 0.16       # cm off the incoming line, so the sign clears the arrow
SIGN_BOX = 0.2         # cm: a + / - glyph's square, smaller than text_size reads it
COMPARE_SIGN_GAP = 0.14  # cm outside a comparator's flat side to the centre of an input's sign
SIGN_SCALE = 0.8       # a + / - sign is set smaller than the figure text ...
SIGN_MIN_PT = 6.0      # ... but never below the printed floor for small symbols
# A sign sits beside its incoming line, in one of the two quadrants next to it (x, y signs).
# The first is the usual place: above a horizontal input, left of a vertical one.
SIGN_QUADRANTS = {"w": ((-1, 1), (-1, -1)), "e": ((1, 1), (1, -1)),
                  "n": ((-1, 1), (1, 1)), "s": ((-1, -1), (1, -1))}
TEXT_PAD = 0.08        # cm of clear space inside a box left and right of its text
TEXT_PAD_Y = 0.05      # cm above and below: the height estimate already includes subscripts
THROW_LABEL_GAP = 0.2  # cm from a contact centre to its letter
TOGGLE_FRAC = 0.55     # toggle arc radius as a fraction of the nearest throw's distance
PORT_LABEL_GAP = 0.06  # cm inside a box between its edge and a port label
INDEX_GAP = 0.05       # cm inside a box between its lower right corner and the corner index
INDEX_SCALE = 0.75     # the corner index's size as a fraction of the box text
COMPARE_TEXT = 0.5     # a comparator's text must fit this fraction of its width and height
OPPOSITE = {"w": "e", "e": "w", "n": "s", "s": "n"}
BLOCK_CLEARANCE = 0.1  # cm two blocks must keep apart
MAX_SCALE = 1.0        # cm per layout unit: never stretch beyond the drawn size
FIT_ROUNDS = 6         # scale refinements to absorb the fixed-size symbols and text
# the run into an arrowhead must show the head (LINE_HEAD) plus some line
MIN_ARROW_RUN = LINE_HEAD + 0.1
AUTO_WIRE_GAP = 0.20       # cm of visible whitespace between automatic signal lines and block edges
AUTO_ROUTE_MIN_RUN = 0.35  # cm: legible straight runs between automatic route bends
AUTO_ROUTE_MIN_JOG = 0.20  # cm: the middle step of a Z between two facing ports a little apart
PT_CM = 2.54 / 72.27
# Two lines whose centres are closer than this many line widths have less than one line width of
# white between them: printed, they read as one line, and a corner that near another line reads as
# a junction with it.
MIN_WIRE_PITCH = 2
LEAD = 1.2             # baseline skip / font size, as the preamble sets it
SIDE_DIR = {"w": (-1.0, 0.0), "e": (1.0, 0.0), "n": (0.0, 1.0), "s": (0.0, -1.0)}


# Glyph widths (cm at 8 pt Times) for words in boxes, measured with
# \settowidth: "Controller" 1.16, "Modulation" 1.31, "Pulse Width" 1.37,
# "LPF" 0.48.  The circuit estimator (geometry.text_size) is tuned for short
# math labels and reads words about 60 % too wide.
GLYPH_CM = {"upper": 0.18, "lower": 0.12, "digit": 0.14, "space": 0.07, "other": 0.12}


# Inline \frac sets numerator and denominator in script size (6 pt under
# 8 pt type) stacked around the bar.  Checked against the typeset ink in the
# figure preamble: $G_{c}(s)=K_{p}+\frac{K_{i}}{s}$ prints 1.84 x 0.38 cm and
# reads 1.90 x 0.50 here (the plain estimator read it 2.49 cm wide).
FRAC_SCALE = 0.75
FRAC_H = 0.5           # cm at 8 pt: a fraction is taller than a subscripted symbol
# commands that put a mark over or around their argument without widening it
_ACCENT = re.compile(r"\\(hat|bar|dot|ddot|tilde|vec|overline|sqrt|left|right)\b")


def _braced(s: str, i: int) -> tuple[str, int]:
    """The group starting at s[i] == "{" and the index after it."""
    depth = 0
    for j in range(i, len(s)):
        depth += {"{": 1, "}": -1}.get(s[j], 0)
        if depth == 0:
            return s[i + 1:j], j + 1
    return s[i + 1:], len(s)


def math_size(tex: str, pt: float) -> tuple[float, float]:
    """Width and height (cm) of one formula, without the $ signs: the circuit
    estimator, with fractions measured as the wider of their two parts."""
    w, h, rest, i = 0.0, 0.0, [], 0
    while (k := tex.find("\\frac", i)) >= 0 and tex[k + 5:k + 6] == "{":
        rest.append(tex[i:k])
        num, j = _braced(tex, k + 5)
        den, j = _braced(tex, j) if tex[j:j + 1] == "{" else ("x", j)
        fw = max(math_size(num, pt)[0], math_size(den, pt)[0]) * FRAC_SCALE
        w, h, i = w + fw, max(h, FRAC_H * pt / 8), j
    rest.append(tex[i:])
    # an escaped underscore is one glyph, not a subscript
    plain = _ACCENT.sub("", "".join(rest)).replace(chr(92) + "_", "x").replace("\\|", "|")
    if plain.strip():
        mw, mh = text_size(f"${plain}$", pt)
        w, h = w + mw, max(h, mh)
    return w, h


def line_size(tex: str, pt: float) -> tuple[float, float]:
    """Width and height (cm) of one line: math parts by ``math_size``,
    plain words by GLYPH_CM."""
    w, h = 0.0, text_size("x", pt)[1]
    for i, part in enumerate(tex.split("$")):
        if i % 2:
            mw, mh = math_size(part, pt)
            w, h = w + mw, max(h, mh)
            continue
        part = _CMD.sub(lambda m: m.group(2), part)
        part = re.sub(r"\\[a-zA-Z]+\s*", "", part).replace("{", "").replace("}", "")
        for c in part:
            if is_wide(c):
                w += WIDE_GLYPH * pt / 8
                continue
            kind = ("upper" if c.isupper() else "lower" if c.islower() else
                    "digit" if c.isdigit() else "space" if c == " " else "other")
            w += GLYPH_CM[kind] * pt / 8
    return w, h


def text_box_size(text: str, pt: float, weight: str = "normal") -> tuple[float, float]:
    """Printed width and height (cm) of text with ``\\\\`` line breaks."""
    lines = [ln.strip() for ln in text.split(r"\\")]
    sizes = [line_size(ln, pt) for ln in lines]
    w = max(s[0] for s in sizes) * (1.08 if weight == "bold" else 1)
    return w, (len(lines) - 1) * pt * LEAD * PT_CM + max(s[1] for s in sizes)


def anchored(at: tuple[float, float], anchor: str, w: float, h: float) -> Box:
    """Box (cm) of a TikZ node of size w x h placed at ``at`` by ``anchor``."""
    dx = w / 2 if "west" in anchor else -w / 2 if "east" in anchor else 0.0
    dy = h / 2 if "south" in anchor else -h / 2 if "north" in anchor else 0.0
    return centred(at[0] + dx, at[1] + dy, w, h)


@dataclass
class Label:
    """A piece of printed text: where it sits (cm) and what it belongs to."""
    box: Box
    text: str
    pt: float
    owner: str
    color: str | None = None
    font_weight: str = "normal"


@dataclass
class Geometry:
    s: float
    bodies: dict[str, Box] = field(default_factory=dict)          # cm, by block id
    paths: list[list[tuple[float, float]] | None] = field(default_factory=list)  # units
    dots: list[tuple[float, float]] = field(default_factory=list)  # units
    labels: list[Label] = field(default_factory=list)
    signs: list[tuple[tuple[float, float], str]] = field(default_factory=list)  # cm
    decks: dict[str, list[Box]] = field(default_factory=dict)     # cm: layers behind a stacked box, back first
    close: list[tuple[int, int, tuple[float, float], float]] = field(default_factory=list)  # close_wires
    errors: list[str] = field(default_factory=list)
    clashes: list[tuple[str, ...]] = field(default_factory=list)  # two texts on each other, or one text on a line

    @property
    def scale(self) -> Scale:
        return Scale(self.s, self.s)


@dataclass
class Report:
    diagram: Diagram
    geometry: Geometry
    errors: list[str]
    warnings: list[str]
    # the errors that only judge the drawing (too wide, overlaps, a line through a box, text that
    # does not fit, a short arrow): also in errors
    layout_errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def graph_errors(self) -> list[str]:
        """The errors that change, or leave open, what the controller computes.  A drawing
        error does not when every line names the ports it leaves and enters (an open output
        stub may end anywhere off the blocks): the signal graph is then read from the port
        names alone, whatever the lines cross.  Otherwise a crossing or overlap may decide
        which line a branch starts on, and every error counts."""
        rest = [e for e in self.errors if e not in self.layout_errors]
        if rest or not self.layout_errors:
            return rest
        g = self.geometry
        for lk, path in zip(self.diagram.links, g.paths):
            if lk.start.block is None or not path:
                return list(self.errors)
            if lk.end.block is None and (not lk.open or any(on_boundary(b, path[-1], g.s)
                                                             for b in self.diagram.blocks)):
                return list(self.errors)
        return []

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "scale_cm_per_unit": round(self.geometry.s, 4),
                "errors": self.errors, "warnings": self.warnings}


# ---- ports -------------------------------------------------------------------
def wire_clearance(block: Block, prof: Profile) -> float:
    """Centreline to frame distance for 2 mm of clear printed paper between inks."""
    return AUTO_WIRE_GAP + (prof.line_pt + (block.border_width or prof.line_pt)) * PT_CM / 2


def wire_pitch(prof: Profile) -> float:
    """Centreline distance (cm) of two parallel automatic lines with 2 mm of clear printed paper
    between them, as a line keeps from a block (wire_clearance): 1 mm read as one thick line."""
    return AUTO_WIRE_GAP + prof.line_pt * PT_CM


def port_point(b: Block, port: str, offset: float, s: float) -> tuple[float, float]:
    """A port's position in layout units, or ControlError-style ValueError."""
    x, y = b.at
    if b.type == "switch":
        if offset:
            raise ValueError(f"switch ports take no offset ({b.id}.{port})")
        if port == POLE:
            return b.at
        if port in b.throws:
            return b.throws[port]
        if port == SELECT and b.select:
            return select_point(b)
        names = [POLE] + list(b.throws) + ([SELECT] if b.select else [])
        raise ValueError(f"{b.id} has ports {names}, not {port!r}")
    if b.type == "compare":
        flat = OPPOSITE[b.point]
        if port == b.point and offset:
            raise ValueError(f"{b.id}.{port}: a comparator's tip takes no offset")
        if port not in (flat, b.point):
            raise ValueError(f"{b.id}: a comparator's inputs enter its flat side {flat!r} and "
                             f"its output leaves the tip {b.point!r}, not {port!r}")
    if port not in SIDES:
        raise ValueError(f"{b.id} has ports {list(SIDES)}, not {port!r}")
    dx, dy = SIDE_DIR[b.port_side(port)]
    if b.type in CIRCLE_TYPES:
        if offset:
            raise ValueError(f"{b.id}.{port}: a {b.type} port takes no offset")
        r = SUM_R / s
        return (x + dx * r, y + dy * r)
    w, h = b.size
    half = (h if dx else w) / 2
    if abs(offset) >= half - EPS:
        raise ValueError(f"{b.id}.{port}{offset:+g}: offset must stay inside the side "
                         f"(|offset| < {half:g})")
    if dx:
        return (x + dx * w / 2, y + offset)
    return (x + offset, y + dy * h / 2)


def select_point(b: Block) -> tuple[float, float]:
    """A switch's select input: the middle of its blade in the drawn position."""
    q = b.throws[b.on]
    return ((b.at[0] + q[0]) / 2, (b.at[1] + q[1]) / 2)


def port_label_at(b: Block, key: str) -> tuple[str, tuple[float, float]]:
    """(side, point in layout units) of a ``port_labels`` key: the port on that side."""
    m = PORT_LABEL_KEY.match(key)
    side, off = b.port_side(m.group(1)), float(m.group(2) or 0)
    x, y = b.at
    w, h = b.size
    dx, dy = SIDE_DIR[side]
    return side, ((x + dx * w / 2, y + off) if dx else (x + off, y + dy * h / 2))


def text_centre(b: Block) -> tuple[float, float]:
    """Where a box's text sits (layout units): a comparator's at its centroid."""
    if b.type == "compare":
        dx, dy = SIDE_DIR[b.point]
        return (b.at[0] - dx * b.size[0] / 6, b.at[1] - dy * b.size[1] / 6)
    return b.at


def on_boundary(b: Block, p: tuple[float, float], s: float) -> str | None:
    """The port name a bare point sits on, if it touches this block."""
    if b.type == "switch":
        for name, q in [(POLE, b.at), *b.throws.items(), *([(SELECT, select_point(b))] if b.select else [])]:
            if math.dist(p, q) < EPS:
                return name
        return None
    if b.type == "compare":
        if math.dist(p, port_point(b, b.point, 0, s)) < EPS:
            return b.point
        flat = OPPOSITE[b.point]
        along = 0 if SIDE_DIR[flat][0] else 1       # the axis the comparator points along
        across = 1 - along
        if (abs(p[along] - port_point(b, flat, 0, s)[along]) < EPS
                and abs(p[across] - b.at[across]) <= b.size[across] / 2 + EPS):
            return flat
        return None
    if b.type in CIRCLE_TYPES:
        for side in SIDES:
            if math.dist(p, port_point(b, side, 0, s)) < EPS:
                return side
        return None
    x0, y0, x1, y1 = b.rect()
    if y0 - EPS <= p[1] <= y1 + EPS:
        if abs(p[0] - x0) < EPS:
            return b.port_name("w")
        if abs(p[0] - x1) < EPS:
            return b.port_name("e")
    if x0 - EPS <= p[0] <= x1 + EPS:
        if abs(p[1] - y0) < EPS:
            return b.port_name("s")
        if abs(p[1] - y1) < EPS:
            return b.port_name("n")
    return None


def axis_runs(paths):
    """Classify each polyline's segment pairs at the control checker's coordinate precision.

    Each tuple holds the link and segment indices, the two bounds, and the perpendicular coordinate.
    """
    flat, upright = [], []
    for i, segments in enumerate(paths):
        for k, ((x0, y0), (x1, y1)) in enumerate(segments):
            if abs(y0 - y1) < EPS and abs(x0 - x1) > EPS:
                flat.append((i, k, min(x0, x1), max(x0, x1), y0))
            elif abs(x0 - x1) < EPS and abs(y0 - y1) > EPS:
                upright.append((i, k, min(y0, y1), max(y0, y1), x0))
    return flat, upright


def wire_crossings(runs, margin=EPS):
    """Interior intersections, optionally leaving room for an arch before a wire ends."""
    flat, upright = runs
    for i, k, left, right, y in flat:
        for j, _, bottom, top, x in upright:
            if left + margin < x < right - margin and bottom + margin < y < top - margin:
                yield i, k, j, x, y


def _signal_of(dia: Diagram, paths) -> list[int]:
    """One number per link, the same for the lines of one signal: those leaving the same port (or a
    net label reading it) and those branching off one of them."""
    reads = {b.id: str(b.reads) for b in dia.blocks if b.reads is not None}
    of = list(range(len(dia.links)))

    def root(i: int) -> int:
        while of[i] != i:
            i = of[i]
        return i
    first: dict[str, int] = {}
    for i, (lk, path) in enumerate(zip(dia.links, paths)):
        if lk.start.block is not None:
            of[root(i)] = root(first.setdefault(reads.get(lk.start.block, str(lk.start)), i))
        elif path:
            of[root(i)] = root(next((j for j, other in enumerate(paths)
                                     if j != i and other and _on_path(path[0], other)), i))
    return [root(i) for i in range(len(of))]


def close_wires(dia: Diagram, g: Geometry, prof: Profile) -> list[tuple[int, int, tuple[float, float], float]]:
    """Lines of different signals that come within MIN_WIRE_PITCH line widths of each other:
    (link, link, where in layout units, distance in cm), the nearest place of each pair.  Looked for
    where a line turns or ends, which is also where two parallel lines start or stop running side by
    side; two lines crossing away from their corners are a crossing, not this."""
    limit = MIN_WIRE_PITCH * prof.line_pt * PT_CM / g.s
    signal = _signal_of(dia, g.paths)
    runs = [(j, min(a[0], b[0]), max(a[0], b[0]), min(a[1], b[1]), max(a[1], b[1]))
            for j, path in enumerate(g.paths) if path for a, b in zip(path, path[1:])]
    nearest: dict[tuple[int, int], tuple[float, tuple[float, float]]] = {}
    for i, path in enumerate(g.paths):
        for x, y in path or ():
            for j, x0, x1, y0, y1 in runs:
                if x < x0 - limit or x > x1 + limit or y < y0 - limit or y > y1 + limit or signal[i] == signal[j]:
                    continue
                away = math.hypot(max(x0 - x, 0.0, x - x1), max(y0 - y, 0.0, y - y1))
                pair = (min(i, j), max(i, j))
                if away < limit - EPS and (pair not in nearest or away < nearest[pair][0]):
                    nearest[pair] = away, (x, y)
    return [(i, j, at, away * g.s) for (i, j), (away, at) in sorted(nearest.items())]


def _on_path(p, path) -> bool:
    for a, b in zip(path, path[1:]):
        if (min(a[0], b[0]) - EPS <= p[0] <= max(a[0], b[0]) + EPS
                and min(a[1], b[1]) - EPS <= p[1] <= max(a[1], b[1]) + EPS
                and (abs(a[0] - b[0]) < EPS or abs(a[1] - b[1]) < EPS)):
            return True
    return False


def point_along(path, t: float) -> tuple[tuple[float, float], tuple[float, float]]:
    """The point a fraction t along a polyline, and the direction there."""
    segs = [(a, b, math.dist(a, b)) for a, b in zip(path, path[1:])]
    total = sum(L for *_, L in segs) or 1.0
    left = t * total
    for a, b, L in segs:
        if left <= L + EPS or (a, b, L) == segs[-1]:
            k = min(left / L, 1.0) if L else 0.0
            u = ((b[0] - a[0]) / L, (b[1] - a[1]) / L) if L else (1.0, 0.0)
            return (a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k), u
        left -= L
    return path[-1], (1.0, 0.0)


def beside(at: tuple[float, float], pos: str, w: float, h: float, gap: float) -> Box:
    """Box (cm) of text of size w x h on one side of a point."""
    x, y = at
    return {"above": centred(x, y + gap + h / 2, w, h), "below": centred(x, y - gap - h / 2, w, h),
            "left": centred(x - gap - w / 2, y, w, h), "right": centred(x + gap + w / 2, y, w, h)}[pos]


# ---- geometry at one scale ---------------------------------------------------
def geometry(dia: Diagram, s: float, prof: Profile) -> Geometry:
    g = Geometry(s)
    blocks = {b.id: b for b in dia.blocks}
    for b in dia.blocks:
        _block_geometry(b, s, prof, g)
    for lk in dia.links:
        g.paths.append(_path(lk, blocks, s, g.errors))
    for lk, path in zip(dia.links, g.paths):
        if path is not None and lk.label:
            pt = font_of(lk.font, prof)
            w, h = text_box_size(lk.label, pt, lk.font_weight)
            (x, y), _ = point_along(path, lk.label_at)
            # A double line is wider: keep the label's gap from its outer stroke.
            gap = lk.label_gap + (VECTOR_GAP / 2 if lk.vector else 0)
            g.labels.append(Label(beside((x * s, y * s), lk.label_pos, w, h, gap),
                                  lk.label, pt, lk.name, lk.color, lk.font_weight))
        if path is not None and lk.wires:
            # The bus count sits by its slash, across the line from the label.
            pt = font_of(lk.font, prof)
            text = f"${lk.wires}$"
            w, h = text_box_size(text, pt, "normal")
            (x, y), (ux, uy) = point_along(path, lk.label_at)
            flat = abs(ux) >= abs(uy)
            side = {"above": "below", "below": "above", "left": "right", "right": "left"}[lk.label_pos] \
                if lk.label else ("above" if flat else "right")
            if flat != (side in ("above", "below")):
                side = "above" if flat else "right"
            g.labels.append(Label(beside((x * s, y * s), side, w, h, SLASH_HALF + lk.label_gap / 2),
                                  text, pt, f"{lk.name} wires", lk.color, "normal"))
    for t in dia.texts:
        pt = font_of(t.font, prof)
        w, h = text_box_size(t.text, pt, t.font_weight)
        g.labels.append(Label(anchored((t.at[0] * s, t.at[1] * s), t.anchor, w, h),
                              t.text, pt, t.name, t.color, t.font_weight))
    return g


def _block_geometry(b: Block, s: float, prof: Profile, g: Geometry) -> None:
    cx, cy = b.at[0] * s, b.at[1] * s
    if b.type in BOX_TYPES:
        x0, y0, x1, y1 = b.rect()
        body = Box(x0 * s, y0 * s, x1 * s, y1 * s)
        g.bodies[b.id] = body
        if b.stack > 1:
            dx, dy = b.stack_offset
            g.decks[b.id] = [Box(body.x0 + k * dx, body.y0 + k * dy, body.x1 + k * dx, body.y1 + k * dy)
                             for k in range(b.stack - 1, 0, -1)]
        whole = footprint(g, b.id)
        if b.index:
            pt = font_of(b.font, prof) * INDEX_SCALE
            w, h = text_box_size(b.index, pt)
            g.labels.append(Label(centred(body.x1 - INDEX_GAP - w / 2, body.y0 + INDEX_GAP + h / 2, w, h),
                                  b.index, pt, f"{b.id} index", b.color))
        if b.text and b.type != "limiter":
            pt = font_of(b.font, prof)
            w, h = text_box_size(b.text, pt, b.font_weight)
            ink = b.color or (TAG_STYLE[b.style][2] if b.type == "tag" else None)
            tx, ty = text_centre(b)
            g.labels.append(Label(centred(tx * s, ty * s, w, h), b.text, pt, b.id, ink, b.font_weight))
        for key, text in b.port_labels.items():
            pt = font_of(b.font, prof)
            w, h = text_box_size(text, pt, b.font_weight)
            side, (px, py) = port_label_at(b, key)
            dx, dy = SIDE_DIR[side]
            # just inside the box, against the side its port is on
            at = (px * s - dx * (PORT_LABEL_GAP + w / 2), py * s - dy * (PORT_LABEL_GAP + h / 2))
            g.labels.append(Label(centred(*at, w, h), text, pt, f"{b.id} port", b.color, b.font_weight))
        for key, sign in b.signs.items():   # a comparator: outside its flat side, beside each input
            side, (px, py) = port_label_at(b, key)
            dx, dy = SIDE_DIR[side]
            off = float(PORT_LABEL_KEY.match(key).group(2) or 0)
            lift = SIGN_LIFT * (1 if off >= 0 else -1)   # away from the other input
            at = (px * s + dx * COMPARE_SIGN_GAP, py * s + lift) if dx else \
                (px * s + lift, py * s + dy * COMPARE_SIGN_GAP)
            g.signs.append((at, sign))
            g.labels.append(Label(centred(*at, SIGN_BOX, SIGN_BOX), sign, sign_pt(prof),
                                  f"{b.id} sign", b.color))
        if b.label:
            pt = font_of(b.font, prof)
            w, h = text_box_size(b.label, pt, b.font_weight)
            # beyond the whole deck, so a label never lands on a layer behind
            edge = {"above": (cx, whole.y1), "below": (cx, whole.y0),
                    "left": (whole.x0, cy), "right": (whole.x1, cy)}[b.label_pos]
            g.labels.append(Label(beside(edge, b.label_pos, w, h, LABEL_GAP), b.label, pt,
                                  f"{b.id} label", b.color, b.font_weight))
    elif b.type in CIRCLE_TYPES:
        g.bodies[b.id] = centred(cx, cy, 2 * SUM_R, 2 * SUM_R)
        quadrants = sign_quadrants(b)
        for side, sign in b.signs.items():
            (dx, dy) = SIDE_DIR[b.port_side(side)]
            # beside the incoming arrow, in a quadrant no other sign of this circle uses
            qx, qy = quadrants[side]
            px, py = (0.0, qy * SIGN_LIFT) if dx else (qx * SIGN_LIFT, 0.0)
            at = (cx + dx * (SUM_R + SIGN_GAP) + px, cy + dy * (SUM_R + SIGN_GAP) + py)
            g.signs.append((at, sign))
            g.labels.append(Label(centred(*at, SIGN_BOX, SIGN_BOX), sign, sign_pt(prof),
                                  f"{b.id} sign", b.color))
        if b.label:
            pt = font_of(b.font, prof)
            w, h = text_box_size(b.label, pt, b.font_weight)
            edge = {"above": (cx, cy + SUM_R), "below": (cx, cy - SUM_R),
                    "left": (cx - SUM_R, cy), "right": (cx + SUM_R, cy)}[b.label_pos]
            g.labels.append(Label(beside(edge, b.label_pos, w, h, LABEL_GAP), b.label, pt,
                                  f"{b.id} label", b.color, b.font_weight))
    else:  # switch: contacts are the body; letters sit beyond each throw
        pts = [b.at, *b.throws.values()]
        xs, ys = [p[0] * s for p in pts], [p[1] * s for p in pts]
        g.bodies[b.id] = Box(min(xs) - CONTACT_R, min(ys) - CONTACT_R,
                             max(xs) + CONTACT_R, max(ys) + CONTACT_R)
        for name, q in b.throws.items():
            d = math.dist(b.at, q) or 1.0
            ux, uy = (q[0] - b.at[0]) / d, (q[1] - b.at[1]) / d
            at = (q[0] * s + ux * THROW_LABEL_GAP, q[1] * s + uy * THROW_LABEL_GAP)
            w, h = text_size(name, prof.font_pt)
            g.labels.append(Label(centred(*at, w, h), name, prof.font_pt, f"{b.id} throw",
                                  b.color))


def sign_pt(prof: Profile) -> float:
    return max(SIGN_MIN_PT, SIGN_SCALE * prof.font_pt)


def sign_quadrants(b: Block) -> dict[str, tuple[int, int]]:
    """For each signed input, the quadrant its sign sits in; no two signs share one.

    Two inputs at right angles (west and north) would otherwise both put their
    sign in the upper left corner, one on top of the other."""
    from itertools import product
    sides = list(b.signs)
    printed = [b.port_side(side) for side in sides]
    best = None
    for choice in product((0, 1), repeat=len(sides)):
        quads = [SIGN_QUADRANTS[p][c] for p, c in zip(printed, choice)]
        if len(set(quads)) == len(quads) and (best is None or sum(choice) < sum(best)):
            best = choice
    best = best or (0,) * len(sides)
    return {side: SIGN_QUADRANTS[p][c] for side, p, c in zip(sides, printed, best)}


def footprint(g: Geometry, bid: str) -> Box:
    """A block's body and every layer of its deck (cm)."""
    boxes = [g.bodies[bid], *g.decks.get(bid, [])]
    return Box(min(b.x0 for b in boxes), min(b.y0 for b in boxes),
               max(b.x1 for b in boxes), max(b.y1 for b in boxes))


def _path(lk: Link, blocks: dict[str, Block], s: float, errors: list[str]):
    pts = []
    for end, what in ((lk.start, "from"), (lk.end, "to")):
        if end.block is None:
            pts.append(end.point)
            continue
        b = blocks.get(end.block)
        if b is None:
            errors.append(f"{lk.name}: {what} names unknown block {end.block!r}")
            return None
        try:
            pts.append(port_point(b, end.port, end.offset, s))
        except ValueError as exc:
            errors.append(f"{lk.name}: {exc}")
            return None
    path = [pts[0], *lk.via, pts[1]]
    for a, b in zip(path, path[1:]):
        if math.dist(a, b) < EPS:
            errors.append(f"{lk.name}: two consecutive points are the same ({a[0]:g}, {a[1]:g})")
            return None
        if abs(a[0] - b[0]) > EPS and abs(a[1] - b[1]) > EPS:
            errors.append(f"{lk.name}: segment ({a[0]:g}, {a[1]:g}) -> ({b[0]:.4g}, {b[1]:.4g}) "
                          f"is neither horizontal nor vertical; add a corner in via")
            return None
    return path


# ---- scale -------------------------------------------------------------------
def extent(dia: Diagram, g: Geometry, prof: Profile) -> Box | None:
    """Printed bounding box (cm) of everything drawn."""
    from ..geometry import decorated_extent
    boxes = [decorated_extent(box, b.shadow) for b in dia.blocks
             for box in (g.bodies[b.id], *g.decks.get(b.id, []))] + [lb.box for lb in g.labels]
    from ..figure_images import safe_items
    from ..geometry import image_box
    boxes += [image_box(item, g.scale) for item in safe_items(dia.raw)]
    for path in g.paths:
        if path:
            xs, ys = [p[0] * g.s for p in path], [p[1] * g.s for p in path]
            boxes.append(Box(min(xs), min(ys), max(xs), max(ys)))
    for r in dia.regions:
        boxes += [decorated_extent(region_rect(r, g.scale, k), r.shadow) for k in range(len(r.layers) + 1)]
        lb = region_label_box(r, g.scale, prof)
        if lb is not None:
            boxes.append(lb)
    if not boxes:
        return None
    return Box(min(b.x0 for b in boxes), min(b.y0 for b in boxes),
               max(b.x1 for b in boxes), max(b.y1 for b in boxes))


def fit_scale(dia: Diagram, prof: Profile) -> float:
    """The largest scale (at most MAX_SCALE) at which the figure fits the column."""
    s = MAX_SCALE
    for _ in range(FIT_ROUNDS):
        box = extent(dia, geometry(dia, s, prof), prof)
        if box is None or box.x1 - box.x0 <= prof.width_cm + EPS:
            break
        # fixed-size parts do not shrink, so step a little past the ratio
        s *= prof.width_cm / (box.x1 - box.x0) * 0.995
    return s


# ---- the checker -------------------------------------------------------------
def check(raw: Any, prof: Profile, scale: float | None = None) -> Report:
    """``scale`` (cm per unit) fixes the printed size; without it the largest that fits the column is taken."""
    dia, errors = parse_lenient(raw)
    from ..figure_style import paper_profile
    try:
        prof = paper_profile(prof, dia.raw)
    except ValueError as exc:
        errors.append(str(exc))
    warnings: list[str] = []
    from ..figure_images import items as image_items
    try:
        image_items(dia.raw)
    except ValueError as exc:
        errors.append(str(exc))
    s = scale or fit_scale(dia, prof)
    g = geometry(dia, s, prof)
    errors += g.errors
    layout: list[str] = []
    n = len(errors)
    if s < prof.min_scale - EPS:
        errors.append(f"too wide for {prof.name}: it would print at {s:.2f} cm per unit, "
                      f"below the {prof.min_scale:g} limit; move blocks closer or use the "
                      f"double-column profile")
    box = extent(dia, g, prof)
    if box is not None and box.x1 - box.x0 > prof.width_cm + 0.05:
        errors.append(f"figure is {box.x1 - box.x0:.2f} cm wide, wider than the "
                      f"{prof.width_cm:.2f} cm column; the fixed-size symbols and text "
                      f"do not shrink, so move blocks closer")
    layout += errors[n:]
    _connections(dia, g, errors, warnings, layout)
    n = len(errors)
    _overlaps(dia, g, prof, errors, warnings)
    _fit_text(dia, g, prof, errors)
    _regions(dia, g, prof, errors, warnings)
    layout += errors[n:]
    if isinstance(raw, dict) and "loop" in raw:
        from .loop import parse_loop
        errors += parse_loop(raw["loop"], dia)[1]
    if isinstance(raw, dict) and "code" in raw:
        from .codegen import check_code_section
        errors += check_code_section(raw, dia)
    if isinstance(raw, dict) and "circuit" in raw:
        from .circuit import parse_section
        try:
            parse_section(raw, dia)
        except ValueError as exc:
            errors.append(str(exc))
    if isinstance(raw, dict) and "functions" in raw:
        from .functions import parse as parse_functions, printed_symbols, wiring
        fns, ferr = parse_functions(raw["functions"], dia)
        wiring(fns, dia.links, ferr)
        printed_symbols(fns, dia.blocks, ferr)
        errors += ferr
    rep = Report(dia, g, errors, warnings, layout)
    if isinstance(raw, dict) and "digital" in raw and not rep.graph_errors():
        from .codegen import plan
        from .digital import parse, prepare
        from .loop import parse_loop
        try:
            spec, _ = parse_loop(raw.get("loop"), dia)
            pl = plan(rep)
            cfg = parse(raw["digital"], pl, spec.params)
            if cfg is None:
                raise ValueError("digital 须为对象，删除此字段可恢复连续模式")
            prepare(pl, cfg)
            if any(tf.delay for tf in spec.tf.values()) or any(p.tf.delay for p in spec.plant):
                raise ValueError("digital 模式请用 digital.delay_samples 设置整拍延迟，移除 loop 传递函数中的 delay")
        except ValueError as exc:
            errors.append(str(exc))
    return rep


def _connections(dia: Diagram, g: Geometry, errors: list[str], warnings: list[str],
                 layout: list[str] | None = None) -> None:
    """Bare ends, port use, and what each block type needs.  Errors that only judge the
    drawing (a short arrow, an output stub ending on another line) also go to ``layout``."""
    layout = [] if layout is None else layout

    def drawn(message: str) -> None:
        errors.append(message)
        layout.append(message)
    s = g.s
    ins: dict[tuple[str, str], list[str]] = {}
    outs: dict[tuple[str, str], list[str]] = {}
    net_reads: dict[tuple[str, str], list[str]] = {}

    def touch(end: End, p, lk: Link, incoming: bool, others) -> None:
        if end.block is not None:
            key = (end.block, end.port + (f"{end.offset:+g}" if end.offset else ""))
        else:
            hit = [(b.id, side) for b in dia.blocks if (side := on_boundary(b, p, s))]
            if hit:
                key = hit[0]
            elif not incoming and any(_on_path(p, q) for q in others):
                if not any(math.dist(p, d) < EPS for d in g.dots):
                    g.dots.append(p)
                return
            elif incoming and any(_on_path(p, q) for q in others):
                (drawn if lk.open else errors.append)(
                    f"{lk.name}: ends on another line at ({p[0]:g}, {p[1]:g}); "
                    f"signals do not merge, end it at a port or a sum")
                return
            elif lk.open:
                return
            else:
                errors.append(f"{lk.name}: {'to' if incoming else 'from'} "
                              f"({p[0]:g}, {p[1]:g}) touches no port and no line; "
                              f"connect it, or set \"open\": true for an output stub")
                return
        (ins if incoming else outs).setdefault(key, []).append(lk.name)

    for i, (lk, path) in enumerate(zip(dia.links, g.paths)):
        if path is None:
            continue
        others = [q for j, q in enumerate(g.paths) if j != i and q]
        touch(lk.start, path[0], lk, False, others)
        touch(lk.end, path[-1], lk, True, others)
        if lk.arrow in ("end", "both") and math.dist(path[-1], path[-2]) * s < MIN_ARROW_RUN - EPS:
            drawn(f"{lk.name}: the last segment is {math.dist(path[-1], path[-2]) * s:.2f} cm, "
                  f"too short for its arrowhead (at least {MIN_ARROW_RUN:.2f} cm)")
        if lk.arrow in ("start", "both") and math.dist(path[0], path[1]) * s < MIN_ARROW_RUN - EPS:
            drawn(f"{lk.name}: the first segment is too short for its arrowhead")
    # a net label (a tag that reads a port) carries the signal leaving that port: the port is used
    # as an output, and the tag takes no line in
    ids = {b.id: b for b in dia.blocks}
    for b in dia.blocks:
        if b.reads is None:
            continue
        src = ids.get(b.reads.block)
        if src is None:
            errors.append(f"{b.id}: reads names unknown block {b.reads.block!r}")
            continue
        if src.reads is not None:
            errors.append(f"{b.id}: reads {b.reads}, another net label; read the block that computes the signal")
            continue
        try:
            port_point(src, b.reads.port, b.reads.offset, s)
        except ValueError as exc:
            errors.append(f"{b.id}: reads {b.reads}: {exc}")
            continue
        key = (src.id, b.reads.port + (f"{b.reads.offset:+g}" if b.reads.offset else ""))
        if any(k[0] == b.id for k in ins):
            errors.append(f"{b.id}: a net label (reads {b.reads}) takes no line in")
        net_reads.setdefault(key, []).append(b.id)
    for key, names in ins.items():
        if len(names) > 1:
            errors.append(f"{key[0]}.{key[1]} receives {len(names)} lines ({', '.join(names)}); "
                          f"combine signals with a sum, multiplier or divider")
    for key, names in outs.items():
        if len(names) > 1:
            warnings.append(f"{key[0]}.{key[1]} starts {len(names)} lines; draw one and "
                            f"branch the others from it so the junction gets a dot")
    for b in dia.blocks:
        bin_ = [k[1] for k in ins if k[0] == b.id]
        bout = [k[1] for k in outs if k[0] == b.id] + [k[1] for k in net_reads if k[0] == b.id]
        both = set(bin_) & set(bout)
        if both:
            errors.append(f"{b.id}: port {sorted(both)[0]} is used as an input and an output")
        if b.type == "sum":
            for side in b.signs:
                if side not in bin_:
                    errors.append(f"{b.id}: side {side} has sign {b.signs[side]} but no "
                                  f"line comes in there")
            for side in bin_:
                if side not in b.signs:
                    errors.append(f"{b.id}: a line comes in at side {side}, which has no "
                                  f"sign; add it to signs")
            if len(b.signs) < 2:
                errors.append(f"{b.id}: a sum needs at least two signed inputs")
        if b.type == "compare":
            for key in b.signs:
                if key[0] != OPPOSITE[b.point]:
                    errors.append(f"{b.id}: signs.{key}: a comparator signs the inputs on its flat side "
                                  f"{OPPOSITE[b.point]!r}")
                elif key not in bin_:
                    errors.append(f"{b.id}: input {key} has sign {b.signs[key]} but no line comes in there")
        if b.type in ("mul", "div") and len(bin_) < 2:
            errors.append(f"{b.id}: a {'multiplier' if b.type == 'mul' else 'divider'} "
                          f"needs two inputs, it has {len(bin_)}")
        if b.type in CIRCLE_TYPES and not bout:
            errors.append(f"{b.id}: no line leaves this {b.type}")
        if b.type == "switch":
            missing = [p for p in [POLE, *b.throws] if p not in bin_ + bout]
            if missing:
                warnings.append(f"{b.id}: contacts {missing} are not connected")
        elif not bin_ and not bout and b.reads is None:
            warnings.append(f"{b.id}: no line touches this block")


def _seg_cm(path, s):
    return [((a[0] * s, a[1] * s), (b[0] * s, b[1] * s)) for a, b in zip(path, path[1:])]


def _overlaps(dia: Diagram, g: Geometry, prof: Profile, errors: list[str], warnings: list[str]) -> None:
    ids = list(g.bodies)
    whole = {bid: footprint(g, bid) for bid in ids}
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            if whole[a].overlaps(whole[b], BLOCK_CLEARANCE):
                errors.append(f"blocks {a} and {b} overlap or are closer than "
                              f"{BLOCK_CLEARANCE:g} cm")
    segs = [(lk.name, _seg_cm(p, g.s)) for lk, p in zip(dia.links, g.paths) if p]
    for name, ss in segs:
        for p, q in ss:
            for bid, body in g.bodies.items():
                if dia.block(bid).type != "switch" and body.hits_segment(p, q):
                    errors.append(f"{name}: passes through block {bid}")
                    break
    for i, (na, sa) in enumerate(segs):
        for nb, sb in segs[i + 1:]:
            if any(_collinear(p, q) for p in sa for q in sb):
                errors.append(f"{na} and {nb} run on top of each other; move one aside")
    g.close = close_wires(dia, g, prof)
    for i, j, (x, y), away in g.close:
        warnings.append(f"{dia.links[i].name} and {dia.links[j].name} carry different signals but come within "
                        f"{away * 10:.2f} mm of each other at ({x:g}, {y:g}): printed, they read as one line or "
                        f"as joined; move one aside")
    texts = list(g.labels)
    for region in dia.regions:
        box = region_label_box(region, g.scale, prof)
        if box is not None:
            texts.append(Label(box, region.label, font_of(region.size, prof), region.name))
    for lb in texts:
        own = lb.owner.split()[0]
        for bid, body in whole.items():
            if bid == own:
                continue
            if lb.box.overlaps(body):
                errors.append(f"text {lb.text!r} ({lb.owner}) overlaps block {bid}")
        for name, ss in segs:
            if lb.owner == name:
                continue
            if any(lb.box.hits_segment(p, q) for p, q in ss):
                warnings.append(f"text {lb.text!r} ({lb.owner}) sits on {name}")
                g.clashes.append((lb.text,))
    for i, a in enumerate(texts):
        for b in texts[i + 1:]:
            if a.owner != b.owner and a.box.overlaps(b.box):
                warnings.append(f"texts {a.text!r} and {b.text!r} overlap")
                g.clashes.append(tuple(sorted((a.text, b.text))))


def _collinear(a, b) -> bool:
    (p0, p1), (q0, q1) = a, b
    if abs(p0[1] - p1[1]) < EPS and abs(q0[1] - q1[1]) < EPS and abs(p0[1] - q0[1]) < EPS:
        lo, hi = max(min(p0[0], p1[0]), min(q0[0], q1[0])), min(max(p0[0], p1[0]), max(q0[0], q1[0]))
        return hi - lo > EPS
    if abs(p0[0] - p1[0]) < EPS and abs(q0[0] - q1[0]) < EPS and abs(p0[0] - q0[0]) < EPS:
        lo, hi = max(min(p0[1], p1[1]), min(q0[1], q1[1])), min(max(p0[1], p1[1]), max(q0[1], q1[1]))
        return hi - lo > EPS
    return False


def _fit_text(dia: Diagram, g: Geometry, prof: Profile, errors: list[str]) -> None:
    for b in dia.blocks:
        _fit_port_labels(b, g, errors)
        if b.type not in ("block", "tag", "compare") or not b.text:
            continue
        body = g.bodies[b.id]
        w, h = text_box_size(b.text, font_of(b.font, prof), b.font_weight)
        need_w, need_h = w + 2 * TEXT_PAD, h + 2 * TEXT_PAD_Y
        room = COMPARE_TEXT if b.type == "compare" else 1.0   # a triangle holds text near its centroid
        if need_w > room * (body.x1 - body.x0) + EPS or need_h > room * (body.y1 - body.y0) + EPS:
            errors.append(f"{b.id}: text {b.text!r} needs about {need_w / g.s:.2f} x "
                          f"{need_h / g.s:.2f} units at this scale, the box is "
                          f"{b.size[0]:g} x {b.size[1]:g}")


def _fit_port_labels(b: Block, g: Geometry, errors: list[str]) -> None:
    """Port labels sit inside their box and stay on its own port side."""
    if not b.port_labels:
        return
    body = g.bodies[b.id]
    mine = [lb for lb in g.labels if lb.owner == f"{b.id} port"]
    for (key, text), lb in zip(b.port_labels.items(), mine):
        side = key[0]
        if b.type == "compare" and side != OPPOSITE[b.point]:
            errors.append(f"{b.id}: port_labels.{key}: a comparator labels the inputs on its flat side "
                          f"{OPPOSITE[b.point]!r}")
            continue
        box = lb.box
        if b.type == "compare":
            along = 0 if SIDE_DIR[b.point][0] else 1
            across, direction = 1 - along, SIDE_DIR[b.point][along]
            centre, size = [v * g.s for v in b.at], [v * g.s for v in b.size]
            inside = all(direction * (p[along] - centre[along])
                         <= size[along] / 2 - size[along] * abs(p[across] - centre[across]) / (size[across] / 2) + EPS
                         for p in ((x, y) for x in (box.x0, box.x1) for y in (box.y0, box.y1)))
            if not inside:
                errors.append(f"{b.id}: port label {text!r} ({key}) does not fit inside the triangle; enlarge the comparator or move the offset inward")
        if box.x0 < body.x0 - EPS or box.x1 > body.x1 + EPS or box.y0 < body.y0 - EPS or box.y1 > body.y1 + EPS:
            errors.append(f"{b.id}: port label {text!r} ({key}) does not fit inside the box; "
                          f"enlarge the box or move the offset inward")
    for i, a in enumerate(mine):
        for c in mine[i + 1:]:
            if a.box.overlaps(c.box):
                errors.append(f"{b.id}: port labels {a.text!r} and {c.text!r} overlap; space their offsets")


def _regions(dia: Diagram, g: Geometry, prof: Profile, errors: list[str], warnings: list[str]) -> None:
    ids = {b.id for b in dia.blocks}
    for i, r in enumerate(dia.regions):
        rect = region_rect(r, g.scale)
        if r.members:
            for previous in dia.regions[:i]:
                if previous.members and set(r.members).isdisjoint(previous.members):
                    here = (rect, region_label_box(r, g.scale, prof))
                    there = (region_rect(previous, g.scale), region_label_box(previous, g.scale, prof))
                    if any(a.overlaps(b) for a in here if a for b in there if b):
                        warnings.append(f"independent regions {previous.name} and {r.name} overlap")
        if r.border != "none":
            edges = [((rect.x0, rect.y0), (rect.x1, rect.y0)), ((rect.x0, rect.y1), (rect.x1, rect.y1)),
                     ((rect.x0, rect.y0), (rect.x0, rect.y1)), ((rect.x1, rect.y0), (rect.x1, rect.y1))]
            for lb in g.labels:
                if any(lb.box.hits_segment(p, q) for p, q in edges):
                    warnings.append(f"text {lb.text!r} ({lb.owner}) crosses the border of {r.name}")
        for m in r.members:
            if m not in ids:
                errors.append(f"{r.name}: member {m!r} is not a block")
                continue
            body = g.bodies[m]
            if not (rect.x0 - EPS <= body.x0 and body.x1 <= rect.x1 + EPS
                    and rect.y0 - EPS <= body.y0 and body.y1 <= rect.y1 + EPS):
                errors.append(f"{r.name}: member {m} sticks out of the region")
