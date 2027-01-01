"""Is what a style figure shows still the project's own?

A figure drawn after a reference picture borrows its look only.  Before the figure leaves the program
this module reads the finished drawing back, lines as they stand on the page, and compares it with the
project: the wiring pin by pin, the connections of the controller, the direction of every current path,
the sensors and the drive lines.  It does not ask the drawing code what it meant to draw.  A difference
is an error of the program or of the project, never something to pass over, so the figure is refused.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re

import numpy as np

from .layout import Layout
from .profiles import get_profile
from .switch_cells import ENDS

NEAR = .02              # cm: closer than this is touching; separate lines stand .07 cm apart or more
QUIET = .02             # a current below this share of its own peak says nothing about direction
Point = tuple[float, float]


@dataclass
class Result:
    checks: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def add(self, item: str, count: int, problems: list[str], note: str = "") -> None:
        self.checks.append({"item": item, "compared": count, "result": "不一致" if problems else "一致",
                            **({"note": note} if note else {})})
        self.problems += problems


def _on(p: Point, a: Point, b: Point, near: float = NEAR) -> bool:
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = dx * dx + dy * dy
    t = 0 if n < 1e-12 else min(max(((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / n, 0), 1)
    return math.dist(p, (a[0] + t * dx, a[1] + t * dy)) <= near


class _Sets:
    def __init__(self):
        self.of: dict = {}

    def root(self, x):
        self.of.setdefault(x, x)
        while self.of[x] != x:
            x = self.of[x]
        return x

    def tie(self, a, b):
        self.of[self.root(a)] = self.root(b)

    def groups(self) -> set[frozenset]:
        out: dict = {}
        for x in list(self.of):
            out.setdefault(self.root(x), set()).add(x)
        return {frozenset(g) for g in out.values()}


# ---- the wiring --------------------------------------------------------------------------------------------
def _partition(nets: dict[str, int], keep=None) -> set[frozenset]:
    groups: dict[int, set[str]] = {}
    for pin, net in nets.items():
        if keep is None or pin.partition(".")[0] in keep:
            groups.setdefault(net, set()).add(pin)
    return {frozenset(g) for g in groups.values()}


def read_nets(raw: dict) -> dict[str, int]:
    """The net of every pin, read off the coordinates alone: wires join at their ends and where an end or a
    pin lies on another wire; two wires that cross do not."""
    sets = _Sets()
    pins = {f"{e['id']}.{n}": (float(p[0]), float(p[1])) for e in raw["elements"] for n, p in e["pins"].items()}
    runs = [(i, tuple(map(float, a)), tuple(map(float, b))) for i, w in enumerate(raw.get("wires", [])) for a, b in zip(w, w[1:])]
    for i, a, b in runs:
        sets.tie(("wire", i), ("wire", i))
    for ref, p in pins.items():
        sets.tie(ref, ref)
        for i, a, b in runs:
            if _on(p, a, b, 1e-4):
                sets.tie(ref, ("wire", i))
        for other, q in pins.items():
            if math.dist(p, q) < 1e-4:
                sets.tie(ref, other)
    for i, w in enumerate(raw.get("wires", [])):
        for p in (w[0], w[-1]):
            for j, a, b in runs:
                if j != i and _on(tuple(map(float, p)), a, b, 1e-4):
                    sets.tie(("wire", i), ("wire", j))
    names: dict = {}
    return {ref: names.setdefault(sets.root(ref), len(names)) for ref in pins}


def wiring(result: Result, project: dict, drawn: dict, added: dict) -> None:
    """Same parts, same pins on the same nets; the only extra parts are a switch's own diode and capacitance."""
    own, now = read_nets(project), read_nets(drawn)
    parts = {e["id"]: e for e in project["elements"]}
    shown = {e["id"]: e for e in drawn["elements"]}
    problems = [f"图上少了器件 {n}" for n in parts if n not in shown]
    extra = {v for a in added.values() for k, v in a.items() if k in ("diode", "capacitance")}
    problems += [f"图上多了器件 {n}" for n in shown if n not in parts and n not in extra]
    for n, e in parts.items():
        if n in shown and (e["kind"], e.get("label")) != (shown[n]["kind"], shown[n].get("label")):
            problems.append(f"{n} 的类型或名称和工程不同")
    if _partition(own) != _partition(now, set(parts)):
        gone = _partition(own) - _partition(now, set(parts))
        problems.append("接线和工程不同：" + "；".join("、".join(sorted(g)) for g in list(gone)[:3]))
    for switch, here in added.items():
        low, high = (now[f"{switch}.{n}"] for n in ENDS[parts[switch]["kind"]])
        if here.get("diode") and (now[f"{here['diode']}.a"], now[f"{here['diode']}.b"]) != (low, high):
            problems.append(f"{switch} 旁边的体二极管没有接在它的两端，或方向反了")
        if here.get("capacitance") and {now[f"{here['capacitance']}.a"], now[f"{here['capacitance']}.b"]} != {low, high}:
            problems.append(f"{switch} 旁边的结电容没有接在它的两端")
    result.add("主电路接线", len(own), problems, f"另画出 {len(extra)} 个开关自带的体二极管和结电容" if extra else "")


def frames(result: Result, trace: dict) -> None:
    """A frame the caller asked for holds its own parts and no other."""
    problems, seen = [], 0
    for g in trace["groups"]:
        x0, x1 = sorted((g["from"][0], g["to"][0]))
        y0, y1 = sorted((g["from"][1], g["to"][1]))
        for e in trace["drawn"]["elements"]:
            pins = list(e["pins"].values())
            mid = [sum(p[k] for p in pins) / len(pins) for k in (0, 1)]
            inside = x0 < mid[0] < x1 and y0 < mid[1] < y1
            seen += inside
            if inside != (e["id"] in g["parts"]):
                problems.append(f"框“{g['title']}”" + (f"里多了 {e['id']}" if inside else f"没有框住 {e['id']}"))
    result.add("色块里的器件", seen, problems)


# ---- current paths ------------------------------------------------------------------------------------------
def _runs_over(points: list[Point], a: Point, b: Point) -> int:
    """+1 when the line runs over a part from pin a to pin b, -1 from b to a, 0 when it does not run over it."""
    for p, q in zip(points, points[1:]):
        if _on(a, p, q) and _on(b, p, q):
            return 1 if (b[0] - a[0]) * (q[0] - p[0]) + (b[1] - a[1]) * (q[1] - p[1]) > 0 else -1
    return 0


def _ways(layout: Layout, nets: dict, loops) -> dict[str, tuple[str, set[int]]]:
    """{branch: (its two pins, {+1 into the first, -1 into the second})} for loops as the project writes them."""
    from .modes import _member, _net_sequence
    net = lambda m, i: nets[f"{m.el}.{m.pins[i]}"]
    out: dict[str, tuple] = {}
    for loop in loops:
        groups = [[_member(layout, r) for r in str(g).split("|")] for g in loop]
        seq = _net_sequence(groups, net)
        for n, group in zip(seq or [], groups):
            for m in group:
                key = m.el + (f":{m.part}" if m.part else "")
                out.setdefault(key, (m, set()))[1].add(1 if net(m, 0) == n else -1)
    return out


def _backwards(line, finished) -> bool:
    """A line moved beside its wire that runs the other way than the wire's own.

    Every piece is held against the nearest parallel piece of the wire; a loop that crosses itself
    has no sense of its own to compare."""
    points = [*line.points, line.points[0]] if line.shut else line.points
    own = [(p, q) for p, q in zip(points, points[1:]) if math.dist(p, q) > 1e-6]
    done = [*finished.points, finished.points[0]] if finished.shut else finished.points
    along = 0.0
    for p, q in zip(done, done[1:]):
        long = math.dist(p, q)
        if long < 1e-6:
            continue
        way = ((q[0] - p[0]) / long, (q[1] - p[1]) / long)
        near = []
        for a, b in own:
            u, v = (((c[0] - p[0]) * way[0] + (c[1] - p[1]) * way[1]) for c in (a, b))
            shared = min(max(u, v), long) - max(min(u, v), 0)
            if abs(abs(v - u) - math.dist(a, b)) < 1e-6 and shared > .05:
                near.append((abs((a[0] - p[0]) * way[1] - (a[1] - p[1]) * way[0]), shared if v > u else -shared))
        if near:
            closest = min(d for d, _ in near)
            along += sum(s for d, s in near if d < closest + .02)
    return along < 0


def _against(finished) -> bool:
    """An arrowhead that does not point the way its line runs."""
    for at, angle in finished.heads:
        way = (math.cos(math.radians(angle)), math.sin(math.radians(angle)))
        fits = [((q[0] - p[0]) * way[0] + (q[1] - p[1]) * way[1]) / (math.dist(p, q) or 1)
                for p, q in zip(finished.points, finished.points[1:]) if _on(at, p, q, .06)]
        if fits and max(fits) < .9:
            return True
    return False


def modes(result: Result, project: dict, trace: dict) -> None:
    """The conducting parts and the direction of every drawn path against the loops the project holds."""
    from .switch_cells import opposite
    layout, nets, scale, added = trace["layout"], trace["nets"], trace["scale"], trace["added"]
    pins = {f"{e.id}.{n}": (p[0] * scale.x, p[1] * scale.y) for e in layout.elements for n, p in e.pins.items()}
    own = {str(m.get("name")): m for m in project["modes"]}
    diodes = {f"{s}:diode": a["diode"] for s, a in added.items() if a.get("diode")}

    def loops_of(mode):
        loops = mode.get("loops") or []
        loops = [loops] if loops and isinstance(loops[0], str) else loops
        return [["|".join(diodes.get(r.strip(), r.strip()) for r in str(g).split("|")) for g in l] for l in loops]
    ways_wrong, parts_wrong, seen, lit_seen, before = [], [], 0, 0, None
    for panel in trace["panels"]:
        mode, name = panel["mode"], str(panel["mode"].get("name"))
        if not mode.get("commutation"):
            if name not in own:
                parts_wrong.append(f"图上的模态 {name} 不在工程里")
                continue
            if loops_of(own[name]) != [list(l) for l in mode["loops"]]:
                parts_wrong.append(f"{name}：图上的回路和工程里写的不同")
        elif before is not None:
            # a commutation is derived: the current of an inductor goes on the way it went
            turned = opposite(layout, nets, [*before["loops"], *mode["loops"]], kinds=("L",))
            same = set(opposite(layout, nets, before["loops"], kinds=("L",)))
            if set(turned) - same:
                ways_wrong.append(f"{name}：{'、'.join(sorted(set(turned) - same))} 的电流在换流瞬间反向")
        before = mode
        ways = _ways(layout, nets, mode["loops"])
        want = {m.el for m, _ in ways.values()}
        lit_seen += len(want)
        if set(panel["lit"]) != want:
            parts_wrong.append(f"{name}：点亮的器件和回路里写的不同（{'、'.join(sorted(set(panel['lit']) ^ want))}）")
        if not trace["place"] or not panel["shown"]:
            continue
        loops = [mode["loops"][k] for k in panel["shown"]]
        together = _ways(layout, nets, loops)
        covered: dict = {}                     # by loop when every loop has a line of its own
        for line, done in zip(panel["lines"], panel["finished"]):
            here = _ways(layout, nets, [loops[line.loop]]) if panel["by_loop"] else together
            for key, (m, _) in together.items():
                over = _runs_over(line.points, pins[f"{m.el}.{m.pins[0]}"], pins[f"{m.el}.{m.pins[1]}"])
                if not over:
                    continue
                seen += 1
                covered.setdefault(line.loop if panel["by_loop"] else 0, set()).add(key)
                if key not in here or here[key][1] != {over}:
                    ways_wrong.append(f"{name}：{key} 上的箭头方向和回路里的电流方向不同")
            if _backwards(line, done) or _against(done):
                ways_wrong.append(f"{name}：电流路径或箭头画反了")
        stops = set(panel["broken"]) | set(panel["opposed"])
        for k, loop in enumerate(loops):
            has = covered.get(k if panel["by_loop"] else 0, set())
            for group in loop:
                refs = [r.strip().removesuffix(":diode") for r in str(group).split("|")]
                if panel["by_loop"] and has & set(refs):       # a loop of its own runs through one of parallel parts
                    continue
                gone = [r for r in refs if r not in has and r not in stops and r.partition(":")[0] not in stops
                        and not (r in together and together[r][1] == {1, -1})]
                if gone and (not panel["by_loop"] or len(gone) == len(refs)):
                    ways_wrong.append(f"{name}：{'、'.join(gone)} 有电流，图上没有画到路径")
    result.add("导通器件", lit_seen, parts_wrong)
    if trace["place"]:
        result.add("电流路径的方向", seen, list(dict.fromkeys(ways_wrong)))


def simulated(result: Result, project: dict, trace: dict, record, spans: dict[str, list]) -> list[str]:
    """Drawn directions against recorded currents: ``record`` has ``t`` and ``data``, ``spans`` the time of each mode."""
    layout, nets, added = trace["layout"], trace["nets"], trace["added"]
    kinds = {e.id: e.kind for e in layout.elements}
    channels = {}
    for p in (project.get("simulation") or {}).get("probes", []):
        # positive from the first pin to the second, as the netlist writes these parts
        if p.get("kind") == "current" and kinds.get(p.get("element")) in ("L", "C", "D", "R", "I") and p["name"] in record.data:
            channels[p["element"]] = record.data[p["name"]]
    drives = {p["element"]: (p["name"], record.data[p["name"]]) for p in (project.get("simulation") or {}).get("probes", [])
              if p.get("kind") == "drive" and p.get("element") in kinds and p["name"] in record.data}
    if not channels:
        return ["记录里没有电感、电容、二极管、电阻或负载的电流通道，电流方向没有和仿真核对"]
    problems, seen, notes = [], 0, []
    peak = {k: float(np.max(np.abs(v))) for k, v in channels.items()}
    for panel in trace["panels"]:
        name = str(panel["mode"].get("name"))
        if name not in spans:
            if not panel["mode"].get("commutation"):
                notes.append(f"{name} 没有给出时间段，电流方向没有和仿真核对")
            continue
        a, b = spans[name]
        inside = (record.t >= a + .12 * (b - a)) & (record.t <= b - .12 * (b - a))
        if inside.sum() < 3:
            problems.append(f"{name}：记录在 {a:g}～{b:g} s 里采样点不足")
            continue
        loops = panel["mode"]["loops"]
        ways = {m.el: signs for m, signs in _ways(layout, nets, loops).values()}
        # a channel conducts only while its gate is driven; the diode of the switch is written S1:diode
        channel = {r.strip() for loop in loops for g in loop for r in str(g).split("|")}
        for part, (said, values) in drives.items():
            if part in channel:
                seen += 1
                if float(np.mean(values[inside] > .5 * max(float(np.max(values)), 0))) < .9:
                    problems.append(f"{name}：仿真里 {part} 这段时间没有驱动（{said}），图上却是沟道导通；"
                                    f"时间段写错了就改 spans，体二极管导通写 {part}:diode")
        arrows = {m.el for m, _ in _ways(layout, nets, [loops[k] for k in panel["shown"]]).values()} if trace["place"] else set()
        for part, values in channels.items():
            here = values[inside]
            mean = float(np.mean(here))
            if abs(mean) < QUIET * peak[part]:
                continue
            sign = 1 if mean > 0 else -1
            steady = float(np.mean(here * sign > 0)) > .9
            if part not in ways:
                if steady and abs(mean) > 3 * QUIET * peak[part]:
                    problems.append(f"{name}：仿真里 {part} 有电流（平均 {mean:.3g} A），图上没有点亮")
                    seen += 1
                continue
            if ways[part] == {1, -1} or not steady:
                continue
            seen += 1
            if ways[part] != {sign}:
                said = f"{name}：{part} 的电流方向和仿真相反（仿真平均 {mean:.3g} A）"
                # a loop of two parts takes its sense from the pin order of the first one
                said += "；把这条回路倒过来写"
                (problems if part in arrows else notes).append(said if part in arrows else said + "，图上没有给它画箭头，所以没有拦下")
    result.add("电流方向和驱动与仿真记录", seen, problems)
    return notes


# ---- circuit and controller ---------------------------------------------------------------------------------
def _touch(a: list[Point], b: list[Point]) -> bool:
    """Two drawn lines that join: an end of one on the other, or a stretch in common.  A crossing does not join."""
    for p in (a[0], a[-1]):
        if any(_on(p, u, v) for u, v in zip(b, b[1:])):
            return True
    for p in (b[0], b[-1]):
        if any(_on(p, u, v) for u, v in zip(a, a[1:])):
            return True
    for p, q in zip(a, a[1:]):
        for u, v in zip(b, b[1:]):
            inside = [r for r in (p, q) if _on(r, u, v)] + [r for r in (u, v) if _on(r, p, q)]
            if any(math.dist(x, y) > 3 * NEAR for i, x in enumerate(inside) for y in inside[i + 1:]):
                return True
    return False


def _content(dia, without: set[str]) -> tuple:
    """What a controller says, not where and how it is drawn; ``without``: tags whose name stands on the line instead."""
    blocks = [(b.id, b.type, "" if b.id in without else b.text, str(b.reads) if b.reads is not None else None, str(getattr(b, "signs", None))) for b in dia.blocks]
    ends = [(str(l.start) if l.start.block else "", str(l.end) if l.end.block else "") for l in dia.links]
    return blocks, ends


def controller(result: Result, project: dict, trace: dict) -> None:
    """The lines of the page, joined where they touch, against the connections of the control table."""
    from .control.check import _signal_of, check, port_point
    side, reads, signals, gate = trace["side"], trace["reads"], trace["signals"], trace["gate"]
    first = check(project["closed_loop"]["control"], get_profile("ieee-double"))
    dia, now = first.diagram, side.report.diagram
    problems = []
    (blocks, links), (blocks_now, links_now) = _content(dia, side.dropped), _content(now, side.dropped)
    if blocks != blocks_now:
        problems.append("控制图的方块、文字或正负号和控制表不同")
    if links != links_now:
        problems.append("控制图的连线和控制表不同")
    elif not problems:
        gx, gy = trace["control_at"]
        at = {}
        by_id = {b.id: b for b in now.blocks}

        def node(end):
            key = f"{end.block}.{end.port}{end.offset:+g}" if end.offset else f"{end.block}.{end.port}"
            x, y = port_point(by_id[end.block], end.port, end.offset, side.s)
            at[key] = (x * side.s + gx, y * side.s + gy)
            return key
        said = {name for name, sig in signals.items() if sig.named}
        drawn_outputs = {n.partition(":")[2] for n in trace["lines"] if n.startswith("drive:")}
        signal = _signal_of(dia, first.geometry.paths)
        want, tied = _Sets(), []
        outputs, astray = _gate_links(project, dia)
        problems += astray
        missing = set(outputs) - drawn_outputs
        for i, lk in enumerate(now.links):
            own = ("signal", signal[i])
            if lk.start.block:
                probe = reads.get(lk.start.block)
                if lk.start.block not in side.dropped:
                    want.tie(node(lk.start), own)
                if probe in signals and probe not in said:
                    want.tie(("sensor", probe), own)
            if lk.end.block and lk.end.block not in side.dropped:
                want.tie(node(lk.end), own)
        for out, there in outputs.items():
            if out not in missing:
                for i in there:
                    want.tie(("driver", out), ("signal", signal[i]))
        for b in now.blocks:                                 # a net label stands for the port it reads
            if b.reads is not None and b.id not in side.dropped:
                tied.append((b.id, str(b.reads)))
        flat = [(name, points) for name, group in trace["lines"].items() for points in group if not name.startswith("gate:")]
        have = _Sets()
        for i, (_, a) in enumerate(flat):
            have.tie(("line", i), ("line", i))
            for j in range(i):
                if _touch(a, flat[j][1]):
                    have.tie(("line", i), ("line", j))
        meets = lambda p, line: any(_on(p, u, v) for u, v in zip(line, line[1:]))
        for key, p in at.items():
            for i, (_, line) in enumerate(flat):
                if meets(p, line):
                    have.tie(key, ("line", i))
        for name, sig in signals.items():
            if name not in said and sig.sensor:
                for i, (_, line) in enumerate(flat):
                    if meets(sig.sensor, line):
                        have.tie(("sensor", name), ("line", i))
        if gate["box"]:
            b = gate["box"]
            edge = lambda p: b.x0 - NEAR <= p[0] <= b.x1 + NEAR and b.y0 - NEAR <= p[1] <= b.y1 + NEAR
            for i, (name, line) in enumerate(flat):
                if name.startswith("drive:") and edge(line[-1]):
                    have.tie(("driver", name.partition(":")[2]), ("line", i))
        for sets in (want, have):                            # what a name joins is joined in both
            for label, source in tied:
                ports = [k for k in at if k.partition(".")[0] == label] + [k for k in at if k == source]
                for a, b_ in zip(ports, ports[1:]):
                    sets.tie(a, b_)
        clean = lambda sets, skip: {g for g in (frozenset(x for x in g if not (isinstance(x, tuple) and x[0] == skip))
                                                for g in sets.groups()) if len(g) > 1}
        wanted, found = clean(want, "signal"), clean(have, "line")
        speak = lambda g: "、".join(sorted(x if isinstance(x, str) else {"sensor": "测量点 ", "driver": "驱动 "}[x[0]] + x[1] for x in g))
        for g in wanted - found:
            problems.append(f"控制连线没有照控制表接上：{speak(g)}")
        for g in found - wanted:
            problems.append(f"图上连在一起的这些端点在控制表里不是同一个信号：{speak(g)}")
    result.add("控制连线", len(links), problems)


# ---- circuit and controller composed as one picture ------------------------------------------------------------
def composed(result: Result, project: dict, trace: dict) -> None:
    """A freely arranged controller: its blocks, its lines as they stand on the page and its drivers against the control table."""
    from .control.check import _signal_of, check, port_point
    from .joint_sheet import readings
    first = check(project["closed_loop"]["control"], get_profile("ieee-double"))
    dia, side, placed, lines = first.diagram, trace["side"], trace["placed"], trace["lines"]
    reads = {b: n for b, n in readings(project["closed_loop"])[0].items() if b in trace["reads"]}
    outputs = project["closed_loop"].get("outputs") or {}
    fed = {l.start.block for l in dia.links}
    boxes = {b: m for m in trace["merged"] for b in m.blocks}
    signal = _signal_of(dia, first.geometry.paths)
    # a net label drawn as a line: what it feeds hangs on the port it reads
    labels = {b.id: b.reads for b in dia.blocks if b.type == "tag" and b.reads is not None and b.id in trace["gone"] and b.id not in boxes}
    begin = lambda lk: labels.get(lk.start.block, lk.start)
    of = {}
    for i, lk in enumerate(dia.links):
        if lk.start.block and lk.start.block not in labels:
            of.setdefault(str(lk.start), signal[i])
    same = {signal[i]: of.setdefault(str(labels[lk.start.block]), signal[i]) for i, lk in enumerate(dia.links) if lk.start.block in labels}
    signal = [same.get(k, k) for k in signal]
    origin = {signal[i]: begin(lk).block for i, lk in enumerate(dia.links) if lk.start.block}
    # both ends in one merged box: a branch starts where its signal starts, a line with an open end goes nowhere
    within = lambda i, lk: origin.get(signal[i]) in boxes and (lk.end.block is None or boxes.get(lk.end.block) is boxes[origin[signal[i]]])
    problems, count = [], 0
    # -- blocks: each one stands, says the same and has the same signs on the sides it was turned to
    now = {b.id: b for b in side.report.diagram.blocks}
    for b in dia.blocks:
        count += 1
        d = now.get(b.id)
        if d is None:
            if b.id not in boxes and b.id not in reads and b.id not in labels and not (b.type == "tag" and b.id not in fed and b.id in trace["gone"]):
                problems.append(f"控制方块 {b.id} 没有画")
            continue
        turn = lambda k: placed[b.id].faces.get(k, k)
        words = b.text if placed[b.id].text is None else placed[b.id].text      # the caller's own words are told in the notes
        if (b.type, words) != (d.type, d.text) or b.type != "compare" and {turn(k): v for k, v in b.signs.items()} != d.signs \
                or len(b.port_labels) != len(d.port_labels):
            problems.append(f"控制方块 {b.id} 的类型、文字或正负号和控制表不同")
    if extra := set(now) - {b.id for b in dia.blocks} | set(now) & set(boxes):
        problems.append(f"多画了控制方块 {'、'.join(sorted(extra))}")
    result.add("控制方块", count, problems)
    # -- where every port is: on the side of the block it was turned to, in the same order as in the table
    problems, at = [], {}
    bodies = side.report.geometry.bodies
    rows: dict[tuple, list] = {}
    for wire in trace["controller_wires"]:
        for p in [wire.source, *wire.sinks]:
            if p is not None and p.block in boxes:           # on the edge of the box that stands for it
                b = boxes[p.block].box
                at |= {key: p.at for key in [p.key, *p.also]}
                if not _on_edge(p.at, b):
                    problems.append(f"{p.key} 没有接到合并框的边上")
                continue
            if p is None or p.block not in now:
                continue
            at[p.key] = p.at
            m = re.fullmatch(r".*\.([ewns])([+-][\d.]+)?", p.key)
            if not m:
                continue
            moved = placed[p.block].ports.get((m[1], round(float(m[2] or 0), 4)))     # one port of a side, put elsewhere
            face, b = moved[0] if moved else placed[p.block].faces.get(m[1], m[1]), bodies[p.block]
            k = 0 if face in "ns" else 1
            edge = {"e": b.x1, "w": b.x0, "n": b.y1, "s": b.y0}[face]
            along = (b.x0, b.x1) if k == 0 else (b.y0, b.y1)
            # a slanted or round body has its port inside the box around it
            if abs(p.at[1 - k] - edge) > .3 * ((b.y1 - b.y0) if k == 0 else (b.x1 - b.x0)) or not along[0] - NEAR <= p.at[k] <= along[1] + NEAR:
                problems.append(f"{p.key} 的接线点不在方块的那一边上")
            if not moved:
                rows.setdefault((p.block, m[1]), []).append((float(m[2] or 0), p.at[k]))
    for (block, face), row in rows.items():
        row = sorted(set(row))
        steps = {q[1] > r[1] for r, q in zip(row, row[1:]) if q[0] > r[0]}
        if len(steps) > 1 or any(abs(q[1] - r[1]) < .05 for r, q in zip(row, row[1:]) if q[0] > r[0]):
            problems.append(f"{block} 同一边上几个接线点的次序乱了")
    for b in dia.blocks:                                 # a comparator's plus and minus stand at the inputs that have them
        if b.type == "compare" and b.id in now:
            told = [(port_point(now[b.id], k[0], float(k[1:] or 0), 1.0), v) for k, v in now[b.id].signs.items()]
            if len(told) != len(b.signs) or any(f"{b.id}.{k}" in at and not any(v == w and math.dist(p, at[f"{b.id}.{k}"]) < NEAR for p, w in told)
                                                for k, v in b.signs.items()):
                problems.append(f"{b.id} 的正负号没有写在对应的输入旁边")
    port = lambda key: (key[0], round(float(key[1:] or 0), 4))
    ends = {(key.rpartition(".")[0], port(m[0])): p for key, p in at.items() if (m := re.search(r"(?<=\.)[ewns](?:[+-][\d.]+)?$", key))}
    for b in dia.blocks:                                 # what a port is called (S and R of a latch) stands at that very port
        for k, v in b.port_labels.items() if b.id in now else ():
            moved, end = placed[b.id].ports.get(port(k)), ends.get((b.id, port(k)))
            face = moved[0] if moved else placed[b.id].faces.get(k[0], k[0])
            if not any(n[0] == face and w == v and (end is None or math.dist(port_point(now[b.id], *port(n), 1.0), end) < NEAR)
                       for n, w in now[b.id].port_labels.items()):
                problems.append(f"{b.id} 的端口名 {v} 没有写在它自己的端口旁边")
    for b in dia.blocks:                                 # two sides of a block never fall on one
        used = {m[1] for key in at if key.rpartition(".")[0] == b.id and (m := re.fullmatch(r".*\.([ewns])(?:[+-][\d.]+)?", key))}
        spots = [at[key] for key in at if key.rpartition(".")[0] == b.id or re.fullmatch(re.escape(b.id) + r"\.[ewns][+-][\d.]+", key)] if b.id in now else []
        if any(math.dist(p, q) < .1 for i, p in enumerate(spots) for q in spots[:i]) and placed[b.id].ports:
            problems.append(f"{b.id} 有两个接线点挪到了一起")
        if b.id in now and len({placed[b.id].faces.get(k, k) for k in used}) < len(used):
            problems.append(f"{b.id} 有两边的接线被转到了同一边")
    # -- connections: what hangs together on the page against the signals of the table
    want = _Sets()
    starts, astray = _gate_links(project, dia)
    problems += astray
    drives = {i: out for out, there in starts.items() for i in there}
    leaves = {signal[i] for i, lk in enumerate(dia.links) if not within(i, lk) or i in drives}         # out of the box, to another block or to a gate driver
    for i, lk in enumerate(dia.links):
        own = ("signal", signal[i])
        if lk.start.block and (signal[i] in leaves or begin(lk).block not in boxes):
            want.tie(("sensor", reads[begin(lk).block]) if begin(lk).block in reads else str(begin(lk)), own)
        if lk.end.block and (lk.end.block in now or lk.end.block in boxes and not within(i, lk)):
            want.tie(str(lk.end), own)
        if i in drives:
            want.tie(("driver", drives[i]), own)
    for trip in trace["trips"]:                          # a protection's latch and the driver box it blocks
        where = trace["drivers"][trip["driver"]]
        want.tie(("trip", trip["key"]), ("line-of", trip["key"]))
        want.tie(("line-of", trip["key"]), ("box", trip["from"]) if trip["from"] not in now else ("signal", next(signal[i] for i, lk in enumerate(dia.links) if lk.start.block == trip["from"])))
        declared = project["closed_loop"].get("protection") or []
        for latch in trip["latches"]:
            mine = [p for p in ([declared] if isinstance(declared, dict) else declared) if latch == (p.get("name", "p") if not isinstance(declared, dict) else "p") + "latch"]
            if len(mine) != 1 or not set(mine[0].get("outputs") or []) <= set(where["inputs"]) or not (latch == trip["from"] or boxes.get(latch) and boxes[latch].name == trip["from"]):
                problems.append(f"{latch} 关断的不是这个驱动框的输出")
    flat = [points for name, group in lines.items() for points in group if not name.startswith("gate:")]
    have = _Sets()
    for i, a in enumerate(flat):
        have.tie(("line", i), ("line", i))
        for j in range(i):
            if _touch(a, flat[j]):
                have.tie(("line", i), ("line", j))
    meets = lambda p, line: any(_on(p, u, v) for u, v in zip(line, line[1:]))
    for key, p in at.items():
        for i, line in enumerate(flat):
            if meets(p, line):
                have.tie(key, ("line", i))
    for name, sig in trace["signals"].items():
        for i, line in enumerate(flat):
            if sig.sensor and meets(sig.sensor, line):
                have.tie(("sensor", name), ("line", i))
    for trip in trace["trips"]:
        wire = next(w for w in trace["controller_wires"] if any(p.key == trip["key"] for p in w.sinks))
        end = next(p.at for p in wire.sinks if p.key == trip["key"])
        if not _on_edge(end, trace["drivers"][trip["driver"]]["box"]):
            problems.append("保护的线没有画到驱动框边上")
        for i, line in enumerate(flat):
            if meets(end, line):
                have.tie(("trip", trip["key"]), ("line", i))
            if trip["from"] not in now and wire.source.block == trip["from"] and meets(wire.source.at, line) \
                    and _on_edge(wire.source.at, next(m.box for m in trace["merged"] if m.name == trip["from"])):
                have.tie(("box", trip["from"]), ("line", i))
    for d in trace["drivers"]:
        b = d["box"]
        for out, (p, _) in d["inputs"].items():
            if not (b.x0 - NEAR <= p[0] <= b.x1 + NEAR and b.y0 - NEAR <= p[1] <= b.y1 + NEAR):
                problems.append(f"{out} 没有画到驱动框边上")
            for i, line in enumerate(flat):
                if meets(p, line):
                    have.tie(("driver", out), ("line", i))
    clean = lambda sets, skip: {g for g in (frozenset(x for x in g if not (isinstance(x, tuple) and x[0] in skip)) for g in sets.groups()) if len(g) > 1}
    wanted, found = clean(want, ("signal", "line-of")), clean(have, ("line",))
    speak = lambda g: "、".join(sorted(x if isinstance(x, str) else {"sensor": "测量点 ", "driver": "驱动 ", "trip": "保护关断 ", "box": "合并框 "}[x[0]] + x[1] for x in g))
    problems += [f"控制连线没有照控制表接上：{speak(g)}" for g in wanted - found]
    problems += [f"图上连在一起的这些端点在控制表里不是同一个信号：{speak(g)}" for g in found - wanted]
    result.add("控制连线", len(dia.links), problems)


def _on_edge(p: Point, b) -> bool:
    return (min(abs(p[0] - b.x0), abs(p[0] - b.x1)) <= NEAR and b.y0 - NEAR <= p[1] <= b.y1 + NEAR
            or min(abs(p[1] - b.y0), abs(p[1] - b.y1)) <= NEAR and b.x0 - NEAR <= p[0] <= b.x1 + NEAR)


def _output_of(out: str, link, dia, control: dict) -> bool:
    """Is this link the signal an output name of ``closed_loop.outputs`` stands for?"""
    from .control.functions import parse
    from .control_side import _signal_name
    return _signal_name(link, parse(control.get("functions"), dia)[0]) == out


def _gate_links(project: dict, dia) -> tuple[dict[str, list[int]], list[str]]:
    """({output: the links whose signal runs to its gates}, problems), read from the control table.

    The output's own signal, except with peak current mode and hysteresis control: there it is the current command.
    The links are then followed, and the gates belong to the line that ends free with the names of these switches.
    The drawing takes that block by its name in the chain; this way round finds it by what the diagram connects."""
    from .protection_chain import _switch_names, switch_text
    loop, labels = project["closed_loop"], {e.get("id"): e.get("label") for e in project.get("elements") or []}
    out, problems = {}, []
    for name, cfg in (loop.get("outputs") or {}).items():
        own = [i for i, lk in enumerate(dia.links) if lk.start.block and _output_of(name, lk, dia, loop["control"])]
        if own and cfg.get("modulation") in ("peak_current", "hysteresis"):
            seen, ahead = set(), {dia.links[i].start.block for i in own}
            while ahead:
                seen |= ahead
                ahead = {lk.end.block for lk in dia.links if lk.start.block in ahead and lk.end.block} - seen
            switches = [*cfg.get("switches", []), *cfg.get("complement", [])]
            free = [i for i, lk in enumerate(dia.links) if lk.start.block in seen and lk.end.block is None]
            own = [i for i in free if _switch_names(dia.links[i].label or "") == _switch_names(switch_text(switches, labels))] or free
            if len({dia.links[i].start.block for i in own}) != 1:
                problems.append(f"控制图上看不出 {name}（{'、'.join(switches)}）的驱动从哪个方块引出")
                continue
        if own:
            out[name] = own
    return out, problems


def driven(result: Result, project: dict, trace: dict) -> None:
    """Every driver box: the switches its arrows name and reach against those of the outputs that enter it."""
    layout, scale, (cx, cy) = trace["layout"], trace["scale"], trace["circuit_at"]
    outputs, wrong, seen = project["closed_loop"].get("outputs") or {}, [], 0
    ends = {n: f.extra["gate_anchor"] for n, f in trace["footprints"].items() if "gate_anchor" in f.extra}
    of = lambda out: [t for t in [*outputs[out].get("switches", []), *outputs[out].get("complement", [])] if t in ends]
    plain = lambda text: re.sub(r"\\(?:mathrm|text|rm)\b|[\s{}$]", "", text)
    entered = [out for d in trace["drivers"] for out in d["inputs"]]
    for out in outputs:
        if of(out) and entered.count(out) != 1:
            wrong.append(f"{out} 没有画到驱动框，或者画了不止一次")
    for i, d in enumerate(trace["drivers"]):
        b, targets = d["box"], sorted({t for out in d["inputs"] for t in of(out)})
        seen += len(targets)
        arrows = []
        for k, g in enumerate(d["gates"]):
            line = (trace["lines"].get(f"gate:{i}.{k}") or [[]])[0]
            if len(line) != 2:
                wrong.append(f"第 {i + 1} 个驱动框的第 {k + 1} 个箭头没有画")
                continue
            (x0, y0), (x1, y1) = line
            h = g["home"]
            leaves = min(abs(x0 - b.x0), abs(x0 - b.x1)) <= NEAR and b.y0 <= y0 <= b.y1 or min(abs(y0 - b.y0), abs(y0 - b.y1)) <= NEAR and b.x0 <= x0 <= b.x1
            enters = min(abs(x1 - h.x0), abs(x1 - h.x1)) <= NEAR and h.y0 <= y1 <= h.y1 or min(abs(y1 - h.y0), abs(y1 - h.y1)) <= NEAR and h.x0 <= x1 <= h.x1
            held = all(h.x0 <= ends[t][0] + cx <= h.x1 and h.y0 <= ends[t][1] + cy <= h.y1 for t in g["switches"])
            if not (leaves and enters and held):
                wrong.append(f"驱动 {'、'.join(g['switches'])} 的箭头没有从驱动框画到它们所在的框")
            # an arrow right under the leg of other switches says it drives those
            j = 0 if abs(x1 - x0) <= NEAR else 1
            faced = {t for t in ends for p in layout.element(t).pins.values() if h.x0 <= p[0] * scale.x + cx <= h.x1 and h.y0 <= p[1] * scale.y + cy <= h.y1
                     and abs((p[0] * scale.x + cx, p[1] * scale.y + cy)[j] - (x1, y1)[j]) < .1}
            if faced and not faced & set(g["switches"]):
                wrong.append(f"驱动 {'、'.join(g['switches'])} 的箭头正对着 {'、'.join(sorted(faced))}，看图的人会认错开关：把箭头挪到自己的开关下面")
            told = {t for t in ends if re.search(re.escape(plain(layout.element(t).label or t)) + r"(?![A-Za-z0-9])", plain(g["text"]))}
            same = {t for t in ends for u in g["switches"] if (layout.element(t).label or t) == (layout.element(u).label or u)}
            if not set(g["switches"]) <= told or told - same:
                wrong.append(f"驱动 {'、'.join(g['switches'])} 的箭头旁边写的是 {g['text']}")
            arrows.append(((x0, y0), set(g["switches"]),
                           {t for t in ends if h.x0 <= ends[t][0] + cx <= h.x1 and h.y0 <= ends[t][1] + cy <= h.y1}))
        if sorted(t for _, a, _ in arrows for t in a) != targets:
            wrong.append(f"第 {i + 1} 个驱动框的箭头指到的开关和 closed_loop.outputs 不同")
        # An arrow is a part of one output, or of several outputs all they drive in the box it enters.  Halves of
        # two outputs under one arrow (S1 with S4, S3 with S2) would show a leg that no output drives.
        drives = {out: set(of(out)) for out in d["inputs"]}
        for _, mine, inside in arrows:
            touched = [out for out, theirs in drives.items() if theirs & mine]
            if len(touched) > 1 and (half := [out for out in touched if not drives[out] & inside <= mine]):
                wrong.append(f"驱动 {'、'.join(sorted(mine))} 的箭头把几路输出的开关拆开拼在一起：" + "；".join(
                    f"{out} 驱动的是 {'、'.join(of(out))}" for out in half) + "。一个箭头只写一路输出的开关，或者几路输出各自的全部")
        # Several outputs in one box with arrows of their own: read across the box, they stand in one order.
        own = {out: [q for q, a, _ in arrows if a <= drives[out]] for out in drives}
        own = {out: ends_of for out, ends_of in own.items() if ends_of and drives[out] == {t for q, a, _ in arrows if a <= drives[out] for t in a}}
        for j in (0, 1):
            level = lambda points: len({round(p[1 - j], 2) for p in points}) == 1
            if len(own) > 1 and level([d["inputs"][o][0] for o in own]) and level([q for qs in own.values() for q in qs]) and any(
                    d["inputs"][a][0][j] < d["inputs"][b][0][j] - 1e-6 and min(q[j] for q in own[a]) > max(q[j] for q in own[b]) for a in own for b in own):
                wrong.append(f"第 {i + 1} 个驱动框的输入从左到右（从上到下）是 {'、'.join(o for o, _ in sorted(d['inputs'].items(), key=lambda e: e[1][0][j]))}，"
                             "箭头的次序和它相反，看图的人会对错开关：调换输入的位置，或者分成两个驱动框")
                break
    result.add("驱动对象", seen, wrong)


def _reach(start: Point, lines: list[list[Point]], stop: Point) -> list[list[Point]]:
    """The wires that hang together with a point when they are cut at another one."""
    cut = []
    for line in lines:
        for p, q in zip(line, line[1:]):
            if _on(stop, p, q):
                for far in (p, q):
                    d = math.dist(stop, far)
                    if d > 3 * NEAR:
                        cut.append([far, tuple(s + (e - s) * 3 * NEAR / d for s, e in zip(stop, far))])
            else:
                cut.append([p, q])
    seen = [i for i, l in enumerate(cut) if any(_on(start, u, v) for u, v in zip(l, l[1:]))]
    todo = list(seen)
    while todo:
        a = cut[todo.pop()]
        for i, l in enumerate(cut):
            if i not in seen and _touch(a, l):
                seen.append(i)
                todo.append(i)
    return [cut[i] for i in seen]


def names(result: Result, trace: dict) -> None:
    """A quantity without a line: the circuit and the controller say one name, it stands at its own measuring point,
    and nothing else in the controller is called so."""
    plain = lambda text: re.sub(r"\\(?:mathrm|text|rm|mathit)\b|[\s{}$]", "", text or "")
    side, reads, signals = trace["side"], trace["reads"], trace["signals"]
    tags = {b.id: plain(b.text) for b in side.report.diagram.blocks if b.type == "tag" and b.id not in side.dropped}
    problems, seen = [], 0
    for name, sig in signals.items():
        if not sig.named:
            continue
        seen += 1
        own, text = [b for b, probe in reads.items() if probe == name], plain(sig.text)
        if not text or any(tags.get(b) != text for b in own):
            problems.append(f"{name} 在主电路上写作 {sig.text}，控制图里的名称不同")
        if any(t == text for b, t in tags.items() if b not in own) or any(plain(o.text) == text for n, o in signals.items() if n != name):
            problems.append(f"{sig.text} 在图上指两个不同的量")
        if sig.name_at is None:
            problems.append(f"{name} 在主电路上没有写名称")
        elif sig.sensor and not sig.printed and min((n for n, o in signals.items() if o.sensor), key=lambda n: math.dist(signals[n].sensor, sig.name_at)) != name:
            problems.append(f"{sig.text} 写在了别的测量点旁边")
    result.add("两端的名称", seen, problems)


def sensors(result: Result, project: dict, trace: dict) -> None:
    """Every measured quantity is taken where the project's probe sits, every drive line ends at its own gate."""
    layout, nets, scale, (cx, cy) = trace["layout"], trace["nets"], trace["scale"], trace["circuit_at"]
    pins = {f"{e.id}.{n}": (p[0] * scale.x + cx, p[1] * scale.y + cy) for e in layout.elements for n, p in e.pins.items()}
    probes = {p.get("name"): p for p in (project.get("simulation") or {}).get("probes", []) if isinstance(p, dict)}
    wires, far = trace["wires"], (1e6, 1e6)
    lies = lambda p, lines: any(_on(p, u, v) for l in lines for u, v in zip(l, l[1:]))

    def on_lead(point, pin):
        """On the part's own lead at this pin: nearer to it than to the middle of the part."""
        part = [p for k, p in pins.items() if k.partition(".")[0] == pin.partition(".")[0] and k != pin]
        return any(_on(point, pins[pin], q) and math.dist(point, pins[pin]) < .45 * math.dist(pins[pin], q) for q in part)
    problems, seen = [], 0
    for name, sig in trace["signals"].items():
        if sig.sensor is None:
            problems.append(f"{name} 在主电路上没有标出测量点")
            continue
        seen += 1
        probe = probes[name]
        phase = probe["quantity"][1] if probe.get("kind") == "motor" and probe.get("quantity") in ("ia", "ib", "ic") else None
        if probe.get("kind") == "motor" and not phase:        # speed or angle: on the circle of the machine
            b = trace["footprints"][probe["element"]].bodies[0]
            middle = ((b.x0 + b.x1) / 2 + cx, (b.y0 + b.y1) / 2 + cy)
            if sig.kind != "motion" or abs(math.dist(sig.sensor, middle) - (b.x1 - b.x0) / 2) > NEAR:
                problems.append(f"{name} 没有从 {probe['element']} 引出")
            continue
        if sig.kind == "voltage":
            pin = probe["positive"]
            if not lies(sig.sensor, _reach(pins[pin], wires, far)) and not on_lead(sig.sensor, pin):
                problems.append(f"{name} 的测量点不在 {pin} 所在的节点上")
            continue
        part, good = probe["element"], False
        # where three branches meet, a ring does not say whose current it is
        ways = {round(math.degrees(math.atan2(v[1] - sig.sensor[1], v[0] - sig.sensor[0]))) % 360 for l in wires for a, b in zip(l, l[1:])
                if _on(sig.sensor, a, b) for v in (a, b) if math.dist(v, sig.sensor) > NEAR}
        if len(ways) + sum(math.dist(p, sig.sensor) < NEAR for p in pins.values()) > 2:
            problems.append(f"{name} 的测量点压在几条支路的交点上，看不出量的是哪一条")
            continue
        for pin in (k for k in pins if k.partition(".")[0] == part and (phase is None or k == f"{part}.{phase}")):
            if on_lead(sig.sensor, pin):
                good = True
            elif lies(sig.sensor, _reach(pins[pin], wires, far)):
                left = _reach(pins[pin], wires, sig.sensor)
                good = good or not any(lies(pins[k], left) for k, n in nets.items() if n == nets[pin] and k != pin)
        if not good:
            problems.append(f"{name} 的测量点不在 {part} 自己的支路上")
    result.add("测量点位置", seen, problems)
    if "drivers" in trace:
        driven(result, project, trace)
        return
    if any(sig.named for sig in trace["signals"].values()):
        names(result, trace)
    # -- drives
    outputs = (project["closed_loop"].get("outputs") or {})
    wrong, seen = [], 0
    gate = trace["gate"]
    ends = {n: f.extra["gate_anchor"] for n, f in trace["footprints"].items() if "gate_anchor" in f.extra}
    targets = {t for net in trace["side"].nets if net.output
               for t in [*outputs[net.output].get("switches", []), *outputs[net.output].get("complement", [])] if t in ends}
    for net in trace["side"].nets:
        if net.output and f"drive:{net.output}" not in trace["lines"]:
            wrong.append(f"{net.output} 没有画到驱动框")
    if gate.get("shown") == "lines":
        for t in sorted(targets):
            line = trace["lines"].get(f"gate:{t}")
            seen += 1
            if not line or math.dist(line[0][-1], (ends[t][0] + cx, ends[t][1] + cy)) > 3 * NEAR:
                wrong.append(f"{t} 的驱动线没有接到它的门极")
        flat = [line for n, group in trace["lines"].items() if n.startswith("gate:") for line in group]
        if any(_touch(a, b) for i, a in enumerate(flat) for b in flat[:i]):
            wrong.append("两条驱动线连在了一起")
    elif gate.get("shown") == "rows":                        # every output's own row behind the driver
        plain = lambda text: re.sub(r"\\(?:mathrm|text|rm)\b|[\s{}$]", "", text)
        for net in trace["side"].nets:
            if not net.output:
                continue
            mine = [t for t in [*outputs[net.output].get("switches", []), *outputs[net.output].get("complement", [])] if t in ends]
            seen += len(mine)
            b, arrives, leaves = gate["box"], trace["lines"].get(f"drive:{net.output}"), trace["lines"].get(f"gate:{net.output}")
            y = arrives[-1][-1][1] if arrives else math.nan
            if not leaves or abs(leaves[0][0][1] - y) > NEAR or abs(leaves[0][0][0] - b.x1) > NEAR or not b.y0 <= y <= b.y1:
                wrong.append(f"{net.output} 在驱动框两侧没有对上同一行")
                continue
            tip = leaves[0][-1]
            row = plain(" ".join(text for text, at, _ in gate["labels"] if abs(at[1] - tip[1]) < NEAR and 0 <= at[0] - tip[0] < .2))
            if {t for t in targets if re.search(re.escape(plain(layout.element(t).label or t)) + r"(?![A-Za-z0-9])", row)} != set(mine):
                wrong.append(f"{net.output} 那一行写的开关和工程不同")
    elif targets:
        seen = len(targets)
        said = " ".join(text for text, *_ in gate["labels"])
        lines, b = trace["lines"].get("gate:all") or [], gate["box"]
        starts = [l[0] for l in lines if b.y0 <= l[0][1] <= b.y1 and min(abs(l[0][0] - b.x0), abs(l[0][0] - b.x1)) <= NEAR]
        if not starts or not all((layout.element(t).label or t).strip() in said for t in targets):
            wrong.append("驱动框旁边没有写全它驱动的开关")
    result.add("驱动对象", seen, wrong)


# ---- waveforms ---------------------------------------------------------------------------------------------
def curves(result: Result, trace: dict) -> None:
    """Each drawn curve, read back from its rounded points, against every recorded sample."""
    worst, problems, seen = 0.0, [], 0
    for c in trace["curves"]:
        back = np.interp(c["x"], c["points"][0], c["points"][1])
        off = float(np.max(np.abs(back - c["y"])))
        worst = max(worst, off)
        seen += len(c["y"])
        if off > .03:
            problems.append(f"{c['panel']}：{c['signal']} 画出的曲线偏离记录 {off * 10:.2f} mm")
    result.add("曲线与仿真记录", seen, problems, f"最大偏差 {worst * 10:.2f} mm")


__all__ = ["Result", "composed", "controller", "curves", "driven", "modes", "sensors", "simulated", "wiring"]
