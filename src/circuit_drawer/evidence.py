"""The evidence each judged reading needs under the frozen acceptance rules, found or made in one place.

The acceptance tables (docs/acceptance/) judge a reading only with its evidence:

1. the reading itself on the original time axis, with its half-step recheck (rule 4.2b);
2. for a steady item, three consecutive windows before the reading that agree within a tenth of the
   allowance (rule 4.1b), and, when a pure wait was shortened, the early-reading error E (rule 4.1c.iv);
3. for a reading of an averaged model, the deviation delta from the switching model of the same design
   on the same state, added on the unfavourable side (rule 4.3a; model_compare.py).

An outside model reading the table by itself tends to stop at the first piece and report "undecided".
This module checks every piece for each item, says which ones are missing and the exact call that makes
each, and (``run``) makes the missing ones.  It never changes a limit, a window or a statistic: the
caller passes the item's reading as it reads the frozen table, and every verdict is the reading's own.
"""
from __future__ import annotations

import html
import json
import math
from pathlib import Path

MIN_WINDOW_S = 20e-3          # rule 4.1b: a steady window is not shorter than 20 ms
ONE_SIDED_GATE = 0.1          # rule 4.1b (2026-11-28): a one-sided limit's gate is a tenth of the reading's margin
TWO_SIDED_GATE = 0.1          # rule 4.1b: a tenth of the allowance (half the band)
SVG_POINTS = 3000             # points drawn per trace in an overlay figure
FOREGROUND_S = 600.0          # longest a foreground plan_evidence(run=true) waits in total
RULES = "docs/acceptance/README.md 第四节"


class EvidenceError(ValueError):
    pass


def _num(x) -> bool:
    return type(x) in (int, float) and math.isfinite(x)


def gate_of(minimum, maximum, gate=None, reading=None) -> tuple[float, str]:
    """The steady gate of rule 4.1b and how it was found.

    Two-sided limits: a tenth of the allowance.  One-sided limits (revised 2026-11-28 by the owner):
    a tenth of the distance from the reading to the limit; ``reading`` is {channel: value} (samples:
    (min, max)) of the latest window, and the channel nearest its limit sets the gate.  A fixed 0.2 %
    of the limit was smaller than a switching THD's own window-to-window scatter (7.7e-5 at 0.3 %
    against a 2 % limit), so such an item could never be called steady."""
    if gate is not None:
        if not _num(gate) or gate <= 0:
            raise EvidenceError("gate 须为正数")
        return float(gate), f"给定门槛 {gate:g}"
    if minimum is not None and maximum is not None:
        g = (maximum - minimum) / 2 * TWO_SIDED_GATE
        return g, f"双侧界限 {minimum:g}～{maximum:g}：允差 {(maximum - minimum) / 2:g} 的十分之一 = {g:.6g}"
    limit = maximum if maximum is not None else minimum
    if limit is None:
        raise EvidenceError("判稳需要限值（minimum / maximum）或直接给 gate")
    if not reading:
        raise EvidenceError("单侧界限的判稳门槛按读数到界限的距离取，需要读数")
    margins = {}
    for ch, v in reading.items():
        if isinstance(v, (tuple, list)):
            v = v[1] if maximum is not None else v[0]
        if not _num(v):
            continue
        margins[ch] = (limit - v) if maximum is not None else (v - limit)
    if not margins:
        raise EvidenceError("单侧界限的判稳门槛按读数到界限的距离取，读数无效")
    ch = min(margins, key=margins.get)
    if margins[ch] <= 0:
        return 0.0, f"单侧界限 {limit:g}：{ch} 读数已到界限或界外，余量为 0，判不了稳"
    g = margins[ch] * ONE_SIDED_GATE
    return g, (f"单侧界限 {limit:g}：读数到界限的距离 {margins[ch]:.6g}（{ch}，最近窗口）的十分之一 = {g:.6g}"
               "（README 第四节 1b，2026-11-28 修订）")


def _unit_of(wave, signals, unit):
    from .waveforms import column_defaults
    if unit is not None:
        return unit
    return column_defaults(wave.resolve(wave.columns, signals[0]))["unit"]


def _load(path: Path, signals, cycle_signal=None, *, base: Path | None = None):
    """A record's channels.  ``base``: the record a half-step rerun or a switching segment was made from
    (the circuit, and with it the switching period of a period_avg: channel, is looked up there)."""
    from . import spec_run
    wave = spec_run.Wave(path, {}, signals=[*signals, *([cycle_signal] if cycle_signal else [])])
    wave.period_from = base
    return wave


def _read(wave, signals, statistic, window, *, unit, frequency_hz=None, cycle_signal=None, harmonics=None,
          minimum=None, maximum=None, figure=None):
    from . import waveform_readout
    return waveform_readout.measure(wave.t, {s: wave.column(s) for s in signals}, statistic, list(window), unit=unit,
                                    minimum=minimum, maximum=maximum, frequency_hz=frequency_hz,
                                    reference=wave.column(cycle_signal) if cycle_signal else None,
                                    harmonics=harmonics, figure=figure)


def _values(wave, signals, statistic, window, **kw) -> dict:
    """{channel: value} of a reading without limits (samples reads min and max)."""
    if statistic == "samples":
        lo = _read(wave, signals, "min", window, **kw)["channels"]
        hi = _read(wave, signals, "max", window, **kw)["channels"]
        return {s: (lo[s]["value"], hi[s]["value"]) for s in lo}
    out = _read(wave, signals, statistic, window, **kw)
    return {s: c.get("value") for s, c in out.get("channels", {}).items()}


def _default_window(context_table, frequency_hz, statistic=None) -> float:
    """Shortest rule-4.1b window: >= 20 ms, whole fundamental cycles, else whole switching periods.

    A whole-cycle statistic (RMS, frequency, THD, PF) is compared as it is read: the AC problem's
    sampling window is whole measured cycles and at least 100 ms, and over two 60 Hz cycles the
    reader may find no second same-direction crossing on a line, so those windows hold 100 ms."""
    from .waveform_readout import AC_MIN_WINDOW, CYCLE_STATISTICS
    if frequency_hz:
        least = AC_MIN_WINDOW if statistic in CYCLE_STATISTICS else MIN_WINDOW_S
        return math.ceil(least * frequency_hz - 1e-9) / frequency_hz
    fs = _switching_hz(context_table)
    if fs:
        return math.ceil(MIN_WINDOW_S * fs - 1e-9) / fs
    return MIN_WINDOW_S


def _switching_hz(table) -> float | None:
    from .spice import SpiceError, number
    comps = ((table or {}).get("simulation") or {}).get("components") or {}
    freqs = []
    for c in comps.values():
        if isinstance(c, dict) and c.get("frequency") is not None:
            try:
                freqs.append(number(c["frequency"], "frequency"))
            except SpiceError:
                pass
    return max(freqs) if freqs else None


def _context_table(path: Path):
    from . import half_step_local
    try:
        return half_step_local._context(path, trimmed=True)["table"]
    except half_step_local.RecheckError:
        return None


def origin(path: Path) -> tuple[dict | None, float | None]:
    """(the circuit a record was simulated from, its switching frequency), None where not known.

    A record simulate_candidate made has its circuit next to it.  A switching segment of
    compare_models (run-.../model_compare/s.../switching.csv) has none: its compare.json names the
    averaged record it was restarted from and that record's checksum.  The segment is bound to the run
    two folders up only when that checksum is the run's own; the frequency is then the one the segment
    was simulated with, and the circuit (its bench, for the measuring points) is the run's."""
    from . import model_compare
    path = Path(path)
    table = _context_table(path)
    if table is not None:
        if model_kind(path)[0] == "average":
            return table, None
        return table, _switching_hz(table)
    try:
        record = json.loads(path.with_name(model_compare.RECORD).read_text(encoding="utf-8"))
        if record.get("kind") != "model_compare" or record.get("csv") != path.name:
            return None, None
        base = path.parent.parent.parent / record["base_csv"]
        sha = json.loads(base.with_suffix(base.suffix + ".source.json").read_text(encoding="utf-8"))["sha256"]
        if path.parent.parent.name != model_compare.FOLDER or record["base_sha256"] != sha:
            return None, None
        fs = record.get("switching_hz")
    except (OSError, ValueError, KeyError, TypeError):
        return None, None
    table = _context_table(base)
    fs = float(fs) if type(fs) in (int, float) and math.isfinite(fs) and fs > 0 else _switching_hz(table)
    return table, fs


def model_kind(path: Path) -> tuple[str, list[str]]:
    """("average" | "mixed" | "switching" | "unknown", the averaged closed_loop outputs) of the run behind a CSV.

    A design one of whose legs is always averaged (the line-frequency leg of a totem-pole PFC commutates once per
    half cycle; control_loops.py keeps it averaged in both models) is "switching" when its other legs switch: that
    leg is not counted (model_compare.line_legs).  "mixed" has legs that switch and a PWM leg that is averaged: the
    ripple, dead time and distortion of that leg are missing from the record, so it passes nothing an averaged one
    does not (rule 4.3a and 第五节 2g; a front stage left averaged under a switching inverter read half the THD,
    cross-review 2026-12-31).  The averaged legs are named."""
    from . import half_step_local
    from .closed_loop import output_model
    from .model_compare import line_legs
    table = _context_table(path)
    if table is None:
        return "unknown", []
    outputs = (((table or {}).get("closed_loop") or {}).get("outputs") or {})
    line = set(line_legs(table, half_step_local._context(path, trimmed=True).get("base_dir")))
    models = {b: output_model(cfg) for b, cfg in outputs.items() if isinstance(cfg, dict) and b not in line}
    averaged = [b for b, m in models.items() if m == "average"]
    if not averaged:
        return "switching", []
    return ("mixed" if any(m == "switching" for m in models.values()) else "average"), averaged


# ---- rule 4.1b: three windows ------------------------------------------------------------
def three_windows(wave, signals, statistic, end_s, length, limits, tier="engineering", **kw) -> dict:
    """The three consecutive windows ending at ``end_s``, each channel's readings and the largest spread.

    ``limits`` is (minimum, maximum, gate).  Tier 1 (第五节 2i): each channel is steady when its three
    readings lie on the same side of the limits and their spread is under a tenth of that channel's
    own distance to the limit (step_check.agree); the reported gate is the smallest channel's.  Tier 2
    (and a given ``gate``): :func:`gate_of`, a one-sided gate following the latest window's reading."""
    wins = [[end_s - (3 - k) * length, end_s - (2 - k) * length] for k in range(3)]
    if wins[0][0] < wave.t[0] - 1e-12 or end_s > wave.t[-1] + 1e-12:
        return {"windows_s": wins, "covered": False}
    values = [_values(wave, signals, statistic, w, **kw) for w in wins]
    spread, neighbour = {}, {}
    channels = [ch for ch in values[0] if all(ch in v for v in values)]
    lost = sorted({ch for v in values for ch in v} - set(channels)) or (
        [] if channels else list(signals))
    if lost:
        return {"windows_s": wins, "covered": False, "note": f"通道 {', '.join(lost)} 在某个窗口读不出数"}
    for ch in channels:
        seq = [v[ch] for v in values]
        if statistic == "samples":
            parts = [[x[0] for x in seq], [x[1] for x in seq]]
        else:
            parts = [seq]
        if any(x is None for p in parts for x in p):
            return {"windows_s": wins, "covered": False, "note": f"通道 {ch} 在某个窗口读不出数"}
        spread[ch] = max(max(p) - min(p) for p in parts)
        neighbour[ch] = max(abs(b - a) for p in parts for a, b in zip(p, p[1:]))
    worst = max(spread, key=spread.get)
    base = {"windows_s": wins, "covered": True, "readings": [{ch: v[ch] for ch in v} for v in values],
            "spread": spread, "largest_spread": spread[worst], "worst_channel": worst,
            "largest_neighbour_change": max(neighbour.values())}
    minimum, maximum, given = limits
    if tier == "engineering" and given is None and (minimum is not None or maximum is not None):
        from .step_check import agree, agree_text
        gates, steady, notes = {}, True, []
        for ch in channels:
            seq = [v[ch] for v in values]
            parts = [[x[0] for x in seq], [x[1] for x in seq]] if statistic == "samples" else [seq]
            for p in parts:
                got = agree(p, minimum, maximum)
                if got is None:
                    steady = False
                    notes.append(f"{ch} 读不出可比的读数")
                    continue
                gates[ch] = min(gates.get(ch, math.inf), got["needed"] if got["same_side"] else 0.0)
                if not got["agree"]:
                    steady = False
                    notes.append(f"{ch}：{agree_text(got)}")
        gate = min(gates.values(), default=0.0)
        tight = min(gates, key=gates.get) if gates else worst
        basis = ("一档统一判法（第五节 2i）：每一路三个窗口的读数在界限同一侧，差距小于该路离界限距离的十分之一；"
                 f"最紧的一路 {tight} 门槛 {gate:.6g}")
        return {**base, "gate": gate, "gate_basis": basis, "steady": steady, "rule": "engineering",
                **({"not_steady": notes} if notes else {})}
    gate, basis = gate_of(*limits, reading={ch: values[-1][ch] for ch in channels})
    return {**base, "gate": gate, "gate_basis": basis, "steady": spread[worst] < gate}


def check_steady(path: Path, signals, statistic, before_s, *, minimum=None, maximum=None, gate=None,
                 window_s=None, frequency_hz=None, cycle_signal=None, harmonics=None, unit=None,
                 wait_s=None, tier="engineering") -> dict:
    """Rule 4.1b on a record: is it steady by ``before_s`` (the reading window's start)?

    ``tier``: "engineering" judges the three windows by 第五节 2i (step_check.agree), "strict" by
    4.1b's gate as written."""
    if statistic in ("ripple_vpp",):
        raise EvidenceError("纹波按 10 ms 连续记录判，不按三窗判稳；判稳请用纹波所在电压的 mean")
    if gate is None and minimum is None and maximum is None:
        gate_of(minimum, maximum, gate)          # says what is missing
    limits = (minimum, maximum, gate)
    wave = _load(path, signals, cycle_signal)
    table = _context_table(path)
    length = window_s or _default_window(table, frequency_hz, statistic)
    if not _num(length) or length < MIN_WINDOW_S * (1 - 1e-9):
        raise EvidenceError("判稳窗口不短于 20 ms（规则 4.1b）")
    kw = dict(unit=_unit_of(wave, signals, unit), frequency_hz=frequency_hz, cycle_signal=cycle_signal,
              harmonics=harmonics)
    out = {"rule": RULES + " 1b", "window_s": length, "before_s": before_s,
           "statistic": statistic, "record_s": [wave.t[0], wave.t[-1]]}
    here = three_windows(wave, signals, statistic, before_s, length, limits, tier, **kw)
    out["at_reading"] = here
    if here.get("covered"):
        out.update(gate=here["gate"], gate_basis=here["gate_basis"])
    g = here.get("gate")
    if here.get("covered") and here["steady"]:
        out.update(status="steady", steady_since_s=before_s,
                   note=f"读数窗口前三个 {length * 1e3:.6g} ms 窗口两两最大差 {here['largest_spread']:.6g}"
                        f" < 门槛 {g:.6g}：从 {before_s:.9g} s 起判为稳定")
        if wait_s:
            e = here["largest_neighbour_change"] * wait_s / length
            out["early_reading"] = {"rule": RULES + " 1c.iv", "wait_s": wait_s, "E": e,
                                    "formula": f"E = {here['largest_neighbour_change']:.6g} × {wait_s:g} s ÷ "
                                               f"{length:g} s = {e:.6g}",
                                    "below_gate": e < g}
        return out
    # not steady (or not covered) there: the earliest end in the record where it is
    end, found = before_s, None
    while end + length <= wave.t[-1] + 1e-12:
        end += length
        later = three_windows(wave, signals, statistic, end, length, limits, tier, **kw)
        if later.get("covered") and later["steady"]:
            found = later
            break
    if not here.get("covered"):
        out.update(status="open", note=f"读数窗口前的记录不够三个 {length * 1e3:.6g} ms 窗口"
                   f"（记录覆盖 {wave.t[0]:.9g}～{wave.t[-1]:.9g} s）")
    else:
        out.update(status="not_steady",
                   note=f"读数窗口前三个窗口两两最大差 {here['largest_spread']:.6g}（{here['worst_channel']}）"
                        f" ≥ 门槛 {g:.6g}，还不能判为稳定")
    if found:
        out["earliest_steady_s"] = found["windows_s"][-1][1]
        out["next_step"] = (f"这份记录到 {out['earliest_steady_s']:.9g} s 才稳定：读数窗口须从这之后开始"
                            "（窗口长度照原文）；记录不够长就把仿真延长后再读")
    else:
        out["next_step"] = (f"整份记录（到 {wave.t[-1]:.9g} s）里找不到连续三个 {length * 1e3:.6g} ms 窗口差小于门槛的地方："
                            "把仿真延长，或检查是否有持续的低频振荡（那是设计问题，不是证据问题）")
    return out


# ---- rule 4.3a: averaged against switching -------------------------------------------------
def _unsteady_hint(side: dict, gate: float) -> str:
    """What to do when one model is not steady before the comparison window.

    Readings that move one way are still settling: a longer run before the window helps.  Readings
    that swing both ways are the statistic's own window-to-window scatter (a switching THD moves by a
    few per cent as the carrier slides against the fundamental): waiting longer does not help."""
    seq = side.get("readings") or []
    if len(seq) != 3:
        return ""
    over = [ch for ch, sp in (side.get("spread") or {}).items() if sp >= gate]
    swinging = []
    for ch in over:
        a, b, c = (r.get(ch) for r in seq)
        if not all(isinstance(v, (int, float)) for v in (a, b, c)):
            return ""
        if (b - a) * (c - b) <= 0:
            swinging.append(ch)
    if not over:
        return ""
    if not swinging:
        return "。超门槛的通道三个窗口读数都单向变化，还在收敛：加大 lead_s 让这边先多跑一段再比"
    return (f"。{'、'.join(swinging)} 三个窗口读数来回摆动、不是单向收敛，是这个统计量本身逐窗的起伏大于门槛，"
            f"加长前段多半也不会变；按 README 第四节 1b 现行门槛（{gate:.6g}）这一项判不了稳，"
            "需要验收表所有者决定，工具不改门槛")


def _overlay(path: Path, traces: list[tuple[str, list, list, str]], window, limits, title: str) -> None:
    """A small SVG of two records over the compared window, limits dashed."""
    a, b = window
    pts, lo, hi = [], math.inf, -math.inf
    from bisect import bisect_left, bisect_right
    for label, t, y, colour in traces:
        i, j = bisect_left(t, a), bisect_right(t, b)
        tt, yy = t[i:j], y[i:j]
        if len(tt) > SVG_POINTS:
            # min / max per bin keeps the ripple's envelope
            n = SVG_POINTS // 2
            size = len(tt) / n
            keep = []
            for k in range(n):
                s, e = int(k * size), max(int((k + 1) * size), int(k * size) + 1)
                seg = range(s, min(e, len(tt)))
                m1 = min(seg, key=lambda q: yy[q])
                m2 = max(seg, key=lambda q: yy[q])
                keep.extend(sorted({m1, m2}))
            tt, yy = [tt[q] for q in keep], [yy[q] for q in keep]
        pts.append((label, tt, yy, colour))
        if yy:
            lo, hi = min(lo, min(yy)), max(hi, max(yy))
    for v in limits:
        if v is not None:
            lo, hi = min(lo, v), max(hi, v)
    if not math.isfinite(lo):
        return
    pad = (hi - lo) * 0.08 or abs(hi) * 0.01 or 1.0
    lo, hi = lo - pad, hi + pad
    w, h, ml, mr, mt, mb = 760, 360, 70, 20, 30, 40

    def x(t):
        return ml + (t - a) / (b - a) * (w - ml - mr)

    def yv(v):
        return mt + (hi - v) / (hi - lo) * (h - mt - mb)

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" font-family="sans-serif" font-size="12">',
           f'<rect width="{w}" height="{h}" fill="white"/>',
           f'<text x="{ml}" y="18">{html.escape(title)}</text>',
           f'<rect x="{ml}" y="{mt}" width="{w - ml - mr}" height="{h - mt - mb}" fill="none" stroke="#888"/>']
    for v in limits:
        if v is not None:
            out.append(f'<line x1="{ml}" x2="{w - mr}" y1="{yv(v):.2f}" y2="{yv(v):.2f}" stroke="#c00" stroke-dasharray="6 4"/>'
                       f'<text x="{w - mr - 4}" y="{yv(v) - 4:.2f}" text-anchor="end" fill="#c00">界限 {v:g}</text>')
    for k, (label, tt, yy, colour) in reversed(list(enumerate(pts))):
        if tt:
            d = " ".join(f"{x(t):.2f},{yv(v):.2f}" for t, v in zip(tt, yy))
            out.append(f'<polyline fill="none" stroke="{colour}" stroke-width="1" points="{d}"/>')
        out.append(f'<text x="{ml + 8}" y="{mt + 16 + 15 * k}" fill="{colour}">{html.escape(label)}</text>')
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        out.append(f'<text x="{ml - 6}" y="{yv(v) + 4:.2f}" text-anchor="end">{v:.6g}</text>')
    out.append(f'<text x="{ml}" y="{h - 12}">{a:.9g} s</text><text x="{w - mr}" y="{h - 12}" text-anchor="end">{b:.9g} s</text>')
    out.append("</svg>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out), encoding="utf-8")


def compare_readings(base: Path, segment: dict, signals, statistic, window, *, minimum=None, maximum=None,
                     frequency_hz=None, cycle_signal=None, harmonics=None, unit=None, steady=None,
                     figure_dir: Path | None = None, tier: str = "engineering") -> dict:
    """delta of one reading between the averaged record and its switching segment, and the verdict with delta."""
    from . import model_compare
    avg = _load(base, signals, cycle_signal)
    sw = _load(Path(segment["path"]), signals, cycle_signal, base=base)
    kw = dict(unit=_unit_of(avg, signals, unit), frequency_hz=frequency_hz, cycle_signal=cycle_signal,
              harmonics=harmonics)
    reads = {}
    for name, wave in (("averaged", avg), ("switching", sw)):
        if statistic == "samples":
            lo = _read(wave, signals, "min", window, **kw)
            hi = _read(wave, signals, "max", window, **kw)
            reads[name] = {"channels": {s: {"value": lo["channels"][s]["value"],
                                            "extremes": [lo["channels"][s]["value"], hi["channels"][s]["value"]]}
                                        for s in lo["channels"]}, "missing": lo["missing"] + hi["missing"]}
        else:
            reads[name] = _read(wave, signals, statistic, window, **kw)
    missing = [f"{n}：{m}" for n, r in reads.items() for m in r.get("missing", []) if "100 ms" not in m]
    rows = model_compare.delta(reads["averaged"], reads["switching"], statistic)
    out = {"rule": RULES + " 3a", "window_s": list(window), "statistic": statistic, "channels": rows,
           "restart_s": segment["restart_s"], "lead_s": segment.get("lead_s"),
           "switching_path": segment["path"], "switching_max_step_s": segment["max_step_s"],
           "switching_record_step_s": segment["record_step_s"], "switched_outputs": segment["switched_outputs"],
           "limits": [minimum, maximum], "notes": list(segment.get("notes", []))}
    restart = model_compare.restart_check(segment)
    if restart:
        out["restart"] = restart        # read before a spike in this window is taken for the circuit's own
    if steady:
        limits = (minimum, maximum, steady.get("gate"))
        if limits == (None, None, None):
            gate_of(*limits)                     # says what is missing
        length = steady["window_s"]
        sides = {n: three_windows(w, signals, statistic, window[0], length, limits, tier, **kw)
                 for n, w in (("averaged", avg), ("switching", sw))}
        out["steady"] = {"window_s": length, **sides}
        for n, s in sides.items():
            if not s.get("covered"):
                missing.append(f"{n} 记录在对照窗口前不够三个判稳窗口")
            elif not s["steady"]:
                missing.append(f"{n} 在对照窗口前没有按规则 1b 稳定（最大差 {s['largest_spread']:.6g} ≥ 门槛 {s['gate']:.6g}）"
                               + _unsteady_hint(s, s["gate"]))
    if not rows:
        missing.append("两边读不出同一个通道的数")
    if missing:
        out.update(status="open", missing=missing)
        return out
    limited = minimum is not None or maximum is not None
    if limited:
        verdict = model_compare.judge(rows, statistic, minimum, maximum)
        worst = verdict["worst_channel"]
        out["worst_channel"] = worst
        sw_bad = any(_outside(r, statistic, minimum, maximum, "switching") for r in rows.values())
        avg_bad = any(_outside(r, statistic, minimum, maximum, "averaged") for r in rows.values())
        if verdict["status"] == "pass":
            out["status"] = "pass"
            out["note"] = (f"平均模型读数加 δ 后仍在界限内（最差通道 {worst}，余量 {rows[worst]['margin']:.6g}）："
                           "δ 这一份证据齐了")
        elif sw_bad:
            out["status"] = "fail"
            out["note"] = ("开关级读数本身已越界" + ("（平均模型也越界）" if avg_bad else "") +
                           "：这是观察到的越界，按规则不能用别的仿真抹掉")
        elif avg_bad:
            # the two models disagree on the verdict: undecided (AGENT_MCP 按冻结验收表 7), not a pass
            out["status"] = "open"
            out["note"] = ("平均模型读数越界、开关级在界内：两种模型结论不同，记未判定。平均模型在这里偏差太大，"
                           "要判这一项就用开关级把它的整个观察窗口直接跑出来（事件前保留真实运行），或改设计留出余量")
        else:
            out["status"] = "open"
            out["note"] = (f"两边读数都在界限内，但平均模型读数加上 δ 后越界（最差通道 {worst}，"
                           f"余量 {rows[worst]['margin']:.6g}）：不能判合格；可改用开关级模型直接跑这一项，或改设计留出余量")
    else:
        out["status"] = "read"
        out["note"] = "没有给限值：只给 δ，不判定"
    if figure_dir is not None and rows:
        ch = out.get("worst_channel") or next(iter(rows))
        fig = figure_dir / f"compare-{ch}-{statistic}-{window[0]:.9g}-{window[1]:.9g}.svg".replace("+", "")
        # limits belong on the trace only for instantaneous or DC readings; an RMS, frequency, THD or
        # PF limit drawn across a sine would read as a level the wave has to stay within
        on_trace = statistic in ("samples", "min", "max", "abs_peak", "mean")
        r = rows[ch]
        if statistic == "samples":
            told = (f"平均 {r['averaged_min']:.6g}～{r['averaged_max']:.6g}，"
                    f"开关级 {r['switching_min']:.6g}～{r['switching_max']:.6g}")
        else:
            told = f"平均 {r['averaged']:.6g}，开关级 {r['switching']:.6g}，δ {r['delta']:.3g}"
        _overlay(fig, [("平均模型", avg.t, avg.column(ch), "#1f5fbf"), ("开关级（同一设计，同一状态续跑）", sw.t, sw.column(ch), "#d07000")],
                 window, [minimum, maximum] if on_trace else [],
                 f"{ch} {statistic}：{told}" + ("" if on_trace or (minimum is None and maximum is None)
                                                else f"（界限 {_limits_text(minimum, maximum)}）"))
        out["figure"] = str(fig)
    return out


def _limits_text(minimum, maximum) -> str:
    if minimum is not None and maximum is not None:
        return f"{minimum:g}～{maximum:g}"
    return f"≥ {minimum:g}" if minimum is not None else f"≤ {maximum:g}"


def _outside(row, statistic, minimum, maximum, side) -> bool:
    if statistic == "samples":
        lo, hi = row[f"{side}_min"], row[f"{side}_max"]
    else:
        lo = hi = row[side]
    return (minimum is not None and lo < minimum - 1e-12) or (maximum is not None and hi > maximum + 1e-12)


# ---- the plan -------------------------------------------------------------------------------
ITEM_FIELDS = {"id", "text", "kind", "reading", "steady", "compare", "tier", "efficiency"}
TIERS = ("engineering", "strict")
COMPARE_FIELDS = {"window", "lead_s", "max_step_s", "record_step_s", "keep_averaged", "events_s", "post_s",
                  "pre_s", "moments", "segment_s", "drift_window", "slowest_loop_hz", "no_events"}
READING_FIELDS = {"path", "signals", "statistic", "window", "minimum", "maximum", "frequency_hz", "cycle_signal",
                  "expected_channels", "steady_since_s", "recorded_max_step_s", "unit", "scope_state", "harmonics",
                  "half_step_path", "step_tolerance"}


def check_items(items) -> None:
    if not isinstance(items, list) or not items:
        raise EvidenceError("items 须是至少一项的列表")
    seen = set()
    for k, item in enumerate(items):
        where = f"items[{k}]"
        if not isinstance(item, dict):
            raise EvidenceError(f"{where} 须是对象")
        if unknown := set(item) - ITEM_FIELDS:
            raise EvidenceError(f"{where} 有不认识的字段 {sorted(unknown)}；可用 {sorted(ITEM_FIELDS)}")
        if not isinstance(item.get("id"), str) or not item["id"].strip() or item["id"] in seen:
            raise EvidenceError(f"{where}.id 须是不重复的项目编号（如 基本1b）")
        seen.add(item["id"])
        if item.get("kind", "event") not in ("steady", "event", "efficiency"):
            raise EvidenceError(f"{where}.kind 须为 steady（稳态量）、event（事件、过程、逐点量）或 efficiency（效率）")
        if item.get("tier", "engineering") not in TIERS:
            raise EvidenceError(f"{where}.tier 须为 engineering（一档工程合格，默认）或 strict（二档严格复核）")
        if item.get("kind") == "efficiency":
            _check_efficiency(item, where)
            continue
        r = item.get("reading")
        if not isinstance(r, dict) or not {"path", "signals", "statistic", "window"} <= set(r):
            raise EvidenceError(f"{where}.reading 须含 path、signals、statistic、window（与 measure_waveform 相同）")
        if r["statistic"] == "peak_to_peak":
            raise EvidenceError(f"{where}：直流耦合的峰峰值（peak_to_peak）只有读数和步长减半复核，没有判稳和模型偏差的规则；"
                                "输出纹波按 ripple_vpp 读")
        if unknown := set(r) - READING_FIELDS:
            raise EvidenceError(f"{where}.reading 有不认识的字段 {sorted(unknown)}")
        for key in ("steady", "compare"):
            if key in item and not isinstance(item[key], dict):
                raise EvidenceError(f"{where}.{key} 须是对象")
        if unknown := set(item.get("compare") or {}) - COMPARE_FIELDS:
            raise EvidenceError(f"{where}.compare 有不认识的字段 {sorted(unknown)}；可用 {sorted(COMPARE_FIELDS)}")
        events = (item.get("compare") or {}).get("events_s")
        if events is not None:
            groups = events.values() if isinstance(events, dict) else [events]
            if not all(isinstance(g, list) and all(_num(x) for x in g) for g in groups):
                raise EvidenceError(f"{where}.compare.events_s 须是秒数列表，或 {{组名: 秒数列表}}（如上升、下降两组）")
        dw = (item.get("compare") or {}).get("drift_window")
        if dw is not None and _drift_windows(dw) is None:
            raise EvidenceError(f"{where}.compare.drift_window 须是 [起, 止] 秒，或每种工作方式一段的 [[起, 止], …]"
                                "（平稳工况的连续开关级段，用来量漂移）")
        for key in ("slowest_loop_hz", "pre_s", "post_s", "segment_s"):
            v = (item.get("compare") or {}).get(key)
            if v is not None and not (_num(v) and v > 0):
                raise EvidenceError(f"{where}.compare.{key} 须是正数")
        ne = (item.get("compare") or {}).get("no_events")
        if ne is not None and not (isinstance(ne, str) and ne.strip()):
            raise EvidenceError(f"{where}.compare.no_events 须写明为什么这一项没有事件")
        listed = (item.get("compare") or {}).get("moments")
        if listed is not None and not (isinstance(listed, list) and all(_num(x) for x in listed)):
            raise EvidenceError(f"{where}.compare.moments 须是秒数列表（另外要核的时刻，如恒压段开始）")


def _check_efficiency(item, where) -> None:
    e = item.get("efficiency")
    one = isinstance(e, dict) and isinstance(e.get("path"), str)
    many = isinstance(e, dict) and isinstance(e.get("points"), list) and e["points"]
    if not isinstance(e, dict) or not _num(e.get("minimum")) or one == bool(many):
        raise EvidenceError(f"{where}.efficiency 须含 minimum（效率下限，如 0.9），以及 path（efficiency_estimate 写的 "
                            "efficiency.json，可选 half_step_path：同一设计、同一窗口步长减半后的 efficiency.json）"
                            "或 points（几个工作点各一组 {path, half_step_path, label?}），二者选一；"
                            "cases 写原题要求的工况，range 写慢过程覆盖的电容组电压 {from, to}")
    if unknown := set(e) - {"path", "minimum", "half_step_path", "points", "cases", "range"}:
        raise EvidenceError(f"{where}.efficiency 有不认识的字段 {sorted(unknown)}（参数口径由报告自己记录，不由调用方填）")
    for n, p in enumerate(e.get("points") or []):
        if (not isinstance(p, dict) or not isinstance(p.get("path"), str) or set(p) - {"path", "half_step_path", "label"}
                or not isinstance(p.get("half_step_path", ""), str) or not isinstance(p.get("label", ""), str)):
            raise EvidenceError(f"{where}.efficiency.points[{n}] 写成 {{path, half_step_path, label?}}")
    cases = e.get("cases")
    if cases is not None and (not isinstance(cases, list) or not cases or not all(
            isinstance(c, dict) and c and set(c) <= set(CASE_KEYS) and all(_num(v) and v > 0 for v in c.values())
            for c in cases)):
        raise EvidenceError(f"{where}.efficiency.cases 是工况列表，每条用 {sorted(CASE_KEYS)} 里的正数，"
                            "如 [{\"output_current\": 1.0, \"storage_capacitance\": 2.2}]")
    rng = e.get("range")
    sweep = isinstance(rng, dict) and set(rng) == {"from", "to"} and all(_num(rng[k]) and rng[k] > 0 for k in rng) \
        and rng["from"] != rng["to"]
    fixed = isinstance(rng, dict) and set(rng) == {"at"} and _num(rng["at"]) and rng["at"] > 0
    if rng is not None and not (sweep or fixed):
        raise EvidenceError(f"{where}.efficiency.range 写原题取样窗里电容组的电压：放电或充电整段写 "
                            "{\"from\": 13.0, \"to\": 11.0}；原题只在一个电容电压下测写 {\"at\": 12.0}（伏）")
    if "reading" in item:
        raise EvidenceError(f"{where}：效率项不用 reading，用 efficiency")

def _half_step_call(reading: dict) -> dict | None:
    step = reading.get("next_step")
    return step if step and step.get("tool") == "recheck_half_step" else None


def evaluate(ws, item: dict, *, run: bool, deadline: float | None, should_stop=None, target=None) -> dict:
    """Every piece of evidence one item needs: what is there, what is missing and the call that makes it."""
    import time
    from . import model_compare, quick_screen
    from .spice import SpiceCancelled, SpiceError, SpiceTimeout
    if item.get("kind") == "efficiency":
        return efficiency_item(ws, item, target=target)
    r = dict(item["reading"])
    kind = item.get("kind", "event")
    tier = item.get("tier", "engineering")
    path = ws._path(r["path"])
    for record in (path, *([ws._path(r["half_step_path"])] if r.get("half_step_path") else [])):
        quick_screen.refuse(record, "补证据")
    window = [float(r["window"][0]), float(r["window"][1])]
    pieces, calls = [], []

    def left():
        return None if deadline is None else max(1.0, deadline - time.monotonic())

    step_rule = "strict" if tier == "strict" else "engineering"
    # a ripple's 5 s wait is a pure wait (rule 1c): steady by its voltage's mean, E goes on the ripple
    ripple_steady = wait = None
    if r["statistic"] == "ripple_vpp" and (kind == "steady" or "steady" in item):
        from .waveform_readout import RIPPLE_WAIT
        cfg = dict(item.get("steady") or {})
        # the skipped wait is the problem's own 5 s, not a number the caller types (review of #330:
        # wait_s 0.05 made E a hundred times too small and passed 79.50 mVpp against 80 mVpp)
        cfg["wait_s"] = RIPPLE_WAIT
        if cfg.get("minimum") is None and cfg.get("maximum") is None and cfg.get("gate") is None:
            ripple_steady = {"piece": "steady", "status": "open", "note":
                             "纹波提前取样（第四节 1c）要在 steady 里给纹波所在电压均值的界限 minimum / maximum"
                             "（如输出电压 14.85～15.15 V）；跳过的等待按题面 5 s 算"}
        else:
            try:
                table = _context_table(path)
                length = cfg.get("window_s") or _default_window(table, None, "mean")
                st = check_steady(path, r["signals"], "mean", window[0], minimum=cfg.get("minimum"),
                                  maximum=cfg.get("maximum"), gate=cfg.get("gate"), window_s=length,
                                  unit=r.get("unit"), wait_s=cfg["wait_s"], tier=tier)
                ripple_steady = {"piece": "steady", "status": "ok" if st["status"] == "steady" else st["status"],
                                 "note": "纹波所在电压的均值：" + st["note"], "window_s": length, "gate": st.get("gate"),
                                 "gate_basis": st.get("gate_basis"), "windows_s": st["at_reading"].get("windows_s"),
                                 "spread": st["at_reading"].get("largest_spread"), "statistic": "mean"}
                for k in ("early_reading", "next_step"):
                    if k in st:
                        ripple_steady[k] = st[k]
                if st["status"] == "steady" and (st.get("early_reading") or {}).get("below_gate"):
                    r = {**r, "steady_since_s": st["steady_since_s"]}
                    wait = st
            except EvidenceError as exc:
                ripple_steady = {"piece": "steady", "status": "open", "note": str(exc)}

    # 1. the reading and its half-step recheck
    # its own short recheck is within the budget too, and none starts once that is spent: the deadline itself is
    # handed on, here and below, since reading the records and preparing a rerun take time of their own
    reading = ws.measure_waveform(**r, auto_recheck=run and (deadline is None or left() > 5), deadline=deadline,
                                  step_rule=step_rule, wait_shortened=wait, compared=True)
    # measure_waveform's next_step is either the half-step rerun or, on an averaged record, this planner
    step = _half_step_call(reading)
    if run and step and (deadline is None or left() > 5):
        try:
            ws.recheck_half_step(step["arguments"]["path"], step["arguments"]["window"], timeout_s=left(),
                                 deadline=deadline)
            reading = ws.measure_waveform(**r, auto_recheck=False, step_rule=step_rule, wait_shortened=wait,
                                          compared=True)
            step = _half_step_call(reading)
        except SpiceCancelled:
            raise
        except (SpiceTimeout, SpiceError, ValueError) as exc:
            pieces.append({"piece": "half_step", "status": "missing",
                           "note": "步长减半复核这次没跑完：" + str(exc).splitlines()[0][:300]})
    status = reading["status"]
    sc = reading.get("step_check") or {}
    pieces.insert(0, {"piece": "reading", "status": status, "value": reading.get("value"),
                      "worst_signal": reading.get("worst_signal"), "window_s": reading.get("window_s"),
                      "figure": reading.get("figure"),
                      "missing": reading.get("missing", [])})
    # an over-limit reading on a switching record is an observed violation and ends the item; on an
    # averaged record it waits for the switching model of the same state (rule 4.3a): only a switching
    # reading outside the limits fails, an averaged one alone leaves the item open
    kind_of_model, averaged = model_kind(path)
    if status == "fail" and kind_of_model != "average":
        return {"id": item["id"], "text": item.get("text"), "status": "fail", "pieces": pieces, "calls": calls,
                "note": "读数本身越界（观察到的越界不用补其他证据，也不能用别的仿真抹掉）", "reading": _brief(reading)}
    if sc:
        pieces.append({"piece": "half_step", "status": "ok" if sc.get("converged") or sc.get("settled_by_margin")
                       else "differs", "restart_s": sc.get("restart_s"), "scope": sc.get("scope"),
                       "values": [reading.get("value"), sc.get("value_half_step")],
                       **({"note": sc["note"]} if sc.get("note") else {})})
    elif step:
        pieces.append({"piece": "half_step", "status": "missing", "note": reading.get("missing", [""])[-1]})
        calls.append(step)
    # 2. rule 4.1b (and 1c.iv) for a steady item
    steady_cfg = None
    if ripple_steady is not None:
        pieces.append(ripple_steady)
    elif kind == "steady" or "steady" in item:
        cfg = dict(item.get("steady") or {})
        table = _context_table(path)
        length = cfg.get("window_s") or _default_window(table, r.get("frequency_hz"), r["statistic"])
        steady_cfg = {"window_s": length, "gate": cfg.get("gate")}
        try:
            st = check_steady(path, r["signals"], r["statistic"], window[0], minimum=r.get("minimum"),
                              maximum=r.get("maximum"), gate=cfg.get("gate"), window_s=length,
                              frequency_hz=r.get("frequency_hz"), cycle_signal=r.get("cycle_signal"),
                              harmonics=r.get("harmonics"), unit=r.get("unit"), wait_s=cfg.get("wait_s"), tier=tier)
            piece = {"piece": "steady", "status": "ok" if st["status"] == "steady" else st["status"],
                     "note": st["note"], "window_s": length, "gate": st.get("gate"), "gate_basis": st.get("gate_basis"),
                     "windows_s": st["at_reading"].get("windows_s"), "spread": st["at_reading"].get("largest_spread")}
            if "early_reading" in st:
                piece["early_reading"] = st["early_reading"]
            if "next_step" in st:
                piece["next_step"] = st["next_step"]
            pieces.append(piece)
            if st["status"] in ("not_steady", "open") and "earliest_steady_s" not in st:
                # the record ends before it is steady: continue the run, do not start it again from 0
                calls.append({"tool": "check_steady", "why": "记录在判稳之前就结束了：从这次运行保存的状态接着跑、"
                                                              "重判稳，并对新记录的读数窗口做步长减半复核",
                              "arguments": {**{k: r[k] for k in ("path", "signals", "statistic", "minimum", "maximum",
                                                                 "frequency_hz", "cycle_signal", "harmonics", "unit")
                                               if r.get(k) is not None},
                                            "before_s": window[0], "window_s": length,
                                            **({"gate": cfg["gate"]} if cfg.get("gate") is not None else {}),
                                            "extend": True}})
        except EvidenceError as exc:
            pieces.append({"piece": "steady", "status": "open", "note": str(exc)})
    # 3. rule 4.3a for a reading of an averaged model
    if kind_of_model in ("average", "mixed"):
        cmp_cfg = dict(item.get("compare") or {})
        engineering = None
        if (kind != "steady" and tier == "engineering" and not cmp_cfg.get("window")
                and local_check_holds(r)):
            engineering = engineering_delta(path, r, window, cmp_cfg, calls, run=run, left=left,
                                            should_stop=should_stop, deadline=deadline)
        if engineering is not None:
            pieces.append(engineering)
            return _verdict(item, reading, pieces, calls, kind_of_model, formal=_formal_values(path, r, reading))
        if kind == "steady" and steady_cfg:
            length = steady_cfg["window_s"]
            lead = cmp_cfg.get("lead_s", 4 * length)
            cw = cmp_cfg.get("window") or steady_compare_window(path, window, length, lead)
        else:
            cw = cmp_cfg.get("window") or window
            lead = cmp_cfg.get("lead_s")
        segment_args = dict(lead_s=lead, max_step_s=cmp_cfg.get("max_step_s"), record_step_s=cmp_cfg.get("record_step_s"),
                    keep_averaged=cmp_cfg.get("keep_averaged"))
        segment = model_compare.find(path, cw, segment_args["max_step_s"], segment_args["keep_averaged"],
                                     record_step_s=segment_args["record_step_s"],
                                     start_by=model_compare.start_by_of(cw, lead))
        piece = {"piece": "model_delta", "window_s": cw}
        if segment is None and run and (deadline is None or left() > 5):
            try:
                segment = model_compare.run(path, cw, budget_s=left(), deadline=deadline, should_stop=should_stop,
                                            **segment_args)
            except SpiceCancelled:
                raise
            except (SpiceTimeout, SpiceError, model_compare.CompareError) as exc:
                piece["note"] = "开关级对照段这次没跑完：" + str(exc).splitlines()[0][:300]
        if segment is None:
            try:
                est = model_compare.estimate(path, cw, **segment_args)
                piece.update(status="missing", restart_s=est["restart_s"], steps=est["steps"],
                             estimated_s=None if est["seconds"] is None else round(est["seconds"]))
                call = {"tool": "compare_models",
                        "arguments": {**{k: r[k] for k in ("path", "signals", "statistic", "minimum", "maximum",
                                                           "frequency_hz", "cycle_signal", "harmonics", "unit")
                                         if r.get(k) is not None},
                                      "window": cw, **{k: v for k, v in segment_args.items() if v is not None},
                                      **({"steady_window_s": steady_cfg["window_s"]} if kind == "steady" else {})},
                        "estimated_s": piece["estimated_s"]}
                if piece["estimated_s"] is None or piece["estimated_s"] > 100:
                    call["arguments"]["background"] = True
                calls.append(call)
                piece.setdefault("note", "缺平均模型与开关级的同工况对照 δ（规则 3a）")
            except model_compare.CompareError as exc:
                piece.update(status="open", note=str(exc))
        else:
            got = compare_readings(path, segment, r["signals"], r["statistic"], cw, minimum=r.get("minimum"),
                                   maximum=r.get("maximum"), frequency_hz=r.get("frequency_hz"),
                                   cycle_signal=r.get("cycle_signal"), harmonics=r.get("harmonics"), unit=r.get("unit"),
                                   steady=steady_cfg if kind == "steady" else None,
                                   figure_dir=Path(segment["path"]).parent, tier=tier)
            piece.update(status={"pass": "ok"}.get(got["status"], got["status"]), delta=got)
            # rule 4.2b holds for the switching reading behind delta as for any other reading
            _segment_half_step(piece, path, segment, r, cw, calls, run=run, left=left,
                               should_stop=should_stop, deadline=deadline, tier=tier)
        pieces.append(piece)
    return _verdict(item, reading, pieces, calls, kind_of_model, formal=_formal_values(path, r, reading))


WHOLE_WINDOW = ("mean", "rms", "frequency", "thd", "power_factor")
SEGMENT_STEP_TOLERANCE = 0.02

# ---- tier 1 (docs/acceptance/README.md 第五节) -------------------------------------------------
MOMENTS = 3                    # 五.2a: the three moments closest to the limit
MOMENTS_MORE = 6               # 五.2c: six when delta is more than half the local margin
EVENTS_ALL_UP_TO = 4           # 五.2b: a group of up to four events is checked event by event
UNCHECKED_FACTOR = 2.0         # 五.2f: an unchecked span needs a margin of at least 2 delta_max
ENGINEERING_EFFICIENCY_MARGIN = 0.01   # 五.3: one percentage point either side of the limit


def _drift_windows(dw) -> list[list[float]] | None:
    """[a, b] or [[a, b], ...] as a list of windows; None when malformed."""
    if not isinstance(dw, list) or not dw:
        return None
    spans = [dw] if all(_num(x) for x in dw) else dw
    out = []
    for s in spans:
        if not (isinstance(s, list) and len(s) == 2 and all(_num(x) for x in s) and s[0] < s[1]):
            return None
        out.append([float(s[0]), float(s[1])])
    return out


def local_check_holds(r: dict) -> bool:
    """Whether short segments can stand for the whole window (review of #328, point 2).

    A local check only works where the worst point is the one judged: every point against both limits
    (samples), the highest point against an upper limit, the lowest against a lower one.  "max >= 4 V"
    or "min <= x" asks whether the window reaches a level somewhere; a segment that does not reach it
    proves nothing about the window, so those readings are compared over the whole window."""
    st, lo, hi = r["statistic"], r.get("minimum"), r.get("maximum")
    if st == "samples":
        return lo is not None or hi is not None
    if st in ("max", "abs_peak"):
        return hi is not None and lo is None
    if st == "min":
        return lo is not None and hi is None
    return False


def _channel_margins(path: Path, r: dict, window) -> tuple[list, dict] | None:
    """(t, {channel: margin}) of a record inside ``window``; margin = distance to the nearer limit.

    Each measured quantity keeps its own series: squeezing them into one before picking the moments
    lets a channel that is always a little better than another lose every check point, though its own
    worst moment is elsewhere (review of #328, round 2)."""
    lo, hi = r.get("minimum"), r.get("maximum")
    if lo is None and hi is None:
        return None
    wave = _load(path, r["signals"])
    idx = [i for i, x in enumerate(wave.t) if window[0] - 1e-12 <= x <= window[1] + 1e-12]
    if not idx:
        return None
    out = {}
    for s in r["signals"]:
        c = wave.column(s)
        m = []
        for i in idx:
            v = abs(c[i]) if r["statistic"] == "abs_peak" else c[i]
            m.append(min(v - lo if lo is not None else math.inf, hi - v if hi is not None else math.inf))
        out[s] = m
    return [wave.t[i] for i in idx], out


def _margins(path: Path, r: dict, window) -> tuple[list, list] | None:
    """(t, margin) with the channels taken together (the lowest at each instant)."""
    got = _channel_margins(path, r, window)
    if got is None:
        return None
    t, by = got
    return t, [min(v) for v in zip(*by.values())]


def _min_over(t, m, a, b) -> float:
    vals = [y for x, y in zip(t, m) if a - 1e-12 <= x <= b + 1e-12]
    return min(vals) if vals else math.inf


def _lowest_moments(t, m, n, spacing, taken=()) -> list[float]:
    """The n lowest-margin instants, at least ``spacing`` apart from each other and from ``taken``."""
    out = []
    for i in sorted(range(len(m)), key=m.__getitem__):
        x = t[i]
        if all(abs(x - y) >= spacing for y in [*out, *taken]):
            out.append(x)
            if len(out) == n:
                break
    return out


def _pick_events(events, t, m, post) -> tuple[list[float], list[dict]]:
    """Rule 五.2b: every event, or of a repeated group the worst two plus the first and the last.

    ``m`` is one margin series or a list of them (one per measured quantity): each quantity gets its own
    worst two.  A group whose events cannot be ranked (the same margin after each one, for every
    quantity) is checked event by event: picking two of equals would be a guess."""
    series = [m] if m and not isinstance(m[0], (list, tuple)) else list(m)
    groups = events if isinstance(events, dict) else {"events": events}
    picked, told = [], []
    for name, times in groups.items():
        times = sorted(float(x) for x in times)
        if len(times) <= EVENTS_ALL_UP_TO:
            picked += times
            told.append({"group": name, "events": len(times), "checked": times, "how": "逐个"})
            continue
        keep, ranked = {0, len(times) - 1}, True
        for ms in series:
            score = [_min_over(t, ms, e, e + post) for e in times]
            finite = [s for s in score if math.isfinite(s)]
            scale = max((abs(s) for s in finite), default=0.0)
            if not finite or max(finite) - min(finite) <= 1e-6 * scale + 1e-12:
                # one quantity that cannot rank the events leaves every event a candidate for it
                # (review of #328, round 3: B the same after all seven, its overshoot at the fifth)
                ranked = False
                break
            order = sorted(range(len(times)), key=score.__getitem__)
            keep |= {order[0], order[1]}
        if not ranked:
            picked += times
            told.append({"group": name, "events": len(times), "checked": times,
                         "how": "有被测量排不出先后（每次事件后余量一样），逐个核"})
            continue
        keep = sorted(keep)
        chosen = [times[i] for i in keep]
        picked += chosen
        told.append({"group": name, "events": len(times), "checked": chosen,
                     "how": "每个被测量各取最差两次 + 第一次 + 最后一次"})
    return picked, told


def _merge_windows(spans, window) -> list[list[float]]:
    """Judged windows inside the reading window, merged, each as [a, b, from].

    A span [a, b, from] also says from when the switching model must already be running: an event's
    evidence starts one slowest-loop period before the event even where the reading window starts
    later (review of #328, round 3).  The reading window itself stays as the problem sets it: only
    its part is judged, the part before it is the switching run's lead-in.  A merged window keeps the
    earliest such start; a plain [a, b] needs nothing before a."""
    out = []
    for s in sorted(spans, key=lambda s: max(window[0], s[0])):
        a, b = max(window[0], s[0]), min(window[1], s[1])
        need = max(0.0, s[2]) if len(s) > 2 else a
        if b <= a:
            continue
        if out and a <= out[-1][1] + 1e-12:
            out[-1][1] = max(out[-1][1], b)
            out[-1][2] = min(out[-1][2], need)
        else:
            out.append([a, b, min(a, need)])
    return out


def _drift_rate(path: Path, segment: dict, r: dict, cw) -> dict:
    """Rule 五.2e: how fast the switching model leaves the averaged one on a continuous record.

    The mean of (switching − averaged) over the last quarter of the segment minus that over the first
    quarter, divided by the time between their centres; the fastest channel is the one used."""
    avg = _load(path, r["signals"])
    sw = _load(Path(segment["path"]), r["signals"], base=path)
    length = cw[1] - cw[0]
    best = {"per_s": 0.0, "channel": None, "segment_s": list(cw)}
    if length <= 0:
        return best
    for s in r["signals"]:
        at, av = avg.t, avg.column(s)
        st, sv = sw.t, sw.column(s)

        def avg_at(x, j=[0]):
            while j[0] + 1 < len(at) - 1 and at[j[0] + 1] < x:
                j[0] += 1
            while j[0] > 0 and at[j[0]] > x:
                j[0] -= 1
            k = min(j[0] + 1, len(at) - 1)
            if at[k] == at[j[0]]:
                return av[k]
            f = min(1.0, max(0.0, (x - at[j[0]]) / (at[k] - at[j[0]])))
            return av[j[0]] + f * (av[k] - av[j[0]])

        q = length / 4
        first = [sv[i] - avg_at(x) for i, x in enumerate(st) if cw[0] <= x <= cw[0] + q]
        last = [sv[i] - avg_at(x) for i, x in enumerate(st) if cw[1] - q <= x <= cw[1]]
        if not first or not last:
            continue
        rate = (sum(last) / len(last) - sum(first) / len(first)) / (0.75 * length)
        if abs(rate) > abs(best["per_s"]):
            best.update(per_s=rate, channel=s)
    return best


def engineering_delta(path: Path, r: dict, window, cfg: dict, calls: list, *, run, left, should_stop,
                      deadline) -> dict | None:
    """Tier 1's delta for a point reading of an averaged run (docs/acceptance/README.md 第五节 2).

    The switching model is warm-started from the averaged state only at the moments that decide the
    item: the three closest to the limit, every listed event (or of a repeated group the worst two plus
    the first and the last), six moments when a delta is more than half its local margin.  The largest
    delta of those segments, plus the drift the switching model shows on a continuous record times the
    time since the start, is put on the unfavourable side over the whole reading; a span no segment
    checked must keep twice that margin, else it gets a segment of its own.  None when the reading
    window is too short for this to save anything (the whole window is then compared)."""
    from . import model_compare
    from .spice import SpiceCancelled, SpiceError, SpiceTimeout
    table = _context_table(path)
    seg_len = float(cfg.get("segment_s") or _default_window(table, r.get("frequency_hz"), r["statistic"]))
    if window[1] - window[0] <= 2 * seg_len:
        return None
    series = _channel_margins(path, r, window)
    if series is None:
        return None
    t, by = series
    m = [min(v) for v in zip(*by.values())]
    piece = {"piece": "model_delta", "tier": "engineering", "rule": "docs/acceptance/README.md 第五节 2",
             "segment_s": seg_len}
    # 五.2b / 2e: the event list and the drift evidence are the caller's to give, never assumed
    needs = []
    if "events_s" not in cfg:
        needs.append("compare.events_s：题面这一项观察窗内的全部事件（接入、断电、复电、负载阶跃、工作方式互转、保护动作），"
                     "没有事件就写 [] 并在 compare.no_events 写明原因")
    elif not cfg["events_s"] and not cfg.get("no_events"):
        needs.append("compare.events_s 是空的：确实没有事件就在 compare.no_events 写明原因")
    elif cfg["events_s"] and not cfg.get("post_s"):
        needs.append("compare.post_s：每个事件后要核多久，按题面该项的观察窗（如恢复时间界限加判稳窗口）填，不默认")
    loop_hz = cfg.get("slowest_loop_hz")
    windows = _drift_windows(cfg.get("drift_window")) if cfg.get("drift_window") else None
    if not windows:
        needs.append("compare.drift_window：每种工作方式（恒流、恒压、限流……）各一段没有事件的平稳工况，工具在上面"
                     "接着跑开关模型量漂移（第五节 2e）")
    if not loop_hz:
        needs.append("compare.slowest_loop_hz：最慢控制环的穿越频率，量漂移的每段至少要 10 个穿越周期")
    elif windows:
        short = [w for w in windows if w[1] - w[0] < 10 / float(loop_hz) * (1 - 1e-9)]
        if short:
            needs.append(f"drift_window {short} 不到最慢环 10 个穿越周期（{10 / float(loop_hz):.6g} s）")
    post = float(cfg.get("post_s") or seg_len)
    every = cfg.get("events_s") or []
    every = [float(x) for g in (every.values() if isinstance(every, dict) else [every]) for x in g]
    cut = [e for e in every if window[0] - 1e-12 <= e <= window[1] + 1e-12 and e + post > window[1] + 1e-12]
    if cut:
        needs.append(f"事件 {cut} s 后要核 {post:g} s，读数窗口只到 {window[1]:g} s：把 reading.window 延到 "
                     f"{max(cut) + post:g} s（仿真也要跑到那里），否则缺的那段不能当已核")
    if needs:
        piece.update(status="open", note="一档还缺调用方要给的信息：" + "；".join(needs))
        return piece
    # rule 五.2 (3): before an event the switching model runs at least one period of the slowest loop
    pre = max(float(cfg.get("pre_s") or 0.0), 1.0 / float(loop_hz))
    args = dict(lead_s=cfg.get("lead_s"), max_step_s=cfg.get("max_step_s"), record_step_s=cfg.get("record_step_s"),
                keep_averaged=cfg.get("keep_averaged"))
    by_channel = {ch: _lowest_moments(t, ms, MOMENTS, seg_len) for ch, ms in by.items()}

    def union(points, more):
        return points + [x for x in more if all(abs(x - y) >= seg_len / 2 for y in points)]

    moments = []
    for picks in by_channel.values():
        moments = union(moments, picks)
    moments = union(moments, [float(x) for x in cfg.get("moments") or []])   # moments the caller knows decide the item
    event_times, piece["events_checked"] = _pick_events(cfg.get("events_s") or [], t, list(by.values()), post)
    spans = [[x - seg_len / 2, x + seg_len / 2] for x in moments] + [[e - pre, e + post, e - pre] for e in event_times]
    done: dict[tuple, dict] = {}

    def check(span) -> dict:
        cw = [span[0], span[1]]
        need = span[2] if len(span) > 2 else cw[0]
        key = (round(cw[0], 12), round(cw[1], 12), round(need, 12))
        if key in done:
            return done[key]
        sub = {"window_s": cw}
        seg_args = dict(args)
        if need < cw[0] - 1e-12:
            base = args["lead_s"] if args["lead_s"] is not None else max(model_compare.MIN_LEAD_S, cw[1] - cw[0])
            seg_args["lead_s"] = max(base, cw[0] - need)
            sub["evidence_from_s"] = need
        # a segment that restarted after the event's lead-in is not enough evidence; run() applies the
        # same limit through lead_s, so a short cached segment is never handed back
        segment = model_compare.find(path, cw, args["max_step_s"], args["keep_averaged"],
                                     record_step_s=args["record_step_s"],
                                     start_by=model_compare.start_by_of(cw, seg_args["lead_s"]))
        if segment is None and run and (deadline is None or left() > 5):
            try:
                segment = model_compare.run(path, cw, budget_s=left(), deadline=deadline, should_stop=should_stop,
                                            **seg_args)
            except SpiceCancelled:
                raise
            except (SpiceTimeout, SpiceError, model_compare.CompareError) as exc:
                sub["note"] = "开关级对照段这次没跑完：" + str(exc).splitlines()[0][:300]
        if segment is None:
            try:
                est = model_compare.estimate(path, cw, **seg_args)
                secs = None if est["seconds"] is None else round(est["seconds"])
                call = {"tool": "compare_models",
                        "arguments": {**{k: r[k] for k in ("path", "signals", "statistic", "minimum", "maximum", "unit")
                                         if r.get(k) is not None},
                                      "window": cw, **{k: v for k, v in seg_args.items() if v is not None}},
                        "estimated_s": secs}
                if secs is None or secs > 100:
                    call["arguments"]["background"] = True
                calls.append(call)
                sub.update(status="missing", estimated_s=secs)
                sub.setdefault("note", "缺这一必核时刻的开关级对照段（第五节 2a/2b）")
            except model_compare.CompareError as exc:
                sub.update(status="open", note=str(exc))
            done[key] = sub
            return sub
        got = compare_readings(path, segment, r["signals"], r["statistic"], cw, minimum=r.get("minimum"),
                               maximum=r.get("maximum"), unit=r.get("unit"), figure_dir=Path(segment["path"]).parent)
        sub.update(status={"pass": "ok"}.get(got["status"], got["status"]), delta=got, segment=segment)
        _segment_half_step(sub, path, segment, r, cw, calls, run=run, left=left, should_stop=should_stop,
                           deadline=deadline, tier="engineering")
        done[key] = sub
        return sub

    kept: list[dict] = []          # the drift segment counts as checked too

    def run_all(windows):
        return [check(cw) for cw in _merge_windows(windows, window)] + kept

    subs = run_all(spans)

    def biggest(rows) -> float:
        return max((max(d.get("delta", 0.0), d.get("delta_min", 0.0), d.get("delta_max", 0.0))
                    for d in rows.values()), default=0.0)

    # 五.2c: six moments for a quantity whose delta eats more than half its own local margin
    grow = {ch for s in subs if s.get("delta") and s["status"] == "ok"
            for ch, d in s["delta"]["channels"].items()
            if ch in by and biggest({ch: d}) > 0.5 * _min_over(t, by[ch], *s["window_s"])}
    if grow:
        for ch in sorted(grow):
            more = _lowest_moments(t, by[ch], MOMENTS_MORE - MOMENTS, seg_len, taken=moments)
            by_channel[ch] = by_channel[ch] + more
            moments += more
            spans += [[x - seg_len / 2, x + seg_len / 2] for x in more]
        subs = run_all(spans)
        piece["moments_grown_for"] = sorted(grow)
    piece["moments_s"] = moments
    piece["moments_by_channel"] = by_channel

    def summarise(subs):
        for s in subs:
            if s["status"] == "fail":
                return "fail", s
        for st in ("missing", "open", "differs"):
            if any(s["status"] == st for s in subs):
                return st, None
        return "ok", None

    status, bad = summarise(subs)
    piece["segments"] = [{k: v for k, v in s.items() if k not in ("segment",)} for s in subs]
    if status == "fail":
        piece.update(status="fail", delta=bad["delta"],
                     note=f"必核时刻 {bad['window_s'][0]:.6g}～{bad['window_s'][1]:.6g} s 的开关级读数越界")
        return piece
    if status != "ok":
        notes = [f"{s['window_s'][0]:.6g}～{s['window_s'][1]:.6g} s：{s.get('note') or (s.get('delta') or {}).get('note') or s['status']}"
                 for s in subs if s["status"] != "ok"]
        piece.update(status=status, note="一档必核时刻还没核完：" + "；".join(notes))
        return piece

    def combine(subs):
        rows: dict = {}
        for s in subs:
            for ch, d in s["delta"]["channels"].items():
                row = rows.setdefault(ch, {"delta": 0.0, "delta_min": 0.0, "delta_max": 0.0})
                for k in row:
                    row[k] = max(row[k], d.get(k, d["delta"]))
        return rows

    # 五.2e: drift of the switching model away from the averaged one, on calm continuous segments
    drift = {"per_s": 0.0, "windows": [], "basis": "drift_window 各段（开关级与平均模型之差，末四分之一均值减首四分之一均值）"}
    for dw in windows:
        sub = check(dw)
        if sub["status"] not in ("ok", "open") or not sub.get("segment"):
            piece.update(status=sub["status"] if sub["status"] != "ok" else "missing",
                         note="缺量漂移用的连续开关级段 drift_window（第五节 2e）：" + str(sub.get("note") or sub["status"]))
            return piece
        rate = _drift_rate(path, sub["segment"], r, dw)
        drift["windows"].append({"window_s": dw, "per_s": rate["per_s"], "channel": rate["channel"]})
        if abs(rate["per_s"]) >= abs(drift["per_s"]):
            drift.update(per_s=rate["per_s"], channel=rate["channel"])
        if sub["status"] == "ok" and window[0] <= dw[0] and dw[1] <= window[1] and sub not in kept:
            kept.append(sub)
    subs = run_all(spans)
    piece["segments"] = [{k: v for k, v in s.items() if k != "segment"} for s in subs]
    drift["over_s"] = window[1]
    drift["added"] = abs(drift["per_s"]) * window[1]
    piece["drift"] = drift

    for round_ in range(2):
        rows = combine(subs)
        checked = [s["window_s"] for s in subs]
        free = [i for i, x in enumerate(t) if not any(a - 1e-12 <= x <= b + 1e-12 for a, b in checked)]
        short, per = [], {}
        for ch, ms in by.items():
            dch = max((rows.get(ch) or {"delta": math.inf}).values()) + drift["added"]
            least = min((ms[i] for i in free), default=None)
            per[ch] = {"least": least, "needed": UNCHECKED_FACTOR * dch, "delta_max": dch}
            short += [(t[i], ms[i]) for i in free if ms[i] < UNCHECKED_FACTOR * dch]
        worst_ch = min(per, key=lambda c: (per[c]["least"] if per[c]["least"] is not None else math.inf)
                       - per[c]["needed"])
        piece["unchecked_margin"] = {**per[worst_ch], "channel": worst_ch, "channels": per}
        dmax = per[worst_ch]["delta_max"]
        if not short:
            break
        extra = _lowest_moments([x for x, _y in short], [y for _x, y in short], MOMENTS, seg_len,
                                taken=[(a + b) / 2 for a, b in checked])
        if not extra or round_ == 1:
            break
        spans += [[x - seg_len / 2, x + seg_len / 2] for x in extra]
        subs = run_all(spans)
        status, bad = summarise(subs)
        piece["segments"] = [{k: v for k, v in s.items() if k not in ("segment",)} for s in subs]
        if status == "fail":
            piece.update(status="fail", delta=bad["delta"],
                         note=f"未核区间补的对照段 {bad['window_s'][0]:.6g}～{bad['window_s'][1]:.6g} s 开关级读数越界")
            return piece
        if status != "ok":
            piece.update(status=status, note="未核区间余量不到 2δmax，补的对照段还没核完")
            return piece
    if short:
        piece.update(status="open", note=(f"未核区间余量不到 2δmax（{worst_ch} 最少 {piece['unchecked_margin']['least']:.6g}，"
                                          f"要 {UNCHECKED_FACTOR * dmax:.6g}），补了一轮对照段仍有："
                                          "在 compare 里加 segment_s 或 events_s 把这些时刻列进去，或整段用开关级跑"))
        return piece
    rows = combine(subs)
    for row in rows.values():
        for k in row:
            row[k] += drift["added"]
    piece.update(status="ok", delta={"status": "pass", "channels": rows, "rule": "第五节 2f（δmax 加在整段读数的不利方向）",
                                     "note": f"一档：{len(subs)} 段必核对照都在界内，δmax 含漂移 {drift['added']:.3g}"})
    return piece


def _same_estimate(main: dict, other: dict) -> list[str]:
    """Why ``other`` is not the half-step twin of ``main`` (empty when it is)."""
    pa, pb = main.get("provenance"), other.get("provenance")
    if not pa or not pb:
        return ["效率报告里没有口径记录（provenance）：用新版 efficiency_estimate 重算这两次"]
    why = []
    if not all(p.get("port_units_checked") is True for p in (pa, pb)):
        why.append("旧效率报告缺少端口探针的量纲核对记录，请用新版 efficiency_estimate 重算对应工况")
    if pa["design_sha256"] != pb["design_sha256"]:
        why.append("两份报告不是同一个设计（电路、参数、控制或负载不同）")
    if pa["power_file_sha256"] != pb["power_file_sha256"]:
        why.append("两份报告用的器件数据不同")
    if pa.get("setup_sha256") is None or pa.get("setup_sha256") != pb.get("setup_sha256"):
        why.append("两份报告的估算设置不同（外加损耗、辅助用电、储能项或窗口规则）")
    if (wa := main.get("window") or {}).get("basis") != (other.get("window") or {}).get("basis"):
        why.append("两份报告的积分边界取法不同")
    sa, sb = (main.get("storage") or {}).get("capacitors"), (other.get("storage") or {}).get("capacitors")
    if [c.get("ref") for c in sa or []] != [c.get("ref") for c in sb or []]:
        why.append("两份报告计入的储能电容不同")
    if pa["ports"] != pb["ports"]:
        why.append("两份报告的输入、输出测点不同")
    wa, wb = main.get("window") or {}, other.get("window") or {}
    # a window found from gate edges ("last:20") may move by up to one record interval at half the step
    # and still cover the same cycles; a window given in seconds must be the same (review, round 3)
    edges = str(wa.get("basis", "")).startswith("last ") and wa.get("basis") == wb.get("basis")
    tol = max(1e-12, pa.get("record_step_s") or 0.0) if edges else 1e-12
    if any(math.isnan(float(wa.get(k, math.nan))) or math.isnan(float(wb.get(k, math.nan)))
           or abs(float(wa[k]) - float(wb[k])) > tol * (1 + 1e-9) for k in ("start_s", "end_s")):
        why.append("两份报告的积分窗口不同（给定秒数的窗口须完全相同；按门极沿取的窗口起止相差不超过一个输出间隔）")
    if main.get("waveforms_sha256") and main.get("waveforms_sha256") == other.get("waveforms_sha256"):
        why.append("两份报告来自同一次仿真（波形相同），不是步长减半重跑")
    for k in ("max_step_s", "fine_max_step_s", "record_step_s", "fine_record_step_s"):
        if pa.get(k) is not None and (pb.get(k) is None or pb[k] > pa[k] / 2 * (1 + 1e-9)):
            why.append(f"步长减半那份的 {k} 不是原来的一半或更小（{pa.get(k)} → {pb.get(k)}）")
    if pa.get("max_step_s") is None or pa.get("record_step_s") is None:
        why.append("原报告没有记录最大积分步长或输出间隔")
    return why


def _efficiency_point(ws, item: dict) -> dict:
    """One efficiency point (docs/acceptance/README.md 第五节 3): ngspice plus datasheet losses decide tier 1.

    The report says itself which datasheet column its device losses used (provenance.parameter_basis):
    all max gives a lower bound, all typ the typical estimate; the caller does not declare it.  The
    half-step report must be the same design, device data, ports and window run at half the step, and
    the two must agree by tier 1's one test (第五节 2i: same side of the limit, the difference under a
    tenth of the distance to it) and fall in the same band.  Tier 1 passes when
    the lower bound is at least one point above the limit and fails when the typical estimate is at
    least one point below; anything else is handed to tier 2, where PLECS decides."""
    from . import quick_screen
    eff = item["efficiency"]
    tier = item.get("tier", "engineering")
    limit = float(eff["minimum"])
    out = {"id": item["id"], "text": item.get("text"), "calls": [], "tier": tier}

    def load(p):
        quick_screen.refuse(ws._path(p), "效率证据")
        return json.loads(ws._path(p).read_text(encoding="utf-8"))

    try:
        main = load(eff["path"])
    except (OSError, ValueError) as exc:
        out.update(status="open", pieces=[], missing=[f"效率估算文件读不出来：{str(exc).splitlines()[0][:300]}"])
        return out
    out["_report"] = main
    basis = (main.get("provenance") or {}).get("parameter_basis")
    pieces = [{"piece": "efficiency", "path": eff["path"], "value": main.get("efficiency"),
               "complete": main.get("complete"), "basis": basis}]
    out["pieces"] = pieces

    def opened(*why):
        out.update(status="open", missing=list(why))
        return out

    if not main.get("complete") or main.get("efficiency") is None:
        pieces[0]["status"] = "open"
        miss = main.get("missing") or []
        return opened("效率估算不完整：" + ("、".join(map(str, miss)) or "缺损耗项")
                      + "（先用 choose_parts 选型或补器件数据，再调 efficiency_estimate）")
    pieces[0]["status"] = "ok"
    if tier == "strict":
        return opened("二档（严格复核）的效率由 PLECS 定（第五节 3）：请在本机用 PLECS 跑")
    if not eff.get("half_step_path"):
        pieces.append({"piece": "half_step", "status": "missing",
                       "note": "缺步长减半那次的效率估算：把 max_step（和 fine_max_step）减半，同一窗口再调 efficiency_estimate"})
        return opened(pieces[-1]["note"])
    try:
        other = load(eff["half_step_path"])
    except (OSError, ValueError) as exc:
        pieces.append({"piece": "half_step", "status": "open", "note": str(exc).splitlines()[0][:300]})
        return opened("步长减半的效率估算读不出来")
    out["_half"] = other
    why = _same_estimate(main, other)
    if not other.get("complete") or other.get("efficiency") is None:
        why.append("步长减半的效率估算不完整")
    elif (other.get("provenance") or {}).get("parameter_basis") != basis:
        why.append("两份报告的器件参数口径不同（一份 max、一份 typ）")
    if why:
        pieces.append({"piece": "half_step", "status": "open", "path": eff["half_step_path"], "note": "；".join(why)})
        return opened("步长减半复核不成立：" + "；".join(why))
    a, b = float(main["efficiency"]), float(other["efficiency"])
    eta = min(a, b)
    change = abs(a - b)
    from .step_check import agree, agree_text
    held = agree([a, b], limit, None)
    converged = bool(held and held["agree"])
    verdicts = {("pass" if v - limit >= ENGINEERING_EFFICIENCY_MARGIN else
                 "fail" if limit - v >= ENGINEERING_EFFICIENCY_MARGIN else "near") for v in (a, b)}
    same = len(verdicts) == 1
    pieces.append({"piece": "half_step", "status": "ok" if converged and same else "differs",
                   "path": eff["half_step_path"], "value": b, "change": change, "agreement": held})
    out["value"] = eta
    if verdicts == {"near"}:
        return opened(f"效率 {a:.4%} / {b:.4%} 离限值 {limit:.4%} 不到 1 个百分点：一档不判，交二档 PLECS（第五节 3d）")
    if not converged:
        return opened(f"原步长与步长减半的效率不满足一档统一判法（第五节 2i：{agree_text(held)}）：再减半一次，"
                      "用新的两份报告再判")
    if not same:
        return opened("原步长与步长减半的效率落在不同档（合格、不到 1 个百分点、不合格）：未判定，交二档 PLECS")
    v = verdicts.pop()
    if v == "pass" and basis == "lower_bound":
        out.update(status="pass", note=f"一档效率：下限估算（器件手册取 max 列）{eta:.4%} 比限值 {limit:.4%} "
                                       "高至少 1 个百分点（第五节 3）")
    elif v == "fail" and basis == "typical":
        out.update(status="fail", note=f"一档效率：典型估算（器件手册取 typ 列）{eta:.4%} 比限值 {limit:.4%} "
                                       "低至少 1 个百分点（第五节 3）")
    elif v == "pass":
        opened(f"这份估算的器件参数口径是 {basis}，不是下限：判合格要所有器件取手册 max 列（operating.stat: max）重算")
    elif v == "fail":
        opened(f"这份估算的器件参数口径是 {basis}，不是典型值：下限低于限值不足以判不合格，"
               "用手册 typ 列（operating.stat: typ）重算，或交二档 PLECS")
    else:
        opened(f"效率估算 {eta:.4%} 离限值 {limit:.4%} 不到 1 个百分点：一档不判，交二档 PLECS（第五节 3）")
    return out

CASE_KEYS = {"output_current": ("A", 0.02), "output_power": ("W", 0.02), "storage_capacitance": ("F", 0.01),
             "load_resistance": ("Ω", 0.02)}
RANGE_END_SHARE = 0.05      # 3f iii: a short window's slow variable moves by at most 5 % of the range; an end point
RANGE_MIDDLE_SHARE = 0.10   # sits within that share of its end, the middle point within twice it of the middle
RANGE_AT_SHARE = 0.01       # a problem that names one bank voltage: the point's mean within 1 % of it
MIN_CYCLES = 100            # 3f iii: a short window holds at least 100 whole switching cycles


def _point_conditions(report: dict) -> dict:
    """The operating point an efficiency report was taken at, as plan_evidence compares it with a case."""
    op = report.get("operating") or {}
    outs = op.get("output") or []
    store = op.get("storage") or {}
    amps = math.fsum(r["current_mean_a"] for r in outs) if outs else None
    volts = outs[0].get("voltage_mean_v") if outs else None
    got = {"output_current": amps,
           "output_power": (report.get("output") or {}).get("watts"),
           "storage_capacitance": store.get("capacitance_f"),
           # a resistive load is named by its resistance: the current it draws follows the voltage
           "load_resistance": volts / amps if _num(volts) and _num(amps) and amps > 0 and len(outs) == 1 else None}
    cycles = [d.get("cycles") for d in report.get("devices") or [] if _num(d.get("cycles"))]
    if cycles:
        got["cycles"] = max(cycles)
    for k in ("voltage_start_v", "voltage_mean_v", "voltage_end_v"):
        if _num(store.get(k)):
            got[k] = store[k]
    return got


def _matches(case: dict, got: dict) -> bool:
    for key, want in case.items():
        have = got.get(key)
        if not _num(have) or abs(have - want) > CASE_KEYS[key][1] * max(abs(want), 1e-9):
            return False
    return True


def _conditions_text(got: dict) -> str:
    parts = []
    if _num(got.get("output_current")):
        parts.append(f"输出 {got['output_current']:.4g} A")
    if _num(got.get("output_power")):
        parts.append(f"{got['output_power']:.4g} W")
    if _num(got.get("load_resistance")):
        parts.append(f"负载 {got['load_resistance']:.4g} Ω")
    if _num(got.get("storage_capacitance")):
        parts.append(f"电容组 {got['storage_capacitance']:.4g} F")
    if _num(got.get("voltage_mean_v")):
        parts.append(f"电容组 {got['voltage_start_v']:.4g}→{got['voltage_end_v']:.4g} V")
    return "，".join(parts) or "没有工作点记录"


def _case_text(case: dict) -> str:
    return "，".join(f"{k} = {v:g} {CASE_KEYS[k][0]}" for k, v in case.items())


def _measured(points: list[dict]) -> str:
    return "；".join(f"{p['label']} {_conditions_text(p['got'])}" for p in points)


def _in_range(rng: dict, got: dict) -> bool:
    """Whether a point's bank voltage lies in the problem's window (a little past either end allowed)."""
    v = got.get("voltage_mean_v")
    if "at" in rng:
        return abs(v - rng["at"]) <= RANGE_AT_SHARE * rng["at"]
    lo, hi = sorted((float(rng["from"]), float(rng["to"])))
    return lo - RANGE_END_SHARE * (hi - lo) <= v <= hi + RANGE_END_SHARE * (hi - lo)


def _flaws(rng: dict | None, p: dict) -> list[str]:
    """Why one point is no short window of a slow process (第五节 3f iii)."""
    if not rng or "at" in rng:
        return []
    span = abs(float(rng["from"]) - float(rng["to"]))
    why = []
    moved = abs(p["got"]["voltage_start_v"] - p["got"]["voltage_end_v"])
    if moved > RANGE_END_SHARE * span:
        why.append(f"{p['label']}：窗内电容组电压变了 {moved:.3g} V，超过覆盖范围 {span:.3g} V 的 5%（第五节 3f iii），缩短窗口")
    cycles = p["got"].get("cycles")
    if not _num(cycles):
        why.append(f"{p['label']}：报告里没有窗口内的开关周期数，用新版 efficiency_estimate 重算")
    elif cycles < MIN_CYCLES:
        why.append(f"{p['label']}：窗口只有 {cycles:g} 个开关周期，第五节 3f iii 要求至少 {MIN_CYCLES} 个完整周期"
                   f"（efficiency_estimate 的 window 写 \"last:{MIN_CYCLES}\" 或更长）")
    return why


def _coverage(eff: dict, points: list[dict], limit: float) -> list[str]:
    """What keeps a set of valid passing points from standing for the item (第五节 3f; audit 2026-12-01).

    1. every operating point the problem names (load current or resistance, power, bank capacitance) has a point;
    2. on a slow process (range from -> to) each case has points at both ends and the middle (3f iii);
    3. two neighbouring points whose efficiencies differ by more than a tenth of the nearest one's distance
       to the limit need a point between them (3f v): the lowest may lie there."""
    why = []
    rng = eff.get("range")
    for case in eff["cases"]:
        name = _case_text(case)
        hit = [p for p in points if _matches(case, p["got"])]
        if not hit:
            why.append(f"工况 {name} 没有对应的效率点" + (f"（各点实测：{_measured(points)}）" if points else ""))
            continue
        if not rng or "at" in rng:
            continue
        a, b = float(rng["from"]), float(rng["to"])
        span = abs(a - b)
        for where, share in ((a, RANGE_END_SHARE), ((a + b) / 2, RANGE_MIDDLE_SHARE), (b, RANGE_END_SHARE)):
            if not any(abs(p["got"]["voltage_mean_v"] - where) <= share * span for p in hit):
                why.append(f"工况 {name}：缺电容组 {where:.4g} V 附近的点（两端和中点都要有，第五节 3f iii）")
        read = sorted((p for p in hit if _num(p["value"])), key=lambda p: p["got"]["voltage_mean_v"])
        for x, y in zip(read, read[1:]):
            gate = 0.1 * min(x["value"] - limit, y["value"] - limit)
            if abs(x["value"] - y["value"]) > gate:
                why.append(f"工况 {name}：{x['got']['voltage_mean_v']:.4g} V 和 {y['got']['voltage_mean_v']:.4g} V 两点效率差 "
                           f"{abs(x['value'] - y['value']):.3%}，超过离限值较近一点到限值距离的十分之一 {max(gate, 0):.3%}"
                           "（第五节 3f v）：在两点之间加核一点")
    return why


def _one_design(points: list[dict]) -> list[str]:
    """Every point of one item is the same power stage, parts and control, read with the same device data.
    The load, the bank, the initial values and the step may differ from point to point (review of #354:
    a 13 V point of an earlier design stood beside 12 V and 11 V points of the final one)."""
    if len(points) < 2:
        return []
    from .efficiency import STAGE_VERSION
    prov = [p["report"].get("provenance") or {} for p in points]
    old = [p["label"] for p, v in zip(points, prov)
           if not v.get("stage_sha256") or v.get("stage_version") != STAGE_VERSION
           or (p.get("half") and (p["half"].get("provenance") or {}).get("stage_version") != STAGE_VERSION)]
    if old:
        return ["、".join(old) + f"：报告（原步或步长减半那份）里没有第 {STAGE_VERSION} 版功率级指纹（provenance.stage_sha256、"
                "stage_version；旧版指纹没算电路自己的电源、限流、使能和它们的波形），几个工作点是不是同一设计核对不了："
                "用新版 efficiency_estimate 把这些点的原步和步长减半都重算"]
    why = []
    groups = {}
    for p, v in zip(points, prov):
        groups.setdefault(v["stage_sha256"], []).append(p["label"])
    if len(groups) > 1:
        why.append("几个工作点不是同一设计（功率级的元件、寄生参数、接线、给定或控制不同）："
                   + "；".join("、".join(g) for g in groups.values()) + "。每个点都要用同一版电路，只改负载、电容组和初值")
    files = {v.get("power_file_sha256") for v in prov}
    if len(files) > 1:
        why.append("几个工作点用的器件数据（power_file）不同")
    return why


# how plan_evidence chose the design when no candidate_id was given (AgentWorkspace._efficiency_target)
INFERRED_TARGET = {"run": "最近一次仿真", "review": "最近一次设计评审", "checkpoint": "最近一次仿真的批次快照",
                   "only_candidate": "唯一的电路候选"}


def _stage_mismatches(points, target):
    """Check even a single point and its twin. _one_design only compares points to one another."""
    why = []
    for point in points:
        for key, name in (("report", "原步"), ("half", "半步")):
            report = point.get(key)
            if not report:
                continue  # the reader already reports missing files and incomplete evidence
            prov = report.get("provenance") or {}
            stage = prov.get("stage_sha256")
            if not stage or prov.get("stage_version") != target["stage_version"]:
                reason = "缺少可比的功率级和控制器版本"
            else:
                source = prov.get("source_stage_sha256", stage) if report.get("point") else stage
                if source == target["stage_sha256"]:
                    continue
                reason = f"功率级或控制器版本 {str(source)[:12]} 与所选版本 {target['stage_sha256'][:12]} 不同"
            why.append(f"{point['label']}（{name}）{reason}，请用当前设计重新运行 efficiency_estimate")
    if why and target.get("source") in INFERRED_TARGET:
        # an inferred design can be the wrong one (a switching-window variant run after the design): say so,
        # or rerunning efficiency_estimate as asked gives the same digest again (#497 review)
        why.append(f"没有指定 candidate_id，这里按{INFERRED_TARGET[target['source']]}的电路 "
                   f"{str(target.get('candidate_id'))[:12]} 核对；交付电路不是它时，传交付电路的 candidate_id 再核对")
    return why


def efficiency_item(ws, item: dict, *, target=None) -> dict:
    """An efficiency item (docs/acceptance/README.md 第五节 3, 3f): one point or a set of points.

    Each point is judged as before (lower bound one point above the limit passes it, typical estimate one
    point below fails it, the half-step twin must agree).  Only the points of the cases the problem names
    count (``cases``, matched by what each point measured), and on a bank only those inside the problem's
    range of bank voltage (``range``, required whenever the circuit has a bank).  The counted points must
    be one design.  Any counted valid point that fails fails the item; the item passes only when every
    counted point is valid and passes and the points cover the cases, and on a slow process both ends and
    the middle of the range (``_coverage``).  Before 2026-12-01 a single window of the caller's choosing
    could pass the item, and a point of another load could fail it."""
    eff = item["efficiency"]
    tier = item.get("tier", "engineering")
    limit = float(eff["minimum"])
    raw = eff.get("points") or [{k: eff[k] for k in ("path", "half_step_path") if k in eff}]
    many = len(raw) > 1
    out = {"id": item["id"], "text": item.get("text"), "calls": [], "tier": tier, "pieces": []}
    if target:
        out["design_binding"] = dict(target)
        if target.get("status") == "unavailable":
            return {**out, "status": "open", "missing": [target["note"]]}
    points = []
    for n, point in enumerate(raw, 1):
        label = point.get("label") or (f"点 {n}" if many else "该点")
        got = _efficiency_point(ws, {**item, "efficiency": {**{k: point[k] for k in ("path", "half_step_path") if k in point},
                                                          "minimum": limit}})
        report = got.pop("_report", None) or {}
        half = got.pop("_half", None)
        points.append({"label": label, "path": point["path"], "status": got["status"], "value": got.get("value"),
                       "result": got, "report": report, "half": half, "got": _point_conditions(report)})
        out["pieces"] += [{**piece, **({"point": label} if many else {})} for piece in got.get("pieces", [])]
    if target and target.get("stage_sha256"):
        if why := _stage_mismatches(points, target):
            # Off-design reports must not contribute a verdict or a worst value, including a failure.
            out["design_binding"]["status"] = "mismatch"
            return {**out, "status": "open", "missing": why, "pieces": [], "counted": []}
        out["design_binding"]["status"] = "matched" if all(p["report"] for p in points) else "unavailable"
    out["points"] = [{"label": p["label"], "path": p["path"], "status": p["status"], "value": p["value"],
                      "conditions": _conditions_text(p["got"])} for p in points]

    def opened(why):
        out.update(status="open", missing=why)
        values = [p["value"] for p in points if _num(p["value"])]
        if values:
            out["value"] = min(values)
        return out

    old = [p["label"] for p in points if p["report"] and not p["report"].get("operating")]
    unread = [p for p in points if not p["report"] or (p["label"] in old and p["status"] != "pass")]
    if unread or old:
        return opened([(f"{p['label']}：" if many else "") + m for p in unread for m in p["result"].get("missing", [])]
                      + (["、".join(old) + "：效率报告里没有工作点记录（operating），用新版 efficiency_estimate 重算后再判"]
                         if old else []))
    cases = eff.get("cases")
    if not cases:
        return opened(["写明原题这一项要求的工况 cases（每条可含 output_current、load_resistance、output_power、"
                       "storage_capacitance；单一额定工况也写一条，恒阻负载写阻值）：只有对得上题目工况的点才算数，"
                       "工具按每个点实测的输出电流、负载阻值、功率和电容组容量核对；各点实测：" + _measured(points)])
    rng = eff.get("range")
    banked = [p for p in points if _num(p["got"].get("voltage_mean_v"))]
    if banked and not rng:
        return opened(["电路有储能组（" + _measured(banked[:1]) + "）：写明原题取样窗里电容组的电压 range。"
                       "放电或充电整段写 {\"from\": 13.0, \"to\": 11.0}，每个工况在两端和中点各交一个短窗（第五节 3f）；"
                       "原题只在一个电容电压下测写 {\"at\": 12.0}。工具读不到题目的取样窗，不写不判"])
    counted, stray = [], []
    for p in points:
        if not any(_matches(c, p["got"]) for c in cases):
            stray.append(f"{p['label']}（{_conditions_text(p['got'])}）不是题目要求的工况")
        elif rng and not _num(p["got"].get("voltage_mean_v")):
            stray.append(f"{p['label']}：读不到电容组电压（电路 bench 要有 storage 和 storage_voltage 测点）")
        elif rng and not _in_range(rng, p["got"]):
            stray.append(f"{p['label']}：电容组 {p['got']['voltage_mean_v']:.4g} V 不在题目的取样范围里")
        else:
            counted.append(p)
    out["counted"] = [p["label"] for p in counted]
    if stray:
        out["not_counted"] = stray
    if why := _one_design(counted):
        return opened(why)
    flaws = {p["label"]: _flaws(rng, p) for p in counted}
    valid = [p for p in counted if not flaws[p["label"]]]
    failed = [p for p in valid if p["status"] == "fail"]
    if failed:
        worst = min(failed, key=lambda p: p["value"])
        out.update(status="fail", value=worst["value"],
                   note=(f"{worst['label']}（{_conditions_text(worst['got'])}）：" if many else "") + worst["result"].get("note", ""))
        return out
    why = [w for p in counted for w in flaws[p["label"]]]
    why += [(f"{p['label']}：" if many else "") + m for p in valid if p["status"] != "pass" for m in p["result"].get("missing", [])]
    why += _coverage(eff, counted, limit)
    if stray and why:
        why.append("没有计入的点：" + "；".join(stray))
    if why:
        return opened(why)
    worst = min(counted, key=lambda p: p["value"])
    span = (f"电容组 {rng['from']:g}→{rng['to']:g} V 两端和中点" if rng and "from" in rng
            else f"电容组 {rng['at']:g} V" if rng else "")
    out.update(status="pass", value=worst["value"],
               note=(f"一档效率：题目工况 {len(cases)} 个" + (f"、{span}" if span else "") + f"，{len(counted)} 个点的下限估算最低 "
                     f"{worst['value']:.4%}（{worst['label']}，{_conditions_text(worst['got'])}），比限值 {limit:.4%} 高至少 1 个百分点"
                     "（第五节 3、3f）；工作方式切换点（升降压互转、电感电流断续、限流介入）两侧的点由调用方加，工具认不出切换点"
                     + ("。没有计入的点：" + "；".join(stray) if stray else "")))
    return out


def _lead_from(segment: dict, cw) -> float:
    """The lead-in that makes a recheck of ``segment`` over ``cw`` restart no later than it did."""
    return max(0.0, float(cw[0]) - float(segment["restart_s"]))


def _segment_half_step(piece, path, segment, r, cw, calls, *, run, left, should_stop, deadline,
                       tier: str = "strict") -> None:
    """Halve the switching segment's step and record interval; delta stands only if the reading holds.

    Tier 2 (strict): the same test as the tool's own half-step check, a change within 2 % of the
    reading holds; a whole-window statistic also holds when the verdict is the same and its margin is
    at least ten times the change.  Tier 1: the one test of 第五节 2i (step_check.agree) for every
    statistic.  The larger of the two deltas is the one used."""
    from . import model_compare
    from .spice import SpiceCancelled, SpiceError, SpiceTimeout
    got = piece["delta"]
    if got.get("status") == "fail":
        return
    h = segment["max_step_s"] / 2
    rec = segment["record_step_s"] / 2
    keep = segment.get("kept_averaged")
    # the twin must start no later than the segment it rechecks (run() binds the same through lead_s)
    twin = model_compare.find(path, cw, h, keep, record_step_s=rec, start_by=segment["restart_s"])
    if twin is None and run and (deadline is None or left() > 5):
        try:
            twin = model_compare.run(path, cw, lead_s=_lead_from(segment, cw), max_step_s=h, record_step_s=rec,
                                     keep_averaged=keep, budget_s=left(), deadline=deadline, should_stop=should_stop)
        except SpiceCancelled:
            raise
        except (SpiceTimeout, SpiceError, model_compare.CompareError) as exc:
            piece["half_step_note"] = "开关级对照段的步长减半复核这次没跑完：" + str(exc).splitlines()[0][:300]
    if twin is None:
        args = {**{k: r[k] for k in ("path", "signals", "statistic", "minimum", "maximum", "frequency_hz",
                                     "cycle_signal", "harmonics", "unit") if r.get(k) is not None},
                "window": cw, "max_step_s": h, "record_step_s": rec,
                "lead_s": _lead_from(segment, cw),
                **({"keep_averaged": keep} if keep else {})}
        try:
            est = model_compare.estimate(path, cw, lead_s=_lead_from(segment, cw), max_step_s=h, record_step_s=rec,
                                         keep_averaged=keep)
            secs = None if est["seconds"] is None else round(est["seconds"])
        except model_compare.CompareError:
            secs = None
        call = {"tool": "compare_models", "arguments": args, "estimated_s": secs}
        if secs is None or secs > 100:
            call["arguments"]["background"] = True
        calls.append(call)
        piece.update(status="missing", half_step={"status": "missing", "max_step_s": h},
                     note=piece.get("half_step_note") or
                     f"缺开关级对照段的步长减半复核（最大步长 {h:.3g} s、记录间隔 {rec:.3g} s，规则 2b）：δ 用到的开关级读数也要复核")
        return
    other = compare_readings(path, twin, r["signals"], r["statistic"], cw, minimum=r.get("minimum"),
                             maximum=r.get("maximum"), frequency_hz=r.get("frequency_hz"),
                             cycle_signal=r.get("cycle_signal"), harmonics=r.get("harmonics"), unit=r.get("unit"))
    rows, worst = {}, None
    ok = True
    for ch, row in got["channels"].items():
        o = other["channels"].get(ch)
        if o is None:
            ok = False
            continue
        a, b = row["switching"], o["switching"]
        change = abs(b - a)
        if r["statistic"] == "samples":
            change = max(abs(o["switching_min"] - row["switching_min"]), abs(o["switching_max"] - row["switching_max"]))
            a = max(abs(row["switching_min"]), abs(row["switching_max"]))
        within = change <= SEGMENT_STEP_TOLERANCE * abs(a)
        by_margin = (r["statistic"] in WHOLE_WINDOW and other["status"] == got["status"]
                     and row.get("margin") is not None and row["margin"] >= 10 * change)
        held = _agrees([row, o], r) if tier == "engineering" else None
        rows[ch] = {"switching": row["switching"], "switching_half_step": o["switching"], "change": change,
                    "converged": within, "settled_by_margin": by_margin and not within}
        if held is not None:
            # tier 1 (第五节 2i): one test for every statistic, in place of the 2 % and the margin rule
            rows[ch].update(agreement=held, rule="engineering")
            ok = ok and held["agree"] and other["status"] == got["status"]
        else:
            ok = ok and (within or by_margin)
        # the larger delta of the two runs is the one used
        for k in ("delta", "delta_min", "delta_max"):
            if k in o and o[k] > row.get(k, 0):
                row[k] = o[k]
        if worst is None or change > rows[worst]["change"]:
            worst = ch
    piece["half_step"] = {"status": "ok" if ok else "differs", "max_step_s": twin["max_step_s"],
                          "path": twin["path"], "channels": rows, "worst_channel": worst}
    if (not ok and tier == "engineering" and other["status"] != "fail"
            and got.get("status") == other.get("status")):
        if _quarter_step(piece, path, segment, twin, got, other, rows, r, cw, calls, run=run, left=left,
                         should_stop=should_stop, deadline=deadline):
            return
    if other["status"] == "fail":
        piece.update(status="fail", delta=other)
    elif not ok:
        how = ("两次读数不满足一档统一判法（在界限同一侧、差距小于离界限距离的十分之一，第五节 2i）"
               if tier == "engineering" else "步长减半后读数变化超过 2%")
        piece.update(status="differs", note=f"开关级对照段{how}（{worst}）：δ 未收敛，再把 max_step_s 减半跑一段")


NUMERIC_SAME = 1e-9            # relative: two readings this close are the same number
LOCAL_GRID = 0.7               # 五.2h: the local run's record grid is not nested in the earlier ones


def _segment_or_call(piece, path, cw, h, rec, segment, r, calls, *, run, left, should_stop, deadline, what):
    """A switching segment with step h and record interval rec over cw: found, run, or its call listed."""
    from . import model_compare
    from .spice import SpiceCancelled, SpiceError, SpiceTimeout
    keep = segment.get("kept_averaged")
    found = model_compare.find(path, cw, h, keep, record_step_s=rec, start_by=segment["restart_s"])
    if found is None and run and (deadline is None or left() > 5):
        try:
            found = model_compare.run(path, cw, lead_s=_lead_from(segment, cw), max_step_s=h, record_step_s=rec,
                                      keep_averaged=keep, budget_s=left(), deadline=deadline, should_stop=should_stop)
        except SpiceCancelled:
            raise
        except (SpiceTimeout, SpiceError, model_compare.CompareError) as exc:
            piece[what + "_note"] = what + " 这次没跑完：" + str(exc).splitlines()[0][:300]
    if found is None:
        args = {**{k: r[k] for k in ("path", "signals", "statistic", "minimum", "maximum", "unit") if r.get(k) is not None},
                "window": cw, "max_step_s": h, "record_step_s": rec,
                "lead_s": _lead_from(segment, cw),
                **({"keep_averaged": keep} if keep else {}), "background": True}
        calls.append({"tool": "compare_models", "arguments": args, "estimated_s": None})
    return found


def _agrees(rows: list[dict], r: dict) -> dict | None:
    """step_check.agree over one channel's switching readings at several steps (samples: its minima
    and its maxima, each against the limits); the worse of the two for samples."""
    from .step_check import agree
    lo, hi = r.get("minimum"), r.get("maximum")
    if r["statistic"] == "samples":
        parts = [agree([x["switching_min"] for x in rows], lo, hi), agree([x["switching_max"] for x in rows], lo, hi)]
        if any(p is None for p in parts):
            return None
        bad = [p for p in parts if not p["agree"]]
        return bad[0] if bad else min(parts, key=lambda p: p["needed"] - p["spread"])
    return agree([x["switching"] for x in rows], lo, hi)


def _change(a: dict, b: dict, statistic: str) -> float:
    if statistic == "samples":
        return max(abs(a["switching_min"] - b["switching_min"]), abs(a["switching_max"] - b["switching_max"]))
    return abs(a["switching"] - b["switching"])


def _same(change: float, value) -> bool:
    return change <= NUMERIC_SAME * max(abs(value), 1e-30)


def _worst_time(seg_path: Path, r: dict, cw) -> float | None:
    series = _margins(Path(seg_path), r, cw)
    if series is None:
        return None
    t, m = series
    return t[min(range(len(m)), key=m.__getitem__)]


def _quarter_step(piece, path, segment, twin, got, other, rows, r, cw, calls, *, run, left, should_stop,
                  deadline) -> bool:
    """Rule 五.2h/2i (tier 1): a reading whose two steps do not agree gets one more halving.

    It holds when all three runs give the same verdict and, channel by channel, the three readings
    agree by the one tier-1 test (step_check.agree: same side of the limits, spread under a tenth of
    the distance to the limit).  Whether the changes shrink is not asked: a ripple's peak-to-peak
    jitters by a millivolt from step to step (36.29 / 37.29 / 36.16 mVpp against 80 mV) and that
    says nothing about the verdict.  Three nested record grids can miss the same narrow spike, so a
    fourth, local run round the worst point of the third (two switching periods either side) records
    on a grid that is finer and not nested in the others; its reading and the third's must agree the
    same way.  True when it decided the piece (held, failed, or is missing and its call is listed)."""
    h, rec = twin["max_step_s"] / 2, twin["record_step_s"] / 2
    kw = dict(run=run, left=left, should_stop=should_stop, deadline=deadline)
    quarter = _segment_or_call(piece, path, cw, h, rec, segment, r, calls, what="第三次减半", **kw)
    if quarter is None:
        piece.update(status="missing", note=piece.get("第三次减半_note") or
                     f"两次读数不满足一档统一判法：按一档（第五节 2h、2i）再减半一次（最大步长 {h:.3g} s、记录间隔 {rec:.3g} s），"
                     "三次读数一起按同一条判")
        return True
    third = compare_readings(path, quarter, r["signals"], r["statistic"], cw, minimum=r.get("minimum"),
                             maximum=r.get("maximum"), unit=r.get("unit"))
    if third["status"] == "fail":
        piece.update(status="fail", delta=third)
        return True
    held, worst = third["status"] == got["status"] == other["status"], None
    for ch, row in rows.items():
        o = third["channels"].get(ch)
        if o is None:
            held = False
            continue
        change = _change(o, other["channels"][ch], r["statistic"])
        three = _agrees([got["channels"][ch], other["channels"][ch], o], r)
        ok = bool(three and three["agree"])
        row.update(switching_quarter_step=o["switching"], change_quarter=change, agreement_three=three,
                   held_by_third=ok)
        held = held and ok
        for k in ("delta", "delta_min", "delta_max"):
            if k in o and o[k] > got["channels"][ch].get(k, 0):
                got["channels"][ch][k] = o[k]
        if worst is None or change > rows[worst]["change_quarter"]:
            worst = ch
    piece["half_step"].update(quarter_path=quarter["path"], quarter_max_step_s=quarter["max_step_s"],
                              status="ok" if held else "differs")
    if not held:
        piece.update(status="differs", note=f"三次步长的读数仍不满足一档统一判法（{worst}，第五节 2i）：这一段改用更小步长再跑，"
                                            "或改设计留出余量")
        return True
    # the local run round the worst point
    tw = _worst_time(Path(quarter["path"]), r, cw)
    fs = _switching_hz(_context_table(path))
    half = 2 / fs if fs else 50 * twin["record_step_s"]
    if tw is None:
        piece.update(status="open", note="找不到第三次减半记录里的最差点，无法在它附近加密复核（第五节 2h）")
        return True
    lw = [max(cw[0], tw - half), min(cw[1], tw + half)]
    lh, lrec = h / 2, rec * LOCAL_GRID / 2
    local = _segment_or_call(piece, path, lw, lh, lrec, segment, r, calls, what="最差点加密复核", **kw)
    if local is None:
        piece.update(status="missing", note=piece.get("最差点加密复核_note") or
                     f"三次步长的读数已满足一档统一判法，还缺最差点 {tw:.9g} s 前后两个开关周期的加密复核（最大步长 {lh:.3g} s、"
                     f"记录间隔 {lrec:.3g} s，与前几次的记录点错开，第五节 2h）")
        return True
    near = compare_readings(path, local, r["signals"], r["statistic"], lw, minimum=r.get("minimum"),
                            maximum=r.get("maximum"), unit=r.get("unit"))
    base = compare_readings(path, quarter, r["signals"], r["statistic"], lw, minimum=r.get("minimum"),
                            maximum=r.get("maximum"), unit=r.get("unit"))
    if near["status"] == "fail":
        piece.update(status="fail", delta=near)
        return True
    ok = near["status"] == base["status"]
    for ch, o in near["channels"].items():
        b = base["channels"].get(ch)
        if b is None:
            ok = False
            continue
        change = _change(o, b, r["statistic"])
        pair = _agrees([b, o], r)
        ok = ok and bool(pair and pair["agree"])
        rows.setdefault(ch, {}).update(change_local=change, agreement_local=pair)
        for k in ("delta", "delta_min", "delta_max"):
            if k in o and ch in got["channels"] and o[k] > got["channels"][ch].get(k, 0):
                got["channels"][ch][k] = o[k]
    piece["half_step"].update(local_path=local["path"], local_window_s=lw, local_max_step_s=lh,
                              local_record_step_s=lrec, status="ok" if ok else "differs")
    if not ok:
        piece.update(status="differs", note=f"最差点 {tw:.9g} s 附近加密后的读数与第三次不满足一档统一判法：窄峰没抓准，"
                                            "这一段用更小步长再跑（第五节 2h、2i）")
    return True


def _formal_values(path: Path, r: dict, reading: dict) -> dict:
    """{channel: value} of the item's own reading window ((min, max) for samples).

    Rule 4.3a puts delta on the reading that is judged.  For a steady item the comparison window is
    another window of the same operating point, so the formal reading is not the one compared."""
    if r["statistic"] == "samples":
        try:
            wave = _load(path, r["signals"], r.get("cycle_signal"))
            return _values(wave, r["signals"], "samples", reading.get("window_s") or r["window"],
                           unit=_unit_of(wave, r["signals"], r.get("unit")))
        except (ValueError, OSError):
            return {}
    return {ch: c.get("value") for ch, c in (reading.get("channels") or {}).items()}


def apply_delta(formal: dict, delta: dict, statistic: str, minimum, maximum, early_e: float = 0.0) -> dict:
    """The formal reading with each channel's delta (and the early-reading E) on its unfavourable side.

    Rule 4.3a: lower limits are judged on reading − δ, upper ones on reading + δ; rule 1c.iv adds E the
    same way.  A channel of the reading without a delta of its own is not covered."""
    rows, missing, worst = {}, [], None
    for ch, v in formal.items():
        d = (delta.get("channels") or {}).get(ch)
        if d is None or v is None:
            missing.append(f"通道 {ch} 没有自己的 δ")
            continue
        if statistic == "samples":
            lo_v, hi_v = v
            lo, hi = lo_v - d.get("delta_min", d["delta"]) - early_e, hi_v + d.get("delta_max", d["delta"]) + early_e
        else:
            lo, hi = v - d["delta"] - early_e, v + d["delta"] + early_e
        margin = min(lo - minimum if minimum is not None else math.inf,
                     maximum - hi if maximum is not None else math.inf)
        rows[ch] = {"reading": v, "delta": d["delta"], "E": early_e, "with_delta": [lo, hi], "margin": margin}
        if worst is None or margin < rows[worst]["margin"]:
            worst = ch
    status = "pass" if rows and not missing and rows[worst]["margin"] >= -1e-12 else "open"
    return {"rule": RULES + " 3a（δ 加在正式读数的不利方向" + ("，另加 1c.iv 的 E" if early_e else "") + "）",
            "channels": rows, "worst_channel": worst, "status": status, "missing": missing}


def steady_compare_window(path: Path, window, length: float, lead: float) -> list[float]:
    """Where to compare a steady quantity (rule 4.3a.ii): one rule window, both models steady before it.

    Any window of the same operating point serves; the cheapest one lies a lead-in after a state the
    averaged run saved.  It stays inside the reading window or the three steady windows just before it
    (the same operating point: rule 4.1b found them steady), else it is the reading window's last one."""
    from .long_run import load_checkpoints
    stem = path.name[:-len(".csv")]
    lo, hi = window[0] - 3 * length, window[1]
    best = [max(window[0], window[1] - length), window[1]]
    for c in load_checkpoints(path.with_name(stem + ".checkpoints.json")):
        a = c["t"] + lead
        if c["t"] >= lo - 1e-12 and a + length <= hi + 1e-12 and a - c["t"] <= best[0] - _restart_of(path, best, lead):
            best = [a, a + length]
    return best


def _restart_of(path: Path, window, lead: float) -> float:
    from .long_run import load_checkpoints
    stem = path.name[:-len(".csv")]
    usable = [c["t"] for c in load_checkpoints(path.with_name(stem + ".checkpoints.json")) if c["t"] <= window[0] - lead + 1e-12]
    return usable[-1] if usable else 0.0


def _brief(reading: dict) -> dict:
    keep = ("status", "value", "worst_signal", "window_s", "unit", "limits", "missing", "notes")
    return {k: reading[k] for k in keep if k in reading}


def _verdict(item, reading, pieces, calls, kind_of_model=None, formal=None) -> dict:
    out = {"id": item["id"], "text": item.get("text"), "pieces": pieces, "calls": calls, "reading": _brief(reading)}
    by = {p["piece"]: p for p in pieces}
    delta = by.get("model_delta", {}).get("delta")
    if delta and delta.get("status") == "fail":
        out.update(status="fail", note=delta["note"])
        return out
    if reading["status"] == "fail" and kind_of_model != "average":
        # an over-limit seen on a switching record stands without any recheck (measure_waveform)
        out.update(status="fail", note="开关级记录的读数越界：这是观察到的越界，保留波形；不需要再补复核来判它")
        return out
    gaps = []
    if reading["status"] == "fail":
        # only an averaged record gets here: its over-limit reading is not yet an observed violation
        gaps.append("读数：平均模型读数越界。按规则 四.3a，要开关级在同一状态下也越界才判不合格；"
                    "开关级在界内则两种模型结论不同，记未判定。先补开关级对照（calls 里的 compare_models）")
    elif reading["status"] != "pass":
        # a gap a piece below names already (the half-step recheck) is listed once, under that piece
        told = {p.get("note") for p in pieces[1:]}
        own = [m for m in reading.get("missing", []) if m not in told]
        if own or not reading.get("missing"):
            gaps.append("读数：" + ("；".join(own) or "未判定"))
    for p in pieces[1:]:
        if p.get("status") not in ("ok",):
            d = p.get("delta") or {}
            why = p.get("note") or "；".join(d.get("missing", [])) or d.get("note") or p.get("status")
            gaps.append({"half_step": "步长减半复核", "steady": "三窗判稳", "model_delta": "平均模型与开关级对照 δ",
                         "model": "模型"}[p["piece"]]
                        + "：" + str(why))
    early = by.get("steady", {}).get("early_reading")
    e = early["E"] if early else 0.0
    if early and not gaps and not early["below_gate"]:
        gaps.append(f"提前取样误差 E = {e:.6g} 不小于判稳门槛：不能缩短等待，照原文等够（规则 1c.iv）")
    lo, hi = (reading.get("limits") or [None, None])
    if not gaps and (delta or e) and (lo is not None or hi is not None):
        # rule 4.3a: delta goes on the formal reading, not only on the comparison window's
        stat = reading.get("statistic") or item["reading"]["statistic"]
        zero = {"channels": {ch: {"delta": 0.0, "delta_min": 0.0, "delta_max": 0.0} for ch in (formal or {})}}
        final = apply_delta(formal or {}, delta or zero, stat, lo, hi, e)
        out["final"] = final
        if final["status"] != "pass":
            worst = final["worst_channel"]
            if final["missing"]:
                gaps.append("正式读数加 δ：" + "；".join(final["missing"]))
            else:
                row = final["channels"][worst]
                what = "δ" + ("、E" if e else "")
                gaps.append(f"正式读数加上 {what} 后越界（{worst}：{row['with_delta'][0]:.6g}～{row['with_delta'][1]:.6g}，"
                            f"余量 {row['margin']:.6g}）：不能判合格；改用开关级直接跑这一项，"
                            + ("或照原文等够，" if e else "") + "或改设计留出余量")
    if gaps:
        out.update(status="open", missing=gaps)
        if calls:
            out["note"] = "缺的证据可以补：按 calls 的顺序调用（或 plan_evidence(run=true) 一次补齐），再调一次本工具"
    else:
        out.update(status="pass", note="读数、步长减半复核" + ("、三窗判稳" if "steady" in by else "")
                   + ("、平均模型与开关级对照 δ" if "model_delta" in by else "") + " 都齐，且都在界限内")
    return out


def wait_ends(run: bool, timeout_s: float | None, deadline: float | None = None) -> float | None:
    """When a call of ``plan`` made now has to be done: ``timeout_s``, or FOREGROUND_S when it runs anything; a
    background job by its own limit alone (spice.ends_after)."""
    from .spice import ends_after, first_end
    return first_end(deadline, ends_after(timeout_s if timeout_s is not None else FOREGROUND_S if run else None))


def plan(ws, items, *, run: bool = False, timeout_s: float | None = None, should_stop=None, target=None,
         deadline: float | None = None) -> dict:
    """``deadline`` (spice.ends_after): when the wait of the call this belongs to ends, if it began earlier."""
    deadline = wait_ends(run, timeout_s, deadline)
    check_items(items)
    results = []
    for item in items:
        try:
            results.append(evaluate(ws, item, run=run, deadline=deadline, should_stop=should_stop, target=target))
        except (ValueError, OSError) as exc:
            results.append({"id": item["id"], "status": "open", "missing": [f"这一项读不出来：{str(exc).splitlines()[0][:300]}"],
                            "pieces": [], "calls": []})
    counts = {s: sum(1 for x in results if x["status"] == s) for s in ("pass", "fail", "open")}
    calls = _merge_calls(results)
    total = sum(c.get("estimated_s") or 0 for c in calls)
    out = {"rules": RULES, "summary": counts, "items": results, "next_steps": calls}
    if calls:
        out["note"] = (f"还缺 {len(calls)} 份可以补的证据，估计合计约 {math.ceil(total / 60)} 分钟"
                       "（几项共用的一份只算一次）。plan_evidence 加 run=true 会按顺序补；加 background=true 在后台补，"
                       "期间可以做别的，用 job_status 取结果")
    return out


def _merge_calls(results) -> list[dict]:
    """The calls of every item, each piece of evidence once.

    Items read off the same averaged run usually want the same recheck window or the same switching
    segment (rule 4.3a.v: one segment serves every reading inside it); running it once is enough, so
    the call names every item it serves and the total time counts it once."""
    seg_keys = ("path", "window", "lead_s", "max_step_s", "record_step_s", "keep_averaged")
    merged, seen = [], {}
    for x in results:
        for c in x["calls"]:
            a = c.get("arguments") or {}
            if c["tool"] == "compare_models":
                key = (c["tool"], dumps({k: a.get(k) for k in seg_keys}))
            else:
                key = (c["tool"], dumps(a))
            if key in seen:
                first = seen[key]
                first.setdefault("serves", []).append(x["id"])
                continue
            c = {**c, "serves": [x["id"]]}
            seen[key] = c
            merged.append(c)
    for c in merged:
        if c["tool"] == "compare_models" and len(c["serves"]) > 1:
            c["note"] = (f"这段开关级对照可供 {'、'.join(c['serves'])} 共用（规则 3a.v）：跑完这一次后，"
                         "再调 plan_evidence 或用各项自己的通道和统计量调 compare_models，会直接沿用")
    return merged


def dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False)
