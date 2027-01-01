"""Long switching cases of run_design_cases in two stages: averaged over the whole case, switching in windows.

Why.  A recovery reading on the averaged model stays undecided (spec_run.TRANSIENT_ALWAYS) and
the results page would not hand it in, so the only way out a caller sees is to run a long case
(peak shaving: 100 s of the supercapacitor problem) on the switching model in one piece, and the
batch's half-step recheck then runs the whole case again at twice the steps.  At 0.2 us the
switching model takes about 240 s of wall time per simulated second on the cloud runner (about
6.6 h for 100 s); the averaged model about 6 s.  (The 2026-12-03 weekly run kept that case on the
averaged model; its time went to the control diagram's layout.)  A bench engineer runs such a
test once and looks at the scope only around each step.

What it does, for a case on the switching model whose one-piece run is estimated
(run_budget.estimate, at this computer's pace) at MIN_MINUTES or more
(MIN_STEPS integration steps before the computer has measured its own pace) and whose legs can
all be averaged:

1. Stage one, the whole case on the averaged model.  The same circuit table with every PWM
   bridge leg of the controller set to model "average" (closed_loop outputs); nothing else
   changes: component values, controller, sources, events.  The step is the averaged one
   (AVERAGE_MAX_STEP, or the step the design's own averaged runs of the case took when the caller
   names it: close_out gives it), the record at most AVERAGE_RECORD_ROWS rows, and the full state is
   saved before each window (long_run checkpoints).  Its rows are judged by the frozen grader
   as an averaged run, with the usual half-step recheck: a recovery row stays undecided
   ("只认开关模型").
2. Stage two, short switching windows: one around each event of the case (PRE_S before it to
   the longer of POST_S and twice a recovery limit after it), one at the start and one at the
   end, overlapping ones merged.  Each runs the switching circuit (model_compare.py: the
   averaged legs set back to switching, at most 1/100 of the switching period per step) from
   the averaged state saved model_compare.MIN_LEAD_S (20 ms) before the window, and again with the step and the record
   interval halved from the same state.  The windows do not depend on each other and run side by
   side, each window and then its twin, in the process's solver slots (background.sim_workers).  Every
   indicator is read in every window with the grader's own measurement (spec_run._measure), bounded to
   the window and to the stretch the averaged row was read from.
3. The rows get ``two_stage``: every window reading, its half-step twin and whether the two
   agree.  The margin column (design_margin.annotate_cases) counts the switching readings too,
   so a window that dips closer to a limit than the averaged run shows as a thin margin.
   A verdict only ever weakens: a pass whose window reading is out of limits, or whose window
   readings do not agree at the halved step, becomes undecided with the reason.  A window never
   turns an undecided row into a pass; the frozen grader decides that (docs/acceptance/README.md
   第四节、第五节).

A hold-up time (time from the input's cut to the output's first exit from its band) is read the same way
(docs/acceptance/README.md 第五节 2a, 2b): the averaged run reads it over the whole case, the window at the
cut checks the switching model stays in the band there, and a window at the averaged run's exit (close_out
gives the instant, extra) reads the switching model's own exit against the cut before it (window_reading).
A window after the averaged exit is not part of the observation.  The stretch between the windows is the
averaged run's: the charge it drifts there is the model delta of plan_evidence, as for any other reading.
Until 12-06 a hold-up kept its whole case on the switching model, about a day for the supercap's 40.5 s
power-loss case at 1/100 of the switching period.

Not done: a circuit whose legs cannot all be averaged (phase shift, peak current, hysteresis,
a switch running on its own PWM outside the controller) runs in one piece as before, and the
case row says why.  ``two_stage=False`` on run_design_cases keeps the one-piece run for any case.

What two stages do not show: what the averaged model builds up differently between windows
(it has no switching loss, so the storage charge drifts slowly).  Each window starts from the
averaged state; the drift itself is the model delta of plan_evidence (tier 2).
"""
from __future__ import annotations

import contextvars
import copy
import math
import re
import shutil
import time
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

MIN_MINUTES = 15.0            # a switching case estimated to take less than this runs in one piece
MIN_STEPS = 10_000_000        # ... or, before this computer has measured its pace, fewer integration steps
MIN_PERIODS = 1000            # ... and so does one shorter than this many switching periods
AVERAGE_MAX_STEP = 5e-6       # control_loops' averaged transient
AVERAGE_RECORD_ROWS = 400_000  # rows of the averaged record: its half-step twin stays within long_run.MAX_ROWS
PRE_S = 2e-3                  # a window starts this long before its event: the state before the step is read
POST_S = 10e-3                # ... and ends this long after it (twice a recovery limit when that is longer)
# the words a late exit window (out of the band as it opened) carries; close_out also finds reports written
# before the late tag by them
LATE_HINT = "短窗要往前挪"
# what a hold-up handed in on its windows still lacks: the storage drift over the stretches no window covers
# (README 第五节 2d), not measured yet; a design reading, not a pass (review 18 §三.4, owner 12-06:
# "2.8 F 可交设计读数 ≥ 4.9998 s，正式判定仍需储能漂移依据")
HOLDUP_CAVEAT = "设计读数，储能漂移（验收第五节 2d）还未计入，正式判合格前要补这项依据"
EDGE_S = 20e-3                # the start and the end windows (two line cycles when longer)
WORTH = 0.5                   # two stages are used when they take at most this share of the one-piece run
KEEP_WINDOW_MB = 20.0         # a window record larger than this keeps only its reading window once read
# read over whole line cycles, at least waveform_readout.AC_MIN_WINDOW of them (README 第五节 2g: a switching reading
# decides them): only a window that long reads them, and the end window is made that long when a case has one
WHOLE_CYCLES = ("thd_input_current", "thd_output_voltage", "power_factor")
WINDOW_QUANTITIES = ("recovery_time", "holdup_time", "output_voltage", "output_current", "output_ripple",
                     "input_current", "storage_current", "storage_voltage", *WHOLE_CYCLES)
# the issue a two-stage row carries when its switching windows ran, read within limits, and did not agree at
# half step; and the one it carries when its averaged worst instant lay outside every window (close_out)
LOOSE = "的读数步长减半后不一致"
OUTSIDE = "不在任何开关短窗里"
LOOSE_TAG = "loose"          # two_stage["open"]: the only thing left open is the windows' half-step agreement
NOTE = ("长工况两段跑：平均模型跑全程，开关模型只跑每个事件前后的短窗（从平均模型保存的状态接着跑，"
        "步长减半复核在短窗里做）")


class TwoStageError(ValueError):
    """This case cannot be run in two stages; the message says why."""


def _lead() -> float:
    from .model_compare import MIN_LEAD_S
    return MIN_LEAD_S


def averaged_table(lay, *, digital: bool = False, max_step: float | None = None) -> tuple[dict, list[str], list[str]]:
    """The circuit table with every switching PWM leg of the controller averaged; the outputs flipped and kept.

    ``digital``: the controller is sampled (closed_loop digital or a C code block), whose direct gate
    outputs may switch at the sample rate.  ``max_step``: the averaged run's largest step in place of
    AVERAGE_MAX_STEP, i.e. the step the design's own averaged runs of this case took (close_out names it;
    12-05 supercap case8, 143.2 s: the design ran it at 200 us and passed its half-step recheck in about
    12 min, while two stages at 5 us took 4.5 h before the first window)."""
    from . import spice
    from .closed_loop import output_model
    table = copy.deepcopy(lay.to_dict())
    loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
    outputs = loop.get("outputs") if isinstance(loop.get("outputs"), dict) else {}
    flipped, kept, driven = [], [], set()
    for bid, cfg in outputs.items():
        if not isinstance(cfg, dict):
            continue
        sws, comp = list(cfg.get("switches") or []), list(cfg.get("complement") or [])
        driven.update(sws + comp)
        if output_model(cfg) == "average":
            kept.append(bid)
            continue
        modulation = cfg.get("modulation", "pwm")
        if modulation == "gate" and not comp and not digital:
            # A continuous controller's direct gate output drives single switches only (closed_loop: bypass
            # contactor, input or precharge switch): a level, no carrier to average.  It runs as written in
            # both stages, as the design's own averaged cases already run it (12-05 supercap trial run: the
            # isolation pair Q9/Q10 on iso.q kept the power-loss case off two stages).
            kept.append(bid)
            continue
        if modulation != "pwm":
            raise TwoStageError(f"控制器输出 {bid} 是 {modulation} 调制，只有开关模型")
        if not comp or len(comp) != len(sws):
            raise TwoStageError(f"控制器输出 {bid} 不是上下管成对的桥臂（switches 与 complement 一一对应），没有平均模型")
        cfg["model"] = "average"
        flipped.append(bid)
    if not flipped:
        raise TwoStageError("控制器没有开关模型的桥臂可换成平均模型")
    comps = (table.get("simulation") or {}).get("components") or {}
    for e in lay.elements:
        if e.kind in spice.PWM_SWITCHES and e.id not in driven and "frequency" in (comps.get(e.id) or {}) \
                and not spice.stated(comps[e.id]):
            raise TwoStageError(f"开关 {e.id} 按自己的 PWM 开关、不受控制器驱动，平均模型里没有它")
    tr = table["simulation"]["transient"]
    values = spice.transient_parameters(tr)
    stop = values["stop"]
    h = max(values["max_step"], AVERAGE_MAX_STEP if max_step is None else max_step)
    record = max(values["step"], h, stop / AVERAGE_RECORD_ROWS)
    for key in ("fine_start", "fine_step", "fine_max_step", "trtol"):     # trtol places PWM edges: none here
        tr.pop(key, None)
    tr.update(step=f"{record:.6g}", max_step=f"{h:.6g}")
    tr.setdefault("gear_reltol", "1m")      # control_loops' averaged transient: Gear keeps the long run fast
    from .long_run import CEILINGS, SEGMENT_STEPS
    steps = math.ceil(stop / h * 1.01)
    if steps > CEILINGS["max_steps"]:
        raise TwoStageError(f"平均模型也要 {steps:,} 个积分步长，超过上限")
    # its own step budget, not the switching table's: that one is sized for 1/100 of the switching period,
    # and the half-step check doubles whatever the averaged run carries (12-05 supercap case1: a 2.98e8
    # switching budget doubled past the 5e8 ceiling and left two readings that had passed unchecked)
    tr.pop("max_steps", None)
    if steps > SEGMENT_STEPS:
        tr["max_steps"] = str(steps)
    return table, flipped, kept


def line_periods(ctx: dict, sides=("input", "output")) -> list[float]:
    """The period of each AC port of a case."""
    spec = ctx.get("spec") or {}
    lines = [ctx.get(f"{side}_frequency") or ((spec.get(side) or {}).get("frequency") or {}).get("nominal")
             for side in sides if (spec.get(side) or {}).get("kind") == "ac"]
    return [1 / f for f in lines if _number(f) and f > 0]


STEADY_TRAIN = 20           # a source that repeats this often in a line cycle, or oftener, is a carrier or a clock


def timed_sources(lines: list[str]) -> list[tuple[str, str, list[float]]]:
    """(name, kind, numbers) of everything in a deck that moves at stated times: its independent sources and the sine and
    triangle signals of its controller (control.functions.SOURCES), which are expressions of the time."""
    from . import spice
    return spice._scheduled(lines) + [
        (line.split()[0], "SIN", [0.0, 1.0, float(f)]) for line in lines if line[:1] in "Bb"
        for f in re.findall(r"\(([\d.eE+-]+)\*time \+ ", line)]


def _moving(kind: str, v: list[float], a: float, b: float) -> list[tuple[float, float]]:
    """(from, to) of every stretch before ``b`` in which a PWL or PULSE source is on its way to another value; a train of
    pulses from its last one before ``a`` on."""
    if kind == "PWL":
        corners = list(zip(v[::2], v[1::2]))
        return [(t0, t1) for (t0, y0), (t1, y1) in zip(corners, corners[1:]) if y1 != y0 and t0 < b]
    if len(v) != 7:                 # not one of ours: from its start on it may do anything
        return [(v[2] if len(v) > 2 else 0.0, math.inf)]
    low, high, start, rise, fall, width, period = v
    if low == high:
        return []
    first = max(0, math.floor((a - start) / period) - 1) if period > 0 else 0
    count = min(max(1, math.ceil((b - start) / period) - first), 1000) if period > 0 else 1
    begun = [start + (first + k) * period for k in range(count)]
    return [m for t in begun for m in ((t, t + rise), (t + rise + width, t + rise + width + fall)) if m[0] < b]


def changes(ctx: dict, timed, a: float, b: float) -> list[tuple[float, float]]:
    """(from, to) of every stretch between ``a`` and ``b`` in which a case goes to another operating point: at its events,
    and wherever a source of its averaged deck (``timed``: timed_sources) moves, however slowly and whether or not it
    arrives before ``b``.  A fixture's switch, a set-point on a timetable and a load that climbs until the run ends are
    no events of the case, and change what a reading over whole line cycles holds all the same.  Steady are only a
    source that moves STEADY_TRAIN times a line cycle or oftener and one that does the same in every line cycle; what
    is not known to be steady is a change."""
    from . import spice
    line = line_periods(ctx)
    slow = max(line, default=0.0)

    def steady(period):
        return 0 < period <= slow / STEADY_TRAIN * (1 + 1e-9) or period > 0 and any(
            abs(x / period - round(x / period)) <= 1e-3 and x / period > .5 for x in line)
    out = [(te, te) for te, _ in ctx.get("events", ()) if a < te < b]
    for name, kind, v in timed:
        if kind == "SIN":
            size, f, delay, damping = (*v[1:5], *[0.0] * 4)[:4]
            if size and not (f > 0 and delay <= a and not damping and steady(1 / f)):
                out += [(max(a, delay), b)] if delay < b else []
            continue
        if kind == "PULSE" and len(v) == 7:
            if v[2] <= a and steady(v[6]):
                continue
        elif kind == "PWL":
            known = spice._schedule(name, kind, v, ctx["stop"])
            if known.start <= a and 0 < known.period <= slow / STEADY_TRAIN or any(
                    _repeats(list(zip(v[::2], v[1::2])), a, b, period) for period in line):
                continue
        # what is over within a hundredth of a cycle of ``a`` is how the stretch begins: a step at its very start
        out += [(max(a, t0), min(b, t1)) for t0, t1 in _moving(kind, v, a, b) if t1 > a + slow / 100]
    return sorted(set(out))


def _repeats(corners: list[tuple[float, float]], a: float, b: float, period: float) -> bool:
    """Whether a source given by its corners repeats with ``period`` all the way from ``a`` to ``b``: the same a period
    on from every corner that has one, and a period back from every other."""
    times = [t for t, _ in corners]

    def at(t):
        n = bisect_right(times, t)
        if n in (0, len(times)):
            return corners[max(n - 1, 0)][1]
        (t0, y0), (t1, y1) = corners[n - 1], corners[n]
        return y0 + (y1 - y0) * (t - t0) / (t1 - t0)
    near = 1e-3 * (max(y for _, y in corners) - min(y for _, y in corners))
    slack = 1e-6 * period
    return b - a > period and all(
        any(abs(at(t) - at(t + way * period + d)) <= near for d in (0.0, -slack, slack))
        for t in [a, *times, b] if a <= t <= b for way in (1, -1) if a <= t + way * period <= b)


def whole_cycles_s(ctx: dict) -> float | None:
    """How long a window has to be to hold AC_MIN_WINDOW of whole line cycles wherever it starts: the cycles a line
    a little faster than its rating needs, one more for the phase the window starts at, and one of the other AC port
    (a power factor is read on the whole input cycles inside whole output ones).  None without an AC port."""
    from .waveform_readout import AC_MIN_WINDOW
    lines = [1 / period for period in line_periods(ctx)]
    if not lines:
        return None
    need = max((math.floor(AC_MIN_WINDOW * f + 1e-9) + 2.05) / f for f in lines)
    return need + (1 / min(lines) if len(lines) > 1 else 0.0)


def windows_of(ctx: dict, inds: list[dict], extra=()) -> list[list[float]]:
    """The switching windows of a case: around each event, at the start and at the end, merged.  ``extra``:
    instants to look at too, PRE_S before to POST_S after each (close_out: where an earlier averaged run of
    the case came closest to a limit, away from every event)."""
    stop = ctx["stop"]
    limits = [i["max"] for i in inds if i.get("quantity") == "recovery_time"
              and isinstance(i.get("max"), (int, float)) and i["max"] > 0]
    post = max([POST_S, *(2 * m for m in limits)])
    # an AC reading needs whole line cycles: the two ends hold at least two of the slowest one
    lines = [f for f in (ctx.get("output_frequency"), ctx.get("input_frequency")) if _number(f) and f > 0]
    edge = max([EDGE_S, *(2 / f for f in lines)])
    spans = [(0.0, min(edge, stop))]
    spans += [(max(0.0, te - PRE_S), min(stop, te + post)) for te, _ in ctx.get("events", ())]
    tail = edge
    if not ctx.get("screening") and any(i.get("quantity") in WHOLE_CYCLES for i in inds):
        tail = max(edge, whole_cycles_s(ctx) or 0.0)
    spans.append((max(0.0, stop - tail), stop))
    spans += [(max(0.0, t - PRE_S), min(stop, t + POST_S)) for t in extra if _number(t) and 0 <= t <= stop]
    merged = []
    for a, b in sorted(spans):
        # two windows closer than a lead-in share one switching run
        if merged and a <= merged[-1][1] + _lead():
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def window_step(ctx: dict, deck) -> float:
    """The switching windows' step: the case's own, at most 1/100 of the switching period (rule 4.2a)."""
    from .model_compare import STEP_PER_PERIOD
    return min(deck.max_step, ctx["period_s"] / STEP_PER_PERIOD)


def plan(lay, ctx: dict, deck, inds: list[dict], extra=(), averaged_step: float | None = None,
         whole: str | None = None) -> dict | None:
    """None: the case runs as it is.  Else what the two stages are, or (used False) why a long case cannot.
    ``extra``: more instants to put a window at (windows_of).  ``averaged_step``: the averaged stage's
    largest step (averaged_table max_step).  ``whole``: why the case cannot run in one piece at all
    (spec_run.prepare_case: a record over long_run.MAX_ROWS, steps over the caller's max_steps): two stages are
    then the only switching run there is, whatever their estimate (``whole_refused``)."""
    from . import run_budget
    if ctx.get("model") != "switching" or not ctx.get("period_s"):
        return None
    est = run_budget.estimate(deck)
    long = est["steps"] >= MIN_STEPS if est["pace"] != "measured" else (est["minutes"] or 0) >= MIN_MINUTES
    if not whole and (not long or ctx["stop"] / ctx["period_s"] < MIN_PERIODS):
        return None
    out = {"switching_estimate_min": est["minutes"], "pace": est["pace"], "switching_steps": est["steps"],
           "pace_steps_per_s": est["pace_steps_per_s"], **({"whole_refused": whole} if whole else {})}
    try:
        table, flipped, kept = averaged_table(lay, digital=bool(getattr(deck, "digital_loop", None)),
                                              max_step=averaged_step)
    except TwoStageError as exc:
        if whole:
            return {**out, "used": False, "why": str(exc)}
        return {**out, "used": False, "why": f"开关级整段预计 {est['minutes']:g} 分钟，但不能两段跑：{exc}"}
    windows = windows_of(ctx, inds, extra)
    h = window_step(ctx, deck)
    from .long_run import CEILINGS
    if ctx["stop"] / h > CEILINGS["max_steps"]:
        # the whole case at the windows' step is longer than one run may be (a close_out switching variant
        # is built at a wider step only to estimate it): two stages are the only switching evidence, so the
        # whole-run estimate of the wider netlist is no alternative to weigh them against (12-05 case8)
        out["whole_beyond_ceiling"] = True
    lead = _lead()
    # a short averaged run saves no states (long_run.CHECKPOINT_MIN_STEPS): its windows start from 0
    from .long_run import CHECKPOINT_MIN_STEPS
    averaged_steps = ctx["stop"] / float(table["simulation"]["transient"]["max_step"])
    saved = averaged_steps >= CHECKPOINT_MIN_STEPS
    run_s = sum(b - (max(0.0, a - lead) if saved else 0.0) for a, b in windows)
    # each window at its step and again at half of it: three times its steps, the windows side by side
    from .background import sim_workers
    window_steps = 3 * run_s / h / min(len(windows), sim_workers())
    window_min = window_steps / est["pace_steps_per_s"] / 60
    out.update(used=True, table=table, flipped=flipped, kept_averaged=kept, windows=windows,
               marks=sorted({a - lead for a, _ in windows if a - lead > 0}), window_max_step_s=h,
               windows_estimate_min=round(window_min, 1), windows_steps=round(window_steps),
               averaged_max_step_s=float(table["simulation"]["transient"]["max_step"]),
               averaged_step_from="design" if averaged_step is not None else "default")
    return out


def worth(staged: dict, averaged_minutes: float | None, averaged: dict | None = None) -> bool:
    """Two stages (averaged run and its half-step twin, the windows) against the one-piece run and its twin.

    ``averaged``: run_budget.estimate of the averaged deck.  Its pace and the switching one are kept apart
    (switching runs are measured on their own); while only one of them is measured on this computer, the
    comparison takes both at the switching pace, i.e. by integration steps (12-05 supercap: averaged runs
    measured at 4,000 steps/s against the assumed 100,000 for switching made a 36.6 s case "cheaper" to run
    whole, 2.9e8 switching steps, than 7.3e6 averaged ones)."""
    if averaged_minutes is None:
        return True
    staged["averaged_estimate_min"] = averaged_minutes
    if staged.get("whole_beyond_ceiling") or staged.get("whole_refused"):
        return True
    if (averaged and averaged.get("pace") != staged.get("pace") and averaged.get("steps")
            and staged.get("pace_steps_per_s")):
        averaged_minutes = averaged["steps"] / staged["pace_steps_per_s"] / 60
    return 3 * averaged_minutes + staged["windows_estimate_min"] <= WORTH * 3 * staged["switching_estimate_min"]


def publish(stage: Path, deck, table: dict, profile: str | None, base_dir) -> None:
    """What model_compare needs next to the averaged record: its run signature, circuit and saved states."""
    from .half_step_local import save_context
    from .waveform_source import write_run_sources
    csv = stage / "waveforms.csv"
    write_run_sources(deck, {"csv": csv})
    from . import cycle_record, long_run
    recording = None
    if deck.cycle_edges or long_run.STREAM_CYCLE_ROWS.get():
        recording = {"edges": cycle_record.recipe(deck), "signature": cycle_record.recording_signature(deck)}
    save_context(csv, table, profile, None if base_dir is None else str(base_dir), None,
                 notes=deck.notes, cycle_recording=recording)
    saved = stage / "checkpoints.json"
    target = stage / "waveforms.checkpoints.json"
    if saved.exists():
        shutil.copyfile(saved, target)
    else:
        target.unlink(missing_ok=True)


def _number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def window_reading(ind: dict, w, ctx: dict, spec: dict, a: float, b: float, *, figure=None) -> dict | None:
    """One indicator read on a switching record between a and b with the grader's measurement; None: nothing
    to read.  ``figure``: where to draw the reading on its waveform, as the batch draws its own rows."""
    from . import spec_evidence
    from .spec_run import SpecRunError, _measure, _observed_events, _plot_case_reading, _verdict
    eps = spec_evidence.clock_tol(ctx["stop"])
    req = spec_evidence.rule(spec, ind)
    cycle = (req or {}).get("cycle") or {}
    reading_window = None
    first_command = a
    if spec_evidence.event_cycle(req):
        interval = spec_evidence.planned_reading_window(req, ctx, a)
        if not interval:
            return _verdict(None, None, "", "", note="生成的激励没有要求的完整连续周期")
        first_command = max(a, interval[0])
        if b <= interval[0]:
            return None
        if w.t[0] <= interval[0] and b >= interval[0] and w.t[-1] > interval[0]:
            key = cycle["signal"]
            try:
                y = w.role(key) if key in w.bench.get("probes", {}) else w.column(key)
            except ValueError:
                y = None
            interval = spec_evidence.observed_cycle_window(w, y, ctx, cycle, interval)
            if not interval:
                return _verdict(None, None, "", "", note="开关短窗没有观察到首个周期的起变沿")
        else:
            interval = ctx.get("measured_cycle_window_s")
            if not interval:
                return _verdict(None, None, "", "", note="短窗未记录首个周期起变沿，缺少已实测的周期区间")
        a, b = max(a, interval[0]), min(b, interval[1])
        if b <= a:
            return None
        if w.t[0] > a + eps or w.t[-1] < b - eps:
            return _verdict(None, None, "", "", note="开关记录没有覆盖所需取样窗")
        w = copy.copy(w)
        spec_evidence.split_at(w, (a, b))
        reading_window = [a, b]
    t = w.t
    lo, hi = ((bisect_left(t, a), bisect_right(t, b) - 1) if reading_window else
              (bisect_left(t, a - eps), bisect_right(t, b + eps) - 1))
    effective = spec_evidence.measurement(ind, req) if req is not None else ind
    measured = ctx
    missing_note = ""
    if ind["quantity"] in ("recovery_time", "holdup_time") or ind.get("after"):
        kind = ind.get("after") or ("input_off" if ind["quantity"] == "holdup_time" else
                                    next((ev["kind"] for _, ev in ctx["events"]), None))
        schedule = [(te, ev) for te, ev in ctx["events"] if first_command - eps <= te <= b + eps]
        required = [(te, ev) for te, ev in schedule if ev["kind"] == kind]
        if not required:
            return _holdup_after(ind, w, ctx, spec, a, b, kind, figure) if ind["quantity"] == "holdup_time" else None
        measured = {**ctx, "events": schedule}
        events, _ = _observed_events(w, measured, lo, hi, kind, cycle=cycle) if hi > lo else ([], [])
        # Crossings carry their original commands, even when the measured edge is delayed.
        seen = [ev for te, ev in events if ev["kind"] == kind and a - eps <= te <= b + eps]
        missed = [te for te, ev in required if ev not in seen]
        if missed:
            times = "、".join(f"{te:.9g}" for te in missed)
            missing_note = f"开关短窗的测量通道未观察到 {times} s 的 {kind} 指令"
        if len(missed) == len(required):
            unit = "s" if ind["quantity"] in ("recovery_time", "holdup_time") else ""
            return _verdict(None, None, unit, "", note=missing_note)
        measured["events"] = events
    elif hi <= lo:
        return _verdict(None, None, "", "", note="开关短窗内采样点不足")
    try:
        row = _measure(effective, w, measured, spec, bounds=(lo, hi), req=req, figure=figure,
                       reading_window=reading_window, partial_observation=True)
    except SpecRunError as exc:
        return _verdict(None, None, "", "", note=str(exc))
    if ind["quantity"] == "holdup_time" and not missing_note:
        row = _held(row, t[hi])
    if reading_window:
        row["cycle_read_window_s"] = reading_window
    if missing_note:
        if row["status"] != "fail":
            row["status"] = "open"
        row["note"] = "，".join(filter(None, [row.get("note"), missing_note]))
    if figure is not None and "readout" not in row:
        try:
            _plot_case_reading(ind, w, {**measured, "settle": t[lo]}, row, figure)
        except (SpecRunError, OSError, ValueError):
            pass
    return row


def _held(row: dict, end: float) -> dict:
    """A hold-up read on a window that ends with the output still in its band: the grader's lower bound
    ("仿真只覆盖到 …") short of the minimum is no verdict on a record that stops there by design; the window
    checked that the switching model stays in the band through it.  A lower bound past the minimum is the
    grader's own pass and stays."""
    if row.get("status") == "open" and row.get("lower_bound") and _number(row.get("value")):
        obs = row.get("hold_observations") or []
        if any(o.get("unrecovered") for o in obs):
            return row
        begun = obs[-1].get("begun_s") if obs else row.get("begun_s")
        out = {"status": "pass", "value": None, "unit": "s", "lower_bound": True, "held": True, "held_to_s": end,
               "note": f"短窗内输出一直在范围内（到 {end:.6g} s，保持 {row['value']:.4g} s）"}
        if _number(begun):
            out["begun_s"] = begun
        return out
    return row


def _holdup_after(ind: dict, w, ctx: dict, spec: dict, a: float, b: float, kind: str, figure=None) -> dict | None:
    """A hold-up window with no cut in it: the switching model's exit from the band in [a, b], timed from the
    last cut before the window (the averaged run's exit, close_out's window).  None when no cut comes before
    the window, or another event does between it and the window (the hold-up observation ends at the next
    event, spec_run).  The recovery allowance right after the cut is over long before such a window; the
    output out of its band at the window's first sample left it earlier, unseen: no reading."""
    from . import spec_evidence
    from .spec_run import SpecRunError, _measure, _plot_case_reading, _verdict
    eps = spec_evidence.clock_tol(ctx["stop"])
    cuts = [(te, ev) for te, ev in ctx["events"] if ev["kind"] == kind and te < a - eps]
    if not cuts:
        return None
    te, ev = cuts[-1]
    if any(te < tx <= a + eps for tx, _ in ctx["events"]):
        return None
    # timed from the cut as the averaged run saw it on its input channel (the table times hold-up from the
    # actual turn-off; _read_window passes the row's observed cuts): the exit is all that differs
    seen = [x for x in ctx.get("observed_cuts", ()) if _number(x) and te - eps <= x < a - eps]
    if seen:
        te = max(te, seen[-1])
    seen_starts = [x for x in ctx.get("observed_hold_starts", ()) if _number(x) and te - eps <= x < a - eps]
    t_start = max(te, seen_starts[-1]) if seen_starts else te
    t = w.t
    # the next event inside the window ends the observation there (spec_run: a hold-up is the time to the
    # first exit before the next event): an exit after it belongs to that event, and a band kept up to it is
    # "at least" (review of #429, 12-06: a re-energising command at 39.638 s in [39.632, 39.644] s and
    # the dip at 39.642 s was still the hold-up's, a definite 4.1418 s instead of at least 4.1378 s)
    nxt = [tx for tx, _ in ctx["events"] if tx > te + eps and a - eps < tx <= b + eps]
    end = min(b, min(nxt)) if nxt else b
    lo, hi = bisect_left(t, a - eps), bisect_right(t, end + eps) - 1
    if hi <= lo:
        return _verdict(None, None, "s", "", note="开关短窗内采样点不足")
    effective = dict(ind)
    origin = te
    if _number(effective.get("recovery")) and te + effective["recovery"] <= t[lo]:
        effective.pop("recovery")
        origin = t_start
    req = spec_evidence.rule(spec, ind)
    if req is not None:
        effective = spec_evidence.measurement(effective, req)
    measured = {**ctx, "events": [(origin, ev)]}
    try:
        row = _measure(effective, w, measured, spec, bounds=(lo, hi), req=req, figure=figure,
                       partial_observation=True)
    except SpecRunError as exc:
        return _verdict(None, None, "", "", note=str(exc))
    if not row.get("lower_bound") and _number(row.get("witness_s")) and row["witness_s"] <= t[lo] + eps:
        # its exit is somewhere before the window: the time read here is not the hold-up, pass or fail
        return {**_verdict(None, None, "s", "", note=f"开关模型在短窗起点 {t[lo]:.6g} s 已经出了范围：掉出时刻早于短窗，"
                                                     f"{LATE_HINT}"), "late": True}
    row = _held(row, t[hi])
    if figure is not None and "readout" not in row:
        try:
            _plot_case_reading(ind, w, {**measured, "settle": t[lo]}, row, figure)
        except (SpecRunError, OSError, ValueError):
            pass
    return row


def _brief(reading: dict) -> dict:
    out = {k: reading[k] for k in ("status", "value", "unit", "witness_s", "note", "figure", "held", "held_to_s", "late",
                                  "lower_bound", "bench_peak", "begun_s")
           if reading.get(k) not in (None, "")}
    if isinstance(reading.get("readout"), dict) and reading["readout"].get("window_s"):
        out["window_s"] = reading["readout"]["window_s"]
    elif reading.get("window_s"):
        out["window_s"] = reading["window_s"]
    return out


def run_windows(stage: Path, staged: dict, case, ctx: dict, rows: list[dict], *, bench: dict, inds: dict,
                spec: dict, engine: str, tolerance: float, should_stop=None, report=None,
                twin_step: float | None = None, timeout: float | None = None) -> dict:
    """Stage two: the switching windows of a case, read and put on its rows.  Returns the case's record.
    ``twin_step``: the step of each window's second run in place of half the first one's (quick_screen).
    ``timeout``: the total wait of each of these runs, from when it is taken up (waiting for a slot is not part of
    it); the table's ``timeout_s`` holds too, whichever ends first.

    The windows run side by side in the process's solver slots (background.sim_slot), each window and then
    its half-step twin from the same saved state; each pair is read as soon as it is done, and the readings
    go on the rows in window order, as one after another would put them."""
    from . import model_compare
    from .background import sim_slot, sim_workers
    from .spice import SpiceCancelled, SpiceError, ends_after
    csv = stage / "waveforms.csv"
    h = staged["window_max_step_s"]
    lead = _lead()
    ctx_sw = {**ctx, "model": "switching",
              "recorded_transient": {"stop": ctx["stop"], "step": h, "max_step": h}}
    plan = list(enumerate(staged["windows"], 1))
    entries = {n: {"window_s": [a, b]} for n, (a, b) in plan}
    averaged = None
    if any((inds.get(r["indicator"]) or {}).get("quantity") == "holdup_time" for r in rows):
        # the averaged record a hold-up's windows are compared with, and the stretches between them read on
        from .spec_run import SpecRunError, Wave
        try:
            averaged = Wave(csv, bench)
            averaged.period_s = None
        except (SpecRunError, OSError, ValueError):
            averaged = None
    read: dict[int, list] = {}
    began = time.monotonic()

    def pair(n, a, b):
        with sim_slot():
            if report:
                report(n, len(plan), [a, b])
            first = model_compare.run(csv, [a, b], lead_s=min(lead, a), max_step_s=h, record_step_s=h,
                                      keep_averaged=staged["kept_averaged"], engine=engine, should_stop=should_stop,
                                      **({"deadline": ends_after(timeout)} if timeout else {}))
            # the twin restarts from the same saved state at half the step and half the record interval
            twin = model_compare.run(csv, [a, b], lead_s=a - first["restart_s"], max_step_s=twin_step or h / 2,
                                     record_step_s=twin_step or h / 2, keep_averaged=staged["kept_averaged"], engine=engine,
                                     should_stop=should_stop, **({"deadline": ends_after(timeout)} if timeout else {}))
        return first, twin

    workers = max(1, min(len(plan), sim_workers()))
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="two-stage-window")
    try:
        # each run in a copy of this thread's context: the workspace's budgets, the run ledger and the job's progress
        running = {pool.submit(contextvars.copy_context().run, pair, n, a, b): (n, a, b) for n, (a, b) in plan}
        for done in as_completed(running):
            n, a, b = running[done]
            try:
                first, twin = done.result()
            except (SpiceError, model_compare.CompareError, OSError, ValueError) as exc:
                if isinstance(exc, SpiceCancelled):
                    raise
                entries[n]["error"] = str(exc).splitlines()[0][:300]
                continue
            read[n] = _read_window(entries[n], first, twin, a, b, case=case, ctx=ctx, ctx_sw=ctx_sw, rows=rows,
                                   bench=bench, inds=inds, spec=spec, tolerance=tolerance, averaged=averaged,
                                   timed=staged.get("timed", ()))
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    windows = [entries[n] for n, _ in plan]
    readings = {r["indicator"]: [] for r in rows}
    ended = set()
    for n, _ in plan:
        for indicator, got in read.get(n, ()):
            outage = (indicator, got.get("cut_s"))
            if outage in ended:
                continue
            readings[indicator].append(got)
            if all(got.get("lower_bound" + suffix) is False and _number(got.get("witness_s" + suffix))
                   for suffix in ("", "_half_step")):
                ended.add(outage)
    for row in rows:
        got = readings.get(row["indicator"])
        if not got:
            continue
        before = row["status"], row.get("note") or ""       # as the averaged record left it
        holdup = inds[row["indicator"]]["quantity"] == "holdup_time"
        if holdup:
            _reconcile_hold_starts(got, row, inds[row["indicator"]], ctx, tolerance)
        row["two_stage"] = {"windows": got}
        out = [g for g in got if g.get("status") == "fail"]
        loose = [g for g in got if g.get("status") in ("pass", "fail") and not g.get("agree")]
        # The whole averaged observation must yield a reading too: good short windows cannot fill in
        # a missing observation or erase a failure with no finite value (e.g. a bus that never recovers).
        # The results page hands the row in only when the margin over both models is wide (owner 2026-12-03).
        # Nor does one that its start-up decided (spec_run._start_up_rule): it is read again from its settle.
        whole_reading = _number(row.get("value")) and not row.get("start_up")
        # a window that did not run leaves the row open, except for a reading over whole line cycles that window was too
        # short, or too early, to give (a start-up window that fails says nothing of the steady THD; 12-31 rehearsal)
        failed = [w for w in windows if "error" in w and (
            inds[row["indicator"]]["quantity"] not in WHOLE_CYCLES
            or _stretch(row, inds[row["indicator"]], ctx, spec, *w["window_s"]))]
        row["two_stage"]["complete"] = (whole_reading and not failed
                                        and all(g.get("status") == "pass" and g.get("agree") for g in got))
        at = row.get("witness_s")
        why = []
        # what keeps the row from being handed in on its windows, as tags the design log keeps whole (a note is
        # cut to design_flow.NOTE_MAX): close_out sends windows again for anything but a lone LOOSE_TAG
        tags = ["error"] if failed else []
        hold_issues = []
        if holdup:
            at, hold_issues = _assess_hold(row, got, averaged, inds[row["indicator"]], ctx)
        elif not _number(at) or any(g["window_s"][0] - 1e-9 <= at <= g["window_s"][1] + 1e-9 for g in got):
            at = None
        if _number(at):
            # the averaged reading came closest to its limit outside every window, where no switching run looked:
            # the windows are fixed before stage one, which saves the states they restart from.  The switching
            # ripple on top of that moment is unseen, so the windows do not hand the row in (12-05 supercap
            # 基本1b: averaged 0.94 A at 0.726 s, away from every event; the switching peak there is 1.14-1.18 A
            # of 1.2 A).  close_out puts a window there on the next run (extra).
            # A split peak current (bench_items, owner 2026-12-06) is no different: its one-period mean at that
            # moment is unseen at switching level too (the 12-05 supercap 1b windows read 1.01 A where the
            # averaged model read 0.94 A), and so is the ripple there; bench_items.peak_estimate extrapolates
            # an estimate for it and says so (review of #427, 二.2).
            row["two_stage"]["witness_outside_s"] = at
            row["two_stage"]["complete"] = False
            tags.append("outside")
            if row.get("period_split"):
                row["two_stage"]["peak_outside_s"] = at
            if row["status"] == "open":
                why.append(f"平均模型读数最靠近限值的时刻 {at:.6g} s {OUTSIDE}")
        if not whole_reading:
            tags.append("no_whole")
            why.append("平均模型的全程读数里含启动过程，要补填 settle 重读，开关短窗不能替代" if row.get("start_up") else
                       "平均模型的全程观察没有有效读数，开关短窗不能替代")
        late = [g for g in got if g.get("late")]
        if late:
            # the switching model was out of the band when the exit window opened: its exit is earlier, unseen.
            # close_out moves the next window before this one, over time no window has run yet, rather than
            # send the same window again (review of #429, 12-06)
            tags.append("late")
            first = min(g["window_s"][0] for g in late)
            row["two_stage"]["exit_before_s"] = first
            why.append(f"开关模型在短窗 {first:.6g} s 开窗时已出范围，掉出时刻更早：掉出窗要往前挪")
        incomplete = next((g for g in got if not g.get("late")
                           and "open" in (g.get("status"), g.get("status_half_step"))), None)
        if incomplete:
            # the same window again reads the same part of a stretch that changes: close_out sends no window for it
            tags.append("part" if all(g.get("part_only") for g in got if not g.get("late")
                                      and "open" in (g.get("status"), g.get("status_half_step"))) else "unread")
            note = (incomplete.get("note") if incomplete.get("status") == "open" else incomplete.get("note_half_step"))
            why.append(f"开关短窗 {incomplete['window_s'][0]:.6g}～{incomplete['window_s'][1]:.6g} s "
                       + (note or "未取得可判定的读数"))
        if out:
            tags.append("out")
            g = out[0]
            seen = (f"读到 {g['value']:.4g}{(' ' + g['unit']) if g.get('unit') else ''}，超出限值"
                    if _number(g.get("value")) else (g.get("note") or "超出限值").split("，")[0])
            why.append(f"开关短窗 {g['window_s'][0]:.6g}～{g['window_s'][1]:.6g} s {seen}（{len(out)} 个短窗）")
        if hold_issues:
            row["two_stage"]["complete"] = False
            tags.append("between")
            why.extend(hold_issues)
        if loose:
            tags.append(LOOSE_TAG)
            g = loose[0]
            why.append(f"开关短窗 {g['window_s'][0]:.6g}～{g['window_s'][1]:.6g} s {LOOSE}"
                       f"（{len(loose)} 个短窗）")
        # every window inside the limits at both steps and nothing else open but their disagreement (which
        # design_page.short_after_spread takes off the margin): what the results page needs to hand a wide row
        # in under 先设计后作证, as it does an ordinary switching row whose half-step check disagrees (owner
        # 2026-12-06, plan 五.2a).  Taken after every tag, so that one added on top (the gap between windows of
        # the hold-up two-stage run, #429) keeps the row from being handed in too.
        row["two_stage"]["within"] = bool(
            not set(tags) - {LOOSE_TAG}
            and all(g.get("status") == "pass" and g.get("status_half_step") == "pass" for g in got))
        if tags and not row["two_stage"]["complete"]:
            row["two_stage"]["open"] = tags
        if why:
            row["two_stage"]["issues"] = why
            if row["status"] == "pass":
                row["status"] = "open"
                row["note"] = "，".join(filter(None, [row.get("note", ""), *why, "平均模型全程读数合格，不能判定"]))
            elif row["status"] == "open":
                row["note"] = "，".join(filter(None, [row.get("note"), *why]))
        if row.get("switching_only") and before[0] != "fail":
            _read_on_windows(row, got, inds[row["indicator"]], tolerance, before)
    return {"used": True, "note": NOTE, "switching_estimate_min": staged["switching_estimate_min"],
            "averaged_estimate_min": staged.get("averaged_estimate_min"),
            "windows_estimate_min": staged["windows_estimate_min"], "averaged_outputs": staged["flipped"],
            **{k: staged[k] for k in ("averaged_max_step_s", "averaged_step_from") if k in staged},
            "window_max_step_s": h, "lead_s": lead, "windows": windows, "window_workers": workers,
            "windows_elapsed_s": round(time.monotonic() - began, 1)}


def _read_on_windows(row: dict, got: list[dict], ind: dict, tolerance: float, before: tuple[str, str]) -> None:
    """Put the worst switching window's reading on a row whose quantity only a switching model shows (README 第五节
    2g, 3f vi: the conclusion is the worst of the switching readings), with its half-step pair and its figure.  What
    the averaged model read there stays beside it as ``averaged_reading``.  An instantaneous peak the averaged model
    already read higher than every window did is left as it is: that instant had no window.

    ``before``: the row's (status, note) before its windows were put on it."""
    from .design_margin import bounds_of, show
    lower, upper = bounds_of(ind)

    def room(g):
        return min(d for v in (g.get("value"), g.get("value_half_step")) if _number(v)
                   for d in (*([v - lower] if lower is not None else []), *([upper - v] if upper is not None else [])))
    read = [g for g in got if _number(g.get("value"))]
    if not read or lower is None and upper is None or ind["quantity"] == "output_ripple":
        return              # (a ripple window starts the scope's coupling anew: design_margin._case_ripple says so)
    worst = min(read, key=room)
    if ind["quantity"] not in WHOLE_CYCLES and _number(row.get("value")) and room(row) < room(worst):
        return
    kept = row["averaged_reading"] = {k: row.pop(k) for k in ("value", "basis", "witness_s", "extrema_s", "figure", "readout",
                                                              "step_check") if k in row}
    a, b = worst["window_s"]
    if isinstance(kept.get("readout"), dict):
        row["readout"] = {**{k: kept["readout"][k] for k in ("statistic", "unit", "limits", "harmonics") if k in kept["readout"]},
                          "value": worst["value"], "window_s": [a, b], "missing": []}
    how = str(kept.get("basis") or "").rsplit("，", 1)[-1]
    row.update(value=worst["value"], basis="，".join(filter(None, [f"开关短窗 {a:.9g}～{b:.9g} s", how])),
               step_check={"value_half_step": worst.get("value_half_step"), "status_half_step": worst.get("status_half_step"),
                           "converged": bool(worst.get("agree")), "tolerance": tolerance, "window_s": [a, b],
                           **({"note": worst["step_note"]} if worst.get("step_note") else {})},
               **{k: worst[k] for k in ("witness_s", "figure") if k in worst})
    note = row.get("note") or ""
    if before[0] == "pass" and note.startswith(before[1]):
        # what the averaged record's note told of its own reading (the harmonics it counted) goes with that reading
        kept["note"], note = before[1], "，".join(filter(None, [None if worst.get("part_only") else worst.get("note"),
                                                                    note[len(before[1]):].strip("，")]))
    if _number(kept.get("value")):
        note = "，".join(filter(None, [note, f"平均模型读 {show(kept['value'], row.get('unit') or '')}，只用来找时刻"]))
    row["note"] = note


def _band_delta(sw, avg, a: float, b: float, ind: dict, begun: float | None = None,
                until: float | None = None) -> float | None:
    """The largest deviation in [a, b] between a window's switching record and the averaged record of its
    output voltage, each as it is judged (the switching one as its mean over a switching period, README
    第四节 2c), at the switching record's instants where both lie in the indicator's band, the averaged one
    interpolated to the same absolute instant.  From ``begun`` (the cut plus its recovery allowance, when the
    hold-up's observation starts) it stops at the first instant either leaves the band: the drop itself is
    the window's own hold-up reading, at both steps (review of #429, 12-06: on the way down the two models still
    in the band count in full, 0.28 V apart in the PR's own case; the drop's instant is judged apart).
    Samples before ``begun`` belong to the preceding state or to the recovery allowance.
    Nothing after ``until`` (the next event) counts: it belongs to that event's response,
    as the hold-up reading stops there too.  None: no such instant."""
    from .spec_run import SpecRunError
    lower, upper = ind["target"] - ind["tolerance"], ind["target"] + ind["tolerance"]
    try:
        ours, theirs = sw.judged("output_voltage", each=True), avg.judged("output_voltage", each=True)
    except (SpecRunError, KeyError, ValueError):
        return None
    worst = None
    for probe, ys in ours.items():
        ya = theirs.get(probe)
        if ya is None:
            continue
        for t, y in zip(sw.t, ys):
            if t < a or (begun is not None and t < begun) or t > b:
                continue
            if until is not None and t > until + 1e-12 * max(1.0, abs(until)):
                break
            k = bisect_left(avg.t, t)
            if k == len(avg.t) or t < avg.t[0]:
                continue
            if t == avg.t[k]:
                x = ya[k]
            else:
                t0, t1 = avg.t[k - 1], avg.t[k]
                x = ya[k - 1] + (ya[k] - ya[k - 1]) * (t - t0) / (t1 - t0)
            if lower <= y <= upper and lower <= x <= upper:
                worst = max(worst or 0.0, abs(y - x))
            elif begun is not None and t >= begun:
                break
    return worst


@dataclass(frozen=True)
class _HoldPeriod:
    command: float
    event: dict
    cut: float
    begun: float
    until: float
    witness: float
    average_exit: float | None
    observed: bool
    hold_start: float


def _hold_periods(row: dict, ind: dict, ctx: dict) -> list[_HoldPeriod]:
    """Associate each commanded outage with its own measured cut and the next case event."""
    from . import spec_evidence
    eps = spec_evidence.clock_tol(ctx["stop"])
    coverage = row.get("coverage") or {}
    cuts = sorted(x for x in coverage.get("events") or () if _number(x))
    readings = {r["cut_s"]: r for r in row.get("hold_observations") or ()}
    events = ctx["events"]
    periods = []
    for command, event in events:
        if event["kind"] != (ind.get("after") or "input_off"):
            continue
        until = min((t for t, _ in events if t > command + eps), default=ctx["stop"])
        cut = next((x for x in cuts if command - eps <= x < until), command)
        reading = readings.get(cut, {})
        at = reading.get("witness_s", row.get("witness_s"))
        witness = min(at, until) if _number(at) and cut <= at <= until + eps else until
        exit_at = at if reading and not reading["lower_bound"] and cut <= at <= until + eps else None
        raw_start = reading.get("begun_s")
        hold_start = raw_start if _number(raw_start) and cut - eps <= raw_start <= until + eps else cut
        periods.append(_HoldPeriod(command, event, cut, cut + (ind.get("recovery") or 0), until,
                                   witness, exit_at, "events" not in coverage or cut in cuts, hold_start))
    return periods


def _reconcile_hold_starts(got: list[dict], row: dict, ind: dict, ctx: dict, tolerance: float) -> None:
    """When a switching cut window observed its own recovery instant t_rec, time each exit window of that
    outage from that step's switching t_rec rather than the averaged run's."""
    from . import step_check
    k = ctx.get("k", 1.0)
    limit = ind.get("min")
    if not _number(limit):
        return
    periods = _hold_periods(row, ind, ctx)
    for period in periods:
        windows = [g for g in got if g.get("cut_s") == period.cut]
        cut_win = next((g for g in windows if g["window_s"][0] <= period.command <= g["window_s"][1]), None)
        if not cut_win:
            continue
        sw_starts = {
            "": cut_win.get("begun_s"),
            "_half_step": cut_win.get("begun_s_half_step"),
        }
        if not any(_number(x) and abs(x - period.hold_start) > 1e-12 for x in sw_starts.values()):
            continue
        for g in windows:
            if g is cut_win or g.get("held"):
                continue
            changed = False
            for suffix in ("", "_half_step"):
                begun = sw_starts[suffix]
                at = g.get("witness_s" + suffix)
                if not (_number(begun) and _number(at) and _number(g.get("value" + suffix))):
                    continue
                if abs(begun - period.hold_start) <= 1e-12:
                    continue
                val = max(0.0, (at - begun) * k)
                g["value" + suffix] = val
                lb = bool(g.get("lower_bound" + suffix))
                g["status" + suffix] = "pass" if val >= limit else ("open" if lb else "fail")
                changed = True
            if changed and g.get("status") in ("pass", "fail") and g.get("status_half_step") in ("pass", "fail"):
                one = {"status": g["status"], "value": g["value"], "unit": g.get("unit", "s")}
                two = {"status": g["status_half_step"], "value": g["value_half_step"], "unit": g.get("unit", "s")}
                checked = step_check.verdict(one, two, tolerance, limits={"min": limit}, statistic="min")
                g["agree"] = checked["status"] == one["status"]
                if note := checked["step_check"].get("note"):
                    g["step_note"] = note
                else:
                    g.pop("step_note", None)
            elif changed:
                g["agree"] = False
                g.pop("step_note", None)


def _observation(row: dict, ind: dict, ctx: dict) -> tuple[float | None, float]:
    """Interval responsible for the whole-run reading, also used by archived diagnostic scripts."""
    periods = _hold_periods(row, ind, ctx)
    at = row.get("witness_s")
    period = next((p for p in periods if _number(at) and p.cut <= at <= p.until), next(iter(periods), None))
    return (period.begun, period.until) if period else (None, ctx["stop"])


def _between_windows(period: _HoldPeriod, got: list[dict], avg, ind: dict) -> tuple[dict, str | None]:
    """Check uncovered averaged samples for this outage up to the earliest measured exit at either step."""
    lower, upper = ind["target"] - ind["tolerance"], ind["target"] + ind["tolerance"]
    exits = [g["witness_s" + suffix] for g in got for suffix in ("", "_half_step")
             if g.get("lower_bound" + suffix) is False and _number(g.get("witness_s" + suffix))]
    if period.average_exit is not None:
        exits.append(period.average_exit)
    end = bisect_left(avg.t, min(exits)) if exits else bisect_right(avg.t, period.until)
    covered = [g["window_s"] for g in got]
    closest = None
    for probe, ya in avg.judged("output_voltage", each=True).items():
        for j in range(bisect_left(avg.t, period.begun), end):
            t = avg.t[j]
            if any(a <= t <= b for a, b in covered):
                continue
            gap = min(ya[j] - lower, upper - ya[j])
            if closest is None or gap < closest["distance"]:
                closest = {"at_s": t, "distance": gap, "signal": probe}
    pairs = [g["delta_steps"] for g in got if "delta_steps" in g]
    if closest and any(not any(_number(steps[i]) for steps in pairs) for i in (0, 1)):
        return {}, "短窗缺少原步或半步在电压带内的模型对照，窗间余量（验收第五节 2f）核不了"
    if not pairs:
        return {}, None
    d = max(g["delta"] for g in got if _number(g.get("delta")))
    record = {"delta_max": d, "need": 2 * d, **({"closest": closest} if closest else {})}
    if closest and closest["distance"] < 2 * d:
        return record, (f"窗间 {closest['at_s']:.6g} s 平均模型离电压带只有 {closest['distance']:.4g} V，不到两倍模型偏差"
                        f"（δmax {d:.4g} V，取各短窗）：按验收第五节 2f 这一段要开关模型连续跑")
    return record, None


def _assess_hold(row, got, avg, ind, ctx):
    """Check coverage and voltage margin independently for every outage; report the limiting interval."""
    outside, records, issues = [], [], []
    periods = _hold_periods(row, ind, ctx)
    for period in periods:
        windows = [g for g in got if g["cut_s"] == period.cut]
        terminal = any(all(_number(g.get("value" + suffix)) and g.get("status" + suffix) in ("pass", "fail")
                           for suffix in ("", "_half_step")) for g in windows)
        at_witness = [g for g in windows if g["window_s"][0] - 1e-9 <= period.witness <= g["window_s"][1] + 1e-9]
        if not period.observed or not any(g["window_s"][0] <= period.command <= g["window_s"][1] for g in windows):
            outside.append(period.cut)
        elif not terminal and not at_witness:
            outside.append(period.witness)
        elif not terminal and not any(g.get("late") or "open" in (g.get("status"), g.get("status_half_step"))
                                      for g in at_witness):
            issues.append("至少一个步长的短窗在终点前仍在保持，需要连续开关记录确定掉出时刻")
        if avg is None or (not terminal and not any(_number(g.get("delta")) for g in windows)):
            continue
        record, short = _between_windows(period, windows, avg, ind)
        if record:
            records.append({"cut_s": period.cut, **record})
        if short:
            issues.append(short)
    if avg is None or not periods:
        issues.append("缺少平均模型记录或断电时刻，窗间余量（验收第五节 2f）核不了")
    stage = row["two_stage"]
    if records:
        worst = min(records, key=lambda r: r.get("closest", {}).get("distance", math.inf) - r["need"])
        stage["between"] = dict(worst)
        if len(periods) > 1:
            stage["between"]["observations"] = records
    # Mark the limiting reading with its measured type, even when the event was between samples.
    outcomes = [(g["value" + suffix], g.get("lower_bound" + suffix)) for g in got for suffix in ("", "_half_step")
                if _number(g.get("value" + suffix))]
    if _number(row.get("value")) and "lower_bound" in row:
        outcomes.append((row["value"], row["lower_bound"]))
    if outcomes and min(outcomes, key=lambda pair: (pair[0], bool(pair[1])))[1]:
        stage["lower_bound"] = True
    return next(iter(outside), None), issues


def _window_pair(waves, ind, ctx, spec, lo, hi, figure, tolerance, averaged, period=None):
    from . import spec_evidence, step_check
    eps = spec_evidence.clock_tol(ctx["stop"])
    end = min(hi, period.until) if period else hi
    if period:
        ctx = {**ctx, "events": [(period.command, period.event)], "observed_cuts": [period.cut],
               "observed_hold_starts": [period.hold_start]}
    pair = []
    for i, wave in enumerate(waves):
        reading = window_reading(ind, wave, ctx, spec, lo, end, figure=figure if i == 0 else None)
        if reading is None:
            if i == 0:
                return None
            reading = {"status": "open", "value": None}
        # Crossing the minimum in a middle window supplies a lower bound there, never a time of exit.
        if period and reading.get("lower_bound") and "witness_s" in reading:
            last_step = wave.t[-1] - wave.t[-2] if len(wave.t) > 1 else 0.0
            if end < period.until - eps or wave.t[-1] + last_step + eps < period.until:
                reading = {**reading, "held": True, "held_to_s": reading["witness_s"], "value": None}
                reading.pop("witness_s")
        pair.append(reading)
    one, two = pair
    got = {**_brief(one), "window_s": one.get("cycle_read_window_s", [lo, hi]),
           "value_half_step": two.get("value"), "status_half_step": two.get("status")}
    if ind["quantity"] in WHOLE_CYCLES:
        # the whole cycles read are counted back from the window's end: the window that was run holds more than them
        got["run_window_s"] = [lo, hi]
        for suffix, reading in (("", one), ("_half_step", two)):
            readout = reading.get("readout") or {}
            if readout.get("window_s"):
                got["window_s" + suffix] = list(readout["window_s"])
            if readout.get("cycles"):
                got["cycles" + suffix] = readout["cycles"]
    if isinstance(two.get("bench_peak"), dict):
        got["bench_peak_half_step"] = two["bench_peak"]
    if two.get("status") == "open" and two.get("note"):
        got["note_half_step"] = two["note"]
    if one.get("late") or two.get("late"):
        got["late"] = True
    if period:
        got["cut_s"] = period.cut
        for field in ("witness_s", "lower_bound", "held_to_s", "begun_s"):
            if field in two:
                got[field + "_half_step"] = two[field]
        if averaged is not None:
            exits = [r["witness_s"] for r in pair if r.get("lower_bound") is False and _number(r.get("witness_s"))]
            until = min([period.average_exit if period.average_exit is not None else period.until, *exits])
            steps = [_band_delta(w, averaged, lo, end, ind, period.begun, until) for w in waves]
            if any(x is not None for x in steps):
                got["delta"] = max(x for x in steps if x is not None)
                got["delta_steps"] = steps
    if one.get("held") or two.get("held"):
        got["agree"] = bool(one.get("held") and two.get("held"))
    elif one.get("status") in ("pass", "fail"):
        readout = one["readout"] if isinstance(one.get("readout"), dict) else {}
        checked = step_check.verdict(one, two, tolerance, scale=one.get("step_scale", 0.0),
                                     limits=readout.get("limits"), statistic=readout.get("statistic"))
        got["agree"] = checked["status"] == one["status"]
        if note := checked["step_check"].get("note"):
            got["step_note"] = note
    return got


def _stretch(row: dict, ind: dict, ctx: dict, spec: dict, a: float, b: float):
    """(what the row is read over, from when, until when) in the window [a, b]; None: that window cannot read it."""
    from . import spec_evidence
    from .spec_run import _row_window
    from .waveform_readout import AC_MIN_WINDOW
    span = _row_window(row)
    if not span or len(span) != 2:
        return None
    if scheduled := row.get("coverage", {}).get("scheduled_cycle_window_s"):
        span = [min(span[0], scheduled[0]), max(span[1], scheduled[1])]
    whole = ind["quantity"] in WHOLE_CYCLES
    if whole and spec_evidence.rule(spec, ind) is None:
        # the averaged reading's own whole cycles begin and end at its zero crossings; the switching record has its
        # own, a little beside them: it is read in what the case was asked for
        span = [ctx["settle"], ctx["stop"]]
    lo, hi = max(a, span[0]), min(b, span[1])
    if hi <= lo or whole and hi - lo < AC_MIN_WINDOW * (1 - 1e-6):
        return None
    return span, lo, hi


def _part_only(reading: dict, span, moved: list[tuple[float, float]], line: list[float]) -> str | None:
    """Why a window's reading over whole line cycles does not speak for the stretch ``span`` it is asked over; None: it
    does.  In a steady stretch any whole cycles do.  Where the operating point changes in it (``moved``) they have to be
    the ones a switching run of the whole case is read over, at both steps: the window ran over all of ``span``, or as
    many whole cycles as fit in ``span`` were read back from its end, and none of the changes was over, or under way,
    before the first of them.  Fewer weigh the operating points otherwise, or hold one of them only (a power factor at light load, left out of the 140 ms read after a load step 147 ms before
    the end, or of seven cycles where eight fit; cross-review 2026-12-31).  A stretch within a twentieth of a cycle of
    holding one more counts it: which of the two a record gives hangs on the last digits of its zero crossings.
    ``line``: the stated period of the side the quantity is read on (its measured one is looked at too)."""
    if not moved:
        return None
    run = reading["run_window_s"]

    def all_of_it(read, count):
        if run[0] <= span[0] and run[1] >= span[1]:
            return True
        if not read or not count or run[1] < span[1]:
            return False
        return all(count >= math.floor((span[1] - span[0]) / cycle + .05)
                   for cycle in [(read[1] - read[0]) / count, *line])
    reads = [(reading.get("window_s" + x), reading.get("cycles" + x)) for x in ("", "_half_step")]
    a, b = (pick([w[i] for w, _ in reads if w] or [run[i]]) for i, pick in ((0, max), (1, min)))
    if all(all_of_it(*r) for r in reads) and not any(span[0] < t <= a for move in moved for t in move):
        return None
    ends = sorted(((span[0], a), (b, span[1])), key=lambda e: e[0] - e[1])
    lacks = "、".join(f"{x:.6g}～{y:.6g} s" for n, (x, y) in enumerate(ends) if not n or y - x > min(line, default=0) / 2)
    return (f"取样区间 {span[0]:.6g}～{span[1]:.6g} s 里 {moved[0][0]:.6g} s 起有负载、输入或给定变化，开关模型实际只读到 "
            f"{a:.6g}～{b:.6g} s，缺 {lacks} 的开关模型读数：变化前后各设一个工况分别读，或这个工况整段用开关模型跑")


def _read_window(entry: dict, first: dict, twin: dict, a: float, b: float, *, case, ctx: dict, ctx_sw: dict,
                 rows: list[dict], bench: dict, inds: dict, spec: dict, tolerance: float, averaged=None, timed=()) -> list:
    """One window and its twin read for every row it covers: [(indicator, reading)]; ``entry`` gets the runs."""
    from . import model_compare
    from .spec_run import AC_READINGS, Wave
    entry.update(restart_s=first["restart_s"], lead_s=first["lead_s"], max_step_s=first["max_step_s"],
                 path=first["path"], half_step_path=twin["path"])
    if settled := model_compare.restart_check(first):
        entry["restart"] = {k: settled[k] for k in ("lead_periods", "zero_started", "settled")}
    waves = []
    for seg in (first, twin):
        w = Wave(Path(seg["path"]), bench)
        w.period_s = None if bench.get("output_bandwidth_hz") else ctx["period_s"]
        waves.append(w)
    out = []
    for row in rows:
        ind = inds[row["indicator"]]
        if ind["quantity"] not in WINDOW_QUANTITIES:
            continue
        if (stretch := _stretch(row, ind, ctx, spec, a, b)) is None:
            continue
        span, lo, hi = stretch
        whole = ind["quantity"] in WHOLE_CYCLES
        periods = [None]
        if ind["quantity"] == "holdup_time":
            periods = [p for p in _hold_periods(row, ind, ctx) if hi >= p.command and lo < p.until
                       and (p.average_exit is None or lo <= p.average_exit + 1e-9)]
        index = list(case.indicators).index(row["indicator"]) + 1
        for period in periods:
            name = f"indicator-{index}" if len(periods) == 1 else f"indicator-{index}-cut-{period.command:.12g}"
            window_ctx = ctx_sw
            if cycle_span := row.get("coverage", {}).get("cycle_window_s"):
                window_ctx = {**ctx_sw, "measured_cycle_window_s": cycle_span}
            reading = _window_pair(waves, ind, window_ctx, spec, lo, hi, Path(entry["path"]).parent / (name + ".svg"),
                                   tolerance, averaged, period)
            if reading is not None and whole and reading.get("status") == "pass" and (
                    why := _part_only(reading, span, changes(ctx, timed, *span),
                                      line_periods(ctx, (AC_READINGS[ind["quantity"]][0],)))):
                reading.update(status="open", note=why, part_only=True)
            if reading is not None:
                out.append((row["indicator"], {**reading, "restart_s": first["restart_s"]}))
    del waves
    # a window's lead-in is only there to settle the switching states: once read, a large record
    # keeps the window itself (run_budget.trim, as the batch does with a whole-run record)
    for key in ("path", "half_step_path"):
        path = Path(entry[key])
        try:
            if path.stat().st_size > KEEP_WINDOW_MB * 1024 ** 2:
                from .run_budget import trim
                kept = trim(path, [[a, b]])
                # the whole record is gone: the entry points at what is kept
                entry[key] = str(path.with_name(kept["windows_file"]))
                entry.setdefault("trimmed", []).append(key)
        except (OSError, ValueError):
            continue
    return out


def worst_figure(row: dict) -> str | None:
    """The waveform of the window whose reading set the row's margin (or of the first window read)."""
    got = (row.get("two_stage") or {}).get("windows") or []
    value = (row.get("margin") or {}).get("value")
    hit = next((g for g in got if value is not None and value in (g.get("value"), g.get("value_half_step"))), None)
    return next((g.get("figure") for g in ([hit] if hit else []) + got if g.get("figure")), None)


def window_values(row: dict) -> list[float]:
    """The switching window readings of a row (and their half-step twins), for its margin."""
    got = (row.get("two_stage") or {}).get("windows") or []
    return [v for g in got for v in (g.get("value"), g.get("value_half_step")) if _number(v)]
