"""Averaged model against the switching model of the same design, on the same state (frozen rule 4.3a).

A long process (a supercapacitor charging for 35 s, a 100 s peak-shaving cycle)
is judged on the averaged model; the frozen acceptance rules then require the
deviation delta between the averaged and the switching model of the same design,
measured on the same operating point and the same initial state, added to the
reading on its unfavourable side.  Repeating 35 s at a switching model's step
takes hours; the bench equivalent is to keep the converter running and swap the
averaged legs for the real switches at one instant.

So the comparison is local:

1. The switching circuit is the averaged run's own circuit table with every
   averaged bridge leg (closed_loop output model "average") set back to
   "switching".  Nothing else changes (component values, controller, sources,
   initial conditions), so rule 4.3a.i "the same design" holds by construction.
   Only the integration step changes: at most 1/100 of the fastest switching
   period of those legs (rule 4.2a), recorded at the step itself.
2. The switching run starts from the state the averaged run saved before the
   window (every capacitor voltage, inductor current, node voltage and
   controller variable; long_run.py) with a lead-in, and runs to the window end.
3. The same reading is taken on both records over the window; delta is the
   difference per channel.  It is added to the averaged reading on its
   unfavourable side (upper limit: reading + delta; lower limit: reading - delta).

What it does not show: a deviation the averaged model built up before the
restart instant (the switching run inherits that state).  The record says where
it restarted (``restart_s``).  A reading whose window starts at 0 is compared
from 0.
"""
from __future__ import annotations

import copy
import csv
import hashlib
import json
import math
import shutil
import time
from dataclasses import replace
from pathlib import Path

FOLDER = "model_compare"          # in the averaged run's folder: one sub-folder per switching segment
RECORD = "compare.json"
STEP_PER_PERIOD = 100             # rule 4.2a: the maximum step is at most 1/100 of the switching period
MIN_LEAD_S = 20e-3                # rule 4.1b's shortest window: the lead-in before the compared window
CALIBRATION_STEPS = 4000          # a short trial run that gives the switching model's pace
LARGEST_RECORD_ROWS = 20_000_000  # beyond this the switching CSV is too large to read back in one go
SETTLE_PERIODS = 100              # switching periods given to a state that started from zero at the restart before
                                  # a window is read: a snubber or an output capacitance settles within a few
                                  # periods of its RC, the rest is margin


class CompareError(ValueError):
    """The comparison cannot be made for this record; the message says why and what to do instead."""


def _sha(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def read_segment_record(path: Path) -> dict:
    """Read a cached segment's manifest, refusing damaged or incomplete metadata.

    Both copying a batch's windows and looking one up in place use this check.  A bad
    cache entry must not abort a new run or lend its identity to another file.
    """
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise CompareError("开关短窗运行记录无法读取，不能复用") from None
    if not isinstance(record, dict):
        raise CompareError("开关短窗运行记录不是对象，不能复用")
    name = record.get("csv")
    if (not isinstance(name, str) or not name or name in (".", "..")
            or any(c in name for c in ("/", "\\", ":", "\0"))):
        raise CompareError("开关短窗运行记录的 CSV 文件名无效，不能复用")
    for key in ("base_sha256", "signature", "sha256"):
        if not isinstance(record.get(key), str) or not record[key]:
            raise CompareError("开关短窗运行记录缺少模型或波形身份信息，不能复用")
    if type(record.get("ngspice")) is not int or record["ngspice"] <= 0:
        raise CompareError("开关短窗运行记录缺少求解器版本，不能复用")
    window = record.get("covered_s")
    numbers = [record.get(key) for key in ("restart_s", "max_step_s", "record_step_s")]
    try:
        finite = (isinstance(window, list) and len(window) == 2
                  and all(type(v) in (int, float) and math.isfinite(v) for v in [*window, *numbers]))
    except OverflowError:
        finite = False
    if not finite:
        raise CompareError("开关短窗运行记录的时刻或步长无效，不能复用")
    lo, hi = window
    restart, step, record_step = numbers
    if (not 0 <= lo < hi or restart < 0 or restart > lo + 1e-12 * max(1.0, abs(lo))
            or step <= 0 or record_step <= 0):
        raise CompareError("开关短窗运行记录的时刻或步长无效，不能复用")
    kept = record.get("kept_averaged", [])
    if not isinstance(kept, list) or not all(isinstance(bid, str) for bid in kept):
        raise CompareError("开关短窗运行记录的平均桥臂清单无效，不能复用")
    return record


def line_legs(table: dict, base_dir=None) -> list[str]:
    """Averaged outputs that stay averaged in the design's switching model too.

    The generated PFC + inverter controller (control_loops.py, "pfc_inverter3") drives the totem-pole's
    line-frequency leg from a sign block: it commutates once per half line cycle, and a PWM leg cannot
    hold a duty of 0 or 1, so both models of that design keep the leg ("slow") averaged."""
    loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
    control = loop.get("control")
    if isinstance(control, str):
        try:
            control = json.loads((Path(base_dir or ".") / control).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            control = None
    if isinstance(control, dict) and control.get("name") == "pfc_inverter3":
        return [b for b in (loop.get("outputs") or {}) if b == "slow"]
    return []


def switching_table(table: dict, keep=()) -> tuple[dict, list[str], list[float]]:
    """The same table with every averaged leg switching (except ``keep``); the outputs changed and their frequencies."""
    from .closed_loop import output_model
    from .spice import SpiceError, number
    out = copy.deepcopy(table)
    loop = out.get("closed_loop") if isinstance(out.get("closed_loop"), dict) else {}
    outputs = loop.get("outputs") if isinstance(loop.get("outputs"), dict) else {}
    if unknown := set(keep) - set(outputs):
        raise CompareError(f"keep_averaged 里的 {sorted(unknown)} 不是 closed_loop 的输出")
    flipped = [bid for bid, cfg in outputs.items()
               if isinstance(cfg, dict) and output_model(cfg) == "average" and bid not in keep]
    if not flipped:
        raise CompareError("这份记录的电路里没有平均模型的桥臂（closed_loop 输出 model 为 average），"
                           "它本身就是开关级记录，不需要和开关级对照 δ")
    components = (out.get("simulation") or {}).get("components") or {}
    freqs = []
    for bid in flipped:
        outputs[bid]["model"] = "switching"
        for sw in outputs[bid].get("switches", []) + outputs[bid].get("complement", []):
            f = (components.get(sw) or {}).get("frequency")
            if f is not None:
                try:
                    freqs.append(number(f, f"{sw}.frequency"))
                except SpiceError:
                    pass
    return out, flipped, freqs


def _grid_step(step: float, ts: float | None) -> float:
    """``step`` made a whole fraction of the controller's sample period (so part boundaries meet samples)."""
    if not ts:
        return step
    if step >= ts:
        return ts * math.floor(step / ts + 1e-9)
    return ts / math.ceil(ts / step - 1e-9)


def _snap_up(x: float, origin: float, unit: float) -> float:
    n = math.ceil((x - origin) / unit - 1e-6)
    return origin + n * unit


class _Base:
    """The averaged run of a CSV, its saved states and the switching circuit made from it.

    ``table``: the circuit as the caller has it now, in place of the one saved with the run.  Its averaged
    netlist must be the run's; the switching circuit is made from it.  A switch's Ron, say, can change the
    switching circuit and leave the averaged netlist as it was (review of PR #424: efficiency points reused
    the averaged run of the circuit before the change and switched its saved table, at the old 4 mOhm)."""

    def __init__(self, csv_path: Path, keep_averaged=None, table: dict | None = None):
        from . import half_step_local
        from .long_run import load_checkpoints
        from .spice import SpiceError
        from .waveform_source import run_signature
        self.csv = csv_path
        try:
            self.context = half_step_local._context(csv_path)
        except half_step_local.RecheckError as exc:
            if not csv_path.is_file():
                from .run_budget import trimmed_note
                if trimmed_note(csv_path):
                    raise CompareError(str(exc)) from None
            raise CompareError("这份 CSV 旁边没有本工具留下的仿真现场（recheck-context.json）：它不是 simulate_candidate "
                               "直接生成的记录，无法从它保存的状态换成开关级接着跑。请用 simulate_candidate 重新仿真平均模型") from None
        self.source = half_step_local._source(csv_path)
        self.profile = self.context["profile"] or "ieee-single"
        self.base_dir = self.context["base_dir"]
        given = self.context["table"] if table is None else table
        try:
            averaged = half_step_local.recorded_deck(self.context, given)
        except (SpiceError, ValueError, OSError) as exc:
            raise CompareError(f"无法按{'原仿真' if table is None else '给定'}的电路表重建电路："
                               f"{str(exc).splitlines()[0][:200]}") from None
        if self.source.get("signature") != run_signature(averaged):
            raise CompareError("平均模型的电路或它引用的文件在仿真之后改过，无法从原状态接着比；请重新仿真平均模型"
                               if table is None else "给定电路的平均模型网表和这次平均运行的不同，不能从它保存的状态接着跑")
        self.averaged = averaged
        self.kept = list(keep_averaged) if keep_averaged is not None else line_legs(given, self.base_dir)
        self.table, self.flipped, freqs = switching_table(given, self.kept)
        self.ts = averaged.digital_loop.plan.ts if averaged.digital_loop else None
        if not freqs:
            raise CompareError("找不到平均桥臂开关的开关频率（simulation.components 里各开关的 frequency），"
                               "无法按开关周期的 1/100 定开关级的积分步长；请传 max_step_s")
        self.fs = max(freqs)
        stem = csv_path.name[:-len(".csv")]
        self.checkpoints = load_checkpoints(csv_path.with_name(stem + ".checkpoints.json"))

    def steps(self, max_step: float | None, record_step: float | None) -> tuple[float, float]:
        h = max_step or 1.0 / (STEP_PER_PERIOD * self.fs)
        h = min(h, self.averaged.max_step or h)
        if not (math.isfinite(h) and h > 0):
            raise CompareError("max_step_s 须为正数")
        rec = _grid_step(record_step or h, self.ts)
        return h, rec

    def restart(self, a: float, lead: float) -> dict | None:
        latest = a - lead
        usable = [c for c in self.checkpoints if c["t"] <= latest + 1e-12 * max(1.0, abs(latest))]
        return usable[-1] if usable else None

    def deck(self, stop: float, step: float, max_step: float, capture=None):
        """The switching circuit run up to ``stop`` at the switching step.

        A circuit's own limits count steps, rows and controller samples from 0 to ``stop``; this run
        starts late and plans its own parts (``_parts``: at most 100 000 steps, a million rows and the
        usual controller samples each), so it is built without those whole-span limits.  ``capture``:
        stress_table.DeviceTrace.capture, for a segment that also records its devices."""
        # every switching run of this circuit, its half-step twin included, sizes its self-holding
        # states (closed_loop.logic_tau) for the circuit's own switching step, never for a halved one
        logic = max(max_step, self.steps(None, None)[0])
        return switching_deck(self.table, self.profile, self.base_dir, self.averaged.stop, stop, step, max_step, capture,
                              logic_step=logic)


def switching_deck(table, profile, base_dir, full_stop, stop, step, max_step, capture=None, logic_step=None):
    """Compile the same native switching gate equations for a short rerun or a preflight.

    ``logic_step``: the step the self-holding states are sized for (closed_loop.logic_step), when it
    differs from ``max_step``."""
    from .layout import Layout
    from .long_run import caller_plans
    from .spice import SpiceError, make_deck, stretch_of
    table = copy.deepcopy(table)
    tr = table.setdefault("simulation", {}).setdefault("transient", {})
    for key in ("fine_start", "fine_step", "fine_max_step", "timeout_s", "max_steps", "max_control_samples"):
        tr.pop(key, None)
    tr.update(stop=f"{stop:.15g}", step=f"{step:.15g}", max_step=f"{max_step:.15g}")
    tr.pop("logic_step", None)
    if logic_step and logic_step != max_step:
        tr["logic_step"] = f"{logic_step:.15g}"
    try:
        with caller_plans(), stretch_of(full_stop):
            return make_deck(Layout.from_dict(table), profile, base_dir, capture=capture)
    except (SpiceError, ValueError, OSError) as exc:
        raise CompareError(f"把平均桥臂换成开关后电路建不起来：{str(exc).splitlines()[0][:300]}") from None


def _state_for(deck, state: dict) -> tuple[dict, list[str]]:
    """The averaged run's saved state, named as the switching circuit needs it."""
    from .continuation import elements
    caps, inds, nodes = elements(deck.text)
    nodes_saved = {ref: v for (kind, ref), v in state.items() if kind == "N"}

    def v(node):
        return 0.0 if node == "0" else nodes_saved.get(node)

    out, notes = {}, []
    for name, a, b in caps:
        if ("C", name) in state:
            out[("C", name)] = state[("C", name)]
        elif v(a) is not None and v(b) is not None:
            out[("C", name)] = v(a) - v(b)
        else:
            out[("C", name)] = 0.0
            notes.append(name)
    for name in inds:
        if ("L", name) in state:
            out[("L", name)] = state[("L", name)]
        else:
            out[("L", name)] = 0.0
            notes.append(name)
    for node in nodes:
        if node in nodes_saved:
            out[("N", node)] = nodes_saved[node]
    extra = []
    if deck.digital_loop is not None:
        from .digital_spice import state_names
        extra = state_names(deck.text.splitlines())
        lost = [n for n in extra if ("D", n) not in state]
        if lost:
            raise CompareError(f"平均模型保存的状态里缺开关级控制器的变量 {lost[:4]}：两边控制器不是同一个，不能对照")
        out.update({("D", n): state[("D", n)] for n in extra})
    from .long_run import held_sources
    for src in held_sources(deck.text):
        line = next((l for l in deck.text.splitlines() if l.split() and l.split()[0] == src), None)
        if line and ("N", line.split()[1]) not in out:
            raise CompareError(f"平均模型保存的状态里缺控制器输出节点 {line.split()[1]}，不能从这里接着跑")
    out[("T", "time")] = state.get(("T", "time"), 0.0)
    return out, notes


def plan(csv_path: str | Path, window, *, lead_s: float | None = None, max_step_s: float | None = None,
         record_step_s: float | None = None, keep_averaged=None, table: dict | None = None) -> dict:
    """Where the switching segment would start, its steps, rows and the averaged leg(s) it switches.
    ``table``: the circuit to switch, in place of the one saved with the averaged run (_Base)."""
    base = _Base(Path(csv_path), keep_averaged, table)
    a, b = float(window[0]), float(window[1])
    if not (math.isfinite(a) and math.isfinite(b)) or b <= a or a < 0:
        raise CompareError("对照窗口须给出递增的起止秒数")
    if b > base.averaged.stop * (1 + 1e-12):
        raise CompareError(f"对照窗口超出平均模型的仿真时长 0～{base.averaged.stop:g} s")
    h, rec = base.steps(max_step_s, record_step_s)
    lead = MIN_LEAD_S if lead_s is None else lead_s
    lead = max(lead, b - a) if lead_s is None else lead
    checkpoint = base.restart(a, lead)
    start = checkpoint["t"] if checkpoint else 0.0
    stop = _snap_up(b, start, rec)
    rows = (stop - start) / rec
    return {"base": base, "checkpoint": checkpoint, "restart_s": start, "stop_s": stop, "max_step_s": h,
            "record_step_s": rec, "steps": round((stop - start) / h), "rows": round(rows),
            "flipped": base.flipped, "kept_averaged": base.kept, "switching_hz": base.fs}


def _parts(info: dict):
    from .digital_spice import MAX_SAMPLES
    from .long_run import MAX_ROWS, RECHECK_PART_STEPS, _split
    ts = info["base"].ts
    start, stop = info["restart_s"], info["stop_s"]
    return _split([(start, stop, info["record_step_s"], info["max_step_s"])], ts,
                  bool(ts) and (stop - start) / ts > MAX_SAMPLES + 1, rows=MAX_ROWS, steps=RECHECK_PART_STEPS)


def _capture_window(parts, start: float, ts) -> list:
    """The plan with its last part over [``start``, stop] alone, ``start`` put on the record grid.

    A device capture is kept by the last part of a run in parts only, so it records the window and not
    the whole lead-in: on the 12-05 supercap a point's 20 ms lead-in at 1/100 of the period wrote 700 MB
    of device vectors, the 100-cycle window 1.25 ms of it."""
    from .long_run import GRID_TOL, LimitError, Part, _grid
    first, last = parts[0], parts[-1]
    try:
        grid = _grid(last.step, ts)
    except LimitError:
        return [Part(first.start, last.stop, last.step, last.max_step)]
    edge = first.start + math.floor((start - first.start) / grid + GRID_TOL) * grid
    if edge - first.start <= 4 * grid or last.stop - edge <= 4 * grid:
        return [Part(first.start, last.stop, last.step, last.max_step)]
    head = [p if p.stop <= edge else replace(p, stop=edge) for p in parts if p.start < edge - grid * GRID_TOL]
    return [*head, Part(edge, last.stop, last.step, last.max_step)]


def _name(info: dict, window, signature: str) -> str:
    """A short folder name for one segment: what it covers is in its compare.json.

    Windows limits a path to 260 characters and ngspice cannot write past it; a readable name
    (window, step, restart, kept legs) put a test's part file at exactly 260 on the CI runner.
    ``signature`` (the switching netlist as run, device capture included) is part of it: the same window of
    the same averaged run switched at another Ron, or captured another way, is another segment, and must not
    overwrite one a published report points to (12-06 review of #424)."""
    from .run_records import state_digest
    key = json.dumps([float(window[0]), info["stop_s"], info["max_step_s"], info.get("record_step_s"),
                      state_digest(info.get("checkpoint")),
                      info["restart_s"], sorted(info["kept_averaged"] or []), signature])
    return "s" + hashlib.sha256(key.encode()).hexdigest()[:10]


def start_by_of(window, lead_s) -> float | None:
    """The latest restart a segment may have when ``lead_s`` was asked for (None: no such limit)."""
    return None if lead_s is None else float(window[0]) - float(lead_s)


def find(csv_path: str | Path, window, max_step_s: float | None = None, keep_averaged=None,
         record_step_s: float | None = None, start_by: float | None = None,
         engine: str | None = None, table: dict | None = None) -> dict | None:
    """A switching segment of this averaged run already made, whose record covers ``window``.

    It must be at least as fine as asked in both the integration step and the record interval: a
    half-step recheck halves both, and a segment with the step halved but the old record interval
    is not one (review of #322).  What is not given is what a run with these arguments would use.
    ``start_by``: the switching model must already have been running at that time (an event's
    lead-in, or the restart of the segment a half-step twin rechecks); a segment that restarted later
    is not one, however well it covers the window (review of #328, round 4).  Its switching
    netlist and record bytes must still match: changing a switch's Ron can leave the averaged
    netlist unchanged while changing every switching segment made from it."""
    from .run_records import state_digest, runner
    from .spice import engine_build, engine_release, executable
    from .waveform_source import run_signature
    csv_path = Path(csv_path)
    folder = csv_path.parent / FOLDER
    if not folder.is_dir():
        return None
    engine = engine or executable()
    if not engine:
        return None
    release = engine_release(engine)
    try:
        base = _Base(csv_path, keep_averaged, table)
        max_step_s, record_step_s = base.steps(max_step_s, record_step_s)
        sha = base.source.get("sha256")
        if not sha or _sha(csv_path) != sha:
            return None
    except (CompareError, OSError, ValueError, KeyError, TypeError):
        return None
    # A longer/finer existing segment may start earlier than the one we would request now.
    # Check the current state at that segment's own restart instant.
    starts = {c["t"]: c for c in base.checkpoints}
    build = engine_build(engine)
    best = None
    a, b = float(window[0]), float(window[1])
    for record_path in sorted(folder.glob("*/" + RECORD)):
        try:
            record = read_segment_record(record_path)
            lo, hi = record["covered_s"]
            path = record_path.with_name(record["csv"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        eps = 1e-9 * max(abs(hi), 1e-12)
        if (record.get("base_sha256") != sha or not path.is_file() or lo > a + eps or hi < b - eps
                or record.get("ngspice") != release or not record.get("signature") or not record.get("sha256")
                or record["max_step_s"] > max_step_s * (1 + 1e-9)
                or record["record_step_s"] > record_step_s * (1 + 1e-9)
                or keep_averaged is not None and sorted(record.get("kept_averaged", [])) != sorted(keep_averaged)):
            continue
        checkpoint = starts.get(record["restart_s"])
        if ((checkpoint is None and record["restart_s"] != 0)
                or record.get("state_sha256") != state_digest(checkpoint)
                or record.get("runner") != runner() or record.get("build") != build):
            continue
        # the lead-in: without a stated one the switching run must have been running for at least
        # MIN_LEAD_S before the window, as a new run would (a short window once got away with less);
        # a stated one (start_by) is the limit itself
        if start_by is None:
            if a - record["restart_s"] < MIN_LEAD_S * 0.999 and record["restart_s"] > 0:
                continue
        elif record["restart_s"] > start_by + 1e-12 * max(1.0, abs(start_by)):
            continue
        try:
            # Use the saved segment's own bounds and steps: a longer or finer segment may
            # cover this request, but it must be a run of the current switching circuit.
            deck = base.deck(hi, record["record_step_s"], record["max_step_s"])
            if record["signature"] != run_signature(deck, engine) or record["sha256"] != _sha(path):
                continue
        except (CompareError, OSError, ValueError, KeyError, TypeError):
            continue
        # the earliest restart; among those the coarser step (its half-step twin is found by asking for less)
        if best is None or (record["restart_s"], -record["max_step_s"]) < (best["restart_s"], -best["max_step_s"]):
            best = {**record, "path": str(path)}
    return best


def estimate(csv_path: str | Path, window, *, lead_s=None, max_step_s=None, record_step_s=None, keep_averaged=None,
             engine: str | None = None, calibrate: bool = True) -> dict:
    """The plan of a switching segment and, from a short trial run, roughly how long it takes."""
    info = plan(csv_path, window, lead_s=lead_s, max_step_s=max_step_s, record_step_s=record_step_s,
                keep_averaged=keep_averaged)
    out = {k: v for k, v in info.items() if k not in ("base", "checkpoint")}
    out["seconds"] = None
    if calibrate:
        out["seconds"] = _calibrate(info, engine)
    return out


def _calibrate(info: dict, engine: str | None) -> float | None:
    """Seconds for the whole segment, from a run of a few thousand steps from the same restart state."""
    import tempfile
    from . import long_run
    from .long_run import Part
    from .spice import SpiceError, executable
    engine = engine or executable()
    if not engine:
        return None
    base, h, rec = info["base"], info["max_step_s"], info["record_step_s"]
    start = info["restart_s"]
    length = min(info["stop_s"] - start, CALIBRATION_STEPS * h)
    length = max(rec, math.floor(length / rec) * rec)
    if base.ts:
        length = max(base.ts, math.floor(length / base.ts) * base.ts)
    try:
        deck = base.deck(info["stop_s"], rec, h)
        state = None
        if info["checkpoint"]:
            state, _ = _state_for(deck, info["checkpoint"]["state"])
        with tempfile.TemporaryDirectory() as tmp:
            began = time.monotonic()
            resume = {"state": state, "previous_s": info["checkpoint"]["previous_s"]} if state else None
            long_run.run(replace(deck), engine, Path(tmp), 120, parts=[Part(start, start + length, rec, h)],
                         resume=resume)
            took = time.monotonic() - began
    except (SpiceError, CompareError, OSError, ValueError):
        return None
    return took * (info["stop_s"] - start) / length


def _captured_segment(target: Path, expected: dict, deck, parts) -> dict:
    """A device trace has no port-only or finer-step substitute. Require the exact plan and both files."""
    from . import run_budget, run_records
    root = target.parent.parent
    for name in (RECORD, "circuit.cir", "switching.csv", "device_states.dat"):
        if not run_budget._inside(target / name, root) or not (target / name).is_file():
            raise CompareError(f"缺少可信的开关短窗文件 {name}")
    record = read_segment_record(target / RECORD)
    if (not expected["build"] or not all(k in record for k in expected)
            or run_records.digest({k: record[k] for k in expected}) != run_records.digest(expected)):
        raise CompareError("开关短窗的电路、续跑状态、步长、窗口或求解器记录不符")
    if (target / "circuit.cir").read_text(encoding="ascii") != deck.text:
        raise CompareError("开关短窗的 circuit.cir 与当前网表不符")
    for name, key in (("switching.csv", "sha256"), ("device_states.dat", "device_states_sha256")):
        if record.get(key) != _sha(target / name):
            raise CompareError(f"开关短窗的 {name} 与记录不符")
    return {**record, "path": str(target / "switching.csv"), "deck": replace(deck, parts=list(parts)),
            "reused": True}


def run(csv_path: str | Path, window, *, lead_s=None, max_step_s=None, record_step_s=None, keep_averaged=None,
        engine: str | None = None, budget_s: float | None = None, should_stop=None, capture=None,
        table: dict | None = None, replay_only: bool = False, deadline: float | None = None,
        since: float | None = None) -> dict:
    """Make the switching segment covering ``window`` (or return the one already made).

    A given ``lead_s`` binds the reuse too: a segment made before restarted no later than
    window[0] - lead_s, or this runs a new one.  ``capture`` (stress_table.DeviceTrace.capture, a fresh
    trace): the segment also records every device's current, voltage and drive over its last part
    (device_states.dat, from ``capture_start_s``; efficiency points read their device losses there).  Such
    a segment is reused only for the identical device capture. ``replay_only`` refuses a miss before solving.
    ``table``: the circuit to switch as the caller has it now (_Base); a segment made from another is not reused.
    ``budget_s``: longest total wait, in place of the table's ``timeout_s``, either counted from ``since``
    (time.monotonic: when the call this is made for began), else from here, the preparation and a wait for another
    batch's run included; ``deadline`` (spice.ends_after): when the wait of the request this belongs to ends.  The
    earlier holds."""
    since = time.monotonic() if since is None else since
    from . import long_run, run_records
    from .spice import (ContinuationRefused, ends_after, engine_build, engine_release, executable, first_end, time_left,
                        write_segments)
    from .waveform_source import run_signature
    ends = first_end(deadline, ends_after(budget_s, since))
    csv_path = Path(csv_path)
    if replay_only and not capture:
        raise CompareError("仅复算需要器件探针记录")
    engine = engine or executable()
    start_by = start_by_of(window, lead_s)
    done = None if capture else find(csv_path, window, max_step_s, keep_averaged, record_step_s=record_step_s,
                                     start_by=start_by, engine=engine, table=table)
    if done:
        run_records.note("reused", f"window {float(window[0]):.9g}～{float(window[1]):.9g} s", done["path"],
                         saved_s=done.get("elapsed_s"))
        return done
    info = plan(csv_path, window, lead_s=lead_s, max_step_s=max_step_s, record_step_s=record_step_s,
                keep_averaged=keep_averaged, table=table)
    base = info["base"]
    if info["rows"] > LARGEST_RECORD_ROWS:
        raise CompareError(f"开关级对照段 {info['restart_s']:.9g}～{info['stop_s']:.9g} s 按记录间隔 "
                           f"{info['record_step_s']:.3g} s 要写 {info['rows']:,} 行，读不回来；"
                           "把对照窗口缩短，或加大 record_step_s（峰值类读数的记录间隔不能大于积分步长）")
    if not engine:
        raise CompareError("未找到 ngspice，请在 API 与仿真设置中指定程序")
    sha = base.source.get("sha256")
    if not sha or _sha(csv_path) != sha:
        raise CompareError("CSV 与它的运行记录（.source.json）不符，无法确认是同一次仿真")
    deck = base.deck(info["stop_s"], info["record_step_s"], info["max_step_s"], capture=capture)
    checkpoint = info["checkpoint"]
    notes = []
    resume = None
    zero_started = []
    if checkpoint:
        state, missing = _state_for(deck, checkpoint["state"])
        resume = {"state": state, "previous_s": checkpoint["previous_s"]}
        zero_started = missing
        if missing:
            notes.append("开关级电路里有平均模型没有的储能元件 " + "、".join(missing[:6])
                         + "，续跑起点按 0 起步；它们在超前段里自行建立")
    parts = _parts(info)
    if capture:
        parts = _capture_window(parts, float(window[0]), info["base"].ts)
    folder = csv_path.parent / FOLDER
    signature = run_signature(deck, engine)
    build = engine_build(engine)
    identity = run_records.digest({"deck": signature, "runner": run_records.runner(), "build": build})
    name = _name(info, window, identity) + ("d" if capture else "")
    # A cropped record only qualifies for this exact planned run. The short folder name alone
    # is not a signature. Compare the same fields we publish below, then verify all CSV bytes.
    expected = {"version": 1, "kind": "model_compare", "csv": "switching.csv", "base_csv": csv_path.name,
                "base_sha256": sha, "restart_s": info["restart_s"], "covered_s": [float(window[0]), info["stop_s"]],
                "lead_s": float(window[0]) - info["restart_s"], "max_step_s": info["max_step_s"],
                "record_step_s": info["record_step_s"], "switching_hz": info["switching_hz"],
                "switched_outputs": info["flipped"], "kept_averaged": info["kept_averaged"], "parts": len(parts),
                "ngspice": engine_release(engine), "signature": signature,
                "state_sha256": run_records.state_digest(checkpoint), "runner": run_records.runner(), "build": build}
    if capture:
        expected.update(captured=True, capture_start_s=parts[-1].start,
                        capture_plan=run_records.digest([[p.start, p.stop, p.step, p.max_step] for p in parts]))
        from . import run_budget
        for directory in (folder, folder / name, folder / (name + ".tmp"), folder / (name + ".progress")):
            if (directory.exists() or directory.is_symlink()) and not run_budget._inside(directory, csv_path.parent):
                raise CompareError(f"开关短窗路径无效，不能读写 {directory.name}")
        try:
            done = _captured_segment(folder / name, expected, deck, parts)
        except (ValueError, OSError, RecursionError) as exc:
            if replay_only:
                raise CompareError(f"仅复算，未启动仿真。{exc}") from None
        else:
            run_records.note("reused", f"window {float(window[0]):.9g}～{float(window[1]):.9g} s",
                             done["path"], saved_s=done.get("elapsed_s"))
            return done
    else:
        from . import window_cache
        done = window_cache.restore(folder / name, expected, deck.text)
        if done:
            run_records.note("reused", f"window {float(window[0]):.9g}～{float(window[1]):.9g} s", done["path"],
                             saved_s=done.get("elapsed_s"))
            return done
    # the same segment of the same averaged record another batch of the workspace is making now (its own copy of
    # the record, in its own folder) is waited for and read, not made twice (run_records.Claims); the wait counts
    if not budget_s:
        # the table's own total holds without one, from the same instant
        ends = first_end(ends, ends_after(deck.limits.get("timeout_s"), since))
    held = None
    registry = None if capture else run_records.claims()
    if registry is not None:
        claim = hashlib.sha256(json.dumps([sha, name]).encode()).hexdigest()
        while held is None:
            held = registry.hold(claim, {"stage": str(folder / name)})
            if held is not None:
                break
            about = registry.wait(claim, should_stop=should_stop, timeout=time_left(ends, budget_s or None))
            made = Path(about["stage"]) if about.get("stage") else None
            if made is not None and made.is_dir() and made.resolve() != (folder / name).resolve():
                target = folder / name
                target.mkdir(parents=True, exist_ok=True)
                for item in made.iterdir():
                    if item.is_file() and not item.name.endswith(".svg"):
                        run_records._link(item, target / item.name)
            done = find(csv_path, window, max_step_s, keep_averaged, record_step_s=record_step_s,
                        start_by=start_by, engine=engine, table=table)
            if done:
                run_records.note("reused", f"window {float(window[0]):.9g}～{float(window[1]):.9g} s", done["path"],
                                 saved_s=done.get("elapsed_s"), waited=True)
                return done
    stage = folder / (name + ".tmp")
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    began = time.monotonic()
    try:
        (stage / "circuit.cir").write_text(deck.text, encoding="ascii")
        try:
            segments = long_run.run(deck, engine, stage, None, should_stop, parts=parts, resume=resume,
                                    cache=folder / (name + ".progress"), budget_s=budget_s or None, loosen=True,
                                    deadline=ends)
        except ContinuationRefused as exc:
            raise CompareError(f"开关级电路不能从保存的状态接着跑：{exc}") from None
        target = stage / "switching.csv"
        with target.open("w", encoding="utf-8", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(deck.columns)
            write_segments(writer, deck.columns, segments)
        record = {**expected, "sha256": _sha(target),
                  "elapsed_s": round(time.monotonic() - began, 3), "zero_started": zero_started,
                  "notes": list(dict.fromkeys([*notes, *deck.notes])),
                  **({"device_states_sha256": _sha(stage / "device_states.dat")} if capture else {})}
        (stage / RECORD).write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        for child in list(stage.iterdir()):
            if child.is_dir():
                shutil.rmtree(child)
        final = folder / name
        if final.exists():
            shutil.rmtree(final)
        stage.rename(final)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if held is not None:
            held.release()
    shutil.rmtree(folder / (name + ".progress"), ignore_errors=True)
    run_records.note("ran", f"window {float(window[0]):.9g}～{float(window[1]):.9g} s", final,
                     seconds=record["elapsed_s"])
    # the netlist as run: the plan this segment ran in (where its device capture starts), not the deck's own
    return {**record, "path": str(final / "switching.csv"), **({"deck": replace(deck, parts=list(parts))} if capture else {})}


def restart_check(segment: dict) -> dict | None:
    """What a reading on a switching segment owes to where the segment started.

    A segment that starts from a state saved by the averaged run is not a converter that has been
    switching all along: whatever only the switching circuit has (a snubber capacitor, a switch's
    output capacitance) starts from zero, and the first switching periods after the restart show
    that, not the design.  Says how many periods the segment ran before the window, which states
    started from zero, and whether the lead was too short ("settled" False).  A long enough lead is
    not a proof: SETTLE_PERIODS is a rule of thumb for the states of a switching edge (a snubber of a
    few hundred picofarads); a slow state (an output filter, a loop) is not shown to be back on its
    path by it, and the text says so.  Advice to the designer, never part of a verdict.  None for a
    segment run from t = 0."""
    if not segment.get("restart_s"):
        return None
    lead, fs = segment.get("lead_s"), segment.get("switching_hz")
    periods = lead * fs if isinstance(lead, (int, float)) and isinstance(fs, (int, float)) else None
    zero = list(segment.get("zero_started") or [])
    settled = periods is None or periods >= SETTLE_PERIODS
    text = (f"这一段开关级仿真不是从头跑的：它从平均模型在 {segment['restart_s']:.9g} s 保存的状态接着跑"
            + (f"，到读数窗口之前跑了 {lead * 1e3:.4g} ms（{periods:.0f} 个开关周期）" if periods is not None else "") + "。")
    if zero:
        text += ("只有开关级电路才有的储能元件 " + "、".join(zero[:6]) + (" 等" if len(zero) > 6 else "")
                 + " 在接续点从 0 起步。")
    if not settled:
        text += (f"接续后的头 {SETTLE_PERIODS} 个开关周期不是电路的真实状态，窗口里的尖峰和越界读数不可信："
                 f"把 lead_s 加大到至少 {SETTLE_PERIODS / fs:.3g} s 重跑，或者从 0 时刻连续跑开关级。")
    else:
        text += (f"预跑超过 {SETTLE_PERIODS} 个开关周期，只说明吸收电容这类开关沿上的快状态过了起步段，"
                 "不说明输出滤波、环路这些慢状态已经回到接续前的轨迹。"
                 "窗口里的窄尖峰在据此改电路之前先核对一遍：把 lead_s 加大一倍重跑，尖峰还在、幅度不变，才算电路本身的。")
    return {"restart_s": segment["restart_s"], "lead_s": lead, "lead_periods": periods, "zero_started": zero,
            "settled": settled, "text": text}


def delta(averaged: dict, switching: dict, statistic: str) -> dict:
    """Per-channel delta between two readings of the same window and the averaged reading with delta added.

    ``averaged`` / ``switching``: waveform_readout.measure results without limits applied the same way.
    For min / max / abs_peak / ripple and window statistics delta is |switching - averaged| of the value;
    for ``samples`` (every point inside a band) the lowest and the highest point are compared separately.
    """
    out = {}
    for ch, a in averaged.get("channels", {}).items():
        s = switching.get("channels", {}).get(ch)
        if s is None or a.get("value") is None or s.get("value") is None:
            continue
        row = {"averaged": a["value"], "switching": s["value"], "delta": abs(s["value"] - a["value"])}
        if statistic == "samples":
            lo_a, hi_a = a["extremes"]
            lo_s, hi_s = s["extremes"]
            row.update(averaged_min=lo_a, averaged_max=hi_a, switching_min=lo_s, switching_max=hi_s,
                       delta_min=abs(lo_s - lo_a), delta_max=abs(hi_s - hi_a))
        out[ch] = row
    return out


def judge(rows: dict, statistic: str, minimum, maximum) -> dict:
    """The averaged reading with delta on its unfavourable side, against the limits, per channel."""
    worst, status = None, "pass"
    for ch, row in rows.items():
        if statistic == "samples":
            low = row["averaged_min"] - row["delta_min"]
            high = row["averaged_max"] + row["delta_max"]
        else:
            low = row["averaged"] - row["delta"]
            high = row["averaged"] + row["delta"]
        row["with_delta"] = [low, high]
        margin = min(low - minimum if minimum is not None else math.inf,
                     maximum - high if maximum is not None else math.inf)
        row["margin"] = margin
        if margin < -1e-12:
            status = "fail_or_open"
        if worst is None or margin < rows[worst]["margin"]:
            worst = ch
    return {"status": status, "worst_channel": worst}
