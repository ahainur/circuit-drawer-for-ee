"""Key waveforms in the way papers sketch them, with every curve read from a simulation record.

Axes without ticks, names beside the axes, drive and conduction blocks, upright lines at the
switching instants, dimension arrows, several operating points one above the other.  Curves, block
edges, instants, the period and the frequency come from the records.  Text the caller writes (titles,
interval names) is taken as written and listed in the result, so it can be checked by a person.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re

import numpy as np

from . import drawing_style as ds
from .geometry import Box, has_wide, text_size
from .mode_sheet import Sheet, SheetError, caption_text, document

BEFORE, AFTER = .045, .05       # parts of a period shown before its start and after its end
MERGE = .004                    # instants nearer than this part of the period are one
MAX_ROWS, MAX_PANELS, MAX_CURVES, MAX_INSTANTS = 12, 6, 6, 16
GAP = .28                       # cm between axes
SETTLED = .03                   # largest change between two periods, against the curve's own swing
ROUGH = .1                      # ... and the largest with which a period still tells itself from ringing
TOL = .004                      # cm a drawn curve may leave the recorded one


@dataclass
class Record:
    """One operating point: its samples by column name."""
    name: str
    t: np.ndarray
    data: dict[str, np.ndarray]


@dataclass
class Curve:
    signal: str
    column: str
    label: str
    kind: str                    # curve | gate | conduct
    sign: int = 1
    minus: float = 0.0
    above: float | None = None


@dataclass
class Row:
    curves: list[Curve]
    kind: str
    height: float | None = None


@dataclass
class Panel:
    record: Record
    rows: list[Row]
    title: str
    period: float = 0.0
    start: float = 0.0
    instants: list[tuple[float, str]] = field(default_factory=list)      # (part of the period, what happens)
    spans: list[dict] = field(default_factory=list)
    intervals: list[str] = field(default_factory=list)


# ---- reading ---------------------------------------------------------------------------------------------
def crossings(x: np.ndarray, y: np.ndarray, level: float, up: bool) -> np.ndarray:
    i = np.flatnonzero((y[:-1] < level) & (y[1:] >= level) if up else (y[:-1] >= level) & (y[1:] < level))
    return x[i] + (level - y[i]) / (y[i + 1] - y[i]) * (x[i + 1] - x[i])


RING = .6                       # ringing about the middle falls less than this part as deep as the record's own later dips


def rises(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Upward crossings of the middle without the shallow returns that ringing after an edge makes.

    How deep a dip has to be is taken from the later half of the crossings, never from the whole record: a current
    that started from zero and then runs between 1 and 3 A does not come near zero again."""
    level = half(y)
    at = crossings(x, y, level, True)
    if len(at) < 2:
        return at
    first = np.flatnonzero((y[:-1] < level) & (y[1:] >= level)) + 1
    dips = level - np.minimum.reduceat(y[:first[-1]], first[:-1])           # how far it fell between two crossings
    return at[np.r_[True, dips >= RING * np.max(dips[len(dips) // 2:])]]


def half(y: np.ndarray) -> float:
    return (float(np.min(y)) + float(np.max(y))) / 2


def period_of(rec: Record, column: str, sign: int = 1, periods: int = 1) -> tuple[float, float]:
    """(start, length) of the last whole period with room for the drawn periods and their margins.

    Every crossing of the middle may start one.  Where the edges ring, the crossings of the deep dips give a longer
    period; it is taken when it repeats and is as late in the record, or when only it repeats, at least roughly."""
    y = rec.data[column] * sign
    if float(np.max(y)) - float(np.min(y)) <= 0:
        raise SheetError(f"{rec.name}：{column} 在这段记录里没有变化，定不出周期；换一个有开关沿的信号")
    edges = crossings(rec.t, y, half(y), True)
    if len(edges) < 2:
        raise SheetError(f"{rec.name}：{column} 在这段记录里只有 {len(edges)} 个上升沿，不够一个完整周期；把 window 取长")

    def last(at):
        for start, length in zip(at[-2::-1], np.diff(at)[::-1]):
            if start - BEFORE * length >= rec.t[0] and start + (periods + AFTER) * length <= rec.t[-1]:
                return float(start), float(length)
        return None
    short, long = last(edges), last(rises(rec.t, y))
    if short is None and long is None:
        raise SheetError(f"{rec.name}：记录里没有前后都留有余量的 {periods} 个完整周期，把 window 取长")
    if short is None or long is None or short == long:
        return short or long
    off, longer_off = (_change(rec, column, *p) for p in (short, long))
    if longer_off is None or off is None:
        return short
    if off <= SETTLED:
        return long if longer_off <= SETTLED and long[0] + 2 * long[1] >= short[0] else short
    return long if longer_off <= min(ROUGH, off / 2) else short


def _change(rec: Record, column: str, start: float, length: float) -> float | None:
    """How far a period is from the one before, against its own swing; None where the record does not reach back."""
    if start - length < rec.t[0]:
        return None
    grid = np.linspace(0.01, .99, 197)
    now = np.interp(start + grid * length, rec.t, rec.data[column])
    old = np.interp(start + (grid - 1) * length, rec.t, rec.data[column])
    swing = float(np.max(now) - np.min(now))
    # an edge that falls a sample earlier is no drift: compare the bulk of the period
    return float(np.percentile(np.abs(now - old), 90)) / swing if swing > 0 else 0.


def cut(rec: Record, start: float, length: float, periods: int = 1) -> Record:
    """The drawn periods with their margins, time in parts of the period."""
    a, b = np.searchsorted(rec.t, [start - (BEFORE + .01) * length, start + (periods + AFTER + .01) * length])
    a, b = max(a - 1, 0), min(b + 1, len(rec.t))
    return Record(rec.name, (rec.t[a:b] - start) / length, {k: v[a:b] for k, v in rec.data.items()})


def unsettled(rec: Record, start: float, length: float, columns: list[str]) -> list[str]:
    """Channels that still differ from the period before by more than a few per cent of their swing."""
    return [c for c in columns if (_change(rec, c, start, length) or 0) > SETTLED]


def intervals(x: np.ndarray, y: np.ndarray, level: float) -> list[tuple[float, float]]:
    """Where a channel is above a level, in parts of the period."""
    ups, downs = list(crossings(x, y, level, True)), list(crossings(x, y, level, False))
    if y[0] >= level:
        ups.insert(0, float(x[0]))
    if y[-1] >= level:
        downs.append(float(x[-1]))
    return [(float(a), float(b)) for a, b in zip(ups, downs) if b - a > 1e-4]


def level_of(c: Curve, y: np.ndarray) -> float:
    if c.kind == "gate":
        return half(y)
    top = float(np.max(y))
    if c.above is not None:
        return c.above
    if top <= 0:
        raise SheetError(f"{c.signal} 全程没有正电流，画不出导通区间；方向反了就写成 -{c.signal}")
    return .02 * top


def simplified(x: np.ndarray, y: np.ndarray, tol: float) -> tuple[np.ndarray, np.ndarray]:
    """Fewer points, nowhere further than ``tol`` from the recorded line."""
    keep, i, n = [0], 0, len(x)
    while i < n - 1:
        step = 1
        while i + step * 2 < n:
            k = i + step * 2
            if x[k] <= x[i]:
                break
            line = y[i] + (y[k] - y[i]) * (x[i:k + 1] - x[i]) / (x[k] - x[i])
            if float(np.max(np.abs(line - y[i:k + 1]))) > tol:
                break
            step *= 2
        i = min(i + step, n - 1)
        keep.append(i)
    return x[keep], y[keep]


# ---- the plan of the figure --------------------------------------------------------------------------------
def rows_from(raw, resolve) -> list[Row]:
    """The rows a caller asks for, checked; ``resolve(signal)`` gives the column of the record."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ROWS:
        raise SheetError(f"rows 写 1～{MAX_ROWS} 行，每行是 curves、gates 或 conducts 之一")
    out = []
    for i, item in enumerate(raw):
        kinds = [k for k in ("curves", "gates", "conducts") if isinstance(item, dict) and k in item]
        if len(kinds) != 1 or set(item) - {kinds[0], "height"}:
            raise SheetError(f"rows[{i}] 写成 {{\"curves\": [...]}}、{{\"gates\": [...]}} 或 {{\"conducts\": [...]}} 之一，可加 height（倍数）")
        signals = item[kinds[0]]
        if not isinstance(signals, list) or not 1 <= len(signals) <= MAX_CURVES:
            raise SheetError(f"rows[{i}].{kinds[0]} 写 1～{MAX_CURVES} 个信号")
        curves = []
        for j, c in enumerate(signals):
            c = {"signal": c} if isinstance(c, str) else c
            where = f"rows[{i}].{kinds[0]}[{j}]"
            if not isinstance(c, dict) or not isinstance(c.get("signal"), str) or set(c) - {"signal", "label", "minus", "above"}:
                raise SheetError(f"{where} 写成信号名，或 {{\"signal\", \"label\", \"minus\", \"above\"}}")
            name = c["signal"].strip()
            for key in ("minus", "above"):
                if key in c and (type(c[key]) not in (int, float) or not math.isfinite(c[key])):
                    raise SheetError(f"{where}.{key} 须为数")
            label = c.get("label") or _label(name)
            label = caption_text(label, f"{where}.label", 60)
            curves.append(Curve(name, resolve(name), label, {"curves": "curve", "gates": "gate", "conducts": "conduct"}[kinds[0]],
                                -1 if name.startswith("-") else 1, float(c.get("minus", 0)), c.get("above")))
        height = item.get("height")
        if height is not None and (type(height) not in (int, float) or not .3 <= height <= 4):
            raise SheetError(f"rows[{i}].height 是行高的倍数，0.3～4")
        out.append(Row(curves, curves[0].kind, height))
    return out


def _label(signal: str) -> str:
    """i_Lr_A -> $i_{\\mathrm{Lr}}$, gate_S1_1 -> $S_{1}$."""
    name = signal.lstrip("-")
    if m := re.fullmatch(r"gate_([A-Za-z]+)_?(\w*?)(?:_1)?", name):
        return rf"${m[1]}_{{{m[2]}}}$" if m[2] else rf"${m[1]}$"
    if m := re.fullmatch(r"([a-zA-Z])_(\w+?)(?:_[AVW])?", name):
        return rf"${'-' if signal.startswith('-') else ''}{m[1]}_{{\mathrm{{{m[2].replace('_', '')}}}}}$"
    return name.replace("_", r"\_")


def find_instants(rec: Record, rows: list[Row]) -> list[tuple[float, str]]:
    """Every switching edge and every start or end of conduction inside the period."""
    found: list[tuple[float, str]] = []
    for row in rows:
        for c in row.curves:
            if c.kind == "curve":
                continue
            y = rec.data[c.column] * c.sign
            for a, b in intervals(rec.t, y, level_of(c, y)):
                for x, word in ((a, "开通" if c.kind == "gate" else "开始导通"), (b, "关断" if c.kind == "gate" else "停止导通")):
                    if -BEFORE < x < 1 + AFTER and rec.t[0] < x < rec.t[-1]:
                        found.append((x, f"{c.signal} {word}"))
    found.sort()
    out: list[tuple[float, str]] = []
    for x, what in found:
        if out and x - out[-1][0] < MERGE:
            out[-1] = (out[-1][0], out[-1][1] + "，" + what)
        else:
            out.append((x, what))
    # one period: what comes back a period later has its name already
    return [i for i in out if i[0] < out[0][0] + 1 - MERGE]


def chosen_instants(rec: Record, wanted: list, resolve) -> list[tuple[float, str]]:
    out = []
    for i, item in enumerate(wanted):
        if not isinstance(item, dict) or set(item) - {"signal", "edge", "level", "nth"} or not isinstance(item.get("signal"), str):
            raise SheetError(f"instants[{i}] 写成 {{\"signal\", \"edge\": rise | fall, \"level\"（缺省取一半）, \"nth\"（缺省 1）}}")
        edge = item.get("edge", "rise")
        if edge not in ("rise", "fall"):
            raise SheetError(f"instants[{i}].edge 只能是 rise 或 fall")
        name = item["signal"]
        y = rec.data[resolve(name)] * (-1 if name.startswith("-") else 1)
        level = item.get("level")
        spots = [x for x in crossings(rec.t, y, half(y) if level is None else float(level), edge == "rise") if -BEFORE < x < 1 + AFTER]
        nth = item.get("nth", 1)
        if type(nth) is not int or not 1 <= nth <= len(spots):
            raise SheetError(f"{rec.name}：instants[{i}] 要 {name} 第 {nth} 次{'上升' if edge == 'rise' else '下降'}，这个周期里只有 {len(spots)} 次")
        out.append((float(spots[nth - 1]), f"{name} {'上升' if edge == 'rise' else '下降'}"
                    + (f"过 {level:g}" if level is not None else "")))
    return sorted(out)


# ---- drawing -----------------------------------------------------------------------------------------------
def draw(panels: list[Panel], style: dict, *, lang: str = "en", mark: str = "") -> Sheet:
    """The figure; ``mark`` is printed under it (the word on records that no acceptance rests on)."""
    w = style["waves"]
    unit, pt = ds.WIDTH[style["text"]["family"]], style["text"]["size_pt"]
    notes: list[str] = []
    ink = ds.tikz_ink
    columns = min(w["columns"], len(panels))
    line_h = pt * .0353 * 1.2
    size = lambda t: (text_size(t, pt)[0] * unit * (1.08 if "bold" in w["label_style"] else 1), text_size(t, pt)[1])
    left_label = w["label"] == "left"
    curves = [c for p in panels for r in p.rows for c in r.curves]
    boxed = {"gate": w["gates"], "conduct": w["conduction"]}
    outside = [c for c in curves if c.kind == "curve" or boxed[c.kind] == "line"]
    wide = max([size(c.label)[0] for c in (curves if left_label else [c for c in outside if c.kind != "curve"])], default=0)
    boxed_names = 2 * TAG_X if w["label_fill"] else 0
    label_w = max(wide, .55 if w["label_sample"] else 0) + .3 + boxed_names
    right_w = .3 if left_label else max([size(c.label)[0] for c in curves if c.kind == "curve"], default=0) + .35 + boxed_names
    gap = .5
    each = (w["width_cm"] - gap * (columns - 1)) / columns
    plot = each - label_w - right_w
    if plot < 2:
        raise SheetError(f"图宽 {w['width_cm']:g} cm 分 {columns} 列后，每个工况的曲线只剩 {max(plot, 0):.1f} cm 宽；把 waves.width_cm 加大或 columns 减小")
    span = w["periods"] + BEFORE + AFTER
    ranges = _ranges(panels)
    color_of, dash_of = _looks(panels, w)
    out: list[str] = []
    boxes: list[Box] = []
    evidence_panels = []
    traced: list[dict] = []
    top = 0.0
    for first in range(0, len(panels), columns):
        group = panels[first:first + columns]
        lows = []
        for k, p in enumerate(group):
            x0 = k * (each + gap) + label_w
            tex, low, record = _panel(p, first + k, x0, top, plot, each, label_w, right_w, span, style, ranges, color_of, dash_of,
                                      unit, line_h, size, notes, lang)
            out.append(tex)
            lows.append(low)
            traced += record.pop("trace")
            evidence_panels.append(record)
        top = min(lows) - (.12 if w["panel_fills"] else .45)
    boxes.append(Box(0, top, w["width_cm"], 0))
    if mark:
        out.append(rf"\node[anchor=north east,inner sep=0pt] at ({w['width_cm']:.3f},{top - .05:.3f}) {{{mark}}};" + "\n")
    body = "\\begin{tikzpicture}[x=1cm,y=1cm]\n" + "".join(out) + "\\end{tikzpicture}\n"
    texts = [c.label for c in curves] + [p.title for p in panels] + [t for p in panels for t in p.intervals] + \
            [str(s.get("text", "")) for p in panels for s in p.spans]
    said = sorted({t for t in texts if re.search(r"\d", re.sub(r"_\{?[^}$]*\}?|t_\d+", "", t))})
    evidence = {"figure": "waves", "panels": evidence_panels,
                "vertical_scale": {"、".join(sorted(k)): {"per_cm": round(1 / v[2], 6), "zero_on_axis": v[3]} for k, v in ranges.items()},
                **({"written_numbers": said} if said else {})}
    return Sheet(document(body, style, cjk=any(has_wide(t) for t in [*texts, mark])), evidence, notes, {"curves": traced})


def _ranges(panels: list[Panel]) -> dict:
    """{signals of an analog row: (low, high, cm per unit, zero on the axis)}: one scale wherever they are drawn."""
    out: dict = {}
    for p in panels:
        for r in p.rows:
            if r.kind != "curve":
                continue
            key = frozenset(c.signal for c in r.curves)
            lows, highs = [], []
            for c in r.curves:
                y = p.record.data[c.column] * c.sign - c.minus
                lows.append(float(np.min(y)))
                highs.append(float(np.max(y)))
            old = out.get(key)
            low, high = min(lows + ([old[0]] if old else [])), max(highs + ([old[1]] if old else []))
            out[key] = (low, high)
    done = {}
    for key, (low, high) in out.items():
        reach = max(abs(low), abs(high)) or 1.0
        zero = not (low > .55 * high > 0 or high < .55 * low < 0)
        if zero:
            low, high = min(low, 0.0), max(high, 0.0)
        if high - low < 1e-9 * reach:
            high = low + reach
        done[key] = (low, high, 0.0, zero)
    return done


def _looks(panels, w):
    """Colour and line style per signal; the same signal looks the same in every panel."""
    color, dash = {}, {}
    n = {"curve": 0, "gate": 0, "conduct": 0}
    for p in panels:
        for r in p.rows:
            for c in r.curves:
                if (c.kind, c.signal) in color:
                    continue
                inks = w["colors"] if c.kind == "curve" else w["gate_colors"]
                color[c.kind, c.signal] = inks[n[c.kind] % len(inks)]
                dash[c.kind, c.signal] = w["dashes"][n[c.kind] % len(w["dashes"])] if c.kind == "curve" else "solid"
                n[c.kind] += 1
    return color, dash


def _split_rows(rows: list[Row], rec: Record, w: dict) -> list[Row]:
    """Blocks that overlap in time cannot share an axis; signals drawn as plain lines never do."""
    out = []
    for r in rows:
        if r.kind == "curve" or len(r.curves) == 1:
            out.append(r)
            continue
        lanes: list[tuple[list[Curve], list[tuple[float, float]]]] = []
        for c in r.curves:
            y = rec.data[c.column] * c.sign
            mine = intervals(rec.t, y, level_of(c, y))
            for lane, busy in lanes:
                if w["gates" if r.kind == "gate" else "conduction"] != "line" and sum(max(0, min(b, d) - max(a, e)) for a, b in mine for e, d in busy) < .02:
                    lane.append(c)
                    busy += mine
                    break
            else:
                lanes.append(([c], list(mine)))
        out += [Row(lane, r.kind, r.height) for lane, _ in lanes]
    return out


def _panel(p: Panel, index: int, x0: float, top: float, plot: float, each: float, label_w: float, right_w: float, span: float, style,
           ranges, color_of, dash_of, unit, line_h, size, notes, lang) -> tuple[str, float, dict]:
    w, pt = style["waves"], style["text"]["size_pt"]
    ink = ds.tikz_ink
    rec = p.record
    end = w["periods"] + AFTER
    X = lambda v: x0 + (v + BEFORE) / span * plot
    left, right = X(-BEFORE), X(end)
    axis = f"color={ink(w['axis_color'])},line width={w['axis_pt']:g}pt"
    arrow = ",-{" + ds.head(w["axis_head"], 3 + 2.2 * w["axis_pt"]) + "}" if w["axis_head"] else ""
    framed, beyond = w["ground"], .18
    if framed:          # the axes end at the frame
        arrow, beyond = "", 0.0
        rim, axis = axis, f"color={ink(w['axis_color'])},line width={w['axis_pt'] * .6:g}pt"
    under, mid, over = "", "", ""
    shown = [i for i in p.instants if -BEFORE <= i[0] <= end]
    names = [f"$t_{{{k}}}$" for k in range(len(shown))]
    y = top
    tag = p.title
    pad = .1 if w["panel_fills"] else 0.0
    y -= pad
    if tag:
        y -= line_h + .16
    title_y = y
    bar = p.intervals and (w["interval_bar"] or w["interval_titles"])
    if bar:
        y -= line_h + .2
    bar_y = y
    if w["instant_label"] == "above" and shown:
        y -= line_h + .08
    label_top = y
    y -= .12
    plot_top = y
    rows = _split_rows(p.rows, rec, w)
    marks, levels = [], []
    traced: list[dict] = []
    for r in rows:
        height = w["row_cm"] * (r.height or (1 if r.kind == "curve" else max(.42, .55 / w["row_cm"])))
        base, roof = y - height, y
        if r.kind == "curve":
            key = frozenset(c.signal for c in r.curves)
            low, high, _, zero = ranges[key]
            k = (height - .12) / (high - low)
            ranges[key] = (low, high, k, zero)
            at = lambda v: base + (v - low) * k
            axis_y = at(0.0) if zero else base - .02
            levels.append(axis_y)
            mid += rf"\draw[{axis}{arrow}] ({left:.3f},{axis_y:.3f}) -- ({right + beyond:.3f},{axis_y:.3f});" + "\n"
            if not zero:
                # the axis does not start at zero: two strokes across the upright axis say so
                for d in (0, .05):
                    over += rf"\draw[{axis}] ({left - .07:.3f},{base + .06 + d:.3f}) -- ({left + .07:.3f},{base + .11 + d:.3f});" + "\n"
            ends = []
            for c in r.curves:
                v = rec.data[c.column] * c.sign - c.minus
                m = (rec.t >= -BEFORE) & (rec.t <= end)
                whole = X(0) + rec.t[m] / span * plot, base + (v[m] - low) * k
                xs, ys = simplified(*whole, TOL)
                points = " -- ".join(f"({a:.3f},{b:.3f})" for a, b in zip(xs, ys))
                traced.append({"panel": p.title or rec.name, "signal": c.signal, "x": whole[0], "y": whole[1],
                               "points": (np.round(xs, 3), np.round(ys, 3))})
                color = ink(color_of[c.kind, c.signal])
                if w["fill_under"]:
                    under += rf"\fill[fill={color},opacity={w['fill_under']:g}] ({xs[0]:.3f},{axis_y:.3f}) -- {points} -- ({xs[-1]:.3f},{axis_y:.3f}) -- cycle;" + "\n"
                over += rf"\draw[color={color},line width={w['curve_pt']:g}pt,line join=round,{ds.dash(dash_of[c.kind, c.signal], w['curve_pt'])}] {points};" + "\n"
                ends.append((float(ys[-1]), c))
            over += _curve_names(r, ends, w, left, right, base, roof, line_h, size, color_of, dash_of)
        else:
            look = w["gates"] if r.kind == "gate" else w["conduction"]
            axis_y, h = base, height - .1
            levels.append(axis_y)
            mid += rf"\draw[{axis}{arrow}] ({left:.3f},{axis_y:.3f}) -- ({right + beyond:.3f},{axis_y:.3f});" + "\n"
            for c in r.curves:
                v = rec.data[c.column] * c.sign
                spans = [(max(a, -BEFORE), min(b, end)) for a, b in intervals(rec.t, v, level_of(c, v))]
                spans = [(a, b) for a, b in spans if b > a]
                color = ink(color_of[c.kind, c.signal])
                dash = ds.dash(w["conduction_dash"], w["curve_pt"]) if r.kind == "conduct" else ""
                pen = f"color={color},line width={w['curve_pt']:g}pt,{dash}"
                if look == "line":
                    path, at_x = f"({left:.3f},{axis_y + (h if spans and spans[0][0] <= -BEFORE + 1e-6 else 0):.3f})", left
                    for a, b in spans:
                        if a > -BEFORE + 1e-6:
                            path += f" -- ({X(a):.3f},{axis_y:.3f}) -- ({X(a):.3f},{axis_y + h:.3f})"
                        path += f" -- ({X(b):.3f},{axis_y + h:.3f})" + (f" -- ({X(b):.3f},{axis_y:.3f})" if b < end - 1e-6 else "")
                    if not spans or spans[-1][1] < end - 1e-6:
                        path += f" -- ({right:.3f},{axis_y:.3f})"
                    over += rf"\draw[{pen}] {path};" + "\n"
                    continue
                long = max(spans, key=lambda s: round(s[1] - s[0], 3), default=None)      # the first of equal ones
                for a, b in spans:
                    xa, xb = X(a), X(b)
                    if look == "filled":
                        over += rf"\fill[fill={color}] ({xa:.3f},{axis_y:.3f}) rectangle ({xb:.3f},{axis_y + h:.3f});" + "\n"
                    else:
                        sides = [f"({xa:.3f},{axis_y:.3f}) -- " if a > -BEFORE + 1e-6 else "", f"({xa:.3f},{axis_y + h:.3f}) -- ({xb:.3f},{axis_y + h:.3f})",
                                 f" -- ({xb:.3f},{axis_y:.3f})" if b < end - 1e-6 else ""]
                        over += rf"\draw[{pen}] {''.join(sides)};" + "\n"
                    if (a, b) == long and size(c.label)[0] + .1 < xb - xa:
                        text = _on(color_of[c.kind, c.signal]) if look == "filled" else ("black" if not w["label_colored"] else color)
                        over += rf"\node[inner sep=0pt,text={text}] at ({(xa + xb) / 2:.3f},{axis_y + h / 2:.3f}) {{{ds.lettered(c.label, w['label_style'])}}};" + "\n"
                    elif (a, b) == long:
                        marks.append(c.signal)
            if look == "line" or (left_label_needed := [c for c in r.curves if c.signal in marks]):
                left_named = r.curves if look == "line" else left_label_needed
                text = ", ".join(ds.lettered(c.label, w["label_style"]) for c in left_named)
                over += rf"\node[inner sep=0pt,anchor=east] at ({left - .16:.3f},{axis_y + h / 2:.3f}) {{{text}}};" + "\n"
        y = base - GAP
    low = y + GAP - .02
    if framed:
        floor, lines = low - .04, ""
        if w["grid_color"]:
            upright = [k / 4 for k in range(int(-BEFORE * 4) - 1, int(end * 4) + 2) if -BEFORE < k / 4 < end]
            lines = "".join(rf"\draw[color={ink(w['grid_color'])},line width=.35pt] ({X(k):.3f},{floor:.3f}) -- ({X(k):.3f},{plot_top + .06:.3f});" + "\n" for k in upright)
        ground = rf"({left:.3f},{floor:.3f}) rectangle ({right:.3f},{plot_top + .06:.3f});" + "\n"
        under = rf"\fill[fill={ink(framed)}] {ground}{lines}" + under
        mid += rf"\draw[{rim}] {ground}"
    elif w["upright_axis"]:
        mid += rf"\draw[{axis}{arrow}] ({left:.3f},{low:.3f}) -- ({left:.3f},{plot_top + .14:.3f});" + "\n"
    for at in levels if w["time_name"] == "every" else levels[-1:] if w["time_name"] else ():
        over += rf"\node[inner sep=0pt,anchor=north,text={ink(w['axis_color'])}] at ({right + .12:.3f},{at - .1:.3f}) {{$t$}};" + "\n"
    # intervals and instants
    edges = [i[0] for i in shown]
    if w["interval_fills"] and len(edges) > 1:
        for k, (a, b) in enumerate(zip(edges, edges[1:])):
            under = rf"\fill[fill={ink(w['interval_fills'][k % len(w['interval_fills'])])}] ({X(a):.3f},{low:.3f}) rectangle ({X(b):.3f},{plot_top:.3f});" + "\n" + under
    if w["instant_color"]:
        for x in edges:
            under += (rf"\draw[color={ink(w['instant_color'])},line width={w['instant_pt']:g}pt,{ds.dash(w['instant_dash'], w['instant_pt'])}] "
                      rf"({X(x):.3f},{low:.3f}) -- ({X(x):.3f},{(bar_y if bar else plot_top) + (0 if bar else .08):.3f});" + "\n")
    bottom, printed = low, []
    if w["instant_label"] and shown:
        above = w["instant_label"] == "above"
        placed = _fan([X(x) for x in edges], [text_size(n, pt)[0] * unit + .07 for n in names])
        edge = label_top if above else low
        for x, to, n in zip(edges, placed, names):
            d = 1 if above else -1
            if abs(to - X(x)) > .02:
                over += rf"\draw[black!45,line width=.35pt] ({X(x):.3f},{edge:.3f}) -- ({to:.3f},{edge + d * .12:.3f});" + "\n"
            anchor = "south" if above else "north"
            over += rf"\node[inner sep=0pt,anchor={anchor},text={ink(w['instant_label_color'])}] at ({to:.3f},{edge + d * .18:.3f}) {{{n}}};" + "\n"
        if not above:
            bottom = low - .18 - line_h
            printed = [(to, text_size(n, pt)[0] * unit / 2 + .03) for to, n in zip(placed, names)]
    if bar:
        over += _interval_bar(p, edges, X, bar_y, w, ink, size, notes, line_h)
    # dimension arrows: named spans, then the period
    if w["dimension_color"]:
        dims = [(s["a"], s["b"], s["text"]) for s in p.spans] + ([(0.0, 1.0, "$T_{\\mathrm{s}}$")] if not p.spans else [])
        lanes: list[float] = []
        names_end = bottom
        for a, b, text in sorted(dims, key=lambda d: d[0]):
            lane = next((i for i, end in enumerate(lanes) if a >= end - 1e-6), None)
            if lane is None:
                lanes.append(b)
                lane = len(lanes) - 1
            lanes[lane] = b
            yy = bottom - .18 - line_h - lane * (line_h + .2)
            tip = ds.head(w["axis_head"] or "triangle", 4.5)
            over += (rf"\draw[color={ink(w['dimension_color'])},line width=.6pt,{{{tip}}}-{{{tip}}}] ({X(a):.3f},{yy:.3f}) -- ({X(b):.3f},{yy:.3f});" + "\n"
                     rf"\node[inner sep=1pt,anchor=south,text={ink(w['dimension_color'])}] at ({(X(a) + X(b)) / 2:.3f},{yy:.3f}) {{{text}}};" + "\n")
            for x in (a, b):
                start = names_end if any(abs(X(x) - at) < half for at, half in printed) else low     # not through a t0
                over += rf"\draw[color={ink(w['dimension_color'])},line width=.35pt] ({X(x):.3f},{start:.3f}) -- ({X(x):.3f},{yy - .06:.3f});" + "\n"
        if lanes:
            bottom -= .24 + line_h + (len(lanes) - 1) * (line_h + .2)
    bottom -= pad
    head = ""
    x_left, x_right = x0 - label_w, x0 - label_w + each
    if w["panel_fills"]:
        head += rf"\fill[fill={ink(w['panel_fills'][index % len(w['panel_fills'])])}] ({x_left:.3f},{bottom:.3f}) rectangle ({x_right:.3f},{top:.3f});" + "\n"
    if tag:
        fill = f"fill={ink(w['panel_tag'])}," if w["panel_tag"] else ""
        if w["panel_tag"]:
            over += rf"\node[{fill}anchor=north east,inner xsep=3pt,inner ysep=2pt] at ({x_right:.3f},{top:.3f}) {{{tag}}};" + "\n"
        else:
            over += rf"\node[inner sep=0pt,anchor=south] at ({(left + right) / 2:.3f},{title_y + .06:.3f}) {{{ds.lettered(tag, 'bold')}}};" + "\n"
    if marks:
        notes.append(f"{p.title or rec.name}：{'、'.join(marks)} 的方块太窄，名称写在轴左边")
    record = {"record": rec.name, "title": p.title, "period_s": p.period, "frequency_hz": 1 / p.period, "from_s": p.start,
              "instants": [{"name": f"t{k}", "at_s": p.start + x * p.period, "what": what} for k, (x, what) in enumerate(shown)],
              "signals": sorted({c.signal for r in p.rows for c in r.curves}),
              **({"subtracted": less} if (less := {c.signal: c.minus for r in p.rows for c in r.curves if c.minus}) else {}),
              "blocks": {c.signal: [[round((a) * p.period, 12), round(b * p.period, 12)] for a, b in
                                    intervals(rec.t, rec.data[c.column] * c.sign, level_of(c, rec.data[c.column] * c.sign))]
                         for r in p.rows for c in r.curves if c.kind != "curve"},
              "trace": traced}
    return head + under + mid + over, bottom, record


TAG_X = .07       # cm between a name and the edge of its small box


def _on(color: str) -> str:
    """Lettering that can be read on a filled block."""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return "white" if .299 * r + .587 * g + .114 * b < 140 else "black"


def _curve_names(r: Row, ends, w, left, right, base, roof, line_h, size, color_of, dash_of) -> str:
    out = ""
    ink = ds.tikz_ink
    sample = w["label_sample"] and w["label"] == "left"
    step = line_h + (.16 if sample else .04) + (.1 if w["label_fill"] else 0)
    if w["label"] == "left":
        # in the order of the curves, as a block in the middle of the row
        top = (base + roof) / 2 + step * (len(r.curves) - 1) / 2
        spots = [(top - i * step, c) for i, c in enumerate(r.curves)]
    else:
        spots = []
        for y, c in sorted(ends, key=lambda e: -e[0]):
            y = min(y, spots[-1][0] - step) if spots else min(y, roof)
            spots.append((y, c))
    for y, c in spots:
        color = ink(color_of[c.kind, c.signal])
        text = color if w["label_colored"] else "black"
        name = ds.lettered(c.label, w["label_style"])
        room = "inner sep=0pt"
        if w["label_fill"]:
            room = (f"inner xsep={TAG_X * 28.45:.2f}pt,inner ysep=1.2pt,fill={ink(w['label_fill'])},draw={ink(w['label_border']) if w['label_border'] else color},"
                    f"line width=.5pt,rounded corners={w['label_corner_mm']:g}mm")
        if w["label"] == "left":
            width = max(size(c.label)[0], .5 if sample else 0)
            x = left - .16 - width / 2
            out += rf"\node[{room},text={text}] at ({x - (TAG_X if w['label_fill'] else 0):.3f},{y + (.05 if sample else 0):.3f}) {{{name}}};" + "\n"
            if sample:
                yy = y - line_h / 2 - .02
                out += (rf"\draw[color={color},line width={w['curve_pt']:g}pt,{ds.dash(dash_of[c.kind, c.signal], w['curve_pt'])}] "
                        rf"({x - .25:.3f},{yy:.3f}) -- ({x + .25:.3f},{yy:.3f});" + "\n")
        else:
            out += rf"\node[{room},anchor=west,text={text}] at ({right + .28:.3f},{y:.3f}) {{{name}}};" + "\n"
    return out


def _fan(at: list[float], widths: list[float]) -> list[float]:
    """Places for names above narrow instants: as near as they fit, in order."""
    n = len(at)
    out = list(at)
    for _ in range(200):
        moved = False
        for i in range(n - 1):
            need = (widths[i] + widths[i + 1]) / 2
            lack = need - (out[i + 1] - out[i])
            if lack > 1e-4:
                out[i] -= lack / 2
                out[i + 1] += lack / 2
                moved = True
        if not moved:
            break
    return out


def _interval_bar(p: Panel, edges, X, y, w, ink, size, notes, line_h) -> str:
    out = ""
    if len(p.intervals) != len(edges) - 1:
        raise SheetError(f"{p.title or p.record.name}：intervals 给了 {len(p.intervals)} 个名称，图上 {len(edges)} 个时刻之间有 {max(len(edges) - 1, 0)} 段")
    color = ink(w["instant_label_color"] if w["interval_bar"] else "#000000")
    if w["interval_bar"]:
        out += rf"\draw[color={color},line width=.7pt] ({X(edges[0]):.3f},{y:.3f}) -- ({X(edges[-1]):.3f},{y:.3f});" + "\n"
        for x in edges:
            out += rf"\fill[fill={color}] ({X(x):.3f},{y:.3f}) +(0,.06) -- +(.06,0) -- +(0,-.06) -- +(-.06,0) -- cycle;" + "\n"
    crowded = []
    for a, b, text in zip(edges, edges[1:], p.intervals):
        if size(text)[0] > X(b) - X(a) - .04:
            crowded.append(text)
            continue
        out += rf"\node[inner sep=0pt,anchor=south] at ({(X(a) + X(b)) / 2:.3f},{y + .08:.3f}) {{{ds.lettered(text, w['label_style'])}}};" + "\n"
    if crowded:
        notes.append(f"{'、'.join(crowded)} 这几段太窄，区间名没有写上")
    return out
