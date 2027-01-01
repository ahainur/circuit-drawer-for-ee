"""Select native publication panels from closed-loop bindings and a recorded run."""
from bisect import bisect_left
from pathlib import Path

from .figure_composition import source_table
from .layout import Layout
from .spice import VOLTAGE_SOURCES, connected_layout, make_deck, number
from .waveform_source import run_signature, validate_source
from .waveforms import COLORS, UNITS, WaveStore, column_defaults, validate_settings

# Allocate roughly one fifth of the chart to the pre-step operating point.
# Keep the entire recorded response so a slow recovery is not clipped.
BASELINE_TO_RESPONSE = 0.25


def _single(items, what):
    if len(items) != 1:
        raise ValueError(f"{what}需要唯一匹配，找到 {len(items)} 个。")
    return items[0]


def _step_channels(layout, profile, deck):
    # Use the same identities and probe order as the simulator, including expanded modules.
    electrical = connected_layout(layout, profile)[0] if "modules" in layout.extra else layout
    simulation = electrical.extra["simulation"]
    voltages = {e.id for e in electrical.elements if e.kind in VOLTAGE_SOURCES}
    steps = [(key, cfg["wave"]) for key, cfg in simulation["components"].items()
             if key in voltages and cfg.get("wave", {}).get("kind") == "step"]
    device, wave = _single(steps, "输入电压阶跃源")
    start = number(wave["delay"], "wave.delay")
    end = start + number(wave["rise"], "wave.rise")
    source_nodes = {deck.pin_nodes[f"{device}.{pin}"] for pin in ("a", "b")}
    bindings = layout.extra["closed_loop"]["inputs"]
    feedback = {binding["probe"] for binding in bindings.values() if "probe" in binding}
    inputs, outputs = [], []
    for probe, column in zip(simulation["probes"], deck.columns[1:], strict=True):
        if probe["kind"] != "voltage":
            continue
        nodes = {deck.pin_nodes[probe[pin]] for pin in ("positive", "negative")}
        if nodes == source_nodes:
            inputs.append(column)
        elif probe["name"] in feedback:
            outputs.append(column)
    columns = [_single(inputs, f"跨接 {device} 两端的电压探针"), _single(outputs, "控制器绑定的输出反馈电压探针")]
    return device, start, end, columns


def _disturbance(raw, profile, path, csv):
    layout = Layout.from_dict(raw)
    deck = make_deck(layout, profile, path.parent)
    device, start, end, columns = _step_channels(layout, profile, deck)
    store = WaveStore(path)
    cfg = store.import_settings(layout, {"source": str(csv)}) if csv is not None else raw.get("waveform", {})
    record = cfg.get("run_source", {})
    if not isinstance(record, dict) or record.get("kind") != "ngspice":
        raise ValueError("需要本工程的 ngspice 功率波形；请运行闭环仿真并载入带 .source.json 的功率 CSV。")
    validate_source(record, cfg.get("sha256"))
    if record["signature"] != run_signature(deck):
        raise ValueError("实际运行的电路、控制算法或采样设置已改变，请重新仿真并载入新结果。")
    data = store.read(cfg)
    missing = [col for col in columns if col not in data.columns]
    if missing:
        raise ValueError("功率 CSV 缺少所需电压通道：" + "、".join(missing))
    if not data.time[0] < start < end < data.time[-1]:
        raise ValueError("记录需要同时覆盖阶跃前的基线和过渡结束后的响应，请调整工况并重新仿真。")
    last = data.time[-1]
    pre = bisect_left(data.time, start) - 1
    baseline = min(pre, bisect_left(data.time, start - (last - start) * BASELINE_TO_RESPONSE))
    window = [data.time[baseline], last]
    span = last - window[0]
    unit = next(unit for unit, seconds in UNITS.items() if span >= seconds or unit == "us")
    active = {c["column"]: c for c in cfg.get("channels", [])}
    channels = []
    for i, col in enumerate(columns):
        channel = {"column": col, **column_defaults(col), "color": COLORS[i]}
        if col in active:
            channel.update({key: active[col][key] for key in ("label", "color")})
        channels.append(channel)
    view = {key: cfg[key] for key in ("version", "source", "sha256", "time_column", "time_unit", "run_source")}
    view.update(channels=channels, window=window, display_unit=unit, relative_time=False,
                boundaries=[window[0], start, last], intervals=[None, None], slice_style="lines")
    validate_settings(layout, view, data)
    caption = f"Simulated response to the input-voltage step at {start / UNITS[unit]:g} {unit}"
    panel = {"kind": "waveform", "caption": caption, "waveform": view}
    evidence = {"source_element": device, "step_s": start, "transition_end_s": end, "window_s": window,
                "input_column": columns[0], "feedback_column": columns[1], "csv_sha256": record["sha256"]}
    return panel, evidence


def plan(raw, profile, path, purpose, csv=None, *, advice=None, language=None, control_source=None,
         signal_style="arrow", control_look="paper", lines=None):
    """Return an editable composition. Only the caller can adopt it in the source.

    lines names a result of polish_control_figure beside the project: the panel shows the same
    controller with those lines.

    language (zh/en) sets captions and automatic group titles; by default it follows
    the drawing's own text. A circuit without closed_loop can still show a control
    diagram that is not simulatable (purpose control only): control_source, or
    control_view.control, names that diagram's JSON file in the project.
    signal_style "sensor" draws sensor rings and voltage taps at the sampling
    points instead of current arrows and voltage symbols (paper_signals).
    control_look "paper" gives the embedded controller the tinted look of published
    figures (control.paper, appearance fields only); "as_is" keeps its own colours."""
    from .paper_stages import caption, language as drawing_language, record_skipped_frames
    lang = drawing_language(raw, language)
    if purpose == "power":
        from .paper_groups import power_draft
        if raw.get("kind") == "control" or csv is not None:
            raise ValueError("三相主电路排布需要功率电路工程。")
        drawing, evidence = power_draft(raw, profile, lang)
        result = _composition(raw, "phase-power", [{"kind": "circuit", "caption": caption("circuit", lang)}],
                              {"phase_layout": evidence}, drawing)
        if drawing is not None:
            from .editor.figure import _advice
            from .paper_type import fit_power_type, measure_type
            limits = _advice(advice)
            # Stage frames have fixed corners: fit the type on the bare drawing, then
            # frame the stages at the adopted type size so every label stays inside.
            reframe = evidence.get("stages", {}).get("status") == "framed"
            fitted = {k: v for k, v in drawing.items() if k != "regions"} if reframe else drawing
            comp, printed = fit_power_type(fitted, profile, path, result["composition"], limits)
            if reframe:
                from .paper_stages import stage_regions
                view, _ = source_table(fitted, path, comp["subfigures"][0], caption_pt=comp.get("font_pt", 8))
                regions, evidence["stages"] = stage_regions(view, profile, lang, title_pt=comp.get("font_pt"))
                drawing = result["table"] = {**fitted, "regions": regions} if regions else fitted
                if printed.get("status") != "unknown":
                    printed = {**printed, **measure_type(drawing, profile, path, comp, limits)}
            result["composition"], result["evidence"]["printed_type"] = comp, printed
        record_skipped_frames(result["composition"], evidence.get("stages"))
        return result
    view = raw.get("control_view") if isinstance(raw.get("control_view"), dict) else {}
    if isinstance(raw.get("closed_loop"), dict):
        if control_source is not None:
            raise ValueError("工程已有 closed_loop.control，组合图使用它；不要另传 control_source。")
        shown = None
    else:
        shown = control_source if control_source is not None else view.get("control")
        if shown is None:
            raise ValueError("当前工程没有关联闭环控制器。只展示控制框图时，传 control_source"
                             "（项目内控制图 JSON 的相对路径），或设置 control_view.control。")
        if purpose != "control":
            raise ValueError("输入扰动响应需要可仿真的 closed_loop；只展示的控制图仅用于 control。")
        if not isinstance(shown, str) or not shown.strip():
            raise ValueError("只展示的控制图请保存为项目内 JSON 文件，再填它的相对路径。")
    path = Path(path)
    look = None
    if purpose == "control" and shown is None:
        if control_look not in ("paper", "as_is"):
            raise ValueError("控制框图样式请选择 paper 或 as_is。")
        if control_look == "paper":
            raw, look = paper_controller(raw)
    control_panel = {"kind": "control", "caption": caption("control", lang),
                     **({"source": shown} if shown is not None else {}), **({"lines": lines} if lines else {})}
    controller, controller_path = source_table(raw, path, control_panel)
    if controller.get("kind") != "control":
        raise ValueError("闭环控制器的来源需要是控制图。")
    drawing = None
    if purpose == "control":
        if csv is not None:
            raise ValueError("控制原理图无需传入波形 CSV。")
        control_view = raw.get("control_view")
        if isinstance(control_view, dict) and control_view.get("display") == "expanded":
            # The expanded frame already renders this exact controller.
            panels = [{"kind": "circuit", "caption": caption("circuit_and_control", lang)}]
        else:
            panels = [{"kind": "circuit", "caption": caption("circuit", lang)}, control_panel]
        evidence = {"controller": str(controller_path) if controller_path != path else "embedded",
                    **({"display_only": True} if shown is not None else {})}
        opaque = black_boxes(controller)
        if opaque:
            evidence["black_box"] = opaque
        from .control.flow import flow_issues
        flow = flow_issues(controller)
        if flow:
            evidence["flow"] = flow
        from .paper_groups import prepare
        drawing, guidance = prepare(raw, controller, profile, lang)
        if guidance:
            evidence["drawing"] = guidance
        if drawing is None and not raw.get("regions"):
            # No bridge was recognised from the modulation bindings: frame the stages
            # found from the DC buses instead. Author-made regions take priority.
            from copy import deepcopy
            from .paper_stages import stage_frames
            moved, regions, evidence["stages"] = stage_frames(raw, profile, lang)
            if regions:
                drawing = {**deepcopy(moved), "regions": regions}
        if look is not None:
            evidence["look"] = look
            if drawing is None and look["changes"]:
                drawing = raw
        if shown is None:
            # Name each measured quantity in the circuit with the controller's own symbol.
            from .paper_signals import marks
            marked, evidence["signals"] = marks(raw if drawing is None else drawing, controller, profile,
                                                signal_style)
            if marked is not None:
                drawing = marked
    elif purpose == "input-disturbance":
        panel, evidence = _disturbance(raw, profile, path, csv)
        panels = [panel]
    else:
        raise ValueError("闭环论文图用途请选择 control 或 input-disturbance。")
    result = _composition(raw, "closed-loop-" + purpose, panels, evidence, drawing)
    if purpose == "control":
        # Natural printed size for every panel: the circuit and the controller keep one
        # type size, and the rows pack side by side when their widths fit the column.
        result["composition"].update(preset="paper", align="content", font_pt=8, gap_mm=2)
        # Too tall for the page: close up the white space between rows before any
        # uniform reduction shrinks the type.
        from .figure_composition import squeeze_to_height
        result["composition"], result["evidence"]["height"] = squeeze_to_height(
            result.get("table", raw), profile, path, result["composition"])
        record_skipped_frames(result["composition"], evidence.get("stages") or guidance.get("stages"))
    return result


def paper_controller(raw):
    """The circuit with its embedded controller in the tinted paper look.

    Published figures draw same-function blocks in one fill, rounded with a shadow and
    no black frame, and references and measurements as plain black text (the look the
    owner approved on 2026-11-24).  Only appearance fields change, so the simulated
    controller is the same.  A controller kept in its own file is left as it is."""
    control = raw["closed_loop"].get("control")
    if not isinstance(control, dict):
        return raw, {"status": "skipped", "changes": 0,
                     "note": "控制器在单独的文件里，组合图按原样画；要论文配色，对那个控制图用 apply_paper_look"}
    from copy import deepcopy
    from .control.paper import classes, paper_edits, text_colors
    edits = paper_edits(control)
    if not edits:
        return raw, {"status": "paper", "changes": 0, "classes": classes(control)}
    kept, dimmed = text_colors(control)
    raw = deepcopy(raw)
    styled = raw["closed_loop"]["control"]
    for edit in edits:
        *parents, key = edit["path"]
        target = styled
        for step in parents:
            target = target[step]
        target[key] = edit["value"]
    return raw, {"status": "paper", "changes": len(edits), "classes": classes(styled),
                 **({"kept_text_colors": kept} if kept else {}), **({"text_colors_to_black": dimmed} if dimmed else {})}


def black_boxes(controller):
    """Show which C blocks conceal a loop and how to expose the actual signals."""
    from .control.flow import hidden_c_controllers
    blocks = hidden_c_controllers(controller)
    if not blocks:
        return None
    return {"blocks": blocks, "message": (
        "控制器里的 C 代码方块 " + "、".join(blocks) + " 在图上只能画成一个方框：方框里写的环路（给定、比较、PI、限幅、"
        "模式选择）都在代码里，论文图看不到。要让图画出各个环，用标准方块搭同一个控制器（求和、PI 带限幅、"
        "增益、MIN/MAX 选择、乘除；坐标排不开时调 arrange_control 自动排布），或用 add_control_loop 生成（storage_bus：储能端口维持母线，如超级电容；"
        "current_sharing：并联均流；pfc_inverter3：PFC 加三相逆变；generic：按环写出任意控制器），再仿真、出图；图和仿真仍是同一份控制器")}


def _composition(raw, name, panels, evidence, drawing):
    taken = {comp["id"] for comp in raw.get("figure", {}).get("compositions", [])}
    identifier = name
    suffix = 2
    while identifier in taken:
        identifier = f"{name}-{suffix}"
        suffix += 1
    result = {"composition": {"id": identifier, "preset": "vertical", "subfigures": panels}, "evidence": evidence}
    if drawing is not None:
        result["table"] = drawing
    return result
