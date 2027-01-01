"""Prototype bench-test steps from a design spec (样机测试步骤).

The spec (``design_spec``) lists every graded indicator and the condition it is
measured at.  This module turns it into a procedure for the bench: the
instruments and their ranges, the safety notes, one test session per condition
(wiring, settings, the actions in time order) and, for every indicator, what to
read, how and what counts as a pass.  A record sheet (CSV) leaves the measured
value and the verdict blank for the tester.

Optional inputs make the steps concrete:

1. the circuit (its ``bench`` section names the input source, input switch,
   load, storage capacitor and measurement points; ``closed_loop`` gives the
   dead time and the controller's sensed signals);
2. a ``spec-run`` report: the simulated value of each indicator, shown as the
   expected reading;
3. a stress table: the voltage and current ranges of the probes, and a session
   that checks the real peaks against the chosen parts' ratings;
4. a magnetics design: the inductance to measure before power-up, saturation
   and the estimated temperature rise.

Nothing is simulated here and nothing is written to the circuit.  The thresholds
below are lab practice or standards, each named with where it comes from.
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path
import tempfile
from uuid import uuid4

from . import design_spec, spec_evidence, spice
from .layout import Layout

FORMAT = "circuit-drawer.bench-steps/1"

# Supply, load, switch and probe ratings sit this far above the largest expected value:
# the same 80 % loading the stress table uses for switch voltage (ECSS-Q-ST-30-11C k_v).
HEADROOM = 1.25
# ANSI/NCSL Z540.3 test uncertainty ratio: the instrument's resolution and error stay
# below a quarter of the band being judged.
TUR = 4
# IEC 62368-1 table 4, ES1 (touchable in normal use): 60 V dc, 42.4 V peak ac.
ES1_DC_V = 60.0
ES1_AC_PEAK_V = 42.4
# IEC 60950-1 1.2.8.10 hazardous energy level: 20 J stored at 2 V or more, or 240 VA available.
ENERGY_HAZARD_J = 20.0
POWER_HAZARD_VA = 240.0
# Power-supply datasheets state ripple with a 20 MHz bandwidth limit and a short ground spring.
RIPPLE_BANDWIDTH = "20 MHz"
# A current probe that shows the switching triangle keeps its corners at ten times fsw.
PROBE_BANDWIDTH_FACTOR = 10
# First power-up: current limit at 30 % of the rated input current (lab practice: enough
# to start at light load, small enough to stop a wiring fault before it burns a part).
FIRST_POWER_LIMIT = 0.3
# Inductance check before power-up: E-core gapped inductors are made to +/-10 %.
INDUCTANCE_TOL = 0.10
# Thermal steady state: lab practice, less than 1 K change over 10 minutes.
THERMAL_STABLE_K = 1.0
THERMAL_STABLE_MIN = 10
# IEC 61000-3-2 evaluates current harmonics up to the 40th order.
HARMONIC_ORDER = 40
# A timed reading (recovery, average window) spans at least this many scope samples.
SAMPLES_PER_FEATURE = 20
# Lab practice: record at least this many points over the whole capture, so the waveform
# still shows its shape between the events.
RECORD_POINTS = 10_000
# Single-step change on the bench load, from the simulation's 1 us edge (spec_run.EDGE).
SIM_EDGE_S = 1e-6

KIND_RANK = {"precheck": 0, "power_up": 1, "stress": 2, "steady": 3, "sweep": 4, "storage": 5,
             "load_step": 6, "input_event": 7, "thermal": 8}
KIND_TEXT = {"steady": "稳态", "sweep": "扫描", "storage": "储能充放电", "load_step": "负载阶跃",
             "input_event": "断电与复电", "thermal": "温升", "stress": "应力核对",
             "precheck": "上电前检查", "power_up": "首次上电"}
EVENT_TEXT = {"input_off": "断开输入", "input_on": "接通输入", "load": "负载跳到 {output_current:g} A",
              "input_voltage": "输入改到 {input_voltage:g} V"}
INSTRUMENTS = {
    "dc_source": "直流稳压电源",
    "ac_source": "交流电源（可调压，经隔离变压器）",
    "eload": "直流电子负载",
    "ac_load": "交流负载（电阻箱或交流电子负载）",
    "switch": "输入测试开关",
    "scope": "示波器",
    "vprobe": "电压探头",
    "dprobe": "高压差分探头",
    "iprobe": "直流电流探头（霍尔钳）",
    "dmm": "数字万用表",
    "power_analyzer": "功率分析仪",
    "thermo": "热电偶测温仪或热像仪",
    "lcr": "LCR 表",
    "storage_kit": "储能电容预置与放电工具",
}


class BenchStepsError(ValueError):
    pass


# ---- small helpers ---------------------------------------------------------------
def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _g(x, unit="", digits=4) -> str:
    if x is None:
        return "—"
    if unit == "s":
        if abs(x) < 1e-6:
            return f"{x * 1e9:.{digits}g} ns"
        if abs(x) < 1e-3:
            return f"{x * 1e6:.{digits}g} µs"
        if abs(x) < 1:
            return f"{x * 1e3:.{digits}g} ms"
        return f"{x:.{digits}g} s"
    if unit == "%":
        return f"{x * 100:.{digits}g}%"
    return f"{x:.{digits}g} {unit}".rstrip()


def _hz(x) -> str:
    if x is None:
        return "—"
    if abs(x) >= 1e6:
        return f"{x / 1e6:.4g} MHz"
    if abs(x) >= 1e3:
        return f"{x / 1e3:.4g} kHz"
    return f"{x:.4g} Hz"


def nice_div(limit: float) -> float:
    """Largest 1-2-5 scope setting not above limit (per division)."""
    if not limit or limit <= 0:
        return 0.0
    exp = math.floor(math.log10(limit))
    for m in (5, 2, 1):
        if m * 10 ** exp <= limit * (1 + 1e-9):
            return m * 10 ** exp
    return 10 ** (exp - 1) * 5


def nice_up(value: float) -> float:
    """Smallest 1-2-5 setting not below value."""
    if not value or value <= 0:
        return 0.0
    exp = math.floor(math.log10(value))
    for m in (1, 2, 5, 10):
        if m * 10 ** exp >= value * (1 - 1e-9):
            return m * 10 ** exp
    return 10 ** (exp + 1)


def _div(limit: float, unit: str = "V") -> str:
    """A 1-2-5 setting per division, or the most sensitive range when the band has no width."""
    step = nice_div(limit)
    return f"{_g(step, unit)}/div" if step else "最灵敏的档位"


def _values(cond: dict, key: str, default=None) -> list:
    v = cond.get(key, default)
    if v is None:
        return []
    return list(v) if isinstance(v, list) else [v]


# ---- reading the optional inputs ---------------------------------------------------
def report_kind(data) -> str | None:
    if not isinstance(data, dict):
        return None
    if data.get("format") == "circuit-drawer.magnetics/1":
        return "magnetics"
    if {"rows", "factors", "windows"} <= data.keys():
        return "stress"
    if {"results", "summary", "cases"} <= data.keys():
        return "spec_run"
    return None


REPORT_NAMES = ("report.json", "stress.json", "magnetics.json")


def load_reports(paths) -> dict:
    """Read spec-run, stress and magnetics reports (files, or folders holding them)."""
    found: dict = {}
    for raw in paths or []:
        path = Path(raw)
        files = [path] if path.is_file() else sorted(
            p for name in REPORT_NAMES for p in [*path.glob(name), *path.glob("*/" + name)])
        if not files:
            raise BenchStepsError(f"{raw}：找不到 report.json、stress.json 或 magnetics.json")
        for f in files:
            try:
                data = json.loads(f.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError) as exc:
                raise BenchStepsError(f"{f}：读不出 JSON（{exc}）") from exc
            kind = report_kind(data)
            if kind is None:
                raise BenchStepsError(f"{f}：不是批量判定、应力表或磁件设计的报告")
            if kind in found:
                raise BenchStepsError(f"给了两份{_REPORT_TEXT[kind]}：{found[kind]['_path']} 和 {f}")
            found[kind] = {**data, "_path": str(f)}
    return found


_REPORT_TEXT = {"spec_run": "批量判定报告", "stress": "应力表", "magnetics": "磁件设计"}


class Circuit:
    """What the procedure needs from the circuit table; empty when no circuit is given."""

    def __init__(self, layout: Layout | None, bench: dict | None = None):
        self.layout = layout
        self.bench: dict = {}
        self.probes: dict = {}
        self.components: dict = {}
        self.kinds: dict = {}
        self.ground = None
        self.notes: list = []
        if layout is None:
            return
        from . import spec_run
        self.kinds = {e.id: e.kind for e in layout.elements}
        sim = layout.extra.get("simulation") if isinstance(layout.extra.get("simulation"), dict) else {}
        self.components = sim.get("components") or {}
        self.ground = sim.get("ground")
        self.probes = {p.get("name"): p for p in sim.get("probes", []) if isinstance(p, dict)}
        try:
            self.bench = spec_run.bench_of(layout, bench)
        except spec_run.SpecRunError as exc:
            self.notes.append(f"电路的 bench 段不可用（{exc}），测量点按通用说法写。")

    def role(self, role: str) -> str | list[str] | None:
        return self.bench.get(role)

    def where(self, probe_role: str) -> str | None:
        """Where on the board a bench probe sits, e.g. 'Cbus 两端（v_bus）'."""
        name = (self.bench.get("probes") or {}).get(probe_role)
        if not name:
            return None
        if isinstance(name, list):
            return "、".join(self._probe_location(n) for n in name)
        return self._probe_location(name)

    def _probe_location(self, name):
        p = self.probes.get(name.lstrip("-"), {})
        if p.get("kind") == "voltage":
            pos, neg = p.get("positive", ""), p.get("negative", "")
            a, b = pos.split(".")[0], neg.split(".")[0]
            spot = f"{a} 两端" if a == b else f"{pos}（+）与 {neg}（−）之间"
            return f"{spot}（仿真通道 {name.lstrip('-')}）"
        if p.get("kind") == "current":
            return f"{p.get('element')} 支路（仿真通道 {name.lstrip('-')}）"
        return f"仿真通道 {name.lstrip('-')}"

    def value(self, ref: str | None, key: str = "value") -> float | None:
        cfg = self.components.get(ref) if ref else None
        if not isinstance(cfg, dict) or key not in cfg:
            return None
        try:
            return spice.number(cfg[key], f"{ref}.{key}")
        except spice.SpiceError:
            return None

    def switching_frequency(self) -> float | None:
        freqs = [self.value(ref, "frequency") for ref, kind in self.kinds.items() if kind in spice.GATED]
        freqs = [f for f in freqs if f]
        return max(freqs) if freqs else None

    def pwm_outputs(self) -> list:
        loop = self.layout.extra.get("closed_loop") if self.layout else None
        outs = (loop or {}).get("outputs") or {}
        return [o for o in outs.values() if isinstance(o, dict)]

    def sensed(self) -> list:
        """Controller inputs read from a measurement channel: (input name, where, filter)."""
        loop = self.layout.extra.get("closed_loop") if self.layout else None
        rows = []
        for name, cfg in ((loop or {}).get("inputs") or {}).items():
            if isinstance(cfg, dict) and cfg.get("probe"):
                p = self.probes.get(cfg["probe"], {})
                spot = (f"{p.get('positive')}－{p.get('negative')}" if p.get("kind") == "voltage"
                        else f"{p.get('element')} 电流" if p.get("kind") == "current" else cfg["probe"])
                flt = cfg.get("filter")
                if flt is not None:
                    try:
                        flt = _g(spice.number(flt, "filter"), "s")
                    except spice.SpiceError:
                        flt = str(flt)
                rows.append((name, cfg["probe"], spot, flt))
        return rows

    def switches(self) -> list:
        driven = {s for o in self.pwm_outputs() for s in [*o.get("switches", []), *o.get("complement", [])]}
        pwm = [ref for ref, kind in self.kinds.items() if kind in spice.GATED and ref != self.role("input_switch")
               and (ref in driven or "frequency" in (self.components.get(ref) or {}))]
        return pwm


# ---- the numbers every session uses -----------------------------------------------
def ratings(spec: dict, circuit: Circuit, reports: dict) -> dict:
    """Largest voltages, currents and powers the bench will see, each with where it came from."""
    inp, out = spec["input"], spec["output"]
    derived = design_spec.derive(spec)
    vin = inp["voltage"]
    vin_max = vin.get("max", vin["nominal"])
    ac_in = inp.get("kind") == "ac"
    vin_peak = vin_max * math.sqrt(2) if ac_in and vin.get("measure", "rms") != "peak" else vin_max
    vout = out["voltage"]
    vout_max = vout.get("max", vout["nominal"])
    conds = spec["conditions"]
    load_currents = [x for c in conds.values() for x in _values(c, "output_current")]
    load_currents += [ev["output_current"] for c in conds.values() for ev in c.get("events") or []
                      if ev.get("kind") == "load"]
    cur = out.get("current") or {}
    iout_max = max([derived["output_current_a"], cur.get("max", 0) or 0, *load_currents])
    input_limits = [i["max"] for i in spec["indicators"] if i["quantity"] == "input_current"]
    iin_max = max([derived["input_current_max_a"], *input_limits])
    basis_in = "最低输入电压下的输入电流" + ("、输入电流指标" if input_limits else "")
    storage_v = [x for c in conds.values() for x in _values(c, "storage_voltage")]
    storage_v += [i[k] for i in spec["indicators"] if i["quantity"] == "storage_voltage" for k in ("min", "max") if k in i]
    storage_v += [i["level"] for i in spec["indicators"] if i["quantity"] == "charge_time"]
    r = {"vin_max": vin_max, "vin_peak": vin_peak, "vout_max": vout_max, "iout_max": iout_max,
         "pout_max": vout_max * iout_max, "iin_max": iin_max, "iin_basis": basis_in,
         "storage_v_max": max(storage_v) if storage_v else None,
         "storage_v_min": min(storage_v) if storage_v else None,
         "fsw": circuit.switching_frequency(),
         # Only the ports are known from the spec.  Inside the board (a boosted bus, resonant tanks,
         # leakage spikes) and against earth nothing is known until a stress table or the lab says so.
         "port_v_max": max(vin_peak, vout_max, *(storage_v or [0])), "port_v_basis": "输入、输出和储能端口电压",
         "across_v_max": None, "across_v_basis": None,
         "i_peak": max(iin_max, iout_max), "i_peak_basis": "输入、输出端口电流"}
    stress = reports.get("stress")
    if stress:
        volts, amps = [], []
        for row in stress["rows"]:
            for key, m in row.get("metrics", {}).items():
                if not _num(m.get("full")):
                    continue
                if key in ("blocking_v", "reverse_v", "cap_peak_v"):
                    volts.append((abs(m["full"]), row["ref"]))
                elif key in ("peak_a", "inductor_peak_a", "forward_peak_a", "winding_peak_a"):
                    amps.append((abs(m["full"]), row["ref"]))
            freq = row.get("metrics", {}).get("frequency_hz", {}).get("steady")
            if _num(freq) and not r["fsw"]:
                r["fsw"] = freq
        if volts:
            top = max(volts)
            r["across_v_max"], r["across_v_basis"] = (
                (top[0], f"应力表 {top[1]} 两端全程峰值") if top[0] > r["port_v_max"]
                else (r["port_v_max"], r["port_v_basis"]))
        if amps and max(amps)[0] > r["i_peak"]:
            r["i_peak"], r["i_peak_basis"] = max(amps)[0], f"应力表 {max(amps)[1]} 全程峰值"
    storage = circuit.role("storage")
    cap = circuit.value(storage)
    r["storage_ref"], r["storage_c"] = storage, cap
    if cap and r["storage_v_max"]:
        r["storage_energy_j"] = cap / 2 * r["storage_v_max"] ** 2
    return r


# ---- one reading per indicator ------------------------------------------------------
def _band(ind):
    return f"{ind['target'] - ind['tolerance']:g}～{ind['target'] + ind['tolerance']:g} V"


def reading(ind: dict, spec: dict, circuit: Circuit, cond: dict) -> dict:
    """How to read one indicator on the bench: instruments, channels, method and pass rule."""
    q = design_spec.QUANTITIES[ind["quantity"]]
    name = ind["quantity"]
    out_at = circuit.where("output_voltage") or "输出端子"
    out_kind = spec["output"].get("kind")
    measure = (spec["output"].get("voltage") or {}).get("measure", "dc")
    req = spec_evidence.rule(spec, ind) or {}
    ind = spec_evidence.measurement(ind, req)
    full = spec_evidence.full(req)
    window_all = full or ind.get("window") == "all"
    settle = cond.get("settle")
    after_settle = ("从适用区间起点" if full else "从开机起" if settle == 0 else
                    f"开机 {_g(settle, 's')} 之后" if settle else "开机稳定之后")
    use, roles, how, rule = set(), set(), "", ""
    if name == "output_voltage":
        if window_all:
            use |= {"scope", "vprobe"}
            roles.add("output_voltage")
            how = (f"示波器直流耦合测 {out_at}，偏置设 {ind['target']:g} V、{_div(ind['tolerance'] / 2)}，"
                   f"{after_settle}整段记录，读最低和最高点")
            rule = f"整段都在 {_band(ind)} 内"
        else:
            use |= {"power_analyzer"} if out_kind == "ac" else {"dmm"}
            what = {"rms": "有效值", "line_rms": "线电压有效值", "phase_rms": "相电压有效值",
                    "peak": "峰值", "dc": "直流"}.get(measure, "直流")
            how = (f"{'功率分析仪' if out_kind == 'ac' else '万用表直流档'}在 {out_at} 读{what}"
                   f"（表笔夹在板上端子，不夹在负载端），稳定后读数，分辨率不大于 {_g(ind['tolerance'] / TUR, 'V')}")
            rule = f"读数在 {_band(ind)} 内"
    elif name == "output_current":
        use.add("dmm")
        how = "万用表电流档或分流器串在输出线上读平均值（不只看电子负载的显示）"
        rule = f"读数在 {ind['target'] - ind['tolerance']:g}～{ind['target'] + ind['tolerance']:g} A 内"
    elif name == "output_frequency":
        use.add("power_analyzer")
        how = f"功率分析仪或示波器频率测量读 {out_at} 的基波频率"
        rule = f"读数在 {ind['target'] - ind['tolerance']:g}～{ind['target'] + ind['tolerance']:g} Hz 内"
    elif name == "output_ripple":
        use |= {"scope", "vprobe"}
        how = (f"示波器交流耦合、带宽限制 {RIPPLE_BANDWIDTH}、{_div(ind['max'] / 4)}，探头摘掉地线夹改用接地弹簧，"
               f"针尖和地直接点在 {out_at}（输出负端须是已确认的对地点，否则用差分探头）；"
               "时基放到能看到至少 10 个开关周期，读峰峰值")
        rule = f"峰峰值 ≤ {_g(ind['max'], 'V')}"
    elif name == "power_factor":
        use.add("power_analyzer")
        how = "功率分析仪接输入端，读功率因数 λ = P / S"
        rule = f"λ ≥ {ind['min']:g}"
    elif name in ("thd_input_current", "thd_output_voltage"):
        use.add("power_analyzer")
        port = "输入电流" if name == "thd_input_current" else "输出电压"
        how = f"功率分析仪谐波模式读{port} THD，计到第 {HARMONIC_ORDER} 次"
        rule = f"THD ≤ {_g(ind['max'], '%')}"
    elif name == "efficiency":
        if ind.get("source") == "storage":
            use |= {"dmm", "scope", "vprobe"}
            roles |= {"storage_voltage", "output_voltage"}
            how = ("电容端口效率：用“上电前检查”里实测的电容量 C；记下放电开始和结束时的电容电压 V1、V2，"
                   "同时记录输出电压和负载电流；η = 输出能量 ÷ ½·C·(V1² − V2²)，输出能量 = Σ Vout·Iout·Δt"
                   "（恒流负载时为 Vout 平均 × Iout × 放电时长）")
        else:
            use |= {"power_analyzer"} if "ac" in (spec["input"].get("kind"), out_kind) else {"dmm"}
            how = ("四块万用表分别读输入电压、输入电流、输出电压、输出电流（电压表笔夹在板上端子，"
                   "电流串在线上），热稳定后同时读数；η = Vout·Iout ÷ (Vin·Iin)")
        rule = f"η ≥ {_g(ind['min'], '%')}"
    elif name in ("load_regulation", "line_regulation"):
        use.add("dmm")
        key = "output_current" if name == "load_regulation" else "input_voltage"
        pts = "、".join(f"{v:g}" for v in _values(cond, key))
        how = (f"在 {out_at} 用万用表直流档，{'负载电流' if key == 'output_current' else '输入电压'}"
               f"依次取 {pts} {'A' if key == 'output_current' else 'V'}，每点稳定后读 Vout")
        nominal = spec["output"]["voltage"]["nominal"]
        rule = (f"(Vout 最大 − Vout 最小) ÷ {nominal:g} V ≤ {_g(ind['max'], '%')}"
                f"，即两端差 ≤ {_g(ind['max'] * nominal, 'V')}")
    elif name == "temperature_rise":
        use.add("thermo")
        how = (f"热电偶贴在发热件表面（开关管外壳、电感线圈和磁芯、电流最大的电容），另放一支测室温；"
               f"连续运行到 {THERMAL_STABLE_MIN} 分钟内变化不超过 {THERMAL_STABLE_K:g} K")
        rule = f"最高温度 − 室温 ≤ {ind['max']:g} K"
    elif name in ("recovery_time", "holdup_time"):
        use |= {"scope", "vprobe"}
        roles.add("output_voltage")
        after = ind.get("after", "input_off" if name == "holdup_time" else None)
        after = after or ((cond.get("events") or [{}])[0].get("kind"))
        trig = _trigger_text(after, circuit)
        base = f"示波器直流耦合测 {out_at}，偏置 {ind['target']:g} V、{_div(ind['tolerance'] / 2)}；{trig}"
        if name == "recovery_time":
            dwell = ind["max"] / 2
            how = (base + f"。从事件时刻量到输出最后一次回到 {_band(ind)} 的时刻"
                   f"（回来后至少 {_g(dwell, 's')} 不再越界才算稳住，与仿真判定相同）")
            rule = f"恢复时间 ≤ {_g(ind['max'], 's')}，每次事件都要满足"
        else:
            allow = ind.get("recovery")
            how = (base + "，时基放到能看完整段保持时间（或用滚动模式）。从断开输入起量到输出第一次越出 "
                   f"{_band(ind)} 的时刻")
            if allow:
                how += f"；断开后 {_g(allow, 's')} 内回到并稳住之前的切换跌落不计（题目允许），之后任何越界都停止计时"
            else:
                how += "；越界后又回来也不再接着计"
            rule = f"连续保持时间 ≥ {_g(ind['min'], 's')}"
    elif name == "charge_time":
        use |= {"scope", "vprobe"}
        roles.add("storage_voltage")
        where = circuit.where("storage_voltage") or "储能端"
        how = (f"示波器（或万用表记录功能）测 {where} 电压，从接通充电起计时，读到 {ind['level']:g} V 的时刻")
        rule = f"充电时间 ≤ {_g(ind['max'], 's')}"
    elif name in ("input_current", "storage_current"):
        use |= {"scope", "iprobe"}
        roles.add(name)
        where = circuit.where(name) or ("输入线" if name == "input_current" else "储能电容引线")
        avg = ind.get("average")
        charging = name == "storage_current"         # limited as a charging current: positive into the bank
        arrow = "箭头指向电流流入储能电容组的方向，充电为正" if charging else "箭头指向电流流入样机的方向"
        size = "正方向（充电）的最大值，负方向（电容组向外放电）不计" if charging else "最大绝对值"
        how = f"电流钳夹在 {where}（{arrow}），{after_settle}整段记录"
        if avg:
            how += (f"；导出波形按 {_g(avg, 's')} 滑动平均后取{size}（示波器数学函数或高分辨率采集，"
                    f"采样间隔不大于 {_g(avg / SAMPLES_PER_FEATURE, 's')}）")
        else:
            how += f"，读瞬时{size}"
        rule = f"{'滑动平均' if avg else '瞬时'}最大值 ≤ {ind['max']:g} A"
    elif name == "storage_voltage":
        use |= {"scope", "vprobe"}
        roles.add("storage_voltage")
        where = circuit.where("storage_voltage") or "储能端"
        how = f"示波器直流耦合测 {where}，整段记录，读最低和最高点"
        lim = [f"≥ {ind['min']:g} V" if "min" in ind else "", f"≤ {ind['max']:g} V" if "max" in ind else ""]
        rule = "整段 " + " 且 ".join(x for x in lim if x)
    if not how or not rule:
        raise BenchStepsError(f"指标 {ind['id']}（{q.label}）还没有台架读法，请在 bench_steps.reading 里补上")
    if (full or "statistic" in req) and name in ("output_voltage", "output_current"):
        statistic = req.get("statistic", "samples")
        desc = {"samples": "逐点检查并记录最大偏差及其时刻", "mean": "读整段平均值",
                "rms": "读整段有效值", "peak": "读最大绝对值"}
        use, roles = {"scope", "vprobe" if name == "output_voltage" else "iprobe"}, {name}
        period = "从适用区间起点" if full else (after_settle if window_all else "在工况末段 10% 时间内")
        how = f"{period}记录{circuit.where(name) or q.label}，{desc[statistic]}"
        rule = f"{desc[statistic]}，满足 {ind['target']-ind['tolerance']:g}～{ind['target']+ind['tolerance']:g} {q.unit}"
    if req:
        how += "。原题要求　" + req["text"]
        for key, label in (("start", "起点"), ("end", "终点")):
            if edge := req.get(key):
                how += f"。{label}取 {edge['signal']} 的{'上升' if edge['edge']=='rising' else '下降'}沿 {edge['level']:g}"
        if entry := req.get("entry"):
            how += f"。入口核对 {entry['signal']} 为 {entry['value']:g} ± {entry.get('tolerance', 0):g}"
        if state := req.get("while"):
            limits = "，".join(f"{op} {state[key]:g}" for key, op in (("min", "≥"), ("max", "≤")) if key in state)
            how += f"。持续记录 {state['signal']}，只取满足 {limits} 的区间"
        if cy := req.get("cycle"):
            how += f"。在 {cy['signal']} 波形上逐段计时，核实 {cy['count']} 个完整周期"
    return {"id": ind["id"], "quantity": name, "label": q.label, "instruments": sorted(use),
            "roles": sorted(roles), "how": how, "rule": rule}


def _trigger_text(kind: str | None, circuit: Circuit) -> str:
    if kind in ("input_off", "input_on"):
        sw = circuit.role("input_switch")
        edge = "下降沿" if kind == "input_off" else "上升沿"
        return (f"另一通道测测试开关样机侧的输入电压{f'（仿真里 {sw} 的位置）' if sw else ''}，"
                f"单次触发、{edge}，触发时刻即事件时刻")
    if kind == "load":
        return "用电子负载的触发输出或电流钳通道的电流跳变边沿单次触发，触发时刻即事件时刻"
    if kind == "input_voltage":
        return "另一通道测输入电压，在电压跳变处单次触发"
    return "单次触发"


# ---- sessions -----------------------------------------------------------------------
def session_kind(cond: dict, inds: list) -> str:
    kinds = {ev.get("kind") for ev in cond.get("events") or []}
    if any(i["quantity"] == "temperature_rise" for i in inds):
        return "thermal"
    if kinds & {"input_off", "input_on", "input_voltage"}:
        return "input_event"
    if "load" in kinds:
        return "load_step"
    if any(isinstance(cond.get(k), list) for k in design_spec.CONDITION_FIELDS):
        return "sweep"
    if "storage_voltage" in cond:
        return "storage"
    return "steady"


def _event_lines(cond: dict, circuit: Circuit) -> list:
    events = cond.get("events") or []
    lines, prev = [], 0.0
    sw = circuit.role("input_switch")
    for ev in events:
        text = EVENT_TEXT[ev["kind"]].format(**ev)
        if ev["kind"] == "input_off":
            text += f"（打开测试开关{f'，即仿真里的 {sw}' if sw else ''}；电源输出保持打开）"
        elif ev["kind"] == "input_on":
            text += "（闭合测试开关）"
        gap = ev["at"] - prev
        lines.append(f"t = {_g(ev['at'], 's')}（距上一步 {_g(gap, 's')}）：{text}")
        prev = ev["at"]
    return lines


def _capture(cond: dict, inds: list, spec: dict, fsw=None) -> dict | None:
    """Scope time base for a session that needs a waveform record."""
    timed = [i for i in inds if i["quantity"] in ("recovery_time", "holdup_time", "charge_time", "input_current",
                                                   "storage_current", "storage_voltage")
             or spec_evidence.trace_window(spec, i) or (i["quantity"] == "efficiency" and i.get("source") == "storage")]
    if not timed:
        return None
    events = cond.get("events") or []
    length = cond.get("duration")
    if length is None:
        last = events[-1]["at"] if events else 0.0
        length = max(last * 1.25, last + 5e-3) if events else None
    finest = []
    for i in timed:
        if i["quantity"] == "recovery_time":
            finest.append(i["max"])
        if i.get("recovery"):
            finest.append(i["recovery"])
        if i.get("average"):
            finest.append(i["average"])
        elif fsw and i["quantity"] in ("input_current", "storage_current"):
            finest.append(1 / fsw)
    step = min(finest) / SAMPLES_PER_FEATURE if finest else None
    if length:
        shape = length / RECORD_POINTS
        step = min(step, shape) if step else shape
    out = {"length_s": length, "sample_s": step}
    if length:
        out["time_div_s"] = nice_up(length / 10)
        if step:
            out["points"] = int(math.ceil(length / step))
    return out


def _setup_lines(cond: dict, spec: dict, circuit: Circuit, r: dict) -> list:
    lines = []
    ac = spec["input"].get("kind") == "ac"
    src = circuit.role("input")
    vin = _values(cond, "input_voltage", spec["input"]["voltage"]["nominal"])
    f_in = _values(cond, "input_frequency", (spec["input"].get("frequency") or {}).get("nominal"))
    limit = r["iin_max"] * HEADROOM
    vtxt = "、".join(f"{v:g}" for v in vin)
    if ac:
        lines.append(f"输入：交流电源经隔离变压器接样机输入{f'（仿真里的 {src}）' if src else ''}，设 {vtxt} V"
                     + (f"、{f_in[0]:g} Hz" if f_in else ""))
    else:
        lines.append(f"输入：直流电源{f'（仿真里的 {src}）' if src else ''}设 {vtxt} V，限流 {_g(limit, 'A')}"
                     f"（{r['iin_basis']} × {HEADROOM:g}）")
    if any(ev["kind"] in ("input_off", "input_on") for ev in cond.get("events") or []):
        lines.append("在电源与样机输入之间串入测试开关，先闭合；断电用这个开关，不用电源的输出开关"
                     "（电源关输出时电压是缓降的，不等于拔掉输入）")
    load = circuit.role("load")
    lkind = "R" if isinstance(load, list) else circuit.kinds.get(load)
    iout = _values(cond, "output_current", (spec["output"].get("current") or {}).get("nominal"))
    loads = [ev for ev in cond.get("events") or [] if ev["kind"] == "load"]
    resistive = (spec["output"].get("load") or {}).get("kind") == "resistive" or lkind == "R"
    if iout:
        itxt = "、".join(f"{v:g}" for v in iout)
        if spec["output"].get("kind") == "ac":
            lines.append(f"负载：交流负载按 {itxt} A 调好")
        elif resistive and not loads:
            vo = spec["output"]["voltage"]["nominal"]
            lines.append(f"负载：电子负载恒阻（CR）或功率电阻，{'、'.join(_g(vo / i, 'Ω') for i in iout)}（对应 {itxt} A）")
        else:
            lines.append(f"负载：电子负载恒流（CC）{itxt} A" + (f"（仿真里的 {load}）" if load else ""))
    if loads:
        levels = [iout[0] if iout else None] + [ev["output_current"] for ev in loads]
        jump = max(abs(b - a) for a, b in zip(levels, levels[1:]) if a is not None and b is not None) if len(levels) > 1 and levels[0] is not None else None
        mode = "列表（List）或序列模式" if len(loads) > 2 else "动态（Dynamic）模式"
        lines.append(f"电子负载用{mode}按下方时间表跳变" + (
            f"；仿真里电流在 {_g(SIM_EDGE_S, 's')} 内跳完（约 {jump / SIM_EDGE_S / 1e6:.3g} A/µs），"
            "斜率设到负载能做到的最快值并记下实际设置" if jump else ""))
    if "storage_voltage" in cond:
        ref = r.get("storage_ref")
        lines.append(f"储能电容{f'（{ref}）' if ref else ''}预置到 {cond['storage_voltage']:g} V：低了用限流电源充，"
                     "高了用电子负载恒流放；断开静置 1 分钟后记下实际起始电压")
    if "settle" in cond:
        lines.append(f"开机后前 {_g(cond['settle'], 's')} 是启动过程，不计入判定")
    return lines


def build_sessions(spec: dict, circuit: Circuit, r: dict, sim: dict) -> list:
    by_cond: dict = {}
    for ind in spec["indicators"]:
        by_cond.setdefault(ind["condition"], []).append(ind)
    sessions = []
    for cname, inds in by_cond.items():
        cond = spec["conditions"][cname]
        kind = session_kind(cond, inds)
        reads = [reading(i, spec, circuit, cond) for i in inds]
        cap = _capture(cond, [spec_evidence.measurement(i, spec_evidence.rule(spec, i)) for i in inds],
                       spec, circuit.switching_frequency())
        use = sorted({x for rd in reads for x in rd["instruments"]}
                     | {"dc_source" if spec["input"].get("kind") != "ac" else "ac_source"}
                     | {"ac_load" if spec["output"].get("kind") == "ac" else "eload"}
                     | ({"switch"} if any(ev["kind"] in ("input_off", "input_on") for ev in cond.get("events") or []) else set())
                     | ({"storage_kit"} if "storage_voltage" in cond else set()))
        roles = sorted({x for rd in reads for x in rd["roles"]})
        channels = [{"role": role, "where": circuit.where(role) or _ROLE_TEXT[role],
                     "probe": "iprobe" if role.endswith("current") else "vprobe"} for role in roles]
        if any(ev["kind"] in ("input_off", "input_on", "input_voltage") for ev in cond.get("events") or []):
            channels.append({"role": "trigger", "where": "测试开关样机侧的输入电压（触发用）", "probe": "vprobe"})
        steps = []
        if kind == "sweep":
            for key in design_spec.CONDITION_FIELDS:
                if isinstance(cond.get(key), list):
                    unit = "A" if "current" in key else "Hz" if "frequency" in key else "V"
                    steps.append(f"依次把{_FIELD_TEXT[key]}调到 " + "、".join(f"{v:g} {unit}" for v in cond[key])
                                 + "，每点等输出稳定后按下表读数")
        else:
            steps.append("按上面的设置接好，先开电子负载再开输入（储能类先确认电容起始电压）")
            if cap:
                steps.append(_capture_text(cap))
            steps.extend(_event_lines(cond, circuit))
            if cond.get("duration"):
                steps.append(f"t = {_g(cond['duration'], 's')}：停止记录，关输入、关负载")
        if kind == "thermal":
            steps.append(f"连续运行，每 5 分钟记一次各点温度和室温，直到 {THERMAL_STABLE_MIN} 分钟内变化不超过 "
                         f"{THERMAL_STABLE_K:g} K")
        if cap and cap.get("points") and cap["points"] > 1_000_000:
            steps.append(f"记录约 {cap['points']:,} 点，超过多数示波器单次存储：改用分段存储，"
                         "或用数据记录仪记慢变量、示波器单独抓事件附近")
        rows = []
        for rd in reads:
            expect = sim.get(rd["id"])
            rows.append({**rd, "sim": expect})
        warn = [f"仿真里指标 {x['id']} {x['sim']['status_text']}，先查清原因再上台架" for x in rows
                if x["sim"] and x["sim"]["status"] != "pass"]
        sessions.append({"id": cname, "kind": kind, "title": f"{KIND_TEXT[kind]}：工况 {cname}",
                         "setup": _setup_lines(cond, spec, circuit, r), "capture": cap, "channels": channels,
                         "steps": steps, "readings": rows, "instruments": use, "warnings": warn})
    sessions.sort(key=lambda s: KIND_RANK[s["kind"]])
    return sessions


_ROLE_TEXT = {"output_voltage": "输出端子", "input_current": "输入线", "input_voltage": "输入端子",
              "output_current": "输出线", "storage_voltage": "储能端", "storage_current": "储能电容引线"}
_FIELD_TEXT = {"input_voltage": "输入电压", "input_frequency": "输入频率", "output_frequency": "输出频率",
               "output_current": "负载电流"}


def _capture_text(cap: dict) -> str:
    parts = []
    if cap.get("length_s"):
        parts.append(f"示波器时基约 {_g(cap['time_div_s'], 's')}/div（整段 {_g(cap['length_s'], 's')}）")
    if cap.get("sample_s"):
        parts.append(f"采样间隔不大于 {_g(cap['sample_s'], 's')}")
    if cap.get("points"):
        parts.append(f"存储深度不少于 {cap['points']:,} 点")
    parts.append("单次触发，预触发留出事件前一段")
    return "，".join(parts) + "；结束后把波形存成 CSV 备查"


# ---- sessions that do not come from one indicator ------------------------------------
def precheck(spec: dict, circuit: Circuit, r: dict, reports: dict) -> dict:
    steps = ["确认台架接地方式：电源负端、电子负载、示波器各自是否接保护地；按实物找出或量出各测点对地的最高电压并记下，"
             "无源探头的地夹接点、探头额定电压和安全判断都以这一步为准（仿真地不代替这一步）",
             "目检：电解电容和储能端极性、功率管与散热器之间的绝缘垫、焊点和飞线",
             "不上电，万用表电阻档测输入端、输出端" + ("、储能端" if r.get("storage_ref") else "")
             + "正负之间的电阻，不应接近 0 Ω（排除短路）"]
    use = {"dmm"}
    mag = reports.get("magnetics")
    if mag:
        use.add("lcr")
        for part in mag.get("parts", []):
            rec = part.get("recommended")
            inp = part.get("inputs") or {}
            if not rec:
                continue
            if part["kind"] == "L" and _num(inp.get("inductance")):
                lo, hi = inp["inductance"] * (1 - INDUCTANCE_TOL), inp["inductance"] * (1 + INDUCTANCE_TOL)
                gap = "" if rec.get("gap_mm") is None else f"、气隙 {rec['gap_mm']:.2f} mm"
                steps.append(f"LCR 表在 {_hz(inp.get('fsw'))} 附近、小信号测 {part['ref']}（{rec['shape']} "
                             f"{rec['material']}、{rec['turns']} 匝{gap}）：应为 {_g(inp['inductance'] * 1e6, 'µH')}，"
                             f"允许 {_g(lo * 1e6, 'µH')}～{_g(hi * 1e6, 'µH')}；偏大加气隙，偏小减气隙或加匝")
            elif part["kind"] != "L":
                turns = "、".join(f"{w['name']} {w['turns']} 匝" for w in rec.get("windings", []))
                steps.append(f"LCR 表测 {part['ref']}：各绕组匝比与设计（{turns}）一致，记下励磁电感和"
                             "副边短路时的原边漏感")
    if r.get("storage_ref"):
        use.add("lcr")
        cap, vmax = r.get("storage_c"), r.get("storage_v_max")
        text = (f"实测储能电容 {r['storage_ref']} 的容量：LCR 表（超级电容容量大、用直流法更准——"
                f"用限流电源以已知恒流 I 充一段时间 Δt，量电压上升 ΔV，C = I·Δt/ΔV）")
        if cap:
            text += f"；设计值 {_g(cap, 'F')}，实测值记下来，后面算电容端口效率和保持时间都用实测值"
        if vmax:
            text += f"。电容耐压不低于 {vmax:g} V，串联成组时各单体电压要均衡"
        steps.append(text)
    sw = circuit.switches()
    outs = circuit.pwm_outputs()
    if sw:
        use |= {"scope", "vprobe"}
        dead = []
        for o in outs:
            if o.get("dead_time"):
                try:
                    dead.append(_g(spice.number(o["dead_time"], "dead_time"), "s"))
                except spice.SpiceError:
                    dead.append(str(o["dead_time"]))
        steps.append(f"主电路不接电源，只给控制和驱动供电，示波器看 {'、'.join(sw)} 的门极波形：频率"
                     + (f" {_hz(r['fsw'])}" if r.get("fsw") else "")
                     + ("，互补两管之间的死区约 " + "、".join(dead) if dead else "")
                     + "；保护或未使能状态下各管应全部关断")
    sensed = circuit.sensed()
    if sensed:
        names = "；".join(f"{n} ← {spot}" + (f"（滤波 {flt}）" if flt else "") for n, _, spot, flt in sensed)
        steps.append(f"核对控制器采样：{names}。逐路加已知电压或电流（电源加在采样点、用万用表核对），"
                     "比较单片机里的读数，比例和零点都对上再进行下一步")
    return {"id": "precheck", "kind": "precheck", "title": KIND_TEXT["precheck"], "setup": [], "capture": None,
            "channels": [], "steps": steps, "readings": [], "instruments": sorted(use), "warnings": []}


def power_up(spec: dict, circuit: Circuit, r: dict) -> dict:
    limit = r["iin_max"] * FIRST_POWER_LIMIT
    vin = spec["input"]["voltage"]["nominal"]
    steps = [f"电源先设 {vin:g} V、限流 {_g(limit, 'A')}（额定输入电流的 {FIRST_POWER_LIMIT * 100:g}%），"
             "负载设最小或断开" + ("，储能端先不接电容" if r.get("storage_ref") else ""),
             "示波器看输出电压和输入电流，打开电源：输出应平稳升到额定值；若电源进入限流或输出不起来，立即关电排查",
             f"正常后把限流放到 {_g(r['iin_max'] * HEADROOM, 'A')}，负载逐级加到额定，每级看一眼开关管和电感有无异常发热",
             "确认开关节点波形干净（没有持续振荡、没有占空比跳变）后再做下面的指标测试"]
    if r.get("storage_ref"):
        steps.append("接上储能电容（串保险丝），重复一次上电，确认充电电流受控")
    return {"id": "power_up", "kind": "power_up", "title": KIND_TEXT["power_up"], "setup": [], "capture": None,
            "channels": [], "steps": steps, "readings": [], "warnings": [],
            "instruments": sorted({"dc_source" if spec["input"].get("kind") != "ac" else "ac_source", "scope",
                                   "vprobe", "iprobe", "eload" if spec["output"].get("kind") != "ac" else "ac_load"})}


def stress_session(stress: dict, mag: dict | None, circuit: Circuit) -> dict | None:
    """Real peaks against the chosen parts' ratings, at the circuit's own simulated operating point."""
    factors = {k: f["value"] for k, f in stress.get("factors", {}).items()}
    rows, skipped = [], []
    switch = circuit.role("input_switch")
    for row in stress.get("rows", []):
        if row["ref"] == switch:
            skipped.append(row["ref"])
            continue
        for key in ("blocking_v", "reverse_v", "peak_a", "inductor_peak_a", "cap_peak_v"):
            m = row.get("metrics", {}).get(key)
            if not m or not _num(m.get("full")):
                continue
            k = factors.get(m.get("factor"), 1.0)
            unit = m["unit"]
            probe = "电流钳" if unit == "A" else "差分探头（对地电压确认前不用无源探头）"
            how = (f"{probe}测 {row['ref']} 的{m['label']}，在启动、阶跃和额定稳态各看一次峰值"
                   f"（仿真：稳态 {_g(m.get('steady'), unit)}，全程 {_g(m['full'], unit)}）")
            rule = f"实测峰值 × {k:.3g} ≤ 所选器件的{m.get('rating') or '额定值'}"
            rows.append({"id": f"{row['ref']}.{key}", "quantity": key, "label": f"{row['ref']} {m['label']}",
                         "instruments": ["scope", "iprobe" if unit == "A" else "dprobe"], "roles": [],
                         "how": how, "rule": rule, "sim": None})
    if not rows:
        return None
    steps = ["按电路自带的仿真设置（不是指标表工况）复现同一工作点；开关管 Vds 尽量贴管脚测，探头地线越短越好",
             "峰值超出判据时，先看是不是测量振铃（缩短地线后变小即是），再决定换器件或加吸收"]
    if skipped:
        steps.append(f"{'、'.join(skipped)} 是仿真里代替“拔掉输入”的开关，台架上由测试开关承担，不在样机上，这里不测")
    if mag:
        for part in mag.get("parts", []):
            inp = part.get("inputs") or {}
            if part["kind"] == "L" and _num(inp.get("peak_current_a")):
                steps.append(f"看 {part['ref']} 电流波形：峰值附近不应有陡升（磁芯饱和的样子）；"
                             f"仿真全程峰值 {_g(inp['peak_current_a'], 'A')}，稳态峰值 {_g(inp.get('steady_peak_a'), 'A')}")
    return {"id": "stress", "kind": "stress", "title": KIND_TEXT["stress"] + "：开关管、电感、电容的实测峰值",
            "setup": [], "capture": None, "channels": [], "steps": steps, "readings": rows,
            "instruments": sorted({"scope", "iprobe", "dprobe", "vprobe"}), "warnings": []}


# ---- instruments and safety --------------------------------------------------------
def instruments(spec: dict, sessions: list, r: dict, circuit: Circuit) -> list:
    used: dict = {}
    for s in sessions:
        for key in s["instruments"]:
            used.setdefault(key, []).append(s["id"])
    needs = {
        "dc_source": f"电压 ≥ {_g(r['vin_max'] * HEADROOM, 'V')}，电流 ≥ {_g(r['iin_max'] * HEADROOM, 'A')}，可设限流",
        "ac_source": f"电压 ≥ {_g(r['vin_max'] * HEADROOM, 'V')} rms，频率覆盖指标表，带隔离",
        "eload": (f"恒流（CC）模式，电流 ≥ {_g(r['iout_max'] * HEADROOM, 'A')}，电压 ≥ {_g(r['vout_max'] * HEADROOM, 'V')}，"
                  f"功率 ≥ {_g(r['pout_max'] * HEADROOM, 'W')}"),
        "ac_load": f"功率 ≥ {_g(r['pout_max'] * HEADROOM, 'VA')}",
        "switch": (f"通断电流 ≥ {_g(r['iin_max'] * HEADROOM, 'A')}、耐压 ≥ {_g(r['vin_peak'] * HEADROOM, 'V')}；"
                   "机械开关有触点弹跳，测接通恢复时以第一个沿为准，或改用 MOSFET 固态开关"),
        "scope": "至少 " + str(max([len(s["channels"]) for s in sessions] + [2])) + " 个通道，带 "
                 + RIPPLE_BANDWIDTH + " 带宽限制、单次触发、波形存 CSV",
        "vprobe": (f"无源 10× 探头，额定电压 ≥ {HEADROOM:g} × 测点对地最高电压（由实验人员确认；"
                   f"已知{r['port_v_basis']}最高 {_g(r['port_v_max'], 'V')}，板内和对地电压可能更高）"),
        "dprobe": ((f"差分量程 ≥ {_g(r['across_v_max'] * HEADROOM, 'V')}（{r['across_v_basis']} × {HEADROOM:g}）"
                    if r.get("across_v_max") else
                    f"差分量程按实验人员确认的板内最高电压 × {HEADROOM:g} 选（没有应力表，板内电压未知）")
                   + f"，共模耐压 ≥ {HEADROOM:g} × 测点对地最高电压（待实验人员确认）；测不接保护地的节点"),
        "iprobe": (f"可测直流，量程 ≥ {_g(r['i_peak'] * HEADROOM, 'A')}（{r['i_peak_basis']}）"
                   + (f"，带宽 ≥ {_g(r['fsw'] * PROBE_BANDWIDTH_FACTOR / 1e6, 'MHz')}（开关频率的 "
                      f"{PROBE_BANDWIDTH_FACTOR} 倍，看得清纹波三角波）" if r.get("fsw") else "")),
        "dmm": "4½ 位或更高；效率测量要四块（或两块加分流器）",
        "power_analyzer": f"含谐波分析（到第 {HARMONIC_ORDER} 次），电压、电流量程覆盖额定值",
        "thermo": "K 型热电偶多路测温仪（另留一路测室温），或热像仪",
        "lcr": "测试频率能到开关频率附近（至少 100 kHz）",
        "storage_kit": _storage_kit(spec, r),
    }
    order = list(INSTRUMENTS)
    return [{"id": key, "name": INSTRUMENTS[key], "requirement": needs[key], "sessions": used[key]}
            for key in sorted(used, key=order.index)]


def _storage_discharge_current(spec: dict, r: dict) -> float | None:
    limits = [i["max"] for i in spec["indicators"] if i["quantity"] == "storage_current"]
    if limits:
        return min(limits)
    if r.get("storage_v_min"):
        return r["pout_max"] / r["storage_v_min"]
    return None


def _storage_kit(spec: dict, r: dict) -> str:
    vmax, cap = r.get("storage_v_max"), r.get("storage_c")
    i = _storage_discharge_current(spec, r)
    if not (vmax and i):
        return "限流电源（预充）、电子负载或功率电阻（放电）、串联保险丝"
    res = vmax / i
    text = f"预充用限流电源；放电电阻约 {_g(res, 'Ω')}（{vmax:g} V 时 {_g(i, 'A')}，峰值功率 {_g(vmax * i, 'W')}）"
    if cap:
        text += f"，放到 1 V 约需 {_g(res * cap * math.log(vmax / 1.0), 's')}"
    return text + "；储能引线串保险丝"


def safety(spec: dict, r: dict, circuit: Circuit, reports: dict) -> list:
    notes = []
    ac = "ac" in (spec["input"].get("kind"), spec["output"].get("kind"))
    limit = ES1_AC_PEAK_V if ac else ES1_DC_V
    es1 = f"IEC 62368-1 的 ES1 限值（直流 {ES1_DC_V:g} V，交流峰值 {ES1_AC_PEAK_V:g} V）"
    hazard = ("属可致电击电压：上电时不碰板子，单手操作，改接线前先断电并等母线电容放完电"
              + ("；交流输入经隔离变压器" if ac else ""))
    known = max(r["port_v_max"], r.get("across_v_max") or 0)
    basis = r["across_v_basis"] if (r.get("across_v_max") or 0) > r["port_v_max"] else r["port_v_basis"]
    if known > limit:
        # a known voltage already above the limit settles it, whatever the unknown ones are
        notes.append(f"{basis}已达 {_g(known, 'V')}，超过 {es1}，{hazard}")
    elif r.get("across_v_max"):
        notes.append(f"按应力表，测点之间（器件两端、端口）最高约 {_g(r['across_v_max'], 'V')}（{r['across_v_basis']}），"
                     f"未超过 {es1}。测点对地电压取决于台架接地方式（电源负端、电子负载、示波器是否接保护地），"
                     "应力表给不出；由实验人员确认对地电压后再判断触电风险，确认前按带电操作")
    else:
        notes.append(f"只知道{r['port_v_basis']}最高 {_g(r['port_v_max'], 'V')}。板内电压（升压母线、谐振腔、漏感尖峰）"
                     "和测点对地电压都未知，没有应力表，不能下“低风险”结论：由实验人员按实物确认板内最高电压和对地电压后"
                     f"再对照 {es1} 判断，确认前按可致电击电压对待")
    ground = f"仿真里的地（{circuit.ground}）只是计算参考点，不等于保护地；" if circuit.ground else "仿真里的地只是计算参考点，不等于保护地；"
    notes.append("示波器无源探头的地夹经电源线连在保护地上。" + ground
                 + "地夹接哪一点由实验人员按实物接地方式确认，所有无源探头的地夹只接这同一个已确认的对地点，"
                 "接错会经保护地把电路短路；其余不对地的节点（上管、浮地采样、器件两端）只用差分探头")
    energy = r.get("storage_energy_j")
    if energy:
        tag = "超过" if energy >= ENERGY_HAZARD_J else "低于"
        notes.append(f"储能电容 {r['storage_ref']}：{_g(r['storage_c'], 'F')}、最高 {r['storage_v_max']:g} V，储能 "
                     f"½CV² ≈ {_g(energy, 'J')}，{tag} IEC 60950-1 的危险能量 {ENERGY_HAZARD_J:g} J。"
                     "电压虽低但短路电流极大：引线串保险丝，用绝缘工具，正负极绝不碰在一起，"
                     "改线和收工前用放电电阻放电并用万用表确认")
    elif r.get("storage_v_max"):
        notes.append("储能电容短路电流极大：引线串保险丝，改线前放电并确认电压")
    if r["vin_max"] * r["iin_max"] >= POWER_HAZARD_VA:
        notes.append(f"输入可提供约 {_g(r['vin_max'] * r['iin_max'], 'VA')}，达到危险能量的 {POWER_HAZARD_VA:g} VA，"
                     "电源务必设限流，接线端子拧紧")
    notes.append("首次上电用低限流，输出不正常立即关电；每改一次硬件都从低限流重新开始")
    mag = reports.get("magnetics")
    hot = []
    for part in (mag or {}).get("parts", []):
        rec = part.get("recommended")
        if rec and _num(rec.get("temperature_rise_k")):
            hot.append(f"{part['ref']} 估算温升 {rec['temperature_rise_k']:.2g} K")
    if hot:
        notes.append("磁件：" + "；".join(hot) + "（自然对流估算）；长时间测试后摸件前先用测温仪看")
    return notes


# ---- simulation expectations -------------------------------------------------------
def expectations(spec: dict, spec_run: dict | None) -> tuple[dict, list]:
    if not spec_run:
        return {}, []
    from .design_margin import upgrade_report
    spec_run = upgrade_report(spec_run)     # a report of an older version is read as this version judges it
    notes = []
    ids = {i["id"] for i in spec["indicators"]}
    got = {r["indicator"] for r in spec_run["results"]}
    if spec_run.get("title") and spec.get("title") and spec_run["title"] != spec["title"]:
        notes.append(f"批量判定报告的标题“{spec_run['title']}”与指标表“{spec['title']}”不同，请确认是同一张表")
    if got - ids:
        notes.append(f"批量判定报告里有指标表没有的指标 {sorted(got - ids)}，已忽略")
    out = {}
    for iid in ids:
        rows = [r for r in spec_run["results"] if r["indicator"] == iid]
        if not rows:
            continue
        status = "fail" if any(r["status"] == "fail" for r in rows) else (
            "open" if any(r["status"] == "open" for r in rows) else "pass")
        text = "；".join(r.get("value_text", "—") for r in rows)
        out[iid] = {"value_text": text, "status": status,
                    "status_text": {"pass": "合格", "fail": "不合格", "open": "未判定"}[status],
                    "note": "；".join(r["note"] for r in rows if r.get("note"))}
    missing = ids - set(out)
    if missing:
        notes.append(f"批量判定报告里没有指标 {sorted(missing)} 的结果")
    return out, notes


# ---- the whole procedure ------------------------------------------------------------
def build(spec: dict, *, layout: Layout | None = None, bench: dict | None = None, reports: dict | None = None) -> dict:
    issues = design_spec.check(spec)
    if issues:
        raise BenchStepsError("指标表有问题：" + "；".join(issues))
    reports = reports or {}
    circuit = Circuit(layout, bench)
    r = ratings(spec, circuit, reports)
    sim, notes = expectations(spec, reports.get("spec_run"))
    notes = [*circuit.notes, *notes]
    sessions = [precheck(spec, circuit, r, reports), power_up(spec, circuit, r)]
    sessions += build_sessions(spec, circuit, r, sim)
    if reports.get("stress"):
        extra = stress_session(reports["stress"], reports.get("magnetics"), circuit)
        if extra:
            sessions.append(extra)
    sessions.sort(key=lambda s: KIND_RANK[s["kind"]])
    for n, s in enumerate(sessions, 1):
        s["number"] = n
    records = []
    for s in sessions:
        for rd in s["readings"]:
            records.append({"indicator": rd["id"], "label": rd["label"], "session": s["number"],
                            "session_title": s["title"], "rule": rd["rule"], "how": rd["how"],
                            "sim": (rd["sim"] or {}).get("value_text", ""),
                            "sim_status": (rd["sim"] or {}).get("status_text", "")})
    if not any(i["quantity"] == "temperature_rise" for i in spec["indicators"]):
        notes.append("指标表没有温升指标；建议在最重的稳态工况连续运行到热稳定，用测温仪或热像仪看一遍开关管和磁件")
    if spec.get("excluded"):
        # the field is free text: either a sentence or {"name", "note"}
        text = [item if isinstance(item, str) else
                "：".join(str(item.get(k)) for k in ("name", "note") if item.get(k))
                if isinstance(item, dict) else str(item) for item in spec["excluded"]]
        notes.append("不在设计范围、由测试方提供或给定：" + "；".join(t for t in text if t))
    if not spec.get("confirmed"):
        notes.append("指标表尚未人工确认（confirmed 为 false）。测试步骤依据当前指标表生成，修改指标后请重新生成。")
    return {"format": FORMAT, "title": spec.get("title", ""), "confirmed": bool(spec.get("confirmed")),
            "sources": {k: v.get("_path") for k, v in reports.items()}, "ratings": r,
            "instruments": instruments(spec, sessions, r, circuit), "safety": safety(spec, r, circuit, reports),
            "sessions": sessions, "records": records, "notes": notes}


# ---- output ---------------------------------------------------------------------------
def markdown(plan: dict) -> str:
    lines = [f"# {plan['title'] or '样机'} 测试步骤", ""]
    if not plan["confirmed"]:
        lines += ["> 指标表尚未人工确认。以下步骤依据当前指标表生成。", ""]
    lines += ["## 一、仪器清单", "", "| 仪器 | 要求 | 用于 |", "|---|---|---|"]
    names = {s["id"]: str(s["number"]) for s in plan["sessions"]}
    for ins in plan["instruments"]:
        lines.append(f"| {ins['name']} | {ins['requirement']} | 第 {'、'.join(names[x] for x in ins['sessions'])} 项 |")
    lines += ["", "## 二、安全", ""]
    lines += [f"{i}. {t}" for i, t in enumerate(plan["safety"], 1)]
    lines += ["", "## 三、测试顺序", ""]
    lines += [f"{s['number']}. {s['title']}" for s in plan["sessions"]]
    for s in plan["sessions"]:
        lines += ["", f"## {s['number']}、{s['title']}", ""]
        for w in s["warnings"]:
            lines += [f"> 注意：{w}", ""]
        sub = 0
        if s["setup"]:
            sub += 1
            lines += [f"{sub}. 接线与设置"] + [f"   {chr(96 + i)}. {t}" for i, t in enumerate(s["setup"], 1)]
        if s["channels"]:
            sub += 1
            lines += [f"{sub}. 测量通道"] + [
                f"   {chr(96 + i)}. {INSTRUMENTS[c['probe']]}：{c['where']}" for i, c in enumerate(s["channels"], 1)]
        if s["steps"]:
            sub += 1
            lines += [f"{sub}. 操作步骤"] + [f"   {chr(96 + i)}. {t}" for i, t in enumerate(s["steps"], 1)]
        if s["readings"]:
            lines += ["", "| 指标 | 名称 | 怎么读 | 合格判据 | 仿真预期 |", "|---|---|---|---|---|"]
            for rd in s["readings"]:
                sim = rd["sim"]
                expect = f"{sim['value_text']}（{sim['status_text']}）" if sim else "—"
                lines.append(f"| {rd['id']} | {rd['label']} | {rd['how']} | {rd['rule']} | {expect} |")
    lines += ["", "## 记录表", "", "| 指标 | 名称 | 测试项 | 合格判据 | 仿真预期 | 实测值 | 结论 |",
              "|---|---|---|---|---|---|---|"]
    for rec in plan["records"]:
        lines.append(f"| {rec['indicator']} | {rec['label']} | {rec['session']} | {rec['rule']} | "
                     f"{rec['sim'] or '—'} |  |  |")
    if plan["notes"]:
        lines += ["", "## 说明", ""] + [f"{i}. {t}" for i, t in enumerate(plan["notes"], 1)]
    return "\n".join(lines) + "\n"


CSV_HEADER = ["指标", "名称", "测试项", "测试项名称", "合格判据", "读法", "仿真预期", "仿真结论", "实测值", "结论", "备注"]


def write_csv(plan: dict, stream) -> None:
    writer = csv.writer(stream)
    writer.writerow(CSV_HEADER)
    for rec in plan["records"]:
        writer.writerow([rec["indicator"], rec["label"], rec["session"], rec["session_title"], rec["rule"],
                         rec["how"], rec["sim"], rec["sim_status"], "", "", ""])


def export(plan: dict, parent) -> list:
    """JSON, record sheet (CSV) and procedure (Markdown) under a fresh folder."""
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / ("bench-steps-" + uuid4().hex)
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        stage = Path(temp) / "steps"
        stage.mkdir()
        (stage / "test_steps.json").write_text(json.dumps(plan, ensure_ascii=False, allow_nan=False, indent=1) + "\n",
                                               encoding="utf-8")
        (stage / "test_steps.md").write_text(markdown(plan), encoding="utf-8")
        with (stage / "test_record.csv").open("w", encoding="utf-8-sig", newline="") as f:
            write_csv(plan, f)
        stage.rename(target)
    return [str(target / n) for n in ("test_steps.md", "test_record.csv", "test_steps.json")]
