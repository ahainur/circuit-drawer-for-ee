"""Main circuit and controller composed as one picture.

``joint_sheet`` keeps the controller as the project draws it and looks for lines to it.  A figure made for a paper is
composed the other way round: every block stands where its measured quantity comes down and where its drive signal
has to go up, whatever the project's own control diagram looks like.  Here the caller, usually a model that has seen
the reference picture, places blocks, drivers, panels and sensors freely on the sheet (``arrangement``, in cm); the
program draws them in the borrowed style, finds the lines nobody laid by hand, and takes everything that is said from
the project: which blocks there are, their texts and signs, what is connected with what, which probe feeds which input
and which output drives which switches.  ``content_check.composed`` reads the finished lines back against the project.

Sheet coordinates: x from 0 at the left edge, y up, 0 at the lower edge of the circuit; the controller is usually at y < 0.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import math
import re
from types import SimpleNamespace

from . import control_side as cs, drawing_style as ds, joint_sheet as js, style_parts, wire_router as wr
from .control.check import check as check_control, font_of, port_point, text_box_size, TEXT_PAD, TEXT_PAD_Y, _signal_of
from .control.model import CIRCLE_TYPES
from .free_text import along, centre, line_box
from .geometry import Box, annotation_box, text_size
from .mode_sheet import Sheet, SheetError, bare, caption_text, lettering_room, union
from .profiles import Profile, get_profile
from .protection_chain import drive_signals
from .validate import extent, footprints

Point = tuple[float, float]
FACE = {"e": 0, "n": 1, "w": 2, "s": 3}                 # as in wire_router: right, up, left, down
SNAP = .12                                               # cm: ports nearer to one line than this are drawn on it
UNIT = .75                                               # cm a unit of the project's control diagram takes by default
KEYS = {"blocks", "drivers", "panels", "via", "sensors", "labels", "names", "circuit", "texts", "merge", "trips", "colors", "say"}


@dataclass
class Port:
    """One end of a signal: the project's own name of it and where it is on the sheet."""
    key: str                      # "ff.n", as the project's control table writes it
    block: str
    at: Point = (0.0, 0.0)
    way: int = 0                  # outward direction of the face it is on
    also: list[str] = field(default_factory=list)        # other inputs of the same signal behind the same point of a merged box


@dataclass
class Wire:
    """One signal of the controller with everything it goes to."""
    name: str
    source: Port | None
    sinks: list[Port]
    label: str = ""
    probe: str | None = None
    output: str | None = None
    color: str = "#000000"
    lines: list[list[Point]] = field(default_factory=list)
    dots: list[Point] = field(default_factory=list)


def _number_pair(value, where: str) -> Point:
    if not isinstance(value, (list, tuple)) or len(value) != 2 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in value):
        raise SheetError(f"{where} 写成 [x, y]，单位 cm")
    return float(value[0]), float(value[1])


def _port_text(text: str, where: str) -> tuple[str, float]:
    m = re.fullmatch(r"([ewns])([+-]\d+(?:\.\d+)?)?", str(text))
    if not m:
        raise SheetError(f"{where} 写成 e、w、n、s 之一，后面可以加偏移（cm），例如 s+0.6")
    return m[1], float(m[2] or 0)


# ---- the controller as signals ---------------------------------------------------------------------------
def signals_of(control: dict, reads: dict[str, str], outputs: dict) -> tuple[object, list[Wire], set[str]]:
    """(the project's diagram, its signals, the tags that are drawn as lines instead).  A net label (a tag that reads a port
    elsewhere) becomes a line from that port."""
    first = check_control(control, get_profile("ieee-double"))
    if errors := first.graph_errors():
        raise SheetError("控制图本身没有通过检查，先修好再出图：" + "；".join(errors[:3]))
    from .control.functions import parse as parse_functions
    dia = first.diagram
    functions, _ = parse_functions(control.get("functions"), dia)
    kinds = {b.id: b.type for b in dia.blocks}
    signal = _signal_of(dia, first.geometry.paths)
    wires: dict[int, Wire] = {}
    for lk, k in zip(dia.links, signal):
        wire = wires.setdefault(k, Wire("", None, []))
        if lk.start.block is not None and wire.source is None:
            wire.source = Port(str(lk.start), lk.start.block)
            wire.name = cs._signal_name(lk, functions)
            wire.probe = reads.get(lk.start.block)
        if lk.end.block is not None:
            wire.sinks.append(Port(str(lk.end), lk.end.block))
        if lk.label and js._switches(lk.label) == frozenset():
            wire.label = wire.label or lk.label
    labels = {b.id: b.reads for b in dia.blocks if b.type == "tag" and b.reads is not None}
    begin = {w.source.key: w for w in wires.values() if w.source}
    for bid, port in labels.items():
        for wire in [w for w in wires.values() if w.source and w.source.block == bid]:
            home = begin.setdefault(str(port), wire)
            if home is wire:                             # nothing else leaves that port
                wire.source, wire.probe = Port(str(port), port.block), reads.get(port.block)
            else:
                home.sinks, wire.sinks = home.sinks + wire.sinks, []
                home.label = home.label or wire.label
    leaves = {lk.start.block for lk in dia.links}
    drives = drive_signals(control, outputs)
    gone = {*reads, *labels}                             # tags of measured quantities, and blocks that stand for the power stage
    for wire in wires.values():
        wire.sinks = [p for p in wire.sinks if p.block not in gone]
        wire.output = drives.get(wire.name)
        for p in list(wire.sinks):                       # a tag that only says the signal's name again
            if kinds.get(p.block) == "tag" and p.block not in leaves:
                wire.sinks.remove(p)
                gone.add(p.block)
                text = next(b.text for b in dia.blocks if b.id == p.block)
                wire.label = wire.label or (text if text and not js._switches(text) else "")
    return dia, [w for w in wires.values() if w.sinks or w.output], gone


# ---- blocks where the caller wants them ---------------------------------------------------------------------
@dataclass
class Placed:
    """Where a block stands and which of the project's faces points where."""
    at: Point
    size: tuple[float, float] | None
    faces: dict[str, str]
    flip: set[str]
    label: str | None = None                             # the side its caption stands on
    text: str | None = None                              # what the caller writes in the box instead of the project's words
    caption: str | bool | None = None                    # what the caller writes beside it; false: nothing
    ports: dict[tuple[str, float], tuple[str, float]] = field(default_factory=dict)      # one port of a side elsewhere


MIRROR = {"left": {"e": "w", "w": "e"}, "up": {"e": "n", "w": "s", "n": "w", "s": "e"}, "down": {"e": "s", "w": "n", "n": "e", "s": "w"}, "right": {}}


def _placed(item, bid: str) -> Placed:
    where = f"arrangement.blocks.{bid}"
    if isinstance(item, (list, tuple)):
        return Placed(_number_pair(item, where), None, {}, set())
    if not isinstance(item, dict) or set(item) - {"at", "size", "flow", "faces", "flip", "label", "text", "caption"} or "at" not in item:
        raise SheetError(f"{where} 写成 [x, y]，或者 {{at, size, flow, faces, flip, label, text, caption}}")
    flow = item.get("flow", "right")
    if flow not in MIRROR:
        raise SheetError(f"{where}.flow 是信号的走向，写 right、left、up 或 down")
    faces, ports = {**MIRROR[flow]}, {}
    for a, b in (item.get("faces") or {}).items():
        one, two = (re.fullmatch(r"([ewns])([+-]\d*\.?\d+)?", str(v)) for v in (a, b))
        if not one or not two or two[2] and not one[2]:
            raise SheetError(f"{where}.faces 写成 {{原来的边: 新的边}}，边是 e、w、n、s；只挪一个接线点时写 {{\"w-0.4\": \"s\"}}")
        if one[2]:
            ports[one[1], round(float(one[2]), 4)] = (two[1], float(two[2] or 0))
        else:
            faces[a] = b
    size = _number_pair(item["size"], where + ".size") if item.get("size") is not None else None
    if size and min(size) <= 0:
        raise SheetError(f"{where}.size 要大于 0")
    flip = item.get("flip") or []
    label = item.get("label")
    if label not in (None, "above", "below", "left", "right"):
        raise SheetError(f"{where}.label 是说明文字的位置，写 above、below、left 或 right")
    text, caption = item.get("text"), item.get("caption")
    return Placed(_number_pair(item["at"], where + ".at"), size, faces, set(flip) if not isinstance(flip, str) else {flip}, label,
                  caption_text(text, where + ".text", 60) if text is not None else None,
                  caption_text(caption, where + ".caption", 60) if caption not in (None, False) else caption, ports)


def _table(control: dict, dia, placed: dict[str, Placed], style: dict, gone: set[str], prof: Profile) -> dict:
    """The control table with its blocks where the caller wants them, and no lines: those belong to the sheet."""
    look = cs._look({**control, "links": [], "texts": []}, style)
    sizes = {b.id: b for b in dia.blocks}
    blocks = []
    for b in look["blocks"]:
        bid = b["id"]
        if bid in gone:
            continue
        old, p = sizes[bid], placed[bid]
        turn = lambda side: p.faces.get(side, side)
        if p.ports and (old.type != "block" or old.shape):
            raise SheetError(f"arrangement.blocks.{bid}.faces：只有方框能单独挪一个接线点")
        b.pop("reads", None)
        if p.label:
            b["label_pos"] = p.label
        if p.text is not None:
            if old.type not in ("block", "compare", "tag"):
                raise SheetError(f"arrangement.blocks.{bid}.text：{bid} 不是方框、比较器或常数，文字不能另写")
            if _quantity(old.text) and not _same_quantity(old.text, p.text):
                raise SheetError(f"arrangement.blocks.{bid}.text：{bid} 在工程里是 {old.text}，另写的“{p.text}”要是同一个数、同一种量"
                                 "（可以换词头，例如 65000 写成 65 kHz、8 A 写成 8000 mA；取舍只到写出的最后一位）")
            b["text"] = p.text
            b.pop("icon", None)
        if p.caption is not None:
            b.pop("label", None)
            if p.caption:
                b["label"] = p.caption
        words = b.get("text") or ""
        b["at"] = list(p.at)
        if old.type not in (*CIRCLE_TYPES, "switch"):
            quarter = turn("e") in "ns"
            w, h = (v * UNIT for v in old.size)
            size = [h, w] if quarter and (old.type == "compare" or old.type == "block" and not words) else [w, h]
            if words and old.type in ("block", "tag", "compare"):
                tw, th = text_box_size(words, font_of(b.get("font"), prof), b.get("font_weight", "normal"))
                if old.type == "tag":                                   # no border: its line starts right beside the text
                    size = [0, 0]
                size = [max(size[0], tw + 2 * TEXT_PAD + (.01 if old.type == "tag" else .12)), max(size[1], th + 2 * TEXT_PAD_Y + .06)]
            b["size"] = [round(v, 3) for v in (p.size or size)]
        if old.signs:
            b["signs"] = {_shifted(old, b, p, k[0], float(k[1:] or 0)): v for k, v in old.signs.items()}
        if old.type == "compare":
            b["point"] = turn(old.point)
        if old.type == "switch":
            sx = -1 if turn("e") == "w" else 1
            b["throws"] = {k: [round(p.at[0] + sx * (x - old.at[0]) * UNIT, 3), round(p.at[1] + (y - old.at[1]) * UNIT, 3)]
                           for k, (x, y) in old.throws.items()}
        if old.port_labels:
            b["port_labels"] = {}
            for k, v in old.port_labels.items():
                side, off = re.fullmatch(r"([ewns])([+-][\d.]+)?", k).groups()
                b["port_labels"][_shifted(old, b, p, side, float(off or 0))] = v
        blocks.append(b)
    keep = {k: v for k, v in look.items() if k in ("kind", "name", "profile")}
    return {**keep, "blocks": blocks, "links": []}


PREFIX = {"G": 1e9, "M": 1e6, "k": 1e3, "m": 1e-3, "µ": 1e-6, "μ": 1e-6, "u": 1e-6, "n": 1e-9, "p": 1e-12}


# Units that take a prefix; of any other word the first letter is no prefix (min, mol, p.u.).
UNITS = {"A", "V", "W", "Hz", "s", "F", "H", "Ω", "T", "Wb", "VA", "var", "J", "C", "K", "S", "g", "N", "Nm", "m", "rad", "rad/s", "V/s", "A/s", "V/A"}
ROUNDED = .005                   # a rounding coarser than this says another number, whatever the last digit


def _quantity(text: str | None) -> tuple[float, str, float] | None:
    """(value in the unit without prefix, that unit, half its last written digit) of a text that is one number."""
    plain = re.sub(r"\\(?:mathrm|text|rm|,|;|:|!)|[\s{}$~]", "", (text or "").replace(r"\mu", "µ").replace(r"\Omega", "Ω").replace(r"\%", "%"))
    m = re.fullmatch(r"([+-]?\d+(?:\.(\d+))?)(?:(?:(?:\\times|×|\\cdot)10\^|[eE])([+-]?\d+))?([A-Za-zµμΩ°%/.\\]*)", plain)
    if not m:
        return None
    unit = re.sub(r"[oO]hms?$", "Ω", m[4])
    factor = 10.0 ** int(m[3] or 0)
    if unit[:1] in PREFIX and unit[1:] in UNITS:
        factor, unit = factor * PREFIX[unit[0]], unit[1:]
    elif unit == "%":
        factor *= .01             # stays a percentage: equal to a bare 0.5, never to 0.5 A
    return float(m[1]) * factor, unit, .5 * 10.0 ** -len(m[2] or "") * factor


def _amount(text: str | None) -> float | None:
    """The number a text consists of, with the prefix of its unit: "65000" and "65 kHz" are the same amount."""
    found = _quantity(text)
    return found and found[0]


def _same_quantity(project: str, given: str) -> bool:
    """The same number of the same unit, rounded at most to the last digit written.

    A project that writes the bare number may get its unit here (the notes say whose word it is), but volts
    never stand for amperes."""
    was, now = _quantity(project), _quantity(given)
    if was is None or now is None or was[1] and now[1] and was[1] != now[1]:
        return False
    off = abs(now[0] - was[0])
    return off <= 1e-9 * abs(was[0]) or off <= now[2] * (1 + 1e-9) and off <= ROUNDED * abs(was[0])


def _lettering(report) -> None:
    """Captions beside the blocks lighter than the words in them; a comparator's signs clear of the arrowheads."""
    g, signs = report.geometry, -1
    kinds = {b.id: b.type for b in report.diagram.blocks}
    for i, lb in enumerate(g.labels):
        owner, _, what = lb.owner.rpartition(" ")
        if what == "label" and owner in kinds:
            w, h = text_box_size(lb.text, .9 * lb.pt, "normal")
            body, b = g.bodies[owner], lb.box
            x, y = (b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2
            box = Box(x - w / 2, y - h / 2, x + w / 2, y + h / 2)
            dx = b.x0 - box.x0 if b.x0 >= body.x1 else b.x1 - box.x1 if b.x1 <= body.x0 else 0.0
            dy = b.y0 - box.y0 if b.y0 >= body.y1 else b.y1 - box.y1 if b.y1 <= body.y0 else 0.0
            g.labels[i] = replace(lb, box=Box(box.x0 + dx, box.y0 + dy, box.x1 + dx, box.y1 + dy), pt=.9 * lb.pt, font_weight="normal")
        if what == "sign":
            signs += 1
            if kinds.get(owner) == "compare":
                body, (at, sign) = g.bodies[owner], g.signs[signs]
                k = 1 if body.x0 < at[0] < body.x1 else 0               # beside a flat side that lies level: shift it level
                mid = ((body.x0 + body.x1) / 2, (body.y0 + body.y1) / 2)
                j = 1 - k
                d = math.copysign(.07, at[j] - mid[j])
                at = (at[0] + d, at[1]) if j == 0 else (at[0], at[1] + d)
                g.signs[signs] = (at, sign)
                b = lb.box
                g.labels[i] = replace(lb, box=Box(b.x0 + d, b.y0, b.x1 + d, b.y1) if j == 0 else Box(b.x0, b.y0 + d, b.x1, b.y1 + d))


def _shifted(old, new: dict, p: Placed, side: str, offset: float) -> str:
    """The port ``side+offset`` of the project's block on the placed one, as a control table writes it."""
    face = p.faces.get(side, side)
    if moved := p.ports.get((side, round(offset, 4))):
        return moved[0] + (f"{moved[1]:+.4f}" if moved[1] else "")
    if not offset or old.type in (*CIRCLE_TYPES, "switch"):
        return face
    before = old.size[1 if side in "ew" else 0]
    now = new["size"][1 if face in "ew" else 0]
    off = offset * now / before * (-1 if side in p.flip else 1)
    return f"{face}{off:+.4f}"


def _locate(wires: list[Wire], dia, placed, table, report, s: float) -> None:
    old = {b.id: b for b in dia.blocks}
    new = {b["id"]: b for b in table["blocks"]}
    now = {b.id: b for b in report.diagram.blocks}
    for wire in wires:
        for p in ([wire.source] if wire.source else []) + wire.sinks:
            if p.block not in now:
                continue
            m = re.fullmatch(r"(?:.*)\.([A-Za-z]\w*)([+-][\d.]+)?", p.key)
            side, off = m[1], float(m[2] or 0)
            if side in FACE:
                text = _shifted(old[p.block], new[p.block], placed[p.block], side, off)
                face, shift = text[0], float(text[1:] or 0)
            else:                                               # a pole or a throw of a switch
                face, shift = side, 0.0
            b = now[p.block]
            p.at = port_point(b, face, shift, s)
            p.way = FACE.get(b.port_side(face) if face in FACE else {"in": "w"}.get(face, "e"), 0)
    for wire in wires:                                   # two ports that all but face each other: one straight line
        for p in wire.sinks:
            q = wire.source
            if q is None or q.block not in now or (q.way + 2) % 4 != p.way:
                continue
            k = 0 if p.way in (1, 3) else 1
            if not 1e-6 < abs(p.at[k] - q.at[k]) < SNAP:
                continue
            mine = p if now[p.block].type not in (*CIRCLE_TYPES, "switch") else q if now[q.block].type not in (*CIRCLE_TYPES, "switch") else None
            if mine:
                other = q if mine is p else p
                mine.at = (other.at[0], mine.at[1]) if k == 0 else (mine.at[0], other.at[1])


# ---- several blocks shown as one box ------------------------------------------------------------------------------
@dataclass
class Merged:
    """Blocks of the project drawn as one named box.  The name is the caller's; what goes in and out is the project's."""
    name: str
    blocks: list[str]
    lines: list[str]
    box: Box
    ports: dict[str, str]


def least_box(lines: list[str], style: dict) -> tuple[float, float]:
    """The smallest merged box that holds these lines in the lettering of the style."""
    pt = style["text"]["size_pt"] * ds.WIDTH[style["text"]["family"]]
    sizes = [text_box_size(w, pt * (1 if i == 0 else .85), style["blocks"]["style" if i == 0 else "second"]) for i, w in enumerate(lines)]
    return max(a for a, _ in sizes) + .1, sum(b for _, b in sizes) + .12 + .06 * (len(sizes) - 1)


def _merged(items, dia, gone: set[str], given: dict, style: dict) -> list[Merged]:
    out, seen, known = [], set(), {b.id for b in dia.blocks}
    if items is not None and not isinstance(items, dict):
        raise SheetError("arrangement.merge 写成 {名字: {blocks, text, at, size, ports}}")
    for name, m in (items or {}).items():
        where = f"arrangement.merge.{name}"
        if not isinstance(m, dict) or set(m) - {"blocks", "text", "at", "size", "ports"} or not isinstance(m.get("blocks"), list) or not m["blocks"] or "at" not in m:
            raise SheetError(f"{where} 写成 {{blocks: [方块], text: 一行或几行, at, size, ports: {{连线的端点: 边}}}}")
        if name in known:
            raise SheetError(f"{where}：这个名字已经是控制方块的编号，换一个")
        if strange := [str(b) for b in m["blocks"] if b not in known or b in gone]:
            raise SheetError(f"{where}.blocks 里的 {'、'.join(strange)} 不是图上要画的控制方块")
        if twice := [b for b in m["blocks"] if b in seen or b in given]:
            raise SheetError(f"{where}.blocks 里的 {'、'.join(twice)} 又单独摆了一次，或者并进了两个框")
        seen |= set(m["blocks"])
        text = m.get("text")
        lines = [caption_text(v, where + ".text", 80) for v in ([text] if isinstance(text, str) else text or [])]
        if not lines or not all(lines):
            raise SheetError(f"{where}.text 要写明这个框代表什么")
        least = least_box(lines, style)
        w, h = _number_pair(m["size"], where + ".size") if m.get("size") else (least[0] + .2, least[1] + .1)
        if w < least[0] or h < least[1]:
            raise SheetError(f"{where}.size 放不下文字：至少 {least[0]:.2f} x {least[1]:.2f} cm")
        x, y = _number_pair(m["at"], where + ".at")
        out.append(Merged(name, list(m["blocks"]), lines, Box(x - w / 2, y - h / 2, x + w / 2, y + h / 2), dict(m.get("ports") or {})))
    return out


def _face_point(box: Box, text, where: str, opposite: Port | None = None, last: Point | None = None) -> tuple[Point, int]:
    """A point on the edge of a box, written "s" or "s+0.6"; without a shift, straight across from where the line comes from."""
    face, off = _port_text(text, where)
    k = 0 if face in "ns" else 1
    middle, half = centre(box), ((box.x1 - box.x0) if k == 0 else (box.y1 - box.y0)) / 2
    come = last or (opposite.at if opposite and opposite.way == (FACE[face] + 2) % 4 else None)
    if text == face and come and abs(come[k] - middle[k]) <= half - .05:
        off = come[k] - middle[k]
    if abs(off) > half - .05:
        raise SheetError(f"{where} 的偏移超出了框的边")
    return {"e": (box.x1, middle[1] + off), "w": (box.x0, middle[1] + off), "n": (middle[0] + off, box.y1), "s": (middle[0] + off, box.y0)}[face], FACE[face]


def _spread_ends(wires: list[Wire], merged: list[Merged], drivers: list[dict], asked: list[dict], signals: dict, gone: set[str], via: dict, least: float) -> None:
    """Lines that were only told the side of a box ("n", not "n+0.4") and would end on one spot are set apart along that side, in the
    order of where they come from or go to."""
    home = {b: m for m in merged for b in m.blocks}
    by_hand = lambda key, k: via[key][k] if isinstance(via.get(key), list) and via[key] else None

    def beyond(wire: Wire, key: str, box: Box) -> Point:
        if point := by_hand(key, -1):
            return tuple(point)
        if not wire.source:
            return centre(box)
        if wire.source.block in gone:
            return min((p.at for p in signals[wire.probe].places), key=lambda p: math.dist(p, centre(box))) if wire.probe in signals and signals[wire.probe].places else centre(box)
        return wire.source.at

    for where, box, told, inputs in [*((f"arrangement.merge.{m.name}.ports", m.box, m.ports, None) for m in merged),
                                     *((f"arrangement.drivers[{i}].inputs", d["box"], ask["inputs"], d["inputs"]) for i, (d, ask) in enumerate(zip(drivers, asked)))]:
        ends = []                                          # (side, place along it, may move, what lies beyond, put it there)
        if inputs is not None:
            for o, (at, way) in inputs.items():
                wire = next(w for w in wires if w.output == o)
                ends.append((way, at, told[o] in FACE, beyond(wire, f"drive:{o}", box), lambda p, o=o, way=way, inputs=inputs: inputs.__setitem__(o, (p, way))))
        else:
            for wire in wires:
                for p in [wire.source, *wire.sinks]:
                    if p is None or home.get(p.block) is None or home[p.block].box is not box or p.key.startswith("trip:"):
                        continue
                    text = next((told[k] for k in [p.key, *p.also] if k in told), "")
                    goals = [by_hand(q.key, 0) or q.at for q in wire.sinks]
                    far = beyond(wire, p.key, box) if p is not wire.source else tuple(sum(q[k] for q in goals) / len(goals) for k in (0, 1)) if goals else centre(box)
                    ends.append((p.way, p.at, text in FACE, far, lambda at, p=p: setattr(p, "at", at)))
        for way in {e[0] for e in ends}:
            row = [e for e in ends if e[0] == way]
            k = 1 if way % 2 == 0 else 0
            low, high = (box.x0, box.x1) if k == 0 else (box.y0, box.y1)
            free, kept = [e for e in row if e[2]], [e[1][k] for e in row if not e[2]]
            spots = sorted(e[1][k] for e in row)
            if not free or all(b - a > least - 1e-6 for a, b in zip(spots, spots[1:])):
                continue
            pitch = (high - low) / len(row)
            if pitch < least:
                raise SheetError(f"{where}：有 {len(row)} 根线接在同一条边上，挤不下；这条边至少要 {least * len(row) + .02:.2f} cm 长，或者分到几条边上")
            slots = [low + pitch * (i + .5) for i in range(len(row))]
            level = sorted(e[3][k] for e in free)
            if not kept and low + .1 < level[0] and level[-1] < high - .1 and all(b - a > least - 1e-6 for a, b in zip(level, level[1:])):
                slots = level                                    # each straight across from where it leads
            for v in kept:                                 # the ends the caller placed keep their spot
                slots.remove(min(slots, key=lambda q: abs(q - v)))
            if any(abs(a - v) < least - 1e-6 for a in kept for v in slots):
                raise SheetError(f"{where}：有几根线在同一条边上挤到一起，给每一根都写上偏移，例如 \"n-0.4\"、\"n+0.4\"，相隔至少 {least:.2f} cm")
            for e, v in zip(sorted(free, key=lambda e: e[3][k]), slots):
                e[4]((v, e[1][1]) if k == 0 else (e[1][0], v))


def _through(wires: list[Wire], merged: list[Merged], gone: set[str], via: dict) -> list[Wire]:
    """The signals once some blocks are one box: what stays inside is not drawn, the rest ends on the box."""
    home = {b: m for m in merged for b in m.blocks}
    out, used = [], set()
    for wire in wires:
        inside = home.get(wire.source.block) if wire.source and wire.source.block not in gone else None
        sinks: list[Port] = []
        for p in wire.sinks:
            m = home.get(p.block)
            if m is not None and m is inside:
                continue
            twin = next((q for q in sinks if m is not None and home.get(q.block) is m), None)
            if twin:
                twin.also.append(p.key)
                used.add(p.key)
            else:
                sinks.append(p)
        wire.sinks = sinks
        for p in sinks:                                    # several inputs behind one point: the way there may be told by any of them
            for k in p.also:
                if k in via and p.key not in via:
                    via[p.key] = via.pop(k)
        if not sinks and not wire.output:
            continue
        out.append(wire)
        ends = ([(wire.source, None, None)] if inside else []) + [(p, wire.source if wire.source and wire.source.block not in gone else None, via.get(p.key)) for p in sinks if p.block in home]
        for p, other, before in ends:
            m = home[p.block]
            text = next((m.ports[k] for k in [p.key, *p.also] if k in m.ports), None)
            if text is None:
                raise SheetError(f"arrangement.merge.{m.name}.ports 还要写 {p.key} 接在框的哪一边，例如 \"n\" 或 \"n+0.5\"")
            used.add(p.key)
            p.at, p.way = _face_point(m.box, text, f"arrangement.merge.{m.name}.ports.{p.key}", other, before[-1] if isinstance(before, list) and before else None)
    for m in merged:
        if strange := [k for k in m.ports if k not in used and not k.startswith("trip")]:
            raise SheetError(f"arrangement.merge.{m.name}.ports 里的 {'、'.join(strange)} 不进出这个框")
    return out


def _trips(items, loop: dict, dia, wires: list[Wire], merged: list[Merged], drivers: list[dict], via: dict) -> list[dict]:
    """Lines from the latches of the protections to the driver box they block."""
    from .protection_chain import prefix
    declared = loop.get("protection") or []
    single = isinstance(declared, dict)
    known = {b.id for b in dia.blocks}
    latches = {f"{prefix(p, single)}latch": p for p in ([declared] if single else declared) if (single or p.get("name")) and f"{prefix(p, single)}latch" in known}
    if items is None:
        return []
    if not isinstance(items, list):
        raise SheetError("arrangement.trips 写成 [{from: 锁存方块或合并框, port: 边, to: 驱动框的边, label}]")
    home = {b: m for m in merged for b in m.blocks}
    out = []
    for i, item in enumerate(items):
        where = f"arrangement.trips[{i}]"
        if not isinstance(item, dict) or set(item) - {"from", "port", "to", "label"} or not {"from", "to"} <= set(item):
            raise SheetError(f"{where} 写成 {{from: 锁存方块或合并框, port: 边, to: 驱动框的边, label}}")
        box = next((m for m in merged if m.name == item["from"]), None)
        mine = [k for k in latches if (home.get(k) is box if box else k == item["from"])]
        if not mine:
            raise SheetError(f"{where}.from：{item['from']} 里没有保护的锁存；有 {'、'.join(latches) or '（工程没有声明保护）'}")
        stopped = {o for k in mine for o in latches[k].get("outputs") or loop.get("outputs") or []}      # default: every output
        target = next((d for d in drivers if stopped <= set(d["inputs"])), None)
        if target is None:
            raise SheetError(f"{where}：这几路保护关断的是 {'、'.join(sorted(stopped))}，它们不在同一个驱动框里")
        key = f"trip:{item['from']}"
        before = via.get(key)
        if box:
            at, way = _face_point(box.box, item.get("port") or "w", where + ".port")
            wire = Wire(key, Port(key + ".out", box.name, at, way), [])
            wires.append(wire)
        else:
            wire = next(w for w in wires if w.source and w.source.block == item["from"])
        at, way = _face_point(target["box"], item["to"], where + ".to", wire.source, before[-1] if isinstance(before, list) and before else None)
        wire.sinks.append(Port(key, "", at, way))
        if item.get("label"):
            wire.label = caption_text(item["label"], where + ".label", 40)
        out.append({"key": key, "latches": mine, "outputs": sorted(stopped), "driver": drivers.index(target), "from": box.name if box else item["from"],
                    "label": wire.label if item.get("label") else ""})
    return out


def _undrawn(loop: dict, dia, trips: list[dict]) -> list[str]:
    """The protections whose way to the driver the picture does not show, and what each of them blocks."""
    from .protection_chain import prefix
    declared = loop.get("protection") or []
    single = isinstance(declared, dict)
    drawn, known = {k for t in trips for k in t["latches"]}, {b.id for b in dia.blocks}
    left = []
    for i, p in enumerate([declared] if single else declared, 1):
        latch = f"{prefix(p, single)}latch" if single or p.get("name") else None
        if latch is None or latch not in drawn:
            left.append(f"{p.get('name') or (latch if latch in known else f'第 {i} 项')}（关断 {'、'.join(p.get('outputs') or loop.get('outputs') or [])}）")
    return [f"工程里的保护 {'、'.join(left)} 动作后关断驱动的线没有画；要画的话写 arrangement.trips"] if left else []


# ---- the drivers ------------------------------------------------------------------------------------------
def _drivers(items, wires: list[Wire], loop: dict, layout, dia, lang: str, style: dict, frames: list[Box], groups, circuit: Box, pins: dict,
             via: dict) -> list[dict]:
    outputs = loop.get("outputs") or {}
    known = [w.output for w in wires if w.output]
    if not known:
        if items:
            raise SheetError("控制器没有驱动开关，arrangement.drivers 没有东西可画")
        return []
    if not isinstance(items, list) or not items:
        raise SheetError(f"arrangement.drivers 要写出驱动框：[{{at, size, inputs: {{输出: 边}}}}]；控制器的输出有 {'、'.join(known)}")
    seen: set[str] = set()
    out = []
    for i, d in enumerate(items):
        where = f"arrangement.drivers[{i}]"
        if not isinstance(d, dict) or set(d) - {"at", "size", "inputs", "gates"} or not isinstance(d.get("inputs"), dict) or not d["inputs"]:
            raise SheetError(f"{where} 写成 {{at, size, inputs: {{输出: 边}}, gates: [{{from, switches}}]}}")
        if strange := [o for o in d["inputs"] if o not in known]:
            raise SheetError(f"{where}.inputs 里的 {'、'.join(strange)} 不是控制器的输出；有 {'、'.join(known)}")
        if twice := [o for o in d["inputs"] if o in seen]:
            raise SheetError(f"{where}：{'、'.join(twice)} 已经接到别的驱动框")
        seen |= set(d["inputs"])
        mine = [(o, outputs[o]) for o in d["inputs"]]
        told = js._driver(mine, layout, dia.blocks, lang, style, second=js.SECOND)
        x, y = _number_pair(d.get("at"), where + ".at")
        least = max(a for a, _ in told["sizes"]) + .1, told["thick"] - .1
        w, h = _number_pair(d["size"], where + ".size") if d.get("size") else (least[0] + .2, told["thick"])
        if not (w >= least[0] and h >= least[1] or h >= least[0] and w >= least[1]):
            raise SheetError(f"{where}.size 放不下“{' / '.join(told['words'])}”：至少 {least[0]:.2f} x {least[1]:.2f} cm（竖放则对调）")
        box = Box(x - w / 2, y - h / 2, x + w / 2, y + h / 2)

        inputs = {}
        for o, text in d["inputs"].items():
            before = via.get(f"drive:{o}")
            inputs[o] = _face_point(box, text, f"{where}.inputs.{o}", next(w.source for w in wires if w.output == o), before[-1] if isinstance(before, list) and before else None)
        gates = []
        wanted = d.get("gates") or _arrows(box, [[n for n in dict.fromkeys([*cfg.get("switches", []), *cfg.get("complement", [])]) if n in told["targets"]] for _, cfg in mine],
                                           pins, frames, groups, circuit)
        named: list[str] = []
        for k, g in enumerate(wanted):
            at = f"{where}.gates[{k}]"
            if not isinstance(g, dict) or set(g) - {"from", "switches", "to"} or not isinstance(g.get("switches"), list) or not g["switches"]:
                raise SheetError(f"{at} 写成 {{from: 边, switches: [开关]}}")
            if strange := [t for t in g["switches"] if t not in told["targets"]]:
                raise SheetError(f"{at}：{'、'.join(map(str, strange))} 不由这个驱动框驱动；它驱动 {'、'.join(told['targets'])}")
            named += g["switches"]
            start, way = _face_point(box, g.get("from", "n"), at + ".from")
            home = [b for b, members in zip(frames, groups) if set(g["switches"]) <= set(members)] or [circuit]
            b = home[0]
            line = _to_box(start, way, b)
            if line is None:
                raise SheetError(f"{at}：从驱动框的这一边直着出去碰不到 {'、'.join(g['switches'])} 所在的框（{b.x0:.2f} 到 {b.x1:.2f} cm）；换一条边、加偏移或挪动驱动框")
            text = ", ".join(dict.fromkeys(told["label"](t) for t in sorted(g["switches"], key=js._natural)))
            gates.append({"line": line, "switches": list(g["switches"]), "text": text, "home": b})
        if sorted(named) != sorted(told["targets"]):
            raise SheetError(f"{where}.gates 要把 {'、'.join(told['targets'])} 各写一次")
        out.append({**told, "box": box, "inputs": inputs, "gates": gates, "upright": w < least[0]})
    if rest := [o for o in known if o not in seen]:
        raise SheetError(f"arrangement.drivers 里没有写 {'、'.join(rest)} 接到哪个驱动框")
    return out


def _arrows(box: Box, sets: list[list[str]], pins: dict, frames: list[Box], groups, circuit: Box) -> list[dict]:
    """One arrow for each leg an output drives, under that leg where the driver box reaches it."""
    found: list[dict] = []
    legs: list[tuple[Box, list[str]]] = []
    for switches in sets:
        here: dict[tuple, tuple] = {}
        for n in switches:
            home = next((b for b, members in zip(frames, groups) if n in members), circuit)
            spot = [p for k, p in pins.items() if k.split(".")[0] == n and k.split(".")[-1] not in ("g", "gate")]
            k = 0 if home.y0 >= box.y1 or home.y1 <= box.y0 else 1
            place = sum(p[k] for p in spot) / len(spot)
            key = next((q for q in here if q[0] == (home.x0, home.y0) and abs(q[1] - place) < .3), ((home.x0, home.y0), place))
            here.setdefault(key, (home, []))[1].append(n)
        legs += here.values()
    for home, switches in legs:
        face = "n" if home.y0 >= box.y1 else "s" if home.y1 <= box.y0 else "e" if home.x0 >= box.x1 else "w"
        k = 0 if face in "ns" else 1
        near = [p[k] for n, p in pins.items() if n.split(".")[0] in switches and n.split(".")[-1] not in ("g", "gate")]
        want = (min(near) + max(near)) / 2
        same = next((f for f in found if f["home"] == home and abs(f["want"] - want) < .3), None)
        if same:
            same["switches"] += [n for n in switches if n not in same["switches"]]
        else:
            found.append({"home": home, "face": face, "k": k, "want": want, "switches": list(switches)})
    for f in found:
        lo, hi = (max(box.x0, f["home"].x0), min(box.x1, f["home"].x1)) if f["k"] == 0 else (max(box.y0, f["home"].y0), min(box.y1, f["home"].y1))
        f["room"] = lo + .15, hi - .15
        f["at"] = min(max(f["want"], lo + .15), max(hi - .15, lo + .15))
    for home, face in dict.fromkeys(((f["home"].x0, f["home"].y0), f["face"]) for f in found):
        row = sorted((f for f in found if (f["home"].x0, f["home"].y0) == home and f["face"] == face), key=lambda f: f["want"])
        if any(b["at"] - a["at"] < .4 for a, b in zip(row, row[1:])):
            (lo, hi), n = row[0]["room"], len(row)
            for i, f in enumerate(row):
                f["at"] = lo + (hi - lo) * (i + .5) / n
    middle = (box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2
    return [{"from": f"{f['face']}{f['at'] - middle[f['k']]:+.4f}", "switches": f["switches"]} for f in found]


def _clear_of_rails(b: Box, wires) -> Box:
    """Where an arrow to parts without a frame ends: short of the outermost wires, so it does not look connected to one."""
    xs, ys = [p[0] for w in wires for p in w], [p[1] for w in wires for p in w]
    gap = .18
    return Box(min(b.x0, min(xs) - gap), min(b.y0, min(ys) - gap), max(b.x1, max(xs) + gap), max(b.y1, max(ys) + gap))


def _to_box(start: Point, way: int, b: Box) -> list[Point] | None:
    """Straight on from a face to the near edge of a box."""
    x, y = start
    if way in (1, 3):
        end = b.y0 if way == 1 else b.y1
        return [start, (x, end)] if b.x0 + .05 < x < b.x1 - .05 and (end - y) * (1 if way == 1 else -1) > .15 else None
    end = b.x0 if way == 0 else b.x1
    return [start, (end, y)] if b.y0 + .05 < y < b.y1 - .05 and (end - x) * (1 if way == 0 else -1) > .15 else None


# ---- the circuit on its sheet ------------------------------------------------------------------------------------
def _with_room(raw: dict, style: dict, lang, frames, room: float, gaps: list, control: bool = True, cells: bool = True) -> tuple[dict, list]:
    """The circuit part, with its columns opened a little where a stage frame would run over a neighbour or a name, or a
    neighbour stands on the tinted ground of a transformer (that only while the sheet has the width)."""
    s0, gaps, opened_here, settled = .4, list(gaps), {}, None

    def crowded(base, pairs):
        if pairs:
            base["notes"].append(f"变压器 {'、'.join(sorted({t for t, *_ in pairs}))} 的灰底上还有 {'、'.join(dict.fromkeys(o for _, o, _ in pairs))}："
                                 "图纸宽度不够自动拉开，可以加大 sheet.width_cm，或用 circuit.open 换个地方腾宽度")
        return base
    for turn in range(8):
        try:
            base = js.circuit_part(raw, style, lang=lang, frames=frames, room=room, gaps=gaps, cells=cells, control=control)
        except js.FramesError as exc:
            sides = [(members, side) for members in exc.groups for side in ("left", "right")]
            if settled:
                return crowded(settled[0], settled[2]), settled[1]
            if turn == 7:
                raise
            error = exc
        except SheetError as exc:
            if settled:
                return crowded(settled[0], settled[2]), settled[1]
            if not opened_here or not frames:
                raise
            raise SheetError(f"框要和旁边的器件分开，已经在 {'、'.join(opened_here)} 的右边一共拉开 {s0 * sum(opened_here.values()):g} cm，"
                             f"{style['sheet']['width_cm']:g} cm 宽的图纸放不下了：把画法表的 sheet.width_cm 加大，少画几个框，"
                             f"或者把紧挨着的器件写进同一个框（{exc}）") from None
        else:
            wide, s = lettering_room(base["prof"], style), base["report"].scale
            boxes = js.frame_boxes(base["frame_items"], base["frames"], s, style["frames"], ds.WIDTH[style["text"]["family"]])
            fps, sides = footprints(base["layout"], s, wide), []
            for r, b in zip(base["frame_items"], boxes):
                for what, side in _under_edge(b, fps, lambda x: x, base["layout"], s, wide):
                    if side in ("left", "right"):
                        sides.append((r["members"], side))
            if not sides:
                ground = style_parts.on_ground(base["layout"], s, wide, style)
                settled = base, list(gaps), ground
                sides = [([t], side) for t, side in dict.fromkeys((t, side) for t, _, side in ground)]
            if not sides or turn == 7:
                return (crowded(base, settled[2]) if settled else base), gaps
            error = None
        parts = opened_parts(raw, gaps)
        more = []
        for members, side in sides:
            xs = {n: [p[0] for p in e["pins"].values()] for n, e in parts.items()}
            members = [m for m in members if m in xs]                  # without the diodes and capacitances added beside a switch
            inside = [x for m in members for x in xs[m]]
            if side == "right":
                more.append(max(members, key=lambda m: max(xs[m])))
            else:
                before = [n for n in xs if n not in members and max(xs[n]) <= min(inside) + 1e-6]
                if before:
                    more.append(max(before, key=lambda n: max(xs[n])))
        more = [{"right_of": n, "by": s0} for n in dict.fromkeys(more) if opened_here.get(n, 0) < 2]     # twice in vain: it is not the width
        for m in more:
            opened_here[m["right_of"]] = opened_here.get(m["right_of"], 0) + 1
        if not more:
            if error:
                raise error
            return (crowded(base, settled[2]) if settled else base), gaps
        gaps += more
    return base, gaps


def _redrawn(raw: dict, item) -> tuple[dict, list[str]]:
    """The project's circuit laid out afresh by the caller: the same parts and pins at other places, with wires of their own.
    ``content_check.wiring`` holds it against the project pin by pin."""
    where = "arrangement.circuit.redraw"
    if not isinstance(item, dict) or set(item) - {"parts", "wires", "hops"} or not isinstance(item.get("parts"), dict) or not isinstance(item.get("wires"), list):
        raise SheetError(f"{where} 写成 {{parts: {{器件: {{pins: {{引脚: [x, y]}}, label_pos}}}}, wires: [[[x, y], ...], ...], hops: [[x, y]]}}")
    known = {e["id"]: e for e in raw["elements"]}
    if strange := [n for n in item["parts"] if n not in known]:
        raise SheetError(f"{where}.parts 里的 {'、'.join(strange)} 不是主电路的器件；有 {'、'.join(known)}")
    points = lambda v, at: [list(_number_pair(p, at)) for p in v] if isinstance(v, list) else _number_pair(v, at)
    elements = []
    for n, e in known.items():
        new = item["parts"].get(n)
        if new is None:
            elements.append(e)
            continue
        if not isinstance(new, dict) or set(new) - {"pins", "label_pos"} or not isinstance(new.get("pins"), dict) or set(new["pins"]) != set(e["pins"]):
            raise SheetError(f"{where}.parts.{n} 写成 {{pins: {{{'、'.join(e['pins'])} 各一个 [x, y]}}, label_pos: left/right/above/below}}")
        pins = {k: list(_number_pair(new["pins"][k], f"{where}.parts.{n}.{k}")) for k in e["pins"]}
        elements.append({**e, "pins": pins, **({"label_pos": new["label_pos"]} if new.get("label_pos") else {})})
    lost = [js._plain_text(a.get("text") or "") for a in raw.get("annotations") or []]
    out = {**raw, "elements": elements, "wires": [points(w, f"{where}.wires[{i}]") for i, w in enumerate(item["wires"])],
           "hops": points(item.get("hops") or [], f"{where}.hops"), "annotations": []}
    out.pop("regions", None)
    return out, ["主电路按 arrangement.circuit.redraw 重新摆放，接线已和工程逐引脚核对"] + ([f"原图上另写的 {'、'.join(lost)} 没有画"] if lost else [])


def opened_parts(raw: dict, gaps: list) -> dict:
    return {e["id"]: e for e in js.opened(bare(raw), gaps)["elements"]}


def _ground(raw: dict, style: dict, lang: str | None, frames, circuit, names, texts=None) -> SimpleNamespace:
    """The circuit where the sheet has it (lower edge at y = 0) and the controller as signals."""
    width = style["sheet"]["width_cm"]
    if circuit is not None and (not isinstance(circuit, dict) or set(circuit) - {"from", "to", "open", "redraw"} or not isinstance(circuit.get("open", []), list)
                                or not all(type(circuit.get(k, 0)) in (int, float) for k in ("from", "to"))):
        raise SheetError("arrangement.circuit 写成 {from: 左边 x, to: 右边 x, open: [{right_of: 器件, by: cm}]}，主电路画在这两处之间")
    x0, x1 = (circuit or {}).get("from", .35), (circuit or {}).get("to", width - .35)
    if not (0 <= x0 and x1 - x0 >= .3 * width and x1 <= width):
        raise SheetError(f"arrangement.circuit 的 from、to 要在 0 到 {width:g} 之间，并且至少留出 {.3 * width:.1f} cm 给主电路")
    redrawn = []
    if (circuit or {}).get("redraw") is not None:
        raw, redrawn = _redrawn(raw, circuit["redraw"])
    printed = raw.get("annotations") or []
    said, free = [], {}
    for key, where in (texts or {}).items() if isinstance(texts, dict) or texts is None else [("", None)]:
        if not str(key).isdecimal() or int(key) >= len(printed) or not (where is False or isinstance(where, (list, tuple))):
            raise SheetError("arrangement.texts 写成 {图上文字的序号: [x, y] 或 false}；序号从 0 起，false 是这张图上不画"
                             + (f"；有 {'、'.join(str(i) + ' ' + str(a.get('text')) for i, a in enumerate(printed))}" if printed else "；这个电路没有另写的文字"))
        a = printed[int(key)]
        if where is False:
            said.append(f"主电路上另写的文字“{js._plain_text(a.get('text') or '')}”按 arrangement.texts 没有画")
        elif a.get("arrow"):
            raise SheetError(f"arrangement.texts.{key} 带箭头，表示所在导线的方向，不能挪；不画就写 false")
        else:
            free[int(key)] = (caption_text(a.get("text") or "", f"图上的文字 {key}", 400), where)
    if texts:
        raw = {**raw, "annotations": [a for i, a in enumerate(printed) if str(i) not in {str(k) for k in texts}]}
    base, gaps = _with_room(raw, style, lang, frames, (width - (x1 - x0)) / 2, (circuit or {}).get("open") or [])
    loop, layout, prof, report = base["loop"], base["layout"], base["prof"], base["report"]
    probes = base["probes"] = {name: _at_machine(p) for name, p in base["probes"].items()}
    s, wide = report.scale, lettering_room(base["prof"], style)
    unit, pt, outputs = ds.WIDTH[style["text"]["family"]], style["text"]["size_pt"], loop.get("outputs") or {}
    boxes = js.clear_edges(js.frame_boxes(base["frame_items"], base["frames"], s, style["frames"], unit), base["frame_items"], base["layout"], base["prof"], s, style, base["frames"])
    own = union([extent(layout, s, wide), *boxes, *style_parts.bands(layout, s, prof, style)])
    cx, cy = x0 - own.x0, -own.y0
    move = lambda b: Box(b.x0 + cx, b.y0 + cy, b.x1 + cx, b.y1 + cy)
    reads, doubtful = js.readings(loop)
    kept = {b for b, name in reads.items() if name not in probes or probes[name].get("kind") not in ("current", "voltage", "motion")}
    if kept:
        doubtful = doubtful + [f"输入 {'、'.join(sorted(kept))} 在主电路上没有对应的测量点，保留名称，不连线"]
    names = names or []
    if strange := [b for b in names if b not in reads]:
        raise SheetError(f"arrangement.names 里的 {'、'.join(map(str, strange))} 不是读测量量的标签；有 {'、'.join(sorted(reads))}")
    shown = {b: n for b, n in reads.items() if b not in kept and b not in names}
    dia, wires, gone = signals_of(loop["control"], shown, outputs)
    return SimpleNamespace(base=base, opened=gaps, free=free, notes=list(base["notes"]) + redrawn + said + doubtful, unit=unit, pt=pt, wide=wide, outputs=outputs, boxes=[move(b) for b in boxes],
                           circuit_box=move(own), cx=cx, cy=cy, move=move, wires=js._wires_cm(layout, s, cx, cy), fps=footprints(layout, s, wide),
                           dots=[(x * s.x + cx, y * s.y + cy) for x, y in report.junctions], reads=reads, kept=kept, names=names, shown_reads=shown,
                           pins={f"{e.id}.{n}": (p[0] * s.x + cx, p[1] * s.y + cy) for e in layout.elements for n, p in e.pins.items()},
                           dia=dia, signals=wires, gone=gone)


# ---- places written as "beside that" -------------------------------------------------------------------------------
def _resolved(raw: dict, g: SimpleNamespace, style: dict) -> dict:
    """The arrangement with numbers only.  A coordinate may name what it lines up with: ``"S7"`` or ``"S7.d"`` (a part of the
    circuit or its pin), ``"ev"`` or ``"ev.w+0.4"`` (a block or one of its connections), ``"PFC stage.left"`` (a stage frame's edge), each with ``+0.3`` or ``-0.3`` behind."""
    spots: dict[str, Point] = {}
    for e in g.base["layout"].elements:
        own = [g.pins[f"{e.id}.{n}"] for n in e.pins if n not in ("g", "gate")] or [g.pins[f"{e.id}.{n}"] for n in e.pins]
        if len(own) > 2 and 1 in {len({round(p[k], 3) for p in own}) for k in (0, 1)}:        # all pins on one side, a machine: its middle
            b = g.move(g.fps[e.id].bodies[0])
            own = [(b.x0, b.y0), (b.x1, b.y1)]
        spots[f"part:{e.id}"] = tuple((min(p[k] for p in own) + max(p[k] for p in own)) / 2 for k in (0, 1))
    spots |= {f"part:{k}": p for k, p in g.pins.items()}
    edges = {}
    for r, b in [*zip(g.base["frame_items"], g.boxes), ({"title": "circuit", "id": "circuit"}, g.circuit_box)]:
        for key in {r["title"], r["id"], g.base["frames"].get(r["id"])} - {None, ""}:
            edges |= {f"{key}.left": (0, b.x0), f"{key}.right": (0, b.x1), f"{key}.bottom": (1, b.y0), f"{key}.top": (1, b.y1), f"{key}.middle": (0, (b.x0 + b.x1) / 2)}
    blocks = {**raw["blocks"], **{k: m for k, m in raw["merge"].items() if isinstance(m, dict)}} if isinstance(raw.get("merge"), dict) else raw["blocks"]
    known = {b.id for b in g.dia.blocks} | set(blocks)
    going: list[tuple[str, int]] = []
    ports = {p.key: p.block for w in g.signals for p in [w.source, *w.sinks] if p and p.block in raw["blocks"]}
    shape: dict[str, tuple] = {}

    def port(key: str) -> Point:
        """From the middle of a block to one of its connections, turned and sized as the caller has it."""
        if not shape:
            shown = {b.id: b for b in g.dia.blocks if b.id not in g.gone}
            put = {n: _placed({**(blocks[n] if isinstance(blocks.get(n), dict) and "blocks" not in blocks[n] else {}), "at": [30.0 * i, 0.0]}, n) for i, n in enumerate(shown)}
            shape["all"] = {b["id"]: b for b in _table(g.base["loop"]["control"], g.dia, put, style, g.gone, _control_profile(style, g))["blocks"]}, put, shown
        table, put, shown = shape["all"]
        b = ports[key]
        m = re.fullmatch(r".*\.([ewns])([+-][\d.]+)?", key)
        if not m:
            raise SheetError(f"{key} 不能用来对齐")
        text = _shifted(shown[b], table[b], put[b], m[1], float(m[2] or 0))
        w, h = (.32, .32) if shown[b].type in CIRCLE_TYPES else table[b]["size"]
        off = float(text[1:] or 0)
        return {"e": (w / 2, off), "w": (-w / 2, off), "n": (off, h / 2), "s": (off, -h / 2)}[text[0]]

    def value(v, axis: int, where: str) -> float:
        if type(v) in (int, float) and math.isfinite(v):
            return float(v)
        if isinstance(v, str):
            key = next((k for k in sorted(ports, key=len, reverse=True) if v.strip() == k or re.fullmatch(re.escape(k) + r"\s*[+-]\s*\d+(\.\d+)?", v.strip())), None)
            if key:
                return value(ports[key], axis, where) + port(key)[axis] + float(v.strip()[len(key):].replace(" ", "") or 0)
        m = re.fullmatch(r"(.+?)\s*([+-]\s*(?:\d+(?:\.\d+)?|\.\d+))?", v.strip()) if isinstance(v, str) else None
        if not m:
            raise SheetError(f"{where} 写 cm 数，或者写要对齐的东西，例如 \"S7\"、\"S7.d+0.3\"、\"ev-0.5\"、\"PFC stage.left\"")
        name, shift = m[1], float((m[2] or "0").replace(" ", ""))
        if name in edges:
            if edges[name][0] != axis:
                raise SheetError(f"{where}：{name} 只给出 {'xy'[edges[name][0]]} 坐标")
            return edges[name][1] + shift
        kind, _, bare_name = name.rpartition(":")
        at_part, at_block = f"part:{bare_name}" in spots and kind != "block", bare_name in known and bare_name in blocks and kind != "part"
        if at_part and at_block:
            raise SheetError(f"{where}：{name} 既是主电路的器件又是控制方块，写成 part:{name} 或 block:{name}")
        if at_part:
            return spots[f"part:{bare_name}"][axis] + shift
        if at_block:
            if (bare_name, axis) in going:
                raise SheetError(f"{where}：{'、'.join(dict.fromkeys(n for n, _ in going))} 的位置互相引用")
            item = blocks[bare_name]
            item = item.get("at") if isinstance(item, dict) else item
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise SheetError(f"arrangement.blocks.{bare_name} 写成 [x, y]，单位 cm")
            going.append((bare_name, axis))
            out = value(item[axis], axis, f"arrangement.blocks.{bare_name}") + shift
            going.pop()
            return out
        merge = raw.get("merge") if isinstance(raw.get("merge"), dict) else {}
        boxed = next((k for k, m in merge.items() if isinstance(m, dict) and bare_name.split(".")[0] in (m.get("blocks") or [])), None)
        if boxed:
            raise SheetError(f"{where}：{bare_name.split('.')[0]} 已经并进框“{boxed}”，对齐时写框名 {boxed}")
        raise SheetError(f"{where}：图上没有 {name}；可以写器件或引脚（S7、S7.d）、控制方块（ev）、分级框的边（{next(iter(edges))}）")

    def pair(v, where: str) -> list[float]:
        if not isinstance(v, (list, tuple)) or len(v) != 2:
            raise SheetError(f"{where} 写成 [x, y]，单位 cm")
        return [value(v[0], 0, where), value(v[1], 1, where)]
    out = {k: v for k, v in raw.items()}
    out["blocks"] = {k: {**v, "at": pair(v["at"], f"arrangement.blocks.{k}")} if isinstance(v, dict) and "at" in v else
                     pair(v, f"arrangement.blocks.{k}") if isinstance(v, (list, tuple)) else v for k, v in raw["blocks"].items()}
    if isinstance(raw.get("merge"), dict):
        out["merge"] = {k: {**m, "at": pair(m["at"], f"arrangement.merge.{k}")} if isinstance(m, dict) and "at" in m else m for k, m in raw["merge"].items()}
    if isinstance(raw.get("drivers"), list):
        out["drivers"] = [{**d, "at": pair(d["at"], f"arrangement.drivers[{i}].at")} if isinstance(d, dict) and "at" in d else d for i, d in enumerate(raw["drivers"])]
    if isinstance(raw.get("panels"), list):
        out["panels"] = [{**p, **{k: pair(p[k], f"arrangement.panels[{i}].{k}") for k in ("from", "to") if k in p}} if isinstance(p, dict) else p
                         for i, p in enumerate(raw["panels"])]
    if isinstance(raw.get("sensors"), dict):
        out["sensors"] = {k: pair(v, f"arrangement.sensors.{k}") for k, v in raw["sensors"].items()}
    if isinstance(raw.get("via"), dict):
        out["via"] = {k: [pair(p, f"arrangement.via.{k}") for p in v] if isinstance(v, list) else v for k, v in raw["via"].items()}
    g.free = {i: (text, pair(where, f"arrangement.texts.{i}")) for i, (text, where) in g.free.items()}
    if isinstance(raw.get("labels"), dict):
        out["labels"] = {k: [pair(p, f"arrangement.labels.{k}") for p in ([v] if isinstance(v, list) and v and not isinstance(v[0], list) else v)]
                         if isinstance(v, list) else v for k, v in raw["labels"].items()}
    return out


# ---- what the caller needs to know before placing anything ------------------------------------------------------------
def measure(raw: dict, style: dict, *, lang: str | None = None, frames=None, circuit=None, texts=None) -> dict:
    """The circuit as it stands on the sheet, and what there is to place: sizes, sides, signals.  Nothing is drawn."""
    g = _ground(raw, style, lang, frames, circuit, None, texts)
    r = lambda *v: [round(x, 2) for x in v]
    box = lambda b: r(b.x0, b.y0, b.x1, b.y1)
    need = [b for b in g.dia.blocks if b.id not in g.gone]
    look, unit = style["signals"], g.unit
    prof = _control_profile(style, g)
    far = {b.id: Placed((30.0 * i, 0.0), None, {}, set()) for i, b in enumerate(need)}
    sizes = {b["id"]: b.get("size") for b in _table(g.base["loop"]["control"], g.dia, far, style, g.gone, prof)["blocks"]}
    sides: dict[str, dict] = {b.id: {} for b in need}
    for w in g.signals:
        for p, way in [(w.source, "out")] * bool(w.source) + [(p, "in") for p in w.sinks]:
            if p.block in sides:
                sides[p.block][p.key.rpartition(".")[2] if "." not in p.key.split(".", 1)[1] else p.key.split(".", 1)[1]] = way
    blocks = {}
    for b in need:
        size = [.32, .32] if b.type in CIRCLE_TYPES else sizes.get(b.id) or list(v * UNIT for v in b.size)
        blocks[b.id] = {"type": b.type, **({"text": b.text} if b.text else {}), "size": r(*size), "sides": sides[b.id],
                        **({"signs": dict(b.signs)} if b.signs else {})}
    signals = []
    for w in g.signals:
        source = f"probe {w.probe}" if w.source and w.source.block in g.gone else w.source.key if w.source else "?"
        signals.append({"from": source, "to": [p.key for p in w.sinks] + ([f"drive:{w.output}"] if w.output else []), **({"label": w.label} if w.label else {})})
    probes, layout = g.base["probes"], g.base["layout"]
    taps = {}
    for name in dict.fromkeys(g.shown_reads.values()):
        sig = js.Signal(name, probes[name]["kind"], "", "", "")
        runs = _tappable(sig, probes[name], layout, g.pins, g.wires, g.dots, g.fps, (g.cx, g.cy))
        rim = _round(probes[name], g.fps, (g.cx, g.cy)) if sig.kind == "motion" else None
        taps[name] = {"kind": probes[name]["kind"], **({"circle": r((rim.x0 + rim.x1) / 2, (rim.y0 + rim.y1) / 2, (rim.x1 - rim.x0) / 2)} if rim else {}), "runs": [r(*a, *b) for a, b in runs if math.dist(a, b) > .1],
                      **({"straight_down": _ways_down(g, runs)} if not rim else {}),
                      "to": [p.key for w in g.signals if w.probe == name and w.source and w.source.block in g.gone for p in w.sinks]}
    for name, advice in _room_for(g, {n: [((x0, y0), (x1, y1)) for x0, y0, x1, y1 in t["runs"]] for n, t in taps.items() if "straight_down" in t}).items():
        taps[name]["open_first"] = f"circuit.open: [{advice}]"
    told = {}
    for w in g.signals:
        if w.output:
            d = js._driver([(w.output, g.outputs[w.output])], layout, g.dia.blocks, g.base["lang"], style, second=js.SECOND)
            told[w.output] = {"from": w.source.key if w.source else "", "switches": d["targets"], "box_says": d["words"],
                              "box_at_least": r(max(a for a, _ in d["sizes"]) + .1, d["thick"] - .1)}
    return {"unit": "cm", "axes": "x from 0 at the left edge of the sheet, y up, 0 at the lower edge of the circuit; the controller stands at y < 0",
            "sheet_width": style["sheet"]["width_cm"], "circuit": box(g.circuit_box),
            **({"net_labels_drawn_as_lines": joined} if (joined := {b.id: str(b.reads) for b in g.dia.blocks if b.type == "tag" and b.reads is not None}) else {}),
            "frames": [{"title": g.base["frames"].get(i["id"]) or i["title"], "id": i["id"], "parts": i["members"], "box": box(b)} for i, b in zip(g.base["frame_items"], g.boxes)],
            "parts": {e.id: {n: r(*g.pins[f"{e.id}.{n}"]) for n in e.pins if n not in ("g", "gate")} for e in layout.elements},
            **({"opened": g.opened} if g.opened else {}), "measured": taps, "blocks": blocks, "signals": signals, "outputs": told, "line_space": r(look["head_pt"] * .0353 + .12)[0],
            "notes": g.notes, **({"texts": {str(i): a.get("text") for i, a in enumerate(raw["annotations"])}} if raw.get("annotations") else {})}


def _control_profile(style: dict, g: SimpleNamespace) -> Profile:
    prof, look = g.base["prof"], style["signals"]
    return Profile("whole-control", width_cm=1e3, font_pt=round(g.pt * g.unit, 3), line_pt=look["line_pt"], bipole_len=prof.bipole_len,
                   transistor_scale=prof.transistor_scale, dot_pt=1.3 * look["line_pt"])


# ---- the picture ----------------------------------------------------------------------------------------------
def draw(raw: dict, style: dict, arrangement: dict, *, lang: str | None = None, frames=None, flows=None) -> Sheet:
    if not isinstance(arrangement, dict) or not isinstance(arrangement.get("blocks"), dict):
        raise SheetError("arrangement 要写出每个控制方块的位置：{blocks: {编号: [x, y]}, drivers: [...]}")
    if strange := set(arrangement) - KEYS:
        raise SheetError(f"arrangement 不认识 {'、'.join(sorted(strange))}；可以写 {'、'.join(sorted(KEYS))}")
    g = _ground(raw, style, lang, frames, arrangement.get("circuit"), arrangement.get("names"), arrangement.get("texts"))
    opened, ground = g.opened, g
    base, lang, loop, layout, prof, report, notes, probes = g.base, g.base["lang"], g.base["loop"], g.base["layout"], g.base["prof"], g.base["report"], g.notes, g.base["probes"]
    look, fr, unit, pt, s, wide, outputs = style["signals"], style["frames"], g.unit, g.pt, report.scale, g.wide, g.outputs
    boxes, circuit_box, wires_cm, fps, cx, cy, move = g.boxes, g.circuit_box, g.wires, g.fps, g.cx, g.cy, g.move
    reads, kept, names, shown_reads, dia, wires, gone = g.reads, g.kept, g.names, g.shown_reads, g.dia, g.signals, g.gone
    grow = lambda b, d: Box(b.x0 - d, b.y0 - d, b.x1 + d, b.y1 + d)
    arrangement = _resolved(arrangement, g, style)
    free = g.free
    # -- blocks
    given = arrangement["blocks"]
    via = arrangement.get("via") or {}
    if not isinstance(via, dict):
        raise SheetError("arrangement.via 写成 {连线的终点: [[x, y], ...]}")
    merged = _merged(arrangement.get("merge"), dia, gone, given, style)
    inside = {b for m in merged for b in m.blocks}
    need = [b.id for b in dia.blocks if b.id not in gone | inside]
    if strange := [b for b in given if b not in need]:
        raise SheetError(f"arrangement.blocks 里的 {'、'.join(strange)} 不用摆：要么控制图里没有，要么是测量量或信号名称的标签，图上直接画成线")
    if lost := [b for b in need if b not in given]:
        raise SheetError(f"arrangement.blocks 还没有写 {'、'.join(lost)} 的位置")
    placed = {b: _placed(given[b], b) for b in need}
    cprof = _control_profile(style, g)
    table = _table(loop["control"], dia, placed, style, gone | inside, cprof)
    crep = check_control(table, cprof, 1.0)
    if bad := [e for e in crep.errors if e in crep.layout_errors]:
        raise SheetError("控制方块摆得有冲突：" + "；".join(bad[:4]))
    _lettering(crep)
    _locate(wires, dia, placed, table, crep, 1.0)
    wires = _through(wires, merged, gone, via)
    side = cs.Side(crep, replace(cprof, font_pt=pt), 1.0, union(list(crep.geometry.bodies.values())), [], gone | inside, 0, unit, set())
    bodies, words = cs.walls(side)
    # -- drivers and panels
    groups = [r["members"] for r in base["frame_items"]]
    drivers = _drivers(arrangement.get("drivers"), wires, loop, layout, dia, lang, style, boxes, groups, _clear_of_rails(circuit_box, wires_cm), g.pins, via)
    trips = _trips(arrangement.get("trips"), loop, dia, wires, merged, drivers, via)
    notes += _undrawn(loop, dia, trips) if drivers else []
    notes += [f"关断线旁的“{js._plain_text(t['label'])}”是调用时写的，工程里没有" for t in trips if t["label"]]
    for m in merged:
        notes.append(f"控制方块 {'、'.join(m.blocks)} 合并成一个框“{' '.join(m.lines)}”：框里的文字是调用时写的，程序只核对了进出这个框的信号")
    for b in dia.blocks:
        p = placed.get(b.id)
        if p and p.text is not None and p.text != b.text:
            notes.append(f"控制方块 {b.id} 里的“{p.text}”是调用时写的，工程里{f'写的是 {b.text}' if b.text else '没有文字'}")
        if p and p.caption:
            notes.append(f"控制方块 {b.id} 旁边的“{p.caption}”是调用时写的，工程里{f'写的是 {b.label}' if b.label else '没有说明'}")
        elif p and p.caption is False and b.label:
            notes.append(f"控制方块 {b.id} 旁边的说明 {b.label} 按 caption: false 没有画")
    plates = [d["box"] for d in drivers] + [m.box for m in merged]
    panels = []
    for i, p in enumerate(arrangement.get("panels") or []):
        if not isinstance(p, dict) or set(p) - {"title", "from", "to"}:
            raise SheetError(f"arrangement.panels[{i}] 写成 {{title, from: [x, y], to: [x, y]}}")
        (ax, ay), (bx, by) = _number_pair(p.get("from"), f"panels[{i}].from"), _number_pair(p.get("to"), f"panels[{i}].to")
        panels.append((Box(min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)), caption_text(p.get("title") or "", f"panels[{i}] 的标题", 60)))
    if named := [t for _, t in panels if t]:
        notes.append(f"控制分区的标题{'、'.join(f'“{t}”' for t in named)}是调用时写的，程序没有核对")
    titles = js._title_boxes(base["frame_items"], boxes, base["frames"], fr, unit)
    panel_titles = js._title_boxes([{"id": "", "title": t} for _, t in panels], [b for b, _ in panels], {}, {**fr, "title": fr["title"] and ("tag-bottom" if fr["title"] == "tag" else "inside-bottom")}, unit)
    everything = [circuit_box, *bodies, *words, *plates, *(b for b, _ in panels)]
    page = union(everything)
    page = Box(min(page.x0, 0) - .4, page.y0 - .5, max(page.x1, style["sheet"]["width_cm"]) + .4, page.y1 + .3)
    # -- the sheet the lines run on
    sheet = wr.Field(page)
    part_boxes = [move(b) for f in fps.values() for b in f.bodies]
    name_boxes = [move(b) for f in fps.values() for b in f.labels] + [move(annotation_box(a, s, wide)) for a in layout.annotations]
    sheet.walls = [grow(b, .06) for b in part_boxes] + [grow(b, .04) for b in name_boxes] + [grow(b, .1) for b in bodies] + \
        [grow(b, .04) for b in words] + [grow(b, .1) for b in plates] + [t[1] for t in titles + panel_titles]
    for f in fps.values():
        sheet.lines += [((a[0] + cx, a[1] + cy), (b[0] + cx, b[1] + cy), "circuit") for a, b in f.leads]
    for w in wires_cm:
        sheet.add(w, "circuit")
    dots, pins = g.dots, g.pins
    sheet.dots = list(dots)
    sheet.frames = boxes + [b for b, _ in panels]
    for d in drivers:
        for g in d["gates"]:
            sheet.add(g["line"], "gate")
    arches = js._arches(wires_cm, dots)
    origin, lead = (page.x0, page.y0), look["head_pt"] * .0353 + .12
    # -- measured quantities: where they may be tapped, and their colours
    signals: dict[str, js.Signal] = {}
    texts = {b.id: b.text for b in dia.blocks if b.type == "tag" and b.text}
    for bid, name in reads.items():
        if bid in kept or bid in names:
            continue
        sig = signals.get(name)
        if sig is None:
            sig = signals[name] = js.Signal(name, probes[name]["kind"], "", look["colors"][len(signals) % len(look["colors"])], "")
            if sig.kind == "motion":
                sig.where = f"{probes[name]['element']} 的外圆"
                sig.places = [wr.Start(p, (way,)) for p, way in _rim(_round(probes[name], fps, (cx, cy)))]
            else:
                js._find_places(sig, probes[name], layout, pins, wires_cm, dots, origin, fps, (cx, cy))
            sig.places = [p for p in sig.places if all(math.dist(p.at, c) > js.RING + js.HOP + .06 for c in arches)] or sig.places
        sig.text = sig.text or texts.get(bid, "")
    for sig in signals.values():
        sig.text = sig.text or js._symbol(sig, probes[sig.probe], layout)
    fixed = arrangement.get("sensors") or {}
    if strange := [k for k in fixed if k not in signals]:
        raise SheetError(f"arrangement.sensors 里的 {'、'.join(strange)} 不是控制器读的测量量；有 {'、'.join(signals)}")
    for name, at in fixed.items():
        want = _number_pair(at, f"arrangement.sensors.{name}")
        runs = _tappable(signals[name], probes[name], layout, pins, wires_cm, dots, fps, (cx, cy))
        near = [_onto(want, a, b) for a, b in runs]
        near = [p for p in near if p] if signals[name].kind != "motion" else [_rim_near(_round(probes[name], fps, (cx, cy)), want)]
        best = min(near, key=lambda p: math.dist(p, want), default=None)
        part = _ring_on(best, layout, fps, (cx, cy)) if best and signals[name].kind == "current" else None
        vacant = [p for a, b in runs for i in range(int(math.dist(a, b) / .02) + 1)
                if math.dist(p := _along(a, b, i * .02), best) < 1 and not _ring_on(p, layout, fps, (cx, cy))] if part else []
        there = min(vacant, key=lambda p: math.dist(p, best)) if vacant else best
        if best is None or math.dist(best, want) > .12:
            raise SheetError(f"{name} 不能在 ({want[0]:g}, {want[1]:g}) 取：它要在 {signals[name].where} 所在的线上"
                             + (f"，最近的一点是 ({there[0]:.2f}, {there[1]:.2f})" if best else ""))
        if vacant:
            raise SheetError(f"{name} 的测量圆圈压在 {part} 上：最近的空位是 ({there[0]:.2f}, {there[1]:.2f})，arrangement.via 里照着它写的点也一起改")
        signals[name].places = [wr.Start(best)]
    _spread_ends(wires, merged, drivers, arrangement.get("drivers") or [], signals, gone, via, look["head_pt"] * .0353 + .12)
    runs_of = lambda sig: _tappable(sig, probes[sig.probe], layout, pins, wires_cm, dots, fps, (cx, cy))
    # -- every signal, first the ones laid by hand
    ends = {p.key for w in wires for p in w.sinks} | {f"drive:{w.output}" for w in wires if w.output}
    if strange := [k for k in via if k not in ends]:
        raise SheetError(f"arrangement.via 里的 {'、'.join(strange)} 不是连线的终点；终点有 {'、'.join(sorted(ends))}")
    sources = {w.source.key: w for w in wires if w.source and w.source.block not in gone}
    colors_given, said_given = {}, arrangement.get("say") or {}
    for key, value in (arrangement.get("colors") or {}).items():
        if key not in sources and key not in signals:
            raise SheetError(f"arrangement.colors 里的 {key} 不是图上的信号；可以写 {'、'.join([*signals, *sources])}")
        if not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            raise SheetError(f"arrangement.colors.{key} 写成 #rrggbb")
        if key in signals:
            signals[key].color = value
        else:
            colors_given[key] = value
    for key, value in said_given.items():
        if key not in sources:
            raise SheetError(f"arrangement.say 里的 {key} 不是图上控制信号的起点；可以写 {'、'.join(sources)}")
        if sources[key].label:
            raise SheetError(f"arrangement.say.{key}：这个信号在工程里已有名称 {sources[key].label}")
        sources[key].label = caption_text(value, f"arrangement.say.{key}", 40)
    if said_given:
        notes.append("线旁的 " + "、".join(js._plain_text(sources[k].label) for k in said_given) + " 是调用时写的名称，工程里没有")
    todo = []
    for wire in wires:
        wire.color = signals[wire.probe].color if wire.probe in signals and wire.source and wire.source.block in gone else look["other"]
        if wire.output:
            wire.color = look["gate"]
        wire.color = colors_given.get(wire.source.key if wire.source else "", wire.color)
        goals = [(p.key, p.at, p.way) for p in wire.sinks]
        if wire.output:
            at, way = next(d["inputs"][wire.output] for d in drivers if wire.output in d["inputs"])
            goals.append((f"drive:{wire.output}", at, way))
        todo += [(wire, *g) for g in goals]
    by_probe: dict[str, list[Wire]] = {}
    for wire in wires:
        if wire.source and wire.source.block in gone:
            by_probe.setdefault(wire.probe, []).append(wire)
    for sig in signals.values():                         # all inputs that read one probe are one signal on the sheet
        same = by_probe.get(sig.probe, [])
        for more in same[1:]:
            more.lines, more.dots = same[0].lines, same[0].dots
    kept_free = {key: js._approach(at, (way + 2) % 4, lead) for _, key, at, way in todo}
    sheet.walls += kept_free.values()
    failed = []

    def down(names) -> str:
        """Where the measuring lines that found no way could leave the circuit."""
        asked = {n: runs_of(signals[n]) for n in dict.fromkeys(names) if n in signals and signals[n].kind != "motion"}
        ways = {n: _ways_down(ground, runs) for n, runs in asked.items()}
        room = {} if all(ways.values()) else _room_for(ground, {n: runs_of(sig) for n, sig in signals.items() if sig.kind != "motion"})
        said = [f"{n} 能直着往下走出主电路的 x 是 {'、'.join(f'{lo:g} 到 {hi:g}' if hi > lo else f'{lo:g}' for lo, hi in w)}" if w else
                f"{n} 在主电路里没有一处能直着往下走" + (f"，先写 arrangement.circuit.open: [{room[n]}] 拉开一列" if n in room else "") for n, w in ways.items()]
        return "；" + "；".join(said) if said else ""

    def owner(wire: Wire) -> str:
        return wire.probe if wire.source and wire.source.block in gone else f"net:{wire.name or wire.source.key}"

    def lay(wire: Wire, key: str, at: Point, way: int, by_hand) -> None:
        name, sig = owner(wire), signals.get(wire.probe) if wire.source and wire.source.block in gone else None
        sheet.walls = [w for w in sheet.walls if w is not kept_free[key]]
        if by_hand is not None:
            points = [_number_pair(p, f"arrangement.via.{key}") for p in by_hand]
            if sig and not wire.lines and points and sig.kind != "motion" and sig.probe not in fixed and (
                    here := min((p for a, b in runs_of(sig) if (p := _onto(points[0], a, b))), key=lambda p: math.dist(p, points[0]), default=None)) \
                    and math.dist(here, points[0]) < .05:       # the first point is where it is measured
                path = [here, *points[1:], at]
            elif not wire.lines:
                start = wire.source.at if not sig else _rim_near(_round(probes[sig.probe], fps, (cx, cy)), points[0] if points else at) if sig.kind == "motion" and sig.probe not in fixed else _start_near(sig, points[0] if points else at, runs_of(sig) if sig.probe not in fixed else [])
                path = [start, *points, at]
            else:
                if not points:
                    raise SheetError(f"arrangement.via.{key}：这条是支线，第一个点写它从哪一处分出来")
                tap = min((q for l in wire.lines for a, b in zip(l, l[1:]) if (q := _onto(points[0], a, b))), key=lambda q: math.dist(q, points[0]), default=None)
                if tap is None or math.dist(tap, points[0]) > .08:
                    raise SheetError(f"arrangement.via.{key} 的第一个点 ({points[0][0]:.2f}, {points[0][1]:.2f}) 不在这个信号已经画出的线上：支线写在主线后面，第一个点写分出来的地方")
                path = [tap, *points[1:], at]
            path = _squared(_turned(path, wire.source.way if not sig and not wire.lines else None, way), f"arrangement.via.{key}")
        elif not sig and not wire.lines and _facing(wire.source, at, way):
            path = [wire.source.at, at]
        else:
            if sig:
                starts = sig.places if not wire.lines else js._taps(replace(sig, lines=wire.lines), origin, lead)
            elif wire.lines:
                runs = [(a, b) for line in wire.lines for a, b in zip(line, line[1:])]
                starts = [p for p in js._places(runs, origin, .15) if all(math.dist(p.at, line[-1]) > lead + .1 for line in wire.lines)]
            else:
                starts = [wr.Start(wire.source.at, (wire.source.way,))]
            path = wr.route(sheet, starts, [wr.Start(at, ((way + 2) % 4,), lead=lead)], name)
        if path is None:
            failed.append(key)
            return
        if not wire.lines:
            if sig:
                sig.sensor = path[0]
                half = js.RING + .05 if sig.kind == "current" and look["sensor"] == "ring" else .1
                sheet.walls.append(Box(path[0][0] - half, path[0][1] - half, path[0][0] + half, path[0][1] + half))
        elif not any(math.dist(path[0], q) < 1e-3 for l in wire.lines for q in (l[0], l[-1])):
            wire.dots.append(path[0])
        wire.lines.append(path)
        sheet.add(path, name)
    order = {k: i for i, k in enumerate(via)}
    wrong, halted = [], set()
    for wire, key, at, way in sorted((t for t in todo if t[1] in via), key=lambda t: order[t[1]]):
        if not isinstance(via[key], list):
            raise SheetError(f"arrangement.via.{key} 写成途经点 [[x, y], ...]；直着连就写 []")
        try:
            if wire.source.key not in halted:           # what branches off a refused line cannot be judged before that line is right
                lay(wire, key, at, way, via[key])
        except SheetError as e:
            halted.add(wire.source.key)
            wrong.append(str(e))
    if wrong:
        raise SheetError("；".join(wrong[:6]) + (f"；另外还有 {len(wrong) - 6} 处" if len(wrong) > 6 else ""))
    rest = [t for t in todo if t[1] not in via]
    while rest:
        def far(t):
            wire, _, at, _ = t
            sig = signals.get(wire.probe) if wire.source and wire.source.block in gone else None
            spots = [p.at for p in sig.places] if sig else [wire.source.at]
            return min((math.dist(p, at) for p in spots), default=99) - (100 if wire.lines else 0)
        t = min(rest, key=far)
        rest.remove(t)
        lay(*t, None)
    if failed:
        raise SheetError(f"到 {'、'.join(failed)} 的线没有空位可走：把方块挪开一点，或者在 arrangement.via 里写途经点" + down(w.probe for w in wires for p in w.sinks if p.key in failed and w.source and w.source.block in gone))
    # -- what goes on the page
    lines_of: dict[str, list[list[Point]]] = {}
    tips, colors, dots_of = {}, {}, []
    done = set()
    for wire in wires:
        if id(wire.lines) in done:
            continue
        done.add(id(wire.lines))
        name = owner(wire)
        colors[name] = wire.color
        for line in wire.lines:
            tips[(name, len(lines_of.setdefault(name, [])))] = True
            lines_of[name].append(line)
        dots_of += [(p, wire.color) for p in wire.dots]
    for i, d in enumerate(drivers):
        for k, g in enumerate(d["gates"]):
            name = f"gate:{i}.{k}"
            lines_of[name], colors[name], tips[(name, 0)] = [g["line"]], look["gate"], True
    # -- lettering beside the lines
    taken = [grow(b, .02) for b in part_boxes + name_boxes + bodies + words] + [t[1] for t in titles + panel_titles] + plates
    taken += [line_box(a, b, .03) for a, b, _ in sheet.lines] + [line_box(*g["line"], .03) for d in drivers for g in d["gates"]]
    taken += [line_box(p, q, .04) for b in boxes + [p[0] for p in panels] for p, q in (((b.x0, b.y0), (b.x1, b.y0)), ((b.x0, b.y1), (b.x1, b.y1)),
                                                                                    ((b.x0, b.y0), (b.x0, b.y1)), ((b.x1, b.y0), (b.x1, b.y1)))]
    taken += [js._mark(sig.sensor) for sig in signals.values() if sig.sensor]
    wanted = arrangement.get("labels") or {}
    lettering, said = "", []

    def letter(key, text, line, color, *, bold=True):
        nonlocal lettering
        w, h = text_size(text, pt)
        spots = wanted.get(key)
        if spots is not None:
            spots = [spots] if spots and isinstance(spots[0], (int, float)) else spots
            found = [Box(x - w * unit / 2, y - h / 2, x + w * unit / 2, y + h / 2) for x, y in (_number_pair(p, f"arrangement.labels.{key}") for p in spots)]
            for b in found:
                if hit := next((t for t in taken if t.overlaps(Box(b.x0 + .04, b.y0 + .04, b.x1 - .04, b.y1 - .04))), None):
                    x, y = centre(b)
                    raise SheetError(f"arrangement.labels.{key} 放在 ({x:.2f}, {y:.2f}) 会压到 ({(hit.x0 + hit.x1) / 2:.2f}, {(hit.y0 + hit.y1) / 2:.2f}) 那里的线、方块或文字；"
                                     f"这个名称宽 {b.x1 - b.x0:.2f}、高 {b.y1 - b.y0:.2f} cm，写的是它的中心")
        else:
            body = line[1:] if len(line) > 2 else line
            box = along(body, text, pt, taken, width=unit) or along(line, text, pt, taken, width=unit)
            found = [box] if box else []
        if not found:
            notes.append(f"{key} 的线旁边没有空位，名称没有写上；可以在 arrangement.labels 里指定位置")
        for box in found:
            taken.append(box)
            said.append((key, box))
            x, y = centre(box)
            lettering += rf"\node[inner sep=0pt,text={ds.tikz_ink(color)}] at ({x:.3f},{y:.3f}) {{{ds.lettered(text, look['label_style'] if bold else 'normal')}}};" + "\n"
    labelled = {}
    for i, (text, (x, y)) in free.items():
        w, h = text_size(text, pt)
        box = Box(x - w * unit / 2, y - h / 2, x + w * unit / 2, y + h / 2)
        if hit := next((b for b in taken if b.overlaps(box)), None):
            raise SheetError(f"arrangement.texts.{i} 放在 ({x:g}, {y:g}) 会压到 ({(hit.x0 + hit.x1) / 2:.2f}, {(hit.y0 + hit.y1) / 2:.2f}) 那里的东西")
        taken.append(box)
        lettering += rf"\node[inner sep=0pt] at ({x:.3f},{y:.3f}) {{{ds.lettered(text, 'normal')}}};" + "\n"
    for sig in signals.values():
        first = by_probe[sig.probe][0]
        letter(sig.probe, sig.text, first.lines[0], sig.color if look["label_colored"] else "#000000")
        labelled[sig.probe] = sig.text
    for wire in wires:
        if wire.label and not (wire.source and wire.source.block in gone) and wire.lines:
            letter(wire.name or wire.source.key, wire.label, wire.lines[0], wire.color if look["label_colored"] else "#000000")
            labelled[owner(wire)] = wire.label
    for i, d in enumerate(drivers):
        for k, g in enumerate(d["gates"]):
            letter(f"gate:{i}.{k}", g["text"], g["line"], look["gate"], bold=False)
    if strange := [k for k in wanted if k not in {k for k, _ in said}]:
        raise SheetError(f"arrangement.labels 里的 {'、'.join(strange)} 不是图上的名称；有 {'、'.join(k for k, _ in said)}")
    arrows = js._flows(flows, pins, taken, style, unit)
    lettering += style_parts.flow_tex(arrows, style)
    flowing, unproved = style_parts.said(arrows)
    notes += unproved
    pressed = [f"“{next((x[0] for x in titles if x[2] == i), str(i + 1)).replace(chr(92) * 2, ' ')}”的边压在 {what} 上" for i, b in enumerate(boxes) for what, _ in _under_edge(b, fps, move, layout, s, wide)]
    if pressed:
        raise SheetError("分级框" + "；".join(pressed[:3]) + "：用 arrangement.circuit.open 在那里拉开一点，把压到的器件也写进这个框，或换一种分组")
    machines = [move(fps[e.id].bodies[0]) for e in layout.elements if e.kind == "pmsm"]
    called = {id(b): f"器件 {k}" for (k, b) in zip([k for k, f in fps.items() for _ in f.bodies], part_boxes)} | \
        {id(b): f" {k} 旁边的文字" for (k, b) in zip([k for k, f in fps.items() for _ in f.labels], name_boxes)}
    behind = [f"{what} {k}" for k, b, what in [*((k, b, "控制方块") for k, b in crep.geometry.bodies.items() if k not in gone | inside), *((m.name, m.box, "合并框") for m in merged),
                                               *((str(i + 1), d["box"], "驱动框") for i, d in enumerate(drivers))]
              if any(Box(b.x0 + .03, b.y0 + .03, b.x1 - .03, b.y1 - .03).hits_segment(p, q) for w in wires_cm for p, q in zip(w, w[1:]))]
    if behind:
        raise SheetError(f"主电路的导线从 {'、'.join(behind)} 后面穿过，看图的人会以为接在上面：把方块挪开；空着的地方主电路仍然可能有线，放到 y < 0 最稳妥")
    crowded = _overlaps(lines_of, bodies, words + name_boxes, plates, [b for b in part_boxes if b not in machines], machines, called)
    if crowded:
        raise SheetError("有线从方块、器件或文字上穿过：" + "；".join(crowded[:4]) + down(k for k in lines_of if any(c.startswith(f"{k} 在 ") for c in crowded)))
    if tight := _tight(lines_of, look["head_pt"] * .0353, list(zip([next((x[0] for x in titles if x[2] == i), str(i + 1)).replace("\\\\", " ") for i in range(len(boxes))], boxes)) if fr["border"] else []):
        raise SheetError("有线挨得太近，看图会误认：" + "；".join(tight[:4]))
    tex = js._tikz(layout, prof, report, style, side, (cx, cy), (0.0, 0.0), boxes, titles, lines_of, tips, colors, signals,
                   [{"box": d["box"], "text": d["words"], "upright": d["upright"], "labels": []} for d in drivers]
                   + [{"box": m.box, "text": m.lines, "upright": False, "labels": []} for m in merged],
                   wires_cm, fps, lettering, {}, [(b, t, next((r[1] for r in panel_titles if r[2] == i), None)) for i, (b, t) in enumerate(panels)], lang, dots=dots_of)
    evidence = {"figure": "system", "composed": True, "scale_cm_per_unit": [round(s.x, 4), round(s.y, 4)],
                "signals": [{"probe": sig.probe, "kind": sig.kind, "measured_at": sig.where, "color": sig.color, "at": [round(v, 3) for v in sig.sensor],
                             "inputs": sorted(b for b in reads if reads[b] == sig.probe), "shown": "line"} for sig in signals.values()],
                "drives": [r for d in drivers for r in d["record"]]}
    if flowing:
        evidence["flows"] = flowing
    if opened:
        evidence["opened"] = opened
    if base["stage_info"]:
        evidence["stages"] = base["stage_info"]
    trace = {"layout": layout, "nets": report.nets, "scale": s, "circuit_at": (cx, cy), "wires": wires_cm, "footprints": fps, "side": side, "dia": dia, "ink": taken,
             "placed": placed, "table": table, "signals": signals, "reads": shown_reads, "controller_wires": wires, "drivers": drivers, "lines": lines_of,
             "added": base["added"], "labels": labelled, "merged": merged, "trips": trips, "gone": gone, "drawn": base["drawn"], "frame_boxes": boxes,
             "groups": [{"title": g["label"], "parts": g["members"], "from": r["from"], "to": r["to"]} for g, r in zip(base["groups"] or [], base["frame_items"])]}
    return Sheet(tex, evidence, notes, trace)


def _at_machine(probe: dict) -> dict:
    """A machine's phase current is a current at that terminal; its speed and angle are read at the machine itself."""
    if probe.get("kind") != "motor":
        return probe
    quantity = probe.get("quantity")
    return {**probe, "kind": "current", "pin": quantity[1]} if quantity in ("ia", "ib", "ic") else \
        {**probe, "kind": "motion"} if quantity in ("omega_m", "theta_e") else probe


def _round(probe, fps, move) -> Box:
    b = fps[str(probe["element"])].bodies[0]
    return Box(b.x0 + move[0], b.y0 + move[1], b.x1 + move[0], b.y1 + move[1])


def _rim(b: Box) -> list[tuple[Point, int]]:
    """Points on the circle of a machine a line may leave from, straight down or up."""
    r, x, y = (b.x1 - b.x0) / 2, (b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2
    return [((round(x + k * r, 4), y + sign * r * math.sqrt(1 - k * k)), way) for sign, way in ((-1, 3), (1, 1)) for k in (0, -.4, .4, -.6, .6, -.2, .2)]


def _rim_near(b: Box, p: Point) -> Point:
    """The point of that circle straight above or below which ``p`` stands, as far as the circle goes."""
    r, x, y = (b.x1 - b.x0) / 2, (b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2
    k = min(max((p[0] - x) / r, -.85), .85)
    return x + k * r, y + (1 if p[1] > y else -1) * r * math.sqrt(1 - k * k)


def _tappable(sig, probe, layout, pins, wires, dots, fps, move) -> list[tuple[Point, Point]]:
    """The runs of wire a quantity may be measured on."""
    elements = {e.id: e for e in layout.elements}
    if sig.kind == "motion":
        return [(p, p) for p, _ in _rim(_round(probe, fps, move))]
    if sig.kind == "voltage":
        near = pins[probe["positive"]]
        return js._joined(js._net_runs(wires, near) + js._own_lead(elements[probe["positive"].partition(".")[0]], fps, near, move), dots)
    part = elements[str(probe["element"])]
    out = []
    for n in [probe["pin"]] if probe.get("pin") else [n for n in part.pins if n not in ("g", "gate")][:2]:
        pin = pins[f"{part.id}.{n}"]
        out += js._branch(wires, pin, dots) + js._own_lead(part, fps, pin, move, least=.05)
    return out


def _ways_down(g: SimpleNamespace, runs: list[tuple[Point, Point]]) -> list[list[float]]:
    """From where on these runs a line can go straight down out of the circuit: past parts, names, upright wires and the sides of frames."""
    walls = [Box(b.x0 - .06, b.y0 - .06, b.x1 + .06, b.y1 + .06) for b in
             [g.move(b) for f in g.fps.values() for b in [*f.bodies, *f.labels]] + [g.move(annotation_box(a, g.base["report"].scale, g.wide)) for a in g.base["layout"].annotations]]
    upright = [(a[0], min(a[1], b[1]), max(a[1], b[1])) for w in g.wires for a, b in zip(w, w[1:]) if abs(a[0] - b[0]) < 1e-6]
    upright += [(x, b.y0, b.y1) for b in g.boxes for x in (b.x0, b.x1)] + [(x, y, y) for x, y in g.dots]
    found: list[list[float]] = []
    for a, b in runs:
        if abs(a[1] - b[1]) > 1e-6:
            continue
        x, end, y = min(a[0], b[0]) + .08, max(a[0], b[0]) - .08, a[1]
        while x <= end + 1e-9:
            if not any(w.hits_segment((x, y - .02), (x, g.circuit_box.y0)) for w in walls) and not any(abs(v - x) < .12 and low < y - .02 for v, low, _ in upright):
                if found and abs(found[-1][1] - x) < .051:
                    found[-1][1] = x
                else:
                    found.append([x, x])
            x += .05
    return [[round(lo, 2), round(hi, 2)] for lo, hi in sorted(found)]


def _room_for(g: SimpleNamespace, asked: dict[str, list]) -> dict[str, str]:
    """For quantities that cannot come straight down anywhere: the column to open, beside a stage frame if their wire leaves one,
    wide enough for all the lines that need it."""
    extra = {v for more in g.base["added"].values() for v in (more.values() if isinstance(more, dict) else more)}
    reach: dict[str, float] = {}
    for key, p in g.pins.items():
        n = key.split(".")[0]
        if n not in extra:
            reach[n] = max(reach.get(n, -99), p[0])
    beside: dict[str, str] = {}
    for name, runs in asked.items():
        level = [(min(a[0], b[0]), max(a[0], b[0])) for a, b in runs if abs(a[1] - b[1]) < 1e-6]
        if not level or _ways_down(g, runs):
            continue
        low, high = min(v[0] for v in level), max(v[1] for v in level)
        leaves = [(b.x1, [m for m in r["members"] if m in reach]) for r, b in zip(g.base["frame_items"], g.boxes) if low < b.x1 < high + .2]
        row = max(leaves)[1] if leaves else [n for n, x in reach.items() if low - .1 < x < high - .3]
        if row:
            beside[name] = max(row, key=lambda n: (round(reach[n], 2), n))
    return {name: f"{{right_of: {n}, by: {.65 + .65 * list(beside.values()).count(n):.1f}}}" for name, n in beside.items()}


def _along(a: Point, b: Point, d: float) -> Point:
    k = d / (math.dist(a, b) or 1)
    return a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k


def _ring_on(p: Point, layout, fps, move) -> str | None:
    """The part that the ring of a current measured at this point would stand on."""
    for e in layout.elements:
        for b in fps[e.id].bodies:
            dx, dy = max(b.x0 + move[0] - p[0], 0, p[0] - b.x1 - move[0]), max(b.y0 + move[1] - p[1], 0, p[1] - b.y1 - move[1])
            if math.hypot(dx, dy) < js.RING:
                return e.id
    return None


def _onto(p: Point, a: Point, b: Point) -> Point | None:
    """The point of an upright or level run nearest to ``p``."""
    return min(max(p[0], min(a[0], b[0])), max(a[0], b[0])), min(max(p[1], min(a[1], b[1])), max(a[1], b[1]))


def _start_near(sig, towards: Point, runs=()) -> Point:
    """Where to measure for a line that leaves towards that point: straight across from it where a run of the wire is."""
    straight = [p for a, b in runs if (p := _onto(towards, a, b)) and min(abs(p[0] - towards[0]), abs(p[1] - towards[1])) < 1e-6 < math.dist(p, towards)]
    if straight:
        return min(straight, key=lambda p: math.dist(p, towards))
    return min((p.at for p in sig.places), key=lambda q: min(abs(q[0] - towards[0]), abs(q[1] - towards[1])) + .01 * math.dist(q, towards))


def _facing(source: Port, at: Point, way: int) -> bool:
    """The two ends look straight at each other over a short way."""
    if (source.way + 2) % 4 != way:
        return False
    k = 0 if way in (0, 2) else 1
    ahead = (at[k] - source.at[k]) * (1 if source.way in (0, 1) else -1)
    return abs(at[1 - k] - source.at[1 - k]) < 1e-6 and .2 < ahead < 1.2


def _turned(path: list[Point], leaves: int | None, enters: int) -> list[Point]:
    """The one corner that is beyond doubt, put in where the caller left it out: a line leaves and enters a block straight, so the
    turn between the outermost way point and the block can only be in one place."""
    def off(a: Point, b: Point) -> bool:
        return abs(a[0] - b[0]) >= .03 and abs(a[1] - b[1]) >= .03

    path = list(path)
    if len(path) == 2 and leaves is not None and leaves % 2 == enters % 2:
        return path                                        # two turns, and nobody said where
    if leaves is not None and len(path) > 2 and off(path[0], path[1]):
        path.insert(1, (path[1][0], path[0][1]) if leaves % 2 == 0 else (path[0][0], path[1][1]))
    if off(path[-2], path[-1]):
        path.insert(-1, (path[-2][0], path[-1][1]) if enters % 2 == 0 else (path[-1][0], path[-2][1]))
    return path


def _squared(path: list[Point], where: str) -> list[Point]:
    """Points given to a hundredth of a centimetre, put exactly in line; anything else must be level or upright."""
    pts = [list(p) for p in path]
    n = len(pts)
    for i in range(1, n):
        for k in (0, 1):
            if abs(pts[i][k] - pts[i - 1][k]) < .03:
                fixed = i == n - 1
                (pts[i - 1] if fixed else pts[i])[k] = (pts[i] if fixed else pts[i - 1])[k]
    for i in range(n - 1, 0, -1):                       # what the end moved, moves on towards the start
        for k in (0, 1):
            if 0 < abs(pts[i][k] - pts[i - 1][k]) < .03 and i - 1 > 0:
                pts[i - 1][k] = pts[i][k]
    for a, b in zip(pts, pts[1:]):
        if abs(a[0] - b[0]) > 1e-6 and abs(a[1] - b[1]) > 1e-6:
            raise SheetError(f"{where}：({a[0]:.2f}, {a[1]:.2f}) 到 ({b[0]:.2f}, {b[1]:.2f}) 是斜的，中间补一个拐点")
    return wr._straight([tuple(p) for p in pts if True])


def _under_edge(frame: Box, fps, move, layout, s, wide) -> list[tuple[str, str]]:
    """(part or name, side) a frame's border runs through."""
    things = [(n, move(b)) for n, f in fps.items() for b in f.bodies] + [(f"{n} 的名称", move(b)) for n, f in fps.items() for b in f.labels] \
        + [("图上的文字", move(annotation_box(a, s, wide))) for a in layout.annotations]
    edges = {"bottom": ((frame.x0, frame.y0), (frame.x1, frame.y0)), "top": ((frame.x0, frame.y1), (frame.x1, frame.y1)),
             "left": ((frame.x0, frame.y0), (frame.x0, frame.y1)), "right": ((frame.x1, frame.y0), (frame.x1, frame.y1))}
    out = []
    for what, b in things:
        inner = Box(b.x0 + .02, b.y0 + .02, b.x1 - .02, b.y1 - .02)
        if inner.x1 > inner.x0 and inner.y1 > inner.y0:
            out += [(what, side) for side, (p, q) in edges.items() if inner.hits_segment(p, q)]
    return list(dict.fromkeys(out))


def _overlaps(lines: dict, bodies, words, drivers, parts, machines=(), called=None) -> list[str]:
    out = []
    shrunk = lambda b: Box(b.x0 + .03, b.y0 + .03, b.x1 - .03, b.y1 - .03)
    called = called or {}
    things = [(shrunk(b), "控制方块") for b in bodies] + [(shrunk(b), "驱动框") for b in drivers] + [(shrunk(b), called.get(id(b), "主电路的器件")) for b in parts] + \
        [(shrunk(b), called.get(id(b), "文字")) for b in words]
    for name, group in lines.items():
        for line in group:
            for a, b in zip(line, line[1:]):
                for box, what in things:
                    if box.x1 > box.x0 and box.y1 > box.y0 and box.hits_segment(a, b):
                        out.append(f"{name} 在 ({(box.x0 + box.x1) / 2:.2f}, {(box.y0 + box.y1) / 2:.2f}) 穿过{what}")
                for box in machines:                                    # round: the corners of the box around it are free
                    middle = ((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
                    if math.dist(_onto(middle, a, b), middle) < (box.x1 - box.x0) / 2 - .03:
                        out.append(f"{name} 在 ({middle[0]:.2f}, {middle[1]:.2f}) 穿过电机")
    return list(dict.fromkeys(out))


def _tight(lines: dict, head: float, frames) -> list[str]:
    """Lines that would be read wrongly: too short for their arrowhead, an end that all but touches another signal, a run on a frame's border."""
    out, near = [], .1
    for name, a, b in ((n, a, b) for n, group in lines.items() for line in group for a, b in zip(line, line[1:])):
        k = 0 if abs(a[0] - b[0]) < 1e-6 else 1                      # upright: along the left and right borders
        for title, f in frames:
            (lo, hi), edges = ((f.y0, f.y1), (f.x0, f.x1)) if k == 0 else ((f.x0, f.x1), (f.y0, f.y1))
            if min(max(a[1 - k], b[1 - k]), hi) - max(min(a[1 - k], b[1 - k]), lo) > .4 and min(abs(a[k] - e) for e in edges) < near:
                out.append(f"{name} 沿着“{title}”的框边走，挪开一点或用 arrangement.circuit.open 拉开")
    for name, group in lines.items():
        for line in group:
            if sum(math.dist(a, b) for a, b in zip(line, line[1:])) < head + .06:
                out.append(f"{name} 在 ({line[-1][0]:.2f}, {line[-1][1]:.2f}) 只有 {sum(math.dist(a, b) for a, b in zip(line, line[1:])):.2f} cm，箭头放不下，把两边拉开")
        for other, more in lines.items():
            if other == name:
                continue
            for p in {q for line in group for q in (line[0], line[-1])}:
                for a, b in (r for line in more for r in zip(line, line[1:])):
                    if math.dist(_onto(p, a, b), p) < near:
                        out.append(f"{name} 的线头 ({p[0]:.2f}, {p[1]:.2f}) 几乎碰到 {other} 的线")
    return list(dict.fromkeys(out))


__all__ = ["Port", "Wire", "draw", "measure", "signals_of"]
