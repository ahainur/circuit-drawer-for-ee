"""The close-out of a design's results: what each reading of the circuit as it stands needs next.

Owner 2026-12-05 (scope A of the closure chain): "自动补齐交付所需的读数和证据；余量不足先改设计；已经满足交付
条件的项，不追加正式复核".  This module is step 3 of that chain: the plan of a close-out, and the
switching evidence of averaged rows filled back through the batch.  It reads the design log, the batch folders and builds netlists; it never starts the
solver.  Running what it lists within a budget is step 4.

Every reading the results page is built from (design_page.current_readings: the newest reading of each
indicator, case and bench setting on the circuit as it stands) gets one action, by the first rule that
holds:

1. A pass or a fail of the frozen grader stays as it is (keep / redesign).
2. Undecided but handed in (design_page.delivered): its value and waveform go in, nothing more runs.
3. An efficiency read off the batch run itself (conduction losses only: an upper bound, never a verdict):
   its points (efficiency).  efficiency_points.py makes them from the batch's record of the case: a
   switching circuit per point (both ends and the middle of the item's bank-voltage range) and its
   half-step twin, held at the state the record shows there, and the efficiency_estimate calls; what the
   calls lack (a switch or diode without datasheet data, no parts file) is said with the row.  A point
   that cannot be made (no record, no window) leaves the row a gap that says why.
4. A wide margin the page cannot hand in yet: what delivered() refused is made good.
   a. A model that does not show the quantity (an averaged row of a switching-only reading): switching
      windows (windows).  The case runs again on the switching variant of the same circuit (its bridge
      legs on the switching model, nothing else changed) and two_stage.py runs it as an averaged whole
      and switching windows around every event, at both ends, and at the instant the averaged run came
      closest to the limit (windows_at: two stages do not hand a row in on windows that missed it).  The
      averaged whole steps as the design's own averaged runs of the case did (averaged_max_step), not at
      two_stage's general 5 us.  A case two stages refuse (legs that cannot be averaged on a case too
      long to run whole) is listed with the reason, not run (whole_switching).  A hold-up time is read in two
      stages too since 12-06: its window goes mostly before the averaged run's exit; when the switching
      model was already out of the band as that window opened, the next one covers the stretch just before
      it, never the same window again, and a gap when that stretch would reach back to the cut.
   b. A compressed time axis: the case on the original axis (original_axis).
   c. No waveform file: the case again, for its figure (redraw).
5. A thin or over margin on a reading that can be trusted: change the design first (redesign), with the
   reading, the limits and the margin it needs.  Only an indicator the caller names in ``review`` gets
   its precise evidence (review): the project rule "改过设计仍贴着限值的项才补精确证据" leaves the moment to
   the designer or the owner.
   A ripple or an efficiency whose record holds the start-up of the run and no steady part to estimate from
   (the row's ``lacks``, from design_margin) is not one: it says what to run again (bench, or gap for an item
   that is judged), never a redesign.
6. Nothing read, a reading that cannot be, or a cause delivered() does not hand in: a named gap (gap),
   with what the designer does about it (undecided.ACTION).  A run that did not finish is run again.
7. Readings of the circuit before its last change, cases not run: the case to run (rerun).

Filled back through the batch.  Evidence is made by run_design_cases, so every new row is
read by the batch's own grader with the case's own context (two_stage.window_reading for the windows),
logged against the same design (a leg's model is not a design value: design_flow.fingerprint), and the
results page takes the newest reading of each indicator, case and bench setting: the averaged row is
replaced and nothing reads its record again.  Records of the same run are reused (run_records.py).
Each run is made per case and bench setting, on the bench its readings were taken on (on_bench_of): the
circuit as it stands with the bench parts of that batch, so the new row lands on the same setting.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

ACTIONS = ("keep", "deliver", "bench", "windows", "whole_switching", "original_axis", "redraw", "rerun", "review",
           "efficiency", "redesign", "gap")
LABEL = {"keep": "合格，保留", "deliver": "余量够，交读数和波形（正式状态仍记未判定）",
         "windows": "补开关短窗：开关变体两段跑，读数回填这一行", "whole_switching": "要整段开关模型记录，不自动开跑",
         "original_axis": "按原时间轴补跑这个工况", "redraw": "补跑这个工况出波形图", "rerun": "补跑这个工况",
         "review": "点名复核：补精确证据", "efficiency": "补效率点：各点开关短窗按器件手册算损耗",
         "redesign": "先改设计", "gap": "证据缺口，程序补不了",
         "bench": "待实测：交估算和波形，由实物测，不补证"}
# where the numerical settings of a switching run of this design may come from (simulate_candidate runs)
SWITCHING_SETTINGS = ("node_capacitance", "reltol", "gear_reltol", "abstol", "voltage_tolerance",
                      "current_tolerance", "max_steps", "max_control_samples", "method")
ENDED_EARLY = "记录提前结束"      # spec_evidence.observe: the record does not reach the end of the case
WHOLE_ANYWAY = "仍整段跑"   # spec_run._two_stage_plan: two stages refused as not worth it, the case runs whole
STEP_PER_PERIOD = 100     # rule 4.2a: a switching run steps at most 1/100 of the switching period
RECORD_PER_PERIOD = 50    # spice: a PWM record holds at least 50 samples a period
PROMPT = ("余量够、且结果页已算“交读数”的未判定项，交读数和波形，不补证；余量够但还不能交的，收尾工具补交付必需的记录；"
          "余量不够或超限的，先改设计，改完仍贴限值、点名复核的才补证。实测项（效率、纹波、温升，以及读数在限值以内但不在"
          "靠里一半的 THD 和功率因数）只交估算：估算越限或余量不够照样改设计，余量够就停，不补步长复核、器件手册最不利值、"
          "PLECS 或整段开关模型；给不出估算的写明缺什么，不挡出图。用户要求严格复核时，plan_evidence 的 "
          "tier=strict 仍可手动调用。")


class CloseOutError(ValueError):
    """The design log has nothing to close out, or the candidate is not the circuit it holds."""


def _number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def blind(row: dict) -> bool:
    """Whether the model a row was read on does not show its quantity (design_page.delivered's model test)."""
    from . import design_page
    staged = row.get("two_stage") is True
    if staged:
        return False
    note = str(row.get("note") or "")
    if design_page.SWITCHING_NOTE in note or design_page.EVIDENCE_NOTE.search(note):
        return True
    model, quantity = row.get("model"), row.get("quantity")
    return model != "switching" and (model not in ("average", "circuit") or quantity is None
                                     or quantity in design_page.SWITCHING_ONLY)


WINDOWS_MISSING = {"error", "outside", "unread"}   # two_stage["open"] tags that windows have to fill in


def _windows_disagreed(row: dict) -> bool:
    """Whether a two-stage row's switching windows all ran over its averaged worst instant and the only thing
    they left open is their half-step agreement.  From what the design log keeps of two_stage.run_windows
    (``windows_open``); a missing reading, window or coverage goes first, as windows.  A log written before
    that field is read from the note as before (re-review of #419, 12-06: a window that read no event
    besides one that disagreed was taken for a lone disagreement, and a note cut at design_flow.NOTE_MAX lost
    the disagreement and sent the same windows again)."""
    from .two_stage import LOOSE, LOOSE_TAG, OUTSIDE
    tags = row.get("windows_open")
    if isinstance(tags, list) and tags:
        return set(tags) == {LOOSE_TAG}       # (a note cut short no longer matters)
    note = str(row.get("note") or "")
    return LOOSE in note and OUTSIDE not in note and "未取得可判定的读数" not in note


def action(row: dict, review=()) -> tuple[str, str]:
    """(one of ACTIONS, why) for one reading, by the first rule of the module's list that holds."""
    from . import bench_items, design_margin, design_page, undecided
    status, cls = row.get("status"), row.get("class") or "unread"
    shown = f"{row.get('value_text') or '—'}，要求 {row.get('target') or '—'}"
    if row.get("stale") or row.get("pending_only"):
        return "rerun", "读数是改电路之前那一版的，用现在这版电路重跑这个工况"
    if bench_items.whole(row):
        return _bench_action(row, shown, review)
    if status == "pass":
        return "keep", f"合格：{shown}"
    if status == "fail" or row.get("reported"):
        return "redesign", f"不合格：{shown}"
    if design_page.delivered(row):
        return "deliver", f"余量够：{shown}" + (f"；{row['caveat']}" if row.get("caveat") else "")
    if cls == "wide" and row.get("two_stage") is True and (short := design_page.short_after_spread(row)):
        # within the limits at both steps, the windows disagreeing by more than the margin can spare (review
        # of #427, 一.3): the design margin is what is short, as for a thin reading
        if row.get("indicator") in review:
            return "review", f"点名复核：{shown}；{short}"
        return "redesign", f"余量扣掉步长差后不够：{shown}；{short}"
    if cls in ("thin", "over"):
        # before the efficiency points: an upper bound already short of its margin only drops when the
        # switching, recovery, core and auxiliary losses are added (review of #424)
        need = row.get("needed")
        gap = f"，余量要 {need}" if need not in (None, "") else ""
        if row.get("indicator") in review:
            return "review", f"点名复核：{shown}{gap}"
        upper = "（只含导通损耗的效率上限，补上其余损耗只会更低）" if design_margin.conduction_only(row) else ""
        return "redesign", ("余量不够" if cls == "thin" else "超出限值") + f"：{shown}{gap}{upper}"
    if row.get("margin_basis") == design_margin.AVERAGED_ONLY:
        return "windows", f"只认开关模型，只有平均模型的读数：{shown}"
    if row.get("lacks") and undecided.cause(row) != undecided.ABORTED:
        # the reading holds the start-up of its run: no estimate, and nothing to redesign on (12-23 rehearsal)
        return "gap", f"还没有可用的估算：{row['lacks']}"
    if design_margin.conduction_only(row):
        # an upper bound read off the batch run: efficiency_estimate at points decides it (efficiency_points)
        return "efficiency", f"批量读数只含导通损耗，是效率上限：{shown}"
    if cls in ("unread", "implausible"):
        if undecided.cause(row) == undecided.ABORTED:
            return "rerun", f"仿真没跑完（{design_page.why_open(row)}）：用现在的程序重跑这个工况，还跑不完就换跑法"
        return "gap", ("没读到数" if cls == "unread" else "读数不可信") + f"：{design_page.why_open(row) or '原因未写明'}"
    # a wide margin that delivered() did not hand in: what it refused
    cause = undecided.cause(row)
    tags = set(row.get("windows_open") or []) if isinstance(row.get("windows_open"), list) else set()
    if "late" in tags:
        # a hold-up's exit window opened with the switching model already out of the band: the plan moves the
        # window before it (exits_before), over time no window covered yet
        return "windows", f"开关模型在掉出窗开窗时已出范围，掉出时刻更早：掉出窗往前挪到还没跑过的时段（{shown}）"
    if tags & WINDOWS_MISSING:
        # a window that ran into an error or read nothing, or no window over the averaged worst instant: the
        # missing reading goes first, whatever else the windows left open
        return "windows", f"开关短窗缺读数或没覆盖平均模型最靠近限值的时刻：{shown}"
    if "between" in tags:
        # README 第五节 2f: a stretch between the windows too close to the band for the models' deviation runs on
        # the switching model as a whole stretch, which close_out does not list yet
        return "gap", (f"保持时间的短窗证据不足（{shown}），需用连续开关记录确认掉出时刻及窗间余量"
                       "（验收第五节 2f）")
    if blind(row) and _windows_disagreed(row):
        # the windows ran, read inside the limits and moved at half step: the same windows give the same
        # readings again (records reused), so no windows run is listed for it
        return "gap", (f"开关短窗已跑过，读数在限值以内但步长减半后不一致（{shown}）：同样的短窗再跑读数不变；"
                       "要定论用 plan_evidence 的 tier=strict 手动复核，或把余量做大")
    if blind(row):
        return "windows", f"{row.get('model') or '这个'}模型看不到这个量：{shown}"
    if ENDED_EARLY in str(row.get("note") or ""):
        return "rerun", f"记录没到工况结束（{design_page.why_open(row)}）：用现在的程序重跑这个工况"
    if cause == undecided.ABORTED:
        return "rerun", f"仿真没跑完（{design_page.why_open(row)}）：用现在的程序重跑这个工况，还跑不完就换跑法"
    if cause not in design_page.DELIVERABLE_CAUSES:
        return "gap", f"{undecided.LABEL[cause]}：{design_page.why_open(row) or '原因未写明'}；{undecided.ACTION[cause]}"
    if row.get("speedup") not in (None, 1):
        return "original_axis", f"时间轴压缩了 {row['speedup']:g} 倍，只作设计估算：{shown}"
    if not (row.get("figure") and Path(row["figure"]).is_file()):
        return "redraw", f"波形图不在了：{shown}"
    return "gap", design_page.why_open(row) or "原因未写明"


def _bench_action(row: dict, shown: str, review=()) -> tuple[str, str]:
    """A bench item (bench_items.py, owner 2026-12-06): its estimate outside the limit or short of its
    margin asks for a redesign as any reading does; otherwise it is handed in as an estimate (bench), and no
    precise evidence is listed for it (no windows of its own, no whole switching run) unless the caller
    names it in ``review``."""
    from . import design_page, undecided
    cls = row.get("class") or "unread"
    label = "实测项估算"
    if row.get("indicator") in review and row.get("status") != "fail":
        return "review", f"点名复核实测项：{shown}"
    if row.get("status") == "fail" or row.get("reported") or cls in ("thin", "over"):
        need = row.get("needed")
        gap = f"，余量要 {need}" if need not in (None, "") and cls != "over" and row.get("status") != "fail" else ""
        what = "不合格" if row.get("status") == "fail" else "余量不够" if cls == "thin" else "超出限值"
        return "redesign", f"{label}{what}：{shown}{gap}（仿真估算已越限或余量不够，先改设计）"
    why = (row.get("bench") or {}).get("why") or ""
    if cls == "wide" and not blind(row):
        return "bench", f"待实测，估算余量够：{shown}；{why}"
    if undecided.cause(row) == undecided.ABORTED:
        return "rerun", f"仿真没跑完（{design_page.why_open(row)}）：用现在的程序重跑这个工况，还跑不完就换跑法"
    from .design_margin import conduction_only
    if row.get("lacks"):
        leave = "" if row.get("margin_basis") == "unsteady" else "，也先别为这项改设计"
        return "bench", f"待实测，未估算：{row['lacks']}；不挡出图{leave}"
    if conduction_only(row):
        # the batch's own efficiency counts conduction losses only: an upper bound, no estimate yet; the
        # estimate is efficiency_estimate at points of the case (the efficiency action, where it exists)
        return ("efficiency" if "efficiency" in ACTIONS else "bench"), (
            f"待实测，未估算：批量读数只含导通损耗，是效率上限（{shown}）；估算用 efficiency_estimate 在工况各点算")
    missing = ("这个模型看不到这个量（要开关模型短窗）" if blind(row)
               else design_page.why_open(row) or ("读数不可信" if cls == "implausible" else "没读到数"))
    return "bench", f"待实测，未估算：缺 {missing}；不挡出图"


def _peak_row(row: dict, peak: dict) -> dict:
    """The close-out of a split peak's bench estimate (bench_items, kind ripple_peak): the row itself is
    judged on the one-period mean; the ripple-inclusive peak beside it asks for a redesign when the estimate
    is over the limit or short of its margin, and nothing runs for it otherwise."""
    m = peak.get("margin") or {}
    cls = m.get("class") or "unread"
    where = ("平均模型最紧时刻没有开关短窗，外推估算，不是上界" if peak.get("extrapolated")
             else f"读自{peak['read_in']}" if peak.get("read_in") else "")
    shown = (f"含开关纹波的瞬时峰值 {peak.get('value_text') or '—'}" + (f"（{where}）" if where else "")
             + f"，要求 {row.get('target') or '—'}")
    if cls in ("thin", "over"):
        what = "redesign"
        why = f"实测项估算{'超出限值' if cls == 'over' else '余量不够'}：{shown}（仿真估算已越限或余量不够，先改设计）"
    elif cls == "wide":
        what, why = "bench", f"待实测，估算余量够：{shown}"
    else:
        what, why = "bench", f"待实测，未估算：缺 {peak.get('why') or '开关模型短窗'}；不挡出图"
    return {"indicator": f"{row.get('indicator')}（纹波峰值）", "derived_from": row.get("indicator"),
            "case": row.get("case"), "under": row.get("under"), "action": what, "why": why,
            "reading": peak.get("value_text"), "target": row.get("target"), "class": cls, "status": "open",
            "bench": "ripple_peak"}


def _flip(table: dict) -> list[str]:
    """Set every averaged bridge leg of the controller back to the switching model, in place; the legs."""
    loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
    flipped = []
    for bid, cfg in (loop.get("outputs") or {}).items():
        if isinstance(cfg, dict) and cfg.get("model") == "average" and cfg.get("modulation", "pwm") == "pwm" \
                and cfg.get("complement"):
            cfg["model"] = "switching"
            flipped.append(bid)
    return flipped


def own_switching_settings(output_dir: Path, design: dict | None) -> tuple[dict, str | None]:
    """The numerical settings (SWITCHING_SETTINGS) of the newest simulate_candidate run of this design whose
    legs were on the switching model and that ngspice ran to its end, and the run's folder; ({}, None) when
    it has none.  An export to another simulator keeps a run folder too, without ngspice's settings (12-05
    supercap: the newest such folder was a PLECS export with no node_capacitance, and every switching
    window of the variant built on it stopped at the body diodes)."""
    from . import design_flow
    found = []
    for snap in Path(output_dir).glob("run-*/circuit-input.json"):
        try:
            table = json.loads(snap.read_text(encoding="utf-8"))
            ran = json.loads((snap.parent / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        engine = ran.get("engine") if isinstance(ran.get("engine"), dict) else {}
        if ran.get("engine_status") != "done" or engine.get("name") != "ngspice":
            continue
        table = table.get("table", table) if isinstance(table, dict) else {}
        outputs = ((table.get("closed_loop") or {}).get("outputs") or {}).values()
        legs = [o for o in outputs if isinstance(o, dict) and o.get("complement")]
        if not legs or any(o.get("model") == "average" for o in legs):
            continue
        if design is not None and design_flow.fingerprint(table) != design:
            continue
        found.append((snap.stat().st_mtime, snap.parent, table))
    if not found:
        return {}, None
    _, folder, table = max(found, key=lambda x: x[0])
    tr = (table.get("simulation") or {}).get("transient") or {}
    return {k: tr[k] for k in SWITCHING_SETTINGS if k in tr}, str(folder)


def _switching_legs(table: dict) -> list[str]:
    """The controller's PWM bridge legs already on the switching model."""
    loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
    return [bid for bid, cfg in (loop.get("outputs") or {}).items()
            if isinstance(cfg, dict) and cfg.get("model", "switching") != "average"
            and cfg.get("modulation", "pwm") == "pwm" and cfg.get("complement")]


def switching_variant(table: dict, stop: float, *, settings: dict | None = None) -> tuple[dict | None, list[str]]:
    """The same circuit with its averaged legs on the switching model, set up to run a case of ``stop``
    seconds: (table, notes), or (None, why) when it has no PWM bridge leg or no switching frequency.  A
    circuit whose legs are on the switching model already is its own variant (a long case of it ran in two
    stages and a row missed every window: review of #419): it is set up the same way.

    Only what the switching model needs changes: the step at most 1/STEP_PER_PERIOD of the period, the
    numerical settings of the design's own switching run (``settings``), and, when the record step is
    too coarse for a PWM record, a fine record over the last two_stage.EDGE_S of the case (its end
    window).  The two stages set their own steps: the averaged whole drops the fine record
    (two_stage.averaged_table) and every window runs at its own step (model_compare)."""
    import copy
    from . import evidence, long_run, spice, two_stage
    out = copy.deepcopy(table)
    flipped = _flip(out)
    already = [] if flipped else _switching_legs(out)
    if not flipped and not already:
        return None, ["控制器没有 PWM 桥臂（平均模型或开关模型的都没有），没有开关变体可跑"]
    fs = evidence._switching_hz(out)
    if not fs:
        return None, ["电路里查不到开关频率，开关变体的步长定不下来"]
    period = 1 / fs
    sim = out.setdefault("simulation", {})
    tr = sim.setdefault("transient", {})
    for key in ("fine_start", "fine_step", "fine_max_step"):
        tr.pop(key, None)
    tr["stop"] = f"{stop:.12g}"           # the case's own (spec_run.apply_case sets the same)
    waited = tr.pop("timeout_s", None)
    # read field by field: the whole-case checks of spice.transient_values need the step count set below
    step = spice.number(tr["step"], "transient.step")
    values = {"step": step, "max_step": spice.number(tr.get("max_step") or step, "transient.max_step")}
    notes = [f"桥臂 {'、'.join(flipped)} 换成开关模型，其余不变" if flipped
             else f"桥臂 {'、'.join(already)} 已是开关模型，电路不变"]
    if waited is not None:
        # sized for the averaged run it was set on; two stages run their averaged whole at their own step,
        # many times longer (12-05 supercap: 2400 s stopped every variant of case1 and case2 short of its end)
        notes.append(f"平均模型工况的 timeout_s {waited} 是按它自己的步长定的，开关变体不沿用；按这个工况自己的估时另设")
    if settings:
        tr.update(settings)
        notes.append("数值设置取自这版设计自己的开关模型仿真：" + "、".join(f"{k} {v}" for k, v in settings.items()))
    else:
        notes.append("这版设计没有开关模型仿真可参照数值设置，沿用平均模型工况的设置")
    h = period / STEP_PER_PERIOD
    if values["max_step"] > h * (1 + 1e-9):
        tr["max_step"] = f"{h:.6g}"
    h = min(h, values["max_step"])
    # the whole case at that step: the netlist states its step count (two stages run it in their own pieces)
    need = math.ceil(stop / h * 1.05)
    ceiling = long_run.CEILINGS["max_steps"]
    if need > ceiling:
        # longer than one piece may ever run at 1/100 of the period: the netlist is built at the step that
        # fits, only to estimate the case and lay out its windows; the windows step at 1/100 of the period
        # (two_stage.window_step) and plan() refuses the case unless it runs in two stages
        wide = stop * 1.05 / ceiling
        tr["max_step"] = f"{wide:.6g}"
        need = ceiling
        notes.append(f"整段按开关周期的 1/{STEP_PER_PERIOD} 步长要约 {math.ceil(stop / h * 1.05):,} 步，超过上限 "
                     f"{ceiling:,}：开关网表的最大步长放到 {wide:.3g} s 只为建网表和估时，只能两段跑，短窗仍按 1/{STEP_PER_PERIOD} 周期")
    if need > spice.number(tr.get("max_steps") or 0, "max_steps"):
        tr["max_steps"] = need
    step = values["step"]
    record = period / RECORD_PER_PERIOD
    if step > record * (1 + 1e-9):
        # a fine record over the end window: it only lets the switching netlist pass its record check
        n = math.floor((stop - two_stage.EDGE_S) / step + 1e-9)
        start = n * step
        if not 0 < start < stop:
            return None, [f"工况只有 {stop:g} s，记录间隔 {step:g} s，放不下开关模型的细记录段"]
        count = math.ceil((stop - start) / record - 1e-9)
        fine = (stop - start) / count
        tr.update(fine_start=f"{start:.12g}", fine_step=f"{fine:.12g}", fine_max_step=f"{min(fine, h):.12g}")
        notes.append(f"细记录段 {start:.12g}～{stop:.12g} s（只为开关网表的记录检查；两段跑各段自定步长）")
    return out, notes


def _measured(table: dict, bench):
    """The layout and bench as run_design_cases runs them (spec_run.bench_of, spec_run.measured_load)."""
    from . import spec_run
    from .layout import Layout
    lay = Layout.from_dict(table)
    return spec_run.measured_load(lay, spec_run.bench_of(lay, bench))


def sources(events: list[dict]) -> tuple[dict, dict]:
    """({(indicator, case, bench setting): the report file of the batch its reading came from} for the
    circuit as it stands, the same for the designs before it): where design_page.current_readings and
    earlier_readings took each row, the newest batch winning."""
    from . import design_page
    runs, marks, now = design_page._readings(events)
    current, older = {}, {}
    for e, version in zip(runs, marks):
        if not e.get("report_file"):
            continue
        under = design_page.tidy_conditions(e.get("conditions"))
        for r in e.get("rows") or []:
            (current if version == now else older)[r["indicator"], r["case"], under] = e["report_file"]
    return current, older


def on_bench_of(table: dict, source: dict) -> dict:
    """The circuit ``table`` (the design as it stands, its numerical settings) with its bench set as in
    ``source``: what design_flow.fingerprint leaves out as operating conditions (the sources, the bank,
    the load, the input switch, the bench's own fixtures and their timetables) takes the source's settings.
    A reading is run again on the bench it was taken on (12-05 supercap case1: the 2.2 F rows were read
    with the bank plugged in at 500 ms, the last batch kept it connected, and the windows run on the last
    batch's bench never saw the plug-in edge)."""
    import copy
    from . import design_flow
    out = copy.deepcopy(table)
    comps = out.setdefault("simulation", {}).setdefault("components", {})
    theirs = (source.get("simulation") or {}).get("components") or {}
    ids = {e["id"] for e in out.get("elements", []) if isinstance(e, dict) and "id" in e}
    for eid in design_flow.bench_parts(source) & design_flow.bench_parts(out):
        if eid in ids and isinstance(theirs.get(eid), dict):
            comps[eid] = copy.deepcopy(theirs[eid])
    return out


def _bench(ws, report_file: str | None, candidate) -> tuple[dict, object, str | None]:
    """(table, bench argument, why it is the candidate's) of the batch behind ``report_file``: the
    candidate's design on that batch's bench and the bench argument that batch was run with."""
    from . import checkpoint_reading
    if report_file:
        try:
            given = json.loads(Path(report_file).with_name(checkpoint_reading.INPUT_FILE).read_text(encoding="utf-8"))
            return on_bench_of(candidate.table, given["table"]), given.get("bench"), None
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return candidate.table, None, "查不到读数那一批的台架（缺少 checkpoint-input.json），按候选自己的台架跑"


def exits_before(events: list[dict], inds: dict) -> dict:
    """{(indicator, case, bench setting): (where the late exit window began, when the observation began)} for
    hold-up rows whose switching model had left the band before their exit window opened (two_stage
    exit_before_s), over the batches of the circuit as it stands; the newest batch wins."""
    from . import design_page
    from .two_stage import LATE_HINT
    runs, marks, now = design_page._readings(events)
    out = {}
    for e, version in zip(runs, marks):
        if version != now or not e.get("report_file"):
            continue
        try:
            report = json.loads(Path(e["report_file"]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        under = design_page.tidy_conditions(e.get("conditions"))
        for r in report.get("results", []):
            key = (r.get("indicator"), r.get("case"), under)
            out.pop(key, None)
            ind = inds.get(key[0]) or {}
            staged = r.get("two_stage") if isinstance(r.get("two_stage"), dict) else {}
            first = staged.get("exit_before_s")
            if not _number(first):
                if ind.get("quantity") != "holdup_time":
                    continue
                unread, late = set(), set()
                for w in staged.get("windows") or []:
                    if not isinstance(w, dict) or not isinstance(w.get("window_s"), (list, tuple)) or not w["window_s"]:
                        continue
                    start = w["window_s"][0]
                    for suffix in ("", "_half_step"):
                        if _number(start) and w.get("status" + suffix) == "open":
                            unread.add(start)
                            if LATE_HINT in (w.get("note" + suffix) or "") or w.get("late"):
                                late.add(start)
                if late:
                    first = min(late)
                elif unread and LATE_HINT in (r.get("note") or ""):
                    if len(unread) > 1:
                        out[key] = (None, None)
                        continue
                    first = unread.pop()
            if _number(first):
                cuts = [x for x in (r.get("coverage") or {}).get("events") or [] if _number(x) and x <= first]
                begun = max(cuts) + (ind.get("recovery") or 0.0) if cuts else 0.0
                out[key] = (first, begun)
    return out


def witnesses(events: list[dict]) -> dict:
    """{(indicator, case, bench setting): the instant its reading came closest to its limit} over the batches
    of the circuit as it stands (the reports' witness_s); the newest batch wins."""
    from . import design_page
    runs, marks, now = design_page._readings(events)
    out = {}
    for e, version in zip(runs, marks):
        if version != now or not e.get("report_file"):
            continue
        try:
            report = json.loads(Path(e["report_file"]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        under = design_page.tidy_conditions(e.get("conditions"))
        for r in report.get("results", []):
            key = (r.get("indicator"), r.get("case"), under)
            out.pop(key, None)
            staged = r.get("two_stage") if isinstance(r.get("two_stage"), dict) else {}
            witness = staged.get("witness_outside_s", r.get("witness_s"))
            if _number(witness):
                out[key] = witness
    return out


def _wait(variant: dict, longest_min: float) -> str:
    """Set the variant's transient.timeout_s for its longest single run (the averaged stage of two, or the
    whole case): twice the estimate, at least the default run budget, at most the ceiling.  Without it the
    default hour refused the 12-05 case8 averaged stage (2.4 h estimated) before it started."""
    from . import run_budget
    b = run_budget.budgets()
    minutes = min(b["run_max_minutes"], max(b["run_minutes"], 2 * longest_min))
    variant["simulation"]["transient"]["timeout_s"] = int(round(minutes * 60))
    note = (f"单次最长一段预计 {longest_min:.0f} 分钟，timeout_s 设为 {int(round(minutes * 60))} 秒"
            f"（预计的两倍，至少 {b['run_minutes']:g}、至多 {b['run_max_minutes']:g} 分钟；停下后已存的分段接着跑）")
    if longest_min > b["run_max_minutes"]:
        note += f"；预计已超过上限 {b['run_max_minutes']:g} 分钟，要先放宽 CIRCUIT_DRAWER_RUN_MAX_MINUTES"
    return note


def averaged_step(table: dict) -> float | None:
    """The largest step of the design's own averaged runs: its table's, the legs on the averaged model (the
    step its averaged batch took and passed the half-step recheck at).  None when it has none to give or it is
    no wider than two_stage.AVERAGE_MAX_STEP: the averaged stage never steps finer than it does by default."""
    from . import spice, two_stage
    tr = (table.get("simulation") or {}).get("transient") or {}
    try:
        h = spice.transient_parameters(tr)["max_step"]
    except (spice.SpiceError, KeyError, TypeError, ValueError):
        return None
    return h if h > two_stage.AVERAGE_MAX_STEP * (1 + 1e-9) else None


def _case_plan(variant: dict, case, bench, spec: dict, inds: dict, profile, base_dir, extra=(),
               averaged=None) -> dict:
    """What run_design_cases would do with a case on the switching variant: two stages and their estimate,
    one piece, or why it cannot (a netlist that does not build, a case two stages refuse).  ``averaged``: the
    averaged stage's largest step (run_design_cases averaged_max_step)."""
    from . import cycle_record, long_run, run_budget, spec_run
    from .spice import brief
    try:
        lay, used = _measured(variant, bench)
        with long_run.streamed_output(bool(cycle_record.rules_for(case, inds, spec))):
            lay, ctx = spec_run.apply_case(lay, used, case.values, spec, check_rows=False)
            # as run_design_cases runs it: record step, parts, two stages (spec_run.prepare_case)
            deck, staged, marks, _ = spec_run.prepare_case(lay, ctx, case, inds, profile, base_dir, extra=extra,
                                                           averaged_step=averaged)
    except spec_run.SpecRunError as exc:
        return {"runs": False, "why": brief(exc, 300)}
    except (ValueError, OSError) as exc:
        return {"runs": False, "why": f"开关变体建不起来：{brief(exc, 300)}"}
    if marks is not None:
        return {"runs": True, "two_stage": True, "windows": staged["windows"],
                "estimate_min": _minutes_of(deck, staged),
                "longest_min": staged.get("averaged_estimate_min")}
    if staged and not staged.get("used") and str(staged.get("why", "")).endswith(WHOLE_ANYWAY):
        # two stages would not save half of the whole switching run: run_design_cases runs it whole, and
        # that is the evidence (12-05 supercap, once the averaged stage had been timed at 5 us)
        return {"runs": True, "two_stage": False, "why": staged["why"], "estimate_min": _minutes_of(deck),
                "longest_min": run_budget.estimate(deck)["minutes"]}
    if staged and not staged.get("used"):
        return {"runs": False, "why": staged["why"]}
    return {"runs": True, "two_stage": False, "estimate_min": _minutes_of(deck),
            "longest_min": run_budget.estimate(deck)["minutes"]}


def _minutes_of(deck, staged: dict | None = None) -> float:
    """What the case takes in all: the run, its half-step rerun and the windows (run_cost.wait).  close_out runs
    nothing, so a circuit without a run or a trial in this workspace is told at the plan pace."""
    from . import run_cost
    return run_cost.wait(staged["deck"] if staged else deck, staged=staged, switching=deck)["estimate_min"]


def plan(ws, candidate_id: str, *, review=()) -> dict:
    """The close-out of the candidate's results under the spec of its last batch; reads only.

    rows: one per reading of the circuit as it stands (and per reading of it before its last change),
    with its action and why.  runs: per case and bench setting (under), what to run and on which table:
    the circuit as it stands on the bench its readings were taken on (on_bench_of; ``table`` and ``bench``
    are given when that is not the candidate's own), the switching variant of it for windows, with the
    estimate; whole_switching ones say why they are not run."""
    from . import (bench_items, checkpoint_reading, design_flow, design_margin, design_page, design_spec, efficiency_points,
                   spec_run)
    review = set(review or ())
    candidate = ws._get(candidate_id)
    data = ws.design_log.load()
    batches = [e for e in data["events"] if e.get("kind") == "run" and e.get("report_file")]
    if not batches:
        raise CloseOutError("还没有批量工况的结果：先 run_design_cases")
    if (ws.design_log.evidence(candidate) or {}).get("status") == "stale":
        raise CloseOutError("这个候选不是设计日志里现在这版电路，旧读数待复核（元件值、控制参数或接线不同）；"
                            "用最近一次仿真的那个候选，或先用它跑 run_design_cases")
    last = batches[-1]
    folder = Path(last["report_file"]).parent
    try:
        given = json.loads((folder / checkpoint_reading.INPUT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CloseOutError(f"最近一批工况 {folder.name} 缺少 {checkpoint_reading.INPUT_FILE}，"
                            "查不到它的指标表和台架") from None
    spec, bench = given["spec"], given.get("bench")
    # as the results page reads them: a log of an older version graded a ripple with its start-up in it
    events = design_margin.upgrade_events(design_page.report_events(data["events"], last))
    covered = design_page.coverage(events)
    unrun = list(covered["unrun"]) if covered else []
    rows, origin, changed = [], {}, set()
    current, older = sources(events)
    for r, made in [*((r, current) for r in design_page.current_readings(events)),
                    *((r, older) for r in design_page.earlier_readings(events))]:
        what, why = action(r, review)
        rows.append({"indicator": r.get("indicator"), "case": r.get("case"), "under": r.get("under"),
                     "action": what, "why": why, "reading": r.get("value_text"), "target": r.get("target"),
                     "class": r.get("class"), "status": r.get("status"),
                     **({"figure": r["figure"]} if r.get("figure") else {}),
                     **({"bench": r["bench"]["kind"]} if bench_items.whole(r) else {}),
                     **({"blind": True} if what == "bench" and bench_items.whole(r) and blind(r) else {})})
        origin[id(rows[-1])] = made.get((r.get("indicator"), r.get("case"), r.get("under")))
        if r.get("stale") or r.get("pending_only"):
            rows[-1].update({"stale": True, "status": "open", "status_text": "待复核", "class": "unread"})
            changed.add(id(rows[-1]))
        elif (peak := bench_items.of_row(r)) and peak["kind"] == "ripple_peak":
            rows.append(_peak_row(r, peak))
    # a windows run that did not finish leaves rows that say so on the switching variant's bench: the same
    # variant runs again (its saved parts resume), not the averaged case
    legs = _flip(json.loads(json.dumps(candidate.table)))
    tables: dict[str, dict | None] = {}
    for r in rows:
        if r["action"] != "rerun" or not origin.get(id(r)) or not legs:
            continue
        src = origin[id(r)]
        if src not in tables:
            try:
                tables[src] = json.loads(Path(src).with_name(checkpoint_reading.INPUT_FILE).read_text(encoding="utf-8"))["table"]
            except (OSError, ValueError, KeyError):
                tables[src] = None
        outs = ((tables[src] or {}).get("closed_loop") or {}).get("outputs") or {}
        if all(isinstance(outs.get(b), dict) and outs[b].get("model", "switching") != "average" for b in legs):
            # a reading of the variant of the circuit before its last change: the variant of this one runs
            # (12-06 fixed project, Ron changed by a parts choice: the old text said the run had not finished)
            r["action"], r["why"] = "windows", (
                f"读数是改电路之前那一版的开关变体两段跑的：按现在这版电路的开关变体再跑（{r['why']}）" if id(r) in changed
                else f"开关变体那次没跑完，同一开关变体再跑，已存的分段接着跑（{r['why']}）")
    seen = witnesses(events)
    cases = {c.id: c for c in design_spec.cases(spec)}
    inds = {i["id"]: i for i in spec["indicators"]}
    early = exits_before(events, inds)
    own = design_page.tidy_conditions(design_flow.conditions(candidate.table))
    switch = (candidate.table.get("bench") or {}).get("input_switch") \
        if isinstance(candidate.table.get("bench"), dict) else None

    def setting(under):
        """The bench setting of a row: the input switch left out (each case sets its timetable; a log
        written before the bench named it still spells it in, until its next run: design_flow.DesignLog.run)."""
        if under in (None, "—"):
            return own
        return design_page.tidy_conditions(design_flow.without_part(under, switch)) if isinstance(switch, str) else under

    settings, settings_from = own_switching_settings(ws._path(ws.output_dir), data.get("design"))
    # efficiency read off the batch run: its points, from the record of the batch it came from
    points = []
    for r in rows:
        if r["action"] != "efficiency":
            continue
        ind, src = inds.get(r["indicator"]), origin.get(id(r))
        try:
            if ind is None or not src:
                raise efficiency_points.PointError("查不到这项读数的指标或它那一批的报告")
            got = efficiency_points.plan_row(r, ind, src, ws._path(ws.output_dir), candidate.profile,
                                             candidate.base_dir, settings, candidate.table.get("parts"))
            target = efficiency_points.commanded_delivery(candidate.table, got["table"], cases.get(r["case"]), src)
            other = efficiency_points.other_stage(got["table"], target, candidate.base_dir,
                                                  require_digest=target is not candidate.table)
        except (efficiency_points.PointError, ValueError, OSError) as exc:
            r["action"], r["why"] = "gap", f"{r['why']}；效率点定不下来：{str(exc).splitlines()[0][:300]}"
            continue
        if other is not None:
            # points on a case whose power stage or controller is not the delivery's always read "version
            # mismatch" in plan_evidence: no estimate is staged for them (review of #500)
            r["action"], r["why"] = "gap", (
                f"{r['why']}；这一批 {r['case']} 的电路与这版交付电路的功率级或控制器版本不同（{other}），"
                "在它上面估算的效率点核对时必然版本不符：先用 run_design_cases 在这版电路上重跑这个工况，再 close_out")
            continue
        if target is not candidate.table:
            got["evidence_table"] = target
            got["notes"].append("按交付电路的 bench.commands 下发本工况的给定值后核对完整功率级和控制器版本")
        r["why"] += (f"；补 {len(got['points'])} 个点（{'、'.join(p['label'] for p in got['points'])}），"
                     "从批量那次的平均模型状态接着按开关模型各跑一个短窗、再步长减半跑一次，按器件手册算损耗"
                     + ("；" + got["missing"][0] if got["missing"] else ""))
        points.append({"case": r["case"], "action": "efficiency", "indicators": [r["indicator"]], "under": r["under"],
                       **got, **({"settings_from": settings_from} if settings_from else {})})
    # one run per case and bench setting, on the bench its readings were taken on (the newest batch of that
    # setting); a case not run yet runs on the candidate's own bench
    place = {e.get("report_file"): n for n, e in enumerate(events) if e.get("report_file")}
    wanted: dict[tuple, dict[str, list]] = {}
    at: dict[tuple, set] = {}
    batch_of: dict[tuple, str | None] = {}
    for r in rows:
        if r["action"] in ("windows", "original_axis", "redraw", "rerun", "review"):
            under = setting(r["under"])
            for c in str(r["case"] or "").split(","):
                key = (c, under)
                wanted.setdefault(key, {}).setdefault(r["action"], []).append(r["indicator"])
                if origin.get(id(r)) and place.get(origin[id(r)], -1) >= place.get(batch_of.get(key), -1):
                    batch_of[key] = origin[id(r)]
                if r["action"] == "windows" and (moved := early.get((r["indicator"], c, r["under"]))):
                    # a hold-up whose switching model had left the band as its exit window opened: the next
                    # window ends where that one began, over time no window covered (never the same window)
                    from .two_stage import POST_S, PRE_S
                    first, begun = moved
                    if first is None or first <= begun + 1e-9:
                        # nothing left between the cut's recovery allowance and that window
                        r["action"] = "gap"
                        r["why"] = ("旧报告有多个未读短窗，行备注没有标明哪个窗开晚，需要补充对应窗的记录"
                                    if first is None else f"开关模型在 {first:.6g} s 开窗时已出范围，"
                                    f"往前已到断电后的恢复时限或记录起点 {begun:.6g} s，需要连续开关记录确定掉出时刻")
                        wanted[key]["windows"].remove(r["indicator"])
                        if not wanted[key]["windows"]:
                            del wanted[key]["windows"]
                            if not wanted[key]:
                                del wanted[key]
                        continue
                    at.setdefault(key, set()).add(round(max(0., first - POST_S), 9))
                    if "往前挪" not in r["why"]:
                        r["why"] += f"；上次的掉出窗在 {first:.6g} s 开窗时开关模型已出范围：掉出窗往前挪到还没跑过的时段"
                elif r["action"] == "windows" and (t := seen.get((r["indicator"], c, r["under"]))) is not None:
                    # where the averaged run came closest to the limit: a window there too
                    if (inds.get(r["indicator"]) or {}).get("quantity") == "holdup_time":
                        # a hold-up's exit: the window mostly before it, [t - 10 ms, t + 2 ms].  The switching
                        # model leaves earlier when it does (switching losses, the ripple on a bank voltage at
                        # its undervoltage stop); an exit before the window is no reading (two_stage)
                        from .two_stage import POST_S, PRE_S
                        t -= POST_S - PRE_S
                    at.setdefault(key, set()).add(round(t, 9))
    # a bench item the model in use cannot show (an averaged row of a ripple) gets its estimate from the
    # switching windows that already run for a required row of the same case and bench setting: nothing runs
    # for a bench item alone
    for r in rows:
        if r["action"] != "bench" or not r.get("blind"):
            continue
        under = setting(r["under"])
        for c in str(r["case"] or "").split(","):
            if "windows" in wanted.get((c, under), {}):
                wanted[(c, under)]["windows"].append(r["indicator"])
                r["bench_piggyback"] = r["why"]
                r["action"], r["why"] = "windows", f"同一工况的开关短窗顺带读出估算（{r['why']}）"
    for c in unrun:
        wanted.setdefault((c, own), {}).setdefault("rerun", []).extend(cases[c].indicators if c in cases else [])
    runs = []
    for (c, under), want in wanted.items():
        case = cases.get(c)
        if case is None:
            continue
        if under == own and not batch_of.get((c, under)):
            table, used_bench, why_own = candidate.table, bench, None
        else:
            table, used_bench, why_own = _bench(ws, batch_of.get((c, under)), candidate)
            if why_own:
                used_bench = bench
            elif table == candidate.table:
                table = candidate.table
        on = {"under": under, **({"bench": used_bench} if used_bench else {}),
              **({"bench_note": why_own} if why_own else {}),
              **({"table": table} if table is not candidate.table else {})}
        merged = []
        if "windows" in want:
            lay, used = _measured(table, used_bench)
            stop = spec_run.apply_case(lay, used, case.values, spec, check_rows=False)[1]["stop"]
            variant, notes = switching_variant(table, stop, settings=settings)
            extra = sorted(at.get((c, under), ()))
            # the averaged whole of two stages steps as this design's averaged runs did (12-05 supercap case8:
            # 200 us there, 5 us by default: 4.5 h instead of minutes before the first window)
            own_step = averaged_step(table)
            got = (_case_plan(variant, case, used_bench, spec, inds, candidate.profile, candidate.base_dir, extra,
                              own_step)
                   if variant is not None else {"runs": False, "why": notes[0]})
            if got["runs"] and not got.get("two_stage") and any("只能两段跑" in n for n in notes):
                # too long to run whole at 1/100 of the period, and two stages do not take it either
                got = {"runs": False, "why": next(n for n in notes if "只能两段跑" in n).split("：")[0]
                       + "，整段开关模型跑不了；两段跑也不接：" + (got.get("why") or "这个工况不分两段")}
            item = {"case": c, "indicators": sorted(set(want["windows"]))}
            if got["runs"]:
                if got.get("longest_min"):
                    notes = [*notes, _wait(variant, got["longest_min"])]
                if got.get("two_stage") and own_step is not None:
                    notes = [*notes, f"两段跑的平均全程按这版设计平均模型自己的最大步长 {own_step:g} s 跑"]
                # the rows of the same case and bench setting that only need the case run again go in this
                # run: an averaged run of the case after it would replace the switching rows it made with
                # averaged ones again (the results page takes the newest reading; review of #419)
                merged = [a for a in ("rerun", "redraw") if a in want]
                if merged:
                    item["indicators"] = sorted({*item["indicators"], *(i for a in merged for i in want[a])})
                    notes = [*notes, "同一工况、同一台架上要" + "、".join(LABEL[a] for a in merged)
                             + "的读数一并在这次开关变体里跑（再单独跑平均模型会把开关短窗的读数换回平均模型的）"]
                    for r in rows:
                        if r["action"] in merged and c in str(r["case"] or "").split(",") \
                                and setting(r["under"]) == under:
                            r["action"], r["why"] = "windows", f"和开关短窗同一次跑（{r['why']}）"
                runs.append({**item, "action": "windows", **on, "table": variant, "notes": notes,
                             **({"windows_at": extra} if extra else {}),
                             **({"averaged_max_step": own_step} if got.get("two_stage") and own_step is not None
                                else {}),
                             **({"settings_from": settings_from} if settings_from else {}),
                             **{k: got[k] for k in ("two_stage", "windows", "estimate_min") if k in got},
                             **({"whole": got["why"]} if got.get("why") else {})})
            else:
                runs.append({**item, "action": "whole_switching", "under": under, "why": got["why"]})
                for r in rows:
                    if r["action"] == "windows" and c in str(r["case"] or "").split(",") and setting(r["under"]) == under:
                        if r.get("bench_piggyback"):
                            # a bench item never asks for a whole switching run
                            r["action"], r["why"] = "bench", r.pop("bench_piggyback")
                        else:
                            r["action"], r["why"] = "whole_switching", got["why"]
        rest = [a for a in ("rerun", "original_axis", "redraw", "review") if a in want and a not in merged]
        # one run per kind of work that one call does: running the case again redraws its figures too, but the
        # original time axis and a named review each need their own call (12-06 review: a review on the
        # same case as a redraw went into the redraw's rerun and its plan_evidence step was lost)
        for kinds in ([a for a in rest if a in ("rerun", "redraw")], *([a] for a in rest if a in ("original_axis", "review"))):
            if kinds:
                runs.append({"case": c, "action": kinds[0], "indicators": sorted({i for a in kinds for i in want[a]}),
                             **on, **({"why": "工况没跑过"} if c in unrun and "rerun" in kinds else {})})
    for r in rows:
        r.pop("bench_piggyback", None)
    return {"rows": rows, "runs": runs + points, "unrun_cases": unrun,
            "counts": {a: n for a in ACTIONS if (n := sum(r["action"] == a for r in rows))},
            "spec_sha256": last.get("spec_sha256"), "batch": folder.name, "prompt": PROMPT}
