"""Fit a stage frame (a region with members) around its parts and their own wiring.

What belongs inside a frame is read from the drawing, never typed in:

1. every member's symbol, label and leads;
2. each member's wire up to its first bend or junction dot, when that point is
   near (LEAD_REACH): a switch's source wire down to the return line, or a
   capacitor's lead down to the ground rail, sits inside the tint and the line it
   meets passes through the frame instead of running along its edge;
3. wiring between members: a wire ending at another member's pin, and every
   node only members touch.

Everything else (other parts and their labels, free text, other frames) stays
outside. The frame is a rectangle; shape "contour" also cuts away a corner the
parts leave empty (an L shape). Either shape cuts a corner or an edge notch where
another part would otherwise sit inside. Edges keep clear of parallel wires and
junction dots, and neighbouring frames keep one gap between them.

All work is in printed cm (the scale of the drawing); results are layout units.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import math

from .geometry import Box, annotation_box, footprint
from .regions import REGION_SHAPES

# Printed cm of tint around the ink of member symbols and labels.
PAD = 0.15
# A side may shrink to this (cm beyond the ink) to make room for a neighbour.
MIN_PAD = 0.05
# Printed cm: the least a frame edge keeps off a member when nothing else fits.
BARE = 0.01
# Printed cm: that least between two texts set closer still. Text boxes are wider than the
# ink, so an edge between two boxes that do not meet stays clear of both.
SLIT = 0.002
# Printed cm around a wire or junction dot taken into the frame.
LEAD_PAD = 0.16
# Printed cm: a lead counts as inside its frame while the edge keeps this off its wire.
LEAD_HOLD = 0.02
# A member's wire is taken in up to its first bend or junction when that point is
# at most this far (cm, along the wire); a longer run leaves the frame across an edge.
LEAD_REACH = 1.6
# A vertical wire that drops (or rises) onto a horizontal line, the way a part in a
# column reaches the ground or bus rail, is taken in up to this far: a stage frame
# covers both rails of its column.
RAIL_REACH = 3.2
# Printed cm a frame edge keeps from a wire running beside it, and from a dot centre
# (the validator's REGION_DOT_CLEAR is the hard minimum).
WIRE_CLEAR = 0.12
DOT_CLEAR = 0.16
# Printed cm kept between a frame and a part or text that is not its member.
PART_CLEAR = 0.08
# Printed cm of paper between two neighbouring frames.
FRAME_GAP = 0.14
# Printed cm: the least gap an enclosing frame keeps around the frames it holds, where a
# part outside stands too close for the full frame gap (review of PR #366: the
# test-boundary frame swallowed U_IN).
OUTER_GAP = 0.06
# shape "contour": the largest corner the parts leave empty is cut away (an L shape)
# when both its sides are at least NOTCH_SIDE cm, it holds at least NOTCH_SHARE of the
# rectangle and what remains beside it is at least NOTCH_SIDE thick. One corner at most:
# a frame never wraps its parts like a glove.
NOTCH_SIDE = 1.0
NOTCH_SHARE = 0.15
# Printed cm a cut corner's inner edges keep from a wire that runs beside them and is not
# the frame's own: a notch hugging a through line reads as the frame wrapping the wire.
NOTCH_WIRE_CLEAR = 0.3
SHAPES = REGION_SHAPES
_EPS = 1e-6


@dataclass
class Fit:
    box: Box                       # bounding rectangle, layout units
    outline: list | None           # orthogonal polygon, layout units; None for a plain rectangle
    notes: list[str] = field(default_factory=list)
    leads: list = field(default_factory=list)   # wire runs taken in, layout units
    title_pos: str | None = None   # the side the program moved the title to, off a neighbouring frame


def _key(p):
    return (round(p[0], 4), round(p[1], 4))


class Wiring:
    """Wire runs of the drawing as a graph in cm: nodes at every bend, end, pin and
    T junction; a crossing without a dot is no node."""

    def __init__(self, layout, s):
        self.s = s
        self.pins_at = defaultdict(list)
        for e in layout.elements:
            for name, p in e.pins.items():
                self.pins_at[_key((p[0]*s.x, p[1]*s.y))].append((e.id, name))
        polylines = [[_key((x*s.x, y*s.y)) for x, y in wire] for wire in layout.wires if len(wire) >= 2]
        nodes = set(self.pins_at)
        for line in polylines:
            nodes.update(line)
        self.adj = defaultdict(set)
        self.segments = []
        for line in polylines:
            for p, q in zip(line, line[1:]):
                if p == q:
                    continue
                inner = [n for n in nodes if n not in (p, q) and _on(n, p, q)]
                chain = [p, *sorted(inner, key=lambda n: math.dist(n, p)), q]
                for a, b in zip(chain, chain[1:]):
                    self.adj[a].add(b)
                    self.adj[b].add(a)
                    self.segments.append((a, b))
        parent = {}

        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x
        for a, bs in self.adj.items():
            for b in bs:
                parent[find(a)] = find(b)
        self.parts_of = defaultdict(set)
        for n, owners in self.pins_at.items():
            for part, _ in owners:
                self.parts_of[find(n)].add(part)
        self.component = find
        self.dots = [n for n in self.adj if len(self.adj[n]) + len(self.pins_at.get(n, ())) >= 3]

    def runs(self, start, members):
        """Wire runs leaving a member pin: (points, end kind, length cm, end node)."""
        out = []
        for first in sorted(self.adj.get(start, ())):
            path, prev, cur, length = [start], start, first, math.dist(start, first)
            while True:
                path.append(cur)
                owners = [p for p, _ in self.pins_at.get(cur, ())]
                degree = len(self.adj[cur]) + len(owners)
                if owners:
                    kind = "member" if set(owners) <= members else "part"
                    if kind == "member" and degree >= 3:
                        kind = "junction"
                    break
                if degree >= 3:
                    kind = "junction"
                    break
                if degree == 1:
                    kind = "end"
                    break
                nxt = next(n for n in self.adj[cur] if n != prev)
                if not _collinear(prev, cur, nxt):
                    kind = "bend"
                    break
                length += math.dist(cur, nxt)
                prev, cur = cur, nxt
            out.append((path, kind, length, cur))
        return out

    def turns_away(self, path, members):
        """True when the wire, past the bend at the end of path, runs on (through any
        further corners) straight to a part outside the group, like the input wire
        that turns down to the source: it is a connection, not the group's own lead."""
        prev, cur = path[-2], path[-1]
        for _ in range(len(self.adj) + 1):
            owners = {p for p, _ in self.pins_at.get(cur, ())}
            if owners and cur != path[-1]:
                return not owners & members
            nxt = [n for n in self.adj[cur] if n != prev]
            if len(nxt) != 1:
                return False
            prev, cur = cur, nxt[0]
        return False

    def drops(self, path):
        """True for a straight vertical run that ends on a horizontal line."""
        a, b = path[0], path[-1]
        if abs(a[0] - b[0]) > _EPS or not all(abs(p[0] - a[0]) < _EPS for p in path):
            return False
        return any(abs(n[1] - b[1]) < _EPS and abs(n[0] - b[0]) > _EPS for n in self.adj[b])

    def tap(self, before, node):
        """True when the run arriving from before meets a line at node from the side."""
        return not any(_collinear(before, node, other) for other in self.adj[node] if other != before)

    def private(self, node, members):
        return self.parts_of[self.component(node)] <= members

    def leads(self, pins, members):
        """The wire runs leaving the members' pins (cm points), each once, with whether a
        frame around the members takes it in: a run to another member or to a loose
        end always; a run to a bend or junction when it is short (a straight drop onto
        a rail may be longer) or when nothing but members hangs on that net. A run that
        carries straight on through a junction dot is the line itself, not a lead."""
        out, seen, runs = [], set(), []
        for p in pins:
            for run in self.runs(_key(p), members):
                sig = frozenset((run[0][0], run[0][-1]))
                if sig not in seen:
                    seen.add(sig)
                    runs.append(run)
        for path, kind, length, end in runs:
            reach = RAIL_REACH if self.drops(path) else LEAD_REACH
            near = length <= reach + _EPS
            if kind == "junction" and not self.private(end, members):
                near = near and self.tap(path[-2], end)
            if kind == "bend" and not self.private(end, members):
                # A lead that turns a corner toward a part outside the group (the
                # input wire to a source) crosses the edge as a connection.
                near = near and not self.turns_away(path, members)
            take = (kind == "member" or kind == "end"
                    or (kind in ("junction", "bend") and (near or self.private(end, members))))
            out.append((path, kind, take))
        return out


def _on(n, p, q):
    if abs(p[0] - q[0]) < _EPS and abs(n[0] - p[0]) < _EPS:
        return min(p[1], q[1]) + _EPS < n[1] < max(p[1], q[1]) - _EPS
    if abs(p[1] - q[1]) < _EPS and abs(n[1] - p[1]) < _EPS:
        return min(p[0], q[0]) + _EPS < n[0] < max(p[0], q[0]) - _EPS
    return False


def _collinear(a, b, c):
    return abs((b[0]-a[0])*(c[1]-b[1]) - (b[1]-a[1])*(c[0]-b[0])) < _EPS


def _grow(b, dx, dy=None):
    dy = dx if dy is None else dy
    return Box(b.x0 - dx, b.y0 - dy, b.x1 + dx, b.y1 + dy)


def _union(boxes):
    return Box(min(b.x0 for b in boxes), min(b.y0 for b in boxes),
               max(b.x1 for b in boxes), max(b.y1 for b in boxes))


def _hit(a, b):
    return a.x0 < b.x1 - _EPS and b.x0 < a.x1 - _EPS and a.y0 < b.y1 - _EPS and b.y0 < a.y1 - _EPS


def _inside(inner, outer):
    return (outer.x0 - _EPS <= inner.x0 and inner.x1 <= outer.x1 + _EPS
            and outer.y0 - _EPS <= inner.y0 and inner.y1 <= outer.y1 + _EPS)


def _seg_box(p, q, pad=0.0):
    return Box(min(p[0], q[0]) - pad, min(p[1], q[1]) - pad, max(p[0], q[0]) + pad, max(p[1], q[1]) + pad)


@dataclass
class Shape:
    """A rectangle with rectangular notches cut from its outline, in cm."""
    rect: Box
    notches: list = field(default_factory=list)

    def area(self):
        return (self.rect.x1-self.rect.x0)*(self.rect.y1-self.rect.y0) - sum(
            (n.x1-n.x0)*(n.y1-n.y0) for n in self._clipped())

    def _clipped(self):
        r = self.rect
        out = []
        for n in self.notches:
            c = Box(max(n.x0, r.x0), max(n.y0, r.y0), min(n.x1, r.x1), min(n.y1, r.y1))
            if c.x1 - c.x0 > _EPS and c.y1 - c.y0 > _EPS:
                out.append(c)
        return out

    def covers(self, box):
        return _inside(box, self.rect) and not any(_hit(box, n) for n in self._clipped())

    def touches(self, box):
        if not _hit(box, self.rect):
            return False
        parts = [Box(max(box.x0, self.rect.x0), max(box.y0, self.rect.y0),
                     min(box.x1, self.rect.x1), min(box.y1, self.rect.y1))]
        for n in self._clipped():
            rest = []
            for p in parts:
                rest.extend(_subtract(p, n))
            parts = rest
        return any(p.x1 - p.x0 > _EPS and p.y1 - p.y0 > _EPS for p in parts)

    def outline(self):
        """Corner points counter-clockwise from the lower left, or None for a rectangle."""
        notches = self._clipped()
        if not notches:
            return None
        r = self.rect
        xs = sorted({r.x0, r.x1, *(v for n in notches for v in (n.x0, n.x1))})
        ys = sorted({r.y0, r.y1, *(v for n in notches for v in (n.y0, n.y1))})
        filled = set()
        for i in range(len(xs) - 1):
            for j in range(len(ys) - 1):
                cx, cy = (xs[i]+xs[i+1])/2, (ys[j]+ys[j+1])/2
                if not any(n.x0 < cx < n.x1 and n.y0 < cy < n.y1 for n in notches):
                    filled.add((i, j))
        return _trace(filled, xs, ys)

    def edges(self):
        pts = self.outline()
        if pts is None:
            r = self.rect
            pts = [(r.x0, r.y0), (r.x1, r.y0), (r.x1, r.y1), (r.x0, r.y1)]
        return list(zip(pts, pts[1:] + pts[:1]))


def _subtract(a, n):
    """a minus n as up to four boxes."""
    if not _hit(a, n):
        return [a]
    out = []
    if n.x0 > a.x0:
        out.append(Box(a.x0, a.y0, n.x0, a.y1))
    if n.x1 < a.x1:
        out.append(Box(n.x1, a.y0, a.x1, a.y1))
    lo, hi = max(a.x0, n.x0), min(a.x1, n.x1)
    if n.y0 > a.y0:
        out.append(Box(lo, a.y0, hi, n.y0))
    if n.y1 < a.y1:
        out.append(Box(lo, n.y1, hi, a.y1))
    return out


def _trace(filled, xs, ys):
    """Outline of a set of grid cells (one piece, no holes), counter-clockwise."""
    edges = {}
    for (i, j) in filled:
        if (i, j-1) not in filled:
            edges[(i, j)] = (i+1, j)          # bottom, left to right
        if (i+1, j) not in filled:
            edges[(i+1, j)] = (i+1, j+1)      # right, upward
        if (i, j+1) not in filled:
            edges[(i+1, j+1)] = (i, j+1)      # top, right to left
        if (i-1, j) not in filled:
            edges[(i, j+1)] = (i, j)          # left, downward
    if not edges:
        return None
    start = min(edges, key=lambda p: (p[1], p[0]))
    loop, cur = [start], edges[start]
    while cur != start and len(loop) <= len(edges):
        loop.append(cur)
        cur = edges.get(cur)
        if cur is None:
            return None
    pts = [(xs[i], ys[j]) for i, j in loop]
    out = []
    for k, p in enumerate(pts):
        a, b = pts[k-1], pts[(k+1) % len(pts)]
        if not _collinear(a, p, b):
            out.append(p)
    return out


class _Group:
    def __init__(self, members):
        self.members = set(members)
        self.ink = []         # member symbols, labels and leads (cm)
        self.own_text = []    # free text sitting on the group
        self.runs = []        # (cm points, end kind, taken in?) wire runs from member pins
        self.lead_segments = {}
        self.notes = []


def _title_box(rect, title, s, prof):
    """Where a frame's title prints (cm), as geometry.region_label_box places it."""
    from .geometry import REGION_INSET, REGION_LABEL_GAP, font_of, text_size
    label, pos, size, weight = title
    if not label:
        return None
    w, h = text_size(label, font_of(size, prof), weight or "normal")
    g, cx, cy = REGION_LABEL_GAP, (rect.x0 + rect.x1)/2, (rect.y0 + rect.y1)/2
    x, y = {"below": (cx, rect.y0 - g - h/2), "above": (cx, rect.y1 + g + h/2),
            "left": (rect.x0 - g - w/2, cy), "right": (rect.x1 + g + w/2, cy),
            "inside": (cx, rect.y1 - REGION_INSET - h/2)}.get(pos or "below", (cx, rect.y0 - g - h/2))
    return Box(x - w/2, y - h/2, x + w/2, y + h/2)


def fit_frames(layout, s, prof, groups, shape="rect", titles=None):
    """One Fit per entry of groups (lists of element ids) or None where a group has no
    visible member; frames are fitted together so neighbours share the gaps. shape is
    one of SHAPES for every group, or a list with one per group. titles, one
    (label, label_pos, size, font_weight) per group, lets a frame that holds others
    keep their titles inside too."""
    shapes = list(shape) if isinstance(shape, (list, tuple)) else [shape]*len(groups)
    if any(x not in SHAPES for x in shapes):
        raise ValueError(f"shape must be one of {list(SHAPES)}")
    elements = {e.id: e for e in layout.elements}
    prints = {}
    for e in layout.elements:
        try:
            prints[e.id] = footprint(e, s, prof)
        except (KeyError, ValueError):
            continue
    wiring = Wiring(layout, s)
    texts, marks = [], []      # marks: texts that label a point on a wire (arrows)
    for ann in layout.annotations if hasattr(layout, "annotations") else []:
        try:
            texts.append(annotation_box(ann, s, prof))
        except (KeyError, ValueError, TypeError):
            continue
        if getattr(ann, "arrow", None):
            marks.append((texts[-1], (ann.at[0]*s.x, ann.at[1]*s.y)))
    # Measurement marks (sensor rings, voltage taps) with their arrows and labels.
    try:
        from . import meters as meter_marks
        for item in meter_marks.placed(layout, s, prof):
            if item is not None:
                texts.append(meter_marks.extent(item[3], label=True))
    except (KeyError, ValueError, TypeError):
        pass
    state = []
    for members in groups:
        g = _Group([m for m in members if m in elements])
        for m in g.members:
            fp = prints.get(m)
            if fp is None:
                continue
            g.ink += [*fp.bodies, *fp.labels]
            if "source_wave" in fp.extra:
                g.ink.append(fp.extra["source_wave"]["box"])
            # A symbol's stubs from its pins to its body are its own ink, except a stub
            # whose pin sits on a part outside the group (a diode on a transformer
            # winding): that one is taken in like a wire lead, and where the next
            # stage's frame needs the room the edge crosses it between the two.
            for p, q in fp.leads:
                if any(o not in g.members for end in (p, q) for o, _ in wiring.pins_at.get(_key(end), ())):
                    g.lead_segments[len(g.runs)] = [(p, q)]
                    g.runs.append(([p, q], "stub", True))
                else:
                    g.ink.append(_seg_box(p, q))
        if not g.ink:
            state.append(None)
            continue
        pins = [(p[0]*s.x, p[1]*s.y) for m in sorted(g.members) for p in elements[m].pins.values()]
        for path, kind, take in wiring.leads(pins, g.members):
            g.lead_segments[len(g.runs)] = list(zip(path, path[1:]))
            g.runs.append((path, kind, take))
        state.append(g)
    # Free text among a group's symbols, or wholly inside the wiring the group takes
    # in (the "+ v_o -" inside the output loop) and not inside another group's, is
    # the group's own: its frame takes it in.
    centre = lambda t, b: b.x0 <= (t.x0+t.x1)/2 <= b.x1 and b.y0 <= (t.y0+t.y1)/2 <= b.y1
    spans = {gi: _union(g.ink + [_seg_box(p, q) for path, _, take in g.runs if take for p, q in zip(path, path[1:])])
             for gi, g in enumerate(state) if g is not None}
    # An arrow mark names the wire it sits on: it is the group's only on one of the
    # group's own leads (the I_O arrow on the output line beside the 20 MHz probe
    # stays out of the probe's frame).
    def on_leads(g, at):
        return any(_inside(Box(*at, *at), _seg_box(p, q, 0.02))
                   for path, _, take in g.runs if take for p, q in zip(path, path[1:]))
    for gi, g in enumerate(state):
        if g is None:
            continue
        core = _union(g.ink)
        g.own_text = [t for t in texts if centre(t, core) or (
            _inside(t, spans[gi]) and not any(centre(t, spans[gj]) for gj in spans if gj != gi
                                              and not g.members <= state[gj].members)
            and all(on_leads(g, at) for m, at in marks if m is t))]
        g.ink += g.own_text

    def lead_boxes(g, active):
        out = []
        for k, (path, kind, take) in enumerate(g.runs):
            if not take or k not in active:
                continue
            boxes = [_seg_box(p, q, LEAD_PAD) for p, q in zip(path, path[1:])]
            if kind in ("junction", "bend"):
                boxes.append(_grow(Box(*path[-1], *path[-1]), max(LEAD_PAD, DOT_CLEAR)))
            out.append((k, boxes))
        return out

    # Other parts, their labels and free text stay outside every frame.
    foreign = defaultdict(list)
    for gi, g in enumerate(state):
        if g is None:
            continue
        for eid, fp in prints.items():
            if eid in g.members:
                continue
            for b in [*fp.bodies, *fp.labels]:
                foreign[gi].append(_grow(b, PART_CLEAR))
        for t in texts:
            if t not in g.own_text:
                foreign[gi].append(_grow(t, PART_CLEAR))

    # Neighbouring groups: a frame stays on its side of a straight wall between the
    # two groups, half the frame gap short of it.
    # What each group cannot do without: its ink with the least padding, and its wire
    # runs with their clearance (needs); its symbols, labels and own text alone (cores).
    # (holds: the symbols with the least padding and the leads just covered.)
    needs, holds, cores, bare = {}, {}, {}, {}
    for gi, g in enumerate(state):
        if g is None:
            continue
        boxes = [_grow(b, MIN_PAD) for b in g.ink]
        cores[gi] = _union(boxes)
        bare[gi] = _grow(_union(g.ink), BARE)
        segs = [(p, q) for path, kind, take in g.runs if take for p, q in zip(path, path[1:])]
        # A stub on the next stage's part gives way to that stage's frame.
        held = [(p, q) for path, kind, take in g.runs if take and kind != "stub" for p, q in zip(path, path[1:])]
        holds[gi] = _union(boxes + [_seg_box(p, q, LEAD_HOLD) for p, q in held])
        needs[gi] = _union(boxes + [_seg_box(p, q, WIRE_CLEAR) for p, q in segs])
    # A frame whose members include another frame's members (a test boundary around
    # stages) holds that frame inside it; frames that share members are not neighbours.
    sets = {gi: g.members for gi, g in enumerate(state) if g is not None}
    nested = {i: [j for j in sets if j != i and sets[j] < sets[i]] for i in sets}
    walls = defaultdict(list)
    for i in needs:
        for j in needs:
            if i == j or sets[i] & sets[j]:
                continue
            # Leads or clearances of the two may reach past each other (modules set
            # close, a diode on a winding). The wall goes where both keep their
            # symbols and leads, with the full gap if there is room, else with what
            # room there is (the check then names the two frames as crowded); only
            # where the leads themselves meet does it go between the symbols alone,
            # and a lead beyond it stays outside (the check names it).
            wall = (_wall(needs[i], needs[j], needs[i], needs[j], needs[j], FRAME_GAP)
                    or _wall(holds[i], holds[j], needs[i], needs[j], needs[j], FRAME_GAP)
                    or _wall(holds[i], holds[j], needs[i], needs[j], needs[j])
                    or _wall(cores[i], cores[j], needs[i], needs[j], needs[j])
                    or _wall(bare[i], bare[j], needs[i], needs[j], needs[j]))
            if wall is not None:
                walls[i].append(wall)
            else:
                walls[i] += [_grow(x, FRAME_GAP + MIN_PAD) for x in state[j].ink]

    def fit(gi):
        g = state[gi]
        avoid = foreign[gi] + walls[gi]
        active = {k for k, (_, _, take) in enumerate(g.runs) if take}
        for _ in range(len(g.runs) + 1):
            result, dropped = _fit_one(g, lead_boxes(g, active), avoid, wiring, shapes[gi], foreign[gi])
            if not dropped:
                break
            active -= dropped
        return result, active, avoid

    done = {gi: fit(gi) for gi in sets if not nested[gi]}
    _match_peers(state, done, elements, wiring)
    _even_rows(state, done, wiring)
    pos = {gi: (titles[gi][1] if titles else None) for gi in sets}
    if titles:
        _clear_titles(done, sets, walls, foreign, titles, pos, fit, s, prof)
    # Enclosing frames last, smallest first, around the frames they hold: the full
    # frame gap where there is room, down to OUTER_GAP beside a part outside.
    for gi in sorted((gi for gi in sets if nested[gi]), key=lambda gi: len(sets[gi])):
        state[gi].ink += [_grow(done[j][0][0].rect, OUTER_GAP - BARE) for j in nested[gi]]
        for j in nested[gi]:
            box = _title_box(done[j][0][0].rect, (titles[j][0], pos[j], *titles[j][2:]), s, prof) if titles else None
            if box is not None:
                state[gi].ink.append(_grow(box, OUTER_GAP - BARE))
        done[gi] = fit(gi)
    return [None if g is None else _to_units(done[gi][0], g, done[gi][1], s,
                                             pos[gi] if titles and pos[gi] != titles[gi][1] else None)
            for gi, g in enumerate(state)]


def _clear_titles(done, sets, walls, foreign, titles, pos, fit, s, prof):
    """A frame's title prints outside it, below unless the table says (review
   of PR #366: the four-switch stage's title sat on the top edge of the interlock
    frame below it). Where it would sit on a neighbouring frame: a title the table
    leaves to the program goes to the other side (above or below) when that side is
    clear, else the neighbour is fitted again keeping clear of it; a title the table
    places keeps its side when the neighbour can give way, else it goes to the other
    side when that is clear (the model placed it before the program fitted the
    frames). Otherwise the check names it."""
    def blocked(i, box):
        keep = _grow(box, PART_CLEAR)
        return [j for j in done if j != i and not sets[i] & sets[j] and done[j][0][0].touches(keep)]

    def flip(i, rect, label, size, weight):
        side = pos[i] or "below"
        if side not in ("above", "below"):
            return False
        other = "above" if side == "below" else "below"
        box = _title_box(rect, (label, other, size, weight), s, prof)
        if blocked(i, box) or any(_hit(_grow(box, PART_CLEAR), a) for a in foreign[i]):
            return False
        pos[i] = other
        return True

    def give_way(hit, box):
        keep, moved = _grow(box, PART_CLEAR), False
        for j in hit:
            walls[j].append(keep)
            trial = fit(j)
            if trial[0][0].touches(keep):
                walls[j].pop()
                continue
            done[j] = trial
            moved = True
        return moved

    for _ in range(2):
        changed = False
        for i in sorted(done):
            label, asked, size, weight = titles[i]
            if not label or (asked or "below") == "inside":
                continue
            rect = done[i][0][0].rect
            box = _title_box(rect, (label, pos[i], size, weight), s, prof)
            hit = blocked(i, box)
            if not hit:
                continue
            if asked is None:
                changed |= flip(i, rect, label, size, weight) or give_way(hit, box)
            else:
                changed |= give_way(hit, box)
                if blocked(i, box):
                    changed |= flip(i, rect, label, size, weight)
        if not changed:
            break


def _wall(a, b, need_a, need_b, extent, least=0.0):
    """The wall that keeps a's frame off b's side, or None when boxes a and b (what
    the two groups keep clear of each other) do not stand at least `least` apart on
    either axis. The wall goes across the widest gap, at the middle of the two needs
    kept inside the gap between a and b, half the frame gap short of it (half the gap
    between a and b where that is narrower than the frame gap). extent is how far
    the wall reaches across."""
    reach = PAD + FRAME_GAP
    best = None
    for axis in (0, 1):
        lo_a, hi_a = (a.x0, a.x1) if axis == 0 else (a.y0, a.y1)
        lo_b, hi_b = (b.x0, b.x1) if axis == 0 else (b.y0, b.y1)
        na = (need_a.x0, need_a.x1) if axis == 0 else (need_a.y0, need_a.y1)
        nb = (need_b.x0, need_b.x1) if axis == 0 else (need_b.y0, need_b.y1)
        if hi_a <= lo_b:
            side, near, far, mid = 1, hi_a, lo_b, (na[1] + nb[0])/2
        elif hi_b <= lo_a:
            side, near, far, mid = -1, hi_b, lo_a, (nb[1] + na[0])/2
        else:
            continue
        if far - near < least - _EPS:
            continue
        half = min(FRAME_GAP, far - near)/2
        mid = min(max(mid, near + half), far - half)
        if best is None or far - near > best[0]:
            best = (far - near, axis, side, mid, half)
    if best is None:
        return None
    _, axis, side, mid, half = best
    e = extent
    if axis == 0:
        return (Box(mid - half, e.y0 - reach, e.x1 + reach, e.y1 + reach) if side > 0
                else Box(e.x0 - reach, e.y0 - reach, mid + half, e.y1 + reach))
    return (Box(e.x0 - reach, mid - half, e.x1 + reach, e.y1 + reach) if side > 0
            else Box(e.x0 - reach, e.y0 - reach, e.x1 + reach, mid + half))


# Printed cm: tops (or bottoms) of side-by-side frames closer than this are made equal,
# so their titles read as one row (the validator's TITLE_ROW_SLACK).
ROW_SLACK = 0.3


def _even_rows(state, done, wiring):
    """Side-by-side frames whose tops (bottoms) nearly line up share one top (bottom)."""
    ids = sorted(done)
    for edge in ("top", "bottom"):
        for i in ids:
            for j in ids:
                if j <= i:
                    continue
                a, b = done[i][0][0].rect, done[j][0][0].rect
                if not (a.x1 <= b.x0 or b.x1 <= a.x0):
                    continue
                if min(a.y1, b.y1) - max(a.y0, b.y0) < 0.5*min(a.y1 - a.y0, b.y1 - b.y0):
                    continue
                va, vb = (a.y1, b.y1) if edge == "top" else (a.y0, b.y0)
                if abs(va - vb) < _EPS or abs(va - vb) > ROW_SLACK:
                    continue
                for v in ((max(va, vb), min(va, vb)) if edge == "top" else (min(va, vb), max(va, vb))):
                    trials = {}
                    for k in (i, j):
                        (sh, notes), active, avoid = done[k]
                        r = sh.rect
                        trial = Shape(Box(r.x0, r.y0, r.x1, v) if edge == "top" else Box(r.x0, v, r.x1, r.y1), sh.notches)
                        hard = _holds(state[k], active)
                        if (not all(trial.covers(x) for x in hard if sh.covers(x))
                                or not _no_worse(trial, sh, wiring, avoid, _foreign_lines(state[k], active, wiring))):
                            break
                        trials[k] = trial
                    else:
                        for k, trial in trials.items():
                            (sh, notes), active, avoid = done[k]
                            done[k] = ((trial, notes), active, avoid)
                        break


def _match_peers(state, done, elements, wiring):
    """Frames of comparable stages (the same kinds of parts) stacked in a column share
    their left and right edges, and side by side in a row share their tops and bottoms,
    where that keeps other parts and frames out."""
    sig = {gi: sorted(elements[m].kind for m in state[gi].members) for gi in done}
    for axis in (0, 1):
        groups = defaultdict(list)
        for gi, kinds in sig.items():
            if len(kinds) >= 2:
                groups[tuple(kinds)].append(gi)
        for peers in groups.values():
            rects = {gi: done[gi][0][0].rect for gi in peers}
            span = (lambda r: (r.x0, r.x1)) if axis == 0 else (lambda r: (r.y0, r.y1))
            cross = (lambda r: (r.y0, r.y1)) if axis == 0 else (lambda r: (r.x0, r.x1))
            # Peers that line up: overlapping spans, apart across them.
            lined = [gi for gi in peers if any(
                gj != gi and min(span(rects[gi])[1], span(rects[gj])[1]) - max(span(rects[gi])[0], span(rects[gj])[0])
                > 0.5*min(span(rects[gi])[1] - span(rects[gi])[0], span(rects[gj])[1] - span(rects[gj])[0])
                and (cross(rects[gi])[1] <= cross(rects[gj])[0] + _EPS or cross(rects[gj])[1] <= cross(rects[gi])[0] + _EPS)
                for gj in peers)]
            if len(lined) < 2:
                continue
            for lo, hi in ((min(span(rects[gi])[0] for gi in lined), max(span(rects[gi])[1] for gi in lined)),
                           (max(span(rects[gi])[0] for gi in lined), min(span(rects[gi])[1] for gi in lined))):
                trials = {}
                for gi in lined:
                    (sh, notes), active, avoid = done[gi]
                    r = sh.rect
                    box = Box(lo, r.y0, hi, r.y1) if axis == 0 else Box(r.x0, lo, r.x1, hi)
                    trial = Shape(box, sh.notches)
                    hard = _holds(state[gi], active)
                    if (not all(trial.covers(b) for b in hard if sh.covers(b))
                            or not _no_worse(trial, sh, wiring, avoid, _foreign_lines(state[gi], active, wiring))):
                        break
                    trials[gi] = trial
                else:
                    for gi, trial in trials.items():
                        (sh, notes), active, avoid = done[gi]
                        done[gi] = ((trial, notes), active, avoid)
                    break
            _same_length(lined, done, wiring, 1 - axis, state)
            # Peers keep one outline: a corner is cut from all of them or from none.
            carved = [gi for gi in lined if "carved" in done[gi][0][1]]
            if carved and len(carved) < len(lined):
                for gi in carved:
                    (sh, notes), active, avoid = done[gi]
                    plain = Shape(sh.rect, [])
                    if not any(plain.touches(a) for a in avoid):
                        done[gi] = ((plain, [n for n in notes if n != "carved"]), active, avoid)


def _same_length(peers, done, wiring, dim, state=None):
    """Peers take one width (dim 0, frames side by side) or height (dim 1, frames in a
    column): the length most of them can take, grown or shrunk at whichever end stays
    clear of wires and frames and keeps the members and their leads inside, leaving
    the least difference to the peers that cannot; of two equal choices the one that
    stretches frames least (no empty band added to match a peer that cannot follow
    anyway), then the longer."""
    size = (lambda r: r.x1 - r.x0) if dim == 0 else (lambda r: r.y1 - r.y0)

    def reach(gi, target):
        (sh, notes), active, avoid = done[gi]
        r, change = sh.rect, target - size(sh.rect)
        if abs(change) < _EPS:
            return sh
        keep, lines = [], ()
        if state is not None:
            g = state[gi]
            lines = _foreign_lines(g, active, wiring)
            keep = [b for b in _holds(g, active) if sh.covers(b)]
        for share in (0, 1, 0.5):           # all at one end, all at the other, split
            a, b = change*share, change*(1 - share)
            box = Box(r.x0 - a, r.y0, r.x1 + b, r.y1) if dim == 0 else Box(r.x0, r.y0 - a, r.x1, r.y1 + b)
            trial = Shape(box, sh.notches)
            if all(trial.covers(k) for k in keep) and _no_worse(trial, sh, wiring, avoid, lines):
                return trial
        return None

    best = None
    for target in sorted({round(size(done[gi][0][0].rect), 6) for gi in peers}, reverse=True):
        shapes = {gi: reach(gi, target) for gi in peers}
        shapes = {gi: sh for gi, sh in shapes.items() if sh is not None}
        lengths = [size((shapes[gi] if gi in shapes else done[gi][0][0]).rect) for gi in peers]
        moved = sum(abs(size(sh.rect) - size(done[gi][0][0].rect)) for gi, sh in shapes.items())
        score = (len(shapes), -round(max(lengths) - min(lengths), 6), -round(moved, 6))
        if best is None or score > best[0]:
            best = (score, shapes)
    for gi, trial in (best[1] if best else {}).items():
        (sh, notes), active, avoid = done[gi]
        done[gi] = ((trial, notes), active, avoid)


def _fit_one(g, leads, avoid, wiring, shape, parts=()):
    """The frame around one group and the leads it has to leave out (see _fit_from).

    Where the rectangle leaves a lead out, takes another part in or runs along its label
    (an auxiliary source tapped just before a stage), and the members leave that corner
    empty, a contour frame starts from the corner cut away instead, when that does better."""
    plain = _fit_from(None, g, leads, avoid, wiring, shape, parts)
    trouble = lambda fit: (fit[0][1].count("clash"), len(fit[1]), fit[0][1].count("squeezed"))
    if shape != "contour" or not any(trouble(plain)):
        return plain
    pieces = [_grow(b, PAD) for b in g.ink] + [b for _, boxes in leads for b in boxes]
    whole = Shape(_union(pieces))
    cut = _carve(whole, pieces, _other_lines(g, leads, wiring), [a for a in avoid if whole.touches(a)])
    if cut is whole:
        return plain
    carved = _fit_from(cut, g, leads, avoid, wiring, shape, parts)
    carved[0][1].append("carved")
    return min(plain, carved, key=trouble)


def _other_lines(g, leads, wiring):
    """The wire segments that are not the group's own leads."""
    own = {frozenset(_key(p) for p in seg) for k, _ in leads for seg in g.lead_segments.get(k, ())}
    return [(a, b) for a, b in wiring.segments if frozenset((a, b)) not in own]


def _fit_from(start, g, leads, avoid, wiring, shape, parts=()):
    """parts: the avoid boxes that are other parts' symbols and labels. One the frame
    cannot keep out is taken in whole (the check then names it as sitting in the frame
    without being a member) rather than cut by an edge. start: the shape to begin with,
    the padded rectangle around everything when None."""
    parts = {id(a) for a in parts}
    hard = [_grow(b, MIN_PAD) for b in g.ink]
    soft = [_grow(b, PAD) for b in g.ink]
    lead_pieces = [(k, b) for k, boxes in leads for b in boxes]
    target = _union(soft + [b for _, b in lead_pieces])
    sh = start or Shape(target)
    notes = []
    # Shapes that keep every member inside, as near the padded target as other parts allow.
    bare = [_grow(b, BARE) for b in g.ink]
    for _ in range(12):
        clash = next((a for a in avoid if sh.touches(a)), None)
        if clash is None:
            break
        best = None
        for notched, trial in _clearings(sh, clash):
            # Pulling a side in keeps the frame a plain rectangle: first with the least
            # padding, then even closer to the ink; a notch is the last resort, and
            # only the one corner a contour frame may lose, large enough to read.
            if notched and not (shape == "contour" and _one_corner(trial)):
                continue
            if all(trial.covers(b) for b in hard):
                cost = (2 if notched else 0, sh.area() - trial.area())
            elif not notched and all(trial.covers(b) for b in bare):
                cost = (1, sh.area() - trial.area())
            else:
                continue
            if best is None or cost < best[0]:
                best = (cost, trial)
        if best is None and id(clash) in parts:
            # Text set close to a member (a label beside a free note): run the edge
            # through the narrow gap between the two, as close to both as it must.
            for room in (BARE, SLIT):
                tight = _grow(clash, room - PART_CLEAR)
                close = bare if room == BARE else [_grow(b, room) for b in g.ink]
                for notched, trial in _clearings(sh, tight):
                    if not notched and all(trial.covers(b) for b in close):
                        cost = (3, sh.area() - trial.area())
                        if best is None or cost < best[0]:
                            best = (cost, trial)
                if best is not None:
                    bare = close
                    break
            if best is not None:
                notes.append("squeezed")
                avoid = [tight if a is clash else a for a in avoid]
                parts.add(id(tight))
        if best is None:
            notes.append("clash")
            avoid = [a for a in avoid if a is not clash]
            if id(clash) in parts:
                taken = _grow(clash, PAD - PART_CLEAR)
                hard.append(_grow(taken, MIN_PAD - PAD))
                soft.append(taken)
                sh = Shape(_union([sh.rect, taken]), [n for n in sh.notches if not _hit(n, taken)])
            continue
        sh = best[1]
    # Pull sides that were padded past their parts back to PAD where nothing needs them.
    sh = _settle(sh, soft, lead_pieces)
    others = _foreign_lines(g, [k for k, _ in leads], wiring)
    held = [_grow(b, -LEAD_PAD + LEAD_HOLD) for _, b in lead_pieces]
    sh = _stop_short(sh, [b for b in hard + held if sh.covers(b)], others)
    if shape == "contour":
        carved = _carve(sh, soft + [b for _, b in lead_pieces], _other_lines(g, leads, wiring))
        if carved is not sh:
            notes.append("carved")
        sh = carved
    # Edges move off wires and dots without letting go of a lead they hold.
    sh = _clear_edges(sh, ([b for b in hard if sh.covers(b)] or bare) + [b for b in held if sh.covers(b)],
                      avoid, wiring, others)
    dropped = {k for k, b in lead_pieces if not sh.covers(_grow(b, -LEAD_PAD + LEAD_HOLD))}
    return (sh, notes), dropped


def _clearings(sh, a):
    """Ways to keep box a out of shape sh: pull one side in, or cut a notch from the
    nearest corner or edge."""
    r = sh.rect
    out = []
    if a.x0 > r.x0:
        out.append((False, Shape(Box(r.x0, r.y0, min(r.x1, a.x0), r.y1), sh.notches)))
    if a.x1 < r.x1:
        out.append((False, Shape(Box(max(r.x0, a.x1), r.y0, r.x1, r.y1), sh.notches)))
    if a.y0 > r.y0:
        out.append((False, Shape(Box(r.x0, r.y0, r.x1, min(r.y1, a.y0)), sh.notches)))
    if a.y1 < r.y1:
        out.append((False, Shape(Box(r.x0, max(r.y0, a.y1), r.x1, r.y1), sh.notches)))
    big = 1e3
    for nx0, nx1 in ((r.x0 - big, a.x1), (a.x0, r.x1 + big), (a.x0, a.x1)):
        for ny0, ny1 in ((r.y0 - big, a.y1), (a.y0, r.y1 + big), (a.y0, a.y1)):
            if (nx0, nx1) == (a.x0, a.x1) and (ny0, ny1) == (a.y0, a.y1):
                continue   # a hole, not a notch
            out.append((True, Shape(r, [*sh.notches, Box(nx0, ny0, nx1, ny1)])))
    return out


def _one_corner(sh):
    """True for a shape with one notch, cut from a corner, whose sides and what it
    leaves of the frame are all at least NOTCH_SIDE (an L, never a jag)."""
    cut = sh._clipped()
    if len(cut) != 1 or len(sh.notches) != 1:
        return False
    r, c = sh.rect, cut[0]
    corner = ((c.x0 <= r.x0 + _EPS or c.x1 >= r.x1 - _EPS) and (c.y0 <= r.y0 + _EPS or c.y1 >= r.y1 - _EPS)
              and not (c.x0 <= r.x0 + _EPS and c.x1 >= r.x1 - _EPS)
              and not (c.y0 <= r.y0 + _EPS and c.y1 >= r.y1 - _EPS))
    w, h = c.x1 - c.x0, c.y1 - c.y0
    return corner and min(w, h, (r.x1 - r.x0) - w, (r.y1 - r.y0) - h) >= NOTCH_SIDE - _EPS


def _settle(sh, soft, leads):
    need = _union(soft + [b for _, b in leads])
    r = sh.rect
    return Shape(Box(max(r.x0, need.x0), max(r.y0, need.y0), min(r.x1, need.x1), min(r.y1, need.y1)), sh.notches)


def _stop_short(sh, keep, lines):
    """A side padded out past another stage's wire running along it (a return wire
    just above the next module's top label) comes back to stay short of that wire,
    as far as the members and their leads allow: the wire is not this frame's
    (review of PR #366, round 2: module 3's top edge took module 2's return
    wire in, module 2's stopped on module 1's)."""
    r = sh.rect
    if not keep:
        return sh
    k = _union(keep)
    x0, y0, x1, y1 = r.x0, r.y0, r.x1, r.y1
    for p, q in lines:
        if abs(p[1] - q[1]) < _EPS:
            y = p[1]
            if min(max(p[0], q[0]), x1) - max(min(p[0], q[0]), x0) <= WIRE_CLEAR:
                continue
            if k.y1 + _EPS < y < y1:
                y1 = min(y1, max(k.y1, y - WIRE_CLEAR))
            elif y0 < y < k.y0 - _EPS:
                y0 = max(y0, min(k.y0, y + WIRE_CLEAR))
        elif abs(p[0] - q[0]) < _EPS:
            x = p[0]
            if min(max(p[1], q[1]), y1) - max(min(p[1], q[1]), y0) <= WIRE_CLEAR:
                continue
            if k.x1 + _EPS < x < x1:
                x1 = min(x1, max(k.x1, x - WIRE_CLEAR))
            elif x0 < x < k.x0 - _EPS:
                x0 = max(x0, min(k.x0, x + WIRE_CLEAR))
    if (x0, y0, x1, y1) == (r.x0, r.y0, r.x1, r.y1):
        return sh
    trial = Shape(Box(x0, y0, x1, y1), sh.notches)
    return trial if all(trial.covers(b) for b in keep) else sh


def _hugs(notch, rect, lines):
    """True when a wire runs beside an inner edge of the notch (closer than NOTCH_WIRE_CLEAR)."""
    c = Box(max(notch.x0, rect.x0), max(notch.y0, rect.y0), min(notch.x1, rect.x1), min(notch.y1, rect.y1))
    inner = []
    if c.x0 > rect.x0 + _EPS:
        inner.append(("v", c.x0, c.y0, c.y1))
    if c.x1 < rect.x1 - _EPS:
        inner.append(("v", c.x1, c.y0, c.y1))
    if c.y0 > rect.y0 + _EPS:
        inner.append(("h", c.y0, c.x0, c.x1))
    if c.y1 < rect.y1 - _EPS:
        inner.append(("h", c.y1, c.x0, c.x1))
    for a, b in lines:
        for axis, v, lo, hi in inner:
            if axis == "h" and abs(a[1] - b[1]) < _EPS and abs(a[1] - v) < NOTCH_WIRE_CLEAR:
                if min(hi, max(a[0], b[0])) - max(lo, min(a[0], b[0])) > WIRE_CLEAR:
                    return True
            if axis == "v" and abs(a[0] - b[0]) < _EPS and abs(a[0] - v) < NOTCH_WIRE_CLEAR:
                if min(hi, max(a[1], b[1])) - max(lo, min(a[1], b[1])) > WIRE_CLEAR:
                    return True
    return False


def _carve(sh, pieces, lines, clear=()):
    """Cut away the largest corner the pieces leave empty, if it is large enough to read
    and the frame has no corner cut yet. With boxes to clear: the corner that takes the
    most of them out of the frame, and none if no corner takes one out."""
    if sh.notches:
        return sh
    r = sh.rect
    area = (r.x1 - r.x0)*(r.y1 - r.y0)
    best = None
    for fx in (False, True):
        for fy in (False, True):
            # A notch spans [x, corner] across; its depth is set by the pieces it would reach.
            for x in sorted({p.x0 if fx else p.x1 for p in pieces} | {r.x0, r.x1}):
                inside = [p for p in pieces if (p.x0 < x - _EPS if fx else p.x1 > x + _EPS)]
                if not inside:
                    continue
                w = x - r.x0 if fx else r.x1 - x
                y = min(p.y0 for p in inside) if fy else max(p.y1 for p in inside)
                h = y - r.y0 if fy else r.y1 - y
                rest_w, rest_h = (r.x1 - r.x0) - w, (r.y1 - r.y0) - h
                if min(w, h, rest_w, rest_h) < NOTCH_SIDE or w*h < NOTCH_SHARE*area:
                    continue
                notch = Box(r.x0 - 1e3 if fx else x, r.y0 - 1e3 if fy else y,
                            x if fx else r.x1 + 1e3, y if fy else r.y1 + 1e3)
                if _hugs(notch, r, lines):
                    continue
                freed = sum(not Shape(r, [notch]).touches(a) for a in clear)
                if clear and not freed:
                    continue
                if best is None or (freed, w*h) > best[0]:
                    best = ((freed, w*h), notch)
    return Shape(r, [*sh.notches, best[1]]) if best else sh


class _Local:
    """The wires, dots and keep-outs near a box: frames are tried many times over in
    one place, so each try looks only at what is close."""

    def __init__(self, wiring, avoid, box):
        if not hasattr(wiring, "seg_boxes"):
            wiring.seg_boxes = [_seg_box(a, b) for a, b in wiring.segments]
        kept = [k for k, b in enumerate(wiring.seg_boxes) if _hit(b, box)]
        self.segments = [wiring.segments[k] for k in kept]
        self.seg_boxes = [wiring.seg_boxes[k] for k in kept]
        self.dots = [d for d in wiring.dots if box.x0 <= d[0] <= box.x1 and box.y0 <= d[1] <= box.y1]
        self.avoid = [a for a in avoid if _hit(a, box)]


def _holds(g, active):
    """What a frame moved after the fit keeps inside: the members' ink with the least
    padding and the leads it took in (lining peers up must not cut a lead)."""
    return ([_grow(b, MIN_PAD) for b in g.ink]
            + [_seg_box(p, q, MIN_PAD) for k, (path, _, _) in enumerate(g.runs) if k in active
               for p, q in zip(path, path[1:])])


def _foreign_lines(g, active, wiring):
    """The wire pieces of other stages: neither the group's own leads nor a rail its
    pins' wire runs meet (a bus the group taps may lie inside its frame, as the
    rails do)."""
    own = {frozenset(_key(p) for p in seg) for k in active for seg in g.lead_segments.get(k, ())}
    ends = {_key(p) for path, _, _ in g.runs for p in path}
    return [(a, b) for a, b in wiring.segments
            if frozenset((_key(a), _key(b))) not in own and _key(a) not in ends and _key(b) not in ends]


def _closeness(sh, lines):
    """How far the frame's sides reach into the clearance of other stages' wires
    running along them (0 when every such wire is WIRE_CLEAR away or more)."""
    r, near = sh.rect, 0.0
    for p, q in lines:
        if abs(p[1] - q[1]) < _EPS:
            if min(max(p[0], q[0]), r.x1) - max(min(p[0], q[0]), r.x0) > WIRE_CLEAR:
                near += sum(max(0.0, WIRE_CLEAR - abs(p[1] - y)) for y in (r.y0, r.y1))
        elif abs(p[0] - q[0]) < _EPS:
            if min(max(p[1], q[1]), r.y1) - max(min(p[1], q[1]), r.y0) > WIRE_CLEAR:
                near += sum(max(0.0, WIRE_CLEAR - abs(p[0] - x)) for x in (r.x0, r.x1))
    return near


def _no_worse(trial, sh, wiring, avoid, lines=()):
    """trial may replace sh after the fit (peers lined up, rows evened): it reaches
    into nothing sh keeps out of, other parts or the wall to the next frame (review
    of PR #366: evening the three modules' heights pushed module 2 across its
    wall into module 1), takes in no other stage's wire running along a moved side
    (lines), and its edges sit on no more wires or dots."""
    return (not any(trial.touches(a) and not sh.touches(a) for a in avoid)
            and not _sweeps(sh, trial, lines)
            and _closeness(trial, lines) <= _closeness(sh, lines) + _EPS
            and _edge_trouble(trial, wiring, avoid) <= _edge_trouble(sh, wiring, avoid))


def _edge_trouble(sh, wiring, avoid):
    margin = max(WIRE_CLEAR, DOT_CLEAR) + 0.01
    local = _Local(wiring, avoid, _grow(sh.rect, margin))
    bad = 0
    for p, q in sh.edges():
        horizontal = abs(p[1] - q[1]) < _EPS
        for a, b in local.segments:
            if horizontal and abs(a[1] - b[1]) < _EPS and abs(a[1] - p[1]) < WIRE_CLEAR - _EPS:
                lo, hi = max(min(a[0], b[0]), min(p[0], q[0])), min(max(a[0], b[0]), max(p[0], q[0]))
                bad += hi - lo > WIRE_CLEAR
            elif not horizontal and abs(a[0] - b[0]) < _EPS and abs(a[0] - p[0]) < WIRE_CLEAR - _EPS:
                lo, hi = max(min(a[1], b[1]), min(p[1], q[1])), min(max(a[1], b[1]), max(p[1], q[1]))
                bad += hi - lo > WIRE_CLEAR
        for d in local.dots:
            x = min(max(d[0], min(p[0], q[0])), max(p[0], q[0]))
            y = min(max(d[1], min(p[1], q[1])), max(p[1], q[1]))
            bad += math.hypot(d[0] - x, d[1] - y) < DOT_CLEAR
    bad += sum(sh.touches(a) for a in local.avoid)
    return bad


def _clear_edges(sh, hard, avoid, wiring, lines=()):
    """Move edges off wires that run beside them and off junction dots, outward or
    inward, keeping the members inside and other parts outside. An edge does not
    step outward across a wire running along it that is not one of the group's own
    leads (lines): that would draw the next stage's return wire inside this frame
    (review of PR #366, round 2: module 3's top edge stepped over module 2's
    return wire while module 2's, in the same spot, did not)."""
    trouble = _edge_trouble(sh, wiring, avoid)
    steps = (0.04, 0.08, 0.12, 0.16, 0.24, 0.32)
    for _ in range(8):
        if not trouble:
            break
        best = None
        near = _Local(wiring, avoid, _grow(sh.rect, steps[-1] + max(WIRE_CLEAR, DOT_CLEAR) + 0.05))
        for trial in _nudges(sh, steps):
            if not all(trial.covers(b) for b in hard) or _sweeps(sh, trial, lines):
                continue
            t = _edge_trouble(trial, near, near.avoid)
            if t < trouble:
                score = (t, abs(trial.area() - sh.area()))
                if best is None or score < best[0]:
                    best = (score, trial)
        if best is None:
            break
        sh, trouble = best[1], best[0][0]
    return sh


def _sweeps(sh, trial, lines):
    """trial grows sh outward across one of lines running along the moved side."""
    a, b = sh.rect, trial.rect
    for (p, q) in lines:
        if abs(p[1] - q[1]) < _EPS:            # horizontal: top or bottom moved out
            lo, hi = max(min(p[0], q[0]), b.x0), min(max(p[0], q[0]), b.x1)
            if hi - lo > WIRE_CLEAR and (a.y1 < p[1] <= b.y1 + _EPS or b.y0 - _EPS <= p[1] < a.y0):
                return True
        elif abs(p[0] - q[0]) < _EPS:          # vertical: left or right moved out
            lo, hi = max(min(p[1], q[1]), b.y0), min(max(p[1], q[1]), b.y1)
            if hi - lo > WIRE_CLEAR and (a.x1 < p[0] <= b.x1 + _EPS or b.x0 - _EPS <= p[0] < a.x0):
                return True
    return False


def _nudges(sh, steps):
    r = sh.rect
    for d in steps:
        for sign in (1, -1):
            v = d*sign
            yield Shape(Box(r.x0 + v, r.y0, r.x1, r.y1), sh.notches)
            yield Shape(Box(r.x0, r.y0, r.x1 + v, r.y1), sh.notches)
            yield Shape(Box(r.x0, r.y0 + v, r.x1, r.y1), sh.notches)
            yield Shape(Box(r.x0, r.y0, r.x1, r.y1 + v), sh.notches)
            for k, n in enumerate(sh.notches):
                for moved in (Box(n.x0 + v, n.y0, n.x1, n.y1), Box(n.x0, n.y0, n.x1 + v, n.y1),
                              Box(n.x0, n.y0 + v, n.x1, n.y1), Box(n.x0, n.y0, n.x1, n.y1 + v)):
                    yield Shape(r, [*sh.notches[:k], moved, *sh.notches[k+1:]])


def _to_units(result, g, active, s, title_pos=None):
    sh, notes = result
    r = sh.rect
    box = Box(r.x0/s.x, r.y0/s.y, r.x1/s.x, r.y1/s.y)
    pts = sh.outline()
    outline = [(x/s.x, y/s.y) for x, y in pts] if pts else None
    leads = [[(x/s.x, y/s.y) for x, y in path] for k, (path, _, take) in enumerate(g.runs) if take and k in active]
    return Fit(box, outline, notes, leads, title_pos)


_CACHE: dict = {}


def _fitted_groups(layout):
    """Member lists and shapes of the drawing's fitted regions whose members are all drawn parts."""
    ids = {e.id for e in layout.elements}
    return [r for r in layout.extra.get("regions") or [] if isinstance(r, dict) and r.get("fit") == "members"
            and isinstance(r.get("members"), list) and r["members"]
            and all(isinstance(m, str) and m in ids for m in r["members"])]


def _shape(r):
    return r.get("shape") if r.get("shape") in SHAPES else "rect"


def _title(r):
    # label_pos None: the table leaves the side to the program (below by default)
    return (r.get("label"), r.get("label_pos"), r.get("size"), r.get("font_weight"))


def _joint(layout, s, prof, groups, shapes, titles):
    """fit_frames, remembered for the same drawing (rendering, checking and the editor
    ask for the frames of one table many times)."""
    import json
    key = json.dumps([[repr(e) for e in layout.elements], layout.wires,
                      [repr(a) for a in layout.annotations], layout.extra.get("meters"),
                      groups, shapes, titles, tuple(s), repr(prof)], default=str)
    if key not in _CACHE:
        if len(_CACHE) > 64:
            _CACHE.clear()
        _CACHE[key] = fit_frames(layout, s, prof, groups, shapes, titles)
    return _CACHE[key]


def fitted_region(layout, d, s, prof) -> Fit:
    """The frame of region d (fit="members") as the program fits it, together with
    every other fitted region of the same drawing. A member that is not a drawn
    part (a module instance) keeps the plain fit around the members' symbols."""
    from .geometry import region_fit_box
    regions = _fitted_groups(layout)
    if not any(r is d for r in regions) and d in regions:
        d = regions[regions.index(d)]
    if not any(r is d for r in regions):
        return Fit(region_fit_box(layout, d.get("members"), s, prof), None)
    index = next(k for k, r in enumerate(regions) if r is d)
    fits = _joint(layout, s, prof, [list(r["members"]) for r in regions], [_shape(r) for r in regions],
                  [_title(r) for r in regions])
    fit = fits[index]
    return fit if fit is not None else Fit(region_fit_box(layout, d.get("members"), s, prof), None)


def member_frame(layout, members, s, prof, shape="rect") -> Fit:
    """The frame the program would fit around members (a new frame, or a fixed one
    snapped to its members), beside the drawing's fitted regions."""
    from .geometry import region_fit_box
    ids = {e.id for e in layout.elements}
    if not members or not all(isinstance(m, str) and m in ids for m in members):
        return Fit(region_fit_box(layout, members, s, prof), None)
    regions = [r for r in _fitted_groups(layout) if sorted(r["members"]) != sorted(members)]
    fits = _joint(layout, s, prof, [list(r["members"]) for r in regions] + [list(members)],
                  [_shape(r) for r in regions] + [shape], [_title(r) for r in regions] + [(None,) * 4])
    return fits[-1] if fits[-1] is not None else Fit(region_fit_box(layout, members, s, prof), None)


# The house look of a frame drawn around parts: a pale tint per function, the same
# tints as the control diagrams' group panels, identical stages share one (owner's
# choice, 2026-12-02); rounded, raised on a soft shadow and without an edge line, as
# those panels are (owner, 2026-12-01 and 12-28: no dashed edges on stage blocks).
HOUSE_LOOK = {"border": "none", "corner_radius": 0.15, "shadow": True}
# A frame that holds other frames (a test boundary) is a neutral panel, paler in print
# than every stage tint, so the inner tints read on it; it is listed, and so drawn,
# before the frames it holds.
OUTER_FILL = "#f6f7f8"
# The edge the program gave its frames until 2026-12-28 (_former_frames).
FORMER_EDGE = {"border": "dashed", "border_color": "#7f8a96", "corner_radius": 0.12}
HOUSE_SHAPE = "contour"
# Fields of a frame the program sets: where it is, its shape and how it looks.
HOUSE_FIELDS = ("from", "to", "cutout", "stack", "fit", "shape", "fill", "border", "border_color",
                "corner_radius", "shadow", "inner_shadow", "border_width", "font_weight", "size")


def _tints():
    from .control.paper import GROUP_FILLS
    return GROUP_FILLS


def _drawn_parts(table: dict) -> dict:
    return {e.get("id"): e.get("kind") for e in table.get("elements") or [] if isinstance(e, dict)}


def _around_parts(region, kinds) -> bool:
    members = region.get("members") if isinstance(region, dict) else None
    return isinstance(members, list) and bool(members) and all(isinstance(m, str) and m in kinds for m in members)


def _role(members, kinds) -> tuple:
    """What a stage is made of: frames of one role share a tint."""
    return tuple(sorted(kinds[m] or "" for m in set(members)))


def _next_tint(roles: dict) -> str:
    tints = _tints()
    free = [t for t in tints if t not in roles.values()]
    return free[0] if free else tints[len(roles) % len(tints)]


def _former_frames(base: dict, kinds: dict) -> list[dict]:
    """The frames of a table that are, field for field, what the program drew until 2026-12-28: its dashed
    edge, and the fill its rule gave that very frame (none around other frames, else the tint of its role,
    handed out in list order).  Any other fill was somebody's choice, so that frame is not listed."""
    regions = base["regions"] if isinstance(base.get("regions"), list) else []
    kinds = _drawn_parts(base) or kinds                 # an edit of the frames alone passes no elements
    ours = [r for r in regions if _around_parts(r, kinds) and r.get("fit") == "members" and r.get("shape") == HOUSE_SHAPE]
    sets = [set(r["members"]) for r in regions if _around_parts(r, kinds)]
    roles, found = {}, []
    for r in ours:
        if any(inner < set(r["members"]) for inner in sets):
            fill = "none"
        else:
            role = _role(r["members"], kinds)
            if role not in roles:
                roles[role] = _next_tint(roles)
            fill = roles[role]
        if (r.get("fill") == fill and all(r.get(k) == v for k, v in FORMER_EDGE.items())
                and not r.get("shadow") and not r.get("inner_shadow") and r.get("border_width") is None):
            found.append(r)
    return found


def house_regions(table: dict, base: dict | None = None) -> tuple[dict, list[str]]:
    """Frames around circuit parts in a table the outside model wrote, under the house
    rules: the model names the members and the title; the program fits the frame to
    the members and their wiring (default a rectangle, an L where a large corner is
    empty) and gives it the house look. Frames kept unchanged from base, and frames
    that name no drawn part (a zoom detail, a marked area), stay as they are; one kept
    exactly as the program used to draw it (dashed) takes the present look.
    Returns the new table and the fields that were dropped, as "id.field"."""
    from copy import deepcopy
    regions = table.get("regions")
    if not isinstance(regions, list):
        return table, []
    kinds = _drawn_parts(table)
    base = base if isinstance(base, dict) else {}
    old = base.get("regions") if isinstance(base.get("regions"), list) else []
    as_drawn = _former_frames(base, kinds)
    tints = _tints()
    table = deepcopy(table)
    dropped, house, former, roles = [], [], set(), {}
    for i, r in enumerate(table["regions"]):
        if not _around_parts(r, kinds):
            continue
        if r in old:
            # kept as it was (the owner may have restyled it); its tint stays its role's
            if r.get("fill") in tints:
                roles.setdefault(_role(r["members"], kinds), r["fill"])
            if r in as_drawn:
                former.add(i)
                table["regions"][i] = {**{k: v for k, v in r.items() if k not in FORMER_EDGE}, **HOUSE_LOOK}
            continue
        new = {k: v for k, v in r.items() if k not in HOUSE_FIELDS}
        new.update(fit="members", shape=HOUSE_SHAPE, **HOUSE_LOOK)
        table["regions"][i] = new
        house.append((i, r))
    sets = {i: set(r["members"]) for i, r in enumerate(table["regions"])
            if isinstance(r, dict) and isinstance(r.get("members"), list)
            and all(isinstance(m, str) for m in r["members"])}
    holds = {i: [j for j in sets if sets[j] < sets[i]] for i in sets}

    def tint(i):
        if holds[i]:
            return OUTER_FILL
        role = _role(table["regions"][i]["members"], kinds)
        if role not in roles:
            roles[role] = _next_tint(roles)
        return roles[role]

    for i in sorted(former):
        if table["regions"][i]["fill"] == "none":
            table["regions"][i]["fill"] = tint(i)
    for i, r in house:
        new = table["regions"][i]
        new["fill"] = tint(i)
        name = r.get("id") or f"regions[{i}]"
        dropped += [f"{name}.{k}" for k in HOUSE_FIELDS if k in r and r[k] != new.get(k)]
    # Smallest first, so that of several boundaries inside each other the widest ends up first.
    order = list(range(len(table["regions"])))
    for i in sorted(former | {i for i, _ in house}, key=lambda i: len(sets[i])):
        first = min((order.index(j) for j in holds[i]), default=len(order))
        if first < order.index(i):
            order.remove(i)
            order.insert(first, i)
    table["regions"] = [table["regions"][i] for i in order]
    return table, dropped
