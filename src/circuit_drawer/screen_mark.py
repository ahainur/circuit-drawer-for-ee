"""How a file made from a quick screening (quick_screen.py) is told from a formal one, wherever it is copied to.

One rule for every way in: the project's import, the editor's upload, a reading, a half-step pair, the results page.
A file is a screening's when any of these holds:

1. it lies in a screening's own folder (``screen-`` and 32 hex digits);
2. its name says so: the data of a figure, and every snapshot an import makes of it, ends in ``_screening_<digest>.csv``;
3. what lies beside it says so.  Every paper a screening leaves about a data file is marked (``mark``), at any depth of
   its folder: the ``.source.json``, the ``compare.json`` of a switching window, the ``recheck-context.json``;
4. its bytes are those of a screening's record in the same workspace, whatever the copy is called and whatever lies
   beside it, unless it is a formal run's (below);
5. it is a figure with the mark written into the file: PNG, SVG and PDF get TOKEN, TeX prints the words themselves;
6. it is a saved project (JSON) whose waveform has such an origin, or the receipt or report that says so.

A formal run of the same case may write the same bytes: the averaged stage and the switching windows of a two-stage
case are run alike.  So equal bytes, and a paper with their digest, prove nothing about a copy.  Only two things do:

a. the original: it lies where a formal run of this workspace puts it, and that run's own papers are about these bytes
   (``_originals``);
b. a snapshot the tool took of an original (an import, the data of a figure): it has a snapshot's name, and its
   ``.source.json`` leads to the digest of an original of this workspace.  A plain ``ngspice`` one counts only while
   every screening with these bytes says so in its own.  An upload has no place and comes under any name: there the
   paper alone counts, and a screening never leaves such a paper, not even while it runs (``write_running``).

Any other copy stays with the screening, a copy made by hand of an original and its papers too.  A screening shares no
run with a batch either (run_records.LOOKING).

What is left: a record that was parted from everything beside it and taken to another workspace (or written anew by
another program) cannot be told from any other CSV; nor can a switching window taken there before its case came to an
end, whose ``compare.json`` is marked only then."""
from __future__ import annotations

import functools
import gzip
import hashlib
import json
import os
import re
import struct
import zlib
from pathlib import Path

from .waveform_source import SCREENED, SCREENED_KEYS, UNACCEPTED, source_file, unaccepted, validate_source

PREFIX = "screen-"          # a screening's own folder in the workspace: this and a uuid
OUTPUT = "agent-output"     # where a workspace keeps what its tools write
FORMAL = re.compile(r"(?:cases|run)-[0-9a-f]{32}")      # there: the folders of a batch and of a single simulation
_RUN = re.compile(r"(?:cases|run|screen)-[0-9a-f]{32}")
_ELSEWHERE: dict[Path, set[Path]] = {}      # workspace -> the output folders of another name it was opened with
TIER = "quick_screen"       # the ``tier`` of a screening's report and of the papers it leaves about its data
SEGMENT, CONTEXT = "compare.json", "recheck-context.json"   # model_compare.RECORD, half_step_local.CONTEXT
COPY = "_screening_"
_DIGESTS = re.compile(re.escape(COPY) + r"[0-9a-f]{16}(_[0-9a-f]{16})*$", re.IGNORECASE)
TOKEN = b"circuit-drawer:quick-screen"
FIGURES = (".png", ".svg", ".pdf", ".tex")
DATA = (".csv", ".csv.gz")
EDGE = 4096                 # the token lies this close to the start (PNG) or the end (SVG, PDF) of a file


def home(path) -> Path | None:
    """The screening folder a file lies in."""
    return next((folder for folder in Path(path).parents if re.fullmatch(PREFIX + "[0-9a-f]{32}", folder.name)), None)


def owns(path) -> bool:
    """Whether a file was made by a screening: its rows are for looking at, never evidence."""
    path = Path(path)
    if home(path) is not None:
        return True
    if path.suffix.lower() in FIGURES:
        return _figure(path)
    if path.suffix.lower() == ".json":
        return _project(path)
    return named(path) or _said(path) or _copied(path)


def named(name) -> bool:
    """Whether a data file's name (all that a browser sends of where an upload came from) says so."""
    return _DIGESTS.search(Path(name).stem) is not None


def paper_of(path: Path) -> dict | None:
    """What the ``.source.json`` beside a data file says."""
    return _read(source_file(path))


def _said(path: Path) -> bool:
    """Whether a paper beside a data file says so: its origin, or one about this name or these bytes."""
    if (paper_of(path) or {}).get("kind") == SCREENED:
        return True
    papers = [paper for name in (SEGMENT, CONTEXT) if (paper := _read(path.with_name(name))) and paper.get("tier") == TIER]
    return any(paper.get("csv") == path.name for paper in papers) or (
        any("sha256" in paper for paper in papers) and path.is_file() and _sha(path) in {p.get("sha256") for p in papers})


def _read(file: Path) -> dict | None:
    try:
        paper = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return paper if isinstance(paper, dict) else None


def _project(path: Path) -> bool:
    """A saved project whose waveform is a screening's, the receipt of its figure, or a screening's own report."""
    try:
        table = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    said = table.get("acceptance") if isinstance(table, dict) else None
    return isinstance(table, dict) and (unaccepted(table.get("waveform")) is not None or table.get("tier") == TIER
                                        or isinstance(said, dict) and said.get("printed") == UNACCEPTED)


def _figure(path: Path) -> bool:
    try:
        if path.suffix.lower() == ".tex":
            text = path.read_text(encoding="utf-8", errors="replace")
            return UNACCEPTED in text or TOKEN.decode() in text
        with path.open("rb") as stream:
            head = stream.read(EDGE)
            stream.seek(max(0, path.stat().st_size - EDGE))
            return TOKEN in head or TOKEN in stream.read()
    except OSError:
        return False


# ---------------------------------------------------------------- data files
def snapshot_name(stem: str, sha: str) -> str:
    """The name of a screening's data file: one digest, however many projects it went through."""
    return f"{_DIGESTS.sub('', stem)[:60]}{COPY}{sha[:16]}.csv"


def workspace(root: Path, output: Path) -> None:
    """A workspace opened with an output folder of its own choice: its screenings and runs are looked for there too."""
    if output != root / OUTPUT:
        _ELSEWHERE.setdefault(root, set()).add(output)


def origin(sha: str, span, parent_sha: str | None = None) -> dict:
    """What the ``.source.json`` beside a screening's data file says; ``span`` is its first and last instant."""
    return {"kind": SCREENED, "sha256": sha, "parent_sha256": parent_sha or sha, "window_s": [float(span[0]), float(span[1])]}


def _whole(path: Path) -> dict:
    """origin() of a screening's own file, all of it."""
    with (gzip.open if path.suffix == ".gz" else open)(path, "rb") as stream:
        next(stream, None)
        first = last = next(stream, b"")
        for line in stream:
            last = line if line.strip() else last
    return origin(_sha(path), [row.split(b",", 1)[0] for row in (first, last)])


def write_origin(path: Path, record: dict | None = None) -> None:
    """The ``.source.json`` beside a data file; without ``record`` the file is a screening's own, whole."""
    source_file(path).write_text(json.dumps(record or _whole(path)) + "\n", encoding="utf-8")


def write_running(path: Path, signature: str) -> None:
    """The ``.source.json`` of a record the screening still runs on from.  model_compare wants the run's signature in
    it, which the solver's own paper has; that one would pass for a formal run's in a copy made now.  ``mark`` leaves
    the signature out at the end."""
    write_origin(path, {**_whole(path), "signature": signature})


def write_paper(path: Path, paper: dict) -> None:
    """A paper of a screening about its data, marked."""
    fresh = path.with_name(path.name + ".tmp")          # a new file: another folder may hold a link to this one
    fresh.write_text(json.dumps({"tier": TIER, **paper}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(fresh, path)


def as_imported(record, sha: str, span) -> dict:
    """The origin an import keeps for a screening's file: the one that came with it, if it is whole and its own."""
    try:
        validate_source(record, sha)
        if record["kind"] == SCREENED:
            return record
    except (ValueError, TypeError, KeyError):
        pass
    return origin(sha, span)


def mark(folder: Path) -> None:
    """Everything a screening keeps in ``folder`` and below says where it comes from, so that a copy taken elsewhere
    still does: a ``.source.json`` beside each data file, a line in each other paper about one, the words or the token
    in each figure.  Going by what lies there, not by a list of names, no stage's files are left out.  What is marked
    already is passed over."""
    for path in sorted(p for p in Path(folder).rglob("*") if p.is_file()):
        if path.name.endswith(DATA):
            said = paper_of(path) or {}
            if said.get("kind") != SCREENED or set(said) != SCREENED_KEYS:
                try:
                    write_origin(path)
                except ValueError:      # no time in its first column: a table, which no reader takes for a waveform
                    pass
        elif path.name in (SEGMENT, CONTEXT):
            if (paper := _read(path)) and paper.get("tier") != TIER:
                write_paper(path, paper)
        elif path.suffix.lower() in FIGURES[:3] and not _figure(path):
            print_on_reading(path) if path.suffix.lower() == ".svg" and path.name.startswith("indicator-") else stamp(path)


def known(sha: str, size: int, folder: Path, record=None) -> bool:
    """Whether bytes sent without a path are a screening's: they say so, or one in the workspace of ``folder`` has them;
    ``record`` is the origin sent along with them, if any."""
    if isinstance(record, dict) and record.get("kind") == SCREENED and record.get("sha256") == sha:
        return True
    twins = _twins(size, folder, lambda: sha)
    return bool(twins) and not _taken(record, sha, twins, folder)


def _twins(size: int | None, folder: Path, sha) -> list[Path]:
    """The data files of the workspace's screenings with these bytes; ``sha`` is asked only when one has the size."""
    near = [path for path in _records(folder) if _size(path) == size] if size else []
    return [path for path in near if _sha(path) == sha()]


def _copied(path: Path) -> bool:
    """Whether a data file has the bytes of a screening's and is not a formal run's."""
    sha = functools.cache(lambda: _sha(path))
    twins = _twins(_size(path), path.parent, sha)
    if not twins or original(path, sha()):
        return False
    snapshot = path.name.endswith(f"_{sha()[:16]}.csv")         # WaveStore's and waveform_publish's names end so
    return not (snapshot and _taken(paper_of(path), sha(), twins, path.parent))


def original(path: Path, sha: str) -> bool:
    """Whether a file lies where a formal run of the workspace put it and is what that run wrote."""
    path = Path(os.path.abspath(path))
    return any((path, sha) in _originals(run) for run in _formal(path.parent) if run in path.parents)


def _taken(record, sha: str, twins: list[Path], folder: Path) -> bool:
    """Whether an origin is that of a snapshot of a formal run's original in the workspace of ``folder``."""
    if not isinstance(record, dict) or record.get("sha256") != sha:
        return False
    if record.get("kind") == "ngspice-window":
        digest = record.get("parent_sha256")
    elif record.get("kind") == "ngspice" and all((paper_of(p) or {}).get("kind") == SCREENED for p in twins):
        digest = sha
    else:
        return False
    return any(digest == there for run in _formal(folder) for _, there in _originals(run))


def _originals(run: Path):
    """(data file, the digest its run put on record) of what a formal run wrote into its folder, each at its own place:

    a batch (``cases-…``): a case's record and its half-step rerun, by their ``record.json``;
    a single simulation (``run-…``): the record its context names and the half-step rerun, by the ``.source.json``;
    either: the switching windows below ``model_compare``, by a ``compare.json`` that names this very record as its base."""
    def windows(stage: Path, base: str):
        for file in stage.glob("model_compare/*/" + SEGMENT):
            paper = _read(file) or {}
            if paper.get("tier") != TIER and paper.get("base_sha256") == base and isinstance(paper.get("csv"), str):
                yield file.with_name(paper["csv"]), paper.get("sha256")

    if run.name.startswith("cases-"):
        for file in (*run.glob("*/record.json"), *run.glob("*/half_step/record.json")):
            if digest := (_read(file) or {}).get("sha256"):
                yield file.with_name("waveforms.csv"), digest
                yield from windows(file.parent, digest)
        return
    name = (_read(run / CONTEXT) or {}).get("csv")
    for stage in (run, run / "half_step") if isinstance(name, str) else ():
        paper = paper_of(stage / name) or {}
        if paper.get("kind") == "ngspice" and paper.get("sha256"):
            yield stage / name, paper["sha256"]
            yield from windows(stage, paper["sha256"])


def _outputs(folder: Path) -> list[Path]:
    """The output folders of the workspace around ``folder``: the usual one, any it was opened with, and the folders in
    them that hold runs of their own (a task of the editor's assistant has one)."""
    around = (here := Path(folder).absolute(), *here.parents)
    usual = next((out for root in around if (out := root if root.name == OUTPUT else root / OUTPUT).is_dir()), None)
    found = dict.fromkeys([usual] if usual else [])
    for root in around:
        found.update(dict.fromkeys(out for out in _ELSEWHERE.get(root, ()) if out.is_dir()))
    for output in list(found):
        found.update(dict.fromkeys(sub for sub in _folders(output) if not _RUN.fullmatch(sub.name)
                                   and any(_RUN.fullmatch(run.name) for run in _folders(sub))))
    return list(found)


def _folders(folder: Path) -> list[Path]:
    try:
        with os.scandir(folder) as entries:
            return [Path(entry.path) for entry in entries if entry.is_dir()]
    except OSError:
        return []


def _formal(folder: Path) -> list[Path]:
    """The folders of the formal runs in the workspace around ``folder``."""
    return [run for output in _outputs(folder) for run in _folders(output) if FORMAL.fullmatch(run.name)]


def _records(folder: Path):
    """The data files of the screenings in the workspace around ``folder``: its records and those of its figures."""
    for output in _outputs(folder):
        for screen in _folders(output):
            if screen.name.startswith(PREFIX):
                yield from (p for p in screen.rglob("*") if p.name.endswith(DATA))


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


# ---------------------------------------------------------------- figures
def stamp(path: Path) -> None:
    """Write TOKEN into a PNG, SVG or PDF; what it shows stays as it is."""
    raw = path.read_bytes()
    if path.suffix.lower() == ".png":
        chunk = b"tEXt" + b"Comment\0" + TOKEN
        at = 8 + 12 + struct.unpack(">I", raw[8:12])[0]         # behind IHDR
        path.write_bytes(raw[:at] + struct.pack(">I", len(chunk) - 4) + chunk + struct.pack(">I", zlib.crc32(chunk)) + raw[at:])
    elif path.suffix.lower() == ".svg":
        path.write_bytes(raw.rstrip() + b"\n<!-- " + TOKEN + b" -->\n")
    elif path.suffix.lower() == ".pdf":
        path.write_bytes(raw.rstrip() + b"\n%" + TOKEN + b"\n")
    else:
        raise ValueError(f"no mark for {path.suffix}")


def print_on_reading(path: Path) -> None:
    """The words and the token on the SVG of one reading (readout_figure.write_figure), below its heading's right end."""
    text = path.read_text(encoding="utf-8")
    words = f'<text x="794" y="47" text-anchor="end" font-family="Arial, sans-serif" font-size="13" fill="#b3261e">{UNACCEPTED}</text>'
    path.write_text(text.replace("</svg>", words + "</svg>"), encoding="utf-8")
    stamp(path)
