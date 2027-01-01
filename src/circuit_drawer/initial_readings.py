"""End-of-run readings of this exact circuit's own simulation records, for the engineering draft.

Never runs a solver and never grades. A record is this version's only when all three hold:

1. Same circuit. The table the record ran on has the candidate's electrical fingerprint
   (circuit_topology.fingerprint, which carries result_validity.physical: wiring, switch delays, every
   probe definition, what the bench parts are for, the controller as it was read in for that run, its
   feedback bindings, drives and protection settings). Positions, labels and notes are not in it.
2. Same run. The netlist the candidate would be run with now has the signature stored with the
   waveform (waveform_source.run_signature for a single run, run_records.key for a batch case): a
   changed load, stop time or solver setting does not pass for this version either.
3. Same bytes. The waveform file still has the digest stored when it was written.

A record that fails 1 or 2 is named with what changed. One that fails 3, or has no source record, is
not trusted. None of their numbers are shown as this version's.

Only the newest run of this version answers. When its files are damaged or gone, or do not agree with the
design log, the status is "unverified" and the note names that run: an older run never stands in for it,
since its reading would look like the latest one's. A newest run that nothing speaks against but that left
no number to read (stopped, trimmed, no probe) is "unread", never "current". An older run is reached only
past a run that is certain to be of another version. A run whose files or whose log entry no longer say
which circuit it was might be this version's latest, so it stops the search too.

Whose run a log entry is, is decided in one place (runs) for every reader of these records. The design log is
the witness: it is written once, outside the run's folder, and since 2026-12-24 it has the digest of the input
the run stored, so a table that was changed afterwards into another sound one is told from another version's.
In an entry without that digest only a run of the very same candidate can be told from it (a candidate's table
never changes); another candidate's is then taken for the version its stored table says it is.

The reading stretch is the end of the record on the record's own time axis: for a switching record
the last SETTLE_PERIODS periods of each stage's own carrier, cut at both ends by what the record
holds and labelled with the stretch and the number of periods actually read; a stretch shorter than
that, or sampled too coarsely, gets no steady-state remark, and one whose subwindow means still differ
is not steady either: its peak-to-peak is listed as a raw range and never set against the design
ripple. An averaged record gives the mean and range of its last tenth and nothing about ripple.

A reading carries the unit of what was measured, not of what it was bound as. The output voltage is
read by the bench binding with its sign (spec_run.Wave's rule), and only when the probe behind the
name is a voltage probe and its column in the record is in volts; an inductor current only from a
column in amperes. Anything else is listed as not measured with the reason, never relabelled, and
without a binding the output is never guessed from the order of the probes.
"""
from __future__ import annotations

import bisect
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
import json
import math
from pathlib import Path

from . import circuit_topology, design_flow, half_step_local, spice

# The reading stretch: the last 20 switching periods, long enough for a ripple, short enough to be the end.
SETTLE_PERIODS = 20
# Fewer samples than this in a switching period: the extremes are not the ripple.
MIN_SAMPLES = 8
# An averaged record (no switching ripple, sparse samples), or a stage whose carrier cannot be read:
# the last tenth of the record.
FALLBACK_SHARE = 0.1
# Four five-period means expose a rise and fall that cancel in two half-window means.
DRIFT_SEGMENTS = 4
# Compare their spread to the larger of the mean magnitude and ripple (also for zero-centred AC).
DRIFT_SHARE = 0.01
# A ripple at least this many times what the sheet designed for is flagged for review. A hint only:
# a deliberate design change, discontinuous conduction or parallel parts can explain it.
RIPPLE_HINT = 2.0
# Read at most this many megabytes from the end of a record to find the reading stretch.
TAIL_LIMIT = 256 * 1024 * 1024
MAX_CASES = 8


class Unreadable(ValueError):
    """A run of this version whose waveform cannot speak for it; the message says why.  ``plain`` says it to a
    reader who is not looking at the engineering draft's page."""

    def __init__(self, words: str, plain: str | None = None):
        super().__init__(words)
        self.plain = plain or words


class _Unread(Unreadable):
    """This record is left out for a reason that says nothing against it (trimmed, another case)."""


class _Distrusted(Unreadable):
    """This record does not match what was stored about it: its numbers are not shown."""


# What reading a damaged or missing file of a run can raise.
_DAMAGED = (OSError, ValueError, KeyError, TypeError, AttributeError)


# ---------------------------------------------------------------- the waveform file
PROBE_KINDS = {"voltage": "电压", "current": "电流", "drive": "驱动信号", "control": "控制信号", "motor": "电机量"}
UNIT_NAMES = {"1": "无量纲（驱动或控制信号）"}


def _bare(probe: str) -> str:
    """The probe name behind a binding: the sign and the period-mean prefix only say how it is read."""
    from .waveform_readout import PERIOD_AVG
    return probe.lstrip("-").removeprefix(PERIOD_AVG)


def _ends(path: Path) -> tuple[float, float]:
    """The first and the last time in a record."""
    with path.open("rb") as f:
        f.readline()
        first = f.readline().decode("utf-8", "replace").split(",")[0]
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 4096))
        last = [x for x in f.read().decode("utf-8", "replace").splitlines() if x.strip()][-1]
    try:
        return float(first), float(last.split(",")[0])
    except ValueError:
        raise _Unread("记录没有数据行") from None


def _tail(path: Path, start: float, probes: dict[str, str]) -> tuple[list[float], dict, dict]:
    """(times, {probe: values}, {probe: why it is missing}) of the rows with time >= start, read from
    the end of the file. probes: {name as bound: the unit its column must be recorded in}. A probe
    written with a leading minus is read negated, and a name is matched the way the graded readings
    match it (spec_run.Wave.resolve). The simulator writes every column as <probe>_<unit>: a column in
    another unit is not that quantity, whatever it was bound as."""
    from .spec_run import SpecRunError, Wave
    with path.open("rb") as f:
        header = f.readline().decode("utf-8-sig").strip().split(",")
        body = f.tell()
        if not header or header[0] != "time_s":
            raise _Unread("记录第一列不是 time_s")
        index, missing = {}, {}
        for probe, unit in probes.items():
            try:
                column = Wave.resolve(header[1:], probe)
            except SpecRunError as exc:
                missing[probe] = str(exc)
                continue
            name = _bare(probe)
            if column != f"{name}_{unit}":
                recorded = column[len(name) + 1:] if column.startswith(name + "_") else ""
                missing[probe] = (f"记录里 {name} 一列的单位是 {UNIT_NAMES.get(recorded, recorded)}，不是 {unit}"
                                  if recorded else f"记录里 {name} 一列没有写单位，不能确认是 {unit}")
                continue
            index[probe] = header.index(column)
        f.seek(0, 2)
        size, chunk = f.tell(), 1 << 20
        while True:
            offset = max(body, size - chunk)
            f.seek(offset)
            lines = f.read().decode("utf-8", "replace").splitlines()
            if offset > body:
                lines = lines[1:]          # the first line may be cut in half
            rows = [line.split(",") for line in lines if line.strip()]
            first = float(rows[0][0]) if rows else math.inf
            if first <= start or offset <= body or chunk >= TAIL_LIMIT:
                break
            chunk *= 4
    sign = {probe: -1.0 if probe.startswith("-") else 1.0 for probe in index}
    t, cols = [], {probe: [] for probe in index}
    for row in rows:
        time = float(row[0])
        if time < start:
            continue
        t.append(time)
        for probe, i in index.items():
            cols[probe].append(sign[probe] * float(row[i]))
    return t, cols, missing


def _at(t, y, x):
    i = bisect.bisect_left(t, x)
    if i <= 0:
        return y[0]
    if i >= len(t):
        return y[-1]
    if t[i] == t[i - 1]:
        return y[i]
    return y[i - 1] + (y[i] - y[i - 1]) * (x - t[i - 1]) / (t[i] - t[i - 1])


def _mean(t, y, a, b):
    """Time-weighted mean over [a, b], the two ends interpolated."""
    if b <= a:
        return _at(t, y, a)
    i, j = bisect.bisect_right(t, a), bisect.bisect_left(t, b)
    xs = [a, *t[i:j], b]
    ys = [_at(t, y, a), *y[i:j], _at(t, y, b)]
    return sum((xs[k] - xs[k - 1]) * (ys[k] + ys[k - 1]) / 2 for k in range(1, len(xs))) / (b - a)


def _stats(t, y, a, b):
    """Compare time-weighted means over equal durations, including for nonuniform sampling."""
    i = bisect.bisect_left(t, a)
    seen = y[i:] or y[-1:]
    edges = [a + (b - a) * k / DRIFT_SEGMENTS for k in range(DRIFT_SEGMENTS)] + [b]
    means = [_mean(t, y, left, right) for left, right in zip(edges, edges[1:])]
    low, high = min(seen), max(seen)
    scale = max(max(map(abs, means)), high - low, 1e-12)
    return {"mean": _mean(t, y, a, b), "min": low, "max": high, "pp": high - low,
            "samples": len(seen), "drift": (max(means) - min(means)) / scale > DRIFT_SHARE}


# ---------------------------------------------------------------- what is read
def _channels(table, stages):
    """([{label, probe, unit, element, hz}], notes). hz: the carrier the stretch is counted in."""
    probes = [p for p in (table.get("simulation") or {}).get("probes") or [] if isinstance(p, dict) and p.get("name")]
    rates = [circuit_topology.carrier(table, stage)["hz"] for stage in stages]
    out, notes = [], []
    for stage, hz in zip(stages, rates):
        for ref in stage["inductors"]:
            name = next((p["name"] for p in probes if p.get("kind") == "current" and p.get("element") == ref), None)
            if name is None:
                notes.append(f"{ref} 电流没有测点，缺测")
            else:
                out.append({"label": f"{ref} 电流", "probe": name, "unit": "A", "element": ref, "hz": hz})
    # The slowest carrier: a stretch that holds SETTLE_PERIODS of it holds at least as many of the others.
    slowest = min(rates) if rates and all(rates) else None
    said = ((table.get("bench") or {}).get("probes") or {}).get("output_voltage") \
        if isinstance(table.get("bench"), dict) else None
    listed = [said] if isinstance(said, str) else list(said) if isinstance(said, list) else []
    voltages = "、".join(p["name"] for p in probes if p.get("kind") == "voltage")
    known = f"（图中电压测点有 {voltages}）" if voltages else ""
    by_name = {p["name"]: p for p in probes}
    for item in listed:
        # Each bound name on its own: the sign says which way it is read, the probe says what it is.
        name = _bare(item) if isinstance(item, str) else ""
        probe = by_name.get(name)
        if not name:
            notes.append(f"输出电压缺测：bench.probes.output_voltage 里的 {item!r} 不是测点名{known}")
        elif probe is None:
            notes.append(f"输出电压缺测：bench.probes.output_voltage 绑定的 {name} 不是图中的测点{known}")
        elif probe.get("kind") != "voltage":
            kind = PROBE_KINDS.get(probe.get("kind"), str(probe.get("kind")))
            notes.append(f"输出电压缺测：bench.probes.output_voltage 绑定的 {name} 是{kind}测点，不是电压测点，"
                         f"不当作输出电压读{known}")
        else:
            label = "输出电压" if len(listed) == 1 else f"输出电压 {item}"
            out.append({"label": label, "probe": item, "unit": "V", "element": None, "hz": slowest})
    if not listed:
        notes.append("输出电压缺测：bench.probes.output_voltage 没有指明哪个测点是输出，不按测点顺序猜" + known)
    return out, notes


def _averaged(table) -> bool:
    outputs = ((table.get("closed_loop") or {}).get("outputs") or {}) if isinstance(table.get("closed_loop"), dict) else {}
    return any(isinstance(out, dict) and out.get("model") == "average" for out in outputs.values())


def _theory(stage, theory):
    if stage.get("theory") is None or not theory.get("stages"):
        return None
    sheet = theory["stages"][stage["theory"]]
    return sheet.get("design") or None


def _hints(row, design, installed_l):
    """Readings set against the sheet's design ripple: numbers, and a flag only when far apart."""
    if not design or "pp" not in row:
        return
    ripple = design["inductor_ripple_a"]
    row["design_ripple_a"] = ripple
    row["design_peak_a"] = design["inductor_peak_a"]
    if installed_l:
        # The same corner with the installed inductance: ΔI scales as 1/L in CCM.
        row["installed_ripple_a"] = ripple * design["inductance_h"] / installed_l
    if not row["steady"]:
        # Too short, too coarse or still moving: the range holds a start-up or a transition, so it is
        # listed as it was read and never set against the steady design ripple.
        return
    row["ripple_ratio"] = row["pp"] / ripple
    if row["ripple_ratio"] >= RIPPLE_HINT:
        row["hint"] = (f"{row['label']}峰峰 {row['pp']:.3g} A，为计算书设计纹波 {ripple:.3g} A 的 "
                       f"{row['ripple_ratio']:.3g} 倍。核对电感量、饱和电流、峰值电流和是否进入断续；"
                       "工作点与计算书最坏点不同时不能直接比较")


def estimates(table: dict, theory: dict, stages: list) -> list:
    """Before any reading: the sheet's ripple at the installed inductance (CCM, ΔI scales as 1/L), so a
    changed inductor shows up in the draft even without a simulation. A flag, never a verdict."""
    comp = (table.get("simulation") or {}).get("components") or {}
    out = []
    for stage in stages:
        design = _theory(stage, theory)
        if not design or not design.get("inductance_h"):
            continue
        assumed = theory["stages"][stage["theory"]].get("frequency_source") == "assumed"
        for ref in stage["inductors"]:
            try:
                installed = spice.number(comp.get(ref, {}).get("value"), ref)
            except (spice.SpiceError, TypeError):
                continue
            if installed <= 0:
                continue
            ripple = design["inductor_ripple_a"]
            row = {"element": ref, "installed_h": installed, "design_h": design["inductance_h"],
                   "design_ripple_a": ripple, "installed_ripple_a": ripple * design["inductance_h"] / installed,
                   "assumed_fs": assumed}
            row["ratio"] = row["installed_ripple_a"] / ripple
            if row["ratio"] >= RIPPLE_HINT:
                row["hint"] = (f"{ref} 实装 {installed * 1e6:.3g} µH，按计算书工作点推算纹波约 "
                               f"{row['installed_ripple_a']:.3g} A，为设计纹波 {ripple:.3g} A 的 {row['ratio']:.3g} 倍"
                               "（连续导通估算，未仿真" + ("，开关频率是假设值" if assumed else "")
                               + "）。核对饱和电流、峰值电流和是否进入断续")
            out.append(row)
    return out


# ---------------------------------------------------------------- whose record it is
def _differences(before: dict, after: dict, profile) -> list[str]:
    """What separates two tables, in words a page can list: design values first, then the fields the
    design values leave out (delays, states, bench values, run settings, probes), then the identity
    categories nothing above explains."""
    out = []
    try:
        for c in design_flow.changed(design_flow.fingerprint(before), design_flow.fingerprint(after)):
            out.append(f"{c['name']} {c['before']} → {c['after']}")
    except (TypeError, ValueError, KeyError, AttributeError):
        pass
    sims = [t.get("simulation") if isinstance(t.get("simulation"), dict) else {} for t in (before, after)]
    comps = [s.get("components") or {} for s in sims]
    for ref in sorted({*comps[0], *comps[1]}):
        b, a = (c.get(ref) if isinstance(c.get(ref), dict) else {} for c in comps)
        for key in sorted({*b, *a}):
            if b.get(key) != a.get(key) and not any(o.startswith(f"{ref}.{key} ") for o in out):
                out.append(f"{ref}.{key} {b.get(key)} → {a.get(key)}")
    trs = [s.get("transient") if isinstance(s.get("transient"), dict) else {} for s in sims]
    for key in sorted({*trs[0], *trs[1]}):
        if trs[0].get(key) != trs[1].get(key):
            out.append(f"仿真设置 {key} {trs[0].get(key)} → {trs[1].get(key)}")
    probes = [{p.get("name"): p for p in s.get("probes") or [] if isinstance(p, dict)} for s in sims]
    moved = sorted(str(n) for n in {*probes[0], *probes[1]} if probes[0].get(n) != probes[1].get(n))
    if moved:
        out.append("测点 " + "、".join(moved) + " 的定义")
    was, now = circuit_topology.identity(before, profile), circuit_topology.identity(after, profile)
    covered = {"测点": bool(moved), "器件延迟": any(".delay " in o for o in out)}
    for name in sorted({*was, *now}):
        if was.get(name) != now.get(name) and not covered.get(name):
            out.append(name)
    return out


def _old(event, changes, what="属于旧电路", apart="circuit"):
    """``apart``: what separates the run from this version: its "circuit", only the "control" file the circuit
    links to, only its run "settings", or (nothing in its table) the "files" its netlist was written from."""
    return {"event": event, "changes": changes, "what": what, "apart": apart}


def _apart(recorded: dict, table: dict, candidate, forms) -> str:
    """"control" when the linked controller file is all that separates a run from this version, else "circuit".
    ``forms``: the fingerprints this version goes by."""
    said, loop = ((t.get("closed_loop") or {}) for t in (candidate.table, recorded))
    if not (isinstance(said.get("control"), str) and loop.get("control")):
        return "circuit"
    swapped = {**recorded, "closed_loop": {**loop, "control": table["closed_loop"]["control"]}}
    return "control" if circuit_topology.fingerprint(swapped, candidate.profile) in forms else "circuit"


def _stored_table(table, name: str) -> dict:
    """The circuit table a run kept beside its files, once it has in good form what the solver takes no table
    without (spice.make_deck).  Short of that it is a damaged file and says nothing of whose circuit was run, least
    of all that it was another one."""
    def section(part, key):
        return part.get(key) if isinstance(part, dict) else None

    def dicts(items):
        return bool(items) and all(isinstance(item, dict) for item in items)
    simulation, loop = section(table, "simulation"), section(table, "closed_loop")
    elements, netlist, parts = section(table, "elements"), section(table, "netlist"), section(simulation, "components")
    modules = isinstance(section(table, "modules"), dict)            # then the parts may all be inside them
    sound = {
        "elements": isinstance(elements, list) and (dicts(elements) or modules and not elements),
        "netlist": isinstance(netlist, dict) and bool(netlist or modules) and all(isinstance(n, str) for n in netlist.values()),
        "simulation.components": isinstance(parts, dict) and dicts(parts.values()),
        "simulation.ground": isinstance(section(simulation, "ground"), str) and simulation["ground"] != "",
        "simulation.probes": isinstance(section(simulation, "probes"), list) and dicts(simulation["probes"]),
        "simulation.transient": isinstance(section(simulation, "transient"), dict),
        # what a circuit may do without
        "bench": isinstance(section(table, "bench"), (dict, type(None))),
        "closed_loop": isinstance(loop, (dict, type(None))) and isinstance(section(loop, "outputs"), (dict, type(None)))}
    if wrong := [key for key, fine in sound.items() if not fine]:
        raise ValueError(f"{name} 里的电路表不完整或格式不对：{'、'.join(wrong)}")
    return table


def _recorded_table(context, candidate):
    """The table a single run was made from, with the controller as that run read it."""
    table = _stored_table(context.get("table") if isinstance(context, dict) else None, half_step_local.CONTEXT)
    loop = table.get("closed_loop")
    if isinstance(loop, dict) and isinstance(loop.get("control"), str):
        if isinstance(context.get("control"), dict):
            return {**table, "closed_loop": {**loop, "control": context["control"]}}
        return circuit_topology.with_control(table, context.get("base_dir") or candidate.base_dir)
    return table


def _first_line(exc) -> str:
    return str(exc).splitlines()[0][:160] if str(exc) else type(exc).__name__


@dataclass
class Run:
    """One simulation of the design log that is this version's own, whether or not its files can still be read."""
    event: dict
    cases: list          # the well-formed rows of its report: {"id" (None for a single run), "ok", "values", "error"}
    read: Callable       # (case id) -> (waveform path, averaged model); Unreadable says why it cannot be read
    designed: list = field(default_factory=list)      # the cases of the batch's spec, by the design log
    given: list = field(default_factory=list)         # those it was to run, finished or not, by the design log
    doubt: str = ""      # what is wrong with its report or its log entry; then none of its numbers stand
    open: str = ""       # why ``given`` may not be all of them: the log does not say it, or says it badly
    stored: dict = field(default_factory=dict)        # a batch's own copy of its input: {"table", "spec", "bench"}
    sealed: bool = False                              # that copy is the one the design log has the digest of

    @property
    def single(self) -> bool:
        """A single run, by a log entry that is whole: it was given no case of a spec."""
        return self.event.get("tool") == "simulate_candidate" and not self.open

    def gave(self, case) -> bool | None:
        """Whether it was to run this case; None when that cannot be said for certain.  Only a certain no lets a
        search for the case go on to an older run: the log and the report are two witnesses, and a case that
        either of them names is not one the batch did not run."""
        if self.single:
            return False
        if case in self.given:
            return True
        return None if self.open or case in [row.get("id") for row in self.cases] else False


def _names(value, among=None) -> list | None:
    """A list of case names as the log and the reports write it, each once and all in ``among``; else None."""
    if not isinstance(value, list) or not all(isinstance(name, str) and name for name in value):
        return None
    return None if len(set(value)) < len(value) or among is not None and set(value) - set(among) else list(value)


def _roster(event: dict, report=None, *, filed: bool = True) -> tuple[list, list, str, str]:
    """(designed, given, doubt, open) of a batch, for Run.

    The design log is the witness: it is written once, when the batch ends, outside the batch's folder.  An entry
    without ``cases_given`` (written before 2026-12-24) says it by ``partial``: a whole batch runs every case of
    its spec, and what a partial one left out only its report says; an entry of before 2026-12-07 has no lists at
    all.  What an earlier version did not write is not held against the report, it only leaves ``given`` open.
    The report has to tell the same story, each case of the list once, nothing else, the same ones finished.  A row
    that got lost, lost its name or was doubled is a damaged report, never a batch that did not run the case.  The
    fields are taken for what they are written as: an ``ok`` that is no JSON true or false says nothing, whatever
    Python makes of it.  ``filed``: whether there is a report to hold against the log (False: its folder is gone)."""
    designed, given, finished, unsaid = [], [], None, ""
    if all(event.get(key) is None for key in ("all_cases", "cases_run", "cases_given")):
        unsaid = "设计日志没有写这一批跑了哪些工况（旧版本留下的记录）"
    else:
        bad = "设计日志里这一批的工况清单格式不对或前后不符"
        designed = list(event["all_cases"]) if isinstance(event.get("all_cases"), dict) else []
        finished = _names(event.get("cases_run"), designed)
        if not designed or finished is None:
            return designed, [], bad, bad
        if event.get("cases_given") is not None:
            given = _names(event["cases_given"], designed)
            if not given or set(finished) - set(given):
                return designed, [], bad, bad
        elif event.get("partial") is False:
            given = list(designed)
        else:
            review = report.get("source_review") if isinstance(report, dict) else None
            left_out = _names(review.get("unrun_cases"), designed) if isinstance(review, dict) else None
            if left_out is None:
                given, unsaid = finished, "这一批只跑了一部分工况，设计日志只写了跑成的几个（旧版本留下的记录）"
            else:
                given = [case for case in designed if case not in left_out or case in finished]
    if not filed:
        return designed, given, "", unsaid
    rows = report.get("cases") if isinstance(report, dict) else None
    if not isinstance(rows, list):
        return designed, given, "报告读不出来或没有工况表（report.json 缺失或损坏）", unsaid
    ids = [row.get("id") if isinstance(row, dict) else None for row in rows]
    named = [case for case in ids if isinstance(case, str) and case]
    wrong = [f"少了 {case}" for case in given if case not in named]
    wrong += [f"{case} 有 {named.count(case)} 条" for case in dict.fromkeys(named) if named.count(case) > 1]
    if not unsaid:
        wrong += [f"多出 {case}" for case in dict.fromkeys(named) if case not in given]
    if len(named) < len(ids):
        wrong.append(f"{len(ids) - len(named)} 条没有工况编号")
    for row in [row for row, case in zip(rows, ids) if case in named and (unsaid or case in given)]:
        if type(row.get("ok")) is not bool:
            wrong.append(f"{row['id']} 的 ok " + (f"写成了 {json.dumps(row['ok'], ensure_ascii=False)[:40]}，不是 true 或 false"
                                                 if "ok" in row else "没有写"))
        elif finished is not None and row["ok"] != (row["id"] in finished):
            wrong.append(f"{row['id']} 日志记的是{'跑成' if row['id'] in finished else '没跑成'}，报告写的相反")
    return designed, given, "报告的工况表和设计日志对不上：" + "，".join(wrong) if wrong else "", unsaid


FILED_BY = {"simulate_candidate": "run_id", "run_design_cases": "report_file"}   # where a run's log entry says it is
# What only the other tool writes into its entries.
_FOREIGN = {"simulate_candidate": ("report_file", "partial", "margins", "indicators", "all_cases", "cases_run",
                                   "cases_given", "spec_sha256", "rows"),
            "run_design_cases": ("run_id",)}
# What only a run's entry holds.  A checkpoint, too, names a report and says whether it was partial.
_RUN_FIELDS = ("run_id", "all_cases", "cases_run", "cases_given", "input_sha256", "changed", "conditions")


def is_run(event: dict) -> bool:
    """Whether a design log entry is a simulation.  Any mark of one says so: a garbled word in the entry does not
    make the newest run disappear."""
    return event.get("kind") == "run" or event.get("tool") in list(FILED_BY) or any(key in event for key in _RUN_FIELDS)


def folder_name(event: dict) -> str:
    """The folder a run's log entry names, "" when it names none."""
    if isinstance(event.get("report_file"), str):
        return Path(event["report_file"].replace("\\", "/")).parent.name
    return f"run-{event['run_id']}" if isinstance(event.get("run_id"), str) and event["run_id"] else ""


def _garbled(event: dict) -> str:
    """What makes a run's log entry one that no tool wrote, or "".

    An entry is written whole, by one tool.  When its fields do not go together one of them has changed since,
    and nobody can say which: such an entry is not a single run because it calls itself one, nor another
    candidate's because it names another.  An entry that carries what is written since 2026-12-24
    (``input_sha256``, ``cases_given``) has to carry all of it."""
    tool = event.get("tool")
    if tool not in list(FILED_BY):
        return "设计日志里没有写是哪个工具跑的（tool）"
    foreign = [key for key in _FOREIGN[tool] if key in event]
    if foreign:
        return f"设计日志里这一条前后矛盾：写的是 {tool}，却带着 {'、'.join(foreign[:4])}"
    if not isinstance(event.get(FILED_BY[tool]), str) or not event[FILED_BY[tool]]:
        return f"设计日志里没有写它的目录（{FILED_BY[tool]}）"
    if not isinstance(event.get("candidate_id"), str) or not event["candidate_id"]:
        return "设计日志里没有写是哪个候选跑的（candidate_id）"          # both tools have, since there is a log
    if "input_sha256" in event or "cases_given" in event:
        batch = tool == "run_design_cases"
        whole = {"input_sha256": isinstance(event.get("input_sha256"), str),
                 "cases_given": not batch or event.get("cases_given") is not None,
                 "spec_sha256": not batch or isinstance(event.get("spec_sha256"), str),
                 "partial": not batch or type(event.get("partial")) is bool}
        if lacking := [key for key, fine in whole.items() if not fine]:
            return f"设计日志里这一条不完整：{'、'.join(lacking)} 缺失或格式不对"
    return ""


def _refusing(failure: Unreadable) -> Callable:
    def read(_case):
        raise failure
    return read


def lost(event: dict, why: str) -> Run:
    """The run of a log entry whose files cannot be held against this version: what the log alone still knows of
    it.  An entry that contradicts itself is no witness either, so it may have been given any case."""
    refuse = _refusing(_Distrusted(why))
    if _garbled(event):
        return Run(event, [], refuse, doubt=why, open=why)
    if event["tool"] == "simulate_candidate":
        return Run(event, [{"id": None, "ok": True}], refuse, doubt=why)
    designed, given, _, unsaid = _roster(event, filed=False)
    return Run(event, [{"id": case, "ok": True} for case in given], refuse, designed=designed, given=given,
               doubt=f"{why}；{unsaid}" if unsaid else why, open=unsaid)


def _input(path: Path, event: dict) -> tuple[dict, bool]:
    """(what a run stored of its input, whether the design log vouches for it).  The file is written once; one
    whose content is not what the log has the digest of says nothing about the run, however well it reads."""
    data = json.loads(path.read_text(encoding="utf-8"))
    said = event.get("input_sha256")
    if said is not None and design_flow.spec_digest(data) != said:
        raise ValueError(f"{path.name} 的内容与设计日志记的摘要不符，可能损坏或被改写")
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} 的格式不对")
    return data, said is not None


def _single(ws, candidate, table, now, event):
    from .waveform_source import run_signature, validate_source
    folder = ws._path(ws.output_dir / ("run-" + event["run_id"]))
    context, sealed = _input(folder / half_step_local.CONTEXT, event)
    recorded = _recorded_table(context, candidate)
    path = ws._path(folder / context["csv"])
    if circuit_topology.fingerprint(recorded, candidate.profile) != now:
        return _old(event, _differences(recorded, table, candidate.profile),
                    apart=_apart(recorded, table, candidate, (now,)))
    source = half_step_local._source(path)
    if source.get("kind") != "ngspice" or not isinstance(source.get("signature"), str):
        raise _Distrusted("波形旁没有本工具写下的来源记录（.source.json），不采信")

    def signature(of, base_dir):
        return run_signature(half_step_local.recorded_deck(
            {"profile": candidate.profile, "base_dir": base_dir, "cycle_recording": context.get("cycle_recording")}, of))
    try:
        ours = signature(table, candidate.base_dir)
    except (spice.SpiceError, ValueError, OSError, KeyError, TypeError) as exc:
        raise _Unread(f"本版电路无法重建网表，记录无从核对：{_first_line(exc)}") from None
    if ours != source["signature"]:
        # The same circuit, another netlist.  Another version only if its own table makes another netlist than
        # this version's, and that table is vouched for: by the log, or by the signature it still rebuilds.
        try:
            theirs = signature(recorded, context.get("base_dir") or candidate.base_dir)
        except (spice.SpiceError, ValueError, OSError, KeyError, TypeError):
            theirs = ours
        surely = theirs != ours and (sealed or theirs == source["signature"])
        return _old(event, _differences(recorded, table, candidate.profile),
                    "的网表与本版不同，" + ("工况或仿真设置已改" if surely else "引用的文件在仿真后改过，或来源记录被改写"),
                    apart="settings" if surely else "files")
    if not path.is_file():
        raise _Unread("波形文件已裁剪或缺失")
    try:
        validate_source(source, half_step_local._sha(path))
    except ValueError:
        raise _Distrusted("波形 CSV 与来源记录的摘要不符（文件被替换或改写），不采信") from None
    return Run(event, [{"id": None, "ok": True}], lambda _case: (path, _averaged(recorded)),
               stored=context, sealed=sealed)


def _batch_case(ws, candidate, layout, spec, by_id, report, row, engine):
    """(path, averaged) of one finished batch case that is this version's own run."""
    from . import run_records, spec_run
    case_id = row["id"]
    folder = report.parent / case_id
    path = ws._path(folder / "waveforms.csv")
    if row.get("speedup", 1) != 1:
        raise _Unread("时间被压缩，未读")
    if row.get("two_stage") or (folder / half_step_local.CONTEXT).exists():
        raise _Unread("是两段式记录，开关短窗由下面的风险表读取，这里未读", "是两段式记录（平均长段加开关短窗），核算还不读这种记录")
    if not row.get("waveforms") or not path.is_file():
        raise _Unread("记录已裁剪或缺失，未读")
    if ws._path(row["waveforms"]) != path:
        raise _Distrusted("波形路径与报告不符，不采信")
    if by_id is not None and (case_id not in by_id or by_id[case_id].values != row.get("values")):
        raise _Unread("的工况定义与当前指标表不同，未读")
    if not engine:
        raise _Unread("缺少 ngspice，无法核对来源，未读")
    try:
        base, bench = spec_run.measured_load(layout, spec_run.bench_of(layout))
        expected, ctx = spec_run.apply_case(base, bench, row["values"], spec, check_rows=False)
        deck = spice.make_deck(expected, candidate.profile, candidate.base_dir)
        key = run_records.key(deck, engine)
    except (spec_run.SpecRunError, spice.SpiceError, ValueError, KeyError, TypeError, OSError) as exc:
        raise _Unread(f"本版电路无法重建该工况的网表，未读：{_first_line(exc)}") from None
    if ctx["k"] != 1:                                 # whatever the report says of it
        raise _Unread("时间被压缩，未读")
    try:
        stored = json.loads((folder / run_records.KEY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise _Distrusted("没有运行记录（record.json），不采信") from None
    if not isinstance(stored, dict) or not isinstance(stored.get("key"), dict):
        raise _Distrusted("的运行记录（record.json）格式不对，不采信")
    if stored["key"].get("signature") != key["signature"]:
        raise _Unread("的网表与本版不同（工况、仿真设置或控制已改），未读")
    records = run_records.Records()
    records.add(folder)
    hit = records.find(key, engine=engine)
    if not hit or hit[1].get("engine") != run_records.engine_identity(engine):
        raise _Distrusted("的波形、续跑状态或仿真程序与运行记录不符，不采信")
    return path, row.get("model") == "average" or ctx.get("model") == "average"


def _batch(ws, candidate, table, now, event, spec, cases):
    from . import design_spec
    from .checkpoint_reading import INPUT_FILE
    from .layout import Layout
    report = ws._path(event["report_file"])
    if report.parent.parent != ws._path(ws.output_dir) or report.name != "report.json":
        raise ValueError("设计日志写的报告位置不在输出目录里")
    stored, sealed = _input(report.with_name(INPUT_FILE), event)
    if event.get("spec_sha256") is not None and design_flow.spec_digest(stored.get("spec")) != event["spec_sha256"]:
        raise ValueError(f"{INPUT_FILE} 里的指标表与设计日志记的摘要不符")
    recorded = circuit_topology.with_control(_stored_table(stored.get("table"), INPUT_FILE), candidate.base_dir)
    layout = Layout.from_dict(table)
    # The batch keeps the table as the layout writes it back; compare it in that form too.
    forms = now, circuit_topology.fingerprint(layout.to_dict(), candidate.profile)
    if circuit_topology.fingerprint(recorded, candidate.profile) not in forms:
        return _old(event, _differences(recorded, table, candidate.profile),
                    apart=_apart(recorded, table, candidate, forms))
    # from here on the run is known to be this version's: a report that cannot be read leaves it in doubt, not unknown
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    designed, given, doubt, unsaid = _roster(event, data)
    listed = data.get("cases") if isinstance(data, dict) else None
    listed = [row for row in listed if isinstance(row, dict)] if isinstance(listed, list) else []
    engine = spice.executable()
    by_id = {case.id: case for case in cases} if cases else None

    def read(case_id):
        row = next(row for row in listed if row.get("id") == case_id)
        if spec is not None:
            return _batch_case(ws, candidate, layout, spec, by_id, report, row, engine)
        if not isinstance(stored.get("spec"), dict):
            raise _Distrusted(f"存下的指标表（{INPUT_FILE}）格式不对，不采信")
        if [case.values for case in design_spec.cases(stored["spec"]) if case.id == case_id] != [row.get("values")]:
            raise _Distrusted("报告里写的工况取值与那一批的指标表不同，不采信")
        return _batch_case(ws, candidate, layout, stored["spec"], by_id, report, row, engine)
    return Run(event, listed, read, designed=designed, given=given, doubt=doubt, open=unsaid, stored=stored, sealed=sealed)


def runs(ws, candidate, table: dict, spec=None, cases=(), candidate_id: str | None = None):
    """Every simulation of the design log set against this version of the circuit, newest first: the one place
    that says whose run a log entry is, for every reader of this version's records.

    Yields ("own", Run) for a run that is this version's own by the first condition at the top of this module
    (the same circuit); its ``read`` checks the other two for the case it is asked for, so a run whose waveform
    was trimmed, replaced or never finished is still there, with the cases it was given.  ("old", record) is a
    run that is certain to be of another version (record["changes"] says what separates them, ``apart`` where it
    lies: _old).  ("lost", (event, words)) is an entry nobody can say that of: its files are gone or damaged, the
    entry contradicts itself, or its files and the entry do not agree.  It may be this version's latest run, so a
    reader stops at it unless ``lost(event, words).gave(case)`` is a plain False for the case it looks for.
    Newest is by the order of the log, to which a run is appended when it ends; its time is not held against that
    order (a clock may be set back, two runs may end in one second), so entries put in another order by hand pass.
    ``table`` is the candidate's table with its controller read in (circuit_topology.with_control)."""
    now = circuit_topology.fingerprint(table, candidate.profile)
    events = [event for event in ws.design_log.load()["events"] if is_run(event)]
    folders = Counter(map(folder_name, events))
    for event in reversed(events):
        if wrong := _garbled(event):
            yield "lost", (event, wrong)
            continue
        if folders[folder_name(event)] > 1:
            yield "lost", (event, f"设计日志里有 {folders[folder_name(event)]} 条写着同一个目录 {folder_name(event)}")
            continue
        try:
            if event["tool"] == "simulate_candidate":
                try:
                    found = _single(ws, candidate, table, now, event)
                except Unreadable as exc:             # raised only once the circuit is known to be this one
                    found = Run(event, [{"id": None, "ok": True}], _refusing(exc))
            else:
                found = _batch(ws, candidate, table, now, event, spec, cases)
        except _DAMAGED as exc:
            words = f"缺 {Path(exc.filename).name}" if isinstance(exc, FileNotFoundError) and exc.filename \
                else _first_line(exc)
            yield "lost", (event, "文件损坏" if words.isascii() else words)
            continue
        if isinstance(found, Run):
            yield "own", found
            continue
        # A candidate's table never changes: what this very candidate ran and stored cannot be another circuit, nor
        # another netlist.  Only the controller file it links to can have changed since.
        same = candidate_id is not None and event.get("candidate_id") == candidate_id
        if same and found["apart"] in ("circuit", "settings"):
            changes = "、".join(found["changes"][:3]) or "未能定位到具体字段"
            yield "lost", (event, f"存下的电路表和这个候选自己的电路表对不上（{changes}），可能损坏或被改写")
        elif found["apart"] == "files":
            yield "lost", (event, "这一次" + found["what"])
        else:
            yield "old", found


def _readable(run: Run) -> dict:
    """What of a run can be read: {"event", "items": [(case id or None, waveform path, averaged model)], "notes"}."""
    if run.single:
        return {"event": run.event, "items": [(None, *run.read(None))], "notes": []}
    if run.doubt:
        raise _Distrusted(run.doubt)
    items, distrusted = [], []
    notes = [f"{row['id']} 没有跑成，没有读数" for row in run.cases if not row["ok"]]
    for row in [row for row in run.cases if row["ok"]][:MAX_CASES]:
        try:
            items.append((row["id"], *run.read(row["id"])))
        except _Distrusted as exc:
            distrusted.append(f"{row['id']} {exc}")
        except _Unread as exc:
            notes.append(f"{row['id']} {exc}")
        except _DAMAGED:
            distrusted.append(f"{row['id']} 的记录读不出来，不采信")
    if not items and distrusted:
        raise _Distrusted("；".join(distrusted[:3]))
    return {"event": run.event, "items": items, "notes": distrusted + notes}


NO_STAND_IN = "更早的记录不拿来顶替"
NAMED_NOTES = 4          # reasons named in the one line that says no number could be read


def named(event: dict) -> str:
    """A run as the page names it: when, by which tool, in which folder."""
    return f"{event.get('at') or '日志没有写时间'}，{event.get('tool') or '没有写工具'}，{folder_name(event) or '没有写目录'}"


def _unverified(event, why, status="unverified") -> dict:
    """Nothing can be read of the newest run of this version: say which one and why, show no number."""
    head = "无法核对本版读数：最近一次仿真" if status == "unverified" else "本版最近一次仿真"
    return {"status": status, "rows": [], "hints": [],
            "record": {"tool": event.get("tool"), "at": event.get("at"), "candidate_id": event.get("candidate_id"),
                       "run": folder_name(event) or "没有写目录"},
            "note": f"{head}（{named(event)}）{why}。{NO_STAND_IN}，本版读数待重新仿真。"}


def collect(ws, candidate, table: dict, theory: dict, stages: list, spec=None, cases=(),
            candidate_id: str | None = None) -> dict:
    """{status, rows, notes, hints, ...}. status: current (this version's newest run, with at least one reading),
    unread (that run is known and nothing speaks against it, but no number could be read: stopped, trimmed, no
    probe), unverified (it cannot be read or trusted, or it cannot be ruled out that a damaged one is this
    version's), old (only runs of other versions exist), none.  record names the run where there are no rows."""
    table = circuit_topology.with_control(table, candidate.base_dir)
    older = None
    for state, found in runs(ws, candidate, table, spec, cases, candidate_id):
        if state == "lost":
            event, words = found
            return _unverified(event, f"的记录缺失、损坏或自相矛盾（{words}），无法确认跑的是哪一版电路")
        if state == "old":
            older = older or found
            continue
        try:
            got = _read(table, theory, stages, _readable(found))
        except Unreadable as exc:
            return _unverified(found.event, exc)
        if not got["rows"]:
            return {**got, **_unverified(found.event, "没有可核实的读数：" + ("；".join(got["notes"][:NAMED_NOTES]) or "没有可读的测点"), "unread")}
        return got
    if older is None:
        return {"status": "none", "rows": [], "hints": [],
                "note": "本版电路还没有仿真记录。读数待 simulate_candidate 或 run_design_cases 后再出初设。"}
    event = older["event"]
    listed = "、".join(older["changes"][:6]) or "未能定位到具体字段"
    return {"status": "old", "rows": [], "hints": [],
            "record": {"tool": event.get("tool"), "at": event.get("at"), "candidate_id": event.get("candidate_id"),
                       "changes": older["changes"][:20]},
            "note": f"最近的仿真记录（{event.get('at', '')}，{event.get('tool')}）{older['what']}，改动有 {listed}。"
                    "旧读数不代表本版，本版读数待重新仿真。"}


# ---------------------------------------------------------------- the readings
def _stretch(channel, begin, end, averaged):
    """(start, periods or None) of one channel's reading stretch on the record's own axis."""
    hz = None if averaged else channel["hz"]
    if hz:
        start = max(begin, end - SETTLE_PERIODS / hz)
        return start, (end - start) * hz
    return end - FALLBACK_SHARE * (end - begin), None


def _read(table, theory, stages, record):
    event = record["event"]
    channels, missing = _channels(table, stages)
    comp = (table.get("simulation") or {}).get("components") or {}
    rows, notes, hints, plain = [], list(record["notes"]), [], []
    notes += missing
    source = {"tool": event.get("tool"), "at": event.get("at"), "candidate_id": event.get("candidate_id")}
    for case, path, averaged in record["items"]:
        prefix = f"{case} " if case else ""
        try:
            begin, end = _ends(Path(path))
            if not end > begin:
                raise _Unread("记录只有一个时刻")
            spans = [_stretch(channel, begin, end, averaged) for channel in channels]
            t, cols, absent = _tail(Path(path), min((s for s, _ in spans), default=end),
                                    {c["probe"]: c["unit"] for c in channels})
        except (OSError, ValueError, IndexError) as exc:
            notes.append(f"{prefix}{_first_line(exc)}")
            continue
        for channel, (start, periods) in zip(channels, spans):
            label, probe = channel["label"], channel["probe"]
            if probe in absent:
                notes.append(f"{prefix}{label}缺测：{absent[probe]}")
                continue
            if len(t) < 3:
                notes.append(f"{prefix}{label}读数段不足 3 个采样点，未读")
                continue
            start = max(start, t[0])
            stats = _stats(t, cols[probe], start, t[-1])
            row = {"case": case, "label": label, "element": channel["element"], "probe": probe, "unit": channel["unit"],
                   "window_s": [start, t[-1]], "samples": stats["samples"],
                   "mean": stats["mean"], "min": stats["min"], "max": stats["max"]}
            if periods is not None:
                # Counted on what was actually read, not on what was asked for.
                row["frequency_hz"] = channel["hz"]
                row["periods"] = (t[-1] - start) * channel["hz"]
                row["pp"] = stats["pp"]
                coarse = stats["samples"] < MIN_SAMPLES * row["periods"]
                # Long enough: the record reaches back the whole SETTLE_PERIODS. A record that begins
                # one sample after its own zero is short by that sample and no more; nothing else is
                # rounded up (19.5 periods are not 20).
                lack = begin - (end - SETTLE_PERIODS / channel["hz"])
                row["long_enough"] = (lack <= (t[1] - t[0]) * (1 + 1e-6)
                                      and row["periods"] >= SETTLE_PERIODS - 1)   # and it was read whole
                judged = row["long_enough"] and not coarse
                # Length and steadiness are two things: a stretch of full length that is still moving
                # (a start-up, a transition) is not steady.
                row["drift"] = stats["drift"] if judged else None
                row["steady"] = judged and not row["drift"]
                if not row["long_enough"]:
                    notes.append(f"{prefix}{label}只读到 {row['periods']:.4g} 个开关周期，不足 {SETTLE_PERIODS} 个："
                                 "不作稳态判断，不出纹波倍数提示")
                elif coarse:
                    notes.append(f"{prefix}{label}每个开关周期不足 {MIN_SAMPLES} 个采样点：峰峰值不代表纹波，"
                                 "不作稳态判断")
            else:
                row["steady"], row["drift"] = False, None
                if not averaged:
                    notes.append(f"{prefix}{label}读不到所在功率级唯一的开关频率，取记录末尾 "
                                 f"{FALLBACK_SHARE:.0%}，只列均值和范围")
            if channel["element"]:
                stage = next(s for s in stages if channel["element"] in s["inductors"])
                try:
                    installed = spice.number(comp.get(channel["element"], {}).get("value"), channel["element"])
                except (spice.SpiceError, TypeError):
                    installed = None
                _hints(row, _theory(stage, theory), installed)
            if row.get("hint"):
                hints.append(prefix + row["hint"])
            if row["drift"]:
                hints.append(f"{prefix}{label}在读数段按时间等分的 {DRIFT_SEGMENTS} 段均值仍相差超过 {DRIFT_SHARE:.0%}，"
                             f"还没有进入稳态：峰峰 {row['pp']:.3g} {row['unit']} 含启动或过渡过程，"
                             "只列原始范围，不与设计纹波比较。把仿真跑到稳态后再读")
            rows.append(row)
        if averaged:
            plain.append(case or "单次仿真")
    if plain:
        notes.append(f"平均模型记录（{'、'.join(plain)}）不含开关纹波，取记录末尾 {FALLBACK_SHARE:.0%}，只列均值和范围")
    return {"status": "current", "source": source, "rows": rows, "notes": notes, "hints": hints}
