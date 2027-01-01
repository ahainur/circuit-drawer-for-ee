"""What a simulation tool hands an MCP client: the readings and where the data is, not every sample.

A run keeps everything on disk: its waveform CSV, run.json (the whole result, display
samples included) and, for a background job, jobs/<id>.json.  Inlining the display
samples made one simulate_candidate answer 0.4 MB for a Buck and 1.9-2.7 MB for a
16-switch converter (100 000 to 750 000 tokens), far past what MCP clients accept.
The MCP answer therefore keeps the readings (regrouped one row per signal, values
untouched), a coarse overview of each waveform and the paths; whatever is still too
long is left out field by field and named in ``omitted``, and read_result pages
through the saved record on demand.  The editors and the Python API keep the full
result; nothing here changes a reading or a verdict.
"""

from __future__ import annotations

import json
import math
from itertools import islice
from pathlib import Path
from uuid import uuid4

import pydantic_core

# Characters of one MCP answer (compact JSON, the text the client hands the model).
# Budget the text block itself. Token counts depend on the client and the text;
# the MCP transport also includes a structured copy of the same result.
MAX_RESULT_CHARS = 20_000
# Overview of a waveform: the whole run cut into buckets of [t_start, min, max].
# The buckets are shared by all waveforms of one answer, at least 4 and at most 12 each.
OVERVIEW_BUCKETS = 96
OVERVIEW_MIN, OVERVIEW_MAX = 4, 12
# Significant digits of an overview value: enough to see a trend; readings keep full precision.
OVERVIEW_DIGITS = 4
# A group whose largest sub-group holds at least this share of it is opened before it is
# dropped, so display samples go before the waveform entries that carry them.
DESCEND_SHARE = 0.4
# read_result refuses records larger than this (a run.json is a few MB at most).
MAX_RECORD_BYTES = 512 * 1024 * 1024
# Groups smaller than this are left out only once no larger one remains: each costs a line of omitted.
SMALL_GROUP = 300
READ_NOTE = ("用 read_result 按返回的记录路径和 omitted 中的位置读回明细。把位置里的 * 换成从 0 开始的列表序号。")
SAMPLES_NOTE = ("波形只给读数（readings：取样窗内每个通道的平均、有效值、最小、最大、峰峰）和整段概貌（overview："
                "整段分段的 [起始时刻, 最小, 最大]，只供看趋势，不是读数）；逐点数据在 waveforms[].data_ref 的 CSV。"
                "要读数用 measure_waveform，要图用 export_waveform_figure，要原来的显示采样点用 "
                "read_result(path=record, part=waveforms[].samples_at)")
# Fields the shortening keeps while anything else can go: what a row is, its verdict and value,
# the readings, the paths the next call needs, and the design-first feedback (what the last change
# did, the margins, surge and current-limit warnings, what evidence is still missing).
KEPT = frozenset({
    "id", "case", "indicator", "signal", "name", "label", "status", "value", "unit", "values", "margin",
    "converged", "not_converged", "verdict", "error", "summary", "note", "notes", "next_step", "next_steps",
    "path", "file", "figure", "waveforms", "data_ref", "record", "job_id", "run_id", "candidate_id",
    "template", "template_title", "template_alias", "simulation_note", "template_simulation_note", "changes",
    "tool", "readings", "window", "window_s", "missing", "design_change", "design_margin",
    "formal_evidence", "inrush", "load_rating", "input_limit", "auto_run", "ref", "part", "loss_library",
})
# Reports whose rows the next call reads, opened field by field and never left out whole: choose_parts of an
# 8-switch circuit without the loss library lost its whole parts report, the parts that fit, what was missing
# and why (review of #470, blocking 2).
OPENED = frozenset({"parts"})
# Tools whose answers are simulation results or records of them (mcp_server.py applies this).
RESULT_TOOLS = frozenset({
    "simulate_candidate", "identify_modes", "job_status", "run_design_cases", "stress_table",
    "efficiency_estimate", "choose_parts", "design_magnetics", "export_simulation_model", "analyse_loop",
    "measure_waveform", "recheck_half_step", "check_steady", "extend_run", "compare_models", "plan_evidence",
    "generate_firmware", "check_device_meter", "check_setpoint_sweep", "cleanup_outputs", "read_result",
})


def text_of(value) -> str:
    """The JSON text the client receives (the SDK's own encoder, without indentation)."""
    return pydantic_core.to_json(value, fallback=str).decode()


def size(value) -> int:
    return len(text_of(value))


def escape(key) -> str:
    return str(key).replace("~", "~0").replace("/", "~1")


def _round(value, digits=OVERVIEW_DIGITS):
    if isinstance(value, float) and math.isfinite(value) and value:
        return float(f"{value:.{digits}g}")
    return value


def _overview(points, buckets):
    """[[t_start, min, max], ...] of display samples [[t, v], ...] cut into equal time buckets."""
    pts = [p for p in points if isinstance(p, (list, tuple)) and len(p) == 2
           and all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in p)]
    if len(pts) < 2:
        return None
    t0, t1 = pts[0][0], pts[-1][0]
    if not t1 > t0:
        return None
    rows = [None] * buckets
    for t, v in pts:
        k = min(buckets - 1, int((t - t0) / (t1 - t0) * buckets))
        row = rows[k]
        rows[k] = [v, v] if row is None else [min(row[0], v), max(row[1], v)]
    return [[_round(t0 + k * (t1 - t0) / buckets, 7), _round(r[0]), _round(r[1])]
            for k, r in enumerate(rows) if r is not None]


def _waveforms(waves, prefix=""):
    """Each waveform without its display samples; the whole run's overview takes their place."""
    entries = [w for w in waves if isinstance(w, dict)]
    buckets = max(OVERVIEW_MIN, min(OVERVIEW_MAX, OVERVIEW_BUCKETS // max(1, len(entries))))
    out = []
    for i, wave in enumerate(waves):
        if not isinstance(wave, dict) or not any(k in wave for k in ("samples", "window_samples")):
            out.append(wave)
            continue
        entry = {k: v for k, v in wave.items() if k not in ("samples", "window_samples")}
        overview = _overview(wave.get("samples") or wave.get("window_samples") or [], buckets)
        if overview:
            entry["overview"] = overview
        key = "samples" if "samples" in wave else "window_samples"
        entry["samples_at"] = f"{prefix}/waveforms/{i}/{key}"
        out.append(entry)
    return out


_ROW_KEYS = ("signal", "unit", "window", "note", "flag", "conditions")


def _readings(metrics, run_id):
    """The window metrics regrouped one row per signal: {signal, unit, mean, rms, min, max, ...}.

    Every value is kept as measured.  Rows whose window, note or flag differ from the common
    ones keep them; anything that does not fit this shape leaves the list as it was (None).
    """
    if not isinstance(metrics, list) or not metrics:
        return None
    windows = {}
    for m in metrics:
        if (not isinstance(m, dict) or not isinstance(m.get("name"), str) or m["name"] in _ROW_KEYS
                or m.get("run_id", run_id) != run_id or set(m) - {"name", "value", "run_id", *_ROW_KEYS}):
            return None
        key = json.dumps(m.get("window"), sort_keys=True)
        windows[key] = windows.get(key, 0) + 1
    common = json.loads(max(windows, key=windows.get))
    rows = {}
    for m in metrics:
        key = (m.get("signal"), m.get("unit"), json.dumps(m.get("window"), sort_keys=True), m.get("note"),
               json.dumps(m.get("flag")), json.dumps(m.get("conditions"), sort_keys=True))
        row = rows.get(key)
        if row is None:
            row = rows[key] = {"signal": m.get("signal"), "unit": m.get("unit")}
            if m.get("window") != common:
                row["window"] = m.get("window")
            if m.get("note") not in (None, "sample_window"):
                row["note"] = m.get("note")
            if m.get("flag") is not None:
                row["flag"] = m.get("flag")
            if m.get("conditions") is not None:
                row["conditions"] = m["conditions"]
        if m["name"] in row:
            return None
        row[m["name"]] = m.get("value")
    return {"window": common, "rows": list(rows.values())}


def _groups(nodes):
    """Children of the given nodes grouped by key; a list's items share the key "*"."""
    groups = {}
    for node in nodes:
        if isinstance(node, dict):
            for key, value in node.items():
                groups.setdefault(escape(key), []).append(value)
        elif isinstance(node, list):
            groups.setdefault("*", []).extend(node)
    return groups


def _records(value) -> bool:
    """A list of dicts: rows (cases, verdicts, files) to be thinned field by field, never dropped whole."""
    return isinstance(value, list) and bool(value) and all(isinstance(x, dict) for x in value)


def _collect(nodes, prefix, out, protect, least):
    """{pattern: (total characters, droppable)} for every key pattern below ``nodes``."""
    for key, members in _groups(nodes).items():
        if protect and key in KEPT:
            continue
        path = f"{prefix}/{key}"
        total = sum(size(m) for m in members)
        droppable = (key != "*" and key not in OPENED and not all(_records(m) for m in members)
                     and total >= least)
        out[path] = (total, droppable)
        inner = [m for m in members if isinstance(m, (dict, list))]
        if inner:
            _collect(inner, path, out, protect, least)


def _heaviest(root, protect=True, least=0):
    """The pattern (/key/*/key) whose values together are the largest thing worth dropping.

    A pattern is left for its own largest part when that part holds DESCEND_SHARE of it, so the
    detail of a group goes before the group.  Rows (a list of dicts) lose fields, not whole rows;
    KEPT fields (identity, verdicts, readings, file paths) stay while anything else can go.
    """
    found = {}
    _collect([root], "", found, protect, least)
    candidates = {p: t for p, (t, ok) in found.items() if ok}
    if not candidates:
        return None
    best = max(candidates, key=candidates.get)
    while True:
        below = {p: t for p, t in candidates.items() if p.startswith(best + "/")}
        if not below:
            return best
        deeper = max(below, key=below.get)
        if below[deeper] < DESCEND_SHARE * candidates[best]:
            return best
        best = deeper


def _drop(node, parts):
    """Remove every key matching the pattern parts (omitted names them)."""
    if not parts:
        return
    head, rest = parts[0], parts[1:]
    if head == "*":
        if isinstance(node, list):
            for item in node:
                _drop(item, rest)
        return
    if not isinstance(node, dict):
        return
    key = head.replace("~1", "/").replace("~0", "~")
    if key not in node:
        return
    if rest:
        _drop(node[key], rest)
    else:
        del node[key]


def shrink(value, budget=MAX_RESULT_CHARS):
    """A copy of ``value`` within ``budget`` characters and the patterns left out, in the order dropped."""
    if size(value) <= budget:
        return value, []
    out = json.loads(text_of(value))
    omitted = []
    # first the larger groups outside KEPT, then the small ones, then KEPT fields as a last resort
    for protect, least in ((True, SMALL_GROUP), (True, 1), (False, 1)):
        while size(out) > budget:
            pattern = _heaviest(out, protect, least)
            if pattern is None:
                break
            before = size(out)
            _drop(out, pattern.split("/")[1:])
            removed = before - size(out)
            if not removed:
                break
            omitted.append({"part": pattern, "chars": removed})
        if size(out) <= budget:
            break
    return out, omitted


def _record_of(result):
    """The run.json a run_candidate result was saved to, when it is that same result."""
    run_id = result.get("run_id")
    for item in result.get("files") or []:
        path = item.get("path") if isinstance(item, dict) else None
        if run_id and path and Path(path).name == "run.json" and Path(path).parent.name == f"run-{run_id}":
            return path
    return None


def _compact(result, prefix=""):
    """A run's waveforms and window metrics in their short form (a new dict; ``result`` is untouched).

    Only results that carry waveforms (simulate_candidate, identify_modes) are changed here, so
    one tool always answers in one shape; other tools' metrics stay as they are.
    """
    out = dict(result)
    if not isinstance(out.get("waveforms"), list) or not out["waveforms"]:
        return out
    waves = _waveforms(out["waveforms"], prefix)
    if waves != out["waveforms"]:
        out["waveforms"] = waves
        out["waveform_note"] = SAMPLES_NOTE
    readings = None if "readings" in out else _readings(out.get("metrics"), out.get("run_id"))
    if readings is not None:
        del out["metrics"]
        out["readings"] = readings
    return out


def _omitted_parts(omitted, prefix, compact, original):
    """Name fields in the saved record, including the sources of presentation-only fields."""
    parts = {}
    for item in omitted:
        part = item["part"]
        if part == "/waveform_note" and "waveform_note" not in original:
            continue
        keys = part.split("/")[1:]
        if keys[0] == "readings" and "readings" in compact and "readings" not in original:
            part = "/metrics"
        if keys[:3] in (["waveforms", "*", "overview"], ["waveforms", "*", "samples_at"]):
            part = "/waveforms"
        path = prefix + part
        parts[path] = parts.get(path, 0) + item["chars"]
    return [{"part": path, "chars": chars} for path, chars in parts.items()]


def for_client(tool, result, output_dir, *, budget=MAX_RESULT_CHARS, record=None, prefix=""):
    """The answer an MCP client gets for ``result`` of ``tool``; a too-long remainder is saved and named.

    ``record``/``prefix``: where this same result already lies on disk (a run's run.json, or a job
    record with the result under /result); without one, a result that had to be cut is written to
    mcp-results/ first.  ``result`` itself is never changed (a job keeps returning it whole).
    """
    if not isinstance(result, dict) or tool == "read_result":
        return result
    if tool == "job_status" and isinstance(result.get("result"), dict):
        inner_record, inner_prefix = _record_of(result["result"]), ""
        job_file = Path(output_dir) / "jobs" / f"{result.get('job_id')}.json"
        if inner_record is None and job_file.is_file():
            inner_record, inner_prefix = str(job_file), "/result"
        view = {**result, "result": None}
        inner_budget = budget - size(view) + size(None)
        if inner_budget > 0:
            view["result"] = for_client(result.get("tool"), result["result"], output_dir,
                                        budget=inner_budget, record=inner_record, prefix=inner_prefix)
            if size(view) <= budget:
                return view
        if job_file.is_file():
            record, prefix = str(job_file), ""
    record = record or _record_of(result)
    if record is None:
        prefix = ""
    # the keys this answer adds; a result that already uses one of them gets them under mcp_
    own = "mcp_" if {"record", "record_part", "omitted", "read_note"} & set(result) else ""
    compact = _compact(result, prefix)
    changed = compact.get("waveforms") is not result.get("waveforms") or (
        "metrics" in result and "metrics" not in compact)
    if not changed and size(compact) <= budget:
        return compact
    if record is None:
        folder = Path(output_dir) / "mcp-results"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{tool or 'result'}-{uuid4().hex}.json"
        path.write_text(text_of(result), encoding="utf-8")
        record = str(path)
    # save_run_record appends the record's own checksum to the reply after writing the file.
    # It cannot be read back from that file. Keep this last entry in the answer in full.
    files = compact.get("files")
    record_entry = None
    if (not prefix and isinstance(files, list) and files and isinstance(files[-1], dict)
            and files[-1].get("path") == record and Path(record).name == "run.json"):
        record_entry = files[-1]
        compact["files"] = files[:-1]
    room = budget
    for _ in range(4):
        out, omitted = shrink(compact, room)
        out = dict(out)
        if record_entry is not None:
            out["files"] = [*out.get("files", []), record_entry]
        if omitted:
            out[own + "omitted"] = _omitted_parts(omitted, prefix, compact, result)
            out[own + "read_note"] = READ_NOTE
        out[own + "record"] = record
        if prefix:
            out[own + "record_part"] = prefix
        over = size(out) - budget
        if over <= 0:
            return out
        room -= over + 200
    # Even the names of omitted fields or a long list of empty rows can exceed one reply.
    out = {own + "record": record, own + "read_note": READ_NOTE,
           own + "omitted": [{"part": prefix, "chars": size(compact)}]}
    if record_entry is not None:
        out["files"] = [record_entry]
    if prefix:
        out[own + "record_part"] = prefix
    return out


def _pointer(value, part):
    if part in ("", "/"):
        return value
    if not part.startswith("/"):
        raise ValueError("part 写 JSON 位置，以 / 开头，例如 /waveforms/0/samples；整份结果写空串")
    for raw in part.split("/")[1:]:
        key = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list):
            if not key.isdigit() or int(key) >= len(value):
                raise ValueError(f"位置 {part} 不存在：{key} 不是这个列表的序号（共 {len(value)} 项，从 0 起）")
            value = value[int(key)]
        elif isinstance(value, dict):
            if key not in value:
                keys = "、".join(list(value)[:30])
                raise ValueError(f"位置 {part} 不存在：没有 {key}；这一层有 {keys}")
            value = value[key]
        else:
            raise ValueError(f"位置 {part} 不存在：{key} 的上一层已是单个值")
    return value


def read(path: Path, part: str = "", offset: int = 0, budget=MAX_RESULT_CHARS) -> dict:
    """Read a page from the original record, including its path and paging metadata in the budget."""
    if type(offset) is not int or offset < 0:
        raise ValueError("offset 须为非负整数")
    if path.suffix.lower() != ".json" or not path.is_file():
        raise ValueError("path 写工具答案里 record 给出的 JSON 文件（run.json、jobs/<id>.json 或 mcp-results/ 下的文件）")
    if path.stat().st_size > MAX_RECORD_BYTES:
        raise ValueError(f"文件超过 {MAX_RECORD_BYTES // 1048576} MB，不是本工具的结果记录")
    value = _pointer(json.loads(path.read_text(encoding="utf-8")), part or "")
    out = {"path": str(path), "part": part or ""}
    prefix = "" if part in (None, "/") else part
    if not isinstance(value, list) and not offset and size({**out, "value": value}) <= budget:
        return {**out, "value": value}
    if not isinstance(value, (dict, list, str)) or offset > len(value):
        raise ValueError("offset 超出这段记录的长度")
    count = len(value)
    if isinstance(value, dict) and offset == 0:
        preview, dropped = shrink(value, budget - size(out))
        reply = {**out, "value": preview, "read_note": "omitted 里的位置可以再往下读",
                 "omitted": [{**o, "part": prefix + o["part"]} for o in dropped]}
        if size(reply) <= budget:
            return reply
    # If the names of all omitted fields will not fit, page the object's keys instead.
    field = "keys" if isinstance(value, dict) else "value"
    is_text = isinstance(value, str)
    out.update({"total_chars" if is_text else "total_items": count, "offset": offset,
                "next_offset": count, field: "" if is_text else []})
    room = budget - size(out) - len("null")  # the final cursor may be null instead of a number
    if room < 1:
        raise ValueError("文件路径和 JSON 位置太长，无法在一页中返回")
    if is_text:
        low, high = 0, min(room, count - offset)
        while low < high:
            mid = (low + high + 1) // 2
            if size(value[offset:offset + mid]) - 2 <= room:
                low = mid
            else:
                high = mid - 1
        if not low and offset < count:
            raise ValueError("文件路径和 JSON 位置太长，无法在一页中返回")
        out[field] = value[offset:offset + low]
        end = offset + low
    else:
        end = offset
        for item in islice(value, offset, None):
            cost = size(item) + 1
            if cost > room:
                if end == offset:
                    # The item itself needs several pages. Read it by its original index.
                    if field == "keys":
                        raise ValueError("这一项的字段名过长，无法在一页中返回")
                    out["omitted"] = [{"part": f"{prefix}/{offset}", "chars": cost - 1}]
                    end += 1
                break
            out[field].append(item)
            room -= cost
            end += 1
    out["next_offset"] = end if end < count else None
    if size(out) > budget:
        raise ValueError("文件路径和 JSON 位置太长，无法在一页中返回")
    return out
