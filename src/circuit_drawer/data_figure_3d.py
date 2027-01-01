"""Data figures in space: a reading over two quantities (``surface``) and traces behind each other (``waterfall``).

One parallel projection serves both: a point of the unit box goes to the paper by three fixed directions, so equal
steps along an axis stay equal on paper and can be read against its ticks.  Hidden parts are hidden by drawing from
the back to the front; TeX only fills polygons, and the installer needs no plotting package.

A surface is drawn between computed points only.  A cell of the grid with a missing corner keeps the triangle of the
other three, a cell with two missing corners stays open, and every missing point is marked on the floor.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import math
from pathlib import Path

from . import chart_draw as cd
from . import chart_look
from .chart_draw import ChartError
from .chart_look import mixed
from .data_figure_curves import conversion, default_label, in_order, points, unit_of
from .data_table import ABSENT, MISSING, UNCONFIRMED, Table, distinct, same, stretch

MAX_GRID = 2500                 # points of a surface: 50 by 50 prints below 2 mm a cell, and TeX stays under half a minute
LEAST_FILLED = .5               # share of the grid that must have been run; scattered samples are no surface
LEVELS = 48                     # steps of the colour scale: neighbours are not told apart on paper
SEAM_PT = .15                   # every patch is edged in its own colour, or viewers show hairlines between patches
SIGN = .8                       # an open sign in space against one in the plane
LONE_CM = .05                   # a point no cell of the surface holds
MAX_HEIGHT_CM = 8.5
WIDEST = {"surface": 1.5, "waterfall": 1.8}     # x over y of a box drawn out to fill a wide column
LABEL_CM = .09                  # axis number to its edge
TITLE_ASIDE_CM = .3             # a level title beside a number this near reads as one phrase with it
LEVEL_TITLE = 24                # an axis that rises less than this (degrees) has its title level, below the numbers
TITLE_CM = .09                  # axis title to the numbers
SUBSCRIPT_CM = .1               # what a subscript of a turned title reaches beyond its line's em
CORNER_EM = .75                 # clear space between the numbers of two axes where these meet
CAP_EM = .72                    # height of digits and capitals over the type size
BAR_GAP_CM, BAR_SHARE = .3, .94


# ---------------------------------------------------------------- projection
@dataclass
class Box:
    """The unit box on paper (cm).  ``toward`` is how much further from the eye a step along x and y goes."""
    ex: tuple[float, float]
    ey: tuple[float, float]
    ez: tuple[float, float]
    toward: tuple[float, float]

    def at(self, x: float, y: float, z: float) -> tuple[float, float]:
        return (x * self.ex[0] + y * self.ey[0] + z * self.ez[0], x * self.ex[1] + y * self.ey[1] + z * self.ez[1])

    @property
    def front(self) -> tuple[int, int]:
        """The corner of the floor nearest the eye: its two edges carry the axes, the opposite sides are the walls."""
        return (0 if self.toward[0] > 0 else 1, 0 if self.toward[1] > 0 else 1)

    @property
    def upright(self) -> tuple[int, int]:
        """The floor corner under the leftmost upright edge, which carries the value axis."""
        fx, fy = self.front
        return min(((fx, 1 - fy), (1 - fx, fy)), key=lambda c: self.at(*c, 0)[0])


def look(view: dict, sizes, scale: float) -> Box:
    a, e = math.radians(view["azimuth"]), math.radians(view["elevation"])
    x, y, z = (scale * s for s in sizes)
    return Box((x * math.cos(a), x * math.sin(a) * math.sin(e)), (-y * math.sin(a), y * math.cos(a) * math.sin(e)),
               (0., z * math.cos(e)), (x * math.sin(a), y * math.cos(a)))


# ---------------------------------------------------------------- the frame: axes, numbers and titles around the box
def _beside(w: float, h: float, nx: float, ny: float) -> tuple[float, float]:
    """From the end of a tick to the middle of its number: below a level axis the number is centred, on a slanted one it
    moves out sideways, so that the numbers of the two floor axes part where these meet."""
    return math.copysign(min(1., 3 * abs(nx)) * w / 2, nx), math.copysign(min(1., 3 * abs(ny)) * h / 2, ny)


def _edge(box: Box, scale: cd.Scale, title: str, along: str, pt: float) -> dict:
    """An axis on a floor edge: ticks and numbers outward from the box, the title along the edge beyond them."""
    fx, fy = box.front
    place = (lambda t: box.at(t, fy, 0)) if along == "x" else (lambda t: box.at(fx, t, 0))
    a, b, middle = place(0), place(1), box.at(.5, .5, 0)
    dx, dy = b[0] - a[0], b[1] - a[1]
    long = math.hypot(dx, dy)
    nx, ny = dy / long, -dx / long
    if (a[0] + dx / 2 - middle[0]) * nx + (a[1] + dy / 2 - middle[1]) * ny < 0:
        nx, ny = -nx, -ny
    high = CAP_EM * pt * cd.PT_CM
    marks, reach = [], 0.
    for t, text in zip(scale.ticks, scale.labels):
        x, y = place(scale.at(t))
        w = cd.label_width(text, pt)
        sx, sy = _beside(w, high, nx, ny)
        cx, cy = nx * LABEL_CM + sx, ny * LABEL_CM + sy
        marks.append({"text": text, "at": (x + cx, y + cy), "size": (w, high)})
        reach = max(reach, cx * nx + cy * ny + abs(nx) * w / 2 + abs(ny) * high / 2)
    turn = math.degrees(math.atan2(dy, dx))
    turn -= 180 * round(turn / 180)                       # read from the left or from below, never upside down
    line = pt * cd.PT_CM
    text = title + (rf" (×10^{{{scale.power}}})" if scale.power else "")
    wide = cd.width_cm(text, pt)
    middle = (a[0] + dx / 2, a[1] + dy / 2)
    if abs(turn) <= LEVEL_TITLE and ny < 0:
        # level, below the numbers it spans; towards the higher end of the axis there is more room under them
        def under(shift):
            x = middle[0] + shift
            over = [m["at"][1] - m["size"][1] / 2 for m in marks if abs(m["at"][0] - x) < (m["size"][0] + wide) / 2 + TITLE_ASIDE_CM]
            return x, min([*over, min(a[1], b[1])] if not over else over) - TITLE_CM - line / 2
        way = 1 if turn > 0 else -1
        spots = [under(way * long * k / 40) for k in range(9)]
        x, y = max(spots, key=lambda p: p[1] - .25 * abs(p[0] - middle[0]))
        return {"along": along, "line": (a, b), "marks": marks, "title": {"text": text, "turn": 0., "size": (wide, line), "at": (x, y)}, "long": long}
    off = reach + TITLE_CM + line / 2
    return {"along": along, "line": (a, b), "marks": marks, "title": {"text": text, "turn": turn, "size": (wide, line),
            "at": (middle[0] + nx * off, middle[1] + ny * off)}, "long": long}


def _upright(box: Box, scale: cd.Scale, title: str, pt: float) -> dict:
    corner = box.upright
    a, b = box.at(*corner, 0), box.at(*corner, 1)
    high = CAP_EM * pt * cd.PT_CM
    marks = []
    for t, text in zip(scale.ticks, scale.labels):
        x, y = box.at(*corner, scale.at(t))
        w = cd.label_width(text, pt)
        marks.append({"text": text, "at": (x - LABEL_CM - w / 2, y), "size": (w, high)})
    line = pt * cd.PT_CM
    text = title + (rf" (×10^{{{scale.power}}})" if scale.power else "")
    lines = cd.wrap(text, max((b[1] - a[1]) * 1.25, b[1] - a[1] + .9), pt, 3)
    wide = max(m["size"][0] for m in marks)
    thick = line * (1 + (len(lines) - 1) * cd.TEXT_LINE)
    return {"along": "z", "line": (a, b), "marks": marks, "long": b[1] - a[1],
            "title": {"lines": lines, "turn": 90, "size": (max(cd.width_cm(t, pt) for t in lines), thick),
                      "at": (a[0] - LABEL_CM - wide - TITLE_CM - SUBSCRIPT_CM - thick / 2, (a[1] + b[1]) / 2)}}


def _bounds(points) -> tuple[float, float, float, float]:
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def _corners(item: dict) -> list[tuple[float, float]]:
    (x, y), (w, h) = item["at"], item["size"]
    t = math.radians(item.get("turn", 0))
    return [(x + a * w / 2 * math.cos(t) - b * h / 2 * math.sin(t), y + a * w / 2 * math.sin(t) + b * h / 2 * math.cos(t))
            for a in (-1, 1) for b in (-1, 1)]


def _part(a: list[dict], b: list[dict], pt: float) -> None:
    """Numbers of the two floor axes that meet at the front corner: a clear space between them, or 600 and 40 read as one."""
    p, q = min(((m, n) for m in a for n in b), key=lambda two: math.dist(two[0]["at"], two[1]["at"]), default=(None, None))
    if p is None or abs(p["at"][1] - q["at"][1]) > (p["size"][1] + q["size"][1]) / 2 + .02:
        return
    side = 1 if p["at"][0] <= q["at"][0] else -1
    short = CORNER_EM * pt * cd.PT_CM + (p["size"][0] + q["size"][0]) / 2 - side * (q["at"][0] - p["at"][0])
    if short > 0:
        for m, way in ((p, -side), (q, side)):
            m["at"] = (m["at"][0] + way * short / 2, m["at"][1])


def _below(floor: list[dict], upright: list[dict]) -> None:
    """The first number of a floor axis can start where the upright one's lowest stands: it goes down until it is clear."""
    for m in floor:
        for n in upright:
            across = (m["size"][0] + n["size"][0]) / 2 + .04 - abs(m["at"][0] - n["at"][0])
            down = (m["size"][1] + n["size"][1]) / 2 + .04 - (n["at"][1] - m["at"][1])
            if across > 0 and 0 < down < m["size"][1] + n["size"][1]:
                m["at"] = (m["at"][0], m["at"][1] - down)


def _crowded(marks: list[dict]) -> bool:
    """Whether neighbouring numbers of an axis touch."""
    boxes = [_bounds(_corners(m)) for m in marks]
    return any(a[0] < b[2] + .06 and b[0] < a[2] + .06 and a[1] < b[3] + .02 and b[1] < a[3] + .02 for a, b in zip(boxes, boxes[1:]))


def frame(kind: str, figure: dict, scales, titles, prof, bar: dict | None, heading_cm: float, style: dict) -> dict:
    """Box, axes and colour bar, as large as the column allows.

    ``scales`` makes the three axes for a number of ticks: numbers that crowd on a slanted edge are asked for again with
    fewer."""
    pt, room = prof.font_pt, prof.width_cm - .05
    own, space = chart_look.view(style["space"], kind), style["space"]
    view = {k: figure.get("view", {}).get(k, own[k]) for k in ("azimuth", "elevation")}
    sizes, stretch = tuple(figure.get("aspect", (1., own["depth"], own["height"]))), "aspect" not in figure and space["depth"] is None
    bar_cm = space["bar_mm"] / 10

    def lay(scale_cm: float, counts) -> dict:
        box = look(view, sizes, scale_cm)
        sx, sy, sz = scales(counts)
        parts = [_edge(box, sx, titles[0], "x", pt), _edge(box, sy, titles[1], "y", pt), _upright(box, sz, titles[2], pt)]
        _part(parts[0]["marks"], parts[1]["marks"], pt)
        for part in parts[:2]:
            _below(part["marks"], parts[2]["marks"])
        ends = [box.at(x, y, z) for x in (0, 1) for y in (0, 1) for z in (0, 1)]
        ends += [c for p in parts for m in (*p["marks"], p["title"]) for c in _corners(m)]
        x0, y0, x1, y1 = _bounds(ends)
        out = {"box": box, "scales": (sx, sy, sz), "axes": parts}
        if bar:
            low, high = (pick(p[1] for p in ends[:8]) for pick in (min, max))
            tall = max(1.6, (high - low) * BAR_SHARE)
            foot = high - tall
            left = x1 + BAR_GAP_CM
            x1 = left + bar_cm + LABEL_CM + max(cd.label_width(t, pt) for t in bar["scale"].labels) + .02
            out["bar"] = {"at": (left, foot), "tall": tall}
            marks = [foot + tall * bar["scale"].at(t) for t in bar["scale"].ticks]
            y0, y1 = min(y0, foot, min(marks) - pt * cd.PT_CM / 2), max(y1, max(marks) + pt * cd.PT_CM / 2)
            if bar["title"]:
                lines = cd.wrap(bar["title"] + (rf" (×10^{{{bar['scale'].power}}})" if bar["scale"].power else ""), tall * 1.3, pt, 3)
                thick = pt * cd.PT_CM * (1 + (len(lines) - 1) * cd.TEXT_LINE)
                out["bar"] |= {"lines": lines, "title_x": x1 + TITLE_CM + thick / 2}
                x1 += TITLE_CM + thick + SUBSCRIPT_CM
        out |= {"bounds": (x0, y0, x1, y1), "view": view}
        return out

    def fitted(counts) -> dict:
        low, high = .5, 30.
        for _ in range(40):
            middle = (low + high) / 2
            try:
                x0, y0, x1, y1 = lay(middle, counts)["bounds"]
                fits = x1 - x0 <= room and y1 - y0 + heading_cm <= MAX_HEIGHT_CM
            except ChartError:                    # a title longer than a small box allows: larger
                fits = True
            low, high = (middle, high) if fits else (low, middle)
        return lay(low, counts)

    def filled(counts) -> dict:
        """As wide as the column: a box that only its height holds back is drawn out along x."""
        nonlocal sizes
        out = fitted(counts)
        while stretch and sizes[0] < WIDEST[kind] * sizes[1] and out["bounds"][2] - out["bounds"][0] < .95 * room:
            sizes = (sizes[0] * 1.12, *sizes[1:])
            out = fitted(counts)
        return out

    counts = [5, 5, 5] if room < 12 else [7, 7, 6]
    for _ in range(9):
        out = filled(tuple(counts))
        tight = [k for k, part in enumerate(out["axes"]) if _crowded(part["marks"])]
        if not tight or all(counts[k] <= 2 for k in tight):
            break
        for k in tight:
            counts[k] = max(2, counts[k] - 1)
    if min(math.hypot(*out["box"].ex), math.hypot(*out["box"].ey)) < .8:
        raise ChartError("坐标轴标题和刻度占满了栏宽，盒子画不下：缩短 label，或用双栏 profile=ieee-double")
    if tight:
        name = "、".join(("横轴", "纵深轴", "竖轴")[k] for k in tight)
        raise ChartError(f"{name}的刻度数字在这个视角下挤在一起：减少 ticks，换 view.azimuth，或用双栏")
    return out


def frame_tex(f: dict, style: dict) -> list[str]:
    """Walls, floor, their grid and the edges behind the data; the edges in front and the words come last (axes_tex)."""
    box, (sx, sy, sz), look = f["box"], f["scales"], style["plot"]
    fx, fy = box.front
    bx, by = 1 - fx, 1 - fy
    line = lambda *ps: cd.polyline([box.at(*p) for p in ps])
    out = [cd.color(name, look[key]) for name, key in (("plot", "ground"), ("frame", "ink"), ("tick", "tick_color"), ("limit", "limit_color"),
                                                       ("open", "open_color"), ("grid", "grid_color")) if look[key]]
    out.append(cd.color("rear", style["space"]["rear_color"]))
    for ring in (((0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)), ((bx, 0, 0), (bx, 1, 0), (bx, 1, 1), (bx, 0, 1)), ((0, by, 0), (1, by, 0), (1, by, 1), (0, by, 1))):
        out.append(rf"\fill[plot] {line(*ring)} -- cycle;")
    inner = lambda s: [v for v in map(s.at, s.ticks) if 1e-6 < v < 1 - 1e-6]
    paths = [((x, fy, 0), (x, by, 0), (x, by, 1)) for x in inner(sx)] + [((fx, y, 0), (bx, y, 0), (bx, y, 1)) for y in inner(sy)]
    paths += [((fx, by, z), (bx, by, z), (bx, fy, z)) for z in inner(sz)]
    if look["grid_color"]:
        out += [rf"\draw[draw=grid,line width={look['grid_pt']:g}pt{cd.DASH[look['grid_dash']]},line join=round] {line(*p)};" for p in paths]
    if look["tick_mm"]:
        out += [rf"\draw[draw=tick,line width={look['tick_pt']:g}pt] {cd.polyline(end)};" for p in paths for end in _ticks([box.at(*q) for q in p], look["tick_mm"] / 10)]
    out.append(rf"\draw[draw=rear,line width={look['tick_pt']:g}pt] {line((bx, by, 0), (bx, by, 1))} {line((fx, by, 0), (bx, by, 0), (bx, fy, 0))};")
    out.append(rf"\draw[draw=frame,line width={look['axis_pt']:g}pt,line join=round] {line((fx, by, 0), (fx, by, 1), (bx, by, 1), (bx, fy, 1), (bx, fy, 0))};")
    return out


def _ticks(path, reach: float) -> list[tuple]:
    """Short strokes along a grid line from both its ends and from its corner, both ways."""
    out = []
    for a, b in zip(path, path[1:]):
        long = math.dist(a, b)
        t = min(reach / long, .5) if long else 0.
        inward = lambda p, q: (p, (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t))
        out += [inward(a, b), inward(b, a)]
    return out


def axes_tex(f: dict, pt: float, plot: dict) -> list[str]:
    box = f["box"]
    fx, fy = box.front
    line = lambda *ps: cd.polyline([box.at(*p) for p in ps])
    out = [rf"\draw[draw=frame,line width={plot['axis_pt']:g}pt,line join=round,line cap=round] {line((1 - fx, fy, 0), (fx, fy, 0), (fx, 1 - fy, 0))};"]
    for part in f["axes"]:
        out += [rf"\node[inner sep=0pt] at ({m['at'][0]:.4f},{m['at'][1]:.4f}) {{{m['text']}}};" for m in part["marks"]]
        out += _title_tex(part["title"], pt)
    return out


def _title_tex(title: dict, pt: float) -> list[str]:
    lines = title.get("lines") or [title["text"]]
    (x, y), turn, pitch = title["at"], title["turn"], pt * cd.PT_CM * cd.TEXT_LINE
    t = math.radians(turn)
    out = []
    for k, line in enumerate(lines):
        down = (k - (len(lines) - 1) / 2) * pitch
        out.append(rf"\node[rotate={turn:.3f},inner sep=0pt] at ({x + down * math.sin(t):.4f},{y - down * math.cos(t):.4f}) {{\strut {cd.rich(line)[0]}}};")
    return out


# ---------------------------------------------------------------- colour
def ramp(stops, t: float) -> str:
    """The colour a share ``t`` of the way along a row of colours."""
    at = min(max(t, 0.), 1.) * (len(stops) - 1)
    k = min(int(at), len(stops) - 2)
    a, b = (tuple(int(stops[k + i][j:j + 2], 16) for j in (1, 3, 5)) for i in (0, 1))
    return "#" + "".join(f"{round(p + (q - p) * (at - k)):02x}" for p, q in zip(a, b))


def _bar_tex(f: dict, bar: dict, pt: float, style: dict) -> list[str]:
    (x, y), tall, scale = f["bar"]["at"], f["bar"]["tall"], bar["scale"]
    look, wide = style["plot"], style["space"]["bar_mm"] / 10
    out = []
    for k in range(LEVELS):
        a, b = y + tall * k / LEVELS, y + tall * (k + 1) / LEVELS
        out.append(rf"\fill[c{k}] ({x:.4f},{a:.4f}) rectangle ({x + wide:.4f},{min(b + .02, y + tall):.4f});")
    out.append(rf"\draw[draw=frame,line width={look['axis_pt']:g}pt] ({x:.4f},{y:.4f}) rectangle ({x + wide:.4f},{y + tall:.4f});")
    for t, text in zip(scale.ticks, scale.labels):
        at = y + tall * scale.at(t)
        out.append(rf"\draw[draw=tick,line width={look['tick_pt']:g}pt] ({x:.4f},{at:.4f}) -- ({x + wide:.4f},{at:.4f});")
        out.append(rf"\node[anchor=west,inner sep=0pt] at ({x + wide + LABEL_CM:.4f},{at:.4f}) {{{text}}};")
    if "lines" in f["bar"]:
        out += _title_tex({"lines": f["bar"]["lines"], "at": (f["bar"]["title_x"], y + tall / 2), "turn": 90}, pt)
    return out


# ---------------------------------------------------------------- what stands in the box: a limit and a name

def strips(figure: dict, sx: cd.Scale, sz: cd.Scale, toward: float) -> list[dict]:
    """The box cut along x where a stepped limit changes, from the far end to the near one: [{low, high, limit}] in shares."""
    steps = sorted(figure.get("limit", {}).get("steps", ()))
    if any(a[1] > b[0] + 1e-12 for a, b in zip(steps, steps[1:])):
        raise ChartError("limit.steps 的几段在横轴上重叠")
    out, at = [], 0.
    for x0, x1, value in steps:
        a, b = (min(max(sx.at(x), 0.), 1.) for x in (x0, x1))
        if b - a < 1e-9:
            continue
        if not sz.holds(value):
            raise ChartError(f"限值 {value:g} 在竖轴的 range {sz.low:g}～{sz.high:g} 之外：放宽 range")
        if a > at + 1e-9:
            out.append({"low": at, "high": a, "limit": None})
        out.append({"low": a, "high": b, "limit": sz.at(value)})
        at = b
    if steps and not out:
        raise ChartError("limit.steps 全在横轴范围之外")
    if at < 1 - 1e-9:
        out.append({"low": at, "high": 1., "limit": None})
    return out[::-1] if toward > 0 else out


def sheet_tex(box: Box, cut: list[dict], number: int, profiles, style: dict) -> tuple[list[str], list[str]]:
    """(the limit over one strip, the riser between it and the strip in front of it).  What stands above the limit is
    painted between the two.  ``profiles``: the depths at which the steps are drawn as a line as well."""
    here, ahead = cut[number], cut[number + 1] if number + 1 < len(cut) else None
    fy = box.front[1]
    quad = lambda opacity, *ps: rf"\fill[sheet,opacity={opacity:g}] {cd.polyline([box.at(*p) for p in ps])} -- cycle;"
    draw = lambda ink, *ps: rf"\draw[draw={ink}] {cd.polyline([box.at(*p) for p in ps])};"
    space = style["space"]
    edge = f"sheetedge,line width={space['sheet_edge_pt']:g}pt"
    outline = [(1 - fy, style["plot"]["limit_pt"]), *((y, space["step_pt"]) for y in profiles)]
    out, z = [], here["limit"]
    if z is not None:
        out += [quad(space["sheet_opacity"], (here["low"], 0, z), (here["high"], 0, z), (here["high"], 1, z), (here["low"], 1, z)),
                draw(edge, (here["low"], fy, z), (here["high"], fy, z)),
                *(draw(f"limit,line width={pt:g}pt,line cap=round", (here["low"], y, z), (here["high"], y, z)) for y, pt in outline)]
    riser = []
    if ahead and z is not None and ahead["limit"] is not None:
        x, other = here["low"] if box.toward[0] > 0 else here["high"], ahead["limit"]
        riser = [quad(space["riser_opacity"], (x, 0, z), (x, 1, z), (x, 1, other), (x, 0, other)), *(draw(edge, (x, 0, v), (x, 1, v)) for v in (z, other)),
                 draw(edge, (x, fy, z), (x, fy, other)), *(draw(f"limit,line width={pt:g}pt,line cap=round", (x, y, z), (x, y, other)) for y, pt in outline)]
    return out, riser


def limits_within(figure: dict, low: float, high: float) -> list[float]:
    """The limits that stand over the drawn part of the x axis: the value axis has to reach them."""
    return [v for a, b, v in figure.get("limit", {}).get("steps", ()) if a < high and b > low]


def above_limit(figure: dict, places) -> dict | None:
    """Which drawn values lie above the stepped limit: [(x, value, what to call it)].  A count, not a verdict."""
    steps = figure.get("limit", {}).get("steps", ())
    if not steps:
        return None
    end = max(b for _, b, _ in steps)               # a step reaches up to the next one, the last one includes its end
    over = [(v / limit if limit > 0 else math.inf, x, v, limit, name) for x, v, name in places for a, b, limit in steps
            if (a <= x < b or x == b == end) and v > limit]
    if not over:
        return {"count": 0}
    _, x, v, limit, name = max(over, key=lambda o: o[0])
    return {"count": len(over), "most": {"at": name, "x": x, "value": v, "limit": limit}}


def tags(figure: dict, f: dict, ink: str, drawn, pt: float, plot: dict) -> list[dict]:
    """The names in boxes, on a free spot of the walls behind the data; one that finds none is left out and reported."""
    box = f["box"]
    bx, by = (1 - c for c in box.front)
    wanted = ([(figure["tag"], ink)] if figure.get("tag") else []) + ([(figure["limit"]["label"], plot["limit_color"])] if figure.get("limit", {}).get("label") else [])
    out, taken = [], []
    for text, edge in wanted:
        w, h = cd.tag_size(text, pt, plot)
        best = None
        for wall in ("x", "y"):
            for i, k in ((i, k) for i in range(4, 97, 4) for k in range(96, 3, -6)):
                u, z = i / 100, k / 100
                x, y = box.at(u, by, z) if wall == "x" else box.at(bx, u, z)
                rect = (x - w / 2 - .05, y - h / 2 - .05, x + w / 2 + .05, y + h / 2 + .05)
                if not all(_on_wall(box, wall, bx, by, (rect[a], rect[b])) for a in (0, 2) for b in (1, 3)):
                    continue
                if any(rect[0] < p[0] < rect[2] and rect[1] < p[1] < rect[3] for p in drawn) or any(
                        rect[0] < t[2] and t[0] < rect[2] and rect[1] < t[3] and t[1] < rect[3] for t in taken):
                    continue
                far = abs(u - .78) + abs(z - .7) + (1 if wall == "y" else 0)
                if best is None or far < best[0]:
                    best = far, (x, y), rect
        if best is None:
            out.append({"text": text, "at": None})
            continue
        taken.append(best[2])
        out.append({"text": text, "at": best[1], "ink": edge})
    return out


def _on_wall(box: Box, wall: str, bx: int, by: int, p) -> bool:
    (ox, oy), e = (box.at(0, by, 0), box.ex) if wall == "x" else (box.at(bx, 0, 0), box.ey)
    u = (p[0] - ox) / e[0]
    return .01 < u < .99 and .02 < (p[1] - oy - u * e[1]) / box.ez[1] < .98


def tags_tex(found: list[dict], pt: float, plot: dict) -> list[str]:
    return [line for t in found if t["at"] for line in cd.tag_tex(*t["at"], t["text"], t["ink"], pt, plot)]


# ---------------------------------------------------------------- a surface
def grid(figure: dict, table: Table) -> dict:
    """The points of a surface on their grid.  Two values at one place, or points on no grid, are refused."""
    axes = {k: figure[k] for k in ("x", "y", "z")}
    columns = {k: table.find(a["column"]) for k, a in axes.items()}
    if "color" in figure and "column" in figure["color"]:
        columns["color"] = table.find(figure["color"]["column"])
    if len(set(columns[k] for k in ("x", "y", "z"))) < 3:
        raise ChartError("x、y、z 要是三个不同的列")
    rows = [i for i in table.match(figure.get("where")) if table.numbers(columns["x"])[i] is not None and table.numbers(columns["y"])[i] is not None]
    rows = [i for i in rows if not any((f := table.flag(c, i)) and f[0] == ABSENT for c in columns.values())]
    if not rows:
        raise ChartError("没有选中任何一组结果")
    xs, ys = (distinct([table.columns[columns[k]][i] for i in rows]) for k in ("x", "y"))
    if len(xs) < 2 or len(ys) < 2:
        short = "x" if len(xs) < 2 else "y"
        raise ChartError(f"{short} 轴 {axes[short]['column']} 只有一个值，画不成曲面；用 kind: curves")
    if len(xs) * len(ys) > MAX_GRID:
        raise ChartError(f"网格有 {len(xs)}×{len(ys)} 个点，超过 {MAX_GRID} 个；用 where 选一部分")
    index = lambda values, v: next(k for k in (bisect_right(values, v) - 1, bisect_right(values, v)) if 0 <= k < len(values) and same(values[k], v))
    waits, cells, left_out, unconfirmed = figure.get("unconfirmed") == "mark", {}, [], 0
    for i in rows:
        at = (index(xs, table.columns[columns["x"]][i]), index(ys, table.columns[columns["y"]][i]))
        if at in cells:
            other = cells[at]["row"]
            raise ChartError(f"{other} 和 {table.rows[i]} 的 x、y 相同（{axes['x']['column']} = {xs[at[0]]:g}，{axes['y']['column']} = {ys[at[1]]:g}），"
                             "说明还有别的条件在变：用 where 选定一组")
        flags = [f for f in (table.flag(c, i) for c in columns.values()) if f]
        open_ = bool(flags) and all(s == UNCONFIRMED for s, _ in flags)
        values = {k: table.numbers(c)[i] for k, c in columns.items()}
        gone = any(v is None for v in values.values()) or bool(flags) and not (open_ and waits)
        cells[at] = {"row": table.rows[i], "values": None if gone else values, "open": open_ and not gone}
        unconfirmed += open_ and not gone
        if gone:
            left_out.append({"row": table.rows[i], "state": UNCONFIRMED if open_ else MISSING, "reason": flags[0][1] if flags else "",
                             axes["x"]["column"]: xs[at[0]], axes["y"]["column"]: ys[at[1]]})
    total = len(xs) * len(ys)
    if len(cells) < LEAST_FILLED * total:
        raise ChartError(f"{len(cells)} 组结果散在 {len(xs)}×{len(ys)} 个不同的 x、y 上，不成网格（随机或拉丁方取样就是这样），连成曲面会凭空补出中间的值；"
                         "要曲面请按网格扫描，这份数据用 kind: curves、mark: points")
    not_run = [(xs[a], ys[b]) for a in range(len(xs)) for b in range(len(ys)) if (a, b) not in cells]
    return {"xs": xs, "ys": ys, "cells": cells, "columns": columns, "left_out": left_out, "not_run": not_run, "unconfirmed": unconfirmed}


def prepare_surface(figure: dict, tables: dict[str, Table], prof, preset, style: dict) -> dict:
    plot = style["plot"]
    (source, table), = tables.items() if len(tables) == 1 else [_only(tables)]
    g = grid(figure, table)
    real = [c["values"] for c in g["cells"].values() if c["values"]]
    if len(real) < 3:
        why = g["left_out"][0]["reason"] if g["left_out"] else ""
        raise ChartError(f"只有 {len(real)} 个能画的点，画不成曲面（{why}）")
    units, factors = {}, {}
    for k, name in (("x", "横轴"), ("y", "纵深轴"), ("z", "竖轴"), ("color", "色条")):
        if k not in g["columns"]:
            continue
        axis, column = figure[k], g["columns"][k]
        units[k] = unit_of(axis, table.units.get(column), [v[k] for v in real])
        factors[k] = conversion(axis, table, column, units[k], name)
    value = lambda k: [v[k] * factors[k] for v in real]
    label = {k: figure[k].get("label", default_label(table, c)) for k, c in g["columns"].items()}
    xs, ys = [v * factors["x"] for v in g["xs"]], [v * factors["y"] for v in g["ys"]]

    def axis_scale(k, values, count, pad, name):
        a = figure[k]
        s = cd.scale(values, log=a.get("scale") == "log", limits=tuple(a.get("range") or (None, None)), ticks=a.get("ticks"), count=count, pad=pad, name=name)
        if not (s.holds(min(values)) and s.holds(max(values))):
            raise ChartError(f"{name}的 range {s.low:g}～{s.high:g} 没有包住数据 {min(values):g}～{max(values):g}：放宽 range，或用 where 只选一部分")
        return s

    colored = "color" if "color" in units else "z"
    bar_scale = axis_scale(colored, value(colored), 5, 0., "色条")
    # the bar of the surface's own height needs no second title
    bar = {"scale": bar_scale, "title": cd.titled(label[colored], units[colored]) if colored != "z" else ""}
    heights = [*value("z"), *limits_within(figure, min(xs), max(xs))]
    scales = lambda n: (axis_scale("x", xs, n[0], 0., "横轴"), axis_scale("y", ys, n[1], 0., "纵深轴"), axis_scale("z", heights, n[2], .06, "竖轴"))
    missing = len(g["left_out"]) + len(g["not_run"])
    heading = [{"text": MISSING_TEXT[_wide(label.values())], "ink": plot["open_color"], "marker": "cross", "hollow": True, "sample_cm": .16}] if missing else []
    if g["unconfirmed"]:
        heading.append({"text": OPEN_TEXT[_wide(label.values())], "ink": plot["open_color"], "marker": "circle", "hollow": True, "sample_cm": .16})
    keys, high = cd.keys(heading, prof.width_cm - .3, prof.font_pt)
    f = frame("surface", figure, scales, [cd.titled(label[k], units[k]) for k in ("x", "y", "z")], prof, bar, high, style)
    sx, sy, sz = f["scales"]
    points = {at: {"x": sx.at(xs[at[0]]), "y": sy.at(ys[at[1]]), "z": sz.at(c["values"]["z"] * factors["z"]),
                   "c": bar_scale.at(c["values"][colored] * factors[colored]), "open": c["open"]} for at, c in g["cells"].items() if c["values"]}
    grid_at = [sx.at(v) for v in xs], [sy.at(v) for v in ys]
    holes = _holes(points, grid_at)
    covered = _covered_crosses(f["box"], points, holes, grid_at)
    counted = above_limit(figure, [(xs[at[0]], c["values"]["z"] * factors["z"], ys[at[1]]) for at, c in g["cells"].items() if c["values"]])
    named = tags(figure, f, chart_look.series(plot, preset, 0), [f["box"].at(p["x"], p["y"], p["z"]) for p in points.values()], prof.font_pt, plot)
    lowest, highest = (pick(((c["values"]["z"] * factors["z"], at) for at, c in g["cells"].items() if c["values"])) for pick in (min, max))
    place = lambda found: {label["x"]: xs[found[1][0]], label["y"]: ys[found[1][1]], "value": found[0]}
    return {**_page(f, high), "kind": "surface", "style": style, "shadow": preset.ink, "frame": f, "bar": bar, "ramp": chart_look.ramp(style["space"], figure.get("map")), "font_pt": prof.font_pt, "keys": keys,
            "points": points, "holes": holes, "shape": (len(xs), len(ys)), "at": grid_at,
            "signs": figure.get("points", False), "cut": strips(figure, sx, sz, f["box"].toward[0]), "tags": named, "used": {source: list(dict.fromkeys([*g["columns"].values(), *(table.find(c) for c in figure.get("where") or {})]))},
            "words": [*(t for p in f["axes"] for t in p["title"].get("lines", [p["title"].get("text")])), bar["title"], *(k["text"] for k in keys), *(t["text"] for t in named)],
            "labels": label, "units": units, "view": f["view"],
            "found": {"grid": [len(xs), len(ys)], "drawn": len(real), "min": place(lowest), "max": place(highest), "units": {label[k]: units[k] for k in ("x", "y", "z")},
                      **({"above_limit": counted} if counted else {}), **_untold(named), **({"crosses_covered": covered} if covered else {}), **({"unconfirmed_drawn": g["unconfirmed"]} if g["unconfirmed"] else {}),
                      **({"left_out": g["left_out"]} if g["left_out"] else {}), **({"not_run": [list(p) for p in g["not_run"]]} if g["not_run"] else {})}}


def _holes(points: dict, at: tuple[list, list]) -> dict:
    """Where the cross of a missing point stands: midway between the neighbours it is missing between.  One without
    neighbours on two sides has its cross on the floor."""
    out = {}
    for a, x in enumerate(at[0]):
        for b, y in enumerate(at[1]):
            pairs = [(points[p], points[q]) for p, q in (((a - 1, b), (a + 1, b)), ((a, b - 1), (a, b + 1))) if p in points and q in points]
            if (a, b) not in points and pairs:
                out[a, b] = x, y, sum(p["z"] + q["z"] for p, q in pairs) / (2 * len(pairs))
    return out


def _cells(points: dict, nx: int, ny: int):
    """The cells with at least three corners, as the corners they have."""
    for a in range(nx - 1):
        for b in range(ny - 1):
            have = [c for c in ((a, b), (a + 1, b), (a + 1, b + 1), (a, b + 1)) if c in points]
            if len(have) > 2:
                yield have


def _covered_crosses(box: Box, points: dict, holes: dict, at: tuple[list, list]) -> int:
    """How many crosses on the floor the surface stands in front of."""
    rings = [[box.at(points[c]["x"], points[c]["y"], points[c]["z"]) for c in have] for have in _cells(points, len(at[0]), len(at[1]))]

    def inside(p, ring) -> bool:
        odd = False
        for (ax, ay), (bx, by) in zip(ring, ring[1:] + ring[:1]):
            if (ay > p[1]) != (by > p[1]) and p[0] < ax + (p[1] - ay) / (by - ay) * (bx - ax):
                odd = not odd
        return odd

    floor = [box.at(x, y, 0) for a, x in enumerate(at[0]) for b, y in enumerate(at[1]) if (a, b) not in points and (a, b) not in holes]
    return sum(any(inside(p, ring) for ring in rings) for p in floor)


def _untold(named: list[dict]) -> dict:
    gone = [t["text"] for t in named if not t["at"]]
    return {"tags_without_room": gone} if gone else {}


MISSING_TEXT = ("no settled reading", "没有稳定的读数")
OPEN_TEXT = ("open: not confirmed", "空心：待确认")


def _wide(texts) -> bool:
    from .geometry import has_wide
    return any(has_wide(t) for t in texts)


def _only(tables: dict) -> tuple[str, Table]:
    raise ChartError(f"一张曲面只画一份数据，data 里有 {len(tables)} 份")


def _page(f: dict, heading: float) -> dict:
    x0, y0, x1, y1 = f["bounds"]
    return {"left_cm": -x0, "width_cm": x1, "right_cm": .02, "top_cm": y1 + heading + (.08 if heading else .02), "total_cm": -y0 + .02, "head_y": y1 + .06, "heading_cm": heading}


def bands(triangle: list[tuple[float, float, float]], levels: int) -> list[tuple[int, list[tuple[float, float]]]]:
    """A triangle (x, y on paper and the colour value 0..1 at each corner) cut along the steps of the colour scale."""
    low, high = min(p[2] for p in triangle), max(p[2] for p in triangle)
    first, last = min(int(low * levels), levels - 1), min(int(high * levels), levels - 1)
    out, rest = [], triangle
    for k in range(first, last + 1):
        if k == last:
            out.append((k, [p[:2] for p in rest]))
            break
        cut, below, above = (k + 1) / levels, [], []
        for a, b in zip(rest, rest[1:] + rest[:1]):
            (below if a[2] <= cut else above).append(a)
            if (a[2] <= cut) != (b[2] <= cut):
                s = (cut - a[2]) / (b[2] - a[2])
                p = (a[0] + (b[0] - a[0]) * s, a[1] + (b[1] - a[1]) * s, cut)
                below.append(p)
                above.append(p)
        if len(below) > 2:
            out.append((k, [p[:2] for p in below]))
        rest = above
        if len(rest) < 3:
            break
    return out


def _order(count: int, toward: float) -> list[int]:
    """Steps along one side of the grid from the far end to the near one."""
    return list(range(count - 1, -1, -1)) if toward > 0 else list(range(count))


BP = 72 / 2.54
PAINT = r"\makeatletter\let\paint\pgfsys@invoke\makeatother"      # PDF operators straight to the page, in any engine


def _rgb(color: str, operator: str) -> str:
    return " ".join(f"{int(color[i:i + 2], 16) / 255:.3g}" for i in (1, 3, 5)) + " " + operator


def _path(points) -> str:
    return " ".join(f"{x * BP:.2f} {y * BP:.2f} {'l' if i else 'm'}" for i, (x, y) in enumerate(points))


def _side(polygon: list[tuple], axis: int, at: float, keep: int, closed=True) -> list[tuple]:
    """The part of a polygon (or of one line) on one side of ``axis = at``; keep 1 the higher, -1 the lower side."""
    out = []
    for p, q in zip(polygon, polygon[1:] + (polygon[:1] if closed else [])):
        a, b = (p[axis] - at) * keep, (q[axis] - at) * keep
        if a >= 0:
            out.append(p)
        if (a > 0 > b) or (a < 0 < b):
            t = a / (a - b)
            out.append(tuple(u + (w - u) * t for u, w in zip(p, q)))
    if not closed and polygon and (polygon[-1][axis] - at) * keep >= 0:
        out.append(polygon[-1])
    return out


def _within(polygon: list[tuple], strip: dict, above: bool | None, closed=True) -> list[tuple]:
    """What of a polygon lies over a strip, and above or below the limit there."""
    least = 3 if closed else 2
    for axis, at, keep in ((0, strip["low"], 1), (0, strip["high"], -1), *(() if above is None else ((2, strip["limit"], 1 if above else -1),))):
        if len(polygon) >= least:
            polygon = _side(polygon, axis, at, keep, closed)
    return polygon if len(polygon) >= least else []


def surface_tex(v: dict) -> list[str]:
    """The cells from the back to the front; with a limit, strip by strip: what is below it, the limit, what is above it.

    That order is right because the box is seen from above: of two points on one spot of the paper the nearer one is the
    higher, so nothing below a level limit can hide what stands above it.
    TikZ needs some 400 words of TeX's memory a patch and gives up at 40 by 40 points, so a cell is written as the few PDF
    operators it is."""
    box, points, (nx, ny), style = v["frame"]["box"], v["points"], v["shape"], v["style"]
    plot, space = style["plot"], style["space"]
    sign = lambda shape, *at: cd.marker(shape, *at, plot["marker_mm"] / 20 * SIGN, plot["open_pt"], ink="open", hollow=True)
    at = lambda p: box.at(p["x"], p["y"], p["z"])
    colors = [ramp(v["ramp"], (k + .5) / LEVELS) for k in range(LEVELS)]
    under = [mixed(c, v["shadow"], space["underside"]) for c in colors]
    out = [PAINT, *(cd.color(f"c{k}", c) for k, c in enumerate(colors)), *frame_tex(v["frame"], style),
           cd.color("sheet", space["sheet_color"]), cd.color("sheetedge", space["sheet_edge"])]
    for a in range(nx):
        for b in range(ny):
            if (a, b) not in points and (a, b) not in v["holes"]:
                out.append(sign("cross", *box.at(v["at"][0][a], v["at"][1][b], 0)))
    level = lambda p: min(int(p["c"] * LEVELS), LEVELS - 1)
    four = lambda p: (p["x"], p["y"], p["z"], p["c"])
    # a sign belongs to the nearest cell that touches it, so that it is drawn over all of them
    owner, cells = {}, []
    for b in _order(ny - 1, box.toward[1]):
        for a in _order(nx - 1, box.toward[0]):
            ring = [(a, b), (a + 1, b), (a + 1, b + 1), (a, b + 1)]
            have = [c for c in ring if c in points]
            if len(have) < 3:
                continue
            corners = [points[c] for c in have]
            if len(have) == 4:
                centre = {k: sum(p[k] for p in corners) / 4 for k in ("x", "y", "z", "c")}
                faces = [[p, q, centre] for p, q in zip(corners, corners[1:] + corners[:1])]
            else:
                faces = [corners]
            faces.sort(key=lambda t: -sum(p["x"] * box.toward[0] + p["y"] * box.toward[1] for p in t))
            cells.append((have, corners, faces))
            owner |= {c: len(cells) - 1 for c in ring if c in points or c in v["holes"]}

    def paint(strip, above):
        whole = len(v["cut"]) == 1
        for number, (have, corners, faces) in enumerate(cells):
            if not whole and (max(p["x"] for p in corners) <= strip["low"] or min(p["x"] for p in corners) >= strip["high"]):
                continue
            marks = []
            for face in faces:
                flat = [at(p) for p in face]
                turned = sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(flat, flat[1:] + flat[:1])) < 0
                part = [four(p) for p in face]
                if not whole or above is not None:
                    part = _within(part, strip, above)
                for k, polygon in bands([(*box.at(*p[:3]), p[3]) for p in part], LEVELS) if part else ():
                    ink = (under if turned else colors)[k]
                    marks.append(f"{_rgb(ink, 'rg')} {_rgb(ink, 'RG')} {_path(polygon)} b")
            # above a limit the grid is drawn in the limit's red: the faces keep the colour that says how high they are
            line = plot["limit_color"] if above else mixed(colors[round(sum(map(level, corners)) / len(corners))], "#000000", space["mesh_shade"])
            edges = [[four(p), four(q)] for p, q in zip(corners, corners[1:] + corners[:1])]
            if space["mesh_pt"] is None:
                pass
            elif whole and above is None:
                marks.append(f"{space['mesh_pt']:g} w {_rgb(line, 'RG')} {_path([at(p) for p in corners])} s")
            else:
                edges = [e for e in (_within(e, strip, above, closed=False) for e in edges) if e]
                if edges:
                    marks.append(f"{space['mesh_pt']:g} w {_rgb(line, 'RG')} " + " ".join(f"{_path([box.at(*p[:3]) for p in e])} S" for e in edges))
            mine = [p for c, p in zip(have, corners) if owner[c] == number and (above is None or (p["z"] > strip["limit"]) == above)
                    and (whole or strip["low"] <= p["x"] < strip["high"] or p["x"] == strip["high"] == 1)]
            if v["signs"] and mine:
                marks.append(f"{space['dot_pt']:g} w 0 0 0 RG " + " ".join(f"{_path([at(p), at(p)])} S" for p in mine if not p["open"]))
            if marks:
                yield rf"\paint{{q 1 j 1 J {SEAM_PT:g} w {' '.join(marks)} Q}}"
            yield from (sign("circle", *at(p)) for p in mine if p["open"])
            for c, (x, y, z) in v["holes"].items():
                if owner.get(c) == number and (above is None or (z > strip["limit"]) == above) and (whole or strip["low"] <= x < strip["high"] or x == strip["high"] == 1):
                    yield sign("cross", *box.at(x, y, z))

    for number, strip in enumerate(v["cut"]):
        out += paint(strip, None if strip["limit"] is None else False)
        if strip["limit"] is not None:
            sheet, riser = sheet_tex(box, v["cut"], number, [box.front[1]], style)
            out += [*sheet, *paint(strip, True), *riser]
    lone = {c: (p["x"], p["y"], p["z"]) for c, p in points.items()} | v["holes"]
    for c in sorted((c for c in lone if c not in owner), key=lambda c: -lone[c][0] * box.toward[0] - lone[c][1] * box.toward[1]):
        # a point or a cross no cell holds stands on a thin line, or nobody could tell where it is
        x, y = box.at(*lone[c])
        out.append(rf"\draw[draw=open,line width={space['dot_edge_pt']:g}pt] {cd.polyline([box.at(*lone[c][:2], 0), (x, y)])};")
        if c not in points:
            out.append(sign("cross", x, y))
            continue
        p = points[c]
        out.append(rf"\filldraw[draw=open,fill={'white' if p['open'] else f'c{level(p)}'},line width={plot['edge_pt']:g}pt] ({x:.5f},{y:.5f}) circle[radius={LONE_CM:g}cm];")
    out += axes_tex(v["frame"], v["font_pt"], plot) + tags_tex(v["tags"], v["font_pt"], plot)
    return out + _bar_tex(v["frame"], v["bar"], v["font_pt"], style)


# ---------------------------------------------------------------- traces behind each other
MAX_TRACES = 24
NAMED = 8                       # up to this many traces each have their number on the depth axis
KEPT = 1400                     # printed columns a trace of a long record is kept for (chart_draw.thin): twice what one column resolves
SPIKE_CM = (.035, .11)          # least and greatest half width of a harmonic at its foot
PRESET_LINES = 6                # colours of a preset for traces; more traces share one, or take the ramp
SHOWN = 40                      # harmonics of a spectrum when the caller names none


def gather(figure: dict, files) -> tuple[dict, dict[str, Table]]:
    """The tables of a figure, each trace of a waterfall resolved to a table, a column and a place in depth.

    A stretch of a record and a spectrum become a table of their own; the figure that comes back names those, so a
    published figure needs neither the record nor the reading again."""
    if figure["kind"] != "waterfall":
        return figure, files.tables()
    figure = {**figure, "traces": [dict(t) for t in figure.get("traces", ())]}
    if ("by" in figure) == bool(figure["traces"]):
        raise ChartError("traces（逐条写）和 by（按一列的每个值分成一条）写其中一个")
    if "by" in figure:
        _split(figure, files)
    else:
        _share(figure, files)
    if not 2 <= len(figure["traces"]) <= MAX_TRACES:
        raise ChartError(f"瀑布图要 2～{MAX_TRACES} 条，这里有 {len(figure['traces'])} 条")
    tables = {}
    for i, trace in enumerate(figure["traces"]):
        key, where = trace.get("data") or _one(files, f"traces[{i}]"), f"traces[{i}]"
        # a table made here has a name of its own, whatever the caller calls the files
        made = next(name for n in range(len(files) + 1) if (name := f"trace{i + 1}" + "_cut" * (n > 0) + str(n) * (n > 1)) not in files.sources)
        if key not in files.sources:
            raise ChartError(f"{where}.data 写的 {key} 不在 data 里；有 {'、'.join(files)}")
        if "spectrum" in figure and not files.kept(key):
            tables[made] = _spectrum(files, key, trace, figure, where)
        elif "window" in trace:
            x, z = figure.get("x", {}).get("column", "time_s"), trace.get("column") or figure["z"].get("column")
            if not z:
                raise ChartError(f"{where} 没写 column（z.column 可以给所有曲线共用）")
            path, name = files.sources[key] if not files.kept(key) else (Path(), files.sources[key].origin["path"])
            tables[made] = _thinned(stretch(path, name, x, trace["window"], [z]))
            trace["column"] = list(tables[made].columns)[-1]
        else:
            tables[key] = files.whole(key)
            made = key
        trace["data"] = made
        trace.pop("window", None)
    if "spectrum" in figure and "show_to" not in figure["spectrum"]:
        figure["spectrum"] = {**figure["spectrum"], "show_to": min(SHOWN, *(len(t.rows) - 1 for t in tables.values()))}
    return figure, tables


def _share(figure: dict, files) -> None:
    """The figure's ``where`` holds for every trace, beside the trace's own one.  A stretch of a record is chosen by its
    window: a condition on top of it would be dropped or find no column, so it is refused."""
    shared = figure.pop("where", None) or {}
    for i, trace in enumerate(figure["traces"]):
        key = trace.get("data") or _one(files, f"traces[{i}]")
        if not (chosen := shared or trace.get("where")) or key not in files.sources:
            continue
        if "spectrum" in figure or "window" in trace:
            raise ChartError(f"where 只用于结果表；traces[{i}] 取的是一段记录，由 window 选定，去掉 where")
        find, own = files.whole(key).find, trace.get("where") or {}
        if twice := {find(c) for c in shared} & {find(c) for c in own}:
            raise ChartError(f"where 和 traces[{i}].where 都限定了 {'、'.join(sorted(twice))}，只写一处")
        trace["where"] = {**shared, **own}


def _split(figure: dict, files) -> None:
    key = _one(files, "by")
    table, name, chosen, depth = files.whole(key), figure.pop("by"), figure.pop("where", {}), figure.get("depth", {})
    column = table.find(name)
    kinds = distinct([table.columns[column][i] for i in table.match(chosen)])
    if any(isinstance(v, str) for v in kinds):
        places, unit = kinds, ""
    else:
        unit = unit_of(depth, table.units.get(column), kinds)
        k = conversion(depth, table, column, unit, "纵深轴")
        places = [float(f"{v * k:.12g}") for v in kinds]
    figure["depth"] = {"label": default_label(table, column), **{k: v for k, v in depth.items() if k != "factor"}, "unit": unit}
    figure["traces"] = [{"data": key, "at": place, "where": {**chosen, column: v}} for place, v in zip(places, kinds)]


def _one(files, where: str) -> str:
    if len(files) != 1:
        raise ChartError(f"{where}：data 里有 {len(files)} 份数据，写明用哪一份：{'、'.join(files)}")
    return next(iter(files))


def _thinned(table: Table) -> Table:
    x, z = table.columns
    xs, zs = table.columns[x], table.columns[z]
    if len(xs) > 4 * KEPT:
        whole = [(t - xs[0], v, i) for i, (t, v) in enumerate(zip(xs, zs))]
        keep = [i for _, _, i in cd.thin(whole, xs[-1] - xs[0], KEPT)]
        table.origin["sampling"] = "每个印刷格保留首、末、最低、最高的采样"
        table.columns = {c: [v[i] for i in keep] for c, v in table.columns.items()}
        table.rows = [table.rows[i] for i in keep]
    return table


def _spectrum(files, key: str, trace: dict, figure: dict, where: str) -> Table:
    """The components of the THD reading of one record: the bars of the harmonic chart (waveform_spectrum.take)."""
    from .waveform_spectrum import MAX_SHOWN, take
    from .waveforms import column_defaults
    want, signal = figure["spectrum"], trace.get("column") or figure["z"].get("column")
    hertz = trace.get("frequency_hz", want.get("frequency_hz"))
    if not signal or "window" not in trace or hertz is None:
        raise ChartError(f"{where}：频谱瀑布图的每条要有 column（记录里的通道）、window（取样窗，秒）和 frequency_hz（基波，spectrum 里写一次即可）")
    path, origin = files.record(key, "频谱")
    try:
        reading, found, lacks = take(path, signal, trace["window"], hertz, harmonics=want.get("harmonics"), cycle_signal=want.get("cycle_signal"))
    except ValueError as exc:
        raise ChartError(f"{where}：{exc}") from None
    top = min(found["resolved_harmonics"], MAX_SHOWN)
    if want.get("show_to", 0) > top:
        raise ChartError(f"{where}：记录点间隔只能分辨到 {top} 次谐波，spectrum.show_to 写了 {want['show_to']}")
    rms, orders = found["rms"], range(top + 1)
    return Table({**origin, "kind": "spectrum", "signal": signal, "window_s": reading["window_s"], "cycles": reading["cycles"], "harmonics": reading["harmonics"],
                  "thd": found["thd"], "fundamental_hz": found["fundamental_hz"], "fundamental_rms": rms[1],
                  **({"warnings": lacks} if lacks else {})},
                 {"order": [float(h) for h in orders], "rms": [rms[h] for h in orders], "percent": [rms[h] / rms[1] * 100 for h in orders]},
                 {"order": "1", "rms": column_defaults(signal.lstrip("-"))["unit"] or None, "percent": "%"}, [f"{h} 次" for h in orders])


MOST_DOTS = 4000


def _spike_width(box: Box, sx: cd.Scale, share: float) -> float:
    """Half the foot of a harmonic, in shares of the x edge."""
    long = math.hypot(*box.ex)
    return min(SPIKE_CM[1], max(SPIKE_CM[0], share * long * abs(sx.at(3) - sx.at(2)))) / long


def _covered(box: Box, drawn: list[dict], cut: list[dict]) -> list[tuple[float, float]]:
    """Points on paper, close enough together that no name in a box fits between two of them, on all that is drawn."""
    out = []
    lines = [[box.at(x, t["y"], z) for x, z in run] for t in drawn for run in t["runs"]]
    lines += [[box.at(x, t["y"], 0), box.at(x, t["y"], z)] for t in drawn for x, z, _ in t["spikes"]]
    lines += [[box.at(s["low"], y, s["limit"]), box.at(s["high"], y, s["limit"])] for s in cut if s["limit"] is not None for y in (0, 1)]
    for line in lines:
        for a, b in zip(line, line[1:]):
            n = max(1, math.ceil(math.dist(a, b) / .12))
            out += [(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n) for k in range(n + 1)]
    return out + [box.at(x, t["y"], z) for t in drawn for x, z, *_ in t["dots"]]


def _colour(got: dict, tint: dict, label: str) -> None:
    """Give the dots of a trace the reading their colour stands for.  A dot has both readings or is left out, and one of
    them still open makes the whole dot an open one."""
    shade, why = {p["row"]: p for p in tint["points"]}, {o["row"]: o for o in tint["left_out"]}
    for p in got["points"]:
        if p["y"] is None:
            continue
        c = shade.get(p["row"])
        if c is None or c["y"] is None:
            p["y"] = None
            got["left_out"].append(why.get(p["row"]) or {"row": p["row"], "state": MISSING, "reason": f"这一行没有颜色要用的 {label}"})
        else:
            p["c"], p["open"] = c["y"], p["open"] or c["open"]


def prepare_waterfall(figure: dict, tables: dict[str, Table], prof, preset, style: dict) -> dict:
    plot, space = style["plot"], style["space"]
    spectrum = {"show_from": 1, "scale": "percent", **figure["spectrum"]} if "spectrum" in figure else None
    mark, tint = figure.get("mark", "line"), figure.get("color")
    dots, lines = "points" in mark, "line" in mark
    if tint is not None and not dots:
        raise ChartError("color 是圆点的颜色，要和 mark: points（或 line+points）一起用；每条线自己的颜色写在 traces 里")
    if figure.get("fill") and (spectrum or not lines):
        raise ChartError("fill 是波形线下面的半透明幕，只用于 mark: line 的波形")
    if spectrum and spectrum["show_from"] >= spectrum["show_to"]:
        raise ChartError(f"spectrum.show_from（{spectrum['show_from']}）要小于 show_to（{spectrum['show_to']}）")
    traces, waits = figure["traces"], figure.get("unconfirmed") == "mark"
    x_axis, z_axis, depth = dict(figure.get("x", {})), dict(figure["z"]), dict(figure.get("depth", {}))
    if spectrum:
        if x_axis.get("relative"):
            raise ChartError("x.relative 是时间轴的写法；有 spectrum 时横轴是谐波次数，去掉 relative，连同写给时间轴的 label、unit")
        x_axis = {"label": "Harmonic order", **x_axis, "column": "order"}
        z_axis["column"] = spectrum["scale"]
        if spectrum["scale"] == "percent":
            z_axis.setdefault("label", "Share of fund.")
        elif z_axis.get("label") is None:
            z_axis["label"] = "RMS"
        traces = [{**t, "column": spectrum["scale"], "where": {"order": {"min": spectrum["show_from"], "max": spectrum["show_to"]}}} for t in traces]
    elif "column" not in x_axis:
        x_axis["column"] = "time_s"
    first = tables[traces[0]["data"]]
    x_unit = unit_of(x_axis, first.units.get(first.find(x_axis["column"])), first.numbers(x_axis["column"]))
    if not spectrum and x_axis.get("relative") and "unit" not in x_axis and first.find(x_axis["column"]) == "time_s":
        span = max(max(v := [t for t in tables[t["data"]].numbers(x_axis["column"]) if t is not None]) - min(v) for t in traces)
        x_unit = unit_of(x_axis, "s", [span])
    drawn, everything, left_out, empty = [], [], [], []
    z_unit = c_unit = None
    for i, trace in enumerate(traces):
        table = tables[trace["data"]]
        name = trace.get("column") or z_axis.get("column")
        if not name:
            raise ChartError(f"traces[{i}] 没写 column（z.column 可以给所有曲线共用）")
        x_column, z_column = table.find(x_axis["column"]), table.find(name)
        rows = table.match(trace.get("where"))
        if z_unit is None:
            z_unit = unit_of(z_axis, table.units.get(z_column), [table.numbers(z_column)[r] for r in rows])
            z_label = z_axis.get("label", default_label(table, z_column))
        kx, kz = conversion(x_axis, table, x_column, x_unit, "横轴"), conversion(z_axis, table, z_column, z_unit, f"traces[{i}]")
        got = points(table, rows, x_column, z_column, kx, kz, unconfirmed=waits)
        if tint and "column" in tint:
            c_column = table.find(tint["column"])
            if c_unit is None:
                c_unit = unit_of(tint, table.units.get(c_column), [table.numbers(c_column)[r] for r in rows])
                c_label = tint.get("label", default_label(table, c_column))
            _colour(got, points(table, rows, x_column, c_column, kx, conversion(tint, table, c_column, c_unit, "色条"), unconfirmed=waits), c_label)
        # a record is in order by itself; its steps can be shorter than what tells two operating points apart
        found = got["points"] if table.origin.get("kind") == "record" else in_order(got["points"], str(trace["at"]))
        if x_axis.get("relative") and found:
            start = found[0]["x"]
            found = [{**p, "x": p["x"] - start} for p in found]
        real = [p for p in found if p["y"] is not None]
        left_out += [{"at": trace["at"], **o} for o in got["left_out"]]
        if tint is not None and "column" not in tint:
            for p in found:
                p["c"] = p["y"]
        if len(real) < 2:
            empty.append(trace["at"])
            continue
        drawn.append({"points": found, "at": trace["at"], "color": trace.get("color"), "origin": table.origin})
        everything += real
    if len(drawn) < 2:
        why = next((o["reason"] for o in left_out if o["reason"]), "")
        raise ChartError(f"只有 {len(drawn)} 条曲线有两个以上能画的点，画不成瀑布图" + (f"（{why}）" if why else ""))
    places = [t["at"] for t in drawn]
    named = [p for p in places if isinstance(p, str)]
    if named and len(named) < len(places):
        raise ChartError("各条的 at 要么都写数，要么都写名字")
    even = bool(named) or depth.get("scale") == "even"
    if "factor" in depth:
        raise ChartError("traces 里的 at 直接写印在纵深轴上的数，depth 不写 factor")
    if len(set(places)) < len(places):
        raise ChartError("有两条曲线的 at 相同，前后叠在一起；每条写自己的参数值")
    unit = depth.get("unit", "")
    where_y = [float(k) for k in range(len(places))] if even else [float(p) for p in places]
    label = {"x": x_axis.get("label", default_label(first, first.find(x_axis["column"]))), "y": depth.get("label", ""), "z": z_label}
    if not label["y"] and not named:
        raise ChartError("depth.label 没写：纵深方向是什么量（如 \"f_sw\"），at 是它的值")

    def deep(n):
        s = depth_scale(n)
        if depth.get("reverse"):
            s.low, s.high = s.high, s.low
        return s

    def depth_scale(n):
        if even:
            s = cd.scale(where_y, ticks=where_y, pad=.06, name="纵深轴")
            step = 1 if named else max(1, 6 - n)
            s.labels = [p if isinstance(p, str) else cd.plain(p) for p in places]
            s.ticks, s.labels = s.ticks[::step], s.labels[::step]
            return s
        every = sorted(where_y) if n >= (5 if prof.width_cm < 12 else 7) and len(where_y) <= NAMED and "ticks" not in depth else depth.get("ticks")
        return cd.scale(where_y, log=depth.get("scale") == "log", limits=tuple(depth.get("range") or (None, None)), ticks=every, count=n, pad=.06, name="纵深轴")

    def across(n):
        return cd.scale([p["x"] for p in everything], log=x_axis.get("scale") == "log", limits=tuple(x_axis.get("range") or (None, None)), ticks=x_axis.get("ticks"),
                        count=n + 1, pad=.02 if spectrum or dots else 0., name="横轴")

    # the picture, its key and its caption speak of the points inside x.range; the others are only counted as outside
    within = across(5).holds
    shown = [p for p in everything if within(p["x"])]
    if not shown:
        raise ChartError(f"x.range {x_axis['range'][0]:g}～{x_axis['range'][1]:g} 里没有一个能画的点：放宽 range")
    count = sum(p["open"] for p in shown)
    # a fundamental beside its harmonics would press them flat: it is cut at the top of the box, and the caption says so
    first_order = [p["y"] for p in shown if p["x"] == 1] if spectrum and not dots else []
    others = [p["y"] for p in shown if p["x"] != 1]
    top = (z_axis.get("range") or (None, None))[1]
    cut = bool(first_order and others) and (max(first_order) > top if top is not None else max(first_order) > 2 * max(others) > 0)
    steps = figure.get("limit", {}).get("steps", ())
    if spectrum and steps:              # the orders 11 to 16 reach from 10.5 to 16.5 on paper
        last = max(s[1] for s in steps)
        ruled = {**figure, "limit": {**figure["limit"], "steps": [[math.ceil(a) - .5, math.floor(b) + .5 if b == last else math.ceil(b) - .5, v] for a, b, v in steps]}}
    else:
        ruled = figure
    span = [p["x"] for p in shown]
    heights = [*(others if cut else [p["y"] for p in shown]), *limits_within(ruled, min(span), max(span))]

    def upright(n):
        return cd.scale(heights, log=z_axis.get("scale") == "log", limits=tuple(z_axis.get("range") or (None, None)), ticks=z_axis.get("ticks"),
                        count=n, pad=.15 if cut else .06, floor=0. if spectrum and z_axis.get("scale") != "log" else None, name="竖轴")

    sz = upright(5)
    for p in shown:
        if not sz.holds(p["y"]) and not (cut and p["x"] == 1):
            raise ChartError(f"竖轴的 range {sz.low:g}～{sz.high:g} 没有包住数据（有 {p['y']:g}）：放宽 range")
    keys, high = cd.keys([{"text": OPEN_TEXT[_wide(label.values())], "ink": plot["open_color"], "marker": "circle", "hollow": True, "sample_cm": .16}] if count else [],
                         prof.width_cm - .3, prof.font_pt)
    names = [cd.titled(label["x"], x_unit), cd.titled(label["y"], unit), cd.titled(label["z"], z_unit)]
    if tint is not None and "column" in tint:
        label["color"] = c_label
    bar = None
    if tint is not None:
        values = [p["c"] for p in shown]
        if not values:
            raise ChartError("色条的那一列没有可用的数")
        bar_scale = cd.scale(values, log=tint.get("scale") == "log", limits=tuple(tint.get("range") or (None, None)), ticks=tint.get("ticks"), pad=0., name="色条")
        if not (bar_scale.holds(min(values)) and bar_scale.holds(max(values))):
            raise ChartError(f"色条的 range {bar_scale.low:g}～{bar_scale.high:g} 没有包住数据 {min(values):g}～{max(values):g}：放宽 range")
        bar = {"scale": bar_scale, "title": cd.titled(c_label, c_unit) if "column" in tint else ""}
    f = frame("waterfall", figure, lambda n: (across(n[0]), deep(n[1]), upright(n[2])), names, prof, bar, high, style)
    sx, sy, sz = f["scales"]
    near = sorted(range(len(drawn)), key=lambda i: -f["box"].toward[1] * sy.at(where_y[i]))
    rank = sorted(range(len(drawn)), key=lambda i: where_y[i])
    outside, box = 0, f["box"]
    wide = _spike_width(box, sx, space["spike_width"]) if spectrum else 0.
    for i, t in enumerate(drawn):
        t["y"] = sy.at(where_y[i])
        if not t["color"] and tint is not None:
            t["color"] = space["join_color"]          # one colour code at a time: the dots carry theirs
        elif not t["color"]:
            several = len(drawn) <= (chart_look.hues(plot) if plot["colors"] else PRESET_LINES)
            if "map" in figure or space["ramp"] and not several:
                t["color"] = mixed(ramp(chart_look.ramp(space, figure.get("map")), rank.index(i) / (len(drawn) - 1)), "#000000", space["ramp_shade"])
            else:
                t["color"] = chart_look.series(plot, preset, i if several else 0)
        runs, run = [], []
        for p in t["points"]:
            if p["y"] is None:
                run = []
                continue
            outside += not sx.holds(p["x"])
            if not run:
                runs.append(run := [])
            run.append((sx.at(p["x"]), 1. if cut and p["x"] == 1 and p["y"] > sz.high else sz.at(p["y"])))
        shown = [p for p in t["points"] if p["y"] is not None and sx.holds(p["x"])]
        t["dots"] = [(sx.at(p["x"]), sz.at(p["y"]), bar_scale.at(p["c"]) if p.get("c") is not None else None, p["open"]) for p in shown] if dots else []
        t["open"] = [] if dots else [(sx.at(p["x"]), sz.at(p["y"])) for p in shown if p["open"]]
        # the spikes of a spectrum: (order's place, height in shares, does it run out of the box)
        t["spikes"] = [(x, z, cut and abs(x - sx.at(1)) < 1e-9 and z == 1.) for run in runs for x, z in run if -1e-9 <= x <= 1 + 1e-9] if spectrum and lines else []
        t["runs"] = [] if spectrum or not lines else [part for run in runs if len(run) > 1 for part in cd.clip_line(cd.thin(run, 1.), (0., 0., 1., 1.))]
    if sum(len(t["dots"]) for t in drawn) > MOST_DOTS:
        raise ChartError(f"{sum(len(t['dots']) for t in drawn)} 个圆点画不清（最多 {MOST_DOTS} 个）：波形用 mark: line")
    counted = above_limit(figure, [(p["x"], p["y"], t["at"]) for t in drawn for p in t["points"] if p["y"] is not None and sx.holds(p["x"])])
    if counted and (beyond := above_limit(figure, [(p["x"], p["y"], t["at"]) for t in drawn for p in t["points"] if p["y"] is not None and not sx.holds(p["x"])])["count"]):
        counted["outside_range"] = beyond
    cutting = strips(ruled, sx, sz, box.toward[0])
    named_tags = tags(figure, f, chart_look.series(plot, preset, 0), _covered(box, drawn, cutting), prof.font_pt, plot)
    values = [{"at": t["at"], "drawn": sum(p["y"] is not None for p in t["points"]), "min": min(p["y"] for p in t["points"] if p["y"] is not None),
               "max": max(p["y"] for p in t["points"] if p["y"] is not None),
               **({k: t["origin"][k] for k in ("thd", "cycles", "fundamental_hz", "fundamental_rms", "window_s", "warnings") if k in t["origin"]} if spectrum else {})}
              for t in drawn]
    used: dict[str, list[str]] = {}
    for trace in traces:
        table = tables[trace["data"]]
        for c in (x_axis["column"], trace.get("column") or z_axis["column"], *(trace.get("where") or {})):
            if table.find(c) not in used.setdefault(trace["data"], []):
                used[trace["data"]].append(table.find(c))
        if spectrum:
            used[trace["data"]] = ["order", "rms", "percent"]
        if tint and "column" in tint and table.find(tint["column"]) not in used[trace["data"]]:
            used[trace["data"]].append(table.find(tint["column"]))
    return {**_page(f, high), "kind": "waterfall", "style": style, "frame": f, "traces": [drawn[i] for i in near], "spectrum": spectrum, "font_pt": prof.font_pt, "keys": keys,
            "bar": bar, "ramp": chart_look.ramp(space, figure.get("map")), "fill": figure.get("fill", space["fill"]), "mark": mark, "cut": cutting, "tags": named_tags, "spike": wide, "cut_fundamental": cut,
            "orders": (round(min(span)), round(max(span))) if spectrum else None,
            "used": used, "words": [*names, *(str(p) for p in named), *(k["text"] for k in keys), *([bar["title"]] if bar else []), *(t["text"] for t in named_tags)], "labels": label, "view": f["view"],
            "found": {"traces": values, "at_unit": unit, "x_unit": x_unit, "unit": z_unit, **({"not_drawn": empty} if empty else {}), **({"outside_range": outside} if outside else {}),
                      **({"cut_at_top": [1]} if cut else {}), **({"above_limit": counted} if counted else {}), **_untold(named_tags),
                      **({"unconfirmed_drawn": count} if count else {}), **({"left_out": left_out} if left_out else {})}}


def waterfall_tex(v: dict) -> list[str]:
    """The traces from the back to the front; with a limit, strip by strip as in ``surface_tex``."""
    box, way, style = v["frame"]["box"], v["frame"]["box"].toward[0], v["style"]
    plot, space = style["plot"], style["space"]
    pale = lambda color, kept: mixed(color, "#ffffff", 1 - kept)
    out = frame_tex(v["frame"], style) + [cd.color("dotedge", space["dot_edge"]), cd.color("over", pale(plot["limit_color"], space["over_tint"])),
                                          cd.color("sheet", space["sheet_color"]), cd.color("sheetedge", space["sheet_edge"])]
    if v["bar"]:
        out += [cd.color(f"c{k}", ramp(v["ramp"], (k + .5) / LEVELS)) for k in range(LEVELS)]
    paper = lambda part: cd.polyline([box.at(*p[:3]) for p in part])

    def draw(t, strip, above):
        parted = strip["limit"] is not None or len(v["cut"]) > 1
        clip = lambda part, closed=False: _within(part, strip, above, closed) if parted else part
        mine = lambda x: not parted or strip["low"] <= x < strip["high"] or x >= strip["high"] == 1
        y, out = t["y"], []
        if t["spikes"]:
            if not above and (foot := clip([(0., y, 0.), (1., y, 0.)])):
                out.append(rf"\draw[draw=frame,line width={space['base_pt']:g}pt] {paper(foot)};")
            for x, z, cut in sorted(t["spikes"], key=lambda s: -s[0] * way):
                if z * math.hypot(*box.ez) < .012 or not mine(x):
                    continue
                w = v["spike"]
                shape = [(x - w, y, 0.), (x - w, y, 1.), (x + w, y, 1.), (x + w, y, 0.)] if cut else [(x - w, y, 0.), (x, y, z), (x + w, y, 0.)]
                keep = lambda part, closed: part if above is None else _side(part, 2, strip["limit"], 1 if above else -1, closed)
                body = keep(shape, True)
                if len(body) < 3:
                    continue
                out.append(rf"\fill[{'over' if above else 'body'}] {paper(body)} -- cycle;")
                for side in ((shape[:2], shape[2:]) if cut else (shape,)):
                    # the two flanks of a spike are cut apart by a limit
                    flanks = [side] if above is None or cut else [side[:2], side[1:]]
                    flanks = [f for f in (keep(list(f), False) for f in flanks) if len(f) > 1]
                    out += [rf"\draw[draw=frame,line width={space['spike_pt']:g}pt,line join=round,line cap=round] {paper(f)};" for f in flanks]
        for run in t["runs"]:
            line = [(x, y, z) for x, z in run]
            if v["fill"] and (sheet := clip([*line, (run[-1][0], y, 0.), (run[0][0], y, 0.)], True)):
                out.append(rf"\fill[curtain,opacity={space['fill_opacity']:g}] {paper(sheet)} -- cycle;")
            for part in (_parts(line, strip, above) if parted else [line]):
                out.append(rf"\draw[draw={'limit' if above else 'trace'},line width={space['trace_pt']:g}pt,line join=round,line cap=round] {paper(part)};")
        for x, z, c, open_ in sorted(t["dots"], key=lambda d: -d[0] * way):
            if mine(x) and (above is None or (z > strip["limit"]) == above):
                a, b = box.at(x, y, z)
                fill = "white" if open_ or c is None and v["bar"] else f"c{min(int(c * LEVELS), LEVELS - 1)}" if v["bar"] else "body"
                out.append(rf"\filldraw[draw={'limit' if above else 'dotedge'},fill={fill},line width={plot['limit_pt'] if above else space['dot_edge_pt']:g}pt] ({a:.4f},{b:.4f}) circle[radius={space['dot_mm'] / 20:g}cm];")
        out += [cd.marker("circle", *box.at(x, y, z), plot["marker_mm"] / 20 * SIGN, plot["open_pt"], ink="trace", hollow=True) for x, z in t["open"]
                if mine(x) and (above is None or (z > strip["limit"]) == above)]
        return [cd.color("trace", t["color"]), cd.color("body", pale(t["color"], space["spike_tint"])), cd.color("curtain", pale(t["color"], space["fill_tint"])), *out] if out else []

    for number, strip in enumerate(v["cut"]):
        below = None if strip["limit"] is None else False
        for t in v["traces"]:
            out += ([f"% trace at {t['at']}"] if number == 0 else []) + draw(t, strip, below)
        if below is False:
            sheet, riser = sheet_tex(box, v["cut"], number, [t["y"] for t in v["traces"]], style)
            out += [*sheet, *(line for t in v["traces"] for line in draw(t, strip, True)), *riser]
    out += axes_tex(v["frame"], v["font_pt"], plot) + tags_tex(v["tags"], v["font_pt"], plot)
    return out + (_bar_tex(v["frame"], v["bar"], v["font_pt"], style) if v["bar"] else [])


def _parts(line: list[tuple], strip: dict, above: bool | None) -> list[list[tuple]]:
    """What of a line lies in a strip and above or below its limit, piece by piece."""
    out = []
    for a, b in zip(line, line[1:]):
        piece = _within([a, b], strip, above, closed=False)
        if len(piece) < 2:
            continue
        if out and out[-1][-1] == piece[0]:
            out[-1].append(piece[1])
        else:
            out.append(piece[:2])
    return out


# ---------------------------------------------------------------- the calls of data_figure
def prepare(figure: dict, tables: dict[str, Table], prof, preset, look: dict) -> dict:
    return (prepare_waterfall if figure["kind"] == "waterfall" else prepare_surface)(figure, tables, prof, preset, look)


def tex(v: dict) -> str:
    from .waveform_insets import CJK_FONTS
    out = [r"\begin{tikzpicture}[x=1cm,y=1cm]"]
    if v["wide"]:
        out.append(CJK_FONTS)
    out.append(rf"\path[use as bounding box] ({-v['left_cm']:.4f},{-v['total_cm']:.4f}) rectangle ({v['width_cm'] + v['right_cm']:.4f},{v['top_cm']:.4f});")
    out += (waterfall_tex if v["kind"] == "waterfall" else surface_tex)(v)
    for i, key in enumerate(v["keys"]):
        out.append(cd.color(f"key{i}", key["ink"]))
        out += cd.key_tex(key, -v["left_cm"] + .1 + key["at"][0], v["head_y"] + key["at"][1], f"key{i}", v["style"]["plot"])
    return "\n".join([*out, r"\end{tikzpicture}"])


def words(v: dict) -> list[str]:
    return v["words"]


def summary(v: dict) -> dict:
    return v["found"]


def caption(v: dict) -> dict:
    name, found = v["labels"], v["found"]
    if v["kind"] == "waterfall":
        return _waterfall_caption(v)
    gone = len(found.get("left_out", ())) + len(found.get("not_run", ()))
    en = f"{name['z']} over {name['x']} and {name['y']} ({found['drawn']} simulated points, joined by straight lines)"
    zh = f"{name['z']} 随 {name['x']}、{name['y']} 的变化（{found['drawn']} 个仿真点，点与点之间直线相连）"
    en, zh = en + _further(v)[0], zh + _further(v)[1]
    if gone:
        en += f". {'Crosses' if gone > 1 else 'Cross'}: {gone} grid point{'s' if gone > 1 else ''} without a settled reading"
        zh += f"。叉号：{gone} 个网格点没有稳定的读数"
        if covered := found.get("crosses_covered"):
            en += f", {covered} of them hidden by the surface"
            zh += f"，其中 {covered} 个被曲面挡住"
    return {**({} if _wide(name.values()) else {"en": en + "."}), "zh": zh + "。"}


def _further(v: dict) -> tuple[str, str]:
    """What the colours, the limit and the open signs of a figure mean, for its caption."""
    found, en, zh = v["found"], "", ""
    if color := v["labels"].get("color"):
        en, zh = f". Colour: {color}", f"。颜色表示 {color}"
    if above := found.get("above_limit"):
        n, red = above["count"], v["style"]["plot"]["limit_color"] == chart_look.SECTIONS["plot"][1]["limit_color"].default
        said = f", {'in red' if red else 'in the colour of its line'}"
        en += f". Stepped sheet: limit; {f'{n} values above it{said}' if n > 1 else f'one value above it{said}' if n else 'no value above it'}"
        zh += f"。台阶面是限值，{f'超过它的 {n} 个值画成' + ('红色' if red else '限值线的颜色') if n else '图里没有值超过它' if above.get('outside_range') else '没有值超过它'}"
        if beyond := above.get("outside_range"):
            en += f", and {beyond} more outside the range shown"
            zh += f"，另有 {beyond} 个超过它的值在横轴范围以外，没有画出"
    if found.get("unconfirmed_drawn"):
        en += f". Open signs: {found['unconfirmed_drawn']} readings not yet confirmed"
        zh += f"。空心点 {found['unconfirmed_drawn']} 个读数待确认"
    return en, zh


def _fundamental(v: dict, language: str) -> str:
    share, first = v["spectrum"]["scale"] == "percent", v["orders"][0]
    if v["cut_fundamental"]:
        said = ("; the fundamental" + (" (100 %)" if share else "") + " is cut at the top of the box", "；基波" + ("（100 %）" if share else "") + "超出图框，在顶端截断")
    else:
        said = ("; the fundamental (100 %) is not drawn", "；基波（100 %）没有画出") if first == 2 and share else ("", "")
    return said[language == "zh"]


def _waterfall_caption(v: dict) -> dict:
    name, found, spectrum = v["labels"], v["found"], v["spectrum"]
    values = [str(t["at"]) if isinstance(t["at"], str) else f"{t['at']:g}" for t in found["traces"]]
    unit = f" {found['at_unit']}" if found["at_unit"] else ""
    over = f" for {name['y']} = {', '.join(values)}{unit}" if name["y"] else f" of {', '.join(values)}"
    zh_over = f"{name['y']} = {'、'.join(values)}{unit}" if name["y"] else "、".join(values)
    if spectrum:
        first, last = v["orders"]
        thd = [f"{t['thd'] * 100:.3g} %" for t in found["traces"]]
        en = f"Harmonics {first} to {last}{over}; THD = {', '.join(thd)}" + _fundamental(v, "en")
        zh = f"{zh_over} 时的 {first}～{last} 次谐波，THD = {'、'.join(thd)}" + _fundamental(v, "zh")
        if weak := [str(t["at"]) if isinstance(t["at"], str) else f"{t['at']:g}" for t in found["traces"] if t.get("warnings")]:
            en += f". The window of {', '.join(weak)}{unit} is too short or incomplete for a verdict"
            zh += f"。{'、'.join(weak)}{unit} 的取样窗达不到判定要求，只供观察"
    else:
        en, zh = f"{name['z']} over {name['x']}{over}", f"{zh_over} 时 {name['z']} 随 {name['x']} 的变化"
    en, zh = en + _further(v)[0], zh + _further(v)[1]
    if found.get("not_drawn"):
        gone = [str(p) if isinstance(p, str) else f"{p:g}" for p in found["not_drawn"]]
        en += f". No trace for {', '.join(gone)}{unit}: too few settled readings"
        zh += f"。{'、'.join(gone)}{unit} 没有画：稳定的读数不够"
    if found.get("left_out"):
        en += f". {len(found['left_out'])} points without a settled or confirmed reading are left out"
        zh += f"。{len(found['left_out'])} 个点没有稳定或确认的读数，未画出"
    return {**({} if _wide([*name.values(), *values]) else {"en": en + "."}), "zh": zh + "。"}
