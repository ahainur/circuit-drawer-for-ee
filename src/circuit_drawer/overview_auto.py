"""Where the control blocks stand when nobody says: one column under each leg of a converter with parallel phases.

The arrangement papers use for interleaved converters: the driver under the legs, under every leg its own modulator and
current loop, the measured currents coming straight down beside the legs, the shared outer loop along the bottom, flowing
from the measured output towards the columns.  ``columns`` writes it as the table ``whole_sheet`` takes (the one a model
writes by hand), so every rule of that drawing is checked as usual.  A controller of another shape is not forced into it:
``Unlike`` says what is different, and the page uses the drawing with names at both ends.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re

from .geometry import text_size

GAP = .42                 # between two blocks of a column: an arrow
LANE = .3                 # between two lines side by side
LEG = 1.6                 # smallest distance of two legs, with the name of a switch and the next gate between them
DRIVER = .68              # distance of the driver box from the circuit
SUM = .16
MAX_CHAIN, MAX_LEGS = 5, 4


class Unlike(ValueError):
    """The controller is not a set of equal columns; the text says why."""


@dataclass
class _Loop:
    legs: list[tuple[str, float]]                       # (output, x), left to right
    chains: list[list[str]]                             # of each: modulator first, its summing point last
    currents: list[tuple[str, str]]                     # of each: (probe, input of the summing point)
    main: dict[str, str] = field(default_factory=dict)  # block -> its input from the block before
    shared: list[str] = field(default_factory=list)     # inputs of the shared reference, one per column
    outer: list[str] = field(default_factory=list)      # the outer loop, last block first, its summing point last
    voltage: tuple[str, str] | None = None              # (probe, input) of the outer loop
    reference: str | None = None                        # the tag it follows
    enable: list[str] = field(default_factory=list)     # blocks of a release all modulators read, first one first
    watched: tuple[str, str] | None = None              # (probe, input) of the first of them
    released: list[str] = field(default_factory=list)   # inputs of the modulators


def _block(port: str) -> str:
    return port.split(".", 1)[0]


def _read(m: dict) -> _Loop:
    """The controller as columns with one outer loop; every block has to have its place in that."""
    blocks, signals = m["blocks"], m["signals"]
    into = {to: s for s in signals for to in s["to"]}
    out_of = {s["from"]: s for s in signals}
    probe = lambda s: s["from"].removeprefix("probe ") if s["from"].startswith("probe ") else None
    inputs = lambda b: [f"{b}.{side}" for side, way in blocks[b]["sides"].items() if way == "in"]
    outs = m["outputs"]
    if not 2 <= len(outs) <= MAX_LEGS:
        raise Unlike(f"{len(outs)} 路驱动输出，分列画法用于 2 到 {MAX_LEGS} 相并联")
    legs = []
    for name, o in outs.items():
        xs = {round(p[0], 2) for sw in o["switches"] for p in m["parts"].get(sw, {}).values()}
        if len(xs) != 1:
            raise Unlike("一路输出驱动的开关不在同一个桥臂上")
        legs.append((name, xs.pop()))
    legs.sort(key=lambda leg: leg[1])
    if any(b[1] - a[1] < .5 for a, b in zip(legs, legs[1:])):
        raise Unlike("几路输出驱动同一个桥臂")
    if len({o["from"] for o in outs.values()}) != len(outs):
        raise Unlike("几路驱动来自同一个调制方块")
    loop = _Loop(legs, [], [])
    ends, sides = set(), []
    for name, _ in legs:
        chain, now = [], _block(outs[name]["from"])
        while True:
            chain.append(now)
            if len(chain) > MAX_CHAIN:
                raise Unlike("每相的控制环节太多，竖着排不下")
            read = {i: into.get(i) for i in inputs(now)}
            own = {i: s for i, s in read.items() if s and probe(s) is None and len(s["to"]) == 1 and _block(s["from"]) in blocks
                   and blocks[_block(s["from"])]["type"] != "tag"}
            rest = {i: s for i, s in read.items() if i not in own}
            if len(own) == 1:
                (port, s), = own.items()
                loop.main[now] = port
                sides.append((name, now, rest))
                now = _block(s["from"])
                continue
            measured = {i: s for i, s in rest.items() if s and probe(s)}
            common = {i: s for i, s in rest.items() if s and not probe(s) and len(s["to"]) == len(legs)}
            if own or len(rest) != 2 or len(measured) != 1 or len(common) != 1 or blocks[now]["type"] != "sum":
                raise Unlike(f"{now} 不是“共用给定减本相测量量”的误差点")
            (i, s), = measured.items()
            if len(s["to"]) != 1:
                raise Unlike(f"{probe(s)} 不止送到一处")
            loop.currents.append((probe(s), i))
            (i, s), = common.items()
            loop.shared.append(i)
            ends.add(s["from"])
            break
        loop.chains.append(chain)
    if len(ends) != 1:
        raise Unlike("各相的给定不是同一个")
    if len({tuple(blocks[b]["type"] for b in c) for c in loop.chains}) != 1:
        raise Unlike("各相的控制环节不一样")
    # what else the columns read: one release for all modulators
    extra = [(name, b, i, s) for name, b, rest in sides for i, s in rest.items()]
    if extra:
        if len(extra) != len(legs) or len({s["from"] if s else None for *_, s in extra}) != 1 or any(b != c[0] for (_, b, _, _), c in zip(extra, loop.chains)):
            raise Unlike("调制以外的环节还读别的信号")
        s = extra[0][3]
        if s is None or len(s["to"]) != len(legs):
            raise Unlike("使能信号还送到别处")
        loop.released = [i for _, _, i, _ in extra]
        now, chain = _block(s["from"]), []
        while True:
            chain.append(now)
            read = [(i, into.get(i)) for i in inputs(now)] if now in blocks else []
            if len(read) != 1 or read[0][1] is None or len(read[0][1]["to"]) != 1 or len(chain) > 3:
                raise Unlike("使能信号的来路不是一条直链")
            i, s = read[0]
            loop.main[now] = i
            if probe(s):
                loop.watched = probe(s), i
                break
            now = _block(s["from"])
        loop.enable = chain[::-1]
    # the outer loop, back from the shared reference
    now = _block(ends.pop())
    if now not in blocks or blocks[now]["type"] == "tag":
        raise Unlike("没有共用的外环")
    while True:
        loop.outer.append(now)
        if len(loop.outer) > MAX_CHAIN:
            raise Unlike("外环环节太多，一行排不下")
        read = {i: into.get(i) for i in inputs(now)}
        if any(s is None or len(s["to"]) != 1 for s in read.values()):
            raise Unlike(f"外环的 {now} 还和别处共用信号")
        if len(read) == 1:
            (i, s), = read.items()
            if probe(s) or _block(s["from"]) not in blocks or blocks[_block(s["from"])]["type"] == "tag":
                raise Unlike("外环没有误差点")
            loop.main[now] = i
            now = _block(s["from"])
            continue
        measured = [(i, s) for i, s in read.items() if probe(s)]
        given = [(i, s) for i, s in read.items() if not probe(s) and blocks.get(_block(s["from"]), {}).get("type") == "tag"]
        if len(read) != 2 or len(measured) != 1 or len(given) != 1 or blocks[now]["type"] != "sum":
            raise Unlike(f"外环的 {now} 不是“给定减测量量”的误差点")
        loop.voltage = probe(measured[0][1]), measured[0][0]
        loop.main[now], loop.reference = given[0][0], _block(given[0][1]["from"])
        break
    placed = {b for c in loop.chains for b in c} | set(loop.outer) | set(loop.enable) | {loop.reference}
    if left := sorted(set(blocks) - placed):
        raise Unlike(f"{'、'.join(left[:4])} 不属于任何一列，也不在外环上")
    return loop


# ---- the circuit, its white space closed up ---------------------------------------------------------------------
def _eased(levels: list[float], fixed: list[tuple[float, float]], least, more: dict[float, float]) -> dict[float, float]:
    """{old: new} of one axis: a gap inside a part keeps its length, any other one shrinks towards ``least(a, b)``;
    ``more``: cm added after a level."""
    out, at = {}, 0.0
    for k, v in enumerate(levels):
        if k:
            a = levels[k - 1]
            gap = v - a
            if not any(lo - 1e-6 <= a and v <= hi + 1e-6 for lo, hi in fixed):
                gap = min(gap, max(least(a, v), .62 * gap))
            at += gap + more.get(a, 0.0)
        out[v] = at
    return out


def _redrawn(raw: dict, legs: list[float], room: float, before: float = 0) -> dict | None:
    """The circuit with its rails and legs closer together, ``room`` cm more right of the last leg and ``before`` cm more left
    of the first; None where the sheet has things a redrawn circuit would lose."""
    from .mode_sheet import bare
    raw = bare(raw)             # as the combined drawing has it, without the sheet's own small picture of the controller
    if raw.get("annotations") or raw.get("callouts") or "modules" in raw or "instances" in raw:
        return None
    parts = {e["id"]: e for e in raw["elements"]}
    r = lambda v: round(v, 4)
    bends = [p for w in raw.get("wires") or [] for p in w]
    ends = [p for e in parts.values() for p in e["pins"].values()]
    xs, ys = (sorted({r(p[k]) for p in [*bends, *ends]}) for k in (0, 1))
    stiff = {"mosfet", "igbt", "jfet", "nmos", "pmos", "D", "scr", "transformer"}
    across, along, rows = [], [], set()
    for e in parts.values():
        px, py = [r(p[0]) for p in e["pins"].values()], [r(p[1]) for p in e["pins"].values()]
        flat = max(px) - min(px) > max(py) - min(py)
        if flat:
            across.append((min(px), max(px)))
            rows.add(py[0])
        elif e["kind"] in stiff or max(py) - min(py) < 1.3:
            along.append((min(py), max(py)))
        if e["kind"] in stiff:
            across.append((min(px), max(px)))
    column = {r(p[0]) for e in parts.values() if max(q[0] for q in e["pins"].values()) - min(q[0] for q in e["pins"].values()) < .6
              for p in e["pins"].values()}
    fx = _eased(xs, across, lambda a, b: LEG if a in legs and b in legs else 1.15 if a in column and b in column else .45, {r(legs[-1]): room, **({max(ahead): before} if before and (ahead := [x for x in xs if x < r(legs[0])]) else {})})
    fy = _eased(ys, along, lambda a, b: .75 if a in rows and b in rows else .3, {})
    move = lambda p: [r(fx[r(p[0])]), r(fy[r(p[1])])]
    hops = raw.get("hops") or []
    if any(r(p[0]) not in fx or r(p[1]) not in fy for p in hops):
        return None
    return {"parts": {n: {"pins": {k: move(p) for k, p in e["pins"].items()}} for n, e in parts.items()},
            "wires": [[move(p) for p in w] for w in raw.get("wires") or []], "hops": [move(p) for p in hops]}


# ---- the table -----------------------------------------------------------------------------------------------------
def _lanes(m: dict, loop: _Loop, right: float, least: float, left: float):
    """x of every measuring line: the currents beside the legs, the output voltage right of them, the watched one left."""
    down = {name: [list(v) for v in t.get("straight_down") or []] for name, t in m["measured"].items()}

    def pick(name, lo, hi, last=False):
        spans = [(max(a, lo), min(b, hi)) for a, b in down.get(name, []) if min(b, hi) >= max(a, lo) - 1e-6]
        return None if not spans else sum(spans[-1]) / 2 if last else spans[0][0]
    xs, at = [], right
    # the innermost line belongs to the last leg: the lines nest without crossing
    for name, _ in reversed(loop.currents):
        x = pick(name, at, 1e3)
        if x is None:
            return None
        xs.append(x)
        at = x + LANE
    # the output is read where all phases have joined, as far right as the reference still has room
    spans = [(max(a, at + .1), b) for a, b in down.get(loop.voltage[0], []) if b >= at + .1]
    room = m["circuit"][2] - (SUM + .5 + m["blocks"][loop.reference]["size"][0])
    voltage = next((a for a, _ in sorted(spans, reverse=True) if a <= room), spans[0][0] if spans else None)
    watched = pick(loop.watched[0], least, left, last=True) if loop.watched else None
    if voltage is None or loop.watched and watched is None:
        return None
    return xs[::-1], voltage, watched


def _table(m: dict, loop: _Loop, circuit: dict, labels: dict[str, str], style: dict) -> dict:
    from .drawing_style import WIDTH
    from .whole_sheet import least_box
    blocks = m["blocks"]
    legs = [x for _, x in loop.legs]
    size = lambda b: blocks[b]["size"]
    tall = {b: size(b)[1] for b in blocks}
    mods = [c[0] for c in loop.chains]
    words = {b: [blocks[b].get("text") or "", *([labels[b]] if labels.get(b) else [])] for b in mods}
    if any(not w[0] for w in words.values()):
        raise Unlike("调制方块没有文字")
    least = [least_box(w, style) for w in words.values()]       # the face and the weight of a reference picture may need more
    wide = max(*(size(b)[0] + .1 for b in mods), *(w + .02 for w, _ in least))
    high = max(max(tall[b] for b in mods) + (.36 if any(len(w) > 1 for w in words.values()) else 0), *(h + .02 for _, h in least))
    pitch = min(b - a for a, b in zip(legs, legs[1:]))
    most = max(size(b)[0] for c in loop.chains for b in c)
    if max(wide, most) + LANE + .35 > pitch:
        raise Unlike(f"桥臂间距 {pitch:.2f} cm，每相的方块宽 {max(wide, most):.2f} cm，放不进自己的桥臂下面")
    need = max(m["outputs"][name]["box_at_least"][0] for name, _ in loop.legs)
    box = max(legs[-1] - legs[0] + wide + .35, need)
    middle = (legs[0] + legs[-1]) / 2
    names = ", ".join(m["outputs"][loop.legs[-1][0]]["switches"])
    face = WIDTH[style["text"]["family"]]
    word = text_size(names, 8)[0] * face    # beside the last gate arrow
    right, left = max(middle + box / 2 + .2, legs[-1] + .2 + word + .2), min(middle - box / 2, legs[0] - wide / 2) - .2
    found, beside = None, "right"
    half = max((size(b)[0] / 2 for b in loop.enable), default=0)
    word = max((text_size(re.sub(r"\\(?:\W|[A-Za-z]+)", "x", labels[b]), 8)[0] * face + .15 for b in loop.enable if labels.get(b)), default=0)
    # a release stands left of the driver, its labels on the side that has room; they may pass the edge of the circuit a little
    for beside, lo, hi in (("right", half, left - half - word), ("left", half + word - .2, left - half)):
        found = _lanes(m, loop, right, lo, hi)
        if found:
            break
    if found is None:
        raise Unlike("测量线不能从主电路里直着走下来")
    currents, voltage, watched = found
    n = len(legs)
    out: dict = {"circuit": circuit, "blocks": {}, "via": {}, "merge": {}}
    place, via, merge = out["blocks"], out["via"], out["merge"]
    thick = max(m["outputs"][name]["box_at_least"][1] for name, _ in loop.legs) + .06
    yd = -(DRIVER + thick / 2)
    out["drivers"] = [{"at": [round(middle, 3), yd], "size": [round(box, 3), thick],
                       "inputs": {name: f"s{x - middle:+.3f}" if abs(x - middle) > .004 else "s" for name, x in loop.legs}}]
    # rows of the columns, the modulators first
    y = yd - thick / 2 - GAP - high / 2
    rows = [y]
    y -= high / 2
    release = None
    if loop.enable:
        release = y - .34
        y -= .3
    for k in range(1, len(loop.chains[0])):
        h = max(2 * SUM if blocks[c[k]]["type"] == "sum" else tall[c[k]] for c in loop.chains)
        y -= GAP + h / 2
        rows.append(y)
        y -= h / 2
    sums = rows[-1]
    buses = [sums - SUM - .42 - LANE * (n - 1 - k) for k in range(n)]         # the first leg's current uses the lowest one
    back = max(tall[b] for b in loop.outer)
    bottom = buses[0] - .3 - back / 2
    side = wide / 2 if n > 1 else 0
    lane = max(min(side, pitch - most / 2 - .2), .4)
    for k, ((name, x), chain) in enumerate(zip(loop.legs, loop.chains)):
        via[f"drive:{name}"] = []
        for b, y in zip(chain, rows):
            if b == chain[0]:
                merge[f"{b}_box"] = {"blocks": [b], "text": words[b], "at": [x, y], "size": [round(wide, 3), round(high, 3)],
                                     "ports": {loop.main.get(b, ""): "s", m["outputs"][name]["from"]: "n", **({loop.released[k]: "s-0.3"} if loop.released else {})}}
                merge[f"{b}_box"]["ports"].pop("", None)
            elif b == chain[-1]:
                ports = blocks[b]["sides"]
                out_side = next(s for s, way in ports.items() if way == "out")
                place[b] = {"at": [x, y], "faces": {loop.shared[k].split(".", 1)[1]: "w", loop.currents[k][1].split(".", 1)[1]: "s", out_side: "n"}}
            else:
                place[b] = {"at": [x, y], "flow": "up", **({"label": "right"} if labels.get(b) else {})}
        probe, port = loop.currents[k]
        start = next(((a, b) for a, b in [_wire_at(m, probe, currents[k])] if a is not None), None)
        via[port] = [[round(currents[k], 3), round(start[0], 3)], [round(currents[k], 3), round(buses[k], 3)], [x, round(buses[k], 3)]]
        via[loop.shared[k]] = [[round(x - lane, 3), round(bottom, 3)], [round(x - lane, 3), round(sums, 3)]]
    # the outer loop flows along the bottom, from under the measured output to the columns
    end = loop.outer[-1]
    ports = blocks[end]["sides"]
    given, measured = loop.main[end].split(".", 1)[1], loop.voltage[1].split(".", 1)[1]
    place[end] = {"at": [round(voltage, 3), round(bottom, 3)], "faces": {given: "e", measured: "n", next(s for s, way in ports.items() if way == "out"): "w"}}
    via[loop.voltage[1]] = [[round(voltage, 3), round(_wire_at(m, loop.voltage[0], voltage)[0], 3)]]
    x = voltage - SUM
    for b in reversed(loop.outer[:-1]):
        w = size(b)[0]
        x -= .45 + w / 2
        place[b] = {"at": [round(x, 3), round(bottom, 3)], "flow": "left"}
        x -= w / 2
    if x < legs[0] - lane + .3:
        raise Unlike("外环太长，伸到第一相的左边去了")
    place[loop.reference] = {"at": [round(voltage + SUM + .5 + size(loop.reference)[0] / 2, 3), round(bottom, 3)], "flow": "left"}
    if loop.enable:
        y = yd + thick / 2
        for b in loop.enable:
            y -= tall[b] / 2
            place[b] = {"at": [round(watched, 3), round(y, 3)], "flow": "down", **({"label": beside} if labels.get(b) else {})}
            y -= tall[b] / 2 + GAP
        if y + GAP < release + .2:
            raise Unlike("使能链太长")
        via[loop.watched[1]] = [[round(watched, 3), round(_wire_at(m, loop.watched[0], watched)[0], 3)]]
        for k, x in enumerate(legs):
            begin = watched if k == 0 else legs[k - 1] - .3
            via[loop.released[k]] = [[round(begin, 3), round(release, 3)], [round(x - .3, 3), round(release, 3)]]
    return out


def _wire_at(m: dict, probe: str, x: float):
    """Height of the lowest level stretch of the measured conductor at ``x``: the line starts there and meets nothing of it."""
    found = [y0 for x0, y0, x1, y1 in m["measured"][probe]["runs"] if abs(y0 - y1) < 1e-6 and min(x0, x1) - 1e-6 <= x <= max(x0, x1) + 1e-6]
    if not found:
        raise Unlike(f"{probe} 的测量线找不到起点")
    return min(found), x


def columns(raw: dict, style: dict, lang: str) -> dict:
    """The arrangement of ``raw`` (its controller inline) for ``whole_sheet.draw``; ``Unlike`` where it has another shape."""
    from . import whole_sheet
    from .drawing_style import WIDTH
    from .mode_sheet import SheetError
    control = raw["closed_loop"]["control"]
    labels = {b["id"]: b["label"] for b in control.get("blocks") or [] if isinstance(b.get("label"), str) and b["label"].strip()}
    m = whole_sheet.measure(raw, style, lang=lang, frames=[])
    loop = _read(m)
    parts = {e["id"]: e["pins"] for e in raw["elements"]}
    beside = max(text_size(", ".join(v["switches"]), 8)[0] for v in m["outputs"].values()) * max(WIDTH[style["text"]["family"]] - 1, 0)
    legs = sorted(round(next(p[0] for k, p in parts[next(iter(v["switches"]))].items() if k not in ("g", "gate")), 4) for v in m["outputs"].values())
    first = None
    for circuit in (_redrawn(raw, legs, LANE * len(legs) + .75 + beside, beside), {}):
        if circuit is None:
            continue
        circuit = {"redraw": circuit} if circuit else {}
        try:
            seen = whole_sheet.measure(raw, style, lang=lang, frames=[], circuit=circuit or None) if circuit else m
            return _table(seen, _read(seen), circuit, labels, style)
        except (SheetError, Unlike) as exc:
            first = first or exc
    raise first if isinstance(first, Unlike) else Unlike(str(first).splitlines()[0][:200])
