"""Why a reading is undecided, sorted into the few causes an engineer acts on differently.

The judging tool (spec_run, step_check, evidence) writes one verdict per row, and a row it cannot decide
is "open" with a note in words.  The pages used to count all of those as one number, "未判定 N 项", so a
solver that stopped, a reading that still needs its half-step check, a probe connected backwards and a
reading of a circuit that has since been changed all looked the same, and the number did not move while
the work behind it did.  This module only reads those notes and sorts them; it never changes a verdict.

The causes, in the order they are tried (the first that fits is the cause shown):

1. stale      the reading belongs to the circuit before its last change, or some of its cases were not
              run again after it (decided by the page from the design log, not from the note);
2. unmapped   a requirement of the original problem has no indicator in the table, so nothing was run for
              it: the requirement is first written into the table (a new indicator, or the one that
              covers it), and only then is there anything to run (2018 C kept 50 such rows over its reruns,
              and "change the load or the channel" sent the designer the wrong way);
3. aborted    the simulation, or the half-step run that checks it, did not finish: the solver stopped,
              ran out of time, or the disk or time budget refused to start it;
4. bench      the reading needs data a simulation cannot give: datasheet loss terms that are missing,
              part parameters, junction temperature, a measurement on the real board;
5. accuracy   the simulation finished, but the reading has not passed its accuracy checks: the run with
              the step halved disagrees or was not done, the average and switching models disagree, the
              item needs the switching model, the record is too coarse or too short to prove the steady
              state, or it is handed on to the second tier (PLECS);
6. condition  the test was not set up the way the requirement reads: a probe connected backwards, a
              missing channel, a reading window that is not a whole number of periods, a load or a
              range of the original problem that has no matching case;
7. other      none of the above; the note is shown as it is.
"""
from __future__ import annotations

import re

STALE, UNMAPPED, ABORTED, BENCH, ACCURACY, CONDITION, OTHER = (
    "stale", "unmapped", "aborted", "bench", "accuracy", "condition", "other")
ORDER = (STALE, UNMAPPED, ABORTED, BENCH, ACCURACY, CONDITION, OTHER)
LABEL = {STALE: "改电路后没重跑", UNMAPPED: "原题条款没对应到指标", ABORTED: "仿真没跑完", BENCH: "缺器件或实物数据",
         ACCURACY: "精度复核没过或没做", CONDITION: "测试条件或取样不对", OTHER: "其他原因"}
# what the designer does about each, one clause (the page's appendix and the tool's reply)
ACTION = {STALE: "用这一版电路把列出的工况重跑",
          UNMAPPED: "先把这条原题要求写进指标表（补一条指标，或注明由哪一项指标覆盖），再定工况去跑；调负载、换通道解决不了",
          ABORTED: "换跑法（短窗、接续、平均模型）让仿真跑完，不要来回改步长重试",
          BENCH: "补器件手册数据或实测，仿真本身给不出",
          ACCURACY: "补步长减半复核、开关级对照，或交二档 PLECS",
          CONDITION: "按原题改测试条件（负载、通道方向、取样窗）后重跑",
          OTHER: "看这一项的说明"}

# Phrases of the judging tool's own notes (spec_run, step_check, evidence, efficiency, run_budget), one
# pattern per cause.  "未收敛" is the half-step check; a solver that gives up writes "没跑成" or ngspice's
# own words.  Checked in ORDER, so "步长减半复核没跑成" is a run that did not finish, not an accuracy gap.
_PATTERNS = {
    UNMAPPED: r"没有对应指标|没对应到指标",
    ABORTED: r"没跑成|没有都跑成功|没有开跑|超时|timed?.?out|预算|已停止求解|求解中断|仿真中断|timestep too small|不收敛|singular matrix",
    BENCH: r"损耗不全|缺少的损耗项|手册|器件参数|结温|温升|实物|台架|实测数据",
    ACCURACY: r"步长减半|未收敛|两种模型|开关级|平均模型|PLECS|二档|只认开关模型|时间压缩|不判合格|三窗|判稳|稳态|模型证据|记录点间隔|最大步长|plan_evidence|需要 \w+ 证据",
    CONDITION: r"没填 settle|接反|正方向|负方向|通道|取样窗|取样区间|读数窗口|整数倍|过零点|原题|频率给定|负载|测试条件|事件起点|记录开头",
}
_COMPILED = {k: re.compile(v, re.I) for k, v in _PATTERNS.items()}


def cause(row: dict) -> str:
    """The cause of one undecided row: STALE when the page marked it so, otherwise from its note."""
    if row.get("stale") or row.get("pending_only"):
        return STALE
    text = " ".join(str(row.get(k) or "") for k in ("note", "error"))
    for key in ORDER[1:-1]:
        if _COMPILED[key].search(text):
            return key
    return OTHER


def sort(rows: list[dict]) -> dict[str, list[dict]]:
    """The undecided rows by cause, in ORDER; causes with no row are left out."""
    out = {key: [] for key in ORDER}
    for row in rows:
        out[cause(row)].append(row)
    return {key: got for key, got in out.items() if got}


def counts(rows: list[dict]) -> dict[str, int]:
    return {key: len(got) for key, got in sort(rows).items()}


def counts_text(got: dict[str, int]) -> str:
    """"仿真没跑完 2 项、精度复核没过或没做 5 项"."""
    return "、".join(f"{LABEL[key]} {n} 项" for key, n in got.items() if n)


def open_rows(results: list[dict]) -> list[dict]:
    """The undecided rows: open verdicts, less the bench items (待实测, see bench_items), which the
    simulation only estimates and which are not undecided."""
    from . import bench_items
    return [r for r in results if r.get("status") == "open" and not bench_items.whole(r)]
