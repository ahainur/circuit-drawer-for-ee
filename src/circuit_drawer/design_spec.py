"""Design specification table: the first step of the "requirements -> design" workflow.

A spec file (``*.spec.json``) records what a contest problem, thesis or product
brief asks for: the input, the output, every graded indicator with its target
and the operating condition it is measured at.  It is separate from the JSON
coordinate table and never contains a circuit.  Later steps (topology choice,
parameter calculation, simulation cases, the indicator report) read it.

Verification routes follow the owner's 2026-11-23 decision: electrical
indicators are rough-checked with the built-in ngspice; losses, temperature
and real control code are checked after exporting to PLECS/PSIM.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import itertools
import json
import math
from pathlib import Path

from . import spec_evidence
from .waveform_readout import MAX_HARMONICS

FORMAT = "circuit-drawer.design-spec/1"
TOP_FIELDS = {"format", "title", "source", "confirmed", "input", "output", "excluded",
              "conditions", "indicators", "requirements", "note", "plan_checks",
              "bench_items"}   # bench_items.py: "estimate" (default) or "judge"
PORT_FIELDS = {"kind", "phases", "voltage", "frequency", "current", "power", "load"}
RANGE_FIELDS = {"nominal", "min", "max", "measure"}
CONDITION_FIELDS = {"input_voltage", "input_frequency", "output_frequency", "output_current"}
# Dynamic and storage settings of a condition: never swept, never defaulted from the ports.
#   events            [{"at": s, "kind": "input_off" | "input_on" | "load" | "input_voltage", ...}]
#   storage_voltage   initial voltage of the storage capacitor (supercap, bus capacitor)
#   duration          simulated time of the case (s)
#   settle            start-up time left out of the steady and whole-window indicators (s)
#   storage_speedup   k >= 1: the storage capacitor is divided by k and every time by k, so a
#                     30 s charge runs in 30 ms; storage times are reported back multiplied by k
#   fixtures          {part id: settings}: how the test bench's own parts (the circuit's bench.fixtures:
#                     the switch that plugs the bank in, an enable source, the bank itself) are set in this
#                     condition, merged into the part's simulation settings (a null removes a key).  Two
#                     start-ups of one device differ only here (12-08 trial run: charge A plugs the bank in
#                     at 0.2 s, charge B enables the device at 0.2 s with the bank connected; without it both
#                     conditions were the same case and B's waveform answered A's rows too)
CASE_FIELDS = {"events", "storage_voltage", "duration", "settle", "steady_since_s", "storage_speedup", "cycle",
               "load_transition_10_90_s", "fixtures"}
EVENT_KINDS = {"input_off": (), "input_on": (), "load": ("output_current",), "input_voltage": ("input_voltage",)}
MAX_EVENTS = 200
INDICATOR_FIELDS = {"id", "quantity", "target", "tolerance", "min", "max", "condition", "points", "note",
                    "after", "level", "window", "source", "average", "recovery", "hold", "harmonics", "text", "margin",
                    "denominator", "bench", *spec_evidence.INTERVAL_FIELDS}
WINDOWS = ("end", "all", "full")
VOLTAGE_MEASURES = {"rms", "line_rms", "phase_rms", "dc", "peak"}
CURRENT_MEASURES = {"rms", "line_rms", "dc"}
LOAD_KINDS = {"resistive", "resistive_inductive", "constant_power", "battery", "grid", "unspecified"}
LOAD_CONNECTIONS = {"star", "delta", "unspecified"}
CASE_LIMIT = 64  # a sweep that expands past this is almost certainly a typing error

ROUTE_NGSPICE = "ngspice"
ROUTE_ROUGH = "ngspice+external"
ROUTE_EXTERNAL = "external"
ROUTE_TEXT = {
    ROUTE_NGSPICE: "内置 ngspice 粗验",
    ROUTE_ROUGH: "ngspice 只算导通损耗；开关、磁芯损耗导出 PLECS/PSIM 精验",
    ROUTE_EXTERNAL: "导出 PLECS/PSIM 或实测",
}


@dataclass(frozen=True)
class Quantity:
    """How an indicator is judged: a band around a target, a minimum or a maximum."""
    judge: str            # "band" | "min" | "max"
    unit: str             # "" for ratios written as fractions (0.98, not 98)
    label: str
    route: str = ROUTE_NGSPICE
    needs_ac_input: bool = False
    needs_ac_output: bool = False
    sweep: str | None = None  # condition field that must hold two values
    extra: tuple = ()          # further required indicator fields, e.g. the band a recovery returns to
    optional: tuple = ()       # further allowed indicator fields
    events: bool = False       # needs an event in its condition


QUANTITIES = {
    # a DC bus or output voltage is judged point by point on its mean over one switching period;
    # average: 0 judges the record's own samples (a problem that states its measuring bandwidth)
    "output_voltage": Quantity("band", "V", "输出电压", optional=("average",)),
    "output_current": Quantity("band", "A", "输出电流"),
    "output_frequency": Quantity("band", "Hz", "输出频率", needs_ac_output=True),
    "output_ripple": Quantity("max", "V", "输出电压纹波（峰峰值）"),
    "power_factor": Quantity("min", "", "输入功率因数", needs_ac_input=True),
    # harmonics: THD counts orders 2..harmonics; without it the 40th is shown and a verdict needs the
    # value to 20 kHz to agree
    "thd_input_current": Quantity("max", "", "输入电流 THD", needs_ac_input=True, optional=("harmonics",)),
    "thd_output_voltage": Quantity("max", "", "输出电压 THD", needs_ac_output=True, optional=("harmonics",)),
    "efficiency": Quantity("min", "", "效率", route=ROUTE_ROUGH, optional=("source",)),
    "load_regulation": Quantity("max", "", "负载调整率", sweep="output_current"),
    "line_regulation": Quantity("max", "", "电压调整率", sweep="input_voltage"),
    "temperature_rise": Quantity("max", "K", "器件温升", route=ROUTE_EXTERNAL),
    # dynamic indicators: judged on the waveforms of a case with events
    # hold: how long after the event the output has to stay in the band once back (s): the observation the
    # problem or its frozen table states, such as "until 100 ms after the cut"; capped at the next event
    "recovery_time": Quantity("max", "s", "恢复时间", extra=("target", "tolerance"), optional=("after", "average", "hold"),
                              events=True),
    # continuous: the first sample outside the band ends it; "recovery" (s, real loop time) exempts
    # only a window right after the event, and only when the problem statement allows one
    "holdup_time": Quantity("min", "s", "保持时间", extra=("target", "tolerance"),
                            optional=("after", "recovery", "average"), events=True),
    "charge_time": Quantity("max", "s", "充电时间", extra=("level",), optional=("after",)),
    "input_current": Quantity("max", "A", "输入电流", optional=("average",)),
    "storage_current": Quantity("max", "A", "储能端电流", optional=("average",)),
    "storage_voltage": Quantity("range", "V", "储能端电压"),
}
PERIOD_AVERAGED = ("output_voltage", "recovery_time", "holdup_time")
WINDOW_QUANTITIES = ("output_voltage", "output_current", "output_ripple", "efficiency",
                     "input_current", "storage_current", "storage_voltage")
EFFICIENCY_SOURCES = ("input", "storage")


class SpecError(ValueError):
    pass


@dataclass
class Case:
    """One concrete operating point to simulate."""
    id: str
    values: dict
    indicators: list = field(default_factory=list)


def load(path: str | Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise SpecError(f"{path}: 不是合法的 JSON（第 {exc.lineno} 行）") from exc


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _check_transition(settings, key, where, issues):
    if key in settings:
        value = settings[key]
        if not _number(value) or value <= 0 or not math.isfinite(value / 0.8):
            issues.append(f"{where}.{key} 应为正的 10%～90% 转换时间（秒）")


def with_requirements(spec, requirements):
    return {**spec, "requirements": requirements} if isinstance(spec, dict) and requirements is not None else spec


def _check_range(where: str, rng, measures, issues: list) -> None:
    if not isinstance(rng, dict):
        issues.append(f"{where} 应写成 {{\"nominal\": 数值, ...}}")
        return
    for key in sorted(set(rng) - RANGE_FIELDS):
        issues.append(f"{where}.{key} 不是已知字段，可用 {sorted(RANGE_FIELDS)}")
    if not _number(rng.get("nominal")) or rng["nominal"] <= 0:
        issues.append(f"{where}.nominal 必须是正数")
    for key in ("min", "max"):
        if key in rng and not _number(rng[key]):
            issues.append(f"{where}.{key} 必须是数值")
    lo, hi, nom = rng.get("min"), rng.get("max"), rng.get("nominal")
    if all(_number(v) for v in (lo, nom)) and lo > nom:
        issues.append(f"{where}: min {lo} 大于 nominal {nom}")
    if all(_number(v) for v in (hi, nom)) and hi < nom:
        issues.append(f"{where}: max {hi} 小于 nominal {nom}")
    if measures is not None and rng.get("measure") is not None and rng["measure"] not in measures:
        issues.append(f"{where}.measure 应为 {sorted(measures)} 之一")


def _check_port(name: str, port, issues: list) -> None:
    if not isinstance(port, dict):
        issues.append(f"缺少 {name}，或它不是对象")
        return
    for key in sorted(set(port) - PORT_FIELDS):
        issues.append(f"{name}.{key} 不是已知字段，可用 {sorted(PORT_FIELDS)}")
    if port.get("kind") not in ("ac", "dc"):
        issues.append(f"{name}.kind 应为 \"ac\" 或 \"dc\"")
    if port.get("kind") == "ac":
        if port.get("phases") not in (1, 3):
            issues.append(f"{name}.phases 交流时应为 1 或 3")
        if "frequency" not in port:
            issues.append(f"{name} 是交流，需要写 frequency")
    if "voltage" not in port:
        issues.append(f"{name} 需要写 voltage")
    else:
        _check_range(f"{name}.voltage", port["voltage"], VOLTAGE_MEASURES, issues)
    if "frequency" in port:
        _check_range(f"{name}.frequency", port["frequency"], set(), issues)
    for key, measures in (("current", CURRENT_MEASURES), ("power", set())):
        if key in port:
            _check_range(f"{name}.{key}", port[key], measures, issues)
    load_ = port.get("load")
    if load_ is not None:
        if not isinstance(load_, dict):
            issues.append(f"{name}.load 应为对象")
        else:
            if load_.get("kind", "unspecified") not in LOAD_KINDS:
                issues.append(f"{name}.load.kind 应为 {sorted(LOAD_KINDS)} 之一")
            if load_.get("connection", "unspecified") not in LOAD_CONNECTIONS:
                issues.append(f"{name}.load.connection 应为 {sorted(LOAD_CONNECTIONS)} 之一")
            _check_transition(load_, "transition_10_90_s", f"{name}.load", issues)


def _defaults(spec: dict) -> dict:
    inp, out = spec.get("input", {}), spec.get("output", {})
    pick = lambda port, key: (port.get(key) or {}).get("nominal")  # noqa: E731
    return {"input_voltage": pick(inp, "voltage"), "input_frequency": pick(inp, "frequency"),
            "output_frequency": pick(out, "frequency"), "output_current": pick(out, "current")}


def _limits(spec: dict) -> dict:
    """Allowed range of each condition field, taken from the declared input/output."""
    inp, out = spec.get("input", {}), spec.get("output", {})
    result = {}
    for key, port, part in (("input_voltage", inp, "voltage"), ("input_frequency", inp, "frequency"),
                            ("output_frequency", out, "frequency"), ("output_current", out, "current")):
        rng = port.get(part)
        if isinstance(rng, dict) and _number(rng.get("nominal")):
            lo = rng.get("min", rng["nominal"]) if _number(rng.get("min", rng["nominal"])) else rng["nominal"]
            hi = rng.get("max", rng["nominal"]) if _number(rng.get("max", rng["nominal"])) else rng["nominal"]
            result[key] = (min(lo, rng["nominal"]), max(hi, rng["nominal"]))
    return result


def _check_conditions(spec: dict, issues: list) -> None:
    conds = spec.get("conditions")
    if not isinstance(conds, dict) or not conds:
        issues.append("conditions 应为非空对象：工况名 → {字段: 数值或两个数值的列表}")
        return
    defaults, limits = _defaults(spec), _limits(spec)
    for name, cond in conds.items():
        if not isinstance(cond, dict):
            issues.append(f"工况 {name} 应为对象")
            continue
        for key in sorted(set(cond) - CONDITION_FIELDS - CASE_FIELDS):
            issues.append(f"工况 {name}.{key} 不是已知字段，可用 {sorted(CONDITION_FIELDS | CASE_FIELDS)}")
        _check_case_fields(name, cond, issues)
        if "cycle" in cond and not spec_evidence.valid_cycle(cond["cycle"]):
            issues.append(f"工况 {name}.cycle 需要测量通道、完整周期数和各电平的值与时长")
        for key in sorted(CONDITION_FIELDS):
            value = cond.get(key, defaults.get(key))
            if key not in cond and value is None:
                continue
            values = value if isinstance(value, list) else [value]
            if not values or not all(_number(v) and v > 0 for v in values):
                issues.append(f"工况 {name}.{key} 应为正数，或两个及以上正数组成的列表")
                continue
            if isinstance(value, list) and len(value) < 2:
                issues.append(f"工况 {name}.{key} 写成列表时至少要两个值")
            lo, hi = limits.get(key, (None, None))
            if key in ("input_voltage", "output_current") and lo is not None:
                bad = [v for v in values if v < lo - 1e-12 or v > hi + 1e-12]
                if bad:
                    issues.append(f"工况 {name}.{key} 的 {bad} 超出输入/输出声明的范围 {lo}～{hi}")


def _check_case_fields(name: str, cond: dict, issues: list) -> None:
    _check_transition(cond, "load_transition_10_90_s", f"工况 {name}", issues)
    for key in ("duration", "storage_voltage"):
        if key in cond and not (_number(cond[key]) and cond[key] > 0):
            issues.append(f"工况 {name}.{key} 应为正数（秒或伏）")
    for key in ("settle", "steady_since_s"):
        if key in cond and not (_number(cond[key]) and cond[key] >= 0):
            issues.append(f"工况 {name}.{key} 应为非负秒数")
    if "storage_speedup" in cond and not (_number(cond["storage_speedup"]) and cond["storage_speedup"] >= 1):
        issues.append(f"工况 {name}.storage_speedup 应为 ≥ 1 的数（储能电容缩小、时间按同一倍数压缩）")
    if "fixtures" in cond:
        fixtures = cond["fixtures"]
        if (not isinstance(fixtures, dict) or not fixtures
                or not all(isinstance(k, str) and k and isinstance(v, dict) and v for k, v in fixtures.items())):
            issues.append(f"工况 {name}.fixtures 应为 {{测试台元件 ID: {{仿真设置}}}}，例如 "
                          "{\"Ksc\": {\"state\": [[0, \"off\"], [0.2, \"on\"]]}}；元件须写在电路的 bench.fixtures 里")
        elif cond.get("storage_speedup", 1) != 1:
            issues.append(f"工况 {name}.fixtures 里的时刻按电路原始秒数，不能和 storage_speedup 一起用")
    events = cond.get("events")
    if events is None:
        return
    if not isinstance(events, list) or not events or len(events) > MAX_EVENTS:
        issues.append(f"工况 {name}.events 应为 1～{MAX_EVENTS} 项的列表，"
                      "如 [{\"at\": 0.005, \"kind\": \"input_off\"}]")
        return
    last = -1.0
    for i, ev in enumerate(events):
        where = f"工况 {name}.events[{i}]"
        if not isinstance(ev, dict):
            issues.append(f"{where} 应为对象")
            continue
        kind = ev.get("kind")
        if kind not in EVENT_KINDS:
            issues.append(f"{where}.kind 应为 {sorted(EVENT_KINDS)} 之一")
            continue
        for key in sorted(set(ev) - {"at", "kind", "note", *EVENT_KINDS[kind]}):
            issues.append(f"{where}.{key} 不是 {kind} 事件的字段")
        if not (_number(ev.get("at")) and ev["at"] > 0):
            issues.append(f"{where}.at 应为大于 0 的时刻（秒）")
        elif ev["at"] <= last:
            issues.append(f"{where}.at 必须晚于前一个事件")
        else:
            last = ev["at"]
        for key in EVENT_KINDS[kind]:
            if not (_number(ev.get(key)) and ev[key] >= 0):
                issues.append(f"{where} 需要非负的 {key}")
        if cond.get("duration") is not None and _number(ev.get("at")) and _number(cond["duration"]) \
                and ev["at"] >= cond["duration"]:
            issues.append(f"{where}.at 不在仿真时长 duration 之内")


def _check_indicators(spec: dict, issues: list) -> None:
    inds = spec.get("indicators")
    if not isinstance(inds, list) or not inds:
        issues.append("indicators 应为非空列表")
        return
    conds = spec.get("conditions") if isinstance(spec.get("conditions"), dict) else {}
    seen = set()
    for i, ind in enumerate(inds):
        where = f"indicators[{i}]"
        if not isinstance(ind, dict):
            issues.append(f"{where} 应为对象")
            continue
        where = f"指标 {ind.get('id', i)}"
        for key in sorted(set(ind) - INDICATOR_FIELDS):
            issues.append(f"{where}.{key} 不是已知字段，可用 {sorted(INDICATOR_FIELDS)}")
        if not isinstance(ind.get("id"), str) or not ind["id"]:
            issues.append(f"{where} 需要字符串 id，例如题号 \"1\"、\"2a\"")
        elif ind["id"] in seen:
            issues.append(f"{where}: id 重复")
        seen.add(ind.get("id"))
        q = QUANTITIES.get(ind.get("quantity"))
        if q is None:
            issues.append(f"{where}.quantity 应为 {sorted(QUANTITIES)} 之一")
            continue
        if q.needs_ac_input and (spec.get("input") or {}).get("kind") != "ac":
            issues.append(f"{where}: {q.label} 只适用于交流输入")
        if q.needs_ac_output and (spec.get("output") or {}).get("kind") != "ac":
            issues.append(f"{where}: {q.label} 只适用于交流输出")
        name = ind.get("quantity")
        if "text" in ind and (not isinstance(ind["text"], str) or not ind["text"].strip()):
            issues.append(f"{where}.text 应为题目原句")
        if spec_evidence.INTERVAL_FIELDS.intersection(ind):
            measurement = {key: ind[key] for key in spec_evidence.INTERVAL_FIELDS if key in ind}
            issues.extend(spec_evidence.check({where: {**measurement, "text": where}}, {where: ind}))
        allowed = {*q.extra, *q.optional, *(("window",) if name in WINDOW_QUANTITIES else ())}
        for key in ("after", "level", "window", "source", "average", "hold", "harmonics"):
            if key in ind and key not in allowed:
                issues.append(f"{where}: {q.label} 不用 {key}")
        if "harmonics" in ind and (type(ind["harmonics"]) is not int or not 2 <= ind["harmonics"] <= MAX_HARMONICS):
            issues.append(f"{where}.harmonics 应为 2～{MAX_HARMONICS} 的整数：THD 计到第几次谐波（如 40、100）")
        if q.judge == "band" or "target" in q.extra:
            if not _number(ind.get("target")) or not _number(ind.get("tolerance")) or ind["tolerance"] < 0:
                issues.append(f"{where}: {q.label} 需要 target 和非负的 tolerance"
                              + ("（输出电压回到的范围）" if q.judge != "band" else ""))
        if q.judge == "band":
            if "min" in ind or "max" in ind:
                issues.append(f"{where}: {q.label} 用 target ± tolerance 表示，不写 min/max")
        elif q.judge == "range":
            if not any(_number(ind.get(k)) for k in ("min", "max")) or any(
                    k in ind and not _number(ind[k]) for k in ("min", "max")):
                issues.append(f"{where}: {q.label} 写 min、max 或两者")
            elif all(_number(ind.get(k)) for k in ("min", "max")) and ind["min"] > ind["max"]:
                issues.append(f"{where}: min 大于 max")
            if "target" in ind:
                issues.append(f"{where}: {q.label} 只写 min／max")
        else:
            key, other = q.judge, ("max" if q.judge == "min" else "min")
            if not _number(ind.get(key)):
                issues.append(f"{where}: {q.label} 需要 {key}")
            if other in ind or ("target" in ind and "target" not in q.extra):
                issues.append(f"{where}: {q.label} 只写 {key}")
            if q.unit == "" and _number(ind.get(key)) and not 0 < ind[key] <= 1:
                issues.append(f"{where}: {q.label} 写成小数，例如 98% 写 0.98，0.3% 写 0.003")
        if "level" in q.extra and not _number(ind.get("level")):
            issues.append(f"{where}: {q.label} 需要 level（充到多少伏算充满）")
        if "window" in ind and ind["window"] not in WINDOWS:
            issues.append(f"{where}.window 可选 full（从开机取样）、all（稳定后全段）或 end（末段）")
        if "source" in ind and ind["source"] not in EFFICIENCY_SOURCES:
            issues.append(f"{where}.source 应为 {list(EFFICIENCY_SOURCES)} 之一")
        if "average" in ind and not (_number(ind["average"]) and ind["average"] >= 0):
            issues.append(f"{where}.average 为零时读瞬时值，为正时按该时长滑动平均（秒）")
        elif ind.get("average") and name in PERIOD_AVERAGED:
            issues.append(f"{where}.average 只能写 0：{q.label}默认按一个开关周期的滑动平均判，"
                          "写 0 表示按记录的瞬时值判（原文写明了测量带宽的题目）")
        if "recovery" in ind and not (_number(ind["recovery"]) and ind["recovery"] > 0):
            issues.append(f"{where}.recovery 应为正的恢复窗口时长（秒）")
        if "hold" in ind and not (_number(ind["hold"]) and _number(ind.get("max")) and ind["hold"] >= ind["max"]):
            issues.append(f"{where}.hold 是事件后输出须一直留在范围内的观察时长（秒），不短于恢复时限 max")
        if "after" in ind and ind["after"] not in EVENT_KINDS:
            issues.append(f"{where}.after 应为事件种类 {sorted(EVENT_KINDS)} 之一")
        cname = ind.get("condition")
        if cname not in conds:
            issues.append(f"{where}.condition 应为 conditions 里的工况名")
        elif q.events or "after" in ind:
            events = conds[cname].get("events") if isinstance(conds[cname], dict) else None
            kinds = [e.get("kind") for e in events or [] if isinstance(e, dict)]
            want = ind.get("after", "input_off" if ind.get("quantity") == "holdup_time" else None)
            if not kinds:
                issues.append(f"{where}: {q.label} 的工况 {cname} 需要写 events（如输入断开、负载阶跃）")
            elif want and want not in kinds:
                issues.append(f"{where}: 工况 {cname} 里没有 {want} 事件")
        elif q.sweep:
            value = conds[cname].get(q.sweep) if isinstance(conds[cname], dict) else None
            if not (isinstance(value, list) and len(value) >= 2):
                issues.append(f"{where}: {q.label} 的工况 {cname} 需要把 {q.sweep} 写成至少两个值")
            elif isinstance(ind.get("denominator"), dict) and _number(ind["denominator"].get("measured_at")) and not any(
                    _number(v) and abs(v - ind["denominator"]["measured_at"]) <= 1e-9 * max(1.0, abs(v)) for v in value):
                issues.append(f"{where}.denominator.measured_at 应为工况 {cname} 的 {q.sweep} 之一：{value}")
        if "denominator" in ind:
            den = ind["denominator"]
            if not q.sweep:
                issues.append(f"{where}: {q.label} 不用 denominator")
            elif not ((_number(den) and den > 0) or (isinstance(den, dict) and set(den) == {"measured_at"}
                                                       and _number(den["measured_at"]))):
                issues.append(f"{where}.denominator 写题目规定的分母：固定电压写伏数（如 36），"
                              f"某一工况的实测输出电压写 {{\"measured_at\": {q.sweep} 的值}}（如轻载端 0.2）")
        if "margin" in ind and not (_number(ind["margin"]) and ind["margin"] >= 0):
            issues.append(f"{where}.margin 是这一项要留的设计余量，单位与读数相同（比例写小数），须为非负数")
        if "points" in ind and not (_number(ind["points"]) and ind["points"] >= 0):
            issues.append(f"{where}.points 应为非负数")


def check(spec: dict) -> list[str]:
    """Every problem in the spec, as plain sentences.  An empty list means it can be used."""
    issues: list[str] = []
    if not isinstance(spec, dict):
        return ["顶层应为 JSON 对象"]
    if spec.get("format") != FORMAT:
        issues.append(f"format 应为 \"{FORMAT}\"")
    for key in sorted(set(spec) - TOP_FIELDS):
        issues.append(f"{key} 不是已知的顶层字段，可用 {sorted(TOP_FIELDS)}")
    if "confirmed" in spec and not isinstance(spec["confirmed"], bool):
        issues.append("confirmed 应为 true 或 false")
    _check_port("input", spec.get("input"), issues)
    _check_port("output", spec.get("output"), issues)
    out = spec.get("output") if isinstance(spec.get("output"), dict) else {}
    if "current" not in out and "power" not in out:
        issues.append("output 需要写 current 或 power 之一")
    _check_conditions(spec, issues)
    _check_indicators(spec, issues)
    if "plan_checks" in spec and not issues:
        from .plan_verification import check_schema
        issues.extend(check_schema(spec))
    from .bench_items import check as check_bench
    issues.extend(check_bench(spec))
    if "requirements" in spec and not issues:
        indicators = {ind["id"]: ind for ind in spec["indicators"]}
        issues.extend(spec_evidence.check(spec["requirements"], indicators))
    if not issues:
        try:
            cases(spec)
        except SpecError as exc:
            issues.append(str(exc))
    return issues


def _phase_voltage(port: dict) -> float:
    v = port["voltage"]
    if port.get("kind") == "ac" and port.get("phases") == 3 and v.get("measure", "line_rms") in ("line_rms", "rms"):
        return v["nominal"] / math.sqrt(3)
    return v["nominal"]


def phase_resistance(output: dict, line_current: float) -> float:
    """Balanced three-phase resistor bank; the frozen bench defaults to star."""
    star = _phase_voltage(output) / line_current
    return 3 * star if (output.get("load") or {}).get("connection") == "delta" else star


def derive(spec: dict) -> dict:
    """Numbers every later step needs, computed only from the spec (no topology yet)."""
    inp, out = spec["input"], spec["output"]
    vout = out["voltage"]["nominal"]
    three = out.get("kind") == "ac" and out.get("phases") == 3
    if "current" in out:
        iout = out["current"]["nominal"]
        pout = (math.sqrt(3) if three else 1.0) * (vout if not three else _line(out)) * iout
    else:
        pout = out["power"]["nominal"]
        iout = pout / ((math.sqrt(3) * _line(out)) if three else vout)
    vph = _phase_voltage(out)
    eta = next((ind["min"] for ind in spec["indicators"] if ind.get("quantity") == "efficiency"), None)
    vin_min = inp["voltage"].get("min", inp["voltage"]["nominal"])
    in_three = inp.get("kind") == "ac" and inp.get("phases") == 3
    pin = pout / eta if eta else pout
    iin = pin / ((math.sqrt(3) * vin_min) if in_three else vin_min)
    result = {"output_power_w": pout, "output_current_a": iout, "output_phase_voltage_v": vph,
              "efficiency_assumed": eta, "input_power_max_w": pin, "input_current_max_a": iin}
    if out.get("kind") == "ac" and out["voltage"].get("measure") in (None, "rms", "line_rms", "phase_rms"):
        result["output_peak_voltage_v"] = _line(out) * math.sqrt(2)
    if inp.get("kind") == "ac":
        result["input_peak_voltage_max_v"] = inp["voltage"].get("max", inp["voltage"]["nominal"]) * math.sqrt(2)
    load_ = out.get("load") or {}
    if load_.get("kind") == "resistive":
        if three:
            star = vph / iout
            result["load_resistance_star_ohm"] = star
            result["load_resistance_delta_ohm"] = 3 * star
            imin = (out.get("current") or {}).get("min")
            if imin:
                result["load_resistance_star_light_ohm"] = vph / imin
        else:
            result["load_resistance_ohm"] = vout / iout
    return result


def _line(port: dict) -> float:
    v = port["voltage"]
    if port.get("kind") == "ac" and port.get("phases") == 3 and v.get("measure") == "phase_rms":
        return v["nominal"] * math.sqrt(3)
    return v["nominal"]


def cases(spec: dict) -> list[Case]:
    """Expand the named conditions into distinct operating points, shared between indicators."""
    defaults = _defaults(spec)
    points: dict[tuple, Case] = {}
    for ind in spec["indicators"]:
        cond = spec["conditions"][ind["condition"]]
        merged = {k: cond.get(k, defaults.get(k)) for k in sorted(CONDITION_FIELDS)
                  if cond.get(k, defaults.get(k)) is not None}
        axes = [[(k, x) for x in (v if isinstance(v, list) else [v])] for k, v in merged.items()]
        fixed = {k: cond[k] for k in sorted(CASE_FIELDS) if k in cond}
        for combo in itertools.product(*axes):
            values = {**dict(combo), **fixed}
            key = json.dumps(values, sort_keys=True)
            if key not in points:
                if len(points) >= CASE_LIMIT:
                    raise SpecError(f"工况展开后超过 {CASE_LIMIT} 个，请检查列表")
                points[key] = Case(f"case{len(points) + 1}", values)
            if ind["id"] not in points[key].indicators:
                points[key].indicators.append(ind["id"])
    return list(points.values())


def shared_cases(spec: dict, expanded=None, aliases=None) -> list[tuple[str, list[str]]]:
    """Names whose entire sweeps coincide. Separate sweeps may share individual points."""
    names = {ind["id"]: ind["condition"] for ind in spec["indicators"]}
    by_name = {}
    for case in cases(spec) if expanded is None else expanded:
        case_id = (aliases or {}).get(case.id, case.id)
        for iid in case.indicators:
            by_name.setdefault(names[iid], set()).add(case_id)
    groups = {}
    for name, ids in by_name.items():
        groups.setdefault(tuple(sorted(ids)), []).append(name)
    return [("、".join(ids), group) for ids, group in groups.items() if len(group) > 1]


def shared_case_text(case_id: str, conditions: list[str]) -> str:
    return (f"{'、'.join(conditions)} 展开的全部测试条件相同（代表工况 {case_id}），两组指标只能取得相同台架的波形。"
            "两个工况的测试台不同（电容组接入开关、使能的动作时刻，电容组初值）时，在各自工况写 fixtures；"
            "确实是同一工况就合成一个工况名")


def plan(spec: dict) -> list[dict]:
    """One row per indicator: what is judged, at which cases, and how it is verified."""
    by_indicator: dict[str, list[str]] = {}
    for case in cases(spec):
        for iid in case.indicators:
            by_indicator.setdefault(iid, []).append(case.id)
    rows = []
    for ind in spec["indicators"]:
        q = QUANTITIES[ind["quantity"]]
        if q.judge == "band":
            target = f"{ind['target']:g} ± {ind['tolerance']:g} {q.unit}".strip()
        elif q.judge == "range":
            target = (f"{ind['min']:g}～{ind['max']:g} {q.unit}" if "min" in ind and "max" in ind
                      else f"≤ {ind['max']:g} {q.unit}" if "max" in ind else f"≥ {ind['min']:g} {q.unit}")
        else:
            sign = "≥" if q.judge == "min" else "≤"
            value = ind[q.judge]
            target = f"{sign} {value * 100:g}%" if q.unit == "" else f"{sign} {value:g} {q.unit}"
            if "target" in q.extra:
                target += f"（回到 {ind['target']:g} ± {ind['tolerance']:g} V）"
            if "level" in q.extra:
                target += f"（充到 {ind['level']:g} V）"
        row = {"id": ind["id"], "quantity": ind["quantity"], "label": q.label, "target": target,
               "condition": ind["condition"], "cases": by_indicator.get(ind["id"], []),
               "route": q.route, "route_text": ROUTE_TEXT[q.route], "points": ind.get("points")}
        if q.sweep:
            den = ind.get("denominator")
            row["denominator"] = (f"{den['measured_at']:g} {'A' if q.sweep == 'output_current' else 'V'} 工况实测输出电压"
                                  if isinstance(den, dict) else f"题定 {den:g} V" if den is not None
                                  else "额定输出电压" if (spec.get("output") or {}).get("kind") != "ac"
                                  else "额定工况实测值")
        rows.append(row)
    return rows


def report(spec: dict) -> dict:
    """check + derive + cases + plan, for the CLI and later for the Agent."""
    issues = check(spec)
    if issues:
        return {"ok": False, "issues": issues}
    warnings = [f"指标 {ind['id']} 的原文提到分母，目前沿用默认算法。可按原题填写 denominator。"
                for ind in spec["indicators"] if QUANTITIES[ind["quantity"]].sweep
                and "denominator" not in ind and "分母" in (ind.get("text") or "")]
    warnings += [shared_case_text(case_id, names) for case_id, names in shared_cases(spec)]
    return {"ok": True, "confirmed": bool(spec.get("confirmed")), "derived": derive(spec), "warnings": warnings,
            "source_review": source_review(spec),
            "cases": [{"id": c.id, **c.values, "indicators": c.indicators} for c in cases(spec)],
            "plan": plan(spec)}


def source_review(spec):
    """Show the quoted task beside the indicator and flag incomplete cycle schedules."""
    requirements = spec.get("requirements", {})
    indicators = {ind["id"]: ind for ind in spec["indicators"]}
    rows = []
    for iid in dict.fromkeys([*indicators, *requirements]):
        ind = indicators.get(iid)
        source = requirements.get(iid)
        text = (source.get("text") if isinstance(source, dict) else source) or (ind or {}).get("text")
        if not text:
            continue
        req = ((spec_evidence.rule(spec, ind) or {k: v for k, v in ind.items() if k in spec_evidence.FIELDS})
               if ind else source if isinstance(source, dict) else {})
        if ind:
            cond = {**_defaults(spec), **spec["conditions"][ind["condition"]]}
            if isinstance(source, dict) and source.keys() - {"text"}:
                differences = spec_evidence.differences(req, ind, cond)
            else:
                cycle = req.get("cycle")
                count = spec_evidence.planned_cycles(cond, cycle) if cycle else None
                differences = ([f"工况只安排了 {count} 个完整周期，要求 {cycle['count']} 个"]
                               if count is not None and count < cycle["count"] else [])
        else:
            differences = ["原题条款没有对应指标"]
        rows.append({"indicator": iid, "text": text, "criteria": {k: v for k, v in req.items() if k != "text"},
                     "differences": differences})
    quoted = {r["indicator"] for r in rows}
    return {"basis": "source_requirements" if quoted else "spec_only", "rows": rows,
            "unmapped_indicators": [iid for iid in indicators if iid not in quoted]}


EXAMPLE = {
    "format": FORMAT,
    "title": "24 V 转 12 V 直流降压电源",
    "source": {"kind": "product", "note": "从用户的题目原文逐项读出，未写明的值不要补"},
    "confirmed": False,
    "input": {"kind": "dc", "voltage": {"nominal": 24, "min": 18, "max": 30, "measure": "dc"}},
    "output": {"kind": "dc", "voltage": {"nominal": 12, "measure": "dc"},
               "current": {"nominal": 2.0, "min": 0.2, "measure": "dc"},
               "load": {"kind": "resistive"}},
    "conditions": {
        "rated": {"input_voltage": 24, "output_current": 2.0},
        "load_change": {"output_current": [0.2, 2.0]},
        "input_change": {"input_voltage": [18, 30]},
    },
    "indicators": [
        {"id": "1", "quantity": "output_voltage", "target": 12, "tolerance": 0.1, "condition": "rated"},
        {"id": "2", "quantity": "output_ripple", "max": 0.05, "condition": "rated"},
        {"id": "3", "quantity": "efficiency", "min": 0.9, "condition": "rated"},
        {"id": "4", "quantity": "load_regulation", "max": 0.01, "condition": "load_change"},
        {"id": "5", "quantity": "line_regulation", "max": 0.01, "condition": "input_change"},
    ],
}


DYNAMIC_EXAMPLE = {
    "conditions": {
        "loss": {"input_voltage": 12, "output_current": 3, "storage_voltage": 13,
                 "events": [{"at": 0.005, "kind": "input_off"}], "duration": 0.03},
        "charge": {"input_voltage": 12, "output_current": 1, "storage_voltage": 9,
                   "storage_speedup": 1000, "duration": 30},
    },
    "indicators": [
        {"id": "2", "quantity": "recovery_time", "max": 0.02, "target": 12, "tolerance": 0.3,
         "after": "input_off", "condition": "loss"},
        {"id": "1", "quantity": "charge_time", "max": 30, "level": 14.8, "condition": "charge"},
        {"id": "1b", "quantity": "storage_voltage", "max": 15, "condition": "charge"},
    ],
    "bench": {"input": "Vin", "input_switch": "Q0", "load": "Iload", "storage": "Csc",
              "probes": {"output_voltage": "v_bus", "input_current": "-i_in", "storage_voltage": "v_sc"}},
}


def guide(*, unattended: bool = False) -> dict:
    """Field rules, quantities and a small example, for an assistant that writes a spec."""
    if unattended:
        review_steps = [
            "自行逐项对照原题，记录有歧义之处及采用的假设，保持 confirmed 为 false 并用 save_design_spec 保存。",
            "方案定稿后用 design_review 逐项自查。可以用 checkpoint(stage=\"plan\") 留档，然后自行运行仿真。"
            "仿真失败时根据日志定位原因、修改并复跑，留存修改前后的证据。",
        ]
    else:
        review_steps = [
            "把读出的输入、输出、工况和每项指标列给用户核对，读不准的地方直接问用户。",
            "用户确认后才把 confirmed 改为 true，再用 save_design_spec 保存。",
            "方案定稿（拓扑、主要参数、控制方式）后调用 design_review：逐项回答合闸冲击与预充、启动时序、过流与短路、"
            "断电与重接等问题，交另一个模型或用户评审，再用 checkpoint(stage=\"plan\") 把方案交给用户看，等用户点头。",
        ]
    return {
        "format": FORMAT,
        "file_suffix": ".spec.json",
        "steps": [
            "从题目原文逐项读出输入、输出、被排除的部分（如题目给定的变压器）、测试工况和考核指标。",
            "写成指标表，confirmed 写 false，调用 check_design_spec 直到没有问题。",
            *review_steps,
            "仿真后先看余量（run_design_cases 的 design_margin、measure_waveform 的 margin）：余量不够或超限的项，"
            "改电路重跑那个工况，直到余量够：元件值、给定值、限幅、接线（如预充支路）、开关合上的先后和时刻都可以改；"
            "不要为贴着限值的读数补证据，也不要记下不合格就去做别的工况。每次修改用 change_note 写明原因，"
            "看返回的 design_change：同一工况改善了多少、有没有把别的项改坏。用 checkpoint(stage=\"results\") 记录实际结果。",
            "证据放在最后：余量够的项，读数加波形图即可。只有改了设计仍调不出余量的项，或用户要求严格复核的项，"
            "才交给 plan_evidence 补步长减半复核、三窗判稳、平均模型与开关级的偏差 δ（加 background=true 补齐）。"
            "效率项用 choose_parts 选器件后再调 efficiency_estimate。",
            "出图前用 checkpoint(stage=\"figures\") 记录图纸清单，再按返回的 next_step 继续。",
        ],
        "fields": {
            "top": sorted(TOP_FIELDS),
            "port": sorted(PORT_FIELDS),
            "range": sorted(RANGE_FIELDS),
            "condition": sorted(CONDITION_FIELDS | CASE_FIELDS),
            "indicator": sorted(INDICATOR_FIELDS),
            "requirement": ["text"],
            "voltage_measure": sorted(VOLTAGE_MEASURES),
            "current_measure": sorted(CURRENT_MEASURES),
            "load_kind": sorted(LOAD_KINDS),
            "load_connection": sorted(LOAD_CONNECTIONS),
        },
        "rules": [
            "input/output 的 kind 为 ac 或 dc；交流要写 phases（1 或 3）和 frequency。",
            "voltage、current、power、frequency 写成 {nominal, min, max}；三相电压默认按线电压有效值。",
            "output 至少写 current 或 power 之一。",
            "conditions 里没写的项取额定值；写成两个值的列表表示要在这两个值之间比较。",
            "比例一律写小数：98% 写 0.98，0.3% 写 0.003。",
            f"一张表展开的仿真工况不超过 {CASE_LIMIT} 个。",
            "动态工况写 events：[{\"at\": 秒, \"kind\": \"input_off\"|\"input_on\"|\"load\"|\"input_voltage\"}]，"
            "load 事件另写 output_current，input_voltage 事件另写 input_voltage；时刻逐个增大。",
            "负载从 10% 到 90% 的上升和下降时间（秒）写 output.load.transition_10_90_s，"
            "单工况可用 load_transition_10_90_s 覆盖。两端的线性过渡总时长为该值除以 0.8。",
            "把方案中的时序、斜坡、取样区间、保护阈值和输入降压级占空余量列入 plan_checks。"
            "每项填 condition、fact、value 或 min/max，可加绝对 tolerance。先用 design_review 看工况实际生成的 facts。"
            "例如 switch.K1.rising_s、load.transition_10_90_s、window.指标编号.s、protection.oc.trip、"
            "pwm.QH.max_duty、pwm.QH.ideal_buck_ceiling_v。control.块名.threshold 是固定比较阈值，"
            "control.块名.half_response_s 是锁存状态从零到一半的模型响应秒数。事件时刻按原工况秒数。单个预期约束每条边，数组按序核对全部边。",
            "储能工况可写 storage_voltage（电容初始电压）、duration（仿真时长）、settle（不计入判定的启动时间）；"
            "几秒到几十秒的充放电写 storage_speedup（如 1000），电容缩小、时间按同一倍数压缩，充电和保持时间按倍数还原。",
            "恢复时间 recovery_time、保持时间 holdup_time 另写输出电压要回到的 target、tolerance，after 写从哪种事件算起；"
            "原文或验收表规定了恢复后要守多久（如“保持到断电后 100 ms”）的，恢复时间写 hold（秒，从事件起算，"
            "到下一事件为止），恢复时刻取此后一直到事件后 hold 都在范围内的最早时刻；不写 hold 时回到范围内稳住 max 的一半即算恢复；"
            "保持时间按连续在范围内计，第一次越界即停止，只有题目明确允许切换跌落时才写 recovery（秒）；"
            "充电时间 charge_time 写 level（充到多少伏）：读数取此后一直到观察终点都在 level 以上（同一工况写了储能端电压 max 时，还要不超过它）的最早时刻，首次达到 level 的时刻另报（first_reach_s）；输入电流、储能端电流可写 average（滑动平均秒数）；"
            "储能端电流是充电电流上限：流入电容组为正，判最大正值，电容组向外放电的负值不计。"
            "工具用电容组两端电压核对电流通道的正方向，所以 bench.probes.storage_voltage 要接在 bench.storage 那只电容自己的两端；"
            "直流输出电压、恢复时间、保持时间在开关级记录上按一个开关周期的滑动平均判（原文写明测量带宽的写 average=0 按瞬时值判）；"
            "储能端电压 storage_voltage 写 min／max；效率 source 写 storage 表示从电容端口算起。",
            "直流输出电压、电流默认取末段。交流输出默认从 settle 后按实测整基波周期取有效值，至少 100 ms。"
            "三相 bench.load 可填三个电阻 ID，output.load.connection 可填 star 或 delta。"
            "bench.probes.output_voltage 按 AB、BC、CA 顺序填三个线电压探头，output_current 按 A、B、C 填线电流探头。",
            "输出频率、输出电压 THD、输入电流 THD、输入功率因数与交流有效值用同一个取样窗（settle 之后的整基波周期，至少 100 ms）。"
            "频率按首末同向过零点之间的整周期数除以时间；THD 可写 harmonics（计到第几次，如 100），不写时显示计到 40 次的值，"
            "并要求计到 20 kHz 的结论相同；功率因数是平均功率除以电压、电流有效值之积，需要 bench.probes 的 input_voltage 和 "
            "input_current（供电时电流为正，电压源电流要在通道名前加 -）。",
            "工况里的 output_frequency 默认只是读数用的标签。要让它改到电路上，在 bench 写 "
            "commands：{\"output_frequency\": {\"input\": \"w0\", \"scale\": 6.283185307}}，"
            "表示把工况频率乘 scale 后写进 closed_loop.inputs 的定值 w0（角频率给定 2π·f）；"
            "频率给定是电路里的电压源时写 {\"source\": \"Vf\"}。该工况从启动起就按这个频率运行。",
            "output_ripple 经 10 Hz 一阶高通和 20 MHz 一阶低通测峰峰值。工况 steady_since_s 填已由波形核实的稳态时刻，"
            "从该时刻 5 s 后连续取 10 ms，需要原时间轴、窗前滤波历史和不超过 10 ns 的原始采样间隔。"
            "已有 CSV 可用 measure_waveform 复算并生成标注图。"
            "没写 steady_since_s 时只作估算：程序从波形找输出稳下来的时刻，之后要有约 80 ms 记录再加 10 ms 取样窗，"
            "所以读纹波的稳态工况 duration 至少写到启动结束后 90 ms。",
            "稳态工况的软启动长于 duration 的 20% 时要写 settle（启动结束的时刻）：不写就从 20% 处开始取样，"
            "启动过程会算进效率、交流有效值和 window=all 的读数。启动过程左右了结论的行记“未判定”，"
            "说明里给出该填的 settle，补填重跑即可；稳态超限和运行中跌落仍是“不合格”。",
            "设计余量：读数要离限值留出一段才算设计完成。默认单侧限值留 5%（1.20 A 的上限按 1.14 A 设计），"
            "target ± tolerance 或同时有 min、max 的留半带宽的四分之一（12 ± 0.3 V 按 12 ± 0.225 V 设计），"
            "效率、功率因数留离 1 的四分之一（0.90 按 0.925 设计）。某一项留不出这么多（两条限值夹得很近）或要多留时，"
            "在指标里写 margin（与读数同单位的绝对值，比例写小数），这是设计目标，不改变合格界限。",
            "实测项（bench_items，默认 estimate）：效率、输出纹波、温升由实物测，仿真只给估算，结果列“待实测”，"
            "不计入合格也不算未判定；估算越限或余量不够照样要改设计，余量够就停，不补步长复核、器件手册最不利值、PLECS 或整段开关模型。"
            "THD 和功率因数读数在限值以内、但不在允许范围靠里的一半（THD 上限 2% 时 > 1%，功率因数下限 0.98 时 < 0.99）也列“待实测”，"
            "越限照常不合格。直流的输入电流、储能端电流不写 average 或写 0（瞬时）时，按一个开关周期的滑动平均判（一个周期流过的电荷超过限值×开关周期的冲击判得出，"
            "更短的脉冲会被平均掉：器件脉冲电流、电感饱和和保护动作照旧按瞬时波形核），"
            "含开关纹波的瞬时峰值另列为实测项估算。某项要按原规则正式判时在该指标写 bench: false，或在表顶层写 bench_items: \"judge\" 全表照旧；"
            "别的被测量要当实测项写 bench: true。",
            "负载调整率、电压调整率的分子是各扫描工况输出电压的最大差；分母按原题写 denominator："
            "固定电压写伏数（如 36），某一工况的实测输出电压写 {\"measured_at\": 该工况的扫描值}"
            "（如轻载端 0.2 A 的实测电压写 {\"measured_at\": 0.2}）。不写时直流输出除以额定输出电压，"
            "交流输出除以额定工况的实测值。结果列出各工况读数和实际代入的分母。",
            "每项指标只填一次量、限值和读法，text 可附题目原句。普通工况 window=full 从开机取样，all 从 settle 起，end 取末段。"
            "同一工况的周期只在 conditions 里填一次 cycle。",
            "start/end 用实际波形的 {signal,edge:rising|falling,level} 定位，entry 可要求起点 {signal,value,tolerance}。"
            "while 用 {signal,min 或 max} 要求状态在整个区间内持续成立。"
            "signal 填测试台通道用途或实际探针名。statistic 可选 samples、mean、rms、peak。电流上限的 average=0 表示瞬时。",
            "cycle 用 {signal,count,phases:[{value,duration},...],tolerance,time_tolerance} 核实实测周期。"
            "duration 和 time_tolerance 用等效工况秒，average 用原始秒。常规间隔大于题定时间容差的一半时，批量仿真会把周期通道跨越平台阈值和已接探针的比较器翻转前后的求解器原始点加入波形；最大积分步长建议不超过容差的一半。两段跑按实际平均模型检查。cycle 指定 event=load 或 input_voltage 时，"
            "默认取样窗（包括 all 和 full）从首个实测起变沿到第 count 个完整周期结束。首个后向平均使用沿前真实记录。"
            "激励和实测通道须覆盖完整周期；显式 start/end/entry/while 仍按所写边界核对。没有 event 的 cycle 只核实周期。"
            "model 可选 simulation、switching、hardware。内置仿真只能给出模型内的结论。",
            "批量仿真用 run_design_cases（命令行 circuit-drawer spec-run）；电路要有 bench 段，写明输入源、负载和测量通道。"
            "测试台自己的元件（电容组的热插开关、附加负载和它的开关）写进 bench.fixtures，例如 [\"Ksc\"]："
            "它们的取值和动作时刻按被测条件记；没写进去的开关都算被测装置自己的，改它的动作时刻就是改电路。"
            "两个工况只差测试台怎么设（热插接与预接两种启动、两档电容容量）时，在工况里写 fixtures：{元件 ID: 仿真设置}，"
            "按电路原始秒数，合并进这个元件的设置（null 删去一项），例如热插接 {\"Ksc\": {\"state\": [[0, \"off\"], [0.2, \"on\"]]}}、"
            "预接 {\"Ksc\": {\"state\": \"on\", \"rise\": null, \"fall\": null}}；按时刻接入的开关没写 rise、fall 时，按定时开关默认 1 µs 过渡（原来存着的 PWM 边沿不沿用）；这样每种起始方式各成一个工况、同一批里各自取证，"
            "不必另建工程。数值完全相同的两个工况会并成一次仿真，design_review 的工况核对会拦下。"
            "充电时间从 start（实测接入或使能沿）起算，不写 start 时从 0 s 起算。",
            "题目原文规定了输出电压测量带宽时，在 bench 里写 output_bandwidth_hz（如 20e6）：输出电压按记录的瞬时值判，不按开关周期平均。",
        ],
        "quantities": {
            name: {"label": q.label, "unit": q.unit or "小数", "judge": q.judge,
                   "write": ["target", "tolerance"] if q.judge == "band" else [q.judge],
                   "route": q.route, "route_text": ROUTE_TEXT[q.route],
                   "needs_ac_input": q.needs_ac_input, "needs_ac_output": q.needs_ac_output,
                   "sweep": q.sweep}
            for name, q in QUANTITIES.items()
        },
        "example": EXAMPLE,
        "dynamic_example": DYNAMIC_EXAMPLE,
    }


def condition_text(values):
    parts = []
    for key, value in values.items():
        if key == "events":
            parts.append(f"{key}={len(value)} 个事件")
        elif key == "cycle":
            parts.append(f"{key}={value['count']} 个完整周期")
        elif key == "fixtures":
            parts.append(f"{key}={'、'.join(value)}")
        elif key not in ("id", "indicators"):
            parts.append(f"{key}={value:g}")
    return "，".join(parts)


def format_text(result: dict, title: str = "") -> str:
    if not result["ok"]:
        return "指标表有问题：\n" + "\n".join(f"{i}. {msg}" for i, msg in enumerate(result["issues"], 1))
    names = {"output_power_w": ("输出功率", "W"), "output_current_a": ("输出电流", "A"),
             "output_phase_voltage_v": ("输出相电压", "V"), "output_peak_voltage_v": ("输出（线）电压峰值", "V"),
             "input_power_max_w": ("最大输入功率", "W"), "input_current_max_a": ("最低输入电压时的输入电流", "A"),
             "input_peak_voltage_max_v": ("最高输入电压的峰值", "V"),
             "load_resistance_star_ohm": ("星形负载每相电阻（额定）", "Ω"),
             "load_resistance_delta_ohm": ("三角形负载每相电阻（额定）", "Ω"),
             "load_resistance_star_light_ohm": ("星形负载每相电阻（最小电流）", "Ω"),
             "load_resistance_ohm": ("负载电阻", "Ω"), "efficiency_assumed": ("按效率指标估算", "")}
    lines = [title or "指标表", "" if result["confirmed"] else "（尚未确认：confirmed 为 false）", "一、推导量"]
    for i, (key, value) in enumerate(result["derived"].items(), 1):
        if value is None:
            continue
        label, unit = names.get(key, (key, ""))
        lines.append(f"{i}. {label}：{value:.4g} {unit}".rstrip())
    lines.append("二、仿真工况")
    for i, c in enumerate(result["cases"], 1):
        vals = condition_text(c)
        lines.append(f"{i}. {c['id']}：{vals}；用于指标 {', '.join(c['indicators'])}")
    lines.append("三、指标与验证方式")
    for i, row in enumerate(result["plan"], 1):
        lines.append(f"{i}. 指标 {row['id']} {row['label']} {row['target']}，工况 {', '.join(row['cases'])}：{row['route_text']}")
    lines.extend(result.get("warnings", []))
    review = result.get("source_review", {})
    lines.append("四、原题对照" if review.get("rows") else "验收范围为指标表，尚无独立的原题条件。")
    for row in review.get("rows", []):
        lines.append(f"{row['indicator']}　{row['text']}　" + "，".join(row["differences"]))
    if review.get("rows") and review["unmapped_indicators"]:
        lines.append("尚无原题条件的指标　" + "、".join(review["unmapped_indicators"]))
    return "\n".join(line for line in lines if line != "")
