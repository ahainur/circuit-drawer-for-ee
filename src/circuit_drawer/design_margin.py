"""Design margin: how far a reading sits inside its limit, and which knob moves it.

Owner's decision of 2026-11-30: design first, evidence last.  A reading that only
just meets its limit is not a finished design: the model must change a parameter and run again until
the reading keeps a margin, and only then is evidence worth collecting.  The sixth trial run spent
four of its five switching runs re-proving one reading and never changed a component value.

Nothing here changes a verdict.  ``status`` (pass / fail / open) stays what the frozen grader said;
``margin`` is a second column next to it:

    wide    inside the limit by at least the needed margin: the reading and its waveform are enough
    thin    inside the limit, closer than the needed margin: change the design, do not prove it
    over    outside the limit: change the design
    unread  no number yet (a missing probe, a record too short): fix the measurement first

The needed margin:

1. the indicator's own ``margin`` (in the unit of the reading) when the spec gives one;
2. a band (target +- tolerance, or min and max together): BAND_SHARE of the half band;
3. a ceiling that another indicator of the same case holds from below (a storage voltage that must be
   charged to ``level`` and stay under ``max``): BAND_SHARE of half the gap between the two, on that side;
4. a ratio that cannot pass 1 (efficiency, power factor): BAND_SHARE of what is left up to 1
   (0.90 -> 0.925), since 5 % of the limit would ask for more than the loss budget allows;
5. any other one-sided limit: ONE_SIDED_SHARE of the limit (1.20 A -> 1.14 A).
"""
from __future__ import annotations

import copy
import math

ONE_SIDED_SHARE = 0.05   # owner 2026-11-30: "每项读数要离限值至少留 5% 左右"
BAND_SHARE = 0.25        # of the half band: 12 +- 0.3 V is designed to 12 +- 0.225 V (a 5 % share of 11.7 V
                         # would be wider than the band itself)
RATIOS_TO_ONE = ("efficiency", "power_factor")
# What an efficiency read off the batch run lacks (README 第四节 4c): the row stays undecided and names the tool
# that completes it.  The page and the undecided-cause sorter read this note.  Every batch efficiency note,
# old reports included, starts with CONDUCTION_ONLY_MARK: a project opened again finds its old rows by it.
CONDUCTION_ONLY_MARK = "只含仿真模型里的导通损耗"
CONDUCTION_ONLY_NOTE = (CONDUCTION_ONLY_MARK + "，缺开关损耗、反向恢复、磁芯损耗和辅助用电（第四节 4c），"
                        "这个读数是实际效率的上限，不判合格：用 choose_parts 选器件后调 efficiency_estimate，"
                        "按器件手册补齐损耗，再用 plan_evidence 判")
CLASS_TEXT = {"wide": "余量够", "thin": "余量不够", "over": "超限", "unread": "没读到数", "implausible": "读数不可信"}

# What an engineer would turn first, by quantity and by the side the reading leans to.  Parameter names
# in brackets are those of add_control_loop / size_components / set_simulation.
KNOBS = {
    ("output_voltage", "lower"): [
        "稳态偏低：把母线给定往带中间挪（add_control_loop 的 vbus／vref）",
        "事件瞬间跌落：加大母线电容，或提高电压环穿越频率（fc_v），或把储能接管的给定抬近母线"],
    ("output_voltage", "upper"): [
        "稳态偏高：把母线给定往带中间挪（vbus／vref）",
        "事件瞬间过冲（负载突卸、输入恢复）：加大母线电容，或降低电压环增益、给给定加斜坡"],
    ("output_current", "lower"): ["核对电流给定和采样比例；提高电流环低频增益"],
    ("output_current", "upper"): ["核对电流给定和采样比例；降低电流限幅"],
    ("output_ripple", "upper"): ["加大输出电容或换 ESR 更小的电容", "提高开关频率或加大电感，减小电感电流纹波"],
    ("storage_current", "upper"): [
        "把充电电流给定降到限值减余量以下（add_control_loop 的 charge_current，例：限值 1.20 A 给 1.00 A）",
        "峰值出在启动或接入瞬间：那是冲击不是稳态电流，看 design_review 的“合闸冲击与预充”一项"],
    ("storage_voltage", "upper"): ["把储能限压给定下调（vstorage_max），留出纹波和过冲"],
    ("storage_voltage", "lower"): ["提高欠压停放电压（vstorage_min），或加大储能容量、减小放电深度"],
    ("input_current", "upper"): [
        "加大限流余量（input_current_margin），让限流给定再低一些；不要把上限改大",
        "超出只在负载阶跃后几毫秒：提高电流环穿越频率（fc_i），或加大母线电容"],
    ("efficiency", "lower"): [
        "换导通电阻和开关损耗更小的管子（choose_parts）", "降低开关频率，或加大电感减小纹波电流",
        "减小采样电阻、电感直流电阻；四开关让较低电压一侧桥臂常通"],
    ("recovery_time", "upper"): ["提高电压环穿越频率（fc_v）", "加大母线电容减小跌落深度，使母线不出带"],
    ("holdup_time", "lower"): ["提高充满电压给定或降低欠压点，增加可用储能", "提高放电效率；加大储能容量"],
    ("charge_time", "upper"): ["提高充电电流给定（charge_current），但仍要守住充电电流上限的余量"],
    ("power_factor", "lower"): ["提高电流环穿越频率（fc_i）", "减小输入侧滤波电容；核对电流给定与电压的相位"],
    ("thd_input_current", "upper"): ["提高电流环穿越频率（fc_i）；加大升压电感", "过零附近畸变：核对死区和电流采样滤波"],
    ("thd_output_voltage", "upper"): ["加大输出滤波电感或电容；提高开关频率", "提高电压环、电流环增益；加死区补偿"],
    ("output_frequency", "lower"): ["核对频率给定（bench.commands.output_frequency 或 closed_loop.inputs 的 w0）"],
    ("output_frequency", "upper"): ["核对频率给定（bench.commands.output_frequency 或 closed_loop.inputs 的 w0）"],
    ("load_regulation", "upper"): ["提高电压环低频增益（加积分）；把电压采样点移到负载端"],
    ("line_regulation", "upper"): ["提高电压环低频增益（加积分）；加输入电压前馈"],
    ("temperature_rise", "upper"): ["换损耗更小或热阻更低的器件；加散热器"],
}


def _number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def bounds_of(ind: dict) -> tuple[float | None, float | None]:
    """[lower, upper] of an indicator of a design spec, in the unit of its reading."""
    if _number(ind.get("target")) and _number(ind.get("tolerance")) and ind.get("quantity") in (
            "output_voltage", "output_current", "output_frequency"):
        return ind["target"] - ind["tolerance"], ind["target"] + ind["tolerance"]
    return (ind["min"] if _number(ind.get("min")) else None, ind["max"] if _number(ind.get("max")) else None)


def floor_from_peer(ind: dict, peers: list[dict]) -> float | None:
    """A lower bound another indicator puts on this reading: the storage voltage has to be charged to
    charge_time's ``level`` and stay under storage_voltage's ``max``, so its ceiling has only the gap
    between the two to work in, whatever the rest of its range."""
    if ind.get("quantity") != "storage_voltage" or not _number(ind.get("max")):
        return None
    levels = [p["level"] for p in peers if p.get("quantity") == "charge_time"
              and _number(p.get("level")) and p["level"] < ind["max"]]
    return max(levels) if levels else None


def needs(lower, upper, *, explicit=None, quantity: str | None = None, floor=None) -> tuple[float, float]:
    """The margin a reading should keep from its lower and from its upper limit (see the module text)."""
    if _number(explicit) and explicit >= 0:
        return float(explicit), float(explicit)
    band = BAND_SHARE * (upper - lower) / 2 if lower is not None and upper is not None else None

    def one(limit, is_lower):
        if limit is None:
            return 0.0
        if band is not None:
            return band
        if quantity in RATIOS_TO_ONE and is_lower and 0 < limit < 1:
            return BAND_SHARE * (1 - limit)
        return ONE_SIDED_SHARE * abs(limit)
    low, high = one(lower, True), one(upper, False)
    if upper is not None and floor is not None and floor < upper:
        high = BAND_SHARE * (upper - floor) / 2
    return low, high


def grade(values, lower, upper, *, explicit=None, quantity: str | None = None, floor=None, unit: str = "",
          pairs=None) -> dict:
    """The margin of one reading.  ``values``: the reading, or the readings of the same quantity at
    different steps; the least favourable one counts.  ``pairs``: (reading, its half-step twin) of the same
    window, when ``values`` holds readings of different windows too (a case run in two stages): how far the
    steps disagree is taken within each pair, never across windows."""
    values = [v for v in (values if isinstance(values, (list, tuple)) else [values]) if _number(v)]
    need_low, need_high = needs(lower, upper, explicit=explicit, quantity=quantity, floor=floor)
    out = {"class": "unread", "needed": max(need_low, need_high), "limits": [lower, upper]}
    if not values or (lower is None and upper is None):
        return out
    if quantity in RATIOS_TO_ONE and max(values) > 1 + 1e-9:
        # an efficiency or a power factor above 1 is not a good reading, it is a wrong one: energy that
        # came out of a capacitor inside the window, a loss the model leaves out, a sign the wrong way round
        out.update(value=max(values), **{"class": "implausible"},
                   text=(f"读数 {_fmt(max(values), unit)} 超过 100%，物理上不可能，不算有余量：检查取样段两端各储能元件的"
                         "能量有没有算进去、功率的正方向、损耗模型是否缺项"))
        return out

    def slack(v):
        """(what is left after the needed margin, side) on the side that has least of it."""
        sides = []
        if lower is not None:
            sides.append((v - lower - need_low, "lower"))
        if upper is not None:
            sides.append((upper - v - need_high, "upper"))
        return min(sides)
    worst = min(values, key=lambda v: slack(v)[0])
    left, side = slack(worst)
    limit, need = (lower, need_low) if side == "lower" else (upper, need_high)
    margin = worst - lower if side == "lower" else upper - worst
    out.update(value=worst, margin=margin, needed=need, side=side, limit=limit,
               **{"class": "over" if margin < -1e-12 else "wide" if left >= -1e-12 else "thin"})
    if pairs is not None:
        # review 12-06: the 12-05 supercap's 发挥4c read 14.91 V in one switching window and 13.55 V in
        # another 2 s later; max - min of all of them, 1.37 V, was taken for the step disagreement
        twins = [abs(a - b) for a, b in pairs if _number(a) and _number(b)]
        spread = max(twins) if twins else None
    else:
        spread = max(values) - min(values) if len(values) > 1 else None
    if spread is not None:
        out["spread"] = spread
        if out["class"] == "wide" and out["spread"] > margin:
            # two steps disagree by more than what is left to the limit: the number is not settled yet
            out["class"] = "thin"
            out["unsettled"] = True
    if out["class"] != "wide":
        out["move_by"] = max(need - margin, 0.0)
    out["text"] = text(out, unit)
    return out


def _fmt(x: float, unit: str) -> str:
    if unit == "":
        return f"{x * 100:.4g}%"
    if unit == "s":
        return f"{x * 1e3:.4g} ms" if abs(x) < 1 else f"{x:.4g} s"
    return f"{x:.4g} {unit}"


show = _fmt        # a reading as the margin text writes it; the design log uses the same form


def text(got: dict, unit: str = "") -> str:
    if got["class"] == "unread":
        return "没有读数，谈不上余量"
    name = "下限" if got["side"] == "lower" else "上限"
    head = f"读数 {_fmt(got['value'], unit)}，{name} {_fmt(got['limit'], unit)}"
    if got["class"] == "over":
        return f"{head}，超出 {_fmt(-got['margin'], unit)}；设计余量要 {_fmt(got['needed'], unit)}，读数至少往里挪 {_fmt(got['move_by'], unit)}"
    if got.get("unsettled"):
        return (f"{head}，还有 {_fmt(got['margin'], unit)}，但不同步长的读数相差 {_fmt(got['spread'], unit)}，"
                "比剩下的余量还大：读数没稳住，先把步长减小或把余量做大")
    if got["class"] == "thin":
        return (f"{head}，只剩 {_fmt(got['margin'], unit)}，设计余量要 {_fmt(got['needed'], unit)}："
                f"先改参数，让读数再往里挪 {_fmt(got['move_by'], unit)}，不要为这个读数补证据")
    return f"{head}，还有 {_fmt(got['margin'], unit)}（要 {_fmt(got['needed'], unit)}）：余量够"


def setpoints(table: dict | None) -> dict:
    """The constants the bound controller works to: closed_loop.inputs with a value, or with one value per
    selector position (a list, in the order the positions are taken)."""
    inputs = ((table or {}).get("closed_loop") or {}).get("inputs") or {}
    out = {}
    for k, v in inputs.items():
        if isinstance(v, dict) and _number(v.get("value")):
            out[k] = v["value"]
        elif isinstance(v, dict) and isinstance(v.get("values"), list) and all(_number(x) for x in v["values"]):
            out[k] = list(v["values"])
    return out


EDGE_SHARE = 0.25         # a set-point closer to an edge of the design target than a quarter of half its width
                          # is asked about at the design review: the middle of the band is the usual place


def setpoint_edges(table: dict | None, spec: dict | None) -> list[dict]:
    """Set-points the controller works to that lie inside a requirement on a regulated quantity (a band
    around a target: the output voltage, not the range a storage voltage may move in, where a limiter is
    meant to sit near the end) but close to one edge of its design target, the closest first.  A bus reference of 11.865 V under a requirement of
    11.8 to 12.2 V (design target 11.85 to 12.15 V) is 15 mV from the edge while the middle is 12.0 V:
    there may be a reason, and a reviewer asks for it.  The tool cannot tell a voltage set-point from a
    current one, so this is a question for the review, not a verdict."""
    from .design_spec import QUANTITIES
    out = []
    for name, value in setpoints(table).items():
        value = value[-1] if isinstance(value, list) else value
        for t in targets(spec or {}):
            (lo, hi), (aim_lo, aim_hi) = t["limits"], t["aim"]
            regulated = t.get("quantity") in QUANTITIES and QUANTITIES[t["quantity"]].judge == "band"
            if not regulated or None in (lo, hi, aim_lo, aim_hi) or not lo <= value <= hi or aim_hi <= aim_lo:
                continue
            low_side = value - aim_lo <= aim_hi - value
            distance = value - aim_lo if low_side else aim_hi - value
            half = (aim_hi - aim_lo) / 2
            if distance >= EDGE_SHARE * half:
                continue
            edge = aim_lo if low_side else aim_hi
            unit = QUANTITIES[t["quantity"]].unit
            where = (f"离设计目标的{'下限' if low_side else '上限'} {edge:.5g} {unit} 只有 {distance:.3g} {unit}" if distance >= 0
                     else f"已经在设计目标 {aim_lo:.5g}～{aim_hi:.5g} {unit} 之外")
            out.append({"setpoint": name, "value": value, "indicator": t["indicator"], "distance": distance,
                        "share": distance / half, "middle": (lo + hi) / 2,
                        "text": f"给定 {name} = {value:.5g} {unit} 落在 {t['indicator']} 要求的 {lo:.5g}～{hi:.5g} {unit} 里，"
                                f"{where}，而范围中点是 {(lo + hi) / 2:.5g} {unit}"})
    return sorted(out, key=lambda e: e["share"])


def knobs(quantity: str | None, side: str | None) -> list[str]:
    return list(KNOBS.get((quantity, side), [])) or [
        "这一项没有现成的旋钮表：从决定这个读数的给定值、限幅或元件值里挑一个改，改后重跑"]


def target_of(ind: dict, peers: list[dict]) -> dict:
    """What the design should aim at for one indicator: each limit moved in by its needed margin."""
    lower, upper = bounds_of(ind)
    floor = floor_from_peer(ind, peers)
    low, high = needs(lower, upper, explicit=ind.get("margin"), quantity=ind.get("quantity"), floor=floor)
    return {"indicator": ind.get("id"), "quantity": ind.get("quantity"), "limits": [lower, upper],
            "needed": max(low if lower is not None else 0.0, high if upper is not None else 0.0),
            "aim": [None if lower is None else lower + low, None if upper is None else upper - high],
            **({"floor": floor} if floor is not None else {})}


def targets(spec: dict) -> list[dict]:
    """The design-target table of a spec, shown at the plan checkpoint."""
    inds = [i for i in spec.get("indicators", []) if isinstance(i, dict)]
    return [target_of(i, inds) for i in inds]


def annotate_cases(report: dict, spec: dict, table: dict | None = None) -> dict:
    """Add ``margin`` to every row of a run_design_cases report and ``design_margin`` to the report."""
    inds = {i["id"]: i for i in spec.get("indicators", []) if isinstance(i, dict) and "id" in i}
    groups = {"wide": [], "thin": [], "over": [], "unread": [], "implausible": []}
    rough = []              # efficiencies read with conduction losses only: their margin waits for efficiency_estimate
    unseen = []             # read on the averaged model alone, which does not show them (averaged_only)
    for row in report.get("results", []):
        ind = inds.get(row.get("indicator"), {})
        quantity = ind.get("quantity")
        lower, upper = bounds_of(ind)
        values = [row.get("value")]
        check = row.get("step_check") if isinstance(row.get("step_check"), dict) else {}
        if _number(check.get("value_half_step")):
            values.append(check["value_half_step"])
        pairs = [(row.get("value"), check.get("value_half_step"))]
        # a long case run in two stages: the switching window readings count as much as the averaged one;
        # each is compared with its own half-step twin only
        from .two_stage import window_values
        values.extend(window_values(row))
        windows = (row.get("two_stage") or {}).get("windows") if isinstance(row.get("two_stage"), dict) else None
        pairs += [(g.get("value"), g.get("value_half_step")) for g in windows or [] if isinstance(g, dict)]
        floor = floor_from_peer(ind, list(inds.values()))
        got = grade(values, lower, upper, explicit=ind.get("margin"), quantity=quantity, floor=floor,
                    unit=row.get("unit", ""), pairs=pairs)
        if isinstance(row.get("two_stage"), dict) and not _number(row.get("value")) and got["class"] in ("wide", "thin"):
            # Partial switching observations cannot establish the whole case's margin when its averaged
            # observation has no reading. Keep any observed excess or implausible value visible.
            got = {"class": "unread", "needed": got["needed"], "limits": got["limits"]}
        if isinstance(row.get("start_up"), dict) and row.get("status") == "open":
            got = _case_start_up(row, got, lower, upper, explicit=ind.get("margin"), quantity=quantity)
        if quantity == "output_ripple" and scope_unsettled(row):
            got = _case_ripple(row, lower, upper, explicit=ind.get("margin"))
        if row.get("losses") == "conduction_only":
            got = _case_efficiency(row, got, lower, upper, explicit=ind.get("margin"), floor=floor)
        if averaged_only(row):
            got = _case_averaged(row, got, lower, upper)
            if got["class"] == "unread":
                unseen.append(row["indicator"])
        elif got["class"] == "wide" and (part := next((g for g in windows or [] if isinstance(g, dict)
                                                       and g.get("part_only")), None)):
            # the switching model read a part of a stretch that changes (two_stage._part_only): room to the limit there
            # says nothing of the rest; short of its margin, or beyond the limit, stays what it is
            got = {**_blank(lower, upper, got.get("needed"), PART_ONLY, part.get("note") or "开关短窗只读到一部分"),
                   "raw": part.get("value"),
                   "shown": f"开关模型只读到一部分（{_fmt(part.get('value'), row.get('unit') or '')}），不作数"}
        row["margin"] = got
        entry = {"indicator": row["indicator"], "case": row.get("case"), "status": row.get("status"),
                 "text": got.get("text") or text(got)}
        if got["class"] in ("thin", "over"):
            entry["knobs"] = knobs(quantity, got.get("side"))
        if got["class"] == "unread" and row.get("note"):
            entry["why"] = row["note"]
        groups[got["class"]].append(entry)
        if got.get("upper_bound") is not None:
            rough.append(row["indicator"])
    counts = {k: len(v) for k, v in groups.items()}
    unrun = (report.get("source_review") or {}).get("unrun_cases") or []
    unmapped = [row["indicator"] for row in report.get("results", []) if row.get("indicator") not in inds]
    step = _next_step(counts, rough, unmapped, unrun, unseen)
    report["design_margin"] = {
        "rule": (f"先设计后作证（2026-11-30）：单侧限值留 {ONE_SIDED_SHARE:.0%}，带状限值留半带宽的 {BAND_SHARE:.0%}，"
                 f"效率和功率因数留离 1 的 {BAND_SHARE:.0%}，指标自带 margin 时用它。余量够的项，读数加波形即可；"
                 "余量不够先改参数；确实调不出余量的项才用 plan_evidence 补精确证据"),
        "counts": counts, **{k: v for k, v in groups.items() if k != "wide" and v},
        "setpoints": setpoints(table), "unmapped": unmapped, "unrun_cases": unrun, "next_step": step}
    return report


def _next_step(counts: dict, rough: list, unmapped: list, unrun: list, unseen=()) -> str:
    """What the designer does after a batch, from its margin classes; ``rough``: efficiencies with conduction
    losses only; ``unseen``: read on the averaged model alone, which does not show them."""
    count = {k: counts.get(k) or 0 for k in ("wide", "thin", "over", "unread", "implausible")}
    if redo := count["thin"] + count["over"]:
        step = (f"{redo} 项余量不够或超限：按各项 knobs 改一个参数，先快速筛查这些工况（run_design_cases 的 cases 加 screen=true），"
                "直到余量够再交整张表；改之前不要为它们补步长复核、判稳或模型对照")
    elif count["unread"] == len(rough) and rough and not count["implausible"]:
        step = _rough_step(rough)
    elif count["unread"] == len(unseen) and unseen and not count["implausible"]:
        step = UNSEEN_STEP.format("、".join(dict.fromkeys(unseen)))
    elif count["unread"] or count["implausible"]:
        step = (f"{count['unread']} 项还没读到数，{count['implausible']} 项读数不可信：按各项 text 和 why 补探头、加长仿真、"
                "改取样窗或查清读数后重跑；查不清的在检查点 2 的说明里写明")
    elif unrun:
        step = "本次已测读数余量够，余下工况尚待验证"
    elif not count["wide"]:
        step = "本次没有可评估的指标，请核对原题条款和工况"
    else:
        step = "各项余量都够：把这张表和波形图交给检查点 checkpoint(stage=\"results\")，按返回的 next_step 继续"
    if unmapped:
        step = "原题条款 " + "、".join(unmapped) + " 还没有对应指标，需补充映射。" + step
    if unrun:
        step += "。未跑工况：" + "、".join(unrun)
    return step


UNSEEN_STEP = "{}只认开关模型，这次只有平均模型的读数，看不出余量：调 close_out，按它列的调用补开关仿真，再看这几项"


def _rough_step(names) -> str:
    return ("效率（" + "、".join(dict.fromkeys(names)) + "）只含导通损耗，余量还看不出：在最重工况调 choose_parts 选器件，"
            "再调 efficiency_estimate 按器件手册补齐开关、反向恢复、磁芯和辅助用电损耗，用它的读数看余量；"
            "平均模型跑的长工况（放电、削峰）调 close_out，它给出储能电压两端和中点的 efficiency_estimate(at_s=…) 调用")


def conduction_only(row: dict) -> bool:
    """A batch efficiency with conduction losses alone, in a report or a design log of any version."""
    return row.get("losses") == "conduction_only" or str(row.get("note") or "").startswith(CONDUCTION_ONLY_MARK)


def _undecided(row: dict) -> bool:
    """Mark a conduction-only row undecided; True when it was not yet."""
    was = row.get("status")
    row["losses"] = "conduction_only"
    if CONDUCTION_ONLY_NOTE not in str(row.get("note") or ""):
        row["note"] = CONDUCTION_ONLY_NOTE
    if was == "pass":
        row["status"] = "open"
        if "status_text" in row:
            row["status_text"] = "未判定"
    return was == "pass"


def upgrade_report(report: dict | None) -> dict | None:
    """A run_design_cases report as the current version judges it, for a project opened again: an older
    report graded a conduction-only efficiency as passed with a wide margin.  The rows are re-marked
    undecided, the margin of a wide one becomes not read, and the margin table and its next step follow.
    An older report also graded a ripple with the start-up of its run in it (raw_ripple), and passed a THD, a power
    factor or a ripple read on the averaged model alone (_upgrade_averaged).
    The file on disk is not touched; a copy is returned."""
    if report and any(raw_ripple(r, r.get("margin")) for r in report.get("results", [])):
        report = _upgrade_ripples(copy.deepcopy(report))
    if report and any(isinstance(c, dict) and c.get("model") == "average" for c in report.get("cases") or []):
        report = _upgrade_averaged(copy.deepcopy(report))
    if not report or not any(conduction_only(r) for r in report.get("results", [])):
        return report
    report = copy.deepcopy(report)
    dm = report.get("design_margin")
    moved = []
    for row in report.get("results", []):
        if not conduction_only(row):
            continue
        _undecided(row)
        got = row.get("margin")
        if isinstance(got, dict) and got.get("class") == "wide":
            row["margin"] = upper_bound_only(got, row.get("unit", ""))
            moved.append(row)
        elif isinstance(got, dict) and got.get("class") in ("thin", "over") and "只含导通损耗" not in got.get("text", ""):
            upper_bound_only(got, row.get("unit", ""))
    if isinstance(dm, dict):
        keys = {(r.get("indicator"), r.get("case")) for r in report.get("results", []) if conduction_only(r)}
        for group in ("thin", "over", "unread", "implausible"):
            for entry in dm.get(group) or []:
                if (entry.get("indicator"), entry.get("case")) in keys and entry.get("status") == "pass":
                    entry["status"] = "open"
        counts = dm.setdefault("counts", {})
        for row in moved:
            counts["wide"] = max(0, counts.get("wide", 0) - 1)
            counts["unread"] = counts.get("unread", 0) + 1
            dm.setdefault("unread", []).append({"indicator": row["indicator"], "case": row.get("case"), "status": "open",
                                                "text": row["margin"]["text"], "why": row["note"]})
        rough = [e["indicator"] for e in dm.get("unread") or [] if e.get("indicator") in {k[0] for k in keys}]
        if (moved and not counts.get("thin") and not counts.get("over") and not counts.get("implausible")
                and counts.get("unread") == len(rough)):
            step = _rough_step(rough)
            if dm.get("unmapped"):
                step = "原题条款 " + "、".join(dm["unmapped"]) + " 还没有对应指标，需补充映射。" + step
            if dm.get("unrun_cases"):
                step += "。未跑工况：" + "、".join(dm["unrun_cases"])
            dm["next_step"] = step
    return report


def raw_ripple(row: dict, margin: dict | None = None) -> bool:
    """A batch ripple whose margin an older version graded on the reading itself although its record did not hold
    the problem's wait: a row of a report (``margin``: its margin) or of a design log."""
    graded = margin if isinstance(margin, dict) else row
    readout = row.get("readout") if isinstance(row.get("readout"), dict) else {}
    return ((row.get("quantity") == "output_ripple" or readout.get("statistic") == "ripple_vpp")
            and row.get("status") == "open" and NO_RIPPLE_WAIT in str(row.get("note") or "")
            and graded.get("class") in ("wide", "thin", "over")
            and not (graded.get("basis") if graded is margin else row.get("margin_basis")))


def _regraded(report: dict, dm: dict | None, row: dict, old: dict) -> None:
    """Move a row of an older report whose margin is no reading now to the unread ones of its margin table."""
    if dm is None:
        return
    key = (row.get("indicator"), row.get("case"))
    for group in ("thin", "over"):
        if group in dm:
            dm[group] = [e for e in dm[group] or [] if (e.get("indicator"), e.get("case")) != key]
    counts = dm.setdefault("counts", {})
    counts[old["class"]] = max(0, counts.get(old["class"], 0) - 1)
    counts["unread"] = counts.get("unread", 0) + 1
    dm.setdefault("unread", []).append({"indicator": row["indicator"], "case": row.get("case"), "status": "open",
                                        "text": row["margin"]["text"], "why": row.get("note") or ""})


def _step_again(report: dict, dm: dict | None, unseen=()) -> None:
    if dm is None:
        return
    rough = [r["indicator"] for r in report["results"] if (r.get("margin") or {}).get("upper_bound") is not None]
    _, mark, bench = str(dm.get("next_step") or "").partition(BENCH_STEP)       # bench_items' own sentence stays
    dm["next_step"] = _next_step(dm.get("counts") or {}, rough, dm.get("unmapped") or [],
                                 dm.get("unrun_cases") or [], unseen) + mark + bench


def _upgrade_ripples(report: dict) -> dict:
    """The ripple rows of an older report graded as _case_ripple does, and the margin table after them."""
    from . import bench_items
    dm = report.get("design_margin") if isinstance(report.get("design_margin"), dict) else None
    for row in report.get("results", []):
        if not raw_ripple(row, row.get("margin")):
            continue
        old = row["margin"]
        lower, upper = (old.get("limits") or [None, None])[:2]
        row["margin"] = _blank(lower, upper, old.get("needed"), "scope_unsettled", OLD_RIPPLE, row.get("value"),
                               row.get("unit") or "")
        if isinstance(row.get("bench"), dict) and "status_text" in row:
            row["status_text"] = bench_items.estimate_text("unread")
        _regraded(report, dm, row, old)
    _step_again(report, dm)
    return report


def averaged_only(row: dict) -> bool:
    """Whether a batch row reads what only a switching model shows (spec_run.switching_only) and no switching window
    read it: its number is the averaged model's."""
    from .two_stage import window_values
    return bool(row.get("switching_only")) and row.get("status") != "fail" and not window_values(row)


def _averaged_blank(value, lower, upper, needed, lacks: str, unit: str) -> dict:
    got = _blank(lower, upper, needed, AVERAGED_ONLY, lacks)
    return {**got, **({"raw": value, "shown": f"没有开关模型读数（平均模型读 {_fmt(value, unit)}，不作数）"} if _number(value) else {})}


def _case_averaged(row: dict, got: dict, lower, upper) -> dict:
    """The margin of an averaged_only row.  Room to its limit there says nothing (README 第五节 2g: a THD of 0.09 % on
    the averaged model was 1.35 % on the switching one), so a wide margin is not read yet.  One already short of its
    margin, or beyond the limit, asks for a change of the design as it stands."""
    unit = row.get("unit") or ""
    if got["class"] == "wide":
        return _averaged_blank(row.get("value"), lower, upper, got.get("needed"),
                               row.get("switching_need") or f"{row['switching_only']}只认开关模型，本工况是平均模型", unit)
    if got["class"] == "unread" and got.get("lacks"):
        said = f"{row['switching_only']}只认开关模型，本工况是平均模型，要用开关模型跑。{got['lacks']}"
        return {**got, "lacks": said, "text": f"设计余量不评：{said}"}
    return got


def _old_averaged(row: dict, quantity: str | None, model: str | None, line_leg_only) -> bool:
    """A row of an older version (a report's, or a design log's) that gave a margin, or a pass, to a quantity only the
    switching model shows, on the averaged one."""
    from .design_page import SWITCHING_ONLY
    return (model == "average" and quantity in SWITCHING_ONLY and not line_leg_only and row.get("status") in ("pass", "open")
            and not row.get("switching_only") and not row.get("two_stage") and not row.get("windows_open"))


def _upgrade_averaged(report: dict) -> dict:
    """An older report's rows that were judged on the averaged model though only the switching one shows them: a pass
    becomes undecided and a wide margin not read, as apply_switching_rule and _case_averaged leave them now."""
    from . import bench_items
    from .design_spec import QUANTITIES
    keys = {q.label: k for k, q in QUANTITIES.items()}
    cases = {c.get("id"): c for c in report.get("cases") or [] if isinstance(c, dict)}
    dm = report.get("design_margin") if isinstance(report.get("design_margin"), dict) else None
    found = []
    for row in report.get("results", []):
        case, old = cases.get(row.get("case")) or {}, row.get("margin")
        if (not _old_averaged(row, keys.get(row.get("label")), case.get("model"), case.get("line_leg_only"))
                or not (row["status"] == "pass" or isinstance(old, dict) and old.get("class") == "wide")):
            continue
        said = OLD_AVERAGED.format(row["label"])
        if row["status"] == "pass":
            row.update(status="open", note="，".join(filter(None, [said, row.get("note")])))
            if "status_text" in row:
                row["status_text"] = "未判定"
        bench = row.get("bench") if isinstance(row.get("bench"), dict) else {}
        if bench.get("kind") == "outer_half":
            row.pop("bench")            # where in its limit it stands was the averaged model's number too
        elif bench:
            row["status_text"] = bench_items.NO_ESTIMATE
        if isinstance(old, dict) and old.get("class") == "wide":
            lower, upper = (old.get("limits") or [None, None])[:2]
            row["margin"] = _averaged_blank(row.get("value"), lower, upper, old.get("needed"), said, row.get("unit") or "")
            _regraded(report, dm, row, old)
            found.append(row["indicator"])
    if found:
        _step_again(report, dm, found)
    return report


def upgrade_rows(rows: list[dict] | None) -> list[dict] | None:
    """The rows a design log kept of a run (design_flow.rows_of), as the current version judges them."""
    if not rows:
        return rows
    out = []
    for row in rows:
        if conduction_only(row):
            row = dict(row)
            _undecided(row)
            if row.get("class") == "wide":
                row.update({"class": "unread", "margin": None, "needed": None})
        elif raw_ripple(row):
            row = {**row, "class": "unread", "margin": None, "lacks": OLD_RIPPLE, "margin_basis": "scope_unsettled",
                   "value_text": f"没读到稳态值（原样 {row.get('value_text') or '—'}，不作数）"}
        elif (row.get("class") == "wide" or row.get("status") == "pass") and _old_averaged(
                row, row.get("quantity"), row.get("model"), row.get("line_leg_only")):
            said = OLD_AVERAGED.format(row.get("label") or "这一项")
            row = {**row, "status": "open", "note": "，".join(filter(None, [said, row.get("note")]))}
            if (row.get("bench") or {}).get("kind") == "outer_half":
                row.pop("bench")
            if row.get("class") == "wide":
                row.update({"class": "unread", "margin": None, "lacks": said, "margin_basis": AVERAGED_ONLY,
                            "value_text": f"没有开关模型读数（平均模型读 {row.get('value_text') or '—'}，不作数）"})
        out.append(row)
    return out


def upgrade_events(events: list[dict]) -> list[dict]:
    """A design log's events with the rows of each run upgraded (upgrade_rows)."""
    return [{**e, "rows": upgrade_rows(e["rows"])} if e.get("rows") else e for e in events]


def upper_bound_only(got: dict, unit: str = "") -> dict:
    """The margin of a reading that can only be too high: an efficiency with conduction losses alone.

    Too little margin, or a reading outside the limit, already says the design must change (the real
    value is lower still), so thin and over stand.  A wide margin says nothing: the switching, recovery,
    core and auxiliary losses left out are commonly one to three points, as large as the margin asked
    for, so it is shown as not read yet and the reason names the estimate that reads it."""
    if got.get("class") in ("thin", "over"):
        got["text"] = got.get("text", "") + "；这个读数只含导通损耗，实际效率更低"
        return got
    if got.get("class") != "wide":
        return got
    shown = _fmt(got["value"], unit) if _number(got.get("value")) else "—"
    return {**{k: v for k, v in got.items() if k not in ("margin", "side", "limit", "move_by")},
            "class": "unread", "upper_bound": got.get("value"),
            "text": (f"只含导通损耗的读数 {shown} 是实际效率的上限，余量要用 efficiency_estimate（按器件手册计入开关、"
                     "反向恢复、磁芯和辅助用电损耗）的读数看；平均模型的长工况按 close_out 给的效率点补")}


# ---------------------------------------------------------------- start-up in a batch reading

NO_RIPPLE_WAIT = "缺少稳态后等待 5 s"       # waveform_readout.measure: the record does not hold the problem's wait
BENCH_STEP = "。实测项（"                    # what bench_items.annotate adds to the next step
PART_ONLY = "part_only"                    # a margin's basis: switching windows read a part of a stretch that changes
AVERAGED_ONLY = "averaged_only"            # a margin's basis: only a switching model shows the reading, and none read it
OLD_AVERAGED = ("{}只认开关模型，这份旧报告是平均模型的读数，不能判定：调 close_out，按它列的调用补开关仿真"
                "（记录本来就是开关模型的，用这一版重跑整张表即可，已有记录直接重读）")
OLD_RIPPLE = ("缺稳态纹波读数：示波器交流耦合要先在稳态上走约 80 ms，这份旧报告没有核对，把工况的 duration "
              "加长到启动结束后再过 90 ms 重跑一次")


def scope_unsettled(row: dict) -> bool:
    """Whether a batch ripple was read before the scope of the problem had settled on it, on the row's own record
    or its half-step twin."""
    check = row.get("step_check") if isinstance(row.get("step_check"), dict) else {}
    readout = row.get("readout") if isinstance(row.get("readout"), dict) else {}
    return isinstance(readout.get("scope_settled"), dict) or isinstance(check.get("scope_settled_half_step"), dict)


def _blank(lower, upper, needed, basis: str, lacks: str, raw=None, unit: str = "") -> dict:
    """The margin of a row that has no estimate: ``lacks`` says what is missing and how to get it, in one clause
    (the results page and close_out show it), ``shown`` stands where the reading would."""
    return {"class": "unread", "needed": needed, "limits": [lower, upper], "basis": basis, "lacks": lacks,
            "text": f"设计余量不评：{lacks}",
            **({"raw": raw, "shown": f"没读到稳态值（原样 {_fmt(raw, unit)}，不作数）"} if _number(raw) else {})}


def _case_start_up(row: dict, got: dict, lower, upper, *, explicit=None, quantity=None) -> dict:
    """The margin of a row left undecided because the start-up inside its default window decided it
    (spec_run._start_up_rule).  Its reading says nothing about the design; it is read again from the ``settle`` it
    names.  An output out of its limits once started is short all the same, as is a switching window that is."""
    from .two_stage import window_values
    found, unit = row["start_up"], row.get("unit") or ""
    seen = window_values(row) or ([] if found["within_limits"] else [found["value"]])
    if seen:
        short = grade(seen, lower, upper, explicit=explicit, quantity=quantity, unit=unit)
        if short["class"] == "over":
            return {**short, "basis": "start_up", "raw": row.get("value"), "shown": _fmt(short["value"], unit),
                    "text": f"去掉取样段里的启动过程：{short.get('text') or text(short)}"}
    return _blank(lower, upper, got.get("needed"), "start_up", (
        f"取样段里含启动过程（到 {found['until_s']:.4g} s 才结束），去掉它读到 {_fmt(found['value'], unit)}，结论不同："
        f"工况补填 settle（不小于 {found['settle_s']:g}）后重跑" + (
            f"；启动过程里到过 {_fmt(found['overshoot'], unit)}，越过了另一侧限值，题目限制启动过冲的要另列一项"
            if _number(found.get("overshoot")) else "")), row.get("value"), unit)


def _case_ripple(row: dict, lower, upper, *, explicit=None) -> dict:
    """The margin of a run_design_cases ripple whose record does not hold the problem's 5 s wait: graded on the
    design readings, as measure_waveform's (_scope_margin), never on the reading itself, which holds the start-up
    of the run (12-23 rehearsal of a SEPIC: 5.97 V of a 68 mV ripple, 超限, and close_out asked for a redesign) or
    can cancel a slow ripple (review of #469).  The record itself shows from when on the output was steady
    (spec_run._ripple_settled).  A case run in two stages has none: its switching windows start the scope anew, and
    its coupling can cancel a slow ripple there (review of bc005aa6: windows of 70 mV on an 84 mV ripple)."""
    unit, raw = row.get("unit") or "", row.get("value")
    settled = (row.get("readout") or {}).get("scope_settled") or {}
    bound = (settled.get("bound") or {}).get("value")
    needed = grade(None, lower, upper, explicit=explicit, quantity="output_ripple")["needed"]
    if isinstance(row.get("two_stage"), dict):
        return _blank(lower, upper, needed, "scope_unsettled", (
            "缺稳态纹波读数：两段跑的开关短窗从头走示波器的交流耦合，窗前没有它要的稳态记录，读数可能偏大也可能偏小。"
            "另列一个稳态工况来读纹波：duration 到启动结束后再过 90 ms，run_design_cases 传 two_stage=false 整段跑开关模型"),
            raw, unit)
    got = _scope_margin({**row, "scope_settled": (row.get("readout") or {}).get("scope_settled")}, lower, upper,
                        explicit=explicit, quantity="output_ripple")
    if got["class"] != "unread":
        from .waveform_readout import START_TAIL_SHARE
        same = _number(raw) and _number(got.get("value")) and abs(raw - got["value"]) <= START_TAIL_SHARE * got["value"]
        return {**got, **({} if same or not _number(got.get("value")) else {
            "shown": f"{_fmt(got['value'], unit)}（稳态段的示波器上界；原样 {_fmt(raw, unit)}）", "raw": raw})}
    if not settled or _number(bound):
        return got                  # this record has a design reading, its half-step twin has none: the text says so
    record = row.get("steady_record") or {}
    why = "缺稳态纹波读数：示波器交流耦合要先在稳态上走约 80 ms，"
    if record.get("compressed"):
        lacks = why + "这个工况压缩了时间轴（storage_speedup），另列一个不压缩的稳态工况来读纹波"
    elif window := record.get("fixed_window_s"):
        lacks = why + (f"而取样窗固定在 {window[0]:.4g}～{window[1]:.4g} s，加长 duration 移不动它。把取样沿对应的事件往后挪，"
                       "让窗前有 80 ms 稳态记录；窗口从开机算起的，另列一个不限定窗口的稳态工况来读纹波")
    elif _number(record.get("since_s")):
        lacks = why + (f"这份记录里输出到 {record['since_s']:.4g} s 才稳，把工况的 duration 加长到 "
                       f"{record['duration_s']:.4g} s 再跑一次")
        if _number(record.get("step_s")):
            lacks += f"（记录行数会超上限，同时把电路 transient 的 step 放粗到 {record['step_s']:.3g} s）"
        elif record.get("fine_window"):
            lacks += "（记录行数会超上限，同时在 transient 里把 stop 一起加长，设 fine_start、fine_step、fine_max_step 只细记最后 10 ms，之前的 step 放粗）"
    elif record.get("rising"):
        lacks = why + "这份记录到结束时输出还在上升，把工况的 duration 加长到启动结束后再过 90 ms 重跑一次"
    else:
        return _blank(lower, upper, needed, "unsteady", (
            "缺稳态纹波读数：这份记录里输出一直没有稳在终值 2% 以内。先看波形：启动没走完的，把工况的 duration 加长到启动结束后"
            "再过 90 ms；输出一直在摆动的是设计问题，先改设计"), raw, unit)
    return _blank(lower, upper, needed, "scope_unsettled", lacks, raw, unit)


def _case_efficiency(row: dict, got: dict, lower, upper, *, explicit=None, floor=None) -> dict:
    """The margin of a batch efficiency (conduction losses only, an upper bound).  Without ``settle`` its window
    starts at a fifth of the run, a frozen rule; what the start-up inside it took does not say anything about the
    design, so the estimate is graded on the part of the same window after it (spec_run._steady_efficiency).  A
    design that is short there too stays short."""
    unit, steady = row.get("unit") or "", row.get("steady_part") or {}
    fell = ""
    if _number(steady.get("left_s")):
        fell = f"输出在 {steady['left_s']:.4g} s 离开过工作水平（掉电、跌落或重启），先看波形查清原因"
        if _number(steady.get("input_from_s")):
            fell += (f"；那时输入还在充电，到 {steady['input_from_s']:.4g} s 才稳，两者占的损耗分不开，都算在读数里。"
                     "只想看稳态的，把跌落排除后重跑，settle 写到输入稳住之后")
        fell += "。"
    if _number(steady.get("rising_until_s")):
        return _blank(lower, upper, got.get("needed"), "startup", (
            f"缺稳态效率读数：到 {steady['rising_until_s']:.4g} s（记录结束或第一个事件）输出功率还在上升，启动没走完，"
            "把工况的事件和 duration 往后挪，settle 写到启动结束之后，再跑一次"), row.get("value"), unit)
    if _number(steady.get("input_until_s")):
        return _blank(lower, upper, got.get("needed"), "startup", (
            f"缺稳态效率读数：到 {steady['input_until_s']:.4g} s（记录结束或第一个事件）输出功率已稳，输入功率还没稳住，"
            "多取的那部分分不清是损耗还是在充电。把工况的事件和 duration 往后挪，settle 写到输入也稳住之后，再跑一次；"
            "加长以后输入还在摆动的是设计问题" + (f"。另外，{fell.rstrip('。')}" if fell else "")), row.get("value"), unit)
    if not _number(steady.get("value")):
        part = upper_bound_only(got, unit)
        return {**part, "text": fell + part.get("text", "")} if fell else part
    a, b = steady["case_s"]
    part = upper_bound_only(grade(steady["value"], lower, upper, explicit=explicit, quantity="efficiency", floor=floor,
                                  unit=unit), unit)
    said = (f"取样段里含启动过程，输入和输出功率到 {a:.4g} s 才都稳住，只按 {a:.4g}～{b:.4g} s 估算（工况写 settle ≥ {a:.4g} s 后"
            "正式读数也从这里起）")
    return {**part, "basis": "steady_part", "raw": row.get("value"), "text": f"{fell}{said}：{part.get('text', '')}",
            "shown": f"{_fmt(steady['value'], unit)}（{a:.4g} s 起的稳态段；含启动的原读数 {_fmt(row.get('value'), unit)}）"}


def _scope_margin(result: dict, lower, upper, *, explicit=None, quantity=None) -> dict:
    """The margin of a ripple when the record or its half-step twin was read without the problem's 5 s wait of
    steady record (waveform_readout.scope_settled).

    Each record's design reading is its raw reading when it holds the wait (or was read with scope_state), else
    the bound of a scope run over its steady record first; the record and its twin are graded together with their
    spread (review of #469: a 74 mV bound of the coarse record said 余量够 while the twin's own bound was 86 mV
    over 80 mV).  Without a bound there is no design reading: the raw reading can be high (the coupling's start
    tail) or low (a tail that cancels a ripple slower than the coupling, 113 mV read as 57 mV), so the margin is
    not graded."""
    unit = result.get("unit") or ""
    check = result.get("step_check") if isinstance(result.get("step_check"), dict) else {}
    sides = [("原记录", result.get("scope_settled"), result.get("value"))]
    if check:
        sides.append(("步长减半记录", check.get("scope_settled_half_step"), check.get("value_half_step")))
    readings, shown = [], []
    for name, settled, raw in sides:
        if isinstance(settled, dict):
            value = (settled.get("bound") or {}).get("value") if isinstance(settled.get("bound"), dict) else None
            how = "示波器上界"
        else:
            value, how = raw, "原样读数"     # this record holds the wait or was read from scope_state
        readings.append(value if _number(value) else None)
        shown.append(f"{name}{how} {_fmt(value, unit)}" if _number(value) else
                     f"{name}算不出示波器上界" if isinstance(settled, dict) else f"{name}没有读数")
    got = grade([v for v in readings if v is not None] or [None], lower, upper, explicit=explicit, quantity=quantity,
                unit=unit, pairs=[tuple(readings)] if len(readings) == 2 else None)
    lacking = [name for (name, _, _), v in zip(sides, readings) if v is None]
    basis = "设计读数：" + "，".join(shown)
    if lacking and got["class"] != "implausible":
        # point at the note that exists: the twin's sits in step_check (re-check of f1b2bf9d: with only the
        # half-step record cut short the text sent the reader to a scope_settled.note the record did not have)
        where = {"原记录": "scope_settled.note", "步长减半记录": "step_check.scope_settled_half_step.note"}
        how = "、".join(where[name] for name in lacking)
        if lacking == ["步长减半记录"]:
            how += "；原记录有设计读数，补齐步长减半记录窗前的稳态记录（与原记录从同一时刻起记），或给两份记录共有时刻的 scope_state"
        return {"class": "unread", "needed": got.get("needed"), "limits": got.get("limits"), "basis": "scope_unsettled",
                "text": (f"设计余量不评（{basis}）：" + "、".join(lacking) + "窗前稳态记录不到 5 个时间常数，或没给 "
                         f"steady_since_s，原样读数可能偏大也可能偏小，怎样拿到设计读数见 {how}")}
    if lower is not None:
        # a bound is an upper bound of the settled reading: it shows no margin above a lower limit
        return {"class": "unread", "needed": got.get("needed"), "limits": got.get("limits"), "basis": "scope_unsettled",
                "text": f"设计余量不评（{basis}）：示波器上界只是上界，看不出离下限的余量"}
    return {**got, "basis": "scope_bound", "text": f"{basis}，取较差的一份。{got.get('text', '')}" if len(readings) == 2
            else f"{basis}。{got.get('text', '')}"}


def scope_readings(result: dict) -> dict:
    """{"scope_readings": the design readings [record, half-step twin when there is one] of a ripple, as
    _scope_margin takes them}, None for one that has none; {} for any other statistic."""
    if result.get("statistic") != "ripple_vpp":
        return {}
    check = result.get("step_check") if isinstance(result.get("step_check"), dict) else {}
    sides = [(result.get("scope_settled"), result.get("value"))]
    if check:
        sides.append((check.get("scope_settled_half_step"), check.get("value_half_step")))
    return {"scope_readings": [(s.get("bound") or {}).get("value") if isinstance(s, dict) else raw for s, raw in sides]}


def _beyond(result: dict, lower, upper) -> str:
    """What a reading that is not judged says when it stands beyond its limit: a reason to look, not a verdict."""
    value = result.get("value")
    if not isinstance(value, (int, float)) or not (lower is not None and value < lower or upper is not None and value > upper):
        return ""
    return "。这次的读数已超出限值，只作提示，不算不合格：照上面的做法重跑，仍超出才算"


def annotate_reading(result: dict, *, explicit=None, quantity: str | None = None) -> dict:
    """Add ``margin`` to a measure_waveform result that was read against limits."""
    lower, upper = (result.get("limits") or [None, None])[:2]
    if lower is None and upper is None:
        return result
    if quantity is None and result.get("statistic") == "power_factor":
        quantity = "power_factor"
    if result.get("not_judged"):
        # the record cannot show what was asked (rows too far apart for the bandwidth, a stretch that only settled):
        # the number is no design reading, however far from the limit it is
        needed = max(needs(lower, upper, explicit=explicit, quantity=quantity))
        result["margin"] = {"class": "unread", "needed": needed, "limits": [lower, upper], "basis": "not_judged",
                            "text": f"设计余量不评：{result['not_judged']}" + _beyond(result, lower, upper)}
        return result
    check = result.get("step_check") if isinstance(result.get("step_check"), dict) else {}
    if isinstance(result.get("scope_settled"), dict) or isinstance(check.get("scope_settled_half_step"), dict):
        result["margin"] = _scope_margin(result, lower, upper, explicit=explicit, quantity=quantity)
        return result
    values = [result.get("value")]
    check = result.get("step_check") if isinstance(result.get("step_check"), dict) else {}
    if _number(check.get("value_half_step")):
        values.append(check["value_half_step"])
    result["margin"] = grade(values, lower, upper, explicit=explicit, quantity=quantity, unit=result.get("unit") or "")
    return result
