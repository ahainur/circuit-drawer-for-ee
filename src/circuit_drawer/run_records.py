"""Finished runs of a batch, read again by a later batch instead of running ngspice once more.

A batch (spec_run.run) leaves each case's record in its own folder.  Judging the same circuit again, after the
judging code changed or to add the cases another batch ran, used to run every case again: the progress folder
only continues a run that was stopped, and a run that finished removes it.  A record is now kept with what made
it (``record.json``), and a batch given earlier batches' folders (``Records``) reads a record again when that is
the same:

1. the netlist as it is run (waveform_source.run_signature: its text, nodes, columns, fine window, truncation
   factor), which holds the circuit, the case's settings and its initial state;
2. the ngspice release;
3. the planned parts of the run and the instants whose states it saves;
4. for a half-step rerun of the reading windows, the instant it restarts from and the record whose saved state
   it restarts from.

A record trimmed to part of its run (run_budget.trim) is not read again: the whole run is no longer there.  One
whose windows are the whole run was only compressed, and is written out again and checked against its digest
(``packed``, ``unpack``).  Nothing is matched by a file, a candidate or a case name.

Since 2026-12-13 (roadmap 3.2: a supercapacitor run made case13 and case14 twice, with the same record
digests) the batches of one workspace share these records without being asked:

5. a run another batch is making right now is not started a second time: the workspace keeps a claim on each run
   being made (``Claims``, a locked file per digest that the operating system releases when its process ends),
   and a batch that needs the same run waits for it and then reads its record (``Records.take_or_hold``);
6. a run that had to be made says why no record served (``Records.why_not``): none of this case yet, or which
   part of the nearest record of the same case differs -- circuit parts, controller, drive, stimulus, initial
   state, steps, solver settings, record and probes, ngspice release or build, the plan, the saved instants.
   The parts are told apart by ``fingerprint``, kept beside the key; they only word the reason.  Whether a record
   is read again is still decided by the digest of the whole key and the record's own bytes;
7. a record also says which ngspice build made it, which version of the code that runs a netlist and writes
   its record (``runner``), and how long the run took (``engine``, ``runner``, ``seconds``): a record of another
   build of the same release, of another version of that code or of none it names is run again, and a batch that
   reads a record says what it saved.

Judging is never kept: a batch that reads a record judges it with the rules as they are now.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from contextvars import ContextVar
from pathlib import Path

KEY_FILE = "record.json"
RECORD = "waveforms.csv"
TRIMMED = "记录已按保留上限裁剪，不能整段重读"
UNPACKED = "压缩保存的整段记录还原后与它的运行指纹不符"
NO_ROOM = "磁盘余量不够，没有还原压缩保存的整段记录"
GONE = "记录的波形文件已不在，不能重读"
# what a batch reads of a finished run besides the record: the saved states a half-step rerun or a switching
# window restarts from, and what the run says about itself
RESTART_FILES = ("checkpoints.json", "parts.json")
KEPT = (RECORD, *RESTART_FILES, "simulation.log")

CLAIMS = ".run-claims"      # in the workspace's output folder: the runs being made now
# set while a quick screening runs (quick_screen.py): its runs are none a batch may read, so it leaves no record of
# them and claims none, and no batch waits for one of its windows to take it over
LOOKING: ContextVar[bool] = ContextVar("quick_screening", default=False)
CLAIM_POLL_S = 0.5
CLAIM_TRIES = 8             # times a claim is taken again when its file was removed under it
FINGERPRINT = 1
# how many names of one kind a reason spells out before it only counts them
NAMED = 4

# the runs of the batch being made: ("ran" | "reused", what, where)
_LEDGER: ContextVar[list | None] = ContextVar("circuit_drawer_run_ledger", default=None)


def _parts(deck) -> list[list[float]]:
    return [[p.start, p.stop, p.step, p.max_step] for p in (deck.parts or [])]


def key(deck, engine: str, *, kind: str = "run", marks=None, **more) -> dict:
    """What a run of ``deck`` is made of (see the module text)."""
    from .spice import engine_release
    from .waveform_source import run_signature
    out = {"version": 1, "kind": kind, "signature": run_signature(deck, engine), "ngspice": engine_release(engine),
           "parts": _parts(deck), "marks": sorted(float(m) for m in marks) if marks else []}
    if getattr(deck, "cycle_edges", None):
        from .cycle_record import recipe
        out["cycle_edges_v1"] = recipe(deck)
    out.update(more)
    return out


def digest(record_key: dict) -> str:
    return hashlib.sha256(json.dumps(record_key, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def state_digest(checkpoint: dict | None) -> str:
    """Identity of the actual restart, including the previous integration step."""
    if checkpoint is None:
        return digest({"from_start": True})
    return digest({"t": checkpoint["t"], "previous_s": checkpoint["previous_s"],
                   "state": sorted(checkpoint["state"].items())})


def _restart_files(stage: Path) -> dict:
    """Bind both presence and content. A new sidecar next to an old CSV is a different run."""
    return {name: _sha(stage / name) for name in RESTART_FILES if (stage / name).is_file()}


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# the modules that execute a netlist and write its record: a record made by other code than these is not read
RUNNER_FILES = ("spice.py", "long_run.py", "continuation.py", "half_step_local.py", "cycle_record.py",
                "digital_spice.py", "waveform_source.py", "two_stage.py", "model_compare.py", "runtime.py")
RUNNER_UNKNOWN = "这份记录没有记下是哪一版仿真流程做的（本功能之前的记录），不能确认和现在一致"
RUNNER_DIFFERS = "做这份记录的仿真流程代码和现在不是同一版"
_RUNNER: list[str] = []


def runner() -> str:
    """Which version of the code that runs a netlist and writes its record this is: a digest of those modules'
    source (RUNNER_FILES; line ends ignored), or the package's version where the source is not on disk (a
    frozen build).  The netlist says what was simulated and the ngspice build what solved it; this says how the
    run was driven, cut into parts, continued and recorded.  A fix there changes a record without changing the
    netlist, so a record names it, and a record made by another version is run again (``Records.find``).  The
    modules that read and judge a record are not among them: judging is done anew every time."""
    if not _RUNNER:
        digest_ = hashlib.sha256()
        try:
            for name in RUNNER_FILES:
                digest_.update(name.encode())
                digest_.update(b"\n".join((Path(__file__).with_name(name)).read_bytes().splitlines()))
            _RUNNER.append(digest_.hexdigest()[:16])
        except OSError:
            from . import __version__
            _RUNNER.append(f"v{__version__}")
    return _RUNNER[0]


def packed(stage: Path) -> Path | None:
    """The whole record of the run in ``stage``, kept compressed, when that is what is left of it.

    A record above the keep limit is replaced, once its batch is judged, by the stretches the report read
    (run_budget.trim).  Where those are every row of the record (a reading taken over the whole run), nothing
    was dropped: the compressed file is the record, and ``unpack`` writes it out again."""
    stage = Path(stage)
    try:
        about = json.loads((stage / "waveforms.trimmed.json").read_text(encoding="utf-8"))
        file = stage / about["windows_file"]
        if (about.get("removed") == RECORD and type(about["rows"]) is int and about["rows"] > 0
                and about["window_rows"] == about["rows"] and file.is_file()):
            return file
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _room(folder: Path, source: Path) -> bool:
    """Whether the disk holds the record of ``source`` written out again and still keeps the reserve a run must
    leave (run_budget.budgets)."""
    from .run_budget import GB, budgets
    try:
        size = json.loads((source / "waveforms.trimmed.json").read_text(encoding="utf-8"))["removed_bytes"]
        return shutil.disk_usage(folder).free - size >= budgets()["reserve_gb"] * GB
    except (OSError, ValueError, KeyError, TypeError):
        return True


def unpack(source: Path, target: Path, sha: str) -> bool:
    """Write a packed record out as ``target``; True only when it is byte for byte the record the run wrote
    (``sha``: the digest its record.json holds).  Anything else leaves no file."""
    import gzip
    import zlib
    scratch = target.with_name(target.name + ".unpack")
    digest_ = hashlib.sha256()
    try:
        with gzip.open(source, "rb") as stream, scratch.open("wb") as out:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest_.update(block)
                out.write(block)
        if digest_.hexdigest() != sha:
            return False
        os.replace(scratch, target)
        return True
    except (OSError, EOFError, zlib.error):
        return False
    finally:
        scratch.unlink(missing_ok=True)


# ---- what a signature is made of, part by part -----------------------------------
def _short(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


_IC = re.compile(r"(?i)\s+ic\s*=\s*(\S+)")
# lines of the control script that write the record, not the circuit's behaviour
_RECORD_SCRIPT = re.compile(r"(?i)^(let\s+cd_probe_|wrdata\b|set\s+(wr_|numdgt)|linearize\b)")


def fingerprint(deck, engine: str | None = None) -> dict:
    """The parts of a run's signature (waveform_source.run_signature), each with its own short digest.

    The same executable lines the signature is taken from, one digest a line under the line's name (an element's
    name, a .model's, a dot command), an element's ``ic=`` apart from the rest of its line; the control script
    in two parts (what writes the record, and the rest: a sampled controller runs there); the probes' nodes,
    the record's columns, the fine window and the reading segment's truncation factor.  ``names`` gives the
    drawing's name of a netlist element.  A later batch that has to make the run again names what differs
    (``explain``); nothing here decides whether a record is read again."""
    from .digital_spice import trace_columns
    from .spice import as_run, read_trtol_as_run
    lines: dict[str, str] = {}
    texts: dict[str, list[str]] = {}
    initial: dict[str, str] = {}
    script: list[str] = []
    record: list[str] = []
    inside, last = False, None
    for line in as_run(deck.text, engine).splitlines()[1:]:
        text = line.strip()
        if not text or text.startswith("*"):
            continue
        low = text.lower()
        if low == ".control":
            inside = True
            continue
        if low == ".endc":
            inside = False
            continue
        if inside:
            (record if _RECORD_SCRIPT.match(text) else script).append(text)
            continue
        if text.startswith("+") and last is not None:
            texts[last].append(text)                # a continued line belongs to the one before
            continue
        words = text.split()
        label = " ".join(words[:2]) if low.startswith(".model") and len(words) > 1 else words[0]
        if label in texts:                          # a dot command given twice (.save, .options)
            label = next(f"{label}#{n}" for n in range(2, 10_000) if f"{label}#{n}" not in texts)
        texts[label] = [text]
        last = label
    for label, parts in texts.items():
        body = " ".join(parts)
        if not label.startswith(".") and (found := _IC.search(body)):
            initial[label] = found[1]
            body = _IC.sub("", body)
        lines[label] = _short(body)
    names = {netlist: drawn for drawn, netlist in (getattr(deck, "element_names", None) or {}).items()}
    return {"v": FINGERPRINT, "lines": lines, "initial": initial, "script": _short(script), "record": _short(record),
            "pins": _short(deck.pin_nodes), "columns": _short(deck.columns),
            "digital": _short(trace_columns(deck.digital_loop) if deck.digital_loop else []),
            "fine": _short({"fine": deck.fine}), "read_trtol": read_trtol_as_run(deck, engine), "names": names,
            **({"read_from": deck.read_from} if deck.read_trtol and deck.read_from != deck.read_from_plan else {})}


# the kinds a reason sorts differing netlist lines into, in the order it names them
GROUPS = (("circuit", "电路元件"), ("controller", "控制器"), ("drive", "驱动与开关时序"), ("stimulus", "激励与负载时序"),
          ("initial", "初态"), ("step", "步长与时长"), ("solver", "求解器设置"), ("record", "记录与测点"))
_CONTROLLER = re.compile(r"(?i)^.?(cl_|feedback)")
_DRIVE = re.compile(r"(?i)^.?(ctl_|duty_|dref_)")
_METER = re.compile(r"(?i)^vmeasure_")      # the 0 V source a current probe reads through


def _group(label: str, names: dict) -> str:
    """Which kind of thing a netlist line is (see GROUPS).  Only words a reason: a wrong guess here names the
    wrong kind, it cannot make a different run pass for the same one."""
    low = label.lower()
    if low.startswith(".tran"):
        return "step"
    if low.startswith((".option", ".temp")):
        return "solver"
    if low.startswith((".ic", ".nodeset")):
        return "initial"
    if low.startswith((".save", ".print", ".probe")):
        return "record"
    name = label.split()[-1] if low.startswith(".model") else label
    if _CONTROLLER.match(name):
        return "controller"
    if _DRIVE.match(name):
        return "drive"
    owner = name if name in names else name.rsplit("_", 1)[-1]
    if owner in names and owner[:1].upper() in ("V", "I"):
        # a drawn voltage or current source (the input, the load), or a helper line named after one: the
        # timetable a load step is written as (Vset_I14)
        return "stimulus"
    return "circuit"


def _drawn(label: str, names: dict) -> str:
    """The drawing's name of the part a netlist line belongs to: the line's own element, or the element a helper
    line is named after (Rduty_S7, .model ms_S2); the netlist name itself when neither is drawn."""
    name = label.split()[-1] if label.lower().startswith(".model") else label
    name = name.split("#")[0]
    if name in names:
        return names[name]
    tail = name.rsplit("_", 1)[-1]
    return names.get(tail, name)


def _listed(found: list[str]) -> str:
    unique = list(dict.fromkeys(found))
    return "、".join(unique[:NAMED]) + (f" 等 {len(unique)} 处" if len(unique) > NAMED else "")


def explain(before: dict | None, now: dict | None) -> list[str]:
    """What differs between two fingerprints, kind by kind, in words; empty when either is missing.

    A current probe put on a part or taken off it moves the part onto the probe's 0 V source, so the part's own
    line differs too: that is named once, as the probe."""
    if not isinstance(before, dict) or not isinstance(now, dict) or before.get("v") != now.get("v"):
        return []
    names = {**(before.get("names") or {}), **(now.get("names") or {})}
    found: dict[str, list[str]] = {}
    old, new = before.get("lines") or {}, now.get("lines") or {}
    probed = {_METER.sub("", label) for label in set(old) ^ set(new) if _METER.match(label)}
    for label in sorted(set(old) | set(new)):
        if old.get(label) == new.get(label) or label in probed:
            continue
        if _METER.match(label):
            found.setdefault("record", []).append(f"{_drawn(_METER.sub('', label), names)} 的电流测点")
        else:
            found.setdefault(_group(label, names), []).append(_drawn(label, names))
    old, new = before.get("initial") or {}, now.get("initial") or {}
    for label in sorted(set(old) | set(new)):
        if old.get(label) != new.get(label):
            found.setdefault("initial", []).append(_drawn(label, names))
    if before.get("script") != now.get("script"):
        found.setdefault("controller", []).append("控制脚本")
    if before.get("digital") != now.get("digital"):
        found.setdefault("controller", []).append("采样控制器的记录量")
    for part, what in (("record", "记录脚本"), ("pins", "测点节点"), ("columns", "记录的通道")):
        if before.get(part) != now.get(part):
            found.setdefault("record", []).append(what)
    if any(before.get(k) != now.get(k) for k in ("fine", "read_trtol", "read_from")):
        found.setdefault("step", []).append("细记录窗")
    return [f"{title}（{_listed(found[kind])}）" for kind, title in GROUPS if found.get(kind)]


def differs(before: dict, now: dict, before_print: dict | None = None, now_print: dict | None = None) -> list[str]:
    """Why a record made of the key ``before`` does not serve a run of the key ``now``."""
    out = []
    if before.get("ngspice") != now.get("ngspice"):
        out.append(f"ngspice 版本不同（记录 {before.get('ngspice')}，现在 {now.get('ngspice')}）")
    if before.get("signature") != now.get("signature"):
        parts = explain(before_print, now_print)
        out.append("网表不同：" + "；".join(parts) if parts else
                   "网表不同（这份记录没有分项指纹，说不出是哪一处）")
    if before.get("parts") != now.get("parts"):
        out.append("分段和步长的安排不同")
    if before.get("marks") != now.get("marks"):
        out.append("保存电路状态的时刻不同")
    if before.get("cycle_edges_v1") != now.get("cycle_edges_v1"):
        out.append("周期边沿的记录方式不同")
    if before.get("parent") != now.get("parent"):
        out.append("它续跑的那份整段记录已经是另一份")
    for name, what in (("plan", "半步长复算的分段"), ("state_from_s", "续跑的起点"), ("whole", "复算范围")):
        if before.get(name) != now.get(name) and before.get("parent") == now.get("parent"):
            out.append(what + "不同")
    rest = set(before) ^ set(now) | {k for k in set(before) & set(now) if before[k] != now[k]}
    if not out and rest:
        out.append("运行指纹的 " + "、".join(sorted(rest)) + " 不同")
    return out


def engine_identity(engine: str) -> dict:
    """The ngspice that makes a run: its release and the build that says so (spice.engine_build)."""
    from .spice import engine_build, engine_release
    return {"release": engine_release(engine), "build": engine_build(engine)}


def what_of(stage: Path, kind: str | None = None) -> str:
    """The name a batch gives the run in ``stage``: its case, " half_step" after it for the rerun."""
    stage = Path(stage)
    return f"{stage.parent.name} half_step" if stage.name == "half_step" else stage.name


def write(stage: Path, record_key: dict, notes: list[str], *, deck=None, engine: str | None = None,
          seconds: float | None = None, what: str | None = None) -> None:
    """After a run: what made the record in ``stage``, the record's digest and the notes the run added.

    With ``deck`` and ``engine`` also the signature's parts (fingerprint) and the ngspice build; ``seconds``:
    how long the run took; ``what``: the batch's name for it."""
    if LOOKING.get():
        return
    record = {"key": record_key, "digest": digest(record_key), "sha256": _sha(stage / RECORD), "notes": notes,
              "what": what or what_of(stage), "runner": runner(), "restart_files": _restart_files(stage)}
    if seconds is not None:
        record["seconds"] = round(float(seconds), 3)
    if deck is not None and engine:
        from . import run_budget
        try:
            record["engine"] = engine_identity(engine)
            record["fingerprint"] = fingerprint(deck, engine)
            record["shape"] = run_budget.shape(deck)
            if "parts" in record_key:
                record["stretches"] = run_budget.stretches(deck, record_key["parts"])
        except (OSError, ValueError, TypeError, AttributeError):
            pass                                    # the record is still whole: only its reasons are shorter
    (stage / KEY_FILE).write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def seconds_of(stage: Path, record: dict | None = None) -> float | None:
    """How long the run in ``stage`` took: what its record says, else the parts' own times (parts.json)."""
    if record is None:
        try:
            record = json.loads((Path(stage) / KEY_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = {}
    if type(record.get("seconds")) in (int, float):
        return float(record["seconds"])
    try:
        parts = json.loads((Path(stage) / "parts.json").read_text(encoding="utf-8"))
        took = [p.get("elapsed_s") for p in parts]
        return float(sum(took)) if took and all(type(t) in (int, float) for t in took) else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def steps_of(stage: Path, deck) -> tuple[float, float] | None:
    """The integration steps of the run in ``stage`` as its plan counts them (run_budget.stretches), None unless it
    was the circuit of ``deck`` solved the same way (run_budget.shape): only then does its time say how long the
    deck will take."""
    from . import run_budget
    try:
        record = json.loads((Path(stage) / KEY_FILE).read_text(encoding="utf-8"))
        if record["shape"] != run_budget.shape(deck):
            return None
        first, later = record["stretches"]
        return (float(first), float(later)) if first + later > 0 else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def stage_digest(stage: Path) -> str | None:
    """The digest of the record in ``stage`` (made there or read again), None without one."""
    try:
        return json.loads((stage / KEY_FILE).read_text(encoding="utf-8"))["digest"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _link(source: Path, target: Path) -> None:
    """A large record shares its disk with the batch it came from (a hard link); every other file is copied, so
    that nothing written later in the new folder reaches the old one.  A record is never written in place: a
    run publishes its record through spice.waveform_output after writing it in full."""
    target.unlink(missing_ok=True)
    if source.suffix == ".csv":
        try:
            os.link(source, target)
            return
        except OSError:
            pass
    shutil.copy2(source, target)


def note(state: str, what: str, where: Path | str, **more) -> None:
    """A run of the batch being made: ``state`` "ran" or "reused"; ``more`` what else its report says of it
    (why it had to run, how long it took, what reading it again saved, that it waited for another batch)."""
    ledger = _LEDGER.get()
    if ledger is not None:
        ledger.append({"record": state, "what": what, "where": str(where),
                       **{k: v for k, v in more.items() if v not in (None, "", [])}})


class ledger:
    """The runs a batch made and read again, for its report (``with ledger() as runs``)."""

    def __enter__(self) -> list:
        from . import window_cache
        self._windows = window_cache._OFFERS.set({})
        self.runs: list = []
        self._token = _LEDGER.set(self.runs)
        return self.runs

    def __exit__(self, *exc) -> None:
        from . import window_cache
        window_cache._OFFERS.reset(self._windows)
        _LEDGER.reset(self._token)


class Claims:
    """The runs being made now in one workspace, by the digest of their key.

    Whoever makes a run holds a locked file named after its digest in ``folder`` (the operating system drops
    the lock when the process ends, however it ends); beside it a note says where the record will be.  A second
    caller that needs the same run does not start it: it waits until the lock is free and then looks for the
    record."""

    def __init__(self, folder: Path | str):
        self.folder = Path(folder)

    def _paths(self, digest_: str) -> tuple[Path, Path]:
        return self.folder / f"{digest_}.claim", self.folder / f"{digest_}.json"

    def made(self, digest_: str) -> Path | None:
        """Where a run of this digest was finished, when whoever made it left word (Held.release)."""
        try:
            found = json.loads((self.folder / f"{digest_}.done").read_text(encoding="utf-8"))
            return Path(found["stage"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def hold(self, digest_: str, info: dict | None = None) -> "Held | None":
        """Claim the run; None while someone else is making it."""
        from .run_budget import _try_lock
        lock, about = self._paths(digest_)
        for _ in range(CLAIM_TRIES):
            try:
                self.folder.mkdir(parents=True, exist_ok=True)
                stream = lock.open("a+b")
            except OSError:
                return Held(None, lock, about)      # a folder that cannot hold claims: run as before
            try:
                if stream.seek(0, 2) == 0:
                    stream.write(b"0")
                    stream.flush()
                if not _try_lock(stream):
                    stream.close()
                    return None
                # whoever held it before removes the file as it lets go: a lock on a file that is no longer
                # the one of this name excludes nobody, so take the file of this name again
                if os.path.samestat(os.fstat(stream.fileno()), os.stat(lock)):
                    break
            except OSError:
                pass
            except BaseException:
                stream.close()
                raise
            stream.close()
        else:
            return Held(None, lock, about)
        try:
            scratch = about.with_suffix(".json.tmp")
            scratch.write_text(json.dumps({"pid": os.getpid(), "since": time.time(), **(info or {})},
                                          ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(scratch, about)
        except OSError:
            pass
        except BaseException:
            stream.close()
            raise
        return Held(stream, lock, about)

    def holder(self, digest_: str) -> dict:
        try:
            found = json.loads(self._paths(digest_)[1].read_text(encoding="utf-8"))
            return found if isinstance(found, dict) else {}
        except (OSError, ValueError):
            return {}

    def busy(self, digest_: str) -> bool:
        """Whether someone is making the run right now."""
        from .run_budget import _try_lock
        lock = self._paths(digest_)[0]
        try:
            with lock.open("r+b") as stream:
                return not _try_lock(stream)
        except OSError:
            return False

    def wait(self, digest_: str, *, should_stop=None, timeout: float | None = None) -> dict:
        """Wait until nobody is making the run any more; returns what its maker said of it.

        ``should_stop`` and ``timeout`` end the wait as they end a run: cancelled, or out of time."""
        from .spice import SpiceCancelled, SpiceTimeout
        began = time.monotonic()
        about = self.holder(digest_)
        while self.busy(digest_):
            if should_stop is not None and should_stop():
                raise SpiceCancelled("已取消：正在等另一个任务跑同一段仿真。")
            if timeout is not None and time.monotonic() - began > timeout:
                where = f"（{about['stage']}）" if about.get("stage") else ""
                raise SpiceTimeout(f"同一段仿真正由另一个任务在跑{where}，等了 {timeout:g} 秒还没跑完。"
                                   "它跑完后再提交这个工况，会直接读它的记录，不会重跑")
            about = self.holder(digest_) or about
            time.sleep(CLAIM_POLL_S)
        return about


class Held:
    """A claim on a run, until ``release`` (Claims.hold)."""

    def __init__(self, stream, lock: Path, about: Path):
        self._stream, self._lock, self._about = stream, lock, about

    def release(self, made: Path | None = None) -> None:
        """Give the run up.  ``made``: the folder its finished record is in; whoever needs the same run later
        finds it there at once, without looking through the workspace again."""
        stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            if made is not None:
                scratch = self._about.with_suffix(".done.tmp")
                scratch.write_text(json.dumps({"stage": str(made)}, ensure_ascii=False) + "\n", encoding="utf-8")
                os.replace(scratch, self._about.with_suffix(".done"))
            self._about.unlink(missing_ok=True)
        except OSError:
            pass
        stream.close()
        try:
            self._lock.unlink(missing_ok=True)      # a waiter may hold it open on Windows: it is reused then
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def claims() -> Claims | None:
    """The claims of the workspace this thread works in (run_budget.output_root), None outside one and for a
    quick screening."""
    from .run_budget import output_root
    root = output_root()
    return Claims(Path(root) / CLAIMS) if root is not None and not LOOKING.get() else None


class Records:
    """The finished runs kept in ``folders`` (earlier batches' output folders), by what made them.

    ``root``: a workspace's output folder; every batch folder in it (``cases-*``) counts, also one that appears
    later (``refresh``), and the runs being made there now are waited for (``take_or_hold``)."""

    def __init__(self, folders=None, *, root: Path | str | None = None):
        self.folders = [Path(f) for f in folders or []]
        self.root = Path(root) if root is not None else None
        self.claims = Claims(self.root / CLAIMS) if self.root is not None else None
        self._index: dict[str, list[Path]] | None = None
        self._named: dict[str, list[Path]] = {}
        self._extra: list[Path] = []
        self._unreadable: set[Path] = set()         # packed records that did not come out as they went in
        self.refused: list[dict] = []

    def _scan(self) -> dict[str, list[Path]]:
        if self._index is None:
            self._index, self._named = {}, {}
            paths = [path for folder in self.folders if folder.is_dir() for path in sorted(folder.rglob(KEY_FILE))]
            if self.root is not None and self.root.is_dir():
                # a batch keeps a case's record in its own folder and the half-step rerun's one below: no need to
                # walk the parts and windows of every batch of the workspace
                for folder in sorted(self.root.glob("cases-*")):
                    if folder.is_dir() and folder not in self.folders:
                        paths += sorted(folder.glob("*/" + KEY_FILE)) + sorted(folder.glob("*/half_step/" + KEY_FILE))
            paths += [stage / KEY_FILE for stage in self._extra]
            for path in dict.fromkeys(paths):
                self._file(path)
        return self._index

    def _file(self, path: Path) -> None:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            found = self._index.setdefault(record["digest"], [])
            if path.parent not in found:
                found.append(path.parent)
            name = record.get("what") or what_of(path.parent)
            named = self._named.setdefault(f"{record['key'].get('kind')}:{name}", [])
            if path.parent not in named:
                named.append(path.parent)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    def refresh(self) -> None:
        """Look at the folders again: other batches finish runs while this one works."""
        self._index = None

    def add(self, stage: Path) -> None:
        """A run just finished in ``stage`` (by this batch, or by the one this batch waited for)."""
        stage = Path(stage)
        if stage not in self._extra:
            self._extra.append(stage)
        if self._index is not None:
            self._file(stage / KEY_FILE)

    def _refuse(self, where: Path, why: str) -> None:
        entry = {"where": str(where), "why": why}
        if entry not in self.refused:
            self.refused.append(entry)

    def find(self, record_key: dict, stage: Path | None = None, engine: str | None = None, *,
             preview: bool = False) -> tuple[Path, dict] | None:
        """A finished run made of ``record_key`` and still whole: (its folder, its record).  Nothing is copied.

        A record made by another version of the code that runs a netlist (``runner``), or by none it names, is
        not read.  ``engine``: the ngspice that would make the run now; a record that names another build of the
        same release is not read.  A record kept whole in
        compressed form (``packed``) counts: ``take`` writes it out and checks its bytes then."""
        wanted = digest(record_key)
        build = None
        if engine:
            from .spice import engine_build
            build = engine_build(engine)
        for source in self._scan().get(wanted, []):
            if (stage is not None and source.resolve() == Path(stage).resolve()) or source in self._unreadable:
                continue
            try:
                record = json.loads((source / KEY_FILE).read_text(encoding="utf-8"))
                csv = source / RECORD
                whole = csv.is_file()
                if not whole and packed(source) is None:
                    self._refuse(source, TRIMMED if (source / "waveforms.trimmed.json").is_file() else GONE)
                    continue
                if record.get("runner") != runner():
                    self._refuse(source, RUNNER_DIFFERS if record.get("runner") else RUNNER_UNKNOWN)
                    continue
                made_by = (record.get("engine") or {}).get("build")
                if build and made_by and made_by != build:
                    self._refuse(source, "ngspice 版本号相同但不是同一个构建")
                    continue
                if record.get("restart_files") != _restart_files(source):
                    self._refuse(source, "续跑状态或分段记录与原始仿真不符")
                    continue
                # Preview is provisional. Only take() needs the CSV, including packed bytes on unpack.
                if record.get("key") != record_key or (whole and not preview and _sha(csv) != record.get("sha256")):
                    self._refuse(source, "记录与它的运行指纹不符")
                    continue
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            return source, record
        return None

    def take(self, record_key: dict, stage: Path, deck=None, engine: str | None = None) -> Path | None:
        """Put a finished run made of ``record_key`` into ``stage`` (hard links where the disk allows) and return
        the folder it came from; None when there is none to read again."""
        while True:
            found = self.find(record_key, stage, engine)
            if found is None:
                return None
            source, record = found
            Path(stage).mkdir(parents=True, exist_ok=True)
            if (source / RECORD).is_file():
                break
            # kept whole but compressed: written out again, and read only when it is the bytes the run wrote
            file = packed(source)
            if file is not None and not _room(Path(stage), source):
                self._unreadable.add(source)
                self._refuse(source, NO_ROOM)
                continue
            if file is not None and unpack(file, Path(stage) / RECORD, record.get("sha256")):
                break
            self._unreadable.add(source)
            self._refuse(source, UNPACKED)
        for name in KEPT:
            if (source / name).is_file():
                _link(source / name, Path(stage) / name)
            elif name in RESTART_FILES:
                (Path(stage) / name).unlink(missing_ok=True)
        # A concurrent writer may have replaced a sidecar since find(). Never resume from that copy.
        if _restart_files(Path(stage)) != record["restart_files"]:
            self._refuse(source, "复制期间续跑状态或分段记录变更")
            self._unreadable.add(source)
            for name in KEPT:
                (Path(stage) / name).unlink(missing_ok=True)
            return None
        (Path(stage) / KEY_FILE).write_text(json.dumps({**record, "from": str(source)}, ensure_ascii=False,
                                                       indent=1) + "\n", encoding="utf-8")
        if deck is not None:
            deck.notes.extend(n for n in record.get("notes") or [] if n not in deck.notes)
        return source

    def take_or_hold(self, record_key: dict, stage: Path, deck=None, engine: str | None = None, *,
                     should_stop=None, timeout: float | None = None) -> tuple[Path | None, Held | None, bool]:
        """``take``; when there is no record yet, claim the run for the caller to make.

        Returns (the folder the record came from or None, the claim to release once the run is made and written
        or None, whether the record was waited for).  While another batch of the workspace is making the same
        run, waits for it (``should_stop`` and ``timeout`` end the wait) and reads its record; when that run did
        not finish, the caller makes it.  ``timeout``: the longest wait in all, when several batches are waited for."""
        waited = False
        ends = None if timeout is None else time.monotonic() + timeout
        wanted = digest(record_key)

        def look():
            source = self.take(record_key, stage, deck, engine)
            if source is None and self.claims is not None and (made := self.claims.made(wanted)) is not None:
                # finished by another batch since this one looked through the workspace
                self.add(made)
                source = self.take(record_key, stage, deck, engine)
            return source

        while True:
            source = look()
            if source is not None or self.claims is None:
                return source, None, waited
            held = self.claims.hold(wanted, {"stage": str(stage)})
            if held is not None:
                source = look()                     # a run can finish between the look and the claim
                if source is not None:
                    held.release()
                    return source, None, waited
                return None, held, waited
            about = self.claims.wait(wanted, should_stop=should_stop,
                                     timeout=None if ends is None else max(0.0, ends - time.monotonic()))
            waited = True
            if about.get("stage"):
                self.add(Path(about["stage"]))

    def nearest(self, kind: str, what: str, stage: Path | None = None) -> tuple[Path, dict] | None:
        """The newest record of the run a batch calls ``what`` (a case, its half-step rerun), whatever made it."""
        self._scan()
        best = None
        for source in self._named.get(f"{kind}:{what}", []):
            if stage is not None and source.resolve() == Path(stage).resolve():
                continue
            try:
                stamp = (source / KEY_FILE).stat().st_mtime
                if best is None or stamp > best[0]:
                    best = (stamp, source)
            except OSError:
                continue
        if best is None:
            return None
        try:
            return best[1], json.loads((best[1] / KEY_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def why_not(self, record_key: dict, what: str, stage: Path | None = None, deck=None,
                engine: str | None = None) -> dict:
        """Why no record serves the run ``what`` made of ``record_key``: {"why": words, "nearest": folder?}.

        Compared with the newest record of the same case: what differs between the two keys, the netlist part by
        part where both have a fingerprint.  A record of the very key that could not be read says why it could
        not (trimmed, changed on disk, another ngspice build)."""
        wanted = digest(record_key)
        refused = [r for r in self.refused if Path(r["where"]) in self._scan().get(wanted, [])]
        if refused:
            return {"why": refused[-1]["why"], "nearest": refused[-1]["where"]}
        found = self.nearest(record_key.get("kind", "run"), what, stage)
        if found is None:
            return {"why": "这个工况此前没有记录" if "half_step" not in what else "这个工况的半步长复算此前没有记录"}
        source, record = found
        now_print = None
        if deck is not None:
            try:
                now_print = fingerprint(deck, engine)
            except (OSError, ValueError, TypeError, AttributeError):
                now_print = None
        reasons = differs(record.get("key") or {}, record_key, record.get("fingerprint"), now_print)
        return {"why": "；".join(reasons) if reasons else "最近一份记录不能读（文件不在或不完整）",
                "nearest": str(source)}

    def take_segments(self, source: Path, stage: Path, engine: str) -> list[str]:
        """The switching windows made on an averaged record read again (two_stage.py): each one of the same
        record (model_compare's base_sha256), made by the same ngspice release and still whole.  The current
        switching netlist is checked by model_compare.find after the new batch writes its circuit context."""
        from .model_compare import CompareError, FOLDER, RECORD as SEGMENT, read_segment_record
        from .spice import engine_release
        try:
            sha = json.loads((Path(source) / RECORD).with_suffix(".csv.source.json").read_text(encoding="utf-8"))["sha256"]
        except (OSError, ValueError, KeyError, TypeError):
            return []
        release, taken = engine_release(engine), []
        for record_path in sorted((Path(source) / FOLDER).glob("*/" + SEGMENT)):
            try:
                record = read_segment_record(record_path)
            except CompareError as exc:
                self.refused.append({"where": str(record_path.parent), "why": str(exc)})
                continue
            folder = record_path.parent
            if (record.get("base_sha256") != sha or record.get("ngspice") != release
                    or not record.get("signature") or not record.get("sha256")):
                continue
            if not (folder / record.get("csv", "")).is_file():
                from . import window_cache
                if window_cache.offer(folder, Path(stage) / FOLDER / folder.name, record):
                    continue
                self.refused.append({"where": str(folder), "why": "开关短窗记录已按保留上限裁剪到窗内，不能原样重读"})
                continue
            try:
                if _sha(folder / record["csv"]) != record["sha256"]:
                    self.refused.append({"where": str(folder), "why": "开关短窗记录与它的运行指纹不符"})
                    continue
            except OSError:
                continue
            target = Path(stage) / FOLDER / folder.name
            target.mkdir(parents=True, exist_ok=True)
            for item in folder.iterdir():
                if item.is_file() and not item.name.endswith(".svg"):
                    _link(item, target / item.name)
            taken.append(folder.name)
        return taken
