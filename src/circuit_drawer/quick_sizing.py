"""Offline sizing sheet. No simulation, scoring, controller edits or purchasing decisions."""
from __future__ import annotations

import json
import math
import re
from hashlib import sha256
from pathlib import Path

from . import parts, sizing

# Device counts assume non-synchronous buck/boost, a four-switch cell or a two-level bridge.
SWITCHES = {"buck": 1, "boost": 1, "buck_boost": 4, "boost_pfc": 1,
            "totem_pole_pfc": 4, "inverter3": 6}
CANDIDATES = 3  # limit the first page, not the contents of the parts library
# Project rule 3 sets a 5 % floor for the static screen. Pulses and ringing stay pending.
VOLTAGE_MARGIN = 0.05
# Positive margin needs a calibrated error table (roadmap 4.6.3).
OVER, PENDING = "超线", "待验证"
# Only absorb floating point error in theoretical comparisons, never an engineering margin.
ROUNDING_RTOL = 1e-12


def _exceeds(value, limit):
    return value > limit and not math.isclose(value, limit, rel_tol=ROUNDING_RTOL)


def _power_at_loss(spec, req):
    """Only use a single, unambiguous outage with a known constant-current load."""
    if not spec:
        if req.get("power"):
            return req["power"], "假设保持段以给定功率供电"
        if req.get("vin") and req.get("output_current"):
            return req["vin"] * req["output_current"], "按母线电压与给定负载电流估算"
        return None, "缺少保持功率"
    holds = [i for i in spec["indicators"] if i["quantity"] == "holdup_time"]
    if len(holds) != 1:
        return None, "须单独核对保持工况"
    cond = spec.get("conditions", {}).get(holds[0].get("condition"), {})
    events = cond.get("events") or []
    outages = [e["at"] for e in events if e["kind"] == "input_off"]
    if len(outages) != 1 or holds[0].get("after", "input_off") != "input_off":
        return None, "未识别唯一的断电沿"
    t = outages[0]
    current = cond.get("output_current")
    duration = holds[0].get("min", 0) + holds[0].get("recovery", 0)
    for ev in sorted(events, key=lambda e: e["at"]):
        if ev["kind"] == "input_on" and t <= ev["at"] < t + duration:
            return None, "保持段内输入恢复，须单独复核"
        if ev["kind"] != "load":
            continue
        if ev["at"] < t:
            current = ev.get("output_current")
        elif ev["at"] <= t + duration:
            return None, "保持段内负载改变，须按时段积分"
    bus = (spec["output"].get("voltage") or {}).get("nominal")
    if (not isinstance(current, (float, int)) or current <= 0 or not bus or
            (spec["output"].get("load") or {}).get("kind") not in (None, "unspecified")):
        return None, "缺少唯一的母线电压或断电负载"
    return bus * current, f"按 {t:g} s 断电时的 {bus:g} V × {current:g} A 恒流负载估算"


def _storage(stage, spec, params):
    req = stage["requirements"]
    if "storage_min" not in req:
        return {}
    bank = req.get("storage_capacitance")
    if bank is None:
        return {"pending": "缺少储能容量 storage_capacitance，补充单值或上下限后再算充电与保持。"}
    lo, hi = sorted(bank) if isinstance(bank, (list, tuple)) else (bank, bank)
    result = {"cap_min_f": lo, "cap_max_f": hi}
    vmin, vmax = req["storage_min"], req["storage_max"]
    if req.get("charge_time"):
        v0, v1, t = req["charge_from"], req["charge_level"], req["charge_time"]
        conditions = (spec or {}).get("conditions", {})
        limits = {(conditions.get(i.get("condition"), {}).get("storage_voltage"), i.get("level"), i.get("max"))
                  for i in (spec or {}).get("indicators", []) if i["quantity"] == "charge_time"}
        if len(limits) > 1:
            result["pending"] = "充电条件不同，须分开计算。"
        elif not v0 < v1 <= vmax:
            result["pending"] = "请核对充电起点、目标和电压上限。"
        else:
            coulombs = hi * (v1 - v0)
            limit_a = req.get("charge_current_max")
            # An average above the peak limit cannot be met by any waveform: that is the
            # only case a formula alone may call over the line.
            result["charge"] = {"min_current_a": coulombs / t, "seconds_at_1a": coulombs,
                                "seconds_at_1a_min_f": lo * (v1 - v0),
                                "from_v": v0, "to_v": v1, "limit_s": t, "limit_a": limit_a,
                                "verdict": OVER if limit_a and _exceeds(coulombs / t, limit_a) else PENDING}
    if req.get("holdup_time"):
        # A condition's storage_voltage is a t=0 value. Do not silently replace
        # the voltage at loss with this value, the charge target or the bank rating.
        start = params.get("holdup_start")
        power, source = _power_at_loss(spec, req)
        h = result["hold"] = {"seconds": None, "limit_s": req["holdup_time"], "verdict": PENDING,
                              "power_w": power, "source": source}
        if start is None or not vmin < start <= vmax:
            h["pending"] = f"需给出断电时储能电压 holdup_start，范围 ({vmin:g}, {vmax:g}] V。"
        elif power:
            energy = lo * (start**2 - vmin**2) / 2
            h.update(energy_j=energy, seconds=energy * sizing.STORAGE_EFFICIENCY / power,
                     seconds_lossless=energy / power,
                     efficiency=sizing.STORAGE_EFFICIENCY, start_v=start, end_v=vmin)
            # A constant-current load can draw less power at the allowed lower bus voltage.
            # Keep the nominal estimate separate from the most optimistic lossless bound.
            floor_power = power
            if spec:
                hold = next(i for i in spec["indicators"] if i["quantity"] == "holdup_time")
                h["bus_min_v"] = hold["target"] - hold["tolerance"]
                floor_power = power / spec["output"]["voltage"]["nominal"] * h["bus_min_v"]
            if floor_power > 0:
                h["seconds_upper_bound"] = energy / floor_power
                if _exceeds(h["limit_s"], h["seconds_upper_bound"]):
                    h["verdict"] = OVER
    return result


def _bom(stages, circuit=None):
    """Theory rows. With a circuit, switch and diode counts are the installed ones of that stage."""
    rows = []
    actual = {s["theory"]: s for s in (circuit or {}).get("stages", []) if s["theory"] is not None}
    for i, stage in enumerate(stages, 1):
        topology = stage["topology"]
        installed = actual.get(i - 1)
        for item in stage["items"]:
            role = item["role"]
            if role not in sizing.SIZED_ROLES:
                continue
            rows.append({"stage": i, "role": role, "name": item["name"], "spec": _unit(item["text"]),
                         "qty": 3 if role in ("filter_inductor", "filter_capacitor") else 1})
        if installed:
            rows.append({"stage": i, "role": "switch", "name": "功率开关", "qty": len(installed["switches"]),
                         "spec": f"实装 {'、'.join(installed['switches'])}，核对耐压、脉冲与热"})
            if installed["diodes"]:
                rows.append({"stage": i, "role": "diode", "name": "二极管", "qty": len(installed["diodes"]),
                             "spec": f"实装 {'、'.join(installed['diodes'])}，核对反压、电流与恢复"})
        else:
            rows.append({"stage": i, "role": "switch", "name": "功率开关", "spec": "核对耐压、脉冲与热",
                         "qty": SWITCHES[topology]})
        req = stage["requirements"]
        if topology == "buck_boost" and "storage_min" in req:
            bank = req.get("storage_capacitance")
            if isinstance(bank, (list, tuple)):
                capacity = f"{min(bank):g}～{max(bank):g} F"
            else:
                capacity = f"{bank:g} F" if bank is not None else "容量待定"
            rows.extend([
                {"stage": i, "role": "storage_capacitance", "name": "储能电容组", "qty": 1,
                 "spec": f"{capacity}，工作上限 {req['storage_max']:g} V，额定耐压与均压待核"},
                {"stage": i, "role": "driver", "name": "半桥驱动", "spec": "核对启动供电、死区和欠压关断", "qty": 2},
                {"stage": i, "role": "isolation", "name": "输入关断与防反灌", "spec": "预留，核对压降和关断方向", "qty": 1},
            ])
        if installed:
            continue
        if topology in ("buck", "boost", "boost_pfc"):
            rows.append({"stage": i, "role": "diode", "name": "续流或整流二极管",
                         "spec": "核对反压与电流", "qty": 1})
        if topology == "boost_pfc":
            # The boost PFC template rectifies the line with a four-diode bridge ahead of the boost cell.
            rows.append({"stage": i, "role": "rectifier", "name": "输入整流桥（4 只二极管）",
                         "spec": "核对工频峰值反压、浪涌与热", "qty": 1})
    return rows


def _devices(stages):
    # This is a shortlist by static voltage only. No simulation means no pulse/thermal checks.
    volts = []
    for stage in stages:
        for k, v in stage["requirements"].items():
            if k in ("vin", "vin_min", "vin_max", "vout", "vout_min", "vout_max", "storage_max") and v:
                volts.append(v)
        if "vbus" in stage["values"]:
            volts.append(stage["values"]["vbus"])
    if not volts:
        return None, []
    ceiling = max(volts)
    candidates = []
    for name, raw in parts.library("mosfet").items():
        item = parts.summary(name, raw)
        rating = item.get("vds_max_v")
        if not rating or _exceeds(ceiling * (1 + VOLTAGE_MARGIN), rating) or not item.get("sha256"):
            continue
        entry = next((e for e in raw["params"]["vds_max"] if e.get("value") == rating and e.get("page")), None)
        if entry:
            candidates.append({"part": name, "vds_v": rating, "page": entry["page"],
                               "datasheet_sha256": item["sha256"], "datasheet": item.get("datasheet")})
    return ceiling, sorted(candidates, key=lambda d: (d["vds_v"], d["part"]))[:CANDIDATES]


def _storage_rows(data):
    if not data:
        return []
    rows = []
    if data.get("pending"):
        rows.append(data["pending"])
    if data.get("cap_min_f") != data.get("cap_max_f"):
        rows.append(f"储能电容按 {data['cap_min_f']:g}～{data['cap_max_f']:g} F 计算。"
                    "按最大容量估算充电时间，按最小容量估算保持时间。")
    if "charge" in data:
        c = data["charge"]
        v0, v1 = c["from_v"], c["to_v"]
        rows.append(f"充电电流下限 Cₘₐₓ ΔV / t = {data['cap_max_f']:g} × ({v1:g} − {v0:g}) / "
                    f"{c['limit_s']:g} ≈ **{c['min_current_a']:.4g} A**。"
                    f"以 1 A 为换算示例，理想恒流需 **{c['seconds_at_1a']:.4g} s**，未计恒压尾段和稳定进入时间。")
        if c["limit_a"]:
            warning = ("**超线**。所需平均电流已超过峰值上限，无法在给定时间内充到目标电压。"
                       if c["verdict"] == OVER else "平均电流不能替代瞬时峰值检查。")
            rows.append(f"充电电流上限 {c['limit_a']:g} A。{warning}")
        if data["cap_min_f"] < data["cap_max_f"]:
            rows.append(f"容量降至 {data['cap_min_f']:g} F 时，同样按 1 A 恒流估算需 "
                        f"{c['seconds_at_1a_min_f']:.4g} s。")
    if "hold" in data:
        h = data["hold"]
        rows.append(f"保持要求 {h['limit_s']:g} s。{h['source']}。" + h.get("pending", ""))
        if h["seconds"] is not None:
            rows.append(f"假设断电时已充至 {h['start_v']:g} V，保持能量 E = {data['cap_min_f']:g} × ({h['start_v']:g}² − {h['end_v']:g}²) / 2"
                        f" = {h['energy_j']:.5g} J。假设效率 {h['efficiency']:.0%}，"
                        f"t ≈ ηE / {h['power_w']:g} W = **{h['seconds']:.4g} s**。"
                        f"与限值相差 {h['seconds'] - h['limit_s']:+.3f} s，未扣除恢复段消耗。")
            if "seconds_upper_bound" in h:
                load = f"母线取允许下限 {h['bus_min_v']:g} V" if "bus_min_v" in h else f"负载取 {h['power_w']:g} W"
                rows.append(f"{load}，不计损耗时最多保持 {h['seconds_upper_bound']:.4g} s。"
                            + ("**超线**，即使按这一上界也达不到要求。" if h["verdict"] == OVER else "仍待验证。"))
    return rows


def _unit(text):
    return re.sub(r"(?<=\d)([munpMk]?(?:Hz|F|H|V))$", lambda m: " " + m[1].replace("u", "µ"), text)


def _circuit_rows(circuit):
    if not circuit:
        return ["按需求推荐的拓扑，未核对任何电路接线。已有电路时请传 candidate_id，按实际接线核对。", ""]
    rows = [f"实际电路　指纹 {circuit['fingerprint'][:12]}　{circuit['text']}。", ""]
    for s in circuit["stages"]:
        if s["theory"] is None:
            rows += [f"未计算　{s['role']} {s['name']}（{'、'.join(s['inductors'] + s['switches'])}）："
                     "指标表没有这一级的要求，请由模型给出计算。", ""]
    if circuit["notes"]:
        rows += ["；".join(circuit["notes"]) + "。", ""]
    return rows


def _page(result):
    lines = ["# 快速选型　" + " → ".join(s["name"] for s in result["stages"]), "",
             f"**理论估算 · {result['status']}**　版本 {result['revision'][:12]}　未仿真，暂不据此下单。", ""]
    lines += _circuit_rows(result.get("circuit"))
    for i, stage in enumerate(result["stages"], 1):
        lines += [f"## {i}　{stage['name']}", "", "| 参数 | 首选值 | 计算式与条件 |", "|---|---:|---|"]
        for item in stage["items"]:
            lines.append(f"| {item['name']} | {_unit(item['text'])} | {item['formula']}，{item['basis']} |")
        lines += [""]
        if stage["assumptions"]:
            lines += ["　".join(stage["assumptions"]), ""]
    for i, row in enumerate(_storage_rows(result["storage"]), 1):
        lines += [f"{i}、{row}", ""]
    lines += ["## 初步用料表", "", "| 级 | 项目 | 数量 | 规格或待核项 |", "|---|---|---:|---|"]
    for row in result["bom"]:
        lines.append(f"| {row['stage']} | {row['name']} | {row['qty']} | {row['spec']} |")
    count = ("开关和二极管按实装位号计数" if result.get("circuit")
             else "单开关 Buck、Boost 按非同步结构计数")
    lines += ["", f"电感和电容按所需总值计，每项为一组，可由多只并联或串联组成。{count}，驱动、保护和采样待细化。", ""]
    if result["devices"]:
        items = [f"{d['part']}（{d['vds_v']:g} V，手册第 {d['page']} 页）" for d in result["devices"]]
        lines += [f"最高端电压为 {result['voltage_v']:g} V，初筛要求静态耐压至少高出 {VOLTAGE_MARGIN:.0%}。按耐压排序。"
                  + "、".join(items)+"。", ""]
    else:
        lines += ["功率开关待选型。库中缺少满足电压要求且来源可追溯的候选。", ""]
    lines += ["## 待验证", ""]
    lines.extend(f"{i}、{note}\n" for i, note in enumerate(result["pending"], 1))
    return "\n".join(lines)


def calculate(plan: dict, spec: dict | None, params: dict) -> dict:
    """The same theory and parts shortlist for both the sizing page and the engineering draft."""
    stages = plan["stages"]
    volts, devices = _devices(stages)
    storage = _storage(stages[0], spec, params)
    over = any(part.get("verdict") == OVER for part in (storage.get("charge", {}), storage.get("hold", {})))
    result = {"format": "circuit-drawer.quick-sizing/1", "basis": "理论估算", "status": OVER if over else PENDING,
              "topologies": plan["topologies"],
              "stages": [{k: stage[k] for k in ("name", "topology", "requirements", "items", "assumptions",
                                                "values", "design", "frequency_source") if k in stage}
                         for stage in stages],
              "storage": storage, "bom": _bom(stages, plan.get("circuit")),
              # The wiring the formulas were applied to: its fingerprint is part of the revision below.
              "circuit": plan.get("circuit"),
              "voltage_v": volts, "devices": devices,
              "pending": ["上电、断复电、模式切换、保护动作及多周期慢漂移。首周期不能代表全程。",
                          "电压过冲、脉冲电流、开关损耗、热设计、有效电容量、电感饱和及价格库存。",
                          "估算误差尚未校准。需用实际电路、仿真与实测复核。"]
              + [f"第 {i} 级负载阶跃参数不完整（load_step、step_tolerance），电容只按开关纹波估算。"
                 "断电接管和负载阶跃所需容量待核。"
                 for i, stage in enumerate(stages, 1)
                 if stage["topology"] in sizing.DC_DC and "load_step" not in stage["requirements"]]}
    payload = json.dumps([spec, params, result], ensure_ascii=False, sort_keys=True, allow_nan=False)
    result["revision"] = sha256(payload.encode()).hexdigest()
    return result


def preview(plan: dict, spec: dict | None, params: dict, target: Path) -> dict:
    """Materialise only a new sizing report. Do not write the supplied layout or any evidence."""
    result = calculate(plan, spec, params)
    result["text"] = _page(result)
    target.mkdir(parents=True, exist_ok=False)
    data, page = target / "sizing.json", target / "sizing.md"
    data.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    page.write_text(result["text"], encoding="utf-8")
    return {**result, "data": str(data), "page": str(page)}
