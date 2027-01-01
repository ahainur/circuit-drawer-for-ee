"""The page the owner reads at a checkpoint: a first screen of a few lines, and an appendix.

The owner is an electrical engineer who reads the page between other work.  What decides whether the
page is read at all is its first screen, so that holds only

1. what passes with margin,
2. what does not (one sentence and one waveform each),
3. what was not read or not run,
4. the one question the owner has to answer, with two to four options.

Below it: one table (each indicator once, its worst reading over the conditions that were run) and
the changes that really changed the circuit, in part names and engineering units.  Everything a
person only needs when checking the record goes to a second file, the appendix: the designer's long
note, every reading, every simulation that only moved a switch instant or a wire, the list of cases
not run again, file paths and identifiers.

Numbers are shown with four significant digits and an SI prefix (0.0013100000000000002 is 1.31 mΩ);
two values that would then read the same get as many digits as it takes to tell them apart.
"""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import quote

from . import bench_items, design_margin, undecided
from .waveform_source import UNACCEPTED

DIGITS = 4                  # significant digits of a shown value
DIGITS_MAX = 7              # ... when fewer would make "before" and "after" read the same
MAIN_ITEMS = 6              # things said about one change on the main page; the rest is in the appendix
MAIN_MOVED = 3              # readings named as better (or worse) per change on the main page
MAIN_BAD = 3                # failing items spelled out on the first screen; the table has them all
LIST_MAX = 12               # entries of a "not run again" list in a tool reply; the appendix has them all
SUMMARY_MAX = {"plan": 150, "results": 200, "figures": 200}     # characters of the designer's note on the page
QUESTION_MAX = 80
OPTION_MAX = 60
WHY_MAX = 120
OPTIONS = (2, 4)
TIGHTEST = (2, 3)           # the tightest margins the designer expects, on the plan page
TIGHTEST_MAX = 100          # characters of each

_PREFIXES = ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"),
             (1e-12, "p"), (1e-15, "f"))
KIND_UNIT = {"R": "Ω", "C": "F", "L": "H"}
# a setting of a part as the page names it, and its unit; settings not listed here (the device model
# and its fitting constants) are counted on the main page and listed in the appendix
FIELD = {"value": ("", None), "series_resistance": ("串联电阻", "Ω"), "series_inductance": ("串联电感", "H"),
         "parallel_capacitance": ("并联电容", "F"), "ron": ("导通电阻", "Ω"), "frequency": ("开关频率", "Hz"),
         "duty": ("占空比", ""), "dead_time": ("死区", "s"), "snubber_capacitance": ("吸收电容", "F"),
         "snubber_resistance": ("吸收电阻", "Ω")}
NAME_UNIT = {"控制采样频率": "Hz", "采样滤波": "s"}
TIMING = "state"
WIRING = "接线"
DIGESTS = (WIRING, "控制器", "反馈与驱动", "器件与引脚", "引脚分组", "器件模型", "器件延迟", "测点", "台架用途")
RANK = {"over": 0, "implausible": 1, "unread": 2, "thin": 3, "wide": 4}
# where a reading stands, worst first: the judging tool's verdict comes before the margin (a reading
# inside its limit that the tool has not passed is not a pass, and one outside that the tool has not
# failed is not a failure).  "delivered": the judging tool left it undecided, but the reading keeps its
# design margin and nothing says the number itself is wrong: by the owner's rule it is handed in with its
# value and waveform (delivered()).
# Bench items (bench_items.py, owner 2026-12-06): the simulation only estimates them and the bench measures
# them.  "bench_short": the estimate is outside its limit or short of its design margin (redesign);
# "bench_blank": no estimate yet; "bench": an estimate with margin, to be measured.  None of the three is a
# pass, and none of them is "no conclusion yet".
STANDING = ("fail", "bench_short", "open_over", "open_blank", "open_in", "thin", "bench_blank", "bench",
            "delivered", "good")
BENCH_TEXT = {"bench": "待实测，估算余量够", "bench_blank": "待实测，还没有估算"}
# Design first, evidence last (owner 2026-11-30, project rule 2): "余量够的项交读数和波形即可，改过设计仍贴着
# 限值的项才补精确证据".  A reading the judging tool leaves undecided only for want of datasheet worst-case
# values or of its accuracy checks (half step, three windows, the delta to the switching model, a precise
# window) is such an item when its margin is wide.  The verdict stays what the frozen tool said; the page
# stops listing these under "no conclusion" and stops asking the owner about each (weekly run of
# 2026-12-02: a 41.31 mV ripple under an 80 mV limit sat as "pending" for want of the output capacitor's
# worst-case ESR).  Not handed in this way: a reading of the circuit before its last change, of a run that
# did not finish, of a test set up differently from the problem, or a requirement with no indicator.
DELIVERABLE_CAUSES = (undecided.BENCH, undecided.ACCURACY)
# quantities only a switching model shows (README 第五节 2g): an averaged model reads them as nothing at all
SWITCHING_ONLY = ("output_ripple", "thd_input_current", "thd_output_voltage", "power_factor")
SWITCHING_NOTE = "只认开关模型"      # the judging tool's note on a start-up or switch-over reading of another model
# ... and on a reading of an indicator whose rule (spec_evidence.rule) asks for another model: "原题需要 switching
# 证据，当前为 average 仿真" (12-05 supercap 基本1b: an averaged 0.94 A, switching windows 1.14–1.18 A of 1.2 A)
EVIDENCE_NOTE = re.compile(r"需要 \w+ 证据，当前为 \w+ 仿真")
# A long case of run_design_cases run in two stages (two_stage.py): the averaged model over the whole case and the
# switching model in a window around every event and at both ends.  Owner 2026-12-03 (card "两段跑，短窗都够就算余量
# 够"): when every switching window read the quantity within its limits, agreeing at half step, and the margin over
# all those readings and the averaged one is wide, the row is handed in like a switching reading; it is still not a pass.
TWO_STAGE_TEXT = "平均模型跑全程、开关模型核每个事件的短窗"
STATUS_TEXT = {"pass": "合格", "fail": "不合格", "open": "未判定"}
WHY_OPEN_MAX = 70           # characters of the reason a reading is undecided, on the first screen
_HEX_ID = re.compile(r"\s*[（(]\s*[0-9a-fA-F]{7,64}\s*[）)]")
_NUMBER = re.compile(r"(?<![\w.])((?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?(?:meg|[fpnuµmkgt])?)(?![\w.])", re.I)


# ---------------------------------------------------------------- numbers
def number(value) -> float | None:
    """A component value as a float: a number, or a string with an engineering suffix ("20m")."""
    from .spice import SpiceError, number as parse
    try:
        return parse(value, "")
    except SpiceError:
        return None


def same(a, b) -> bool:
    """Two stored values that mean the same: "20m" and 0.02."""
    if a == b:
        return True
    x, y = number(a), number(b)
    return x is not None and x == y


def eng(x: float, unit: str | None = "", digits: int = DIGITS) -> str:
    """1.31 mΩ, 150 kHz, 47 µF.  Without a unit the number is only rounded."""
    if x == 0:
        return f"0 {unit}".strip()
    if not unit:
        return f"{x:.{digits}g}"
    for i, (scale, prefix) in enumerate(_PREFIXES):
        if abs(x) >= scale or i == len(_PREFIXES) - 1:
            shown = float(f"{x / scale:.{digits}g}")
            if abs(shown) >= 1000 and i:
                scale, prefix = _PREFIXES[i - 1]
                shown = float(f"{x / scale:.{digits}g}")
            return f"{shown:.{digits}g} {prefix}{unit}"
    return f"{x:.{digits}g} {unit}"


def shown(value, unit: str | None = "", digits: int = DIGITS) -> str:
    if value is None:
        return "（无）"
    x = number(value)
    return eng(x, unit, digits) if x is not None else str(value)


def pair(before, after, unit: str | None = "") -> tuple[str, str]:
    """Both values, with enough digits to tell them apart."""
    for digits in range(DIGITS, DIGITS_MAX + 1):
        a, b = shown(before, unit, digits), shown(after, unit, digits)
        if a != b or same(before, after):
            break
    return a, b


def tidy_conditions(text: str | None) -> str:
    """The conditions under test with every number in one spelling, so that "串 20m" and "串 0.02"
    are the same condition (they were kept apart, and every case then counted as not run again)."""
    def one(match):
        x = number(match[1])
        return match[1] if x is None else f"{x:.6g}"
    return _NUMBER.sub(one, text or "—")


def tidy_title(problem: str) -> str:
    """The problem's name without a commit or run identifier in brackets."""
    return _HEX_ID.sub("", problem or "").strip()


# ---------------------------------------------------------------- one change in words
def timetable(value, head: str) -> str:
    from .spice import SpiceError, switch_state
    if value is None:
        return "（无）"
    try:
        got = switch_state({TIMING: value}, head)
    except SpiceError:
        return str(value)
    if got is None:
        return "按占空比开关"
    if len(got) == 1:
        return "一直合着" if got[0][1] > 0.5 else "一直断开"
    steps = [f"{eng(t, 's')} {'合上' if level > 0.5 else '断开'}" for t, level in got[1:]]
    return ("先合着，" if got[0][1] > 0.5 else "") + "，".join(steps)


def _unit(head: str, field: str, kinds: dict | None) -> str | None:
    if field != "value":
        return FIELD.get(field, ("", None))[1]
    if kinds is None:
        # a log written before part kinds were kept: the part's letter, the way SPICE names parts
        return KIND_UNIT.get(head[:1].upper())
    return KIND_UNIT.get(kinds.get(head))


def _json(value):
    try:
        return json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return value


def _setpoint(value) -> str:
    got = _json(value)
    if isinstance(got, list) and len(got) == 2:
        return f"先 {shown(got[0])} 后 {shown(got[1])}（按时刻切换）"
    if isinstance(got, list):
        return "依次 " + "、".join(shown(v) for v in got) + "（按时刻切换）"
    if isinstance(got, dict) and isinstance(got.get("press"), list):
        return "、".join(eng(t, "s") for t in got["press"] if isinstance(t, (int, float))) or "（无）"
    if isinstance(got, dict):
        return "（参数表，见附录）"
    return shown(got)


def _is_new(items: list, head: str, added) -> bool:
    if not all(c["before"] is None for _, c in items):
        return False
    if added is not None:
        return head in added
    # a log written before new parts were marked: a part that arrives brings its value or its model;
    # a part that only gains a setting (a snubber on a switch that was there) does not
    return any(field in ("value", "model") for field, _ in items)


def describe(changed: list[dict], kinds: dict | None = None, *, limit: int | None = None,
             added: list | None = None) -> list[str]:
    """The changed design values in part names and units, one remark per part; parts changed alike
    (four switches to another frequency) share one.  limit: say at most this many things and count the
    rest (the main page); None says everything (the appendix, the tool's own reply)."""
    parts, order = {}, []
    for c in changed:
        head, dot, field = c["name"].partition(".")
        key = head if dot else c["name"]
        if key not in parts:
            order.append(key)
        parts.setdefault(key, []).append((field if dot else "", c))
    rank = {name: n for n, name in enumerate(FIELD)}
    new, moved, removed, timing, wiring = [], [], [], [], []      # (part, what is said of it)
    for head in order:
        items = sorted(parts[head], key=lambda item: rank.get(item[0], len(rank)))
        if head in DIGESTS:                                     # kept as a digest: nothing of it to show
            wiring.append(("", head + "改了"))
            continue
        if not items[0][0]:                                     # a set-point, a control constant
            c = items[0][1]
            kind = head.split(" ")[0]
            if kind in ("控制", "限幅"):
                moved.append((head, "的参数改了" if c["before"] is not None and c["after"] is not None
                              else "（新加）" if c["before"] is None else "（去掉）"))
            elif kind in ("给定", "给定切换时刻"):
                moved.append((head, f"{_setpoint(c['before'])} → {_setpoint(c['after'])}" if c["before"] is not None
                              else f"{_setpoint(c['after'])}（新设）"))
            else:
                a, b = pair(c["before"], c["after"], NAME_UNIT.get(kind))
                moved.append((head, f"{a} → {b}" if c["before"] is not None else f"{b}（新设）"))
            continue
        if all(c["after"] is None for _, c in items):
            removed.append(("去掉", head))
            continue
        fresh = _is_new(items, head, added)
        said, other = [], []
        for field, c in items:
            unit = _unit(head, field, kinds)
            if field == TIMING and fresh:
                said.append(timetable(c["after"], head))
            elif field == TIMING and c["before"] is None:
                other.append((field, c))                        # came with another device model
            elif field == TIMING:
                timing.append((head, f"动作时刻：{timetable(c['before'], head)} → {timetable(c['after'], head)}"))
            elif field not in FIELD:
                other.append((field, c))
            elif fresh:
                said.append((FIELD[field][0] + " " + shown(c["after"], unit)).strip())
            elif c["before"] is None:
                said.append(f"加{FIELD[field][0]} {shown(c['after'], unit)}")
            elif c["after"] is None:
                said.append(f"去掉{FIELD[field][0]}")
            else:
                a, b = pair(c["before"], c["after"], unit)
                said.append(f"{FIELD[field][0]} {a} → {b}".strip())
        if other and limit is None:
            said += [f"{f} {c['after']}" if fresh else f"{f} {shown(c['before'], None)} → {shown(c['after'], None)}"
                     for f, c in other]
        elif other and not fresh:
            said.append(f"器件模型参数改了 {len(other)} 项")
        if fresh:
            new.append((head, f"（{'，'.join(said)}）" if said else ""))
        elif said:
            moved.append((head, "、".join(said)))
    if new or removed:
        wiring = []                                             # a part came or went: the wiring had to change

    def together(rows, lead="", gap=" "):
        tails = {}
        for head, tail in rows:
            tails.setdefault(tail, []).append(head)
        return [f"{lead}{'、'.join(heads)}{gap if tail and not tail.startswith('（') else ''}{tail}".strip()
                for tail, heads in tails.items()]

    out = [*together(new, "加 "), *together(moved), *[f"去掉 {head}" for _, head in removed],
           *together(timing), *[tail for _, tail in wiring]]
    if limit is not None and len(out) > limit:
        out = out[:limit] + [f"另有 {len(out) - limit} 处（见附录）"]
    return out


def timing_only(event: dict) -> list[str]:
    """The switches of a change that moved nothing but switch instants.  Such a change is a change of the
    circuit like any other (a precharge bypass closed later changes the inrush); the tools use this to
    remind the designer that a switch of the test bench is declared in bench.fixtures, where its
    timetable is a condition under test and not a design value."""
    names = [c["name"] for c in event.get("changed", [])]
    if not names or not all(n.endswith("." + TIMING) for n in names):
        return []
    return [n.rpartition(".")[0] for n in names]


def moved(event: dict) -> list[dict]:
    return [e for e in event.get("effects", []) if e["trend"] != "same" or e["class_before"] != e["class_after"]]


def _name(indicator, labels: dict) -> str:
    label = labels.get(indicator)
    return f"{indicator} {label}" if label else str(indicator)


def outcome(event: dict, labels: dict | None = None, *, limit: int | None = MAIN_MOVED) -> str:
    """What a change did, in one line: the readings that moved, or what the designer reports."""
    cls, labels = design_margin.CLASS_TEXT, labels or {}

    def one(e):
        was, now = cls.get(e["class_before"], "—"), cls.get(e["class_after"], "—")
        where = f"（{tidy_conditions(e['under'])}）" if e.get("under") else ""
        return (f"{_name(e['indicator'], labels)}{where} {e['before']} → {e['after']}（"
                + (f"{was} → {now}" if was != now else f"仍然{now}") + "）" + ("　**改坏了**" if e.get("broke") else ""))

    def some(rows):
        said = "；".join(one(e) for e in (rows if limit is None else rows[:limit]))
        return said + (f"；等 {len(rows)} 项" if limit is not None and len(rows) > limit else "")

    got = moved(event)
    good = [e for e in got if e["trend"] == "better"]
    bad = [e for e in got if e["trend"] == "worse"]
    said = []
    if good:
        said.append("变好：" + some(good))
    if bad:
        said.append("变差：" + some(bad))
    if event.get("result"):
        said.append("设计者报告：" + event["result"])
    if said:
        return "。".join(said)
    if event.get("effects"):
        return "同一工况重跑后，读数没有变化"
    return "没有成套工况的读数可比，设计者也没有写结果"


def needs_result(event: dict) -> bool:
    """A change of the circuit that nothing on the record says the effect of."""
    return not moved(event) and not event.get("effects") and not event.get("result")


# ---------------------------------------------------------------- the readings of the design as it stands
def designs(runs: list[dict]) -> list[dict]:
    """The design each run was made on, {name: value} over everything that was changed in the log at some time (what
    is not there was not in that circuit).  The log keeps each change as before/after values, so the circuit of
    every run is rebuilt from them."""
    snapshots, design, base = [], {}, {}
    for n, e in enumerate(runs):
        given = e.get("changed")
        if given and not isinstance(given, list):
            design[f"（第 {n} 次运行改了什么没有记下）"] = n     # a change without its values: a design of its own
        for c in given if isinstance(given, list) else []:
            base.setdefault(c["name"], c.get("before"))          # what it was before it was first changed
            design[c["name"]] = c["after"]
        snapshots.append(dict(design))
    return [{k: v for k, v in {**base, **snap}.items() if v is not None} for snap in snapshots]


def versions(runs: list[dict]) -> list[int]:
    """The design each run was made on, as a number: runs of the same circuit share it, also when a change
    was undone later (a set-point stepped for one test and set back, a wire added and taken out again);
    "20m" and 0.02 are the same value."""
    seen, out = [], []
    for now in designs(runs):
        found = next((n for n, d in enumerate(seen)
                      if d.keys() == now.keys() and all(same(d[k], now[k]) for k in now)), None)
        if found is None:
            seen.append(now)
            found = len(seen) - 1
        out.append(found)
    return out


def bench_layout(conditions: str | None) -> tuple:
    """How the test bench was built, without its settings: the bench parts a run names and which of them
    carry a series resistance.  Csc 2.8 F and Csc 2.2 F are two settings of one bench; a source that loses
    its internal resistance (moved into the circuit as an inductor's resistance) is another bench."""
    items = [x.strip() for x in str(conditions or "").split("；") if x.strip() and x.strip() != "—"]
    return tuple(sorted((item.split(" ")[0], "（串" in item) for item in items))


def bench_settings(conditions: str | None) -> dict:
    """What the bench was set to, without how its series resistances were drawn: {"Csc": {"2.8"}} of
    "Csc 2.8（串 20m）".  "—" is a part whose value the table does not fix (a source set by each case)."""
    out = {}
    for item in str(conditions or "").split("；"):
        item = re.sub(r"（串[^）]*）", "", item).strip()
        name, _, value = item.partition(" ")
        if item and item != "—":
            out.setdefault(name, set()).add(value.strip() or "—")
    return out


def same_settings(old: str | None, new: str | None) -> bool:
    """Whether a run on the bench of new was made at every setting of the run on old.  A rebuilt bench
    replaces an old reading only then: moving an ESR into its own resistor while also going from 2.8 F to
    2.2 F still owes the 2.8 F case (both ends of the bank are tested by the problem).  A setting old did
    not fix ("Vac —") matches anything; one new does not fix matches any value of that part; a part old
    set and new does not name at all cannot be confirmed and is still owed."""
    have = bench_settings(new)
    return all(value == "—" or name in have and (value in have[name] or "—" in have[name])
               for name, values in bench_settings(old).items() for value in values)


def _readings(events: list[dict]):
    """(the run events, the design version of each, the version of the circuit as it stands)."""
    runs = [e for e in events if e.get("kind") == "run"]
    marks = versions(runs)
    return runs, marks, (marks[-1] if marks else 0)


def report_events(events: list[dict], bound: dict) -> list[dict]:
    """Select evidence for the bound spec, keeping every run's place and circuit changes for versions()."""
    digest = bound.get("spec_sha256")
    def belongs(event):
        return ((digest and event.get("spec_sha256") == digest)
                or event.get("report_file") == bound["report_file"])
    return [e if not e.get("report_file") or belongs(e) else
            {k: v for k, v in e.items() if k not in ("rows", "report_file", "all_cases", "indicators")}
            for e in events]


def _report_details(report_file: str | None) -> tuple[dict, dict]:
    """({case: {model, speedup}}, {(indicator, case): figure}) of a report on disk, for the rows of a log
    written before the log kept them; empty when the file is gone."""
    try:
        report = json.loads(Path(report_file).read_text(encoding="utf-8")) if report_file else {}
    except (OSError, ValueError):
        return {}, {}
    base = Path(report_file).parent
    cases = {c.get("id"): c for c in report.get("cases", []) if isinstance(c, dict)}
    figures = {}
    for r in report.get("results", []):
        if r.get("figure"):
            found = Path(r["figure"])
            figures[r.get("indicator"), r.get("case")] = str(found if found.is_absolute() else base / found)
    return cases, figures


def _completed(row: dict, event: dict, cache: dict) -> dict:
    """A logged row with the model, time compression and waveform its report has, when the log is older
    than the fields (design_page.delivered needs them)."""
    if {"model", "figure", "speedup"} <= row.keys() or not event.get("report_file"):
        return row
    if event["report_file"] not in cache:
        cache[event["report_file"]] = _report_details(event["report_file"])
    cases, figures = cache[event["report_file"]]
    ran = [cases[c] for c in str(row.get("case") or "").split(",") if c in cases]
    models = {c.get("model") for c in ran}
    extra = {}
    if "model" not in row and len(models) == 1 and None not in models:
        extra["model"] = models.pop()
    if "speedup" not in row and ran:
        extra["speedup"] = max(c.get("speedup") or 1 for c in ran)
    if "figure" not in row and figures.get((row.get("indicator"), row.get("case"))):
        extra["figure"] = figures[row["indicator"], row["case"]]
    return {**row, **extra}


def current_readings(events: list[dict], bound: list[dict] | None = None,
                     outside: list[dict] | None = None) -> list[dict]:
    """The latest reading of every indicator, case and condition under test on the circuit as it stands:
    every run made on this design counts, also one made before a change that was later undone.  Every
    recorded change counts: a part's value, a set-point, the wiring, and the timetable of any switch the
    bench does not declare as its own.  bound: the rows of the report the page is bound to, for a log that
    did not keep them.  outside: readings the designer took outside the batch table on this circuit and
    listed at the checkpoint (agent_tools registers them only after checking the circuit and the limits);
    a batch reading of the same indicator, case and conditions is newer evidence of the same thing and
    stands, the outside one is listed next to it otherwise."""
    runs, marks, now = _readings(events)
    latest, cache = {}, {}
    for e, version in zip(runs, marks):
        if version != now:
            continue
        under = tidy_conditions(e.get("conditions"))
        for r in e.get("rows") or []:
            latest[r["indicator"], r["case"], under] = {**_completed(r, e, cache), "under": under}
    have = {(indicator, case) for indicator, case, _ in latest}
    for r in bound or []:
        if (r["indicator"], r["case"]) not in have:
            latest[r["indicator"], r["case"], "—"] = {**r, "under": "—"}
    for r in outside or []:
        if r.get("supplement"):
            continue
        under = tidy_conditions(r.get("under"))
        latest.setdefault((r["indicator"], r["case"], under), {**r, "under": under, "outside": True})
    return list(latest.values())


def coverage(events: list[dict], outside: list[dict] | None = None) -> dict | None:
    """The cases of the spec the circuit as it stands has been run on, over every batch made of it under
    the spec of the last batch (several runs of a few cases each count together), and the cases whose
    every indicator has a reading listed from outside the batch table.  None for a log whose batches did
    not keep their cases: the bound report's own list is used then."""
    runs, marks, now = _readings(events)
    batches = [e for e, version in zip(runs, marks) if version == now and isinstance(e.get("all_cases"), dict)]
    if not batches:
        return None
    spec = batches[-1].get("spec_sha256")
    cases = batches[-1]["all_cases"]
    ran = {c for e in batches if e.get("spec_sha256") == spec for c in e.get("cases_run") or []}
    read = {(r["indicator"], r["case"]) for r in outside or [] if not r.get("supplement")}
    unrun = [c for c, inds in cases.items()
             if c not in ran and not (inds and all((i, c) in read for i in inds))]
    by_outside = [c for c, inds in cases.items() if c not in ran and c not in unrun]
    return {"cases": list(cases), "ran": [c for c in cases if c in ran], "outside": by_outside, "unrun": unrun}


def _older(events: list[dict]) -> tuple[list[dict], list[dict]]:
    """Readings of another design, not taken on this one under the same conditions: (still to run again,
    replaced by a rebuilt bench).  A reading is replaced when the bench it was taken on was built
    differently (bench_layout) from every bench this design has been run on, and this design has been run
    on the same indicator and case: the old bench is no longer the test, and the case has been run on the
    new one.  Another setting of the same bench (another bank, the bank plugged in later) is still a
    condition to run again, and so is a setting the new bench was not run at for that case (same_settings)."""
    runs, marks, now = _readings(events)
    old, new, cases, benches = {}, set(), {}, set()
    for e, version in zip(runs, marks):
        under = tidy_conditions(e.get("conditions"))
        for r in e.get("rows") or []:
            if version != now:
                old[r["indicator"], r["case"], under] = {**r, "under": under, "stale": True}
            else:
                new.add((r["indicator"], r["case"], under))
                cases.setdefault((r["indicator"], r["case"]), []).append(under)
                benches.add(bench_layout(under))
    left, replaced = [], []
    for key, row in sorted(old.items(), key=lambda item: tuple(map(str, item[0]))):
        if key in new:
            continue
        rebuilt = (bench_layout(row["under"]) not in benches
                   and any(same_settings(row["under"], got) for got in cases.get((row["indicator"], row["case"]), [])))
        (replaced if rebuilt else left).append(row)
    return left, replaced


def earlier_readings(events: list[dict]) -> list[dict]:
    """The latest reading of every indicator, case and condition under test taken on another design and not
    taken again on this one.  A run that only sets the bench's own fixtures differently is not a change and
    does not make a reading stale; a reading of a bench since rebuilt is replaced, not stale (_older)."""
    return _older(events)[0]


def replaced_readings(events: list[dict]) -> list[dict]:
    """Readings of an earlier design on a test bench built differently from every bench this design was run
    on, whose case has been run on this design: listed in the appendix, not counted as to be run again."""
    return _older(events)[1]


def not_rerun(events: list[dict]) -> list[str]:
    return [f"{r['indicator']}（{r['case']}，{r['under']}）" for r in earlier_readings(events)]


def delivered(row: dict) -> bool:
    """Whether an undecided reading is handed in with its value and waveform (see DELIVERABLE_CAUSES):
    its margin is wide, it was read on the circuit as it stands, what keeps it open is a missing datasheet
    value or an accuracy check, it was read in real time on a model that shows the quantity, and it has
    its waveform."""
    if row.get("status") != "open" or row.get("class") != "wide":
        return False
    if row.get("stale") or row.get("pending") or row.get("pending_only") or row.get("reported") or row.get("case_gap"):
        return False
    if undecided.cause(row) not in DELIVERABLE_CAUSES:
        return False
    model, quantity = row.get("model"), row.get("quantity")
    staged = row.get("two_stage") is True       # every switching window of a two-stage case read it within limits
    if staged and short_after_spread(row):
        return False                    # the windows disagreed at half step by more than the margin can spare
    if (SWITCHING_NOTE in str(row.get("note") or "") or EVIDENCE_NOTE.search(str(row.get("note") or ""))) and not staged:
        return False                    # read on a model the indicator's own rule does not accept
    if model != "switching" and not staged and (
            model not in ("average", "circuit") or quantity is None or quantity in SWITCHING_ONLY):
        return False
    if row.get("speedup") != 1:
        return False                    # a compressed-time estimate is for design only (README 第四节 3b)
    return bool(row.get("figure") and Path(row["figure"]).is_file())


def short_after_spread(row: dict) -> str:
    """Why a two-stage row whose windows read within the limits at both steps but disagreed
    (``two_stage_loose``) is not handed in: its worst margin less the largest same-window step difference
    falls short of the design margin; "" when it does not, or the row agreed at half step.

    review of #427 (一.1, 一.3): a margin of 0.07 A over a needed 0.06 A and a 0.06 A disagreement passed
    the two separate tests of design_margin.grade (0.07 >= 0.06, 0.06 < 0.07), leaving 0.01 A of real margin.
    The deduction applies on this exit only: the margin class and the formal half-step rule stay as they are.
    The margin is that of the least favourable side, and the same spread comes off either side, so checking
    it covers a two-sided limit side by side.  The 12-05 supercap's 1b one-period mean: 1.01169 A and
    0.96245 A of 1.20 A, 0.18831 A less 0.04924 A leaves 0.13907 A over the needed 0.06 A."""
    if not row.get("two_stage_loose"):
        return ""
    margin, spread, need = row.get("margin"), row.get("spread"), row.get("needed")
    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
               for x in (margin, spread, need)):
        return "短窗两档读数不一致，差值没有记下，扣不了差"
    if margin - spread >= need - 1e-12:
        return ""
    return "短窗两档读数不一致：" + spread_left(row).replace("还剩", "只剩")


def spread_left(row: dict) -> str:
    """The deduction of short_after_spread in words: worst margin, less the step difference, what is left."""
    unit = row.get("unit") or ""
    margin, spread, need = row["margin"], row["spread"], row["needed"]
    return (f"最坏余量 {design_margin.show(margin, unit)} 扣掉两档差 {design_margin.show(spread, unit)} 还剩 "
            f"{design_margin.show(margin - spread, unit)}，设计余量要 {design_margin.show(need, unit)}")


def standing(row: dict) -> str:
    """One of STANDING for a reading: the verdict of the judging tool first, the margin second.  A row
    without a formal verdict, including a legacy row, is undecided."""
    if row.get("stale") or row.get("pending_only"):
        return "open_blank"
    status, cls = row.get("status"), row.get("class") or "unread"
    if bench_items.whole(row):
        from .close_out import blind
        return bench_items.standing(row, shown=not blind(row))
    if row.get("reported") or status == "fail":
        return "fail"
    if status != "pass":
        if delivered(row):
            return "delivered"
        return "open_over" if cls == "over" else "open_blank" if cls in ("unread", "implausible") else "open_in"
    return {"wide": "good", "thin": "thin", "over": "fail"}.get(cls, "open_blank")


def still_open(table: list[dict]) -> list[dict]:
    """The rows of the results table the owner has to decide something about: anything but a pass with
    margin and a reading handed in with margin."""
    return [t for t in table if t.get("stale") or standing(t) not in ("good", "delivered", "bench", "bench_blank")]


def bench_missing(row: dict) -> str:
    """What a bench item without an estimate still lacks, in a clause."""
    from .close_out import blind
    from .design_margin import conduction_only
    if row.get("lacks"):
        return row["lacks"]
    if conduction_only(row):
        return ("批量读数只含导通损耗，是效率上限；估算用 efficiency_estimate 在工况各点算，算全以后重开这一页就会列出"
                + (f"。{row['estimate_left']}" if row.get("estimate_left") else ""))
    if blind(row):
        return "缺开关模型的读数，平均模型看不到这个量"
    reason = why_open(row) or "读数"
    return reason if "缺" in reason else "缺" + reason


def why_open(row: dict) -> str:
    """Why a reading is undecided, in a clause: what an estimate still needs (design_margin), whole, else the
    judging tool's own note, cut at its first sentence."""
    if row.get("lacks"):
        return row["lacks"]
    note = re.split(r"[。；\n]", str(row.get("note") or "").strip())[0].strip("，, ")
    return note if len(note) <= WHY_OPEN_MAX else note[:WHY_OPEN_MAX - 1] + "…"


def by_indicator(rows: list[dict], report: dict | None = None, problems: list[dict] | None = None,
                 earlier: list[dict] | None = None) -> list[dict]:
    """One row per indicator: its worst reading over the cases and conditions run, and how many there were.
    A problem the designer reports from a run outside the batch table (a switching-level rerun of one
    window) replaces the batch reading of that indicator: the table must not say "margin kept" above a
    note that says it failed.  earlier: readings of the circuit before its last change.  An indicator
    with no reading since is shown by them, marked as such: they say where the design stood, not where
    it stands."""
    known = {r.get("indicator"): r for r in (report or {}).get("results", [])}
    out, order, derived = {}, [], []
    fresh = {r["indicator"] for r in rows}
    pending = {}
    for r in earlier or []:
        if r["indicator"] in fresh:
            pending.setdefault(r["indicator"], []).append(f"{r['case']}，{r['under']}")
    for r in [*rows, *[r for r in earlier or [] if r["indicator"] not in fresh]]:
        if r["indicator"] not in out:
            order.append(r["indicator"])
        out.setdefault(r["indicator"], []).append(r)
    listed = {r.get("indicator"): n for n, r in enumerate((report or {}).get("results", []))}
    order.sort(key=lambda indicator: listed.get(indicator, len(listed)))        # as the report lists them
    table = []
    for indicator in order:
        group = out[indicator]
        worst = min(group, key=lambda r: (STANDING.index(standing(r)), RANK.get(r.get("class"), RANK["unread"]),
                                          r["margin"] if isinstance(r.get("margin"), (int, float)) else 0.0))
        unders = list(dict.fromkeys(r["under"] for r in group if r.get("under") and r["under"] != "—"))
        ref = known.get(indicator, {})
        table.append({"indicator": indicator, "label": worst.get("label") or ref.get("label") or "",
                      "target": worst.get("target") or ref.get("target") or "—",
                      "reading": worst.get("value_text") or "—", "class": worst.get("class") or "unread",
                      "status": worst.get("status") or "open", "case": worst.get("case"), "under": worst.get("under"),
                      "basis": worst.get("basis") or "", "note": worst.get("note") or "",
                      "runs": len(group), "unders": unders, **({"stale": True} if worst.get("stale") else {}),
                      **{k: worst[k] for k in ("model", "quantity", "speedup", "figure", "outside", "case_gap",
                                               "two_stage", "two_stage_loose", "window_figure", "bench",
                                               "margin", "needed", "spread", "unit", "caveat", "lacks", "estimate_left",
                                               "margin_basis", "method")
                         if worst.get(k) is not None}})
        if table[-1].get("stale"):
            table[-1].update({"status": "open", "status_text": "待复核", "class": "unread"})
            continue
        # the bench estimate of a current judged on its one-period mean: its ripple-inclusive peak, worst first
        peaks = [r for r in group if (bench_items.of_row(r) or {}).get("kind") == "ripple_peak"]
        if peaks:
            pick = min(peaks, key=lambda r: (RANK.get(((r["bench"].get("margin") or {}).get("class")), RANK["unread"]),
                                             -(r["bench"].get("value") or 0.0)))
            derived.append((indicator, bench_items.peak_row(pick, [r.get("under") for r in peaks])))
        if indicator in pending:
            row = table[-1]
            row["pending"] = pending[indicator]
            if row["status"] != "fail":
                # the cases this version did run were passed, or left open for no reason the note names: what
                # keeps the indicator open is the cases not run again, and the page counts it under that cause
                row["pending_only"] = row["status"] == "pass" or undecided.cause(row) == undecided.OTHER
                row["status"] = "open"
                if row["pending_only"]:
                    row.update({"status_text": "待复核", "class": "unread"})
                row["note"] = "改电路后仍有工况待重跑。" + row["note"]
    for p in problems or []:
        row = next((t for t in table if t["indicator"] == p["indicator"]), None)
        if row is None:
            row = {"indicator": p["indicator"], "label": "", "target": "—", "runs": 0, "unders": []}
            table.append(row)
        row.pop("stale", None)
        row.pop("pending_only", None)
        row.pop("status_text", None)
        row.update({"reading": p["reading"], "class": "over", "status": "fail", "reported": True, "why": p["why"],
                    **({"target": p["requirement"]} if p.get("requirement") else {}),
                    **({"figure": p["figure"]} if p.get("figure") else {})})
    for indicator, extra in derived:
        at = next(n for n, t in enumerate(table) if t["indicator"] == indicator)
        table.insert(at + 1, extra)
    return table


# ---------------------------------------------------------------- what the designer has to hand in
def check_note(stage: str, summary: str, details: str | None) -> None:
    if len(summary.strip()) > SUMMARY_MAX[stage]:
        raise ValueError(f"summary 写了 {len(summary.strip())} 个字，这一页的第一屏最多放 {SUMMARY_MAX[stage]} 个字："
                         "只写结论（定了什么、哪一项没过、卡在哪里）。测了什么、试过哪些改法、还差哪些工况写进 details，"
                         "工具把它放进附录")


def check_question(question: str | None, options: list | None, *, required: str | None) -> tuple[str, list[str]]:
    """The one question for the owner and its options.  required: why this page cannot go without one."""
    q = (question or "").strip()
    opts = [str(o).strip() for o in (options or []) if str(o).strip()]
    if not q and not opts and not required:
        return "", []
    low, high = OPTIONS
    if not q or not low <= len(opts) <= high:
        raise ValueError((f"{required}，这一页要给用户一个明确的问题：" if required else "")
                         + f"question 写一句要用户定什么，options 给 {low}～{high} 个选项（每个一句，说清选了之后你做什么）")
    if len(q) > QUESTION_MAX or any(len(o) > OPTION_MAX for o in opts):
        raise ValueError(f"question 不超过 {QUESTION_MAX} 个字，每个选项不超过 {OPTION_MAX} 个字；背景写进 details")
    return q, opts


def check_tightest(tightest: list | None) -> list[str]:
    """The two or three margins the designer expects to be tightest, one sentence each."""
    low, high = TIGHTEST
    got = [str(t).strip() for t in (tightest or []) if str(t).strip()]
    if not low <= len(got) <= high or any(len(t) > TIGHTEST_MAX for t in got):
        raise ValueError(f"tightest 列出你预计最紧的 {low}～{high} 项余量，每项一句（哪一项、预计读多少、设计目标是多少），"
                         f"不超过 {TIGHTEST_MAX} 个字。用户在方案页第一屏看的就是这几项")
    return got


def concerns(review_rows: list[dict], findings: list[dict] | None) -> list[dict]:
    """What the owner is asked to look at on the plan page: what the tool flagged, then the reviewer's doubts.
    A missing source (magnetic_loss.py) is no doubt about the design: the page lists it on a line of its own."""
    titles = {row["id"]: row["title"] for row in review_rows}
    out = [{"item": row["id"], "title": row["title"], "who": "工具", "concern": row.get("concern") or row["facts"][0],
            "suggestion": row.get("suggestion", "")} for row in review_rows
           if row["flag"] and not row.get("answer_optional")]
    out += [{"item": f["item"], "title": titles.get(f["item"], f["item"]), "who": "评审", "concern": f["concern"],
             "suggestion": f["suggestion"]} for f in findings or []]
    return out


def check_problems(problems: list | None) -> list[dict]:
    """Failing readings the designer reports from runs outside the batch table."""
    out = []
    for p in problems or []:
        if not isinstance(p, dict) or not all(str(p.get(k) or "").strip() for k in ("indicator", "reading", "why")):
            raise ValueError("problems 每项写成 {\"indicator\": 指标编号, \"reading\": 读到多少（带单位）, "
                             "\"why\": 一句话原因, \"requirement\": 要求（可省）, \"figure\": 一张波形图的路径（可省）}")
        if len(str(p["why"]).strip()) > WHY_MAX:
            raise ValueError(f"problems 里的 why 是给用户看的一句话，不超过 {WHY_MAX} 个字；细节写进 details")
        out.append({k: str(v).strip() for k, v in p.items() if k in ("indicator", "reading", "why", "requirement", "figure")
                    and str(v or "").strip()})
    return out


# ---------------------------------------------------------------- the page
def _link(path: str | Path | None, start: Path | None) -> str | None:
    """A file as the page links it: relative to the page's own folder, never a drive path."""
    if not path:
        return None
    target = Path(path)
    if start is None or not target.is_absolute():
        return target.as_posix()
    try:
        return Path(os.path.relpath(target, start)).as_posix()
    except ValueError:                                          # another drive
        return target.name


def _figure_link(path: str | Path, page_dir: Path | None) -> str:
    # Keep the paths human-readable and escape Markdown delimiters (e.g. 基本(1) and spaces).
    href = _link(path, page_dir)
    return re.sub(r"[\s()%#?<>\\]", lambda m: quote(m[0], safe=""), href)


def _local(path: str | Path, root: Path | None) -> str:
    """A file as the appendix lists it: relative to the workspace; outside it, the file's name only.
    A path written on another system (a drive path read on Linux) is taken apart by its own rules."""
    text = str(path)
    for flavour in (PureWindowsPath, PurePosixPath):
        if root is not None:
            try:
                return flavour(text).relative_to(flavour(str(root))).as_posix()
            except ValueError:
                pass
    target = PureWindowsPath(text) if "\\" in text or re.match(r"[A-Za-z]:", text) else PurePosixPath(text)
    return target.name if target.is_absolute() else target.as_posix()


def _figure_of(row: dict, report: dict | None, report_dir: Path | None) -> Path | None:
    for r in (report or {}).get("results", []):
        if r.get("indicator") == row["indicator"] and r.get("case") == row.get("case") and r.get("figure"):
            found = Path(r["figure"])
            return found if found.is_absolute() or report_dir is None else report_dir / found
    return None


# Anything else after a yes that the tool does not know to be harmless is asked about first (owner_reply).
_NOTE_HOW = ("要留备注就写成“同意本版。备注：……”，备注只记下来，不会照它改设计。"
             "备注只收读数和核对依据；写了别的（要改、要停、交代别的事），会先回来问清，这一页不算同意。"
             "想让我替你点头，直接说“这一页你代点”，记录里会写明是代点。")


def _partial_approval(chosen: str, unmapped_only: bool = False) -> str:
    why, noted = (("工况都跑完了，有原题条款没对应到指标", "没对应到指标的条款") if unmapped_only else ("有工况没跑", "没跑的工况"))
    return (f"这是部分结果（{why}）。{chosen}回复“同意本版”或“可以”就按现有结果进入出图清单，{_NOTE_HOW}"
            f"{noted}在图单页上注明；要{'补指标' if unmapped_only else '补跑'}或改设计就直接写。")


def _decision_lines(question, options, *, partial=False, unattended=False, prefix="", approves=None,
                    unmapped_only=False) -> list[str]:
    """approves: the letters of the options that mean yes to the whole page (owner_reply.mark), None if nobody said; the
    owner sees it beside the option, so a wrong mark shows before it is used."""
    lines = []
    none = "上面几项都不等于整版同意。" if options and approves is not None and not approves else ""
    approves = () if unattended else tuple(approves or ())
    if question:
        label = "待处理的问题" if unattended else "要你定"
        lines.append(f"{prefix}{label}：{question}")
        lines += [f"   {letter}. {text}" + ("（选它就是整版同意）" if letter in approves and not text.startswith("同意本版") else "")
                  for letter, text in zip("abcd", options)]
    lines.append("")
    chosen = f"选 {' 或 '.join(approves)}" if approves else ""
    if unattended:
        lines.append("无人模式已记录部分结果，仍缺的读数见下表。" if partial else "无人模式阶段记录，无人工审批。")
    elif question and partial:
        lines.append("回复选项的字母，或直接写你的意见。" + none + _partial_approval(f"{chosen}，或" if chosen else "", unmapped_only))
    elif question:
        lines.append("回复选项的字母，或直接写你的意见。" + (f"{chosen} 就是整版同意。" if chosen else none)
                     + f"整版通过请回复“同意本版”或“可以”，{_NOTE_HOW}")
    elif partial:
        lines.append(_partial_approval("", unmapped_only))
    else:
        lines.append(f"整版通过请回复“同意本版”或“可以”，{_NOTE_HOW}要改就直接写修改意见。")
    return lines


def results_table(events: list[dict], report: dict | None, problems: list[dict] | None = None,
                  report_rows: list[dict] | None = None, outside: list[dict] | None = None) -> list[dict]:
    """The results page's table: one row per indicator of the circuit as it stands (by_indicator)."""
    rows = with_estimates(current_readings(events, report_rows, outside), report)
    return by_indicator(rows, report, problems, earlier_readings(events))


def with_estimates(rows: list[dict], report: dict | None) -> list[dict]:
    """The rows with the complete efficiency_estimate made for this very circuit at the operating point of the case
    (agent_tools puts them into the report as ``efficiency_estimates``) in place of the batch reading, which holds
    conduction losses only: the page said 还没有估算 beside an estimate that was there (rehearsal, 2026-12-30).
    The item stays one the bench measures; only its estimate is told."""
    made = {(e["indicator"], e["case"]): e for e in (report or {}).get("efficiency_estimates") or []}
    left = {(e["indicator"], e["case"]): e["why"] for e in (report or {}).get("efficiency_estimates_left") or []}
    out = []
    for r in rows:
        e = made.get((r["indicator"], r["case"]))
        if e is None or not design_margin.conduction_only(r):
            why = left.get((r["indicator"], r["case"])) if design_margin.conduction_only(r) else None
            out.append({**r, "estimate_left": why} if why else r)
            continue
        out.append({**{k: v for k, v in r.items() if k not in ("losses", "lacks", "note", "margin_basis")},
                    **{k: e[k] for k in ("value_text", "class", "margin", "needed")},
                    "model": "switching",
                    "basis": f"efficiency_estimate 按器件手册计入各项损耗，{e['source']}"})
    return out


def first_screen(table: list[dict], *, partial: bool, unrun_cases: list, unchecked: int, question: str,
                 options: list[str], page_dir: Path | None, report: dict | None, report_dir: Path | None,
                 replaced: int = 0, unattended: bool = False, approves=None, others: list[dict] | None = None) -> list[str]:
    """others: the tables this page does not hold (other_tables.find): they open the page, and its "没有" speaks for
    its own table only."""
    from . import other_tables
    others = others or []
    cls = design_margin.CLASS_TEXT
    where = {t["indicator"]: "stale" if t.get("stale") else standing(t) for t in table}
    old = [t for t in table if t.get("stale")]
    good = [t for t in table if where[t["indicator"]] == "good"]
    bad = sorted((t for t in table if where[t["indicator"]] in ("fail", "bench_short", "thin")),
                 key=lambda t: (not t.get("reported"), where[t["indicator"]] not in ("fail", "bench_short")))
    bench = [t for t in table if where[t["indicator"]] in ("bench", "bench_blank")]
    inside = [t for t in table if where[t["indicator"]] == "open_in"]
    beyond = [t for t in table if where[t["indicator"]] == "open_over"]
    blank = [t for t in table if where[t["indicator"]] == "open_blank"]

    def name(t):
        return f"{t['indicator']} {t['label']}".strip()

    def some(rows, each=name):
        return "、".join(each(t) for t in rows[:MAIN_BAD]) + ("等" if len(rows) > MAIN_BAD else "")

    handed = [t for t in table if where[t["indicator"]] == "delivered"]
    if handed:
        # owner 2026-11-30: a reading with margin is handed in with its value and waveform; the judging tool's
        # "undecided" (a datasheet worst case, a precise window) is not chased for it
        causes = "、".join(dict.fromkeys(undecided.LABEL[undecided.cause(t)] for t in handed))
        lines = [f"1、余量够：{len(good) + len(handed)} 项。其中判定程序判合格 {len(good)} 项；另 {len(handed)} 项"
                 f"（{some(handed)}）判定程序记未判定（{causes}），但读数离限值留够了余量，"
                 "按先设计后作证交读数和波形即可，不补最不利参数或精确证据。"]
    else:
        lines = [f"1、合格且余量够：{len(good)} 项" + ("。" if good else "。没有一项既判了合格又留够了余量。")]
    if bad:
        lines.append(f"2、不合格或余量不够：{len(bad)} 项。")
        for letter, t in zip("abc", bad[:MAIN_BAD]):
            what = ("设计者报告不合格" if t.get("reported") else "合格，余量不够" if where[t["indicator"]] == "thin"
                    else ("实测项估算" + ("超限" if t["class"] == "over" else "余量不够") + "，要改设计")
                    if where[t["indicator"]] == "bench_short"
                    else cls["over"] if t["class"] == "over" else STATUS_TEXT["fail"])
            lines.append(f"   {letter}. {name(t)}：读到 {t['reading']}，要求 {t['target']}（{what}）。" + (t.get("why") or ""))
            figure = t.get("figure") or _figure_of(t, report, report_dir)
            if figure:
                lines.append(f"      ![{name(t)} 的波形]({_figure_link(figure, page_dir)})")
        if len(bad) > MAIN_BAD:
            lines.append(f"   其余 {len(bad) - MAIN_BAD} 项见下表。")
    else:
        lines.append("2、不合格或余量不够：" + other_tables.none_here(others, "bad"))
    # what has no conclusion yet, by cause: a stopped solver, a missing half-step check and a reading of the
    # circuit before its last change are different work, and one number for all of them did not move while
    # that work was being done (owner, 2026-12-01)
    waiting = [t for t in table if where[t["indicator"]] in ("stale", "open_over", "open_in", "open_blank")]
    groups = undecided.sort(waiting)
    tail, beyond_line = [], ""
    if beyond:
        def told(t):
            why = why_open(t)
            return f"{name(t)} 读到 {t['reading']}" + (f"，{why}" if why else "")
        beyond_line = f"其中读数已超出要求的 {len(beyond)} 项（{some(beyond, told)}），多半要改电路"
    if unchecked and undecided.STALE not in groups:
        tail.append(f"最后一次改电路之后没有重跑的读数 {unchecked} 项，清单在附录")
    if unrun_cases:
        tail.append(f"指标表里还有 {len(unrun_cases)} 个工况没跑")
    if replaced:
        tail.append(f"旧测台的读数 {replaced} 项已由这版电路在新测台上重跑同一工况，不再算待重跑（清单在附录）")
    n = 3
    if bench:
        # owner 2026-12-06: the bench measures these; the simulation gives an estimate, not a verdict
        blank = [t for t in bench if where[t["indicator"]] == "bench_blank"]
        lines.append(f"3、待实测：{len(bench)} 项（{some(bench)}），仿真只给估算，由实物测，不计入合格"
                     + (f"；其中 {len(blank)} 项还没有估算（{some(blank)}）" if blank else "，估算都留够了余量") + "。")
        n = 4
    if not groups:
        lines.append(f"{n}、还没有结论的：" + ("；".join(tail) + "。" if tail else other_tables.none_here(others, "open")))
    else:
        lines.append(f"{n}、还没有结论的：{len(waiting)} 项" + (f"（另外{'；'.join(tail)}）" if tail else "")
                     + "，按原因分，每项的说明见下表和附录：")
        for letter, (key, rows) in zip("abcdef", groups.items()):
            said = f"   {letter}. {undecided.LABEL[key]} {len(rows)} 项（{some(rows)}）"
            if key == undecided.STALE and unchecked:
                said += (f"：最后一次改电路之后没有重跑的读数共 {unchecked} 项"
                         + (f"，{len(old)} 个指标只有改之前的读数，表里标了“改前读的”" if old else ""))
            lines.append(said + "。")
        if beyond_line:
            lines.append(f"   {beyond_line}。")
    lines += _decision_lines(question, options, partial=partial, unattended=unattended, prefix=f"{n + 1}、", approves=approves,
                             unmapped_only=not unrun_cases and bool(((report or {}).get("design_margin") or {}).get("unmapped")))
    return [*other_tables.first_lines(others, report, report_dir, len(table)), *lines]


def energy_cases(report: dict | None) -> list[tuple[dict, dict]]:
    """(case row, energy budget) of every case whose budget, added up before it ran, says its limits cannot
    hold at the same time ("impossible") or not with this design ("tight"); impossible first."""
    rows = []
    for case in (report or {}).get("cases", []):
        energy = ((case.get("load_rating") or {}) if isinstance(case, dict) else {}).get("energy") or {}
        if energy.get("verdict") in ("impossible", "tight") and energy.get("conflicts"):
            rows.append((case, energy))
    return sorted(rows, key=lambda r: r[1]["verdict"] != "impossible")


def energy_lines(report: dict | None) -> list[str]:
    """The cases the energy budget found short, for the results page: a fail in a case whose limits cannot
    all hold is the owner's to decide (another way to start it, a limit relaxed), not a controller to retune."""
    rows = energy_cases(report)
    if not rows:
        return []
    lines = ["能量账（开跑前按负载功率、输入上限和储能能量算的）："]
    for letter, (case, energy) in zip("abc", rows):
        inds = "、".join(str(i) for i in case.get("indicators") or [])
        what = ("这组限值物理上不能同时满足，这个工况里的不合格不是控制器调得不好，要你决定改起法还是放宽限值"
                if energy["verdict"] == "impossible" else "理想情况下够，这版设计余量不够，要改设计")
        lines.append(f"   {letter}. 工况 {case.get('id')}" + (f"（指标 {inds}）" if inds else "")
                     + f"：{what}。{energy['conflicts'][0]['text']}。")
    if len(rows) > 3:
        lines.append(f"   另有 {len(rows) - 3} 个工况，算式见附录。")
    return lines


CASE_LEVELS = (("input_voltage", "输入", "V"), ("output_current", "负载", "A"))


def ran_at(case: str | None, report: dict | None) -> str:
    """The supply and load a reading's cases ran at: ``case2（输入 77 V，负载 2.5 A）``; "" when the bound report does
    not say them."""
    levels = {str(c.get("id")): c.get("values") or {} for c in (report or {}).get("cases", []) if isinstance(c, dict)}
    out = []
    for name in filter(None, str(case or "").split(",")):
        said = "，".join(f"{word} {shown(levels[name][key], unit)}" for key, word, unit in CASE_LEVELS
                        if isinstance(levels.get(name, {}).get(key), (int, float)))
        out.append(f"{name}（{said}）" if said else name)
    return "、".join(out) if any("（" in x for x in out) else ""


def beside(target: str, reading: str) -> str:
    """The limit in the unit the reading beside it is printed in: 0 ms against ≤ 2 ms, not ≤ 0.002 s."""
    for unit, scale in (("ms", 1e3), ("µs", 1e6)):
        if re.search(rf"\d {unit}(?!\w)", reading or ""):
            return re.sub(r"(?<![\w.])(\d+(?:\.\d+)?(?:e-?\d+)?) s(?![\w/])", lambda m: f"{float(m[1]) * scale:.6g} {unit}", target)
    return target


def readings_table(table: list[dict], page_dir: Path | None = None, report: dict | None = None) -> list[str]:
    """One row per indicator.  The verdict is the judging tool's; the margin says how far the reading is
    from its limit, whatever the verdict."""
    cls = design_margin.CLASS_TEXT
    lines = ["| 指标 | 最差读数 | 要求 | 判定 | 余量 | 跑过的条件 |", "|---|---|---|---|---|---|"]
    for t in table:
        if t.get("reported"):
            where = "设计者报告，批量表之外的复跑"
        elif len(t["unders"]) > 1:
            where = f"{len(t['unders'])} 个条件，最差在 {t['under']}"
        else:
            where = (t["unders"] or ["—"])[0]
        if report and not t.get("reported") and not t.get("outside") and (at := ran_at(t.get("case"), report)):
            # a source without a value of its own takes each case's: "Vin —（串联 100 mΩ）" told nobody which
            told = [x for x in where.split("；") if x != "—" and " —" not in x.partition("（")[0]]
            where = f"{where}；{at}" if len(t["unders"]) > 1 else "；".join([at, *told])
        verdict = STATUS_TEXT.get(t.get("status"), "—")
        if t.get("stale") or t.get("pending_only"):
            verdict = "待复核"
        elif bench_items.whole(t):
            st = standing(t)
            verdict = BENCH_TEXT.get(st) or ("实测项估算" + ("超限" if t.get("class") == "over" else "余量不够") + "，要改设计")
            if st == "bench_blank":
                verdict += f"（{bench_missing(t)}）"
            if (t.get("bench") or {}).get("why"):
                verdict += f"：{t['bench']['why']}"
            if t.get("figure") and Path(t["figure"]).is_file():
                verdict += f" [查看波形]({_figure_link(t['figure'], page_dir)})"
        elif t.get("status") == "open" and standing(t) == "delivered":
            verdict += f"（{undecided.LABEL[undecided.cause(t)]}），余量够，交读数和波形"
            if t.get("two_stage"):
                verdict += f"（{TWO_STAGE_TEXT}" + (f"；短窗步长减半读数不一致，{spread_left(t)}"
                                                     if t.get("two_stage_loose") else "") + "）"
            if t.get("caveat"):
                verdict += f"；{t['caveat']}"
            verdict += f" [查看波形]({_figure_link(t['figure'], page_dir)})"
            if t.get("window_figure"):
                verdict += f" [开关短窗]({_figure_link(t['window_figure'], page_dir)})"
        elif t.get("status") == "open":
            why = (short_after_spread(t) if t.get("two_stage") is True else "") or why_open(t)
            verdict += f"（{undecided.LABEL[undecided.cause(t)]}）" + (f"：{why}" if why else "")
        if t.get("outside"):
            where = ("批量表之外的读数：" + (f"{t['case']}" if where == "—" and t.get("case") else where)
                     + (f"（{t['method']}）" if t.get("method") else ""))
        if t.get("stale"):
            where = "改前读的，没有重跑：" + where
            if why := why_open(t):
                where += f"（改前记录，{why}）"
        elif t.get("pending"):
            where += "。待重跑：" + "、".join(t["pending"])
        margin = "—" if t.get("reported") or t.get("stale") or t.get("pending_only") else cls.get(t["class"], "—")
        lines.append(f"| {(str(t['indicator']) + ' ' + t['label']).strip()} | {t['reading']} | {beside(t['target'], t['reading'])} | "
                     f"{verdict} | {margin} | {where} |")
    return lines


def circuit_changes(changes: list[dict], labels: dict) -> list[str]:
    """Every change of the circuit, for the main page.  A run that set the bench's own fixtures differently
    (the bank plugged in or connected, another bank) is not among them: it is a condition under test."""
    lines = []
    for n, event in enumerate(changes, 1):
        lines += [f"{n}、" + "；".join(describe(event["changed"], event.get("kinds"), limit=MAIN_ITEMS, added=event.get("added"))),
                  "   为什么：" + (event.get("reason") or "（没有写原因）"),
                  "   结果：" + outcome(event, labels), ""]
    if not changes:
        lines += ["电路没有改过。", ""]
    return lines


def all_changes(changes: list[dict], labels: dict) -> list[str]:
    """Every change with everything on the record, for the appendix."""
    cls = design_margin.CLASS_TEXT
    lines = []
    for n, event in enumerate(changes, 1):
        closed = n < len(changes)
        lines += [f"{n}、第 {n} 次",
                  "   改了什么：" + "；".join(describe(event["changed"], event.get("kinds"), added=event.get("added"))),
                  "   为什么改：" + (event.get("reason") or "（没有写原因）"),
                  "   结果：" + outcome(event, labels, limit=None)]
        if event.get("unchecked") and closed:
            lines.append(f"   下一次修改之前没有重跑的有 {len(event['unchecked'])} 项，由后面的修改接着跑")
        elif event.get("unchecked"):
            lines.append(f"   改动后还没有重跑的 {len(event['unchecked'])} 项：" + "、".join(tidy_conditions(u) for u in event["unchecked"]))
        if event.get("elsewhere"):
            lines.append("   这版在别的被测条件下的读数（改动前没跑过，无从比较）："
                         + "；".join(f"{e['indicator']}（{e['case']}，{tidy_conditions(e.get('under'))}）{e['value']}，"
                                    f"{cls.get(e['class'], '—')}" for e in event["elsewhere"]))
        for e in event.get("historical", []):
            lines.append(f"   跨版本参考，上版缺少这一读数：{e['indicator']}（{e['case']}） 第 {e['from_version']} 版 {e['before']} → "
                         f"第 {e['to_version']} 版 {e['after']}。本次单独效果待核。")
        lines.append("")
    return lines


def build(stage: str, title: str, problem: str, *, summary: str, details: str | None, question: str, options: list[str],
          problems: list[dict], tally_text: str, events: list[dict], changes: list[dict],
          review_rows: list[dict] | None, answers: dict | None, reviewer: str, report: dict | None,
          report_dir: Path | None, margin_table: list[str], attachments: list[str] | None,
          figures: list[str] | None, partial: bool, page_dir: Path | None, root: Path | None,
          appendix_name: str, identifiers: list[str], report_rows: list[dict] | None = None,
          tightest: list[str] | None = None, findings: list[dict] | None = None, unattended: bool = False,
          outside: list[dict] | None = None, cases: dict | None = None,
          basis_note: str | None = None, approves=None, figures_note: str | None = None,
          others: list[dict] | None = None) -> tuple[str, str]:
    """(the page, its appendix), both Markdown.  outside: readings taken outside the batch table and listed
    at the checkpoint; cases: coverage() of the circuit as it stands (None: the bound report's own list);
    basis_note: a line the figures page opens with (it rests on a partial results page).
    figures_note: a line under the figure list (why a usual figure is not on it).
    others: the tables run in this workspace that a results page does not hold (other_tables.find)."""
    head = title + (f"　{tidy_title(problem)}" if tidy_title(problem) else "")
    page = [f"# {head}", ""]
    more = [f"# 附录：{head}", "", "这里是核对记录时才用得上的内容，正文在同一文件夹的页面里。", ""]
    labels = {}
    for e in events:
        for r in e.get("rows") or []:
            if r.get("label"):
                labels[r["indicator"]] = r["label"]
    for r in (report or {}).get("results", []):
        if r.get("label"):
            labels.setdefault(r.get("indicator"), r["label"])
    section = iter(("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二", "十三", "十四", "十五"))
    if stage == "results":
        table = results_table(events, report, problems, report_rows, outside)
        stale = not_rerun(events)
        replaced = replaced_readings(events)
        # Supplementary prose is not structured evidence. A designer can quote an earlier
        # revision's perfectly valid efficiency result even when the batch itself is current.
        revised_efficiency = any(e.get("changed") for e in events) and any(
            ind.get("quantity") == "efficiency" for e in events for ind in (e.get("indicators") or {}).values())
        unrun = cases["unrun"] if cases is not None else (report or {}).get("source_review", {}).get("unrun_cases") or []
        page += [*first_screen(table, partial=partial, unrun_cases=unrun, unchecked=len(stale), replaced=len(replaced),
                               question=question, options=options, page_dir=page_dir, report=report,
                               report_dir=report_dir, unattended=unattended, approves=approves, others=others), "",
                 *([*energy_lines(report), ""] if energy_lines(report) else []),
                 "设计者的话：" + summary.strip(), "",
                 *(["电路改过，补充文字中的效率数值未经本页核对。请用本页设计编号调用 "
                    "`plan_evidence` 核对原步和半步报告。", ""] if revised_efficiency else []),
                 "## 各项读数（每项取这版电路跑过的条件里最差的一个）", "", *readings_table(table, page_dir, report), "",
                 "## 改了哪几次电路", "", *circuit_changes(changes, labels)]
    elif stage == "plan" and review_rows is not None:
        doubts = concerns(review_rows, findings)
        sources = [row for row in review_rows if row.get("answer_optional")]
        review_rows = [row for row in review_rows if not row.get("answer_optional")]
        clear = [row["title"] for row in review_rows if row["id"] not in {d["item"] for d in doubts}]
        if findings is None:
            page += ["**这一版没有请第二个模型评审。下面只有设计者自己的回答和工具的检查，没有人替你把过关。**", ""]
        page += ["方案：" + summary.strip()]
        if tightest:
            page += ["预计最紧的余量：", *[f"   {letter}. {text}" for letter, text in zip("abc", tightest)]]
        who = f"评审（{reviewer}）" if findings is not None and reviewer else "评审" if findings is not None else "工具检查"
        # nine items, ten when the tool adds the run-time item (design_flow.RUN_COST)
        items = {9: "九", 10: "十"}.get(len(review_rows), str(len(review_rows)))
        if doubts:
            page.append(f"{who}：{items}项里有疑问的 {len({d['item'] for d in doubts})} 项，其余 {len(clear)} 项没有疑问。")
            for index, d in enumerate(doubts):
                letter = chr(ord("a") + index) if index < 26 else str(index + 1)
                page.append(f"   {letter}. {d['title']}（{d['who']}）：{d['concern'].rstrip('。')}。"
                            + (f"建议：{d['suggestion'].rstrip('。')}。" if d["suggestion"] else ""))
        else:
            page.append(f"{who}：{items}项都没有疑问。" if findings is not None else f"工具检查：{items}项里工具没有发现问题（工具只查得到合闸冲击、限幅、输入限流、工况覆盖和给定位置）。")
        page += [f"缺项（{row['title']}）：{row['concern']}。{row['suggestion']}。" for row in sources if row["flag"]]
        page += [*_decision_lines(question, options, unattended=unattended, approves=approves), ""]
        more += [f"## {next(section)}、设计评审{items}项：问题、工具查到的事实和设计者的回答"
                 + (f"（评审：{reviewer}）" if reviewer else ""), ""]
        for n, row in enumerate(review_rows, 1):
            more += [f"{n}、{row['title']}" + ("　**工具发现问题**" if row["flag"] else ""), f"   问：{row['question']}",
                     *[f"   工具查到：{fact}" for fact in row["facts"]],
                     f"   答：{(answers or {}).get(row['id'], '（未答）')}",
                     *[f"   评审：{f['concern']}　建议：{f['suggestion']}" for f in findings or [] if f["item"] == row["id"]], ""]
        for row in sources:
            more += [f"## {next(section)}、{row['title']}", "", *[f"{n}、{fact}" for n, fact in enumerate(row["facts"], 1)], ""]
    else:
        page += [*([f"**{basis_note}**", ""] if basis_note else []),
                 summary.strip(), "", *_decision_lines(question, options, unattended=unattended, approves=approves), ""]
    if stage == "figures" and figures:
        page += ["## 准备出的图", ""] + [f"{n}、{f}" for n, f in enumerate(figures, 1)] + [""]
        page += [figures_note, ""] if figures_note else []
    if details and details.strip():
        more += [f"## {next(section)}、设计者的详细说明", "", details.strip(), ""]
    if stage == "results":
        if cases is not None and (partial or cases["outside"]):
            more += [f"## {next(section)}、这一版电路覆盖的工况", "",
                     "批量表跑过（这一版电路的全部批量报告合起来）：" + ("、".join(cases["ran"]) or "没有"),
                     *(["只有批量表之外的读数：" + "、".join(cases["outside"])] if cases["outside"] else []),
                     "没跑：" + ("、".join(cases["unrun"]) or "没有"), ""]
        elif partial and report is not None:
            covered = [c["id"] for c in report.get("cases", []) if c.get("id")]
            unrun = report.get("source_review", {}).get("unrun_cases", [])
            more += [f"## {next(section)}、这份报告覆盖的工况", "", "已跑：" + ("、".join(covered) or "见下方读数"),
                     "未跑：" + ("、".join(unrun) or "请核对下方缺项"), ""]
        handed = [t for t in table if not t.get("stale") and standing(t) == "delivered"]
        if handed:
            more += [f"## {next(section)}、余量够、判定程序记未判定的项（{len(handed)} 项，交读数和波形）", "",
                     "按先设计后作证：读数离限值留够了余量，交读数和波形即可，不补器件手册最不利参数、"
                     "步长复核、判稳或精确窗口这类证据。判定程序的结论没有改，下面是它记未判定的原话，要做严格复核（二档）时照它补。", "",
                     *[f"{n}、{t['indicator']}（{t.get('case')}）{t['reading']}，要求 {t['target']}：{t.get('note') or '（没有说明）'}"
                       + (f"。读数取自{TWO_STAGE_TEXT}，" + (f"各短窗原步、半步的读数都在限值内，{spread_left(t)}"
                                                             if t.get("two_stage_loose") else "各短窗的开关级读数都在余量内")
                          if t.get("two_stage") else "")
                       + (f"；{t['caveat']}" if t.get("caveat") else "")
                       + f" [查看波形]({_figure_link(t['figure'], page_dir)})"
                       + (f" [开关短窗]({_figure_link(t['window_figure'], page_dir)})" if t.get("window_figure") else "")
                       for n, t in enumerate(handed, 1)], ""]
        measured = [t for t in table if not t.get("stale") and bench_items.whole(t)]
        if measured:
            more += [f"## {next(section)}、待实测的项（{len(measured)} 项）", "",
                     "按判读规则第六节：这些量的数值主要由仿真里只近似建模的东西决定（开关和恢复损耗、ESR/ESL、"
                     "PCB 寄生、测量带宽，或 THD 和功率因数离限值不到允许范围的一半），仿真只给估算，由实物测。"
                     "估算越限或余量不够的要改设计；余量够的不再补步长复核、器件手册最不利值或 PLECS。", "",
                     *[f"{n}、{t['indicator']}（{t.get('case')}）{t['reading']}，要求 {t['target']}，"
                       f"{BENCH_TEXT.get(standing(t)) or '估算' + design_margin.CLASS_TEXT.get(t.get('class'), '—') + '，要改设计'}："
                       f"{(t.get('bench') or {}).get('why') or ''}"
                       + (f"。{t['lacks']}" if t.get("lacks") else "")
                       + (f"。{t['estimate_left']}" if t.get("estimate_left") else "")
                       + (f"。判定程序原话：{t['note']}" if t.get("note") else "")
                       for n, t in enumerate(measured, 1)], ""]
        if outside:
            more += [f"## {next(section)}、批量表之外登记的读数（{len(outside)} 项）", "",
                     *[f"{n}、{r['indicator']}（{r['case']}）{r['value_text']}，{r.get('basis', '')}；记录 {_local(r['source'], root)}"
                       + (f"。仅作补充，未计入该工况：{r['supplement']}" if r.get("supplement") else "")
                       for n, r in enumerate(outside, 1)], ""]
        if stale:
            more += [f"## {next(section)}、最后一次改电路之后没有重跑的读数（{len(stale)} 项）", "", "、".join(stale), ""]
        if replaced:
            more += [f"## {next(section)}、旧测台的读数（{len(replaced)} 项，不算待重跑）", "",
                     "这些读数是更早一版电路在另一种搭法的测台上读的（测台的零件或内阻换过）；同一指标、同一工况已经由"
                     "现在这版电路在新测台上重跑。旧测台若仍是原题要求的测试条件，请把它当作测试条件补跑。", "",
                     "、".join(f"{r['indicator']}（{r['case']}，{r['under']}）{r.get('value_text') or '—'}" for r in replaced), ""]
        groups = undecided.sort([t for t in table if (t.get("status") == "open"
                                                      and standing(t) not in ("delivered", "bench", "bench_blank", "bench_short"))
                                  or t.get("stale")])
        if groups:
            more += [f"## {next(section)}、还没有结论的项按原因分，以及各自该做什么", ""]
            more += [f"{n}、{undecided.LABEL[key]} {len(rows)} 项（{'、'.join(str(t['indicator']) for t in rows)}）："
                     f"{undecided.ACTION[key]}" for n, (key, rows) in enumerate(groups.items(), 1)] + [""]
        if others:
            from .other_tables import appendix as left_out
            more += [f"## {next(section)}、没有放进这一页的指标表（{len(others)} 张）", "", *left_out(others), ""]
        short = energy_cases(report)
        if short:
            more += [f"## {next(section)}、能量账算式（开跑前算的，{len(short)} 个工况算不过来）", ""]
            for case, energy in short:
                more += [f"工况 {case.get('id')}：", *[f"   {line}" for line in energy.get("lines") or []], ""]
        more += [f"## {next(section)}、这份报告的逐项读数和余量", "", *margin_table, "",
                 f"## {next(section)}、每一次修改的完整记录", "", *all_changes(changes, labels)]
    if attachments:
        more += [f"## {next(section)}、附图和文件（相对工作文件夹）", ""]
        from .quick_screen import owns
        more += [f"{n}、{_local(a, root)}{f'（{UNACCEPTED}）' if owns(a) else ''}" for n, a in enumerate(attachments, 1)] + [""]
    more += [f"## {next(section)}、记录和编号", "", tally_text, "", *identifiers, ""]
    inside = {"plan": f"{items if stage == 'plan' and review_rows is not None else '九'}项的问题、工具查到的事实和设计者的回答、详细说明、文件和编号",
              "results": "详细说明、逐项读数、全部修改记录、文件和编号", "figures": "详细说明、文件和编号"}[stage]
    page += [f"附录（{inside}）：`{appendix_name}`", ""]
    return "\n".join(page), "\n".join(more)

