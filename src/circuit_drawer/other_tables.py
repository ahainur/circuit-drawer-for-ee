"""The indicator tables a results page does not hold.

A results page is bound to one report and shows the readings of that report's table alone (design_page.report_events):
the case names and limits of another table are not its own.  By default the last whole report is taken.  A small table
run after the main one (an overload, a power cut on its own bench) then makes a page of one row that says "不合格：没有"
while the main table, on the very same circuit, has rows that fail or have no verdict (rehearsal, 2026-12-31).  The page
stays bound to one table; every other table run in the workspace is listed with what fails, is undecided or was never
run in it.

Nothing here works out that one table settles another.  The same indicator read at another load, as a mean instead of
every sample, or with a test contact in the circuit is another question, and each rule that tried to tell them apart
hid a failure of one of these (cross-review, 2026-12-31).  Only a run of the very same table, on the same bench and the
same operating conditions, takes the place of an earlier one: the design was changed and the table run again.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import design_margin, design_page, design_spec

SHOWN = 5                   # tables spelled out on the first screen; the appendix has them all
BAD = ("fail", "bench_short", "thin")
OPEN = ("open_over", "open_in", "open_blank")
CASE_TEXT = (("input_voltage", "输入", "V"), ("output_current", "负载", "A"))


def _read(path: Path) -> dict:
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _given(event: dict) -> dict:
    """The circuit, the table and the bench a run was given ({} when it did not keep them)."""
    from .checkpoint_reading import INPUT_FILE
    return _read(Path(event["report_file"]).with_name(INPUT_FILE))


def _rows(event: dict) -> list[dict]:
    """The rows of a run, from its report when the log did not keep them (an older version)."""
    if event.get("rows"):
        return event["rows"]
    from .design_flow import rows_of
    file = Path(event["report_file"])
    report = _read(file)
    return rows_of(design_margin.upgrade_report(report), base=file.parent) if report.get("design_margin") else []


def _table(event: dict, given: dict) -> str:
    """What a run was asked, word for word: its table with the limits and the way each is read, the bench, and every
    setting of the circuit that is an operating condition and not a design value (design_flow.fingerprint)."""
    from .design_flow import fingerprint
    if not event.get("spec_sha256"):
        return event["report_file"]
    table = given.get("table")
    setting = {}
    if isinstance(table, dict):
        design = fingerprint(table)
        parts = (table.get("simulation") or {}).get("components") or {}
        setting = {f"{part}.{k}": v for part, cfg in parts.items() if isinstance(cfg, dict)
                   for k, v in cfg.items() if f"{part}.{k}" not in design}
    return json.dumps([event["spec_sha256"], given.get("bench") or None, (table or {}).get("bench") or None, setting],
                      sort_keys=True, ensure_ascii=False)


def _parts(design: dict) -> set[str]:
    return {name.partition(".")[0] for name in design if "." in name}


def _changed_since(then: dict, now: dict) -> str:
    """What was changed in the circuit after a run of it."""
    changed = [{"name": n, "before": then.get(n), "after": now.get(n)} for n in sorted({*then, *now})
               if n not in then or n not in now or not design_page.same(then[n], now[n])]
    return "；".join(design_page.describe(changed, limit=design_page.MAIN_BAD))


def _operating_points(given: dict) -> dict:
    """{case: what it stands for in words}, of the table a run was given."""
    try:
        cases = design_spec.cases(given["spec"])
    except (KeyError, TypeError, ValueError):
        return {}
    return {c.id: "，".join(f"{name} {c.values[key]:g} {unit}" for key, name, unit in CASE_TEXT
                           if design_margin._number(c.values.get(key))) for c in cases}


def find(events: list[dict], bound: dict) -> list[dict]:
    """The tables run in this workspace whose readings the page bound to the run ``bound`` does not show, those with
    something wrong first, those run on the circuit as it stands (``here``) before the others.  A table run again word
    for word shows its latest readings, unless the circuit has lost a part since (a test contact taken out again): what
    was read with that part in stays.  ``also``: indicators with something wrong that the page reads too, for the
    owner to compare; whether one reading answers the other is not decided here."""
    runs = [e for e in events if e.get("kind") == "run"]
    designs, marks = design_page.designs(runs), design_page.versions(runs)
    files, tables, made, given = {}, {}, {}, {}
    now = designs[-1] if designs else {}
    for n, e in enumerate(runs):
        if not e.get("report_file"):
            continue
        given[n] = _given(e)
        made[n] = [{**design_page._completed(r, e, files), "under": design_page.tidy_conditions(e.get("conditions")),
                    "here": marks[n] == marks[-1]} for r in _rows(e)]
        if made[n] or e.get("spec_sha256"):         # else a log of an older version that kept neither
            tables.setdefault((_table(e, given[n]), frozenset(_parts(designs[n]) - _parts(now))), []).append(n)
    mine = next((key for key, ns in tables.items() if any(runs[n]["report_file"] == bound["report_file"] for n in ns)), None)
    page = {r["indicator"] for n in tables.get(mine, []) for r in made[n] if r["here"]}
    out = []
    for key, ns in sorted(tables.items(), key=lambda item: -item[1][-1]):
        if key == mine:
            continue
        ns.sort(key=lambda n: (marks[n] == marks[-1], n))       # the circuit as it stands has the last word
        last = ns[-1]
        rows = {(r["indicator"], r["case"], r["under"]): r for n in ns for r in made[n]}
        ran = {c for n in ns if marks[n] == marks[last] for c in runs[n].get("cases_run") or []}
        table = [{**t, "here": rows.get((t["indicator"], t["case"], t["under"]), {}).get("here", True)}
                 for t in design_page.by_indicator(list(rows.values()))]
        bad = [t for t in table if design_page.standing(t) in BAD]
        undecided = [t for t in table if design_page.standing(t) in OPEN]
        file = Path(runs[last]["report_file"])
        out.append({"title": str(_read(file).get("title") or "").strip() or file.parent.name, "report_file": str(file),
                    "here": marks[last] == marks[-1], "changed": _changed_since(designs[last], now), "indicators": len(table),
                    "unrun": [c for c in runs[last].get("all_cases") or {} if c not in ran],
                    "points": _operating_points(given[last]), "bad": bad, "open": undecided,
                    "also": [t["indicator"] for t in [*bad, *undecided] if t["indicator"] in page]})
    return sorted(out, key=lambda t: (not t["bad"], not unsettled(t), not t["here"]))


def unsettled(table: dict) -> bool:
    """Whether a table has anything the owner would have to decide about."""
    return bool(table["bad"] or table["open"] or table["unrun"] or not table["indicators"])


def brief(tables: list[dict]) -> list[dict]:
    """What the tool's answer and the design log keep of them."""
    return [{"title": t["title"], "report_file": t["report_file"], "this_circuit": t["here"],
             **({} if t["here"] else {"changed_since": t["changed"]}),
             "failing": [r["indicator"] for r in t["bad"]], "undecided": [r["indicator"] for r in t["open"]],
             **({"unrun_cases": t["unrun"]} if t["unrun"] else {})} for t in tables]


def _said(t: dict, most: int | None) -> str:
    def some(rows, each, gap="；"):
        cut = rows[:most]
        return gap.join(each(r) for r in cut) + ("等" if len(rows) > len(cut) else "")

    def name(r):
        return f"{r['indicator']} {r['label']}".strip()

    def when(r):
        return "，改电路以前读的" if t["here"] and not r["here"] else ""
    if not t["indicators"] and not t["unrun"]:
        return "读数没有留下来，不知道有没有不合格的"
    said = [f"不合格或余量不够 {len(t['bad'])} 项（"
            + some(t["bad"], lambda r: f"{name(r)} 读到 {r['reading']}，要求 {r['target']}{when(r)}") + "）"
            if t["bad"] else "没有不合格的"]
    if t["open"]:
        said.append(f"还没有结论 {len(t['open'])} 项（" + some(t["open"], lambda r: name(r) + when(r)) + "）")
    if t["unrun"]:
        said.append(f"{len(t['unrun'])} 个工况没跑："
                    + some(t["unrun"], lambda c: c + (f"（{t['points'][c]}）" if t["points"].get(c) else ""), "、"))
    if t["also"]:
        said.append(f"其中 {some(t['also'], str, '、')} 这一页也读了，两边测的不一定是同一件事，请对照")
    return "；".join(said if len(said) > 1 or t["bad"] else ["没有不合格的，也没有还没结论的"])


def _where(t: dict) -> str:
    """Which circuit a table was run on, when it is not the one on the page."""
    return "" if t["here"] else ("跑它的不是现在这版电路" + (f"，之后电路改过：{t['changed']}" if t["changed"] else "")
                                 + "。它能不能代表现在的电路，由设计者说明，或者重跑")


def _which(t: dict) -> str:
    return f"“{t['title']}”（报告 {Path(t['report_file']).parent.name[:14]}，{t['indicators']} 项读数）"


def first_lines(tables: list[dict], report: dict | None, report_dir: Path | None, shown: int) -> list[str]:
    """What opens the page when tables are left out: which one it shows, which it does not, what is wrong in those."""
    if not tables:
        return []
    own = {"title": str((report or {}).get("title") or "").strip() or "本页的指标表", "indicators": shown,
           "report_file": str((report_dir or Path("—")) / "report.json")}
    out = [f"**先看这里：还有 {len(tables)} 张指标表的结果没有放进这一页。**", f"   a. 这一页只用了{_which(own)}。"]
    for letter, t in zip("bcdefgh", tables[:SHOWN]):
        out.append(f"   {letter}. 没放进来：{_which(t)}：" + "；".join(filter(None, [_said(t, design_page.MAIN_BAD), _where(t)])) + "。")
    if rest := tables[SHOWN:]:
        counts = [f"{name} {n} {unit}" for name, unit, n in (
            ("不合格或余量不够", "项", sum(len(t["bad"]) for t in rest)), ("还没有结论", "项", sum(len(t["open"]) for t in rest)),
            ("没跑的工况", "个", sum(len(t["unrun"]) for t in rest)),
            ("读数没有留下来的", "张", sum(not t["indicators"] and not t["unrun"] for t in rest))) if n]
        out.append(f"   其余 {len(rest)} 张见附录" + (f"，里面还有{'、'.join(counts)}" if counts else "") + "。")
    return [*out, "   同意这一页只算同意它自己的读数。要一起看，就让设计者用这版电路跑的那几份报告另开一页，或并成一张指标表重跑。", ""]


def none_here(tables: list[dict], kind: str) -> str:
    """The page's "没有" when tables are left out: it speaks for its own table only."""
    if not tables:
        return "没有。"
    n = sum(len(t[kind]) for t in tables)
    unknown = any(not t["indicators"] or t["unrun"] for t in tables)
    return "这一页的表里没有；" + (f"没放进来的表里有 {n} 项，见最上面。" if n else
                            "没放进来的表见最上面。" if unknown else "没放进来的表里也没有。")


def appendix(tables: list[dict]) -> list[str]:
    return [line for n, t in enumerate(tables, 1)
            for line in (f"{n}、“{t['title']}”，报告 `{t['report_file']}`" + (f"。{_where(t)}" if not t["here"] else "") + "。",
                         f"   {_said(t, None)}。")]
