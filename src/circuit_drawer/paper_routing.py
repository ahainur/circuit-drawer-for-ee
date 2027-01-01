"""Local edits to existing routing tracks in an explicitly requested paper draft."""
from bisect import bisect_right
from collections import Counter, defaultdict
from copy import deepcopy
from itertools import combinations, pairwise

from .figure_candidates import _nets, verify_control
from .modules import _cross, _segs


def _crossings(paths):
    segments = [_segs(path) for path in paths]
    return {(i, j, p) for (i, a), (j, b) in combinations(enumerate(segments), 2)
            for s in a for t in b if (p := _cross(*s, *t)) is not None}


def power_wires(raw, profile, before):
    """Remove paired crossovers without moving parts, taps on fixed pins or decorations."""
    hops = {tuple(p) for p in raw.get("hops", [])}
    if len(hops) < 2 or any(raw.get(k) for k in
                            ("modules", "callouts", "wave_symbols", "glyphs", "annotations", "regions", "meters")):
        return 0
    paths = raw["wires"]
    fixed = {p[0] for e in raw["elements"] for p in e["pins"].values()}
    tracks = sorted({x for x, _ in hops} - fixed)
    old = _crossings(paths)
    issues = lambda report: Counter((i.code, i.message) for i in report.issues)
    for x, y in pairwise(tracks):
        if any(x < f < y for f in fixed):
            continue
        swap = {x: y, y: x}
        wires = [[[swap.get(a, a), b] for a, b in path] for path in paths]
        new = _crossings(wires)
        removed = {p for _, _, p in old - new}
        if not new < old or not removed <= hops or removed & {p for _, _, p in new}:
            continue
        kept = [p for p in raw["hops"] if tuple(p) not in removed]
        trial = {**raw, "wires": wires, "hops": kept}
        try:
            groups, report, _ = _nets(trial, profile)
        except ValueError:
            continue
        if groups == before[0] and report.ok and not (issues(report) - issues(before[1])):
            raw.update(wires=wires, hops=kept)
            return len(removed)
    return 0


def control_tracks(table, profile):
    """Space and order adjacent fan-out tracks between fixed ports; preserve every signal."""
    from .control.arrange import route_quality
    from .control.check import check
    from .profiles import get_profile
    prof = get_profile(profile)
    report = check(table, prof)
    if not report.ok or not any(isinstance(link.get("from"), list) for link in table["links"]):
        return table
    paths = report.geometry.paths
    # A named endpoint stays on its port. A coordinate endpoint can follow its source trunk.
    fixed = sorted({point[0] for link, path in zip(table["links"], paths) if path
                    for key, point in (("from", path[0]), ("to", path[-1])) if isinstance(link[key], str)})
    verticals = {a[0] for path in paths if path for a, b in _segs(path) if a[0] == b[0] and a != b}
    taps = {link["from"][0] for link in table["links"] if isinstance(link["from"], list)}
    bands = defaultdict(list)
    for x in sorted(verticals - set(fixed)):
        i = bisect_right(fixed, x)
        if 0 < i < len(fixed):
            bands[(fixed[i-1], fixed[i])].append(x)
    best = table
    for (left, right), lanes in bands.items():
        if len(taps.intersection(lanes)) < 2:
            continue
        gap = (right - left) / (len(lanes) + 1)
        if gap <= min(b-a for a, b in pairwise(lanes)) + 1e-6:
            continue
        slots = [round(left + (i+1)*gap, 5) for i in range(len(lanes))]
        orders = [slots]
        for i in range(len(slots)-1):
            order = slots.copy()
            order[i], order[i+1] = order[i+1], order[i]
            orders.append(order)
        base = best
        score = route_quality(base, prof)
        for order in orders:
            move = dict(zip(lanes, order))
            trial = deepcopy(base)
            for link in trial["links"]:
                for point in [link["from"], link["to"], *link.get("via", [])]:
                    if isinstance(point, list):
                        point[0] = move.get(point[0], point[0])
            cost = route_quality(trial, prof)
            if cost >= score or cost[3] > score[3] or cost[4] > score[4] + 1e-6:
                continue
            try:
                checked = verify_control(base, trial, profile, profile)
            except ValueError:
                continue  # The move may have detached or joined a signal tap.
            if not checked["errors"] and not (Counter(check(trial, prof).warnings) - Counter(report.warnings)):
                best, score = trial, cost
    return best
