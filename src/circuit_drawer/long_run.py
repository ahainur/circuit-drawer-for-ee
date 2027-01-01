"""Long transients: configurable run limits, split into parts that continue from saved state.

A bench test of a slow process (a supercapacitor charging for tens of seconds,
a converter settling for seconds before its ripple is read) keeps the circuit
running; only the recorder changes.  One ngspice run cannot do that in one go:
it keeps every solver point in memory and a sampled controller's script slows
down as the run grows.  So a long run is split into parts.  Each part starts
from the previous part's final state (every capacitor voltage, inductor current,
node voltage and, for a sampled controller, every controller variable and held
output; see continuation.py) and the parts are joined on one time axis.

Three limits are set per circuit in ``simulation.transient`` (0 or absent keeps
the default):

1. ``timeout_s``: longest wait for the whole run, all parts together.  Default:
   each ngspice run waits as long as its caller allows (120 s, or 300 s with a
   sine source or a fine record window); there is no total limit.
2. ``max_steps``: integration steps allowed, (stop / max_step summed over the
   coarse part and the fine record window).  Default one million.  Above one
   million steps the run is split into parts of at most a million steps.
3. ``max_control_samples``: samples of a sampled (digital) controller.  Default
   20 000.  Above that the run is split into parts of 2000 samples.

The output grid stays the one the table sets (``step``, ``fine_step``); part
boundaries lie on it and, for a sampled controller, on its sample instants.

The state at every part boundary is kept as a checkpoint (``checkpoints.json``):

1. a later local half-step rerun (half_step_local.py) starts from the checkpoint
   before the reading window, that is from the run's own prehistory, instead of
   repeating the whole run at half the step;
2. with a progress folder (``cache``) a run stopped by its time budget keeps the
   finished parts, and the same run called again continues from the last one;
3. a part that ends in "timestep too small" is run again from its own start with
   a smaller maximum step (never a larger one), and the result says so.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path

from . import run_budget

SEGMENT_STEPS = 1_000_000
# A half-step rerun is cut into parts of this many steps.  A part is what a rerun keeps when its
# time budget runs out: the next call continues after the last finished part.  As one part per
# window (third trial run, 2026-11-27) a 0.2 s window of a switching model was lost seven times.
RECHECK_PART_STEPS = 100_000
PACE_PARTS = 3            # the remaining time is read from the pace of this many latest parts
LIMIT_FIELDS = ("timeout_s", "max_steps", "max_control_samples")
DEFAULTS = {"timeout_s": 0.0, "max_steps": 1_000_000, "max_control_samples": 20_000}
CEILINGS = {"timeout_s": 24 * 3600.0, "max_steps": 500_000_000, "max_control_samples": 10_000_000}
# output rows of one run (coarse and fine record each): the waveform reader's limit
MAX_ROWS = 1_000_000
GRID_TOL = 1e-6           # fraction of a grid interval accepted as "on the grid"
# a part that stops with "timestep too small" is repeated from its start with these fractions of its max_step;
# a smaller step changes no conclusion of the run, it only follows it more closely.  12-07 supercap charge case:
# the averaged model's first part stopped at the converter start on a 4 us step and ran through on 2.5 us
RETRY_STEP_FACTORS = (0.9, 0.8, 0.5)
# A circuit whose table sets neither transient.reltol nor gear_reltol runs at spice.DEFAULT_RELTOL (1e-5), a hundred
# times tighter than ngspice's own.  Most circuits are read better for it, but some stop there at the first commutation
# whatever the step: the untouched half-bridge LLC template 15 us after the start, the full-bridge LLC example in its
# second part.  When every step above has stopped, the part is run again with these (relative tolerance, fraction of
# max_step), and once one gets through, the rest of the run starts at that tolerance.  Never tried before the steps:
# a run that gets through at the default keeps its deck and its readings.
# Survey (12-29, 80 drawings of the repository without a tolerance, last tenth of the run against 1e-5): 1e-4 keeps
# every peak-to-peak within 9 % (nearly all within 2 %); 1e-3 with ngspice's own truncation-error factor keeps the
# outputs' means within 0.1 % and reads the ripple of an LLC's input current up to 42 % too high, which FOLLOW_TRTOL
# cures where the circuit runs with it (run_deck falls back to ngspice's own where it does not).
LOOSER_TRIES = ((1e-4, 1.0), (1e-3, 1.0), (1e-3, 0.9), (1e-3, 0.8), (1e-3, 0.5))
FOLLOW_TRTOL = 0.03       # the factor of the closed-loop switching legs (control_loops.TRTOL)
# Keep a continuous retry bounded to a normal million-step run and its half-step check.
STARTUP_MAX_STEPS = 2 * SEGMENT_STEPS
PROGRESS_STALE_S = 120.0   # a progress folder whose owner has not written for this long may be taken over


class LimitError(ValueError):
    pass


# A cycle batch uses the bounded acceptance reader. An explicitly dense output grid is
# kept in full, in continued parts; interactive exports retain their existing one-grid limit.
STREAM_CYCLE_ROWS = ContextVar("stream_cycle_rows", default=False)


@contextmanager
def streamed_output(enabled):
    token = STREAM_CYCLE_ROWS.set(enabled)
    try:
        yield
    finally:
        STREAM_CYCLE_ROWS.reset(token)


# A caller such as model_compare plans the parts of a late switching window itself.
_CALLER_PLANS: ContextVar[bool] = ContextVar("circuit_drawer_caller_plans", default=False)


@contextmanager
def caller_plans():
    token = _CALLER_PLANS.set(True)
    try:
        yield
    finally:
        _CALLER_PLANS.reset(token)


@dataclass(frozen=True)
class Part:
    start: float
    stop: float
    step: float
    max_step: float


def limits(tr: dict) -> dict:
    """The three run limits of a transient section, with defaults; refuse values out of range."""
    out = {**DEFAULTS, "set": []}
    for key in LIMIT_FIELDS:
        value = tr.get(key, 0)
        if not value:
            continue
        out["set"].append(key)
        if not math.isfinite(value) or value < 0:
            raise LimitError(f"transient.{key} 须为正数；0 为默认")
        if value > CEILINGS[key]:
            raise LimitError(f"transient.{key} 最大 {CEILINGS[key]:g}")
        if key != "timeout_s":
            if abs(value - round(value)) > 1e-9:
                raise LimitError(f"transient.{key} 须为整数")
            value = int(round(value))
        out[key] = value
    return out


def _on_grid(value: float, unit: float) -> bool:
    return abs(value / unit - round(value / unit)) <= GRID_TOL


def _grid(step: float, ts: float | None) -> float:
    """The smallest output-grid interval that is also a whole number of controller samples."""
    if not ts:
        return step
    for m in range(1, 100_001):
        if _on_grid(m * step, ts):
            return m * step
    raise LimitError(f"输出采样间隔 step {step:g} s 与控制采样周期 {ts:g} s 不成整数比，"
                     "无法在控制采样时刻分段续跑；把 step 设为采样周期的整数倍或整数分之一")


def _ranges(tr: dict) -> list[tuple[float, float, float, float]]:
    """(start, stop, record step, max step) of the coarse range and, if there is one, the fine record window."""
    stop, fine = tr["stop"], tr.get("fine_start", 0)
    coarse = (0.0, fine or stop, tr["step"], tr["max_step"])
    return [coarse, (fine, stop, tr["fine_step"], tr["fine_max_step"])] if fine else [coarse]


def refusals(tr: dict, lim: dict, ts: float | None = None) -> list[str]:
    """Every limit the run is over, one text each: integration steps, output rows, controller samples."""
    from .digital_spice import MAX_SAMPLES, SEGMENT_SAMPLES
    if _CALLER_PLANS.get():
        return []
    ranges, found = _ranges(tr), []
    steps = sum((b - a) / h for a, b, _, h in ranges)
    samples = tr["stop"] / ts if ts else 0
    if "max_steps" not in lim.get("set", ()) and any((b - a) / h > SEGMENT_STEPS * (1 + 1e-9) for a, b, _, h in ranges):
        # the default: one million steps for the run and another million for a fine record window
        found.append(("前段或细步长记录段" if len(ranges) > 1 else "本次仿真") + "超过 100 万个积分步长；"
                     "确需长时间仿真时把 transient.max_steps 设大（如 2e7；超过 100 万步自动分段续跑，"
                     "每段从上一段末尾的全部状态接着跑），或增大 max_step；"
                     "长过程可用平均模型跑全程，开关模型只核工作点短窗；只要末段细步长时用 fine_start／fine_step／fine_max_step")
    if "max_steps" in lim.get("set", ()) and steps > lim["max_steps"] * (1 + 1e-9):
        found.append(f"本次仿真约 {steps:,.0f} 个积分步长，超过上限 {lim['max_steps']:,}；"
                     f"把 transient.max_steps 设大（最多 {CEILINGS['max_steps']:,.0f}；超过 100 万步时自动分段续跑，"
                     "每段从上一段末尾的全部状态接着跑），或增大 max_step；"
                     "长过程可用平均模型跑全程，开关模型只核工作点短窗；只要末段细步长时用 fine_start／fine_step／fine_max_step")
    for a, b, step, _ in ranges:
        if not STREAM_CYCLE_ROWS.get() and (b - a) / step > MAX_ROWS * (1 + 1e-9):
            found.append(f"{'细步长记录段' if a else '仿真'}输出 {(b - a) / step:,.0f} 行，超过 {MAX_ROWS:,} 行："
                         "长过程用平均模型跑全程，开关模型在慢变量两端、中点和切换点取短窗；"
                         "只需一段细节用 fine_start。step（fine_step）只是记录间隔，积分精度由 max_step 决定")
    if ts and samples > lim["max_control_samples"] + 1:
        found.append(f"数字闭环约 {samples:,.0f} 拍，超过上限 {lim['max_control_samples']:,}；"
                     f"把 transient.max_control_samples 设大（最多 {CEILINGS['max_control_samples']:,.0f}；"
                     f"超过 {MAX_SAMPLES:,} 拍时按每段 {SEGMENT_SAMPLES} 拍自动分段续跑，控制器状态逐段接上），"
                     "或降低 code.fs")
    return found


def plan(tr: dict, lim: dict, ts: float | None = None) -> list[Part]:
    """Parts covering 0..stop: the coarse range and the fine record window, each split as needed.

    ``ts`` is a sampled controller's period: then a part has at most SEGMENT_SAMPLES samples
    once the run has more than the one-run default, and every boundary is a sample instant.
    """
    from .digital_spice import MAX_SAMPLES
    ranges, by_samples = _ranges(tr), bool(ts) and tr["stop"] / ts > MAX_SAMPLES + 1
    over = refusals(tr, lim, ts)
    if over:
        raise LimitError(over[0])
    streamed = STREAM_CYCLE_ROWS.get() and not _CALLER_PLANS.get()
    return _split(ranges, ts, by_samples, rows=MAX_ROWS if streamed else None)


def needs(tr: dict) -> dict:
    """What the run of ``tr`` takes in one piece: integration steps (coarse range and fine window summed) and the
    rows of its longest record range."""
    ranges = _ranges(tr)
    return {"steps": sum((b - a) / h for a, b, _, h in ranges),
            "rows": max((b - a) / step for a, b, step, _ in ranges)}


def batch_parts(tr: dict, lim: dict, ts: float | None = None) -> tuple[int | None, str | None]:
    """How a batch case runs in one piece: (transient.max_steps to set, why it cannot run in one piece).

    (None, None): it runs as the table says.  The default million-step stop asks a caller who runs one
    simulation by hand to confirm a long one; a batch case is long because its condition is (a 1.2 s steady
    window of 2026-12-11's 三模块并联), so the batch sets the steps the case needs, up to half of CEILINGS (the
    half-step recheck doubles them), and the
    run is split into parts as for any long run.  The row limit and a max_steps the caller set are kept: past
    them (None, the refusal) the batch runs the case in two stages or refuses it (spec_run.prepare_case)."""
    try:
        plan(tr, lim, ts)
        return None, None
    except LimitError as exc:
        refused = str(exc)
    if "max_steps" in lim.get("set", ()):
        return None, refused
    steps = math.ceil(needs(tr)["steps"] * (1 + 1e-6))
    if steps > CEILINGS["max_steps"] // 2:
        # the half-step recheck doubles max_steps (step_check.halved): it must stay within the ceiling too
        # (review of #468: 3e8 steps set here became 6e8 at half step, over CEILINGS)
        return None, refused
    try:
        plan(tr, {**lim, "max_steps": steps, "set": [*lim.get("set", ()), "max_steps"]}, ts)
    except LimitError as exc:
        return None, str(exc)
    return steps, None


def _split(ranges: list[tuple], ts: float | None, split_samples: bool, rows: int | None = None,
           steps: int | None = None) -> list[Part]:
    """Each (start, stop, step, max_step) range as parts of at most ``steps`` steps (a million unless given),
    2000 samples and ``rows`` rows."""
    from .digital_spice import SEGMENT_SAMPLES
    parts = []
    for a, b, step, h in ranges:
        longest = (steps or SEGMENT_STEPS) * h
        if rows:
            longest = min(longest, rows * step)
        if split_samples:
            longest = min(longest, SEGMENT_SAMPLES * ts)
        if (b - a) <= longest * (1 + 1e-9):
            parts.append(Part(a, b, step, h))
            continue
        grid = _grid(step, ts)
        if ts and not _on_grid(a, ts):
            raise LimitError(f"细步长记录段起点 fine_start {a:g} s 不在控制采样时刻上，无法分段续跑")
        per = max(1, math.floor(longest / grid * (1 + 1e-9)))     # grid intervals per part
        n = math.ceil((b - a) / grid - GRID_TOL)
        edges = [a + k * grid for k in range(0, n, per)] + [b]
        if b - edges[-2] <= grid * GRID_TOL:
            edges.pop(-2)
        parts.extend(Part(x, y, step, h) for x, y in zip(edges, edges[1:]))
    return parts


def tail_plan(tr: dict, ts: float | None, start: float, window) -> tuple[list[Part], list[float]]:
    """Parts of a local half-step rerun and the range it records at the halved interval.

    The rerun goes from ``start`` (a checkpoint of the original run, or 0) to the end of the
    reading ``window`` with every maximum integration step halved.  The output interval is
    halved inside the window only: before it the original record stands, so the rerun adds
    as few rows as the reading needs.  Boundaries stay on the original output grid and, for
    a sampled controller (``ts``), on its sample instants.
    """
    from .digital_spice import MAX_SAMPLES
    stop = tr["stop"]
    fine = tr.get("fine_start", 0)
    base = [(0.0, fine or stop, tr["step"], tr["max_step"])]
    if fine:
        base.append((fine, stop, tr["fine_step"], tr["fine_max_step"]))

    def snap(x: float, up: bool) -> float:
        lo, hi, step, _ = next(r for r in reversed(base) if r[0] <= x or r is base[0])
        unit = _grid(step, ts)
        n = (x - lo) / unit
        n = math.ceil(n - GRID_TOL) if up else math.floor(n + GRID_TOL)
        return min(hi, max(lo, lo + n * unit))

    a, b = window
    if not 0 <= a < b <= stop * (1 + 1e-12) or not 0 <= start <= a + stop * 1e-12:
        raise LimitError("局部复核的窗口须在原仿真时间范围内，且不早于续跑起点")
    ws, we = max(start, snap(a, False)), snap(min(b, stop), True)
    if ts and not (_on_grid(start, ts) and _on_grid(ws, ts)):
        raise LimitError("局部复核的起点不在控制采样时刻上，无法接续")
    ranges = []
    for lo, hi, step, h in base:
        for x, y, record in ((max(lo, start), min(hi, ws), step), (max(lo, ws), min(hi, we), step / 2)):
            if y - x > step * GRID_TOL:
                ranges.append((x, y, record, h / 2))
    if not ranges:
        raise LimitError("局部复核的窗口为空")
    # each part is its own ngspice run: at most a million rows each, however long the window, and
    # short enough that a rerun stopped by its time budget has finished parts to continue from
    return _split(ranges, ts, bool(ts) and (we - start) / ts > MAX_SAMPLES + 1, rows=MAX_ROWS,
                  steps=RECHECK_PART_STEPS), [ws, we]


def lead_plan(tr: dict, ts: float | None, start: float, turn: float) -> tuple[list[Part], float]:
    """Parts that repeat ``start`` → ``turn`` exactly as the original run is planned, and ``turn`` on its grid.

    A half-step recheck of a window that finds no saved state before it makes the state itself:
    it runs from ``start`` (a saved state, or 0) to the turning instant with the original steps
    and only from there on with the halved ones (tail_plan).  ``turn`` is moved down to the
    output grid and, for a sampled controller (``ts``), to a sample instant."""
    from .digital_spice import MAX_SAMPLES
    stop = tr["stop"]
    fine = tr.get("fine_start", 0)
    base = [(0.0, fine or stop, tr["step"], tr["max_step"])]
    if fine:
        base.append((fine, stop, tr["fine_step"], tr["fine_max_step"]))
    if not 0 <= start <= turn <= stop * (1 + 1e-12):
        raise LimitError("局部复核的转折时刻须在续跑起点之后、原仿真时间范围之内")
    lo, hi, step, _ = next(r for r in reversed(base) if r[0] <= turn or r is base[0])
    unit = _grid(step, ts)
    turn = max(start, min(hi, lo + math.floor((turn - lo) / unit + GRID_TOL) * unit))
    if ts and not (_on_grid(start, ts) and _on_grid(turn, ts)):
        raise LimitError("局部复核的起点不在控制采样时刻上，无法接续")
    ranges = [(max(lo, start), min(hi, turn), step, h) for lo, hi, step, h in base
              if min(hi, turn) - max(lo, start) > step * GRID_TOL]
    return _split(ranges, ts, bool(ts) and (turn - start) / ts > MAX_SAMPLES + 1, rows=MAX_ROWS), turn


CHECKPOINT_MIN_STEPS = 50_000   # shorter runs are quick to repeat whole; they stay in one piece
CHECKPOINTS = 10                # evenly spaced extra boundaries of a longer run


def cut_before(parts: list[Part], t: float, ts: float | None) -> tuple[list[Part], float]:
    """The same plan with a boundary at the last output point (and sample instant) not after ``t``, and that instant.
    Where a boundary there would leave a stub of a few points, the part's own start is taken."""
    out, at = [], t
    for part in parts:
        if not part.start < t < part.stop:
            out.append(part)
            continue
        try:
            grid = _grid(part.step, ts)
        except LimitError:
            out.append(part)
            at = part.start
            continue
        at = part.start + math.floor((t - part.start) / grid + GRID_TOL) * grid
        if at - part.start <= 4 * grid or part.stop - at <= 4 * grid:
            out.append(part)
            at = part.start
        else:
            out += [Part(part.start, at, part.step, part.max_step), Part(at, part.stop, part.step, part.max_step)]
    return out, at


def with_checkpoints(parts: list[Part], stop: float, ts: float | None, marks=()) -> list[Part]:
    """The same plan with extra part boundaries: ten evenly spaced ones and the given ``marks``.

    A boundary costs one restart of ngspice from the full saved state; in exchange a later
    half-step rerun of a reading window starts at the boundary before the window instead of
    at t = 0.  Runs of fewer than 50 000 integration steps are left as they are.
    """
    if sum((p.stop - p.start) / p.max_step for p in parts) < CHECKPOINT_MIN_STEPS:
        return parts
    wanted = sorted({*(stop * k / CHECKPOINTS for k in range(1, CHECKPOINTS)), *(m for m in marks if 0 < m < stop)})
    out = []
    for part in parts:
        try:
            grid = _grid(part.step, ts)
        except LimitError:
            out.append(part)
            continue
        edges = [part.start]
        for mark in wanted:
            edge = part.start + math.floor((mark - part.start) / grid + GRID_TOL) * grid
            # keep both neighbours at least a few grid intervals (and one sample) long
            if edge - edges[-1] > 4 * grid and part.stop - edge > 4 * grid:
                edges.append(edge)
        edges.append(part.stop)
        out.extend(Part(a, b, part.step, part.max_step) for a, b in zip(edges, edges[1:]))
    return out


def describe(parts: list[Part]) -> str:
    return f"分 {len(parts)} 段续跑（每段从上一段末尾的全部状态接着跑）"


# ---- running the parts ------------------------------------------------------------
def _replace_block(lines: list[str], begin, end, new: list[str]) -> list[str]:
    i = next(k for k, line in enumerate(lines) if begin(line))
    j = next(k for k in range(i, len(lines)) if end(lines, k))
    return lines[:i] + new + lines[j + 1:]


def _digital_part(text: str, loop, length: float, *, resume: bool, initial: dict, first_point: float,
                  limit: int) -> str:
    """Rebuild the sampled controller's clock and script for one part of the run."""
    from .digital_spice import commands, sample_clock
    lines = text.splitlines()
    exact = any(line.startswith("Vcd_sample_tick ") for line in lines)
    if exact:
        lines = _replace_block(lines, lambda l: l.startswith("Vcd_sample_tick "),
                               lambda ls, k: k + 1 >= len(ls) or not ls[k + 1].startswith("+"),
                               sample_clock(loop, length, limit=limit, resume=resume))
    saved = sum(len(line.split()) - 1 for line in lines if line.lower().startswith(".save "))
    script = commands(loop, length, saved_vectors=saved, exact_knots=exact, limit=limit, resume=resume,
                      initial=initial, first_point=first_point)
    lines = _replace_block(lines, lambda l: l.strip() == "set numdgt=16",
                           lambda ls, k: ls[k].strip() == "echo CD_DIGITAL_COMPLETE", script)
    return "\n".join(lines) + "\n"


def held_sources(text: str) -> list[str]:
    """V sources a control script alters while it runs."""
    return sorted(set(re.findall(r"(?m)^\s*alter (V\S+) =", text)))


class _Progress:
    """Finished parts of one run kept in a folder, so the same run called again continues there."""

    def __init__(self, folder: Path, signature: str, parts: list[Part]):
        self.folder, self.signature = folder, signature
        self.plan = [[p.start, p.stop, p.step, p.max_step] for p in parts]
        self.token = f"{os.getpid()}-{time.time_ns()}"
        self.beat_at = 0.0
        self.done, self.checkpoints, self.elapsed, self.retried, self.loosened = 0, [], [], [], []
        record = self._read(folder / "progress.json")
        owner = self._read(folder / "owner.json")
        if owner and time.time() - owner.get("time", 0) < PROGRESS_STALE_S:
            from .spice import SpiceError
            raise SpiceError(f"同一个仿真正在另一次调用里运行（已跑完 {record.get('done', 0)} / {len(parts)} 段）；"
                             "等它结束或超时后再调用，会从它保存的进度接着跑")
        if record.get("signature") == signature and record.get("plan") == self.plan:
            self.done = record["done"]
            self.checkpoints, self.elapsed = record["checkpoints"], record["elapsed_s"]
            self.retried, self.loosened = record.get("retried", []), record.get("loosened", [])
        elif folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True, exist_ok=True)
        self.beat(force=True)

    @staticmethod
    def _read(path: Path) -> dict:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, name: str, value: dict) -> None:
        temporary = self.folder / (name + ".tmp")
        temporary.write_text(json.dumps(value), encoding="utf-8")
        os.replace(temporary, self.folder / name)

    def beat(self, force: bool = False) -> None:
        if force or time.monotonic() - self.beat_at > 10:
            self.beat_at = time.monotonic()
            self._write("owner.json", {"token": self.token, "time": time.time()})

    def save(self, done: int) -> None:
        self.done = done
        self._write("progress.json", {"signature": self.signature, "plan": self.plan, "done": done,
                                      "checkpoints": self.checkpoints, "elapsed_s": self.elapsed,
                                      "retried": self.retried, "loosened": self.loosened})

    def release(self) -> None:
        (self.folder / "owner.json").unlink(missing_ok=True)


def _remaining(parts: list[Part], elapsed: list[float], done: int) -> float | None:
    """Seconds the parts not yet run would take at the pace of the latest parts already run.

    The latest ones, not all of them: the pace changes along a run (a lead-in at the original
    step, then the halved one; other simulations sharing the machine), and what is left runs
    at the pace of now."""
    weight = [(p.stop - p.start) / p.max_step for p in parts]
    recent = slice(max(0, done - PACE_PARTS), done)
    if not done or not sum(weight[recent]):
        return None
    return sum(elapsed[recent]) / sum(weight[recent]) * sum(weight[done:])


def _duration(seconds: float) -> str:
    return f"{seconds / 3600:.1f} 小时" if seconds >= 5400 else f"{math.ceil(seconds / 60):d} 分钟"


RETRIED = re.compile(r"改用更小的最大步长 ([0-9.eE+-]+) s 重跑通过")


def ran_max_step(notes, parts_file: Path | None = None) -> float | None:
    """The smallest maximum step a part of a run went through with after "timestep too small" (from the
    run's notes, which a run record keeps): the step a half-step check has to halve.  the cross-review of
    #438: a run that went through only at 62.5 ns was rechecked at 125 / 2 = 62.5 ns, the same step, and
    its 2a read as converged."""
    if parts_file is not None and parts_file.is_file():
        records = json.loads(parts_file.read_text(encoding="utf-8"))
        if actual := [p["ran_max_step"] for p in records if p.get("ran_max_step")]:
            return min(actual)
    # Earlier records carry the successful retry only in their notes.
    steps = [float(found[1]) for note in notes or () if (found := RETRIED.search(note))]
    return min(steps) if steps else None


def ran_with(tr: dict, ran: float | None) -> dict:
    """``tr`` (transient numbers) with every maximum step no larger than what the run went through with (ran_max_step)."""
    if not ran:
        return tr
    tr = dict(tr)
    for key in ("max_step", "fine_max_step"):
        if tr.get(key):
            tr[key] = min(tr[key], ran)
    return tr


def stop_of(exc, part, max_step: float, reltol: float | None = None) -> dict:
    """One try of a part that stopped: its maximum step, where it stopped on the run's axis, what ngspice
    named there (run_deck's "停在哪里" line), whether it was the no-progress watch (spice.SpiceStalled), and the
    relative tolerance of a try that loosened the default (LOOSER_TRIES)."""
    from .spice import SpiceStalled
    text = str(exc)
    stalled = isinstance(exc, SpiceStalled)
    at = None
    if stalled:
        at = part.start + exc.at
    elif found := re.search(r"(?i)timestep too small;\s*time\s*=\s*([0-9.eE+-]+)", text):
        at = part.start + float(found[1])
    cause = re.search(r"(?m)^停在哪里：[^，。\n]*，ngspice 报 ([^。\n]+)", text)
    stop = {"max_step": max_step, "at": at, "stalled": stalled, "cause": cause[1].strip() if cause else None}
    return {**stop, "reltol": reltol} if reltol else stop


def tolerance_text(value: float) -> str:
    return f"1e{math.log10(value):.0f}" if math.isclose(math.log10(value) % 1, 0, abs_tol=1e-9) else f"{value:g}"


def _one_stop(stop: dict) -> str:
    text = (f"相对容差 {tolerance_text(stop['reltol'])}、" if stop.get("reltol") else "") + f"最大步长 {stop['max_step']:.6g} s"
    text += f" 停在 {stop['at']:.9g} s" if stop.get("at") is not None else ""
    if stop.get("stalled"):
        return text + "（不报错也不再前进）"
    return text + (f"（ngspice 报 {stop['cause']}）" if stop.get("cause") else "")


def tried_steps(k: int, part, stops: list) -> str:
    """What a part that kept stopping was run with, and where each try stopped on the run's axis (stop_of)."""
    tries = "；".join(_one_stop(stop) for stop in stops)
    stalls = sum(bool(stop.get("stalled")) for stop in stops)
    how = ("每次都报积分步长过小" if not stalls else "每次都不报错也不再前进" if stalls == len(stops)
           else "每次都停下（报积分步长过小，或不报错也不再前进）")
    loose = [stop["reltol"] for stop in stops if stop.get("reltol")]
    smaller = len(stops) - len(loose) - 1
    again = "，".join([f"从段起点按更小的最大步长重跑了 {smaller} 次"] * (smaller > 0 or not loose)
                     + [f"相对容差从默认的 1e-5 放宽到 {'、'.join(map(tolerance_text, dict.fromkeys(loose)))} 重跑了 {len(loose)} 次"]
                     * bool(loose))
    return (f"第 {k + 1} 段（{part.start:.9g}～{part.stop:.9g} s）{again}，"
            f"{how}（{tries}）。{'步长缩小、容差放宽' if loose else '步长缩小'}仍停下，多半是那一刻电路或控制的状态本身不对"
            "（锁存或保护误动作、母线或电容电压不在预期范围），或开关节点（桥臂中点）没有电容、换流是硬跳变；"
            "先看上面“停在哪里”和停下前的探头读数是否合理")


def startup_commutation(deck, error) -> bool:
    """An early ngspice failure on a PWM body diode or its circuit's current feedback."""
    if (not deck.first_pwm_cycles or deck.digital_loop or deck.fine or deck.sps_timing or deck.dv_dt_limits
            or deck.max_step <= 0 or deck.stop / deck.max_step > STARTUP_MAX_STEPS * (1 + 1e-9)
            or "wrdata device_states.dat" in deck.text
            or re.search(r"(?im)^\.options [^\n]*\bmethod\s*=", deck.text)):
        return False
    failure = re.search(r"(?im)^\s*doAnalyses:\s*TRAN:\s*timestep too small;\s*time\s*=\s*"
                        r"(\d+(?:\.\d*)?(?:e[+-]?\d+)?),[^\r\n]*?trouble with ([^\r\n]+)", str(error))
    if not failure:
        return False
    at, cause = float(failure[1]), failure[2].lower()
    diode = re.search(r"\bdbody_(\w+)\b", cause)
    if diode:
        window = deck.first_pwm_cycles.get(diode[1])
        return window is not None and window[0] <= at <= window[1]
    sense = re.fullmatch(r'node "(cd_\w+_sense)"', cause.strip())
    return bool(sense and any(start <= at <= end for start, end in deck.first_pwm_cycles.values())
                and re.search(rf"(?im)^Vfeedback_\w+ {sense[1]} ", deck.text))


def retry_startup(deck, engine, stage, first_dir, first_error, timeout, should_stop, *, deadline=None):
    """Restart from zero without checkpoint restarts or any change to the physical deck (``deadline``: spice.run_deck)."""
    from .spice import (STARTUP_NOTE, SpiceCancelled, SpiceError, SpiceTimeout, StartupRetryFailed, brief, keep_trtol_log,
                        relax_trtol, run_deck, tight_trtol)
    shutil.copyfile(first_dir / "simulation.log", stage / "simulation.startup.log")
    keep_trtol_log([first_dir], stage)
    retry = stage / "startup-gear"
    retry.mkdir(exist_ok=True)
    (retry / "waveforms.dat").unlink(missing_ok=True)  # a batch case can reuse its output folder
    # a tighter truncation-error factor already failed (spice.run_deck reran with ngspice's own)
    tight = tight_trtol(deck.text)
    text = relax_trtol(deck.text).replace("\n.tran ", "\n.options method=gear maxord=1 itl4=200\n.tran ", 1)
    text = text.replace("\nlinearize\n", "\nset numdgt=17\nlet cd_gear_end = time[length(time)-1]"
                        "\nprint cd_gear_end\nlinearize\n", 1)
    try:
        run_deck(replace(deck, text=text), engine, retry, timeout, should_stop=should_stop, deadline=deadline)
    except SpiceTimeout as exc:
        raise SpiceTimeout(f"首次启动：{brief(first_error)}\n改用一阶 Gear 从初态复跑，到时限还没跑完：{exc}") from None
    except SpiceCancelled:
        raise
    except SpiceError as exc:
        tried = f"（截断误差系数 trtol={tight:g} 和 ngspice 默认都试过）" if tight else ""
        raise StartupRetryFailed(f"首次启动{tried}：{brief(first_error)}\n一阶 Gear 从初态复跑失败：{exc}") from exc
    shutil.copyfile(retry / "simulation.log", stage / "simulation.log")
    deck.notes.append(STARTUP_NOTE + "，已从初态按原最大步长、原容差用一阶 Gear（itl4=200）"
                      "连续算到终点。本次复跑未生成中间检查点。"
                      + (f"截断误差系数 trtol={tight:g} 起步也失败，复跑按 ngspice 默认 trtol："
                         "开关纹波、THD 可能读高，读这些量时缩小 max_step 复核。" if tight else ""))
    return [(retry / "waveforms.dat", 0.0, deck.step, deck.stop, False)]


def loosened_text(text: str, reltol: float) -> str:
    """The deck with its default relative tolerance loosened to ``reltol``; at ngspice's own (1e-3) it follows the
    switching edges with FOLLOW_TRTOL, unless the table sets a truncation-error factor of its own."""
    from .spice import DEFAULT_OPTION, READ_RELTOL, tight_trtol, with_trtol
    text = text.replace(DEFAULT_OPTION, f".options reltol={reltol:.15g} ", 1)
    if reltol < READ_RELTOL or tight_trtol(text) is not None or "trtol=" in text:
        return text
    return with_trtol(text, FOLLOW_TRTOL)


def may_loosen(deck) -> bool:
    """Whether the run may go on at a looser tolerance after it stopped (LOOSER_TRIES): its table sets none, and it is
    not one of the special runs, whose controller or timing lives outside the circuit and is checked sample by sample
    (digital control, phase-shift timing, a thyristor's dv/dt)."""
    from .spice import DEFAULT_OPTION
    return (DEFAULT_OPTION in deck.text and deck.digital_loop is None and not deck.dv_dt_limits
            and not deck.sps_timing)


def loosened_note(parts: list[Part], loosened: list, stopped: dict) -> str:
    """What the result says of the parts that ran at a looser tolerance than the default.  ``stopped``: part number
    -> the tries that stopped before it, for the parts whose tries no other note tells."""
    from .spice import LOOSENED_NOTE, READ_RELTOL
    first, worst = loosened[0][0], max(value for _, value in loosened)
    # the parts where the tolerance changed: one after a loosened part starts at its tolerance (run)
    turns = [(k, value) for n, (k, value) in enumerate(loosened) if not n or value != loosened[n - 1][1]]
    told = []
    for k, value in turns:
        tries = "；".join(_one_stop(stop) for stop in stopped.get(k, ()))
        told.append((f"第 {k} 段（{parts[k - 1].start:.9g} s 起）" if len(parts) > 1 else "本次仿真")
                    + ("也跑不过去" if told else "跑不过去") + (f"（{tries}）" if tries else "")
                    + f"，已放宽到 {tolerance_text(value)} 重跑通过")
    value = tolerance_text(worst)
    text = (f"{LOOSENED_NOTE}表里没有填 transient.reltol，默认按 1e-5 算，" + "；".join(told)
            + (f"，从第 {first} 段起都按放宽后的容差算" if len(parts) > first and len(turns) == 1 else
               "，每次放宽都沿用到后面的段" if len(turns) > 1 else "") + "。")
    if worst < READ_RELTOL:
        return text + (f"对照过的电路里，按 {value} 和按 1e-5 算的读数基本一样；离限值很近的读数用更小的 max_step 复核。"
                       f"在 transient.reltol 填 {value}，下次就不用先试再放宽")
    return text + (f"为了跟住开关沿，按 {value} 算的段同时把截断误差系数收紧到 {FOLLOW_TRTOL:g}（表里填了 trtol 就用表里的）；"
                   "收不紧的段另有说明，那些段的开关纹波、峰值电流可能读高。离限值很近的读数用更小的 max_step 复核。"
                   f"在 transient 里填 reltol {value}、trtol {FOLLOW_TRTOL:g}，下次就不用先试再放宽")


@run_budget.solver_budget
def run(deck, engine: str, stage: Path, timeout: float | None, should_stop=None, *,
        parts: list[Part] | None = None, resume: dict | None = None, cache: Path | None = None,
        budget_s: float | None = None, auto_timeout: bool = False, loosen: bool | str = False, stopped_try=None,
        deadline: float | None = None) -> list[tuple]:
    """Run every part; return the waveform segments for spice._simulate to join.

    ``parts`` replaces the deck's own plan and ``resume`` ({"state", "previous_s"}: a checkpoint
    of an earlier run) is the state at its first part's start: a local half-step rerun.
    ``cache``: a folder that keeps the finished parts of this run; when the run is stopped by
    its time budget, the same run started again with the same folder continues from there.
    ``budget_s`` replaces the circuit's ``timeout_s`` as the total wait.  ``deadline`` (spice.ends_after): when the
    total wait of the request this run belongs to ends; the earlier of the two holds.
    ``loosen``: a part that stops at every step may go on at a looser tolerance when the table sets none
    (LOOSER_TRIES); "at once": without the smaller steps at the default tolerance first (a short run, which never had
    them).  ``stopped_try``: the error of the first part's first try, which the caller has already made.
    """
    from . import background
    from .continuation import ContinuationError, elements, phase_one, phase_two, read_state, span
    from .spice import ContinuationRefused, SpiceCancelled, SpiceError, SpiceStalled, SpiceTimeout, run_deck
    from .spice import RunBudgetError, StartupRetryFailed, first_end, keep_trtol_log, with_trtol
    full_run = parts is None and resume is None
    parts = deck.parts if parts is None else parts
    loop = deck.digital_loop
    looser = list(LOOSER_TRIES) if loosen and may_loosen(deck) else []
    if deck.dv_dt_limits or deck.sps_timing:
        raise SpiceError("分段续跑不支持晶闸管 dv/dt 检查和 SPS 时序：它们的状态不在电路里。"
                         "请缩短仿真时间，或去掉这两项")
    if len(parts) > 1 or resume is not None:
        try:
            elements(deck.text)
        except ContinuationError as exc:
            raise ContinuationRefused(f"本次仿真需要{describe(parts)}，但{exc}") from None
    budget = budget_s or deck.limits["timeout_s"] or None
    # a background job (background.py): nobody waits for this call, so the caller's longest wait
    # does not stop the run; the job's own limit does
    unattended = background.remaining()
    if unattended is not None:
        budget, deadline = unattended, None
    own = time.monotonic() + budget if budget else None
    # the request's end comes before this run's own: what was done before this run, or a shorter wait the caller gave.
    # The same wait counted from a moment earlier (the caller's few steps before this one) is still called this run's own
    shared = deadline is not None and (own is None or own - deadline > budget / 100)
    deadline = first_end(own, deadline)
    limit = deck.limits["max_control_samples"]
    held = held_sources(deck.text) if loop is not None else []
    extra = ()
    if loop is not None:
        from .digital_spice import state_names
        extra = tuple(state_names(deck.text.splitlines()))
    state, previous_s = (resume["state"], resume["previous_s"]) if resume else (None, None)
    progress = None
    if cache is not None and len(parts) > 1:
        from .cycle_record import recording_signature
        progress = _Progress(cache, recording_signature(deck, engine), parts)
    base = progress.folder if progress else stage
    checkpoints = progress.checkpoints if progress else []
    elapsed = progress.elapsed if progress else []
    retried = progress.retried if progress else []
    # [part number, relative tolerance] of the parts that ran at a looser one than the default
    loosened = progress.loosened if progress else []
    first = progress.done if progress else 0
    if first:
        state, previous_s = _state_of(checkpoints[first - 1]), checkpoints[first - 1]["previous_s"]

    launched = stopped_try is not None          # whether the solver was started at all, the caller's first try included

    def beat() -> bool:
        if progress:
            progress.beat()
        return bool(should_stop and should_stop())

    def out_of_time(k: int) -> SpiceTimeout:
        text = f"已跑完 {k} / {len(parts)} 段（仿真时间到 {parts[k].start:.9g} s），" + (
            f"后台运行超过上限 {background.limit():g} 秒" if unattended is not None
            else "总等待已到时限（" + (f"transient.timeout_s = {budget:g} 秒，或调用时给的更短的等待" if budget
                                       else "调用时给的等待") + "；开跑前的准备、等别的任务和此前停下的运行都算在内）" if shared
            else f"总等待超过 transient.timeout_s = {budget:g} 秒")
        # what to set for a longer wait
        limit_name = (" timeout_s 或调用时给的等待" if budget else "调用时给的等待") if shared else " timeout_s "
        left = _remaining(parts, elapsed, k)
        if stops:
            # more time is not the first thing this part needs
            text += (f"；第 {k + 1} 段在这之前已经停下 {len(stops)} 次（{'；'.join(_one_stop(stop) for stop in stops)}），"
                     "先看停在哪里，再决定要不要加时间")
        if progress and k > first:
            text += "；进度已保存，用同样的电路和参数再调用一次，会从这里接着跑，不用从头再来"
        elif stops:
            pass
        elif not launched:
            # the wait went on what came before: nothing to say about how long a part takes
            text += f"；这一次还没有启动求解器，请把{limit_name}加大后再调用" + ("（之前已保存的进度仍在）" if k else "")
        elif progress and len(parts) > 1:
            # nothing new to keep: the budget is shorter than one part
            text += f"；这次调用连一段都没跑完，{limit_name}比单段用时还短，请把它加大后再调用" \
                    + ("（之前已保存的进度仍在）" if k else "")
        if left is not None:
            text += f"；按最近几段的速度，剩下的约需 {_duration(left)}"
            if not progress:
                text += f"（一次跑完需把{limit_name}设到约 {math.ceil((sum(elapsed[:k]) + left) * 1.2 / 60) * 60:d} 秒）"
            else:
                text += f"（下一次把{limit_name}设到约 {math.ceil(left * 1.3 / 60) * 60:d} 秒可以跑完）"
        elif not progress and not stops and launched:
            text += "；请把它设大，或缩短仿真时间"
        return SpiceTimeout(text)

    def text_of(k: int, part: Part, max_step: float, reltol: float | None = None) -> tuple[str, list]:
        length = span(part.start, part.stop, part.step)
        if state is None:
            text = deck.text
            text = re.sub(r"(?m)^\.tran \S+ \S+ (\S+) \S+",
                          lambda m: f".tran {part.step:.15g} {length:.15g} {m[1]} {max_step:.15g}", text, count=1)
        else:
            hold = {}
            if loop is not None:
                ticks = round(previous_s * loop.plan.fs)
                hold = {name: (-ticks if name.endswith("_changed") else 0.0) for name in held}
            text = phase_two(deck.text, part.start, state, part.step, max_step, part.stop, hold=hold)
        if deck.read_trtol and part.stop > deck.read_from + GRID_TOL * part.step:
            # transient.trtol follows the switching edges where the run is read: from the first event on, in the fine
            # record window, in the last part; the settling parts keep ngspice's own factor.  A plan of the caller's
            # own (a half-step rerun from a saved state) may have no boundary there: then the part before it is tight too
            text = with_trtol(text, deck.read_trtol)
        if reltol:
            text = loosened_text(text, reltol)
        names = []
        if k < len(parts) - 1:
            text, names = phase_one(text, length, extra)
        if loop is not None:
            # after phase_one: the state vectors it adds to .save change the stop numbering the script relies on
            initial = {name: value for (kind, name), value in (state or {}).items() if kind == "D"}
            text = _digital_part(text, loop, length, resume=state is not None, initial=initial,
                                 first_point=max_step, limit=limit)
        return text, names

    try:
        for k, part in enumerate(parts):
            if k < first:
                continue
            last = k == len(parts) - 1
            length = span(part.start, part.stop, part.step)
            where = base / f"part{k + 1}"
            if k > first and (full := run_budget.check_between_parts(k, len(parts), base)):
                raise RunBudgetError(full)
            started, stops, startup = time.monotonic(), [], None
            # (relative tolerance or None: the table's, fraction of max_step)
            tries = [(None, factor) for factor in (1.0, *(RETRY_STEP_FACTORS if loosen != "at once" else ()))]
            if looser and loosened:
                tries = [(tol, factor) for tol, factor in looser if tol >= loosened[-1][1]]
            else:
                tries += looser
            for attempt, (reltol, factor) in enumerate(tries):
                try:
                    text, names = text_of(k, part, part.max_step * factor, reltol)
                except ContinuationError as exc:
                    raise ContinuationRefused(f"第 {k + 1} 段无法接续：{exc}") from None
                if where.exists():
                    shutil.rmtree(where)
                where.mkdir(parents=True)
                wait = timeout
                if deadline is not None:
                    wait = deadline - time.monotonic()
                    if wait <= 0:
                        raise out_of_time(k)
                try:
                    if k == 0 and attempt == 0 and stopped_try is not None:
                        raise stopped_try
                    launched = True
                    run_deck(replace(deck, text=text, step=part.step, stop=length, fine=None), engine, where, wait,
                             should_stop=beat if progress or should_stop else None, start=part.start,
                             deadline=deadline)
                    break
                except SpiceTimeout as exc:
                    if deadline is not None:
                        raise out_of_time(k) from None
                    raise SpiceTimeout(f"第 {k + 1} / {len(parts)} 段（{part.start:g}～{part.stop:g} s）：{exc}；"
                                       "可在 transient.timeout_s 设整次仿真的最长等待秒数") from None
                except SpiceCancelled:
                    raise
                except SpiceError as exc:
                    if (full_run and k == 0 and attempt == 0 and stopped_try is None
                            and startup_commutation(deck, exc)):
                        # The default grants each part its own wait. Explicit budgets still apply.
                        retry_wait = timeout * len(parts) if auto_timeout and timeout else timeout
                        if deadline is not None:
                            retry_wait = deadline - time.monotonic()
                            if retry_wait <= 0:
                                raise out_of_time(k) from None
                        try:
                            segments = retry_startup(deck, engine, stage, where, exc, retry_wait,
                                                     beat if progress or should_stop else None, deadline=deadline)
                        except StartupRetryFailed as failed:
                            if not looser:
                                raise
                            startup = failed
                        else:
                            if progress:
                                # Only the failed first part is cached. Clear it while we still own the folder.
                                shutil.rmtree(where)
                            deck.progress_cache = None
                            return segments
                    if isinstance(exc, StartupRetryFailed):
                        startup = exc
                    elif not isinstance(exc, SpiceStalled) and not re.search(r"(?i)timestep too small", str(exc)):
                        raise
                    # a try that stopped, or that the no-progress watch stopped (spice.STALL_S): the next
                    # smaller maximum step, then the next looser tolerance, and every stop is said in the log,
                    # parts.json and the result.  A looser tolerance that stands still ends it: the watch costs
                    # STALL_S a try
                    stops.append(stop_of(exc, part, part.max_step * factor, reltol))
                    if attempt == len(tries) - 1 or (reltol and stops[-1]["stalled"]):
                        kind = StartupRetryFailed if startup else SpiceError
                        raise kind(str(startup or exc) + "\n" + tried_steps(k, part, stops)) from None
                    tol, factor = tries[attempt + 1]
                    retried.append({"part": k + 1, "start": part.start, "max_step": part.max_step * factor,
                                    **({"reltol": tol} if tol else {})})
            if reltol:
                loosened.append([k + 1, reltol])
            if mine := [item for item in retried if item["part"] == k + 1]:
                mine[-1]["passed"] = True       # the step that went through; the smaller tries before it did not
                # where each try stopped: kept in progress.json with it, so a run continued later still says so
                mine[-1]["stops"] = stops
            if not last:
                try:
                    state = read_state(where / "cd_state.txt", names)
                    if not math.isclose(state[("T", "time")], length, rel_tol=1e-9, abs_tol=part.step * 1e-6):
                        raise ContinuationError(f"第 {k + 1} 段停在 {state[('T', 'time')]:.12g} s，不是分段时刻")
                except ContinuationError as exc:
                    raise SpiceError(str(exc)) from None
                previous_s = length
                del checkpoints[k:]
                checkpoints.append({"t": part.stop, "previous_s": length,
                                    "state": [[kind, ref, value] for (kind, ref), value in state.items()]})
            del elapsed[k:]
            elapsed.append(round(time.monotonic() - started, 3))
            if progress:
                progress.save(k + 1)
            left = _remaining(parts, elapsed, k + 1)
            background.report("run", parts_done=k + 1, parts=len(parts), simulated_to_s=float(f"{part.stop:.9g}"),
                              simulated_stop_s=float(f"{parts[-1].stop:.9g}"),
                              about_left_s=None if left is None else round(left))
    finally:
        if progress:
            progress.release()
    # part number -> the smaller maximum step it went through with (a looser tolerance may have done it at the plan's)
    passed = {item["part"]: item["max_step"] for item in retried
              if item.get("passed") and item["max_step"] < parts[item["part"] - 1].max_step}
    # part number -> the tries that stopped before it went through
    stopped = {item["part"]: item["stops"] for item in retried if item.get("passed") and item.get("stops")}
    loose = dict(map(tuple, loosened))
    logs, segments = [], []
    for k, part in enumerate(parts):
        where = base / f"part{k + 1}"
        before = "".join(f"* 此前一次 {_one_stop(stop)}\n" for stop in stopped.get(k + 1, ()))
        tolerance = f"，相对容差放宽到 {tolerance_text(loose[k + 1])}" if k + 1 in loose else ""
        logs.append(f"* 第 {k + 1} 段（{part.start:.12g}～{part.stop:.12g} s，max_step {passed.get(k + 1, part.max_step):g} s{tolerance}）\n"
                    + before + (where / "simulation.log").read_text(encoding="utf-8"))
        segments.append((where / "waveforms.dat", part.start, part.step, part.stop, k > 0 or resume is not None))
    (stage / "simulation.log").write_text("\n".join(logs), encoding="utf-8")
    keep_trtol_log([base / f"part{k + 1}" for k in range(len(parts))], stage)
    last_dir = base / f"part{len(parts)}"
    if (last_dir / "device_states.dat").exists():
        # a device capture covers the last part, back on the original time axis
        with (last_dir / "device_states.dat").open(encoding="ascii") as src, \
                (stage / "device_states.dat").open("w", encoding="ascii") as dst:
            dst.write(next(src))
            for line in src:
                head, _, rest = line.strip().partition(" ")
                if head:
                    dst.write(f"{float(head) + parts[-1].start!r} {rest}\n")
    if loop is not None:
        _join_digital(stage, parts, base)
    for k in range(len(parts)):
        if base is not stage:
            # each part's netlist goes out with the result
            (stage / f"part{k + 1}").mkdir(exist_ok=True)
            shutil.copyfile(base / f"part{k + 1}" / "circuit.cir", stage / f"part{k + 1}" / "circuit.cir")
    records = []
    for k, (part, duration) in enumerate(zip(parts, elapsed), 1):
        row = {"start": part.start, "stop": part.stop, "step": part.step,
               "max_step": part.max_step, "elapsed_s": duration}
        if k in passed:
            row["ran_max_step"] = passed[k]
        if k in loose:
            row["ran_reltol"] = loose[k]
        if k in stopped:
            row["stops"] = stopped[k]
        records.append(row)
    (stage / "parts.json").write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    if checkpoints:
        save_checkpoints(stage, checkpoints)
    for item in retried:
        if item.get("passed") and item["part"] in passed:
            stops = stopped.get(item["part"], [])
            how = ("不报错也不再前进（看门狗停下）" if stops and all(stop.get("stalled") for stop in stops)
                   else "报积分步长过小或不再前进" if any(stop.get("stalled") for stop in stops) else "报积分步长过小")
            deck.notes.append(f"第 {item['part']} 段（{item['start']:.9g} s 起）曾在 ngspice 里{how}"
                              + (f"（{'；'.join(_one_stop(stop) for stop in stops)}）" if stops else "")
                              + f"，已从该段起点改用更小的最大步长 {item['max_step']!r} s 重跑通过；"
                              "若反复出现，请检查该处的开关换流回路和数值稳定电容")
    if loosened:
        deck.notes.append(loosened_note(parts, loosened, {k: v for k, v in stopped.items() if k not in passed}))
    if full_run:
        deck.progress_cache = cache
    return segments


def _state_of(checkpoint: dict) -> dict:
    return {(kind, ref): value for kind, ref, value in checkpoint["state"]}


def save_checkpoints(stage: Path, checkpoints: list[dict]) -> None:
    """The state at each part boundary: where a later local half-step rerun may start."""
    (stage / "checkpoints.json").write_text(json.dumps({"version": 1, "checkpoints": checkpoints}), encoding="utf-8")


def load_checkpoints(path: Path) -> list[dict]:
    """[{"t", "previous_s", "state": {(kind, ref): value}}] of a finished run, oldest first; [] without the file."""
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
        return [{"t": float(c["t"]), "previous_s": float(c["previous_s"]), "state": _state_of(c)}
                for c in record["checkpoints"]]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _join_digital(stage: Path, parts: list[Part], base: Path | None = None) -> None:
    """One sample log on the original time axis, as an uninterrupted run writes it."""
    with (stage / "digital_samples.dat").open("w", encoding="ascii") as out:
        for k, part in enumerate(parts):
            lines = ((base or stage) / f"part{k + 1}" / "digital_samples.dat").read_text(encoding="ascii").splitlines()
            if k == 0:
                out.write(lines[0] + "\n")
            for line in lines[1:]:
                head, _, rest = line.strip().partition(" ")
                if head:
                    out.write(f"{float(head) + part.start!r} {rest}\n")
