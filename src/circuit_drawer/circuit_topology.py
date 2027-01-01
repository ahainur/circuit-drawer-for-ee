"""Which of the quick-sizing topologies the actual wiring is. Anything else is listed, never guessed.

Only the netlist, the element kinds and how each switch is driven are read; names, labels and
template names are not. A stage is a commutation cell: an inductor between the midpoint of a
half-bridge leg (one device to each rail) and a DC rail, or between two such legs. Recognised:

1. Buck: the active device on the input-rail side of the leg, a diode or second switch to the return.
2. Boost: the active device to the return, a diode or second switch to the output rail.
3. Four-switch buck-boost: the inductor between two legs of two switches each.
4. Boost PFC: a boost fed from the positive rail of a four-diode bridge on an AC source.
5. Totem-pole PFC: the inductor from one AC terminal to a switching leg whose bus also carries
   the leg on the other AC terminal.
6. Three-phase inverter with an LC filter: three switching legs on one bus, an inductor each to
   three distinct outputs that are not DC rails.

Coupled capacitors (SEPIC, Cuk, Zeta), transformers (flyback, forward, DAB, LLC), thyristors,
inverting or two-switch buck-boost, several phases or modules on one pair of rails, and any
switching device or inductor outside those cells leave the circuit "not covered", with the
parts and the reason. The formulas in sizing.py are then not used on it.

Trace the source outside the PWM cells. A bypass that can only be reached through one port cannot
make the opposite port an independent supply. Check the direction of cascaded diode stages across
their shared rails: a stage whose output sits on a rail another stage feeds is wired backwards when
its input side only draws power (the bench load, the input of another one-way stage) and nothing
there can supply it. With a source or the storage bank on its input side it is a second feed of that
rail (a backup supply, two inputs), not a reversed stage. Storage sizing needs one capacitor across
one DC port and its return: a DC way from each pin (a series resistance of any value on either side,
a contactor) with no other capacitor in series or across a part of that way (a cell of a stack).
"""
from __future__ import annotations

import hashlib
import heapq
import json
import math
from collections import defaultdict

from . import pv_model, spice

# A series resistor no larger than this is a current shunt, an ESR or a wire: its two
# ends are one node for the topology (a 10 mΩ sense resistor under a low-side switch).
SHUNT_OHM = 0.1
# Which side of a stage a source drives is told by the series resistance on the way there: a side
# behind this many times more resistance than the nearest one (a bleed resistor across the stage, a
# precharge resistor around it) is reached, but not driven.
FAR_RATIO = 100.0
# A switch left outside every leg that pulses no faster than this is a timed event (a load step or a
# plug), not a converter switch: converters commutate at kHz. Listed as a note.
EVENT_HZ = 10.0
# (top, bottom) pins: a device conducts forward from top to bottom (a diode: cathode is top).
# At a leg midpoint the high-side device has its bottom there, the low-side its top.
TERMINALS = {"nmos": ("d", "s"), "igbt": ("c", "e"), "pmos": ("s", "d"), "D": ("b", "a")}
NAMES = {"buck": "Buck", "boost": "Boost", "buck_boost": "四开关升降压", "boost_pfc": "Boost PFC",
         "totem_pole_pfc": "图腾柱 PFC", "inverter3": "三相逆变 LC 滤波"}
NOT_COVERED = "暂不支持该拓扑，请由模型给出计算，再用工具核算接线、应力和仿真"


def _digest(value) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def identity(table: dict, profile: str | None = None) -> dict:
    """The electrical identity a stored result is checked with (result_validity.physical): pins and
    wiring, switch delays, every probe definition, what the bench parts are used for, the controller,
    its feedback bindings, drives and protection settings. {} when the table cannot be read."""
    from .result_validity import physical
    try:
        return physical(table, profile or "ieee-single")
    except Exception:   # an unreadable table has no identity: it then matches nothing but itself
        return {}


def fingerprint(table: dict, profile: str | None = None) -> str:
    """The electrical circuit only: parts, wiring, design values, bench roles, switch drives and the
    identity stored results are checked with (identity). Positions, labels and colours are left
    out, so a redrawn copy keeps its fingerprint; a changed delay, probe, feedback binding or
    protection setting does not."""
    from .design_flow import fingerprint as design_values
    loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
    parts = sorted((str(e.get("id")), str(e.get("kind"))) for e in table.get("elements") or []
                   if isinstance(e, dict))
    bench = {k: v for k, v in (table.get("bench") or {}).items() if k != "note"} \
        if isinstance(table.get("bench"), dict) else {}
    outputs = {name: {k: v for k, v in out.items() if k not in ("model", "note")} if isinstance(out, dict) else out
               for name, out in (loop.get("outputs") or {}).items()}
    sim = table.get("simulation") if isinstance(table.get("simulation"), dict) else {}
    try:
        values = design_values(table)
    except (TypeError, ValueError, AttributeError, KeyError):
        values = sim.get("components")
    return _digest({"parts": parts, "netlist": table.get("netlist"), "ground": sim.get("ground"),
                    "values": values, "bench": bench, "outputs": outputs,
                    "modules": table.get("modules"), "model_mapping": table.get("model_mapping"),
                    "identity": identity(table, profile)})


def with_control(table: dict, base_dir=None) -> dict:
    """A copy with a linked controller file read in, so the fingerprint of a candidate, of a run's
    snapshot and of the sizing page agree whether the controller is linked or inline."""
    from .closed_loop import ClosedLoopError, _table
    loop = table.get("closed_loop")
    if isinstance(loop, dict) and isinstance(loop.get("control"), str) and base_dir is not None:
        table = {**table, "closed_loop": dict(loop)}
        try:
            table["closed_loop"]["control"] = _table(loop["control"], base_dir)
        except ClosedLoopError:
            pass
    return table


class _Nodes:
    """Union-find over net names; current shunts join their two ends."""

    def __init__(self):
        self.parent = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def join(self, a, b):
        a, b = self.find(a), self.find(b)
        if a != b:
            self.parent[max(a, b)] = min(a, b)


def _value(cfg, key="value"):
    try:
        return spice.number(cfg.get(key), key)
    except (spice.SpiceError, TypeError, AttributeError):
        return None


def _refs(items):
    return "、".join(sorted(items))


class _Circuit:
    def __init__(self, table):
        from .design_flow import bench_parts
        self.table = table
        self.nets = table.get("netlist") or {}
        sim = table.get("simulation") if isinstance(table.get("simulation"), dict) else {}
        self.comp = sim.get("components") or {}
        self.kinds = {e["id"]: e["kind"] for e in table.get("elements") or [] if isinstance(e, dict) and "id" in e}
        self.bench = table.get("bench") if isinstance(table.get("bench"), dict) else {}
        self.bench_parts = bench_parts(table)
        self.nodes = _Nodes()
        self.filters = set()   # inductors found to be plain series filters
        for ref, kind in self.kinds.items():
            if kind == "R" and ref not in self.bench_parts:
                r = _value(self.comp.get(ref) or {})
                a, b = self.raw(ref, "a"), self.raw(ref, "b")
                if r is not None and r <= SHUNT_OHM and None not in (a, b):
                    self.nodes.join(a, b)
        ground = sim.get("ground")
        self.ground = self.node(*ground.split(".", 1)) if isinstance(ground, str) and "." in ground else None
        loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
        self.driven = {}
        for out in (loop.get("outputs") or {}).values():
            if isinstance(out, dict):
                for ref in (out.get("switches") or []) + (out.get("complement") or []):
                    self.driven[ref] = out.get("modulation", "pwm")

    def raw(self, ref, pin):
        return self.nets.get(f"{ref}.{pin}")

    def node(self, ref, pin):
        net = self.raw(ref, pin)
        return None if net is None else self.nodes.find(net)

    def ends(self, ref, pins=("a", "b")):
        return tuple(self.node(ref, p) for p in pins)

    def switching(self, ref):
        """A switch that commutates at the PWM rate (not an enable, a contactor or a bench part)."""
        kind = self.kinds[ref]
        if kind == "D":
            return True
        if kind not in TERMINALS or ref in self.bench_parts:
            return False
        if ref in self.driven:
            return self.driven[ref] != "gate"
        try:
            return spice.switch_state(self.comp.get(ref) or {}, ref) is None
        except (spice.SpiceError, TypeError, ValueError):
            return False

    def event(self, ref):
        """An open-loop pulse slower than EVENT_HZ: a timed load step or plug, not a commutation."""
        if ref in self.driven or self.kinds[ref] == "D":
            return False
        try:
            hz = spice.number((self.comp.get(ref) or {}).get("frequency"), f"{ref}.frequency")
        except (spice.SpiceError, TypeError, ValueError):
            return False
        return 0 < hz <= EVENT_HZ


def _cells(c):
    """{node: [(ref, top, bottom)]} of the commutating devices, grouped as parallel positions."""
    devices = []
    for ref, kind in c.kinds.items():
        if kind in TERMINALS and c.switching(ref):
            top, bottom = c.ends(ref, TERMINALS[kind])
            if None not in (top, bottom) and top != bottom:
                devices.append((ref, top, bottom))
    return devices


def _legs(c, devices):
    """{midpoint: leg} where exactly one device position goes up to P and one down to N."""
    positions = defaultdict(list)
    for ref, top, bottom in devices:
        positions[(top, bottom)].append(ref)
    high, low = defaultdict(list), defaultdict(list)
    for (top, bottom), refs in positions.items():
        high[bottom].append((top, refs))
        low[top].append((bottom, refs))
    legs = {}
    for m in set(high) & set(low):
        if len(high[m]) != 1 or len(low[m]) != 1:
            continue
        (p, hi), = high[m]
        (n, lo), = low[m]
        if p == n or m in (p, n):
            continue
        legs[m] = {"mid": m, "p": p, "n": n, "high": sorted(hi), "low": sorted(lo),
                   "high_pwm": all(c.kinds[r] != "D" for r in hi), "low_pwm": all(c.kinds[r] != "D" for r in lo)}
    return legs


def _reach(c, start, skip):
    """Nodes joined to start through resistors, enables/contactors, diodes and series filter
    inductors, never through a PWM switch or a node in skip."""
    graph = defaultdict(set)
    for ref, kind in c.kinds.items():
        if kind in ("R", "D") or (kind == "L" and ref in c.filters):
            pins = ("a", "b")
        elif kind in TERMINALS and not c.switching(ref):
            pins = TERMINALS[kind]
        else:
            continue
        a, b = c.ends(ref, pins)
        if None not in (a, b):
            graph[a].add(b)
            graph[b].add(a)
    seen, todo = set(), [start]
    while todo:
        here = todo.pop()
        if here in seen or here in skip:
            continue
        seen.add(here)
        todo.extend(graph[here] - seen)
    return seen


def _edges(c):
    """[(a, b, ohm, one_way)] of what a DC current can pass outside the PWM cells: resistors at their
    value (unknown: a wire), enables and contactors, series filter inductors, and diodes from anode a
    to cathode b only."""
    edges = []
    for ref, kind in c.kinds.items():
        ohm, one_way = 0.0, False
        if kind == "R":
            a, b = c.ends(ref)
            ohm = _value(c.comp.get(ref) or {}) or 0.0
        elif kind == "D":
            a, b = c.ends(ref)
            one_way = True
        elif kind == "L" and ref in c.filters:
            a, b = c.ends(ref)
        elif kind in TERMINALS and not c.switching(ref):
            a, b = c.ends(ref, TERMINALS[kind])
        else:
            continue
        if None not in (a, b) and a != b:
            edges.append((a, b, max(ohm, 0.0), one_way))
    return edges


def _ohms(c, start, flow, skip, *, stop=()):
    """{node: least series resistance from start}, never through a PWM switch or a node in skip.
    flow +1: diodes are passed anode to cathode (the current leaving a source at start), -1: cathode
    to anode (the current returning to it), 0: either way. Nodes in stop are reached but not crossed."""
    edges = _edges(c)
    best, heap = {start: 0.0}, [(0.0, start)]
    while heap:
        ohm, here = heapq.heappop(heap)
        if ohm > best.get(here, math.inf) or here in skip or here in stop:
            continue
        for a, b, r, one_way in edges:
            for x, y, ahead in ((a, b, 1), (b, a, -1)):
                if x != here or y in skip or (one_way and flow and ahead != flow):
                    continue
                if ohm + r < best.get(y, math.inf):
                    best[y] = ohm + r
                    heapq.heappush(heap, (ohm + r, y))
    return best


def _driven(c, feeds, sides, n):
    """Compare independent routes up to the first port reached by each path."""
    walks = [_ohms(c, node, flow, {n}, stop=sides) for node, flow in feeds]
    ohms = [min((w.get(side, math.inf) for w in walks), default=math.inf) for side in sides]
    near = min(ohms, default=math.inf)
    if near == math.inf:
        return [], ohms
    limit = max(near * FAR_RATIO, SHUNT_OHM)
    fed = [i for i, ohm in enumerate(ohms) if ohm <= limit]
    direct = [i for i in fed if any(sides[i] == node for node, _ in feeds)]
    return (direct if len(fed) > 1 and len(direct) == 1 else fed), ohms


def _source_side(c, feeds, st, stages):
    """(the side of the stage the source drives or None, [least series resistance to each side]).
    None when it drives both or neither, and when it reaches one side through a real resistance only
    while another side is a bus shared with another stage: the source may arrive there through that
    stage, which the walk does not pass, so the resistor path decides nothing."""
    fed, ohms = _driven(c, feeds, st["sides"], st["n"])
    if len(fed) != 1:
        return None, ohms
    if ohms[fed[0]] > SHUNT_OHM:
        for j, side in enumerate(st["sides"]):
            near = _ohms(c, side, 0, {st["n"]}) if j != fed[0] else {}
            if any(near.get(x, math.inf) <= SHUNT_OHM for other in stages if other is not st for x in other["sides"]):
                return None, ohms
    return fed[0], ohms


def _one_way(stage):
    return stage["topology"] in ("buck", "boost") and not all(
        stage["legs"][0][key] for key in ("high_pwm", "low_pwm"))


def _powered_rails(stages, supply):
    """Propagate a known feed through one-way stages sharing a bus and a return, in any order."""
    cells = [s for s in stages if _one_way(s)]
    rails = {(s["n"], s["sides"][0]) for s in cells if supply[id(s)][0] == 0}
    while True:
        outputs = {(s["n"], s["sides"][1]) for s in cells if (s["n"], s["sides"][0]) in rails}
        if outputs <= rails:
            return rails
        rails.update(outputs)


def _current_into(c, ref, nodes):
    """Sign of the DC current injected into this rail. Positive I flows from a to b.

    An internal branch cannot feed its own rail. A time-varying excitation alone is
    not evidence of a second DC supply. A PV model delivers at b, the positive pin.
    """
    cfg = c.comp.get(ref) or {}
    a, b = c.ends(ref)
    if None in (a, b) or (a in nodes) == (b in nodes):
        return 0
    if "wave" in cfg:
        if not all(cfg.get(key) for key in pv_model.FIELDS):
            return 0
        return 1 if b in nodes else 0
    dc = _value(cfg, "dc")
    if not dc:
        return 0
    if (_value(cfg, "vmin") or 0) > 0 and b in nodes:
        return 0  # reversed electronic load: its low-voltage clamp cuts off
    return dc if b in nodes else -dc


def _starved(c, stage, stages, bank):
    """What draws power on the input side of the stage while nothing there can supply it ([] else).

    Then a powered output side means the power would have to pass the diode backwards. A supply is a
    source (named as the bench input or not), the storage bank, or another stage that can deliver
    there (its output, or either side of a synchronous one): with one of them the stage is one more
    feed of that rail (a backup supply, a second input). What draws power is the bench load or the
    input of another one-way stage; when the table names no bench load, a resistor from that side to
    the return. With neither, nothing says which way the stage is meant, and it is left alone."""
    n, (inp, out) = stage["n"], stage["sides"]
    near = set(_ohms(c, inp, 0, {n}, stop={out})) - {out}
    load = c.bench.get("load")
    loads = [r for r in (load if isinstance(load, list) else [load]) if isinstance(r, str) and r in c.kinds]
    drawn = []
    for other in stages:
        if other is stage or not any(side in near for side in other["sides"]):
            continue
        if not (_one_way(other) and other["sides"][0] in near and other["sides"][1] not in near):
            return []
        drawn += other["inductors"]
    for ref, kind in c.kinds.items():
        if not _touches_pins(c, near, ref):
            continue
        if ref in loads:
            drawn.append(ref)
        elif kind == "I":
            current = _current_into(c, ref, near)
            if current > 0:
                return []
            if current < 0:
                drawn.append(ref)
        elif ref == bank or kind == "vac" or (kind == "V" and _value(c.comp.get(ref) or {}, "dc") != 0):
            return []
        elif kind == "R" and not loads and n in c.ends(ref):
            drawn.append(ref)
    return sorted(drawn)


def _touches(c, nodes, refs):
    return any(c.node(r, p) in nodes for r in refs for p in ("a", "b", "p1", "p2", "s1", "s2"))


def _touches_pins(c, nodes, ref):
    return any(c.node(ref, p) in nodes for p in TERMINALS.get(c.kinds[ref], ("a", "b")))


def _returns_to(c, node, n):
    """A capacitor, DC source or the bench load or storage between the node (or what it reaches
    through resistors and contactors) and the return n: the node is a DC rail of that return."""
    near = _reach(c, node, {n})
    load = c.bench.get("load")
    named = {c.bench.get("storage"), c.bench.get("input"), *(load if isinstance(load, list) else [load])}
    for ref, kind in c.kinds.items():
        if kind in ("C", "V", "I") or ref in named:
            ends = set(c.ends(ref))
            if n in ends and ends & near:
                return True
    return False


def storage_capacitor(table: dict) -> str | None:
    """Only a capacitor's value and fixture overrides have units of farads."""
    bench = table.get("bench")
    ref = bench.get("storage") if isinstance(bench, dict) else None
    if isinstance(ref, str) and ref:
        for e in table.get("elements") or []:
            if isinstance(e, dict) and e.get("id") == ref and e.get("kind") == "C":
                return ref
    return None


def _bridged(c, ref, start, ends, skip):
    """Is another capacitor on a simple path from this bank pin to a port?

    Include floating midpoints of series cells. A sensing branch attached at
    just one node would have to visit that node twice and must not count.
    """
    if start in ends:
        return False
    graph = defaultdict(set)
    capacitors = set()
    for other, kind in c.kinds.items():
        if kind == "C" and other != ref:
            a, b = c.ends(other)
            if None not in (a, b) and a != b and a not in skip and b not in skip:
                graph[a].add(b)
                graph[b].add(a)
                capacitors.add(frozenset((a, b)))
    if not capacitors:
        return False
    for a, b, _, _ in _edges(c):
        if a not in skip and b not in skip:
            graph[a].add(b)
            graph[b].add(a)

    # Low-link DFS with a virtual vertex above start (depth zero) joined to
    # each destination. Only edges in its biconnected component can be on a
    # simple path. Stop at the first port and avoid recursion on long chains.
    depth = {start: 1}
    low = {start: 1}
    has_cap = set()
    stack = [(start, iter(graph[start]))]
    while stack:
        node, neighbours = stack[-1]
        other = next(neighbours, None)
        if other is None:
            stack.pop()
            if stack:
                parent = stack[-1][0]
                if low[node] < depth[parent]:
                    low[parent] = min(low[parent], low[node])
                    if node in has_cap or frozenset((parent, node)) in capacitors:
                        has_cap.add(parent)
        elif other in ends:
            low[node] = 0
            if frozenset((node, other)) in capacitors:
                has_cap.add(node)
        elif other not in depth:
            depth[other] = len(stack) + 1
            low[other] = depth[other]
            stack.append((other, iter(graph[other])))
        elif depth[other] < depth[node] - 1:
            low[node] = min(low[node], depth[other])
            if frozenset((node, other)) in capacitors:
                has_cap.add(node)
    return start in has_cap


def _bank_distances(c, ref, stage):
    """[least series resistance from the bank's live pin to each side of the stage]; all inf unless
    the bank is one capacitor across one DC port and its return.

    One pin must have a DC way to the return that stays off the live sides: a wire, a shunt, a series
    resistance of any value (a bank's own ESR is often drawn below it), a contactor. The other pin is
    the live one. A series capacitor leaves no DC way, and a cell of a stack with balancing resistors
    has one but is still in series with the other cell: neither is a single capacitor across the port.
    """
    sides, n = stage["sides"], stage["n"]
    pins = c.ends(ref)
    unreachable = [math.inf] * len(sides)
    if None in pins or pins[0] == pins[1]:
        return unreachable
    back = _ohms(c, n, 0, set(sides))
    low, high = sorted(pins, key=lambda pin: back.get(pin, math.inf))
    if not math.isfinite(back.get(low, math.inf)):
        return unreachable
    if _bridged(c, ref, low, {n}, set(sides) | {high}):
        return unreachable
    if _bridged(c, ref, high, set(sides), {low, n}):
        return unreachable
    path = _ohms(c, high, 0, {low, n})
    return [path.get(side, math.inf) for side in sides]


def recognize(table: dict) -> dict:
    """{ok, stages, unexplained, reason, fingerprint}. ok only when every commutating device and every
    inductor belongs to a recognised stage (or the inductor is a plain series filter between DC rails)."""
    result = {"fingerprint": fingerprint(table), "stages": [], "unexplained": [], "notes": []}
    if not isinstance(table, dict) or not isinstance(table.get("elements"), list):
        return {**result, "ok": False, "reason": "缺少电路元件表"}
    if table.get("modules"):
        return {**result, "ok": False, "reason": "模块化电路未展开，无法按接线识别功率级"}
    if not table.get("netlist"):
        return {**result, "ok": False, "reason": "缺少网表，无法按接线识别功率级"}
    bench = table.get("bench") if isinstance(table.get("bench"), dict) else {}
    bank = storage_capacitor(table)
    if bench.get("storage") is not None and bank is None:
        return {**result, "ok": False, "reason": f"bench.storage 指定的 {bench['storage']!r} 未找到或不是储能电容，"
                                                "请填写储能电容的位号"}
    c = _Circuit(table)
    odd = [f"{r}（{k}）" for r, k in c.kinds.items() if k in ("transformer", "scr", "pmsm")]
    devices = _cells(c)
    legs = _legs(c, devices)
    inductors = [r for r, k in c.kinds.items() if k == "L" and r not in c.bench_parts]
    # AC sources and the diode bridges they feed.
    ac = {ref: set(c.ends(ref)) for ref, kind in c.kinds.items() if kind == "vac"}
    bridges = {}
    for ref, terms in ac.items():
        if len(terms) == 2 and all(t in legs and not legs[t]["high_pwm"] and not legs[t]["low_pwm"] for t in terms):
            a, b = (legs[t] for t in terms)
            if (a["p"], a["n"]) == (b["p"], b["n"]):
                bridges[a["p"]] = {"source": ref, "legs": [a, b], "n": a["n"]}
    used_legs, stages, phase_l, loose_l = defaultdict(list), [], [], []
    g = c.ground
    for ref in inductors:
        x, y = c.ends(ref)
        if None in (x, y) or x == y:
            loose_l.append((ref, "两端未接或短接"))
            continue
        lx, ly = legs.get(x), legs.get(y)
        if lx and ly:
            used_legs[x].append(ref)
            used_legs[y].append(ref)
            if lx["n"] != ly["n"] or lx["p"] == ly["p"]:
                loose_l.append((ref, "两侧桥臂不共回流或接在同一母线"))
            elif not (lx["high_pwm"] and lx["low_pwm"] and ly["high_pwm"] and ly["low_pwm"]):
                loose_l.append((ref, "两侧桥臂含二极管，是两开关升降压，公式只覆盖四开关升降压"))
            elif g is not None and lx["n"] != g:
                loose_l.append((ref, "桥臂回流不是参考地"))
            else:
                stages.append({"topology": "buck_boost", "inductors": [ref], "legs": [lx, ly],
                               "sides": [lx["p"], ly["p"]], "n": lx["n"]})
            continue
        leg, other = (lx, y) if lx else (ly, x) if ly else (None, None)
        if leg is None:
            loose_l.append((ref, None))
            continue
        used_legs[leg["mid"]].append(ref)
        if other in (leg["n"], leg["p"]):
            loose_l.append((ref, "电感另一端接回本桥臂的母线"))
            continue
        if not (leg["high_pwm"] or leg["low_pwm"]):
            loose_l.append((ref, "所接桥臂只有二极管"))
            continue
        # A rectified rail, or the AC terminal of a source whose other terminal is a leg (totem pole).
        fed = other in bridges or any(other in terms and terms - {other} <= legs.keys() for terms in ac.values())
        if not fed and not _returns_to(c, other, leg["n"]):
            phase_l.append((ref, leg, other))
            continue
        stages.append({"topology": None, "inductors": [ref], "legs": [leg], "rail": other,
                       "sides": [leg["p"], other], "n": leg["n"]})
    # One leg serves one inductor; a second inductor on a midpoint is a coupled or tapped cell.
    shared = {m: refs for m, refs in used_legs.items() if len(refs) > 1}
    if shared:
        for m, refs in shared.items():
            result["unexplained"].append(f"{_refs(refs)} 接在同一桥臂中点")
        stages = [s for s in stages if not any(l["mid"] in shared for l in s["legs"])]
        phase_l = [p for p in phase_l if p[1]["mid"] not in shared]
    # Plain series filter inductors: both ends DC rails, no free commutating device on either end.
    in_legs = {r for leg in legs.values() for r in leg["high"] + leg["low"]}
    loose_devices = {r for r, _, _ in devices if r not in in_legs}
    for ref, why in loose_l:
        x, y = c.ends(ref)
        free = loose_devices and _touches(c, {x, y}, loose_devices)
        if (why is None and g is not None and g not in (x, y) and x not in legs and y not in legs
                and not free and _returns_to(c, x, g) and _returns_to(c, y, g)):
            c.filters.add(ref)
            result["notes"].append(f"{ref} 为串联滤波电感，未计算")
            continue
        if why is None:
            held = sorted(r for r, k in c.kinds.items() if k in TERMINALS and k != "D" and r not in c.bench_parts
                          and not c.switching(r) and _touches_pins(c, {x, y}, r))
            why = "两端不是开关桥臂中点与直流母线" + (
                f"（{_refs(held)} 设为常通、常断或使能，不按 PWM 开关，未算作桥臂）" if held else "")
        result["unexplained"].append(f"{ref}：{why}")
    # Three-phase inverter: exactly three switching legs on one bus into three distinct non-DC outputs.
    by_bus = defaultdict(list)
    for ref, leg, out in phase_l:
        by_bus[(leg["p"], leg["n"])].append((ref, leg, out))
    for (p, n), group in by_bus.items():
        outs = {out for _, _, out in group}
        if (len(group) == 3 and len(outs) == 3
                and all(l["high_pwm"] and l["low_pwm"] for _, l, _ in group)):
            stages.append({"topology": "inverter3", "inductors": sorted(r for r, _, _ in group),
                           "legs": [l for _, l, _ in group], "sides": [p], "n": n, "outputs": sorted(outs)})
        else:
            for ref, _, _ in group:
                result["unexplained"].append(f"{ref}：桥臂到非直流节点，且不是三桥臂各接一相电感的三相逆变")
    for st in stages:
        if st["topology"] is not None:
            continue
        leg, rail = st["legs"][0], st["rail"]
        if rail in bridges and leg["low_pwm"] and not leg["high_pwm"] and bridges[rail]["n"] == leg["n"]:
            st.update(topology="boost_pfc", bridge=bridges[rail], sides=[rail, leg["p"]])
            continue
        source = next((s for s, terms in ac.items() if rail in terms), None)
        if source is not None and leg["high_pwm"] and leg["low_pwm"]:
            other = next(iter(ac[source] - {rail}), None)
            slow = legs.get(other)
            if slow and (slow["p"], slow["n"]) == (leg["p"], leg["n"]):
                st.update(topology="totem_pole_pfc", slow=slow, sides=[rail, leg["p"]])
                continue
        if source is not None or rail in bridges:
            st["topology"] = "unexplained"
            st["why"] = "交流端或整流桥经电感接到桥臂，但不是 Boost PFC 或图腾柱 PFC 的接法"
            continue
        if g is not None and leg["n"] != g:
            st["topology"] = "unexplained"
            st["why"] = "桥臂回流不是参考地"
            continue
        if leg["high_pwm"] and not leg["low_pwm"]:
            st.update(topology="buck", sides=[leg["p"], rail])
        elif leg["low_pwm"] and not leg["high_pwm"]:
            st.update(topology="boost", sides=[rail, leg["p"]])
        else:
            # Both positions switch: the input is the side the bench input or a source drives.
            fed, _ = _source_side(c, _source_feeds(c), st, stages)      # sides: [leg["p"], rail]
            if fed == 0:
                st.update(topology="buck", sides=[leg["p"], rail])
            elif fed == 1:
                st.update(topology="boost", sides=[rail, leg["p"]])
            else:
                st["topology"] = "unexplained"
                st["why"] = "同步桥臂两侧都接电源或都不接电源，分不出升压还是降压；请在 bench.input 标明输入源"
    for st in [s for s in stages if s["topology"] == "unexplained"]:
        result["unexplained"].append(f"{_refs(st['inductors'])}：{st['why']}")
    stages = [s for s in stages if s["topology"] != "unexplained"]
    # Several cells of one kind between the same rails are phases or paralleled modules.
    groups = defaultdict(list)
    for st in stages:
        key = (st["topology"], tuple(st["sides"]), st["n"])
        groups[key].append(st)
    merged = []
    for (topology, _, _), group in groups.items():
        if len(group) > 1 and topology != "inverter3":
            refs = [r for s in group for r in s["inductors"]]
            result["unexplained"].append(f"{_refs(refs)}：{len(group)} 个 {NAMES[topology]} 单元并在同一对母线上"
                                         "（交错或多模块并联），公式只按单相单模块计算")
            continue
        merged.append(group[0])
    stages = merged
    explained = {r for s in stages for leg in s["legs"] + s.get("bridge", {}).get("legs", []) + ([s["slow"]] if "slow" in s else [])
                 for r in leg["high"] + leg["low"]}
    loose = sorted(r for r, _, _ in devices if r not in explained)
    pwm_loose = [r for r in loose if c.kinds[r] != "D"]
    events = [r for r in pwm_loose if c.event(r)]
    if events:
        pwm_loose = [r for r in pwm_loose if r not in events]
        result["notes"].append(f"开关 {_refs(events)} 按不高于 {EVENT_HZ:g} Hz 定时动作（负载阶跃或投切），不在功率级中")
    if pwm_loose:
        result["unexplained"].append(f"开关 {_refs(pwm_loose)} 不在已识别的功率级中")
    diodes = [r for r in loose if c.kinds[r] == "D"]
    if diodes and not result["unexplained"]:
        # A series or OR-ing diode does not change a recognised cell, but no formula covers it.
        touching = [d for d in diodes if _touches(c, {n for s in stages for n in [*(l["mid"] for l in s["legs"])]}, [d])]
        if touching:
            result["unexplained"].append(f"二极管 {_refs(touching)} 接在开关桥臂中点")
        else:
            result["notes"].append(f"二极管 {_refs(diodes)} 不在功率级中，未计入理论值")
    if odd:
        result["unexplained"].append("含公式不覆盖的器件 " + "、".join(sorted(odd)))
    src = _source_terminals(c)
    feeds = _source_feeds(c)
    supply = {id(st): _source_side(c, feeds, st, stages) for st in stages}
    powered = _powered_rails(stages, supply)
    storage = _terminals(c, [bank])
    # The bank is one part on one port: across all stages, the side(s) with the least series
    # resistance to it hold it. A bleed, a balancing or a precharge resistor to another side, of
    # this stage or of the next one, does not make that side a storage port.
    banked = {id(st): _bank_distances(c, bank, st) for st in stages} if bank else {}
    bank_near = min((ohm for ohms in banked.values() for ohm in ohms), default=math.inf)
    if bank and stages and bank_near == math.inf:
        # Only what needs the bank is stopped (sizing.against_circuit, with this reason); a sheet
        # without a storage requirement does not read the bank at all.
        result["storage_issue"] = (f"bench.storage 指定的 {bank} 无法确认是跨在某一级端口与回流线之间的单只电容："
                                   "两端须各有直流通路接到端口和回流线，途中不能再串电容（串联成组时一只的容量不是整组的容量）")
        result["notes"].append(result["storage_issue"] + "。储能要求不计算")
    out = []
    for st in sorted(stages, key=lambda s: sorted(s["inductors"])):
        reach = [_reach(c, side, {st["n"]}) for side in st["sides"]]
        roles = [label for label, terms in (("输入级", src), ("储能级", storage))
                 if terms and any(r & terms for r in reach)]
        switches = sorted({r for leg in st["legs"] + ([st["slow"]] if "slow" in st else [])
                           for r in leg["high"] + leg["low"] if c.kinds[r] != "D"})
        diodes = sorted({r for leg in st["legs"] + st.get("bridge", {}).get("legs", []) + ([st["slow"]] if "slow" in st else [])
                         for r in leg["high"] + leg["low"] if c.kinds[r] == "D"})
        item = {"topology": st["topology"], "name": NAMES[st["topology"]], "inductors": sorted(st["inductors"]),
                "switches": switches, "diodes": diodes, "sides": list(st["sides"]), "return": st["n"],
                "role": roles[0] if len(roles) == 1 else "功率级",
                # Capacitors straight across each side and the return (shunts joined), never bench parts.
                "capacitors": [sorted(r for r, k in c.kinds.items() if k == "C" and r not in c.bench_parts
                                      and set(c.ends(r)) == {side, st["n"]}) for side in st["sides"]]}
        if storage:
            held = [i for i, ohm in enumerate(banked[id(st)])
                    if ohm < math.inf and ohm <= max(bank_near * FAR_RATIO, SHUNT_OHM)]
            item["storage_side"] = held[0] if len(held) == 1 else None
        fed, ohms = supply[id(st)]
        item["input_side"] = fed
        if _one_way(st) and fed is None and (st["n"], st["sides"][0]) not in powered:
            drawn = _starved(c, st, stages, bank) if (st["n"], st["sides"][1]) in powered else []
            if drawn:
                bus = _net_names(c, st["sides"])[1]
                result["unexplained"].append(
                    f"{_refs(st['inductors'])}：{item['name']} 的输出侧接到了上一级供电的母线 {bus}，输入侧却只有"
                    f"耗电的 {_refs(drawn)}，没有电源或储能：功率方向与二极管允许的方向相反"
                    "（输入侧的电容若是储能，请在 bench.storage 标出）")
                continue
            if len(_source_refs(c)) == 1 and all(math.isfinite(r) for r in ohms):
                result["unexplained"].append(f"{_refs(st['inductors'])}：两侧均有独立供电路径，无法确认功率方向")
                continue
        if _one_way(st) and fed == 1:
            # A diode cell passes power one way only: from sides[0] to sides[1]. A source that drives
            # its output side and not its input side cannot be converted by it, whatever the device
            # positions look like. Resistors and diodes across the cell do not change that: a 1 MΩ
            # bleed reaches the input side without driving it, and a bypass diode conducts one way.
            leg = st["legs"][0]
            diode = _refs(leg["low"] if leg["high_pwm"] else leg["high"])
            names = _net_names(c, st["sides"])
            # For the diagnostic only, allow the walk to cross the output. Exclude the
            # resistance common to both ports when reporting a bypass between them.
            if math.isfinite(ohms[0]):
                far = f"另有独立支路相连，但电源到输入侧的串联电阻约为 {_ohm_text(ohms[0])}"
            else:
                via = min(_ohms(c, node, flow, {st["n"]}).get(st["sides"][0], math.inf)
                          for node, flow in feeds) - ohms[1]
                far = ("没有通路" if via == math.inf else
                       f"只经约 {_ohm_text(via)} 的电阻支路相连" if via > SHUNT_OHM else
                       "只经常通开关、接触器或二极管相连，电源本身接在输出侧")
            result["unexplained"].append(
                f"{_refs(st['inductors'])}：按器件位置是 {NAMES[st['topology']]} 单元（开关 {_refs(switches)}、"
                f"二极管 {diode}），但电源接在它的输出侧（网络 {names[1]}），与输入侧（网络 {names[0]}）{far}："
                "功率方向与二极管允许的方向相反")
            continue
        if st["topology"] == "inverter3":
            item["outputs"] = st["outputs"]
            item["filter_capacitors"] = sorted(r for r, k in c.kinds.items() if k == "C" and r not in c.bench_parts
                                               and set(c.ends(r)) & set(st["outputs"]))
        if st["topology"] == "boost_pfc":
            item["source"] = st["bridge"]["source"]
        if "slow" in st:
            item["line_switches"] = sorted(r for r in st["slow"]["high"] + st["slow"]["low"] if c.kinds[r] != "D")
        out.append(item)
    if len(out) == 1 and out[0]["role"] == "输入级":
        # One stage between the source and the load: "input stage" would suggest a second one.
        out[0]["role"] = "功率级"
    result["stages"] = out
    if not out and not result["unexplained"]:
        result["unexplained"].append("没有找到开关桥臂加电感构成的功率级")
    result["ok"] = bool(out) and not result["unexplained"]
    result["reason"] = "" if result["ok"] else "；".join(result["unexplained"])
    return result


def _terminals(c, refs):
    found = set()
    for ref in refs:
        if isinstance(ref, str) and ref in c.kinds:
            found.update(n for n in c.ends(ref) if n is not None)
    return found - {c.ground}


def _source_refs(c):
    """The bench input, else every source that is not the bench load or storage and not a 0 V
    control reference."""
    if c.bench.get("input"):
        ref = c.bench["input"]
        return [ref] if isinstance(ref, str) and ref in c.kinds else []
    load = c.bench.get("load")
    skip = {c.bench.get("storage"), *(load if isinstance(load, list) else [load])}
    sources = []
    for ref, kind in c.kinds.items():
        if ref in skip or kind not in ("V", "vac", "I"):
            continue
        if kind == "V" and _value(c.comp.get(ref) or {}, "dc") == 0:
            continue
        if kind == "I" and _current_into(c, ref, set(c.ends(ref)) - {c.ground}) <= 0:
            continue
        sources.append(ref)
    return sources


def _source_terminals(c):
    return _terminals(c, _source_refs(c))


def _source_feeds(c):
    """[(node, flow)] of the source terminals: +1 where the source's current leaves it (pin b of a
    DC source with a positive value), -1 where it returns, 0 when the polarity is not known (AC, no
    value, not a source element). The flow decides which way a diode on the path can be passed."""
    flows = defaultdict(set)
    for ref in _source_refs(c):
        kind = c.kinds[ref]
        value = _value(c.comp.get(ref) or {}, "dc") if kind in ("V", "I") else None
        sign = 0 if not value else 1 if value > 0 else -1
        a, b = c.ends(ref)
        for node, flow in ((b, 1), (a, -1)):
            if node is not None and node != c.ground:
                flows[node].add(flow * sign)
    # A node two sources hold with opposite flows is passed either way.
    return [(node, next(iter(f)) if len(f) == 1 else 0) for node, f in sorted(flows.items())]


def _net_names(c, nodes):
    """The net names as the netlist writes them (a joined shunt: all of them)."""
    names = defaultdict(set)
    for net in c.nets.values():
        names[c.nodes.find(net)].add(net)
    return ["/".join(sorted(names.get(node, {str(node)}))) for node in nodes]


def _ohm_text(ohm):
    for scale, unit in ((1e6, "MΩ"), (1e3, "kΩ")):
        if ohm >= scale:
            return f"{ohm / scale:.3g} {unit}"
    return f"{ohm:.3g} Ω"


def carrier(table: dict, stage: dict) -> dict:
    """{hz, by_switch, conflict}: the switching frequency of one recognised stage, read from the
    pulse setting of its own commutating switches. Enables, contactors and bench parts are never in a
    stage; the line-frequency leg of a totem pole is left out. hz is None when no switch of the stage
    states a frequency, or when they state different ones (conflict)."""
    sim = table.get("simulation") if isinstance(table.get("simulation"), dict) else {}
    comp = sim.get("components") or {}
    rates = {}
    for ref in stage.get("switches") or []:
        if ref in (stage.get("line_switches") or []):
            continue
        try:
            hz = spice.number((comp.get(ref) or {}).get("frequency"), f"{ref}.frequency")
        except (spice.SpiceError, TypeError, ValueError):
            continue
        if hz > 0:
            rates[ref] = hz
    values = sorted(set(rates.values()))
    return {"hz": values[0] if len(values) == 1 else None, "by_switch": rates, "conflict": len(values) > 1}


def describe(found: dict) -> str:
    """One line for a page or an error: what the wiring is, or why it is not covered."""
    if found["stages"]:
        text = "；".join(f"{s['role']} {s['name']}（{_refs(s['inductors'])}，{_refs(s['switches']) or '无开关'}）"
                         for s in found["stages"])
    else:
        text = "未识别出功率级"
    return text if found["ok"] else f"{text}。未覆盖：{found['reason']}"
