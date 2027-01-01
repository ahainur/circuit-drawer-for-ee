"""Measured Agent results, shared with MCP and the two editors."""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import run_budget
from .layout import Layout

# Twenty stored points per cycle bound interpolation gaps for the display check.
MIN_PERIOD_SAMPLES = 20


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def file_record(path, source):
    path = Path(path)
    return {"path": str(path), "format": path.suffix.lstrip("."), "source": source,
            "exists": path.is_file(),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None}


def save_run_record(result, record):
    """Keep the downloadable record and its checksum in sync with measured results."""
    result["files"] = [item for item in result["files"] if item["path"] != str(record)]
    temporary = record.with_suffix(".pending")
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(record)
    result["files"].append(file_record(record, result["run_id"]))


# ngspice runs are capped at a million integration steps (spice.transient_values), so
# their CSV can hold 1,000,001 rows of up to 32 channels; a continued run (fine_start)
# has two parts of up to a million steps each.
OWN_RUN_LIMITS = {"max_bytes": 2 * 1024 * 1024 * 1024, "max_rows": 2_000_002}


def engine_version(engine):
    result = subprocess.run([engine, "--version"], capture_output=True, timeout=10,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    lines = result.stdout.decode("utf-8", errors="replace").splitlines()
    return next((line.strip(" *") for line in lines if "ngspice-" in line.lower()), "")


def waveform_result(path, run_id, window=None, signals=None, power_quality=None):
    """Integrate full-resolution data. Decimation applies only to display samples.

    ``power_quality`` ({voltage, current, frequency, harmonics?, current_sign?})
    adds PF, displacement factor, mean power and THD over whole fundamental
    cycles ending at the window's end (see power_quality.py).
    """
    from bisect import bisect_left, bisect_right
    from .waveforms import channel_of, column_defaults, parse_csv, samples

    data = parse_csv(Path(path).read_bytes(), **OWN_RUN_LIMITS)
    if len(data.time) < 2:
        raise ValueError("波形至少需要两个采样点")
    # The final 10% is an explicit sampling window, not a claim of steady state.
    if window is None:
        window = [data.time[0] + .9 * (data.time[-1] - data.time[0]), data.time[-1]]
    if (not isinstance(window, list) or len(window) != 2 or
            any(type(t) not in (int, float) or not math.isfinite(t) for t in window) or
            window[0] >= window[1]):
        raise ValueError("取样区间须在波形时间范围内，且起点小于终点")
    # ngspice's decimal CSV endpoint can differ from the requested stop by roundoff.
    tolerance = max(1e-15, (data.time[-1] - data.time[0]) * 1e-9)
    if window[0] < data.time[0] - tolerance or window[1] > data.time[-1] + tolerance:
        raise ValueError("取样区间须在波形时间范围内，且起点小于终点")
    window = [max(data.time[0], window[0]), min(data.time[-1], window[1])]
    if window[0] >= window[1]:
        raise ValueError("取样区间没有有效时长")
    channels = list(data.columns)[1:]
    signals = channels if signals is None else signals
    if not isinstance(signals, list) or not signals or any(not isinstance(s, str) for s in signals):
        raise ValueError("请选择运行记录中实际存在的波形通道")
    resolved = []
    for signal in signals:
        # Probe IDs omit the unit suffix that the existing CSV exporter adds.
        if (found := channel_of(signal, channels)) is None:
            raise ValueError(f"波形通道 {signal} 无法唯一对应；实际通道为 {', '.join(channels)}")
        resolved.append(found)
    metrics, waveforms = [], []
    for signal in dict.fromkeys(resolved):
        values = data.columns[signal]

        def interpolate(t):
            i = bisect_left(data.time, t)
            if i == 0 or data.time[i] == t:
                return values[i]
            ratio = (t - data.time[i - 1]) / (data.time[i] - data.time[i - 1])
            return values[i - 1] + ratio * (values[i] - values[i - 1])

        first, last = bisect_right(data.time, window[0]), bisect_left(data.time, window[1])
        times = [window[0], *data.time[first:last], window[1]]
        points = [interpolate(window[0]), *values[first:last], interpolate(window[1])]
        duration = window[1] - window[0]
        area = square = 0.0
        for a, b, x, y in zip(times, times[1:], points, points[1:]):
            area += (b - a) * (x + y) / 2
            square += (b - a) * (x * x + x * y + y * y) / 3
        labels = column_defaults(signal)
        for name, value in (("mean", area / duration), ("rms", math.sqrt(max(0, square / duration))),
                            ("min", min(points)), ("max", max(points)),
                            ("peak_to_peak", max(points) - min(points))):
            metrics.append({"name": name, "signal": signal, "value": value, "unit": labels["unit"],
                            "window": {"from": window[0], "to": window[1], "unit": "s"},
                            "note": "sample_window", "flag": None, "run_id": run_id})
        waveforms.append({"signal": signal, **labels, "run_id": run_id,
                          "t_range": [data.time[0], data.time[-1]], "window": window,
                          "data_ref": {"file": str(path), "column": signal},
                          "samples": samples(data, signal, [data.time[0], data.time[-1]], budget=1200),
                          "window_samples": [[window[0], points[0]],
                              *[p for p in samples(data, signal, window, budget=1200) if window[0] < p[0] < window[1]],
                              [window[1], points[-1]]]})
    out = {"metrics": metrics, "waveforms": waveforms}
    if power_quality is not None:
        from .power_quality import metrics as pq_metrics
        extra, detail = pq_metrics(data, power_quality, window, run_id)
        metrics.extend(extra)
        out["power_quality"] = detail
    return out


def assess_waveforms(result, table, requirements):
    """Compare recorded channels and declared fixed-PWM cycles without claiming stability."""
    from .auto_modes import CHECK_CYCLES, _steady_channel
    from .spice import GATED, number
    from .waveforms import parse_csv

    result["requirements"] = requirements
    result["assessment"] = {"targets": [], "periodicity": []}
    target = requirements.get("vout")
    if target is not None:
        target = number(target, "vout")
        for metric in result["metrics"]:
            if metric["name"] == "mean" and metric["signal"] == "v_out_V":
                result["assessment"]["targets"].append({"signal": metric["signal"], "target": target,
                    "measured": metric["value"], "unit": metric["unit"], "window": metric["window"],
                    "error_pct": 100 * (metric["value"] - target) / target if target else None})
    configs = table.get("simulation", {}).get("components", {})
    switches = []
    for element in table.get("elements", []):
        if element["kind"] in GATED:
            config = configs.get(element["id"], {})
            mode = config.get("gate_drive", "external" if "g" in element.get("pins", {}) else "internal")
            if str(config.get("state", "pwm")).strip() != "pwm":
                continue  # held or scheduled: no carrier period
            switches.append({**config, "gate_drive": mode})
    frequency = None
    if switches and not table.get("closed_loop") and not table.get("modules"):
        try:
            frequencies = {number(c["frequency"], "frequency") for c in switches}
            internal = all(c.get("gate_drive", "internal") == "internal" and
                           not number(c.get("phase_ramp", 0), "phase_ramp") for c in switches)
            if internal and len(frequencies) == 1 and min(frequencies) > 0:
                frequency = frequencies.pop()
        except (KeyError, ValueError):
            pass
    cache = {}
    for wave in result["waveforms"]:
        item = {"signal": wave["signal"], "state": "unavailable", "unit": wave["unit"], "cycles": CHECK_CYCLES}
        result["assessment"]["periodicity"].append(item)
        if frequency is None:
            item["reason"] = "fixed_pwm_required"
            continue
        a, b = wave["window"]
        period = 1 / frequency
        if b - a < CHECK_CYCLES * period * (1 - 1e-9):
            item["reason"] = "short_window"
            continue
        path = wave["data_ref"]["file"]
        if path not in cache:
            cache[path] = parse_csv(Path(path).read_bytes(), **OWN_RUN_LIMITS)
        data = cache[path]
        begin = b - CHECK_CYCLES * period
        from bisect import bisect_left
        first = max(0, bisect_left(data.time, begin) - 1)
        last = min(len(data.time) - 1, bisect_left(data.time, b))
        if any(tb - ta > period / MIN_PERIOD_SAMPLES * (1 + 1e-9)
               for ta, tb in zip(data.time[first:last], data.time[first + 1:last + 1])):
            item["reason"] = "coarse_samples"
            continue
        edges = [begin + i * period for i in range(CHECK_CYCLES + 1)]
        measured = _steady_channel(data.time, data.columns[wave["signal"]], edges, wave["signal"])
        item.update(measured, state="repeatable" if measured["ok"] else "changing",
                    window=[begin, b], frequency=frequency)


def _after_run(workspace, result, table, csv, change_note=None, *, resolved=None, base_dir=None, asked=None) -> None:
    """Design-first bookkeeping of a finished run: the inrush estimate again with the voltages the run
    itself had just before each switch closed, and the design values changed since the run before."""
    from . import inrush
    if "inrush" in result:
        measured = inrush.after_run(resolved or table, csv, limit_a=result["inrush"].get("limit_a"), base_dir=base_dir)
        if measured:
            result["inrush"] = measured
            notes = [n for n in result.get("notes", []) if not n.startswith("合闸冲击：")]
            result["notes"] = notes + ([measured["note"]] if measured["flagged"] else [])
    log = getattr(workspace, "design_log", None)
    if log is not None:
        from . import design_flow, half_step_local
        candidate = workspace._get(result["candidate_id"])
        stored = None if csv is None else Path(csv).with_name(half_step_local.CONTEXT)
        record = log.run("simulate_candidate", table, reason=change_note, candidate_id=result["candidate_id"],
                         bound_candidate=candidate, resolved=resolved,
                         run_id=result["run_id"], **({} if asked is None else {"asked": asked}),
                         **({"input_sha256": design_flow.stored_digest(stored)} if stored else {}))
        if record:
            result["design_change"] = record


def _step_check(layout, output, result, options, profile, base_dir, engine, should_stop, run_id, csv) -> dict:
    """The reading window again with the integration step and output interval halved; each window metric compared.

    The rerun continues from the state the original run saved before the window (half_step_local.py);
    a circuit that cannot be continued is run again whole, both within twice the table's ``timeout_s``.
    A rerun that fails leaves the original readings in place and reports why: they then cannot support a pass.
    """
    from . import half_step_local, step_check
    from .spice import SpiceCancelled, SpiceError, ends_after, export_spice, number
    tolerance = step_check.tolerance_of(options["step_check"])
    window = list(result["waveforms"][0]["window"]) if result["waveforms"] else options.get("window")
    transient = (layout.extra.get("simulation") or {}).get("transient") or {}
    total = step_check.total_wait(number(transient.get("timeout_s") or 0, "transient.timeout_s"))
    ends = ends_after(total)
    try:
        try:
            if not window:
                raise half_step_local.RecheckError("没有读数窗口")
            record = half_step_local.run(csv, window, engine=engine, budget_s=total, should_stop=should_stop,
                                         deadline=ends)
            steps = {"max_step_s": record["max_step_s"], "record_step_s": record["record_step_s"], "record": "window",
                     "record_window_s": record["refined_s"], "refined_s": record["refined_s"], "local": True,
                     "restart_s": record["restart_s"]}
            half_csv, files = record["path"], [record["path"]]
        except half_step_local.RecheckError:
            from .long_run import ran_max_step
            half, steps = step_check.halved(layout, window, ran_max_step=ran_max_step(result.get("notes"), Path(csv).with_suffix(".parts.json")))
            export = export_spice(half, output / "half_step", profile=profile, run=True, ngspice=engine,
                                  base_dir=base_dir, should_stop=should_stop, deadline=ends)
            half_csv = next(path for path in export["files"] if Path(path).suffix == ".csv"
                            and Path(path).name not in ("device_states.csv", "circuit.digital.csv"))
            files = export["files"]
    except SpiceCancelled:
        raise
    except SpiceError as exc:
        reason = str(exc).strip().splitlines()
        return {"tolerance": tolerance, "converged": False, "error": "\n".join(reason[-12:])[-1500:],
                "note": "步长减半的复核没跑成（原因见 error）。原步长的波形和读数照常给出，但没有复核，不能据此判合格；"
                        "可用 recheck_half_step 对读数窗口单独再补一次，或按 error 的提示处理后重跑。"}
    measured = waveform_result(half_csv, run_id + "-half-step", window,
                               [w["signal"] for w in result["waveforms"]] or options.get("signals"),
                               options.get("power_quality"))
    report = {**steps, **step_check.metrics(result["metrics"], measured["metrics"], tolerance),
              "files": [file_record(path, run_id) for path in files]}
    report["refined"] = step_check.refined(steps, window)
    if not report["refined"]:
        report.update(converged=False, note=step_check.NOT_REFINED + "。可用 fine_start 只细记读数窗口，或缩短窗口。")
        return report
    report["note"] = ("步长减半后各读数在容差内，可作为判定依据（仍是同一模型）。" if report["converged"] else
                      "步长减半后这些读数变化超过容差，未收敛，不能据此判合格："
                      + "、".join(report["not_converged"][:12]) + "。" + step_check.advice(layout) + "，或同时报告两个值。")
    if steps.get("local"):
        report["note"] += (f"复核只重跑了 {steps['restart_s']:.9g}～{steps['refined_s'][1]:.9g} s："
                           + ("从原仿真在该时刻保存的全部状态接着跑" if steps["restart_s"] else "从 0 时刻跑起")
                           + "，最大积分步长减半，读数窗口内的记录间隔减半。")
    return report


MODES_TIMEOUT_S = 900      # per run of ngspice; the circuit's own transient.timeout_s wins, as one wait for all of them


def _mode_figures(workspace, candidate, layout, table, export, options, output, result):
    """One figure per mode, all of them on one page, and a new candidate whose table carries the modes."""
    from .auto_modes import with_main_modes
    from .modes import modes_of
    from .paper_stages import language
    from .pipeline import render_modes
    run_id = result["run_id"]
    shown = with_main_modes(layout, export, language(table, options.get("language")))
    available = workspace.capabilities()["available_formats"]
    pages = tuple(f for f in ("svg", "pdf", "png") if f in available)
    figures = render_modes(shown, candidate.profile, output / "figures", "circuit", pages or ("tex",),
                           sheet=bool(pages), base_dir=candidate.base_dir)
    segments = export["segments"]
    for n, (item, mode, figure) in enumerate(zip(export["main"], modes_of(shown), figures)):
        paths = list(figure.files.values())
        result["modes"].append({"index": n, "name": mode.name, "caption": mode.caption, "conducting": mode.on,
                                "share_of_period": round(item["fraction"], 5), "loops": mode.loops,
                                "intervals": [{k: segments[k0][k] for k in ("begin", "end")} for k0 in item["segments"]],
                                "figure_ref": str(figure.files.get("svg") or paths[0]) if paths else None, "run_id": run_id,
                                **({"notes": item["notes"]} if item["notes"] else {})})
        result["files"].extend(file_record(path, run_id) for path in paths)
    if pages:
        result["figure"] = {fmt: str(path) for fmt, path in figures[-1].files.items()}
        result["files"].extend(file_record(path, run_id) for path in figures[-1].files.values())
    if export["left_out"] > 5e-4:
        result["notes"].append(f"另有 {100 * export['left_out']:.2g}% 的周期是很短的换流过程，没有单独出图，"
                               "逐段记录在 mode_analysis.candidates。")
    stored = workspace._store({**table, "modes": shown.modes}, candidate.profile, candidate.base_dir,
                              candidate.source_path, candidate.source_revision)
    result["modes_candidate_id"] = stored["candidate_id"]


@run_budget.workspace_operation
def run_candidate(workspace, candidate_id, tool, *, options=None, should_stop=None, drawing_version=None, reviewed_circuit=None,
                  since=None):
    """Each result belongs to one immutable candidate and one unique directory.

    ``since`` (time.monotonic): when the call this is began; the table's ``timeout_s`` counts from there, else from here."""
    since = time.monotonic() if since is None else since
    from .spice import SpiceCancelled

    candidate = workspace._get(candidate_id)
    report = workspace.validate_candidate(candidate_id)
    if not report["ok"]:
        raise ValueError("校验未通过，请先修正候选")
    options = options or {}
    run_id = uuid4().hex
    output = workspace._path(workspace.output_dir / ("run-" + run_id))
    result = {"run_id": run_id, "candidate_id": candidate_id, "revision": candidate.revision,
              "drawing_version": drawing_version,
              "started_at": utc_now(), "engine_status": "done", "metrics": [], "waveforms": [],
              "modes": [], "files": [], "suggestions": []}
    started = time.monotonic()
    circuit_table, base_dir = candidate.table, candidate.base_dir
    circuit_profile = candidate.profile
    binding_notes = []
    if candidate.kind == "control" and tool in ("simulate", "export_simulation"):
        from .control.circuit import resolve
        circuit_table, source, binding_notes = resolve(candidate.table, candidate.base_dir)
        if reviewed_circuit:
            from .agent_tools import _digest, _json
            if _digest(_json(circuit_table)) != reviewed_circuit:
                raise ValueError("关联电路在确认工况后已改变，请重新确认参数")
        base_dir = source.parent
        circuit_profile = circuit_table.get("profile") or "ieee-double"
    if tool in ("simulate", "modes"):
        from .spice import executable, export_spice, make_deck
        if candidate.kind != "circuit" and (tool != "simulate" or not candidate.table.get("circuit")):
            raise ValueError("ngspice 仿真需要电路图")
        limit_check = None
        if tool == "simulate":
            # a generated input-current limit is checked against this run's own load and switch timeline
            # before it runs: events it does not cover are reported, the run goes ahead as a diagnostic
            from .input_limit import check as input_limit_check
            limit_check = candidate.input_limit() if candidate.kind == "circuit" else input_limit_check(circuit_table)
            if limit_check:
                result["input_limit"] = limit_check
            # the generated current limits against this run's own load (report only; the run goes ahead)
            from .load_rating import check as load_rating_check
            # the spec of this session's design review gives the energy budget the storage's own limits
            if rating := load_rating_check(circuit_table, (getattr(workspace, "_review", None) or {}).get("spec")):
                result["load_rating"] = rating
            from .sim_setup import unsized
            if left := unsized(circuit_table):
                result["unsized"] = left
            # a switch that parallels one capacitor or source onto another with nothing but resistance between
            from . import design_flow, inrush
            review = getattr(workspace, "_review", {})
            limit = design_flow._limit_from_spec(review.get("spec")) if review.get("candidate_id") == candidate_id else None
            surge = inrush.check(circuit_table, limit_a=limit, base_dir=base_dir)
            if surge:
                result["inrush"] = surge
        try:
            engine = executable()
            if not engine:
                raise ValueError("未找到 ngspice，请在 API 与仿真设置中指定程序")
            # Use the controller we actually ran to version this evidence. A file can change
            # before the solver returns, just as it can for a queued batch.
            resolved = circuit_table
            loop = circuit_table.get("closed_loop") or {}
            if tool == "simulate" and isinstance(loop.get("control"), str):
                from .closed_loop import _table
                resolved = {**circuit_table, "closed_loop": {**loop, "control": _table(loop["control"], base_dir)}}
            layout = Layout.from_dict(resolved)
            if tool == "simulate":
                from .run_check import deck_for
                deck = deck_for(layout, circuit_profile, base_dir, window=options.get("window"),
                                signals=options.get("signals"), power_quality=options.get("power_quality"))
            else:
                deck = make_deck(layout, circuit_profile, base_dir)
            result.update(engine={"name": "ngspice", "version": engine_version(engine), "where": "local"},
                          sim_time={"stop": deck.stop, "max_step": deck.max_step})
            if tool == "simulate":
                # Save a state before the reading window for its half-step recheck.
                marks = []
                wanted = options.get("window")
                if isinstance(wanted, list) and len(wanted) == 2 and all(type(x) in (int, float) for x in wanted):
                    from .half_step_local import LEAD_WINDOWS
                    marks = [wanted[0] - LEAD_WINDOWS * (wanted[1] - wanted[0])]
                run_started = time.monotonic()
                export = export_spice(layout, output, profile=circuit_profile, run=True, ngspice=engine,
                                      base_dir=base_dir, should_stop=should_stop, checkpoints=marks, since=since,
                                      progress_dir=workspace._path(workspace.output_dir / ".progress"))
                run_seconds = time.monotonic() - run_started
                result["notes"] = export["notes"] + ([limit_check["note"]] if limit_check else [])
                if result.get("inrush", {}).get("flagged"):
                    result["notes"].append(result["inrush"]["note"])
        except SpiceCancelled:
            raise
        except ValueError as exc:
            if limit_check and not limit_check["guaranteed"]:
                exc.args = (f"{limit_check['note']}\n{exc}",)
            raise
        if tool == "modes":
            from .auto_modes import run
            export = run(layout, output, profile=candidate.profile, base_dir=candidate.base_dir,
                         ngspice=engine, timeout=MODES_TIMEOUT_S, should_stop=should_stop, since=since)
            result["mode_analysis"] = export
            result["notes"] = [*([export["reason"]] if export.get("reason") else []), *export.get("solver_notes", [])]
        result["files"] = [file_record(path, run_id) for path in export["files"]]
        csv = next(path for path in export["files"] if Path(path).suffix == ".csv"
                   and Path(path).name != "device_states.csv")
        if tool == "simulate":
            # before the readout: a reading that fails still leaves a record later tools can use
            from .half_step_local import save_context
            linked = isinstance((circuit_table.get("closed_loop") or {}).get("control"), str)
            save_context(csv, circuit_table, circuit_profile, base_dir, round(run_seconds, 3), notes=result.get("notes"),
                         control=resolved["closed_loop"]["control"] if linked else None)
        result.update(waveform_result(csv, run_id, options.get("window"), options.get("signals"),
                                      options.get("power_quality")))
        if tool == "simulate":
            _after_run(workspace, result, circuit_table, csv, options.get("change_note"), resolved=resolved,
                       base_dir=base_dir, asked=options.get("asked"))
        if tool == "simulate" and options.get("step_check") not in (None, False):
            result["step_check"] = _step_check(layout, output, result, options, circuit_profile, base_dir,
                                               engine, should_stop, run_id, csv)
        if tool == "modes" and export.get("ready"):
            _mode_figures(workspace, candidate, layout, circuit_table, export, options, output, result)
    elif tool == "stress":
        from . import stress_table
        if candidate.kind != "circuit":
            raise ValueError("器件应力分析需要电路图。")
        report = stress_table.run(Layout.from_dict(circuit_table), window=options.get("window", "last:8"),
                                  factors=options.get("factors"), profile=circuit_profile,
                                  base_dir=base_dir, should_stop=should_stop, power_file=options.get("power_file"),
                                  workspace_root=workspace.root)
        result["stress_table"] = report
        result["files"] = [file_record(path, run_id) for path in stress_table.export(report, output)]
    elif tool == "efficiency":
        from . import efficiency
        if candidate.kind != "circuit":
            raise ValueError("效率估算需要电路图。")
        minimum = options.get("minimum")
        efficiency.validate_minimum(minimum)
        if minimum is None:         # the budget then speaks of the limit of the problem under design
            minimum = efficiency.asked_minimum((getattr(workspace, "_review", None) or {}).get("spec"))
        replay_only = options.get("replay_only", False)
        if replay_only and options.get("at_s") is None:
            raise ValueError("仅复算必须提供之前效率点的 at_s，未启动仿真")
        common = dict(power_file=options.get("power_file"), input=options.get("input"), output=options.get("output"),
                      losses=options.get("losses"), auxiliary_none=options.get("auxiliary_none"),
                      storage=options.get("storage"), profile=circuit_profile, base_dir=base_dir,
                      workspace_root=workspace.root, should_stop=should_stop)
        if options.get("at_s") is not None:
            # points of a long averaged case: its own run with saved states, kept for the next call
            got = efficiency.run_points(Layout.from_dict(circuit_table), options["at_s"],
                                        window=options.get("window") or "last:100",
                                        minimum=minimum, replay_only=replay_only,
                                        folder=workspace._path(workspace.output_dir / "efficiency-points"), **common)
            files, points = [], []
            for n, point in enumerate(got["points"], 1):
                row = {"at_s": point["at_s"], "step_diagnostic": point["step_diagnostic"]}
                for key in ("report", "half_step"):
                    paths = efficiency.export(point[key], output / f"point{n}" / ("half-step" if key == "half_step" else ""))
                    files += paths
                    row[key] = {**{k: point[key].get(k) for k in ("efficiency", "efficiency_simulated", "complete",
                                                                     "missing", "window", "operating", "point", "budget")},
                                "path": str(paths[0])}
                points.append(row)
            result["efficiency_points"] = {"points": points, "averaged_run": got["averaged_run"], "marks": got["marks"]}
            result["files"] = [file_record(path, run_id) for path in files]
        else:
            report = efficiency.run(Layout.from_dict(circuit_table), window=options.get("window") or "last:20", **common)
            if minimum is not None:
                report["budget"] = efficiency.loss_budget(report, minimum)
            result["efficiency"] = report
            paths = efficiency.export(report, output)
            # the circuit it was made for, as beside every batch case: the paper draft takes the estimate of this design only
            paths.append(output / "circuit.json")
            paths[-1].write_text(json.dumps(circuit_table, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            result["files"] = [file_record(path, run_id) for path in paths]
    elif tool == "magnetics":
        from . import magnetics_design
        if candidate.kind != "circuit":
            raise ValueError("磁件设计需要电路图。")
        report = magnetics_design.run(Layout.from_dict(circuit_table), window=options.get("window", "last:8"),
                                      options=options.get("options"), profile=circuit_profile,
                                      base_dir=base_dir, should_stop=should_stop)
        result["magnetics"] = report
        result["files"] = [file_record(path, run_id) for path in magnetics_design.export(report, output)]
    elif tool == "export_simulation":
        from .simulation_export import export_simulation
        target = options.get("target", "simulink")
        if target not in ("simulink", "plecs"):
            raise ValueError("请选择 simulink 或 plecs 导出目标")
        native = options.get("plecs_run")
        if native is not None:
            from . import plecs_run
            if target != "plecs":
                raise ValueError("plecs_run 仅适用于 PLECS Standalone")
            plecs_run.settings(native)
        efficiency_request = (native or {}).get("efficiency", {})
        thermal, window_losses = {}, []
        bound = circuit_table.get("parts") if isinstance(circuit_table.get("parts"), dict) else {}
        if target == "plecs" and options.get("plecs_thermal") is None and bound.get("plecs_thermal"):
            # parts chosen with choose_parts: their thermal descriptions, and the losses PLECS does not model
            for key, config in bound["plecs_thermal"].items():
                thermal[key] = {**config, "xml": workspace._path(Path(base_dir) / config["xml"])}
        if efficiency_request and "losses" not in efficiency_request and bound.get("power_file"):
            from .parts import plecs_losses
            from .power_design import read_json
            spec = read_json(workspace._path(Path(base_dir) / bound["power_file"]))[0]
            fixed, window_losses = plecs_losses(spec)
            efficiency_request = {**efficiency_request, "losses": fixed}
            if spec.get("auxiliary_none"):
                efficiency_request.setdefault("auxiliary_none", spec["auxiliary_none"])
            native = {**native, "efficiency": efficiency_request}
        for key, config in (options.get("plecs_thermal") or {}).items():
            if not isinstance(config, dict) or not isinstance(config.get("xml"), str):
                raise ValueError(f"plecs_thermal.{key}.xml 须为工作区内的 PLECS 半导体 XML 路径")
            thermal[key] = {**config, "xml": workspace._path(config["xml"])}
        exported = export_simulation(Layout.from_dict(circuit_table), output,
                                     stem=run_id if native is not None else circuit_table.get("name") or "circuit", target=target,
                                     profile=circuit_profile, base_dir=base_dir,
                                     control=options.get("control", "continuous"),
                                     approximate_mosfet=options.get("approximate_mosfet", False), plecs_thermal=thermal,
                                     plecs_loss_window=efficiency_request.get("window"),
                                     plecs_storage=efficiency_request.get("storage", []), plecs_options=native,
                                     plecs_window_losses=window_losses)
        result.update(engine={"name": target, "version": "", "where": "export"},
                      notes=exported["notes"], exported=True, ran=False,
                      files=[file_record(path, run_id) for path in exported["files"]])
        if native is not None:
            plecs_run.run(exported, native, workspace, result)
            if window_losses:
                report = result["plecs_run"]["efficiency"]
                pending = []
                for grid in ("base", "half"):
                    for item in report.get(grid, {}).get("pending_losses", window_losses):
                        if item not in pending:
                            pending.append(item)
                if pending:
                    result["efficiency_pending"] = pending
    elif tool == "loop":
        from .control.check import check
        from .control.loop import analyse
        from .control.render import bode
        from .profiles import get_profile
        if candidate.kind != "control":
            raise ValueError("环路分析需要控制框图")
        analysis = analyse(check(candidate.table, get_profile(candidate.profile)))
        result.update(engine={"name": "Circuit Drawer", "version": "", "where": "local"}, loop=analysis)
        for loop in analysis["loops"]:
            for name, unit in (("fc_hz", "Hz"), ("pm_deg", "°"), ("gm_db", "dB")):
                result["metrics"].append({"name": name, "signal": loop["label"], "value": loop[name],
                                          "unit": unit, "window": None, "run_id": run_id, "flag": None})
        rendered = bode(candidate.table, candidate.profile, output, "bode", ("svg", "pdf"))
        result["files"] = [file_record(path, run_id) for path in rendered.files.values()]
    else:
        raise ValueError("Unknown result tool")
    if should_stop and should_stop():
        raise SpiceCancelled("已取消")
    output.mkdir(parents=True, exist_ok=True)
    if tool in ("simulate", "export_simulation"):
        snapshot = output / "circuit-input.json"
        snapshot.write_text(json.dumps(circuit_table, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        result["circuit_snapshot"] = str(snapshot)
        result["files"].append(file_record(snapshot, run_id))
        result.setdefault("notes", []).extend(binding_notes)
    result.update(finished_at=utc_now(), duration_ms=round((time.monotonic() - started) * 1000))
    record = output / "run.json"
    save_run_record(result, record)
    return result
