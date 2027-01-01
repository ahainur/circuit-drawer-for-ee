"""Live partial views of repeated modules, using the native layout and pin checker."""
from collections import defaultdict
import hashlib
import json

from .figure_candidates import _nets
from .layout import Layout
from .modules import _definitions
from .profiles import get_profile
from .validate import check
from .waveforms import _text


class BranchConnectionsChanged(ValueError):
    """The saved panel describes an earlier partition of the physical pins."""


def describe(raw, ids, assembly, nets):
    """Find boundary L/C legs whose far endpoint is an unambiguous device pin."""
    spec = raw.get("modules", {})
    instances = {i["id"]: i for i in spec.get("instances", [])}
    if not assembly or any(i not in instances for i in ids):
        raise ValueError("分相支路引用的实例已移除，请重新生成论文图")
    families = {instances[i]["definition"] for i in ids}
    if len(families) != 1:
        raise ValueError("分相支路的实例需要来自同一模块定义")
    definition = _definitions(spec)[families.pop()]
    layout = Layout.from_dict(definition["layout"])
    boundary = defaultdict(list)
    for port, ref in definition["ports"].items():
        boundary[layout.netlist[ref]].append(port)
    interior = defaultdict(list)
    for e in layout.elements:
        if e.kind != "port":
            for pin in e.pins:
                ref = f"{e.id}.{pin}"
                interior[layout.netlist[ref]].append(ref)
    legs = defaultdict(list)
    for e in layout.elements:
        if e.kind not in ("L", "C"):
            continue
        for outer, inner in (("a", "b"), ("b", "a")):
            terminal = boundary.get(layout.netlist[f"{e.id}.{outer}"], [])
            inside = layout.netlist[f"{e.id}.{inner}"]
            peers = [ref for ref in interior[inside] if ref != f"{e.id}.{inner}"]
            if len(terminal) == 1 and inside not in boundary and len(peers) == 1:
                legs[terminal[0]].append((e, outer, inner, peers[0]))
    # A single paper row can show one leg on each side of a terminal.
    # Wider fan-outs keep their complete circuit sheet.
    if not legs or any(len(v) > 2 for v in legs.values()):
        return None
    ports = sorted(legs, key=lambda port: (-len(legs[port]), port))
    witness, routes, used = {}, [], set()
    for port in ports:
        column_nets, inner_nets = [], []
        for instance in ids:
            public = assembly.port_refs[f"{instance}.{port}"]
            measured = tuple(sorted([public, *nets[public]]))
            column_nets.append(measured)
            declared = assembly.sheets.netlist.get(public, "")
            witness[public] = (declared, measured)
            for e, outer, inner, peer in legs[port]:
                outer_ref, inner_ref = (f"{instance}/{e.id}.{pin}" for pin in (outer, inner))
                anchor = f"{instance}/{peer}"
                if outer_ref not in nets[public] or anchor not in nets[inner_ref]:
                    raise ValueError(f"{outer_ref} 或 {inner_ref} 与端口的实测连通关系不符")
                private = tuple(sorted([inner_ref, *nets[inner_ref]]))
                inner_nets.append(private)
                witness[inner_ref] = (e.kind, private)
                routes.append({"component": f"{instance}/{e.id}", "port": f"{instance}.{port}",
                               "anchor": anchor, "network": declared})
        # Only straight, fully shared rails or fully independent terminals are
        # expressible in this view. Refuse a drawing that would imply a new join.
        outside = set(column_nets)
        inside = set(inner_nets)
        if (len(outside) not in (1, len(ids)) or len(inside) != len(inner_nets)
                or outside & inside or used & (outside | inside)):
            return None
        used.update(outside | inside)
    signature = hashlib.sha256(json.dumps(witness, sort_keys=True).encode()).hexdigest()
    return {"ports": ports, "legs": legs, "signature": signature, "connections": routes}


# Grid in native drawing units. Each leg reserves a bipole and a terminal label.
LEG_LENGTH = 3.2
COLUMN_GAP = 2.0
ROW_PITCH = 1.75


def project(raw, panel, profile, checked=None):
    ids = panel["instances"]
    present = {i["id"] for i in raw.get("modules", {}).get("instances", [])}
    missing = [i for i in ids if i not in present]
    if missing:
        raise ValueError("分相支路引用的实例已移除 " + ", ".join(missing))
    nets, source_report, assembly = checked or _nets(raw, profile)
    if not source_report.ok:
        raise ValueError("原工程校验未通过，无法解析分相支路")
    data = describe(raw, ids, assembly, nets)
    if not data or data["signature"] != panel["connection_signature"]:
        raise BranchConnectionsChanged("分相支路的端口或实测接线已改变，请重新生成论文图")
    sheet = Layout("Branch connections")
    origin = {}
    x = 0
    for col, port in enumerate(data["ports"]):
        legs = data["legs"][port]
        bus_x = x + LEG_LENGTH
        public_refs = [assembly.port_refs[f"{instance}.{port}"] for instance in ids]
        shared = public_refs[-1] in nets[public_refs[0]]
        for row, (instance, public) in enumerate(zip(ids, public_refs)):
            y = -row * ROW_PITCH
            key = f"Port{col}_{row}"
            declared = assembly.sheets.netlist.get(public, "")
            name = declared.removeprefix("global:") if declared.startswith("global:") else f"{instance}.{port}"
            if shared and not declared.startswith("global:"):
                name = " / ".join(f"{i}.{port}" for i in ids)
            sheet.add(key, "port", _text(name) if not shared or row == 0 else None,
                      "above" if shared else "below", p=(bus_x, y), bare=shared or len(legs) == 2)
            origin[key + ".p"] = public
            if shared and row:
                sheet.wire((bus_x, y + ROW_PITCH), (bus_x, y))
            for side, (element, outer, inner, peer) in enumerate(legs):
                direction = -1 if side == 0 else 1
                far = bus_x + direction * LEG_LENGTH
                anchor = f"{instance}/{peer}"
                end = f"End{col}_{row}_{side}"
                sheet.add(end, "port", _text(anchor), "below", p=(far, y))
                origin[end + ".p"] = anchor
                device = f"{instance}/{element.id}"
                sheet.add(device, element.kind, element.label or _text(element.id), "above",
                          **{inner: (far, y), outer: (bus_x, y)})
                for pin in (outer, inner):
                    origin[f"{device}.{pin}"] = f"{device}.{pin}"
        x += len(legs) * LEG_LENGTH + COLUMN_GAP
    # Expected net names come solely from *source* pin partitions. The ordinary
    # checker measures the independently drawn wires and rejects opens and shorts.
    sheet.netlist = {ref: min([source, *nets[source]]) for ref, source in origin.items()}
    measured = check(sheet, get_profile(profile))
    if not measured.ok:
        raise ValueError("分相图校验未通过 " + " · ".join(i.message for i in measured.errors))
    return sheet.to_dict()
