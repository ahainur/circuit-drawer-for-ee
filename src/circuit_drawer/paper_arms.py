"""Live paper views of six series arms feeding a three-phase star load."""
from collections import defaultdict
import hashlib
import json
from typing import NamedTuple

from .blocks import TEXT_PAD
from .figure_candidates import _nets
from .figure_style import paper_profile, publication_label
from .geometry import text_size
from .layout import Layout
from .modules import _definitions
from .paper_branches import BranchConnectionsChanged
from .paper_cells import displayed_cells
from .paper_panels import palette
from .profiles import get_profile
from .validate import check
from .waveforms import _text


class Span(NamedTuple):
    """Two public pin references in the direction they are read on the page."""
    first: str
    last: str

    @property
    def owner(self):
        return self.first.rsplit(".", 1)[0]

    def reverse(self):
        return Span(self.last, self.first)


def _public_nets(raw, assembly, nets):
    pins = dict(assembly.port_refs)
    for element in raw["elements"]:
        for pin in element["pins"]:
            ref = f"{element['id']}.{pin}"
            pins[ref] = ref
    return {ref: min([pin, *nets[pin]]) for ref, pin in pins.items()}


def describe(raw, assembly, nets):
    spec = raw.get("modules", {})
    instances = spec.get("instances", [])
    if not assembly or not instances or spec.get("parts") or len({i["definition"] for i in instances}) != 1:
        return None
    by_kind = defaultdict(list)
    for element in raw.get("elements", []):
        by_kind[element["kind"]].append(element["id"])
    if {k: len(ids) for k, ids in by_kind.items()} != {"V": 1, "L": 6, "R": 3}:
        return None
    # Include every exposed terminal, even a tap that makes an apparent series
    # string ineligible. Network keys are measured in the full electrical assembly.
    node = _public_nets(raw, assembly, nets)
    opposite, peers = {}, defaultdict(set)
    terminals = defaultdict(list)
    for ref, net in node.items():
        peers[net].add(ref)
        terminals[ref.rsplit(".", 1)[0]].append(ref)
    if any(len(pins) != 2 for pins in terminals.values()):
        return None
    for a, b in terminals.values():
        opposite[a], opposite[b] = b, a
    cells = {i["id"] for i in instances}
    inductors = set(by_kind["L"])
    loads = sorted(by_kind["R"])
    common = set.intersection(*({node[r] for r in terminals[i]} for i in loads))
    if len(common) != 1:
        return None
    star = common.pop()
    if len(peers[star]) != 3:
        return None
    source, = by_kind["V"]
    rails = {node[f"{source}.b"]: "upper", node[f"{source}.a"]: "lower"}
    if len(rails) != 2 or any(len(peers[key]) != 4 for key in rails):
        return None
    used, phases = set(), []
    for load in loads:
        neutral = next(pin for pin in terminals[load] if node[pin] == star)
        tap = opposite[neutral]
        starts = peers[node[tap]] - {tap}
        if len(starts) != 2:
            return None
        phase = {"load": Span(tap, neutral)}
        for start in sorted(starts):
            path = [Span(start, opposite[start])]
            if path[0].owner not in inductors or path[0].owner in used:
                return None
            used.add(path[0].owner)
            end = node[path[-1].last]
            while end not in rails:
                following = peers[end] - {path[-1].last}
                if len(following) != 1:
                    return None
                entry, = following
                step = Span(entry, opposite[entry])
                if step.owner not in cells or step.owner in used:
                    return None
                used.add(step.owner)
                path.append(step)
                end = node[step.last]
            side = rails[end]
            # A repeated symbol may only represent cells traversed the same way.
            orientations = {s.first.rsplit(".", 1)[1] for s in path[1:]}
            if len(orientations) != 1 or side in phase:
                return None
            phase[side] = [s.reverse() for s in reversed(path)] if side == "upper" else path
        phases.append(phase)
    if used != cells | inductors:
        return None
    # Keep each leg in its column when the loads are exchanged.
    phases.sort(key=lambda phase: phase["upper"][-1].owner)
    signature = hashlib.sha256(json.dumps([source, phases], sort_keys=True).encode()).hexdigest()
    return {"source": source, "phases": phases, "signature": signature}


def representative(data, instance):
    for phase in data["phases"]:
        for side, cells in (("upper", phase["upper"][:-1]), ("lower", phase["lower"][1:])):
            if instance in (s.owner for s in cells):
                return phase, side, cells
    raise BranchConnectionsChanged("代表桥臂的实例已改变，请重新生成论文图")


def _node_label(raw, ref):
    return _text(raw.get("netlist", {}).get(ref) or ref)


def _terminal(sheet, keys, public, at, label=None, side="above", bare=True, **opts):
    # Synthetic port IDs live in a separate namespace from the source device IDs.
    name = f"@terminal{len(sheet.elements)}"
    sheet.add(name, "port", label, side, p=at, bare=bare, **opts)
    sheet.netlist[name + ".p"] = keys[public]


def _device(sheet, keys, elements, span, start, end, side):
    source = elements[span.owner]
    pins = {ref.rsplit(".", 1)[1]: at for ref, at in zip(span, (start, end))}
    # Keep the original electrical symbol and polarity. Placement and lettering
    # on a projection use the paper profile and the new axis.
    opts = {k: v for k, v in source.get("opts", {}).items() if k in ("battery", "invert", "symbol_style")}
    sheet.add(span.owner, source["kind"], publication_label(source.get("label") or _text(span.owner)), side, **pins, **opts)
    sheet.netlist.update({ref: keys[ref] for ref in span})


def _box_width(label, font):
    return max(CELL_WIDTH, text_size(label, font)[0] + 2 * TEXT_PAD)


def _cell_box(sheet, keys, cells, start, end, label, font, *, vertical):
    x, y = start
    u, v = end
    if vertical:
        width = _box_width(label, font)
        corner, opposite = [x - width / 2, v], [x + width / 2, y]
    else:
        corner, opposite = [x, y - CELL_HEIGHT / 2], [u, v + CELL_HEIGHT / 2]
    sheet.extra["blocks"].append({"id": f"cells{len(sheet.extra['blocks'])}", "text": label,
                                  "from": corner, "to": opposite, "fill": "teal",
                                  "color": "#294943", "corner_radius": .06})
    for ref, at in ((cells[0].first, start), (cells[-1].last, end)):
        name = _text(ref.rsplit(".", 1)[1])
        if vertical:
            clearance = text_size(name, font)[1] / 2 + .12
            offset = [.25, clearance if at == start else -clearance]
        else:
            offset = [0, CELL_HEIGHT / 2]
        _terminal(sheet, keys, ref, at, name, "right" if vertical else "above", label_offset=offset)


# Printed cm. The centre corridor has three independent load tracks; the
# plateaus above and below it fit a standard bipole and a two-terminal box.
PHASE_PITCH = 3.0
CELL_WIDTH, CELL_HEIGHT = 1.95, .66
CELL_Y, RAIL_Y = 2.14, 2.94
COIL_OUTER, COIL_INNER = 1.76, .90
LOAD_PITCH = .84


def _overview(sheet, raw, data, keys, elements, font):
    source = data["source"]
    supply = Span(f"{source}.b", f"{source}.a")
    _device(sheet, keys, elements, supply, (0, RAIL_Y), (0, -RAIL_Y), "left")
    definition = raw["modules"]["instances"][0]["definition"]
    title = _text(_definitions(raw["modules"])[definition].get("title") or definition)
    counts = {len(phase[side]) - 1 for phase in data["phases"] for side in ("upper", "lower")}
    labels = {count: rf"{count} $\times$ {title}" for count in counts}
    pitch = max(PHASE_PITCH, max(_box_width(label, font) for label in labels.values()) + .8)
    for ref, y in zip(supply, (RAIL_Y, -RAIL_Y)):
        _terminal(sheet, keys, ref, (0, y), _node_label(raw, ref), "left")
        sheet.wire((0, y), (3 * pitch, y))
    end = 4 * pitch + .65
    for i, phase in enumerate(data["phases"]):
        x = (i + 1) * pitch
        for side, sign in (("upper", 1), ("lower", -1)):
            path = phase[side]
            cells = path[:-1] if sign == 1 else path[1:]
            centre = sign * CELL_Y
            top, bottom = centre + CELL_HEIGHT / 2, centre - CELL_HEIGHT / 2
            _cell_box(sheet, keys, cells, (x, top), (x, bottom), labels[len(cells)], font, vertical=True)
            coil = path[-1] if sign == 1 else path[0]
            ys = (COIL_OUTER, COIL_INNER) if sign == 1 else (-COIL_INNER, -COIL_OUTER)
            _device(sheet, keys, elements, coil, (x, ys[0]), (x, ys[1]), "left")
            sheet.wire((x, sign * RAIL_Y), (x, top if sign == 1 else bottom))
            sheet.wire((x, bottom if sign == 1 else top), (x, sign * COIL_OUTER))
        y = (1 - i) * LOAD_PITCH
        load = phase["load"]
        sheet.wire((x, COIL_INNER), (x, y), (x, -COIL_INNER))
        sheet.wire((x, y), (end - 2.1, y))
        _device(sheet, keys, elements, load, (end - 2.1, y), (end, y), "above")
        sheet.text((x + .62, y + .20), _node_label(raw, load.first))
        for j in range(i+1, 3):
            sheet.hop(((j+1) * pitch, y))
    sheet.wire((end, LOAD_PITCH), (end, 0), (end, -LOAD_PITCH))
    star = data["phases"][1]["load"].last
    _terminal(sheet, keys, star, (end, 0), _node_label(raw, star), "right")


def _arm(sheet, raw, data, keys, elements, phase, side, font, focus, width, *, compact):
    instances = {i["id"]: i for i in raw["modules"]["instances"]}
    path = phase[side]
    rail = data["source"] + (".b" if side == "upper" else ".a")
    phase_pin = phase["load"].first
    start, end = (rail, phase_pin) if side == "upper" else (phase_pin, rail)
    _terminal(sheet, keys, start, (0, 0), _node_label(raw, start), "left", bare=False)
    port_width = max(text_size(_text(ref.rsplit(".", 1)[1]), font)[0] for span in path for ref in span)
    gap = max(.75, port_width + 2 * TEXT_PAD)
    # describe() has already proved continuity, orientation and that no
    # inter-cell node has a third terminal. Preserve the selected inset.
    visible = set(instances)
    if compact:
        cells = [s for s in path if s.owner in instances]
        selected = next(i for i, s in enumerate(cells) if s.owner == focus)
        capacity = min(3, int((width-CELL_WIDTH-2*gap)/(CELL_WIDTH+gap)))
        visible = {cells[i].owner for i in displayed_cells(len(cells), capacity, focus=selected)}
    x = 0
    skipped = []
    for span in path:
        if span.owner in instances and span.owner not in visible:
            skipped.append(span)
            continue
        left = x + gap
        if skipped:
            # Both exposed ends keep their own net. The horizontal dots
            # occupy the label gap, without joining the two terminals.
            left += CELL_HEIGHT
            sheet.text(((x+left)/2, 0), r"$\cdots$")
            stub = CELL_HEIGHT/3
            sheet.wire((x, 0), (x+stub, 0))
            _terminal(sheet, keys, skipped[0].first, (x+stub, 0))
            _terminal(sheet, keys, skipped[-1].last, (left-stub, 0))
            sheet.wire((left-stub, 0), (left, 0))
            skipped.clear()
        else:
            sheet.wire((x, 0), (left, 0))
        if span.owner in instances:
            title = publication_label(instances[span.owner].get("appearance", {}).get("title") or _text(span.owner))
            x = left + _box_width(title, font)
            _cell_box(sheet, keys, [span], (left, 0), (x, 0), title, font, vertical=False)
        else:
            x = left + CELL_WIDTH
            _device(sheet, keys, elements, span, (left, 0), (x, 0), "above")
    sheet.wire((x, 0), (x + .65, 0))
    _terminal(sheet, keys, end, (x + .65, 0), _node_label(raw, end), "right", bare=False)


def project(raw, panel, profile, checked=None, *, surface=None):
    nets, report, assembly = checked or _nets(raw, profile)
    if not report.ok:
        raise ValueError("原工程校验未通过，无法生成桥臂论文图")
    data = describe(raw, assembly, nets)
    if not data or data["signature"] != panel["connection_signature"]:
        raise BranchConnectionsChanged("桥臂、相端或星点的实测接线已改变，请重新生成论文图")
    elements = {e["id"]: e for e in raw["elements"]}
    keys = _public_nets(raw, assembly, nets)
    sheet = Layout("Series arms")
    sheet.extra.update(blocks=[], drawing_scale=[1, 1])
    prof = paper_profile(get_profile(profile), raw)
    if panel["kind"] == "arm_overview":
        _overview(sheet, raw, data, keys, elements, prof.font_pt)
    else:
        phase, side, _ = representative(data, panel["instance"])
        _arm(sheet, raw, data, keys, elements, phase, side, prof.font_pt, panel["instance"],
             prof.width_cm-2*prof.margin_mm/10, compact="layout_version" in panel)
    if surface:
        colors = palette(surface)
        for block in sheet.extra["blocks"]:
            block.update(border="none", shadow=True, corner_radius=.11, color=colors["ink"],
                         fill=colors["emphasis"])
    measured = check(sheet, prof)
    if not measured.ok:
        raise ValueError("桥臂子图校验未通过 " + " · ".join(i.message for i in measured.errors))
    return sheet.to_dict()
