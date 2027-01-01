"""Measured/simulated CSV -> manually bound time intervals -> paper figures.

CSV samples are immutable inputs. The coordinate table owns all display and
binding settings. No operating state is inferred from current or voltage.
"""
from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from copy import deepcopy
import csv
from dataclasses import dataclass
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile

from .compile import build
from .emit import _callout, _n, preamble
from .geometry import Scale, has_wide, text_size
from .layout import Layout
from .modes import modes_of
from .pmsm import QUANTITIES as MOTOR_QUANTITIES
from .pipeline import LayoutRejected, render_modes
from .profiles import Profile, get_profile
from .regions import INKS, LINE_HEAD, Callout, ink_rgb, ink_tikz, valid_ink
from .validate import ARROW_TEXT, check
from .waveform_source import unaccepted
from . import waveform_insets as insets

MAX_BYTES = 64 * 1024 * 1024
MAX_ROWS = 1_000_000
# the time column and one per probe: a run with every probe the simulation allows (spice.MAX_PROBES,
# 32) writes 33 columns, and its own record has to read back (12-07 supercap trial run: a diagnostic
# copy with 32 probes could not be read under the old limit of 32 columns in all)
MAX_COLUMNS = 33
# Complete resonant periods retain short commutations and repeated states.
MAX_BOUNDARIES = 257
UNITS = {"s": 1.0, "ms": 1e-3, "us": 1e-6}
COLORS = ("#c8102e", "#2457d6", "#17845a", "#8753a0", "#b66b0a", "#237c89")
# "shade": alternate grey bands per interval, "Mode k" above the top channel.
# "lines": dashed boundaries and t0, t1, ... only (the original figure).
SLICE_STYLES = ("shade", "lines")
# How the combined figure places the chart and the mode diagrams:
# stack = all in one column, side = chart left / modes right (double column),
# grid = chart on top / modes below, two per row on a double column.
ARRANGEMENTS = ("stack", "side", "grid")
# Mode tags: below this interval width (cm) print "k" instead of "Mode k",
# below MIN_TAG_CM print nothing. 8 pt "Mode 3" is about 1.0 cm wide.
FULL_TAG_CM, MIN_TAG_CM = 1.25, .3
# Gap between the stacked mode diagrams of the side/grid layouts (pt).
MODE_GAP_PT = 8
# Printed chart rows (cm). The channels share one time axis, so only the
# bottom row carries tick numbers and the rows sit this close together.
ROW_CM, ROW_GAP_CM = 1.55, .3
# About this many labelled values on a value axis, at a 1/2/5 x 10^n step.
Y_TICKS = 3
# A time slice of the drawn trace holding more switching periods than this is filled from its lowest
# to its highest sample: up to two periods the four points kept per slice still follow the shape.
BAND_PERIODS = 2
# A move counts as half a period when it covers this share of the slice's range, so that solver noise
# is no period while ripple riding on a start-up ramp up to three times as high still is.
BAND_SWING = .25
# How far a drawn line may pass from a recorded sample, of the channel's range in the window, where the figure has
# points left for it; and the step between two neighbouring samples that counts as an edge (a gate, a trip).
FOLLOW, EDGE = .02, .5
# Use the constant-trace scale for relative changes below a part per trillion (solver roundoff).
DC_SCALE_TOL = 1e-12
# Space kept between neighbouring t0, t1, ... labels when they crowd (cm).
LABEL_GAP_CM = .05
# Manual notes (waveform.notes): text, an arrow, or a small open circle on a
# key point. Coordinates are [time in s, channel value], so a note stays on
# its sample when the window or the column width changes.
NOTE_KINDS = ("text", "arrow", "dot", "dimension")
MAX_NOTES = 40
# Dragged label offsets (notes' "offset", waveform.label_offsets) in printed
# cm; further than this is off the figure.
MAX_OFFSET_CM = 3.0
DOT_CM = .06          # radius of a key-point circle, about the size of 8 pt "o"
# Note arrows are thin (IEEE line art), not the 1.6x circuit callout stroke.
NOTE_WEIGHT = .8
DOT_LABEL_OFFSET = (.08, .08)   # default label of a key point: up and right
DIMENSION_LABEL_OFFSET = (0, .08)
DIMENSION_CAP_CM = .08   # half-height of a time-span end tick on paper
DIMENSION_TAIL_CM = LINE_HEAD * 2.5  # arrows go outside intervals too short for two heads
LEGEND_LINE_CM, LEGEND_GAP_CM = .3, .12  # short colour key and text separation
# Physical sizes shared by the SVG editor and TeX. TeX points are 1/72.27 in.
PT_CM = 2.54 / 72.27
CHART_LEFT_CM, CHART_RIGHT_CM = 1.25, .3
CHART_TOP_CM, CHART_BOTTOM_CM = .65, .75
CARD_TOP_CM = .12         # above the first axis of a chart without t0, t1, ... on a card
# A figure of data that no acceptance run made says so on a line of its own under the time axis
# (waveform_source.unaccepted): this many times the type size high.
MARK_LINES = 1.5
MARK_INK = "red!75!black"
# Value-axis titles are printed rotated, left of each row, in the profile's type size: one size
# across the figure, as IEEE asks, so a long title is never shrunk. A title that would come within
# TITLE_SPACING_CM of the next row's title (12-08: "数值电容供电流 [A]" ran into it) is set on two
# lines: the unit alone on the second when the name fits one line, else broken at a space or a
# Latin/CJK boundary, else between CJK characters (as Chinese typesetting allows). Rows grow
# taller only when two lines still do not fit. All titles share one centre so they line up, clear
# of the widest tick number; when that block does not fit CHART_LEFT_CM the left margin widens and
# the plot narrows, so the figure keeps its column width.
TITLE_X_CM = 1.05          # centre of a one-line title left of the axis (the layout before 12-08)
TITLE_SPACING_CM = .15     # kept between the ends of neighbouring rows' titles: half the row gap
TITLE_EDGE_CM = .05        # kept between the title block and the paper's left edge
TITLE_TICK_GAP_CM = .08    # about 2.3 pt: what the old fixed offset left beside a five-character tick
                           # such as 11.96 (most of the 12-05 supercap figures), which reads clearly
TICK_X_CM = .1             # tick numbers are anchored this far left of the axis
TIKZ_INNER_SEP_EM = .3333  # TikZ's default inner sep around a node's text
# Advance widths (em) of the chart's text glyphs: mathptmx sets Times, whose widths are the Adobe
# Times-Roman metrics below (printable ASCII in order). A CJK character is one em; any other glyph
# is taken as OTHER_GLYPH_EM. A subscript is set at TeX's script size, 6 pt beside 8 pt text.
TIMES_EM = dict(zip(
    " !\"#$%&'()*+,-./0123456789:;<=>?@ABCDEFGHIJKLMNOPQRSTUVWXYZ[\\]^_`abcdefghijklmnopqrstuvwxyz{|}~",
    (.25, .333, .408, .5, .5, .833, .778, .333, .333, .333, .5, .564, .25, .333, .25, .278,
     .5, .5, .5, .5, .5, .5, .5, .5, .5, .5, .278, .278, .564, .564, .564, .444, .921,
     .722, .667, .667, .722, .611, .556, .722, .722, .333, .389, .722, .611, .889,
     .722, .722, .556, .722, .667, .556, .611, .722, .722, .944, .722, .722, .611,
     .333, .278, .333, .469, .5, .333,
     .444, .5, .444, .5, .444, .333, .5, .5, .278, .278, .5, .278, .778,
     .5, .5, .5, .5, .333, .389, .278, .5, .5, .722, .5, .5, .444,
     .48, .2, .48, .541), strict=True))
OTHER_GLYPH_EM = .6
SCRIPT_SCALE = .75
MAX_ROW_CM = 12            # the plot style's own upper limit for a row's height
# A CJK line does not start with closing punctuation or end with opening punctuation.
NO_LINE_START, NO_LINE_END = set("，。、：；！？）】」』〉》"), set("（【「『〈《")
NOTE_LIMITS = {"font_pt": (5, 20), "line_pt": (.1, 2), "radius_cm": (.02, .3)}
NUDGE_CM = .01  # ordinary arrow key; Shift moves ten times as far
CHANNEL_UNITS = {unit: unit.replace("_", "/") for unit in
                 ("V", "A", "W", "var", "Hz", "1", *(q["unit"] for q in MOTOR_QUANTITIES.values()))}


def column_defaults(column: str) -> dict[str, str]:
    """CSV suffixes are hints for new channels, never replacements for edits."""
    for unit in sorted(CHANNEL_UNITS, key=len, reverse=True):
        suffix = "_" + unit
        if column.endswith(suffix):
            return {"label": column[:-len(suffix)], "unit": CHANNEL_UNITS[unit]}
    return {"label": column, "unit": ""}


def channel_of(name: str, columns) -> str | None:
    """The one column a probe's name means: the column itself, or the one whose name is it plus the unit suffix
    the CSV exporter adds.  None when there is none, or more than one."""
    matches = [name] if name in columns else [c for c in columns if column_defaults(c)["label"] == name]
    return matches[0] if len(matches) == 1 else None


@dataclass
class Data:
    columns: dict[str, array]
    time: array


def parse_csv(raw: bytes, time_column: str | None = None, time_unit="s", *, max_bytes: int = MAX_BYTES,
              max_rows: int = MAX_ROWS, max_columns: int = MAX_COLUMNS) -> Data:
    """Limits guard files people load; a run this program wrote itself may pass larger ones."""
    if len(raw) > max_bytes:
        raise ValueError(f"CSV 最大支持 {max_bytes // (1024 * 1024)} MiB")
    if time_unit not in UNITS:
        raise ValueError("时间单位请选择 s、ms 或 us")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("CSV 请保存为 UTF-8 编码") from exc
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    headers = [h.strip() for h in next(reader, [])]
    if len(headers) > max_columns:
        raise ValueError(f"CSV 有 {len(headers)} 列，超过上限 {max_columns} 列（时间加 {max_columns - 1} 个通道）；"
                         "请减少通道，或只导出要看的通道")
    if len(headers) < 2 or any(not h or len(h) > 120 for h in headers):
        raise ValueError(f"CSV 第一行需为 2～{max_columns} 个非空列名（每列名最多 120 字）")
    if len(set(headers)) != len(headers):
        raise ValueError("CSV 列名不能重复")
    time_column = time_column or headers[0]
    if time_column not in headers:
        raise ValueError(f"CSV 没有时间列：{time_column}")
    columns = {h: array("d") for h in headers}
    count = 0
    for line, row in enumerate(reader, 2):
        if not row or all(not v.strip() for v in row):
            continue
        if len(row) != len(headers):
            raise ValueError(f"CSV 第 {line} 行列数不一致")
        try:
            values = [float(v) for v in row]
        except ValueError as exc:
            raise ValueError(f"CSV 第 {line} 行包含非数值；首行之后只能是数值") from exc
        if not all(math.isfinite(v) for v in values):
            raise ValueError(f"CSV 第 {line} 行包含 NaN 或无穷大")
        for key, value in zip(headers, values):
            columns[key].append(value)
        count += 1
        if count > max_rows:
            raise ValueError("CSV 最大支持 100 万行")
    if count < 2:
        raise ValueError("CSV 至少需要两行数值")
    time = array("d", (t * UNITS[time_unit] for t in columns[time_column]))
    if any(not math.isfinite(t) for t in time) or any(b <= a for a, b in zip(time, time[1:])):
        raise ValueError("时间列必须有限且严格递增，不能有重复时间")
    return Data(columns, time)


def circuit_signature(lay: Layout) -> str:
    # Geometry/typography edits do not invalidate simulation data.
    if "modules" in lay.extra:
        from .modules import assemble
        try:
            lay = assemble(lay).sheets
        except (ValueError, KeyError, TypeError):
            # A broken module cannot still match the last usable circuit.
            return hashlib.sha256(json.dumps(lay.to_dict(), sort_keys=True).encode()).hexdigest()
    d = lay.to_dict()
    physical = {"parts": sorted((e.id, e.kind, sorted(e.pins), e.opts.get("diode", True)) for e in lay.elements),
                "nets": sorted(sorted(p for p, n in lay.netlist.items() if n == net)
                               for net in set(lay.netlist.values())),
                "simulation": d.get("simulation", {})}
    return hashlib.sha256(json.dumps(physical, sort_keys=True).encode()).hexdigest()


def _number(value) -> float:
    if isinstance(value, bool):
        raise ValueError("时间必须是有限数值")
    try:
        value = float(value)
    except (ValueError, TypeError) as exc:
        raise ValueError("时间必须是有限数值") from exc
    if not math.isfinite(value):
        raise ValueError("时间必须是有限数值")
    return value


def validate_settings(lay: Layout, cfg: dict, data: Data, *, bound=False) -> dict:
    if not isinstance(cfg, dict):
        raise ValueError("waveform 需为设置对象")
    if cfg.get("version") != 1:
        raise ValueError("不支持的 waveform 版本")
    if "run_source" in cfg:
        from .waveform_source import validate_source
        validate_source(cfg["run_source"], cfg.get("sha256"))
        if cfg["run_source"]["kind"] == "ngspice" and (cfg.get("time_column") != "time_s" or cfg.get("time_unit") != "s"):
            raise ValueError("原生 ngspice 记录的时间列为 time_s，单位为秒。")
    if "mode_source" in cfg:
        from .modes import validate_source
        try:
            validate_source(cfg["mode_source"])
        except ValueError as exc:
            raise ValueError(str(exc).replace("modes.source", "waveform.mode_source")) from exc
    if cfg.get("display_unit") not in UNITS:
        raise ValueError("显示时间单位请选择 s、ms 或 us")
    if cfg.get("slice_style", "shade") not in SLICE_STYLES:
        raise ValueError(f"waveform.slice_style 只能是 {' / '.join(SLICE_STYLES)}："
                         f"{cfg.get('slice_style')!r}")
    if cfg.get("arrange", "stack") not in ARRANGEMENTS:
        raise ValueError(f"waveform.arrange 只能是 {' / '.join(ARRANGEMENTS)}："
                         f"{cfg.get('arrange')!r}")
    if type(cfg.get("time_marks", True)) is not bool:
        raise ValueError("waveform.time_marks 只能是 true 或 false：没有分界时，时间范围两端标不标 t0、t1")
    window = [_number(t) for t in cfg.get("window", [])]
    if len(window) != 2 or not data.time[0] <= window[0] < window[1] <= data.time[-1]:
        raise ValueError("显示范围必须位于 CSV 时间范围内，且起点小于终点")
    marks = [_number(t) for t in cfg.get("boundaries", [])]
    if not 2 <= len(marks) <= MAX_BOUNDARIES or marks[0] != window[0] or marks[-1] != window[1]:
        raise ValueError(f"需要 2～{MAX_BOUNDARIES} 条分界线，首尾必须与显示范围一致")
    if any(b <= a for a, b in zip(marks, marks[1:])):
        raise ValueError("时间分界线必须严格递增，不能重合")
    bindings = cfg.get("intervals", [])
    if not isinstance(bindings, list) or len(bindings) != len(marks) - 1:
        raise ValueError("每个时间区间都需对应一个模态选项")
    names = [m.get("name") for m in lay.modes]
    for name in bindings:
        if not bound and (name is None or isinstance(name, str)):
            continue
        if not isinstance(name, str) or names.count(name) != 1:
            raise ValueError(f"请为每个区间选择唯一且仍然存在的模态：{name or '尚未选择'}")
    channels = cfg.get("channels", [])
    if not isinstance(channels, list) or not 1 <= len(channels) <= 6:
        raise ValueError("请选择 1～6 个波形通道")
    seen = set()
    for c in channels:
        if not isinstance(c, dict):
            raise ValueError("每个通道需为设置对象")
        column = c.get("column")
        if column not in data.columns or column == cfg.get("time_column") or column in seen:
            raise ValueError(f"波形通道不存在、重复或等于时间列：{column}")
        seen.add(column)
        for key in ("label", "unit"):
            if not isinstance(c.get(key), str) or len(c[key]) > 60:
                raise ValueError("通道标签和单位需为最多 60 字的文字")
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", c.get("color", "")):
            raise ValueError("波形颜色需为 #rrggbb")
        if c.get("line", "solid") not in insets.LINE_STYLES:
            raise ValueError(f"通道 {column} 线型无效")
        unknown = set(c) - {"column", "label", "unit", "color", "axis_group", "line"}
        if unknown:
            raise ValueError(f"通道 {column} 不支持字段 {', '.join(sorted(unknown))}")
        group = c.get("axis_group")
        if "axis_group" in c and (not isinstance(group, str) or not group.strip() or len(group) > 60):
            raise ValueError(f"通道 {column} 的 axis_group 需为 1～60 字的非空文字；独立纵轴请省略此字段")
    for group in axis_groups(channels):
        if len({c["unit"] for c in group}) > 1:
            raise ValueError(f"同轴组 {group[0]['axis_group']} 的通道单位必须相同；请统一单位或使用独立纵轴")
    # A note may sit on a hidden channel: it is kept, just not drawn.
    _check_notes(cfg, set(data.columns) - {cfg.get("time_column")})
    insets.validate(cfg, set(data.columns) - {cfg.get("time_column")})
    from .waveform_xy import validate as validate_xy
    validate_xy(cfg, data)
    from .waveform_spectrum import validate as validate_spectrum
    validate_spectrum(cfg)
    return cfg


def _pair(value, what: str) -> list[float]:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError(f"{what} 需为两个数 [x, y]")
    return [_number(v) for v in value]


def _offset(value, what: str) -> list[float]:
    dx, dy = _pair(value, what)
    if max(abs(dx), abs(dy)) > MAX_OFFSET_CM:
        raise ValueError(f"{what} 偏移超过 {MAX_OFFSET_CM:g} cm，已拖出图外")
    return [dx, dy]


def _check_notes(cfg: dict, channels: set) -> None:
    offsets = cfg.get("label_offsets", {})
    if not isinstance(offsets, dict):
        raise ValueError("waveform.label_offsets 需为对象，如 {\"t1\": [0.2, 0]}")
    for key, value in offsets.items():
        if not re.fullmatch(r"(t|mode)\d{1,3}", key):
            raise ValueError(f"waveform.label_offsets 的键只能是 t0、t1… 或 mode0、mode1…：{key!r}")
        _offset(value, f"waveform.label_offsets.{key}")
    notes = cfg.get("notes", [])
    if not isinstance(notes, list) or len(notes) > MAX_NOTES:
        raise ValueError(f"waveform.notes 需为列表，最多 {MAX_NOTES} 条")
    for i, note in enumerate(notes):
        name = f"waveform.notes[{i}]"
        if not isinstance(note, dict):
            raise ValueError(f"{name} 需为对象")
        kind = note.get("kind")
        if kind not in NOTE_KINDS:
            raise ValueError(f"{name}.kind 只能是 {' / '.join(NOTE_KINDS)}：{kind!r}")
        if note.get("channel") not in channels:
            raise ValueError(f"{name}.channel 需为 CSV 中的通道列名：{note.get('channel')!r}")
        text = note.get("text", "")
        if not isinstance(text, str) or len(text) > 120:
            raise ValueError(f"{name}.text 需为最多 120 字的文字")
        if kind == "text" and not text.strip():
            raise ValueError(f"{name} 是文字标注，text 不能为空")
        if ARROW_TEXT.fullmatch(text.strip()):
            raise ValueError(f"{name}.text 把箭头写成了文字；请改用 kind: arrow，填 from 和 to")
        if text.count("$") % 2:
            raise ValueError(f"{name}.text 的 $ 不成对")
        if kind in ("arrow", "dimension"):
            if "at" in note:
                raise ValueError(f"{name} 是箭头，用 from（箭尾）和 to（箭头尖），不用 at")
            a, b = _pair(note.get("from"), f"{name}.from"), _pair(note.get("to"), f"{name}.to")
            if a == b:
                raise ValueError(f"{name} 的 from 与 to 不能相同")
            if kind == "dimension" and (a[0] == b[0] or a[1] != b[1]):
                raise ValueError(f"{name} 的区间尺寸线需有不同时间、相同纵坐标的 from / to")
        else:
            _pair(note.get("at"), f"{name}.at")
        if not valid_ink(note.get("color", "black")):
            raise ValueError(f"{name}.color 需为 black、gray、red、blue 等颜色名或 #rrggbb")
        if "offset" in note:
            _offset(note["offset"], f"{name}.offset")
        allowed = {"kind", "channel", "text", "color", "offset", "font_pt"}
        allowed.update({"from", "to", "line_pt"} if kind in ("arrow", "dimension") else {"at"})
        if kind == "dot":
            allowed.update({"line_pt", "radius_cm"})
        unknown = set(note) - allowed
        if unknown:
            raise ValueError(f"{name} 不支持字段 {', '.join(sorted(unknown))}；允许：{', '.join(sorted(allowed))}")
        for field, (lo, hi) in NOTE_LIMITS.items():
            if field in note:
                value = note[field]
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or not lo <= value <= hi):
                    raise ValueError(f"{name}.{field} 需为 {lo:g}～{hi:g} 的有限数值")


def _turns(values, first: int, last: int, swing: float) -> int:
    """How often the samples first..last-1 turn round, counting only moves of at least ``swing``."""
    turns, way = 0, 0
    top = bottom = values[first]
    for i in range(first + 1, last):
        v = values[i]
        if v > top:
            top = v
        if v < bottom:
            bottom = v
        if way <= 0 and v - bottom >= swing:
            turns, way, top = turns + (way < 0), 1, v
        elif way >= 0 and top - v >= swing:
            turns, way, bottom = turns + (way > 0), -1, v
    return turns


def _follow(time, values, kept: list[int], tolerance: float, limit: int) -> list[int] | None:
    """The samples a line through ``kept`` needs besides them to pass every sample between them within
    ``tolerance``; None when that takes more than ``limit``."""
    extra, spans = [], list(zip(kept, kept[1:]))
    while spans:
        a, b = spans.pop()
        if b - a < 2:
            continue
        slope, worst, at = (values[b] - values[a]) / (time[b] - time[a]), tolerance, None
        for i in range(a + 1, b):
            gap = abs(values[i] - values[a] - slope * (time[i] - time[a]))
            if gap > worst:
                worst, at = gap, i
        if at is not None:
            if len(extra) >= limit:
                return None
            extra.append(at)
            spans += [(a, at), (at, b)]
    return extra


def trace(data: Data, column: str, window: list[float], budget=2400) -> tuple[list, list]:
    """What a chart draws of one column over a window: (points, bands), see drawn()."""
    return drawn(data, column, window, budget)[:2]


def drawn(data: Data, column: str, window: list[float], budget=2400) -> tuple[list, list, list]:
    """What a chart draws of one column over a window: (points, bands, slanted).

    ``points`` are time-ordered first/min/max/last per time slice; spikes are never averaged away.
    The slices are equally long. A record's step may change on the way (a coarse start, then a fine
    step), and slices holding equally many rows would then spread the coarse part over dozens of
    switching periods each: four points of such a slice join up into a slow sawtooth the circuit
    never had.

    ``bands`` are closed outlines [[t, value], ...] from the highest down to the lowest sample of
    neighbouring slices that hold more than BAND_PERIODS periods (one is enough beside such a slice).
    No line can show those periods at this scale, so the chart fills the range they cover.

    Those four points alone draw a latch that trips late in its slice as a ramp over the whole slice, and a short
    protection pulse as a triangle.  The points the flat slices leave over go to the slices whose line strays from
    the record (_follow), the ones that need the fewest first, so that both samples beside a rare edge are drawn.
    ``slanted`` are the times of the edges the budget did not reach.

    Include neighbours of the view edges, then clip at render time. Keep each channel's own extrema
    (not the indices from some other channel).
    """
    time, values = data.time, data.columns[column]
    inside, end = bisect_left(time, window[0]), bisect_right(time, window[1])
    start, stop = max(0, inside - 1), min(len(time), end + 1)
    if stop - start <= budget // 4:
        return [[time[i], values[i]] for i in range(start, stop)], [], []
    slices = max(1, (budget - 2) // 4)        # two points go to the neighbours outside the view
    width = (window[1] - window[0]) / slices
    kept, bands, run, lines, cells = list(range(start, inside)), [], [], [], []

    def close():
        if run:
            (t0, _, hi0, _, lo0, _), (*_, t1) = run[0], run[-1]
            hi1, lo1 = run[-1][2], run[-1][4]
            bands.append([[t0, hi0], *([r[1], r[2]] for r in run), [t1, hi1],
                          [t1, lo1], *([r[3], r[4]] for r in reversed(run)), [t0, lo0]])
            run.clear()

    first = inside
    for k in range(1, slices + 1):
        last = end if k == slices else bisect_left(time, window[0] + k * width, first, end)
        if last <= first:
            continue                          # the step is longer than the slice; the line goes on
        low = min(range(first, last), key=values.__getitem__)
        high = max(range(first, last), key=values.__getitem__)
        kept.extend(sorted({first, last - 1, low, high}))
        swing = (values[high] - values[low]) * BAND_SWING
        cells.append((first, last, low, high, _turns(values, first, last, swing)
                      if last - first > 4 * BAND_PERIODS and swing > 0 else 0))
        first = last
    filled = [cell[4] > 2 * BAND_PERIODS for cell in cells]
    for order in (range(1, len(cells)), range(len(cells) - 2, -1, -1)):
        step = 1 if order.step > 0 else -1
        for k in order:
            # just over two periods per slice: the count wavers, and the band would be in pieces a slice long
            filled[k] = filled[k] or filled[k - step] and cells[k][4] > BAND_PERIODS
    for (first, last, low, high, _), full in zip(cells, filled):
        if full:
            run.append((time[first], time[high], values[high], time[low], values[low], time[last - 1]))
        else:
            close()
            lines.append((first, last, low, high))
    close()
    kept.extend(range(end, stop))
    drawn_values = [values[i] for i in kept]
    height = max(drawn_values) - min(drawn_values)
    left, wanted, slanted = budget - len(kept), [], []
    for first, last, low, high in lines:
        if values[high] - values[low] > FOLLOW * height:
            corners = sorted({first, last - 1, low, high})
            wanted.append((_follow(time, values, corners, FOLLOW * height, budget // 8), corners))
    for extra, corners in sorted(wanted, key=lambda item: budget if item[0] is None else len(item[0])):
        if extra is not None and len(extra) <= left:
            kept.extend(extra)
            left -= len(extra)
            continue
        have = set(corners)
        slanted.extend(time[i] for i in range(corners[0] + 1, corners[-1] + 1)
                       if abs(values[i] - values[i - 1]) >= EDGE * height and not {i - 1, i} <= have)
    return [[time[i], values[i]] for i in sorted(kept)], bands, sorted(slanted)


def edge_window(data: Data, column: str, window: list[float], at: float, budget=2400) -> list[float]:
    """The widest window around ``at``, halving ``window``, in which every edge of the column is drawn upright."""
    left, right = window
    while drawn(data, column, [left, right], budget)[2]:
        width = (right - left) / 2
        left = min(max(left, at - width / 2), right - width)
        right = left + width
    return [left, right]


def samples(data: Data, column: str, window: list[float], budget=2400) -> list[list[float]]:
    """The points alone, see trace()."""
    return trace(data, column, window, budget)[0]


def last_period(data: Data, column: str) -> list[float]:
    if column not in data.columns:
        raise ValueError("请选择 PWM 参考通道")
    values = data.columns[column]
    low, high = min(values), max(values)
    if high - low <= 1e-12:
        raise ValueError("该通道没有开关跳变，请手动填写时间范围")
    threshold = (low + high) / 2
    rises, falls = [], []
    for i in range(1, len(values)):
        a, b = values[i - 1], values[i]
        if (a < threshold <= b) or (b < threshold <= a):
            t = data.time[i - 1] + (data.time[i] - data.time[i - 1]) * (threshold - a) / (b - a)
            (rises if b > a else falls).append(t)
    if len(rises) < 2:
        raise ValueError("至少需要两个 PWM 上升沿才能选出完整周期")
    begin, end = rises[-2:]
    middle = [t for t in falls if begin < t < end]
    if len(middle) != 1:
        raise ValueError("该区间不是单脉冲周期，请手动设置分界线")
    return [begin, middle[0], end]


def store_csv_snapshot(destination, raw, sha):
    """Concurrent imports may share a snapshot, but must never see a partial CSV."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists():
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
        try:
            temporary.write_bytes(raw)
            try:
                if os.name == "nt":
                    temporary.rename(destination)
                else:
                    os.link(temporary, destination)
                return
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
    if hashlib.sha256(WaveStore._bytes(destination)).hexdigest() != sha:
        raise ValueError("CSV 快照文件内容不一致，请保留现场并重新命名导入文件")


class WaveStore:
    def __init__(self, layout_path: Path):
        self.path = layout_path
        self.cache = {}

    def _resolve(self, name: str) -> Path:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("请指定 CSV 文件")
        path = Path(name).expanduser()
        return (path if path.is_absolute() else self.path.parent / path).resolve()

    def read(self, cfg: dict) -> Data:
        if not isinstance(cfg, dict):
            raise ValueError("waveform 需为设置对象")
        path = self._resolve(cfg.get("source"))
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size, cfg.get("sha256"),
               cfg.get("time_column"), cfg.get("time_unit"))
        if key not in self.cache:
            raw = self._bytes(path)
            if hashlib.sha256(raw).hexdigest() != cfg.get("sha256"):
                raise ValueError("CSV 内容已变化，请重新载入并核对时间区间")
            data = parse_csv(raw, cfg.get("time_column"), cfg.get("time_unit"))
            if len(self.cache) >= 3:
                self.cache.clear()
            self.cache[key] = data
        return self.cache[key]

    @staticmethod
    def _bytes(path):
        if path.stat().st_size > MAX_BYTES:
            raise ValueError("CSV 最大支持 64 MiB")
        return path.read_bytes()

    def import_csv(self, lay: Layout, req: dict, profile: str = "ieee-single", *, target="overview") -> dict:
        cfg = self.import_settings(lay, req)
        return self.preview(lay, cfg, profile, target=target)

    def import_settings(self, lay: Layout, req: dict) -> dict:
        """Capture the CSV in the project, independently of the view that will display it."""
        source = None
        if "text" in req:
            if not isinstance(req["text"], str):
                raise ValueError("CSV 内容需为文本")
            raw = req["text"].encode("utf-8")
            name = Path(req.get("filename", "waveform.csv")).stem
        else:
            source = self._resolve(req.get("source"))
            raw, name = self._bytes(source), source.stem
        data = parse_csv(raw, req.get("time_column"), req.get("time_unit", "s"))
        sha = hashlib.sha256(raw).hexdigest()
        from . import screen_mark
        from .waveform_source import SCREENED, imported_source, unaccepted
        previous = earlier = lay.extra.get("waveform", {})
        said = screen_mark.paper_of(source) if source else req.get("run_source")
        # Whose a file is, only what comes with it tells.  What the project says of the same bytes, had before from
        # wherever, holds for its own snapshot read anew (another time column, say), not for a file brought in now.
        if source and previous.get("sha256") == sha and self._resolve(previous.get("source")) == source:
            looked = unaccepted(previous) is not None
        elif source:
            looked = screen_mark.owns(source)
            if screen_mark.original(source, sha):
                earlier = {}
        else:
            looked = (screen_mark.named(req.get("filename", ""))
                      or screen_mark.known(sha, len(raw), self.path.parent, said))
        # what came with a screening's file is read with care: copied while the screening ran, it is not in its last form
        record = imported_source(None if looked else source, sha, earlier, req.get("external") is True,
                                 None if looked else req.get("run_source"),
                                 screened=screen_mark.as_imported(said, sha, [data.time[0], data.time[-1]]) if looked else None)
        name = re.sub(r"[^\w-]+", "_", name).strip("_") or "waveform"
        # the snapshot of a quick screening's data says so in its name, and any snapshot of a run's says beside it
        # whose it is, for the next one who takes it
        looked = isinstance(record, dict) and record.get("kind") == SCREENED
        file = screen_mark.snapshot_name(name, sha) if looked else f"{name[:60]}_{sha[:16]}.csv"
        destination = self.path.parent / "waveforms-data" / file
        store_csv_snapshot(destination, raw, sha)
        if record is not None and record != {"kind": "external"}:
            screen_mark.write_origin(destination, record)
        time_column = req.get("time_column") or next(iter(data.columns))
        channels = []
        for key in data.columns:
            if key == time_column:
                continue
            channels.append({"column": key, **column_defaults(key),
                             "color": COLORS[len(channels)]})
            if len(channels) == 3:
                break
        window = [data.time[0], data.time[-1]]
        cfg = {"version": 1, "source": destination.relative_to(self.path.parent).as_posix(),
               "sha256": sha, "time_column": time_column,
               "time_unit": req.get("time_unit", "s"),
               "display_unit": "us" if window[1] - window[0] < .001 else "ms",
               "relative_time": True,
               "window": window, "boundaries": window[:], "intervals": [None],
               "channels": channels, "circuit_signature": circuit_signature(lay)}
        if record is not None:
            cfg["run_source"] = record
        from .design_match import CONTROL_READ
        if (previous or {}).get("sha256") == sha and CONTROL_READ in previous:
            cfg[CONTROL_READ] = previous[CONTROL_READ]
        # A repeated run may reuse confirmed ranges/bindings, but only when the
        # columns and new time span still support them. Never invent a binding.
        if previous:
            candidate = {**cfg, **{k: deepcopy(previous[k]) for k in
                         ("window", "boundaries", "intervals", "channels", "display_unit", "relative_time",
                          "period_column", "slice_style", "arrange", "notes", "label_offsets", "xy", "insets", "plot_style", "grid", "time_marks")
                          if k in previous}}
            try:
                if candidate.get("period_column"):
                    marks = last_period(data, candidate["period_column"])
                    candidate.update(boundaries=marks, window=[marks[0], marks[-1]])
                validate_settings(lay, candidate, data)
                cfg = candidate
            except (ValueError, TypeError, KeyError):
                # A new time span or different channels still fit the same paper style.
                for field in ("plot_style", "grid"):
                    if field not in previous:
                        continue
                    try:
                        insets.validate({field: previous[field]})
                        cfg[field] = deepcopy(previous[field])
                    except ValueError:
                        pass
        return cfg

    def preview(self, lay: Layout, cfg: dict, profile: str = "ieee-single", *, target="overview") -> dict:
        data = self.read(cfg)
        validate_settings(lay, cfg, data)
        from .style_presets import wave_settings
        # the page draws the preset's colours; the settings it edits keep their own
        drawn, preset = wave_settings(lay.to_dict(), cfg, profile)
        channels = plot_channels(data, drawn)
        from .auto_modes import source_status
        current = deepcopy(lay)
        current.extra["waveform"] = cfg
        status = source_status(current, profile, self.path.parent)
        from .waveform_xy import preview as xy_preview
        sheet = paper(drawn, profile, target, [m.get("name") for m in lay.modes], channels=channels)
        if cfg.get("insets"):
            sheet["insets"] = insets.objects(data, drawn, sheet, channels)
        return {"config": cfg, "columns": list(data.columns), "rows": len(data.time),
                "xy": xy_preview(data, cfg, profile, [m.get("name") for m in lay.modes], preset),
                "column_defaults": {column: column_defaults(column) for column in data.columns
                                    if column != cfg["time_column"]},
                "paper": sheet, "plot_defaults": insets.new_style(),
                "extent": [data.time[0], data.time[-1]], "channels": channels,
                "stale": status["waveform_stale"], "source_status": status["waveform_status"],
                "source_note": status["waveform_note"],
                "binding_errors": [i for i, name in enumerate(cfg["intervals"])
                                   if name is not None and sum(m.get("name") == name for m in lay.modes) != 1]}


SUBSCRIPT_LABEL = re.compile(r"[A-Za-z]+_[A-Za-z0-9]+")
TEX_ESCAPES = {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "$": r"\$",
               "&": r"\&", "#": r"\#", "%": r"\%", "_": r"\_",
               "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}


def _text(value: str) -> str:
    # CSV headings are data, not executable TeX. Simple i_L / v_out labels
    # receive a subscript; all other text is escaped.
    if SUBSCRIPT_LABEL.fullmatch(value):
        a, b = value.split("_")
        return rf"${a}_{{\mathrm{{{b}}}}}$"
    return "".join(TEX_ESCAPES.get(c, c) for c in value)


def mode_tags(cfg: dict, names: list) -> list[int | None]:
    """1-based table index of each interval's mode; None when unbound."""
    return [names.index(n) + 1 if n in names else None for n in cfg["intervals"]]


def nice_ticks(lo: float, hi: float, count: int = Y_TICKS) -> list[float]:
    """Round values inside [lo, hi] at a 1/2/5 x 10^n step, at least two."""
    if lo == hi:
        return [lo]
    raw = max((hi - lo) / max(1, count - 1), math.ulp(max(abs(lo), abs(hi))))
    mag = 10 ** math.floor(math.log10(raw))
    if not mag:
        return [lo, hi]
    steps = [m * mag for m in (.1, .2, .5, 1, 2, 5, 10)]
    k = next(i for i, step in enumerate(steps) if step >= raw * (1 - 1e-9))
    while True:
        step = steps[k]
        # Tolerance for window ends like 19.999999995 us read from the CSV.
        first = math.ceil(lo / step - 1e-6)
        places = -math.floor(math.log10(step) + 1e-9)
        ticks = sorted({round(n * step, places) for n in range(first, math.floor(hi / step + 1e-6) + 1)})
        if len(ticks) >= 2:
            return ticks
        if k == 0:
            return [lo, hi]
        k -= 1


def tick_label(value: float, ticks: list[float]) -> str:
    step = abs(ticks[1] - ticks[0]) if len(ticks) > 1 else abs(value) or 1
    places = max(0, -math.floor(math.log10(step) + 1e-9))
    text = f"{value:.{places}f}"
    return "0" if float(text) == 0 else text


def is_binary(values) -> bool:
    """A PWM / gate channel: every shown sample is exactly 0 or 1. The unit is
    no guide, since normalised voltages and currents are dimensionless too."""
    return set(values) <= {0.0, 1.0}


def axis(channel: dict, points: list, window: list[float]) -> dict:
    """Value range and labelled ticks of one row, shared by editor and export."""
    left, right = window
    visible = [v for t, v in points if left <= t <= right] or [v for t, v in points]
    if is_binary(visible):
        return {"range": [-.15, 1.15], "ticks": [0.0, 1.0], "labels": ["0", "1"]}
    lo, hi = min(visible), max(visible)
    pad = max(abs(hi) * .05, .05) if math.isclose(lo, hi, rel_tol=DC_SCALE_TOL) else (hi - lo) * .08
    lo, hi = lo - pad, hi + pad
    ticks = nice_ticks(lo, hi)
    return {"range": [lo, hi], "ticks": ticks, "labels": [tick_label(v, ticks) for v in ticks]}


def axis_title(channel: dict) -> str:
    # A dimensionless channel (PWM, unit "1") gets no "[1]".
    unit = channel.get("unit", "")
    return _text(channel["label"]) + (f" [{_text(unit)}]" if unit not in ("", "1") else "")


def glyphs_em(text: str) -> float:
    """Printed width (em) of plain text in the chart's fonts."""
    return sum(1. if has_wide(c) else TIMES_EM.get(c, OTHER_GLYPH_EM) for c in text)


def _title_words(channel: dict) -> list[tuple[str, str, float]]:
    """(TeX, separator before it, width in em) of each piece a title may break between: a CJK
    character, a run of other characters up to a space, and the unit. A subscript label (i_L) is
    one formula, never split."""
    label, unit = channel["label"], channel.get("unit", "")
    if SUBSCRIPT_LABEL.fullmatch(label):
        a, b = label.split("_")
        words = [(_text(label), "", glyphs_em(a) + SCRIPT_SCALE * glyphs_em(b))]
    else:
        raw, gap = [], ""
        for c in label:
            if c.isspace():
                gap = " " if raw else ""
            elif has_wide(c) or not raw or gap or has_wide(raw[-1][0][-1]):
                raw.append((c, gap))
                gap = ""
            else:
                raw[-1] = (raw[-1][0] + c, raw[-1][1])
        words = [("".join(TEX_ESCAPES.get(c, c) for c in text), sep, glyphs_em(text)) for text, sep in raw]
    if unit not in ("", "1"):
        words.append((f"[{_text(unit)}]", " ", glyphs_em(f"[{unit}]")))
    return words


def _line(words: list) -> tuple[str, float]:
    """TeX and printed width (em) of words set on one line."""
    tex = "".join((sep if i else "") + text for i, (text, sep, _) in enumerate(words))
    return tex, sum(em + (glyphs_em(sep) if i else 0) for i, (_, sep, em) in enumerate(words))


def title_lines(channel: dict, room: float, font_pt: float) -> list[tuple[str, float]]:
    """(TeX, printed width in cm) of each line of a value-axis title: the whole title when it fits
    ``room`` (cm), else two lines, never breaking a Latin word, a formula or the unit. Breaks, in
    order of preference: before the unit when the name fits one line; at a space or a Latin/CJK
    boundary; between CJK characters. Among breaks of one kind that fit, the most even lines win.
    A line may still exceed ``room``; the caller then grows the rows."""
    em = font_pt * PT_CM
    words = _title_words(channel)
    whole = (axis_title(channel), _line(words)[1] * em)
    if whole[1] <= room:
        return [whole]
    splits = [k for k in range(1, len(words))
              if words[k][0][0] not in NO_LINE_START and words[k - 1][0][-1] not in NO_LINE_END]
    if not splits:
        return [whole]
    width = lambda part: _line(part)[1] * em
    longer = lambda k: max(width(words[:k]), width(words[k:]))
    if channel.get("unit", "") not in ("", "1") and len(words) - 1 in splits and width(words[:-1]) <= room:
        best = len(words) - 1
    else:
        spaced = [k for k in splits if words[k][1] or has_wide(words[k][0][0]) != has_wide(words[k - 1][0][-1])]
        fitting = [k for k in spaced if longer(k) <= room] or [k for k in splits if longer(k) <= room] or splits
        best = min(fitting, key=lambda k: (longer(k), -k))
    return [(_line(part)[0], width(part)) for part in (words[:best], words[best:])]


def tick_width(label: str, font_pt: float) -> float:
    """Printed width (cm) of a tick number such as "-0.002"."""
    return glyphs_em(label) * font_pt * PT_CM


def axis_titles(titles: list[dict], tick_labels: list[list[str]], row_cm: float, font_pt: float) -> dict:
    """Lines of every row's value-axis title, the rows' height and the titles' common centre.

    Each title is centred on its row and at most ``room`` long: neighbouring titles keep
    TITLE_SPACING_CM between them even when both are that long. ``tick_labels`` are the numbers
    printed on each row's axis (empty when not known: the titles then keep the default centre)."""
    room = lambda height: height + ROW_GAP_CM - TITLE_SPACING_CM
    lines = [title_lines(t, room(row_cm), font_pt) for t in titles]
    longest = max(w for rows in lines for _, w in rows)
    if longest > room(row_cm):
        # Two lines do not fit: every row grows by the same amount, so the panels stay alike.
        row_cm = math.ceil((longest - ROW_GAP_CM + TITLE_SPACING_CM) * 20 - 1e-9) / 20
        if row_cm > MAX_ROW_CM:
            label = next(t["label"] for t, rows in zip(titles, lines) if max(w for _, w in rows) == longest)
            raise ValueError(f"纵轴标签 {label} 过长，折成两行也要超过 {MAX_ROW_CM} cm 高的坐标区，请缩短通道标签")
        lines = [title_lines(t, room(row_cm), font_pt) for t in titles]
    em = font_pt * PT_CM
    pitch = em * 1.2                         # the figure's \baselineskip (emit.preamble)
    half = (em + (max(map(len, lines)) - 1) * pitch) / 2
    widest = max((tick_width(label, font_pt) for row in tick_labels for label in row), default=0)
    clear = TICK_X_CM + TIKZ_INNER_SEP_EM * em + widest + TITLE_TICK_GAP_CM
    centre = min(-TITLE_X_CM, -clear - half)
    left = max(CHART_LEFT_CM, math.ceil((half - centre + TITLE_EDGE_CM) * 100 - 1e-9) / 100)
    return {"lines": [[tex for tex, _ in rows] for rows in lines], "row_cm": row_cm, "x_cm": centre,
            "pitch_cm": pitch, "left_cm": left}


def title_line_x(centre: float, count: int, index: int, pitch: float) -> float:
    """x (cm) of line ``index`` of a ``count``-line title: the first line is furthest from the axis."""
    return centre + (index - (count - 1) / 2) * pitch


def axis_groups(channels: list) -> list[list]:
    """Preserve channel order; an absent group always owns its own value axis."""
    groups = {}
    for i, channel in enumerate(channels):
        key = ("group", channel["axis_group"]) if "axis_group" in channel else ("single", i)
        groups.setdefault(key, []).append(channel)
    return list(groups.values())


def plot_channels(data: Data, cfg: dict) -> list[dict]:
    channels = []
    for c in cfg["channels"]:
        points, bands, slanted = drawn(data, c["column"], cfg["window"])
        channels.append({**c, "points": points, **({"bands": bands} if bands else {}), **({"slanted": {
            "edges": len(slanted), "window": edge_window(data, c["column"], cfg["window"], slanted[0])}} if slanted else {})})
    for group in axis_groups(channels):
        shared = axis(group[0], [p for c in group for p in c["points"]], cfg["window"])
        for channel in group:
            channel["axis"] = shared
    return channels


def legend(group: list, width: float, font_pt: float, *, force=False, row_cm=ROW_CM, margin=0.) -> tuple[list, float]:
    """Wrap whole colour keys above their shared axis, in printed cm; ``margin`` more is free left of it."""
    if len(group) == 1 and not force:
        return [], 0
    row_height = font_pt * 1.2 * PT_CM + LEGEND_GAP_CM
    x, row, items, used = 0., 0, [], 0.
    for channel in group:
        text = _text(channel["label"])
        entry = LEGEND_LINE_CM + LEGEND_GAP_CM + text_size(text, font_pt)[0]
        if entry > width:
            raise ValueError(f"同轴图例 {channel['label']} 过长，请缩短通道标签")
        if x and x + entry > width + margin:
            x, row = 0., row + 1
        items.append({"text": text, "color": channel["color"], "x": x, "row": row,
                      **({"line":channel["line"]} if "line" in channel else {})})
        used = max(used, x + entry)
        x += entry + LEGEND_GAP_CM * 2
    height = (row + 1) * row_height
    shift = min(0., width - used)         # only keys wider than the axis reach into the margin
    for item in items:
        item["at"] = [item.pop("x") + shift, row_cm + height - (item.pop("row") + .5) * row_height]
    return items, height


def spread(centres: list[float], widths: list[float], gap: float) -> list[float]:
    """Push crowding labels right so neighbours keep ``gap`` between them."""
    out, edge = [], -math.inf
    for c, w in zip(centres, widths):
        c = max(c, edge + gap + w / 2)
        out.append(c)
        edge = c + w / 2
    return out


def chart_profile(cfg: dict, profile: str | Profile, target="overview") -> str | Profile:
    if target not in ("overview", "standalone"):
        raise ValueError("波形预览目标只能是 overview 或 standalone")
    return "ieee-single" if target == "overview" and cfg.get("arrange") == "side" else profile


def chart_labels(cfg: dict, width: float, font_pt: float, names: list, row_cm=ROW_CM,
                 left_cm=CHART_LEFT_CM) -> list[dict]:
    """Label anchors in paper cm, before manual offsets; both renderers use these."""
    left, right = cfg["window"]
    xs = [(t - left) / (right - left) * width for t in cfg["boundaries"]]
    texts = [f"$t_{{{i}}}$" for i in range(len(xs))]
    centres = spread(xs, [text_size(t, font_pt)[0] for t in texts], LABEL_GAP_CM)
    labels = [{"key": f"t{i}", "at": [cx, row_cm + .02], "text": text}
              for i, (cx, text) in enumerate(zip(centres, texts))]
    if centres[-1] + text_size(texts[-1], font_pt)[0] / 2 > width + CHART_RIGHT_CM:
        # Dense commutations must not push labels off the paper. Group their
        # labels only; every time boundary and interval remains in the table.
        groups = []
        for i in range(len(xs)):
            first = i
            while True:
                text = texts[i] if first == i else f"{texts[first]}--{texts[i]}"
                half = text_size(text, font_pt)[0] / 2
                centre = min(width + CHART_RIGHT_CM - half,
                             max(-left_cm + half, (xs[first] + xs[i]) / 2))
                if not groups or groups[-1][1] + groups[-1][2] + LABEL_GAP_CM <= centre - half:
                    break
                first = groups.pop()[0]
            groups.append((first, centre, half, text))
        labels = [{"key": f"t{first}", "at": [centre, row_cm + .02], "text": text}
                  for first, centre, _, text in groups]
    if cfg.get("slice_style", "shade") == "shade":
        for i, k in enumerate(mode_tags(cfg, names)):
            span = xs[i + 1] - xs[i]
            if k is not None and span >= MIN_TAG_CM:
                labels.append({"key": f"mode{i}", "at": [(xs[i] + xs[i+1])/2, row_cm + .3],
                               "text": f"Mode {k}" if span >= FULL_TAG_CM else str(k)})
    return labels


def mark_room(cfg: dict, font_pt: float) -> float:
    """Height (cm) a chart keeps under its axis title for the mark of unaccepted data; 0 without one."""
    return MARK_LINES * font_pt * PT_CM if unaccepted(cfg) else 0


def mark_tex(cfg: dict, width: float, bottom: float, *, mono=False) -> list[str]:
    """The mark of unaccepted data, right-aligned with the plot on the chart's last line (``bottom`` cm down)."""
    text = unaccepted(cfg)
    if not text:
        return []
    return [insets.CJK_FONTS, rf"\node[anchor=south east,inner sep=0pt,text={'black' if mono else MARK_INK}] "
                              rf"at ({width:g},-{bottom - .04:g}) {{{text}}};"]


def paper(cfg: dict, profile: str | Profile, target="overview", names=None, *, width_cm=None,
          channels=None, card_row_cm=None) -> dict:
    """Printed geometry and defaults. Screen zoom never changes these values.

    ``channels`` are the plotted channels (plot_channels): their tick numbers decide how far left
    the value-axis titles sit. Without them the titles keep the default centre.  ``card_row_cm``
    puts the chart on a card of a page that lays out several: it is the height of each axis (a
    chart's own plot style wins), colour keys may start left of the axis, and the ends of a window
    with no boundary inside are not marked."""
    prof = get_profile(chart_profile(cfg, profile, target))
    style = insets.style_of(cfg)
    groups = axis_groups(cfg["channels"])
    ticks = {c["column"]: c["axis"]["labels"] for c in channels or []}
    titles = axis_titles([group[0] if len(group) == 1 else {**group[0], "label": "Amplitude"} for group in groups],
                         [ticks.get(group[0]["column"], []) for group in groups],
                         style.get("row_cm", ROW_CM if card_row_cm is None else card_row_cm), prof.font_pt)
    row_cm, left = titles["row_cm"], titles["left_cm"]
    # A wider left margin narrows the plot: the figure keeps its column (or given) width.
    width = (prof.width_cm - 1.6 if width_cm is None else width_cm - CHART_LEFT_CM - CHART_RIGHT_CM) - (left - CHART_LEFT_CM)
    if width <= 0:
        raise ValueError("波形子图宽度不足以容纳坐标轴，请减少列数或增大纸面宽度")
    rows, offset = [], 0.
    placed_legends = {i["channel"] for i in cfg.get("insets", []) if i["kind"] == "legend"}
    for group, lines in zip(groups, titles["lines"]):
        margin = 0 if card_row_cm is None else left - LEGEND_GAP_CM
        keys, legend_height = ([], 0) if any(c["column"] in placed_legends for c in group) else legend(
            group, width, prof.font_pt, row_cm=row_cm, margin=margin)
        if rows:
            offset += row_cm + ROW_GAP_CM + legend_height
        title = group[0] if len(group) == 1 else {**group[0], "label": "Amplitude"}
        rows.append({"columns": [c["column"] for c in group], "offset_cm": offset,
                     "legend": keys, "legend_cm": legend_height, "title": axis_title(title),
                     "title_lines": lines})
    marked = card_row_cm is None and cfg.get("time_marks", True) or len(cfg["boundaries"]) > 2 or any(cfg["intervals"])
    top = (CHART_TOP_CM if marked else CARD_TOP_CM) + rows[0]["legend_cm"]
    below = CHART_BOTTOM_CM + mark_room(cfg, prof.font_pt)
    height = offset + row_cm
    labels = chart_labels(cfg, width, prof.font_pt, names or [], row_cm, left) if marked else []
    for label in labels:
        label["at"][1] += rows[0]["legend_cm"]
    # the plot area of a reference picture (style_presets.waveform): a tinted ground in a closed frame
    box = {} if style else cfg.get("plot_box") or {}
    background = insets.tint(style) if style else box.get("ground", "#ffffff")
    grid = insets.grid_settings(cfg)
    if box:
        grid = {**grid, "horizontal": "solid", "vertical": "solid", "color": box["grid"], "line_pt": .3}
    return {"profile": prof.name, "width_cm": width, "row_cm": row_cm, "gap_cm": ROW_GAP_CM,
            "plot_style": style, "background": background, "grid": grid, "closed": bool(box),
            "left_cm": left, "right_cm": CHART_RIGHT_CM,
            "title_x_cm": titles["x_cm"], "title_pitch_cm": titles["pitch_cm"],
            "top_cm": top, "bottom_cm": below, "mark": unaccepted(cfg), "rows": rows,
            "total_width_cm": width + left + CHART_RIGHT_CM,
            "total_height_cm": height + top + below,
            "font_pt": prof.font_pt, "line_pt": prof.line_pt, "pt_cm": PT_CM,
            "arrow_head_cm": LINE_HEAD, "arrow_weight": NOTE_WEIGHT, "radius_cm": DOT_CM,
            "note_limits": NOTE_LIMITS, "nudge_cm": NUDGE_CM, "max_offset_cm": MAX_OFFSET_CM,
            "labels": labels, "legend_line_cm": LEGEND_LINE_CM, "legend_gap_cm": LEGEND_GAP_CM,
            "dimension_cap_cm": DIMENSION_CAP_CM, "dimension_tail_cm": DIMENSION_TAIL_CM,
            "dimension_label_offset": list(DIMENSION_LABEL_OFFSET),
            "dot_label_offset": list(DOT_LABEL_OFFSET),
            "inks": {k: "#%02x%02x%02x" % ink_rgb(k) for k in INKS}}


def _note_text(text: str) -> str:
    # Notes are the author's own TeX when they use $...$; plain words are escaped.
    return text if "$" in text else _text(text)


def note_anchor(dx: float, dy: float) -> str:
    """Label side of an arrow's tail: away from where the arrow points."""
    if abs(dx) >= abs(dy):
        return "east" if dx > 0 else "west"
    return "north" if dy > 0 else "south"


def _notes_tex(notes: list, x, y, prof) -> list[str]:
    out = []
    for note in notes:
        col = ink_tikz(note.get("color", "black"))
        dx, dy = note.get("offset", [0, 0])
        text = note.get("text", "").strip()
        if note["kind"] in ("arrow", "dimension"):
            (ta, va), (tb, vb) = note["from"], note["to"]
            a, b = (x(ta), y(va)), (x(tb), y(vb))
            weight = note.get("line_pt", prof.line_pt * NOTE_WEIGHT) / prof.line_pt
            at, anchor = a, note_anchor(b[0] - a[0], b[1] - a[1])
            head = "end"
            if note["kind"] == "dimension":
                at, anchor = ((a[0] + b[0]) / 2, a[1]), "south"
                head = "both"
                if "offset" not in note:
                    dx, dy = DIMENSION_LABEL_OFFSET
                for px, py in (a, b):
                    out.append(rf"\draw[draw={col},line width={weight*prof.line_pt:g}pt] "
                               rf"({px:.5f},{py-DIMENSION_CAP_CM:.5f}) -- ({px:.5f},{py+DIMENSION_CAP_CM:.5f});")
            paths = [(a, b, head)]
            if note["kind"] == "dimension" and abs(b[0] - a[0]) < DIMENSION_TAIL_CM:
                low, high = sorted((a, b))
                paths = [((low[0]-DIMENSION_TAIL_CM, low[1]), low, "end"),
                         ((high[0]+DIMENSION_TAIL_CM, high[1]), high, "end"), (low, high, "none")]
            for start, end, head in paths:
                arrow = Callout(start, end, style="line", head=head, color=note.get("color", "black"))
                out.append(_callout(arrow, Scale(1, 1), prof, False, weight=weight).rstrip())
        else:
            at = (x(note["at"][0]), y(note["at"][1]))
            anchor = "center"
            if note["kind"] == "dot":
                line = note.get("line_pt", prof.line_pt)
                radius = note.get("radius_cm", DOT_CM)
                out.append(rf"\draw[draw={col},line width={line:g}pt,fill=white] "
                           rf"({at[0]:.5f},{at[1]:.5f}) circle[radius={radius:g}];")
                anchor = "south west"
                if "offset" not in note:
                    dx, dy = DOT_LABEL_OFFSET
        if text:
            font = note.get("font_pt", prof.font_pt)
            out.append(rf"\node[anchor={anchor},inner sep=1pt,text={col},font=\fontsize{{{font:g}}}{{{font*1.2:g}}}\selectfont] at "
                       rf"({at[0] + dx:.5f},{at[1] + dy:.5f}) {{{_note_text(text)}}};")
    return out


def wave_tex(data: Data, cfg: dict, profile: str | Profile, names: list | None = None, *, width_cm=None, base_dir=None, mono=False,
             card_row_cm=None) -> str:
    """``names`` is the table's mode order; with slice_style "shade" each
    interval gets a band and its "Mode k" tag, k as in the mode files."""
    prof = get_profile(profile)
    plotted = plot_channels(data, cfg)
    sizes = paper(cfg, profile, "standalone", names, width_cm=width_cm, channels=plotted, card_row_cm=card_row_cm)
    width, height = sizes["width_cm"], sizes["row_cm"]
    left, right = cfg["window"]
    factor = UNITS[cfg["display_unit"]]
    origin = left if cfg.get("relative_time", False) else 0
    time_unit = r"$\mu$s" if cfg["display_unit"] == "us" else cfg["display_unit"]
    groups = axis_groups(plotted)
    objects = insets.objects(data, cfg, sizes, [c for group in groups for c in group])
    rows = len(groups)
    bottom = sizes["rows"][-1]["offset_cm"]
    out = [r"\begin{tikzpicture}[x=1cm,y=1cm]" + "\n"]
    if sizes["plot_style"].get("font") == "system":
        out.append(insets.SYSTEM_FONTS)
    elif any(has_wide(str(c.get(k, ""))) for c in cfg["channels"]+cfg.get("notes", [])+cfg.get("insets", [])
             for k in ("text", "label", "unit")):
        out.append(insets.CJK_FONTS)
    # Fix the chart width so individual figures and a composed sheet agree.
    out.append(rf"\path[use as bounding box] (-{sizes['left_cm']:g},-{bottom+sizes['bottom_cm']:g}) rectangle ({width+CHART_RIGHT_CM:g},{height+sizes['top_cm']:g});")
    x = lambda t: (t - left) / (right - left) * width
    shade = cfg.get("slice_style", "shade") == "shade"
    # a card leaves the ends of an undivided window unmarked (paper)
    marks = cfg["boundaries"] if sizes["labels"] or card_row_cm is None and cfg.get("time_marks", True) else []
    offsets = cfg.get("label_offsets", {})
    notes = [n for n in cfg.get("notes", [])
             if all(left <= p[0] <= right for p in (n.get("at"), n.get("from"), n.get("to")) if p)]
    times = nice_ticks((left - origin) / factor, (right - origin) / factor, 5)
    for row, group in enumerate(groups):
        row_paper = sizes["rows"][row]
        ax = group[0]["axis"]
        lo, hi = ax["range"]
        y = lambda v, lo=lo, hi=hi: (v - lo) / (hi - lo) * height
        out.append(rf"\begin{{scope}}[yshift=-{row_paper['offset_cm']:g}cm]")
        if sizes["plot_style"]:
            bg = ink_tikz(insets.tint(sizes["plot_style"], mono))
            out.append(rf"\fill[fill={bg}] (0,0) rectangle ({width:g},{height:g});")
        elif sizes["closed"]:
            out.append(rf"\fill[fill={ink_tikz(sizes['background'])}] (0,0) rectangle ({width:g},{height:g});")
        for key in row_paper["legend"]:
            px, py = key["at"]
            colour = ink_tikz(key["color"])
            line = "," + insets.LINE_STYLES[key["line"]] if "line" in key else ""
            out.append(rf"\draw[draw={colour}{line},line width={prof.line_pt:g}pt] ({px:g},{py:g}) -- ({px+LEGEND_LINE_CM:g},{py:g});")
            out.append(rf"\node[anchor=west,inner sep=1pt] at ({px+LEGEND_LINE_CM+LEGEND_GAP_CM:g},{py:g}) {{{key['text']}}};")
        if shade:
            # Every other interval, so neighbours stay apart in grey print.
            for i in range(0, len(marks) - 1, 2):
                if sizes["plot_style"] and cfg["intervals"][i] is None:
                    continue
                shade_fill = "black,opacity=.07" if sizes["plot_style"] or sizes["closed"] else "black!7"
                out.append(rf"\fill[{shade_fill}] ({x(marks[i]):.7f},0) rectangle ({x(marks[i+1]):.7f},{height:g});")
        out += insets.tex_grid(sizes["grid"], width, height, (x(t*factor+origin) for t in times),
                               (y(v) for v in ax["ticks"]))
        for v, label in zip(ax["ticks"], ax["labels"]):
            out.append(rf"\node[anchor=east] at (-.1,{y(v):.6f}) {{{label}}};")
        lines = row_paper["title_lines"]
        for k, line in enumerate(lines):
            tx = title_line_x(sizes["title_x_cm"], len(lines), k, sizes["title_pitch_cm"])
            out.append(rf"\node[rotate=90] at ({tx:g},{height/2:g}) {{{line}}};")
        out.append(r"\begin{scope}" + rf"\clip (0,0) rectangle ({width:g},{height:g});")
        # A narrow period between sparse samples can exceed TeX's coordinate
        # limit even inside a clip. Trim the two outside neighbours first.
        for channel in group:
            points = channel["points"]
            out.append(rf"\definecolor{{trace}}{{HTML}}{{{channel['color'][1:]}}}")
            for index, neighbour, edge in ((0, 1, left), (-1, -2, right)):
                t, value = points[index]
                if t < left or t > right:
                    other_t, other_value = points[neighbour]
                    points[index] = [edge, value + (other_value - value) * (edge - t) / (other_t - t)]
            for band in channel.get("bands", ()):
                outline = " -- ".join(f"({x(t):.7f},{y(v):.7f})" for t, v in band)
                out.append(rf"\fill[trace] {outline} -- cycle;")
            coords = " -- ".join(f"({x(t):.7f},{y(v):.7f})" for t, v in points)
            line = ","+insets.LINE_STYLES[channel["line"]] if "line" in channel else ""
            out.append(rf"\draw[trace{line},line width={prof.line_pt:g}pt,line join=round] {coords};")
        out.append(r"\end{scope}")
        for t in marks:
            out.append(rf"\draw[gray,dashed,line width=.3pt] ({x(t):.7f},0) -- ({x(t):.7f},{height:g});")
        if row == 0:
            for label in sizes["labels"]:
                cx, cy = label["at"]
                dx, dy = offsets.get(label["key"], [0, 0])
                out.append(rf"\node[anchor=south,inner sep=1pt] at ({cx + dx:.7f},{cy + dy:g}) {{{label['text']}}};")
        rest = f" -- ({width:g},{height:g}) -- cycle" if sizes["closed"] else ""
        out.append(rf"\draw[line width=.35pt] (0,{height:g}) -- (0,0) -- ({width:g},0){rest};")
        # One shared time axis: tick marks on every row, numbers on the bottom one.
        for t in times:
            tx = x(t * factor + origin)
            out.append(rf"\draw[line width=.35pt] ({tx:.7f},0) -- ({tx:.7f},.06);")
            if row == rows - 1:
                out.append(rf"\node[anchor=north] at ({tx:.7f},-.04) {{{tick_label(t, times)}}};")
        out += _notes_tex([n for n in notes if n["channel"] in row_paper["columns"]], x, y, prof)
        out += insets.tex_row(objects, cfg, row_paper, sizes, ax, base_dir, mono)
        out.append(r"\end{scope}")
    title = r"Time $t-t_0$" if cfg.get("relative_time", False) and marks else "Time"
    out.append(rf"\node[anchor=north] at ({width/2:g},-{bottom+.42:g}) {{{title} [{time_unit}]}};")
    out += mark_tex(cfg, width, bottom + sizes["bottom_cm"], mono=mono)
    out.append(r"\end{tikzpicture}")
    return "\n".join(out)


def export_waveforms(lay: Layout, store: WaveStore, out_dir: Path, stem: str,
                     profile="ieee-single", formats=("pdf", "svg", "png"),
                     include_modes=True, *, xy_only=False, spectrum_only=False) -> dict:
    if not isinstance(formats, (list, tuple)) or not formats or any(f not in ("pdf", "svg", "png", "tex") for f in formats):
        raise ValueError("请选择 PDF、SVG、PNG 或 TeX 导出格式")
    if not re.fullmatch(r"[\w-]+", stem):
        raise ValueError("文件名只能包含文字、数字、下划线与连字符")
    prof = get_profile(profile)
    cfg = lay.extra.get("waveform", {})
    data = store.read(cfg)
    if xy_only and spectrum_only:
        raise ValueError('“仅导出 XY 图”和“仅导出谐波柱状图”只能选一个。')
    if xy_only:
        if 'xy' not in cfg:
            raise ValueError('请先选择并应用 XY 图的横轴和纵轴通道。')
        include_modes = False
    if spectrum_only:
        if 'spectrum' not in cfg:
            raise ValueError('这份波形设置没有谐波柱状图；谐波图用 MCP export_harmonic_figure 从原始记录生成。')
        include_modes = False
    alone = xy_only or spectrum_only
    # The circuit is drawn only beside the modes: a waveform chart alone does not depend on how the
    # circuit fits this column width (a cramped single-column drawing must not block it).
    if include_modes and not check(lay, prof).ok:
        raise ValueError("电路校验未通过，不能导出波形与模态图")
    validate_settings(lay, cfg, data, bound=include_modes)
    from .auto_modes import source_status
    provenance = source_status(lay, profile, store.path.parent)
    if provenance["waveform_stale"]:
        raise ValueError(provenance["waveform_note"])
    if include_modes and any(lay.modes[i].get("name") in cfg["intervals"] for i in provenance["stale_modes"]):
        raise ValueError("绑定的仿真模态已过期，请重新识别并核对区间绑定。")
    names = [m.get("name") for m in lay.modes]
    from .style_presets import wave_settings
    cfg, preset = wave_settings(lay.to_dict(), cfg, profile)
    chart = wave_tex(data, cfg, profile, names, base_dir=store.path.parent) if not alone else ''
    docs = {f"{stem}_waveforms": preamble(prof) + chart + "\n\\end{document}\n"} if not alone else {}
    if 'xy' in cfg and not spectrum_only:
        from .waveform_xy import tex as xy_tex
        docs[f"{stem}_xy"] = preamble(prof) + xy_tex(data, cfg, profile, names, preset=preset) + "\n\\end{document}\n"
    if 'spectrum' in cfg and not xy_only:
        # the harmonic bar chart: its own components CSV, redrawn as stored (waveform_spectrum)
        from .waveform_spectrum import tex as spectrum_tex
        docs[f"{stem}_spectrum"] = (preamble(prof) + spectrum_tex(cfg, profile, store.path.parent, preset=preset)
                                    + "\n\\end{document}\n")
    if include_modes:
        arrange = cfg.get("arrange", "stack")
        if arrange == "side" and prof.name != "ieee-double":
            raise ValueError("并排排版（arrange: side）需要双栏 ieee-double；单栏请用 stack 或 grid")
        selected = list(dict.fromkeys(cfg["intervals"]))
        bodies = {}
        results = _mode_results(lay, profile, selected, store.path.parent)
        for result in results:
            name = result.mode.name
            docs[f"{stem}_mode{names.index(name) + 1}"] = result.tex
            bodies[name] = _body(result.tex)
        if arrange == "stack":
            docs[f"{stem}_waveform_modes"] = _stack(prof, chart, cfg, names, bodies, [r.tex for r in results])
        else:
            docs[f"{stem}_waveform_modes"] = _sliced(lay, data, cfg, prof, chart, names, selected, store.path.parent)
    made = []
    # Publish only after every figure compiles; no temporary PDF/TeX leaks.
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        for name, tex in docs.items():
            made.extend(build(tex, stage, name, tuple(dict.fromkeys(formats))).values())
        out_dir.mkdir(parents=True, exist_ok=True)
        for source in made:
            shutil.copyfile(source, out_dir / source.name)
    return {"files": [str(out_dir / p.name) for p in made], "out_dir": str(out_dir),
            "note": "时间与模态的对应由使用者指定；校验不承诺工况正确。"}


def _body(tex: str) -> str:
    body = tex.split(r"\begin{document}", 1)[1].rsplit(r"\end{document}", 1)[0]
    return body.replace(r"\begin{circuitikz}", r"\CDmodepicture{\begin{circuitikz}", 1).replace(
        r"\end{circuitikz}", r"\end{circuitikz}}", 1)


def _mode_preamble(prof, sources=()):
    # Ship each vector picture before building the table, so dense sets do not
    # retain every TikZ node in TeX's main memory until the whole page ships.
    head = preamble(prof)
    for dependency in (r"\usetikzlibrary{arrows.meta}", r"\usepackage{CJKutf8}"):
        if any(dependency in source for source in sources):
            head = head.replace(r"\begin{document}", dependency + "\n" + r"\begin{document}")
    return head + r"""\ifdefined\pdfxform%
\newcommand{\CDmodepicture}[1]{\leavevmode\begingroup\setbox0=\hbox{#1}\immediate\pdfxform0\pdfrefxform\pdflastxform\endgroup}%
\else%
\newcommand{\CDmodepicture}[1]{#1}%
\fi%
"""


def _mode_results(lay: Layout, profile: str, selected: list, base_dir=None):
    results = render_modes(lay, profile, modes=[m for m in modes_of(lay) if m.name in selected],
                           sheet=False, base_dir=base_dir)
    return [next(r for r in results if r.mode.name == name) for name in selected]


def _stack(prof, chart: str, cfg: dict, names: list, bodies: dict, sources=()) -> str:
    rows = [chart]
    for i, name in enumerate(cfg["intervals"]):
        # Numeric references avoid importing an obsolete template's time
        # caption into a newly chosen period. Mode names remain in JSON/UI.
        cap = rf"$[t_{{{i}}},t_{{{i+1}}})$ — Mode {names.index(name)+1}"
        rows.append(bodies[name] + r"\\[2pt] " + cap)
    combined = _mode_preamble(prof, sources) + r"\begin{tabular}{@{}c@{}}" + "\n"
    combined += "\\\\[10pt]\n".join(rows) + "\n\\end{tabular}\n\\end{document}\n"
    return combined


def _sliced(lay: Layout, data: Data, cfg: dict, prof, chart: str, names: list,
            selected: list, base_dir=None) -> str:
    """One diagram per distinct mode, captioned with every interval it covers,
    so the "Mode k" tags on the chart point at exactly one picture.

    The diagrams are drawn at single-column width (not scaled down), so the
    8 pt type matches the chart when two share a double-column line."""
    cell_prof = get_profile("ieee-single")
    try:
        results = _mode_results(lay, cell_prof.name, selected, base_dir)
    except LayoutRejected as exc:
        raise ValueError("电路在单栏宽度下校验不通过，不能按模态并排；请改用 stack 排版") from exc
    cells = []
    for result in results:
        name = result.mode.name
        spans = ", ".join(rf"$[t_{{{i}}},t_{{{i+1}}})$"
                          for i, n in enumerate(cfg["intervals"]) if n == name)
        cap = f"Mode {names.index(name) + 1}: {spans}"
        cells.append(rf"\begin{{minipage}}[b]{{{cell_prof.width_cm:g}cm}}\centering "
                     + _body(result.tex) + r"\\[2pt] " + cap + r"\end{minipage}")
    head = _mode_preamble(prof, [r.tex for r in results])
    if cfg.get("arrange") == "side":
        # Chart and mode column are each one IEEE column wide; the rest of
        # the double column is the gutter between them.
        gap = prof.width_cm - 2 * cell_prof.width_cm
        left = wave_tex(data, cfg, cell_prof.name, names, base_dir=base_dir)
        right = f"\\\\[{MODE_GAP_PT}pt]\n".join(cells)
        body = (rf"\begin{{tabular}}{{@{{}}c@{{\hspace{{{gap:.3f}cm}}}}c@{{}}}}" + "\n"
                + rf"\begin{{minipage}}[c]{{{cell_prof.width_cm:g}cm}}\centering {left}\end{{minipage}} &"
                + "\n" + rf"\begin{{minipage}}[c]{{{cell_prof.width_cm:g}cm}}\centering {right}\end{{minipage}}"
                + "\n\\end{tabular}")
    else:
        cols = max(1, int(prof.width_cm // cell_prof.width_cm))
        gap = (prof.width_cm - cols * cell_prof.width_cm) / max(1, cols - 1)
        rows = [" & ".join(cells[i:i + cols]) for i in range(0, len(cells), cols)]
        spec = "@{}" + rf"c@{{\hspace{{{gap:.3f}cm}}}}" * (cols - 1) + "c@{}"
        grid = (rf"\begin{{tabular}}{{{spec}}}" + "\n"
                + f"\\\\[{MODE_GAP_PT}pt]\n".join(rows) + "\n\\end{tabular}")
        body = r"\begin{tabular}{@{}c@{}}" + "\n" + chart + r"\\[10pt]" + "\n" + grid + "\n\\end{tabular}"
    return head + body + "\n\\end{document}\n"
