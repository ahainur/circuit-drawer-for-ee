"""A formal waveform figure from a simulation record: an editor project that reopens anywhere.

measure_waveform's annotated SVG is a readout, for diagnosis.  A waveform figure that is handed in
goes through the editor's own exporter instead: the chosen channels of one window are taken from
the original record (streamed, so a record larger than the editor's 64 MiB import limit works),
written as a CSV in the project's ``waveforms-data`` folder (relative path), the editor's
``waveform`` settings are written into a copy of the circuit that produced the record, and
``waveforms.export_waveforms`` makes the PDF, SVG and PNG.  Copied to another folder, the project
opens in the editor, takes new labels and exports again.

The receipt next to the project names the original record and its SHA-256, the circuit revision,
the case, the actual window, each channel's column and sign, and whether samples were left out
(only when the window holds more than the editor can import: then every bucket keeps its first,
last, lowest and highest sample of every channel and both samples around every change of a
state channel such as a protection latch).  Readings are never taken from the figure's data:
measure on the original record.

A quick screening's record (quick_screen.py) may be drawn too, but its rows are not acceptance
evidence and the figure must not pass for one: the figure stays in the screening's own folder,
prints 快速筛查，未验收 (from the project's ``waveform.run_source``, so exporting it again or
composing it into another figure keeps the mark), its data file is named so that every tool that
takes evidence refuses it after the folder is copied, and the receipt says the same.
"""
from __future__ import annotations

from copy import deepcopy
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
import shutil
from typing import Literal

try:
    from typing_extensions import TypedDict
except ImportError:  # pydantic needs typing_extensions' TypedDict before Python 3.12
    from typing import TypedDict

FORMAT = "circuit-drawer.waveform-figure/1"
FOLDER = "waveform-figures"
DATA_FOLDER = "waveforms-data"
MAX_CHANNELS = 6
# The editor imports at most 1,000,000 rows and 64 MiB; stay well inside both.
ROW_LIMIT = 900_000
BYTE_LIMIT = 56 * 1024 * 1024
ENVELOPE_ROWS = 400_000       # rows kept when a window holds more than the limits
STATE_LEVELS = 3              # a channel with at most this many distinct values is a state (latch, gate, flag)
NOTE = ("正式波形图：数据取自原始仿真记录，工程可在编辑器里重开、改标签、再导出。读数和判定仍用原始记录"
        "（measure_waveform），不要从这张图的数据里读数。")
SCREEN_NOTE = ("快速筛查的波形图：图上印“快速筛查，未验收”，在编辑器里改标签再导出也会保留。它没有整批验收所需的步长减半复核，"
               "只用来看波形，不能当验收证据，也不能列进结果页。定稿要用整张表跑过的记录（run_design_cases 不带 screen）重新出这张图。")
SCREEN_BOUND = "数据来自快速筛查的记录：短窗用细步长接在原步长记录上，没有步长减半复核"

BAND_NOTE = ("这些通道在图上有填满的带：这个时间窗下一格里来回超过两次，线分不清，改画各时间格的实际采样最小值至最大值，"
             "图注照这样写。是开关纹波、门极脉冲还是故障后的反复重启，要另有依据才写。spans_s 是各段带的起止；from_s、to_s "
             "只是它们的外包范围，中间没有填带的地方仍是线。要看清单个周期，或读门极、保护锁存的动作时刻，把 window "
             "缩到那一段再导出一张。")
EDGE_NOTE = ("这些通道的跳变太密，图上的点不够每次都画出前后两个采样，edges 次跳变在图上是斜线。要读动作时刻，"
             "把 window 缩到 window_s 那样宽再导出一张（该窗内每次跳变都画出前后两点），或用 measure_waveform 读原始记录。")
SPANS = 12                    # of a channel's bands listed in the answer; the receipt has all of them


class PublishError(ValueError):
    pass


class _ChannelSignal(TypedDict):
    signal: str


class WaveformChannel(_ChannelSignal, total=False):
    label: str
    unit: str
    axis_group: str
    color: str
    line: str


class _OverviewSource(TypedDict):
    source: str
    caption: str


class OverviewWaveform(_OverviewSource, total=False):
    """A waveform card of the overview page: the project of an exported waveform figure and its heading."""
    channels: list[str]
    window: list[float]


class PaperWaveform(OverviewWaveform, total=False):
    """A waveform figure of a paper draft; short is its heading on the overview page, text one sentence about it, ref the name the
    prose cites it by (``surge``: \\ref{fig:surge}), which stays with the figure when the order changes.  in_overview: it
    is printed on the overview page and gets no figure of its own."""
    ref: str
    in_overview: bool
    short: str
    text: str


class PaperFigure(_OverviewSource, total=False):
    """A figure of draw_in_style in a paper draft: its receipt (source), its caption and the place it takes; or the scene
    figure of draw_scene_figure, which is Fig. 1 and takes neither stands_for nor section."""
    stands_for: Literal["circuit", "control", "overview"]
    section: Literal["circuit", "simulation"]
    text: str
    columns: Literal[1, 2]


class PaperNumber(TypedDict):
    """A number the author states for a paper draft: how it is printed, and where it comes from."""
    text: str
    source: str


def _sha(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def _negate(text: str) -> str:
    """The recorded number with its sign reversed, every digit kept."""
    text = text.strip()
    if text.startswith("-"):
        return text[1:]
    return "-" + text.lstrip("+")


def _inline_control(table: dict, folders: list[Path]) -> Path | None:
    """A controller referenced by file goes into the project, so the project needs no other file.

    Answers the file it was read from, None when nothing had to be read."""
    loop = table.get("closed_loop")
    if not isinstance(loop, dict) or not isinstance(loop.get("control"), str):
        return None
    name = loop["control"]
    for folder in folders:
        path = Path(name) if Path(name).is_absolute() else folder / name
        if path.is_file():
            loop["control"] = json.loads(path.read_text(encoding="utf-8"))
            return path
    raise PublishError(f"电路的 closed_loop.control 引用的控制表 {name} 找不到，波形工程无法带上控制器")


def circuit_of(source: Path, root: Path) -> dict:
    """The circuit that produced a record: {table, base_dir, profile, origin, case}.

    simulate_candidate leaves recheck-context.json next to its CSV; a run_design_cases case leaves
    circuit.json next to waveforms.csv (its half-step rerun sits in half_step/ below it)."""
    from . import half_step_local
    try:
        ctx = half_step_local._context(source)
        base = Path(ctx["base_dir"]) if ctx.get("base_dir") else source.parent
        return {"table": deepcopy(ctx["table"]), "base_dir": base, "profile": ctx.get("profile"),
                "origin": "simulate_candidate", "case": None}
    except half_step_local.RecheckError:
        pass
    for folder, rerun in ((source.parent, False), (source.parent.parent, True)):
        circuit = folder / "circuit.json"
        if source.name == "waveforms.csv" and circuit.is_file() and (not rerun or source.parent.name == "half_step"):
            case = {"id": folder.name}
            try:
                report = json.loads((folder.parent / "report.json").read_text(encoding="utf-8"))
                row = next(r for r in report.get("cases", []) if r.get("id") == folder.name)
                case["values"] = row.get("values")
            except (OSError, ValueError, StopIteration, AttributeError):
                pass
            if rerun:
                case["half_step"] = True
            return {"table": json.loads(circuit.read_text(encoding="utf-8")), "base_dir": None, "profile": None,
                    "origin": "run_design_cases", "case": case}
    from .evidence import origin
    table, _ = origin(source)
    if table is not None:
        return {"table": deepcopy(table), "base_dir": None, "profile": None, "origin": "compare_models", "case": None}
    raise PublishError("这份 CSV 旁边没有本工具留下的电路（不是 simulate_candidate、run_design_cases 或 compare_models "
                       "生成的记录），正式波形图需要它的电路才能成为可重开的工程")


def _columns(header: list[str], channels: list) -> list[dict]:
    from .spec_run import SpecRunError, Wave
    from .waveforms import COLORS, column_defaults
    if not isinstance(channels, list) or not 1 <= len(channels) <= MAX_CHANNELS:
        raise PublishError(f"channels 写 1～{MAX_CHANNELS} 路：[{{signal, label, unit?, axis_group?, color?}}]")
    if not header or header[0] != "time_s":
        raise PublishError("CSV 第一列须为 time_s（秒）")
    out, seen = [], set()
    for i, channel in enumerate(channels):
        if isinstance(channel, str):
            channel = {"signal": channel}
        if not isinstance(channel, dict) or not isinstance(channel.get("signal"), str) or not channel["signal"].strip():
            raise PublishError(f"channels[{i}] 需要 signal：记录里的列名或探针名，前面加 - 表示反向（如 \"-is\"）")
        unknown = set(channel) - {"signal", "label", "unit", "axis_group", "color", "line"}
        if unknown:
            raise PublishError(f"channels[{i}] 不支持字段 {', '.join(sorted(unknown))}")
        signal = channel["signal"].strip()
        if signal.lstrip("-").startswith("period_avg:"):
            raise PublishError("正式波形图画记录的原始采样，signal 不加 period_avg: 前缀")
        try:
            column = Wave.resolve(header[1:], signal)
        except SpecRunError as exc:
            raise PublishError(f"channels[{i}]：{exc}；记录里的列有 {'、'.join(header[1:])}") from None
        sign = -1 if signal.startswith("-") else 1
        name = ("minus_" if sign < 0 else "") + column
        if name in seen:
            raise PublishError(f"channels 里 {signal} 重复")
        seen.add(name)
        default = column_defaults(column)
        label = channel.get("label", default["label"])
        if isinstance(label, str) and "$" in label:
            simple = re.fullmatch(r"\$\s*([A-Za-z]+)_\{?\\?(?:mathrm\{)?([A-Za-z0-9]+)\}?\}?\s*\$", label.strip())
            if not simple:
                raise PublishError(f"channels[{i}].label 写纯文字（如 输入电流、u_s），不写 $…$ 公式："
                                   "u_s、i_L 这样的“字母_下标”自动排成下标")
            label = f"{simple.group(1)}_{simple.group(2)}"
        item = {"signal": signal, "column_in_record": column, "column": name, "sign": sign,
                "label": label,
                "unit": channel.get("unit", default["unit"]),
                "color": channel.get("color", COLORS[i % len(COLORS)])}
        for key in ("axis_group", "line"):
            if key in channel:
                item[key] = channel[key]
        out.append(item)
    return out


def _window_rows(source: Path, header: list[str], picked: list[dict], window) -> dict:
    """The rows of [t0, t1], streamed; every sample when they fit the editor, an envelope otherwise."""
    from .waveforms import MAX_BYTES, MAX_ROWS
    t0, t1 = window
    tol = 1e-12 * max(1.0, abs(t0), abs(t1))
    index = [header.index(c["column_in_record"]) for c in picked]
    signs = [c["sign"] for c in picked]

    def rows(check_bounds=False):
        with source.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream)
            next(reader)
            start = previous_t = last_t = None
            for line, row in enumerate(reader, 2):
                if len(row) != len(header):
                    raise PublishError(f"记录第 {line} 行的列数与表头不符")
                t = float(row[0])
                if check_bounds:
                    if start is None:
                        start = t
                    elif previous_t is None and t0 < start - max(tol, t - start) and t >= t0:
                        raise PublishError(f"请求的起点早于记录起点 {start:g} s，请缩短时间窗")
                    previous_t, last_t = last_t, t
                if t < t0 - tol:
                    continue
                if t > t1 + tol:
                    return
                values = [row[j] if s > 0 else _negate(row[j]) for j, s in zip(index, signs)]
                numbers = [float(v) for v in values]
                if not math.isfinite(t) or not all(math.isfinite(v) for v in numbers):
                    raise PublishError(f"记录第 {line} 行含非有限数值")
                yield row[0], t, values, numbers
            if check_bounds and previous_t is not None and t0 <= last_t and t1 > last_t + max(tol, last_t - previous_t):
                raise PublishError(f"请求的终点晚于记录终点 {last_t:g} s，请缩短时间窗")

    count = width = 0
    first_kept = last_kept = 0.0
    levels = [set() for _ in picked]
    for stamp, t, values, numbers in rows(check_bounds=True):
        first_kept, last_kept = (t if count == 0 else first_kept), t
        count += 1
        width += len(stamp) + sum(len(v) + 1 for v in values) + 1
        for seen, v in zip(levels, numbers):
            if len(seen) <= STATE_LEVELS:
                seen.add(v)
    if count < 2:
        raise PublishError(f"时间窗 {t0:g}～{t1:g} s 里记录不到两个采样点：先看记录的时间范围")
    states = [i for i, seen in enumerate(levels) if len(seen) <= STATE_LEVELS]
    if count <= ROW_LIMIT and width <= BYTE_LIMIT:
        kept = [(stamp, values) for stamp, _, values, _ in rows()]
        return {"rows": kept, "in_window": count, "sampling": "all", "state_channels": states}
    # an envelope: per bucket the first, last, lowest and highest sample of each channel, and both
    # samples around every change of a state channel (a trip, a gate edge) wherever it falls.
    # A bucket's share of the rows and its share of the window's time add up to at most 2/buckets:
    # by rows alone a coarsely recorded start-up would get buckets dozens of switching periods long,
    # by time alone a finely recorded edge would get no more rows than a flat stretch.
    share = 2 / max(1, ENVELOPE_ROWS // (2 + 2 * len(picked)))
    duration = last_kept - first_kept
    kept, bucket, previous, changes = [], [], None, 0
    buckets = most_rows = 0
    longest = 0.0
    kept_bytes = len(",".join(["time_s", *(c["column"] for c in picked)]).encode("utf-8")) + 1

    def flush():
        nonlocal kept_bytes, buckets, most_rows, longest
        if not bucket:
            return
        buckets, most_rows = buckets + 1, max(most_rows, len(bucket))
        longest = max(longest, bucket[-1][1] - bucket[0][1])
        ids = {0, len(bucket) - 1}
        for k in range(len(picked)):
            ids.add(min(range(len(bucket)), key=lambda n: bucket[n][3][k]))
            ids.add(max(range(len(bucket)), key=lambda n: bucket[n][3][k]))
        ids.update(n for n, item in enumerate(bucket) if item[4])
        for n in sorted(ids):
            stamp, _, values, _, _ = bucket[n]
            kept_bytes += len(stamp) + sum(len(v) + 1 for v in values) + 1
            if len(kept) >= MAX_ROWS or kept_bytes > MAX_BYTES:
                raise PublishError("保留所选通道的极值和状态跳变后仍超过编辑器的导入上限，请缩短时间窗或减少通道")
            kept.append((stamp, values))
        bucket.clear()

    for n, (stamp, t, values, numbers) in enumerate(rows()):
        edge = previous is not None and any(numbers[k] != previous[3][k] for k in states)
        if edge:
            changes += 1
            if bucket:
                bucket[-1] = (*bucket[-1][:4], True)
        item = (stamp, t, values, numbers, edge)
        bucket.append(item)
        previous = item
        if len(bucket) / count + (t - bucket[0][1]) / duration >= share:
            flush()
    flush()
    return {"rows": kept, "in_window": count, "sampling": "envelope", "buckets": buckets, "bucket_rows": most_rows,
            "bucket_s": longest, "state_channels": states, "state_changes": changes}


def _bands(channels: list[dict]) -> list[dict]:
    """Which channels the figure draws as filled bands, and between which instants each band lies.  ``from_s`` and
    ``to_s`` are the first start and the last end: a blanked stretch between two bands is a line."""
    out = []
    for c in channels:
        if c.get("bands"):
            spans = [[band[0][0], max(t for t, _ in band)] for band in c["bands"]]
            out.append({"column": c["column"], "from_s": spans[0][0], "to_s": spans[-1][1], "spans_s": spans})
    return out


def _band_answer(bands: list[dict]) -> dict:
    return {"channels": [b if len(b["spans_s"]) <= SPANS else
                         {**b, "spans_s": b["spans_s"][:SPANS], "spans": len(b["spans_s"])} for b in bands],
            "text": BAND_NOTE}


def _slanted(channels: list[dict]) -> list[dict]:
    """The channels with edges the figure has no points left for (waveforms.drawn), and a window that shows them."""
    return [{"column": c["column"], "edges": c["slanted"]["edges"], "window_s": c["slanted"]["window"]}
            for c in channels if c.get("slanted")]


def _project_folder(root: Path, name: str) -> Path:
    base = root / name
    folder, n = base, 1
    while folder.exists():
        n += 1
        folder = base.with_name(f"{name}-{n}")
    return folder


#: a window this short is drawn to show single switching periods ...
SINGLE_PERIODS = 50
#: ... and needs this many recorded samples in each: a spike shorter than the spacing is missed in some periods
PERIOD_SAMPLES = 100


def _too_coarse(table: dict, samples: int, span: float) -> str | None:
    """Said when single switching periods are drawn from a record too coarse to show their spikes.

    An averaged model has no switching periods: nothing is said of its record."""
    from .closed_loop import output_model
    from .evidence import _switching_hz
    outputs = [o for o in ((table.get("closed_loop") or {}).get("outputs") or {}).values() if isinstance(o, dict)]
    if outputs and all(output_model(o) == "average" for o in outputs):
        return None
    hz = _switching_hz(table)
    if not hz or span <= 0 or span * hz > SINGLE_PERIODS:
        return None
    each = (samples - 1) / (span * hz)
    if samples < 2 or each >= PERIOD_SAMPLES * .98:
        return None
    return (f"这个窗里每个开关周期只记了约 {each:.0f} 个点（间隔约 {span / (samples - 1):.2g} s，开关频率 {hz:.4g} Hz）："
            "比这个间隔短的尖峰和振铃会漏掉，各周期看起来高低不一，不要拿这幅图说明尖峰。"
            f"要画单个周期，用 transient.fine_start、fine_step 把这一段记到 {1 / hz / 200:.2g} s 左右再仿真一次；读数仍以原来的结果为准")


def publish(workspace, path: str, channels: list, window, name: str, *, formats=None,
            profile: str = "ieee-single", display_unit: str = "auto", relative_time: bool = False,
            notes: list | None = None, spectrum: dict | None = None, style: str | dict | None = None, time_marks: bool = True) -> dict:
    """``spectrum`` (waveform_spectrum.publish): {"bytes", "settings", "receipt"} of a harmonic bar chart
    read from this record; the project then also holds that table and only the bar chart is exported."""
    from . import quick_screen, screen_mark
    from . import design_match
    from .agent_tools import _digest, _json
    from .waveform_source import UNACCEPTED
    from .layout import Layout
    from .profiles import get_profile
    from .style_presets import find as find_style
    from .waveform_source import run_signature, source_file, validate_source
    from .waveforms import (WaveStore, circuit_signature, export_waveforms, plot_channels, store_csv_snapshot,
                            validate_settings)
    if not isinstance(name, str) or not re.fullmatch(r"[\w-]{1,60}", name):
        raise PublishError("name 是文件名：1～60 个文字、数字、下划线或连字符，如 rated_input")
    formats = list(dict.fromkeys(formats or ["pdf", "svg", "png"]))
    if any(f not in ("pdf", "svg", "png", "tex") for f in formats):
        raise PublishError("formats 可选 pdf、svg、png（tex 为 LaTeX 源）")
    if style is not None:
        try:
            style = find_style(style).value
        except ValueError as exc:
            raise PublishError(str(exc)) from None
    if display_unit not in ("auto", "s", "ms", "us"):
        raise PublishError("display_unit 可选 auto、s、ms、us")
    prof = get_profile(profile).name
    if (not isinstance(window, (list, tuple)) or len(window) != 2
            or not all(type(t) in (int, float) and math.isfinite(t) for t in window) or not window[0] < window[1]):
        raise PublishError("window 写 [起点, 终点]（秒），起点小于终点")
    source = workspace._path(path)
    if source.suffix.lower() != ".csv" or not source.is_file():
        raise PublishError("path 写工作目录里仿真生成的 CSV（simulate_candidate、run_design_cases 返回的波形文件）")
    # a screening's rows may be drawn; the figure says they are not accepted and stays with them
    screening = (quick_screen.home(source) or source.parent) if quick_screen.owns(source) else None
    if spectrum is not None:
        quick_screen.refuse(source, "正式谐波图")
    circuit = circuit_of(source, workspace.root)
    table = circuit["table"]
    circuit_revision = _digest(_json(table))
    if style is not None:
        # after the revision: a colour preset is not a change of the simulated circuit
        table["figure"] = {**(table.get("figure") or {}), "style": style}
    folders = [f for f in (circuit["base_dir"], *source.parents) if f is not None]
    folders = [f for f in folders if Path(f).resolve().is_relative_to(workspace.root) or f == circuit["base_dir"]]
    control = _inline_control(table, [Path(f) for f in folders])
    # a control file is the run's own only as a copy in the folder of a batch case; anywhere else it may have changed since
    own = source.parent.parent if (circuit["case"] or {}).get("half_step") else source.parent
    loose = control is not None and (circuit["base_dir"] is not None or not design_match.kept(control, own))
    with source.open(encoding="utf-8-sig", newline="") as stream:
        header = next(csv.reader(stream), [])
    picked = _columns(header, channels)
    taken = _window_rows(source, header, picked, [float(window[0]), float(window[1])])

    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["time_s", *(c["column"] for c in picked)])
    for stamp, values in taken["rows"]:
        writer.writerow([stamp, *values])
    raw = buffer.getvalue().encode("utf-8")
    data_sha = hashlib.sha256(raw).hexdigest()

    out_root = workspace._path((screening or workspace.output_dir) / FOLDER)
    folder = _project_folder(out_root, name)
    folder.mkdir(parents=True)
    try:
        destination = folder / DATA_FOLDER / (
            screen_mark.snapshot_name(name, data_sha) if screening else f"{name}_{data_sha[:16]}.csv")
        store_csv_snapshot(destination, raw, data_sha)
        project = folder / f"{name}.json"
        layout = Layout.from_dict(table)
        store = WaveStore(project)
        first, last = float(taken["rows"][0][0]), float(taken["rows"][-1][0])
        span = last - first
        unit = display_unit if display_unit != "auto" else ("us" if span < 1e-3 else "ms" if span < 2 else "s")
        cfg = {"version": 1, "source": destination.relative_to(folder).as_posix(), "sha256": data_sha,
               "time_column": "time_s", "time_unit": "s", "display_unit": unit, "relative_time": bool(relative_time),
               "window": [first, last], "boundaries": [first, last], "intervals": [None],
               "channels": [{k: c[k] for k in ("column", "label", "unit", "color", "axis_group", "line") if k in c}
                            for c in picked],
               "circuit_signature": circuit_signature(layout), "slice_style": "lines", "arrange": "stack",
               **({} if time_marks else {"time_marks": False})}
        if notes:
            by_signal = {c["signal"]: c["column"] for c in picked} | {c["column"]: c["column"] for c in picked}
            cfg["notes"] = [{**n, "channel": by_signal.get(n.get("channel"), n.get("channel"))}
                            if isinstance(n, dict) else n for n in notes]
        # provenance: the window of a native ngspice record stays bound to the run that made it
        parent = {}
        try:
            parent = json.loads(source_file(source).read_text(encoding="utf-8"))
            validate_source(parent, parent.get("sha256"))
        except (OSError, ValueError, TypeError, AttributeError):
            parent = {}
        record_sha = _sha(source)
        provenance = {"kind": "external"}
        bound_note = "记录没有本工具的运行签名（.source.json），按外部数据导入；电路连接改动后编辑器会提示过期"
        if screening:
            provenance = screen_mark.origin(data_sha, [first, last], record_sha)
            bound_note = SCREEN_BOUND
        elif parent.get("kind") == "ngspice":
            if parent["sha256"] != record_sha:
                bound_note = "原始记录的内容与它的运行签名不符（被改过），按外部数据导入"
            else:
                from .auto_modes import make_deck
                try:
                    # the editor rebuilds the netlist at whichever column width it is set to
                    signatures = {run_signature(make_deck(layout, width, folder)) for width in ("ieee-single", "ieee-double")}
                    if signatures == {parent["signature"]}:
                        provenance = {"kind": "ngspice-window", "signature": parent["signature"], "sha256": data_sha,
                                      "parent_sha256": record_sha, "window_s": [first, last]}
                        bound_note = "绑定原运行签名：电路、控制器或采样设置改动后编辑器会提示过期"
                    else:
                        bound_note = "工程里的电路重建出的网表与原运行不同（如半步长复核、续跑或分段记录），按外部数据导入"
                except (ValueError, KeyError, TypeError, OSError) as exc:
                    reason = str(exc).splitlines()
                    bound_note = ("编辑器在单栏或双栏下无法从工程重建网表（" + "；".join(reason[:2])[:200]
                                  + "），按外部数据导入；电路连接改动后编辑器仍会提示过期")
        cfg["run_source"] = provenance
        if loose and provenance["kind"] != "ngspice-window":
            cfg[design_match.CONTROL_READ] = control.name
            bound_note += (f"；控制图是导出时从 {control.name} 现读的，没有运行记录能证明它就是仿真时的那一份，"
                           "总览图和论文初稿不拿这幅波形当同一个控制器的结果")
        if provenance["kind"] != "external":
            # the CSV imported into another project brings its origin along, a screening's or a formal run's
            screen_mark.write_origin(destination, provenance)
        if spectrum is not None:
            spectrum_sha = hashlib.sha256(spectrum["bytes"]).hexdigest()
            spectrum_file = folder / DATA_FOLDER / f"{name}_spectrum_{spectrum_sha[:16]}.csv"
            store_csv_snapshot(spectrum_file, spectrum["bytes"], spectrum_sha)
            cfg["spectrum"] = {"source": spectrum_file.relative_to(folder).as_posix(), "sha256": spectrum_sha,
                               "channel": picked[0]["column"], **spectrum["settings"]}
        table["waveform"] = cfg
        layout = Layout.from_dict(table)
        validate_settings(layout, cfg, store.read(cfg))
        project.write_text(json.dumps(table, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        result = export_waveforms(layout, store, folder, name, prof, tuple(formats), include_modes=False,
                                  spectrum_only=spectrum is not None)
        plotted = plot_channels(store.read(cfg), cfg) if spectrum is None else []
        bands, slanted = _bands(plotted), _slanted(plotted)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    files = {Path(f).suffix.lstrip("."): f for f in result["files"]}
    rel = lambda p: Path(p).resolve().relative_to(workspace.root).as_posix()
    receipt = {
        "format": FORMAT, "project": project.name, "profile": prof, "data": destination.relative_to(folder).as_posix(),
        "data_sha256": data_sha, "data_rows": len(taken["rows"]),
        "record": {"path": rel(source), "sha256": record_sha, "bytes": source.stat().st_size,
                   "circuit_from": circuit["origin"], **({"case": circuit["case"]} if circuit["case"] else {})},
        "circuit_revision": circuit_revision,
        "window_s": {"requested": [float(window[0]), float(window[1])], "actual": [first, last]},
        "channels": [{k: c[k] for k in ("signal", "column_in_record", "column", "sign", "label", "unit")} for c in picked],
        "sampling": ({"kept": "all", "rows_in_window": taken["in_window"],
                      "text": "窗内全部原始采样，数值逐字照录（反向通道只改符号），没有平滑或插值"}
                     if taken["sampling"] == "all" else
                     {"kept": "envelope", "rows_in_window": taken["in_window"], "buckets": taken["buckets"],
                      "bucket_rows": taken["bucket_rows"], "bucket_s": taken["bucket_s"],
                      "state_channels": [picked[i]["column"] for i in taken["state_channels"]],
                      "state_changes": taken["state_changes"],
                      "text": f"窗内 {taken['in_window']:,} 个采样超过编辑器可导入的量，按时间和采样数分成 "
                              f"{taken['buckets']:,} 箱（每箱最长 {taken['bucket_s']:.3g} s、最多 {taken['bucket_rows']} 个采样），"
                              "保留每箱首尾和各通道的最低、最高点，以及状态通道（保护锁存、门极等）每次跳变"
                              "前后两点；读数仍按原始记录"}),
        **({"bands": bands} if bands else {}), **({"slanted_edges": slanted} if slanted else {}),
        "provenance": {"run_source": provenance["kind"], "text": bound_note},
        **({"style": style} if style is not None else {}),
        "files": {k: Path(v).name for k, v in files.items()},
        "note": SCREEN_NOTE if screening else NOTE,
    }
    if screening:
        receipt["record"]["circuit_from"] = "run_design_cases(screen=true)"
        receipt["acceptance"] = {"status": "未验收", "printed": UNACCEPTED, "screening": rel(screening),
                                 **quick_screen.windows_of(source)}
    if spectrum is not None:
        from .waveform_spectrum import FORMAT as SPECTRUM_FORMAT, NOTE as SPECTRUM_NOTE
        receipt.update(format=SPECTRUM_FORMAT, note=SPECTRUM_NOTE,
                       spectrum={"data": cfg["spectrum"]["source"], "data_sha256": cfg["spectrum"]["sha256"],
                                 **spectrum["receipt"]})
    coarse = _too_coarse(table, taken["in_window"], last - first) if spectrum is None else None
    if coarse:
        receipt["sampling"]["coarse"] = coarse
    receipt_path = folder / f"{name}.receipt.json"
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return {"folder": str(folder), "project": str(project), "files": {k: str(v) for k, v in files.items()},
            "receipt": str(receipt_path), "data": {"path": str(destination), "rows": len(taken["rows"]),
                                                    "sha256": data_sha, "sampling": receipt["sampling"]["text"]},
            **({"coarse": coarse} if coarse else {}),
            **({"bands": _band_answer(bands)} if bands else {}),
            **({"slanted_edges": {"channels": slanted, "text": EDGE_NOTE}} if slanted else {}),
            "record": receipt["record"], "window_s": receipt["window_s"], "provenance": receipt["provenance"],
            **({"acceptance": receipt["acceptance"]} if screening else {}),
            "reopen": f"在编辑器里打开 {project.name}，进“论文插图 → 波形”即可改标签、时间窗、标注并重新导出；"
                      "整个文件夹复制到别处也能打开（数据用相对路径）。",
            "note": receipt["note"]}
