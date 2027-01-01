"""Bench items (实测项): readings the simulation only estimates; the bench measures them.

Readings dominated by switching and recovery losses, ESR, ESL, board parasitics or measurement
bandwidth are estimated from the model and measured on the bench.

Three kinds, set on a run_design_cases row as ``row["bench"]``:

1. ``bench``: the quantity is a bench item (BENCH: efficiency, output ripple, temperature rise).  The
   row keeps its reading and margin as an estimate and is shown as "待实测"; it is neither a pass nor
   undecided.  An estimate outside its limit or short of its design margin still asks for a redesign,
   as any simulated reading does; no precise evidence is chased for it (half step,
   datasheet worst case, PLECS, a whole switching run).
2. ``outer_half``: a harmonic distortion or a power factor (INNER_HALF) inside its limit, but outside the
   inner half of what the limit allows (THD under 2 % -> above 1 %; power factor over 0.98 -> under 0.99).
   The simulation leaves out the sampling and PWM update delay, quantisation, inductor non-linearity, the
   supply's own harmonics and device non-linear drops, and reads them low; only the inner half stands as a
   simulation verdict.  A reading over the limit stays a fail and asks for a redesign as any reading does.
3. ``ripple_peak``: the ripple-inclusive instantaneous peak of a DC current (a charging current read
   sample by sample).  The row itself is judged on the current's mean over one switching period (an
   inrush carries its charge through that mean: 1.2 A over a 12.5 us period is 15 uC, a hard-paralleled
   22 uF port moves about 200 uC); the peak with switching ripple on it is the bench estimate, kept as
   ``row["bench"]`` beside the row's own verdict.

``spec["bench_items"]``: "estimate" (default) does the above; "judge" grades every row as before.
"""
from __future__ import annotations

import math

MODES = ("estimate", "judge")
DEFAULT = "estimate"
BENCH = ("efficiency", "output_ripple", "temperature_rise")
INNER_HALF = ("thd_output_voltage", "thd_input_current", "power_factor")
PEAK_CURRENTS = ("storage_current", "input_current")
KINDS = ("bench", "outer_half", "ripple_peak")
LABEL = "待实测"
WHY = {
    "efficiency": "效率由开关损耗、二极管、磁件损耗和辅助用电决定，仿真只给估算，由实物测",
    "output_ripple": "纹波取决于电容 ESR/ESL、PCB 走线和测量带宽，仿真只给模型可见值，由实物测",
    "temperature_rise": "温升取决于散热、PCB 铜皮和环境，仿真只给估算，由实物测",
}
OUTER_HALF_WHY = ("仿真对采样和 PWM 更新延时、量化、电感非线性、电源自带谐波和器件非线性压降建模不全，读数偏乐观；"
                  "读数在限值以内，但不在允许范围靠里的一半（{inner}），结论交实物测。想留在仿真结论里，就改设计把读数拉进 {inner}")
RIPPLE_WHY = ("含开关纹波的瞬时峰值是实测项（取决于电感容差、ESR 和测量带宽），这里只给估算；"
              "本行判的是一个开关周期滑动平均（含接入或启动冲击）")
RIPPLE_BLANK = "平均模型没有开关纹波：含纹波的瞬时峰值要开关模型短窗估算"
# which reading a split row was judged on (spec_run._measure, row["split_basis"]); without a ripple peak
# the estimate says why (review of #427, 三.1)
SPLIT_BASIS = {
    "averaged": "平均模型的波形本身就是开关周期平均，本行按它的最大值判；含纹波的瞬时峰值要开关模型短窗估算",
    "short_record": "记录不足一个完整开关周期，本行按瞬时最大值判；含纹波的瞬时峰值待实测，缺够长的开关波形",
    "no_pwm": "电路查不到按频率开关的器件（没有 PWM 周期），本行按瞬时最大值判；含纹波的瞬时峰值待实测",
}


class BenchItemsError(ValueError):
    pass


def _number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def mode(spec: dict | None) -> str:
    """The spec's bench_items setting, "estimate" when it has none."""
    value = (spec or {}).get("bench_items", DEFAULT)
    if value not in MODES:
        raise BenchItemsError(f"bench_items 应为 {'、'.join(MODES)} 之一")
    return value


def check(spec: dict) -> list[str]:
    """Issues with the spec's bench_items and the indicators' ``bench`` field."""
    issues = []
    if "bench_items" in spec and spec["bench_items"] not in MODES:
        issues.append(f"bench_items 应为 {'、'.join(MODES)} 之一：estimate（默认）实测项只给估算、列“待实测”；"
                      "judge 实测项也按原规则正式判")
    for ind in spec.get("indicators") or []:
        if isinstance(ind, dict) and "bench" in ind and not isinstance(ind["bench"], bool):
            issues.append(f"指标 {ind.get('id')}.bench 应为 true 或 false：是否按实测项处理（不写时按被测量自动归）")
    return issues


def is_bench(ind: dict) -> bool:
    """Whether the whole indicator is a bench item: its own ``bench`` field, else its quantity."""
    if isinstance(ind.get("bench"), bool):
        return ind["bench"]
    return ind.get("quantity") in BENCH


def splits_peak(ind: dict, spec: dict | None, req: dict | None = None) -> bool:
    """Whether a current read sample by sample is judged on its one-period mean, its peak an estimate."""
    if mode(spec) != "estimate" or ind.get("bench") is False:
        return False
    name = ind.get("quantity")
    if name not in PEAK_CURRENTS or ind.get("average") or (req or {}).get("average"):
        return False
    return name == "storage_current" or ((spec or {}).get("input") or {}).get("kind") != "ac"


def inner_bound(quantity: str, lower, upper):
    """(side, bound) of the inner half of what the limit allows, or None."""
    if quantity == "power_factor" and _number(lower):
        return "lower", lower + (1 - lower) / 2
    if quantity in ("thd_output_voltage", "thd_input_current") and _number(upper):
        return "upper", upper / 2
    return None


def _shown(x, unit: str) -> str:
    from .design_margin import show
    return show(x, unit)


def classify(ind: dict, row: dict, spec: dict | None) -> dict | None:
    """The bench kind of one report row (see the module), or None for a simulation verdict."""
    if mode(spec) != "estimate" or not isinstance(ind, dict):
        return None
    name = ind.get("quantity")
    if is_bench(ind):
        return {"kind": "bench", "why": WHY.get(name, "按指标的 bench 设定作实测项：仿真只给估算，由实物测")}
    if ind.get("bench") is False:
        return None     # judged formally, as the indicator says, inner half or not (review of #427, 二.4)
    from .design_margin import averaged_only
    if averaged_only(row):
        return None     # where in its limit the averaged model read it says nothing (README 第五节 2g): undecided
    if name in INNER_HALF and row.get("status") != "fail":
        got = row.get("margin") if isinstance(row.get("margin"), dict) else {}
        value = got.get("value")
        lower, upper = (got.get("limits") or [ind.get("min"), ind.get("max")])[:2]
        inner = inner_bound(name, lower, upper)
        if inner is None or not _number(value):
            return None
        side, bound = inner
        within = (lower is None or value >= lower - 1e-12) and (upper is None or value <= upper + 1e-12)
        inside = value >= bound - 1e-12 if side == "lower" else value <= bound + 1e-12
        if within and not inside:
            unit = row.get("unit") or ""
            text = ("≥ " if side == "lower" else "≤ ") + _shown(bound, unit)
            return {"kind": "outer_half", "inner": bound, "side": side, "why": OUTER_HALF_WHY.format(inner=text)}
        return None
    return None


def _peaks_read(row: dict, *, pairs: list[tuple[float, float]] | None = None) -> tuple[list[dict], list[float]]:
    """Every ripple peak read on a switching record of the row, each with where it was read, and the ripple
    each sits above the one-period mean of the same record: the row's own record and its half-step twin,
    each switching window and its half-step twin (review of #427, 二.1: a peak only the half-step record
    resolved is a reading too). Collect step pairs from the same record only, before formatting the
    time span or adding any extrapolation. An unpaired reading still competes for the worst peak."""
    peaks, ripple = [], []

    def take(got, mean, where):
        if isinstance(got, dict) and _number(got.get("value")):
            peaks.append({**{k: got[k] for k in ("value", "witness_s") if k in got}, "read_in": where})
            if _number(mean):
                ripple.append(got["value"] - mean)
            return got["value"]

    def record(base, mean, twin, twin_mean, where):
        a = take(base, mean, where)
        b = take(twin, twin_mean, where + "（步长减半）")
        if pairs is not None and a is not None and b is not None:
            pairs.append((a, b))

    step = row.get("step_check") if isinstance(row.get("step_check"), dict) else {}
    half = step.get("half_step_reading") or {}
    record(row.get("bench_peak"), row.get("value"), half.get("bench_peak"), step.get("value_half_step"), "整段记录")
    staged = row.get("two_stage") if isinstance(row.get("two_stage"), dict) else {}
    for g in staged.get("windows") or []:
        if not isinstance(g, dict):
            continue
        span = g.get("window_s") or []
        at = f"开关短窗 {span[0]:.6g}～{span[1]:.6g} s" if len(span) == 2 and all(map(_number, span)) else "开关短窗"
        record(g.get("bench_peak"), g.get("value"), g.get("bench_peak_half_step"), g.get("value_half_step"), at)
    return peaks, ripple


def peak_estimate(ind: dict, row: dict) -> dict | None:
    """The bench estimate of a split peak current (``ripple_peak``): the largest ripple-inclusive peak read
    over the row, its switching windows and their half-step twins, graded against the row's own limit.  Where
    the averaged reading came closest to its limit outside every window, the one-period mean there plus the
    largest ripple a window saw is an extrapolation, labelled as one: the ripple changes with inductance,
    voltage, duty and mode, so it is no upper bound (review of #427, 二.2)."""
    from . import design_margin
    pairs = []
    peaks, ripple = _peaks_read(row, pairs=pairs)
    unit = row.get("unit") or "A"
    why = RIPPLE_WHY
    staged = row.get("two_stage") if isinstance(row.get("two_stage"), dict) else {}
    at = staged.get("peak_outside_s")
    if ripple and _number(at) and _number(row.get("value")):
        peaks.append({"value": row["value"] + max(ripple), "witness_s": at, "read_in": "外推", "extrapolated": True})
        why += (f"；平均模型最大值的时刻 {at:.6g} s 没有开关短窗，那里按平均读数加短窗里最大的纹波"
                f"（{_shown(max(ripple), unit)}）外推，只是估算，不是上界")
    if not peaks:
        if not row.get("period_split"):
            return None
        blank = SPLIT_BASIS.get(row.get("split_basis")) or RIPPLE_BLANK
        return {"kind": "ripple_peak", "why": blank, "margin": {"class": "unread", "text": blank}}
    worst = max(peaks, key=lambda g: g["value"])
    got = design_margin.grade([g["value"] for g in peaks], None, ind.get("max"), quantity=ind.get("quantity"),
                              unit=unit, pairs=pairs)
    return {"kind": "ripple_peak", "value": worst["value"], "value_text": _shown(worst["value"], unit),
            **({"witness_s": worst["witness_s"]} if _number(worst.get("witness_s")) else {}),
            "read_in": worst["read_in"], **({"extrapolated": True} if worst.get("extrapolated") else {}),
            "why": why, "margin": got}


NO_ESTIMATE = f"{LABEL}，还没有估算"          # README 第五节 2g: no switching model read it


def estimate_text(cls: str | None) -> str:
    """How a bench item stands, by the margin class of its estimate."""
    from .design_margin import CLASS_TEXT
    return f"{LABEL}（估算{CLASS_TEXT.get(cls, '没读到数')}）"


def annotate(report: dict, spec: dict) -> dict:
    """Set ``bench`` on every row of a run_design_cases report that is a bench item, and the mode on the
    report.  The frozen verdict (``status``) is left as the grader gave it."""
    report["bench_items"] = mode(spec)
    if report["bench_items"] != "estimate":
        return report
    from . import design_margin
    from .design_margin import BENCH_STEP
    inds = {i["id"]: i for i in spec.get("indicators", []) if isinstance(i, dict) and "id" in i}
    named = []
    for row in report.get("results", []):
        ind = inds.get(row.get("indicator"))
        if ind is None:
            continue
        got = classify(ind, row, spec) or (peak_estimate(ind, row) if row.get("period_split") else None)
        if not got:
            continue
        row["bench"] = got
        named.append(row["indicator"])
        if got["kind"] != "ripple_peak":
            cls = (row.get("margin") or {}).get("class")
            blank = cls == "unread" and design_margin.averaged_only(row)
            row["status_text"] = NO_ESTIMATE if blank else estimate_text(cls)
    dm = report.get("design_margin")
    if named and isinstance(dm, dict):
        dm["bench_items"] = list(dict.fromkeys(named))
        dm["next_step"] = (str(dm.get("next_step") or "") + BENCH_STEP + "、".join(dict.fromkeys(named))
                           + "）只给估算、列“待实测”：估算越限或余量不够就改设计，余量够就停，不补步长复核、器件手册最不利值或 PLECS")
    return report


def of_row(row: dict) -> dict | None:
    """The bench entry a design-log row or a results-table row carries, if any."""
    got = row.get("bench")
    return got if isinstance(got, dict) and got.get("kind") in KINDS else None


def whole(row: dict) -> bool:
    """Whether the whole row is a bench item (not a split peak, whose row is still judged)."""
    got = of_row(row)
    return bool(got) and got["kind"] in ("bench", "outer_half")


def counts(report: dict) -> dict:
    """The report's verdict counts for display: a whole bench row the grader passed or left open is counted
    as "bench" (待实测, neither a pass nor undecided); a fail stays a fail (the estimate asks for a redesign).
    ``bench_over``: bench estimates outside their limit (whole rows and ripple peaks), a redesign as a fail
    is.  The grader's own ``summary`` is not changed.  Under "judge" no row is a bench item: the counts are
    the summary's."""
    got = {k: int(v) for k, v in (report.get("summary") or {}).items() if isinstance(v, int)}
    got.setdefault("pass", 0), got.setdefault("open", 0), got.setdefault("fail", 0)
    got["bench"] = got["peak"] = got["peak_short"] = got["bench_over"] = 0
    for row in report.get("results") or []:
        if whole(row) and row.get("status") in ("pass", "open"):
            got[row["status"]] -= 1
            got["bench"] += 1
            margin = row.get("margin") if isinstance(row.get("margin"), dict) else {"class": row.get("class")}
            got["bench_over"] += margin.get("class") == "over"
        elif (peak := of_row(row)) and peak["kind"] == "ripple_peak":
            # the row is judged on its one-period mean; its ripple-inclusive peak is an estimate beside it
            got["peak"] += 1
            got["peak_short"] += (peak.get("margin") or {}).get("class") in ("thin", "over")
            got["bench_over"] += (peak.get("margin") or {}).get("class") == "over"
    return got


def standing(row: dict, *, shown: bool = True) -> str:
    """bench_short (an estimate outside its limit or short of its design margin: redesign), bench (an
    estimate with margin, to be measured) or bench_blank (no estimate yet) for a whole bench row.
    ``shown``: whether the model the row was read on shows the quantity (an averaged model shows no
    switching ripple: its reading is no estimate)."""
    if row.get("reported") or row.get("status") == "fail" or row.get("class") in ("thin", "over"):
        return "bench_short"
    return "bench" if row.get("class") == "wide" and shown else "bench_blank"


def peak_row(row: dict, unders: list | None = None) -> dict | None:
    """A results-table row for the bench estimate of a split peak (the worst of its conditions), or None.
    ``unders``: every bench setting the peak was estimated on, the worst one's first or not."""
    got = of_row(row)
    if not got or got["kind"] != "ripple_peak":
        return None
    m = got.get("margin") or {}
    under = row.get("under")
    return {"indicator": f"{row['indicator']}（纹波峰值）", "label": "含开关纹波的瞬时峰值", "derived_from": row["indicator"],
            "target": row.get("target") or "—", "reading": got.get("value_text") or "—",
            "class": m.get("class") or "unread", "status": "open", "case": row.get("case"), "under": under,
            "basis": ("平均模型最紧时刻没有开关短窗：平均读数加短窗里最大的纹波外推，只是估算，不是上界"
                      if got.get("extrapolated") else f"{got.get('read_in') or '开关模型短窗'}的瞬时值"),
            "note": got.get("why", ""), "runs": len(unders or [under]),
            "unders": list(dict.fromkeys(u for u in (unders or [under]) if u and u != "—")),
            # read on the switching windows; without a value there is no estimate (bench_blank)
            **({"model": "switching"} if got.get("value_text") else {}),
            "bench": {"kind": "bench", "why": got.get("why", "")}}
