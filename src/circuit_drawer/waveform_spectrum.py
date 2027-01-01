"""Harmonic spectrum bar chart (谐波柱状图) of one recorded AC channel, for the paper and the hand-in.

The bars are the components of the frozen THD reading itself (docs/acceptance/ac_1ph_3ph.md 要求 4,
README 第四节).  ``waveform_readout.measure`` with statistic "thd" picks the whole measured fundamental
cycles that measure_waveform and run_design_cases judge on, and ``waveform_readout.spectrum`` takes
equal-bin means of the straight-line record over those cycles, one FFT and the RMS of every bin with
its droop undone.  ``components`` repeats only that last step with the same bins, transform and
correction to list each harmonic, and the THD printed on the figure is recomputed from the listed
components and must equal the reading to the last bit.  The judging code is not changed or called
differently.

A figure belongs to a waveform figure project (waveform_publish): ``waveform.spectrum`` names a small
CSV beside the project's time window, one row per harmonic order, and the display settings.  The
editor and the CLI export it with the waveforms (``<stem>_spectrum``); the numbers are redrawn from
that CSV, never recomputed from the time window (which may be an envelope of the record).
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re

from .geometry import BOX_SHADOW_LAYERS

FORMAT = "circuit-drawer.harmonic-figure/1"
KEYS = ("source", "sha256", "channel", "window_s", "harmonics", "shown", "x_axis", "scale", "y_max", "include_dc", "annotate")
X_AXES = ("order", "frequency")
SCALES = ("percent", "rms")
HEADER = ["order", "frequency_hz", "rms", "percent_of_fundamental"]
# A printed column holds this many bars legibly: 100 bars on an ieee-single plot (7.2 cm) are 0.7 mm apart.
MAX_SHOWN = 100
DEFAULT_SHOWN = 50
# Plot height: a spectrum is read across, so it is lower than an XY plot (waveform_xy.HEIGHT_RATIO .7).
HEIGHT_RATIO, MAX_HEIGHT_CM = .45, 4.0
BAR_SHARE = .62          # bar width as a share of the distance between neighbouring orders
AXIS_CLEAR_CM = .07      # the first bar's edge stays this far right of the value axis
HEADROOM = 1.1           # automatic top of the value axis over the tallest bar drawn whole
# The fundamental is drawn whole only when some harmonic reaches this share of it; otherwise the
# harmonics would be invisible, so the axis follows the harmonics and the fundamental bar is cut
# with a break mark and its value printed above it.
CLIP_SHARE = .5
# Lowest automatic top: a hundredth of a percent of the fundamental, so a clean sine shows flat bars
# instead of an axis scaled to solver round-off.
FLOOR_SHARE = 1e-4
MAX_Y_TICKS = 5
MAX_X_TICKS = 11
BREAK_AT = .8            # the break across a cut bar, as a share of the plot height
BREAK_GAP_CM = .07       # height of the gap the break leaves in the bar
BREAK_SLANT_CM = .035    # rise of the break lines across the bar
BREAK_REACH_CM = .05     # the break lines reach this far beyond the bar on both sides
# The paper look (owner 2026-12-08, after comparing with a tinted IEEE TPEL figure): a pale plot area
# with white grid lines; bars in a light tint of the channel colour edged in the colour itself, the
# fundamental (and DC) in a colour of its own; the fundamental and the THD each in a rounded tag of
# its own colour, pale fill and coloured edge, raised by the shadow of the tinted control diagrams.
PLOT_FILL = "#eef2f7"          # control.paper.GROUP_FILLS[0], the pale blue-grey group panel
GRID_INK, GRID_PT = "#ffffff", .6
BAR_TINT = .45                 # share of the bar colour in its fill; the rest is white
BAR_EDGE_PT = .3
FUNDAMENTAL_COLOR = "#c96a14"  # regions.PALETTE["orange"] ink
DC_COLOR = "#6e6e6e"           # regions.PALETTE["gray"] ink
TAGS = (("#fdf3c4", "#2b4c7e"),    # the fundamental: pale yellow, navy edge
        ("#fde2d6", "#c8432b"))    # the THD: pale peach, red edge
TAG_EDGE_PT = .6
TAG_RADIUS_CM = .08
TAG_PAD_CM = .06               # tag text to the tag's edge
TAG_GAP_CM = .13               # between the two tags, clear of the upper one's shadow
NOTE_INSET_CM = .07            # tags to the plot frame
# geometry.text_size allows a monospaced cell per character; the tags' Times digits and letters
# measured 0.76 of it in TeX (8 pt, 2026-12-08), so the clearance takes a little more than that
NOTE_WIDTH_SHARE = .82
SHADOW_CM = max(offset for offset, _ in BOX_SHADOW_LAYERS)
# the letter of a quantity in the tags and the value-axis title, by unit
SYMBOLS = {"V": "V", "A": "I", "W": "P"}


def _tint(color: str, share: float) -> str:
    return "#" + "".join(f"{round(255 + (int(color[i:i + 2], 16) - 255) * share):02x}" for i in (1, 3, 5))


NOTE = ("谐波柱状图：柱高是判定 THD 那次读数的各次谐波（同一整周期窗、同一重采样和 FFT），图上和回执里的 THD 与 "
        "measure_waveform 读数逐位相同。工程可在编辑器里重开、改标签和显示设置再导出。合格与否和步长复核仍以 "
        "measure_waveform / run_design_cases 为准。")
METHOD = ("实测基波同向过零点定整周期窗（与 measure_waveform、run_design_cases 读 THD 相同），记录点之间按直线，"
          "等宽分箱取均值重采样后做一次 FFT，各分量补回分箱均值的 sin(x)/x 衰减；THD = √(Σ U_h², h = 2…H) ÷ U_1，"
          "不计直流和谐波之间的成分（另列在 between_harmonics）。")
LARGEST = 5              # harmonics listed by size in the result and the receipt
BAR_COLOR = "#2f6fae"    # regions.PALETTE["blue"] ink, quieter than the trace blue for a field of bars;
                         # the editor's channel colour changes it


class SpectrumError(ValueError):
    pass


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def thd_of(rms: list[float], harmonics: int) -> float:
    """sqrt(sum of components 2..H squared) / component 1, summed in the order waveform_readout.spectrum
    sums them, so the result equals that reading bit for bit."""
    return math.sqrt(math.fsum([v ** 2 for v in rms[2:harmonics + 1]])) / rms[1]


def components(t, y, reading: dict, signal: str) -> dict:
    """Every component of a THD reading of ``signal`` (``waveform_readout.measure`` result).

    rms[0] is |DC|, rms[h] the RMS of harmonic h up to the highest order the record resolves."""
    from . import waveform_readout as wr
    channel = reading["channels"][signal]
    a, b = reading["window_s"]
    cycles = reading["cycles"]
    # the reading keeps the spectrum's values but not its point count: ask the same function again
    again = wr.spectrum(t, y, [a, b], cycles, reading["harmonics"])
    if again["value"] != channel["value"]:
        raise SpectrumError("同一窗口重算的 THD 与读数不一致，不能出图")
    n, top = again["points"], again["resolved_harmonics"]
    bins = wr._fft([complex(v) for v in wr._bin_means(t, y, a, b, n)])

    def rms(k):
        x = math.pi * k / n
        return math.sqrt(2) * abs(bins[k]) / n / (math.sin(x) / x)

    values = [abs(channel["dc"])] + [rms(h * cycles) for h in range(1, top + 1)]
    check = thd_of(values, reading["harmonics"])
    if check != channel["value"]:
        raise SpectrumError(f"谐波分量合成的 THD {check!r} 与判定读数 {channel['value']!r} 不一致，"
                            "频谱没有用判定的同一组采样，不能出图")
    return {"rms": values, "fundamental_hz": channel["fundamental_hz"], "dc": channel["dc"], "points": n,
            "resolved_harmonics": top, "thd": check}


def take(source, signal: str, window, frequency_hz, *, harmonics=None, cycle_signal=None, unit=None) -> tuple[dict, dict, list[str]]:
    """(THD reading, its components, what the reading lacks) of one channel of a record; refuses what cannot be read."""
    from . import spec_run, waveform_readout
    try:
        wave = spec_run.Wave(source, {}, signals=[signal, *([cycle_signal] if cycle_signal else [])])
        _unit(wave.resolve(wave.columns, signal), unit)
        y = wave.column(signal)
        base = wave.column(cycle_signal) if cycle_signal else None
    except spec_run.SpecRunError as exc:
        raise SpectrumError(str(exc)) from None
    # the reading exactly as measure_waveform takes it (statistic "thd", no limits: a reading, not a verdict)
    reading = waveform_readout.measure(wave.t, {signal: y}, "thd", list(window), frequency_hz=frequency_hz,
                                       reference=base, harmonics=harmonics)
    missing = list(reading.get("missing") or [])
    channel = (reading.get("channels") or {}).get(signal) or {}
    if reading.get("frequency_mismatch") or channel.get("value") is None:
        raise SpectrumError("这次 THD 读不出来或不是所要的工况，不能出谐波图：" + ("；".join(missing) or "缺少可用的读数"))
    return reading, components(wave.t, y, reading, signal), missing


def table_bytes(rms: list[float], fundamental_hz: float) -> bytes:
    """The spectrum CSV: one row per order from 0 (DC), every value written back exactly."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(HEADER)
    for h, value in enumerate(rms):
        writer.writerow([h, repr(h * fundamental_hz), repr(value), repr(value / rms[1] * 100)])
    return buffer.getvalue().encode("utf-8")


def _unit(column: str, unit) -> str:
    from .waveforms import column_defaults
    declared = column_defaults(column)["unit"]
    if declared and unit is not None and unit != declared:
        raise SpectrumError(f"谐波通道的单位须与 CSV 列名一致：{column} 的单位是 {declared}。")
    return declared if unit is None else unit


def validate(cfg: dict) -> None:
    """The shape of ``waveform.spectrum``; the CSV itself is checked when it is read."""
    if "spectrum" not in cfg:
        return
    s = cfg["spectrum"]
    if not isinstance(s, dict) or set(s) - set(KEYS):
        raise ValueError(f"waveform.spectrum 只能包含 {'、'.join(KEYS)}。")
    if not isinstance(s.get("source"), str) or not s["source"].strip():
        raise ValueError("waveform.spectrum.source 需为谐波数据 CSV 的相对路径。")
    if not isinstance(s.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", s["sha256"]):
        raise ValueError("waveform.spectrum.sha256 需为谐波数据的 SHA-256。")
    channel = next((c for c in cfg.get("channels", []) if isinstance(c, dict) and c.get("column") == s.get("channel")), None)
    if channel is None or not isinstance(s.get("channel"), str):
        raise ValueError("waveform.spectrum.channel 必须是波形通道之一（谐波图沿用它的标签、单位和颜色）。")
    _unit(s["channel"], channel.get("unit"))
    if "window_s" in s:
        span = s["window_s"]
        if (not isinstance(span, (list, tuple)) or len(span) != 2
                or not all(type(t) in (int, float) and math.isfinite(t) for t in span) or span[0] >= span[1]):
            raise ValueError("waveform.spectrum.window_s 须为原始谐波分析的起止秒数，起点小于终点。")
    from .waveform_readout import MAX_HARMONICS
    for key, high in (("harmonics", MAX_HARMONICS), ("shown", MAX_SHOWN)):
        value = s.get(key)
        if type(value) is not int or not (2 if key == "harmonics" else 1) <= value <= high:
            raise ValueError(f"waveform.spectrum.{key} 需为 {2 if key == 'harmonics' else 1}～{high} 的整数。")
    if s.get("x_axis", "order") not in X_AXES:
        raise ValueError(f"waveform.spectrum.x_axis 只能是 {' / '.join(X_AXES)}。")
    if s.get("scale", "percent") not in SCALES:
        raise ValueError(f"waveform.spectrum.scale 只能是 {' / '.join(SCALES)}。")
    if "y_max" in s and (type(s["y_max"]) not in (int, float) or not math.isfinite(s["y_max"]) or s["y_max"] <= 0):
        raise ValueError("waveform.spectrum.y_max 需为正数（百分比或通道单位）；自动取值请省略。")
    for key in ("include_dc", "annotate"):
        if key in s and not isinstance(s[key], bool):
            raise ValueError(f"waveform.spectrum.{key} 必须是 true 或 false。")


def read(cfg: dict, base_dir) -> dict:
    """The stored components: {orders, frequency_hz, rms}; refuses a file that changed or does not fit."""
    validate(cfg)
    s = cfg["spectrum"]
    path = Path(s["source"]).expanduser()
    path = (path if path.is_absolute() else Path(base_dir) / path).resolve()
    try:
        raw = path.read_bytes()
    except OSError:
        raise ValueError(f"谐波数据 {s['source']} 找不到；整个波形工程文件夹要一起复制") from None
    if hashlib.sha256(raw).hexdigest() != s["sha256"]:
        raise ValueError("谐波数据 CSV 内容已变化，请在原始记录上重新出谐波图")
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8"))))
    if not rows or rows[0] != HEADER:
        raise ValueError(f"谐波数据表头须为 {','.join(HEADER)}")
    try:
        orders = [int(r[0]) for r in rows[1:]]
        freq = [float(r[1]) for r in rows[1:]]
        rms = [float(r[2]) for r in rows[1:]]
    except (ValueError, IndexError):
        raise ValueError("谐波数据含无法读取的行") from None
    if orders != list(range(len(orders))) or len(orders) < 2 or not all(map(math.isfinite, rms + freq)):
        raise ValueError("谐波数据须从 0 次（直流）起逐次列出，数值有限")
    if not rms[1] > 0:
        raise ValueError("谐波数据的基波为零，无法按基波百分比出图")
    top = len(orders) - 1
    for key in ("harmonics", "shown"):
        if s[key] > top:
            raise ValueError(f"waveform.spectrum.{key} = {s[key]} 超过数据里的最高次数 {top}（记录点只能分辨到这里）")
    return {"frequency_hz": freq, "rms": rms, "top": top}


def _ceiling(value: float) -> tuple[float, list[float]]:
    """Top of a value axis at a 1/2/5 x 10^n step, no more than MAX_Y_TICKS intervals, and its ticks."""
    mag = 10 ** math.floor(math.log10(value))
    for step in (s * mag / 10 for s in (1, 2, 5, 10, 20, 50, 100)):
        count = math.ceil(value / step - 1e-9)
        if count <= MAX_Y_TICKS:
            places = max(0, -math.floor(math.log10(step) + 1e-9))
            return count * step, [round(k * step, places + 1) for k in range(count + 1)]
    return value, [0., value]


def _order_ticks(first: int, last: int) -> list[int]:
    for step in (1, 2, 5, 10, 20, 50, 100):
        ticks = [h for h in range(step, last + 1, step)]
        if len(ticks) + 1 <= MAX_X_TICKS:
            break
    return sorted({max(first, 1), *ticks}) if first < step else ticks


def _number(value: float, digits: int = 4) -> str:
    """``digits`` significant digits, trailing zeros kept (11.00 A, not 11 A)."""
    text = f"{value:#.{digits}g}".rstrip(".")
    if "e" in text:
        mantissa, power = text.split("e")
        return rf"${mantissa}\times10^{{{int(power)}}}$"
    return text


def _percent(fraction: float) -> str:
    return _number(fraction * 100, 3) + r"\,\%"


def view(cfg: dict, data: dict, profile) -> dict:
    """Printed geometry in cm, shared by the TeX writer and the tests."""
    from .geometry import has_wide, text_size
    from .profiles import get_profile
    from .waveforms import CHART_BOTTOM_CM, CHART_LEFT_CM, CHART_RIGHT_CM, CHART_TOP_CM, PT_CM, _text, tick_label
    prof = get_profile(profile)
    s = cfg["spectrum"]
    channel = next(c for c in cfg["channels"] if c["column"] == s["channel"])
    width = prof.width_cm - 1.6
    height = min(width * HEIGHT_RATIO, MAX_HEIGHT_CM)
    rms, freq = data["rms"], data["frequency_hz"]
    harmonics, shown = s["harmonics"], s["shown"]
    first = 0 if s.get("include_dc", False) else 1
    percent = s.get("scale", "percent") == "percent"
    fundamental = 100. if percent else rms[1]
    values = {h: (rms[h] / rms[1] * 100 if percent else rms[h]) for h in range(first, shown + 1)}
    frequency_axis = s.get("x_axis", "order") == "frequency"
    # orders at the plot's left and right edges: half a step beyond the outer bars (on the left at least
    # AXIS_CLEAR_CM clear of the axis line), except that a frequency axis without DC starts at 0 Hz
    # (the left margin g solves (g - BAR_SHARE/2)·pitch = AXIS_CLEAR_CM with pitch = width / (shown - first + .5 + g))
    clear = (AXIS_CLEAR_CM * (shown - first + .5) + BAR_SHARE / 2 * width) / (width - AXIS_CLEAR_CM)
    lo = 0. if frequency_axis and first == 1 else first - max(.5, clear)
    hi = shown + .5
    pitch = width / (hi - lo)
    x = lambda order: (order - lo) * pitch
    thd = thd_of(rms, harmonics)
    unit = _unit(channel["column"], channel.get("unit"))
    f1 = freq[1]
    symbol = SYMBOLS.get(unit)
    note = []
    if s.get("annotate", True):
        hz = f"{f1:.2f}" if f1 < 1000 else _number(f1)
        value = (rf"${symbol}_1$ $=$ " if symbol else "") + _number(rms[1]) + (rf"\,{_text(unit)}" if unit not in ("", "1") else "")
        note = [rf"$f_1$ $=$ {hz}\,Hz,\enspace {value} rms",
                rf"THD$_{{2\textrm{{--}}{harmonics}}}$ $=$ {_percent(thd)}"]
    line_cm = prof.font_pt * 1.2 * PT_CM
    note_w = max((NOTE_WIDTH_SHARE * text_size(t.replace(r"\,", " ").replace(r"\enspace", " ").replace(r"\textrm", "")
                                               .replace("--", "-"), prof.font_pt)[0] for t in note), default=0) + 2 * TAG_PAD_CM
    note_h = len(note) * (line_cm + 2 * TAG_PAD_CM) + max(len(note) - 1, 0) * TAG_GAP_CM
    others = [v for h, v in values.items() if h != 1]
    if "y_max" in s:
        top = s["y_max"]
        ticks = [v for v in _ceiling(top)[1] if v <= top * (1 + 1e-9)]
    else:
        tallest = max(others, default=0.)
        whole = tallest >= CLIP_SHARE * fundamental
        need = max(fundamental if whole else tallest, FLOOR_SHARE * fundamental) * HEADROOM
        # bars under the THD note stay below it
        left_of_note = width - NOTE_INSET_CM - SHADOW_CM - note_w
        under_note = height - NOTE_INSET_CM - note_h - SHADOW_CM
        covered = max((v for h, v in values.items() if x(h) + pitch / 2 > left_of_note and (whole or h != 1)), default=0.)
        if note and covered > 0 and under_note > 0:
            need = max(need, covered * height / under_note)
        top, ticks = _ceiling(need)
    labels = [tick_label(v, ticks) for v in ticks]
    bars = []
    for h, value in values.items():
        bar = {"order": h, "x0": x(h) - pitch * BAR_SHARE / 2, "x1": x(h) + pitch * BAR_SHARE / 2,
               "value": value, "y": min(value, top) / top * height, "cut": value > top * (1 + 1e-12)}
        if bar["cut"]:
            bar["label"] = "100\\,\\%" if percent and h == 1 else _number(value)
        bars.append(bar)
    if frequency_axis:
        from .waveforms import nice_ticks
        scale, axis_unit = (1e3, "kHz") if shown * f1 >= 2000 else (1., "Hz")
        hz_ticks = nice_ticks(max(0., lo) * f1 / scale, hi * f1 / scale, 6)
        x_ticks = [{"x": x(v * scale / f1), "text": tick_label(v, hz_ticks)} for v in hz_ticks]
        x_title = f"Frequency [{axis_unit}]"
    else:
        x_ticks = [{"x": x(h), "text": "DC" if h == 0 else str(h)} for h in _order_ticks(first, shown)]
        if first == 0 and x_ticks[0]["text"] != "DC":
            x_ticks.insert(0, {"x": x(0), "text": "DC"})
        x_title = "Harmonic order $h$"
    y_title = (rf"${symbol}_h/{symbol}_1$ [\%]" if symbol else r"Magnitude [\% of fund.]") if percent else (
        _text(channel["label"]) + " rms" + (f" [{_text(unit)}]" if unit not in ("", "1") else ""))
    return {"width_cm": width, "height_cm": height, "left_cm": CHART_LEFT_CM, "right_cm": CHART_RIGHT_CM,
            "top_cm": CHART_TOP_CM, "bottom_cm": CHART_BOTTOM_CM + 1.5 * prof.font_pt * PT_CM, "font_pt": prof.font_pt, "line_pt": prof.line_pt,
            "color": channel["color"], "bars": bars, "top": top, "y_ticks": [v / top * height for v in ticks],
            "y_labels": labels, "x_ticks": x_ticks, "x_title": x_title, "y_title": y_title, "note": note,
            "note_cm": [note_w, note_h], "thd": thd, "fundamental_hz": f1, "fundamental_rms": rms[1],
            "wide": has_wide(channel["label"] + unit)}


def tex(cfg: dict, profile, base_dir, *, preset=None) -> str:
    """The bar chart as one tikzpicture in the house look of the time plots (waveforms.wave_tex)."""
    from .regions import ink_tikz
    from .waveform_insets import CJK_FONTS, grid_settings, tex_grid
    if "spectrum" not in cfg:
        raise ValueError("这份波形设置没有谐波图（waveform.spectrum）；谐波图用 MCP export_harmonic_figure 从原始记录生成")
    v = view(cfg, read(cfg, base_dir), profile)
    w, h = v["width_cm"], v["height_cm"]
    out = [r"\begin{tikzpicture}[x=1cm,y=1cm]"]
    if v["wide"]:
        out.append(CJK_FONTS)
    out.append(rf"\path[use as bounding box] (-{v['left_cm']:g},-{v['bottom_cm']:g}) rectangle ({w + v['right_cm']:g},{h + v['top_cm']:g});")
    # the ground, grid and corners of a reference picture; else the program's own panel
    ground = (preset.ground or "#ffffff") if preset and preset.table else None
    radius = min(TAG_RADIUS_CM, preset.corner_cm) if preset and preset.table else TAG_RADIUS_CM
    paper = ink_tikz(ground or PLOT_FILL)
    out.append(rf"\fill[fill={paper}] (0,0) rectangle ({w:g},{h:g});")
    grid = {**grid_settings(cfg), "vertical": "none", "color": preset.grid if ground else GRID_INK, "line_pt": .3 if ground else GRID_PT}
    out += tex_grid(grid, w, h, [], v["y_ticks"])
    fundamental, dc = (preset.line(1), preset.soft) if preset else (FUNDAMENTAL_COLOR, DC_COLOR)
    for name, color in (("bar", v["color"]), ("fund", fundamental), ("dc", dc)):
        out.append(rf"\definecolor{{{name}}}{{HTML}}{{{color[1:]}}}\definecolor{{{name}fill}}{{HTML}}{{{_tint(color, BAR_TINT)[1:]}}}")
    for bar in v["bars"]:
        ink = {0: "dc", 1: "fund"}.get(bar["order"], "bar")
        if bar["y"] > 0:
            out.append(rf"\filldraw[fill={ink}fill,draw={ink},line width={BAR_EDGE_PT:g}pt] "
                       rf"({bar['x0']:.5f},0) rectangle ({bar['x1']:.5f},{bar['y']:.5f});")
        if bar["cut"]:
            # a slanted gap through the bar, edged by two thin lines that reach past it, so the
            # break reads on a bar a few tenths of a millimetre wide
            a, b = max(bar["x0"] - BREAK_REACH_CM, .02), bar["x1"] + BREAK_REACH_CM
            low, high = h * BREAK_AT - BREAK_GAP_CM / 2, h * BREAK_AT + BREAK_GAP_CM / 2
            rise = BREAK_SLANT_CM / 2
            out.append(rf"\fill[fill={paper}] ({a:.5f},{low - rise:.5f}) -- ({b:.5f},{low + rise:.5f}) -- "
                       rf"({b:.5f},{high + rise:.5f}) -- ({a:.5f},{high - rise:.5f}) -- cycle;")
            for y in (low, high):
                out.append(rf"\draw[line width=.35pt] ({a:.5f},{y - rise:.5f}) -- ({b:.5f},{y + rise:.5f});")
            if not v["note"]:
                # the tags give the fundamental; without them, the true value beside the bar's top
                out.append(rf"\node[anchor=south west,inner sep=1pt] at ({bar['x0']:.5f},{h:g}) {{{bar['label']}}};")
    for y, label in zip(v["y_ticks"], v["y_labels"]):
        out.append(rf"\node[anchor=east] at (-.1,{y:.5f}) {{{label}}};")
    out.append(rf"\node[rotate=90] at (-1.05,{h / 2:g}) {{{v['y_title']}}};")
    rest = f" -- ({w:g},{h:g}) -- cycle" if ground else ""
    out.append(rf"\draw[line width=.35pt] (0,{h:g}) -- (0,0) -- ({w:g},0){rest};")
    for tick in v["x_ticks"]:
        out.append(rf"\draw[line width=.35pt] ({tick['x']:.5f},0) -- ({tick['x']:.5f},-.06);")
        out.append(rf"\node[anchor=north] at ({tick['x']:.5f},-.07) {{{tick['text']}}};")
    out.append(rf"\node[anchor=north] (axislabel) at ({w / 2:g},-.42) {{{v['x_title']}}};")
    span = cfg["spectrum"].get("window_s")
    window_label = "FFT window unrecorded"
    if span is not None:
        window_label = f"FFT window: {window_text(*span)}"
    out.append(rf"\node[anchor=north] at (axislabel.south) {{{window_label}}};")
    # the tags, stacked at the top right inside the plot frame with their shadows; TeX sizes each to its text
    shadows = ",".join(rf"preaction={{fill=black!{(1 - gray) * 100:g},transform canvas={{xshift={offset:g}cm,yshift=-{offset:g}cm}}}}"
                       for offset, gray in BOX_SHADOW_LAYERS if not preset or preset.shadow)
    at = f"({w - NOTE_INSET_CM - SHADOW_CM:.5f},{h - NOTE_INSET_CM:.5f})"
    # with a preset each tag takes the colour of the bars it speaks about: the fundamental, the harmonics
    tags = [(preset.tone(i).tint, preset.line(i)) for i in (1, 0)] if preset else TAGS
    if preset and preset.tag:
        tags = [(preset.tag[0], preset.tag[1] or edge) for _, edge in tags]
    for i, (text, (fill, edge)) in enumerate(zip(v["note"], tags)):
        out.append(rf"\node[anchor=north east,inner sep={TAG_PAD_CM:g}cm,rounded corners={radius:g}cm,"
                   rf"fill={ink_tikz(fill)},draw={ink_tikz(edge)},line width={TAG_EDGE_PT:g}pt,{shadows}] "
                   rf"(cdtag{i}) at {at} {{{text}}};")
        at = f"([yshift=-{TAG_GAP_CM:g}cm]cdtag{i}.south east)"
    out.append(r"\end{tikzpicture}")
    return "\n".join(out)


def window_text(a: float, b: float) -> str:
    """``47.98--88.00 ms``: the two ends to a thousandth of what lies between them, so a short window late in a long record keeps
    its length readable and a long one gets no digits nobody can use."""
    power, unit = next(((p, u) for p, u in ((0, "s"), (-3, "ms"), (-6, r"$\mu$s")) if b >= 10 ** p), (-9, "ns"))
    places = max(0, math.ceil(3 - math.log10((b - a) / 10 ** power) - 1e-9))
    return rf"{a / 10 ** power:.{places}f}--{b / 10 ** power:.{places}f}\,{unit}"


def caption(label: str, cycles: int, window: list[float], thd: float, harmonics: int, f1: float) -> dict:
    """A suggested caption in English (paper) and Chinese (hand-in); the figure carries the THD too."""
    a, b = window
    return {"en": f"Harmonic spectrum of {label} over {cycles} fundamental cycles ({a:.6g}–{b:.6g} s, "
                  f"fundamental {f1:.4g} Hz); THD (2nd–{_ordinal(harmonics)}) = {thd * 100:.3g} %.",
            "zh": f"{label} 的谐波频谱（{a:.6g}～{b:.6g} s 内 {cycles} 个实测基波整周期，基波 {f1:.4g} Hz），"
                  f"THD（2～{harmonics} 次）= {thd * 100:.3g}%。"}


def publish(workspace, path: str, signal: str, window, frequency_hz, name: str, *, harmonics=None, show_to=None,
            cycle_signal=None, label=None, unit=None, x_axis="order", scale="percent", y_max=None,
            include_dc=False, annotate=True, formats=None, profile="ieee-single", style=None) -> dict:
    """A harmonic bar chart of one channel of a simulation record: the THD reading's own components, as a
    waveform figure project (the whole cycles of the reading as its time window, plus the component table)."""
    from . import quick_screen, waveform_publish, waveform_readout
    if not isinstance(signal, str) or not signal.strip():
        raise SpectrumError("signal 写记录里的一个通道名或探针名，前面加 - 表示反向")
    signal = signal.strip()
    if signal.lstrip("-").startswith(waveform_readout.PERIOD_AVG):
        raise SpectrumError("谐波图按记录的原始采样算，signal 不加 period_avg: 前缀")
    if cycle_signal is not None and (not isinstance(cycle_signal, str) or not cycle_signal.strip()):
        raise SpectrumError("cycle_signal 写定基波整周期的通道（与 measure_waveform 相同）；不写时用 signal 自己")
    if x_axis not in X_AXES:
        raise SpectrumError(f"x_axis 可选 {' / '.join(X_AXES)}：order 横轴为谐波次数，frequency 为频率")
    if scale not in SCALES:
        raise SpectrumError(f"scale 可选 {' / '.join(SCALES)}：percent 为基波的百分数，rms 为各次谐波有效值")
    if show_to is not None and (type(show_to) is not int or not 1 <= show_to <= MAX_SHOWN):
        raise SpectrumError(f"show_to 是画到第几次谐波，1～{MAX_SHOWN} 的整数")
    if y_max is not None and (type(y_max) not in (int, float) or not math.isfinite(y_max) or y_max <= 0):
        raise SpectrumError("y_max 是纵轴上限（percent 时为百分数，rms 时为通道单位），须为正数；不写时自动取")
    for key, value in (("include_dc", include_dc), ("annotate", annotate)):
        if not isinstance(value, bool):
            raise SpectrumError(f"{key} 须为 true 或 false")
    source = workspace._path(path)
    if source.suffix.lower() != ".csv" or not source.is_file():
        raise SpectrumError("path 写工作目录里仿真生成的 CSV（simulate_candidate、run_design_cases 返回的波形文件）")
    quick_screen.refuse(source, "正式谐波图")
    if (not isinstance(window, (list, tuple)) or len(window) != 2
            or not all(type(t) in (int, float) and math.isfinite(t) for t in window) or not window[0] < window[1]):
        raise SpectrumError("window 写 [起点, 终点]（秒），起点小于终点；取样用其中最后的整数个实测基波周期")
    reading, found, missing = take(source, signal, window, frequency_hz, harmonics=harmonics, cycle_signal=cycle_signal, unit=unit)
    channel = reading["channels"][signal]
    top, count = found["resolved_harmonics"], reading["harmonics"]
    shown = show_to if show_to is not None else min(count, DEFAULT_SHOWN, top)
    if shown > top:
        raise SpectrumError(f"记录点间隔只能分辨到 {top} 次谐波，show_to = {shown} 画不出来：减小 show_to，或减小输出间隔后重跑")
    rms = found["rms"]
    order = sorted(range(2, count + 1), key=lambda h: -rms[h])[:LARGEST]
    largest = [{"order": h, "frequency_hz": h * found["fundamental_hz"], "rms": rms[h],
                "percent_of_fundamental": rms[h] / rms[1] * 100} for h in order]
    same = {"tool": "measure_waveform",
            "arguments": {"path": path, "signals": [signal], "statistic": "thd", "window": list(window),
                          "frequency_hz": frequency_hz, **({"harmonics": harmonics} if harmonics is not None else {}),
                          **({"cycle_signal": cycle_signal} if cycle_signal else {})},
            "value": found["thd"]}
    receipt = {"signal": signal, "cycle_signal": cycle_signal or signal, "frequency_hint_hz": frequency_hz,
               "requested_window_s": list(window), "window_s": reading["window_s"], "cycles": reading["cycles"],
               "measured_hz": reading["measured_hz"], "fundamental_hz": found["fundamental_hz"],
               "fundamental_rms": rms[1], "dc": found["dc"], "harmonics": count, "thd": found["thd"],
               "thd_to_order": channel.get("to_order"), "thd_to_20khz": channel.get("to_20khz"),
               "between_harmonics": channel.get("between_harmonics"), "resolved_harmonics": top,
               "fft_points": found["points"], "shown": shown, "largest": largest, "method": METHOD,
               "same_reading": same, **({"warnings": missing} if missing else {})}
    settings = {"window_s": reading["window_s"], "harmonics": count, "shown": shown, "x_axis": x_axis, "scale": scale,
                **({"y_max": y_max} if y_max is not None else {}), "include_dc": include_dc, "annotate": annotate}
    item = {"signal": signal, "color": BAR_COLOR,
            **({"label": label} if label is not None else {}), **({"unit": unit} if unit is not None else {})}
    try:
        out = waveform_publish.publish(workspace, path, [item], reading["window_s"], name, formats=formats, profile=profile,
                                       style=style,
                                       spectrum={"bytes": table_bytes(rms, found["fundamental_hz"]),
                                                 "settings": settings, "receipt": receipt})
    except waveform_publish.PublishError as exc:
        raise SpectrumError(str(exc)) from None
    shown_label = json.loads(Path(out["project"]).read_text(encoding="utf-8"))["waveform"]["channels"][0]["label"]
    a, b = reading["window_s"]
    out.update(
        thd={"value": found["thd"], "percent": found["thd"] * 100, "harmonics": count, "window_s": [a, b],
             "cycles": reading["cycles"], "fundamental_hz": found["fundamental_hz"], "fundamental_rms": rms[1],
             "to_order": channel.get("to_order"), "to_20khz": channel.get("to_20khz"),
             "between_harmonics": channel.get("between_harmonics")},
        largest=largest, same_reading=same,
        caption=caption(shown_label, reading["cycles"], [a, b], found["thd"], count, found["fundamental_hz"]),
        reopen=f"在编辑器里打开 {Path(out['project']).name}，进“论文插图 → 波形”，导出时勾“仅导出谐波柱状图”即可重出这张图；"
               "改标签、颜色在通道设置里改，显示到几次、横轴、纵轴改 waveform.spectrum。整个文件夹复制到别处也能打开。")
    if missing:
        out["warnings"] = missing
    return out
