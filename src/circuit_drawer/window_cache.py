"""Short-lived complements of cropped switching records inside one workspace.

The report owns the window. Keep only rows outside it, never an answer. A batch
can offer a source after accepting its averaged run, but only the exact freshly
planned segment may expand it. The original SHA-256 is the final check.
"""
from __future__ import annotations

from contextvars import ContextVar
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
import zlib

from . import run_budget as budget

_OFFERS = ContextVar("switching_windows", default=None)
FOLDER = ".window-cache"
TTL = budget.PROGRESS_KEEP_S  # same short reuse horizon as resumable solver parts
DEFAULT_MB = 512  # per workspace, only omitted rows count toward this limit
BLOCK = 1 << 20
_ERRORS = (OSError, ValueError, TypeError, KeyError, EOFError, OverflowError, RecursionError, zlib.error)


def _limit():
    try:
        return max(0, int(os.environ.get("CIRCUIT_DRAWER_WINDOW_CACHE_MB", DEFAULT_MB))) * BLOCK
    except ValueError:
        return 0


def _reserve(root, size):
    def check(used):
        limits = budget.budgets()
        free = budget._free(root)
        if (size > limits["run_disk_gb"] * budget.GB or free is None
                or free - used - size < limits["reserve_gb"] * budget.GB
                or budget.folder_size(root) + used + size > limits["output_disk_gb"] * budget.GB):
            raise ValueError("开关短窗缓存超出磁盘预算")
        return {"disk_bytes": size}
    return budget._lease(root, check_size=check)


def _archive(root, record):
    from .run_records import digest
    return root / FOLDER / (digest(record) + ".gz")


def _publish(root, temp, archive):
    """Serialize eviction and publication. Never select a report, link or in-flight temp."""
    from .ai.presets import _file_lock
    folder = archive.parent
    gate = folder / "publish"
    lock = gate.with_suffix(".lock")
    if os.path.lexists(lock) and not budget._inside(lock, root):
        return
    with _file_lock(gate):
        size, limit = temp.stat().st_size, _limit()
        if size > limit:
            return
        old = []
        for p in folder.glob("*.gz"):
            if (p != archive and re.fullmatch("[0-9a-f]{64}\\.gz", p.name)
                    and budget._inside(p, root) and p.is_file()):
                stat = p.stat()
                old.append((stat.st_mtime, p, stat.st_size))
        for touched, path, n in sorted(old, reverse=True):
            if time.time() - touched > TTL or size + n > limit:
                path.unlink()
            else:
                size += n
        temp.replace(archive)


def _stamp(csv_path, marker, window, overview):
    from .run_records import _sha, digest
    return digest({"raw": _sha(csv_path), "crop": marker, "window": _sha(window), "overview": _sha(overview)})


def take_crop(csv_path, windows, window, overview):
    """After grading, reuse the two compressed products only for the identical input and bounds.

    Copies are checked in the new batch's scratch area. Any mismatch simply recrops the full CSV.
    """
    pending, root = _OFFERS.get(), budget.output_root()
    if not root or not pending or csv_path.parent not in pending or not _limit():
        return None
    try:
        _, size, kept, _, info = pending[csv_path.parent]
        marker = info.copy()
        stamp = marker.pop("crop_sha256", None)
        over = kept.with_name("switching.overview.csv.gz")
        if (not stamp or marker["windows_s"] != windows or marker["overview_every"] != budget.THIN
                or marker["overview_file"] != over.name or csv_path.stat().st_size != size
                or not budget._inside(over, root) or not budget._inside(kept, root)):
            return None
        with _reserve(root, kept.stat().st_size + over.stat().st_size):
            shutil.copyfile(kept, window)
            shutil.copyfile(over, overview)
            if _stamp(csv_path, marker, window, overview) == stamp:
                return info.copy()
    except _ERRORS:
        pass
    return None


def save(csv_path: Path, marker: dict, before: int, window: Path, overview: Path):
    """The single contiguous window is in scratch. Save just its missing prefix and suffix."""
    from .model_compare import read_segment_record
    root = budget.output_root()
    if not root or not _limit() or not budget._inside(csv_path, root):
        return
    try:
        manifest = csv_path.with_name("compare.json")
        if not budget._inside(manifest, root):
            return
        record = read_segment_record(manifest)
        if record.get("captured") or record["csv"] != csv_path.name:
            return
        marker["crop_sha256"] = _stamp(csv_path, marker, window, overview)
        if marker["rows"] == marker["window_rows"]:
            return
        archive = _archive(root, record)
        archive.parent.mkdir(exist_ok=True)
        if not budget._inside(archive.parent, root):
            return
        with _reserve(root, marker["removed_bytes"]), tempfile.TemporaryDirectory(dir=archive.parent) as tmp:
            packed = Path(tmp) / "ends.gz"
            with csv_path.open("rb") as src, gzip.open(packed, "wb", compresslevel=1) as dst:
                src.readline()  # the report already has the header
                start = src.tell()
                for _ in range(before):
                    src.readline()
                length = src.tell() - start
                dst.write(length.to_bytes(8, "big"))
                src.seek(start)
                while length:
                    block = src.read(min(BLOCK, length))
                    if not block:
                        return
                    dst.write(block)
                    length -= len(block)
                if before + marker["window_rows"] < marker["rows"]:
                    for _ in range(marker["window_rows"]):
                        src.readline()
                    shutil.copyfileobj(src, dst, BLOCK)
            _publish(root, packed, archive)
    except _ERRORS:
        pass  # an optional cache cannot interfere with trimming a finished report


def offer(source, target, record):
    """Register only a candidate. Do not expand every earlier window into the new batch."""
    pending, root = _OFFERS.get(), budget.output_root()
    if (pending is None or not root or not _limit() or record.get("captured")
            or record["csv"] != "switching.csv" or not budget._inside(source / "compare.json", root)):
        return False
    try:
        marker = source / "switching.trimmed.json"
        kept = source / "switching.windows.csv.gz"
        if not budget._inside(marker, root) or not budget._inside(kept, root):
            return False
        info = json.loads(marker.read_bytes())
        elapsed = record.get("elapsed_s", 0)
        if type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0:
            return False
        size, total, rows = (info[k] for k in ("removed_bytes", "rows", "window_rows"))
        if (any(type(x) is not int or x <= 0 for x in (size, total, rows)) or rows > total
                or info["removed"] != record["csv"] or info["windows_file"] != kept.name):
            return False
        ends = _archive(root, record) if rows < total else None
        if ends and (not budget._inside(ends, root) or ends.stat().st_size > _limit()
                     or time.time() - ends.stat().st_mtime > TTL):
            return False
        pending[target] = record, size, kept, ends, info
        return True
    except _ERRORS:
        return False


def _expand(path, kept, ends, size, expected):
    sha = hashlib.sha256()
    with path.open("xb") as out, gzip.open(kept, "rb") as window:
        def write(data):
            if out.tell() + len(data) > size:
                raise ValueError("短窗超出原记录大小")
            sha.update(data)
            out.write(data)

        def copy(stream, n=None):
            while n != 0:
                block = stream.read(BLOCK if n is None else min(n, BLOCK))
                if not block:
                    break
                write(block)
                if n is not None:
                    n -= len(block)

        if ends is None:
            copy(window)
        else:
            with gzip.open(ends, "rb") as missing:
                write(window.readline(min(BLOCK, size)))
                copy(missing, int.from_bytes(missing.read(8), "big"))
                copy(window)
                copy(missing)
        return out.tell() == size and sha.hexdigest() == expected


def restore(target: Path, expected: dict, deck_text: str):
    """Reconstitute one complete CSV in a new stage, publish only after byte verification."""
    pending, root = _OFFERS.get(), budget.output_root()
    if not root or not pending or target not in pending or target.exists() or not _limit():
        return None
    record, size, kept, ends, _ = pending[target]
    if any(record.get(k) != v for k, v in expected.items()):
        return None
    try:
        if not budget._inside(target.parent.parent, root) or not budget._inside(kept, root):
            return None
        if ends and not budget._inside(ends, root):
            return None
        target.parent.mkdir(exist_ok=True)
        if not budget._inside(target.parent, root):
            return None
        with _reserve(root, size), tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            stage = Path(tmp) / "verified"
            stage.mkdir()
            if not _expand(stage / record["csv"], kept, ends, size, record["sha256"]):
                return None
            (stage / "circuit.cir").write_text(deck_text, encoding="ascii")
            (stage / "compare.json").write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n",
                                                encoding="utf-8")
            stage.rename(target)
        return {**record, "path": str(target / record["csv"])}
    except _ERRORS:
        return None
