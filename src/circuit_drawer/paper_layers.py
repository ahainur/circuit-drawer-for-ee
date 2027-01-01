"""Live, pin-checked module stacks. A visible tap represents one electrical net.

Only the interface projection is compacted. Device sheets, author coordinates,
parameters, control and simulation stay in the source project.
"""
from collections import defaultdict
from hashlib import sha256
import json

from .figure_candidates import _nets
from .figure_style import PAPER_LAYOUT_VERSION, paper_profile
from .geometry import text_size
from .layout import Layout, Annotation
from .modules import _definitions
from .paper_branches import BranchConnectionsChanged
from .paper_panels import palette
from .profiles import get_profile
from .validate import check, extent
from .waveforms import _text

# Printed cm. The exposed strip fits one 9 pt identifier, the bus pitch also
# leaves room for a capacitor or a short source symbol between neighbouring rails.
HEADER = .57
STEP = .25
PAD = .29
TRACK = 1.02
# With no device between two buses, allow just a label, hop and clear space.
BARE_TRACK = .63
GAP = .54
TITLE_PT = 9
FACE = 1.72
EXTERNAL_KINDS = {"R", "L", "C", "V", "I", "vac", "D", "port"}


def describe(table, checked, *, front=False):
    nets, report, assembly = checked
    if not report.ok or not assembly or not assembly.port_refs:
        raise ValueError("层叠总览需要经过校验的多模块接线")
    spec = table["modules"]
    definitions = _definitions(spec)
    families = defaultdict(list)
    for inst in spec["instances"]:
        families[inst["definition"]].append(inst["id"])
    if not any(len(ids) > 1 for ids in families.values()):
        raise ValueError("没有重复的模块定义，保留原图")

    # An endpoint's identity comes from the compiled pin partition. The spelling
    # of a rail, a repeated part number or a port is never a merge criterion.
    names = {}
    contacts = defaultdict(list)

    def network(ref):
        key = min([ref, *nets[ref]])
        net = assembly.sheets.netlist.get(ref, "")
        if net.startswith("global:"):
            names[key] = net[7:]
        contacts[key].append(ref)
        return key

    ports = defaultdict(dict)
    for public, ref in assembly.port_refs.items():
        owner, port = public.rsplit(".", 1)
        ports[owner][port] = network(ref)
    parts = []
    for e in assembly.sheets.elements:
        if "/" in e.id:
            continue
        if e.kind not in EXTERNAL_KINDS:
            raise ValueError(f"外部器件 {e.id} 需要保留原始符号和连接，改用完整图")
        nodes = {p: network(f"{e.id}.{p}") for p in e.pins}
        if len(nodes) != len(set(nodes.values())):
            raise ValueError(f"{e.id} 的两端共网，请检查或使用完整图")
        parts.append((e, nodes))
    if any(len(set(group)) < 2 for group in contacts.values()):
        raise ValueError("有独立的开放接口，不能折叠成公共母线")
    groups = []
    for kind, ids in families.items():
        if not ports[ids[0]] or any(ports[o].keys() != ports[ids[0]].keys() for o in ids):
            raise ValueError("实例公开端口不一致，保留原图")
        shared = [p for p in ports[ids[0]] if len({ports[i][p] for i in ids}) == 1]
        # With no shared interface the instances remain separate. Where only
        # some ports coincide, expose every independent tap with its owner.
        # A series chain gets a separate proof in the inline projection.
        # Group its members without aliasing a single terminal.
        separate = front and len(families) == 1
        for owners in ([ids] if shared or separate else [[i] for i in ids]):
            taps = []
            for p in ports[owners[0]]:
                if p in shared or len(owners) == 1:
                    taps.append((p, ports[owners[0]][p], [f"{i}.{p}" for i in owners]))
                else:
                    taps.extend((f"{i}.{p}", ports[i][p], [f"{i}.{p}"]) for i in owners)
            groups.append({"instances": owners, "definition": kind, "title": definitions[kind].get("title") or kind,
                           "shared": shared, "taps": taps})
    if not any(len(g["instances"]) > 1 for g in groups):
        raise ValueError("重复模块没有相同端口接到同一网络，不能共用层叠端口")
    ordered = list(dict.fromkeys(node for g in groups for _, node, _ in g["taps"]))
    if set(ordered) != set(contacts):
        raise ValueError("存在独立外接网络，保留原始支路")
    used = set(names.values())
    counter = 1
    for key in ordered:
        if key not in names:
            while f"N{counter}" in used:
                counter += 1
            names[key] = f"N{counter}"
            used.add(names[key])
    witness = [ports, [(i["id"], i["definition"]) for i in spec["instances"]],
               [(e.id, e.kind, nodes) for e, nodes in parts], names, {i: sorted(nets[i]) for i in nets}]
    return {"groups": groups, "parts": parts, "rails": ordered, "names": names,
            "signature": sha256(json.dumps(witness, sort_keys=True).encode()).hexdigest()}


def project(raw, panel, profile, checked=None, *, surface=None):
    colors = palette(surface)
    checked = checked or _nets(raw, profile)
    try:
        data = describe(raw, checked, front=panel.get("expand_front", False))
    except ValueError as exc:
        raise BranchConnectionsChanged(f"层叠图接口已改变，请重新生成。{exc}") from exc
    if data["signature"] != panel["connection_signature"]:
        raise BranchConnectionsChanged("层叠图接线已改变，请重新生成")
    prof = paper_profile(get_profile(profile), raw)
    if panel.get("expand_front"):
        from .paper_front import project as front
        return front(raw, data, checked, prof, colors,
                     prefer_depth=panel.get("layout_version") == PAPER_LAYOUT_VERSION)
    sheet = Layout("Module interfaces")
    sheet.extra.update(regions=[], drawing_scale=[1, 1])
    original = {}
    pitch = TRACK if any(e.kind != "port" for e, _ in data["parts"]) else BARE_TRACK
    rails = {node: -BARE_TRACK-i*pitch for i, node in enumerate(data["rails"])}
    taps = defaultdict(list)

    def width(label):
        return text_size(_text(label), max(TITLE_PT, prof.font_pt))[0] + 2*PAD

    def register(ref, node, x):
        original[ref] = node
        sheet.netlist[ref] = node
        taps[node].append(x)

    def crossings(px, a, b):
        for y in rails.values():
            if min(a, b) < y < max(a, b):
                sheet.hop((px, y))

    x = GAP
    for index, group in enumerate(data["groups"]):
        ids = group["instances"]
        labels = group["taps"]
        spaces = [width(name) for name, _, _ in labels]
        span = max(sum(spaces), width(group["title"]), max(map(width, ids)))
        family = colors["families"][index % len(colors["families"])]
        face = {"id": f"Group{index}", "from": [x, 0], "to": [x+span, FACE],
                "fill": family[0], "border": "none",
                "corner_radius": .15, "shadow": True}
        if len(ids) > 1:
            # Do not apply the generic black mix to coloured stacks.
            # Use separate calibrated inks for both colour and monochrome.
            face["stack"] = {"count": len(ids)-1, "dx": STEP, "dy": HEADER,
                             "fills": [family[i % len(family)] for i in range(1, len(ids))]}
        sheet.extra["regions"].append(face)
        for i in reversed(range(len(ids))):
            left, top = x+i*STEP, FACE+i*HEADER
            sheet.annotations.append(Annotation((left+span/2, top-HEADER/2), _text(ids[i]),
                                                 size=TITLE_PT, font_weight="bold"))
        sheet.text((x+span/2, FACE/2), _text(group["title"]))
        edge = x
        for j, ((name, node, _), space) in enumerate(zip(labels, spaces)):
            gap = space + (span-sum(spaces))/len(labels)
            px = round(edge+gap/2, 4)
            edge += gap
            key = f"Tap{index}_{j}"
            sheet.add(key, "port", _text(name), "above", p=(px, 0), bare=True)
            register(key+".p", node, px)
            sheet.wire((px, 0), (px, rails[node]))
            crossings(px, 0, rails[node])
        gap = GAP + STEP*(len(ids)-1)
        # Two adjacent stacks with a deliberately identical phase palette
        # need a clear gutter to keep their labels and shadows distinct.
        if len(colors["families"]) == 1 and index+1 < len(data["groups"]):
            gap = max(gap, TRACK)
        x += span+gap

    # External two-terminal devices get their own columns between physical
    # rails. A branch spanning an intermediate bus uses a lead with a hop.
    for j, (e, nodes) in enumerate(data["parts"]):
        key = f"External{j}"
        label = e.label or _text(e.id)
        x += PAD
        if e.kind == "port":
            node = nodes["p"]
            sheet.add(key, "port", label, "above", p=(x, 0))
            sheet.wire((x, 0), (x, rails[node]))
            crossings(x, 0, rails[node])
        else:
            a, b = (rails[nodes[p]] for p in ("a", "b"))
            end = a+TRACK if a < b else a-TRACK
            sheet.add(key, e.kind, label, "right", a=(x, a), b=(x, end),
                      **{k: v for k, v in e.opts.items() if k in ("invert", "mirror")})
            if abs(end-b) > 1e-6:
                # Keep the device itself clear of all other rails.
                end = a+(end-a)*.78
                sheet.elements[-1].pins["b"] = (x, end)
                sheet.wire((x, end), (x, b))
                crossings(x, end, b)
        for p, node in nodes.items():
            register(f"{key}.{p}", node, x)
        x += GAP + text_size(label, prof.font_pt)[0] + PAD

    for i, (node, y) in enumerate(rails.items()):
        key = f"Rail{i}"
        sheet.add(key, "port", _text(data["names"][node]), "left", p=(0, y))
        sheet.netlist[key+".p"] = node
        # Stop at the last tap. Remove speculative hops beyond the rail end.
        sheet.wire((0, y), *((px, y) for px in sorted(set(taps[node]))))
    sheet.hops = [(px, y) for px, y in sheet.hops
                  if any(abs(level-y) < 1e-6 and px < max(taps[n]) for n, level in rails.items())]
    result = check(sheet, prof)
    if not result.ok:
        raise ValueError("层叠图空间不足或接线无法验证。"+result.errors[0].message)
    # Give the rails, source and load a *separate* surface below the
    # stacked instances. The top crosses only vertical interface leads.
    # Include the measured terminal text (e.g. long international bus names).
    ink = extent(sheet, result.scale, prof)
    sheet.extra["regions"].insert(0, {
        "id": "SharedRails", "from": [ink.x0-PAD/2, ink.y0-PAD/2],
        "to": [ink.x1+PAD/2, -BARE_TRACK/2], "fill": colors["rails"],
        "border": "none", "corner_radius": .17, "shadow": True})
    result = check(sheet, prof)
    if not result.ok:
        raise ValueError("母线分区无法容纳当前端口。"+result.errors[0].message)
    # Require a bijection even when two unrelated rails happen to share a printed name.
    partitions = {(node, result.nets[ref]) for ref, node in original.items()}
    if len(partitions) != len(rails) or len({net for _, net in partitions}) != len(rails):
        raise ValueError("层叠图连接与实际网络不一致")
    return sheet.to_dict()
