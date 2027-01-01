"""Compare source requirements with the planned stimulus and the actual recorded samples."""
from bisect import bisect_left, bisect_right
from heapq import merge
from itertools import groupby
import math


METRIC_FIELDS = ("quantity", "min", "max", "target", "tolerance", "level", "after", "recovery", "source")
FIELDS = {"text", "scope", "start", "end", "entry", "while", "cycle", "average", "statistic", "model", *METRIC_FIELDS}
STATISTICS = ("samples", "mean", "rms", "peak")
INTERVAL_FIELDS = {"start", "end", "entry", "while", "statistic", "model"}


def rule(spec, ind):
    """One measurement definition per indicator. Read older separate definitions as saved."""
    original = spec.get("requirements", {}).get(ind.get("id"))
    if isinstance(original, dict) and original.keys() - {"text"}:
        return original
    text = original.get("text") if isinstance(original, dict) else original
    cycle = spec.get("conditions", {}).get(ind.get("condition"), {}).get("cycle")
    quantity = ind["quantity"]
    timed_or_current = quantity in ("holdup_time", "recovery_time", "input_current", "storage_current")
    if not (INTERVAL_FIELDS.intersection(ind) or ind.get("window") == "full" or cycle
            or timed_or_current and ind.get("condition") in spec.get("conditions", {})):
        return None
    row = {k: v for k, v in ind.items() if k in FIELDS}
    row["text"] = text or ind.get("text") or ""
    window = ind.get("window")
    row["scope"] = ("full" if window == "full" or window is None and quantity in ("storage_current", "input_current")
                    else "native")
    if quantity == "storage_current" or quantity == "input_current" and spec.get("input", {}).get("kind") != "ac":
        row.setdefault("average", 0)
    if cycle:
        row["cycle"] = cycle
    return row


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _signal(rule, keys):
    return (isinstance(rule, dict) and set(rule) <= keys | {"signal"}
            and isinstance(rule.get("signal"), str) and bool(rule["signal"].strip()))


def valid_cycle(cy):
    if not (_signal(cy, {"phases", "count", "tolerance", "time_tolerance", "event"})
            and type(cy.get("count")) is int and cy["count"] > 0
            and cy.get("event") in (None, "load", "input_voltage")
            and all(number(cy.get(k, 0)) and cy.get(k, 0) >= 0 for k in ("tolerance", "time_tolerance"))
            and isinstance(cy.get("phases"), list) and len(cy["phases"]) >= 2):
        return False
    phases = cy["phases"]
    if not all(isinstance(p, dict) and set(p) == {"value", "duration"} and number(p["value"])
               and number(p["duration"]) and p["duration"] > cy.get("time_tolerance", 0) for p in phases):
        return False
    values = sorted(set(p["value"] for p in phases))
    return (all(a["value"] != b["value"] for a, b in zip(phases, phases[1:] + phases[:1]))
            and all(b - a > 2 * cy.get("tolerance", 0) for a, b in zip(values, values[1:])))


def check(requirements, indicators):
    if not isinstance(requirements, dict):
        return ["requirements 应为指标 id 到原题验收条件的对象"]
    issues = []
    for iid, req in requirements.items():
        field = f"requirements.{iid}"
        if isinstance(req, str) and req.strip():
            continue
        if not isinstance(req, dict) or not isinstance(req.get("text"), str) or not req["text"].strip():
            issues.append(f"{field}.text 需要原题原句")
            continue
        if unknown := set(req) - FIELDS:
            issues.append(f"{field} 未知字段 {sorted(unknown)}")
        if req.get("scope", "native") not in ("native", "full"):
            issues.append(f"{field}.scope 应为 full 或 native")
        for key in ("start", "end"):
            if key in req:
                a = req[key]
                if not (_signal(a, {"edge", "level"}) and a.get("edge") in ("rising", "falling")
                        and number(a.get("level"))):
                    issues.append(f"{field}.{key} 需要 signal、edge（rising / falling）和数值 level")
        if "entry" in req:
            a = req["entry"]
            if not (_signal(a, {"value", "tolerance"}) and number(a.get("value"))
                    and number(a.get("tolerance", 0)) and a.get("tolerance", 0) >= 0):
                issues.append(f"{field}.entry 需要 signal、value 和非负 tolerance")
        if "while" in req:
            a = req["while"]
            if not (_signal(a, {"min", "max"}) and any(k in a for k in ("min", "max"))
                    and all(number(a[k]) for k in ("min", "max") if k in a)
                    and a.get("min", -math.inf) <= a.get("max", math.inf)):
                issues.append(f"{field}.while 需要 signal 和有效的 min 或 max")
        if "cycle" in req and not valid_cycle(req["cycle"]):
            issues.append(f"{field}.cycle 需要可区分的电平 phases（value、duration）、正整数 count 和非负容差")
        q = indicators.get(iid, {}).get("quantity")
        if req.get("statistic", "samples") not in STATISTICS or ("statistic" in req and q not in (
                None, "output_voltage", "output_current")):
            issues.append(f"{field}.statistic 仅用于输出电压或电流，取 {STATISTICS}")
        if "average" in req and (not number(req["average"]) or req["average"] < 0 or q not in (
                None, "storage_current", "input_current")):
            issues.append(f"{field}.average 应为电流上限的非负平均时长，零表示瞬时")
        if req.get("model", "simulation") not in ("simulation", "switching", "hardware"):
            issues.append(f"{field}.model 应为 simulation、switching 或 hardware")
        for key in ("target", "tolerance", "min", "max", "level", "recovery"):
            if key in req and not number(req[key]):
                issues.append(f"{field}.{key} 应为有限数值")
    return issues


def full(req):
    return req.get("scope") == "full" or any(k in req for k in ("start", "end", "entry", "while"))


def planned_reading_window(req, ctx, native_start):
    """Bounds in simulation seconds when they are known before recording any signals."""
    if any(key in req for key in ("start", "end", "entry", "while")):
        return None
    if event_cycle(req):
        return cycle_window(ctx, req["cycle"])
    return [0. if full(req) else native_start, ctx["stop"]]


def event_cycle(req):
    """An explicit signal-bounded interval takes precedence over the default cycle window."""
    return bool(req and (req.get("cycle") or {}).get("event") and
                not any(k in req for k in ("start", "end", "entry", "while")))


def trace_window(spec, indicator):
    """A whole or event-bounded trace must be captured to measure this window."""
    req = rule(spec, indicator) or {}
    return indicator.get("window") == "all" or full(req) or bool(req.get("cycle"))


def metric_issues(req, ind):
    from .design_spec import QUANTITIES
    quantity = QUANTITIES[ind["quantity"]]
    fields = ["quantity", *quantity.extra]
    if quantity.judge == "range":
        if not ("min" in req or "max" in req):
            fields.append("min/max")
    else:
        fields.extend(("target", "tolerance") if quantity.judge == "band" else (quantity.judge,))
    missing = [k for k in fields if k not in req]
    issues = ["原题尚未声明 " + "、".join(missing)] if missing else []
    planned = dict(ind)
    if ind["quantity"] == "efficiency":
        planned.setdefault("source", "input")
    if ind["quantity"] == "holdup_time":
        planned.setdefault("after", "input_off")
        planned.setdefault("recovery", 0)
    issues.extend(f"{k} 原题 {req[k]}，指标表 {planned.get(k)}" for k in METRIC_FIELDS
                  if k in req and planned.get(k) != req[k])
    if quantity.judge == "range":
        issues.extend(f"指标表另有限值 {k}={ind[k]}，请与原题核对" for k in ("min", "max") if k in ind and k not in req)
    return issues


def measurement(ind, req):
    if not req:
        return ind
    effective = dict(ind)
    if "average" in req:
        effective["average"] = req["average"]
    return effective


def cycles(runs, rule):
    """Count consecutive complete phase sequences; the last measured plateau may continue."""
    return _bounded_cycles(((v, d, d) for v, d in runs), rule)


def _bounded_cycles(runs, rule, *, roundoff=0.):
    phases = rule["phases"]
    eps = rule.get("time_tolerance", 0) + roundoff
    best = 0
    active = {}
    for value, shortest, longest in runs:
        following = {}
        for matched in (0, *active.values()):
            phase = phases[matched % len(phases)]
            if value == phase["value"] and shortest + eps >= phase["duration"]:
                length = matched + 1
                best = max(best, length // len(phases))
                if longest <= phase["duration"] + eps:
                    pos = length % len(phases)
                    following[pos] = max(length, following.get(pos, 0))
        active = following
    return best


def planned_cycles(cond, rule):
    event = rule.get("event")
    if not event or "duration" not in cond:
        return None
    key = "output_current" if event == "load" else "input_voltage"
    points = [(0., cond.get(key))]
    for ev in cond.get("events", []):
        if ev["kind"] == event and ev[key] != points[-1][1]:
            points.append((ev["at"], ev[key]))
    ends = [t for t, _ in points[1:]] + [cond["duration"]]
    return cycles(((v, end - t) for (t, v), end in zip(points, ends)), rule)


def cycle_curve(ctx, rule):
    event = rule.get("event")
    load = ctx.get("load")
    if event == "load" and load and load[0] == "I":
        return load[1]
    if event == "input_voltage":
        return ctx.get("vin")
    return None


def cycle_window(ctx, rule):
    """The requested consecutive cycles on the emitted source PWL, in simulation seconds.

    Start at the beginning of the first transition, not when that transition finishes.
    Extra preparation before it and time after the final phase are outside the reading.
    Observed levels and durations are checked separately on the recorded channel.
    """
    curve = cycle_curve(ctx, rule)
    if not curve:
        return None
    phases = rule["phases"]
    needed = len(phases) * rule["count"]
    levels = [(curve[0][0], curve[0][1])]
    for i, ((start, old), (_, new)) in enumerate(zip(curve, curve[1:])):
        if old != new:
            # steps_table ends a completed ramp at a + (b - a) and starts the next at b.
            # If that exact operation explains the discrepancy, the plateau is not a new edge.
            if i and i % 2 == 0:
                a = curve[i - 1][1]
                if a + (new - a) == old:
                    continue
            levels.append((start, new))
    scale = ctx["k"]
    eps = rule.get("time_tolerance", 0) / scale + clock_tol(ctx["stop"])
    # The initial level is not an event. It cannot stand in for an observed first edge.
    for first in range(1, len(levels) - needed + 1):
        for j in range(needed):
            pos = first + j
            phase = phases[j % len(phases)]
            start, level = levels[pos]
            end = levels[pos + 1][0] if pos + 1 < len(levels) else ctx["stop"]
            duration = phase["duration"] / scale
            if (abs(level - phase["value"]) > rule.get("tolerance", 0) or end - start < duration - eps
                    or j < needed - 1 and end - start > duration + eps):
                break
        else:
            return [levels[first][0], min(end, start + duration)]
    return None


def cycle_schedule_issue(ctx, req):
    """Check the emitted source before solving. Explicit signal bounds still need the measured trace."""
    if not event_cycle(req):
        return None
    rule = req["cycle"]
    curve = cycle_curve(ctx, rule) or []
    event = rule["event"]
    unit = "A" if event == "load" else "V"
    problems = []
    # steps_table emits the initial level, then a start and an end point for each ramp.
    # A repeat of the initial value is invisible to cycle_window, even if later cycles suffice.
    if len(curve) >= 3 and curve[1][1] == curve[2][1]:
        problems.append(f"{event} 在 {curve[1][0] * ctx['k']:.12g} s 的首次切换前后均为 "
                        f"{curve[1][1]:.12g} {unit}，是空操作，没有真实边沿")
    if cycle_window(ctx, rule) is None:
        # Count with the very same time/level tolerances, including the final plateau. The number
        # of possible starts is bounded by the emitted waveform, even for huge requested counts.
        lo, hi = 0, min(rule["count"] - 1, len(curve) // len(rule["phases"]))
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if cycle_window(ctx, {**rule, "count": mid}) is None:
                hi = mid - 1
            else:
                lo = mid
        problems.append(f"{event} 实际激励没有要求的连续周期（完整周期 {lo}/{rule['count']}）")
    if problems:
        return "，".join(problems) + "。请核对初始电平、切换顺序、各段时长和工况结束时间"
    return None


def split_at(wave, points):
    """Keep the endpoints on an indicator's private wave, including off-grid boundaries."""
    for point in points:
        t = wave.t
        i = bisect_left(t, point)
        if 0 < i < len(t) and t[i] != point:
            wave.insert_interpolated(i, (point - t[i-1]) / (t[i] - t[i-1]))


def observed_cycle_window(wave, signal, ctx, cycle, planned):
    """Find the first commanded phase's onset on the specified measured channel.

    Use the last sample on the old plateau before the measured midpoint. A
    later response shifts both bounds. An unobserved onset supplies no window.
    """
    a, b = planned
    curve = cycle_curve(ctx, cycle)
    before = next((old for (t, old), (_, new) in zip(curve, curve[1:]) if t == a and old != new), None)
    if before is None or signal is None:
        return None
    target = cycle["phases"][0]["value"]
    t = wave.t
    first = max(1, bisect_left(t, a))
    last = bisect_left(t, a + cycle["phases"][0]["duration"] / ctx["k"]) - 1
    hit = crossing(signal, first, last, {"level": (before + target) / 2,
                                        "edge": "rising" if target > before else "falling"})
    if hit is None:
        return None
    onset = edge_onset(t, signal, first, hit, a, before, cycle.get("tolerance", 0))
    if onset is None:
        return None
    return [onset, onset + (b - a)]


def edge_onset(t, signal, first, hit, command, before, tolerance):
    """The last observed old level before the edge, bounded by its causal command."""
    for i in range(hit - 1, first - 2, -1):
        if abs(signal[i] - before) <= tolerance:
            return max(command, t[i])
    return None


def differences(req, ind, cond):
    notes = metric_issues(req, ind)
    if full(req) and ind["quantity"] in ("output_voltage", "output_current", "output_ripple", "input_current",
                                         "storage_current", "efficiency"):
        if (cond.get("settle") != 0 or ind.get("window") == "end" or
                ind["quantity"] in ("output_voltage", "output_current", "output_ripple") and "window" not in ind):
            notes.append("原题按整个适用区间取样，指标表默认窗口会截取末段或略过启动")
    if "average" in req and req["average"] != ind.get("average", 0):
        notes.append(f"原题平均时长 {req['average']:g} s，指标表 {ind.get('average', 0):g} s")
    if cy := req.get("cycle"):
        planned = planned_cycles(cond, cy)
        if planned is not None and planned < cy["count"]:
            notes.append(f"工况只安排了 {planned} 个完整周期，原题要求 {cy['count']} 个")
    return notes


def crossing(y, lo, hi, rule):
    level = rule["level"]
    rising = rule["edge"] == "rising"
    return next((i for i in range(max(lo, 1), hi + 1)
                 if (y[i-1] < level <= y[i] if rising else y[i-1] > level >= y[i])), None)


def _cycle_counts_and_resolution(t, y, lo, hi, rule, scale):
    """Complete phase sequences on the recorded samples ``lo``..``hi``.

    A plateau lasts from the last sample of what came before it to its own last sample: the
    record interval in which the level changed belongs to the level it changed to, so every
    plateau is read between corresponding points of its two edges and a plateau of 2 s on a
    0.2 ms record reads 2 s.  Read from its own first sample instead, every plateau lost one
    record interval (12-07 supercap trial run: 2 s read as 1.9998 s with time_tolerance 20 µs,
    0/10 cycles).  An out-of-band stretch no longer than time_tolerance is a transition and goes
    to the plateau after it; a longer one stays a run of its own.  The first plateau starts at
    ``t[lo]``, the window's own first point, also after a transition at the window start: time
    before the window never counts (cross-review of #435: a 1 s window borrowed the record
    interval before it and read high 1 s + low 1 s as one complete cycle).  Window starts are
    placed on the edge itself (an inserted crossing point, or the cycle onset's last old-level
    sample), so the first plateau keeps its full length."""
    levels = list(dict.fromkeys(p["value"] for p in rule["phases"]))
    tol = rule.get("tolerance", 0)
    eps = rule.get("time_tolerance", 0)
    def level(i):
        return next((v for v in levels if abs(y[i] - v) <= tol), None)
    previous = t[lo]                                  # where the next run starts: never before the window
    previous_latest = previous
    runs, bounds = [], []
    max_bracket = 0.
    for value, indices in groupby(range(lo, hi + 1), level):
        first = last = next(indices)
        for last in indices:
            pass
        if value is None and (t[last] - t[first]) * scale <= eps:
            continue                                  # a transition: it belongs to the next plateau
        duration = (t[last] - previous) * scale
        runs.append((value, duration, duration))
        latest = t[min(last + 1, hi)]
        max_bracket = max(max_bracket, (latest - t[last]) * scale)
        bounds.append((value, (t[last] - previous_latest) * scale, (latest - previous) * scale))
        previous, previous_latest = t[last], latest
    # Subtracting two rounded absolute timestamps can put equality a few ulps over the limit.
    # Keep numerical slack negligible relative to the requested tolerance, including when it is zero.
    roundoff = min(4 * math.ulp(max(abs(t[lo]), abs(t[hi]))) * scale, eps * 1e-8)
    return _bounded_cycles(runs, rule, roundoff=roundoff), _bounded_cycles(bounds, rule, roundoff=roundoff), max_bracket


def _measured_cycle_counts(t, y, lo, hi, rule, scale):
    return _cycle_counts_and_resolution(t, y, lo, hi, rule, scale)[:2]


def _measured_cycles(t, y, lo, hi, rule, scale):
    """Count the plateaus visible on the sampled trace."""
    return _measured_cycle_counts(t, y, lo, hi, rule, scale)[0]


def clock_tol(stop):
    # ngspice prints accumulated time with small floating-point drift at the stop point.
    return max(1e-15, abs(stop) * 1e-10)


def covers_stop(ctx, last):
    """The last sample can precede an off-grid stop by less than one output interval."""
    stop = ctx["stop"]
    record = ctx.get("recorded_transient") or {}
    step = record.get("fine_step") or record.get("step") or 0.
    tol = clock_tol(stop)
    return stop - last <= max(tol, step - tol)


def current_peak(t, y, first, last, span, *, positive=False, ending_from=None):
    """Extreme of the piecewise-linear trace's moving average, entirely inside the interval.

    The largest size by default; ``positive``: the largest signed value (a current that is limited in
    one direction only, such as the charging current of a storage bank)."""
    size = (lambda v: v) if positive else abs
    if not span:
        i = max(range(first, last + 1), key=lambda j: size(y[j]))
        return size(y[i]), t[i]
    start = t[first] + span
    if ending_from is not None:
        start = max(start, ending_from)
    if start > t[last] + clock_tol(t[last]) or first == last:
        return None
    start = min(start, t[last])
    area = [0.]
    for i in range(first, last):
        area.append(area[-1] + (y[i] + y[i+1]) * (t[i+1] - t[i]) / 2)

    def sample(x):
        i = max(first, min(last - 1, bisect_right(t, x, first, last + 1) - 1))
        dx = max(0., x - t[i])
        v = y[i] + dx * (y[i+1] - y[i]) / (t[i+1] - t[i])
        return area[i-first] + dx * (y[i] + v)/2, v

    # A sliding integral is quadratic between knots of y(t) and y(t-span).
    # Its other possible extrema are the zeros of y(t)-y(t-span).
    knots = merge((start, t[last]), (t[i] for i in range(bisect_left(t, start, first, last+1), last+1)),
                  (t[i] + span for i in range(first, bisect_right(t, t[last]-span, first, last+1))))
    best, when, previous, prior_area, prior_slope = -math.inf, start, None, 0., 0.
    for x in knots:
        if x == previous or x < start or x > t[last]:
            continue
        a, right = sample(x)
        b, left = sample(x - span)
        total, slope = a - b, right - left
        if previous is not None and prior_slope * slope < 0:
            delta = (x - previous) * prior_slope / (prior_slope - slope)
            extremum = size(prior_area + delta * prior_slope / 2)
            if extremum > best:
                best, when = extremum, previous + delta
        if size(total) > best:
            best, when = size(total), x
        previous, prior_area, prior_slope = x, total, slope
    return best / span, when


def observe(req, wave, ctx, *, capture_start=0., exact_stop=False):
    """Window boundaries come from measurements, independently of the programmed stimulus.

    ``exact_stop``: the caller reads through ctx["stop"], interpolating its right bracket.
    Other readers only use the returned sample bounds and still need the last point there.
    """
    t = wave.t
    lo, hi = 0, bisect_right(t, ctx["stop"] + clock_tol(ctx["stop"])) - 1
    missing = []
    result = {"missing": missing, "model": ctx.get("model", "simulation")}
    def signal(rule):
        key = rule["signal"]
        try:
            return wave.role(key) if key in wave.bench.get("probes", {}) else wave.column(key)
        except ValueError:
            missing.append(f"缺少实测通道 {key}")
            return None
    def boundary(key, first, y):
        nonlocal t, hi
        edge = req[key]
        i = crossing(y, first, hi, edge)
        if i is not None:
            result[key + "_bracket_s"] = [t[i-1], t[i]]
            if y[i] != edge["level"]:
                fraction = (edge["level"] - y[i-1]) / (y[i] - y[i-1])
                split = t[i-1] + fraction * (t[i] - t[i-1])
                if t[i-1] < split < t[i]:
                    wave.insert_interpolated(i, fraction)
                    t, hi = wave.t, hi + 1
                    result.setdefault("interpolated_s", []).append(split)
                elif split == t[i-1]:
                    i -= 1
        return i

    if hi < lo:
        missing.append("记录与工况时间没有交集")
        return None, None, result
    cycle = req.get("cycle") or {}
    bounded_by_cycle = event_cycle(req)
    period_window = planned_reading_window(req, ctx, capture_start) if bounded_by_cycle else None
    if bounded_by_cycle and period_window is None:
        missing.append("生成的激励没有要求的完整连续周期")
        return None, None, result
    if period_window:
        result["scheduled_cycle_window_s"] = period_window
        if t[0] > period_window[0] + clock_tol(ctx["stop"]):
            missing.append("记录缺少首个周期边沿之前的起点")
            return None, None, result
        period_window = observed_cycle_window(wave, signal(cycle), ctx, cycle, period_window)
        if period_window is None:
            missing.append("实测通道没有观察到首个周期的负载或输入边沿")
            return None, None, result
        a, b = period_window
        if t[0] > a + clock_tol(b) or t[-1] < b - clock_tol(b):
            missing.append("记录没有覆盖完整的周期取样窗")
            return None, None, result
        split_at(wave, period_window)
        t = wave.t
        lo = min(len(t) - 1, bisect_left(t, a))
        hi = max(0, bisect_right(t, b) - 1)
        result["cycle_window_s"] = period_window
        result["record_start_s"] = t[0]
    if "start" in req:
        y = signal(req["start"])
        lo = boundary("start", lo, y) if y is not None else None
        if lo is None:
            missing.append("未观察到要求的起始沿")
            return None, None, result
    elif not period_window and t[0] > capture_start + clock_tol(ctx["stop"]):
        missing.append("记录缺少所需取样区间的起点")
    guard = req.get("while")
    if guard:
        lower, upper = guard.get("min", -math.inf), guard.get("max", math.inf)
        state = signal(guard)
        if state is None:
            return None, None, result
        if "start" not in req:
            lo = next((i for i in range(lo, hi + 1) if lower <= state[i] <= upper), None)
            if lo is None:
                missing.append("记录中没有要求的持续状态")
                return None, None, result
    if "end" in req:
        y = signal(req["end"])
        if y is None:
            return None, None, result
        end = boundary("end", lo + 1, y)
        if end is None:
            missing.append("记录未达到要求的结束沿")
        else:
            hi = end
    departed = False
    if guard:
        state = signal(guard)  # includes a possible interpolated end point
        leaves = next((i for i in range(lo, hi + 1) if not lower <= state[i] <= upper), None)
        if leaves == lo:
            missing.append("起点不满足要求的持续状态")
            return None, None, result
        if leaves is not None:
            if "end" in req:
                missing.append("要求的持续状态在结束沿之前中断")
            elif "start" not in req and any(lower <= v <= upper for v in state[leaves + 1:hi + 1]):
                missing.append("记录含多个分离的适用区间，请分别指定起止沿")
            hi, departed = leaves - 1, True
    if entry := req.get("entry"):
        y = signal(entry)
        if y is None or abs(y[lo] - entry["value"]) > entry.get("tolerance", 0):
            missing.append("区间入口的实测初值未满足")
            return None, None, result
    # A right bracket covers the requested tail only when the caller actually reads
    # to the exact stop. A sample-bounded reading must not claim that unseen tail.
    # The record is written on the run's output grid (linearize at the transient step), and a case whose
    # stop is not a multiple of the step ends at a grid point next to it (12-05 supercap trial run: the
    # return case lasted 36.6001 s on a 0.2 ms grid, last sample 36.6 s).  It ended early only when a
    # grid point is missing: when the gap to the stop is a whole step or more.
    covered_stop = t[-1] if exact_stop else t[hi]
    if not period_window and "end" not in req and not departed and not covers_stop(ctx, covered_stop):
        missing.append("记录提前结束")
    if cy := req.get("cycle"):
        y = signal(cy)
        count, verified, bracket = (_cycle_counts_and_resolution(t, y, lo, hi, cy, ctx["k"])
                                    if y is not None else (0, 0, 0.))
        result.update(observed_cycles=count, verified_cycles=verified, required_cycles=cy["count"])
        if verified < cy["count"] and bracket > cy.get("time_tolerance", 0):
            result["cycle_resolution_s"] = bracket
        if count < cy["count"]:
            missing.append(f"实测 {count}/{cy['count']} 个完整周期")
        elif verified < cy["count"]:
            missing.append(f"观察到 {count} 个周期，边沿记录只能确认 {verified} 个满足平台时间容差"
                           + (f"，实测边沿两侧记录点最大间隔 {bracket:.4g} s" if "cycle_resolution_s" in result else "")
                           + "，请保持题定容差并加密边沿采样")
    result.update(raw_s=[t[lo], t[hi]], equivalent_s=[t[lo] * ctx["k"], t[hi] * ctx["k"]],
                  samples=hi - lo + 1)
    return lo, hi, result
