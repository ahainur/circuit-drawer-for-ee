"""Compact overview for module-only systems with shared electrical buses."""
from collections import defaultdict
from dataclasses import replace

from .figure_candidates import _nets
from .figure_style import paper_profile
from .layout import Layout
from .modules import _UnionFind, _definitions
from .profiles import get_profile
from .validate import check
from .waveforms import _text


def bus_groups(raw, assembly, nets):
    """Contract private two-module connections, keeping every shared bus visible."""
    spec = raw.get("modules", {})
    if (not assembly or raw.get("elements") or spec.get("parts")
            or not assembly.port_refs or not spec.get("instances")):
        return None
    by_net = defaultdict(dict)
    for public, pin in assembly.port_refs.items():
        key = min([pin, *nets[pin]])
        by_net[key][public] = pin
    families = _UnionFind()
    for pins in by_net.values():
        owners = list(dict.fromkeys(ref.split(".")[0] for ref in pins))
        if len(owners) == 1:
            # A standalone public terminal may be an external interface. Keep
            # the original schematic rather than hiding it inside a group.
            return None
        if len(owners) == 2:
            families.union(*owners)
    groups = defaultdict(list)
    for inst in spec["instances"]:
        groups[families.find(inst["id"])].append(inst["id"])
    if len(groups) < 2:
        return None
    rails = []
    for key, pins in by_net.items():
        if len({families.find(p.split(".")[0]) for p in pins}) < 2:
            continue
        name = assembly.sheets.netlist.get(next(iter(pins.values())), "")
        rails.append({"key": key, "name": name.removeprefix("global:") if name.startswith("global:") else "",
                      "pins": pins})
    if not rails:
        return None
    # Sort by semantic name rather than the order in which the checker visited pins.
    rails.sort(key=lambda rail: (rail["name"], rail["key"]))
    names = {rail["name"] for rail in rails if rail["name"]}
    index = 1
    for rail in rails:
        if not rail["name"]:
            while f"Net{index}" in names:
                index += 1
            rail["name"] = f"Net{index}"
            names.add(rail["name"])
    if any(not any(p.split(".")[0] in ids for r in rails for p in r["pins"]) for ids in groups.values()):
        return None
    return {"groups": list(groups.values()), "rails": rails}


# Independent taps need enough space for a short port name and a wire crossover.
TAP_PITCH = .68
RAIL_PITCH = .66
GROUP_GAP = 1.45  # Keep adjacent frames clear in monochrome print.


def project(raw, profile, checked=None):
    nets, report, assembly = checked or _nets(raw, profile)
    data = bus_groups(raw, assembly, nets) if report.ok else None
    if not data:
        raise ValueError("当前工程不具备模块公共母线总览所需的连接，请重新生成论文图")
    sheet = Layout("Module interconnection")
    sheet.extra["regions"] = []
    spec = raw["modules"]
    defs = _definitions(spec)
    types = {i["id"]: i["definition"] for i in spec["instances"]}
    rails = data["rails"]
    taps = [[] for _ in rails]
    x = 1.3
    for group, ids in enumerate(data["groups"]):
        labels = defaultdict(list)
        for inst in ids:
            labels[types[inst]].append(inst)
        titles = [(defs[name].get("title") or name, members) for name, members in labels.items()]
        lines = [" · ".join([title, ", ".join(members)]) for title, members in titles]
        ports = [(track, [p for p in rail["pins"] if p.split(".")[0] in ids]) for track, rail in enumerate(rails)]
        ports = [(track, pins) for track, pins in ports if pins]
        port_names = ["/".join(dict.fromkeys(p.split(".")[1] for p in pins)) for _, pins in ports]
        pitch = max(TAP_PITCH, .18 * max(map(len, port_names)) + .25)
        width = max(2, len(ports)*pitch, .18*max(map(len, lines))+.45)
        top = 1 + .42*len(lines)
        sheet.extra["regions"].append({"id": f"Group{group}", "from": [x, 0], "to": [x+width, top],
                                      "fill": "teal" if len(ids) > 1 else "blue", "border": "solid",
                                      "border_color": "#546763", "corner_radius": .11, "shadow": True})
        for line, title in enumerate(lines):
            sheet.text((x+width/2, top-.37-line*.42), _text(title))
        for column, ((track, pins), name) in enumerate(zip(ports, port_names)):
            px = round(x + (column+.5)*width/len(ports), 4)
            y = round(-(track+1)*RAIL_PITCH, 4)
            key = f"Tap{group}_{track}"
            sheet.add(key, "port", _text(name), "above", p=(px, 0), bare=True)
            sheet.netlist[key+".p"] = rails[track]["key"]
            sheet.wire((px, 0), (px, y))
            taps[track].append(px)
        x += width + GROUP_GAP
    for track, rail in enumerate(rails):
        y = round(-(track+1)*RAIL_PITCH, 4)
        key = f"Rail{track}"
        sheet.add(key, "port", _text(rail["name"]), "left", p=(0, y))
        sheet.netlist[key+".p"] = rail["key"]
        sheet.wire((0, y), *((px, y) for px in taps[track]))
        for lower in taps[track+1:]:
            for px in lower:
                if px < taps[track][-1]:
                    sheet.hop((px, y))
    prof = paper_profile(get_profile(profile), raw)
    # Reserve room for the printed frame shadows and the standalone PDF border.
    budget = prof.width_cm - 2*prof.margin_mm/10 - .25
    measured = check(sheet, replace(prof, width_cm=budget)) if budget > 0 else check(sheet, prof)
    if not measured.ok:
        measured = check(sheet, prof)
        if not measured.ok:
            raise ValueError("母线总览接线校验未通过 " + " · ".join(i.message for i in measured.errors))
    sheet.extra["drawing_scale"] = [measured.scale.x, measured.scale.y]
    return sheet.to_dict()
