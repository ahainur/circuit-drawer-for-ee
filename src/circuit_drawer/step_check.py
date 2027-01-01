"""Step-convergence check: run the same case again with half the maximum integration step.

A reading taken from a simulation is only as good as the solver's step.  A
peak current, a ripple or a short spike can move a long way when the step is
refined (the supercapacitor start-up peak went 1.19 → 1.55 → 1.78 A as the step
went 200 → 100 → 50 ns), and a coarse step can put it on the wrong side of a
limit.  So before a reading can support a pass, the same case is run again
with every maximum integration step and output interval halved (``max_step``,
``step`` and their fine-window twins) and the reading is compared:

1. converged: both runs give the same verdict and the reading moved by at most
   ``tolerance`` (default 2 %) of its size;
2. settled by margin, for a reading taken over the whole window only (a mean,
   an RMS value, a frequency, a THD, a power factor): both runs give the same
   verdict and the reading moved by more than the tolerance, but both readings
   are at least ``MARGIN_FACTOR`` times that change away from every limit.  The
   reading has not converged (``converged`` stays false) while its verdict
   cannot turn over: such a reading changes by a shrinking amount at every
   halving, and with each change up to 0.9 of the previous one all the further
   changes add up to less than 9 times the last one.  A line-voltage THD of
   0.13 % → 0.07 % against a 2 % limit is the case this is for: the frozen
   acceptance rule (4.2.b) asks for the same verdict only.
   A peak, a ripple or a point-by-point check is never settled this way: a spike
   narrower than the output interval is missed by both runs alike, so two
   readings that agree far below the limit say nothing about the next halving
   (0.80 → 0.83 → 1.40 A against 1.20 A at 1, 0.5 and 0.25 µs: the first two
   are 12 changes below the limit and the third is above it);
3. otherwise the item is "未收敛" (not converged) and cannot pass; refine the
   step further, or report both values.

The check is the oscilloscope-style "does it change if I look closer" test, not
a proof of accuracy: two runs that agree can still share a model error.

Tier 1 (docs/acceptance/README.md 第五节 2i, the default ``rule="engineering"``) replaces 1–3
with one test for every reading, peak or mean alike (:func:`agree`): the readings at the
different steps all lie on the same side of every limit and their spread is less than a tenth
of the distance from the worst of them to the nearest limit.  The reading's own size and a
fixed 2 % no longer matter; how far it is from the limit does.  ``rule="strict"`` (tier 2)
keeps 1–3 as written above.
"""
from __future__ import annotations

import math

from .layout import Layout

DEFAULT_TOLERANCE = 0.02
MARGIN_FACTOR = 10.0      # a verdict stands when its distance to the limit is this many times the half-step change
WINDOW_STATISTICS = ("mean", "rms", "frequency", "thd", "power_factor")   # taken over the whole window: rule 2 applies
ZERO_FRACTION = 0.05      # of a signal's largest magnitude: below this a mean or minimum counts as zero
MAX_TOLERANCE = 0.5
AGREE_FRACTION = 0.1      # 第五节 2i: the readings' spread is under this share of their distance to the limit
RULES = ("engineering", "strict")


def total_wait(timeout_s: float | None) -> float | None:
    """The total wait of a half-step recheck, every try of it together: twice what the circuit's table allows a
    run (transient.timeout_s), up to 24 hours; None when the table sets none."""
    return min(2 * timeout_s, 24 * 3600.0) if timeout_s else None


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def agree(values, minimum=None, maximum=None) -> dict | None:
    """Tier 1's one test of "is it accurate / is it steady" (README 第五节 2i).

    ``values``: the same reading taken at different steps or in different windows.  They agree when
    every one lies on the same side of each limit (all inside, or all beyond the same limit) and
    their spread (largest minus smallest) is less than a tenth of the distance from the reading
    nearest a limit to that limit.  A reading on a limit has no distance and never agrees.  None
    when there is no limit or fewer than two finite readings: the test has nothing to measure."""
    values = list(values)
    vals = [float(v) for v in values if _finite(v)]
    bounds = [float(x) for x in (minimum, maximum) if _finite(x)]
    if len(vals) < 2 or len(vals) != len(list(values)) or not bounds:
        return None
    same_side = all(len({v > x for v in vals}) == 1 and all(v != x for v in vals) for x in bounds)
    distance = min(abs(v - x) for v in vals for x in bounds)
    spread = max(vals) - min(vals)
    needed = AGREE_FRACTION * distance
    return {"agree": same_side and spread < needed, "same_side": same_side, "spread": spread,
            "distance": distance, "needed": needed, "values": vals,
            "rule": "README 第五节 2i：各次读数在界限同一侧，彼此差距小于离界限距离的十分之一"}


def agree_text(got: dict) -> str:
    vals = " / ".join(f"{v:.6g}" for v in got["values"])
    if not got["same_side"]:
        return f"各次读数 {vals} 不在界限同一侧"
    return (f"各次读数 {vals}，差距 {got['spread']:.4g}，离界限最近 {got['distance']:.4g}，"
            f"要求差距 < {got['needed']:.4g}（十分之一）")


def tolerance_of(value) -> float:
    if value is None or value is True:
        return DEFAULT_TOLERANCE
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= MAX_TOLERANCE:
        raise ValueError(f"步长收敛容差须在 (0, {MAX_TOLERANCE:g}] 内，如 0.02 表示 2%")
    return float(value)


def halved(layout: Layout, window=None, ran_max_step: float | None = None) -> tuple[Layout, dict]:
    """A copy of the circuit with every integration step and output interval halved; the limits follow.

    The output interval is halved too: a reading's peak comes from the recorded grid, and a
    spike narrower than the grid only shows when the grid is refined (the supercapacitor
    start-up peak read 1.19 A on a 200 ns grid and 1.55 A on a 100 ns grid with the same
    solver step).  When halving it would pass the row limit, only the measurement ``window``
    is recorded at the halved interval (a fine record window); without a window the interval
    stays and the record says so.

    ``ran_max_step`` (long_run.ran_max_step): the original run went through only with this smaller step
    after "timestep too small"; the rerun halves that, and the record says so.
    """
    from .long_run import MAX_ROWS, STREAM_CYCLE_ROWS, ran_with
    from .spice import number
    lay = Layout.from_dict(layout.to_dict())
    tr = lay.extra["simulation"]["transient"]
    before = {k: number(tr[k], f"transient.{k}") for k in ("step", "max_step", "fine_start", "fine_step",
                                                           "fine_max_step", "max_steps", "timeout_s") if k in tr}
    before = ran_with(before, ran_max_step)
    stop = number(tr["stop"], "transient.stop")
    fine = before.get("fine_start", 0.0)
    # Retry steps change the solver, while the original circuit sets the memory model.
    from .closed_loop import LATCH_TAU, LOGIC_STEPS, logic_step
    original = logic_step({key: number(tr[key], key) for key in ("logic_step", "max_step", "fine_max_step") if key in tr})
    if LOGIC_STEPS * original > LATCH_TAU:
        tr["logic_step"] = f"{original:.15g}"
    tr["max_step"] = f"{before['max_step'] / 2:.15g}"
    record = "halved"
    if STREAM_CYCLE_ROWS.get() or (fine or stop) / (before["step"] / 2) <= MAX_ROWS:
        tr["step"] = f"{before['step'] / 2:.15g}"
        if fine and not _on_grid(fine, before["step"] / 2):
            record = "kept"
    elif not fine and window and window[0] > 0:
        # record the measured window on the halved grid, from a start on the coarse grid
        start = math.floor(window[0] / before["step"] * (1 + 1e-12)) * before["step"]
        half = before["step"] / 2
        if 0 < start < stop and _on_grid(stop - start, half) and (stop - start) / half <= MAX_ROWS:
            tr.update(fine_start=f"{start:.15g}", fine_step=f"{half:.15g}", fine_max_step=f"{before['max_step'] / 2:.15g}")
            fine, before["fine_max_step"] = start, before["max_step"]
            record = "window"
        else:
            record = "kept"
    else:
        record = "kept"
    if before.get("fine_max_step") and record != "window":
        tr["fine_max_step"] = f"{before['fine_max_step'] / 2:.15g}"
        if ((STREAM_CYCLE_ROWS.get() or (stop - fine) / (before["fine_step"] / 2) <= MAX_ROWS)
                and _on_grid(stop - fine, before["fine_step"] / 2)):
            tr["fine_step"] = f"{before['fine_step'] / 2:.15g}"
        else:
            record = "kept"
    steps = (fine or stop) / (before["max_step"] / 2)
    if fine:
        steps += (stop - fine) / (number(tr["fine_max_step"], "fine_max_step"))
    if before.get("max_steps") or steps > 1_000_000:
        # twice the steps of the original run; a long check run is split into parts by itself
        tr["max_steps"] = f"{max(2 * before.get('max_steps', 0), math.ceil(steps * (1 + 1e-9))):.15g}"
    if before.get("timeout_s"):
        tr["timeout_s"] = f"{total_wait(before['timeout_s']):.15g}"
    info = {"max_step_s": [before["max_step"], before["max_step"] / 2],
            "record_step_s": [before["step"], number(tr["step"], "step")], "record": record}
    if record == "window":
        info["record_window_s"] = [fine, stop]
    if before.get("fine_max_step"):
        info["fine_max_step_s"] = [before["fine_max_step"], number(tr["fine_max_step"], "fine_max_step")]
    if ran_max_step:
        info["ran_max_step_s"] = ran_max_step       # the original run went through with this, not its table's step
    # where the halved run's output samples really are twice as dense; a reading outside it proves nothing
    info["refined_s"] = [0.0, stop] if record == "halved" else [fine, stop] if record == "window" else None
    if record == "kept":
        info["note"] = "输出记录间隔未能减半（行数上限），比窄于记录间隔的尖峰看不到；可用 fine_start 只细记关注的窗口"
    return lay, info


def refined(info: dict, window) -> bool:
    """True when the whole measured window was recorded at the halved interval in the check run."""
    region = info.get("refined_s")
    if not region or not window or len(window) != 2:
        return bool(region) and region[0] <= 0.0 and not window
    eps = 1e-9 * max(abs(region[1]), 1.0)
    return region[0] - eps <= window[0] and window[1] <= region[1] + eps


PERIOD_STEPS = 100        # frozen acceptance rule: the maximum step is at most 1/100 of the switching period


def advice(table) -> str:
    """What to do with a reading that did not converge: the maximum step to simulate with next.

    ``table``: the circuit (a Layout or its table) the reading came from, or None.  A step
    coarser than the frozen 1/100 of the fastest switching period is the usual cause; the
    sentence then names that step.  Otherwise the step is halved again.
    """
    from .spice import GATED, SpiceError, number
    if table is None:
        return "下一步：把最大积分步长 transient.max_step 和输出间隔 step 各减半后重新仿真，再读这一项"
    if isinstance(table, Layout):
        table = table.to_dict()
    sim = table.get("simulation") or {}
    tr, components = sim.get("transient") or {}, sim.get("components") or {}
    kinds = {e.get("id"): e.get("kind") for e in table.get("elements", []) if isinstance(e, dict)}
    try:
        steps = [number(tr[k], k) for k in ("max_step", "fine_max_step") if k in tr]
        rates = [number(cfg["frequency"], "frequency") for ref, cfg in components.items()
                 if kinds.get(ref) in GATED and isinstance(cfg, dict) and "frequency" in cfg]
    except (SpiceError, KeyError, TypeError, ValueError):
        steps, rates = [], []
    if not steps:
        return advice(None)
    from .closed_loop import output_model
    gates = [gate for gate in ((table.get("closed_loop") or {}).get("outputs") or {}).values() if isinstance(gate, dict)]
    if gates and all(output_model(gate) == "average" for gate in gates):
        rates = []      # an averaged model has no switching edges: the 1/100 rule is about them
    step, rate = min(steps), max(rates, default=0.0)
    how = ("用 set_simulation 改 transient.max_step。输出行数超过上限时用 fine_start 只细记读数窗口；有效值、THD、"
           "功率因数、频率这类整周期读数，输出间隔 step（fine_step）还可以取 max_step 的 2 倍或更大；峰值、最大偏差"
           "这类瞬时值读数，输出间隔不能比 max_step 稀。重新仿真后再读这一项")
    if rate > 0 and step > 1 / rate / PERIOD_STEPS * (1 + 1e-9):
        return (f"下一步：读数窗口内的最大积分步长是 {step:.4g} s，为最高开关频率 {rate:.6g} Hz 周期的 "
                f"1/{1 / rate / step:.3g}；冻结判定规则要求不超过 1/{PERIOD_STEPS}，即 {1 / rate / PERIOD_STEPS:.4g} s。"
                f"{how}；仍未收敛时继续减半")
    return (f"下一步：读数窗口内的最大积分步长是 {step:.4g} s，把它减半到 {step / 2:.4g} s。{how}；"
            "读数仍随步长变化时继续减半")


NOT_REFINED = "步长减半复核时测量窗内的输出采样没有加密（行数上限），比原记录间隔窄的尖峰两次都看不到，读数一致也不算收敛，不能判定"


def _on_grid(value: float, unit: float) -> bool:
    return abs(value / unit - round(value / unit)) <= 1e-6


def compare(a, b, tolerance: float, scale: float = 0.0) -> dict:
    """How far one reading moved; ``scale`` is the size below which a reading counts as zero."""
    if a is None or b is None or not all(map(math.isfinite, (a, b))):
        return {"value": a, "value_half_step": b, "change": None, "relative_change": None, "converged": False}
    change = abs(b - a)
    size = max(abs(a), abs(b), scale)
    relative = change / size if size > 0 else 0.0
    return {"value": a, "value_half_step": b, "change": change, "relative_change": relative,
            "converged": relative <= tolerance}


def metrics(first: list[dict], second: list[dict], tolerance: float) -> dict:
    """Window metrics (min, max, mean, rms, peak_to_peak ...) of the two runs, metric by metric."""
    other = {(m["signal"], m["name"]): m["value"] for m in second}
    peaks = {}
    for m in first:
        if m["name"] in ("min", "max") and isinstance(m["value"], (int, float)):
            peaks[m["signal"]] = max(peaks.get(m["signal"], 0.0), abs(m["value"]))
    rows = []
    for m in first:
        if not isinstance(m["value"], (int, float)) or isinstance(m["value"], bool):
            continue
        row = compare(m["value"], other.get((m["signal"], m["name"])), tolerance,
                      ZERO_FRACTION * peaks.get(m["signal"], 0.0))
        rows.append({"signal": m["signal"], "name": m["name"], "unit": m.get("unit"), **row})
    moved = [r for r in rows if not r["converged"]]
    return {"tolerance": tolerance, "converged": not moved, "metrics": rows,
            "not_converged": [f"{r['signal']} {r['name']}" for r in moved]}


def _room(a: float, b: float, limits) -> float | None:
    """The smallest distance of either reading to a limit; None without a limit."""
    bounds = [x for x in limits or () if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)]
    return min(abs(v - x) for v in (a, b) for x in bounds) if bounds else None


def verdict(first: dict, second: dict, tolerance: float, scale: float = 0.0, limits=None, statistic=None,
            rule: str = "engineering", *, suggest_halving: bool = True) -> dict:
    """One graded row at the original and the halved step -> the status the row may keep.

    ``limits``: [lower, upper] the readings were judged against, in the unit of the value (either
    may be None); ``statistic``: how the reading was taken.  For a reading over the whole window
    (WINDOW_STATISTICS) a verdict both runs share stands when the readings are far enough from the
    limits (rule 2 of the module text); any other reading keeps its verdict only when it converged.
    A caller with a more specific remedy can omit the generic retry sentence without altering the verdict.
    """
    status, half = first["status"], second.get("status")
    a, b = first.get("value"), second.get("value")
    numeric = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (a, b))
    moved = compare(a, b, tolerance, scale) if numeric else {"converged": a == b, "value": a, "value_half_step": b}
    record = {"status_half_step": half, "value_half_step": b, "tolerance": tolerance,
              "relative_change": moved.get("relative_change"), "converged": bool(moved["converged"]) and status == half}
    lo, hi = (list(limits) + [None, None])[:2] if limits else (None, None)
    got = agree([a, b], lo, hi) if rule == "engineering" and numeric and status in ("pass", "fail") else None
    if got is not None:
        # tier 1 (第五节 2i): one test, whatever the statistic; the 2 % tolerance is not used
        record.update(rule="engineering", agreement=got)
        if status == half and got["agree"]:
            record.update(settled_by_margin=not record["converged"], margin=got["distance"],
                          margin_ratio=(got["distance"] / got["spread"]) if got["spread"] else None,
                          margin_note=f"步长减半复核（一档统一判法）：{agree_text(got)}，按余量保留结论")
            return {"status": status, "step_check": record}
        record["converged"] = False
        reasons = list(second.get("missing") or ([second["note"]] if second.get("note") else [])) if half == "open" else []
        why = "。减半记录上这项读数未判定的原因：" + "；".join(reasons) if reasons else ""
        if half == "open" and got["agree"]:
            # the reading held; the halved record lacks something else, and a smaller step will not supply it
            record["half_step_open"] = reasons
            record["note"] = (f"步长减半复核：{agree_text(got)}，读数没有随步长变化（满足一档统一判法）；"
                              "但减半步长的记录上这项读数自己未判定，不能判定" + why)
        else:
            retry = "。再减半一次，用新的两次读数再按同一条判" if suggest_halving else ""
            record["note"] = (f"步长减半复核（一档统一判法，第五节 2i）：{agree_text(got)}，"
                              f"结论 {_STATUS.get(status, status)} → {_STATUS.get(half, half)}；不满足，不能判定{retry}{why}")
        return {"status": "open", "step_check": record}
    if status in ("pass", "fail") and status == half and not record["converged"] and numeric and moved.get("change"):
        room = _room(a, b, limits) if statistic in WINDOW_STATISTICS else None
        if room is not None and room >= MARGIN_FACTOR * moved["change"]:
            record.update(settled_by_margin=True, margin=room, margin_ratio=room / moved["change"],
                          margin_note=(f"步长减半复核：读数 {_fmt(a)} → {_fmt(b)}，变化超过容差 {tolerance * 100:.3g}%，"
                                       f"读数本身未收敛；两次结论相同，读数离限值最近处还有 {_fmt(room)}，"
                                       f"是这次变化量的 {room / moved['change']:.3g} 倍（不少于 {MARGIN_FACTOR:g} 倍），"
                                       "步长再减小结论也不会翻转，按余量保留结论"))
            return {"status": status, "step_check": record}
    if status in ("pass", "fail") and not record["converged"]:
        # a small ratio (THD, regulation) is weighed against its limit, not against itself
        against = "变化量为限值的" if numeric and scale > max(abs(a), abs(b)) else "变化"
        change = (f"{against} {moved['relative_change'] * 100:.3g}%，容差 {tolerance * 100:.3g}%"
                  if moved.get("relative_change") is not None else "结论或读数不一致")
        # why the halved record's own reading is undecided: without it the caller halves the step again in vain
        reasons = list(second.get("missing") or ([second["note"]] if second.get("note") else [])) if half == "open" else []
        why = "。减半记录上这项读数未判定的原因：" + "；".join(reasons) if reasons else ""
        if half == "open" and moved["converged"]:
            # the reading did not move: the halved record lacks something else, and a smaller step will not supply it
            record["half_step_open"] = reasons
            record["note"] = (f"步长减半复核：读数 {_fmt(a)} → {_fmt(b)}（{change}），读数没有随步长变化；"
                              "但减半步长的记录上这项读数自己未判定，两次结论不一致，不能判定" + why)
            return {"status": "open", "step_check": record}
        record["note"] = (f"步长减半复核：读数 {_fmt(a)} → {_fmt(b)}（{change}；"
                          f"结论 {_STATUS.get(status, status)} → {_STATUS.get(half, half)}），未收敛，不能判定" + why)
        return {"status": "open", "step_check": record}
    return {"status": status, "step_check": record}


_STATUS = {"pass": "合格", "fail": "不合格", "open": "未判定"}


def _fmt(x) -> str:
    return f"{x:.6g}" if isinstance(x, (int, float)) and not isinstance(x, bool) else str(x)
