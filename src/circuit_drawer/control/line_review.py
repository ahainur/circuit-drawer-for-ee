"""A second look at the lines of a finished control diagram (走线自查).

The automatic layout places the blocks first and draws the lines afterwards, so a line now and then goes
right, up, back left and up again into a block that stands straight over the one it comes from, or steps by a
few millimetres because a label is not level with its port.  This module finds such lines (``suspects``), moves
blocks and redraws only the lines that hang on them (``redraw``), and straightens what can be straightened
without a person or a model looking on (``tidy``).

Only the drawing changes.  ``redraw`` keeps every connection by its two ports, and a drawing whose connections,
read back from its geometry (``arrange._link_keys``), are not those it started from is never returned.
Coordinates are layout units, as in the control table.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from math import dist

from ..geometry import Box
from .ai_structure import StructureError, _route_links, endpoint
from .arrange import (FLIP_NS, HOOK, UNHOOK_CLEAR, _add_stubs, _caption_hits, _link_keys, layout_issues, place_link_labels,
                      route_quality, wire_gap_issues)
from .check import (AUTO_ROUTE_MIN_RUN, BLOCK_CLEARANCE, SIDE_DIR, Report, _on_path, axis_runs, check, footprint, port_point,
                    wire_crossings)
from .library import shift

FACE = {"e": 0, "n": 1, "w": 2, "s": 3}      # as in wire_router: right, up, left, down
STEP = 0.9          # printed cm: a line's middle step shorter than this looks like a label that is not level
FAR = 3.0           # printed cm a group is slid at most to straighten one line
DETOUR = 4.0        # printed cm a line runs beyond the straight way before it counts as a detour
SHRINK = 0.97       # a drawing is not made to print smaller than this share of what it was
TRIALS = 60         # drawings tried at most in one tidy: each costs a routing of the lines it touches
GIVE = 0.05         # printed cm of a gap given up before a neighbour is pushed at all
BESIDE = 1.0        # printed cm from a block or a line within which a free text is taken to name it
NEAR = 0.45         # printed cm two blocks pushed along a row keep, when they stood further apart


class LineError(ValueError):
    pass


@dataclass
class State:
    """A drawing with what is read back from it."""
    table: dict
    report: Report
    keys: list                              # (source port, end port) of each line, None for an open lead
    score: tuple                            # arrange.route_quality: errors, crossings and detours, close runs, bends, length
    issues: list[str] = field(default_factory=list)

    @property
    def scale(self) -> float:
        return self.report.geometry.s


def read(table: dict, prof) -> State:
    report = check(table, prof)
    return State(table, report, _link_keys(table, prof.name, report), route_quality(table, prof, report=report),
                 [*layout_issues(report, prof), *(f"links[{i}] runs through the text of a block" for i, _ in _caption_hits(report))])


def _block(ref: str) -> str:
    return ref.split(".", 1)[0]


def _moved_path(path, d):
    return [(x + d[0], y + d[1]) for x, y in path]


def _is_on(point, path) -> bool:
    return _on_path((round(point[0], 6), round(point[1], 6)), path)


def open_leads(now: State) -> dict[int, str | None]:
    """{link that ends in the open: the port its signal leaves (of a lead that comes in: the port it enters)}."""
    keys, paths, links = now.keys, now.report.geometry.paths, now.table["links"]
    source = {i: key[0] for i, key in enumerate(keys) if key and paths[i]}
    open_ones = [i for i, key in enumerate(keys) if key is None and paths[i]]
    source |= {i: links[i]["from"] for i in open_ones if isinstance(links[i].get("from"), str)}
    while more := {i: home for i in open_ones if i not in source
                   and (home := next((source[j] for j in source if _is_on(paths[i][0], paths[j])), None))}:
        source |= more                      # a lead may leave another lead
    return {i: source.get(i, links[i]["to"] if isinstance(links[i].get("to"), str) else None) for i in open_ones}


def captions(now: State) -> list[dict[tuple, float]]:
    """For each free text of the diagram, how far (printed cm) it stands from each block and line: {the block or the two ends
    of the line: distance}.  A free text names what it stands beside, though the table does not say what that is."""
    geom, leads = now.report.geometry, open_leads(now)
    boxes = {label.owner: label.box for label in geom.labels}
    things = [((bid,), [(b.x0, b.y0, b.x1, b.y1)]) for bid, b in geom.bodies.items()]
    for i, path in enumerate(geom.paths):
        ends = now.keys[i] or (leads.get(i), "")
        if path and ends[0]:
            things.append((ends, [(min(a[0], b[0]) * geom.s, min(a[1], b[1]) * geom.s, max(a[0], b[0]) * geom.s, max(a[1], b[1]) * geom.s)
                                  for a, b in zip(path, path[1:])]))
    out = []
    for text in now.report.diagram.texts:
        far, box = {}, boxes.get(text.name)
        for name, parts in things if box else ():
            d = min(max(x0 - box.x1, box.x0 - x1, 0.0) + max(y0 - box.y1, box.y0 - y1, 0.0) for x0, y0, x1, y1 in parts)
            far[name] = min(d, far.get(name, d))
        out.append(far)
    return out


def named(far: dict[tuple, float]) -> tuple | None:
    """What a free text stands beside (one entry of ``captions``), or None when it stands by itself."""
    name = min(far, key=far.get, default=None)
    return name if name is not None and far[name] <= BESIDE else None


def strayed(now: State, was: State) -> list[int]:
    """Free texts that stand beside something else than they did: what they name may be .1 cm farther off than the nearest."""
    out = []
    for i, (far, before) in enumerate(zip(captions(now), captions(was))):
        name = named(before)
        if name is not None and far.get(name, float("inf")) > min(far.values(), default=0.0) + .1:
            out.append(i)
    return out


# ---- redrawing what a move touches -------------------------------------------------------------------------------
def redraw(now: State, prof, moves: dict | None = None, sides: dict | None = None, routes: dict | None = None,
           stretch: bool = True, orders: bool = False) -> dict:
    """The drawing with blocks moved (``moves`` {block: (dx, dy)}), sides turned (``sides`` {block: port_sides}) and lines
    redrawn (``routes`` {line index: way points, or None for the router's way}).

    A line whose two ends move alike goes with them.  One with an end that moves keeps its shape and only gets longer or
    shorter where that is possible (``stretch``); otherwise, and where it stands in the way of a block that moved, it is routed
    anew (``orders``: in several orders, which finds a way more often but may take one round the outside).  Branches stay where
    they are while the line they leave is still there.  Raises LineError when a line finds no way."""
    moves = {k: v for k, v in (moves or {}).items() if abs(v[0]) > 1e-9 or abs(v[1]) > 1e-9}
    sides, routes = sides or {}, dict(routes or {})
    table, keys, paths = now.table, now.keys, now.report.geometry.paths
    out = deepcopy(table)
    for n, b in enumerate(out["blocks"]):
        if b["id"] in moves:
            b = out["blocks"][n] = shift({"blocks": [b]}, *moves[b["id"]])["blocks"][0]
        if b["id"] in sides:
            b.pop("port_sides", None)
            if turned := {k: v for k, v in sides[b["id"]].items() if k != v}:
                b["port_sides"] = turned
    still = (0.0, 0.0)
    tells = [named(far) for far in captions(now)] if out.get("texts") else []
    if moves:
        for text, name in zip(out.get("texts") or (), tells):
            by = {moves.get(_block(ref), still) for ref in name or () if ref}
            if len(by) == 1 and (d := by.pop()) != still:       # a free text goes with what it names
                text["at"] = [round(text["at"][k] + d[k], 6) for k in (0, 1)]
    links, now_at = deepcopy(table["links"]), {}
    redo = set(routes)
    for i, key in enumerate(keys):
        if not key:
            continue
        a, b = (moves.get(_block(ref), still) for ref in key)
        if i in redo:
            continue
        if any(_block(ref) in sides for ref in key):
            redo.add(i)
        elif a != b or a != still and not isinstance(links[i]["from"], str):
            # (a branch starts on another line of its signal, which need not move as its block does)
            whole = [d for d in ((a, b), (still, b)) if d[0] == a or not isinstance(links[i]["from"], str)] if stretch else []
            path = next((q for d in whole if (q := _stretched(paths[i], *d, AUTO_ROUTE_MIN_RUN / now.scale))
                         and (isinstance(links[i]["from"], str) or _hangs(q[0], i, keys, paths, moves))), None)
            if path is None:
                redo.add(i)
                continue
            links[i] = {k: v for k, v in links[i].items() if k != "via"}
            if not isinstance(links[i]["from"], str):
                links[i]["from"] = [round(v, 6) for v in path[0]]
            if len(path) > 2:
                links[i]["via"] = [[round(x, 6), round(y, 6)] for x, y in path[1:-1]]
            now_at[i] = path
        else:
            if a != still:
                links[i] = shift({"links": [links[i]]}, *a)["links"][0]
            now_at[i] = _moved_path(paths[i], a)
    source, leads = {i: key[0] for i, key in enumerate(keys) if key}, open_leads(now)

    def attached():
        """Lines that stay and still hang on their signal, be it on its open lead only."""
        firm = {i for i in now_at if i not in redo and isinstance(links[i]["from"], str)}
        ways = [(source[i], now_at[i]) for i in firm]
        ways += [(home, _moved_path(paths[i], moves.get(_block(home), still))) for i, home in leads.items()
                 if home and not any(source[j] == home for j in redo)]
        while True:
            more = {i for i in now_at if i not in redo and i not in firm
                    and any(home == source[i] and _is_on(now_at[i][0], way) for home, way in ways)}
            if not more:
                return firm
            firm |= more
            ways += [(source[i], now_at[i]) for i in more]
    while True:
        firm = attached()
        loose = set(now_at) - firm - redo
        redo |= loose
        # a block that moved into the way of a line that stays
        partial = {**out, "links": [links[i] for i in sorted(firm)]}
        report = check(partial, prof, now.scale)
        order = sorted(firm)
        blocked = {order[int(m.split("links[", 1)[1].split("]", 1)[0])] for m in wire_gap_issues(report, prof)
                   if m.rsplit(" ", 1)[-1] in moves}
        if not blocked and not loose:
            break
        redo |= blocked
    # An open lead goes with its block.  Where other lines of its signal are drawn anew it is drawn after them, as they
    # may leave it at their first turn (one lead of each port: a second one is hung on the lines there are, ``_rehang``).
    fresh = {}
    for i, home in leads.items():
        port = home if home is not None else ""
        if table["links"][i].get("open") and any(source[j] == home for j in redo) and home not in fresh.values() and isinstance(home, str) and (
                isinstance(table["links"][i].get("from"), (str, list)) and not isinstance(table["links"][i].get("to"), str)):
            fresh[i] = home
        elif _block(port) in moves:
            links[i] = shift({"links": [links[i]]}, *moves[_block(port)])["links"][0]
    for i, home in leads.items():
        if home and _block(home) in sides:
            bid, side, _ = endpoint(home)
            was = next(b for b in table["blocks"] if b["id"] == bid).get("port_sides") or {}
            if side in SIDE_DIR and was.get(side, side) != sides[bid].get(side, side) and home not in fresh.values():
                fresh[i] = home
    kept = [i for i in range(len(links)) if i not in redo and i not in fresh]
    drawn = [links[i] for i in kept]
    roots = [source.get(i) for i in kept]
    given = [i for i in routes if routes[i] is not None]
    for i in given:
        drawn.append(_by_hand(out, links[i], keys[i], routes[i], drawn, roots, prof, now.scale))
        roots.append(source[i])
        kept.append(i)
    pending = [{**{k: v for k, v in links[i].items() if k not in ("from", "to", "via")}, "from": keys[i][0], "to": keys[i][1]}
               for i in sorted(redo) if i not in given]
    if pending:
        try:
            _route_links(out, drawn, pending, prof, min_run=AUTO_ROUTE_MIN_RUN, sources=roots, compare_orders=orders)
        except StructureError as exc:
            raise LineError(str(exc).removeprefix("control-layout: ").split(" — ")[0]) from None
        found = {link["to"]: link for link in out["links"][len(drawn):]}
    else:
        found = {}
    place = dict(zip(kept, out["links"][:len(drawn)] if pending else drawn))
    place.update({i: found[keys[i][1]] for i in redo if i not in place})
    lines = [place[i] for i in range(len(links)) if i in place]
    out["links"] = lines
    if fresh:
        stubs = {home: {k: deepcopy(v) for k, v in table["links"][i].items() if k not in ("from", "to", "via", "open")}
                 for i, home in fresh.items()}
        ends = len(lines)
        _add_stubs(out, stubs, prof)
        added = dict(zip(fresh, out["links"][ends:]))
        rest = iter(out["links"][:ends])
        out["links"] = [added[i] if i in fresh else next(rest) for i in range(len(links))]
    _rehang(out, now, leads, source, prof)
    _keep_at_end(out, now, leads, tells)
    _refit(out, now, prof)
    _names(out, now, prof)
    return out


def _rehang(out, now: State, leads: dict, source: dict, prof) -> None:
    """An open lead that starts on a line goes with that line: where the line has moved, it starts at the nearest point of its
    signal's lines as they are now that lies across its way."""
    loose = [i for i, home in leads.items() if home and not any(isinstance(out["links"][i].get(k), str) for k in ("from", "to"))]
    if not loose:
        return
    paths, was = check(out, prof).geometry.paths, now.report.geometry.paths
    drawn = {i for i in range(len(paths)) if paths[i] and (i in source or i in leads and i not in loose)}
    roots = {**leads, **source}
    while loose:                    # what hangs on a line first, then what hangs on such a lead
        i = next((i for i in loose if any(_is_on(was[i][0], was[j]) for j in drawn if roots[j] == roots[i])), loose[0])
        loose.remove(i)
        own = [paths[j] for j in drawn if roots[j] == roots[i]]
        if paths[i] and own and not any(_is_on(paths[i][0], path) for path in own):
            x, y = paths[i][0]
            upright = abs(paths[i][0][0] - paths[i][1][0]) < 1e-6
            runs = [(a, b) for path in own for a, b in zip(path, path[1:])]
            across = [(a, b) for a, b in runs if (abs(a[0] - b[0]) < 1e-6) != upright]      # not on top of a run it would follow
            near = min((_nearest((x, y), a, b) for a, b in across or runs), key=lambda q: abs(q[0] - x) + abs(q[1] - y))
            by = near[0] - x, near[1] - y
            out["links"][i] = shift({"links": [out["links"][i]]}, *by)["links"][0]
            paths[i] = _moved_path(paths[i], by)
        drawn.add(i)


def _keep_at_end(out, now: State, leads: dict, tells: list) -> None:
    """A free text at the open end of a lead stands there again when the lead has become longer or shorter.  ``tells``: what
    each text names."""
    paths, links = now.report.geometry.paths, now.table["links"]
    for n, name in enumerate(tells):
        ends = []
        for i, home in leads.items():
            if name == (home, "") and paths[i]:
                end = "from" if isinstance(links[i].get("to"), str) else "to"
                (x, y), other = (paths[i][0], paths[i][-1])[::1 if end == "from" else -1]
                ends.append((dist(now.table["texts"][n]["at"], (x, y)), dist(now.table["texts"][n]["at"], other), i, end, x, y))
        if ends and (nearest := min(ends))[0] < nearest[1]:
            _, _, i, end, x, y = nearest
            to, at = out["links"][i][end], now.table["texts"][n]["at"]
            out["texts"][n]["at"] = [round(at[0] + to[0] - x, 6), round(at[1] + to[1] - y, 6)]


def _names(out, now: State, prof) -> None:
    """Names stay where they were on their lines; only one that something runs into now, and did not before, finds another
    place.  (Placing them all anew took the name of a middle phase past the next phase's line.)"""
    def hit(report, room: float, lines_too: bool) -> set[int]:
        geom, at = report.geometry, {link.name: i for i, link in enumerate(report.diagram.links)}
        lines = [((x * geom.s, y * geom.s), (u * geom.s, v * geom.s)) for path in geom.paths if path
                 for (x, y), (u, v) in zip(path, path[1:])]
        return {at[label.owner] for label in geom.labels if label.owner in at and (
            any(label.box.overlaps(body, room) for body in geom.bodies.values())
            or any(label.box.overlaps(other.box, room) for other in geom.labels if other is not label)
            or lines_too and any(label.box.hits_segment(a, b) for a, b in lines))}
    if not any(link.get("label") for link in out["links"]):
        return
    report = check(out, prof)
    # Printed a little smaller, names that only just cleared each other may touch: those count, whatever was before.
    if new := hit(report, .04, True) - hit(now.report, .04, True) | hit(report, 0.0, False):
        place_link_labels(out, prof, new)


def _stretched(path, first, last, least: float):
    """``path`` with its ends moved by ``first`` and ``last``: the end runs keep their direction and get longer or shorter, a run
    next to them follows.  None when that would turn a run round, leave one too short to read or need another corner."""
    new = [list(p) for p in path]
    if len(new) == 2:
        k = 0 if abs(new[0][0] - new[1][0]) > 1e-6 else 1
        if abs(first[1 - k] - last[1 - k]) > 1e-9:
            return None
    for end, by in ((0, first), (-1, last)):
        beside = 1 if end == 0 else -2
        k = 0 if abs(path[end][0] - path[beside][0]) > 1e-6 else 1          # the axis the end run lies on
        new[end][k] += by[k]
        new[end][1 - k] += by[1 - k]
        if len(new) > 2:
            new[beside][1 - k] += by[1 - k]
    out = [new[0]]
    for a, b, p, q in zip(new, new[1:], path, path[1:]):
        k = 0 if abs(p[0] - q[0]) > 1e-6 else 1
        was, now = q[k] - p[k], b[k] - a[k]
        if abs(b[1 - k] - a[1 - k]) > 1e-6:
            return None
        if abs(now) > 1e-6 and (now * was < 0 or abs(now) < min(least, abs(was)) - 1e-6):
            return None
        if abs(now) > 1e-6:
            out.append(b)
        else:
            out[-1] = b if len(out) > 1 else out[-1]
    from ..wire_router import _straight
    out = _straight([tuple(p) for p in out])
    return out if len(out) > 1 else None


def _hangs(point, i, keys, paths, moves) -> bool:
    """Could the branch ``i`` start here?  Only a first look: ``attached`` settles it once every line has its place."""
    return any(j != i and k and k[0] == keys[i][0] and paths[j] for j, k in enumerate(keys))


def _by_hand(out, link, key, points, drawn, roots, prof, scale) -> dict:
    """One line through the way points of the caller.  The corner next to a block may be left out; a branch names the point
    where it leaves its signal first, any other line starts at its port."""
    from ..modules import _segs, _trim
    from ..whole_sheet import _squared, _turned
    report = check({**out, "links": drawn}, prof, scale)
    blocks = {b.id: b for b in report.diagram.blocks}
    ends, ways = [], []
    for ref in key:
        bid, side, offset = endpoint(ref)
        ends.append(port_point(blocks[bid], side, offset, scale))
        ways.append(FACE.get(blocks[bid].port_side(side)))
    same = [path for path, root in zip(report.geometry.paths, roots) if root == key[0] and path]
    points = [tuple(map(float, p)) for p in points]
    where = f"到 {key[1]} 的线"
    tap = None
    if points and same:
        near = [q for path in same for a, b in zip(path, path[1:]) if (q := _onto(points[0], a, b)) is not None]
        tap = min(near, key=lambda q: abs(q[0] - points[0][0]) + abs(q[1] - points[0][1]), default=None)
    path = [tap, *points[1:], ends[1]] if tap else [ends[0], *points, ends[1]]
    if len(path) > 2 or not (abs(path[0][0] - path[1][0]) < .03 or abs(path[0][1] - path[1][1]) < .03):
        path = _turned(path, None if tap else ways[0], ways[1] if ways[1] is not None else 0)
    try:
        path = _squared(path, where)
    except ValueError as exc:
        raise LineError(str(exc)) from None
    if same and not tap:
        path = _trim([tuple(p) for p in path], [seg for p in same for seg in _segs(p)])
        if len(path) < 2:
            raise LineError(f"{where}和同一个信号的另一条线重合：第一个点写从哪一处分出来")
    new = {k: v for k, v in link.items() if k not in ("from", "to", "via")}
    start = key[0] if not tap and abs(path[0][0] - ends[0][0]) + abs(path[0][1] - ends[0][1]) < 1e-3 else [round(v, 6) for v in path[0]]
    new = {"from": start, "to": key[1], **new}
    if len(path) > 2:
        new["via"] = [[round(x, 6), round(y, 6)] for x, y in path[1:-1]]
    return new


def _onto(p, a, b, near: float = .08):
    """The point of the run a-b beside ``p``, or None when that is further than ``near``."""
    x, y = _nearest(p, a, b)
    return (x, y) if abs(x - p[0]) + abs(y - p[1]) <= near else None


def _nearest(p, a, b) -> tuple[float, float]:
    return min(max(p[0], min(a[0], b[0])), max(a[0], b[0])), min(max(p[1], min(a[1], b[1])), max(a[1], b[1]))


def _refit(out, now: State, prof) -> None:
    """Panels keep the margin round their members that they had."""
    if not out.get("regions"):
        return
    before, after = now.report.geometry, check(out, prof).geometry

    def around(geom, ids):
        boxes = [geom.bodies[i] for i in ids if i in geom.bodies]
        return (min(b.x0 for b in boxes) / geom.s, min(b.y0 for b in boxes) / geom.s,
                max(b.x1 for b in boxes) / geom.s, max(b.y1 for b in boxes) / geom.s)
    for region in out["regions"]:
        if "from" not in region or "to" not in region:
            continue
        (x0, x1), (y0, y1) = (sorted((region["from"][k], region["to"][k])) for k in (0, 1))
        members = region.get("members") or [bid for bid, b in before.bodies.items() if x0 <= b.x0 / before.s and b.x1 / before.s <= x1
                                            and y0 <= b.y0 / before.s and b.y1 / before.s <= y1]
        if not members:
            continue
        a, b = around(before, members), around(after, members)
        if a != b:
            region["from"] = [round(b[0] + x0 - a[0], 6), round(b[1] + y0 - a[1], 6)]
            region["to"] = [round(b[2] + x1 - a[2], 6), round(b[3] + y1 - a[3], 6)]


# ---- lines worth a look --------------------------------------------------------------------------------------------
KINDS = {
    "turns_back": "绕过终点再折回来",
    "small_step": "拐出一个小台阶，两头差一点没有对齐",
    "detour": "绕了远路",
    "many_turns": "拐弯多",
    "crossing": "和别的线交叉",
    "too_close": "和别的线挨得太近",
}


def _reach(now: State, at_block, bid: str) -> float:
    """How far (printed cm) a block may go up or down to stand level with the other end of a line: a label that feeds one
    line only can stand anywhere, anything else takes its row along."""
    return FAR if next(b["type"] for b in now.table["blocks"] if b["id"] == bid) == "tag" and len(at_block[bid]) == 1 else STEP


def _step(now: State, at_block, key) -> float:
    return max(_reach(now, at_block, bid) for bid in map(_block, key))


def _run(path) -> float:
    return sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in zip(path, path[1:]))


def suspects(now: State) -> list[dict]:
    """Lines a reader would ask about: {line index, kinds, by: how many printed cm, at: where to look}."""
    geom, s, out = now.report.geometry, now.scale, []
    crossed = defaultdict(set)
    segs = [list(zip(p, p[1:])) if p else [] for p in geom.paths]
    where = {}
    for i, _, j, x, y in wire_crossings(axis_runs(segs)):
        if i != j:
            crossed[i].add(j)
            crossed[j].add(i)
            where.setdefault(max(i, j), (x, y))
    close, at_block = defaultdict(set), _links_at(now)
    for item in geom.close:
        close[item[0]].add(item[1])
    for i, (key, path) in enumerate(zip(now.keys, geom.paths)):
        if not path or len(path) < 2:
            continue
        kinds, by = [], {}
        beyond = (_run(path) - abs(path[0][0] - path[-1][0]) - abs(path[0][1] - path[-1][1])) * s
        at = path[len(path) // 2]
        if key:
            upright = abs(path[-1][0] - path[-2][0]) <= 1e-3
            if len(path) >= 4 and upright and beyond > HOOK:
                kinds.append("turns_back")
                by["turns_back"], at = round(beyond, 2), path[-3]
            steps = [(abs(a[0] - b[0]) + abs(a[1] - b[1])) * s for a, b in zip(path, path[1:])]
            if len(path) == 4 and steps[1] < _step(now, at_block, key) and (path[1][0] - path[0][0]) * (path[3][0] - path[2][0]) + (
                    path[1][1] - path[0][1]) * (path[3][1] - path[2][1]) > 0:
                kinds.append("small_step")
                by["small_step"], at = round(steps[1], 2), path[1]
            if beyond > DETOUR:
                kinds.append("detour")
                by["detour"] = round(beyond, 2)
            if len(path) > 4 and "turns_back" not in kinds:
                kinds.append("many_turns")
                by["many_turns"] = len(path) - 2
        # a crossing or a narrow gap is said once, on the line with the later number
        for name, other in (("crossing", crossed), ("too_close", close)):
            if first := sorted(j for j in other[i] if j < i or name == "too_close"):
                if name == "crossing" and not kinds:
                    at = where[i]
                kinds.append(name)
                by[name] = first
        if kinds:
            out.append({"line": i, "kinds": kinds, "by": by, "at": at})
    rank = {k: n for n, k in enumerate(("too_close", "detour", "turns_back", "small_step", "many_turns", "crossing"))}
    return sorted(out, key=lambda f: (min(rank[k] for k in f["kinds"]), f["line"]))


# ---- straightening without anybody looking on -----------------------------------------------------------------------
def _links_at(now: State) -> dict[str, list[int]]:
    at = defaultdict(list)
    for i, key in enumerate(now.keys):
        if key:
            for bid in {_block(ref) for ref in key}:
                at[bid].append(i)
        elif isinstance(now.table["links"][i].get("from"), str):
            at[_block(now.table["links"][i]["from"])].append(i)
    return at


def _straight(path, upright: bool) -> bool:
    k = 0 if upright else 1
    return bool(path) and all(abs(p[k] - path[0][k]) < 1e-6 for p in path)


def _followers(now: State, seeds, *, upright: bool, stop=()) -> set[str]:
    """Blocks that go along so that straight lines stay straight: moved sideways, a block whose only line runs straight up
    or down to a moving one (a clock under its latch); moved up or down, everything level with it on a straight line."""
    at, group, todo = _links_at(now), set(seeds), list(seeds)
    while todo:
        bid = todo.pop()
        for i in at[bid]:
            key, path = now.keys[i], now.report.geometry.paths[i]
            if not key or not _straight(path, upright):
                continue
            other = next((b for b in map(_block, key) if b != bid), None)
            if other is None or other in group or other in stop or upright and len(at[other]) > 1:
                continue
            group.add(other)
            todo.append(other)
    return group


def _boxes(now: State) -> dict[str, list[Box]]:
    geom = now.report.geometry
    out = {bid: [footprint(geom, bid)] for bid in geom.bodies}
    for label in geom.labels:
        if (owner := label.owner.split()[0]) in out:
            out[owner].append(label.box)
    return out


def _pushed(now: State, group: set[str], dx: float) -> dict[str, tuple[float, float]]:
    """``group`` slid by ``dx`` units along its rows; what stands in the way there is pushed on, no further than needed, and so
    is a block whose line would otherwise have to turn back: one fed from the left stays to the right of what feeds it."""
    s, boxes = now.scale, _boxes(now)
    forward = _forward(now)
    way = 1 if dx > 0 else -1
    by = {bid: abs(dx) * s for bid in group}
    todo = list(group)
    while todo:
        bid = todo.pop()
        for other in boxes:
            if other == bid:
                continue
            need = by[bid] - forward.get((bid, other) if way > 0 else (other, bid), float("inf"))
            for a in boxes[bid]:
                for b in boxes[other]:
                    if a.y0 >= b.y1 + UNHOOK_CLEAR / 2 or b.y0 >= a.y1 + UNHOOK_CLEAR / 2:
                        continue
                    gap = b.x0 - a.x1 if way > 0 else a.x0 - b.x1
                    if gap > -1e-6:
                        need = max(need, by[bid] - (gap - min(gap, NEAR)))
            if need > by.get(other, 0.0) + GIVE:
                by[other] = need
                follow = _followers(now, [other], upright=True)
                for f in follow:
                    by[f] = max(by.get(f, 0.0), need)
                todo += follow
    return {bid: (way * d / s, 0.0) for bid, d in by.items() if d > 1e-9}


def _forward(now: State) -> dict[tuple[str, str], float]:
    """{(from block, to block): printed cm the first may move right, or the second left, before their line has to turn back},
    for the lines that leave to the right and do not turn back now."""
    s, blocks, out = now.scale, {b.id: b for b in now.report.diagram.blocks}, {}
    for key in filter(None, now.keys):
        (a, sa, oa), (b, sb, ob) = map(endpoint, key)
        if a == b or blocks[a].port_side(sa) != "e" or blocks[b].port_side(sb) not in ("w", "n", "s"):
            continue
        p, q = port_point(blocks[a], sa, oa, s), port_point(blocks[b], sb, ob, s)
        level = abs(p[1] - q[1]) < 1e-6
        least = (AUTO_ROUTE_MIN_RUN + BLOCK_CLEARANCE / 2) * (2 if blocks[b].port_side(sb) == "w" and not level else 1)
        spare = (q[0] - p[0]) * s - least
        if spare > -1e-6:
            out[a, b] = min(out.get((a, b), float("inf")), max(0.0, spare))
    return out


def turned_over(now: State, bid: str) -> tuple[dict, dict] | None:
    """(moves, sides) that turn a block top for bottom, the labels straight over and under it changing places."""
    block = next(b for b in now.table["blocks"] if b["id"] == bid)
    if block["type"] in ("switch", "compare", "tag") or any(
            k is None and isinstance(link.get("from"), str) and _block(link["from"]) == bid and endpoint(link["from"])[1] in ("n", "s")
            for k, link in zip(now.keys, now.table["links"])):
        return None
    def over(b):
        was = b.get("port_sides") or {}
        return {k: FLIP_NS[was.get(k, k)] for k in "nsew"}
    sides = {bid: over(block)}
    middle, moves, at = block["at"][1], {}, _links_at(now)
    kinds = {b["id"]: b for b in now.table["blocks"]}
    for i in at[bid]:
        key, path = now.keys[i], now.report.geometry.paths[i]
        if not key or not _straight(path, True):
            continue
        other = next((b for b in map(_block, key) if b != bid), None)
        if other and len(at[other]) == 1 and kinds[other]["type"] == "tag":
            moves[other] = (0.0, 2 * (middle - kinds[other]["at"][1]))
            sides[other] = over(kinds[other])
    return moves, sides


def _ideas(now: State, found: dict):
    """(moves, sides, routes) worth trying for one line."""
    i, s = found["line"], now.scale
    key, path = now.keys[i], now.report.geometry.paths[i]
    if key is None:
        return
    blocks = {b.id: b for b in now.report.diagram.blocks}
    (a, sa, oa), (b, sb, ob) = map(endpoint, key)
    if a == b:
        return
    p, q = port_point(blocks[a], sa, oa, s), port_point(blocks[b], sb, ob, s)
    fa, fb = blocks[a].port_side(sa), blocks[b].port_side(sb)
    if fa not in SIDE_DIR or fb not in SIDE_DIR:
        return
    lead = (AUTO_ROUTE_MIN_RUN + BLOCK_CLEARANCE / 2) / s
    if fa in "ew" and fb in "ns":
        way = 1 if fa == "e" else -1
        short = way * (p[0] - q[0]) + lead          # > 0: the block it feeds stands over the way out
        low = fb == "s" and p[1] < q[1] or fb == "n" and p[1] > q[1]

        def slides(base=None, sides=None):
            if short <= 1e-6 or short * s > FAR:
                return
            for part, d in ((a, -way), (b, way)):
                group = _followers(now, [part], upright=True, stop=(a, b))
                yield _joined(base, _pushed(now, group, d * short)), sides, None
            for part, d in ((a, -way), (b, way)):       # half each
                group = _followers(now, [part], upright=True, stop=(a, b))
                half = _pushed(now, group, d * short / 2)
                other = b if part == a else a
                yield _joined(base, half, _pushed(now, _followers(now, [other], upright=True, stop=(a, b)), -d * short / 2)), sides, None
        if low:
            yield from slides()
        if not low and (over := turned_over(now, b)):
            if short <= 1e-6:
                yield *over, None
            else:
                yield from slides(*over)
    if fa in "ew" and fb in "ew" and fa != fb or fa in "ns" and fb in "ns" and fa != fb:
        k = 1 if fa in "ew" else 0
        d = q[k] - p[k]
        for part, by, other in ((a, d, b), (b, -d, a)):
            if 1e-6 < abs(d) * s < _reach(now, _links_at(now), part):
                group = _followers(now, [part], upright=not k, stop=(other,))
                level = {bid: ((0.0, by) if k else (by, 0.0)) for bid in group}
                yield level, None, None
                if k and (aside := _aside(now, group, by, 1 if (fa == "e") == (part == b) else -1)):
                    yield _joined(level, aside), None, None
    if len(path) > 4 or {"detour", "turns_back"} & set(found["kinds"]):
        for points in _simple_ways(now, i):
            moves = _cleared(now, i, points)
            if moves is not None:
                yield moves, None, {i: points}


def _simple_ways(now: State, i: int):
    """Way points of the plain routes a line could take: straight, one corner or a single step, from its port or from a
    place on the lines its signal already has."""
    s, key = now.scale, now.keys[i]
    blocks = {b.id: b for b in now.report.diagram.blocks}
    ends = []
    for ref in key:
        bid, side, offset = endpoint(ref)
        ends.append((port_point(blocks[bid], side, offset, s), blocks[bid].port_side(side)))
    (p, leaves), (q, enters) = ends
    if leaves not in SIDE_DIR or enters not in SIDE_DIR:
        return
    lead = (AUTO_ROUTE_MIN_RUN + BLOCK_CLEARANCE / 2) / s
    before = tuple(q[k] + SIDE_DIR[enters][k] * lead for k in (0, 1))         # the shortest legible way in
    after = tuple(p[k] + SIDE_DIR[leaves][k] * lead for k in (0, 1))
    others = [now.report.geometry.paths[j] for j, k in enumerate(now.keys) if j != i and k and k[0] == key[0]]
    level = enters in "ew"
    for path in others:
        for a, b in zip(path, path[1:]):
            flat = abs(a[1] - b[1]) < 1e-6
            if flat == level and (a[0] if flat else a[1]) != (b[0] if flat else b[1]):
                k = 0 if flat else 1            # across from a parallel run, then in
                lo, hi = sorted((a[k], b[k]))
                if lo < before[k] < hi:
                    tap = [0.0, 0.0]
                    tap[k], tap[1 - k] = before[k], a[1 - k]
                    turn = [0.0, 0.0]
                    turn[k], turn[1 - k] = before[k], q[1 - k]
                    yield [tap, turn]
            elif flat != level:                 # straight in from a run that lies across
                k = 1 if level else 0
                lo, hi = sorted((a[k], b[k]))
                if lo < q[k] < hi and (a[1 - k] - q[1 - k]) * SIDE_DIR[enters][1 - k] > lead:
                    tap = [0.0, 0.0]
                    tap[k], tap[1 - k] = q[k], a[1 - k]
                    yield [tap]
    if (leaves in "ew") != level:
        corner = (q[0], p[1]) if leaves in "ew" else (p[0], q[1])
        if all((corner[k] - p[k]) * SIDE_DIR[leaves][k] >= 0 and (corner[k] - q[k]) * SIDE_DIR[enters][k] >= 0 for k in (0, 1)):
            yield [list(corner)]
    elif leaves != enters:
        k = 0 if level else 1
        if (before[k] - after[k]) * SIDE_DIR[leaves][k] >= 0:
            for at in dict.fromkeys((round(before[k], 6), round(after[k], 6), round((before[k] + after[k]) / 2, 6))):
                first, second = [0.0, 0.0], [0.0, 0.0]
                first[k], first[1 - k] = at, p[1 - k]
                second[k], second[1 - k] = at, q[1 - k]
                yield [first, second]


def _cleared(now: State, i: int, points) -> dict | None:
    """Moves that take what stands on a plain route out of it, sideways; {} when nothing does, None when it is too much."""
    s, key = now.scale, now.keys[i]
    blocks = {b.id: b for b in now.report.diagram.blocks}
    bid, side, offset = endpoint(key[1])
    path = [tuple(v) for v in points] + [port_point(blocks[bid], side, offset, s)]
    own, room = {_block(r) for r in key}, UNHOOK_CLEAR * .8
    moves: dict = {}
    for bid, boxes in _boxes(now).items():
        if bid in own:
            continue
        for a, b in zip(path, path[1:]):
            way = Box(min(a[0], b[0]) * s - room, min(a[1], b[1]) * s - room, max(a[0], b[0]) * s + room, max(a[1], b[1]) * s + room)
            if not any(way.x0 < o.x1 and o.x0 < way.x1 and way.y0 < o.y1 and o.y0 < way.y1 for o in boxes):
                continue
            if abs(a[0] - b[0]) > 1e-6:
                return None                     # a level run through a row of blocks: not that way
            right, left = way.x1 - min(o.x0 for o in boxes), max(o.x1 for o in boxes) - way.x0
            d = right if right <= left else -left
            if abs(d) > FAR / 2:
                return None
            for other, by in _pushed(now, _followers(now, [bid], upright=True, stop=own), d / s).items():
                if other in own or other in moves and moves[other][0] * by[0] < 0:
                    return None
                if abs(by[0]) > abs(moves.get(other, (0.0, 0.0))[0]):
                    moves[other] = by
    return moves


def _aside(now: State, group: set[str], dy: float, way: int) -> dict | None:
    """How far a group moved up or down by ``dy`` must also step back (``way``: 1 right, -1 left) to stand beside, not on, what is
    there: the second of two labels whose ports are closer than the labels are tall.  None when it is clear anyway."""
    s, boxes, need = now.scale, _boxes(now), 0.0
    for bid in group:
        for a in boxes[bid]:
            for other in boxes:
                for b in boxes[other] if other not in group else ():
                    if a.y0 + dy * s < b.y1 + BLOCK_CLEARANCE and b.y0 < a.y1 + dy * s + BLOCK_CLEARANCE and a.x0 < b.x1 and b.x0 < a.x1:
                        need = max(need, (b.x1 - a.x0 if way > 0 else a.x1 - b.x0) + UNHOOK_CLEAR)
    return {bid: (way * need / s, 0.0) for bid in group} if 0 < need <= FAR / 2 else None


def _joined(*parts) -> dict:
    out: dict = {}
    for part in parts:
        for bid, (x, y) in (part or {}).items():
            was = out.get(bid, (0.0, 0.0))
            out[bid] = (was[0] + x, was[1] + y)
    return out


def better(new: State, old: State) -> bool:
    """No new problem, no more crossings, detours or close runs, fewer bends (or the same with less line), nearly as large
    in print, and the same connections, open leads and texts at the same signals."""
    return (new.score[0] <= old.score[0] and not set(new.issues) - set(old.issues) and new.keys == old.keys
            and open_leads(new) == open_leads(old) and not strayed(new, old)
            and new.scale >= old.scale * SHRINK
            and all(a <= b for a, b in zip(new.score[1:3], old.score[1:3]))
            and new.score[1:] < old.score[1:])


def tidy(table: dict, prof, trials: int = TRIALS) -> tuple[dict, list[dict]]:
    """The drawing with needless turns taken out, and what was done: [{line: end port, moved: blocks, bends: [before, after]}].

    One line at a time: the block it comes from or the block it feeds slides along its row, or up or down to stand level, or
    turns top for bottom; the lines that hang on what moved are drawn anew.  Kept only when ``better``."""
    if table.get("algorithm"):
        return table, []
    now = read(table, prof)
    if now.report.errors:
        return table, []
    done, spent, tried = [], 0, set()
    while spent < trials:
        found = None
        for item in suspects(now):
            if not {"turns_back", "small_step", "many_turns", "detour"} & set(item["kinds"]) or not now.keys[item["line"]]:
                continue
            key = now.keys[item["line"]]
            if key in tried:
                continue
            tried.add(key)
            best = None
            for moves, sides, routes in _ideas(now, item):
                if spent >= trials:
                    break
                spent += 1
                for stretch in (True, False):
                    try:
                        new = read(redraw(now, prof, moves, sides, routes, stretch), prof)
                    except LineError:
                        continue
                    if better(new, now) and new.score[3] <= now.score[3] and new.score[1:4] < now.score[1:4]:
                        if best is None or new.score[1:] < best[0].score[1:]:
                            best = new, moves, sides
                        break
            if best:
                found = item, best
                break
        if found is None:
            break
        item, (new, moves, sides) = found
        done.append({"line": now.keys[item["line"]][1], "moved": sorted({*moves, *(sides or {})}), "bends": [now.score[3], new.score[3]]})
        now = new
        # what moved may have opened a way for a line that found none before
        tried = {k for k in tried if not {_block(r) for r in k} & ({*moves, *(sides or {})})}
    return now.table, done


__all__ = ["KINDS", "LineError", "State", "better", "captions", "named", "open_leads", "read", "redraw", "strayed", "suspects", "tidy",
           "turned_over"]
