"""The key-waveform figure from recorded runs: which channels, which period, which operating points.

``wave_sheet`` draws; this module reads the records and turns the request into panels.
"""
from __future__ import annotations

from pathlib import Path
import math
import re

import numpy as np

from . import wave_sheet as ws
from .mode_sheet import Sheet, SheetError, caption_text

PANEL_KEYS = {"record", "window", "title", "rows", "period", "instants", "spans", "intervals"}


def _frequency(hz: float) -> str:
    for unit, k in (("MHz", 1e6), ("kHz", 1e3), ("Hz", 1.0)):
        if hz >= k:
            v = hz / k
            return f"{v:.{max(0, 2 - int(math.floor(math.log10(v))))}f} {unit}"
    return f"{hz:.3g} Hz"


MEAN = re.compile(r"\{mean:([^{}]+)\}")
UNITS = {"V", "A", "W", "Hz", "rad"}


def _amount(value: float, column: str) -> str:
    """A reading with three digits and the unit its column carries."""
    unit = column.rpartition("_")[2]
    digits = 0 if value == 0 else max(0, 2 - int(math.floor(math.log10(abs(value)))))
    return f"{value:.{min(digits, 6)}f}" + (f" {unit}" if unit in UNITS else "")


def _average(rec: ws.Record, column: str, start: float, length: float) -> float:
    """Time average over the drawn period."""
    m = (rec.t >= start) & (rec.t <= start + length)
    t, y = rec.t[m], rec.data[column][m]
    return float(np.sum((y[1:] + y[:-1]) / 2 * np.diff(t)) / (t[-1] - t[0]))


def _signals(rows, period, instants) -> list[str]:
    out = [period] if isinstance(period, str) else []
    for r in rows if isinstance(rows, list) else []:
        for key in ("curves", "gates", "conducts"):
            for c in (r.get(key) or []) if isinstance(r, dict) else []:
                name = c if isinstance(c, str) else c.get("signal") if isinstance(c, dict) else None
                if isinstance(name, str):
                    out.append(name)
    out += [i["signal"] for i in instants or [] if isinstance(i, dict) and isinstance(i.get("signal"), str)]
    return list(dict.fromkeys(s.strip() for s in out))


def read(path: Path, signals: list[str], window) -> ws.Record:
    """The wanted channels of one record inside a time window."""
    from .spec_run import SpecRunError, Wave
    if window is not None and (not isinstance(window, (list, tuple)) or len(window) != 2
                               or not all(type(t) in (int, float) and math.isfinite(t) for t in window) or window[0] >= window[1]):
        raise SheetError("window 写 [起点, 终点]（秒），起点小于终点")
    try:
        wave = Wave(path, {}, signals=signals, window=window)
        names = {s: Wave.resolve(wave.columns, s) for s in signals}
    except (SpecRunError, ValueError) as exc:
        raise SheetError(f"{path.name}：{exc}") from None
    t = np.asarray(wave.t, dtype=float)
    if len(t) < 3:
        raise SheetError(f"{path.name}：记录里采样点太少")
    a, b = (0, len(t)) if window is None else np.searchsorted(t, [window[0], window[1]])
    if b - a < 3:
        raise SheetError(f"{path.name}：时间窗里没有采样，记录的范围是 {t[0]:g}～{t[-1]:g} s")
    data = {c: np.asarray(wave.columns[c], dtype=float)[a:b] for c in dict.fromkeys(names.values())}
    if not all(np.all(np.isfinite(v)) for v in data.values()):
        raise SheetError(f"{path.name}：所选通道里有非有限数值")
    return ws.Record(path.name, t[a:b], data)


def plan(request: dict, *, open_record=None, periods: int = 1) -> tuple[list[ws.Panel], list[str]]:
    """Panels and remarks for a request {panels, rows, period, instants, spans, intervals}.

    What stands outside ``panels`` holds for every panel that does not say otherwise."""
    if not isinstance(request, dict) or set(request) - {"panels", "rows", "period", "instants", "spans", "intervals"}:
        raise SheetError("波形图的内容写 panels、rows、period、instants、spans、intervals")
    items = request.get("panels")
    if not isinstance(items, list) or not 1 <= len(items) <= ws.MAX_PANELS:
        raise SheetError(f"panels 写 1～{ws.MAX_PANELS} 个工况，每个 {{\"record\": 波形文件, \"title\": 标题}}")
    out, notes = [], []
    open_record = open_record or (lambda p: Path(p))
    for k, item in enumerate(items):
        if not isinstance(item, dict) or set(item) - PANEL_KEYS or not isinstance(item.get("record"), str):
            raise SheetError(f"panels[{k}] 写 record（波形文件），可加 {'、'.join(sorted(PANEL_KEYS - {'record'}))}")
        pick = lambda key: item[key] if key in item else request.get(key)
        rows_raw, period, wanted = pick("rows"), pick("period"), pick("instants")
        if not isinstance(period, str) or not period.strip():
            raise SheetError("period 写定周期用的信号，如 gate_S1_1：取它的上升沿作为周期起点")
        path = open_record(item["record"])
        title = item.get("title", "")
        if not isinstance(title, str) or len(title) > 120:
            raise SheetError(f"panels[{k}].title 须为不超过 120 字的文字")
        printed = [m[1].strip() for m in MEAN.finditer(title)]
        rec = read(path, list(dict.fromkeys(
            _signals(rows_raw, period, wanted if isinstance(wanted, list) else None) + printed)), item.get("window"))
        from .spec_run import SpecRunError, Wave

        def resolve(name, columns=tuple(rec.data)):
            try:
                return Wave.resolve(list(columns), name)
            except SpecRunError as exc:
                raise SheetError(str(exc)) from None
        start, length = ws.period_of(rec, resolve(period), -1 if period.startswith("-") else 1, periods)
        rows = ws.rows_from(rows_raw, resolve)
        analog = [c.column for r in rows for c in r.curves if c.kind != "gate"]
        if drift := ws.unsettled(rec, start, length, analog):
            notes.append(f"第 {k + 1} 个工况（{rec.name}）：{'、'.join(drift)} 相邻两个周期的差超过它自身起伏的 {ws.SETTLED:.0%}，还没有完全稳定，图上这个周期不能当稳态")
        one = ws.cut(rec, start, length, periods)
        if wanted is False:
            instants = []
        elif wanted is None or wanted is True:
            instants = ws.find_instants(one, rows)
        elif isinstance(wanted, list):
            instants = ws.chosen_instants(one, wanted, resolve)
        else:
            raise SheetError("instants 写 false（不标）、不写（自动找开关沿和导通起止），或逐个列出")
        if len(instants) > ws.MAX_INSTANTS:
            raise SheetError(f"第 {k + 1} 个工况：自动找到 {len(instants)} 个时刻，图上标不下；用 instants 列出要标的，或写 false")
        said = MEAN.sub(lambda m: _amount(_average(rec, resolve(m[1].strip()), start, length), resolve(m[1].strip())), title)
        said = said.replace("{fs}", _frequency(1 / length))
        panel = ws.Panel(one, rows, caption_text(said, f"panels[{k}].title", 200) if said.strip() else "", length, start, instants)
        panel.spans = _spans(pick("spans"), instants, f"第 {k + 1} 个工况")
        names = pick("intervals")
        if names is not None:
            if not isinstance(names, list):
                raise SheetError("intervals 写各段的名称，如 [\"I\", \"II\"]")
            panel.intervals = [caption_text(n, f"intervals[{i}]", 40) for i, n in enumerate(names)]
        out.append(panel)
    return out, notes


def _spans(raw, instants, where) -> list[dict]:
    """Dimension arrows between instants; "start" and "end" are the ends of the period."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 12:
        raise SheetError("spans 写尺寸箭头的列表：[{\"from\": \"t1\", \"to\": \"t4\", \"text\": 文字}]")
    places = {f"t{k}": x for k, (x, _) in enumerate(instants)} | {"start": 0.0, "end": 1.0}
    out = []
    for i, s in enumerate(raw):
        if not isinstance(s, dict) or set(s) != {"from", "to", "text"} or not isinstance(s["text"], str):
            raise SheetError(f"spans[{i}] 写 {{\"from\", \"to\", \"text\"}}")
        if missing := [s[key] for key in ("from", "to") if s[key] not in places]:
            raise SheetError(f"{where}：spans[{i}] 的 {'、'.join(map(str, missing))} 图上没有；有 {'、'.join(places)}")
        a, b = places[s["from"]], places[s["to"]]
        if a >= b:
            raise SheetError(f"spans[{i}]：{s['from']} 不在 {s['to']} 之前")
        out.append({"a": a, "b": b, "text": caption_text(s["text"], f"spans[{i}].text", 60)})
    return out


def draw(request: dict, style: dict, *, open_record=None, lang: str = "en", mark: str = "") -> Sheet:
    """The figure.  In titles {fs} is the measured switching frequency, {mean:signal} an average over the period."""
    panels, notes = plan(request, open_record=open_record, periods=style["waves"]["periods"])
    sheet = ws.draw(panels, style, lang=lang, mark=mark)
    sheet.notes[:0] = notes
    sheet.trace["records"] = [{"name": p.record.name, "t": p.start + p.record.t * p.period, "data": p.record.data} for p in panels]
    return sheet


__all__ = ["draw", "plan", "read"]
