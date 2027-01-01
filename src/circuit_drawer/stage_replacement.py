"""Replace one compatible DC stage in a publication candidate, using real module ports."""
from copy import deepcopy
import re

from . import templates
from .figure_candidates import _nets
from .layout import Layout
from .modules import _definitions, _merge


# The bundled template's input source and test load define its four DC terminals.
# The embedded stage is derived from the same authored circuit used by the editor.
TEMPLATE_PORTS = {"phase_shift_full_bridge": ("PSFB", "Vin", "RL", "Co")}
DC_PORTS = ("P", "N", "OP", "ON")


def _boundary_passives(old, pair, kind):
    lay = Layout.from_dict(old["layout"])
    rails = [lay.netlist[old["ports"][port]] for port in pair]
    matches = []
    for e in lay.elements:
        if e.kind == kind:
            nodes = [lay.netlist[f"{e.id}.{p}"] for p in ("a", "b")]
            if set(nodes) == set(rails):
                matches.append((e, nodes == rails))
    if len(matches) > 1:
        raise ValueError("端口跨接多个同类无源件，不能唯一对应模板")
    return matches[0] if matches else None


def _from_template(name, old, settings):
    title, source_id, load_id, cap_id = TEMPLATE_PORTS[name]
    if set(old["ports"]) != set(DC_PORTS):
        raise ValueError("该隔离变换级需要 P、N、OP、ON 四个独立的直流端口")
    sheet = templates.get(name).build({})
    # Modal loops reference the standalone test source; embedded modules own only their circuit.
    sheet.modes.clear()
    source, load, capacitor = (sheet.element(i) for i in (source_id, load_id, cap_id))
    ref_pins = ((source, "b"), (source, "a"), (load, "a"), (load, "b"))
    terminals = [(e.pins[p], sheet.netlist[f"{e.id}.{p}"]) for e, p in ref_pins]
    if len({net for _, net in terminals}) != 4:
        raise ValueError("模板的输入与输出端子不构成两个独立的直流端口")
    for e in (source, load, capacitor):
        sheet.elements.remove(e)
        for pin in e.pins:
            del sheet.netlist[f"{e.id}.{pin}"]

    defaults = {}
    for pair, kind, pads, fallback in (
        (DC_PORTS[:2], "C", terminals[:2], None),
        (DC_PORTS[2:], "C", [(capacitor.pins[p], terminals[2+i][1]) for i, p in enumerate(("a", "b"))], capacitor),
        (DC_PORTS[2:], "R", terminals[2:], None),
    ):
        old_part = _boundary_passives(old, pair, kind)
        if not old_part and fallback is None:
            continue
        element, same_direction = old_part or (fallback, True)
        if element.id in {i.id for i in sheet.elements} | set(DC_PORTS):
            raise ValueError(f"模板中的器件名称与要沿用的端口元件 {element.id} 重复")
        (a, na), (b, nb) = pads if same_direction else pads[::-1]
        sheet.add(element.id, kind, element.label, element.label_pos, a=a, b=b, **element.opts)
        sheet.netlist.update({f"{element.id}.a": na, f"{element.id}.b": nb})
        if old_part and element.id in settings:
            defaults[element.id] = deepcopy(settings[element.id])
    for port, (at, node) in zip(DC_PORTS, terminals):
        sheet.add(port, "port", p=at, bare=True)
        sheet.netlist[port+".p"] = node
    return {"title": title, "symbol": "dcdc", "layout": sheet.to_dict(),
            "ports": {port: port+".p" for port in DC_PORTS}, "defaults": defaults,
            "port_layout": old.get("port_layout") or {
                port: {"side": "left" if i < 2 else "right", "order": i} for i, port in enumerate(DC_PORTS)}}


def _outside(groups, owner, ports):
    # Include the public terminals even on rails that have no external component.
    aliases = {pin: f"@stage.{name}" for name, pin in ports.items()}
    visible = {pin: aliases.get(pin, pin) for pin in groups
               if not pin.startswith(owner+"/") or pin in aliases}
    return {name: frozenset(visible[p] for p in [pin, *groups[pin]] if p in visible)
            for pin, name in visible.items()}


def _refresh_panels(raw, table, owner, old_title, new_title, before, after):
    """Refresh a saved electrical witness only if its original view was current."""
    from . import paper_branches, paper_phase_system
    old_assembly, old_nets = before
    assembly, nets = after
    for comp in table.get("figure", {}).get("compositions", []):
        for panel in comp["subfigures"]:
            kind = panel["kind"]
            if kind == "detail" and panel.get("instance") == owner:
                caption = panel.get("caption", "")
                if caption and old_title.casefold() in caption.casefold():
                    # A qualification of the old stage (e.g. bidirectional) is not portable.
                    panel["caption"] = new_title
            elif kind == "branches":
                ids = panel["instances"]
                old = paper_branches.describe(raw, ids, old_assembly, old_nets)
                if old and panel["connection_signature"] == old["signature"]:
                    new = paper_branches.describe(table, ids, assembly, nets)
                    if new and old["connections"] == new["connections"]:
                        panel["connection_signature"] = new["signature"]
            elif kind == "phase_system":
                old = paper_phase_system.describe(raw, old_assembly, old_nets)
                if old and old.stage == owner and panel["connection_signature"] == old.signature:
                    new = paper_phase_system.describe(table, assembly, nets)
                    if new and old.presentation() == new.presentation():
                        panel["connection_signature"] = new.signature


def _detach_old_controls(table, owner, retained):
    prefix = owner + "/"
    def obsolete(ref):
        return isinstance(ref, str) and ref.startswith(prefix) and ref[len(prefix):].split(".")[0] not in retained

    sim = table.get("simulation", {})
    if obsolete(sim.get("ground")):
        raise ValueError("替换会移除仿真参考地，请先将参考地移到保留的母线")
    invalid = [p for p in sim.get("probes", []) if any(obsolete(v) for v in p.values())]
    loop = table.get("closed_loop", {})
    if any(i.get("probe") in {p["name"] for p in invalid} for i in loop.get("inputs", {}).values()):
        raise ValueError("原控制器反馈使用被移除的器件，请先重新绑定采样点")
    if invalid:
        sim["probes"] = [p for p in sim["probes"] if p not in invalid]
    for device in list(sim.get("components", {})):
        if obsolete(device):
            del sim["components"][device]
    outputs = loop.get("outputs", {})
    detached = []
    for name, group in list(outputs.items()):
        gates = [*group.get("switches", []), *group.get("complement", [])]
        if any(g.startswith(prefix) for g in gates):
            if not all(g.startswith(prefix) for g in gates):
                raise ValueError("一个门极组同时驱动替换级和外部开关，请先拆分绑定")
            detached.append(name)
            del outputs[name]
    return {"detached_gate_groups": detached, "detached_probes": [p["name"] for p in invalid]}


def replace(raw, request, profile):
    match = re.fullmatch(r"\s*(?:请)?把\s*(.+?)\s*(?:换成|替换为)\s*([^，,。]+?)\s*[，,]\s*其他沿用原排版[。.]?\s*", request)
    if not match:
        raise ValueError("请指定要替换的实例和拓扑，例如“把 IDC 换成 PSFB 移相全桥，其他沿用原排版”")
    source_name, target = (s.strip() for s in match.groups())
    table = deepcopy(raw)
    spec = table.get("modules", {})
    definitions = _definitions(spec)
    matches = [i for i in spec.get("instances", []) if i["id"].casefold() == source_name.casefold()]
    if len(matches) != 1:
        raise ValueError(f"找不到唯一的模块实例 {source_name}")
    inst, = matches
    owner, original = inst["id"], inst["definition"]
    old = definitions[original]
    available = [key for key, d in definitions.items() if target.casefold() in
                 (key.casefold(), d.get("title", key).casefold())]
    template = templates.match(target)
    if len(available) == 1:
        key, definition = available[0], definitions[available[0]]
    elif not available and template in TEMPLATE_PORTS:
        definition = _from_template(template, old, _merge(old.get("defaults", {}), inst.get("overrides", {})))
        key = template
        n = 1
        while key in definitions and definitions[key] != definition:
            n += 1
            key = f"{template}_{n}"
        spec.setdefault("definitions", {})[key] = definition
    else:
        raise ValueError(f"找不到兼容的工程模块或隔离变换器模板 {target}")
    if set(definition["ports"]) != set(old["ports"]):
        raise ValueError("新旧模块的公开端口不一致")
    nets, report, assembly = _nets(raw, profile)
    if not report.ok:
        raise ValueError("源电路校验未通过")
    def external(groups, built):
        return _outside(groups, owner, {p: built.port_refs[f"{owner}.{p}"] for p in old["ports"]})
    before = external(nets, assembly)
    inst["definition"] = key
    if key != original:
        inst.pop("overrides", None)
        if "title" in inst.get("appearance", {}):
            inst["appearance"]["title"] = definition.get("title", key)
    # Identical IDs on two different switching networks cannot carry gate settings across.
    keep = {e["id"] for e in definition["layout"]["elements"] if e["kind"] in ("port", "C", "R")}
    detached = _detach_old_controls(table, owner, keep) if key != original else {}
    after, report, built = _nets(table, profile)
    if not report.ok or external(after, built) != before:
        raise ValueError("更换变换级后，外部引脚或模块公共端口的实测连接发生变化")
    if key != original:
        _refresh_panels(raw, table, owner, old.get("title", original), definition.get("title", key),
                        (assembly, nets), (built, after))
    return table, {"instance": owner, "old_definition": original, "new_definition": key,
                   "title": definition.get("title", key), "checked_external_pins": len(before),
                   "ports": list(old["ports"]), **detached}
