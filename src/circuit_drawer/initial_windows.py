"""Read same-candidate averages and native switching windows. Never schedule a run."""
from __future__ import annotations

import gzip
import json
import math
import zlib
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from pathlib import Path

from . import (circuit_topology, design_flow, design_spec, half_step_local, initial_readings, model_compare, run_records,
               spec_evidence, spec_run, spice, waveform_readout)

# Rounding slack for exported times only. Do not relax the maximum solver or record step.
TIME_EPS = 1e-12
INVALID = (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError, EOFError, zlib.error)


class _Unavailable(ValueError):
    """An explanation specific to this draft, safe to show without another tool's advice."""


@dataclass
class _Average:
    wave: spec_run.Wave
    stop: float
    source: dict


@dataclass
class _PackedCSV:
    """Read a complete compressed record with Wave and _sha without writing another large CSV."""
    path: Path

    def exists(self):
        return self.path.is_file()

    def open(self, mode="rt", **kwargs):
        return gzip.open(self.path, mode, **kwargs)


def _ordinary(ws, candidate_id, expected, bench, path, packed):
    snapshot = ws._path(path.with_name("circuit.json"))
    if json.loads(snapshot.read_bytes()) != expected.to_dict():
        raise _Unavailable("平均记录的电路、控制或台架与本工况不同")
    candidate = ws._get(candidate_id)
    engine = spice.executable()
    if not engine:
        raise _Unavailable("缺少求解器版本信息")
    deck = spice.make_deck(expected, candidate.profile, candidate.base_dir)
    key = run_records.key(deck, engine)
    ws._path(path.with_name(run_records.KEY_FILE))
    records = run_records.Records()
    records.add(path.parent)
    hit = records.find(key, engine=engine)
    if not hit or hit[1]["engine"] != run_records.engine_identity(engine):
        raise _Unavailable("平均记录的网表、仿真版本或波形指纹不符")
    sha = hit[1]["sha256"]
    signals = [p for role, p in bench["probes"].items()
               if role in ("output_voltage", "storage_voltage") and isinstance(p, str)]
    stream = _PackedCSV(packed) if packed else path
    wave = spec_run.Wave(stream, bench, signals=signals)
    if model_compare._sha(stream) != sha:
        raise _Unavailable("读取期间平均轨迹已改变")
    wave.path = packed or path
    tr = spice.transient_parameters(expected.to_dict()["simulation"]["transient"])
    return _Average(wave, tr["stop"], {"source": str(wave.path), "sha256": sha, "model": "average",
                    "packed": bool(packed),
                    "ngspice": key["ngspice"], "signature": key["signature"],
                    "record_step_s": tr["step"], "max_step_s": tr["max_step"]})


def _average_location(avg, event):
    wave = avg.wave
    if "window_s" not in event:
        return {**avg.source, **_crossings(wave, event, avg.stop),
                "probe": wave.bench["probes"]["storage_voltage"]}
    lo, hi = event["window_s"]
    t = wave.t
    left, right = bisect_left(t, lo), bisect_right(t, hi)
    if left >= right or t[0] > lo + TIME_EPS or t[-1] < hi - TIME_EPS:
        raise _Unavailable("平均轨迹未覆盖整个诊断时段")
    probe = wave.bench["probes"]["output_voltage"]
    if not isinstance(probe, str):
        raise _Unavailable("需单通道母线电压，三相量另核")
    values = wave.column(probe)[left:right]
    if not all(math.isfinite(v) for v in values):
        raise _Unavailable("平均轨迹含非有限读数")
    return {**avg.source, "probe": probe, "raw_s": [t[left], t[right-1]],
            "min": min(values), "max": max(values)}


def _setup(layout, bench, spec, values):
    """The circuit as a case runs it, and its time compression.

    Two cases that agree in this are one test, however their requirement tables are worded, whatever number each
    has there, and whether the bench came with the circuit or was passed to the batch.  Which signals are called
    the output is no part of it: this page reads a record by its own version's probes."""
    base, bench = spec_run.measured_load(layout, spec_run.bench_of(layout, bench))
    expected, ctx = spec_run.apply_case(base, bench, values, spec, check_rows=False)
    table = expected.to_dict()
    table.pop("bench", None)
    table["simulation"].pop("probes", None)
    return table, ctx["k"]


def _asked_as(run, layout, spec, cases) -> dict:
    """{case of this version's table: (what this batch calls the same test, its values there)}; None where the
    batch certainly had no such test, and in words why not where that cannot be said.

    A stored input that reads differently is no other test by that: the same bench may have been passed along
    explicitly, a limit or a note of the table edited, a case put in before this one."""
    stored, bench = run.stored.get("spec"), run.stored.get("bench")
    if stored == spec and bench in (None, layout.extra.get("bench")):
        return {case.id: (case.id, case.values) for case in cases}
    # A difference counts only when the design log vouches for the part it lies in.
    vouched = run.sealed or bench is None and isinstance(run.event.get("spec_sha256"), str)
    other = None if vouched else "存下的指标表或台架与本版不同，旧版本的设计日志没有留摘要，分不清是换过还是损坏"
    try:
        theirs = design_spec.cases(stored)
    except INVALID:
        return dict.fromkeys((case.id for case in cases), "存下的指标表读不出工况")
    setups = {}
    for case in theirs:
        try:
            setups[case.id] = _setup(layout, bench, stored, case.values)
        except INVALID:                               # nothing this circuit can be set up for, so no case of ours
            continue
    names = {}
    for case in cases:
        try:
            ours = _setup(layout, None, spec, case.values)
        except INVALID as exc:
            names[case.id] = f"跑的是不是这个工况无从比较：本版电路自己布置不出来（{exc}）"
            continue
        same = [c for c in theirs if setups.get(c.id) == ours]
        # Cases of one table may differ in nothing that is run (a settling time): take one the batch was given.
        same.sort(key=lambda c: (run.gave(c.id) is False, c.id != case.id))
        names[case.id] = (same[0].id, same[0].values) if same else other
    return names


def _unfit(run, candidate_id, layout) -> str:
    """Why nothing can be read here from a batch of this circuit, or ""."""
    if run.doubt:
        return run.doubt
    if run.event.get("candidate_id") != candidate_id:
        return "由另一个候选跑出（电路相同，图面或仿真设置可能不同），这里只认本候选自己的批量记录"
    if run.stored["table"] != layout.to_dict():
        return "存下的坐标表与本候选不是逐字相同"
    return ""


def _batches(ws, candidate_id, layout, spec, needed):
    """{case: (report, row, values) of the newest batch that was given it, ``values`` being the case as that batch's
    own table has it; or in words why that batch cannot be read}.

    Whose run a log entry is, initial_readings.runs says, as it does for the readings of the same page.  The
    search for a case goes past a batch only when it is certain to be of another version, to have had no case that
    puts the same on the bench, or not to have been given it; anything else might be the latest attempt at it, and
    an earlier success is not borrowed.  It ends once every case has its answer: what became of the batches before
    that changes nothing."""
    found = {}
    if not needed:
        return found
    candidate = ws._get(candidate_id)
    table = circuit_topology.with_control(candidate.table, candidate.base_dir)
    cases = [case for case in design_spec.cases(spec) if case.id in needed]
    digest = design_flow.spec_digest(spec)
    for state, got in initial_readings.runs(ws, candidate, table, spec, candidate_id=candidate_id):
        if state == "old":
            continue
        run = got if state == "own" else initial_readings.lost(*got)
        if run.single:
            continue
        if state == "own":
            why, names = _unfit(run, candidate_id, layout), _asked_as(run, layout, spec, cases)
        else:
            # Of its files nothing is certain; the log says which table it ran, and with the same one a case has
            # the same name.
            why, same = run.doubt, run.event.get("spec_sha256") == digest
            names = {case.id: (case.id, case.values) if same else why for case in cases}
        rows = {} if why else {row["id"]: row for row in run.cases}
        for case, name in names.items():
            if case in found or name is None:
                continue
            known = isinstance(name, tuple)
            if known and run.gave(name[0]) is False:
                continue
            if known and name[0] in rows:
                found[case] = (ws._path(run.event["report_file"]), rows[name[0]], name[1])
            else:
                words = why or (run.open if known else name)
                found[case] = f"最近一次仿真（{initial_readings.named(run.event)}）{words}，{initial_readings.NO_STAND_IN}"
        if len(found) == len(needed):
            break
    return found


def _matching_source(ws, candidate_id, layout, spec, case, report, row, values):
    if row.get("ok") is not True or row.get("speedup", 1) != 1 or row.get("values") != values:
        raise _Unavailable("工况未完成、时间被压缩或初态不同")
    folder = report.parent / row["id"]
    path = ws._path(folder / "waveforms.csv")
    packed = None
    if path.parent != folder:
        raise _Unavailable("波形目录不符")
    if not row.get("waveforms") and (row.get("waveform_windows") or row.get("waveform_overview")):
        # Some 'trimmed' records retain every sample. Accept only the expected file,
        # a matching full row count, and the original uncompressed digest in _ordinary.
        windows = ws._path(folder / "waveforms.windows.csv.gz")
        ws._path(folder / "waveforms.trimmed.json")
        if (not row.get("waveform_windows") or ws._path(row["waveform_windows"]) != windows
                or windows.parent != folder or run_records.packed(folder) != windows):
            raise _Unavailable("记录已裁剪为分窗格式，片段或抽稀概览无法核实完整轨迹")
        packed = windows
    elif ws._path(row["waveforms"]) != path:
        raise _Unavailable("波形目录不符")
    # The netlist must still be reproducible from this exact fixture and input. Recompilation as
    # switching (not just the averaged signature) matters for on resistance and commutation.
    base, bench = spec_run.measured_load(layout, spec_run.bench_of(layout))
    expected, ctx = spec_run.apply_case(base, bench, case.values, spec, check_rows=False)
    if ctx["k"] != 1:
        raise _Unavailable("时间比例不同")
    if not ws._path(path.with_name(half_step_local.CONTEXT)).exists():
        if row.get("model") == ctx["model"] == "average" and not row.get("two_stage"):
            return _ordinary(ws, candidate_id, expected, bench, path, packed)
        raise _Unavailable("缺少可核实的开关短窗和仿真现场")
    if packed:
        raise _Unavailable("两段式记录已裁剪，无法从压缩平均轨迹核实开关短窗")
    context = half_step_local._context(path)
    if context.get("base_dir"):
        ws._path(context["base_dir"])
    table = context["table"]
    # two_stage keeps continuous on/off switches unchanged. An averaged PWM leg, on the
    # other hand, cannot stand in for a switching leg in these diagnostics.
    kept = [k for k, v in table["closed_loop"]["outputs"].items()
            if v.get("modulation") == "gate" and not v.get("complement") and v.get("model") != "average"]
    switched, _, _ = model_compare.switching_table(table, kept)
    original = expected.to_dict()
    if ctx["model"] == "average":
        original, _, _ = model_compare.switching_table(original)
    # Only integration/recording settings are changed by two-stage scheduling.
    for circuit in (original, switched):
        tr = circuit["simulation"]["transient"]
        for key in ("max_steps", "step", "max_step", "fine_start", "fine_step", "fine_max_step", "trtol"):
            tr.pop(key, None)
        tr.setdefault("gear_reltol", "1m")
    if original != switched:
        raise _Unavailable("短窗对应的电路、控制或台架不同")
    return path, bench, table, kept


def _crossings(wave, event, stop):
    # These are bounds on where to look for the transition. They do not establish
    # that the control loop actually changed modulation or remained stable.
    req = {k: event[k] for k in ("start", "end")}
    left, right, evidence = spec_evidence.observe(req, wave, {"stop": stop, "k": 1})
    if evidence["missing"] or left is None or right is None or left >= right:
        raise _Unavailable("未找到同一段内按顺序出现的两次电压交越")
    return {k: evidence[k] for k in ("raw_s", "start_bracket_s", "end_bracket_s")}


def _locate(ws, source, event):
    path, bench, table, kept = source
    engine = spice.executable()
    if not engine:
        raise ValueError("缺少求解器版本信息")
    base = model_compare._Base(path, kept, table)
    file = ws._path(path.with_name(run_records.KEY_FILE))
    saved = json.loads(file.read_text(encoding="utf-8"))
    key = run_records.key(base.averaged, engine, marks=saved["key"]["marks"])
    records = run_records.Records()
    records.add(path.parent)
    if (saved["engine"] != run_records.engine_identity(engine)
            or not records.find(key, engine=engine) or base.source["sha256"] != saved["sha256"]):
        raise ValueError("平均轨迹与本版或求解器不符")
    signal = bench["probes"]["storage_voltage"]
    tr = spice.transient_parameters(table["simulation"]["transient"])
    wave = spec_run.Wave(path, bench, signals=[signal])
    evidence = _crossings(wave, event, tr["stop"])
    if model_compare._sha(path) != saved["sha256"]:
        raise ValueError("读取期间平均轨迹已改变")
    return {**evidence, "source": str(path), "sha256": saved["sha256"], "probe": signal,
            "model": "average", "ngspice": key["ngspice"], "signature": key["signature"],
            "record_step_s": tr["step"], "max_step_s": tr["max_step"]}


def _reading(ws, segment, bench, event):
    path = ws._path(segment["path"])
    probes = {role: signal for role, signal in bench["probes"].items()
              if role in ("output_voltage", "input_current", "storage_voltage", "storage_current", "output_current")}
    if "output_voltage" not in probes or any(not isinstance(p, str) for p in probes.values()):
        raise ValueError("需单通道母线电压和单通道测点，三相量另核")
    wave = spec_run.Wave(path, bench, signals=probes.values())
    lo, hi = event["window_s"]
    t = wave.t
    step = segment["record_step_s"]
    if (len(t) < 2 or t[0] > lo + TIME_EPS or t[-1] < hi - TIME_EPS
            or any(not math.isfinite(x) for x in t)
            or any(not 0 < t[i] - t[i-1] <= step + TIME_EPS for i in range(1, len(t)))):
        raise ValueError("波形覆盖不足或采样间隔不符")
    left, right = bisect_left(t, lo), bisect_right(t, hi)
    if left >= right:
        raise ValueError("窗口内无采样点")
    ranges = {}
    for role, signal in probes.items():
        y = wave.column(signal)
        values = [waveform_readout.at(t, y, max(t[0], lo)), *y[left:right],
                  waveform_readout.at(t, y, min(t[-1], hi))]
        if not all(math.isfinite(v) for v in values):
            raise ValueError("探头含非有限读数")
        ranges[role] = {"probe": signal, "min": min(values), "max": max(values)}
    if model_compare._sha(path) != segment["sha256"]:
        raise ValueError("读取期间短窗已改变")
    return {"source": str(path), "window_s": event["window_s"], "ranges": ranges,
            **{k: segment[k] for k in ("sha256", "base_sha256", "signature", "restart_s",
                                       "record_step_s", "max_step_s", "ngspice")}}


def _observe(ws, source, event):
    path, bench, table, kept = source
    segment = model_compare.find(path, event["window_s"], start_by=event["start_by_s"],
                                 keep_averaged=kept, table=table)
    if not segment:
        raise _Unavailable("缺少覆盖此沿且通过前史、签名和步长核对的开关窗")
    restart = model_compare.restart_check({**segment, "lead_s": event["window_s"][0] - segment["restart_s"]})
    if restart and not restart["settled"]:
        raise _Unavailable("开关窗预热不足")
    result = _reading(ws, segment, bench, event)
    result.update(base=str(path), restart_check=restart, model="switching", kept=kept)
    return result


def _diagnose(ws, source, event, mode):
    prefix = "裁剪分窗保留全部采样，已核对原始指纹。" if isinstance(source, _Average) and source.source["packed"] else ""
    if "window_s" not in event:
        event["location"] = (_average_location(source, event) if isinstance(source, _Average)
                             else _locate(ws, source, event))
        lo, hi = event["location"]["raw_s"]
        return prefix + f"平均轨迹 {lo:.6g}～{hi:.6g} s，仍需定位实际控制切换沿"
    if isinstance(source, _Average):
        loc = _average_location(source, event)
        event["trigger_location" if mode else "location"] = loc
        return prefix + f"平均轨迹母线采样 {loc['min']:.5g}～{loc['max']:.5g} V，未核实开关短窗"
    event["reading"] = _observe(ws, source, event)
    bus = event["reading"]["ranges"]["output_voltage"]
    return f"开关短窗母线 {bus['min']:.5g}～{bus['max']:.5g} V，仅作局部诊断"


def _reason(exc):
    return "待验证，" + (str(exc) if isinstance(exc, _Unavailable) else "无法核实本版记录、仿真现场或测点")


def inspect(ws, candidate_id, layout, spec, cases, risks):
    events = [(risk, event) for risk in risks for event in [*risk["events"], *risk.get("references", [])]]
    needed = list(dict.fromkeys(event["case"] for _, event in events))
    try:
        batches = _batches(ws, candidate_id, layout, spec, needed)
    except INVALID:
        batches = dict.fromkeys(needed, "批量记录无法核实")
    by_id = {c.id: c for c in cases}
    sources = {}
    for case in needed:
        source = batches.get(case, "无同版同工况记录")
        try:
            sources[case] = source if isinstance(source, str) else \
                _matching_source(ws, candidate_id, layout, spec, by_id[case], *source)
        except INVALID as exc:
            sources[case] = _reason(exc)
    for risk, event in events:
        source = sources[event["case"]]
        try:
            event["note"] = (source if isinstance(source, str)
                             else _diagnose(ws, source, event, risk.get("id") == "mode"))
        except INVALID as exc:
            event["note"] = _reason(exc)
