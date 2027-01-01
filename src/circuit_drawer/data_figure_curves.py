"""Data figures on paper axes: a reading over any quantity (``curves``) and its spread (``histogram``).

``prepare`` turns the checked figure and its tables into printed geometry in centimetres; ``tex`` writes it.  What a
point is, is decided in one place (``points``): a missing value breaks the line, it is never joined over.
"""
from __future__ import annotations

import math
import statistics

from . import chart_draw as cd
from . import chart_look
from .chart_draw import ChartError
from .data_table import ABSENT, UNCONFIRMED, Table, distinct, factor, same, unit_parts

MAX_SERIES = 6
MARKS = ("line", "points", "line+points", "step", "stem")
MANY = 40                       # from here on the points of a line are not signed one by one
MAX_SIGNS = 3000                # signs in a figure; more is a cloud nobody can read and a slow page
PANEL_GAP_CM = .3               # as between the rows of a time plot
SINGLE_RATIO, SINGLE_CM = .42, (3., 5.)         # height of a lone panel: share of the column, and its bounds
STACKED_CM = 2.5
HEIGHTS = (1.5, 14.)
RIGHT_CM, TOP_CM = .3, .12
NAME_GAP_CM = .15               # between two names above the plot
ASIDE_CM = .25                  # a name pushed further than this from its line no longer reads as its name
OPEN_TEXT = ("open: not confirmed", "空心：待确认")
MOST_TAGS = 4                   # more names than this stand above the plot, not in it
TAG_NEAR_CM = 1.                # a name further than this from its curve is no longer beside it
TAG_CLEAR_CM = .05


# ---------------------------------------------------------------- values
def auto_unit(declared: str | None, values) -> str:
    """A unit in which the largest value has a readable size: 40000 Hz is printed as 40 kHz."""
    if not declared or declared in ("1", "%"):
        return declared or ""
    size, base = unit_parts(declared)
    top = max((abs(v) for v in values if v is not None), default=0.) * size
    if base not in ("V", "A", "W", "Hz", "s", "F", "H", "J", "Ω") or not top:
        return declared
    for prefix, k in (("M", 1e6), ("k", 1e3), ("", 1.), ("m", 1e-3), ("µ", 1e-6), ("n", 1e-9), ("p", 1e-12)):
        # 1200 V stays in volts and 0.12 A in amperes: people change the prefix later than the arithmetic does
        if top >= k * (10 if k > 1 else .1 if k == 1 else 1):
            return prefix + base
    return declared


def unit_of(axis: dict, declared: str | None, values) -> str:
    """The unit an axis is printed in.  The caller's own numbers on it (a range, a line, a limit) are in the unit the
    caller names, or in the file's when none is named: then the program does not pick another one."""
    if "unit" in axis:
        return axis["unit"]
    if axis.get("scale") == "log" or any(axis.get(k) for k in ("range", "ticks", "lines", "bands", "limit")):
        return declared or ""
    return auto_unit(declared, values)


def conversion(axis: dict, table: Table, column: str, unit: str, what: str) -> float:
    """The number a column is multiplied by.  A unit that does not measure the same thing is refused, not printed."""
    have = table.units.get(column)
    natural = factor(have, unit)
    given = axis.get("factor")
    if natural is None:
        raise ChartError(f"{what}：列 {column} 的单位是 {have}，不能标成 {unit or '无单位'}")
    if given is None:
        if have is None and unit_parts(unit)[0] != 1:
            # 0.97 printed as "0.97 %", 2e-4 as "0.0002 µH": the file cannot say, so the caller must
            raise ChartError(f"{what}：文件没写列 {column} 的单位，标成 {unit} 时要写 factor（乘多少才是 {unit}；已经是 {unit} 就写 1）")
        return natural
    if have is not None and not math.isclose(given, natural, rel_tol=1e-9):
        raise ChartError(f"{what}：列 {column} 的单位是 {have}，标成 {unit or '无单位'} 应乘 {natural:g}，factor 写了 {given:g}")
    return given


def points(table: Table, rows, x_column: str, y_column: str, kx: float, ky: float, *, unconfirmed: bool) -> dict:
    """The values of one series, ordered by x: [{x, y, open, row}], y None where a value may not be drawn."""
    xs, ys = table.numbers(x_column), table.numbers(y_column)
    out, left_out = [], []
    for i in rows:
        flags = [f for f in (table.flag(x_column, i), table.flag(y_column, i)) if f]
        if any(state == ABSENT for state, _ in flags):
            continue
        waits = bool(flags) and all(state == UNCONFIRMED for state, _ in flags)
        gone = xs[i] is None or ys[i] is None or bool(flags) and not (waits and unconfirmed)
        if gone:
            left_out.append({"row": table.rows[i], "state": UNCONFIRMED if waits else "missing", "reason": flags[0][1] if flags else ""})
        if xs[i] is not None:
            out.append({"x": xs[i] * kx, "y": None if gone else ys[i] * ky, "open": waits, "row": table.rows[i]})
    return {"points": out, "left_out": left_out}


def in_order(found: list[dict], name: str) -> list[dict]:
    """Points along x.  Two different values at one x are two operating points in one line: the caller has to say which."""
    found = sorted(found, key=lambda p: p["x"])
    out = []
    for p in found:
        if out and same(out[-1]["x"], p["x"]):
            last = out[-1]
            if last["y"] is not None and p["y"] is not None:
                # c: the colour of a dot (data_figure_3d), a reading as well
                if not all(math.isclose(last[k], p[k], rel_tol=1e-12) for k in ("y", "c") if k in p):
                    said = "，".join(f"{o['row']}：{o['y']:.6g}" + (f"、颜色 {o['c']:.6g}" if "c" in o else "") for o in (last, p))
                    raise ChartError(f"曲线“{name}”在横轴 {p['x']:g} 处有两个不同的值（{said}），"
                                     "说明还有别的条件在变：用 where 选定一组，或用 by 按那个条件分成几条；只想看散点时 mark 写 points")
                continue
            if p["y"] is not None:
                out[-1] = p
            continue
        out.append(p)
    return out


# ---------------------------------------------------------------- the figure
def gather(figure: dict, files) -> tuple[dict, dict[str, Table]]:
    return figure, files.tables()


def prepare(figure: dict, tables: dict[str, Table], prof, preset, look: dict) -> dict:
    return (_histogram if figure["kind"] == "histogram" else _curves)(figure, tables, prof, preset, look["plot"])


def _series_of(panel: dict, figure: dict, tables: dict[str, Table], where: str) -> list[dict]:
    """The lines a panel asks for: one per entry, or one per value of ``by``."""
    out = []
    for k, item in enumerate(panel["series"]):
        at = f"{where}.series[{k}]"
        table = tables[_source(item, tables, at)]
        column = table.find(item["column"])
        base = {"item": item, "at": at, "table": table, "source": _source(item, tables, at), "column": column,
                "x_column": table.find(item.get("x", figure["x"].get("column")))}
        rows = table.match(item.get("where"))
        if "by" not in item:
            out.append({**base, "rows": rows, "label": item.get("label", default_label(table, column))})
            continue
        by = table.find(item["by"])
        values = distinct([table.columns[by][i] for i in rows])
        if len(values) > MAX_SERIES:
            raise ChartError(f"{at}：{item['by']} 有 {len(values)} 个值，一格最多画 {MAX_SERIES} 条；用 where 选几个，或分成几格")
        unit = auto_unit(table.units.get(by), [v for v in values if not isinstance(v, str)])
        k_by = factor(table.units.get(by), unit) or 1.
        for v in values:
            text = v if isinstance(v, str) else f"{v * k_by:.6g}"
            pattern = item.get("label") or f"{default_label(table, by)} = {{}}" + (f" {unit}" if unit not in ("", "1") else "")
            if "{}" not in pattern:
                raise ChartError(f"{at}.label 要留 {{}} 放 {item['by']} 的值，如 \"V_in = {{}} V\"")
            if "by_factor" in item and not isinstance(v, str):
                text = f"{v * item['by_factor']:.6g}"
            keep = [i for i in rows if table.columns[by][i] is not None
                    and (table.columns[by][i] == v if isinstance(v, str) else same(table.columns[by][i], v))]
            out.append({**base, "rows": keep, "label": pattern.replace("{}", text), "by": by, "by_value": v})
    return out


def _source(item: dict, tables: dict, at: str) -> str:
    name = item.get("data")
    if name is None:
        if len(tables) > 1:
            raise ChartError(f"{at}：data 里有 {len(tables)} 份数据，写明 data 用哪一份：{'、'.join(tables)}")
        return next(iter(tables))
    if name not in tables:
        raise ChartError(f"{at}.data 写的 {name} 不在 data 里；有 {'、'.join(tables)}")
    return name


#: axis names of the columns the program itself writes; a caller's own label always wins
LABELS = {"mean_v": "Output voltage", "ripple_v": "Output ripple", "ripple_pct": "Output ripple", "overshoot_pct": "Overshoot",
          "error_pct": "Voltage error", "efficiency_pct": "Efficiency", "loss_pct": "Loss share",
          "magnetic_volume_cm3": "Magnetics volume", "input_voltage": "V_in", "output_voltage": "V_o", "output_current": "I_o",
          "storage_voltage": "V_C", "time_s": "Time"}


def default_label(table: Table, column: str) -> str:
    if column in LABELS:
        return LABELS[column]
    if table.origin["kind"] in ("csv", "record"):
        from .waveforms import column_defaults
        return column_defaults(column)["label"]
    if table.origin["kind"] == "parameter-search" and "." in column:
        part, last = column.split(".")[-2:]
        return part if last in ("value", "dc") else f"{part} {last.replace('_', ' ')}"
    return column


def _axis_scale(axis: dict, values, what: str, **keep):
    more = [x["at"] for x in axis.get("lines", ())]
    low, high = axis.get("range") or (None, None)
    out = cd.scale([*values, *more, *keep.pop("also", ())], log=axis.get("scale") == "log", limits=(low, high),
                   ticks=axis.get("ticks"), name=what, **keep)
    for i, line in enumerate(axis.get("lines", ())):
        if not out.holds(line["at"]):
            raise ChartError(f"{what}的 lines[{i}] 在 {line['at']:g}，落在范围 {out.low:g}～{out.high:g} 以外")
    return out


def _curves(figure: dict, tables: dict[str, Table], prof, preset, plot: dict) -> dict:
    x_axis, waits = figure["x"], figure.get("unconfirmed") == "mark"
    lines = [_series_of(p, figure, tables, f"panels[{i}]") for i, p in enumerate(figure["panels"])]
    for i, found in enumerate(lines):
        if len(found) > MAX_SERIES:
            raise ChartError(f"panels[{i}] 有 {len(found)} 条曲线，一格最多 {MAX_SERIES} 条，请分成几格")
    everything = [s for found in lines for s in found]
    # one unit for the whole horizontal axis
    raw_x = [v for s in everything for i in s["rows"] if (v := s["table"].numbers(s["x_column"])[i]) is not None]
    x_unit = unit_of(x_axis, everything[0]["table"].units.get(everything[0]["x_column"]), raw_x)
    x_label = x_axis.get("label", default_label(everything[0]["table"], everything[0]["x_column"]))
    # a colour belongs to a name, whichever panel it stands in; panels of one line each show one thing in one colour
    names = list(dict.fromkeys(s["label"] for s in everything))
    lone = all(len(found) == 1 for found in lines)
    if not lone and len(names) > MAX_SERIES:
        raise ChartError(f"整张图有 {len(names)} 个不同的曲线名，最多 {MAX_SERIES} 个：同一个条件在各格里写同一个 label")
    order, hues = {n: 0 if lone else k for k, n in enumerate(names)}, chart_look.hues(plot)
    panels, signs = [], 0
    for i, (panel, found) in enumerate(zip(figure["panels"], lines)):
        first = found[0]
        unit = unit_of(panel, first["table"].units.get(first["column"]),
                       [first["table"].numbers(s["column"])[r] for s in found if s["table"] is first["table"] for r in s["rows"]])
        drawn = []
        for s in found:
            item, table = s["item"], s["table"]
            kx = conversion(x_axis, table, s["x_column"], x_unit, "横轴")
            ky = conversion({**panel, **({"factor": item["factor"]} if "factor" in item else {})}, table, s["column"], unit, s["at"])
            got = points(table, s["rows"], s["x_column"], s["column"], kx, ky, unconfirmed=waits)
            real = [p for p in got["points"] if p["y"] is not None]
            if not real:
                why = next((f"{o['row']}：{o['reason']}" for o in got["left_out"]), "没有选中任何行")
                hint = "；这些读数还待确认，要画成空心点时写 unconfirmed: \"mark\"" if any(o["state"] == UNCONFIRMED for o in got["left_out"]) else ""
                raise ChartError(f"曲线“{s['label']}”没有一个能画的点（{why}{hint}）")
            mark = item.get("mark", "line+points" if len(real) <= MANY else "line")
            pts = got["points"] if mark in ("points", "stem") else in_order(got["points"], s["label"])
            k = order[s["label"]]
            if k >= hues * len(cd.DASH) and "points" not in mark and "color" not in item and "line" not in item:
                raise ChartError(f"画法的 colors 只有 {hues} 种颜色，加上 {len(cd.DASH)} 种线型也分不开 {k + 1} 条线；多写几种颜色，或 mark 写 line+points")
            drawn.append({**{key: s[key] for key in ("label", "source", "column", "x_column", "by", "by_value") if key in s},
                          "mark": mark, "points": pts, "left_out": got["left_out"], "factor": [kx, ky],
                          "color": item.get("color", chart_look.series(plot, preset, k)), "marker": chart_look.sign(plot, k),
                          # from here on the hues repeat: without signs the series are told apart by their dashes
                          "line": item.get("line", "solid" if "points" in mark else [*cd.DASH][k // hues % len(cd.DASH)])})
            signs += len(real) if mark != "line" and mark != "step" else 0
        panels.append({"axis": panel, "unit": unit, "series": drawn,
                       "label": panel.get("label", first["label"] if "by" not in first and len(found) == 1 else default_label(first["table"], first["column"]))})
    if signs > MAX_SIGNS:
        raise ChartError(f"要画 {signs} 个数据点标记，超过 {MAX_SIGNS} 个；mark 写 line")
    shown_x = [p["x"] for q in panels for s in q["series"] for p in s["points"] if p["y"] is not None]
    dense = all(s["mark"] in ("line", "step") for q in panels for s in q["series"])
    x = _axis_scale(x_axis, shown_x, "横轴", count=6 if prof.width_cm < 12 else 9, pad=0. if dense else .04)
    for q in panels:
        inside = [p["y"] for s in q["series"] for p in s["points"] if p["y"] is not None and x.holds(p["x"])]
        limit = [v[2] for v in (q["axis"].get("limit") or {}).get("steps", ()) if v[1] > x.low and v[0] < x.high]
        stems = any(s["mark"] == "stem" for s in q["series"])
        q["y"] = _axis_scale(q["axis"], inside, f"纵轴“{q['label']}”", also=[*limit, *(v for b in q["axis"].get("bands", ()) for v in (b["from"], b["to"]))],
                             count=5 if len(panels) == 1 else 4, floor=0. if stems else None)
        for s in q["series"]:
            seen = [p for p in s["points"] if p["y"] is not None and x.holds(p["x"]) and q["y"].holds(p["y"])]
            s["outside"] = sum(p["y"] is not None for p in s["points"]) - len(seen)
            s["open"] = sum(p["open"] for p in seen)          # an open sign the picture really has: the key and the caption count these
    return _layout({"kind": "curves", "x": x, "x_axis": x_axis, "x_title": cd.titled(x_label, x_unit), "panels": panels,
                    "height_cm": figure.get("height_cm"), "used": _used(everything), "x_unit": x_unit, "x_label": x_label, "plot": plot}, prof)


def _used(everything) -> dict[str, list[str]]:
    used: dict[str, list[str]] = {}
    for s in everything:
        columns = [s["column"], s["x_column"], *([s["by"]] if "by" in s else []), *(s["table"].find(c) for c in s["item"].get("where") or {})]
        used.setdefault(s["source"], []).extend(c for c in dict.fromkeys(columns) if c not in used.get(s["source"], []))
    return used


def _histogram(figure: dict, tables: dict[str, Table], prof, preset, plot: dict) -> dict:
    axis = figure["value"]
    source = _source(axis, tables, "value")
    table = tables[source]
    column = table.find(axis["column"])
    rows = table.match(axis.get("where"))
    unit = unit_of(axis, table.units.get(column), [table.numbers(column)[i] for i in rows])
    k = conversion(axis, table, column, unit, "value")
    waits = figure.get("unconfirmed") == "mark"
    got = points(table, rows, column, column, k, k, unconfirmed=waits)
    values = sorted(p["y"] for p in got["points"] if p["y"] is not None)
    if len(values) < 5 or values[0] == values[-1]:
        raise ChartError(f"value 只有 {len(values)} 个能画的数" + ("，而且都相同" if values and values[0] == values[-1] else "") + "，画不成直方图")
    edges = figure.get("bins")
    low, high = axis.get("range") or (values[0], values[-1])
    if not isinstance(edges, list):
        count = edges or _bins(values)
        edges = [low + (high - low) * i / count for i in range(count + 1)]
    counts = [0] * (len(edges) - 1)
    for v in values:
        if edges[0] <= v <= edges[-1]:
            counts[min(len(counts) - 1, max(0, _bisect(edges, v)))] += 1
    share = figure.get("scale", "count")
    total = len(values)
    tops = [c / total / (b - a) if share == "density" else c / total * 100 if share == "percent" else c
            for c, a, b in zip(counts, edges, edges[1:])]
    mean, deviation = statistics.fmean(values), statistics.stdev(values)
    curve = []
    if figure.get("fit") == "normal":
        if share != "density" and len({round((b - a) / (edges[-1] - edges[0]), 9) for a, b in zip(edges, edges[1:])}) > 1:
            raise ChartError("各格不等宽时拟合曲线只能和 scale: \"density\" 一起画")
        area = 1. if share == "density" else (edges[1] - edges[0]) * (100 if share == "percent" else total)
        curve = [(v, area * math.exp(-((v - mean) / deviation) ** 2 / 2) / deviation / math.sqrt(2 * math.pi))
                 for v in (edges[0] + (edges[-1] - edges[0]) * i / 160 for i in range(161))]
    x = _axis_scale(axis, [edges[0], edges[-1]], "横轴", count=6 if prof.width_cm < 12 else 9, pad=.03)
    y = cd.scale([0., *(t * 1.04 for t in tops), *(v * 1.04 for _, v in curve)], count=5, floor=0., name="纵轴")
    label = axis.get("label", default_label(table, column))
    tag = [f"n = {total}", f"mean {_digits(mean, deviation)}" + (f" {unit}" if unit not in ('', '1') else ""),
           f"σ = {_digits(deviation, deviation)}" + (f" {unit}" if unit not in ('', '1') else "")]
    panel = {"axis": {}, "unit": "", "label": {"count": "Count", "percent": "Share [%]", "density": "Density"}[share],
             "series": [], "y": y, "bars": [{"from": a, "to": b, "count": c, "top": t} for a, b, c, t in zip(edges, edges[1:], counts, tops)],
             "curve": curve, "tag": tag if figure.get("annotate", True) else []}
    used = list(dict.fromkeys([column, *(table.find(c) for c in axis.get("where") or {})]))
    return _layout({"kind": "histogram", "x": x, "x_axis": axis, "x_title": cd.titled(label, unit), "panels": [panel], "height_cm": figure.get("height_cm"),
                    "used": {source: used}, "x_unit": unit, "x_label": label,
                    "statistics": {"n": total, "mean": mean, "std": deviation, "min": values[0], "max": values[-1], "bins": len(counts),
                                   "outside": total - sum(counts)},
                    "left_out": got["left_out"], "open": sum(p["open"] for p in got["points"] if p["y"] is not None), "plot": plot,
                    "bar_color": chart_look.series(plot, preset, 0),
                    "fit_color": chart_look.series(plot, preset, 1) if chart_look.hues(plot) > 1 else plot["reference_color"]}, prof)


def _bisect(edges, v) -> int:
    from bisect import bisect_right
    return bisect_right(edges, v) - 1


def _bins(values) -> int:
    """Freedman and Diaconis' width, between 5 and 40 bins."""
    q = statistics.quantiles(values, n=4)
    width = 2 * (q[2] - q[0]) / len(values) ** (1 / 3)
    return max(5, min(40, math.ceil((values[-1] - values[0]) / width))) if width > 0 else 10


def _digits(value: float, spread: float) -> str:
    """A mean or a deviation to two figures of the deviation."""
    places = max(0, 1 - math.floor(math.log10(spread)))
    return f"{value:.{min(places, 9)}f}"


# ---------------------------------------------------------------- places
def _layout(v: dict, prof) -> dict:
    pt, panels = prof.font_pt, v["panels"]
    # value-axis titles need the height and the plot width needs their lines: heights first
    if v["height_cm"] is not None:
        height = v["height_cm"]
    elif len(panels) == 1:
        height = max(SINGLE_CM[0], min(SINGLE_CM[1], prof.width_cm * SINGLE_RATIO))
    else:
        height = STACKED_CM
    for q in panels:
        q["title"] = cd.wrap(cd.titled(q["label"], q["unit"]), height + (PANEL_GAP_CM - .1 if len(panels) > 1 else 0), pt)
    left, title_x = cd.left_margin([q["y"] for q in panels], [q["title"] for q in panels], pt)
    # the last number of the horizontal axis may stand over its end
    right = max(RIGHT_CM, *((v["x"].at(t) - 1) * 1 + cd.label_width(s, pt) / 2 + .03 for t, s in zip(v["x"].ticks, v["x"].labels)))
    width = prof.width_cm - .05 - left - right
    v |= {"width_cm": width, "row_cm": height}
    for q in panels:
        q["keys"] = _keys(q)
        _place(q, v)
        _notes(q, v, pt)
    drawn = [[(k["text"], k["ink"], k.get("marker"), k.get("dash")) for k in q["keys"]] for q in panels]
    if all(d == drawn[0] for d in drawn):               # the same lines in every panel: named once
        for q in panels[1:]:
            q["keys"] = []
    for q in panels:
        q["names"] = _names(q, v, pt) if 0 < len(q["keys"]) <= MOST_TAGS and v["plot"]["label_place"] == "beside" else []
        if q["names"]:
            q["keys"] = []
    if any(s["open"] for q in panels for s in q["series"]):
        panels[0]["keys"].append({"text": OPEN_TEXT[_chinese(v)], "ink": v["plot"]["open_color"], "marker": "circle", "hollow": True, "sample_cm": .16})
    top = 0.
    line = pt * cd.TEXT_LINE * cd.PT_CM
    for n, q in enumerate(panels):
        q["over"] = _above(v["x_axis"], v["x"], width, pt) if n == 0 else []
        strip = line * (1 + max(n["row"] for n in q["over"])) if q["over"] else 0.
        q["keys"], keys = cd.keys(q["keys"], width, pt)
        q["strip_cm"] = strip
        q["head_cm"] = strip + keys + (.05 if strip or keys else 0)
        top += (PANEL_GAP_CM if n else 0) + q["head_cm"]
        q["bottom_cm"] = -(top + height)         # the panel's floor, measured down from the figure's top
        top += height
    v |= {"left_cm": left, "right_cm": right, "title_x_cm": title_x, "font_pt": pt,
          "total_cm": top + cd.TICK_CM + cd.TICK_GAP_CM + 2 * line + .1, "top_cm": TOP_CM}
    return v


def _chinese(v: dict) -> bool:
    from .geometry import has_wide
    return any(has_wide(t) for t in (v["x_title"], *(q["label"] for q in v["panels"]), *(s["label"] for q in v["panels"] for s in q["series"])))


def _keys(q: dict) -> list[dict]:
    out = []
    if len(q["series"]) > 1:
        for s in q["series"]:
            out.append({"text": s["label"], "ink": s["color"], "line": s["mark"] != "points", "dash": cd.DASH[s["line"]],
                        **({"marker": s["marker"]} if s["mark"] not in ("line", "step") else {}),
                        **({"sample_cm": .16} if s["mark"] == "points" else {})})
    return out


def _above(axis: dict, x, width: float, pt: float) -> list[dict]:
    """Names of the vertical lines and bands above the first panel: on one line, or the bands' on a second one where a
    name would be pushed away from what it names."""
    lines = [(x.at(a["at"]) * width, a["label"]) for a in axis.get("lines", ()) if a.get("label")]
    bands = []
    for b in axis.get("bands", ()):
        lo, hi = max(0., x.at(max(b["from"], x.low))), min(1., x.at(min(b["to"], x.high)))
        if b.get("label") and hi > lo:
            bands.append(((lo + hi) / 2 * width, b["label"]))
    placed, moved = _spread(lines + bands, width, pt)
    if lines and bands and moved > ASIDE_CM:
        rows = [_spread(lines, width, pt)[0], _spread(bands, width, pt)[0]]
    else:
        rows = [placed]
    if None in rows:
        raise ChartError("横轴参考线和阴影带的名字排不下，请缩短或去掉几个 label")
    return [{**item, "row": k} for k, row in enumerate(rows) for item in row]


def _spread(wanted: list[tuple[float, str]], width: float, pt: float) -> tuple[list[dict] | None, float]:
    """Names side by side as near to their places as they fit, and how far the worst of them had to go."""
    from .waveforms import spread
    if not wanted:
        return [], 0.
    wanted = sorted(wanted)
    widths = [cd.width_cm(t, pt) for _, t in wanted]
    own = [min(max(c, w / 2), width - w / 2) for (c, _), w in zip(wanted, widths)]
    placed, edge = spread(own, widths, NAME_GAP_CM), width
    for i in reversed(range(len(placed))):                  # what ran out at the right goes back
        placed[i] = min(placed[i], edge - widths[i] / 2)
        edge = placed[i] - widths[i] / 2 - NAME_GAP_CM
    if placed[0] < widths[0] / 2 - .15:
        return None, math.inf
    return [{"text": t, "x": c} for (_, t), c in zip(wanted, placed)], max(abs(a - b) for a, b in zip(own, placed))


def _place(q: dict, v: dict) -> None:
    """Printed coordinates of what a panel shows, measured from its lower left corner."""
    x, y, w, h = v["x"], q["y"], v["width_cm"], v["row_cm"]
    to = lambda p: (x.at(p[0]) * w, y.at(p[1]) * h)
    box = (0., -.02, w, h + .02)
    for s in q["series"]:
        runs, run = [], []
        for p in s["points"]:
            if p["y"] is None or x.log and p["x"] <= 0:
                run = []
                continue
            if not run:
                runs.append(run := [])
            if s["mark"] == "step" and run:
                run.append((p["x"], run[-1][1]))
            run.append((p["x"], p["y"]))
        s["lines"], s["signs"], s["stems"] = [], [], []
        if s["mark"] in ("line", "line+points", "step"):
            s["lines"] = [part for run in runs if len(run) > 1 for part in cd.clip_line(cd.thin([to(p) for p in run], w), box)]
        elif s["mark"] == "stem":
            foot = min(max(0., y.at(0.) if not y.log else 0.), 1.) * h
            s["stems"] = [(a, foot, min(max(b, 0.), h)) for a, b in (to((p["x"], p["y"])) for p in s["points"] if p["y"] is not None) if 0 <= a <= w]
        lonely = {id(run[0]) for run in runs if len(run) == 1}
        for p in s["points"]:
            if p["y"] is None:
                continue
            a, b = to((p["x"], p["y"]))
            alone = s["mark"] in ("line", "step") and any(run[0] == (p["x"], p["y"]) and id(run[0]) in lonely for run in runs) if len(runs) < 200 else False
            if (s["mark"] in ("points", "line+points", "stem") or p["open"] or alone) and -.001 <= a <= w + .001 and -.001 <= b <= h + .001:
                s["signs"].append((a, b, p["open"]))
    q["rules"] = [{"y": y.at(a["at"]) * h, "text": a.get("label", "")} for a in q["axis"].get("lines", ())]
    q["shades"] = []
    for b in q["axis"].get("bands", ()):
        lo, hi = max(b["from"], y.low), min(b["to"], y.high)
        if lo < hi:
            q["shades"].append({"from": y.at(lo) * h, "to": y.at(hi) * h, "text": b.get("label", "")})
    limit = q["axis"].get("limit")
    q["limit"] = None
    if limit:
        path = []
        for a, b, value in sorted(limit["steps"]):
            a, b = max(a, x.low), min(b, x.high)
            if a < b:
                p0, p1 = to((a, value)), to((b, value))
                if path and abs(path[-1][-1][0] - p0[0]) < 1e-6:
                    path[-1] += [p0, p1]            # neighbouring steps are joined by their riser
                else:
                    path.append([p0, p1])
        q["limit"] = {"parts": [c for part in path for c in cd.clip_line(part, box)], "text": limit.get("label", "")}
        if not path:
            raise ChartError("limit 的各段都落在横轴范围以外")


def _notes(q: dict, v: dict, pt: float) -> None:
    """Names of the horizontal lines, bands and the limit inside the panel, where the fewest curves run."""
    w, h, line = v["width_cm"], v["row_cm"], pt * cd.PT_CM
    ink = [p for s in q["series"] for part in s["lines"] for p in _dots(part)] + [(a, b) for s in q["series"] for a, b, _ in s["signs"]]
    ink += [(a, f + (t - f) * i / 8) for s in q["series"] for a, f, t in s["stems"] for i in range(9)]
    taken, q["notes"] = [], []

    def put(text, spots, boxed=False):
        wide, line = cd.tag_size(text, pt, v["plot"]) if boxed else (cd.width_cm(text, pt), pt * cd.PT_CM)
        best = None
        for x0, y0 in spots(wide):
            if not (.02 <= x0 and x0 + wide <= w - .02 and .01 <= y0 and y0 + line <= h):
                continue
            box = (x0 - .05, y0 - .03, x0 + wide + .05, y0 + line + .03)
            if any(box[0] < t[2] and t[0] < box[2] and box[1] < t[3] and t[1] < box[3] for t in taken):
                continue
            hits = sum(box[0] <= a <= box[2] and box[1] <= b <= box[3] for a, b in ink)
            if best is None or hits < best[0]:
                best = (hits, box, x0, y0)
            if hits == 0:
                break
        if best is None:
            raise ChartError(f"“{text}”在图里放不下，请缩短或加大 height_cm")
        taken.append(best[1])
        q["notes"].append({"text": text, "x": best[2], "y": best[3], "over": best[0], "size": (wide, line), "boxed": boxed})

    along = lambda wide: [w - wide - .08, .08, *(w * k / 10 - wide / 2 for k in (8, 2, 7, 3, 6, 4, 5))]
    for r in q["rules"]:
        ink += [(w * i / 60, r["y"]) for i in range(61)]
    if q["limit"]:
        ink += [p for part in q["limit"]["parts"] for p in _dots(part)]
    if q["limit"] and q["limit"]["text"]:
        flats = [(a, b) for part in q["limit"]["parts"] for a, b in zip(part, part[1:]) if abs(a[1] - b[1]) < 1e-6]
        put(q["limit"]["text"], lambda wide: [(x0, y0) for (ax, ay), (bx, _) in sorted(flats, key=lambda f: f[0][0] - f[1][0])
                                              for x0 in ((ax + bx - wide) / 2, bx - wide, ax) for y0 in (ay + .1, ay - cd.tag_size(q["limit"]["text"], pt, v["plot"])[1] - .1)], True)
    for r in q["rules"]:
        if r["text"]:
            put(r["text"], lambda wide: [(x0, y0) for y0 in (r["y"] + .05, r["y"] - line - .05) for x0 in along(wide)])
    for b in q["shades"]:
        if b["text"]:
            tall = b["to"] - b["from"]
            put(b["text"], lambda wide: [(x0, y0) for y0 in ([b["to"] - line - .05, b["from"] + .05] if tall > line + .1 else [])
                                         + [b["to"] + .05, b["from"] - line - .05] for x0 in along(wide)])
    q["taken"], q["ink"] = taken, ink
    if q.get("tag"):
        q["tag_at"] = _tag(q, v, pt)


def _names(q: dict, v: dict, pt: float) -> list[dict]:
    """The names of the series in boxes, each on free ground and nearer to its own curve than to any other; [] when one
    of them has no such place: then all names stand above the plot."""
    import numpy as np
    w, h = v["width_cm"], v["row_cm"]
    own = [np.array([p for part in s["lines"] for p in _dots(part)] + [(a, b) for a, b, _ in s["signs"]] + [(a, t) for a, _, t in s["stems"]]) for s in q["series"]]
    if any(len(o) == 0 for o in own):
        return []
    ink, choices = np.array(q["ink"]), []

    def away(x, y, half, points):
        """Distance of every box centre (row) from the nearest of the points."""
        out = np.full(len(x), np.inf)
        for some in np.array_split(points, max(1, len(points) // 500)):
            dx = np.maximum(np.abs(x[:, None] - some[None, :, 0]) - half[0], 0)
            dy = np.maximum(np.abs(y[:, None] - some[None, :, 1]) - half[1], 0)
            out = np.minimum(out, np.hypot(dx, dy).min(1))
        return out

    for i, s in enumerate(q["series"]):
        wide, high = cd.tag_size(s["label"], pt, v["plot"])
        half = wide / 2, high / 2
        if wide > w - .4 or high > h - .3:
            return []
        x, y = (c.ravel() for c in np.meshgrid(np.arange(half[0] + .16, w - half[0] - .15, .1), np.arange(half[1] + .16, h - half[1] - .15, .04)))
        free = away(x, y, half, ink) > TAG_CLEAR_CM
        x, y = x[free], y[free]
        near, other = away(x, y, half, own[i]), np.min([away(x, y, half, o) for k, o in enumerate(own) if k != i], axis=0)
        good = (near < TAG_NEAR_CM) & (near < .9 * other)
        # beside the curve, not at the end of the plot
        cost = near + .3 * np.abs(x / w - .5)
        choices.append(sorted(zip(cost[good], x[good], y[good])))
    taken, out = list(q["taken"]), {}
    for i in sorted(range(len(choices)), key=lambda i: len(choices[i])):
        wide, high = cd.tag_size(q["series"][i]["label"], pt, v["plot"])
        for _, x, y in choices[i]:
            box = (x - wide / 2 - .05, y - high / 2 - .05, x + wide / 2 + .05, y + high / 2 + .05)
            if not any(box[0] < t[2] and t[0] < box[2] and box[1] < t[3] and t[1] < box[3] for t in taken):
                taken.append(box)
                out[i] = {"text": q["series"][i]["label"], "ink": q["series"][i]["color"], "x": float(x), "y": float(y)}
                break
        else:
            return []
    return [out[i] for i in sorted(out)]


def _dots(part, step=.08):
    for (ax, ay), (bx, by) in zip(part, part[1:]):
        n = max(1, math.ceil(math.hypot(bx - ax, by - ay) / step))
        yield from ((ax + (bx - ax) * i / n, ay + (by - ay) * i / n) for i in range(n + 1))


def _tag(q: dict, v: dict, pt: float) -> str:
    """The corner the statistics stand in: the one with the lower bars under it, or the one no line runs through where
    both have room."""
    w, x = v["width_cm"], v["x"]
    wide, tall = max(cd.width_cm(t, pt) for t in q["tag"]) + .3, len(q["tag"]) * pt * cd.PT_CM * cd.TEXT_LINE + .3
    high = lambda lo, hi: max([b["top"] for b in q["bars"] if x.at(b["to"]) * w > lo and x.at(b["from"]) * w < hi]
                              + [c for a, c in q["curve"] if lo < x.at(a) * w < hi] or [0.])
    sides = {"left": (0, wide), "right": (w - wide, w)}
    crossed = {k: sum(lo < x.at(a["at"]) * w < hi for a in v["x_axis"].get("lines", ())) for k, (lo, hi) in sides.items()}
    full = {k: q["y"].at(high(*s)) * v["row_cm"] > v["row_cm"] - tall for k, s in sides.items()}
    return min(sides, key=lambda k: (full[k], crossed[k], high(*sides[k])))


# ---------------------------------------------------------------- TeX
def tex(v: dict) -> str:
    from .waveform_insets import CJK_FONTS
    w, h, x, look = v["width_cm"], v["row_cm"], v["x"], v["plot"]
    size, axes = look["marker_mm"] / 20, look["frame"] == "axes"
    out = [r"\begin{tikzpicture}[x=1cm,y=1cm]"]
    if v["wide"]:
        out.append(CJK_FONTS)
    out.append(rf"\path[use as bounding box] (-{v['left_cm']:.4f},-{v['total_cm']:.4f}) rectangle ({w + v['right_cm']:.4f},{v['top_cm']:g});")
    out += [cd.color(name, look[key]) for name, key in (("plot", "ground"), ("frame", "ink"), ("rule", "reference_color"), ("limit", "limit_color"),
                                                        ("tick", "tick_color"), ("grid", "grid_color")) if look[key]]
    rule = f"draw=rule,line width={look['reference_pt']:g}pt{cd.DASH[look['reference_dash']]}"
    shade = lambda i: look["band_opacity"] * (1 + i % 2)               # neighbouring bands stay apart in grey print
    last = v["panels"][-1]
    for q in v["panels"]:
        y = q["y"]
        out.append(rf"\begin{{scope}}[yshift={q['bottom_cm']:.5f}cm]")
        out.append(rf"\fill[plot] (0,0) rectangle ({w:.5f},{h:.5f});")
        for i, band in enumerate(v["x_axis"].get("bands", ())):
            lo, hi = x.at(max(band["from"], x.low)) * w, x.at(min(band["to"], x.high)) * w
            if hi > lo:
                out.append(rf"\fill[black,opacity={shade(i):g}] ({lo:.5f},0) rectangle ({hi:.5f},{h:.5f});")
        for i, band in enumerate(q["shades"]):
            out.append(rf"\fill[black,opacity={shade(i + 1):g}] (0,{band['from']:.5f}) rectangle ({w:.5f},{band['to']:.5f});")
        for places, share in ((x.minor, y.minor), 2 / 3), ((x.ticks, y.ticks), 1):
            if look["grid_color"]:
                pen = rf"\draw[draw=grid,line width={look['grid_pt'] * share:g}pt{cd.DASH[look['grid_dash']]}]"
                out += [f"{pen} ({x.at(t) * w:.5f},0) -- ({x.at(t) * w:.5f},{h:.5f});" for t in places[0]]
                out += [f"{pen} (0,{y.at(t) * h:.5f}) -- ({w:.5f},{y.at(t) * h:.5f});" for t in places[1]]
        if q.get("bars"):
            from .waveform_spectrum import _tint
            out += [cd.color("bar", v["bar_color"]), cd.color("barfill", _tint(v["bar_color"], look["bar_tint"])), cd.color("fit", v["fit_color"])]
            for b in q["bars"]:
                lo, hi = max(0., x.at(b["from"])) * w, min(1., x.at(b["to"])) * w
                if b["count"] and hi > lo:
                    out.append(rf"\filldraw[fill=barfill,draw=bar,line width={look['edge_pt']:g}pt] ({lo:.5f},0) rectangle ({hi:.5f},{y.at(b['top']) * h:.5f});")
            if q["curve"]:
                for part in cd.clip_line([(x.at(a) * w, y.at(b) * h) for a, b in q["curve"]], (0, 0, w, h)):
                    out.append(rf"\draw[draw=fit,line width={look['curve_pt']:g}pt,line join=round] {cd.polyline(part)};")
        for line in v["x_axis"].get("lines", ()):
            at = x.at(line["at"]) * w
            out.append(rf"\draw[{rule}] ({at:.5f},0) -- ({at:.5f},{h:.5f});")
        for r in q["rules"]:
            out.append(rf"\draw[{rule}] (0,{r['y']:.5f}) -- ({w:.5f},{r['y']:.5f});")
        if q["limit"]:
            for part in q["limit"]["parts"]:
                out.append(rf"\draw[draw=limit,line width={look['limit_pt']:g}pt,line join=miter] {cd.polyline(part)};")
        for s in q["series"]:
            out.append(cd.color("trace", s["color"]))
            for part in s["lines"]:
                out.append(rf"\draw[draw=trace,line width={look['curve_pt']:g}pt{cd.DASH[s['line']]},line join=round,line cap=round] {cd.polyline(part)};")
            for a, foot, top in s["stems"]:
                out.append(rf"\draw[draw=trace,line width={look['stem_pt']:g}pt] ({a:.5f},{foot:.5f}) -- ({a:.5f},{top:.5f});")
        # signs after every line, so that no line runs over a point
        for s in q["series"]:
            out.append(cd.color("trace", s["color"]))
            small = size * (1 if len(s["signs"]) <= 60 else .7 if len(s["signs"]) <= 400 else .45)
            for a, b, hollow in s["signs"]:
                if small == size and s["mark"] == "line+points" and s["marker"] != "cross":
                    out.append(cd.marker(s["marker"], a, b, small * 1.4, look["open_pt"], ink="plot"))       # a ring of paper around each
                out.append(cd.marker(s["marker"], a, b, small, look["open_pt"], hollow=hollow))
        # the frame and its ticks lie over the curves' ends, the names over everything
        pen, reach = rf"\draw[draw=tick,line width={look['tick_pt']:g}pt]", look["tick_mm"] / 10
        for marks, long in ((x.minor, .5), (x.ticks, 1)):
            for a in (x.at(t) * w for t in marks):
                if .02 < a < w - .02:
                    out += [f"{pen} ({a:.5f},{b:.5f}) -- ({a:.5f},{b + way * long * reach:.5f});" for b, way in ((0, 1), (h, -1))[:2 - axes] if reach]
        for marks, long in ((y.minor, .5), (y.ticks, 1)):
            for b in (y.at(t) * h for t in marks):
                if .02 < b < h - .02:
                    out += [f"{pen} ({a:.5f},{b:.5f}) -- ({a + way * long * reach:.5f},{b:.5f});" for a, way in ((0, 1), (w, -1))[:2 - axes] if reach]
        out.append(rf"\draw[draw=frame,line width={look['axis_pt']:g}pt] " + (f"(0,{h:.5f}) -- (0,0) -- ({w:.5f},0);" if axes else f"(0,0) rectangle ({w:.5f},{h:.5f});"))
        for n in q["names"]:
            out += cd.tag_tex(n["x"], n["y"], n["text"], n["ink"], v["font_pt"], look)
        for n in q["notes"]:
            if n["boxed"]:
                out += cd.tag_tex(n["x"] + n["size"][0] / 2, n["y"] + n["size"][1] / 2, n["text"], look["limit_color"], v["font_pt"], look)
                continue
            out.append(rf"\node[anchor=base west,inner sep=0pt] at ({n['x']:.4f},{n['y'] + .055:.4f}) {{{cd.rich(n['text'])[0]}}};")
        if q.get("tag"):
            side = q["tag_at"]
            at = f"(.1,{h - .1:.4f})" if side == "left" else f"({w - .1:.4f},{h - .1:.4f})"
            rows = r"\\".join(cd.rich(t)[0] for t in q["tag"])
            colors, box = cd.tag_box(look, look["reference_color"])
            out += [*colors, rf"\node[anchor=north {'west' if side == 'left' else 'east'},align=left,inner sep={look['label_pad_mm'] / 10:g}cm,{box}] at {at} {{{rows}}};"]
        for t, label in zip(y.ticks, y.labels):
            at = y.at(t) * h
            out.append(rf"\node[anchor=east,inner sep=0pt] at (-{cd.TICK_CM + cd.TICK_GAP_CM:g},{at:.5f}) {{{label}}};")
        pitch = v["font_pt"] * cd.PT_CM * cd.TEXT_LINE
        for k, line in enumerate(q["title"]):
            at = v["title_x_cm"] + (k - (len(q["title"]) - 1) / 2) * pitch
            out.append(rf"\node[rotate=90,inner sep=0pt] at ({at:.4f},{h / 2:.4f}) {{\strut {cd.rich(line)[0]}}};")
        if y.power:
            out.append(rf"\node[anchor=south west,inner sep=0pt] at (0,{h + .04:.4f}) {{$\times10^{{{y.power}}}$}};")
        for t, label in zip(x.ticks, x.labels):
            if q is last:
                at = x.at(t) * w
                out.append(rf"\node[anchor=north,inner sep=0pt] at ({at:.5f},-{cd.TICK_CM + cd.TICK_GAP_CM:g}) {{{label}}};")
        for n in q["over"]:
            out.append(rf"\node[anchor=base,inner sep=0pt] at ({n['x']:.4f},{h + .09 + n['row'] * pitch:.4f}) {{{cd.rich(n['text'])[0]}}};")
        for i, key in enumerate(q["keys"]):
            out.append(cd.color(f"key{i}", key["ink"]))
            out += cd.key_tex(key, key["at"][0], h + q["strip_cm"] + .05 + key["at"][1], f"key{i}", look)
        out.append(r"\end{scope}")
    foot = last["bottom_cm"]
    line = v["font_pt"] * cd.PT_CM * cd.TEXT_LINE
    title = cd.rich(v["x_title"])[0] + (rf" $\times10^{{{x.power}}}$" if x.power else "")
    out.append(rf"\node[anchor=north,inner sep=0pt] at ({w / 2:.4f},{foot - cd.TICK_CM - cd.TICK_GAP_CM - line:.4f}) {{\strut {title}}};")
    out.append(r"\end{tikzpicture}")
    return "\n".join(out)


def words(v: dict) -> list[str]:
    """Every text the figure prints, to decide on a Chinese font."""
    return [v["x_title"], *(t for q in v["panels"] for t in (*q["title"], *(k["text"] for k in q["keys"]), *(n["text"] for n in q["notes"]),
                                                             *(n["text"] for n in q["over"]), *q.get("tag", ())))]


def summary(v: dict) -> dict:
    """What the figure shows, in numbers: for the answer, the receipt and the caption."""
    if v["kind"] == "histogram":
        return {"statistics": v["statistics"], "bins": [{k: b[k] for k in ("from", "to", "count")} for b in v["panels"][0]["bars"]],
                "left_out": v["left_out"], "unconfirmed_drawn": v["open"], "unit": v["x_unit"]}
    out = []
    for i, q in enumerate(v["panels"]):
        for s in q["series"]:
            real = [p for p in s["points"] if p["y"] is not None]
            low, high = min(real, key=lambda p: p["y"]), max(real, key=lambda p: p["y"])
            out.append({"panel": i, "label": s["label"], "column": s["column"], "data": s["source"], "x_unit": v["x_unit"], "unit": q["unit"],
                        "drawn": len(real), "min": [low["x"], low["y"]], "max": [high["x"], high["y"]],
                        **({"outside_range": s["outside"]} if s["outside"] else {}),
                        **({"unconfirmed_drawn": n} if (n := s["open"]) else {}),
                        **({"left_out": s["left_out"]} if s["left_out"] else {})})
    return {"series": out}


def caption(v: dict) -> dict:
    """A suggested caption.  What is not in the picture, or not confirmed, is said in it."""
    gone = (len({(s["source"], o["row"]) for q in v["panels"] for s in q["series"] for o in s["left_out"]}) if v["kind"] == "curves"
            else len(v["left_out"]))
    waits = (sum(s["open"] for q in v["panels"] for s in q["series"]) if v["kind"] == "curves" else v["open"])
    if v["kind"] == "histogram":
        n = v["statistics"]["n"]
        en, zh = f"Distribution of {v['x_label']} over {n} simulated points", f"{n} 组仿真的 {v['x_label']} 分布"
    else:
        what = [q["label"] for q in v["panels"]]
        en, zh = f"{' and '.join(what)} versus {v['x_label']}", f"不同 {v['x_label']} 下的 {'、'.join(what)}"
    if waits:
        en += f". Open markers: {waits} readings not yet confirmed" if v["kind"] == "curves" else f". {waits} of them are not yet confirmed"
        zh += f"。{'空心点' if v['kind'] == 'curves' else '其中'} {waits} 个读数待确认"
    if gone:
        en += f". {gone} operating point{'s' if gone > 1 else ''} without a settled or confirmed reading {'are' if gone > 1 else 'is'} left out"
        zh += f"。{gone} 个工况没有稳定或确认的读数，未画出"
    # an English sentence around Chinese labels is no caption
    return {**({} if _chinese(v) else {"en": en + "."}), "zh": zh + "。"}
