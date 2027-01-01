"""Disk and time budgets of a simulation, checked before ngspice starts.

A long switching-model run is cheap to ask for and expensive to make: 4.5 s of a
supercapacitor discharge recorded every 0.2 us is 22.5 million rows, 5 to 10 GB
per copy, and a run keeps up to three copies (ngspice's own output, the joined
table, the copy handed out).  The row limit refused the run but said only "make
step larger", so a caller tried longer and shorter steps in turn, each try leaving
gigabytes behind (2026-11-30, seventh round: about 200 GB in six hours).

This module adds, without changing what any run computes or how any reading is
judged:

1. an estimate of each run before it starts: output rows, the disk it takes at its
   peak, integration steps and the time they take at this computer's measured pace;
2. three budgets, each refused with the ways to get the same answer cheaper:
   a. one run's disk (``CIRCUIT_DRAWER_RUN_DISK_GB``, default 4 GB);
   b. the whole output folder of the workspace (``CIRCUIT_DRAWER_OUTPUT_DISK_GB``,
      default 40 GB) and the free space left on the disk
      (``CIRCUIT_DRAWER_DISK_RESERVE_GB``, default 10 GB);
   c. one run's time (``CIRCUIT_DRAWER_RUN_MINUTES``, default 60 minutes; a circuit's
      own ``transient.timeout_s`` raises it up to ``CIRCUIT_DRAWER_RUN_MAX_MINUTES``,
      default 240);
3. after a batch has judged a case, a whole-run record above
   ``CIRCUIT_DRAWER_KEEP_FULL_MB`` (default 300 MB) keeps only the stretches the
   report read (its sampling windows) and a thinned overview;
4. ``cleanup``: lists, and on request removes, what an output folder can lose:
   resume caches of stopped runs, temporary folders of killed runs, ngspice's raw
   output, and whole-run records beyond their sampling windows.  Reports,
   figures, netlists, logs and saved states stay.

A refused or interrupted run leaves its readings "not judged", as a time-out does.
A running solver also observes the actual time limit and the disk free-space floor.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
import csv
import hashlib
import gzip
import json
import math
import os
import re
import shutil
import stat
import statistics
import tempfile
import threading
import time
from pathlib import Path
from uuid import uuid4

# characters one recorded value takes: ngspice writes 15 significant digits ("-1.234567890123456e+00 ")
BYTES_PER_VALUE = 24
# copies of a record a run holds at its peak: ngspice's output, the joined table, the copy handed out
COPIES = 3
GB = 1024 ** 3
DEFAULT_PACE = 100_000.0          # integration steps per second before this computer has measured its own
PACE_FILE = ".run-pace.json"
PACE_KEEP = 30                    # latest measured runs kept
PACE_MIN_S = 5.0                  # shorter runs say little about the pace
PACE_KEY = 3                      # counts up when ``shape`` or what is kept with it changes: older paces are not read
THIN = 1000                       # the overview keeps one row in this many
PAD_FRACTION = 0.2                # a kept window is widened by this share of its length on each side
PAD_MIN_S = 2e-3
WINDOWS_NAME = "waveforms.windows.csv.gz"
OVERVIEW_NAME = "waveforms.overview.csv.gz"
TRIMMED_NAME = "waveforms.trimmed.json"
STALE_TEMP_S = 600.0
PROGRESS_KEEP_S = 6 * 3600.0      # a resume cache untouched this long is dropped when a new one starts
PROGRESS_CAP = 10 * GB

_workspace = ContextVar("simulation_budget_workspace", default=None)
_reserved = ContextVar("simulation_budget_reservation", default=None)
_lock = threading.Lock()


def _env(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def budgets() -> dict:
    return {"run_disk_gb": _env("CIRCUIT_DRAWER_RUN_DISK_GB", 4.0),
            "output_disk_gb": _env("CIRCUIT_DRAWER_OUTPUT_DISK_GB", 40.0),
            "reserve_gb": _env("CIRCUIT_DRAWER_DISK_RESERVE_GB", 10.0),
            "run_minutes": _env("CIRCUIT_DRAWER_RUN_MINUTES", 60.0),
            "run_max_minutes": _env("CIRCUIT_DRAWER_RUN_MAX_MINUTES", 240.0),
            "keep_full_mb": _env("CIRCUIT_DRAWER_KEEP_FULL_MB", 300.0)}


def configure(output_root: str | Path | None) -> None:
    """The workspace's output folder: its total size is budgeted and it keeps the measured pace."""
    _workspace.set(None if output_root is None else Path(output_root).resolve())


def output_root() -> Path | None:
    return _workspace.get()


def _link(path: Path) -> bool:
    st = path.lstat()
    return stat.S_ISLNK(st.st_mode) or (stat.S_ISDIR(st.st_mode) and
        bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def _inside(path: Path, root: Path) -> bool:
    """Require a real descendant. Never traverse replaced directories or Windows junctions."""
    try:
        rel = path.relative_to(root)
        return (bool(rel.parts) and ".." not in rel.parts and not _link(root)
                and path.resolve(strict=True).is_relative_to(root.resolve(strict=True))
                and all(not _link(root.joinpath(*rel.parts[:i])) for i in range(1, len(rel.parts) + 1)))
    except (ValueError, OSError, RuntimeError):
        return False


def _try_lock(stream) -> bool:
    # The OS releases this byte lock when a solver/worker process dies.
    stream.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (PermissionError, BlockingIOError):
        return False
    return True


@contextmanager
def _lease(root, *, check_size=None, cleaning=False):
    """Register active readers/writers before cleanup can scan; reserve pending output atomically."""
    if root is None:
        if check_size:
            check_size(0)
        yield
        return
    from .ai.presets import _file_lock
    state = root / ".run-budget"
    state.mkdir(parents=True, exist_ok=True)
    if not _inside(state, root):
        raise ValueError("预算目录必须位于当前输出文件夹内")
    gate = state / "ledger"
    lock_path = gate.with_suffix(".lock")
    if lock_path.exists() and not _inside(lock_path, state):
        raise ValueError("预算锁必须位于当前输出文件夹内")
    with _file_lock(gate):
        used = 0
        for marker in state.glob("*.lease"):
            if not _inside(marker, state):
                # A finished window can unlink its marker after glob yields its name.
                try:
                    marker.lstat()
                except FileNotFoundError:
                    continue
                raise ValueError("预算记录必须是本工作区的普通文件")
            try:
                with marker.open("r+b") as old:
                    expired = _try_lock(old)
            except FileNotFoundError:
                continue
            if expired:
                marker.unlink(missing_ok=True)
                continue
            kind, size, _ = marker.stem.split("-", 2)
            if cleaning or kind == "cleanup":
                raise ValueError("当前工作区还有仿真或清理正在运行，结束后再操作")
            used += int(size)
        size = check_size(used)["disk_bytes"] if check_size else 0
        marker = state / f"{'cleanup' if cleaning else 'run'}-{size}-{uuid4().hex}.lease"
        stream = marker.open("x+b")
        try:
            stream.write(b"0")
            stream.flush()
            if not _try_lock(stream):
                raise OSError("无法锁定仿真预算记录")
        except BaseException:
            stream.close()
            marker.unlink(missing_ok=True)
            raise
    try:
        yield
    finally:
        # A concurrent scanner can reap a closed marker; closing the handle releases the lock.
        stream.close()
        try:
            marker.unlink(missing_ok=True)
        except PermissionError:
            pass


_in_operation = ContextVar("simulation_budget_in_operation", default=None)


def in_workspace(root, function, *args, **kwargs):
    root = Path(root).resolve()
    if _in_operation.get() == root:
        return function(*args, **kwargs)
    with _lease(root):
        previous = _workspace.set(root)
        active = _in_operation.set(root)
        try:
            return function(*args, **kwargs)
        finally:
            _in_operation.reset(active)
            _workspace.reset(previous)


def workspace_operation(function):
    @wraps(function)
    def call(workspace, *args, **kwargs):
        return in_workspace(workspace.output_dir, function, workspace, *args, **kwargs)
    return call


def solver_budget(function):
    """The run's disk and time are checked and its output is reserved before it starts.

    Waiting for the ledger and adding up the output folder take time too: the total wait this run has, ``budget_s`` or
    the table's ``timeout_s``, begins before them (``deadline``)."""
    @wraps(function)
    def run(deck, engine, stage, *args, **kwargs):
        if _reserved.get():
            return function(deck, engine, stage, *args, **kwargs)
        from .spice import ends_after, first_end
        ends = first_end(kwargs.get("deadline"), ends_after(
            kwargs.get("budget_s") or (getattr(deck, "limits", None) or {}).get("timeout_s")))
        if ends is not None:
            kwargs["deadline"] = ends
        def required(pending):
            nonlocal estimate
            estimate = check(deck, stage, kwargs.get("parts"), reserved_bytes=pending)
            return estimate
        estimate = {}
        with _lease(output_root(), check_size=required):
            limits = budgets()
            deadline = time.monotonic() + 60 * _time_limit(deck, limits)
            token = _reserved.set((deadline, limits, estimate, {}))
            try:
                return function(deck, engine, stage, *args, **kwargs)
            finally:
                _reserved.reset(token)
    return run


def _time_limit(deck, limits):
    own = (getattr(deck, "limits", None) or {}).get("timeout_s") or 0
    return min(max(limits["run_minutes"], own / 60), limits["run_max_minutes"])


def monitor_process(stage, should_stop):
    """Keep a single deadline across solver retries/parts, and check the real disk reserve during a job."""
    budget = _reserved.get()
    if budget is None:
        return should_stop
    deadline, limits, est, _ = budget
    paths = {Path(stage), Path(tempfile.gettempdir())}
    if root := output_root():
        paths.add(root)
    last_check = time.monotonic()

    def stop():
        nonlocal last_check
        now = time.monotonic()
        if now >= deadline:
            raise _refuse("实际运行已达到单次仿真的时长预算，已停止求解", est)
        if now - last_check >= 5:
            last_check = now
            for path in paths:
                free = _free(path)
                if free is not None and free < limits["reserve_gb"] * GB:
                    raise _refuse(f"{path} 所在硬盘已低于保留的 {limits['reserve_gb']:g} GB，已停止求解", est)
        return bool(should_stop and should_stop())
    return stop


def count_cycle_rows(path, count):
    """Account for actual edge records as they stream, including parts reused from an earlier run."""
    reservation = _reserved.get()
    if reservation is None:
        return
    _, _, estimate, counts = reservation
    cap = estimate.get("cycle_extra_rows_limit")
    if cap is None:
        return
    counts[path] = count           # re-reading or retrying a part is accounted for once
    if sum(counts.values()) > cap:
        raise _refuse("实测边沿过密，全部保留会超过本次录波的硬盘预算；请缩短工况或给足全程录波空间", estimate)


def temp_prefix(root=None):
    if root is None:
        return "cd_spice_"
    key = hashlib.sha256(os.fsencode(os.path.normcase(str(Path(root).resolve())))).hexdigest()[:24]
    return f"cd_spice_{key}_"


# ---------------------------------------------------------------- estimate

def _ranges(deck, parts=None) -> list[tuple[float, float, float, float]]:
    """(start, stop, record step, max step) of every stretch the run records."""
    parts = deck.parts if parts is None else parts
    if parts:
        return [(p.start, p.stop, p.step, p.max_step) for p in parts]
    out = []
    fine = deck.fine
    stop = deck.stop
    max_step = deck.max_step or deck.step
    if fine:
        out.append((0.0, fine["start"], deck.step, max_step))
        out.append((fine["start"], stop, fine["step"], fine.get("max_step") or fine["step"]))
    else:
        out.append((0.0, stop, deck.step, max_step))
    return out


def switching(deck) -> bool:
    """A run with PWM carriers: its pace is measured apart from averaged and linear runs."""
    return bool(getattr(deck, "first_pwm_cycles", None))


def stretches(deck, ranges=None) -> tuple[float, float]:
    """(steps of the beginning, steps of the part solved in another way): the part that is read may have smaller
    steps (fine_start) and follow its switching edges more closely (transient.trtol), so a step of it takes another
    time than one of the beginning.  Two runs of one circuit say how long the other takes by plain steps only when
    both parts have the same share in them (run_cost.pace_of).  ``ranges``: of a run of this deck in other parts."""
    own = _ranges(deck)
    later = getattr(deck, "read_from", 0.0) or next(
        (a for a, _, _, h in own if abs(h - own[0][3]) > 1e-9 * own[0][3]), math.inf)
    count = [0.0, 0.0]
    for a, b, _, h in own if ranges is None else ranges:
        if h > 0:
            # a part with time after ``later`` is solved like the part that is read, all of it (long_run.run)
            count[b > later + 1e-6 * h] += (b - a) / h
    return count[0], count[1]


def estimate(deck, parts=None) -> dict:
    """What a run will take: rows, disk at its peak, integration steps, minutes at this computer's pace."""
    ranges = _ranges(deck, parts)
    rows = sum((b - a) / step for a, b, step, _ in ranges if step > 0)
    steps = sum((b - a) / h for a, b, _, h in ranges if h > 0)
    columns = max(2, len(deck.columns))
    peak = math.ceil(rows + len(ranges)) * columns * BYTES_PER_VALUE * COPIES
    # Device captures precede linearize: they use solver steps, even with a coarse output grid.
    # Continuation strips these commands from earlier parts and joins the last part on the original time axis.
    a, b, _, h = ranges[-1]
    for line in (getattr(deck, "text", "") or "").splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[0].lower() == "wrdata" and fields[1] == "device_states.dat" and h > 0:
            peak += math.ceil((b - a) / h + 1) * (len(fields) - 1) * BYTES_PER_VALUE * (2 if len(ranges) > 1 else 1)
    edge_limit = {}
    if getattr(deck, "cycle_edges", None):
        # One native binary scratch at a time. Reserve room for as many full edge rows as fit;
        # a chattering comparator is checked against this reservation during the actual write.
        peak += max(math.ceil((b-a)/h + 1) for a, b, _, h in ranges if h > 0) * columns * 8
        row_bytes = columns * BYTES_PER_VALUE * COPIES
        room = max(0, int(budgets()["run_disk_gb"] * GB) - peak)
        cap = min(math.ceil(steps + len(ranges)), room // row_bytes)
        peak += cap * row_bytes
        edge_limit["cycle_extra_rows_limit"] = cap
    pace, measured = _pace(switching(deck))
    seconds = steps / pace if pace else None
    return {**edge_limit, "rows": round(rows), "columns": columns, "disk_bytes": peak, "disk_gb": round(peak / GB, 3),
            "steps": round(steps), "minutes": None if seconds is None else round(seconds / 60, 1),
            "pace_steps_per_s": round(pace), "pace": "measured" if measured else "assumed",
            "simulated_s": float(f"{max(b for _, b, _, _ in ranges) - min(a for a, _, _, _ in ranges):.9g}")}


# ---------------------------------------------------------------- pace

def _pace_path() -> Path | None:
    root = output_root()
    return root / PACE_FILE if root is not None else None


def _pace_record() -> dict:
    """What this workspace measured: {"runs": [...], "trials": {shape: [steps a second of each stretch]}}; {} without any."""
    path = _pace_path()
    try:
        record = json.loads(path.read_text(encoding="utf-8")) if path is not None else {}
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _keep_pace(record: dict) -> None:
    path = _pace_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        scratch = path.with_name(f".pace-{uuid4().hex}.tmp")
        scratch.write_text(json.dumps(record), encoding="utf-8")
        os.replace(scratch, path)
    except OSError:
        pass


def shape(deck) -> str:
    """The same circuit solved the same way, whatever its component values, sources and length.

    Circuits differ a hundredfold in pace (an open-loop buck 100,000 steps a second, a peak-current SEPIC with
    its protections 4,000), and so does one circuit under other solver settings: a three-phase rectifier ran
    7,700 steps a second at reltol 1m and under 200 at 1u (review, 12-23).  So a run says how long
    another one takes only when all of these agree: the names of the netlist lines, every .options line as
    it stands (integration method, tolerances, truncation-error factor) and the reading part's own factor,
    the largest steps, which decide how many steps ngspice adds to the planned ones, the switching and
    sampling periods, and the ngspice build.  How long each part of the run is comes on top (``stretches``)."""
    from .spice import engine_build, executable
    lines = [line.strip() for line in re.sub(r"\n[ \t]*\+", " ", deck.text).splitlines()]
    names = sorted(line.split(None, 1)[0] for line in lines if line[:1].isalpha())
    solver = [" ".join(line.lower().split()) for line in lines if line.lower().startswith((".option", ".temp"))]
    engine = executable()
    solver.append(engine_build(engine) if engine else None)
    cycles = {end - start for start, end in (getattr(deck, "first_pwm_cycles", None) or {}).values()}
    loop = getattr(deck, "digital_loop", None)
    pace = [[float(f"{x:.3g}") for x in sorted(values)] for values in
            ({h for _, _, _, h in _ranges(deck)}, cycles, {loop.plan.ts} if loop else ())]
    return hashlib.sha256(json.dumps([PACE_KEY, names, solver, getattr(deck, "read_trtol", 0.0), pace])
                          .encode()).hexdigest()[:16]


def shape_runs(deck) -> list[tuple[tuple[float, float], float]]:
    """(``stretches``, seconds) of every run of this very circuit in this workspace.  A run that stopped and was
    made again counts with the time both tries took."""
    mine = shape(deck)
    try:
        found = [(tuple(r["stretches"]), float(r.get("with_retries_s", r["seconds"])))
                 for r in _pace_record().get("runs", []) if r.get("shape") == mine]
        return [(steps, seconds) for steps, seconds in found if sum(steps) > 0 and seconds > 0]
    except (TypeError, ValueError, KeyError, AttributeError):
        return []


def trial_paces(deck) -> tuple[float, float] | None:
    """Steps a second of the two ``stretches`` in a trial of this very circuit in this workspace; None before one."""
    try:
        first, later = _pace_record().get("trials", {})[shape(deck)]
        return (float(first), float(later)) if first > 0 and later > 0 else None
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def record_trial(deck, paces: tuple[float, float]) -> None:
    """Keep what a short trial of this circuit ran at (run_cost.Trials).  Only a trial that finished: one that
    ran out of time, stopped or was too quick for the clock measured nothing."""
    if _pace_path() is None or not all(p and 0 < p < math.inf for p in paces):
        return
    with _lock:
        record = _pace_record()
        trials = {**(record.get("trials") or {}), shape(deck): [round(p, 1) for p in paces]}
        _keep_pace({**record, "trials": dict(list(trials.items())[-PACE_KEEP:])})


def _pace(is_switching: bool) -> tuple[float, bool]:
    path = _pace_path()
    if path is not None:
        try:
            runs = json.loads(path.read_text(encoding="utf-8")).get("runs", [])
            same = [r["steps_per_s"] for r in runs if r.get("switching") == is_switching and r.get("steps_per_s")]
            if len(same) >= 2:
                return float(statistics.median(same)), True
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
    return DEFAULT_PACE, False


def record_pace(deck, seconds: float, parts=None) -> None:
    """Keep the pace of a finished run: the next estimate on this computer uses it.

    One entry a run, written once.  ``deck.stopped_s`` (spec_run): what a try of this very run took that stopped
    and was made again; the whole wait is kept beside the finished try's own time, which the run gate reads."""
    path = _pace_path()
    if path is None or seconds < PACE_MIN_S:
        return
    steps = estimate(deck, parts)["steps"]
    if steps <= 0:
        return
    with _lock:
        record = _pace_record()
        stopped = getattr(deck, "stopped_s", 0.0)
        runs = [*(record.get("runs") or []),
                {"steps_per_s": round(steps / seconds, 1), "switching": switching(deck), "shape": shape(deck),
                 "steps": steps, "stretches": [round(n) for n in stretches(deck, _ranges(deck, parts))],
                 "seconds": round(seconds, 1), "time": int(time.time()),
                 **({"with_retries_s": round(seconds + stopped, 1)} if stopped else {})}]
        _keep_pace({**record, "runs": runs[-PACE_KEEP:]})


# ---------------------------------------------------------------- disk

def folder_size(folder: Path) -> int:
    """Bytes on disk under ``folder``; a file hard-linked in several places (a record a later batch read
    again, run_records.py) counts once."""
    total, seen = 0, set()
    for base, dirs, files in os.walk(folder):
        for d in dirs[:]:
            try:
                if _link(Path(base) / d):
                    dirs.remove(d)
            except FileNotFoundError:
                dirs.remove(d)
        for name in files:
            try:
                st = os.stat(os.path.join(base, name), follow_symlinks=False)
            except OSError:
                continue
            if st.st_nlink > 1:
                if (st.st_dev, st.st_ino) in seen:
                    continue
                seen.add((st.st_dev, st.st_ino))
            total += st.st_size
    return total


def _free(path: Path) -> int | None:
    for p in (path, *path.parents):
        if p.exists():
            try:
                return shutil.disk_usage(p).free
            except OSError:
                return None
    return None


# ---------------------------------------------------------------- refusal

def alternatives(deck=None) -> list[str]:
    """The cheaper ways to the same answer, in the order to try them."""
    return [
        "长时段（充电、放电、削峰、过流爬升的全程）用平均模型跑：closed_loop 各输出 model 设为 \"average\"，"
        "全程几分钟、几十 MB，逐点找出离界限最近的时刻",
        "开关模型只在几个工作点取几毫秒的短窗：慢变量（储能电压、电池荷电量、按斜坡变的负载或输入）"
        "覆盖范围的两端、中点和工作方式切换点两侧，例如电容从 13.0 V 放到 11.0 V 时取 13.0／12.0／11.0 V；"
        "每点从平均模型在该时刻保存的整机状态接着跑（compare_models，或 plan_evidence 一次排好），"
        "或在稳态唯一且与先前状态无关时设置该点初值，取至少 100 个完整周期并满足题面窗口，取最差值；效率在每点各跑一个短窗再调 efficiency_estimate",
        "只要某一段的细节：step 是记录间隔，不影响积分精度；前段用粗 step，fine_start／fine_step 只细记要读的那一段",
        "确需整段开关级：先 cleanup_outputs 清掉旧的大文件，再用 background=true 放到后台，"
        "并把 transient.timeout_s 设成能接受的最长等待（最多 run_max_minutes）",
    ]


def _refuse(reason: str, est: dict, deck=None):
    from .spice import RunBudgetError
    text = reason + "。换法：" + "；".join(f"{n}. {t}" for n, t in enumerate(alternatives(deck), 1))
    return RunBudgetError(text, estimate=est)


def check(deck, stage: Path | None = None, parts=None, *, reserved_bytes: int = 0) -> dict:
    """Refuse a run that would pass a budget; return its estimate otherwise."""
    est = estimate(deck, parts)
    b = budgets()
    root = output_root()
    peak = est["disk_bytes"]
    if peak > b["run_disk_gb"] * GB:
        raise _refuse(f"这次仿真要记录约 {est['rows']:,} 行 × {est['columns']} 列，最多同时占硬盘约 {est['disk_gb']:.1f} GB，"
                      f"超过单次仿真的硬盘预算 {b['run_disk_gb']:g} GB（CIRCUIT_DRAWER_RUN_DISK_GB）", est, deck)
    where = {Path(p) for p in (stage, Path(tempfile.gettempdir()), root) if p is not None}
    for path in where:
        free = _free(path)
        if free is not None and free - reserved_bytes - peak < b["reserve_gb"] * GB:
            raise _refuse(f"{path} 所在的硬盘只剩 {free / GB:.1f} GB，计入本工作区正在运行的仿真后，"
                          f"这次录波会低于保留的 {b['reserve_gb']:g} GB；先用 cleanup_outputs 核对清单", est, deck)
    if root is not None and root.exists():
        used = folder_size(root)
        if used + reserved_bytes + peak > b["output_disk_gb"] * GB:
            raise _refuse(f"输出文件夹 {root} 已占 {used / GB:.3f} GB，计入已预约的输出和本次录波后"
                          f"超过整轮的硬盘预算 {b['output_disk_gb']:g} GB；先用 cleanup_outputs 核对清单", est, deck)
    if est["minutes"] is not None:
        limit = _time_limit(deck, b)
        if est["minutes"] > limit:
            basis = ("按这台电脑最近几次实测的速度" if est["pace"] == "measured" else
                     f"按默认速度每秒 {est['pace_steps_per_s']:,} 步（这台电脑还没有实测记录，实际多半更慢）")
            raise _refuse(f"这次仿真约 {est['steps']:,} 个积分步长，{basis}估计要 {_minutes(est['minutes'])}，"
                          f"超过单次仿真的时长预算 {_minutes(limit)}（transient.timeout_s 可放宽到最多 "
                          f"{_minutes(b['run_max_minutes'])}，CIRCUIT_DRAWER_RUN_MAX_MINUTES）", est, deck)
    return est


def _minutes(m: float) -> str:
    return f"{m / 60:.1f} 小时" if m >= 90 else f"{max(1, round(m))} 分钟"


def check_between_parts(done: int, total: int, stage: Path | None = None) -> str | None:
    """Between two parts of a long run: why it must stop now (disk nearly full), or None."""
    b = budgets()
    places = {p for p in (output_root(), stage, Path(tempfile.gettempdir())) if p is not None}
    for path in places:
        free = _free(Path(path))
        if free is not None and free < b["reserve_gb"] * GB:
            return (f"已跑完 {done} / {total} 段，{path} 所在的硬盘只剩 {free / GB:.1f} GB，"
                    f"低于保留的 {b['reserve_gb']:g} GB，停在这里；先 cleanup_outputs 清理，"
                    "再用同样的电路和参数调用，会从已保存的段接着跑")
    return None


# ---------------------------------------------------------------- sample points

def sample_points(spec: dict, indicators: list[str]) -> list[dict]:
    """Operating points where a short switching window stands for a long process.

    Any indicator read while a slow signal moves from one level to another (``entry`` and
    ``end`` on the same signal: a storage capacitor discharging from 13.0 V to 11.0 V, a battery,
    a ramped load) is checked at both ends and the middle; points at a change of operating mode
    are the caller's to add.  The worst point is the figure.  Advice, never a verdict."""
    out = []
    for ind in spec.get("indicators", []):
        if ind.get("id") not in indicators:
            continue
        entry, end = ind.get("entry") or {}, ind.get("end") or {}
        signal = entry.get("signal") or end.get("signal")
        if not signal or entry.get("signal", signal) != end.get("signal", signal):
            continue
        cond = spec.get("conditions", {}).get(ind.get("condition"), {})
        start = entry.get("value", cond.get(signal))
        stop = end.get("level")
        if not isinstance(start, (int, float)) or not isinstance(stop, (int, float)) or start == stop:
            continue
        mid = (start + stop) / 2
        out.append({"indicator": ind["id"], "signal": signal,
                    "points": [float(f"{v:.6g}") for v in (start, mid, stop)],
                    "how": f"{signal} 分别为 {start:g}、{mid:g}、{stop:g} 时各跑一个开关模型短窗"
                           "（从平均模型在该时刻的整机状态接着跑，或在稳态唯一且与先前状态无关时设置该量初值），工作方式切换点两侧再各加一点，"
                           "取最差值；全窗读数用平均模型。这是跑法建议，判定照验收规则"})
    return out


# ---------------------------------------------------------------- keep the sampling windows

def report_windows(report: dict, case_id: str) -> list[list[float]]:
    """All sampling windows used by this case, on both step sizes, including sweep rows."""
    found = []
    def add(w):
        if (isinstance(w, (list, tuple)) and len(w) == 2
                and all(isinstance(x, (int, float)) and math.isfinite(x) for x in w) and w[0] <= w[1]):
            found.append(tuple(w))

    for row in report.get("results", []):
        if case_id not in (c.strip() for c in str(row.get("case", "")).split(",")):
            continue
        # averaged_reading: what the averaged record read where the row now holds a switching window's (two_stage)
        for detail in (row, (row.get("step_check") or {}).get("half_step_reading", {}), row.get("averaged_reading") or {}):
            add((detail.get("coverage") or {}).get("raw_s"))
            add((detail.get("readout") or {}).get("window_s"))
            add(detail.get("window_s"))
            t = detail.get("witness_s")
            add([t, t])
    for row in report.get("cases", []):
        if row.get("id") == case_id:
            add(row.get("voltage_window_s"))
            add(((row.get("step_check") or {}).get("half_step") or {}).get("voltage_window_s"))
    out = []
    padded = []
    for a, b in found:
        pad = max(PAD_MIN_S, (b - a) * PAD_FRACTION)
        padded.append((a - pad, b + pad))
    for a, b in sorted(padded):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def trim(csv_path: Path, windows: list[list[float]]) -> dict:
    """Replace a whole-run record by its sampling windows and a thinned overview (both gzip CSV)."""
    folder = csv_path.parent
    stem = csv_path.name[:-len(".csv")] if csv_path.name.endswith(".csv") else csv_path.name
    win = folder / f"{stem}.windows.csv.gz"
    over = folder / f"{stem}.overview.csv.gz"
    initial = csv_path.stat()
    kept = thin = total = before = 0
    with ExitStack() as scratch:
        def temporary():
            with tempfile.NamedTemporaryFile(prefix=".waveform-", dir=folder, delete=False) as f:
                temp_path = Path(f.name)
            scratch.callback(temp_path.unlink, missing_ok=True)
            return temp_path
        window_tmp, overview_tmp, marker_tmp = temporary(), temporary(), temporary()
        switching = csv_path.name == "switching.csv" and len(windows) == 1

        def publish(record):
            current = csv_path.stat()
            if (initial.st_ino, initial.st_size, initial.st_mtime_ns) != (
                    current.st_ino, current.st_size, current.st_mtime_ns):
                raise ValueError("取样窗缺数据或波形正在变化，已保留原件")
            marker = folder / f"{stem}.trimmed.json"
            marker_tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            if windows:
                window_tmp.replace(win)
            overview_tmp.replace(over)
            marker_tmp.replace(marker)
            csv_path.unlink()
            record["retained_bytes"] = (over.stat().st_size + (win.stat().st_size if windows else 0)
                                        + marker.stat().st_size)
            return record

        if switching:
            from . import window_cache
            if ready := window_cache.take_crop(csv_path, windows, window_tmp, overview_tmp):
                return publish(ready)
        with (
            csv_path.open(encoding="utf-8-sig", newline="") as source,
            gzip.open(window_tmp, "wt", encoding="utf-8", newline="") as fw,
            gzip.open(overview_tmp, "wt", encoding="utf-8", newline="") as fo,
        ):
            reader = csv.reader(source)
            head = next(reader, [])
            if not head or head[0] != "time_s":
                raise ValueError("波形表没有 time_s 表头，已保留原件")
            ww, wo = csv.writer(fw), csv.writer(fo)
            ww.writerow(head)
            wo.writerow(head)
            matched = set()
            k, previous = 0, -math.inf
            for row in reader:
                t = float(row[0]) if row else math.nan
                if len(row) != len(head) or not math.isfinite(t) or t <= previous:
                    raise ValueError("波形表不完整或时间未递增，已保留原件")
                previous = t
                total += 1
                if (total - 1) % THIN == 0:
                    wo.writerow(row)
                    thin += 1
                while k < len(windows) and t > windows[k][1]:
                    k += 1
                if k < len(windows) and windows[k][0] <= t:
                    if not kept:
                        before = total - 1
                    ww.writerow(row)
                    matched.add(k)
                    kept += 1
        if not total or len(matched) != len(windows):
            raise ValueError("取样窗缺数据或波形正在变化，已保留原件")
        record = {"removed": csv_path.name, "removed_bytes": initial.st_size, "rows": total, "windows_s": windows,
                  "windows_file": win.name if windows else None, "window_rows": kept, "overview_file": over.name,
                  "overview_every": THIN, "overview_rows": thin,
                  "why": "整段原始记录超过保留上限，保留已判读的取样窗口和抽稀概貌"}
        if switching:
            window_cache.save(csv_path, record, before, window_tmp, overview_tmp)
        return publish(record)


def trim_cases(out: Path, report: dict) -> list[dict]:
    """After a batch is judged: whole-run records above the keep limit become their windows."""
    limit = budgets()["keep_full_mb"] * 1024 ** 2
    done = []
    for row in report.get("cases", []):
        case_dir = out / str(row.get("id"))
        windows = report_windows(report, str(row.get("id")))
        if not windows or row.get("ok") is False:
            continue
        for path in (case_dir / "waveforms.csv", case_dir / "half_step" / "waveforms.csv"):
            try:
                if path.is_file() and _inside(path, out) and path.stat().st_size > limit:
                    record = _pack_as_source(path) or trim(path, windows)
                    done.append({"case": row.get("id"), "file": str(path), **record})
            except (OSError, ValueError, csv.Error):
                continue
    return done


def _pack_as_source(csv_path: Path) -> dict | None:
    """A record this batch read again from one kept whole in compressed form (run_records.packed) goes back to
    that form by sharing the source batch's files: the same bytes are not compressed a second time, and the
    two batches hold one copy.  None when the record is not such a one; ``trim`` then does its work."""
    from .run_records import KEY_FILE, packed
    folder = csv_path.parent
    try:
        mine = json.loads((folder / KEY_FILE).read_text(encoding="utf-8"))
        source = Path(mine["from"])
        theirs = json.loads((source / KEY_FILE).read_text(encoding="utf-8"))
        marker = json.loads((source / "waveforms.trimmed.json").read_text(encoding="utf-8"))
        whole = packed(source)
        # the record written out from that file was checked against this digest as it was written (unpack)
        if (whole is None or theirs.get("digest") != mine.get("digest") or theirs.get("sha256") != mine.get("sha256")
                or csv_path.stat().st_size != marker.get("removed_bytes")):
            return None
        names = [whole.name, marker["overview_file"], "waveforms.trimmed.json"]
        if not all((source / name).is_file() for name in names):
            return None
        for name in names:
            target = folder / name
            target.unlink(missing_ok=True)
            if name.endswith(".gz"):
                try:
                    os.link(source / name, target)
                    continue
                except OSError:
                    pass
            shutil.copy2(source / name, target)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    csv_path.unlink()
    kept = sum((folder / name).stat().st_size for name in names)
    return {**marker, "retained_bytes": kept, "shared_with": str(source)}


def whole_record(path: Path) -> Path:
    """The record a kept-windows file (trim) was cut from; any other path as it is."""
    path = Path(path)
    suffix = WINDOWS_NAME[len("waveforms"):]
    return path.with_name(path.name[:-len(suffix)] + ".csv") if path.name.endswith(suffix) else path


def kept_windows(path: Path) -> tuple[Path, list[list[float]]] | None:
    """(the kept-windows file, its windows) of a whole record that trim() replaced; None when the record is there
    or nothing of it was kept."""
    path = whole_record(path)
    if path.is_file():
        return None
    try:
        record = json.loads(path.with_name(f"{path.stem}.trimmed.json").read_text(encoding="utf-8"))
        windows = [[float(a), float(b)] for a, b in record["windows_s"]]
        kept = path.with_name(Path(record["windows_file"]).name)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return (kept, windows) if windows and kept.is_file() else None


def kept_window(path: Path, window) -> tuple[Path, list[float]] | None:
    """(file, kept window) that holds ``window`` whole."""
    found = kept_windows(path)
    if found is None:
        return None
    tol = 1e-9 * max(abs(float(window[1])), 1e-9)
    return next(((found[0], w) for w in found[1] if w[0] - tol <= window[0] and window[1] <= w[1] + tol), None)


def trimmed_note(path: Path) -> str | None:
    """Why a record is gone, when trim() removed it."""
    path = Path(path)
    stem = path.name[:-len(".csv")] if path.name.endswith(".csv") else path.name
    marker = path.parent / f"{stem}.trimmed.json"
    if not marker.is_file():
        return None
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = {}
    kept = record.get("windows_file")
    return (f"{path.name} 的整段原始记录已按硬盘预算删除，只留了报告读过的取样窗口"
            + (f"（{kept}，窗口 {record.get('windows_s')} s）" if kept else "")
            + f"和每 {record.get('overview_every', THIN)} 行取 1 行的概貌（{record.get('overview_file')}）。"
              "要读别的时段，就只短跑那一段（fine_start，或从保存的状态接着跑），不要再整段重跑")


# ---------------------------------------------------------------- cleanup

def prune_progress(progress_dir: Path, keep: Path | None = None) -> None:
    """Drop resume caches nobody owns that are old, or past the total cap (oldest first)."""
    progress_dir = Path(progress_dir)
    if not progress_dir.is_dir() or _link(progress_dir):
        return
    from .long_run import PROGRESS_STALE_S
    def owner_active(d, now):
        try:
            return now - (d / "owner.json").stat().st_mtime < PROGRESS_STALE_S
        except FileNotFoundError:
            return False
    now = time.time()
    entries = []
    for d in progress_dir.iterdir():
        if not d.is_dir() or not _inside(d, progress_dir) or (keep is not None and d.resolve() == Path(keep).resolve()):
            continue
        if owner_active(d, now):
            continue
        try:
            touched = max((f.stat().st_mtime for f in d.rglob("*") if f.is_file()), default=d.stat().st_mtime)
        except OSError:
            continue
        entries.append((touched, d))
    entries.sort()
    total = sum(folder_size(d) for _, d in entries)
    for touched, d in entries:
        # A run releases its heartbeat just before joining and publishing the finished parts.
        if now - touched > PROGRESS_KEEP_S or (total > PROGRESS_CAP and now - touched > PROGRESS_STALE_S):
            size = folder_size(d)
            if owner_active(d, time.time()):
                continue
            try:
                shutil.rmtree(d)
            except OSError:
                continue
            total -= size


def cleanup(root: str | Path, apply: bool = False, runs: bool = False, min_mb: float | None = None,
            preview_id: str | None = None, *, current=(), include_current: bool = False) -> dict:
    """List (and with ``apply`` remove) what an output folder can lose; reports and windows stay.

    1. .progress/*: resume caches of stopped long runs (only the ability to continue them is lost);
    2. this workspace's cd_spice_* in the temporary folder untouched for ten minutes: left by runs that were killed;
    3. ngspice's raw waveforms.dat: the same data is in waveforms.csv (half of a failed run otherwise);
    4. a batch case's waveforms.csv (and half_step/waveforms.csv) above ``min_mb``: replaced by the
       stretches its report read and a thinned overview.  A record trimmed this way is not read again by a
       later batch (run_records.py): the item says what the run took.  The records of the batches in
       ``current`` (the batches of the design as it stands: its results page and any judging again read them)
       are kept unless ``include_current``;
    5. other run folders' waveforms.csv above ``min_mb``: listed; with ``runs`` replaced by an overview (a
       screening's always: quick_screen.py keeps its readings and figures beside it);
    6. device-probes/*: the device-probe runs efficiency_estimate, choose_parts, stress_table and design_magnetics
       read again (probe_records.py): losing one costs one more run of that circuit;
    7. a record that is byte for byte another batch's record of the same run (the same run made twice): the
       second copy becomes a hard link to the first.  Nothing is lost, every report still finds its file.

    What a step frees counts a file once however many batches share it (a record read again is a hard link):
    removing one name of a shared file frees nothing, and the item says so."""
    root = Path(root)
    if not root.is_dir() or _link(root):
        raise ValueError(f"没有可清理的本地输出文件夹 {root}")
    with _lease(root, cleaning=True) if apply else nullcontext():
        return _cleanup(root, apply, runs, min_mb, preview_id, current, include_current)


def _run_seconds(folder: Path) -> float | None:
    from .run_records import seconds_of
    return seconds_of(folder)


def _probe_seconds(folder: Path) -> float | None:
    """How long a kept device-probe run took (probe_records.py); None for one left by a run that was killed."""
    from .probe_records import KEY_FILE
    try:
        took = json.loads((folder / KEY_FILE).read_text(encoding="utf-8")).get("seconds")
        return float(took) if type(took) in (int, float) else None
    except (OSError, ValueError, AttributeError):
        return None


def _duplicates(folders: list[Path], taken: set[str]) -> list[dict]:
    """Records of the same run kept twice: same key digest, same bytes, different files (run_records.py).

    Told by the run's record.json only (no file is read here); the bytes are compared again before a link is made."""
    from .run_records import KEY_FILE, RECORD
    groups: dict[tuple, list[Path]] = {}
    for d in folders:
        if not d.name.startswith("cases-"):
            continue
        for key_file in [*sorted(d.glob("*/" + KEY_FILE)), *sorted(d.glob("*/half_step/" + KEY_FILE))]:
            record = key_file.with_name(RECORD)
            try:
                if not _inside(record, d) or not record.is_file():
                    continue
                about = json.loads(key_file.read_text(encoding="utf-8"))
                groups.setdefault((about["digest"], about["sha256"], record.stat().st_size), []).append(record)
            except (OSError, ValueError, KeyError, TypeError):
                continue
    items = []
    for (_, sha, size), paths in groups.items():
        first: dict[tuple, Path] = {}
        for path in sorted((q for q in paths if str(q) not in taken), key=lambda q: (q.stat().st_mtime_ns, str(q))):
            st = path.stat()
            first.setdefault((st.st_dev, st.st_ino), path)
        if len(first) < 2:
            continue
        kept, *others = list(first.values())
        for path in others:
            items.append({"kind": "duplicate_record", "path": str(path), "bytes": size, "action": "link",
                          "same_as": str(kept), "sha256": sha,
                          "why": "同一段仿真算了两遍，两份记录的运行指纹和内容摘要都相同：换成指向另一份的硬链接，"
                                 "数据和报告都不受影响"})
    return items


def _relink(path: Path, kept: Path, sha: str) -> None:
    """Make ``path`` a hard link of ``kept`` once both are still the record their batches wrote."""
    from .run_records import _sha
    if _sha(path) != sha or _sha(kept) != sha:
        raise ValueError("两份记录的内容已不相同，没有合并")
    scratch = path.with_name(path.name + f".{uuid4().hex[:8]}.link")
    try:
        os.link(kept, scratch)
        os.replace(scratch, path)
    finally:
        scratch.unlink(missing_ok=True)


def _frees(items: list[dict]) -> None:
    """Put on every file item what removing it frees (``frees_bytes``): a file several names share is freed
    only when every one of its names goes, and then counts once."""
    names: dict[tuple, list[dict]] = {}
    links: dict[tuple, int] = {}
    for item in items:
        if item["action"] == "keep" or item["kind"] in ("resume_cache", "temp", "running", "device_probes"):
            continue
        try:
            st = os.stat(item["path"], follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode):
            continue
        names.setdefault((st.st_dev, st.st_ino), []).append(item)
        links[(st.st_dev, st.st_ino)] = st.st_nlink
    for inode, group in names.items():
        gone = len(group) >= links[inode]
        for n, item in enumerate(group):
            item["frees_bytes"] = item["bytes"] if gone and n == 0 else 0
            if not gone:
                item["shared"] = (f"这个文件另有 {links[inode] - len(group)} 处硬链接（别的批次读回的同一份记录）不在清理之列，"
                                  "删掉这一处不释放空间")
            elif n:
                item["shared"] = "与清单里另一项是同一份数据，空间只算一次"


def _forget_finished(root: Path) -> None:
    """Drop the notes of where a run was finished (run_records.Claims) whose record is no longer whole: they
    are small, one a run, and would otherwise stay for good."""
    from .run_records import CLAIMS, RECORD
    for pointer in (root / CLAIMS).glob("*.done"):
        try:
            whole = (Path(json.loads(pointer.read_text(encoding="utf-8"))["stage"]) / RECORD).is_file()
        except (OSError, ValueError, KeyError, TypeError):
            whole = False
        if not whole:
            try:
                pointer.unlink()
            except OSError:
                pass


def _cleanup(root: Path, apply, runs, min_mb, preview_id, current=(), include_current=False):
    if not root.is_dir():
        raise ValueError(f"没有输出文件夹 {root}")
    current = {Path(c).resolve() for c in current or ()}
    from . import quick_screen
    from .long_run import PROGRESS_STALE_S
    limit = (budgets()["keep_full_mb"] if min_mb is None else float(min_mb)) * 1024 ** 2
    now = time.time()
    items: list[dict] = []
    progress = root / ".progress"
    if progress.is_dir() and _inside(progress, root):
        for d in sorted(progress.iterdir()):
            if not d.is_dir() or not _inside(d, progress):
                continue
            owner = d / "owner.json"
            if owner.exists() and now - owner.stat().st_mtime < PROGRESS_STALE_S:
                items.append({"kind": "running", "path": str(d), "bytes": folder_size(d),
                              "action": "keep", "why": "还有一次仿真在用（两分钟内有心跳）"})
                continue
            items.append({"kind": "resume_cache", "path": str(d), "bytes": folder_size(d),
                          "action": "delete", "why": "被打断的长仿真留下的续跑缓存；删了只是不能接着跑"})
    temp = Path(tempfile.gettempdir())
    for d in temp.glob(temp_prefix(root) + "*"):
        if d.is_dir() and _inside(d, temp) and now - d.stat().st_mtime > STALE_TEMP_S:
            items.append({"kind": "temp", "path": str(d), "bytes": folder_size(d),
                          "action": "delete", "why": "被强行结束的仿真留下的暂存目录"})
    from .probe_records import FOLDER as PROBES
    probes = root / PROBES
    if probes.is_dir() and _inside(probes, root):
        for d in sorted(probes.iterdir()):
            if d.is_dir() and _inside(d, probes):
                took = _probe_seconds(d)
                items.append({"kind": "device_probes", "path": str(d), "bytes": folder_size(d), "action": "delete",
                              "rerun_s": took,
                              "why": "效率核算、选器件、应力表和磁件设计存下的器件探针；删了只是下次同样的电路再算时要重跑一次"
                                     + (f"（当初求解约 {took / 60:.1f} 分钟）" if took else "")})
    folders = [d for d in sorted(root.iterdir()) if d.is_dir() and _inside(d, root) and d.name.split("-")[0] in ("cases", "run", "readout", "screen")]
    for d in folders:
        for raw in d.rglob("waveforms.dat"):
            if not _inside(raw, d):
                continue
            parent = raw.parent.parent if raw.parent.name.startswith("part") and raw.parent.name[4:].isdigit() else raw.parent
            published = parent / "waveforms.csv"
            if not (published.is_file() and _inside(published, d) and published.stat().st_size > 0
                    and published.stat().st_mtime_ns >= raw.stat().st_mtime_ns):
                items.append({"kind": "raw", "path": str(raw), "bytes": raw.stat().st_size,
                              "action": "keep", "why": "尚无已合并的波形表，保留原始求解记录"})
                continue
            items.append({"kind": "raw", "path": str(raw), "bytes": raw.stat().st_size, "action": "delete",
                          "why": "ngspice 原始输出，数据已在 waveforms.csv 里"})
        report = None
        if d.name.startswith("cases-") and (d / "report.json").is_file():
            try:
                report = json.loads((d / "report.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                report = None
        for big in d.rglob("waveforms.csv"):
            if not _inside(big, d):
                continue
            size = big.stat().st_size
            if size <= limit:
                continue
            if report is not None:
                case_dir = big.parent.parent if big.parent.name == "half_step" else big.parent
                windows = report_windows(report, case_dir.name)
                complete = any(row.get("id") == case_dir.name and row.get("ok", True) for row in report.get("cases", []))
                item = {"kind": "case_record", "path": str(big), "bytes": size,
                        "action": "trim" if complete and windows else "keep", "windows_s": windows,
                        "why": "工况全程记录：只留报告读过的取样窗口和抽稀概貌"}
                took = _run_seconds(big.parent)
                if (big.parent / "record.json").is_file():
                    # a later batch reads this record instead of running the case again (run_records.py)
                    item["rerun_s"] = took
                    item["why"] += ("。裁剪后只有取样窗盖住整段的记录还能被复用（压缩保存，读回时还原并核对摘要）；"
                                    "其余的不能再被复用，同一工况再提交或换规则再判时要重跑"
                                    + (f"（当初求解约 {took / 60:.1f} 分钟）" if took else ""))
                if item["action"] == "trim" and d.resolve() in current and not include_current:
                    item.update(action="keep", current=True,
                                why="当前这版设计的批次：结果页和再判读要读这份整段记录，默认保留"
                                    + (f"（重跑约 {took / 60:.1f} 分钟）" if took else "")
                                    + "；确实要裁剪就加 include_current=true")
                items.append(item)
            elif quick_screen.owns(big):
                # its readings and figures stand in the folder, and nothing later reads the rows
                items.append({"kind": "run_record", "path": str(big), "bytes": size, "action": "trim_overview",
                              "why": "快速筛查的波形：读数、标注图和已导出的波形图都另存，不作验收证据，只留抽稀概貌；"
                                     "还要出图的先用 export_waveform_figure 导出再清理"})
            else:
                items.append({"kind": "run_record", "path": str(big), "bytes": size,
                              "action": "trim_overview" if runs else "keep",
                              "why": "单次运行的全程记录（没有判定窗口记录）" + ("：只留抽稀概貌" if runs else
                                     "：默认保留；runs=true 时只留抽稀概貌，以后引用这个文件的复核要重新短跑")})
    # the same run kept twice: only records that stay whole (one about to be trimmed frees its space anyway)
    items += _duplicates(folders, {i["path"] for i in items if i["action"] in ("trim", "trim_overview")})
    items.sort(key=lambda i: (-i["bytes"], i["path"]))
    _frees(items)
    entries = [(i["path"], i["bytes"], Path(i["path"]).stat().st_mtime_ns, i["action"], i.get("windows_s"),
                *([i["same_as"]] if "same_as" in i else []))
               for i in items if i["action"] != "keep"]
    stamp = hashlib.sha256(json.dumps([str(root), runs, limit, entries]).encode()).hexdigest()
    if apply and preview_id is not None and preview_id != stamp:
        raise ValueError("清理对象或取样窗已变化，请重新预览清单")
    freed = 0
    if apply:
        for item in items:
            path = Path(item["path"])
            try:
                owner = temp if item["kind"] == "temp" else root
                if not _inside(path, owner):
                    continue
                if item["action"] == "delete":
                    if item["kind"] == "resume_cache":
                        heartbeat = path / "owner.json"
                        if heartbeat.is_file() and time.time() - heartbeat.stat().st_mtime < PROGRESS_STALE_S:
                            continue
                    shutil.rmtree(path) if path.is_dir() else path.unlink()
                elif item["action"] in ("trim", "trim_overview"):
                    screened = quick_screen.owns(path)
                    record = trim(path, item.get("windows_s", []))
                    if screened:                # what is left of it still says whose it is
                        for name in filter(None, (record["windows_file"], record["overview_file"])):
                            quick_screen.screen_mark.write_origin(path.with_name(name))
                    item["retained_bytes"] = record["retained_bytes"]
                elif item["action"] == "link":
                    kept = Path(item["same_as"])
                    if not _inside(kept, root):
                        continue
                    _relink(path, kept, item["sha256"])
                else:
                    continue
                item["done"] = True
                freed += max(0, item.get("frees_bytes", item["bytes"]) - item.get("retained_bytes", 0))
            except (OSError, ValueError, csv.Error) as exc:
                item["error"] = str(exc)
        _forget_finished(root)
    by_kind: dict[str, dict] = {}
    for item in items:
        k = by_kind.setdefault(item["kind"], {"count": 0, "gb": 0.0, "can_free_gb": 0.0})
        k["count"] += 1
        k["gb"] += item["bytes"] / GB
        if item["action"] != "keep":
            k["can_free_gb"] += item.get("frees_bytes", item["bytes"]) / GB
    for k in by_kind.values():
        k["gb"], k["can_free_gb"] = round(k["gb"], 3), round(k["can_free_gb"], 3)
    can = sum(i.get("frees_bytes", i["bytes"]) for i in items if i["action"] != "keep")
    held = sum(i["bytes"] for i in items if i.get("current"))
    return {"preview_id": stamp, "output_dir": str(root), "applied": apply, "by_kind": by_kind,
            "can_free_gb": round(can / GB, 3), "freed_gb": round(freed / GB, 3),
            "output_gb": round(folder_size(root) / GB, 3),
            **({"current_kept_gb": round(held / GB, 3)} if held else {}),
            "items": items, "items_total": len(items),
            "kept": "报告（report.json/md/csv）、检查点页面、设计记录、后台任务记录、图、网表、日志、"
                    "checkpoints.json、parts.json、recheck*.json、efficiency.json 都不动；"
                    "当前这版设计各批次的整段记录默认也不动（current_kept_gb）",
            "note": None if apply else "这是清单，没有删任何东西；确认后用 apply=true 和本次 preview_id 清理列出的对象"}
