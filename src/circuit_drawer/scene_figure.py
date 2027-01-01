"""The scene figure of a paper (Fig. 1): the real station, the converter enlarged as symbols, the power paths.

A language model draws it.  It writes a table of parts, wires, power bands and words in millimetres on paper; the
program sets it with TikZ, measures every word in the finished page and answers with the picture and what is wrong
with it: words that touch a line or each other, wires that end nowhere, power that does not add up, numbers without
a source, two bands that print alike in grey.  No image model takes part and nothing leaves the computer.

The table is ``circuit-drawer.scene/1``; ``scene_guide.py`` explains it to the model.
"""
from __future__ import annotations

from copy import copy
from dataclasses import dataclass, field, replace
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import tempfile

from . import written_numbers
from .scene_shapes import (GREYS, HEX, Inks, Mark, SceneError, closed, flat, inside, light, mark, mark_tex, moved, need, number,
                           path_tex, rectangle, rgb, tikz)

FORMAT = "circuit-drawer.scene/1"
PARTS_FORMAT = "circuit-drawer.scene-parts/1"
RECEIPT_FORMAT = "circuit-drawer.scene-figure/1"
LIBRARY = Path(__file__).parent / "scene_library" / "parts.json"
FOLDER = "scene-figures"
KEYS = {"format", "title", "size_mm", "colors", "mm_per_unit", "power_unit", "guides", "libraries", "parts", "numbers", "losses", "look", "draw"}
ITEMS = {  # the word that says what an item is: the other fields it takes
    "part": {"id", "at", "width", "height", "scale", "flip", "color"},
    "panel": {"id", "title", "note"},
    "callout": {"span"},
    "wire": {"id", "w", "color", "round", "sag", "dash", "core", "arrow"},
    "flow": {"id", "power", "from", "to", "color", "label", "marks", "tip", "source"},
    "head": {"over", "length"},
    "text": {"at", "size", "anchor", "bold", "color"},
    "total": {"at", "size", "anchor", "bold", "color"},
}
MARKS = ("d", "rect", "circle", "ellipse")
COLUMN_MM, PAGE_MM, HIGHEST_MM = 88.9, 181.0, 230.0
MIN_PT, MAX_PT = 7.0, 14.0
MAX_ITEMS, MAX_MARKS = 400, 1500
CLEAR = .12                     # how far a stroke may reach into a word's box before it touches the letters, mm
TOUCH, NEAR = .15, .6           # an end this close to a wire is joined to it; this close but not joined is a slip
LEAST_GREY = .08                # difference two bands need to be told apart in a black-and-white print
PLACE = re.compile(r"([A-Za-z]\w*)(?:\.(\w+))?\s*(?:([+-])\s*(\d+(?:\.\d+)?))?")
ID = re.compile(r"[A-Za-z]\w{0,30}")
SAID = re.compile(r"scene-text (\d+) ([\d.]+)pt,([\d.]+)pt,([\d.]+)pt")
MM_PER_TEXPT = 25.4 / 72.27


@dataclass
class Look:
    """How the enlarged views, the converter boxes and the words are finished; a reference picture may set it (``look``)."""
    panel: str | None = "panel"         # ground of an enlarged view; None = the paper
    border: str | None = None
    border_dash: str = "solid"
    border_pt: float = .8
    corner_mm: float = 1.2
    shadow: bool = True                 # under the views and the boxes
    title: str = "bold"                 # lettering of a view's title
    title_color: str = "ink"
    named: str = "normal"               # lettering of the words that carry a colour of the scene
    box_corner_mm: float = .5
    tag: str | None = None              # ground of the powers written on the bands
    tag_border: str | None = None
    tag_corner_mm: float = 1.0

    @classmethod
    def read(cls, raw, inks: Inks) -> Look:
        from .drawing_style import DASHES, LETTERING
        raw = {} if raw is None else raw
        need(isinstance(raw, dict), "look 须为对象")
        extra = sorted(set(raw) - set(cls.__dataclass_fields__))
        need(not extra, f"look 没有 {'、'.join(extra)}；可用 {'、'.join(cls.__dataclass_fields__)}")
        out = {}
        for key, value in raw.items():
            usual = getattr(cls, key)
            if key in ("title", "named", "border_dash"):
                known = DASHES if key == "border_dash" else LETTERING
                need(value in known, f"look.{key} 可用 {'、'.join(known)}")
            elif isinstance(usual, bool):
                need(isinstance(value, bool), f"look.{key} 须为 true 或 false")
            elif isinstance(usual, float):
                value = number(value, f"look.{key}", .2 if key == "border_pt" else 0, 6)
            elif value is not None and value not in GREYS:
                need(isinstance(value, str) and HEX.fullmatch(value), f"look.{key} 写 \"#rrggbb\"、灰色的名字或 null")
                inks.finish[f"look-{key}"] = value
                value = f"look-{key}"
            need(value is not None or key != "title_color", "look.title_color 不能为空")
            out[key] = value
        for key in ("panel", "tag"):
            need(out.get(key) is None or light(inks.solid(out[key], f"look.{key}")) >= .8, f"look.{key} 太深，上面的字看不清")
        return cls(**out)

    def boxed(self, part: Part, name: str) -> Part:
        """A converter box with the corners and the shadow of this look."""
        if not name.endswith("_box") or (self.shadow and self.box_corner_mm == .5):
            return part
        out = copy(part)
        shade = {"#CFD3D5"} if not self.shadow else set()
        out.raw = [{**m, "r": self.box_corner_mm} if "rect" in m and m.get("r") == .5 else m for m in part.raw if m.get("fill") not in shade]
        return out


@dataclass
class Text:
    index: int
    tex: str
    raw: str
    at: tuple[float, float]
    size: float
    anchor: str
    bold: bool
    color: str
    printed: bool = False       # the program wrote it from the power of a band
    style: str = "normal"
    box: tuple = ()


@dataclass
class Place:
    """Something with a name: where it is and where it can be joined."""
    box: tuple[float, float, float, float]
    anchors: dict
    joins: bool = True
    stands: bool = False
    shape: list = field(default_factory=list)       # its marks, to see whether an end really reaches it


@dataclass
class Flow:
    name: str
    points: list
    steps: list
    power: float
    width: float
    color: str
    source: str
    ends: tuple
    heading: tuple


@dataclass
class Scene:
    size: tuple[float, float]
    inks: Inks
    unit: str
    title: str
    ink: list = field(default_factory=list)         # (kind, thing, whose) in paint order
    texts: list = field(default_factory=list)
    flows: dict = field(default_factory=dict)
    places: dict = field(default_factory=dict)
    lines: list = field(default_factory=list)
    own: dict = field(default_factory=dict)         # parts it uses that are not the program's, as they were written
    numbers: dict = field(default_factory=dict)
    losses: dict = field(default_factory=dict)
    look: Look = field(default_factory=lambda: Look())
    notes: list = field(default_factory=list)


# ---- parts ---------------------------------------------------------------------------------------------------
class Part:
    def __init__(self, name: str, raw, where: str):
        need(isinstance(raw, dict), f"{where} 须为对象")
        extra = sorted(set(raw) - {"title", "origin", "anchors", "frame", "stands", "stretch", "marks"})
        need(not extra, f"{where} 没有 {'、'.join(extra)}；可用 title、origin、anchors、frame、stands、stretch、marks")
        need(isinstance(raw.get("marks"), list) and 0 < len(raw["marks"]) <= MAX_MARKS, f"{where}.marks 须为图形清单")
        self.name, self.raw, self.title = name, raw["marks"], str(raw.get("title") or name)
        self.stands = bool(raw.get("stands"))
        self.stretch = None if raw.get("stretch") is None else _two(raw["stretch"], f"{where}.stretch")
        self.rings = [flat(mark(self._toned(m, "ink"), Inks({}), f"{where}.marks[{i}]").steps) for i, m in enumerate(self.raw)]
        points = [p for rings in self.rings for ring in rings for p in ring]
        if raw.get("frame") is not None:
            x, y, w, h = _four(raw["frame"], f"{where}.frame")
            self.box = (x, y, x + w, y + h)
        else:
            self.box = (min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points))
        x0, y0, x1, y1 = self.box
        need(x1 > x0 and y1 > y0, f"{where} 没有大小")
        origin = raw.get("origin", [(x0 + x1) / 2, y1])
        self.origin = _two(origin, f"{where}.origin")
        anchors = raw.get("anchors") or {}
        need(isinstance(anchors, dict) and all(isinstance(k, str) and ID.fullmatch(k) for k in anchors), f"{where}.anchors 须为 {{名字: [x, y]}}")
        self.named = {k: _two(v, f"{where}.anchors.{k}") for k, v in anchors.items()}
        self.anchors = {**_edges(self.box), **self.named}

    @staticmethod
    def _toned(raw, color: str):
        """``tone`` and ``tone-tint`` stand for the colour the drawing gives this one."""
        if not isinstance(raw, dict):
            return raw
        pale = color if color in GREYS else color + "-tint"
        swap = {"tone": color, "tone-tint": "pale" if color in GREYS else pale}
        return {k: swap.get(v, v) if k in ("fill", "line") and isinstance(v, str) else v for k, v in raw.items()}

    def drawn(self, at, k: float, flip: bool, color: str, inks: Inks, where: str, longer: float = 0.) -> tuple[list[Mark], Place]:
        """``longer``: a part with a ``stretch`` zone grows by pulling its two ends apart; what is in the zone keeps its size."""
        ox, oy = self.origin
        pull = (lambda y: y) if not longer else lambda y: y - longer / 2 if y < self.stretch[0] else y + longer / 2 if y > self.stretch[1] else y
        place = lambda x, y: (at[0] + (ox - x if flip else x - ox) * k, at[1] + (pull(y) - oy) * k)
        wide = (self.box[2] - self.box[0]) * k
        marks = []
        for i, raw in enumerate(self.raw):
            m = mark(self._toned(raw, color), inks, f"{where} 的图形 {i}")
            if wide >= m.from_mm:
                marks.append(replace(m, steps=moved(m.steps, place), w=m.w * min(max(k, .55), 1.6) if k != 1 else m.w))
        corners = [place(*self.box[:2]), place(*self.box[2:])]
        box = (min(c[0] for c in corners), corners[0][1], max(c[0] for c in corners), corners[1][1])
        return marks, Place(box, {**_edges(box), **{n: place(*p) for n, p in self.named.items()}}, stands=self.stands, shape=marks)


def _edges(box) -> dict:
    x0, y0, x1, y1 = box
    x, y = (x0 + x1) / 2, (y0 + y1) / 2
    return {"left": (x0, y), "right": (x1, y), "top": (x, y0), "bottom": (x, y1), "centre": (x, y)}


def _two(raw, where: str) -> tuple[float, float]:
    need(isinstance(raw, (list, tuple)) and len(raw) == 2, f"{where} 须为 [x, y]")
    return number(raw[0], where), number(raw[1], where)


def _four(raw, where: str) -> tuple[float, float, float, float]:
    need(isinstance(raw, (list, tuple)) and len(raw) == 4, f"{where} 须为 [x, y, 宽, 高]")
    v = tuple(number(x, where) for x in raw)
    need(v[2] > 0 and v[3] > 0, f"{where} 的宽和高须大于零")
    return v


def library(raw=None, where: str = "零件库") -> dict[str, Part]:
    """The parts of a library file; the program's own without an argument."""
    if raw is None:
        raw = json.loads(LIBRARY.read_text(encoding="utf-8"))
    need(isinstance(raw, dict) and raw.get("format") == PARTS_FORMAT and isinstance(raw.get("parts"), dict),
         f"{where} 须写 \"format\": \"{PARTS_FORMAT}\" 和 parts")
    return {name: Part(name, part, f"{where}.{name}") for name, part in raw["parts"].items() if need(ID.fullmatch(name), f"{where} 的零件名 {name!r} 不合规") is None}


# ---- lines -----------------------------------------------------------------------------------------------------
def _rounded(points: list, r: float) -> list[tuple]:
    steps = [("M", *points[0])]
    for a, b, c in zip(points, points[1:], points[2:]):
        u, v = math.dist(a, b), math.dist(b, c)
        cut = min(r, u / 2, v / 2)
        if cut < 1e-6 or u < 1e-9 or v < 1e-9:
            steps.append(("L", *b))
            continue
        p = tuple(b[k] + (a[k] - b[k]) * cut / u for k in (0, 1))
        q = tuple(b[k] + (c[k] - b[k]) * cut / v for k in (0, 1))
        steps += [("L", *p), ("C", *(p[k] + (b[k] - p[k]) * .55 for k in (0, 1)), *(q[k] + (b[k] - q[k]) * .55 for k in (0, 1)), *q)]
    return [*steps, ("L", *points[-1])]


def _band(points: list, width: float, where: str) -> list[tuple]:
    """The middle line of a band: straight along x or y, an S curve between places that differ in both."""
    across = [abs(a[1] - b[1]) < 1e-6 or abs(a[0] - b[0]) < 1e-6 for a, b in zip(points, points[1:])]
    steps = [("M", *points[0])]
    for i, (a, b) in enumerate(zip(points, points[1:])):
        need(math.dist(a, b) > 1e-6, f"{where} 有两个重合的点")
        if across[i]:
            if i + 1 < len(across) and across[i + 1]:
                c = points[i + 2]
                turned = abs((b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])) > 1e-6
                need(not turned or min(math.dist(a, b), math.dist(b, c)) >= width, f"{where} 拐弯前后的直段比带子还窄，拉长一些")
            steps.append(("L", *b))
            continue
        beside = [j for j in (i - 1, i + 1) if 0 <= j < len(across) and across[j]]
        level = abs(points[beside[0]][1] - points[beside[0] + 1][1]) < 1e-6 if beside else abs(a[0] - b[0]) >= abs(a[1] - b[1])
        mx, my = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
        steps.append(("C", mx, a[1], mx, b[1], *b) if level else ("C", a[0], my, b[0], my, *b))
    out = [steps[0]]                    # square corners of a wide band are rounded about its inner edge
    for before, step, after in zip(steps, steps[1:], [*steps[2:], None]):
        if step[0] == "L" and after and after[0] == "L":
            a, b, c = before[-2:], step[-2:], after[-2:]
            u, v = math.dist(a, b), math.dist(b, c)
            if u > 1e-9 and v > 1e-9 and abs((b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])) > 1e-6:
                cut = min(width / 2 + .6, u / 2, v / 2)
                p = tuple(b[k] + (a[k] - b[k]) * cut / u for k in (0, 1))
                q = tuple(b[k] + (c[k] - b[k]) * cut / v for k in (0, 1))
                out += [("L", *p), ("C", *(p[k] + (b[k] - p[k]) * .55 for k in (0, 1)), *(q[k] + (b[k] - q[k]) * .55 for k in (0, 1)), *q)]
                continue
        out.append(step)
    return out


def _heading(points: list) -> tuple[float, float]:
    (x0, y0), (x1, y1) = points[-2:]
    if abs(y1 - y0) < 1e-6 or abs(x1 - x0) < 1e-6:
        return ((x1 > x0) - (x1 < x0), 0) if abs(y1 - y0) < 1e-6 else (0, (y1 > y0) - (y1 < y0))
    return (0, 0)


# ---- reading the table ---------------------------------------------------------------------------------------------
class _Reader:
    def __init__(self, raw: dict, open_library):
        need(isinstance(raw, dict), "scene 须为对象")
        extra = sorted(set(raw) - KEYS)
        need(not extra, f"scene 没有 {'、'.join(extra)}；可用 {'、'.join(sorted(KEYS))}")
        need(raw.get("format") == FORMAT, f"scene.format 须为 {FORMAT}")
        w, h = _two(raw.get("size_mm"), "size_mm")
        need(20 <= w <= PAGE_MM and 10 <= h <= HIGHEST_MM, f"size_mm 宽 20～{PAGE_MM:g}、高 10～{HIGHEST_MM:g}")
        self.raw = raw
        unit = raw.get("power_unit", "kW")
        need(unit in ("W", "kW", "MW"), "power_unit 可用 W、kW、MW")
        self.scene = Scene((w, h), Inks(raw.get("colors")), unit, str(raw.get("title") or ""))
        if min(abs(w - COLUMN_MM), abs(w - PAGE_MM)) > .3:
            self.scene.notes.append(f"宽 {w:g} mm 既不是单栏 {COLUMN_MM:g} 也不是双栏 {PAGE_MM:g}，放进论文会被缩放，字号跟着变")
        self.guides = {}
        for key, value in self._table("guides").items():
            need(isinstance(key, str) and ID.fullmatch(key), f"guides 的名字 {key!r} 不合规")
            self.guides[key] = number(value, f"guides.{key}")
        self.parts = library()
        files = raw.get("libraries") or []
        need(isinstance(files, list) and len(files) <= 8, "libraries 是零件文件的清单，最多 8 个")
        self.own = {}                   # parts that are not the program's: the finished table carries them with it
        for name in files:
            need(isinstance(name, str), "libraries 写零件文件的名字")
            held = open_library(name)
            self.parts |= library(held, name)
            self.own |= held["parts"]
        self.own |= self._table("parts")
        self.parts |= library({"format": PARTS_FORMAT, "parts": self._table("parts")}, "parts")
        self.scale = raw.get("mm_per_unit")
        for key, value in self._table("numbers").items():
            need(isinstance(value, str) and value.strip(), f"numbers 里 {key} 要写出处")
            self.scene.numbers[key] = value.strip()
        self.scene.losses = {k: number(v, f"losses.{k}", 0) for k, v in self._table("losses").items()}
        self.look = self.scene.look = Look.read(raw.get("look"), self.scene.inks)
        self.items = raw.get("draw")
        need(isinstance(self.items, list) and 0 < len(self.items) <= MAX_ITEMS, f"draw 是从下往上画的清单，1～{MAX_ITEMS} 项")

    def _table(self, key: str) -> dict:
        value = self.raw.get(key) or {}
        need(isinstance(value, dict), f"{key} 须为对象")
        return value

    # places
    def _lookup(self, text: str, where: str, axis: int | None):
        m = PLACE.fullmatch(text.strip())
        need(m, f"{where} 里的 {text!r} 看不懂；写数、辅助线名、零件编号.接线点，后面可加 +1.5")
        name, anchor, sign, shift = m.groups()
        shift = (-1 if sign == "-" else 1) * float(shift or 0)
        if anchor is None:
            need(axis is not None and name in self.guides, f"{where} 没有辅助线 {name}；guides 里有 {'、'.join(self.guides) or '（空）'}")
            return self.guides[name] + shift
        place = self.scene.places.get(name)
        need(place, f"{where} 没有编号 {name}；已有 {'、'.join(self.scene.places) or '（空）'}")
        need(anchor in place.anchors, f"{where}：{name} 没有接线点 {anchor}，有 {'、'.join(place.anchors)}")
        need(axis is not None or not shift, f"{where} 要偏移就分开写：[\"{name}.{anchor}+1\", \"{name}.{anchor}\"]")
        return place.anchors[anchor] if axis is None else place.anchors[anchor][axis] + shift

    def point(self, raw, where: str) -> tuple[float, float]:
        if isinstance(raw, str):
            return self._lookup(raw, where, None)
        need(isinstance(raw, (list, tuple)) and len(raw) == 2, f"{where} 须为 [x, y] 或 \"编号.接线点\"")
        return tuple(self._lookup(v, where, k) if isinstance(v, str) else number(v, where) for k, v in enumerate(raw))

    def points(self, raw, where: str) -> list:
        need(isinstance(raw, list) and 2 <= len(raw) <= 60, f"{where} 须为 2～60 个点")
        return [self.point(p, f"{where}[{i}]") for i, p in enumerate(raw)]

    # items
    def read(self) -> Scene:
        kinds = []
        for i, item in enumerate(self.items):
            need(isinstance(item, dict), f"draw[{i}] 须为对象")
            kind = [k for k in (*ITEMS, *MARKS) if k in item]
            need(len(kind) == 1, f"draw[{i}] 须恰好写 {'、'.join((*ITEMS, *MARKS))} 中的一种")
            if kind[0] in ITEMS:
                extra = sorted(set(item) - ITEMS[kind[0]] - kind_set(kind[0]))
                need(not extra, f"draw[{i}]（{kind[0]}）没有 {'、'.join(extra)}；可用 {'、'.join(sorted(ITEMS[kind[0]]))}")
            for key in ("id", "part", "color", "fill", "line", "core", "from", "to", "anchor", "dash", "arrow"):
                need(isinstance(item.get(key, ""), str) or item[key] is None and key in ("id", "fill", "line", "core", "dash", "arrow"),
                     f"draw[{i}].{key} 须为文字")
            need(all(isinstance(item.get(k) or [], list) for k in ("head", "total", "marks")), f"draw[{i}] 的 head、total、marks 须为清单")
            need(all(isinstance(n, str) for k in ("head", "total") for n in item.get(k) or []), f"draw[{i}] 的 head、total 写 flow 编号")
            kinds.append(kind[0])
        made, waiting = {}, [i for i, k in enumerate(kinds) if k in ("part", "panel", *MARKS)]
        while waiting:                  # a part may stand beside one that is written further down
            left, first = [], None
            for i in waiting:
                try:
                    made[i] = getattr(self, "_" + kinds[i] if kinds[i] not in MARKS else "_mark")(self.items[i], f"draw[{i}]")
                except SceneError as exc:
                    left.append(i)
                    first = first or exc
            if len(left) == len(waiting):
                raise first
            waiting = left
        for i, item in enumerate(self.items):
            if i in made:
                self.scene.ink += made[i]
            else:
                self.scene.ink += getattr(self, "_" + kinds[i])(item, f"draw[{i}]")
        need(sum(k == "mark" for k, _, _ in self.scene.ink) <= 6000, "图形太多，简化零件")
        used = {item["part"] for item, kind in zip(self.items, kinds) if kind == "part"}
        self.scene.own = {name: raw for name, raw in self.own.items() if name in used}
        return self.scene

    def _named(self, item, where: str, place: Place) -> str | None:
        name = item.get("id")
        if name is None:
            return None
        need(isinstance(name, str) and ID.fullmatch(name), f"{where}.id 须以字母开头，只含字母、数字和下划线")
        need(name not in self.scene.places and name not in self.guides, f"{where} 的编号 {name} 用了两次")
        self.scene.places[name] = place
        return name

    def _part(self, item, where: str):
        name = item["part"]
        need(name in self.parts, f"{where} 没有零件 {name}；有 {'、'.join(self.parts)}，也可以在 parts 里自己画")
        part = self.look.boxed(self.parts[name], name)
        given = [k for k in ("width", "height", "scale") if k in item]
        need(len(given) <= 1, f"{where} 的 width、height、scale 只写一个，零件按比例缩放，不能拉变形")
        x0, y0, x1, y1 = part.box
        k = {"width": lambda v: v / (x1 - x0), "height": lambda v: v / (y1 - y0), "scale": lambda v: v}[given[0]](
            number(item[given[0]], f"{where}.{given[0]}", .02, 400)) if given else 1.
        longer = 0.
        if part.stretch and given == ["height"]:
            longer, k = item["height"] - (y1 - y0), 1.
        color = item.get("color", "mid")
        self.scene.inks.solid(color, f"{where}.color")
        need(isinstance(item.get("flip", False), bool), f"{where}.flip 须为 true 或 false")
        marks, place = part.drawn(self.point(item.get("at"), f"{where}.at"), k, item.get("flip", False), color, self.scene.inks, name, longer)
        owner = self._named(item, where, place) or f"{name}（{where}）"
        self.scene.places.setdefault(owner, place)
        return [("mark", m, owner) for m in marks]

    def _mark(self, item, where: str):
        m = mark(item, self.scene.inks, where)
        points = [p for ring in flat(m.steps) for p in ring]
        box = (min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points))
        return [("mark", m, self._named(item, where, Place(box, _edges(box), shape=[m])))]

    def _panel(self, item, where: str):
        x, y, w, h = _four(item["panel"], f"{where}.panel")
        self._named(item, where, Place((x, y, x + w, y + h), _edges((x, y, x + w, y + h)), joins=False))
        look = self.look
        out = [("mark", Mark(rectangle(x + .45, y + .5, w, h, look.corner_mm), "shade", None, 0), None)] if look.shadow else []
        dash = None if look.border_dash == "solid" else look.border_dash
        if look.panel or look.border:
            out.append(("mark", Mark(rectangle(x, y, w, h, look.corner_mm), look.panel, look.border, look.border_pt if look.border else 0, dash), None))
        if item.get("title"):
            out.append(self._word(item["title"], (x + 1.8, y + 3.6), {"style": look.title, "anchor": "start", "color": look.title_color}, f"{where}.title"))
        if item.get("note"):
            out.append(self._word(item["note"], (x + w - 1.8, y + 3.6), {"size": 7, "anchor": "end", "color": "mid"}, f"{where}.note"))
        return out

    def _callout(self, item, where: str):
        """The pale wedge from a device to its enlarged view."""
        pair = item["callout"]
        need(isinstance(pair, list) and len(pair) == 2 and all(isinstance(p, str) and p in self.scene.places for p in pair),
             f"{where}.callout 写 [设备编号, 放大图编号]")
        a, b = (self.scene.places[p].box for p in pair)
        axis = 1 if b[3] <= a[1] or a[3] <= b[1] else 0
        need(axis or b[2] <= a[0] or a[2] <= b[0], f"{where} 的设备和放大图叠在一起")
        after = b[axis] >= a[axis + 2]
        near, far = a[axis + 2] if after else a[axis], b[axis] if after else b[axis + 2]
        side = 1 - axis
        lo, hi = a[side], a[side + 2]
        grow = (hi - lo) * .8
        span = item.get("span") or [max(b[side] + 1, lo - grow), min(b[side + 2] - 1, hi + grow)]
        s, e = _two(span, f"{where}.span")
        need(b[side] <= s < e <= b[side + 2], f"{where}.span 超出放大图的边")
        corners = [(lo, near), (s, far), (e, far), (hi, near)]
        if not axis:
            corners = [(v, u) for u, v in corners]
        if self.look.border:                # the two edges of the view, drawn on to the device
            dash = None if self.look.border_dash == "solid" else self.look.border_dash
            return [("mark", Mark([("M", *p), ("L", *q)], None, self.look.border, self.look.border_pt, dash), None)
                    for p, q in ((corners[0], corners[1]), (corners[3], corners[2]))]
        return [("mark", Mark([("M", *corners[0]), *(("L", *c) for c in corners[1:]), ("Z",)], self.wedge(), None, 0), None)]

    def wedge(self) -> str:
        """The ground of an enlarged view, a little darker."""
        if self.look.panel in (None, "panel"):
            return "#ECECE8"
        name = "look-wedge"
        self.scene.inks.finish[name] = "#" + "".join(f"{round(c * .955):02X}" for c in rgb(self.scene.inks.solid(self.look.panel, "look.panel")))
        return name

    def _wire(self, item, where: str):
        points = self.points(item["wire"], f"{where}.wire")
        need(all(math.dist(a, b) > 1e-6 for a, b in zip(points, points[1:])), f"{where} 有两个重合的点")
        color, w = item.get("color", "ink"), number(item.get("w", .7), f"{where}.w", .2, 6)
        self.scene.inks.solid(color, f"{where}.color")
        if item.get("sag") is not None:
            need(len(points) == 2, f"{where}.sag 只用于两点之间下垂的电缆")
            (x0, y0), (x1, y1), sag = *points, number(item["sag"], f"{where}.sag", 0, 100)
            low = max(y0, y1) + sag
            steps = [("M", x0, y0), ("C", x0 + (x1 - x0) * .12, low, x1 - (x1 - x0) * .3, low, x1, y1)]
        else:
            steps = _rounded(points, number(item.get("round", 0), f"{where}.round", 0, 50))
        need(item.get("dash") in (None, "dashed", "dotted"), f"{where}.dash 可用 dashed、dotted")
        need(item.get("arrow") in (None, "end", "both"), f"{where}.arrow 可用 end、both")
        out = [("wire", (Mark(steps, None, color, w, item.get("dash")), item.get("arrow")), where)]
        if item.get("core") is not None:
            self.scene.inks.solid(item["core"], f"{where}.core")
            out.append(("mark", Mark(steps, None, item["core"], max(w * .35, .3)), None))
        self.scene.lines.append((item.get("id") or where, points, flat(steps)[0], w))
        return out

    def _flow(self, item, where: str):
        need(self.scale is not None, "有 flow 时先写 mm_per_unit：每 1 个功率单位画多少毫米宽")
        scale = number(self.scale, "mm_per_unit", 1e-4, 100)
        power = number(item.get("power"), f"{where}.power", 1e-6, 1e6)
        ends = tuple(item.get(k) for k in ("from", "to"))
        need(all(isinstance(e, str) and e.strip() for e in ends), f"{where} 要写功率从哪来（from）、到哪去（to）")
        need(isinstance(item.get("source"), str) and item["source"].strip(), f"{where}.source 写这个功率的出处")
        color = item.get("color")
        need(color in self.scene.inks.named, f"{where}.color 用 colors 里的一种：{'、'.join(self.scene.inks.named) or '（先写 colors）'}")
        name = item.get("id") or f"flow{len(self.scene.flows) + 1}"
        need(isinstance(name, str) and ID.fullmatch(name) and name not in self.scene.flows, f"{where}.id 重复或不合规")
        points = self.points(item["flow"], f"{where}.flow")
        width = power * scale
        need(width <= 40, f"{where} 画出来有 {width:.1f} mm 宽，减小 mm_per_unit")
        steps = _band(points, width, where)
        flow = Flow(name, points, steps, power, width, color, item["source"].strip(), ends, _heading(points))
        self.scene.flows[name] = flow
        if width < .5:
            self.scene.notes.append(f"{name} 只有 {width:.2f} mm 宽，印出来看不清；加大 mm_per_unit，或改用细线说明这一路很小")
        out = [("band", flow, name)]
        if item.get("tip"):
            out += self._head({"head": [name]}, where)
        for i, raw in enumerate(item.get("marks") or []):
            out.append(self._chevron(flow, self.point(raw, f"{where}.marks[{i}]"), f"{where}.marks[{i}]"))
        if item.get("label") is not None:
            out.append(self._word(self.amount(power), self.point(item["label"], f"{where}.label"), {"size": 7}, where, printed=True))
        return out

    def amount(self, power: float) -> str:
        return f"{power:.4g} {self.scene.unit}"

    def _chevron(self, flow: Flow, at, where: str):
        for a, b in zip(flow.points, flow.points[1:]):
            level = abs(a[1] - b[1]) < 1e-6
            if (level or abs(a[0] - b[0]) < 1e-6) and min(a[0], b[0]) - 1e-6 <= at[0] <= max(a[0], b[0]) + 1e-6 \
                    and min(a[1], b[1]) - .3 <= at[1] <= max(a[1], b[1]) + .3:
                h = min(flow.width * .45, 2.2)
                s = 1 if (b[0] > a[0] if level else b[1] > a[1]) else -1
                x, y = (at[0], a[1]) if level else (a[0], at[1])
                tip = [(x - s * h * .28, y - h / 2), (x + s * h * .28, y), (x - s * h * .28, y + h / 2)] if level else \
                    [(x - h / 2, y - s * h * .28), (x, y + s * h * .28), (x + h / 2, y - s * h * .28)]
                return ("mark", Mark([("M", *tip[0]), ("L", *tip[1]), ("L", *tip[2])], None, "white", 1.), None)
        raise SceneError(f"{where} 不在带子的直段上")

    def _head(self, item, where: str):
        """One arrow head for bands that arrive side by side, each in its own colour."""
        names = item["head"]
        need(isinstance(names, list) and names and all(n in self.scene.flows for n in names),
             f"{where}.head 写前面画过的 flow 编号：{'、'.join(self.scene.flows) or '（还没有）'}")
        flows = [self.scene.flows[n] for n in names]
        d = flows[0].heading
        need(d != (0, 0) and all(f.heading == d for f in flows), f"{where} 的带子末段须是直段，而且朝同一个方向")
        n = (abs(d[1]), abs(d[0]))
        along = lambda p: p[0] * d[0] + p[1] * d[1]
        off = lambda p: p[0] * n[0] + p[1] * n[1]
        flows.sort(key=lambda f: off(f.points[-1]))
        front = along(flows[0].points[-1])
        need(all(abs(along(f.points[-1]) - front) < .06 for f in flows), f"{where} 的带子没有停在同一条线上")
        for a, b in zip(flows, flows[1:]):
            gap = off(b.points[-1]) - b.width / 2 - off(a.points[-1]) - a.width / 2
            need(abs(gap) < .06, f"{where}：{a.name} 和 {b.name} 的末端应当紧贴，现在差 {gap:+.2f} mm；"
                 f"{b.name} 的末点移到离 {a.name} {(a.width + b.width) / 2:.3f} mm")
        lo, hi = off(flows[0].points[-1]) - flows[0].width / 2, off(flows[-1].points[-1]) + flows[-1].width / 2
        half = (hi - lo + number(item.get("over", 2.8), f"{where}.over", .5, 20)) / 2
        length = number(item.get("length", half * 1.04), f"{where}.length", .5, 40)
        mid = (lo + hi) / 2
        at = lambda u, s: tuple(d[k] * (front - .03 + s) + n[k] * (mid + u) for k in (0, 1))
        reach = lambda u: length * (1 - abs(u) / half)
        cuts = [-half, *(off(f.points[-1]) + f.width / 2 - mid for f in flows[:-1]), half]
        out = []
        for f, u, v in zip(flows, cuts, cuts[1:]):
            ring = [at(u, 0), at(u, reach(u)), *([at(0, length)] if u < 0 < v else []), at(v, reach(v)), at(v, 0)]
            out.append(("mark", Mark([("M", *ring[0]), *(("L", *p) for p in ring[1:]), ("Z",)], f.color + "-tint", None, 0), None))
        return out

    def _word(self, raw, at, look: dict, where: str, printed: bool = False):
        from .free_text import words
        try:
            tex = words(raw, where)
        except ValueError as exc:
            raise SceneError(str(exc)) from None
        size = number(look.get("size", 8), f"{where}.size", 1, 40)
        need(MIN_PT <= size <= MAX_PT, f"{where} 的字号 {size:g} pt 须在 {MIN_PT:g}～{MAX_PT:g}")
        need(look.get("anchor", "middle") in ("start", "middle", "end"), f"{where}.anchor 可用 start、middle、end")
        color = look.get("color", "ink")
        shown = self.scene.inks.solid(color, f"{where}.color")
        need(light(shown) <= .5, f"{where} 的字用 {color} 太浅，印出来看不清")
        text = Text(len(self.scene.texts), tex, raw, at, size, look.get("anchor", "middle"), bool(look.get("bold")), shown, printed,
                    look.get("style") or ("bold" if look.get("bold") else self.look.named if color in self.scene.inks.named else "normal"))
        self.scene.texts.append(text)
        return ("text", text, None)

    def _text(self, item, where: str):
        return [self._word(item["text"], self.point(item.get("at"), f"{where}.at"), item, where)]

    def _total(self, item, where: str):
        names = item["total"]
        need(isinstance(names, list) and names and all(n in self.scene.flows for n in names), f"{where}.total 写前面画过的 flow 编号")
        power = sum(self.scene.flows[n].power for n in names)
        return [self._word(self.amount(power), self.point(item.get("at"), f"{where}.at"), item, where, printed=True)]


def kind_set(kind: str) -> set:
    return {kind}


# ---- setting -----------------------------------------------------------------------------------------------------
def _wire_tex(m: Mark, arrow: str | None, inks: Inks) -> str:
    from .drawing_style import dash, head
    options = [f"draw={tikz(inks.solid(m.line, 'line'))}", f"line width={m.w:.3g}pt", *([dash(m.dash, m.w)] if m.dash else [])]
    if m.w > 1.5:                       # a cable ends flush with what it enters
        options.append("line cap=butt")
    if arrow:
        tip = head("triangle", 3.2 + 1.6 * m.w)
        options.insert(0, f"{{{tip}}}-{{{tip}}}" if arrow == "both" else f"-{{{tip}}}")
    return rf"\path[{', '.join(options)}] {path_tex(m.steps)};" + "\n"


def tex_of(scene: Scene) -> str:
    """The page, with a line in the log for every word saying how large it came out."""
    from .geometry import has_wide
    from .mode_sheet import document
    w, h = scene.size
    cut = {"normal": "", "bold": r"\bfseries ", "italic": r"\itshape ", "bold-italic": r"\bfseries\itshape "}
    said = lambda t: rf"\fontsize{{{t.size:g}}}{{{t.size * 1.2:g}}}\selectfont {cut[t.style]}{t.tex}"
    look = scene.look
    tag = ", ".join([f"fill={tikz(scene.inks.solid(look.tag, 'look.tag'))}", f"rounded corners={look.tag_corner_mm:g}mm",
                     *([f"draw={tikz(scene.inks.solid(look.tag_border, 'look.tag_border'))}", "line width=.4pt"] if look.tag_border else [])]) if look.tag else ""
    # measured before the picture begins: inside it TikZ sets boxes without a font
    out = [rf"\setbox0=\hbox{{{said(t)}}}\typeout{{scene-text {t.index} \the\wd0,\the\ht0,\the\dp0}}%" "\n" for t in scene.texts]
    out += [r"\begin{tikzpicture}[x=1mm, y=-1mm, line cap=round, line join=round, inner sep=0pt, outer sep=0pt]" "\n"
           rf"\path[use as bounding box] (0,0) rectangle ({w:g},{h:g});" "\n" rf"\clip (0,0) rectangle ({w:g},{h:g});" "\n"]
    for kind, thing, _ in scene.ink:
        if kind == "mark":
            out.append(mark_tex(thing, scene.inks))
        elif kind == "wire":
            out.append(_wire_tex(*thing, scene.inks))
        elif kind == "band":
            out.append(rf"\path[draw={tikz(scene.inks.tints[thing.color + '-tint'])}, line width={thing.width:.4f}mm, line cap=butt] "
                       + path_tex(thing.steps) + ";\n")
        else:
            anchor = {"start": "base west", "middle": "base", "end": "base east"}[thing.anchor]
            if tag and thing.printed:       # its ground stands round the word, which stays where it was
                out.append(rf"\node[anchor={anchor}, inner sep=0pt] (tagged) at ({thing.at[0]:.3f},{thing.at[1]:.3f}) {{\phantom{{{said(thing)}}}}};"
                           rf"\path[{tag}] ([xshift=-.6mm,yshift=.45mm]tagged.north west) rectangle ([xshift=.6mm,yshift=-.45mm]tagged.south east);" "\n")
            out.append(rf"\node[anchor={anchor}, text={tikz(thing.color)}] at ({thing.at[0]:.3f},{thing.at[1]:.3f}) {{{said(thing)}}};" "\n")
    out.append("\\end{tikzpicture}\n")
    body = "".join(out)
    page = document(body, {"text": {"size_pt": 8, "family": "times"}}, cjk=any(has_wide(t.raw) for t in scene.texts))
    return re.sub(r"\\documentclass\[border=[^\]]*\]", r"\\documentclass[border=0pt]", page, count=1)


def measured(scene: Scene, log: str) -> None:
    """Every word's box on the page, from what TeX said about it."""
    sizes = {int(i): tuple(float(v) * MM_PER_TEXPT for v in size) for i, *size in SAID.findall(log)}
    for t in scene.texts:
        need(t.index in sizes, "没有从 LaTeX 日志里读到文字的大小")
        w, up, down = sizes[t.index]
        x = t.at[0] - {"start": 0, "middle": w / 2, "end": w}[t.anchor]
        t.box = (x, t.at[1] - up, x + w, t.at[1] + down)


# ---- judging ------------------------------------------------------------------------------------------------------
def _hits(box, a, b) -> bool:
    """Whether the segment a-b passes through the box."""
    x0, y0, x1, y1 = box
    lo, hi = 0., 1.
    for p, q, low, high in ((a[0], b[0], x0, x1), (a[1], b[1], y0, y1)):
        if abs(q - p) < 1e-12:
            if not low < p < high:
                return False
            continue
        s, t = sorted(((low - p) / (q - p), (high - p) / (q - p)))
        lo, hi = max(lo, s), min(hi, t)
    return lo < hi


def _near(p, a, b) -> float:
    d = (b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2
    t = 0 if d == 0 else min(max(((p[0] - a[0]) * (b[0] - a[0]) + (p[1] - a[1]) * (b[1] - a[1])) / d, 0), 1)
    return math.dist(p, (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))


def _outside(p, place: Place) -> float:
    """How far a point is from what is drawn of a part; 0 within a filled shape of it."""
    x0, y0, x1, y1 = place.box
    far = math.hypot(max(x0 - p[0], 0, p[0] - x1), max(y0 - p[1], 0, p[1] - y1))
    if far > NEAR:
        return far
    out = math.inf
    for m in place.shape:
        rings = flat(m.steps)
        if m.fill and inside(p, rings):
            return 0.
        out = min([out, *(_near(p, a, b) for ring in rings for a, b in zip(ring, ring[1:]))])
    return out


def _q(t: Text) -> str:
    return f"“{t.raw}”"


def words_clear(scene: Scene) -> list[str]:
    """Words against the page, each other and everything drawn before and after them."""
    w, h = scene.size
    out = []
    shapes = []
    for kind, thing, whose in scene.ink:
        if kind == "text":
            shapes.append((thing, None, None, 0, whose))
            continue
        m = thing[0] if kind == "wire" else thing
        rings = flat(m.steps)
        shapes.append((None, rings if kind == "mark" and m.fill and closed(m.steps) else None,
                       rings if kind != "band" and m.line else None, 0 if kind == "band" else m.w * MM_PER_TEXPT / 2, whose))
        if kind == "band":
            points, half = [p for r in rings for p in r], m.width / 2
        else:
            points, half = [p for r in rings for p in r], 0
        beyond = max(max(half * (kind == "band") - p[1], p[1] + half * (kind == "band") - h, -p[0], p[0] - w) for p in points)
        if beyond > .1:
            out.append(f"{whose or ('功率带 ' + thing.name if kind == 'band' else '一个图形')} 超出图幅 {beyond:.1f} mm")
    out = list(dict.fromkeys(out))
    order = {id(s[0]): i for i, s in enumerate(shapes) if s[0] is not None}
    for t in scene.texts:
        x0, y0, x1, y1 = t.box
        if (over := max(-x0, -y0, x1 - w, y1 - h)) > 0:
            out.append(f"{_q(t)} 超出图幅 {over:.1f} mm")
        core = (x0 + CLEAR, y0 + CLEAR, x1 - CLEAR, y1 - CLEAR)
        corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        crossed = None
        for i, (word, area, strokes, half, whose) in enumerate(shapes):
            if word is not None:
                continue
            grown = (core[0] - half, core[1] - half, core[2] + half, core[3] + half)
            touches = strokes is not None and any(_hits(grown, a, b) for ring in strokes for a, b in zip(ring, ring[1:]))
            if i < order[id(t)]:
                if area is not None and all(inside(c, area) for c in corners) and not touches:
                    crossed = None          # a sheet laid over what was there; the word stands on it
                elif touches:
                    crossed = whose or "一个图形的边"
            elif area is not None and (any(inside(c, area) for c in corners) or
                                       any(_hits(core, a, b) for ring in area for a, b in zip(ring, ring[1:]))):
                out.append(f"{_q(t)} 被后面画的 {whose or '图形'} 盖住")
            elif touches:
                crossed = whose or "一个图形的边"
        if crossed:
            out.append(f"{_q(t)} 压在 {crossed} 的线上")
    for i, a in enumerate(scene.texts):
        for b in scene.texts[i + 1:]:
            if min(a.box[2], b.box[2]) - max(a.box[0], b.box[0]) > .05 and min(a.box[3], b.box[3]) - max(a.box[1], b.box[1]) > .05:
                out.append(f"{_q(a)} 和 {_q(b)} 叠在一起")
    return out


def wires_joined(scene: Scene) -> tuple[list[str], list[dict], list[str]]:
    """(slips, what every wire joins, ends that touch nothing)."""
    slips, joins, loose = [], [], []
    for name, points, ring, _ in scene.lines:
        ends = []
        for p in (points[0], points[-1]):
            found, close = None, None
            for who, place in scene.places.items():
                if not place.joins:
                    continue
                # the joining points a part names come before the edges that every part has
                if anchor := next((a for a, q in reversed(place.anchors.items()) if math.dist(p, q) <= TOUCH), None):
                    found = f"{who}.{anchor}"
                    break
                gap = _outside(p, place)
                if gap <= TOUCH:
                    found = found or who
                elif gap <= NEAR:
                    close = close or (gap, who)
            for other, _, path, _ in scene.lines:
                if other == name or found:
                    continue
                gap = min(_near(p, a, b) for a, b in zip(path, path[1:]))
                if gap <= TOUCH:
                    found = f"导线 {other}"
                elif gap <= NEAR:
                    close = close or (gap, f"导线 {other}")
            if found is None and close:
                slips.append(f"导线 {name} 的一头（{p[0]:.2f}, {p[1]:.2f}）离 {close[1]} 差 {close[0]:.2f} mm，没有接上")
            elif found is None:
                loose.append(f"导线 {name} 在（{p[0]:.2f}, {p[1]:.2f}）没有接到任何东西")
            ends.append(found or "（空）")
        ours = {e.partition(".")[0] for e in ends}
        through = [who for who, place in scene.places.items() if place.joins and not place.stands and who not in ours
                   and any(_hits(place.box, a, b) for a, b in zip(ring, ring[1:]))]
        joins.append({"wire": name, "from": ends[0], "to": ends[1], **({"through": through} if through else {})})
    return slips, joins, loose


def power_adds_up(scene: Scene) -> tuple[list[str], dict]:
    out, nodes = [], {}
    for f in scene.flows.values():
        nodes.setdefault(f.ends[0], [0., 0.])[1] += f.power
        nodes.setdefault(f.ends[1], [0., 0.])[0] += f.power
    if strange := sorted(set(scene.losses) - set(nodes)):
        out.append(f"losses 里的 {'、'.join(strange)} 不在任何 flow 的 from、to 里")
    balance = {}
    for name, (into, away) in nodes.items():
        balance[name] = {"in": round(into, 6), "out": round(away, 6), **({"lost": scene.losses[name]} if name in scene.losses else {})}
        if into and away and abs(into - away - scene.losses.get(name, 0)) > .01 * max(into, away):
            out.append(f"{name} 进 {into:g}、出 {away:g} {scene.unit}，对不上；损耗写在 losses 里")
    return out, balance


def quantities(raw: str) -> list[str]:
    """The numbers with a unit in a word of the figure, as they are read: ``380 V, 50 Hz`` holds two."""
    return [q.said for q in in_words(raw).quantities]


def in_words(raw: str) -> written_numbers.Reading:
    """The numbers in a word of the figure, where ~ is printed (``free_text.words``) and often stands for a range."""
    return written_numbers.read(raw, tilde=written_numbers.ABOUT)


def numbers_sourced(scene: Scene) -> tuple[list[str], dict]:
    """Every quantity in the words has a source; what the bands print brings its own."""
    plain = lambda s: written_numbers.key(s, tilde=written_numbers.ABOUT)
    given = {plain(k): (k, v) for k, v in scene.numbers.items()}
    printed = {plain(t.raw) for t in scene.texts if t.printed}
    out, used, bare = [], {}, []
    for t in scene.texts:
        if t.printed:
            continue
        found = in_words(t.raw)
        out += [f"{_q(t)} 里的 {said} 读不准是哪个数：{written_numbers.REWRITE}" for said in found.unclear]
        bare += [t.raw] if found.without_unit else []
        for said in (q.said for q in found.quantities):
            key = plain(said)
            if key in given:
                used[given[key][0]] = given[key][1]
            elif key not in printed:
                out.append(f"{_q(t)} 里的 {said} 没有出处；在 numbers 里写 \"{said}\": \"来自哪里\"")
    if spare := [k for k, _ in given.values() if k not in used]:
        scene.notes.append(f"numbers 里的 {'、'.join(spare)} 图上没有")
    if bare:
        scene.notes.append(f"{'；'.join(dict.fromkeys(bare))}：这些字里有没带单位的数，没有核对出处")
    return list(dict.fromkeys(out)), used


def greys_apart(scene: Scene) -> list[str]:
    shown = {f.color: light(scene.inks.tints[f.color + "-tint"]) for f in scene.flows.values()}
    names = sorted(shown, key=shown.get)
    return [f"{a} 和 {b} 两种带子黑白印刷时几乎一样深（{shown[a]:.2f}、{shown[b]:.2f}）；给其中一种写 {{line, tint}}，深浅拉开"
            for a, b in zip(names, names[1:]) if shown[b] - shown[a] < LEAST_GREY]


def judge(scene: Scene) -> dict:
    slips, joins, loose = wires_joined(scene)
    power, balance = power_adds_up(scene)
    unsourced, sources = numbers_sourced(scene)
    problems = [*words_clear(scene), *slips, *power, *unsourced, *greys_apart(scene)]
    sizes = sorted({t.size for t in scene.texts})
    if len(sizes) > 3:
        scene.notes.append(f"用了 {len(sizes)} 种字号（{'、'.join(f'{s:g}' for s in sizes)} pt），一张图两三种就够")
    standing = [(n, p.box) for n, p in scene.places.items() if p.stands]
    for i, (n, a) in enumerate(standing):
        for o, b in standing[i + 1:]:
            if min(a[2], b[2]) - max(a[0], b[0]) > .5 and min(a[3], b[3]) - max(a[1], b[1]) > .5:
                scene.notes.append(f"{n} 和 {o} 的外框叠在一起，看图确认是不是有意的")
    return {"problems": problems, "loose_ends": loose, "connections": joins, "balance": balance,
            "flows": [{"id": f.name, "from": f.ends[0], "to": f.ends[1], "power": f"{f.power:.4g} {scene.unit}",
                       "width_mm": round(f.width, 3), "source": f.source} for f in scene.flows.values()],
            "numbers": sources, "notes": scene.notes}


# ---- files ----------------------------------------------------------------------------------------------------------
def picture(pdf: Path, size: tuple[float, float], zoom=None, mono: bool = False, longest: int = 1600) -> bytes:
    """The page, or [x, y, width, height] of it in mm, as a PNG to look at."""
    import numpy as np
    import pypdfium2 as pdfium
    from .picture_style import png_of
    w, h = size
    x, y, u, v = (0., 0., w, h) if zoom is None else _four(zoom, "zoom")
    need(x >= 0 and y >= 0 and x + u <= w + .01 and y + v <= h + .01, f"zoom 超出图幅 {w:g} × {h:g} mm")
    doc = pdfium.PdfDocument(pdf.read_bytes())
    try:
        page = doc[0]
        pw, ph = page.get_size()
        scale = min(longest / (max(u, v) / w * pw), 30)
        px = page.render(scale=scale, crop=(x / w * pw, (h - y - v) / h * ph, (w - x - u) / w * pw, y / h * ph),
                         rev_byteorder=True).to_numpy()[:, :, :3].copy()
    finally:
        doc.close()
    if mono:
        px = np.repeat((px @ np.array([.299, .587, .114]))[:, :, None], 3, axis=2).astype(np.uint8)
    return png_of(px, longest)


def draw(raw: dict, *, open_library=None) -> tuple[Scene, dict, bytes, str]:
    """The scene set and judged: (scene, findings, PDF, TeX)."""
    from .compile import build

    def none(name):
        raise SceneError("这里不能读零件文件")
    scene = _Reader(raw, open_library or none).read()
    tex = tex_of(scene)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        made = build(tex, folder, "scene", ("pdf",), log_path=folder / "scene.log")
        measured(scene, (folder / "scene.log").read_text(encoding="utf-8", errors="replace"))
        pdf = made["pdf"].read_bytes()
    return scene, judge(scene), pdf, tex


def make(raw: dict, *, output: Path, name: str, final: bool = False, open_library=None, formats=None) -> dict:
    """A draft to look at, or the finished figure with its table and receipt in a folder of its own."""
    from .compile import build
    need(isinstance(name, str) and re.fullmatch(r"[\w-]{1,60}", name), "name 是文件名：1～60 个文字、数字、下划线或连字符")
    formats = list(dict.fromkeys(formats or ["pdf", "svg", "png"]))
    need(set(formats) <= {"pdf", "svg", "png", "tex"}, "formats 可选 pdf、svg、png、tex")
    scene, found, pdf, tex = draw(raw, open_library=open_library)
    home = Path(output) / FOLDER
    if found["problems"] or not final:
        folder = home / ".drafts"
        folder.mkdir(parents=True, exist_ok=True)
        files = {"pdf": folder / f"{name}.pdf"}
        files["pdf"].write_bytes(pdf)
    else:
        folder, k = home / name, 1
        while folder.exists():
            k += 1
            folder = home / f"{name}-{k}"
        folder.mkdir(parents=True)
        try:
            files = build(tex, folder, name, tuple(dict.fromkeys(["pdf", *formats])), 600)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        # the finished table draws the same page again by itself, whatever becomes of the library files
        raw = {k: v for k, v in raw.items() if k not in ("libraries", "parts", "draw")} | \
            ({"parts": scene.own} if scene.own else {}) | {"draw": raw["draw"]}
    table = folder / f"{name}.scene.json"
    text = json.dumps(raw, ensure_ascii=False, indent=1) + "\n"
    table.write_text(text, encoding="utf-8")
    status = "needs_fix" if found["problems"] else "final" if final else "draft"
    result = {"status": status, "size_mm": list(scene.size), **found, "folder": str(folder), "scene": str(table),
              "files": {k: str(v) for k, v in files.items()}}
    if status == "final":
        receipt = folder / f"{name}.receipt.json"
        receipt.write_text(json.dumps({
            "format": RECEIPT_FORMAT, "size_mm": list(scene.size), "words": [t.raw for t in scene.texts],
            "scene": table.name, "scene_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "drawn_by": "语言模型写的坐标表，程序用 TikZ 排版；没有用图像生成模型", "not_checked": NOT_CHECKED,
            **found, "files": {k: Path(v).name for k, v in files.items()},
            "sha256": {k: hashlib.sha256(Path(v).read_bytes()).hexdigest() for k, v in files.items()},
        }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        result["receipt"] = str(receipt)
    result["not_checked"] = NOT_CHECKED
    return result


NOT_CHECKED = "这是示意图：程序没有拿它和工程的电路图、网表核对，connections 列出每根导线两头接到哪里，请对照主电路看一遍"

__all__ = ["FOLDER", "FORMAT", "PARTS_FORMAT", "RECEIPT_FORMAT", "SceneError", "draw", "library", "make", "picture", "quantities"]
