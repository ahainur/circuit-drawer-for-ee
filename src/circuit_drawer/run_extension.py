"""Continue a finished run past its end, from the run's own saved state: a longer record of the same circuit.

A reading needs the converter steady before its window (README 第四节 1b).  A record that ends before
three neighbouring windows agree is too short, not wrong; on the bench the converter keeps running and
the examiner reads later.  Repeating the whole run with a later stop costs as much again as the run took
(the 2013 A trial run: 1.64 s of a sampled-controller converter, never repeated, handed in as "steady
state not shown").  This continues the run instead:

1. The run's saved states (long_run checkpoints: every capacitor voltage, inductor current, node voltage
   and controller variable at a number of instants) give the last instant before the record's end; a
   short run that kept none restarts at 0.
2. The same circuit table with only ``transient.stop`` moved later (the run limits grow in proportion)
   runs from that instant to the new stop with the run's own step settings.
3. The result is a run of its own in a new ``run-<id>`` folder: the original rows up to the restart
   instant, then the continuation; next to it the circuit table, the run signature of that table, the
   saved states (the original ones before the restart instant and the continuation's own) and
   ``extended.json`` (which record it continues, from where, to where).  measure_waveform, check_steady,
   recheck_half_step, export_waveform_figure and a further continuation work on it as on any run.
"""
from __future__ import annotations

from copy import deepcopy
import json
import math
from pathlib import Path
import shutil
import time
from uuid import uuid4

RECORD = "extended.json"
MAX_FACTOR = 4.0          # a continuation at most quadruples the run; a longer one is a new simulation
ROWS_HEADROOM = 0.95      # a moved fine record window stays this far inside the row limit


class ExtendError(ValueError):
    pass


def _seconds(value, label: str) -> float:
    from .spice import SpiceError, number
    try:
        return number(value, label)
    except SpiceError as exc:
        raise ExtendError(str(exc)) from None


def _grown(table: dict, old: float, stop: float, ts: float | None) -> dict:
    """The table with the later stop and run limits that let the longer run through."""
    from . import long_run
    from .digital_spice import MAX_SAMPLES
    table = deepcopy(table)
    tr = table["simulation"]["transient"]
    tr["stop"] = f"{stop:.12g}"
    ratio = stop / old
    fine = _seconds(tr["fine_start"], "transient.fine_start") if tr.get("fine_start") else 0.0
    steps = (fine or stop) / _seconds(tr.get("max_step", tr["step"]), "transient.max_step")
    if fine:
        steps += (stop - fine) / _seconds(tr.get("fine_max_step", tr.get("max_step", tr["step"])),
                                          "transient.fine_max_step")
    if fine:
        fine_step = _seconds(tr["fine_step"], "transient.fine_step")
        if (stop - fine) / fine_step > long_run.MAX_ROWS * ROWS_HEADROOM:
            # the fine record window keeps its length limit: it moves later with the stop.  Before it the
            # run continues with its coarse settings, as the original run did before its fine window.
            grid = long_run._grid(_seconds(tr["step"], "transient.step"), ts)
            later = stop - long_run.MAX_ROWS * ROWS_HEADROOM * fine_step
            fine = max(fine, math.ceil(later / grid) * grid)
            tr["fine_start"] = f"{fine:.12g}"
            steps = fine / _seconds(tr.get("max_step", tr["step"]), "transient.max_step") + (stop - fine) / _seconds(
                tr.get("fine_max_step", tr.get("max_step", tr["step"])), "transient.fine_max_step")
    if tr.get("max_steps"):
        tr["max_steps"] = min(long_run.CEILINGS["max_steps"], math.ceil(float(tr["max_steps"]) * ratio))
    elif steps > long_run.SEGMENT_STEPS:
        tr["max_steps"] = min(long_run.CEILINGS["max_steps"], math.ceil(steps * 1.01))
    if ts:
        samples = math.ceil(stop / ts * 1.01) + 1
        have = float(tr.get("max_control_samples") or long_run.DEFAULTS["max_control_samples"])
        if samples > have and samples > MAX_SAMPLES:
            tr["max_control_samples"] = min(long_run.CEILINGS["max_control_samples"], max(samples, math.ceil(have * ratio)))
    return table


def _state_list(checkpoint: dict) -> dict:
    return {"t": checkpoint["t"], "previous_s": checkpoint["previous_s"],
            "state": [[kind, ref, value] for (kind, ref), value in checkpoint["state"].items()]}


def plan(csv_path: Path, stop: float, most: float | None = None) -> dict:
    """What a continuation of ``csv_path`` to ``stop`` would run: restart instant, parts, rough seconds."""
    return _Plan(csv_path, stop, most).summary()


class _Plan:
    def __init__(self, csv_path: Path, stop: float, most: float | None = None):
        from . import long_run
        from .digital_spice import MAX_SAMPLES
        from .half_step_local import RecheckError, _Run, transient_of
        from .layout import Layout
        from .spice import SpiceError, make_deck
        self.csv = Path(csv_path)
        try:
            self.original = _Run(self.csv)
        except RecheckError as exc:
            raise ExtendError(str(exc).replace("补跑", "续跑")) from None
        old = self.original.deck.stop
        if not isinstance(stop, (int, float)) or isinstance(stop, bool) or not math.isfinite(stop) \
                or stop <= old * (1 + 1e-9):
            raise ExtendError(f"新的终止时刻须晚于原记录的 {old:.9g} s")
        most = max(old * MAX_FACTOR, most or 0.0)
        if stop > most * (1 + 1e-9):
            raise ExtendError(f"续跑最多到 {most:.9g} s（原记录的 {MAX_FACTOR:g} 倍）；更长的过程请重新仿真"
                              "（长过程可用平均模型跑全程）")
        self.old, self.stop = old, float(stop)
        ctx = self.original.context
        self.profile, self.base_dir = ctx["profile"] or "ieee-single", ctx["base_dir"]
        self.table = _grown(ctx["table"], old, self.stop, self.original.ts)
        try:
            self.deck = make_deck(Layout.from_dict(self.table), self.profile, self.base_dir)
        except (SpiceError, ValueError, OSError) as exc:
            raise ExtendError(f"按延长后的电路表重建电路失败：{str(exc).splitlines()[0][:300]}") from None
        tr, ts = transient_of(self.deck)
        usable = [c for c in self.original.checkpoints if c["t"] <= old * (1 + 1e-12)]
        self.checkpoint = usable[-1] if usable else None
        self.start = self.checkpoint["t"] if self.checkpoint else 0.0
        fine = tr.get("fine_start", 0)
        base = [(0.0, fine or tr["stop"], tr["step"], tr["max_step"])]
        if fine:
            base.append((fine, tr["stop"], tr["fine_step"], tr["fine_max_step"]))
        try:
            # Recover the original terminal state using its original sampling and integration.
            # A checkpoint in the old fine window may sit halfway between two new coarse samples.
            lead, self.join = long_run.lead_plan(self.original.tr, ts, self.start, old)
            if fine > self.join and not long_run._on_grid(fine - self.join, long_run._grid(tr["step"], ts)):
                base[0] = (self.join, fine, tr["fine_step"], tr["fine_max_step"])
            ranges = [(max(lo, self.join), hi, step, h) for lo, hi, step, h in base
                      if hi - max(lo, self.join) > step * 1e-6]
            parts = long_run._split(ranges, ts, bool(ts) and (self.stop - self.start) / ts > MAX_SAMPLES + 1,
                                    rows=long_run.MAX_ROWS)
            self.parts = lead + long_run.with_checkpoints(parts, self.stop, ts)
        except long_run.LimitError as exc:
            raise ExtendError(str(exc)) from None

    def seconds(self) -> float | None:
        elapsed = self.original.context.get("elapsed_s")
        if not elapsed:
            return None
        return elapsed * (self.stop - self.start) / self.old * 1.2

    def summary(self) -> dict:
        return {"from_stop_s": self.old, "stop_s": self.stop, "restart_s": self.start, "parts": len(self.parts),
                "estimated_s": None if self.seconds() is None else round(self.seconds())}


def extend(csv_path: str | Path, stop: float, output_dir: str | Path, *, engine: str | None = None,
           budget_s: float | None = None, should_stop=None, most: float | None = None,
           deadline: float | None = None, since: float | None = None) -> dict:
    """Continue the run of ``csv_path`` to ``stop`` seconds; the new record and where it came from.

    ``most``: the latest stop allowed when it is later than MAX_FACTOR times the record (a steady test
    whose three windows are long against a short first run).  ``budget_s``: longest total wait, in place of the
    table's ``timeout_s``, either counted from ``since`` (time.monotonic: when the call this is made for began), else
    from here; ``deadline`` (spice.ends_after): when the wait of the request it belongs to ends.  The earlier holds."""
    since = time.monotonic() if since is None else since
    from . import long_run
    from .half_step_local import _sha, save_context, splice
    from .spice import ContinuationRefused, ends_after, executable, first_end
    from .waveform_source import write_run_sources
    ends = first_end(deadline, ends_after(budget_s, since))
    p = _Plan(Path(csv_path), stop, most)
    if not budget_s:
        ends = first_end(ends, ends_after(p.deck.limits.get("timeout_s"), since))
    sha = p.original.source.get("sha256")
    if not sha or _sha(p.csv) != sha:
        raise ExtendError("CSV 与它的运行记录（.source.json）不符，无法确认是同一次仿真")
    engine = engine or executable()
    if not engine:
        raise ExtendError("未找到 ngspice，请在 API 与仿真设置中指定程序")
    output_dir = Path(output_dir)
    name = "run-" + uuid4().hex
    stage = output_dir / (name + ".tmp")
    stage.mkdir(parents=True)
    cache = p.csv.parent / f"extend-{p.stop:.9g}.progress"
    began = time.monotonic()
    try:
        resume = {"state": p.checkpoint["state"], "previous_s": p.checkpoint["previous_s"]} if p.checkpoint else None
        try:
            segments = long_run.run(p.deck, engine, stage, None, should_stop, parts=p.parts, resume=resume,
                                    cache=cache, budget_s=budget_s or None, loosen=True, deadline=ends)
        except ContinuationRefused as exc:
            raise ExtendError(f"{exc}；这个电路只能重新仿真到更晚的终止时刻") from None
        record_csv = stage / "circuit.csv"
        tail = [segment for segment in segments if segment[1] >= p.join]
        splice(p.csv, record_csv, p.join, tail[0][2], p.deck.columns, tail)
        own = long_run.load_checkpoints(stage / "checkpoints.json")
        kept = [c for c in p.original.checkpoints if c["t"] <= p.start * (1 + 1e-12)]
        (stage / "circuit.checkpoints.json").write_text(
            json.dumps({"version": 1, "checkpoints": [_state_list(c) for c in kept + own]}), encoding="utf-8")
        (stage / "checkpoints.json").unlink(missing_ok=True)
        (stage / "circuit.cir").write_text(p.deck.text, encoding="ascii")
        write_run_sources(p.deck, {"csv": record_csv})
        elapsed = round(time.monotonic() - began, 3)
        # the time a run of the whole extended length would take, for later estimates (half-step rechecks)
        whole = (p.original.context.get("elapsed_s") or 0) * p.start / p.old + elapsed
        save_context(record_csv, p.table, p.profile, p.base_dir, round(whole, 3))
        record = {"version": 1, "kind": "extended_run", "csv": "circuit.csv",
                  "from": {"csv": str(p.csv), "sha256": sha, "stop_s": p.old},
                  "restart_s": p.start, "stop_s": p.stop, "parts": len(p.parts), "elapsed_s": elapsed,
                  "notes": list(dict.fromkeys(p.deck.notes))}
        (stage / RECORD).write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        for child in list(stage.iterdir()):
            if child.is_dir():
                shutil.rmtree(child)       # the parts' raw data
        final = output_dir / name
        stage.rename(final)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    shutil.rmtree(cache, ignore_errors=True)
    return {**record, "path": str(final / "circuit.csv")}


def extended_from(csv_path: Path) -> dict | None:
    """The continuation record of a run made by extend(), else None."""
    try:
        record = json.loads(Path(csv_path).with_name(RECORD).read_text(encoding="utf-8"))
        return record if record.get("kind") == "extended_run" and record.get("csv") == Path(csv_path).name else None
    except (OSError, ValueError, AttributeError):
        return None


def bench_drift(csv_path: Path, table: dict | None, windows: list) -> dict | None:
    """Input power, output power and storage voltage in each of the steady test's windows.

    The steady test judges the item's own channels; an efficiency or a power reading also needs the
    power flowing in and out and the energy stored to have stopped moving (review of the 2013 A
    trial run).  Read from the bench's declared channels (bench.probes); None without them."""
    from .spec_run import SpecRunError, Wave
    from .waveform_readout import port_power
    probes = ((table or {}).get("bench") or {}).get("probes") or {}
    pairs = {"input_power_w": ("input_voltage", "input_current"), "output_power_w": ("output_voltage", "output_current")}
    wanted = {k: (probes.get(v), probes.get(i)) for k, (v, i) in pairs.items()
              if isinstance(probes.get(v), str) and isinstance(probes.get(i), str)}
    storage = probes.get("storage_voltage") if isinstance(probes.get("storage_voltage"), str) else None
    if not wanted and not storage or not windows:
        return None
    names = [s for pair in wanted.values() for s in pair] + ([storage] if storage else [])
    try:
        wave = Wave(Path(csv_path), {}, signals=names)
        cols = {s: wave.column(s) for s in names}
    except (SpecRunError, ValueError, OSError):
        return None
    out = {}
    for key, (v, i) in wanted.items():
        out[key] = [port_power(wave.t, cols[v], cols[i], w)[0] for w in windows]
    if storage:
        out["storage_voltage_v"] = []
        for a, b in windows:
            pts = [y for x, y in zip(wave.t, cols[storage]) if a <= x <= b]
            out["storage_voltage_v"].append(sum(pts) / len(pts) if pts else None)
    spread = {}
    for key, values in out.items():
        good = [x for x in values if isinstance(x, (int, float))]
        if len(good) == len(values) and good:
            scale = max(abs(x) for x in good) or 1.0
            spread[key] = (max(good) - min(good)) / scale
    return {"windows_s": [list(w) for w in windows], "readings": out, "relative_spread": spread,
            "note": "三个判稳窗口里输入功率、输出功率和储能电压的变化（相对最大值）：只作说明，不参与判稳；"
                    "效率或功率读数要它们也不再变"}
