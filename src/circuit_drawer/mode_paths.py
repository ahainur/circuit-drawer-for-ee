"""The current path of an operating mode as lines to draw (``drawing_style`` section path).

``modes.solve`` says which wires and parts carry each current loop and which way.  Here those
directed pieces are joined into as few lines as possible, broken at the parts the style names, laid
on the wires or beside them, and given their arrowheads.  Nothing is guessed: a piece whose
direction the solver does not know, or that two loops run through in opposite directions, gets no
path and is reported.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import math

from .emit import HOP_R
from .geometry import Box, Scale
from .modes import _interior, _k

SOURCES = {"V", "vac"}
LOADS = {"R", "I"}
MIN_RUN = .06             # cm: shorter leftovers are not drawn
ROUND = 1.6               # cm: the farthest a path beside its wires goes to get round a neighbour


@dataclass
class Piece:
    """A directed step of a loop: a wire edge or a part, in layout units."""
    a: tuple[float, float]
    b: tuple[float, float]
    loop: int
    part: str = ""         # the element, "" for wire


@dataclass
class Line:
    """One path to draw, in printed centimetres."""
    points: list[tuple[float, float]]
    loop: int
    parts: list[str]                       # what each step runs over ("" = wire)
    joins: bool = False                    # its end runs into another line of the path
    shut: bool = False                     # it comes back to its own start
    heads: list[tuple[tuple[float, float], float]] = field(default_factory=list)   # point, angle


@dataclass
class Paths:
    lines: list[Line]
    opposed: list[str]                     # parts or wires two loops run through against each other
    broken: list[str]                      # parts the path stops at


def kind_of(element) -> str:
    """The word ``path.breaks`` has for a part."""
    if element.kind in SOURCES:
        return "source"
    if element.kind in LOADS:
        return "source" if element.opts.get("pv") else "load"
    return {"transformer": "transformer", "L": "inductor", "C": "capacitor"}.get(element.kind, "switch")


def part_kinds(layout, nets) -> dict[str, str]:
    """``kind_of`` for every part.  An inductor across a winding is the transformer's magnetizing
    inductance and goes with it."""
    windings = {frozenset((nets[f"{e.id}.{a}"], nets[f"{e.id}.{b}"])) for e in layout.elements
                if e.kind == "transformer" for a, b in (("p1", "p2"), ("s1", "s2"))}
    return {e.id: "transformer" if e.kind == "L" and frozenset((nets[f"{e.id}.a"], nets[f"{e.id}.b"])) in windings
            else kind_of(e) for e in layout.elements}


def oriented(graph, edges, sources, sinks) -> dict[int, int]:
    """{edge: +1 when its current runs a -> b, -1 when b -> a}.

    A side of the tree that only feeds current in sends it across the edge, one that only draws
    current takes it from there, whatever the other side holds; so the wire from one of two parallel
    branches to the other has a direction too.  Edges with both on either side have none."""
    sources, sinks = {_k(p) for p in sources}, {_k(p) for p in sinks}
    near = defaultdict(list)
    for e in edges:
        near[graph.edges[e].a].append((graph.edges[e].b, e))
        near[graph.edges[e].b].append((graph.edges[e].a, e))
    out = {}
    for e in edges:
        side, todo = {graph.edges[e].a}, [graph.edges[e].a]
        while todo:
            for m, f in near[todo.pop()]:
                if f != e and m not in side:
                    side.add(m)
                    todo.append(m)
        a = bool(sources & side) - bool(sinks & side)
        b = bool(sources - side) - bool(sinks - side)
        if (a or b) and a != b:
            out[e] = a or -b
    return out


def loop_pieces(layout, nets, graph, lit, loops, breaks) -> tuple[list[list[Piece]], list[str]]:
    """The directed pieces of every loop, in the order the current takes them."""
    kinds = part_kinds(layout, nets)
    out, broken = [], []
    for li, loop in enumerate(loops):
        traces = [t for t in lit.traces if t.loop == li]
        here: list[Piece] = []
        for i, group in enumerate(loop):
            entry, leave = traces[i - 1].sinks, traces[i].sources
            for j, ref in enumerate(str(group).split("|")):
                part = ref.strip().partition(":")[0]
                if kinds[part] in breaks:
                    broken.append(part)
                else:
                    here.append(Piece(_k(entry[j]), _k(leave[j]), li, part))
            trace = traces[i]
            for e, sign in oriented(graph, trace.edges, trace.sources, trace.sinks).items():
                edge = graph.edges[e]
                if edge.wire >= 0:
                    a, b = (edge.a, edge.b) if sign > 0 else (edge.b, edge.a)
                    here.append(Piece(a, b, li))
        out.append(here)
    return out, list(dict.fromkeys(broken))


def _turn(p: Piece, q: Piece) -> float:
    """How straight q goes on from p: 1 = straight, -1 = back."""
    ax, ay, bx, by = p.b[0] - p.a[0], p.b[1] - p.a[1], q.b[0] - q.a[0], q.b[1] - q.a[1]
    return (ax * bx + ay * by) / ((math.hypot(ax, ay) * math.hypot(bx, by)) or 1)


def _chains(pieces: list[Piece]) -> list[tuple[list[Piece], bool]]:
    """Pieces joined end to end; where current splits or meets, the straightest pair goes on."""
    ins, outs = defaultdict(list), defaultdict(list)
    for i, p in enumerate(pieces):
        outs[p.a].append(i)
        ins[p.b].append(i)
    after: dict[int, int] = {}
    for node in ins:
        pairs = sorted(((-_turn(pieces[i], pieces[o]), i, o) for i in ins[node] for o in outs.get(node, ())))
        used_in, used_out = set(), set()
        for _, i, o in pairs:
            if i not in used_in and o not in used_out:
                after[i] = o
                used_in.add(i)
                used_out.add(o)
    begun = set(range(len(pieces))) - set(after.values())
    chains, seen = [], set()
    for start in [*sorted(begun), *range(len(pieces))]:
        if start in seen:
            continue
        chain, i, shut = [], start, False
        while i is not None and i not in seen:
            seen.add(i)
            chain.append(pieces[i])
            i = after.get(i)
        shut = i == start
        chains.append((chain, shut))
    return chains


def _simple(points, parts):
    """The corners of a chain; steps in line over the same thing become one."""
    out, over = [points[0]], []
    for p, part in zip(points[1:], parts):
        if over and over[-1] == part == "" and len(out) > 1:
            a, b = out[-2], out[-1]
            if abs((b[0] - a[0]) * (p[1] - b[1]) - (b[1] - a[1]) * (p[0] - b[0])) < 1e-9:
                out[-1] = p
                continue
        out.append(p)
        over.append(part)
    return out, over


def trace(layout, nets, graph, lit, loops, scale: Scale, *, breaks, by_loop=False) -> Paths:
    """The lines that lie on the wires.  ``by_loop`` keeps every loop a line of its own (for a path
    drawn beside the wires); otherwise pieces several loops share are drawn once."""
    per_loop, broken = loop_pieces(layout, nets, graph, lit, loops, breaks)
    opposed: list[str] = []
    if by_loop:
        # the first member of parallel branches stands for them: a loop is one line
        sets = []
        for li, loop in enumerate(loops):
            skip = {r.strip().partition(":")[0] for g in loop for r in str(g).split("|")[1:]}
            first = _one_way([p for p in per_loop[li] if p.part not in skip])
            sets.append(first)
    else:
        way: dict[tuple, Piece] = {}
        for p in (p for pieces in per_loop for p in pieces):
            way.setdefault((p.a, p.b), p)
        for (a, b), p in list(way.items()):
            if (b, a) in way:
                opposed.append(p.part or f"({a[0]:g},{a[1]:g})-({b[0]:g},{b[1]:g})")
                way.pop((a, b), None)
                way.pop((b, a), None)
        sets = [list(way.values())]
    lines = []
    for pieces in sets:
        ends = [p.b for p in pieces]
        for chain, shut in _chains(pieces):
            points, parts = _simple([chain[0].a, *(p.b for p in chain)], [p.part for p in chain])
            cm = [(x * scale.x, y * scale.y) for x, y in points]
            if sum(math.dist(a, b) for a, b in zip(cm, cm[1:])) < MIN_RUN:
                continue
            tail = chain[-1].b
            joins = not shut and (ends.count(tail) > 1 or any(p.a == tail for p in pieces))
            lines.append(Line(cm, chain[0].loop, parts, joins, shut))
    return Paths(lines, list(dict.fromkeys(opposed)), broken)


def _one_way(pieces: list[Piece]) -> list[Piece]:
    """One route through a loop whose wires split towards parallel branches: dead ends removed."""
    pieces = list(pieces)
    while True:
        starts, stops = {p.a for p in pieces}, {p.b for p in pieces}
        # an end is loose when no part of the loop, broken or drawn, begins there
        contacts = {q for p in pieces if p.part for q in (p.a, p.b)}
        loose = [p for p in pieces if not p.part and (p.b not in starts and p.b not in contacts
                                                      and any(o is not p and o.a == p.a for o in pieces)
                                                      or p.a not in stops and p.a not in contacts
                                                      and any(o is not p and o.b == p.b for o in pieces))]
        if not loose:
            return pieces
        pieces = [p for p in pieces if p not in loose]


# ---- a path beside the wires ---------------------------------------------------------------------
def _side(line: Line) -> int:
    """+1 when the inside of the loop is left of the line, -1 when it is right."""
    pts = line.points
    area = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(pts, [*pts[1:], pts[0]]))
    return 1 if area >= 0 else -1


@dataclass
class _Run:
    """A straight stretch of a path along its wires, and the parts it passes through."""
    a: tuple[float, float]
    b: tuple[float, float]
    way: tuple[float, float]
    parts: list[str]


def _runs(line: Line) -> list[_Run]:
    out: list[_Run] = []
    in_line = lambda r, q: abs(r.way[0] * q.way[0] + r.way[1] * q.way[1] - 1) < 1e-6
    for (a, b), part in zip(zip(line.points, line.points[1:]), line.parts):
        length = math.dist(a, b)
        if length < 1e-9:
            continue
        new = _Run(a, b, ((b[0] - a[0]) / length, (b[1] - a[1]) / length), [part] if part else [])
        if out and in_line(out[-1], new):
            out[-1] = _Run(out[-1].a, b, new.way, out[-1].parts + new.parts)
        else:
            out.append(new)
    if line.shut and len(out) > 2 and in_line(out[-1], out[0]):
        last, first = out.pop(), out.pop(0)
        out.insert(0, _Run(last.a, first.b, first.way, last.parts + first.parts))
    return out


def _corner(r: _Run, d: float, q: _Run, e: float) -> tuple[float, float]:
    """Where two runs meet that were moved ``d`` and ``e`` to their left."""
    u, v = r.way, q.way
    p, w = (r.a[0] - u[1] * d, r.a[1] + u[0] * d), (q.a[0] - v[1] * e, q.a[1] + v[0] * e)
    det = u[0] * v[1] - u[1] * v[0]
    if abs(det) < 1e-9:
        return ((p[0] + w[0]) / 2, (p[1] + w[1]) / 2)
    t = ((w[0] - p[0]) * v[1] - (w[1] - p[1]) * v[0]) / det
    return (p[0] + u[0] * t, p[1] + u[1] * t)


def _alongside(a, b, c, d) -> tuple[float, float]:
    """(how far apart two level or upright lines run, over what length); (0, -1) when they do not run the same way."""
    k = 0 if abs(a[1] - b[1]) < 1e-6 else 1
    if k != (0 if abs(c[1] - d[1]) < 1e-6 else 1):
        return 0, -1
    return abs(a[1 - k] - c[1 - k]), min(max(a[k], b[k]), max(c[k], d[k])) - max(min(a[k], b[k]), min(c[k], d[k]))


def _crosses(a, b, c, d) -> bool:
    if abs(a[1] - b[1]) > 1e-6:
        a, b, c, d = c, d, a, b
    return abs(a[1] - b[1]) < 1e-6 < abs(c[1] - d[1]) and abs(c[0] - d[0]) < 1e-6 and \
        min(a[0], b[0]) + 1e-3 < c[0] < max(a[0], b[0]) - 1e-3 and min(c[1], d[1]) + 1e-3 < a[1] < max(c[1], d[1]) - 1e-3


def placed_beside(line: Line, distance: float, bodies: dict[str, list[Box]], names: dict[str, list[Box]],
                  fixed=frozenset(), laid: list[Line] = (), wires=(), dots: list[Box] = (),
                  texts: list[Box] = (), gap: float = .05) -> tuple[Line, list[str]]:
    """(the line moved off its wires, the part names it still runs through).

    Every straight run lies on the side of its wires, and as far from them, as leaves it the clearest way:
    round the symbols it passes (the free side of a switch is the one without the gate), off names, ``texts``,
    polarity dots, transformer cores, other parts, other wires and other paths.  A line changes sides only where
    that pays, because it then crosses its own wires.  A run never turns round: that would show the
    current the wrong way; a loop too narrow for the distance gets less of it."""
    # paths that go round one symbol keep apart, less so where it is narrow
    gaps = [(gap + .08 * line.loop, 0), (gap + .055 * line.loop, .3), (gap, .4)][:3 if line.loop else 1]
    runs = _runs(line)
    if not runs:
        return line, []
    n, inside, own = len(runs), _side(line), {p for r in runs for p in r.parts}
    # other symbols, and what sticks out of its own beside the wire, such as the gate lead of a thyristor
    foreign = [[b for k, boxes in bodies.items() for b in boxes if k not in r.parts or not b.hits_segment(r.a, r.b)] for r in runs]
    # between the windings of a transformer stands its core
    cores = [Box(min(a.x1, b.x1), max(a.y0, b.y0), max(a.x0, b.x0), min(a.y1, b.y1)) for p in sorted(own)
             for a, b in zip(bodies.get(p, []), bodies.get(p, [])[1:]) if min(a.x1, b.x1) < max(a.x0, b.x0) and max(a.y0, b.y0) < min(a.y1, b.y1)]
    others = [(a, b) for l in laid for a, b in zip(l.points, l.points[1:])]

    def places(i: int, r: _Run, parts_of) -> list[tuple[float, float]]:
        """(how far to the left of the wires, what it costs)."""
        out = []
        for side, (room, less) in ((x, g) for x in (inside, -inside) for g in gaps):
            reach = [max((x - r.a[0]) * -r.way[1] * side + (y - r.a[1]) * r.way[0] * side for x in (b.x0, b.x1) for y in (b.y0, b.y1)) + room
                     for p in r.parts for b in bodies.get(p, []) if b.hits_segment(r.a, r.b)]
            away = less * bool(reach) + (0 if side == inside else .08)
            clear = max([distance, *reach])
            for part in parts_of:
                d, cost = distance * part, away + (0 if part == 1 else .1 if part > 1 else .5 * (1 - part) + .2)
                out.append((side * d, cost + 3 * sum(d < x - 1e-6 for x in reach)))
            if clear > distance + 1e-6:
                out.append((side * clear, away + min(.4, .1 * clear / distance)))
            # round a neighbour beside the wire that these places run into, such as the load beside its capacitor
            met = {round(d, 6) for d, _ in out if d * side > 0}
            for b in foreign[i]:
                across = sorted((x - r.a[0]) * -r.way[1] * side + (y - r.a[1]) * r.way[0] * side for x in (b.x0, b.x1) for y in (b.y0, b.y1))
                length = sorted((x - r.a[0]) * r.way[0] + (y - r.a[1]) * r.way[1] for x in (b.x0, b.x1) for y in (b.y0, b.y1))
                if any(across[0] < d * side < across[-1] for d in met) and length[0] < math.dist(r.a, r.b) and length[-1] > 0 \
                        and distance < across[-1] + room < ROUND:
                    out.append((side * (across[-1] + room), away + .6))
        return sorted(set(out), key=lambda o: o[1])

    def ends(i, before, here, after):
        r = runs[i]
        left = lambda p: (p[0] - r.way[1] * here, p[1] + r.way[0] * here)
        return (_corner(runs[i - 1], before, r, here) if line.shut or i else left(r.a),
                _corner(r, here, runs[(i + 1) % n], after) if line.shut or i < n - 1 else left(r.b))

    seen: dict = {}

    def cost(i, before, here, after) -> float:
        key = (i, before, here, after)
        if key not in seen:
            a, b = ends(*key)
            long = (b[0] - a[0]) * runs[i].way[0] + (b[1] - a[1]) * runs[i].way[1]
            if long < 1e-6:
                seen[key] = 6.0
            else:
                hit = lambda boxes: sum(b_.hits_segment(a, b) for b_ in boxes)
                out = sum((5 if k in fixed else 1.2) for k, boxes in names.items() if hit(boxes))
                out += 2 * hit(cores) + 2 * hit(foreign[i]) + .6 * hit(dots) + 2.5 * hit(texts)
                for c, d in others:
                    apart, shared = _alongside(a, b, c, d)
                    out += 3 * (shared > .1 and apart < .05) + .3 * _crosses(a, b, c, d)
                for c, d in wires:
                    apart, shared = _alongside(a, b, c, d)
                    out += 1.5 * (shared > .1 and apart < .05) + .1 * _crosses(a, b, c, d)
                seen[key] = out + (.4 if long < .12 else 0)
        return seen[key]

    change = lambda d, e: .7 if d * e < 0 else 0

    def whole(ds) -> tuple[float, list]:
        """What no run knows by itself: the line close to itself, or across itself."""
        pts = [ends(i, ds[i - 1], ds[i], ds[(i + 1) % n]) for i in range(n)]
        out = 0.0
        for i, (a, b) in enumerate(pts):
            for c, d in pts[i + 1:]:
                apart, shared = _alongside(a, b, c, d)
                out += (shared > .1) * (3 if apart < .15 else .9 if apart < .3 else 0) + .5 * _crosses(a, b, c, d)
        return out, pts

    best = None
    for parts_of in ((1, 1.7), (1, .7, .45)):
        options = [places(i, r, parts_of) for i, r in enumerate(runs)]
        if n == 1:
            ways = [(c + cost(0, d, d, d), [d]) for d, c in options[0]]
        else:
            ways = []
            for s0, c0 in options[0]:
                for s1, c1 in options[1]:
                    table = {(s0, s1): (c0 + c1 + change(s0, s1) + (0 if line.shut else cost(0, 0, s0, s1)), [s0, s1])}
                    for i in range(2, n):
                        step: dict = {}
                        for (p, q), (v, way) in table.items():
                            for r, c in options[i]:
                                new = v + c + change(q, r) + cost(i - 1, p, q, r)
                                if (q, r) not in step or new < step[q, r][0] - 1e-9:
                                    step[q, r] = (new, way + [r])
                        table = step
                    for (p, q), (v, way) in table.items():
                        if line.shut:
                            v += change(q, s0) + cost(n - 1, p, q, s0) + cost(0, q, s0, s1) if n > 2 else 0
                        else:
                            v += cost(n - 1, p, q, 0)
                        ways.append((v, way))
        ways.sort(key=lambda w: w[0])
        for v, way in ways[:60]:
            if best and v >= best[0] - 1e-9:
                break
            more, pts = whole(way)
            if best is None or v + more < best[0] - 1e-9:
                best = (v + more, pts)
        if best[0] < 2.5:
            break
    pts = best[1]
    out = [pts[0][0], *(b for _, b in pts)]
    met = [k for k, boxes in names.items() if any(b.hits_segment(p, q) for b in boxes for p, q in pts)]
    return Line(out, line.loop, [""] * (len(out) - 1), False, line.shut), met


# ---- ends and arrowheads -------------------------------------------------------------------------
def _cut(points, length, *, start=False):
    """The line without its last (first) ``length`` cm, never past a corner."""
    pts = list(reversed(points)) if start else list(points)
    a, b = pts[-2], pts[-1]
    run = math.dist(a, b)
    keep = max(run - length, run * .35)
    pts[-1] = (a[0] + (b[0] - a[0]) * keep / run, a[1] + (b[1] - a[1]) * keep / run)
    return list(reversed(pts)) if start else pts


def _open_spot(line: Line, head_cm: float, avoid: list[Box]) -> tuple[int, float]:
    """(run, part of its length) for an arrowhead: the longest run that is not inside a part, off the symbols."""
    runs = sorted(((math.dist(a, b), i) for i, ((a, b), part) in enumerate(zip(zip(line.points, line.points[1:]), line.parts))
                   if not part), reverse=True)
    for run, i in runs:
        a, b = line.points[i], line.points[i + 1]
        for t in (.5, .4, .6, .3, .7, .2, .8):
            if min(t, 1 - t) * run < head_cm * 1.2:
                continue
            at = lambda d: (a[0] + (b[0] - a[0]) * (t + d / run), a[1] + (b[1] - a[1]) * (t + d / run))
            p, q = at(-head_cm), at(head_cm)
            if not any(box.hits_segment(p, q) for box in avoid):
                return i, t
    return (runs[0][1] if runs else 0), .5


def _clear_of(step, t: float, room: float, head_cm: float, marks) -> float | None:
    """The place nearest to ``t`` on a run, at most ``room`` away, where a head touches no dot and no arch."""
    a, b, _, run = step
    near = []
    for at, radius in marks:
        along = ((at[0] - a[0]) * (b[0] - a[0]) + (at[1] - a[1]) * (b[1] - a[1])) / run
        off = abs((at[0] - a[0]) * (b[1] - a[1]) - (at[1] - a[1]) * (b[0] - a[0])) / run
        if off < radius:
            near.append((along, radius))
    for d in sorted((k / 20 * room * way for k in range(20) for way in (1, -1)), key=abs):
        at = (t + d) * run
        if head_cm * .7 < at < run - head_cm * .7 and all(abs(at - x) > r + head_cm * .7 for x, r in near):
            return t + d
    return None


def finish(line: Line, *, heads: str | None, spacing: float, head_cm: float, width_cm: float,
           clear: float = 0.0, ring: bool = False, avoid: list[Box] = (), marks=()) -> Line:
    """Shorten the ends and place the arrowheads.  ``ring``: a closed line beside the wires is opened
    in its longest run, start and head apart; one that lies on the wires stays closed.  ``clear``:
    room kept before a part the path stops at.  ``marks``: (point, radius) of dots and arches that
    repeated heads keep off."""
    line = Line(list(line.points), line.loop, list(line.parts), line.joins, line.shut)
    if line.shut and heads == "end" and not ring:
        heads = "middle"
    if line.shut and heads == "end":
        # start and end apart in the longest wire run, so the head has something to point at
        i, t = _open_spot(line, head_cm, list(avoid))
        a, b = line.points[i], line.points[i + 1]
        mid = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
        ring = [mid, *line.points[i + 1:-1], *line.points[:i + 1], mid]
        parts = ["", *line.parts[i + 1:], *line.parts[:i], ""]
        line.points, line.parts, line.shut = ring, parts, False
        line.points = _cut(_cut(line.points, head_cm * .8), head_cm * .5, start=True)
    elif not line.shut:
        if line.joins:
            line.points = _cut(line.points, width_cm / 2)
        elif clear and math.dist(line.points[-2], line.points[-1]) > clear + head_cm * 1.6 and not line.parts[-1]:
            line.points = _cut(line.points, clear)
    if heads is None:
        return line
    spots = []
    steps = [(a, b, part, math.dist(a, b)) for (a, b), part in zip(zip(line.points, line.points[1:]), line.parts)]
    angle = lambda a, b: math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) % 360
    if heads == "end":
        a, b, _, run = steps[-1]
        if run >= head_cm * 1.3 and not line.shut:
            line.heads = [(b, angle(a, b))]
            return line
        heads = "middle"
    wires = [(run, i) for i, (_, _, part, run) in enumerate(steps) if not part and run > head_cm * 1.6]
    if heads == "middle":
        if wires:
            spots.append(_open_spot(line, head_cm, list(avoid)))
    else:
        for run, i in wires:
            count = max(1, int(run // spacing))
            spots += [(i, t) for k in range(count) if (t := _clear_of(steps[i], (k + .5) / count, .5 / count, head_cm, marks)) is not None]
    for i, t in spots:
        a, b, _, run = steps[i]
        t = min(1, t + head_cm / 2 / run)          # the middle of the head at the spot, its tip ahead
        line.heads.append(((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t), angle(a, b)))
    return line


# ---- TikZ ------------------------------------------------------------------------------------------
def hops_on(line: Line, hops, scale: Scale, clear: float) -> dict[int, list[float]]:
    """{step: [x of each arch]} where a level run of the line passes over an unconnected wire."""
    out: dict[int, list[float]] = {}
    for i, (a, b) in enumerate(zip(line.points, line.points[1:])):
        if abs(a[1] - b[1]) > 1e-6:
            continue
        for h in hops:
            x, y = h[0] * scale.x, h[1] * scale.y
            if abs(y - a[1]) < 1e-6 and min(a[0], b[0]) + clear < x < max(a[0], b[0]) - clear:
                out.setdefault(i, []).append(x)
    return out


def between_plates(line: Line, layout, bodies: dict[str, list[Box]]) -> dict[int, tuple]:
    """{step: (where the line stops, where it goes on)} for the capacitors it runs through: a thick line
    laid across the gap between the plates reads as a short circuit."""
    out = {}
    for i, (a, b, part) in enumerate(zip(line.points, line.points[1:], line.parts)):
        if not part or layout.element(part).kind != "C" or not bodies.get(part):
            continue
        axis = 0 if abs(b[0] - a[0]) > abs(b[1] - a[1]) else 1
        box = bodies[part][0]
        ends = sorted(((box.x0, box.x1), (box.y0, box.y1))[axis], reverse=b[axis] < a[axis])
        if not min(a[axis], b[axis]) < min(ends) < max(ends) < max(a[axis], b[axis]):
            continue
        out[i] = tuple((e, a[1]) if axis == 0 else (a[0], e) for e in ends)
    return out


def path_tex(points, arches: dict[int, list[float]], radius: float, gaps: dict[int, tuple] | None = None) -> str:
    """The TikZ path in centimetres, with its arches and the gaps it leaves open (``between_plates``)."""
    text = f"({points[0][0]:.4f},{points[0][1]:.4f})"
    for i, (a, b) in enumerate(zip(points, points[1:])):
        way = 1 if b[0] > a[0] else -1
        for x in sorted(arches.get(i, ()), key=lambda v: v * way):
            a0, a1 = (180, 0) if way > 0 else (0, 180)
            text += f" -- ({x - way * radius:.4f},{a[1]:.4f}) arc[start angle={a0},end angle={a1},radius={radius:.4f}cm]"
        if gap := (gaps or {}).get(i):
            text += f" -- ({gap[0][0]:.4f},{gap[0][1]:.4f}) ({gap[1][0]:.4f},{gap[1][1]:.4f})"
        text += f" -- ({b[0]:.4f},{b[1]:.4f})"
    return text


def arch_radius(width_cm: float) -> float:
    return max(HOP_R, .06 + width_cm)


def off_lit(line: Line, layout, graph, lit, scale: Scale) -> list[tuple[float, float]]:
    """Points of a line laid on the wires that lie on no lit wire or part."""
    back = lambda p: (p[0] / scale.x, p[1] / scale.y)
    segments = [(graph.edges[e].a, graph.edges[e].b) for e in lit.edges]
    lit_parts = {}
    for e in layout.elements:
        if e.id in lit.parts:
            pins = [_k(p) for n, p in e.pins.items() if n != "g"]
            lit_parts[e.id] = [(p, q) for i, p in enumerate(pins) for q in pins[i + 1:]]
    segments += [s for pairs in lit_parts.values() for s in pairs]
    bad = []
    for a, b in zip(line.points, line.points[1:]):
        for k in range(1, 20):
            p = back((a[0] + (b[0] - a[0]) * k / 20, a[1] + (b[1] - a[1]) * k / 20))
            if not any(_interior(p, s, t) or math.dist(p, s) < 2e-3 or math.dist(p, t) < 2e-3 for s, t in segments):
                bad.append((round(p[0], 3), round(p[1], 3)))
    return bad
