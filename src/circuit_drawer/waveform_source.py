"""Bind waveform bytes to the ngspice program that produced them."""
import hashlib
import json
import re


def run_signature(deck, engine=None):
    from .digital_spice import trace_columns
    from .spice import as_run, read_trtol_as_run
    # The sampled controller executes inside .control. The first line is the
    # drawing title; other comment lines describe the drawing for humans.
    # The text is taken as ``engine`` (default: the configured ngspice) runs it: an old one drops the
    # tighter truncation-error factor, and its waveform must not pass for a tight run.
    executable = [line for line in as_run(deck.text, engine).splitlines()[1:] if line.strip() and not line.lstrip().startswith("*")]
    program = [executable, deck.pin_nodes, deck.columns, trace_columns(deck.digital_loop) if deck.digital_loop else []]
    # The fine window runs outside the base deck. Include None too: an old signature cannot
    # distinguish a single-rate run from one with a different tail.
    program.append({"fine": deck.fine})
    read = read_trtol_as_run(deck, engine)
    if read:
        # a fine record window or the last part of a run in parts reads with its own factor; one that starts earlier
        # (at the first event, at a batch case's reading) says from when
        program.append({"read_trtol": read, **({"read_from": deck.read_from} if deck.read_from != deck.read_from_plan else {})})
    return hashlib.sha256(json.dumps(program, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def source_file(csv):
    return csv.with_suffix(csv.suffix + ".source.json")


def write_run_sources(deck, files, engine=None):
    signature = run_signature(deck, engine)
    records = {}
    for ext in ("csv", "digital.csv"):
        if ext not in files:
            continue
        csv = files[ext]
        sha = hashlib.sha256()
        with csv.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                sha.update(block)
        record = {"kind": "ngspice", "signature": signature, "sha256": sha.hexdigest()}
        path = source_file(csv)
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        records[ext + ".source.json"] = path
    return records


WINDOW_KEYS = {"kind", "signature", "sha256", "parent_sha256", "window_s"}
SCREENED = "quick-screen"
SCREENED_KEYS = {"kind", "sha256", "parent_sha256", "window_s"}
UNACCEPTED = "快速筛查，未验收"      # printed on every waveform figure drawn from a quick screening's record


def unaccepted(cfg) -> str | None:
    """What a waveform figure of these settings must say about its data: a quick screening's rows (quick_screen.py)
    are for looking at, and the mark goes wherever the settings go (the project, a composed figure, the editor)."""
    from .screen_mark import home, named
    if not isinstance(cfg, dict):
        return None
    source, file = cfg.get("run_source"), cfg.get("source")
    said = isinstance(source, dict) and source.get("kind") == SCREENED
    return UNACCEPTED if said or isinstance(file, str) and (named(file) or home(file) is not None) else None


def validate_source(record, sha):
    if record == {"kind": "external"}:
        return
    if isinstance(record, dict) and record.get("kind") == "ngspice-window":
        # channels of one window taken from a native record (waveform_publish): bound to the same run
        window = record.get("window_s")
        if (set(record) != WINDOW_KEYS or not isinstance(record["signature"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", record["signature"])
                or not isinstance(record["parent_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", record["parent_sha256"])
                or not isinstance(window, list) or len(window) != 2
                or not all(type(t) in (int, float) for t in window) or not window[0] < window[1]
                or not isinstance(sha, str) or record["sha256"] != sha):
            raise ValueError("波形 CSV 与运行记录不匹配：这份数据不是该运行记录里截出的那一段。")
        return
    if isinstance(record, dict) and record.get("kind") == SCREENED:
        # channels of one window taken from a quick screening's record (waveform_publish)
        window = record.get("window_s")
        if (set(record) != SCREENED_KEYS or not isinstance(record["parent_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", record["parent_sha256"])
                or not isinstance(window, list) or len(window) != 2
                or not all(type(t) in (int, float) for t in window) or not window[0] < window[1]
                or not isinstance(sha, str) or record["sha256"] != sha):
            raise ValueError("波形 CSV 与它的来源记录不匹配：这份数据不是该次快速筛查里截出的那一段。")
        return
    if (not isinstance(record, dict) or set(record) != {"kind", "signature", "sha256"}
            or record["kind"] != "ngspice" or not isinstance(record["signature"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", record["signature"])
            or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha) or record["sha256"] != sha):
        raise ValueError("波形 CSV 与运行记录不匹配，请载入同一次仿真的 CSV 和 .source.json。")


def imported_source(csv, sha, previous, external, uploaded=None, *, screened=None):
    """The record of origin of an imported CSV.  ``screened``: what screen_mark.origin says of a file that is a quick
    screening's; it stands whatever the caller ticked or sent along."""
    record = _imported(csv, sha, previous, external, uploaded)
    return screened if screened and (record or {}).get("kind") != SCREENED else record


def _imported(csv, sha, previous, external, uploaded):
    if csv is not None:
        record_file = source_file(csv)
        if record_file.is_file():
            record = json.loads(record_file.read_text(encoding="utf-8"))
            validate_source(record, sha)
            return record
    if uploaded is not None:
        validate_source(uploaded, sha)
        return uploaded
    if previous.get("sha256") == sha and "run_source" in previous:
        record = previous["run_source"]
        validate_source(record, sha)
        return record
    return {"kind": "external"} if external else None
