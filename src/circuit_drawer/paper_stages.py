"""Split a power circuit into its stages at the DC buses and bridge outputs.

A publication figure of a multi-stage converter frames each stage (front-end
PFC, DC link, inverter bridge, output filter, load) and names it. The stages
are read from the actual connections, never from coordinates or labels:

1. A bridge leg is an upper and a lower switch meeting at a midpoint that no
   other switch touches. Its outer pins are the two rails of a DC bus.
2. Removing the bus rails and the leg midpoints leaves connected groups of
   ordinary parts. Each group on a bridge's AC side, together with that bridge,
   is a stage; parts directly across a bus form the DC link.
3. A group holding an AC source is the input, unless a DC source sits across
   that bridge's bus: then the bridge feeds the grid. In an output group the
   inductors and capacitors are the filter; resistors, machines and the parts
   switching them are the load, and an AC source with its other parts is the grid.
   A current source is a supply only when it takes its current from a negative rail, directly or
   through a sense resistor, and feeds the converter; one drawing current down is an electronic load.
4. Legs of one bridge are phases of one DC stage (interleaved) when their inductors meet at one
   net that carries the DC output or input. Phases meeting only at the star point of a load,
   or not at all, are an inverter's (_meeting). Wiring that fits both keeps the neutral name
   unless the drive settles it (bridge_drives).

5. Snubbers and clamps are found first (paper_isolated.py), so a clamp's diode is not read as the
   upper switch of a leg. A snubber stands in the frame of the part it protects. An isolated
   converter whose switches form no leg (flyback, forward, push-pull) is split at its transformer.

Only the explicit paper candidate receives the resulting regions. Author-made
regions take priority and the table's connections are never changed.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import cycle
import re

from .layout import EXTRA_WINDINGS, SWITCHES, branch_pins

RECTIFIERS = {"D", "scr"}
AC_SOURCES = {"vac"}
FILTER_KINDS = {"L", "C"}
LOAD_KINDS = {"R", "pmsm"}
# Parts a phase current runs through between its leg and the point where the phases meet:
# the inductor (or a winding of a coupled one), a shunt or sharing resistor, a series switch or diode.
WINDINGS = (("p1", "p2"), ("s1", "s2"), ("s1", "sct"), ("sct", "s2"), *((f"{w}a", f"{w}b") for w in EXTRA_WINDINGS))
IN_SERIES = {"L", "R", "transformer"} | SWITCHES | RECTIFIERS
CJK = re.compile(r"[㐀-鿿]")

# Stage titles. The chosen language follows the drawing's own text (see language()).
TITLES = {
    "pfc": ("PFC 级", "PFC stage"),
    "rectifier": ("整流桥", "Rectifier"),
    "freewheel": ("续流", "FWD"),
    "dc_link": ("直流母线", "DC link"),
    "dc_source": ("直流电源", "DC source"),
    "inverter3": ("三相逆变桥", "Three-phase inverter"),
    "hbridge": ("H 桥", "H-bridge"),
    "halfbridge": ("半桥", "Half bridge"),
    "bridge": ("开关桥", "Switching bridge"),
    "interleaved": ("交错桥臂", "Interleaved legs"),
    "boost": ("Boost 级", "Boost stage"),
    "buck": ("Buck 级", "Buck stage"),
    "dcdc": ("DC-DC 级", "DC-DC stage"),
    "input": ("输入级", "Input stage"),
    "lc_filter": ("LC 滤波器", "LC filter"),
    "l_filter": ("滤波电感", "Filter inductors"),
    "c_filter": ("滤波电容", "Filter capacitors"),
    "isolation": ("隔离级", "Isolation stage"),
    "transformer": ("变压器", "Transformer"),
    "resonant_tank": ("谐振腔", "Resonant tank"),
    "series_inductor": ("串联电感", "Series inductor"),
    "blocking_capacitor": ("隔直电容", "Blocking capacitor"),
    "output_rectifier": ("输出整流", "Output rectifier"),
    "main_switch": ("主开关", "Main switch"),
    "primary_switches": ("原边开关", "Primary switches"),
    "rcd_clamp": ("RCD 钳位", "RCD clamp"),
    "active_clamp": ("有源钳位", "Active clamp"),
    "core_reset": ("磁复位", "Core reset"),
    "load": ("负载", "Load"),
    "motor": ("电机", "Motor"),
    "grid": ("电网", "Grid"),
    # Titles of the three-phase groups paper_groups recognises from modulation bindings.
    "three_phase_bridge": ("三相桥", "Three-phase bridge"),
    "three_phase_rectifier": ("三相整流桥", "Three-phase rectifier"),
    "ac_supply": ("交流电源", "AC supply"),
    "resistive_load": ("电阻负载", "Resistive load"),
    "switched_load": ("开关电阻负载", "Switched resistive load"),
    "bridge_drive": ("桥 {i} 驱动", "Bridge {i} drive"),
}
CAPTIONS = {
    "circuit": ("主电路", "Power circuit"),
    "overview": ("电路总图", "Circuit overview"),
    "control": ("闭环控制器", "Closed-loop controller"),
    "circuit_and_control": ("主电路与闭环控制器", "Power circuit and closed-loop controller"),
}


def language(raw, requested: str | None = None) -> str:
    """zh when the drawing's own words are Chinese, else en; an explicit choice wins."""
    if requested in ("zh", "en"):
        return requested
    texts = [raw.get("name"), raw.get("title")]
    texts += [e.get("label") for e in raw.get("elements", [])]
    for key in ("annotations", "regions", "blocks", "callouts"):
        texts += [item.get("text") or item.get("label") for item in raw.get(key, []) if isinstance(item, dict)]
    for comp in raw.get("figure", {}).get("compositions", []):
        texts += [panel.get("caption") for panel in comp.get("subfigures", [])]
    return "zh" if any(isinstance(t, str) and CJK.search(t) for t in texts) else "en"


def title(key: str, lang: str) -> str:
    zh, en = TITLES[key]
    return zh if lang == "zh" else en


def caption(key: str, lang: str) -> str:
    zh, en = CAPTIONS[key]
    return zh if lang == "zh" else en


@dataclass
class Stage:
    key: str
    members: list[str]
    evidence: dict = field(default_factory=dict)


def _oriented(kind, pins, nets):
    """(upper, lower) rail-side nets of one switch, in conduction direction."""
    a, b = (nets[p] for p in pins)
    return (b, a) if kind in RECTIFIERS | {"pmos"} else (a, b)


def bridge_drives(raw) -> tuple[list[set[str]], dict[str, tuple[float, float]]]:
    """What the table's own closed loop tells of its bridges: ([the switches of each space-vector
    modulator], {switch: (frequency, delay) of its PWM carrier}). A controller kept in another
    file does not name its modulators here; the carriers stand in this table all the same."""
    from .spice import SpiceError, number
    loop = raw.get("closed_loop")
    outputs = loop.get("outputs") if isinstance(loop, dict) else None
    if not isinstance(outputs, dict):
        return [], {}
    control = loop.get("control")
    functions = control.get("functions") if isinstance(control, dict) else None
    components = (raw.get("simulation") or {}).get("components") or {}
    modulators, carriers = defaultdict(set), {}
    for ref, gate in outputs.items():
        upper, lower = gate.get("switches") or [], gate.get("complement") or []
        source = ref.rpartition(".")[0]
        if isinstance(functions, dict) and (functions.get(source) or {}).get("fn") == "svpwm":
            modulators[source].update(upper, lower)
        elif gate.get("modulation", "pwm") == "pwm":
            for name in upper:
                timing = components.get(name) or {}
                try:
                    carriers[name] = number(timing.get("frequency"), "frequency"), number(timing.get("delay"), "delay")
                except SpiceError:
                    continue
    return list(modulators.values()), carriers


def _interleaved_drive(legs, carriers) -> bool:
    """Whether the carriers of these legs are spread evenly over one switching period."""
    timing = [next((carriers[p] for p in leg[:2] if p in carriers), None) for leg in legs]
    if None in timing or len({frequency for frequency, _ in timing}) > 1 or timing[0][0] <= 0:
        return False
    shifts = sorted(frequency * delay % 1 for frequency, delay in timing)
    return all(abs((after - before) % 1 - 1 / len(legs)) < 0.02 for before, after in zip(shifts, shifts[1:] + shifts[:1]))


def find_stages(elements, nets, drives=((), {})) -> list[Stage]:
    """Stages in reading order of power flow, or [] when the circuit has neither a bridge leg nor an
    isolating transformer driven by single switches.

    elements: [{"id", "kind", ...}]; nets: {"id.pin": net} from the validator; drives: bridge_drives().
    """
    from .paper_isolated import protection, single_ended
    kinds = {e["id"]: e["kind"] for e in elements}
    pins_of = defaultdict(list)                 # a gate carries no power
    for key, net in nets.items():
        part, _, pin = key.rpartition(".")
        if part in kinds and not (kinds[part] in SWITCHES and pin == "g"):
            pins_of[part].append(net)
    ports = {net for part, kind in kinds.items() if kind == "port" for net in pins_of[part]}
    power = {part: kind for part, kind in kinds.items() if kind != "port"}
    guard = protection(power, pins_of, nets, ports)
    plain = [e for e in elements if e["id"] not in guard.parts]
    legs = _legs(plain, nets)[0]
    rails = {net for _, _, high, _, low in legs for net in (high, low)}
    for part in [p for p in guard.snubbers if set(pins_of[p]) <= rails]:
        del guard.snubbers[part]                # a switch straight across a DC bus: the capacitor there is the bus's own
    plain = [e for e in elements if e["id"] not in guard.parts]
    found = single_ended(power, pins_of, nets, ports, guard, {p for leg in legs for p in leg[:2]},
                         lambda parts: _leg_stages([e for e in plain if e["id"] in set(parts)], nets, drives))
    if found is not None:
        stages = [Stage(*stage) for stage in found]
    else:
        stages = _leg_stages(plain, nets, drives)
        stages += [Stage(key, parts) for key, parts in guard.clamps] if stages else []
    for part, parts in guard.snubbers.items():
        home = next((s for s in stages if part in s.members), None)
        if home is not None:
            home.members.extend(parts)
    return stages


def _legs(elements, nets):
    """([(upper, lower, high rail, midpoint, low rail)], {switch: (upper net, lower net)})."""
    switches = {}
    for e in elements:
        pins = branch_pins(e["kind"])
        if e["kind"] in SWITCHES | RECTIFIERS and pins and all(f"{e['id']}.{p}" in nets for p in pins):
            switches[e["id"]] = _oriented(e["kind"], [f"{e['id']}.{p}" for p in pins], nets)
    touching = defaultdict(list)
    for name, (top, bottom) in switches.items():
        touching[top].append(name)
        touching[bottom].append(name)
    legs = []
    for upper, (high, mid) in sorted(switches.items()):
        for lower, (mid2, low) in sorted(switches.items()):
            if upper != lower and mid2 == mid and len(touching[mid]) == 2 and len({high, mid, low}) == 3:
                legs.append((upper, lower, high, mid, low))
    return legs, switches


def _wiring(parts, kinds, nets):
    """({net: parts at it}, a function giving the nets on the other side of a part)."""
    at, branches = defaultdict(set), defaultdict(list)
    for p in parts:
        for pins in WINDINGS if kinds[p] == "transformer" else [branch_pins(kinds[p]) or ()]:
            pair = tuple(nets.get(f"{p}.{pin}") for pin in pins)
            if pair and None not in pair:
                branches[p].append(pair)
    for key, net in nets.items():
        part = key.rpartition(".")[0]
        if part in parts:
            at[net].add(part)

    def across(part, net):
        """{None} for a part that is no branch (a motor)."""
        return {b if a == net else a for a, b in branches[part] if net in (a, b)} or {None}

    return at, across


def _meeting(mids, parts, kinds, nets, rails) -> str | None:
    """How the phases of several legs come together: "dc" at one net carrying a DC output or input,
    None when they stay apart or meet at a load's star point, "unsure" where the wiring fits both,
    "part" when only some of the legs meet.

    Each phase is followed from its midpoint through parts in series, past capacitors and resistors
    to a rail (modules in parallel, each with its own output capacitor); any other branch ends it.
    Right behind the inductors a meeting point is a DC port, unless a lone capacitor or resistor to a
    rail is all there is to go by. Behind a resistor, a winding or such capacitors it could be the star
    point of a load. It is a DC port when it has a capacitor or DC source to one rail (a bus midpoint has
    them to both) and a source or a constant-current load. A resistor there may be the DC load or tie a
    star point to ground, which only phases joined by nothing but switches (OR-ing) rule out. Two legs
    have no star point, so for them the resistor is the load."""
    at, across = _wiring(parts, kinds, nets)
    terminals = {net for key, net in nets.items() if kinds.get(key.rpartition(".")[0]) == "port"}
    cut = rails | set(mids)

    def ahead(net, back):
        """({far net: parts leading there}, whether capacitors or resistors to a rail were passed)."""
        ways, shunted = defaultdict(set), False
        for p in at[net]:
            for far in across(p, net):
                if kinds[p] in {"C", "R"} and far in rails:
                    shunted = True
                elif far != back:
                    ways[far].add(p)
        return ways, shunted

    def follow(mid):
        """{net: (parts passed, steps, an inductor among them, inductors only)}."""
        reached = {}
        for start, first in ahead(mid, None)[0].items():
            here, ways, passed = mid, {start: first}, frozenset()
            steps, coil, plain = 0, False, True
            while len(ways) == 1:
                (far, link), = ways.items()
                through = {kinds[p] for p in link}
                if far is None or far in cut or not through & IN_SERIES or link & passed:
                    break
                passed, steps = passed | link, steps + 1
                coil, plain = coil or bool(through & {"L", "transformer"}), plain and "L" in through
                old = reached.get(far, (frozenset(), steps, False, False))
                reached[far] = (old[0] | passed, min(old[1], steps), old[2] or coil, old[3] or plain)
                ways, shunted = ahead(far, here)
                here, plain = far, plain and not shunted
        return reached

    phases = {mid: follow(mid) for mid in mids}
    unsure = "unsure" if len(mids) > 2 else "dc"

    def port(net, members):
        others = at[net] - {p for reached in phases.values() if net in reached and reached[net][2]
                            for p in reached[net][0]}
        if not others:
            return None
        if all(phases[mid][net][3] for mid in members):
            shunts = {kinds[p] for p in others if across(p, net) <= rails and kinds[p] in {"C", "R"}}
            alone = len(shunts) == 1 and all(kinds[p] in shunts and across(p, net) <= rails for p in others)
            return unsure if alone and net not in terminals else "dc"
        held = {far for p in others if kinds[p] in {"C", "V"} for far in across(p, net)} & rails
        if len(held) != 1 or len({phases[mid][net][1] for mid in members}) > 1:
            return None
        if net not in terminals and all(kinds[p] == "C" for p in others):
            return None
        phase = [kinds[p] for p in phases[members[0]][net][0]]
        loads = phase.count("L") > 1 or {"R", "transformer"} & set(phase)       # what could be a star-connected load
        return unsure if loads and not any(kinds[p] in {"V", "I"} for p in others) else "dc"

    found = set()
    for net in set().union(*phases.values()):
        members = [mid for mid in mids if net in phases[mid] and phases[mid][net][2]]
        kind = port(net, members) if len(members) > 1 else None
        found.add("part" if kind and len(members) < len(mids) else kind)
    return next((kind for kind in ("dc", "unsure", "part") if kind in found), None)


def _leg_stages(elements, nets, drives=((), {})) -> list[Stage]:
    """The stages around the bridge legs, [] without one."""
    kinds = {e["id"]: e["kind"] for e in elements}
    legs, switches = _legs(elements, nets)
    if not legs:
        return []
    rails = {net for _, _, high, _, low in legs for net in (high, low)}
    mids = {mid for _, _, _, mid, _ in legs}
    leg_parts = {part for leg in legs for part in leg[:2]}
    cut = rails | mids

    # Group ordinary parts through the nets that remain after cutting rails and midpoints.
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    pins_of = defaultdict(list)
    for key, net in nets.items():
        part, _, _ = key.rpartition(".")
        if part in kinds:
            pins_of[part].append(net)
    ordinary = [e["id"] for e in elements if e["id"] not in leg_parts and e["kind"] != "port"]
    by_net = defaultdict(list)
    for part in ordinary:
        for net in pins_of[part]:
            if net not in cut:
                by_net[net].append(part)
        find(part)
    for parts in by_net.values():
        for other in parts[1:]:
            parent[find(other)] = find(parts[0])
    groups = defaultdict(list)
    for part in ordinary:
        groups[find(part)].append(part)

    # Bridges: legs on the same rails whose midpoints reach the same group of parts.
    reached = defaultdict(set)
    for part in ordinary:
        for net in pins_of[part]:
            if net in mids:
                reached[net].add(find(part))
    bridges = defaultdict(list)
    for leg in legs:
        bridges[(leg[2], leg[4], frozenset(reached[leg[3]]))].append(leg)

    stages, used = [], set()
    bridge_of_group = {}
    for (high, low, sides), members in bridges.items():
        for side in sides:
            bridge_of_group.setdefault(side, []).append((high, low, members))

    at, across = _wiring(ordinary, kinds, nets)
    lows = {low for _, _, _, _, low in legs}

    def leads_to(net, stops):
        """The rails and midpoints a direct current can get to from ``net``."""
        seen, todo = set(), [net]
        while todo:
            here = todo.pop()
            if here in seen or here in stops:
                continue
            seen.add(here)
            if here not in cut:
                todo += [far for p in at[here] if kinds[p] not in {"C", "I"} for far in across(p, here) if far is not None]
        return seen & cut

    def supply(e):
        """A current source draws from its pin a and feeds its pin b."""
        a, b = (nets.get(f"{e['id']}.{pin}") for pin in "ab")
        if e["kind"] != "I" or (e.get("opts") or {}).get("pv"):
            return e["kind"] in {"V", "I"}
        back = leads_to(a, {b})
        return bool(back) and back <= lows and not leads_to(b, {a}) <= lows

    def in_line(source):
        """(parts in series with a supply: a sense resistor, a fuse, a blocking diode; nets its ends get to through them)."""
        ends = {nets[f"{source}.a"], nets[f"{source}.b"]}
        line, reached = [], set()
        for net in ends:
            link = {source}
            while net not in cut:
                ways = defaultdict(set)
                for p in at[net] - link:
                    for far in across(p, net) if kinds[p] != "C" else ():
                        ways[far].add(p)
                far, link = next(iter(ways.items())) if len(ways) == 1 else (None, set())
                if far is None or far in ends or link & set(line) or any(kinds[p] not in IN_SERIES - {"L", "transformer"} for p in link):
                    break
                line += sorted(link)
                net = far
            reached.add(net)
        return line, reached

    supplies = {e["id"]: in_line(e["id"]) for e in elements if e["id"] not in leg_parts and supply(e)}

    def has_source(root):
        return any(kinds[p] in AC_SOURCES for p in groups[root])

    def dc_fed(high, low):
        return any(ends == {high, low} for _, ends in supplies.values())

    inputs, outputs = [], []
    for (high, low, sides), members in bridges.items():
        switches_ = [p for leg in members for p in leg[:2]]
        if any(has_source(side) for side in sides) and not dc_fed(high, low):
            inputs.append((switches_, sides, len(members)))
        else:
            outputs.append((switches_, sides, len(members), members))
    for switches_, sides, _ in inputs:
        front = [p for side in sides for p in groups[side] if kinds[p] not in AC_SOURCES]
        has_inductor = any(kinds[p] == "L" for p in front)
        # A line reactor also appears in passive and line-commutated
        # rectifiers. It cannot by itself establish an active PFC stage.
        switched = any(kinds[p] in SWITCHES for p in switches_)
        key = "pfc" if has_inductor and switched else "rectifier"
        stages.append(Stage(key, [*switches_, *front], {"legs": len(switches_)//2}))
        used.update(sides)
    link = [p for p in ordinary if set(pins_of[p]) <= rails and len(set(pins_of[p])) == 2]
    # A reverse-biased diode across a rectifier feeding a series inductor
    # provides the freewheeling path. Do not call that diode a DC link.
    if len(inputs) == 1 and not outputs and len(link) == 1 and kinds[link[0]] == "D":
        diode = link[0]
        high, low = switches[diode]
        upper, lower = inputs[0][0][:2]
        for root, parts in groups.items():
            if root in used or diode in parts:
                continue
            if (switches[upper][0] == high and switches[lower][1] == low
                    and all(kinds[p] in FILTER_KINDS | {"R"} for p in parts)
                    and any(kinds[p] == "L" and high in pins_of[p] for p in parts)
                    and any(kinds[p] == "R" and low in pins_of[p] for p in parts)):
                stages.append(Stage("freewheel", link))
                stages.extend(_output_stages(parts, kinds, pins_of, mids, supplies))
                link = []
                break
    if link:
        stages.append(Stage("dc_source" if all(p in supplies for p in link) else
                            "load" if all(kinds[p] in LOAD_KINDS | {"I"} for p in link) else "dc_link", link))

    def dc_dc(members, sides):
        """Boost/Buck stage between two buses: one leg whose inductor runs from its
        midpoint to another bridge's rail. None when the leg is anything else."""
        if len(members) != 1 or len(sides) != 1:
            return None
        upper, lower, high, mid, low = members[0]
        side = groups[next(iter(sides))]
        if not side or not all(kinds[p] == "L" and mid in pins_of[p] and
                               set(pins_of[p]) - {mid} and set(pins_of[p]) - {mid} <= rails - {high, low}
                               for p in side):
            return None
        active = [kinds[p] in SWITCHES for p in (upper, lower)]
        return {(False, True): "boost", (True, False): "buck"}.get(tuple(active), "dcdc"), side

    for switches_, sides, count, members in outputs:
        stage = dc_dc(members, sides)
        if stage:
            used.update(sides)
            stages.append(Stage(stage[0], [*stage[1], *switches_], {"legs": 1}))
            continue
        key = {3: "inverter3", 2: "hbridge", 1: "halfbridge"}.get(count, "bridge")
        evidence = {"legs": count}
        modulators, carriers = drives
        if count > 1 and not (count == 3 and any(set(switches_) <= driven for driven in modulators)):
            # Two interleaved legs beside a return leg (a line-frequency leg) are no three-phase bridge.
            met = _meeting([leg[3] for leg in members], {p for side in sides for p in groups[side]}, kinds, nets, rails)
            if met == "unsure" and _interleaved_drive(members, carriers):
                met = "dc"
                evidence["by_carriers"] = True
            key = {"dc": "interleaved", "unsure": "bridge", "part": "bridge"}.get(met, key)
            if met == "unsure":
                evidence["unsure"] = True
        stages.append(Stage(key, switches_, evidence))
        for side in sorted(sides - used, key=str):
            used.add(side)
            stages.extend(_output_stages(groups[side], kinds, pins_of, mids, supplies))
    return [s for s in stages if s.members]


def _output_stages(parts, kinds, pins_of, mids, supplies):
    if any(kinds[p] == "transformer" for p in parts):
        return _isolation(parts, kinds, pins_of, mids, supplies)
    if any(p in supplies for p in parts):
        # A DC source on the legs' side (boost type): the source, what is in line with it and its inductors are the input.
        line = {q for p in parts if p in supplies for q in supplies[p][0]}
        front = [p for p in parts if p in supplies or p in line or kinds[p] == "L"]
        return [Stage("input", front),
                *_output_stages([p for p in parts if p not in front], kinds, pins_of, mids, supplies)]
    grid = any(kinds[p] in AC_SOURCES for p in parts)
    rest = [p for p in parts if kinds[p] not in FILTER_KINDS]
    if not grid and not any(kinds[p] in LOAD_KINDS | {"I"} for p in rest):
        rest = []
    passive = [p for p in parts if p not in rest]
    out = []
    has_l = any(kinds[p] == "L" for p in passive)
    has_c = any(kinds[p] == "C" for p in passive)
    key = "lc_filter" if has_l and has_c else "l_filter" if has_l else "c_filter" if has_c else None
    if key:
        out.append(Stage(key, passive))
    if rest:
        key = "grid" if grid else "motor" if any(kinds[p] == "pmsm" for p in rest) else "load"
        out.append(Stage(key, rest))
    return out


def _isolation(parts, kinds, pins_of, mids, supplies):
    """Split an isolated stage at its transformer windings.

    Inductors across a winding (magnetising) join the transformer. The networks
    left on a bridge midpoint are the tank or series inductor; the rest, away
    from every bridge, is the output rectifier with its filter, then the load."""
    core = [p for p in parts if kinds[p] == "transformer"]
    windings = {n for p in core for n in pins_of[p]}
    core += [p for p in parts if kinds[p] == "L" and p not in core and set(pins_of[p]) <= windings]
    rest = [p for p in parts if p not in core]
    parent = {p: p for p in rest}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    by_net = defaultdict(list)
    for p in rest:
        for net in pins_of[p]:
            by_net[net].append(p)
    for group in by_net.values():
        for other in group[1:]:
            parent[find(other)] = find(group[0])
    networks = defaultdict(list)
    for p in rest:
        networks[find(p)].append(p)
    front, back = [], []
    for group in networks.values():
        if any(set(pins_of[p]) & mids for p in group):
            has_l = any(kinds[p] == "L" for p in group)
            has_c = any(kinds[p] == "C" for p in group)
            key = "resonant_tank" if has_l and has_c else "series_inductor" if has_l else "blocking_capacitor" if has_c else "bridge"
            front.append(Stage(key, group))
        else:
            loads = [p for p in group if kinds[p] in LOAD_KINDS or kinds[p] == "I" and p not in supplies]
            rectifier = [p for p in group if p not in loads]
            if any(kinds[p] in RECTIFIERS | SWITCHES for p in rectifier):
                back.append(Stage("output_rectifier", rectifier))
                back.extend([Stage("load", loads)] if loads else [])
            else:
                back.extend(_output_stages(group, kinds, pins_of, mids, supplies))
    return [*front, Stage("transformer", core), *back]


# Neighbouring stages alternate light and dark print tints, so every pair of
# neighbours differs by more than the export check's grey step (0.08) in black and white.
STAGE_FILLS = ("blue", "yellow", "purple", "green", "teal", "orange", "red")
# The last entry is a secondary-side rectifier, which may stay unframed.
BRIDGES = ("pfc", "rectifier", "inverter3", "hbridge", "halfbridge", "bridge", "interleaved",
           "boost", "buck", "dcdc", "main_switch", "primary_switches", "output_rectifier")
# Layout units of paper left between two neighbouring frames, so each tint reads as its own block.
FRAME_GAP = 0.06
TITLE_POSITIONS = ("above", "below", "inside")
# Layout units of tint kept beyond the outermost connection point of a stage's parts.
PIN_MARGIN = 0.2
# Frames further apart than this (layout units) are separate parts of the figure, not neighbours.
ADJACENT = 2.0
# Layout units two neighbouring frames may grow toward each other to even their gap;
# a wider gap is evened by moving the parts (stage_frames), never by swelling the tint.
GAP_TOLERANCE = 0.25
# Layout units of tint left, on both sides together, beside labels that were moved apart to make room for two frames.
ROOM_PAD = 0.1
# Layout units a frame may grow over blank paper to stand level with its row, where the row has two storeys.
BLANK_GROWTH = 1.0
# Layout units by which the connection points of two stages standing one over the other may pass each other.
STACK_OVERLAP = 0.5


def _system(stages) -> str | None:
    """None when frames would explain the circuit, else why they are left out."""
    if len(stages) < 2:
        return "未找到两个以上可区分的功率级"
    power = [s for s in stages if s.key in BRIDGES or s.key == "transformer"]
    multi_leg = any(s.evidence.get("legs", 0) >= 2 for s in power)
    if not (multi_leg or len(power) >= 2):
        return "单个桥臂的直流变换器各元件本身就是一级，不加分级框"
    return None


def _split(stages, kinds):
    """A resistor directly across a DC bus is that bus's load, not part of the link."""
    out = []
    for s in stages:
        if s.key == "dc_link":
            loads = [p for p in s.members if kinds[p] in LOAD_KINDS]
            rest = [p for p in s.members if p not in loads]
            out.extend([Stage("dc_link", rest)] if rest else [])
            out.extend([Stage("load", loads)] if loads else [])
        else:
            out.append(s)
    return out


def _walls(layout, report, scale):
    """Wire runs and junction dots a frame edge keeps clear of, per edge axis.

    axis 0 (vertical edges): (x, y_lo, y_hi, clearance); axis 1: (y, x_lo, x_hi,
    clearance); layout units, using the same clearances the drawing check warns at."""
    from .validate import REGION_DOT_CLEAR, REGION_WIRE_CLEAR
    walls = {0: [], 1: []}
    for wire in layout.wires:
        for (ax, ay), (bx, by) in zip(wire, wire[1:]):
            if abs(ax - bx) < 1e-9:
                walls[0].append((ax, min(ay, by), max(ay, by), REGION_WIRE_CLEAR / scale.x))
            elif abs(ay - by) < 1e-9:
                walls[1].append((ay, min(ax, bx), max(ax, bx), REGION_WIRE_CLEAR / scale.y))
    for x, y in report.junctions:
        walls[0].append((x, y, y, REGION_DOT_CLEAR / scale.x))
        walls[1].append((y, x, x, REGION_DOT_CLEAR / scale.y))
    return walls


def _free(lo, hi, cross, walls):
    """The widest stretch of (lo, hi) at least a clearance away from every wall
    crossing it, as (start, end); the whole gap when nothing runs through it."""
    cuts = sorted((c - k, c + k) for c, a, b, k in walls
                  if a <= cross[1] and cross[0] <= b and lo - k < c < hi + k)
    best, start = (lo, lo), lo
    for a, b in cuts:
        if a > start and a - start > best[1] - best[0]:
            best = (start, min(a, hi))
        start = max(start, b)
    if hi > start and hi - start > best[1] - best[0]:
        best = (start, hi)
    return best


def _span(box, axis):
    return (box.x0, box.x1) if axis == 0 else (box.y0, box.y1)


def _neighbours(frames, order):
    """(axis, i, j) for frames side by side in one row (axis 0, i left of j) or
    stacked in one column (axis 1, i below j), facing each other with no third
    frame between them and at most ADJACENT apart."""
    out = []
    for axis in (0, 1):
        for i in order:
            for j in order:
                a, b = _span(frames[i], axis), _span(frames[j], axis)
                ca, cb = _span(frames[i], 1 - axis), _span(frames[j], 1 - axis)
                if i == j or not (ca[0] < cb[1] and cb[0] < ca[1]) or not -1e-9 <= b[0] - a[1] <= ADJACENT:
                    continue
                if any(k not in (i, j) and a[1] - 1e-9 <= _span(frames[k], axis)[0] and
                       _span(frames[k], axis)[1] <= b[0] + 1e-9 and
                       _span(frames[k], 1 - axis)[0] < min(ca[1], cb[1]) and
                       max(ca[0], cb[0]) < _span(frames[k], 1 - axis)[1] for k in order):
                    continue
                out.append((axis, i, j))
    return out


def _gap(frames, pair):
    axis, i, j = pair
    return _span(frames[j], axis)[0] - _span(frames[i], axis)[1]


def _true_up(frames, order, clear):
    """Close a gap only a little wider than 2*FRAME_GAP by growing the two frames
    toward each other (GAP_TOLERANCE at most), so near-equal gaps print equal.

    Only side-by-side frames grow: their tops and bottoms stay shared with the
    row. A wider gap is left as it is; stage_frames evens it by moving the parts."""
    from .geometry import Box
    goal = 2*FRAME_GAP
    for pair in _neighbours(frames, order):
        axis, i, j = pair
        extra = _gap(frames, pair) - goal
        if axis != 0 or not 1e-6 < extra <= GAP_TOLERANCE:
            continue
        a, b = frames[i], frames[j]
        others = [frames[k] for k in order if k not in (i, j)]

        def crowds(box, side, old):
            """Growing to ``box`` would bring it closer than one gap to a third frame on that side."""
            return any(o.y0 < box.y1 and box.y0 < o.y1 and
                       (-1e-9 <= o.x0 - old.x1 and o.x0 - box.x1 < goal - 1e-6 if side == "right" else
                        -1e-9 <= old.x0 - o.x1 and box.x0 - o.x1 < goal - 1e-6) for o in others)

        for part in (extra/2, extra, 0.0):
            left = Box(a.x0, a.y0, a.x1 + part, a.y1)
            right = Box(b.x0 - (extra - part), b.y0, b.x1, b.y1)
            if (clear(i, left) and clear(j, right) and not (part and crowds(left, "right", a))
                    and not (extra - part and crowds(right, "left", b))
                    and not any(box.overlaps(o) for box in (left, right) for o in others)):
                frames[i], frames[j] = left, right
                break


def _open_up(frames, order, core, fits):
    """Widen a gap narrower than 2*FRAME_GAP between frames standing one over the other, as far as both still
    cover core[i] (their ink and connection points); fits(i, box) rejects an edge along a wire."""
    from .geometry import Box
    goal = 2*FRAME_GAP
    for pair in _neighbours(frames, order):
        axis, i, j = pair
        short = goal - _gap(frames, pair)
        if axis != 1 or short <= 1e-6:
            continue
        a, b = frames[i], frames[j]
        for part in (short/2, 0.0, short):
            low, high = Box(a.x0, a.y0, a.x1, a.y1 - part), Box(b.x0, b.y0 + short - part, b.x1, b.y1)
            if (low.y1 >= core[i].y1 and high.y0 <= core[j].y0
                    and (not part or fits(i, low)) and (part == short or fits(j, high))):
                frames[i], frames[j] = low, high
                break


def _level(frames, order, core, fits):
    """Give the lower edges (then the upper edges) that nearly agree one height, so a row reads as a row."""
    from .geometry import Box
    for top in (False, True):
        left = list(order)
        while left:
            edge = lambda i: frames[i].y1 if top else frames[i].y0
            near = [i for i in left if abs(edge(i) - edge(left[0])) <= PIN_MARGIN]
            left = [i for i in left if i not in near]
            for v in sorted({edge(i) for i in near}, reverse=top):
                boxes = {i: Box(frames[i].x0, frames[i].y0 if top else v, frames[i].x1, v if top else frames[i].y1) for i in near}
                if all((b.y1 >= core[i].y1 if top else b.y0 <= core[i].y0) and (b == frames[i] or fits(i, b))
                       and not any(k != i and k not in near and _too_close(b, frames[k], frames[i]) for k in order)
                       for i, b in boxes.items()):
                    for i, b in boxes.items():
                        frames[i] = b
                    break


def _line_up(frames, order, fits):
    """Grow a frame's top or bottom to that of the frame beside it (BLANK_GROWTH at most) where that is free."""
    from .geometry import Box
    beside = [(i, j) for axis, i, j in _neighbours(frames, order) if axis == 0]
    for i, j in [*beside, *((j, i) for i, j in beside)]:
        for top in (True, False):
            a, b = frames[i], frames[j]
            by = b.y1 - a.y1 if top else a.y0 - b.y0
            box = Box(a.x0, a.y0, a.x1, b.y1) if top else Box(a.x0, b.y0, a.x1, a.y1)
            if 1e-6 < by <= BLANK_GROWTH and fits(i, box) and not any(k != i and _too_close(box, frames[k], a) for k in order):
                frames[i] = box


def _too_close(box, other, old):
    """Whether ``box`` overlaps ``other`` or stands nearer than one gap over or under it, and nearer than ``old`` did."""
    if box.overlaps(other):
        return True
    if not (box.x0 < other.x1 and other.x0 < box.x1):
        return False
    apart = lambda b: max(other.y0 - b.y1, b.y0 - other.y1)
    return apart(box) < min(2*FRAME_GAP, apart(old)) - 1e-6


def _edge_hits(box, walls):
    """Edges of box ("left", "right", "bottom", "top") lying on or too close to a wall
    (a parallel wire run or a junction dot) that the edge spans."""
    out = []
    for edge, axis, value, (lo, hi) in (("left", 0, box.x0, (box.y0, box.y1)), ("right", 0, box.x1, (box.y0, box.y1)),
                                        ("bottom", 1, box.y0, (box.x0, box.x1)), ("top", 1, box.y1, (box.x0, box.x1))):
        if any(a <= hi and lo <= b and abs(c - value) < k - 1e-9 for c, a, b, k in walls.get(axis, ())):
            out.append(edge)
    return out


def _off_walls(frames, order, walls, inner, clear, each_edge=False):
    """Move a frame edge that lies along a wire or past a junction dot clear of it:
    outward first, taking the dot or wire into the tint (left in the gap it would force
    the gap wider than the others), while the frame stays clear of other parts and
    frames; else inward while the frame still covers inner[i] (its parts and their
    connection points). each_edge judges the edges one by one, so a frame that is tight on
    one side can still give way on another."""
    from .geometry import Box
    for i in order:
        stuck = set()           # edges that cannot move; the others still may
        for _ in range(4):
            hits = [e for e in _edge_hits(frames[i], walls) if e not in stuck]
            if not hits:
                break
            edge = hits[0]
            axis = 0 if edge in ("left", "right") else 1
            box = frames[i]
            value = {"left": box.x0, "right": box.x1, "bottom": box.y0, "top": box.y1}[edge]
            lo, hi = (box.y0, box.y1) if axis == 0 else (box.x0, box.x1)
            blocking = [(c, k) for c, a, b, k in walls.get(axis, ()) if a <= hi and lo <= b and abs(c - value) < k]
            inward = 1 if edge in ("left", "bottom") else -1
            options = []
            for sign in (-inward, inward):
                v = value
                for _ in range(6):   # step past every wall in the way
                    near = [(c, k) for c, a, b, k in walls.get(axis, ()) if a <= hi and lo <= b and abs(c - v) < k]
                    if not near:
                        break
                    v = (max(c + k for c, k in near) if sign > 0 else min(c - k for c, k in near)) + sign*1e-3
                moved = {"left": Box(v, box.y0, box.x1, box.y1), "right": Box(box.x0, box.y0, v, box.y1),
                         "bottom": Box(box.x0, v, box.x1, box.y1), "top": Box(box.x0, box.y0, box.x1, v)}[edge]
                covers = {"left": moved.x0 <= inner[i].x0 + 1e-9, "right": moved.x1 >= inner[i].x1 - 1e-9,
                          "bottom": moved.y0 <= inner[i].y0 + 1e-9, "top": moved.y1 >= inner[i].y1 - 1e-9}
                covers = covers[edge] if each_edge else all(covers.values())
                free = clear(i, moved) and not any(moved.overlaps(frames[k]) for k in order if k != i)
                if covers and free and edge not in _edge_hits(moved, walls):
                    options.append(moved)
            if options:
                frames[i] = options[0]
            elif each_edge:
                stuck.add(edge)
            else:
                break


def _fit_frames(layout, report, scale, prof, groups, name):
    """Frames hugging each group of parts: the parts' ink and connection points plus
    PIN_MARGIN, neighbours sharing the ink gap where padded frames would overlap, and
    one top and bottom per row so the titles line up. Returns (frames, keep, order,
    notes); name(i) names group i in a note."""
    from .geometry import REGION_FIT_PAD, Box, footprint

    def ink(parts, pad=0.0):
        boxes = [b for p in parts for b in [*prints[p].bodies, *prints[p].labels]]
        boxes += [prints[p].extra["source_wave"]["box"] for p in parts if "source_wave" in prints[p].extra]
        return Box(min(b.x0 for b in boxes)/scale.x - pad, min(b.y0 for b in boxes)/scale.y - pad,
                   max(b.x1 for b in boxes)/scale.x + pad, max(b.y1 for b in boxes)/scale.y + pad)

    frames, tight, notes = [], [], []
    prints = {e.id: footprint(e, scale, prof) for e in layout.elements}
    pins = {e.id: list(e.pins.values()) for e in layout.elements}
    owners = defaultdict(set)
    for key, net in report.nets.items():
        owners[net].add(key.rpartition(".")[0])
    for members in groups:
        # The members' ink with the frame padding, not snapped to the fit grid, so a
        # frame follows its parts when stage_frames moves them by a small step.
        fit = ink(members, REGION_FIT_PAD)
        # A node only this stage's parts touch (such as a star point) belongs to the
        # stage, and so do its wires.
        members = set(members)
        own = [pt for wire, net in zip(layout.wires, report.wire_nets) if owners[net] <= members for pt in wire]
        # The frame also clears the members' own connection points, so a bus wire
        # runs inside the tint instead of along its edge.
        xs = [pt[0] for p in members for pt in pins[p]] + [pt[0] for pt in own]
        ys = [pt[1] for p in members for pt in pins[p]] + [pt[1] for pt in own]
        frames.append(Box(min(fit.x0, min(xs) - PIN_MARGIN), min(fit.y0, min(ys) - PIN_MARGIN),
                          max(fit.x1, max(xs) + PIN_MARGIN), max(fit.y1, max(ys) + PIN_MARGIN)))
        box = ink(members)
        if own:
            box = Box(min(box.x0, *(pt[0] for pt in own)), min(box.y0, *(pt[1] for pt in own)),
                      max(box.x1, *(pt[0] for pt in own)), max(box.y1, *(pt[1] for pt in own)))
        tight.append(box)
    keep = [True]*len(groups)

    def border(low, high):
        """The height where a stage meets the one over it: midway between their inks, unless that leaves a
        connection point of one on or past its frame's edge while there is room between the points too."""
        lo, hi = tight[low].y1, tight[high].y0
        edge, gap = (lo + hi)/2, min(FRAME_GAP, (hi - lo)/2)
        lo = max([lo, *(pt[1] for p in groups[low] for pt in pins[p])])
        hi = min([hi, *(pt[1] for p in groups[high] for pt in pins[p])])
        if hi - lo > 2*FRAME_GAP and (edge - gap < lo + FRAME_GAP or edge + gap > hi - FRAME_GAP):
            edge = (lo + hi)/2
        return edge, gap

    def stacked(i, j):
        """Whether one stage really stands over the other: a part standing beside the other stage has leads
        running past it, and a frame cut off between the two symbols would leave those leads out."""
        (a, b), (c, d) = ((min(ys), max(ys)) for ys in ([pt[1] for p in groups[k] for pt in pins[p]] for k in (i, j)))
        return min(b, d) - max(a, c) <= STACK_OVERLAP

    # Neighbours share the gap between their inks instead of overlapping padded frames.
    for i in range(len(groups)):
        for j in range(i+1, len(groups)):
            a, b = frames[i], frames[j]
            if not (keep[i] and keep[j] and a.overlaps(b)):
                continue
            ta, tb = tight[i], tight[j]
            if ta.x1 <= tb.x0 or tb.x1 <= ta.x0:
                left, right = (i, j) if ta.x1 <= tb.x0 else (j, i)
                edge = (tight[left].x1 + tight[right].x0)/2
                gap = min(FRAME_GAP, (tight[right].x0 - tight[left].x1)/2)
                frames[left] = Box(frames[left].x0, frames[left].y0, edge - gap, frames[left].y1)
                frames[right] = Box(edge + gap, frames[right].y0, frames[right].x1, frames[right].y1)
            elif (ta.y1 <= tb.y0 or tb.y1 <= ta.y0) and stacked(i, j):
                low, high = (i, j) if ta.y1 <= tb.y0 else (j, i)
                edge, gap = border(low, high)
                frames[low] = Box(frames[low].x0, frames[low].y0, frames[low].x1, edge - gap)
                frames[high] = Box(frames[high].x0, edge + gap, frames[high].x1, frames[high].y1)
            else:
                keep[j] = False
                notes.append(f"{name(j)} 与 {name(i)} 的元件交错，未单独加框")
    others = {p: [b for b in [*fp.bodies, *fp.labels]] for p, fp in prints.items()}

    def clear(box, members):
        scaled = Box(box.x0*scale.x, box.y0*scale.y, box.x1*scale.x, box.y1*scale.y)
        return not any(scaled.overlaps(b) for p, boxes in others.items() if p not in members for b in boxes)

    # Frames in one row share their top and bottom edges so the titles line up.
    order = [i for i in range(len(groups)) if keep[i]]
    # Where a stage stands over another the row has two storeys. A frame then takes the full height only
    # to reach a wire of its column; otherwise it stays level with the upper (or lower) storey.
    storeys = any(axis == 1 for axis, _, _ in _neighbours(frames, order))

    def reaches(i, lo, hi):
        """Whether a wire or a part lies in frame i's column between two heights."""
        box = frames[i]
        strip = Box(box.x0*scale.x, lo*scale.y, box.x1*scale.x, hi*scale.y)
        return (any(max(min(a[0], b[0]), box.x0) < min(max(a[0], b[0]), box.x1) + 1e-9 and
                    max(min(a[1], b[1]), lo) <= min(max(a[1], b[1]), hi)
                    for wire in layout.wires for a, b in zip(wire, wire[1:]))
                or any(strip.overlaps(b) for p, boxes in others.items() if p not in groups[i] for b in boxes))
    for i in order:
        row = [j for j in order if frames[j].y0 < frames[i].y1 and frames[i].y0 < frames[j].y1]
        top, bottom = max(frames[j].y1 for j in row), min(frames[j].y0 for j in row)
        if storeys:
            level = lambda edges, own: max((e for e in edges if abs(e - own) <= BLANK_GROWTH), key=lambda e: abs(e - own))
            if not reaches(i, frames[i].y1, top):
                top = level([frames[j].y1 for j in row if frames[j].y1 >= frames[i].y1], frames[i].y1)
            if not reaches(i, bottom, frames[i].y0):
                bottom = level([frames[j].y0 for j in row if frames[j].y0 <= frames[i].y0], frames[i].y0)
        # Both edges, else the one with room: a stage standing over another shares the row's top only.
        for low, high in ((bottom, top), (frames[i].y0, top), (bottom, frames[i].y1)):
            tall = Box(frames[i].x0, low, frames[i].x1, high)
            if clear(tall, groups[i]) and not any(tall.overlaps(frames[j]) for j in order if j != i):
                frames[i] = tall
                break
    # A frame that cannot grow to its row's top or bottom (another part's ink is in
    # the way) pulls the row in instead, as far as every frame still covers its parts.
    reach = [(min([tight[i].y0, *(pt[1] for p in g for pt in pins[p])]),
              max([tight[i].y1, *(pt[1] for p in g for pt in pins[p])])) for i, g in enumerate(groups)]
    for i in order:
        row = [j for j in order if frames[j].y0 < frames[i].y1 and frames[i].y0 < frames[j].y1]
        top, bottom = min(frames[j].y1 for j in row), max(frames[j].y0 for j in row)
        if all(top >= reach[j][1] + PIN_MARGIN/2 for j in row):
            for j in row:
                frames[j] = Box(frames[j].x0, frames[j].y0, frames[j].x1, top)
        if all(bottom <= reach[j][0] - PIN_MARGIN/2 for j in row):
            for j in row:
                frames[j] = Box(frames[j].x0, bottom, frames[j].x1, frames[j].y1)
    walls = _walls(layout, report, scale)
    inner = []
    for i, g in enumerate(groups):
        xs = [pt[0] for p in g for pt in pins[p]]
        ys = [pt[1] for p in g for pt in pins[p]]
        inner.append(Box(min([tight[i].x0, *xs]) - PIN_MARGIN/2, min([tight[i].y0, *ys]) - PIN_MARGIN/2,
                         max([tight[i].x1, *xs]) + PIN_MARGIN/2, max([tight[i].y1, *ys]) + PIN_MARGIN/2))
    _off_walls(frames, order, walls, inner, lambda i, box: clear(box, groups[i]), each_edge=storeys)
    fits = lambda i, box: clear(box, groups[i]) and not _edge_hits(box, walls)
    if storeys:
        # What a frame may not give up: its parts' ink and the connection points it holds (a node shared with the
        # stage above or below lies in one of the two frames only).
        core = []
        for i, g in enumerate(groups):
            held = [pt[1] for p in g for pt in pins[p] if frames[i].y0 < pt[1] < frames[i].y1]
            core.append(Box(tight[i].x0, min([tight[i].y0, *(y - PIN_MARGIN/4 for y in held)]),
                            tight[i].x1, max([tight[i].y1, *(y + PIN_MARGIN/4 for y in held)])))
        _level(frames, order, core, fits)
        _open_up(frames, order, core, fits)
        _level(frames, order, core, fits)
        _line_up(frames, order, fits)
    _true_up(frames, order, fits)
    return frames, keep, order, notes


# the checker's sentence about a frame -> why the frame is left out, for the notes
FRAME_TROUBLE = (
    (r"the edge of “(.+?)” runs through the symbol of (\S+?);.*", r"“\1”的框边会穿过 \2 的符号"),
    (r"(\S+) sits inside “(.+?)” but is not in its members.*", r"\1 会落在“\2”的框里，却不属于这一级"),
    (r"the frame of “(.+?)” cuts the lead from (.+?) before its first bend.*", r"“\1”的框边会在第一个拐弯前截断引线（\2）"),
    (r"label of “(.+?)” is crossed by .*", r"“\1”的标题会压在导线上"),
    (r"label of (\S+) overlaps label of “(.+?)”.*", r"“\2”的标题会压到 \1 的名字"),
    (r"label of “(.+?)” overlaps label of (\S+?)\W*$", r"“\1”的标题会压到 \2 的名字"),
    (r"label of “(.+?)” overlaps text .*", r"“\1”的标题会压到图中文字"),
)


def _in_words(message: str) -> str:
    for pattern, said in FRAME_TROUBLE:
        if m := re.fullmatch(pattern, message, re.S):
            return re.sub(r" \([\d.]+ cm outside\)", "", m.expand(said))
    return message


def stage_regions(raw, profile, lang, title_pt=None, groups=None):
    """Return (regions, evidence) framing each stage; ([], evidence with reason) when not applicable.

    title_pt is the type size the titles will print at (a composition's caption size);
    the frames are checked against it. groups, when given, replaces the stage search:
    a list of {"members": [element IDs], "label": title, optional "fill"/"border"}."""
    from collections import Counter
    from .figure_candidates import _nets
    from .figure_style import paper_profile
    from .frame_fit import HOUSE_LOOK
    from .geometry import region_label_box, region_rect
    from .layout import Layout
    from .profiles import get_profile
    from .regions import parse_region

    if raw.get("modules"):
        return [], {"status": "skipped", "reason": "模块工程由模块总览与详图表达，不加分级框"}
    try:
        _, report, _ = _nets(raw, profile)
    except ValueError as exc:
        return [], {"status": "skipped", "reason": str(exc)}
    if not report.ok:
        return [], {"status": "skipped", "reason": "电路校验未通过"}
    kinds = {e["id"]: e["kind"] for e in raw["elements"]}
    if groups is None:
        stages = _split(find_stages(raw["elements"], report.nets, bridge_drives(raw)), kinds)
        reason = _system(stages)
        if reason:
            return [], {"status": "skipped", "reason": reason,
                        "stages": [{"key": s.key, "members": s.members} for s in stages]}
        # Several isolated outputs are numbered in the order they were found.
        names = [title(s.key, lang) + (f" {s.evidence['output']}" if "output" in s.evidence else "") for s in stages]
        looks = [{} for _ in stages]
    else:
        stages = [Stage("group", list(g["members"])) for g in groups]
        names = [str(g.get("label", "")) for g in groups]
        looks = [{k: g[k] for k in ("fill", "border") if k in g} for g in groups]
    layout = Layout.from_dict(raw)
    scale = report.scale
    prof = paper_profile(get_profile(profile), raw)

    frames, keep, order, notes = _fit_frames(layout, report, scale, prof, [s.members for s in stages],
                                             lambda i: names[i])
    existing = Counter((x.code, x.message) for x in report.issues)
    fills = cycle(STAGE_FILLS)
    regions = []
    # Tints and numbers follow the drawing from left to right, top to bottom.
    for i in sorted(order, key=lambda i: (round(frames[i].x0, 3), -frames[i].y1)):
        s = stages[i]
        # What the converter feeds (load, motor, grid) takes a tint like any other stage.
        look = {"fill": next(fills), **HOUSE_LOOK, **looks[i]}
        regions.append({"id": f"paper-stage-{len(regions)+1}", "members": s.members,
                        "from": [round(frames[i].x0, 3), round(frames[i].y0, 3)],
                        "to": [round(frames[i].x1, 3), round(frames[i].y1, 3)],
                        "label": names[i], "label_pos": "above", **look})

    why = {}            # region id: what stood in the way when it was tried last

    def fits(candidate, alone=False):
        """``alone``: the last frame is the only new one, so what stands in the way is its own."""
        found = problem(candidate)
        if found and alone:
            why[candidate[-1]["id"]] = found
        return found is None

    def problem(candidate):
        """What these frames would clash with in the drawing, None when they fit."""
        if title_pt:
            candidate = [{**r, "size": title_pt} for r in candidate]
        drawn = [parse_region(r, n) for n, r in enumerate(candidate)]
        titles = [region_label_box(r, scale, prof, ink=True) for r in drawn]
        if any(box is not None and box.overlaps(region_rect(r, scale)) for n, box in enumerate(titles)
               for m, r in enumerate(drawn) if m != n):
            return "标题会压到相邻分区的底色"       # it would be hidden, or read as that stage's
        try:
            _, checked, _ = _nets({**raw, "regions": candidate}, profile)
        except ValueError as exc:
            return str(exc)
        new = Counter((x.code, x.message) for x in checked.issues) - existing
        if checked.ok and not new:
            return None
        # what concerns the frames themselves; a message names a frame by its place in the table, a reader by its title
        title = {r["id"]: r.get("label") for r in regions}
        titled = [re.sub(r"regions\[(\d+)\](?: \([\w-]+\))?", lambda m: f"“{title.get(candidate[int(m[1])].get('id'))}”"
                         if int(m[1]) < len(candidate) else m[0], message) for _, message in new]
        said = list(dict.fromkeys(_in_words(t) for t in titled if "“" in t or "regions[" in t)) or titled
        return "；".join(said[:2]) or "图的校验没过"

    def mix(first):
        """Every title at ``first`` or, where that clashes, at the next position that fits; None when a frame has none."""
        accepted = []
        for n, region in enumerate(regions):
            rest = [{**r, "label": ""} for r in regions[n+1:]]
            for position in (first, *(p for p in TITLE_POSITIONS if p != first)):
                trial = [*accepted, {**region, "label_pos": position}]
                if fits([*trial, *rest]):
                    accepted = trial
                    break
            else:
                return None
        return accepted

    # All titles take one position, so they read as one row; the position that keeps
    # the most frames wins. Where one stage stands over another no single position suits
    # both, and each frame takes the first that fits. Frames that still clash are left out.
    best = None
    for position in TITLE_POSITIONS:
        # All at once first: a lead that links two stages is judged against both of their frames.
        accepted = [{**region, "label_pos": position} for region in regions]
        if not fits(accepted):
            accepted = []
            for region in regions:
                trial = [*accepted, {**region, "label_pos": position}]
                if fits(trial, alone=True):
                    accepted = trial
        if best is None or len(accepted) > len(best):
            best = accepted
        if len(accepted) == len(regions):
            break
    if len(best) < len(regions):
        # Titles in different places only when that gives the whole circuit its frames.
        mixed = (mix(position) for position in TITLE_POSITIONS[:2])
        best = next((m for m in mixed if m and _whole(raw, m, profile)), best)
    kept = {r["id"] for r in best}
    notes += [f"{r['label']} 的框未加：{why.get(r['id']) or '和别的分区放不下'}" for r in regions if r["id"] not in kept]
    notes += [f"{'、'.join(s.members)} 的各相汇合点既像直流输出，也像负载星点，看接线分不清，级名用“{names[i]}”；"
              "知道用途时直接改这个分区的标题" for i, s in enumerate(stages) if s.evidence.get("unsure")]
    # Three phase references could be compared with spread carriers too, so the name says what it rests on.
    notes += [f"{'、'.join(s.members)} 的各相汇合点既像直流输出，也像负载星点，因各桥臂的载波在一个周期里均匀错开，"
              f"级名用“{names[i]}”；若是三相逆变，直接改这个分区的标题" for i, s in enumerate(stages) if s.evidence.get("by_carriers")]
    regions = best
    evidence = {"stages": [{"key": s.key, "title": names[i], "members": s.members} for i, s in enumerate(stages)],
                "notes": notes}
    if groups is not None:
        return regions, {"status": "framed" if regions else "skipped", **evidence}
    framed = {r["members"][0] for r in regions}
    # A converter split at its transformer reads only as a whole: input, clamp, switch, transformer.
    split = any(s.key in ("main_switch", "primary_switches") for s in stages)
    needed = {s.members[0] for s in stages if s.key in BRIDGES[:-1] or split and s.key not in ("load", "core_reset")}
    if len(regions) < 2 or not needed <= framed:
        # One frame alone does not show how the stages connect, and frames that leave out
        # a switching bridge would describe only the parts around it.
        return [], {"status": "skipped", "reason": "能无冲突加框的功率级不足两个，或有开关桥无法加框", **evidence}
    return regions, {"status": "framed", **evidence}


def record_skipped_frames(composition, stages):
    """Keep the generator's reasons with the page that displays the power circuit."""
    if not stages or not any(p["kind"] == "circuit" for p in composition["subfigures"]):
        return
    notes = list(stages.get("notes", []))
    if stages.get("status") == "skipped" and stages.get("reason"):
        notes.insert(0, stages["reason"])
    if notes:
        composition["skipped_frames"] = notes
    elif stages.get("status") == "framed":
        composition.pop("skipped_frames", None)


def _gaps(regions):
    """[(axis, i, j, gap)] for neighbouring regions (indices into regions)."""
    from .geometry import Box
    frames = [Box(r["from"][0], r["from"][1], r["to"][0], r["to"][1]) for r in regions]
    order = list(range(len(regions)))
    return [(*pair, _gap(frames, pair)) for pair in _neighbours(frames, order)], frames


def _whole(raw, regions, profile) -> bool:
    """Whether every part (but an AC supply) stands in a frame and no frame edge runs through a label or a text."""
    framed = {p for r in regions for p in r["members"]}
    if any(e["kind"] not in ("port", *AC_SOURCES) and e["id"] not in framed for e in raw["elements"]):
        return False
    from .figure_candidates import _nets
    from .figure_style import paper_profile
    from .geometry import annotation_box, footprint
    from .layout import Layout
    from .profiles import get_profile
    layout, scale = Layout.from_dict(raw), _nets(raw, profile)[1].scale
    prof = paper_profile(get_profile(profile), raw)
    texts = [b for e in layout.elements for b in footprint(e, scale, prof).labels]
    texts += [annotation_box(a, scale, prof) for a in layout.annotations]
    for r in regions:
        (x0, y0), (x1, y1) = r["from"], r["to"]
        x0, x1, y0, y1 = x0*scale.x, x1*scale.x, y0*scale.y, y1*scale.y
        for b in texts:
            inside = b.x0 >= x0 - .01 and b.x1 <= x1 + .01 and b.y0 >= y0 - .01 and b.y1 <= y1 + .01
            if not inside and b.x0 < x1 - .01 and x0 + .01 < b.x1 and b.y0 < y1 - .01 and y0 + .01 < b.y1:
                return False
    return True


def _make_room(raw, profile, groups=None):
    """raw with columns or rows of parts moved apart where the labels of two stages reach into each other,
    so each stage can have a frame of its own; raw itself when nothing needs it or nothing can move.

    Only a gap between the stages' connection points is widened, and only when the connections stay
    and no check finding is added."""
    from collections import Counter
    from copy import deepcopy
    from .figure_candidates import _nets, _stretch
    from .figure_style import paper_profile
    from .geometry import footprint
    from .layout import Layout
    from .profiles import get_profile
    if raw.get("modules"):
        return raw, []
    try:
        nets, report, _ = _nets(raw, profile)
    except ValueError:
        return raw, []
    if not report.ok:
        return raw, []
    kinds = {e["id"]: e["kind"] for e in raw["elements"]}
    if groups is None:
        stages = _split(find_stages(raw["elements"], report.nets, bridge_drives(raw)), kinds)
        if _system(stages):
            return raw, []
        members, names = [s.members for s in stages], [s.key for s in stages]
    else:
        members, names = [list(g["members"]) for g in groups], [str(g.get("label", "")) for g in groups]
    prof = paper_profile(get_profile(profile), raw)
    existing = Counter((x.code, x.message) for x in report.issues)
    table, moved = raw, []
    for _ in range(len(members)):
        layout, scale = Layout.from_dict(table), report.scale
        prints = {e.id: footprint(e, scale, prof) for e in layout.elements}
        points = {e.id: list(e.pins.values()) for e in layout.elements}

        def reach(parts, axis):
            unit = (scale.x, scale.y)[axis]
            boxes = [_span(b, axis) for p in parts for b in [*prints[p].bodies, *prints[p].labels]]
            return min(lo for lo, _ in boxes)/unit, max(hi for _, hi in boxes)/unit

        def held(parts, axis):
            values = [pt[axis] for p in parts for pt in points[p]]
            return min(values), max(values)

        step = None
        for i in range(len(members)):
            for j in range(len(members)):
                if i == j or any(reach(members[i], k)[0] >= reach(members[j], k)[1]
                                 or reach(members[j], k)[0] >= reach(members[i], k)[1] for k in (0, 1)):
                    continue
                for axis in (0, 1):
                    before, after = held(members[i], axis)[1], held(members[j], axis)[0]
                    by = reach(members[i], axis)[1] - reach(members[j], axis)[0] + 2*FRAME_GAP + ROOM_PAD
                    if before < after and (step is None or by < step[0]):
                        step = by, axis, (before + after)/2, i, j
        if step is None:
            break
        by, axis, cut, i, j = step
        trial = deepcopy(table)
        try:
            _stretch(trial, "xy"[axis], round(cut, 4), round(by, 4))
            t_nets, t_report, _ = _nets(trial, profile)
        except ValueError:
            break
        if t_nets != nets or not t_report.ok or Counter((x.code, x.message) for x in t_report.issues) - existing:
            break
        table, report = trial, t_report
        moved.append({"axis": "xy"[axis], "between": [names[i], names[j]], "by": round(by, 3)})
    return table, moved


def stage_frames(raw, profile, lang, title_pt=None, groups=None):
    """Frame the stages (stage_regions) and give neighbouring frames one gap by moving
    whole columns of the drawing, never by growing the tints.

    Returns (table, regions, evidence). table is a copy of raw with parts moved, or raw
    itself when nothing moved; its connections and check findings are those of raw. A
    gap that cannot be evened (a part sits in it, or moving would add a check finding)
    keeps its width and is named in evidence["uneven"]."""
    from collections import Counter
    from copy import deepcopy
    from .figure_candidates import _nets, _stretch

    base = {**raw, "regions": []}
    apart, moved = _make_room(base, profile, groups)
    regions, evidence = stage_regions(apart, profile, lang, title_pt, groups)
    if moved:
        # Keep the wider drawing only when every stage then has its frame, every part stands in one and no text
        # is cut by an edge, and the drawing as it was had fewer frames.
        before, plain = stage_regions(base, profile, lang, title_pt, groups)
        if len(before) >= len(regions) or len(regions) < len(evidence["stages"]) or not _whole(apart, regions, profile):
            apart, moved, regions, evidence = base, [], before, plain
    if not regions:
        return raw, regions, evidence
    base = apart
    try:
        nets, report, _ = _nets(base, profile)
    except ValueError:
        return raw, regions, evidence
    existing = Counter((x.code, x.message) for x in report.issues)
    goal = 2*FRAME_GAP
    table = base
    for _ in range(3):
        pairs, frames = _gaps(regions)
        changed, cuts = False, []
        before = table, list(moved), regions, evidence
        # Right to left (top to bottom), so a cut never shifts a gap still to be cut.
        for axis, i, j, gap in sorted(pairs, key=lambda p: -_span(frames[p[2]], p[0])[0]):
            by = goal - gap
            if abs(by) <= 1e-3:
                continue
            cut = (_span(frames[i], axis)[1] + _span(frames[j], axis)[0])/2
            if by < 0 and any(lo < cut < hi for lo, hi in (_span(f, axis) for f in frames)):
                continue            # narrowing here would squeeze the frame that stands over or under this gap
            if any(axis == k and abs(cut - at) < goal for k, at in cuts):
                continue            # one cut serves every pair that faces it; the next round sees what is left
            trial = deepcopy(table)
            try:
                _stretch(trial, "xy"[axis], round(cut, 4), round(by, 4))
                t_nets, t_report, _ = _nets(trial, profile)
            except ValueError:
                continue
            if t_nets != nets or not t_report.ok or (
                    Counter((x.code, x.message) for x in t_report.issues) - existing):
                continue
            table, changed = trial, True
            cuts.append((axis, cut))
            moved.append({"axis": "xy"[axis], "between": [regions[i]["label"], regions[j]["label"]],
                          "by": round(by, 3)})
        if not changed:
            break
        again, evidence = stage_regions(table, profile, lang, title_pt, groups)
        if len(again) != len(regions):
            # Moving cost a frame: keep the drawing as it was before this round.
            table, moved, regions, evidence = before
            break
        regions = again
    # The upper storey of a two-storey row: a frame held up by the one under it and a neighbour with nothing
    # under it can end a little apart. Raising the storey by the difference lets both end at one height.
    pairs, frames = _gaps(regions)
    lifts = [(frames[j].y0 - f.y0, (frames[i].y1 + frames[j].y0)/2, i, j) for axis, i, j, gap in pairs
             if axis == 1 and abs(gap - goal) <= 1e-3 for f in frames if 1e-3 < frames[j].y0 - f.y0 <= PIN_MARGIN]
    if lifts:
        by, cut, i, j = max(lifts)
        trial = deepcopy(table)
        try:
            _stretch(trial, "y", round(cut, 4), round(by, 4))
            t_nets, t_report, _ = _nets(trial, profile)
        except ValueError:
            t_report = None
        if t_report is not None and t_nets == nets and t_report.ok and not (
                Counter((x.code, x.message) for x in t_report.issues) - existing):
            again, proof = stage_regions(trial, profile, lang, title_pt, groups)
            uneven = lambda rs: sum(abs(g - goal) > 1e-3 for *_, g in _gaps(rs)[0])
            if len(again) == len(regions) and uneven(again) <= uneven(regions):
                moved.append({"axis": "y", "between": [regions[i]["label"], regions[j]["label"]], "by": round(by, 3)})
                table, regions, evidence = trial, again, proof
    pairs, _ = _gaps(regions)
    uneven = [f"{regions[i]['label']} 与 {regions[j]['label']} 间距 {gap:.2f}（其余 {goal:.2f}）"
              for _, i, j, gap in pairs if abs(gap - goal) > 1e-3]
    evidence = {**evidence, "moved": moved, "uneven": uneven}
    if not moved:
        return raw, regions, evidence
    out = deepcopy(table)
    out.pop("regions", None)
    if raw.get("regions"):
        out["regions"] = raw["regions"]
    return out, regions, evidence
