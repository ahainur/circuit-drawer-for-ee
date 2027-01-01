"""Run the operating cases of a design spec on a circuit and judge every indicator.

The spec (``design_spec``) says what is graded and under which conditions; the
circuit's ``bench`` section says which parts play which role::

    "bench": {
      "input": "Vin",            # V source: dc = the case's input_voltage
      "input_switch": "Q0",      # optional: input_off / input_on open and close it; without one they open
                                 # and close the bench's own contact at the input source's + terminal
                                 # (spice.source_contact): the supply keeps its voltage, nothing flows back
      "load": "Iload",           # I source (output_current, load steps) or R
      "storage": "Csc",          # optional capacitor: storage_voltage, storage_speedup
      "fixtures": ["Ksc"],       # optional: other parts of the test bench itself (the switch that plugs
                                 # the bank in, an extra load and its switch).  Their values and timetables
                                 # are conditions under test; every other switch belongs to the device
      "output_bandwidth_hz": 20e6,   # optional: the measuring bandwidth the problem itself states for the
                                 # output voltage.  The output is then read as recorded, never as its
                                 # mean over a switching period (docs/acceptance/README.md 第四节 2c iv)
      "commands": {"output_frequency": {"input": "w0", "scale": 6.283185307}},
                                 # optional: the case's output_frequency x scale is written to this
                                 # closed_loop input (or "source": a V/I source's dc) before the run
      "probes": {"output_voltage": "v_bus", "input_current": "-i_in",
                 "storage_voltage": "v_sc"}
    }

A current probe on the storage capacitor measures terminal current in the netlist.
An instantaneous limit requires this trace; legacy average estimates can use C dv/dt.
A probe name with a leading "-" is read with the opposite sign (a voltage
source's current is positive from b to a, so a supplying source reads negative).

Each case is a copy of the circuit with the source, load, switch schedule,
storage initial voltage and stop time set from the spec, simulated with the
built-in ngspice and measured from its waveforms.  Nothing is written back to
the circuit.  Results are a rough check, as the spec's verification routes say.
"""
from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from copy import copy
import copy as copy_module
import csv
import gzip
from functools import partial
import json
import math
import shutil
import time
from pathlib import Path

from . import background, bench_items, design_margin, design_spec, spec_evidence, spice, waveform_readout
from .layout import Layout
from .pipeline import LayoutRejected

BENCH_KEYS = {"input", "input_switch", "load", "storage", "fixtures", "probes", "commands", "note", "output_bandwidth_hz"}
# condition fields a bench command can carry to the circuit: without one the field only labels the reading
COMMAND_FIELDS = ("output_frequency",)
COMMAND_KEYS = {"input", "source", "scale"}
# indicators read over whole measured fundamental cycles: (port, reading)
AC_READINGS = {"output_frequency": ("output", "frequency"), "thd_output_voltage": ("output", "thd"),
               "thd_input_current": ("input", "thd"), "power_factor": ("input", "power_factor")}
PROBE_ROLES = ("output_voltage", "input_current", "input_voltage", "input_state", "output_current",
               "storage_voltage", "storage_current")
END_FRACTION = 0.1        # "end" window: the last tenth of the case
SETTLE_FRACTION = 0.2     # default start-up left out when no event comes earlier; a start-up longer than it: _start_up_rule
TAIL_FRACTION = 0.25      # time kept after the last event when no duration is given
MIN_TAIL = 5e-3
EDGE = 1e-6               # source / load step transition
STATUS_TEXT = {"pass": "合格", "fail": "不合格", "open": "未判定"}
# the direction of a storage current probe is read from the bank's own voltage (charging_direction): the
# fitted slope times the capacitance is +1 or -1 on an ideal bank.  A factor of two either way leaves room
# for a bank that is not ideal; anything further off is not this bank's voltage and decides nothing
BANK_POLARITY_NOISE_V = 1e-6  # allow one microvolt of solver noise near zero charge
# What an efficiency read off the batch run lacks (README 第四节 4c): see design_margin.CONDUCTION_ONLY_NOTE
CONDUCTION_ONLY_NOTE = design_margin.CONDUCTION_ONLY_NOTE
DIRECTION_BAND = (0.5, 2.0)
DIRECTION_FIT = 0.9       # share of the voltage's movement the fit must explain
DIRECTION_MIN_RMS = 0.05  # of the limit: an rms current below it over the record says nothing about direction
CASE_TIMEOUT = 600        # s: the longest wait of each solver run when neither the caller nor the table sets a total


class SpecRunError(ValueError):
    pass


def _three_names(names):
    return (isinstance(names, list) and len(names) == 3 and all(isinstance(n, str) and n for n in names)
            and len({n.lstrip("-") for n in names}) == 3)


# ---- the bench ------------------------------------------------------------------
def bench_of(layout: Layout, raw=None) -> dict:
    raw = layout.extra.get("bench") if raw is None else raw
    kinds = {e.id: e.kind for e in layout.elements}
    if not isinstance(raw, dict):
        sources = [i for i, k in kinds.items() if k in ("V", "vac")]
        loads = [i for i, k in kinds.items() if k in ("I", "R")]
        raise SpecRunError("图纸缺少 bench（测试台）：写明输入源 input、负载 load 和测量通道 probes，"
                           f"例如输入源可选 {sources}，负载可选 {loads}")
    for key in sorted(set(raw) - BENCH_KEYS):
        raise SpecRunError(f"bench.{key} 不是已知字段，可用 {sorted(BENCH_KEYS)}")
    want = {"input": ("V", "vac"), "input_switch": spice.PWM_SWITCHES, "load": ("I", "R"), "storage": ("C",)}
    for key, allowed in want.items():
        if key not in raw:
            if key in ("input", "load"):
                raise SpecRunError(f"bench 需要 {key}")
            continue
        if key == "load" and isinstance(raw[key], list):
            if not _three_names(raw[key]) or any(kinds.get(n) != "R" for n in raw[key]):
                raise SpecRunError("bench.load 的三相负载须为三个不同的电阻元件 ID")
        elif not isinstance(raw[key], str) or kinds.get(raw[key]) not in allowed:
            raise SpecRunError(f"bench.{key} 应为图中的 {'／'.join(allowed)} 元件，{raw[key]!r} 不是")
    if "fixtures" in raw:
        _check_fixtures(layout, raw, kinds)
    stated = raw.get("output_bandwidth_hz")
    if stated is not None and (type(stated) not in (int, float) or not math.isfinite(stated) or stated <= 0):
        raise SpecRunError("bench.output_bandwidth_hz 写题目原文规定的输出电压测量带宽（Hz，正数），例如 20e6；题目没规定就不写")
    probes = raw.get("probes")
    names = {p.get("name") for p in (layout.extra.get("simulation") or {}).get("probes", []) if isinstance(p, dict)}
    if not isinstance(probes, dict) or "output_voltage" not in probes:
        raise SpecRunError(f"bench.probes 至少写 output_voltage（输出电压测量通道），可选 {sorted(names)}")
    for role, name in probes.items():
        if role not in PROBE_ROLES:
            raise SpecRunError(f"bench.probes.{role} 不是已知用途，可用 {list(PROBE_ROLES)}")
        if isinstance(name, list) and role in ("output_voltage", "output_current") and _three_names(name):
            if all(n.lstrip("-") in names for n in name):
                continue
        if not isinstance(name, str) or name.lstrip("-") not in names:
            raise SpecRunError(f"bench.probes.{role} 应为测量通道名（可加前缀 - 取反），可选 {sorted(names)}")
    _check_commands(layout, raw.get("commands"), kinds)
    if switch := raw.get("input_switch"):
        drives = [p["name"] for p in (layout.extra.get("simulation") or {}).get("probes", [])
                  if p.get("kind") == "drive" and p.get("element") == switch]
        if len(drives) == 1 and "input_state" not in probes:
            return {**raw, "probes": {**probes, "input_state": drives[0]}}
    return raw


MEASURED_LOAD_PROBE = "i_load_measured"


def measured_load(layout: Layout, bench: dict) -> tuple[Layout, dict]:
    """An electronic load with a low-voltage limit (an I source with ``vmin``) draws less than its set
    current once its terminal voltage falls below vmin.  Without an output-current channel the batch
    table used to take the set current as measured (review of #353: 1 A set, 0.5 A drawn at 1 V,
    judged 1.00 +- 0.05 A passed).  Such a load gets a current probe of its own branch, mapped as the
    output current; every other circuit is left as it was."""
    lid = bench.get("load")
    if not isinstance(lid, str) or "output_current" in (bench.get("probes") or {}):
        return layout, bench
    kinds = {e.id: e.kind for e in layout.elements}
    cfg = ((layout.extra.get("simulation") or {}).get("components") or {}).get(lid) or {}
    try:
        limited = kinds.get(lid) == "I" and spice.number(cfg.get("vmin", 0), f"{lid}.vmin") > 0
    except (ValueError, TypeError, spice.SpiceError):
        limited = True        # an unreadable limit is no reason to trust the set value
    if not limited:
        return layout, bench
    table = layout.to_dict()
    probes = table.setdefault("simulation", {}).setdefault("probes", [])
    names = {q.get("name") for q in probes if isinstance(q, dict)}
    name = MEASURED_LOAD_PROBE
    while name in names:
        name += "_"
    probes.append({"name": name, "kind": "current", "element": lid})
    bench = {**bench, "probes": {**bench["probes"], "output_current": name}}
    if isinstance(table.get("bench"), dict):            # the case tables kept with the report say the same
        table["bench"] = {**table["bench"], "probes": dict(bench["probes"])}
    return Layout.from_dict(table), bench


def _check_fixtures(layout: Layout, raw: dict, kinds: dict) -> None:
    """bench.fixtures: parts of the test bench itself.  A part the controller drives is the device's."""
    listed = raw["fixtures"]
    if not isinstance(listed, list) or not all(isinstance(x, str) for x in listed) or len(set(listed)) != len(listed):
        raise SpecRunError("bench.fixtures 应为元件 ID 的列表，写测试台自己的元件（电容组的热插开关、附加负载和它的开关），"
                           "例如 [\"Ksc\"]")
    loop = layout.extra.get("closed_loop") or {}
    driven = {s for out in (loop.get("outputs") or {}).values() if isinstance(out, dict)
              for s in [*out.get("switches", []), *out.get("complement", [])]}
    for eid in listed:
        if eid not in kinds:
            raise SpecRunError(f"bench.fixtures 里的 {eid!r} 不是图中的元件")
        if eid in driven:
            raise SpecRunError(f"bench.fixtures 里的 {eid} 接了控制器输出，是被测装置自己的开关，不能算测试台的元件")


def _set_fixtures(lay: Layout, bench: dict, comps: dict, fixtures: dict) -> None:
    """A condition's own settings of the bench's fixtures (design_spec CASE_FIELDS fixtures), merged into each
    part's simulation settings as a JSON merge patch: a value replaces, a null removes, an object merges.
    Only parts the circuit declares as the bench's own (bench.fixtures) may differ between conditions: any
    other part is the device, and setting it per condition would be a design change.  The case's own fields
    (input, load, storage voltage, the input switch's timetable from events) are applied after these."""
    listed = set(bench.get("fixtures") or [])
    kinds = {e.id: e.kind for e in lay.elements}
    for eid, patch in fixtures.items():
        if eid not in kinds:
            raise SpecRunError(f"工况 fixtures 里的 {eid!r} 不是图中的元件")
        if eid not in listed:
            raise SpecRunError(f"工况 fixtures 里的 {eid} 不在电路的 bench.fixtures 里：只有测试台自己的元件"
                               f"（电容组接入开关、使能源、电容组）能按工况设置；先把它写进 bench.fixtures"
                               f"（现有 {sorted(listed) or '无'}）")
        before = comps.get(eid) or {}
        comps[eid] = cfg = _merge_patch(before, patch)
        if kinds[eid] in spice.PWM_SWITCHES and _scheduled(cfg, eid) and not _scheduled(before, eid):
            # A contact the condition schedules (hot-plugging the bank) switches in spice.STATE_EDGE unless the
            # patch gives its edges, as sim_setup does when a switch turns to a timetable (spice.edges_for_drive):
            # the rise / fall a held or PWM switch carries are not a choice made for the contact.  A stored PWM
            # default of 10 ns kept on it stopped ngspice 47 at the contact (12-08 run of charge A on the 200 us
            # record of the fixed 12-05 project, "timestep too small" at the 0.5 s hot-plug).
            for field in spice.EDGE_FIELDS:
                if field not in patch:
                    cfg.pop(field, None)


def _scheduled(cfg, label) -> bool:
    """A switch switched at listed instants (not PWM, not held on or off)."""
    try:
        points = spice.switch_state(cfg, label) if isinstance(cfg, dict) else None
    except spice.SpiceError:
        return False      # the netlist reports a malformed timetable
    return bool(points) and len(points) > 1


def _merge_patch(target, patch):
    """RFC 7386 JSON merge patch."""
    if not isinstance(patch, dict):
        return copy_module.deepcopy(patch)
    out = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = _merge_patch(out.get(key), value)
    return out


def _check_commands(layout: Layout, commands, kinds: dict) -> None:
    if commands is None:
        return
    example = '{"output_frequency": {"input": "w0", "scale": 6.283185307}}'
    if not isinstance(commands, dict):
        raise SpecRunError(f"bench.commands 应为对象，例如 {example}")
    inputs = (layout.extra.get("closed_loop") or {}).get("inputs") or {}
    constants = sorted(k for k, v in inputs.items() if isinstance(v, dict) and "value" in v)
    for field, command in commands.items():
        where = f"bench.commands.{field}"
        if field not in COMMAND_FIELDS:
            raise SpecRunError(f"{where} 不是可下发的工况量，可用 {list(COMMAND_FIELDS)}")
        if not isinstance(command, dict) or set(command) - COMMAND_KEYS or ("input" in command) == ("source" in command):
            raise SpecRunError(f"{where} 写 input（闭环输入里的定值）或 source（电压源／电流源）之一，可加 scale，例如 {example}")
        scale = command.get("scale", 1)
        if not spec_evidence.number(scale) or scale == 0:
            raise SpecRunError(f"{where}.scale 应为非零数值：写进电路的值 = 工况值 × scale（角频率给定写 6.283185307）")
        if "input" in command and command["input"] not in constants:
            raise SpecRunError(f"{where}.input 应为 closed_loop.inputs 里写了 value 的定值输入，可选 {constants}；"
                               f"{command['input']!r} 不是")
        if "source" in command and kinds.get(command["source"]) not in ("V", "I"):
            raise SpecRunError(f"{where}.source 应为图中的电压源 V 或电流源 I，{command['source']!r} 不是")


# ---- one case -----------------------------------------------------------------
def _g(x: float) -> str:
    return f"{x:.12g}"


def _level_input_capacitors(stored: dict, lay: Layout, sid: str, comps: dict, vin: float, fixtures: dict) -> None:
    """A capacitor charged with the DC input source starts at the case's input voltage, as on a bench where the
    supply has been on (2026-12-11, the parallel_buck template's input capacitor, TASKS 组合检查 f): left at the
    stored source voltage, a 30 V case began with C_in dumping 6 V into the source through its 20 mOhm ESR, 300 A
    at t = 0.  Charged with the source means straight across its two nets, with a stored start value equal to the
    stored source voltage (sign by polarity).  Any other start value is the circuit's or the case's own and stays:
    an empty or part-charged capacitor (a stored 0 V, an inrush to be judged), one with no start value (the old
    default), one the case's fixtures set, 0 V included (review of a475acc9: a 0 V bank judged as precharged
    turned a 132.67 A over-limit case into a 2.90 A pass).  A capacitor behind an input switch, or anywhere else,
    keeps its own start value too; so does one already at the case's voltage, written as it was."""
    nets = lay.netlist
    plus, minus = nets.get(f"{sid}.b"), nets.get(f"{sid}.a")      # spice: V name b a (b is +)
    if not plus or not minus or plus == minus:
        return
    source = stored.get(sid) or {}
    if "dc" not in source:
        return
    charged_to = spice.number(source["dc"], f"{sid}.dc")
    if charged_to == 0:
        return
    for e in lay.elements:
        if e.kind != "C" or "initial" in (fixtures.get(e.id) or {}):
            continue
        a, b = nets.get(f"{e.id}.a"), nets.get(f"{e.id}.b")
        if {a, b} != {plus, minus} or "initial" not in (stored.get(e.id) or {}):
            continue
        sign = 1.0 if a == plus else -1.0                         # spice: C name a b IC = v(a) - v(b)
        if spice.number(stored[e.id]["initial"], f"{e.id}.initial") != sign * charged_to:
            continue
        cfg = comps.setdefault(e.id, {})
        if spice.number(cfg.get("initial", 0), f"{e.id}.initial") != sign * vin:
            cfg["initial"] = _g(sign * vin)


def _load_steps(load, lid, initial, changes, scale, transition):
    """Use the declared transition, or inherit the source's default and matching per-edge overrides."""
    authored = {}
    wave = load.get("wave") or {}
    rise = transition / .8 / scale if transition is not None else EDGE
    if transition is None and wave.get("kind") == "steps":
        rise = spice.number(wave["rise"], lid) / scale
        for at, target, *own in spice.pairs(wave["steps"], f"{lid}.wave.steps", third=True):
            if own:
                key = (spice.number(at, lid), spice.number(target, lid))
                authored[key] = spice.number(own[0], lid)
    steps = []
    for t, level in changes:
        point = [_g(t), _g(level)]
        if (duration := authored.get((float(_g(t * scale)), level))) is not None:
            point.append(_g(duration / scale))
        steps.append(point)
    return {"kind": "steps", "initial": _g(initial), "rise": _g(rise), "steps": steps}


def command_values(bench: dict, values: dict) -> dict:
    """Values sent by a validated bench, also used to reconstruct an efficiency check target."""
    return {field: values[field] * command.get("scale", 1)
            for field, command in (bench.get("commands") or {}).items() if values.get(field) is not None}


def apply_case(layout: Layout, bench: dict, values: dict, spec: dict, *, check_rows: bool = True) -> tuple[Layout, dict]:
    """A copy of the circuit set up for one case, and what the measurement needs to know.  check_rows=False
    skips the solver's output-size limit: for a reader that never runs the case (the energy budget)."""
    lay = Layout.from_dict(layout.to_dict())
    sim = lay.extra.get("simulation")
    if not isinstance(sim, dict):
        raise SpecRunError(spice.NO_SIMULATION)
    comps = sim["components"]
    _set_fixtures(lay, bench, comps, values.get("fixtures") or {})
    tr = (spice.transient_values if check_rows else spice.transient_parameters)(sim["transient"])
    k = float(values.get("storage_speedup", 1))
    events = [(ev["at"] / k, ev) for ev in values.get("events", [])]
    last = events[-1][0] if events else 0.0
    if "duration" in values:
        stop = values["duration"] / k
    elif events:
        stop = last + max(MIN_TAIL, TAIL_FRACTION * last)
    else:
        stop = tr["stop"]
    from .long_run import LimitError, limits, plan
    try:
        if check_rows:
            plan({**tr, "stop": stop}, limits(tr))
    except LimitError as exc:
        raise SpecRunError(f"仿真时长 {stop:g} s：{exc}；储能类长时间工况也可加 storage_speedup（如 1000）") from None
    sim["transient"]["stop"] = _g(stop)
    first = events[0][0] if events else stop
    settle = values["settle"] / k if "settle" in values else min(SETTLE_FRACTION * stop, first)

    # input source and switch
    src = comps.setdefault(bench["input"], {})
    kind = next(e.kind for e in lay.elements if e.id == bench["input"])
    vin = values.get("input_voltage")
    if vin is None:
        vin = spice.number(src.get("dc", 0), f"{bench['input']}.dc")
    # the input source's power-loss contact is the case's own, as its level is: one left in the stored circuit (an
    # earlier case's, saved back) would open the input of a case that has no loss (review of c4e00561)
    src.pop("contact", None)
    if kind == "vac":
        if any(ev["kind"] != "load" for _, ev in events):
            raise SpecRunError("交流输入暂不支持断电／复电／改电压事件；请用输入开关和直流源，或分开写工况")
        wave = dict(src.get("wave") or {"kind": "sine", "offset": "0", "delay": "0", "phase": "0"})
        measure = (spec.get("input", {}).get("voltage") or {}).get("measure", "rms")
        wave["amplitude"] = _g(vin * (math.sqrt(2) if measure in ("rms", "line_rms", "phase_rms") else 1))
        if values.get("input_frequency"):
            wave["frequency"] = _g(values["input_frequency"])
        src["wave"] = wave
    else:
        src["dc"] = _g(vin)
        src.pop("wave", None)
        _level_input_capacitors(layout.extra["simulation"]["components"], lay, bench["input"], comps, vin,
                                values.get("fixtures") or {})
    switch = bench.get("input_switch")
    loop = lay.extra.get("closed_loop") or {}
    driven = {s for out in (loop.get("outputs") or {}).values() if isinstance(out, dict)
              for s in [*out.get("switches", []), *out.get("complement", [])]}
    if switch in driven:
        raise SpecRunError(f"bench.input_switch {switch} 接了控制器输出，不能当输入开关")
    # A power loss opens the input: the bench's input switch, or without one the bench's own contact on the source
    # (spice.source_contact).  The supply keeps its voltage either way and an input_voltage event sets it, on or off
    # (the bench steps: a test switch between the supply and the input, the supply's output left on)
    level, on, schedule, steps = vin, True, [], []
    for t, ev in events:
        if ev["kind"] in ("input_off", "input_on"):
            want = ev["kind"] == "input_on"
            if want == on:
                continue
            on = want
            schedule.append((t, "on" if on else "off"))
        elif ev["kind"] == "input_voltage":
            level = ev["input_voltage"]
            steps.append((t, level))
    contact = None
    if not switch and schedule:
        src["contact"] = {"state": [["0", "on"]] + [[_g(t), s] for t, s in schedule], "edge": _g(EDGE)}
        try:
            points, edge = spice.source_contact(src, bench["input"])
            contact = spice.state_table(points, edge, edge, stop, f"{bench['input']}.contact")
        except spice.SpiceError as exc:
            raise SpecRunError(f"断电／复电事件：{exc}") from None
    if switch:
        cfg = comps.setdefault(switch, {})
        if schedule:
            # unplugging and replugging are the bench's own steps: they take EDGE as an input source step
            # does, whatever edges the stored switch carries (a PWM default of 10 ns left by fill_defaults
            # in a project stored before spice.edges_for_drive stalled ngspice 47 at the contact)
            cfg["state"] = [["0", "on"]] + [[_g(t), s] for t, s in schedule]
            cfg["rise"] = cfg["fall"] = _g(EDGE)
            # and change over that edge as a source step would, not in one jump (spice.TRANSITIONS)
            cfg["transition"] = "continuous"
        elif spice.stated(cfg) or "frequency" not in cfg:
            cfg["state"] = "on"
    if steps:
        if kind == "vac":
            raise SpecRunError("交流输入不能写分段阶跃")
        src["wave"] = {"kind": "steps", "initial": _g(vin), "rise": _g(EDGE),
                       "steps": [[_g(t), _g(v)] for t, v in steps]}
    vin_table = spice.steps_table(src["wave"], bench["input"], stop) if steps else [(0.0, vin), (stop, vin)]

    # load
    bank = isinstance(bench["load"], list)
    lids = bench["load"] if bank else [bench["load"]]
    lid = lids[0]
    output = spec.get("output", {})
    if bank and (output.get("kind") != "ac" or output.get("phases") != 3):
        raise SpecRunError("bench.load 的三个电阻需要三相交流输出")
    lkind = next(e.kind for e in lay.elements if e.id == lid)
    load = comps.setdefault(lid, {})
    iout = values.get("output_current")
    loads = [(t, ev["output_current"]) for t, ev in events if ev["kind"] == "load"]
    if lkind == "I":
        i0 = iout if iout is not None else spice.number(load.get("dc", 0), f"{lid}.dc")
        load["dc"] = _g(i0)
        if loads:
            # The load specification uses the 10–90% interval in real case time.
            # SPICE and the exporters share one linear ramp measured from 0 to 100%.
            transition = values.get("load_transition_10_90_s", (output.get("load") or {}).get("transition_10_90_s"))
            load["wave"] = _load_steps(load, lid, i0, loads, k, transition)
            load_info = ("I", spice.steps_table(load["wave"], lid, stop))
        else:
            load.pop("wave", None)
            load_info = ("I", [(0.0, i0), (stop, i0)])
    else:
        if loads:
            raise SpecRunError(f"负载阶跃需要电流源负载；{lid} 是电阻，请把负载换成电流源 I")
        if iout is not None:
            vout = (spec.get("output", {}).get("voltage") or {}).get("nominal")
            if not vout:
                raise SpecRunError("电阻负载按输出电流设阻值时需要 output.voltage.nominal")
            if iout <= 0:
                raise SpecRunError("按输出电流设置电阻需要正的 output_current")
            resistance = vout / iout
            if bank:
                resistance = design_spec.phase_resistance(output, iout)
            for ref in lids:
                comps.setdefault(ref, {})["value"] = _g(resistance)
        load_info = ("3R" if bank else "R", spice.number(load.get("value"), f"{lid}.value"))

    # storage
    capacitance = None
    if bench.get("storage"):
        cfg = comps.setdefault(bench["storage"], {})
        if "storage_voltage" in values:
            cfg["initial"] = _g(values["storage_voltage"])
        capacitance = spice.number(cfg.get("value"), f"{bench['storage']}.value") / k
        cfg["value"] = _g(capacitance)
    elif k != 1 or "storage_voltage" in values:
        raise SpecRunError("工况写了 storage_voltage 或 storage_speedup，但 bench 没有 storage 电容")
    # commands: a condition value the controller has to be told (the output frequency of an inverter)
    commanded = command_values(bench, values)
    for field, value in commanded.items():
        command = bench["commands"][field]
        if "input" in command:
            loop["inputs"][command["input"]]["value"] = value
        else:
            cfg = comps.setdefault(command["source"], {})
            cfg["dc"] = _g(value)
            cfg.pop("wave", None)
    from .closed_loop import output_model
    outputs = [output_model(gate) for gate in (loop.get("outputs") or {}).values()]
    model = ("average" if "average" in outputs else "switching" if outputs or any(
        e.kind in spice.PWM_SWITCHES and "frequency" in comps.get(e.id, {}) and not spice.stated(comps[e.id])
        for e in lay.elements) else "circuit")
    from .evidence import _switching_hz
    fs = _switching_hz({"simulation": {"components": comps}}) if model == "switching" else None
    return lay, {"k": k, "stop": stop, "settle": settle, "settle_given": "settle" in values,
                 "events": events, "load": load_info, "model": model,
                 "period_s": 1 / fs if fs else None,
                 "input_switch": switch, "input_contact": contact, "output_frequency": values.get("output_frequency"),
                 "steady_since_s": values.get("steady_since_s"), "recorded_transient": tr,
                 "input_frequency": values.get("input_frequency"), "commanded": commanded,
                 "vin": vin_table, "capacitance": capacitance, "spec": spec}


# spice.check_pwm_timing: a switching record holds at least this many points a switching period
RECORD_POINTS_PER_PERIOD = 50


def _g_at_most(x: float, floor: float, floor_text=None) -> str:
    """``x`` written for a deck without exceeding it (_g rounds to 12 digits, sometimes up: 1/(50 x 30 kHz) was
    written 6.66666666667e-07, over the 50-points-a-period limit; review of #468, 阻断项 1), and not
    below ``floor`` (a record step is at least max_step), which is then written as ``floor_text`` if given."""
    for shave in (0.0, 1e-11, 1e-10, 1e-9):
        text = _g(x * (1 - shave))
        if float(text) <= x:
            break
    if float(text) < floor:
        return str(floor_text) if floor_text is not None and float(floor_text) == floor else _g(floor)
    return text


def _clause(message: str) -> str:
    """The first clause of a limit refusal: what is over which limit, without its advice."""
    return message.split("；")[0].split("：")[0]


def _step_that_ends_on_time(values: dict, stop: float) -> str | None:
    """The next finer record step, as written in the table, with which the last row stands at ``stop``; None when the
    step does that already, or for a run with a fine window (which has two steps)."""
    step = values["step"]
    if values.get("fine_start") or not 0 < step < stop:
        return None
    rows = math.floor(stop / step * (1 + 1e-12))          # 1.2 s at 200 ns divides to 5999999.999999999
    if stop - rows * step <= spec_evidence.clock_tol(stop):
        return None
    return repr(stop / (rows + 1))


def prepare_case(lay: Layout, ctx: dict, case, inds: dict, profile, base_dir, *, two_stage: bool = True,
                 extra=(), averaged_step=None) -> tuple:
    """How the batch runs a case laid out by apply_case(check_rows=False): (deck, staged, marks, chosen).

    ``deck``, ``staged`` and ``marks`` are what _two_stage_plan gives (marks not None: the case runs in two
    stages, staged holds the averaged layout, deck and context to run); ``chosen`` the run settings the batch
    picked for this case, in words for its row.  ``lay`` and ``ctx`` are changed in place.

    The caller never has to set run limits to get a case of its spec through (2026-12-11 dry run of
    三模块并联: a 1.2 s steady case on the 100 kHz switching model was refused four times, each time over
    another limit -- a million steps, a million rows, max_steps, 50 points a period -- and two stages never
    started, because the limits were checked before two stages were planned).  In this order:

    0. a record whose last row would stand before the case's end, because its step does not divide the duration,
       is made at the next finer step that does (_step_that_ends_on_time);
    1. a switching record with no fine window coarser than RECORD_POINTS_PER_PERIOD points a period (which
       make_deck refuses) is recorded at that density, when its max_step allows (a record step is at least
       max_step; a max_step too coarse for the switching is the circuit's to change, make_deck says so);
    2. more than the default million steps, every record range within long_run.MAX_ROWS: the steps the case
       needs are set and the run goes in parts (long_run.batch_parts), unless two stages are planned anyway
       (two_stage.plan by its time estimate), which leave max_steps as it was;
    3. still beyond a limit (rows over long_run.MAX_ROWS, steps over the caller's max_steps or the ceiling): a
       switching case runs in two stages, an averaged whole and switching windows (two_stage.py), whatever
       their time estimate; MAX_ROWS itself stays (it bounds the reader's memory and the disk of a run,
       sim-disk-budget 2026-11-30).  A case that cannot run in two stages is refused once, with both what the
       whole run needs and why two stages cannot."""
    from . import long_run
    ctx["line_leg_only"] = line_leg_only(lay.to_dict(), base_dir)
    tr = lay.extra["simulation"]["transient"]
    chosen = []
    values = spice.transient_parameters(tr)
    period = ctx.get("period_s") if ctx.get("model") == "switching" else None
    target = period / RECORD_POINTS_PER_PERIOD if period else None
    # only a record step can be changed here: a max_step itself coarser than the target is the circuit's
    # integration setting, which make_deck refuses with its own advice (review of #468, 阻断项 2)
    if (target and not values.get("fine_start") and values["step"] > target * (1 + 1e-9)
            and values["max_step"] <= target * (1 + 1e-9)):
        written = _g_at_most(target, values["max_step"], tr.get("max_step"))
        step = float(written)
        chosen.append(f"输出间隔 step {_fmt(values['step'], 's')} 对开关模型太粗（每个开关周期至少 "
                      f"{RECORD_POINTS_PER_PERIOD} 点），本工况按 {_fmt(step, 's')} 记录")
        tr["step"] = written
        values = spice.transient_parameters(tr)
        ctx["recorded_transient"] = {**ctx.get("recorded_transient", {}), "step": step}
    if finer := _step_that_ends_on_time(values, ctx["stop"]):
        # 34 ms at 150 ns: the last row stood 0.1 us before the end and every steady reading was left undecided
        # (取样窗在记录范围以外) although the record held it (flyback rehearsal, 2026-12-30)
        chosen.append(f"时长 {_fmt(ctx['stop'], 's')} 不是输出间隔 {_fmt(values['step'], 's')} 的整数倍，最后一行会早于终点，"
                      f"本工况按 {finer} s 记录")
        for key in ("step", "max_step"):
            if key == "step" or values["max_step"] > float(finer):
                tr[key] = finer
        values = spice.transient_parameters(tr)
        ctx["recorded_transient"] = {**ctx.get("recorded_transient", {}), "step": float(finer)}
    steps, whole = long_run.batch_parts(values, long_run.limits(values))
    if whole is None:
        had = tr.get("max_steps")
        if steps:
            tr["max_steps"] = str(steps)
        deck = _deck(lay, profile, base_dir)
        staged, marks = (_two_stage_plan(lay, ctx, deck, case, inds, profile, base_dir, extra, averaged_step)
                         if two_stage else (None, None))
        if marks is None:
            if steps:
                chosen.append(f"约 {steps:,} 个积分步长，超过单次 100 万步，自动分段续跑")
            return _tight_where_read(deck, case, ctx, inds, ctx["spec"]), staged, marks, chosen
        # two stages by their estimate: the whole switching run that set max_steps for does not run (阻断项 3)
        if steps:
            if had is None:
                tr.pop("max_steps", None)
            else:
                tr["max_steps"] = had
            with long_run.caller_plans():
                deck = _deck(lay, profile, base_dir)
        minutes, total = staged.get("switching_estimate_min"), staged.get("switching_steps")
        chosen.append("开关模型整段" + (f"约 {total:,.0f} 个积分步长" if total is not None else "")
                      + (f"（预计 {minutes:g} 分钟）" if minutes is not None else "")
                      + "，自动两段跑：平均模型跑全程，开关模型跑 "
                      + "、".join(f"{a:g}～{b:g} s" for a, b in staged.get("windows", ())))
        return deck, staged, marks, chosen
    need = long_run.needs(values)
    model = "开关模型" if ctx.get("model") == "switching" else ""
    what = (f"仿真时长 {ctx['stop']:g} s：{model}整段约 {need['steps']:,.0f} 个积分步长、记录 {need['rows']:,.0f} 行，"
            f"{_clause(whole)}")
    if ctx.get("model") != "switching" or not two_stage:
        why = ("两段跑已关（two_stage=False）" if ctx.get("model") == "switching" else
               "只有开关模型的工况能两段跑；储能类长时间工况也可加 storage_speedup（如 1000）")
        raise SpecRunError(f"{what}；{why}。缩短这个工况的 duration，或只在读数窗口细记录（fine_start／fine_step）")
    with long_run.caller_plans():
        # the whole switching deck is only estimated and gives the windows their step: it never runs
        deck = _deck(lay, profile, base_dir)
    staged, marks = _two_stage_plan(lay, ctx, deck, case, inds, profile, base_dir, extra, averaged_step,
                                    whole=_clause(whole))
    if marks is None:
        why = (staged or {}).get("why") or "开关桥臂换不成平均模型"
        raise SpecRunError(f"{what}；也不能两段跑：{why}。缩短这个工况的 duration，"
                           "或只在读数窗口细记录（fine_start／fine_step）")
    chosen.append(f"开关模型整段{_clause(whole)}，自动两段跑：平均模型跑全程，开关模型跑 "
                  + "、".join(f"{a:g}～{b:g} s" for a, b in staged["windows"]))
    return deck, staged, marks, chosen


# ---- waveforms ------------------------------------------------------------------
class Wave:
    path = None
    period_from = None      # a half-step record or a switching segment: the record it was made from
    period_s = None         # one switching period of the circuit behind the record
    kept = None             # [from, to] when only a kept window of the record is left (run_budget.trim)
    bandwidth_hz = None     # every channel through a first-order low pass (measure_waveform's bandwidth_hz)

    def __init__(self, path: Path, bench: dict, *, signals=None, window=None):
        """``window``: what will be read; it is taken from the kept windows when the whole record is gone."""
        source = path
        if not path.exists():
            from .run_budget import kept_window, trimmed_note
            if window is not None and (found := kept_window(path, window)):
                source, self.kept = found
            elif note := trimmed_note(path):
                raise SpecRunError(note)
        with (gzip.open(source, "rt", encoding="utf-8", newline="") if self.kept
              else path.open(encoding="utf-8-sig", newline="")) as f:
            reader = csv.reader(f)
            header = next(reader, [])
            if len(set(header)) != len(header):
                raise SpecRunError("波形通道名重复，无法唯一确定测量值")
            selected = list(range(len(header)))
            if signals is not None:
                if not header or header[0] != "time_s":
                    raise SpecRunError("CSV 第一列须为 time_s（秒）")
                selected = [0, *dict.fromkeys(header.index(self.resolve(header[1:], s)) for s in signals)]
            from . import wave_columns
            if self.kept:
                a, b = self.kept
                reader = (row for row in reader if row and a <= float(row[0]) <= b)
            cols = wave_columns.columns(reader, header, selected)
        self.t = cols[0]
        self.columns = {header[j]: col for j, col in zip(selected[1:], cols[1:])}
        self.bench = bench
        self.path = path

    @staticmethod
    def resolve(columns, probe: str) -> str:
        name = probe.lstrip("-").removeprefix(waveform_readout.PERIOD_AVG)
        hit = [name] if name in columns else [c for c in columns if c.rsplit("_", 1)[0] == name]
        if len(hit) != 1:
            raise SpecRunError(f"波形里没有唯一的测量通道 {name}")
        return hit[0]

    def column(self, probe: str) -> list[float]:
        name = self.resolve(self.columns, probe)
        col = self.columns[name]
        if probe.lstrip("-").startswith(waveform_readout.PERIOD_AVG):
            self.may_average(name)
            col = self.period_mean(name)
        elif self.bandwidth_hz:
            done = self.__dict__.setdefault("_limited", {})
            if name not in done:
                done[name] = waveform_readout.low_pass(self.t, col, self.bandwidth_hz)
            col = done[name]
        if probe.startswith("-"):
            from .wave_columns import MappedColumn
            return col.negated() if isinstance(col, MappedColumn) else [-v for v in col]
        return col

    def origin(self) -> tuple[dict | None, float | None]:
        """(the circuit this record was simulated from, its switching frequency)."""
        if "_origin" not in self.__dict__:
            from . import evidence
            source = self.period_from or self.path
            self._origin = evidence.origin(source) if source else (None, None)
        return self._origin

    def may_average(self, name: str) -> None:
        """The mean over a switching period is how the output voltage of a DC supply is judged, and
        nothing else (docs/acceptance/README.md 第四节 2c).  The circuit says which channel that is:
        bench.probes.output_voltage.  Any other voltage (the storage bank's terminals, a switch node)
        is read as recorded: averaged, a bank over its limit read as inside it.  A problem that states
        the bandwidth its output is measured in (bench.output_bandwidth_hz) is read as its text says."""
        bench = self.bench if (self.bench or {}).get("probes") else ((self.origin()[0] or {}).get("bench") or {})
        said = (bench.get("probes") or {}).get("output_voltage") if isinstance(bench, dict) else None
        allowed = {p.lstrip("-") for p in ([said] if isinstance(said, str) else said or []) if isinstance(p, str)}
        prefix = waveform_readout.PERIOD_AVG
        if isinstance(said, list) and len(said) == 3:
            raise SpecRunError(f"{prefix} 只用于直流母线或直流输出；三相输出按题目规定的交流口径读取")
        if not allowed:
            raise SpecRunError(f"{prefix} 只用于电路的输出电压测点，而这份记录的电路查不到 bench.probes.output_voltage"
                               "（不是 simulate_candidate 直接生成的记录，或电路没有写测试台）：无法确认这个通道是直流母线或直流输出电压")
        if name not in allowed and name.rsplit("_", 1)[0] not in allowed:
            raise SpecRunError(f"{prefix} 只用于这个电路的输出电压测点（bench.probes.output_voltage：{'、'.join(sorted(allowed))}）。"
                               f"{name} 不是：储能端电压、开关节点和其他电压按记录的瞬时值读，去掉 {prefix} 前缀")
        if bench.get("output_bandwidth_hz"):
            raise SpecRunError(f"这个电路写明了题目规定的输出电压测量带宽（bench.output_bandwidth_hz = "
                               f"{bench['output_bandwidth_hz']:g} Hz）：输出电压照原文规定的带宽读，不用 {prefix}")

    def period(self) -> float:
        """One switching period of the circuit this record was simulated from."""
        if self.period_s is None:
            fs = self.origin()[1]
            if not fs:
                raise SpecRunError("这份记录是平均模型或查不到开关频率（平均模型按原始读数；需要有来源的开关级记录，"
                                   f"或电路里没有按频率开关的器件），不能用 {waveform_readout.PERIOD_AVG} 按开关周期平均")
            self.period_s = 1 / fs
        return self.period_s

    def period_mean(self, name: str) -> list[float]:
        """A recorded column as its mean over the switching period before each row."""
        done = self.__dict__.setdefault("_smooth", {})
        if name not in done:
            done[name] = waveform_readout.period_mean(self.t, self.columns[name], self.period())
        return done[name]

    def role(self, role: str) -> list[float] | None:
        probe = self.bench.get("probes", {}).get(role)
        return self.column(probe[0] if isinstance(probe, list) else probe) if probe else None

    def traces(self, role):
        probes = self.bench.get("probes", {}).get(role, [])
        return {p: self.column(p) for p in ([probes] if isinstance(probes, str) else probes)}

    def judged(self, role, *, each=False):
        """A DC bus or output voltage as it is judged point by point (docs/acceptance/README.md 第四节 2c): its
        mean over one switching period on the record of a switching model, the record itself otherwise."""
        probes = self.bench.get("probes", {}).get(role) or []
        probes = [probes] if isinstance(probes, str) else probes
        def one(p):
            return self.column(("-" if p.startswith("-") else "") + waveform_readout.PERIOD_AVG + p.lstrip("-")
                               if self.period_s else p)
        if each:
            return {p: one(p) for p in probes}
        return one(probes[0]) if probes else None

    def insert_interpolated(self, i, fraction):
        """Insert a boundary on a private wave view, preserving the recorded columns."""
        def split(values):
            a, b = values[i - 1:i + 1]
            from .wave_columns import MappedColumn
            value = a + fraction * (b - a)
            return values.inserted(i, value) if isinstance(values, MappedColumn) else values[:i] + [value] + values[i:]
        self.t = split(self.t)
        self.columns = {name: split(values) for name, values in self.columns.items()}
        self._smooth = {}

    def index(self, t: float) -> int:
        return min(len(self.t) - 1, bisect_left(self.t, t))


def _mean(t, y, i0, i1):
    if i1 <= i0:
        return y[i0]
    area = math.fsum((y[i] + y[i + 1]) / 2 * (t[i + 1] - t[i]) for i in range(i0, i1))
    return area / (t[i1] - t[i0])


def _moving_abs_max(t, y, i0, i1, span, *, positive=False):
    """Largest |average over span| ending in the window; without span the largest |sample|.
    positive: the largest signed value instead (a current limited in one direction only)."""
    if not span:
        return spec_evidence.current_peak(t, y, i0, i1, 0, positive=positive)
    size = (lambda v: v) if positive else abs
    dt = t[1] - t[0]
    n = max(1, round(span / dt))
    sums = [0.0]
    for v in y:
        sums.append(sums[-1] + v)
    start = max(i0, n)
    if start > i1:
        raise SpecRunError(f"滑动平均时长 {span:g} s 比判定窗口还长")
    j = max(range(start, i1 + 1), key=lambda i: size(sums[i+1] - sums[i+1-n]))
    return size((sums[j+1] - sums[j+1-n]) / n), t[j]


def _positive_bank_voltage(voltage):
    return voltage is not None and len(voltage) > 0 and min(voltage) >= -BANK_POLARITY_NOISE_V and max(voltage) > BANK_POLARITY_NOISE_V


def charging_direction(t, current, voltage, capacitance, limit) -> bool | None:
    """Whether a storage current trace is positive into the bank, as the charging-current limit reads it.

    The bank's own terminal voltage says so.  It is fitted over the whole record as
    U = U0 + a*Q + b*i, with Q the running integral of the trace: for a capacitance C behind a series
    resistance, a is +1/C when the trace is positive into the bank and -1/C when the probe is the other
    way round, and b takes up the resistive drop (which on a short record is as large as the change of
    the capacitor's own voltage, so it may not be left in a).  True or False when a*C is within
    DIRECTION_BAND of +1 or -1 and the fit explains DIRECTION_FIT of the voltage's movement; None when
    it cannot be told: no voltage trace, no capacitance, a bank that sits idle, a voltage that is not
    the bank's own (taken on the far side of a plug-in switch, say)."""
    # This is the positive terminal of a storage bank. Reversing both probes leaves the fitted
    # slope unchanged. A negative bank voltage cannot certify either channel's polarity.
    if not _positive_bank_voltage(voltage) or not capacitance or len(t) < 3 or t[-1] <= t[0]:
        return None
    n = len(t)
    charge = [0.0] * n
    for j in range(1, n):
        charge[j] = charge[j-1] + (current[j] + current[j-1]) / 2 * (t[j] - t[j-1])
    weight = [((t[j] - t[j-1]) if j else 0.0) + ((t[j+1] - t[j]) if j < n - 1 else 0.0) for j in range(n)]
    total = sum(weight)
    mean = lambda y: sum(w * v for w, v in zip(weight, y)) / total
    mq, mi, mu = mean(charge), mean(current), mean(voltage)
    sqq = sqi = sii = squ = siu = suu = 0.0
    for w, q, i, u in zip(weight, charge, current, voltage):
        q, i, u = q - mq, i - mi, u - mu
        sqq += w * q * q; sqi += w * q * i; sii += w * i * i
        squ += w * q * u; siu += w * i * u; suu += w * u * u
    if sii / total + mi * mi < (DIRECTION_MIN_RMS * limit) ** 2 or sqq <= 0 or suu <= 0:
        return None
    det = sqq * sii - sqi * sqi
    if det > 1e-9 * sqq * sii:
        slope, drop = (squ * sii - siu * sqi) / det, (siu * sqq - squ * sqi) / det
    else:                                                    # a steady current: nothing to tell a drop by
        slope, drop = squ / sqq, 0.0
    if (slope * squ + drop * siu) / suu < DIRECTION_FIT:
        return None
    share = slope * capacitance
    low, high = DIRECTION_BAND
    return True if low <= share <= high else False if low <= -share <= high else None


class _Sampled:
    """A known piecewise-linear table read at a record's own instants (indexable like a recorded column)."""

    def __init__(self, t, table):
        self.t, self.table = t, table

    def __getitem__(self, i):
        return _table(self.table, self.t[i])


def _table(points, t):
    j = bisect_left([p[0] for p in points], t)
    if j <= 0:
        return points[0][1]
    if j >= len(points):
        return points[-1][1]
    (ta, ya), (tb, yb) = points[j - 1], points[j]
    return ya if tb == ta else ya + (yb - ya) * (t - ta) / (tb - ta)


def _output_current(w: Wave, ctx: dict) -> list[float]:
    kind, data = ctx["load"]
    if kind == "3R":
        raise SpecRunError("三相线电流需要实测 output_current 通道")
    if kind == "R":
        return [v / data for v in w.role("output_voltage")]
    return [_table(data, t) for t in w.t]


def _verdict(ok, value, unit, basis, *, scaled=False, note=""):
    return {"status": "pass" if ok is True else "fail" if ok is False else "open",
            "value": value, "unit": unit, "basis": basis, "scaled": scaled, "note": note}


def _fmt(x, unit=""):
    if x is None:
        return "—"
    if unit == "s":
        return f"{x * 1e3:.4g} ms" if abs(x) < 1 else f"{x:.4g} s"
    if unit == "":
        return f"{x * 100:.4g}%"
    return f"{x:.4g} {unit}"


def _observed_events(w, ctx, lo, hi, kind, *, cycle=None):
    """Find commanded transitions in a measured drive, voltage or load-current channel."""
    found, missed = [], []
    schedule = ctx["events"]
    for n, (te, ev) in enumerate(schedule):
        end = schedule[n+1][0] if n+1 < len(schedule) else math.inf
        if end <= w.t[lo] or te > w.t[hi]:
            continue
        evkind = ev["kind"]
        if evkind != kind:
            found.append((te, ev))  # keep the other scheduled events as measurement boundaries
            continue
        if evkind in ("input_on", "input_off"):
            y = w.role("input_state")
            threshold = 0.5
            if y is None and ctx.get("input_contact"):
                # the bench's own contact on the source: its 0..1 state at the record's instants, as the drive
                # channel of a drawn input switch records it
                y = _Sampled(w.t, ctx["input_contact"])
            elif y is None and not ctx.get("input_switch"):
                y = w.role("input_voltage")
                threshold = max(v for _, v in ctx["vin"]) / 2
            rising = evkind == "input_on"
        else:
            field = "output_current" if evkind == "load" else "input_voltage"
            y = w.role(field)
            before = (_table(ctx["load"][1], te) if evkind == "load" else _table(ctx["vin"], te))
            target = ev[field]
            if before == target:
                missed.append(te)
                continue
            threshold, rising = (before + target) / 2, target > before
        j0 = max(lo, 1, bisect_left(w.t, te - spec_evidence.clock_tol(ctx["stop"])))
        j1 = min(hi, bisect_left(w.t, end) - 1)
        hit = (spec_evidence.crossing(y, j0, j1, {"level": threshold, "edge": "rising" if rising else "falling"})
               if y is not None else None)
        measured_at = w.t[hit] if hit is not None else None
        if hit is not None and evkind in ("load", "input_voltage") and (cycle or {}).get("event") == evkind:
            # Recovery during a cycle is timed from the *start* of each measured
            # transition, both rising and falling. Its midpoint only identifies the edge.
            measured_at = spec_evidence.edge_onset(w.t, y, j0, hit, te, before, cycle.get("tolerance", 0))
        if measured_at is None:
            missed.append(te)
        else:
            found.append((measured_at, ev))
    return found, missed


def _native_start(ind, ctx, spec):
    name, window = ind["quantity"], ind.get("window")
    if name == "output_ripple":
        if ctx.get("steady_since_s") is not None and ctx["k"] == 1:
            return ctx["steady_since_s"] + waveform_readout.RIPPLE_WAIT
        return max(ctx["settle"], ctx["stop"] - waveform_readout.RIPPLE_DURATION)
    if name in AC_READINGS:
        return ctx["settle"]
    if window == "end":
        return ctx["stop"] * (1 - END_FRACTION)
    if name in ("output_voltage", "output_current") and spec.get("output", {}).get("kind") == "ac":
        return ctx["settle"]
    if name in ("input_current", "storage_current") or name == "efficiency" and window != "end":
        return ctx["settle"]
    if name in ("output_voltage", "output_current", "output_ripple", "efficiency"):
        return ctx["settle"] if window == "all" else ctx["stop"] * (1 - END_FRACTION)
    if name == "storage_voltage" and window == "all":
        return ctx["settle"]  # "all" is the whole record after settle, as for the port voltages
    return 0.


# Start-up, switch-over and protection readings depend on the real prior state (e.g. the current a loop
# winds up while the input is open before a hot plug): a calibrated fast model may screen steady
# items, but these are judged only on a switching model, in real time, continuing from that state.
TRANSIENT_ALWAYS = ("recovery_time", "holdup_time")
TRANSIENT_IF_START_OR_EVENT = ("input_current", "storage_current", "output_voltage", "output_current")


def transient_kind(ind: dict, row: dict, ctx: dict) -> str | None:
    """"启动", "切换／保护" or None (a steady or slow energy reading)."""
    name = ind["quantity"]
    if name in TRANSIENT_ALWAYS:
        return "切换／保护"
    if name not in TRANSIENT_IF_START_OR_EVENT:
        return None
    window = row.get("coverage", {}).get("raw_s")
    if not window or len(window) != 2:
        return None
    a, b = window
    if any(a <= te <= b for te, _ in ctx.get("events", ())):
        return "切换／保护"
    return "启动" if a < ctx["settle"] else None


def apply_transient_rule(ind: dict, row: dict, ctx: dict) -> None:
    """The grading path's model rule: a start-up or switch-over row on unfit evidence stays undecided."""
    issues = transient_issues(ind, row, ctx)
    if issues:
        row["transient_rule"] = {"kind": transient_kind(ind, row, ctx), "issues": issues}
        if row["status"] in ("pass", "fail"):
            row["status"] = "open"
            row["note"] = "，".join(filter(None, [row.get("note", ""), *issues, "不能判定"]))


def transient_issues(ind: dict, row: dict, ctx: dict) -> list[str]:
    kind = transient_kind(ind, row, ctx)
    if kind is None:
        return []
    issues = []
    if ctx["model"] != "switching":
        model = {"average": "平均模型", "circuit": "无开关驱动的电路"}.get(ctx["model"], ctx["model"])
        issues.append(f"{kind}类指标只认开关模型，本工况是{model}")
    if ctx["k"] != 1:
        issues.append(f"{kind}类指标不能用时间压缩（storage_speedup {ctx['k']:g}）")
    coverage = row.get("coverage", {})
    first = coverage.get("record_start_s", coverage.get("raw_s", [0.0])[0])
    if any(te <= first for te, _ in ctx.get("events", ())):
        issues.append(f"{kind}事件发生在记录开头，没有事件前的真实状态；把事件前的阶段（如热插拔前的开路期）一起仿真")
    return issues


# What only a switching model shows (docs/acceptance/README.md 第五节 2g): a verdict on it comes from a switching
# record, and the averaged model only finds the instants to look at.  The whole quantities are
# design_page.SWITCHING_ONLY; the ripple-inclusive instantaneous peak is a way of reading a current or a voltage.
INSTANT_PEAK = "含开关纹波的瞬时峰值"


def line_leg_only(table: dict, base_dir=None) -> bool:
    """Whether the only averaged outputs of a circuit are legs its switching model keeps averaged too
    (model_compare.line_legs: a totem-pole's line-frequency leg): its record shows what a switching one does,
    although apply_case counts any averaged output as the average model."""
    from .closed_loop import output_model
    from .model_compare import line_legs
    outputs = ((table.get("closed_loop") or {}).get("outputs") or {}) if isinstance(table.get("closed_loop"), dict) else {}
    models = {b: output_model(cfg) for b, cfg in outputs.items() if isinstance(cfg, dict)}
    averaged = {b for b, m in models.items() if m == "average"}
    return bool(averaged) and "switching" in models.values() and averaged <= set(line_legs(table, base_dir))


def switching_only(ind: dict, row: dict, ctx: dict, spec: dict, bench: dict | None = None) -> str | None:
    """What this row reads that only a switching model shows, when it was read on an averaged one; else None.

    Not named: the storage voltage (2g does not name it), a DC output voltage judged on its mean over one switching
    period and a current judged that way (bench_items.splits_peak: the averaged waveform is that mean, 第四节 2c iii
    and 第六节 3a), and a circuit without a PWM drive ("circuit": a rectifier shows its own harmonics)."""
    from .design_page import SWITCHING_ONLY
    if ctx.get("model") != "average" or ctx.get("line_leg_only"):
        return None
    name = ind["quantity"]
    if name in SWITCHING_ONLY:
        return design_spec.QUANTITIES[name].label
    req = spec_evidence.rule(spec, ind)
    if req is not None:
        ind = spec_evidence.measurement(ind, req)
    statistic = (row.get("readout") or {}).get("statistic")
    if name in ("input_current", "storage_current"):
        formal = bench_items.mode(spec) == "judge" or ind.get("bench") is False
        return INSTANT_PEAK if formal and not ind.get("average") and statistic not in ("rms", "mean") else None
    if name not in ("output_voltage", "output_current") or statistic not in waveform_readout.POINT_STATISTICS:
        return None
    if name == "output_voltage" and spec.get("output", {}).get("kind") != "ac" and ind.get("average") != 0 and not (
            bench or {}).get("output_bandwidth_hz"):
        return None         # its mean over one switching period
    return INSTANT_PEAK


def _seen_switching(row: dict) -> bool:
    """Whether switching windows read the row whole: every one, at both steps, over the averaged worst instant."""
    return bool(isinstance(row.get("two_stage"), dict) and row["two_stage"].get("complete"))


def switching_note(ind: dict, row: dict, ctx: dict, spec: dict) -> str:
    """Why a row read on the averaged model alone is undecided, and which switching run decides it."""
    from .two_stage import whole_cycles_s
    what = row["switching_only"]
    if ind["quantity"] in AC_READINGS:
        span = whole_cycles_s(ctx)
        need = "稳态里连续的整工频周期" + (f"，至少 {span * 1e3:.4g} ms" if span else "")
    elif ind["quantity"] == "output_ripple":
        need = "稳态里连续 10 ms"
    else:
        at = row.get("witness_s")
        need = f"平均模型读数最大的 {at:.6g} s 前后" if design_spec._number(at) else "平均模型读数最大的时刻前后"
    unread = "，开关短窗也没有读到这一项" if isinstance(row.get("two_stage"), dict) or ctx.get("staged") else ""
    return (f"{what}只认开关模型，本工况是平均模型{unread}，不能判定。要补的开关段：{need}"
            "（close_out 会列出现成的调用；或把控制器桥臂改成 model: switching 重跑这个工况）")


def apply_switching_rule(ind: dict, row: dict, ctx: dict, spec: dict) -> None:
    """The grading path's other model rule (README 第五节 2g): a reading only a switching model shows is no pass on
    the averaged one.  Applied once a row's half-step check and its switching windows are in: a row every window read
    within its limits keeps the verdict it had.  Nothing else moves: a fail stays a fail."""
    if not row.get("switching_only") or row["status"] == "fail" or not design_spec._number(row.get("value")):
        return
    staged = row.get("two_stage") if isinstance(row.get("two_stage"), dict) else {}
    if _seen_switching(row) or staged.get("windows"):
        # read by windows: run_windows has said what they leave open; a pass needs them whole
        if row["status"] == "pass" and not _seen_switching(row):
            row["status"] = "open"
            row["note"] = "，".join(filter(None, [
                row.get("note", ""), f"{row['switching_only']}只认开关模型，开关短窗没有读全（{_left(staged)}），不能判定"]))
        return
    said, note = row.get("note", ""), switching_note(ind, row, ctx, spec)
    row["switching_need"] = note        # what the margin and the results page say it still lacks
    if row["status"] == "pass":
        row.update(status="open", note="，".join(filter(None, [note, said])))
    elif "只认开关模型" not in str(said):
        row["note"] = "，".join(filter(None, [said, note]))


def _left(staged: dict) -> str:
    said = {"error": "有短窗没跑成", "outside": "平均模型读数最靠近限值的时刻不在短窗里"}
    return "、".join(said[t] for t in staged.get("open") or [] if t in said) or "见各短窗的说明"


def judge(ind: dict, w: Wave, ctx: dict, spec: dict, *, figure=None) -> dict:
    row = _judge(ind, w, ctx, spec, figure=figure)
    _start_up_rule(ind, row, w, ctx, spec)
    if figure is not None and "readout" not in row:
        _plot_case_reading(ind, w, ctx, row, figure)
    return row


# docs/acceptance/README.md 第四节 1d (owner 2026-12-24).  The readings of a steady output whose window begins at the
# case's settling time.  Not here: input and storage current peaks (an inrush is what those limits are about), the
# storage voltage (its charging is the test itself), and what has no verdict of its own at the default start:
# efficiency (_steady_efficiency) and ripple (a verdict needs steady_since_s, which sets its window).
START_UP_READINGS = ("output_voltage", "output_current", *AC_READINGS)


def _start_up_rule(ind: dict, row: dict, w: Wave, ctx: dict, spec: dict) -> None:
    """A case without ``settle`` is read from SETTLE_FRACTION of its run on.  When the output's own start-up lasted
    longer and it is what decides the row, the row is undecided and says which ``settle`` to run again with.

    What decides it: the same reading, taken from the end of the start-up on, comes to the other verdict.  So an
    output out of its limits at rest, or one that sags while running, fails as before; a row that only passed
    because the start-up pulled its mean inside the limits is undecided too.  Nothing becomes a pass here, and
    the row keeps its value.  An overshoot past the other limit on the way up is named: the settling time leaves it
    out, so a problem that limits it needs an indicator of its own."""
    if row["value"] is None:
        return
    until = _start_up_end(ind, w, ctx, spec)
    if until is None:
        return
    later = _judge(ind, w, {**ctx, "settle": until, "settle_given": True}, spec, figure=None)
    lower, upper = design_margin.bounds_of(ind)
    if later["value"] is None or _within(row["value"], lower, upper) == _within(later["value"], lower, upper):
        return
    k, unit = ctx["k"], row["unit"]
    settle = _round_up(until * k)
    passed = _within(later["value"], lower, upper)
    past = _overshoot(row, w, lower, upper) if passed else None
    row["start_up"] = {"until_s": until * k, "settle_s": settle, "value": later["value"],
                       "window_s": _row_window(later), "within_limits": passed,
                       **({"overshoot": past} if past is not None else {})}
    why = (f"没填 settle，取样从默认的 {_fmt(ctx['settle'] * k, 's')} 开始，而启动过程到 {_fmt(until * k, 's')} 才结束；"
           f"从那里起按同一口径读到 {_fmt(later['value'], unit)}，{'在限值内' if passed else '超出限值'}，与整段的结论不同："
           f"工况补填 settle（不小于 {settle:g}）后重跑")
    if row["status"] in ("pass", "fail"):
        row["status"] = "open"
        why += "，这次不能判定"
    if not passed:
        why += "。启动结束以后的读数本身超限，补填后会判不合格：先改设计"
    if past is not None:
        why += f"。启动过程里到过 {_fmt(past, unit)}，越过了另一侧限值：题目限制启动过冲的，另列一项来判"
    row["note"] = "，".join(filter(None, [row.get("note", ""), why]))


def _start_up_end(ind, w, ctx, spec) -> float | None:
    """When the start-up inside the default window of this reading was over, or None: a window the case or the problem
    states itself, a start-up that ended before the window, or an output that was not at rest by the case's first
    event (or its end), where nothing shows which part is the start-up."""
    if ctx.get("settle_given", True) or ind["quantity"] not in START_UP_READINGS:
        return None
    req = spec_evidence.rule(spec, ind)
    if req is not None and (spec_evidence.full(req) or "cycle" in req):
        return None
    start = _native_start(ind, ctx, spec)
    until = _output_at_rest(ind, w, ctx, spec)
    if until is None or until <= start or _native_start(ind, {**ctx, "settle": until}, spec) <= start:
        return None
    return until


def _output_at_rest(ind, w, ctx, spec, band=waveform_readout.SETTLED_BAND) -> float | None:
    """When the output voltage and the signal this reading is taken from had both started (waveform_readout.start_up)
    before the case's first event; None when one of them never came to rest.  Where one of them left its working level
    again before the other had started, the start-up was over before that: a sag of the running circuit is in the
    reading whichever signal shows it (review of 66939493: a current that ran within its limits for 12 ms, sagged
    and came back was read from after the sag, because the voltage came back 3 % higher).  An input current is looked
    at from the start of the output on.  An AC signal is followed by its mean square over whole cycles, which moves by
    twice the share (``band``) its root does."""
    name = ind["quantity"]
    own = {"thd_input_current": "input_current", "power_factor": "input_current"}.get(
        name, "output_voltage" if name in AC_READINGS else name)
    until = min((te for te, _ in ctx["events"] if te > 0), default=ctx["stop"])
    found = []
    for role in dict.fromkeys(("output_voltage", own)):
        begin = waveform_readout.last_start(found) if role == "input_current" and found else None
        limits = design_margin.bounds_of(ind) if role == name else (None, None)
        ac = spec.get("input" if role == "input_current" else "output", {}).get("kind") == "ac"
        for y in w.traces(role).values():
            if ac:
                y, levels = array("d", (v * v for v in y)), tuple(None if v is None else v * v for v in limits)
            found.append(waveform_readout.start_up(w.t, y, until, _settling_cycle(ctx, spec), a=begin,
                                                   band=2 * band if ac else band, square=ac, limits=levels if ac else limits))
    return waveform_readout.last_start(found) if found else None


def _ac_voltages(w, ctx, spec) -> dict:
    """What a load or line regulation needs of one AC case: the RMS of every line over whole output cycles from the
    case's settling time on."""
    voltage = spec["output"]["voltage"]["nominal"]
    meter = _port_readout({"quantity": "output_voltage", "target": voltage, "tolerance": 0},
                          w, ctx, spec, [ctx["settle"], ctx["stop"]])
    reading = meter.get("readout", {})
    return {"voltage_rms": {s: d["value"] for s, d in reading.get("channels", {}).items()},
            "output_voltage_end": meter["value"], "voltage_window_s": reading.get("window_s"),
            "end_window_complete": reading.get("statistic") == "rms" and meter["status"] != "open"}


def _ac_voltages_after_start_up(w, ctx, spec, limit: float) -> dict | None:
    """The same from the end of a start-up that lasted into the default window, for a regulation limited to
    ``limit`` of its reference: a quarter of it is all the rest of the start may still take off the voltage."""
    if ctx.get("settle_given", True):
        return None
    until = _output_at_rest({"quantity": "output_voltage"}, w, ctx, spec,
                            min(waveform_readout.SETTLED_BAND, limit / 4))
    if until is None or until <= ctx["settle"]:
        return None
    return {**_ac_voltages(w, {**ctx, "settle": until}, spec), "until_s": until * ctx["k"],
            "settle_s": _round_up(until * ctx["k"])}


def _start_up_sweep(verdict: dict, ind: dict, rows: list[dict], spec: dict) -> None:
    """_start_up_rule for a regulation of AC cases, whose voltages are read from the default start as well."""
    late = {r["id"]: r["after_start_up"] for r in rows if r.get("after_start_up")}
    if verdict["status"] not in ("pass", "fail") or not late:
        return
    later = _regulation(ind, [{**r, **late.get(r["id"], {})} for r in rows], spec)
    if later["status"] not in ("pass", "fail") or later["status"] == verdict["status"]:
        return
    passed = later["status"] == "pass"
    verdict["status"] = "open"
    verdict["start_up"] = {"until_s": max(v["until_s"] for v in late.values()),
                           "settle_s": max(v["settle_s"] for v in late.values()), "value": later["value"],
                           "cases": {case: v["settle_s"] for case, v in late.items()}, "within_limits": passed}
    verdict["note"] = "，".join(filter(None, [verdict["note"], (
        "没填 settle，取样从默认的仿真时长两成处开始，而启动过程还没结束；去掉启动过程按同一口径读到 "
        f"{_fmt(later['value'])}，{'在限值内' if passed else '超出限值'}，与整段的结论不同：工况补填 settle（"
        + "、".join(f"{case} 不小于 {v['settle_s']:g}" for case, v in late.items()) + "）后重跑，这次不能判定"
        + ("" if passed else "。启动结束以后的读数本身超限，补填后会判不合格：先改设计"))]))


def _overshoot(row, w, lower, upper) -> float | None:
    """How far a point-by-point reading went past the limit on the other side of its approach (coming up from below,
    over the upper one), or None.  A reading judged on its mean has no such side."""
    reading = row.get("readout") or {}
    if reading.get("statistic") == "abs_peak":
        return row["value"]         # the largest size: only an overshoot takes it over its limit
    past = []
    for signal, channel in reading.get("channels", {}).items():
        if not (extrema := channel.get("extrema")):
            continue
        first = waveform_readout.at(w.t, w.column(signal), reading["window_s"][0])
        low, high = extrema["min"][1], extrema["max"][1]
        if upper is not None and high > upper and first <= upper:
            past.append(high)
        if lower is not None and low < lower and first >= lower:
            past.append(low)
    return max(past, key=abs, default=None)


def _within(value, lower, upper) -> bool:
    return (lower is None or value >= lower - 1e-12) and (upper is None or value <= upper + 1e-12)


def _round_up(x: float, digits: int = 4) -> float:
    """``x`` to ``digits`` significant digits, never below it: a time to start from."""
    unit = 10.0 ** (math.floor(math.log10(x)) - digits + 1)
    return float(f"{math.ceil(x / unit - 1e-9) * unit:.{digits}g}")


def _plot_case_reading(ind, w, ctx, row, figure):
    """Annotate timed, current-limit and energy readings on their observed channel."""
    from .readout_figure import write_figure
    name = ind["quantity"]
    role = {"charge_time": "storage_voltage", "holdup_time": "output_voltage",
            "recovery_time": "output_voltage", "efficiency": "output_voltage"}.get(name, name)
    if role not in PROBE_ROLES or not (traces := w.traces(role)):
        return
    signal, y = next(iter(traces.items()))
    start = ctx["settle"] if name in ("efficiency", "input_current", "storage_current") else 0.
    if name == "efficiency" and ind.get("window") == "end":
        start = ctx["stop"]*(1-END_FRACTION)
    window = (row.get("observation_window_s") or row.get("coverage", {}).get("raw_s")
              or name == "storage_voltage" and row.get("window_s")
              or [max(w.t[0], start), min(ctx["stop"], w.t[-1])])  # the figure shows the window that was read
    when = row.get("witness_s")
    if window[0] >= window[1] or row["value"] is None and when is None:
        return
    value, unit, metric = row["value"], row["unit"], name
    points = [[when, waveform_readout.at(w.t, y, when)]] if when is not None else []
    if row.get("bench_peak") and when is not None and value is not None:
        points = [[when, value]]        # the one-period mean that was judged, drawn over the raw trace
    lower, upper = ind.get("min"), ind.get("max")
    if name == "storage_voltage":
        metric = "samples"
    elif name in ("storage_current", "input_current") and not ind.get("average"):
        # a charging current read as the largest positive value is drawn with its sign: the discharge
        # spike it leaves out stays below zero on the figure
        metric = "max" if row.get("direction") == "confirmed" else "abs_peak"
    if value is None:  # A timed response never recovered; show the observed rail and its band.
        if "target" not in ind or not points:
            return
        metric, unit, value = "samples", "V", points[0][1]
        lower, upper = ind["target"]-ind["tolerance"], ind["target"]+ind["tolerance"]
    reading = {"statistic": metric, "value": value, "window_s": window, "unit": unit or "1",
               "limits": [lower, upper], "worst_signal": signal, "missing": [row["note"]] if row["status"] == "open" else [],
               "channels": {signal: {"value": value, "points": points, "read_at_s": when if when is not None else window[1]}}}
    write_figure(figure, w.t, y, reading, trace_unit="A" if "current" in role else "V", title=ind.get("id"))
    row["figure"] = reading["figure"]
    row["figure_window_s"] = window


def _judge(ind, w, ctx, spec, *, figure):
    req = spec_evidence.rule(spec, ind)
    if req is None:
        return _measure(ind, w, ctx, spec, figure=figure)
    native = not spec_evidence.full(req)
    start = _native_start(ind, ctx, spec) if native else 0.
    exact_stop = ind["quantity"] == "storage_voltage" and (native or not any(
        key in req for key in ("start", "end", "entry", "while")))
    if "start" in req or "end" in req or "cycle" in req:
        w = copy(w)  # interpolated boundaries belong to this indicator only
    lo, hi, evidence = spec_evidence.observe(req, w, ctx, capture_start=0. if "cycle" in req else start,
                                           exact_stop=exact_stop)
    missing = evidence["missing"]
    cycle_window = evidence.get("cycle_window_s")
    if cycle_window:
        start = cycle_window[0]
    unit = design_spec.QUANTITIES[ind["quantity"]].unit
    if ind["quantity"] in ("output_voltage", "output_current", "output_ripple", "input_current",
                           "storage_current", "efficiency") and not spec_evidence.full(req) and "scope" not in req:
        missing.append("原题的适用取样区间尚未声明")
        lo = None
    if (ind["quantity"] == "storage_current" or ind["quantity"] == "input_current"
            and spec.get("input", {}).get("kind") != "ac") and "average" not in req:
        missing.append("原题的瞬时或滑动平均口径尚未声明")
        lo = None
    conflicts = spec_evidence.metric_issues(req, ind)
    incompatible = req.get("model") in ("switching", "hardware") and req["model"] != evidence["model"]
    if conflicts:
        missing.extend(conflicts)
    if incompatible:
        missing.append(f"原题需要 {req['model']} 证据，当前为 {evidence['model']} 仿真")
    if lo is not None and native:
        # A storage range is read at the exact requested boundary, including the
        # interpolated value. Keep its left bracket until the shared readout clips it.
        first = bisect_right(w.t, start) - 1 if ind["quantity"] == "storage_voltage" else bisect_left(w.t, start)
        lo = max(lo, first)
        if lo > hi:
            missing.append("记录没有覆盖指标的实际取样窗口")
            for field in ("raw_s", "equivalent_s", "samples"):
                evidence.pop(field, None)
            lo = None
        else:
            evidence.update(raw_s=[w.t[lo], w.t[hi]], equivalent_s=[w.t[lo]*ctx["k"], w.t[hi]*ctx["k"]],
                            samples=hi-lo+1)
    if lo is None or conflicts:
        row = _verdict(None, None, unit, "原题条件尚无可判定的记录")
    else:
        effective = spec_evidence.measurement(ind, req)
        bounds = (lo, hi)
        measured_ctx = ctx
        if ind["quantity"] in ("recovery_time", "holdup_time") or ind.get("after"):
            kind = ind.get("after") or ("input_off" if ind["quantity"] == "holdup_time" else
                                        next((ev["kind"] for _, ev in ctx["events"]), None))
            events, missed = _observed_events(w, ctx, lo, hi, kind, cycle=req.get("cycle"))
            evidence["events"] = [te for te, ev in events if ev["kind"] == kind]
            if missed or not evidence["events"]:
                missing.append(f"{kind} 的指令未在测量通道上全部观察到")
            measured_ctx = {**ctx, "events": events}
        try:
            if "events" in evidence and not evidence["events"]:
                raise SpecRunError("缺少实际事件起点")
            reading_window = cycle_window or ([start, ctx["stop"]] if exact_stop else None)
            row = _measure(effective, w, measured_ctx, spec, bounds=bounds, req=req, figure=figure,
                           reading_window=reading_window)
        except SpecRunError as exc:
            row = _verdict(None, None, unit, "", note=str(exc))
        # A pointwise limit or an observed excessive ripple already has a counterexample.
        # Means, efficiencies and RMS can still change when the missing segment is added.
        witness = (row["status"] == "fail" and "witness_s" in row and ind["quantity"] in
                   ("output_voltage", "output_current", "output_ripple", "input_current", "storage_current",
                    "storage_voltage", "holdup_time", "recovery_time") and req.get("statistic", "samples") == "samples"
                   and row.get("readout", {}).get("statistic") not in ("rms", "mean"))
        incomplete_stimulus = evidence.get("verified_cycles", 0) < evidence.get("required_cycles", 0)
        if incompatible or incomplete_stimulus or (missing and not witness):
            row["status"] = "open"
    if reading := row.get("readout"):
        if window := reading.get("window_s"):
            evidence.update(raw_s=window, equivalent_s=[v*ctx["k"] for v in window], samples=reading["samples"])
        missing.extend(reading["missing"])
    if missing:
        row["note"] = "，".join(dict.fromkeys(filter(None, [*row["note"].split("，"), *missing])))
    return {**row, "requirement": req["text"], "coverage": evidence}


def _reading_verdict(reading, basis):
    status = reading["status"]
    row = _verdict({"pass": True, "fail": False, "open": None}[status], reading["value"], reading["unit"],
                   basis, note="，".join(reading["missing"]))
    row["readout"] = reading
    if reading.get("figure"):
        row["figure"] = reading["figure"]
    channel = reading["channels"].get(reading.get("worst_signal"), {})
    if points := channel.get("points"):
        row["witness_s"] = max(p[0] for p in points)
        if reading["statistic"] == "ripple_vpp":
            row["extrema_s"] = [p[0] for p in points]
    return row


PERIOD_BASIS = "，按一个开关周期的滑动平均判"


def _instant(w, columns, a, b) -> str:
    """The record's own extremes in the window: not judged, kept for the voltage rating of the parts."""
    i0, i1 = bisect_left(w.t, a), max(bisect_left(w.t, a), bisect_right(w.t, b) - 1)
    values = [v for col in columns for v in col[i0:i1 + 1]]
    return (f"瞬时最低 {min(values):.4g} V、最高 {max(values):.4g} V（比一个开关周期 {w.period_s * 1e6:.4g} µs 窄的尖峰不计入判定，"
            "只用来核对接在母线上的器件耐压）")


def port_statistic(ind, spec, req=None):
    name = ind["quantity"]
    port = spec.get("input" if name == "input_current" else "output", {})
    ac = port.get("kind") == "ac"
    electrical = "voltage" if name in ("output_voltage", "output_ripple") else "current"
    mode = (port.get(electrical) or {}).get("measure", "rms" if ac else "dc")
    statistic = (req or {}).get("statistic", ind.get("statistic"))
    if not statistic:
        if name == "output_ripple":
            statistic = "ripple_vpp"
        elif mode.endswith("rms"):
            statistic = "rms"
        elif mode == "peak":
            statistic = "abs_peak"
        elif req and spec_evidence.full(req) or name == "output_voltage" and ind.get("window") == "all":
            statistic = "samples"
        else:
            statistic = "mean"
    return "abs_peak" if statistic == "peak" else statistic


def _case_window(req) -> bool:
    """Whether a requirement leaves the reading window to the case (after ``settle``), rather than naming it."""
    return not spec_evidence.full(req) and "cycle" not in req


def _steady_efficiency(t, p_out, p_in, i0, i1, ctx, spec) -> dict | None:
    """The part of an efficiency's window after the start-up it holds: {window_s, value, case_s: the window in the
    case's own seconds (storage_speedup compresses the record)}.  Where the start-up was not over by the record's
    end or its first event, that instant in those seconds: {"rising_until_s"} for an output still rising,
    {"input_until_s"} for an input not yet at rest behind an output that was (what it draws is not all lost).
    None when the case states its ``settle`` (its window is what it wants judged), when the start-up was over by
    the window, and when the output never came to rest, which says nothing about a start-up.

    An output that left its working level again was running, however long the input went on charging: the part
    begins before that fall, with {"left_s"}: when it fell, and {"input_from_s"}: when the input came to rest, where
    that was later and what the fall and the charging took cannot be told apart (review of a9bd4ed5: 79.8 % with
    an outage from 7 ms on, read as 98.0 % from 16 ms on because an input branch had 0.3 ms to go).

    An efficiency without ``settle`` is read from SETTLE_FRACTION of the run on; a soft start longer than that is
    in it (12-23 rehearsal of a SEPIC: 9 to 45 ms read 83.8 %, 95.7 % once the 24 V stood).  The reading stays as
    the rule has it; design_margin grades the estimate on this part."""
    if ctx.get("settle_given"):
        return None
    a, b = t[i0], t[i1]
    until = min((te for te, _ in ctx["events"] if a < te < b), default=b)
    cycle = _settling_cycle(ctx, spec)
    out = waveform_readout.start_up(t, p_out, until, cycle, square=True)
    if out.end_s is None:
        rising = waveform_readout.settled_from(t, p_out, a, until, cycle)["rising"]
        return {"rising_until_s": until * ctx["k"]} if rising else None
    left = {} if out.left_s is None else {"left_s": out.left_s * ctx["k"]}
    # what still charges the output capacitor as the output arrives is on the input side only
    fed = waveform_readout.start_up(t, p_in, until, cycle, a=out.end_s, square=True)
    if fed.end_s is None or waveform_readout.still_closing_in(t, p_in, max(fed.end_s, a), until, cycle):
        return {"input_until_s": until * ctx["k"], **left}
    since = waveform_readout.last_start((out, fed))
    if since < fed.end_s:       # the output had left its level while the input was still charging: read both
        left["input_from_s"] = fed.end_s * ctx["k"]
    if since <= a:
        return left if "input_from_s" in left else None
    j = bisect_left(t, since)
    if j >= i1:
        return None
    e_in = _mean(t, p_in, j, i1)
    return {"window_s": [t[j], b], "case_s": [t[j] * ctx["k"], b * ctx["k"]],
            "value": _mean(t, p_out, j, i1) / e_in, **left} if e_in > 0 else None


def _settling_cycle(ctx, spec) -> float | None:
    """The longest period a port of this case swings with: a line or output cycle, else the switching period."""
    lines = [ctx.get(f"{side}_frequency") or ((spec.get(side) or {}).get("frequency") or {}).get("nominal")
             for side in ("input", "output") if (spec.get(side) or {}).get("kind") == "ac"]
    lines = [f for f in lines if waveform_readout.number(f) and f > 0]
    return 1 / min(lines) if lines else ctx.get("period_s")


def _ripple_settled(w, traces, ctx, spec, window) -> dict:
    """From when on the record shows the output settled before a ripple window, and how long the case has to run
    for a design reading of the ripple (the scope's coupling needs its history on steady record first):
    {since_s, rising, duration_s}, or fixed_window_s for a window that does not end with the run.  Counted from the
    case's last event before the window, and not before a ``settle`` the case states.  A compressed time axis has no
    real-time ripple: nothing is read from it."""
    if ctx["k"] != 1:
        return {"since_s": None, "rising": False, "compressed": True}
    start = max([ctx["settle"] if ctx.get("settle_given") else 0.0, w.t[0],
                 *(te for te, _ in ctx["events"] if te <= window[0])])
    found = [waveform_readout.settled_from(w.t, y, start, window[1], _settling_cycle(ctx, spec))
             for y in traces.values()]
    since = None if any(f["from_s"] is None for f in found) else max(f["from_s"] for f in found)
    out = {"since_s": since, "rising": any(f["rising"] for f in found)}
    if window[1] < ctx["stop"] - spec_evidence.clock_tol(ctx["stop"]):
        return {**out, "fixed_window_s": list(window)}      # a longer run does not move this window
    if since is not None:
        out["duration_s"] = waveform_readout.design_record_s(since)
        out.update(_record_within_rows(ctx, out["duration_s"]))
    return out


def _record_within_rows(ctx, stop: float) -> dict:
    """What the circuit's transient settings need for a run of ``stop`` seconds to stay within long_run.MAX_ROWS:
    {} as they are; {"step_s": a coarser record step} when one that still has RECORD_POINTS_PER_PERIOD points a
    period is enough; {"fine_window": True} when only a coarse record with a fine reading window fits.  Without it
    the duration asked for here was refused by the row limit (the SEPIC of the 12-23 rehearsal: 0.131 s at a
    100 ns record step)."""
    from . import long_run
    tr = ctx["recorded_transient"]
    if tr.get("fine_start") or stop / tr["step"] <= long_run.MAX_ROWS:
        return {}
    widest = ctx["period_s"] / RECORD_POINTS_PER_PERIOD if ctx.get("period_s") else math.inf
    if stop / widest > long_run.MAX_ROWS * 0.999:       # the step is told in three digits, rounded down
        return {"fine_window": True}
    wanted = min(widest, 2 * stop / long_run.MAX_ROWS)
    digits = 2 - math.floor(math.log10(wanted))
    return {"step_s": math.floor(wanted * 10 ** digits * (1 + 1e-12)) / 10 ** digits}


def _port_readout(ind, w, ctx, spec, window, req=None, figure=None):
    name = ind["quantity"]
    port = spec.get("input" if name == "input_current" else "output", {})
    ac = port.get("kind") == "ac"
    electrical = "voltage" if name in ("output_voltage", "output_ripple") else "current"
    statistic = port_statistic(ind, spec, req)
    role = "output_voltage" if name == "output_ripple" else name
    traces = w.traces(role)
    # a DC bus is judged point by point on its mean over one switching period (README 第四节 2c)
    smooth = (name == "output_voltage" and not ac and statistic in waveform_readout.POINT_STATISTICS
              and bool(w.period_s) and bool(traces) and ind.get("average") != 0)
    raw = traces
    if smooth:
        traces = w.judged(role, each=True)
    unit = "V" if electrical == "voltage" else "A"
    derived = None
    if not traces and name == "output_current" and not req and not ac:
        traces = {"负载电流": _output_current(w, ctx)}
        derived = ("没有接输出电流测点：按输出电压 ÷ 负载电阻算" if ctx["load"][0] == "R"
                   else "没有接输出电流测点：理想电流源负载，取设定值")
    if not traces:
        return _verdict(None, None, unit, "", note=f"缺少实测 {role} 通道")
    options, settled = {}, None
    if statistic == "rms" and ac:
        input_side = name == "input_current"
        frequency = ("input_frequency" if input_side else "output_frequency")
        ref_role = "input_voltage" if input_side else "output_voltage"
        options["frequency_hz"] = ctx.get(frequency) or (port.get("frequency") or {}).get("nominal")
        if not options["frequency_hz"] or w.role(ref_role) is None:
            return _verdict(None, None, unit, "", note="交流有效值需要频率提示和实测电压参考通道")
        options.update(reference=w.role(ref_role), expected_channels=port.get("phases", 1))
    elif statistic == "ripple_vpp":
        steady = ctx.get("steady_since_s") if ctx["k"] == 1 else None
        start = max(window[0], steady + waveform_readout.RIPPLE_WAIT) if steady is not None else window[0]
        end = min(window[1], start + waveform_readout.RIPPLE_DURATION)
        window = [start, end]
        record = ctx.get("recorded_transient", {})
        max_step = record.get("max_step")
        fine = record.get("fine_start")
        if fine and end > fine:
            max_step = record["fine_max_step"] if window[0] >= fine - spec_evidence.clock_tol(fine) else max(
                max_step, record["fine_max_step"])
        options.update(steady_since_s=steady, recorded_max_step_s=max_step)
        if steady is None and window[0] < window[1]:
            settled = _ripple_settled(w, traces, ctx, spec, window)
            options["settled_since_s"] = settled["since_s"]
    lower, upper = ind.get("min"), ind.get("max")
    if "target" in ind:
        lower, upper = ind["target"]-ind["tolerance"], ind["target"]+ind["tolerance"]
    if window[0] > window[1] or window[0] == window[1] and statistic not in ("samples", "abs_peak"):
        return _verdict(None, None, unit, "", note="记录不足以形成取样窗")
    reading = waveform_readout.measure(w.t, traces, statistic, window, minimum=lower, maximum=upper,
                                       unit=unit, figure=figure, allow_point=True, **options)
    _frequency_guidance(reading, ctx, "input" if name == "input_current" else "output")
    method = {"ripple_vpp": "10 Hz 交流耦合、20 MHz 带宽，模型可见峰峰值", "rms": "有效值 RMS",
              "samples": "逐点", "abs_peak": "绝对峰值", "mean": "平均值"}[statistic]
    a, b = reading.get("window_s", window)
    row = _reading_verdict(reading, f"实测 {a:.9g}～{b:.9g} s，{method}" + (PERIOD_BASIS if smooth else ""))
    if smooth:
        row["note"] = "，".join(filter(None, [row.get("note"), _instant(w, raw.values(), a, b)]))
        row["period_average_s"] = w.period_s
    if derived:
        row["note"] = "，".join(filter(None, [row.get("note"), derived]))
    if settled and reading.get("scope_settled"):
        row["steady_record"] = settled      # design_margin says from it what a design reading still needs
    return row


def _frequency_guidance(reading, ctx, side, measured=None):
    """Say why a case whose frequency differs from the running circuit was not established.

    True when the case's frequency was only a label (no bench command carried it to the circuit):
    the reading then describes another operating point and decides nothing."""
    field = f"{side}_frequency"
    given = ctx.get(field)
    wrong = reading.get("frequency_mismatch")
    if measured is not None and given and abs(measured - given) > waveform_readout.HINT_BAND * given:
        wrong = {"given_hz": given, "measured_hz": measured}
    if not wrong or not given:
        return False
    if field in ctx.get("commanded", {}):
        reading["missing"].append(
            f"bench.commands 已把频率给定按 {wrong['given_hz']:g} Hz 写进电路，电路仍运行在 {wrong['measured_hz']:.4g} Hz："
            "检查控制器是否用到这个给定、scale 是否写对（角频率给定是 2π·f）")
        return False
    if side == "output":
        # without a command the case's frequency is a label for the reading: it does not change the circuit
        reading["missing"].append(
            f"工况写的频率 {wrong['given_hz']:g} Hz 只用来读数，不会改电路：电路实际运行在 {wrong['measured_hz']:.4g} Hz，"
            "这个工况没有建立。在 bench.commands 里写明频率给定，工况的频率才会写进电路，例如 "
            '{"output_frequency": {"input": "w0", "scale": 6.283185307}}（闭环模板的 w0 = 2π·f）；'
            "或把控制器的频率给定改好另存候选，只跑这一工况")
    else:
        reading["missing"].append(
            f"工况写的输入频率 {wrong['given_hz']:g} Hz 与实测 {wrong['measured_hz']:.4g} Hz 不符，这个工况没有建立")
    return True


def _ac_readout(ind, w, ctx, spec, window, figure=None):
    """Frequency, THD and power factor over whole measured fundamental cycles (waveform_readout)."""
    name = ind["quantity"]
    side, statistic = AC_READINGS[name]
    port = spec.get(side, {})
    unit = design_spec.QUANTITIES[name].unit
    hint = ctx.get(f"{side}_frequency") or (port.get("frequency") or {}).get("nominal")
    if port.get("kind") != "ac" or not hint:
        return _verdict(None, None, unit, "", note=f"{design_spec.QUANTITIES[name].label}需要交流端口和它的频率")
    if window[0] >= window[1]:
        return _verdict(None, None, unit, "", note="记录不足以形成取样窗")
    lower, upper = ind.get("min"), ind.get("max")
    if "target" in ind:
        lower, upper = ind["target"]-ind["tolerance"], ind["target"]+ind["tolerance"]
    options = {"minimum": lower, "maximum": upper, "frequency_hz": hint, "figure": figure}
    same_window = None
    if statistic == "power_factor":
        volts, amps = w.traces("input_voltage"), w.traces("input_current")
        if port.get("phases", 1) != 1:
            return _verdict(None, None, unit, "", note="三相输入的功率因数暂不在批量工况里自动判定")
        if not volts or not amps:
            return _verdict(None, None, unit, "", note="功率因数需要 bench.probes 写 input_voltage 和 input_current 两个实测通道")
        traces = {**volts, **amps}
        output = spec.get("output", {})
        out_hint = ctx.get("output_frequency") or (output.get("frequency") or {}).get("nominal")
        if output.get("kind") == "ac" and out_hint and w.role("output_voltage") is not None:
            # the frozen AC table reads every item of a case in the window of whole output cycles;
            # the input side is then read on the whole input cycles inside it, and on it as it is
            cycles = waveform_readout.whole_cycles(w.t, w.role("output_voltage"), window, out_hint)
            if cycles:
                same_window = window = cycles["window_s"]
    else:
        role = "output_voltage" if side == "output" else "input_current"
        traces = w.traces(role)
        if not traces:
            return _verdict(None, None, unit, "", note=f"缺少实测 {role} 通道")
        if statistic == "thd":
            reference = w.role("output_voltage" if side == "output" else "input_voltage")
            options.update(reference=reference, harmonics=ind.get("harmonics"))
        options["expected_channels"] = port.get("phases", 1) if side == "output" else 1
    reading = waveform_readout.measure(w.t, traces, statistic, window, **options)
    measured = reading["value"] if statistic == "frequency" else None
    if _frequency_guidance(reading, ctx, side, measured) and reading["status"] == "fail":
        reading["status"] = "open"      # the case was not established: not this circuit's failure at that frequency
    if same_window and reading["value"] is not None:
        power, v_rms, i_rms = waveform_readout.port_power(w.t, *traces.values(), same_window)
        value = power / (v_rms * i_rms) if v_rms > 0 and i_rms > 0 else None
        reading["same_window"] = {"window_s": same_window, "value": value}
        if reading["status"] in ("pass", "fail") and (value is None or (value >= lower) != (reading["value"] >= lower)):
            reading["status"] = "open"
            reading["missing"].append(
                f"整输出周期窗 {same_window[0]:.9g}～{same_window[1]:.9g} s 不是输入基波的整数倍：按这个窗直接读为 "
                f"{_fmt(value)}，按其中的整输入周期读为 {_fmt(reading['value'])}，结论不同；"
                "把仿真时长或稳定时间改到取样窗同时是两个基波周期的整数倍（如 100 ms、200 ms）")
    a, b = reading.get("window_s", window)
    method = {"frequency": "首末同向过零点之间的整周期数 ÷ 时间",
              "thd": f"实测基波的 2～{reading.get('harmonics', '')} 次谐波 ÷ 基波",
              "power_factor": "平均功率 ÷（电压有效值 × 电流有效值），整输入基波周期"}[statistic]
    row = _reading_verdict(reading, f"实测 {a:.9g}～{b:.9g} s，{method}")
    notes = []
    data = reading["channels"].get(reading.get("worst_signal"), {})
    if statistic == "thd" and data:
        notes += [f"计到 {h} 次 {_fmt(v)}" for h, v in data.get("to_order", {}).items()]
        if "to_20khz" in data:
            notes.append(f"计到 20 kHz（{data['to_20khz']['order']} 次）{_fmt(data['to_20khz']['value'])}")
        if between := data.get("between_harmonics"):
            notes.append(f"谐波之间的成分合计 {_fmt(between['value'])}（最大在 {between['largest_hz']:.4g} Hz，不计入 THD）")
        if len(reading["channels"]) > 1:
            notes.insert(0, f"最差一路 {reading['worst_signal']}")
    elif statistic == "power_factor" and data:
        notes.append(f"基波位移因数 cosφ1 {data['displacement_factor']:.4f}，输入功率 {data['power_w']:.4g} W")
        if reading.get("same_window"):
            notes.append(f"整输出周期窗直接读 {_fmt(reading['same_window']['value'])}")
    elif len(reading["channels"]) > 1:
        notes += [f"{signal} {channel['value']:.4f} Hz" for signal, channel in reading["channels"].items()]
    row["note"] = "，".join(filter(None, [row["note"], *notes]))
    if statistic == "thd" and upper is not None:
        row["step_scale"] = upper       # a small ratio: its change at half step is weighed against the limit
    return row


def _measure(ind: dict, w: Wave, ctx: dict, spec: dict, *, bounds=None, req=None, figure=None,
             reading_window=None, partial_observation=False) -> dict:
    q = design_spec.QUANTITIES[ind["quantity"]]
    name, t, k = ind["quantity"], w.t, ctx["k"]
    stop, settle = ctx["stop"], ctx["settle"]
    window = ind.get("window", "end")
    if bounds is not None:
        i0, i1 = bounds
        basis = f"实测原始 {t[i0]:.9g}～{t[i1]:.9g} s（等效 {t[i0]*k:.9g}～{t[i1]*k:.9g} s）"
    elif window == "all":
        i0, i1, basis = w.index(settle), len(t) - 1, f"{_fmt(settle * k, 's')} 起至结束"
    else:
        i0, i1 = w.index(stop * (1 - END_FRACTION)), len(t) - 1
        basis = f"最后 {_fmt(stop * END_FRACTION * k, 's')}"

    def band(v):
        lo, hi = ind["target"] - ind["tolerance"], ind["target"] + ind["tolerance"]
        return lo - 1e-12 <= v <= hi + 1e-12

    input_rms = (name == "input_current" and spec.get("input", {}).get("kind") == "ac"
                 and "average" not in ind and "average" not in (req or {}))
    if name in ("output_voltage", "output_current", "output_ripple") or input_rms or name in AC_READINGS:
        interval = [t[i0], t[i1]] if bounds is not None else [_native_start(ind, ctx, spec), stop]
        if reading_window is not None:
            interval = reading_window
        elif bounds is not None and not spec_evidence.full(req or {}) and i0 > 0:
            start = _native_start(ind, ctx, spec)
            if t[i0-1] < start <= t[i0]:
                interval[0] = start
        if name in AC_READINGS:
            return _ac_readout(ind, w, ctx, spec, interval, figure)
        return _port_readout(ind, w, ctx, spec, interval, req, figure)
    vout = w.role("output_voltage")
    if req is not None and i0 == i1 and name == "efficiency":
        return _verdict(None, None, q.unit, basis, note="记录仅一个采样点")
    if name in ("input_current", "storage_current"):
        y = w.role(name)
        if y is None and req is not None and name == "storage_current" and not ind.get("average"):
            return _verdict(None, None, "A", basis, note="瞬时储能电流上限需要记录实际电流通道")
        derived = False
        if y is None and name == "storage_current" and ctx["capacitance"] and w.role("storage_voltage"):
            # the capacitor's own current, C dv/dt (unchanged by storage_speedup: C and t shrink together):
            # positive into the bank by construction
            v, c = w.role("storage_voltage"), ctx["capacitance"]
            y = [0.0] + [c * (v[j] - v[j - 1]) / (t[j] - t[j - 1]) for j in range(1, len(t))]
            derived = True
        if y is None:
            return _verdict(None, None, "A", "", note=f"bench.probes 没有 {name}")
        a0, b0 = bounds if bounds is not None else (w.index(settle), len(t) - 1)
        # A storage current is limited as a charging current: positive into the bank, the largest positive
        # value (a bank that discharges into the bus as it is plugged in is not charging).  That reading
        # needs the probe's direction, which the bank's own voltage gives; where it cannot be told the
        # size of the current is judged, as an input current always is.
        direction = None
        if name == "storage_current":
            voltage = w.role("storage_voltage")
            if derived:
                direction = True if _positive_bank_voltage(voltage) else None
            else:
                direction = charging_direction(t, y, voltage, ctx["capacitance"], ind["max"])
        positive = direction is True
        if req is not None:
            history = a0
            first_end = None
            span = ind.get("average", 0)
            if span and (req.get("cycle") or {}).get("event") and reading_window:
                first_end = reading_window[0]
                if t[0] > first_end - span + spec_evidence.clock_tol(stop):
                    return _verdict(None, None, "A", basis, note="首个后向滑动平均缺少完整的窗前记录")
                history = max(0, bisect_right(t, first_end - span) - 1)
            peak = spec_evidence.current_peak(t, y, history, b0, span, positive=positive, ending_from=first_end)
            if peak is None:
                return _verdict(None, None, "A", basis, note="记录不足一个完整平均窗口")
            value, when = peak
        else:
            value, when = _moving_abs_max(t, y, a0, b0, ind.get("average"), positive=positive)
        if positive:
            value = max(0.0, value)
        kind = "最大正值（流入储能组为正）" if positive else "最大绝对值"
        how = f"{_fmt(ind['average'], 's')} 滑动平均的{kind}" if ind.get("average") else f"瞬时{kind}"
        # owner 2026-12-06 (bench_items): a current read sample by sample is judged on its mean over one
        # switching period, inrush included; its peak with the switching ripple is the bench estimate
        split = bench_items.splits_peak(ind, spec, req)
        ripple_peak = split_basis = None
        # the circuit's own PWM period (the switching model only): bench.output_bandwidth_hz is the output
        # voltage's measuring bandwidth and leaves the record's period unset for the voltage, not for this
        # current (review of #427, 二.3: a bench measuring both lost the split)
        pwm = ctx.get("period_s")
        if split and pwm:
            mean = spec_evidence.current_peak(t, y, a0, b0, pwm, positive=positive)
            if mean is not None:
                ripple_peak = {"value": value, "witness_s": when}
                value, when = (max(0.0, mean[0]) if positive else mean[0]), mean[1]
                how = (f"一个开关周期 {_fmt(pwm, 's')} 滑动平均的{kind}；含开关纹波的瞬时峰值 "
                       f"{_fmt(ripple_peak['value'], 'A')}（{_fmt(ripple_peak['witness_s'] * k, 's')}）是实测项，只作估算")
                split_basis = "period_mean"
            else:
                split_basis = "short_record"
        elif split:
            split_basis = "averaged" if ctx.get("model") == "average" else "no_pwm"
        result = _verdict(value <= ind["max"] + 1e-12, value, "A", (basis if bounds is not None else
                           f"{_fmt(settle * k, 's')} 起") + "，" + how)
        if split:
            result["period_split"] = True
            result["split_basis"] = split_basis       # which reading the row was judged on (bench_items.SPLIT_BASIS)
            if ripple_peak is not None:
                result["bench_peak"] = ripple_peak
        hi = max(range(a0, b0 + 1), key=lambda j: y[j])
        lo = min(range(a0, b0 + 1), key=lambda j: y[j])
        signed = {"max": y[hi], "max_s": t[hi], "min": y[lo], "min_s": t[lo]}
        larger_negative = abs(y[lo]) > abs(y[hi]) and y[lo] < 0
        if name == "storage_current":
            result["direction"] = {True: "confirmed", False: "reversed", None: "unknown"}[direction]
        if direction is False:
            # the trace falls while the bank's voltage rises: there is no reading of the charging current
            # until the probe is turned round (the size of the trace is not one: it would report a
            # discharge spike as a charging current, or hide nothing only by luck)
            result.update(status="open", value=None, signed=signed, basis=result["basis"].rsplit("，", 1)[0] + "，电流通道接反，没有读数", note=(
                "储能电流通道的正方向接反了：电容组电压上升时这个通道读负值。充电电流按流入储能组为正判，"
                "在 bench.probes.storage_current 的通道名前加 -（已有 - 的去掉）后重跑"))
        elif positive and larger_negative:
            result["signed"] = signed
            result["note"] = (f"负方向（电容组向外放电）最大 {_fmt(y[lo], 'A')}（{_fmt(t[lo] * k, 's')}），不计入充电电流；"
                              "电流通道的正方向已用电容组电压核对")
        elif not ind.get("average") and larger_negative:
            # the size is judged.  When the largest size is on the negative side the reader needs both
            # signed extremes: a discharge spike is not a charging current
            result["signed"] = signed
            result["note"] = (f"最大绝对值出现在负方向：{_fmt(y[lo], 'A')}（{_fmt(t[lo] * k, 's')}），"
                              f"正方向最大 {_fmt(y[hi], 'A')}（{_fmt(t[hi] * k, 's')}）。这一项按绝对值判"
                              + ("：没能用电容组电压核对电流通道的正方向（需要接在 bench.storage 那只电容两端的 "
                                 "storage_voltage 测点和它的电容值，且记录里电容组有足够的充放电）" if name == "storage_current" else "")
                              + "；题目只限一个方向的电流时，先核对电流通道的正方向，再看正方向的最大值")
        elif name == "storage_current" and direction is None:
            result["note"] = "没能用电容组的正极端电压确认电流方向，按最大绝对值判。"
        return {**result, "witness_s": when, "window_s": [t[a0], t[b0]]}
    if name == "storage_voltage":
        traces = w.traces("storage_voltage")
        if not traces:
            return _verdict(None, None, "V", "", note="bench.probes 没有 storage_voltage")
        if reading_window is not None:
            interval = reading_window  # the case grader's exact native/full request
        elif bounds is not None:
            interval = [t[i0], t[i1]]  # explicit events and two-stage short windows retain priority
        else:
            interval = [_native_start(ind, ctx, spec), stop]  # full/omitted still starts at power-on
        if interval[0] > interval[1]:
            return _verdict(None, None, "V", "", note="记录不足以形成取样窗")
        lower, upper = ind.get("min"), ind.get("max")
        reading = waveform_readout.measure(t, traces, "samples", interval, minimum=lower, maximum=upper,
                                           unit="V", figure=figure, allow_point=True)
        value = reading["value"]
        # Missing coverage cannot establish a pass, but an observed point outside
        # this range is already a counterexample (also used by _judge's witness rule).
        if value is not None and ((lower is not None and value < lower - 1e-12)
                                  or (upper is not None and value > upper + 1e-12)):
            reading["status"] = "fail"
        a, b = reading.get("window_s", interval)
        result = _reading_verdict(reading, f"实测 {a:.9g}～{b:.9g} s，逐点")
        if window := reading.get("window_s"):
            result["window_s"] = window
            extremes = reading["channels"][reading["worst_signal"]]["extrema"]
            result["note"] = "，".join(filter(None, [result["note"],
                f"最低 {extremes['min'][1]:.4g} V，最高 {extremes['max'][1]:.4g} V"]))
            if reading.get("figure"):
                result["figure_window_s"] = window
        # readout carries the range limits into the existing engineering half-step
        # check; the old bare storage row silently fell back to the legacy 2% rule.
        return result
    if name == "efficiency":
        iout = w.role("output_current")
        three = spec.get("output", {}).get("phases") == 3
        if iout is None and req is None and not three:
            iout = _output_current(w, ctx)
        if iout is None:
            return _verdict(None, None, "", basis, note="端口功率需要实测输出电流通道")
        a0, b0 = bounds if bounds is not None else (
            w.index(settle) if window == "all" or "window" not in ind else i0, len(t) - 1)
        if three:
            volts, amps = list(w.traces("output_voltage").values()), list(w.traces("output_current").values())
            if len(volts) != 3 or len(amps) != 3:
                return _verdict(None, None, "", basis, note="三相输出功率缺少三路线电压／电流通道")
            if spec["output"]["voltage"].get("measure") == "phase_rms":
                power = [sum(v*i for v,i in zip(vs, cs)) for vs, cs in zip(zip(*volts), zip(*amps))]
            else:
                # Three-wire output: take B as reference, P = Uab*Ia + Ucb*Ic.
                power = [ab*ia - bc*ic for ab,bc,ia,ic in zip(volts[0], volts[1], amps[0], amps[2])]
        else:
            power = [v * i for v, i in zip(vout, iout)]
        e_out = _mean(t, power, a0, b0) * (t[b0] - t[a0])
        power_in = None
        if ind.get("source", "input") == "storage":
            vs = w.role("storage_voltage")
            if vs is None or ctx["capacitance"] is None:
                return _verdict(None, None, "", "", note="端口效率需要 bench.storage 和 storage_voltage 测量")
            e_in = ctx["capacitance"] / 2 * (vs[a0] ** 2 - vs[b0] ** 2)
            what = f"电容 {vs[a0]:.4g}→{vs[b0]:.4g} V 放出的能量"
        else:
            iin = w.role("input_current")
            if iin is None:
                return _verdict(None, None, "", "", note="输入效率需要 bench.probes.input_current")
            vin = w.role("input_voltage")
            if vin is None and (req is not None or spec.get("input", {}).get("kind") == "ac"):
                return _verdict(None, None, "", basis, note="输入端口功率需要输入电压测量通道（bench.probes.input_voltage）")
            vin = vin if vin is not None else [_table(ctx["vin"], x) for x in t]
            power_in = [v * i for v, i in zip(vin, iin)]
            e_in = _mean(t, power_in, a0, b0) * (t[b0] - t[a0])
            what = "输入能量"
        if e_in <= 0:
            return _verdict(None, None, "", "", note=f"{what}不为正，无法算效率" + (
                "；电压源的电流以流入正端为正，供电时读数为负：在 bench.probes.input_current 的通道名前加 - 取反"
                if what == "输入能量" else ""))
        value = e_out / e_in
        steady = None
        if bounds is None or req is not None and _case_window(req):
            steady = _steady_efficiency(t, power, power_in, a0, b0, ctx, spec) if power_in else None
        # The simulated circuit loses power only in its conduction paths (on-resistance, diode drop, winding
        # and ESR resistance).  Switching edges, reverse recovery, core loss and the auxiliary supply are not
        # in it, so this number is an upper bound of the real efficiency, never a verdict of "pass"
        # (docs/acceptance/README.md 第四节 4c, 第五节 3).  A reading already below the limit stays a reading
        # below it; the verdict waits for efficiency_estimate either way.
        return {**_verdict(None, value, "", f"{_fmt(t[a0] * k, 's')} 至 {_fmt(t[b0] * k, 's')}，输出能量 ÷ {what}",
                           note=CONDUCTION_ONLY_NOTE), "window_s": [t[a0], t[b0]], "losses": "conduction_only",
                **({"steady_part": steady} if steady else {})}
    if name in ("recovery_time", "holdup_time"):
        smooth = bool(w.period_s) and spec.get("output", {}).get("kind") != "ac" and ind.get("average") != 0
        raw, vout = vout, w.judged("output_voltage") if smooth else vout
        told = ("（母线" + PERIOD_BASIS.lstrip("，") + "）") if smooth else ""
        kind = ind.get("after") or ("input_off" if name == "holdup_time" else
                                    next((ev["kind"] for _, ev in ctx["events"]), None))
        times = [te for te, ev in ctx["events"] if ev["kind"] == kind]
        if not times:
            return _verdict(None, None, "s", "", note=f"工况里没有 {kind} 事件")
        later = [te for te, _ in ctx["events"]]
        worst, worst_at, dips, incomplete = 0.0, None, [], False
        worst_window = None
        holds, spans = [], []

        def instant():
            if not smooth or not spans:
                return ""
            return _instant(w, [raw], t[min(a for a, _ in spans)], t[max(b for _, b in spans)])
        for te in times:
            next_event = min((x for x in later if x > te), default=math.inf)
            end = next_event if next_event != math.inf else stop
            if name == "holdup_time":
                # With no sample between the commands, neither adjacent sample measures this hold.
                j0 = bisect_left(t, te)
                j1 = bisect_right(t, end + spec_evidence.clock_tol(stop)) - 1
            else:
                j0, j1 = w.index(te), w.index(end)
            if bounds is not None:
                j0, j1 = max(i0, j0), min(i1, j1)
            if j1 < j0:
                if name == "holdup_time":
                    incomplete = True
                continue
            read_end = j1
            hold = ind.get("hold") if name == "recovery_time" else None
            if hold:
                # The stated observation ends at te + hold or the next event, not the end of the record.
                eps = spec_evidence.clock_tol(stop)
                horizon = min(te + hold, next_event)
                # A sample after the next event belongs to that response, even when the event falls
                # between grid points. The right bracket can establish coverage without being judged.
                read_end = min(j1, bisect_right(t, horizon + eps) - 1)
                covered = t[j1] >= horizon - eps
                if read_end < j0 or not partial_observation and not covered:
                    incomplete = True
                    continue
                # Only the two-stage caller reads a partial observation: the rest is held on the whole
                # averaged record (docs/acceptance/README.md 第五节 2b iii). Ordinary requirements also
                # supply bounds; they still need the complete observation on this record.
            seg = range(j0, read_end + 1)
            spans.append((j0, read_end))
            dips.append(min(vout[j] for j in seg) if vout[j0] >= ind["target"] - ind["tolerance"] else max(vout[j] for j in seg))
            if name == "recovery_time":
                dwell = ind["max"] / 2
                # The next measured step closes this response even if it is shorter than dwell.
                complete = req is not None and (end == stop or t[j1] < end)
                if hold:
                    rec = _held_until(t, vout, band, j0, read_end, te)
                else:
                    rec = _recovery(t, vout, band, j0, j1, te, dwell, complete=complete)
                if rec is None and req is not None and not hold and t[j1] - te < ind["max"] + dwell:
                    incomplete = True
                    continue
                if rec is None:
                    basis = (f"{kind} 后的规定观察区间" if hold else
                             f"{kind} 后至{'结束' if end == stop else '下一个事件'}")
                    result = {**_verdict(False, None, "s", basis, note="输出电压没有回到范围内"),
                              "witness_s": t[read_end]}
                    if hold:
                        result["observation_window_s"] = [t[j0], t[read_end]]
                    return result
                if worst_at is None or rec > worst:
                    worst, worst_at = rec, te + rec
                    if hold:
                        worst_window = [t[j0], t[read_end]]
            else:
                # continuous supply: the clock stops at the first sample outside the band.
                # Only an explicit "recovery" (real loop time) exempts the dip right after
                # the event, and hold-up starts from that recovery instant t_rec (not t_off).
                start = j0
                rec = 0.0
                window = ind.get("recovery")
                if window:
                    # A settled first interval already completes transfer. A later dip
                    # ends hold-up even when the bus subsequently recovers again.
                    settled = bisect_left(t, te + window / 2, j0, j1 + 1)
                    if settled <= j1 and all(band(vout[j]) for j in range(j0, settled + 1)):
                        rec = 0.0
                    else:
                        rec = _recovery(t, vout, band, j0, j1, te, window / 2, complete=req is not None)
                    if rec is None and req is not None and t[j1] - te < window * 1.5:
                        holds.append((0.0, True, t[j1], te, None, bool(band(vout[j1]))))
                        continue
                    if rec is None or rec > window:
                        holds.append((0.0, False, t[j1], te, None, False))
                        continue
                    start = max(j0, w.index(te + rec))
                begun = te + rec
                out = next((j for j in range(start, j1 + 1) if not band(vout[j])), None)
                if out is None:
                    holds.append(((t[j1] - begun) * k, True, t[j1], te, begun, True))
                else:
                    holds.append(((t[out] - begun) * k, False, t[out], te, begun, False))
        if name == "recovery_time":
            if incomplete and worst <= ind["max"]:
                return _verdict(None, None, "s", f"{kind} 后记录尚未覆盖恢复时限")
            result = _verdict(worst <= ind["max"], worst, "s", f"{kind} 时刻起到输出电压回到并稳在 "
                            f"{ind['target']:g} ± {ind['tolerance']:g} V{told}",
                            note="过程中最低／最高 " + "、".join(f"{d:.4g} V" for d in dips)
                                 + ("，" + instant() if instant() else ""))
            if worst_at is not None:
                result["witness_s"] = worst_at
            if worst_window is not None:
                result["observation_window_s"] = worst_window
            return result
        # A definite failure in another interval still decides this minimum.
        if incomplete and not any(not h[1] and h[0] < ind["min"] for h in holds):
            return _verdict(None, None, "s", "记录没有覆盖要求的保持区间", note="至少一个保持区间内没有采样点")
        if not holds:
            return _verdict(None, None, "s", "记录没有覆盖要求的保持区间")
        failures = [h for h in holds if not h[1] and h[0] < ind["min"]]
        value, lower_bound, when, cut, begun, in_band = min(failures or holds, key=lambda h: h[:4])

        def _hold_obs(held, at, c, b, ok_end):
            item = {"cut_s": c, "witness_s": at, "lower_bound": held}
            if b is not None:
                item["begun_s"] = b
                item["from_cut_s"] = (at - c) * k
                item["continuous_from_cut"] = b == c
            elif held and not ok_end:
                item["unrecovered"] = True
            return item

        observation = {"lower_bound": lower_bound,
                       "hold_observations": [_hold_obs(held, at, c, b, ok_end) for _, held, at, c, b, ok_end in holds]}
        if begun is not None:
            observation["begun_s"] = begun
            observation["from_cut_s"] = (when - cut) * k
            observation["continuous_from_cut"] = begun == cut
        window = ind.get("recovery")
        allowed = (f"，事件后 {_fmt(window, 's')} 内回到并稳在范围前的跌落不计（从恢复时刻起算，不计入保持时长），之后第一次越界即停止计时" if window
                   else "，第一次越界即停止计时")
        ref_note = ""
        if window and begun is not None:
            from_cut = (when - cut) * k
            cont = "从断电起全程在范围内" if begun == cut else f"断电后经 {_fmt((begun - cut) * k, 's')} 恢复至范围内"
            ref_note = f"从断电时刻起算 {_fmt(from_cut, 's')}（{cont}）"
        if lower_bound and value < ind["min"]:
            short_note = (f"仿真只覆盖到 {_fmt(value, 's')}，输出一直在范围内；加长 duration 才能判定"
                          if in_band else "仿真结束时输出尚未在恢复时限内回到范围内；加长 duration 才能判定")
            return {**_verdict(None, value, "s", f"{kind} 后输出电压连续保持在范围内的时长{allowed}", scaled=k != 1,
                               note="，".join(filter(None, [short_note, ref_note]))),
                    **observation}
        if not lower_bound and value == 0.0 and window:
            return {**_verdict(False, value, "s", f"{kind} 后输出电压连续保持在范围内的时长{allowed}",
                               note=f"事件后 {_fmt(window, 's')} 内输出电压没有回到 {ind['target']:g} ± "
                                    f"{ind['tolerance']:g} V"), **observation}
        result = _verdict(value >= ind["min"], value, "s", f"{kind} 后输出电压连续保持在 {ind['target']:g} ± "
                        f"{ind['tolerance']:g} V 的时长{allowed}" + ("（仍在保持，至少）" if lower_bound else "") + told,
                        scaled=k != 1, note="，".join(filter(None, [ref_note, instant()])))
        return {**result, **observation, "witness_s": when}
    if name == "charge_time":
        y = w.role("storage_voltage")
        if y is None:
            return _verdict(None, None, "s", "", note="bench.probes 没有 storage_voltage")
        t0 = t[i0] if bounds is not None else 0.0
        if ind.get("after"):
            hits = [te for te, ev in ctx["events"] if ev["kind"] == ind["after"]]
            if not hits or hits[0] > t[i1]:
                return _verdict(None, None, "s", "", note=f"记录内没有充电起点 {ind['after']}")
            t0 = max(t0, hits[0])
        end = i1 if bounds is not None else len(t) - 1
        first = w.index(t0)
        j = next((j for j in range(first, end + 1) if y[j] >= ind["level"]), None)
        if j is None:
            reach = (t[end] - t0) * k
            if reach < ind["max"]:
                return _verdict(None, reach, "s", f"充到 {ind['level']:g} V", scaled=k != 1,
                                note=f"记录结束时 {y[end]:.4g} V，还没充到；仿真时长不足以判定")
            return _verdict(False, None, "s", f"充到 {ind['level']:g} V", scaled=k != 1,
                            note=f"{_fmt(reach, 's')} 内没充到，结束时 {y[end]:.4g} V")
        # Charged means charged and staying so (docs/acceptance/supercap.md 基本 1a c): the reading is the
        # earliest instant from which the voltage stays at or above the level, and under the ceiling the
        # same condition's storage_voltage limit puts on it, through the end of the observation.  The first
        # time it reaches the level is reported beside it.  Read off the first reach, a bank that touched
        # 14.8 V at 25 s, fell back and only stayed from 30.8 s on passed a 30 s limit (12-08 review).
        ceiling = _charge_ceiling(ind, spec, ctx, t[j], t[end])
        reached = (t[j] - t0) * k
        band = (f"{ind['level']:g}～{ceiling:g} V" if ceiling is not None else f"≥ {ind['level']:g} V")
        basis = f"从 {y[first]:.4g} V 充到并稳定在 {band}，直到观察终点 {_fmt(t[end] * k, 's')}"
        stays = end + 1
        while stays > j and y[stays - 1] >= ind["level"] and (ceiling is None or y[stays - 1] <= ceiling):
            stays -= 1
        if stays > end:
            left = (t[end] - t0) * k
            observed = {"first_reach_s": reached, "witness_s": t[end]}
            if left < ind["max"]:
                return {**_verdict(None, None, "s", basis, scaled=k != 1,
                                   note=f"{_fmt(reached, 's')} 首次达到 {ind['level']:g} V，记录结束时 {y[end]:.4g} V 不在"
                                        f" {band}；仿真时长不足以判定"), **observed}
            return {**_verdict(False, None, "s", basis, scaled=k != 1,
                               note=f"{_fmt(reached, 's')} 首次达到 {ind['level']:g} V，到观察终点仍不在 {band}"
                                    f"（结束时 {y[end]:.4g} V）"), **observed}
        value = (t[stays] - t0) * k
        note = (f"首次达到 {ind['level']:g} V 在 {_fmt(reached, 's')}" + ("" if stays == j else
                f"，之后又离开 {band}，{_fmt(value, 's')} 起才一直留在带内"))
        status = value <= ind["max"]
        if status and bounds is None and not spec_evidence.covers_stop(ctx, t[end]):
            return {**_verdict(None, None, "s", basis, scaled=k != 1,
                               note=f"{note}，记录提前结束，尚未覆盖稳定观察终点"),
                    "witness_s": t[j], "first_reach_s": reached}
        result = _verdict(status, value, "s", basis, scaled=k != 1, note=note)
        return {**result, "witness_s": t[stays], "first_reach_s": reached}
    if name == "temperature_rise":
        return _verdict(None, None, q.unit, "", note="温升需导出 PLECS／PSIM 或实测")
    return _verdict(None, None, q.unit, "", note=f"{q.label} 暂不在批量工况里自动判定")


def _charge_ceiling(ind, spec, ctx, first, end):
    """Only a storage-voltage limit covering the full settling interval defines a global ceiling."""
    ceilings = []
    for row in spec.get("indicators", []):
        if (row.get("quantity") != "storage_voltage" or row.get("condition") != ind.get("condition")
                or not spec_evidence.number(row.get("max"))):
            continue
        rule = spec_evidence.rule(spec, row) or {}
        window = spec_evidence.planned_reading_window(rule, ctx, _native_start(row, ctx, spec))
        if window and window[0] <= first and window[1] + spec_evidence.clock_tol(end) >= end:
            ceilings.append(row["max"])
    return min(ceilings, default=None)


def _held_until(t, v, band, j0, jh, te):
    """The recovery of an indicator with a stated observation (hold): the time from te to the earliest
    instant from which v stays in the band through t[jh]; 0 when it never left, None when it is out of
    the band at t[jh].  What v does after t[jh] (a bank running empty seconds later) is not this reading."""
    if not band(v[jh]):
        return None
    k = jh
    while k > j0 and band(v[k - 1]):
        k -= 1
    return 0.0 if k == j0 else t[k] - te


def _recovery(t, v, band, j0, j1, te, dwell, *, complete=False):
    """Time from te until v is back in the band and stays there for dwell (or to the window end).

    None when it never settles back; 0 when it never left.  A slow drift out of
    the band much later (a capacitor running empty) is the hold-up's end, not a
    failed recovery.
    """
    j = j0
    while j <= j1 and band(v[j]):
        j += 1
    if j > j1:
        return None if complete and t[j1] - te < dwell else 0.0
    while j <= j1:
        while j <= j1 and not band(v[j]):
            j += 1
        if j > j1:
            return None
        back = j
        while j <= j1 and band(v[j]) and t[j] - t[back] < dwell:
            j += 1
        if j > j1:
            return None if complete else t[back] - te
        if band(v[j]):
            return t[back] - te
    return None


def _set_text(axis, value):
    return f"{value:g} {'A' if axis == 'output_current' else 'V'}"


def _denominator_basis(ind, axis):
    """What the denominator is, in the words of the indicator (nominal when the indicator names none)."""
    stated = ind.get("denominator")
    if isinstance(stated, dict):
        return f"{_set_text(axis, stated['measured_at'])} 工况实测输出电压"
    if stated is not None:
        return f"题定 {stated:g} V"
    return None


def _regulation(ind, rows, spec):
    """Load / line regulation from the end-window output voltage of every swept case.

    The numerator is the largest difference between the swept cases. The denominator is the one the
    indicator states (``denominator``: a fixed voltage, or ``{"measured_at": x}`` = the output voltage
    measured in the swept case at set value x, e.g. the light-load end); a spec that states none keeps
    the old definition (DC: the rated output voltage; AC: each line's value in the rated case). The
    result names the denominator and lists every case's reading.
    """
    output = spec.get("output", {})
    axis = design_spec.QUANTITIES[ind["quantity"]].sweep
    stated = ind.get("denominator")
    reference = None
    if isinstance(stated, dict):
        at = stated["measured_at"]
        matches = [r for r in rows if isinstance(r.get("values", {}).get(axis), (int, float))
                   and abs(r["values"][axis] - at) <= 1e-9 * max(1.0, abs(at))]
        if len(matches) > 1:
            return _verdict(None, None, "", "", note=f"{_set_text(axis, at)} 匹配多个参考工况："
                            + "、".join(r["id"] for r in matches) + "。请将其他扫描量固定后分别计算。")
        reference = next(iter(matches), None)
    if output.get("kind") == "ac":
        rated = reference
        if stated is None:
            at = (((output.get("current") or {}).get("nominal") or design_spec.derive(spec)["output_current_a"])
                  if axis == "output_current" else spec["input"]["voltage"]["nominal"])
            rated = next((r for r in rows if r.get("values", {}).get(axis) == at), None)
        if (stated is None or isinstance(stated, dict)) and not rated:
            return _verdict(None, None, "", "", note=f"缺少 {_set_text(axis, at)} 参考工况的读数")
        if len(rows) < 2 or any(not r.get("end_window_complete") for r in rows):
            return _verdict(None, None, "", "", note="缺少各扫描工况的整周期线电压有效值")
        channels = {}
        for channel in (rated or rows[0])["voltage_rms"]:
            if any(channel not in r["voltage_rms"] for r in rows):
                return _verdict(None, None, "", "", note="扫描工况的线电压通道或额定参考值不可用")
            ref = stated if isinstance(stated, (int, float)) else rated["voltage_rms"][channel]
            if ref <= 0:
                return _verdict(None, None, "", "", note="扫描工况的线电压通道或额定参考值不可用")
            low = min(rows, key=lambda r: r["voltage_rms"][channel])
            high = max(rows, key=lambda r: r["voltage_rms"][channel])
            delta = high["voltage_rms"][channel] - low["voltage_rms"][channel]
            channels[channel] = {"value": delta/ref, "numerator_v": delta, "denominator_v": ref,
                                 "min_case": low["id"], "max_case": high["id"],
                                 "reference_case": rated["id"] if rated and not isinstance(stated, (int, float)) else None,
                                 "readings": {r["id"]: r["voltage_rms"][channel] for r in rows}}
        worst = max(channels, key=lambda c: channels[c]["value"])
        value = channels[worst]["value"]
        words = _denominator_basis(ind, axis) or "同线额定工况实测值"
        return {**_verdict(value <= ind["max"], value, "", f"各线电压整周期有效值的极差 ÷ {words}，取最差一路"),
                "channels": channels, "worst_signal": worst, "denominator_v": channels[worst]["denominator_v"],
                "denominator_basis": words}
    readings = [{"case": r["id"], axis: r.get("values", {}).get(axis), "output_voltage_v": r.get("output_voltage_end")}
                for r in rows]
    measured = [r for r in rows if r.get("output_voltage_end") is not None]
    listed = "；".join(f"{r['id']}（{_set_text(axis, r['values'][axis]) if isinstance(r.get('values', {}).get(axis), (int, float)) else '—'}）"
                      f"{r['output_voltage_end']:.7g} V" for r in measured)
    if len(measured) < 2:
        return {**_verdict(None, None, "", "", note="扫描工况没有都跑成功"), "readings": readings}
    low = min(measured, key=lambda r: r["output_voltage_end"])
    high = max(measured, key=lambda r: r["output_voltage_end"])
    if isinstance(stated, dict):
        if reference is None or reference.get("output_voltage_end") is None:
            return {**_verdict(None, None, "", "", note=f"分母要用 {_set_text(axis, stated['measured_at'])} 工况的实测输出电压，"
                                                        "这个工况没有读数"), "readings": readings}
        denominator, words = reference["output_voltage_end"], _denominator_basis(ind, axis)
    elif stated is not None:
        denominator, words = float(stated), _denominator_basis(ind, axis)
    else:
        nominal = (output.get("voltage") or {}).get("nominal")
        denominator = nominal or high["output_voltage_end"]
        words = "额定输出电压" if nominal else "各工况最高输出电压"
    numerator = high["output_voltage_end"] - low["output_voltage_end"]
    if denominator <= 0:
        return {**_verdict(None, None, "", "", note=f"{words}为 {denominator:g} V，调整率分母必须为正。"),
                "denominator_v": denominator, "reference_case": reference["id"] if reference else None, "readings": readings}
    value = numerator / denominator
    passed = value <= ind["max"]
    return {**_verdict(None if passed and len(measured) < len(rows) else passed, value, "",
                       f"各扫描工况最后 10% 平均输出电压的最大差 ÷ {words}",
                       note=f"{listed}；分母 {denominator:.7g} V（{words}）"),
            "numerator_v": numerator, "denominator_v": denominator, "denominator_basis": words,
            "min_case": low["id"], "max_case": high["id"],
            "reference_case": reference["id"] if reference else None, "readings": readings}


def _regulation_figures(verdict, ind, rows, bench, index):
    """Link the actual windows of the low/high cases to the cross-case limit."""
    from .readout_figure import write_figure
    if verdict["value"] is None:
        return
    by_id = {r["id"]: r for r in rows if r.get("voltage_window_s") and r["voltage_window_s"][0] < r["voltage_window_s"][1]}
    signal = verdict.get("worst_signal", bench["probes"]["output_voltage"])
    if not by_id or not isinstance(signal, str):
        return
    if signal in verdict.get("channels", {}):
        extremes = verdict["channels"][signal]
        ids = [extremes["min_case"], extremes["max_case"]]
    else:
        ordered = sorted(by_id, key=lambda case: by_id[case]["output_voltage_end"])
        ids = [ordered[0], ordered[-1]]
    figures = []
    for case_id in dict.fromkeys(ids):
        if case_id not in by_id:
            continue
        row = by_id[case_id]
        source = Path(row["waveforms"])
        wave = Wave(source, {}, signals=[signal])
        v = row.get("voltage_rms", {}).get(signal, row["output_voltage_end"])
        metric = design_spec.QUANTITIES[ind["quantity"]].label
        reading = {"statistic": metric, "window_s": row["voltage_window_s"], "unit": "%",
                   "limits": [None, 100*ind["max"]], "value": 100*verdict["value"], "worst_signal": signal,
                   "channels": {signal: {"value": 100*verdict["value"], "points": []}}}
        write_figure(source.with_name(f"sweep-{index}.svg"), wave.t, wave.column(signal), reading, trace_unit="V",
                     title=f"{ind['id']} · {case_id} · {signal} · {v:.7g} V")
        figures.append(reading["figure"])
    if figures:
        verdict.update(figure=figures[0], figures=figures)


# ---- the batch ------------------------------------------------------------------
# what a load or line regulation reads from each case, kept for the half-step comparison
HALF_STEP_READINGS = ("output_voltage_end", "voltage_rms", "voltage_window_s", "end_window_complete")


LOCAL_WORTH = 0.9         # a local half-step recheck is made when it costs at most this share of the whole rerun
LOCAL_ROWS = 2_000_000    # most rows of a half-step record that is halved in the reading windows only


def _row_window(row: dict):
    """The stretch of the record a judged row was read from, where the row says so."""
    return ((row.get("coverage") or {}).get("raw_s") or (row.get("readout") or {}).get("window_s")
            or row.get("window_s"))


def case_end(deck, timeout, since: float) -> float | None:
    """When the total wait of a case's run ends that was taken up at ``since`` (before its netlist was built): the
    caller's ``timeout`` or the table's, whichever comes first (_case_rows ``deadline``)."""
    return spice.first_end(spice.ends_after(timeout, since), spice.ends_after(deck.limits.get("timeout_s"), since))


def _case_rows(case, lay, ctx, deck, engine, stage, timeout, should_stop, bench, inds, spec,
               progress_dir=None, marks=None, records=None, deadline=None) -> tuple[dict, list]:
    """Simulate one case and judge its indicators.

    With ``progress_dir`` a long case stopped by its time budget continues from its finished parts
    when the same batch is run again.  A run that stops with "timestep too small" is made once more
    with the circuit's state saved at ten instants, so that the failing stretch alone is repeated
    from the last saved state with a smaller maximum step (long_run.py).  ``timeout``: the total wait of this run,
    everything made again after a stop included; the table's ``timeout_s`` holds too, whichever ends first.  None:
    CASE_TIMEOUT for each solver run, or the table's total.  ``deadline`` (spice.ends_after): when the total wait ends,
    for a wait that began before this call (case_end) or a run that is one try of several (_run: the half-step
    recheck).  ``marks``: instants where the state is saved from the start (the averaged stage of a two-stage case,
    two_stage.py).  ``records``
    (run_records.Records): earlier batches' finished runs; the same run there is read again instead."""
    from . import cycle_record, run_records
    # one end for all of it, the wait for another batch's run below included: the caller's or the table's, whichever
    # comes first; None when neither is set
    ends = spice.first_end(spice.ends_after(timeout) if deadline is None else deadline,
                           spice.ends_after(deck.limits.get("timeout_s")))
    wait = timeout or CASE_TIMEOUT
    cycle_record.enable(deck, bench, case, inds, spec, ctx.get("k", 1))
    (stage / "checkpoints.json").unlink(missing_ok=True)      # an earlier run's saved states are not this run's
    record_key = run_records.key(deck, engine, marks=marks)
    what = run_records.what_of(stage) if stage.name == "half_step" else case.id
    source = held = None
    waited = False
    if records is not None:
        # the same run another batch of the workspace is making now is waited for, not made twice
        source, held, waited = records.take_or_hold(record_key, stage, deck, engine, should_stop=should_stop,
                                                    timeout=spice.time_left(ends, wait))
    if source is not None:
        run_records.note("reused", what, source, saved_s=run_records.seconds_of(source), waited=waited or None)
        if marks is not None:
            records.take_segments(source, stage, engine)
        return _read_case(case, ctx, deck, stage, bench, inds, spec)
    why = records.why_not(record_key, what, stage, deck, engine) if records is not None else {}
    before = list(deck.notes)
    began = time.monotonic()
    more = dict(should_stop=should_stop, progress_dir=progress_dir, auto_timeout=timeout is None)
    try:
        try:
            if marks is None:
                # the rerun in parts below is tried before a looser tolerance is
                spice._simulate(deck, engine, stage, wait, loosen=False, deadline=ends, **more)
            else:
                spice.simulate_marked(deck, engine, stage, wait, marks, deadline=ends, **more)
        except spice.SpiceError as exc:
            # a run that stopped ("timestep too small", or the no-progress watch: SpiceStalled) is run again in
            # parts, each retried from its own start on smaller steps, then at a looser tolerance when the table
            # sets none (long_run)
            stopped = isinstance(exc, spice.SpiceStalled) or "timestep too small" in str(exc).lower()
            if (isinstance(exc, (spice.SpiceCancelled, spice.SpiceTimeout)) or not stopped or marks is not None
                    or isinstance(exc, spice.StartupRetryFailed) and not long_run.may_loosen(deck)):
                raise
            deck.stopped_s = time.monotonic() - began
            try:
                spice.simulate_marked(deck, engine, stage, wait, deadline=ends, **more)
            except spice.ContinuationRefused:
                raise exc from None
            except spice.SpiceTimeout as late:
                raise spice.SpiceTimeout(f"{exc}\n分段重跑，到时限还没跑完：{late}") from None
        if getattr(deck, "progress_cache", None):
            shutil.rmtree(deck.progress_cache, ignore_errors=True)
        took = time.monotonic() - began
        run_records.write(stage, record_key, [n for n in deck.notes if n not in before], deck=deck, engine=engine,
                          seconds=took, what=what)
        if records is not None:
            records.add(stage)
        if held is not None:
            held.release(stage)
    finally:
        deck.stopped_s = 0.0
        if held is not None:
            held.release()
    run_records.note("ran", what, stage, seconds=round(took, 1), why=why.get("why"), nearest=why.get("nearest"))
    return _read_case(case, ctx, deck, stage, bench, inds, spec)


def _case_wave(stage, ctx, bench) -> Wave:
    w = Wave(stage / "waveforms.csv", bench)
    # a stated measuring bandwidth (rule 2c iv): the record as it is, like an indicator's average: 0
    w.period_s = None if bench.get("output_bandwidth_hz") else ctx.get("period_s")
    return w


def _read_case(case, ctx, deck, stage, bench, inds, spec, *, w=None, figures=True) -> tuple[dict, list]:
    """Judge a case's indicators on the record in ``stage`` (``w``: that record, already read)."""
    w = w or _case_wave(stage, ctx, bench)
    info = dict(ok=True, stop=ctx["stop"], speedup=ctx["k"], model=ctx["model"], waveforms=str(stage / "waveforms.csv"))
    if ctx["model"] == "average" and ctx.get("line_leg_only"):
        info["line_leg_only"] = True
    if retried := spice.rerun_notes(deck.notes) + [n for n in deck.notes if n.startswith(
            (spice.FLOATING_INPUT_NOTE, spice.SETTLING_NOTE))]:
        info["notes"] = retried
    i0 = w.index(ctx["stop"] * (1 - END_FRACTION))
    if spec["output"].get("kind") == "ac":
        info.update(_ac_voltages(w, ctx, spec))
        swept = [inds[iid]["max"] for iid in case.indicators if design_spec.QUANTITIES[inds[iid]["quantity"]].sweep]
        if swept and (later := _ac_voltages_after_start_up(w, ctx, spec, min(swept))):
            info["after_start_up"] = later
    else:
        info["output_voltage_end"] = _mean(w.t, w.role("output_voltage"), i0, len(w.t) - 1)
        info["voltage_window_s"] = [w.t[i0], w.t[-1]]
        eps = spec_evidence.clock_tol(ctx["stop"])
        info["end_window_complete"] = (i0 < len(w.t) - 1 and w.t[0] <= ctx["stop"] * (1-END_FRACTION)
                                       and abs(w.t[-1] - ctx["stop"]) <= eps)
    rows = []
    for index, iid in enumerate(case.indicators, 1):
        ind = inds[iid]
        if design_spec.QUANTITIES[ind["quantity"]].sweep:
            continue
        try:
            verdict = judge(ind, w, ctx, spec, figure=stage / f"indicator-{index}.svg" if figures else None)
        except SpecRunError as exc:
            verdict = _verdict(None, None, design_spec.QUANTITIES[ind["quantity"]].unit, "", note=str(exc))
        apply_transient_rule(ind, verdict, ctx)
        if unseen := switching_only(ind, verdict, ctx, spec, bench):
            verdict["switching_only"] = unseen      # apply_switching_rule, once its windows and half step are in
        rows.append({"indicator": iid, "case": case.id, **verdict})
    return info, rows


def _local_parts(tr: dict, ts: float | None, stop: float, first: float, saved: list, *, whole=False):
    """How a local half-step rerun of a case read from ``first`` on would run, or None (the whole case instead):
    (checkpoint, start, turning instant, parts with the original steps, halved parts, refined range, cost
    against the whole rerun).  ``saved``: the original run's saved states, oldest first."""
    from . import half_step_local, long_run
    latest = 0.0 if whole else first - half_step_local.LEAD_WINDOWS * (stop - first)
    if latest <= 0 and not whole:
        return None
    saved = [c for c in saved if 0 < c["t"] <= latest + stop * 1e-12]
    for checkpoint in [*reversed(saved), None]:
        start = checkpoint["t"] if checkpoint else 0.0
        try:
            lead, turn = long_run.lead_plan(tr, ts, start, latest)
            tail, refined = long_run.tail_plan(tr, ts, turn, [first, stop])
            break
        except long_run.LimitError:
            continue
    else:
        return None
    parts = lead + tail
    if ts:
        # a sampled controller's code takes the time: it goes with the simulated length, whatever the step
        share = (stop - start) / stop
    else:
        original = (tr.get("fine_start") or stop) / tr["max_step"]
        if tr.get("fine_start"):
            original += (stop - tr["fine_start"]) / tr["fine_max_step"]
        share = sum((p.stop - p.start) / p.max_step for p in parts) / (2 * original)
    if share > LOCAL_WORTH and not whole:
        return None
    if start / tr["step"] + sum((p.stop - p.start) / p.step for p in parts) > LOCAL_ROWS:
        return None
    return checkpoint, start, turn, lead, tail, refined, share


def _tight_where_read(deck, case, ctx, inds, spec):
    """``deck`` with transient.trtol used from the earliest instant this case is read from (spice.tighten_from): a
    long case is solved in parts, and a part before the last one that is read must not run at the settling factor.
    A window that is only known from the record begins at the case's first event, or anywhere."""
    if not deck.read_trtol:
        return deck
    event = min((te for te, _ in ctx.get("events", ()) if te > 0), default=0.0)
    starts = []
    for iid in case.indicators:
        ind = inds[iid]
        if design_spec.QUANTITIES[ind["quantity"]].sweep:
            starts.append(ctx["stop"] * (1 - END_FRACTION))
            continue
        req = spec_evidence.rule(spec, ind) or {}
        window = spec_evidence.planned_reading_window(req, ctx, _native_start(ind, ctx, spec))
        after = window is None or ind["quantity"] in TRANSIENT_ALWAYS and not spec_evidence.full(req)
        starts.append(event if after else window[0])
    if starts:
        spice.tighten_from(deck, min(starts))
    return deck


def recheck_share(case, ctx, deck, inds, spec, marks=None, cost=None) -> float:
    """What the half-step rerun of a case costs against the run itself, told before either is made
    (run_cost.wait): 2 for the whole case at half the step, less when only the end of the record is read.

    A run in one piece saves no state, so its local rerun starts from t = 0 again and costs about as much as
    the run did; a run in parts (long_run) or the averaged stage of two (``marks``) goes on from a saved one.
    ``cost``: what a run of this deck in these parts takes (run_cost.wait); without it every step counts the same."""
    from . import half_step_local, long_run, run_budget
    stop, starts = ctx["stop"], []
    for iid in case.indicators:
        ind = inds[iid]
        if design_spec.QUANTITIES[ind["quantity"]].sweep:
            starts.append(stop * (1 - END_FRACTION))
            continue
        window = spec_evidence.planned_reading_window(spec_evidence.rule(spec, ind) or {}, ctx,
                                                      _native_start(ind, ctx, spec))
        starts.append(window[0] if window else 0.0)         # an event found in the record: it can be anywhere
    tr, ts = half_step_local.transient_of(deck)
    whole = 1.5 if ts else 2.0          # a sampled controller's code takes the same time at any step
    parts = long_run.with_checkpoints(deck.parts, stop, ts, marks) if marks is not None else deck.parts
    try:
        plan = _local_parts(tr, ts, stop, min(starts, default=0.0), [{"t": p.stop} for p in parts[:-1]])
    except (ValueError, ZeroDivisionError):
        plan = None
    if not plan or ts:
        return whole * plan[-1] if plan else whole
    cost = cost or (lambda ranges: sum(run_budget.stretches(deck, ranges)))
    return cost(run_budget._ranges(deck, plan[3] + plan[4])) / cost(run_budget._ranges(deck))


def _local_half_step(case, ctx, rows, info, sweeps, deck, engine, stage, timeout, should_stop, bench, inds, spec,
                     progress_dir=None, whole=False, records=None, ran_max_step=None, deadline=None):
    """The half-step recheck of a case, halving the steps only from before its reading windows on.

    None: rerun the whole case at half step, as before.  Every row with a verdict has to say
    which stretch of the record it was read from.  The halved steps start one window length
    before the earliest of them (half_step_local.py: the lead-in), at the turning instant.  Up
    to there the circuit runs as in the original case: from the last state the original run
    saved before that instant when it was long enough to run in parts (long_run.py), else from
    t = 0 with the original steps.  From the earliest window on the output interval is halved
    too.  The record of that run is judged like the original; the returned ``steps`` say what
    was refined, as step_check.halved does for a whole rerun.  The local run is made only when
    it costs at most LOCAL_WORTH of the whole rerun: the whole rerun checks the start-up too.

    ``whole``: every step is halved from t = 0 and only the record is local, halved from the
    earliest window on.  This is the whole rerun for a case whose record cannot be halved
    throughout (the row limit of one run): its parts each stay within that limit.

    ``ran_max_step`` (long_run.ran_max_step): the original run went through only with this smaller
    step; the rerun repeats and halves that, not the table's step.

    ``deadline``: when the total wait of the recheck ends, this try and the ones after it together (_run)."""
    from . import cycle_record, half_step_local, long_run, step_check
    allowed = spice.ends_after(timeout) if deadline is None else deadline
    cycle_record.enable(deck, bench, case, inds, spec, ctx.get("k", 1))
    stop = ctx["stop"]
    windows = [_row_window(r) for r in rows if r["status"] in ("pass", "fail")]
    if sweeps:
        windows.append(info.get("voltage_window_s"))
    if not windows or not all(w and len(w) == 2 and w[0] < w[1] for w in windows):
        return None
    first = min(w[0] for w in windows)
    tr, ts = half_step_local.transient_of(deck)
    tr = long_run.ran_with(tr, ran_max_step)
    planned = _local_parts(tr, ts, stop, first, long_run.load_checkpoints(stage / "checkpoints.json"), whole=whole)
    if planned is None:
        return None
    checkpoint, start, turn, lead, tail, refined, _ = planned
    parts = lead + tail
    from . import run_records
    half = stage / "half_step"
    shutil.rmtree(half, ignore_errors=True)
    half.mkdir()
    steps = {"max_step_s": [tr["max_step"], tr["max_step"] / 2], "record_step_s": [tail[-1].step * 2, tail[-1].step],
             "record": "window", "record_window_s": refined, "refined_s": refined}
    if not whole:
        steps.update(scope="local", restart_s=turn, state_from_s=start)
    if "fine_max_step" in tr:
        steps["fine_max_step_s"] = [tr["fine_max_step"], tr["fine_max_step"] / 2]
    if ran_max_step:
        steps["ran_max_step_s"] = ran_max_step        # the original run went through with this, not its table's step
    # the same rerun of the same record: its parts, the instant it restarts from and the record it restarts from
    record_key = run_records.key(deck, engine, kind="half_local", plan=[[p.start, p.stop, p.step, p.max_step]
                                                                         for p in parts],
                                 state_from_s=start, state_sha256=run_records.state_digest(checkpoint),
                                 whole=bool(whole), parent=run_records.stage_digest(stage))
    what = f"{case.id} half_step"
    source = held = None
    waited = False
    if records is not None and record_key["parent"]:
        source, held, waited = records.take_or_hold(record_key, half, deck, engine, should_stop=should_stop,
                                                    timeout=spice.time_left(allowed, timeout or CASE_TIMEOUT))
    if source is not None:
        run_records.note("reused", what, source, saved_s=run_records.seconds_of(source), waited=waited or None)
        half_info, half_rows = _read_case(case, ctx, deck, half, bench, inds, spec)
        return half_info, half_rows, steps
    why = (records.why_not(record_key, what, half, deck, engine)
           if records is not None and record_key["parent"] else {})
    before = list(deck.notes)
    began = time.monotonic()
    try:
        cache = None
        if progress_dir is not None:
            cache = Path(progress_dir) / f"half-{run_records.digest(record_key)[:32]}"
        (half / "circuit.cir").write_text(deck.text, encoding="ascii")
        resume = {"state": checkpoint["state"], "previous_s": checkpoint["previous_s"]} if checkpoint else None
        segments = long_run.run(deck, engine, half, timeout or CASE_TIMEOUT, should_stop, parts=parts, cache=cache,
                                resume=resume, loosen=True, deadline=allowed,
                                budget_s=step_check.total_wait(deck.limits["timeout_s"]))
        half_step_local.splice(stage / "waveforms.csv", half / "waveforms.csv", start, parts[0].step, deck.columns,
                              segments, cycle_edges=bool(deck.cycle_edges))
        for raw in half.glob("part*/*"):
            if raw.name != "circuit.cir":       # each part's netlist goes out with the result; its raw data does not
                shutil.rmtree(raw) if raw.is_dir() else raw.unlink()
        if cache is not None:
            shutil.rmtree(cache, ignore_errors=True)
        took = time.monotonic() - began
        if record_key["parent"]:
            run_records.write(half, record_key, [n for n in deck.notes if n not in before], deck=deck, engine=engine,
                              seconds=took, what=what)
            if records is not None:
                records.add(half)
            if held is not None:
                held.release(half)
    finally:
        if held is not None:
            held.release()
    run_records.note("ran", what, half, seconds=round(took, 1), why=why.get("why"), nearest=why.get("nearest"))
    half_info, half_rows = _read_case(case, ctx, deck, half, bench, inds, spec)
    return half_info, half_rows, steps


def _step_checked(rows: list, half: list | None, tolerance: float, error: str = "", steps: dict | None = None,
                  advice: str = "") -> None:
    """Keep a pass (or fail) only where the half-step run agrees on a denser record of the whole
    measured window; otherwise the row is 未收敛 (open)."""
    from . import step_check
    by_id = {r["indicator"]: r for r in half or []}
    for row in rows:
        if row["status"] not in ("pass", "fail"):
            continue
        other = by_id.get(row["indicator"])
        window = _row_window(row)
        if other is not None and steps is not None and not step_check.refined(steps, window):
            note = step_check.NOT_REFINED
            row.update(status="open", step_check={"converged": False, "refined": False, "note": note,
                                                  "record": steps.get("record"), "refined_s": steps.get("refined_s")})
        elif other is None:
            note = "步长减半复核没跑成" + (f"：{error}" if error else "") + "，不能判定"
            row.update(status="open", step_check={"converged": False, "note": note})
        else:
            # a row read by the waveform readout carries the limits it was judged against, in the value's unit
            readout = row["readout"] if isinstance(row.get("readout"), dict) else {}
            checked = step_check.verdict(row, other, tolerance, scale=row.get("step_scale", 0.0),
                                         limits=readout.get("limits"), statistic=readout.get("statistic"))
            row.update(status=checked["status"], step_check=checked["step_check"])
            note = checked["step_check"].get("note", "")
            if note and advice and "half_step_open" not in checked["step_check"]:
                note += "。" + advice
            note = note or checked["step_check"].get("margin_note", "")
        if other is not None:
            half_reading = {k: other[k] for k in ("witness_s", "window_s", "bench_peak") if k in other}
            for key, value in (("coverage", "raw_s"), ("readout", "window_s")):
                if window := (other.get(key) or {}).get(value):
                    half_reading[key] = {value: window}
            if half_reading:
                row["step_check"]["half_step_reading"] = half_reading
            if isinstance(twin := (other.get("readout") or {}).get("scope_settled"), dict):
                # the twin's own design reading of a ripple (a twin restarted near the window has no wait in it)
                row["step_check"]["scope_settled_half_step"] = twin
        if note:
            row["note"] = "，".join(filter(None, [row.get("note", ""), note]))


def run(layout: Layout, spec: dict, out_dir: str | Path, *, base_dir=None, profile=None, bench=None,
        only=None, ngspice=None, timeout=None, should_stop=None, step_check=None,
        progress_dir=None, two_stage=True, reuse=None, windows_at=None, averaged_max_step=None,
        record=None) -> dict:
    """``timeout``: the total wait of each case's run (of its half-step rerun again, and of each run of a switching
    window of a two-stage case), see _case_rows; None: the program's own wait (CASE_TIMEOUT), or the table's
    ``timeout_s``.
    ``step_check``: tolerance of the mandatory half-step rerun (default 2 %); False skips the
    rerun and leaves every pass and fail undecided.  ``progress_dir``: where a long case stopped by
    its time budget keeps its finished parts for the next run of the same batch.  ``two_stage``:
    a long switching case runs as an averaged whole and short switching windows (two_stage.py);
    False runs every case in one piece.  ``reuse``: earlier batches' output folders; a run made there of
    the same netlist, ngspice release and plan is read again instead of run (run_records.py), and the
    report lists under ``runs`` what was run and what was read again.  ``windows_at``: {case id: [instants]}
    where a two-stage case puts switching windows too (two_stage.windows_of extra).  ``averaged_max_step``:
    {case id: seconds}, the largest step of a two-stage case's averaged stage (two_stage.averaged_table).
    ``record``: after the report is written, one structured line per case is appended to a store beside it
    (sim_records.py: circuit, design values, condition, readings and verdicts as the report gives them; the
    report itself is not touched).  A dict names the ``store`` folder, the batch's ``origin`` and the caller's
    own ``theory`` / ``extra_readings``; False writes no lines."""
    from . import run_records
    with run_records.ledger() as runs:
        # a Records of the caller's (a workspace's: every batch there, and the runs being made now), or folders
        records = reuse if isinstance(reuse, run_records.Records) else run_records.Records(reuse) if reuse else None
        report = _run(layout, spec, out_dir, base_dir=base_dir, profile=profile, bench=bench, only=only,
                      ngspice=ngspice, timeout=timeout, should_stop=should_stop, step_check=step_check,
                      progress_dir=progress_dir, two_stage=two_stage, records=records, windows_at=windows_at,
                      averaged_max_step=averaged_max_step)
    report["runs"] = runs_summary(runs, records)
    out = Path(out_dir)
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if record is not False:
        from . import sim_records
        told = (("step_check", step_check, (None, True)), ("two_stage", two_stage, (True,)),
                ("windows_at", windows_at, (None,)), ("averaged_max_step", averaged_max_step, (None,)))
        options = {name: value for name, value, usual in told if not any(value is x for x in usual)}
        sim_records.keep(layout, spec, report, out, base_dir=base_dir, profile=profile, bench=bench,
                         options=options, **(record or {}))
    return report


def preflight_cases(layout, spec, bench=None, only=None):
    """Validate the selected batch before starting any case or consulting the solver/cache."""
    issues = design_spec.check(spec)
    if issues:
        raise SpecRunError("指标表有问题：" + "；".join(issues))
    layout, bench = measured_load(layout, bench_of(layout, bench))
    all_cases = design_spec.cases(spec)
    cases = all_cases
    if only:
        unknown = sorted(set(only) - {c.id for c in cases})
        if unknown:
            raise SpecRunError(f"没有工况 {unknown}；可选 {[c.id for c in cases]}")
        cases = [c for c in cases if c.id in only]
    inds = {i["id"]: i for i in spec["indicators"]}
    for case in cases:
        ctx = None
        for iid in case.indicators:
            ind = inds[iid]
            req = spec_evidence.rule(spec, ind)
            if not spec_evidence.event_cycle(req):
                continue
            prefix = f"{case.id}（{ind['condition']}，指标 {iid}）"
            if ctx is None:
                try:
                    _, ctx = apply_case(layout, bench, case.values, spec, check_rows=False)
                except (spice.SpiceError, SpecRunError) as exc:
                    raise SpecRunError(f"{prefix} 无法生成周期激励：{exc}") from exc
            if problem := spec_evidence.cycle_schedule_issue(ctx, req):
                raise SpecRunError(f"{prefix} 未开跑。{problem}")
    return layout, bench, all_cases, cases, inds


def plan_runs(layout: Layout, spec: dict, records, *, base_dir=None, profile=None, bench=None, only=None,
              ngspice=None, two_stage=True, windows_at=None, averaged_max_step=None, trial=True) -> dict:
    """What a batch of these cases would run and what it would read again, without running anything.

    Except, with ``trial``, a short trial of each circuit this workspace has no time for: its first few thousand
    steps in a temporary folder, some seconds each and TRIALS_S for all of them together (run_cost.Trials).
    ``trial`` False starts no solver at all: the time is then told at a general pace.

    Each case is laid out and its run prepared exactly as ``run`` does (apply_case, prepare_case, the record's
    edge rules), so its key is the one the batch would look up.  A case is ``reuse`` when a whole record of
    that key is in ``records`` (run_records.Records) or an earlier case of this batch makes the very run
    (``same_as``: two conditions that differ only in where they are read), ``waiting`` when another batch is
    making it now, else
    ``run`` with the reason (run_records.why_not: what differs from the nearest record of the same case) and
    its time: what the nearest record of the case took (``last_run_s``), and what the case will take in all,
    the run, its half-step rerun and the switching windows (``estimate_min``, run_cost.wait).  A
    case that cannot be laid out or keyed is ``run`` too, with the reason: when it cannot be told, the batch
    runs it.  The half-step rerun and the switching windows follow the first run (their keys hold its record's
    digest): a reused case reads them again where the source batch has them, a case that runs makes them anew.
    Nothing is written and no record is copied."""
    from . import cycle_record, long_run, run_cost, run_records
    layout, bench, _, cases, inds = preflight_cases(layout, spec, bench, only)
    engine = spice.executable(ngspice)
    if not engine:
        raise SpecRunError("未找到 ngspice，请在 API 与仿真设置中指定程序")
    rows, trials = [], run_cost.Trials(engine) if trial else None
    first: dict[str, str] = {}                      # the run's digest -> the case of this batch that makes it
    for case in cases:
        row = {"id": case.id}
        token = long_run.STREAM_CYCLE_ROWS.set(bool(cycle_record.rules_for(case, inds, spec)))
        try:
            lay, ctx = apply_case(layout, bench, case.values, spec, check_rows=False)
            deck, staged, marks, _ = prepare_case(lay, ctx, case, inds, profile, base_dir, two_stage=two_stage,
                                                  extra=(windows_at or {}).get(case.id, ()),
                                                  averaged_step=(averaged_max_step or {}).get(case.id))
            whole = deck                            # the switching deck of a two-stage case, whose windows it paces
            if marks is not None:
                lay, deck, ctx = staged["layout"], staged["deck"], staged["ctx"]
                row["two_stage"] = True
            cycle_record.enable(deck, bench, case, inds, spec, ctx.get("k", 1))
            record_key = run_records.key(deck, engine, marks=marks)
            found = records.find(record_key, engine=engine, preview=True) if records is not None else None
            if found is not None:
                source, record = found
                row.update(run="reuse", source=str(source))
                if (took := run_records.seconds_of(source, record)) is not None:
                    row["saved_s"] = round(took, 1)
                row["half_step_recorded"] = (source / "half_step" / run_records.KEY_FILE).is_file()
                if marks is not None:
                    from .model_compare import FOLDER, RECORD as SEGMENT
                    row["windows_recorded"] = len(list((source / FOLDER).glob("*/" + SEGMENT)))
            elif records is not None and (digest := run_records.digest(record_key)) in first:
                # two cases that differ only in where they are read: the batch makes the run once
                row.update(run="reuse", same_as=first[digest])
            else:
                digest = run_records.digest(record_key)
                first[digest] = case.id
                busy = records is not None and records.claims is not None and records.claims.busy(digest)
                why = records.why_not(record_key, case.id, None, deck, engine) if records is not None else {}
                last = None
                row.update(run="waiting" if busy else "run",
                           why="另一个任务正在跑同一段仿真，提交后会等它跑完直接读" if busy else
                           why.get("why", "没有给可复用的记录"))
                if why.get("nearest"):
                    row["nearest"] = why["nearest"]
                    if (took := run_records.seconds_of(Path(why["nearest"]))) is not None:
                        row["last_run_s"] = round(took, 1)      # what the same case took last time, half-step apart
                        last = run_records.steps_of(Path(why["nearest"]), deck), took
                row.update(run_cost.wait(deck, trials,
                                         recheck=partial(recheck_share, case, ctx, deck, inds, spec, marks),
                                         staged=staged if marks is not None else None, switching=whole, last=last))
        except (spice.SpiceError, SpecRunError, LayoutRejected, OSError, ValueError) as exc:
            row.update(run="run", why="排不出这个工况的运行计划，按要跑算：" + spice.brief(exc, 300))
        finally:
            long_run.STREAM_CYCLE_ROWS.reset(token)
        rows.append(row)
    saved = [r["saved_s"] for r in rows if "saved_s" in r]
    summary = {state: [r["id"] for r in rows if r["run"] == state] for state in ("reuse", "waiting", "run")}
    return {"cases": rows, "reuse": summary["reuse"], "waiting": summary["waiting"], "run": summary["run"],
            **({"trials": {"ran": trials.ran, "seconds": round(trials.seconds, 1)}} if trials and trials.ran else {}),
            **({"saved_s": round(sum(saved), 1)} if saved else {}),
            **({"not_reused": records.refused} if records is not None and records.refused else {})}


def runs_summary(runs: list, records=None) -> dict:
    """What a batch ran and what it read again (run_records.ledger), for its report.

    ``ran`` / ``reused``: how many runs of each; ``waited``: how many of the reused ones another batch was still
    making; ``ran_s``: what the runs made here took; ``saved_s``: what the reused ones took when they were made
    (the solver time reading them again saved; a record from before times were noted counts nothing);
    ``list``: every run (which, from where, and for one that ran, why no record served); ``not_reused``:
    records of the very run that could not be read, and why."""
    took = [r["seconds"] for r in runs if r["record"] == "ran" and "seconds" in r]
    saved = [r["saved_s"] for r in runs if r["record"] == "reused" and "saved_s" in r]
    out = {"ran": sum(r["record"] == "ran" for r in runs), "reused": sum(r["record"] == "reused" for r in runs),
           "list": runs}
    if waited := sum(1 for r in runs if r.get("waited")):
        out["waited"] = waited
    if took:
        out["ran_s"] = round(sum(took), 1)
    if saved:
        out["saved_s"] = round(sum(saved), 1)
    if records is not None and records.refused:
        out["not_reused"] = records.refused
    return out


def _run(layout, spec, out_dir, *, base_dir, profile, bench, only, ngspice, timeout, should_stop, step_check,
         progress_dir, two_stage, records, windows_at=None, averaged_max_step=None) -> dict:
    layout, bench, all_cases, cases, inds = preflight_cases(layout, spec, bench, only)
    engine = spice.executable(ngspice)
    if not engine:
        raise SpecRunError("未找到 ngspice，请在 API 与仿真设置中指定程序")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    from . import cycle_record, design_flow, design_margin, inrush, input_limit, load_rating, long_run, step_check as convergence
    checking = step_check is not False
    tolerance = convergence.tolerance_of(None if step_check in (None, True, False) else step_check)
    case_rows, results = [], []
    for number, case in enumerate(cases, 1):
        since = time.monotonic()
        background.report("case", id=case.id, number=number, of=len(cases))
        row = {"id": case.id, "values": case.values, "indicators": case.indicators}
        stage = out / case.id
        stage.mkdir(exist_ok=True)
        token = long_run.STREAM_CYCLE_ROWS.set(bool(cycle_record.rules_for(case, inds, spec)))
        deck = None
        try:
            lay, ctx = apply_case(layout, bench, case.values, spec, check_rows=False)
            # how the case runs: record step, parts, two stages (the switching deck itself is built here)
            deck, staged, marks, chosen = prepare_case(lay, ctx, case, inds, profile, base_dir, two_stage=two_stage,
                                                       extra=(windows_at or {}).get(case.id, ()),
                                                       averaged_step=(averaged_max_step or {}).get(case.id))
            if chosen:
                row["auto_run"] = chosen
            case_table = lay.to_dict()
            checks = {}
            # the limits this case is judged on: the energy budget says before the run when they cannot all hold
            judged = [inds[i] for i in case.indicators]
            speedup = ctx["k"]      # the speed-up apply_case put in (storage divided, times shortened)
            if limit := input_limit.check(case_table, spec, judged, speedup=speedup):
                checks["input_limit"] = limit
            if (rating := load_rating.check(case_table, spec, judged, speedup=speedup)) and not rating["ok"]:
                checks["load_rating"] = rating
            if checks:
                row.update(checks)
                background.report("case", id=case.id, number=number, of=len(cases), **checks)
            surge = inrush.check(case_table, limit_a=design_flow._limit_from_spec(spec), base_dir=base_dir)
            if surge and (surge["flagged"] or surge.get("pending")):
                row["inrush"] = surge
            (stage / "circuit.json").write_text(json.dumps(case_table, ensure_ascii=False, indent=1) + "\n",
                                                encoding="utf-8")
            switching_ctx = ctx
            if marks is not None:
                # stage one: the whole case on the averaged model of the same circuit
                lay, deck, ctx = staged.pop("layout"), staged.pop("deck"), staged.pop("ctx")
            info, rows = _case_rows(case, lay, ctx, deck, engine, stage, timeout, should_stop, bench, inds, spec,
                                    progress_dir, marks, records, deadline=case_end(deck, timeout, since))
            if marks is not None:
                from . import two_stage as staging
                staging.publish(stage, deck, staged["table"], staged.pop("profile"), base_dir)
            row.update(info)
            if surge and (surge.get("pending") or any(ev.get("unblocked") for ev in surge["events"])):
                # a closing only a run can settle (inrush.py): with this record
                if (seen := inrush.after_run(case_table, info["waveforms"], limit_a=surge.get("limit_a"), base_dir=base_dir)):
                    row.pop("inrush", None)
                    if seen["flagged"] or seen.get("pending"):
                        row["inrush"] = seen
            sweeps = any(design_spec.QUANTITIES[inds[i]["quantity"]].sweep for i in case.indicators)
            if checking and (sweeps or any(r["status"] in ("pass", "fail") for r in rows)):
                # mandatory before any verdict: the same case with the integration step and output interval halved
                half, error, half_info, steps = None, "", {}, {}
                # one total wait for all tries of the recheck: the local rerun, and the whole case when that one stops
                ends = spice.first_end(spice.ends_after(timeout),
                                       spice.ends_after(convergence.total_wait(deck.limits.get("timeout_s"))))
                stopped = None          # why the local rerun was given up for the whole case
                from .long_run import ran_max_step
                ran = ran_max_step(deck.notes, stage / "parts.json")        # a run that went through only on a smaller step: halve that
                def local(whole=False):
                    nonlocal stopped
                    try:
                        again = _tight_where_read(_deck(lay, profile, base_dir), case, ctx, inds, spec)
                        return _local_half_step(case, ctx, rows, info, sweeps, again, engine,
                                                stage, timeout, should_stop, bench, inds, spec, progress_dir, whole,
                                                records, ran_max_step=ran, deadline=ends)
                    except (spice.SpiceError, SpecRunError, OSError, ValueError) as exc:
                        if isinstance(exc, (spice.SpiceCancelled, spice.SpiceTimeout, spice.RunBudgetError)):
                            raise
                        shutil.rmtree(stage / "half_step", ignore_errors=True)      # the whole case instead
                        stopped = exc
                        return None
                try:
                    # halved steps only from before the reading windows on, where that saves time
                    done = local()
                    if not done:
                        ran_with = {"ran_max_step": ran} if ran else {}
                        lay_h, steps = convergence.halved(lay, **ran_with)
                        if steps["record"] == "kept" and 0 < ctx["settle"] < ctx["stop"]:
                            # too many rows for the whole run: at least the settled part on the halved grid
                            lay_h, steps = convergence.halved(lay, window=(ctx["settle"], ctx["stop"]), **ran_with)
                        if steps["record"] == "kept":
                            # still too many rows for one run: the record halved in the reading windows, in parts
                            done = local(whole=True)
                    if done:
                        half_info, half, steps = done
                    else:
                        (stage / "half_step").mkdir(exist_ok=True)
                        try:
                            again = _tight_where_read(_deck(lay_h, profile, base_dir), case, ctx, inds, spec)
                            half_info, half = _case_rows(case, lay_h, ctx, again, engine,
                                                         stage / "half_step", timeout, should_stop, bench, inds, spec,
                                                         progress_dir, records=records, deadline=ends)
                        except spice.SpiceTimeout as late:
                            if stopped is None:
                                raise
                            why, late = spice.brief(stopped, 160), spice.brief(late, 160)
                            raise spice.SpiceTimeout(f"只重跑读数窗口的复核停下了（{why}），改为从零整段复核，到时限还没跑完"
                                                     + ("" if late == why else f"：{late}")) from None
                    row["step_check"] = {**steps, "tolerance": tolerance,
                                         "output_voltage_end_half_step": half_info["output_voltage_end"],
                                         "half_step": {k: half_info[k] for k in HALF_STEP_READINGS if k in half_info}}
                except (spice.SpiceError, SpecRunError, OSError, ValueError) as exc:
                    if isinstance(exc, spice.SpiceCancelled):
                        raise
                    error = spice.brief(exc, 300)
                    row["step_check"] = {"error": error}
                    if isinstance(exc, spice.RunBudgetError):
                        from .run_budget import sample_points
                        row["budget"] = {"refused": str(exc), "estimate": exc.estimate,
                                         "sample_points": sample_points(spec, case.indicators)}
                    if isinstance(exc, spice.SpiceTimeout):
                        row["timed_out"] = True
                _step_checked(rows, half, tolerance, error, steps if half is not None else None,
                              advice=convergence.advice(lay))
            elif not checking:
                for r in rows:
                    if r["status"] == "pass":
                        r.update(status="open", note="，".join(filter(None, [r["note"], "未做步长减半复核，不判合格"])))
            if marks is not None:
                # stage two: short switching windows from the averaged run's saved states
                row["two_stage"] = _two_stage_windows(stage, staged, case, switching_ctx, rows, bench, inds, spec,
                                                      engine, tolerance, should_stop, number, len(cases), timeout)
            elif staged:
                row["two_stage"] = staged
            for r in rows:
                apply_switching_rule(inds[r["indicator"]], r, ctx, spec)
            results.extend(rows)
        except (spice.SpiceError, SpecRunError, OSError, ValueError) as exc:
            if isinstance(exc, spice.SpiceCancelled):
                raise
            row.update(ok=False, error=spice.brief(exc, 400))
            if floating := [n for n in getattr(deck, "notes", ()) if n.startswith(spice.FLOATING_INPUT_NOTE)]:
                row["notes"] = floating         # an input left floating by a loss: the likely place a run stops
            if stopped := spice.stop_report(exc):
                row["stopped"] = stopped
            if isinstance(exc, spice.SpiceTimeout):
                row["timed_out"] = True
            if isinstance(exc, spice.RunBudgetError):
                from .run_budget import sample_points
                row["budget"] = {"refused": str(exc), "estimate": exc.estimate,
                                 "sample_points": sample_points(spec, case.indicators)}
            for iid in case.indicators:
                if not design_spec.QUANTITIES[inds[iid]["quantity"]].sweep:
                    results.append({"indicator": iid, "case": case.id,
                                    **_verdict(None, None, "", "", note="仿真没跑成：" + row["error"])})
        finally:
            long_run.STREAM_CYCLE_ROWS.reset(token)
        case_rows.append(row)
    for index, ind in enumerate(spec["indicators"], 1):
        if design_spec.QUANTITIES[ind["quantity"]].sweep:
            available = {r["id"]: r for r in case_rows}
            rows = [available.get(c.id, {"id": c.id}) for c in all_cases if ind["id"] in c.indicators]
            if not any(r["id"] in available for r in rows):
                continue
            verdict = _regulation(ind, rows, spec)
            _start_up_sweep(verdict, ind, rows, spec)
            if verdict["status"] in ("pass", "fail"):
                if checking:
                    halves = [{**r, **r["step_check"]["half_step"]}
                              if "half_step" in r.get("step_check", {}) else None for r in rows]
                    if any(h is not None and not convergence.refined(r["step_check"], r.get("voltage_window_s"))
                           for r, h in zip(rows, halves)):
                        verdict.update(status="open", note="，".join(filter(None, [verdict["note"],
                                       convergence.NOT_REFINED])))
                    elif None in halves:
                        verdict.update(status="open", note="，".join(filter(None, [verdict["note"],
                                       "有工况的步长减半复核没跑成，不能判定"])))
                    else:
                        # a small difference of voltages: the change is weighed against the limit too
                        checked = convergence.verdict(verdict, _regulation(ind, halves, spec), tolerance,
                                                      scale=ind["max"])
                        verdict.update(status=checked["status"], step_check=checked["step_check"])
                        if checked["step_check"].get("note"):
                            verdict["note"] = "，".join(filter(None, [verdict["note"], checked["step_check"]["note"]]))
                elif verdict["status"] == "pass":
                    verdict.update(status="open", note="，".join(filter(None, [verdict["note"], "未做步长减半复核，不判合格"])))
            req = spec_evidence.rule(spec, ind)
            if req and (spec_evidence.metric_issues(req, ind)
                        or spec_evidence.full(req) or "cycle" in req
                        or any(not r.get("end_window_complete") for r in rows)
                        or any(req.get("model", "simulation") not in ("simulation", r.get("model")) for r in rows)):
                verdict = _verdict(None, verdict["value"], "", verdict["basis"], note="扫描工况缺少相符的原题范围或模型证据")
            _regulation_figures(verdict, ind, rows, bench, index)
            results.append({"indicator": ind["id"], "case": ",".join(r["id"] for r in rows),
                            **verdict})
    plan = {row["id"]: row for row in design_spec.plan(spec)}
    review = design_spec.source_review(spec)
    original = {r["indicator"]: r for r in review["rows"]}
    for iid in original.keys() - inds.keys():
        plan[iid] = {"label": "原题条款", "target": "—", "route": ""}
        results.append({"indicator": iid, "case": "—", **_verdict(None, None, "", "", note="原题条款没有对应指标")})
    for r in results:
        p = plan[r["indicator"]]
        if req := original.get(r["indicator"]):
            r["requirement"] = req["text"]
        r.update(label=p["label"], target=p["target"], route=p["route"], status_text=STATUS_TEXT[r["status"]],
                 value_text=_fmt(r["value"], r["unit"]))
    order = {iid: n for n, iid in enumerate(dict.fromkeys([*inds, *original]))}
    results.sort(key=lambda r: (order[r["indicator"]], r["case"]))
    summary = {s: sum(r["status"] == s for r in results) for s in STATUS_TEXT}
    review["unrun_cases"] = [c.id for c in all_cases if c not in cases]
    source_rows = [r["status"] for r in results if r["indicator"] in original]
    review["status"] = ("unverified" if not original else "fail" if "fail" in source_rows else
                        "open" if "open" in source_rows or review["unmapped_indicators"] or review["unrun_cases"]
                        else "pass")
    report = {"title": spec.get("title", ""), "confirmed": bool(spec.get("confirmed")), "summary": summary,
              "cases": case_rows, "results": results, "source_review": review,
              "note": "内置 ngspice 粗验：效率只含模型里的导通损耗；storage_speedup 的工况按电容缩小、时间压缩跑，"
                      "充电、保持时间已乘回倍数，恢复时间是控制环路的真实时间。"}
    # design first: how far each reading sits inside its limit, next to (not instead of) the verdict
    design_margin.annotate_cases(report, spec, layout.to_dict())
    bench_items.annotate(report, spec)
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (out / "report.md").write_text(format_text(report) + "\n", encoding="utf-8")
    with (out / "report.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["指标", "名称", "工况", "要求", "仿真值", "结论", "依据", "说明", "原题", "实测覆盖", "最差时刻(s)", "波形图"])
        for r in results:
            writer.writerow([r["indicator"], r["label"], r["case"], r["target"], r["value_text"],
                             r["status_text"], r["basis"], r["note"], r.get("requirement", ""),
                             json.dumps(r["coverage"], ensure_ascii=False) if "coverage" in r else "",
                             r.get("witness_s", ""), " | ".join(r.get("figures", [r.get("figure", "")]))])
    # judged: a whole-run record above the keep limit becomes the stretches the report read
    from .run_budget import trim_cases
    if trimmed := trim_cases(out, report):
        report["trimmed_records"] = trimmed
        removed = {record["file"]: record for record in trimmed}
        for case in case_rows:
            for detail in (case, (case.get("step_check") or {}).get("half_step") or {}):
                if record := removed.get(detail.get("waveforms")):
                    folder = Path(detail.pop("waveforms")).parent
                    detail["waveform_windows"] = str(folder / record["windows_file"])
                    detail["waveform_overview"] = str(folder / record["overview_file"])
        (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    report["files"] = [str(out / n) for n in ("report.json", "report.md", "report.csv")]
    return report


def _two_stage_plan(lay, ctx, deck, case, inds, profile, base_dir, extra=(), averaged_step=None, whole=None):
    """(what two_stage.plan says about this case, the instants to save the averaged state at or None).

    With instants, the record also holds the averaged layout, deck, case context and width to run.
    ``whole``: why the case cannot run in one piece (prepare_case): two stages whatever their estimate."""
    from . import run_budget, two_stage as staging
    staged = staging.plan(lay, ctx, deck, [inds[i] for i in case.indicators], extra, averaged_step, whole=whole)
    if not staged or not staged["used"]:
        return ({"used": False, "why": staged["why"]} if staged else None), None
    averaged = Layout.from_dict(staged["table"])
    try:
        averaged_deck, used = _deck_profile(averaged, profile, base_dir)
        recorded = spice.transient_values(staged["table"]["simulation"]["transient"])
    except (LayoutRejected, spice.SpiceError, ValueError) as exc:
        return {"used": False, "why": f"平均模型建不起来：{spice.brief(exc, 300)}"}, None
    averaged_est = run_budget.estimate(averaged_deck)
    if not staging.worth(staged, averaged_est["minutes"], averaged_est):
        return {"used": False, "why": (f"开关级整段预计 {staged['switching_estimate_min']:g} 分钟；平均全程加短窗不比它省一半，"
                                       "仍整段跑")}, None
    staged.update(layout=averaged, deck=averaged_deck, profile=used, timed=staging.timed_sources(averaged_deck.text.splitlines()),
                  ctx={**ctx, "model": "average", "period_s": None, "recorded_transient": recorded, "staged": True})
    return staged, staged.pop("marks")


def _two_stage_windows(stage, staged, case, ctx, rows, bench, inds, spec, engine, tolerance, should_stop,
                       number, count, timeout=None):
    from . import two_stage as staging

    def report(n, of, window):
        background.report("case", id=case.id, number=number, of=count, two_stage_window=n, two_stage_windows=of,
                          window_s=window)
    try:
        return staging.run_windows(stage, staged, case, ctx, rows, bench=bench, inds=inds, spec=spec, engine=engine,
                                   tolerance=tolerance, should_stop=should_stop, report=report, timeout=timeout)
    except (SpecRunError, OSError, ValueError) as exc:
        if isinstance(exc, spice.SpiceCancelled):           # SpiceError is a ValueError: a cancel goes up
            raise
        return {"used": True, "note": staging.NOTE, "error": spice.brief(exc, 300),
                "windows_note": "开关短窗没跑成：各行只有平均模型的读数"}


def _deck(lay, profile, base_dir):
    """Check at the requested or saved width. Older tables can fit either column width."""
    return _deck_profile(lay, profile, base_dir)[0]


def _deck_profile(lay, profile, base_dir):
    """The deck and the width it was made at (a later rebuild of the same deck needs both)."""
    profile = profile or lay.extra.get("profile")
    error = None
    for p in ([profile] if profile else ["ieee-single", "ieee-double"]):
        try:
            return spice.make_deck(lay, p, base_dir), p
        except (LayoutRejected, spice.SpiceError) as exc:
            error = exc
    raise error


def review_status(report: dict) -> str | None:
    """source_review's status as the results page counts the rows: a bench item (bench_items.whole) the
    grader left open is 待实测, not an open clause.  The report keeps the grader's own status."""
    from . import bench_items
    review = report.get("source_review") or {}
    if review.get("status") != "open":
        return review.get("status")
    original = {r.get("indicator") for r in review.get("rows") or [] if isinstance(r, dict)}
    left = any(r.get("status") == "open" and not bench_items.whole(r)
               for r in report.get("results") or [] if r.get("indicator") in original)
    return "open" if left or review.get("unmapped_indicators") or review.get("unrun_cases") else "pass"


def exit_code(report: dict, *, some_cases: bool = False) -> int:
    """The spec-run command's exit code: 1 when a reading fails or a bench estimate is outside its limit
    (a redesign either way), 2 when the report leaves something undecided, 0 otherwise.  ``some_cases``: the
    run was limited to some cases (--cases), so clauses of cases not run do not count as undecided.

    The counts are the results page's (bench_items.counts): a bench item is neither a pass nor undecided, so
    it does not send a batch caller after evidence the owner chose to skip (review of #427, 二.5: the
    12-05 supercap's case5 read 1 pass and 1 待实测 on the page and exited 2 on summary.open = 1).  Under
    bench_items "judge" no row is a bench item and the counts are the grader's summary, as before."""
    from . import bench_items
    shown = bench_items.counts(report)
    if shown["fail"] or shown["bench_over"]:
        return 1
    review = report["source_review"]
    incomplete = (shown["open"] or review["unmapped_indicators"]
                  or review_status(report) == "open" and not some_cases)
    return 2 if review["rows"] and incomplete else 0


def format_text(report: dict) -> str:
    from . import bench_items, design_margin, undecided
    s = bench_items.counts(report)
    review = report.get("source_review", {})
    shown = review_status(report)
    status = (STATUS_TEXT.get(shown, "尚无独立的原题条件，仅验证指标表")
              + ("，另有待实测项" if shown == "pass" and (s["bench"] or s["peak"]) else ""))
    # the undecided rows by what keeps them open (display only: the verdicts and the counts are the judging tool's)
    causes = undecided.counts_text(undecided.counts(undecided.open_rows(report["results"])))
    lines = [f"# {report['title'] or '指标批量验证'}", "", f"本表所列条款　{status}", "",
             f"合格 {s['pass']} 项，不合格 {s['fail']} 项，未判定 {s['open']} 项"
             + (f"（{causes}）" if s["open"] and causes else "")
             + (f"，{bench_items.LABEL} {s['bench']} 项（仿真只给估算，由实物测，不计入合格）" if s["bench"] else "") + "。"
             + (f"另有 {s['peak']} 项按一个开关周期平均判，含纹波的瞬时峰值是实测项估算"
                + (f"，其中 {s['peak_short']} 项估算越限或余量不够，要改设计" if s["peak_short"] else "") + "。"
                if s["peak"] else "")
             + ("" if report["confirmed"] else "（指标表尚未确认）"), "",
             "| 指标 | 名称 | 工况 | 要求 | 仿真值 | 结论 | 余量 | 依据 |", "|---|---|---|---|---|---|---|---|"]
    for r in report["results"]:
        basis = r["basis"] + (f"；{r['note']}" if r["note"] else "")
        if "witness_s" in r:
            basis += f"，见原始 {r['witness_s']:.9g} s"
        if cov := r.get("coverage"):
            if "raw_s" in cov:
                basis += f"，记录 {cov['raw_s'][0]:.9g}～{cov['raw_s'][1]:.9g} s"
            if "required_cycles" in cov:
                basis += f"，实测周期 {cov['observed_cycles']}/{cov['required_cycles']}"
                if cov.get("verified_cycles", cov["observed_cycles"]) < cov["observed_cycles"]:
                    basis += f"，时间容差内可确认 {cov['verified_cycles']} 个"
                if res := cov.get("cycle_resolution_s"):
                    basis += f"（平台时长按记录步长 {_fmt(res, 's')} 分辨，边沿不在记录点上时可差一个步长）"
        for fig in r.get("figures", [r["figure"]] if r.get("figure") else []):
            p = Path(fig)
            basis += f"　[波形图]({p.parent.name}/{p.name})"
        graded = r.get("margin") or {}
        margin = design_margin.CLASS_TEXT.get(graded.get("class"), "—")
        if graded.get("lacks") or graded.get("shown"):      # graded on something else than the reading shown
            basis += f"；{graded.get('lacks') or '余量按 ' + graded['shown'] + ' 评'}"
        verdict = r["status_text"] + (f"（{undecided.LABEL[undecided.cause(r)]}）"
                                      if r["status"] == "open" and not bench_items.whole(r) else "")
        if (bp := bench_items.of_row(r)) and bp["kind"] == "ripple_peak":
            basis += (f"；{bench_items.LABEL}：含纹波瞬时峰值 {bp['value_text']}（估算"
                      f"{design_margin.CLASS_TEXT.get((bp.get('margin') or {}).get('class'), '没读到数')}）"
                      if bp.get("value_text") else f"；{bench_items.LABEL}：{bp['why']}")
        elif bench_items.whole(r):
            basis += f"；{r['bench']['why']}"
        lines.append(f"| {r['indicator']} | {r['label']} | {r['case']} | {r['target']} | {r['value_text']} | "
                     f"{verdict} | {margin} | {basis} |")
    lines += ["", "工况："]
    for i, c in enumerate(report["cases"], 1):
        vals = design_spec.condition_text(c["values"])
        state = f"仿真 {c['stop']:.4g} s" + (f"（时间压缩 {c['speedup']:g} 倍）" if c.get("speedup", 1) != 1 else "") \
            if c.get("ok") else f"失败：{c.get('error')}"
        lines.append(f"{i}. {c['id']}：{vals}；{state}")
        for note in c.get("auto_run") or ():
            lines.append(f"   {note}")
        for key in ("where", "tried"):
            if detail := (c.get("stopped") or {}).get(key):
                lines.append(f"   {detail}")
    lines += ["", report["note"]]
    if dm := report.get("design_margin"):
        lines += ["", "余量：" + dm["next_step"]]
        for group in ("over", "thin"):
            for e in dm.get(group, []):
                lines.append(f"{e['indicator']}（{e['case']}）　{e['text']}　可调：" + "；".join(e.get("knobs", [])))
    if review.get("rows"):
        lines += ["", "原题与指标表对照"]
    for row in review.get("rows", []):
        lines.append(f"{row['indicator']}　{row['text']}　" + "，".join(row["differences"]))
    if review.get("unrun_cases"):
        lines.append("本次未运行的工况　" + "、".join(review["unrun_cases"]))
    if review.get("rows") and review.get("unmapped_indicators"):
        lines.append("尚无原题条件的指标　" + "、".join(review["unmapped_indicators"]))
    return "\n".join(lines)
