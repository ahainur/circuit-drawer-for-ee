"""Simulation-backed candidates for ideal-switch RLC circuits, open loop or switched by a closed loop.

Candidates stay outside the coordinate table until apply() is explicitly called.
Adaptive solver points, short intervals and convergence evidence are retained.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import deque
from copy import deepcopy
import csv
from dataclasses import dataclass, replace
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import tempfile
import time

from .continuation import ContinuationError
from .layout import Layout, windings
from .modes import (SIDE_LOOP_SHARE, Mode, complete_loops, measured_loops, states, _member, _net_sequence, _edges_of,
                    solve)
from .profiles import get_profile
from .spice import (SpiceCancelled, SpiceError, SpiceTimeout, ends_after, make_deck, number, executable, _simulate,
                    stated as spice_stated, switch_state, without_junction_senses)

# Eight complete cycles catch slow envelope drift missed by adjacent edge times.
CHECK_CYCLES = 8
PHASE_SAMPLES = 256
# Require phase-matched drift below 5% of ripple, with a numerical noise floor.
RIPPLE_DRIFT = 0.05
RELATIVE_FLOOR = 1e-5
ABSOLUTE_FLOOR = 1e-7
EDGE_TOLERANCE = 0.02  # fraction of a switching period
PERIOD_MATCH_RTOL = 1e-4  # numerical period margin, in addition to measured edge brackets
# Multiple winding zero crossings add short states to each switching event.
# Bound review size while retaining the complete measured period.
MAX_CANDIDATES = 128
# A closed loop's comparator turns the switch off between two solver steps, so at a step of 2 % of the period
# the on-time wanders by 3 % and no two cycles agree (a 100 kHz peak-current flyback at 200 ns; steady to 0.01 %
# from 0.5 % of the period down).  Its last periods are run at that step, continued from the state before them:
# at once above LOOP_COARSE, and below it only when the on-time wanders, since the finer comparator also shifts
# the duty a little (1 % of the output at 1 % steps) and a slow loop then takes milliseconds to settle again.
LOOP_STEP = 0.005
LOOP_COARSE = 0.01
LOOP_CYCLES = 40
# in the modes for a figure: a winding's current below this share of its peak has no direction of its own (the
# ringing of an idle interval), a side path below this share of the largest current gets no loop, and an interval
# below this share of the period does not split a switch state in two by a current's sign (ringing after an edge)
MAIN_SIGN = 0.10
MAIN_SHARE = 0.05
MAIN_SPLIT = 0.05
LOOP_SHIFT = 2     # of PHASE_SAMPLES: 0.8 % of the period
# A regulated output keeps moving a little long after the switching repeats: the loop answers each jitter of the
# comparator, and the ripple it is measured against is small (0.4 mV on the 12 V of the variable-frequency LLC
# example, 26 mV on the 48 V of a phase-shifted bridge).  A tenth of a percent moves no boundary of a mode; those
# and the winding currents are checked on their own.  A soft start of 10 ms moves 0.8 % in eight periods of
# 100 kHz and stays refused.
LOOP_CREEP = 1e-3  # of a capacitor's voltage
SUPPORTED = {"R", "L", "C", "V", "I", "D", "nmos", "pmos", "port", "transformer"}
DEFAULTS = {"current_floor": 0.001, "current_relative": 0.01,
            "short_fraction": 0.005}
NOTE = ("支持理想开关与变压器模型：开环定频驱动，以及闭环的开关模型（PWM、峰值电流、移相和变频调制）。"
        "请核对完整周期的候选区间和方向后确认写入。")


class AutoModeError(ValueError):
    pass


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode()).hexdigest()


def current_refs(layout):
    """Drawing references shared by recognition settings and winding probes."""
    if "modules" in layout.extra:
        from .modules import assemble
        try:
            layout = assemble(layout).sheets
        except (ValueError, KeyError, TypeError):
            return []  # Invalid drafts still need their normal validation report.
    return [m.ref for m in _edges_of(layout)
            if layout.element(m.el).kind in {"L", "transformer"}]


def recognition_settings(options, inductors):
    options = {} if options is None else options
    if not isinstance(options, dict) or set(options) - {*DEFAULTS, "distinguish"}:
        raise AutoModeError("模态识别设置包含未知字段。")
    settings = {**DEFAULTS, **options}
    for key, upper in (("current_floor", 1e6), ("current_relative", 0.1), ("short_fraction", 0.05)):
        value = settings[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 < value <= upper:
            raise AutoModeError(f"{key} 须为大于 0 且不超过 {upper:g} 的数值。")
    settings.setdefault("distinguish", inductors)
    chosen = settings["distinguish"]
    if not isinstance(chosen, list) or any(not isinstance(e, str) or e not in inductors for e in chosen) or len(set(chosen)) != len(chosen):
        raise AutoModeError("区分量必须是不重复的电感或绕组编号。")
    return settings


def physical_signature(deck):
    # Keep the original signature format so existing provenance remains valid;
    # junction-sense convergence aids carry no current and are excluded.
    physical = [s for s in without_junction_senses(deck.text).split(".control\n", 1)[0].splitlines()[1:]
                if not s.startswith(("*", ".save"))]
    from .waveform_source import run_signature
    # a sampled controller runs inside .control, which the lines above leave out
    sampled = {"control": run_signature(deck)} if deck.digital_loop else {}
    return _hash({"deck": physical, "pins": deck.pin_nodes, "elements": deck.element_names, **sampled})


def source_status(layout, profile="ieee-single", base_dir=None):
    """Check provenance without running the solver or changing stored results."""
    from .waveforms import circuit_signature
    sources = [(i, m["source"]) for i, m in enumerate(layout.modes)
               if isinstance(m, dict) and isinstance(m.get("source"), dict) and m["source"].get("kind") == "simulation"]
    waveform = layout.extra.get("waveform")
    waveform = waveform if isinstance(waveform, dict) else {}
    wave_source = waveform.get("mode_source")
    run = waveform.get("run_source")
    native = isinstance(run, dict) and run.get("kind") in ("ngspice", "ngspice-window")
    deck, signature, reason = None, None, ""
    if sources or wave_source or native:
        try:
            deck = make_deck(layout, profile, base_dir)
            if sources or wave_source:
                signature = physical_signature(deck)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            reason = str(exc)
    simulation = layout.extra.get("simulation", {})
    transient_hash = _hash(simulation.get("transient", {}) if isinstance(simulation, dict) else simulation)
    def stale(source):
        return (not isinstance(source, dict) or source.get("signature") != signature or signature is None
                or source.get("transient_hash", transient_hash) != transient_hash)
    from .waveform_source import UNACCEPTED, run_signature, unaccepted, validate_source
    status, note = "current", ""
    try:
        if "run_source" in waveform:
            validate_source(run, waveform.get("sha256"))
        if native:
            if deck is None:
                status, note = "unverified", "无法核对本次仿真的控制器或电路：" + reason
            elif run["signature"] != run_signature(deck):
                status, note = "stale", "实际运行的电路、控制算法或采样设置已改变，请重新仿真并载入新结果。"
        elif wave_source and stale(wave_source):
            status, note = "stale", "电路或仿真参数已改变，已有仿真模态或绑定波形已过期。"
        elif run == {"kind": "external"} or unaccepted(waveform):
            if waveform.get("circuit_signature") != circuit_signature(layout):
                status, note = "stale", "电路连接或仿真参数已改变，请重新载入对应工况的 CSV 后导出。"
            elif unaccepted(waveform):
                status, note = "unaccepted", f"{UNACCEPTED}：这份波形可以出图，不能当验收证据，图上会印这几个字。"
            else:
                status, note = "external", "外部数据，未核对本工程的控制算法。"
        elif waveform and "closed_loop" in layout.extra and not wave_source:
            status, note = "unverified", "闭环波形缺少运行记录。请重新仿真，或载入附带 .source.json 的 CSV。实测或其他工具的数据可在导入时标为外部数据。"
        elif waveform and not wave_source and waveform.get("circuit_signature") != circuit_signature(layout):
            status, note = "stale", "电路连接或仿真参数已改变，请重新载入对应工况的 CSV 后导出。"
    except (KeyError, TypeError, ValueError) as exc:
        status, note = "unverified", str(exc)
    return {"stale_modes": [i for i, source in sources if stale(source)],
            "waveform_status": status, "waveform_note": note, "waveform_stale": status in ("stale", "unverified"),
            "reason": reason}


@dataclass(frozen=True)
class Clock:
    """How the circuit switches: the longest and the shortest period it may have, whether the period
    has to be measured (variable frequency), whether a loop moves the edges, the clocked switches."""
    longest: float
    shortest: float
    switches: tuple[str, ...]
    measured: bool = False
    loop: bool = False


def _clock(layout, loop, purpose) -> Clock:
    components = layout.extra["simulation"]["components"]
    driven = loop.driven if loop else {}
    switches, spans, direct = [], [], []
    if loop and loop.averaged:
        raise AutoModeError(f"{purpose}需要开关模型：平均模型没有逐周期的开关动作（"
                            + "、".join(sorted({out for _, out in loop.averaged.values()}))
                            + "）。请把 closed_loop.outputs 里这些输出的 model 改为 switching 后另存副本。")
    for e in layout.elements:
        if e.kind not in {"nmos", "pmos"}:
            continue
        cfg = loop.outputs[driven[e.id]] if e.id in driven else {}
        modulation = cfg.get("modulation", "pwm") if cfg else "pwm"
        if modulation == "hysteresis":
            raise AutoModeError(f"{purpose}不支持滞环控制：{e.id} 的开关周期由电流碰到滞环上下沿决定，"
                                "没有可对齐的固定周期。")
        if modulation == "gate" or spice_stated(components.get(e.id, {})):
            direct += [e.id] if modulation == "gate" else []
            continue      # a contactor: its state has to hold over the window (checked on the record)
        switches.append(e.id)
        if modulation == "vco":
            spans.append((1 / cfg["frequency_max"], 1 / cfg["frequency_min"]))
        else:
            f = cfg["frequency"] if modulation == "sps" else number(components[e.id]["frequency"], e.id)
            spans.append((1 / f, 1 / f))
    if not switches and direct:
        raise AutoModeError(f"{purpose}需要固定或可测的开关周期：{'、'.join(direct)} 由控制器直接给通断信号（modulation 为 gate，"
                            "例如滞环或状态机），何时动作由控制器当时的判断决定，没有可对齐的周期。")
    if not switches or not current_refs(layout):
        raise AutoModeError(f"{purpose}需要至少一个 PWM 开关和一个电感或变压器。")
    if any(not math.isclose(a, b, rel_tol=1e-9) for span in spans for a, b in zip(span, spans[0])):
        raise AutoModeError(f"当前{purpose}要求所有开关使用相同频率。")
    shortest, longest = spans[0]
    return Clock(longest, shortest, tuple(switches), longest > shortest * (1 + 1e-9), loop is not None)


def prepare(layout: Layout, options=None, profile="ieee-single", base_dir=None):
    deck, scene, settings, period, signature = _prepare(layout, options, profile, base_dir)
    return deck, scene.report, settings, period, signature


def _prepare(layout, options=None, profile="ieee-single", base_dir=None, *, purpose="模态识别"):
    if "closed_loop" in layout.extra and purpose != "模态识别":
        raise AutoModeError(f"本阶段支持定频开环驱动；闭环和平均模型的{purpose}待接入。")
    deck, scene, settings, clock, signature = _examine(layout, options, profile, base_dir, purpose)
    return deck, scene, settings, clock.longest, signature


def _examine(layout, options=None, profile="ieee-single", base_dir=None, purpose="模态识别"):
    from .mode_scene import ModeScene
    loops, layout0 = [], layout

    def see_loop(_layout, _names, _node, loop):
        loops.append(loop)
        return [], []
    try:
        if "closed_loop" in layout.extra:
            make_deck(layout, profile, base_dir, capture=see_loop)
        deck = make_deck(layout, profile, base_dir)
        scene = ModeScene(layout, get_profile(profile))
    except ValueError as exc:
        raise AutoModeError(str(exc)) from exc
    signature = physical_signature(deck)
    layout = scene.layout
    unsupported = [e.id for e in layout.elements if e.kind not in SUPPORTED]
    if any(e.kind == "vac" for e in layout.elements):
        raise AutoModeError(f"当前{purpose}不支持这些器件模型：" + "、".join(unsupported)
                            + "。接交流源的电路，导通情况随工频相位逐个开关周期变化，没有一个能代表全部的周期。")
    if unsupported:
        raise AutoModeError(f"当前{purpose}不支持这些器件模型：" + "、".join(unsupported))
    mapping = layout.extra.get("model_mapping", {})
    if not isinstance(mapping, dict) or "switch" in mapping or any(
            not isinstance(value, dict) or value.get("model") != "ideal" for value in mapping.values()):
        raise AutoModeError(f"当前{purpose}需要默认理想开关与理想 RLC 映射，请另存适用模型的副本。")
    if not scene.report.ok:
        raise AutoModeError("图纸校验未通过，请先修正问题栏后预览模态。")
    switches = [e for e in layout.elements if e.kind in {"nmos", "pmos"}]
    sim = layout.extra["simulation"]
    if any("g" in e.pins and sim["components"][e.id].get("gate_drive", "external") == "external" for e in switches):
        raise AutoModeError(f"{purpose}需要已声明周期的内部 PWM 驱动；外部栅极电路请先通过瞬态波形核对周期和状态。")
    if purpose != "模态识别" and any(spice_stated(sim["components"].get(e.id, {})) for e in switches):
        raise AutoModeError(f"{purpose}要求开关都按 PWM 工作；设了常通／常断或定时切换（state）的开关请先改回 PWM，或另存副本。")
    inductors = current_refs(layout)
    clock = _clock(layout, loops[0] if loops else None, purpose)
    period = clock.longest
    for e in switches:
        points = switch_state(sim["components"][e.id], e.id) if spice_stated(sim["components"][e.id]) else None
        if points and points[-1][0] > deck.stop - (CHECK_CYCLES + 3) * period:
            raise AutoModeError(f"{e.id} 在分析窗口内还要切换（最后一次在 {points[-1][0]:g} s）。"
                                "请延长仿真，让末尾至少十一个周期内它保持不动。")
    for e in layout.elements:
        cfg = sim["components"].get(e.id, {})
        if number(cfg.get("phase_ramp", 0), e.id) and number(cfg.get("phase_shift", 0), e.id):
            # _pwm_lines resumes fixed PULSE drives after the ramp and one cycle.
            settled = max(number(cfg["phase_ramp"], e.id), number(cfg.get("delay", 0), e.id)) + 2 * period
            if settled > deck.stop - (CHECK_CYCLES + 3) * period:
                raise AutoModeError("移相软启动尚未结束，分析窗口需要固定相位：" + e.id)
        if number(cfg.get("breakdown_voltage", 0), e.id):
            raise AutoModeError(f"当前{purpose}需要正向二极管模型：" + e.id)
    settings = recognition_settings(options, inductors)
    if (_window_step(deck, sim["transient"]) > EDGE_TOLERANCE * clock.shortest * (1 + 1e-9)
            and _refined(layout0, deck, clock) is None):
        raise AutoModeError(f"{purpose}要求最大积分步长不超过周期的 2%，请减小 max_step。")
    if deck.stop < (CHECK_CYCLES + 2) * period:
        raise AutoModeError("仿真时长至少需要十个开关周期。")
    return deck, scene, settings, clock, signature


def _window_step(deck, transient):
    """The largest integration step over the end of the run, where the analysis window lies."""
    if deck.fine:
        return deck.fine["max_step"]
    return deck.parts[-1].max_step if deck.parts else number(transient["max_step"], "max_step")


def _refined(layout, deck, clock):
    """A closed-loop circuit whose last periods run at a step fine enough for its comparator, or None."""
    transient = layout.extra["simulation"]["transient"]
    if not clock.loop or deck.sps_timing or deck.fine or _window_step(deck, transient) <= LOOP_STEP * clock.shortest * (1 + 1e-9):
        return None
    grid = deck.step
    start = round(math.floor((deck.stop - min(LOOP_CYCLES * clock.longest, deck.stop / 2)) / grid) * grid, 15)
    if start <= 0:
        return None
    tail = deck.stop - start
    step = tail / math.ceil(tail / (LOOP_STEP * clock.shortest) * (1 - 1e-9))
    fine = deepcopy(layout)
    fine.extra["simulation"]["transient"].update(fine_start=start, fine_step=step, fine_max_step=step)
    return fine


# a figure list that speaks of the modes already, also to say that they are left out
MODES_NAMED = re.compile(r"模态|\b(?:operating|switching) modes?\b|\bmode figures?\b", re.IGNORECASE)
FIGURE_ITEM = "模态图：一个开关周期里每种导通状态的电流回路，(a)(b)(c) 合成一张（取自开关仿真，identify_modes）"
FIGURE_COPY = ("；当前电路用的是平均模型：保留原工程，在开关模型的副本里把对应 closed_loop.outputs 的 model 改为 switching，"
               "核对开关绑定、频率和仿真步长，再运行 identify_modes")


def figure_item(table, profile="ieee-single", base_dir=None):
    """The mode figure of a converter's figure list: (the item, None), or (None, why it cannot be drawn).

    (None, None) for a circuit that does not switch."""
    elements = [e for e in table.get("elements", []) if isinstance(e, dict)]
    components = (table.get("simulation") or {}).get("components") or {}
    if not any(e.get("kind") in ("nmos", "pmos", "igbt") and not spice_stated(components.get(e.get("id"), {}))
               for e in elements) or not any(e.get("kind") in ("L", "transformer") for e in elements):
        return None, None
    from .closed_loop import output_model
    table, copied = deepcopy(table), False
    loop = table.get("closed_loop")
    outputs = loop.get("outputs") if isinstance(loop, dict) else None
    for cfg in outputs.values() if isinstance(outputs, dict) else []:
        if isinstance(cfg, dict) and output_model(cfg) == "average":
            cfg["model"], copied = "switching", True
    try:
        if copied:      # an averaged run steps over whole periods; its switching copy needs a finer step
            rates = [number(components[e["id"]]["frequency"], e["id"]) for e in elements
                     if "frequency" in components.get(e.get("id"), {})]
            table["simulation"]["transient"]["max_step"] = LOOP_COARSE / max(rates)
        _examine(Layout.from_dict(table), None, profile, base_dir)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return None, str(exc).splitlines()[0][:200]
    return FIGURE_ITEM + (FIGURE_COPY if copied else ""), None


def _wanders(times, data, clock):
    """Whether the on-time of a clocked switch jumps to and fro from cycle to cycle instead of moving one way."""
    for switch in clock.switches:
        gate = data[f"gate:{switch}"]
        crossings = _crossings(times, gate, 0.5)
        if gate[0] > 0.5:
            crossings = crossings[1:]
        widths = [off - on for on, off in zip(crossings[::2], crossings[1::2])][-(CHECK_CYCLES + 1):]
        steps = [b - a for a, b in zip(widths, widths[1:])]
        if (len(steps) >= 3 and max(widths) - min(widths) > 0.002 * clock.shortest
                and sum(map(abs, steps)) > 2 * abs(sum(steps))):
            return True
    return False


def switch_channel(name, behavioral):
    branch = f"bsw_{name}" if behavioral else name
    return f"@{branch.lower()}[i]"


def winding_current(name, winding):
    sensor = {"s": "secondary", "s1": "upper", "s2": "lower"}.get(winding, winding)
    return f"i(V{sensor}_{name})"


def _source_current(name, deck):
    """The vector of a current source's current (a to b), in the form the deck wrote the source."""
    def has(line):
        return re.search(rf"(?m)^{line}{re.escape(name)} ", deck.text)
    if has("Vmeasure_"):
        return f"i(Vmeasure_{name})"
    if has("Rsh_"):       # a PV source: all of its current leaves through the series resistance
        return f"@rs_{name.lower()}[i]" if has("Rs_") else f"i(Vpv_{name})"
    if has("Vset_"):      # an electronic load (vmin)
        return f"@b{name.lower()}[i]"
    return f"@{name.lower()}[current]"


def _instrument(layout, deck, aliases=None, *, extra_vectors=None, rebuild=None):
    """Probe actual branches before linearize without changing the circuit.

    ``rebuild`` (closed loop): make_deck with a capture.  A sampled controller schedules its
    breakpoints by the number of saved vectors, so there the probes go in while the deck is written.
    """
    vectors = {}
    saved = []
    aliases = aliases or {}

    def voltage(eid, pins):
        nodes = [deck.pin_nodes[f"{aliases.get(eid, eid)}.{pin}"] for pin in pins]
        return " - ".join("0" if n == "0" else f"v({n})" for n in nodes)

    def device(key, expression):
        vectors[key] = expression
        saved.append(expression)

    for e in layout.elements:
        if e.kind == "port":
            continue
        name = deck.element_names[aliases.get(e.id, e.id)]
        if e.kind in {"nmos", "pmos"}:
            vectors[f"gate:{e.id}"] = f"v(ctl_{name})"
            behavioral = bool(re.search(rf"(?im)^Bsw_{re.escape(name)} ", deck.text))
            device(f"current:{e.id}", switch_channel(name, behavioral))
            if e.opts.get("diode", True) is not False:
                device(f"body:{e.id}", f"@dbody_{name.lower()}[id]")
        elif e.kind == "D":
            device(f"current:{e.id}", f"@{name.lower()}[id]")
        elif e.kind == "C":
            vectors[f"voltage:{e.id}"] = voltage(e.id, ("a", "b"))
            device(f"current:{e.id}", f"@{name.lower()}[i]")
        elif e.kind == "L":
            vectors[f"current:{e.id}"] = f"i({name})"
        elif e.kind == "transformer":
            # These are the same terminal-current sensors used by SPICE probes.
            for part, *_ in windings(e):
                vectors[f"current:{e.id}:{part}"] = winding_current(name, part)
            cfg = layout.extra["simulation"]["components"][e.id]
            if number(cfg.get("magnetizing_inductance", 0), e.id):
                vectors[f"magnetizing:{e.id}"] = f"i(Lmag_{name})"
        elif e.kind == "I":
            vectors[f"current:{e.id}"] = expression = _source_current(name, deck)
            saved += [expression] if expression.startswith("@") else []
        elif e.kind == "V":
            # The drawing's a->b direction is opposite the SPICE source branch.
            vectors[f"current:{e.id}"] = f"-i({name})"
        elif e.kind == "R":
            resistance = number(layout.extra["simulation"]["components"][e.id]["value"], e.id)
            vectors[f"current:{e.id}"] = f"({voltage(e.id, ('a', 'b'))})/{resistance:.15g}"
    if extra_vectors:
        if vectors.keys() & extra_vectors.keys():
            raise AutoModeError("额外探针名称与器件探针重复。")
        vectors.update(extra_vectors)
    if rebuild is not None:
        needed = sorted({v for expression in vectors.values()
                         for v in re.findall(r"@\w+\[\w+\]|\b[iv]\([^()]+\)", expression)})
        return rebuild(lambda *_: (needed, trace_commands(vectors))), list(vectors)
    text = deck.text.replace(".control\n", ".save all " + " ".join(saved) + "\n.control\n")
    text = text.replace("\nlinearize\n", "\n" + "\n".join(trace_commands(vectors)) + "\nlinearize\n")
    return replace(deck, text=text), list(vectors)


def trace_commands(vectors):
    # Round-trip double precision preserves adjacent adaptive times at an edge.
    # The ordinary probe export sets its own precision after linearize.
    commands = ["set wr_singlescale", "set wr_vecnames", "set numdgt=17"]
    commands += [f"let cd_mode_{i} = 0*time + ({expr})" for i, expr in enumerate(vectors.values())]
    commands.append("wrdata device_states.dat " + " ".join(f"cd_mode_{i}" for i in range(len(vectors))))
    return commands


def trace_rows(path, columns):
    """Rows of a device-probe file in time order.

    ngspice writes two points at one time at a breakpoint (a source corner, the start of a
    continued record part), the second after the jump; a continued run's local times shifted by
    its start can also round onto one absolute time.  A zero-length step carries no energy and no
    time, so the later point stands for that instant (``duplicate_times`` counts them); time going
    backwards is still refused."""
    pending = None
    with path.open(encoding="ascii") as stream:
        header = next(stream, "").split()
        if len(header) != len(columns) + 1:
            raise AutoModeError("模态探针数据列数无效。")
        for line in stream:
            try:
                row = [float(v) for v in line.split()]
            except ValueError:
                raise AutoModeError("模态探针包含无效数值。") from None
            if len(row) != len(header) or not all(map(math.isfinite, row)):
                raise AutoModeError("模态探针数值无效。")
            if pending is not None:
                if row[0] < pending[0]:
                    raise AutoModeError("模态探针时间倒退。")
                if row[0] == pending[0]:
                    duplicate_times[path.name] = duplicate_times.get(path.name, 0) + 1
                    pending = row
                    continue
                yield pending
            pending = row
    if pending is not None:
        yield pending


duplicate_times: dict[str, int] = {}   # device-probe file name -> points dropped at a repeated time


def _read_trace(path, columns, stop, period, *, on_sample=None):
    rows = deque()
    cutoff = stop - (CHECK_CYCLES + 3) * period
    for row in trace_rows(path, columns):
        if on_sample is not None:
            on_sample(row)
        rows.append(row)
        if row[0] < cutoff and len(rows) > 1:
            rows.popleft()
        if len(rows) > 1_000_000:
            raise AutoModeError("模态分析窗口超过一百万个积分点，请检查仿真设置。")
    if len(rows) < 2 or rows[0][0] > cutoff + period or not math.isclose(rows[-1][0], stop, rel_tol=1e-9, abs_tol=1e-15):
        raise AutoModeError("模态探针未覆盖分析窗口。")
    values = list(zip(*rows))
    return values[0], dict(zip(columns, values[1:]))


def _value(times, values, time):
    index = bisect_left(times, time)
    if index == 0:
        return values[0]
    if index == len(times):
        return values[-1]
    ratio = (time - times[index - 1]) / (times[index] - times[index - 1])
    return values[index - 1] + ratio * (values[index] - values[index - 1])


def _average(times, values, begin, end):
    """Mean over an interval, from the solver's own points."""
    inside = range(bisect_right(times, begin), bisect_left(times, end))
    points = [(begin, _value(times, values, begin)), *((times[i], values[i]) for i in inside),
              (end, _value(times, values, end))]
    return sum((tb - ta) * (a + b) / 2 for (ta, a), (tb, b) in zip(points, points[1:])) / (end - begin)


def _crossings(times, values, threshold):
    result = []
    for i in range(1, len(times)):
        a, b = values[i - 1], values[i]
        if (a > threshold) != (b > threshold):
            result.append(times[i - 1] + (threshold - a) / (b - a) * (times[i] - times[i - 1]))
    return result


def _cycles(layout, times, data, period, clock=None):
    """The turn-on instants of the last eight periods; the switching must go on to the end of the record."""
    if clock is not None and clock.loop:
        edges = _loop_cycles(times, data, clock)
    else:
        edges = _driven_cycles(layout, times, data, period, clock)
    _goes_on(times, data, edges)
    return edges


def _goes_on(times, data, edges):
    """Refuse a record whose gates stop repeating after the last whole period.

    The periods are found from turn-on edges, so a converter that a protection (or its enable, or a skipped
    cycle) has just stopped still shows eight good periods, all from before the stop.  What follows the last
    edge has to be the last period again as far as the record goes, for every gate; the end of a record may
    fall anywhere in a period.  A difference counts from the tolerance the state boundaries have."""
    begin, last, end = edges[-2], edges[-1], times[-1]
    period = last - begin
    for key in data:
        if not key.startswith("gate:"):
            continue
        first = bisect_left(times, begin)
        near = slice(max(first - 1, 0), None)
        crossings = _crossings(times[near], data[key][near], 0.5)
        cuts = {last, end} | {t for t in crossings if last < t < end}
        for t in (t for t in crossings if begin <= t < last):
            cuts.update(t + n * period for n in range(1, math.ceil((end - last) / period) + 1)
                        if last < t + n * period < end)
        since = None
        cuts = sorted(cuts)
        for a, b in zip(cuts, cuts[1:]):
            middle = (a + b) / 2
            on = _value(times, data[key], middle) > 0.5
            before = _value(times, data[key], begin + (middle - begin) % period) > 0.5
            if on == before:
                since = None
                continue
            since = a if since is None else since
            if b - since > EDGE_TOLERANCE * period:
                raise AutoModeError(
                    f"仿真末尾 {key.removeprefix('gate:')} 没有照前面的周期继续动作：{since:.6g} s 起该"
                    + ("导通时没有导通" if before else "关断时没有关断")
                    + f"，到仿真结束还有 {(end - since) / period:.2g} 个周期。可能是保护动作、使能关断、跳周期，"
                      "或者工况刚变。模态图取末尾的稳态周期，再往前的周期不能代表现在的状态："
                      "请去掉触发的条件，或把仿真停在它发生之前，再重新识别。")


def _driven_cycles(layout, times, data, period, clock):
    reference = clock.switches[0] if clock else next(e.id for e in layout.elements if e.kind in {"nmos", "pmos"})
    gate = data[f"gate:{reference}"]
    edges, brackets = [], []
    for ta, tb, a, b in zip(times, times[1:], gate, gate[1:]):
        if a <= 0.5 < b:
            edges.append(ta + (0.5 - a) / (b - a) * (tb - ta))
            brackets.append((ta, tb))
    if len(edges) < CHECK_CYCLES + 1:
        raise AutoModeError("缺少八个完整 PWM 周期，请延长仿真时间。")
    edges = edges[-(CHECK_CYCLES + 1):]
    brackets = brackets[-(CHECK_CYCLES + 1):]
    # Adaptive points may straddle an entire PWM ramp. Its crossing cannot
    # be timed more accurately than that bracket; do not invent extra samples.
    margin = period * PERIOD_MATCH_RTOL
    if any(period + margin < b[0] - a[1] or period - margin > b[1] - a[0]
           for a, b in zip(brackets, brackets[1:])):
        raise AutoModeError("末尾 PWM 周期不一致，请检查驱动设置。")
    return edges


def _loop_cycles(times, data, clock):
    """The last eight periods of a closed loop, from the first clocked switch that still switches.

    The loop moves its edges a little from cycle to cycle (a triangle carrier meets a moving command, a
    variable-frequency drive changes its period), so the period is checked to the tolerance the state
    boundaries have, not to the solver's."""
    counts = {}
    for switch in clock.switches:
        gate = data[f"gate:{switch}"]
        edges = [ta + (0.5 - a) / (b - a) * (tb - ta)
                 for ta, tb, a, b in zip(times, times[1:], gate, gate[1:]) if a <= 0.5 < b]
        counts[switch] = len(edges)
        if len(edges) < CHECK_CYCLES + 1:
            continue
        edges = edges[-(CHECK_CYCLES + 1):]
        period = (edges[-1] - edges[0]) / CHECK_CYCLES
        if any(abs(b - a - period) > EDGE_TOLERANCE * period for a, b in zip(edges, edges[1:])):
            raise AutoModeError(f"末尾八个周期里 {switch} 的开通间隔不一致（{min(b - a for a, b in zip(edges, edges[1:])):.4g}～"
                                f"{max(b - a for a, b in zip(edges, edges[1:])):.4g} s），环路还没稳定或在跳周期，"
                                "请延长仿真或先检查环路。")
        if not clock.shortest * (1 - EDGE_TOLERANCE) <= period <= clock.longest * (1 + EDGE_TOLERANCE):
            raise AutoModeError(f"{switch} 实测开关周期 {period:.4g} s 与设定的 {clock.shortest:.4g} s 不符，"
                                "环路在跳周期或次谐波振荡，没有可画的固定周期。")
        return edges
    raise AutoModeError("仿真末尾没有开关连续动作八个周期（" + "、".join(f"{k} 开通 {n} 次" for k, n in counts.items())
                        + "）：控制器可能被使能、保护或轻载跳周期关断，请换一个稳态工况或延长仿真。")


def _steady(layout, times, data, edges, shift=0, creep=0.0):
    channels = [f"current:{ref}" for ref in current_refs(layout)]
    channels += [f"voltage:{e.id}" for e in layout.elements if e.kind == "C"]
    channels += [key for key in data if key.startswith("magnetizing:")]
    rows = [_steady_channel(times, data[key], edges, key, shift) for key in channels]
    for row in rows if creep else []:
        if row["channel"].startswith("voltage:"):
            row["tolerance"] = max(row["tolerance"], creep * max(map(abs, data[row["channel"]][-PHASE_SAMPLES:])))
            row["ok"] = row["drift"] <= row["tolerance"]
    return rows


def _steady_channel(times, values, edges, name, shift=0):
    """Phase-matched drift over the last cycles.  ``shift``: samples an edge may move by, for a closed loop
    (0.05 % of a period on the falling edge of a snubber capacitor reads as 10 V of drift)."""
    cycles = [[_value(times, values, a + (b - a) * (k + 0.5) / PHASE_SAMPLES)
               for k in range(PHASE_SAMPLES)] for a, b in zip(edges, edges[1:])]
    last = cycles[-1]
    ripple = max(last) - min(last)
    near = [last[max(k - shift, 0):k + shift + 1] for k in range(PHASE_SAMPLES)]
    drift = max(max(min(values_near) - x, x - max(values_near), 0.0)
                for cycle in cycles[:-1] for x, values_near in zip(cycle, near))
    tolerance = max(RIPPLE_DRIFT * ripple, RELATIVE_FLOOR * max(map(abs, last)), ABSOLUTE_FLOOR)
    return {"channel": name, "drift": drift, "ripple": ripple, "tolerance": tolerance,
            "ok": drift <= tolerance}


def _segments(layout, times, data, begin, end, thresholds, distinguish):
    cuts = {begin, end}
    for key, values in data.items():
        levels = []
        if key.startswith("gate:"):
            levels = [0.5]
        elif key in thresholds:
            levels = [thresholds[key]]
            if key.removeprefix("current:") in distinguish:
                levels.append(-thresholds[key])
        for level in levels:
            cuts.update(t for t in _crossings(times, values, level) if begin < t < end)
    cuts = sorted(cuts)
    segments = []
    for a, b in zip(cuts, cuts[1:]):
        middle = (a + b) / 2
        sample = {key: _value(times, values, middle) for key, values in data.items()}
        on = []
        for e in layout.elements:
            if e.kind in {"nmos", "pmos"}:
                if sample[f"gate:{e.id}"] > 0.5:
                    on.append(e.id)
                elif sample.get(f"body:{e.id}", 0) > thresholds.get(f"body:{e.id}", math.inf):
                    on.append(e.id + ":diode")
            elif e.kind == "D" and sample[f"current:{e.id}"] > thresholds[f"current:{e.id}"]:
                on.append(e.id)
        signs = {eid: (1 if sample[f"current:{eid}"] > thresholds[f"current:{eid}"] else
                       -1 if sample[f"current:{eid}"] < -thresholds[f"current:{eid}"] else 0)
                 for eid in distinguish}
        if segments and segments[-1]["on"] == on and segments[-1]["signs"] == signs:
            segments[-1]["end"] = b
        else:
            segments.append({"begin": a, "end": b, "on": on, "signs": signs})
    return segments


def _device_states(cycle, short):
    """The intervals of a cycle by what conducts alone, without the short ones."""
    out = []
    for s in cycle:
        if out and out[-1]["on"] == s["on"]:
            out[-1]["end"] = s["end"]
        else:
            out.append({"on": s["on"], "begin": s["begin"], "end": s["end"]})
    kept = []
    for s in out:
        s["held"] = s["end"] - s["begin"]      # the time in this state, without the short ones it is joined across
        if s["held"] < short:
            continue
        if kept and kept[-1]["on"] == s["on"]:
            kept[-1]["end"] = s["end"]
            kept[-1]["held"] += s["held"]
        else:
            kept.append(s)
    return kept


def _orient(layout, report, loops, currents):
    """Orient using measured device/inductor current, then passive branch flow."""
    def net(member, i):
        return report.nets[f"{member.el}.{member.pins[i]}"]
    result = []
    for loop in loops:
        groups = [[_member(layout, ref) for ref in branch.split("|")] for branch in loop]
        sequence = _net_sequence(groups, net)
        evidence = []
        for i, group in enumerate(groups):
            for member in group:
                kind = layout.element(member.el).kind
                rank = 3 if kind in {"nmos", "pmos", "D"} else 2 if kind in {"L", "transformer"} else 1
                current = currents.get(member.ref, 0)
                if abs(current) > 1e-9:
                    evidence.append((rank, abs(current), current * (1 if sequence[i] == net(member, 0) else -1)))
        flip = evidence and max(evidence)[2] < 0
        result.append(list(reversed(loop)) if flip else list(loop))
    return result


def _opposing_magnetic_currents(layout, report, loops, currents, thresholds):
    """A grouped parallel path cannot represent opposing winding currents."""
    net = lambda m, i: report.nets[f"{m.el}.{m.pins[i]}"]
    opposite = set()
    for loop in loops:
        groups = [[_member(layout, ref) for ref in branch.split("|")] for branch in loop]
        sequence = _net_sequence(groups, net)
        for i, group in enumerate(groups):
            for member in group:
                if layout.element(member.el).kind not in {"L", "transformer"}:
                    continue
                current = currents.get(member.ref, 0) * (1 if sequence[i] == net(member, 0) else -1)
                if current < -thresholds[f"current:{member.ref}"]:
                    opposite.add(member.ref)
    return sorted(opposite)


def _drifting(steady):
    """The channels furthest from steady, with what they moved by and may move by."""
    kinds = {"current": ("的电流", "A"), "voltage": ("的电压", "V"), "magnetizing": ("的励磁电流", "A")}
    worst = sorted((c for c in steady if not c["ok"]), key=lambda c: -c["drift"] / c["tolerance"])
    told = []
    for c in worst[:3]:
        kind, _, ref = c["channel"].partition(":")
        text, unit = kinds[kind]
        told.append(f"{ref} {text} {c['drift']:.3g} {unit}（允许 {c['tolerance']:.3g} {unit}）")
    more = f"等 {len(worst)} 项" if len(worst) > 3 else ""
    return "八个周期里的漂移：" + "、".join(told) + more + "。"


def _chatter(times, data, thresholds, begin, end):
    """Currents that jump back and forth from one computed point to the next: trapezoidal integration ringing
    on a node with little capacitance, not a resonance of the circuit (which takes several points a swing)."""
    first, last = bisect_left(times, begin), bisect_right(times, end)
    found = []
    for key, level in thresholds.items():
        above = [value > level for value in data[key][first:last]]
        if sum(a != b != c for a, b, c in zip(above, above[1:], above[2:])) >= 2 * CHECK_CYCLES:
            found.append(key.partition(":")[2])
    return found


def _side_peaks(layout, report, peaks):
    """Reference -> the largest branch current among the parts it is wired to; a transformer separates sides."""
    parent = {}

    def root(n):
        while parent.setdefault(n, n) != n:
            n = parent[n]
        return n
    members = _edges_of(layout)
    ends = {m.ref: [report.nets[f"{m.el}.{pin}"] for pin in m.pins] for m in members}
    for m in members:
        a, b = ends[m.ref]
        if not m.part:
            parent[root(a)] = root(b)
    top = {}
    for m in members:
        side = root(ends[m.ref][0])
        top[side] = max(top.get(side, 0), peaks.get(m.ref, 0))
    return {m.ref: top[root(ends[m.ref][0])] for m in members}


def analyse(layout, report, settings, period, signature, times, data, graph=None, clock=None):
    edges = _cycles(layout, times, data, period, clock)
    if clock is not None and clock.measured:
        period = (edges[-1] - edges[0]) / CHECK_CYCLES
    loop = clock is not None and clock.loop
    steady = _steady(layout, times, data, edges, LOOP_SHIFT if loop else 0, LOOP_CREEP if loop else 0.0)
    result = {"version": 1, "note": NOTE, "signature": signature, "settings": settings,
              "transient_hash": _hash(layout.extra["simulation"]["transient"]),
              "settings_hash": _hash(settings), "period_s": period, "window": edges[-2:],
              "steady": steady, "candidates": [], "ready": False, "reason": ""}
    if not all(c["ok"] for c in steady):
        result["reason"] = ("末尾八个周期的电流或电压仍在漂移，请延长仿真或核对初始条件后重新识别。"
                            + _drifting(steady))
        return result
    start = bisect_left(times, edges[0])
    thresholds = {key: max(settings["current_floor"], settings["current_relative"] * max(map(abs, values[start:])))
                  for key, values in data.items() if key.startswith(("current:", "body:"))}
    cycles = [_segments(layout, times, data, a, b, thresholds, settings["distinguish"])
              for a, b in zip(edges, edges[1:])]
    segments = cycles[-1]
    result["thresholds"] = thresholds
    result["segments"] = segments
    result["cycles"] = cycles
    signatures = [[(s["on"], s["signs"]) for s in cycle] for cycle in cycles]
    result["short_variation"] = any(sequence != signatures[-1] for sequence in signatures[:-1])
    # Gate ramps set the resolution floor; retain every event regardless of its
    # short flag. A tiny relative margin stabilises comparisons at exactly 0.5%.
    edge = max(number(layout.extra["simulation"]["components"][ref]["rise"], ref)
               for ref in (clock.switches if clock else
                           [e.id for e in layout.elements if e.kind in {"nmos", "pmos"}]))
    short = max(settings["short_fraction"] * period, 2 * edge) + period * 1e-6
    # All short states remain visible. Compare the substantial sequence across
    # all eight cycles so threshold chatter cannot masquerade as a stable mode.
    major = [[s for s in cycle if s["end"] - s["begin"] >= short] for cycle in cycles]

    def repeats(sequences, key):
        return all([key(s) for s in cycle] == [key(s) for s in sequences[-1]] for cycle in sequences) and all(
            abs((s["begin"] - edges[i]) - (r["begin"] - edges[-2])) <= EDGE_TOLERANCE * period
            for i, cycle in enumerate(sequences) for s, r in zip(cycle, sequences[-1]))
    repeated = repeats(major, lambda s: (s["on"], s["signs"]))
    if not repeated:
        # The currents repeat (checked above), so what is left may be the sign of a winding that rings about zero:
        # the leakage of a phase-shifted bridge rings a dozen times per half cycle.  Then the devices decide.
        plain = [_device_states(cycle, short) for cycle in cycles]
        repeated = result["ringing"] = (repeats(plain, lambda s: s["on"]) and all(
            sum(s["held"] for s in cycle) >= (1 - MAIN_SPLIT) * period for cycle in plain))
    if not repeated:
        chatter = _chatter(times, data, thresholds, edges[0], edges[-1])
        result["reason"] = "末尾八个周期的状态顺序或分界时刻不一致，请延长仿真后重新识别。" if not chatter else (
            "末尾八个周期的状态顺序不一致：" + "、".join(chatter) + " 的电流在相邻计算点之间来回跳，是数值振荡，不是电路的谐振，"
            "延长仿真没有用。去掉 transient.trtol（或把它改小），或给 transient.gear_reltol 填 1m 后重新识别。")
        return result
    groups = {}
    for index, segment in enumerate(segments):
        segment["index"] = index
        key = (tuple(segment["on"]), tuple(segment["signs"].items()))
        groups.setdefault(key, []).append(segment)
    if len(groups) > MAX_CANDIDATES:
        result["reason"] = "候选模态过多，请检查阈值与振荡后重新识别。"
        return result
    old = []
    result["previous_errors"] = []
    for raw in layout.modes:
        try:
            previous = Mode.from_dict(raw)
            prior_state = states(layout, previous)
            solve(layout, previous, report, graph)
            old.append((previous, prior_state))
        except (ValueError, KeyError, TypeError) as exc:
            result["previous_errors"].append(str(exc))
    magnetic = current_refs(layout)
    # with every branch measured the loops follow the currents; else the switch states alone decide
    measured = {f"current:{m.ref}" for m in _edges_of(layout)} <= data.keys()
    peaks = {key.removeprefix("current:"): max(map(abs, values[start:]))
             for key, values in data.items() if key.startswith("current:")}
    floors = {key.removeprefix("current:"): value for key, value in thresholds.items()}
    for ref in [ref for ref in floors if ref.startswith("body:")]:
        floors[ref.removeprefix("body:") + ":diode"] = floors.pop(ref)
    largest = _side_peaks(layout, report, peaks)

    def over(spans):
        """What each branch carries over the intervals: a snubber's ringing averages out, the main path stays."""
        width = sum(b - a for a, b in spans)
        out = {}
        for key, values in data.items():
            kind, _, ref = key.partition(":")
            if kind in ("current", "body"):
                mean = sum(_average(times, values, a, b) * (b - a) for a, b in spans) / width
                if kind == "body":
                    ref, mean = ref + ":diode", mean * (1 if layout.element(ref).kind == "pmos" else -1)
                out[ref] = mean
        return out

    def propose(name, caption, on, flows, share=SIDE_LOOP_SHARE, floors=floors, split=False):
        """One mode with its loops, and what the reader has to check about it."""
        state = {ref.split(":")[0]: "diode" if ref.endswith(":diode") else "on" for ref in on}
        if measured:
            loops, open_ends = measured_loops(layout, report, state, flows, floors, largest, share, split)
        else:
            loops, open_ends = complete_loops(layout, report, state, []), []
        loops = _orient(layout, report, loops, flows)
        mode = Mode(name, caption=caption, on=list(on), loops=loops)
        mode.source = {"kind": "simulation", "signature": signature, "settings_hash": result["settings_hash"],
                       "settings": deepcopy(settings), "transient_hash": _hash(layout.extra["simulation"]["transient"])}
        lit = solve(layout, mode, report, graph)
        opposite = _opposing_magnetic_currents(layout, report, loops, flows, thresholds)
        if opposite:
            mode.arrows = []
            lit.problems.append("这些电感或绕组的电流与回路方向相反，已隐藏方向箭头，请按实测电流核对：" + "、".join(opposite))
        covered = {ref for loop in loops for branch in loop for ref in branch.split("|")}
        uncovered = [ref for ref in magnetic if ref not in covered
                     and abs(flows[ref]) > floors[ref]]
        uncovered += [ref for ref in open_ends if ref not in uncovered]
        if uncovered:
            lit.problems.append("这些支路仍有电流，模态图的闭合回路未覆盖，请核对换流区间：" + "、".join(uncovered))
        return mode, state, lit.problems
    for i, ((on, signs), intervals) in enumerate(groups.items()):
        longest = max(intervals, key=lambda s: s["end"] - s["begin"])
        middle = (longest["begin"] + longest["end"]) / 2
        currents = {key.removeprefix("current:"): _value(times, values, middle)
                    for key, values in data.items() if key.startswith("current:")}
        for e in layout.elements:
            key = f"body:{e.id}"
            if key in data:
                currents[e.id + ":diode"] = _value(times, data[key], middle) * (1 if e.kind == "pmos" else -1)
        caption = ", ".join(f"$t_{{{s['index']}}}$--$t_{{{s['index'] + 1}}}$" for s in intervals)
        mode, state, problems = propose(f"Mode {i + 1}", caption, on,
                                        over([(longest["begin"], longest["end"])]) if measured else currents)
        small = all(s["end"] - s["begin"] < short for s in intervals)
        matches = [m.name for m, prior in old if prior == state]
        directions = [m.name for m, prior in old if prior == state and m.loops and m.arrows is None
                      and _orient(layout, report, m.loops, currents) == m.loops
                      and not _opposing_magnetic_currents(layout, report, m.loops, currents, thresholds)]
        result["candidates"].append({"id": i, "mode": mode.to_dict(), "intervals": intervals,
                                     "fraction": sum(s["end"] - s["begin"] for s in intervals) / period,
                                     "signs": dict(signs), "currents": currents, "short": small,
                                     "all_off": not on, "matches": matches, "direction_matches": directions,
                                     "states": {e.id: state.get(e.id, "off") for e in layout.elements
                                                if e.kind in {"nmos", "pmos", "D"}}, "notes": problems,
                                     "uncertain": [eid for eid, value in currents.items()
                                                   if 0.3 * thresholds.get(f"current:{eid}", math.inf) <= abs(value)
                                                   <= 3 * thresholds.get(f"current:{eid}", -math.inf)]})
    if measured:
        _main_modes(layout, result, times, segments, peaks, floors, max(settings["short_fraction"] * period, 1.5 * edge),
                    over, propose)
    result["ready"] = True
    return result


def _main_modes(layout, result, times, segments, peaks, floors, short, over, propose):
    """The modes a paper shows: one per state of the switches and diodes.

    ``candidates`` keep every sign change of every winding, so the ringing of a flyback's idle interval gives
    three of them.  Here intervals of one state are one mode unless a winding really reverses (MAIN_SIGN) for a
    while (MAIN_SPLIT).  Left out, with their share told: states shorter than ``short`` in total, and states that
    exist only between two computed points, where one device's current is drawn falling while the next one's rises.
    """
    merged = {}
    for s in segments:
        flows = over([(s["begin"], s["end"])])
        signs = tuple(0 if abs(flows[ref]) <= MAIN_SIGN * peaks[ref] else 1 if flows[ref] > 0 else -1
                      for ref in s["signs"])
        merged.setdefault((tuple(s["on"]), signs), []).append(s)
    period = result["window"][1] - result["window"][0]

    def span(parts):
        return sum(s["end"] - s["begin"] for s in parts)
    for on in dict.fromkeys(on for on, _ in merged):
        same = [key for key in merged if key[0] == on]
        longest = max(same, key=lambda key: span(merged[key]))
        for key in same:
            if key != longest and span(merged[key]) < MAIN_SPLIT * period:
                merged[longest] += merged.pop(key)
    order = sorted(merged.items(), key=lambda item: max(item[1], key=lambda s: s["end"] - s["begin"])["begin"])
    coarse = {ref: max(value, MAIN_SHARE * peaks[ref]) if layout.element(ref.split(":")[0]).kind in ("L", "transformer")
              else value for ref, value in floors.items()}
    shown = []
    for (on, _), parts in order:
        parts.sort(key=lambda s: s["index"])
        length = span(parts)
        if length < short or length < MAIN_SPLIT * period and max(span([s]) for s in parts) < short:
            continue     # one short state, or a few flickers of one
        if not any(bisect_right(times, s["begin"]) < bisect_left(times, s["end"]) for s in parts):
            continue
        flows = over([(s["begin"], s["end"]) for s in parts])
        mode, state, problems = propose(f"Mode {len(shown) + 1}", "", on, flows, MAIN_SHARE, coarse, True)
        lit = {ref for loop in mode.loops for branch in loop for ref in branch.split("|")}
        faint = [f"{ref} {flows[ref]:.3g} A" for ref, value in coarse.items()
                 if floors[ref] < abs(flows.get(ref, 0)) <= value and ref not in lit]
        if faint:
            problems.append(f"这些电感或绕组还有不到峰值 {MAIN_SHARE:.0%} 的平均电流，图上按没有电流画：" + "、".join(faint))
        # the unexplained branches are named once, not a second time per device
        named = any("闭合回路未覆盖" in text for text in problems)
        shown.append({"mode": mode.to_dict(), "fraction": length / period, "segments": [s["index"] for s in parts],
                      "notes": [text for text in problems if not (named and "is on but in no loop" in text)]})
    result["main"] = shown
    result["left_out"] = max(0.0, 1 - sum(item["fraction"] for item in shown))


def _device_name(layout, name):
    """A device as the drawing prints it; its id when the label is missing or is more than a name."""
    label = (layout.element(name).label or "").strip()
    return label if re.fullmatch(r"\$[^$]+\$|[A-Za-z0-9]+", label) else name.replace("_", r"\_")


def main_captions(layout, result, language="zh"):
    """What conducts in each shown mode and for how much of the period."""
    zh = language == "zh"

    def listed(names):
        if zh:
            return "、".join(names)
        return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)
    captions = []
    for item in result["main"]:
        channels, bodies = [], []
        for ref in item["mode"]["on"]:
            name, _, part = ref.partition(":")
            (bodies if part else channels).append(_device_name(layout, name))
        said = []
        if channels:
            said.append(listed(channels) + (" 导通" if zh else " on"))
        if bodies:
            said.append(listed(bodies) + " 的体二极管导通" if zh else
                        ("body diodes of " if len(bodies) > 1 else "body diode of ") + listed(bodies) + " on")
        text = ("，" if zh else ", ").join(said) or ("开关和二极管都不导通" if zh else "no switch or diode on")
        share = 100 * item["fraction"]
        share = f"{share:.1f}" if share >= 9.95 else f"{share:.2f}"
        captions.append(f"{text}（{share}\\%）" if zh else f"{text} ({share}\\%)")
    return captions


def with_main_modes(layout, result, language="zh"):
    """The circuit with the shown modes written into its table, named and captioned (a new, unsaved table)."""
    if not result.get("ready") or not result.get("main"):
        raise AutoModeError(result.get("reason") or "本次识别没有可画的模态。")
    updated = deepcopy(layout)
    updated.modes = [{**deepcopy(item["mode"]), "caption": caption}
                     for item, caption in zip(result["main"], main_captions(layout, result, language))]
    return updated


def run(layout, out_dir=None, *, options=None, profile="ieee-single", base_dir=None, ngspice=None, timeout=120,
        should_stop=None, since=None):
    """``since`` (time.monotonic): when the call this is made for began; the table's ``timeout_s`` counts from there,
    else from here."""
    since = time.monotonic() if since is None else since
    deck, scene, settings, clock, signature = _examine(layout, options, profile, base_dir)
    period = clock.longest
    engine = executable(ngspice)
    if not engine:
        raise AutoModeError("未找到 ngspice，请安装并设置 CIRCUIT_DRAWER_NGSPICE。")
    aliases = layout.extra.get("module_authoring", {}).get("aliases")
    # a closed loop may take two runs: at the circuit's own step, and with a finer end (LOOP_STEP); the table's own
    # total wait holds for both together, while ``timeout`` is the program's default for each solver run
    ends = ends_after(deck.limits.get("timeout_s"), since)
    with tempfile.TemporaryDirectory(prefix="cd_modes_") as folder:
        own = _window_step(deck, layout.extra["simulation"]["transient"])
        fine = _refined(layout, deck, clock)
        coarse = own > LOOP_COARSE * clock.shortest * (1 + 1e-9)
        attempts = [layout] if fine is None else [fine, layout] if coarse else [layout, fine]
        tried = []       # (folder, measured deck, times, data, result or the refusal, what the solver changed)
        for n, circuit in enumerate(attempts):
            if tried and circuit is fine and not _wanders(tried[0][2], tried[0][3], clock):
                break    # the circuit itself is still moving: a finer step does not settle it
            stage = Path(folder) / f"run{n}"
            stage.mkdir()
            rebuild = (lambda capture, circuit=circuit: make_deck(circuit, profile, base_dir, capture=capture)) \
                if clock.loop else None
            try:
                measured, columns = _instrument(scene.layout, deck, aliases, rebuild=rebuild)
                before = list(measured.notes)
                _simulate(measured, engine, stage, timeout, should_stop=should_stop, auto_timeout=True, deadline=ends)
            except (SpiceCancelled, SpiceTimeout):
                raise
            except (ContinuationError, SpiceError):
                # its state cannot be picked up at a finer step, or the finer part stops: the other run decides
                if circuit is layout and not tried:
                    raise
                continue
            times, data = _read_trace(stage / "device_states.dat", columns, deck.stop, period)
            try:
                got = analyse(scene.layout, scene.report, settings, period, signature, times, data, scene.graph, clock)
            except AutoModeError as exc:
                got = exc
            tried.append((stage, measured, times, data, got, [n for n in measured.notes if n not in before]))
            if isinstance(got, dict) and got["ready"]:
                break
        # the run whose modes repeat, else one that says what still drifts, else the refusal
        stage, measured, times, data, result, changed = min(
            tried, key=lambda item: 2 if isinstance(item[4], AutoModeError) else 0 if item[4]["ready"] else 1)
        if isinstance(result, AutoModeError):
            raise result
        if not result["ready"] and clock.loop and coarse:
            result["reason"] += (f"最大步长 {own:.3g} s 是周期的 {100 * own / clock.shortest:.2g}%，闭环的比较器在这样的步长下"
                                 f"关断时刻会来回跳；把 transient.max_step 减到 {LOOP_COARSE * clock.shortest:.3g} s 以下再识别。")
        result["window_step_s"] = _window_step(measured, {"max_step": measured.max_step or own})
        result["waveform_sha256"] = hashlib.sha256((stage / "waveforms.csv").read_bytes()).hexdigest()
        if changed:
            result["solver_notes"] = changed        # what the solver had to change to get through
        if out_dir is not None:
            # Publish only after simulation, parsing and recognition all finish.
            (stage / "candidates.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            with (stage / "device_states.csv").open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["time_s", *columns])
                writer.writerows(zip(times, *(data[key] for key in columns)))
            if not (stage / "circuit.cir").exists():
                # a run in parts writes one netlist per part; this is the whole circuit it was split from
                (stage / "circuit.cir").write_text(measured.text, encoding="utf-8")
            destination = Path(out_dir).resolve()
            destination.mkdir(parents=True, exist_ok=True)
            files = ["candidates.json", "circuit.cir", "simulation.log", "waveforms.csv", "device_states.csv"]
            # Publish one complete run atomically. Independent runs use separate
            # folders, including concurrent CLI calls to the same destination.
            with tempfile.TemporaryDirectory(prefix=".modes-", dir=destination) as publishing:
                staged = Path(publishing)
                completed = destination / ("run-" + staged.name.removeprefix(".modes-"))
                for name in files:
                    shutil.copyfile(stage / name, staged / name)
                staged.rename(completed)
            result["files"] = [str(completed / name) for name in files]
    return result


def apply(layout, result, selection, *, replace_modes=False, profile="ieee-single", base_dir=None,
          bind_waveform=False, wave_store=None):
    """Validate a whole selection before returning the new, unsaved table."""
    if not result.get("ready"):
        raise AutoModeError("本次识别没有可采用的候选。")
    _, scene, _, _, signature = _prepare(layout, result["settings"], profile, base_dir)
    if (signature != result["signature"] or result.get("transient_hash", _hash(layout.extra["simulation"]["transient"]))
            != _hash(layout.extra["simulation"]["transient"])):
        raise AutoModeError("电路或仿真参数已改变，请重新识别后再写入。")
    if not isinstance(selection, list) or not selection:
        raise AutoModeError("请至少选择一个候选模态。")
    by_id = {c["id"]: c for c in result["candidates"]}
    modes = [] if replace_modes else deepcopy(layout.modes)
    names = {m["name"] for m in modes}
    selected = {}
    for item in selection:
        if not isinstance(item, dict) or set(item) - {"id", "name", "caption"}:
            raise AutoModeError("候选选择包含无效字段。")
        index = item.get("id")
        if type(index) is not int or index not in by_id or index in selected:
            raise AutoModeError("候选编号无效或重复。")
        candidate = deepcopy(by_id[index]["mode"])
        name = item.get("name", candidate["name"])
        caption = item.get("caption", candidate.get("caption", ""))
        if not isinstance(name, str) or not name.strip() or len(name) > 120 or not isinstance(caption, str) or len(caption) > 2000:
            raise AutoModeError("模态名称须为 1–120 字，标题最多 2000 字。")
        name = name.strip()
        if name in names:
            raise AutoModeError("模态名称重复，请改名后采用：" + name)
        names.add(name)
        selected[index] = name
        candidate.update(name=name, caption=caption)
        solve(scene.layout, Mode.from_dict(candidate), scene.report, scene.graph)
        modes.append(candidate)
    bound = layout.extra.get("waveform", {}).get("intervals", [])
    if replace_modes and any(bound) and not bind_waveform:
        raise AutoModeError("已有波形引用了将被替换的模态，请使用追加或先调整波形绑定。")
    updated = deepcopy(layout)
    updated.modes = modes
    if bind_waveform:
        from .waveforms import MAX_BOUNDARIES, validate_settings
        files = [Path(p) for p in result.get("files", []) if Path(p).name == "waveforms.csv"]
        if wave_store is None or len(files) != 1:
            raise AutoModeError("本次候选没有可用的波形文件，请重新运行仿真并识别。")
        raw = wave_store._bytes(files[0])
        if hashlib.sha256(raw).hexdigest() != result.get("waveform_sha256"):
            raise AutoModeError("本次识别的波形文件已改变，请重新运行仿真并识别。")
        segments = result["segments"]
        marks = [segments[0]["begin"], *(s["end"] for s in segments)]
        if len(marks) > MAX_BOUNDARIES:
            raise AutoModeError("本周期的分界过多，不能自动绑定；请核对阈值与振荡后重新识别。")
        owners = {s["index"]: c["id"] for c in result["candidates"] for s in c["intervals"]}
        # Explicit replacement starts fresh; old labels/notes refer to old samples.
        updated.extra.pop("waveform", None)
        cfg = wave_store.import_csv(updated, {"text": raw.decode("utf-8-sig"), "filename": "auto-modes.csv"}, profile)["config"]
        cfg.update(window=list(result["window"]), boundaries=marks,
                   intervals=[selected.get(owners[s["index"]]) for s in segments],
                   mode_source=deepcopy(next(m["source"] for m in modes if m["name"] in selected.values())))
        validate_settings(updated, cfg, wave_store.read(cfg))
        updated.extra["waveform"] = cfg
    return updated
