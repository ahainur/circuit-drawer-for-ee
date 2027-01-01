"""Hard checks on a coordinate table.

A table that fails any error-level check is rejected and must be rewritten
(by hand or by the model that wrote it); there is no automatic repair.  The
messages name the element ids and coordinates involved so the writer can fix
exactly those entries.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from itertools import combinations

from .geometry import (WINDING_GAP, BODY_FRAC, symbol_kind, EPS, MIN_LEAD, SW_HALF_SPAN, SW_LEFT, Box, sw_k, Footprint,
                       COIL_HALF_W, CORE_GAP, Scale, annotation_box, axis_sizes,
                       footprint, is_diagonal, scaled, stacked_port_segment, transformer_frame, unscaled,
                       callout_box, callout_gap, callout_label_box, callout_shape, region_label_box,
                       region_rect, block_rect, block_text_box, isolation_bars, isolation_gap,
                       text_clearance)
from .layout import (EXTRA_WINDINGS, MAX_WINDINGS, OPTIONAL_PINS, PIN_NAMES, SWITCHES, TWO_TERMINAL,
                     Layout, Point, windings)
from .profiles import Profile
from .regions import (ink_problems, outline_area, outline_holes, outline_rects, point_in_outline,
                      problems as region_problems, safe_regions)
from .schema import element_problems
from .glyphs import problems as glyph_problems
from .blocks import TEXT_PAD as BLOCK_TEXT_PAD, problems as block_problems, safe_blocks
from .source_waves import problems as wave_problems, symbols as wave_symbols
from .geometry import wave_symbol

BODY_CLEARANCE = 0.06    # cm between two symbol bodies
PARALLEL_MIN = 0.18      # cm between two parallel lines that run side by side


@dataclass
class Issue:
    code: str
    message: str
    level: str = "error"

    def __str__(self) -> str:
        return f"[{self.level}] {self.code}: {self.message}"


@dataclass
class LabelIssue(Issue):
    # Label rectangles in drawing coordinates, for the same paper/profile as this report.
    label_boxes: list[list[float]] = field(default_factory=list)


@dataclass
class Report:
    scale: Scale
    issues: list[Issue] = field(default_factory=list)
    nets: dict[str, int] = field(default_factory=dict)   # "El.pin" -> net id
    wire_nets: list[int] = field(default_factory=list)
    junctions: list[Point] = field(default_factory=list)  # in layout units

    # The ordered stages are also used to explain a partial check in the editor.
    checked_stages: list[str] = field(default_factory=list)
    issue_stages: dict[str, str] = field(default_factory=dict)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict:
        return {"ok": self.ok,
                "scale_cm_per_unit": [round(self.scale.x, 4), round(self.scale.y, 4)],
                "issues": [vars(i) for i in self.issues],
                "checked_stages": self.checked_stages, "issue_stages": self.issue_stages}


@dataclass
class Seg:
    p: Point
    q: Point
    owner: str          # element id, or "wire[i]"
    kind: str           # "wire" | "lead"

    @property
    def horizontal(self) -> bool:
        return abs(self.p[1] - self.q[1]) < EPS

    @property
    def vertical(self) -> bool:
        return abs(self.p[0] - self.q[0]) < EPS

    @property
    def diagonal(self) -> bool:
        return not (self.horizontal or self.vertical)

    @property
    def hop_rank(self) -> int:
        """Which line of a crossing carries the hop arc: horizontal first,
        then a rising 45-degree line, then a falling one; never a vertical."""
        if self.horizontal:
            return 3
        if self.vertical:
            return 0
        rising = (self.q[0] - self.p[0]) * (self.q[1] - self.p[1]) > 0
        return 2 if rising else 1


def _fmt(p: Point, s: Scale) -> str:
    x, y = unscaled(p, s)
    return f"({round(x, 3):g}, {round(y, 3):g})"


def _key(p: Point) -> tuple[float, float]:
    return (round(p[0], 4), round(p[1], 4))


def _on_interior(pt: Point, seg: Seg) -> bool:
    (x0, y0), (x1, y1) = seg.p, seg.q
    if seg.horizontal:
        return abs(pt[1] - y0) < EPS and min(x0, x1) + EPS < pt[0] < max(x0, x1) - EPS
    if seg.vertical:
        return abs(pt[0] - x0) < EPS and min(y0, y1) + EPS < pt[1] < max(y0, y1) - EPS
    dx, dy = x1 - x0, y1 - y0
    L = (dx * dx + dy * dy) ** 0.5
    if abs((pt[0] - x0) * dy - (pt[1] - y0) * dx) / L > EPS:
        return False
    t = ((pt[0] - x0) * dx + (pt[1] - y0) * dy) / L
    return EPS < t < L - EPS


def _cross_point(a: Seg, b: Seg) -> Point | None:
    """Where two non-parallel lines meet, or None for parallel ones."""
    d1 = (a.q[0] - a.p[0], a.q[1] - a.p[1])
    d2 = (b.q[0] - b.p[0], b.q[1] - b.p[1])
    den = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(den) < 1e-9:
        return None
    t = ((b.p[0] - a.p[0]) * d2[1] - (b.p[1] - a.p[1]) * d2[0]) / den
    return (a.p[0] + t * d1[0], a.p[1] + t * d1[1])


def _segments_cross(a: Seg, b: Seg) -> bool:
    """True when two segments meet anywhere, ends included, or run on top of
    each other."""
    def within(pt: Point, g: Seg) -> bool:
        return (min(g.p[0], g.q[0]) - EPS <= pt[0] <= max(g.p[0], g.q[0]) + EPS
                and min(g.p[1], g.q[1]) - EPS <= pt[1] <= max(g.p[1], g.q[1]) + EPS)
    x = _cross_point(a, b)
    if x is not None:
        return within(x, a) and within(x, b)
    gap, overlap = _parallel(a, b)
    return gap < EPS and overlap > -EPS


def _parallel(a: Seg, b: Seg) -> tuple[float, float]:
    """Gap between two parallel lines and how far they run side by side."""
    dx, dy = a.q[0] - a.p[0], a.q[1] - a.p[1]
    L = (dx * dx + dy * dy) ** 0.5
    ux, uy = dx / L, dy / L
    gap = abs((b.p[0] - a.p[0]) * uy - (b.p[1] - a.p[1]) * ux)
    ta = sorted((0.0, L))
    tb = sorted(((b.p[0] - a.p[0]) * ux + (b.p[1] - a.p[1]) * uy,
                 (b.q[0] - a.p[0]) * ux + (b.q[1] - a.p[1]) * uy))
    return gap, min(ta[1], tb[1]) - max(ta[0], tb[0])


def _same_point(a: Point, b: Point) -> bool:
    return abs(a[0] - b[0]) < EPS and abs(a[1] - b[1]) < EPS


class _UF:
    def __init__(self) -> None:
        self.parent: dict = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b) -> None:
        self.parent[self.find(a)] = self.find(b)


# ---------------------------------------------------------------------------
def footprints(layout: Layout, s: Scale, prof: Profile) -> dict[str, Footprint]:
    return {el.id: footprint(el, s, prof) for el in layout.elements}


def port_joins(layout: Layout) -> list[list[str]]:
    """Net labels: top-level terminals sharing a join name are one net (module copies excluded)."""
    groups: dict[str, list[str]] = {}
    for el in layout.elements:
        name = el.opts.get("join") if el.kind == "port" else None
        if isinstance(name, str) and name.strip() and "/" not in el.id:
            groups.setdefault(name.strip(), []).append(f"{el.id}.p")
    return [refs for refs in groups.values() if len(refs) > 1]


def validate(layout: Layout, s: Scale, prof: Profile, *, connections=(), reserve_label_space=False) -> Report:
    connections = [*connections, *port_joins(layout)]
    rep = Report(scale=s)
    rep.checked_stages.append("geometry")

    def add(issue):
        rep.issue_stages[issue.code] = rep.checked_stages[-1]
        rep.issues.append(issue)

    from .control_view import problems as control_view_problems
    for message in control_view_problems(layout):
        add(Issue("bad-control-view", message))
    from .figure_images import items as image_items
    try:
        image_items(layout.extra)
    except ValueError as exc:
        add(Issue("bad-image", str(exc)))
    # a system block diagram (boxes with icons, no parts) is a drawing too;
    # plain boxes alone are not (a control table also has "blocks")
    if not (layout.elements or layout.wires or layout.annotations or layout.extra.get("wave_symbols")
            or any(b.icon for b in safe_blocks(layout)) or layout.extra.get("images")):
        add(Issue("empty-drawing", "Add components or describe a new topology before exporting."))
        return rep

    # ---- 1. element schema ----------------------------------------------
    ids = [e.id for e in layout.elements]
    for dup in {i for i in ids if ids.count(i) > 1}:
        add(Issue("duplicate-id", f"element id {dup} used more than once"))
    schema_ok = True
    for el in layout.elements:
        need = PIN_NAMES.get(el.kind)
        if need is None:
            add(Issue("unknown-kind", f"{el.id}: unknown kind {el.kind!r}; "
                      f"known kinds: {sorted(PIN_NAMES)}"))
            schema_ok = False
            continue
        missing = [p for p in need if p not in el.pins]
        if el.kind in SWITCHES:
            stray = sorted(set(el.pins) - set(need) - set(OPTIONAL_PINS[el.kind]))
            if stray:
                add(Issue("unknown-pin", f"{el.id}: unknown pins {stray}; allowed pins are {(*need, 'g')}"))
                schema_ok = False
        if el.kind == "transformer":
            # an extra winding needs both ends; any other pin name is a typo
            missing += [f"{w}{end}" for w in EXTRA_WINDINGS for end in "ab"
                        if f"{w}a" in el.pins or f"{w}b" in el.pins
                        if f"{w}{end}" not in el.pins]
            stray = sorted(set(el.pins) - set(need) - set(OPTIONAL_PINS["transformer"]))
            if stray:
                add(Issue("unknown-pin", f"{el.id} (transformer) has unknown pins {stray}; "
                          f"extra windings are w3a/w3b .. w{MAX_WINDINGS}a/w{MAX_WINDINGS}b"))
                schema_ok = False
        if missing:
            add(Issue("missing-pin", f"{el.id} ({el.kind}) lacks pins {missing}"))
            schema_ok = False
    for code, msg in element_problems(layout):
        add(Issue(code, msg))
        schema_ok = False
    for msg in region_problems(layout, s, prof):
        add(Issue("bad-region", msg))
    raw_regions = layout.extra.get("regions", [])
    for i, r in enumerate(raw_regions if isinstance(raw_regions, list) else []):
        if isinstance(r, dict) and r.get("fit") == "members" and ("from" in r or "to" in r):
            add(Issue("region-fit-overrides", f'regions[{i}]: fit="members" overrides from/to; '
                      "remove the explicit corners or use the editor fit button to freeze them", "warning"))
    _subscripts(layout, add)
    for msg in ink_problems(layout):
        add(Issue("bad-color", msg))
    for msg in wave_problems(layout):
        add(Issue("bad-source-wave", msg))
    for msg in glyph_problems(layout):
        add(Issue("bad-glyph", msg))
    from .meters import problems as meter_problems
    for msg in meter_problems(layout):
        add(Issue("bad-meter", msg))
    for msg in block_problems(layout):
        add(Issue("bad-block", msg))
    if not schema_ok:
        return rep

    fps = footprints(layout, s, prof)
    def min_len(kind: str, z: float = 1.0) -> float:
        return prof.bipole_len * BODY_FRAC[kind] * z + 2 * MIN_LEAD

    for el in layout.elements:
        P = {k: scaled(v, s) for k, v in el.pins.items()}
        length, width = axis_sizes(el)
        if el.kind in TWO_TERMINAL:
            a, b = P["a"], P["b"]
            dx, dy = abs(a[0] - b[0]), abs(a[1] - b[1])
            min_two = min_len(symbol_kind(el), length)
            if dx > EPS and dy > EPS and el.kind == "scr":
                add(Issue("not-orthogonal", f"{el.id}: a thyristor's pins must be on one horizontal "
                          f"or vertical line (its gate lead is drawn across that axis)"))
            elif dx > EPS and dy > EPS and is_diagonal(el.pins["a"], el.pins["b"]):
                if (dx * dx + dy * dy) ** 0.5 < min_two - EPS:
                    add(Issue("too-short", f"{el.id}: 45-degree part shorter than "
                              f"{min_two:.2f} cm; move its pins apart"))
            elif dx > EPS and dy > EPS:
                add(Issue("not-orthogonal", f"{el.id}: pins {_fmt(a, s)} and "
                          f"{_fmt(b, s)} are not on one horizontal or vertical line "
                          f"(or an exact 45-degree one, |dx| = |dy|)"))
            elif max(dx, dy) < min_two - EPS:
                k = s.x if dx > dy else s.y
                distance = max(dx, dy)
                # A shortfall below half a printed stroke still leaves both leads visible.
                ink_tolerance = min(MIN_LEAD, prof.line_pt * 2.54 / 72.27 / 2)
                if min_two - distance <= ink_tolerance:
                    add(Issue("short-lead-margin", f"{el.id}: lead margin is short by "
                              f"{(min_two - distance) * 10:.3f} mm on paper", "warning"))
                else:
                    move = math.ceil((min_two - distance) / k * 100) / 100
                    add(Issue("too-short", f"{el.id}: pin distance {distance:.4f} cm "
                              f"< {min_two:.4f} cm needed for the symbol and its leads; "
                              f"move the pins apart by at least {move:.2f} units"))
        elif el.kind in SWITCHES:
            t, b = (P[p] for p in PIN_NAMES[el.kind])
            if "g" in P:
                fp = footprint(el, s, prof)
                delta = tuple(P["g"][i] - fp.centre[i] for i in (0, 1))
                along = sum(delta[i] * fp.extra["u"][i] for i in (0, 1))
                away = -sum(delta[i] * fp.extra["side"][i] for i in (0, 1))
                if abs(along) > EPS or away < SW_LEFT * sw_k(prof) * width + MIN_LEAD - EPS:
                    add(Issue("bad-gate-pin", f"{el.id}.g 须位于栅极侧，与器件中心对齐，并留出至少 {MIN_LEAD:g} cm 引线"))
            span = max(abs(t[0] - b[0]), abs(t[1] - b[1]))
            if abs(t[0] - b[0]) > EPS and abs(t[1] - b[1]) > EPS:
                add(Issue("not-orthogonal", f"{el.id}: a switch's two pins must be on one "
                          f"horizontal or vertical line"))
            elif span < 2 * SW_HALF_SPAN * sw_k(prof) * length - EPS:
                k = s.y if abs(t[0] - b[0]) < EPS else s.x
                add(Issue("too-short", f"{el.id}: its two pins must be at least "
                          f"{2 * SW_HALF_SPAN * sw_k(prof) * length / k:.2f} units apart"))
        elif el.kind == "pmsm":
            a, b, c = (P[k] for k in PIN_NAMES[el.kind])
            if (abs(a[0]-c[0]) > EPS and abs(a[1]-c[1]) > EPS
                    or any(abs(b[i]-(a[i]+c[i])/2) > EPS for i in (0, 1))):
                add(Issue("not-orthogonal", f"{el.id}: PMSM 的 a、b、c 引脚须水平或竖直等距排列，b 在 a 与 c 正中"))
            elif max(abs(a[0]-c[0]), abs(a[1]-c[1])) < 4*MIN_LEAD:
                add(Issue("too-short", f"{el.id}: PMSM 相邻引脚至少间隔 {2*MIN_LEAD:.2f} cm；请分开 a、b、c 引脚"))
        elif el.kind == "transformer":
            axis, _, P = transformer_frame(el, s)
            along, across = (s.y, s.x) if axis[0] == 0 else (s.x, s.y)
            xp, xs = P["p1"][0], P["s1"][0]
            sec = ["s1"] + (["sct"] if "sct" in P else []) + ["s2"]
            # Coils, core lines and a visible gap on each side: anything
            # narrower really overlaps on paper. WINDING_GAP is only the
            # recommended look, so 0.46-0.50 cm is accepted without an issue.
            fit = 2 * (COIL_HALF_W + CORE_GAP) * width + 0.04 + MIN_LEAD
            lo = max(WINDING_GAP[0], fit)
            hi = max(WINDING_GAP[1], lo)
            if abs(P["p2"][0] - xp) > EPS or any(abs(P[k][0] - xs) > EPS for k in sec):
                add(Issue("not-orthogonal", f"{el.id}: windings must be parallel and horizontal or vertical"))
            elif xs - xp < fit - EPS:
                add(Issue("winding-gap", f"{el.id}: secondary must sit "
                          f"{fit / across:.2f}-{hi / across:.2f} units from the primary "
                          f"along its local right axis (now {(xs - xp) / across:.2f})"))
            elif xs - xp > hi + EPS:
                add(Issue("winding-wide", f"{el.id}: winding spacing on paper is {xs - xp:.3f} cm "
                          f"(recommended up to {hi:.3f} cm)", "warning"))
            coils = [("p1", "p2")] + list(zip(sec, sec[1:]))
            min_two = min_len("L", length)
            for u, v in coils:
                if abs(P[u][1] - P[v][1]) < min_two - EPS:
                    add(Issue("too-short", f"{el.id}: winding {u}-{v} shorter than "
                              f"{min_two / along:.2f} units"))
                if P[u][1] < P[v][1]:
                    add(Issue("bad-order", f"{el.id}: pin {u} must precede {v} along the winding axis"))
            # extra windings: on the primary or the secondary axis, either
            # way round (the dot marks wka), long enough, and not overlapping
            # another winding on the same axis
            spans = {"p": [("p", P["p2"][1], P["p1"][1])], "s": [("s", P[sec[-1]][1], P["s1"][1])]}
            for name, a, b in windings(el):
                if name not in EXTRA_WINDINGS:
                    continue
                xa, xb = P[a][0], P[b][0]
                side = "p" if abs(xa - xp) < EPS else "s" if abs(xa - xs) < EPS else None
                if side is None or abs(xb - xa) > EPS:
                    add(Issue("not-orthogonal", f"{el.id}: winding {name} ({a}-{b}) must lie on the "
                              f"primary axis (with p1-p2) or the secondary axis (with s1-s2)"))
                    continue
                if abs(P[a][1] - P[b][1]) < min_two - EPS:
                    add(Issue("too-short", f"{el.id}: winding {a}-{b} shorter than "
                              f"{min_two / along:.2f} units"))
                lo_w, hi_w = sorted((P[a][1], P[b][1]))
                for other, o0, o1 in spans[side]:
                    if lo_w < o1 + EPS and o0 < hi_w + EPS:     # touching ends would join them
                        add(Issue("winding-overlap", f"{el.id}: winding {name} overlaps winding "
                                  f"{other} on the same axis; move {a}/{b} along the axis so the "
                                  f"two coils sit one after the other, with a gap between their ends"))
                spans[side].append((name, lo_w, hi_w))

    # ---- 2. wires ---------------------------------------------------------
    segs: list[Seg] = []
    # A 45-degree lead follows its device or spans matched taps on stacked sheets.
    diag_axes = [Seg(scaled(e.pins["a"], s), scaled(e.pins["b"], s), e.id, "lead")
                 for e in layout.elements if e.kind in TWO_TERMINAL
                 and is_diagonal(e.pins["a"], e.pins["b"])]

    def on_diag_axis(p: Point, q: Point) -> bool:
        def on_line(pt: Point, g: Seg) -> bool:
            dx, dy = g.q[0] - g.p[0], g.q[1] - g.p[1]
            return abs((pt[0] - g.p[0]) * dy - (pt[1] - g.p[1]) * dx) / (dx * dx + dy * dy) ** 0.5 < EPS
        return any(on_line(p, g) and on_line(q, g) for g in diag_axes)

    def valid_diagonal(p, q):
        a, b = _key(unscaled(p, s)), _key(unscaled(q, s))
        if not is_diagonal(a, b):
            return False
        return on_diag_axis(p, q) or (abs(s.x-s.y) < EPS and stacked_port_segment(layout, a, b))

    for i, w in enumerate(layout.wires):
        if len(w) < 2:
            add(Issue("short-wire", f"wire[{i}] needs at least two points"))
            continue
        pts = [scaled(p, s) for p in w]
        for p, q in zip(pts, pts[1:]):
            if _same_point(p, q):
                add(Issue("zero-length", f"wire[{i}] repeats point {_fmt(p, s)}"))
            elif abs(p[0] - q[0]) > EPS and abs(p[1] - q[1]) > EPS and not valid_diagonal(p, q):
                add(Issue("not-orthogonal", f"wire[{i}] segment {_fmt(p, s)} -> "
                          f"{_fmt(q, s)} is diagonal; insert a corner point (a 45-degree "
                          f"wire must follow a 45-degree part or verified stacked port taps)"))
            else:
                segs.append(Seg(p, q, f"wire[{i}]", "wire"))
    for el in layout.elements:
        for p, q in fps[el.id].leads:
            if abs(p[0] - q[0]) < EPS or abs(p[1] - q[1]) < EPS or \
                    is_diagonal(unscaled(p, s), unscaled(q, s)):
                segs.append(Seg(p, q, el.id, "lead"))
    if rep.errors:
        return rep

    rep.checked_stages.append("connections")
    # measurement marks sit on a wire; their arrow is checked as a line
    from .meters import crowded, meters, out_problem, resolved, shape as meter_shape, wire_axis
    meter_at: dict[str, Point] = {}
    meter_marks = []
    for i, m in enumerate(meters(layout)):
        if m is None:
            continue
        axis, why = wire_axis(layout, m["at"], s)
        if axis is not None and (near := crowded(layout, m, axis, s)):
            axis, why = None, near
        if axis is None:
            add(Issue("meter-off-wire", f"meters[{i}] ({m['kind']}) at "
                      f"{_fmt(scaled(m['at'], s), s)} {why}"))
            continue
        m = resolved(m, axis)
        if (msg := out_problem(m, axis)):
            add(Issue("bad-meter", f"meters[{i}]: {msg}"))
            continue
        meter_at[f"meters[{i}]"] = scaled(m["at"], s)
        meter_marks.append((f"meters[{i}]", meter_shape(m, axis, s, prof)))
    # ---- 3. symbol bodies -------------------------------------------------
    bodies = [(el.id, b) for el in layout.elements for b in fps[el.id].bodies]
    bodies += [(f"wave of {eid}", fp.extra["source_wave"]["box"])
               for eid, fp in fps.items() if "source_wave" in fp.extra]
    bodies += [(f"wave_symbols[{i}]", wave_symbol(scaled(w["at"], s), w["wave"], w["scale"])[1])
               for i, w in enumerate(wave_symbols(layout)) if w is not None]
    bodies += [(eid, b) for eid, sh in meter_marks for b in sh.bodies]
    for (ia, ba), (ib, bb) in combinations(bodies, 2):
        if ia != ib and ba.overlaps(bb, BODY_CLEARANCE):
            add(Issue("body-overlap", f"{ia} and {ib} symbols overlap or are "
                      f"closer than {BODY_CLEARANCE} cm"))
    on_wire = {f"wave_symbols[{i}]" for i, w in enumerate(wave_symbols(layout)) if w and w["on_wire"]}
    crossed: set[str] = set()
    for seg in segs:
        for eid, b in bodies:
            if seg.owner != eid and b.hits_segment(seg.p, seg.q):
                host = meter_at.get(eid)
                if host is not None and (_on_interior(host, seg) or _same_point(host, seg.p)
                                         or _same_point(host, seg.q)):
                    continue        # the wire the mark sits on
                if eid in on_wire:
                    crossed.add(eid)
                    continue
                add(Issue("line-through-body", f"{seg.owner} line {_fmt(seg.p, s)} -> "
                          f"{_fmt(seg.q, s)} runs through the symbol of {eid}"))
    for eid in sorted(crossed):
        add(Issue("on-wire-allowed", f"{eid} sits on a wire on purpose (on_wire); the wire "
                  f"under it is hidden in the drawing and stays connected", "note"))
    meter_lines = [Seg(*sh.arrow, eid, "meter") for eid, sh in meter_marks if sh.arrow]
    for g in meter_lines:
        for eid, b in bodies:
            if eid != g.owner and b.hits_segment(g.p, g.q):
                add(Issue("line-through-body", f"the arrow of {g.owner} runs through the symbol "
                          f"of {eid}; shorten it or turn it to the other side"))
        for w in segs:
            if w.kind == "wire" and _segments_cross(g, w):
                add(Issue("meter-arrow-crosses", f"the arrow of {g.owner} crosses {w.owner}; "
                          f"shorten it or turn it to the other side", "warning"))
                break

    # ---- 4. line against line --------------------------------------------
    hops = [scaled(h, s) for h in layout.hops]
    used_hops: set[int] = set()
    for a, b in combinations(segs, 2):
        if a.owner == b.owner and a.kind == "lead":
            continue
        if a.diagonal or b.diagonal:
            _slanted_pair(a, b, hops, used_hops, add, s)
            continue
        if a.horizontal == b.horizontal:
            fixed_a = a.p[1] if a.horizontal else a.p[0]
            fixed_b = b.p[1] if b.horizontal else b.p[0]
            ax = sorted((a.p[0], a.q[0]) if a.horizontal else (a.p[1], a.q[1]))
            bx = sorted((b.p[0], b.q[0]) if b.horizontal else (b.p[1], b.q[1]))
            overlap = min(ax[1], bx[1]) - max(ax[0], bx[0])
            gap = abs(fixed_a - fixed_b)
            if gap < EPS and overlap > EPS:
                add(Issue("collinear-overlap", f"{a.owner} and {b.owner} run on top "
                          f"of each other near {_fmt(a.p, s)}"))
            elif EPS < gap < PARALLEL_MIN and overlap > EPS:
                add(Issue("too-close", f"{a.owner} and {b.owner} run parallel only "
                          f"{gap:.2f} cm apart (min {PARALLEL_MIN} cm)"))
            continue
        h, v = (a, b) if a.horizontal else (b, a)
        x, y = v.p[0], h.p[1]
        cross = (x, y)
        if _on_interior(cross, h) and _on_interior(cross, v):
            k = next((i for i, hp in enumerate(hops) if _same_point(hp, cross)), None)
            if k is None:
                add(Issue("unmarked-crossing", f"{h.owner} crosses {v.owner} at "
                          f"{_fmt(cross, s)} without a junction; reroute or add "
                          f"this point to hops"))
            elif h.kind != "wire":
                add(Issue("bad-hop", f"hop at {_fmt(cross, s)} must sit on a "
                          f"horizontal wire, not on {h.owner}"))
            else:
                used_hops.add(k)
    for i, hp in enumerate(hops):
        if i not in used_hops:
            add(Issue("unused-hop", f"hop at {_fmt(hp, s)} is not on a crossing",
                      "warning"))

    # ---- 5. connectivity --------------------------------------------------
    uf = _UF()
    pin_at: dict[str, Point] = {}
    for el in layout.elements:
        for name, p in el.pins.items():
            pin_at[f"{el.id}.{name}"] = scaled(p, s)
    wire_segs = [g for g in segs if g.kind == "wire"]
    lead_segs = [g for g in segs if g.kind == "lead"]
    for g in wire_segs:
        uf.union(_key(g.p), _key(g.q))
    endpoints = [(g.p, g) for g in wire_segs] + [(g.q, g) for g in wire_segs]
    # T junctions: an end point landing inside another wire joins it
    on_lead: set = set()
    for pt, own in endpoints + [(p, None) for p in pin_at.values()]:
        for g in wire_segs:
            if g is not own and _on_interior(pt, g):
                uf.union(_key(pt), _key(g.p))
        for g in lead_segs:
            if _on_interior(pt, g):
                is_own_pin = any(_same_point(pt, pin_at[f"{g.owner}.{n}"])
                                 for n in layout.element(g.owner).pins)
                if not is_own_pin:
                    on_lead.add(_key(pt))
                    add(Issue("touches-lead", f"a connection at {_fmt(pt, s)} lands on "
                              f"the lead of {g.owner}; connect at its pins instead"))
    for el in layout.elements:
        names = list(el.pins)
        for u, v in combinations(names, 2):
            if _same_point(el.pins[u], el.pins[v]):
                add(Issue("shorted-pins", f"{el.id}.{u} and {el.id}.{v} coincide"))

    # incidence count at each point, to find dangling ends and junction dots
    # Zero-length port symbols also need the incidence of a wire through them.
    degree: dict[tuple[float, float], int] = {_key(p): 0 for p in pin_at.values()}
    for g in segs:
        for p in (g.p, g.q):
            degree[_key(p)] = degree.get(_key(p), 0) + 1
    for g in wire_segs:
        for pt in list(degree):
            if _on_interior(pt, g):
                degree[pt] += 2
    for el in layout.elements:
        if el.kind == "port":           # the circle ends the wire
            k = _key(pin_at[f"{el.id}.p"])
            degree[k] = degree.get(k, 0) + 1
    nc = layout.extra.get("no_connect", [])
    nc = {p for p in nc if isinstance(p, str)} if isinstance(nc, list) else set()
    # A pin in an explicit module-compiler connection is joined even with no
    # wire drawn to it (a folded instance's port, see Assembly.sheets).
    joined = {ref for refs in connections if len(refs) > 1 for ref in refs}
    simulation = layout.extra.get("simulation")
    settings = simulation.get("components", {}) if isinstance(simulation, dict) else {}
    if isinstance(settings, dict):
        for el in layout.elements:
            cfg = settings.get(el.id, {})
            if (el.kind in SWITCHES and "g" in el.pins and isinstance(cfg, dict)
                    and cfg.get("gate_drive") == "internal" and not cfg.get("gate_source")):
                joined.add(f"{el.id}.g")  # The explicit internal source drives this terminal.
    for ref, p in pin_at.items():
        if ref in nc and degree.get(_key(p), 0) >= 2:
            add(Issue("bad-no-connect", f"{ref}: NoConn 只允许用于悬空引脚，请移除标记或断开连接"))
        if ref not in joined and degree.get(_key(p), 0) < 2 and ref not in nc:
            add(Issue("open-pin", f"{ref} at {_fmt(p, s)} is not connected"))
    for pt, g in endpoints:
        # an end on a lead is already reported as touches-lead
        if degree.get(_key(pt), 0) < 2 and _key(pt) not in on_lead:
            add(Issue("dangling-wire", f"{g.owner} ends at {_fmt(pt, s)} without "
                      f"meeting anything"))
    rep.junctions = sorted(tuple(round(v, 3) for v in unscaled(k, s))
                           for k, d in degree.items() if d >= 3)

    # Only the module compiler supplies these explicit, labelled port joins.
    # Ordinary JSON net names never imply a physical connection by themselves.
    for refs in connections:
        # A compiler-provided join may end in an omitted module. Its complete
        # circuit is checked separately; never join across the omitted device.
        refs = [ref for ref in refs if ref in pin_at]
        if refs:
            for ref in refs[1:]:
                uf.union(_key(pin_at[refs[0]]), _key(pin_at[ref]))
    roots: dict = {}
    for ref, p in pin_at.items():
        r = uf.find(_key(p))
        rep.nets[ref] = roots.setdefault(r, len(roots))

    for wire in layout.wires:
        root = uf.find(_key(scaled(wire[0], s)))
        rep.wire_nets.append(roots.setdefault(root, len(roots)))
    from .electrical import problems as electrical_problems
    from .model_mapping import problems as model_problems
    from .emi import problems as emi_problems
    for code, message in (*electrical_problems(layout, rep.nets), *model_problems(layout), *emi_problems(layout, rep.nets)):
        add(Issue(code, message))

    # ---- 6. drawing must match the declared netlist ----------------------
    if layout.netlist:
        for ref in layout.netlist:
            if ref not in rep.nets:
                add(Issue("netlist-unknown-pin", f"netlist names {ref}, which is not "
                          f"a pin in the drawing"))
        known = [r for r in layout.netlist if r in rep.nets]
        # one issue per declared net drawn in pieces, and one per pair of
        # declared nets the drawing joins, not one per pin pair
        declared: dict[str, list[str]] = {}
        drawn: dict[int, list[str]] = {}
        for r in known:
            declared.setdefault(layout.netlist[r], []).append(r)
            drawn.setdefault(rep.nets[r], []).append(r)
        for net, refs in declared.items():
            pieces: dict[int, list[str]] = {}
            for r in refs:
                pieces.setdefault(rep.nets[r], []).append(r)
            if len(pieces) > 1:
                groups = " | ".join(", ".join(g) for g in pieces.values())
                add(Issue("netlist-open", f"net {net} is drawn in {len(pieces)} separate "
                          f"pieces: {groups}; join them with a wire"))
        for refs in drawn.values():
            nets = sorted({layout.netlist[r] for r in refs})
            for a, b in combinations(nets, 2):
                pa = ", ".join(r for r in refs if layout.netlist[r] == a)
                pb = ", ".join(r for r in refs if layout.netlist[r] == b)
                add(Issue("netlist-short", f"the drawing joins net {a} ({pa}) "
                          f"and net {b} ({pb})"))
        for ref in rep.nets:
            if ref not in layout.netlist and not ref.endswith(".sct"):
                add(Issue("netlist-missing", f"{ref} is drawn but not declared in "
                          f"the netlist", "warning"))

    rep.checked_stages.append("labels")
    # ---- 7. regions and callouts ------------------------------------------
    regions, callouts = safe_regions(layout, s, prof)
    _check_regions(regions, callouts, bodies, s, add)
    _check_region_frames(regions, [g for g in segs if g.kind == "wire"],
                         [scaled(j, s) for j in rep.junctions], s, prof, add,
                         [scaled(e.pins["p"], s) for e in layout.elements if e.kind == "port" and "p" in e.pins])
    _check_details(regions, callouts, [g for g in segs if g.kind == "wire"], s, add)
    _check_members(regions, fps, s, add)
    _check_frame_leads(layout, regions, s, add, fps, prof)
    _check_frame_overlap(regions, s, prof, add)
    blocks = safe_blocks(layout)
    _check_blocks(blocks, callouts, bodies, segs, s, prof, add)

    # ---- 8. text --------------------------------------------------------
    texts: list[tuple[str, Box, float]] = []
    ink_bodies = {eid: fp.extra["ink_body"] for eid, fp in fps.items() if "ink_body" in fp.extra}

    def label_issue(code, message, *boxes):
        marks = [[*unscaled((b.x0, b.y0), s), *unscaled((b.x1, b.y1), s)] for b in boxes]
        add(LabelIssue(code, message, "warning", marks))

    for el in layout.elements:
        fp = fps[el.id]
        labels = [fp.extra["ink_label"]] if "ink_label" in fp.extra and not reserve_label_space else fp.labels
        texts += [(f"label of {el.id}", b, text_clearance(el.opts.get("label_size"), prof)) for b in labels]
    for r in regions:
        if (box := region_label_box(r, s, prof, ink=not reserve_label_space)) is not None:
            texts.append((f"label of {r.name}", box, text_clearance(r.size, prof)))
    callout_lines = []
    for c in callouts:
        if (box := callout_label_box(c, s, prof)) is not None:
            gap = callout_gap(c, s, prof)
            if gap and any(gap.x0 <= p[0] <= gap.x1 and gap.y0 <= p[1] <= gap.y1
                           for p in (scaled(c.start, s), scaled(c.end, s))):
                add(Issue("inline-label-end", f"label of {c.name} covers an arrow endpoint; "
                          "lengthen the arrow, shorten the text or move label_at toward the middle"))
            texts.append((f"label of {c.name}", box, text_clearance(c.size, prof)))
            mark = isolation_gap(c, s)
            if mark is not None and gap is not None and mark.overlaps(gap):
                add(Issue("isolation-on-label", f"the isolation mark of {c.name} sits on its "
                          "inline label; move isolation or label_at apart"))
        callout_lines += [(c.name, p, q) for p, q in _outline(c, s)]
    for b in blocks:
        if (box := block_text_box(b, s, prof)) is not None:
            texts.append((f"text of {b.name}", box, text_clearance(b.size, prof)))
    texts += [(f"label of {eid}", sh.label, text_clearance(sh.font_pt, prof))
              for eid, sh in meter_marks if sh.label is not None]
    for a in layout.annotations:
        texts.append((f"text {a.text!r}", annotation_box(a, s, prof), text_clearance(a.size, prof)))
        if ARROW_TEXT.fullmatch(a.text.strip()):
            add(Issue("arrow-as-text", f"text {a.text!r} draws an arrow out of a symbol; "
                      f"use a callout (\"callouts\": [{{\"from\": ..., \"to\": ...}}])"))
        if a.arrow and not any(_on_interior(scaled(a.at, s), g)
                               for g in segs if g.kind == "wire"):
            add(Issue("arrow-off-wire", f"current arrow {a.text!r} at "
                      f"{_fmt(scaled(a.at, s), s)} is not on a wire"))
    from .geometry import electrical_labels
    if not any(i.code == "bad-electrical" for i in rep.issues):
        for label in electrical_labels(layout, s, prof):
            texts.append((f"{label.kind} label {label.text} ({label.ref})", label.box, text_clearance(label.font_pt, prof)))
            if label.blocked:
                add(Issue("electrical-label-space", f"{label.ref}: no clear space for {label.text}; "
                          "move nearby elements/text or shorten the network name in the editor"))
    sheets = [(_region_areas(r, s), _frame_edges(r, s)) for r in regions]
    for name, box, clearance in texts:
        ink = Box(box.x0 + LEAD_STUB/2, box.y0 + LEAD_STUB/2, box.x1 - LEAD_STUB/2, box.y1 - LEAD_STUB/2)
        for k, (r, (_, edges)) in enumerate(zip(regions, sheets)):
            # of the frames the program fits; an edge under a later frame that holds the whole text is not seen
            if (r.fitted and name != f"label of {r.name}" and any(ink.hits_segment(p, q) for p, q in edges)
                    and not any(regions[j].fill != "none" and any(_contains(a, box) for a in sheets[j][0])
                                for j in range(k + 1, len(regions)))):
                label_issue("region-cuts-text", f"the edge of {r.name} runs through {name}; move the text or its "
                            f"part, or put the text on another side of its part", box)
        for eid, b in bodies:
            target = b if reserve_label_space else ink_bodies.get(eid, b)
            if name.endswith(f"of {eid}") or not box.overlaps(target, clearance):
                continue
            if box.overlaps(target):
                label_issue("text-on-symbol", f"{name} overlaps the symbol of {eid}", box)
            else:
                label_issue("text-clearance", f"{name} is close to the symbol of {eid}", box)
        for g in segs + meter_lines:
            if box.hits_segment(g.p, g.q):
                label_issue("text-on-line", f"{name} is crossed by {g.owner} "
                            f"{_fmt(g.p, s)} -> {_fmt(g.q, s)}", box)
        for b in blocks:
            if name != f"text of {b.name}" and box.overlaps(block_rect(b, s)):
                add(Issue("text-on-block", f"{name} overlaps {b.name}; move the text out of the box"))
        # Report once per arrow, not once for every sampled segment.
        allowed = {c.name for c in callouts if c.over_parts}
        for owner in dict.fromkeys(o for o, p, q in callout_lines
                                   if o not in allowed and box.hits_segment(p, q) and name != f"label of {o}"):
            add(Issue("text-on-callout", f"{name} is covered by {owner}"))
    for (na, ba, ca), (nb, bb, cb) in combinations(texts, 2):
        if ba.overlaps(bb):
            label_issue("text-overlap", f"{na} overlaps {nb}", ba, bb)
        elif ba.overlaps(bb, max(ca, cb)):
            label_issue("text-clearance", f"{na} is close to {nb}", ba, bb)

    return rep


def _edges(b: Box) -> list[tuple[Point, Point]]:
    c = [(b.x0, b.y0), (b.x1, b.y0), (b.x1, b.y1), (b.x0, b.y1)]
    return list(zip(c, c[1:] + c[:1]))


def _contains(outer: Box, inner: Box) -> bool:
    return (outer.x0 - EPS <= inner.x0 and inner.x1 <= outer.x1 + EPS
            and outer.y0 - EPS <= inner.y0 and inner.y1 <= outer.y1 + EPS)


def _core(b: Box) -> Box:
    """A symbol or label box less FRAME_SLIP: a frame edge on its very rim does not cut it."""
    return Box(b.x0 + FRAME_SLIP, b.y0 + FRAME_SLIP, b.x1 - FRAME_SLIP, b.y1 - FRAME_SLIP)


def _region_areas(region, scale):
    """Rectangles that cover the front sheet exactly: the sheet itself, or the largest
    rectangles inside an L or U (a box inside the sheet lies wholly in one of them)."""
    box = region_rect(region, scale)
    outline = region.outline((box.x0, box.y0, box.x1, box.y1))
    if not outline:
        return (box,)
    return tuple(Box(*r) for r in outline_rects(outline))


def _region_holes(region, scale):
    """The cut corners of a front sheet: parts of its rectangle it leaves out."""
    box = region_rect(region, scale)
    outline = region.outline((box.x0, box.y0, box.x1, box.y1))
    return [Box(*r) for r in outline_holes(outline)] if outline else []


def _check_regions(regions, callouts, bodies, s: Scale, add) -> None:
    """A region's edge (or a panel behind it) must not cut a symbol in two,
    and a callout arrow must not cover one."""
    opaque = [(_region_areas(r, s) if r.fill != "none" else ()) for r in regions]
    for index, r in enumerate(regions):
        hit: set[str] = set()
        for k in range(len(r.layers) + 1):
            rect = region_rect(r, s, k)
            outline = r.outline((rect.x0,rect.y0,rect.x1,rect.y1))
            edges = list(zip(outline,outline[1:]+outline[:1])) if outline else list(_edges(rect))
            for eid, b in bodies:
                if eid in hit:
                    continue
                covers = opaque[index if k else index+1:]
                if any(_contains(area, b) for group in covers for area in group):
                    continue
                if any(_core(b).hits_segment(p, q) for p, q in edges):
                    hit.add(eid)
                    where = "edge" if k == 0 else f"stacked panel {k}"
                    add(Issue("region-cuts-symbol", f"the {where} of {r.name} runs through "
                              f"the symbol of {eid}; move the corner so the part is wholly "
                              f"inside or outside"))
    for c in callouts:
        pts, segs = callout_shape(c, s), _outline(c, s)
        if c.over_parts:
            add(Issue("callout-overlap-allowed", f"{c.name}: 已允许这支块箭头覆盖元件和文字（over_parts）；可在属性或问题栏撤回", "note"))
        for eid, b in bodies:
            covered = c.style == "block" and _inside_poly(b, pts)
            if not c.over_parts and (covered or any(b.hits_segment(p, q) for p, q in segs)):
                add(Issue("callout-on-symbol", f"{c.name} covers the symbol of {eid}; "
                          f"end the arrow before the part"))


REGION_WIRE_CLEAR = 0.06   # cm: a frame closer than this to a parallel wire looks stuck to it
REGION_DOT_CLEAR = 0.15    # cm from a frame to a junction dot's centre (dot radius plus a gap)
FRAME_SLIP = 0.005         # cm, a quarter of a line: symbols keep their printed size when a figure is refitted to
                           # the column by a few parts in a thousand, and an edge set on a symbol's rim slips
TITLE_ROW_SLACK = 0.3      # cm: titles closer than this in height read as one row
TITLE_OVERHANG = 0.15      # cm a title may stick out past either side of its frame
FRAME_ADVICE = ("region-title-wide", "region-touches-wire", "region-titles-uneven")


def _frame_edges(r, s: Scale):
    rect = region_rect(r, s)
    outline = r.outline((rect.x0, rect.y0, rect.x1, rect.y1))
    return list(zip(outline, outline[1:] + outline[:1])) if outline else list(_edges(rect))


def _along(edge, g: Seg, clear: float) -> bool:
    """A wire running beside a frame edge, closer than clear, over more than clear."""
    (ax, ay), (bx, by) = edge
    if abs(ay - by) < EPS and g.horizontal:
        lo, hi = max(min(ax, bx), min(g.p[0], g.q[0])), min(max(ax, bx), max(g.p[0], g.q[0]))
        return abs(ay - g.p[1]) < clear - EPS and hi - lo > clear
    if abs(ax - bx) < EPS and g.vertical:
        lo, hi = max(min(ay, by), min(g.p[1], g.q[1])), min(max(ay, by), max(g.p[1], g.q[1]))
        return abs(ax - g.p[0]) < clear - EPS and hi - lo > clear
    return False


def _near(edge, point, clear: float) -> bool:
    (ax, ay), (bx, by) = edge
    x = min(max(point[0], min(ax, bx)), max(ax, bx))
    y = min(max(point[1], min(ay, by)), max(ay, by))
    return math.hypot(point[0] - x, point[1] - y) < clear


def _check_region_frames(regions, wires, junctions, s: Scale, prof: Profile, add, ports=()) -> None:
    """Printed-figure advice on stage frames (warnings only): a title sticking
    out well past its frame, a frame drawn along a wire or past a junction dot, and
    titles of side-by-side frames at slightly different heights.  A frame with
    terminals on its outline is a block the wiring connects to (a module box),
    so wires meeting it there are expected."""
    titles = []
    for r in regions:
        rect = region_rect(r, s)
        label = region_label_box(r, s, prof, ink=True)
        if label is not None and r.label_pos in ("above", "below", "inside") \
                and max(rect.x0 - label.x0, label.x1 - rect.x1) > TITLE_OVERHANG:
            add(Issue("region-title-wide", f"the title of {r.name} is wider than its frame; "
                      f"widen the frame or shorten the title", "warning"))
        if label is not None and r.label_pos in ("above", "below"):
            titles.append((r, rect, label))
        edges = _frame_edges(r, s)
        if any(_near(e, p, EPS) for e in edges for p in ports):
            continue
        touching = list(dict.fromkeys(g.owner for g in wires
                                      if any(_along(e, g, REGION_WIRE_CLEAR) for e in edges)))
        dots = [j for j in junctions if any(_near(e, j, REGION_DOT_CLEAR) for e in edges)]
        if touching or dots:
            what = [f"runs along {', '.join(touching[:3])}{' ...' if len(touching) > 3 else ''}"] if touching else []
            what += [f"passes the junction dot at {_fmt(dots[0], s)}"] if dots else []
            if getattr(r, "fitted", False):
                # The program fits this frame; its edge found no place between the
                # members and that wire (the parts stand too close to it).
                from .frame_fit import MIN_PAD, WIRE_CLEAR
                fix = (f"the program fits this frame to its members, so move that wire, or the group's "
                       f"parts with their wires, about {math.ceil((MIN_PAD + WIRE_CLEAR)*10)/10:.1f} cm "
                       f"further apart")
            else:
                fix = "move the frame edge clear so the frame and the wiring read apart"
            add(Issue("region-touches-wire", f"the frame of {r.name} {' and '.join(what)}; {fix}", "warning"))
    for (a, ra, la), (b, rb, lb) in combinations(titles, 2):
        side = min(ra.y1, rb.y1) - max(ra.y0, rb.y0) > .5 * min(ra.y1 - ra.y0, rb.y1 - rb.y0)
        dy = abs((la.y0 + la.y1) - (lb.y0 + lb.y1)) / 2
        if a.label_pos == b.label_pos and side and EPS < dy < TITLE_ROW_SLACK:
            add(Issue("region-titles-uneven", f"the titles of {a.name} and {b.name} sit "
                      f"{dy:.2f} cm apart in height; align the frame edges they hang from", "warning"))


LEAD_STUB = 0.05   # cm of a member's lead outside its frame that a reader sees as a stub
# Printed cm: a lead cut within this of another group's frame was left out to keep the
# frames apart (the frame pad plus the gap between frames, frame_fit.PAD + FRAME_GAP).
FRAME_REACH = 0.3


def _check_frame_leads(layout, regions, s: Scale, add, fps=None, prof: Profile | None = None) -> None:
    """A frame around parts takes in each member's short lead up to its first bend or
    junction (the rule the program fits frames by, frame_fit.Wiring.leads): an edge
    that cuts such a lead leaves a stub of wire sticking out, often into the next
    frame (trial run 2026-12-02: low-side source to the return line, C_IN to ground).
    A lead the frame leaves out names what stands in its way (review of PR #366:
    the I_IN meter beside the precharge switch)."""
    from .frame_fit import LEAD_PAD, PART_CLEAR, Wiring
    elements = {e.id: e for e in layout.elements}
    framed = [r for r in regions if r.members and all(m in elements for m in r.members)]
    if not framed:
        return
    wiring = Wiring(layout, s)
    # What a fitted frame keeps out: other parts and their labels, free text, meters.
    things = [(eid, eid, [*fp.bodies, *fp.labels]) for eid, fp in (fps or {}).items()]
    if prof is not None:
        from .geometry import annotation_box
        for i, ann in enumerate(getattr(layout, "annotations", None) or []):
            try:
                things.append((None, f"annotations[{i}]", [annotation_box(ann, s, prof)]))
            except (KeyError, ValueError, TypeError):
                continue
        try:
            from . import meters as meter_marks
            for item in meter_marks.placed(layout, s, prof):
                if item is not None:
                    things.append((None, f"meters[{item[0]}]", [meter_marks.extent(item[3], label=True)]))
        except (KeyError, ValueError, TypeError):
            pass
    leads = {id(r): wiring.leads([(p[0] * s.x, p[1] * s.y) for m in r.members for p in elements[m].pins.values()],
                                 set(r.members)) for r in framed}
    for r in framed:
        rect = region_rect(r, s)
        outline = (r.outline((rect.x0, rect.y0, rect.x1, rect.y1))
                   or [(rect.x0, rect.y0), (rect.x1, rect.y0), (rect.x1, rect.y1), (rect.x0, rect.y1)])
        # A lead that ends where a wire from another frame's members ends (the leg of
        # the next stage) links the two stages: it has to cross from one into the other.
        linked = {path[-1] for o in framed if o is not r for path, _, _ in leads[id(o)]}
        # Frames of other groups (not one holding this one): a lead cut where one of
        # them stands close was left out to keep the two frames apart.
        others = [(o, _region_areas(o, s)) for o in framed
                  if o is not r and not set(r.members) <= set(o.members) and not set(o.members) <= set(r.members)]
        cut, crowded, room, blocking, moves = [], [], 0.0, [], []
        for path, kind, take in leads[id(r)]:
            if not take or not point_in_outline(path[0], outline) or path[-1] in linked:
                continue
            out, outside = 0.0, []
            for p, q in zip(path, path[1:]):
                n = max(1, math.ceil(math.dist(p, q) / 0.02))
                for k in range(n):
                    m = (p[0] + (q[0] - p[0]) * (k + .5) / n, p[1] + (q[1] - p[1]) * (k + .5) / n)
                    if not point_in_outline(m, outline):
                        out += math.dist(p, q) / n
                        outside.append(m)
            if out > LEAD_STUB:
                owner = next((f"{e}.{pin}" for e, pin in wiring.pins_at.get(path[0], ()) if e in r.members), "a member")
                cut.append(f"{owner} ({out:.2f} cm outside)")
                near = [o.name for o, areas in others if any(
                    a.x0 - FRAME_REACH <= x <= a.x1 + FRAME_REACH and a.y0 - FRAME_REACH <= y <= a.y1 + FRAME_REACH
                    for a in areas for x, y in outside)]
                if near:
                    crowded += [n for n in near if n not in crowded]
                    room = max(room, out)
                # Where the frame has to reach to hold the lead with its pad: what
                # stands there and how far into it.
                xs, ys = [x for x, _ in path], [y for _, y in path]
                need = Box(min(rect.x0, min(xs) - LEAD_PAD), min(rect.y0, min(ys) - LEAD_PAD),
                           max(rect.x1, max(xs) + LEAD_PAD), max(rect.y1, max(ys) + LEAD_PAD))
                for eid, name, boxes in things:
                    if eid in r.members:
                        continue
                    for b in boxes:
                        g = Box(b.x0 - PART_CLEAR, b.y0 - PART_CLEAR, b.x1 + PART_CLEAR, b.y1 + PART_CLEAR)
                        if not g.overlaps(need):
                            continue
                        meet = Box(max(g.x0, need.x0), max(g.y0, need.y0), min(g.x1, need.x1), min(g.y1, need.y1))
                        if (meet.x0 >= rect.x0 - EPS and meet.x1 <= rect.x1 + EPS
                                and meet.y0 >= rect.y0 - EPS and meet.y1 <= rect.y1 + EPS):
                            continue    # not where the frame would have to grow
                        # the shortest way out of the area the frame needs
                        way = min((g.x1 - need.x0, "left"), (need.x1 - g.x0, "right"),
                                  (g.y1 - need.y0, "down"), (need.y1 - g.y0, "up"))
                        if name not in blocking:
                            blocking.append(name)
                            moves.append((name, way, need))
        if cut:
            if crowded:
                from .frame_fit import FRAME_GAP
                fix = (f"the frame of {', '.join(crowded)} stands too close to leave it room: move the two "
                       f"groups of parts about {room + FRAME_GAP:.2f} cm further apart")
            elif r.fitted and blocking:
                name, (dist, way), need = moves[0]
                fix = (f"the program fits this frame to its members and would take the lead in, but "
                       f"{', '.join(blocking[:3])} stands where the frame would have to reach (x "
                       f"{need.x0/s.x:.2f} to {need.x1/s.x:.2f}, y {need.y0/s.y:.2f} to {need.y1/s.y:.2f} "
                       f"in layout units): move {name} out of that area, the shortest way about "
                       f"{(dist + 0.02)/(s.x if way in ('left', 'right') else s.y):.2f} {way}, or shorten "
                       f"the lead")
            elif r.fitted:
                fix = ("the program fits this frame to its members and takes the lead in unless a part, "
                       "label or meter outside the frame stands in the way: move that clear of the lead")
            else:
                fix = ('write the frame as fit: "members" so the program takes the lead in, or move its '
                       'fixed edge past the bend')
            add(Issue("region-cuts-lead", f"the frame of {r.name} cuts the lead from "
                      f"{', '.join(cut[:3])}{' ...' if len(cut) > 3 else ''} before its first bend or "
                      f"junction; {fix}", "warning"))


def _check_frame_overlap(regions, s: Scale, prof: Profile, add) -> None:
    """Frames around two different groups of parts neither overlap nor nearly touch,
    and neither sits on the other's title (review of PR #366: modules set close
    and an LLC bridge beside its tank overlapped; a stage title lay on the top edge of
    the frame below). Frames that share members (one holding the other) are exempt."""
    from .frame_fit import FRAME_GAP
    framed = [(r, set(r.members), _region_areas(r, s)) for r in regions if r.members]
    # The program's own stage frames (paper_stages) keep a smaller gap and place their
    # titles themselves: the gap and title rules here are those of fitted frames.
    for a, ma, pa in framed:
        title = region_label_box(a, s, prof) if a.fitted and a.label_pos != "inside" else None
        if title is None:
            continue
        inner = Box(title.x0 + LEAD_STUB, title.y0 + LEAD_STUB/2, title.x1 - LEAD_STUB, title.y1 - LEAD_STUB/2)
        for b, mb, pb in framed:
            if b is not a and b.fitted and not ma & mb and any(x.overlaps(inner) for x in pb):
                add(Issue("region-overlap", f"the title of {a.name} sits on the frame of {b.name}: "
                          f"set the title on the free side (label_pos) or move the two groups of "
                          f"parts further apart", "warning"))
    for k, (a, ma, pa) in enumerate(framed):
        for b, mb, pb in framed[k + 1:]:
            if ma & mb:
                continue
            # Separation of the nearest pieces: the gap on the axis they stand apart
            # on, or minus the overlap where they overlap on both.
            sep = min(max(max(y.x0 - x.x1, x.x0 - y.x1), max(y.y0 - x.y1, x.y0 - y.y1)) for x in pa for y in pb)
            if sep < -LEAD_STUB:
                add(Issue("region-overlap", f"the frames of {a.name} and {b.name} overlap by "
                          f"{-sep:.2f} cm: their parts stand too close for two frames; move one "
                          f"group about {FRAME_GAP - sep:.2f} cm away from the other, or frame "
                          f"the parts together", "warning"))
            elif a.fitted and b.fitted and sep < FRAME_GAP/2 - EPS:
                add(Issue("region-overlap", f"the frames of {a.name} and {b.name} stand only "
                          f"{max(sep, 0):.2f} cm apart: their parts are set too close; move one group "
                          f"about {FRAME_GAP - max(sep, 0):.2f} cm away from the other, or frame the "
                          f"parts together", "warning"))


def _check_blocks(blocks, callouts, bodies, segs, s: Scale, prof: Profile, add) -> None:
    """A function block is a box of its own: no symbol, wire or other block
    inside it, its text fits, and a signal arrow ends at its edge instead of
    running through it."""
    rects = [(b, block_rect(b, s)) for b in blocks]
    for b, r in rects:
        if (t := block_text_box(b, s, prof)) is not None and not b.icon and (
                t.x1 - t.x0 + 2 * BLOCK_TEXT_PAD > r.x1 - r.x0 + EPS
                or t.y1 - t.y0 + 2 * BLOCK_TEXT_PAD > r.y1 - r.y0 + EPS):
            add(Issue("block-text-overflow", f"the text of {b.name} does not fit its box; "
                      f"widen the box or shorten the text"))
        for eid, body in bodies:
            if r.overlaps(body):
                add(Issue("block-on-symbol", f"{b.name} overlaps the symbol of {eid}; "
                          f"move the box clear of the circuit"))
        for owner in dict.fromkeys(g.owner for g in segs if r.hits_segment(g.p, g.q)):
            add(Issue("line-through-block", f"{owner} runs through {b.name}; route it "
                      f"around the box or end it at the edge"))
        for c in callouts:
            if c.style == "line" and any(r.hits_segment(p, q) for p, q in _outline(c, s)):
                add(Issue("callout-through-block", f"{c.name} runs through {b.name}; end the "
                          f"arrow at the edge of the box or route it around with via"))
    for (a, ra), (b, rb) in combinations(rects, 2):
        if ra.overlaps(rb):
            add(Issue("block-overlap", f"{a.name} overlaps {b.name}"))


# a subscript of two or more characters written without braces: LaTeX lowers
# only the first one ($V_in$ prints V_i n); \_ is a literal underscore
SUBSCRIPT = re.compile(r"(?<!\\)_([A-Za-z0-9]{2,})")


def _subscripts(layout: Layout, add) -> None:
    texts = [(f"label of {e.id}", e.label) for e in layout.elements]
    texts += [(f"{k} of {e.id}", e.opts.get(k)) for e in layout.elements for k in ("current", "ratio")]
    texts += [(f"annotations[{i}]", a.text) for i, a in enumerate(layout.annotations)]
    for key, field in (("regions", "label"), ("callouts", "label"), ("blocks", "text")):
        raw = layout.extra.get(key)
        texts += [(f"{key}[{i}]", d.get(field)) for i, d in enumerate(raw if isinstance(raw, list) else [])
                  if isinstance(d, dict)]
    for owner, text in texts:
        if isinstance(text, str) and (m := SUBSCRIPT.search(text)):
            sub = m[1]
            add(Issue("subscript-braces", f"{owner}: {text!r} lowers only {sub[0]!r} of the subscript "
                      f"_{sub}; write _{{{sub}}}", "warning"))


# an annotation that is nothing but an arrow glyph (maybe coloured or bold)
ARROW_TEXT = re.compile(r"\$?(\\(color\w*|textcolor|boldsymbol|bm|mathbf|large|huge|"
                        r"Large|Huge)\b|\{[^{}]*\}|\[[^\]]*\]|\s)*\\(long)?(right|left|"
                        r"Right|Left|Long(right|left))arrow\}*\$?|\$?\\to\$?|[→⇒⟶⟹]+")
DETAIL_REACH = 0.5   # cm: an arrow ending this close to a region points at it


def _check_details(regions, callouts, wires, s: Scale, add) -> None:
    """The region an arrow points into (and starts outside) holds a zoomed
    detail: a separate drawing, so no wire may cross into it from the
    circuit it magnifies."""
    for c in callouts:
        a, b = scaled(c.start, s), scaled(c.end, s)
        targets = []
        for r in regions:
            areas = _region_areas(r, s)
            if any(_inside(box, b, DETAIL_REACH) for box in areas) and not any(_inside(box, a) for box in areas):
                targets.append((areas, r))
        if not targets:
            continue
        def area(target):
            r = target[1]
            outline = r.outline((0, 0, 1, 1))
            return (r.x1-r.x0)*(r.y1-r.y0)*(outline_area(outline) if outline else 1)
        areas, r = min(targets, key=area)
        holes = _region_holes(r, s)
        crossing = sorted({g.owner for g in wires if any(box.hits_segment(g.p, g.q) for box in areas)
                           and (not all(any(_inside(box, p) for box in areas) for p in (g.p, g.q))
                                or any(hole.hits_segment(g.p, g.q) for hole in holes))})
        if crossing and c.detail is False:
            add(Issue("detail-off", f"{c.name} only points at {r.name} (detail: false); the "
                      f"parts in it are the real circuit, so {', '.join(crossing)} may wire them", "note"))
        elif crossing:
            add(Issue("detail-wired", f"{c.name} points at the zoomed detail in {r.name}, "
                      f"but {', '.join(crossing)} wire it to the circuit outside; a detail "
                      f"is a separate drawing: its parts get their own node names and its "
                      f"terminals end in ports, the arrow is the only link"))


def _inside(b: Box, p: Point, grow: float = -EPS) -> bool:
    return b.x0 - grow < p[0] < b.x1 + grow and b.y0 - grow < p[1] < b.y1 + grow


def _check_members(regions, fps, s: Scale, add) -> None:
    """A region that lists its members is a module: every member's symbol
    and label sits wholly inside the front rectangle, and a part inside it
    that is not listed is pointed out (it may belong to the module)."""
    for r in regions:
        if not r.members:
            continue
        areas = _region_areas(r, s)
        for m in r.members:
            if m not in fps:
                add(Issue("bad-region", f"{r.name}: member {m} is not an element of the table"))
            elif not all(any(_contains(box, _core(b)) for box in areas) for b in fps[m].bodies + fps[m].labels):
                add(Issue("member-outside", f"{m} is listed in {r.name} but is not wholly "
                          f"inside it; move the region's corners or the part"))
        for eid, fp in fps.items():
            if eid not in r.members and fp.bodies and all(any(_contains(box, b) for box in areas) for b in fp.bodies):
                add(Issue("unlisted-member", f"{eid} sits inside {r.name} but is not in its "
                          f"members", "warning"))


def _outline(c, s: Scale) -> list[tuple[Point, Point]]:
    """Edges of a block callout's outline, or the one line of a line callout."""
    pts = callout_shape(c, s)
    if c.style == "block":
        return list(zip(pts, pts[1:] + pts[:1]))
    return list(zip(pts, pts[1:])) + isolation_bars(c, s)


def _inside_poly(b: Box, pts: list[Point]) -> bool:
    """The box centre lies inside the polygon (even-odd rule)."""
    x, y = (b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2
    inside = False
    for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[:1]):
        if (y0 > y) != (y1 > y) and x < x0 + (y - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside


def _slanted_pair(a: Seg, b: Seg, hops, used_hops, add, s: Scale) -> None:
    """Line-against-line checks when one of the two runs at 45 degrees."""
    cross = _cross_point(a, b)
    if cross is None:
        gap, overlap = _parallel(a, b)
        if gap < EPS and overlap > EPS:
            add(Issue("collinear-overlap", f"{a.owner} and {b.owner} run on top "
                      f"of each other near {_fmt(a.p, s)}"))
        elif EPS < gap < PARALLEL_MIN and overlap > EPS:
            add(Issue("too-close", f"{a.owner} and {b.owner} run parallel only "
                      f"{gap:.2f} cm apart (min {PARALLEL_MIN} cm)"))
        return
    if not (_on_interior(cross, a) and _on_interior(cross, b)):
        return
    k = next((i for i, hp in enumerate(hops) if _same_point(hp, cross)), None)
    if k is None:
        add(Issue("unmarked-crossing", f"{a.owner} crosses {b.owner} at "
                  f"{_fmt(cross, s)} without a junction; reroute or add "
                  f"this point to hops"))
        return
    wires = [g for g in (a, b) if g.kind == "wire" and g.hop_rank > 0]
    if not wires:
        add(Issue("bad-hop", f"hop at {_fmt(cross, s)} must sit on a horizontal "
                  f"or 45-degree wire, not on {a.owner} / {b.owner}"))
    else:
        used_hops.add(k)


# ---------------------------------------------------------------------------
def extent(layout: Layout, s: Scale, prof: Profile) -> Box:
    """Bounding box of everything drawn, in cm."""
    from .geometry import decorated_extent
    boxes: list[Box] = []
    from .figure_images import safe_items
    from .geometry import image_box
    boxes += [image_box(item, s) for item in safe_items(layout.extra)]
    for el in layout.elements:
        fp = footprint(el, s, prof)
        boxes += fp.bodies + fp.labels
        if "source_wave" in fp.extra:
            boxes.append(fp.extra["source_wave"]["box"])
        for p, q in fp.leads:
            boxes.append(Box(min(p[0], q[0]), min(p[1], q[1]),
                             max(p[0], q[0]), max(p[1], q[1])))
    for w in layout.wires:
        for p in w:
            x, y = scaled(p, s)
            boxes.append(Box(x, y, x, y))
    for a in layout.annotations:
        boxes.append(annotation_box(a, s, prof))
    for w in wave_symbols(layout):
        if w is not None:
            boxes.append(wave_symbol(scaled(w["at"], s), w["wave"], w["scale"])[1])
    regions, callouts = safe_regions(layout, s, prof)
    for r in regions:
        boxes += [decorated_extent(region_rect(r, s, k), r.shadow) for k in range(len(r.layers) + 1)]
        boxes += [b for b in (region_label_box(r, s, prof),) if b is not None]
    for c in callouts:
        boxes += [b for b in (callout_box(c, s), callout_label_box(c, s, prof)) if b is not None]
    for b in safe_blocks(layout):
        boxes.append(decorated_extent(block_rect(b, s), b.shadow))
        if b.icon and (label := block_text_box(b, s, prof)) is not None:
            boxes.append(label)
    from .glyphs import glyphs
    for glyph in glyphs(layout):
        a, b = scaled(glyph["from"], s), scaled(glyph["to"], s)
        boxes.append(Box(min(a[0],b[0]),min(a[1],b[1]),max(a[0],b[0]),max(a[1],b[1])))
    from .meters import extent as meter_extent, placed
    boxes += [meter_extent(p[3], label=True) for p in placed(layout, s, prof) if p is not None]
    return Box(min(b.x0 for b in boxes), min(b.y0 for b in boxes),
               max(b.x1 for b in boxes), max(b.y1 for b in boxes))


def fit_scale(layout: Layout, prof: Profile, *, connections=()) -> Scale:
    """Fit the column limit without stretching small circuits unnecessarily.

    Prefer one printed centimetre per coordinate unit when that fits and
    passes validation. If symbols/labels need more room, try progressively
    wider spacing up to the original column fit. Never move JSON coordinates.
    """
    if not (layout.elements or layout.wires or layout.annotations or any(wave_symbols(layout))):
        return Scale(1.0, 1.0)

    def width(sx: float) -> float:
        b = extent(layout, Scale(sx, sx), prof)
        return b.x1 - b.x0

    lo, hi = 0.05, prof.max_scale
    for _ in range(50):
        mid = (lo + hi) / 2
        if width(mid) > prof.width_cm:
            hi = mid
        else:
            lo = mid
    diagonal = any(e.kind in TWO_TERMINAL and is_diagonal(e.pins["a"], e.pins["b"])
                   for e in layout.elements) or any(is_diagonal(a, b) and stacked_port_segment(layout, a, b)
                     for w in layout.wires for a,b in zip(w, w[1:]))

    def at(x):
        if diagonal:
            return Scale(min(x, prof.y_max_scale), min(x, prof.y_max_scale))
        return Scale(x, min(max(x, prof.y_min_scale), prof.y_max_scale))

    # Fixed physical symbol sizes may require a little extra lead/label space.
    # This bounded scale search is not a placement or routing algorithm.
    natural = min(1.0, lo)
    for step in range(9):
        x = natural + 0.05 * step
        if x >= lo - EPS:
            break
        candidate = at(x)
        # Keep the roomier original fit when space is available. A user-selected
        # paper scale only needs the actual drawing check.
        trial = validate(layout, candidate, prof, connections=connections, reserve_label_space=True)
        if trial.ok and not any(isinstance(i, LabelIssue) or i.code in ("short-lead-margin", "winding-wide")
                                for i in trial.issues):
            return candidate
    return at(lo)


def collapsed_box_issues(layout: Layout, instances, s: Scale, prof: Profile) -> list[Issue]:
    """Solid module envelopes, excluding their own ports and hidden internals.

    Ordinary decorative regions are deliberately not component envelopes.
    Use the rendered region rectangles and component footprints in printed cm.
    Only interior overlap counts: a lead or pin may meet the frame boundary.
    NoConn crosses and electrical captions are decorations, not device ink.
    """
    from .regions import parse_region
    box_ids = {f"{iid}/box" for iid in instances}
    boxes = {r["id"][:-4]: region_rect(parse_region(r, i, layout, s, prof), s)
             for i, r in enumerate(layout.extra.get("regions", []))
             if r.get("id") in box_ids}
    issues = []
    for (a, ba), (b, bb) in combinations(boxes.items(), 2):
        if ba.overlaps(bb):
            issues.append(Issue("module-box-overlap", f"折叠框 {a} 与 {b} 重叠；请缩小方框或调整实例位置"))
    for iid, box in boxes.items():
        for el in layout.elements:
            if el.id.startswith(iid + "/"):
                continue
            fp = footprint(el, s, prof)
            covered = []
            if any(box.overlaps(body) for body in fp.bodies):
                covered.append("符号")
            if any(box.hits_segment(p, q) for p, q in fp.leads):
                covered.append("引线")
            if any(box.overlaps(label) for label in fp.labels):
                covered.append("标签")
            if any(_inside(box, scaled(p, s)) for p in el.pins.values()):
                covered.append("引脚")
            if covered:
                issues.append(Issue("module-box-overlap", f"折叠框 {iid} 压到元件 {el.id}（{'、'.join(covered)}）；请缩小方框或调整位置"))
    return issues


def check(layout: Layout, prof: Profile, scale: Scale | None = None, *, connections=()) -> Report:
    return check_with_assembly(layout, prof, scale, connections=connections)[0]


def check_with_assembly(layout: Layout, prof: Profile, scale: Scale | None = None, *, connections=()):
    """``check()`` and, for a table with modules, the assembly it was drawn
    from (None otherwise or when it could not be built), so a caller that
    also needs the drawn view does not assemble the table a second time."""
    # Report schema mistakes before fitting the scale: measuring a label
    # looks its side up directly and would fail on a misspelt one.
    from .drawing_scale import read as drawing_scale, width_issue
    from .figure_style import paper_profile
    try:
        prof = paper_profile(prof, layout.extra)
    except ValueError as exc:
        return Report(scale or Scale(1, 1), [Issue("bad-figure", str(exc))]), None
    waveform = layout.extra.get("waveform")
    if isinstance(waveform, dict) and {"insets", "plot_style", "grid"}.intersection(waveform):
        from .waveform_insets import validate as check_insets
        try:
            check_insets(waveform)
        except ValueError as exc:
            return Report(scale or Scale(1, 1), [Issue("bad-waveform-inset", str(exc))]), None
    try:
        requested = drawing_scale(layout)
    except ValueError as exc:
        return Report(scale or Scale(1, 1), [Issue("bad-drawing-scale", str(exc))]), None
    locked = scale is None and requested is not None
    if locked:
        scale = requested
    early = element_problems(layout)
    if early:
        return Report(scale or Scale(1, 1), [Issue(code, msg) for code, msg in early]), None
    if "modules" in layout.extra:
        from .modules import checked
        from .regions import RegionError
        try:
            assembly, _, report = checked(layout, prof, scale)
            if locked and assembly is not None:
                issue = width_issue(assembly.view, report.scale, prof)
                if issue:
                    report.issues.append(issue)
            return report, assembly
        except RegionError as exc:
            return Report(scale or Scale(1, 1), [Issue("bad-region", str(exc))]), None
        except (ValueError, TypeError, KeyError) as exc:
            return Report(scale or Scale(1, 1), [Issue("bad-module", str(exc))]), None
    s = fit_scale(layout, prof, connections=connections) if scale is None else scale
    rep = validate(layout, s, prof, connections=connections)
    if locked:
        issue = width_issue(layout, s, prof)
        if issue:
            rep.issues.append(issue)
    if s.x < prof.min_scale:
        rep.issues.append(Issue("too-cramped", f"the circuit only fits "
                                f"{prof.name} at scale {s.x:.2f} < {prof.min_scale}; "
                                f"use a wider profile or a more compact layout"))
    return rep, None
