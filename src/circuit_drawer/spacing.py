"""Printed-size spacing for a finished table: keep the order, recompute the gaps.

A coordinate table is drawn in abstract units and ``fit_scale`` squeezes only
x into the column, so a horizontal inductor or two switch legs that looked
roomy in units can come out too short or crowded on paper.  ``tidy`` works on
the printed sizes instead:

1. Rewrite the table so one unit is one printed centimetre (x and y alike):
   the fit then stays at 1:1 and each gap means what it measures on paper.
2. Widen only the gaps between the parts a crowding issue names (a label on
   the next switch, a too-short inductor, a winding gap), by the smallest step
   that clears it, as long as no other issue appears.
3. Narrow loose gaps (plain wire runs) until the drawing is back inside the
   column, never below ``MIN_GAP`` and never adding an issue.

Every move is a monotone map of whole columns or rows: parts keep their order,
wires stay straight, junctions stay junctions.  The circuit (pin groups) is
checked before the candidate is returned.  This is a candidate the user (or
the AI drawing flow, for new drawings only) adopts; it never runs at render
time.
"""

from __future__ import annotations

import bisect
import copy
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, field

from .geometry import Scale, is_diagonal
from .layout import DECORATION_SECTIONS, Layout
from .profiles import Profile
from .validate import check, extent, fit_scale

GRID = 0.05          # cm; also the smallest gap between two distinct columns
MIN_GAP = 0.4        # cm; a loose wire run is never squeezed below this
STEPS = (0.05, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5, 0.6, 0.8, 1.0, 1.2)
MAX_MOVES = 24
BUDGET_S = 5.0      # wall-clock cap; past it the best result so far is returned
ONE = Scale(1.0, 1.0)

# Issues that more room between columns or rows can clear.
_CROWDING = {"too-short", "winding-gap", "body-overlap", "too-close", "too-cramped",
             "text-on-symbol", "text-overlap", "text-on-line", "short-lead-margin",
             "winding-wide", "text-clearance"}
_LABEL_HITS = {"text-on-symbol", "text-overlap", "text-on-line"}
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


@dataclass
class Result:
    layout: Layout
    notes: list[str] = field(default_factory=list)
    changed: bool = False
    too_narrow: bool = False      # still wider than the column after tidying
    before: tuple = ()
    after: tuple = ()


def _score(report) -> tuple:
    """Lower is better: errors, labels on things, other spacing warnings."""
    errors = sum(1 for i in report.issues if i.level == "error")
    hits = sum(1 for i in report.issues if i.code in _LABEL_HITS)
    soft = sum(1 for i in report.issues if i.code in _CROWDING and i.level != "error"
               and i.code not in _LABEL_HITS)
    return errors, hits, soft


def _codes(report) -> Counter:
    return Counter(i.code for i in report.issues)


def _wiring(lay: Layout, prof: Profile, connections=()) -> frozenset | None:
    """Pin groups, traced at a generous scale.

    Which pins meet depends only on the coordinates, not on the printed size,
    but a too-short part stops ``check`` before it traces connections.  At
    four times the size those spacing errors are gone, so the tracing runs
    for any table whose wiring itself is sound.
    """
    rep = check(lay, prof, Scale(4.0, 4.0), connections=connections)
    return _groups(rep) if rep.nets else None


def _groups(report) -> frozenset:
    nets: dict = {}
    for pin, net in report.nets.items():
        nets.setdefault(net, set()).add(pin)
    return frozenset(frozenset(p) for p in nets.values())


# ---- monotone maps of one axis ---------------------------------------------

def _anchors(lay: Layout, axis: int) -> list[float]:
    vals = {p[axis] for el in lay.elements for p in el.pins.values()}
    vals |= {p[axis] for w in lay.wires for p in w}
    vals |= {p[axis] for p in lay.hops}
    return sorted(round(v, 4) for v in vals)


def _interp(old: list[float], new: list[float], v: float) -> float:
    if not old:
        return v
    if v <= old[0]:
        return new[0] + (v - old[0])
    if v >= old[-1]:
        return new[-1] + (v - old[-1])
    k = bisect.bisect_right(old, v) - 1
    if abs(v - old[k]) < 1e-9:
        return new[k]
    t = (v - old[k]) / (old[k + 1] - old[k])
    return new[k] + t * (new[k + 1] - new[k])


def _remap(lay: Layout, axis: int, old: list[float], new: list[float]) -> Layout:
    out = copy.deepcopy(lay)

    def f(p):
        q = list(p)
        q[axis] = round(_interp(old, new, p[axis]), 4)
        return (q[0], q[1])

    for el in out.elements:
        first = next(iter(el.pins.values()), None)
        el.pins = {k: f(v) for k, v in el.pins.items()}
        off = el.opts.get("label_offset")
        if first is not None and isinstance(off, (list, tuple)) and len(off) == 2:
            a = first[axis]
            moved = list(off)
            moved[axis] = round(_interp(old, new, a + off[axis]) - _interp(old, new, a), 4)
            el.opts["label_offset"] = moved
    out.wires = [[f(p) for p in w] for w in out.wires]
    out.hops = [f(p) for p in out.hops]
    for a in out.annotations:
        a.at = f(a.at)
    return out


def _to_cm(lay: Layout, s: Scale) -> Layout:
    """Same printed picture, one unit = one cm, columns on the 0.05 grid."""
    for axis, k in ((0, s.x), (1, s.y)):
        old = _anchors(lay, axis)
        new: list[float] = []
        for i, v in enumerate(old):
            x = round(round(v * k / GRID) * GRID, 4)
            if new:
                gap = old[i] - old[i - 1]
                floor = new[-1] + (GRID if gap >= GRID else gap)
                x = max(x, round(floor, 4))
            new.append(x)
        lay = _remap(lay, axis, old, new)
    return lay


def _shift(lay: Layout, axis: int, gap: int, d: float) -> Layout:
    """Change gap ``gap`` (between anchor ``gap`` and ``gap + 1``) by ``d``."""
    old = _anchors(lay, axis)
    new = [v + (d if i > gap else 0.0) for i, v in enumerate(old)]
    return _remap(lay, axis, old, new)


# ---- what to widen --------------------------------------------------------

def _named(issue, ids: set[str]) -> list[str]:
    return [w for w in _ID.findall(issue.message) if w in ids]


def _candidate_gaps(lay: Layout, issue, axis: int) -> list[int]:
    """Gaps along ``axis`` lying between the parts the issue names."""
    by_id = {el.id: el for el in lay.elements}
    names = _named(issue, set(by_id))
    if not names:
        return []
    coords = [p[axis] for n in names for p in by_id[n].pins.values()]
    lo, hi = min(coords), max(coords)
    anchors = _anchors(lay, axis)
    gaps = [i for i in range(len(anchors) - 1) if anchors[i] >= lo - 1e-9 and anchors[i + 1] <= hi + 1e-9]
    if len(names) == 1 or not gaps:
        # A label beside one part: the gaps just outside its own span.
        i = bisect.bisect_left(anchors, lo - 1e-9)
        j = bisect.bisect_right(anchors, hi + 1e-9) - 1
        gaps += [g for g in (i - 1, j) if 0 <= g < len(anchors) - 1]
    return sorted(set(gaps))


def _width(lay: Layout, prof: Profile) -> float:
    b = extent(lay, ONE, prof)
    return b.x1 - b.x0


def _widen(lay, prof, rep, should_stop):
    notes = []
    for _ in range(MAX_MOVES):
        if should_stop():
            break
        crowded = [i for i in rep.issues if i.code in _CROWDING]
        if not crowded:
            break
        base = _score(rep)
        best = None
        tried = set()
        for issue in crowded:
            for axis in (0, 1):
                for g in _candidate_gaps(lay, issue, axis):
                    if (axis, g) in tried or should_stop():
                        continue
                    tried.add((axis, g))
                    for d in STEPS:
                        cand = _shift(lay, axis, g, d)
                        r = check(cand, prof, ONE)
                        sc = _score(r)
                        if sc < base:
                            # Prefer the bigger improvement, then a smaller step,
                            # then rows (height is free, the column width is not).
                            key = (sc, d, -axis)
                            if best is None or key < best[0]:
                                best = (key, cand, r, axis, g, d)
                            break
        if best is None:
            break
        _, lay, rep, axis, g, d = best
        notes.append(f"{'列' if axis == 0 else '行'}间距 {g + 1} 加宽 {d:.2f} cm")
    return lay, rep, notes


def _narrow(lay, prof, rep, target, should_stop):
    notes = []
    for _ in range(3):
        over = _width(lay, prof) - target
        if over <= 1e-6 or should_stop():
            break
        progress = False
        anchors = _anchors(lay, 0)
        gaps = sorted(range(len(anchors) - 1), key=lambda i: anchors[i] - anchors[i + 1])
        for g in gaps:
            anchors = _anchors(lay, 0)
            room = anchors[g + 1] - anchors[g] - MIN_GAP
            want = min(room, over)
            steps = min(int(room / GRID + 1e-9), math.ceil(want / GRID - 1e-9))
            if steps <= 0:
                continue
            base, codes = _score(rep), _codes(rep)
            lo, hi, keep = 0, steps, None
            while lo < hi and not should_stop():   # largest shrink that adds no issue
                mid = (lo + hi + 1) // 2
                cand = _shift(lay, 0, g, -mid * GRID)
                r = check(cand, prof, ONE)
                if r.ok >= rep.ok and _score(r) <= base and not (_codes(r) - codes):
                    lo, keep = mid, (cand, r)
                else:
                    hi = mid - 1
            if keep:
                lay, rep = keep
                over -= lo * GRID
                progress = True
                notes.append(f"列间距 {g + 1} 收窄 {lo * GRID:.2f} cm")
            if over <= 1e-6 or should_stop():
                break
        if not progress:
            break
    return lay, rep, notes


def skip_reason(layout: Layout) -> str | None:
    if "modules" in layout.extra:
        return "含模块的图请先展开模块再整理间距"
    if any(layout.extra.get(k) for k in DECORATION_SECTIONS) or layout.extra.get("images"):
        return "含背景框、标注箭头、图块、图片等装饰的图暂不支持自动整理间距"
    waveform = layout.extra.get("waveform")
    if isinstance(waveform, dict) and waveform.get("insets"):
        return "含波形插图的图暂不支持自动整理间距"
    if layout.extra.get("drawing_scale") is not None:
        return "这张图指定了固定的印刷比例，不自动整理间距"
    if layout.extra.get("control_view"):
        return "控制框图不走这个整理"
    if not layout.elements:
        return "图中没有元件"
    slanted = any(is_diagonal(a, b) for w in layout.wires for a, b in zip(w, w[1:]))
    slanted |= any(len(el.pins) == 2 and is_diagonal(*el.pins.values()) for el in layout.elements)
    if slanted:
        # Moving one column would change a 45-degree angle.
        return "含斜线或斜放元件的图暂不支持自动整理间距"
    return None


def tidy(layout: Layout, prof: Profile, *, connections=(), should_stop=lambda: False,
         budget_s: float = BUDGET_S) -> Result:
    """A candidate with gaps sized for print; ``layout`` itself is not changed.

    Never call this while the user drags or wires: it is for a finished AI
    drawing or the explicit editor command, and stops after ``budget_s``.
    """
    deadline = time.monotonic() + budget_s
    caller_stop = should_stop

    def should_stop():
        return caller_stop() or time.monotonic() > deadline

    reason = skip_reason(layout)
    if reason:
        return Result(layout, [reason])
    # check() reports schema mistakes (a misspelt label side...) before it
    # fits the scale, so let it fit and read the scale back.
    start = check(layout, prof, connections=connections)
    s = start.scale
    if not start.ok and not all(i.code in _CROWDING for i in start.errors):
        return Result(layout, ["图里还有与间距无关的错误，先修好再整理间距"], before=_score(start))
    wiring = _wiring(layout, prof, connections)
    if wiring is None:
        return Result(layout, ["图里有连接错误，先修好再整理间距"], before=_score(start))
    lay = _to_cm(layout, s)
    rep = check(lay, prof, ONE)
    lay, rep, notes = _widen(lay, prof, rep, should_stop)
    lay, rep, more = _narrow(lay, prof, rep, prof.width_cm, should_stop)
    notes += more
    # Judge the candidate the way it will be drawn: with its own fitted scale.
    final = check(lay, prof, fit_scale(lay, prof, connections=connections), connections=connections)
    if _wiring(lay, prof, connections) != wiring:
        # The moves are monotone, so this only catches a bug.
        return Result(layout, ["整理后连接关系对不上，已放弃，保持原图"], before=_score(start))
    if _score(final) >= _score(start):
        note = "间距已经合适，无需整理" if _score(start) == (0, 0, 0) else "整理后没有变好，保持原图"
        return Result(layout, [note], before=_score(start))
    narrow = _width(lay, prof) > prof.width_cm + 1e-6
    if narrow:
        notes.append(f"整理后仍比{prof.name}栏宽，按比例缩小时横向元件会变短；建议切到双栏")
    return Result(lay, notes, changed=True, too_narrow=narrow,
                  before=_score(start), after=_score(final))
