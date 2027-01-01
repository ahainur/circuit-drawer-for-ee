"""Simulations that outlast one tool call.

A bench item that needs tens of seconds of circuit time (a supercapacitor charging, a converter
settling before its ripple is read) can take ngspice an hour.  A caller that has to wait inside
one call either gives the call a short time limit and loses the run, or sits idle.  A background
job runs the same simulation in the server while the caller does other work:

1. the call returns a ``job_id`` at once;
2. ``Jobs.status`` tells how far the run is (parts finished, circuit time reached, time still
   needed) and, when it has ended, returns exactly what the foreground call would have returned;
3. the circuit's ``transient.timeout_s`` (the longest wait of a caller) does not apply: nobody is
   waiting.  A job stops at its own limit (24 hours unless the tool sets one), on ``cancel``,
   or when the server exits;
4. a run in parts keeps its finished parts as always, so a job that was stopped continues from
   them when the same call is made again, in the background or not.

Nothing about the simulation itself changes: same netlist, same steps, same judging.
"""
from __future__ import annotations

import atexit
import contextlib
import contextvars
import hashlib
import itertools
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

LIMIT_S = 24 * 3600.0     # a job without its own limit; the ceiling of transient.timeout_s as well
MAX_WAIT_S = 600.0        # one status call waits at most this long for the job to end
QUEUE_POLL_S = 0.25
ENDED = ("done", "failed", "cancelled", "interrupted")
INTERRUPTED = ("这个后台任务所在的服务已经退出，任务没有跑完。用同样的参数再调用一次原工具："
               "分段运行已跑完的段还在，会从那里接着跑")

_job: contextvars.ContextVar = contextvars.ContextVar("circuit_drawer_background_job", default=None)


def _running_limit() -> int:
    """Jobs computing at the same time; further jobs wait their turn.  Each one is an ngspice process
    that fills a core and its share of the memory bus, so more of them at once finish later, not sooner."""
    try:
        return max(1, int(os.environ.get("CIRCUIT_DRAWER_BACKGROUND_JOBS", "") or 2))
    except ValueError:
        return 2


SIM_WORKERS_ENV = "CIRCUIT_DRAWER_SIM_WORKERS"
# 12-06, 4-core cloud machine, 8 switching windows of the 12-05 supercap project's case8 (each with its twin):
# 1 side by side 1608 s, 2: 850 s, 4: 470 s; one pair took 216 s alone, 216 s two at a time, 226 s four at a time
SIM_WORKERS = 4
_sim = threading.Condition()
_sim_going: dict = {}   # side-by-side solver runs going now, by job (None: a call outside every background job)
_sim_waiting: list = [] # runs waiting for a slot: (ticket, job), in the order they asked
_sim_tickets = itertools.count()
_computing = 0          # background jobs computing now, in every workspace of this process


def sim_workers() -> int:
    """Side-by-side solver runs (two_stage's switching windows) in the whole process: CIRCUIT_DRAWER_SIM_WORKERS,
    else SIM_WORKERS, never more than the computer's cores.  1 runs them one after another."""
    try:
        n = int(os.environ.get(SIM_WORKERS_ENV, "") or SIM_WORKERS)
    except ValueError:
        n = SIM_WORKERS
    return max(1, min(n, os.cpu_count() or 1))


@contextlib.contextmanager
def sim_slot():
    """A slot for one side-by-side solver run, held while it goes.

    Never more than sim_workers() runs hold one in the whole process, however many jobs ask.  Within that,
    a job with none going comes first (in the order asked), so each job keeps moving; a job's further runs go
    only while no other background job is computing, so that job's solver keeps the cores it had before.
    With the default four slots and two jobs at most, each job's first run thus goes at once, as one after
    another did.  Ordinary runs take no slot."""
    me = _job.get()
    with _sim:
        entry = (next(_sim_tickets), me)
        _sim_waiting.append(entry)
        try:
            while not _sim_turn(entry):
                _sim.wait()
        finally:
            _sim_waiting.remove(entry)
        _sim_going[me] = _sim_going.get(me, 0) + 1
        _sim.notify_all()                       # the next in line may go too, if a slot is still free
    try:
        yield
    finally:
        with _sim:
            _sim_going[me] -= 1
            if not _sim_going[me]:
                del _sim_going[me]
            _sim.notify_all()


def _sim_rank(entry):
    """Where a waiting run stands: a job's first run before further ones, each in the order asked; None while
    it may not go at all (a further run while another background job computes)."""
    ticket, job = entry
    if not _sim_going.get(job):
        return (0, ticket)
    if _computing - (job is not None) > 0:
        return None
    return (1, ticket)


def _sim_turn(entry) -> bool:
    if sum(_sim_going.values()) >= sim_workers():
        return False
    mine = _sim_rank(entry)
    return mine is not None and all(r is None or mine <= r for r in map(_sim_rank, _sim_waiting))


def _count_computing(n: int) -> None:
    global _computing
    with _sim:
        _computing += n
        _sim.notify_all()


def remaining() -> float | None:
    """Seconds the background job of this thread may still run; None outside a background job."""
    job = _job.get()
    if job is None:
        return None
    if job.began is None:
        return max(0.0, job.limit_s)
    elapsed = max(0.0, time.monotonic() - job.began)
    return max(0.0, min(job.limit_s, job.limit_s - elapsed))


def limit() -> float | None:
    job = _job.get()
    return None if job is None else job.limit_s


def report(scope: str, **fields) -> None:
    """Note how far the work of this thread's job is; nothing outside a job.  ``scope`` names the
    level (a case of a batch, the parts of one run, another try of the solver at one part); a new note of
    an outer level drops the inner ones."""
    job = _job.get()
    if job is None:
        return
    with job.lock:
        if scope == "case":
            job.progress.pop("run", None)
        if scope != "solver":
            job.progress.pop("solver", None)
        job.progress[scope] = fields


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Job:
    def __init__(self, job_id: str, key: str, tool: str, arguments: dict, limit_s: float, estimate_s):
        self.id, self.key, self.tool, self.arguments = job_id, key, tool, arguments
        self.limit_s, self.estimate_s = limit_s, estimate_s
        self.status = "queued"
        self.queued_at, self.started_at, self.ended_at = _now(), None, None
        self.began = self.ended = None
        self.deadline = float("inf")
        self.progress: dict = {}
        self.result = self.error = None
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.finished = threading.Event()
        self.thread: threading.Thread | None = None

    def elapsed(self) -> float:
        if self.began is None:
            return 0.0
        return round((self.ended or time.monotonic()) - self.began, 1)

    def view(self, result: bool = True) -> dict:
        with self.lock:
            out = {"job_id": self.id, "tool": self.tool, "status": self.status, "queued_at": self.queued_at,
                   "started_at": self.started_at, "elapsed_s": self.elapsed()}
            if self.status in ("queued", "running"):
                if self.progress:
                    out["progress"] = json.loads(json.dumps(self.progress))
                if self.estimate_s:
                    out["estimated_s"] = round(self.estimate_s)
            else:
                out["ended_at"] = self.ended_at
                if self.error is not None:
                    out["error"] = self.error
                if result and self.result is not None:
                    out["result"] = self.result
        return out


class Jobs:
    """The background jobs of one workspace; a record of each is kept in ``folder``."""

    def __init__(self, folder: Path, explain=str):
        self.folder = Path(folder)
        self.explain = explain          # the text of a failure, as the foreground call would word it
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._slots = threading.Semaphore(_running_limit())
        self._closing = False
        atexit.register(self.shutdown)

    def start(self, tool: str, arguments: dict, work, *, limit_s: float | None = None,
              estimate_s: float | None = None, same: dict | None = None) -> dict:
        """Run ``work(should_stop)`` in the background; return the job's view at once.

        The same tool with the same arguments while its job is still queued or running returns
        that job: two runs of one circuit would fight over the same progress folder.  ``same``:
        what makes two calls the same job, when that is not the arguments as given (a batch of the
        same circuit handed in under another candidate id is the same batch).
        """
        key = hashlib.sha256(json.dumps([tool, arguments if same is None else same], sort_keys=True,
                                        ensure_ascii=False, default=str).encode()).hexdigest()
        with self._lock:
            for job in self._jobs.values():
                if job.key == key and job.status not in ENDED:
                    return {**job.view(), "note": "同样的调用已经在后台，没有再开一份；用这个 job_id 查进度"}
            job = Job(uuid4().hex[:12], key, tool, arguments, limit_s or LIMIT_S, estimate_s)
            self._jobs[job.id] = job
        self._save(job)
        job.thread = threading.Thread(target=self._run, args=(job, work), name=f"background-{job.id}", daemon=True)
        job.thread.start()
        return job.view()

    def _run(self, job: Job, work) -> None:
        from .spice import SpiceCancelled
        _job.set(job)
        held = counted = False
        try:
            while not (held := self._slots.acquire(timeout=QUEUE_POLL_S)):
                if job.stop.is_set():
                    raise SpiceCancelled("已取消，还没有开始算。")
            if job.stop.is_set():
                raise SpiceCancelled("已取消，还没有开始算。")
            with job.lock:
                job.status, job.started_at, job.began = "running", _now(), time.monotonic()
                job.deadline = job.began + job.limit_s
            self._save(job)
            _count_computing(1)
            counted = True
            result = work(job.stop.is_set)
            with job.lock:
                job.status, job.result = "done", result
        except SpiceCancelled as exc:
            with job.lock:
                if self._closing:
                    job.status, job.error = "interrupted", INTERRUPTED
                else:
                    job.status, job.error = "cancelled", str(exc).strip() or "已取消"
        except Exception as exc:                # the reason goes to the caller through status()
            with job.lock:
                job.status, job.error = "failed", self.explain(exc)
        finally:
            if counted:
                _count_computing(-1)
            if held:
                self._slots.release()
            with job.lock:
                job.ended, job.ended_at = time.monotonic(), _now()
            try:
                self._save(job)
            finally:
                job.finished.set()

    def _save(self, job: Job) -> None:
        """The record survives the server: a later session reads a finished result, or learns the job was cut off."""
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            record = {**job.view(), "arguments": job.arguments, "pid": os.getpid()}
            scratch = self.folder / f"{job.id}.json.tmp"
            scratch.write_text(json.dumps(record, ensure_ascii=False, indent=1, default=str) + "\n", encoding="utf-8")
            os.replace(scratch, self.folder / f"{job.id}.json")
        except OSError:
            pass                                # the job itself must not fail on its record

    def _stored(self, job_id: str) -> dict | None:
        if not job_id.isalnum():
            return None
        try:
            record = json.loads((self.folder / f"{job_id}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        record.pop("pid", None)
        if record.get("status") not in ENDED:
            # written by a server that is gone: its job went with it
            record.pop("progress", None)
            record.update(status="interrupted", error=INTERRUPTED)
        return record

    def status(self, job_id: str | None = None, wait_s: float = 0, cancel: bool = False) -> dict:
        """One job's state (waiting up to ``wait_s`` for it to end), or the list of jobs without an id."""
        if job_id is None:
            if cancel:
                raise ValueError("取消需要给出 job_id")
            with self._lock:
                jobs = list(self._jobs.values())
            return {"jobs": [job.view(result=False) for job in jobs],
                    "note": "只列出这次服务启动以来的后台任务；结果用 job_status(job_id) 取"}
        if type(wait_s) not in (int, float) or not 0 <= wait_s <= MAX_WAIT_S:
            raise ValueError(f"wait_s 须在 0～{MAX_WAIT_S:g} 秒之间；任务没结束就再调一次")
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            record = self._stored(job_id)
            if record is None:
                raise ValueError("没有这个后台任务；不带 job_id 调用可以列出现有任务")
            return record
        if cancel:
            job.stop.set()
            job.finished.wait(10.0)
        elif wait_s:
            job.finished.wait(wait_s)
        out = job.view()
        if out["status"] in ("queued", "running"):
            out["note"] = self._wait_note(job, out)
        return out

    @staticmethod
    def _wait_note(job: Job, view: dict) -> str:
        if view["status"] == "queued":
            return "在排队：前面的后台任务跑完后开始。可以先做别的事，过一会儿再查"
        left = (view.get("progress", {}).get("run") or {}).get("about_left_s")
        if left is None and job.estimate_s:
            left = max(0.0, job.estimate_s - view["elapsed_s"])
        text = "还在算"
        if left is not None:
            text += f"，按目前的速度大约还要 {max(1, round(left / 60))} 分钟"
        return text + f"。可以先做别的事；要等结果就用 job_status(job_id, wait_s=…)，一次最多等 {MAX_WAIT_S:g} 秒"

    def shutdown(self) -> None:
        """Stop every job when the server exits, so no ngspice process is left computing for nobody."""
        with self._lock:
            self._closing = True
            jobs = [job for job in self._jobs.values() if job.status not in ENDED]
        for job in jobs:
            job.stop.set()
        for job in jobs:
            job.finished.wait(5.0)
