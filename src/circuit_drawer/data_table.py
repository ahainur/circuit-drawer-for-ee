"""The tables a data figure may be drawn from: one reading of each file, with units and what may not be drawn.

Three kinds of file are read, told apart by their contents and never by a switch of the caller:

* a plain CSV: a header line and numbers.  An empty cell (or ``nan``) is a value that is not there;
* ``results.json`` of a parameter search (parameter_search.py): one row per point, the scanned parameters and the
  metrics as columns;
* ``report.json`` of a batch (run_design_cases, ``spec-run``): one row per case, the operating point and the
  indicators' readings as columns.

A cell carries one of four states.  Most are plain numbers.  ``absent`` was never asked for: an indicator that is not
read in this case.  ``missing`` has no value to draw: the run failed, was
stopped, or had not settled when it was read, so the number it left is a number of the start-up and not of the
operating point.  ``unconfirmed`` has a value whose verdict is still open (no half-step check, for one): a figure
leaves it out unless the caller asks for it, and then marks it.  Nothing here fills a gap.

Records of a quick screening are refused: they are not evidence, and a curve does not show where its points came from.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
import hashlib
import io
import json
import math
from pathlib import Path
import re

ABSENT, MISSING, UNCONFIRMED = "absent", "missing", "unconfirmed"
MAX_BYTES = 64 * 1024 * 1024        # as the editor's CSV import (waveforms.MAX_BYTES)
MAX_ROWS = 1_000_000
MAX_COLUMNS = 200                   # a results table is wider than a waveform record, never this wide
SAME = 1e-9                         # two operating points closer than this (relative) are the same one
#: what the numbers of a parameter search mean (parameter_search.py)
METRIC_UNITS = {"mean_v": "V", "ripple_v": "V", "ripple_pct": "%", "overshoot_pct": "%", "error_pct": "%",
                "efficiency_pct": "%", "loss_pct": "%", "magnetic_volume_cm3": "cm³"}
#: ... and of the last part of a scanned parameter's path; ``value`` and ``dc`` depend on the part, so they are not here
PATH_UNITS = {"frequency": "Hz", "ron": "Ω", "roff": "Ω", "series_resistance": "Ω", "duty": "1", "rise": "s",
              "fall": "s", "delay": "s"}
CASE_UNITS = {"input_voltage": "V", "output_voltage": "V", "output_current": "A", "storage_voltage": "V",
              "input_frequency": "Hz", "output_frequency": "Hz", "duration": "s", "settle": "s",
              "load_transition_10_90_s": "s"}
#: columns of the CSV files the program writes itself whose names carry no unit suffix (waveform_spectrum.HEADER)
CSV_UNITS = {"time_s": "s", "percent_of_fundamental": "%"}
PREFIXES = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "": 1., "k": 1e3, "M": 1e6, "G": 1e9}
BASES = ("var", "VA", "Hz", "Wb", "V", "A", "W", "s", "Ω", "F", "H", "J", "T", "m", "K")
_UNIT = re.compile(rf"([pnuµμmkMG]?)({'|'.join(BASES)})")


class DataTableError(ValueError):
    """The file cannot be read as asked; the message says what to change."""


def unit_parts(unit: str) -> tuple[float, str]:
    """(size, base) of a unit: ``mA`` -> (1e-3, "A"), ``%`` -> (0.01, "1").  An unknown one is its own base."""
    unit = unit.strip().replace("ohm", "Ω").replace("Ω", "Ω")
    if unit in ("", "1"):
        return 1., "1"
    if unit == "%":
        return .01, "1"
    m = _UNIT.fullmatch(unit)
    return (PREFIXES[m[1]], m[2]) if m else (1., unit)


def factor(have: str | None, want: str) -> float | None:
    """What a value in ``have`` is multiplied by to be printed in ``want``; None when they measure different things.
    ``have`` None: the file does not say, and the caller's word is taken."""
    if have is None:
        return 1.
    (a, base), (b, other) = unit_parts(have), unit_parts(want)
    return a / b if base == other else None


@dataclass
class Table:
    origin: dict                                    # {"kind", "path", "sha256"}
    columns: dict[str, list]                        # numbers with None for a missing cell, or all text
    units: dict[str, str | None]                    # None: the file does not say
    rows: list[str]                                 # what a row is called in a message: "第 3 组", "case2"
    flags: dict[str, dict[int, tuple[str, str]]] = field(default_factory=dict)      # column -> row -> (state, reason)
    names: dict[str, str] = field(default_factory=dict)         # column -> what it is, where the file says so

    def find(self, name: str) -> str:
        """A column by its name, or by the end of a dotted one when that is unique (``L1.value``)."""
        if name in self.columns:
            return name
        ends = [c for c in self.columns if c.endswith("." + name)] if isinstance(name, str) and name else []
        if len(ends) == 1:
            return ends[0]
        why = f"有 {len(ends)} 列都以它结尾，请写全" if ends else "没有这一列"
        raise DataTableError(f"{self.origin['path']}：{name!r} {why}；可用的列：{'、'.join(self.columns)}")

    def numbers(self, name: str) -> list[float | None]:
        values = self.columns[self.find(name)]
        if any(isinstance(v, str) for v in values):
            raise DataTableError(f"{self.origin['path']}：列 {name} 是文字，不能当数值画")
        return values

    def flag(self, column: str, row: int) -> tuple[str, str] | None:
        return self.flags.get(column, {}).get(row)

    def match(self, where: dict | None) -> list[int]:
        """The rows of an operating point: ``{"Vin": 12}``, or a range ``{"Vin": {"min": 10, "max": 14}}``."""
        kept = list(range(len(self.rows)))
        for name, wanted in (where or {}).items():
            column = self.columns[self.find(name)]
            if isinstance(wanted, dict):
                if not wanted or set(wanted) - {"min", "max"} or not all(_number(v) for v in wanted.values()):
                    raise DataTableError(f"where.{name} 写一个值，或 {{\"min\": …, \"max\": …}}")
                low, high = wanted.get("min", -math.inf), wanted.get("max", math.inf)
                test = lambda v: v is not None and not isinstance(v, str) and low <= v <= high
            elif isinstance(wanted, str):
                test = lambda v: v == wanted
            elif _number(wanted):
                test = lambda v: v is not None and not isinstance(v, str) and same(v, wanted)
            else:
                raise DataTableError(f"where.{name} 写一个值，或 {{\"min\": …, \"max\": …}}")
            left = [i for i in kept if test(column[i])]
            if not left:
                have = "、".join(_short(v) for v in distinct([column[i] for i in kept])[:12])
                raise DataTableError(f"{self.origin['path']}：where 里 {name} = {wanted} 没有对应的行；这里有 {have or '（空）'}")
            kept = left
        return kept

    def describe(self) -> dict:
        """What can be drawn: every column with its unit, its range and how many values are missing or unconfirmed."""
        out = []
        for name, values in self.columns.items():
            here = [v for v in values if v is not None]
            entry = {"column": name, "count": len(here)}
            if name in self.names:
                entry["means"] = self.names[name]
            if here and isinstance(here[0], str):
                entry["values"] = distinct(here)[:12]
            else:
                entry["unit"] = self.units.get(name)
                kinds = distinct(here)
                if here:
                    entry |= {"min": min(here), "max": max(here), "distinct": len(kinds)}
                    if len(kinds) <= 12:
                        entry["values"] = kinds
            states = [state for state, _ in self.flags.get(name, {}).values()]
            for state in (MISSING, UNCONFIRMED):
                if states.count(state):
                    entry[state] = states.count(state)
            out.append(entry)
        return {"kind": self.origin["kind"], "path": self.origin["path"], "rows": len(self.rows), "columns": out}


def _number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _short(value) -> str:
    return value if isinstance(value, str) else f"{value:.6g}"


def same(a: float, b: float) -> bool:
    return math.isclose(a, b, rel_tol=SAME, abs_tol=0.)


def distinct(values) -> list:
    """The different values in order: numbers by size, words as they come."""
    values = [v for v in values if v is not None]
    if any(isinstance(v, str) for v in values):
        return list(dict.fromkeys(values))
    out = []
    for v in sorted(values):
        if not out or not same(out[-1], v):
            out.append(v)
    return out


# ---------------------------------------------------------------- the three kinds of file
def read(path: Path, name: str | None = None) -> Table:
    """The table of a file.  ``name`` is how messages and the receipt call it (its path in the workspace)."""
    from . import quick_screen
    path = Path(path)
    if not path.is_file():
        raise DataTableError(f"没有数据文件 {name or path}")
    quick_screen.refuse(path, "数据图")
    size = path.stat().st_size
    if size > MAX_BYTES:
        raise DataTableError(f"数据文件 {name or path} 有 {size / 1048576:.0f} MiB，超过 {MAX_BYTES // 1048576} MiB；"
                             "长仿真记录的波形用 export_waveform_figure，数据图给读数结果表")
    raw = path.read_bytes()
    origin = {"path": name or str(path), "sha256": hashlib.sha256(raw).hexdigest()}
    if path.suffix.lower() == ".json":
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except ValueError as exc:
            raise DataTableError(f"{origin['path']} 不是能读的 JSON：{exc}") from None
        if isinstance(data, dict) and isinstance(data.get("points"), list) and "source_hash" in data:
            return _search(data, origin)
        if isinstance(data, dict) and isinstance(data.get("cases"), list) and isinstance(data.get("results"), list):
            return _batch(data, origin)
        raise DataTableError(f"{origin['path']} 不是数据图认得的结果：给参数搜索的 results.json、run_design_cases 的 "
                             "report.json，或带表头的 CSV")
    return from_csv(raw, {**origin, "kind": "csv"})


def from_csv(raw: bytes, origin: dict, units: dict | None = None, words: list[str] | None = None) -> Table:
    """The table of a CSV.  ``words``: this is a copy the program wrote itself, and these of its columns are text
    whatever stands in them (cases named 1, 2, rated); without it the cells and the separator are told from the file."""
    from .waveforms import column_defaults
    where = origin["path"]
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise DataTableError(f"{where}：CSV 请保存为 UTF-8 编码") from None
    head = text.split("\n", 1)[0]
    reader = csv.reader(io.StringIO(text), delimiter="," if words is not None else max(",;\t", key=head.count))
    trim = str.strip if words is None else str
    header = [trim(h) for h in next(reader, [])]
    if len(header) < 2 or not all(header) or len(set(header)) != len(header):
        raise DataTableError(f"{where}：CSV 第一行写列名，至少两列，不能空也不能重复")
    if len(header) > MAX_COLUMNS:
        raise DataTableError(f"{where}：CSV 有 {len(header)} 列，超过 {MAX_COLUMNS} 列")
    cells: list[list] = [[] for _ in header]
    lines: list[int] = []
    for row in reader:
        if not any(c.strip() for c in row):
            continue
        if len(row) != len(header):
            raise DataTableError(f"{where}：第 {reader.line_num} 行有 {len(row)} 列，表头有 {len(header)} 列")
        if len(lines) >= MAX_ROWS:
            raise DataTableError(f"{where}：超过 {MAX_ROWS} 行")
        lines.append(reader.line_num)
        for column, cell in zip(cells, row):
            column.append(trim(cell))
    if not lines:
        raise DataTableError(f"{where}：只有表头，没有数据")
    table = Table({**origin, "kind": origin.get("kind", "csv")}, {}, {}, [f"第 {n} 行" for n in lines])
    for name, column in zip(header, cells):
        if name in (words or ()):
            table.columns[name], table.units[name] = column, None
            continue
        numbers, odd = [], None
        for i, cell in enumerate(column):
            try:
                value = float(cell) if cell else math.nan
            except ValueError:
                odd = i
                break
            if math.isfinite(value):
                numbers.append(value)
            elif math.isnan(value):
                numbers.append(None)
                table.flags.setdefault(name, {})[i] = (MISSING, "数据里是空的")
            else:
                raise DataTableError(f"{where}：{table.rows[i]} 的 {name} 是无穷大")
        if odd is not None:
            if any(_floats(c) for c in column):
                raise DataTableError(f"{where}：{table.rows[odd]} 的 {name} 写着 {column[odd]!r}，不是数")
            table.flags.pop(name, None)
            table.columns[name], table.units[name] = column, None
            continue
        table.columns[name] = numbers
        table.units[name] = (units or {}).get(name, column_defaults(name)["unit"] or CSV_UNITS.get(name))
    return table


def _floats(cell: str) -> bool:
    try:
        return bool(cell) and not math.isnan(float(cell))
    except ValueError:
        return False


def _search(data: dict, origin: dict) -> Table:
    """A parameter search.  A point over a limit (``rejected``) was simulated and settled: it is a value like any other."""
    said = {"unsettled": "这一组到仿真结束还没有稳定，读数不是稳态值", "failed": "这一组没跑成", "cancelled": "这一组被停止了"}
    points = [p for p in data["points"] if isinstance(p, dict) and isinstance(p.get("updates"), dict)]
    if not points:
        raise DataTableError(f"{origin['path']}：参数搜索里没有一组结果")
    paths = list(points[0]["updates"])
    metrics = list(dict.fromkeys(k for p in points for k in p.get("metrics") or {}))
    table = Table({**origin, "kind": "parameter-search"}, {}, {}, [f"第 {p.get('id')} 组" for p in points])
    for path in paths:
        table.columns[path] = [_float(p["updates"].get(path), origin) for p in points]
        table.units[path] = PATH_UNITS.get(path.rsplit(".", 1)[-1])
        table.names[path] = "扫描的参数"
    for key in metrics:
        values, flags = [], {}
        for i, p in enumerate(points):
            status, value = p.get("status"), (p.get("metrics") or {}).get(key)
            fine = status in ("passed", "rejected") and _number(value)
            values.append(float(value) if fine else None)
            if not fine:
                flags[i] = (MISSING, said.get(status, f"状态 {status}") if status not in ("passed", "rejected") else "这一组没有这项读数")
        table.columns[key], table.units[key] = values, METRIC_UNITS.get(key)
        if flags:
            table.flags[key] = flags
    planned = data.get("total")
    if type(planned) is int and planned > len(points):
        table.origin["planned_rows"] = planned
    return table


def _batch(data: dict, origin: dict) -> Table:
    """A batch report, its verdicts as this version gives them: an older one passed readings that are open now, such as
    a THD read on the averaged model alone (design_margin.upgrade_report; the file and its SHA-256 stay as they are)."""
    from .design_margin import upgrade_report
    data = upgrade_report({**data, "results": [r for r in data["results"] if isinstance(r, dict)]})
    cases = [c for c in data["cases"] if isinstance(c, dict) and c.get("id")]
    if not cases:
        raise DataTableError(f"{origin['path']}：批量结果里没有工况")
    table = Table({**origin, "kind": "design-cases"}, {}, {}, [str(c["id"]) for c in cases])
    table.columns["case"], table.units["case"] = list(table.rows), None
    settings = list(dict.fromkeys(k for c in cases for k, v in (c.get("values") or {}).items() if _number(v)))
    for key in settings:
        values = [(c.get("values") or {}).get(key) for c in cases]
        table.columns[key] = [float(v) if _number(v) else None for v in values]
        table.units[key] = CASE_UNITS.get(key)
        table.names[key] = "工况"
        gone = {i: (ABSENT, "这个工况没有写这一项") for i, v in enumerate(table.columns[key]) if v is None}
        if gone:
            table.flags[key] = gone
    at = {name: i for i, name in enumerate(table.rows)}
    for row in data["results"]:
        if row.get("case") not in at:
            continue
        name, i = str(row.get("indicator")), at[row["case"]]
        if name in settings or name == "case":
            name += "（读数）"
        if name not in table.columns:
            table.columns[name] = [None] * len(cases)
            table.units[name] = row.get("unit") if isinstance(row.get("unit"), str) else None
            table.names[name] = str(row.get("label") or "")
            table.flags[name] = {k: (ABSENT, "这个工况不判这一项") for k in range(len(cases))}
        value, note = row.get("value"), str(row.get("note") or row.get("status_text") or "").strip()
        if not _number(value):
            table.flags[name][i] = (MISSING, note or "没有读到数")
            continue
        if table.columns[name][i] is not None and not same(table.columns[name][i], value):
            raise DataTableError(f"{origin['path']}：{row['case']} 的 {name} 有两个不同的读数")
        if (row.get("unit") or None) != (table.units[name] or None):
            raise DataTableError(f"{origin['path']}：{name} 在各工况的单位不同")
        table.columns[name][i] = float(value)
        table.flags[name].pop(i)
        if row.get("status") not in ("pass", "fail"):
            table.flags[name][i] = (UNCONFIRMED, note or "这一项还没有结论")
    table.flags = {k: v for k, v in table.flags.items() if v}
    return table


def _float(value, origin) -> float:
    if _number(value):
        return float(value)
    from .spice import SpiceError, number
    try:
        return float(number(value, "参数值"))
    except (SpiceError, ValueError, TypeError):
        raise DataTableError(f"{origin['path']}：参数值 {value!r} 读不成数") from None


def stretch(path: Path, name: str, x: str, window, columns: list[str]) -> Table:
    """The rows ``window[0] <= x <= window[1]`` of a long record, read in one pass: the file may be far larger than a table.

    A window that reaches past either end of the record is refused: the figure would show a shorter one than it names."""
    from . import quick_screen
    from .waveforms import channel_of, column_defaults
    path, (low, high) = Path(path), window
    if path.suffix.lower() != ".csv" or not path.is_file():
        raise DataTableError(f"{name}：window 只用于仿真写出的波形 CSV")
    quick_screen.refuse(path, "数据图")
    digest = hashlib.sha256()

    def lines():
        with path.open("rb") as stream:
            for raw in stream:
                digest.update(raw)
                yield raw.decode("utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8")
    reader = csv.reader(lines())
    try:
        header = [h.strip() for h in next(reader, [])]
        picked = {}
        for want in dict.fromkeys([x, *columns]):
            found = channel_of(want, header)
            if found is None:
                raise DataTableError(f"{name}：没有唯一的一列叫 {want}；可用的列：{'、'.join(header)}")
            picked[found] = header.index(found)
        x = next(iter(picked))
        out, rows, first, last, step = {c: [] for c in picked}, [], None, None, 0.
        for row in reader:
            if not row:
                continue
            if len(row) != len(header):
                raise DataTableError(f"{name}：第 {reader.line_num} 行有 {len(row)} 列，表头有 {len(header)} 列")
            here = float(row[picked[x]])
            if last is not None:
                if here < last:
                    raise DataTableError(f"{name}：第 {reader.line_num} 行的 {x} 比上一行小，不是按先后排的记录，不能取 window")
                step = max(step, here - last) if last < high else step
            first, last = here if first is None else first, here
            if low <= here <= high:
                if len(rows) >= MAX_ROWS:
                    raise DataTableError(f"{name}：window 里超过 {MAX_ROWS} 行，请取短一些")
                values = {c: float(row[k]) for c, k in picked.items()}
                if not all(map(math.isfinite, values.values())):
                    raise DataTableError(f"{name}：第 {reader.line_num} 行含非有限数值")
                rows.append(f"第 {reader.line_num} 行")
                for c, v in values.items():
                    out[c].append(v)
    except (UnicodeDecodeError, csv.Error) as exc:
        raise DataTableError(f"{name}：不是能读的 CSV（{exc}）") from None
    except ValueError as exc:
        if isinstance(exc, DataTableError):
            raise
        raise DataTableError(f"{name}：第 {reader.line_num} 行有不是数的内容（{exc}）") from None
    if first is None or low < first - step or high > last + step:
        have = "没有数据" if first is None else f"记录只有 {first:g}～{last:g}"
        raise DataTableError(f"{name}：window 要 {low:g}～{high:g}，{have}")
    if len(rows) < 2:
        raise DataTableError(f"{name}：window {low:g}～{high:g} 里只有 {len(rows)} 行")
    return Table({"path": name, "sha256": digest.hexdigest(), "kind": "record", "window": [low, high], "rows_in_window": len(rows)}, out,
                 {c: column_defaults(c)["unit"] or CSV_UNITS.get(c) for c in out}, rows)


class Files:
    """The files a figure names, read when and as far as it needs them; a published figure brings its tables along."""

    def __init__(self, sources: dict):
        self.sources = sources                      # name -> Table, or (path, what messages and the receipt call it)
        self._whole: dict[str, Table] = {}

    def __iter__(self):
        return iter(self.sources)

    def __len__(self):
        return len(self.sources)

    def kept(self, key: str) -> Table | None:
        return self.sources[key] if isinstance(self.sources[key], Table) else None

    def whole(self, key: str) -> Table:
        if key not in self._whole:
            self._whole[key] = self.kept(key) or read(*self.sources[key])
        return self._whole[key]

    def tables(self) -> dict[str, Table]:
        return {key: self.whole(key) for key in self.sources}

    def record(self, key: str, what: str) -> tuple[Path, dict]:
        """(path, origin) of a simulation record another reading opens itself."""
        from . import quick_screen
        if self.kept(key):
            raise DataTableError(f"{self.sources[key].origin['path']} 只留了画图用的几列，{what}要从原来的记录读")
        path, name = self.sources[key]
        if Path(path).suffix.lower() != ".csv" or not Path(path).is_file():
            raise DataTableError(f"{name}：{what}要仿真写出的波形 CSV")
        quick_screen.refuse(Path(path), what)
        digest = hashlib.sha256()
        with Path(path).open("rb") as stream:
            for part in iter(lambda: stream.read(1 << 20), b""):
                digest.update(part)
        return Path(path), {"path": name, "sha256": digest.hexdigest()}


# ---------------------------------------------------------------- the copy a figure keeps
def snapshot(table: Table, used: list[str]) -> tuple[bytes, dict]:
    """The columns a figure used, as a CSV of its own, and what a CSV cannot say about them."""
    keep = [c for c in table.columns if c in used]
    label = "row"                       # what the rows are called stands first, under a name no column of the data has
    while label in keep:
        label += "_"
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow([label, *keep])
    for i, name in enumerate(table.rows):
        writer.writerow([name, *("" if table.columns[c][i] is None else table.columns[c][i] if isinstance(table.columns[c][i], str)
                                 else repr(table.columns[c][i]) for c in keep)])
    about = {"units": {c: table.units.get(c) for c in keep},
             "flags": {c: {str(i): list(f) for i, f in table.flags[c].items()} for c in keep if table.flags.get(c)},
             "rows": label, "text": [c for c in keep if any(isinstance(v, str) for v in table.columns[c])], "origin": table.origin}
    return buffer.getvalue().encode("utf-8"), about


def restore(raw: bytes, about: dict, name: str) -> Table:
    """The table of a snapshot, with its units, flags and origin."""
    label = about.get("rows")
    if label is None:                   # a copy of an earlier version: its row names are always the column "row"
        table = from_csv(raw, {"path": name}, about.get("units"))
        label = "row"
        table.rows = [str(v) for v in table.columns[label]] if isinstance(table.columns.get(label, [0])[0], str) else table.rows
    else:
        table = from_csv(raw, {"path": name}, about.get("units"), [label, *about.get("text", ())])
        table.rows = list(table.columns[label])
    table.columns.pop(label, None)
    table.units.pop(label, None)
    table.units |= {c: u for c, u in (about.get("units") or {}).items() if c in table.columns}
    table.flags = {c: {int(i): (str(f[0]), str(f[1])) for i, f in rows.items()}
                   for c, rows in (about.get("flags") or {}).items() if c in table.columns}
    table.origin = dict(about.get("origin") or {"kind": "csv", "path": name})
    return table
