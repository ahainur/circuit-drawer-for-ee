"""One structured record for every case a batch simulates: circuit, design values, condition, readings, verdicts.

Why.  What one simulation says is spread over the run's ``record.json`` (solver, runner, netlist digest, time),
the batch's ``report.json`` (readings and verdicts), the design log and the results page.  No single line holds
"this circuit with these values under this condition read this and was judged so", which is the line a data
set needs.  A batch (spec_run.run) now appends that line for each of its cases, finished or not, to a JSON
Lines file.  Waveforms are not kept as data: a 60 ms switching record is 35 to 70 MB, a line a few kB.

Rules (record format of 2026-12-16):

1. Copy, never compute.  Readings and verdicts are the values the reading and judging code gave
   (spec_run, design_margin); nothing here measures a waveform or judges a limit.
2. Identities are the existing ones: result_validity.physical (what the circuit is), design_flow.fingerprint
   (its design values), run_records (which run), connection_baseline.describe (devices and nets).
3. Design values and operating condition are kept apart, split as design_flow.fingerprint splits them.
4. Failed and unfinished cases are recorded too, with what stopped them and no invented reading.
5. Lines are only appended.  A correction is a new line naming the one it replaces (``supersedes``).
6. No absolute path, user name or design number goes in a line.

A line alone cannot be simulated again (the controller's diagram is not in it), so the batch's resolved
circuit table and its spec are kept once each beside the lines, named by their content digest
(``sources/``); ``replay`` runs a line's case again from them and compares the readings.

Scope.  Cases of spec_run.run only (MCP run_design_cases, the ``spec-run`` command).  A single simulation
without a spec, an efficiency estimate and an external solver's run leave no line.  ``circuit.topology`` stays
empty until a recogniser fills it; nothing is guessed from a part's name.  ``theory`` holds only what the
caller hands in.

Where.  ``<store>/YYYY-MM.jsonl`` and ``<store>/sources/``; the store is ``<batch folder>/sim-records`` unless
the caller names one (a workspace keeps one for all its batches).  ``CIRCUIT_DRAWER_SIM_RECORDS=off`` writes
nothing.  ``python -m circuit_drawer.sim_records collect|replay|check`` reads them.
"""
from __future__ import annotations

import copy
import gzip
import hashlib
import json
import os
import re
import tempfile
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "sim-record/0.1"
FOLDER = "sim-records"
SOURCES = "sources"
ERROR_FILE = "sim-records.error.json"
MONTH_FILE = re.compile(r"\d{4}-\d{2}\.jsonl")
CASE_NAMES = ("name", "spec_conditions")
# of an indicator's definition: words for a reader and the name of its condition, not how it is judged
NOT_A_RULE = ("note", "text", "condition")
ENV_STORE = "CIRCUIT_DRAWER_SIM_RECORDS"
ENV_ORIGIN = "CIRCUIT_DRAWER_RUN_ORIGIN"
OFF = ("off", "0", "false", "no")
# what a batch was made for.  A data set takes "design" and "sweep" only unless asked: the exam (the three
# contest problems and the fixed project used as regression), weekly and blind runs must stay unseen by
# anything trained (project rule: blind independence), and a test's or a replay's lines are not data.
ORIGINS = ("design", "sweep", "exam", "weekly", "blind", "replay", "test")
TRAINABLE = ("design", "sweep")
# what a model must never be given as an input: results, costs and whatever names a batch or a line
NOT_INPUTS = ("id", "pair", "group", "row", "judged", "written_utc", "origin", "solver.run_key", "readings",
              "verdicts", "checks", "cost", "waveform", "supersedes", "source")
# the modules that read a record and judge it (run_records.RUNNER_FILES are the ones that make it): a line says
# which version of them gave its readings and verdicts, so a rule change can judge again without running again
GRADER_FILES = ("spec_run.py", "design_spec.py", "spec_evidence.py", "waveform_readout.py", "step_check.py",
                "design_margin.py", "bench_items.py", "evidence.py", "wave_columns.py",
                "two_stage.py", "half_step_local.py")
TEXT_MAX = 400              # characters kept of a note, a basis or an error
LACKS_MAX = 6               # missing measuring conditions a reading lists
LOCK_WAIT_S = 30.0          # how long an append waits for another process's append
LOCK_POLL_S = 0.02
REPLAY_RTOL = 1e-9          # a replayed reading within this of the kept one is the same reading
_GRADER: list[str] = []
_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|/(?:home|Users|tmp|mnt|var|root)/)[^\s\"'，。；）)]*")


class RecordError(ValueError):
    """A line that cannot be made, read or replayed."""


# ---------------------------------------------------------------- digests and text
def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value) -> str:
    return hashlib.sha256(_json(_plain(value)).encode()).hexdigest()


def _number(value) -> float | None:
    """A number, or a string with an engineering suffix ("20m"), as a float; anything else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    from .design_page import number
    return number(value)


def _normal(value):
    """The same value however it was written: "20m", 0.02 and 2e-2 are one number."""
    if isinstance(value, dict):
        return {str(k): _normal(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normal(v) for v in value]
    parsed = _number(value)
    return value if parsed is None else parsed


def _plain(value):
    """JSON-able copy: non-finite floats become None, unknown objects their text."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(v) for v in (sorted(value, key=str) if isinstance(value, (set, frozenset)) else value)]
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    if value is None or isinstance(value, (bool, int, str)):
        return value
    return str(value)


def _scrubber(*roots):
    """Text without this machine's folders: the known roots by name, any other absolute path by a tag."""
    found = []
    for tag, root in roots:
        if root:
            try:
                path = Path(root).resolve()
            except OSError:
                continue
            found.extend({(str(path), tag), (path.as_posix(), tag)})
    found.sort(key=lambda item: -len(item[0]))

    def scrub(text, limit=TEXT_MAX):
        if not isinstance(text, str):
            return text
        for spelled, tag in found:
            text = text.replace(spelled, tag)
        text = _PATH.sub("<path>", text)
        if "\\" in text:
            for _, tag in found:
                text = re.sub(re.escape(tag) + r'\\[^\s"\'，。；）)]*',
                              lambda match: match.group().replace("\\", "/"), text)
        return text if len(text) <= limit else text[:limit - 1] + "…"
    return scrub


def grader() -> str:
    """Which version of the reading and judging code this is (a digest of GRADER_FILES, line ends ignored),
    or the package version where the source is not on disk."""
    if not _GRADER:
        h = hashlib.sha256()
        try:
            for name in GRADER_FILES:
                h.update(name.encode())
                h.update(b"\n".join(Path(__file__).with_name(name).read_bytes().splitlines()))
            _GRADER.append(h.hexdigest()[:16])
        except OSError:
            from . import __version__
            _GRADER.append(f"v{__version__}")
    return _GRADER[0]


# ---------------------------------------------------------------- the parts of a line
def resolved(layout, base_dir=None) -> dict:
    """The circuit table as the solver gets it: a controller named by a file is read in."""
    table = copy.deepcopy(layout.to_dict() if hasattr(layout, "to_dict") else layout)
    loop = table.get("closed_loop")
    if isinstance(loop, dict) and isinstance(loop.get("control"), str):
        from .closed_loop import _table
        loop["control"] = _table(loop["control"], base_dir)
    return table


def circuit_part(table: dict, profile: str) -> dict:
    """What the circuit is: result_validity.physical, and its devices and nets without names or geometry."""
    from . import connection_baseline, result_validity
    out = {"physical": result_validity.physical(table, profile), "topology": None}
    try:
        drawn = connection_baseline.describe(table, profile)
    except Exception as exc:        # the graph only adds to the identity: a drawing that cannot be read has none
        out["graph"] = None
        out["graph_note"] = f"{type(exc).__name__}"
    else:
        keep = ("kind", "pins", "polarity", "reference_pins")
        out["graph"] = {"devices": {name: {k: part[k] for k in keep if k in part}
                                    for name, part in drawn["devices"].items()},
                        "instances": drawn.get("instances") or {},
                        "nets": [net["pins"] for net in drawn["nets"]]}
    return out


def _numbers(name: str, value, out: dict) -> None:
    parsed = _number(value)
    if parsed is not None:
        out[name] = parsed
    elif isinstance(value, str) and value[:1] in "{[":
        try:
            _numbers(name, json.loads(value), out)
        except ValueError:
            pass
    elif isinstance(value, dict):
        for key, item in value.items():
            _numbers(f"{name}.{key}", item, out)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _numbers(f"{name}.{index}", item, out)


def design_part(table: dict) -> dict:
    """The design values (design_flow.fingerprint), those that are numbers in SI units, and the controller's
    named constants, which its transfer functions refer to by name."""
    from .design_flow import fingerprint
    raw = fingerprint(table)
    numeric: dict = {}
    for name, value in raw.items():
        _numbers(name, value, numeric)
    out = {"raw": _plain(raw), "numeric": numeric}
    loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
    control = loop.get("control") if isinstance(loop.get("control"), dict) else {}
    params = (control.get("loop") or {}).get("params") if isinstance(control.get("loop"), dict) else None
    if isinstance(params, dict) and params:
        out["control_params"] = _plain(params)
        for name, value in params.items():
            _numbers(f"控制参数 {name}", value, numeric)
    return out


def _design_key(design: dict) -> dict:
    return {name: design["numeric"].get(name, value) for name, value in design["raw"].items()}


def condition_part(row: dict, case_table: dict | None, base_design: dict, bench) -> dict:
    """Under what the case ran: the spec's values of the case, what they made of the bench's parts (sources,
    load, storage, fixtures), the initial state of every other part, and whatever else the case changed among
    the design values (a commanded set point)."""
    from .design_flow import bench_parts, fingerprint
    out = {"name": row.get("id"), "values": _plain(row.get("values") or {})}
    if isinstance(bench, dict):
        if case_table:
            case_table = {**case_table, "bench": bench}
        out["bench_roles"] = _plain({k: v for k, v in bench.items() if k != "note"})
    if case_table:
        components = (case_table.get("simulation") or {}).get("components") or {}
        fixtures = bench_parts(case_table)
        out["bench"] = _plain({ref: components[ref] for ref in sorted(fixtures) if ref in components})
        initial = {ref: cfg["initial"] for ref, cfg in components.items()
                   if ref not in fixtures and isinstance(cfg, dict) and "initial" in cfg}
        if initial:
            out["initial"] = _plain(dict(sorted(initial.items())))
        try:
            now = fingerprint(case_table)
        except (TypeError, ValueError, AttributeError):
            now = {}
        from .design_page import same
        moved = {name: now.get(name) for name in sorted({*now, *base_design})
                 if not same(base_design.get(name), now.get(name))}
        if moved:
            out["design_overrides"] = _plain(moved)
    for key, name in (("stop", "stop_s"), ("speedup", "speedup")):
        if row.get(key) is not None:
            out[name] = row[key]
    return out


def solver_part(stage: Path, case_table: dict | None, options: dict | None) -> dict:
    """Which run: the engine and runner its record names, the run's key, the step settings it was given."""
    from . import run_records
    try:
        made = json.loads((stage / run_records.KEY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        made = {}
    out = {"engine": made.get("engine"), "runner": made.get("runner"), "run_key": made.get("digest")}
    if case_table:
        out["transient"] = _plain((case_table.get("simulation") or {}).get("transient"))
    if options:
        out["options"] = _plain(options)
    return out


def _fidelity(row: dict) -> str | None:
    """average, switching or circuit (no switching drive), as the batch says; two_stage when a long switching
    case ran averaged over its whole length with switching windows (two_stage.py)."""
    staged = row.get("two_stage")
    if isinstance(staged, dict) and staged.get("used"):
        return "two_stage"
    return row.get("model")


def _rows_of(report: dict, case_id: str):
    for row in report.get("results") or []:
        cases = str(row.get("case", "")).split(",")
        if case_id in cases:
            yield row, cases


def _reading(row: dict, ind: dict, cases: list, pairs: dict, scrub) -> dict:
    readout = row.get("readout") if isinstance(row.get("readout"), dict) else {}
    value = row.get("value")
    out = {"indicator": row.get("indicator"), "quantity": ind.get("quantity"), "value": value,
           "unit": row.get("unit"), "stat": readout.get("statistic"), "window_s": readout.get("window_s"),
           "samples": readout.get("samples"), "signal": readout.get("worst_signal"),
           "basis": scrub(row.get("basis")), "witness_s": row.get("witness_s")}
    if row.get("scaled"):
        out["scaled"] = True
    if len(cases) > 1:
        # a reading across several cases (a regulation): the same row is in each of their lines
        out["across"] = [pairs[c] for c in cases if c in pairs]
    lacks = [scrub(text) for text in readout.get("missing") or [] if isinstance(text, str)]
    if lacks:
        # what the reading's own measuring rules still ask for: the value is the model's, not yet the bench's
        out["lacks"] = lacks[:LACKS_MAX]
        out["usable"] = False
    if value is None:
        out["status"] = "missing"
    elif row.get("lower_bound"):
        # the run ended first: the value is how long was observed, not how long it lasts
        out["status"], out["bound"] = "censored", "lower"
    else:
        out["status"] = "ok"
    check = row.get("step_check") if isinstance(row.get("step_check"), dict) else {}
    if check.get("value_half_step") is not None:
        out["half_step_value"] = check["value_half_step"]
    staged = row.get("two_stage") if isinstance(row.get("two_stage"), dict) else {}
    windows = [{k: w[k] for k in ("window_s", "value", "value_half_step") if w.get(k) is not None}
               for w in staged.get("windows") or [] if isinstance(w, dict)]
    if windows:
        out["switching_windows"] = windows
    return {k: v for k, v in _plain(out).items() if v not in (None, "")}


def _verdict(row: dict, ind: dict, cases: list, pairs: dict, scrub) -> dict:
    margin = row.get("margin") if isinstance(row.get("margin"), dict) else {}
    readout = row.get("readout") if isinstance(row.get("readout"), dict) else {}
    out = {"indicator": row.get("indicator"), "label": row.get("label"), "quantity": ind.get("quantity"),
           "limits": margin.get("limits") or readout.get("limits"), "target": row.get("target"),
           "value": row.get("value"), "status": row.get("status"), "status_text": row.get("status_text"),
           "margin_class": margin.get("class"), "margin": margin.get("margin"), "needed": margin.get("needed"),
           "note": scrub(row.get("note")) or None}
    check = row.get("step_check") if isinstance(row.get("step_check"), dict) else {}
    if "converged" in check:
        out["half_step_converged"] = check["converged"]
    if len(cases) > 1:
        out["across"] = [pairs[c] for c in cases if c in pairs]
    if isinstance(row.get("bench"), dict) and row["bench"].get("kind"):
        out["bench_item"] = row["bench"]["kind"]     # measured on the bench: the simulation only estimates it
    return {k: v for k, v in _plain(out).items() if v not in (None, "")}


def _checks(row: dict, scrub) -> dict:
    out = {"finished": row.get("ok") is True, "stop_reason": scrub(row.get("error")) if row.get("error") else None}
    for key in ("timed_out",):
        if row.get(key):
            out[key] = True
    if isinstance(row.get("stopped"), dict):
        out["stopped"] = _plain({k: scrub(v) for k, v in row["stopped"].items()})
    if isinstance(row.get("budget"), dict):
        out["budget_refused"] = scrub(row["budget"].get("refused"))
    check = row.get("step_check")
    if isinstance(check, dict):
        keep = ("max_step_s", "record_step_s", "scope", "tolerance", "refined_s", "error")
        out["half_step"] = _plain({k: scrub(check[k]) for k in keep if k in check})
    else:
        out["half_step"] = None
    warnings = [scrub(note) for note in row.get("notes") or [] if isinstance(note, str)]
    warnings += [scrub(note) for note in row.get("auto_run") or [] if isinstance(note, str)]
    for key in ("inrush", "input_limit", "load_rating"):
        if isinstance(row.get(key), dict):
            text = row[key].get("text") or row[key].get("note") or row[key].get("summary")
            warnings.append(f"{key}: {scrub(text)}" if isinstance(text, str) else key)
    out["warnings"] = warnings
    return out


def _cost(report: dict, case_id) -> dict:
    """The case's runs as the batch's run list names them (the case, its half-step rerun, the stages of a long
    case): made here or read again from an earlier batch, and the seconds each took or saved.  A run read
    again lies in the folder of the batch that made it, so runs are matched by their name, not their folder."""
    runs = []
    for run in ((report.get("runs") or {}).get("list") or []):
        head, _, rest = str(run.get("what") or "").partition(" ")
        if head != str(case_id):
            continue
        parts = Path(str(run.get("where") or "")).parts
        under = [i for i, part in enumerate(parts) if part == str(case_id)]
        inside = "/".join(parts[under[-1] + 1:]) if under else rest
        item = {"what": inside or ".", "record": run.get("record")}
        for key in ("seconds", "saved_s"):
            if isinstance(run.get(key), (int, float)):
                item[key] = run[key]
        runs.append(item)
    took = [r["seconds"] for r in runs if r.get("record") == "ran" and "seconds" in r]
    return {"seconds": round(sum(took), 3) if took else None, "runs": runs}


def _waveform(stage: Path, batch: Path) -> dict | None:
    from . import run_records
    record = stage / run_records.RECORD
    if not record.is_file():
        return None
    try:
        made = json.loads((stage / run_records.KEY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        made = {}
    return {"file": f"{batch.name}/{stage.name}/{record.name}", "sha256": made.get("sha256"),
            "bytes": record.stat().st_size,
            "note": "批次目录被清理或裁剪后这个文件不在；记录凭 source 可重跑"}


# ---------------------------------------------------------------- the store
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _now() -> str:
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


def _is_time(value) -> bool:
    """A UTC time as ``_now`` writes it, to the letter."""
    try:
        return datetime.strptime(value, TIME_FORMAT).strftime(TIME_FORMAT) == value
    except (TypeError, ValueError):
        return False


def _put_source(store: Path, kind: str, value) -> str:
    """Keep a table or a spec once, named by the digest of its content; returns the digest."""
    text = _json(value)
    sha = hashlib.sha256(text.encode()).hexdigest()
    folder = store / SOURCES
    target = folder / f"{kind}-{sha[:24]}.json.gz"
    if not target.is_file():
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as raw:
            with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as packed:
                packed.write(text.encode())
        os.replace(raw.name, target)
    return sha


def source_of(store: Path | str, kind: str, sha: str):
    """The table or spec a line names (``source.table``, ``source.spec``); checked against its digest."""
    if kind not in ("table", "spec") or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise RecordError("记录缺少有效的源文件摘要")
    path = Path(store) / SOURCES / f"{kind}-{sha[:24]}.json.gz"
    try:
        text = gzip.decompress(path.read_bytes()).decode()
    except (OSError, EOFError, ValueError, zlib.error) as exc:
        raise RecordError(f"记录的源文件不在或读不出：{path.name}（{type(exc).__name__}）") from None
    if hashlib.sha256(text.encode()).hexdigest() != sha:
        raise RecordError(f"记录的源文件和它的摘要不符：{path.name}")
    return json.loads(text)


@contextmanager
def _locked(store: Path):
    """A busy or unavailable lock must never turn into an unlocked write."""
    from .run_budget import _try_lock
    with (store / ".lock").open("a+b") as stream:
        until = time.monotonic() + LOCK_WAIT_S
        while not _try_lock(stream):
            if time.monotonic() >= until:
                raise RecordError("等待记录写锁超时，本次没有追加")
            time.sleep(LOCK_POLL_S)
        yield


def append_jsonl(target: Path, data: bytes) -> None:
    """Caller holds the writer lock. Keep even a torn UTF-8 tail on its own line."""
    with target.open("a+b") as stream:
        if stream.seek(0, os.SEEK_END):
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def append(store: Path | str, records: list[dict]) -> Path | None:
    """Add the lines to the month's file of the store; returns the file."""
    if not records:
        return None
    store = Path(store)
    store.mkdir(parents=True, exist_ok=True)
    target = store / f"{records[0]['written_utc'][:7]}.jsonl"
    data = "".join(_json(record) + "\n" for record in records).encode()
    with _locked(store):
        append_jsonl(target, data)
    return target


# ---------------------------------------------------------------- a batch's lines
def _origin(given: dict | None, batch: Path) -> dict:
    """What the batch was made for: what its caller says, else the environment, else "design" ("test" under
    pytest).  A run the environment declares held out (exam, weekly, blind) stays held out whoever calls: code
    inside such a run cannot relabel its lines as data."""
    told = os.environ.get(ENV_ORIGIN, "").strip()
    origin = {"what": told or ("test" if "PYTEST_CURRENT_TEST" in os.environ else "design"), "batch": batch.name}
    origin.update(_plain(given or {}))
    if told and told not in TRAINABLE:
        origin["what"] = told
    return origin


def _row_digest(record: dict) -> str:
    return _digest({k: v for k, v in record.items() if k not in ("row", "written_utc")})


def build(layout, spec: dict, report: dict, out_dir: Path | str, *, base_dir=None, profile=None, bench=None,
          options: dict | None = None, origin: dict | None = None, theory: dict | None = None,
          extra_readings: dict | None = None, supersedes: dict | None = None, store: Path | str | None = None,
          sources: dict | None = None) -> list[dict]:
    """The lines of a batch: one for each case its report lists.

    ``layout``, ``spec``, ``bench``, ``profile``, ``base_dir``: what the batch was given.  ``report``: what it
    returned.  ``options``: how it was told to run (step tolerance, stages), kept with the solver settings.
    ``origin``: what the batch was made for, {"what": one of ORIGINS, ...}; the environment's
    CIRCUIT_DRAWER_RUN_ORIGIN, else "design".  ``theory`` and ``extra_readings``: {case id: [items]} of the
    caller's own, copied as they are (an estimate from a formula; a reading the spec has no indicator for).
    ``supersedes``: {case id: row digest of the line this one replaces}.  ``sources``: digests of the table
    and spec already kept (``keep`` gives them)."""
    batch = Path(out_dir)
    table = resolved(layout, base_dir)
    # spec_run accepts the same bench either in the layout or as an override.
    if isinstance(bench, dict):
        table = {**table, "bench": bench}
    else:
        bench = table.get("bench")
    profile = profile or table.get("profile") or "ieee-double"
    scrub = _scrubber(("<batch>", batch), ("<workspace>", batch.parent), ("<base>", base_dir),
                      ("<store>", store), ("<tmp>", tempfile.gettempdir()), ("<home>", Path.home()))
    circuit = circuit_part(table, profile)
    design = design_part(table)
    design_key = _design_key(design)
    group = _digest([circuit["physical"], design_key])
    indicators = {i["id"]: i for i in spec.get("indicators") or [] if isinstance(i, dict) and "id" in i}
    made_for = _origin(origin, batch)
    version = grader()
    written = _now()
    drafts, pairs = [], {}
    for row in report.get("cases") or []:
        stage = batch / str(row.get("id"))
        try:
            case_table = json.loads((stage / "circuit.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            case_table = None       # the case stopped before its circuit was made: only the spec's values
        condition = condition_part(row, case_table, design["raw"], bench)
        named = sorted({str(indicators[i]["condition"]) for i in row.get("indicators") or []
                        if i in indicators and "condition" in indicators[i]})
        if named:
            condition["spec_conditions"] = named      # what the spec calls this case ("rated", "load step")
        # the identity of a case is what it ran under, not what a batch or a spec called it
        pair = _digest([group, _normal({k: v for k, v in condition.items() if k not in CASE_NAMES})])
        pairs[row.get("id")] = pair
        drafts.append((row, stage, case_table, condition, pair))
    records = []
    for row, stage, case_table, condition, pair in drafts:
        case_id = row.get("id")
        solver = solver_part(stage, case_table, options)
        fidelity = _fidelity(row)
        judged_rows = list(_rows_of(report, case_id))
        definitions = [{k: v for k, v in indicators.get(i, {"id": i}).items() if k not in NOT_A_RULE}
                       for i in sorted(row.get("indicators") or [])]
        record = {
            "schema": SCHEMA,
            "id": _digest([pair, fidelity, _normal(solver)]),
            "pair": pair,
            "group": group,
            "judged": _digest(_normal(definitions)),
            "grader": version,
            "written_utc": written,
            "origin": made_for,
            "source": {**(sources or {}), "profile": profile},
            "circuit": circuit,
            "design": design,
            "condition": condition,
            "fidelity": fidelity,
            "solver": solver,
            "readings": [_reading(r, indicators.get(r.get("indicator"), {}), cases, pairs, scrub)
                         for r, cases in judged_rows],
            "theory": _plain((theory or {}).get(case_id) or []),
            "verdicts": [_verdict(r, indicators.get(r.get("indicator"), {}), cases, pairs, scrub)
                         for r, cases in judged_rows],
            "checks": _checks(row, scrub),
            "cost": _cost(report, case_id),
            "waveform": _waveform(stage, batch),
            "supersedes": (supersedes or {}).get(case_id),
        }
        if isinstance(bench, dict):
            record["source"]["bench"] = _plain(bench)
        if row.get("output_voltage_end") is not None:
            # the batch's own end-of-case reading of the output, read for every case
            record["readings"].append(_plain({
                "indicator": None, "quantity": "output_voltage", "stat": "end_mean",
                "value": row["output_voltage_end"], "window_s": row.get("voltage_window_s"), "status": "ok",
                "complete": row.get("end_window_complete"),
                **({"usable": False} if row.get("end_window_complete") is False else {})}))
        # the caller's own readings come last and say whose they are: the batch did not read them, a replay
        # of the batch cannot make them again
        for item in (extra_readings or {}).get(case_id) or []:
            if isinstance(item, dict):
                record["readings"].append(_plain({"indicator": None, "status": "ok", **item,
                                                  "by": str(item.get("by") or "caller")}))
        record["row"] = _row_digest(record)
        records.append(record)
    return records


def keep(layout, spec: dict, report: dict, out_dir: Path | str, *, store: Path | str | None = None,
         **more) -> dict:
    """After a batch: append its lines.  Never raises and never touches the report: a batch that ran is not
    lost to its bookkeeping.  What went wrong is left in the batch folder (ERROR_FILE)."""
    batch = Path(out_dir)
    if os.environ.get(ENV_STORE, "").strip().lower() in OFF:
        return {"written": 0, "off": True}
    target = Path(store) if store else batch / FOLDER
    try:
        target.mkdir(parents=True, exist_ok=True)
        table = resolved(layout, more.get("base_dir"))
        sources = {"table": _put_source(target, "table", table), "spec": _put_source(target, "spec", spec)}
        records = build(table, spec, report, batch, store=target, sources=sources, **more)
        path = append(target, records)
        return {"written": len(records), "file": str(path) if path else None, "ids": [r["id"] for r in records],
                "rows": [r["row"] for r in records]}
    except Exception as exc:        # noqa: BLE001 - see the docstring
        try:
            (batch / ERROR_FILE).write_text(json.dumps(
                {"error": f"{type(exc).__name__}: {str(exc)[:TEXT_MAX]}", "when": _now()},
                ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError:
            pass
        return {"written": 0, "error": f"{type(exc).__name__}: {str(exc)[:TEXT_MAX]}"}


# ---------------------------------------------------------------- reading lines back
REQUIRED = ("schema", "id", "pair", "group", "judged", "grader", "written_utc", "origin", "source", "circuit",
            "design", "condition", "fidelity", "solver", "readings", "theory", "verdicts", "checks", "cost", "row")


def problems(record) -> list[str]:
    """What is wrong with a line as a line of this format (not whether its circuit is any good)."""
    if not isinstance(record, dict):
        return ["不是对象"]
    found = [f"缺 {key}" for key in REQUIRED if key not in record]
    if found:
        return found
    if str(record["schema"]).split("/")[0] != SCHEMA.split("/")[0]:
        return [f"格式 {record['schema']!r} 不是 {SCHEMA}"]
    if record["row"] != _row_digest(record):
        found.append("内容和它的行摘要不符（写入后被改过）")
    if not _is_time(record["written_utc"]):          # the one field the row digest does not cover
        found.append(f"写入时间 {str(record['written_utc'])[:40]!r} 不是 UTC 时间（写入后被改过）")
    for key in ("readings", "theory", "verdicts"):
        if not isinstance(record[key], list):
            found.append(f"{key} 不是列表")
    for reading in record["readings"] if isinstance(record["readings"], list) else []:
        status = reading.get("status") if isinstance(reading, dict) else None
        if status not in ("ok", "censored", "missing"):
            found.append(f"读数状态 {status!r} 不是 ok／censored／missing")
        elif status == "missing" and reading.get("value") is not None:
            found.append("读数标为 missing 却带数值")
        elif status == "censored" and reading.get("bound") not in ("lower", "upper"):
            found.append("读数标为 censored 却没写是下界还是上界")
    if not isinstance(record["origin"], dict) or not isinstance(record["origin"].get("what"), str):
        found.append("origin.what 没写")
    return found


def files_of(*sources) -> list[Path]:
    """The line files the sources name: a file as it is; of a folder its own month files (the folder is a
    store, whatever it is called) and the month files of every ``sim-records`` folder under it.  Other
    ``.jsonl`` files of a workspace are not lines and are left alone."""
    found = []
    for source in sources:
        path = Path(source)
        if path.is_file():
            found.append(path)
        elif path.is_dir():
            found.extend(p for p in sorted(path.glob("*.jsonl")) if MONTH_FILE.fullmatch(p.name))
            found.extend(p for p in sorted(path.rglob("*.jsonl"))
                         if p.parent.name == FOLDER and MONTH_FILE.fullmatch(p.name))
    return list(dict.fromkeys(found))


def scan(*sources):
    """(line, file, line number, problems, decoded) of every line under the sources.  ``decoded`` is False for a
    line that is not JSON (it was being written when the power went) and True for one that is JSON, whatever
    it holds: the JSON value ``null`` reads as None too, and is not a line that was cut off."""
    for path in files_of(*sources):
        with open(path, "rb") as stream:
            for number, text in enumerate(stream, 1):
                if not text.strip():
                    continue
                try:
                    record = json.loads(text.decode("utf-8"))
                except ValueError:
                    yield None, path, number, ["不是 JSON（可能是没写完的一行）"], False
                    continue
                yield record, path, number, problems(record), True


def read(*sources):
    """(line, file, line number, problems) of every line under the sources; a line that is not JSON gives None
    (so does the JSON value ``null``: ``scan`` tells the two apart)."""
    for record, path, number, wrong, _ in scan(*sources):
        yield record, path, number, wrong


def collect(sources, target: Path | str | None = None, *, include=(), only=None) -> dict:
    """One data set of the lines under ``sources``.

    1. A broken line is left out and counted.
    2. Lines made for something else than TRAINABLE are left out unless ``include`` names their origin
       (the exam, weekly and blind runs stay unseen: ask the owner before including them).
    3. A line another line replaces (``supersedes``) is left out.
    4. Of the lines of one run judged on the same indicators (``id`` and ``judged``), the newest stays: the
       same run read again, or judged again by newer rules.
    5. With ``only`` (row digests) a line that is not among them is left out and counted (``left_out``): the
       caller knows which lines are the data, as a sweep's progress does.
    The lines are written to ``target`` sorted by group, pair and id, with the sources they name beside them,
    so a design's cases stay together and the set can still be replayed."""
    wanted = set(TRAINABLE) | set(include)
    counts = {"files": 0, "lines": 0, "broken": 0, "held_out": {}, "superseded": 0, "older": 0, "kept": 0}
    if only is not None:
        counts["left_out"] = 0
    lines, replaced, stores, seen_files = [], set(), {}, set()
    for record, path, _, wrong in read(*sources):
        seen_files.add(path)
        counts["lines"] += 1
        if record is None or wrong:
            counts["broken"] += 1
            continue
        what = record["origin"]["what"]
        if what not in wanted:
            counts["held_out"][what] = counts["held_out"].get(what, 0) + 1
            continue
        if only is not None and record["row"] not in only:
            counts["left_out"] = counts.get("left_out", 0) + 1
            continue
        if record.get("supersedes"):
            replaced.add(record["supersedes"])
        lines.append(record)
        stores[record["row"]] = path.parent
    counts["files"] = len(seen_files)
    newest: dict = {}
    for record in lines:
        if record["row"] in replaced:
            counts["superseded"] += 1
            continue
        key = (record["id"], record["judged"])
        if key in newest:
            counts["older"] += 1
            if record["written_utc"] < newest[key]["written_utc"]:
                continue
        newest[key] = record
    kept = sorted(newest.values(), key=lambda r: (r["group"], r["pair"], r["id"], r["judged"]))
    counts["kept"] = len(kept)
    counts["groups"] = len({r["group"] for r in kept})
    counts["by_origin"] = {}
    for record in kept:
        what = record["origin"]["what"]
        counts["by_origin"][what] = counts["by_origin"].get(what, 0) + 1
    if target is not None:
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as stream:
            for record in kept:
                stream.write(_json(record) + "\n")
        copied = 0
        counts["source_errors"] = 0
        checked = set()
        for record in kept:
            store = stores[record["row"]]
            for kind in ("table", "spec"):
                source = record.get("source")
                sha = source.get(kind) if isinstance(source, dict) else None
                if not isinstance(sha, str):
                    counts["source_errors"] += 1
                    continue
                if (store, kind, sha) in checked:
                    continue
                checked.add((store, kind, sha))
                try:
                    value = source_of(store, kind, sha)
                    there = target.parent / SOURCES / f"{kind}-{sha[:24]}.json.gz"
                    if there.is_file():
                        source_of(target.parent, kind, sha)
                    elif _put_source(target.parent, kind, value) == sha:
                        copied += 1
                    else:
                        counts["source_errors"] += 1
                except ValueError:
                    counts["source_errors"] += 1
        counts["target"], counts["sources_copied"] = target.name, copied
    return counts


def find(store: Path | str, key: str) -> dict:
    """The newest line of the store whose id or row digest starts with ``key``."""
    hits = [record for record, _, _, wrong in read(store)
            if record is not None and not wrong and (record["id"].startswith(key) or record["row"].startswith(key))]
    if not hits:
        raise RecordError(f"没有 id 或行摘要以 {key!r} 开头的记录")
    if len({r["id"] for r in hits}) > 1:
        raise RecordError(f"{key!r} 对上了 {len({r['id'] for r in hits})} 个不同的 id，多写几位")
    return max(hits, key=lambda r: r["written_utc"])


def replay(record: dict, store: Path | str, out_dir: Path | str, *, ngspice=None, base_dir=None,
           rtol: float = REPLAY_RTOL) -> dict:
    """Run the line's case again from the sources it names and compare.

    ``same_run``: the new line has the same id (same circuit, values, condition, solver, runner and netlist).
    ``readings``: each reading then and now.  ``same``: same_run and every reading within ``rtol``.  A line
    whose table needs files that are not in the store (a module library, a part's device file) is replayed
    with ``base_dir`` pointing at them."""
    from . import spec_run
    from .layout import Layout
    source = record.get("source") or {}
    if not source.get("table") or not source.get("spec"):
        raise RecordError("这条记录没有记下源文件，不能重跑")
    table, spec = source_of(store, "table", source["table"]), source_of(store, "spec", source["spec"])
    options = dict((record.get("solver") or {}).get("options") or {})
    out = Path(out_dir)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        return {"same": False, "same_run": False, "why": "重跑请使用空目录，不能复用旧记录"}
    report = spec_run.run(Layout.from_dict(table), spec, out, base_dir=base_dir, profile=source.get("profile"),
                          bench=source.get("bench"), only=[record["condition"]["name"]], ngspice=ngspice,
                          record={"store": out / FOLDER, "origin": {"what": "replay", "of": record["row"]}},
                          **options)
    again = [r for r, _, _, wrong in read(out / FOLDER)
             if not wrong and r["pair"] == record["pair"] and r["origin"].get("of") == record["row"]
             and r["condition"]["name"] == record["condition"]["name"]]
    if len(again) != 1:
        return {"same": False, "same_run": False, "why": "重跑未得到唯一对应的本次记录",
                "cases": [row.get("id") for row in report.get("cases") or []]}
    now, = again

    def values(line):
        return {(r.get("indicator"), r.get("quantity"), r.get("stat")): r.get("value") for r in line["readings"]
                if "across" not in r and "by" not in r}

    before, after = values(record), values(now)
    # a reading across several cases (a regulation) needs the other cases too: it is not compared here;
    # neither is a reading the batch's caller took itself (``by``): the batch run again does not take it
    skipped = sorted({str(r.get("indicator")) for r in record["readings"] if "across" in r})
    callers = sum(1 for r in record["readings"] if "by" in r)
    rows, same = [], now["id"] == record["id"]
    for key in sorted({*before, *after}, key=str):
        a, b = before.get(key), after.get(key)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            near = abs(a - b) <= rtol * max(abs(a), abs(b), 1e-300)
        else:
            near = a == b
        same = same and near
        rows.append({"indicator": key[0], "quantity": key[1], "stat": key[2], "then": a, "now": b, "same": near})
    def judged(line):
        return [(v.get("indicator"), v.get("status"), v.get("margin_class")) for v in line["verdicts"]
                if "across" not in v]

    return {"same": same, "same_run": now["id"] == record["id"], "id_then": record["id"], "id_now": now["id"],
            "verdicts_same": judged(record) == judged(now), "readings": rows,
            **({"not_compared_across_cases": skipped} if skipped else {}),
            **({"not_compared_callers_own": callers} if callers else {})}


# ---------------------------------------------------------------- command line
def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="python -m circuit_drawer.sim_records",
                                     description="仿真结构化记录：汇集成数据集、核对、按记录重跑")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("collect", help="把若干工作区的记录合成一份数据集")
    p.add_argument("sources", nargs="+", help="记录文件或含 sim-records 目录的文件夹")
    p.add_argument("--out", required=True, help="数据集文件（.jsonl），源文件库放在它旁边的 sources/")
    p.add_argument("--include", action="append", default=[], choices=[o for o in ORIGINS if o not in TRAINABLE],
                   help="把默认剔除的来源也收进来（盲测和定期实跑等须工程所有者同意）")
    p = sub.add_parser("check", help="逐行核对记录格式")
    p.add_argument("sources", nargs="+")
    p = sub.add_parser("replay", help="按一条记录重跑它的工况并比较读数")
    p.add_argument("store", help="记录所在的 sim-records 目录")
    p.add_argument("key", help="记录 id 或行摘要的开头几位")
    p.add_argument("--out", required=True, help="重跑用的空目录")
    p.add_argument("--base-dir", default=None, help="表里引用的其它文件所在目录")
    p.add_argument("--ngspice", default=None)
    args = parser.parse_args(argv)
    if args.cmd == "collect":
        print(json.dumps(collect(args.sources, args.out, include=args.include), ensure_ascii=False, indent=1))
        return 0
    if args.cmd == "check":
        bad = total = 0
        for record, path, number, wrong in read(*args.sources):
            total += 1
            if wrong:
                bad += 1
                print(f"{path.name}:{number}: {'；'.join(wrong)}")
        print(json.dumps({"lines": total, "bad": bad}, ensure_ascii=False))
        return 1 if bad else 0
    try:
        result = replay(find(args.store, args.key), args.store, args.out, ngspice=args.ngspice,
                        base_dir=args.base_dir)
    except RecordError as exc:
        print(str(exc))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if result["same"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
