"""Installed power stages against the theory sheet, by role. Ungraded; never a verdict on a value."""
from __future__ import annotations

from . import circuit_topology, design_page, sizing, spice


def _value(parts, ref, unit):
    p = parts.get(ref)
    if p is None or p["settings"].get("value") is None:
        return None
    return spice.number(p["settings"]["value"], ref)


def _sides(stage, theory_stage):
    """{theory role: circuit side index} for the capacitors a formula sized."""
    return sizing.capacitor_sides(stage, theory_stage)


def _pairs(stage, theory_stage):
    """(theory item, installed refs) for every sized L or C whose installed counterpart the wiring fixes."""
    sides = _sides(stage, theory_stage)
    for item in theory_stage["items"]:
        role = item["role"]
        if role == "inductor":
            yield item, stage["inductors"]
        elif role == "filter_inductor":
            for ref in stage["inductors"]:
                yield item, [ref]
        elif role == "filter_capacitor":
            for ref in stage.get("filter_capacitors", []):
                yield item, [ref]
        elif role in sides and stage["capacitors"][sides[role]]:
            yield item, stage["capacitors"][sides[role]]


def compare(table, theory, parts):
    """Stages from the wiring (circuit_topology), compared with the theory stage each one was sized as.
    Parallel capacitors on one rail are summed; a stage the sheet did not size gets no ratio."""
    circuit = theory.get("circuit")
    found = circuit_topology.recognize(table)
    mapped = circuit is not None and circuit["fingerprint"] == found["fingerprint"]
    if mapped:
        stages = circuit["stages"]
    else:
        stages = [{**s, "theory": None} for s in found["stages"]] if found["ok"] else []
    kinds = theory["topologies"]
    rows = [{"inductor": "、".join(s["inductors"]), "inductors": s["inductors"], "switches": s["switches"],
             "role": s["role"], "topology": s["topology"], "name": s["name"], "theory": s["theory"]} for s in stages]
    switches = {"theory": sum(b["qty"] for b in theory["bom"] if b["role"] == "switch"),
                "installed": sum(p["kind"] in spice.PWM_SWITCHES and p["role"] == "电路" for p in parts)}
    issues = []
    if theory.get("refused"):
        # The refusal itself is the issue (initial_design adds it); list what the wiring is, nothing more.
        return {"stages": rows, "switches": switches, "values": []}, issues
    if circuit is not None and not mapped:
        issues.append("计算书按另一版电路算出（电路指纹不同），不能用于本表。")
    if not stages:
        issues.append("未能唯一识别实装功率级，理论拓扑与实装对应关系待核对。"
                      + (f"（{found['reason']}）" if found["reason"] else ""))
    elif len(stages) != len(kinds):
        installed = "、".join(f"{s['role']} {s['name']}" for s in stages)
        issues.append(f"理论 {len(kinds)} 级（{'、'.join(sizing.TOPOLOGIES[k] for k in kinds)}），"
                      f"实装 {len(stages)} 级（{installed}）。计算书只对应其中 {len(kinds)} 级，不能逐级套用。")
    for s in stages:
        if s["theory"] is None:
            issues.append(f"{s['role']} {'、'.join(s['inductors'] + s['switches'])} 无理论值，须另算。")
    if switches["theory"] != switches["installed"]:
        issues.append(f"功率开关理论 {switches['theory']} 只，实装 {switches['installed']} 只（含直接使能）。")
    by_ref = {p["ref"]: p for p in parts}
    values = []
    for stage in stages:
        if stage["theory"] is None:
            continue
        index = stage["theory"]
        for item, refs in _pairs(stage, theory["stages"][index]):
            unit = item.get("unit")
            got = [_value(by_ref, ref, unit) for ref in refs]
            if not item.get("value") or None in got:
                continue
            # Inductors of one cell are in series only by error; capacitors across one rail add up.
            installed = sum(got)
            values.append({"ref": "、".join(refs), "refs": refs, "stage": index + 1, "role": item["role"],
                           "name": item["name"], "unit": unit,
                           "installed": installed, "installed_text": design_page.eng(installed, unit),
                           "theory": item["value"], "theory_text": design_page.eng(item["value"], unit),
                           "ratio": installed / item["value"]})
    return {"stages": rows, "switches": switches, "values": values}, issues
