"""Read-only design diagnostics on the actual case excitation. Never publish a batch or a verdict."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import (continuation, cycle_record, design_margin, design_spec, long_run, spec_run, spice,
               step_check, waveform_readout)
from .long_run import Part

# The slow-grid experiment kept 0.5 s at either end, the 20 ms before each
# change and 80 ms of settling. Only relax intervening DC plateaux, by at most 5x.
BOOKEND = .5
BEFORE, AFTER = .020, .080
RELAX, MAX_SLOW = 5, .001
# Resolve each ramp in ten or more steps. Include a shoulder on either side
# for the response, bounded in samples even for a nanosecond switch.
RAMP_SAMPLES, MAX_EDGE_STEP = 10, 1e-6
SHOULDER, SHOULDER_STEPS = 1e-4, 1000
# Each distinct edge may require five ngspice starts. Keep PWM and large pulse trains out.
MAX_EDGES = 64


class Unsafe(ValueError):
    """The recorded case cannot support a shortcut."""


@dataclass(frozen=True)
class Edge:
    source: str
    start: float
    stop: float

    def band(self):
        step = min(MAX_EDGE_STEP, (self.stop - self.start) / RAMP_SAMPLES)
        pad = min(SHOULDER, SHOULDER_STEPS * step)
        return self.start - pad, self.stop + pad, step


def edges(text: str) -> list[Edge]:
    """All real changes of independent PWL sources, including gate and load drives.
    Same generated syntax and SPICE suffixes as continuation.phase_two.
    """
    found = []
    for line in continuation._join(text)[1:]:
        line = line.strip()
        if line.lower() == ".control":
            break
        if not line or line[0].lower() not in ("v", "i"):
            continue
        if re.search(r"\b(?:PULSE|SIN|SINE|EXP|SFFM|AM|TRNOISE|TRRANDOM)(?:\s*\(|\s+[-+.\d])", line, re.I):
            raise Unsafe("周期源或非阶跃源需要原排程")
        if not re.search(r"\bPWL\b", line, re.I):
            continue
        match = re.search(r"\bPWL\s*\(([^()]+)\)$", line, re.I)
        if not match:
            raise Unsafe("无法独立核对重复或延迟 PWL")
        source = line.split()[0]
        try:
            values = [spice.number(v, source) for v in match[1].replace(",", " ").split()]
        except spice.SpiceError as exc:
            raise Unsafe("无法核对 PWL 时刻或电平") from exc
        if len(values) < 4 or len(values) % 2 or values[0] != 0:
            raise Unsafe("源的变化时刻不完整")
        points = list(zip(values[::2], values[1::2]))
        for (a, x), (b, y) in zip(points, points[1:]):
            if b <= a:
                raise Unsafe("PWL 时刻须递增")
            if x != y:
                found.append(Edge(source, a, b))
                if len(found) > MAX_EDGES:
                    raise Unsafe("切换次数过多，保留原排程")
    return sorted(found, key=lambda e: e.start)


def schedule(original: list[Part], changes: list[Edge]) -> list[Part]:
    """Preserve every existing boundary. Merge overlapping windows using the smallest step."""
    if not changes:
        raise Unsafe("未找到实际阶跃")
    stop = original[-1].stop
    if any(not 0 <= e.start < e.stop <= stop for e in changes):
        raise Unsafe("激励超出工况时间范围")
    protected = [(0., BOOKEND), (stop - BOOKEND, stop)]
    protected.extend((e.start - BEFORE, e.stop + AFTER) for e in changes)
    # Keep the measurement tail of a late outage or a load change on the original clock.
    last = max(e.stop for e in changes)
    if last > BOOKEND + AFTER:
        protected.append((last, stop))
    fine = [e.band() for e in changes]
    parts = []
    for part in original:
        bands = [(a, b, part.step) for a, b in protected] + fine
        cuts = sorted({part.start, part.stop, *(v for a, b, _ in bands for v in (a, b)
                                             if part.start < v < part.stop)})
        regions = []
        for a, b in zip(cuts, cuts[1:]):
            step = min((h for l, r, h in bands if l < b and r > a),
                       default=max(part.step, min(RELAX * part.step, MAX_SLOW)))
            if regions and regions[-1][2] == step:
                regions[-1] = regions[-1][0], b, step
            else:
                regions.append((a, b, step))
        for a, b, h in regions:
            # A brief plateau between two changes is still part of the transient.
            if h > part.step and b - a < 2 * BOOKEND:
                h = part.step
            # End exactly at the handover so a clipped grid cannot create a gap.
            count = max(1, math.ceil((b - a) / h - long_run.GRID_TOL))
            dt = (b - a) / count
            limit = part.max_step * (min(RELAX, dt / part.step) if h > part.step else 1)
            parts.append(Part(a, b, dt, min(limit, dt)))
    return parts


def _native(path, end):
    """Validate the binary time/current stream before ngspice linearizes it."""
    import numpy as np
    try:
        handle = path.open("rb")
    except FileNotFoundError as exc:
        raise Unsafe("未生成原始峰值记录") from exc
    with handle as stream:
        try:
            remaining = cycle_record._header(stream, 2)
        except ValueError as exc:
            raise Unsafe("原始峰值记录的表头无效") from exc
        last = -math.inf
        while remaining:
            n = min(remaining, cycle_record.CHUNK_VALUES // 2)
            data = np.fromfile(stream, dtype="=f8", count=n * 2)
            if len(data) != n * 2:
                raise Unsafe("原始峰值记录被截断")
            times, values = data.reshape(n, 2).T
            if not np.isfinite(data).all() or times[0] < 0 or times[0] <= last or (np.diff(times) <= 0).any():
                raise Unsafe("原始峰值记录时刻或读数异常")
            last = times[-1]
            remaining -= n
            yield times, values
        if stream.read(1) or not math.isclose(last, end, rel_tol=1e-9, abs_tol=8 * math.ulp(end)):
            raise Unsafe("原始峰值记录未覆盖分段或有多余内容")


def _peaks(segments, wave, signal, changes):
    """Keep both the signed sample of greatest magnitude and its time, globally and at each ramp."""
    import numpy as np
    windows = [(0., segments[-1][3]), *(e.band()[:2] for e in changes)]
    readings = [{} for _ in windows]

    def add(clock, current, key):
        for item, (left, right) in zip(readings, windows):
            if right < clock[0] or left > clock[-1]:
                continue
            a = clock.searchsorted(left)
            b = clock.searchsorted(right, side="right")
            if b > a:
                j = a + np.argmax(np.abs(current[a:b]))
                if key not in item or abs(current[j]) > abs(item[key]):
                    item[key] = float(current[j])
                    item[key + "_at_s"] = float(clock[j])

    add(np.asarray(wave.t), np.asarray(wave.column(signal)), "sample_A")
    for raw, start, step, stop, _ in segments:
        for t, y in _native(raw.with_name(cycle_record.NATIVE), continuation.span(start, stop, step)):
            add(t + start, -y if signal.startswith("-") else y, "native_A")
    if any("native_A" not in r or "sample_A" not in r for r in readings):
        raise Unsafe("峰值观察窗缺少原始点或采样点")
    return readings


def _trace(deck, parts, changes, signal, engine, stage, timeout, should_stop):
    stage.mkdir()
    name = spec_run.Wave.resolve(deck.columns[1:], signal)
    # Reuse the cycle recorder on just the bound current. Do not register an
    # acceptance record, use a progress cache or alter the normal cycle recipe.
    text = cycle_record.program(replace(deck, columns=[deck.columns[0], name]))
    observed = replace(deck, text=text, notes=list(deck.notes))
    budget = min(timeout, deck.limits["timeout_s"] or timeout)
    segments = long_run.run(observed, engine, stage, timeout, should_stop, parts=parts, budget_s=budget)
    with spice.waveform_output(stage / "waveforms.csv") as stream:
        writer = csv.writer(stream)
        writer.writerow(deck.columns)
        spice.write_segments(writer, deck.columns, segments)
    wave = spec_run.Wave(stage / "waveforms.csv", {})
    peaks = _peaks(segments, wave, signal, changes)
    actual = json.loads((stage / "parts.json").read_bytes())
    return wave, dict(parts=actual, peaks=peaks, samples=len(wave.t))


# The default half-step tolerance is used as an alarm for an instantaneous
# current, never as a substitute for the spec's actual statistic or criterion.
PEAK_TOL = step_check.DEFAULT_TOLERANCE
# A number within one per mille of a non-zero limit gets an original run even
# if rounded readings happen to agree. This only controls diagnostic routing.
NEAR_LIMIT = .001


def concerns(first, second, inds):
    issues = []
    for i, (one, two) in enumerate(zip(first["peaks"], second["peaks"], strict=True)):
        values = [v[k] for v in (one, two) for k in ("sample_A", "native_A")]
        if max(values) - min(values) > PEAK_TOL * max(map(abs, values)):
            issues.append(("全程" if not i else f"边沿 {i}") + "的原始、记录或减半步长电流峰值不一致")
    for key, row in first["measurements"].items():
        other = second["measurements"][key]
        if row["status"] != other["status"]:
            issues.append(key + " 的两档读数跨线或证据不一致")
        values = row["value"], other["value"]
        if None in values:
            if values[0] != values[1]:
                issues.append(key + " 缺一档读数")
            continue
        bounds = design_margin.bounds_of(inds[key])
        check = step_check.agree(values, *bounds)
        if check and (not check["agree"] or any(
                abs(v - b) <= NEAR_LIMIT * abs(b) for b in bounds if b is not None for v in values)):
            issues.append(key + " 贴近限值或步长减半后余量不稳定")
    return issues


def _measure(wave, bench, ctx, spec, case, inds):
    wave.bench = bench
    wave.period_s = None
    readings = {}
    for key in case.indicators:
        ind = inds[key]
        try:
            row = spec_run.judge(ind, wave, ctx, spec)
            spec_run.apply_transient_rule(ind, row, ctx)
            if unseen := spec_run.switching_only(ind, row, ctx, spec, bench):
                row["switching_only"] = unseen
                spec_run.apply_switching_rule(ind, row, ctx, spec)
        except spec_run.SpecRunError as exc:
            row = dict(status="open", value=None, unit=design_spec.QUANTITIES[ind["quantity"]].unit, note=str(exc))
        readings[key] = dict(value=row["value"], unit=row["unit"], status=row["status"])
    return readings


def _attempt(deck, changes, parts, bench, ctx, spec, case, inds, engine, folder, timeout, should_stop, report):
    signal = bench["probes"]["input_current"]
    passes = []
    for mode in ("base", "half"):
        wave, run = _trace(deck, parts, changes, signal, engine, folder / mode, timeout, should_stop)
        measured = _measure(wave, bench, ctx, spec, case, inds)
        del wave
        # No pass/fail records, report.json or references usable as acceptance evidence.
        report[mode] = run
        passes.append(dict(peaks=run["peaks"], measurements=measured))
        if any(p.get("stops") for p in run["parts"]):
            raise Unsafe("分段求解发生步长重试，改用原排程核对")
        parts = [replace(p, step=p.step / 2, max_step=p.max_step / 2) for p in parts]
    first, second = passes
    report["readings"] = {
        k: dict(value=r["value"], unit=r["unit"], half=second["measurements"][k]["value"],
                missing_evidence=any(a["measurements"][k]["status"] == "open" for a in passes))
        for k, r in first["measurements"].items()}
    return concerns(first, second, inds)


def run(layout, spec, case_id, *, base_dir=None, profile=None, bench=None, ngspice=None, preview=False,
        timeout=None, should_stop=None, scratch=None):
    """One isolated case. A fallback starts from zero and cannot publish to records or the design log."""
    began = time.monotonic()
    if timeout is not None and (not isinstance(timeout, (float, int)) or isinstance(timeout, bool)
                                or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("调试超时必须为正秒数")
    if not isinstance(case_id, str) or not case_id:
        raise ValueError("事件调试需要一个明确的工况编号")
    requested_bench = bench
    source, bench, _, cases, inds = spec_run.preflight_cases(layout, spec, requested_bench, [case_id])
    case, = cases
    lay, ctx = spec_run.apply_case(source, bench, case.values, spec, check_rows=False)
    signal = bench["probes"].get("input_current")
    if (ctx["model"] not in ("average", "circuit") or ctx["k"] != 1
            or any(spec[port].get("kind") == "ac" for port in ("input", "output"))
            or not isinstance(signal, str)
            or any(design_spec.QUANTITIES[inds[k]["quantity"]].sweep for k in case.indicators)):
        raise ValueError("事件调试需要未缩时的直流平均模型或电路、单路输入电流测点和独立工况")
    deck, _, _, _ = spec_run.prepare_case(lay, ctx, case, inds, profile, base_dir, two_stage=False)
    if (signal.lstrip("-").startswith(waveform_readout.PERIOD_AVG)
            or not spec_run.Wave.resolve(deck.columns[1:], signal).endswith("_A")):
        raise ValueError("输入电流必须绑定瞬时电流测点，不能使用电压或周期平均量")
    report = dict(case=case_id, model=ctx["model"], stop_s=deck.stop, diagnostic_only=True, status="待验证",
                  spec_sha256=hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest(),
                  deck_sha256=hashlib.sha256(deck.text.encode("ascii")).hexdigest(), input_current=signal,
                  preview=preview, reasons=[], note="输入电流按绝对值取峰并保留符号。调试读数不能用作验收证据。")
    try:
        if (deck.digital_loop or deck.switching or deck.dv_dt_limits or deck.sps_timing or deck.fine
                or cycle_record.rules_for(case, inds, spec)):
            raise Unsafe("保留原控制、细窗或周期取证排程")
        changes = edges(deck.text)
        parts = schedule(deck.parts, changes)
        report["edges"] = [dict(**asdict(e), window_s=[max(0., e.band()[0]), min(deck.stop, e.band()[1])])
                           for e in changes]
        if (sum(math.ceil(2 * (p.stop - p.start) / p.max_step) for p in parts) > deck.limits["max_steps"]
                or any((p.stop - p.start) / p.max_step * 2 > long_run.SEGMENT_STEPS for p in parts)
                or sum((p.stop - p.start) / p.step for p in parts) * 2 >= long_run.MAX_ROWS):
            raise Unsafe("细化或减半超过步数或记录预算")
        report["plan"] = [asdict(p) for p in parts]
    except Unsafe as exc:
        report["reasons"].append(str(exc))
    if preview:
        return {**report, "route": "original" if report["reasons"] else "adaptive"}
    engine = spice.executable(ngspice)
    if not engine:
        raise ValueError("未找到 ngspice")
    report["ngspice"] = spice.engine_release(engine)
    with tempfile.TemporaryDirectory(prefix="event-debug-", dir=scratch) as path:
        folder = Path(path)
        if not report["reasons"]:
            try:
                report["reasons"] = _attempt(deck, changes, parts, bench, ctx, spec, case, inds, engine, folder,
                                             timeout or spec_run.CASE_TIMEOUT, should_stop, report)
            except (spice.SpiceCancelled, spice.SpiceTimeout, spice.RunBudgetError):
                raise
            except (Unsafe, spice.SpiceError, spec_run.SpecRunError) as exc:
                report["reasons"].append(spice.brief(exc, 300))
        if report["reasons"]:
            if should_stop and should_stop():
                raise spice.SpiceCancelled("已取消，未启动原排程复算。")
            original = spec_run.run(layout, spec, folder / "original", only=[case_id], bench=requested_bench,
                                    profile=profile, base_dir=base_dir, ngspice=engine,
                                    should_stop=should_stop, timeout=timeout)
            if not original["cases"][0]["ok"]:
                raise ValueError("原排程复算未完成：" + str(original["cases"][0].get("error", "")))
            report["original"] = {r["indicator"]: dict(value=r["value"], unit=r["unit"]) for r in original["results"]}
            report["note"] += " 已从零复跑原排程，粗记录仍可能漏峰，保留分段结果与疑点。"
    return {**report, "route": "original" if report["reasons"] else "adaptive", "elapsed_s": time.monotonic() - began}
