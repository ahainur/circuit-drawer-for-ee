"""Design first, evidence last: the design review, the three owner checkpoints and the tally.

Owner's decision of 2026-11-30.  The outside model no longer has to finish a problem
alone with every item proven.  It designs like a student with a supervisor:

1. plan      the topology, main values and control are settled; a design review asks the questions a
             reviewer would ask before any long run (who limits the inrush when a switch closes, the
             start-up order, short circuit, loss of input and reconnect); the owner looks and nods;
2. results   every reading keeps its design margin (design_margin.py) or the design is changed and
             run again; the owner looks at the margin table and the key waveforms and nods;
3. figures   the list of figures is agreed before they are drawn.

Progress is read from what each change of the circuit did and how often the owner had to say
"change this" - not from a count of proven items, and not from how many simulations were run with a
different switch instant.  Both are kept in ``design-log.json`` in the output directory, written by
the tools themselves:

*  every simulation records the design values it ran with; the difference from the run before is the
   change (sources, loads, initial conditions and the storage element under test are operating
   conditions, not design values, and are left out).  A run that only moved a switch instant or a
   wire and moved no reading is a different way of testing the same circuit (design_page.py);
*  every checkpoint records the owner's own words.

What the owner is shown at a checkpoint is built in design_page.py: a first screen of a few lines
and an appendix.

The server cannot see whether a person really answered.  ``owner_words`` is what the model reports
the owner said; the log shows it so the owner can tell a nod that never happened.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from . import design_margin, design_page, inrush, result_validity, spice

STAGES = ("plan", "results", "figures")
STAGE_TEXT = {"plan": "检查点 1：方案定稿", "results": "检查点 2：仿真结果", "figures": "检查点 3：出图清单"}
LOG_NAME = "design-log.json"
ANSWER_MIN = 6            # characters: "有" or "已考虑" does not answer a review question
REASON_MAX = 600
NOTE_MAX = 200          # characters kept of how a reading was taken and of why it is undecided
WHOLE_APPROVALS = {"同意本版", "同意", "可以", "好", "好的", "通过", "确认", "批准", "ok", "yes", "approved", "approve"}


def approval_note(words: str) -> str | None:
    """Return the note after a whole-page approval, an empty string for a plain yes, or None."""
    words = words.strip()
    if words.casefold().rstrip("。.!！").strip() in WHOLE_APPROVALS:
        return ""
    # “可以先改” and “可以吗” start with the same characters as an approval.
    match = re.fullmatch(r"(?:同意本版|可以)[ \t]*(?:[，,。.!！：:；;—]+|\r?\n|(?=[（(]))\s*(.*)", words, re.DOTALL)
    return match[1].strip() if match else None


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- what counts as a design value
def fingerprint(table: dict) -> dict:
    """{name: value} of the design values of a circuit table: component values, the controller's
    constants, gains and limits, and the wiring.  Operating conditions are left out: V and I sources,
    initial conditions and whatever the bench names as input, load, storage, input switch or fixture (the
    test's own parts and timetable).  The timetable of any other switch (a precharge bypass, a contactor)
    belongs to the device under test and is a design value: nothing is guessed from a part's name."""
    sim = table.get("simulation") or {}
    under_test = bench_parts(table)
    out = {}
    for eid, cfg in (sim.get("components") or {}).items():
        if eid in under_test or not isinstance(cfg, dict):
            continue
        for key, value in cfg.items():
            if key not in ("initial", "delay") and not (key == "state" and "frequency" in cfg):
                out[f"{eid}.{key}"] = value
    loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
    for name, item in (loop.get("inputs") or {}).items():
        if isinstance(item, dict) and "value" in item:
            out[f"给定 {name}"] = item["value"]
        if isinstance(item, dict) and "values" in item:
            out[f"给定 {name}"] = json.dumps(item["values"])
        if isinstance(item, dict) and "ramp" in item:
            out[f"给定爬升 {name}"] = item["ramp"]
        if isinstance(item, dict) and "ramp_from" in item:
            out[f"给定爬升起点 {name}"] = item["ramp_from"]
        if isinstance(item, dict) and "filter" in item:
            out[f"采样滤波 {name}"] = item["filter"]
    if loop.get("selector"):
        out["给定切换时刻"] = json.dumps(loop["selector"], sort_keys=True)
    control = loop.get("control") if isinstance(loop.get("control"), dict) else {}
    for block, tf in ((control.get("loop") or {}).get("tf") or {}).items():
        out[f"控制 {block}"] = json.dumps(tf, sort_keys=True, ensure_ascii=False)
    code = control.get("code") if isinstance(control.get("code"), dict) else {}
    for block, limit in (code.get("blocks") or {}).items():
        out[f"限幅 {block}"] = json.dumps(limit, sort_keys=True, ensure_ascii=False)
    if "fs" in code:
        out["控制采样频率"] = code["fs"]
    if isinstance(loop.get("control"), str):
        out["控制器文件"] = loop["control"]
    nets = table.get("netlist") or {}
    out["接线"] = hashlib.sha256(json.dumps(nets, sort_keys=True).encode()).hexdigest()[:12]
    return out


def bench_parts(table: dict) -> set[str]:
    """The parts whose settings are operating conditions, not design values (fingerprint leaves them out):
    the V and I sources and whatever the bench names as input, load, storage, input switch or fixture."""
    bench = table.get("bench") if isinstance(table.get("bench"), dict) else {}
    load = bench.get("load")
    named = {bench.get("input"), bench.get("storage"), bench.get("input_switch"), *fixtures(table),
             *(load if isinstance(load, list) else [load])}
    kinds = {e["id"]: e.get("kind") for e in table.get("elements", []) if isinstance(e, dict) and "id" in e}
    return {str(x) for x in named if isinstance(x, str) and x} | {eid for eid, kind in kinds.items() if kind in ("V", "I")}


def fixtures(table: dict) -> list[str]:
    """The parts the circuit's bench section declares as the test bench's own (bench.fixtures): the switch
    that plugs the bank in, an extra load and its switch."""
    bench = table.get("bench") if isinstance(table.get("bench"), dict) else {}
    return [str(x) for x in bench.get("fixtures") or [] if isinstance(x, str)]


def changed(before: dict, after: dict) -> list[dict]:
    """The design values that differ; "20m" and 0.02 are the same value."""
    return [{"name": k, "before": before.get(k), "after": after.get(k)}
            for k in sorted({*before, *after}) if not design_page.same(before.get(k), after.get(k))]


def unrelated(design: dict | None, other: dict) -> bool:
    """Whether a circuit has no part by a name the design on record has: a small circuit tried beside the design, not an edit
    of it.  Logged as one, it asked for a reason and an effect of 去掉 S、T、D，加 R1 and again of the way back
    (rehearsal, 2026-12-30).  Only single simulations are told apart: a batch of the design's own spec always counts."""
    parts = [{str(k).partition(".")[0] for k in d or {} if "." in str(k)} for d in (design, other)]
    return bool(parts[0]) and bool(parts[1]) and not parts[0] & parts[1]


# ---------------------------------------------------------------- the design review
def _limit_from_spec(spec: dict | None) -> float | None:
    limits = [i["max"] for i in (spec or {}).get("indicators", []) if isinstance(i, dict)
              and i.get("quantity") in ("storage_current", "input_current")
              and isinstance(i.get("max"), (int, float)) and i["max"] > 0]
    return min(limits) if limits else None


def _timeline(table: dict) -> list[str]:
    from .spice import SpiceError, switch_state
    comps = (table.get("simulation") or {}).get("components") or {}
    rows = []
    for eid, cfg in comps.items():
        if not isinstance(cfg, dict) or "state" not in cfg:
            continue
        try:
            got = switch_state(cfg, eid)
        except SpiceError:
            continue
        if got and len(got) > 1:
            rows.append(f"{eid}：" + "，".join(f"{t * 1e3:.6g} ms {'合' if level > 0.5 else '断'}" for t, level in got))
        elif got:
            rows.append(f"{eid}：全程{'合' if got[0][1] > 0.5 else '断'}")
    return rows


def _setpoint_steps(table: dict) -> list[str]:
    """Set-points that change on a timetable (closed_loop.selector): an enable after the precharge, for instance."""
    loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
    sel = loop.get("selector")
    if not isinstance(sel, dict):
        return []
    stepped = {k: v["values"] for k, v in (loop.get("inputs") or {}).items() if isinstance(v, dict) and "values" in v}
    press = sel.get("press", [])
    press = press if isinstance(press, list) else [press]
    times = "、".join(f"{(p[0] if isinstance(p, list) else p) * 1e3:.6g} ms" for p in press)
    return [f"给定值按时刻切换（{times}）：" + "；".join(f"{k} 依次取 {v}" for k, v in stepped.items())]


def _initial(table: dict) -> list[str]:
    return [f"{s['id']}：{'电源' if s['farad'] == float('inf') else '电容初值'} {s['volts']:.4g} V" for s in inrush.stores(table)]


def _control_limits(table: dict) -> list[str]:
    loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
    control = loop.get("control") if isinstance(loop.get("control"), dict) else {}
    rows = []
    for block, limit in ((control.get("code") or {}).get("blocks") or {}).items():
        if isinstance(limit, dict) and ("min" in limit or "max" in limit):
            rows.append(f"方块 {block} 限幅 {limit.get('min', '—')} ～ {limit.get('max', '—')}")
    if loop.get("protection"):
        rows.append("有保护段 closed_loop.protection：" + json.dumps(loop["protection"], ensure_ascii=False)[:200])
    return rows


def _corners(spec: dict | None) -> list[str]:
    if not spec:
        return ["没有给指标表：极限工况无法对照"]
    rows = []
    conditions = [c for c in (spec.get("conditions") or {}).values() if isinstance(c, dict)]
    for port, key, cond_key, label in (("input", "voltage", "input_voltage", "输入电压"),
                                       ("output", "current", "output_current", "输出电流")):
        rng = (spec.get(port) or {}).get(key) or {}
        for end in ("min", "max"):
            if not isinstance(rng.get(end), (int, float)):
                continue
            used = []
            for c in conditions:
                v = c.get(cond_key)
                values = v if isinstance(v, list) else [v]
                values += [e.get(cond_key) for e in c.get("events", []) if isinstance(e, dict)]
                used += [x for x in values if isinstance(x, (int, float))]
            hit = any(abs(x - rng[end]) <= 1e-9 * max(1.0, abs(rng[end])) for x in used)
            rows.append(f"{label}{'最小' if end == 'min' else '最大'} {rng[end]:g}：" + ("有工况覆盖" if hit else "没有工况用到这个值"))
    note = (spec.get("source") or {}).get("note")
    if note:
        rows.append(f"题目备注（元件容差、范围）：{note}")
    return rows or ["指标表没有写输入、输出范围"]


CHECKLIST = (
    ("inrush", "合闸冲击与预充",
     "每一次开关合上、每一次上电：两侧各是多少伏？电流由谁限、限到多少？电感电流的限流环管不管得到这条路？"),
    ("startup", "启动时序",
     "谁先上电？控制器开始工作前各电容是多少伏？给定值是一步给到还是有斜坡？启动过程中哪个量最接近限值？"),
    ("overcurrent", "过流与短路",
     "负载过载或短路时谁限流、限到多少、之后怎么恢复？限幅是按题目最大负载定的，还是按图里画的负载定的？"),
    ("power_loss", "断电与重接",
     "输入断开或限流时谁接管母线、能撑多久？负载功率、输入上限和储能在上下限之间的能量这本账算得过来吗？"
     "输入重新接上时母线和输入电流冲不冲？储能放到下限后怎么办？"),
    ("voltage_limits", "过压与欠压",
     "储能电压上限、下限各由哪个环守？负载突然卸掉时多出来的能量去哪里？给定值离题目限值留了多少？"),
    ("corners", "极限工况",
     "输入最低和最高、负载最小和最大、元件容差的两端（如电容 2.2 F 和 2.8 F）各有没有工况去跑？哪个角最难？"),
    ("stress", "器件应力",
     "开关的耐压和电流、电感的饱和电流按哪个工况核的？是最恶劣的那个工况吗（启动、过流动作前、最低输入）？"),
    ("measurement", "测量点与正方向",
     "每个判定量在哪两个点之间测？电流以哪个方向为正？判的是端口上的量，还是模型内部的理想量？"),
    ("margins", "余量计划",
     "每项指标的设计目标值是多少（限值往里收一个余量）？哪几项注定贴着限值，打算怎么办？"),
)

# asked only when the tool finds a case that will run too long (run_cost.review): the list stays nine items otherwise
RUN_COST = ("run_cost", "仿真耗时")

REVIEWER_PROMPT = (
    "你是设计评审，不是设计者。你不跑仿真、不补证据、不改图，只对着原理图和这张清单提问并判断回答是否站得住。"
    "逐项看“工具查到的事实”和设计者的回答：回答有没有说清“由谁、限到多少、依据是什么”？"
    "有没有只说“已考虑”而没有电路上的着落？给定值是不是贴着设计目标的边（例如母线给定离设计下限只有十几毫伏，"
    "而要求范围的中点还远）？发现说不通的，直接写出会出事的那个时刻和大致电流／电压。"
    "输出：最多三条你有疑问的项，最要紧的在前，每条写清是清单的哪一项、疑问是什么、建议怎么改；没有疑问的项不用写。"
    "用户只看这几条，不会自己再审一遍九项，所以不要把疑问留给用户去发现。")
FINDINGS_MAX = 3          # doubts the owner is shown on the first screen; a review that has more names the worst
FINDING_TEXT_MAX = 150    # characters of a concern or of a suggestion: one sentence each
# what the tool suggests where it flags an item itself; the numbers are in the item's facts
TOOL_ADVICE = {"inrush": "加预充电阻，压差降下来之后再旁路；阻值和压差见附录里这一项的工具事实",
               "startup": "把起动链接齐：预充期间封锁变换器，旁路合上后再放行，斜坡从放行算起，保护解除后重走；写法见附录里这一项的工具事实",
               "overcurrent": "给电感电流给定或占空比加限幅，或加过流保护",
               "power_loss": "调低输入限流给定，或把限流余量加大",
               "corners": "给没有覆盖到的那一端加一个工况",
               "margins": "把给定挪向范围中点；确实要偏的，说明为什么偏、偏了之后余量从哪里来"}


def check_findings(findings, known: set) -> list[dict]:
    """The reviewer's doubts as the page shows them: which item, what is doubted, what to do about it."""
    if not isinstance(findings, list) or len(findings) > FINDINGS_MAX:
        raise ValueError(f"findings 是评审有疑问的项，最多 {FINDINGS_MAX} 条，最要紧的在前；没有疑问交空列表 []")
    out = []
    for f in findings:
        if (not isinstance(f, dict) or f.get("item") not in known
                or not all(isinstance(f.get(k), str) and f[k].strip() for k in ("concern", "suggestion"))):
            raise ValueError("findings 每条写成 {\"item\": 清单项 id, \"concern\": 疑问（会出事的时刻和大致数值）, "
                             f"\"suggestion\": 建议怎么改}}，id 可用 {sorted(known)}")
        if any(len(f[k].strip()) > FINDING_TEXT_MAX for k in ("concern", "suggestion")):
            raise ValueError(f"findings 的 concern 和 suggestion 各一句话，不超过 {FINDING_TEXT_MAX} 个字")
        out.append({"item": f["item"], "concern": f["concern"].strip(), "suggestion": f["suggestion"].strip()})
    return out


def review(table: dict, spec: dict | None = None, *, voltage_at=None, base_dir=None,
           profile: str = "ieee-single") -> list[dict]:
    """The checklist with what the program can see for each question.  The energy budget of every case of
    the spec is added up here, before any run (energy_budget.py): a case whose limits cannot hold at the same
    time is flagged with its sums, so the owner decides it at the plan and nobody tunes a controller after it.
    So is what the cases will take to simulate (run_cost.py): a case longer than one run may take, or a long
    averaged case with comparators that switch the power stage by themselves, adds the item RUN_COST,
    flagged; otherwise the list stays as it is.  A protection whose summed channels cancel in this circuit
    (sense_cancel.py) flags the over-current item."""
    from . import energy_budget, input_limit, run_cost, sense_cancel, start_chain
    surge = inrush.check(table, limit_a=_limit_from_spec(spec), voltage_at=voltage_at, base_dir=base_dir)
    start = start_chain.of_table(table, base_dir) or {"facts": [], "flags": []}
    limit = input_limit.check(table, spec)
    energy, worst = energy_budget.plan_facts(energy_budget.for_plan(table, spec))
    edges = design_margin.setpoint_edges(table, spec)
    sums = sense_cancel.check(table, profile, base_dir)
    lost = [row for row in sums if row["cancels"]]
    facts = {
        "inrush": ([*(ev["text"] for ev in surge["events"]), *([surge["pending"]] if surge.get("pending") else [])]
                   or [surge["note"]]) if surge else ["电路还没有仿真设置，查不了合闸"],
        "startup": ["t = 0 时：" + "；".join(_initial(table) or ["没有带初值的电容或直流源"]),
                    *(["开关时序：" + "；".join(_timeline(table))] if _timeline(table) else
                      [] if start_chain.drives_contacts(table) and start["facts"] else ["没有按时刻切换的开关"]),
                    *_setpoint_steps(table), *start["facts"], *(f"缺一环：{x}" for x in start["flags"])],
        "overcurrent": [*_control_limits(table), *(row["text"] for row in sums)] or ["控制器里没有找到任何限幅或保护"],
        "power_loss": energy + ([limit["note"]] if limit and not (energy and limit.get("energy"))
                                else [] if limit else ["没有 add_control_loop 生成的输入限流核算"]) + (
            ["开关时序：" + "；".join(_timeline(table))] if _timeline(table) else []),
        "voltage_limits": ["现有给定值：" + ("，".join(f"{k} = " + (" → ".join(f"{x:g}" for x in v) if isinstance(v, list) else f"{v:g}")
                                                   for k, v in design_margin.setpoints(table).items())
                                         or "控制器没有定值给定")],
        "corners": _corners(spec),
        "stress": ["控制器调好后在最重工况调用 stress_table 或 choose_parts（worst_cases 可给几个难工况）"],
        "measurement": ["测量通道：" + ("，".join(f"{k} = {v}" for k, v in ((table.get('bench') or {}).get('probes') or {}).items())
                                      or "电路没有 bench.probes")],
        "margins": ([f"{t['indicator']}（{t['quantity']}）：限值 {_span(t['limits'])}，设计目标 {_span(t['aim'])}，余量 {t['needed']:.4g}"
                     for t in design_margin.targets(spec)] if spec else ["没有给指标表：列不出设计目标"])
                   + [e["text"] for e in edges],
    }
    flags = {"inrush": bool(surge and surge["flagged"]),
             "startup": bool(start["flags"]),
             "overcurrent": bool(lost) or not _control_limits(table),
             "power_loss": bool(worst or (limit and not limit["guaranteed"])),
             "corners": any("没有工况用到" in row for row in facts["corners"]),
             "margins": bool(edges)}
    found = {"inrush": next((ev["text"] for ev in (surge or {}).get("events", []) if ev.get("flag")), None),
             "startup": (start["flags"][0] + (f"（另有 {len(start['flags']) - 1} 处，见这一项的工具事实）"
                                              if len(start["flags"]) > 1 else "") if start["flags"] else None),
             "overcurrent": "；".join(row["text"] for row in lost) or None,
             "power_loss": (f"{worst['label']}：{worst['budget']['summary'].removeprefix('能量账：')}" if worst else None),
             "corners": "；".join(row for row in facts["corners"] if "没有工况用到" in row) or None,
             "margins": (edges[0]["text"] + (f"（另有 {len(edges) - 1} 处给定也贴着设计目标的边）" if len(edges) > 1 else "")
                         if edges else None)}
    rows = []
    for cid, title, question in CHECKLIST:
        row = {"id": cid, "title": title, "question": question, "facts": facts[cid], "flag": flags.get(cid, False)}
        if row["flag"]:
            row["concern"] = found.get(cid) or facts[cid][0]
            row["suggestion"] = (worst["budget"]["advice"] if cid == "power_loss" and worst else
                                 "；".join(map(sense_cancel.advice, lost)) if cid == "overcurrent" and lost else
                                 TOOL_ADVICE[cid])
        rows.append(row)
    if cost := run_cost.review(table, spec, base_dir):
        cid, title = RUN_COST
        rows.append({"id": cid, "title": title, "question": run_cost.QUESTION, "facts": cost["facts"], "flag": True,
                     "concern": cost["concern"], "suggestion": cost["suggestion"]})
    return rows


def _span(pair) -> str:
    lo, hi = pair
    if lo is not None and hi is not None:
        return f"{lo:.5g} ～ {hi:.5g}"
    return f"≥ {lo:.5g}" if lo is not None else f"≤ {hi:.5g}" if hi is not None else "—"


# ---------------------------------------------------------------- what a change did
RANK = {"over": 0, "thin": 1, "wide": 2}
SAME_SHARE = 0.05       # a reading that moved by less than 5 % of its needed margin did not move
TREND_TEXT = {"better": "改善", "worse": "变差", "same": "基本不变"}


def conditions(table: dict) -> str:
    """The values of what is under test (the bank's capacitance, the source's resistance) and how the bench's
    own fixtures are set (the bank plugged in at 60 ms or connected from the start), in words: readings
    are only compared between runs that agree here.  Source and load levels, starting voltages and the
    input switch's timetable belong to each case."""
    sim = table.get("simulation") or {}
    bench = table.get("bench") if isinstance(table.get("bench"), dict) else {}
    load = bench.get("load")
    ids = sorted(str(x) for x in {bench.get("input"), bench.get("storage"), *(load if isinstance(load, list) else [load])} if x)
    comps = sim.get("components") or {}
    kinds = {e["id"]: e.get("kind") for e in table.get("elements", []) if isinstance(e, dict) and "id" in e}
    said = []
    for eid in ids:
        part = comps.get(eid) or {}
        if "value" in part or "series_resistance" in part:
            said.append(f"{eid} {design_page.shown(part.get('value', '—'), design_page.KIND_UNIT.get(kinds.get(eid)))}"
                        + (f"（串联 {design_page.shown(part['series_resistance'], 'Ω')}）"
                           if "series_resistance" in part else ""))
    for eid in fixtures(table):
        part = comps.get(eid) or {}
        if eid == bench.get("input_switch"):
            continue  # also listed as a fixture: each case sets its timetable (spec_run.apply_case)
        if kinds.get(eid) in spice.PWM_SWITCHES:
            said.append(f"{eid} {design_page.timetable(part.get(design_page.TIMING, 'pwm'), eid)}")
        elif "value" in part:
            said.append(f"{eid} {design_page.shown(part['value'], design_page.KIND_UNIT.get(kinds.get(eid)))}")
    return "；".join(said) or "—"


def without_part(said: str, part: str) -> str:
    """conditions() text without what it says about ``part`` (its entries are joined by "；" and start
    with the part's name and a space)."""
    kept = [x for x in said.split("；") if not x.startswith(f"{part} ")]
    return "；".join(kept) or "—"


def rows_of(report: dict, *, base: Path | None = None, indicators: dict | None = None) -> list[dict]:
    """What the log keeps of each judged row of a run_design_cases report.  The reading kept is the one
    the margin was graded on: the less favourable of the original and the half-step run.  Kept with it:
    the model the case ran on and its time compression, the reading's waveform (made absolute against
    ``base``, the report's folder) and the indicator's quantity (from ``indicators``, the spec as the run
    event keeps it): the results page decides from them whether a reading with margin is handed in with
    its value and waveform (design_page.delivered)."""
    cases = {c.get("id"): c for c in report.get("cases", []) if isinstance(c, dict)}
    out = []
    for r in report.get("results", []):
        m = r.get("margin") or {}
        shown = r.get("value_text", "—")
        if m.get("shown"):
            shown = m["shown"]          # a reading that is not the row's own, or none: the margin says which
        elif isinstance(m.get("value"), (int, float)):
            shown = design_margin.show(m["value"], r.get("unit") or "")
        ran = [cases[c] for c in str(r.get("case") or "").split(",") if c in cases]
        models = {c.get("model") for c in ran}
        figure = r.get("figure")
        if figure and base is not None and not Path(figure).is_absolute():
            figure = str(Path(base) / figure)
        quantity = ((indicators or {}).get(r.get("indicator")) or {}).get("quantity")
        staged = r.get("two_stage") if isinstance(r.get("two_stage"), dict) else {}
        caveat = None
        if staged.get("complete") or staged.get("within"):
            # a long case run as an averaged whole and switching windows, every window within limits
            from .two_stage import HOLDUP_CAVEAT, worst_figure
            window_figure = worst_figure(r)
            if window_figure and base is not None and not Path(window_figure).is_absolute():
                window_figure = str(Path(base) / window_figure)
            if quantity == "holdup_time":
                # a hold-up on its windows: held to the end of its observation is a lower bound, to the digit
                # the windows read; the storage drift between them is not in it yet
                if staged.get("lower_bound") and isinstance(m.get("value"), (int, float)):
                    shown = f"≥ {m['value']:.6g} s"
                caveat = HOLDUP_CAVEAT
        out.append({"indicator": r.get("indicator"), "case": r.get("case"), "value_text": shown,
                    "status": r.get("status"), "class": m.get("class"), "margin": m.get("margin"),
                    "needed": m.get("needed"), "label": r.get("label"), "target": r.get("target"),
                    # the step disagreement the margin was graded with (same-window pairs, design_margin.grade):
                    # a two-stage row handed in despite it needs its margin less this (design_page.short_after_spread)
                    **({"spread": m["spread"]} if isinstance(m.get("spread"), (int, float)) else {}),
                    **({"unit": r["unit"]} if r.get("unit") else {}),
                    **({"losses": r["losses"]} if r.get("losses") else {}),
                    **({"model": models.pop()} if len(models) == 1 and None not in models else {}),
                    # the only averaged legs are the line-frequency ones: the record shows what a switching one does
                    **({"line_leg_only": True} if any(c.get("line_leg_only") for c in ran) else {}),
                    **({"speedup": max(c.get("speedup") or 1 for c in ran)} if ran else {}),
                    **({"figure": str(figure)} if figure else {}),
                    **({"quantity": quantity} if quantity else {}),
                    # a bench item (bench_items.py): its reading is an estimate, the page lists it as 待实测
                    **({"bench": r["bench"]} if isinstance(r.get("bench"), dict) else {}),
                    **({"two_stage": True, **({"window_figure": str(window_figure)} if window_figure else {}),
                        # within limits at both steps, the two disagreeing: the spread is in the margin
                        **({} if staged.get("complete") else {"two_stage_loose": True})}
                       if staged.get("complete") or staged.get("within") else {}),
                    **({"caveat": caveat} if caveat else {}),
                    # what the margin was graded on when it is not the reading itself; what an estimate still needs
                    **({"margin_basis": m["basis"]} if m.get("basis") else {}),
                    **({"lacks": m["lacks"]} if m.get("lacks") else {}),
                    # what kept a two-stage row's windows from handing it in, whole (close_out reads it, not the note)
                    **({"windows_open": list(staged["open"])} if staged.get("open") and not staged.get("complete") else {}),
                    # how the reading was taken and why it is undecided: the page says so next to the number
                    **{k: str(r[k])[:NOTE_MAX] for k in ("basis", "note") if r.get(k)}})
    return out


def spec_digest(spec) -> str:
    return hashlib.sha256(json.dumps(spec, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def stored_digest(path: Path) -> str:
    """The digest of what a file a run keeps of its input holds (its content, not its line ends).  The design log
    has it too: a table that was changed in the file afterwards may still read as a circuit, but as another one."""
    return spec_digest(json.loads(path.read_text(encoding="utf-8")))


def spec_record(spec: dict, ran: list[str], given: list[str] | None = None) -> dict:
    """What a run_design_cases event keeps of the spec it ran: every case with its indicators, the cases
    this run made, each indicator's limits, quantity and own margin, and a digest of the spec.  The results
    page counts a case as run when any batch of the circuit as it stands ran it under the same spec
    (design_page.coverage), not only the last report, and checks a reading taken outside the batch table
    against the indicator's own limits.  ``given``: the cases it was to run, the ones that stopped among them;
    whoever reads an older batch's files later checks them against it (initial_readings.Run)."""
    from . import design_spec
    indicators = {}
    for ind in spec.get("indicators", []):
        if isinstance(ind, dict) and ind.get("id"):
            lower, upper = design_margin.bounds_of(ind)
            indicators[ind["id"]] = {"quantity": ind.get("quantity"), "limits": [lower, upper],
                                     **({"margin": ind["margin"]} if design_margin._number(ind.get("margin")) else {})}
    return {"all_cases": {c.id: list(c.indicators) for c in design_spec.cases(spec)}, "cases_run": list(ran),
            **({"cases_given": list(given)} if given is not None else {}),
            "indicators": indicators,
            "spec_sha256": spec_digest(spec)}


def effects(before: dict, after: list[dict], under: str | None = None) -> list[dict]:
    """Each reading against the same indicator and case before the change: how far from its limit it
    was and is, and whether its margin class or verdict got better or worse."""
    out = []
    for row in after:
        old = before.get((row["indicator"], row["case"]))
        if old is None:
            continue
        a, b = old.get("margin"), row.get("margin")
        ra, rb = RANK.get(old.get("class"), -1), RANK.get(row.get("class"), -1)
        trend = "same"
        if ra == rb and old.get("value_text") == row.get("value_text"):
            pass                                            # the same to the digits anyone is shown
        elif ra != rb:
            trend = "better" if rb > ra else "worse"        # the margin class decides before the distance does
        elif isinstance(a, (int, float)) and isinstance(b, (int, float)):
            needs = [n for n in (old.get("needed"), row.get("needed")) if isinstance(n, (int, float))]
            floor = SAME_SHARE * max(needs) if needs and max(needs) > 0 else 1e-12
            trend = "better" if b - a > floor else "worse" if a - b > floor else "same"
        broke = rb < ra or (old.get("status") == "pass" and row.get("status") == "fail")
        fixed = rb > ra and rb == RANK["wide"]
        out.append({"indicator": row["indicator"], "case": row["case"], "before": old.get("value_text"),
                    "after": row.get("value_text"), "class_before": old.get("class"), "class_after": row.get("class"),
                    "trend": trend, **({"broke": True} if broke else {}), **({"fixed": True} if fixed else {}),
                    **({"under": under} if under else {})})
    return out


def _where(item: dict) -> str:
    return f"{item['indicator']}（{item['case']}" + (f"，{item['under']}" if item.get("under") else "") + "）"


def settle(events: list[dict], index: int) -> None:
    """Fill in what the design change at events[index] did, from every run of that design since: the
    readings also taken before the change (same indicator, case and conditions under test), the cases
    not run again, and the readings under conditions that were never run before (nothing to compare
    with, so they stand as they are: the maximum bank after a precharge change)."""
    change = events[index]
    base, after, reported = {}, {}, False
    previous_version = 0
    for e in events[:index]:
        if e["kind"] != "run":
            continue
        if e.get("changed"):
            previous_version += 1
        for r in e.get("rows", []):
            base.setdefault(design_page.tidy_conditions(e.get("conditions")), {})[r["indicator"], r["case"]] = (previous_version, r)
    for e in events[index:]:
        if e["kind"] != "run":
            continue
        if e is not change and e.get("changed"):
            break                                   # the next change: this one's record is closed
        if e.get("rows") is not None:
            reported = True
            after.setdefault(design_page.tidy_conditions(e.get("conditions")), {}).update(
                {(r["indicator"], r["case"]): r for r in e["rows"]})
    if not reported:
        return
    many = len(set(base) | set(after)) > 1
    change["effects"], change["unchecked"], change["elsewhere"], change["historical"] = [], [], [], []
    for cond, old in base.items():
        new = after.get(cond, {})
        tag = cond if many else None
        adjacent = {key: row for key, (version, row) in old.items() if version == previous_version}
        change["effects"] += effects(adjacent, list(new.values()), tag)
        for key in new:
            if key not in old:
                continue
            version, row = old[key]
            if version < previous_version:
                change["historical"].append({"indicator": key[0], "case": key[1], "under": tag,
                                             "from_version": version, "to_version": previous_version + 1,
                                             "before": row["value_text"], "after": new[key]["value_text"]})
        change["unchecked"] += sorted(_where({"indicator": i, "case": c, "under": tag}) for i, c in old if (i, c) not in new)
    for cond, new in after.items():
        change["elsewhere"] += [{"indicator": r["indicator"], "case": r["case"], "under": cond,
                                 "value": r.get("value_text"), "class": r.get("class")}
                                for key, r in new.items() if key not in base.get(cond, {})]


def change_text(n: int, event: dict, *, closed: bool = False) -> list[str]:
    """One design change as the owner reads it: what, why, what it did to the same cases, what it cost.
    closed: another change followed, so the cases this one left unrun are that change's to run."""
    cls = design_margin.CLASS_TEXT
    lines = [f"{n}、第 {n} 次修改",
             "   改了什么：" + "；".join(what_changed(event["changed"], event.get("kinds"), event.get("added"))),
             "   为什么改：" + (event.get("reason") or "（模型没有写原因）")]
    moved = [e for e in event.get("effects", []) if e["trend"] != "same" or e["class_before"] != e["class_after"]]
    good = [e for e in moved if e["trend"] == "better"]
    bad = [e for e in moved if e["trend"] == "worse"]
    def one(e):
        was, now = cls.get(e["class_before"], "—"), cls.get(e["class_after"], "—")
        return f"{_where(e)}{e['before']} → {e['after']}，" + (f"{was} → {now}" if was != now else f"仍然{now}")
    if "effects" not in event:
        lines.append("   效果：这次仿真不是批量工况，没有逐项读数可比")
    else:
        lines.append("   同一工况改善的：" + ("；".join(one(e) for e in good) or "没有"))
        lines.append("   同一工况变差的：" + ("；".join(one(e) + ("　**改坏了**" if e.get("broke") else "") for e in bad)
                                        or "没有指标变差"))
        if event.get("unchecked") and closed:
            lines.append(f"   下一次修改之前没有重跑的有 {len(event['unchecked'])} 项，由后面的修改接着跑")
        elif event.get("unchecked"):
            left = event["unchecked"]
            lines.append(f"   改动后还没有重跑的 {len(left)} 项：" + "、".join(left[:design_page.LIST_MAX])
                         + ("等（全部在返回值的 unchecked 里）" if len(left) > design_page.LIST_MAX else ""))
        if event.get("elsewhere"):
            lines.append("   这版设计在别的被测条件下（改动前没跑过，无从比较）："
                         + "；".join(f"{_where(e)}{e['value']}，{cls.get(e['class'], '—')}" for e in event["elsewhere"]))
        for e in event.get("historical", []):
            lines.append(f"   跨版本参考，上版缺少这一读数：{_where(e)} 第 {e['from_version']} 版 {e['before']} → "
                         f"第 {e['to_version']} 版 {e['after']}。本次单独效果待核。")
    return lines


def what_changed(changed: list[dict], kinds: dict | None = None, added: list | None = None) -> list[str]:
    """The changed design values as a person reads them: part names, engineering units, a switch's
    timetable in words; the wiring is said to have changed (its fingerprint means nothing to a reader)."""
    return design_page.describe(changed, kinds, added=added)


def record_of(number: int, event: dict, *, continued: bool = False, closed: bool = False) -> dict:
    """A design change as the tools return it."""
    record = {"number": number, "changed": event["changed"], "reason": event.get("reason", ""),
              **{k: event[k] for k in ("effects", "unchecked", "elsewhere", "historical") if k in event},
              "worse": [e for e in event.get("effects", []) if e["trend"] == "worse"],
              "text": "\n".join(change_text(number, event, closed=closed))}
    switches = design_page.timing_only(event)
    if switches:
        record["fixture_hint"] = (
            f"这次只改了开关 {'、'.join(switches)} 的动作时刻。装置自己的开关（预充旁路、接触器）改了时刻就是改了电路，"
            "之前的读数要用这一版重跑。它如果是测试台的开关（电容组热插、附加负载的投切），在电路的 bench.fixtures 里写上它："
            "以后它的动作时刻按被测条件记，不算改电路")
    if continued:
        record["continued"] = True          # the same design run again: its record with the new readings
    if not record["reason"]:
        record["missing_reason"] = ("这次改了设计却没有写原因：下次调用时用 change_note 写明针对哪一项、预期改善多少；"
                                    f"这一次用 checkpoint(stage, change_notes={{\"{number}\": 原因}}) 补上")
    return record


# ---------------------------------------------------------------- the log
def _log_write(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.transaction():
            return method(self, *args, **kwargs)
    return locked


class DesignLog:
    """design-log.json in the output directory: runs with their parameter changes, the review, checkpoints."""

    def __init__(self, directory: Path, workspace: Path | None = None):
        self.path = Path(directory) / LOG_NAME
        self.workspace = (workspace or self.path.parent.parent).resolve()
        self._lock = threading.RLock()
        self._writing = False
        self.target = None
        self._saved = {}

    def edited(self, parent_id, parent, candidate):
        """Follow edits to the measured circuit only. Looking at another candidate is read-only."""
        if parent is None:
            if candidate.kind == "circuit" and self.path.is_file():
                bound = self.load().get("evidence_source", {})
                if result_validity.same_components(self.workspace, bound, candidate.table, self.target):
                    self.target = candidate
            return
        if parent.kind != "circuit":
            return
        if self.target is parent:
            self.target = candidate
            return
        data = self.load()
        bound = data.get("evidence_source", {})
        source = data.get("saved_copy", {}).get("file") or bound.get("power_file") or bound.get("file")
        if source and self.workspace / source == parent.source_path:
            self.target = candidate
            return
        # Short-window variants can have run after the original delivery candidate.
        for event in reversed(data["events"]):
            if event["kind"] == "run":
                if event.get("candidate_id") == parent_id:
                    self.target = candidate
                    return
                if event.get("changed"):
                    break

    def evidence(self, candidate):
        if candidate.kind == "circuit" and self.path.is_file():
            return result_validity.check(self.workspace, self.load(), candidate)
        return None

    def saved(self, candidate, path):
        """Remember a saved working copy separately from the source of the measurements."""
        self._saved[candidate] = str(path.relative_to(self.workspace))
        if self.target is not candidate or not self.path.is_file():
            return
        with self.transaction():
            data = self.load()
            if data.get("design") is not None:
                data["saved_copy"] = {"file": self._saved[candidate], "revision": candidate.revision}
                self._save(data)

    @contextmanager
    def transaction(self):
        from .ai.presets import _file_lock
        with self._lock:
            if self._writing:
                yield
                return
            with _file_lock(self.path):
                self._writing = True
                try:
                    yield
                finally:
                    self._writing = False

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict) or not isinstance(data.get("events", []), list) \
                or not all(isinstance(event, dict) for event in data.get("events", [])):
            raise ValueError(f"设计日志 {self.path.name} 的格式不对，读不了：{self.path}")
        data.setdefault("problem", "")
        data.setdefault("events", [])
        switch = data.get("input_switch")
        if isinstance(switch, str) and switch:
            for e in data["events"]:
                if isinstance(e.get("conditions"), str):
                    e["conditions"] = without_part(e["conditions"], switch)
        return data

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pending = self.path.with_suffix(".tmp")
        pending.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        pending.replace(self.path)

    @_log_write
    def ask(self) -> int:
        """The number of a simulation, taken when it is asked for and written into its entry (``asked``) when it ends.

        Entries stand in the order the simulations ended.  Two may run at once, so the last one may be the one asked
        for first, under conditions given up since.  A count says so and a clock would not: it can be set back."""
        # Reserve under the same workspace file lock as add(). A second server cannot see an in-flight
        # request in events yet. A cancelled request leaves a gap, never a fictitious run.
        data = self.load()
        known = [event["asked"] for event in data["events"] if type(event.get("asked")) is int]
        number = max([data.get("last_asked", 0), *known]) + 1
        data["last_asked"] = number
        self._save(data)
        return number

    def aside(self, table: dict) -> bool:
        """Whether a single simulation of ``table`` stands beside the design on record (``unrelated``)."""
        return unrelated(self.load().get("design"), fingerprint(table))

    @_log_write
    def add(self, kind: str, **fields) -> dict:
        data = self.load()
        data["events"].append({"at": _now(), "kind": kind, **fields})
        self._save(data)
        return data

    @_log_write
    def run(self, tool: str, table: dict, *, reason: str | None = None, report: dict | None = None,
            bound_candidate=None, resolved: dict | None = None, **more) -> dict | None:
        """Record a simulation.  When the design values differ from the run before, the returned record
        says what changed, why (the model's own words), and what the change did to every reading that
        was also taken before it.  Later run_design_cases reports of the same design add their readings
        to that record (the failed case first, the other cases after) and return it again."""
        data = self.load()
        bench = table.get("bench") if isinstance(table.get("bench"), dict) else {}
        if isinstance(bench.get("input_switch"), str) and bench["input_switch"] != data.get("input_switch"):
            # the bench's input switch: runs logged before conditions() left it out still name its timetable
            data["input_switch"] = bench["input_switch"]
            for e in data["events"]:
                if isinstance(e.get("conditions"), str):
                    e["conditions"] = without_part(e["conditions"], bench["input_switch"])
        now = fingerprint(table)
        before = data.get("design")
        if tool == "simulate_candidate" and unrelated(before, now):
            data["events"].append({"at": _now(), "kind": "aside", "tool": tool, "conditions": conditions(table), **more})
            self._save(data)
            return None
        diff = changed(before, now) if before is not None else []
        if bound_candidate is not None:
            try:
                bound = result_validity.source(self.workspace, bound_candidate, resolved or table)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
                # Keep a completed run, but never publish a grade with an unknown input binding.
                bound = {"unverified": True, "physical": {}}
            prior = data.get("evidence_source")
            if prior:
                diff = result_validity.design_changes(before, now, prior["physical"], bound["physical"])
            if bound_candidate in self._saved:
                bound.update(file=self._saved[bound_candidate], revision=bound_candidate.revision)
            if bound_candidate is self.target:
                data.pop("saved_copy", None)
            data["evidence_source"] = bound
        elif tool != "simulate_candidate":
            # No document binding (e.g. a standalone log import) supersedes the old source too.
            self.target = None
            data.pop("saved_copy", None)
            data.pop("evidence_source", None)
        data["design"] = now
        data.pop("screened", None)
        if diff and not (reason or "").strip():
            # the reasons were given while the change was screened, step by step
            last = max((i for i, e in enumerate(data["events"]) if e["kind"] == "run"), default=-1)
            reason = "；".join(dict.fromkeys(e["reason"] for e in data["events"][last + 1:]
                                            if e["kind"] == "screen" and e.get("reason")))
        event = {"at": _now(), "kind": "run", "tool": tool, "changed": diff, "conditions": conditions(table), **more}
        if report is not None:
            base = Path(more["report_file"]).parent if more.get("report_file") else None
            event["rows"] = rows_of(report, base=base, indicators=more.get("indicators"))
        if diff:
            event["reason"] = (reason or "").strip()[:REASON_MAX]
            kinds = {e["id"]: e.get("kind") for e in table.get("elements", []) if isinstance(e, dict) and "id" in e}
            heads = {c["name"].partition(".")[0] for c in diff if "." in c["name"]}
            event["kinds"] = {head: kinds.get(head) for head in sorted(heads) if head in kinds}
            event["added"] = sorted(head for head in heads if not any(k.startswith(head + ".") for k in before))
        data["events"].append(event)
        marks = [i for i, e in enumerate(data["events"]) if e["kind"] == "run" and e.get("changed")]
        record = None
        if marks and (diff or report is not None):
            # this run changed the design, or adds readings to the change it is still a run of
            settle(data["events"], marks[-1])
            record = record_of(len(marks), data["events"][marks[-1]], continued=not diff)
        self._save(data)
        return record

    @_log_write
    def screen(self, table: dict, readings: list[dict], *, reason: str | None = None, **more) -> dict | None:
        """Record a quick screening (quick_screen.py) beside the runs: it is not one of them, gives no page a reading
        and leaves the results pages as they are.  Returned: what changed since the last run or screening, why, and
        each reading next to the one an earlier screening gave of the same indicator and case."""
        data = self.load()
        now = fingerprint(table)
        last = data.get("screened") or data.get("design")
        diff = changed(last, now) if last is not None else []
        before = {(r["indicator"], r["case"]): r for e in data["events"] if e["kind"] == "screen" for r in e["readings"]}
        kept = [{k: r[k] for k in ("indicator", "case", "state", "value", "unit", "value_text") if k in r}
                for r in readings]
        # "differs", not "changed": only a run opens a new design version for the results page
        event = {"at": _now(), "kind": "screen", "differs": diff, "readings": kept, **more}
        if diff:
            event["reason"] = (reason or "").strip()[:REASON_MAX]
        data["events"].append(event)
        data["screened"] = now
        self._save(data)
        if not diff:
            return None
        return {"changed": diff, "reason": event["reason"], "compared": [
            {"indicator": r["indicator"], "case": r["case"], "before": was["value_text"], "after": r["value_text"],
             "state_before": was["state"], "state": r["state"]}
            for r in kept if (was := before.get((r["indicator"], r["case"])))]}

    @_log_write
    def reading(self, **fields) -> None:
        """A measure_waveform reading against limits, kept so a checkpoint can list it on the results page
        (readings=[{readout, indicator, case}]): what was read, where, and on which circuit."""
        data = self.load()
        data["events"].append({"at": _now(), "kind": "reading", **fields})
        self._save(data)

    def changes(self) -> list[dict]:
        """The run events that changed the design, in order."""
        events = self.load()["events"]
        marks = []
        for i, e in enumerate(events):
            if e["kind"] == "run" and e.get("changed"):
                settle(events, i)       # from the events as they stand: a log of an earlier version reads the same
                marks.append(e)
        return marks

    @_log_write
    def note(self, notes: dict | None = None, results: dict | None = None) -> None:
        """Fill in afterwards why a change was made ({change number: reason}) or what it did
        ({change number: result}: the designer's own reading, for a change no batch run measured)."""
        data = self.load()
        marks = [e for e in data["events"] if e["kind"] == "run" and e.get("changed")]
        for field, name, given in (("reason", "change_notes", notes), ("result", "change_results", results)):
            for key, text in (given or {}).items():
                if not str(key).isdigit() or not 1 <= int(key) <= len(marks) or not str(text).strip():
                    raise ValueError(f"{name} 写成 {{修改序号: 一句话}}，序号 1 到 {len(marks)}，内容不能空")
                marks[int(key) - 1][field] = str(text).strip()[:REASON_MAX]
        self._save(data)

    def _pages(self, events: list[dict]) -> dict:
        pages = {}

        def invalidate(stage):
            for s in STAGES[STAGES.index(stage):]:
                if s in pages:
                    pages[s]["status"] = "stale"

        for e in events:
            if e["kind"] == "run" and (e.get("changed") or e.get("report_file")):
                invalidate("results")
            if (e["kind"] == "review" and pages.get("plan", {}).get("status") in ("waiting_for_owner", "recorded")
                    and pages["plan"].get("candidate_id") != e.get("candidate_id")):
                invalidate("plan")
            if e["kind"] != "checkpoint":
                continue
            s = e["stage"]
            if e["action"] == "open":
                invalidate(s)
                status = "recorded" if e.get("unattended") else "waiting_for_owner"
                pages[s] = {**e, "status": status if e.get("page_id") else "stale"}
            elif s in pages and pages[s]["status"] == "waiting_for_owner" and pages[s]["page_id"] == e.get("page_id"):
                # a partial results page the owner approved stays marked partial: the figures page says so
                pages[s]["status"] = "approved" if e["action"] == "approve" else "revise"
                pages[s].update({k: e[k] for k in ("owner_note", "owner_option", "delegated_by") if e.get(k)})
        result = pages.get("results", {})
        if result.get("status") in ("waiting_for_owner", "approved", "recorded"):
            path = Path(result["report_file"]).resolve()
            try:
                valid = path.is_relative_to(self.workspace) and hashlib.sha256(path.read_bytes()).hexdigest() == result["report_sha256"]
            except OSError:
                valid = False
            if not valid:
                result["status"] = "stale"
                figure = pages.get("figures")
                if figure and (not figure.get("unattended") or figure.get("results_page_id") == result.get("page_id")):
                    figure["status"] = "stale"
        return pages

    def tally(self) -> dict:
        data = self.load()
        events = data["events"]
        runs = [e for e in events if e["kind"] == "run"]
        marks = [e for e in events if e["kind"] == "checkpoint"]
        pages = self._pages(events)
        evidence = result_validity.check(self.workspace, data, self.target, live=True)
        if evidence and evidence["status"] == "stale":
            for stage in ("results", "figures"):
                if stage in pages:
                    pages[stage]["status"] = "stale"
        answered = {}
        for e in events:
            if e["kind"] == "review":
                answered.update(e.get("answers", {}))
        # how often the design changed is here for the record; what each change did is in changes(), and
        # that, not a count, is what progress is read from (owner, 2026-11-30)
        return {"problem": data["problem"], "runs": len(runs),
                **({"evidence": evidence} if evidence else {}),
                "design_iterations": sum(bool(e["changed"]) for e in runs),
                "owner_approvals": sum(e["action"] == "approve" and not e.get("delegated_by") for e in marks),
                "delegated_approvals": sum(e["action"] == "approve" and bool(e.get("delegated_by")) for e in marks),
                "owner_revisions": sum(e["action"] == "revise" for e in marks),
                "checkpoints": {s: pages.get(s, {}).get("status", "not_opened") for s in STAGES}, "pages": pages,
                "review_answered": sorted(answered), "file": str(self.path)}


def tally_text(t: dict) -> str:
    done = {"approved": "已点头", "waiting_for_owner": "等用户看", "revise": "用户要求修改", "not_opened": "未到",
            "stale": "版本已变，需重新展示", "recorded": "已记录（无人模式）"}
    return (f"仿真 {t['runs']} 次，改电路 {t['design_iterations']} 次"
            + "（每次为什么改、同一工况前后各读到多少，见“每次修改的记录”）；"
            f"用户点头 {t['owner_approvals']} 次，"
            + (f"模型受用户委托代点 {t['delegated_approvals']} 次，" if t.get("delegated_approvals") else "")
            + f"要求修改 {t['owner_revisions']} 次；"
            + "，".join(STAGE_TEXT[s].split("：")[1] + ("由模型代点" if v == "approved" and t["pages"].get(s, {}).get("delegated_by")
                                                      else done[v]) for s, v in t["checkpoints"].items())
            + ("。" + t["evidence"]["note"] if t.get("evidence", {}).get("note") else ""))


# ---------------------------------------------------------------- checkpoints
def _margin_table(report: dict) -> list[str]:
    lines = ["| 指标 | 工况 | 读数 | 余量 | 判定程序 | 说明 |", "|---|---|---|---|---|---|"]
    for row in report.get("results", []):
        m = row.get("margin") or {}
        lines.append(f"| {row.get('indicator')} | {row.get('case')} | {row.get('value_text', '—')} | "
                     f"{design_margin.CLASS_TEXT.get(m.get('class'), '—')} | {row.get('status_text', row.get('status', ''))} | "
                     f"{m.get('text', '')} |")
    return lines


def pack(stage: str, *, summary: str, tally: dict, review_rows: list[dict] | None = None, answers: dict | None = None,
         reviewer: str = "", report: dict | None = None, attachments: list[str] | None = None,
         figures: list[str] | None = None, changes: list[dict] | None = None, partial: bool = False,
         details: str | None = None, question: str = "", options: list[str] | None = None,
         problems: list[dict] | None = None, events: list[dict] | None = None, report_dir: Path | None = None,
         tightest: list[str] | None = None, findings: list[dict] | None = None,
         page_dir: Path | None = None, root: Path | None = None, appendix_name: str = "appendix.md",
         identifiers: list[str] | None = None, unattended: bool = False, outside: list[dict] | None = None,
         cases: dict | None = None, basis_note: str | None = None, approves=None,
         figures_note: str | None = None, others: list[dict] | None = None) -> tuple[str, str]:
    """What the owner reads at a checkpoint, as Markdown: (the page, its appendix).  The page is a first
    screen of a few lines, one table and the changes of the circuit; the appendix has the rest.  Reports
    and logged rows of an older version are read as the current one judges them (design_margin.upgrade_report)."""
    report = design_margin.upgrade_report(report)
    events = design_margin.upgrade_events(events or [])
    table = _margin_table(report) if report is not None else []
    if report is not None:
        dm = report.get("design_margin") or {}
        if dm.get("unmapped"):
            table += ["", "原题中尚未映射的条款：" + "、".join(dm["unmapped"])]
        for title, keys in (("仍然贴着限值或超限的项", ("thin", "over")), ("没读到数或读数不可信的项", ("unread", "implausible"))):
            rows = [e for k in keys for e in dm.get(k, [])]
            if rows:
                table += ["", title + "：", *[f"{n}、{e['indicator']}（{e['case']}）：{e['text']}"
                                             + (f"。{e['why']}" if e.get("why") else "") for n, e in enumerate(rows, 1)]]
    return design_page.build(stage, STAGE_TEXT[stage], tally.get("problem", ""), summary=summary, details=details,
                             question=question, options=options or [], problems=problems or [],
                             tally_text=tally_text(tally), events=events or [], changes=changes or [],
                             review_rows=review_rows, answers=answers, reviewer=reviewer, report=report,
                             tightest=tightest, findings=findings,
                             report_dir=report_dir, margin_table=table, attachments=attachments, figures=figures,
                             partial=partial, page_dir=page_dir, root=root, appendix_name=appendix_name,
                             identifiers=identifiers or [], report_rows=rows_of(report, base=report_dir) if report is not None else None,
                             unattended=unattended, outside=outside, cases=cases, basis_note=basis_note,
                             figures_note=figures_note, others=others,
                             approves=approves)


def need_answers(rows: list[dict], answers: dict) -> list[str]:
    """Titles of the review questions still without a real answer (an item a source settles needs none)."""
    return [row["title"] for row in rows if not row.get("answer_optional")
            and len(str(answers.get(row["id"], "")).strip()) < ANSWER_MIN]


def snapshot(table: dict) -> dict:
    return copy.deepcopy(table)
