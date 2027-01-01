"""Half-step recheck of one reading window, continued from the original run's own state.

A reading supports a pass only after the same circuit, run again with half the
maximum integration step and half the record interval, gives the same reading
(step_check.py).  Repeating a whole long run for that doubles its time, and a
35 s storage process or a converter that settles for seconds before a 10 ms
ripple window never finishes.  A bench engineer does not restart the converter
to look closer at one stretch of the waveform either: the converter keeps
running and only the oscilloscope's time base changes.

So the recheck is local.  The original run keeps the circuit's full state at a
number of instants (long_run.py: every capacitor voltage, inductor current, node
voltage and controller variable).  The recheck starts at the last such instant
that leaves a lead-in before the window (or at t = 0), runs to the end of the
window with every maximum integration step halved, and records the window at
half the interval.  The result is a record of its own: the original rows up to
the restart instant, then the rerun.  The reading is taken on both records and
compared as before.

What the local recheck does not show: an error the original run built up before
the restart instant (the rerun inherits that state).  The record says where it
restarted (``restart_s``); a reading that depends on the whole history, such as
a start-up peak, has its window start at 0 and is rerun from 0.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import shutil
import time
from pathlib import Path

CONTEXT = "recheck-context.json"    # written next to a run's CSV: what a later recheck needs to rebuild the circuit
FOLDER = "half_step_local"          # in the run's folder: one sub-folder per rechecked window
RECORD = "recheck.json"
# The rerun starts at least this many window lengths before the window, so the halved step has
# time to move the waveform before the reading starts (a later restart would only replay the
# original state).  One window length: a steady reading window is itself many switching cycles.
LEAD_WINDOWS = 1.0
SETTLED = re.compile(r"前段只求稳态：0～([-+.\deE]+) s ")     # spice.SETTLING_NOTE: until when the run only settled


class RecheckError(ValueError):
    """The local recheck cannot be made for this record; the message says what to do instead."""


def settling_until(csv_path: str | Path) -> float:
    """The end of the stretch of a record that ran at ngspice's own truncation-error factor although the table asks for
    a tighter one (spice.settling_until), 0 where there is none or the record does not say."""
    try:
        return float(_context(Path(csv_path), trimmed=True).get("settling_until_s") or 0.0)
    except (RecheckError, TypeError, ValueError):
        return 0.0


def save_context(csv_path: str | Path, table: dict, profile: str | None, base_dir, elapsed_s: float | None,
                 notes=(), cycle_recording=None, control: dict | None = None) -> Path:
    """Remember, next to a run's CSV, the circuit table and settings a later local recheck rebuilds it from.

    ``notes``: the run's notes; a run that went through only with a smaller step after "timestep too
    small" keeps that step (long_run.ran_max_step), and the recheck halves it.
    ``control``: the controller a linked control file held when this run read it. The recheck still
    rebuilds from the link (and refuses when the file has changed); a reader that asks which circuit
    the record belongs to (initial_readings) takes this copy, not the file as it is later."""
    from .long_run import ran_max_step
    path = Path(csv_path).with_name(CONTEXT)
    context = {"version": 1, "csv": Path(csv_path).name, "profile": profile,
               "base_dir": None if base_dir is None else str(base_dir), "elapsed_s": elapsed_s, "table": table}
    if cycle_recording is not None:
        context["cycle_recording"] = cycle_recording
    if control is not None:
        context["control"] = control
    csv = Path(csv_path)
    parts = csv.with_name("parts.json") if csv.name == "waveforms.csv" else csv.with_suffix(".parts.json")
    if ran := ran_max_step(notes, parts):
        context["ran_max_step"] = ran
    if settled := next((float(m[1]) for n in notes or () if (m := SETTLED.match(str(n)))), None):
        context["settling_until_s"] = settled
    path.write_text(json.dumps(context, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _sha(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def _source(csv_path: Path) -> dict:
    from .waveform_source import source_file
    try:
        record = json.loads(source_file(csv_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = None
    return record if isinstance(record, dict) else {}


def _context(csv_path: Path, *, trimmed: bool = False) -> dict:
    """The saved scene of a run.  ``trimmed``: also of a record cut down to its windows (run_budget.trim), for a
    reader that wants its circuit and starts nothing from it."""
    if not trimmed and not csv_path.is_file():
        from .run_budget import trimmed_note
        if note := trimmed_note(csv_path):
            raise RecheckError(note)
    try:
        context = json.loads(csv_path.with_name(CONTEXT).read_text(encoding="utf-8"))
        if context["csv"] != csv_path.name or not isinstance(context["table"], dict):
            raise KeyError("csv")
    except (OSError, ValueError, KeyError, TypeError):
        raise RecheckError("这份 CSV 旁边没有本工具留下的仿真现场（recheck-context.json）：它不是 simulate_candidate "
                           "直接生成的记录，无法从原仿真的状态接着补跑。请用 simulate_candidate(step_check=true) "
                           "重新仿真，或自己提供步长减半的记录 half_step_path") from None
    return context


def transient_of(deck) -> tuple[dict, float | None]:
    """A deck's record and step settings as long_run.tail_plan reads them, and its controller's sample period."""
    tr = {"stop": deck.stop, "step": deck.step, "max_step": deck.max_step}
    if deck.fine:
        tr.update(fine_start=deck.fine["start"], fine_step=deck.fine["step"], fine_max_step=deck.fine["max_step"])
    return tr, deck.digital_loop.plan.ts if deck.digital_loop else None


def splice(original: Path, target: Path, start: float, step: float, columns: list[str], segments: list[tuple], *,
           cycle_edges=False) -> None:
    """One record: the original rows up to the restart instant ``start``, then the rerun's parts.

    ``step``: the record interval of the rerun's first part, which says how close a row has to be
    to ``start`` to be that instant."""
    from .spice import SpiceError, waveform_output, write_segments
    with original.open(encoding="utf-8-sig", newline="") as source, waveform_output(target) as out:
        out.write(source.readline())
        previous = -math.inf
        if start > 0:
            # the original record up to the restart instant: the reading's prehistory
            limit = start + step * 1e-3
            for line in source:
                t = float(line.split(",", 1)[0])
                if t > limit:
                    break
                out.write(line)
                previous = t
            if not math.isclose(previous, start, rel_tol=1e-9, abs_tol=step * 1e-3):
                raise SpiceError("原记录里没有续跑起点这一行，无法拼接")
        write_segments(csv.writer(out), columns, segments, previous, cycle_edges=cycle_edges)


def recorded_deck(context, table):
    """Rebuild the electrical run and any cycle recorder saved alongside its actual CSV."""
    from . import cycle_record, long_run, spice
    from .layout import Layout
    saved = context.get("cycle_recording")
    with long_run.streamed_output(saved is not None):
        deck = spice.make_deck(Layout.from_dict(table), context["profile"] or "ieee-single", context["base_dir"])
    if saved is not None:
        cycle_record.restore(deck, saved)
    return deck


class _Run:
    """The original run of a CSV, rebuilt and checked against the record's signature."""

    def __init__(self, csv_path: Path):
        from .long_run import load_checkpoints
        from .spice import SpiceError
        from .waveform_source import run_signature
        self.csv = csv_path
        self.context = _context(csv_path)
        self.source = _source(csv_path)
        try:
            self.deck = recorded_deck(self.context, self.context["table"])
        except (SpiceError, ValueError, OSError) as exc:
            raise RecheckError(f"无法按原仿真的电路表重建电路：{str(exc).splitlines()[0][:200]}") from None
        if self.source.get("signature") != run_signature(self.deck):
            raise RecheckError("原仿真的电路或它引用的文件在仿真之后改过，无法从原状态接着补跑；请重新仿真")
        if self.deck.dv_dt_limits or self.deck.sps_timing:
            raise RecheckError("这个电路含晶闸管 dv/dt 检查或 SPS 时序，状态不在电路里，不能从中途接着跑；"
                               "请用 simulate_candidate(step_check=true) 整段复核")
        deck = self.deck
        from .long_run import ran_with
        self.tr, self.ts = transient_of(deck)
        # halve the step the original run went through with, not its table's (long_run.ran_max_step)
        self.tr = ran_with(self.tr, self.context.get("ran_max_step"))
        stem = csv_path.name[:-len(".csv")]
        self.checkpoints = load_checkpoints(csv_path.with_name(stem + ".checkpoints.json"))

    def plan(self, region) -> tuple[dict | None, list, list[float]]:
        """The checkpoint to restart from (None: t = 0), the parts of the rerun and the refined range."""
        from .long_run import LimitError, tail_plan
        a, b = float(region[0]), float(region[1])
        stop = self.deck.stop
        if not (math.isfinite(a) and math.isfinite(b)) or b <= a:
            raise RecheckError("复核窗口须给出递增的起止秒数")
        a, b = max(0.0, a), min(stop, b)
        if b <= a:
            raise RecheckError(f"复核窗口不在原仿真的时间范围 0～{stop:g} s 内")
        latest = a - LEAD_WINDOWS * (b - a)
        usable = [c for c in self.checkpoints if c["t"] <= latest + stop * 1e-12]
        for checkpoint in [*reversed(usable), None]:
            try:
                parts, refined = tail_plan(self.tr, self.ts, checkpoint["t"] if checkpoint else 0.0, [a, b])
                return checkpoint, parts, refined
            except LimitError as exc:
                error = str(exc)
        raise RecheckError(error)

    def seconds(self, parts) -> float | None:
        """A rough time for the rerun, from the time the original run took."""
        elapsed = self.context.get("elapsed_s")
        if not elapsed:
            return None
        if self.ts:
            # a sampled controller's script dominates: time goes with the number of samples
            return elapsed * sum(p.stop - p.start for p in parts) / self.deck.stop * 1.5
        original = sum((p.stop - p.start) / p.max_step for p in self.deck.parts) or self.deck.stop / self.deck.max_step
        return elapsed * sum((p.stop - p.start) / p.max_step for p in parts) / original


def _covers(refined, region) -> bool:
    eps = 1e-9 * max(abs(refined[1]), abs(region[1]), 1e-12)
    return refined[0] - eps <= region[0] and region[1] <= refined[1] + eps


def find(csv_path: str | Path, region, lead: float | None = None) -> dict | None:
    """A half-step record of this run, already made, whose refined range covers ``region``.

    ``lead``: an instant before ``region`` from which the rerun must have been running (its
    restart is not later), without the record being refined there.  A whole-cycle reading
    searches its zero crossings a quarter cycle before the window; that stretch needs the
    halved integration step, and the halved record only inside the window itself."""
    csv_path = Path(csv_path)
    sha = _source(csv_path).get("sha256")
    best = None
    for record_path in sorted((csv_path.parent / FOLDER).glob("*/" + RECORD)):
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
            refined = [float(record["refined_s"][0]), float(record["refined_s"][1])]
            path = record_path.with_name(record["csv"])
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            continue
        if lead is not None and float(record.get("restart_s", math.inf)) > lead + 1e-9 * max(abs(lead), 1e-12):
            continue
        if sha and record.get("base_sha256") == sha and path.is_file() and _covers(refined, region):
            if best is None or record["restart_s"] < best["restart_s"]:
                best = {**record, "path": str(path)}
    return best


def estimate(csv_path: str | Path, region) -> dict:
    """Where a local recheck of ``region`` would restart and roughly how long it takes."""
    run = _Run(Path(csv_path))
    checkpoint, parts, refined = run.plan(region)
    return {"restart_s": checkpoint["t"] if checkpoint else 0.0, "refined_s": refined, "parts": len(parts),
            "seconds": run.seconds(parts)}


def run(csv_path: str | Path, region, *, engine: str | None = None, budget_s: float | None = None,
        should_stop=None, deadline: float | None = None, since: float | None = None) -> dict:
    """Make the local half-step record of ``region`` (or return the one already made).

    ``budget_s``: longest total wait, in place of the table's ``timeout_s``; a rerun in several parts that runs out of
    it keeps the finished parts, and the same call made again continues from them.  Either counts from
    ``since`` (time.monotonic: when the call this rerun is made for began), else from here: checking the record and
    rebuilding the circuit are part of it.  ``deadline`` (spice.ends_after): when the total wait of the
    request this rerun belongs to ends; the earlier of the two holds.
    """
    since = time.monotonic() if since is None else since
    from . import long_run
    from .spice import ContinuationRefused, ends_after, executable, first_end
    ends = first_end(deadline, ends_after(budget_s, since))
    csv_path = Path(csv_path)
    done = find(csv_path, region)
    if done:
        return done
    original = _Run(csv_path)
    checkpoint, parts, refined = original.plan(region)
    engine = engine or executable()
    if not engine:
        raise RecheckError("未找到 ngspice，请在 API 与仿真设置中指定程序")
    sha = original.source.get("sha256")
    if not sha or _sha(csv_path) != sha:
        raise RecheckError("CSV 与它的运行记录（.source.json）不符，无法确认是同一次仿真")
    start = checkpoint["t"] if checkpoint else 0.0
    folder = csv_path.parent / FOLDER
    name = f"w{refined[0]:.9g}-{refined[1]:.9g}".replace("+", "")
    stage = folder / (name + ".tmp")
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    deck = original.deck
    if not budget_s:
        ends = first_end(ends, ends_after(deck.limits.get("timeout_s"), since))
    began = time.monotonic()
    try:
        (stage / "circuit.cir").write_text(deck.text, encoding="ascii")
        resume = {"state": checkpoint["state"], "previous_s": checkpoint["previous_s"]} if checkpoint else None
        try:
            segments = long_run.run(deck, engine, stage, None, should_stop, parts=parts, resume=resume,
                                    cache=folder / (name + ".progress"), budget_s=budget_s or None, loosen=True,
                                    deadline=ends)
        except ContinuationRefused as exc:
            raise RecheckError(f"{exc}；请用 simulate_candidate(step_check=true) 整段复核") from None
        splice(csv_path, stage / csv_path.name, start, parts[0].step, deck.columns, segments,
               cycle_edges=bool(deck.cycle_edges))
        tr = original.tr
        record = {"version": 1, "kind": "local_half_step", "csv": csv_path.name, "base_sha256": sha,
                  "signature": original.source["signature"], "restart_s": start, "refined_s": refined,
                  "max_step_s": [tr["max_step"], tr["max_step"] / 2],
                  "record_step_s": [parts[-1].step * 2, parts[-1].step], "parts": len(parts),
                  "elapsed_s": round(time.monotonic() - began, 3), "notes": list(dict.fromkeys(deck.notes))}
        (stage / RECORD).write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        for child in list(stage.iterdir()):
            if child.is_dir():
                shutil.rmtree(child)       # the parts' raw data; their netlists are rebuilt from the record
        final = folder / name
        if final.exists():
            shutil.rmtree(final)
        stage.rename(final)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    shutil.rmtree(folder / (name + ".progress"), ignore_errors=True)
    return {**record, "path": str(final / csv_path.name)}
