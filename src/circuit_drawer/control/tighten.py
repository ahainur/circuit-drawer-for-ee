"""Take the empty space out of a control diagram without moving anything past anything else.

A drawing made for the screen has loose gaps.  ``tighten`` keeps its blocks, their size, the order along every row and
column and the way every line runs, and closes the gaps, so a figure made for the page width often fits one column of a
paper.  It works on one axis at a time, as the compaction step of chip layout does: everything that must move together
(a block with its text, the corners of a straight run, a line with the port it enters) is one group, and for two groups
that would meet when moved along the axis the gap between them stays at least the smaller of what it is and what a
printed figure needs.  The drawing itself satisfies all of that, so there is always a solution, found by longest paths.

The table is in printed centimetres (1 unit = 1 cm), as ``check(table, prof, 1.0)`` reads it."""
from __future__ import annotations

from copy import deepcopy

from .check import check, point_along

RUN = .34               # cm: the shortest gap between two blocks joined by an arrow, and into a corner
WIRE = .26              # cm between the middle of a line and a block, or another line
TEXT = .09              # cm between a text and anything beside it
APART = .28             # cm between two blocks that are not joined
STUB = .5               # cm: the shortest line that ends free
LOOSE = 1.0             # cm: gaps wider than this are closed even where there is room
NEAR = .16              # cm: what passes closer than this across the axis counts as in the way
SAME = 1e-4             # cm: coordinates this close are the same (tables carry rounded ones)


class _Groups:
    def __init__(self):
        self.parent: dict = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def join(self, a, b):
        self.parent[self.find(a)] = self.find(b)


def tighten(table: dict, prof, width: float | None = None, *, aligned: bool = True) -> dict | None:
    """``table`` with its gaps closed: across to ``width`` cm (as evenly as it allows; None: every gap to at most ``LOOSE``),
    then down as far as the parts keep apart.  None when it stays wider than ``width``."""
    out = _pass(table, prof, 0, width, aligned)
    return None if out is None else _pass(out, prof, 1, None, aligned)


def _pass(table: dict, prof, axis: int, width: float | None, aligned: bool) -> dict | None:
    report = check(table, prof, 1.0)
    dia, geom = report.diagram, report.geometry
    if any(not path for path in geom.paths):
        return None
    groups, things = _things(table, dia, geom, axis, aligned)
    links = _runs(dia, geom, groups, axis)
    pairs = _pairs(things, groups, dia, geom, axis)
    lo = min(t.box[axis] for t in things)

    def solve(run):
        """({group: shift}, extent) with every gap at its least; ``run``: the least between two joined blocks."""
        need = _constraints(pairs, links, run)
        left = {}
        for t in things:
            g = groups.find(t.group)
            left[g] = max(left.get(g, float("-inf")), lo - t.box[axis])
        for *_, a, b in links:
            left.setdefault(a, float("-inf")), left.setdefault(b, float("-inf"))
        left = _longest(left, need)
        if left is None:
            return None, 0.0, need
        return left, max(t.box[axis + 2] + left[groups.find(t.group)] for t in things) - lo, need

    run = LOOSE if axis == 0 else RUN
    shift, extent, need = solve(run)
    if shift is None:
        return None
    if width is not None and extent > width + SAME:
        shift, extent, need = solve(RUN)
        if shift is None or extent > width + SAME:
            return None
        small, large = RUN, LOOSE
        for _ in range(12):
            middle = (small + large) / 2
            made = solve(middle)
            if made[0] is not None and made[1] <= width + SAME:
                small, (shift, extent, need) = middle, made
            else:
                large = middle
    # the other end of what each group may do inside the same extent, then as close to its neighbours as that allows
    right = {}
    for t in things:
        g = groups.find(t.group)
        right[g] = max(right.get(g, float("-inf")), t.box[axis + 2] - lo - extent)
    for g in shift:
        right.setdefault(g, float("-inf"))
    back = _longest(right, [(b, a, d) for a, b, d in need])
    if back is not None:
        middle = {g: (shift[g] - back[g]) / 2 for g in shift}
        shift = _settle(middle, need, links, {g: (max((lo - t.box[axis] for t in things if groups.find(t.group) == g), default=float("-inf")),
                                                  min((lo + extent - t.box[axis + 2] for t in things if groups.find(t.group) == g), default=float("inf")))
                                              for g in shift})
    return _moved(table, dia, geom, groups, shift, axis)


# ---- what stands where ----------------------------------------------------------------------
class _Thing:
    __slots__ = ("box", "group", "kind", "owner")

    def __init__(self, box, group, kind, owner=None):
        self.box, self.group, self.kind, self.owner = box, group, kind, owner


def _things(table, dia, geom, axis, aligned):
    groups, things = _Groups(), []
    names = {b.id for b in dia.blocks}
    links = {lk.name: i for i, lk in enumerate(dia.links)}
    box = lambda b: (b.x0, b.y0, b.x1, b.y1)
    for bid, body in geom.bodies.items():
        things.append(_Thing(box(body), ("b", bid), "block", bid))
        things += [_Thing(box(d), ("b", bid), "block", bid) for d in geom.decks.get(bid, [])]
    other = 1 - axis
    for i, (lk, path) in enumerate(zip(dia.links, geom.paths)):
        for k, (p, q) in enumerate(zip(path, path[1:])):
            if abs(p[axis] - q[axis]) < SAME:
                groups.join(("p", i, k), ("p", i, k + 1))
                lo, hi = sorted((p[other], q[other]))
                seg = (p[axis], lo, p[axis], hi) if axis == 0 else (lo, p[axis], hi, p[axis])
                things.append(_Thing(seg, ("p", i, k), "line", i))
        for end, k in ((lk.start, 0), (lk.end, len(path) - 1)):
            if end.block is not None:
                groups.join(("p", i, k), ("b", end.block))
        if lk.end.block is None:
            x, y = path[-1]
            things.append(_Thing((x, y, x, y), ("p", i, len(path) - 1), "tip", i))
        if lk.start.block is None:
            _branch(i, path[0], geom.paths, groups, axis)
    beside = {text.name: _nearest(text.at, dia, geom) for text in dia.texts}
    for lb in geom.labels:
        owner = lb.owner.split()[0]
        if lb.owner in beside:
            things.append(_Thing(box(lb.box), beside[lb.owner], "text", lb.owner))
        elif owner in names:
            things.append(_Thing(box(lb.box), ("b", owner), "text", owner))
        elif owner in links:
            i = links[owner]
            k = _segment(geom.paths[i], dia.links[i].label_at)
            p, q = geom.paths[i][k], geom.paths[i][k + 1]
            if abs(p[axis] - q[axis]) < SAME:       # beside a run that moves as one
                groups.join(("l", i), ("p", i, k))
            things.append(_Thing(box(lb.box), ("l", i), "text", ("l", i)))
    if aligned:
        at = {}
        for b in table["blocks"]:
            if b.get("at"):
                key = (b.get("type"), round(b["at"][axis], 3))
                if key in at:
                    groups.join(("b", b["id"]), ("b", at[key]))
                at[key] = b["id"]
    return groups, things


def _nearest(at, dia, geom):
    """What a free text of the drawing stands next to, a block or the end of a line: it moves with that."""
    at = [v * geom.s for v in at]
    away = {("b", bid): max(b.x0 - at[0], at[0] - b.x1, 0) + max(b.y0 - at[1], at[1] - b.y1, 0) for bid, b in geom.bodies.items()}
    for i, (lk, path) in enumerate(zip(dia.links, geom.paths)):
        if lk.end.block is None:
            away["p", i, len(path) - 1] = abs(path[-1][0] * geom.s - at[0]) + abs(path[-1][1] * geom.s - at[1])
    return min(away, key=away.get)


def _segment(path, t):
    """Index of the run of ``path`` a fraction ``t`` along it."""
    (x, y), _ = point_along(path, t)
    for k, (p, q) in enumerate(zip(path, path[1:])):
        if min(p[0], q[0]) - SAME <= x <= max(p[0], q[0]) + SAME and min(p[1], q[1]) - SAME <= y <= max(p[1], q[1]) + SAME:
            return k
    return 0


def _branch(i, start, paths, groups, axis):
    """A line that starts on another one moves with the corner or the run it starts on."""
    other = 1 - axis
    for j, path in enumerate(paths):
        if j == i:
            continue
        for k, p in enumerate(path):
            if abs(p[0] - start[0]) < 1e-4 and abs(p[1] - start[1]) < 1e-4:
                groups.join(("p", i, 0), ("p", j, k))
                return
        for k, (p, q) in enumerate(zip(path, path[1:])):
            if abs(p[axis] - q[axis]) < SAME and abs(p[axis] - start[axis]) < 1e-4 \
                    and min(p[other], q[other]) - 1e-4 <= start[other] <= max(p[other], q[other]) + 1e-4:
                groups.join(("p", i, 0), ("p", j, k))
                return


def _runs(dia, geom, groups, axis):
    """(length, least length, whether it may stay longer, low group, high group) of every run along the axis, and where the
    label of a line has to stay: over the run it stands on."""
    out = []
    for i, (lk, path) in enumerate(zip(dia.links, geom.paths)):
        for k, (p, q) in enumerate(zip(path, path[1:])):
            long = q[axis] - p[axis]
            if abs(long) < SAME:
                continue
            a, b = groups.find(("p", i, k)), groups.find(("p", i, k + 1))
            if a == b:
                continue
            free = lk.end.block is None and k == len(path) - 2
            joined = len(path) == 2 and lk.start.block is not None and lk.end.block is not None
            out.append((abs(long), STUB if free else RUN, joined, *((a, b) if long > 0 else (b, a))))
    return out


def _pairs(things, groups, dia, geom, axis):
    """{(low group, high group): least shift of the high one against the low one} of things that would meet when moved."""
    other, need = 1 - axis, {}
    of = [groups.find(t.group) for t in things]
    for n, a in enumerate(things):
        for m, b in enumerate(things):
            if of[n] == of[m] or a.box[other] > b.box[other + 2] + NEAR or b.box[other] > a.box[other + 2] + NEAR:
                continue
            gap = b.box[axis] - a.box[axis + 2]
            if gap < -.02:
                continue
            kinds = {a.kind, b.kind}
            clear = TEXT if "text" in kinds else APART if kinds == {"block"} else WIRE
            key, d = (of[n], of[m]), min(gap, clear) - gap
            if d > need.get(key, float("-inf")):
                need[key] = d
    for i, lk in enumerate(dia.links):
        label = groups.find(("l", i)) if ("l", i) in groups.parent else ("l", i)
        if not (lk.label or lk.wires):
            continue
        path = geom.paths[i]
        k, (at, _) = _segment(path, lk.label_at), point_along(path, lk.label_at)
        ends = sorted((path[k + n][axis], groups.find(("p", i, k + n))) for n in (0, 1))
        for key, d in (((ends[0][1], label), ends[0][0] - at[axis]), ((label, ends[1][1]), at[axis] - ends[1][0])):
            if key[0] != key[1] and d > need.get(key, float("-inf")):
                need[key] = d
    return need


def _constraints(pairs, runs, run):
    """Every least shift, with ``run`` cm as the least gap between two blocks joined by a straight line."""
    need = dict(pairs)
    for long, least, joined, a, b in runs:
        d = min(long, max(least, run) if joined else least + (run - RUN) / 2) - long
        if d > need.get((a, b), float("-inf")):
            need[a, b] = d
    return [(a, b, d) for (a, b), d in need.items()]


def _longest(start, need):
    """Least shifts with shift[b] - shift[a] >= d for (a, b, d) in ``need`` and shift[g] >= start[g]."""
    value = dict(start)
    for _ in range(len(value) + 2):
        moved = False
        for a, b, d in need:
            if value[a] + d > value[b] + 1e-9:
                value[b], moved = value[a] + d, True
        if not moved:
            return {g: (v if v > float("-inf") else 0.0) for g, v in value.items()}
    return None


def _settle(shift, need, links, bounds, rounds=60):
    """Every group moved toward what its lines lead to, as far as the gaps allow: lines get short, slack goes outside."""
    into: dict = {}
    for a, b, d in need:
        into.setdefault(b, []).append((a, d, 1))
        into.setdefault(a, []).append((b, d, -1))
    pulls: dict = {}
    for long, _, _, a, b in links:
        pulls.setdefault(a, []).append((b, long))
        pulls.setdefault(b, []).append((a, -long))
    for _ in range(rounds):
        most = 0.0
        for g, ends in pulls.items():
            lo, hi = bounds[g]
            for other, d, side in into.get(g, ()):
                if side > 0:
                    lo = max(lo, shift[other] + d)
                else:
                    hi = min(hi, shift[other] - d)
            if lo > hi:
                continue
            # the length of a run is long + shift[b] - shift[a]: least squares over the runs of this group
            goal = sum(shift[o] + long for o, long in ends) / len(ends)
            new = min(max(goal, lo), hi)
            most = max(most, abs(new - shift[g]))
            shift[g] = new
        if most < 1e-4:
            break
    return shift


def _moved(table, dia, geom, groups, shift, axis):
    """The table with every group at its new place; lines keep their corners, link labels their place along the axis."""
    out = deepcopy(table)
    move = lambda point, by: [round(v + (by if n == axis else 0), 6) for n, v in enumerate(point)]
    of = lambda key: shift.get(groups.find(key), 0.0)
    for block in out["blocks"]:
        by = of(("b", block["id"]))
        if block.get("type") == "switch":
            block["pole"] = move(block["pole"], by)
            block["throws"] = {n: move(p, by) for n, p in block["throws"].items()}
        else:
            block["at"] = move(block["at"], by)
    for text in out.get("texts") or []:
        text["at"] = move(text["at"], of(_nearest(text["at"], dia, geom)))
    for i, (link, lk, path) in enumerate(zip(out["links"], dia.links, geom.paths)):
        new = [move(p, of(("p", i, k))) for k, p in enumerate(path)]
        if isinstance(link.get("from"), list):
            link["from"] = new[0]
        if isinstance(link.get("to"), list):
            link["to"] = new[-1]
        link.pop("via", None)
        if len(new) > 2:
            link["via"] = new[1:-1]
        if lk.label or lk.wires:
            k = _segment(path, lk.label_at)
            (x, y), _ = point_along(path, lk.label_at)
            at = move((x, y), of(("l", i)))
            p, q = new[k], new[k + 1]
            size = lambda a, b: abs(a[0] - b[0]) + abs(a[1] - b[1])
            total = sum(size(a, b) for a, b in zip(new, new[1:]))
            along = sum(size(a, b) for a, b in zip(new[:k], new[1:k + 1])) + min(size(p, at), size(p, q))
            link["label_at"] = round(min(max(along / total, 0), 1), 4) if total else lk.label_at
    return out
