"""Live publication views of cascaded full bridges, derived from the physical pin graph."""
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json

from .figure_candidates import _nets
from .figure_style import paper_profile, publication_label
from .geometry import text_size
from .layout import Annotation, Layout, SWITCHES, branch_pins
from .paper_branches import BranchConnectionsChanged
from .paper_panels import palette
from .profiles import get_profile
from .validate import check
from .waveforms import _text


# Physical cm on paper. The two exit levels leave room for an insulated crossing
# between the two half bridges. Separate tracks carry series links and the load.
RAIL, MID, STUB, ROW = 1.16, .22, .34, 2.85
LEG_X, PORT_X, LOAD_X = (1.10, 2.75), 3.58, 5.15
COLUMN = 5.35
PHASE_INK = "#286584"
CELL_FILL = "#edf1f2"
PORT_LEAD = .86  # Space between the block edge and the series track for a short port name.


@dataclass
class Cell:
    supply: str
    positive: str
    negative: str
    legs: dict  # midpoint net -> (upper switch ID, lower switch ID)


@dataclass
class Cascade:
    elements: dict
    nets: dict  # physical pin -> measured net key
    phases: list  # series-ordered lists of (cell, input midpoint net, output midpoint net)
    load: list  # passive elements in the return path, including traversal direction
    labels: dict
    ports: dict  # public interface -> source pin
    signature: str

    def terminal(self, cell, net):
        """Return the real public interface, or a real switch pin in a flat drawing."""
        owner = cell.supply.rpartition("/")[0]
        hits = [name for name, pin in self.ports.items() if owner and
                pin.rpartition("/")[0] == owner and self.nets[pin] == net]
        if len(hits) == 1:
            return hits[0]
        device = self.elements[cell.legs[net][0]]
        return next(f"{device.id}.{p}" for p in device.pins if self.nets[f"{device.id}.{p}"] == net)

    def junction(self, column, row):
        return f"J{sum(len(p) - 1 for p in self.phases[:column]) + row}"

    def presentation(self, purpose):
        phases = [[{"source": c.supply, "switches": [s for pair in c.legs.values() for s in pair],
                    "entry": self.terminal(c, a), "exit": self.terminal(c, b)}
                   for c, a, b in phase] for phase in self.phases]
        return {"family": "cascaded_full_bridge", "purpose": purpose, "phases": phases,
                "interfaces": [{"label": self.junction(col, i + 1), "from": left["exit"], "to": right["entry"],
                                "phase_index": col}
                               for col, phase in enumerate(phases)
                               for i, (left, right) in enumerate(zip(phase, phase[1:]))],
                "load": [ident for ident, _, _ in self.load],
                "color_roles": {"phase_terminal": PHASE_INK,
                                **({"bridge_block": CELL_FILL} if purpose == "structure" else {})}}


def _trace_load(passives, ends, key):
    """Walk the entire series load, rejecting shunts, taps and unused parts."""
    edges = defaultdict(list)
    for e in passives:
        a, b = (key[f"{e.id}.{p}"] for p in ("a", "b"))
        if a == b:
            return None
        edges[a].append((e, b))
        edges[b].append((e, a))
    if {n for n, peers in edges.items() if len(peers) == 1} != set(ends):
        return None
    # Orient by electrical role where possible (filter-side terminal first).
    start = min(ends, key=lambda n: (edges[n][0][0].kind != "L", n))
    current, seen, path = start, set(), []
    while True:
        following = [(e, n) for e, n in edges[current] if e.id not in seen]
        if not following:
            break
        if len(following) != 1:
            return None
        e, other = following[0]
        path.append((e.id, current, other))
        seen.add(e.id)
        current = other
    return (start, path) if len(path) == len(passives) and current in ends and current != start else None


def describe(raw, assembly, groups):
    """Recognize the isolated dc rails and two switched midpoints without using names or coordinates."""
    electrical = assembly.sheets if assembly else Layout.from_dict(raw)
    elements = {e.id: e for e in electrical.elements}
    supplies = [e for e in elements.values() if e.kind == "V"]
    source_params = (raw.get("simulation") or {}).get("components", {})
    if (len(supplies) < 2 or raw.get("closed_loop") or raw.get("blocks") or electrical.extra.get("blocks") or
            any(source_params.get(e.id, {}).get("wave") for e in supplies) or
            any(e.kind not in SWITCHES | {"V", "R", "L", "port"} or "g" in e.pins or e.opts.get("wave")
                for e in elements.values())):
        return None
    keys = {ref: min([ref, *peers]) for ref, peers in groups.items()}
    incident = defaultdict(list)
    for e in elements.values():
        for pin in e.pins:
            incident[keys[f"{e.id}.{pin}"]].append((e, pin))
    cells_at, switches = defaultdict(list), set()
    for e in supplies:
        rails = [keys[f"{e.id}.{pin}"] for pin in ("b", "a")]
        sides = []
        for rail in rails:
            legs = {}
            others = [(device, pin) for device, pin in incident[rail] if device.id != e.id]
            if len(others) != 2 or any(device.kind not in SWITCHES for device, _ in others):
                return None
            for device, pin in others:
                pin0, pin1 = branch_pins(device.kind)
                mid = keys[f"{device.id}.{pin1 if pin == pin0 else pin0}"]
                if pin not in (pin0, pin1) or mid in rails or mid in legs or device.id in switches:
                    return None
                switches.add(device.id)
                legs[mid] = device.id
            sides.append(legs)
        upper, lower = sides
        if upper.keys() != lower.keys():
            return None
        cell = Cell(e.id, *rails, {n: (upper[n], lower[n]) for n in upper})
        for net in cell.legs:
            cells_at[net].append(cell)
    if len(switches) != sum(e.kind in SWITCHES for e in elements.values()):
        return None
    leaves = [n for n, cells in cells_at.items() if len(cells) == 1]
    junctions = [n for n, cells in cells_at.items() if len(cells) > 2]
    passives = [e for e in elements.values() if e.kind in ("R", "L")]
    load = []
    if len(leaves) == 2 and not junctions:
        if passives:
            path = _trace_load(passives, leaves, keys)
            if not path:
                return None
            start, load = path
            if {n for _, a, b in load for n in (a, b)} & cells_at.keys() != set(leaves):
                return None
        else:
            start = min(leaves)
        starts, stop = [start], next(n for n in leaves if n != start)
    elif len(leaves) == 3 and len(junctions) == 1 and len(cells_at[junctions[0]]) == 3 and not passives:
        starts, stop = leaves, junctions[0]
    else:
        return None
    labels = {}
    # Only labels of actual external terminals or named nets are phase labels.
    for e in sorted(raw.get("elements", []), key=lambda e: e["id"]):
        for pin in e["pins"]:
            ref = f"{e['id']}.{pin}"
            label = e.get("label") if e["kind"] == "port" else None
            name = raw.get("netlist", {}).get(ref)
            if label:
                labels[keys[ref]] = label
            elif name:
                labels.setdefault(keys[ref], _text(name))
    phases, used = [], set()
    for start in sorted(starts, key=lambda n: (labels.get(n, ""), n)):
        n, phase = start, []
        while n != stop:
            remaining = [c for c in cells_at[n] if c.supply not in used]
            if len(remaining) != 1:
                return None
            cell, = remaining
            used.add(cell.supply)
            other = next(k for k in cell.legs if k != n)
            phase.append((cell, n, other))
            n = other
        if len(phase) < 2:
            return None
        phases.append(phase)
    if used != {e.id for e in supplies}:
        return None
    ports = assembly.port_refs if assembly else {}
    witness = [sorted(keys.items()), sorted((e.id, e.kind) for e in elements.values()), sorted(ports.items())]
    signature = hashlib.sha256(json.dumps(witness).encode()).hexdigest()
    cascade = Cascade(elements, keys, phases, load, labels, ports, signature)
    for phase in phases:
        first, node, _ = phase[0]
        labels.setdefault(node, _text(cascade.terminal(first, node)))
    if len(phases) == 1:
        last, _, node = phases[0][-1]
        labels.setdefault(node, _text(cascade.terminal(last, node)))
    return cascade


def _part(sheet, data, ident, net, start, end, label, side):
    e = data.elements[ident]
    pins = branch_pins(e.kind)
    if data.nets[f"{ident}.{pins[0]}"] != net:
        pins = pins[::-1]
    opts = {k: v for k, v in e.opts.items() if k in ("diode", "mirror", "symbol_style", "invert", "battery", "dash")}
    if label:
        opts["label_size"] = 11  # retain legible mathematical subscripts at publication width
    sheet.add(ident, e.kind, publication_label(label), side, **dict(zip(pins, (start, end))), **opts)
    for pin in pins:
        ref = f"{ident}.{pin}"
        sheet.netlist[ref] = data.nets[ref]


def _bridge(sheet, data, cell, ends, x, y, show_labels):
    top, bottom = y + RAIL, y - RAIL
    supply = data.elements[cell.supply]
    _part(sheet, data, supply.id, cell.positive, (x, top), (x, bottom), supply.label, "left")
    for level in (top, bottom):
        sheet.wire((x, level), (x + LEG_X[0], level), (x + LEG_X[1], level))
    for i, net in enumerate(ends):
        leg = x + LEG_X[i]
        mid = y + (MID if i == 0 else -MID)
        high, low = cell.legs[net]
        _part(sheet, data, high, cell.positive, (leg, top), (leg, y + STUB),
              data.elements[high].label if show_labels else None, "right")
        _part(sheet, data, low, net, (leg, y - STUB), (leg, bottom),
              data.elements[low].label if show_labels else None, "right")
        sheet.wire((leg, y + STUB), (leg, mid), (leg, y - STUB))
        sheet.wire((leg, mid), (x + PORT_X, mid))
    sheet.hop((x + LEG_X[1], y + MID))


def _box(sheet, data, cell, ends, x, y, number):
    edge = x + PORT_X - PORT_LEAD
    owner = cell.supply.rpartition("/")[0]
    title = _text(owner) if owner else ""
    if not title or text_size(title, 10)[0] > edge - x - .4:
        title = f"H-bridge {number}"
    sheet.extra["blocks"].append({"id": cell.supply, "text": title, "fill": CELL_FILL,
                                  "from": [x + .20, y - .48], "to": [edge, y + .48]})
    for i, (level, net) in enumerate(zip((y + MID, y - MID), ends)):
        _terminal(sheet, f"@edge{len(sheet.elements)}_{i}", net, (edge, level))
        sheet.wire((edge, level), (x + PORT_X, level))
        public = data.terminal(cell, net)
        name = _text(public.rpartition(".")[2]) if public in data.ports else ""
        # The junction legend carries the full source references, including long port names.
        if name and text_size(name, 9)[0] < PORT_LEAD - .16:
            sheet.annotations.append(Annotation((edge + PORT_LEAD / 2, level + (.20 if i == 0 else -.20)),
                                                name, size=9, color="black"))


def _terminal(sheet, ident, net, at):
    sheet.add(ident, "port", p=at, bare=True)
    sheet.netlist[ident + ".p"] = net


def _label(sheet, at, text, color=PHASE_INK):
    if text:
        sheet.annotations.append(Annotation(at, publication_label(text), size=11, color=color))


def _terminal_label(sheet, point, text, offset_y=0):
    if text:
        # Label an open pin next to its dot; label a load connection above/below its conductor.
        dx = text_size(publication_label(text), 11)[0] / 2 + .12
        if offset_y:
            dx = max(.68, dx)
        _label(sheet, (point[0] + dx, point[1] + offset_y), text)


def project(raw, panel, profile, checked=None, *, surface=None):
    groups, report, assembly = checked or _nets(raw, profile)
    data = describe(raw, assembly, groups) if report.ok else None
    if not data or data.signature != panel["connection_signature"]:
        raise BranchConnectionsChanged("级联全桥的电源、开关或交流接线已改变，请重新生成论文图")
    schematic = panel["kind"] == "chb_principle"
    sheet = Layout("Cascaded H-bridge")
    sheet.extra.update(drawing_scale=[1, 1], blocks=[])
    pitch = ROW if schematic else 1.40
    anchors, tips = defaultdict(list), []
    for col, phase in enumerate(data.phases):
        x = col * COLUMN
        for row, (cell, entry, exit_net) in enumerate(phase):
            y = -row * pitch
            a, b = (x + PORT_X, y + MID), (x + PORT_X, y - MID)
            if schematic:
                _bridge(sheet, data, cell, (entry, exit_net), x, y, col == row == 0)
            else:
                _box(sheet, data, cell, (entry, exit_net), x, y, row + 1)
            for index, (net, at) in enumerate(((entry, a), (exit_net, b))):
                _terminal(sheet, f"@chb{col}_{row}_{index}", net, at)
                anchors[net].append((cell.supply.rpartition("/")[0], at))
            if row:
                sheet.wire(previous, a)
                if not schematic:
                    _label(sheet, (a[0] + .44, (previous[1] + a[1]) / 2), data.junction(col, row), "black")
            previous = b
        first = (x + PORT_X, MID)
        tips.append((first, previous))
        _terminal_label(sheet, first, data.labels.get(phase[0][1]), .32 if data.load else 0)
    first, last = tips[0]
    if data.load:
        gap = (first[1] - last[1]) / len(data.load)
        # Keep the published order and polarity of each passive along the return.
        for i, (ident, net, _) in enumerate(data.load):
            a, b = (LOAD_X, first[1] - i * gap), (LOAD_X, first[1] - (i + 1) * gap)
            _part(sheet, data, ident, net, a, b, data.elements[ident].label, "right")
            anchors[net].append(("", a))
        sheet.wire(first, (LOAD_X, first[1]))
        sheet.wire(last, (LOAD_X, last[1]))
    elif len(tips) > 1:
        # Leave clearance below the lowest cell's negative rail, including uneven strings.
        bus_y = min(b[1] for _, b in tips) + MID - (RAIL if schematic else .48) - .48
        connections = []
        for _, b in tips:
            joint = (b[0], bus_y)
            sheet.wire(b, joint)
            connections.append(joint)
        sheet.wire(*connections)
    if len(tips) == 1:
        _terminal_label(sheet, last, data.labels.get(data.phases[0][-1][2]), -.32 if data.load else 0)
    else:
        _terminal_label(sheet, connections[-1], data.labels.get(data.phases[-1][-1][2]), 0)
    # Retain every authored port on its measured node, at its own cell if applicable.
    for e in data.elements.values():
        if e.kind == "port":
            net = data.nets[e.id + ".p"]
            options = anchors[net]
            if not options:
                raise ValueError(f"找不到原端子 {e.id} 的图面位置")
            owner = e.id.rpartition("/")[0]
            at = next((p for cell, p in options if cell == owner), options[0][1])
            _terminal(sheet, e.id, net, at)
    if surface and schematic:
        sheet.extra["regions"] = _cell_regions(data, surface)
    verify_view(sheet, data, schematic, paper_profile(get_profile(profile), raw), surface=surface)
    return sheet.to_dict()


def _cell_regions(data, surface):
    """One measured frame per entire series cell, including its own supply."""
    shades = palette(surface)["zones"]
    frames = []
    for col, phase in enumerate(data.phases):
        x = col*COLUMN
        for row, (cell, _, _) in enumerate(phase):
            y = -row*ROW
            label = publication_label(data.elements[cell.supply].label)
            margin = .56+(text_size(label, 11)[0] if label else 0.)
            half = ROW/2-.10  # leave a 2 mm gutter between consecutive stages
            frames.append({"id": f"unit{col}_{row}", "from": [x-margin, y-half],
                           "to": [x+PORT_X+.32, y+half], "fill": shades[row % len(shades)],
                           "border": "none", "shadow": True, "corner_radius": .11})
    return frames


def verify_view(sheet, data, schematic, profile, *, surface=None):
    """Check visible devices, right-facing exits and source pin equivalence on the finished sheet."""
    components = {e.id: e for e in sheet.elements}
    boxes = {b["id"]: b for b in sheet.extra.get("blocks", [])}
    expected_boxes = set() if schematic else {c.supply for phase in data.phases for c, _, _ in phase}
    phase_labels = {publication_label(data.labels.get(n)) for phase in data.phases for n in (phase[0][1], phase[-1][2])}
    frames = _cell_regions(data, surface) if surface and schematic else []
    if (set(boxes) != expected_boxes or any(b.get("fill") != CELL_FILL for b in boxes.values()) or
            sheet.extra.get("regions", []) != frames or any(e.opts.get("color") for e in sheet.elements) or
            any(a.color not in ("black", PHASE_INK) or a.color == PHASE_INK and a.text not in phase_labels
                for a in sheet.annotations)):
        raise ValueError("图中存在无对应电气用途的色块、边框或强调色")
    segments = {tuple(sorted((a, b))) for w in sheet.wires for a, b in zip(w, w[1:]) if a[1] == b[1]}
    visible = {r: n for r, n in data.nets.items() if r.rsplit(".", 1)[0] in components}
    expected = {r for r in data.nets if schematic or data.elements[r.rsplit(".", 1)[0]].kind in ("port", "R", "L")}
    if visible.keys() != expected:
        raise ValueError("级联图中缺少要求展示的原工程器件或引脚")
    columns = []
    for col, phase in enumerate(data.phases):
        previous_y = float("inf")
        for row, (cell, entry, end) in enumerate(phase):
            if schematic:
                origin = components[cell.supply].pins["b"]
            else:
                origin = boxes[cell.supply]["from"]
            if not row:
                columns.append(origin[0])
            if origin[0] != columns[-1] or origin[1] >= previous_y:
                raise ValueError("每相须独立成列，按实测串联次序自上向下排列")
            previous_y = origin[1]
            for i, net in enumerate((entry, end)):
                ident = f"@chb{col}_{row}_{i}"
                if ident not in components:
                    raise ValueError(f"{cell.supply} 缺少交流接口")
                visible[ident + ".p"] = net
                tip = components[ident].pins["p"]
                leg = boxes[cell.supply]["to"][0] if not schematic else next(iter(components[cell.legs[net][0]].pins.values()))[0]
                if not origin[0] < leg < tip[0] or ((round(leg, 4), tip[1]), tip) not in segments:
                    raise ValueError(f"{cell.supply} 的两个交流中点都须水平向右引出")
    if len(set(columns)) != len(columns):
        raise ValueError("不同相的全桥未独立成列")
    measured = check(sheet, profile)
    if not measured.ok:
        raise ValueError("级联图纸校验未通过 " + " · ".join(i.message for i in measured.errors))
    # Compare the drawn partition against source pins, independently of the projected netlist.
    partition = {(net, measured.nets[ref]) for ref, net in visible.items()}
    if len(partition) != len(set(visible.values())) or len(partition) != len({n for _, n in partition}):
        raise ValueError("图面实测端口连接与电路工程不一致")
