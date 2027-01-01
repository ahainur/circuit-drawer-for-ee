"""What a simulation is told before it starts, in one go: times that do not fit, probe names that do not exist,
a record that ends before a recovery can be read, and how many points and minutes the run takes.

A run used to end first and then refuse a misspelt channel, and wrong times came back one per call.
Nothing here changes how a reading is timed or judged (spec_run._measure); it says beforehand what that needs."""
from __future__ import annotations

import math
from copy import deepcopy

from . import spec_evidence, spice
from .power_quality import check_spec as power_quality_settings

HEAD = "提交前检查没过，没有启动仿真："
NAMES_PQ = ("voltage", "current")
ROUND_UP_DIGITS = 3         # a proposed duration is rounded up to this many digits


def _lines(problems: list[str]) -> str:
    return "\n".join(f"{n}. {text}" for n, text in enumerate(problems, 1))


def window_problem(window, stop: float) -> str | None:
    """Why this sampling window cannot be read from a record of 0..stop."""
    if window is None:
        return None
    if (not isinstance(window, list) or len(window) != 2
            or any(type(t) not in (int, float) or not math.isfinite(t) for t in window) or window[0] >= window[1]):
        return "取样区间 window 写成 [起点, 终点]（秒），起点小于终点"
    slip = max(1e-15, stop * 1e-9)          # as the reader has it (agent_results.waveform_result): 0 written as stop - span
    if window[1] > stop + slip:
        return (f"取样区间终点 {window[1]:g} s 超过仿真结束时间 {stop:g} s：先把 window 改到结束时间以内，"
                "或用 set_simulation 加长 stop，再仿真")
    if window[0] < -slip:
        return f"取样区间起点 {window[0]:g} s 早于仿真开始时刻 0"
    return None


def name_problems(columns: list[str], signals=None, power_quality=None) -> list[str]:
    """Channels asked for that the record of ``columns`` (without the time column) will not have."""
    from .waveforms import channel_of
    asked = []
    if signals is not None:
        if not isinstance(signals, list) or not signals or any(not isinstance(s, str) for s in signals):
            return ["signals 写成测点名的列表，例如 " + str([columns[0]] if columns else [])]
        asked += signals
    if isinstance(power_quality, dict):
        asked += [power_quality[key] for key in NAMES_PQ if isinstance(power_quality.get(key), str)]
    unknown = [name for name in dict.fromkeys(asked) if channel_of(name, columns) is None]
    return [f"波形通道 {'、'.join(unknown)} 无法唯一对应；实际通道为 {', '.join(columns)}"] if unknown else []


def _probe_columns(layout, signals, power_quality) -> list[str]:
    """The probes' own names while no deck says their units; a name asked for with a unit suffix counts as its probe."""
    from .waveforms import column_defaults
    probes = (layout.extra.get("simulation") or {}).get("probes")
    names = [p["name"] for p in probes if isinstance(p, dict) and isinstance(p.get("name"), str)] if isinstance(probes, list) else []
    asked = [*(signals if isinstance(signals, list) else ()), *(power_quality.values() if isinstance(power_quality, dict) else ())]
    with_unit = {a: column_defaults(a)["label"] for a in asked if isinstance(a, str) and a not in names}
    return [next((a for a, label in with_unit.items() if label == name), name) for name in names]


def deck_for(layout, profile, base_dir=None, *, window=None, signals=None, power_quality=None):
    """The deck of one run, or one SpiceError with everything that keeps the run from giving what was asked.

    Times that do not fit are put right in a copy, so that the checks behind them are made in the same call."""
    transient = (layout.extra.get("simulation") or {}).get("transient")
    problems, repaired = [], layout
    try:
        times, problems, fit = spice.transient_problems(transient)
    except (spice.SpiceError, TypeError):
        times, fit = None, {}               # a value that is no number: make_deck names the field
    if problems and fit is not None:
        repaired = deepcopy(layout)
        repaired.extra["simulation"]["transient"].update({key: f"{value:.12g}" for key, value in fit.items()})
    deck = None
    if not problems or fit is not None:
        try:
            deck = spice.make_deck(repaired, profile, base_dir)
        except spice.SpiceError as exc:
            problems.append(str(exc))
    if deck is not None or times is not None:
        stop = deck.stop if deck is not None and not problems else times["stop"] if times else deck.stop
        if text := window_problem(window, stop):
            problems.append(text)
    if power_quality is not None:
        try:
            power_quality_settings(power_quality)
        except ValueError as exc:
            problems.append(str(exc))
    problems += name_problems(deck.columns[1:] if deck is not None else _probe_columns(layout, signals, power_quality),
                              signals, power_quality)
    if not problems:
        return deck
    if deck is not None and len(problems) > 1 and repaired is not layout:
        problems.append(f"按上面能用的时间设置，{size_text(deck)}")
    raise spice.SpiceError(problems[0] if len(problems) == 1 else f"{HEAD}\n{_lines(problems)}")


def size_text(deck) -> str:
    """Steps and record points of a run, the fine record window told apart."""
    from . import run_budget
    ranges = run_budget._ranges(deck)
    steps = sum((b - a) / h for a, b, _, h in ranges if h > 0)
    by_step: dict[float, list[float]] = {}
    for a, b, step, _ in ranges:
        span = by_step.setdefault(step, [a, b])
        span[1] = b
    records = [f"{a:g}～{b:g} s 每 {step:g} s 一点，共 {(b - a) / step:,.0f} 点" for step, (a, b) in by_step.items() if step > 0]
    return f"积分约 {steps:,.0f} 步，记录 {'；'.join(records)}"


def forecast(deck, *, rechecked: bool = False) -> dict:
    """{steps, points, estimate_min, text}: what the run takes, told when it is handed in.  No solver starts."""
    from . import run_budget, run_cost
    size = run_budget.estimate(deck)
    told = run_cost.wait(deck, recheck=2.0 if rechecked else 0.0)
    return {"steps": size["steps"], "points": size["rows"], "estimate_min": told["estimate_min"],
            "estimate_from": told["estimate_from"],
            "text": f"{size_text(deck)}；预计 {run_cost._about(told['estimate_min'])}"
                    f"{'（含步长减半复核）' if rechecked else ''}。依据：{run_cost.BASIS[told['estimate_from']]}"}


# ------------------------------------------------- recovery times of a batch

def _halfway(ctx: dict, te: float, ev: dict) -> tuple[float, float]:
    """(when what the event changes passes halfway, how long its ramp is), from the table the source, the load or the
    bench's own contact runs on: where the measured record sees the event (spec_run._observed_events)."""
    from .spec_run import EDGE, _table
    kind = ev["kind"]
    if kind in ("input_on", "input_off"):
        table, before, after = ctx.get("input_contact"), float(kind == "input_off"), float(kind == "input_on")
    else:
        table = ctx["vin"] if kind == "input_voltage" else ctx["load"][1] if ctx["load"][0] == "I" else None
        before, after = _table(table, te) if table else 0.0, ev["input_voltage" if kind == "input_voltage" else "output_current"]
    half = (before + after) / 2
    for (a, x), (b, y) in zip(table or (), (table or ())[1:]):
        if b > te and b > a and x != y and min(x, y) <= half <= max(x, y):
            return max(te, a + (half - x) / (y - x) * (b - a)), b - a
    return te + EDGE / 2, EDGE              # a drawn input switch takes the same edge as the contact


def _first_row(t: float, ramp: float, tr: dict) -> tuple[float, float]:
    """(the first instant of the record at or after ``t``, the one it can be instead).

    The reading starts at the recorded sample that has passed halfway, not at the crossing between two samples.  When
    the crossing falls on a sample, the last digits of the solver decide whether that one or the next has passed it."""
    fine = tr.get("fine_start") or 0.0
    origin, step = (fine, tr["fine_step"]) if fine and t > fine else (0.0, tr["step"])
    n, near = (t - origin) / step, 1e-3 + 1e-6 * ramp / step
    first = origin + math.ceil(n - near) * step
    return first, first + step if abs(n - round(n)) <= near else first


def _last_row(tr: dict, stop: float) -> float:
    fine = tr.get("fine_start") or 0.0
    origin, step = (fine, tr["fine_step"]) if fine else (0.0, tr["step"])
    return origin + math.floor((stop - origin) / step + 1e-6) * step


def recovery_gaps(case, ctx: dict, inds: dict, spec: dict) -> list[dict]:
    """Recovery times of a case whose record ends too early for a conclusion, each with the duration that is enough.

    The reading (spec_run._measure) counts from the first sample where the measured event has passed halfway.  With a
    stated ``hold`` the record has to reach that instant plus the hold; without one, the limit and half of it again
    (the dwell).  Where one sample more or less decides and the last digits decide on that sample, it says so."""
    found, k, stop = [], ctx.get("k", 1), ctx["stop"]
    tr, eps = ctx["recorded_transient"], spec_evidence.clock_tol(stop)
    grid, end = max(tr["step"], tr.get("fine_step", 0)), _last_row(tr, stop)
    for iid in case.indicators:
        ind = inds[iid]
        if ind["quantity"] != "recovery_time" or ind.get("max") is None:
            continue
        req = spec_evidence.rule(spec, ind)
        if spec_evidence.event_cycle(req):
            continue                                            # spec_evidence.cycle_schedule_issue looks at these
        kind = ind.get("after") or next((ev["kind"] for _, ev in ctx["events"]), None)
        hold, last = ind.get("hold"), None
        for n, (te, ev) in enumerate(ctx["events"]):
            if ev["kind"] != kind:
                continue
            following = next((t for t, _ in ctx["events"][n + 1:] if t > te), None)
            last = (te, ev, following)
        if last is None or last[2] is not None:
            continue                                            # the next event ends the observation, not the record
        scheduled, ev, _ = last
        # a plain reading counts from the scheduled instant
        begun, latest = _first_row(*_halfway(ctx, scheduled, ev), tr) if req is not None else (scheduled, scheduled)
        # as _measure: without a hold a rule wants the limit and its dwell on the record, a plain reading the limit
        dwell = ind["max"] / 2 if req is not None else 0.0
        span = hold or ind["max"] + dwell
        if end >= latest + span - eps:
            continue
        doubtful = end >= begun + span - eps                    # one sample decides, and it can go either way
        begun, needed = latest, latest + span
        enough = _round_up((needed + grid) * k)
        what = (f"规定观察 {_ms(hold)}" if hold else f"限值 {_ms(ind['max'])}"
                + (f" 加保持 {_ms(dwell)}" if dwell else ""))
        if k != 1:
            what += f"（储能加速 {k:g} 倍，按工况时间再乘这个倍数）"
        late = f"（越过斜坡中点的第一个记录点，比事件时刻晚 {_ms((begun - scheduled) * k)}）" if begun > scheduled else ""
        outcome = ("可能不足：斜坡中点正好落在记录点上，差一个采样就读不出结论" if doubtful else
                   "读不出结论" if hold else "恢复得晚就读不出结论")
        found.append({"case": case.id, "indicator": iid, "duration_s": stop * k, "needed_s": needed * k,
                      "enough_s": enough, "certain": bool(hold) and not doubtful,
                      "text": f"{case.id} 的 {iid}：恢复时间从 {_ms(begun * k)} 起算{late}，{what}，记录要到 {_ms(needed * k)}，"
                              f"现在只到 {_ms(end * k)}，{outcome}；"
                              f"把 duration 加长到 {_ms(enough)}"})
    return found


def _ms(seconds: float) -> str:
    return f"{seconds * 1e3:.6g} ms"


def _round_up(value: float) -> float:
    unit = 10.0 ** (math.floor(math.log10(value)) - ROUND_UP_DIGITS + 1)
    return float(f"{math.ceil(value / unit - 1e-9) * unit:.12g}")


def short_records(layout, spec: dict, bench=None, only=None, *, profile="ieee-double", base_dir=None, two_stage=True,
                  averaged_max_step=None) -> list[dict]:
    """recovery_gaps of every selected case, on the record the batch will make of it: a switching case can be recorded
    more finely than its step says, a two-stage one more coarsely (spec_run.prepare_case).  A table with mistakes, a
    bench or a case that cannot be laid out is left to the batch to report."""
    from . import design_spec, spec_run
    if design_spec.check(spec):
        return []
    try:
        layout, bench = spec_run.measured_load(layout, spec_run.bench_of(layout, bench))
    except ValueError:
        return []
    inds = {i["id"]: i for i in spec["indicators"]}
    found = []
    for case in design_spec.cases(spec):
        if only and case.id not in only or not any(inds[i]["quantity"] == "recovery_time" for i in case.indicators):
            continue
        try:
            lay, ctx = spec_run.apply_case(layout, bench, case.values, spec, check_rows=False)
        except (spice.SpiceError, spec_run.SpecRunError):
            continue
        try:
            _, staged, marks, _ = spec_run.prepare_case(lay, ctx, case, inds, profile, base_dir, two_stage=two_stage,
                                                        averaged_step=(averaged_max_step or {}).get(case.id))
            if marks is not None:
                ctx = staged["ctx"]
        except (ValueError, OSError):
            pass                            # why it cannot run is the batch's to say
        found += recovery_gaps(case, ctx, inds, spec)
    return found


def short_note(gaps: list[dict]) -> str:
    return "记录时长不够读恢复时间：" + "；".join(g["text"] for g in gaps)
