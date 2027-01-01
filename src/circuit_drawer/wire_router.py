"""Orthogonal lines between a finished circuit and a finished controller, in printed centimetres.

A shortest path over a grid whose lines also pass through the ends of the wanted connection.  Parts
and lettering are walls; a line already there may be crossed at a right angle away from its corners
and dots, never followed.  Corners and crossings cost length, so a line stays plain.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import heapq
import math

from .geometry import Box

STEP = .1
EPS = 1e-6
PITCH = .17          # nearest parallel line
CORNER = .11         # a crossing keeps this distance from corners, dots and ends
FRAME = .07          # a line may run this near to a frame's edge
BEND, CROSS = .55, .9
Point = tuple[float, float]


@dataclass
class Field:
    """What is on the sheet: walls (boxes) and the lines a new one may cross."""
    box: Box
    walls: list[Box] = field(default_factory=list)
    lines: list[tuple[Point, Point, str]] = field(default_factory=list)     # with the name of the signal
    dots: list[Point] = field(default_factory=list)
    frames: list[Box] = field(default_factory=list)                         # edges no line runs along

    def add(self, points: list[Point], name: str) -> None:
        self.lines += [(a, b, name) for a, b in zip(points, points[1:]) if math.dist(a, b) > EPS]


def _axis(low: float, high: float, exact: list[float]) -> list[float]:
    exact = sorted({round(v, 5) for v in exact if low - EPS <= v <= high + EPS})
    out = [low + k * STEP for k in range(int((high - low) / STEP) + 1)]
    out = [v for v in out if all(abs(v - e) > STEP * .45 for e in exact)]
    return sorted(out + exact)


@dataclass(frozen=True)
class Start:
    """A place a line may leave: ``ways`` are the directions it may take (0 right, 1 up, 2 left, 3 down)."""
    at: Point
    ways: tuple[int, ...] = (0, 1, 2, 3)
    cost: float = 0.0
    lead: float = 0.0        # length of the straight run at this end (an arrowhead needs one)


MOVES = ((1, 0), (0, 1), (-1, 0), (0, -1))


def route(sheet: Field, starts: list[Start], ends: list[Start], name: str) -> list[Point] | None:
    """The cheapest line from one of ``starts`` to one of ``ends`` (whose ``ways`` say how it may arrive).

    Lines of the same ``name`` belong to the signal: the new one may end on them, not follow them."""
    if not starts or not ends:
        return None
    marks = [s.at for s in starts] + [e.at for e in ends]
    xs = _axis(sheet.box.x0, sheet.box.x1, [p[0] for p in marks])
    ys = _axis(sheet.box.y0, sheet.box.y1, [p[1] for p in marks])
    ix, iy = {round(v, 5): i for i, v in enumerate(xs)}, {round(v, 5): i for i, v in enumerate(ys)}
    nx, ny = len(xs), len(ys)
    INF = math.inf
    across = [[0.0] * ny for _ in range(nx)]       # cost of the step (i,j) -> (i+1,j)
    upward = [[0.0] * ny for _ in range(nx)]       # and (i,j) -> (i,j+1)
    noturn = [bytearray(ny) for _ in range(nx)]

    def span(values, low, high):
        from bisect import bisect_left, bisect_right
        return bisect_right(values, low + EPS), bisect_left(values, high - EPS)

    for b in sheet.walls:
        i0, i1 = span(xs, b.x0, b.x1)
        j0, j1 = span(ys, b.y0, b.y1)
        for i in range(max(i0 - 1, 0), min(i1 + 1, nx)):
            for j in range(j0, j1):
                if i + 1 < nx and xs[i] < b.x1 - EPS and xs[i + 1] > b.x0 + EPS:
                    across[i][j] = INF
        for i in range(i0, i1):
            for j in range(max(j0 - 1, 0), min(j1 + 1, ny)):
                if j + 1 < ny and ys[j] < b.y1 - EPS and ys[j + 1] > b.y0 + EPS:
                    upward[i][j] = INF
    edges = [((b.x0, y), (b.x1, y)) for b in sheet.frames for y in (b.y0, b.y1)]
    edges += [((x, b.y0), (x, b.y1)) for b in sheet.frames for x in (b.x0, b.x1)]
    for (a, b, owner), hard in [(l, True) for l in sheet.lines] + [((p, q, ""), False) for p, q in edges]:
        level = abs(a[1] - b[1]) < abs(a[0] - b[0])
        k = 0 if level else 1
        low, high, at = min(a[k], b[k]), max(a[k], b[k]), a[1 - k]
        along, other = (xs, ys) if level else (ys, xs)
        cost_along, cost_cross = (across, upward) if level else (upward, across)
        pitch = PITCH if hard else FRAME
        i0, i1 = span(along, low - PITCH, high + PITCH)
        j0, j1 = span(other, at - pitch, at + pitch)
        for j in range(j0, j1):
            for i in range(max(i0 - 1, 0), min(i1 + 1, len(along) - 1)):
                if along[i] < high + (PITCH if hard else 0) - EPS and along[i + 1] > low - (PITCH if hard else 0) + EPS:
                    u, v = (i, j) if level else (j, i)
                    cost_along[u][v] = INF
            for i in range(i0, i1):
                u, v = (i, j) if level else (j, i)
                noturn[u][v] = 1
        if not hard:
            continue
        j = max((n for n, v in enumerate(other) if v <= at + EPS), default=None)
        if j is None or j + 1 >= len(other):
            continue
        for i in range(*span(along, low - CORNER, high + CORNER)):
            u, v = (i, j) if level else (j, i)
            near = min(abs(along[i] - low), abs(along[i] - high)) < CORNER
            cost_cross[u][v] += INF if near else CROSS
    for x, y in sheet.dots:
        i0, i1 = span(xs, x - CORNER, x + CORNER)
        j0, j1 = span(ys, y - CORNER, y + CORNER)
        for i in range(max(i0 - 1, 0), i1):
            for j in range(max(j0 - 1, 0), j1):
                if i0 <= i < i1:
                    upward[i][j] = INF
                if j0 <= j < j1:
                    across[i][j] = INF
    node = lambda p: (ix[round(p[0], 5)], iy[round(p[1], 5)])
    inside = lambda p: round(p[0], 5) in ix and round(p[1], 5) in iy
    goal: dict[tuple[int, int], Start] = {node(e.at): e for e in ends if inside(e.at)}
    first = {node(s.at): s for s in starts if inside(s.at)}
    if not goal or not first:
        return None
    for (i, j), mark in list(goal.items()):
        for way in mark.ways if mark.lead else ():
            dx, dy = MOVES[way]
            a, b = i - dx, j - dy
            while 0 <= a < nx and 0 <= b < ny and abs(xs[a] - xs[i]) + abs(ys[b] - ys[j]) < mark.lead - EPS:
                noturn[a][b] = 1
                a, b = a - dx, b - dy
    gx0, gx1 = min(xs[i] for i, _ in goal), max(xs[i] for i, _ in goal)
    gy0, gy1 = min(ys[j] for _, j in goal), max(ys[j] for _, j in goal)

    def left(i, j):
        return max(gx0 - xs[i], 0, xs[i] - gx1) + max(gy0 - ys[j], 0, ys[j] - gy1)

    best: dict[tuple[int, int, int], float] = {}
    back: dict[tuple[int, int, int], tuple[int, int, int] | None] = {}
    heap = []
    # the ends themselves lie on parts and lines: the first and the last steps are free of walls
    free = .32

    def step_cost(i, j, way):
        dx, dy = MOVES[way]
        ni, nj = i + dx, j + dy
        if not (0 <= ni < nx and 0 <= nj < ny):
            return None
        cost = across[min(i, ni)][j] if dx else upward[i][min(j, nj)]
        length = abs(xs[ni] - xs[i]) + abs(ys[nj] - ys[j])
        return ni, nj, cost, length

    for (i, j), s in first.items():
        for way in s.ways:
            state = (i, j, way)
            best[state] = s.cost
            back[state] = None
            heapq.heappush(heap, (s.cost + left(i, j), s.cost, state))
    done = set()
    while heap:
        _, cost, state = heapq.heappop(heap)
        if state in done:
            continue
        done.add(state)
        i, j, way = state
        end = goal.get((i, j))
        if end and way in end.ways and back[state] is not None:
            path, at = [], state
            while at is not None:
                path.append((xs[at[0]], ys[at[1]]))
                at = back[at]
            return _straight(path[::-1])
        origin = first.get((i, j))
        ways = [way] if back[state] is None else [way, (way + 1) % 4, (way + 3) % 4]
        for turn in ways:
            if turn != way and (noturn[i][j] or origin):
                continue
            step = step_cost(i, j, turn)
            if step is None:
                continue
            ni, nj, extra, length = step
            if extra == INF:
                here = (xs[i], ys[j])
                there = (xs[ni], ys[nj])
                if not (_near(here, there, first, xs, ys, free, turn, False) or _near(here, there, goal, xs, ys, free, turn, True)):
                    continue
                extra = 0
            new = cost + length + extra + (BEND if turn != way else 0)
            nxt = (ni, nj, turn)
            if new < best.get(nxt, INF) - 1e-9:
                best[nxt] = new
                back[nxt] = state
                heapq.heappush(heap, (new + left(ni, nj), new, nxt))
    return None


def _near(a, b, marks, xs, ys, free, way, arriving) -> bool:
    """A step right at one of the ends, straight along the way it is left or reached."""
    dx, dy = MOVES[way]
    for (i, j), mark in marks.items():
        if way not in mark.ways:
            continue
        x, y = xs[i], ys[j]
        far = max(math.dist(a, (x, y)), math.dist(b, (x, y)))
        if far > free + EPS:
            continue
        if (abs(a[1] - y) < EPS and abs(b[1] - y) < EPS) if dx else (abs(a[0] - x) < EPS and abs(b[0] - x) < EPS):
            ahead = ((b[0] - x) * dx + (b[1] - y) * dy) if not arriving else ((x - a[0]) * dx + (y - a[1]) * dy)
            if ahead > -EPS:
                return True
    return False


def _straight(points: list[Point]) -> list[Point]:
    out = [points[0]]
    for a, b, c in zip(points, points[1:], points[2:]):
        if (abs(a[0] - b[0]) > EPS) != (abs(b[0] - c[0]) > EPS):
            out.append(b)
    return out + [points[-1]]


# ---- what is drawn ----------------------------------------------------------------------------------
def crossings(lines: dict[str, list[list[Point]]], fixed: list[tuple[Point, Point]], radius: float) -> dict:
    """{(signal, line, run): [distance along the run]}: where a line passes over another one.

    A routed line hops over the circuit's wires; of two signal lines the level one hops."""
    runs = [(name, i, k, a, b) for name, group in lines.items() for i, points in enumerate(group)
            for k, (a, b) in enumerate(zip(points, points[1:]))]
    out: dict = {}

    def meet(a, b, c, d):
        level, other = abs(a[1] - b[1]) < EPS, abs(c[1] - d[1]) < EPS
        if level == other:
            return None
        x, y = (c[0], a[1]) if level else (a[0], c[1])
        on = lambda p, q, k, v: min(p[k], q[k]) + radius * .9 < v < max(p[k], q[k]) - radius * .9
        if (on(a, b, 0, x) and on(c, d, 1, y)) if level else (on(a, b, 1, y) and on(c, d, 0, x)):
            return math.dist(a, (x, y))
        return None

    for name, i, k, a, b in runs:
        spots = [t for c, d in fixed if (t := meet(a, b, c, d)) is not None]
        if abs(a[1] - b[1]) < EPS:
            spots += [t for other, _, _, c, d in runs if other != name and (t := meet(a, b, c, d)) is not None]
        if spots:
            out[(name, i, k)] = sorted(set(round(t, 4) for t in spots))
    return out


def hopped(points: list[Point], spots: dict[int, list[float]], radius: float) -> str:
    """TikZ path of one line with a small arch at every spot (cm)."""
    text = f"({points[0][0]:.4f},{points[0][1]:.4f})"
    for k, (a, b) in enumerate(zip(points, points[1:])):
        run = math.dist(a, b)
        ux, uy = ((b[0] - a[0]) / run, (b[1] - a[1]) / run) if run else (0, 0)
        for t in spots.get(k, []):
            x, y = a[0] + ux * (t - radius), a[1] + uy * (t - radius)
            if abs(ux) > .5:
                angles = (180, 0) if ux > 0 else (0, 180)
            else:
                angles = (-90, 90) if uy > 0 else (90, -90)
            text += f" -- ({x:.4f},{y:.4f}) arc[start angle={angles[0]},end angle={angles[1]},radius={radius:.3f}]"
        text += f" -- ({b[0]:.4f},{b[1]:.4f})"
    return text
