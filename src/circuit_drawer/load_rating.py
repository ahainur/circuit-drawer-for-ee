"""Whether a generated controller's current limits can carry the load of the run actually set up.

``add_control_loop`` sizes its current limits for one load: the one passed (current_max,
discharge_current, power) or, without it, the load drawn in the circuit.  The contest problems then
run cases at other loads (a heavier step, the storage alone carrying the bus, a lower input voltage),
set later by set_simulation or a design-spec case.  The generator writes what it sized into the
table's ``load_rating`` section, and before a run the run's own load is compared with it:

1. current_sharing: the output load against the total current limit (a load at or above the
   over-current trip is a protection test and is not compared);
2. storage_bus: while the input is off (input switch or the source's bench contact open, or the source stepped to zero) the bus load
   against what the discharge limit gives the bus where the under-voltage stop starts taking it away
   (or at the run's own starting storage voltage when that is already inside the band);
3. pfc_inverter3: the three-phase load power against what the PFC current limit draws at this run's
   input voltage (rated power at vac_min x 1.2, at 90 % efficiency), and the inverter's current limit
   (1.5 x the rated peak).

A load over the rating is reported, not refused: the run still goes ahead as a diagnostic.

The same check carries the run's energy budget (energy_budget.py): whether the load, the input's limit and
what the storage holds can hold at the same time at all.  It is added up for any circuit with a storage
element or an input current limit, with or without a generated controller; a budget that says the limits
cannot all hold ("impossible") or that this design leaves no margin ("tight") is reported first, with its sums.
"""
from __future__ import annotations

import math

import numpy as np

from .spice import SpiceError, number, source_contact

SECTION = "load_rating"
PFC_LIMIT = 1.2          # control_design.pfc: the bus loop's output is limited to 1.2 x the rated peak current
INVERTER_LIMIT = 1.5     # control_design.inverter3: the current reference vector is limited to 1.5 x rated peak
EFFICIENCY = 0.9         # the PFC + inverter efficiency assumed when the input power limit is compared
# the storage converter's efficiency taken off what the discharge limit gives the bus: the switched model of
# the supercap stage (100 kHz, 9.3 V bank, 5 A bus) drew 7.09 A from the inductor where the lossless share
# said 6.78 A
STORAGE_EFFICIENCY = 0.9


class Uncovered(ValueError):
    """A part of the run this check cannot read: reported as not checked."""


def check(table: dict, spec: dict | None = None, indicators=None, *, speedup: float = 1.0) -> dict | None:
    """{"ok": bool, "problems": [...], "note", "energy"} for a table with a ``load_rating`` section or an
    energy budget that finds the limits cannot hold (or hold without margin); else None.

    spec, indicators, speedup: what the energy budget takes its limits from (energy_budget.account)."""
    from .energy_budget import account
    sec = table.get(SECTION)
    energy = account(table, spec, indicators, speedup=speedup)
    flagged = bool(energy) and energy["verdict"] in ("impossible", "tight")
    if not isinstance(sec, dict) and not flagged:
        return None
    problems = []
    if isinstance(sec, dict):
        try:
            problems = {"current_sharing": _sharing, "storage_bus": _storage,
                        "pfc_inverter3": _pfc_inverter}[sec["kind"]](table, sec)
        except Uncovered as exc:
            problems = [f"未核算：{exc}"]
        except (KeyError, IndexError, TypeError, ValueError, ArithmeticError, SpiceError) as exc:
            problems = [f"负载核算所需的参数无效或不完整（{exc}）：请核对负载，必要时重新 add_control_loop"]
    out = {"ok": not problems and not flagged, "problems": ([energy["note"]] if flagged else []) + problems}
    parts = [energy["note"]] if flagged else []
    if problems:
        parts.append("负载核算：" + "；".join(problems))
    elif isinstance(sec, dict):
        parts.append("负载核算：这次运行的负载在控制器限幅能带的范围内")
    out["note"] = "。".join(parts)
    if energy:
        out["energy"] = energy
    return out


def _comps(table):
    return (table.get("simulation") or {}).get("components") or {}


def _stop(table) -> float:
    return number(((table.get("simulation") or {}).get("transient") or {}).get("stop"), "transient.stop")


def _points(table, eid, volts) -> list[tuple[float, float]]:
    """A load's current over the run as PWL points: a current source's wave, or volts / R."""
    from .input_limit import _load_points
    els = {e["id"]: e for e in table.get("elements", [])}
    cfg, stop = _comps(table).get(eid, {}), _stop(table)
    if els[eid]["kind"] == "R":
        a = volts / number(cfg.get("value"), f"{eid}.value")
        return [(0.0, a), (stop, a)]
    pts = _load_points(cfg, eid, stop)
    if pts is None:
        raise ValueError(f"{eid} 的波形不是常值、阶跃、多段阶跃或脉冲")
    return [(t, abs(v)) for t, v in pts]


def _summed(curves, marks=(), stop=None):
    """(grid, total): the loads added at the same instants, on every breakpoint and midpoint."""
    times = sorted({t for t in [*(t for c in curves for t, _ in c), *marks, 0.0, *([stop] if stop else [])]
                    if t >= 0 and (stop is None or t <= stop)})
    grid = sorted({*times, *((a + b) / 2 for a, b in zip(times, times[1:]))})
    total = [sum(float(np.interp(t, [p[0] for p in c], [p[1] for p in c])) for c in curves) for t in grid]
    return grid, total


def _sharing(table, sec) -> list[str]:
    # loads that take turns are added at the same instant, not peak to peak
    grid, load = _summed([_points(table, eid, sec["vout"]) for eid in sec["loads"]])
    total = max(load)
    limit, trip = sec["current_max"], sec.get("trip")
    if trip and total >= trip:
        return []           # a protection test: the trip acts below the limit
    if total > limit:
        return [f"负载最大 {total:.4g} A，超过控制器的总电流限幅 {limit:.4g} A（{sec['basis']}），"
                f"输出电压会掉下来。重新 add_control_loop 时按题目最大负载给 current_max（≥ {_up(1.2 * total)} A）"]
    return []


def _up(x: float, digits: int = 3) -> str:
    """x rounded up at the precision it is shown with, so the value read off can be given back as is."""
    if x <= 0:
        return f"{x:.{digits}g}"
    step = 10 ** (math.floor(math.log10(x)) - digits + 1)
    return f"{math.ceil(x / step - 1e-9) * step:.{digits}g}"


def _input_off(table, sec, *, ac: bool = False):
    """(off(t), breakpoints): whether the input supplies nothing at an instant (no source, the source
    stepped to zero, its own bench contact open, or the path from it to the bus open), and the instants where
    that can change.
    ac=True reads an AC (sine) source as on whenever its path is closed (the energy budget: an AC input
    feeding a rectifier stage); the discharge check here leaves such a source unjudged."""
    from . import control_loops as cl
    from .input_limit import _load_points, _schedule
    source = sec.get("source")
    els = {e["id"]: e for e in table.get("elements", [])}
    if not source or source not in els:
        return (lambda t: True), []
    sim, comps = table.get("simulation") or {}, _comps(table)
    nets, stop = table.get("netlist") or {}, _stop(table)
    cfg = comps.get(source, {})
    # the same wave reading as the load sources (dc, step, steps, pulse); an AC source counts at its peak (only
    # whether it gives anything matters here); any other input wave is not judged
    pts = _load_points(cfg, source, stop)
    wave = cfg.get("wave") if isinstance(cfg.get("wave"), dict) else {}
    if pts is None and ac and (els[source].get("kind") == "vac" or wave.get("kind") == "sine"):
        amp = abs(number(wave.get("amplitude", cfg.get("amplitude", 0)), f"{source}.wave.amplitude"))
        pts = [(0.0, amp), (stop, amp)]
    if pts is None:
        raise Uncovered(f"输入源 {source} 的波形（{(cfg.get('wave') or {}).get('kind')}）不是常值、阶跃、多段阶跃或脉冲，"
                        "没有核算输入断开的时段")
    level = lambda t: float(np.interp(t, [p[0] for p in pts], [p[1] for p in pts]))
    marks = [p[0] for p in pts]
    # a case's power loss without an input switch: the bench's contact on the source itself (spice.source_contact)
    contact = (source_contact(cfg, source) or ([],))[0] if els[source].get("kind") == "V" else []
    marks += [t for t, _ in contact]
    ground = nets.get(sim.get("ground", ""))
    caps = [c for c in sec.get("bus_capacitors", []) if c in els]
    bus = next((nets.get(f"{caps[0]}.{p}") for p in ("a", "b") if nets.get(f"{caps[0]}.{p}") != ground), None) \
        if caps else None
    net = cl._input_network(sim, nets, els, ground, source, bus) if bus else None
    sched = {}
    if net and bus not in net["start"]:
        for eid, *_ in net["coming"]:
            got = _schedule(comps.get(eid, {}), eid)
            sched[eid] = got if got is not None else [(0.0, True)]      # PWM / driven: counted as closed
    marks += [t for s in sched.values() for t, _ in s]

    def off(t):
        if level(t) <= 0 or (contact and not [lv for tt, lv in contact if tt <= t][-1]):
            return True
        if net is None or bus in net["start"]:
            return False
        on = {eid for eid, s in sched.items() if [lv for tt, lv in s if tt <= t][-1]}
        return not math.isfinite(cl._network_ohm(net, bus, on))
    return off, marks


def bus_share(sec: dict, v: float) -> float:
    """The share of the inductor current that reaches the bus at storage voltage v: a four-switch leg on
    the lower port sits at the modulation's k_m, a leg across the bus passes v/v_bus, an inductor to the
    bus all of it (sections written before the topology was recorded: v/v_bus)."""
    vbus, topo = sec["vbus"], sec.get("topology")
    if topo == "half_bridge_storage":
        return 1.0
    if topo == "four_switch":
        return sec["k_m"] * min(vbus, v) / vbus
    return v / vbus


def storage_supply(sec: dict, v: float) -> tuple[float, float]:
    """(discharge current allowed, bus current it gives) at storage voltage v: the under-voltage stop
    takes the discharge limit away linearly over the band above vstorage_min."""
    vmin, band, i_dis = sec["vstorage_min"], sec.get("uv_band") or 0.0, sec["discharge_current"]
    frac = 1.0 if not band else min(1.0, max(0.0, (v - vmin) / band))
    if band == 0 and v <= vmin:
        frac = 0.0
    return i_dis * frac, i_dis * frac * bus_share(sec, v) * STORAGE_EFFICIENCY


def _initial_storage(table, sec) -> float | None:
    cap = sec.get("storage")
    cfg = _comps(table).get(cap, {}) if cap else {}
    if cfg.get("initial") in (None, ""):
        return None
    return number(cfg["initial"], f"{cap}.initial")


def _storage(table, sec) -> list[str]:
    from .control_loops import storage_pwm_problem
    if problem := storage_pwm_problem(table, sec):
        raise Uncovered(problem)
    vbus, vmin, i_dis = sec["vbus"], sec["vstorage_min"], sec["discharge_current"]
    off, marks = _input_off(table, sec)
    grid, load = _summed([_points(table, eid, vbus) for eid in sec["loads"]], marks, _stop(table))
    worst = max((a for a, t in zip(load, grid) if off(t)), default=0.0)
    if worst <= 0:
        return []
    band = sec.get("uv_band")
    if not band or band <= 0 or sec.get("storage") not in _comps(table):
        raise Uncovered("没有可用的储能元件或欠压降额带记录，请重新 add_control_loop 生成储能控制器")
    knee = vmin + band
    v0 = _initial_storage(table, sec)
    # the full limit holds down to the knee; below it the run starts already derated
    v = knee if v0 is None else min(v0, knee)
    allowed, carry = storage_supply(sec, v)
    if worst <= carry:
        return []
    if v0 is not None and v0 < knee:
        if allowed <= 0:
            return [f"输入断开时母线负载最大 {worst:.4g} A，储能起始 {v0:g} V 已到欠压停放点 {vmin:g} V，"
                    "欠压环不让放电，母线会掉下来。按题目给储能起始电压，或核对 vstorage_min"]
        where = (f"储能起始 {v0:g} V 在欠压降额带（{vmin:g}～{knee:.4g} V）内，放电上限 {i_dis:.4g} A 只剩 "
                 f"{allowed:.4g} A，只够给母线 {carry:.4g} A（效率按 {STORAGE_EFFICIENCY:.0%} 估）")
        need = worst / (carry / i_dis)
    else:
        where = (f"储能放电上限 {i_dis:.4g} A 在储能降到 {knee:.4g} V（欠压降额起点，{vmin:g} V 时降到零）时只够给母线 "
                 f"{carry:.4g} A（效率按 {STORAGE_EFFICIENCY:.0%} 估）")
        need = worst / (bus_share(sec, knee) * STORAGE_EFFICIENCY)
    return [f"输入断开时母线负载最大 {worst:.4g} A，{where}（{sec['basis']}），母线会掉下来。"
            f"重新 add_control_loop 时给 discharge_current（≥ {_up(need)} A，按题目最大负载和储能下限算），并按题目给 vstorage_min"]


def _pfc_inverter(table, sec) -> list[str]:
    comps = _comps(table)
    vph = sec["vll"] / math.sqrt(3)
    power = sum(vph ** 2 / number(comps[r]["value"], f"{r}.value") for r in sec["loads"])
    wave = comps[sec["source"]]["wave"]
    vin = number(wave["amplitude"], "amplitude") / math.sqrt(2)
    rated, vac_min = sec["power"], sec["vac_min"]
    pfc_cap = PFC_LIMIT * rated * vin / vac_min * EFFICIENCY
    problems = []
    if power > pfc_cap:
        why = (f"输入 {vin:.4g} V 低于整定用的最低输入 {vac_min:.4g} V，" if vin < vac_min else "")
        problems.append(
            f"三相负载 {power:.4g} W，{why}PFC 电流上限（额定 {rated:.4g} W 在 {vac_min:.4g} V 的 {PFC_LIMIT:g} 倍）"
            f"按效率 {EFFICIENCY:.0%} 只够输出约 {pfc_cap:.4g} W（{sec['basis']}），母线会掉下来。"
            "重新 add_control_loop 时按题目最大负载给 power，按题目输入下限给 vac_min")
    # the active power the inverter's d-axis limit carries at the line-voltage setpoint (amplitude-invariant
    # dq: P = 1.5 v_d i_d, v_d the phase peak); q keeps its own share for the filter capacitors
    if "id_max" in sec:
        p_inv = 1.5 * vph * math.sqrt(2) * sec["id_max"]
        how = f"d 轴电流限幅 {sec['id_max']:.4g} A 峰值在线电压 {sec['vll']:g} V 时"
    else:
        p_inv = INVERTER_LIMIT * rated
        how = f"额定 {rated:.4g} W 的 {INVERTER_LIMIT:g} 倍"
    if power > p_inv:
        problems.append(f"三相负载 {power:.4g} W 超过逆变电流限幅能带的 {p_inv:.4g} W（{how}），输出电压会掉下来；"
                        f"重新 add_control_loop 时给 power（≥ {_up(rated * power / p_inv)} W）")
    return problems
