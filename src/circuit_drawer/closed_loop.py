"""Closed-loop control: PWM/VCO simulation and sampled SPS export.

The circuit table's ``closed_loop`` section links the two tables::

    "closed_loop": {
      "control": "buck_vmode.control.json",          # path (relative to the
                                                     # circuit file) or the table
      "inputs":  {"ref":   {"value": 1.65, "ramp": 5e-4},
                  "plant": {"probe": "v_out"}},
      "outputs": {"pwm":   {"switches": ["S1"]}}
    }

``inputs`` names every input of the controller (``codegen.plan``): a fixed
reference (``value``, optionally ramped from 0 over ``ramp`` seconds) or a
measured signal, by the name of a ``simulation.probes`` channel.  A ramp counts from t = 0; with
``"ramp_from": "enable"`` it counts from the moment the outputs it serves are enabled, and starts
again from 0 each time they are (after a precharge, an input loss, a retry): for a reference whose
every path ends at outputs with an EN input.  ``outputs``
maps a controller output, read as a duty cycle 0..1, onto PWM switches.
Unpaired switches keep their frequency, edge times and start delay from
``simulation.components``. Each complementary pair shares the upper switch's
frequency and delay, with the longer rise/fall times of the pair. Fixed
open-loop duty values are replaced by the controller output.
With ``modulation: vco``, the command instead denotes Hz, clamped to explicit
frequency bounds and integrated into a shared phase for the switch group.

The default controller uses the control table's structure and transfer functions
as a continuous-time model: each transfer function becomes a cascade
of first and second order sections, integrated on 1 F capacitors by
behavioural current sources, with states scaled by the section's frequency.
Output limits (``code.blocks.<id>.min / max``) clamp the output; while it is
clamped, back-calculation pulls the last integrator back so it does not wind up.
An optional control-table ``digital`` section selects the shared discrete plan,
sampled at code.fs with ADC/PWM quantization, delay and finite-word states.
The ngspice control script updates held sources while preserving circuit state.

An optional ``protection`` section is an over-current (or over-voltage) trip
with a latch, as a gate-driver fault input works::

    "protection": {"sense": ["i_1", "i_2", "i_3"],   # probes, summed (combine "any": the largest)
                   "trip": 10.35, "filter": 1e-3,     # trip when the filtered sum > trip
                   "reset": {"press": [7.6], "width": 1e-3},   # operator's reset button
                   "outputs": ["gi1", "gi2", "gi3"]}  # default: every output

Several protections are a list, each with a ``name`` (its signals are then
``protection.<name>.state`` ...; ``protection.state`` still names the first)::

    "protection": [
      {"name": "oc", "sense": "i_o", "trip": 2.5, "filter": 1e-3,
       "reset": {"auto_retry_delay": 0.1}, "restart_ramp": 0.05},  # hiccup: retries 100 ms after a trip
      {"name": "pk", "mode": "cycle_by_cycle", "sense": "i_Q", "trip": 10}]

``reset.auto_retry_delay`` (s) is the fault timer of a hiccup controller: the
latch clears itself that long after it tripped (``protection.timer`` counts),
and trips again at once if the fault is still there.  ``mode: cycle_by_cycle``
is a peak-current limit with no latch: once the sensed value passes ``trip``
the switch stays off for the rest of that switching period and the next
period starts it again (``blanking``, s, default 2 % of the period, is the
leading-edge blanking at the start of each period); single-switch PWM outputs
with the switching model only.

When tripped, the listed outputs switch every switch of their legs off (an
averaged leg disconnects its midpoint and only its body diodes conduct) and
every controller integrator is pulled to zero, so the converter restarts from
rest after a reset; with ``restart_ramp`` (s) every fixed reference input (or the
ones listed in ``restart_inputs``) rises
again from 0 over that time after the reset (a soft restart; the first start
is unchanged); a fixed input that only scales (a sharing ratio, a gain) keeps
its value, so the loop gain does not ramp with the setpoints.  ``restart_inputs`` may also name a
rate limiter (``ratelimit``) the reference comes through: the trip sends it back to its initial
value and it climbs again at its own rate.  The state stays latched until a reset press.  The trip
state, the reset button and the filtered measurement are controller signals
``protection.state``, ``protection.reset`` and ``protection.sense``; a
``{"kind": "control", "signal": ...}`` probe records them.  ngspice only.

An optional ``selector`` section is an operator's selection button (a ratio or
setpoint switch on the front panel)::

    "selector": {"press": [5.2, [10.4, 0]], "width": 1e-3, "initial": 0}
    "inputs":   {"k1": {"values": [0.5, 0.1667]}, ...}

A press given as a time moves the selector to its next position (after the last
it goes back to the first); a press given as [time, position] is the key of that
position (a keypad).  The keypad sends the code of the chosen position while a
key is held and the controller latches it.  A fixed input given as ``values``
(one per position) follows the selector while the circuit keeps running.  The selector position (0, 1, ...;
the SEL monitor point) and the button are controller signals
``selector.state`` and ``selector.button``.  ngspice only.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .sps import DEFAULT_SAMPLES, FIELDS as SPS_FIELDS, Timing as SpsTiming

KEYS = ("control", "inputs", "outputs", "protection", "selector", "note")
PROTECTION_KEYS = ("name", "mode", "sense", "combine", "trip", "filter", "reset", "outputs", "restart_ramp", "restart_inputs",
                   "blanking", "note", "sense_labels")
RESET_KEYS = ("press", "width", "auto_retry_delay")
PROTECTION_SIGNALS = ("protection.state", "protection.reset", "protection.sense")
PROTECTION_MODES = ("latch", "cycle_by_cycle")
SENSE_COMBINE = ("sum", "any")      # several channels of one protection: added up, or the largest compared
MAX_PROTECTIONS = 4
PROTECTION_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,7}$")
CBC_BLANKING = 0.02       # of the switching period: leading-edge blanking of a cycle-by-cycle limit
RETRY_DISCHARGE = 1e7     # 1/s: a hiccup timer empties within a microsecond once its latch clears
CBC_RAIL = 0.5            # a cycle-by-cycle latch settles this far outside 0..1, where the gate reads it flat
CBC_BAND = 0.01           # of the trip: a cycle-by-cycle compare turns fully on within this much of it
CBC_HOLD = 20             # 1/latch unit: its self-hold is off at the clear rail (exp(-20)), on past zero
SELECTOR_KEYS = ("press", "width", "initial", "note")
SELECTOR_SIGNALS = ("selector.state", "selector.button", "selector.code")
LATCH_TAU = 1e-6          # s: the latch settles within a few microseconds
SMALL_STATE = 1e-6        # F: the capacitor of a measured quantity's filter under a tight trtol (measured_filter)
# A state that holds itself (a latch, a hysteresis comparator, a timer, a protection latch) settles
# towards "set, or already above one half".  With that self-hold at LATCH_TAU on a step several times
# longer one implicit step has two solutions, "not set" and "held at 1", and Newton can take the
# second with no set input at all (12-07 supercap trial run: the input fault latch set at 1.73 ms on
# a 5 us step while the input current was 1.79 A of a 2.89 A trip, and the bus fell to 4.8 V).  With
# the self-hold no faster than LOGIC_STEPS of the run's largest step (logic_tau), a step from 0
# reaches at most one third and the held solution needs a set input.  A latch's set and reset are
# inputs and still move it at LATCH_TAU: a set pulse of a few microseconds latches on any step.  A
# hysteresis comparator or timer settles as a whole with logic_tau (its threshold input chatters
# when it regulates: moved fast and held slowly, its state stopped half way, 12-07 peak shave), so it
# passes an excursion of about 0.7 logic_tau.  A rerun at half the step keeps the original run's
# logic_tau (logic_step).  Up to a largest step of LATCH_TAU / LOGIC_STEPS the deck is unchanged.
LOGIC_STEPS = 2
HOLD_RATE = 1e4           # 1/s: integrators pulled to zero while tripped (100 us)
DEFAULT_FILTER = 1e-3     # s: the trip measurement filter
DEFAULT_PRESS = 1e-3      # s: how long the reset button is held
INPUT_KEYS = ("probe", "value", "values", "ramp", "ramp_from", "filter")
RAMP_FROM = ("start", "enable")      # what a fixed input's ramp counts from: t = 0, or its outputs' enable
ENABLED_MODULATIONS = ("pwm", "peak_current", "hysteresis", "phase_shift", "vco")    # outputs that take an EN
LATCHED_MODULATIONS = ENABLED_MODULATIONS                                            # ... and a latching protection
MODULATIONS = ("pwm", "vco", "sps", "gate", "peak_current", "hysteresis", "phase_shift")
VCO_FIELDS = ("frequency_min", "frequency_max")  # Hz, explicit positive ordered limits
PEAK_FIELDS = ("sense", "slope", "max_duty", "blanking", "sense_labels")   # peak current mode (peak_lines)
HYST_FIELDS = ("sense", "band", "sense_labels")      # hysteresis current control (hysteresis_lines)
HYST_SHARP = 40          # 1/band: the comparator's input step, 0.03 band wide
HYST_STATE_SHARP = 4     # the threshold's step with the state q (positive feedback)
HYST_GATE_SHARP = 6      # the gate's step with q: under 1 % below 0.1, over 99 % above 0.9 (q's rails -0.5, 1.5)
PEAK_MAX_DUTY = 0.9       # a peak-current-mode switch is cut at this duty if its current never reaches the command
PEAK_BAND = 0.01          # of the current command's upper limit: the peak compare turns fully on within this much
PS_MIN_SHARP = 5          # a phase-shift gate is never a flatter step of its sine than this (phase_shift_lines)
OUTPUT_KEYS = ("switches", "complement", "dead_time", "model", "modulation", *VCO_FIELDS, *SPS_FIELDS, *PEAK_FIELDS,
               "band")
MODELS = ("switching", "average")
ROOT_ABS = 1e-6            # rad/s: a root this small is s = 0
DEFAULT_W = 2 * math.pi * 1e3
# A comparator edge as long as the switch's own rise/fall time: tanh crosses
# 10-90 % over about 2.2 / SHARPNESS of the carrier's 0..1 swing.
EDGE_SPAN = 2.2
MIN_PULSE_EDGES = 5        # a bridge leg's shortest on-time, in switch edge times
DELAY_MATCH_ULPS = 8       # equivalent SI spellings can round a few float steps apart
# ngspice's PULSE misreads a zero plateau when rise + fall fill the whole
# period (it holds the top for half a period instead: ngspice 42 takes a pulse
# width of 0 as "not given", the whole run), so the sawtooth and the triangle
# carrier get a plateau of at least this fraction of the period, and at least one
# switch edge (carrier_top): its two corners are two solver breakpoints.
PLATEAU = 1e-6
CONTINUOUS_NOTE = "控制器按连续时间模型仿真：不含采样、计算延迟和定点舍入"
C_NOTE = ("C 代码方块按 code.fs 逐拍执行：t = k·Ts（k ≥ 1）读取同刻输入、计算并立即输出，"
          "next_ 状态在本拍末提交一次；第一拍之前控制输出为 0，直接门极组全关断。")
GATE_THRESHOLD = 0.5       # a direct gate command above this turns the switch group on
# a direct gate command's step at GATE_THRESHOLD is a tanh this steep (a 0.04 wide crossing of the 0..1
# command, as DEAD_INPUT_SHARP), not a jump: a jump while the command crosses mid-run stopped the
# generic-block totem-pole slow leg (12-11, level_gate_lines)
LEVEL_GATE_SHARP = 50


class ClosedLoopError(ValueError):
    pass


class ProtectionMismatch(ClosedLoopError):
    code = "protection-diagram-mismatch"

    def __init__(self, problems):
        self.problems = problems
        shown = problems[:8]
        if len(problems) > len(shown):
            shown.append(f"……另有 {len(problems) - len(shown)} 处")
        super().__init__(f"{self.code}：控制图上的保护与仿真执行的 closed_loop.protection 对不上："
                         + "；".join(shown))


@dataclass
class Loop:
    name: str
    plan: Any                                   # codegen.Plan
    tf: dict[str, Any]                          # block -> continuous Zpk
    inputs: dict[str, dict]                     # control input -> settings
    outputs: dict[str, dict]                    # control output -> switches, complement, dead_time
    warnings: list[str] = field(default_factory=list)
    digital: Any = None                         # control.digital.Digital
    protection: dict | None = None              # checked ``protection`` section: {items, restart, restart_inputs}
    selector: dict | None = None                # checked ``selector`` section
    enables: dict[str, str] = field(default_factory=dict)   # output -> the signal its EN reads

    def latches(self) -> list[dict]:
        """The protections that latch (operator reset or hiccup retry)."""
        return [p for p in (self.protection or {}).get("items", []) if p["mode"] == "latch"]

    def cycle_limits(self, output: str | None = None) -> list[dict]:
        """The cycle-by-cycle limits (on ``output``, or all)."""
        return [p for p in (self.protection or {}).get("items", [])
                if p["mode"] == "cycle_by_cycle" and (output is None or output in p["outputs"])]

    def protects(self, output: str) -> bool:
        """Whether a latching protection switches this output off."""
        return any(output in p["outputs"] for p in self.latches())

    def protection_probes(self) -> set[str]:
        """Every probe a protection reads."""
        return {name for p in (self.protection or {}).get("items", []) for name in p["sense"]}

    def signals(self) -> dict[str, str]:
        """Controller signal -> SPICE node, for ``control`` probes."""
        out = {bid: node(bid) for bid in self.plan.inputs}
        for st in self.plan.steps:
            for sig in (st.data["outs"] if st.kind == "fn" else [st.id]):
                out[sig] = node(sig)
        if self.protection:
            items = self.protection["items"]
            for p in items:
                out.update({sig: node(sig) for sig in protection_signals(p)})
            if not self.protection["single"]:
                # protection.state / .reset / .sense keep naming the first one
                first = items[0]["signal"]
                out.update({f"protection.{part}": node(f"{first}.{part}")
                            for part in ("state", "reset", "sense", "timer")
                            if f"{first}.{part}" in out})
        if self.selector:
            out.update({sig: node(sig) for sig in SELECTOR_SIGNALS})
        return out

    @property
    def averaged(self) -> dict[str, tuple[str, str]]:
        """Upper switch -> (lower switch, control output) of each averaged leg."""
        return {u: (lo, out) for out, cfg in self.outputs.items() if cfg["model"] == "average"
                for u, lo in zip(cfg["switches"], cfg["complement"])}

    @property
    def driven(self) -> dict[str, str]:
        """Switch id -> the control output that sets its duty."""
        return {s: out for out, cfg in self.outputs.items() for s in cfg["switches"] + cfg["complement"]}


def output_model(gate: dict) -> str:
    return gate.get("model", "average" if gate.get("complement") and gate.get("modulation", "pwm") == "pwm"
                    else "switching")


def protection_signals(p: dict) -> list[str]:
    """The controller signals one protection adds (``protection.state`` ... for a single one)."""
    sig = p["signal"]
    out = [f"{sig}.state", f"{sig}.sense"]
    if p["mode"] == "latch":
        out.append(f"{sig}.reset")
        if p["retry"]:
            out.append(f"{sig}.timer")
    return out


def node(signal: str) -> str:
    """The SPICE node of a controller signal; park.d -> cl_park__d."""
    return "cl_" + signal.replace(".", "__")


def duty_node(loop: Loop, signal: str) -> str:
    if not loop.digital:
        return node(signal)
    name = node(signal) + "__duty"
    occupied = {node(bid) for bid in loop.plan.inputs} | {node(st.id) for st in loop.plan.steps}
    while name in occupied:
        name += "_"
    return name


def average_duty_node(loop: Loop, signal: str, upper: str) -> str:
    """Duty applied by this leg, after the sampled controller or the analog PWM response."""
    return duty_node(loop, signal) if loop.digital else f"cd_{upper}_duty"


def average_duty_lines(upper: str, command: str, applied: str, frequency: float) -> list[str]:
    """First-order approximation to a trailing carrier-period average (mean age T/2)."""
    target = f"cd_{upper}_dref"
    return [f"Bdref_{upper} {target} 0 V = min(max(v({command}), 0), 1)",
            f"Rduty_{upper} {target} {applied} 1",
            f"Cduty_{upper} {applied} 0 {_g(0.5 / frequency)} IC=0"]


def _table(raw: Any, base_dir: str | Path | None) -> dict:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        raise ClosedLoopError("closed_loop.control 填控制框图表的路径（相对于电路文件）或表本身")
    path = Path(raw)
    if not path.is_absolute():
        path = Path(base_dir or ".") / path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ClosedLoopError(f"closed_loop.control：找不到控制表 {path}") from None
    except (OSError, ValueError) as exc:
        raise ClosedLoopError(f"closed_loop.control：无法读取控制表 {path}：{exc}") from None
    if not isinstance(data, dict):
        raise ClosedLoopError(f"closed_loop.control：{path} 不是控制框图表")
    return data


def controller(control: Any, base_dir: str | Path | None):
    """(table, plan, loop spec) of a control table that passes its own check."""
    from .control.check import check
    from .control.codegen import CodeError, plan
    from .control.loop import LoopError, parse_loop
    from .profiles import get_profile
    raw = _table(control, base_dir)
    if raw.get("kind", "control") != "control":
        raise ClosedLoopError("closed_loop.control 必须是控制框图表（kind = control）")
    rep = check(raw, get_profile(str(raw.get("profile") or "ieee-double")))
    # only what changes the controller blocks it: a drawing that is too wide or crowded (every line
    # still naming its two ports) simulates as written and is reported by the figure's own check
    if rep.graph_errors():
        raise ClosedLoopError("控制表未通过检查：" + "；".join(rep.graph_errors()[:5]))
    try:
        pl = plan(rep)
    except (CodeError, LoopError) as exc:
        raise ClosedLoopError(f"控制表无法生成控制器：{exc}") from None
    spec, _ = parse_loop(raw.get("loop"), rep.diagram)
    return raw, pl, spec


def describe(control: Any, base_dir: str | Path | None) -> dict:
    """What the editor needs to map a control table onto the circuit."""
    raw, pl, _ = controller(control, base_dir)
    return {"name": str(raw.get("name") or "control"), "title": str(raw.get("title") or ""),
            "inputs": pl.inputs, "outputs": pl.outputs, "table": raw, "modulations": list(MODULATIONS)}


def load_circuit(section, base_dir, components, elements, probes):
    """Load the controller against the actual sensors and switch labels used by the backend."""
    devices = {e.id: e for e in elements if e.kind != "port"}
    return load(section, base_dir, components, {k: e.kind for k, e in devices.items()},
                [p.get("name") for p in probes if isinstance(p, dict)], probe_defs=probes,
                element_labels={k: e.label for k, e in devices.items()})


def load(section: Any, base_dir: str | Path | None, components: dict, kinds: dict[str, str],
         probes: list[str], *, probe_defs=(), element_labels=None) -> Loop:
    """Check the section against the control table and the circuit."""
    if not isinstance(section, dict):
        raise ClosedLoopError("closed_loop 必须是对象：control、inputs、outputs")
    bad = sorted(set(section) - set(KEYS))
    missing = [k for k in ("control", "inputs", "outputs") if k not in section]
    if bad or missing:
        raise ClosedLoopError(f"closed_loop：未知字段 {bad}，缺少字段 {missing}；"
                              f"允许 {list(KEYS)}")
    raw, pl, spec = controller(section["control"], base_dir)
    loop = Loop(str(raw.get("name") or "control"), pl, {}, {}, {})
    loop.warnings += pl.warnings

    ins = section["inputs"]
    if not isinstance(ins, dict):
        raise ClosedLoopError("closed_loop.inputs 必须是对象：控制表输入框 → 来源")
    for bid in sorted(set(ins) - set(pl.inputs)):
        raise ClosedLoopError(f"closed_loop.inputs.{bid}：不是控制器的输入；输入为 {pl.inputs}")
    for bid in pl.inputs:
        cfg = ins.get(bid)
        what = f"closed_loop.inputs.{bid}"
        if not isinstance(cfg, dict):
            raise ClosedLoopError(f"{what}：控制器输入 {bid} 需要来源，"
                                  f"如 {{\"probe\": \"v_out\"}} 或 {{\"value\": 1.65}}")
        bad = sorted(set(cfg) - set(INPUT_KEYS))
        given = [k for k in ("probe", "value", "values") if k in cfg]
        if bad or len(given) != 1 or ({"ramp", "ramp_from"} & set(cfg) and "probe" in cfg) \
                or ("filter" in cfg and "probe" not in cfg):
            raise ClosedLoopError(f"{what}：填 probe（测量通道名）加可选 filter（秒），"
                                  f"或 value（定值）加可选 ramp（秒），"
                                  f"或 values（选择按钮每个位置一个定值）加可选 ramp")
        ramp_from = cfg.get("ramp_from", "start")
        if ramp_from not in RAMP_FROM:
            raise ClosedLoopError(f"{what}.ramp_from 写 start（斜坡从 t = 0 起，默认）或 enable（从它所服务的输出"
                                  "使能的那一刻起，每次重新使能都从 0 重走）")
        if "probe" in cfg and cfg["probe"] not in probes:
            raise ClosedLoopError(f"{what}.probe：没有名为 {cfg['probe']!r} 的测量通道；"
                                  f"现有 {probes}")
        if "values" in cfg:
            vals = cfg["values"]
            if not isinstance(vals, list) or len(vals) < 2:
                raise ClosedLoopError(f"{what}.values：选择按钮每个位置一个定值，至少两个，如 [0.5, 0.1667]")
            cfg = {"values": [_num(v, f"{what}.values") for v in vals], "value": _num(vals[0], f"{what}.values"),
                   "ramp": _num(cfg.get("ramp", 0), f"{what}.ramp")}
            if cfg["ramp"] < 0:
                raise ClosedLoopError(f"{what}.ramp 不能小于 0")
        elif "value" in cfg:
            cfg = {"value": _num(cfg["value"], f"{what}.value"),
                   "ramp": _num(cfg.get("ramp", 0), f"{what}.ramp")}
            if cfg["ramp"] < 0:
                raise ClosedLoopError(f"{what}.ramp 不能小于 0")
        if ramp_from == "enable":
            if not cfg["ramp"] > 0:
                raise ClosedLoopError(f"{what}.ramp_from：没有写 ramp（爬升时长，秒），没有斜坡可以跟着使能走")
            cfg["ramp_from"] = "enable"
        if "filter" in cfg:
            cfg = {"probe": cfg["probe"], "filter": _num(cfg["filter"], f"{what}.filter")}
            if cfg["filter"] < 0:
                raise ClosedLoopError(f"{what}.filter 不能小于 0")
        loop.inputs[bid] = dict(cfg)

    outs = section["outputs"]
    if not isinstance(outs, dict) or not outs:
        raise ClosedLoopError("closed_loop.outputs 必须是对象：控制器输出 → {\"switches\": [...]}")
    seen: set[str] = set()
    for bid, cfg in outs.items():
        what = f"closed_loop.outputs.{bid}"
        if bid not in pl.outputs:
            raise ClosedLoopError(f"{what}：不是控制器的输出；输出为 {pl.outputs}")
        if not isinstance(cfg, dict) or "switches" not in cfg:
            raise ClosedLoopError(f"{what}：写成 {{\"switches\": [\"S1\"]}}，桥臂可加 "
                                  f"\"complement\": [\"S2\"] 和 \"dead_time\": 1e-6")
        if unknown := sorted(set(cfg) - set(OUTPUT_KEYS)):
            raise ClosedLoopError(f"{what}：未知字段 {unknown}；可用字段 {list(OUTPUT_KEYS)}")
        sws, comp = cfg["switches"], cfg.get("complement", [])
        if not isinstance(sws, list) or not sws or not isinstance(comp, list):
            raise ClosedLoopError(f"{what}.switches 需要至少一个开关元件；complement 是开关列表")
        for key, group in (("switches", sws), ("complement", comp)):
            for sw in group:
                if kinds.get(sw) not in ("nmos", "pmos", "igbt") or sw not in components:
                    raise ClosedLoopError(f"{what}.{key}：{sw!r} 不是电路里的 MOSFET / IGBT")
                if sw in seen:
                    raise ClosedLoopError(f"{what}.{key}：开关 {sw} 被两个输出同时驱动，或在一个桥臂里列了两次")
                seen.add(sw)
        dead = _num(cfg.get("dead_time", 0), f"{what}.dead_time")
        if dead < 0 or (dead and not comp):
            raise ClosedLoopError(f"{what}.dead_time 须 ≥ 0，且只用于有 complement 的桥臂")
        modulation = cfg.get("modulation", "pwm")
        if modulation not in MODULATIONS:
            raise ClosedLoopError(f"{what}.modulation 须为 {list(MODULATIONS)}")
        if modulation == "pwm" and comp and len(comp) != len(sws):
            raise ClosedLoopError(f"{what}：PWM 的 switches 与 complement 须一一对应（上管、下管）")
        bounds = {}
        if modulation == "vco":
            bounds = {k: _num(cfg.get(k), f"{what}.{k}") for k in VCO_FIELDS}
            if not 0 < bounds['frequency_min'] < bounds['frequency_max']:
                raise ClosedLoopError(f"{what}：要求 0 < frequency_min < frequency_max，单位 Hz")
        elif set(cfg).intersection(VCO_FIELDS):
            raise ClosedLoopError(f"{what}：{', '.join(VCO_FIELDS)} 仅用于 VCO 变频调制")
        if modulation == "sps":
            if len(sws) != 4 or len(comp) != 4:
                raise ClosedLoopError(f"{what}：SPS 的 switches/complement 各需四项，按原A、原B、副A、副B桥臂排列上/下管")
            try:
                timing = SpsTiming(_num(cfg.get('frequency'), what+'.frequency'),
                    _num(cfg.get('phase_min'), what+'.phase_min'),
                    _num(cfg.get('phase_max'), what+'.phase_max'), dead,
                    cfg.get('samples_per_cycle', DEFAULT_SAMPLES))
            except ValueError as exc:
                raise ClosedLoopError(f"{what}：{exc}") from None
            bounds = {k: getattr(timing, k) for k in SPS_FIELDS}
        elif set(cfg).intersection(SPS_FIELDS):
            raise ClosedLoopError(f"{what}：{', '.join(SPS_FIELDS)} 仅用于 SPS 相移调制")
        if modulation == "peak_current":
            bounds = _peak_fields(cfg, what, probes, sws, comp, components)
        elif modulation == "hysteresis":
            if set(cfg).intersection(set(PEAK_FIELDS) - set(HYST_FIELDS)):
                raise ClosedLoopError(f"{what}：slope、max_duty、blanking 仅用于峰值电流模式；滞环电流控制写 sense 和 band")
            bounds = _hyst_fields(cfg, what, probes, sws, comp)
        elif set(cfg).intersection({*PEAK_FIELDS, "band"}):
            raise ClosedLoopError(f"{what}：{', '.join(PEAK_FIELDS)} 仅用于峰值电流模式（modulation peak_current），"
                                  "band 仅用于滞环电流控制（modulation hysteresis）")
        model = output_model(cfg)
        if modulation == "gate" and model != "switching":
            raise ClosedLoopError(f"{what}：直接门极输出只支持 switching 模型")
        if modulation == "vco" and model != "switching":
            raise ClosedLoopError(f"{what}：VCO 变频调制只支持 switching 模型")
        if modulation == "sps" and model != "switching":
            raise ClosedLoopError(f"{what}：SPS 调制只支持 switching 模型")
        if modulation == "phase_shift":
            if len(sws) != 2 or len(comp) != 2:
                raise ClosedLoopError(f"{what}：移相全桥的 switches 写 [超前臂上管, 滞后臂上管]，complement 写 "
                                      "[超前臂下管, 滞后臂下管]，各两项")
            freqs = set()
            for sw in [*sws, *comp]:
                try:
                    freqs.add(float(_num((components.get(sw) or {}).get("frequency"), f"{sw}.frequency")))
                except ClosedLoopError:
                    pass
            if len(freqs) > 1:
                raise ClosedLoopError(f"{what}：移相全桥四只开关的开关频率要相同，现在是 {sorted(freqs)} Hz")
        if modulation == "phase_shift" and model != "switching":
            raise ClosedLoopError(f"{what}：移相调制只支持 switching 模型（输出是两桥臂的相位差，平均模型还没有）")
        if modulation == "peak_current" and model != "switching":
            raise ClosedLoopError(f"{what}：峰值电流模式只支持 switching 模型（电流比较和 RS 触发器要逐周期算）")
        if modulation == "hysteresis" and model != "switching":
            raise ClosedLoopError(f"{what}：滞环电流控制只支持 switching 模型（开关时刻由电流碰到滞环上下沿决定）")
        if model not in MODELS or (model == "average" and len(comp) != len(sws)):
            raise ClosedLoopError(f"{what}.model 须为 {list(MODELS)}；average 用于桥臂，"
                                  f"switches 与 complement 一一对应（上管、下管）")
        loop.outputs[bid] = {"switches": list(sws), "complement": list(comp), "dead_time": dead,
                             "model": model, **({'modulation': modulation, **bounds} if modulation != "pwm" else {})}

    for st in pl.steps:
        if st.kind in ("sos", "pi"):
            tf = spec.tf[st.id]
            loop.tf[st.id] = tf.zpk
            if tf.delay:
                loop.warnings.append(f"{st.id}：传递函数里的延迟 {tf.delay:g} s 未仿真")
    from .control.custom_c import is_step
    if "digital" in raw:
        if any(is_step(st) for st in pl.steps):
            raise ClosedLoopError("C 代码方块使用 code.fs 固定采样；暂不支持 digital 延迟与量化设置")
        from .control.digital import NOTE, parse, prepare
        loop.digital = parse(raw["digital"], pl, spec.params)
        if loop.digital.pwm_bits and any(cfg.get('modulation') == 'vco' for cfg in loop.outputs.values()):
            raise ClosedLoopError("VCO 的输出单位为 Hz，不能使用占空比 digital.pwm_bits；请移除此设置")
        if loop.digital.pwm_bits and any(cfg.get('modulation') == 'sps' for cfg in loop.outputs.values()):
            raise ClosedLoopError("SPS 的输出单位为 rad，不能使用占空比 digital.pwm_bits；请移除此设置")
        loop.plan = prepare(pl, loop.digital)
        loop.warnings = [NOTE]
    elif any(is_step(st) for st in pl.steps):
        from .control.digital import Digital, prepare
        loop.digital = Digital(implicit=True)
        loop.plan = prepare(pl, loop.digital)
        loop.warnings = [C_NOTE]
    else:
        loop.warnings.append(CONTINUOUS_NOTE)
    if loop.digital and any(cfg.get("modulation") == "peak_current" for cfg in loop.outputs.values()):
        raise ClosedLoopError("峰值电流模式暂只支持连续控制器：电流比较和 RS 触发器是模拟电路，"
                              "采样控制器（digital、C 代码方块）给的电流指令还没接上")
    if loop.digital and any(cfg.get("modulation") == "hysteresis" for cfg in loop.outputs.values()):
        raise ClosedLoopError("滞环电流控制暂只支持连续控制器：滞环比较器是模拟电路，"
                              "采样控制器（digital、C 代码方块）给的电流指令还没接上")
    gates = [bid for bid, cfg in loop.outputs.items() if cfg.get("modulation") == "gate"]
    for bid in gates:
        if not loop.digital and loop.outputs[bid]["complement"]:
            raise ClosedLoopError(f"closed_loop.outputs.{bid}：连续控制器的直接门极输出只接单管（旁路接触器、"
                                  "输入开关、预充开关），不写 complement；桥臂请用 PWM，或用采样控制器（C 代码方块）")
    # a PWM, VCO or phase-shift block with an EN input is a function block: its output is read as
    # block.y; a peak-current or hysteresis output's comparator is drawn outside the code and its EN
    # is declared in code.enables
    from .control.codegen import enables_of
    steps = {sig: st for st in pl.steps for sig in (st.data["outs"] if st.kind == "fn" else [st.id])}
    for bid, en in enables_of(pl, list(loop.outputs)).items():
        modulation = loop.outputs[bid].get("modulation", "pwm")
        if modulation not in ENABLED_MODULATIONS:
            raise ClosedLoopError(f"closed_loop.outputs.{bid}：{modulation} 输出还没有使能（EN）；"
                                  f"使能用于 {'、'.join(ENABLED_MODULATIONS)}")
        if (bid in pl.enables) != (modulation in ("peak_current", "hysteresis")):
            raise ClosedLoopError(f"closed_loop.outputs.{bid}：" + (
                "PWM、VCO、移相方块的使能接在方块的 EN 端（functions 里 fn enable），不写 code.enables" if bid in pl.enables else
                "峰值电流、滞环输出没有 PWM 方块，使能写在控制表的 code.enables，图上接进触发器（滞环方块）的 EN 端"))
        if loop.digital:
            raise ClosedLoopError(f"closed_loop.outputs.{bid}：使能暂只支持连续时间控制器（控制表没有 digital "
                                  "设置、没有 C 代码方块）")
        # a net label tag reading the EN (drawn above each PWM block instead of a trunk across the
        # rows) carries the same signal: the holds and run nodes go by the signal it reads
        while en in steps and steps[en].kind == "copy" and len(steps[en].srcs) == 1:
            en = steps[en].srcs[0]
        loop.enables[bid] = en
    waits = {bid for bid, cfg in loop.inputs.items() if cfg.get("ramp_from") == "enable"}
    if waits - set(followed_ramps(loop)):
        raise ClosedLoopError(f"closed_loop.inputs.{min(waits - set(followed_ramps(loop)))}.ramp_from：enable 只用于"
                              "每条去路都通到带使能（EN）输出的给定；它还通到没有使能的输出、使能逻辑，或根本不通到输出")
    if gates and loop.digital and loop.digital.pwm_bits:
        raise ClosedLoopError("直接门极输出是开关状态，不能使用占空比 digital.pwm_bits；请移除此设置")
    if section.get("protection") is not None:
        loop.protection = _protection(section["protection"], loop, probes, components)
        ramps = set(loop.protection["restart_inputs"] or ()) & set(rate_limiters(pl))
        if free := sorted(ramps - set(hold_terms(loop))):
            raise ClosedLoopError(f"closed_loop.protection.restart_inputs：限速方块 {free} 还服务于没有被保护封锁的输出"
                                  "（或在控制器内部的环上、通到使能逻辑），保护动作时不能把它拉回初值；"
                                  "给每一路各用一个限速，或把这些输出都写进保护的 outputs")
    chosen = [bid for bid, cfg in loop.inputs.items() if "values" in cfg]
    if section.get("selector") is not None:
        loop.selector = _selector(section["selector"], loop, chosen)
    elif chosen:
        raise ClosedLoopError(f"closed_loop.inputs.{chosen[0]}.values 需要选择按钮：加 closed_loop.selector "
                              "{\"press\": [按下时刻, ...]}；不切换时改用 value")
    from .protection_chain import mismatches
    problems = mismatches(raw, loop, probe_defs, element_labels)
    if problems:
        raise ProtectionMismatch(problems)
    return loop


def _selector(raw: Any, loop: Loop, chosen: list[str]) -> dict:
    what = "closed_loop.selector"
    if not isinstance(raw, dict):
        raise ClosedLoopError(f"{what} 必须是对象：press，可选 width、initial")
    if bad := sorted(set(raw) - set(SELECTOR_KEYS)):
        raise ClosedLoopError(f"{what}：未知字段 {bad}；可用字段 {list(SELECTOR_KEYS)}")
    if not chosen:
        raise ClosedLoopError(f"{what}：没有输入用 values 跟随选择按钮；给要切换的定值输入写 values（每个位置一个值）")
    counts = {len(loop.inputs[bid]["values"]) for bid in chosen}
    if len(counts) != 1:
        raise ClosedLoopError(f"{what}：各输入的 values 个数须相同（每个按钮位置一个值）")
    positions = counts.pop()
    width = _num(raw.get("width", DEFAULT_PRESS), f"{what}.width")
    initial = raw.get("initial", 0)
    if isinstance(initial, bool) or not isinstance(initial, int) or not 0 <= initial < positions:
        raise ClosedLoopError(f"{what}.initial：开机时的位置，0 到 {positions - 1} 的整数")
    items = raw.get("press", [])
    items = items if isinstance(items, list) else [items]
    press, position = [], initial
    for item in items:
        if isinstance(item, list):
            if len(item) != 2 or isinstance(item[1], bool) or not isinstance(item[1], int) \
                    or not 0 <= item[1] < positions:
                raise ClosedLoopError(f"{what}.press：直接选位写成 [时刻, 位置]，位置为 0 到 {positions - 1} 的整数")
            t, position = _num(item[0], f"{what}.press"), item[1]
        else:
            t, position = _num(item, f"{what}.press"), (position + 1) % positions
        press.append((t, position))
    times = [t for t, _ in press]
    if width <= 0 or any(t <= 0 for t in times) or any(b < a + 2 * width for a, b in zip(times, times[1:])):
        raise ClosedLoopError(f"{what}：press 为按下按钮的时刻（秒），须为正、按时间先后排列、间隔大于两倍按住时长；width 须为正")
    for bid in chosen:
        loop.inputs[bid]["value"] = loop.inputs[bid]["values"][initial]
    return {"press": press, "width": width, "initial": initial, "positions": positions, "inputs": chosen}


def _protection(raw: Any, loop: Loop, probes: list[str], components: dict | None = None) -> dict:
    """The checked ``protection`` section: one object (one protection) or a list of named ones.

    Returns {items, restart, restart_inputs, single}; each item has name, mode, signal (the
    prefix of its controller signals), sense, trip, filter, press, width, retry, outputs,
    blanking.  The soft restart (restart_ramp) is shared: after any latch clears, the
    setpoints climb again from 0."""
    what = "closed_loop.protection"
    single = isinstance(raw, dict)
    entries = [raw] if single else raw
    if not isinstance(entries, list) or not entries or not all(isinstance(e, dict) for e in entries):
        raise ClosedLoopError(f"{what} 写成一个对象（一条保护：sense、trip，可选 filter、reset、outputs），"
                              "或对象列表（几条保护，每条写 name，如 [{\"name\": \"oc\", ...}, "
                              "{\"name\": \"pk\", \"mode\": \"cycle_by_cycle\", ...}]）")
    if len(entries) > MAX_PROTECTIONS:
        raise ClosedLoopError(f"{what}：至多 {MAX_PROTECTIONS} 条保护")
    if loop.digital:
        raise ClosedLoopError(f"{what}：保护暂只支持连续时间控制器（控制表没有 digital 设置、没有 C 代码方块）")
    items, restart, ramp_ids = [], {}, {}
    for index, entry in enumerate(entries, 1):
        here = what if single else f"{what}[{index - 1}]"
        name = entry.get("name", None if single else f"p{index}")
        if name is not None and (not isinstance(name, str) or not PROTECTION_NAME.match(name)):
            raise ClosedLoopError(f"{here}.name：字母开头、字母数字、至多 8 个字符，如 oc、pk")
        if not single and name in {p["name"] for p in items}:
            raise ClosedLoopError(f"{here}.name：{name} 重复")
        item = _protection_item(entry, here, loop, probes, components or {})
        item["name"] = name
        item["signal"] = "protection" if single else f"protection.{name}"
        items.append(item)
        if item["mode"] == "latch":
            if entry.get("restart_ramp") is not None:
                restart[here] = item.pop("restart")
            else:
                item.pop("restart")
            if entry.get("restart_inputs") is not None:
                ramp_ids[here] = item.pop("restart_inputs")
            else:
                item.pop("restart_inputs")
    if len(set(restart.values())) > 1:
        raise ClosedLoopError(f"{what}：几条保护共用一个软启动，restart_ramp 要相同（现在是 {restart}）")
    if len({tuple(v) for v in ramp_ids.values()}) > 1:
        raise ClosedLoopError(f"{what}：几条保护共用一个软启动，restart_inputs 要相同")
    return {"items": items, "restart": next(iter(restart.values()), 0.0),
            "restart_inputs": next(iter(ramp_ids.values()), None), "single": single}


def _protection_item(raw: dict, what: str, loop: Loop, probes: list[str], components: dict) -> dict:
    if bad := sorted(set(raw) - set(PROTECTION_KEYS)):
        raise ClosedLoopError(f"{what}：未知字段 {bad}；可用字段 {list(PROTECTION_KEYS)}")
    mode = raw.get("mode", "latch")
    if mode not in PROTECTION_MODES:
        raise ClosedLoopError(f"{what}.mode：latch（动作后锁存，按复位或延时自动重试解除）或 cycle_by_cycle"
                              "（逐周期限流：超过动作值就关断本开关周期余下的部分，下个周期自动恢复）")
    cycle = mode == "cycle_by_cycle"
    sense = raw.get("sense")
    sense = [sense] if isinstance(sense, str) else sense
    if not isinstance(sense, list) or not sense or not all(isinstance(p, str) for p in sense):
        raise ClosedLoopError(f"{what}.sense：填一个或几个测量通道名（几个时取和，"
                              "写 combine: any 改成任一路超过就动作），如 [\"i_1\", \"i_2\"]")
    for p in sense:
        if p not in probes:
            raise ClosedLoopError(f"{what}.sense：没有名为 {p!r} 的测量通道；现有 {probes}")
    combine = raw.get("combine", "sum")
    if combine not in SENSE_COMBINE:
        raise ClosedLoopError(f"{what}.combine：几个检测量怎么合成一个和动作值比较：sum（相加，默认）或 "
                              "any（各自滤波后取最大的一个，任一路超过动作值就动作）")
    labels = raw.get("sense_labels", {})
    if not isinstance(labels, dict) or not all(isinstance(k, str) and isinstance(v, str) and v.strip()
                                               for k, v in labels.items()):
        raise ClosedLoopError(f"{what}.sense_labels 应把测量通道名映射到图上显示的非空文字")
    trip = _num(raw.get("trip"), f"{what}.trip")
    if trip <= 0:
        raise ClosedLoopError(f"{what}.trip 须为正：测量值（滤波后）超过它就保护")
    flt = _num(raw.get("filter", 0 if cycle else DEFAULT_FILTER), f"{what}.filter")
    if flt < 0:
        raise ClosedLoopError(f"{what}.filter 不能小于 0（秒，一阶滤波时间常数）")
    press, width, retry = [], DEFAULT_PRESS, None
    if raw.get("reset") is not None:
        rst = raw["reset"]
        if cycle:
            raise ClosedLoopError(f"{what}.reset：逐周期限流每个开关周期开始时自动解除，不写 reset")
        if not isinstance(rst, dict) or set(rst) - set(RESET_KEYS) or not {"press", "auto_retry_delay"} & set(rst):
            raise ClosedLoopError(f"{what}.reset：复位按钮写 {{\"press\": [按下复位的时刻, ...], \"width\": 按住时长}}（秒）；"
                                  "动作后延时自动重试写 {\"auto_retry_delay\": 延时（秒）}")
        width = _num(rst.get("width", DEFAULT_PRESS), f"{what}.reset.width")
        if "press" in rst:
            times = rst["press"] if isinstance(rst["press"], list) else [rst["press"]]
            press = [_num(t, f"{what}.reset.press") for t in times]
        if width <= 0 or any(t <= 0 for t in press) or any(b < a + 2 * width for a, b in zip(press, press[1:])):
            raise ClosedLoopError(f"{what}.reset：按下时刻须为正、按时间先后排列、间隔大于两倍按住时长；width 须为正")
        if "auto_retry_delay" in rst:
            retry = _num(rst["auto_retry_delay"], f"{what}.reset.auto_retry_delay")
            if retry <= 0:
                raise ClosedLoopError(f"{what}.reset.auto_retry_delay 须为正（秒）：保护动作后过这么久自动解除、重新软启动")
    outs = raw.get("outputs", list(loop.outputs))
    if not isinstance(outs, list) or not outs or any(o not in loop.outputs for o in outs):
        raise ClosedLoopError(f"{what}.outputs：填要关断的控制器输出，可选 {list(loop.outputs)}")
    for o in outs:
        modulation = loop.outputs[o].get("modulation", "pwm")
        if modulation not in LATCHED_MODULATIONS or (modulation != "pwm" and cycle):
            raise ClosedLoopError(f"{what}.outputs.{o}：保护关断暂只支持 PWM、峰值电流、滞环、移相、调频输出（不含 gate/sps）"
                                  + ("；移相全桥的逐周期限流还没有，用锁存保护（mode latch）"
                                     if modulation == "phase_shift" else "")
                                  + ("；调频（vco）的逐周期限流还没有，用锁存保护（mode latch）"
                                     if modulation == "vco" else "")
                                  + ("；峰值电流模式本身逐周期限流（电流指令的上限），不再加 cycle_by_cycle"
                                     if modulation == "peak_current" else "")
                                  + ("；滞环电流控制本身逐个开关动作限流（电流指令 + band/2），不再加 cycle_by_cycle"
                                     if modulation == "hysteresis" else ""))
    blanking = None
    if cycle:
        for key in ("restart_ramp", "restart_inputs"):
            if raw.get(key) is not None:
                raise ClosedLoopError(f"{what}.{key}：逐周期限流不停机，没有重新软启动；软启动写在锁存的那条保护上")
        for o in outs:
            cfg = loop.outputs[o]
            if cfg["model"] != "switching" or cfg["complement"]:
                raise ClosedLoopError(f"{what}.outputs.{o}：逐周期限流暂只支持开关模型（model switching）的单管 PWM，"
                                      "不含桥臂 complement 和 average 模型")
        if raw.get("blanking") is not None:
            blanking = _num(raw["blanking"], f"{what}.blanking")
            for o in outs:
                for sw in loop.outputs[o]["switches"]:
                    try:
                        f = float(_num((components.get(sw) or {}).get("frequency"), f"{sw}.frequency"))
                    except ClosedLoopError:
                        continue
                    if f > 0 and not 0 < blanking < 0.5 / f:
                        raise ClosedLoopError(f"{what}.blanking：前沿消隐时间（秒）须为正、短于半个开关周期 "
                                              f"{0.5 / f:g} s")
            if blanking <= 0:
                raise ClosedLoopError(f"{what}.blanking：前沿消隐时间（秒）须为正")
    elif raw.get("blanking") is not None:
        raise ClosedLoopError(f"{what}.blanking 只用于逐周期限流（mode cycle_by_cycle）")
    restart = _num(raw.get("restart_ramp", 0), f"{what}.restart_ramp")
    if restart < 0:
        raise ClosedLoopError(f"{what}.restart_ramp 不能小于 0（秒，复位后参考重新爬升的时长）")
    ramp_ids = raw.get("restart_inputs")
    if ramp_ids is not None:
        fixed = [b for b, c in loop.inputs.items() if "probe" not in c]
        ramps = rate_limiters(loop.plan) if getattr(loop, "plan", None) else list(getattr(loop, "ramps", ()))
        if not isinstance(ramp_ids, list) or any(b not in fixed and b not in ramps for b in ramp_ids):
            raise ClosedLoopError(f"{what}.restart_inputs：填复位后要从 0 爬升的给定（固定输入）"
                                  + (f"或给定经过的限速（ratelimit）方块 {ramps}" if ramps else "") + f"，可选 {fixed + ramps}；"
                                  "只填输出电压这类给定，限值（输入电流上限、储能电压上限）和比例系数不填")
    return {"mode": mode, "sense": sense, "combine": combine if len(sense) > 1 else "sum",
            "sense_labels": labels, "trip": trip, "filter": flt, "press": press, "width": width,
            "retry": retry, "outputs": list(outs), "blanking": blanking,
            "restart": restart, "restart_inputs": None if ramp_ids is None else list(ramp_ids)}


def circuit_problem(layout, base_dir: str | Path | None) -> str | None:
    """Why the circuit's closed_loop cannot drive its simulation, or None.

    The same check simulate runs first: the controller passes its own check,
    every controller input names an existing probe and every output drives
    switches of this circuit. A circuit whose modules cannot be assembled is
    left to the drawing check, which reports that itself.
    """
    error = _circuit_error(layout, base_dir)
    return str(error) if error else None


def _circuit_error(layout, base_dir):
    section = layout.extra.get("closed_loop")
    if section is None:
        return None
    sim = layout.extra.get("simulation")
    if not isinstance(sim, dict) or not isinstance(sim.get("probes"), list) \
            or not isinstance(sim.get("components"), dict):
        return ClosedLoopError("closed_loop 需要 simulation 设置：probes（控制器输入引用的测量通道）"
                               "和 components（含被驱动的开关）")
    flat = layout
    if "modules" in layout.extra:
        from .spice import resolved_layout
        try:
            flat = resolved_layout(layout)[0]
        except Exception:
            return None
    sim = flat.extra.get("simulation", sim)
    try:
        load_circuit(section, base_dir, sim["components"], flat.elements, sim["probes"])
    except ValueError as exc:
        return exc
    return None


def protection_problems(layout, base_dir) -> list[str]:
    error = _circuit_error(layout, base_dir)
    return error.problems if isinstance(error, ProtectionMismatch) else []


def add_issue(report, layout, base_dir) -> None:
    from .validate import Issue
    error = _circuit_error(layout, base_dir)
    if error:
        code = error.code if isinstance(error, ProtectionMismatch) else "bad-closed-loop"
        if not any(i.code == code for i in report.issues):
            report.issues.append(Issue(code, str(error)))


def _num(v: Any, what: str) -> float:
    """A number, or a SPICE-style string such as "500u", as simulation fields take."""
    from .spice import SpiceError, number
    try:
        return number(v, what)
    except SpiceError as exc:
        raise ClosedLoopError(str(exc)) from None


# ---- transfer function -> cascade of sections ------------------------------------
@dataclass
class Section:
    w: float                     # rad/s time scale: s = w p
    poles: list[complex]
    zeros: list[complex] = field(default_factory=list)

    def coeffs(self) -> tuple[list[float], list[float]]:
        """Numerator and monic denominator in p, both padded to the order."""
        from .control.lti import from_roots, real_poly
        n = len(self.poles)
        den = real_poly(from_roots([p / self.w for p in self.poles]))
        num = real_poly(from_roots([z / self.w for z in self.zeros]))
        return [0.0] * (n + 1 - len(num)) + num, den


def _split(roots: list[complex]) -> tuple[list[complex], list[list[complex]]]:
    """Real roots, and complex roots as conjugate pairs."""
    real, pairs, rest = [], [], []
    for r in roots:
        if abs(r) < ROOT_ABS:
            real.append(0.0)
        elif abs(r.imag) <= 1e-9 * abs(r):
            real.append(r.real)
        elif r.imag > 0:
            pairs.append(r)
        else:
            rest.append(r)
    out = [[p, p.conjugate()] for p in pairs]
    if len(rest) != len(pairs):
        raise ClosedLoopError("传递函数的复数根不成共轭对")
    return sorted(real, key=abs), out


def sections(zpk, label: str) -> tuple[float, list[Section]]:
    """Overall gain and sections, s = 0 poles first.  Each section is proper."""
    if len(zpk.zeros) > len(zpk.poles):
        raise ClosedLoopError(f"{label}：零点多于极点（含纯微分），连续模型无法实现；"
                              f"给微分项加滤波（pid 的 fd）")
    preal, ppairs = _split(list(zpk.poles))
    zreal, zpairs = _split(list(zpk.zeros))
    secs = [Section(0, [p]) for p in preal] + [Section(0, pair) for pair in ppairs]
    for pair in zpairs:
        home = next((s for s in secs if len(s.poles) == 2 and not s.zeros), None)
        if home is None:
            ones = [s for s in secs if len(s.poles) == 1 and not s.zeros]
            if len(ones) < 2:
                raise ClosedLoopError(f"{label}：无法给复数零点配对极点")
            ones[0].poles += ones[1].poles
            secs.remove(ones[1])
            home = ones[0]
        home.zeros = list(pair)
    for z in zreal:
        home = next(s for s in secs if len(s.zeros) < len(s.poles))
        home.zeros.append(z)
    nonzero = [abs(r) for r in [*zpk.poles, *zpk.zeros] if abs(r) >= ROOT_ABS]
    gain = zpk.k
    for s in secs:
        roots = [abs(r) for r in [*s.poles, *s.zeros] if abs(r) >= ROOT_ABS]
        s.w = max(roots) if roots else max(nonzero, default=DEFAULT_W)
        gain *= s.w ** (len(s.zeros) - len(s.poles))
    return gain, secs


# ---- netlist --------------------------------------------------------------------
def _g(v: float) -> str:
    return f"{v:.15g}"


def _clamp(expr: str, lo, hi) -> str:
    if lo is not None:
        expr = f"max({expr}, {_g(lo)})"
    if hi is not None:
        expr = f"min({expr}, {_g(hi)})"
    return expr


def _sum(terms: list[tuple[float, str]]) -> str:
    out = ""
    for c, x in terms:
        if c == 0:
            continue
        sign = "-" if c < 0 else "+"
        mag = "" if abs(c) == 1 else f"{_g(abs(c))}*"
        out += f" {sign} {mag}{x}"
    out = out.strip()
    if not out:
        return "0"
    return out[2:] if out.startswith("+ ") else "-" + out[2:]


def _anti_windup(secs: list[Section]) -> tuple[int, float] | None:
    """Back-calculation into the last integrator: (section, gain from its state to the
    output at low frequency), or None when that integrator is not a first-order section."""
    ints = [i for i, sec in enumerate(secs) if any(abs(p) < ROOT_ABS for p in sec.poles)]
    if not ints or len(secs[ints[-1]].poles) != 1:
        return None
    i = ints[-1]
    num, _ = secs[i].coeffs()
    c = num[1]                                  # y = b0 x + b1 u, a0 = 0
    for sec in secs[i + 1:]:
        n, d = sec.coeffs()
        c *= n[-1] / d[-1]
    return (i, c) if c else None


def _held(current: str, x: str, hold: str | None) -> str:
    """A state's charging current; while ``hold`` (the run signal) is 0 the
    state is pulled to zero instead, so a tripped controller restarts from rest."""
    if not hold:
        return current
    return f"v({hold})*({current}) - (1 - v({hold}))*{_g(HOLD_RATE)}*v({x})"


def _tf_lines(sid: str, zpk, u: str, lo, hi, warnings: list[str], hold: str | None = None) -> list[str]:
    gain, secs = sections(zpk, sid)
    lines = [f"* {sid}: {len(secs)} section(s), states on 1 F capacitors, s = w*p"]
    node = f"cl_{sid}"
    limited = lo is not None or hi is not None
    raw = f"{node}__raw" if limited else node
    aw = None
    if limited and any(abs(p) < ROOT_ABS for p in zpk.poles):
        aw = _anti_windup(secs)
        if aw is None:
            warnings.append(f"{sid}：积分环节不是一阶节，限幅时未做抗饱和")
        # Back-calculation: while clamped, pull the output back to the limit at
        # the integrator's own rate (no faster than the sections after it).
        else:
            rate = min([secs[aw[0]].w] + [0.5 * sec.w for sec in secs[aw[0] + 1:]])
            aw = (aw[0], rate / aw[1])
    x_in = f"{_g(gain)}*({u})"
    for i, sec in enumerate(secs):
        num, den = sec.coeffs()
        xs = [f"cl_{sid}__{i}x{j}" for j in range(len(den) - 1)]
        for x in xs:
            lines += [f"C{x} {x} 0 1 IC=0", f"R{x} {x} 0 1e12"]
        w = _g(sec.w)
        if len(xs) == 1:
            a0 = den[1]
            b1, b0 = num
            back = f" + {_g(aw[1])}*(v({node}) - v({raw}))" if aw and aw[0] == i else ""
            charge = f"{w}*({_sum([(-a0, f'v({xs[0]})'), (1, x_in)])}){back}"
            lines.append(f"B{xs[0]} 0 {xs[0]} I = {_held(charge, xs[0], hold)}")
            y = _sum([(b0 - b1 * a0, f"v({xs[0]})"), (b1, f"({x_in})")])
        else:
            a1, a0 = den[1], den[2]
            b2, b1, b0 = num
            second = f"{w}*(" + _sum([(-a0, f"v({xs[0]})"), (-a1, f"v({xs[1]})"), (1, x_in)]) + ")"
            lines += [f"B{xs[0]} 0 {xs[0]} I = {_held(f'{w}*v({xs[1]})', xs[0], hold)}",
                      f"B{xs[1]} 0 {xs[1]} I = {_held(second, xs[1], hold)}"]
            y = _sum([(b0 - b2 * a0, f"v({xs[0]})"), (b1 - b2 * a1, f"v({xs[1]})"),
                      (b2, f"({x_in})")])
        out = raw if i == len(secs) - 1 else f"cl_{sid}__{i}y"
        lines.append(f"B{out} {out} 0 V = {y}")
        x_in = f"v({out})"
    if limited:
        lines.append(f"B{node} {node} 0 V = {_clamp(f'v({raw})', lo, hi)}")
    return lines


def rate_limiters(plan) -> list[str]:
    """The controller's rate limiters (soft-start ramps drawn as blocks)."""
    return [st.id for st in plan.steps if st.kind == "fn" and st.data.get("fn") == "ratelimit"]


def followed_ramps(loop: Loop) -> dict[str, list[tuple[tuple[str, ...], str | None]]]:
    """Fixed inputs whose every path ends at outputs with an EN (and that feed no EN themselves) ->
    the ways they are stopped, as hold_terms has them for a block at that place.  Their ramp can
    count from the enable (``ramp_from: enable``)."""
    if not loop.enables:
        return {}
    from .control.codegen import downstream
    fixed = [bid for bid, cfg in loop.inputs.items() if "probe" not in cfg]
    reach = downstream(loop.plan, list(loop.outputs), loop.enables.values(), starts=fixed)
    out = {}
    for bid in fixed:
        found, bad = reach[bid]
        if found and not bad and all(o in loop.enables for o in found):
            out[bid] = _ways(loop, found, use_en=True)
    return out


def restart_ramped(plan, protection=None) -> set[str]:
    """Fixed inputs a soft restart ramps: ``protection.restart_inputs`` when given
    (a template names its output-voltage reference: a limit such as an input
    current cap or a storage-voltage cap must not start from 0), else the setpoints, i.e. those summed with
    another signal (a reference against its measurement, a limit against its
    measured quantity).  A setpoint is found through any gains, copies and
    limiters between it and its sum (a unity-gain block in front of the
    reference still makes it a setpoint); only one that arrives on the plus
    side counts, so a fixed offset subtracted from a measurement stays put.
    A fixed input that only scales or divides (a sharing
    ratio k_j, a gain) is a coefficient: ramping it with the setpoints would
    multiply the loop gain by the ramp, the voltage-loop integrator would wind
    up to make good the missing current and the current would overshoot as
    the ramp ends, retripping the protection right after a reset."""
    if protection and protection.get("restart_inputs") is not None:
        return set(protection["restart_inputs"])
    steps = {st.id: st for st in plan.steps}

    def origin(sig: str, sign: float, seen: frozenset = frozenset()):
        """The fixed input a signal is, through gains, copies and limiters,
        with the sign it arrives with; None when it passes anything dynamic
        or mixes signals."""
        if sig in plan.inputs:
            return sig, sign
        st = steps.get(sig)
        if st is None or sig in seen or len(st.srcs) != 1:
            return None
        if st.kind == "gain":
            k = float(st.data.get("k") or 0.0)
            if k == 0.0:
                return None
            return origin(st.srcs[0], sign * (1.0 if k > 0 else -1.0), seen | {sig})
        if st.kind in ("copy", "limit"):
            return origin(st.srcs[0], sign, seen | {sig})
        return None

    ramped = set()
    for st in plan.steps:
        if st.kind != "sum":
            continue
        for src, g in zip(st.srcs, st.signs):
            hit = origin(src, g)
            if hit and hit[1] > 0:
                ramped.add(hit[0])
    return ramped


def _clear_of_carriers(t: float, switches: dict) -> float:
    """Move a ramp's end off any PWM carrier vertex.

    A source corner that lands on a carrier corner (0.06 s is a whole number of
    65 kHz periods) leaves ngspice two breakpoints a rounding error apart and it
    stops with "timestep too small".  An eighth of the fastest carrier period
    is far below anything a soft-start ramp is meant to resolve.
    """
    carriers = []
    for _, val in switches.values():
        try:
            f = float(val.get("frequency") or 0)
        except (TypeError, ValueError):
            continue
        if f > 0:
            carriers.append((0.5 / f, float(val.get("delay") or 0)))
    for _ in range(8):
        near = [half for half, td in carriers
                if abs((t - td) / half - round((t - td) / half)) * half < 1e-3 * half]
        if not near:
            break
        t += min(near) / 4
    return t


def lines(loop: Loop, probe_exprs: dict[str, str], switches: dict[str, tuple[str, dict]],
          tr: dict, *, native=False, first_pwm_cycles=None) -> list[str]:
    """Controller, inputs and modulators; ``switches``: id -> (SPICE name, values)."""
    pl = loop.plan
    out = [f"* Closed loop: controller from control table {json.dumps(loop.name, ensure_ascii=True)}",
           "* Sampled controller updated by the control script." if loop.digital else
           "* Continuous-time model of the controller; no sampling or quantisation."]
    if loop.protection:
        out += protection_lines(loop, probe_exprs, tr)
    if loop.enables:
        out += enable_lines(loop)
    held, hold_out = hold_lines(loop)
    out += hold_out
    ramped = restart_ramped(pl, loop.protection)
    if loop.selector:
        out += selector_lines(loop.selector)
    for bid in pl.inputs:
        cfg = loop.inputs[bid]
        if "probe" in cfg and cfg.get("filter"):
            # a first-order measurement filter: the controller reads a state,
            # not the switched circuit itself, within one integration step
            out += measured_filter(node(bid), node(bid) + "__m", probe_exprs[cfg["probe"]], cfg["filter"], tr)
        elif "probe" in cfg:
            out.append(f"Bcl_{bid} {node(bid)} 0 V = {probe_exprs[cfg['probe']]}")
        else:
            soft = bool(loop.protection and loop.protection["restart"]) and bid in ramped
            follows = cfg.get("ramp_from") == "enable"
            target = node(bid) + "__set" if soft else node(bid)
            if "values" in cfg:
                # the selector position picks the value; between two positions (the
                # microsecond the latch takes to move) it passes linearly
                pts = ", ".join(f"{k}, {_g(v)}" for k, v in enumerate(cfg["values"]))
                ramp = ""
                if follows:
                    out += enable_ramp_lines(bid, cfg["ramp"], held[bid])
                    ramp = f"*v({node(bid)}__rise)"
                elif cfg["ramp"] > 0:
                    ramp = f"Vcl_{bid}__ramp {target}__ramp 0 PWL(0 0 {_g(_clear_of_carriers(cfg['ramp'], switches))} 1)"
                    out.append(ramp)
                    ramp = f"*v({target}__ramp)"
                out.append(f"Bcl_{bid}__sel {target} 0 V = pwl(v({node('selector.state')}), {pts}){ramp}")
            elif follows:
                out += enable_ramp_lines(bid, cfg["ramp"], held[bid])
                out.append(f"Bcl_{bid}{'__set' if soft else ''} {target} 0 V = {_g(cfg['value'])}*v({node(bid)}__rise)")
            elif cfg["ramp"] > 0:
                end = _clear_of_carriers(cfg["ramp"], switches)
                out.append(f"Vcl_{bid} {target} 0 PWL(0 0 {_g(end)} {_g(cfg['value'])})")
            else:
                out.append(f"Vcl_{bid} {target} 0 DC {_g(cfg['value'])}")
            if soft:
                out.append(f"Bcl_{bid} {node(bid)} 0 V = v({target})*min(max(v({SOFT_NODE}), 0), 1)")
    for st in pl.steps:
        if loop.digital:
            # each value the control script computes is a held source
            for signal in st.data["outs"] if st.kind == "fn" else [st.id]:
                out.append(f"V{node(signal)} {node(signal)} 0 DC 0")
            continue
        x = [f"v({node(s)})" for s in st.srcs]
        if st.kind == "fn":
            if st.data["fn"] == "c":
                if not native:
                    raise ClosedLoopError("ngspice 不支持 C 代码方块；请选择 PLECS／Simulink 离散控制器导出")
                continue  # native validation still checks the remaining controller and modulators
            from .control.functions import STATEFUL, expressions, spice_state_lines
            out.append(f"* {st.id}: {st.note}")
            if st.data["fn"] in STATEFUL:
                # a logic state (hysteresis, timer, latch), a rate limiter or a hold settles like the
                # protection latch; a source reads ngspice's time.  A soft-start ramp that only feeds
                # disabled PWMs goes back to its initial value (enable_holds)
                out += spice_state_lines(st.data["fn"], dict(zip(st.data["names"], x)), st.data["params"],
                                         f"{node(st.id)}__mem", node(st.data["outs"][0]), LATCH_TAU,
                                         hold=held.get(st.id), logic_tau=logic_tau(tr),
                                         outs={o.split(".", 1)[1]: node(o) for o in st.data["outs"]})
                continue
            exprs = expressions(st.data["fn"], dict(zip(st.data["names"], x)), "spice", st.data.get("params"))
            for sig in st.data["outs"]:
                out.append(f"B{node(sig)} {node(sig)} 0 V = {exprs[sig.split('.', 1)[1]]}")
            continue
        if st.kind in ("sos", "pi"):
            out += _tf_lines(st.id, loop.tf[st.id], x[0], st.lo, st.hi, loop.warnings, held.get(st.id))
            continue
        if st.kind == "sum":
            expr = _sum(list(zip(st.signs, x)))
        elif st.kind == "select":
            from .control.codegen import SELECT_THRESHOLD
            expr = f"({x[0]} > {_g(SELECT_THRESHOLD)} ? {x[1]} : {x[2]})"
        elif st.kind == "gain":
            expr = f"{_g(st.data['k'])}*{x[0]}"
        elif st.kind == "mul":
            expr = "*".join(x)
        elif st.kind == "div":
            den = "*".join(x[1:])
            expr = f"(abs({den}) > 1e-30 ? {x[0]}/({den}) : 0)"
        else:                                   # copy, limit
            expr = x[0]
        out.append(f"Bcl_{st.id} cl_{st.id} 0 V = {_clamp(expr, st.lo, st.hi)}")
    for index, (bid, cfg) in enumerate(loop.outputs.items()):
        duty = duty_node(loop, bid)
        if loop.digital:
            out.append(f"V{duty} {duty} 0 DC {_g(cfg.get('frequency_min', 0))}")
        if cfg.get('modulation') == 'sps':
            timing = validate_sps(cfg, switches, tr)
            if native:
                out.append('* SPS: native sampled gate scheduler')
            else:
                from .sps_spice import sources, tick_count
                if loop.digital or len(loop.outputs) != 1:
                    raise ClosedLoopError('ngspice SPS 暂仅支持连续控制器与单一 SPS 输出组；数字、多速率或混合输出尚未验收')
                if tr.get('node_capacitance', 0) <= 0:
                    raise ClosedLoopError('ngspice SPS 要求显式设置正的 transient.node_capacitance 处理浮置网络；不会自动接地或修改电路，须核对该数值电容的敏感性')
                try:
                    tick_count(timing, tr['stop'])
                except ValueError as exc:
                    raise ClosedLoopError(str(exc)) from exc
                out += sources(['ctl_' + switches[sw][0] for sw in cfg['switches'] + cfg['complement']])
                loop.warnings.append('ngspice SPS 实验模式：连续控制、单组、前瞻 PWL；数值边沿为时间格的 0.001，死区不缩短。必须复核阶跃、步长及显式节点电容敏感性；不代表已整定或原生验收。')
            continue
        if cfg.get('modulation') == 'vco':
            out += vco_lines(index, cfg, switches, duty, tr, enable_node(loop, bid))
            continue
        if cfg.get('modulation') == 'gate':
            out += (gate_lines(index, cfg, switches, duty, tr, pl.ts) if loop.digital else
                    level_gate_lines(index, cfg, switches, duty))
            continue
        enabled = enable_node(loop, bid)
        enable = f"v({enabled})*" if enabled else ""
        if cfg.get("modulation") == "phase_shift":
            out += phase_shift_lines(bid, cfg, switches, duty, enabled, first_pwm_cycles=first_pwm_cycles)
            continue
        if cfg.get("modulation") == "peak_current":
            out += peak_lines(loop, bid, cfg, switches, duty, enabled, probe_exprs, tr, native=native,
                              first_pwm_cycles=first_pwm_cycles)
            continue
        if cfg.get("modulation") == "hysteresis":
            out += hysteresis_lines(bid, cfg, switches, duty, enabled, probe_exprs, tr, native=native)
            continue
        if cfg["model"] == "average":
            for hi, lo in zip(cfg["switches"], cfg["complement"]):
                upper, val = switches[hi]
                lower = switches[lo][0]
                applied = average_duty_node(loop, bid, upper)
                run = f"{leg_on(enabled)}*" if enabled else ""      # the drive reading stops when the leg does
                if not loop.digital:
                    out += average_duty_lines(upper, duty, applied, val["frequency"])
                d = f"min(max(v({applied}), 0), 1)"
                out.append(f"Bctl_{upper} ctl_{upper} 0 V = {run}{d}")
                low = f"1 - {d}"
                out.append(f"Bctl_{lower} ctl_{lower} 0 V = {run}({low})" if run else
                           f"Bctl_{lower} ctl_{lower} 0 V = {low}")
            continue
        bridge = bool(cfg["complement"])
        for sw, (name, val), low in pwm_drives(cfg, switches):
            if first_pwm_cycles is not None:
                first_pwm_cycles[name.lower()] = (val["delay"], val["delay"] + 1 / val["frequency"])
            if bridge:
                from .spice import check_pwm_timing
                check_pwm_timing(sw, val, tr, windowed=not native)
                lo = leg_duty_span(val["frequency"], val["rise"], val["fall"], cfg["dead_time"])
                if lo >= NARROW_SPAN and not low:
                    note = (f"{DUTY_SPAN_NOTE}{sw} 所在桥臂的占空比只能在 {lo * 100:.3g} %～{(1 - lo) * 100:.3g} % 之间"
                            f"（死区 {_g(cfg['dead_time'])} s，加 {MIN_PULSE_EDGES} 倍的上升、下降沿 "
                            f"{_g(val['rise'])} s、{_g(val['fall'])} s，占 {_g(1 / val['frequency'])} s 周期的这么多）。"
                            "指令超出时按边界算：输出电压还很低的启动段、轻载或限流时会压不住电流。"
                            "真实驱动的沿更快时，把这只开关的 rise、fall 改小（如 10n）再仿真")
                    if note not in loop.warnings:
                        loop.warnings.append(note)
            cuts = []
            for limit in loop.cycle_limits(bid):
                cuts.append(cycle_latch(limit, name))
                out += cycle_lines(limit, name, val)
            out += modulator(name, val, duty, sw, triangle=bridge, dead=cfg["dead_time"], low=low,
                             enable=enabled, cuts=cuts)
    for limit in loop.cycle_limits():
        # the limit's own state: 1 while any of its switches is held off for the rest of a period
        drives = [cycle_latch(limit, switches[sw][0]) for o in limit["outputs"] for sw in loop.outputs[o]["switches"]]
        state = node(f"{limit['signal']}.state")
        level = f"max({', '.join(f'v({d})' for d in drives)})" if len(drives) > 1 else f"v({drives[0]})"
        out.append(f"B{state} {state} 0 V = min(max({level}, 0), 1)")      # as the gate reads it
    return out


RUN_NODE = "cl_protection__run"
SOFT_NODE = "cl_protection__soft"


def enable_node(loop: Loop, output: str) -> str | None:
    """The node that enables an output's gates: RUN_NODE when every latch covers it, its own
    product of the covering latches' run signals otherwise, None when no latch covers it.  An
    output with an EN input (loop.enables) always gets its own node: that
    product times the EN signal (enable_lines)."""
    covering = [p for p in loop.latches() if output in p["outputs"]]
    if output in loop.enables:
        return node(f"enable.run.{output}")
    if not covering:
        return None
    if len(covering) == len(loop.latches()):
        return RUN_NODE
    return node(f"protection.run.{output}")


def enable_holds(loop: Loop) -> dict[str, list[str]]:
    """Controller block -> the EN signals that reset it (control.codegen.enable_holds): a PI, a
    compensator or a soft-start ramp whose every path ends at outputs with an EN input is held at
    rest while all of them are disabled, so a converter enabled later starts from rest and ramps up
    again.  A block on a loop inside the controller (a phase-locked loop) keeps running: it does
    not wind up against a stopped plant, and it has to be locked before the converter it times is
    enabled."""
    if not loop.enables:
        return {}
    from .control.codegen import enable_holds as holds_of
    return holds_of(loop.plan, list(loop.outputs))


def hold_terms(loop: Loop) -> dict[str, list[tuple[tuple[str, ...], str | None]]]:
    """Controller block -> what stops each output it serves: one (latches covering the output,
    its EN signal or None) per distinct way.  The block runs while any of them runs (the largest
    of their run levels) and is cleared while all are stopped.

    So a latch on module 1 only (protection ``outputs``) clears module 1's current loop but not
    the voltage loop or the soft-start ramp the other modules still use; a latch on every output
    clears every integrator, as before.  The EN part counts only for a block enable_holds resets
    (a block on a loop inside the controller, or one feeding an EN, is held by its latches
    alone); a soft-start ramp is held through its EN, or by its latches when restart_inputs names it.  A PI or compensator that reaches no
    output (it feeds an EN, or only a measurement) is held by every latch."""
    latches = loop.latches()
    en_holds = enable_holds(loop)
    follows = {bid for bid, cfg in loop.inputs.items() if cfg.get("ramp_from") == "enable"}
    if not latches and not en_holds and not follows:
        return {}
    # a rate limiter named in restart_inputs starts again after a trip, EN or not
    restarts = set((loop.protection or {}).get("restart_inputs") or ()) & set(rate_limiters(loop.plan)) if latches else set()
    from .control.codegen import downstream
    kinds = {st.id: st.kind for st in loop.plan.steps}
    every = tuple(p["signal"] for p in latches)
    terms: dict[str, list] = {}
    for sid, (found, _bad) in downstream(loop.plan, list(loop.outputs), loop.enables.values()).items():
        if kinds[sid] not in ("pi", "sos") and sid not in en_holds and sid not in restarts:
            continue
        if not found:
            if latches and kinds[sid] in ("pi", "sos"):
                terms[sid] = [(every, None)]
            continue
        if ways := _ways(loop, found, use_en=sid in en_holds):
            terms[sid] = ways
    if follows:
        # a reference that also restarts by restart_ramp follows only its EN here: the soft restart
        # (SOFT_NODE) is what a trip ramps, over its own time
        ramped = restart_ramped(loop.plan, loop.protection) if (loop.protection or {}).get("restart") else set()
        for bid, ways in followed_ramps(loop).items():
            if bid in follows:
                terms[bid] = sorted({((), en) for _, en in ways}, key=lambda w: w[1]) if bid in ramped else ways
    return terms


def _ways(loop: Loop, found, *, use_en: bool) -> list[tuple[tuple[str, ...], str | None]]:
    """The distinct ways the outputs ``found`` are stopped, one (latches covering the output, its EN or
    None) each; empty when nothing stops one of them, so what serves them always runs."""
    ways = set()
    for o in found:
        cover = tuple(p["signal"] for p in loop.latches() if o in p["outputs"])
        en = loop.enables.get(o) if use_en else None
        if not cover and en is None:
            return []
        ways.add((cover, en))
    # a way stopped by more latches (same EN) never runs when a looser one does not
    ways = {w for w in ways if not any(v != w and v[1] == w[1] and set(v[0]) <= set(w[0]) for v in ways)}
    return sorted(ways, key=lambda w: (w[0], w[1] or ""))


def enable_ramp_lines(bid: str, ramp: float, hold: str) -> list[str]:
    """The 0..1 rise of a fixed input whose ramp counts from the enable (node ``cl_<input>__rise``):
    a rate limiter fed with 1, held at 0 while node ``hold`` (hold_lines) is 0."""
    from .control.functions import spice_state_lines
    rise = f"{node(bid)}__rise"
    return [f"* {bid}: rises over {_g(ramp)} s from each enable",
            *spice_state_lines("ratelimit", {"x": "1"}, {"rise": 1 / ramp, "fall": HOLD_RATE, "initial": 0.0},
                               f"{rise}_mem", rise, LATCH_TAU, hold=hold)]


def _level(signal: str) -> str:
    return f"min(max(v({node(signal)}), 0), 1)"


def enable_lines(loop: Loop) -> list[str]:
    """Each EN-gated output's run node: its latches' run times its EN signal (the only place
    this node is made; protection_lines leaves these outputs alone)."""
    out = []
    for bid, en in loop.enables.items():
        covering = [p for p in loop.latches() if bid in p["outputs"]]
        factors = [f"({_run_of(p)})" for p in covering] + [_level(en)]
        out.append(f"* {bid}: gates enabled by {en}")
        out.append(f"B{node(f'enable.run.{bid}')} {node(f'enable.run.{bid}')} 0 V = " + "*".join(factors))
    return out


def hold_lines(loop: Loop) -> tuple[dict[str, str], list[str]]:
    """(block -> the 0..1 node that lets it run, the lines making those nodes) from hold_terms:
    RUN_NODE when every latch stops everything the block serves (as before ENs), otherwise one
    node per distinct set of ways, the largest of their run levels."""
    latches = {p["signal"]: p for p in loop.latches()}
    every = tuple(latches)
    held, nodes, out = {}, {}, []
    for sid, ways in hold_terms(loop).items():
        if ways == [(every, None)]:
            held[sid] = RUN_NODE
            continue
        key = tuple(ways)
        if key not in nodes:
            nodes[key] = node(f"hold.{len(nodes) + 1}")
            levels = []
            for cover, en in ways:
                factors = [f"({_run_of(latches[sig])})" for sig in cover] + ([_level(en)] if en else [])
                levels.append("*".join(factors))
            level = _max_all(levels)
            what = "; ".join(f"{'*'.join(cover) or '-'} / {en or '-'}" for cover, en in ways)
            out += [f"* integrators and ramps run while any of these runs (latches / EN): {what}",
                    f"B{nodes[key]} {nodes[key]} 0 V = {level}"]
        held[sid] = nodes[key]
    return held, out


def _max_all(levels: list[str]) -> str:
    """max() of several expressions: ngspice's max takes two arguments."""
    expr = levels[0]
    for lvl in levels[1:]:
        expr = f"max({expr}, {lvl})"
    return expr


def _run_of(p: dict) -> str:
    return f"1 - min(max(v({node(p['signal'] + '.state')}), 0), 1)"


def logic_step(tr: dict) -> float:
    """The step a self-holding state's time constant is sized for: the run's largest step, or the
    original run's (``logic_step``) in a rerun of it at half the step, so that both runs carry the same
    model and differ only in the step (cross-review of #437)."""
    tr = tr or {}
    return max(tr.get(key) or 0.0 for key in ("logic_step", "max_step", "fine_max_step"))


def logic_tau(tr: dict) -> float:
    """A self-holding state's settling time constant: LATCH_TAU, or LOGIC_STEPS of logic_step."""
    return max(LATCH_TAU, LOGIC_STEPS * logic_step(tr))


def protection_lines(loop: Loop, probe_exprs: dict[str, str], tr: dict) -> list[str]:
    """Trip comparators, latches, reset buttons and hiccup timers as behavioural sources.

    The latch state q (on a 1 F capacitor) relaxes with LATCH_TAU towards 1
    while the filtered measurement is above trip or q is already above one
    half, and towards 0 while the reset is active: a set-reset latch
    whose reset wins.  The reset is the operator's button, or with
    ``auto_retry_delay`` a fault timer that counts 1 V/s while the latch is
    set and resets it at the delay (the timer then empties at once, so a
    fault that is still there trips again and the next retry is a whole
    delay later).  ``cl_protection__run`` = the product of 1 - q of every
    latch enables the outputs and lets the integrators run.  A
    cycle-by-cycle limit only gets its measurement here; its per-switch
    latches sit by the modulators (cycle_lines).
    """
    prot = loop.protection
    out = []
    for p in prot["items"]:
        out += _sense_lines(p, probe_exprs, tr)
        if p["mode"] != "latch":
            continue
        sense, state, reset = (node(f"{p['signal']}.{part}") for part in ("sense", "state", "reset"))
        press_node = reset + "__press" if p["retry"] else reset
        if p["press"]:
            # a press is a 0 -> 1 -> 0 pulse with edges a hundredth of its width
            edge, pts = p["width"] / 100, ["0 0"]
            for t in p["press"]:
                pts += [f"{_g(t)} 0", f"{_g(t + edge)} 1", f"{_g(t + p['width'])} 1", f"{_g(t + p['width'] + edge)} 0"]
            out.append(f"V{press_node} {press_node} 0 PWL({' '.join(pts)})")
        elif not p["retry"]:
            out.append(f"V{reset} {reset} 0 DC 0")
        if p["retry"]:
            timer = node(f"{p['signal']}.timer")
            expired = f"(v({timer}) > {_g(p['retry'])} ? 1 : 0)"
            out += [f"* {p['signal']}: retries {_g(p['retry'])} s after it trips (hiccup timer)",
                    f"C{timer} {timer} 0 1 IC=0", f"R{timer} {timer} 0 1e12",
                    f"B{timer} 0 {timer} I = (v({state}) > 0.5 ? 1 : -{_g(RETRY_DISCHARGE)}*v({timer}))",
                    f"B{reset} {reset} 0 V = " + (f"max(v({press_node}), {expired})" if p["press"] else expired)]
        target = (f"(v({reset}) > 0.5 ? 0 : ((v({sense}) > {_g(p['trip'])}) || (v({state}) > 0.5) ? 1 : 0))")
        rate = f"({target} - v({state}))/{_g(LATCH_TAU)}"
        if logic_tau(tr) > LATCH_TAU:
            # trip and reset move the latch at LATCH_TAU; only its self-hold waits for logic_tau (as a latch block)
            rate = (f"(v({reset}) > 0.5 ? -v({state})/{_g(LATCH_TAU)} : (v({sense}) > {_g(p['trip'])} ? "
                    f"(1 - v({state}))/{_g(LATCH_TAU)} : ((v({state}) > 0.5 ? 1 : 0) - v({state}))/{_g(logic_tau(tr))}))")
        out += [f"C{state} {state} 0 1 IC=0", f"R{state} {state} 0 1e12", f"B{state} 0 {state} I = {rate}"]
    latches = loop.latches()
    if latches:
        out.append(f"B{RUN_NODE} {RUN_NODE} 0 V = " + "*".join(
            _run_of(p) if len(latches) == 1 else f"({_run_of(p)})" for p in latches))
        for bid in loop.outputs:
            run = enable_node(loop, bid)
            if run and run != RUN_NODE and bid not in loop.enables:   # enable_lines makes those
                covering = [p for p in latches if bid in p["outputs"]]
                out.append(f"B{run} {run} 0 V = " + "*".join(f"({_run_of(p)})" for p in covering))
    ramped = prot["restart_inputs"]
    if latches and prot["restart"] and not (ramped and set(ramped) <= set(rate_limiters(loop.plan))):
        # 1 from the start; pulled to 0 while tripped, then climbs back over restart_ramp
        rate = _g(1 / prot["restart"])
        out += [f"C{SOFT_NODE} {SOFT_NODE} 0 1 IC=1", f"R{SOFT_NODE} {SOFT_NODE} 0 1e12",
                # continuous near the top (the last 1 % eases in): a hard stop at 1
                # makes the switching solver chatter there with tiny steps
                f"B{SOFT_NODE} 0 {SOFT_NODE} I = v({RUN_NODE})*{rate}*min(max((1 - v({SOFT_NODE}))*100, 0), 1)"
                f" - (1 - v({RUN_NODE}))*{_g(HOLD_RATE)}*v({SOFT_NODE})"]
    return out


def measured_filter(state: str, raw: str, value: str, tau: float, tr: dict) -> list[str]:
    """A first-order filter (``tau``, s) of a quantity read off the switched circuit, on the node ``state``.

    The state is the voltage of a capacitor, and the solver holds what that capacitor's truncation error amounts to in
    amperes to its absolute current tolerance.  On 1 F with tau 0.3 us, a rounding error of 1e-14 A in the current a
    protection measures becomes 3e-8 A, more than a tight truncation-error factor lets through (spice.DEFAULT_ABSTOL):
    before a converter's release, when the measured current is nothing else, the step went down with no end.  The
    12-28 LLC stopped or crawled at 0.5 ns, on the smaller factor and after it on ngspice's own.  Under a tight factor
    the same equation is therefore written on SMALL_STATE; without one the deck is as it always was."""
    from .spice import NGSPICE_TRTOL
    small = 0 < (tr.get("trtol") or 0) < NGSPICE_TRTOL
    farad, scale = (_g(SMALL_STATE), f"{_g(SMALL_STATE)}*") if small else ("1", "")
    return [f"B{raw} {raw} 0 V = {value}",
            f"C{state} {state} 0 {farad} IC=0", f"R{state} {state} 0 1e12",
            f"B{state} 0 {state} I = {scale}(v({raw}) - v({state}))/{_g(tau)}"]


def _sense_lines(p: dict, probe_exprs: dict[str, str], tr: dict) -> list[str]:
    """A protection's measurement: the sum of its probes, through its first-order filter; with ``combine`` any
    the largest of them, each through a filter of its own."""
    sense = node(f"{p['signal']}.sense")
    if p["combine"] == "any":
        return _any_lines(p, sense, probe_exprs, tr)
    total = " + ".join(f"({probe_exprs[name]})" for name in p["sense"])
    if p["mode"] == "latch":
        out = [f"* {p['signal']}: trip when the sum of {', '.join(p['sense'])} (filtered {_g(p['filter'])} s) "
               f"exceeds {_g(p['trip'])}; latched until " + ("it retries" if p["retry"] and not p["press"] else
                                                              "the reset button or its retry" if p["retry"] else
                                                              "the reset button")]
        if p["signal"] == "protection" and not p["retry"]:
            # the deck written before several protections existed
            out = [f"* protection: trip when the sum of {', '.join(p['sense'])} (filtered {_g(p['filter'])} s) "
                   f"exceeds {_g(p['trip'])}; latched until the reset button"]
    else:
        out = [f"* {p['signal']}: cycle-by-cycle limit when the sum of {', '.join(p['sense'])} "
               f"(filtered {_g(p['filter'])} s) exceeds {_g(p['trip'])}; no latch"]
    if p["filter"] > 0:
        out += measured_filter(sense, sense + "__m", total, p["filter"], tr)
    else:
        out.append(f"B{sense} {sense} 0 V = {total}")
    return out


def _any_lines(p: dict, sense: str, probe_exprs: dict[str, str], tr: dict) -> list[str]:
    """``combine`` any: every channel through its own filter, the largest compared with the trip level."""
    what = "latched trip" if p["mode"] == "latch" else "cycle-by-cycle limit"
    out = [f"* {p['signal']}: {what} when any of {', '.join(p['sense'])} (each filtered {_g(p['filter'])} s) "
           f"exceeds {_g(p['trip'])}"]
    channels = []
    for j, name in enumerate(p["sense"], 1):
        if p["filter"] > 0:
            one = f"{sense}__{j}"
            out += measured_filter(one, f"{sense}__m{j}", probe_exprs[name], p["filter"], tr)
            channels.append(f"v({one})")
        else:
            channels.append(f"({probe_exprs[name]})")
    largest = channels[0]
    for other in channels[1:]:
        largest = f"max({largest}, {other})"
    return [*out, f"B{sense} {sense} 0 V = {largest}"]


def cycle_latch(p: dict, name: str) -> str:
    """The node of a cycle-by-cycle limit's latch on one switch (SPICE name)."""
    return node(f"{p['signal']}.cut") + f"__{name.lower()}"


def cycle_blanking(p: dict, val: dict) -> float:
    """Leading-edge blanking of a cycle-by-cycle limit on a switch, as a fraction of its period."""
    blank = p["blanking"] if p["blanking"] is not None else CBC_BLANKING / val["frequency"]
    fraction = blank * val["frequency"]
    if not 0 < fraction < 0.5:
        raise ClosedLoopError(f"{p['signal']}：前沿消隐 {blank:g} s 须为正、短于半个开关周期 {0.5 / val['frequency']:g} s")
    return fraction


def cycle_lines(p: dict, name: str, val: dict) -> list[str]:
    """A cycle-by-cycle limit on one sawtooth-modulated switch: an RS latch set by the
    comparator (sense > trip) and cleared during the leading-edge blanking at the start of
    each carrier period, where the clear wins.  While set it holds the gate off for the
    rest of the period; it settles within the switch's own edge time.

    The latch rests at -CBC_RAIL (clear) or 1 + CBC_RAIL (set), outside the 0..1 the gate
    clamps it to, so the gate's slope is zero where it rests.  At rest its rate is
    (practically) zero: the earlier form pulled it back to 0 with the switch's edge time as
    time constant, and trapezoidal steps far longer than that left it ringing about 0, which
    with a self-hold at one half flipped it with no current at all (a 100 kHz SEPIC at 0.6 A
    against a 10 A trip).  Once past zero, before the gate has moved at all, it holds
    itself set until the blanking: without that the sense falls as soon as the gate starts
    to close and the latch stops part way, with the switch held in its linear region at
    the trip (seen on the 2007 E SEPIC at low line: latch frozen at 0.78, gate at 0.22).

    The blanking, the compare and the self-hold are all smooth (tanh), none a hard step.
    A hard step on the carrier, met while the sense is still above the trip (an
    inductor-current sense at start-up), held ngspice at picosecond steps every period; a
    hard compare on a sense that rings through the trip at turn-on (the 2007 E switch
    current) stalled trapezoidal integration 48 ns into the run.  The compare is full on
    above trip + CBC_BAND and, CBC_BAND below the trip, so weak that sitting there for a
    whole period moves the latch less than a tenth of the way to its threshold."""
    q, sense = cycle_latch(p, name), node(f"{p['signal']}.sense")
    fraction = cycle_blanking(p, val)
    trip = float(p["trip"])
    x = _cut_sharpness(val)
    compare = f"0.5*(1 + tanh({_g(x / (CBC_BAND * trip))}*(v({sense}) - {_g(trip)})))"
    return [f"* {p['signal']} on {name}: off for the rest of the period once the sense exceeds "
            f"{_g(p['trip'])}; cleared during the first {_g(fraction)} of each period (blanking)",
            *_cut_latch(q, compare, f"car_{name}", fraction, val)]


def _cut_sharpness(val: dict) -> float:
    """How far (in tanh units) a cut latch's compare sits from on, one band below its threshold:
    0.5*(1 + tanh(-x)) ~ exp(-2x), so over a period at that rate the latch moves
    (1 + 2*rail)*exp(-2x)/(f*tau), held under a tenth of the rail (cycle_lines)."""
    tau = max((val["rise"] + val["fall"]) / 2, 1e-9)
    return max(0.5 * math.log(10 * (1 + 2 * CBC_RAIL) / (CBC_RAIL * val["frequency"] * tau)), 2.0)


def _cut_latch(q: str, compare: str, carrier: str, fraction: float, val: dict) -> list[str]:
    """The RS latch of a cycle-by-cycle cut (cycle_lines, peak_lines): set by ``compare``, held set
    by itself, cleared while the sawtooth ``carrier`` is below ``fraction`` (clear wins)."""
    tau = max((val["rise"] + val["fall"]) / 2, 1e-9)
    sharp = EDGE_SPAN / (val["frequency"] * tau)
    hold = f"0.5*(1 + tanh({_g(CBC_HOLD)}*v({q})))"
    clear = f"0.5*(1 - tanh({_g(sharp)}*(v({carrier}) - {_g(fraction)})))"
    rate = (f"{clear}*({_g(-CBC_RAIL)} - v({q})) + (1 - {clear})*"
            f"max({compare}, {hold})*({_g(1 + CBC_RAIL)} - v({q}))")
    return [f"C{q} {q} 0 1 IC={_g(-CBC_RAIL)}", f"R{q} {q} 0 1e12",
            f"B{q} 0 {q} I = ({rate})/{_g(tau)}"]


def _peak_fields(cfg: dict, what: str, probes: list[str], sws: list, comp: list, components: dict) -> dict:
    """A peak-current-mode output's own fields, checked (peak_lines)."""
    sense = cfg.get("sense")
    sense = [sense] if isinstance(sense, str) else sense
    if not isinstance(sense, list) or not sense or not all(isinstance(p, str) for p in sense):
        raise ClosedLoopError(f"{what}.sense：峰值电流模式比较的电流，填测量通道名（几个时取和），"
                              "如 \"i_L\" 或开关电流 \"i_S1\"")
    for p in sense:
        if p not in probes:
            raise ClosedLoopError(f"{what}.sense：没有名为 {p!r} 的测量通道；现有 {probes}")
    if cfg.get("slope") is None:
        raise ClosedLoopError(f"{what}.slope：要写斜坡补偿斜率（A/s，按电流折算）：占空比可能超过 50% 时取电感电流"
                              "下降斜率的一半以上（Boost 为 (Uo − Uin)/(2L)），否则次谐波振荡；占空比始终低于 50% 可写 0")
    slope = _num(cfg["slope"], f"{what}.slope")
    if slope < 0:
        raise ClosedLoopError(f"{what}.slope：斜坡补偿斜率（A/s）不能小于 0；占空比可能超过 50% 时取电感电流"
                              "下降斜率的一半以上，否则会次谐波振荡")
    duty = _num(cfg.get("max_duty", PEAK_MAX_DUTY), f"{what}.max_duty")
    if not 0 < duty < 1:
        raise ClosedLoopError(f"{what}.max_duty：最大占空比须在 0 和 1 之间（电流一直到不了指令时，在这里关断）")
    if comp and len(comp) != len(sws):
        raise ClosedLoopError(f"{what}：峰值电流模式的 switches 与 complement 须一一对应（上管、下管）")
    blanking = None
    if cfg.get("blanking") is not None:
        blanking = _num(cfg["blanking"], f"{what}.blanking")
        for sw in sws:
            try:
                f = float(_num((components.get(sw) or {}).get("frequency"), f"{sw}.frequency"))
            except ClosedLoopError:
                continue
            if f > 0 and not 0 < blanking < 0.5 / f:
                raise ClosedLoopError(f"{what}.blanking：前沿消隐时间（秒）须为正、短于半个开关周期 {0.5 / f:g} s")
    labels = cfg.get("sense_labels", {})
    if not isinstance(labels, dict) or not set(labels) <= set(sense) or not all(
            isinstance(v, str) and v.strip() for v in labels.values()):
        raise ClosedLoopError(f"{what}.sense_labels 把 sense 里的测量通道名映射到图上显示的非空文字")
    return {"sense": list(sense), "slope": slope, "max_duty": duty, "blanking": blanking,
            **({"sense_labels": dict(labels)} if labels else {})}


def _hyst_fields(cfg: dict, what: str, probes: list[str], sws: list, comp: list) -> dict:
    """A hysteresis-current-control output's own fields, checked (hysteresis_lines)."""
    sense = cfg.get("sense")
    sense = [sense] if isinstance(sense, str) else sense
    if not isinstance(sense, list) or not sense or len(sense) > 3 or not all(isinstance(p, str) for p in sense):
        raise ClosedLoopError(f"{what}.sense：滞环跟踪的电流，填测量通道名（最多三个，取和），如电感电流 \"i_L\"")
    for p in sense:
        if p not in probes:
            raise ClosedLoopError(f"{what}.sense：没有名为 {p!r} 的测量通道；现有 {probes}")
    band = cfg.get("band")
    if isinstance(band, bool) or not isinstance(band, (int, float)) or not math.isfinite(band) or band <= 0:
        raise ClosedLoopError(f"{what}.band：滞环宽度（A，上下沿之差）须为正数：电流低于指令 − band/2 时开通 "
                              "switches，高于指令 + band/2 时关断；band 越小开关频率越高")
    if comp and len(comp) != len(sws):
        raise ClosedLoopError(f"{what}：滞环电流控制的 switches 与 complement 须一一对应（上管、下管）")
    labels = cfg.get("sense_labels", {})
    if not isinstance(labels, dict) or not set(labels) <= set(sense) or not all(
            isinstance(v, str) and v.strip() for v in labels.values()):
        raise ClosedLoopError(f"{what}.sense_labels 把 sense 里的测量通道名映射到图上显示的非空文字")
    return {"sense": list(sense), "band": float(band), **({"sense_labels": dict(labels)} if labels else {})}


def hysteresis_lines(bid: str, cfg: dict, switches: dict, command: str, enabled: str | None,
                     probe_exprs: dict[str, str], tr: dict, *, native: bool = False) -> list[str]:
    """Hysteresis current control: a comparator with a dead band band wide around the command
    v(command) turns ``switches`` on once the sensed current falls below command − band/2 and off
    once it rises above command + band/2 (complement the other way, dead_time delaying each
    turn-on).  No carrier: the switching frequency follows the band and the converter's slopes.

    The comparator is a Schmitt trigger: a state q moves towards its upper rail while the error
    exceeds the threshold and towards the lower rail otherwise, and the threshold is +band/2 while
    q reads off, −band/2 while it reads on (HYST_STATE_SHARP).  This positive feedback snaps q
    across: a comparator without it (set and reset inputs against a hold) found a steady state with
    the switch half on, the current sitting on the threshold, at a Boost PFC's start-up.  The gate
    reads q through a steeper step (HYST_GATE_SHARP), so wherever the gate is part on the feedback
    is strong; q's time constant makes the gate's 10-90 % edge the switches' mean edge time."""
    sense = node(f"{bid}.hyst.sense")
    total = " + ".join(f"({probe_exprs[name]})" for name in cfg["sense"])
    band = cfg["band"]
    k = HYST_SHARP / band
    error = f"(v({command}) - v({sense}))"
    out = [f"* {bid}: hysteresis current control, {', '.join(cfg['sense'])} kept within "
           f"v({command}) +/- {_g(band / 2)} A",
           f"B{sense} {sense} 0 V = {total}"]
    lows = cfg["complement"] or [None] * len(cfg["switches"])
    for upper, lower in zip(cfg["switches"], lows):
        name, val = switches[upper]
        if lower:
            rise, fall = pair_edge_times(val, switches[lower][1])
            val = {**val, "rise": rise, "fall": fall}
        edge = max((val["rise"] + val["fall"]) / 2, 1e-9)
        tau = edge * HYST_GATE_SHARP / 2.2
        q = node(f"{bid}.hyst.q") + f"__{name.lower()}"
        state = f"0.5*(1 + tanh({_g(HYST_STATE_SHARP)}*(v({q}) - 0.5)))"
        target = f"0.5*(1 + tanh({_g(k)}*({error} - {_g(band / 2)}*(1 - 2*{state}))))"
        rate = f"{target}*({_g(1 + CBC_RAIL)} - v({q})) + (1 - {target})*({_g(-CBC_RAIL)} - v({q}))"
        gate = f"0.5*(1 + tanh({_g(HYST_GATE_SHARP)}*(v({q}) - 0.5)))"
        starts, start = gate_start(name, val["delay"], edge)
        en = f"{start}v({enabled})*" if enabled else start
        out += [f"* {upper}" + (f"/{lower}" if lower else "") + ": on below the band, off above it",
                f"C{q} {q} 0 1 IC={_g(-CBC_RAIL)}", f"R{q} {q} 0 1e12", f"B{q} 0 {q} I = ({rate})/{_g(tau)}",
                *starts]
        if not lower:
            out.append(f"Bctl_{name} ctl_{name} 0 V = {en}{gate}")
            continue
        low_name = switches[lower][0]
        dead = cfg["dead_time"]
        for gate_name, expr in ((name, gate), (low_name, f"(1 - {gate})")):
            raw = f"hy_{gate_name}_raw"
            out.append(f"B{raw} {raw} 0 V = {en}{expr}")
            drive = f"v({raw})"
            if dead:
                timer, drive = dead_time_lines(raw, dead, edge)
                out += timer
            out.append(f"Bctl_{gate_name} ctl_{gate_name} 0 V = {drive}")
    return out


def peak_command_limit(loop: "Loop", bid: str) -> float:
    """The upper limit of a peak-current-mode output's current command: the cycle-by-cycle peak limit."""
    st = next((s for s in loop.plan.steps if s.id == bid), None)
    hi = getattr(st, "hi", None)
    if hi is None or not hi > 0:
        raise ClosedLoopError(f"closed_loop.outputs.{bid}：峰值电流模式的电流指令要有正的上限（环的 limit，如 [0, 5]）："
                              "它就是逐周期的峰值限流，也定比较器的分辨率")
    return float(hi)


DEAD_DISCHARGE = 100      # a dead-time timer empties with time constant dead / (this x ln 2) ...
DEAD_RESET = 4            # ... or the gate's edge / this, whichever is shorter
DEAD_FULL = 1.5           # a dead-time timer stops filling around this ...
DEAD_FULL_SHARP = 10      # ... over a tanh this steep (per volt of the timer)
DEAD_INPUT_SHARP = 50     # the timer starts when the gate crosses 0.5, whatever the shape of its edge


def dead_time_lines(raw: str, dead: float, edge: float) -> tuple[list[str], str]:
    """Delay the turn-on of the 0..1 gate v(raw) by ``dead`` seconds; its turn-off stays immediate.

    Returns (netlist lines, the delayed gate's expression).  A timer capacitor fills at a constant
    1 / (2 x dead) per second from the instant v(raw) crosses 0.5 (a steep step of v(raw)), so from
    empty it crosses 0.5 exactly ``dead`` later.  Around DEAD_FULL a smooth step (tanh) stops the
    filling; it lets the timer creep up only logarithmically, so with a 100 ns dead time it stands
    near 1.9 after 40 us on, 2.0 after 400 us and below 2.5 after a second.  Once v(raw) falls
    back below 0.5 it empties exponentially with time constant dead / (DEAD_DISCHARGE x ln 2) or
    the gate's own edge / DEAD_RESET, whichever is shorter, so a turn-off two gate edges long
    starts the whole dead time again: 1 us dead time, 2 ns edge, off 4 / 6 / 15 ns after 10 us on:
    999 / 1000 / 1000 ns before it turns on again; 100 ns, 5 ns, off 8 / 10 ns after 40 us on:
    99.2 / 100.0 ns.  An uncapped timer kept rising while the gate was on (to 200 after 40 us) and
    a short turn-off left it above 0.5, so the switch turned on again at once (cross-review of
    #400); emptying in a time set by the dead time alone still left a 1 us dead time's timer above
    0.5 after a 15 ns turn-off (second cross-review).  The stop at the top is smooth on purpose: a
    linear pull-back above 1 rang under the trapezoidal rule and made the LLC example at reltol
    1e-5 a hundred times slower.
    The gate is v(raw) capped by a smooth step of the timer at 0.5 whose 10-90 % time is the gate's
    own ``edge``.  Filling at a constant rate and creeping almost flat at the top keep the timer out
    of ngspice's step control (a straight line has no truncation error): a timer that approached 1
    exponentially set the time step for many steps after every turn-on and made a
    hysteresis-controlled buck at reltol 1e-5 ten times slower.  The timer is an ordinary capacitor
    voltage, so a long run continued from a saved state (long_run, continuation) carries the dead
    time across the joint; a delay line (T) cannot be continued because its state is the whole last
    ``dead`` of its input."""
    timer = raw + "_dead"
    # the step's slope at 0.5 is the fill rate 0.5 / dead: 2.197 / (k x 0.5 / dead) = edge
    sharp = min(1000.0, max(20.0, 4.39 * dead / max(edge, 1e-15)))
    fill = _g(0.5 / dead)
    empty = _g(max(DEAD_DISCHARGE * math.log(2) / dead, DEAD_RESET / max(edge, 1e-15)))
    on = f"0.5*(1 + tanh({_g(DEAD_INPUT_SHARP)}*(v({raw}) - 0.5)))"
    full = f"0.5*(1 - tanh({_g(DEAD_FULL_SHARP)}*(v({timer}) - {_g(DEAD_FULL)})))"
    lines = [f"C{timer} {timer} 0 1 IC=0", f"R{timer} {timer} 0 1e12",
             f"B{timer} 0 {timer} I = {on}*{fill}*{full} - (1 - {on})*v({timer})*{empty}"]
    return lines, f"min(max(v({raw}), 0), 0.5*(1 + tanh({_g(sharp)}*(v({timer}) - 0.5))))"


def phase_shift_lines(bid: str, cfg: dict, switches: dict, command: str, enabled: str | None, *,
                      first_pwm_cycles: dict | None = None) -> list[str]:
    """Phase-shift full bridge: both legs are 50 % square waves at the switches' frequency, upper and
    lower switch of a leg complementary (``dead_time`` delaying each turn-on).  The bridge applies
    +-Vin while the two legs differ: the lagging leg (switches[1] / complement[1]) switching starts
    each power transfer, the leading leg (switches[0] / complement[0]) switching ends it, so the
    leading leg's upper switch turns on v(command) x half a period after the lagging leg's (as a
    UCC28950 or UC3875 drives them).  v(command) is the effective duty, clamped to 0..1 (0: no
    transfer, the bridge always freewheels; 1: diagonal switches together, a full square wave).
    The leading leg turns off a switch while the reflected load current flows, so its ZVS is easy;
    the lagging leg switches at the end of a freewheeling interval, on the series (leakage)
    inductance's energy alone, and loses ZVS first at light load or with too long a dead time.

    Each leg is the sign of a sine, sin(wt) for the lagging leg and sin(wt - pi x duty) for the
    leading one, through a tanh step whose 10-90 % time is the switches' mean edge time at the
    zero crossing.  A sine moves smoothly with the duty, so a changing command shifts the leading
    leg's edges without the extra edge a carrier compare gives when the command crosses a reset."""
    (lead_hi, lag_hi), (lead_lo, lag_lo) = cfg["switches"], cfg["complement"]
    name, val = switches[lead_hi]
    group = [switches[sw][1] for sw in (lead_hi, lag_hi, lead_lo, lag_lo)]
    if any(abs(v["frequency"] - val["frequency"]) > 1e-9 * val["frequency"] for v in group):
        raise ClosedLoopError(f"closed_loop.outputs.{bid}：移相全桥四只开关的开关频率要相同")
    if any(abs(v["delay"] - val["delay"]) > 1e-15 for v in group):
        raise ClosedLoopError(f"closed_loop.outputs.{bid}：移相全桥四只开关的起始时刻（delay）要相同")
    w, delay, dead = 2 * math.pi * val["frequency"], val["delay"], cfg["dead_time"]
    edge = max(max((v["rise"] + v["fall"]) / 2 for v in group), 1e-12)
    if dead + MIN_PULSE_EDGES * 2 * edge >= 0.5 / val["frequency"]:
        raise ClosedLoopError(f"closed_loop.outputs.{bid}：移相全桥的死区和边沿过长，半周期内没有足够导通时间")
    sharp = max(PS_MIN_SHARP, EDGE_SPAN / (w * edge))
    duty = f"min(max(v({command}), 0), 1)"
    t = f"(time - {_g(delay)})" if delay else "time"
    starts, start = gate_start(switches[lag_hi][0], delay, edge)
    en = f"{start}v({enabled})*" if enabled else start
    lead, lag = node(f"{bid}.ps.lead"), node(f"{bid}.ps.lag")
    out = [f"* {bid}: phase-shift full bridge at {_g(val['frequency'])} Hz, lagging leg {lag_hi}/{lag_lo}, "
           f"leading leg {lead_hi}/{lead_lo} v({command}) x 180 deg after it (ends each transfer), "
           f"dead time {_g(dead)} s", *starts,
           f"B{lag} {lag} 0 V = 0.5*(1 + tanh({_g(sharp)}*sin({_g(w)}*{t})))",
           f"B{lead} {lead} 0 V = 0.5*(1 + tanh({_g(sharp)}*sin({_g(w)}*{t} - {_g(math.pi)}*{duty})))"]
    for sw, expr in ((lead_hi, f"v({lead})"), (lead_lo, f"(1 - v({lead}))"),
                     (lag_hi, f"v({lag})"), (lag_lo, f"(1 - v({lag}))")):
        gate_name = switches[sw][0]
        if first_pwm_cycles is not None:
            first_pwm_cycles[gate_name.lower()] = (delay, delay + 1 / val["frequency"])
        raw = f"ps_{gate_name}_raw"
        out.append(f"B{raw} {raw} 0 V = {en}{expr}")
        drive = f"v({raw})"
        if dead:
            timer, drive = dead_time_lines(raw, dead, edge)
            out += timer
        out.append(f"Bctl_{gate_name} ctl_{gate_name} 0 V = {drive}")
    return out


def peak_lines(loop: "Loop", bid: str, cfg: dict, switches: dict, command: str, enabled: str | None,
               probe_exprs: dict[str, str], tr: dict, *, native: bool = False,
               first_pwm_cycles: dict | None = None) -> list[str]:
    """Peak current mode: each period a clock sets the RS latch's Q (the switch turns on after
    the leading-edge blanking); the sensed current plus the compensation ramp crossing the
    controller's command resets it (the switch turns off for the rest of the period); at
    ``max_duty`` the switch is cut anyway.  The ramp is ``slope`` A/s from the start of the
    period, so the switch turns off where i + slope*t = i_c.

    The latch is the cycle-by-cycle limit's (_cut_latch, smooth compare and clear), its
    threshold the command v(command) instead of a fixed trip.  With complementary switches
    (a synchronous leg) the lower switch takes the rest of the period; dead_time delays each
    switch's turn-on, as the VCO's legs do."""
    sense = node(f"{bid}.peak.sense")
    total = " + ".join(f"({probe_exprs[name]})" for name in cfg["sense"])
    band = PEAK_BAND * peak_command_limit(loop, bid)
    out = [f"* {bid}: peak current mode, the sum of {', '.join(cfg['sense'])} plus a {_g(cfg['slope'])} A/s ramp "
           f"against the command v({command}); max duty {_g(cfg['max_duty'])}",
           f"B{sense} {sense} 0 V = {total}"]
    lows = cfg["complement"] or [None] * len(cfg["switches"])
    for upper, lower in zip(cfg["switches"], lows):
        name, val = switches[upper]
        if lower:
            rise, fall = pair_edge_times(val, switches[lower][1])
            val = {**val, "rise": rise, "fall": fall}
            from .spice import check_pwm_timing
            check_pwm_timing(upper, val, tr, windowed=not native)
        if first_pwm_cycles is not None:
            for sw in (upper, lower):
                if sw:
                    first_pwm_cycles[switches[sw][0].lower()] = (val["delay"], val["delay"] + 1 / val["frequency"])
        period, edge = 1 / val["frequency"], (val["rise"] + val["fall"]) / 2
        blank = cfg["blanking"] if cfg["blanking"] is not None else CBC_BLANKING * period
        fraction = blank / period
        if not 0 < fraction < 0.5:
            raise ClosedLoopError(f"closed_loop.outputs.{bid}：前沿消隐 {blank:g} s 须为正、短于半个开关周期")
        if cfg["max_duty"] <= fraction + MIN_PULSE_EDGES * edge / period:
            raise ClosedLoopError(f"closed_loop.outputs.{bid}：max_duty 太小，前沿消隐之后放不下一次导通")
        car, q = f"car_{name}", node(f"{bid}.peak.q") + f"__{name.lower()}"
        x = _cut_sharpness(val)
        threshold = f"v({command})" + (f" - {_g(cfg['slope'] * period)}*v({car})" if cfg["slope"] else "")
        compare = f"0.5*(1 + tanh({_g(x / band)}*(v({sense}) - ({threshold}))))"
        sharp = EDGE_SPAN * period / edge
        starts, start = gate_start(name, val["delay"], edge)
        on = f"{start}v({enabled})*" if enabled else start
        core = f"(1 - min(max(v({q}), 0), 1))*0.5*(1 + tanh({_g(sharp)}*({_g(cfg['max_duty'])} - v({car}))))"
        out += [f"* {upper}" + (f"/{lower}" if lower else "") + f": set each period after {_g(fraction)} of it "
                f"(blanking), reset once the current reaches the command",
                sawtooth(f"Vcar_{name} {car}", val, period, edge), *starts,
                *_cut_latch(q, compare, car, fraction, val)]
        if not lower:
            out.append(f"Bctl_{name} ctl_{name} 0 V = {on}{core}")
            continue
        low_name = switches[lower][0]
        dead = cfg["dead_time"]
        for gate_name, expr in ((name, core), (low_name, f"(1 - {core})")):
            raw = f"pk_{gate_name}_raw"
            out.append(f"B{raw} {raw} 0 V = {on}{expr}")
            drive = f"v({raw})"
            if dead:
                timer, drive = dead_time_lines(raw, dead, edge)
                out += timer
            out.append(f"Bctl_{gate_name} ctl_{gate_name} 0 V = {drive}")
    return out


def selector_lines(sel: dict) -> list[str]:
    """Operator's selection keys and the controller's latch of the chosen position.

    The keypad gives two lines: ``selector.code`` (the chosen position, set up
    before the key goes down) and ``selector.button`` (1 while a key is held).
    While the key is held the controller's latch follows the code within
    LATCH_TAU and it holds the position after release, so SEL steps cleanly."""
    button, state, code = node("selector.button"), node("selector.state"), node("selector.code")
    n = sel["positions"]
    out = [f"* selector: {n} positions, starts at {sel['initial']}; a key press latches its position"]
    if sel["press"]:
        edge, keys, codes, last = sel["width"] / 100, ["0 0"], [f"0 {sel['initial']}"], sel["initial"]
        for t, position in sel["press"]:
            keys += [f"{_g(t)} 0", f"{_g(t + edge)} 1", f"{_g(t + sel['width'])} 1",
                     f"{_g(t + sel['width'] + edge)} 0"]
            if position != last:
                ready = t - min(sel["width"] / 2, t / 2)      # code settles while no key is held
                codes += [f"{_g(ready - edge)} {last}", f"{_g(ready)} {position}"]
                last = position
        out += [f"V{button} {button} 0 PWL({' '.join(keys)})", f"V{code} {code} 0 PWL({' '.join(codes)})"]
    else:
        out += [f"V{button} {button} 0 DC 0", f"V{code} {code} 0 DC {sel['initial']}"]
    out += [f"C{state} {state} 0 1 IC={sel['initial']}", f"R{state} {state} 0 1e12",
            f"B{state} 0 {state} I = (v({button}) > 0.5 ? v({code}) - v({state}) : 0)/{_g(LATCH_TAU)}"]
    return out


def pair_edge_times(high, low):
    """The shared carrier takes the slower edge of the two switches in each direction."""
    return max(high["rise"], low["rise"]), max(high["fall"], low["fall"])


def pwm_drives(cfg, switches):
    """Pairwise carrier timing shared by ngspice and both native exporters."""
    if not cfg["complement"]:
        return [(sw, switches[sw], False) for sw in cfg["switches"]]
    drives = []
    for upper, lower in zip(cfg["switches"], cfg["complement"]):
        high, low = switches[upper][1], switches[lower][1]
        rise, fall = pair_edge_times(high, low)
        timing = {"frequency": high["frequency"], "delay": high["delay"], "rise": rise, "fall": fall}
        edge = (timing["rise"] + timing["fall"]) / 2
        if cfg["dead_time"] + MIN_PULSE_EDGES * 2 * edge >= .5 / timing["frequency"]:
            raise ClosedLoopError(f"{upper}/{lower}：PWM 死区和边沿过长，半周期内没有足够导通时间")
        for sw, is_lower in ((upper, False), (lower, True)):
            name, values = switches[sw]
            drives.append((sw, (name, {**values, **timing}), is_lower))
    return drives


def gate_timing(cfg, switches, ts):
    """Shared by ngspice and native export: (edge, dead) after the pulse checks."""
    group = [switches[sw][1] for sw in cfg['switches'] + cfg['complement']]
    edge = max((val['rise'] + val['fall']) / 2 for val in group)
    dead = cfg['dead_time']
    if dead + MIN_PULSE_EDGES * edge >= ts:
        raise ClosedLoopError(f"直接门极输出：死区 {dead:g} s 加 {MIN_PULSE_EDGES} 个开关边沿已不短于一个采样周期 "
                              f"{ts:g} s，一拍宽的门极脉冲会被吞掉；请降低 code.fs、缩短死区或开关边沿")
    return edge, dead


def gate_lines(index, cfg, switches, signal, tr, ts):
    """A sampled 0/1 switch state, held between samples by the control script.

    The held state is filtered with tau = edge / EDGE_SPAN, so each
    command step becomes an exponential gate edge whose 10-90 % time is the
    switch's mean rise/fall time. Both groups start off until the first sample.
    Each group filters its own target, including the complementary target. With
    dead time, each turn-on is delayed and each turn-off starts immediately.
    Gear uses the sampled clock; the default deck uses a dead-time timer (dead_time_lines).
    A switch's own PWM fields are unused.
    """
    edge, dead = gate_timing(cfg, switches, ts)
    if tr['max_step'] > ts / 10:
        raise ClosedLoopError(f"直接门极输出：transient.max_step 须 ≤ 采样周期的 1/10（{ts / 10:g} s），"
                              "门极边沿和死区才有足够积分点")
    prefix = f'cd_gate_{index}'
    enable = prefix + '_enable'
    out = [f'* gate output: held switch state from v({signal}), edges {_g(edge)} s (10-90 %), '
           f'dead time {_g(dead)} s on turn-on, enabled at {_g(ts)} s',
           f'V{enable} {enable} 0 DC 0']
    sampled_dead_time = dead and tr.get('gear_reltol')
    if sampled_dead_time:
        out.append(f'V{prefix}_changed {prefix}_changed 0 DC 0')
    for polarity, members in (('high', cfg['switches']), ('low', cfg['complement'])):
        if not members:
            continue
        raw = prefix + '_' + polarity
        state = raw + '_state'
        target = f'v({signal})' if polarity == 'high' else f'v({enable}) - v({signal})'
        if sampled_dead_time:
            # The digital script records the tick of the last *applied* change.
            # The clock has a corner at tick + dead/Ts; only turn-on waits for it.
            target = f'({target})*(v(cd_sample_tick) >= v({prefix}_changed) + {_g(dead / ts)} ? 1 : 0)'
        # Unit resistance keeps the RC matrix well scaled at nanosecond edges.
        out += [f'B{state} {state}_target 0 V = {target}',
                f'R{state} {state}_target {state} 1',
                f'C{state} {state} 0 {_g(edge / EDGE_SPAN)} IC=0',
                f'B{raw} {raw} 0 V = min(max(v({state}), 0), 1)']
        drive = f'v({raw})'
        if dead and not sampled_dead_time:
            timer, drive = dead_time_lines(raw, dead, edge)
            out += timer
        for sw in members:
            name = switches[sw][0]
            out.append(f'Bctl_{name} ctl_{name} 0 V = {drive}')
    return out


def level_gate_lines(index, cfg, switches, signal):
    """A continuous controller's 0/1 signal straight onto single switches (a bypass contactor,
    an input or precharge switch): on while the signal is above GATE_THRESHOLD (a tanh step
    LEVEL_GATE_SHARP steep, so the target is smooth where the signal crosses).  Each change is
    an exponential gate edge whose 10-90 % time is the switches' mean rise/fall time, as
    gate_lines; a switch's own PWM fields are unused."""
    group = [switches[sw][1] for sw in cfg['switches']]
    edge = max((val['rise'] + val['fall']) / 2 for val in group)
    raw = f'cd_level_{index}'
    out = [f'* gate output: {", ".join(cfg["switches"])} on while v({signal}) > {_g(GATE_THRESHOLD)}, '
           f'edges {_g(edge)} s (10-90 %)',
           f'B{raw} {raw}_target 0 V = 0.5*(1 + tanh({_g(LEVEL_GATE_SHARP)}*(v({signal}) - {_g(GATE_THRESHOLD)})))',
           f'R{raw} {raw}_target {raw} 1',
           f'C{raw} {raw} 0 {_g(edge / EDGE_SPAN)} IC=0']
    for sw in cfg['switches']:
        name = switches[sw][0]
        out.append(f'Bctl_{name} ctl_{name} 0 V = min(max(v({raw}), 0), 1)')
    return out


def vco_lines(index, cfg, switches, signal, tr, enabled=None):
    """One integrated phase for the entire group; transport delays only turn-on.

    The matched lossless line has unity gain and a delay in seconds (ngspice
    manual 6.1). min(raw, delayed) turns off immediately and turns on after
    dead_time, including frequency steps. A phase offset proportional to the
    instantaneous frequency would not preserve this time interval.

    ``enabled`` (a 0..1 node: the EN and the latches covering the output) switches every gate of the
    group off while it is 0, as for the other modulations; the phase keeps running, like a PWM's
    carrier.  A turn-on after it still waits for the dead time.
    """
    group = [switches[sw] for sw in cfg['switches'] + cfg['complement']]
    delay = group[0][1]['delay']
    if any(abs(val['delay'] - delay) > DELAY_MATCH_ULPS * math.ulp(max(val['delay'], delay)) for _, val in group):
        raise ClosedLoopError("同一 VCO 输出的所有开关须使用相同 delay，由共享相位产生互补驱动")
    edge = max(max(val['rise'], val['fall']) for _, val in group)
    fmin, fmax, dead = cfg['frequency_min'], cfg['frequency_max'], cfg['dead_time']
    if dead + MIN_PULSE_EDGES * edge >= .5 / fmax:
        raise ClosedLoopError("VCO：dead_time 和开关边沿过长，最高频率的半周期内没有足够导通时间")
    from .spice import record_step
    if record_step(tr) > 1 / fmax / 50 or tr['max_step'] > (.5 / fmax - dead) / 10:
        raise ClosedLoopError("VCO：时间步长过大；最高频率每周期至少 50 个采样点，导通段至少 10 步")
    from .spice import require_stop
    require_stop(f"vco_{index}", delay + 1 / fmin)
    if delay + 1 / fmin > tr['stop']:
        raise ClosedLoopError("VCO：结束时间须覆盖启动延迟之后至少一个最低频率周期")
    prefix = f'cd_vco_{index}'
    freq, phase = prefix + '_frequency', prefix + '_phase'
    enable = prefix + '_enable'
    out = [f'* VCO: controller Hz clamped to {_g(fmin)}..{_g(fmax)}, shared phase in cycles',
           f'B{freq} {freq} 0 V = {_clamp(f"v({signal})", fmin, fmax)}',
           f'V{enable} {enable} 0 PWL(0 0 ' + (f'{_g(delay)} 0 ' if delay else '') + f'{_g(delay + edge)} 1)',
           f'C{phase} {phase} 0 {_g(1/fmax)} IC=0', f'R{phase} {phase} 0 1e12',
           f'B{phase} 0 {phase} I = v({enable})*v({freq})/{_g(fmax)}']
    wave = f'0.5*(1 + tanh({_g(EDGE_SPAN / (2 * math.pi * edge))}/v({freq})*sin({_g(2 * math.pi)}*v({phase}))))'
    for polarity, members in (('high', cfg['switches']), ('low', cfg['complement'])):
        if not members:
            continue
        raw = prefix + '_' + polarity
        expr = wave if polarity == 'high' else f'1 - ({wave})'
        gate = f'v({enable})*v({enabled})' if enabled else f'v({enable})'
        out.append(f'B{raw} {raw} 0 V = {gate}*({expr})')
        drive = f'v({raw})'
        if dead:
            timer, drive = dead_time_lines(raw, dead, edge)
            out += timer
        for sw in members:
            name = switches[sw][0]
            out.append(f'Bctl_{name} ctl_{name} 0 V = {drive}')
    return out


def modulator(name: str, val: dict, duty: str, label: str, *, triangle=False, dead=0.0,
              low=False, enable: str | None = None, cuts: list[str] | None = None) -> list[str]:
    """PWM from a carrier compare.  Alone, a switch is on from the sawtooth's
    reset until the carrier passes the duty (trailing edge).  In a bridge leg
    the carrier is a triangle (centre-aligned) so both edges are compares: the
    upper switch is on below duty - dead/T, the lower above duty + dead/T,
    giving a nominal ``dead`` gap at constant duty. Continuous duty changes
    affect that gap. A leg's duty is kept MIN_PULSE_EDGES edge times away
    from 0 and 1."""
    period = 1 / val["frequency"]
    edge = (val["rise"] + val["fall"]) / 2
    starts, gate = gate_start(name, val["delay"], edge)
    if enable:
        gate += f"v({enable})*"
    for cut in cuts or ():
        # a cycle-by-cycle limit holds the gate off for the rest of the period
        gate += f"(1 - min(max(v({cut}), 0), 1))*"
    if not triangle:
        sharp = EDGE_SPAN * period / edge
        return [f"* {label}: duty from v({duty}), sawtooth carrier at {_g(val['frequency'])} Hz",
                sawtooth(f"Vcar_{name} car_{name}", val, period, edge), *starts,
                f"Bctl_{name} ctl_{name} 0 V = {gate}0.5*(1 + tanh({_g(sharp)}*(v({duty}) - v(car_{name}))))"]
    sharp = EDGE_SPAN * period / (2 * edge)          # the triangle rises 0..1 in half a period
    margin = dead / period
    # Minimum pulse: keep the duty where each switch's on-time still spans
    # several edge times, as a gate driver's minimum pulse width does; a
    # sliver at the carrier's peak would make diode commutations shorter
    # than the solver can follow.
    lo = leg_duty_span(val["frequency"], val["rise"], val["fall"], dead)
    # the top (carrier_top) lowers the peak to 1 - top/T, keeping the 2/T slopes; the duty stays
    # below it (lo >= MIN_PULSE_EDGES x 2 edges / T > top/T), so every compare is the ideal triangle's
    top = carrier_top(period, edge)
    slope = (period - top) / 2
    clamped = f"min(max(v({duty}), {_g(lo)}), {_g(1 - lo)})"
    compare = (f"v(car_{name}) - {clamped} - {_g(margin)}" if low
               else f"{clamped} - v(car_{name}) - {_g(margin)}")
    return [f"* {label}: {'lower' if low else 'upper'} switch of a leg, duty from v({duty}), "
            f"triangle carrier at {_g(val['frequency'])} Hz, dead time {_g(dead)} s",
            # PULSE, not a repeating PWL: ngspice keeps a repeating PWL's period count as state, and
            # after a rejected time step it now and then reads the wrong corner at a period boundary
            # (a carrier at 0.67 read as 0 for one step: a 0.2 us gate pulse on a shifted leg).  Its
            # peak keeps a top (carrier_top): with a zero one ngspice 42 never falls, and the leg's
            # duty tops out near half of the command (a 24 V -> 15 V buck stuck at 10.9 V).
            f"Vcar_{name} car_{name} 0 PULSE(0 {_g(1 - top / period)} {_g(val['delay'])} {_g(slope)} {_g(slope)} "
            f"{_g(top)} {_g(period)})", *starts,
            f"Bctl_{name} ctl_{name} 0 V = {gate}0.5*(1 + tanh({_g(sharp)}*({compare})))"]


def sawtooth(head: str, val: dict, period: float, edge: float) -> str:
    """A sawtooth carrier source line: a ramp of slope 1/(period - rise) from 0, a flat top of
    carrier_top, and a reset as fast as the switch's rise.  The top lowers the peak instead of
    the slope: a compare below it switches where it did with a 0..1 ramp."""
    top = carrier_top(period, edge)
    ramp = period - val["rise"] - top
    return (f"{head} 0 PULSE(0 {_g(ramp / (period - val['rise']))} {_g(val['delay'])} {_g(ramp)} "
            f"{_g(val['rise'])} {_g(top)} {_g(period)})")


def carrier_top(period: float, edge: float) -> float:
    """The flat top of a carrier PULSE: PLATEAU of the period, and never shorter than the switch's edge.

    Its two corners are two solver breakpoints, and ngspice takes its first step after a breakpoint
    at a tenth of the gap to the next one.  A top of 1e-6 of the period (15 ps at 65 kHz) forced
    1.5 ps steps at every carrier peak; at such steps the rounding of the controller's 1 F state
    capacitors and the inductor currents it reads is as large as the truncation error ngspice
    allows, the step never grew back and the run stopped with "timestep too small" (the generated
    single-phase PFC + three-phase inverter, 12-10: at the first PFC carrier peak, 7.69 us, on
    ngspice 47).  A top of one switch edge keeps the step there no shorter than at a switch edge.
    The carriers keep their slopes (their peak is lowered by the top instead), so a compare at a
    duty below the peak switches at the same instant as before."""
    return max(PLATEAU * period, edge)


def gate_start(name: str, delay: float, edge: float) -> tuple[list[str], str]:
    """A gate that waits for its switch's start delay: (source lines, factor for the gate expression).

    The factor rises 0 -> 1 over one switch edge from ``delay`` on (a PWL source), as the switch's
    own turn-on would.  A hard step written in the gate expression, (time >= delay ? 1 : 0), turned
    a switch on in zero time: on the generated single-phase PFC + three-phase inverter ngspice 47
    stopped with "timestep too small" at the inverter's start delay (0.96 us), and at 2.5 ns with
    the reading tolerance trtol 0.03.  No delay, no factor."""
    if not delay > 0:
        return [], ""
    start = f"cd_start_{name.lower()}"
    rise = max(edge, 1e-9)
    return [f"V{start} {start} 0 PWL(0 0 {_g(delay)} 0 {_g(delay + rise)} 1)"], f"v({start})*"


# A leg whose duty cannot go below this is worth a word in the result: a start-up at a low output voltage asks for less
# (1 % edges and a dead time leave 11 %: a 100 kHz Buck's inductor read 15.8 A there, 7.7 A with 10 ns edges).
NARROW_SPAN = 0.08
DUTY_SPAN_NOTE = "占空比够不到头："


def leg_duty_span(frequency: float, rise: float, fall: float, dead: float) -> float:
    """A bridge leg's duty is kept within [lo, 1 - lo] (pwm_lines): the dead time plus MIN_PULSE_EDGES
    edge times of the shorter switch's on-time.  Controllers that compute a duty use the same span so
    the averaged model and the switched one stop at the same duty."""
    return dead * frequency + MIN_PULSE_EDGES * (rise + fall) * frequency


ENABLED_G, DISABLED_G = 1e5, 1e-6     # S: an enabled averaged leg's midpoint link, and a disabled one
# The enable signal is a settling state (a latch, a hysteresis comparator: LATCH_TAU, or LOGIC_STEPS of the largest
# step), so it falls exponentially and never quite reaches 0.  The leg lets go of its midpoint where the signal passes
# RELEASE_AT, just before the PWM block's EN takes the duty to 0 (functions.LOGIC_THRESHOLD, one half), and takes it
# again just after the duty is back.  With the link proportional to the signal, 1e5 S fell below 1 S only 11 time
# constants later, and for all that time the duty was already 0: the midpoint sat on the lower rail as if the lower
# switch were on (12-30: a 12 to 24 V Boost at 4 A read 45 A after its enable went off, and the energy it took from
# the input held the bus up, 22.3 V and a pass where the switching model reads 21.0 V and a fail).
RELEASE_AT, RELEASE_SHARP = 0.6, 100


def leg_on(enable: str) -> str:
    """1 while an averaged leg is enabled, 0 once released: a smooth step of the enable signal at RELEASE_AT."""
    return f"0.5*(1 + tanh({_g(RELEASE_SHARP)}*(v({enable}) - {_g(RELEASE_AT)})))"


def average_leg(upper: str, duty: str, p: str, mid: str, n: str, enable: str | None = None) -> list[str]:
    """A bridge leg as its switching-period average: the midpoint follows
    duty x the DC link, and the DC link supplies duty x the leg current, so
    power balances.  Dead time, ripple and diode conduction are not modelled.

    With ``enable`` (protection or delayed start), the same 10 uOhm / 1 MOhm
    series impedance sits inside the averaged voltage source (Thevenin form)
    instead of a 1e5 S behavioural conductance link: subtracting two nearly
    equal bus-level node voltages and multiplying by 1e5 S causes catastrophic
    cancellation and Newton-Raphson collapse when a delayed enable turns on
    inside a fast current loop, whereas ``- i(Vavg) / (G_on*on + G_off)`` has
    the exact same V-I law without cancellation and leaves ``Vavg`` directly
    on ``mid`` for current sensing and body-diode freewheeling.  ``on`` is a step
    of the enable signal (leg_on), not the signal itself: a leg that is told to
    stop opens both switches at once, as the switching model's does, and the
    inductor current goes on through the body diodes until it is spent."""
    d = f"min(max(v({duty}), 0), 1)"
    tail = [f"Bdc_{upper} {p} {n} I = {d}*i(Vavg_{upper})"]
    if not enable:
        return [f"* leg of {upper}: averaged over a switching period (closed_loop model average)",
                f"Bavg_{upper} cd_{upper}_avg {n} V = {d}*v({p},{n})",
                f"Vavg_{upper} cd_{upper}_avg {mid} 0"] + tail
    on = leg_on(enable)
    return [f"* leg of {upper}: averaged over a switching period (closed_loop model average)",
            f"Bavg_{upper} cd_{upper}_avg {n} V = {d}*v({p},{n}) - i(Vavg_{upper})/({_g(ENABLED_G)}*{on} + {_g(DISABLED_G)})",
            f"Vavg_{upper} cd_{upper}_avg {mid} 0",
            f"Dlo_{upper} {n} {mid} cd_{upper}_body", f"Dhi_{upper} {mid} {p} cd_{upper}_body",
            f".model cd_{upper}_body D(IS=1e-9 N=1)"] + tail


def validate_sps(cfg, switches, tr):
    """Native and internal export front doors must share timing checks."""
    t = SpsTiming(cfg['frequency'], cfg['phase_min'], cfg['phase_max'], cfg['dead_time'], cfg['samples_per_cycle'])
    group = [switches[sw][1] for sw in cfg['switches'] + cfg['complement']]
    if any(v['delay'] != 0 for v in group):
        raise ClosedLoopError('SPS 使用共享启动：首周期全关断；所有开关 delay 须为 0')
    if any(tr[key] > t.ts + 8*math.ulp(t.ts) for key in ('max_step', 'step')):
        raise ClosedLoopError(f'SPS 时间步长过大：step 和 max_step 均须 ≤ {t.ts:g} s')
    if tr['stop'] < 3 / t.frequency:
        raise ClosedLoopError('SPS 结束时间须覆盖至少三个开关周期（含启动和命令流水延迟）')
    return t
