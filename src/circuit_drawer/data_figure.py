"""Data figures (数据图): results over a quantity other than time, drawn from the files the program itself wrote.

A figure is a small JSON of its own (``circuit-drawer.data-figure/1``), not a field of a circuit table: it may draw
results of several circuits, and a circuit's meaning does not depend on it.  It says which columns of which files are
drawn and how; it holds no numbers of its own.  ``publish`` writes a folder with

* ``<name>.json``: the figure, pointing at copies of the columns it used (``data/*.csv`` with their SHA-256), so the
  folder can be moved and drawn again (``circuit-drawer data-figure``);
* the PDF, SVG and PNG;
* ``<name>.receipt.json``: the original files with their SHA-256, what was drawn, and every value that was not, with
  the reason.

Values that were not settled, failed or were stopped are never drawn and never bridged; a reading whose verdict is
open is left out too, or drawn as an open sign when the caller asks for it (``"unconfirmed": "mark"``).
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
import shutil

from . import data_table
from .chart_draw import ChartError
from .data_table import DataTableError, Table

FORMAT = "circuit-drawer.data-figure/1"
RECEIPT = "circuit-drawer.data-figure-receipt/1"
FOLDER, DATA = "data-figures", "data"
MAX_SOURCES = 12
MAX_PANELS = 6
FORMATS = ("pdf", "svg", "png", "tex")
NAME = re.compile(r"[\w-]{1,60}")
NOTE = ("数据图：点和线只取自列出的结果文件，没有补点、插值或平滑。没有稳定、没跑成的点不画，原因在 left_out；要改图就改工程 JSON 再用 "
        "circuit-drawer data-figure 重出。合格与否仍以 run_design_cases 的判定为准，图不是判定。")


class DataFigureError(ValueError):
    """The figure cannot be drawn as asked; the message says what to change."""


# ---------------------------------------------------------------- the shape of a figure
def _is_number(v) -> bool:
    return type(v) in (int, float) and math.isfinite(v)


def _text(v) -> bool:
    return isinstance(v, str) and 0 < len(v.strip()) and len(v) <= 120 and "\n" not in v


def _pair(v) -> bool:
    return isinstance(v, (list, tuple)) and len(v) == 2 and all(_is_number(x) for x in v) and v[0] < v[1]


CHECKS = {
    "text": (_text, "写一段文字（不超过 120 字）"),
    "unit": (lambda v: isinstance(v, str) and len(v) <= 20 and "\n" not in v, "写单位，如 A、kHz、%；没有单位写空"),
    "number": (_is_number, "写一个数"),
    "positive": (lambda v: _is_number(v) and v != 0, "写一个不为零的数"),
    "range": (_pair, "写 [起点, 终点]，起点小于终点"),
    "ticks": (lambda v: isinstance(v, list) and 1 <= len(v) <= 20 and all(_is_number(x) for x in v), "写 1～20 个数"),
    "color": (lambda v: isinstance(v, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", v) is not None, "写 #rrggbb"),
    "where": (lambda v: isinstance(v, dict) and all(isinstance(k, str) for k in v), "写 {列名: 值}"),
    "bool": (lambda v: isinstance(v, bool), "写 true 或 false"),
}
_LINES = [{"at": "number", "label": "text?"}]
_BANDS = [{"from": "number", "to": "number", "label": "text?"}]
_AXIS = {"label": "text?", "unit": "unit?", "factor": "positive?", "scale": ("linear", "log", None), "range": "range?", "ticks": "ticks?",
         "lines": [_LINES, 0, 8], "bands": [_BANDS, 0, 8]}
_PLAIN = {k: v for k, v in _AXIS.items() if k not in ("lines", "bands")}
_SERIES = {"column": "text", "data": "text?", "x": "text?", "label": "text?", "by": "text?", "by_factor": "positive?", "where": "where?",
           "factor": "positive?", "mark": ("line", "points", "line+points", "step", "stem", None),
           "line": ("solid", "dashed", "dotted", "dashdot", None), "color": "color?"}
_COMMON = {"format": "text?", "data": "data", "unconfirmed": ("leave_out", "mark", None), "height_cm": "number?"}
SHAPES = {
    "curves": {**_COMMON, "x": {"column": "text", **_AXIS},
               "panels": [[{**_AXIS, "series": [[_SERIES], 1, 6], "limit": {"?": True, "steps": "steps", "label": "text?"}}], 1, MAX_PANELS]},
    "histogram": {**_COMMON, "value": {"column": "text", "data": "text?", "where": "where?", **_AXIS}, "bins": "bins?",
                  "scale": ("count", "percent", "density", None), "fit": ("normal", None), "annotate": "bool?"},
}
_LIMIT = {"?": True, "steps": "steps", "label": "text?"}
_VIEW = {"?": True, "azimuth": "azimuth?", "elevation": "elevation?"}
SHAPES["surface"] = {**{k: v for k, v in _COMMON.items() if k != "height_cm"}, "where": "where?", "x": {"column": "text", **_PLAIN}, "y": {"column": "text", **_PLAIN},
                     "z": {"column": "text", **_PLAIN}, "color": {"?": True, "column": "text", **_PLAIN}, "map": ("coral", "ember", "viridis", "slate", "gray", None),
                     "view": _VIEW, "aspect": "aspect?", "points": "bool?", "tag": "text?", "limit": _LIMIT}
SHAPES["waterfall"] = {**{k: v for k, v in _COMMON.items() if k != "height_cm"}, "where": "where?", "by": "text?",
                       "x": {"?": True, "column": "text?", "relative": "bool?", **_PLAIN}, "z": {"column": "text?", **_PLAIN},
                       "depth": {"?": True, **_PLAIN, "scale": ("linear", "log", "even", None), "reverse": "bool?"},
                       "traces": [[{"data": "text?", "column": "text?", "window": "range?", "at": "place", "where": "where?", "color": "color?",
                                    "frequency_hz": "above0?"}], 0, 24],
                       "spectrum": {"?": True, "frequency_hz": "above0?", "harmonics": "order?", "show_from": "order?", "show_to": "order?",
                                    "scale": ("percent", "rms", None), "cycle_signal": "text?"},
                       "map": ("coral", "ember", "viridis", "slate", "gray", None), "view": _VIEW, "aspect": "aspect?", "tag": "text?", "limit": _LIMIT,
                       "mark": ("line", "points", "line+points", None), "fill": "bool?", "color": {"?": True, "column": "text?", **_PLAIN}}
CHECKS["place"] = (lambda v: _is_number(v) or _text(v), "写这条曲线在纵深轴上的位置：一个数，或一个名字")
CHECKS["above0"] = (lambda v: _is_number(v) and v > 0, "写一个正数")
CHECKS["order"] = (lambda v: type(v) is int and 0 <= v <= 1000, "写谐波次数（整数）")
CHECKS["azimuth"] = (lambda v: _is_number(v) and -70 <= v <= 70, "写 -70～70 度")
CHECKS["elevation"] = (lambda v: _is_number(v) and 10 <= v <= 60, "写 10～60 度")
CHECKS["aspect"] = (lambda v: isinstance(v, list) and len(v) == 3 and all(_is_number(x) and .2 <= x <= 5 for x in v), "写三条边的比例 [x, y, z]，各 0.2～5")
CHECKS["steps"] = (lambda v: isinstance(v, list) and 1 <= len(v) <= 60 and all(
    isinstance(s, (list, tuple)) and len(s) == 3 and all(_is_number(x) for x in s) and s[0] < s[1] for s in v),
    "写 [[横轴起点, 横轴终点, 限值], …]，起点小于终点")
CHECKS["bins"] = (lambda v: type(v) is int and 2 <= v <= 100 or isinstance(v, list) and 3 <= len(v) <= 101 and all(
    _is_number(x) for x in v) and all(a < b for a, b in zip(v, v[1:])), "写格数（2～100），或从小到大的各格边界")
CHECKS["data"] = (lambda v: isinstance(v, str) or isinstance(v, dict) and 1 <= len(v) <= MAX_SOURCES and all(
    re.fullmatch(r"[\w-]{1,40}", k) and isinstance(s, (str, dict)) for k, s in v.items()),
    f"写结果文件的路径，或 {{名字: 路径}}（最多 {MAX_SOURCES} 份）")


def _check(value, shape, where: str) -> None:
    if isinstance(shape, str):
        test, said = CHECKS[shape.rstrip("?")]
        if not test(value):
            raise DataFigureError(f"{where} {said}，不是 {str(value)[:80]!r}")
    elif isinstance(shape, tuple):
        choices = [c for c in shape if c is not None]
        if value not in choices or isinstance(value, bool):
            raise DataFigureError(f"{where} 只能是 {' / '.join(choices)}，不是 {str(value)[:40]!r}")
    elif isinstance(shape, dict):
        if not isinstance(value, dict):
            raise DataFigureError(f"{where} 要写成 {{…}}，可用的字段：{'、'.join(k for k in shape if k != '?')}")
        unknown = [k for k in value if k not in shape or k == "?"]
        if unknown:
            raise DataFigureError(f"{where} 不认识字段 {'、'.join(map(str, unknown))}；可用的有 {'、'.join(k for k in shape if k != '?')}")
        for key, inner in shape.items():
            optional = (key == "?" or isinstance(inner, str) and inner.endswith("?") or isinstance(inner, tuple) and None in inner
                        or isinstance(inner, dict) and "?" in inner or isinstance(inner, list) and inner[1] == 0)
            if key == "?":
                continue
            if key in value:
                _check(value[key], inner, f"{where}.{key}" if where else key)
            elif not optional:
                raise DataFigureError(f"{where + '.' if where else ''}{key} 没写" + (f"：{CHECKS[inner][1]}" if isinstance(inner, str) else ""))
    else:
        (inner,), low, high = shape
        if not isinstance(value, list) or not low <= len(value) <= high:
            raise DataFigureError(f"{where} 写一个列表，{max(low, 1)}～{high} 项")
        for i, item in enumerate(value):
            _check(item, inner, f"{where}[{i}]")


def validate(figure) -> None:
    if not isinstance(figure, dict):
        raise DataFigureError("figure 要写成 {\"kind\": …, \"data\": …, …}")
    if figure.get("format", FORMAT) != FORMAT:
        raise DataFigureError(f"数据图的 format 是 {FORMAT}，不是 {figure['format']!r}")
    kind = figure.get("kind")
    if kind not in SHAPES:
        raise DataFigureError(f"kind 写 {' / '.join(SHAPES)}，不是 {kind!r}；只写 data 可以先看有哪些列")
    _check({k: v for k, v in figure.items() if k != "kind"}, SHAPES[kind], "")
    from .data_figure_curves import HEIGHTS
    if "height_cm" in figure and not HEIGHTS[0] <= figure["height_cm"] <= HEIGHTS[1]:
        raise DataFigureError(f"height_cm 是每格坐标区的高，写 {HEIGHTS[0]:g}～{HEIGHTS[1]:g}")
    axes = [figure.get("x"), figure.get("value"), *figure.get("panels", ())]
    for axis in axes:
        for band in (axis or {}).get("bands", ()):
            if not band["from"] < band["to"]:
                raise DataFigureError(f"阴影带的 from 要小于 to，不是 {band['from']:g}、{band['to']:g}")


# ---------------------------------------------------------------- drawing
def _renderer(kind: str):
    from . import data_figure_3d, data_figure_curves
    return data_figure_3d if kind in ("surface", "waterfall") else data_figure_curves


def _look(style) -> tuple:
    """(colour preset, complete look, what a published figure keeps of it) of a ``style``: the name of a colour preset, or
    a table with the fields of ``chart_look``."""
    from . import chart_look
    from .style_presets import DEFAULT, find
    try:
        if style is None or isinstance(style, str):
            preset = find(style or DEFAULT)
            return preset, chart_look.load(), preset.id
        return find(DEFAULT), chart_look.load(style), chart_look.given(style)
    except ValueError as exc:
        raise DataFigureError(str(exc)) from None


def _drawn(figure: dict, files: data_table.Files, profile, style):
    """(figure as drawn, its tables, view, TeX page, renderer) of a checked figure."""
    from .emit import preamble
    from .geometry import has_wide
    from .profiles import get_profile
    preset, look, _ = _look(style)
    try:
        prof = get_profile(profile)
    except KeyError as exc:
        raise DataFigureError(str(exc.args[0])) from None
    drawing = _renderer(figure["kind"])
    try:
        figure, tables = drawing.gather(figure, files)
        view = drawing.prepare(figure, tables, prof, preset, look)
        view["wide"] = any(has_wide(t) for t in drawing.words(view))
        # the page is cut to its contents: the line ends around the picture (and the Chinese font's) must not count as spaces
        page = preamble(prof) + r"\unskip" + drawing.tex(view) + "\\unskip%\n\\end{document}\n"
    except ChartError as exc:
        raise DataFigureError(str(exc)) from None
    return figure, tables, view, page, drawing


def _formats(formats) -> tuple[str, ...]:
    formats = tuple(dict.fromkeys(formats or ("pdf", "svg", "png")))
    if any(f not in FORMATS for f in formats):
        raise DataFigureError("formats 可选 pdf、svg、png、tex")
    return formats


def describe(tables: dict[str, Table]) -> dict:
    return {"data": {name: table.describe() for name, table in tables.items()},
            "next_step": "按这些列写 figure：kind 选 " + "、".join(SHAPES) + "，再调用一次"}


def publish(workspace, figure: dict, name: str | None = None, *, formats=None, profile="ieee-single", style=None) -> dict:
    """Draw a figure from result files of the workspace into a folder of its own; with only ``data``, list the columns."""
    if not isinstance(figure, dict):
        raise DataFigureError("figure 要写成 {\"kind\": …, \"data\": …, …}")
    _check(figure.get("data"), "data", "data")
    given = figure["data"] if isinstance(figure["data"], dict) else {"data": figure["data"]}
    sources = {}
    for key, source in given.items():
        if not isinstance(source, str):
            raise DataFigureError(f"data.{key} 写结果文件的路径")
        sources[key] = workspace._path(source)
    looking = set(figure) <= {"data", "format"}
    if not looking:
        validate(figure)
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise DataFigureError("name 是文件名：1～60 个文字、数字、下划线或连字符，如 efficiency_vs_load")
        formats = _formats(formats)
    files = data_table.Files({key: (path, path.relative_to(workspace.root).as_posix()) for key, path in sources.items()})
    if looking:
        return describe(files.tables())
    figure, tables, view, page, drawing = _drawn(figure, files, profile, style)
    base = workspace._path(workspace.output_dir / FOLDER)
    folder, n = base / name, 1
    while folder.exists():
        n += 1
        folder = base / f"{name}-{n}"
    folder.mkdir(parents=True)
    try:
        return _write(folder, name, figure, tables, view, page, drawing, formats, profile, style)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def _write(folder, name, figure, tables, view, page, drawing, formats, profile, style) -> dict:
    from .compile import build
    from .profiles import get_profile
    from .waveforms import store_csv_snapshot
    kept = {}
    for key, columns in view["used"].items():
        raw, about = data_table.snapshot(tables[key], columns)
        sha = hashlib.sha256(raw).hexdigest()
        file = folder / DATA / f"{key}_{sha[:16]}.csv"
        store_csv_snapshot(file, raw, sha)
        kept[key] = {"source": file.relative_to(folder).as_posix(), "sha256": sha, **about}
    project = {"format": FORMAT, **{k: deepcopy(v) for k, v in figure.items() if k not in ("format", "data")}, "data": kept,
               "print": {"profile": get_profile(profile).name, "style": _look(style)[2]}}
    path = folder / f"{name}.json"
    path.write_text(json.dumps(project, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    files = build(page, folder, name, formats)
    shown = drawing.summary(view)
    receipt = {"format": RECEIPT, "figure": path.name, "kind": figure["kind"], **project["print"],
               "sources": {key: tables[key].origin for key in kept}, "drawn": shown, "caption": drawing.caption(view), "note": NOTE}
    receipt_path = folder / f"{name}.receipt.json"
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return {"folder": str(folder), "project": str(path), "receipt": str(receipt_path), "files": {k: str(v) for k, v in files.items()},
            **print_size(view), "drawn": shown, "caption": receipt["caption"], "note": NOTE}


def print_size(view) -> dict:
    return {"size_cm": [round(view["left_cm"] + view["width_cm"] + view["right_cm"], 2), round(view["total_cm"] + view["top_cm"], 2)]}


def columns(path) -> dict:
    """The columns of a result file, or of the files a figure names (command line)."""
    path = Path(path)
    try:
        given = json.loads(path.read_text(encoding="utf-8-sig")) if path.suffix.lower() == ".json" else None
    except (OSError, ValueError):
        given = None
    if isinstance(given, dict) and "data" in given and "kind" in given:
        return describe(load(path)[1].tables())
    return describe({"data": data_table.read(path, path.name)})


def load(path: Path) -> tuple[dict, data_table.Files]:
    """A figure and its files: a published project with its copies, or a hand-written one that names result files."""
    path = Path(path)
    try:
        figure = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError:
        raise DataFigureError(f"没有数据图文件 {path}") from None
    except ValueError as exc:
        raise DataFigureError(f"{path} 不是能读的 JSON：{exc}") from None
    said = figure.pop("print", None) if isinstance(figure, dict) else None
    validate(figure)
    given = figure["data"] if isinstance(figure["data"], dict) else {"data": figure["data"]}
    tables = {}
    for key, source in given.items():
        if isinstance(source, str):
            tables[key] = (path.parent / source, source)
            continue
        file = path.parent / str(source.get("source"))
        try:
            raw = file.read_bytes()
        except OSError:
            raise DataFigureError(f"数据 {source.get('source')} 找不到；整个数据图文件夹要一起复制") from None
        if hashlib.sha256(raw).hexdigest() != source.get("sha256"):
            raise DataFigureError(f"数据 {source.get('source')} 的内容变过，和工程里记的不同；请从原结果重新出图")
        tables[key] = data_table.restore(raw, source, str(source.get("source")))
    figure["print"] = said if isinstance(said, dict) else {}
    return figure, data_table.Files(tables)


def export(path, out_dir, name: str | None = None, *, formats=None, profile=None, style=None) -> dict:
    """Draw a figure file again (command line)."""
    from .compile import build
    figure, files = load(path)
    said = figure.pop("print")
    _, _, view, page, drawing = _drawn(figure, files, profile or said.get("profile") or "ieee-single", style or said.get("style"))
    files = build(page, Path(out_dir), name or Path(path).stem, _formats(formats))
    return {"files": {k: str(v) for k, v in files.items()}, **print_size(view), "drawn": drawing.summary(view), "caption": drawing.caption(view)}
