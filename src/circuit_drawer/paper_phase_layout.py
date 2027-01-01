"""Lay out three electrically equivalent phase paths in an explicit publication candidate."""
from collections import Counter, defaultdict
from itertools import combinations
from copy import deepcopy
from dataclasses import dataclass

from .figure_candidates import DECORATIONS, _nets
from .geometry import _axis
from .layout import SWITCHES, branch_pins
from .paper_routing import _crossings


@dataclass(frozen=True)
class Branch:
    part: str
    kind: str
    pin: str
    other_pin: str
    start: int
    end: int

    def reverse(self):
        return Branch(self.part, self.kind, self.other_pin, self.pin, self.end, self.start)

    def signature(self):
        return self.kind, "" if self.kind in {"R", "L", "C"} else self.pin


@dataclass
class Phase:
    stem: list[Branch]
    lanes: list[list[Branch]]

    def signature(self, stars=None):
        ends = tuple(stars.index(lane[-1].end) for lane in self.lanes) if stars else ()
        return tuple(b.signature() for b in self.stem), tuple(
            tuple(b.signature() for b in lane) for lane in self.lanes), ends

    def parts(self):
        return [b.part for chain in [self.stem, *self.lanes] for b in chain]


class NoMatch(Exception):
    """The graph does not have an unambiguous supported phase decomposition.

    The message says, in the user's terms, which recognition step failed."""

    def __init__(self, reason="相支路不符合可识别的结构"):
        super().__init__(reason)
        self.reason = reason


# Unmatched explanations list a few part IDs; longer lists end in "等".
MAX_LISTED = 6


def _listed(parts):
    parts = sorted(parts)
    return "、".join(parts[:MAX_LISTED]) + ("等" if len(parts) > MAX_LISTED else "")


# Physical net numbers are nonnegative. This common end is for recognizing
# three separate phase terminals only; it must never produce a common wire.
OPEN_PHASE_END = -1


@dataclass
class ThreePhase:
    legs: list[tuple[Branch, Branch]]
    phases: list[Phase]
    star: int
    hi: int
    lo: int
    columns: list[list[Branch]]
    ref: Branch | None
    terminals: dict[int, str]
    # A front stage on the same DC bus (for example a totem-pole PFC): its two legs,
    # nearest the feed first, and the series feed between their midpoints.
    front: tuple = ()
    feed: tuple = ()
    # Further star points: each phase's parallel strings may end at a different one
    # (for example star-connected filter capacitors and a separate star load).
    stars: tuple = ()


def adjacency(branches):
    graph = defaultdict(list)
    for b in branches:
        graph[b.start].append(b)
        graph[b.end].append(b.reverse())
    return graph


def phase_path(graph, choices, neutral, blocked=(), stars=()):
    """Walk the series path, then independent parallel strings each ending at a star.

    neutral is the star of the series path; parallel strings may also end at any of stars."""
    used = set()
    ends = {neutral, *stars}

    def chain(b):
        path = []
        while True:
            if b.part in used:
                raise NoMatch(f"{b.part} 在两条相支路中重复出现")
            if b.end not in ends and b.end in blocked:
                raise NoMatch(f"{b.part} 接回了直流母线或另一相的桥臂中点")
            used.add(b.part)
            path.append(b)
            if b.end in ends:
                return path, []
            options = [other for other in graph[b.end] if other.part != b.part]
            if not options:
                raise NoMatch(f"相支路到 {b.part} 后断开，没有回到星点")
            if len(options) > 1:
                return path, options
            b = options[0]

    if not choices:
        raise NoMatch("桥臂中点没有接出相支路")
    stem, fork = chain(choices[0]) if len(choices) == 1 else ([], choices)
    lanes = []
    for b in fork:
        path, following = chain(b)
        if following:
            raise NoMatch(f"并联支路 {_listed(x.part for x in path)} 之后又分叉；"
                          "每相分叉后的各条支路只能直接回到星点（可以是两个不同的星点）")
        lanes.append(path)
    lanes.sort(key=lambda path: (len(path), [b.signature() for b in path], [b.part for b in path]))
    return Phase(stem, lanes)


def bridge_legs(branches):
    """Find three oriented upper/lower devices sharing both rails and three distinct taps."""
    banks = defaultdict(list)
    for b in branches:
        if b.kind in SWITCHES | {"D", "scr"}:
            upper = b.reverse() if b.kind in {"D", "scr", "pmos"} else b
            banks[upper.start, upper.kind].append(upper)
    for (high, kind), uppers in banks.items():
        if len(uppers) != 3 or len({b.end for b in uppers}) != 3:
            continue
        for lower_kind in ({"D", "scr"} if kind in {"D", "scr"} else SWITCHES):
            targets = [banks.get((b.end, lower_kind), []) for b in uppers]
            if not all(len(group) == 1 for group in targets):
                continue
            lowers = [group[0] for group in targets]
            low = lowers[0].end
            if all(b.end == low for b in lowers) and low not in {high, *(b.end for b in uppers)}:
                yield list(zip(uppers, lowers))


def _no_bridge(branches):
    """Say why neither a three-phase bridge nor three sine sources were found."""
    banks = defaultdict(list)
    for b in branches:
        if b.kind in SWITCHES | {"D", "scr"}:
            upper = b.reverse() if b.kind in {"D", "scr", "pmos"} else b
            banks[upper.start].append(upper.part)
    crowded = max(banks.values(), key=len, default=[])
    if len(crowded) > 3:
        return (f"{_listed(crowded)} 共 {len(crowded)} 个开关接在同一条正母线上。自动三相排布只认"
                "正好三个桥臂的三相桥；前级（如 PFC）与逆变桥共用母线时，请先单独排布逆变级，"
                "或手工用 regions 分级")
    if banks:
        return ("没有找到三相桥：需要三个上管共用正母线、三个下管共用负母线，且三个中点互不相同；"
                f"现有开关 {_listed(p for group in banks.values() for p in group)} 不满足")
    return "没有开关桥臂，也没有正好三个共中性点的正弦源，自动三相排布不适用"


def leg_banks(branches):
    """Every upper/lower device pair, grouped by the (positive, negative) rails it spans."""
    banks = defaultdict(list)
    for b in branches:
        if b.kind in SWITCHES | {"D", "scr"}:
            upper = b.reverse() if b.kind in {"D", "scr", "pmos"} else b
            banks[upper.start, upper.kind].append(upper)
    legs = defaultdict(list)
    for (high, kind), uppers in banks.items():
        for upper in uppers:
            for lower_kind in ({"D", "scr"} if kind in {"D", "scr"} else SWITCHES):
                group = banks.get((upper.end, lower_kind), [])
                if len(group) == 1 and group[0].end not in {high, upper.end}:
                    legs[high, group[0].end].append((upper, group[0]))
    return legs


def _feed(graph, front, blocked):
    """The single series path joining the two front-stage midpoints.

    Returns (front legs ordered so the path starts at the first one, the path oriented
    so that a source, if any, is drawn last)."""
    if len(front) != 2:
        raise NoMatch(f"与逆变桥共用母线的前级有 {len(front)} 个桥臂；自动排布只支持两个桥臂加一条输入支路（如图腾柱 PFC）")
    (u1, _), (u2, _) = front
    start, stop = u1.end, u2.end
    options = graph.get(start, [])
    if len(options) != 1:
        raise NoMatch(f"前级桥臂 {u1.part} 的中点接出 {len(options)} 条支路；只支持一条输入支路")
    path, b, used = [], options[0], set()
    while True:
        if b.part in used:
            raise NoMatch("前级输入支路成环")
        used.add(b.part)
        path.append(b)
        if b.end == stop:
            break
        if b.end in blocked:
            raise NoMatch(f"前级输入支路经 {b.part} 接到了直流母线；只支持两个前级中点之间的单纯串联支路")
        following = [o for o in graph.get(b.end, []) if o.part != b.part]
        if len(following) != 1:
            raise NoMatch(f"前级输入支路在 {b.part} 后分叉；只支持两个前级中点之间的单纯串联支路")
        b = following[0]
    if any(b.kind in {"vac", "V"} for b in path[:1]) and not any(b.kind in {"vac", "V"} for b in path[-1:]):
        return [front[1], front[0]], [b.reverse() for b in reversed(path)]
    return list(front), path


def decompose(raw, net):
    branches, ports = [], {}
    for e in raw["elements"]:
        if e["kind"] == "port":
            ports[e["id"]] = net[e["id"]+".p"]
            continue
        pins = branch_pins(e["kind"])
        if not pins or set(e["pins"]) != set(pins):
            raise NoMatch(f"{e['id']}（{e['kind']}）不是两端器件；自动三相排布只处理两端器件和端子")
        nodes = [net[f"{e['id']}.{p}"] for p in pins]
        if nodes[0] == nodes[1]:
            raise NoMatch(f"{e['id']} 两端接在同一个节点上")
        branches.append(Branch(e["id"], e["kind"], *pins, *nodes))
    bridges = list(bridge_legs(branches))
    if len(bridges) > 1:
        raise NoMatch(f"找到 {len(bridges)} 组三相桥，自动排布一次只处理一组")
    if bridges:
        return _solve(raw, branches, ports, bridges[0])
    # A front stage sharing the DC bus: try every three of the legs on one bus as the bridge.
    shared = [legs for legs in leg_banks(branches).values() if len(legs) > 3]
    if not shared:
        return _solve(raw, branches, ports, [])
    solutions, reasons = [], []
    for legs in shared:
        for trio in combinations(legs, 3):
            if len({u.end for u, _ in trio}) != 3:
                continue
            front = [leg for leg in legs if leg not in trio]
            try:
                solutions.append(_solve(raw, branches, ports, list(trio), front))
            except NoMatch as exc:
                reasons.append(exc.reason)
    if len(solutions) == 1:
        return solutions[0]
    if solutions:
        raise NoMatch(f"有 {len(solutions)} 组桥臂都能当作三相桥，无法唯一确定")
    front_reasons = [r for r in reasons if "前级" in r]
    raise NoMatch(front_reasons[0] if front_reasons else _no_bridge(branches))


def _solve(raw, branches, ports, legs, front=()):
    supplies = raw.get("simulation", {}).get("components", {})
    if legs:
        # Keep the phase order of the actual midpoint nets even when a switch is renamed.
        names = raw.get("netlist", {})
        legs = sorted(legs, key=lambda pair: (str(names.get(f"{pair[0].part}.{pair[0].other_pin}", "")), pair[0].part))
        hi, lo = legs[0][0].start, legs[0][1].end
        mids = {upper.end for upper, _ in legs}
        front_mids = {upper.end for upper, _ in front}
        switches = {b.part for pair in [*legs, *front] for b in pair}
        phase_parts = [b for b in branches if b.part not in switches]
        sources = []
        blocked = mids | front_mids | {hi, lo}
    else:
        sources = [b for b in branches if b.kind == "vac" or
                   (b.kind == "V" and supplies.get(b.part, {}).get("wave", {}).get("kind") == "sine")]
        if len(sources) != 3:
            raise NoMatch(_no_bridge(branches))
        common = set.intersection(*[{b.start, b.end} for b in sources])
        if len(common) != 1:
            raise NoMatch(f"三个正弦源 {_listed(b.part for b in sources)} 没有唯一的公共中性点")
        hi = lo = common.pop()
        sources = sorted((b if b.start == hi else b.reverse() for b in sources), key=lambda b: b.part)
        if len({b.end for b in sources}) != 3:
            raise NoMatch(f"三个正弦源 {_listed(b.part for b in sources)} 的另一端不是三个不同节点")
        phase_parts = branches
        switches, blocked, mids, front_mids = set(), {hi}, set(), set()

    graph = adjacency(phase_parts)
    nodes = [star for star, neighbors in graph.items()
             if star not in mids | front_mids and len(neighbors) >= 3]
    candidates = [(star, (), graph) for star in nodes]
    tips = [Branch(part, "port", "p", "", node, OPEN_PHASE_END) for part, node in ports.items()
            if node not in (hi, lo)]
    if legs and len(tips) == 3 and len({b.start for b in tips}) == 3:
        candidates.append((OPEN_PHASE_END, (), adjacency([*phase_parts, *tips])))
    if not candidates:
        raise NoMatch("没有找到连接三相的星点（至少三条支路汇合、且不是桥臂中点的节点）")
    solutions, reasons = _attempts(candidates, branches, ports, legs, sources, switches, blocked, hi, lo, front)
    if not solutions:
        # Parallel strings of each phase may end at two different stars, such as
        # star-connected filter capacitors beside a separate star load.
        pairs = [(a, (b,), graph) for i, a in enumerate(nodes) for b in nodes[i+1:]]
        more, later = _attempts(pairs, branches, ports, legs, sources, switches, blocked, hi, lo, front)
        solutions, reasons = more, reasons + later
    if len(solutions) > 1:
        raise NoMatch(f"有 {len(solutions)} 种同样成立的分相方式，无法唯一确定")
    if not solutions:
        furthest = max(stage for stage, _ in reasons)
        raise NoMatch(Counter(r for stage, r in reasons if stage == furthest).most_common(1)[0][0])
    return solutions[0]


def _attempts(candidates, branches, ports, legs, sources, switches, blocked, hi, lo, front):
    solutions, reasons = [], []
    for star, others, phase_graph in candidates:
        # Every node with three branches is tried as the star. The attempt that got
        # furthest before failing is the one whose reason the author should fix.
        stage = 0
        try:
            origins = [phase_graph[u.end] for u, _ in legs] if legs else [[s] for s in sources]
            phases = [phase_path(phase_graph, origin, star, blocked, others) for origin in origins]
            stars = [star, *others]
            if others:
                used = {lane[-1].end for phase in phases for lane in phase.lanes}
                if used != set(stars) or any(not phase.lanes for phase in phases):
                    raise NoMatch("各相支路没有分别回到两个星点")
                # The star the first phase's first parallel string reaches is drawn first.
                stars = sorted(stars, key=lambda n: [lane[-1].end for lane in phases[0].lanes].index(n))
            stage = 1
            if len({p.signature(stars if others else None) for p in phases}) != 1:
                raise NoMatch("三相支路的器件种类或串并联顺序不一致："
                              + "；".join(_listed(p.parts()) for p in phases))
            stage = 2
            parts = [part for phase in phases for part in phase.parts()]
            if len(set(parts)) != len(parts):
                raise NoMatch("同一器件被算进了两相")
            assigned = switches.union(parts)
            terminals = {node: part for part, node in ports.items() if part not in assigned}
            if (len(terminals) + len(assigned.intersection(ports)) != len(ports)
                    or not terminals.keys() <= {hi, lo, *stars}):
                raise NoMatch("有端子既不在相支路末端，也不在母线或星点上")
            stage = 3
            remaining = [b for b in branches if b.part not in assigned]
            order, feed = [], []
            if front:
                order, feed = _feed(adjacency(remaining), front, {hi, lo})
                remaining = [b for b in remaining if b.part not in {f.part for f in feed}]
            refs = [b for b in remaining if star not in (hi, lo)
                    and any(n in (b.start, b.end) for n in stars)
                    and (b.start in (hi, lo) or b.end in (hi, lo))]
            if len(refs) > 1:
                raise NoMatch(f"星点到母线之间有 {len(refs)} 条支路（{_listed(b.part for b in refs)}），最多支持一条")
            ref = next(iter(refs), None)
            main = star
            if ref:
                main = ref.start if ref.start in stars else ref.end
                if ref.start == main:
                    ref = ref.reverse()
            dc = adjacency(b for b in remaining if b not in refs)
            columns = []
            for first in dc.get(hi, []):
                column = phase_path(dc, [first], lo, {hi})
                if column.lanes:
                    raise NoMatch("直流母线之间的支路有分叉")
                columns.append(column.stem)
            dc_ids = [b.part for col in columns for b in col] + [b.part for b in refs]
            if (len(dc_ids) != len(set(dc_ids)) or set(dc_ids) != {b.part for b in remaining}
                    or (columns and not legs)):
                extra = {b.part for b in remaining} - set(dc_ids)
                raise NoMatch(f"{_listed(extra) or '部分器件'} 既不属于三相支路，也不是直流母线之间的单纯串联支路")
            columns.sort(key=lambda col: (len(col), [b.signature() for b in col], col[0].part))
            solutions.append(ThreePhase(legs, phases, main, hi, lo, columns, ref, terminals,
                                        tuple(order), tuple(feed), tuple(n for n in stars if n != main)))
        except NoMatch as exc:
            reasons.append((stage, exc.reason))
    return solutions, reasons


# Drawing units at the native scale. One slot holds a conventional two-pin symbol,
# its caption and leads. Parallel strings get a separate line within the phase row.
CELL, PIN_SPAN, LEG_PITCH = 2.1, 1.15, 1.75
LANE_GAP, PHASE_GAP, RAIL_GAP = 0.86, 1.10, 1.48
# A second star point stands this far right of the first; the front-stage feed loop
# spans this share of the bus height, and its source stands this far left of the last part.
STAR_PITCH, FEED_SHARE, FEED_MARGIN = 0.7, 0.4, 0.5


def draw(raw, circuit):
    legs, phases, star = circuit.legs, circuit.phases, circuit.star
    hi, lo, columns, ref = circuit.hi, circuit.lo, circuit.columns, circuit.ref
    pins, wires = {}, []
    mirror = bool(legs and legs[0][0].kind in {"D", "scr"})

    def point(x, y):
        return [round(-x if mirror else x, 4), round(y, 4)]

    def wire(a, b):
        if a != b:
            wires.append([a, b])

    def put(b, a, z):
        pins[b.part] = {b.pin: a, b.other_pin: z}

    count = max(1, len(phases[0].lanes))
    pitch = (count - 1)*LANE_GAP + (PHASE_GAP if count > 1 else RAIL_GAP)
    ys = [RAIL_GAP + (count - 1)*LANE_GAP + (2-i)*pitch for i in range(3)]
    top = ys[0] + RAIL_GAP
    first = len(circuit.front)
    leg_x = [(first+len(columns)+i)*LEG_PITCH for i in range(3)] if legs else []
    start = (leg_x[-1] + 1.10) if legs else 0
    span = len(phases[0].stem) + max((len(lane) for lane in phases[0].lanes), default=0)
    end = start + span*CELL + (0.65 if count > 1 else 0.35)
    # Each star point gets its own vertical join, in the order the first phase reaches them.
    # Strings to a later star are drawn to the right of the earlier star, so each group
    # (for example the filter capacitors, then the load) keeps its own columns.
    order = list(dict.fromkeys(lane[-1].end for lane in phases[0].lanes)) or [star]
    star_x, lane_start = {star: end}, {}
    if len(order) > 1:
        x = start + len(phases[0].stem)*CELL
        for node in order:
            width = max(len(lane) for lane in phases[0].lanes if lane[-1].end == node)
            lane_start[node] = x
            star_x[node] = x + width*CELL + 0.35
            x = star_x[node] + STAR_PITCH - CELL/2 + PIN_SPAN/2
        end = max(star_x.values())

    def row(chain, begin, slots, stop, y):
        cursor = point(begin, y)
        for i, b in enumerate(chain):
            if b.kind == "port":
                pins[b.part] = {"p": point(stop, y)}
                break
            center = slots + (i + .5)*CELL
            a, z = point(center-PIN_SPAN/2, y), point(center+PIN_SPAN/2, y)
            wire(cursor, a)
            put(b, a, z)
            cursor = z
        wire(cursor, point(stop, y))

    for i, (phase, y) in enumerate(zip(phases, ys)):
        split = start + len(phase.stem)*CELL
        row(phase.stem, leg_x[i] if legs else 0, start, split if phase.lanes else end, y)
        if phase.lanes:
            wire(point(split, y), point(split, y-(count-1)*LANE_GAP))
        for j, lane in enumerate(phase.lanes):
            node = lane[-1].end
            row(lane, split, lane_start.get(node, split), star_x.get(node, end), y-j*LANE_GAP)

    front_x = [f*LEG_PITCH for f in range(first)]
    for x, (upper, lower) in zip([*front_x, *leg_x], [*circuit.front, *legs]):
        put(upper, point(x, top), point(x, top-PIN_SPAN))
        put(lower, point(x, PIN_SPAN), point(x, 0))
        wire(point(x, top-PIN_SPAN), point(x, PIN_SPAN))
    if circuit.feed:
        # The feed leaves the first front midpoint to the left, turns down through its
        # last part (the source) and returns under it to the second midpoint.
        loop = max(PIN_SPAN + 0.6, FEED_SHARE*top)
        upper_y, lower_y = top/2 + loop/2, top/2 - loop/2
        *across, down = circuit.feed
        cursor = point(0, upper_y)
        for i, b in enumerate(across):
            center = -(i + .5)*CELL
            a, z = point(center+PIN_SPAN/2, upper_y), point(center-PIN_SPAN/2, upper_y)
            wire(cursor, a)
            put(b, a, z)
            cursor = z
        x = -len(across)*CELL - FEED_MARGIN
        a, z = point(x, top/2 + PIN_SPAN/2), point(x, top/2 - PIN_SPAN/2)
        wire(cursor, point(x, upper_y))
        wire(point(x, upper_y), a)
        put(down, a, z)
        wire(z, point(x, lower_y))
        wire(point(x, lower_y), point(front_x[1], lower_y))
    for j, chain in enumerate(columns):
        x = (first+j)*LEG_PITCH
        cursor = point(x, top)
        for i, b in enumerate(chain):
            center = top*(1-(i+.5)/len(chain))
            a, z = point(x, center+PIN_SPAN/2), point(x, center-PIN_SPAN/2)
            wire(cursor, a)
            put(b, a, z)
            cursor = z
        wire(cursor, point(x, 0))

    lowest = ys[-1] - (count-1)*LANE_GAP
    if legs:
        for y in (0, top):
            wire(point(0 if columns or first else leg_x[0], y), point(leg_x[-1], y))
        tail = leg_x[-1]
    else:
        lowest_source = 0 if star == hi or ref else ys[-1]
        wire(point(0, ys[0]), point(0, lowest_source))
        tail = 0
    joins_rail = star in (hi, lo) or ref is not None
    on_top = bool(legs and (ref.start if ref else star) == hi)
    rail_y = top if on_top else 0
    if star != OPEN_PHASE_END and len(order) == 1:
        wire(point(end, top if joins_rail and on_top else ys[0]),
             point(end, 0 if joins_rail and not on_top else lowest))
    elif star != OPEN_PHASE_END:
        for node in order:
            rows = [y - j*LANE_GAP for y, phase in zip(ys, phases)
                    for j, lane in enumerate(phase.lanes) if lane[-1].end == node]
            x = star_x[node]
            high, low = max(rows), min(rows)
            if node == star and joins_rail:
                high, low = (top, low) if on_top else (high, 0)
            wire(point(x, high), point(x, low))
    if ref:
        center = (tail+star_x[star])/2
        a, z = point(center-PIN_SPAN/2, rail_y), point(center+PIN_SPAN/2, rail_y)
        wire(point(tail, rail_y), a)
        put(ref, a, z)
        wire(z, point(star_x[star], rail_y))
    elif joins_rail:
        wire(point(tail, rail_y), point(star_x[star], rail_y))
    for node, part in circuit.terminals.items():
        if legs and node in (hi, lo):
            y = top if node == hi else 0
            x = 0 if columns else leg_x[0]
            base, tip = point(x, y), point(x-PIN_SPAN, y)
        else:
            x = 0 if not legs and node == hi else star_x.get(node, end)
            base, tip = point(x, ys[0]), point(x, ys[0]+PIN_SPAN)
        wire(base, tip)
        pins[part] = {"p": tip}
    draft = deepcopy(raw)
    for e in draft["elements"]:
        # Stable pin enumeration also preserves the simulator's internal node numbers.
        e["pins"] = {pin: pins[e["id"]][pin] for pin in e["pins"]}
    draft["wires"] = wires
    draft["hops"] = [list(p) for p in sorted({p for _, _, p in _crossings(wires)})]
    return draft


def _fixed_geometry(raw):
    """Content placed by free coordinates would lose its referent when the parts move."""
    if raw.get("kind") == "control":
        return "控制框图不做三相排布"
    placed = sorted(k for k in (DECORATIONS - {"regions"}) | {"modules"} if raw.get(k))
    if placed:
        return f"图中已有按坐标摆放的 {', '.join(placed)}，移动器件后它们会错位；先删去或改用 regions 的 fit: members"
    if raw.get("control_view", {}).get("display") == "expanded":
        return "control_view 为 expanded（控制器画在主电路内），先改为 collapsed"
    if any(r.get("fit") != "members" for r in raw.get("regions", [])):
        return "有按坐标画的 regions；改为 \"fit\": \"members\" 后可随器件移动"
    if any(m.get("arrows") for m in raw.get("modes", [])):
        return "模态图里有按坐标摆放的箭头"
    if any("crop_cm" in p for comp in raw.get("figure", {}).get("compositions", [])
           for p in comp.get("subfigures", [])):
        return "组合图里有按坐标裁剪的子图（crop_cm）"
    return None


def phase_layout(raw, profile, before=None):
    """Return a checked editable proposal and the electrical evidence for the arrangement."""
    # Free drawing coordinates and cropped views would lose their original referent.
    fixed = _fixed_geometry(raw)
    if fixed:
        return None, {"status": "fixed-geometry", "reason": fixed}
    try:
        before = before or _nets(raw, profile)
    except ValueError as exc:
        return None, {"status": "invalid-source", "reason": str(exc)}
    if not before[1].ok:
        return None, {"status": "invalid-source", "reason": "原图校验未通过",
                      "issues": [i.message for i in before[1].issues if i.level == "error"]}
    try:
        circuit = decompose(raw, before[1].nets)
    except NoMatch as exc:
        return None, {"status": "unmatched", "reason": exc.reason}
    draft = draw(raw, circuit)
    try:
        after, report, _ = _nets(draft, profile)
    except ValueError as exc:
        return None, {"status": "rejected", "issues": [str(exc)]}
    issues = lambda r: Counter((i.code, i.message) for i in r.issues)
    reset_labels = []
    if any(code == "text-on-line" for code, _ in issues(report) - issues(before[1])):
        # An authored side can end up on the symbol's own lead after a quarter turn.
        for old, new in zip(raw["elements"], draft["elements"]):
            if len(new["pins"]) != 2 or not new.get("label_pos") or new.get("opts", {}).get("label_offset"):
                continue
            axis = _axis(*new["pins"].values())
            along = ("left", "right") if axis == "h" else ("above", "below")
            if new["label_pos"] in along and axis != _axis(*old["pins"].values()):
                del new["label_pos"]
                reset_labels.append(new["id"])
        if reset_labels:
            after, report, _ = _nets(draft, profile)
    lowered = []
    if any(code in ("text-clearance", "text-on-line") for code, _ in issues(report) - issues(before[1])):
        # A caption above a lower parallel string sits against the string above it.
        lower = {b.part for phase in circuit.phases for lane in phase.lanes[1:] for b in lane}
        for e in draft["elements"]:
            if e["id"] in lower and e.get("label") and e.get("label_pos", "above") == "above":
                e["label_pos"] = "below"
                lowered.append(e["id"])
        if lowered:
            after, report, _ = _nets(draft, profile)
    if after != before[0] or not report.ok or issues(report) - issues(before[1]):
        return None, {"status": "rejected", "issues": [i.message for i in report.issues]}
    return draft, {"status": "arranged", "pin_count": len(after), "aligned_labels": reset_labels + lowered,
                   "bridge_legs": [[u.part, l.part] for u, l in circuit.legs],
                   "dc_paths": [[b.part for b in chain] for chain in circuit.columns],
                   "star_link": circuit.ref.part if circuit.ref else None,
                   "phases": [{"series": [b.part for b in p.stem],
                               "parallel": [[b.part for b in lane] for lane in p.lanes]} for p in circuit.phases],
                   "front_legs": [[u.part, l.part] for u, l in circuit.front],
                   "front_feed": [b.part for b in circuit.feed],
                   "star_points": 1 + len(circuit.stars)}
