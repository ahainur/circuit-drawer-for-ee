"""Read-only engineering draft. No solver, review entry, checkpoint or grade is created here."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from . import (design_flow, design_spec, initial_readings, model_compare, plan_verification, quick_sizing,
               run_budget, sizing, spice)
from .layout import Layout

# Diagnostic scope from the tier-2 design brief. Never used as acceptance windows.
BEFORE = .002
AFTER = {"startup": .018, "loss": .010, "return": .010, "mode": .020, "protection": .020}
RISKS = {
    "startup": ("启动冲击", "上电、接入和使能分开看。核对预充、母线、储能端峰值与周期平均。"),
    "loss": ("断电接管", "核对接管延迟、母线最低值和实际恢复。短窗不能证明保持时长。"),
    "return": ("复电重接", "核对反灌、过冲和再次启动。保留失电到重接之间的状态。"),
    "mode": ("工作模式切换", "覆盖切换前后，核对控制切换、饱和和抖动。电压下穿不等于调制已切换。"),
    "protection": ("保护误触发", "同时看负载升降、门极、锁存和供电路径。首周期不能证明长期稳定。"),
}
# These are questions for the independent reviewer, never inferred approvals.
PART_CHECKS = {
    "L": "核对饱和电流、峰值、纹波、铜损和温升",
    "C": "核对有效容量、耐压、ESR、纹波电流和断电保持",
    "R": "核对脉冲功率、损耗、阻尼和温升",
    "D": "核对反压、反向恢复、浪涌和温升",
}
SWITCH_CHECKS = "核对开关脉冲、耐压、死区、保护路径、损耗和温升"


def _digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _inputs(table, cases, params):
    """Use both ends of the installed test fixtures, never just the drawing's nominal bank."""
    from .circuit_topology import recognize, storage_capacitor
    comp = (table.get("simulation") or {}).get("components", {})
    storage = storage_capacitor(table)
    # A bank that is not one capacitor across a port (a cell of a series stack, no DC return) supplies
    # no capacitance: the storage requirement is refused with that reason, never fed one cell's value.
    if storage and recognize(table).get("storage_issue"):
        storage = None
    values = set()
    if storage:
        for case in cases:
            patch = case.values.get("fixtures", {}).get(storage, {})
            value = patch.get("value", comp.get(storage, {}).get("value"))
            if value is not None:
                values.add(spice.number(value, storage))
    params = dict(params)
    issues = []
    if values:
        bounds = [min(values), max(values)]
        requested = params.get("storage_capacitance")
        if requested is None:
            params["storage_capacitance"] = bounds if len(values) > 1 else bounds[0]
        else:
            ends = requested if isinstance(requested, (list, tuple)) else [requested]
            if not ends or any(type(v) not in (float, int) or not math.isfinite(v) or v <= 0 for v in ends):
                raise ValueError("storage_capacitance 请填写正数或两个容量端点")
            if min(ends) > bounds[0] or max(ends) < bounds[1]:
                raise ValueError("储能容量范围未覆盖实际工况，请核对 storage_capacitance")
    # The installed carrier is not passed on as if the caller had given it: each stage reads its own
    # (sizing.design, frequency_source "circuit"), and params.fs stays what the caller wrote ("params").
    outputs = (table.get("closed_loop") or {}).get("outputs", {})
    rates = {spice.number(comp[ref]["frequency"], ref) for out in outputs.values()
             if out.get("modulation", "pwm") == "pwm"
             for ref in out.get("switches", []) + out.get("complement", [])
             if comp.get(ref, {}).get("frequency") is not None}
    given = params.get("fs")
    if len(rates) > 1 or (rates and given is not None and given != next(iter(rates))):
        issues.append("各级或估算与实装开关频率不同，按实际桥臂复核每一级的电感、电容。")
    return params, issues


def _window(kind, case, signal, at, after, direction):
    left = max(0., at - BEFORE)
    return {"case": case, "signal": signal, "edge": direction, "at_s": at,
            "window_s": [left, at + max(AFTER[kind], after)],
            "start_by_s": max(0., left - model_compare.MIN_LEAD_S)}


def risk_plan(table, spec, cases, execution):
    """Schedule against compiled stimuli. Unresolved physical transitions stay visible."""
    rows = {k: {"id": k, "title": title, "check": check, "events": [], "missing": [],
                "status": quick_sizing.PENDING} for k, (title, check) in RISKS.items()}
    rows["mode"]["references"] = []
    rows["mode"]["missing"].append("未定位实际控制切换沿。")
    bench = table.get("bench") or {}
    actual = {x["case"]: x["facts"] for x in execution["cases"]}
    inds = {x["id"]: x for x in spec["indicators"]}
    storage_signals = {"storage_voltage"}
    if probe := (bench.get("probes") or {}).get("storage_voltage"):
        storage_signals.add(probe)
    has_charge = any(i["quantity"] == "charge_time" for i in inds.values())
    if has_charge:
        rows["startup"]["check"] += "本轮仅在含充电时间指标的工况核对启动。"
    for case in cases:
        facts = actual.get(case.id, {})
        items = [inds[i] for i in case.indicators]
        if not has_charge or any(i["quantity"] == "charge_time" for i in items):
            row = rows["startup"]
            if case.id not in actual:
                row["missing"].append(f"{case.id} 缺少实际网表")
            else:
                row["events"].append(_window("startup", case.id, "t=0", 0., 0., "initial"))
                # Keep every fixture transition. A contact and an enable may be on different nets.
                for ref in sorted(set(bench.get("fixtures", [])) | set(case.values.get("fixtures", {}))):
                    for key in (f"switch.{ref}", f"source.{ref}"):
                        for direction in ("rising", "falling"):
                            for at in facts.get(f"{key}.{direction}_s", []):
                                row["events"].append(_window("startup", case.id, key, at, 0., direction))
        for action, kind, direction in (("input_off", "loss", "falling"), ("input_on", "return", "rising")):
            expected = [x for x in case.values.get("events", []) if x["kind"] == action]
            limits = [i["max"] for i in items if i.get("after") == action and i["quantity"] == "recovery_time"
                      and i.get("max") is not None]
            if not expected and not limits:
                continue
            ref = bench.get("input_switch")
            key = f"switch.{ref}" if ref else f"source.{bench.get('input')}"
            times = facts.get(f"{key}.{direction}_s", [])
            if not times or len(times) != len(expected) or any(
                    not math.isclose(x["at"], y, abs_tol=1e-12) for x, y in zip(expected, times)):
                rows[kind]["missing"].append(f"{case.id} {action} 与实际 {key} 边沿未对齐")
            for at in times:
                rows[kind]["events"].append(_window(kind, case.id, key, at, max(limits, default=0.), direction))
        # Preserve the actual crossing definition for every load, never invent a fixed timestamp.
        seen = set()
        for item in items:
            start, end = item.get("start"), item.get("end")
            if (not isinstance(start, dict) or not isinstance(end, dict)
                    or start.get("signal") not in storage_signals or end.get("signal") not in storage_signals):
                continue
            key = _digest([start, end])
            if key not in seen:
                seen.add(key)
                rows["mode"]["references"].append({"case": case.id, "start": start, "end": end,
                                                   "signal": "storage_voltage"})
        loads = [e for e in case.values.get("events", []) if e["kind"] == "load"]
        if loads:
            expected = set()
            current = case.values.get("output_current")
            for e in loads:
                target = e.get("output_current")
                if current is not None and target is not None and current != target:
                    expected.add("rising" if target > current else "falling")
                current = target
            for direction in ("rising", "falling"):
                times = facts.get(f"load.{direction}_s", [])
                if not times and direction in expected:
                    edge = "上升" if direction == "rising" else "下降"
                    rows["protection"]["missing"].append(f"{case.id} 未见负载{edge}沿")
                # In a periodic test the first pair is diagnostic only. Keep the full sequence in execution.
                for at in times[:1] if case.values.get("cycle") else times:
                    rows["protection"]["events"].append(_window("protection", case.id, "load", at, 0., direction))
    # Reuse the compiled edge, with each risk's own diagnostic width. Never promote a
    # stimulus or an efficiency window to evidence of a controller transition.
    for kind in ("startup", "loss", "return"):
        for e in rows[kind]["events"]:
            rows["protection"]["events"].append(
                _window("protection", e["case"], e["signal"], e["at_s"], 0., e["edge"]))
    for kind in ("loss", "return", "protection"):
        for e in rows[kind]["events"]:
            if kind == "protection" and (e["signal"] != "load" or e["edge"] != "rising"):
                continue
            rows["mode"]["events"].append(
                _window("mode", e["case"], e["signal"], e["at_s"], 0., e["edge"]))
    order = {case.id: i for i, case in enumerate(cases)}
    for row in rows.values():
        row["events"].sort(key=lambda e: (order[e["case"]], e.get("at_s", 0.)))
        if not row["events"]:
            row["missing"].append("缺少可核对的动作或工况。若不适用，请独立复审时注明理由。")
    return list(rows.values())


def _installed(table):
    bench = table.get("bench") or {}
    fixtures = set(bench.get("fixtures", [])) | {bench.get("input"), bench.get("input_switch")}
    load = bench.get("load")
    fixtures.update(load if isinstance(load, list) else [load])
    comp = (table.get("simulation") or {}).get("components", {})
    parts = table.get("parts") or {}
    rows = []
    for el in table.get("elements", []):
        ref, kind = el["id"], el["kind"]
        cfg = comp.get(ref, {})
        if kind in ("V", "I") or not cfg:
            continue
        role = "储能组" if ref == bench.get("storage") else "台架" if ref in fixtures else "电路"
        why = PART_CHECKS.get(kind, SWITCH_CHECKS if kind in spice.PWM_SWITCHES else "核对额定值、模型和工况")
        if role == "台架":
            why = "仅作台架激励或负载，不计入成品"
        rows.append({"ref": ref, "kind": kind, "role": role, "settings": cfg,
                     "part": (parts.get("devices") or {}).get(ref) or (parts.get("inductors") or {}).get(ref),
                     "advice": "不计入" if role == "台架" else "暂缓", "reason": why})
    return rows


def _bindings(table):
    loop = table.get("closed_loop") or {}
    protection = loop.get("protection") or []
    comp = (table.get("simulation") or {}).get("components", {})
    return {"outputs": loop.get("outputs", {}),
            "protection": [protection] if isinstance(protection, dict) else protection,
            "probes": (table.get("bench") or {}).get("probes", {}),
            "initial": {k: v["initial"] for k, v in comp.items() if "initial" in v}}


def _text(x):
    return str(x).replace("|", r"\|").replace("\n", " ").replace("\r", " ").replace("<", "&lt;")


def _event_text(item):
    if "window_s" not in item:
        labels = {"rising": "上穿", "falling": "下穿"}
        return " → ".join(f"{x['signal']} {labels[x['edge']]} {x['level']} V" for x in (item["start"], item["end"]))
    lo, hi = item["window_s"]
    direction = {"initial": "上电", "rising": "上升", "falling": "下降"}[item["edge"]]
    lead = item["start_by_s"]
    history = f"最迟从 {lead:.9g} s 接续" if lead else "从零启动"
    return f"{item['signal']} {direction} {item['at_s']:.9g} s，{history}，读 {lo:.9g}～{hi:.9g} s"


def _refused(reason):
    """The theory part of a draft whose circuit the formulas do not cover: nothing computed, reason kept."""
    return {"format": "circuit-drawer.quick-sizing/1", "basis": "理论估算", "status": "未计算", "refused": reason,
            "topologies": [], "stages": [], "storage": {}, "bom": [], "voltage_v": None, "devices": [],
            "pending": [], "circuit": None}


def _refused_page(theory):
    return ("# 快速选型　未计算\n\n" + _text(theory["refused"]) +
            "\n\n计算由模型给出后，工具再核对接线、应力和仿真。\n")


def _stretch_text(row):
    a, b = row["window_s"]
    text = f"{a:.6g}–{b:.6g} s"
    if "periods" in row:
        return text + f"，{row['periods']:.3g} 个周期（{row['frequency_hz']:g} Hz）"
    return text


def _readings_lines(data):
    lines = ["## 二、本版仿真读数", ""]
    if data.get("estimates"):
        lines += [_text("按实装电感推算（计算书工作点，连续导通，未仿真）：" + "；".join(
            f"{e['element']} {e['installed_h'] * 1e6:.3g} µH，设计纹波 {e['design_ripple_a']:.3g} A，"
            f"推算 {e['installed_ripple_a']:.3g} A（{e['ratio']:.3g} 倍）"
            + ("，开关频率是假设值" if e.get("assumed_fs") else "") for e in data["estimates"]) + "。"), ""]
    if data["status"] != "current":
        lines += [_text(data["note"]), ""]
        if len(data.get("notes", [])) > initial_readings.NAMED_NOTES:      # the rest of them
            lines += [f"{n}、{_text(x)}  " for n, x in enumerate(data["notes"], 1)] + [""]
        return lines
    src = data["source"]
    lines += [f"取本版电路最近一次 {_text(src['tool'])}（{_text(src['at'])}）的记录末段：开关记录按各级自己的开关频率取末尾 "
              f"{initial_readings.SETTLE_PERIODS} 个周期，实际读到的时间段和周期数列在表中。"
              "记录的电气身份、网表签名和波形摘要已与本版核对。只作诊断，不是验收读数。", ""]
    lines += ["|工况|量|读数段|均值|最小|最大|峰峰|计算书设计纹波|按实装电感推算|", "|---|---|---|---|---|---|---|---|---|"]
    for row in data["rows"]:
        unit = row["unit"]
        cells = [row["case"] or "单次仿真", f"{row['label']}（{row['probe']}）", _stretch_text(row),
                 f"{row['mean']:.4g} {unit}", f"{row['min']:.4g} {unit}", f"{row['max']:.4g} {unit}",
                 f"{row['pp']:.4g} {unit}" if "pp" in row else "未按纹波读",
                 f"{row['design_ripple_a']:.3g} A" if "design_ripple_a" in row else "",
                 f"{row['installed_ripple_a']:.3g} A" if "installed_ripple_a" in row else ""]
        lines.append("|" + "|".join(_text(c) for c in cells) + "|")
    lines.append("")
    lines += [f"{n}、{_text(x)}  " for n, x in enumerate(data["hints"] + data["notes"], 1)]
    return lines + [""]


def _page(r):
    quick = r["theory"]
    lines = ["# 工程初设草稿", "", f"候选 `{_text(r['candidate_id'])}`　初设版本 `{r['revision']}`", "",
             "未运行新仿真。理论估算的误差未校准。只引用本版已有记录作局部诊断。"
             "独立复审待完成，不作验收或采购依据。", ""]
    if quick.get("refused"):
        lines += ["## 一、计算依据和实际工程", "", "理论选型　未计算。" + _text(quick["refused"]) +
                  "　实际接线、控制和工况见[复核输入](input.json)。", ""]
    else:
        circuit = quick.get("circuit") or {}
        lines += ["## 一、计算依据和实际工程", "", "理论选型　" + " → ".join(quick["topologies"]) +
                  f"　{quick['status']}。计算和假设见[计算书](sizing.md)，实际接线、控制和工况见[复核输入](input.json)。", ""]
        if circuit:
            lines += [f"实际电路　指纹 {circuit['fingerprint'][:12]}　{_text(circuit['text'])}", ""]
    if q := quick["storage"].get("charge"):
        lines += [f"最大容量 {quick['storage']['cap_max_f']:g} F，所需平均电流 {q['min_current_a']:.4g} A，"
                  f"理想 1 A 充电 {q['seconds_at_1a']:.4g} s。稳入时间待验证。", ""]
    if h := quick["storage"].get("hold"):
        value = f"{h['seconds']:.4g} s，须核对失电初态和恢复时刻" if h["seconds"] is not None else h.get("pending", h["source"])
        lines += [f"最小容量 {quick['storage']['cap_min_f']:g} F，保持预算　{_text(value)}", ""]
    lines += [f"{n}、{_text(issue)}  " for n, issue in enumerate(r["issues"], 1)]
    comp = r["comparison"]
    lines += ["", "### 功率级与同类元件对照", "",
              f"功率开关（含直接使能，排除台架）　理论 {comp['switches']['theory']} 只，"
              f"实装 {comp['switches']['installed']} 只。", ""]
    for stage in comp["stages"]:
        mark = f"对应理论第 {stage['theory'] + 1} 级" if stage["theory"] is not None else "无理论值"
        lines.append(_text(f"{stage['role']}　{stage['inductor']}　{'、'.join(stage['switches'])}　"
                           f"{stage['name']}　{mark}") + "  ")
    if comp["values"]:
        lines += ["", "下表按接线确定的角色比较，同一母线上直接跨接的电容取并联总和。比值只作提示，"
                  "有意改值、断续导通或并联器件都可能使比值偏离 1。", "",
                  "|位号|实装|理论参考|理论值|实装 / 理论|", "|---|---|---|---|---|"]
        for v in comp["values"]:
            lines.append("|" + "|".join(_text(x) for x in (v["ref"], v["installed_text"],
                         f"第 {v['stage']} 级 {v['name']}", v["theory_text"], f"{v['ratio']:.3g}")) + "|")
    binding = r["bindings"]
    gates = set()
    lines += ["", "### 控制、观测和保护", ""]
    for name, output in binding["outputs"].items():
        high = "、".join(output.get("switches", []))
        low = "、".join(output.get("complement", []))
        mode = output.get("modulation", "pwm")
        if mode == "gate":
            gates.update(output.get("switches", []))
        text = f"{name}　{mode} → {high}"
        if low:
            text += f"，互补 {low}，死区 {output.get('dead_time', '待核')} s"
        lines.append(_text(text) + "  ")
    for p in binding["protection"]:
        sense = p.get("sense", [])
        how = "" if len(sense) < 2 else "任一路" if p.get("combine") == "any" else "之和"
        lines.append(_text(f"{p.get('name', '保护')}　{'、'.join(sense)}{how}，动作阈值 {p.get('trip')}，"
                           f"作用于 {'、'.join(p.get('outputs', []))}") + "  ")
    for title, key in (("测点", "probes"), ("图上初值（台架可能改写）", "initial")):
        if binding[key]:
            lines += ["", title + "　" + "、".join(_text(f"{k}={v}") for k, v in binding[key].items())]
    lines += [""] + _readings_lines(r["readings"])
    lines += ["## 三、五类风险", "", "时刻取自生成的激励网表。静态时序不能证明电路响应。"
              "每个窗口从零起算或从本版已核实的前史接续。", ""]
    for row in r["risks"]:
        lines += [f"### {row['title']}　{row['status']}", "", row["check"], ""]
        if row["id"] == "mode":
            lines += ["仅列与断电、复电或升载同时的候选触发。控制器响应须单独核实。", ""]
        for v in row["events"]:
            lines.append(f"{_text(v['case'])}　{_text(_event_text(v))}　{_text(v['note'])}  ")
        for v in row.get("references", []):
            lines.append(f"参考区间（不计切换）　{_text(v['case'])}　{_text(_event_text(v))}　{_text(v['note'])}  ")
        lines.extend(_text(x) + "  " for x in row["missing"])
        lines.append("")
    lines += ["十周期等多周期慢漂移、稳入、保持和全负载效率留给设计验证。首尾抽查可能漏掉中间的极值。", "",
              "## 四、实装和采购限制", "", "以工程位号为准。计算书中的理论用量只用于估算。", "",
              "|位号|所属|工程参数或型号|采购|需复核|", "|---|---|---|---|---|"]
    for p in r["parts"]:
        cfg, part = p["settings"], p["part"]
        detail = [p["kind"], cfg.get("value"), part.get("core") if isinstance(part, dict) else part]
        if p["ref"] in gates:
            detail.append("直接使能")
        elif "frequency" in cfg and p["role"] != "台架":
            detail.append(f"{spice.number(cfg['frequency'], p['ref']):g} Hz")
        if "series_resistance" in cfg:
            detail.append(f"串阻 {spice.number(cfg['series_resistance'], p['ref']):.6g} Ω")
        if p["role"] == "储能组" and "cap_max_f" in quick["storage"]:
            store = quick["storage"]
            detail.append(f"计算范围 {store['cap_min_f']:g}～{store['cap_max_f']:g} F")
        lines.append("|" + "|".join(_text(x) for x in (p["ref"], p["role"],
                     " ".join(str(v) for v in detail if v is not None), p["advice"], p["reason"])) + "|")
    lines += ["", "## 五、交独立复审", "", "请按本页版本和[检查明细](initial.json)复核拓扑、控制极性、启动供电、"
              "死区、采样和保护。按位号说明未解决的风险。更换候选、参数、指标或证据后重新出稿。"
              "正式流程保留 design_review 和三次确认。"]
    return "\n".join(lines) + "\n"


def preview(ws, candidate_id, candidate, spec, topology, params, target: Path):
    from . import initial_comparison, initial_windows
    table = candidate.table
    loop = table.get("closed_loop") or {}
    if isinstance(loop.get("control"), str):
        from .closed_loop import _table
        ws._path(candidate.base_dir / loop["control"])
        loop["control"] = _table(loop["control"], candidate.base_dir)
    cases = design_spec.cases(spec)
    params, issues = _inputs(table, cases, params)
    layout = Layout.from_dict(table)
    try:
        plan = sizing.design(spec, topology, params, layout, quick=True)
        theory = quick_sizing.calculate(plan, spec, params)
    except sizing.SizingError as exc:
        # The rest of the draft does not depend on a formula; the theory part says why it is empty.
        theory = _refused(str(exc))
        issues.append(f"理论计算未做：{exc}")
    parts = _installed(table)
    comparison, concerns = initial_comparison.compare(table, theory, parts)
    issues.extend(concerns)
    readings = initial_readings.collect(ws, candidate, table, theory, comparison["stages"], spec, cases, candidate_id)
    readings["estimates"] = initial_readings.estimates(table, theory, comparison["stages"])
    # A reading of this circuit outranks the estimate for the same inductor.
    read = {r["element"] for r in readings["rows"] if r.get("steady")}
    issues.extend(e["hint"] for e in readings["estimates"] if e.get("hint") and e["element"] not in read)
    issues.extend(readings["hints"])
    if readings["status"] != "current":
        issues.append(readings["note"])
    checks = run_budget.in_workspace(ws.output_dir, design_flow.review, table, spec, base_dir=candidate.base_dir)
    execution = plan_verification.verify(table, spec, candidate.profile, candidate.base_dir)
    issues.extend(execution["issues"])
    if not table.get("bench"):
        issues.append("缺少试验台 bench，无法核实工况。")
    if not loop.get("outputs"):
        issues.append("未核对闭环控制与门极绑定。")
    if not loop.get("protection"):
        issues.append("未见单独声明的保护，须核对控制器内的保护路径和观测点。")
    issues.extend(row["concern"] for row in checks if row.get("flag"))
    risks = risk_plan(table, spec, cases, execution)
    initial_windows.inspect(ws, candidate_id, layout, spec, cases, risks)
    snapshot = {"table": layout.to_dict(), "candidate_id": candidate_id, "profile": candidate.profile,
                "spec": spec, "params": params, "topology": topology}
    result = {"format": "circuit-drawer.engineering-initial/1", "candidate_id": candidate_id,
              "input_sha256": _digest(snapshot), "theory": theory, "execution": execution,
              "checks": checks, "issues": issues, "risks": risks, "parts": parts, "comparison": comparison,
              "readings": readings,
              "bindings": _bindings(table),
              "review": "待独立复审", "procurement": "暂缓", "long_term": quick_sizing.PENDING}
    result["revision"] = _digest(result)
    page = _page(result)
    target.mkdir(parents=True, exist_ok=False)
    for filename, data in (("input.json", snapshot), ("initial.json", result)):
        (target / filename).write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                                       encoding="utf-8")
    (target / "initial.md").write_text(page, encoding="utf-8")
    (target / "sizing.md").write_text(_refused_page(theory) if theory.get("refused") else quick_sizing._page(theory),
                                      encoding="utf-8")
    return {**{k: result[k] for k in ("format", "revision", "candidate_id", "review", "procurement", "long_term")},
            "page": str(target / "initial.md"), "data": str(target / "initial.json"),
            "input": str(target / "input.json"), "sizing": str(target / "sizing.md"),
            "issues": issues, "risks": [{"id": row["id"], "title": row["title"], "status": row["status"],
                                         "missing": row["missing"],
                                         "planned": len(row["events"]),
                                         "references": len(row.get("references", [])),
                                         "references_located": sum("location" in e for e in row.get("references", [])),
                                         "located": sum("location" in event for event in row["events"]),
                                         "observed": sum("reading" in event for event in row["events"])}
                                        for row in risks],
            "theory": {"status": theory["status"], "refused": theory.get("refused"),
                       "circuit": (theory.get("circuit") or {}).get("text")},
            "readings": {"status": readings["status"], "rows": len(readings["rows"]), "hints": readings["hints"],
                         "estimates": [e.get("hint") or f"{e['element']} {e['ratio']:.3g} 倍" for e in readings["estimates"]],
                         **({"note": readings["note"]} if "note" in readings else {})},
            "next": "将本版初设和复核输入交独立评审。待验证项按实际沿补测，未复核的器件暂缓采购。"}
