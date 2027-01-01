"""Compose checked vector figures from project sources without copying their geometry."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re

from .figure_style import PAPER_HEIGHT_CM, PAPER_LAYOUT_VERSION, STYLE_LIMITS, paper_profile
from .layout import Layout
from .paper_panels import SURFACES
from .profiles import get_profile

PRESETS = ("vertical", "horizontal", "main_plus_two", "grid_two", "grid_three", "paper", "overview")
ARM_KINDS = ("arm_overview", "arm_detail")
CHB_KINDS = ("chb_principle", "chb_structure")
KINDS = ("circuit", "control", "detail", "waveform", "modes", "branches", "module_overview", "module_layers", "loop_paths", "phase_system", *ARM_KINDS, *CHB_KINDS)
COMPOSITION_KEYS = {"id", "preset", "gap_mm", "align", "caption_position", "font_pt", "subfigures", "skipped_frames", "surface", "overview"}
PANEL_KEYS = {"kind", "source", "caption", "font_pt", "instance", "crop_cm", "channels", "window", "modes", "circuit_signature", "waveform",
              "instances", "connection_signature", "paper_labels", "fit_cm", "squeeze", "slanted_bus", "expand_front", "layout_version",
              "placement", "lines"}
SQUEEZE = (0.3, 1.0)  # a circuit or control panel's vertical compaction factor
ROW_KEEP_CM = 0.3     # least free band left between two rows of control boxes: an arrowhead and a stub


class UnavailableFigureSource(ValueError):
    """A publication source needs an author action before it can be exported."""


def _number(value, low, high, name):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be {low}..{high}")


def validate_compositions(items):
    if not isinstance(items, list):
        raise ValueError("figure.compositions must be a list")
    seen = set()
    for comp in items:
        if not isinstance(comp, dict) or set(comp) - COMPOSITION_KEYS:
            raise ValueError("invalid composition fields")
        if "skipped_frames" in comp and (not isinstance(comp["skipped_frames"], list)
                or not all(isinstance(note, str) and note.strip() for note in comp["skipped_frames"])):
            raise ValueError("skipped_frames must contain text from the frame generator")
        if "surface" in comp and comp["surface"] not in SURFACES.values():
            raise ValueError("composition surface must be one of "+", ".join(SURFACES.values()))
        identifier = comp.get("id")
        if not isinstance(identifier, str) or not re.fullmatch(r"[\w-]{1,80}", identifier) or identifier in seen:
            raise ValueError("composition id must be unique letters, digits, _ or -")
        seen.add(identifier)
        aligns = ("width", "height", "content") if comp.get("preset") in ("paper", "main_plus_two") else ("width", "height")
        if comp.get("preset", "vertical") not in PRESETS or comp.get("align", "width") not in aligns:
            raise ValueError("invalid composition arrangement")
        if comp.get("caption_position", "below") not in ("above", "below"):
            raise ValueError("caption_position must be above or below")
        _number(comp.get("gap_mm", 2), 0, 30, "gap_mm")
        _number(comp.get("font_pt", 8), 5, 24, "font_pt")
        panels = comp.get("subfigures")
        if not isinstance(panels, list) or not 1 <= len(panels) <= 26:
            raise ValueError("a composition needs 1..26 subfigures")
        if "overview" in comp and comp.get("preset") != "overview":
            raise ValueError("overview settings need preset overview")
        for panel in panels:
            if isinstance(panel, dict) and "waveform" in panel:
                if panel.get("kind") != "waveform" or not isinstance(panel["waveform"], dict):
                    raise ValueError("waveform settings require a waveform subfigure")
            if not isinstance(panel, dict) or set(panel) - PANEL_KEYS or panel.get("kind") not in KINDS:
                raise ValueError("invalid subfigure fields or kind")
            if "layout_version" in panel:
                supported = panel["kind"] in ("phase_system", "arm_detail") or (
                    panel["kind"] == "detail" and "fit_cm" in panel) or (
                    panel["kind"] == "module_layers" and panel.get("expand_front") is True)
                if (not supported or type(panel["layout_version"]) is not int
                        or panel["layout_version"] != PAPER_LAYOUT_VERSION):
                    raise ValueError("layout_version 仅支持整机图、展开前层的模块图、桥臂详图与定尺寸实例详图的版本 2")
            if "expand_front" in panel and (panel["kind"] != "module_layers" or type(panel["expand_front"]) is not bool):
                raise ValueError("expand_front 需要布尔值且只用于已核对的 module_layers")
            if "slanted_bus" in panel and (panel["kind"] != "phase_system" or type(panel["slanted_bus"]) is not bool):
                raise ValueError("slanted_bus 需要布尔值且只用于已核对的 phase_system")
            if "font_pt" in panel:
                if panel["kind"] != "circuit":
                    raise ValueError("subfigure font_pt requires a circuit panel")
                _number(panel["font_pt"], *STYLE_LIMITS["font_pt"], "subfigure font_pt")
            if "squeeze" in panel:
                if panel["kind"] not in ("circuit", "control"):
                    raise ValueError("subfigure squeeze requires a circuit or control panel")
                _number(panel["squeeze"], *SQUEEZE, "subfigure squeeze")
            if "lines" in panel and (panel["kind"] != "control" or not isinstance(panel["lines"], str) or not panel["lines"].endswith(".json")):
                raise ValueError("subfigure lines names a result of polish_control_figure (.json) and requires a control panel")
            if "placement" in panel:
                from .paper_placement import validate as validate_placement
                validate_placement(panel["placement"], panel)
            if panel["kind"] == "module_overview" and set(panel) - {"kind", "caption", "placement"}:
                raise ValueError("module_overview 直接读取当前工程的公共母线")
            if panel["kind"] in ARM_KINDS + CHB_KINDS + ("phase_system", "module_layers", "loop_paths"):
                fields = {"kind", "caption", "connection_signature", "layout_version", "placement"}
                if panel["kind"] == "phase_system":
                    fields.add("slanted_bus")
                if panel["kind"] == "module_layers":
                    fields.add("expand_front")
                if panel["kind"] == "arm_detail":
                    from .modules import _name
                    _name(panel.get("instance"), "arm_detail.instance")
                    fields.add("instance")
                if set(panel) - fields or not re.fullmatch("[a-f0-9]{64}", str(panel.get("connection_signature", ""))):
                    raise ValueError(f"{panel['kind']} 需要当前工程生成的 connection_signature 和有效引用")
            elif panel["kind"] == "branches":
                from .modules import _name
                ids = panel.get("instances")
                if not isinstance(ids, list) or len(ids) < 2:
                    raise ValueError("branches.instances 需要至少两个不同的模块实例")
                for identifier in ids:
                    _name(identifier, "branches.instances")
                if len(set(ids)) != len(ids):
                    raise ValueError("branches.instances 包含重复实例")
                if (set(panel) - {"kind", "caption", "instances", "connection_signature", "placement"}
                        or not re.fullmatch("[a-f0-9]{64}", str(panel.get("connection_signature", "")))):
                    raise ValueError("branches 需要当前工程生成的 connection_signature")
            elif "instances" in panel or "connection_signature" in panel:
                raise ValueError("instances 和 connection_signature 需要实测的支路或桥臂子图")
            if "instance" in panel and panel["kind"] != "arm_detail":
                from .modules import _name
                _name(panel["instance"], "局部放大 instance")
                if panel["kind"] != "detail" or panel.get("source") or "crop_cm" in panel:
                    raise ValueError("instance 只用于当前图纸的局部放大，不能与来源 JSON 或裁剪范围同时使用")
            if "paper_labels" in panel:
                bound = panel["kind"] == "control" and not panel.get("source")
                if type(panel["paper_labels"]) is not bool or not (bound or "instance" in panel):
                    raise ValueError("paper_labels 需要布尔值和一个 detail.instance 或当前闭环控制图")
            if "fit_cm" in panel:
                size = panel["fit_cm"]
                if "instance" not in panel or not panel.get("paper_labels") or not isinstance(size, list) or len(size) != 2:
                    raise ValueError("fit_cm 需要论文实例详图和 [宽, 高] 厘米")
                for n in size:
                    _number(n, .5, 40, "fit_cm")
            for key in ("source", "caption", "circuit_signature"):
                if key in panel and (not isinstance(panel[key], str) or len(panel[key]) > 1000):
                    raise ValueError(f"subfigure {key} must be text")
            for key in ("channels", "modes"):
                if key in panel and (not isinstance(panel[key], list) or not all(isinstance(v, str) for v in panel[key])):
                    raise ValueError(f"subfigure {key} must be a name list")
            if "crop_cm" in panel:
                box = panel["crop_cm"]
                if not isinstance(box, list) or len(box) != 4:
                    raise ValueError("crop_cm must be [left, bottom, right, top]")
                for number in box:
                    _number(number, -10000, 10000, "crop_cm")
                if box[0] >= box[2] or box[1] >= box[3]:
                    raise ValueError("crop_cm must have positive width and height")
            if "window" in panel:
                window = panel["window"]
                if not isinstance(window, list) or len(window) != 2:
                    raise ValueError("window must be [start, end] in seconds")
                for number in window:
                    _number(number, -1e9, 1e9, "window")
                if window[0] >= window[1]:
                    raise ValueError("window end must be after start")
        if comp.get("preset") == "overview":
            from .overview_figure import validate_options
            validate_options(comp)


def source_table(raw, path, panel, profile=None, *, caption_pt=8, surface=None, page_scale=None, placed=None):
    """The drawing one panel shows. A projected panel's hand placement (paper_placement.py) is
    applied when page_scale, the factor between that sheet and the printed page, is given; without
    it only the placement's lock is examined. placed, a dict, receives what was done."""
    source = panel.get("source", "")
    target = Path(path)
    bound_control = (not source and panel.get("kind") == "control"
                     and raw.get("kind") != "control" and isinstance(raw.get("closed_loop"), dict))
    if bound_control:
        control = raw["closed_loop"].get("control")
        if isinstance(control, dict):
            raw = control
        elif isinstance(control, str) and control.strip():
            source = control
        else:
            raise ValueError("请在闭环设置中关联控制图")
    if source:
        root = target.resolve().parent
        target = (root / source).resolve()
        if not target.is_relative_to(root) or target.suffix.lower() != ".json":
            raise ValueError("子图来源需要是项目目录中的 JSON 图纸")
        raw = json.loads(target.read_text(encoding="utf-8"))
    if bound_control and "kind" not in raw and "blocks" in raw and "links" in raw:
        raw = {**raw, "kind": "control"}
    if panel["kind"] == "control" and panel.get("lines"):
        # the same controller with its lines looked over (polished_lines); refused once the controller has changed
        from .polished_lines import dressed, load
        file = (Path(path).resolve().parent / panel["lines"]).resolve()
        if not file.is_relative_to(Path(path).resolve().parent):
            raise ValueError("改过走线的控制图需要在项目目录里")
        raw = dressed(raw, load(file), profile)
    if panel["kind"] == "control" and panel.get("paper_labels"):
        if not bound_control:
            raise ValueError("论文控制图需要当前工程的实际绑定")
        from .paper_paths import controller_look
        raw = controller_look(raw, profile, surface)
    if "font_pt" in panel:
        raw = {**raw, "figure": {**raw.get("figure", {}), "font_pt": panel["font_pt"]}}
        if raw.get("regions"):
            from .geometry import FONT_RANGE
            # Functional headings share caption type. Keep explicitly sized author labels.
            title_pt = min(max(caption_pt, FONT_RANGE[0]), FONT_RANGE[1])
            raw["regions"] = [{**r, "size": title_pt} if isinstance(r, dict) and r.get("label") and r.get("size") is None else r
                              for r in raw["regions"]]
    if panel.get("squeeze", 1) != 1:
        raw = squeezed(raw, panel["squeeze"], profile)
    if "instance" in panel or panel["kind"] in ("branches", "module_overview", "module_layers", "loop_paths", "phase_system", *ARM_KINDS, *CHB_KINDS):
        if panel["kind"] == "module_layers":
            from .paper_layers import project
            detail = project(raw, panel, profile or raw.get("profile") or "ieee-double", surface=surface)
        elif panel["kind"] == "loop_paths":
            from .paper_paths import project
            detail = project(raw, target, panel, profile or raw.get("profile") or "ieee-double", surface=surface)[0]
        elif panel["kind"] == "phase_system":
            from .paper_phase_system import project
            detail = project(raw, panel, profile or raw.get("profile") or "ieee-double", surface=surface)
        elif panel["kind"] in CHB_KINDS:
            from .paper_chb import project
            detail = project(raw, panel, profile or raw.get("profile") or "ieee-double", surface=surface)
        elif panel["kind"] in ARM_KINDS:
            from .paper_arms import project
            detail = project(raw, panel, profile or raw.get("profile") or "ieee-double", surface=surface)
        elif panel["kind"] == "branches":
            from .paper_branches import project
            detail = project(raw, panel, profile or raw.get("profile") or "ieee-double")
        elif panel["kind"] == "module_overview":
            from .paper_overview import project
            detail = project(raw, profile or raw.get("profile") or "ieee-double")
        else:
            from .modules import instance_detail
            prof = paper_profile(get_profile(profile or raw.get("profile") or "ieee-double"), raw)
            drawing = instance_detail(raw.get("modules", {}), panel["instance"],
                                      paper_labels=panel.get("paper_labels", False), prof=prof)
            if "fit_cm" in panel and "layout_version" in panel:
                # Straighten verified bends on the derived sheet only. The
                # editable module and its author-specified routes stay intact.
                from .figure_candidates import _nets
                from .paper_wiring import refine_paper_geometry
                regions = drawing.extra.get("regions", [])
                if len(regions) == 1 and not regions[0].get("label") and regions[0].get("border") == "none":
                    # Suppress an unlabelled full-sheet tint only when the
                    # panel itself encloses every device of that same sheet.
                    region = regions[0]
                    if "from" in region and "to" in region and all(
                            region["from"][0] <= x <= region["to"][0] and region["from"][1] <= y <= region["to"][1]
                            for part in drawing.elements for x, y in part.pins.values()):
                        drawing.extra["regions"] = []
                view = drawing.to_dict()
                if any(len(w) >= 4 for w in view.get("wires", [])):
                    target_profile = profile or raw.get("profile") or "ieee-double"
                    refine_paper_geometry(view, target_profile, _nets(view, target_profile))
                    drawing = Layout.from_dict(view)
            if "fit_cm" in panel:
                _fit_detail(drawing, prof, panel["fit_cm"])
            detail = drawing.to_dict()
        style = {k: v for k, v in raw.get("figure", {}).items() if k in STYLE_LIMITS or k == "style"}
        if style:
            detail["figure"] = style
        raw = detail
        if "placement" in panel:
            from .paper_placement import place
            raw = place(raw, panel["placement"],
                        paper_profile(get_profile(profile or raw.get("profile") or "ieee-double"), raw),
                        page_scale, placed)
    if "waveform" in panel:
        raw = {**raw, "waveform": deepcopy(panel["waveform"])}
    return raw, target


def _fit_detail(drawing, prof, budget):
    """Compress whitespace in a projected sheet while retaining printed type and symbol sizes."""
    from .validate import check, extent
    # Stop when the residual is below a tenth of a millimetre or a symbol would no longer fit.
    for _ in range(8):
        rep = check(drawing, prof)
        box = extent(drawing, rep.scale, prof)
        if not rep.ok or not box:
            return
        width, height = box.x1-box.x0, box.y1-box.y0
        if width <= budget[0]+.01 and height <= budget[1]+.01:
            break
        old = [rep.scale.x, rep.scale.y]
        target = [max(.1, scale*min(1., limit/size)) for scale,limit,size in zip(old, budget, (width,height))]
        # A tight height can hit the switch-pin minimum before horizontal compression is exhausted.
        for axis in (0, 1):
            good, wanted = old[axis], target[axis]
            for _ in range(8):
                new = list(old)
                new[axis] = wanted
                drawing.extra["drawing_scale"] = new
                if check(drawing, prof).ok:
                    old = new
                    break
                wanted = (good + wanted)/2
            drawing.extra["drawing_scale"] = old
        if old == [rep.scale.x, rep.scale.y]:
            break
    from .ai.nudge import fit_inset_labels
    fit_inset_labels(drawing, prof, *budget)


def signature(raw, profile):
    """Keep the established simulation hash and also check actual pin partitions."""
    from .figure_candidates import _nets
    from .waveforms import circuit_signature
    lay = Layout.from_dict(raw)
    nets, _, _ = _nets(raw, profile)
    # Waveform records check the executed controller; inline layout and an
    # external control filename are both presentation details here.
    closed = None if raw.get("waveform", {}).get("run_source") else raw.get("closed_loop")
    physical = [circuit_signature(lay), nets, closed, raw.get("electrical")]
    return hashlib.sha256(json.dumps(physical, sort_keys=True).encode()).hexdigest()


def panel_caption(raw, panel):
    """A supplied caption wins. An automatic detail follows the live definition title."""
    if panel.get("caption") or not panel.get("paper_labels"):
        return panel.get("caption", "")
    from .modules import _definitions
    spec = raw["modules"]
    name = next(i["definition"] for i in spec["instances"] if i["id"] == panel["instance"])
    title = _definitions(spec)[name].get("title") or name
    return f"{title} ({panel['instance']})"


def sources(raw, profile, path, comp, *, capture=False):
    from .paper_branches import BranchConnectionsChanged
    from .paper_placement import LayoutChanged
    from .polished_lines import LinesOutdated
    validate_compositions([comp])
    comp = deepcopy(comp)
    rows = []
    for index, panel in enumerate(comp["subfigures"]):
        status, note = "current", "跟随当前图纸"
        source = path
        try:
            data, source = source_table(raw, path, panel, profile, caption_pt=comp.get("font_pt", 8),
                                        surface=comp.get("surface"))
            is_control = data.get("kind") == "control"
            if panel["kind"] == "control" and not is_control or is_control and panel["kind"] not in ("control", "detail"):
                raise ValueError("子图类型与来源图纸不一致，请重新选择来源或类型")
            if panel["kind"] in ("waveform", "modes"):
                from .auto_modes import source_status
                lay = Layout.from_dict(data)
                current = signature(data, profile)
                provenance = source_status(lay, profile, source.parent)
                stale = (panel.get("circuit_signature", current) != current
                         or provenance["waveform_stale"]
                         or panel["kind"] == "modes" and provenance["stale_modes"])
                if stale:
                    status = "stale"
                    note = provenance["waveform_note"] if provenance["waveform_stale"] else "电路或参数已改变，需要重新仿真"
                else:
                    if panel["kind"] == "waveform" and provenance["waveform_status"] in ("external", "unaccepted"):
                        status, note = provenance["waveform_status"], provenance["waveform_note"]
                    if capture:
                        panel["circuit_signature"] = current
                if panel["kind"] == "waveform" and not data.get("waveform"):
                    status, note = "missing", "请先在波形窗口关联仿真结果或 CSV"
                elif panel["kind"] == "waveform":
                    from .waveforms import WaveStore, validate_settings
                    cfg = data["waveform"]
                    validate_settings(lay, cfg, WaveStore(source).read(cfg))
                elif panel["kind"] == "modes" and not data.get("modes"):
                    status, note = "missing", "请先识别或添加模态"
        except (BranchConnectionsChanged, LayoutChanged, LinesOutdated) as exc:
            status, note = "stale", str(exc)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            status, note = "missing", str(exc)
        rows.append({"index": index, "source": ", ".join(panel.get("instances", [])) or panel.get("instance") or panel.get("source") or str(source),
                     "kind": panel["kind"], "status": status, "note": note})
    return comp, rows


def waveform_settings(raw, panel):
    """Apply a panel's view to a copy, shared by publication and annotation editing."""
    cfg = deepcopy(raw.get("waveform", {}))
    if panel.get("channels"):
        available = {channel["column"] for channel in cfg["channels"]}
        missing = set(panel["channels"]) - available
        if missing:
            raise ValueError("波形通道已改变，请重新选择 " + ", ".join(sorted(missing)))
        cfg["channels"] = [channel for channel in cfg["channels"] if channel["column"] in panel["channels"]]
    if panel.get("window"):
        from bisect import bisect_right
        left, right = panel["window"]
        old_marks, old_intervals = cfg["boundaries"], cfg["intervals"]
        marks = [left] + [t for t in old_marks if left < t < right] + [right]
        intervals = []
        for start, end in zip(marks, marks[1:]):
            index = bisect_right(old_marks, (start + end)/2) - 1
            intervals.append(old_intervals[index] if 0 <= index < len(old_intervals) else None)
        cfg.update(window=[left, right], boundaries=marks, intervals=intervals)
    return cfg


def wave_view(raw, profile, path, panel, mono=False, *, card=False):
    """The settings and samples a waveform panel draws, in the figure's colours; raw is the panel's own table.

    On a ``card`` the curves stand alone: notes and insets were placed for a chart of its own width."""
    from .waveforms import WaveStore, validate_settings
    cfg = waveform_settings(raw, panel)
    if card:
        cfg = {k: v for k, v in cfg.items() if k not in ("notes", "insets")}
    data = WaveStore(path).read(cfg)
    if not mono:
        from .style_presets import wave_settings
        cfg, _ = wave_settings(raw, cfg, profile)
    if mono:
        for channel in cfg["channels"]:
            channel["color"] = "#333333"
        for note in cfg.get("notes", []):
            note["color"] = "black"
    validate_settings(Layout.from_dict(raw), cfg, data)
    return cfg, data


def _content(raw, profile, path, panel, mono, *, surface=None, waveform_width=None, waveform_row=None, caption_pt=8,
             check_panel=None, index=0, for_export=False, page_scale=None, placed=None):
    from .emit import emit, preamble
    from .validate import check_with_assembly, extent
    from .waveforms import wave_tex, paper, plot_channels, _body, _mode_preamble
    # the controller of this project wears the circuit's colour preset
    look = None
    if panel["kind"] == "control" and not panel.get("source") and raw.get("kind") != "control" and not mono:
        from .style_presets import controller_of
        look = controller_of(raw, profile)
    preset = (raw.get("figure") or {}).get("style")
    raw, path = source_table(raw, path, panel, profile, caption_pt=caption_pt, surface=surface,
                             page_scale=page_scale, placed=placed)
    if preset is not None and not (raw.get("figure") or {}).get("style"):
        # one sheet, one palette: a panel taken from another file without a preset of its own follows
        raw = {**raw, "figure": {**(raw.get("figure") or {}), "style": preset}}
    prof = paper_profile(get_profile(profile), raw)
    kind = panel["kind"]
    bounds = panel.get("crop_cm") if kind == "detail" else None
    if raw.get("kind") == "control" or kind == "control":
        from .control.check import check, extent as control_extent
        from .control.emit import emit as control_emit
        # A control diagram keeps the column it was laid out for (as when it is checked
        # and exported on its own); the composition then fits its natural size.
        prof = paper_profile(get_profile(raw.get("profile") or profile), raw)
        rep = check(raw, prof)
        if not rep.ok:
            raise ValueError("控制子图校验未通过 " + " · ".join(rep.errors))
        if for_export:
            from .control.house import require_exportable
            visible = None
            if bounds:
                from .geometry import Box
                crop = Box(*bounds)
                visible = {bid for bid, body in rep.geometry.bodies.items() if body.overlaps(crop)}
            require_exportable(raw, visible=visible)
        from .control.circuit import validate_binding
        bound = validate_binding(raw, path.parent, allow_missing=True)
        if check_panel:
            check_panel(index, raw, path, bound)
        box = control_extent(rep.diagram, rep.geometry, prof)
        tex = control_emit(rep, prof, mono=mono, base_dir=path.parent, look=look)
    else:
        if check_panel and kind in ("circuit", "detail"):
            check_panel(index, raw, path, None)
        lay = Layout.from_dict(raw)
        rep, assembly = check_with_assembly(lay, prof)
        if not rep.ok:
            raise ValueError("子图校验未通过 " + " · ".join(i.message for i in rep.errors))
        box = extent(assembly.view if assembly else lay, rep.scale, prof)
        if kind == "waveform":
            cfg, data = wave_view(raw, profile, path, panel, mono, card=waveform_row is not None)
            from .geometry import has_wide
            from .waveform_source import unaccepted
            cjk = bool(unaccepted(cfg)) or any(has_wide(item.get("label", item.get("text", "")))
                                               for item in cfg["channels"] + cfg.get("notes", []))
            tex = preamble(prof, cjk) + wave_tex(data, cfg, prof, [m["name"] for m in lay.modes], width_cm=waveform_width,
                                                 base_dir=path.parent, mono=mono, card_row_cm=waveform_row)
            tex += ("\n\\end{CJK}" if cjk else "") + "\n\\end{document}\n"
            dimensions = paper(cfg, prof, target="standalone", names=[m["name"] for m in lay.modes], width_cm=waveform_width,
                               channels=plot_channels(data, cfg), card_row_cm=waveform_row)
            return tex, [dimensions["total_width_cm"], dimensions["total_height_cm"]]
        if kind == "modes":
            if box is None:
                raise ValueError("模态子图为空")
            selected = panel.get("modes") or [m["name"] for m in lay.modes]
            from .pipeline import render_modes
            from .modes import modes_of, Style
            mode_map = {mode.name: mode for mode in modes_of(lay)}
            if any(name not in mode_map for name in selected):
                raise ValueError("模态名称已改变，请重新选择子图")
            results = render_modes(lay, profile, modes=[mode_map[name] for name in selected],
                                   sheet=False, base_dir=path.parent, style=Style.mono() if mono else Style(),
                                   for_export=for_export)
            if not results:
                raise ValueError("未选择模态")
            # Reuse the existing streamed-vector wrapper for large mode sets.
            tex = _mode_preamble(prof, [r.tex for r in results]).replace(r"\newcommand{\CDmodepicture}", r"\providecommand{\CDmodepicture}") + r"\begin{tabular}{@{}c@{}}"
            tex += r"\\[4pt]".join(_body(result.tex) for result in results)
            tex += "\\end{tabular}\n\\end{document}\n"
            return tex, [box.x1-box.x0, (box.y1-box.y0)*len(results)]
        tex = emit(lay, prof, rep, mono=mono, base_dir=path.parent, for_export=for_export, crop_cm=bounds)
        nudges = placed.pop("nudges", None) if placed else None
        if nudges and box is not None:
            # A moved label keeps its place in the sheet; its ink is shifted in the TeX (paper_placement.py).
            from .geometry import Box
            from .paper_placement import typeset_nudges
            tex, grown = typeset_nudges(tex, nudges, rep.scale, None if bounds else [box.x0, box.y0, box.x1, box.y1])
            if grown:
                box = Box(*grown)
    if box is None:
        raise ValueError("子图为空")
    if bounds:
        sx, sy = (rep.geometry.s, rep.geometry.s) if raw.get("kind") == "control" else (rep.scale.x, rep.scale.y)
        begin, end = (r"\begin{tikzpicture}", r"\end{tikzpicture}") if raw.get("kind") == "control" else (r"\begin{circuitikz}", r"\end{circuitikz}")
        start = tex.index("]", tex.index(begin)) + 1
        rect = f"({bounds[0]/sx:g},{bounds[1]/sy:g}) rectangle ({bounds[2]/sx:g},{bounds[3]/sy:g})"
        tex = tex[:start] + "\n\\begin{scope}\n\\clip " + rect + ";\n" + tex[start:]
        tex = tex.replace(end, "\\end{scope}\n\\pgfresetboundingbox\n\\path[use as bounding box] " + rect + ";\n" + end)
        return tex, [bounds[2]-bounds[0], bounds[3]-bounds[1]]
    return tex, [box.x1-box.x0, box.y1-box.y0]


def _row_map(rows, k, keep=0.0):
    """y -> y' closing up the free space between rows of boxes by k.

    rows: sorted (centre, half height below, half height above). Each row keeps
    its boxes; only the free band between two rows shrinks, never below keep
    (room for an arrowhead), and anything inside that band moves proportionally.
    Outside the rows everything moves with the nearest row."""
    new, factors = [rows[0][0]], []
    for (a, _, up), (b, down, _) in zip(rows, rows[1:]):
        free = (b - down) - (a + up)
        factor = 1.0 if free <= 0 else max(k, min(1.0, keep / free))
        factors.append(factor)
        new.append(new[-1] + (b - a if free <= 0 else up + down + free * factor))

    def f(y):
        if y <= rows[0][0]:
            return y - rows[0][0] + new[0]
        for i, ((a, _, up), (b, down, _)) in enumerate(zip(rows, rows[1:])):
            if y <= b:
                if y <= a + up or (b - down) - (a + up) <= 0:
                    return y - a + new[i]
                if y >= b - down:
                    return y - b + new[i + 1]
                return new[i] + up + (y - a - up) * factors[i]
        return y - rows[-1][0] + new[-1]
    return f


def squeezed(raw, k, profile=None):
    """The drawing with its vertical white space times k; type, symbols and boxes
    keep their size. A circuit fixes its paper scale (drawing_scale) with a smaller
    vertical factor and re-frames automatic stage frames at that scale; a control
    diagram closes up the free band between its rows of boxes. The panel's own check
    decides whether the result still reads."""
    raw = deepcopy(raw)
    if raw.get("kind") == "control":
        from .control.check import SUM_R, check as control_check
        rep = control_check(raw, paper_profile(get_profile(raw.get("profile") or profile or "ieee-double"), raw))
        if not rep.ok or not rep.diagram.blocks:
            return raw
        levels = {}
        for b in rep.diagram.blocks:
            x0, y0, x1, y1 = b.rect() if hasattr(b, "rect") and b.type not in ("sum", "mul", "div") else \
                (0, b.at[1] - SUM_R / rep.geometry.s, 0, b.at[1] + SUM_R / rep.geometry.s)
            key = round(b.at[1], 6)
            down, up = levels.get(key, (0.0, 0.0))
            levels[key] = (max(down, b.at[1] - y0), max(up, y1 - b.at[1]))
        # Keep room for an arrowhead plus a little line between two rows.
        f = _row_map(sorted((y, down, up) for y, (down, up) in levels.items()), k,
                     ROW_KEEP_CM / rep.geometry.s)

        def y(point):
            return [point[0], round(f(point[1]), 4)] if isinstance(point, list) and len(point) == 2 \
                and all(isinstance(v, (int, float)) for v in point) else point
        for block in raw.get("blocks", []):
            if isinstance(block, dict) and "at" in block:
                block["at"] = y(block["at"])
        for link in raw.get("links", []):
            if isinstance(link, dict):
                for key in ("from", "to"):
                    if key in link:
                        link[key] = y(link[key])
                if isinstance(link.get("via"), list):
                    link["via"] = [y(p) for p in link["via"]]
        for item in [*raw.get("texts", []), *raw.get("images", [])]:
            if isinstance(item, dict) and "at" in item:
                item["at"] = y(item["at"])
        for region in raw.get("regions", []):
            if isinstance(region, dict):
                for key in ("from", "to"):
                    if key in region:
                        region[key] = y(region[key])
        return raw
    prof = paper_profile(get_profile(profile or raw.get("profile") or "ieee-double"), raw)
    if isinstance(raw.get("drawing_scale"), list) and len(raw["drawing_scale"]) == 2:
        sx, sy = raw["drawing_scale"]
    else:
        from .validate import check
        scale = check(Layout.from_dict(raw), prof).scale
        sx, sy = scale.x, scale.y
    raw["drawing_scale"] = [round(sx, 6), round(sy, 6)]
    if not _compact_circuit(raw, k, sx, sy, prof):
        raw["drawing_scale"] = [round(sx, 6), round(max(sy * k, 0.05), 6)]
    regions = raw.get("regions") or []
    if regions and all(isinstance(r, dict) and str(r.get("id", "")).startswith("paper-stage-") for r in regions):
        # Automatic stage frames hug the parts at the printed scale: frame them again.
        from .paper_stages import language, stage_regions
        titles = [r.get("size") for r in regions if r.get("size")]
        framed, _ = stage_regions({**raw, "regions": []}, profile or raw.get("profile") or "ieee-double",
                                  language(raw), title_pt=titles[0] if titles else None)
        if framed:
            raw["regions"] = framed  # else the old frames stay and the check judges them
    return raw


# Drawing sections whose points are plain layout coordinates, and the keys holding them.
CIRCUIT_POINTS = {"annotations": ("at",), "regions": ("from", "to"), "callouts": ("from", "to", "at"),
                  "wave_symbols": ("at",), "glyphs": ("at",), "blocks": ("at",), "meters": ("at",)}
LEAD_SPARE_CM = 0.04  # kept beyond a vertical part's shortest legal pin distance


def _vertical_parts(layout, scale, prof):
    """(low y, high y, shortest pin distance in layout units) of each part drawn upright;
    a part with more than two connections keeps its height."""
    from .geometry import BODY_FRAC, EPS, MIN_LEAD, SW_HALF_SPAN, axis_sizes, sw_k, symbol_kind
    from .layout import PIN_NAMES, SWITCHES, TWO_TERMINAL
    out = []
    for el in layout.elements:
        length, _ = axis_sizes(el)
        if el.kind in TWO_TERMINAL:
            a, b = el.pins["a"], el.pins["b"]
            need = prof.bipole_len * BODY_FRAC[symbol_kind(el)] * length + 2 * MIN_LEAD
        elif el.kind in SWITCHES:
            a, b = (el.pins[p] for p in PIN_NAMES[el.kind])
            need = 2 * SW_HALF_SPAN * sw_k(prof) * length
        else:
            ys = [p[1] for p in el.pins.values()]
            if max(ys) - min(ys) > EPS:
                out.append((min(ys), max(ys), max(ys) - min(ys)))
            continue
        if abs(a[0] - b[0]) < EPS and abs(a[1] - b[1]) > EPS:
            out.append((min(a[1], b[1]), max(a[1], b[1]), (need + LEAD_SPARE_CM) / scale.y))
    return out


def _compact_circuit(raw, k, sx, sy, prof):
    """Close up a circuit vertically by k, in place, at a fixed paper scale.

    Wires and the leads of upright parts shorten by k, but an upright part's pins
    never come closer than its symbol allows, so a switch keeps its body where a
    smaller vertical scale would make its pins too short. Returns False, leaving
    raw alone, for drawings whose coordinates live elsewhere too (modules, mode
    arrows)."""
    from .geometry import Scale
    if raw.get("modules") or raw.get("instances") or any(m.get("arrows") for m in raw.get("modes", [])
                                                           if isinstance(m, dict)):
        return False
    parts = _vertical_parts(Layout.from_dict(raw), Scale(sx, sy), prof)
    if not parts:
        return False
    # Upright parts that overlap share one band, which shrinks only as far as all allow.
    rows = []
    for lo, hi, need in sorted(parts):
        factor = max(k, min(1.0, need / (hi - lo)))
        if rows and lo < rows[-1][1]:
            rows[-1][1] = max(rows[-1][1], hi)
            rows[-1][2] = max(rows[-1][2], factor)
        else:
            rows.append([lo, hi, factor])
    bands = []
    for row in rows:
        if bands and row[0] > bands[-1][1]:
            bands.append((bands[-1][1], row[0], k))
        bands.append(tuple(row))

    def f(v):
        out = v if v <= bands[0][0] else bands[0][0]
        for y0, y1, factor in bands:
            if v <= y0:
                break
            out += (min(v, y1) - y0) * factor
        return out + max(0.0, v - bands[-1][1])

    def y(point):
        return [point[0], round(f(point[1]), 4)] if isinstance(point, list) and len(point) == 2 \
            and all(isinstance(v, (int, float)) for v in point) else point
    for element in raw.get("elements", []):
        element["pins"] = {name: y(list(pt)) for name, pt in element.get("pins", {}).items()}
    raw["wires"] = [[y(list(pt)) for pt in wire] for wire in raw.get("wires", [])]
    if raw.get("hops"):
        raw["hops"] = [y(list(pt)) for pt in raw["hops"]]
    for section, keys in CIRCUIT_POINTS.items():
        for item in raw.get(section) or []:
            if isinstance(item, dict):
                for key in keys:
                    if key in item:
                        item[key] = y(item[key])
    return True


def squeeze_to_height(raw, profile, path, comp, limit=PAPER_HEIGHT_CM, floor=SQUEEZE[0], step=0.05):
    """Panels of a paper composition, vertically compacted until the stacked rows fit
    the paper height at full type size, as far as each panel stays valid (no new
    check errors or warnings). Returns (composition, evidence)."""
    from .validate import check
    comp = deepcopy(comp)
    if comp.get("preset") != "paper":
        return comp, {"status": "skipped", "reason": "只用于 paper 版式"}
    prof = paper_profile(get_profile(profile), raw)
    available = prof.width_cm - 2*prof.margin_mm/10
    gap = comp.get("gap_mm", 2)/10
    font = comp.get("font_pt", 8)

    def size(panel):
        return _content(raw, profile, path, panel, False, waveform_width=available, caption_pt=font)[1]

    def issues(panel):
        table, _ = source_table(raw, path, panel, profile, caption_pt=font)
        if table.get("kind") == "control":
            from .control.check import check as control_check
            rep = control_check(table, paper_profile(get_profile(table.get("profile") or profile), table))
            # Coordinates in a warning change with the squeeze; the kind of warning does not.
            return rep.ok, Counter(re.sub(r"-?\d+(\.\d+)?", "#", w) for w in rep.warnings)
        rep = check(Layout.from_dict(table), paper_profile(get_profile(profile), table))
        return rep.ok, Counter(i.code for i in rep.issues)

    panels = comp["subfigures"]
    try:
        sizes = [size(p) for p in panels]
    except ValueError as exc:
        return comp, {"status": "skipped", "reason": str(exc)}

    def height(sz):
        rows = paper_rows(sz, available, gap)
        return sum(max(sz[i][1] for i in row) for row in rows) + len(rows)*CAPTION_ALLOWANCE_CM + (len(rows)-1)*gap

    before = height(sizes)
    if before <= limit:
        return comp, {"status": "fits", "height_cm": round(before, 2)}
    base = {i: issues(p) for i, p in enumerate(panels) if p["kind"] in ("circuit", "control")}
    blocked = set()
    while height(sizes) > limit:
        candidates = [i for i in base if i not in blocked and panels[i].get("squeeze", 1) - step >= floor - 1e-9]
        if not candidates:
            break
        i = max(candidates, key=lambda j: sizes[j][1])
        trial = {**panels[i], "squeeze": round(panels[i].get("squeeze", 1) - step, 3)}
        try:
            ok, found = issues(trial)
            grown = found - base[i][1]
            new_size = size(trial) if ok and not grown else None
        except ValueError:
            new_size = None
        if new_size is None or new_size[1] >= sizes[i][1] - 1e-6:
            blocked.add(i)
            continue
        panels[i], sizes[i] = trial, new_size
    after = height(sizes)
    evidence = {"status": "fits" if after <= limit else "partial", "height_cm": round(after, 2),
                "before_cm": round(before, 2),
                "squeeze": {panels[i].get("caption") or panels[i]["kind"]: panels[i].get("squeeze", 1)
                            for i in base}}
    if after > limit:
        evidence["advice"] = (f"压紧空白后仍高 {after:.2f} cm，排版时会整体缩到 {limit:g} cm（约 {limit/after:.0%}），"
                              "字号随之变小；要保住正文字号，可把各子图分成单独的图，或减少子图内容")
    return comp, evidence


# Small details may grow enough to bring 7 pt source lettering up to 8 pt.
# Beyond that, leave white space instead of magnifying a narrow bridge to page width.
PAPER_MAGNIFICATION = 1.15
CAPTION_ALLOWANCE_CM = .62  # One 8 pt caption, minipage leading and separation from the diagram.


def paper_fit_height(sizes, groups, width, gap):
    """Rows and scale for panels whose natural size is taller than the paper height.

    Side by side wins when it shrinks the panels less than stacking them; otherwise
    the stacked rows are reduced to the height. The printed type check reports the
    resulting type size."""
    def stacked(rows):
        body = sum(max(sizes[i][1] for i in row) for row in rows)
        room = PAPER_HEIGHT_CM - len(rows)*CAPTION_ALLOWANCE_CM - (len(rows)-1)*gap
        return room / body

    options = [(stacked(groups), groups)]
    if len(groups) > 1:
        row = list(range(len(sizes)))
        across = (width - gap*(len(row)-1)) / sum(w for w, _ in sizes)
        tall = (PAPER_HEIGHT_CM - CAPTION_ALLOWANCE_CM) / max(h for _, h in sizes)
        options.append((min(across, tall), [row]))
    scale, rows = max(options, key=lambda option: option[0])
    return rows, min(1.0, scale)


def paper_rows(sizes, width, gap):
    """Pack contiguous panels at their natural printed widths, preserving reading order."""
    groups, row, used = [], [], 0
    for index, (w, _) in enumerate(sizes):
        if row and used + gap + w > width:
            groups.append(row)
            row, used = [], 0
        used += (gap if row else 0) + w
        row.append(index)
    if row:
        groups.append(row)
    return groups


def render(raw, profile, path, comp, *, mono=False, check_panel=None, for_export=False, typeset_ratio=None):
    """TeX of one composed page and one row per panel.

    Hand placement on a projected panel (paper_placement.py) is given in printed millimetres, so
    the page is first laid out without it to learn each panel's scale and then with the moves.
    A locked panel refuses moves that change the page scale; an unlocked one settles within a few
    rounds. typeset_ratio (panel index -> factor) is the scale TeX reported for an earlier build
    over the scale estimated here for that same build: on a page fitted to the column the two
    differ by a fraction of a percent, and the moves are applied at the typeset scale."""
    moved = [i for i, p in enumerate(comp.get("subfigures", []) if isinstance(comp, dict) else [])
             if isinstance(p, dict) and isinstance(p.get("placement"), dict) and p["placement"].get("moves")]
    if not moved:
        return _render(raw, profile, path, comp, mono=mono, check_panel=check_panel, for_export=for_export)
    from .paper_placement import Held, PlacementError, SCALE_ROUNDS, SCALE_TOLERANCE
    _, plain = _render(raw, profile, path, comp, mono=mono, for_export=for_export)
    # A neighbour can rescale a locked panel through equal-height or column fitting,
    # even if the user has never moved anything on that panel.
    watched = sorted(set(moved) | {i for i, panel in enumerate(comp["subfigures"])
                                  if (panel.get("placement") or {}).get("lock")})
    estimate = {i: plain[i]["scale"] for i in watched}
    ratio = {i: (typeset_ratio or {}).get(i, 1.0) for i in watched}
    seen = {}
    for _ in range(SCALE_ROUNDS):
        seen.clear()
        tex, rows = _render(raw, profile, path, comp, mono=mono, for_export=for_export,
                            check_panel=lambda index, *found: seen.__setitem__(index, found),
                            page_scales={i: estimate[i] * ratio[i] for i in moved})
        now = {i: rows[i]["scale"] for i in watched}
        drift = [i for i in watched if abs(now[i] - estimate[i]) > SCALE_TOLERANCE * estimate[i]]
        if not drift:
            if check_panel:
                for index in sorted(seen):
                    check_panel(index, *seen[index])
            return tex, rows
        for i in drift:
            if comp["subfigures"][i]["placement"].get("lock"):
                # Said at the typeset scale when the caller measured it, as figure_objects reports it.
                raise Held(
                    f"位移后第 {i + 1} 幅子图的印刷比例会从 {plain[i]['scale'] * ratio[i]:.4g} 变成 {now[i] * ratio[i]:.4g}，"
                    "整页其余对象都会跟着缩放。这幅子图已锁定，位移没有生效；可改小位移，或先解除锁定（unlock）",
                    "scale", panel=i, was=plain[i]["scale"] * ratio[i], now=now[i] * ratio[i])
        estimate = now
    raise PlacementError("位移后整页的印刷比例定不下来，位移没有生效；请改小位移")


def _page_head(prof, sources, texts):
    """Preamble and opening of a page that sets several panels; whether it opened a CJK environment."""
    from .geometry import has_wide
    from .waveform_insets import CJK_FONTS
    from .waveforms import _mode_preamble
    head = _mode_preamble(prof, sources)
    head = head.replace(r"\begin{document}", r"\ifdefined\fpeval\else\usepackage{xfp}\fi" + "\n" + r"\begin{document}")
    cjk_package = r"\usepackage{CJKutf8}"
    cjk = (cjk_package in head or any(has_wide(text) for text in texts)
           or any(CJK_FONTS in source for source in sources))
    if cjk:
        # The waveform font pass recognizes a document-level CJK wrapper here.
        # Delimiter newlines would become interword spaces in standalone's page box.
        opening = "\\begin{document}\n\\begin{CJK}{UTF8}{gbsn}%"
        if cjk_package not in head:
            opening = cjk_package + "\n" + opening
        head = head.replace(r"\begin{document}", opening, 1)
    return head, cjk


def _render(raw, profile, path, comp, *, mono=False, check_panel=None, for_export=False, page_scales=None):
    from .compile import _panel_label
    from .waveforms import _body
    comp, rows = sources(raw, profile, path, comp)
    if any(row["status"] in ("stale", "missing") for row in rows):
        raise UnavailableFigureSource(" · ".join(dict.fromkeys(
            row["note"] for row in rows if row["status"] in ("stale", "missing"))))
    preset = comp.get("preset", "vertical")
    if preset == "overview":
        from .overview_figure import render as overview
        return overview(raw, profile, path, comp, rows, mono=mono, check_panel=check_panel, for_export=for_export)
    fit_paper = preset == "paper" or comp.get("align") == "content"
    if fit_paper and raw.get("kind") != "control":
        from .validate import check
        parent = check(Layout.from_dict(raw), get_profile(profile))
        if not parent.ok:
            raise ValueError("原工程校验未通过 " + " · ".join(i.message for i in parent.errors))
    prof = paper_profile(get_profile(profile), raw)
    panels = [None] * len(comp["subfigures"])
    captions = [panel_caption(raw, p) for p in comp["subfigures"]]
    gap = comp.get("gap_mm", 2)/10
    available = prof.width_cm - 2*prof.margin_mm/10
    surface = comp.get("surface")
    page_scales = page_scales or {}
    placed = {i: {} for i, p in enumerate(comp["subfigures"]) if "placement" in p}
    if fit_paper:
        panels = [_content(raw, profile, path, p, mono, surface=surface, waveform_width=available,
                           caption_pt=comp.get("font_pt", 8),
                           check_panel=check_panel, index=i, for_export=for_export,
                           page_scale=page_scales.get(i), placed=placed.get(i))
                  for i, p in enumerate(comp["subfigures"])]
    frosted = surface in SURFACES.values()
    if frosted:
        from .paper_panels import EDGE, decorate

        def framed(index, content):
            # Module stacks already have surfaces for their own faces and rails.
            if comp["subfigures"][index]["kind"] == "module_layers":
                return content
            body, (w, h) = content
            return body, [w+EDGE, h+EDGE]

        if fit_paper:
            panels = [framed(i, panel) for i, panel in enumerate(panels)]
    if fit_paper and (frosted or any(p["kind"] == "module_layers" for p in comp["subfigures"])):
        # A single vertical device may be narrower than one word of its caption.
        # Allocate a readable column without enlarging the device in that column.
        from .geometry import text_size
        from .waveforms import _text
        for i, (body, (w, h)) in enumerate(panels):
            label = _text(f"({_panel_label(i)}) {captions[i]}")
            panels[i] = body, [max(w, text_size(label, comp.get("font_pt", 8))[0]), h]
    if preset == "paper":
        groups = paper_rows([size for _, size in panels], available, gap)
    elif preset == "vertical":
        groups = [[i] for i in range(len(panels))]
    elif preset == "horizontal":
        groups = [list(range(len(panels)))]
    elif preset in ("grid_two", "grid_three"):
        columns = 2 if preset == "grid_two" else 3
        groups = [list(range(i, min(i+columns, len(panels)))) for i in range(0, len(panels), columns)]
    else:
        groups = [[0]] + [list(range(i, min(i+2, len(panels)))) for i in range(1, len(panels), 2)]
    rows_tex, measurements, scale_log = [], [], []
    if fit_paper:
        body_height = sum(max(panels[i][1][1] for i in row) for row in groups)
        room = PAPER_HEIGHT_CM - len(groups)*CAPTION_ALLOWANCE_CM - (len(groups)-1)*gap
        magnification = min(PAPER_MAGNIFICATION, max(1.0, room/body_height))
        if preset == "paper" and body_height > room:
            groups, magnification = paper_fit_height([size for _, size in panels], groups, available, gap)
        measurements.append(rf"\def\CDpapermag{{{magnification:g}}}%")
    for group in groups:
        count = max(map(len, groups)) if preset.startswith("grid_") else len(group)
        width = (prof.width_cm - 2*prof.margin_mm/10 - gap*(count-1))/count
        if width <= 0:
            raise ValueError("子图间距超过纸面宽度")
        for index in group:
            if panels[index] is None:
                panels[index] = _content(raw, profile, path, comp["subfigures"][index], mono, surface=surface,
                                         waveform_width=width,
                                         caption_pt=comp.get("font_pt", 8), check_panel=check_panel, index=index,
                                         for_export=for_export, page_scale=page_scales.get(index),
                                         placed=placed.get(index))
                if frosted:
                    panels[index] = framed(index, panels[index])
        aspects = [panels[i][1][0]/panels[i][1][1] for i in group]
        equal_height = comp.get("align") == "height" and preset != "paper"
        flexible = equal_height and preset in ("horizontal", "main_plus_two") and len(group) > 1
        height = width*count/sum(aspects) if flexible else width/max(aspects)
        widths = [height * aspect if flexible else width for aspect in aspects]
        if fit_paper:
            total = sum(panels[i][1][0] for i in group)
            widths = [width*count * panels[i][1][0]/total for i in group]
            if comp.get("align") == "content":
                widths = [min(w, panels[i][1][0] * magnification) for i, w in zip(group, widths)]
        boxes = [r"\CDpanel" + _panel_label(i) for i in group]
        heights = [rf"(\the\ht{box}+\the\dp{box})" for box in boxes]
        for i, box in zip(group, boxes):
            body = _body(panels[i][0]).strip()
            measurements.append(rf"\newsavebox{{{box}}}\sbox{{{box}}}{{{body}\unskip}}%")
        if frosted:
            # Use the real ink height after typesetting to align detail cards.
            heights_cm = [f"{h} + {0 if comp['subfigures'][k]['kind'] == 'module_layers' else EDGE:g}cm"
                          for k, h in zip(group, heights)]
            measurements.append(rf"\edef\CDcardheight{{\fpeval{{max({', '.join(heights_cm)})}}pt}}%")
            for i, box in zip(group, boxes):
                if comp["subfigures"][i]["kind"] != "module_layers":
                    measurements.append(decorate(box, i, panels[i][1][0], mono, surface))
        # The validator's envelope budgets the columns. TeX measures the actual
        # ink boxes (including fonts and decorations) before fitting the row.
        row_height = r"\CDheight" + _panel_label(group[0])
        if equal_height:
            limits = [rf"{w:g}cm * {h} / \the\wd{box}" for w, h, box in zip(widths, heights, boxes)]
            measurements.append(rf"\edef{row_height}{{\fpeval{{min({', '.join(limits)})}}pt}}%")
        cells = []
        for index, cell_width, box, natural_height in zip(group, widths, boxes, heights):
            if fit_paper:
                factor = rf"min(\CDpapermag, {cell_width:g}cm / \the\wd{box})"
                if frosted:
                    factor = rf"\CDsurfacefit*{factor}"
                scaled = rf"\scalebox{{\fpeval{{{factor}}}}}{{\usebox{{{box}}}}}"
            elif equal_height:
                scaled = rf"\resizebox*{{!}}{{{row_height}}}{{\usebox{{{box}}}}}"
                factor = rf"{row_height} / {natural_height}"
            else:
                scaled = rf"\resizebox{{{cell_width:g}cm}}{{!}}{{\usebox{{{box}}}}}"
                factor = rf"{cell_width:g}cm / \the\wd{box}"
            scale_log.append(rf"\typeout{{CD-panel-scale {index}=\fpeval{{{factor}}}}}%")
            caption = captions[index]
            # Captions are plain text; circuit/control labels retain their LaTeX semantics.
            caption = "".join({"\\":r"\textbackslash{}", "&":r"\&", "%":r"\%", "$":r"\$",
                               "#":r"\#", "_":r"\_", "{":r"\{", "}":r"\}", "~":r"\textasciitilde{}",
                               "^":r"\textasciicircum{}"}.get(c, c) for c in caption)
            caption = rf"\parbox{{{cell_width:g}cm}}{{\centering ({_panel_label(index)}) {caption}}}"
            contents = [caption, scaled] if comp.get("caption_position") == "above" else [scaled, caption]
            cells.append(rf"\begin{{minipage}}[t]{{{cell_width:g}cm}}\vspace{{0pt}}\centering "
                         + r"\par\vspace{2pt}".join(contents) + r"\end{minipage}")
            rows[index]["scale"] = (min(magnification, cell_width/panels[index][1][0]) if fit_paper else
                                    height/panels[index][1][1] if equal_height else width/panels[index][1][0])
        rows_tex.append((rf"\hspace{{{gap:g}cm}}").join(cells))
    font = comp.get("font_pt", 8)
    head, cjk = _page_head(prof, [p[0] for p in panels], captions)
    tex = head + rf"\fontsize{{{font:g}}}{{{font*1.2:g}}}\selectfont" + "%\n" + "\n".join(measurements)
    grid = "\\begin{tabular}{@{}c@{}}\n" + (rf"\\[{gap:g}cm]" + "\n").join(rows_tex) + "\n\\end{tabular}"
    if fit_paper and frosted:
        # Count caption and row spacing separately. Measure the live card
        # heights (incl. shadows) before committing to the final scale.
        usable = PAPER_HEIGHT_CM - 2*prof.margin_mm/10
        fixed = len(groups)*CAPTION_ALLOWANCE_CM+(len(groups)-1)*gap
        tex += "\n" + r"\def\CDsurfacefit{1}\newsavebox{\CDpaperpage}\sbox{\CDpaperpage}{" + grid + "}%\n"
        tex += (rf"\ifdim\dimexpr\ht\CDpaperpage+\dp\CDpaperpage\relax>{usable:g}cm "
                rf"\edef\CDsurfacefit{{\fpeval{{max(0.1,({usable-fixed:g}cm)/"
                rf"max(1pt,\the\ht\CDpaperpage+\the\dp\CDpaperpage-{fixed:g}cm))}}}}\fi%")
    elif fit_paper and len(groups) > 1 and magnification > 1:
        # TeX adds minipage leading and can wrap captions. Test the assembled
        # rows before spending the spare page height on optional enlargement.
        usable = PAPER_HEIGHT_CM - 2 * prof.margin_mm / 10
        tex += "\n" + r"\newsavebox{\CDpaperpage}\sbox{\CDpaperpage}{" + grid + "}%\n"
        tex += rf"\ifdim\dimexpr\ht\CDpaperpage+\dp\CDpaperpage\relax>{usable:g}cm \def\CDpapermag{{1}}\fi%"
    tex += "\n" + "\n".join(scale_log) + "\n" + grid + "%\n"
    tex += ("\\end{CJK}%\n" if cjk else "") + "\\end{document}\n"
    for index, report in placed.items():
        if report:
            rows[index]["placement"] = report
    return tex, rows
