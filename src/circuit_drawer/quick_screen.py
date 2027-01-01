"""Quick screening: is a design over a limit, before the whole table is run.

A batch (run_design_cases) runs every case, then again at half its steps, and only the end of that says whether a
reading holds; a spike narrower than both steps shows only when somebody reads the same moment again on a finer
one.  This tier turns that round:

1. only the named cases run, once each at the steps the batch would use, with the circuit's state saved on the way;
2. short windows are solved again at the caller's fine step from those saved states: around every event, at the end
   of the run (the steady reading window), and wherever a reading came closest to its limit;
3. the fine rows take the place of the coarse ones and the same indicators are read with the grader's own
   measurement (spec_run.judge), and their distance to the limit with design_margin.

Each reading gets one of three words and never a verdict: 超线 (outside its limit), 余量够 (inside by the design
margin, on both steps) and 待验证 (everything else, with the reason).  The half-step recheck of a batch does not run
(only a window that alone reads over the limit is halved once more, to tell a spike apart), so nothing here is
acceptance evidence: the folder holds no run record a batch could reuse and no report a results page could take.

What it does not see: an error the coarse run built up before a window (the fine rows start from its state), and
statistics over whole line cycles (frequency, THD, power factor), which it lists and never decides, and a spike
shorter than its fine step.  Those stay 待验证.
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import shutil
import tempfile
import time
from bisect import bisect_left, bisect_right
from dataclasses import replace
from pathlib import Path

from . import (background, bench_items, cycle_record, design_margin, design_spec, half_step_local, long_run, run_records,
               spec_run, spice, step_check)
from . import screen_mark
from .screen_mark import PREFIX, home, owns
from .waveform_source import run_signature

OVER, ENOUGH, OPEN = "超线", "余量够", "待验证"
STATES = (OVER, ENOUGH, OPEN)
SPAN = 20                   # a window at the end of the run or after an event: this many switching periods
LEAD = 2                    # ... and it starts this many before the event
AROUND = 10                 # a window around the instant a reading came closest to its limit: this many either side
SETTLED = 1                 # the first periods of a window, solved from the saved state, that are not used
FINE_PER_PERIOD = 1000      # the fine step when the caller gives none
SEEN_PER_PERIOD = 500       # a peak is called 余量够 only from this many fine steps a switching period on
COARSE_STEPS = 100          # a circuit that does not switch: this many of its own steps stand for a period
ROUNDS = 2                  # further windows, where a reading moved to an instant no window covers
MAX_FINE_ROWS = long_run.MAX_ROWS
MOST_CASES = 3              # cases pick() names
FOLDER = "fine"
NOTE = ("快速筛查：只跑点名的工况，原步长跑一遍，再从存下的状态用细步长重算短窗；没有整批验收所需的步长减半复核（个别超线短窗会再减半，用来辨别尖峰），只说“超线／余量够／待验证”，"
        "不判合格，也不能当验收证据；波形可以用 export_waveform_figure 出图，图上印“快速筛查，未验收”。细步长从短窗起点接着算，看不到更早阶段由粗步长累积的误差，也看不到比细步长还窄的尖峰，定稿仍要跑整张表")
# statistics a short window can stand for: its own mean is compared at the two steps
MEANS = ("mean", "rms")
# quantities and statistics read over whole line cycles: listed with their value, never called over or enough
SPECTRAL = ("frequency", "thd", "power_factor", "output_frequency", "thd_input_current", "thd_output_voltage")
# a time or a sweep has no level to compare between two steps; it is settled only where the fine rows cover it
TIMES = ("recovery_time", "holdup_time", "charge_time")


class ScreenError(ValueError):
    """The screening cannot be made as asked; the message says what to change."""


def windows_of(path) -> dict:
    """Which stretches of a case's record were solved again at the fine step ({} when the report does not say)."""
    folder = home(path)
    try:
        cases = json.loads((folder / "screen.json").read_text(encoding="utf-8"))["cases"]
        case = next(c for c in cases if c["id"] == Path(path).parent.name)
        return {"step_s": case["step_s"], "fine_step_s": case["fine_step_s"], "fine_windows_s": case["fine_windows_s"]}
    except (AttributeError, OSError, ValueError, KeyError, TypeError, StopIteration):
        return {}


def refuse(path, what: str) -> None:
    if owns(path):
        raise ScreenError(f"{what}不收快速筛查的波形：它没有整批验收所需的步长减半复核，短窗是接在原步长记录上的。"
                          "改用整张表跑过的记录（run_design_cases 不带 screen）")


# ---------------------------------------------------------------- the windows
def unit_of(ctx: dict, tr: dict) -> float:
    """The length the windows are counted in: a switching period, or a hundred steps of a circuit without one."""
    return ctx.get("period_s") or COARSE_STEPS * tr["max_step"]


def merged(spans, stop: float, gap: float) -> list[list[float]]:
    out: list[list[float]] = []
    for a, b in sorted((max(0.0, a), min(stop, b)) for a, b in spans):
        if b <= a:
            continue
        if out and a <= out[-1][1] + gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def planned(ctx: dict, unit: float, extra=()) -> list[list[float]]:
    """The windows known before anything runs: each event, the end of the run, and the instants asked for."""
    stop = ctx["stop"]
    spans = [(te - LEAD * unit, te + SPAN * unit) for te, _ in ctx.get("events", ()) if te < stop]
    spans.append((stop - SPAN * unit, stop))
    spans += _around([t for t in extra if 0 <= t <= stop], unit)
    return merged(spans, stop, LEAD * unit)


def fine_of(ctx: dict, tr: dict, fine_step: float | None) -> tuple[float, bool]:
    """(the fine step of a case, whether it is the one asked for): the caller's, else a thousandth of a period, but
    at most half of the finest step the run takes itself.  A reading is only ever compared with a second solution of
    its own: a run already as fine as the step asked for, compared with itself, agreed with itself to 0 V while a
    spike lay between its rows (review of #529)."""
    asked = fine_step or unit_of(ctx, tr) / FINE_PER_PERIOD
    own = min(tr["step"], tr["max_step"], *(tr[k] for k in ("fine_step", "fine_max_step") if tr.get(k)))
    return (asked, True) if asked <= own / 2 * (1 + 1e-9) else (own / 2, False)


def staged_fine(ctx: dict, windows, h: float, fine_step: float | None) -> float:
    """The step of the second run of a two-stage case's windows, at most half the first one's.  Without a step
    named: a thousandth of a period, or as near to it as the row limit lets windows that long."""
    fine = fine_step or max(unit_of(ctx, {"max_step": h}) / FINE_PER_PERIOD, _rows(windows, 1.0) / MAX_FINE_ROWS)
    return min(fine, h / 2)


def step_wanted(row: dict, ctx: dict, fine: float) -> float | None:
    """The fine step a reading needs before it can be called 余量够, where ``fine`` is too coarse for it: a peak of
    a switching circuit.  A commutation spike shorter than both steps lies between the rows of both runs, which then
    agree (review of #529: 4 and 2 us agreed to 0.02 mV on a ripple 0.1 us read 0.35 V higher).  None: fine
    enough, or a reading no single instant decides (a mean, a period average)."""
    period = ctx.get("period_s")
    if not period or fine <= period / SEEN_PER_PERIOD * (1 + 1e-9):
        return None
    averaged = row.get("period_average_s") or row.get("split_basis") == "period_mean"
    at_instants = row.get("quantity") == "output_ripple" or _instants(row) and not averaged
    return period / FINE_PER_PERIOD if at_instants else None


def _around(instants, unit: float) -> list[tuple]:
    return [(t - AROUND * unit, t + AROUND * unit) for t in instants]


def _rows(windows, fine: float) -> float:
    return sum(b - a for a, b in windows) / fine


def _grid_at(tr: dict, t: float) -> float:
    """The record step of the run at ``t``."""
    return tr["fine_step"] if tr.get("fine_start") and t >= tr["fine_start"] - 1e-9 * tr["stop"] else tr["step"]


def fine_parts(tr: dict, ts: float | None, saved: list, a: float, b: float, fine: float, unit: float):
    """(saved state to start from, the parts before the rows that count, their first instant, the fine parts, the
    window's end).  Before the rows that count come the run's own steps up to the window and its first ``SETTLED``
    periods at the fine step: the first edges after a restart are not those of the running circuit, and a peak
    there would send the next window after it.  The fine step is the largest whole fraction of the record step not
    above ``fine``: the window then ends on the record's grid and, with a sampled controller, on its samples."""
    eps = 1e-12 * tr["stop"]
    for checkpoint in [*reversed([c for c in saved if 0 < c["t"] <= a + eps]), None]:
        start = checkpoint["t"] if checkpoint else 0.0
        try:
            lead, turn = long_run.lead_plan(tr, ts, start, max(a, start))
            break
        except long_run.LimitError as exc:
            error = exc
    else:
        raise error
    grid = _grid_at(tr, turn)
    h = grid / max(1, math.ceil(grid / fine - 1e-6))
    n = min(math.ceil((b - turn) / h - 1e-6), math.floor((tr["stop"] - turn) / h + 1e-6))
    end = tr["stop"] if tr["stop"] - (turn + n * h) < 0.5 * h else turn + n * h
    first = turn
    if turn > 0:
        whole = long_run._grid(h, ts)
        first = turn + math.ceil(SETTLED * unit / whole - 1e-6) * whole
    if end - first < h * (1 - 1e-6):
        raise long_run.LimitError(f"{turn:g}～{end:g} s 的短窗比接续后要让过的一个开关周期还短")
    samples = bool(ts) and (end - turn) / ts > 1

    def split(x, y):
        return long_run._split([(x, y, h, h)], ts, samples, rows=long_run.MAX_ROWS) if y > x else []
    return checkpoint, lead + split(turn, first), first, split(first, end), end


def overlay(record: Path, columns: list[str], windows: list[tuple]) -> None:
    """The record with the rows of each window (start, end, segments), in order, in place of its own."""
    left = sorted(windows, key=lambda w: w[0])
    with record.open(encoding="utf-8-sig", newline="") as source:
        header = source.readline()
        if next(csv.reader([header])) != columns:
            raise spice.SpiceError("细步长短窗的通道和原记录不同，无法拼接")
        with spice.waveform_output(record.with_name("waveforms.next.csv")) as out:
            out.write(header)
            writer = csv.writer(out)
            pending = None                              # a row of the record read past a window's start
            for start, end, segments in left:
                tol = segments[0][2] * 1e-3
                whole = not segments[0][4]              # the first segment holds its own first row (it starts at 0)
                previous = -math.inf
                while line := pending or source.readline():
                    pending = None
                    t = float(line.split(",", 1)[0])
                    if t > start + tol or whole and t > start - tol:
                        pending = line
                        break
                    out.write(line)
                    previous = t
                spice.write_segments(writer, columns, segments, previous)
                while line := pending or source.readline():
                    pending = None
                    if float(line.split(",", 1)[0]) > end + tol:
                        pending = line
                        break
            if pending:
                out.write(pending)
            shutil.copyfileobj(source, out, 1 << 20)
    os.replace(record.with_name("waveforms.next.csv"), record)


# ---------------------------------------------------------------- the readings
def _instants(row: dict) -> list[float]:
    """Where a reading came closest to its limit; empty for a statistic over a window."""
    if (row.get("readout") or {}).get("statistic") in MEANS:
        return []
    found = row.get("extrema_s") or [row.get("witness_s")]
    return [t for t in found if design_margin._number(t)]


def _covered(t: float, windows) -> bool:
    """Whether the rows at ``t`` were solved at the fine step."""
    return any(a <= t <= b * (1 + 1e-12) for a, b in windows)


def targets(rows: list[dict], windows) -> list[float]:
    """Instants the readings rest on that no window covers yet."""
    wanted = []
    for row in rows:
        found = _instants(row)
        if (peak := row.get("bench_peak")) and design_margin._number(peak.get("witness_s")):
            found.append(peak["witness_s"])
        wanted += [t for t in found if not _covered(t, windows)]
    return wanted


def _judged(rows: list[dict], spec: dict) -> list[dict]:
    """Copies of the rows with their margin."""
    asked = [dict(r) for r in rows]
    design_margin.annotate_cases({"results": asked}, spec)
    return asked


def doubted(rows: list[dict], spec: dict) -> list[dict]:
    """The rows only the fine step reads over the limit, each at an instant it solved.  A spike the run stepped over
    reads so, and so does one still narrower than the fine step, whose one sample stands for a whole step: the fine
    step halved once more tells them apart (``_finer``)."""
    before = {r["indicator"]: r for r in _judged([r["_first"] for r in rows if r.get("_first")], spec)}
    return [r for r, seen in zip(rows, _judged(rows, spec)) if seen["margin"]["class"] == "over"
            and (at := _instants(r)) and all(_covered(t, r["_windows"]) for t in at)
            and r["indicator"] in before and before[r["indicator"]]["margin"]["class"] != "over"]


def unsettled(rows: list[dict], spec: dict) -> list[dict]:
    """The rows whose worst instant no window covers and which another window there could settle.  In a steady state
    the worst of many like periods moves about by next to nothing: when the two steps agree elsewhere in the reading
    window to well within what is left (drift), the row is decided as it is."""
    return [r for r in _judged(rows, spec) if not all(_covered(t, r["_windows"]) for t in _instants(r))
            and classify(r, r["_first"], r["_moved"], r["_windows"])[0] == OPEN
            and r["margin"]["class"] in ("over", "wide")]


def _columns(row: dict, quantity: str, w) -> list:
    """The traces a row was read on, as it was judged."""
    names = [n for n in (row.get("readout") or {}).get("channels") or {}]
    if not names:
        probe = (w.bench.get("probes") or {}).get("output_voltage" if quantity == "output_ripple" else quantity) or []
        names = [probe] if isinstance(probe, str) else list(probe)
    average = bool(row.get("period_average_s")) or row.get("split_basis") == "period_mean"
    out = []
    for name in names:
        try:
            if average:
                column = w.period_mean(w.resolve(w.columns, name))
                out.append([-v for v in column] if name.startswith("-") else column)
            else:
                out.append(w.column(name))
        except spec_run.SpecRunError:
            continue            # a trace worked out from others (a load current from its resistor)
    return out


def drift(row: dict, quantity: str, coarse, fine, windows, unit: float) -> float | None:
    """How far the two steps disagree on a row's own trace inside the fine windows of its reading window, in the
    unit of the reading: its mean or RMS there, its peak-to-peak, or its extremes.  None: nothing to compare."""
    span = spec_run._row_window(row)
    if not span or quantity in TIMES:
        return None
    statistic = (row.get("readout") or {}).get("statistic")
    if statistic in SPECTRAL:
        return None             # a reading of whole line cycles stays open (spectral)
    worst = None
    pairs = list(zip(_columns(row, quantity, coarse), _columns(row, quantity, fine)))
    for a, b in windows:
        lo, hi = max(a, span[0]), min(b, span[1])
        if hi - lo < 5 * unit:
            continue
        for yc, yf in pairs:
            seen = []
            for w, y in ((coarse, yc), (fine, yf)):
                i0, i1 = bisect_left(w.t, lo), bisect_right(w.t, hi) - 1
                if i1 <= i0:
                    return worst
                part = list(y[i0:i1 + 1])
                if statistic == "mean":
                    seen.append([spec_run._mean(w.t, y, i0, i1)])
                elif statistic == "rms":
                    seen.append([math.sqrt(spec_run._mean(w.t[i0:i1 + 1], [v * v for v in part], 0, i1 - i0))])
                elif quantity == "output_ripple":
                    seen.append([max(part) - min(part)])
                else:
                    seen.append([min(part), max(part)])
            moved = max(abs(x - y) for x, y in zip(*seen))
            if statistic == "rms" and seen[0][0] > 0 and design_margin._number(row.get("value")):
                moved *= max(1.0, abs(row["value"]) / seen[0][0])       # a piece of a line cycle: by its share
            worst = max(worst or 0.0, moved)
    return worst


def spectral(row: dict) -> bool:
    """A frequency, a THD or a power factor: read over whole line cycles, which a screening does not settle either
    way, however much of the record its windows cover."""
    return row["quantity"] in SPECTRAL or (row.get("readout") or {}).get("statistic") in SPECTRAL


def _whole_cycles(row: dict) -> tuple[str, str]:
    said = row["margin"].get("text") or design_margin.text(row["margin"], row.get("unit", "")) or row.get("note") or ""
    return OPEN, f"{said}。频率、THD 和功率因数要整段工频周期来读，快速筛查只列读数、不下结论，留给整张表".lstrip("。")


def classify(row: dict, first: dict | None, moved: float | None, windows) -> tuple[str, str]:
    """(超线 / 余量够 / 待验证, why) of a row read on the record with its fine windows (``row``, with its margin)
    and on the coarse record before them (``first``).  ``moved``: drift()."""
    margin, unit_text = row["margin"], row.get("unit", "")
    said, note = margin.get("text") or design_margin.text(margin, unit_text), row.get("note") or ""
    cls, status, quantity = margin["class"], row.get("status"), row["quantity"]
    if row.get("transient_rule"):
        return OPEN, "，".join(row["transient_rule"]["issues"])
    if row.get("switching_only") and cls != "over" and status != "fail":
        return OPEN, f"{row['switching_only']}只认开关模型，这个工况是平均模型，看不出余量：换开关模型再筛"
    if row.get("start_up") and status == "open":
        return OPEN, said + ("。" + note if note else "")
    if status == "fail" and row.get("value") is None:
        return OVER, note or row.get("basis") or "整段都没有满足要求"
    if cls in ("unread", "implausible"):
        return OPEN, "。".join(dict.fromkeys(t for t in (
            said if cls == "implausible" or margin.get("text") else "", note or row.get("basis")) if t)) or said
    if status == "open" and quantity not in ("output_ripple", "efficiency"):
        return OPEN, note or said
    at = _instants(row)
    solved = bool(at) and all(_covered(t, windows) for t in at)
    other = (first or {}).get("value")
    if solved and design_margin._number(other):
        moved = abs(row["value"] - other)
    apart = "" if moved is None else f"原步长和细步长相差 {design_margin.show(moved, unit_text)}"
    if cls == "over":
        if "_finer" in row and (row["_finer"] is None or row["_finer"] >= abs(margin["margin"])):
            return OPEN, (said + "；只有细步长读到超出，" + (
                f"细步长再减半，这一段的读数又差 {design_margin.show(row['_finer'], unit_text)}，不比超出的少：尖峰比细步长还窄"
                if row["_finer"] is not None else "细步长再减半没有核成") + "。换更细的 fine_step 再筛，先别按它改设计")
        if solved or moved is not None and moved < abs(margin["margin"]) or quantity == "efficiency":
            again = f"；细步长再减半只差 {design_margin.show(row['_finer'], unit_text)}" if "_finer" in row else ""
            return OVER, said + (f"（{apart}{again}）" if apart else "")
        return OPEN, said + "；这个读数出在原步长的一段，" + (f"{apart}，不比超出的少" if apart else "细步长没有核到") + "，先别按它改设计"
    if cls == "thin":
        return OPEN, said
    if moved is None:
        return OPEN, said + "；但读数靠整段波形或出在细步长没核到的时刻，短窗核不了步长影响，留给整张表的步长减半复核"
    if moved > margin["margin"]:
        return OPEN, said + f"；但{apart}，比剩下的余量还大：读数没稳住，换更细的 fine_step 再筛"
    if row.get("_wanted_step"):
        return OPEN, said + f"。{apart}；{_too_coarse(row)}"
    return ENOUGH, said + f"。{apart}"


def _too_coarse(row: dict) -> str:
    return (f"但细步长比开关周期的 1/{SEEN_PER_PERIOD} 还粗，换流尖峰可能整个落在两行之间，两档步长都看不到："
            f"fine_step 取 {row['_wanted_step']:.2g} s 再筛")


def _staged(row: dict) -> tuple[str, str]:
    """The same for a row of a case run in two stages: an averaged whole and switching windows, each window read
    at the batch's window step and at the fine one (two_stage.run_windows, twin_step)."""
    margin, got = row["margin"], row.get("two_stage") or {}
    said, windows = margin.get("text") or design_margin.text(margin, row.get("unit", "")), got.get("windows") or []
    out = [g for g in windows if "fail" in (g.get("status"), g.get("status_half_step"))]
    if out:
        a, b = out[0]["window_s"]
        return OVER, f"{said}（开关短窗 {a:.6g}～{b:.6g} s）"
    if not windows:
        return OPEN, "没有开关短窗读到这一项，只有平均模型的读数。" + said
    if margin["class"] == "wide" and got.get("within"):
        return (OPEN, f"{said}。{_too_coarse(row)}") if row.get("_wanted_step") else (ENOUGH, said)
    if margin["class"] == "over":
        return OPEN, said + "；超出的是平均模型的读数，开关短窗里没有超"
    return OPEN, "，".join([said, *(got.get("issues") or [])])


# ---------------------------------------------------------------- one case
def _prepare(case, layout, bench, spec, inds, profile, base_dir, extra=()):
    lay, ctx = spec_run.apply_case(layout, bench, case.values, spec, check_rows=False)
    ctx["screening"] = True         # THD and power factor are left to the whole table: no window is made long for them
    deck, staged, marks, _ = spec_run.prepare_case(lay, ctx, case, inds, profile, base_dir, extra=extra)
    return lay, ctx, deck, staged, marks


def _refuse_rows(rows: float, windows, fine: float) -> None:
    if rows > MAX_FINE_ROWS:
        wide = _nice(sum(b - a for a, b in windows) / MAX_FINE_ROWS)
        raise ScreenError(f"fine_step {fine:g} s 太细：这个工况的短窗共 {sum(b - a for a, b in windows):g} s，要 {rows:,.0f} 行，"
                          f"一次最多 {MAX_FINE_ROWS:,} 行；fine_step 至少 {wide:g} s")


def _nice(x: float) -> float:
    """``x`` rounded up to two digits."""
    scale = 10 ** (math.floor(math.log10(x)) - 1)
    return float(f"{math.ceil(x / scale * (1 - 1e-9)) * scale:.2g}")


def _screen_case(case, layout, bench, spec, inds, *, profile, base_dir, engine, out, timeout, should_stop, fine_step,
                 extra) -> tuple[dict, list[dict]]:
    """(the case's record, its rows with ``state`` and ``why``)."""
    since = time.monotonic()
    lay, ctx, deck, staged, marks = _prepare(case, layout, bench, spec, inds, profile, base_dir, extra)
    stage = out / case.id
    stage.mkdir(parents=True, exist_ok=True)
    (stage / "circuit.json").write_text(json.dumps(lay.to_dict(), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if marks is not None:
        return _screen_staged(case, bench, spec, inds, ctx, staged, marks, stage, base_dir=base_dir, engine=engine,
                              timeout=timeout, should_stop=should_stop, fine_step=fine_step, since=since)
    tr, ts = half_step_local.transient_of(deck)
    unit, (fine, asked) = unit_of(ctx, tr), fine_of(ctx, tr, fine_step)
    windows = planned(ctx, unit, extra)
    if asked:
        _refuse_rows(_rows(windows, fine), windows, fine)
    began = time.monotonic()
    info, rows = spec_run._case_rows(case, lay, ctx, deck, engine, stage, timeout, should_stop, bench, inds, spec,
                                     marks=[a for a, _ in windows], deadline=spec_run.case_end(deck, timeout, since))
    record = {"ran_s": round(time.monotonic() - began, 1), "step_s": tr["step"], "max_step_s": tr["max_step"]}
    first = {r["indicator"]: r for r in rows}
    coarse = spec_run._case_wave(stage, ctx, bench)
    wave, solved, said = coarse, [], []          # said: what the solver changed in the short windows to get through

    def compare(read):
        """What a row is classified by, beside its reading."""
        for row in read:
            quantity = inds[row["indicator"]]["quantity"]
            row.update(quantity=quantity, _first=first.get(row["indicator"]), _windows=solved,
                       _wanted_step=step_wanted({**row, "quantity": quantity}, ctx, fine),
                       _moved=drift(row, quantity, coarse, wave, solved, unit) if solved else None)

    tr = long_run.ran_with(tr, long_run.ran_max_step(deck.notes, stage / "parts.json"))
    fine, asked = fine_of(ctx, tr, fine_step)               # the run may have had to take smaller steps than planned
    saved = long_run.load_checkpoints(stage / "checkpoints.json")
    began = time.monotonic()
    try:
        # the coarse run has said by now where its readings came closest to their limits
        wanted = [*windows, *_around(targets(rows, windows), unit)]
        for turn in range(1, ROUNDS + 2):
            wanted = merged(wanted, ctx["stop"], LEAD * unit)
            room = MAX_FINE_ROWS - _rows(solved, fine)
            while wanted and _rows(wanted, fine) > room:
                wanted.pop()                            # what no window covers is said on its row
            if not wanted:
                break
            pieces = []
            for n, (a, b) in enumerate(wanted, 1):
                background.report("case", id=case.id, screen_window=n, screen_windows=len(wanted), window_s=[a, b])
                pieces.append(_solve(lay, profile, base_dir, tr, ts, saved, a, b, fine, unit, engine,
                                     stage / FOLDER / f"{turn}-{n}", timeout, should_stop, said))
            overlay(stage / "waveforms.csv", deck.columns, pieces)
            shutil.rmtree(stage / FOLDER, ignore_errors=True)
            solved = sorted([*solved, *([a, b] for a, b, _ in pieces)])
            wave = spec_run._case_wave(stage, ctx, bench)
            info, rows = spec_run._read_case(case, ctx, deck, stage, bench, inds, spec, w=wave)
            compare(rows)
            wanted = _around(targets(unsettled(rows, spec), solved), unit)
        for row in doubted(rows, spec):
            row["_finer"], apart = None, []
            for n, (a, b) in enumerate(merged(_around(_instants(row), unit), ctx["stop"], LEAD * unit), 1):
                folder = stage / FOLDER / f"half-{n}"
                start, end, segments = _solve(lay, profile, base_dir, tr, ts, saved, a, b, fine / 2, unit, engine,
                                              folder, timeout, should_stop, said)
                twin = _short_wave(folder / "twin.csv", deck.columns, segments, wave)
                # a mean over a period is whole from the second period of the short record on
                apart.append(drift(row, row["quantity"], wave, twin, [[start + unit if start else start, end]], unit))
            if apart and None not in apart:
                row["_finer"] = max(apart)
            shutil.rmtree(stage / FOLDER, ignore_errors=True)
    except (spice.SpiceError, long_run.LimitError, spec_run.SpecRunError, OSError) as exc:
        if isinstance(exc, (spice.SpiceCancelled, spice.RunBudgetError)):
            raise
        # the coarse readings stand; no row can be called 余量够 without the fine step
        record["fine_error"] = spice.brief(exc, 300)
    shutil.rmtree(stage / FOLDER, ignore_errors=True)
    record.update(fine_step_s=fine, fine_windows_s=[[a, b] for a, b in solved], fine_s=round(time.monotonic() - began, 1))
    if not asked:
        record["note"] = (f"原步长已和 fine_step 差不多细，短窗改用原步长的一半 {fine:g} s 重算" if fine_step else
                          f"原步长已和开关周期的千分之一差不多细，短窗用原步长的一半 {fine:g} s 重算")
    if not solved:
        compare(rows)
    if solved:
        info["end_moved"] = _end_moved(info, coarse, wave, solved, unit)
    record.update({k: info[k] for k in ("model", "notes", "output_voltage_end") if k in info}, waveforms=info["waveforms"])
    if said:
        record["notes"] = [*record.get("notes", []), *dict.fromkeys("细步长短窗：" + note for note in said)]
    return {**record, "_info": info}, rows


def _solve(lay, profile, base_dir, tr, ts, saved, a, b, fine, unit, engine, folder, timeout, should_stop, said) -> tuple:
    """(start, end, the segments) of one window at the fine step; ``said`` takes the notes of what was run again.

    Each window is a run of its own, with a total wait of its own from here on: ``timeout``, or twice the table's."""
    since = time.monotonic()
    checkpoint, lead, start, tail, end = fine_parts(tr, ts, saved, a, b, fine, unit)
    folder.mkdir(parents=True, exist_ok=True)
    # a deck of its own: no cycle recording, and transient.trtol follows the switching edges in the whole window
    deck = replace(spec_run._deck(lay, profile, base_dir), read_from=start)
    resume = {"state": checkpoint["state"], "previous_s": checkpoint["previous_s"]} if checkpoint else None
    segments = long_run.run(deck, engine, folder, timeout or spec_run.CASE_TIMEOUT, should_stop, parts=lead + tail,
                            resume=resume, loosen=True, budget_s=(total := step_check.total_wait(deck.limits["timeout_s"])),
                            deadline=spice.first_end(spice.ends_after(timeout, since), spice.ends_after(total, since)))
    said += spice.rerun_notes(deck.notes)
    return start, end, segments[len(lead):]


def _short_wave(path: Path, columns: list[str], segments, like):
    """The rows of one window as a record of their own, read as ``like`` is."""
    with spice.waveform_output(path) as out:
        writer = csv.writer(out)
        writer.writerow(columns)
        spice.write_segments(writer, columns, segments)
    wave = spec_run.Wave(path, like.bench)
    wave.period_s = like.period_s
    return wave


def _end_moved(info: dict, coarse, fine, windows, unit: float) -> float | None:
    """How far the end-of-run output voltage a sweep compares moved between the two steps."""
    row = {"readout": {"statistic": "mean"}, "window_s": info.get("voltage_window_s"), "value": info.get("output_voltage_end")}
    return drift(row, "output_voltage", coarse, fine, windows, unit) if info.get("voltage_window_s") else None


def _publish(stage: Path, deck, table: dict, profile, base_dir) -> None:
    """What two_stage.publish leaves beside the averaged record for the windows, each paper saying from its first
    moment that a screening made it: a backup of the folder made while the windows run must not hold the solver's."""
    record = stage / "waveforms.csv"
    screen_mark.write_running(record, run_signature(deck))
    recording = None
    if deck.cycle_edges or long_run.STREAM_CYCLE_ROWS.get():
        recording = {"edges": cycle_record.recipe(deck), "signature": cycle_record.recording_signature(deck)}
    with tempfile.TemporaryDirectory() as aside:
        if (parts := stage / "parts.json").is_file():
            shutil.copyfile(parts, Path(aside) / parts.name)
        context = half_step_local.save_context(Path(aside) / record.name, table, profile,
                                               None if base_dir is None else str(base_dir), None, notes=deck.notes,
                                               cycle_recording=recording)
        screen_mark.write_paper(stage / context.name, json.loads(context.read_text(encoding="utf-8")))
    if (saved := stage / "checkpoints.json").is_file():
        shutil.copyfile(saved, stage / "waveforms.checkpoints.json")


def _screen_staged(case, bench, spec, inds, ctx, staged, marks, stage, *, base_dir, engine, timeout, should_stop,
                   fine_step, since) -> tuple[dict, list[dict]]:
    from . import two_stage
    lay, deck, averaged = staged.pop("layout"), staged.pop("deck"), staged.pop("ctx")
    began = time.monotonic()
    info, rows = spec_run._case_rows(case, lay, averaged, deck, engine, stage, timeout, should_stop, bench, inds, spec,
                                     marks=marks, deadline=spec_run.case_end(deck, timeout, since))
    ran = round(time.monotonic() - began, 1)
    _publish(stage, deck, staged["table"], staged.pop("profile"), base_dir)
    h = staged["window_max_step_s"]
    windows = staged["windows"]
    fine = staged_fine(ctx, windows, h, fine_step)
    _refuse_rows(_rows(windows, fine), windows, fine)
    done = two_stage.run_windows(stage, staged, case, ctx, rows, bench=bench, inds=inds, spec=spec, engine=engine,
                                 tolerance=step_check.DEFAULT_TOLERANCE, should_stop=should_stop, twin_step=fine,
                                 timeout=timeout)
    for row in rows:
        row["quantity"] = inds[row["indicator"]]["quantity"]
        row["_wanted_step"] = step_wanted(row, ctx, fine)
    return {"ran_s": ran, "two_stage": True, "step_s": h, "max_step_s": h, "fine_step_s": fine,
            "averaged_max_step_s": staged["averaged_max_step_s"], "fine_windows_s": [w["window_s"] for w in done["windows"]],
            "window_errors": [w["error"] for w in done["windows"] if "error" in w],
            "fine_s": done["windows_elapsed_s"], "model": "switching", "waveforms": info["waveforms"], "_info": info}, rows


# ---------------------------------------------------------------- the screening
def _sweeps(spec, all_cases, done: dict, inds: dict) -> list[dict]:
    """The regulation rows of the cases run: read twice, the second time with every end voltage moved by what the
    fine step changed, in the direction that widens the difference."""
    rows = []
    for ind in spec["indicators"]:
        if not design_spec.QUANTITIES[ind["quantity"]].sweep:
            continue
        cases = [c for c in all_cases if ind["id"] in c.indicators]
        ran = [done[c.id] for c in cases if c.id in done]
        if not ran:
            continue
        infos = [{**done[c.id]["_info"], "id": c.id, "values": c.values} for c in cases if "_info" in done.get(c.id, {})]
        row = {"indicator": ind["id"], "case": ",".join(r["id"] for r in infos), "quantity": ind["quantity"]}
        missing = [c.id for c in cases if c.id not in {r["id"] for r in infos}]
        if missing:
            row.update(spec_run._verdict(None, None, "", "", note=f"调整率要各扫描工况一起比，还缺 {'、'.join(missing)}"))
        else:
            row.update(spec_run._regulation(ind, infos, spec))
            moved = [r.get("end_moved") for r in infos]
            if None not in moved and row.get("denominator_v") and "channels" not in row:
                row["_moved"] = 2 * max(moved) / row["denominator_v"]
        rows.append(row)
    return rows


def _finish(rows: list[dict], spec: dict, inds: dict, table: dict) -> list[dict]:
    """The rows the caller reads, from the measured ones."""
    report = {"results": rows}
    design_margin.annotate_cases(report, spec, table)
    bench_items.annotate(report, spec)
    said = {r["id"]: r for r in design_spec.plan(spec)}
    out = []
    for row in rows:
        margin, unit = row["margin"], row.get("unit", "")
        if spectral(row):
            state, why = _whole_cycles(row)
        elif row.get("two_stage"):
            state, why = _staged(row)
        else:
            state, why = classify(row, row.get("_first"), row.get("_moved"), row.get("_windows") or [])
        entry = {"indicator": row["indicator"], "case": row["case"], "state": state, "why": why,
                 "label": said[row["indicator"]]["label"], "target": said[row["indicator"]]["target"],
                 "value": row.get("value"), "unit": unit, "value_text": spec_run._fmt(row.get("value"), unit)}
        first = (row.get("_first") or {}).get("value")
        if margin.get("shown") and design_margin._number(margin.get("value")) and design_margin._number(margin.get("raw")):
            # the steady part's scope reading is what the limit is held against: it stands in the reading column, the
            # raw one beside it (a 0.1087 V in the column and a graded 0.0858 V in the reason: rehearsal of 2026-12-30)
            entry.update(value=margin["value"], raw_value=margin["raw"], value_text=margin["shown"])
            settled = ((row.get("_first") or {}).get("readout") or {}).get("scope_settled") or {}
            first = (settled.get("bound") or {}).get("value")
        if design_margin._number(first) and row["_first"] is not row:
            entry["value_at_run_step"] = first
        for key in ("witness_s", "extrema_s", "figure"):
            if row.get(key) is not None:
                entry[key] = row[key]
        if window := spec_run._row_window(row):
            entry["window_s"] = list(window)
        if design_margin._number(margin.get("margin")):
            entry.update(margin=margin["margin"], needed=margin["needed"])
        if state == OVER or margin["class"] == "thin":
            entry["knobs"] = design_margin.knobs(row["quantity"], margin.get("side"))
        bench = row.get("bench") if isinstance(row.get("bench"), dict) else {}
        if bench.get("kind") == "ripple_peak" and design_margin._number(bench.get("value")):
            # the peak with its switching ripple is a bench reading: an estimate beside the row, now at the fine step
            entry["peak"] = {"value": bench["value"], "unit": unit, "witness_s": bench.get("witness_s"),
                             "text": (bench.get("margin") or {}).get("text", ""), "note": "含开关纹波的瞬时峰值，实测项，只作估算"}
        out.append(entry)
    order = {iid: n for n, iid in enumerate(inds)}
    return sorted(out, key=lambda r: (order[r["indicator"]], r["case"]))


def next_step(rows: list[dict], failed: list[str], unrun: list[str]) -> str:
    over, left = [r for r in rows if r["state"] == OVER], [r for r in rows if r["state"] == OPEN]

    def named(items):
        return "、".join(dict.fromkeys(f"{r['indicator']}（{r['case']}）" for r in items))
    if over:
        return (f"{len(over)} 项超线：{named(over)}。按 knobs 改一个参数，用同样的 cases 和 fine_step 再筛一遍；"
                "先不要交整张表")
    if failed:
        return f"工况 {'、'.join(failed)} 没跑成：按它的 error 改好再筛"
    if left:
        return (f"{len(left)} 项待验证：{named(left)}。逐项看 why：余量不够的先改参数再筛，步长没稳住的换更细的 fine_step，"
                "短窗核不了的留给整张表")
    return ("点名的工况都留够了余量：现在交整张表（run_design_cases，不带 screen）做正式判读"
            + (f"，其余工况 {'、'.join(unrun)} 还没跑过" if unrun else ""))


def _table(rows: list[dict]) -> list[str]:
    return ["| 指标 | 名称 | 工况 | 要求 | 读数 | 筛查 | 说明 |", "|---|---|---|---|---|---|---|",
            *(f"| {r['indicator']} | {r['label']} | {r['case']} | {r['target']} | {r['value_text']} | {r['state']} | "
              f"{r['why'].replace('|', '／')} |" for r in rows)]


def _selection(layout, spec, bench, cases) -> tuple:
    if not isinstance(cases, list) or not cases or not all(isinstance(c, str) for c in cases):
        raise ScreenError("快速筛查只跑点名的工况：写 cases=[工况编号]")
    return spec_run.preflight_cases(layout, spec, bench, cases)


def check_fine(fine_step) -> float | None:
    if fine_step is None:
        return None
    if type(fine_step) not in (int, float) or not math.isfinite(fine_step) or not 0 < fine_step < 1:
        raise ScreenError("fine_step 写成细步长的秒数，例如 1e-8")
    return float(fine_step)


def run(layout, spec: dict, out_dir, cases: list[str], *, fine_step: float | None = None, windows_at: dict | None = None,
        base_dir=None, profile=None, bench=None, ngspice=None, timeout=None, should_stop=None) -> dict:
    """Screen the named cases; see the module text.  ``windows_at``: {case id: [instants s]} for more windows."""
    fine_step = check_fine(fine_step)
    layout, bench, all_cases, chosen, inds = _selection(layout, spec, bench, cases)
    engine = spice.executable(ngspice)
    if not engine:
        raise ScreenError("未找到 ngspice，请在 API 与仿真设置中指定程序")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    began, done, rows = time.monotonic(), {}, []
    for number, case in enumerate(chosen, 1):
        background.report("case", id=case.id, number=number, of=len(chosen))
        token = long_run.STREAM_CYCLE_ROWS.set(bool(cycle_record.rules_for(case, inds, spec)))
        looking = run_records.LOOKING.set(True)             # no batch may read a run of this one as its own
        try:
            record, read = _screen_case(case, layout, bench, spec, inds, profile=profile, base_dir=base_dir, engine=engine,
                                        out=out, timeout=timeout, should_stop=should_stop, fine_step=fine_step,
                                        extra=(windows_at or {}).get(case.id, ()))
            done[case.id] = {"id": case.id, "values": case.values, "ok": True, **record}
            rows += read
        except ScreenError:
            raise
        except (spice.SpiceError, spec_run.SpecRunError, OSError, ValueError) as exc:
            if isinstance(exc, spice.SpiceCancelled):
                raise
            done[case.id] = {"id": case.id, "ok": False, "error": spice.brief(exc, 400)}
            rows += [{"indicator": iid, "case": case.id, "quantity": inds[iid]["quantity"],
                      **spec_run._verdict(None, None, "", "", note="仿真没跑成：" + done[case.id]["error"])}
                     for iid in case.indicators if not design_spec.QUANTITIES[inds[iid]["quantity"]].sweep]
        finally:
            long_run.STREAM_CYCLE_ROWS.reset(token)
            run_records.LOOKING.reset(looking)
            screen_mark.mark(out / case.id)         # now: a screening stopped at a later case is not finished below
    rows += _sweeps(spec, all_cases, done, inds)
    read = _finish(rows, spec, inds, layout.to_dict())
    unrun = [c.id for c in all_cases if c.id not in done]
    failed = [r["id"] for r in done.values() if not r["ok"]]
    result = {"tier": "quick_screen", "note": NOTE, "title": spec.get("title", ""), "cases": [
        {k: v for k, v in r.items() if not k.startswith("_")} for r in done.values()],
        "readings": read, "counts": {s: sum(r["state"] == s for r in read) for s in STATES}, "unrun_cases": unrun,
        "elapsed_s": round(time.monotonic() - began, 1)}
    result["next_step"] = {"note": next_step(read, failed, unrun)}
    _trim(result, out)
    screen_mark.mark(out)
    counts = "，".join(f"{s} {n} 项" for s, n in result["counts"].items())
    (out / "screen.json").write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (out / "screen.md").write_text("\n".join(
        [f"# 快速筛查　{result['title']}".rstrip(), "", NOTE + "。", "", counts + "。", "", *_table(read), "",
         result["next_step"]["note"] + "。"]) + "\n", encoding="utf-8")
    result["files"] = [str(out / n) for n in ("screen.json", "screen.md")]
    return result


def _trim(result: dict, out: Path) -> None:
    """A record above the keep limit keeps only its fine windows and an overview (run_budget.trim)."""
    from . import run_budget
    limit = run_budget.budgets()["keep_full_mb"] * 1024 ** 2
    for case in result["cases"]:
        path = Path(case.get("waveforms") or "")
        if not case.get("fine_windows_s") or not path.is_file() or path.stat().st_size <= limit:
            continue
        kept = run_budget.trim(path, case["fine_windows_s"])
        case.pop("waveforms")
        case["waveform_windows"] = str(path.with_name(kept["windows_file"]))
        case["waveform_overview"] = str(path.with_name(kept["overview_file"]))


def preview(layout, spec: dict, cases: list[str], *, fine_step: float | None = None, windows_at: dict | None = None,
            base_dir=None, profile=None, bench=None, ngspice=None, trial=True) -> dict:
    """What run() would do for each case and about how long, without running it (a short trial aside)."""
    from . import run_budget, run_cost
    fine_step = check_fine(fine_step)
    layout, bench, _, chosen, inds = _selection(layout, spec, bench, cases)
    engine = spice.executable(ngspice) if trial else None
    trials, rows = run_cost.Trials(engine) if engine else None, []
    for case in chosen:
        row = {"id": case.id}
        token = long_run.STREAM_CYCLE_ROWS.set(bool(cycle_record.rules_for(case, inds, spec)))
        try:
            more = (windows_at or {}).get(case.id, ())
            _, ctx, deck, staged, marks = _prepare(case, layout, bench, spec, inds, profile, base_dir, more)
            if marks is not None:
                h = staged["window_max_step_s"]
                windows, whole = staged["windows"], staged["deck"]
                fine, asked = staged_fine(ctx, windows, h, fine_step), True
                share = _rows(windows, h) + _rows(windows, fine)
                row["two_stage"] = True
            else:
                tr, _ = half_step_local.transient_of(deck)
                (fine, asked), whole = fine_of(ctx, tr, fine_step), deck
                windows = planned(ctx, unit_of(ctx, tr), more)
                share = _rows(windows, fine)
            if asked:
                _refuse_rows(_rows(windows, fine), windows, fine)
            paces, basis = run_cost.pace_of(whole, trials)
            minutes = sum(n / p for n, p in zip(run_budget.stretches(whole), paces)) / 60
            fine_minutes = share / (run_cost.pace_of(deck, trials)[0] if marks is not None else paces)[-1] / 60
            row.update(fine_step_s=fine, fine_windows_s=windows, fine_rows=round(_rows(windows, fine)),
                       estimate_min=run_cost._round(minutes + fine_minutes),
                       estimate_parts_min={"run": run_cost._round(minutes), "windows": run_cost._round(fine_minutes)},
                       estimate_from=basis)
        except ScreenError:
            raise
        except (spice.SpiceError, spec_run.SpecRunError, OSError, ValueError) as exc:
            row["error"] = spice.brief(exc, 300)
        finally:
            long_run.STREAM_CYCLE_ROWS.reset(token)
        rows.append(row)
    known = [r["estimate_min"] for r in rows if "estimate_min" in r]
    return {"tier": "quick_screen", "preview": True, "note": NOTE, "cases": rows, "estimate_min": round(sum(known), 1),
            "text": (f"快速筛查 {len(rows)} 个工况，估计共 {run_cost._about(sum(known))}；读数最紧的时刻若不在上面的短窗里，还会各补一小段。"
                     "这是预览，没有跑工况")}


# ---------------------------------------------------------------- which cases first
# words a designer uses for a quantity in a sentence about its margin, beside its own label and the indicator's id
WORDS = {"output_ripple": ("纹波", "ripple"), "recovery_time": ("恢复", "recovery"), "holdup_time": ("保持时间", "掉电保持", "holdup"),
         "input_current": ("输入电流", "冲击", "浪涌", "inrush"), "storage_current": ("储能电流", "充电电流", "放电电流"),
         "storage_voltage": ("储能电压", "电容组电压", "充满电压"), "charge_time": ("充电时间",), "efficiency": ("效率", "efficiency"),
         "output_voltage": ("输出电压", "母线", "稳压精度", "过冲", "跌落"), "output_current": ("输出电流",),
         "load_regulation": ("负载调整率",), "line_regulation": ("电压调整率", "线性调整率"), "power_factor": ("功率因数",),
         "thd_input_current": ("输入电流 THD", "输入 THD"), "thd_output_voltage": ("输出电压 THD", "输出 THD"),
         "output_frequency": ("频率",)}
# what a coarse step hides most, first: used when no sentence names an indicator
BLIND = ("output_ripple", "recovery_time", "holdup_time", "input_current", "storage_current", "output_voltage")


def _named(sentence: str, spec: dict) -> list[str]:
    """The indicators a sentence speaks of: by id, else by the words of their quantity."""
    text = sentence.lower()
    ids = [i["id"] for i in spec["indicators"] if len(i["id"]) > 1 and i["id"].lower() in text]
    if ids:
        return ids
    kinds = {i["quantity"] for i in spec["indicators"]}
    words = {w.lower(): q for q in kinds
             for w in (re.sub("（.*?）", "", design_spec.QUANTITIES[q].label), *WORDS.get(q, ()))}
    said = set()
    # the longest first, each taken out of the sentence: 输出电压纹波 names the ripple, not the output voltage as well
    for word in sorted(words, key=len, reverse=True):
        if word in text:
            said.add(words[word])
            text = text.replace(word, " ")
    return [i["id"] for i in spec["indicators"] if i["quantity"] in said]


def pick(spec: dict, tightest: list[str] | None = None, most: int = MOST_CASES) -> dict:
    """Which cases to screen first: {"cases", "indicators", "why"}.  The items the plan page calls tightest
    (``tightest``, its sentences) are covered with as few cases as possible, the heaviest load and then the lowest
    input voltage first; without such a sentence, the quantities a coarse step hides most."""
    cases = design_spec.cases(spec)
    named, wanted_cases = [], set()
    for sentence in tightest or []:
        named += [i for i in _named(sentence, spec) if i not in named]
        wanted_cases |= {c.id for c in cases if c.id in sentence}
    if said := bool(named):
        why = "方案页写的最紧几项"
    else:
        for quantity in BLIND:
            named += [i["id"] for i in spec["indicators"] if i["quantity"] == quantity]
        why = "方案页没有点到指标，按粗步长最容易漏的几类先筛"
    kinds = {i["id"]: i["quantity"] for i in spec["indicators"]}
    named = [i for i in named if not design_spec.QUANTITIES[kinds[i]].sweep] or list(kinds)
    left, chosen = set(named), []

    def rank(case):
        def value(key, default):
            got = case.values.get(key, default)
            return got if design_margin._number(got) else default
        kinds_left = {kinds[i] for i in left & set(case.indicators)}
        return (case.id in wanted_cases, len(kinds_left), len(left & set(case.indicators)),
                value("output_current", 0.0), -value("input_voltage", 0.0))
    while left and len(chosen) < most:
        best = max((c for c in cases if c.id not in chosen), key=rank, default=None)
        if best is None or not left & set(best.indicators):
            break
        chosen.append(best.id)
        # where no sentence named the items, one case of a kind of reading is enough for a first look
        seen = set() if said else {kinds[i] for i in best.indicators}
        left = {i for i in left if i not in best.indicators and kinds[i] not in seen}
    chosen = chosen or [c.id for c in cases[:1]]
    return {"cases": chosen, "indicators": [i for i in named if any(i in c.indicators for c in cases if c.id in chosen)],
            "why": why}


def suggest(table: dict, spec: dict, tightest: list[str] | None = None) -> dict:
    """pick() with the fine step for this circuit: the arguments of the first screening."""
    from .evidence import _switching_hz
    got = pick(spec, tightest)
    fs = _switching_hz(table)
    arguments = {"screen": True, "cases": got["cases"]}
    step = ""
    if fs:
        arguments["fine_step"] = float(f"{1 / fs / FINE_PER_PERIOD:.1g}")
        step = f"，fine_step 取开关周期的千分之一左右 {arguments['fine_step']:g} s"
    return {"arguments": arguments, "indicators": got["indicators"],
            "text": f"先筛 {'、'.join(got['cases'])}（{got['why']}：{'、'.join(got['indicators'])}）{step}"}
