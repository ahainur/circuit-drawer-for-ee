"""Live whole-system view for repeated AC phases, series cells and a shared isolated stage."""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json

from .figure_candidates import _nets
from .figure_style import paper_profile, publication_label
from .blocks import TEXT_PAD
from .geometry import text_size
from .layout import Layout, SWITCHES, branch_pins
from .modules import _definitions
from .paper_branches import BranchConnectionsChanged
from .paper_panels import palette
from .paper_cells import displayed_cells
from .profiles import get_profile
from .validate import check
from .waveforms import _text


def _one(items):
    """An ambiguous electrical role is not a paper template match."""
    value, = items
    return value


def _phase_roles(definition):
    sheet = Layout.from_dict(definition["layout"])
    net = sheet.netlist
    def pair(e):
        return tuple(net[f"{e.id}.{pin}"] for pin in branch_pins(e.kind))
    def next_part(kind, node):
        el = _one(e for e in sheet.elements if e.kind == kind and node in pair(e))
        a, b = pair(el)
        return el, b if a == node else a
    def leg(mid):
        switches = [e for e in sheet.elements if e.kind in SWITCHES]
        return (_one(e for e in switches if pair(e)[1] == mid),
                _one(e for e in switches if pair(e)[0] == mid))
    def public(node):
        return _one(p for p, ref in definition["ports"].items() if net[ref] == node)

    grid = _one(e for e in sheet.elements if e.kind == "vac")
    trans = _one(e for e in sheet.elements if e.kind == "transformer")
    if set(trans.pins) != {"p1", "p2", "s1", "s2"}:
        return None
    neutral, source = pair(grid)
    lg, entry = next_part("L", source)
    primary = net[trans.id+".p1"]
    lr, lr_other = next_part("L", primary)
    cr, negative = next_part("C", net[trans.id+".p2"])
    left, right = (leg(net[trans.id+"."+pin]) for pin in ("s1", "s2"))
    top, bottom = pair(left[0])[0], pair(left[1])[1]
    if (pair(right[0])[0], pair(right[1])[1], lr_other) != (top, bottom, entry):
        return None
    cx = _one(e for e in sheet.elements if e.kind == "C" and set(pair(e)) == {top, bottom})
    clamp_lo = _one(e for e in sheet.elements if e.kind in SWITCHES and pair(e)[1] == negative)
    exit_node = pair(clamp_lo)[0]
    clamp = leg(exit_node)
    positive = pair(clamp[0])[0]
    devices = (grid, lg, lr, cr, trans, cx, *left, *right, *clamp)
    if (len({top, bottom, positive, negative, neutral, entry, exit_node}) != 7 or
            {e.id for e in devices} != {e.id for e in sheet.elements if e.kind != "port"}):
        return None
    return dict(grid=grid, lg=lg, lr=lr, cr=cr, trans=trans, cx=cx,
                left=left, right=right, clamp=clamp, entry=public(entry), exit=public(exit_node),
                rails=tuple(public(n) for n in (positive, negative, top, bottom)), neutral=public(neutral),
                nets=net)


@dataclass
class PhaseSystem:
    phases: list
    roles: dict
    strings: dict
    stage: str
    stage_ports: list
    cell_title: str
    stage_title: str
    board: list
    signature: str

    def presentation(self):
        return {"family": "isolated_multiphase", "representative": self.phases[0], "phases": self.phases,
                "series_cells": {k: [c[0] for c in v] for k, v in self.strings.items()},
                "phase_exits": {p: [p+"."+port for port in self.roles["rails"]] for p in self.phases},
                "stage": self.stage, "stage_ports": self.stage_ports, "external_bus_devices": self.board}


def describe(raw, assembly, groups):
    spec = raw.get("modules", {})
    if not assembly or raw.get("elements") or spec.get("parts"):
        return None
    definitions = _definitions(spec)
    families = defaultdict(list)
    instances = {i["id"]: i for i in spec.get("instances", [])}
    for i in instances.values():
        families[i["definition"]].append(i["id"])
    candidates = [(name, ids) for name, ids in families.items() if 2 <= len(ids) <= 3
                  and any(e["kind"] == "vac" for e in definitions[name]["layout"]["elements"])]
    if len(candidates) != 1:
        return None
    phase_type, phase_ids = candidates[0]
    phase_ids = sorted(phase_ids)
    def pub(i, p):
        ref = assembly.port_refs[f"{i}.{p}"]
        return min([ref, *groups[ref]])
    def ports(i):
        return definitions[instances[i]["definition"]]["ports"]
    try:
        roles = _phase_roles(definitions[phase_type])
        if not roles:
            return None
        rails = [pub(phase_ids[0], p) for p in roles["rails"]]
        if (len({pub(i, roles["neutral"]) for i in phase_ids}) != 1
                or any([pub(i, p) for p in roles["rails"]] != rails for i in phase_ids)):
            return None
        stage = _one(i for i in instances if len(ports(i)) == 4 and
                     {pub(i, p) for p in ports(i)} == set(rails) and
                     any(e["kind"] == "transformer" for e in
                         definitions[instances[i]["definition"]]["layout"]["elements"]))
        stage_ports = [_one(p for p in ports(stage) if pub(stage, p) == n) for n in rails]
        edges, cells, external = defaultdict(list), set(), []
        for i in instances.keys() - {stage, *phase_ids}:
            d = definitions[instances[i]["definition"]]
            a, b = ports(i)
            na, nb = pub(i, a), pub(i, b)
            if {na, nb} == set(rails[2:]) and all(e["kind"] in ("port", "R", "V", "C") for e in d["layout"]["elements"]):
                external.append(i)
                continue
            if not any(e["kind"] in SWITCHES for e in d["layout"]["elements"]) or na == nb:
                return None
            cells.add(i)
            edges[na].append((i, a, b, nb))
            edges[nb].append((i, b, a, na))
        incidence = Counter(pub(*ref.rsplit(".", 1)) for ref in assembly.port_refs)
        used, strings = set(), {}
        for phase in phase_ids:
            node, end = (pub(phase, roles[p]) for p in ("entry", "exit"))
            chain = []
            while node != end:
                i, a, b, node = _one(e for e in edges[node] if e[0] not in used)
                used.add(i)
                chain.append((i, a, b))
            if not chain or len({(a,b) for _,a,b in chain}) != 1:
                return None
            # An internal join may be omitted only when exactly the two
            # adjacent cell ports use it. Never conceal a load or other tap.
            for item, _, port in chain[:-1]:
                join = pub(item, port)
                if incidence[join] != 2:
                    return None
            strings[phase] = chain
        if cells != used or len({instances[i]["definition"] for i in used}) != 1:
            return None
        cell_def = instances[strings[phase_ids[0]][0][0]]["definition"]
        stage_def = instances[stage]["definition"]
        # Include measured and declared bindings: a swapped pair of symmetric phase names is meaningful.
        witness = [(ref, pub(*ref.rsplit(".", 1)), assembly.sheets.netlist.get(pin))
                   for ref, pin in sorted(assembly.port_refs.items())]
        devices = sorted((e.id, e.kind) for e in assembly.sheets.elements)
        partitions = sorted((pin, min([pin, *peers])) for pin, peers in groups.items())
        signature = sha256(json.dumps([witness, devices, partitions, strings], sort_keys=True).encode()).hexdigest()
        return PhaseSystem(phase_ids, roles, strings, stage, stage_ports,
                           definitions[cell_def].get("title", cell_def), definitions[stage_def].get("title", stage_def),
                           sorted(external), signature)
    except (KeyError, ValueError):
        return None


# Native paper coordinates in cm. The upper row follows the authored power flow;
# extra phases occupy two separate input and capacitor-return tracks above it.
LAYER_DX, LAYER_DY = .55, .48
CLASSIC_DX, CLASSIC_DY = .53, .43
GRID_Y, PRIMARY_LOW = 3.50, 2.42
BRIDGE_TOP, BRIDGE_BOTTOM = 4.40, 1.54
INPUT_TOP, INPUT_BOTTOM = .93, -.82
OUTPUT_PLUS, OUTPUT_MINUS = 15.02, 15.82


def _owns_windings(devices, net, rails, primary, secondary):
    """Trace each local converter circuit without crossing the magnetic isolation."""
    edges = defaultdict(set)
    for e in devices:
        pair = branch_pins(e.kind)
        if pair:
            a, b = (net(e, p) for p in pair)
            edges[a].add(b)
            edges[b].add(a)
    def reachable(start):
        seen, todo = {start}, [start]
        while todo:
            next_nodes = edges[todo.pop()] - seen
            seen.update(next_nodes)
            todo.extend(next_nodes)
        return seen
    left, right = reachable(rails[0]), reachable(rails[2])
    return (not left.intersection(right) and set([rails[1], *primary]) <= left
            and set([rails[3], *secondary]) <= right)


def _classic_inputs(sheet, data, prof, put, place, public, terminal):
    """Preserve the saved input, winding and layer positions of unversioned pages."""
    roles, phase = data.roles, data.phases[0]
    wire = sheet.wire
    grid, lg, lr, cr, tx = (roles[k] for k in ("grid", "lg", "lr", "cr", "trans"))
    node = roles["nets"]
    feed, primary, return_pin = node[grid.id+".b"], node[tx.id+".p1"], node[tx.id+".p2"]
    grid_x, tap, clamp_x = .15, 1.62, 3.10
    # Each sheet has its own visible terminals. Its lower-right cutout keeps the
    # shared DC stage outside the repeated phases, even in a monochrome print.
    x0, y0, x1, y1 = 1.37, -1.00, 13.72, 4.68
    notch_x, notch_y = 3.86, 1.31
    cutout = [(notch_x-x0)/(x1-x0), (notch_y-y0)/(y1-y0)]
    regions = sheet.extra["regions"] = []
    for j in reversed(range(len(data.phases))):
        dx, dy = j*CLASSIC_DX, j*CLASSIC_DY
        regions.append({"id": "layer"+str(j), "from": [x0+dx,y0+dy], "to": [x1+dx,y1+dy],
                        "cutout": cutout, "fill": "#ffffff" if j == 0 else "#f8faf9",
                        "border": "dashed", "border_color": "#55605c", "border_width": .47,
                        "corner_radius": .09, "shadow": True})
    neutral_y = 2.32
    put(phase, grid, {"a": (grid_x, neutral_y), "b": (grid_x, GRID_Y)}, "left")
    neutral_x = -.90
    terminal(public(phase, roles["neutral"]), (neutral_x, neutral_y), _text(roles["neutral"]), "below")
    wire((grid_x, neutral_y), (neutral_x, neutral_y))
    place(lg, feed, (grid_x, GRID_Y), (tap, GRID_Y), "below")
    place(lr, primary, (5.22, GRID_Y), (4.00, GRID_Y), "below")
    wire((tap, GRID_Y), (4.00, GRID_Y))
    wire((5.22, GRID_Y), (6.15, GRID_Y))
    put(phase, tx, {"p1": (6.15, GRID_Y), "p2": (6.15, PRIMARY_LOW),
                    "s1": (6.93, GRID_Y), "s2": (6.93, PRIMARY_LOW)})
    wire((6.15, PRIMARY_LOW), (5.45, PRIMARY_LOW))
    place(cr, return_pin, (5.45, PRIMARY_LOW), (5.45, 1.41), "left")
    wire((5.45, 1.41), (5.45, INPUT_BOTTOM))
    sheet.hop((5.45, INPUT_TOP))

    for j, other in enumerate(data.phases[1:], 1):
        dx, dy = j*CLASSIC_DX, j*CLASSIC_DY
        y, edge = y1+dy-.10, x0+dx
        small_source = deepcopy(grid)
        small_source.opts["scale"] = .62
        put(other, small_source, {"a":(neutral_x,y), "b":(grid_x,y)}, label=False)
        name = _text(other)
        name_width = text_size(name, prof.font_pt)[0]
        sheet.text((neutral_x-max(.30,name_width/2+.10), y+.045*(2*j-3)), name)
        place(lg, feed, (grid_x, y), (edge, y), owner=other, label=False)
        terminal(public(other, roles["entry"]), (edge,y), bare=False)
        # The hidden plate owns the winding endpoint. Its visible capacitor returns
        # to the same physical DC-negative bus as the representative phase.
        port_x, port_y = notch_x+dx, -.13+j*.32
        cx = port_x+.25
        terminal(f"{other}/{tx.id}.p2", (port_x,port_y), bare=False)
        wire((port_x,port_y), (cx,port_y))
        small_cap = deepcopy(cr)
        small_cap.opts["scale"] = .65
        place(small_cap, return_pin, (cx,port_y), (cx,INPUT_BOTTOM), owner=other, label=False)
        terminal(public(other,roles["rails"][1]), (cx,INPUT_BOTTOM))
        py = INPUT_TOP+j*.205
        terminal(public(other,roles["rails"][0]), (port_x,py), bare=False)
        wire((port_x,py), (cx,py), (cx,INPUT_TOP))
        for level, rail, port in ((BRIDGE_TOP, OUTPUT_PLUS, 2), (BRIDGE_BOTTOM, OUTPUT_MINUS, 3)):
            ey = level+dy
            terminal(public(other,roles["rails"][port]), (x1+dx,ey), bare=False)
            wire((x1+dx,ey), (rail,ey))
            if port == 3:
                sheet.hop((OUTPUT_PLUS,ey))
    neutral_top = y1+(len(data.phases)-1)*CLASSIC_DY-.10
    wire((neutral_x,neutral_y), (neutral_x,neutral_top))
    return tap, clamp_x


def project(raw, panel, profile, checked=None, *, surface=None):
    slanted = panel.get("slanted_bus", False)
    modern = "layout_version" in panel or slanted
    colors = palette(surface)
    nets, report, assembly = checked or _nets(raw, profile)
    data = describe(raw, assembly, nets) if report.ok else None
    if not data or data.signature != panel["connection_signature"]:
        raise BranchConnectionsChanged("代表相、串联单元或共用变换级的接线已改变，请重新生成整机图")
    sheet = Layout("Multiphase power circuit")
    sheet.extra.update(drawing_scale=[1, 1], blocks=[])
    roles, phase = data.roles, data.phases[0]
    prof = paper_profile(get_profile(profile), raw)
    def key(pin):
        return min([pin, *nets[pin]])
    def terminal(ref, xy, label=None, side="above", *, bare=True):
        ident = f"@terminal{len(sheet.elements)}"
        sheet.add(ident, "port", label, side, p=xy, bare=bare)
        sheet.netlist[ident+".p"] = key(ref)
    def put(owner, el, pins, side=None, label=True):
        ident = owner+"/"+el.id
        opts = {k: v for k, v in el.opts.items() if k in ("ratio", "dots", "scale", "mirror", "invert", "diode", "symbol_style")}
        sheet.add(ident, el.kind, publication_label(el.label) if label else None, side or el.label_pos, **pins, **opts)
        for pin in pins:
            ref = f"{ident}.{pin}"
            sheet.netlist[ref] = key(ref)
    def place(el, start_node, start, end, side=None, *, owner=phase, label=True):
        a, b = branch_pins(el.kind)
        if roles["nets"][el.id+"."+a] != start_node:
            a, b = b, a
        put(owner, el, {a: start, b: end}, side, label)
    def public(owner, port):
        return assembly.port_refs[f"{owner}.{port}"]
    def block(text, left, bottom, right, top, fill):
        item = {"id": f"unit{len(sheet.extra['blocks'])}", "text": text,
                "from": [left, bottom], "to": [right, top], "fill": fill, "corner_radius": .06}
        if modern:
            item.update(corner_radius=.12, shadow=True, border="none", color=colors["ink"])
        sheet.extra["blocks"].append(item)
    wire = sheet.wire
    node = roles["nets"]
    if modern:
        grid, lg, lr, cr, tx = (roles[k] for k in ("grid", "lg", "lr", "cr", "trans"))
        feed, primary, return_pin = node[grid.id+".b"], node[tx.id+".p1"], node[tx.id+".p2"]
        # A phase owns a separate input column. Mirror the exposed edge of
        # its sheet at the input and output; do not wind hidden phases around
        # the front one. Only the four nets proved common in describe form buses.
        tap, clamp_x = 2.18, 3.02
        x0, y0, x1, y1 = 1.18, -1.08, 13.68, 4.72
        notch_x, notch_y = 4.44, 1.31
        cutout = [(notch_x-x0)/(x1-x0), (notch_y-y0)/(y1-y0)]
        regions = sheet.extra["regions"] = []
        step = LAYER_DY if slanted else LAYER_DX
        # A horizontal stub separates all junction dots from the rounded
        # corners. The top return needs clearance on both sides of its hop.
        stub, hop_clearance = .29, .35
        # One rail in front, with the rear branches above it. Reserve a
        # 2 mm track per additional phase and space under the rounded corner.
        inlet_pitch = .20
        inlet = min(INPUT_TOP, notch_y-.18-inlet_pitch*(len(data.phases)-1)) if slanted else INPUT_TOP
        inlet_x = notch_x+(len(data.phases)-1)*step+.20
        inlet_taps = [(inlet_x+j*inlet_pitch, inlet+j*inlet_pitch) for j in range(len(data.phases))]
        outer_x = x1+(len(data.phases)-1)*step+stub
        plus = outer_x+hop_clearance if slanted else OUTPUT_PLUS
        minus = max(OUTPUT_MINUS, plus+2*hop_clearance)
        if slanted and len({key(public(phase,p)) for p in roles["rails"]}) != len(roles["rails"]):
            raise ValueError("相输出的正负端或隔离级两侧未分离，不能绘制斜母线")
        neutral_y = -.46
        column = .72
        grid_x = .78
        neutral_x = grid_x-(len(data.phases)-1)*column-.20
        wire((neutral_x, neutral_y), (grid_x, neutral_y))
        terminal(public(phase, roles["neutral"]), (neutral_x, neutral_y), _text(roles["neutral"]), "below", bare=False)
        for j in reversed(range(len(data.phases))):
            owner = data.phases[j]
            dx, dy = j*step, j*LAYER_DY
            left, top = x0+dx, y1+dy
            regions.append({"id": "layer"+str(j), "from": [left,y0+dy], "to": [x1+dx,top],
                            "cutout": cutout, "fill": colors["layers"][j],
                            "border": "none", "shadow": True, "corner_radius": .12})
            name = _text("Phase "+owner)
            sheet.text((left+.27+text_size(name, prof.font_pt)[0]/2, top-LAYER_DY/2), name)
            x = grid_x-j*column
            y = top-LAYER_DY/2 if j else GRID_Y
            outer = j == len(data.phases)-1
            put(owner, grid, {"a": (x,neutral_y), "b": (x,.69)}, "left", label=outer)
            place(lg, feed, (x,.69), (x,y), "left", owner=owner, label=outer)
            if j == 0:
                wire((x,y), (tap,y), (3.98,y))
                continue
            wire((x,y), (left,y))
            terminal(public(owner, roles["entry"]), (left,y), bare=False)
            # The winding return is a private node. Its capacitor goes to the
            # common negative rail; the upper tap is a distinct public port.
            cx = notch_x+(len(data.phases)-1)*step+.28+(j-1)*step
            # Leave the hidden winding at the edge of its own sheet and
            # carry its private return to the capacitor without touching a rail.
            cap_top = .12+(j-1)*.32 if slanted else .16+(j-1)*.38
            port_x = notch_x+dx
            terminal(f"{owner}/{tx.id}.p2", (port_x,cap_top), bare=False)
            wire((port_x,cap_top), (cx,cap_top))
            small_cap = deepcopy(cr)
            small_cap.opts["scale"] = .64
            place(small_cap, return_pin, (cx,cap_top), (cx,INPUT_BOTTOM), owner=owner, label=False)
            # The rear return must start ON the exposed bottom edge. Dropping
            # a dot on the bus alone conceals the gap below a translated layer.
            lower = (port_x-step/2, y0+dy)
            terminal(public(owner, roles["rails"][1]), lower, bare=False)
            wire(lower, (lower[0], INPUT_BOTTOM))
            high = public(owner, roles["rails"][0])
            if slanted:
                edge = (port_x, inlet_taps[j][1])
                terminal(high, edge, bare=False)
                terminal(high, inlet_taps[j])
                wire(edge, inlet_taps[j])
            else:
                terminal(high, (port_x,INPUT_TOP))
            for level, rail, port in ((BRIDGE_TOP, plus, 2), (BRIDGE_BOTTOM, minus, 3)):
                ey = level+dy
                terminal(public(owner,roles["rails"][port]), (x1+dx,ey), bare=False)
                wire((x1+dx,ey), (x1+dx+stub if slanted else rail,ey))
                if not slanted and port == 3:
                    sheet.hop((plus,ey))
        place(lr, primary, (5.39,GRID_Y), (3.98,GRID_Y), "above")
        wire((5.39,GRID_Y), (6.15,GRID_Y))
        put(phase, tx, {"p1": (6.15, GRID_Y), "p2": (6.15, PRIMARY_LOW),
                        "s1": (6.93, GRID_Y), "s2": (6.93, PRIMARY_LOW)})
        return_x = notch_x-.37
        wire((6.15, PRIMARY_LOW), (return_x, PRIMARY_LOW))
        place(cr, return_pin, (return_x, PRIMARY_LOW), (return_x, 1.32), "left")
        wire((return_x,1.32), (return_x,INPUT_BOTTOM))
        sheet.hop((return_x,inlet))
        if slanted:
            high = public(phase, roles["rails"][0])
            terminal(high, (notch_x, inlet), bare=False)
            terminal(high, inlet_taps[0])
            wire(*inlet_taps)
    else:
        tap, clamp_x = _classic_inputs(sheet, data, prof, put, place, public, terminal)
        inlet, plus, minus = INPUT_TOP, OUTPUT_PLUS, OUTPUT_MINUS

    for leg, x in ((roles["left"], 9.05), (roles["right"], 11.25)):
        high, low = leg
        p, q = branch_pins(high.kind)
        put(phase, high, {p: (x, BRIDGE_TOP), q: (x, GRID_Y+.05)}, "right")
        p, q = branch_pins(low.kind)
        put(phase, low, {p: (x, PRIMARY_LOW-.05), q: (x, BRIDGE_BOTTOM)}, "right")
        wire((x, GRID_Y+.05), (x, PRIMARY_LOW-.05))
    wire((6.93, GRID_Y), (9.05, GRID_Y))
    wire((6.93, PRIMARY_LOW), (11.25, PRIMARY_LOW))
    sheet.hop((9.05, PRIMARY_LOW))
    top_node = node[roles["left"][0].id+"."+branch_pins(roles["left"][0].kind)[0]]
    place(roles["cx"], top_node, (13.18, BRIDGE_TOP), (13.18, BRIDGE_BOTTOM), "left")
    for level, rail, port in ((BRIDGE_TOP, plus, 2), (BRIDGE_BOTTOM, minus, 3)):
        if slanted:
            points = [(x1+j*step+stub,level+j*LAYER_DY) for j in range(len(data.phases))]
            for owner, xy in zip(data.phases, points):
                terminal(public(owner,roles["rails"][port]), xy)
            wire((9.05, level), *points, (rail,points[-1][1]))
        else:
            wire((9.05, level), (rail, level))
    sheet.hop((plus, BRIDGE_BOTTOM+((len(data.phases)-1)*LAYER_DY if slanted else 0)))

    # The representative string may be longer than the drawing. The box count
    # and both public terminals are traced; the live inset shows one actual cell.
    chain = data.strings[phase]
    title = data.cell_title
    if modern:
        # The measured cell column between grid and clamp holds three
        # regular boxes with leads, or two taller boxes and an ellipsis.
        limit = 3 if text_size(_text(title+" 1"), prof.font_pt)[1]+2*TEXT_PAD <= .68 else 2
        visible = displayed_cells(len(chain), limit)
        previous_bottom = GRID_Y
        for index, position in enumerate(visible):
            i, a, b = chain[position]
            pitch = 2.51 / len(visible)
            top = 3.16 - index*pitch
            text = title+" "+str(position+1)
            label = _text(text)
            w, h = text_size(label, prof.font_pt)
            bottom = top-max(.58, h+2*TEXT_PAD)
            half = max(.70, w/2+TEXT_PAD)
            block(label, tap-half, bottom, tap+half, top, colors["emphasis"])
            terminal(public(i, a), (tap,top))
            terminal(public(i, b), (tap,bottom))
            if index and position > visible[index-1]+1:
                sheet.text((tap,(top+previous_bottom)/2), r"$\vdots$")
                # Anchor each side of the break to a real omitted terminal.
                # No wire crosses the gap between these distinct nodes.
                upper, lower = chain[visible[index-1]+1], chain[position-1]
                stub = (previous_bottom-top)/6
                wire((tap, previous_bottom), (tap, previous_bottom-stub))
                terminal(public(upper[0], upper[1]), (tap, previous_bottom-stub))
                terminal(public(lower[0], lower[2]), (tap, top+stub))
                wire((tap, top+stub), (tap, top))
            else:
                wire((tap,previous_bottom), (tap,top))
            previous_bottom = bottom
        cmid = .06
        wire((tap,previous_bottom), (tap,cmid), (clamp_x,cmid))
    else:
        visible = chain if len(chain) <= 3 else [chain[0], chain[-1]]
        for index, (i, a, b) in enumerate(visible):
            drawn = len(visible)
            pitch = 2.46 / drawn
            top = 3.19 - index*pitch
            label = _text(title+" "+str(index+1 if index == 0 or len(chain) <= 3 else len(chain)))
            w, h = text_size(label, prof.font_pt)
            bottom = top - max(.59, h + 2*TEXT_PAD)
            edge = 2.13
            block(label, edge, bottom, edge+max(1.35, w+2*TEXT_PAD), top, "teal")
            ia, ib = top-.13, bottom+.13
            terminal(public(i, a), (edge,ia))
            terminal(public(i, b), (edge,ib))
            if index == 0:
                wire((tap,GRID_Y), (tap,ia), (edge,ia))
            elif len(chain) <= 3:
                wire((edge,previous_bottom), (tap,previous_bottom), (tap,ia), (edge,ia))
            else:
                sheet.text((edge+.64,top+.36), r"$\vdots$")
            previous_bottom = ib
        cmid = .06
        wire((edge,ib), (tap,ib), (tap,cmid), (clamp_x,cmid))
    for el, y1, y2 in ((roles["clamp"][0], inlet, .12), (roles["clamp"][1], .00, INPUT_BOTTOM)):
        p, q = branch_pins(el.kind)
        put(phase, el, {p: (clamp_x,y1), q: (clamp_x,y2)}, "right" if modern else "left")
    wire((clamp_x,.12), (clamp_x,.00))
    # Leave a little extension around each endpoint so the bridge rails read as buses.
    stage_left, stage_right = 8.38, 13.52
    spec = raw["modules"]
    stage_instance = next(i for i in spec["instances"] if i["id"] == data.stage)
    stage = _definitions(spec)[stage_instance["definition"]]
    stage_devices = Layout.from_dict(stage["layout"]).elements
    windings = [e for e in stage_devices if e.kind == "transformer"]
    port_keys = [key(public(data.stage, p)) for p in data.stage_ports]
    transformer = windings[0] if len(windings) == 1 else None
    standard = ("p1", "p2", "s1", "s2")
    divisible = False
    if transformer:
        def local_net(el, pin):
            return key(data.stage+"/"+el.id+"."+pin)
        pin_keys = {p: local_net(transformer, p) for p in transformer.pins}
        # A centre tap is shown as a direct return only when the source graph proves that join.
        divisible = (set(standard) <= pin_keys.keys() <= set(standard) | {"sct"} and
                     len(set(pin_keys.values())) == len(pin_keys) and
                     not {pin_keys[p] for p in standard} & set(port_keys) and
                     ("sct" not in pin_keys or pin_keys["sct"] == port_keys[3]) and
                     _owns_windings(stage_devices, local_net, port_keys, [pin_keys[p] for p in standard[:2]],
                                    [pin_keys[p] for p in standard[2:]]))
    stage_fill = colors["accent"] if modern else "none"
    if divisible:
        for left, right, icon in ((stage_left, 9.97, "dcac"), (11.93, stage_right, "acdc")):
            block("", left, INPUT_BOTTOM-.07, right, INPUT_TOP+.07, stage_fill)
            sheet.extra["blocks"][-1]["icon"] = icon
            if modern:
                sheet.extra["blocks"][-1]["color"] = colors["feedback"]
            if modern and colors["dual"]:
                # Thin tinted edge on a functional symbol, not on the large backplates.
                sheet.extra["blocks"][-1].update(border="solid", border_width=.4)
        pins = {"p1": (10.50,.61), "p2": (10.50,-.49), "s1": (11.23,.67), "s2": (11.23,-.59)}
        if "sct" in pin_keys:
            pins["sct"] = (11.23,.04)
        miniature = deepcopy(transformer)
        miniature.opts.pop("ratio", None)
        miniature.opts["scale"] = .73
        put(data.stage, miniature, pins, label=False)
        for p in standard:
            x, y = pins[p]
            end = 9.97 if p.startswith("p") else 11.93
            wire((x,y), (end,y))
            terminal(data.stage+"/"+transformer.id+"."+p, (end,y))
        if "sct" in pins:
            # Carry the tap below the rectifier outline; a line on its border would
            # visually merge the isolated negative return and the converter pictogram.
            tap_y = INPUT_BOTTOM-.28
            wire(pins["sct"], (11.61,.04), (11.61,tap_y), (stage_right+.35,tap_y),
                 (stage_right+.35,INPUT_BOTTOM))
            sheet.hop((11.61,pins["s2"][1]))
        sheet.text((10.83,1.11), _text(data.stage_title))
    else:
        block(_text(data.stage_title), stage_left, INPUT_BOTTOM-.07, stage_right, INPUT_TOP+.07, stage_fill)
    for el in stage_devices:
        if el.kind != "C":
            continue
        a, b = (key(f"{data.stage}/{el.id}.{p}") for p in ("a", "b"))
        rails = [key(public(data.stage, p)) for p in data.stage_ports[:2]]
        if {a, b} == set(rails):
            levels = (inlet, INPUT_BOTTOM) if a == rails[0] else (INPUT_BOTTOM, inlet)
            put(data.stage, el, {p: (6.87,y) for p,y in zip(("a","b"), levels)}, "right")
            break
    for index, (level, end, side) in enumerate(((inlet, stage_left, clamp_x), (INPUT_BOTTOM, stage_left, clamp_x),
                                               (INPUT_TOP, stage_right, plus), (INPUT_BOTTOM, stage_right, minus))):
        wire((side, level), (end, level))
        terminal(public(data.stage, data.stage_ports[index]), (end, level))
    bus_top = BRIDGE_TOP+(len(data.phases)-1)*(LAYER_DY if modern else CLASSIC_DY)+.10
    for x, y, label, port in ((plus,INPUT_TOP,"$+$",2), (minus,INPUT_BOTTOM,"$-$",3)):
        wire((x, bus_top), (x,y))
        terminal(public(data.stage, data.stage_ports[port]), (x,bus_top), label, "right")
    if modern:
        for i, y in enumerate((inlet-.26, INPUT_BOTTOM+.26)):
            sheet.text((7.94, y), _text(data.stage_ports[i]))
    else:
        ret = public(data.stage, data.stage_ports[1])
        terminal(ret, (6.02, INPUT_BOTTOM), _text(assembly.sheets.netlist[ret].removeprefix("global:")), "above")
        tapped = divisible and "sct" in pins
        stage_floor = INPUT_BOTTOM-(.46 if tapped else .22)
        sheet.extra["regions"].append({
            "id": "isolated", "from": [8.17, stage_floor], "to": [13.96 if tapped else 13.74, 1.39],
            "fill": "#ffffff", "border": "dashed", "border_color": "#55605c",
            "corner_radius": .09, "border_width": .47, "shadow": True})
    measured = check(sheet, prof)
    if any(i.code == "drawing-scale-width" for i in measured.errors):
        # A long user-assigned phase name can extend beyond the normal symbol grid.
        del sheet.extra["drawing_scale"]
        measured = check(sheet, prof)
    if not measured.ok:
        raise ValueError("整机图引脚校验未通过 " + " · ".join(i.message for i in measured.errors))
    return sheet.to_dict()
