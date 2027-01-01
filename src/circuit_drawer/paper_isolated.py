"""Protection networks, and the stages of an isolated converter with single-ended switches.

``paper_stages`` finds stages from bridge legs: an upper and a lower switch meeting at a midpoint.
Two things break that reading:

1. The diode of an RCD clamp meets the main switch at its drain exactly as a leg's upper switch
   would, and the parts of an RC snubber look like a filter capacitor and a load. ``protection``
   finds both kinds of network first, so they are never taken for a power stage.
2. A flyback, forward or push-pull converter has no bridge leg on its primary side at all.
   ``single_ended`` splits it at the transformer instead.

Everything is read from the connections. A network is protection when no direct current can cross it
to the switch's other terminal: a boost output (diode, then capacitor and load to the return) has the
same parts as a clamp, but its load draws from the switch node. A converter that does not fit the
description (coupled inductors that do not isolate, a power diode with no known role) gives no
stages here, rather than a guess.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from .layout import EXTRA_WINDINGS, SWITCHES, branch_pins

DIODES = {"D", "scr"}
SOURCES = {"V", "I", "vac"}


@dataclass
class Protection:
    snubbers: dict[str, list[str]] = field(default_factory=dict)    # protected part (a switch, a diode, a transformer): parts
    clamps: list[tuple[str, list[str]]] = field(default_factory=list)      # (stage key, parts), each across a winding

    @property
    def parts(self) -> set[str]:
        return {p for group in self.snubbers.values() for p in group} | {p for _, group in self.clamps for p in group}


def _components(parts, pins_of, cut=()):
    """Lists of the parts joined through nets outside ``cut``."""
    parent = {p: p for p in parts}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    first = {}
    for p in parts:
        for net in pins_of[p]:
            if net not in cut:
                parent[find(p)] = find(first.setdefault(net, p))
    groups = defaultdict(list)
    for p in parts:
        groups[find(p)].append(p)
    return list(groups.values())


def _touch(group, pins_of):
    return {net for p in group for net in pins_of[p]}


def _conducts(group, kinds, pins_of, start, end) -> bool:
    """Whether direct current can cross the group from one net to the other (not through a capacitor)."""
    reached, before = {start}, None
    while reached != before:
        before = set(reached)
        for p in group:
            if kinds[p] != "C" and reached & set(pins_of[p]):
                reached |= set(pins_of[p])
    return end in reached


def _meets(parts, pins_of):
    """{net: the parts on it}"""
    meets = defaultdict(set)
    for p in parts:
        for net in pins_of[p]:
            meets[net].add(p)
    return meets


def _windings(part, pin_net):
    """Net pairs of a transformer's windings, a centre-tapped one as its two halves."""
    net = lambda pin: pin_net.get(f"{part}.{pin}")
    pairs = [(net("p1"), net("p2"))]
    pairs += [(net("s1"), net("sct")), (net("sct"), net("s2"))] if net("sct") is not None else [(net("s1"), net("s2"))]
    pairs += [(net(f"{w}a"), net(f"{w}b")) for w in EXTRA_WINDINGS]
    return [(a, b) for a, b in pairs if None not in (a, b) and a != b]        # a net may be number 0


def _driven_windings(kinds, pins_of, pin_net, ports):
    """(winding net pairs, inductors that belong to a core): one across a winding magnetises it, and one between
    a winding end and a switch, with nothing else on that end, is its leakage. A pair then ends at the switch."""
    cores = [p for p in kinds if kinds[p] == "transformer"]
    pairs = [pair for c in cores for pair in _windings(c, pin_net)]
    across = {p for p in kinds if kinds[p] == "L" and any(set(pins_of[p]) == set(pair) for pair in pairs)}
    meets = _meets(kinds, pins_of)
    leaks = {}
    for p in kinds:
        ends = pins_of[p]
        if kinds[p] == "L" and p not in across and len(set(ends)) == 2:
            for inner, outer in (ends, ends[::-1]):
                if (inner not in ports and any(inner in pair for pair in pairs) and meets[inner] <= {p, *cores, *across}
                        and any(kinds[q] in SWITCHES for q in meets[outer])):
                    leaks[inner] = outer, p
    pairs = [tuple(leaks[n][0] if n in leaks else n for n in pair) for pair in pairs]
    return [pair for pair in pairs if pair[0] != pair[1]], [*across, *(p for _, p in leaks.values())]


def protection(kinds, pins_of, pin_net, ports=frozenset()) -> Protection:
    """Snubbers across a switch, a diode or a winding, and clamps across the winding a switch drives.

    kinds: {part: kind}; pins_of: {part: [net of every pin that carries power]}; pin_net: {"part.pin": net};
    ports: nets with an open terminal, where something not drawn is connected."""
    found = Protection()
    parts = [p for p in kinds if pins_of[p]]
    cores = [p for p in parts if kinds[p] == "transformer"]
    devices = [p for p in parts if kinds[p] in SWITCHES | DIODES and len(set(pins_of[p])) == 2]
    devices.sort(key=lambda p: kinds[p] not in SWITCHES)            # of two parts in parallel, the switch is the one protected
    taken: set[str] = set()

    # Clamps: a rectifier or a switch from the driven end of the winding into a capacitor that returns to the
    # winding's other end (or, for an active clamp, to the switch's), with nothing drawing power from it.
    # The other end is where the converter is fed, so something else holds its voltage.
    meets = _meets(parts, pins_of)
    held = lambda net, group: net in ports or any(kinds[p] in SOURCES | {"C"} and p not in group for p in meets[net])
    for ends in _driven_windings(kinds, pins_of, pin_net, ports)[0]:
        for switch in devices:
            nodes = set(pins_of[switch])
            if kinds[switch] not in SWITCHES or switch in taken or len(nodes & set(ends)) != 1:
                continue
            node = next(iter(nodes & set(ends)))
            far, back = next(n for n in ends if n != node), next(n for n in nodes if n != node)
            for group in _components([p for p in parts if p != switch], pins_of, {node, far, back}):
                has, touch = [kinds[p] for p in group], _touch(group, pins_of)
                active = sum(k in SWITCHES for k in has)
                if (set(has) <= {"R", "C"} | DIODES | SWITCHES and "C" in has and node in touch and touch & {far, back}
                        and not taken & set(group) and not (touch - {node, far, back}) & ports and held(far, group)
                        and not _conducts(group, kinds, pins_of, node, back)
                        and (active == 1 or not active and DIODES & set(has) and "R" in has and far in touch
                             and _conducts(group, kinds, pins_of, node, far))):
                    found.clamps.append(("active_clamp" if active else "rcd_clamp", group))
                    taken |= set(group)

    # Snubbers: resistors and capacitors (a diode over the resistor allowed) across one device.
    def across(ends, others, need):
        for group in _components(others, pins_of, set(ends)):
            has = [kinds[p] for p in group]
            touch = _touch(group, pins_of)
            if (set(has) <= {"R", "C"} | DIODES and need <= set(has) and set(ends) <= touch and not (touch - set(ends)) & ports
                    and ("R" in has or len(group) == 1) and not _conducts(group, kinds, pins_of, *ends)):
                yield group

    for device in devices:
        if device in taken:
            continue
        ends = set(pins_of[device])
        # A source or a resistor straight across the device: these two nets are a supply or an output, and a
        # capacitor there belongs to it.
        if any(kinds[p] in SOURCES | {"R"} and set(pins_of[p]) == ends for p in parts):
            continue
        for group in across(ends, [p for p in parts if p != device], {"C"}):
            if not taken & set(group):
                found.snubbers.setdefault(device, []).extend(group)
                taken |= set(group)
    for core in cores:
        for ends in _windings(core, pin_net):
            for group in across(ends, [p for p in parts if p != core], {"R", "C"}):
                if not taken & set(group):
                    found.snubbers.setdefault(core, []).extend(group)
                    taken |= set(group)
    return found


def _sides(parts, cores, pins_of, pin_net):
    """(the networks joined by nothing but a transformer's core, the return net they share or None). A winding joins
    the parts at its two ends. (None, None) when the windings of a core are joined some other way: it does not isolate."""
    links = {p: pins_of[p] for p in parts if p not in cores}
    coils = {(c, k): pair for c in cores for k, pair in enumerate(_windings(c, pin_net))}

    def split(cut):
        groups = _components([*links, *coils], {**links, **coils}, cut)
        for c in cores:
            if sum(any(key in g for key in coils if key[0] == c) for g in groups) < 2:
                return None
        return [[p for p in g if p in links] for g in groups]

    whole = split(())
    if whole:
        return whole, None
    degree = defaultdict(int)
    for p in links:
        for net in set(pins_of[p]):
            degree[net] += 1
    for net in sorted(degree, key=lambda n: (-degree[n], str(n))):
        groups = split((net,))
        if groups:
            return groups, net
    return None, None


def _supply_nets(kinds, pins_of, pin_net, pairs, primary, switches, sense, nodes, legs):
    """(plus nets, minus nets) of the line that feeds the driven windings, from the converter back to its source, and
    those right at the converter.

    The switches' own direction says which side is plus; the line goes on through inductors, resistors and diodes in
    series, and ends at the source."""
    plus, minus = set(), set()
    for s in switches:
        high, low = (pin_net[f"{s}.{pin}"] for pin in branch_pins(kinds[s]))
        if kinds[s] == "pmos":
            high, low = low, high
        for pair in pairs:
            for node, far in (pair, pair[::-1]):
                if node in nodes and node == high:
                    plus.add(far)
                    minus.add(low)
                elif node in nodes and node == low:
                    plus.add(high)
                    minus.add(far)
    minus |= _touch([p for p in sense if set(pins_of[p]) & minus], pins_of)
    plus, minus = plus - nodes, minus - nodes
    sources = [p for p in primary if kinds[p] == "V"]
    line = [p for p in primary if kinds[p] in {"L", "R"} | DIODES and p not in legs]
    wound = {n for pair in pairs for n in pair}         # what hangs on a winding is not the supply's line

    def along(start, stop):
        reached, before = set(start), None
        while reached != before:
            before = set(reached)
            for p in line:
                if reached & set(pins_of[p]):
                    reached |= set(pins_of[p]) - stop - wound
        return reached
    return (along(plus, minus | nodes | {pin_net.get(f"{v}.a") for v in sources}),
            along(minus, plus | nodes | {pin_net.get(f"{v}.b") for v in sources}), plus, minus)


def _primary_diodes(kinds, pins_of, pin_net, ports, pairs, primary, switches, sense, nodes, legs):
    """({diode: "reset" | "input"} for the diodes off the switch nodes, whether a winding here feeds something else).

    1. reset: in series with a winding that no switch drives, the two together from the return to the plus of the
       supply, the diode pointing at the plus: the way the core's energy goes back.
    2. input: in the supply's own line, pointing from the source to the converter (reverse-polarity protection, one
       of several sources); or across the supply, blocking.

    A winding on this side that feeds parts of its own is an auxiliary supply, which has no stage here."""
    plus_line, minus_line, plus, minus = _supply_nets(kinds, pins_of, pin_net, pairs, primary, switches, sense, nodes, legs)
    idle = [pair for pair in pairs if not set(pair) & nodes]

    def apart(diode, source_net, converter_net, rail, cut):
        """The diode alone joins its source side to the converter's rail."""
        others = [p for p in primary if p not in switches and pins_of[p] != pins_of[diode]]
        groups = _components(others, pins_of, cut)
        side = lambda net: [p for g in groups for p in g if net in _touch(g, pins_of)]
        feeding, fed = side(source_net), side(converter_net)
        held = source_net in ports or any(kinds[p] in SOURCES or p in legs for p in feeding)
        return held and not rail & ({source_net} | _touch(feeding, pins_of) - cut) and bool(rail & ({converter_net} | _touch(fed, pins_of)))

    roles = {}
    for p in primary:
        if kinds[p] not in DIODES or p in legs or set(pins_of[p]) & nodes:
            continue
        a, k = pin_net[f"{p}.a"], pin_net[f"{p}.b"]
        back = any((k in plus_line and end == a and other in minus_line) or (a in minus_line and end == k and other in plus_line)
                   for pair in idle for end, other in (pair, pair[::-1]))
        if back:
            roles[p] = "reset"
        elif (a in minus_line and k in plus_line or apart(p, a, k, plus, minus) or apart(p, k, a, minus, plus)):
            roles[p] = "input"
    free = {n for pair in idle for n in pair} - plus_line - minus_line
    reset = {p for p, role in roles.items() if role == "reset"}
    return roles, any(set(pins_of[p]) & free for p in primary if p not in reset)


def single_ended(kinds, pins_of, pin_net, ports, guard: Protection, legs, front):
    """[(stage key, parts, evidence)] of an isolated converter whose primary switches form no bridge leg, or None.

    legs: parts of every bridge leg found; ports: nets with an open terminal; front(parts): the stages of what feeds
    the converter, found from its own bridge legs (a line rectifier, a PFC stage)."""
    parts = [p for p in kinds if pins_of[p] and p not in guard.parts]
    cores = [p for p in parts if kinds[p] == "transformer"]
    if not cores:
        return None
    sides, common = _sides(parts, cores, pins_of, pin_net)
    if sides is None:
        return None
    pairs, coils = _driven_windings({p: kinds[p] for p in parts}, pins_of, pin_net, ports)
    wound = {net for pair in pairs for net in pair} - {common}
    core_parts = [*cores, *coils]
    meets = _meets(parts, pins_of)

    def drives(p):
        return kinds[p] in SWITCHES and p not in legs and set(pins_of[p]) & wound

    fed = [g for g in sides if any(drives(p) for p in g)
           and (any(kinds[p] in SOURCES for p in g) or ports & _touch(g, pins_of))]
    if len(fed) > 1:                                    # synchronous rectifiers drive a winding too, but hold no source
        fed = [g for g in fed if any(kinds[p] in SOURCES - {"I"} for p in g)]
    if len(fed) != 1:
        return None
    primary = [p for p in fed[0] if p not in core_parts]
    switches = [p for p in primary if drives(p)]
    ends = {n for p in switches for n in pins_of[p]}
    # A switch node: a winding's end that no source and no capacitor holds. A reset or an auxiliary winding may end on
    # the switch's other terminal, which the supply holds.
    held = lambda net: net in ports or any(kinds[p] in SOURCES | {"C"} for p in meets[net])
    nodes = {n for n in ends & wound if not held(n)} or ends & wound
    returns = ends - nodes
    # Current-sense resistors sit between a switch and the return.
    sense = [p for p in primary if kinds[p] == "R" and any(n in returns and meets[n] <= {p, *switches} for n in pins_of[p])]
    roles, auxiliary = _primary_diodes(kinds, pins_of, pin_net, ports, pairs, primary, switches, sense, nodes, legs)
    if auxiliary:
        return None
    reset = [p for p in primary if roles.get(p) == "reset"]
    supply = [p for p in primary if p not in {*switches, *sense, *reset}]
    if any(kinds[p] in SWITCHES | DIODES and p not in roles for p in supply) and not any(p in legs for p in supply):
        return None                                     # a power switch or diode with no role known here
    stages = []
    if any(p in legs for p in supply):
        stages += [(s.key, s.members, s.evidence) for s in front(supply)]
    elif supply:
        stages.append(("input", supply, {}))
    stages += [(key, group, {}) for key, group in guard.clamps]
    stages.append(("main_switch" if len(switches) == 1 else "primary_switches", [*switches, *sense], {}))
    if reset:
        stages.append(("core_reset", reset, {}))
    stages.append(("transformer", core_parts, {}))
    outputs = []
    for side in sides:
        group = [p for p in side if p not in core_parts]
        if side is fed[0] or not any(kinds[p] in DIODES | SWITCHES for p in group):
            continue
        held = [set(pins_of[p]) for p in group if kinds[p] == "C"]
        loads = [p for p in group if kinds[p] in {"R", "I"} and (not held or set(pins_of[p]) in held)
                 or kinds[p] == "pmsm"]
        outputs.append(([p for p in group if p not in loads], loads))
    if not outputs:
        return None
    for i, (rectifier, loads) in enumerate(outputs, 1):
        evidence = {"output": i} if len(outputs) > 1 else {}
        stages.append(("output_rectifier", rectifier, evidence))
        if loads:
            stages.append(("load", loads, evidence))
    return stages
