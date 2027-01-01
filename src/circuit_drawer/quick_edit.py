"""Precise quick edits: named drawing commands the program carries out and checks.

A model (an MCP client or the editor's AI box) points at objects by name and
never computes coordinates itself: "fill the PFC stage frame blue", "an arrow
from the PFC frame's right edge to the inverter frame's left edge", "align
these frames' tops", "equal gaps between them". The program finds the
objects, works out the geometry in printed centimetres, tries the possible
arrow routes against the drawing check, and applies the whole batch to a
copy. The copy is kept only when every command found its objects, the
circuit's connections are exactly as before and no new check error appears;
otherwise nothing changes and each failing command gets its reason.

Commands never add, remove or rewire devices: they edit the figure.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field

from .layout import Annotation, Layout
from .profiles import get_profile

OPS = ("style", "add_arrow", "add_region", "add_text", "add_block", "add_meter", "move", "resize",
       "align", "distribute", "delete", "font", "drive")
MAX_COMMANDS = 40
EPS = 1e-6
ROUND = 4

SIDE_NAMES = {"left": "left", "right": "right", "top": "top", "bottom": "bottom",
              "w": "left", "e": "right", "n": "top", "s": "bottom", "west": "left", "east": "right",
              "north": "top", "south": "bottom", "above": "top", "below": "bottom", "up": "top", "down": "bottom",
              "左": "left", "右": "right", "上": "top", "下": "bottom",
              "左边": "left", "右边": "right", "上边": "top", "下边": "bottom"}
EDGE_NAMES = {**SIDE_NAMES, "center_x": "center_x", "center_y": "center_y", "middle": "center_y",
              "center": "center_y", "水平居中": "center_x", "竖直居中": "center_y", "居中": "center_y"}
NORMAL = {"left": (-1, 0), "right": (1, 0), "top": (0, 1), "bottom": (0, -1)}
BLOCK_SIDE = {"left": "w", "right": "e", "top": "n", "bottom": "s"}
KIND_NAMES = {"element": "element", "part": "element", "器件": "element", "元件": "element",
              "module": "module", "模块": "module",
              "region": "region", "frame": "region", "框": "region", "色块": "region", "区域": "region",
              "arrow": "arrow", "callout": "arrow", "箭头": "arrow",
              "text": "text", "annotation": "text", "文字": "text",
              "meter": "meter", "测量": "meter", "测量符号": "meter",
              "block": "block", "方块": "block",
              "glyph": "glyph", "图标": "glyph", "image": "image", "图片": "image"}
SECTIONS = {"region": "regions", "arrow": "callouts", "text": "annotations", "meter": "meters",
            "block": "blocks", "glyph": "glyphs", "image": "images"}
KIND_TEXT = {"element": "器件", "module": "模块", "region": "框", "arrow": "箭头", "text": "文字",
             "meter": "测量符号", "block": "方块", "glyph": "图标", "image": "图片", "figure": "整张图"}
# style field -> path inside the object, per kind
STYLE_FIELDS = {
    "region": {k: (k,) for k in ("fill", "border", "border_color", "label", "label_pos", "size",
                                 "corner_radius", "shadow", "font_weight")},
    "arrow": {k: (k,) for k in ("color", "label", "label_pos", "dash", "head", "style", "size",
                                "font_weight", "corner", "bend")},
    "text": {"text": ("text",), "label": ("text",), "color": ("color",), "size": ("size",),
             "font_weight": ("font_weight",)},
    "meter": {k: (k,) for k in ("kind", "label", "color", "size", "side", "out", "length")},
    "block": {k: (k,) for k in ("text", "fill", "border", "color", "size", "font_weight",
                                "corner_radius", "shadow")},
    "element": {"color": ("opts", "color"), "label": ("label",), "label_pos": ("label_pos",),
                "label_size": ("opts", "label_size"), "size": ("opts", "label_size"),
                "font_weight": ("opts", "font_weight"), "dash": ("opts", "dash")},
    "module": {"label": ("label",)},
    "figure": {k: ("figure", k) for k in ("font_pt", "line_pt", "margin_mm")},
}
FILL_FIELDS = {("region", "fill"), ("region", "border_color"), ("block", "fill")}
INK_FIELDS = {("arrow", "color"), ("text", "color"), ("meter", "color"), ("block", "color"),
              ("element", "color")}
SIZE_FIELD = {"region": ("size",), "arrow": ("size",), "text": ("size",), "meter": ("size",),
              "block": ("size",), "element": ("opts", "label_size")}

QUICK_REFERENCE = """Quick edit commands (a JSON list, applied in order as one batch).
Point at objects by name; the program computes every coordinate. Distances are printed cm.
Object names (see figure_objects): an element ID ("S1"), "module:M1", "region:<id or title>",
"arrow:<id or label>", "text:<text>", "meter:<label>", "block:<id or text>", or kind#index
("region#0", "arrow#2", "text#1", "meter#0", "glyph#0", "image#0"), and "figure".
Anchors (arrow ends, text and meter placement): "S1.g" (a pin; a switch's gate even when not
wired), an object name (the side facing
the other end is chosen), {"target": name, "side": "left|right|top|bottom", "at": 0..1 along that
side (0 = left/top end), "gap": cm outside}, or {"point": [x_cm, y_cm]}.
1. {"op":"style","target":name,...fields}: region fill/border/border_color/label/label_pos/size;
   arrow color/label/label_pos/dash/head/style/size; text text/color/size; element color/label/
   label_pos/label_size; meter label/color/size/side/out/length/kind; block text/fill/border/color/size;
   figure font_pt/line_pt/margin_mm. Colours: palette names (green, blue, orange, red, purple, yellow,
   teal, gray, none) for fills, ink names (black, blue, red, magenta, ...) for lines and text; 中文颜色名 ok.
   label_pos: region below|above|left|right|inside; arrow above|below|left|right|inline;
   element above|below|left|right.
2. {"op":"add_arrow","from":anchor,"to":anchor,"style":"line"|"block","color","label","label_pos",
   "dash","head","route":"auto"|"straight"|"hv"|"vh"|"hvh"|"vhv"}: auto tries straight, L and Z
   routes and keeps the first that adds no check problem. A pin or block-side end stays attached.
3. {"op":"add_region","members":[element IDs],"label","label_pos"}: the program fits the frame to the
   members and their leads (a rectangle, an L where a large corner is empty) and gives it the house look
   (its own pale tint, rounded, soft shadow, no edge line); fill/border are only used for a frame around module instances.
4. {"op":"add_text","text":..,"near":anchor or name,"side":"top|bottom|left|right","gap":cm,"size","color"}.
5. {"op":"add_block","id":..,"text":..,"near":anchor or name,"side":"top|bottom|left|right","gap":cm,
   "size_cm":[w,h] (optional; sized to the text),"fill","border","color","size"}: a function box (PI,
   SPWM, driver) placed beside that object where it covers nothing; arrows then use "block:<id>".
6. {"op":"add_meter","kind":"current"|"voltage"|"pcc","near":"S1.d" (or "at":[x_cm,y_cm]),"label",
   "side","out"}: placed on the wire leaving that pin.
7. {"op":"move","targets":[names],"by":[dx_cm,dy_cm],"with_contents":true}: wires follow moved parts;
   a frame moves with the parts inside it and the arrow ends on its outline.
8. {"op":"resize","target":frame or block,"edge":"left|right|top|bottom","by":cm (+ = outward)}.
9. {"op":"align","targets":[names],"edge":"left|right|top|bottom|center_x|center_y",
   "to":"min"|"max"|"first"|"mean"|name|cm}: frames around circuit parts stretch that edge, others move.
10. {"op":"distribute","targets":[names],"axis":"x"|"y","gap":cm (optional)}: equal gaps; frames keep
   their size and move with their parts (wires between them stretch), otherwise objects move and the outer two stay.
11. {"op":"delete","target":name}: regions, arrows, texts, meters, blocks, glyphs and images only.
12. {"op":"font","size_pt":n,"targets":[names] (optional; omitted = whole figure font_pt)}.
13. {"op":"drive","gates":[switch IDs] (optional; omitted = every switch, by name),"text":"控制器",
   "controller":"block:<id>" (optional; reuse that block, its old drive lines are replaced),
   "style":"auto"|"wired"|"labels","side":"top|bottom|left|right" (optional; omitted = tries all)}:
   a controller box (light grey, rounded, shadow, no border) and one drive line per gate. wired:
   the program slides the box along each side, gives every gate the clearest column, makes the exits
   follow the gates' order so no two lines cross, and keeps the place with fewest crossings; gate-side
   device labels and frame titles move out of the way. labels: a row of equal short arrows from the box,
   each labelled with its switch, grouped over the stage frame it sits in. auto: wired unless that
   leaves more than one crossing, then labels.
Devices, wires and connections are never added or removed: use a full table edit for that."""


class QuickEditError(ValueError):
    """The batch was not applied; ``problems`` explains every failing command."""

    def __init__(self, problems: list[dict]):
        self.problems = problems
        super().__init__("；".join(p["message"] for p in problems))


@dataclass
class Target:
    kind: str
    index: int | None       # list index for decorations
    ident: str              # element / module / block ID, else ""
    name: str               # how messages name it
    item: dict | None = None


@dataclass
class Anchor:
    name: str
    point: tuple | None = None        # layout units
    box: tuple | None = None          # layout units
    side: str | None = None
    at: float | None = None
    gap: float = 0.0                  # printed cm
    normal: tuple | None = None
    persist: dict | None = None
    target: Target | None = None


@dataclass
class View:
    """The checked drawing a command reads its geometry from."""
    raw: dict
    profile: str
    layout: Layout = field(init=False)

    def __post_init__(self):
        from .figure_style import paper_profile
        from .validate import check_with_assembly
        self.layout = Layout.from_dict(self.raw)
        base = get_profile(self.profile)
        self.report, self.assembly = check_with_assembly(self.layout, base)
        try:
            self.prof = paper_profile(base, self.layout.extra)
        except ValueError:
            self.prof = base
        self.s = self.report.scale

    # ---- units ----------------------------------------------------------
    def to_cm(self, box):
        return [round(box[0] * self.s.x, 2), round(box[1] * self.s.y, 2),
                round(box[2] * self.s.x, 2), round(box[3] * self.s.y, 2)]

    def units(self, dx_cm, dy_cm):
        return dx_cm / self.s.x, dy_cm / self.s.y

    def axis_units(self, cm, axis):
        return cm / (self.s.x if axis == 0 else self.s.y)

    def _from_cm_box(self, b):
        return (b.x0 / self.s.x, b.y0 / self.s.y, b.x1 / self.s.x, b.y1 / self.s.y)

    # ---- geometry, layout units ----------------------------------------
    def element_box(self, ident, labels=False):
        from .geometry import footprint
        el = next((e for e in self.layout.elements if e.id == ident), None)
        if el is None:
            return None
        try:
            fp = footprint(el, self.s, self.prof)
        except (KeyError, ValueError):
            fp = None
        boxes = [self._from_cm_box(b) for b in (fp.bodies + (fp.labels if labels else []))] if fp else []
        if not boxes:
            xs, ys = zip(*el.pins.values())
            return (min(xs) - 0.1, min(ys) - 0.1, max(xs) + 0.1, max(ys) + 0.1)
        return _union(boxes)

    def module_box(self, ident):
        frame = (self.assembly.frames if self.assembly else {}).get(ident)
        return tuple(frame) if frame else None

    def box(self, t: Target, labels=False):
        if t.kind == "element":
            return self.element_box(t.ident, labels)
        if t.kind == "module":
            return self.module_box(t.ident)
        if t.kind == "figure":
            from .validate import extent
            b = extent(self.layout, self.s, self.prof)
            return self._from_cm_box(b)
        d, i = t.item, t.index
        if t.kind == "region":
            from .regions import parse_region
            r = parse_region(d, i, self.layout, self.s, self.prof)
            return (r.x0, r.y0, r.x1, r.y1)
        if t.kind == "arrow":
            from .regions import parse_callout
            c = parse_callout(d, i, self.layout)
            pts = [c.start, *c.via, c.end]
            xs, ys = zip(*pts)
            return (min(xs), min(ys), max(xs), max(ys))
        if t.kind == "text":
            from .geometry import annotation_box
            ann = self.layout.annotations[i]
            return self._from_cm_box(annotation_box(ann, self.s, self.prof))
        if t.kind == "meter":
            from .meters import extent, placed
            entry = placed(self.layout, self.s, self.prof)
            if i < len(entry) and entry[i]:
                return self._from_cm_box(extent(entry[i][3], label=labels))
            x, y = d["at"]
            return (x, y, x, y)
        if t.kind == "block":
            from .blocks import parse_block
            b = parse_block(d, i)
            return (b.x0, b.y0, b.x1, b.y1)
        if t.kind == "glyph":
            (ax, ay), (bx, by) = d["from"], d["to"]
            return (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))
        if t.kind == "image":
            from .geometry import image_box
            return self._from_cm_box(image_box(d, self.s))
        return None

    def contents(self, box):
        """IDs of the parts whose symbol centre lies inside ``box``."""
        out = []
        for e in self.layout.elements:
            b = self.element_box(e.id)
            if b and _inside(box, ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)):
                out.append(e.id)
        if self.assembly:
            for ident, frame in self.assembly.frames.items():
                if _inside(box, ((frame[0] + frame[2]) / 2, (frame[1] + frame[3]) / 2)):
                    out.append(ident)
        return out

    def is_frame(self, t: Target):
        """A region that encloses circuit parts: aligning it stretches edges, never slides it off them."""
        if t.kind != "region":
            return False
        if t.item.get("members"):
            return True
        return bool(self.contents(self.box(t)))


# ---------------------------------------------------------------------------
# names
# ---------------------------------------------------------------------------
def _norm(text) -> str:
    if not isinstance(text, str):
        return ""
    text = re.sub(r"\\(mathrm|text|textrm|mathit|textbf|mathbf|operatorname)", "", text)
    return re.sub(r"[\s$\\{}_^]", "", text).lower()


def _labels(kind, item) -> list[str]:
    if not isinstance(item, dict):
        return []
    keys = {"region": ("id", "label"), "arrow": ("id", "label"), "text": ("text",), "meter": ("label",),
            "block": ("id", "text"), "glyph": ("id", "kind"), "image": ("id",)}[kind]
    return [item[k] for k in keys if isinstance(item.get(k), str)]


def _describe(kind, item, index):
    words = [w for w in _labels(kind, item) if w]
    return f"{kind}#{index}" + (f"（{words[-1]}）" if words else "")


def resolve(view: View, ref) -> Target:
    """The object a name points at; ValueError lists what exists when nothing or several match."""
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("对象名称应为文字，例如 \"S1\"、\"region:PFC 级\"、\"arrow#0\"")
    ref = ref.strip()
    if ref in ("figure", "图", "整张图"):
        return Target("figure", None, "", "整张图")
    raw = view.raw
    elements = {e.get("id"): e for e in raw.get("elements", []) if isinstance(e, dict)}
    instances = {i.get("id"): i for i in raw.get("modules", {}).get("instances", [])
                 if isinstance(i, dict)} if isinstance(raw.get("modules"), dict) else {}
    m = re.fullmatch(r"([^\s:#]+)\s*#\s*(\d+)", ref)
    if m and KIND_NAMES.get(m.group(1).lower()) in SECTIONS:
        kind = KIND_NAMES[m.group(1).lower()]
        items = raw.get(SECTIONS[kind]) or []
        index = int(m.group(2))
        if not 0 <= index < len(items):
            raise ValueError(f"没有 {ref}：图里共有 {len(items)} 个{KIND_TEXT[kind]}")
        return Target(kind, index, "", _describe(kind, items[index], index), items[index])
    kind, sep, name = ref.partition(":")
    kind = KIND_NAMES.get(kind.strip().lower()) if sep else None
    if sep and kind is None:
        kind, name = None, ref
    name = name.strip() if sep and kind else ref
    if kind in (None, "element") and name in elements:
        return Target("element", None, name, name, elements[name])
    if kind in (None, "module") and name in instances:
        return Target("module", None, name, name, instances[name])
    if kind == "element" and "." in name and name.partition(".")[0] in elements:
        return Target("element", None, name.partition(".")[0], name.partition(".")[0],
                      elements[name.partition(".")[0]])
    kinds = [kind] if kind else ["element", *SECTIONS]
    found = []
    for k in kinds:
        if k == "element":
            found += [Target("element", None, e_id, e_id, e) for e_id, e in elements.items()
                      if _norm(e.get("label")) and _norm(e.get("label")) == _norm(name)]
            continue
        if k == "module":
            continue
        for i, item in enumerate(raw.get(SECTIONS[k]) or []):
            if any(w == name or _norm(w) == _norm(name) for w in _labels(k, item)):
                found.append(Target(k, i, item.get("id", "") if k == "block" else "",
                                    _describe(k, item, i), item))
    if not found and _norm(name):
        for k in kinds:
            if k in ("element", "module"):
                continue
            for i, item in enumerate(raw.get(SECTIONS[k]) or []):
                if any(_norm(name) in _norm(w) for w in _labels(k, item)):
                    found.append(Target(k, i, item.get("id", "") if k == "block" else "",
                                        _describe(k, item, i), item))
    if len(found) == 1:
        return found[0]
    if found:
        raise ValueError(f"“{name}”指到多个对象：{'、'.join(t.name for t in found[:6])}，请用 kind#序号 指明")
    known = [_describe(k, item, i) for k in (kinds if kind else SECTIONS)
             if k in SECTIONS for i, item in enumerate(raw.get(SECTIONS[k]) or [])]
    hint = f"；现有{KIND_TEXT[kind]}：{'、'.join(known[:8]) or '无'}" if kind in SECTIONS else ""
    raise ValueError(f"找不到“{ref}”{hint}")


def _targets(view, cmd, minimum=1):
    refs = cmd.get("targets", [cmd["target"]] if "target" in cmd else None)
    if not isinstance(refs, list) or len(refs) < minimum:
        raise ValueError(f"需要 targets（至少 {minimum} 个对象名称）")
    targets = [resolve(view, r) for r in refs]
    seen = set()
    for t in targets:
        key = (t.kind, t.index, t.ident)
        if key in seen:
            raise ValueError(f"{t.name} 重复出现")
        seen.add(key)
    return targets


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def _union(boxes):
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _inside(box, p, eps=1e-6):
    return box[0] - eps <= p[0] <= box[2] + eps and box[1] - eps <= p[1] <= box[3] + eps


def _r(v):
    return round(v + 0.0, ROUND)


def _pt(p):
    return [_r(p[0]), _r(p[1])]


def _key(p):
    return (round(p[0], ROUND), round(p[1], ROUND))


def _number(value, what, lo=None, hi=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{what} 应为数值")
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ValueError(f"{what} 应在 {lo}～{hi} 之间")
    return float(value)


def _vector(value, what="by"):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{what} 应为 [dx, dy]（纸面厘米）")
    return tuple(_number(v, what, -50, 50) for v in value)


def _side(value, what="side"):
    side = SIDE_NAMES.get(str(value).strip().lower()) if value is not None else None
    if side is None:
        raise ValueError(f"{what} 应为 left、right、top 或 bottom")
    return side


def _issues(raw, profile) -> Counter:
    """Errors and warnings; notes (allowed exceptions) are not problems."""
    from .validate import check_with_assembly
    rep, _ = check_with_assembly(Layout.from_dict(raw), get_profile(profile))
    return Counter((i.level, i.code, i.message) for i in rep.issues if i.level in ("error", "warning"))


def _checked(raw, profile):
    from .validate import check_with_assembly
    rep, _ = check_with_assembly(Layout.from_dict(raw), get_profile(profile))
    issues = Counter((i.level, i.code, i.message) for i in rep.issues if i.level in ("error", "warning"))
    return issues, (rep.scale.x, rep.scale.y) if rep.scale else None


def _connections(raw, profile):
    from .figure_candidates import _nets
    try:
        return _nets(raw, profile)[0]
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return None


def _set_box(item, box):
    item["from"], item["to"] = _pt(box[:2]), _pt(box[2:])


def _unfit(view, t: Target):
    """A frame fitted to its members gets its current corners so an edge can move."""
    if t.item.get("fit") == "members":
        box = view.box(t)
        t.item.pop("fit")
        t.item.pop("shape", None)  # Only fitted frames have a computed contour.
        _set_box(t.item, box)


# ---------------------------------------------------------------------------
# moving things
# ---------------------------------------------------------------------------
def _shift_point(p, d):
    return [_r(p[0] + d[0]), _r(p[1] + d[1])]


def _move_parts(raw, ids, d, box=None):
    """Shift parts (and, with ``box``, everything drawn inside it); wire ends on the
    moved pins follow and the wires stay horizontal/vertical."""
    dx, dy = d
    elements = {e.get("id"): e for e in raw.get("elements", [])}
    instances = {i.get("id"): i for i in raw.get("modules", {}).get("instances", [])} \
        if isinstance(raw.get("modules"), dict) else {}
    moved = set()
    for ident in dict.fromkeys(ids):
        if ident in elements:
            pins = elements[ident].get("pins", {})
            moved.update(_key(p) for p in pins.values())
            elements[ident]["pins"] = {k: _shift_point(p, d) for k, p in pins.items()}
        elif ident in instances:
            instances[ident]["at"] = _shift_point(instances[ident].get("at", [0, 0]), d)
    inside = (lambda p: _inside(box, p)) if box else (lambda p: False)
    wires, shifted_segments = [], []
    for wire in raw.get("wires", []):
        wire = [list(p) for p in wire]
        ends = [_key(wire[0]) in moved or inside(wire[0]), _key(wire[-1]) in moved or inside(wire[-1])]
        if all(ends):
            shifted_segments += list(zip(wire, wire[1:]))
            wire = [_shift_point(p, d) for p in wire]
        elif any(ends):
            if ends[1]:
                wire.reverse()
            p, q = wire[0], wire[1]
            horizontal = abs(p[1] - q[1]) < EPS
            new = _shift_point(p, d)
            if len(wire) == 2 and (dy if horizontal else dx):
                middle = _r((new[0] + q[0]) / 2) if horizontal else _r((new[1] + q[1]) / 2)
                elbow = ([[middle, new[1]], [middle, q[1]]] if horizontal else
                         [[new[0], middle], [q[0], middle]])
                wire = [new, *elbow, q]
            else:
                wire[0] = new
                if len(wire) > 2:
                    wire[1] = [q[0], _r(q[1] + dy)] if horizontal else [_r(q[0] + dx), q[1]]
            if ends[1]:
                wire.reverse()
        wires.append(wire)
    if "wires" in raw:
        raw["wires"] = wires

    def carried(p):
        return inside(p) or any(_on_segment(p, a, b) for a, b in shifted_segments)

    raw["hops"] = [_shift_point(h, d) if carried(h) else h for h in raw.get("hops", [])] \
        if "hops" in raw else raw.get("hops")
    if raw.get("hops") is None:
        raw.pop("hops", None)
    for key in ("annotations", "meters"):
        for item in raw.get(key, []) if isinstance(raw.get(key), list) else []:
            if isinstance(item, dict) and isinstance(item.get("at"), list) and carried(item["at"]):
                item["at"] = _shift_point(item["at"], d)


def _on_segment(p, a, b):
    if abs(a[0] - b[0]) < EPS:
        return abs(p[0] - a[0]) < EPS and min(a[1], b[1]) - EPS <= p[1] <= max(a[1], b[1]) + EPS
    if abs(a[1] - b[1]) < EPS:
        return abs(p[1] - a[1]) < EPS and min(a[0], b[0]) - EPS <= p[0] <= max(a[0], b[0]) + EPS
    return False


def _on_outline(box, p, eps=1e-3):
    x0, y0, x1, y1 = box
    on_x = (abs(p[0] - x0) < eps or abs(p[0] - x1) < eps) and y0 - eps <= p[1] <= y1 + eps
    on_y = (abs(p[1] - y0) < eps or abs(p[1] - y1) < eps) and x0 - eps <= p[0] <= x1 + eps
    return on_x or on_y


def _carry_arrows(raw, box, d, skip=None):
    """Arrows starting or ending on (or inside) a moved frame follow it; a straight
    line arrow that would turn diagonal gets a Z bend instead."""
    for i, c in enumerate(raw.get("callouts", []) if isinstance(raw.get("callouts"), list) else []):
        if i == skip or not isinstance(c, dict):
            continue
        ends = [key for key in ("from", "to") if key + "_anchor" not in c and isinstance(c.get(key), list)
                and (_on_outline(box, c[key]) or _inside(box, c[key]))]
        if not ends:
            continue
        if len(ends) == 2:
            c["from"], c["to"] = _shift_point(c["from"], d), _shift_point(c["to"], d)
            if c.get("via"):
                c["via"] = [_shift_point(p, d) for p in c["via"]]
            continue
        a, b = c["from"], c["to"]
        horizontal, vertical = abs(a[1] - b[1]) < EPS, abs(a[0] - b[0]) < EPS
        key = ends[0]
        if c.get("style", "block") == "block":
            # keep a block arrow straight: slide both ends across, the moved end along
            across = (0, d[1]) if horizontal else (d[0], 0) if vertical else (0, 0)
            along = (d[0], 0) if horizontal else (0, d[1]) if vertical else d
            c["from"], c["to"] = _shift_point(a, across), _shift_point(b, across)
            c[key] = _shift_point(c[key], along)
            continue
        c[key] = _shift_point(c[key], d)
        if c.get("via") or c.get("bend"):
            continue
        a, b = c["from"], c["to"]
        if horizontal and abs(a[1] - b[1]) > EPS:
            mx = _r((a[0] + b[0]) / 2)
            c["via"] = [[mx, a[1]], [mx, b[1]]]
        elif vertical and abs(a[0] - b[0]) > EPS:
            my = _r((a[1] + b[1]) / 2)
            c["via"] = [[a[0], my], [b[0], my]]


def _shift(view, work, t: Target, d, with_contents=True):
    """Move one object by ``d`` (layout units)."""
    if t.kind in ("element", "module"):
        _move_parts(work, [t.ident], d)
        return
    if t.kind == "figure":
        raise ValueError("整张图不能移动")
    item = t.item
    if t.kind == "region":
        box = view.box(t)
        frame = view.is_frame(t)
        if frame and with_contents:
            _move_parts(work, view.contents(box), d, box)
            for key in ("blocks", "glyphs", "images", "regions"):
                for j, other in enumerate(work.get(key, []) if isinstance(work.get(key), list) else []):
                    if (key == "regions" and j == t.index) or not isinstance(other, dict):
                        continue
                    if all(isinstance(other.get(k), list) and _inside(box, other[k]) for k in ("from", "to")):
                        other["from"], other["to"] = _shift_point(other["from"], d), _shift_point(other["to"], d)
            _carry_arrows(work, box, d)
        elif item.get("fit") == "members":
            raise ValueError(f"{t.name} 按成员贴合，只能连同框里的器件一起移动（with_contents: true）")
        else:
            _carry_arrows(work, box, d)
        if item.get("fit") != "members":
            item["from"], item["to"] = _shift_point(item["from"], d), _shift_point(item["to"], d)
        return
    if t.kind == "arrow":
        bound = [k for k in ("from", "to") if k + "_anchor" in item]
        if len(bound) == 2:
            raise ValueError(f"{t.name} 两端都绑在器件或方块上，会随它们移动")
        for k in ("from", "to"):
            if k not in bound:
                item[k] = _shift_point(item[k], d)
        if item.get("via"):
            item["via"] = [_shift_point(p, d) for p in item["via"]]
        return
    if t.kind in ("text", "meter"):
        item["at"] = _shift_point(item["at"], d)
        return
    if t.kind in ("block", "glyph", "image"):
        box = view.box(t)
        item["from"], item["to"] = _shift_point(item["from"], d), _shift_point(item["to"], d)
        if t.kind == "block":
            _carry_arrows(work, box, d)
        return
    raise ValueError(f"{t.name} 不能移动")


def _resize(view, t: Target, edge, value):
    """Put one edge of a frame or box at ``value`` (layout units)."""
    if t.kind not in ("region", "block", "glyph", "image"):
        raise ValueError(f"{t.name} 没有可以拉伸的边；只有框、方块、图标和图片可以改大小")
    if t.kind == "region":
        _unfit(view, t)
    x0, y0, x1, y1 = view.box(t) if t.kind != "region" else (
        min(t.item["from"][0], t.item["to"][0]), min(t.item["from"][1], t.item["to"][1]),
        max(t.item["from"][0], t.item["to"][0]), max(t.item["from"][1], t.item["to"][1]))
    box = {"left": [value, y0, x1, y1], "right": [x0, y0, value, y1],
           "top": [x0, y0, x1, value], "bottom": [x0, value, x1, y1]}[edge]
    if box[2] - box[0] < 0.1 or box[3] - box[1] < 0.1:
        raise ValueError(f"{t.name} 的{edge}边越过了对边")
    if t.kind == "image":
        raise ValueError("图片按原比例缩放，请在出图工作区里拖角点")
    _set_box(t.item, box)


def _edge_value(box, edge):
    return {"left": box[0], "right": box[2], "bottom": box[1], "top": box[3],
            "center_x": (box[0] + box[2]) / 2, "center_y": (box[1] + box[3]) / 2}[edge]


# ---------------------------------------------------------------------------
# anchors and arrow routes
# ---------------------------------------------------------------------------
def _anchor(view, spec, what) -> Anchor:
    if isinstance(spec, dict) and "point" in spec:
        x, y = _vector(spec["point"], f"{what}.point")
        return Anchor(f"({x:g}, {y:g}) cm", point=(x / view.s.x, y / view.s.y))
    if isinstance(spec, str):
        part, dot, pin = spec.partition(".")
        element = next((e for e in view.raw.get("elements", []) if e.get("id") == part), None)
        if dot and element is not None:
            return _pin_anchor(view, part, pin, spec)
        spec = {"target": spec}
    if not isinstance(spec, dict) or not isinstance(spec.get("target"), str):
        raise ValueError(f"{what} 应为对象名称、\"S1.g\" 这样的引脚，或 {{\"target\": 名称, \"side\": …}}")
    if "pin" in spec:
        return _pin_anchor(view, spec["target"], spec["pin"], f"{spec['target']}.{spec['pin']}")
    t = resolve(view, spec["target"])
    if t.kind == "figure":
        raise ValueError(f"{what} 不能指整张图")
    box = view.box(t)
    if box is None:
        raise ValueError(f"{t.name} 没有可用的位置")
    side = _side(spec["side"], f"{what}.side") if spec.get("side") is not None else None
    at = _number(spec["at"], f"{what}.at", 0, 1) if spec.get("at") is not None else None
    default_gap = 0.1 if t.kind in ("element", "text", "meter", "module") else 0.0
    gap = _number(spec.get("gap", default_gap), f"{what}.gap", 0, 3)
    return Anchor(t.name, box=box, side=side, at=at, gap=gap, target=t)


def _gate_point(view, element):
    """Where an unwired switch's gate lead ends (the arrow target "S1.g")."""
    from .geometry import footprint
    try:
        fp = footprint(element, view.s, view.prof)
    except (KeyError, ValueError):
        return None
    p, u = fp.extra.get("gate_anchor"), fp.extra.get("u")
    if not p or not fp.bodies:
        return None
    # just outside the symbol, on the gate side, so the head does not cover it
    body = _union([(b.x0, b.y0, b.x1, b.y1) for b in fp.bodies])
    x, y = p
    cx, cy = (body[0] + body[2]) / 2, (body[1] + body[3]) / 2
    if abs(x - cx) >= abs(y - cy):
        x = body[0] - GATE_GAP_CM if x < cx else body[2] + GATE_GAP_CM
    else:
        y = body[1] - GATE_GAP_CM if y < cy else body[3] + GATE_GAP_CM
    return (x / view.s.x, y / view.s.y)


def _pin_anchor(view, part, pin, name):
    element = next((e for e in view.layout.elements if e.id == part), None)
    gate = _gate_point(view, element) if element is not None and pin == "g" and "g" not in element.pins else None
    if element is None or (pin not in element.pins and gate is None):
        pins = "、".join(element.pins) if element else ""
        raise ValueError(f"{name} 不是现有引脚" + (f"；{part} 的引脚：{pins}" if pins else ""))
    p = element.pins[pin] if gate is None else gate
    body = view.element_box(part)
    normal = None
    if body:
        cx, cy = (body[0] + body[2]) / 2, (body[1] + body[3]) / 2
        dx, dy = (p[0] - cx) * view.s.x, (p[1] - cy) * view.s.y
        if abs(dx) > EPS or abs(dy) > EPS:
            normal = (1 if dx > 0 else -1, 0) if abs(dx) >= abs(dy) else (0, 1 if dy > 0 else -1)
    return Anchor(name, point=tuple(p), normal=normal,
                  persist={"element": part, "pin": pin} if gate is None else None)


def _centre(a: Anchor):
    if a.point is not None:
        return a.point
    return ((a.box[0] + a.box[2]) / 2, (a.box[1] + a.box[3]) / 2)


def _side_options(view, me: Anchor, other: Anchor):
    """Sides to try for an end whose side was not given: the one facing the other
    end, then the facing side on the other axis."""
    if me.point is not None:
        return [None]
    if me.side is not None:
        return [me.side]
    (cx, cy), (ox, oy) = _centre(me), _centre(other)
    dx, dy = (ox - cx) * view.s.x, (oy - cy) * view.s.y
    horizontal, vertical = ("right" if dx > 0 else "left"), ("top" if dy > 0 else "bottom")
    return [horizontal, vertical] if abs(dx) >= abs(dy) else [vertical, horizontal]


SHARES = (0.5, 0.25, 0.75, 0.2, 0.8)
MAX_TRIALS = 48   # route candidates checked per arrow, best first


def _variants(view, a0: Anchor, b0: Anchor):
    """(from, to) anchor pairs to try, preferred first: facing sides, then the
    other sides, each at the middle of a side and then off-centre (so two arrows
    on one side do not share a point)."""
    from copy import copy
    out, seen = [], set()
    for sa in _side_options(view, a0, b0):
        for sb in _side_options(view, b0, a0):
            for share in SHARES:
                a, b = copy(a0), copy(b0)
                a.side, b.side = sa, sb
                if not _settle(view, a, b, share):
                    a, b = copy(a0), copy(b0)
                    a.side, b.side = sa, sb
                    for me in (a, b):
                        if me.point is None and me.at is None:
                            me.at = share
                    _settle(view, a, b, share)
                key = (a.point, b.point)
                if key not in seen:
                    seen.add(key)
                    out.append((a, b))
            # a side end lined up with where the other end's straight entry starts,
            # so the arrow is one clean L (e.g. up from a block, then into a gate)
            for stub in STUBS_CM:
                for first in (True, False):
                    a, b = copy(a0), copy(b0)
                    a.side, b.side = sa, sb
                    me, other = (a, b) if first else (b, a)
                    if me.point is not None or me.at is not None or other.point is None or not other.normal:
                        continue
                    k = 1 if me.side in ("left", "right") else 0
                    if not other.normal[k]:
                        continue
                    x0, y0, x1, y1 = me.box
                    lo, hi = (y0, y1) if k else (x0, x1)
                    v = other.point[k] + other.normal[k] * stub / (view.s.y if k else view.s.x)
                    if not lo + EPS < v < hi - EPS:
                        continue
                    me.at = _fraction(me, v)
                    _settle(view, a, b)
                    key = (a.point, b.point)
                    if key not in seen:
                        seen.add(key)
                        out.append((a, b))
    return out


def _settle(view, a: Anchor, b: Anchor, share=0.5):
    """Fix the side points; where the two ends can see each other, line them up
    (at ``share`` of their common span). Returns whether that happened."""
    lined = False
    for me, other in ((a, b), (b, a)):
        if me.point is None and me.side is None:
            (cx, cy), (ox, oy) = _centre(me), _centre(other)
            dx, dy = (ox - cx) * view.s.x, (oy - cy) * view.s.y
            me.side = ("right" if dx > 0 else "left") if abs(dx) >= abs(dy) else ("top" if dy > 0 else "bottom")
    spans = {}
    for me in (a, b):
        if me.point is None:
            x0, y0, x1, y1 = me.box
            spans[id(me)] = (y0, y1, 1) if me.side in ("left", "right") else (x0, x1, 0)
    # a straight line between two facing sides, or from a point to a side it faces
    if a.point is None and b.point is None and a.at is None and b.at is None:
        (lo1, hi1, k1), (lo2, hi2, k2) = spans[id(a)], spans[id(b)]
        lo, hi = max(lo1, lo2), min(hi1, hi2)
        if k1 == k2 and hi - lo > EPS:
            shared = lo + share * (hi - lo)
            lined = True
            for me in (a, b):
                me.at = _fraction(me, shared)
    for me, other in ((a, b), (b, a)):
        if me.point is None and me.at is None and other.point is not None:
            lo, hi, k = spans[id(me)]
            v = other.point[k]
            if lo + EPS < v < hi - EPS:
                me.at = _fraction(me, v)
                lined = True
    for me in (a, b):
        if me.point is None:
            me.point, me.normal = _side_point(view, me)
            if me.target and me.target.kind == "block" and abs((me.at if me.at is not None else 0.5) - 0.5) < 1e-9 \
                    and me.gap == 0:
                me.persist = {"block": me.target.ident, "side": BLOCK_SIDE[me.side]}
    return lined


def _fraction(me: Anchor, value):
    x0, y0, x1, y1 = me.box
    if me.side in ("left", "right"):
        return (y1 - value) / (y1 - y0) if y1 > y0 else 0.5
    return (value - x0) / (x1 - x0) if x1 > x0 else 0.5


def _side_point(view, me: Anchor):
    x0, y0, x1, y1 = me.box
    t = 0.5 if me.at is None else me.at
    gx, gy = me.gap / view.s.x, me.gap / view.s.y
    p = {"left": (x0 - gx, y1 - t * (y1 - y0)), "right": (x1 + gx, y1 - t * (y1 - y0)),
         "top": (x0 + t * (x1 - x0), y1 + gy), "bottom": (x0 + t * (x1 - x0), y0 - gy)}[me.side]
    return p, NORMAL[me.side]


GATE_GAP_CM = 0.05   # printed cm between an arrow head and the switch it points at
# printed cm an arrow leaves a side (or enters a pin) straight before it turns; the
# shortest fits between a lower switch's gate and its left neighbour's label (0.16 cm)
STUBS_CM = (0.3, 0.15, 0.08)
LABEL_CLEAR_CM = 0.06   # a run closer than this to a device label reads as touching it
ROUTES = ("auto", "straight", "hv", "vh", "hvh", "vhv")


def _same(p, q):
    return abs(p[0] - q[0]) < EPS and abs(p[1] - q[1]) < EPS


def _simplify(points):
    """Drop repeated points and the middle of three collinear ones (repeatedly, so
    a run that goes out and comes back along itself cannot leave a doubled point)."""
    out = []
    for p in points:
        p = (round(p[0], ROUND), round(p[1], ROUND))
        while len(out) >= 2:
            (ax, ay), (bx, by) = out[-2], out[-1]
            if (abs(ax - bx) < EPS and abs(bx - p[0]) < EPS) or (abs(ay - by) < EPS and abs(by - p[1]) < EPS):
                out.pop()
            else:
                break
        if not (out and _same(out[-1], p)):
            out.append(p)
    return out


def _straight_ends(path, a: Anchor, b: Anchor):
    """Does the path leave its start along the start's outward normal and enter its
    end against the end's normal (a gate is entered from the gate side, not from above)?"""
    for (p, q), normal in (((path[0], path[1]), a.normal), ((path[-1], path[-2]), b.normal)):
        if normal is None:
            continue
        d = (q[0] - p[0], q[1] - p[1])
        along = d[0] * normal[0] + d[1] * normal[1]
        across = abs(d[0] * normal[1] - d[1] * normal[0])
        if along <= EPS or across > EPS:
            return False
    return True


def _doubles_back(points):
    for a, b, c in zip(points, points[1:], points[2:]):
        u, v = (b[0] - a[0], b[1] - a[1]), (c[0] - b[0], c[1] - b[1])
        if u[0] * v[0] + u[1] * v[1] < -EPS:
            return True
    return False


def _routes(view, a: Anchor, b: Anchor, route, style):
    """Candidate paths [from, *via, to], preferred first: they leave a side (and
    enter a pin) straight out of it, then turn at most twice."""
    A, B = a.point, b.point
    straight = abs(A[0] - B[0]) < EPS or abs(A[1] - B[1]) < EPS
    if style == "block":
        if not straight:
            raise ValueError("粗箭头只能画成直线，两端不在同一水平线或竖直线上；改用 style \"line\"，或给两端写同样的 at")
        return [("straight", [A, B])]
    if route not in ROUTES:
        raise ValueError(f"route 应为 {'、'.join(ROUTES)}")
    out = []
    direction = (B[0] - A[0], B[1] - A[1])
    leaves = a.normal is None or direction[0] * a.normal[0] + direction[1] * a.normal[1] > EPS
    arrives = b.normal is None or direction[0] * b.normal[0] + direction[1] * b.normal[1] < -EPS
    if route == "straight" or (route == "auto" and straight and leaves and arrives):
        out.append(("straight", [A, B]))
    if route == "straight":
        return out
    for stub in STUBS_CM:
        sx, sy = stub / view.s.x, stub / view.s.y
        a1 = (A[0] + a.normal[0] * sx, A[1] + a.normal[1] * sy) if a.normal else A
        b1 = (B[0] + b.normal[0] * sx, B[1] + b.normal[1] * sy) if b.normal else B
        mx, my = (a1[0] + b1[0]) / 2, (a1[1] + b1[1]) / 2
        tx, ty = (b1[0] - a1[0]) / 3, (b1[1] - a1[1]) / 3
        middles = {
            "hv": [(b1[0], a1[1])], "vh": [(a1[0], b1[1])],
            "hvh": [(mx, a1[1]), (mx, b1[1])], "vhv": [(a1[0], my), (b1[0], my)],
            "hvh-near": [(a1[0] + tx, a1[1]), (a1[0] + tx, b1[1])],
            "hvh-far": [(a1[0] + 2 * tx, a1[1]), (a1[0] + 2 * tx, b1[1])],
            "vhv-near": [(a1[0], a1[1] + ty), (b1[0], a1[1] + ty)],
            "vhv-far": [(a1[0], a1[1] + 2 * ty), (b1[0], a1[1] + 2 * ty)],
        }
        for name, mid in middles.items():
            if route != "auto" and name.split("-")[0] != route:
                continue
            path = _simplify([A, a1, *mid, b1, B])
            if len(path) >= 2 and not _doubles_back(path) and _straight_ends(path, a, b) and all(
                    abs(p[0] - q[0]) < EPS or abs(p[1] - q[1]) < EPS for p, q in zip(path, path[1:])):
                out.append((name, path))
    if not out and route != "auto":
        raise ValueError(f"route {route} 走不通：会在箭头两端折回")
    seen, unique = set(), []
    for name, path in sorted(out, key=lambda item: (len(item[1]), _length(item[1]))):
        key = tuple(item for item in path)
        if key not in seen:
            seen.add(key)
            unique.append((name, path))
    return unique


def _through_boxes(path, boxes, inset=0.02):
    """Does a segment run through the inside of any box (touching an edge is fine)?"""
    for p, q in zip(path, path[1:]):
        x0, x1, y0, y1 = min(p[0], q[0]), max(p[0], q[0]), min(p[1], q[1]), max(p[1], q[1])
        for b in boxes:
            bx0, by0, bx1, by1 = b[0] + inset, b[1] + inset, b[2] - inset, b[3] - inset
            if bx0 >= bx1 or by0 >= by1:
                continue
            if y1 - y0 < EPS:     # horizontal
                if by0 < y0 < by1 and x0 < bx1 and x1 > bx0:
                    return True
            elif x1 - x0 < EPS:   # vertical
                if bx0 < x0 < bx1 and y0 < by1 and y1 > by0:
                    return True
    return False


def _label_boxes(view):
    """{element ID: its label boxes grown by LABEL_CLEAR_CM}, in table units."""
    from .geometry import footprint
    gx, gy = LABEL_CLEAR_CM / view.s.x, LABEL_CLEAR_CM / view.s.y
    out = {}
    for el in view.layout.elements:
        try:
            fp = footprint(el, view.s, view.prof)
        except (KeyError, ValueError):
            continue
        if fp.labels:
            out[el.id] = [(x0 - gx, y0 - gy, x1 + gx, y1 + gy)
                          for x0, y0, x1, y1 in (view._from_cm_box(b) for b in fp.labels)]
    return out


def _grazes(path, labels):
    """IDs of the devices whose label the path crosses or skims (see _label_boxes)."""
    return [ident for ident, boxes in labels.items() if _through_boxes(path, boxes, inset=0)]


def _length(path):
    return sum(math.dist(p, q) for p, q in zip(path, path[1:]))


NEAR_CM = 0.2   # parallel runs closer than this (printed cm) read as one line


def _overlaps(raw, path, near=0.15):
    """How many existing wire or arrow runs this path lies along or hugs (a line on a line reads as one)."""
    runs = [list(zip(w, w[1:])) for w in raw.get("wires", []) if isinstance(w, list)]
    for c in raw.get("callouts", []) if isinstance(raw.get("callouts"), list) else []:
        if isinstance(c, dict) and isinstance(c.get("from"), list) and isinstance(c.get("to"), list):
            pts = [c["from"], *(c.get("via") or []), c["to"]]
            runs.append(list(zip(pts, pts[1:])))
    count = 0
    for p, q in zip(path, path[1:]):
        for run in runs:
            for a, b in run:
                if abs(p[1] - q[1]) < EPS and abs(a[1] - b[1]) < EPS and abs(p[1] - a[1]) < near:
                    lo, hi = max(min(p[0], q[0]), min(a[0], b[0])), min(max(p[0], q[0]), max(a[0], b[0]))
                elif abs(p[0] - q[0]) < EPS and abs(a[0] - b[0]) < EPS and abs(p[0] - a[0]) < near:
                    lo, hi = max(min(p[1], q[1]), min(a[1], b[1])), min(max(p[1], q[1]), max(a[1], b[1]))
                else:
                    continue
                if hi - lo > 0.05:
                    count += 1
    return count


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------
def _style(view, work, cmd, profile):
    t = resolve(view, cmd.get("target", ""))
    fields = {k: v for k, v in cmd.items() if k not in ("op", "target")}
    if not fields:
        raise ValueError("style 需要至少一个要改的字段")
    allowed = STYLE_FIELDS.get(t.kind, {})
    unknown = [k for k in fields if k not in allowed]
    if unknown:
        raise ValueError(f"{t.name} 不能改 {', '.join(unknown)}；可改：{', '.join(allowed) or '无'}")
    from .regions import canon, ink_canon
    target = work if t.kind == "figure" else t.item
    block_arrow = t.kind == "arrow" and fields.get("style", t.item.get("style", "block")) == "block"
    changed = []
    for key, value in fields.items():
        if ((t.kind, key) in FILL_FIELDS or (block_arrow and key == "color")) and isinstance(value, str):
            value = value if value in ("white", "none") else canon(value)
        elif (t.kind, key) in INK_FIELDS and isinstance(value, str):
            value = ink_canon(value)
        path = allowed[key]
        holder = target
        for p in path[:-1]:
            holder = holder.setdefault(p, {})
            if not isinstance(holder, dict):
                raise ValueError(f"{t.name} 的 {'.'.join(path[:-1])} 不是对象")
        before = holder.get(path[-1])
        if value is None:
            holder.pop(path[-1], None)
        else:
            holder[path[-1]] = value
        changed.append(f"{key} {before if before is not None else '默认'}→{value if value is not None else '默认'}")
    return f"{t.name}：" + "，".join(changed)


def _add_arrow(view, work, cmd, profile):
    style = cmd.get("style", "line")
    if style not in ("line", "block"):
        raise ValueError("add_arrow 的 style 应为 line（细箭头）或 block（粗箭头）")
    a0, b0 = _anchor(view, cmd.get("from"), "from"), _anchor(view, cmd.get("to"), "to")
    route = cmd.get("route", "auto")
    options = {k: cmd[k] for k in ("color", "label", "label_pos", "dash", "head", "size", "id") if k in cmd}
    from .regions import canon, ink_canon
    if isinstance(options.get("color"), str):
        options["color"] = (canon if style == "block" else ink_canon)(options["color"])
    if style == "line":
        options.setdefault("color", "black")
    if "detail" in cmd:
        if not isinstance(cmd["detail"], bool):
            raise ValueError("detail 应为 true 或 false")
        options["detail"] = cmd["detail"]
    base = _issues(work, profile)
    best, refusal = None, None
    candidates = []
    for rank, (a, b) in enumerate(_variants(view, a0, b0)):
        try:
            candidates += [(len(path), _length(path), rank, a, b, name, path)
                           for name, path in _routes(view, a, b, route, style)]
        except ValueError as exc:
            refusal = refusal or exc
    if not candidates:
        raise refusal or ValueError("找不到箭头的走法")
    # fewest bends, then shortest, then the preferred sides; skip paths through a symbol
    bodies = [b for b in (view.element_box(e.id) for e in view.layout.elements) if b]
    bodies += [view.box(Target("block", i, "", "", d)) for i, d in enumerate(view.raw.get("blocks") or [])
               if isinstance(d, dict)]
    labels = _label_boxes(view)
    ordered = [c[3:] for c in sorted(candidates, key=lambda c: c[:3])]
    clear = [c for c in ordered if not _through_boxes(c[3], bodies)]
    # paths that keep off device labels first, then the ones that skim one
    clear.sort(key=lambda c: bool(_grazes(c[3], labels)))
    candidates = (clear or ordered)[:MAX_TRIALS]
    for a, b, name, path in candidates:
        if "detail" not in cmd:
            # A pointer into a stage frame, not an arrow to a zoomed detail drawing.
            if _points_at_region(view, b.point):
                options["detail"] = False
            else:
                options.pop("detail", None)
        arrow = {"from": _pt(path[0]), "to": _pt(path[-1]), "style": style, **options}
        if len(path) > 2:
            arrow["via"] = [_pt(p) for p in path[1:-1]]
        if style == "line":
            for key, anchor in (("from_anchor", a), ("to_anchor", b)):
                if anchor.persist:
                    arrow[key] = deepcopy(anchor.persist)
        trial = deepcopy(work)
        trial.setdefault("callouts", []).append(arrow)
        try:
            new = list((_issues(trial, profile) - base).elements())
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            new = [("error", "bad-callout", str(exc))]
        errors = [n for n in new if n[0] == "error"]
        along = _overlaps(work, path, NEAR_CM / min(view.s.x, view.s.y))
        grazed = _grazes(path, labels)
        score = (len(errors), len(new) + along + len(grazed), len(path), _length(path))
        if best is None or score < best[0]:
            best = (score, trial, (a, b), new, along, grazed)
        if not new and not along and not grazed:
            break
    score, trial, (a, b), new, along, grazed = best
    if score[0]:
        raise ValueError(f"从 {a.name} 到 {b.name} 的箭头怎么走都会出错：" +
                         "；".join(m for lvl, _, m in new if lvl == "error")[:400])
    work["callouts"] = trial["callouts"]
    if along:
        new = new + [("warning", "arrow-along-line", f"有 {along} 段与已有导线或箭头重合")]
    if grazed:
        new = new + [("warning", "arrow-near-label", f"贴着 {'、'.join(grazed)} 的标签走")]
    bends = len(trial["callouts"][-1].get("via", []))
    shape = "直线" if not bends else f"{bends} 处拐弯的折线"
    note = f"，另有提醒：{'；'.join(m for _, _, m in new)[:200]}" if new else ""
    return f"加箭头 {a.name} → {b.name}（{shape}）{note}"


def _add_region(view, work, cmd, profile):
    members = cmd.get("members")
    if not isinstance(members, list) or not members:
        raise ValueError("add_region 需要 members（器件 ID 列表）")
    ids = []
    for ref in members:
        t = resolve(view, ref)
        if t.kind not in ("element", "module"):
            raise ValueError(f"{t.name} 不是器件或模块，不能作为框的成员")
        ids.append(t.ident)
    from .geometry import region_fit_box
    from .regions import RegionError, canon
    try:
        box = region_fit_box(view.layout, ids, view.s, view.prof)
    except RegionError as exc:
        raise ValueError(str(exc)) from None
    regions = work.setdefault("regions", [])
    used = {r.get("id") for r in regions if isinstance(r, dict)}
    ident = cmd.get("id") or next(f"quick-region-{n}" for n in range(1, 1000) if f"quick-region-{n}" not in used)
    elements = {e.get("id") for e in work.get("elements") or [] if isinstance(e, dict)}
    if all(m in elements for m in ids):
        # Frames around parts follow the house rules: fitted to the members and their
        # leads at render time, with the house tint (see frame_fit.house_regions).
        from .frame_fit import house_regions
        region = {"id": ident, "members": ids, "fit": "members"}
        for key in ("label", "label_pos", "size"):
            if key in cmd:
                region[key] = cmd[key]
        before = list(regions)
        regions.append(region)
        work["regions"] = house_regions(work, {"regions": before})[0]["regions"]
        return f"加框 {ident}（{'、'.join(ids)}；范围和颜色由程序按成员和引线定）"
    region = {"id": ident, "members": ids, "from": _pt((box.x0, box.y0)), "to": _pt((box.x1, box.y1))}
    for key in ("fill", "border", "border_color", "label", "label_pos", "size"):
        if key in cmd:
            region[key] = canon(cmd[key]) if key in ("fill", "border_color") and isinstance(cmd[key], str) \
                and cmd[key] != "none" else cmd[key]
    region.setdefault("fill", "blue")
    regions.append(region)
    return f"加框 {ident}（{'、'.join(ids)}）"


def _add_text(view, work, cmd, profile):
    from .geometry import font_of, text_size
    text = cmd.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("add_text 需要 text")
    near = cmd.get("near", cmd.get("at"))
    side = _side(cmd.get("side", "top"))
    gap = _number(cmd.get("gap", 0.1), "gap", 0, 5)
    size = cmd.get("size")
    w, h = text_size(text, font_of(size, view.prof))
    cx, cy = _place_beside(view, near, side, gap, w, h)
    item = {"at": _pt((cx / view.s.x, cy / view.s.y)), "text": text}
    for key in ("size", "color"):
        if key in cmd:
            item[key] = cmd[key]
    if isinstance(item.get("color"), str):
        from .regions import ink_canon
        item["color"] = ink_canon(item["color"])
    work.setdefault("annotations", []).append(item)
    return f"加文字“{text}”"


def _place_beside(view, near, side, gap, w, h):
    """Centre (cm) of a w x h box placed ``gap`` cm beyond ``side`` of ``near``."""
    if isinstance(near, dict) and "point" in near:
        x, y = _vector(near["point"], "near.point")
        box = (x / view.s.x, y / view.s.y) * 2
    elif isinstance(near, str) and "." in near and resolve_pin(view, near):
        p = resolve_pin(view, near)
        box = (p[0], p[1], p[0], p[1])
    else:
        ref = near.get("target") if isinstance(near, dict) else near
        box = view.box(resolve(view, ref), labels=True)
    x0, y0, x1, y1 = (box[0] * view.s.x, box[1] * view.s.y, box[2] * view.s.x, box[3] * view.s.y)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    return {"top": (cx, y1 + gap + h / 2), "bottom": (cx, y0 - gap - h / 2),
            "left": (x0 - gap - w / 2, cy), "right": (x1 + gap + w / 2, cy)}[side]


def _arrows_through(raw, box):
    """Names of the line arrows with a segment through ``box``."""
    out = []
    for i, c in enumerate(raw.get("callouts", []) if isinstance(raw.get("callouts"), list) else []):
        if not isinstance(c, dict) or not isinstance(c.get("from"), list) or not isinstance(c.get("to"), list):
            continue
        pts = [c["from"], *(c.get("via") or []), c["to"]]
        for p, q in zip(pts, pts[1:]):
            lo_x, hi_x, lo_y, hi_y = min(p[0], q[0]), max(p[0], q[0]), min(p[1], q[1]), max(p[1], q[1])
            if lo_x <= box[2] and box[0] <= hi_x and lo_y <= box[3] and box[1] <= hi_y:
                out.append(f"arrow#{i}")
                break
    return out


def _add_block(view, work, cmd, profile):
    from .geometry import font_of, text_size
    text = cmd.get("text", "")
    if not isinstance(text, str):
        raise ValueError("text 应为文字")
    side = _side(cmd.get("side", "bottom"))
    gap = _number(cmd.get("gap", 0.4), "gap", 0, 10)
    if "size_cm" in cmd:
        w, h = _vector(cmd["size_cm"], "size_cm")
        if w < 0.3 or h < 0.3:
            raise ValueError("size_cm 每边至少 0.3 cm")
    else:
        tw, th = text_size(text or "M", font_of(cmd.get("size"), view.prof))
        w, h = max(tw + 0.4, 1.0), max(th + 0.3, 0.6)
    blocks = work.setdefault("blocks", [])
    used = {b.get("id") for b in blocks if isinstance(b, dict)}
    ident = cmd.get("id") or next(f"block{n}" for n in range(1, 1000) if f"block{n}" not in used)
    if ident in used:
        raise ValueError(f"方块 ID {ident} 已存在")
    extra = {k: cmd[k] for k in ("fill", "border", "color", "size", "icon", "corner_radius", "shadow") if k in cmd}
    base = _issues(work, profile)
    best = None
    for step in (0, 0.3, 0.6, 1.0, 1.5):
        cx, cy = _place_beside(view, cmd.get("near"), side, gap + step, w, h)
        block = {"id": ident, "from": _pt(((cx - w / 2) / view.s.x, (cy - h / 2) / view.s.y)),
                 "to": _pt(((cx + w / 2) / view.s.x, (cy + h / 2) / view.s.y)), "text": text, **extra}
        trial = deepcopy(work)
        trial["blocks"].append(block)
        new = list((_issues(trial, profile) - base).elements())
        pad = (NEAR_CM / view.s.x, NEAR_CM / view.s.y)
        crossed = _arrows_through(work, (block["from"][0] - pad[0], block["from"][1] - pad[1],
                                         block["to"][0] + pad[0], block["to"][1] + pad[1]))
        new += [("warning", "block-on-arrow", f"方块压到 {name}") for name in crossed]
        score = (sum(n[0] == "error" for n in new), len(new), step)
        if best is None or score < best[0]:
            best = (score, trial, new)
        if not new:
            break
    score, trial, new = best
    if score[0]:
        raise ValueError("方块放不下：" + "；".join(m for lvl, _, m in new if lvl == "error")[:400])
    work["blocks"] = trial["blocks"]
    return f"加方块 {ident}“{text}”"


def resolve_pin(view, ref):
    """The pin "S1.g" names; None when ``ref`` names no element, ValueError for a wrong pin."""
    part, _, pin = ref.partition(".")
    element = next((e for e in view.layout.elements if e.id == part), None)
    if element is None:
        return None
    if pin not in element.pins:
        raise ValueError(f"{ref} 不是现有引脚；{part} 的引脚：{'、'.join(element.pins)}")
    return element.pins[pin]


def _add_meter(view, work, cmd, profile):
    from .meters import KINDS
    from .paper_signals import _along_wires
    kind = cmd.get("kind", "current")
    if kind not in KINDS:
        raise ValueError(f"kind 应为 {' / '.join(KINDS)}")
    extra = {k: cmd[k] for k in ("label", "out", "length", "size", "color") if k in cmd}
    sides = [cmd["side"]] if "side" in cmd else [None, "below", "left", "above", "right"]
    if "at" in cmd:
        x, y = _vector(cmd["at"], "at")
        spots = [[_r(x / view.s.x), _r(y / view.s.y)]]
    else:
        near = cmd.get("near")
        p = resolve_pin(view, near) if isinstance(near, str) and "." in near else None
        if p is None:
            raise ValueError("add_meter 需要 near（如 \"S1.d\"，测量符号放在离开这个引脚的导线上）或 at")
        spots = _along_wires(work, list(p)) or _through(work, p)
        if not spots:
            raise ValueError(f"{near} 引出的导线太短或没有直导线，放不下测量符号")
    base = _issues(work, profile)
    best = None
    for at in spots:
        for side in sides:
            mark = {"kind": kind, "at": at, **extra, **({"side": side} if side else {})}
            trial = deepcopy(work)
            trial.setdefault("meters", []).append(mark)
            new = list((_issues(trial, profile) - base).elements())
            score = (sum(n[0] == "error" for n in new), len(new))
            if best is None or score < best[0]:
                best = (score, trial, new)
            if not new:
                break
        if best and not best[2]:
            break
    score, trial, new = best
    if score[0]:
        raise ValueError("测量符号放不下：" + "；".join(m for lvl, _, m in new if lvl == "error")[:400])
    work["meters"] = trial["meters"]
    return f"加测量符号 {kind}" + (f"“{extra['label']}”" if extra.get("label") else "")


def _through(raw, pin):
    """Points either side of a pin that sits inside a wire run (a part tapped onto a bus)."""
    from .paper_signals import SENSOR_STEPS
    out = []
    for step in SENSOR_STEPS:
        for wire in raw.get("wires", []):
            for a, b in zip(wire, wire[1:]):
                if not _on_segment(pin, a, b) or _key(pin) in (_key(a), _key(b)):
                    continue
                k = 0 if abs(a[1] - b[1]) < EPS else 1
                lo, hi = sorted((a[k], b[k]))
                for sign in (1, -1):
                    v = pin[k] + sign * step
                    if lo + 0.15 < v < hi - 0.15:
                        spot = list(pin)
                        spot[k] = _r(v)
                        out.append(spot)
    return out


def _move(view, work, cmd, profile):
    targets = _targets(view, cmd)
    dx, dy = _vector(cmd.get("by"), "by")
    d = view.units(dx, dy)
    with_contents = cmd.get("with_contents", True)
    if not isinstance(with_contents, bool):
        raise ValueError("with_contents 应为 true 或 false")
    for t in targets:
        _shift(view, work, t, d, with_contents)
    return f"移动 {'、'.join(t.name for t in targets)} ({dx:g}, {dy:g}) cm"


def _resize_cmd(view, work, cmd, profile):
    t = resolve(view, cmd.get("target", ""))
    edge = _side(cmd.get("edge"), "edge")
    axis = 0 if edge in ("left", "right") else 1
    by = view.axis_units(_number(cmd.get("by"), "by", -20, 20), axis)
    box = view.box(t)
    outward = 1 if edge in ("right", "top") else -1
    _resize(view, t, edge, _edge_value(box, edge) + outward * by)
    word = {"left": "左", "right": "右", "top": "上", "bottom": "下"}[edge]
    return f"{t.name} 的{word}边{'外扩' if by >= 0 else '内收'} {abs(cmd['by']):g} cm"


def _align(view, work, cmd, profile):
    targets = _targets(view, cmd, 2)
    edge = EDGE_NAMES.get(str(cmd.get("edge", "")).strip().lower())
    if edge is None:
        raise ValueError("edge 应为 left、right、top、bottom、center_x 或 center_y")
    boxes = [view.box(t) for t in targets]
    if any(b is None for b in boxes):
        raise ValueError("有对象没有位置")
    values = [_edge_value(b, edge) for b in boxes]
    to = cmd.get("to", {"left": "min", "bottom": "min", "right": "max", "top": "max"}.get(edge, "first"))
    axis = 0 if edge in ("left", "right", "center_x") else 1
    if to == "min":
        goal = min(values)
    elif to == "max":
        goal = max(values)
    elif to == "first":
        goal = values[0]
    elif to == "mean":
        goal = sum(values) / len(values)
    elif isinstance(to, (int, float)) and not isinstance(to, bool):
        goal = view.axis_units(_number(to, "to"), axis)
    elif isinstance(to, str):
        goal = _edge_value(view.box(resolve(view, to)), edge)
    else:
        raise ValueError("to 应为 min、max、first、mean、对象名称或纸面厘米数")
    for t, value in zip(targets, values):
        delta = goal - value
        if abs(delta) < EPS:
            continue
        if view.is_frame(t) and edge in NORMAL:
            _resize(view, t, edge, goal)
        else:
            _shift(view, work, t, (delta, 0) if axis == 0 else (0, delta))
    return f"对齐 {'、'.join(t.name for t in targets)} 的 {edge}"


def _distribute(view, work, cmd, profile):
    targets = _targets(view, cmd, 2)
    axis_name = cmd.get("axis", "x")
    if axis_name not in ("x", "y"):
        raise ValueError("axis 应为 x（横向）或 y（竖向）")
    axis = 0 if axis_name == "x" else 1
    gap = view.axis_units(_number(cmd["gap"], "gap", 0, 20), axis) if cmd.get("gap") is not None else None
    boxes = [view.box(t) for t in targets]
    order = sorted(range(len(targets)), key=lambda i: boxes[i][axis])
    frames = [view.is_frame(t) for t in targets]
    lo_k, hi_k = (0, 2) if axis == 0 else (1, 3)
    if all(frames):
        # The frames keep their size: each frame moves with everything beyond it (a
        # whole column of the drawing, wires stretching or shortening), so the tints
        # never swell to fake an even gap.
        from .figure_candidates import _stretch
        unit = view.s.x if axis == 0 else view.s.y
        gaps = []
        for i, j in zip(order, order[1:]):
            a, b = boxes[i], boxes[j]
            if b[lo_k] < a[hi_k] - EPS:
                raise ValueError(f"{targets[i].name} 和 {targets[j].name} 重叠，先分开再等距")
            gaps.append((i, j, b[lo_k] - a[hi_k]))
        goal = gap if gap is not None else sum(g for *_, g in gaps) / len(gaps)
        # Far side first, so a cut never shifts a gap still to be cut.
        for i, j, now in reversed(gaps):
            by = goal - now
            if abs(by) < EPS:
                continue
            cut = (boxes[i][hi_k] + boxes[j][lo_k]) / 2
            try:
                _stretch(work, axis_name, round(cut, 4), round(by, 4))
            except ValueError:
                raise ValueError(f"{targets[i].name} 和 {targets[j].name} 之间有器件或连线拐点，"
                                 f"收紧 {abs(by) * unit:.2f} cm 会让它们越过前面的内容；给一个更大的 gap") from None
        return f"{'、'.join(targets[i].name for i in order)} 连同框内器件平移，间距统一为 {goal * unit:.2f} cm"
    if any(frames):
        raise ValueError("框住器件的框和其他对象不能一起等距；分开做两条命令")
    sizes = [boxes[i][hi_k] - boxes[i][lo_k] for i in order]
    if gap is None:
        if len(targets) < 3:
            raise ValueError("两个对象等距需要给 gap；三个以上不给 gap 时首尾不动、中间等分")
        span = boxes[order[-1]][hi_k] - boxes[order[0]][lo_k]
        gap = (span - sum(sizes)) / (len(targets) - 1)
        if gap < 0:
            raise ValueError("这些对象排不开：总长度超过首尾之间的距离")
    pos = boxes[order[0]][hi_k] + gap
    for i in order[1:]:
        delta = pos - boxes[i][lo_k]
        if abs(delta) > EPS:
            _shift(view, work, targets[i], (delta, 0) if axis == 0 else (0, delta))
        pos += boxes[i][hi_k] - boxes[i][lo_k] + gap
    cm = gap * (view.s.x if axis == 0 else view.s.y)
    return f"{'、'.join(targets[i].name for i in order)} 间距统一为 {cm:.2f} cm"


def _delete(view, work, cmd, profile):
    targets = _targets(view, cmd)
    for t in targets:
        if t.kind not in SECTIONS:
            raise ValueError(f"{t.name} 是{KIND_TEXT[t.kind]}，快改只删标注；删器件请用整表修改")
    removal = sorted(((SECTIONS[t.kind], t.index) for t in targets), reverse=True)
    for section, index in removal:
        del work[section][index]
    return f"删除 {'、'.join(t.name for t in targets)}"


def _font(view, work, cmd, profile):
    size = _number(cmd.get("size_pt"), "size_pt", 5, 24)
    refs = cmd.get("targets")
    if not refs:
        work.setdefault("figure", {})["font_pt"] = size
        return f"整张图字号 {size:g} pt"
    targets = _targets(view, cmd)
    for t in targets:
        if t.kind not in SIZE_FIELD:
            raise ValueError(f"{t.name} 没有单独的字号")
        holder = t.item
        path = SIZE_FIELD[t.kind]
        for p in path[:-1]:
            holder = holder.setdefault(p, {})
        holder[path[-1]] = size
    return f"{'、'.join(t.name for t in targets)} 字号 {size:g} pt"


# ---------------------------------------------------------------------------
# drive lines: a controller and one line (or one labelled arrow) per switch gate
# ---------------------------------------------------------------------------
DRIVE_STYLES = ("auto", "wired", "labels")
DRIVE_GAP_CM = 0.5      # controller to the nearest drawn object
DRIVE_STEP_CM = 0.25    # slide step while looking for the controller's place
DRIVE_STUB_CM = 0.3     # straight run into a gate that faces sideways
DRIVE_TRIALS = 12       # placements checked against the drawing check, best first
TAG_ARROW_CM = 0.6      # a labelled drive arrow's length
TAG_PITCH_CM = 0.9      # spacing of labelled drive arrows within one stage
TAG_CLEAR_CM = 0.2      # labelled arrow tips to the circuit
CONTROLLER_LOOK = {"fill": "gray", "corner_radius": 0.12, "shadow": True, "border": "none"}
LABEL_SIDE = {(0, 1): "above", (0, -1): "below", (-1, 0): "left", (1, 0): "right"}
FLIP = {"left": "right", "right": "left", "above": "below", "below": "above"}
SIDE_TEXT = {"top": "上方", "bottom": "下方", "left": "左侧", "right": "右侧"}
# the controller's side becomes "above" in a canonical frame (cm), and back
_TO = {"top": lambda x, y: (x, y), "bottom": lambda x, y: (x, -y),
       "left": lambda x, y: (y, -x), "right": lambda x, y: (y, x)}
_BACK = {"top": lambda u, v: (u, v), "bottom": lambda u, v: (u, -v),
         "left": lambda u, v: (-v, u), "right": lambda u, v: (v, u)}


def _tbox(f, b):
    (ax, ay), (bx, by) = f(b[0], b[1]), f(b[2], b[3])
    return (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))


def _natural(text):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(text))]


def _crosses(p, q, a, b, tol=1e-3):
    """Do a horizontal and a vertical run cross inside both (touching an end is not a crossing)?"""
    if abs(p[1] - q[1]) < EPS and abs(a[0] - b[0]) < EPS:
        (h0, h1), (v0, v1) = (p, q), (a, b)
    elif abs(p[0] - q[0]) < EPS and abs(a[1] - b[1]) < EPS:
        (h0, h1), (v0, v1) = (a, b), (p, q)
    else:
        return False
    x, y = v0[0], h0[1]
    return (min(h0[0], h1[0]) + tol < x < max(h0[0], h1[0]) - tol
            and min(v0[1], v1[1]) + tol < y < max(v0[1], v1[1]) - tol)


def _crossings(path, runs):
    return sum(_crosses(p, q, a, b) for p, q in zip(path, path[1:]) for a, b in runs)


def _points_at_region(view, p):
    """Would the check read an arrow ending at ``p`` as pointing into a region (a zoomed
    detail)? Same reach as validate.DETAIL_REACH, in printed cm."""
    from .validate import DETAIL_REACH
    for i, item in enumerate(view.raw.get("regions") or []):
        try:
            box = view.box(Target("region", i, "", "", item))
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            continue
        if (box[0] * view.s.x - DETAIL_REACH < p[0] * view.s.x < box[2] * view.s.x + DETAIL_REACH and
                box[1] * view.s.y - DETAIL_REACH < p[1] * view.s.y < box[3] * view.s.y + DETAIL_REACH):
            return True
    return False


def _drive_gates(view, cmd):
    refs = cmd.get("gates")
    if refs is None:
        refs = []
        for e in view.layout.elements:
            try:
                _pin_anchor(view, e.id, "g", f"{e.id}.g")
            except ValueError:
                continue
            refs.append(e.id)
        refs.sort(key=lambda r: _natural(next((e.label for e in view.layout.elements if e.id == r), r) or r))
        if not refs:
            raise ValueError("图里没有带门极的开关")
    if not isinstance(refs, list) or not refs:
        raise ValueError("gates 应为开关 ID 列表，例如 [\"S1\", \"S2\"]")
    out = []
    for ref in refs:
        ident = str(ref).partition(".")[0]
        a = _pin_anchor(view, ident, "g", f"{ident}.g")
        if ident in (g[0] for g in out):
            raise ValueError(f"{ident} 重复出现")
        out.append((ident, a))
    return out


def _on_outline_of(box, p, eps=1e-3):
    x0, y0, x1, y1 = box
    on_x = x0 - eps <= p[0] <= x1 + eps
    on_y = y0 - eps <= p[1] <= y1 + eps
    return (on_y and (abs(p[0] - x0) < eps or abs(p[0] - x1) < eps)) or \
        (on_x and (abs(p[1] - y0) < eps or abs(p[1] - y1) < eps))


def _strip_controller(work, ident):
    """The table without the controller block and the arrows that leave it; returns (table, block, count)."""
    table = deepcopy(work)
    blocks = table.get("blocks") if isinstance(table.get("blocks"), list) else []
    block = next((b for b in blocks if isinstance(b, dict) and b.get("id") == ident), None)
    if block is None:
        return table, None, 0
    blocks.remove(block)
    if not blocks:
        table.pop("blocks", None)
    box = (min(block["from"][0], block["to"][0]), min(block["from"][1], block["to"][1]),
           max(block["from"][0], block["to"][0]), max(block["from"][1], block["to"][1]))
    kept, dropped = [], 0
    for c in table.get("callouts") or []:
        leaves = isinstance(c, dict) and (
            (c.get("from_anchor") or {}).get("block") == ident or
            (isinstance(c.get("from"), list) and _on_outline_of(box, c["from"])))
        if leaves:
            dropped += 1
        else:
            kept.append(c)
    if "callouts" in table:
        table["callouts"] = kept
        if not kept:
            table.pop("callouts")
    return table, block, dropped


def _flip_titles(view, table, side, gate_ids):
    """Frame titles on the controller's side move to the far side, all of them so the row
    stays even, when any of those frames holds a driven switch (its lines would cross them)."""
    near = {"top": "above", "bottom": "below"}.get(side)
    if not near:
        return []
    facing = [(i, r) for i, r in enumerate(table.get("regions") or [])
              if isinstance(r, dict) and r.get("label_pos") == near and r.get("label")]
    if not any(g in view.contents(view.box(Target("region", i, "", "", r))) for i, r in facing for g in gate_ids):
        return []
    for _, r in facing:
        r["label_pos"] = FLIP[near]
    return [r.get("label") for _, r in facing]


def _flip_gate_labels(view, table, gates):
    """A device label on its own gate side moves to the other side (the drive line enters there)."""
    out = []
    for ident, a in gates:
        e = next((e for e in table.get("elements", []) if isinstance(e, dict) and e.get("id") == ident), None)
        if e is not None and a.normal and e.get("label_pos") == LABEL_SIDE.get(tuple(a.normal)):
            e["label_pos"] = FLIP[e["label_pos"]]
            out.append(ident)
    return out


def _obstacles(view, table):
    """What drive lines are scored against, in table units: wire runs, every part's box
    grown to its pins (crossing a lead is crossing the part), other blocks, and the
    device labels and frame titles they should keep off."""
    from .geometry import region_label_box
    from .regions import parse_region
    runs = [r for w in table.get("wires", []) if isinstance(w, list) for r in zip(w, w[1:])]
    parts = []
    for e in view.layout.elements:
        b = view.element_box(e.id)
        if not b:
            continue
        parts.append(b)
        for x, y in e.pins.values():   # a part's leads, from each pin to its body, count as wires
            if b[1] <= y <= b[3] and not b[0] <= x <= b[2]:
                runs.append(((x, y), (min(max(x, b[0]), b[2]), y)))
            elif b[0] <= x <= b[2] and not b[1] <= y <= b[3]:
                runs.append(((x, y), (x, min(max(y, b[1]), b[3]))))
    parts += [view.box(Target("block", i, "", "", d)) for i, d in enumerate(table.get("blocks") or [])
              if isinstance(d, dict)]
    labels = _label_boxes(view)
    for i, d in enumerate(table.get("regions") or []):
        try:
            box = region_label_box(parse_region(d, i, view.layout, view.s, view.prof), view.s, view.prof)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            continue
        if box is not None:
            labels[f"region#{i}"] = [view._from_cm_box(box)]
    return runs, parts, labels


def _judge(path, runs, parts, labels):
    return (sum(_through_boxes(path[k:k + 2], parts) for k in range(len(path) - 1)),
            _crossings(path, runs), len(_grazes(path, labels)))


RUN_OUT_CM = (0.3, 0.15, 0.5, 0.8, 1.2, 1.6, 2.0, 2.5)   # how far beside a gate its drive line may come down


def _wired_layouts(view, gates, side, size, obstacles):
    """Every place for the controller on ``side`` (slid along it) with its drive paths, table units.
    Worked in a frame where the controller is above the circuit: each gate gets a column its line
    comes down (the clearest one beside a sideways gate), and the exits follow the columns' order
    around the controller (bottom edge left to right; nested on its two ends), so lines never cross."""
    to, back = _TO[side], _BACK[side]
    sx, sy = view.s.x, view.s.y
    real = lambda p: (lambda x, y: (x / sx, y / sy))(*back(*p))
    fig = view.box(Target("figure", None, "", ""))
    fig_cm = (fig[0] * sx, fig[1] * sy, fig[2] * sx, fig[3] * sy)
    top = _tbox(to, fig_cm)[3]
    y0 = top + DRIVE_GAP_CM
    w, h = size if side in ("top", "bottom") else (size[1], size[0])
    tails = []
    for ident, a in gates:
        P = to(a.point[0] * sx, a.point[1] * sy)
        n = tuple(round(v) for v in to(*a.normal)) if a.normal else None
        body = view.element_box(ident)
        body = _tbox(to, (body[0] * sx, body[1] * sy, body[2] * sx, body[3] * sy)) if body else (P[0],) * 4
        if n is None or n == (0, 1):
            options = [(P[0], [P])]
        elif n[1] == 0:
            options = [(P[0] + n[0] * k, [(P[0] + n[0] * k, P[1]), P]) for k in RUN_OUT_CM]
        else:   # the gate faces away: round the body on either side
            y = P[1] - DRIVE_STUB_CM
            options = [(x, [(x, y), (P[0], y), P]) for k in RUN_OUT_CM
                       for x in (body[2] + k, body[0] - k)]
        cx, tail = min(options, key=lambda o: _judge([real(p) for p in [(o[0], y0), *o[1]]], *obstacles))
        tails.append((ident, cx, tail))
    xs = [cx for _, cx, _ in tails]
    mean = sum(xs) / len(xs)
    lo, hi = min(xs) - w / 2, max(xs) + w / 2
    centres = {round(mean, 3)} | {round(lo + k * DRIVE_STEP_CM, 3)
                                  for k in range(int((hi - lo) / DRIVE_STEP_CM) + 2)}
    for c in sorted(centres):
        x0, x1, y1 = c - w / 2, c + w / 2, y0 + h
        m = min(0.15, w / 4)
        left = sorted([t for t in tails if t[1] < x0 + m], key=lambda t: t[1])
        right = sorted([t for t in tails if t[1] > x1 - m], key=lambda t: -t[1])
        paths, crowded = {}, 0
        bottoms = sorted(cx for _, cx, _ in tails if x0 + m <= cx <= x1 - m)
        crowded += sum(b - a < NEAR_CM for a, b in zip(bottoms, bottoms[1:]))
        for ident, cx, tail in tails:
            if x0 + m <= cx <= x1 - m:
                paths[ident] = [(cx, y0), *tail]
        for group, edge in ((left, x0), (right, x1)):
            if group and h / (len(group) + 1) < NEAR_CM:
                crowded += len(group) - 1
            for i, (ident, cx, tail) in enumerate(group):
                ye = y1 - h * (i + 1) / (len(group) + 1)
                paths[ident] = [(edge, ye), (cx, ye), *tail]
        box_cm = _tbox(back, (x0, y0, x1, y1))
        widen = max(0.0, fig_cm[0] - box_cm[0]) + max(0.0, box_cm[2] - fig_cm[2])
        yield {"side": side, "box": (box_cm[0] / sx, box_cm[1] / sy, box_cm[2] / sx, box_cm[3] / sy),
               "paths": {k: _simplify([real(p) for p in path]) for k, path in paths.items()},
               "crowded": crowded, "widen": widen, "offset": abs(c - mean)}


def _score_wired(view, plan, obstacles):
    runs, parts, labels = obstacles
    paths = list(plan["paths"].values())
    judged = [_judge(p, runs, parts, labels) for p in paths]
    hits, wires, grazed = (sum(j[k] for j in judged) for k in range(3))
    mutual = sum(_crossings(p, list(zip(q, q[1:]))) for i, p in enumerate(paths) for q in paths[i + 1:])
    along = sum(_overlaps(view.raw, p, NEAR_CM / min(view.s.x, view.s.y)) for p in paths)
    bends = sum(len(p) - 2 for p in paths)
    length = sum(_length(p) for p in paths)
    plan["counts"] = {"crossings": mutual + wires, "through": hits, "grazed": grazed, "along": along}
    # a wider figure shrinks everything in the column: worse than skimming a label
    return (hits, mutual + wires, plan["widen"] > 0.05, grazed, plan["crowded"], along, bends,
            round(length, 3), plan["offset"])


def _drive_block(ident, box, text, look):
    return {"id": ident, "from": _pt(box[:2]), "to": _pt(box[2:]), "text": text, **look}


def _drive_arrow(view, path, label=None):
    arrow = {"from": _pt(path[0]), "to": _pt(path[-1]), "style": "line", "color": "black"}
    if len(path) > 2:
        arrow["via"] = [_pt(p) for p in path[1:-1]]
    if label:
        arrow.update(label=label, label_pos="left")
    if _points_at_region(view, path[-1]):
        arrow["detail"] = False
    return arrow


def _labelled(view, table, gates, side, size, look, ident, text):
    """A row of equal short arrows from the controller, one per switch, labelled with its name,
    grouped above (or below) the stage each switch sits in."""
    from .geometry import font_of, text_size
    to, back = _TO[side], _BACK[side]
    sx, sy = view.s.x, view.s.y
    fig = view.box(Target("figure", None, "", ""))
    top = _tbox(to, (fig[0] * sx, fig[1] * sy, fig[2] * sx, fig[3] * sy))[3]
    names = {e.id: (e.label or e.id) for e in view.layout.elements}
    widths = {g: text_size(names[g], font_of(None, view.prof))[0] for g, _ in gates}
    pitch = max(TAG_PITCH_CM, max(widths.values()) + 0.35)
    regions = []
    for i, r in enumerate(view.raw.get("regions") or []):
        try:
            box = view.box(Target("region", i, "", "", r))
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            continue
        regions.append(((box[2] - box[0]) * (box[3] - box[1]), i, set(view.contents(box))))
    groups = {}
    for g, a in gates:
        body = view.element_box(g)
        cx = to(((body[0] + body[2]) / 2) * sx, ((body[1] + body[3]) / 2) * sy)[0]
        home = min((r for r in regions if g in r[2]), default=None)
        key = ("region", home[1]) if home else ("part", g)
        groups.setdefault(key, []).append((g, cx))
    rows = sorted(groups.values(), key=lambda row: sum(c for _, c in row) / len(row))
    xs, last = {}, None
    for row in rows:
        centre = sum(c for _, c in row) / len(row)
        first = centre - pitch * (len(row) - 1) / 2
        if last is not None and first < last + pitch:
            first = last + pitch
        for k, (g, _) in enumerate(row):
            xs[g] = first + k * pitch
        last = first + pitch * (len(row) - 1)
    tip = top + TAG_CLEAR_CM
    y0 = tip + TAG_ARROW_CM
    w, h = size
    left = min(xs[g] - widths[g] for g in xs) - 0.35
    right = max(xs.values()) + 0.35
    if right - left < w:
        mid = (left + right) / 2
        left, right = mid - w / 2, mid + w / 2
    real = lambda u, v: (lambda x, y: (x / sx, y / sy))(*back(u, v))
    box = _tbox(back, (left, y0, right, y0 + h))
    block = _drive_block(ident, (box[0] / sx, box[1] / sy, box[2] / sx, box[3] / sy), text, look)
    arrows = [_drive_arrow(view, [real(xs[g], y0), real(xs[g], tip)], names[g]) for g, _ in gates]
    return block, arrows


def _drive(view, work, cmd, profile):
    from .geometry import font_of, text_size
    style = cmd.get("style", "auto")
    if style not in DRIVE_STYLES:
        raise ValueError(f"style 应为 {'、'.join(DRIVE_STYLES)}（auto 先试连线，有交叉就改标签箭头）")
    sides = [_side(cmd["side"])] if cmd.get("side") is not None else ["top", "bottom", "left", "right"]
    gates = _drive_gates(view, cmd)
    ref = cmd.get("controller")
    ident, text, look = cmd.get("id", "ctrl"), cmd.get("text", "控制器"), dict(CONTROLLER_LOOK)
    if ref is not None:
        t = resolve(view, ref)
        if t.kind != "block":
            raise ValueError(f"controller 应指一个方块（block:<id>），{t.name} 不是")
        ident, text = t.ident or t.item.get("id"), t.item.get("text", "")
        look = {k: v for k, v in t.item.items() if k not in ("id", "from", "to", "text")}
    elif any(isinstance(b, dict) and b.get("id") == ident for b in work.get("blocks") or []):
        raise ValueError(f"方块 ID {ident} 已存在；要沿用它请写 \"controller\": \"block:{ident}\"")
    look.update({k: cmd[k] for k in ("fill", "border", "color", "size", "corner_radius", "shadow") if k in cmd})
    if not isinstance(text, str):
        raise ValueError("text 应为文字")
    stripped, old, dropped = _strip_controller(work, ident)
    if old is not None:
        size = (abs(old["to"][0] - old["from"][0]) * view.s.x, abs(old["to"][1] - old["from"][1]) * view.s.y)
    else:
        tw, th = text_size(text or "M", font_of(look.get("size"), view.prof))
        size = (max(tw + 0.4, 1.0), max(th + 0.3, 0.6))
    base = _issues(work, profile)
    notes = [f"替换原有 {dropped} 根驱动线"] if dropped else []
    gate_ids = [g for g, _ in gates]

    wired, tried = None, []
    if style in ("auto", "wired"):
        flipped = deepcopy(stripped)
        moved_labels = _flip_gate_labels(view, flipped, gates)
        plans = []
        for side in sides:
            table = deepcopy(flipped)
            titles = _flip_titles(View(deepcopy(table), profile), table, side, gate_ids)
            sv = View(deepcopy(table), profile)
            sg = _drive_gates(sv, {"gates": gate_ids})
            obstacles = _obstacles(sv, table)
            for plan in _wired_layouts(sv, sg, side, size, obstacles):
                plan.update(table=table, titles=titles, view=sv)
                plans.append((_score_wired(sv, plan, obstacles), plan))
        plans.sort(key=lambda item: item[0])
        for score, plan in plans[:DRIVE_TRIALS]:
            trial = deepcopy(plan["table"])
            trial.setdefault("blocks", []).append(_drive_block(ident, plan["box"], text, look))
            trial.setdefault("callouts", []).extend(
                _drive_arrow(plan["view"], plan["paths"][g]) for g in gate_ids)
            try:
                errors = [n for n in (_issues(trial, profile) - base).elements() if n[0] == "error"]
            except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
                errors = [("error", "bad", str(exc))]
            tried.append(errors)
            if not errors:
                wired = (score, plan, trial, moved_labels)
                break
        if wired is None and style == "wired":
            raise ValueError("连线画法每个位置都会出错：" + "；".join(m for _, _, m in (tried[0] if tried else []))[:300])
    crossings = wired[1]["counts"]["crossings"] + wired[1]["counts"]["through"] if wired else None
    # one line over one wire is how a single switch is usually drawn; more reads as clutter
    if style == "wired" or (style == "auto" and wired and crossings <= 1 and not wired[1]["counts"]["through"]):
        _, plan, trial, moved_labels = wired
        work.clear()
        work.update(trial)
        c = plan["counts"]
        if moved_labels:
            notes.append(f"{'、'.join(moved_labels)} 的标签挪到门极对面")
        if plan["titles"]:
            notes.append(f"{'、'.join(plan['titles'])} 的标题移到{'下方' if plan['side'] == 'top' else '上方'}")
        detail = f"交叉 {c['crossings']} 处，贴标签 {c['grazed']} 处，与导线重合 {c['along']} 段"
        return (f"驱动 {len(gates)} 个开关（{'、'.join(gate_ids)}）：控制器放在电路{SIDE_TEXT[plan['side']]}，"
                f"逐根连到门极，出线顺序与门极顺序一致；{detail}" + ("；" + "；".join(notes) if notes else ""))
    # labelled arrows
    side = next((s for s in sides if s in ("top", "bottom")), None)
    if side is None:
        raise ValueError("标签箭头画法只能把控制器放在电路上方或下方")
    table = deepcopy(stripped)
    titles = _flip_titles(View(deepcopy(table), profile), table, side, gate_ids)
    sv = View(deepcopy(table), profile)
    block, arrows = _labelled(sv, table, _drive_gates(sv, {"gates": gate_ids}), side, size, look, ident, text)
    table.setdefault("blocks", []).append(block)
    table.setdefault("callouts", []).extend(arrows)
    work.clear()
    work.update(table)
    if titles:
        notes.append(f"{'、'.join(titles)} 的标题移到{'下方' if side == 'top' else '上方'}")
    why = ("按要求" if style == "labels" else
           f"逐根连线最好也有 {crossings} 处交叉" if wired else "逐根连线每个位置都会出错")
    return (f"驱动 {len(gates)} 个开关（{'、'.join(gate_ids)}）：{why}，改用标签箭头，控制器放在电路"
            f"{SIDE_TEXT[side]}，每个开关一根等长短箭头，按所在分级框成组、等距排列"
            + ("；" + "；".join(notes) if notes else ""))


COMMANDS = {"style": _style, "add_arrow": _add_arrow, "add_region": _add_region, "add_text": _add_text,
            "add_block": _add_block,
            "add_meter": _add_meter, "move": _move, "resize": _resize_cmd, "align": _align,
            "distribute": _distribute, "delete": _delete, "font": _font, "drive": _drive}


# ---------------------------------------------------------------------------
# the batch
# ---------------------------------------------------------------------------
def _pins(table):
    return [(e.get("id"), e.get("pins")) for e in table.get("elements", []) if isinstance(e, dict)]


def _refit_stages(table, profile):
    """Stage frames drawn by the paper tools (ids paper-stage-N) hug their parts again
    after the parts moved, keeping their titles and colours. Returns whether any changed."""
    from .paper_stages import language, stage_regions
    regions = table.get("regions") if isinstance(table.get("regions"), list) else []
    stages = [r for r in regions if isinstance(r, dict) and str(r.get("id", "")).startswith("paper-stage-")
              and isinstance(r.get("members"), list) and r["members"] and "from" in r]
    if not stages:
        return False
    others = [r for r in regions if not any(r is st for st in stages)]
    fitted, _ = stage_regions({**table, "regions": others}, profile, language(table),
                              groups=[{"members": r["members"], "label": r.get("label", "")} for r in stages])
    boxes = {tuple(r["members"]): (r["from"], r["to"]) for r in fitted}
    changed = False
    for r in stages:
        box = boxes.get(tuple(r["members"]))
        if box and [r["from"], r["to"]] != list(box):
            r["from"], r["to"] = box
            changed = True
    return changed


def apply(raw: dict, profile: str, commands: list) -> dict:
    """Run ``commands`` on a copy of ``raw``; raise QuickEditError (nothing applied) on any failure.

    Returns {"table", "applied": [one line per command], "new_issues", "fixed_issues"}.
    """
    if not isinstance(raw, dict) or raw.get("kind") == "control":
        raise QuickEditError([{"command": None, "message": "快改命令目前只用于电路图；控制框图请用 edit_candidate"}])
    if not isinstance(commands, list) or not commands:
        raise QuickEditError([{"command": None, "message": "commands 应为非空列表"}])
    if len(commands) > MAX_COMMANDS:
        raise QuickEditError([{"command": None, "message": f"一次最多 {MAX_COMMANDS} 条命令"}])
    profile = get_profile(profile).name
    work = deepcopy(raw)
    before_links = _connections(raw, profile)
    before, scale = _checked(raw, profile)
    current = before
    applied, problems = [], []
    for n, cmd in enumerate(commands, 1):
        op = cmd.get("op") if isinstance(cmd, dict) else None
        if op not in COMMANDS:
            problems.append({"command": n, "op": op, "message": f"第 {n} 条：op 应为 {' / '.join(OPS)} 之一"})
            continue
        trial = deepcopy(work)
        try:
            view = View(trial, profile)
            summary = COMMANDS[op](view, trial, cmd, profile)
            if op in ("move", "align") and _pins(trial) != _pins(work) and _refit_stages(trial, profile):
                summary += "；分级框按新位置重新贴合"
            issues, trial_scale = _checked(trial, profile)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            problems.append({"command": n, "op": op, "message": f"第 {n} 条（{op}）：{exc}"})
            continue
        errors = [m for lvl, code, m in (issues - current).elements() if lvl == "error"]
        if errors:
            hint = ""
            ratio = trial_scale[0] / scale[0] if trial_scale and scale else 1
            # A new print scale can explain new overlaps; a wrong field value is never about scale.
            geometric = not any(" must " in m for m in errors)
            if geometric and ratio < 1 - 1e-6:
                hint = (f"（这条命令让图超出栏宽，整图缩到 {ratio:.0%}，元件和文字相对变大，"
                        "可能因此压到框边；请改成不超出栏宽的改法）")
            elif geometric and ratio > 1 + 1e-6:
                hint = f"（这条命令让图变窄，整图放大到 {ratio:.0%}）"
            problems.append({"command": n, "op": op, "message": f"第 {n} 条（{op}）改完多出检查错误{hint}：" +
                             "；".join(errors[:4])})
            continue
        work, current, scale = trial, issues, trial_scale
        applied.append({"command": n, "op": op, "summary": summary})
    if problems:
        raise QuickEditError(problems)
    after_links = _connections(work, profile)
    if before_links is not None and after_links != before_links:
        changed = sorted(p for p in set(before_links) | set(after_links or {})
                         if (after_links or {}).get(p) != before_links.get(p))
        raise QuickEditError([{"command": None, "message":
                               "这批命令会改变电路连接（" + "、".join(changed[:6]) + "），未执行；"
                               "移动器件时请连同与它相连的部分一起移动，或改用整表修改"}])
    after = current
    new = [{"level": lvl, "code": code, "message": msg} for lvl, code, msg in (after - before).elements()]
    fixed = [{"level": lvl, "code": code, "message": msg} for lvl, code, msg in (before - after).elements()]
    return {"table": work, "applied": applied, "new_issues": new, "fixed_issues": fixed}


# ---------------------------------------------------------------------------
# what a model points at
# ---------------------------------------------------------------------------
def objects(raw: dict, profile: str) -> dict:
    """Every nameable object with its printed position (cm), for choosing names and edges."""
    profile = get_profile(profile).name
    view = View(deepcopy(raw), profile)
    out = {"units": "printed cm; x to the right, y up",
           "scale_cm_per_unit": [round(view.s.x, 4), round(view.s.y, 4)],
           "font_pt": view.prof.font_pt}
    try:
        out["bounds"] = view.to_cm(view.box(Target("figure", None, "", "")))
    except (ValueError, KeyError, TypeError):
        pass
    out["elements"] = []
    for e in view.layout.elements:
        box = view.element_box(e.id)
        entry = {"name": e.id, "kind": e.kind, "box": view.to_cm(box) if box else None,
                 "pins": {k: [round(p[0] * view.s.x, 2), round(p[1] * view.s.y, 2)] for k, p in e.pins.items()}}
        if e.label:
            entry["label"] = e.label
        out["elements"].append(entry)
    if view.assembly:
        out["modules"] = [{"name": f"module:{ident}", "box": view.to_cm(frame)}
                          for ident, frame in view.assembly.frames.items()]
    for kind, section in SECTIONS.items():
        items = raw.get(section)
        if not isinstance(items, list) or not items:
            continue
        rows = []
        for i, item in enumerate(items):
            t = Target(kind, i, item.get("id", "") if isinstance(item, dict) else "", f"{kind}#{i}", item)
            row = {"name": f"{kind}:{item['id']}" if isinstance(item, dict) and isinstance(item.get("id"), str)
                   and kind != "image" else f"{kind}#{i}"}
            words = _labels(kind, item)
            if words and kind != "glyph":
                row["text"] = words[-1]
            try:
                box = view.box(t)
                row["box"] = view.to_cm(box) if box else None
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                row["box"] = None
                row["problem"] = "读不了这一项"
            if kind == "region" and isinstance(item, dict):
                row.update(fill=item.get("fill", "gray"), border=item.get("border", "none"))
                if row.get("box"):
                    row["frames_parts"] = view.is_frame(t)
            if kind == "arrow" and isinstance(item, dict):
                row["style"] = item.get("style", "block")
                for key in ("from_anchor", "to_anchor"):
                    if key in item:
                        row[key] = item[key]
            if kind == "meter" and isinstance(item, dict):
                row["kind"] = item.get("kind")
            rows.append(row)
        out[section if section != "callouts" else "arrows"] = rows
    return out


def brief(raw: dict, profile: str, limit: int = 80) -> str:
    """One line per object for a prompt: name, kind or text, printed box; pins by name only."""
    data = objects(raw, profile)
    lines = []
    for e in data.get("elements", []):
        label = f" {e['label']}" if e.get("label") else ""
        lines.append(f"{e['name']} {e['kind']}{label} box {e['box']} pins {','.join(e['pins'])}")
    for m in data.get("modules", []):
        lines.append(f"{m['name']} box {m['box']}")
    for section in ("regions", "arrows", "annotations", "meters", "blocks", "glyphs", "images"):
        for row in data.get(section, []):
            extra = "".join(f" {k}={row[k]}" for k in ("text", "fill", "style", "kind", "frames_parts")
                            if k in row)
            lines.append(f"{row['name']}{extra} box {row.get('box')}")
    if len(lines) > limit:
        lines = lines[:limit] + [f"…（另有 {len(lines) - limit} 个对象，用 kind#序号 指名）"]
    return "\n".join(lines)
