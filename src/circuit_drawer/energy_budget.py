"""Energy budget before a run: can this run's limits hold at the same time at all?

The weekly supercapacitor run of 2026-12-02 chased a case nothing could pass.  The bank started at its 9.0 V
floor, the load took 60 W, the input was held to 3 A, 36 W.  The 24 W difference had no source: either the
input goes over 3 A, or the bank under 9.0 V, or the bus falls.  The controller's under-voltage stop held the
bank and the input carried all 5 A; the outside model kept retuning.  The input-limit preflight already said
"the bank may discharge 0 A ... check the waveform", but not the conclusion.

Before a run (add_control_loop, set_simulation, simulate_candidate, each case of run_design_cases, and every
case of the spec in the plan's design review) this module adds up, from the run's own load, input and storage:

1. power: what the load takes (its current or resistance at the bus voltage) and what the input may give
   (its current limit times its voltage; nothing while it is off; no limit when nothing sets one);
2. energy: what the storage holds between where it starts and its lower limit, and what the input puts back
   while it gives more than the load takes (up to the upper limit, at no more than the charge-current limit);
3. time: how long the storage carries the difference, against what the problem asks (the hold-up after the
   input goes, the time to charge to a level).

It counts twice.

a. Ideal: no losses anywhere, the input at its full limit, the bus at the lowest voltage the problem allows,
   the bank down to the problem's own lower limit and refilled as fast as the limits allow.  When even this
   count runs short, the limits cannot all hold together, whatever the controller does: verdict
   "impossible", with the sums.  The owner decides (another way to start the case, a limit relaxed); the
   model stops retuning.
b. This design: the storage converter at 90 % (load_rating.STORAGE_EFFICIENCY), the input held at the
   controller's own setpoint, the bank down to the controller's own under-voltage stop.  Short here but
   not in (a): verdict "tight", the margin is not there and the design has to change.

Where the limits come from.  The ideal count takes the problem's limits only: the indicators judged in this
run (a case of run_design_cases), and for the storage's and the bus's voltage bounds a case does not write
itself, the problem's other cases (the most lenient of them).  The controller's own stops (vstorage_min, the
charge ceiling, the charge and discharge currents, the input-limit setpoint) go into this design's count;
they stand in for the problem only when there is no spec at all (a bare simulate_candidate), and the advice
then says to check them against the problem.  A run that is not a case of the spec takes the spec as a whole.
Besides the bank, the bus or output capacitors give a stretch what lies down to 90 % of their voltage, and a
DC link charged above the load's peak (a two-stage converter) what lies down to that peak.

Not covered (said so, never guessed): a load or input wave other than dc, step, steps, pulse or (for the
input) sine; an input path switched by PWM or the controller (counted as closed); a charge time measured from
an event; this design's hold-up when the bank was charged before the input went at a rate nothing records
(no input-limit setpoint, no charge limit: a generic controller), since the level it reached is not known
(trial run of 2026-12-05: kept at its 9 V boot voltage, the bank "held 0 s" though the waveform had 14.9 V).
A shortfall while the input is off is judged only against a hold-up requirement: a bus that falls after the
time the problem asks it to hold is allowed.

Only reported; the run still goes ahead as a diagnostic.  The judging of readings is not touched.
"""
from __future__ import annotations

import math

import numpy as np

from .spice import SpiceError, number, source_contact

LIMIT_SPAN = 1e-3     # a generated controller's input limit is judged as a 1 ms moving average (input_limit.py)
BUS_SAG = 0.9         # the bus capacitors may give what lies between the bus voltage and 90 % of it
LINK_ABOVE = 1.05     # a capacitor charged 5 % above the load's peak is an intermediate DC link, not the load's bus
GRID_STEPS = 4000     # the walk takes at least this many steps over the run, plus every breakpoint
GIVE_UP = "这不是控制器调得不好，不要再调参数去追：把算式交给用户决定"
ADVICE = {
    ("input_limit", "impossible"): GIVE_UP + "，改这个工况的起法（例如先让储能充一段），或放宽其中一条限值",
    ("holdup", "impossible"): GIVE_UP + "，储能充满了也撑不到要求的时间：加大储能，或放宽保持时间或储能下限",
    ("charge_time", "impossible"): GIVE_UP + "，充电电流上限下这么短的时间充不到：放宽充电时间或充电电流上限",
    ("input_limit", "tight"): "理想情况下够、按这版设计不够：把输入限流给定往上限靠、加大储能、或把欠压停放点降到题目下限，改完再算一遍",
    ("holdup", "tight"): "理想情况下够、按这版设计不够：断电前让储能充满（核对工况的储能起始电压和充电时间）、加大储能、或把欠压停放点降到题目下限",
    ("charge_time", "tight"): "理想情况下够、按这版设计不够：把充电限流往题目上限靠，或核对充电通路的损耗",
    # no storage on the bus: nothing to pre-charge, only the limit or the load can give
    ("input_bare", "impossible"): GIVE_UP + "，母线上没有储能可补：放宽输入电流上限，或减轻这个工况的负载",
    ("input_bare", "tight"): "理想情况下够、按这版设计不够：把输入限流给定往题目上限靠，改完再算一遍",
    # the bank still holds energy but this design's discharge limit (with its under-voltage derating) caps it
    ("discharge", "tight"): "理想情况下够、按这版设计不够：储能还有电，是放电限流（含欠压降额）卡住了。重新 add_control_loop 时"
                            "按这段负载给 discharge_current，或把欠压停放点降到题目下限，改完再算一遍",
}
# limits read off the controller (no spec to read the problem's from): they may be stricter than the problem's
FROM_CONTROLLER = ("这里的限值取自控制器记录（没拿到题目的指标表）：先核对 add_control_loop 给的 vstorage_min、"
                   "input_current_max 是否比题目更严；和题目一致时，")
VERDICT_TEXT = {"impossible": "物理上不能同时满足", "tight": "这版设计余量不够", "ok": "够", "unchecked": "未核",
                "pending": "待波形确认"}
# No known conflict is not a confirmed design when its charging rate is unknown.
PENDING_TEXT = "不计损耗时够，这版设计的保持时间待波形确认"
CHARGE_PENDING_TEXT = "不计损耗时够，这版设计的充电时间待波形确认"


class Uncounted(ValueError):
    """A part of the run this budget cannot read: reported, never guessed."""


def _real(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _n(x: float, digits: int = 4) -> str:
    return f"{x:.{digits}g}"


def _t(x: float) -> str:
    """A time as read off a waveform: ms below 1 s."""
    if x == 0:
        return "0 s"
    return f"{x * 1e3:.4g} ms" if abs(x) < 1 else f"{x:.4g} s"


def _span(a: float, b: float) -> str:
    """A stretch of time in one unit: seconds once it reaches 1 s."""
    if max(abs(a), abs(b)) >= 1:
        return f"{a:.4g}～{b:.4g} s"
    return f"{a * 1e3:.4g}～{b * 1e3:.4g} ms"


def _ids(value) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else [value] if isinstance(value, str) else []


def _section(table: dict, name: str) -> dict:
    sec = table.get(name)
    return sec if isinstance(sec, dict) else {}


def _dig(obj, *keys):
    """obj[k1][k2]..., or {} where any level is missing or not a dict (a controller kept in a file)."""
    for key in keys:
        obj = obj.get(key) if isinstance(obj, dict) else None
    return obj if obj is not None else {}


def _scope(spec: dict | None, indicators) -> list[dict]:
    if indicators is not None:
        return [i for i in indicators if isinstance(i, dict)]
    return [i for i in (spec or {}).get("indicators", []) if isinstance(i, dict)]


def _tightest(scope: list[dict], quantity: str, key: str, pick) -> tuple[float | None, str | None]:
    rows = [i for i in scope if i.get("quantity") == quantity and _real(i.get(key))]
    if not rows:
        return None, None
    best = pick(rows, key=lambda i: i[key])
    return float(best[key]), str(best.get("id", "?"))


def _bound(scopes, quantity: str, key: str, own, lenient) -> tuple[float | None, str | None]:
    """A voltage bound of the storage or the load: this case's own indicators (the tightest), else the
    problem's other cases (the most lenient: a bound of the device, written under another condition)."""
    case_scope, spec_scope = scopes
    value, ind = _tightest(case_scope, quantity, key, own)
    if value is not None:
        return value, f"指标 {ind}"
    value, ind = _tightest(spec_scope, quantity, key, lenient)
    return (value, f"指标 {ind}，本工况没写，取题目别处的") if value is not None else (None, None)


# ---------------------------------------------------------------- the run's parts
def _bus(spec, scopes, rating) -> dict:
    """The voltage the load sits at: nominal, and the lowest any indicator of this run allows (this case's
    own; else the lowest the problem allows anywhere)."""
    port = (spec or {}).get("output") or {}
    volts = port.get("voltage") or {}
    nominal = float(volts["nominal"]) if _real(volts.get("nominal")) else None
    if nominal is None:
        nominal = next((float(rating[k]) for k in ("vbus", "vout", "vll") if _real(rating.get(k))), None)
    if nominal is None:
        raise Uncounted("不知道负载所在的母线（输出）电压：指标表的 output.voltage.nominal 或控制器记录里都没有")

    def lows_of(scope, note=""):
        lows = []
        for i in scope:
            q = i.get("quantity")
            if q in ("output_voltage", "recovery_time", "holdup_time") and _real(i.get("target")) and _real(i.get("tolerance")):
                lows.append((float(i["target"]) - abs(float(i["tolerance"])), f"指标 {i.get('id', '?')}{note}"))
            elif q == "output_voltage" and _real(i.get("min")):
                lows.append((float(i["min"]), f"指标 {i.get('id', '?')}{note}"))
        return lows
    lows = lows_of(scopes[0]) or lows_of(scopes[1], "，本工况没写，取题目别处的")
    if _real(volts.get("min")):
        lows.append((float(volts["min"]), "输出电压下限"))
    low, where = min(lows) if lows else (nominal, None)
    three = port.get("kind") == "ac" and port.get("phases") == 3 or rating.get("kind") == "pfc_inverter3"
    delta = ((port.get("load") or {}).get("connection") == "delta")
    return {"nominal": nominal, "low": min(low, nominal), "low_from": where if low < nominal else None,
            "three": three, "delta": delta, "ac": port.get("kind") == "ac"}


def _loads(table, bench, rating, limit_sec, comps, els, stop, bus) -> dict:
    """Current-source loads as summed PWL amps, resistive loads as total siemens (per phase voltage)."""
    from .input_limit import _load_points
    ids = _ids(bench.get("load")) or _ids(rating.get("loads")) or _ids(limit_sec.get("load"))
    ids = [i for i in ids if i in els]
    if not ids:
        raise Uncounted("找不到负载：bench.load 或控制器记录的负载不在图中")
    curves, siemens = [], 0.0
    for eid in ids:
        cfg = comps.get(eid) or {}
        if els[eid]["kind"] == "I":
            pts = _load_points(cfg, eid, stop)
            if pts is None:
                raise Uncounted(f"负载 {eid} 的波形不是常值、阶跃、多段阶跃或脉冲")
            curves.append([(t, abs(v)) for t, v in pts])
        elif els[eid]["kind"] == "R":
            ohm = number(cfg.get("value"), f"{eid}.value")
            if ohm <= 0:
                raise Uncounted(f"负载电阻 {eid} 的阻值不是正数")
            siemens += 1 / ohm
        else:
            raise Uncounted(f"负载 {eid} 既不是电流源也不是电阻")
    # a three-phase bank of star resistors sees the phase voltage; the bus voltage given is the line voltage
    share = 1.0 if not bus["three"] or bus["delta"] else 1 / math.sqrt(3)
    return {"ids": ids, "curves": curves, "siemens": siemens, "share": share}


def _input(table, bench, rating, limit_sec, comps, els, stop) -> dict | None:
    """The input source's voltage over the run and when it gives nothing (off, or its path open)."""
    from .input_limit import _load_points, _schedule
    src = bench.get("input") or rating.get("source") or limit_sec.get("source")
    if not src:
        # the only voltage source of a circuit without a bench (a generated controller that did not record one)
        sources = [e for e, x in els.items() if x.get("kind") in ("V", "vac")]
        src = sources[0] if len(sources) == 1 else None
    if not isinstance(src, str) or src not in els:
        return None
    cfg = comps.get(src) or {}
    ac = _ac_amplitude(els, comps, src)
    if ac is not None:
        # an AC input gives at most its rms voltage times its rms current; it can still be switched off
        pts = [(0.0, ac / math.sqrt(2)), (stop, ac / math.sqrt(2))]
    else:
        pts = _load_points(cfg, src, stop)
    if pts is None:
        raise Uncounted(f"输入源 {src} 的波形不是常值、阶跃、多段阶跃或脉冲")
    caps = _ids(rating.get("bus_capacitors")) or _ids(limit_sec.get("bus_capacitors"))
    marks = sorted({0.0, *(t for t, _ in pts)})
    if caps:
        from .load_rating import Uncovered, _input_off
        try:
            off, more = _input_off(table, {"source": src, "bus_capacitors": caps}, ac=ac is not None)
        except Uncovered as exc:
            raise Uncounted(str(exc)) from None
        marks = sorted({*marks, *(t for t in more if 0 <= t <= stop)})
    else:
        switch = bench.get("input_switch")
        sched = _schedule(comps.get(switch) or {}, switch) if isinstance(switch, str) and switch in els else None
        # a case's power loss without an input switch: the bench's contact on the source itself
        contact = (source_contact(cfg, src) or ([],))[0] if els[src]["kind"] == "V" else []
        level = lambda t: float(np.interp(t, [p[0] for p in pts], [p[1] for p in pts]))  # noqa: E731

        def off(t):
            if level(t) <= 0 or (contact and not [lv for tt, lv in contact if tt <= t][-1]):
                return True
            return bool(sched) and not [on for tt, on in sched if tt <= t][-1]
        marks = sorted({*marks, *(t for t, _ in [*(sched or []), *contact] if 0 <= t <= stop)})
    ends = [*marks[1:], stop] if marks[-1] < stop else marks[1:] or [stop]
    segments = [(a, off((a + b) / 2)) for a, b in zip(marks, ends) if b > a] or [(0.0, off(0.0))]
    return {"id": src, "ac": ac is not None, "level": pts, "segments": segments}


def _ac_amplitude(els, comps, src) -> float | None:
    """The peak voltage of an AC (sine) source, None for any other."""
    cfg = comps.get(src) or {}
    wave = cfg.get("wave") if isinstance(cfg.get("wave"), dict) else None
    if els[src]["kind"] != "vac" and not (wave and wave.get("kind") == "sine"):
        return None
    return abs(number((wave or {}).get("amplitude", cfg.get("amplitude", 0)), f"{src}.wave.amplitude"))


def _storage(table, bench, rating, limit_sec, comps, els, scopes, own_case: bool, has_spec: bool) -> dict | None:
    """The bank and its limits.  The ideal count takes the problem's limits only (this case's own, else the
    problem's other cases); the controller's own stops (vstorage_min, the charge ceiling vmax, the charge
    current) go into this design's count.  Without a spec the controller's records stand in for the problem."""
    sid = bench.get("storage")
    if not sid and rating.get("kind") == "storage_bus":
        sid = rating.get("storage")
    if not sid and isinstance(limit_sec.get("storage"), dict):
        sid = limit_sec["storage"].get("id")
    if not isinstance(sid, str) or sid not in els or els[sid]["kind"] != "C":
        return None
    cfg = comps.get(sid) or {}
    farad = number(cfg.get("value"), f"{sid}.value")
    if farad <= 0:
        raise Uncounted(f"储能 {sid} 的容值不是正数")
    v0 = number(cfg["initial"], f"{sid}.initial") if cfg.get("initial") not in (None, "") else None
    controller_min = rating.get("vstorage_min", (limit_sec.get("storage") or {}).get("vstorage_min"))
    floor, floor_from = _bound(scopes, "storage_voltage", "min", max, min)
    if floor is not None:
        floor_from = f"题目下限，{floor_from}"
    elif has_spec:
        floor, floor_from = 0.0, "题目没给储能下限，按放空算"
    elif _real(controller_min):
        floor, floor_from = float(controller_min), "控制器的欠压停放点 vstorage_min；没拿到题目的储能下限"
    else:
        floor, floor_from = 0.0, "没有下限，按放空算"
    vmax = _dig(table, "closed_loop", "inputs", "vmax")
    vmax = float(vmax["value"]) if isinstance(vmax, dict) and _real(vmax.get("value")) else None
    top, top_from = _bound(scopes, "storage_voltage", "max", min, max)
    if top is None and vmax is not None and not has_spec:
        top, top_from = vmax, "控制器的充电上限；没拿到题目的储能上限"
    elif top is None and v0 is not None:
        # nothing caps the bank: never refilled above where it starts (or the controller's ceiling, if higher)
        top = max(v0, vmax) if vmax is not None else v0
        top_from = "题目没给储能上限，" + ("按控制器的充电上限算" if top == vmax and vmax != v0 else "按充回起始电压为止算")
    i_charge, charge_id = _tightest(scopes[0], "storage_current", "max", min) if own_case else (None, None)
    # the charge limit the storage_bus controller holds (its charge-voltage loop's ceiling): this design only
    ceiling = _dig(table, "closed_loop", "control", "code", "blocks", "gcv", "max") if rating.get("kind") == "storage_bus" else None
    design_charge = min([x for x in (i_charge, ceiling) if _real(x)], default=None)
    return {"id": sid, "farad": farad, "v0": v0, "floor": floor, "floor_from": floor_from,
            "design_floor": max(floor, float(controller_min)) if _real(controller_min) else floor,
            "top": top, "top_from": top_from,
            "design_top": min(top, vmax) if top is not None and vmax is not None else top,
            "i_charge": i_charge, "charge_from": charge_id,
            "design_charge": float(design_charge) if design_charge is not None else None}


def _slack(table, rating, limit_sec, comps, els, load, bus, bank, source) -> tuple[float, list[str]]:
    """What the circuit's own capacitors can give a shortfall besides the bank: (joules, one line per group).

    1. Across the load (the bus, or the output filter of a phase): between the load's voltage and BUS_SAG of it.
    2. A link capacitor charged above the load's peak (the DC link of a two-stage converter): down to the
       load's peak, the lowest the stage after it can still make the output from (an inverter's line peak).
    A capacitor straight across the input source is held by the source and gives nothing."""
    nets = table.get("netlist") or {}
    pins = lambda e: {nets.get(f"{e}.a"), nets.get(f"{e}.b")}  # noqa: E731
    across_load = [pins(lid) for lid in load["ids"]]
    across_src = pins(source["id"]) if source else set()
    recorded = _ids(rating.get("bus_capacitors")) or _ids(limit_sec.get("bus_capacitors"))
    v_load = bus["nominal"] * (load["share"] if bus["three"] else 1.0)
    peak = bus["low"] * (math.sqrt(2) if bus["ac"] or bus["three"] else 1.0)
    groups = {"load": [0.0, []], "link": [0.0, []]}
    for cid, el in els.items():
        if el.get("kind") != "C" or cid == bank or None in pins(cid):
            continue
        cfg = comps.get(cid) or {}
        try:
            farad = number(cfg.get("value"), f"{cid}.value")
            v0 = number(cfg["initial"], f"{cid}.initial") if cfg.get("initial") not in (None, "") else None
        except SpiceError:
            continue
        if farad <= 0 or (across_src and pins(cid) == across_src):
            continue
        if pins(cid) not in across_load and v0 is not None and v0 > peak * LINK_ABOVE:
            groups["link"][0] += 0.5 * farad * (v0 ** 2 - peak ** 2)
            groups["link"][1].append(f"{cid} {_n(farad)} F：{_n(v0)} V 放到 {_n(peak)} V")
        elif pins(cid) in across_load or cid in recorded:
            groups["load"][0] += 0.5 * farad * v_load ** 2 * (1 - BUS_SAG ** 2)
            groups["load"][1].append(f"{cid} {_n(farad)} F")
    lines = []
    if groups["load"][1]:
        lines.append(f"负载侧电容（{'、'.join(groups['load'][1])}）从 {_n(v_load)} V 掉到 {BUS_SAG:.0%}："
                     f"{_n(groups['load'][0])} J")
    if groups["link"][1]:
        lines.append(f"中间直流母线电容（{'、'.join(groups['link'][1])}，后级还能出满输出的最低值）：{_n(groups['link'][0])} J")
    return groups["load"][0] + groups["link"][0], lines


def _supply(rating, vbus: float):
    """This design's discharge-current limit as watts at the load, by the storage_bus controller's record
    (load_rating.storage_supply: the limit, its under-voltage derating, the converter's share and 90 %);
    None without one."""
    keys = ("discharge_current", "vstorage_min", "vbus") + (("k_m",) if rating.get("topology") == "four_switch" else ())
    if rating.get("kind") != "storage_bus" or not all(_real(rating.get(k)) for k in keys):
        return None
    from .load_rating import storage_supply
    return lambda v: storage_supply(rating, v)[1] * vbus


# ---------------------------------------------------------------- the walk
def _walk(t, p_load, p_in, bank: dict | None, *, floor: float, top: float | None, eta: float,
          i_charge: float | None, refill: bool, supply=None) -> dict:
    """The bank's energy along the grid.  p_load: W at each grid point (linear between); p_in: W the input may
    give on each interval (inf: no limit, 0: off).  refill: with no charge limit known, an input without a
    limit fills the bank at once (the ideal count) or not at all (this design's count: the bank stays where
    the case put it).  supply(v): the most the bank's converter may give the load at bank voltage v (W; its
    discharge-current limit), None for no limit.  Returns the bank voltage at each point and, per interval,
    the energy the load did not get (J at the load), the fraction of the interval the bank still covered,
    whether the discharge limit (not an empty bank) cut it short and whether the bank, below its top, was
    kept where it was only because nothing tells how fast this design charges it (``unknown``: no
    refill, no charge limit and an input without a limit; the volts from there on are not this design's)."""
    n = len(t)
    farad = bank["farad"] if bank else 0.0
    e_floor = 0.5 * farad * floor ** 2
    e = 0.5 * farad * bank["v0"] ** 2 if bank else 0.0
    e_top = 0.5 * farad * top ** 2 if bank and top is not None else (math.inf if bank else 0.0)
    volts = np.full(n, np.nan)
    short, covered, capped = np.zeros(n - 1), np.ones(n - 1), np.zeros(n - 1, dtype=bool)
    unknown = np.zeros(n - 1, dtype=bool)
    if bank:
        volts[0] = bank["v0"]
    for k in range(n - 1):
        dt = t[k + 1] - t[k]
        net = p_in[k] - 0.5 * (p_load[k] + p_load[k + 1])
        if net >= 0:
            if bank and e < e_top:
                gain = net * eta * dt if math.isfinite(net) else math.inf if refill or i_charge is not None else 0.0
                unknown[k] = dt > 0 and not math.isfinite(net) and not refill and i_charge is None
                if i_charge is not None:
                    v = math.sqrt(2 * e / farad) if math.isfinite(e) else math.inf
                    gain = min(gain, i_charge * dt * (v + i_charge * dt / (2 * farad)))
                e = min(e + gain, e_top)
        elif dt > 0:
            deficit = -net
            if supply is not None and bank:
                most = supply(math.sqrt(2 * max(e, 0.0) / farad))
                capped[k] = deficit > most
                deficit = min(deficit, most)
            need = deficit * dt / eta
            take = min(need, max(e - e_floor, 0.0))
            e -= take
            short[k] = (need - take) * eta + (-net - deficit) * dt
            covered[k] = 0.0 if capped[k] or need <= 0 else take / need
        if bank:
            volts[k + 1] = math.sqrt(2 * e / farad) if math.isfinite(e) else math.inf
    return {"volts": volts, "short": short, "covered": covered, "capped": capped, "unknown": unknown}


def _stretches(mask) -> list[tuple[int, int]]:
    """Index ranges [a, b] (inclusive) of consecutive True intervals."""
    out, start = [], None
    for k, m in enumerate(mask):
        if m and start is None:
            start = k
        elif not m and start is not None:
            out.append((start, k - 1))
            start = None
    if start is not None:
        out.append((start, len(mask) - 1))
    return out


def _empty_at(t, walk, a, b) -> float | None:
    """When the bank first ran out within intervals a..b."""
    for k in range(a, b + 1):
        if walk["short"][k] > 0:
            return t[k] + walk["covered"][k] * (t[k + 1] - t[k])
    return None


# ---------------------------------------------------------------- the budget
def account(table: dict, spec: dict | None = None, indicators=None, *, speedup: float = 1.0) -> dict | None:
    """The energy budget of one run, or None when the run has neither a storage element nor an input limit.

    indicators: those judged in this run (a case of run_design_cases); None takes the controller's records
    and the spec as a whole.  speedup: a case's storage_speedup (the bank divided and the times shortened by
    it); everything is reported in the problem's own seconds and joules."""
    try:
        return _account(table, spec, indicators, float(speedup or 1.0))
    except Uncounted as exc:
        return {"verdict": "unchecked", "conflicts": [], "facts": [f"能量账未核：{exc}"], "lines": [],
                "note": f"能量账未核：{exc}"}
    except (KeyError, IndexError, TypeError, AttributeError, ValueError, ArithmeticError, SpiceError) as exc:
        return {"verdict": "unchecked", "conflicts": [], "facts": [f"能量账未核：参数无效或不完整（{exc}）"],
                "lines": [], "note": f"能量账未核：参数无效或不完整（{exc}）"}


def _account(table, spec, indicators, k) -> dict | None:
    from .load_rating import STORAGE_EFFICIENCY
    sim = table.get("simulation") or {}
    comps = sim.get("components") or {}
    els = {e["id"]: e for e in table.get("elements", []) if isinstance(e, dict) and "id" in e}
    bench = table.get("bench") if isinstance(table.get("bench"), dict) else {}
    rating, limit_sec = _section(table, "load_rating"), _section(table, "input_limit")
    scope = _scope(spec, indicators)
    # voltage bounds of the storage and the load: this case's own, else the problem's other cases
    scopes = (scope, _scope(spec, None) if spec and indicators is not None else [])
    stop = number((sim.get("transient") or {}).get("stop"), "transient.stop")
    own_case = indicators is not None
    bank = _storage(table, bench, rating, limit_sec, comps, els, scopes, own_case, spec is not None)
    # the input limit of the ideal count: what this case is judged on; else the problem's; without a spec,
    # what the controller recorded
    i_max, i_id = _tightest(scope, "input_current", "max", min)
    i_from = f"题目指标 {i_id}" if i_max is not None else None
    i_span = LIMIT_SPAN
    if i_max is not None:
        # the indicator's own averaging window: 0 (or none) is an instantaneous limit
        ask = next(i for i in scope if str(i.get("id", "?")) == i_id and i.get("quantity") == "input_current")
        i_span = float(ask["average"]) if _real(ask.get("average")) and ask["average"] > 0 else 0.0
    elif spec is None and indicators is None and _real(limit_sec.get("limit")):
        i_max, i_from = float(limit_sec["limit"]), "控制器记下的输入电流上限 input_current_max"
    # this design's input: the controller's limit holds in every case, whether or not the case judges it
    held = next((float(limit_sec[k]) for k in ("setpoint", "limit") if _real(limit_sec.get(k))), None)
    i_set = held if held is not None else i_max
    if i_set is not None and i_max is not None:
        i_set = min(i_set, i_max)
    if bank is None and i_max is None and i_set is None:
        return None
    bus = _bus(spec, scopes, rating)
    load = _loads(table, bench, rating, limit_sec, comps, els, stop, bus)
    source = _input(table, bench, rating, limit_sec, comps, els, stop)
    if source is None and i_max is not None:
        raise Uncounted("有输入电流上限，但找不到输入源（bench.input）")
    if bank is not None and bank["v0"] is None:
        raise Uncounted(f"储能 {bank['id']} 没有初始电压：set_simulation 给它 initial")
    # ---- the grid: every breakpoint of the load and the input, and at least GRID_STEPS steps
    points = [0.0, stop, *np.linspace(0.0, stop, GRID_STEPS + 1)]
    for curve in load["curves"]:
        points += [p[0] for p in curve]
    if source:
        points += [p[0] for p in source["level"]] + [s[0] for s in source["segments"]]
    t = np.unique(np.clip(np.array(points, dtype=float), 0.0, stop))
    amps = sum((np.interp(t, [p[0] for p in c], [p[1] for p in c]) for c in load["curves"]), np.zeros(len(t)))

    def watts(v):
        return v * amps + load["siemens"] * (v * load["share"]) ** 2
    mid = (t[:-1] + t[1:]) / 2
    if source:
        level = np.interp(mid, [p[0] for p in source["level"]], [p[1] for p in source["level"]])
        starts = np.array([s[0] for s in source["segments"]])
        off = np.array([s[1] for s in source["segments"]])[np.clip(np.searchsorted(starts, mid, side="right") - 1, 0, None)]
        off = off | (level <= 0)
    else:
        level, off = np.zeros(len(mid)), np.zeros(len(mid), dtype=bool)

    def given(i):
        return np.where(off, 0.0, np.inf if i is None else np.maximum(level, 0.0) * i)
    t_real = t * k
    if bank:
        bank = {**bank, "farad": bank["farad"] * k}
    p_ideal, p_design = watts(bus["low"]), watts(bus["nominal"])
    in_ideal, in_design = given(i_max), given(i_set)
    ideal = _walk(t_real, p_ideal, in_ideal, bank, floor=bank["floor"] if bank else 0.0,
                  top=bank["top"] if bank else None, eta=1.0, i_charge=bank["i_charge"] if bank else None, refill=True)
    design = _walk(t_real, p_design, in_design, bank, floor=bank["design_floor"] if bank else 0.0,
                   top=bank["design_top"] if bank else None, eta=STORAGE_EFFICIENCY if bank else 1.0,
                   i_charge=bank["design_charge"] if bank else None, refill=False,
                   supply=_supply(rating, bus["nominal"]) if bank else None)
    # what the circuit's other capacitors give any stretch: the bus or output capacitors, a DC link
    slack, slack_lines = _slack(table, rating, limit_sec, comps, els, load, bus, bank["id"] if bank else None, source)
    ctx = {"t": t_real, "bank": bank, "bus": bus, "load": load, "i_max": i_max, "i_from": i_from, "i_set": i_set,
           "limit_sec": limit_sec, "source": source, "own_case": own_case, "level": level, "off": off,
           "slack": slack, "slack_lines": slack_lines, "i_span": i_span, "scope": scope, "rating": rating,
           "eta": STORAGE_EFFICIENCY, "p": {"ideal": p_ideal, "design": p_design},
           "in": {"ideal": in_ideal, "design": in_design}, "walk": {"ideal": ideal, "design": design}}
    conflicts = {"ideal": [], "design": []}
    for tier in ("ideal", "design"):
        conflicts[tier] += _limited(ctx, tier)
        conflicts[tier] += _holdup(ctx, tier)
        conflicts[tier] += _charge(ctx, tier)
    shown = conflicts["ideal"] or conflicts["design"]
    ctx["pending"] = _waiting(ctx)
    charge_pending = _charge_pending(ctx)
    pending = ctx["pending"] or charge_pending
    verdict = "impossible" if conflicts["ideal"] else "tight" if conflicts["design"] else "pending" if pending else "ok"
    facts = _facts(ctx)
    out = {"verdict": verdict, "verdict_text": VERDICT_TEXT[verdict], "conflicts": shown, "facts": facts,
           "load_w": float(np.max(p_ideal)), "input_w": _finite_max(in_ideal),
           "lines": [line for c in shown[:1] for line in c["lines"]]}
    if bank:
        out["storage"] = {"id": bank["id"], "farad": bank["farad"], "v_start": bank["v0"], "v_floor": bank["floor"],
                          "floor_from": bank["floor_from"], "v_top": bank["top"],
                          "usable_j": max(0.0, 0.5 * bank["farad"] * (bank["v0"] ** 2 - bank["floor"] ** 2)),
                          "v_low_ideal": float(np.nanmin(ideal["volts"])), "v_low_design": float(np.nanmin(design["volts"]))}
        if design["unknown"].any():
            # Keep the numeric field compatible, but identify its conservative provenance.
            out["storage"]["v_low_design_basis"] = "lower_bound_without_unknown_charge"
    if verdict in ("impossible", "tight"):
        lead = f"这组限值{VERDICT_TEXT['impossible']}" if verdict == "impossible" else f"理想情况下够，{VERDICT_TEXT['tight']}"
        out["kind"] = shown[0]["kind"]
        out["summary"] = f"能量账：{lead}。{shown[0]['text']}"
        bare = shown[0]["kind"] == "input_limit" and not bank
        key = "discharge" if shown[0].get("cause") == "discharge" else "input_bare" if bare else shown[0]["kind"]
        out["advice"] = ADVICE[key, verdict]
        guessed = (i_from or "").startswith("控制器") or (bank and bank["floor_from"].startswith("控制器"))
        if verdict == "impossible" and spec is None and guessed:
            out["advice"] = FROM_CONTROLLER + out["advice"]
        out["note"] = f"{out['summary']}。{out['advice']}"
    elif pending:
        out["pending"] = pending
        out["pending_text"] = PENDING_TEXT if ctx["pending"] else CHARGE_PENDING_TEXT
        out["summary"] = out["note"] = f"能量账：{out['pending_text']}。{pending}"
    else:
        key = [f for f in facts if f.startswith(("储能出力时最低", "第一次断开", "充到"))] or facts[:2]
        out["summary"] = out["note"] = "能量账：够。" + "；".join(key)
    return out


def _waiting(ctx) -> str | None:
    """Why this design's hold-up after the first input-off is left to the waveform, or None.

    Only when this design charged the bank first at a rate nothing records (_waveform_only) and the bank
    kept at its start voltage would not carry what the case needs: the problem's hold-up time, or without
    one the whole first off stretch.  Its start voltage is then no answer either way (trial run 12-05:
    "holds 0 s" from the 9 V boot voltage, 14.9 V on the waveform when the input went)."""
    seg = _waveform_only(ctx)
    if not seg:
        return None
    a, b = seg
    t = ctx["t"]
    asks = [(float(i["min"]) + (float(i["recovery"]) if _real(i.get("recovery")) else 0.0), f"指标 {i.get('id', '?')} ")
            for i in ctx["scope"] if i.get("quantity") == "holdup_time" and _real(i.get("min"))]
    need, what = max(asks, key=lambda x: x[0]) if asks else (float(t[b + 1] - t[a]), "这段断开")
    if _held(ctx, "design", a, b) >= need:
        return None
    return (f"第一次断开（{_t(t[a])}）时储能充到多少，按这版设计算不出：之前输入没有限流给定，"
            f"这版设计的充电限流也不知道（{_design_params(ctx)}），所以不按起始 {_n(ctx['bank']['v0'])} V "
            f"算保持时间，{what}要的 {_t(need)} 撑不撑得住以仿真波形里断开时的储能电压为准；"
            f"不计损耗的上限 {_t(_held(ctx, 'ideal', a, b))}")


def _finite_max(values) -> float | None:
    finite = [float(v) for v in values if math.isfinite(v) and v > 0]
    return max(finite) if finite else None


def _charge_pending(ctx) -> str | None:
    """A charge-time requirement whose design estimate cannot be computed without a charge rate."""
    bank = ctx["bank"]
    if not bank or not ctx["own_case"] or not ctx["walk"]["design"]["unknown"].any():
        return None
    for ask in ctx["scope"]:
        if ask.get("quantity") == "charge_time" and _real(ask.get("max")) and _real(ask.get("level")) \
                and not ask.get("after") and bank["v0"] < float(ask["level"]):
            return _charge_fact(ctx, ask)
    return None


def _charge_fact(ctx, ask) -> str:
    bank, t = ctx["bank"], ctx["t"]
    level = float(ask["level"])
    ideal = _reach(t, ctx["walk"]["ideal"]["volts"], level, bank)
    lead = f"充到 {_n(level)} V 最早：不计损耗 {_t(ideal)}，"
    requirement = f"指标 {ask.get('id', '?')} 要 {_t(float(ask['max'])) if _real(ask.get('max')) else '—'} 内"
    if ctx["walk"]["design"]["unknown"].any():
        return (lead + f"按这版设计算不出（充电快慢未知，{_design_params(ctx)}；{requirement}），"
                "以仿真波形里达到该电压的时刻为准")
    reach = _reach(t, ctx["walk"]["design"]["volts"], level, bank)
    return lead + f"按这版设计算 {_t(reach)}（{_design_params(ctx)}；{requirement}）"


def _design_params(ctx) -> str:
    parts = [f"储能变换效率 {ctx['eta']:.0%}"]
    if ctx["i_set"] is not None and (ctx["i_max"] is None or ctx["i_set"] < ctx["i_max"]):
        parts.append(f"输入限流给定 {_n(ctx['i_set'])} A")
    bank = ctx["bank"]
    if bank and bank["design_floor"] > bank["floor"]:
        parts.append(f"欠压停放点 {_n(bank['design_floor'])} V")
    if bank and bank["design_top"] is not None and bank["top"] is not None and bank["design_top"] < bank["top"]:
        parts.append(f"充电上限 {_n(bank['design_top'])} V")
    if bank and bank["design_charge"] is not None and bank["design_charge"] != bank["i_charge"]:
        parts.append(f"充电限流 {_n(bank['design_charge'])} A")
    if bank and _supply(ctx["rating"], ctx["bus"]["nominal"]) is not None:
        parts.append(f"放电限流 {_n(float(ctx['rating']['discharge_current']))} A")
    return "、".join(parts)


def _tier_words(ctx, tier) -> str:
    if tier == "ideal":
        return "按理想算（不计任何损耗、输入给满上限" + (f"、{_bus_word(ctx['bus'])}取题目允许的最低值" if ctx["bus"]["low_from"] else "") + "）"
    return f"按这版设计算（{_design_params(ctx)}）"


def _limited(ctx, tier) -> list[dict]:
    """A shortfall while the input is on at its limit: the input limit, the storage floor and the bus cannot
    all hold."""
    if (ctx["i_max"] if tier == "ideal" else ctx["i_set"]) is None:
        return []
    t, walk, p_in, p = ctx["t"], ctx["walk"][tier], ctx["in"][tier], ctx["p"][tier]
    load_mid = (p[:-1] + p[1:]) / 2
    limited = np.isfinite(p_in) & (p_in > 0)
    out = []
    for a, b in _stretches(limited & (load_mid > p_in)):
        lost = float(walk["short"][a:b + 1].sum())
        # a limit on the moving average lets a stretch shorter than its window draw the rest of the window
        window = float(np.max(p_in[a:b + 1])) * max(0.0, ctx["i_span"] - float(t[b + 1] - t[a]))
        if lost <= ctx["slack"] + window:
            continue
        out.append(_limited_text(ctx, tier, a, b, lost))
    if len(out) > 1:
        out[0]["text"] += f"（同样的缺口另有 {len(out) - 1} 段）"
    return out[:1]


def _limited_text(ctx, tier, a, b, lost) -> dict:
    t, walk, p_in, p = ctx["t"], ctx["walk"][tier], ctx["in"][tier], ctx["p"][tier]
    bank, bus, eta = ctx["bank"], ctx["bus"], ctx["eta"] if tier == "design" else 1.0
    dts = np.diff(t[a:b + 2])
    load_mid = (p[a:b + 1] + p[a + 1:b + 2]) / 2
    span = float(t[b + 1] - t[a])
    load_w = float(np.sum(load_mid * dts) / span)
    in_w = float(np.sum(p_in[a:b + 1] * dts) / span)
    need = (load_w - in_w) * span
    v_in = float(np.max(ctx["level"][a:b + 1]))
    vbus = bus["low"] if tier == "ideal" else bus["nominal"]
    load = ctx["load"]
    amps = load_w / vbus if not load["siemens"] else None
    i_in = ctx["i_max"] if tier == "ideal" else ctx["i_set"]
    lines = [f"1. 负载：{_span(t[a], t[b + 1])} {_bus_word(bus)} {_n(vbus)} V" + (f" × {_n(amps)} A" if amps else "")
             + (_resistive(load, vbus) if load["siemens"] and not load["curves"] else "")
             + f" = {_n(load_w)} W" + ("（平均）" if abs(load_w - float(np.median(load_mid))) > 0.01 * load_w else "")
             + (f"（{_bus_word(bus)}取题目允许的最低值" + (f"，{bus['low_from']}" if bus["low_from"] else "") + "）"
                if tier == "ideal" and bus["low_from"] else ""),
             f"2. 输入最多给：{_n(v_in)} V × {_n(i_in)} A = {_n(in_w)} W（" + (
                 f"{ctx['i_from']}；没扣任何损耗" if tier == "ideal" else "这版设计的输入限流给定") + "）",
             f"3. 差额 {_n(load_w)} − {_n(in_w)} = {_n(load_w - in_w)} W，{_t(span)} 共 {_n(need)} J，"
             + ("只能由储能出" + (f"（储能侧要多出 1/{eta:.0%}）" if eta < 1 else "") if bank else "要有别的来源")]
    if bank:
        v_a = float(walk["volts"][a])
        floor = bank["floor"] if tier == "ideal" else bank["design_floor"]
        usable = max(0.0, 0.5 * bank["farad"] * (v_a ** 2 - floor ** 2))
        when = "起始" if a == 0 or t[a] == 0 else f"{_t(t[a])} 时（之前按{'理想' if tier == 'ideal' else '这版设计'}补充算）"
        lines.append(f"4. 储能能出：½ × {_n(bank['farad'])} F × ({_n(v_a)}² − {_n(floor)}²) = {_n(usable)} J"
                     f"（{when} {_n(v_a)} V，下限 {_n(floor)} V，"
                     + (bank["floor_from"] if tier == "ideal" or floor == bank["floor"] else "控制器的欠压停放点") + "）")
        empty = _empty_at(t, walk, a, b)
        capped = _capped(ctx, tier, a, b)
        if capped:
            at, v_k, most = capped
            lines.append(f"5. {_t(at)} 起储能电压还有 {_n(v_k)} V，但放电限流只够给负载 {_n(most)} W，余下 {_n(lost)} J "
                         f"没有来源：输入超过 {_n(i_in)} A、母线掉下来，二者必居其一")
            text = (f"{_span(t[a], t[b + 1])} 负载 {_n(load_w)} W、输入最多 {_n(in_w)} W（{_n(i_in)} A），差 {_n(load_w - in_w)} W；"
                    f"储能 {_n(v_k)} V 时放电限流只能给负载 {_n(most)} W，还差 {_n(lost)} J：输入 ≤ {_n(i_in)} A 和这版的放电限流不能同时成立")
            return {"kind": "input_limit", "cause": "discharge", "tier": tier, "t_s": [float(t[a]), float(t[b + 1])],
                    "short_j": lost, "text": text, "lines": [_tier_words(ctx, tier) + "：", *lines]}
        lines.append(("5. 储能一开始就在下限" if usable < 1e-9 else f"5. {_t(empty)} 储能到下限") + f"，余下 {_n(lost)} J 没有来源：输入超过 {_n(i_in)} A、储能低于 {_n(floor)} V、"
                     "母线掉下来，三者必居其一")
        held = (f"储能一开始就在下限 {_n(floor)} V，一点也出不了" if usable < 1e-9 else
                f"储能从 {_n(v_a)} V 到下限 {_n(floor)} V 只能出 {_n(usable)} J，{_t(empty)} 用完")
        text = (f"{_span(t[a], t[b + 1])} 负载 {_n(load_w)} W、输入最多 {_n(in_w)} W（{_n(i_in)} A），差 {_n(load_w - in_w)} W "
                f"共 {_n(need)} J；{held}，还差 {_n(lost)} J：输入 ≤ {_n(i_in)} A 和储能 ≥ {_n(floor)} V 不能同时成立")
    else:
        lines.append("4. 没有储能补差额；" + ("；".join(ctx["slack_lines"]) + "，不够" if ctx["slack_lines"]
                                           else "电路里没有能顶这段缺口的电容"))
        text = (f"{_span(t[a], t[b + 1])} 负载 {_n(load_w)} W 超过输入最多能给的 {_n(in_w)} W（{_n(i_in)} A × {_n(v_in)} V），"
                f"又没有储能补差额：输入 ≤ {_n(i_in)} A 和输出电压不能同时成立")
    return {"kind": "input_limit", "tier": tier, "t_s": [float(t[a]), float(t[b + 1])], "short_j": lost,
            "text": text, "lines": [_tier_words(ctx, tier) + "：", *lines]}


def _capped(ctx, tier, a, b):
    """(when, bank volts, W at the load) where the first shortfall in a..b came from this design's discharge
    limit rather than an empty bank; None otherwise."""
    walk, rating = ctx["walk"][tier], ctx["rating"]
    first = next((k for k in range(a, b + 1) if walk["short"][k] > 0), None)
    if first is None or not walk["capped"][first]:
        return None
    v = float(walk["volts"][first])
    # inside the under-voltage derating band the limit is the stop closing in: the bank counts as empty
    if v <= float(rating["vstorage_min"]) + float(rating.get("uv_band") or 0.0):
        return None
    return float(ctx["t"][first]), v, _supply(rating, ctx["bus"]["nominal"])(v)


def _derating_words(ctx) -> str:
    """Why a walked hold-up is shorter than the plain energy sum: the derating band, or a load that grows."""
    rating = ctx["rating"]
    if _real(rating.get("uv_band")) and rating["uv_band"] > 0 and _real(rating.get("vstorage_min")):
        return (f"欠压降额带 {_n(rating['vstorage_min'])}～{_n(rating['vstorage_min'] + rating['uv_band'])} V 里"
                "放电电流逐步降到零，到不了下限就撑不住")
    return "负载随时间变化，按实际负载逐段走"


def _off_segments(ctx) -> list[tuple[int, int]]:
    return _stretches(ctx["in"]["ideal"] == 0)


def _waveform_only(ctx) -> tuple[int, int] | None:
    """The first input-off segment, when this design charged the bank before it at a rate nothing records
    (_walk's ``unknown``): how full the bank is when the input goes, and so this design's hold-up, can only
    be read off the run's waveform.  None otherwise."""
    segs = _off_segments(ctx)
    if not segs or not ctx["bank"]:
        return None
    a, b = segs[0]
    return (a, b) if ctx["walk"]["design"]["unknown"][:a].any() else None


def _holdup(ctx, tier) -> list[dict]:
    """The hold-up the problem asks after the input goes, against what the bank holds."""
    asks = [i for i in ctx["scope"] if i.get("quantity") == "holdup_time" and _real(i.get("min"))]
    bank = ctx["bank"]
    if not asks or not bank or not ctx["own_case"]:
        return []
    segs = _off_segments(ctx)
    if not segs:
        return []
    t, walk, p = ctx["t"], ctx["walk"][tier], ctx["p"][tier]
    a, b = segs[0]
    if walk["unknown"][:a].any():
        return []                   # how full the bank is when the input goes is not known: see _waiting
    held = _held(ctx, tier, a, b)
    out = []
    for ask in asks:
        need = float(ask["min"]) + (float(ask["recovery"]) if _real(ask.get("recovery")) else 0.0)
        if held >= need:
            continue
        floor = bank["floor"] if tier == "ideal" else bank["design_floor"]
        v_off = float(walk["volts"][a])
        usable = max(0.0, 0.5 * bank["farad"] * (v_off ** 2 - floor ** 2))
        load_w = float(np.max(p[a:b + 2]))
        eta = 1.0 if tier == "ideal" else ctx["eta"]
        if capped := _capped(ctx, tier, a, b):
            at, v_k, most = capped
            lines = [f"1. {_t(t[a])} 输入断开，负载 {_n(load_w)} W 全靠储能",
                     f"2. {_t(at)} 储能 {_n(v_k)} V，放电限流（含欠压降额）只够给负载 {_n(most)} W",
                     f"3. 母线只撑了 {_t(held)}，题目要至少 {_t(need)}（指标 {ask.get('id', '?')}）"]
            text = (f"断电后负载 {_n(load_w)} W 全靠储能，储能 {_n(v_k)} V 时放电限流只能给 {_n(most)} W，"
                    f"只能撑 {_t(held)}，题目要至少 {_t(need)}（指标 {ask.get('id', '?')}）")
            out.append({"kind": "holdup", "cause": "discharge", "tier": tier, "t_s": [float(t[a]), float(t[a]) + held],
                        "text": text, "lines": [_tier_words(ctx, tier) + "：", *lines]})
            break
        lines = [f"1. {_t(t[a])} 输入断开，负载 {_n(load_w)} W 全靠储能",
                 f"2. 储能能出：½ × {_n(bank['farad'])} F × ({_n(v_off)}² − {_n(floor)}²) = {_n(usable)} J"
                 f"（断开时 {_n(v_off)} V，下限 {_n(floor)} V）",
                 f"3. 能撑 {_n(usable)}" + (f" × {eta:.0%}" if eta < 1 else "") + f" ÷ {_n(load_w)} ≈ {_t(usable * eta / load_w)}"
                 + (f"，实际约 {_t(held)}（{_derating_words(ctx)}）" if abs(usable * eta / load_w - held) > 0.01 * held else "")
                 + f"，题目要至少 {_t(need)}（指标 {ask.get('id', '?')}）"]
        text = (f"断电后负载 {_n(load_w)} W 全靠储能，储能从 {_n(v_off)} V 到下限 {_n(floor)} V 只有 {_n(usable)} J，"
                f"只能撑 {_t(held)}，题目要至少 {_t(need)}（指标 {ask.get('id', '?')}）")
        out.append({"kind": "holdup", "tier": tier, "t_s": [float(t[a]), float(t[a]) + held], "text": text,
                    "lines": [_tier_words(ctx, tier) + "：", *lines]})
        break
    return out


def _held(ctx, tier, a, b) -> float:
    """How long the bank carried the load from the start of input-off segment a..b: to its first shortfall, or
    beyond the segment's end by what is left at the load's last power."""
    t, walk, p, bank = ctx["t"], ctx["walk"][tier], ctx["p"][tier], ctx["bank"]
    empty = _empty_at(t, walk, a, b)
    if empty is not None:
        return float(empty - t[a])
    held = float(t[b + 1] - t[a])
    if b + 1 < len(t) - 1:
        return held                 # the input came back first: the bank held the whole gap
    floor = bank["floor"] if tier == "ideal" else bank["design_floor"]
    eta = 1.0 if tier == "ideal" else ctx["eta"]
    left = max(0.0, 0.5 * bank["farad"] * (float(walk["volts"][-1]) ** 2 - floor ** 2)) * eta
    last = float(p[-1])
    return held + (left / last if last > 0 else math.inf)


def _charge(ctx, tier) -> list[dict]:
    """The time the problem allows to charge the bank to a level, against the fastest the limits allow."""
    bank = ctx["bank"]
    asks = [i for i in ctx["scope"] if i.get("quantity") == "charge_time" and _real(i.get("max"))
            and _real(i.get("level")) and not i.get("after")]
    if not asks or not bank or not ctx["own_case"]:
        return []
    t, walk = ctx["t"], ctx["walk"][tier]
    volts = walk["volts"]
    out = []
    for ask in asks:
        level = float(ask["level"])
        if bank["v0"] >= level:
            continue
        reach = _reach(t, volts, level, bank)
        if reach <= float(ask["max"]) or (tier == "design" and math.isinf(reach) and bank["design_charge"] is None):
            continue                # this design's charge limit unknown: nothing to say beyond the ideal count
        v0, farad = bank["v0"], bank["farad"]
        i_ch = bank["i_charge"] if tier == "ideal" else bank["design_charge"]
        ch_from = (f"指标 {bank['charge_from']}" if tier == "ideal" or i_ch == bank["i_charge"] else "这版设计的充电限流")
        lines = [f"1. 储能 {_n(farad)} F 从 {_n(v0)} V 充到 {_n(level)} V 要 ½ × {_n(farad)} × ({_n(level)}² − {_n(v0)}²) = "
                 f"{_n(0.5 * farad * (level ** 2 - v0 ** 2))} J"]
        if i_ch is not None:
            lines.append(f"2. 充电电流不超过 {_n(i_ch)} A（{ch_from}）：电压每秒最多升 {_n(i_ch)} ÷ {_n(farad)} = "
                         f"{_n(i_ch / farad)} V，至少要 {_n(farad)} × ({_n(level)} − {_n(v0)}) ÷ {_n(i_ch)} = "
                         f"{_t(farad * (level - v0) / i_ch)}")
        lines.append(f"{len(lines) + 1}. 按负载和输入上限一起走一遍：最早 {_t(reach)} 才到 {_n(level)} V，"
                     f"题目要 {_t(float(ask['max']))} 内（指标 {ask.get('id', '?')}）")
        text = (f"储能 {_n(farad)} F 从 {_n(v0)} V 充到 {_n(level)} V 最早要 {_t(reach)}，题目要 {_t(float(ask['max']))} 内"
                f"（指标 {ask.get('id', '?')}）" + (f"；充电电流上限 {_n(i_ch)} A 本身就要 {_t(farad * (level - v0) / i_ch)}"
                                                 if i_ch is not None else ""))
        out.append({"kind": "charge_time", "tier": tier, "t_s": [0.0, reach], "text": text,
                    "lines": [_tier_words(ctx, tier) + "：", *lines]})
        break
    return out


def _reach(t, volts, level, bank) -> float:
    above = np.nonzero(volts >= level)[0]
    if len(above):
        k = int(above[0])
        if k == 0:
            return 0.0
        v1, v2 = volts[k - 1], volts[k]
        return float(t[k - 1] + (t[k] - t[k - 1]) * ((level - v1) / (v2 - v1) if v2 > v1 else 1.0))
    # not there by the end: at the last interval's rate
    v1, v2 = float(volts[-2]), float(volts[-1])
    rate = 0.5 * bank["farad"] * (v2 ** 2 - v1 ** 2) / (t[-1] - t[-2]) if len(t) > 1 else 0.0
    if rate <= 0:
        return math.inf
    return float(t[-1] + 0.5 * bank["farad"] * (level ** 2 - v2 ** 2) / rate)


def _supplying(ctx):
    """Per interval: the bank gives to the load in at least one count (the load above what the input gives)."""
    p = ctx["p"]["design"]
    need = (p[:-1] + p[1:]) / 2 > ctx["in"]["design"]
    return need if need.any() else None


def _bus_word(bus) -> str:
    """What the load hangs on, in the words of the problem."""
    return "输出线电压" if bus["three"] else "输出电压" if bus["ac"] else "母线"


def _resistive(load, vbus) -> str:
    """The P = V²/R of a purely resistive load, with the phase share of a star bank shown."""
    ohm = 1 / load["siemens"]
    if load["share"] == 1.0:
        return f"，电阻 {_n(ohm)} Ω：{_n(vbus)}² / {_n(ohm)}"
    return f"，星接电阻并联 {_n(ohm)} Ω：({_n(vbus)} / √3)² / {_n(ohm)}"


def _facts(ctx) -> list[str]:
    """What the budget added up, one line each, whatever the verdict."""
    t, bus, bank, load = ctx["t"], ctx["bus"], ctx["bank"], ctx["load"]
    p = ctx["p"]["ideal"]
    peak = float(np.max(p))
    at = float(t[int(np.argmax(p))])
    amps = peak / bus["low"] if not load["siemens"] else None
    facts = [f"负载最大 {_n(peak)} W（" + (f"{_n(amps)} A × " if amps else "") + f"{_bus_word(bus)} {_n(bus['low'])} V，{_t(at)}）"]
    if ctx["i_max"] is not None:
        v_in = float(np.max(ctx["level"], initial=0.0))
        facts.append(f"输入最多 {_n(v_in * ctx['i_max'])} W（{_n(ctx['i_max'])} A × {_n(v_in)} V，{ctx['i_from']}，不计损耗）")
    else:
        facts.append("输入没有电流上限")
    facts += ctx["slack_lines"]
    segs = _off_segments(ctx)
    if segs:
        facts.append("输入断开：" + "、".join(_span(t[a], t[b + 1]) for a, b in segs[:3]) + ("等" if len(segs) > 3 else ""))
    if bank:
        usable = max(0.0, 0.5 * bank["farad"] * (bank["v0"] ** 2 - bank["floor"] ** 2))
        facts.append(f"储能 {bank['id']} {_n(bank['farad'])} F：起始 {_n(bank['v0'])} V，下限 {_n(bank['floor'])} V"
                     f"（{bank['floor_from']}）" + (f"，上限 {_n(bank['top'])} V（{bank['top_from']}）" if bank["top"] is not None else "")
                     + f"，起始到下限可用 ½ × {_n(bank['farad'])} × ({_n(bank['v0'])}² − {_n(bank['floor'])}²) = {_n(usable)} J")
        supplying = _supplying(ctx)
        # from the first stretch this design charges at a rate nothing gives, its walked volts are not its own
        unknown = np.flatnonzero(ctx["walk"]["design"]["unknown"])
        if supplying is not None and len(unknown):
            supplying = supplying.copy()
            supplying[unknown[0]:] = False
        if supplying is not None and supplying.any():
            low = float(np.nanmin(np.where(supplying, ctx["walk"]["design"]["volts"][1:], np.nan)))
            facts.append(f"储能出力时最低约 {_n(low)} V（按这版设计算：{_design_params(ctx)}）")
        if segs:
            a, b = segs[0]
            held = _held(ctx, "design", a, b)
            if ctx.get("pending"):
                facts.append(ctx["pending"])
            elif _waveform_only(ctx):
                facts.append(f"第一次断开后储能至少能撑 {_t(held)}，已够（按起始 {_n(bank['v0'])} V 算，没计断开前这版设计"
                             f"充进去的电：它的充电快慢不知道，{_design_params(ctx)}；不计损耗的上限 {_t(_held(ctx, 'ideal', a, b))}）")
            elif b + 2 < len(t) and held >= t[b + 1] - t[a]:
                facts.append(f"第一次断开的 {_t(t[b + 1] - t[a])} 储能全程撑住（按这版设计算：{_design_params(ctx)}）")
            else:
                facts.append(f"第一次断开后储能约能撑 {_t(held)}（按这版设计算：{_design_params(ctx)}；"
                             f"不计损耗的上限 {_t(_held(ctx, 'ideal', a, b))}）")
        for ask in ctx["scope"]:
            if ctx["own_case"] and ask.get("quantity") == "charge_time" and _real(ask.get("level")) \
                    and not ask.get("after") and bank["v0"] < float(ask["level"]):
                facts.append(_charge_fact(ctx, ask))
                break
    return facts


# ---------------------------------------------------------------- the plan: every case of the spec
def for_plan(table: dict, spec: dict | None) -> list[dict]:
    """The budget of every case of the spec, each built from the circuit the way run_design_cases builds it
    ({"case", "label", "budget"}); the circuit as it is set up when there is no spec or its cases cannot be
    built.  Cases with nothing to account (no storage, no input limit) are left out."""
    from .layout import Layout
    from .pipeline import LayoutRejected
    rows = []
    if spec and isinstance(spec.get("indicators"), list):
        from . import design_spec, spec_run
        try:
            layout = Layout.from_dict(table)
            bench = spec_run.bench_of(layout)
            layout, bench = spec_run.measured_load(layout, bench)
            cases = design_spec.cases(spec)
        except (ValueError, KeyError, TypeError, AttributeError, SpiceError, LayoutRejected):
            cases = []
        inds = {i.get("id"): i for i in spec["indicators"] if isinstance(i, dict)}
        names = {}
        for case in cases:
            conds = tuple(dict.fromkeys(str(inds[i].get("condition")) for i in case.indicators if i in inds))
            names.setdefault(conds, []).append(case.id)
        for case in cases:
            conds = tuple(dict.fromkeys(str(inds[i].get("condition")) for i in case.indicators if i in inds))
            label = "、".join(conds) + (f"（{case.id}）" if len(names[conds]) > 1 else "")
            try:
                # the budget never runs the solver: the run's output-size limit does not apply
                lay, ctx = spec_run.apply_case(layout, bench, case.values, spec, check_rows=False)
            except (ValueError, KeyError, TypeError, AttributeError, SpiceError, LayoutRejected) as exc:
                rows.append({"case": case.id, "label": label, "budget": {
                    "verdict": "unchecked", "conflicts": [], "lines": [], "facts": [f"能量账未核：工况搭不起来（{exc}）"],
                    "note": f"能量账未核：工况搭不起来（{exc}）"}})
                continue
            got = account(lay.to_dict(), spec, [inds[i] for i in case.indicators if i in inds], speedup=ctx["k"])
            if got:
                rows.append({"case": case.id, "label": label, "budget": got})
    if not rows:
        got = account(table, spec)
        if got:
            rows.append({"case": None, "label": "按电路现在的设置", "budget": got})
    return rows


def plan_facts(rows: list[dict], limit: int = 3) -> tuple[list[str], dict | None]:
    """(fact lines for the design review, the worst conflict or None); pending cases remain unconfirmed."""
    order = {"impossible": 0, "tight": 1, "unchecked": 2, "ok": 3}
    bad = sorted((r for r in rows if r["budget"]["verdict"] in ("impossible", "tight")),
                 key=lambda r: order[r["budget"]["verdict"]])
    lines = [f"能量账（工况 {r['label']}）：{r['budget']['summary'].removeprefix('能量账：')}" for r in bad[:limit]]
    if len(bad) > limit:
        lines.append(f"能量账：另有 {len(bad) - limit} 个工况同样算不过来")
    unchecked = [r for r in rows if r["budget"]["verdict"] == "unchecked"]
    lines += [f"能量账（工况 {r['label']}）未核：{r['budget']['note'].partition('：')[2]}" for r in unchecked[:2]]
    # a case whose hold-up this design can only show on the waveform keeps saying so in the summary
    waiting = [r for r in rows if r["budget"]["verdict"] in ("pending", "ok") and r["budget"].get("pending")]
    # Older reports used verdict=ok plus pending; keep their deferred conclusion on reopening too.
    for heading in dict.fromkeys(r["budget"].get("pending_text", PENDING_TEXT) for r in waiting):
        group = [r for r in waiting if r["budget"].get("pending_text", PENDING_TEXT) == heading]
        lines.append(f"能量账：工况 {'、'.join(r['label'] for r in group[:4])}{' 等' if len(group) > 4 else ''}"
                     f"：{heading}（{group[0]['label']}：{group[0]['budget']['pending']}）")
    fine = [r for r in rows if r["budget"]["verdict"] == "ok" and not r["budget"].get("pending")]
    if fine:
        lines.append(f"能量账：工况 {'、'.join(r['label'] for r in fine[:4])}{' 等' if len(fine) > 4 else ''}算得过来"
                     + (f"（{fine[0]['label']}：{fine[0]['budget']['summary'].removeprefix('能量账：够。')}）"
                        if len(fine) == 1 else ""))
    return lines, (bad[0] if bad else None)
