"""Prepare an editable two-phase power stage from its measured pin partitions."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from .figure_candidates import DECORATIONS, _nets
from .figure_style import PAPER_SCRIPT_FONT_PT, paper_profile
from .geometry import footprint
from .layout import Element, Layout, SWITCHES
from .profiles import get_profile
from .validate import fit_scale


@dataclass
class ParallelPair:
    source: str
    capacitor: str
    load: str
    # Each leg maps input, return and output to (device ID, pin on that rail).
    legs: list[dict[str, tuple[str, str]]]
    nodes: dict[str, int]
    input_node: int
    return_node: int
    output_node: int


def identify(table, nodes):
    """Match two equivalent three-terminal stars sharing a DC source and an RC load."""
    by_kind = defaultdict(list)
    for device in table.get("elements", []):
        by_kind[device["kind"]].append(device)
    if table.get("modules") or any(len(by_kind[k]) != 1 for k in ("V", "R", "C")):
        return None
    supply, resistor, capacitor = (by_kind[k][0] for k in ("V", "R", "C"))

    def ends(device):
        return {pin: nodes[f"{device['id']}.{pin}"] for pin in device["pins"]}

    vin, common = (ends(supply)[pin] for pin in ("b", "a"))
    load_nodes = set(ends(resistor).values())
    if len(load_nodes) != 2 or common not in load_nodes or set(ends(capacitor).values()) != load_nodes:
        return None
    output, = load_nodes - {common}
    rails = {vin: "input", common: "return", output: "output"}
    if len(rails) != 3:
        return None
    by_midpoint = defaultdict(dict)
    by_id = {e["id"]: e for e in table["elements"]}
    boundaries = {supply["id"], resistor["id"], capacitor["id"]}
    for key, device in by_id.items():
        if key in boundaries:
            continue
        pins = ends(device)
        shared = [p for p, n in pins.items() if n in rails]
        if device["kind"] not in SWITCHES | {"D", "L"} or len(pins) != 2 or len(shared) != 1:
            return None
        outer, = shared
        inner, = pins.keys() - {outer}
        leg = by_midpoint[pins[inner]]
        role = rails[pins[outer]]
        if role in leg:
            return None
        leg[role] = (key, outer)
    if len(by_midpoint) != 2 or any(leg.keys() != set(rails.values()) for leg in by_midpoint.values()):
        return None
    legs = sorted(by_midpoint.values(), key=lambda leg: leg["input"][0])
    kinds = [tuple(by_id[leg[rail][0]]["kind"] for rail in ("input", "return", "output")) for leg in legs]
    if kinds[0] != kinds[1] or "L" not in kinds[0] or not SWITCHES.intersection(kinds[0]):
        return None
    for role, (key, pin) in legs[0].items():
        if by_id[key]["kind"] != "L" and pin != legs[1][role][1]:
            return None  # Opposite rectifier or switch polarity is a different phase circuit.
    return ParallelPair(supply["id"], capacitor["id"], resistor["id"], legs, nodes, vin, common, output)


# Native drawing units. Two inward-facing output branches leave separate bays for
# the capacitor and load, with the switches directly above the common return.
SOURCE_X, LEG_X = 0., (1.65, 7.25)
CAP_X, LOAD_X = 3.6, 5.05
RETURN_Y, SWITCH_Y, INPUT_Y = 0., 1.85, 3.65


def rearrange(table, pair, profile, checked):
    """Only stage a simpler drawing with the same measured pins and clean clearances."""
    if (table.get("figure", {}).get("compositions") or table.get("drawing_scale")
            or table.get("closed_loop") or any(table.get(k) for k in DECORATIONS - {"annotations"})):
        return table, "沿用工程已有的组合、标注或版式"
    # A single right-angle feed is often intentional. Require a marked crossing
    # or actual backtracking on a conductor before moving any devices.
    def backtracks(wire):
        for axis in (0, 1):
            steps = {b[axis] > a[axis] for a, b in zip(wire, wire[1:]) if b[axis] != a[axis]}
            if len(steps) == 2:
                return True
        return False

    if not table.get("hops") and not any(backtracks(w) for w in table.get("wires", [])):
        return table, "当前支路没有跨线或折返，沿用现有元件位置"
    trial = deepcopy(table)
    parts = {part["id"]: part for part in trial["elements"]}
    old_load = parts[pair.load]["pins"]
    # A plain exterior note alongside the load may follow it. Keep annotated
    # circuits with current arrows or other authored placement in their own layout.
    pins = [pt for e in parts.values() for pt in e["pins"].values()]
    for note in trial.get("annotations", []):
        x, y = note["at"]
        a, b = old_load.values()
        if (note.get("arrow") or a[0] != b[0] or a[0] != max(p[0] for p in pins)
                or x <= a[0] or not min(a[1], b[1]) <= y <= max(a[1], b[1])):
            return table, "保留原位，以免改变自由标注所指的位置"
        # Preserve polarity and relative height with respect to the load's live pins.
        top_pin = next(p for p in old_load if pair.nodes[f"{pair.load}.{p}"] == pair.output_node)
        top = old_load[top_pin][1]
        bottom = a[1] if b[1] == top else b[1]
        note["at"] = [LOAD_X + x - a[0], round(SWITCH_Y*(y-bottom)/(top-bottom), 4)]

    def place(key, rail, first, second, side):
        part = parts[key]
        part["pins"] = {pin: list(first if pair.nodes[f"{key}.{pin}"] == rail else second)
                        for pin in part["pins"]}
        part["label_pos"] = side

    place(pair.source, pair.input_node, (SOURCE_X, INPUT_Y), (SOURCE_X, RETURN_Y), "left")
    place(pair.capacitor, pair.output_node, (CAP_X, SWITCH_Y), (CAP_X, RETURN_Y), "left")
    place(pair.load, pair.output_node, (LOAD_X, SWITCH_Y), (LOAD_X, RETURN_Y), "left")
    for leg, x, bus_x, outside in zip(pair.legs, LEG_X, (CAP_X, LOAD_X), ("left", "right")):
        mid = (x, SWITCH_Y)
        place(leg["input"][0], pair.input_node, (x, INPUT_Y), mid, outside)
        place(leg["return"][0], pair.return_node, (x, RETURN_Y), mid, outside)
        place(leg["output"][0], pair.output_node, (bus_x, SWITCH_Y), mid, "above")
    trial["wires"] = [[[SOURCE_X, INPUT_Y], [LEG_X[-1], INPUT_Y]],
                      [[SOURCE_X, RETURN_Y], [LEG_X[-1], RETURN_Y]],
                      [[CAP_X, SWITCH_Y], [LOAD_X, SWITCH_Y]]]
    trial["hops"] = []
    # The composed PDF includes mathematical subscripts; respect explicit styling.
    trial.setdefault("figure", {}).setdefault("font_pt", PAPER_SCRIPT_FONT_PT)
    if trial.get("annotations"):
        prof = paper_profile(get_profile(profile), trial)
        scale = fit_scale(Layout.from_dict(trial), prof)
        load_boxes, leg_boxes = [footprint(Element.from_dict(parts[key]), scale, prof).bodies
                                 for key in (pair.load, pair.legs[-1]["return"][0])]
        gap_center = (max(b.x1 for b in load_boxes) + min(b.x0 for b in leg_boxes)) / (2 * scale.x)
        for note in trial["annotations"]:
            note["at"][0] = round(min(note["at"][0], gap_center), 4)
    measured, report, _ = _nets(trial, profile)
    if measured != checked[0] or any(i.level in ("error", "warning") for i in report.issues):
        return table, "候选版式未通过引脚或图面净距检查，沿用原图"
    return trial, None


def operating_panel(table, pair, path, ripple_rail=None):
    """Use the recorded phase currents on a common time base when both can be identified."""
    from .waveforms import WaveStore, validate_settings

    parts = {e["id"]: e for e in table["elements"]}
    cfg = deepcopy(table.get("waveform") or {})
    if not isinstance(cfg, dict):
        raise ValueError("波形设置需要关联工程中的 CSV 通道")
    sim = table.get("simulation") or {}
    probes = sim.get("probes", []) if isinstance(sim, dict) else []
    if not isinstance(probes, list) or any(not isinstance(p, dict) or not isinstance(p.get("name"), str) for p in probes):
        raise ValueError("仿真探针需要有效的名称和所测器件")
    for rail in ((ripple_rail,) if ripple_rail else ("input", "output")):
        windings = [leg[rail] for leg in pair.legs]
        if not cfg or not all(parts[key]["kind"] == "L" for key, _ in windings):
            continue
        channels = cfg.get("channels", [])
        if not isinstance(channels, list) or any(not isinstance(c, dict) or not isinstance(c.get("column"), str) for c in channels):
            raise ValueError("波形通道需要有效的 CSV 列名")
        selected = {c["column"]: c for c in channels if c.get("unit") == "A"}
        # In a simulated circuit a probe's target governs its meaning even if
        # its name looks like another inductor. Analytical examples name the part in the CSV.
        matches = []
        for key, _ in windings:
            labels = ([p["name"] + "_A" for p in probes if p.get("kind") == "current" and p.get("element") == key]
                      if probes else [f"i_{key}_A"])
            matches.append([label for label in labels if label in selected])
        if any(len(m) != 1 for m in matches):
            continue
        keys = [m[0] for m in matches]
        data = WaveStore(Path(path)).read(cfg)
        validate_settings(Layout.from_dict(table), cfg, data)
        switches = {key for leg in pair.legs for key, _ in leg.values() if parts[key]["kind"] in SWITCHES}
        drives = {p["name"] + "_1" for p in probes if p.get("kind") == "drive" and p.get("element") in switches}
        digital = [c for c in cfg["channels"] if c["unit"] == "1"
                   and (c["column"] in drives if probes else all(value in (0, 1) for value in data.columns[c["column"]]))]
        currents = [selected[key] for key in keys]
        for group, devices in (("gates", digital), ("inductors", currents)):
            for c in devices:
                c["axis_group"] = group
            if len(devices) == 2 and all("line" not in c for c in devices):
                devices[1]["line"] = "dashed"
        # Gate transitions already show the states. Keep the genuine interval
        # boundaries; use the caption for the analytical example's provenance.
        cfg["channels"] = digital + currents
        cfg["slice_style"] = "lines"
        positive_pin = "a" if rail == "input" else "b"
        signs = [1 if pin == positive_pin else -1 for _, pin in windings]
        caption = f"Phase currents add at the {rail} rail"
        if signs != [1, 1]:
            lhs = ("" if signs[0] == 1 else "-") + f"i({windings[0][0]})"
            rhs = (" + " if signs[1] == 1 else " - ") + f"i({windings[1][0]})"
            caption = f"{rail.title()} rail current = {lhs}{rhs}"
        provenance = [n for n in cfg.get("notes", []) if n["kind"] == "text"
                      and n["text"] == "Ideal analytical reference"]
        if provenance:
            cfg["notes"] = [n for n in cfg["notes"] if n not in provenance]
            caption += " (ideal analytical reference)"
        start = bisect_left(data.time, cfg["window"][0])
        end = bisect_right(data.time, cfg["window"][1])
        if end - start < 2:
            raise ValueError("选定窗口至少需要两个相电流采样点")
        traces = [data.columns[k][start:end] for k in keys]
        totals = [signs[0]*a + signs[1]*b for a, b in zip(*traces)]
        ripple = [max(v)-min(v) for v in [*traces, totals]]
        # Numerical results describe this exact window. Keep them in the receipt so
        # editing a saved figure's window cannot leave stale numbers on the paper.
        evidence = {"rail": rail, "columns": keys, "signs": signs, "source_sha256": cfg["sha256"],
                    "window_s": cfg["window"], "samples": end-start, "phase_pp_A": ripple[:2], "sum_pp_A": ripple[2]}
        return {"kind": "waveform", "waveform": cfg, "caption": caption}, evidence

    if ripple_rail:
        rail_name = "输入" if ripple_rail == "input" else "输出"
        raise ValueError(f"当前工程的两路电感电流不足以核对{rail_name}母线纹波，请提供该侧的电流记录")
    switches = [{key for key, _ in leg.values() if parts[key]["kind"] in SWITCHES} for leg in pair.legs]
    names = []
    for own, other in (switches, switches[::-1]):
        name = next((m["name"] for m in table.get("modes", []) if own.intersection(m.get("on", []))
                     and not other.intersection(m.get("on", []))), None)
        if name:
            names.append(name)
    if len(names) == 2:
        return {"kind": "modes", "modes": names, "caption": "Conduction paths in the two switching states"}, None
    raise ValueError("工作原理图需要两路可对应到电感的电流通道，或两相各自导通的已有模态")
