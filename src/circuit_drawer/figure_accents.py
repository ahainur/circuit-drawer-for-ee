"""Accents on the main circuit of a paper: a heavy power path, arrows and small curves that each say one thing about it.

What an arrow shows is never guessed.  Which parts conduct together, which way a current runs and how a curve looks come from
the circuit's own simulation (``auto_modes``: the loops the measured branch currents close in each switching state).  Without
it only the power path is drawn heavy, from the wiring alone.  An accent that finds no clear place is left out and named.

All colours are those of the style preset; the drawing itself (parts, wires, texts) is not changed.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
import math
import re

import numpy as np

from .emit import HOP_R, _hop_carriers, wire_geometry
from .geometry import Box, scaled, text_size
from .layout import SWITCHES
from .modes import Mode, ModeError, WireGraph, _k, _member, solve

HEAVY_PT = 1.45             # conductors of the power path (the drawing's own lines are 0.55 pt)
PHASE_PT = 1.7              # a conductor in the colour of its phase or of a switching state
MAIN_RMS = .15              # of the largest current on its side of the transformer: less is a side branch
STATE_SHARE = .05           # of the period: a shorter state gets no loop arrow
STATES = 3                  # more states than this do not fit one drawing
DC_SHARE = .3               # mean over rms: below it the current alternates
HEAD_CM, GAP_CM = .3, .05
MESH, TURN, NAMED, VOLT, WAVE = 3.0, 1.0, 1.2, 1.5, 1.6       # what each kind of accent is worth against room and lettering
ALIKE = .95                 # correlation from which a second curve says nothing new
RECTIFIERS = {"D", "scr"}
SOURCES = {"V", "vac"}
MACHINES = {"pmsm", "motor", "im", "bldc"}


@dataclass
class Evidence:
    """One period of the circuit's own simulation."""
    period: float
    modes: list[dict]                               # auto_modes ``main``: mode, fraction, spans [(begin, end)] of the period
    traces: dict[str, list[float]]                  # "current:L1", "probe:v_o" -> samples over the period, evenly spaced
    mains: bool = False                             # the period is one of the ac supply, not of the switches
    earlier: dict[str, list[float]] = field(default_factory=dict)       # the same of the period before, where the record holds it

    @property
    def laps(self) -> int:
        """How many periods a small curve shows.  A mains period whose record holds no other is not known to repeat: once."""
        return 2 if self.earlier or not self.mains else 1

    def current(self, ref: str) -> list[float] | None:
        return self.traces.get(f"current:{ref}")

    def probe(self, name: str, earlier: bool = False) -> list[float] | None:
        """A record's columns carry the unit after the name."""
        return next((v for k, v in (self.earlier if earlier else self.traces).items() if k in (f"probe:{name}", f"probe:{name}_A", f"probe:{name}_V")), None)


@dataclass
class Accents:
    under: list[str] = field(default_factory=list)          # behind the drawing
    runs: list[str] = field(default_factory=list)           # conductors, below the junction dots
    over: list[str] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)
    says: list[str] = field(default_factory=list)           # what the accents mean, for the caption
    wishes: list[tuple[float, Box]] = field(default_factory=list)       # (worth, where a wider gap would let it in)
    worth: float = 0.0
    box: Box | None = None                                  # the drawing with its accents, in cm

    def __bool__(self) -> bool:
        return bool(self.runs or self.over or self.under)


def _n(v: float) -> str:
    return f"{v:.3f}".rstrip("0").rstrip(".")


def _p(p) -> str:
    return f"({_n(p[0])},{_n(p[1])})"


def _rms(values) -> float:
    return math.sqrt(sum(v * v for v in values) / len(values)) if values else 0.0


def _mean(values) -> float:
    return sum(values) / len(values) if values else 0.0


class Field:
    """What is on the sheet already, in cm."""

    def __init__(self, boxes, lines):
        self.prints, self.boxes, self.lines = {}, list(boxes), list(lines)
        xs = [x for b in self.boxes for x in (b.x0, b.x1)] + [p[0] for l in self.lines for p in l]
        ys = [y for b in self.boxes for y in (b.y0, b.y1)] + [p[1] for l in self.lines for p in l]
        self.box = Box(min(xs), min(ys), max(xs), max(ys))

    @classmethod
    def of_circuit(cls, layout, scale, prof) -> "Field":
        from .geometry import annotation_box
        from .validate import footprints
        prints = footprints(layout, scale, prof)
        out = cls([b for fp in prints.values() for b in (*fp.bodies, *fp.labels)] + [annotation_box(a, scale, prof) for a in layout.annotations],
                  [(scaled(p, scale), scaled(q, scale)) for w in layout.wires for p, q in zip(w, w[1:])]
                  + [(p, q) for fp in prints.values() for p, q in fp.leads])
        out.prints = prints
        return out

    def free(self, box: Box, clear: float = GAP_CM, but=()) -> bool:
        grown = Box(box.x0 - clear, box.y0 - clear, box.x1 + clear, box.y1 + clear)
        return not any(b.overlaps(grown) for b in self.boxes if b not in but) and not any(grown.hits_segment(p, q) for p, q in self.lines
                                                                                          if (p, q) not in but)

    def clear_on(self, box: Box, p, q) -> bool:
        """Free for a mark that sits on the wire p-q itself."""
        def same(a, b):
            k = 0 if abs(p[1] - q[1]) < 1e-6 else 1
            return all(abs(r[1 - k] - p[1 - k]) < .02 for r in (a, b))
        return not any(b.overlaps(box) for b in self.boxes) and not any(box.hits_segment(a, b) for a, b in self.lines if not same(a, b))

    def take(self, *boxes: Box) -> None:
        self.boxes += boxes

    def openings(self, w: float, h: float, over: float = 0.0, clear: float = GAP_CM) -> np.ndarray:
        """Centres (x, y) of every free w x h window on a fine grid; ``over``: how far above the drawing it may stand."""
        step, x0, y0 = .05, self.box.x0 - .5, self.box.y0 - .5
        nx, ny = (math.ceil((v + 1 + e) / step) for v, e in ((self.box.x1 - self.box.x0, 0), (self.box.y1 - self.box.y0, over)))
        full = np.zeros((nx, ny), dtype=np.int32)

        def fill(ax, ay, bx, by):
            i, j = max(0, math.floor((ax - x0) / step)), max(0, math.floor((ay - y0) / step))
            full[i:max(i + 1, math.ceil((bx - x0) / step)), j:max(j + 1, math.ceil((by - y0) / step))] = 1
        for b in self.boxes:
            fill(b.x0 - clear, b.y0 - clear, b.x1 + clear, b.y1 + clear)
        for p, q in self.lines:
            parts = 1 if abs(p[0] - q[0]) < 1e-6 or abs(p[1] - q[1]) < 1e-6 else math.ceil(math.dist(p, q) / .1)
            for k in range(parts):
                a, b = ((p[0] + (q[0] - p[0]) * t / parts, p[1] + (q[1] - p[1]) * t / parts) for t in (k, k + 1))
                fill(min(a[0], b[0]) - clear, min(a[1], b[1]) - clear, max(a[0], b[0]) + clear, max(a[1], b[1]) + clear)
        for edge in (full[:max(1, round(.5 / step))], full[-max(1, round(.5 / step)):], full[:, :round(.5 / step)], full[:, ny - round(.5 / step):]):
            edge[...] = 1
        table = np.pad(full.cumsum(0).cumsum(1), ((1, 0), (1, 0)))
        i, j = math.ceil(w / step), math.ceil(h / step)
        if i >= nx or j >= ny:
            return np.zeros((0, 2))
        held = table[i:, j:] - table[:-i, j:] - table[i:, :-j] + table[:-i, :-j]
        at = np.argwhere(held == 0)
        return np.column_stack((x0 + (at[:, 0] + i / 2) * step, y0 + (at[:, 1] + j / 2) * step))


def _around(x: float, y: float, w: float, h: float) -> Box:
    return Box(x - w / 2, y - h / 2, x + w / 2, y + h / 2)


def color(value: str) -> str:
    return f"{{rgb,255:red,{int(value[1:3], 16)};green,{int(value[3:5], 16)};blue,{int(value[5:7], 16)}}}"


def ink(value: str) -> str:
    return "black" if value == "black" else "color=" + color(value)


def text(tex: str, at, tint: str = "black", anchor: str = "center", size: float | None = None, bold=False, more="") -> str:
    font = rf", font=\fontsize{{{_n(size)}}}{{{_n(size * 1.2)}}}\selectfont" + (r"\bfseries" if bold else "") if size else ""
    return rf"\node[inner sep=0pt, anchor={anchor}{font}{'' if tint == 'black' else ', text=' + color(tint)}{more}] at {_p(at)} {{{tex}}};"


class Sheet:
    """The drawing being accented, with the TikZ of each kind of mark."""

    def __init__(self, layout, report, prof, preset):
        self.layout, self.report, self.prof, self.preset = layout, report, prof, preset
        self.scale, self.nets = report.scale, report.nets
        self.graph, self.field, self.out = WireGraph(layout), Field.of_circuit(layout, report.scale, prof), Accents()
        self.parts = {e.id: e for e in layout.elements}
        self.carriers = _hop_carriers(layout)
        self.at = defaultdict(set)                  # wire node -> "El.pin"
        for e in layout.elements:
            for pin, p in e.pins.items():
                self.at[_k(p)].add(f"{e.id}.{pin}")
        self.heads: list[tuple[float, float]] = []
        self.meet = Counter(self.point(p) for ref in branches(layout) for p in self.pins(ref))      # branches that end at a point

    # ---- marks ------------------------------------------------------------
    ink = staticmethod(ink)

    def text(self, tex: str, at, tint: str = "black", anchor: str = "center", size: float | None = None, bold=False) -> str:
        return text(tex, at, tint, anchor, (size or self.prof.font_pt) if bold or size and size != self.prof.font_pt else None, bold)

    def conductor(self, points, color: str = "black", width: float = HEAVY_PT) -> None:
        """A wire of the drawing once more, heavier, with its own arches.  points: layout units."""
        pieces, jumps = wire_geometry(points, self.layout.hops, self.scale, self.carriers)
        opt = f"{self.ink(color)}, line width={_n(width)}pt, line join=round, line cap=round"
        for piece in pieces:
            if len(piece) > 1:
                self.out.runs.append(rf"\draw[{opt}] " + " -- ".join(_p(scaled(p, self.scale)) for p in piece) + ";")
        for start, a0, a1 in jumps:
            self.out.runs.append(rf"\draw[{opt}] {_p(scaled(start, self.scale))} arc[start angle={_n(a0)}, end angle={_n(a1)}, radius={HOP_R}cm];")

    def lead(self, p, q, color: str = "black", width: float = HEAVY_PT) -> None:
        self.out.runs.append(rf"\draw[{self.ink(color)}, line width={_n(width)}pt, line cap=round] {_p(p)} -- {_p(q)};")

    def head(self, at, way, color: str = "black", size: float = HEAD_CM) -> None:
        a = (at[0] - way[0] * size / 2, at[1] - way[1] * size / 2)
        b = (at[0] + way[0] * size / 2, at[1] + way[1] * size / 2)
        self.out.over.append(rf"\draw[{self.ink(color)}, line width=0pt, -{{Stealth[length={_n(size)}cm, width={_n(size * .72)}cm, inset={_n(size * .2)}cm]}}] {_p(a)} -- {_p(b)};")
        self.heads.append(at)
        self.field.take(_around(*at, size if way[0] else size * .72, size if way[1] else size * .72))

    # ---- circuit ----------------------------------------------------------
    def pins(self, ref: str) -> tuple[str, str]:
        m = _member(self.layout, ref)
        return f"{m.el}.{m.pins[0]}", f"{m.el}.{m.pins[1]}"

    def point(self, pin: str):
        ident, _, name = pin.rpartition(".")
        return _k(self.parts[ident].pins[name])

    def cm(self, p):
        return scaled(p, self.scale)

    def sides(self) -> dict[int, int]:
        """net -> its galvanic side."""
        parent = {n: n for n in self.nets.values()}

        def find(n):
            while parent[n] != n:
                n = parent[n]
            return n
        for ref in branches(self.layout):
            a, b = (self.nets[p] for p in self.pins(ref))
            parent[find(a)] = find(b)
        return {n: find(n) for n in parent}

    def reach(self, pin: str) -> list:
        """The wire from a pin to the first joint or the next pin: points in layout units."""
        path, came = [self.point(pin)], None
        if self.meet[path[0]] > 1:              # another part starts right here: the wire carries the sum of both
            return path
        while True:
            here = path[-1]
            on = [(q, e) for q, e in self.graph.adj.get(here, []) if e != came]
            if len(path) > 1 and (len(on) != 1 or self.at.get(here)) or len(on) != 1:
                return path
            path.append(on[0][0])
            came = on[0][1]

    def spans(self, edges) -> list[list]:
        """Edges joined into straight runs, so that an arch or a corner is drawn once."""
        todo, out = {frozenset((self.graph.edges[e].a, self.graph.edges[e].b)) for e in edges}, []
        links = defaultdict(list)
        for pair in todo:
            a, b = pair
            links[a].append(b)
            links[b].append(a)

        def straight(a, b, c):
            return abs((b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])) < 1e-6 and (b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1]) > 0
        while todo:
            a, b = min(tuple(sorted(pair)) for pair in todo)
            todo.discard(frozenset((a, b)))
            run = [a, b]
            for end in (1, 0):
                while True:
                    p, q = (run[-2], run[-1]) if end else (run[1], run[0])
                    more = next((r for r in links[q] if frozenset((q, r)) in todo and straight(p, q, r)), None)
                    if more is None:
                        break
                    todo.discard(frozenset((q, more)))
                    run.insert(len(run) if end else 0, more)
            out.append([run[0], run[-1]])
        return out

    def leads(self, ref: str) -> list[tuple]:
        """(pin, edge of the symbol) of both ends of a part, in cm."""
        m = _member(self.layout, ref)
        el, fp = self.parts[m.el], self.field.prints[m.el]
        a, b = (self.cm(self.point(p)) for p in self.pins(ref))
        long = math.dist(a, b)
        if long < 1e-6:
            return []
        u = ((b[0] - a[0]) / long, (b[1] - a[1]) / long)
        mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        if el.kind == "transformer":
            box = next((q for q in fp.bodies if q.contains(mid) and q.y1 - q.y0 < long + 1e-6 and q.x0 - 1e-6 <= a[0] <= q.x1 + 1e-6), None)
        else:
            box = fp.extra.get("ink_body") or (fp.bodies[0] if fp.bodies else None)
        if el.kind in SWITCHES:
            half = SWITCH_HALF
        elif "source_radii" in fp.extra:
            half = fp.extra["source_radii"][0 if abs(u[0]) > .5 else 1]
        elif box is None:
            return []
        else:
            half = abs((box.x1 - box.x0) / 2 * u[0]) + abs((box.y1 - box.y0) / 2 * u[1])
        if half * 2 >= long:
            return []
        return [(a, (mid[0] - u[0] * half, mid[1] - u[1] * half)), (b, (mid[0] + u[0] * half, mid[1] + u[1] * half))]


SWITCH_HALF = .24           # cm from the middle of a transistor to the ends of its channel


def branches(layout) -> list[str]:
    """Every branch of the circuit by its mode reference: parts with two pins, and windings."""
    from .layout import branch_pins, windings
    out = []
    for e in layout.elements:
        if e.kind == "transformer":
            out += [f"{e.id}:{w}" for w, *_ in windings(e)]
        elif branch_pins(e.kind):
            out.append(e.id)
    return out


# ---- which parts carry the power ---------------------------------------------------------------------
_RANK = {"V": 0, "vac": 0, "I": 1, "transformer": 2, "L": 2.5}


def _kind(sheet: Sheet, ref: str) -> str:
    return sheet.parts[ref.partition(":")[0]].kind


def _leader(sheet: Sheet, group: str) -> str:
    """The part that stands for parallel ones: a supply or load before a capacitor beside it."""
    refs = [r.strip() for r in group.split("|")]
    return min(refs, key=lambda r: (_RANK.get(_kind(sheet, r), 3 if _kind(sheet, r) in SWITCHES | RECTIFIERS else 4 if _kind(sheet, r) == "R" else 5), r))


@dataclass
class State:
    """One switching state: its loops in the direction of their current, and when it holds."""
    on: list[str]
    loops: list[list[str]]
    main: list[bool]                # the loop belongs to the power path
    spans: list[tuple[float, float]]
    lit: object                     # modes.Lit of these loops

    @property
    def share(self) -> float:
        return sum(b - a for a, b in self.spans)


def states(sheet: Sheet, evidence: Evidence) -> tuple[list[State], set[str]]:
    """(the switching states of the period in order, the branches of the power path)."""
    side = sheet.sides()
    rms = {ref: _rms(evidence.current(ref) or []) for ref in branches(sheet.layout)}
    home = {ref: side[sheet.nets[sheet.pins(ref)[0]]] for ref in rms}
    largest = defaultdict(float)
    for ref, v in rms.items():
        largest[home[ref]] = max(largest[home[ref]], v)
    strong = {ref for ref, v in rms.items() if v >= MAIN_RMS * largest[home[ref]] > 0}
    out, power = [], set()
    for item in evidence.modes:
        loops, main = [], []
        for loop in item["mode"].get("loops") or []:
            names = [(_leader(sheet, str(g))) for g in loop]
            if not any(_kind(sheet, r) in SWITCHES | RECTIFIERS for r in names):
                continue                    # an output capacitor feeding its load
            loops.append(names)
            main.append(all(r.partition(":")[0] + (":" + r.partition(":")[2] if r.partition(":")[2] not in ("", "diode") else "") in strong
                            for r in names))
            if main[-1]:
                power |= {r if _kind(sheet, r) == "transformer" else r.partition(":")[0] for r in names}
        if not loops:
            continue
        try:
            lit = solve(sheet.layout, Mode("state", loops=loops), sheet.report, sheet.graph)
        except ModeError:
            continue
        out.append(State(item["mode"].get("on") or [], loops, main, item["spans"], lit))
    return out, power


def flows(sheet: Sheet, found: list[State]) -> dict[int, set[int]]:
    """wire edge of the power path -> the ways its current runs in the states (+1 is a to b)."""
    out: dict[int, set[int]] = defaultdict(set)
    for state in found:
        for trace in state.lit.traces:
            if trace.loop is None or not state.main[trace.loop]:
                continue
            ways = sheet.graph.orient(trace.edges, trace.sources, trace.sinks)
            for e in trace.edges:
                out[e] |= {ways[e]} if e in ways else {1, -1}
    return out


def by_wiring(sheet: Sheet) -> tuple[set[int], set[str]]:
    """(wire edges, branches) of the power path without a simulation: what still lies on a closed path when the
    capacitors across a port, and the snubbers and clamps they belong to, are taken away."""
    def pair(ref):
        return frozenset(sheet.nets[p] for p in sheet.pins(ref))
    refs = [r for r in branches(sheet.layout) if len(pair(r)) == 2]
    caps = [r for r in refs if _kind(sheet, r) == "C"]
    touching = defaultdict(set)
    for r in refs:
        for n in pair(r):
            touching[n].add(r)
    held, side = {pair(c) for c in caps}, sheet.sides()
    fed = {side[n] for r in refs if _kind(sheet, r) in SOURCES for n in pair(r)}
    windings = {pair(r) for r in refs if _kind(sheet, r) == "transformer"}
    gone = set()
    for r in refs:
        # a resistor and capacitor that a diode charges from a winding on the supply's side: a clamp, not the load
        if _kind(sheet, r) == "R" and pair(r) in held and side[next(iter(pair(r)))] in fed:
            for d in refs:
                if _kind(sheet, d) in RECTIFIERS and len(pair(d) & pair(r)) == 1 and pair(d) ^ pair(r) in windings:
                    gone |= {r, d}

    def cyclic(use):
        """the branches of ``use`` on a closed path"""
        use, before = set(use), None
        while use != before:
            before = set(use)
            count = defaultdict(int)
            for r in use:
                for n in pair(r):
                    count[n] += 1
            use = {r for r in use if all(count[n] > 1 for n in pair(r))}
        return use
    keep, series = cyclic(set(refs) - set(caps) - gone), set()
    # a capacitor the current has to go through (a resonant tank, a SEPIC) stays: without it parts of the path hang loose
    lost = {r for r in set(refs) - set(caps) - gone - keep if _kind(sheet, r) in SWITCHES | RECTIFIERS | {"L", "transformer"}}
    if lost:
        for c in caps:
            if not any(_kind(sheet, r) in SOURCES | {"I", "R"} for r in refs if pair(r) == pair(c)) and lost & cyclic(keep | lost | {c}):
                series.add(c)
        keep = cyclic(set(refs) - set(caps) - gone | series)
    ends = defaultdict(list)
    for r in keep:
        for p in sheet.pins(r):
            ends[sheet.nets[p]].append(sheet.point(p))
    edges: set[int] = set()
    for points in ends.values():
        edges |= sheet.graph.tree(points) or set()
    return edges, keep


# ---- what is drawn ------------------------------------------------------------------------------------
def _own(ref: str, sheet: Sheet) -> str:
    """The name of a part as the figure prints it."""
    label = sheet.parts[ref].label or ref
    return label if "$" in label else rf"$\mathrm{{{label}}}$".replace("_", r"\_")


def _title(names: list[str], sheet: Sheet, word: str) -> str:
    return ", ".join(_own(n, sheet) for n in names) + f" {word}"


def merged(sheet: Sheet, found: list[State]) -> list[State]:
    """States that only differ in a side current, or in a body diode standing in for its channel, are one to the reader."""
    out: list[State] = []
    for state in found:
        gates = {n for n in state.on if _kind(sheet, n) in SWITCHES and not n.endswith(":diode")}
        rest = {n for n in state.on if _kind(sheet, n) in RECTIFIERS and n in {r for l, m in zip(state.loops, state.main) if m for r in l}}
        key = (gates, rest)
        same = next((s for s in out if s.key == key), None)
        if same is None:
            state.key = key
            out.append(state)
            continue
        if sum(state.main) > sum(same.main) or sum(state.main) == sum(same.main) and state.share > same.share:
            state.spans, state.key = same.spans + state.spans, key
            out[out.index(same)] = state
        else:
            same.spans = same.spans + state.spans
    for state in out:
        joined: list[tuple[float, float]] = []
        for a, b in sorted(state.spans):
            if joined and a - joined[-1][1] < .015:
                joined[-1] = (joined[-1][0], max(b, joined[-1][1]))
            else:
                joined.append((a, b))
        state.spans = joined
    return out


class Painter:
    """Puts the accents of one circuit on its sheet."""

    def __init__(self, sheet: Sheet, evidence: Evidence | None, probes: list[dict], factor: float = 1.0, phases=()):
        self.s, self.e, self.probes, self.factor = sheet, evidence, probes, factor
        self.f, self.out = sheet.field, sheet.out
        self.note_pt = max(6.05 / factor, .86 * sheet.prof.font_pt)
        self.tones = sheet.preset.tones
        self.phases = [list(g) for g in phases] if len(phases) > 1 else []
        self.phase = {p: k for k, g in enumerate(self.phases) for p in g}
        self.ends = sheet.meet
        found, self.power = states(sheet, evidence) if evidence and evidence.modes else ([], set())
        self.found = merged(sheet, found)
        self.flow = {e: next(iter(w)) if len(w) == 1 else 0 for e, w in flows(sheet, self.found).items()}
        if not self.flow:
            edges, self.power = by_wiring(sheet)
            for e in sheet.layout.elements:
                if e.kind in MACHINES:
                    for pin in e.pins:
                        path = sheet.reach(f"{e.id}.{pin}")
                        edges |= {next(i for q, i in sheet.graph.adj[a] if q == b) for a, b in zip(path, path[1:])}
            self.power = {r if _kind(sheet, r) == "transformer" else r.partition(":")[0] for r in self.power}
            self.flow = {e: 0 for e in edges}
        swing = [self.flow.get(e, 0) for ref in self.power if _kind(sheet, ref) in ("L", "transformer") for p in sheet.pins(ref)
                 for _, e in sheet.graph.adj.get(sheet.point(p), ()) if e in self.flow]
        self.alternating = bool(self.found) and not self.phases and any(v == 0 for v in swing)
        self.shown, self.curves_drawn, self.rounds = None, 0, 0
        self.said_names = {self._plain(t) for t in [e.label or "" for e in sheet.layout.elements] + [a.text or "" for a in sheet.layout.annotations]}

    @staticmethod
    def _plain(text: str) -> str:
        return re.sub(r"\\(?:mathrm|mathit|text|rm|boldsymbol)\b|[\s{}$]", "", text)

    def miss(self, what: str, worth: float, points) -> None:
        self.out.left_out.append(what)
        if points:
            xs, ys = [p[0] for p in points], [p[1] for p in points]
            self.out.wishes.append((worth, Box(min(xs), min(ys), max(xs), max(ys))))

    # ---- conductors ---------------------------------------------------
    def conductors(self) -> None:
        s, tones = self.s, self.tones
        plain, painted = set(self.flow), {}
        if self.alternating:
            both = [m for m in self.found if any(m.main)]
            named = [(p, r) for p, r, _ in self.measured()]
            self.shown = max(both, key=lambda m: (sum(m.main), round(m.share, 2), sum(self.way(r, m) == self.reference(p, r) for p, r in named),
                                                  -self.found.index(m)))
            sides = s.sides()
            roots = []
            for trace in self.shown.lit.traces:
                if trace.loop is None or not self.shown.main[trace.loop]:
                    continue
                for ref in self.shown.loops[trace.loop]:
                    r = sides[s.nets[s.pins(ref)[0]]]
                    if r not in roots:
                        roots.append(r)
            fed = {sides[s.nets[p]] for r in branches(s.layout) if _kind(s, r) in SOURCES for p in s.pins(r)}
            roots.sort(key=lambda r: r not in fed)
            self.side_tone = {r: tones[min(k, 2)] for k, r in enumerate(roots)}
            for trace in self.shown.lit.traces:
                if trace.loop is None or not self.shown.main[trace.loop]:
                    continue
                tone = self.side_tone[sides[s.nets[s.pins(self.shown.loops[trace.loop][0])[0]]]]
                for e in trace.edges:
                    painted[e] = tone.line
            self.shown_parts = {r if _kind(s, r) == "transformer" else r.partition(":")[0] for l, m in zip(self.shown.loops, self.shown.main) if m for r in l}
        elif self.phases:
            for ref in self.power:
                k = self.phase.get(ref.partition(":")[0])
                if k is None or _kind(s, ref) in SWITCHES or _kind(s, ref) == "C":
                    continue
                for pin in s.pins(ref):
                    path = s.reach(pin)
                    for a, b in zip(path, path[1:]):
                        e = next((e for q, e in s.graph.adj[a] if q == b), None)
                        if e in self.flow:
                            painted[e] = tones[k % 3].line
            for e in s.layout.elements:                 # the lines of a machine belong to the leg that feeds them
                for pin in e.pins if e.kind in MACHINES else ():
                    legs = {k for q, k in self.phase.items() for end in s.parts[q].pins if s.nets.get(f"{q}.{end}") == s.nets.get(f"{e.id}.{pin}")}
                    path = s.reach(f"{e.id}.{pin}")
                    for a, b in zip(path, path[1:]) if len(legs) == 1 else ():
                        painted[next(i for q, i in s.graph.adj[a] if q == b)] = tones[min(legs) % 3].line
                    start = s.cm(s.point(f"{e.id}.{pin}"))
                    for p, q in self.f.prints[e.id].leads if len(legs) == 1 else ():
                        if min(math.dist(p, start), math.dist(q, start)) < .02:
                            s.lead(p, q, tones[min(legs) % 3].line, PHASE_PT)
        self.painted = painted
        thin = 1.0 if self.alternating else HEAVY_PT
        for a, b in s.spans([e for e in plain if e not in painted and s.graph.edges[e].wire >= 0]):
            s.conductor([a, b], "black", thin)
        for color in dict.fromkeys(painted.values()):
            for a, b in s.spans([e for e, c in painted.items() if c == color and s.graph.edges[e].wire >= 0]):
                s.conductor([a, b], color, PHASE_PT)
        for ref in sorted(self.power):
            own = self.lead_ink(ref)
            for p, q in s.leads(ref):
                s.lead(p, q, own, PHASE_PT if own != "black" else thin)

    def lead_ink(self, ref: str) -> str:
        """The colour of a part's own two leads."""
        if self.alternating:
            return self.side_tone[self.s.sides()[self.s.nets[self.s.pins(ref)[0]]]].line if ref in self.shown_parts else "black"
        k = self.phase.get(ref.partition(":")[0])
        return "black" if k is None or _kind(self.s, ref) in SWITCHES | {"C"} else self.tones[k % 3].line

    def plates(self) -> None:
        """A grey plate under every transistor and diode of the power path, or under none."""
        plates = []
        for e in self.s.layout.elements:
            if e.id not in self.power or e.kind not in SWITCHES | RECTIFIERS:
                continue
            body = self.f.prints[e.id].bodies[0]
            b = Box(body.x0 - .07, body.y0 - .07, body.x1 + .07, body.y1 + .07)
            if any(b.overlaps(x) for i, q in self.f.prints.items() if i != e.id for x in (*q.bodies, *q.labels)):
                return                              # some with and some without would look like a difference between them
            plates.append(b)
        self.out.under += [rf"\fill[black!13, rounded corners=.08cm] {_p((b.x0, b.y0))} rectangle {_p((b.x1, b.y1))};" for b in plates]

    # ---- current arrows -------------------------------------------------
    def straight(self) -> list[tuple]:
        """(from, to) in cm of every directed straight run of the power path, in the direction of its current."""
        g, out = self.s.graph, []
        ways = self._shown_ways() if self.alternating else self.flow
        for sign in (1, -1):
            for axis in (0, 1):
                edges = [e for e, w in ways.items() if w and g.edges[e].wire >= 0 and (abs(g.edges[e].a[1] - g.edges[e].b[1]) < 1e-6) == (axis == 0)
                         and ((g.edges[e].b[axis] - g.edges[e].a[axis]) * w > 0) == (sign > 0)]
                for a, b in self.s.spans(edges):
                    p, q = sorted((self.s.cm(a), self.s.cm(b)), key=lambda r: r[axis] * sign)
                    out.append((p, q))
        return out

    def _shown_ways(self) -> dict[int, int]:
        out = {}
        for trace in self.shown.lit.traces:
            if trace.loop is not None and self.shown.main[trace.loop]:
                ways = self.s.graph.orient(trace.edges, trace.sources, trace.sinks)
                out |= {e: ways.get(e, 0) for e in trace.edges}
        return out

    def ink_at(self, p, q) -> str:
        """The colour of the conductor p-q (cm)."""
        g, mid = self.s.graph, ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
        for e, color in self.painted.items():
            a, b = self.s.cm(g.edges[e].a), self.s.cm(g.edges[e].b)
            if min(a[0], b[0]) - .01 <= mid[0] <= max(a[0], b[0]) + .01 and min(a[1], b[1]) - .01 <= mid[1] <= max(a[1], b[1]) + .01:
                return color
        return "black"

    def tone_of(self, ref: str) -> str:
        """The colour of a quantity at a part: its phase; in a circuit with one switch what conducts with it; else the terminals'."""
        part = ref.partition(":")[0]
        if part in self.phase:
            return self.tones[self.phase[part] % 3].line
        if self.alternating:
            side = self.s.sides().get(self.s.nets[self.s.pins(ref)[0]])
            return self.side_tone[side].line if side in self.side_tone else self.tones[2].line
        if self.phases:
            return self.s.preset.ink
        if _kind(self.s, ref) in ("V", "vac", "I", "R", "C"):
            return self.tones[0].line
        for k, state in enumerate(self.states3()):
            if any(ref in l for l, m in zip(state.loops, state.main) if m):
                return self.tones[1 + k].line if k < 2 else self.tones[0].second
        return self.tones[0].line

    def states3(self) -> list[State]:
        return [m for m in self.found if m.share >= STATE_SHARE and any(m.main)][:STATES]

    def measured(self) -> list[tuple[dict, str, str]]:
        """(probe, branch it reads, printed name) of the measured currents."""
        from .overview_content import _measured_name
        out = []
        for p in self.probes:
            if p.get("kind") != "current" or p.get("element") not in self.s.parts:
                continue
            ref = p["element"]
            if _kind(self.s, ref) == "transformer":
                wound = {"primary": "p", "secondary": "s", "upper": "s1", "lower": "s2", None: "p"}.get(p.get("winding"), p.get("winding"))
                ref = f"{ref}:{wound}"
            try:
                self.s.pins(ref)
            except ModeError:
                continue
            out.append((p, ref, p.get("label") or _measured_name(p["name"])))
        return out

    def visible(self, ref: str, i: int) -> list[tuple]:
        """(from, to, wire edge) in cm along the wire at the i-th pin of a part, from its symbol to the first joint."""
        s, g = self.s, self.s.graph
        nodes = s.reach(s.pins(ref)[i])
        if self.ends[nodes[0]] > 1 and len(nodes) > 1:
            return []                   # another branch ends here: the wire carries the sum
        edges = [next((e for r, e in g.adj[a] if r == b), None) for a, b in zip(nodes, nodes[1:])]
        points = [s.cm(p) for p in nodes]
        lead = s.leads(ref)
        if lead:
            start = lead[i][1]
            if edges and abs((points[1][0] - start[0]) * (points[0][1] - start[1]) - (points[1][1] - start[1]) * (points[0][0] - start[0])) < 1e-6:
                points[0] = start
            elif not edges:             # the pin stands on a joint: only the symbol's own lead is left
                return [(start, points[0], None)]
        return [(p, q, e) for p, q, e in zip(points, points[1:], edges)]

    def way(self, ref: str, state: State | None = None) -> int:
        """+1: the current of a branch runs from its first pin to its second, -1: back, 0: it alternates or is unknown."""
        values, state = self.e.current(ref) if self.e else None, state or self.shown
        if values and state:
            n = len(values) - 1
            values = [v for k, v in enumerate(values) if any(a <= k / n <= b for a, b in state.spans)] or values
        return 0 if not values or abs(_mean(values)) <= DC_SHARE * _rms(values) else 1 if _mean(values) > 0 else -1

    def reference(self, probe: dict, ref: str) -> int:
        """The way in which a measured current counts as positive.  What a source gives off is counted from its positive end."""
        read, through = self.e.probe(probe["name"]) if self.e else None, self.e.current(ref) if self.e else None
        if _kind(self.s, ref) in SOURCES or not read or not through:
            return 1
        return 1 if sum(a * b for a, b in zip(read, through)) >= 0 else -1

    def currents(self) -> None:
        """A head with its name on the wire at each measured current of the power path."""
        s, done = self.s, set()
        for probe, ref, name in self.measured():
            if ref not in self.power or ref in done or self._plain(name) in self.said_names:
                continue
            reference = self.reference(probe, ref)
            if self.way(ref) == -reference:
                continue                                    # a named arrow says which way is positive: never against the current
            runs = [(p, q, -reference if i == 0 else reference, .8 * (i and _kind(s, ref) in SOURCES) - .15 * n)
                    for i in (0, 1) for n, (p, q, e) in enumerate(self.visible(ref, i)) if e is None or e in self.flow]
            if self.named(runs, name, lambda at, ref=ref: self.lead_ink(ref) if self.alternating or self.phases else self.ink_of_run(at)):
                done.add(ref)
        for pin, name in self.machine_currents():
            nodes = s.reach(pin)
            points = [s.cm(p) for p in nodes]
            self.named([(p, q, -1, 0.0) for p, q in zip(points, points[1:])], name, lambda at: self.ink_at(at, at))

    def named(self, runs, name: str, ink) -> bool:
        """A head with its name on the best of some pieces of wire: (from, to, +1 with or -1 against that direction, bonus)."""
        s, size, best = self.s, HEAD_CM, None
        tw, th = text_size(name, s.prof.font_pt)
        for p, q, along, bonus in runs:
            long = math.dist(p, q)
            if long < size + .12:
                continue
            way = ((q[0] - p[0]) / long * along, (q[1] - p[1]) / long * along)
            level = abs(way[0]) > .5
            for k in range(1, 20):
                at = (p[0] + (q[0] - p[0]) * k / 20, p[1] + (q[1] - p[1]) * k / 20)
                if min(k, 20 - k) / 20 * long < size / 2 + .06 or \
                        not self.f.clear_on(_around(*at, size if level else size * .72, size * .72 if level else size), p, q):
                    continue
                for side in (1, -1):
                    spot = _around(at[0], at[1] + side * (size * .36 + th / 2 + .01), tw, th) if level else \
                        _around(at[0] + side * (size * .36 + tw / 2 + .06), at[1], tw, th)
                    if not self.f.free(spot, .03):
                        continue
                    score = bonus - .6 * (not level) + min(long, 1.5) * .4 - abs(k / 20 - .5) * .8 + .25 * (side > 0)
                    if best is None or score > best[0]:
                        best = (score, at, way, spot)
        if best is None:
            self.miss(f"电流 {name} 的箭头（线旁放不下）", NAMED, [r for p, q, *_ in runs for r in (p, q)])
            return False
        _, at, way, spot = best
        self.out.worth += NAMED
        s.head(at, way, ink(at), size)
        self.out.over.append(s.text(name, ((spot.x0 + spot.x1) / 2, (spot.y0 + spot.y1) / 2)))
        self.f.take(spot)
        return True

    def machine_currents(self) -> list[tuple[str, str]]:
        """(terminal, printed name) of the measured phase currents of a machine; they count as positive into it."""
        from .overview_content import _measured_name
        out = []
        for p in self.probes:
            part, phase = self.s.parts.get(p.get("element")), str(p.get("quantity") or "")
            if part is not None and p.get("kind") == "motor" and re.fullmatch("i[a-c]", phase) and phase[1] in part.pins:
                out.append((f"{part.id}.{phase[1]}", p.get("label") or _measured_name(p["name"])))
        return out

    def between_phases(self) -> None:
        """Bent arrows from phase to phase on the ac side of a three-phase circuit: the line voltages."""
        from .overview_content import _measured_name
        s = self.s
        # only the wires at the live ends of the ac sources, or of a machine: behind an inductor the voltage is another one
        live, levels = {}, self.levels()
        for e in s.layout.elements:
            if e.kind in MACHINES:
                ends = {pin: s.nets.get(f"{e.id}.{pin}") for pin in e.pins}
                live = {k: n for n in ends.values() for q, k in self.phase.items() if any(s.nets.get(f"{q}.{p}") == n for p in s.parts[q].pins)}
        sources = [e for e in s.layout.elements if e.kind == "vac" and e.id in self.phase]
        times = Counter(s.nets[p] for e in sources for p in s.pins(e.id))
        for e in sources:
            free = [s.nets[p] for p in s.pins(e.id) if times[s.nets[p]] == 1]
            if len(free) == 1:
                live[self.phase[e.id]] = free[0]
        if len(self.phases) != 3 or len(live) != 3:
            return
        wires = {k: levels.get(live[k], []) for k in range(3)}
        if not all(wires.values()):
            return
        for one, two, name in ((0, 1, "v_{ab}"), (1, 2, "v_{bc}")):         # one name for one quantity
            if self._plain(name) in self.said_names:
                self.out.left_out.append(f"电源侧线电压 $v_{{ab}}$、$v_{{bc}}$ 的弯箭头（图上已经写着 ${name}$）")
                return
            same = next((p for p in self.probes if p.get("kind") == "voltage" and self._plain(p.get("label") or _measured_name(p["name"])) == self._plain(name)), None)
            if same is not None:
                if {s.nets.get(same.get("positive")), s.nets.get(same.get("negative"))} != {live[one], live[two]}:
                    self.out.left_out.append(f"电源侧线电压 $v_{{ab}}$、$v_{{bc}}$ 的弯箭头（${name}$ 已经是测点 {same['name']} 的名字，量的是别处的电压；给测点换个显示名就能画）")
                return
        found = {}
        for name, uppers, lowers in (("ab", wires[0], wires[1]), ("bc", wires[1], wires[2])):
            (w, h), best = text_size(f"$v_{{{name}}}$", s.prof.font_pt), None
            for one in uppers:
                for two in lowers:
                    lo, hi, d = max(one[1], two[1]) + .15, min(one[2], two[2]) - .15, 1 if one[0] > two[0] else -1
                    y0, y1, middle = one[0] - d * .13, two[0] + d * .13, (one[0] + two[0]) / 2
                    if abs(y0 - y1) < .45:
                        continue
                    for k in range(int((hi - lo) / .05) + 1):
                        x = lo + k * .05
                        if self.f.free(Box(x - .05, min(y0, y1) + .03, x + .3, max(y0, y1) - .03), 0) and self.f.free(_around(x + .36 + w / 2, middle, w, h), .02):
                            best = max(best or (x, y0, y1, middle), (x, y0, y1, middle))        # nearest to the ac side
            if best is None:                # both or none: one alone would look like a special pair
                spans = [w for group in wires.values() for w in group]
                self.miss("线电压 $v_{ab}$、$v_{bc}$ 的弯箭头（两相导线之间没有空地方）", VOLT,
                          [(max(min(w[1] for w in group) for group in wires.values()), spans[0][0]), (min(max(w[2] for w in group) for group in wires.values()), spans[0][0])])
                return
            found[name] = (*best, w)
        for name, (x, y0, y1, middle, w) in found.items():
            turn = "left" if y0 > y1 else "right"
            self.out.over.append(rf"\draw[{s.ink(s.preset.ink)}, line width=1.15pt, -{{Stealth[length=.21cm, width=.17cm]}}] {_p((x, y0))} to[bend {turn}=42] {_p((x, y1))};")
            self.out.over.append(s.text(f"$v_{{{name}}}$", (x + .36, middle), anchor="west"))
            self.f.take(Box(x - .05, min(y0, y1), x + .36 + w, max(y0, y1)))
        self.out.worth += VOLT

    def power_flow(self) -> None:
        """P over the transformer of a bridge converter, from the side whose source delivers."""
        s, cores = self.s, [e for e in self.s.layout.elements if e.kind == "transformer"]
        if not self.alternating or len(cores) != 1 or self.e is None or {"p1", "s1"} - set(cores[0].pins):
            return
        sides = s.sides()
        gives = {sides[s.nets[s.pins(r)[0]]] for r in branches(s.layout) if _kind(s, r) == "V"
                 and (v := self.e.current(r)) and abs(_mean(v)) > DC_SHARE * _rms(v) and _mean(v) > 0}
        first, second = sides[s.nets[f"{cores[0].id}.p1"]], sides[s.nets[f"{cores[0].id}.s1"]]
        if first == second or len(gives) != 1 or not gives & {first, second}:
            return
        a, b = s.cm(cores[0].pins["p1"]), s.cm(cores[0].pins["s1"])
        w, h = text_size("$P$", s.prof.font_pt)
        middle, top = (a[0] + b[0]) / 2, max(a[1], b[1], *(q.y1 for q in (*self.f.prints[cores[0].id].bodies, *self.f.prints[cores[0].id].labels)))
        for half in (1.0, .85, .7):
            for k in range(12):
                y = top + .12 + k * .05
                if self.f.free(Box(middle - half, y, middle + half, y + .3 + h), .03):
                    ends = ((middle - half, y), (middle + half, y))
                    p, q = ends if (gives == {first}) == (a[0] < b[0]) else ends[::-1]
                    self.out.over.append(rf"\draw[{s.ink(self.tones[2].line)}, line width=1.5pt, -{{Stealth[length=.24cm, width=.19cm]}}] {_p(p)} to[bend {'left' if p[0] < q[0] else 'right'}=24] {_p(q)};")
                    self.out.over.append(s.text("$P$", (middle, y + .26), anchor="south"))
                    self.f.take(Box(middle - half, y, middle + half, y + .3 + h))
                    self.out.worth += VOLT
                    return
        self.out.left_out.append("功率方向 $P$ 的箭头（变压器上方没有空地方）")

    def more_heads(self) -> None:
        """Heads without a name on the long straight runs whose current has one direction."""
        s, size = self.s, HEAD_CM * .93
        for p, q in sorted(self.straight(), key=lambda r: -math.dist(*r)):
            long = math.dist(p, q)
            if long < .9:
                continue
            way = ((q[0] - p[0]) / long, (q[1] - p[1]) / long)
            level = abs(way[0]) > .5
            spots = [(p[0] + (q[0] - p[0]) * k / 24, p[1] + (q[1] - p[1]) * k / 24) for k in range(2, 23)]
            spots = [at for at in spots if all(math.dist(at, h) > (2.3 if abs(at[0] - h[0]) < .05 or abs(at[1] - h[1]) < .05 else 1.0) for h in s.heads) and min(math.dist(at, p), math.dist(at, q)) > size / 2 + .1
                     and self.f.clear_on(_around(*at, size * 1.3 if level else size * .8, size * .8 if level else size * 1.3), p, q)]
            if spots:
                mid = ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
                at = min(spots, key=lambda r: math.dist(r, mid))
                s.head(at, way, self.ink_of_run(at), size)

    def ink_of_run(self, at) -> str:
        """Black conductors carry heads in the colour of the state that uses them, or of both."""
        color = self.ink_at(at, at)
        if color != "black" or self.phases or self.alternating:
            return color
        g, users = self.s.graph, []
        for k, state in enumerate(self.states3()):
            for trace in state.lit.traces:
                if trace.loop is not None and state.main[trace.loop]:
                    for e in trace.edges:
                        a, b = self.s.cm(g.edges[e].a), self.s.cm(g.edges[e].b)
                        if min(a[0], b[0]) - .01 <= at[0] <= max(a[0], b[0]) + .01 and min(a[1], b[1]) - .01 <= at[1] <= max(a[1], b[1]) + .01:
                            users.append(k)
        users = sorted(set(users))
        return self.tones[1 + users[0]].line if len(users) == 1 and users[0] < 2 else self.tones[0].line

    # ---- loops ------------------------------------------------------------
    def polygon(self, state: State, index: int) -> list[tuple[float, float]] | None:
        """The closed way of one loop in cm, in the direction of its current."""
        from .mode_paths import _chains, loop_pieces
        pieces, _ = loop_pieces(self.s.layout, self.s.nets, self.s.graph, state.lit, state.loops, set())
        shut = [c for c, closed in _chains(pieces[index]) if closed]
        return [self.s.cm(p.a) for p in max(shut, key=len)] if shut else None

    def meshes(self) -> None:
        """A round arrow in every loop of every switching state: "S on" with the loop its current takes."""
        shown = self.states3()
        if self.alternating or self.phases or not shown:
            return
        moving = {n for m in shown for n in m.key[0]}
        moving = [n for n in sorted(moving) if not all(n in m.key[0] for m in shown)]
        for k, state in enumerate(shown):
            on = [n for n in moving if n in state.key[0]]
            name = _title(on, self.s, "on") if on else _title(moving, self.s, "off") if moving else ""
            tone = self.tones[1 + k] if k < 2 else self.tones[0]
            todo = sorted((i for i, m in enumerate(state.main) if m), key=lambda i: -len(state.loops[i]))
            for i in todo:
                shape = self.polygon(state, i)
                spot = self._round(shape, name) if shape else None
                if spot is None:
                    self.miss(f"{'、'.join(state.loops[i])} 这条回路的弯箭头（回路里没有空地方）", MESH, shape or [])
                    continue
                self.out.worth += MESH
                self.rounds += 1
                x, y, rx, ry = spot
                turn = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(shape, shape[1:] + shape[:1]))
                a0, a1 = (215, -75) if turn < 0 else (-35, 255)
                self.out.over.append(rf"\draw[{self.s.ink(tone.line)}, line width=1.3pt, -{{Stealth[length=.24cm, width=.19cm]}}] {_p((x, y))} ++({a0}:{_n(rx)}cm and {_n(ry)}cm) "
                                     rf"arc[start angle={a0}, end angle={a1}, x radius={_n(rx)}cm, y radius={_n(ry)}cm];")
                self.out.over.append(self.s.text(name.replace(" ", "~"), (x, y), tone.text, bold=True, size=max(6.05 / self.factor, .92 * self.s.prof.font_pt)))
                self.f.take(_around(x, y, 2 * rx + .2, 2 * ry + .2))

    def _round(self, shape, name):
        """(x, y, rx, ry): the largest free ellipse of the loop, not smaller than its words need."""
        tw, th = text_size(name, max(6.05 / self.factor, .92 * self.s.prof.font_pt))
        xs, ys = [p[0] for p in shape], [p[1] for p in shape]
        best = None
        wide = ((.84, .6), (.76, .56), (.72, .46)) if tw / 2 + .06 > .64 * .97 else ()        # two names need more than a circle
        for rx, ry in (*wide, (.64, .64), (.6, .5), (.54, .54), (.58, .42), (.5, .46), (.5, .38), (.44, .4)):
            if tw / 2 + .06 > rx * .97:
                continue
            w, h = 2 * rx + .16, 2 * ry + .16
            nx, ny = int((max(xs) - min(xs) - w) / .1), int((max(ys) - min(ys) - h) / .1)
            for i in range(nx + 1):
                for j in range(ny + 1):
                    x, y = min(xs) + w / 2 + i * .1, min(ys) + h / 2 + j * .1
                    if not _inside((x, y), shape) or not self.f.free(_around(x, y, w, h), .04):
                        continue
                    score = -abs(x - (min(xs) + max(xs)) / 2) - .8 * abs(y - (min(ys) + max(ys)) / 2)
                    if best is None or score > best[0]:
                        best = (score, x, y, rx, ry)
            if best:
                return best[1:]
        return None

    def turns(self) -> None:
        """At a phase's switching node: the ways its current comes from, or goes to, one after the other."""
        if not self.phases:
            return
        s, g = self.s, self.s.graph
        for ref in sorted(self.power):
            k = self.phase.get(ref.partition(":")[0])
            if k is None or _kind(s, ref) != "L":
                continue
            for pin in s.pins(ref):
                path = s.reach(pin)
                node = path[-1]
                if len(path) < 2:
                    continue
                out = next((e for q, e in g.adj[node] if q == path[-2]), None)
                arms = [(q, e) for q, e in g.adj[node] if e != out and e in self.flow]
                if len(arms) != 2 or out not in self.flow or not self.flow[out] or not all(self.flow[e] for _, e in arms):
                    continue
                away = self.flow[out] * (1 if g.edges[out].a == node else -1) > 0
                if not all((self.flow[e] * (1 if g.edges[e].a == node else -1) > 0) != away for _, e in arms):
                    continue
                c, o = s.cm(node), s.cm(path[-2])
                u = _unit(c, o)
                for q, _ in arms:
                    v = _unit(c, s.cm(q))
                    if abs(u[0] * v[0] + u[1] * v[1]) > .1:
                        continue
                    self._quarter(c, u, v, math.dist(c, o), math.dist(c, s.cm(q)), away, self.tones[k % 3].line, ref)

    def _quarter(self, c, u, v, long_u, long_v, away, color, ref) -> None:
        gap = .19
        for reach_u, reach_v in ((.95, .85), (.75, .7), (.6, .6), (.5, .5)):
            a = (c[0] + v[0] * gap + u[0] * reach_u, c[1] + v[1] * gap + u[1] * reach_u)
            b = (c[0] + v[0] * gap + u[0] * gap, c[1] + v[1] * gap + u[1] * gap)
            d = (c[0] + u[0] * gap + v[0] * reach_v, c[1] + u[1] * gap + v[1] * reach_v)
            if reach_u > long_u + .05 or reach_v > long_v + .3:
                continue
            legs = [Box(min(p[0], q[0]) - .05, min(p[1], q[1]) - .05, max(p[0], q[0]) + .05, max(p[1], q[1]) + .05) for p, q in ((a, b), (b, d))]
            if not all(self.f.free(x, .0) for x in legs):
                continue
            pts = (d, b, a) if away else (a, b, d)
            self.out.over.append(rf"\draw[{self.s.ink(color)}, line width=1.15pt, rounded corners=.18cm, -{{Stealth[length=.21cm, width=.17cm]}}] " + " -- ".join(map(_p, pts)) + ";")
            self.f.take(*legs)
            self.out.worth += TURN
            return
        self.out.left_out.append(f"{ref} 桥臂中点旁的转弯箭头（放不下）")


    # ---- voltages -----------------------------------------------------------
    def levels(self) -> dict[int, list[tuple[float, float, float]]]:
        """net -> its level wires as (height, from, to) in cm."""
        g, net = self.s.graph, {}
        for pin, n in self.s.nets.items():
            if pin.rpartition(".")[0] not in self.s.parts:
                continue
            todo = [self.s.point(pin)]
            while todo:
                at = todo.pop()
                if at in net:
                    continue
                net[at] = n
                todo += [q for q, e in g.adj.get(at, ()) if g.edges[e].wire >= 0]
        out = defaultdict(list)
        for a, b in self.s.spans([i for i, e in enumerate(g.edges) if e.wire >= 0 and abs(e.a[1] - e.b[1]) < 1e-6]):
            p, q = self.s.cm(a), self.s.cm(b)
            if a in net:
                out[net[a]].append((p[1], min(p[0], q[0]), max(p[0], q[0])))
        return out

    def voltages(self) -> None:
        """A long arrow from + to - between the two nets of every measured voltage."""
        from .overview_content import _measured_name
        s, levels = self.s, self.levels()
        signs = [scaled(a.at, s.scale) for a in s.layout.annotations if self._plain(a.text or "") == "+"]
        for probe in self.probes:
            plus, minus = probe.get("positive"), probe.get("negative")
            if probe.get("kind") != "voltage" or plus not in s.nets or minus not in s.nets or s.nets[plus] == s.nets[minus]:
                continue
            name = probe.get("label") or _measured_name(probe["name"])
            tw, th = text_size(name, s.prof.font_pt)
            a, b = s.cm(s.point(plus)), s.cm(s.point(minus))
            part = plus.rpartition(".")[0]
            if any(math.dist(at, a) < 1.6 for at in signs):
                continue                                                # the drawing shows its polarity already
            home, found = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2), []

            def try_at(x, y0, y1, cost, wires=()):
                """x: where the arrow stands; y0: height of +"""
                low, high = min(y0, y1) + .13, max(y0, y1) - .13
                if high - low < th + .75 or not self.f.free(Box(x - .05, low, x + .05, high), .05):
                    return
                if any(not self.f.free(Box(min(p, q), y - .02, max(p, q), y + .02), .02) for p, q, y in wires):
                    return
                for t in (.5, .4, .6, .3, .7):
                    y = low + (high - low) * t
                    if self.f.free(_around(x, y, tw + .06, th), .03):
                        break
                else:
                    return
                d = 1 if y1 > y0 else -1
                for side in (1, -1):
                    ends = [_around(x + .2 * side, v, .2, .2) for v in (y0 + d * .27, y1 - d * .27)]
                    if all(self.f.free(e, .0) for e in ends):
                        found.append((cost, x, y0 + d * .13, y1 - d * .13, y, side, wires))
                        return
            for ya, xa0, xa1 in levels.get(s.nets[plus], ()):
                for yb, xb0, xb1 in levels.get(s.nets[minus], ()):
                    lo, hi = max(xa0, xb0) + .15, min(xa1, xb1) - .15
                    for k in range(int((hi - lo) / .05) + 1):
                        x = lo + k * .05
                        try_at(x, ya, yb, abs(x - home[0]) + .15 * abs(abs(ya - yb) - abs(a[1] - b[1])))
            if abs(a[0] - b[0]) < 1e-6 and abs(a[1] - b[1]) > .8:       # beside the part itself, with two thin lines to its ends
                for k in range(8, 50):
                    for side in (1, -1):
                        x = a[0] + side * k * .05
                        ends = tuple((a[0] + side * .07, x + side * .1, y) for y in (a[1], b[1]))
                        outside = x > self.f.box.x1 or x < self.f.box.x0
                        try_at(x, a[1], b[1], k * .05 + .4 + .8 * outside, ends)
            if not found:
                self.miss(f"电压 {name} 的箭头（两条线之间没有空地方）", VOLT, [a, b])
                continue
            _, x, y0, y1, y, side, wires = min(found)
            self.out.worth += VOLT
            ink = self.volt_tone(part)
            for p, q, level in wires:
                self.out.over.append(rf"\draw[black!45, line width=.35pt] {_p((p, level))} -- {_p((q, level))};")
                self.f.take(Box(min(p, q), level - .02, max(p, q), level + .02))
            d = 1 if y1 > y0 else -1
            self.out.over.append(rf"\draw[{s.ink(ink)}, line width=1.15pt, -{{Stealth[length=.25cm, width=.2cm]}}] {_p((x, y0))} -- {_p((x, y1))};")
            self.out.over.append(rf"\node[fill=white, inner sep=1.2pt] at {_p((x, y))} {{{name}}};")
            for sign, v in (("+", y0 + d * .14), ("-", y1 - d * .14)):
                self.out.over.append(rf"\node[{s.ink(ink)}, inner sep=0pt] at {_p((x + .2 * side, v))} {{$\boldsymbol{sign}$}};")
            self.f.take(Box(x - .06, min(y0, y1), x + .06, max(y0, y1)), _around(x, y, tw + .06, th),
                        *(_around(x + .2 * side, v, .2, .2) for v in (y0 + d * .14, y1 - d * .14)))

    def volt_tone(self, part: str) -> str:
        if part in self.phase:
            return self.tones[self.phase[part] % 3].line
        if self.phases:
            return self.s.preset.ink
        kind = self.s.parts[part].kind
        if self.alternating:
            return self.tone_of(f"{part}:p") if kind == "transformer" else self.s.preset.ink if kind in SOURCES | {"I", "R", "C"} else self.tones[2].line
        return self.tones[0].second if kind in SWITCHES | RECTIFIERS else self.tones[0].line

    # ---- small curves ---------------------------------------------------------
    def curves(self) -> list[dict]:
        """What is worth a small curve: measured quantities that move within the period, alike ones of all phases together."""
        from .overview_content import _measured_name
        if self.e is None:
            return []
        out, groups = [], {}
        for order, probe in enumerate(self.probes):
            values, before = self.e.probe(probe.get("name", "")), self.e.probe(probe.get("name", ""), earlier=True)
            if probe.get("kind") not in ("current", "voltage") or not values:
                continue
            top = max(map(abs, values))
            if not top or max(values) - min(values) < .15 * top:
                continue
            part = (probe.get("element") or probe.get("positive", "")).partition(".")[0]
            if part not in self.s.parts or probe["kind"] == "current" and self.s.parts[part].kind == "C":
                continue
            name = probe.get("label") or _measured_name(probe["name"])
            kind, k = self.s.parts[part].kind, self.phase.get(part)
            if k is not None:
                group = groups.setdefault((probe["kind"], kind), {"lines": [], "parts": [], "kind": probe["kind"], "rank": (0, order)})
                group["lines"].append((values, self.tones[k % 3].line, str(k + 1), name, before))
                group["parts"].append(part)
                continue
            if probe["kind"] == "current":
                ref = next((r for p, r, _ in self.measured() if p is probe), part)
                if self.reference(probe, ref) == 1 and kind in SOURCES and _mean(values) < 0:
                    values, before = [-v for v in values], before and [-v for v in before]
                ink = self.ink_of_curve(ref)
            else:
                ink = self.volt_tone(part)
            rank = 1 if probe["kind"] == "current" and part in {p.partition(":")[0] for p in self.power} and kind not in SOURCES else \
                2 if kind in SWITCHES | {"transformer"} else 4
            out.append({"lines": [(values, ink, "", name, before)], "parts": [part], "kind": probe["kind"], "rank": (rank, order)})
        for group in groups.values():
            if len(group["lines"]) == len(self.phases):
                out.append(group)
            else:
                out += [{**group, "lines": [line], "parts": [p], "rank": (3, group["rank"][1])} for line, p in zip(group["lines"], group["parts"])]
        kept: list[dict] = []
        for curve in sorted(out, key=lambda c: c["rank"]):
            mine = np.array(curve["lines"][0][0])
            if len(curve["lines"]) > 1 or not any(q["kind"] == curve["kind"] and _alike(mine, np.array(line[0])) for q in kept for line in q["lines"]):
                kept.append(curve)
        return kept

    def ink_of_curve(self, ref: str) -> str:
        if self.alternating or self.phases:
            return self.tone_of(ref)
        users = [k for k, m in enumerate(self.states3()) if any(ref in l for l, main in zip(m.loops, m.main) if main)]
        return self.tones[1 + users[0]].line if len(users) == 1 and users[0] < 2 else self.tones[0].line

    def waves(self, most: int = 4) -> None:
        """Small curves of a period or two, each near its part, over the shaded interval of the first switching state."""
        curves, s = self.curves(), self.s
        spans, tint = [], ""
        if self.alternating and self.shown:
            spans, tint = self.shown.spans, self.tones[0].tint
        elif not self.phases and self.states3():
            spans, tint = self.states3()[0].spans, self.tones[1].tint
        begin = (spans[0][0] - .08) % 1 if spans else 0.0
        room = self.note_pt
        for curve in curves:
            if most <= 0:
                break
            many = len(curve["lines"]) > 1
            title = "" if many else curve["lines"][0][3]
            tw, th = text_size(title or "1", room)
            best = None
            for w, h in ((1.9, .7), (1.6, .62), (1.35, .58), (1.1, .52), (.95, .48)):
                full_w, full_h = max(w * 1.06, tw) + (.3 if many else .06), h * 1.12 + th + .05
                spots = self.f.openings(full_w, full_h, over=.9)
                if not len(spots):
                    continue
                parts = [self.f.prints[p].bodies[0] for p in curve["parts"] if self.f.prints[p].bodies]
                cx, cy = (_mean([(b.x0 + b.x1) / 2 for b in parts]), _mean([(b.y0 + b.y1) / 2 for b in parts]))
                away = np.hypot(spots[:, 0] - cx, spots[:, 1] - cy)
                above = np.maximum(0, spots[:, 1] + full_h / 2 - self.f.box.y1)
                cost = away + 2.2 * above + 1.6 * (1.9 - w)
                k = int(np.argmin(cost))
                if away[k] < 4.2 and (best is None or cost[k] < best[0]):
                    best = (float(cost[k]), float(spots[k, 0]), float(spots[k, 1]), w, h, full_w, full_h)
            names = "、".join(line[3] for line in curve["lines"])
            if best is None:
                self.out.left_out.append(f"{names} 的小波形（没有空地方）")
                continue
            _, x, y, w, h, full_w, full_h = best
            self.out.worth += WAVE * w / 1.6
            self.curves_drawn += 1
            self._plot(curve, x - full_w / 2 + .03, y - full_h / 2 + .02, w, h, spans, tint, begin, title, tw)
            self.f.take(_around(x, y, full_w, full_h))
            most -= 1

    def words(self) -> None:
        """What a reader cannot see from the accents themselves, for the caption."""
        def on(state):
            gates = sorted(state.key[0])
            return f"{_and([_own(g, self.s) for g in gates])} on" if gates else ""
        say = self.out.says
        if self.alternating and self.shown and (name := on(self.shown)):
            say.append(f"The colored path is the switching state with {name}" + (", which the small curves show shaded." if self.curves_drawn and self.shown.spans else "."))
        elif self.phases and self.painted:
            say.append("Each phase has a color of its own.")
        elif self.rounds:
            first = on(self.states3()[0])
            say.append("The round arrows follow the current in each switching state" +
                       (f"; the shaded intervals of the small curves have {first}." if self.curves_drawn and first else "."))
        elif self.curves_drawn and self.states3() and (first := on(self.states3()[0])):
            say.append(f"The shaded intervals of the small curves have {first}.")
        if self.curves_drawn:
            kind = "mains" if self.e.mains else "switching"
            say.append(f"The curves are two simulated {kind} periods." if self.e.earlier else
                       f"The curves show one simulated {kind} period" + (", drawn twice." if self.e.laps > 1 else "."))

    def _plot(self, curve, x, y, w, h, spans, tint, begin, title, tw) -> None:
        out, s, laps = self.out.over, self.s, self.e.laps
        rolled = []
        for values, *rest, before in curve["lines"]:
            n = len(values) - 1
            k = round(begin * n)
            one = values[k:n] + values[:k]
            rolled.append((before[:n] + values if before else one * laps + one[:1], *rest))
        every = sorted(v for values, *_ in rolled for v in values)
        low, high = every[int(.01 * (len(every) - 1))], every[int(.99 * (len(every) - 1))]
        if low >= 0 and low < .5 * high:
            low = 0.0
        if high <= 0:
            high = 0.0
        size = high - low or 1
        zero = min(1.0, max(0.0, -low / size))
        for lap in range(laps):
            for a, b in spans:
                a, b = (a - begin) % 1, (a - begin) % 1 + (b - a)
                for p, q in ((a, min(b, 1)), (0, b - 1)):
                    if q > p + .004:
                        out.append(rf"\fill[{s.ink(tint)}] {_p((x + w * (lap + p) / laps, y))} rectangle {_p((x + w * (lap + q) / laps, y + h * 1.08))};")
        out.append(rf"\draw[line width=.4pt, black!60] {_p((x, y + h * 1.12))} -- {_p((x, y))} {_p((x, y + h * zero))} -- {_p((x + w * 1.05, y + h * zero))};")
        for values, ink, number, _ in rolled:
            n = len(values) - 1
            shape = _thinned([(k / n, min(1.12, max(-.06, (v - low) / size))) for k, v in enumerate(values)])
            out.append(rf"\draw[line width=1.15pt, {s.ink(ink)}, line join=round] " + " -- ".join(_p((x + w * a, y + h * b)) for a, b in shape) + ";")
        if title:
            out.append(s.text(title, (x, y + h * 1.12 + .05), anchor="south west", size=self.note_pt))
        else:
            peaks: list[float] = []
            for values, ink, number, _ in rolled:
                n = len(values) - 1
                peak = max(range(n // laps), key=values.__getitem__) / n
                peaks.append(peak)
                out.append(s.text(number, (x + w * peak, y + h * 1.12 + .03), anchor="south", size=self.note_pt))
            many, order = len(peaks), sorted(peaks)
            if many > 1 and laps > 1 and all(abs(b - a - .5 / many) < .02 for a, b in zip(order, order[1:])):          # evenly shifted, by the record
                a, b, level = x + w * (order[0] + .5), x + w * (order[1] + .5), y + h * 1.12 + .13
                tip = r"{Stealth[length=.13cm, width=.11cm]}"
                if b - a > .3 and b + .1 + text_size(f"$T/{many}$", self.note_pt)[0] < x + w * 1.06 + .3:
                    out.append(rf"\draw[black!75, line width=.6pt, {tip}-{tip}] {_p((a, level))} -- {_p((b, level))};")
                    out.append(s.text(f"$T/{many}$", (b + .08, level), anchor="west", size=self.note_pt))


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + (" and " if len(names) == 2 else ", and ") + names[-1]


def _alike(a, b) -> bool:
    """The same curve, upside down or shifted along the period included."""
    a, b = a[:-1] - a[:-1].mean(), b[:-1] - b[:-1].mean()
    size = math.sqrt(float((a * a).sum() * (b * b).sum()))
    return not size or float(np.abs(np.fft.irfft(np.fft.rfft(a) * np.conj(np.fft.rfft(b)), len(a))).max()) / size > ALIKE


def _thinned(points, eps: float = .004):
    """Fewer points of the same curve (Douglas-Peucker on the height)."""
    keep, todo = {0, len(points) - 1}, [(0, len(points) - 1)]
    while todo:
        a, b = todo.pop()
        (xa, ya), (xb, yb) = points[a], points[b]
        far, at = eps, None
        for k in range(a + 1, b):
            off = abs(points[k][1] - ya - (yb - ya) * (points[k][0] - xa) / (xb - xa))
            if off > far:
                far, at = off, k
        if at is not None:
            keep.add(at)
            todo += [(a, at), (at, b)]
    return [points[k] for k in sorted(keep)]


def _unit(p, q):
    d = math.dist(p, q) or 1
    return ((q[0] - p[0]) / d, (q[1] - p[1]) / d)


def _inside(p, shape) -> bool:
    odd = False
    for a, b in zip(shape, shape[1:] + shape[:1]):
        if (a[1] > p[1]) != (b[1] > p[1]) and p[0] < (b[0] - a[0]) * (p[1] - a[1]) / (b[1] - a[1]) + a[0]:
            odd = not odd
    return odd


def accent(layout, report, prof, preset, evidence: Evidence | None = None, probes=(), factor: float = 1.0) -> Accents:
    """The accents of a main circuit that is laid out already; ``factor``: how much its print is reduced."""
    from .style_presets import circuit_phases
    sheet = Sheet(layout, report, prof, preset)
    painter = Painter(sheet, evidence, list(probes), factor, circuit_phases(layout, report.nets))
    painter.conductors()
    painter.plates()
    painter.currents()
    painter.meshes()
    painter.turns()
    painter.voltages()
    painter.between_phases()
    painter.power_flow()
    painter.waves()
    painter.more_heads()
    painter.words()
    boxes = [*sheet.field.boxes, sheet.field.box]
    sheet.out.box = Box(min(b.x0 for b in boxes), min(b.y0 for b in boxes), max(b.x1 for b in boxes), max(b.y1 for b in boxes))
    return sheet.out


def into(tex: str, accents: Accents) -> str:
    """The emitted drawing with its accents, each layer where it belongs."""
    def scope(lines):
        return "\\begin{scope}[x=1cm, y=1cm]\n" + "\n".join(lines) + "\n\\end{scope}\n" if lines else ""
    for mark, lines in (("% ---- wires ----", accents.under), ("% ---- junction dots ----", accents.runs)):
        if tex.count(mark) != 1:
            raise ValueError(f"no single {mark!r} in the drawing")
        tex = tex.replace(mark, scope(lines) + mark)
    head, _, tail = tex.rpartition(r"\end{circuitikz}")
    return head + scope(accents.over) + r"\end{circuitikz}" + tail
