"""Checked wire and label edits for an explicitly requested paper candidate."""
from collections import Counter

from .figure_candidates import _nets
from .figure_style import paper_profile
from .geometry import footprint
from .layout import Element, Layout, branch_pins
from .modules import _cross, _on, _segs
from .profiles import get_profile
from .validate import check


def _tap_landing(path, pins, others):
    start, elbow, turn, tap = path
    if start not in pins or tap in pins:
        return None
    along = 0 if start[1] == elbow[1] else 1
    across = 1 - along
    if (start[across] != elbow[across] or elbow[along] != turn[along]
            or turn[across] != tap[across] or start[across] == tap[across]
            or not min(start[along], tap[along]) < elbow[along] < max(start[along], tap[along])):
        return None
    landing = (tap[0], start[1]) if along == 0 else (start[0], tap[1])
    rails = [seg for seg in others if _on(tap, *seg)]
    if (len(rails) != 1 or not _on(tap, *rails[0], interior=True)
            or not _on(landing, *rails[0], interior=True)):
        return None
    return landing, rails[0]


def _axial_landing(path, elements):
    pin, elbow, turn, far = path[:4]
    if pin[1] == elbow[1] and elbow[0] == turn[0] and turn[1] == far[1]:
        landing = (pin[0], turn[1])
    elif pin[0] == elbow[0] and elbow[1] == turn[1] and turn[0] == far[0]:
        landing = (turn[0], pin[1])
    else:
        return None
    if not _on(landing, turn, far, interior=True):
        return None
    for element in elements:
        pair = branch_pins(element["kind"])
        if pair and all(k in element["pins"] for k in pair):
            a, b = (tuple(element["pins"][k]) for k in pair)
            # The approach must extend the device axis outward from this pin.
            if (pin == a and _on(a, b, landing, interior=True)
                    or pin == b and _on(b, a, landing, interior=True)):
                return landing
    return None


def _shortcut_hops(sheet, pins, others, path, landing, rail=None):
    start, elbow, turn, _ = path
    old = _segs(path)
    direct = (start, landing)
    # A vertex or pin on either route may be a real branch, even on a redundant net.
    anchors = pins | {tuple(p) for seg in others for p in seg}
    anchors.update(tuple(a["at"]) for a in sheet.get("annotations", []))
    anchors.update(tuple(w["at"]) for w in sheet.get("wave_symbols", []) if w.get("on_wire"))
    anchors.update(tuple(m["at"]) for m in sheet.get("meters", []) if isinstance(m, dict) and "at" in m)
    anchors.update(tuple(c[key]) for c in sheet.get("callouts", []) for key in ("from", "to") if key in c)
    if any(_on(p, *seg) for p in anchors - {start} for seg in [*old, direct]):
        return None
    if any(_on(p, *seg) for seg in others if seg != rail for p in (elbow, turn, landing)):
        return None

    hops = [tuple(h) for h in sheet.get("hops", [])]
    moved = {}
    for seg in others:
        crossings = [p for edge in old if (p := _cross(*edge, *seg)) is not None]
        new = _cross(*direct, *seg)
        if new and not crossings:
            return None  # A shortcut must not introduce a crossing with a different conductor.
        for point in crossings:
            moved[point] = new
    # Only transfer a marked crossing between the very same two source wires.
    if set(moved) != {h for h in hops if any(_on(h, *edge) for edge in old)}:
        return None
    return [list(moved.get(h, h)) for h in hops if moved.get(h, h) is not None]


def _wire_edits(sheet, index):
    wires = sheet["wires"]
    wire = [tuple(p) for p in wires[index]]
    if len(wire) < 4:
        return
    elements = sheet.get("elements", [])
    pins = {tuple(p) for e in elements for p in e["pins"].values()}
    others = [seg for i, other in enumerate(wires) if i != index for seg in _segs(other)]
    for reverse in (False, True):
        path = wire[::-1] if reverse else wire
        if path[0] not in pins:
            continue
        tap = _tap_landing(path, pins, others) if len(path) == 4 else None
        if tap:
            landing, rail = tap
            hops = _shortcut_hops(sheet, pins, others, path, landing, rail)
            route = [path[0], landing]
        else:
            landing = _axial_landing(path, elements)
            if landing is None:
                continue
            # Only the loop before the projection is removed. Guard the rest of this wire too.
            hops = _shortcut_hops(sheet, pins, others + _segs(path[3:]), [*path[:3], landing], landing)
            route = [path[0], landing, *path[3:]]
        if hops is not None:
            edits = [(wires, index, [list(p) for p in (route[::-1] if reverse else route)])]
            if "hops" in sheet and hops != sheet["hops"]:
                edits.append((sheet, "hops", hops))
            yield edits


def _clear(before, after):
    def issues(report):
        return Counter((i.code, i.message) for i in report.issues if i.level != "note")
    return after.ok and not (issues(after) - issues(before))


def _checked_edit(table, sheet, edits, prof, checked):
    local = check(Layout.from_dict(sheet), prof) if sheet is not table else None
    originals = [(container, key, container[key]) for container, key, _ in edits]
    accepted = False
    try:
        for container, key, value in edits:
            container[key] = value
        if local is not None:
            updated = check(Layout.from_dict(sheet), prof)
            if local.nets != updated.nets or not _clear(local, updated):
                return None
        measured = _nets(table, prof.name)
        accepted = measured[0] == checked[0] and _clear(checked[1], measured[1])
        return measured if accepted else None
    except ValueError:
        return None  # A candidate can leave the assembled pin graph unresolved.
    finally:
        if not accepted:
            for container, key, value in originals:
                container[key] = value


def _ratio_edits(sheet, index, report, prof):
    raw = sheet["elements"][index]
    if not raw["opts"].get("label_offset") or not report.ok:
        return
    fp = footprint(Element.from_dict(raw), report.scale, prof)
    ratio = fp.labels[-1]
    # Leave intentional nudges within one printed line of a winding or the core.
    if any(ratio.overlaps(body, clearance=ratio.y1 - ratio.y0) for body in fp.bodies):
        return
    opts = raw["opts"].copy()
    del opts["label_offset"]
    yield [(raw, "opts", opts)]


def refine_paper_geometry(table, profile, checked, *, focus_instance=None, anchor_ratios=False):
    """Edit only a staged table. Return the verified graph and the changed source paths."""
    wires, ratios = [], []
    if not checked[1].ok:
        return checked, wires, ratios
    spec = table.get("modules", {})
    used = {i["definition"] for i in spec.get("instances", [])
            if focus_instance is None or i["id"] == focus_instance}
    sheets = [] if focus_instance is not None else [([], table)]
    sheets.extend((["modules", "definitions", name, "layout"], d["layout"])
                  for name, d in spec.get("definitions", {}).items() if name in used)
    prof = paper_profile(get_profile(profile), table)
    jobs = [(sheet, [*prefix, "wires", i]) for prefix, sheet in sheets
            for i, wire in enumerate(sheet.get("wires", [])) if len(wire) >= 4]
    if anchor_ratios:
        jobs.extend((sheet, [*prefix, "elements", i]) for prefix, sheet in sheets
                    for i, e in enumerate(sheet.get("elements", [])) if e["kind"] == "transformer"
                    and e.get("opts", {}).get("ratio") and e["opts"].get("label_offset"))
    while True:
        progress = False
        for sheet, path in jobs:
            if path[-2] == "wires":
                candidates = _wire_edits(sheet, path[-1])
                changed = wires
            else:
                report = checked[1] if sheet is table else check(Layout.from_dict(sheet), prof)
                candidates = _ratio_edits(sheet, path[-1], report, prof)
                changed = ratios
            for edits in candidates:
                measured = _checked_edit(table, sheet, edits, prof, checked)
                if measured is not None:
                    checked = measured
                    if path not in changed:
                        changed.append(path)
                    progress = True
                    break
        if not progress:
            return checked, wires, ratios
