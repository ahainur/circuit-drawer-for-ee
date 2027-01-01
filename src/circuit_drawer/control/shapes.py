"""Shaped blocks: the logic gates as IEEE papers draw them (the distinctive shapes of ANSI/IEEE
Std 91: AND, OR, NOT) and the multiplexer trapezoid that a two-way select is drawn as.

A shaped block is an ordinary ``block`` to the layout, the router and the checker: its box and the
ports on the box sides are unchanged, so a figure keeps its layout when a box becomes a gate.  Only
the drawing differs: the outline fills the box, its output (logical side ``e``) at the tip, and a
line that ends at a port the outline does not reach (an OR gate's curved back, the slanted bottom
of the trapezoid) runs on to the outline (``meet``), as an input lead of a gate symbol does.
"""
from __future__ import annotations

import math

SHAPES = ("and", "or", "not", "mux")
K = 0.5523            # control-point fraction of a quarter ellipse drawn as one cubic Bézier
AND_FRONT = 0.6       # an AND gate's rounded front: at most this fraction of its length (else half its height)
OR_BACK = 0.16        # depth of an OR gate's curved back, as a fraction of its length
BUBBLE = 0.1          # an inverter's bubble radius, as a fraction of its height
MUX_INSET = 0.25      # a multiplexer's narrow side is this fraction of its height shorter at each end
SAMPLES = 16          # straight pieces per curve for hit tests and the editor preview
_SIDE = {"w": (-1.0, 0.0), "e": (1.0, 0.0), "n": (0.0, 1.0), "s": (0.0, -1.0)}


def _frame(b):
    """(centre, output direction, its normal, length along the output, height across it)."""
    d = _SIDE[b.port_side("e")]
    w, h = b.size
    return b.at, d, (-d[1], d[0]), (w if d[0] else h), (h if d[0] else w)


def _local(shape: str, length: float, height: float) -> tuple[list, list]:
    """The outline in the gate's own frame (u along the output, v across it, centre at 0):
    ([("M", p) | ("L", p) | ("C", c1, c2, p)], [(centre, radius) of each bubble])."""
    u0, u1, h = -length / 2, length / 2, height / 2
    if shape == "and":
        rx = min(h, AND_FRONT * length)
        um = u1 - rx
        return [("M", (u0, -h)), ("L", (u0, h)), ("L", (um, h)),
                ("C", (um + K * rx, h), (u1, K * h), (u1, 0.0)),
                ("C", (u1, -K * h), (um + K * rx, -h), (um, -h)), ("L", (u0, -h))], []
    if shape == "or":
        a = 4 / 3 * OR_BACK * length     # the back's control points: its middle lies OR_BACK * length in
        return [("M", (u0, h)), ("C", (u0 + 0.5 * length, h), (u1 - 0.22 * length, 0.62 * h), (u1, 0.0)),
                ("C", (u1 - 0.22 * length, -0.62 * h), (u0 + 0.5 * length, -h), (u0, -h)),
                ("C", (u0 + a, -h / 3), (u0 + a, h / 3), (u0, h))], []
    if shape == "not":
        r = BUBBLE * height
        tip = u1 - 2 * r
        return [("M", (u0, -h)), ("L", (u0, h)), ("L", (tip, 0.0)), ("L", (u0, -h))], [((u1 - r, 0.0), r)]
    if shape == "mux":
        t = MUX_INSET * height
        return [("M", (u0, -h)), ("L", (u0, h)), ("L", (u1, h - t)), ("L", (u1, -h + t)), ("L", (u0, -h))], []
    raise ValueError(shape)


def outline(b) -> tuple[list, list]:
    """The block's outline in layout units: (path segments, bubbles), as ``_local``."""
    (cx, cy), d, n, length, height = _frame(b)

    def world(p):
        return (cx + p[0] * d[0] + p[1] * n[0], cy + p[0] * d[1] + p[1] * n[1])
    path, bubbles = _local(b.shape, length, height)
    return ([(seg[0], *map(world, seg[1:])) for seg in path], [(world(c), r) for c, r in bubbles])


def _bezier(p0, c1, c2, p1, t):
    s = 1 - t
    return tuple(s ** 3 * a + 3 * s * s * t * b + 3 * s * t * t * c + t ** 3 * e for a, b, c, e in zip(p0, c1, c2, p1))


def polygons(b) -> list[list[tuple[float, float]]]:
    """The outline and each bubble as closed polylines (layout units)."""
    path, bubbles = outline(b)
    pts: list = []
    for seg in path:
        if seg[0] in ("M", "L"):
            pts.append(seg[1])
        else:
            p0 = pts[-1]
            pts += [_bezier(p0, seg[1], seg[2], seg[3], k / SAMPLES) for k in range(1, SAMPLES + 1)]
    rings = [[(c[0] + r * math.cos(2 * math.pi * k / (2 * SAMPLES)), c[1] + r * math.sin(2 * math.pi * k / (2 * SAMPLES)))
              for k in range(2 * SAMPLES + 1)] for c, r in bubbles]
    return [pts, *rings]


def meet(b, end, toward):
    """Where a line whose last piece runs from ``toward`` to ``end`` (a port on the box) meets the
    outline when carried on into the box; ``end`` itself when the outline is already there."""
    dx, dy = end[0] - toward[0], end[1] - toward[1]
    length = math.hypot(dx, dy)
    if length < 1e-12:
        return end
    ux, uy = dx / length, dy / length
    reach = math.hypot(*b.size)
    best = None
    for poly in polygons(b):
        for (ax, ay), (bx, by) in zip(poly, poly[1:]):
            ex, ey = bx - ax, by - ay
            den = ux * ey - uy * ex
            if abs(den) < 1e-12:
                continue
            # end + t u = a + s e
            wx, wy = ax - end[0], ay - end[1]
            t = (wx * ey - wy * ex) / den
            s = (wx * uy - wy * ux) / den
            if -1e-9 <= s <= 1 + 1e-9 and -1e-9 <= t <= reach and (best is None or t < best):
                best = t
    if best is None or best < 1e-9:
        return end
    return (end[0] + ux * best, end[1] + uy * best)


def _n(v: float) -> str:
    return f"{v:.4f}".rstrip("0").rstrip(".") if abs(v) > 1e-9 else "0"


def tikz(b, dx: float = 0.0, dy: float = 0.0) -> tuple[str, list[str]]:
    """The outline as a TikZ path (layout units, shifted by dx, dy) and each bubble as a circle."""
    path, bubbles = outline(b)

    def p(q):
        return f"({_n(q[0] + dx)},{_n(q[1] + dy)})"
    out = []
    for seg in path:
        if seg[0] == "M":
            out.append(p(seg[1]))
        elif seg[0] == "L":
            out.append(f"-- {p(seg[1])}")
        else:
            out.append(f".. controls {p(seg[1])} and {p(seg[2])} .. {p(seg[3])}")
    return " ".join(out) + " -- cycle", [f"{p(c)} circle ({_n(r)})" for c, r in bubbles]


def preview(b) -> dict:
    """The outline for the editor: each polyline as fractions of the box (0 at its low x / y)."""
    x0, y0, x1, y1 = b.rect()
    w, h = x1 - x0, y1 - y0
    return {"name": b.shape, "polys": [[[round((x - x0) / w, 4), round((y - y0) / h, 4)] for x, y in poly]
                                       for poly in polygons(b)]}
