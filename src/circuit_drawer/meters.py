"""Measurement marks on wires: the table's ``meters`` section.

Papers show where a controller reads the circuit: a ring around the line for
a current sensor, a short bar with an arrow for a voltage tap, a thick bar
across the line for the point of common coupling (PCC).  These marks only
decorate the drawing: the wire under them stays one wire, and the netlist and
the simulation never see them.

    {"kind": "current", "at": [x, y], "label": "$i_\\mathrm{g}$", "out": "down"}
    {"kind": "voltage", "at": [x, y], "label": "$u_\\mathrm{PCC}$"}
    {"kind": "pcc", "at": [x, y], "label": "PCC"}

``at`` sits on a straight run of wire, not on a corner, an end or a junction.
``out`` (up / down / left / right, across the wire) draws the measured signal
leaving the mark as an arrow ``length`` cm long; a voltage tap always has one,
by default on the side away from its label.  ``side`` places the label
(default above a horizontal wire, right of a vertical one), ``size`` is its
font in pt (the profile's 8 pt by default).  ``color`` is an ink name or
#rrggbb (black by default).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .geometry import FONT_RANGE, Box, Scale, centred, font_of, scaled, text_size, unscaled
from .profiles import Profile
from .regions import valid_ink

KINDS = ("current", "voltage", "pcc")
SIDES = ("above", "below", "left", "right")
OUTS = ("up", "down", "left", "right", "none")
FIELDS = {"kind", "at", "label", "side", "out", "length", "color", "size"}
LENGTH_RANGE = (0.2, 3.0)   # cm, the out arrow
LABELS = {"current": "电流传感器", "voltage": "电压测量", "pcc": "PCC 竖条"}

RING_R = 0.1        # cm, current-sensor ring
DOT_R = 0.025       # cm, the dot inside the ring
TAP_GAP = 0.08      # cm from the wire to a voltage tap's bar
TAP_HALF = 0.1      # cm, half the tap bar
PCC_HALF = 0.28     # cm, half the PCC bar
PCC_WEIGHT = 3.0    # PCC bar width in line widths
ARROW_LENGTH = 0.5  # cm, default out arrow
ARROW_HALF = 0.05   # cm, half the width checked around an arrow (its head)
LABEL_GAP = 0.08    # cm between a mark and its label

DIRS = {"up": (0.0, 1.0), "down": (0.0, -1.0), "left": (-1.0, 0.0), "right": (1.0, 0.0)}
OPPOSITE = {"up": "down", "down": "up", "left": "right", "right": "left"}
SIDE_DIR = {"above": "up", "below": "down", "left": "left", "right": "right"}
EPS = 1e-6


def _finite(v) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)


def parse(d) -> dict:
    """The checked fields of one entry, defaults filled in except those that
    depend on the wire under the mark (side, and a voltage tap's out)."""
    if not isinstance(d, dict):
        raise ValueError("a meter must be an object")
    extra = d.keys() - FIELDS
    if extra:
        raise ValueError(f"unknown meter fields: {sorted(extra)}; allowed: {sorted(FIELDS)}")
    kind = d.get("kind")
    if kind not in KINDS:
        raise ValueError(f"meter kind must be one of {KINDS}")
    p = d.get("at")
    if not isinstance(p, (list, tuple)) or len(p) != 2 or not all(_finite(v) for v in p):
        raise ValueError("meter at must be [x, y] with finite coordinates")
    label = d.get("label")
    if label is not None and not isinstance(label, str):
        raise ValueError("meter label must be text")
    side = d.get("side")
    if side is not None and side not in SIDES:
        raise ValueError(f"meter side must be one of {SIDES}")
    out = d.get("out")
    if out is not None and out not in OUTS:
        raise ValueError(f"meter out must be one of {OUTS}")
    if kind == "pcc" and out not in (None, "none"):
        raise ValueError("a PCC bar has no out arrow; leave out unset")
    if kind == "voltage" and out == "none":
        raise ValueError("a voltage tap always has an out arrow; give up/down/left/right or leave it unset")
    length = d.get("length", ARROW_LENGTH)
    if not _finite(length) or not LENGTH_RANGE[0] <= length <= LENGTH_RANGE[1]:
        raise ValueError(f"meter length must be {LENGTH_RANGE[0]:g} to {LENGTH_RANGE[1]:g} cm")
    color = d.get("color", "black")
    if not valid_ink(color):
        raise ValueError("meter color must be an ink name or #rrggbb")
    size = d.get("size")
    if size is not None and (not _finite(size) or not FONT_RANGE[0] <= size <= FONT_RANGE[1]):
        raise ValueError(f"meter size must be {FONT_RANGE[0]:g} to {FONT_RANGE[1]:g} pt")
    return {"kind": kind, "at": (float(p[0]), float(p[1])), "label": label or None,
            "side": side, "out": None if out == "none" else out, "length": float(length),
            "color": color, "size": size}


def meters(layout) -> list[dict | None]:
    """Parsed entries; None keeps the index of an invalid one stable."""
    raw = layout.extra.get("meters", [])
    if not isinstance(raw, list):
        return []
    out = []
    for d in raw:
        try:
            out.append(parse(d))
        except (ValueError, TypeError):
            out.append(None)
    return out


def problems(layout):
    raw = layout.extra.get("meters", [])
    if not isinstance(raw, list):
        yield "meters must be a list"
        return
    for i, d in enumerate(raw):
        try:
            parse(d)
        except (ValueError, TypeError) as exc:
            yield f"meters[{i}]: {exc}"


def wire_axis(layout, at, s: Scale) -> tuple[str | None, str]:
    """("h" or "v", "") when ``at`` lies inside a straight run of wire;
    (None, reason) when it is off every wire, on a corner or end, or on a
    junction where a third wire leaves."""
    x, y = scaled(at, s)
    tol = 1e-4
    reach: set[str] = set()
    for w in layout.wires:
        pts = [scaled(p, s) for p in w]
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            if abs(y0 - y1) < tol and abs(y - y0) < tol and min(x0, x1) - tol <= x <= max(x0, x1) + tol:
                if min(x0, x1) < x - tol:
                    reach.add("left")
                if max(x0, x1) > x + tol:
                    reach.add("right")
            elif abs(x0 - x1) < tol and abs(x - x0) < tol and min(y0, y1) - tol <= y <= max(y0, y1) + tol:
                if min(y0, y1) < y - tol:
                    reach.add("down")
                if max(y0, y1) > y + tol:
                    reach.add("up")
    if not reach:
        return None, "is not on a wire"
    if reach == {"left", "right"}:
        return "h", ""
    if reach == {"up", "down"}:
        return "v", ""
    if len(reach) >= 3:
        return None, "sits where wires branch or cross; move it along one wire, away from that point"
    return None, "sits on a wire corner or end; move it into a straight run of wire"


RING_CLEAR = 0.04   # cm between a sensor ring and a wire corner, end or junction dot on its run


def crowded(layout, m: dict, axis: str, s: Scale) -> str | None:
    """Why a sensor ring would cover a corner, an end or a junction dot of its own run."""
    if m["kind"] != "current":
        return None
    x, y = scaled(m["at"], s)
    k = 0 if axis == "h" else 1
    reach = RING_R + RING_CLEAR
    for w in layout.wires:
        for p in (scaled(q, s) for q in w):
            along, across = abs(p[k] - (x, y)[k]), abs(p[1 - k] - (x, y)[1 - k])
            if across < 1e-4 and 1e-4 < along < reach:
                return (f"is {along:.2f} cm from a wire corner, end or junction; the ring would cover it, "
                        f"keep at least {reach:.2f} cm")
    return None


def resolved(m: dict, axis: str) -> dict:
    """Defaults that depend on the wire: the label side and a tap's out."""
    side = m["side"] or ("above" if axis == "h" else "right")
    out = m["out"]
    if m["kind"] == "voltage" and out is None:
        out = OPPOSITE[SIDE_DIR[side]]
        if (axis == "h") == (out in ("left", "right")):     # label along the wire
            out = "down" if axis == "h" else "left"
    return {**m, "side": side, "out": out}


def out_problem(m: dict, axis: str) -> str | None:
    if m["out"] and (axis == "h") == (m["out"] in ("left", "right")):
        return f"out {m['out']} runs along the wire; give a direction across it"
    return None


@dataclass
class Shape:
    """A mark in printed cm: ``lines`` (p, q, width factor), ``circles``
    (centre, radius, filled), the ``arrow`` (tail, tip), the ``bodies``
    checked like symbols (the ring or bar; the arrow is checked as a line)
    and the label box."""
    lines: list = field(default_factory=list)
    circles: list = field(default_factory=list)
    arrow: tuple | None = None
    bodies: list = field(default_factory=list)
    label: Box | None = None
    font_pt: float = 8.0


def extent(sh: Shape, label: bool = False) -> Box:
    """Box around the mark's strokes (and its label when asked)."""
    boxes = list(sh.bodies) + ([_seg_box(*sh.arrow, ARROW_HALF)] if sh.arrow else [])
    if label and sh.label is not None:
        boxes.append(sh.label)
    return Box(min(b.x0 for b in boxes), min(b.y0 for b in boxes),
               max(b.x1 for b in boxes), max(b.y1 for b in boxes))


def _seg_box(p, q, half: float) -> Box:
    return Box(min(p[0], q[0]) - half, min(p[1], q[1]) - half,
               max(p[0], q[0]) + half, max(p[1], q[1]) + half)


def shape(m: dict, axis: str, s: Scale, prof: Profile) -> Shape:
    """Geometry of a mark whose ``side`` / ``out`` are already resolved."""
    c = scaled(m["at"], s)
    u = (1.0, 0.0) if axis == "h" else (0.0, 1.0)
    across = (0.0, 1.0) if axis == "h" else (1.0, 0.0)
    out = DIRS[m["out"]] if m["out"] else None

    def at(k_u: float = 0.0, k_n: float = 0.0, n=out):
        n = n or (0.0, 0.0)
        return (c[0] + u[0] * k_u + n[0] * k_n, c[1] + u[1] * k_u + n[1] * k_n)

    sh = Shape()
    if m["kind"] == "current":
        sh.circles = [(c, RING_R, False), (c, DOT_R, True)]
        sh.bodies.append(centred(*c, 2 * RING_R, 2 * RING_R))
        if out:
            sh.arrow = (at(k_n=RING_R), at(k_n=RING_R + m["length"]))
    elif m["kind"] == "voltage":
        sh.lines = [(at(-TAP_HALF, TAP_GAP), at(TAP_HALF, TAP_GAP), 1.0)]
        sh.bodies.append(_seg_box(sh.lines[0][0], sh.lines[0][1], ARROW_HALF / 2))
        sh.arrow = (at(k_n=TAP_GAP), at(k_n=TAP_GAP + m["length"]))
    else:
        p = (c[0] - across[0] * PCC_HALF, c[1] - across[1] * PCC_HALF)
        q = (c[0] + across[0] * PCC_HALF, c[1] + across[1] * PCC_HALF)
        sh.lines = [(p, q, PCC_WEIGHT)]
        sh.bodies.append(_seg_box(p, q, PCC_WEIGHT * prof.line_pt * 2.54 / 72.27 / 2))
    if m["label"]:
        sh.font_pt = font_of(m["size"], prof)
        w, h = text_size(m["label"], sh.font_pt)
        ext = extent(sh)
        side = m["side"]
        if side == "above":
            sh.label = centred(c[0], ext.y1 + LABEL_GAP + h / 2, w, h)
        elif side == "below":
            sh.label = centred(c[0], ext.y0 - LABEL_GAP - h / 2, w, h)
        elif side == "left":
            sh.label = centred(ext.x0 - LABEL_GAP - w / 2, c[1], w, h)
        else:
            sh.label = centred(ext.x1 + LABEL_GAP + w / 2, c[1], w, h)
    return sh


def placed(layout, s: Scale, prof: Profile) -> list[tuple[int, dict, str, Shape] | None]:
    """(index, resolved entry, wire axis, shape) for every entry that parses
    and sits inside a straight wire run with an out across it; None
    otherwise, so indices stay stable."""
    out = []
    for i, m in enumerate(meters(layout)):
        if m is None:
            out.append(None)
            continue
        axis, _ = wire_axis(layout, m["at"], s)
        if axis is None:
            out.append(None)
            continue
        m = resolved(m, axis)
        if out_problem(m, axis):
            out.append(None)
            continue
        out.append((i, m, axis, shape(m, axis, s, prof)))
    return out


def tikz(m: dict, sh: Shape, s: Scale, prof: Profile, ink: str, label_text: str) -> str:
    """CircuitikZ for one placed mark; ``ink`` is a TikZ colour."""
    from .emit import _n, _p
    from .regions import LINE_HEAD
    lines = []
    for p, q, weight in sh.lines:
        lines.append(rf"\draw[color={ink}, line width={_n(prof.line_pt * weight)}pt] "
                     rf"{_p(unscaled(p, s))} -- {_p(unscaled(q, s))};")
    for centre, r, filled in sh.circles:
        cmd = rf"\fill[color={ink}]" if filled else rf"\draw[color={ink}]"
        lines.append(rf"{cmd} {_p(unscaled(centre, s))} circle[radius={_n(r)}cm];")
    if sh.arrow:
        tip = rf"{{Stealth[length={_n(LINE_HEAD)}cm]}}"
        lines.append(rf"\draw[-{tip}, color={ink}, line cap=round] "
                     rf"{_p(unscaled(sh.arrow[0], s))} -- {_p(unscaled(sh.arrow[1], s))};")
    if sh.label is not None:
        from .emit import sized
        b = sh.label
        text = sized(label_text, sh.font_pt) if m["size"] else label_text
        lines.append(rf"\node[inner sep=0pt, color={ink}] at "
                     rf"{_p(unscaled(((b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2), s))} {{{text}}};")
    return "\n".join(lines) + "\n"
