"""Where the loss of each inductor and transformer comes from: asked at the plan page, before anything is simulated.

An efficiency estimate needs the core loss and the AC copper loss of every magnetic part, and neither is in the
circuit: a series resistance gives the DC copper loss only.  efficiency.py lists a missing core loss after its run;
a designer who picks an inductor its maker gives no loss data for learns that at the end of the work, when changing
the part means running the table again.  This module applies the same rule to the circuit as drawn, and says how much
loss is left for the missing items once there is an estimate.

A source is one of:

1. a design of choose_parts bound to the circuit (parts.power_file, ``magnetics``) for the inductance the circuit
   has now: the core loss is worked out on the simulated current, and its series resistance holds the AC copper loss;
2. an item of the ``losses`` list, with its basis: category core for the core loss, copper for the copper loss
   (or the maker's whole loss as core, with copper 0 W saying so).

What the bound file holds counts under the same rules as in the efficiency estimate (efficiency.power_data, _extras):
an entry the estimate would refuse is no source here either.  A loss stated at the plan page counts only while the
part and every drive of the circuit are those it was worked out for (``changed``): with two stages switching at two
rates nothing here can tell which one a part sees, so any of them asks for the figure again.

Nothing here is a verdict.  A missing source leaves the efficiency undecided, as efficiency.py has it.
"""
from __future__ import annotations

import math
from pathlib import Path

from . import design_margin, design_spec, spice

ITEM = ("magnetic_loss", "磁件损耗来源")
QUESTION = ("每个电感和变压器的磁芯损耗、交流铜损从哪里来：choose_parts 选的磁芯、厂家计算器的结果，还是手册曲线？"
            "厂家不给数据的型号，效率只能报“待实测”，准备换件还是留着？")
CORE, COPPER, AC_COPPER = "磁芯损耗", "铜损", "交流铜损"
WAYS = ("用 choose_parts 选能算损耗的磁芯",
        "用厂家损耗计算器按本设计的频率、直流电流和纹波电流算一次，填进 losses（category core／copper，basis 写出处）",
        "换一个厂家给损耗数据的型号")
# choose_parts picks inductors only
TRANSFORMER_WAYS = ("用 design_magnetics 按仿真波形选磁芯和绕组，把它算出的磁芯损耗和绕组铜损填进 losses（ref 写变压器编号，basis 写报告路径）",
                    "由厂家按本设计的频率、伏秒和各绕组电流给出磁芯损耗和绕组铜损，填进 losses",
                    "换一个厂家给损耗数据的变压器")
SHOWN = 4                   # parts named in a sentence before "等"
EVEN = 1.5                  # longest to shortest switching period of a gate that skips none


def ways(rows: list[dict]) -> str:
    """How to fill the gaps, for the inductors and for the transformers among them."""
    said = []
    for name, listed, kinds in (("电感", WAYS, ("L",)), ("变压器", TRANSFORMER_WAYS, ("transformer",))):
        if refs := [r for r in rows if r["kind"] in kinds]:
            said.append(f"{name}（{_names(refs)}）三条路选一条：" + "；".join(f"（{n}）{way}" for n, way in enumerate(listed, 1)))
    return "。".join(said)


def design_lacks(design) -> list[str]:
    """What a bound inductor design needs for its core loss (parts.core_loss) and does not have."""
    from .magnetic_catalog import CORES, MATERIALS
    if not isinstance(design, dict):
        return ["设计数据"]
    lacks = [] if design.get("core") in {c.name for c in CORES} else ["磁芯型号 core"]
    lacks += [] if design.get("material") in MATERIALS else ["材料 material"]
    for key, name in (("turns", "匝数 turns"), ("inductance_h", "电感量 inductance_h"), ("temperature_c", "温度 temperature_c")):
        if not design_margin._number(design.get(key)) or key != "temperature_c" and design[key] <= 0:
            lacks.append(name)
    return lacks


def designed(ref: str, components: dict, designs: dict | None) -> bool:
    """Whether choose_parts designed this inductor for the inductance the circuit has now."""
    design = (designs or {}).get(ref)
    if design_lacks(design):
        return False
    try:
        value = spice.number(components.get(ref, {}).get("value", "0"), ref)
    except spice.SpiceError:
        return False
    return math.isclose(value, design.get("inductance_h", -1), rel_tol=1e-6)


def _resistance(ref: str, components: dict) -> float:
    try:
        return spice.number(components.get(ref, {}).get("series_resistance", 0) or 0, ref)
    except spice.SpiceError:
        return 0.0


def gaps(table: dict, losses=None, designs=None) -> list[dict]:
    """[{"ref", "kind", "lacks": [磁芯损耗, 铜损 or 交流铜损]}] of the magnetic parts with a loss nobody has given.
    ``losses``: items of efficiency_estimate's list; ``designs``: the magnetics of the bound parts file."""
    components = (table.get("simulation") or {}).get("components") or {}
    given = {(i.get("category"), i.get("ref")) for i in losses or [] if isinstance(i, dict)}
    out = []
    for element in table.get("elements") or []:
        ref, kind = element.get("id"), element.get("kind")
        if kind not in ("L", "transformer"):
            continue
        ours, lacks = kind == "L" and designed(ref, components, designs), []
        if ("core", ref) not in given and not ours:
            lacks.append(CORE)
        if ("copper", ref) not in given and not ours:
            lacks.append(AC_COPPER if kind == "L" and _resistance(ref, components) else COPPER)
        if lacks:
            out.append({"ref": ref, "kind": kind, "lacks": lacks})
    return out


def bound(table: dict, roots) -> tuple[list, dict, list[str]]:
    """(the losses, the inductor designs, what cannot be used and why) of the parts file bound to the circuit."""
    from .efficiency import EfficiencyError, power_data
    from .power_design import PowerError
    name = (table.get("parts") or {}).get("power_file") if isinstance(table.get("parts"), dict) else None
    if not isinstance(name, str) or not name:
        return [], {}, []
    for root in roots:
        path = (Path(root) / name).resolve()
        if path.is_relative_to(Path(root).resolve()) and path.is_file():
            try:
                raw = power_data(path)
                if not isinstance(raw.get("losses"), (list, type(None))):
                    raise EfficiencyError("losses 须为列表")
            except (EfficiencyError, PowerError) as exc:
                return [], {}, [f"电路绑定的器件文件 {name} 不能用，里面的损耗都没有算数：{exc}"]
            return _sound(raw, name)
    return [], {}, [f"找不到电路绑定的器件文件 {name}"]


def _sound(raw: dict, name: str) -> tuple[list, dict, list[str]]:
    """The entries of a parts file the efficiency estimate would take, and a sentence for each it would not."""
    from .efficiency import EfficiencyError, _extras, check_shunt
    losses, designs, refused = [], {}, []
    for n, item in enumerate(raw.get("losses") or [], 1):
        try:
            if isinstance(item, dict) and "shunt" in item:
                check_shunt(item)
            else:
                _extras([item], None)
            losses.append(item)
        except EfficiencyError as exc:
            whose = f"（{item.get('ref') or '没写 ref'}，{item.get('category') or '没写 category'}）" if isinstance(item, dict) else ""
            refused.append(f"器件文件 {name} 的 losses 第 {n} 项{whose}没有算数：{exc}")
    for ref, design in (raw.get("magnetics") or {}).items():
        if lacks := design_lacks(design):
            refused.append(f"器件文件 {name} 里 {ref} 的磁件设计没有算数：缺{'、'.join(lacks)}")
        else:
            designs[ref] = design
    return losses, designs, refused


# what sets a modulator's own rate (closed_loop.OUTPUT_KEYS): a phase shift's frequency, a VCO's ends, a hysteresis band
RATES = ("frequency", "frequency_min", "frequency_max", "band")


def _plain(value):
    """A component value as a number where it is one: "1m" and 0.001 are the same."""
    try:
        return spice.number(value, "value")
    except (spice.SpiceError, TypeError, ValueError):
        return str(value)


def _drives(table: dict) -> dict:
    """{switch or controller output: its rate} of everything that sets one: a controller output that has a rate of its
    own replaces its switches' settings, and the lower switch of a leg follows the upper one."""
    components = (table.get("simulation") or {}).get("components") or {}
    rates = {ref: _plain(c["frequency"]) for ref, c in components.items()
             if isinstance(c, dict) and c.get("frequency") is not None}
    outputs = (table.get("closed_loop") or {}).get("outputs") if isinstance(table.get("closed_loop"), dict) else None
    for bid, cfg in (outputs if isinstance(outputs, dict) else {}).items():
        if not isinstance(cfg, dict):
            continue
        own = {f"{bid}.{key}": _plain(cfg[key]) for key in RATES if cfg.get(key) is not None}
        for ref in [*(cfg.get("complement") or []), *((cfg.get("switches") or []) if own else [])]:
            rates.pop(ref, None)
        rates.update(own)
    return rates


def _values(ref: str, table: dict) -> dict:
    """What a loss figure was worked out for: the part's inductances and ratios, and the rate of every drive."""
    component = ((table.get("simulation") or {}).get("components") or {}).get(ref) or {}
    return {"part": {k: _plain(v) for k, v in component.items()
                     if k == "value" or k.startswith("ratio") or k.endswith("inductance")},
            "drives": _drives(table)}


def stated(raw, table: dict) -> list[dict]:
    """The core and copper losses a designer states at the plan page, in efficiency_estimate's own form, each with
    the value its part has in this circuit."""
    from .efficiency import EfficiencyError, _extras
    if not isinstance(raw, list):
        raise EfficiencyError("losses 写成 [{name, category, ref, watts, basis}]，和 efficiency_estimate 的一样")
    parts = {e["id"] for e in table.get("elements") or [] if e.get("kind") in ("L", "transformer")}
    out = []
    for item in _extras(raw, None):
        if item["category"] not in ("core", "copper") or item["ref"] not in parts:
            raise EfficiencyError(f"{item['name']}：方案页的 losses 只收磁件的损耗，category 写 core 或 copper，"
                                  f"ref 写电感或变压器的编号（{'、'.join(sorted(parts)) or '电路里没有'}）")
        out.append({**item, "stated_for": _values(item["ref"], table)})
    return out


def changed(item: dict, table: dict) -> list[str]:
    """What of the part or of a drive is no longer as it was when this loss was stated; [] while it still counts."""
    then, now = item.get("stated_for") or {}, _values(item["ref"], table)
    said = []
    for group, whose in (("part", f"{item['ref']}."), ("drives", "")):
        a, b = then.get(group) or {}, now[group]
        for key in [*a, *(k for k in b if k not in a)]:
            if a.get(key) != b.get(key):
                old, new = ("没有" if v is None else f"{v:g}" if isinstance(v, float) else str(v) for v in (a.get(key), b.get(key)))
                said.append(f"{whose}{key} {old} → {new}" if group == "part" or "." in key else f"{key} 的频率 {old} → {new}")
    return said


def current(losses: list[dict], table: dict) -> list[dict]:
    """The stated losses whose part and drives are still those they were worked out for."""
    return [i for i in losses if not changed(i, table)]


def outdated(losses, table: dict, refs) -> list[str]:
    """A sentence for each part of ``refs`` whose stated losses no longer count, with what changed since."""
    said = {}
    for item in losses:
        if item["ref"] in refs and item["ref"] not in said and (what := changed(item, table)):
            said[item["ref"]] = (f"{item['ref']}：交过的损耗按改动前的条件算的，现在不算数（{'、'.join(what[:SHOWN])}"
                                 + (f" 等 {len(what)} 处" if len(what) > SHOWN else "") + "），请按现在的条件重算再交")
    return list(said.values())


def _names(rows: list[dict]) -> str:
    refs = [r["ref"] for r in rows]
    return "、".join(refs[:SHOWN]) + (f" 等 {len(refs)} 个" if len(refs) > SHOWN else "")


def _by_lack(rows: list[dict]) -> str:
    """L1、L2 没有磁芯损耗和交流铜损的来源；T1 没有磁芯损耗和铜损的来源"""
    groups: dict[tuple, list] = {}
    for row in rows:
        groups.setdefault(tuple(row["lacks"]), []).append(row)
    return "；".join(f"{_names(group)} 没有{'和'.join(lacks)}的来源" for lacks, group in groups.items())


def _allowed(spec: dict) -> list[str]:
    """What each efficiency indicator leaves for all the losses of its cases, from the spec's own numbers."""
    rows = []
    aims = {t["indicator"]: t for t in design_margin.targets(spec)}
    for case in design_spec.cases(spec):
        for iid in case.indicators:
            target = aims.get(iid)
            if not target or target["quantity"] != "efficiency" or target["limits"][0] is None:
                continue
            v, i = case.values.get("output_voltage"), case.values.get("output_current")
            if not design_margin._number(v):
                v = (((spec.get("output") or {}).get("voltage")) or {}).get("nominal")
            aim = target["aim"][0]
            if design_margin._number(v) and design_margin._number(i) and v * i > 0 and 0 < aim < 1:
                rows.append(f"{iid}（{case.id}）：输出 {v * i:.4g} W，效率设计目标 {aim:.4g}，全部损耗加起来最多 "
                            f"{v * i * (1 / aim - 1):.3g} W，磁件的损耗从这里面出")
    return rows


def plan_row(table: dict, spec: dict | None, losses=(), designs=None, refused=(), given=()) -> dict | None:
    """The design review's item about the magnetic parts; None when no efficiency is asked or none is drawn.
    ``losses``, ``designs`` and ``refused`` as bound() returns them; ``given``: the losses stated at a review."""
    asked = [i for i in (spec or {}).get("indicators", []) if isinstance(i, dict) and i.get("quantity") == "efficiency"]
    parts = [e["id"] for e in table.get("elements") or [] if e.get("kind") in ("L", "transformer")]
    if not asked or not parts:
        return None
    rows = gaps(table, [*losses, *current(given, table)], designs)
    left = {r["ref"] for r in rows}
    refused = [*refused, *outdated(given, table, left)]
    facts = [f"{r['ref']}：没有{'和'.join(r['lacks'])}的来源"
             + ("（图里的串联电阻只算直流铜损）" if AC_COPPER in r["lacks"] else "") for r in rows]
    if known := [ref for ref in parts if ref not in left]:
        facts.append(f"{'、'.join(known)}：损耗有来源（choose_parts 的设计或 losses 里的条目）")
    facts += refused
    facts += _allowed(spec)
    row = {"id": ITEM[0], "title": ITEM[1], "question": QUESTION, "facts": facts, "flag": bool(rows),
           "answer_optional": True}         # a source settles it, words do not
    if rows:
        row["gaps"] = rows
        row["concern"] = (f"{_by_lack(rows)}。补齐以前 {'、'.join(i['id'] for i in asked)} 的估算不完整，"
                          "只能报“待实测”，看不出留没留够余量")
        if refused:
            row["concern"] += "。" + "；".join(refused[:SHOWN])
        row["suggestion"] = ways(rows)
    return row


# ---------------------------------------------------------------- after an estimate: what is still allowed
def switch_rate(ref: str, table: dict) -> float | None:
    """The one frequency the drawing gives a switch: its modulator's own, else its setting (the upper switch's for the
    lower one of a leg).  None where it varies (a VCO, a hysteresis band) or is not in the switch's settings at all (a
    gate wired to a circuit of its own)."""
    components = (table.get("simulation") or {}).get("components") or {}
    outputs = (table.get("closed_loop") or {}).get("outputs") if isinstance(table.get("closed_loop"), dict) else None
    for cfg in (outputs if isinstance(outputs, dict) else {}).values():
        upper, lower = (list(cfg.get(key) or []) if isinstance(cfg, dict) else [] for key in ("switches", "complement"))
        if ref not in upper and ref not in lower:
            continue
        if any(cfg.get(key) is not None for key in RATES if key != "frequency"):
            return None
        if cfg.get("frequency") is not None:
            rate = _plain(cfg["frequency"])
            return rate if isinstance(rate, float) else None
        if ref in lower and lower.index(ref) < len(upper):
            ref = upper[lower.index(ref)]
        break
    pins = next((e.get("pins") or {} for e in table.get("elements") or [] if e.get("id") == ref), {})
    values = components.get(ref)
    if not isinstance(values, dict) or values.get("gate_drive", "external" if "g" in pins else "internal") == "external":
        return None
    rate = _plain(values.get("frequency"))
    return rate if isinstance(rate, float) and rate > 0 else None


def one_rate(edges: dict, start: float, end: float, table: dict) -> list[float]:
    """The rising edges that mark every inductor's switching periods in the window, when there is one rate to go by:
    the drawing gives every gate that switches the same frequency (two that are near each other count as many edges in
    a short window), and each gate is seen to keep it and to skip no period.  [] otherwise, for two stages at two
    rates or a burst say nothing of the period a given part sees."""
    gates = {ref: ticks for ref, all_ in edges.items() if len(ticks := [t for t in all_ if start <= t <= end]) > 1}
    rates = {switch_rate(ref, table) for ref in gates}
    if len(rates) != 1 or None in rates:
        return []
    rate, = rates
    for ticks in gates.values():
        steps = [b - a for a, b in zip(ticks, ticks[1:])]
        if max(steps) > EVEN * min(steps) or abs((ticks[-1] - ticks[0]) * rate - len(steps)) > .5:
            return []
    return max(gates.values(), key=len)


def ripple_va(times, amps, bounds, inductance: float) -> dict | None:
    """The reactive power of an inductor's switching ripple, 2 pi f L I^2, with I the RMS about the mean of each
    switching period: a line-frequency envelope is not ripple."""
    if not amps or len(bounds) < 2 or inductance <= 0:
        return None
    from .parameter_search import interval, mean
    total = 0.0
    for a, b in zip(bounds, bounds[1:]):
        ts, part = interval(times, amps, a, b)
        total += (mean(ts, part, square=True) - mean(ts, part) ** 2) * (b - a)
    span = bounds[-1] - bounds[0]
    f, square = (len(bounds) - 1) / span, max(0.0, total / span)
    return {"inductance_h": inductance, "frequency_hz": f, "ripple_rms_a": math.sqrt(square),
            "reactive_va": 2 * math.pi * f * inductance * square}


def room(budget: dict, waiting: list[dict], others: int = 0) -> dict | None:
    """What the loss budget (efficiency.loss_budget) leaves for the core losses nobody has given: watts to the
    design margin and to the limit, and the Q they would have in common at that, for comparison only: what must hold is
    the sum of their losses, so one part may lie below it when another lies above.  ``others``: further items the
    estimate lacks, which come out of the same watts."""
    if not waiting or budget.get("remaining_w") is None:
        return None
    va = [w.get("reactive_va") for w in waiting]
    known = math.fsum(va) if None not in va else None

    def common(watts):
        return known / watts if known and watts and watts > 0 else None
    aim_w, limit_w = budget.get("aim_remaining_w"), budget["remaining_w"]
    out = {"refs": [w["ref"] for w in waiting], "to_margin_w": aim_w, "to_limit_w": limit_w,
           "common_q_for_margin": common(aim_w), "common_q_for_limit": common(limit_w)}
    names = "、".join(out["refs"])
    if limit_w <= 0:
        said = f"不算 {names} 的磁芯损耗，效率已经低于限值 {budget['minimum']:.4g}，先降别的损耗"
    elif aim_w is not None and aim_w <= 0:
        said = (f"不算 {names} 的磁芯损耗，余量已经用完；到限值 {budget['minimum']:.4g} 还能容纳 {limit_w:.3g} W"
                + (f"（折合共同的 Q 约 {out['common_q_for_limit']:.3g}）" if out["common_q_for_limit"] else ""))
    else:
        said = (f"{names} 的磁芯损耗和交流铜损合计不超过 {aim_w:.3g} W 才留得住余量（设计目标 {budget['aim']:.4g}），"
                f"到限值 {budget['minimum']:.4g} 是 {limit_w:.3g} W")
        if out["common_q_for_margin"]:
            said += f"；折合共同的 Q 约 {out['common_q_for_margin']:.3g}（限值处 {out['common_q_for_limit']:.3g}）"
    if others > 0:
        said += f"。另外还缺 {others} 项损耗，也从这里面出"
    if known:
        said += ("。Q = 2πf·L·I²／损耗，f 是开关频率，I 是纹波有效值；这里假设几只磁件的 Q 相同，只供比较，不能单凭它排除某个型号，"
                 "要看各只损耗加起来有没有超过上面的瓦数。厂家的 Q 多是小信号值，测试频率、直流偏置和纹波与本设计不同，"
                 "不能当损耗来源，仍要拿到损耗数据")
    elif limit_w > 0:
        said += "。这个窗口里读不出单一的开关周期（开关频率不止一个、会变或图里没写，或有跳周期），只给瓦数，不折合 Q"
    out["text"] = said
    return out
