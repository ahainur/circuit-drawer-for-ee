"""Whether a storage_bus input-current limit holds over the run actually set up.

``add_control_loop`` (kind storage_bus with input_current_max) sizes the limiter's margin for a load step
and for the source resistance falling (a bypass across an input resistor closing), and writes what it
sized into the table's ``input_limit`` section.  Load steps, switch schedules and the load itself are
often set later (set_simulation, a design-spec case), so before a run the same averaged loops are
stepped through the run's own timeline: the load source's wave and every scheduled switch between the
input source and the bus, with the bus capacitor's charge carried from one event to the next.  The
largest 1 ms moving average of the input current is compared with the limit.

The limit is only claimed where this model covers the run.  Events it does not cover are reported
instead, and the circuit may still be simulated as a diagnostic run:

1. the input path closing again after it was open (a reconnect, or an input that starts open): the bus
   has fallen to its reference and recharges through the input with nothing to slow it; that needs a
   precharge circuit or its own check of the reconnect current;
2. the input path cut by switches held off for the whole run: there is no input to limit;
3. a switch on the input path driven by PWM or the controller, a load wave other than dc, step, steps
   or pulse, or an input source that is not dc.

Before any of that, the run's energy budget (energy_budget.py) is added up: when the load, the input's
limit and what the storage holds above its floor cannot hold at the same time at all, the check says so
with the sums and stops there (no controller can hold this limit; the owner decides), instead of "check
the waveform".
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

from . import control_design as cd
from .spice import SpiceError, number, source_contact, steps_table, switch_state

SECTION = "input_limit"
AVERAGE_SPAN = 1e-3          # the contest problems judge the input current as a 1 ms moving average
STEPS_PER_PERIOD = 100       # time steps of the averaged model per switching period (as control_loops._shave_step)
SETTLE_SPANS = 4             # an event cluster runs this many 1 ms spans past the bus settling (6 tau)
CLUSTER_GAP_MIN = 0.01       # events closer than max(this, the cluster run) are stepped together
TIMELINE_MAX = 0.5           # s of event clusters stepped at most; longer schedules are not covered


# ---------------------------------------------------------------- the averaged limiter on a timeline
def timeline(model: dict, *, i_set: float, c_bus: float, dt: float, load: np.ndarray, inv_r: np.ndarray,
             k_plant: np.ndarray, k_ctrl: np.ndarray) -> dict:
    """Step the averaged limiter through ``load`` (A, deviation from the first sample's load) and
    ``inv_r`` (1/source resistance, 1/Ohm; 0 while the input is open), one row per lane.

    Every lane starts where the limiter holds the input at ``i_set`` with the first sample's
    resistance: the bus sits I_set R_0 below the source.  The bus is a capacitor charged through the
    source resistance, C dv/dt = i_in - load - k i_L, stepped implicitly in v so a small resistance does
    not need a smaller step.  The limiter and current loop are those of the generated controller
    (feedback i_L + g (I_set - i_in) or feed-forward (I_set - i_load)/k + one-sided trim; current PI
    clamped at +-u_max, its integrator held while clamped, after the PWM delay).  Returns per lane the
    largest 1 ms moving average of the input current (A, absolute) and the time its window ends."""
    lanes, steps = load.shape
    mode = model["mode"]
    l, kp, ki, u_max = model["l"], model["kp"], model["ki"], model["u_max"]
    g, kt, trim_min = model.get("g", 0.0), model.get("kt", 0.0), model.get("trim_min", 0.0)
    tau_f, i_dis, i_ch = model.get("tau_f", 0.0), model["i_dis"], model["i_ch"]
    lag = max(1, round(cd.PWM_DELAY / model["fs"] / dt))
    span = max(1, round(AVERAGE_SPAN / dt))
    r0_i = i_set / np.where(inv_r[:, 0] > 0, inv_r[:, 0], np.inf)        # I_set R_0: the bus drop at the start
    il = np.zeros(lanes); x = np.zeros(lanes); trim = np.zeros(lanes); w = np.zeros(lanes); meas = np.zeros(lanes)
    pipe = np.zeros((lag, lanes)); ring = np.full((span, lanes), i_set); total = np.full(lanes, i_set * span)
    worst = np.full(lanes, -np.inf); at = np.zeros(lanes)
    a_f = min(1.0, dt / tau_f) if tau_f else 1.0
    for n in range(steps):
        ld, ir = load[:, n], inv_r[:, n]
        ref = il - g * meas if mode == "feedback" else -ld / k_ctrl + trim
        ref = np.clip(ref, -i_dis, i_ch)
        e = ref - il
        u = kp * e + x
        uc = np.clip(u, -u_max, u_max)
        free = (uc == u) | ((u > u_max) & (e < 0)) | ((u < -u_max) & (e > 0))
        x = np.where(free, x + ki * e * dt, x)
        late = pipe[n % lag].copy()
        pipe[n % lag] = uc
        il = il + late / l * dt
        # bus: C dw/dt = (I_set R_0 - w)/R - I_set - load - k i_L, implicit in w
        w = (w + dt / c_bus * (r0_i * ir - i_set - ld - k_plant * il)) / (1 + dt * ir / c_bus)
        i_in = (r0_i - w) * ir
        meas = meas + ((i_in - i_set) - meas) * a_f
        if mode != "feedback":
            trim = np.clip(trim - kt * meas * dt, trim_min, 0.0)
        slot = n % span
        total += i_in - ring[slot]
        ring[slot] = i_in
        mean = total / span
        better = mean > worst
        worst = np.where(better, mean, worst)
        at = np.where(better, (n + 1) * dt, at)
    return {"worst": worst, "at": at}


def step_of(model: dict) -> float:
    return 1 / (model["fs"] * STEPS_PER_PERIOD)


def settle(model: dict, tau: float) -> float:
    return 6 * tau + SETTLE_SPANS * AVERAGE_SPAN


# ---------------------------------------------------------------- the run's own timeline
def _load_points(cfg: dict, label: str, stop: float) -> list[tuple[float, float]] | None:
    """The load source's value as PWL points over [0, stop]; None for a wave not covered here."""
    dc = number(cfg.get("dc", "0"), f"{label}.dc")
    wave = cfg.get("wave")
    if not wave:
        return [(0.0, dc), (stop, dc)]
    kind = wave.get("kind") if isinstance(wave, dict) else None
    if kind == "steps":
        return steps_table(wave, label, stop)
    if kind == "step":
        v = {k: number(wave[k], f"{label}.wave.{k}") for k in ("initial", "final", "delay", "rise")}
        pts = [(0.0, v["initial"]), (v["delay"], v["initial"]), (v["delay"] + v["rise"], v["final"])]
    elif kind == "pulse":
        v = {k: number(wave[k], f"{label}.wave.{k}")
             for k in ("initial", "final", "delay", "rise", "fall", "width", "period")}
        pts, t = [(0.0, v["initial"])], v["delay"]
        while t < stop and len(pts) < 20000:
            pts += [(t, v["initial"]), (t + v["rise"], v["final"]), (t + v["rise"] + v["width"], v["final"]),
                    (t + v["rise"] + v["width"] + v["fall"], v["initial"])]
            t += v["period"] if v["period"] > 0 else math.inf
        if t < stop:
            return None
    else:
        return None
    times, values = zip(*pts)
    return [p for p in pts if p[0] < stop] + [(stop, float(np.interp(stop, times, values)))]


def _schedule(cfg: dict, label: str):
    """[(t, on)] of a switch held or switched at listed instants; None for PWM or controller drive."""
    try:
        got = switch_state(cfg, label)
    except SpiceError:
        return None
    return None if got is None else [(t, level > 0.5) for t, level in got]


def check(table: dict, spec: dict | None = None, indicators=None, *, speedup: float = 1.0) -> dict | None:
    """The input-limit check of a table carrying an ``input_limit`` section, or None without one.

    {"guaranteed": bool, "limit_a", "setpoint_a", "worst_1ms_a", "window_s": [start, end], "events":
    [...], "problems": [...], "note"}: guaranteed only when every event of the run is covered and the
    largest 1 ms average stays within the limit.  spec, indicators, speedup: what the energy budget takes
    its limits from (energy_budget.account)."""
    if SECTION not in table:
        return None
    try:
        return _check(table, table[SECTION], spec, indicators, speedup)
    except (KeyError, IndexError, TypeError, ArithmeticError, ValueError) as exc:
        # Imported candidates and partially edited simulations can lack the generated sizing data.
        reason = f"输入限流核算所需的参数无效或不完整（{exc}），请核对工况并重新生成限流控制器"
        return {"guaranteed": False, "problems": [reason], "note": reason, "events": [],
                "worst_1ms_a": None, "window_s": None}


def _check(table: dict, sec: dict, spec=None, indicators=None, speedup: float = 1.0) -> dict:
    from . import control_loops as cl
    sim = table.get("simulation") or {}
    comps = sim.get("components") or {}
    nets, els = table.get("netlist") or {}, {e["id"]: e for e in table.get("elements", [])}
    ground = nets.get(sim.get("ground", ""))
    model, limit, i_set = sec["model"], float(sec["limit"]), float(sec["setpoint"])
    if not (math.isfinite(limit) and 0 < i_set <= limit):
        raise ValueError("限流设定值必须为正数且不超过输入电流上限")
    out = {"guaranteed": False, "limit_a": limit, "setpoint_a": i_set, "events": [], "problems": []}
    if problem := cl.storage_pwm_problem(table, sec.get("storage") or {}):
        out["problems"].append(problem)
        return _finish(out)
    try:
        stop = number((sim.get("transient") or {}).get("stop"), "transient.stop")
    except (SpiceError, TypeError, ValueError):
        out["problems"].append("仿真没有结束时间（simulation.transient.stop）")
        return _finish(out)
    # ---- the energy budget first: no controller holds a limit the load and the storage cannot let it hold
    from .energy_budget import account
    energy = account(table, spec, indicators, speedup=speedup)
    # a shortfall from this design's discharge limit is this preflight's own discharge check, said below
    if energy and energy.get("kind") == "input_limit" and energy["verdict"] in ("impossible", "tight") \
            and (energy.get("conflicts") or [{}])[0].get("cause") != "discharge":
        out["energy"] = {k: energy[k] for k in ("verdict", "summary", "advice", "lines")}
        out["problems"].append(energy["summary"].replace("能量账：", "按能量账，", 1) + "。" + energy["advice"])
        if energy["verdict"] == "impossible":
            return _finish({**out, "worst_1ms_a": None, "window_s": None})
    source, load_id = sec.get("source"), sec.get("load")
    caps = [c for c in sec.get("bus_capacitors", []) if c in els]
    bus_net = nets.get(f"{caps[0]}.a") if caps else None
    if bus_net == ground and caps:
        bus_net = nets.get(f"{caps[0]}.b")
    if source not in els or load_id not in els or not caps or bus_net is None:
        out["problems"].append("生成限流时记下的输入源、负载或母线电容已不在图中：重新 add_control_loop")
        return _finish(out)
    try:
        c_bus = sum(number(comps.get(c, {}).get("value"), "F") for c in caps)
    except (SpiceError, TypeError, ValueError):
        out["problems"].append("母线电容没有可读的容值")
        return _finish(out)
    src_cfg = comps.get(source, {})
    if src_cfg.get("wave"):
        out["problems"].append(f"{source} 的电压按波形变化：自动限流只核算直流输入，这次运行不给 {limit:g} A 的保证")
    # ---- the input path over time
    net = cl._input_network(sim, nets, els, ground, source, bus_net)
    if bus_net in net["start"]:
        sched = {}
    else:
        sched = {}
        for eid, *_ in net["coming"]:
            got = _schedule(comps.get(eid, {}), eid)
            if got is None:
                if abs(cl._network_ohm(net, bus_net, {e[0] for e in net["coming"]}) -
                       cl._network_ohm(net, bus_net, {e[0] for e in net["coming"] if e[0] != eid})) > 1e-12:
                    out["problems"].append(f"{eid} 在输入路径上由 PWM 或控制器驱动，源阻抗不定：这次运行不给 {limit:g} A 的保证")
                    return _finish(out)
                got = [(0.0, True)]
            sched[eid] = got
    # a case's power loss without an input switch opens the bench's contact on the source itself
    contact = (source_contact(src_cfg, source) or ([],))[0] if els[source]["kind"] == "V" else []
    times = sorted({0.0, *[t for s in sched.values() for t, _ in s if 0 < t < stop],
                    *[t for t, _ in contact if 0 < t < stop]})

    def ohm_at(t):
        if contact and not [lv for tt, lv in contact if tt <= t][-1]:
            return math.inf
        if bus_net in net["start"]:
            return net["own"]
        on = {eid for eid, s in sched.items() if [lv for tt, lv in s if tt <= t][-1]}
        return cl._network_ohm(net, bus_net, on)
    seg = [(t, ohm_at(t)) for t in times]                       # resistance from each instant on
    if not math.isfinite(seg[0][1]) and all(not math.isfinite(r) for _, r in seg):
        off = [e[0] for e in net["off"]]
        out["problems"].append(f"{source} 到母线全程没有输入通路" + (f"（{'、'.join(off)} 常断）" if off else "")
                               + "：没有输入电流可限，不给限流结论")
        return _finish(out)
    for (t0, r0), (t1, r1) in zip(seg, seg[1:]):
        if math.isfinite(r1) and r1 != r0:
            out["events"].append({"t_s": t1, "kind": "source", "ohm": [r0 if math.isfinite(r0) else None, r1]})
        if math.isfinite(r1) and not math.isfinite(r0):
            out["problems"].append(
                f"{t1 * 1e3:.4g} ms 输入通路重新接通：断开期间母线降到给定，接通时母线电容经输入直接补充电，"
                f"自动限流压不住这一冲击。需要预充电路，或单独核验重接电流；这次运行只作诊断，不给 {limit:g} A 的保证")
    if not math.isfinite(seg[0][1]):
        return _finish(out)
    # ---- the load over time
    try:
        pts = _load_points(comps.get(load_id, {}), load_id, stop) if els[load_id]["kind"] == "I" else None
    except (SpiceError, KeyError, TypeError, ValueError):
        pts = None
    if els[load_id]["kind"] == "R":
        # With the input connected, its open-circuit DC voltage bounds the nominal resistive load.
        load_a = number(src_cfg["dc"], "V") / number(comps[load_id]["value"], "Ohm")
        pts = [(0.0, load_a), (stop, load_a)]
    if pts is None:
        out["problems"].append(f"{load_id} 的波形不是常值、阶跃、多段阶跃或脉冲：没有核算，这次运行不给 {limit:g} A 的保证")
        return _finish(out)
    sign = float(sec.get("load_sign", 1)) if els[load_id]["kind"] == "I" else 1
    lt, lv = np.array([p[0] for p in pts]), sign * np.array([p[1] for p in pts])
    # The deviation model starts from a regulated operating point. If absolute demand exceeds the
    # discharge headroom at either designed storage voltage, that starting assumption cannot hold.
    changes = [float(lt[i]) for i in range(1, len(lt)) if lv[i] != lv[i - 1]]
    # ---- the discharge the under-voltage stop still allows: at the lowest storage voltage this run can
    # reach, starting from its own initial voltage and drained by every load above the input setpoint
    taus = [r * c_bus for _, r in seg if math.isfinite(r)]
    run = settle(model, max(taus))
    marks = sorted({*(e["t_s"] for e in out["events"] if e["kind"] == "source"), *changes})
    clusters = []
    for t in marks:
        if clusters and t - clusters[-1][1] <= max(CLUSTER_GAP_MIN, run):
            clusters[-1][1] = t
        else:
            clusters.append([t, t])
    # A settled plateau still drains the bank. An earlier transient sees only the charge
    # drawn by the end of its own window; reserve the full-run bound for sustained demand.
    ends = [min(b + run, stop) for _, b in clusters] + [stop]
    allowed = _storage_allowed(sec, comps, lt, lv, i_set, ends, out)
    if allowed is None:
        return _finish({**out, "worst_1ms_a": None, "window_s": None})
    support_a = min(model["k_ends"]) * allowed[-1]
    if max(lv) > i_set + support_a:
        out["problems"].append(f"负载达到 {max(lv):.4g} A，超过输入设定 {i_set:g} A 加储能"
                               f"能提供的母线放电电流 {support_a:.4g} A。当前限流模型不能保证，需核验实际波形")
        return _finish({**out, "worst_1ms_a": None, "window_s": None})
    out["events"] += [{"t_s": t, "kind": "load"} for t in sorted({lt[i - 1] for i in range(1, len(lt))
                                                                  if lv[i] != lv[i - 1]})]
    # ---- event clusters: stepped from the steady limit before their first event
    dt = step_of(model)
    if not marks:
        return _finish({**out, "worst_1ms_a": None if out["problems"] else i_set, "window_s": None,
                        "guaranteed": not out["problems"]})
    if any(r == 0 for _, r in seg):
        out["problems"].append("输入路径含零源阻抗，当前母线电容充放电模型不能核算该时序，需核验实际波形")
        return _finish({**out, "worst_1ms_a": None, "window_s": None})
    if sum(b - a + run for a, b in clusters) > TIMELINE_MAX:
        out["problems"].append(f"事件太密（{len(marks)} 次负载或开关变化）：自动核算只走 {TIMELINE_MAX:g} s，"
                               f"这次运行不给 {limit:g} A 的保证")
        return _finish(out)
    k_ends = np.array(model["k_ends"], dtype=float)
    k_ctrl = k_ends if model.get("measured") else np.full(len(k_ends), k_ends[0])
    best = (-math.inf, None)
    lead = AVERAGE_SPAN
    for (a, b), i_dis in zip(clusters, allowed):
        t0 = max(0.0, a - lead)
        grid = t0 + dt * np.arange(int((min(b + run, stop) - t0) / dt) + 1)
        initial_load = np.interp(t0, lt, lv)
        load = np.interp(grid, lt, lv) - initial_load
        inv = [1 / r if math.isfinite(r) else 0.0 for r in map(ohm_at, _edges(grid, times))]
        inv_r = _expand(grid, times, inv)
        if inv_r[0] == 0:
            continue
        # timeline uses current deviations from the regulated starting point. Translate the
        # absolute bank limits to that same origin (positive inductor current charges the bank).
        initial_il = np.clip((i_set - initial_load) / k_ends, -i_dis, model["i_ch"])
        bounds = {**model, "i_dis": i_dis + initial_il, "i_ch": model["i_ch"] - initial_il}
        got = timeline(bounds, i_set=i_set, c_bus=c_bus, dt=dt, load=np.tile(load, (len(k_ends), 1)),
                       inv_r=np.tile(inv_r, (len(k_ends), 1)), k_plant=k_ends, k_ctrl=k_ctrl)
        i = int(np.argmax(got["worst"]))
        if got["worst"][i] > best[0]:
            end = t0 + float(got["at"][i])
            best = (float(got["worst"][i]), [end - AVERAGE_SPAN, end])
    out["worst_1ms_a"] = best[0] if best[1] else (None if out["problems"] else i_set)
    out["window_s"] = best[1]
    out["guaranteed"] = not out["problems"] and out["worst_1ms_a"] <= limit
    if not out["problems"] and not out["guaranteed"]:
        combined = {"source", "load"} <= {event["kind"] for event in out["events"]}
        reason = "负载和开关事件挨得太近，" if combined else ""
        out["problems"].append(
            f"按这次的负载和开关时序，输入电流 1 ms 平均预计最高 {out['worst_1ms_a']:.6g} A"
            f"（{best[1][0] * 1e3:.4g}～{best[1][1] * 1e3:.4g} ms），超过上限 {limit:g} A。{reason}"
            "自动整定的余量不够，请核对负载、开关时序和整定余量")
    return _finish(out)


def _storage_allowed(sec, comps, lt, lv, i_set, ends, out) -> list[float] | None:
    """Available discharge current at each window end, including the simulation stop."""
    from .load_rating import storage_supply
    st = sec.get("storage")
    if not isinstance(st, dict):
        out["problems"].append("生成限流时没有记下储能和欠压降额带，欠压余量未核：重新 add_control_loop；"
                               f"这次运行不给 {float(sec['limit']):g} A 的保证")
        return None
    bank = comps.get(st["id"], {})
    initial = bank.get("initial")
    if initial in (None, ""):
        out["problems"].append(f"储能 {st['id']} 没有给初始电压，欠压余量未核：set_simulation 给 initial；"
                               f"这次运行不给 {float(sec['limit']):g} A 的保证")
        return None
    v0 = number(initial, f"{st['id']}.initial")
    # this run's own bank (a case may set another capacitance than the one the controller was made on); the
    # port capacitor in front of it is left out, which only makes the drop larger
    farad = bank.get("value")
    farad = number(farad, f"{st['id']}.value") if farad not in (None, "") else st["farad"]
    esr = number(bank.get("series_resistance") or 0, f"{st['id']}.series_resistance")
    if esr < 0 or farad <= 0 or not st["uv_band"] > 0:
        raise ValueError("储能容值和欠压降额带须大于零，串联电阻须非负")
    # Every PWL interval counts, including a sustained final load. Clipping the endpoints
    # conservatively bounds the positive area across a setpoint crossing. Do not credit recharge.
    grid = np.union1d(lt, ends)
    excess = np.maximum(np.interp(grid, lt, lv) - i_set, 0.0)
    charge = np.r_[0.0, np.cumsum((excess[1:] + excess[:-1]) / 2 * np.diff(grid))]
    # Bank current is at most inductor current; k_min is the smallest bus current per inductor amp.
    v_cap = v0 - charge[np.searchsorted(grid, ends)] / (min(sec["model"]["k_ends"]) * farad)
    # The UV loop sees the terminal: I <= I_dis * (Vcap - ESR*I - Vmin) / band.
    # Solving with full inductor current through the ESR also covers a PWM-connected bank.
    effective_band = st["uv_band"] + esr * st["discharge_current"]
    sizing = {**st, "uv_band": effective_band}
    currents = [storage_supply(sizing, v)[0] for v in v_cap]
    allowed = currents[-1]
    v_low = v_cap[-1] - esr * allowed
    if allowed < st["discharge_current"]:
        out["events"].append({"t_s": 0.0, "kind": "storage", "v_start": v0, "v_low": v_low, "allowed_a": allowed})
        out.setdefault("derated", []).append(
            f"储能起始 {v0:g} V、这段最低约 {v_low:.4g} V，在欠压降额带（{st['vstorage_min']:g}～"
            f"{st['vstorage_min'] + st['uv_band']:.4g} V）内，放电只允许 {allowed:.4g} A（上限 {st['discharge_current']:g} A）")
    return currents


def _edges(grid, times):
    """The resistance segment of each grid point, as the time of its segment start."""
    idx = np.searchsorted(np.array(times), grid, side="right") - 1
    return [times[i] for i in idx[np.r_[True, idx[1:] != idx[:-1]]]]


def _expand(grid, times, values):
    idx = np.searchsorted(np.array(times), grid, side="right") - 1
    first = np.r_[True, idx[1:] != idx[:-1]]
    seg = np.cumsum(first) - 1
    return np.array(values)[seg]


def _finish(out: dict) -> dict:
    limit = out["limit_a"]
    if out["guaranteed"]:
        out["note"] = (f"输入限流核算：按这次的负载和开关时序，1 ms 平均最高约 {out['worst_1ms_a']:.4g} A，"
                       f"不超过 {limit:g} A（平均模型预测；以仿真波形为准）")
    else:
        out["note"] = "输入限流核算：" + "；".join(out["problems"])
    if out.get("derated"):
        out["note"] += "。" + "；".join(out["derated"])
    return out
