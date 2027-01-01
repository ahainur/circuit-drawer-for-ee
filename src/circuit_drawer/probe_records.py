"""Device-probe runs kept in the workspace, read again while the circuit, the case and the solver are the same.

``efficiency_estimate``, ``choose_parts``, ``stress_table`` and ``design_magnetics`` read every device's current and
voltage (stress_table.DeviceTrace), which a batch's record does not hold, so each call made its own switching run
from zero and threw it away.  Changing one number of the loss table, a part's name or a core material does not
change that run, yet each such call paid for it again.  A run is now kept with what made it, and a call that asks
for the same run reads it instead (``kept``):

1. the same run means the same netlist as it is run, record grid, parts and solver (run_records.key: the drawing's
   parts, the controller, the case's sources and initial state, steps and tolerances are all in the netlist), the
   same probes in the same order, the same ngspice build and the same version of the code that runs a netlist
   (run_records.runner).  Loss tables, device data, core materials, reading windows and limits are not part of
   it: they are applied to the probes after they are read, every time;
2. every file of the run is kept with its SHA-256 and checked before it is read; a file that is gone or changed
   means the run is made again;
3. the answer says whether the probes were read again or made, how long the solver took, and what changed since
   the last kept run of the same drawing when it had to be made (``Probes.about``);
4. only a run that finished is kept, and only when all kept runs together stay within ``SHARE`` of the workspace's
   disk budget: the ones used longest ago make room, and a run there is no room for is read once and not kept.
   ``cleanup_outputs`` lists them: losing one costs one more run, nothing else;
5. each run is made in a folder of its own, and every folder being written or read is held by a locked marker
   (``_Use``) from before it is checked until the reading is over.  Nothing held is dropped or replaced, however old
   it looks; the system lets a marker go when its process ends, so what a killed run left is dropped by the next.

Reading a record again never keeps a judgement: the loss sums, the stress table and the margins are computed anew.
Outside a workspace (run_budget.output_root is None) nothing is kept, as before.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from . import run_budget, run_records

FOLDER = "device-probes"            # in the workspace's output folder
KEY_FILE = "probes.json"
STATES = "device_states.dat"
WAVES = "waveforms.csv"
SAMPLES = "digital_samples.dat"     # a sampled controller's log (digital_spice)
VERSION = 1
# of the workspace's disk budget (run_budget: 40 GB by default, so 10 GB): what is kept here must not make the
# budget refuse the runs themselves
SHARE = .25
USES = ".probe-uses"                # in the output folder: a locked marker for each folder being written or read
UNFINISHED = ".tmp"
CHANGED = "上次存下的探针文件缺失或与记录的摘要不符"


class Probes:
    """One device-probe run: its folder and where it came from."""

    def __init__(self, stage: Path, *, reused: bool, seconds: float | None, sha256: dict | None = None,
                 why: list[str] | None = None, kept: bool | None = None, notes: list[str] | None = None):
        self.stage, self.reused, self.seconds = Path(stage), reused, seconds
        self.sha256, self.why, self.kept = sha256 or {}, why or [], kept
        self.notes = list(notes or [])      # what the solver had to change to get through (spice._simulate)

    @property
    def states(self) -> Path:
        return self.stage / STATES

    @property
    def waves(self) -> Path:
        return self.stage / WAVES

    def waves_sha256(self) -> str:
        return self.sha256.get(WAVES) or run_records._sha(self.waves)

    def inspect(self, deck) -> None:
        """Check the sampled controller's log of the run (digital_spice.inspect), beside the run: the check writes
        a table of its own, and a kept run's folder is not written to."""
        if not deck.digital_loop:
            return
        from .digital_spice import inspect
        with tempfile.TemporaryDirectory(prefix="cd_samples_") as folder:
            if (self.stage / SAMPLES).is_file():
                shutil.copyfile(self.stage / SAMPLES, Path(folder) / SAMPLES)
            inspect(deck.digital_loop, deck.stop, Path(folder), limit=deck.limits.get("max_control_samples", 20000))

    def about(self) -> dict:
        """What a report says of the run behind it."""
        took = None if self.seconds is None else round(self.seconds, 1)
        out = {"reused": self.reused, "solver_s": took, **({"solver_notes": self.notes} if self.notes else {})}
        if self.reused:
            out["note"] = ("电路、工况和求解设置与上次相同，直接读回上次存下的器件探针，没有重跑"
                           + (f"（那次求解用了 {took:g} 秒）" if took is not None else "")
                           + "；损耗、应力和窗口读数都按这次给的数据重新计算")
            return out
        if self.why:
            out["why"] = self.why
        if self.kept is False:
            out["kept"] = False
            out["note"] = "这次的器件探针没有存下（放不进留给它们的硬盘份额，或上一份正被别的调用读着），下次同样的电路要重跑"
        return out


def solver_lines(report: dict) -> list[str]:
    """For a report's text: what the solver had to change in the run its numbers come from."""
    return [line for note in (report.get("device_probes") or {}).get("solver_notes", []) for line in ("", note)]


def key(deck, trace, engine: str) -> dict:
    """What makes two device-probe runs the same run (see the module text, item 1)."""
    from .spice import engine_build
    return run_records.key(deck, engine, kind="device_probes", probes=list(trace.vectors.items()),
                           build=engine_build(engine), runner=run_records.runner(), version_probes=VERSION)


def _files(stage: Path) -> list[Path]:
    return sorted(p for p in stage.iterdir() if p.is_file() and p.name != KEY_FILE)


def _read(place: Path) -> dict | None:
    try:
        record = json.loads((place / KEY_FILE).read_text(encoding="utf-8"))
        return record if isinstance(record, dict) and isinstance(record.get("sha256"), dict) else None
    except (OSError, ValueError):
        return None


def _whole(place: Path, wanted: str, root: Path) -> tuple[dict | None, list[str]]:
    """The run kept in ``place`` when it is the wanted one with every byte unchanged, else why it is not."""
    if not run_budget._inside(place, root) or not (place / KEY_FILE).is_file():
        return None, []
    record = _read(place)
    try:
        if record is None or record["digest"] != wanted or run_records.digest(record["key"]) != wanted:
            return None, [CHANGED]
        files = record["sha256"]
        if not {STATES, WAVES} <= set(files) or any(Path(name).name != name for name in files):
            return None, [CHANGED]
        if any(not run_budget._inside(place / name, root) or run_records._sha(place / name) != sha
               for name, sha in files.items()):
            return None, [CHANGED]
        os.utime(place / KEY_FILE)              # used now: the last to be dropped
    except (OSError, KeyError, TypeError):
        return None, [CHANGED]
    return record, []


def _changes(folder: Path, name: str, print_: dict) -> list[str]:
    """What differs from the newest kept run of the drawing called ``name``."""
    newest = None
    for path in folder.glob("*/" + KEY_FILE):
        record = None if path.parent.name.endswith(UNFINISHED) else _read(path.parent)
        if record and record.get("circuit") == name and record.get("made", 0) > (newest or {}).get("made", -1):
            newest = record
    return [f"和上次存下的那次相比变了：{'；'.join(found)}"] if newest and (
        found := run_records.explain(newest.get("fingerprint"), print_)) else []


@contextmanager
def _gate(root: Path):
    """One call at a time says which folder it uses, drops one or puts one in place."""
    from .ai.presets import _file_lock
    uses = root / USES
    uses.mkdir(parents=True, exist_ok=True)
    if not run_budget._inside(uses, root):
        raise ValueError("器件探针的占用记录必须位于当前输出文件夹内")
    with _file_lock(uses / "gate"):
        yield uses


class _Use:
    """A folder of kept or unfinished probes held by one call until ``release`` (made inside ``_gate``)."""

    def __init__(self, uses: Path, name: str):
        self._marker = uses / f"{name}-{uuid4().hex}.use"
        self._stream = self._marker.open("x+b")
        try:
            self._stream.write(b"0")
            self._stream.flush()
            if not run_budget._try_lock(self._stream):
                raise OSError("无法锁定器件探针的占用记录")
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        stream, self._stream = self._stream, None
        if stream is None:
            return
        stream.close()
        try:
            self._marker.unlink(missing_ok=True)        # a scanner may have it open on Windows: it is removed then
        except OSError:
            pass


def _in_use(uses: Path) -> set[str]:
    """The folders some call holds now; markers whose process has ended are removed (inside ``_gate``)."""
    names = set()
    for marker in uses.glob("*.use"):
        try:
            with marker.open("r+b") as stream:
                ended = run_budget._try_lock(stream)
        except FileNotFoundError:
            continue
        except OSError:
            ended = False
        if ended:
            marker.unlink(missing_ok=True)
        else:
            names.add(marker.stem.rsplit("-", 1)[0])
    return names


def _aside(place: Path, dropped: list[Path]) -> bool:
    """Take a folder nobody holds out of the way; ``dropped`` are deleted once the gate is open again."""
    gone = place.with_name(f"{place.name.split('.')[0]}.{uuid4().hex[:8]}{UNFINISHED}")
    try:
        place.rename(gone)
    except OSError:
        return False
    dropped.append(gone)
    return True


def _room(folder: Path, need: int, busy: set[str], dropped: list[Path]) -> bool:
    """Whether ``need`` more bytes fit the share of all kept runs, dropping those used longest ago that nobody
    holds; when even that is not enough, none is dropped.  Unfinished folders nobody holds go in any case."""
    limit = SHARE * run_budget.budgets()["output_disk_gb"] * run_budget.GB
    entries = []
    for place in list(folder.iterdir()):
        try:
            if not place.is_dir() or not run_budget._inside(place, folder):
                continue
            if place.name.endswith(UNFINISHED):
                if place.name not in busy:
                    dropped.append(place)
                continue
            stamp = place / KEY_FILE
            entries.append(((stamp if stamp.is_file() else place).stat().st_mtime, str(place), place,
                            run_budget.folder_size(place)))
        except OSError:
            continue
    if need + sum(size for *_, place, size in entries if place.name in busy) > limit:
        return False
    total = need + sum(entry[3] for entry in entries)
    for *_, place, size in sorted(entries):
        if total <= limit:
            break
        if place.name not in busy and _aside(place, dropped):
            total -= size
    return total <= limit


def _publish(root: Path, stage: Path, place: Path, record: dict) -> _Use | None:
    """Put a finished run where the next call finds it, held for the caller's own reading; None when there is no
    room for it or somebody is still reading what it would replace."""
    (stage / KEY_FILE).write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    dropped: list[Path] = []
    try:
        with _gate(root) as uses:
            busy = _in_use(uses)
            if place.exists() and (place.name in busy or not _aside(place, dropped)):
                return None
            if not _room(place.parent, run_budget.folder_size(stage), busy, dropped):
                return None
            stage.rename(place)
            return _Use(uses, place.name)
    finally:
        for gone in dropped:
            shutil.rmtree(gone, ignore_errors=True)


def _reading(root: Path, place: Path) -> _Use | None:
    """Hold a kept run, before it is checked, for as long as it is read; None when there is none."""
    with _gate(root) as uses:
        return _Use(uses, place.name) if (place / KEY_FILE).is_file() else None


@contextmanager
def probed(deck, trace, engine: str, timeout: float, *, prefix: str, should_stop=None, since: float | None = None):
    """The device-probe run of ``deck``: read from the workspace when it was made before, else made and kept.

    ``since`` (time.monotonic): when the caller began, before it built the netlist; the table's ``timeout_s`` counts from
    there, else from here.  Yields Probes; its files may be read only inside the ``with``."""
    from . import spice
    ends = spice.ends_after((getattr(deck, "limits", None) or {}).get("timeout_s"), since)
    root = run_budget.output_root()
    if root is None:
        with tempfile.TemporaryDirectory(prefix=prefix) as folder:
            before, began = list(deck.notes), time.monotonic()
            spice._simulate(deck, engine, Path(folder), timeout, should_stop=should_stop, auto_timeout=True, deadline=ends)
            yield Probes(Path(folder), reused=False, seconds=time.monotonic() - began,
                         notes=[n for n in deck.notes if n not in before])
        return
    record_key = key(deck, trace, engine)
    wanted = run_records.digest(record_key)
    folder = root / FOLDER
    place = folder / wanted[:32]
    registry, held, using, stage, writing = run_records.claims(), None, None, None, None
    # the table's total wait covers the wait for another call's run too; without one that wait is up to ``timeout`` in
    # all, and the run made here has its own
    waiting = time.monotonic() + timeout if ends is None else ends
    try:
        while True:
            using = _reading(root, place)
            record, why = _whole(place, wanted, root) if using else (None, [])
            if record is not None:
                break
            if using:
                using.release()
            if held is not None:
                break
            # two calls at once for the same run: the second waits and reads what the first made
            held = registry.hold(wanted, {"stage": str(place)})
            if held is None:
                registry.wait(wanted, should_stop=should_stop, timeout=spice.time_left(waiting, timeout))
        if record is not None:
            if held is not None:
                held.release()
            deck.notes.extend(n for n in record.get("notes") or [] if n not in deck.notes)
            yield Probes(place, reused=True, seconds=record.get("seconds"), sha256=record["sha256"], kept=True,
                         notes=record.get("notes"))
            return
        try:
            fingerprint = run_records.fingerprint(deck, engine)
        except (OSError, ValueError, TypeError, AttributeError):
            fingerprint = None                  # only words the reason of a later run
        why = why or _changes(folder, trace.layout.name, fingerprint)
        with _gate(root) as uses:
            # a folder of its own: a run that is not kept is read there while the next call makes the same run again
            stage = folder / f"{place.name}.{uuid4().hex[:8]}{UNFINISHED}"
            stage.mkdir(parents=True)
            writing = _Use(uses, stage.name)
        before, began = list(deck.notes), time.monotonic()
        spice._simulate(deck, engine, stage, timeout, should_stop=should_stop, auto_timeout=True, deadline=ends)
        seconds = time.monotonic() - began
        for child in list(stage.iterdir()):
            if child.is_dir():
                shutil.rmtree(child)            # the parts of a long run, joined into the files beside them
        sha = {p.name: run_records._sha(p) for p in _files(stage)}
        notes = [n for n in deck.notes if n not in before]
        using = _publish(root, stage, place, {
            "digest": wanted, "key": record_key, "circuit": trace.layout.name, "sha256": sha,
            "seconds": round(seconds, 3), "made": time.time(), "fingerprint": fingerprint,
            "notes": notes})
        held.release()
        yield Probes(place if using else stage, reused=False, seconds=seconds, sha256=sha, why=why, kept=bool(using),
                     notes=notes)
    finally:
        if held is not None:
            held.release()
        if using:
            using.release()
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)        # this call's own; gone already when it was put in place
        if writing:
            writing.release()
