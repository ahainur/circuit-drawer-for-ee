"""Parameter sweeps that fill the structured simulation records, with no model in the loop.

Why (2026-12-16).  A data set of a few thousand designs cannot be
made by a model calling tools one by one.  A sweep file says which circuit, which values vary over which
ranges, how the sampled values go into the table, which spec every design is run against and which extra
readings are taken.  ``run`` does the rest design by design and can be stopped and started again at any point.

For each design:

1. the sampled values go into a copy of the base table and into the spec, by the file's own formulas;
2. spec_run.run runs the spec's cases: the tool's own netlists, readings and verdicts, nothing new;
3. the file's extra readings are read from each case's waveforms with waveform_readout.measure;
4. sim_records.keep appends one line per case (origin "sweep", with sampler, seed and index);
5. the waveforms are deleted and the design's row is added to ``progress.jsonl``.

Nothing here knows a topology or a formula of one.  Ranges, design rules and limits are the sweep file's: its
writer's proposal.  The tool samples, simulates, reads and records, and a case the tool refuses or cannot
finish is recorded as such, never dropped or replaced.

Where.  ``<out>/sim-records/`` (the lines), ``<out>/progress.jsonl`` (one row per design tried),
``<out>/sweep.json`` (what the folder was started with), ``<out>/designs/<index>/`` (the design in work; of a
finished one only what ``keep`` says).  ``python -m circuit_drawer.sim_sweep plan|run|status|pack``.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import secrets
import shutil
import tempfile
from contextlib import contextmanager
import time
from datetime import datetime, timezone
from pathlib import Path

FORMAT = "circuit-drawer.sweep/1"
SAMPLER = "lhs-block100/1"
BLOCK = 100              # designs of one Latin hypercube: design i is place i % BLOCK of block i // BLOCK
DIGITS = 4               # significant digits of a sampled or derived value (a part's value is not known closer)
EDGE_ROWS = 2            # a reading's window may end this many record steps past the record's last row
SPEC_DIGITS = 12         # a spec's value is what its formula gives (a time keeps every digit), less float noise
PROGRESS = "progress.jsonl"
STATE = "sweep.json"
LOCK = "sweep.lock"
STOP = "STOP"            # a file of this name in the folder: finish the design in work, then stop
DESIGNS = "designs"
MIN_FREE_GB = 5.0        # stop before a design when the folder's disk has less left
KEEP = ("records", "small", "all")
WAVEFORM_FILES = (".csv", ".raw", ".bin", ".npy")     # what a design's folder holds that is large
STATS = ("min", "max", "mean", "rms", "pp")
FIELDS = ("format", "name", "base", "profile", "bench", "variables", "derived", "digits", "set", "spec",
          "readings", "options", "note")
OPTIONS = ("step_check", "two_stage", "timeout")
# rows of progress.jsonl
DONE, FAILED, ERROR = "done", "failed", "error"
TEXT_MAX = 400


class SweepError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
                          ).hexdigest()


def _round(x: float, digits: int) -> float:
    return float(f"{x:.{digits}g}")


# whole numbers of something: a case's length as a whole number of record steps (a record ends on its last
# whole step, and the tool does not judge an end window the record stops short of)
WHOLE = {"floor": math.floor, "ceil": math.ceil, "round": round}


def _formula(text, env: dict, what: str) -> float:
    """A number, or a formula over ``env``: arithmetic, the functions a control table's formulas may use
    (control.loop) and floor, ceil and round.  Nothing else of Python is read."""
    import ast
    from .control.loop import _FUNCS, _OPS
    if isinstance(text, bool) or not isinstance(text, (int, float, str)):
        raise SweepError(f"{what} 须是数或公式，不能是 {text!r}")
    if not isinstance(text, str):
        if not math.isfinite(text):
            raise SweepError(f"{what} 须是有限的数")
        return float(text)
    funcs = {**_FUNCS, **WHOLE}
    try:
        tree = ast.parse(text.replace("^", "**"), mode="eval")
    except SyntaxError:
        raise SweepError(f"{what}：公式 {text!r} 读不懂") from None

    def ev(node) -> float:
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            return -ev(node.operand) if isinstance(node.op, ast.USub) else ev(node.operand)
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            if node.id == "pi":
                return math.pi
            raise SweepError(f"{what}：公式 {text!r} 里的 {node.id!r} 没有定义；把它写进 variables 或 derived"
                             "（derived 按书写顺序计算，只能用写在前面的量）")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in funcs and not node.keywords:
            return float(funcs[node.func.id](*[ev(arg) for arg in node.args]))
        raise SweepError(f"{what}：公式 {text!r} 只能用数、已定义的量、+ - * / ^ 和 {sorted(funcs)}")
    try:
        value = ev(tree)
    except SweepError:
        raise
    except (ZeroDivisionError, OverflowError, ValueError, TypeError) as exc:
        raise SweepError(f"{what}：公式 {text!r} 算不出来（{exc}）") from None
    if not math.isfinite(value):
        raise SweepError(f"{what}：公式 {text!r} 的结果不是有限的数")
    return value


# ---------------------------------------------------------------- the sweep file
def load(path: Path | str) -> dict:
    """The sweep file, checked, with its base table read in (``_base``), the folder other files of the table
    are relative to (``_base_dir``) and a digest of both (``_digest``)."""
    path = Path(path)
    try:
        space = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise SweepError(f"读不到扫参文件 {path}：{exc.strerror or exc}") from None
    except ValueError as exc:
        raise SweepError(f"{path} 不是合法的 JSON：{exc}") from None
    if not isinstance(space, dict) or space.get("format") != FORMAT:
        raise SweepError(f"{path} 的 format 应为 {FORMAT!r}")
    unknown = sorted(set(space) - set(FIELDS))
    if unknown:
        raise SweepError(f"扫参文件有不认识的字段 {unknown}；可用 {list(FIELDS)}")
    for key, kind in (("name", str), ("base", str), ("variables", dict), ("set", dict), ("spec", dict)):
        if not isinstance(space.get(key), kind) or not space[key]:
            raise SweepError(f"扫参文件缺 {key}")
    for key, kind in (("derived", dict), ("readings", list), ("options", dict), ("bench", dict)):
        if key in space and not isinstance(space[key], kind):
            raise SweepError(f"扫参文件的 {key} 写法不对")
    digits = space.get("digits", DIGITS)
    if type(digits) is not int or not 2 <= digits <= 12:
        raise SweepError("digits 须为 2 到 12 的整数")
    for name, rule in space["variables"].items():
        _check_variable(name, rule)
    clash = sorted(set(space["variables"]) & set(space.get("derived") or {}))
    if clash:
        raise SweepError(f"{clash} 同时写在 variables 和 derived 里")
    bad = sorted(set(space.get("options") or {}) - set(OPTIONS))
    if bad:
        raise SweepError(f"options 里不认识 {bad}；可用 {list(OPTIONS)}")
    for n, item in enumerate(space.get("readings") or []):
        _check_reading(n, item)
    base = (path.parent / space["base"]).resolve()
    try:
        raw = json.loads(base.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise SweepError(f"读不到基准电路 {space['base']}（相对扫参文件所在文件夹）：{exc}") from None
    from . import sim_records
    table = sim_records.resolved(raw, base.parent)       # the controller's table read in: its values can be set
    space = dict(space)
    space["_base"], space["_base_dir"] = table, str(base.parent)
    space["_digest"] = _sha([{k: v for k, v in space.items() if not k.startswith("_")}, table])
    # every path and formula is tried once on the first design, so a typing error stops the sweep before it runs
    made = design(space, 0, 0)
    table_of(space, made["values"])
    spec_of(space, made["values"])
    return space


def _check_variable(name: str, rule) -> None:
    if not isinstance(name, str) or not name.isidentifier():
        raise SweepError(f"变量名 {name!r} 须是字母、数字、下划线组成的名字")
    if not isinstance(rule, dict):
        raise SweepError(f"variables.{name} 须写成 {{\"low\": …, \"high\": …}} 或 {{\"choices\": […]}}")
    if "choices" in rule:
        choices = rule["choices"]
        if set(rule) != {"choices"} or not isinstance(choices, list) or not choices or not all(_real(c) for c in choices):
            raise SweepError(f"variables.{name}.choices 须是非空的数列，且不能同时写别的")
        return
    if set(rule) - {"low", "high", "scale"} or not _real(rule.get("low")) or not _real(rule.get("high")):
        raise SweepError(f"variables.{name} 须有数值 low 和 high，可加 scale")
    if rule["low"] > rule["high"]:
        raise SweepError(f"variables.{name} 的 low 大于 high")
    scale = rule.get("scale", "linear")
    if scale not in ("linear", "log"):
        raise SweepError(f"variables.{name}.scale 须为 linear 或 log")
    if scale == "log" and rule["low"] <= 0:
        raise SweepError(f"variables.{name} 按对数取样时 low 须大于 0")


def _check_reading(n: int, item) -> None:
    where = f"readings[{n}]"
    if not isinstance(item, dict) or set(item) - {"name", "signal", "stats", "window", "conditions", "unit"}:
        raise SweepError(f"{where} 可用的字段是 name、signal、stats、window、conditions、unit")
    for key in ("name", "signal"):
        if not isinstance(item.get(key), str) or not item[key]:
            raise SweepError(f"{where} 缺 {key}")
    stats = item.get("stats")
    if not isinstance(stats, list) or not stats or set(stats) - set(STATS):
        raise SweepError(f"{where}.stats 须是 {list(STATS)} 里的若干项")
    window = item.get("window")
    if not isinstance(window, list) or len(window) != 2:
        raise SweepError(f"{where}.window 须是起、止两个公式（可用变量、派生量和 stop）")
    if "conditions" in item and (not isinstance(item["conditions"], list) or not item["conditions"]):
        raise SweepError(f"{where}.conditions 须是工况名的列表")


def _real(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


# ---------------------------------------------------------------- which designs
def _fraction(*parts) -> float:
    """A number in [0, 1) fixed by ``parts`` on every machine and Python version."""
    digest = hashlib.sha256("/".join(str(p) for p in parts).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2 ** 64


def _unit(seed, index: int, name: str) -> float:
    """Design ``index``'s place in [0, 1) for one variable: a Latin hypercube over each block of BLOCK designs
    (every hundredth of the range is used once a block), fixed by seed and index alone, so a sweep can be
    stopped, carried on or made longer without changing a design already run."""
    block, place = divmod(index, BLOCK)
    order = sorted(range(BLOCK), key=lambda j: _fraction(seed, block, name, "order", j))
    return (order[place] + _fraction(seed, block, name, "jitter", place)) / BLOCK


def design(space: dict, seed, index: int) -> dict:
    """Design ``index``: its sampled values and everything derived from them."""
    digits = space.get("digits", DIGITS)
    env: dict[str, float] = {}
    for name, rule in space["variables"].items():
        u = _unit(seed, index, name)
        if "choices" in rule:
            value = float(rule["choices"][min(int(u * len(rule["choices"])), len(rule["choices"]) - 1)])
        elif rule.get("scale", "linear") == "log":
            value = _round(math.exp(math.log(rule["low"]) + u * (math.log(rule["high"]) - math.log(rule["low"]))), digits)
        else:
            value = _round(rule["low"] + u * (rule["high"] - rule["low"]), digits)
        env[name] = value
    sampled = dict(env)
    for name, formula in (space.get("derived") or {}).items():
        if not isinstance(name, str) or not name.isidentifier():
            raise SweepError(f"派生量名 {name!r} 须是字母、数字、下划线组成的名字")
        keep = digits
        if isinstance(formula, dict):
            # {"value": formula, "digits": n}: a value that needs more digits than a part's (a time that is
            # a whole number of record steps)
            if set(formula) != {"value", "digits"} or type(formula["digits"]) is not int or not 2 <= formula["digits"] <= 15:
                raise SweepError(f"derived.{name} 写成公式，或 {{\"value\": 公式, \"digits\": 2 到 15 的整数}}")
            formula, keep = formula["value"], formula["digits"]
        env[name] = _round(_formula(formula, env, f"derived.{name}"), keep)
    return {"index": index, "sampled": sampled, "values": env}


def _value(rule, env: dict, what: str, digits: int):
    if isinstance(rule, list):
        return [_value(item, env, what, digits) for item in rule]
    if isinstance(rule, dict):
        if set(rule) != {"text"}:
            raise SweepError(f"{what}：写公式、数、它们的列表，或 {{\"text\": 原样的字符串}}")
        return rule["text"]
    if isinstance(rule, bool) or rule is None:
        return rule
    return _round(_formula(rule, env, what), digits)


def _put(table: dict, path: str, value) -> None:
    keys = path.split(".")
    node = table
    for depth, key in enumerate(keys[:-1]):
        try:
            node = node[int(key)] if isinstance(node, list) else node[key]
        except (KeyError, IndexError, ValueError, TypeError):
            raise SweepError(f"set 的路径 {path!r} 在基准电路里走不通：没有 {'.'.join(keys[:depth + 1])!r}") from None
    last = keys[-1]
    if isinstance(node, list):
        try:
            node[int(last)] = value
        except (ValueError, IndexError):
            raise SweepError(f"set 的路径 {path!r} 在基准电路里走不通：列表没有第 {last} 项") from None
    elif isinstance(node, dict):
        node[last] = value
    else:
        raise SweepError(f"set 的路径 {path!r} 在基准电路里走不通：{'.'.join(keys[:-1])!r} 不是表")


def table_of(space: dict, values: dict) -> dict:
    """The base table with the design's values written in."""
    table = copy.deepcopy(space["_base"])
    for path, rule in space["set"].items():
        _put(table, path, _value(rule, values, f"set.{path}", space.get("digits", DIGITS)))
    return table


def _fill(node, env: dict, what: str, digits: int):
    if isinstance(node, dict):
        return {key: _fill(value, env, f"{what}.{key}", digits) for key, value in node.items()}
    if isinstance(node, list):
        return [_fill(value, env, f"{what}[{n}]", digits) for n, value in enumerate(node)]
    if isinstance(node, str) and node.startswith("="):
        return _round(_formula(node[1:], env, what), digits)
    return node


def spec_of(space: dict, values: dict) -> dict:
    """The spec of the design: the file's spec with every "=formula" string worked out."""
    from . import design_spec
    spec = _fill(space["spec"], values, "spec", SPEC_DIGITS)
    issues = design_spec.check(spec)
    if issues:
        raise SweepError("按扫参文件填出的指标表有问题：" + "；".join(issues))
    return spec


# ---------------------------------------------------------------- the sweep's own readings
def readings_of(space: dict, spec: dict, report: dict, values: dict, bench) -> dict:
    """{case id: [readings]}: the file's extra readings of every case that ran, read from its waveforms with
    the tool's own reader (waveform_readout.measure).  A reading that cannot be taken is given as missing
    with the reason, not left out."""
    wanted = space.get("readings") or []
    if not wanted:
        return {}
    from . import spec_run, waveform_readout
    named = {i["id"]: i.get("condition") for i in spec.get("indicators") or [] if isinstance(i, dict) and "id" in i}
    out = {}
    for row in report.get("cases") or []:
        if not row.get("ok") or not row.get("waveforms"):
            continue
        conditions = {named.get(i) for i in row.get("indicators") or []}
        todo = [item for item in wanted if "conditions" not in item or conditions & set(item["conditions"])]
        if not todo:
            continue
        env = {**values, "stop": float(row.get("stop") or 0.0)}
        items = out.setdefault(row["id"], [])
        try:
            wave = spec_run.Wave(Path(row["waveforms"]), bench or {}, signals=sorted({i["signal"] for i in todo}))
        except (spec_run.SpecRunError, OSError, ValueError) as exc:
            items.extend({"name": item["name"], "signal": item["signal"], "stat": stat, "status": "missing",
                          "why": str(exc)[:TEXT_MAX], "by": "sim_sweep"} for item in todo for stat in item["stats"])
            continue
        for item in todo:
            window = [_formula(bound, env, f"readings.{item['name']}.window") for bound in item["window"]]
            # the record's last row is the last record step before ``stop``, not ``stop`` itself: a window
            # that ends at ``stop`` ends at that row (and likewise at the first row)
            first, last = float(wave.t[0]), float(wave.t[-1])
            if len(wave.t) > 1:
                if 0 < window[1] - last <= EDGE_ROWS * (last - float(wave.t[-2])):
                    window[1] = last
                if 0 < first - window[0] <= EDGE_ROWS * (float(wave.t[1]) - first):
                    window[0] = first
            for stat in item["stats"]:
                reading = {"name": item["name"], "signal": item["signal"], "stat": stat, "window_s": window,
                           "by": "sim_sweep"}
                if item.get("unit"):
                    reading["unit"] = item["unit"]
                try:
                    column = wave.column(item["signal"])
                    parts = ("max", "min") if stat == "pp" else (stat,)
                    got = [waveform_readout.measure(wave.t, {item["signal"]: column}, part, window,
                                                    unit=item.get("unit", "")) for part in parts]
                    lacks = [text for result in got for text in result.get("missing") or []]
                    if lacks or any(result.get("value") is None for result in got):
                        reading.update(status="missing", why="；".join(dict.fromkeys(lacks))[:TEXT_MAX] or "没有读到值")
                    else:
                        value = got[0]["value"] - got[1]["value"] if stat == "pp" else got[0]["value"]
                        reading.update(status="ok", value=value)
                except (spec_run.SpecRunError, ValueError, KeyError, IndexError) as exc:
                    reading.update(status="missing", why=str(exc)[:TEXT_MAX])
                items.append(reading)
    return out


# ---------------------------------------------------------------- one design
def _size(folder: Path) -> int:
    total = 0
    for root, _, files in os.walk(folder):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _trim(folder: Path, keep: str, whole: bool) -> None:
    """After a design: ``records`` leaves nothing of a design whose cases all finished and the small files of
    one with a case that did not (to see why); ``small`` leaves every design's small files; ``all`` leaves
    the waveforms too."""
    if keep == "all":
        return
    if keep == "records" and whole:
        shutil.rmtree(folder, ignore_errors=True)
        return
    for root, _, files in os.walk(folder):
        for name in files:
            if name.endswith(WAVEFORM_FILES):
                try:
                    os.remove(os.path.join(root, name))
                except OSError:
                    pass


def run_design(space_path, out, seed, index: int, *, keep: str = "records", ngspice=None, attempt: int = 1,
               supersedes: dict | None = None, expect: str | None = None) -> dict:
    """Run design ``index`` and append its lines; returns its row for progress.jsonl.  Never raises: what went
    wrong before any case could run is the row's ``error``."""
    from . import sim_records, spec_run
    from .layout import Layout
    out = Path(out)
    folder = None
    row = {"index": index, "attempt": attempt, "when": _now()}
    started = time.monotonic()
    whole = False
    try:
        space = load(space_path)
        if expect and space["_digest"] != expect:
            raise SweepError("扫参文件或基准电路在这批跑的中途被改了；改回去，或另用一个空文件夹重新开始")
        made = design(space, seed, index)
        table, spec = table_of(space, made["values"]), spec_of(space, made["values"])
        bench, profile = space.get("bench"), space.get("profile")
        options = {k: v for k, v in (space.get("options") or {}).items() if k in OPTIONS}
        # Claim only a newly created directory. A prior attempt may contain unique evidence.
        parent = out / DESIGNS
        _check_local(out, parent)
        parent.mkdir(exist_ok=True)
        first = parent / f"{index:06d}"
        try:
            first.mkdir()
            folder = first
        except FileExistsError:
            folder = Path(tempfile.mkdtemp(prefix=f"{index:06d}-retry-", dir=parent))
        batch = folder / "run"
        report = spec_run.run(Layout.from_dict(table), spec, batch, base_dir=space["_base_dir"], profile=profile,
                              bench=bench, ngspice=ngspice, record=False, **options)
        extra = readings_of(space, spec, report, made["values"], bench)
        row["bytes_peak"] = _size(folder)
        # this run of the design and no other: two runs of one design can leave lines alike to the last digit
        # (the same row digest), and progress must be able to say which run's lines it confirms
        token = secrets.token_hex(8)
        origin = {"what": "sweep", "sweep": space["name"], "space": space["_digest"][:16], "sampler": SAMPLER,
                  "seed": seed, "index": index, "attempt": attempt, "run": token, "values": made["values"]}
        kept = sim_records.keep(table, spec, report, batch, store=out / sim_records.FOLDER,
                                base_dir=space["_base_dir"], profile=profile, bench=bench, origin=origin,
                                options={k: v for k, v in options.items() if k != "timeout"},
                                extra_readings=extra, supersedes=supersedes)
        if kept.get("error") or not kept.get("written"):
            raise SweepError(f"记录没有写成：{kept.get('error') or kept}")
        cases = report.get("cases") or []
        finished = sum(1 for case in cases if case.get("ok"))
        whole = finished == len(cases)
        # the row names the lines this run appended (their row digests): what progress confirms is these lines,
        # not whichever line of the design happens to be readable later
        row.update(status=DONE if whole else FAILED, cases=len(cases), finished=finished, lines=kept["written"],
                   run=token, rows=list(kept["rows"]), ran_s=(report.get("runs") or {}).get("ran_s"))
        if not whole:
            row["why"] = [f"{case.get('id')}：{str(case.get('error') or '')[:TEXT_MAX]}" for case in cases
                          if not case.get("ok")]
    except Exception as exc:        # noqa: BLE001 - one design must not stop the sweep; the row says what it was
        row.update(status=ERROR, error=f"{type(exc).__name__}: {str(exc)[:TEXT_MAX]}")
        if folder is None:
            row.update(bytes_peak=0, seconds=round(time.monotonic() - started, 2))
            return row
        row.setdefault("bytes_peak", _size(folder))
    # a large record is read through a memory map, and Windows does not delete a file that is still mapped:
    # let go of what the readers held before the waveforms are deleted
    import gc
    gc.collect()
    _check_local(out, folder.parent, folder)
    _trim(folder, keep, whole)
    if keep != "all" and folder.exists():
        left = sum(os.path.getsize(os.path.join(root, name)) for root, _, files in os.walk(folder)
                   for name in files if name.endswith(WAVEFORM_FILES))
        if left:
            row["waveform_bytes_left"] = left        # could not be deleted: the disk guard will see it
    row["seconds"] = round(time.monotonic() - started, 2)
    return row


# ---------------------------------------------------------------- the folder of a sweep
def progress(out: Path | str) -> dict:
    """{index: its newest row} of the designs tried so far."""
    rows: dict[int, dict] = {}
    try:
        with open(Path(out) / PROGRESS, "rb") as stream:
            for text in stream:
                try:
                    row = json.loads(text.decode("utf-8"))
                    if (type(row["index"]) is int and row["index"] >= 0
                            and row.get("status") in (DONE, FAILED, ERROR)
                            and type(row.get("attempt", 1)) is int and row.get("attempt", 1) > 0):
                        rows[row["index"]] = row
                except (ValueError, KeyError, TypeError):
                    continue                     # a row that was being written when the power went
    except FileNotFoundError:
        pass
    return rows


def _note(out: Path, row: dict) -> None:
    from .sim_records import append_jsonl
    append_jsonl(out / PROGRESS, (json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode())


def _check_local(*paths: Path) -> None:
    for path in paths:
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise SweepError(f"扫参目录或文件是链接，不能确认归属：{path}")


@contextmanager
def _exclusive(out: Path):
    from . import run_budget, sim_records
    _check_local(out, *(out / name for name in (LOCK, STATE, PROGRESS, DESIGNS, sim_records.FOLDER)))
    with (out / LOCK).open("a+b") as lock:
        if not run_budget._try_lock(lock):
            raise SweepError(f"{out} 里已经有一个扫参在跑；等它结束，或在该文件夹放一个名为 {STOP} 的空文件让它停")
        yield


def _read_state(out: Path) -> dict:
    try:
        state = json.loads((out / STATE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise SweepError(f"{STATE} 读不出，不能接管已有批次：{exc}") from exc
    if (not isinstance(state, dict) or state.get("format") != FORMAT or state.get("sampler") != SAMPLER
            or type(state.get("count")) is not int or state["count"] < 1 or "seed" not in state
            or not isinstance(state.get("space"), str) or not state.get("sweep")):
        raise SweepError(f"{STATE} 不完整或采样方式不同，不能接管已有批次")
    return state


def _state(out: Path, space: dict, seed, count: int) -> dict:
    """What the folder was started with; a folder goes on only with the same sweep file and seed."""
    path = out / STATE
    try:
        state = _read_state(out)
    except FileNotFoundError:
        if any(item.name not in (LOCK, STOP) or not item.is_file() or item.stat().st_size
               for item in out.iterdir()):
            raise SweepError(f"{out} 非空却缺少 {STATE}，请核对原批次或改用空文件夹")
        state = {"format": FORMAT, "sweep": space["name"], "space": space["_digest"], "seed": seed,
                 "sampler": SAMPLER, "count": count, "started_utc": _now()}
    else:
        if state["space"] != space["_digest"] or state["seed"] != seed or state["sweep"] != space["name"]:
            raise SweepError(
                f"{out} 是用另一份扫参文件或另一个 seed 开始的（当时 seed={state.get('seed')}，sweep={state.get('sweep')}）；"
                "同一文件夹只接着跑同一批设计，换了内容请另用一个空文件夹")
        if count <= state["count"]:
            return state
        state["count"] = count
    with tempfile.NamedTemporaryFile(dir=out, mode="w", encoding="utf-8", delete=False) as scratch:
        scratch.write(json.dumps(state, ensure_ascii=False, indent=1) + "\n")
        scratch.flush()
        os.fsync(scratch.fileno())
    os.replace(scratch.name, path)
    return state


def _check_environment() -> None:
    """A sweep's lines are data to learn from.  The environment can declare every run held out (an exam, a
    weekly or a trial run: sim_records.ENV_ORIGIN) or switch the records off (ENV_STORE).  A sweep started
    like that would run to its end and leave nothing that can be handed over, so it does not start."""
    from . import sim_records
    told = os.environ.get(sim_records.ENV_ORIGIN, "").strip()
    if told and told not in sim_records.TRAINABLE:
        raise SweepError(f"环境变量 {sim_records.ENV_ORIGIN}={told} 会把这批记录都标成留出来源，跑完交不出数据；"
                         "清掉这个变量再跑")
    if os.environ.get(sim_records.ENV_STORE, "").strip().lower() in sim_records.OFF:
        raise SweepError(f"环境变量 {sim_records.ENV_STORE} 关掉了记录，扫参存不下数据；清掉这个变量再跑")


def _check_store(out: Path) -> None:
    """Lines the folder already holds that were made as held-out runs (it was started with ENV_ORIGIN set,
    before a sweep refused that) can never be handed over, and their designs do not run again: carrying on
    would end the same way, a whole batch later."""
    from . import sim_records
    held: dict[str, int] = {}
    for record, _, _, wrong, _ in sim_records.scan(out / sim_records.FOLDER):
        if record is not None and not wrong and record["origin"]["what"] not in sim_records.TRAINABLE:
            held[record["origin"]["what"]] = held.get(record["origin"]["what"], 0) + 1
    if held:
        raise SweepError(f"这个文件夹里已有留出来源的记录 {held}（以前带着环境变量 {sim_records.ENV_ORIGIN} 跑出来的），"
                         "这些设计不会重跑，接着跑完也交不出数据；换一个空文件夹重新跑")


def _free_gb(out: Path) -> float:
    return shutil.disk_usage(out).free / 1e9


def _supersedes(out: Path, index: int) -> dict:
    """{case id: row digest} of the newest lines design ``index`` left, for the lines that replace them."""
    from . import sim_records
    newest: dict[str, dict] = {}
    for record, _, _, wrong in sim_records.read(out / sim_records.FOLDER):
        if record is None or wrong or (record.get("origin") or {}).get("index") != index:
            continue
        name = record["condition"].get("name")
        if name not in newest or record["written_utc"] >= newest[name]["written_utc"]:
            newest[name] = record
    return {name: record["row"] for name, record in newest.items()}


def run(space_path, out, *, count: int, seed=1, first: int = 0, jobs: int = 1, keep: str = "records",
        retry: bool = False, min_free_gb: float = MIN_FREE_GB, max_hours: float | None = None, ngspice=None,
        say=print) -> dict:
    """Run designs ``first`` .. ``count - 1`` that have no row yet (with ``retry`` also those whose row is
    ``failed`` or ``error``), ``jobs`` at a time.  Stops, with the reason in the result, when the disk has less
    than ``min_free_gb`` left, after ``max_hours``, or when a file named STOP appears in the folder; the same
    command carries on later."""
    from . import spice
    if keep not in KEEP:
        raise SweepError(f"keep 须为 {list(KEEP)} 之一")
    if count < 1 or first < 0 or jobs < 1:
        raise SweepError("count、jobs 须为正数，first 不能为负")
    space = load(space_path)
    if not spice.executable(ngspice):
        raise SweepError("未找到 ngspice；装好后再跑，或用 --ngspice 指给它")
    _check_environment()
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    with _exclusive(out):
        _check_store(out)                        # before the folder's state is written: a refusal changes nothing
        _state(out, space, seed, count)
        rows = progress(out)
        todo = [i for i in range(first, count)
                if i not in rows or (retry and rows[i].get("status") in (FAILED, ERROR))]
        say(f"扫参 {space['name']}：共 {count} 个设计，已有记录 {len(rows)} 个，这次要跑 {len(todo)} 个，同时 {jobs} 个")
        started = time.monotonic()
        counts = {DONE: 0, FAILED: 0, ERROR: 0}
        stopped = None

        def why_stop():
            if (out / STOP).exists():
                return f"文件夹里有 {STOP} 文件"
            if max_hours is not None and time.monotonic() - started >= max_hours * 3600:
                return f"已跑满 {max_hours:g} 小时"
            free = _free_gb(out)
            if free < min_free_gb:
                return f"磁盘只剩 {free:.1f} GB，低于下限 {min_free_gb:g} GB"
            return None

        def attempt_of(i):
            return int(rows[i].get("attempt", 1)) + 1 if i in rows else 1

        def done(row):
            _note(out, row)
            rows[row["index"]] = row
            counts[row["status"]] = counts.get(row["status"], 0) + 1
            made = sum(counts.values())
            pace = (time.monotonic() - started) / made
            tail = f"；{row.get('error') or '；'.join(row.get('why') or [])}" if row["status"] != DONE else ""
            say(f"[{made}/{len(todo)}] 设计 {row['index']}：{row['status']}，{row['seconds']:.1f} 秒，"
                f"预计还要 {pace * (len(todo) - made) / 3600:.2f} 小时{tail}")

        def one(i):
            return dict(space_path=str(space_path), out=str(out), seed=seed, index=i, keep=keep, ngspice=ngspice,
                        attempt=attempt_of(i), supersedes=_supersedes(out, i) if i in rows else None,
                        expect=space["_digest"])

        if jobs == 1:
            for i in todo:
                if stopped := why_stop():
                    break
                done(run_design(**one(i)))
        else:
            import multiprocessing
            from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
            os.environ.setdefault("CIRCUIT_DRAWER_SIM_WORKERS", "1")     # each design's cases one after another
            waiting, queue = set(), list(todo)
            # Start pool workers with spawn on every system, as on Windows. A worker
            # shares nothing with this process (not the folder's lock, not a half-read file)
            fresh = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(max_workers=jobs, mp_context=fresh) as pool:
                while queue or waiting:
                    while queue and len(waiting) < jobs and not stopped:
                        if stopped := why_stop():
                            break
                        waiting.add(pool.submit(_run_design_kw, one(queue.pop(0))))
                    if not waiting:
                        break
                    finished, waiting = wait(waiting, return_when=FIRST_COMPLETED)
                    for future in finished:
                        done(future.result())
        result = {"sweep": space["name"], "asked": len(todo), **counts, "stopped": stopped,
                  "seconds": round(time.monotonic() - started, 1), **status(out)}
        say(("停下了：" + stopped + "。同一条命令可以接着跑。") if stopped else "这次要跑的都跑完了。")
        return result


def _run_design_kw(kw: dict) -> dict:
    return run_design(kw.pop("space_path"), kw.pop("out"), kw.pop("seed"), kw.pop("index"), **kw)


def status(out: Path | str) -> dict:
    """Where a sweep's folder stands: designs asked, tried, whole, with failed cases, with errors, lines kept,
    seconds a design, what is left, the sizes on disk."""
    from . import sim_records
    out = Path(out)
    try:
        state = _read_state(out)
    except FileNotFoundError:
        raise SweepError(f"{out} 不是扫参的文件夹（没有 {STATE}）") from None
    rows = progress(out)
    by = {name: sorted(i for i, row in rows.items() if row.get("status") == name) for name in (DONE, FAILED, ERROR)}
    took = [row["seconds"] for row in rows.values() if isinstance(row.get("seconds"), (int, float))]
    peaks = [row["bytes_peak"] for row in rows.values() if isinstance(row.get("bytes_peak"), int)]
    count = int(state.get("count") or 0)
    left = count - sum(1 for i in rows if i < count)
    store = out / sim_records.FOLDER
    lines = broken = torn = 0
    for _, _, _, wrong, decoded in sim_records.scan(store):
        if wrong:
            broken += 1
            torn += not decoded          # not JSON: a line that was being written when the power went
        else:
            lines += 1
    mean = sum(took) / len(took) if took else None
    return {"folder": str(out), "sweep": state.get("sweep"), "seed": state.get("seed"), "count": count,
            "tried": len(rows), "done": len(by[DONE]), "failed": len(by[FAILED]), "error": len(by[ERROR]),
            "left": left, "lines": lines, "broken": broken, "torn_lines": torn,
            "seconds_per_design": round(mean, 2) if mean else None,
            "hours_left_one_job": round(mean * left / 3600, 2) if mean else None,
            "peak_design_mb": round(max(peaks) / 1e6, 1) if peaks else None,
            "store_mb": round(_size(store) / 1e6, 2) if store.is_dir() else 0.0,
            "designs_mb": round(_size(out / DESIGNS) / 1e6, 2), "folder_mb": round(_size(out) / 1e6, 2),
            "free_gb": round(_free_gb(out), 1),
            "failed_designs": by[FAILED][:50], "error_designs": by[ERROR][:50],
            "stop_file": (out / STOP).exists()}


def pack(out: Path | str, to: Path | str) -> dict:
    """A finished (or stopped) sweep as a few files to hand over: ``records.jsonl.gz`` (the lines progress
    confirms: for every design the lines its last attempt appended), ``sources.tar.gz`` (the tables and specs
    the lines name, for running a line again), ``progress.jsonl``, ``sweep.json``, ``status.json`` (where the
    sweep stood and what was collected) and ``SHA256SUMS``.  A line a power loss cut off is counted
    (``torn_lines``) and left out, and so is a line progress never confirmed (``unconfirmed_lines``); a line
    progress does confirm must be there whole, or nothing is handed over (``_confirmed``)."""
    out, to = Path(out), Path(to)
    if not out.is_dir():
        raise SweepError(f"{out} 不是扫参的文件夹")
    with _exclusive(out):
        _check_local(to)
        if to.exists() and (not to.is_dir() or any(to.iterdir())):
            raise SweepError(f"{to} 不是空文件夹；交付包要放进一个新的空文件夹")
        state = status(out)
        to.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=to.parent) as work:
            stage = Path(work)
            state = _pack(out, stage, state)
            to.mkdir(exist_ok=True)
            for item in sorted(stage.iterdir(), key=lambda p: p.name == "SHA256SUMS"):
                with item.open("rb") as src, (to / item.name).open("xb") as dest:
                    shutil.copyfileobj(src, dest)
    return {"to": str(to), "files": {path.name: path.stat().st_size for path in sorted(to.iterdir())}, **state}


# why a line does not fit what progress says of its design, and what settles it
STRAYS = {
    "unnoted": "还没有进度行（写完记录、还没记进度时被中断）；先用原来的命令接着跑一次",
    "newer": "有比进度更新的一次尝试（重试途中被中断）；用原来的命令加 --retry 再跑一次",
    "erred": "最后一次尝试出错；用原来的命令加 --retry 再跑一次",
    "foreign": "不属于本批次（扫参文件、种子或采样方法不同，或编号、尝试号不对）；请保留这个批次并上报，不要手工删行",
}
NAMED_MAX = 10                  # designs a refusal names


def _designs(indexes) -> str:
    listed = sorted(set(indexes), key=lambda i: (type(i) is not int, i if type(i) is int else str(i)))
    more = f" 等 {len(listed)} 个" if len(listed) > NAMED_MAX else ""
    return "设计 " + "、".join(str(i) for i in listed[:NAMED_MAX]) + more


def _stray(origin: dict, state: dict, row: dict | None) -> str | None:
    """Which of STRAYS a line is, or None when progress knows its design and its attempt."""
    index, attempt = origin.get("index"), origin.get("attempt")
    if (origin["what"] != "sweep" or origin.get("space") != state["space"][:16] or origin.get("seed") != state["seed"]
            or origin.get("sampler") != SAMPLER or type(index) is not int or not 0 <= index < state["count"]
            or type(attempt) is not int or attempt < 1):
        return "foreign"
    if row is None:
        return "unnoted"
    if attempt > int(row.get("attempt", 1)):
        return "foreign" if row["status"] == DONE else "newer"       # a finished design is never tried again
    return "erred" if row["status"] == ERROR else None


def _old_row(row: dict) -> bool:
    """A progress row written before rows said which lines they confirm: neither field is there."""
    return "run" not in row and "rows" not in row


def _picked(row: dict, lines: list[tuple]) -> tuple[list, str | None]:
    """The lines of one design that its progress row confirms, and why they cannot be told (then none are).
    ``lines`` are the design's readable lines: (attempt, case, row digest, written, run)."""
    attempt, cases, count = int(row.get("attempt", 1)), row.get("cases"), row.get("lines")
    if type(count) is not int or count < 1 or count != cases:
        return [], "的有效工况数与进度不符（进度行里行数和工况数对不上，或没有写）"
    if _old_row(row):
        picked = [item for item in lines if item[0] == attempt]
        if any(item[4] is not None for item in picked):
            return [], "的记录带着轮次标记，进度行却没有写明确认的是哪一轮"
        names = [item[1] for item in picked]
        twice = sorted({str(name) for name in names if names.count(name) > 1})
        if twice:
            return [], (f"第 {attempt} 次尝试的记录不止一轮（进度记了 {count} 行，实际有 {len(picked)} 行，重复的工况："
                        f"{'、'.join(twice)}），进度是旧版程序记的，没有写明确认的是哪一轮")
        if len({item[3] for item in picked}) > 1:            # one run's lines are appended together, with one time
            return [], f"第 {attempt} 次尝试的记录不是同一次写入的，进度是旧版程序记的，分不清确认的是哪一轮"
        if len(picked) != count:
            return [], f"的有效工况数与进度不符（进度记了 {count} 行，实际有 {len(picked)} 行）"
    else:
        run, named = row.get("run"), row.get("rows")
        if (not isinstance(run, str) or not run or not isinstance(named, list)
                or not all(isinstance(digest, str) for digest in named) or len(set(named)) != len(named)
                or len(named) != count):
            return [], "的进度行不完整（run 和 rows 必须都在，且与行数一致），不能确认是哪几行记录"
        found = {item[2]: item for item in lines if item[2] in named}
        if len(found) != count:
            return [], (f"的进度确认了 {count} 行记录，其中 {count - len(found)} 行找不到或已读不出（写好以后被损坏）；"
                        "--retry 不会重跑已完成的设计")
        own = {item[2] for item in lines if item[4] == run}
        if own != set(found) or any(item[0] != attempt for item in found.values()):
            return [], "的进度点名的记录和它写的轮次标记（run）不是同一轮"
        picked = list(found.values())
    names = [item[1] for item in picked]
    if not all(names) or len(set(names)) != len(names):
        return [], "缺工况名或工况重复"
    return picked, None


def _confirmed(out: Path) -> tuple[set, dict]:
    """The row digests of the lines to hand over, and what else the store holds.

    The data are the lines progress confirms.  A design's row says which run it confirms (``run``) and names the
    lines that run appended (``rows``); both must be there and agree with the lines, each line must be found
    whole, and those are the design's data whatever else is readable.  What else is there is left out and
    counted: a line cut off by a power loss (not JSON), a line of a run progress never confirmed (the power
    went, or a worker outlived its parent, before the row was written, and the design ran again), the lines of
    an earlier attempt.  Nothing is handed over when

    1. a line reads as JSON but is not a whole record of this format (``sim_records.problems``: its content
       against its row digest, its time as a time), or was made as a held-out run;
    2. a line belongs to no design progress knows, to a newer attempt than progress confirms, or to a design
       whose last attempt ended in an error (STRAYS says what settles each);
    3. a line progress names is missing or cannot be read (it was damaged after it was written), or is not of
       the run the row says;
    4. a row written before rows named their lines (neither field) cannot be matched to one run: a line of the
       store cannot be read, or the attempt has more or fewer lines than the row counts, a case twice, lines
       written at different times, or lines that do carry a run.  What such a row confirmed cannot be proved
       beyond that: one whole run in the place of another looks the same."""
    from . import sim_records
    state, rows = _read_state(out), progress(out)
    torn = valid = 0
    malformed: list[tuple] = []                  # (design, what is wrong), of lines that read as JSON
    held: dict[str, int] = {}
    strays: dict[str, set] = {}
    sources: set[str] = set()
    seen: dict[int, list[tuple]] = {}            # design: (attempt, case, row digest, written, run)
    store = out / sim_records.FOLDER
    for record, _, _, wrong, decoded in sim_records.scan(store):
        if not decoded:
            torn += 1
            continue
        if wrong:
            origin = record.get("origin") if isinstance(record, dict) else None
            malformed.append((origin.get("index") if isinstance(origin, dict) else None, wrong[0]))
            continue
        valid += 1
        origin = record["origin"]
        if origin["what"] not in sim_records.TRAINABLE:
            held[origin["what"]] = held.get(origin["what"], 0) + 1
            continue
        files = record["source"] if isinstance(record["source"], dict) else {}
        sources.update(f"{kind}-{str(files.get(kind))[:24]}.json.gz" for kind in ("table", "spec"))
        index = origin.get("index")
        why = _stray(origin, state, rows.get(index) if type(index) is int else None)
        if why:
            strays.setdefault(why, set()).add(index if type(index) is int else str(index))
            continue
        seen.setdefault(index, []).append((origin["attempt"], record["condition"].get("name"), record["row"],
                                           record["written_utc"], origin.get("run")))
    if malformed:
        named = [index for index, _ in malformed if type(index) is int]
        whose = f"，涉及{_designs(named)}" if named else ""
        raise SweepError(f"有 {len(malformed)} 行记录读得出但格式不对（不是断电留下的残行）{whose}。第一处：{malformed[0][1]}。"
                         "请先核对本批记录，不要手工改行或删行")
    if held:
        raise SweepError(f"记录里有留出来源 {held}，不能当数据交付，请先核对本批记录")
    lost = sum(1 for name in sources if not (store / sim_records.SOURCES / name).is_file())
    if lost:
        raise SweepError(f"有 {lost} 处源文件缺失或损坏，交付后无法复算，请先核对本批记录")
    if not seen and not strays:
        raise SweepError("没有可交付的记录")
    if strays:
        raise SweepError("；".join(f"{_designs(strays[why])} 的记录与本批次进度不符：{told}"
                                  for why, told in STRAYS.items() if why in strays)
                         + ("" if set(strays) == {"foreign"} else "。跑完看 status 里的 error、failed、left 再打包"))
    old = [i for i, row in rows.items() if row["status"] != ERROR and _old_row(row)]
    if old and torn:
        raise SweepError(f"记录里有 {torn} 行读不出，而{_designs(old)} 的进度是旧版程序记的，没有写明确认的是哪几行，"
                         "分不清这些设计的记录是否完整，不能打包；数据可用 python -m circuit_drawer.sim_records "
                         "collect 汇出后核对（它不对照进度，不能直接当交付包）")
    chosen: set = set()
    faults: dict[int, str] = {}
    unconfirmed = 0
    for index, row in sorted(rows.items()):
        if row["status"] == ERROR:
            continue
        lines = seen.get(index, [])
        picked, fault = _picked(row, lines)
        if fault:
            faults[index] = fault
            continue
        unconfirmed += sum(1 for item in lines if item[0] == int(row.get("attempt", 1))) - len(picked)
        chosen.update(item[2] for item in picked)
    if faults:
        first = min(faults)
        others = f"；另有{_designs(i for i in faults if i != first)} 也对不上" if len(faults) > 1 else ""
        raise SweepError(f"设计 {first} {faults[first]}{others}。不能打包；请保留这个批次并上报设计号，不要手工删行")
    if not chosen:
        raise SweepError("没有可交付的记录")
    return chosen, {"lines": valid, "broken": torn, "torn_lines": torn, "unconfirmed_lines": unconfirmed}


def _pack(out: Path, to: Path, state: dict) -> dict:
    import gzip
    import tarfile
    from contextlib import ExitStack
    from . import sim_records
    store = out / sim_records.FOLDER
    if not store.is_dir():
        raise SweepError("没有可交付的记录")
    # nothing is appended while the lines are chosen and copied: one view of the store, not two (a worker that
    # outlived its parent may still be writing)
    with ExitStack() as quiet:
        try:
            quiet.enter_context(sim_records._locked(store))
        except sim_records.RecordError:
            raise SweepError("记录正被另一个进程写入，等了一会儿仍没有写完；稍后再打包") from None
        chosen, found = _confirmed(out)
        counts = sim_records.collect([store], to / "records.jsonl", only=chosen)
    if counts["source_errors"]:
        raise SweepError(f"有 {counts['source_errors']} 处源文件缺失或损坏，交付后无法复算，请先核对本批记录")
    if counts["kept"] != len(chosen):
        raise SweepError(f"汇集出 {counts['kept']} 行，进度确认的是 {len(chosen)} 行，两者不符，请先核对本批记录")
    with open(to / "records.jsonl", "rb") as plain, open(to / "records.jsonl.gz", "wb") as raw:
        with gzip.GzipFile(filename="records.jsonl", mode="wb", fileobj=raw, mtime=0) as packed:
            shutil.copyfileobj(plain, packed)
    (to / "records.jsonl").unlink()
    sources = to / sim_records.SOURCES
    with tarfile.open(to / "sources.tar.gz", "w:gz") as tar:
        if sources.is_dir():
            for path in sorted(sources.iterdir()):
                tar.add(path, arcname=f"{sim_records.SOURCES}/{path.name}")
    shutil.rmtree(sources, ignore_errors=True)
    for name in (PROGRESS, STATE):
        if (out / name).is_file():
            shutil.copyfile(out / name, to / name)
    state = {**{k: v for k, v in state.items() if k not in ("folder", "free_gb", "folder_mb", "designs_mb")},
             **found, "collected": counts, "packed_utc": _now()}
    (to / "status.json").write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    sums = []
    for path in sorted(to.iterdir()):
        sums.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}")
    (to / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")
    return state


# ---------------------------------------------------------------- command line
def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="python -m circuit_drawer.sim_sweep",
                                     description="扫参攒仿真记录：不经模型，自动生成设计、仿真、存记录，可断点续跑")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="只列出要跑的设计，不仿真")
    p.add_argument("sweep", help="扫参文件")
    p.add_argument("--count", type=int, default=10)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--first", type=int, default=0)
    p.add_argument("--csv", default=None, help="把各设计的取值写成 CSV")
    p = sub.add_parser("run", help="跑（或接着跑）一批设计")
    p.add_argument("sweep", help="扫参文件")
    p.add_argument("--out", required=True, help="这批数据的文件夹；同一文件夹再跑就是接着跑")
    p.add_argument("--count", type=int, required=True, help="设计总数（编号 0 到 count-1）")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--first", type=int, default=0)
    p.add_argument("--jobs", type=int, default=1, help="同时跑几个设计，默认 1")
    p.add_argument("--keep", choices=KEEP, default="records",
                   help="records：只留记录（有工况没跑成的设计留下小文件）；small：每个设计留小文件；all：波形也留")
    p.add_argument("--retry", action="store_true", help="把有工况没跑成和出错的设计重跑一遍，新记录注明替换哪条")
    p.add_argument("--min-free-gb", type=float, default=MIN_FREE_GB, help="磁盘剩余低于它就停")
    p.add_argument("--max-hours", type=float, default=None, help="跑满这么久就停")
    p.add_argument("--ngspice", default=None)
    p = sub.add_parser("status", help="看一个扫参文件夹跑到哪了")
    p.add_argument("out")
    p = sub.add_parser("pack", help="把一个扫参文件夹的记录打成交付包（几份压缩文件）")
    p.add_argument("out")
    p.add_argument("--to", required=True, help="放交付包的新空文件夹")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "plan":
            space = load(args.sweep)
            designs = [design(space, args.seed, i) for i in range(args.first, args.first + args.count)]
            if args.csv:
                names = list(designs[0]["values"])
                with open(args.csv, "w", encoding="utf-8", newline="\n") as stream:
                    stream.write(",".join(["index", *names]) + "\n")
                    for made in designs:
                        stream.write(",".join([str(made["index"]), *(repr(made["values"][n]) for n in names)]) + "\n")
            print(json.dumps({"sweep": space["name"], "space": space["_digest"][:16], "sampler": SAMPLER,
                              "seed": args.seed, "designs": designs[:20]}, ensure_ascii=False, indent=1))
        elif args.cmd == "run":
            result = run(args.sweep, args.out, count=args.count, seed=args.seed, first=args.first, jobs=args.jobs,
                         keep=args.keep, retry=args.retry, min_free_gb=args.min_free_gb, max_hours=args.max_hours,
                         ngspice=args.ngspice)
            print(json.dumps(result, ensure_ascii=False, indent=1))
            return 3 if result["stopped"] else 0
        elif args.cmd == "pack":
            print(json.dumps(pack(args.out, args.to), ensure_ascii=False, indent=1))
        else:
            print(json.dumps(status(args.out), ensure_ascii=False, indent=1))
    except (OSError, SweepError) as exc:
        print(f"扫参：{exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
