"""Suggest native paper regions from actual modulation bindings and electrical nodes."""
from collections import Counter, defaultdict
from copy import deepcopy

from .figure_candidates import _nets
from .figure_style import paper_profile
from .frame_fit import HOUSE_LOOK, member_frame
from .geometry import Box, footprint
from .layout import Layout, SWITCHES, branch_pins
from .paper_phase_layout import phase_layout
from .paper_routing import control_tracks, power_wires
from .paper_stages import title as stage_title
from .profiles import get_profile


def _mark_modulator(control, source, label, profile):
    """Match a comparable bridge's title on the controller actually bound to it."""
    from .control.ai_structure import REGION_PAD
    from .control.check import check
    before = check(control, profile)
    g = before.geometry
    box = g.bodies.get(source)
    if box is None:
        return False
    region = {"id": f"paper-drive-{source}", "label": label, "label_pos": "below", "members": [source],
              "fill": "blue", "border": "none",
              "from": [box.x0/g.s - REGION_PAD, box.y0/g.s - REGION_PAD],
              "to": [box.x1/g.s + REGION_PAD, box.y1/g.s + REGION_PAD]}
    regions = [*control.get("regions", []), region]
    after = check({**control, "regions": regions}, profile)
    if after.ok and not (Counter(after.warnings) - Counter(before.warnings)):
        control["regions"] = regions
        return True
    return False


def _bridges(outputs, control, branches, kinds):
    stages = defaultdict(list)
    for ref, gate in sorted(outputs.items()):
        source = ref.rpartition(".")[0]
        if control.get("functions", {}).get(source, {}).get("fn") != "svpwm":
            continue
        hi, lo = gate.get("switches", []), gate.get("complement", [])
        if len(hi) != 1 or len(lo) != 1 or not all(kinds.get(k) in SWITCHES for k in (hi[0], lo[0])):
            continue
        top, bottom = branches[hi[0]], branches[lo[0]]
        common = top & bottom
        if len(top) == len(bottom) == 2 and len(common) == 1:
            stages[(source, top - common, bottom - common)].append((hi[0], lo[0], next(iter(common))))
    for (source, high_rail, low_rail), legs in stages.items():
        if high_rail != low_rail and len(legs) == 3 and len({mid for _, _, mid in legs}) == 3:
            yield source, [s for hi, lo, _ in legs for s in (hi, lo)], [mid for _, _, mid in legs]


def _resistive_load(mids, branches, kinds, pin_count):
    phases = []
    for mid in mids:
        coils = [nodes - {mid} for k, nodes in branches.items() if kinds[k] == "L" and mid in nodes]
        if len(coils) != 1 or len(coils[0]) != 1:
            return
        phases.append(next(iter(coils[0])))
    if len(set(phases)) != len(phases):
        return
    resistors = {k: nodes for k, nodes in branches.items() if kinds[k] == "R" and len(nodes) == 2}
    returns = set.intersection(*[{n for nodes in resistors.values() if phase in nodes for n in nodes - {phase}}
                                 for phase in phases]) - set(phases)
    if len(returns) != 1:
        return
    neutral = returns.pop()
    members, switched = [], []
    for phase in phases:
        members.extend(k for k, nodes in resistors.items() if nodes == {phase, neutral})
        for resistor, nodes in resistors.items():
            if phase not in nodes or neutral in nodes:
                continue
            junction = next(iter(nodes - {phase}))
            connected = [k for k, terminals in branches.items() if junction in terminals]
            if pin_count[junction] == len(connected) == 2:
                switch = next(k for k in connected if k != resistor)
                if kinds[switch] in SWITCHES and neutral in branches[switch]:
                    switched.extend((resistor, switch))
    return ("switched_load" if switched else "resistive_load"), members + switched


def _fit_groups(draft, profile, suggestions):
    from .validate import FRAME_ADVICE
    layout = Layout.from_dict(draft)
    _, report, _ = _nets(draft, profile)
    scale = report.scale
    prof = paper_profile(get_profile(profile), draft)
    footprints = {e.id: footprint(e, scale, prof) for e in layout.elements}
    occupied, regions, skipped = [], [], []
    issues = lambda r: Counter((i.code, i.message) for i in r.issues)
    for label, members, fill in suggestions:
        b = member_frame(layout, members, scale, prof).box
        box = Box(b.x0*scale.x, b.y0*scale.y, b.x1*scale.x, b.y1*scale.y)
        if (any(box.overlaps(other) for other in occupied)
                or any(box.overlaps(body) for k, fp in footprints.items() if k not in members
                       for body in [*fp.bodies, *fp.labels])):
            skipped.append(f"{label} 的分区会与其他器件、文字或分区重叠")
            continue
        region = {"id": f"paper-group-{len(regions)+1}", "fit": "members", "members": members,
                  "label": label, "fill": fill, **HOUSE_LOOK}
        # Prefer a title position that adds nothing; a frame that hugs its members may
        # still only draw the frame-placement advice (title width, edge by a wire).
        trials = [(position, strict) for strict in (True, False) for position in ("above", "below", "left", "right")]
        for position, strict in trials:
            region["label_pos"] = position
            _, checked, _ = _nets({**draft, "regions": [*regions, region]}, profile)
            added = issues(checked) - issues(report)
            if checked.ok and not (added if strict else [k for k in added if k[0] not in FRAME_ADVICE]):
                occupied.append(box)
                regions.append(region)
                break
        else:
            skipped.append(f"{label} 的边框或标题没有可用位置")
    return regions, skipped


def power_draft(raw, profile, lang="en"):
    draft, evidence = phase_layout(raw, profile)
    if draft is None or draft.get("regions"):
        return draft, evidence
    if evidence.get("front_legs"):
        # A front stage on the same bus: frame every stage found from the buses instead
        # of only the bridge and the load.
        from .paper_stages import stage_frames
        moved, regions, evidence["stages"] = stage_frames(draft, profile, lang)
        if regions:
            draft = moved
            draft["regions"] = regions
        return draft, evidence
    kinds = {e["id"]: e["kind"] for e in draft["elements"]}
    legs = [part for pair in evidence["bridge_legs"] for part in pair]
    groups = []
    if legs:
        key = "three_phase_rectifier" if kinds[legs[0]] in {"D", "scr"} else "three_phase_bridge"
        groups.append((stage_title(key, lang), legs, "blue"))
    phases = evidence["phases"]
    sources = [part for phase in phases for part in phase["series"] if kinds[part] in {"vac", "V"}]
    if len(sources) == 3:
        groups.append((stage_title("ac_supply", lang), sources, "blue" if not legs else "purple"))
    loads = [part for phase in phases for path in phase["parallel"] for part in path]
    if loads and all(kinds[p] in SWITCHES | {"R"} for p in loads):
        key = "switched_load" if any(kinds[p] in SWITCHES for p in loads) else "resistive_load"
        groups.append((stage_title(key, lang), loads, "yellow"))
    regions, skipped = _fit_groups(draft, profile, groups)
    if skipped:
        evidence["stages"] = {"notes": skipped}
    if regions:
        draft["regions"] = regions
    return draft, evidence


def prepare(raw, control, profile, lang="en"):
    """Only the explicit paper candidate changes. Existing author-made groupings take priority."""
    outputs = raw.get("closed_loop", {}).get("outputs", {})
    modulators = {k for k, v in control.get("functions", {}).items() if v.get("fn") == "svpwm"}
    if (raw.get("regions") or raw.get("modules") or not modulators
            or not any(ref.rpartition(".")[0] in modulators for ref in outputs)):
        return None, {}
    before = _nets(raw, profile)
    report = before[1]
    if not report.ok:
        return None, {}
    layout = Layout.from_dict(raw)
    kinds = {e.id: e.kind for e in layout.elements}
    branches = {e.id: frozenset(report.nets[f"{e.id}.{pin}"] for pin in pins)
                for e in layout.elements if (pins := branch_pins(e.kind))}
    bridges = list(_bridges(outputs, control, branches, kinds))
    if not bridges:
        return None, {}
    arranged, phase_info = phase_layout(raw, profile, before) if len(bridges) == 1 else (None, {})
    if arranged is not None:
        draft = arranged
        removed = max(0, len(raw.get("hops", [])) - len(draft["hops"]))
        layout = Layout.from_dict(draft)
    else:
        draft = deepcopy(raw)
        removed = power_wires(draft, profile, before)
    embedded = draft["closed_loop"]["control"]
    style_control = isinstance(embedded, dict) and not embedded.get("regions")
    if style_control:
        draft["closed_loop"]["control"] = control_tracks(embedded, profile)
    routed = embedded != draft["closed_loop"]["control"]
    prof = paper_profile(get_profile(profile), raw)
    scale = report.scale
    footprints = {e.id: footprint(e, scale, prof) for e in layout.elements}
    def reading_order(stage):
        source, switches, _ = stage
        bodies = [box for switch in switches for box in footprints[switch].bodies]
        return -max(box.y1 for box in bodies), min(box.x0 for box in bodies), source

    suggestions, drives, modulator_groups = [], [], []
    for i, (source, switches, mids) in enumerate(sorted(bridges, key=reading_order), 1):
        title = stage_title("three_phase_bridge", lang) + ("" if len(bridges) == 1 else f" {i}")
        suggestions.append((title, switches, "blue"))
        modulator_groups.append((source, title, switches))
        load = _resistive_load(mids, branches, kinds, Counter(report.nets.values()))
        if load:
            suggestions.append((stage_title(load[0], lang), load[1], "yellow"))
    regions, skipped = _fit_groups(draft, profile, suggestions)
    if len(bridges) > 1 and style_control:
        for i, (source, title, switches) in enumerate(modulator_groups, 1):
            if (any(r["members"] == switches for r in regions) and
                    _mark_modulator(draft["closed_loop"]["control"], source,
                                    stage_title("bridge_drive", lang).format(i=i), get_profile(profile))):
                drives.append({"source": source, "bridge": title})
    if regions:
        draft["regions"] = regions
    notes = {"stages": {"notes": skipped}} if skipped else {}
    if draft == raw:
        return None, notes
    draft["profile"] = get_profile(profile).name
    return draft, {**notes, "power_crossings_removed": removed, "phase_layout": phase_info,
                   "control_routes_changed": routed, "drive_groups": drives,
                   "groups": [{"label": r["label"], "members": r["members"]} for r in regions]}
