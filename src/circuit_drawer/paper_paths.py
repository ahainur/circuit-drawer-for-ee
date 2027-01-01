"""Draw a live correspondence between measured ports, real controller and gates."""
from copy import deepcopy
from hashlib import sha256
import json

from .figure_candidates import _nets
from .figure_style import PAPER_HEIGHT_CM, paper_profile
from .geometry import footprint, text_size
from .layout import Layout, SWITCHES
from .paper_branches import BranchConnectionsChanged
from .paper_panels import palette
from .paper_signals import _output_labels, _tag_text
from .profiles import get_profile
from .validate import check, extent
from .waveforms import _text

# The side paths need room for one label and an arrowhead at print size.
GUTTER = .66
ROW = .76
MIN_BOX = 2.40


def controller_look(raw, profile, surface=None):
    """Try a print-size, native controller on a copy. Never move ports or edit its file."""
    from .closed_loop_figure import paper_controller
    from .control.check import check as control_check
    dressed, _ = paper_controller({"closed_loop": {"control": raw}})
    view = deepcopy(dressed["closed_loop"]["control"])
    # Only the rendered copy receives a palette. Diagram shapes, saturation
    # marks, summing signs and deliberately coloured text remain intact.
    colors = palette(surface)
    fills = {"green": colors["accent"], "purple": colors["front"], "blue": colors["emphasis"],
             "orange": colors["block"], "gray": colors["accent"] if colors["dual"] else colors["latent"]}
    for region in view.get("regions", []):
        if region.get("shadow"):
            region.update(fill=colors["paper"], border="none")
    for block in view.get("blocks", []):
        # A text-style fraction shrinks even its numerator to script size.
        if (block.get("text") or "").startswith(r"$\frac{"):
            block["text"] = r"$\displaystyle" + block["text"][1:]
        if block.get("shadow") and block.get("fill") in fills:
            block.update(fill=fills[block["fill"]], corner_radius=.14)
    style = view.setdefault("figure", {})
    style.setdefault("line_pt", .64)
    prof = get_profile(view.get("profile") or profile or "ieee-double")
    original = control_check(raw, paper_profile(prof, raw))
    roomy = deepcopy(view)
    for block in roomy.get("blocks", []):
        if block.get("type") == "tag" and block.get("size"):
            w, h = block["size"]
            block["size"] = [max(1.06, w), max(.63, h)]
    # Open, parallel outputs can have less than one line of space between
    # them. Try the free side of their terminal, with the original as fallback.
    # Keep the lettering as large as will pass the controller's own checker.
    sizes = (style["font_pt"],) if "font_pt" in style else (9.5, 8.7, 8, None)
    best, score = raw, (len(original.warnings), len(sizes))
    for rank, size in enumerate(sizes):
        for base in (view, roomy):
            candidate = deepcopy(base)
            if size:
                candidate["figure"]["font_pt"] = size
            for tips in (False, True):
                if tips:
                    for link in candidate.get("links", []):
                        if link.get("open") and link.get("label") and isinstance(link.get("to"), list):
                            link.update(label_pos="right", label_at=1)
                result = control_check(candidate, paper_profile(prof, candidate))
                if result.ok and (len(result.warnings), rank) < score:
                    best = deepcopy(candidate)
                    score = len(result.warnings), rank
                    if not score[0]:
                        return best
    return best


def bindings(raw, path, profile):
    from .figure_composition import source_table
    if not raw.get("closed_loop"):
        raise ValueError("需要实际的 closed_loop 采样和驱动绑定")
    controller, _ = source_table(raw, path, {"kind": "control"}, profile)
    nets, report, assembly = _nets(raw, profile)
    if not report.ok or controller.get("kind") != "control":
        raise ValueError("电路或控制器未通过检查")
    elements = (assembly.sheets if assembly else Layout.from_dict(raw)).elements
    by_id = {e.id: e for e in elements}
    loop = raw["closed_loop"]
    probes = {p["name"]: p for p in raw.get("simulation", {}).get("probes", [])}
    reads, gates, missing = [], [], []
    for key, spec in loop.get("inputs", {}).items():
        if "probe" not in spec:
            continue
        name = spec["probe"]
        probe = probes.get(name, {})
        part = probe.get("element")
        a, b = probe.get("positive"), probe.get("negative")
        tag = _tag_text(controller, key) or _text(name)
        if probe.get("kind") == "voltage" and a in nets and b in nets:
            location = f"+{a}, -{b}"
        elif probe.get("kind") == "current" and part in by_id:
            location = part + (" (a to b)" if by_id[part].kind in ("L", "C", "R") else "")
        else:
            missing.append({"input": key, "probe": name, "reason": "测量类型或端点无法在功率图上核实"})
            continue
        reads.append({"input": key, "probe": name, "text": tag, "source": location})
    for key, spec in loop.get("outputs", {}).items():
        drive, inv = spec.get("switches", []), spec.get("complement", [])
        if not drive or any(i not in by_id or by_id[i].kind not in SWITCHES for i in [*drive, *inv]):
            missing.append({"output": key, "reason": "驱动对象不是已解析的开关"})
            continue
        labels = _output_labels(controller, key)
        symbol = labels[0] if len(set(labels)) == 1 else _text(key)
        gates.append({"output": key, "switches": drive, "complement": inv, "text": symbol})
    if not gates or not reads:
        raise ValueError("没有同时可核实的反馈和驱动端口，保留原控制图并核查绑定")
    # Include external controller changes, probe polarity and the compiled pin
    # partitions. A saved view must not quietly refer to yesterday's actuator.
    data = [nets, controller, loop, probes, raw.get("elements"), raw.get("blocks"), raw.get("control_view")]
    signature = sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return {"inputs": reads, "gates": gates, "unmapped": missing, "signature": signature}


def _box(key, xy, end, text, fill, ink):
    return {"id": key, "from": list(xy), "to": list(end), "text": text, "color": ink,
            "fill": fill, "border": "none", "corner_radius": .15, "shadow": True}


def _arrow(colors, origin, end, label, feedback=False, via=()):
    return {"from": list(origin), "to": list(end), "style": "line",
            "color": colors["feedback"] if feedback else colors["line"], "label": label, "label_pos": "inline",
            **({"dash": "dashed"} if feedback else {}),
            **({"via": [list(p) for p in via]} if via else {})}


def _overlay(raw, prof, info, colors):
    """Try a direct return around the outside of a small power stage.

    This projection is used only for a confirmed side voltage across one
    two-terminal branch and a single downward-facing, unconnected gate.
    Other arrangements use the full port map, never a guessed arrow.
    """
    if (raw.get("modules") or raw.get("control_view") or raw.get("callouts") or raw.get("blocks")
            or info["unmapped"] or len(info["inputs"]) != 1 or len(info["gates"]) != 1):
        return None
    gate, read = info["gates"][0], info["inputs"][0]
    if gate["complement"] or len(gate["switches"]) != 1:
        return None
    probe = next(p for p in raw["simulation"]["probes"] if p["name"] == read["probe"])
    if probe["kind"] != "voltage":
        return None
    layout = Layout.from_dict(deepcopy(raw))
    switch = next(e for e in layout.elements if e.id == gate["switches"][0])
    report = check(layout, prof)
    scale = report.scale
    fp = footprint(switch, scale, prof)
    if fp.extra.get("side") != (0., 1.) or "g" in switch.pins:
        return None
    # Place the switch's name on the opposite side of the drive arrow.
    switch.label_pos = "above"
    x, y = fp.extra["gate_pin"]
    pos, neg = (report.nets[probe[s]] for s in ("positive", "negative"))
    if pos == neg:
        return None
    branches = []
    for e in layout.elements:
        if len(e.pins) != 2 or e.kind in SWITCHES:
            continue
        pts = {report.nets[e.id+"."+pin]: xy for pin, xy in e.pins.items()}
        if pos in pts and neg in pts and pts[pos][0] == pts[neg][0] and pts[pos][1] > pts[neg][1]:
            branches.append((pts[pos][0], (pts[pos][1]+pts[neg][1])/2))
    if not branches:
        return None
    edge, cy = max(branches)
    if edge < max(p[0] for e in layout.elements for p in e.pins.values()):
        return None
    bounds = extent(layout, scale, prof)
    width = max(MIN_BOX, text_size("Controller", prof.font_pt)[0]+GUTTER)
    low = bounds.y0-GUTTER/2
    right = bounds.x1+GUTTER
    if x+width/2 >= right-GUTTER:
        return None
    layout.extra["drawing_scale"] = list(scale)
    layout.extra["blocks"] = [_box("LoopController", ((x-width/2)/scale.x, (low-ROW)/scale.y),
                                   ((x+width/2)/scale.x, low/scale.y), "Controller", colors["accent"], colors["feedback"])]
    layout.extra["callouts"] = [
        _arrow(colors, (x/scale.x, low/scale.y), (x/scale.x, y/scale.y), gate["text"]),
        _arrow(colors, ((bounds.x1+.07)/scale.x, cy), ((x+width/2)/scale.x, (low-ROW/2)/scale.y),
               read["text"], True, [(right/scale.x, cy), (right/scale.x, (low-ROW/2)/scale.y)])]
    result = check(layout, prof)
    if not result.ok or result.issues or result.nets != report.nets:
        return None
    return layout.to_dict()


def _interfaces(prof, info, colors):
    """Keep the physical probe endpoints and both legs of complementary drives visible."""
    readings = [(_text(r["source"]), r["text"]) for r in info["inputs"]]
    outputs = []
    for g in info["gates"]:
        outputs.append((_text(", ".join(g["switches"])), g["text"]))
        if g["complement"]:
            outputs.append((_text(", ".join(g["complement"])), _text(g["output"]+" (inv.)")))
    sheet = Layout("Controller interfaces")
    sheet.extra.update(blocks=[], callouts=[], drawing_scale=[1, 1])
    half = max(MIN_BOX, text_size("Controller", prof.font_pt)[0]+GUTTER)/2
    height = max(len(readings), len(outputs))*ROW
    sheet.extra["blocks"].append(_box("Control", (-half, -height/2), (half, height/2),
                                     "Controller", colors["block"], colors["ink"]))
    for data, incoming in ((readings, True), (outputs, False)):
        def space(col):
            return max(text_size(t[col], prof.font_pt)[0] for t in data)+GUTTER
        sign = -1 if incoming else 1
        start = sign*half
        stop = sign*(half+space(1))
        title = "Measured at" if incoming else "Driven switches"
        # A one-letter switch can be much narrower than the title. Budget
        # the heading before placing either side, including unequal row counts.
        width = max(space(0), text_size(title, prof.font_pt)[0]+GUTTER/2)
        sheet.text((stop+sign*width/2, height/2+.30), title)
        for i, (text, label) in enumerate(data):
            y = ((len(data)-1)/2-i)*ROW
            left, right = sorted((stop, stop+sign*width))
            box = _box(("In" if incoming else "Out")+str(i), (left, y-ROW*.40), (right, y+ROW*.40),
                       text, colors["accent"] if incoming else colors["front"],
                       colors["feedback"] if incoming else colors["ink"])
            sheet.extra["blocks"].append(box)
            a, b = sorted((start, stop))
            sheet.extra["callouts"].append(_arrow(colors, (a, y), (b, y), label, incoming))
    report = check(sheet, prof)
    if not report.ok or height + GUTTER > PAPER_HEIGHT_CM:
        raise ValueError("采样与驱动超过图幅，请分组查看。" + (report.errors[0].message if not report.ok else ""))
    return sheet.to_dict()


def project(raw, path, panel, profile, info=None, *, surface=None):
    colors = palette(surface)
    try:
        info = info or bindings(raw, path, profile)
    except ValueError as exc:
        raise BranchConnectionsChanged(f"控制绑定无法核实，请重新生成。{exc}") from exc
    if info["signature"] != panel["connection_signature"]:
        raise BranchConnectionsChanged("采样、驱动或控制器已改变，请重新生成")
    prof = paper_profile(get_profile(profile), raw)
    overlay = _overlay(raw, prof, info, colors)
    return (overlay, "overlay") if overlay else (_interfaces(prof, info, colors), "interfaces")
