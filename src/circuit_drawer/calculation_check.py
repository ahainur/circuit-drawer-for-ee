"""A designer's calculation sheet set against this circuit's own simulation record (独立核算，第 1 步).

Project rule 8 (2026-12-15) stopped the tool from growing formulas topology by topology: the calculation
comes from the outside model, the tool checks it independently.  This module is the first step of that plan
(owner's nod of 2026-12-21: 理论对仿真 and 应力余量 only, a mismatch is a prompt and blocks nothing).  It holds
no formula of any topology.

1. Theory against simulation.  Every number of the sheet names a recorded signal, a statistic, a value, a
   tolerance and one line of basis.  It is set against the reading of the same window of the record: 相符
   when the reading lies within the tolerance of the value, 不符 when it does not.
2. Stress margin.  Every rating the sheet gives for a part, with where the number comes from, is set against
   the peak or rms the record holds, by the margin rule of design_margin (one-sided: 5 % of the rating, or
   the row's own ``margin``): 余量够, 余量不够 (inside the rating, closer than the margin) or 超额定.

A row that cannot be read is 无法核对 with the reason, never counted as agreeing: a signal the record does
not hold, a window outside the record, a peak asked of an averaged-model record, a part the drawing lacks, a
stress that reads zero or negative (the signal points the other way, or nothing is connected there).

Nothing here runs a solver and nothing here grades.  "合格" stays the frozen grader's word; this answer is a
second column next to it.  Only a record that is this version's own run is read (initial_readings.runs: same
circuit, same run, same bytes): after any electrical edit the old waveform no longer speaks for the circuit, and
every row is 无法核对 until the case is run again.  Of this version's runs the newest one that was given the case
answers, or nothing does: an older batch may have run the same case name under other conditions (reviews of
2026-12-21 and 12-23: a 24 V batch answered 相符 for a 21 V one whose waveform was gone, then for one whose report
had lost the case's row).  Which cases a batch was given is what the design log says; a report that disagrees with
it holds the answer, it never makes the batch one that did not run the case.

The readings are waveform_readout.measure's, the ones measure_waveform gives without limits.  Its evidence
rules for a verdict (a half-step twin, 100 ms of whole cycles for an rms) are the grader's and are not
applied: a comparison with a hand calculation is not a verdict.  An rms is taken over the whole cycles
found in the window; when the fundamental found there is not the one the row states, a claim is 不符 and a
rating keeps its own word but is flagged, so the sheet is not 相符 either way.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
import csv
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
from uuid import uuid4

FORMAT = "circuit-drawer.calculation/1"
RESULT_FORMAT = "circuit-drawer.calculation-check/1"
JSON_FILE, PAGE_FILE = "calculation_check.json", "calculation_check.md"
# What a row may ask of a signal.  "pp" is the highest minus the lowest recorded value of the window (an
# inductor's ripple current, an output's ripple voltage as recorded); measure_waveform's ripple_vpp is the
# contest's scope reading (10 Hz coupling, 10 ms, 5 s wait) and is not that.
STATISTICS = ("mean", "min", "max", "abs_peak", "rms", "pp")
# A rating is a ceiling: it is set against a statistic that grows with stress.
RATING_STATISTICS = ("max", "abs_peak", "rms", "mean", "pp")
# An averaged-model record carries no switching ripple: only a mean can be checked on it.
ON_AVERAGED = ("mean",)
MAX_ROWS = 200
# A note names at most this many parts or channels of the circuit; a large circuit has hundreds.
MAX_NAMED = 30
# A tolerance wider than this share of the number makes "相符" say little; the row gets a remark, its
# verdict stays.
LOOSE_SHARE = 0.25
# The edge of a tolerance counts as inside: 5.1 - 5.0 is not exactly 0.1 in binary.
EDGE = 1e-12
AGREE, OFF, UNREAD = "相符", "不符", "无法核对"
WIDE, THIN, OVER = "余量够", "余量不够", "超额定"
FLAGGED = (OFF, THIN, OVER)
FREQUENCY_OFF = "频率不符"
# The statistics whose value outside the window says what the window left out (a start-up, a transition).
PEAKS = ("max", "abs_peak")
NOT_A_VERDICT = ("核算不改变合格判定：合格仍只由验收表的判定给。不符、余量不够、超额定是提示，要逐条看是计算错了"
                 "还是电路没按计算搭；电路错就改电路重跑，计算错就改计算表再核，不要放宽容差来凑")
NOT_CHECKED = ("读数取自单次仿真，没有做步长减半复核；有效值按取样窗里实测的整周期读，不套用验收的 100 ms 规则。"
               "通道是不是这只器件上的量由表里自己写，工具没有核对")
SHEET_KEYS = {"format", "title", "note", "case", "window", "claims", "ratings", "efficiency"}
CLAIM_KEYS = {"id", "signal", "statistic", "value", "tolerance", "unit", "basis", "window", "frequency_hz"}
RATING_KEYS = {"id", "device", "signal", "statistic", "rating", "unit", "source", "window", "margin",
               "frequency_hz"}


class SheetError(ValueError):
    """The calculation sheet itself cannot be used; the message lists every place to change."""


def _number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _text(x) -> bool:
    return isinstance(x, str) and bool(x.strip())


def _window(value, allow_all: bool):
    """(window or None, what is wrong with it or None)."""
    if value is None:
        return None, None
    if allow_all and value == "all":
        return "all", None
    if (isinstance(value, (list, tuple)) and len(value) == 2 and all(_number(x) for x in value)
            and 0 <= value[0] < value[1]):
        return [float(value[0]), float(value[1])], None
    return None, "window 写成 [起, 止]（秒，起小于止）" + ("，或 \"all\" 表示整段记录" if allow_all else "")


def parse(sheet) -> dict:
    """The sheet with defaults filled in, or SheetError naming every problem."""
    if not isinstance(sheet, dict):
        raise SheetError("计算表须是一个 JSON 对象")
    wrong = []
    if sheet.get("format") != FORMAT:
        wrong.append(f"format 须为 \"{FORMAT}\"")
    if extra := sorted(set(sheet) - SHEET_KEYS):
        wrong.append("不认识的栏目：" + "、".join(map(str, extra)) + "（可用的有 " + "、".join(sorted(SHEET_KEYS)) + "）")
    default, problem = _window(sheet.get("window"), False)
    if problem:
        wrong.append("表头的 " + problem)
    case = sheet.get("case")
    if case is not None and not _text(case):
        wrong.append("case 须是工况编号（字符串）")
    claims, ratings, seen = [], [], set()

    def rows(name, keys, statistics):
        given = sheet.get(name, [])
        if not isinstance(given, list):
            wrong.append(f"{name} 须是列表")
            return
        for index, row in enumerate(given, 1):
            where = f"{name} 第 {index} 条"
            if not isinstance(row, dict):
                wrong.append(f"{where}须是对象")
                continue
            if _text(row.get("id")):
                where += f"（{row['id']}）"
                if row["id"] in seen:
                    wrong.append(f"{where}的 id 重复")
                seen.add(row["id"])
            else:
                wrong.append(f"{where}缺 id")
            if extra := sorted(set(row) - keys):
                wrong.append(f"{where}有不认识的栏目：" + "、".join(map(str, extra)))
            signal = row.get("signal")
            if not _text(signal):
                wrong.append(f"{where}缺 signal（波形里的通道名，电压源电流这类反方向的在前面加 -）")
            elif ":" in signal:
                wrong.append(f"{where}的 signal 写通道名本身，不带 period_avg: 这类前缀：核算按记录的原始值读")
            if row.get("statistic") not in statistics:
                wrong.append(f"{where}的 statistic 须为 " + "、".join(statistics))
            if row.get("statistic") == "rms" and not (_number(row.get("frequency_hz")) and row["frequency_hz"] > 0):
                wrong.append(f"{where}读有效值要给 frequency_hz（这个量的基波频率，例如开关频率）")
            if row.get("unit") is not None and not isinstance(row["unit"], str):
                wrong.append(f"{where}的 unit 须是字符串")
            own, problem = _window(row.get("window"), name == "ratings")
            if problem:
                wrong.append(f"{where}的 " + problem)
            yield where, row, own

    for where, row, own in rows("claims", CLAIM_KEYS, STATISTICS):
        if not _number(row.get("value")):
            wrong.append(f"{where}缺 value（算出来的数）")
        if not (_number(row.get("tolerance")) and row["tolerance"] > 0):
            wrong.append(f"{where}缺 tolerance（容差，正数，单位和 value 相同）")
        if not _text(row.get("basis")):
            wrong.append(f"{where}缺 basis（一句话说明这个数怎么算出来的）")
        if own is None and default is None:
            wrong.append(f"{where}没有取样窗：在表头写 window，或在这一条写 window")
        claims.append({**row, "window": own or default})
    for where, row, own in rows("ratings", RATING_KEYS, RATING_STATISTICS):
        if not _text(row.get("device")):
            wrong.append(f"{where}缺 device（图上这只器件的编号）")
        if not (_number(row.get("rating")) and row["rating"] > 0):
            wrong.append(f"{where}缺 rating（额定值，正数）")
        if not _text(row.get("source")):
            wrong.append(f"{where}缺 source（额定值的出处：型号和手册里的参数名）")
        if row.get("margin") is not None and not (_number(row["margin"]) and row["margin"] >= 0):
            wrong.append(f"{where}的 margin 是要留的余量，单位和额定值相同，须为非负数")
        ratings.append({**row, "window": own or "all"})
    if not claims and not ratings and not wrong:
        wrong.append("claims 和 ratings 都是空的：没有可核的内容")
    if len(claims) + len(ratings) > MAX_ROWS:
        wrong.append(f"一张表最多 {MAX_ROWS} 条")
    if wrong:
        raise SheetError(f"计算表有 {len(wrong)} 处要改：" + "；".join(f"{i}、{w}" for i, w in enumerate(wrong, 1)))
    return {"title": sheet.get("title"), "case": case, "claims": claims, "ratings": ratings,
            "efficiency": sheet.get("efficiency"),
            "sha256": hashlib.sha256(json.dumps(sheet, ensure_ascii=False, sort_keys=True).encode()).hexdigest()}


# ---------------------------------------------------------------- which record speaks for this version
def _of(run, case: dict) -> dict:
    """Which run and which case of it, for the answer: a reading without them cannot be looked up again."""
    event, values = run.event, case.get("values")
    return {"case": case.get("id"), "values": values if isinstance(values, dict) else None, "run": _name(event),
            "tool": event["tool"] if _text(event.get("tool")) else "没有记下的工具", "at": _when(event)}


def _when(event: dict) -> str:
    return event["at"] if _text(event.get("at")) else "没有记下时间"


def _folder(event: dict) -> str | None:
    """The folder of a batch, by the design log."""
    file = event.get("report_file")
    return Path(file.replace("\\", "/")).parent.name if _text(file) else None


def _name(event: dict) -> str:
    return _folder(event) or (f"run-{event['run_id']}" if _text(event.get("run_id")) else "目录没有记下的一次仿真")


def _valued(values) -> str:
    """A case's own numbers in words: input_voltage 21，…"""
    return "，".join(f"{name} {value:g}" for name, value in (values or {}).items() if _number(value))


NO_STAND_IN = "。更早的记录不拿来顶替；把这个工况重跑一次再核"


def _record(ws, candidate, want: str | None, candidate_id: str | None = None) -> dict:
    """The newest run of this version that was given the wanted case, whatever became of its files.

    {"state": "current", "path", "averaged", ...} when that run's waveform is sound; "failed" or "unverified"
    with a "note" when the case did not finish or its waveform cannot be used.  An older run never stands in for
    it: the older one may have run the same case name under other conditions, and its reading would look current.
    So a run is passed over only when it is certain that it was not given the case (Run.given, from the design
    log): one whose report and log disagree, or whose circuit can no longer be told, is where the search ends.
    "other-case": runs of this version exist and none was given the case.  "old": only runs of other versions.
    "none": no run at all.  "later_spec" beside "current": a later batch of this version, not given the case, ran
    under another spec.  "asked_later" beside "unverified": the run that ended last is not the one asked for last,
    and the two were given the case under different conditions (_asked_later)."""
    from . import circuit_topology, initial_readings
    table = circuit_topology.with_control(candidate.table, candidate.base_dir)
    older, seen, single, remarks, later = None, [], False, [], None
    # the log before the runs are gone through: a batch entered while they are is still a newer one to name.  Only
    # the entries that count as a run there: a batch whose entry got garbled has to be named too
    entries = [event for event in ws.design_log.load()["events"] if initial_readings.is_run(event)]
    logged = {_folder(event) for event in entries}
    history = initial_readings.runs(ws, candidate, table, candidate_id=candidate_id)
    for state, found in history:
        whose = ""
        if state == "old":
            older = older or found
            continue
        if state == "lost":
            event, why = found
            found = initial_readings.lost(event, f"这次仿真的记录缺失、损坏或自相矛盾（{why}）")
            if candidate_id is None or event.get("candidate_id") != candidate_id:
                whose = f"的记录缺失、损坏或自相矛盾（{why}），认不出跑的是不是这一版电路"
        batch = not found.single
        listed = [case["id"] for case in found.cases or [] if isinstance(case.get("id"), str)]
        whole = list(dict.fromkeys([*found.designed, *found.given, *listed]))
        if want is None and not whose and len(whole) > 1:
            # how many cases the design has is a fact of the batch and its spec, not of the files that are left
            raise ValueError(f"这一版电路最近的批量仿真有 {len(whole)} 个工况（{'、'.join(whole)}）。"
                             "一张计算表对一个工况：在表里写 case，或调用时给 case")
        if want is not None and found.gave(want) is False:
            if whose:
                continue                              # whosever circuit it was, the case was not in it
            seen.extend(c for c in found.given if c not in seen)
            single, later = single or not batch, later or (found.event if batch else None)
            remarks.append(f"之后（{_when(found.event)}）这一版电路还跑过一次 {found.event.get('tool')}，"
                           f"里面没有工况 {want}，所以读的是更早那一批")
            continue
        name = want if want is not None else whole[0] if whole else None
        rows = [case for case in found.cases or [] if case.get("id") == name]
        case = rows[0] if len(rows) == 1 else {"id": name}
        of = _of(found, case)
        where = f"{of['at']} 由 {of['tool']} 跑的 {of['run']}" + (f" 的工况 {of['case']}" if of["case"] else "")
        if whose:
            return {"state": "unverified", **of, "note": f"最近一次仿真（{of['at']} 由 {of['tool']} 跑的 {of['run']}）{whose}{NO_STAND_IN}"}
        if found.doubt or found.open or len(rows) != 1:
            why = found.doubt or found.open or "报告里找不到这个工况"
            return {"state": "unverified", **of, "note": f"最近一次（{where}）的记录对不上，不能用：{why}{NO_STAND_IN}"}
        if not case.get("ok"):
            budget = case.get("budget")
            why = str(case.get("error") or isinstance(budget, dict) and budget.get("refused") or "报告里没有写原因")
            return {"state": "failed", **of, "note": f"最近一次（{where}）没有跑成：{_line(why)}{NO_STAND_IN}"}
        try:
            path, averaged = found.read(case["id"])
        except initial_readings.Unreadable as exc:
            return {"state": "unverified", **of, "note": f"最近一次（{where}）的波形不能用：{exc.plain.removeprefix('的')}{NO_STAND_IN}"}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return {"state": "unverified", **of, "note": f"最近一次（{where}）的波形读不出来：{_line(exc)}{NO_STAND_IN}"}
        if conflict := _asked_later(entries, history, found, case, want, path):
            rival, tied = conflict
            order = "与它的提出序号重复" if tied else "比它更晚提出"
            mine, other = (_valued(x["values"]) or ("单次仿真，按电路自己的设置" if x["tool"] == "simulate_candidate"
                                                    else "工况取值读不出来") for x in (of, rival))
            return {"state": "unverified", **of, "asked_later": rival,
                    "note": f"设计日志里排在最后的是 {where}（{mine}），排在前面的 {rival['run']}（{other}）{order}。"
                            "两次的工况取值、网表或记录无法确认一致，分不清现在该以哪次为准。"
                            + ("写明 case，或" if want is None else "") + "把要核的工况重跑一次再核"}
        remarks += _unlogged(ws, logged, of["at"], name)
        digests = [event.get("spec_sha256") if event else None for event in (found.event, later)]
        out = {"state": "current", **of, "path": Path(path), "averaged": bool(averaged), "remarks": remarks}
        if later and digests[0] != digests[1] and all(map(_text, digests)):
            out["later_spec"] = {"run": _folder(later), "at": _when(later), "spec_sha256": digests[1]}
        return out
    if seen or single:
        have = "、".join(seen) + ("，另有不分工况的单次仿真" if single else "") if seen else "只有不分工况的单次仿真"
        return {"state": "other-case", "cases": seen,
                "note": f"这一版电路的仿真记录里没有工况 {want}（{'有：' if seen else ''}{have}）。"
                        "把 case 写成已有的工况，单次仿真就不写 case；或先把这个工况跑出来再核"}
    if older is not None:
        event = older["event"]
        changed = "、".join(older["changes"][:6]) or "未能定位到具体字段"
        return {"state": "old", "changes": older["changes"][:20],
                "note": f"最近的仿真记录（{event.get('at', '')}，{event.get('tool')}）{older['what']}，改动有 {changed}。"
                        "旧波形不代表这一版电路，用这一版重跑后再核"}
    return {"state": "none", "note": "这一版电路还没有仿真记录。先 run_design_cases 或 simulate_candidate，再核"}


def _same_run(run, path, case, other, row) -> bool:
    """A different bench can apply the same values to a different load. Validate both records independently."""
    from . import run_records
    if run.single != other.single or row.get("values") != case.get("values") or not row.get("ok"):
        return False

    def key(wave):
        return json.loads(Path(wave).with_name(run_records.KEY_FILE).read_bytes())["key"]

    try:
        second, _ = other.read(row["id"])
        # Both single runs have already been checked against this candidate's own deck.
        return run.single or key(path) == key(second)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _asked_later(entries: list[dict], older, run, case: dict, want: str | None, path) -> tuple[dict, bool] | None:
    """A conflicting run that ended first and was requested later, or shares a number from an older server.
    Return its record and whether the numbers were tied. Only provably equivalent runs can be interchanged.

    The log is in the order the runs ended, and two may go at once: a batch started for 24 V and left running
    ends after the one asked for once the spec said 21 V.  Which of them is meant now the log cannot tell.  Under
    the same conditions it is no matter: the same circuit gives the same reading.  Entries written before the
    number was (DesignLog.ask) say nothing of this, and the clock is not asked: it can be set back."""
    mine = run.event.get("asked")
    if type(mine) is not int:
        return None
    names = {_name(event) for event in entries if type(event.get("asked")) is int and event["asked"] >= mine}
    names.discard(_name(run.event))
    for state, found in older if names else ():
        if state == "lost":
            from .initial_readings import lost
            found = lost(*found)
        if state == "old" or _name(found.event) not in names or want is not None and found.gave(want) is False:
            continue
        rows = [row for row in found.cases or [] if want is None or row.get("id") == want]
        plain = not found.doubt and not found.open and len(rows) == 1
        if not plain or not _same_run(run, path, case, found, rows[0]):
            return _of(found, rows[0] if plain else {"id": want}), found.event.get("asked") == mine
    return None


def _unlogged(ws, logged: set[str], since: str | None, case: str | None) -> list[str]:
    """A remark for the batches begun after the run that answers and not entered in the design log (still
    running, cancelled or broken off).  Whose circuit they ran is not known until they end, so this is no reason
    to refuse the reading, only to say that a newer one may be on its way."""
    try:
        begun = datetime.fromisoformat(str(since).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return []
    found = []
    for folder in ws.output_dir.glob("cases-*"):
        try:
            if folder.name not in logged and (case is None or (folder / case).is_dir()) and folder.stat().st_mtime > begun:
                found.append(folder.name)
        except OSError:
            continue
    return [f"这份读数之后还开始过没有记进设计日志的批量仿真（{'、'.join(sorted(found)[:3])}），可能还在跑，也可能被取消或中断。"
            "跑完后再核一次"] if found else []


def _line(text, limit: int = 160) -> str:
    return " ".join(str(text).split())[:limit]


# ---------------------------------------------------------------- reading one row off the record
class _Record:
    """The columns the sheet asks for, read once."""

    def __init__(self, path: Path, signals: list[str]):
        from . import spec_run
        with path.open(encoding="utf-8-sig", newline="") as stream:
            header = next(csv.reader(stream), [])
        self.missing, found = {}, []
        for signal in dict.fromkeys(signals):
            try:
                spec_run.Wave.resolve(header[1:], signal)
                found.append(signal)
            except spec_run.SpecRunError:
                more = f" 等 {len(header) - 1} 个" if len(header) - 1 > MAX_NAMED else ""
                self.missing[signal] = ("波形里没有通道 " + signal.lstrip("-") + "（有："
                                        + "、".join(header[1:MAX_NAMED + 1]) + more + "）。给这个量加测点后重跑")
        self.wave = spec_run.Wave(path, {}, signals=found) if found else None
        self.span = [self.wave.t[0], self.wave.t[-1]] if self.wave else None

    def outside(self, row: dict) -> dict | None:
        """What the row's window leaves out of the record: None when no sample lies outside it, else the peak of
        those samples alone {"reading", "at_s"} (nothing in it for a statistic that is no peak)."""
        from . import waveform_readout
        if row["window"] == "all":
            return None
        t, (a, b) = self.wave.t, row["window"]
        slack = waveform_readout.clock_tol(max(abs(b), abs(self.span[1])))
        left = [*range(bisect_left(t, a - slack)), *range(bisect_right(t, b + slack), len(t))]
        if not left:
            return None
        if row["statistic"] not in PEAKS:
            return {}
        y, size = self.wave.column(row["signal"]), abs if row["statistic"] == "abs_peak" else float
        at = max(left, key=lambda k: size(y[k]))
        return {"reading": float(size(y[at])), "at_s": float(t[at])}

    def unit(self, signal: str) -> str:
        from .waveforms import column_defaults
        return column_defaults(self.wave.resolve(self.wave.columns, signal))["unit"]

    def read(self, row: dict, averaged: bool) -> dict:
        """{"value", "window_s", "unit", ...} or {"why": words}."""
        from . import waveform_readout
        signal, statistic = row["signal"], row["statistic"]
        if signal in self.missing:
            return {"why": self.missing[signal]}
        if averaged and statistic not in ON_AVERAGED:
            return {"why": "这份记录是平均模型，没有开关纹波，只能核平均值；峰值、有效值、峰峰值要用开关模型重跑后再核"}
        unit = self.unit(signal)
        if _text(row.get("unit")) and unit and row["unit"].strip() != unit:
            return {"why": f"单位对不上：表里写 {row['unit'].strip()}，波形通道 {signal.lstrip('-')} 的单位是 {unit}"}
        window = self.span if row["window"] == "all" else row["window"]
        slack = waveform_readout.clock_tol(max(abs(window[1]), abs(self.span[1])))
        if window[0] < self.span[0] - slack or window[1] > self.span[1] + slack:
            return {"why": f"取样窗 {window[0]:g}～{window[1]:g} s 超出记录范围 {self.span[0]:g}～{self.span[1]:g} s"}
        trace = {signal: self.wave.column(signal)}

        def one(kind, **more):
            return waveform_readout.measure(self.wave.t, trace, kind, window, unit=unit, **more)
        if statistic == "pp":
            high, low = one("max"), one("min")
            if high["value"] is None or low["value"] is None:
                return {"why": "，".join(dict.fromkeys(high["missing"] + low["missing"])) or "没有读到数"}
            return {"value": high["value"] - low["value"], "unit": unit, "window_s": high["window_s"],
                    "at_s": [low["channels"][signal]["points"][0][0], high["channels"][signal]["points"][0][0]]}
        got = one(statistic, **({"frequency_hz": row["frequency_hz"]} if statistic == "rms" else {}))
        if got["value"] is None:
            return {"why": "，".join(got["missing"]) or "没有读到数"}
        out = {"value": got["value"], "unit": unit, "window_s": got["window_s"]}
        if statistic == "rms":
            if not got.get("cycles"):
                return {"why": f"取样窗里找不到 {row['frequency_hz']:g} Hz 附近的整周期，有效值读不出来"}
            a, b = got["window_s"]
            samples = bisect_right(self.wave.t, b) - bisect_left(self.wave.t, a)
            out.update(cycles=got["cycles"], measured_hz=got["measured_hz"], samples_per_cycle=samples / got["cycles"],
                       frequency={"stated_hz": row["frequency_hz"], "measured_hz": got["measured_hz"],
                                  "off": "frequency_mismatch" in got})
        elif points := got["channels"][signal].get("points"):
            out["at_s"] = points[0][0]
        return out


def _show(value, unit: str) -> str:
    return "无" if value is None else f"{value:.4g}" + (f" {unit}" if unit else "")


# what of a reading goes into its row beside the number
KEPT = ("window_s", "at_s", "cycles", "measured_hz", "samples_per_cycle", "frequency")


def _frequency_off(row: dict) -> str:
    """The words when the fundamental measured is not the one the row states, else ""."""
    found = row.get("frequency") or {}
    return (f"实测基波 {found['measured_hz']:.4g} Hz，表里写的是 {found['stated_hz']:g} Hz：电路没有运行在计算表写的频率上"
            if found.get("off") else "")


def _claim(row: dict, got: dict) -> dict:
    out = {"id": row["id"], "signal": row["signal"], "statistic": row["statistic"], "claimed": row["value"],
           "tolerance": row["tolerance"],
           "tolerance_share": row["tolerance"] / abs(row["value"]) if row["value"] else None,
           "basis": row["basis"].strip()}
    if "why" in got:
        return {**out, "verdict": UNREAD, "note": got["why"]}
    reading, unit = got["value"], got["unit"] or (row.get("unit") or "").strip()
    deviation = reading - row["value"]
    off = abs(deviation) > row["tolerance"] * (1 + EDGE) or bool(_frequency_off(got))
    notes = []
    if off:
        notes.append(_frequency_off(got) or
                     f"仿真 {_show(reading, unit)}，计算 {_show(row['value'], unit)} ± {_show(row['tolerance'], unit)}，"
                     f"差 {_show(deviation, unit)}")
    if not row["value"]:
        notes.append("计算值是 0，容差没有相对数可比，只按绝对量核")
    elif row["tolerance"] > LOOSE_SHARE * abs(row["value"]):
        notes.append(f"容差是数值的 {out['tolerance_share'] * 100:.0f}%，这条相符说明不了多少")
    out.update(verdict=OFF if off else AGREE, reading=reading, deviation=deviation, unit=unit,
               **{k: got[k] for k in KEPT if k in got})
    if notes:
        out["note"] = "；".join(notes)
    return out


def _margin(reading, row, unit):
    """(design_margin's answer, the word for it) of one reading against the row's rating."""
    from . import design_margin
    graded = design_margin.grade(reading, None, row["rating"], explicit=row.get("margin"), unit=unit)
    return graded, {"wide": WIDE, "thin": THIN, "over": OVER}[graded["class"]]


def _rating(row: dict, got: dict, devices, outside: dict | None = None, other_way: float | None = None) -> dict:
    """``outside``: what the row's window leaves out of the record (_Record.outside).
    ``other_way``: the largest value the signal takes in the opposite direction within the window."""
    out = {"id": row["id"], "device": row["device"], "signal": row["signal"], "statistic": row["statistic"],
           "rating": row["rating"], "source": row["source"].strip()}
    if row["device"] not in devices:
        names = sorted(devices)
        more = f" 等 {len(names)} 只" if len(names) > MAX_NAMED else ""
        return {**out, "verdict": UNREAD,
                "note": f"图上没有 {row['device']} 这只器件（有：" + "、".join(names[:MAX_NAMED]) + more + "）"}
    if "why" in got:
        return {**out, "verdict": UNREAD, "note": got["why"]}
    reading, unit = got["value"], got["unit"] or (row.get("unit") or "").strip()
    out.update(reading=reading, unit=unit, **{k: got[k] for k in KEPT if k in got})
    if reading <= 0:
        # a stress of nothing leaves the whole rating as margin whatever the rating is
        return {**out, "verdict": UNREAD,
                "note": f"读数 {_show(reading, unit)}：这个方向上没有应力，和额定值比不出余量。检查 signal 的正负号和测点，"
                        "两个方向都要管就用 abs_peak"}
    graded, verdict = _margin(reading, row, unit)
    head = f"仿真 {_show(reading, unit)}，额定 {_show(row['rating'], unit)}"
    if verdict == OVER:
        notes = [f"{head}，超出 {_show(-graded['margin'], unit)}"]
    else:
        notes = [f"{head}，还有 {_show(graded['margin'], unit)}，要留 {_show(graded['needed'], unit)}"
                 + ("" if verdict == WIDE else "：离额定值太近")]
    if words := _frequency_off(got):
        notes.append(words + "（有效值按实测的整周期读）")
    if other_way is not None and other_way > reading * (1 + EDGE):
        notes.append(f"反方向更大，到 {_show(other_way, unit)}：额定值若不分方向，用 abs_peak")
    if outside:
        word = _margin(outside["reading"], row, unit)[1]
        out["outside_window"] = {**outside, "verdict": word}
        notes.append(f"只核取样窗；窗外的记录里最高 {_show(outside['reading'], unit)}（{outside['at_s']:.4g} s），"
                     + (f"按它算是{word}" if word != WIDE else "也够"))
    elif outside is not None:
        notes.append("只核取样窗，窗外的起动和过渡过程没有核")
    out.update(verdict=verdict, margin=graded["margin"], needed=graded["needed"], note="；".join(notes))
    return out


def _devices(candidate) -> dict[str, str]:
    """{id: kind} of the parts of the drawing, those inside its modules included."""
    table = candidate.table
    kinds = {e["id"]: e.get("kind") for e in table.get("elements", [])
             if isinstance(e, dict) and isinstance(e.get("id"), str)}
    if "modules" in table:
        from . import connection_baseline
        try:
            kinds.update({name: item.get("kind") for name, item in
                          connection_baseline.describe(table, candidate.profile)["devices"].items()})
        except (ValueError, KeyError, TypeError):
            pass
    return kinds


def _unrated(candidate, devices: dict[str, str], rated: set[str]) -> list[str]:
    """The parts of the power circuit that carry a datasheet limit and have no row in the sheet: a stress nobody
    wrote down was not checked, and the answer has to say so.  The test bench's own parts are left out."""
    from . import design_flow, stress_table
    limited = {*stress_table.SWITCHES, *stress_table.RECTIFIERS, "L", "C", "transformer"}
    bench = design_flow.bench_parts(candidate.table)
    return [name for name, kind in devices.items() if kind in limited and name not in bench and name not in rated]


# ---------------------------------------------------------------- the whole sheet
def check(ws, candidate, sheet: dict, case: str | None = None, candidate_id: str | None = None) -> dict:
    """The sheet's rows against the newest run of this version that was given the case."""
    if candidate.kind != "circuit":
        raise ValueError("计算表核的是电路的仿真：请给电路的 candidate_id，不是控制框图的")
    parsed = parse(sheet)
    if case and parsed["case"] and case != parsed["case"]:
        raise ValueError(f"计算表里写的工况是 {parsed['case']}，调用时给的 case 是 {case}：两处要一致，或者只写一处")
    record = _record(ws, candidate, case or parsed["case"], candidate_id)
    rows = [*parsed["claims"], *parsed["ratings"]]
    data = _Record(record["path"], [row["signal"] for row in rows]) if record["state"] == "current" else None

    def read(row, **other):
        return data.read({**row, **other}, record["averaged"]) if data else {"why": record["note"]}

    def rated(row):
        got, outside, other_way = read(row), None, None
        if "value" in got:
            outside = data.outside(row)
            if row["statistic"] == "max":
                other_way = -read(row, statistic="min")["value"]
        return _rating(row, got, devices, outside, other_way)
    devices = _devices(candidate)
    claims = [_claim(row, read(row)) for row in parsed["claims"]]
    ratings = [rated(row) for row in parsed["ratings"]]
    both = [*claims, *ratings]
    verdicts = [row["verdict"] for row in both]
    counts = {word: verdicts.count(word) for word in (AGREE, OFF, WIDE, THIN, OVER, UNREAD) if word in verdicts}
    # a claim at another frequency is 不符 by itself; a rating keeps its word, so the mismatch is counted beside it
    if other := sum(1 for row in ratings if _frequency_off(row)):
        counts[FREQUENCY_OFF] = other
    flagged = [row["id"] for row in both if row["verdict"] in FLAGGED or _frequency_off(row)]
    unread = [row["id"] for row in both if row["verdict"] == UNREAD]
    beyond = [row["id"] for row in ratings if (row.get("outside_window") or {}).get("verdict") in FLAGGED]
    status = OFF if flagged else UNREAD if unread else AGREE
    if record["state"] != "current":
        text = "无法核对：" + record["note"]
    else:
        text = "，".join(f"{count} 条{word}" for word, count in counts.items())
        if flagged:
            text += "。要看的：" + "、".join(flagged)
        if beyond:
            text += "。取样窗之外（起动或过渡过程）贴近或超过额定值的：" + "、".join(beyond) + "，没有计入结论"
        if record.get("case"):
            text += f"。读的是 {record.get('run')} 的工况 {record['case']}（{_valued(record.get('values')) or '报告里没有写取值'}）"
        if spec := record.get("later_spec"):
            text += (f"。这一版电路后来又按另一份指标表跑过（{spec['at']} 的 {spec['run']}，没有跑这个工况）：上面的读数没有证明适用于"
                     f"后来的指标表，要按它下结论，先用它把 {record['case']} 跑出来再核")
    notes = [NOT_A_VERDICT, NOT_CHECKED, *record.get("remarks", [])]
    unrated = _unrated(candidate, devices, {row["device"] for row in parsed["ratings"]})
    if unrated:
        more = f" 等 {len(unrated)} 只" if len(unrated) > MAX_NAMED else ""
        notes.append("表里没有写额定值、应力没有核的器件：" + "、".join(unrated[:MAX_NAMED]) + more)
    if parsed["efficiency"] is not None:
        notes.append("efficiency 一栏这一版不核：功率平衡属于独立核算的第 2 步，还没有做")
    shown = {key: record[key] for key in ("state", "note", "tool", "at", "run", "case", "values", "changes", "cases",
                                          "later_spec", "asked_later")
             if record.get(key) is not None}
    if data:
        shown.update(case=record["case"], waveforms=str(record["path"]),
                     model="average" if record["averaged"] else "switching", span_s=data.span)
    result = {"format": RESULT_FORMAT, "status": status, "text": text, "counts": counts, "flagged": flagged,
              "unread": unread, "beyond_window": beyond, "unrated": unrated, "record": shown, "claims": claims,
              "ratings": ratings, "notes": notes, "sheet": {"title": parsed["title"], "sha256": parsed["sha256"]}}
    folder = ws._path(ws.output_dir / ("calculation-" + uuid4().hex))
    folder.mkdir(parents=True)
    (folder / PAGE_FILE).write_text(page(result), encoding="utf-8")
    result["files"] = [str(folder / JSON_FILE), str(folder / PAGE_FILE)]
    (folder / JSON_FILE).write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return result


def page(result: dict) -> str:
    """The check as a page a person reads: numbered paragraphs, then one table per kind of row."""
    record = result["record"]
    out = ["# 计算表核算" + (f"：{result['sheet']['title']}" if result["sheet"].get("title") else ""), ""]
    out.append(f"1、结论：{result['status']}。{result['text']}。")
    values = _valued(record.get("values"))
    if record["state"] == "current":
        case = f"工况 {record['case']}" + (f"（{values}）" if values else "") + "，" if record.get("case") else ""
        model = "平均模型" if record["model"] == "average" else "开关模型"
        span = f"记录范围 {record['span_s'][0]:g}～{record['span_s'][1]:g} s，" if record.get("span_s") else ""
        out.append(f"2、读的是这一版电路自己的仿真记录：{case}{model}，{record['at']} 由 {record['tool']} 跑出（{record.get('run')}），"
                   f"{span}文件 `{record['waveforms']}`。")
    else:
        out.append("2、没有可读的记录：" + record["note"] + "。" + (f"这个工况的定义：{values}。" if values else ""))
    for number, note in enumerate(result["notes"], 3):
        out.append(f"{number}、{note}。")

    def when(row):
        at = row.get("at_s")
        if isinstance(at, list):
            return "、".join(f"{x:.6g}" for x in at)
        if at is not None:
            return f"{at:.6g}"
        window = "～".join(f"{x:.6g}" for x in row["window_s"]) if row.get("window_s") else ""
        return window + (f"（{row['cycles']} 个周期，每周期约 {row['samples_per_cycle']:.0f} 点）" if row.get("cycles") else "")

    def allowed(row, unit):
        share = row["tolerance_share"]
        return _show(row["tolerance"], unit) + (f"（{share * 100:.3g}%）" if share is not None else "（计算值为 0）")

    def cell(text):
        return str(text).replace("|", "／").replace("\n", " ")
    if result["claims"]:
        out += ["", "## 理论对仿真", "", "| 编号 | 通道 | 统计 | 计算值 | 容差 | 仿真读数 | 取样时刻或取样窗（s） | 结论 | 说明 | 计算依据 |",
                "|---|---|---|---|---|---|---|---|---|---|"]
        for row in result["claims"]:
            unit = row.get("unit", "")
            out.append("| " + " | ".join(cell(x) for x in (
                row["id"], row["signal"], row["statistic"], _show(row["claimed"], unit), allowed(row, unit),
                _show(row.get("reading"), unit), when(row), row["verdict"], row.get("note", ""), row["basis"])) + " |")
    if result["ratings"]:
        out += ["", "## 应力余量", "", "| 编号 | 器件 | 通道 | 统计 | 额定值 | 仿真读数 | 取样时刻或取样窗（s） | 结论 | 说明 | 额定值出处 |",
                "|---|---|---|---|---|---|---|---|---|---|"]
        for row in result["ratings"]:
            unit = row.get("unit", "")
            out.append("| " + " | ".join(cell(x) for x in (
                row["id"], row["device"], row["signal"], row["statistic"], _show(row["rating"], unit),
                _show(row.get("reading"), unit), when(row),
                row["verdict"] + ("，" + FREQUENCY_OFF if _frequency_off(row) else ""), row.get("note", ""),
                row["source"])) + " |")
    return "\n".join(out) + "\n"
