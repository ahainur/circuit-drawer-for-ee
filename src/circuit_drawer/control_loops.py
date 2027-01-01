"""Controllers bound to a drawn circuit: PFC + three-phase inverter, and current sharing.

``tune_controller`` gives gains and, for dc-dc, a diagram on its own.  The two
structures here need more than one PWM output and measurement points on a
specific circuit, so they start from the circuit table:

    pfc_inverter3    single-phase PFC (fast leg, line-frequency leg, boost
                     inductor) feeding a three-phase inverter with an LC filter.
                     Average-current PFC: bus-voltage PI -> current amplitude,
                     times v_s/Vpk -> inductor-current PI -> voltage across the
                     inductor; the fast leg's duty is (v_s - u)/v_dc, plus 1 on
                     the negative half cycle where the line leg's upper switch
                     is on.  Inverter: Park of the capacitor voltages, d/q
                     voltage PI with the d reference fed forward, inverse Park,
                     SVPWM on the measured bus.
    current_sharing  n buck modules in parallel on one output: a voltage PI
                     gives the total current, k_j (normalised ratio) splits it,
                     one inductor-current PI per module sets that module's duty.

Each returns the circuit with an inline ``closed_loop`` section (probes added
where missing, switch timing set for the modulators) and the control diagram
as its own table, so the diagram can be drawn and the circuit simulated.
"""
from __future__ import annotations

import copy
import inspect
import json
import math
from fractions import Fraction

from . import control_design as cd
from .layout import Layout
from .long_run import MAX_ROWS
from .sim_setup import _HIGH_LOW, _legs
from .spice import number

KINDS = ("pfc_inverter3", "current_sharing", "storage_bus", "generic")
FREQUENCY_SCALE = 6.283185307     # 2*pi: the dq controller's frequency input w0 is in rad/s
EDGE = "50n"
DEAD = "100n"


class LoopError(ValueError):
    pass


# ---------------------------------------------------------------- helpers
def _sub(ident: str) -> str:
    """S1H -> S_{1H}, Lb -> L_{b}."""
    head = ident[0]
    return f"{head}_{{{ident[1:]}}}" if len(ident) > 1 else head


def _tag(i, x, y, text, style="meas", w=0.8):
    return {"id": i, "type": "tag", "style": style, "at": [x, y], "size": [w, 0.5], "text": text}


def _blk(i, x, y, text, w=1.0, h=0.5):
    return {"id": i, "type": "block", "at": [x, y], "size": [w, h], "text": text}


def _sum(i, x, y, signs):
    return {"id": i, "type": "sum", "at": [x, y], "signs": signs}


def _r(v: float, digits: int = 4) -> float:
    return float(f"{v:.{digits}g}")


def _nets(table: dict) -> dict[str, str]:
    nets = table.get("netlist") or {}
    if not nets:
        raise LoopError("电路还没有网表：先 update_netlist")
    return nets


def _sim(table: dict) -> dict:
    sim = table.get("simulation")
    if not isinstance(sim, dict) or "components" not in sim:
        raise LoopError("电路还没有仿真参数：先 set_simulation(fill_defaults=true)")
    return sim


def _value(sim: dict, ident: str, key: str = "value", unit: str = "") -> float:
    try:
        return number(sim["components"][ident][key], f"{ident}.{key}")
    except (KeyError, TypeError, ValueError) as exc:
        raise LoopError(f"{ident}.{key} 没有数值，先用 set_simulation 设定") from exc


def _on(nets: dict, elements: dict, net: str, kind: str) -> list[str]:
    """Element ids of ``kind`` with a pin on ``net``, in drawing order."""
    return [eid for eid, e in elements.items() if e["kind"] == kind
            and any(nets.get(f"{eid}.{p}") == net for p in e["pins"])]


# A fixed controller reads its parts off the circuit (the storage converter's inductor, the PFC's boost
# inductor, the sharing modules, the load).  The outside model draws circuits of its own (2026-12-03: an
# input stage in front of the storage converter, two inductors on leg midpoints), so every part found this
# way can also be named in params, is taken on its own only when the circuit has exactly one candidate,
# and otherwise the refusal lists the candidates and the parameter that names one.
def _ambiguous(what: str, param: str, found: list[tuple[str, str]], *, example: str | None = None,
               extra: str = "") -> LoopError:
    """The refusal for a part the circuit does not single out: each candidate with what tells it apart,
    and the parameter, written as it is passed, that names one."""
    listed = "；".join(f"{eid}（{desc}）" if desc else eid for eid, desc in found)
    example = example if example is not None else json.dumps(found[0][0], ensure_ascii=False)
    return LoopError(f"{what}有 {len(found)} 个候选：{listed}。用 params.{param} 指明，如 \"{param}\": {example}"
                     + (f"。{extra}" if extra else ""))


def _given(els: dict, eid, param: str, kinds: tuple[str, ...], what: str) -> str:
    """An id the model named in params, checked to be a part of one of ``kinds`` in the circuit."""
    if not isinstance(eid, str) or eid not in els or els[eid]["kind"] not in kinds:
        raise LoopError(f"params.{param} 须是图中{what}的 id，{eid!r} 不是")
    return eid


def _probe(sim: dict, wanted: dict) -> str:
    """The name of a probe equal to ``wanted`` (ignoring name), adding it when missing."""
    probes = sim.setdefault("probes", [])
    for p in probes:
        if {k: v for k, v in p.items() if k != "name"} == {k: v for k, v in wanted.items() if k != "name"}:
            return p["name"]
    names = {p["name"] for p in probes}
    name, k = wanted["name"], 2
    while name in names:
        name, k = f"{wanted['name']}_{k}", k + 1
    probes.append({**wanted, "name": name})
    return name


MAX_SWITCHING_STEPS = 50_000_000   # a switching run this long takes hours; use the average model
TRTOL = "0.03"     # ngspice truncation-error factor of a switching run's reading (see _transient)


def _step_for(period: float, stop: float) -> Fraction:
    """Largest 1-2-2.5-3-4-5 step <= period/50 that divides ``stop``."""
    limit = Fraction(period / 50).limit_denominator(10**12)
    s = Fraction(stop).limit_denominator(10**9)
    for exp in range(-5, -10, -1):
        for mant in (Fraction(5), Fraction(4), Fraction(3), Fraction(5, 2), Fraction(2), Fraction(1)):
            step = mant * Fraction(10) ** exp
            if step <= limit and (s / step).denominator == 1:
                return step
    raise LoopError("找不到合适的仿真步长")


def _record_step(step: Fraction, stop: float) -> Fraction:
    """Choose a whole multiple of the requested output interval that keeps at most a million rows."""
    s = Fraction(stop).limit_denominator(10**9)
    k = 1
    while s / (k * step) > MAX_ROWS or (s / (k * step)).denominator != 1:
        k += 1
    return k * step


def _carrier_offset(f_a: float, f_b: float) -> float:
    """A delay for carrier b that keeps its vertices away from carrier a's.

    Triangle vertices fall every half period; two carriers' vertices differ by
    multiples of g = gcd of the half periods, so half of g is the farthest they
    can be kept apart.  Vertices that coincide make ngspice stop with
    "timestep too small".
    """
    try:
        ha, hb = Fraction(1, 2) / Fraction(f_a).limit_denominator(1), Fraction(1, 2) / Fraction(f_b).limit_denominator(1)
        g = Fraction(math.gcd(ha.numerator * hb.denominator, hb.numerator * ha.denominator),
                     ha.denominator * hb.denominator)
        return float(g / 2)
    except (ValueError, ZeroDivisionError):
        return 0.37 / f_a


# Kept when a controller takes over a switch: how a drawn gate pin is driven (gate_drive internal, its
# voltage and threshold, Cgs/Cgd; without these a switch whose g pin is wired in the drawing cannot be
# driven at all) and the device's own capacitances and snubber (a datasheet Coss is what lets a hard-
# switched node without other capacitance start in ngspice; written from the datasheet, choose_parts does not).
GATE_WIRING = ("gate_drive", "gate_source", "gate_voltage", "gate_threshold", "gate_capacitance", "miller_capacitance")
DEVICE_PARASITICS = ("output_capacitance", "output_capacitance_esr", "snubber_resistance", "snubber_capacitance")


# A switching leg of pfc_inverter3 whose two switches have no output capacitance gets this one on its upper
# switch (12-11).  Without it the leg's midpoint has nothing but the switches and their body diodes: in a
# dead time around a current zero (an inverter leg's current crosses zero twice a cycle) it floats, and the
# nightly Windows out-of-box run of pfc_inverter3 (switching from zero, 0.25 s in ten parts) hung in a retry
# of part 3 or 4 on the inverter legs' midpoints and body diodes; the cloud run of the same check stopped
# three times (parts 4 and 6, "timestep too small") before smaller steps got through (census S41).  With
# 1 nF behind 100 ohm on each upper switch the cloud run stops nowhere and takes 380 s instead of 634 s;
# line voltages, bus, power and power factor read the same, the switched model loses 0.5 W more in Coss.
# Not given to current_sharing and storage_bus: their out-of-box runs never stopped, and with it they took
# 43% (269 s against 188 s) and 24% (397 s against 320 s) longer.
# 100 ohm as the generic kind's NPC legs (control_generic.NPC_COSS): a plain 1 nF (the generic kind's
# logic-leg precedent) also ran parts 1-5 without a stop, but discharged through the switch's 10 mOhm in
# picoseconds, and the parts under the tight read-out trtol stopped at the gate drive nodes over and over.
# On the upper switch only: two in series across a precharged bus capacitor start from contradicting
# voltages.  It is an ordinary table field: listed in the notes, exported with the circuit, replaced by a
# datasheet value the user writes (choose_parts writes ron, not the output capacitance).
LEG_COSS = {"output_capacitance": "1n", "output_capacitance_esr": "100"}


def _leg_coss(comps: dict, legs, model: str) -> list[str]:
    """Give LEG_COSS to the upper switch of each switching leg (upper, lower) where neither has an output
    capacitance; the upper switches that got it.  An averaged model has no midpoint to hold."""
    if model != "switching":
        return []
    added = []
    for upper, lower in legs:
        if any(number(comps.get(sw, {}).get("output_capacitance") or 0, f"{sw}.output_capacitance")
               for sw in (upper, lower)):
            continue
        comps.setdefault(upper, {}).update(LEG_COSS)
        added.append(upper)
    return added


def _leg_coss_note(added: list[str]) -> str:
    return (f"{'、'.join(added)} 没有输出电容，按 {LEG_COSS['output_capacitance']}F 串 "
            f"{LEG_COSS['output_capacitance_esr']} Ω 补上（output_capacitance、output_capacitance_esr，每个开关桥臂只补上管）："
            "桥臂中点只连着开关和体二极管时，电流过零的死区里中点悬空，开关模型会在换流处报积分步长过小或不再前进。"
            "1 nF 是小功率 MOSFET 的典型 Coss，每个桥臂多算 C·V²·f 的开关损耗（单相转三相 65 V 母线共约 0.5 W），"
            "随电路导出；选定器件后按器件手册改成实际值")


def _gate(old: dict, fs: float, delay: float = 0.0, *, model: str = "switching") -> dict:
    # an IGBT keeps its on-state knee (vce0): its simplified model needs it
    gate = {k: v for k, v in (old or {}).items()
            if k in ("ron", "roff", "model", "vce0", *GATE_WIRING, *DEVICE_PARASITICS)}
    gate.setdefault("ron", "10m")
    gate.setdefault("roff", "1G")
    gate.setdefault("model", "ideal_switch")
    if gate["model"] == "simplified_igbt":
        gate.setdefault("vce0", "1.5")
    if model == "switching":
        # The switching legs run at reltol 1m (see _transient). A body diode
        # with series resistance has an internal node that the loose
        # tolerance lets converge to a false solution: kiloamperes of
        # "reverse" diode current that drop the bus by ~5 V in 3 us. Without
        # RS the junction sits on the switch terminals and stays blocked.
        gate["diode_rs"] = "0"
    return {**gate, "frequency": f"{fs:g}", "duty": "0.5", "delay": f"{delay:.6g}", "rise": EDGE, "fall": EDGE}


def _transient(model: str, period: float, stop: float, *, paired_pwm: bool = False) -> dict:
    if model == "average":
        # averaged legs have no carrier to resolve; Gear keeps the long run fast
        return {"step": "5u", "stop": f"{stop:g}", "max_step": "5u", "gear_reltol": "1m"}
    step = _step_for(period, stop)
    s = Fraction(stop).limit_denominator(10**9)
    # Resolve complementary switching edges between samples of a full-resolution record.
    # Long cases keep their original whole-run cost. Two-stage runs set their own window step.
    max_step = step / 2 if paired_pwm and s / step <= MAX_ROWS else step
    steps = s / max_step
    if steps > MAX_SWITCHING_STEPS:
        raise LoopError(f"开关模型跑 {stop:g} s 需要 {float(steps):,.0f} 个积分步长（几小时）；"
                        "缩短 stop 或改用 average 模型")
    # The closed-loop switching legs need a looser relative tolerance to start.  At reltol 1m
    # ngspice's own truncation-error factor (7) lets a PWM edge fall anywhere in a step: the
    # switching ripple and the THD read several times too high (a 20 kHz grid inverter's current
    # THD 8.5 % against 0.65 % converged).  TRTOL keeps the solver on the edges; a run that cannot
    # start with it is run again with ngspice's factor (spice.run_deck says so in the result).
    out = {"step": f"{float(step):.6g}", "stop": f"{stop:g}", "max_step": f"{float(max_step):.6g}", "reltol": "1m"}
    if steps > 10**6:
        # A long switching run: split into parts of a million steps (long_run.py), allowing 60 s per
        # 100k steps. The settling part is recorded coarsely; the last stretch (up to half the run,
        # at most 500k rows) keeps every switching period resolved for reading, and only that
        # stretch follows the edges closely (trtol), up to TIGHT_TRTOL_SLOWDOWN times slower.
        from .spice import TIGHT_TRTOL_SLOWDOWN
        coarse = _record_step(step, stop)
        start = 0
        if coarse > step:
            window = min(s / 2, 500_000 * step)
            start = ((s - window) // coarse) * coarse
            out.update(step=f"{float(coarse):.6g}", fine_start=f"{float(start):.9g}", fine_step=f"{float(step):.6g}",
                       fine_max_step=f"{float(max_step):.6g}")
        # When only the solver crosses the limit, keep the full output grid and budget the whole record.
        settle, record = float(start / max_step), float((s - start) / max_step)
        out.update(max_steps=f"{float(steps):.0f}",
                   timeout_s=f"{max(300, (settle + TIGHT_TRTOL_SLOWDOWN * record) / 100_000 * 60):.0f}")
    out["trtol"] = TRTOL
    return out


def _elements(table: dict) -> dict:
    return {e["id"]: e for e in table["elements"]}


def _leg_of(legs, nets, elements, net) -> tuple[str, str] | None:
    for upper, lower in legs:
        _, lo = _HIGH_LOW[elements[upper]["kind"]]
        if nets.get(f"{upper}.{lo}") == net:
            return upper, lower
    return None


def _series_nets(sim, nets, els, start, stop: set, legs) -> set:
    """Nets reached from ``start`` through two-pin inductors, resistors and switches outside the legs (not
    held off), never through ground or a capacitor; leg midpoints in ``stop`` are reached, not passed."""
    in_legs = {sw for leg in legs for sw in leg}
    comps = sim["components"]
    edges = []
    for eid, x in els.items():
        if len(x["pins"]) != 2 or eid in in_legs:
            continue
        if x["kind"] in ("L", "R") or (x["kind"] in _HIGH_LOW and _held(comps.get(eid, {})) != "off"):
            edges.append(tuple(nets.get(f"{eid}.{p}") for p in x["pins"]))
    seen, todo = {start}, [start]
    while todo:
        n = todo.pop()
        if n in stop and n != start:
            continue
        for a, b in edges:
            for p, q in ((a, b), (b, a)):
                if p == n and q is not None and q not in seen:
                    seen.add(q)
                    todo.append(q)
    return seen


# phase names in the order a, b, c: the last character of the filter inductors' ids (Lfa, Lf_U, L1)
PHASE_ORDERS = ("abc", "uvw", "123", "rst")


def _phase_order(ids: list[str]) -> list[int] | None:
    """Positions of ``ids`` sorted a, b, c when their last characters name the three phases, else None."""
    if not all(ids):
        return None
    tails = [i[-1].lower() for i in ids]
    for order in PHASE_ORDERS:
        if sorted(tails) == sorted(order):
            return sorted(range(3), key=lambda k: order.index(tails[k]))
    return None


def _inverter_phases(nets, els, legs, pfc_legs, lb, given) -> list[dict]:
    """The inverter's three phases {leg, lf, cf, r, node} in the order a, b, c: ``given`` (params.phases,
    the three filter inductors), else the legs other than the PFC's whose midpoint drives an inductor with a
    capacitor at its far end, ordered by the phase letter (or digit) ending the inductors' ids, or by the
    capacitors' / the load resistors' ids, or else as listed in the table (said in the notes)."""
    found = []
    for leg in legs:
        if leg in pfc_legs:
            continue
        mid = _mid_of(els, nets, leg)
        for lf in _on(nets, els, mid, "L"):
            if lf == lb:
                continue
            far = nets.get(f"{lf}.b") if nets.get(f"{lf}.a") == mid else nets.get(f"{lf}.a")
            found.append({"leg": leg, "lf": lf, "node": far, "caps": _on(nets, els, far, "C"),
                          "loads": [r for r in _on(nets, els, far, "R")]})
    if given is not None:
        if not (isinstance(given, list) and len(given) == 3 and all(isinstance(x, str) for x in given)):
            raise LoopError("params.phases 写三相滤波电感（逆变侧、接桥臂中点的那只）按 a、b、c 的顺序，如 [\"Lfa\", \"Lfb\", \"Lfc\"]")
        by_id = {f["lf"]: f for f in found}
        bad = [x for x in given if x not in by_id]
        if bad or len(set(given)) != 3:
            raise LoopError(f"params.phases：{'、'.join(bad) or '有重复'} 不是接在逆变桥臂中点上的电感"
                            + (f"；可选 {'、'.join(sorted(by_id))}" if by_id else ""))
        chosen = [by_id[x] for x in given]
        order_note = None
    else:
        chosen = [f for f in found if f["caps"]]
        if len(chosen) != 3:
            raise LoopError(f"逆变需要三个带 LC 滤波的桥臂，找到 {len(chosen)} 个"
                            + (f"（{'；'.join(f['leg'][0] + '/' + f['leg'][1] + ' → ' + f['lf'] for f in chosen)}）" if chosen else "")
                            + "：用 params.phases 按 a、b、c 列出三相滤波电感")
        order = None
        for key in (lambda f: f["lf"], lambda f: f["caps"][0], lambda f: f["loads"][0] if f["loads"] else ""):
            order = _phase_order([key(f) for f in chosen])
            if order:
                break
        if order:
            chosen = [chosen[k] for k in order]
        order_note = None if order else "、".join(f"{tag} 相 {f['lf']}" for f, tag in zip(chosen, "abc"))
    phases = []
    for f in chosen:
        if not f["caps"]:
            raise LoopError(f"{f['lf']} 的输出端没有滤波电容")
        phases.append({"leg": f["leg"], "lf": f["lf"], "node": f["node"], "caps": f["caps"], "loads": f["loads"],
                       "order_note": order_note})
    # the filter capacitor and the load of each phase: the ones whose other ends meet in one star
    for key, kind in (("caps", "cf"), ("loads", "r")):
        others = [{nets.get(f"{e}.a") if nets.get(f"{e}.b") == p["node"] else nets.get(f"{e}.b"): e for e in p[key]}
                  for p in phases]
        common = set.intersection(*(set(o) for o in others)) if all(others) else set()
        if len(common) == 1:
            point = next(iter(common))
            for p, o in zip(phases, others):
                p[kind] = o[point]
        elif kind == "cf" and all(len(p["caps"]) == 1 for p in phases):
            for p in phases:
                p["cf"] = p["caps"][0]
        elif kind == "cf":
            raise LoopError("三相滤波电感输出端的电容分不出哪只是滤波电容（另一端接同一星点的那只）："
                            + "；".join(f"{p['lf']} 端有 {'、'.join(p['caps'])}" for p in phases))
        else:
            for p in phases:
                p["r"] = p["loads"][0] if len(p["loads"]) == 1 else None
    return phases


# ---------------------------------------------------------------- PFC + three-phase inverter
def pfc_inverter3(table: dict, *, vbus: float, vll: float, output_frequency: float = 50.0,
                  power: float | None = None, fs_pfc: float = 65e3, fs_inv: float = 20e3,
                  fc_i: float | None = None, fc_v: float | None = None, fc_u: float | None = None,
                  fc_ii: float | None = None,
                  pm: float = cd.DEFAULT_PM, model: str = "switching", dead_time: str = DEAD,
                  ramp: float = 0.06, stop: float = 0.3, precharge: bool = True,
                  vac_min: float | None = None, source: str | None = None, boost_inductor: str | None = None,
                  phases: list | None = None) -> dict:
    """Bind a PFC current loop + bus loop and an inverter dq current + voltage loop + SVPWM to the circuit.

    The inverter loops are tuned on the drawn LC filter (control_design.inverter3): inductor-current
    loop at fs_inv/10 (fc_ii), capacitor-voltage loop a decade below (fc_u); the voltage loop's output,
    the current reference, is limited per axis so that its vector stays within 1.5 times the rated peak
    (a reference limit, not a cycle-by-cycle hardware protection).
    """
    if model not in ("switching", "average"):
        raise LoopError("model 只能是 switching 或 average")
    for name, v in (("vbus", vbus), ("vll", vll), ("output_frequency", output_frequency), ("fs_pfc", fs_pfc),
                    ("fs_inv", fs_inv), ("stop", stop)):
        if not v > 0:
            raise LoopError(f"{name} 必须为正")
    table = copy.deepcopy(table)
    nets, sim, els = _nets(table), _sim(table), _elements(table)
    layout = Layout.from_dict(table)
    switches = [e for e, x in els.items() if x["kind"] in _HIGH_LOW]
    legs = _legs(layout, nets, switches)
    sources = [e for e, x in els.items() if x["kind"] == "vac"]
    if source is not None:
        src = _given(els, source, "source", ("vac",), "交流电源")
    elif len(sources) == 1:
        src = sources[0]
    elif sources:
        raise _ambiguous("交流电源", "source", [(e, "") for e in sources])
    else:
        raise LoopError("图中没有交流电源（vac）：pfc_inverter3 是单相 PFC 接三相逆变")
    mids = {_mid_of(els, nets, leg) for leg in legs}
    # what each source terminal reaches through series inductors, resistors and switches outside the legs
    # (an EMI or grid inductor, a relay, a sense resistor), stopping at leg midpoints
    reach = {pin: _series_nets(sim, nets, els, nets.get(f"{src}.{pin}"), mids, legs) for pin in ("a", "b")}
    # boost inductor: one end on a leg midpoint, the other reached from a source terminal
    found = []
    for lid, x in els.items():
        if x["kind"] != "L":
            continue
        a, b = nets.get(f"{lid}.a"), nets.get(f"{lid}.b")
        for at_mid, far in ((b, a), (a, b)):
            pin = next((p for p in ("a", "b") if far in reach[p]), None)
            if at_mid in mids and far not in mids and pin:
                found.append((lid, at_mid, far, pin))
    interleaved = "几只升压电感交错并联的 PFC 不在 pfc_inverter3 的范围内，用 kind generic（interleave）写"
    if boost_inductor is not None:
        _given(els, boost_inductor, "boost_inductor", ("L",), "电感")
        pick = [f for f in found if f[0] == boost_inductor]
        if not pick:
            raise LoopError(f"{boost_inductor} 不是一端接桥臂中点、另一端（经串联电感、电阻）通到 {src} 的电感")
        # another boost inductor from the same source terminal to another leg: interleaved legs, which this
        # controller would leave undriven
        twins = [f[0] for f in found if f[0] != boost_inductor and f[3] == pick[0][3] and f[1] != pick[0][1]]
        if twins:
            raise LoopError(f"{boost_inductor} 和 {'、'.join(twins)} 都从 {src} 的同一端接到不同桥臂：{interleaved}")
        found = pick
    if not found:
        raise LoopError(f"找不到 PFC 升压电感：一端接桥臂中点、另一端直接或经串联电感、电阻接到 {src} 的电感；"
                        "用 params.boost_inductor 指明")
    if len(found) > 1:
        raise _ambiguous("从交流电源接到桥臂中点的电感（PFC 升压电感）", "boost_inductor",
                         [(f[0], f"{f[2]} → {f[1]}") for f in found],
                         extra=interleaved)
    lb, at_mid, src_side, src_pin = found[0]
    if nets.get(f"{lb}.a") == at_mid:
        raise LoopError(f"{lb} 的 b 端接电源、a 端接桥臂：请把电感翻转为 a 端接电源，电流探针才是流向桥臂为正")
    fast = _leg_of(legs, nets, els, at_mid)
    other_pin = "b" if src_pin == "a" else "a"
    slow = next((_leg_of(legs, nets, els, n) for n in reach[other_pin] if n in mids and _leg_of(legs, nets, els, n) != fast),
                None)
    if slow is None:
        raise LoopError(f"{src} 的另一端没有（直接或经串联电感、电阻）接到桥臂中点（图腾柱的工频桥臂）")
    # bus: the fast leg's upper switch high pin and lower switch low pin
    hi, _ = _HIGH_LOW[els[fast[0]]["kind"]]
    _, lo = _HIGH_LOW[els[fast[1]]["kind"]]
    bus_p, bus_n = nets[f"{fast[0]}.{hi}"], nets[f"{fast[1]}.{lo}"]
    caps = [c for c in _on(nets, els, bus_p, "C") if {nets.get(f"{c}.a"), nets.get(f"{c}.b")} == {bus_p, bus_n}]
    if not caps:
        raise LoopError("母线上没有电容")
    cbus = caps[0]
    c_total = sum(_value(sim, c, unit="F") for c in caps)
    phases = _inverter_phases(nets, els, legs, (fast, slow), lb, phases)
    star = {nets.get(f"{p['cf']}.a") if nets.get(f"{p['cf']}.b") == p["node"] else nets.get(f"{p['cf']}.b")
            for p in phases}
    if len(star) != 1:
        raise LoopError("三个滤波电容的另一端须接在同一星点")
    cf_pin = {p["cf"]: ("a" if nets.get(f"{p['cf']}.a") == p["node"] else "b") for p in phases}

    # measurements
    pins = lambda eid, net: next(f"{eid}.{p}" for p in els[eid]["pins"] if nets.get(f"{eid}.{p}") == net)
    vdc = _probe(sim, {"name": "v_dc", "kind": "voltage", "positive": pins(cbus, bus_p), "negative": pins(cbus, bus_n)})
    vs = _probe(sim, {"name": "v_s", "kind": "voltage", "positive": f"{src}.{'a' if other_pin == 'b' else 'b'}",
                      "negative": f"{src}.{other_pin}"})
    il = _probe(sim, {"name": "i_L", "kind": "current", "element": lb})
    for p in phases:
        if nets.get(f"{p['lf']}.a") != nets[f"{p['leg'][0]}.{_HIGH_LOW[els[p['leg'][0]]['kind']][1]}"]:
            raise LoopError(f"{p['lf']} 的 a 端须接桥臂中点：请把电感翻转为 a 端接桥臂，电流探针才是流向负载为正")
    iph = [_probe(sim, {"name": f"i_{tag}", "kind": "current", "element": p["lf"]}) for p, tag in zip(phases[:2], "ab")]
    # all three phase-to-star voltages: the filter's star point floats, so its zero-sequence voltage
    # is set by leakage, not by the inverter; Clarke of three measurements cancels it, Clarke of two
    # (c taken as -a-b) would read it as a DC offset and steer the line voltages off zero mean
    vph = []
    for p, tag in zip(phases, "abc"):
        pos = cf_pin[p["cf"]]
        vph.append(_probe(sim, {"name": f"v_{tag}", "kind": "voltage", "positive": f"{p['cf']}.{pos}",
                                "negative": f"{p['cf']}.{'b' if pos == 'a' else 'a'}"}))

    # operating point and gains
    wave = sim["components"].get(src, {}).get("wave") or {}
    try:
        vpk, f_line = number(wave["amplitude"], f"{src}.amplitude"), number(wave["frequency"], f"{src}.frequency")
    except (KeyError, ValueError) as exc:
        raise LoopError(f"{src} 需要正弦波形（amplitude、frequency）") from exc
    vac = vpk / math.sqrt(2)
    loads = [p["r"] for p in phases if p["r"]]
    if power is None:
        if len(loads) != 3:
            raise LoopError("没有每相负载电阻，请给 power")
        power = sum((vll / math.sqrt(3)) ** 2 / _value(sim, r, unit="Ohm") for r in loads)
        rating_basis = "按图中每相负载电阻算的功率"
    else:
        rating_basis = "按给定的 power"
    vac_min_given = vac_min is not None
    vac_min = vac_min or 0.8 * vac
    if not 0 < vac_min <= vac:
        raise LoopError(f"vac_min 须在 0 和电源有效值 {vac:.4g} V 之间")
    l_boost = _value(sim, lb, unit="H")
    # the current limit leaves room for the low line (default 80 % of the source amplitude)
    pfc = cd.pfc(vac, vbus, power, l_boost, c_total, fs_pfc, line_frequency=f_line, pm=pm, fc_i=fc_i, fc_v=fc_v,
                 vac_min=vac_min, load="constant_power")   # the inverter feeds forward v_dc
    inner, outer = (next(r for r in pfc["loops"] if r["loop"] == k) for k in ("inner", "outer"))
    vd = vll / math.sqrt(3) * math.sqrt(2)          # phase peak = d-axis amplitude (amplitude-invariant Clarke)
    # inverter: dq inductor-current loop inside a capacitor-voltage loop, tuned on the drawn LC filter
    lf_val = _value(sim, phases[0]["lf"], unit="H")
    cf_val = _value(sim, phases[0]["cf"], unit="F")
    inv = cd.inverter3(vbus, vll, power, lf_val, cf_val, fs_inv, output_frequency=output_frequency, pm=pm,
                       fc_i=fc_ii, fc_v=fc_u)
    inv_i, inv_v = (next(r for r in inv["loops"] if r["loop"] == k) for k in ("inner", "outer"))
    i_lim = inv_v["limits"]["max"]                  # 1.5 x rated peak
    # The d and q references are limited separately (a block per axis), so each gets a share whose
    # vector sum stays within i_lim: d (active power, start-up charging) cos 30 deg, q (reactive,
    # an inductive load) sin 30 deg.  Equal +-i_lim on both would let the vector reach 1.41 x i_lim.
    id_lim, iq_lim = i_lim * math.cos(math.pi / 6), i_lim * math.sin(math.pi / 6)
    # control_design's current PI drives a modulation index (plant Vdc/2 / sL); here it gives volts
    kpi_inv, kii_inv = inv_i["kp"] * vbus / 2, inv_i["ki"] * vbus / 2

    blocks = [
        _tag("vref", 0.7, 0, "$V_{dc}^{*}$", "ref"), _sum("ev", 2.0, 0, {"w": "+", "s": "-"}),
        _blk("gv", 3.4, 0, "PI"), {"id": "mul", "type": "mul", "at": [5.0, 0]},
        _sum("ei", 6.4, 0, {"w": "+", "s": "-"}), _blk("gi", 7.8, 0, "PI"),
        _sum("ff", 9.4, 0, {"w": "-", "n": "+"}), {"id": "dv", "type": "div", "at": [10.8, 0]},
        _sum("dpfc", 12.2, 0, {"w": "+", "n": "+"}),
        _tag("vdc1", 2.0, -1.0, "$v_{dc}$"), _tag("vs1", 3.4, -1.0, "$v_{s}$"), _blk("kv", 5.0, -1.0, "$1/V_{pk}$", 1.2),
        _tag("il", 6.4, -1.0, "$i_{L}$"), _tag("vs2", 9.4, 1.0, "$v_{s}$"), _tag("vdc2", 10.8, -1.8, "$v_{dc}$"),
        {"id": "lim2", "type": "limiter", "at": [10.8, -0.9], "size": [0.8, 0.6]},
        _tag("vs3", 10.0, 1.9, "$v_{s}$"), _blk("slow", 11.4, 1.9, "sgn", 0.8),
        _tag("w0", 0.7, -2.6, "$\\omega_{o}$", "ref"), _blk("integ", 2.0, -2.6, "$\\frac{1}{s}$", 0.8, 0.7),
        _tag("va", 0.7, -3.7, "$v_{a}$"), _tag("vb", 0.7, -4.3, "$v_{b}$"), _tag("vc", 0.7, -4.9, "$v_{c}$"),
        _blk("clv", 2.2, -4.3, "abc/$\\alpha\\beta$", 1.2, 1.6), _blk("parkv", 4.0, -4.3, "$\\alpha\\beta$/dq", 1.2, 1.2),
        _tag("vdr", 5.9, -3.25, "$v_{d}^{*}$", "ref"), _tag("vqr", 5.9, -5.35, "$v_{q}^{*}$", "ref"),
        _sum("ed", 5.9, -3.9, {"n": "+", "w": "-"}), _sum("eq", 5.9, -4.7, {"s": "+", "w": "-"}),
        _blk("pvd", 7.0, -3.9, "PI"), _blk("pvq", 7.0, -4.7, "PI"),
        _sum("eid", 8.3, -3.9, {"w": "+", "s": "-"}), _sum("eiq", 8.9, -4.7, {"w": "+", "s": "-"}),
        _blk("pid", 10.0, -3.9, "PI"), _blk("piq", 10.0, -4.7, "PI"),
        _sum("ffd", 11.2, -3.9, {"w": "+", "n": "+"}), _tag("vdf", 11.2, -3.25, "$v_{d}^{*}$", "ref"),
        _tag("ia", 0.7, -6.2, "$i_{a}$"), _tag("ib", 0.7, -6.8, "$i_{b}$"),
        _blk("cli", 2.2, -6.5, "abc/$\\alpha\\beta$", 1.2, 1.2), _blk("parki", 4.8, -6.5, "$\\alpha\\beta$/dq", 1.2, 1.2),
        _blk("ipk", 12.5, -4.3, "dq/$\\alpha\\beta$", 1.2, 1.2), _tag("vdc3", 14.2, -2.0, "$v_{dc}$"),
        {"id": "lim3", "type": "limiter", "at": [14.2, -3.0], "size": [0.8, 0.6]},
        _blk("sv", 14.2, -4.3, "SVPWM", 1.2, 1.2),
    ]
    fast_label = f"${_sub(fast[0])}, {_sub(fast[1])}$"
    slow_label = f"${_sub(slow[0])}, {_sub(slow[1])}$"
    inv_labels = [f"${_sub(p['leg'][0])}, {_sub(p['leg'][1])}$" for p in phases]
    links = [
        {"from": "vref.e", "to": "ev.w"}, {"from": "ev.e", "to": "gv.w"}, {"from": "gv.e", "to": "mul.w"},
        {"from": "mul.e", "to": "ei.w", "label": "$i_{L}^{*}$"}, {"from": "ei.e", "to": "gi.w"},
        {"from": "gi.e", "to": "ff.w"}, {"from": "ff.e", "to": "dv.w"}, {"from": "dv.e", "to": "dpfc.w"},
        {"from": "dpfc.e", "to": [13.6, 0], "open": True, "label": fast_label, "label_at": 0.6},
        {"from": "vdc1.n", "to": "ev.s"}, {"from": "vs1.e", "to": "kv.w"}, {"from": "kv.n", "to": "mul.s"},
        {"from": "il.n", "to": "ei.s"}, {"from": "vs2.s", "to": "ff.n"}, {"from": "vdc2.n", "to": "lim2.s"},
        {"from": "lim2.n", "to": "dv.s"},
        {"from": "vs3.e", "to": "slow.w"}, {"from": "slow.e", "to": [13.6, 1.9], "open": True, "label": slow_label,
                                              "label_at": 0.6},
        {"from": [12.2, 1.9], "to": "dpfc.n"},
        {"from": "w0.e", "to": "integ.w"},
        {"from": "integ.e", "via": [[4.0, -2.6]], "to": "parkv.n", "label": "$\\theta$", "label_at": 0.3},
        {"from": [4.0, -2.6], "via": [[4.8, -2.6]], "to": "parki.n"},
        {"from": [4.8, -2.6], "via": [[12.5, -2.6]], "to": "ipk.n"},
        {"from": "va.e", "to": "clv.w+0.6"}, {"from": "vb.e", "to": "clv.w"}, {"from": "vc.e", "to": "clv.w-0.6"},
        {"from": "clv.e+0.3", "to": "parkv.w+0.3"}, {"from": "clv.e-0.3", "to": "parkv.w-0.3"},
        {"from": "parkv.e+0.4", "to": "ed.w", "label": "$v_{d}$", "label_at": 0.55},
        {"from": "parkv.e-0.4", "to": "eq.w", "label": "$v_{q}$", "label_pos": "below", "label_at": 0.55},
        {"from": "vdr.s", "to": "ed.n"}, {"from": "vqr.n", "to": "eq.s"},
        {"from": "ed.e", "to": "pvd.w"}, {"from": "eq.e", "to": "pvq.w"},
        {"from": "pvd.e", "to": "eid.w", "label": "$i_{d}^{*}$", "label_at": 0.4, "label_pos": "below"},
        {"from": "pvq.e", "to": "eiq.w", "label": "$i_{q}^{*}$", "label_pos": "below", "label_at": 0.3},
        {"from": "ia.e", "to": "cli.w+0.3"}, {"from": "ib.e", "to": "cli.w-0.3"},
        {"from": "cli.e+0.3", "to": "parki.w+0.3"}, {"from": "cli.e-0.3", "to": "parki.w-0.3"},
        {"from": "parki.e+0.4", "via": [[8.3, -6.1]], "to": "eid.s", "label": "$i_{d}$", "label_at": 0.2},
        {"from": "parki.e-0.4", "via": [[8.9, -6.9]], "to": "eiq.s", "label": "$i_{q}$", "label_at": 0.2,
         "label_pos": "below"},
        {"from": "eid.e", "to": "pid.w"}, {"from": "eiq.e", "to": "piq.w"}, {"from": "pid.e", "to": "ffd.w"},
        {"from": "vdf.s", "to": "ffd.n"},
        {"from": "ffd.e", "to": "ipk.w+0.4"}, {"from": "piq.e", "to": "ipk.w-0.4"},
        {"from": "ipk.e+0.3", "to": "sv.w+0.3"}, {"from": "ipk.e-0.3", "to": "sv.w-0.3"},
        {"from": "vdc3.s", "to": "lim3.n"}, {"from": "lim3.s", "to": "sv.n"},
        {"from": "sv.e+0.4", "to": [16.0, -3.9], "open": True, "label": inv_labels[0], "label_at": 0.6},
        {"from": "sv.e", "to": [16.0, -4.3], "open": True, "label": inv_labels[1], "label_at": 0.6},
        {"from": "sv.e-0.4", "to": [16.0, -4.7], "open": True, "label": inv_labels[2], "label_at": 0.6,
         "label_pos": "below"},
    ]
    functions = {
        "clv": {"fn": "clarke", "in": {"a": "w+0.6", "b": "w", "c": "w-0.6"},
                "out": {"alpha": "e+0.3", "beta": "e-0.3"}},
        "parkv": {"fn": "park", "in": {"alpha": "w+0.3", "beta": "w-0.3", "theta": "n"},
                  "out": {"d": "e+0.4", "q": "e-0.4"}},
        "cli": {"fn": "clarke", "in": {"a": "w+0.3", "b": "w-0.3"}, "out": {"alpha": "e+0.3", "beta": "e-0.3"}},
        "parki": {"fn": "park", "in": {"alpha": "w+0.3", "beta": "w-0.3", "theta": "n"},
                  "out": {"d": "e+0.4", "q": "e-0.4"}},
        "ipk": {"fn": "ipark", "in": {"d": "w+0.4", "q": "w-0.4", "theta": "n"},
                "out": {"alpha": "e+0.3", "beta": "e-0.3"}},
        "sv": {"fn": "svpwm", "in": {"alpha": "w+0.3", "beta": "w-0.3", "vdc": "n"},
               "out": {"da": "e+0.4", "db": "e", "dc": "e-0.4"}},
    }
    control = {
        "kind": "control", "name": "pfc_inverter3", "profile": table.get("profile", "ieee-double"),
        "title": "PFC current and bus-voltage loops; inverter dq voltage and current loops with SVPWM",
        "blocks": blocks, "links": links, "functions": functions,
        "loop": {"params": {}, "tf": {
            "gv": {"pi": {"kp": _r(outer["kp"]), "ki": _r(outer["ki"])}},
            # the diagram's current PI gives the inductor voltage; tune_controller's gives duty (x Vbus)
            "gi": {"pi": {"kp": _r(inner["kp"] * vbus), "ki": _r(inner["ki"] * vbus)}},
            "kv": {"gain": _r(1 / vpk, 6)}, "slow": {"gain": -2.0},
            "integ": {"num": [1], "den": [1, 0]},
            "pvd": {"pi": {"kp": _r(inv_v["kp"]), "ki": _r(inv_v["ki"])}},
            "pvq": {"pi": {"kp": _r(inv_v["kp"]), "ki": _r(inv_v["ki"])}},
            "pid": {"pi": {"kp": _r(kpi_inv), "ki": _r(kii_inv)}}, "piq": {"pi": {"kp": _r(kpi_inv), "ki": _r(kii_inv)}}}},
        "code": {"fs": fs_pfc, "method": "tustin", "arith": "float",
                 "outputs": ["dpfc", "slow", "sv.da", "sv.db", "sv.dc"],
                 "blocks": {"gv": {"min": 0, "max": _r(outer["limits"]["max"])},
                            "gi": {"min": -_r(vbus), "max": _r(vbus)},
                            "dv": {"num": "w", "min": -2, "max": 2},
                            "lim2": {"min": _r(vbus / 6), "max": _r(vbus * 15)},
                            "lim3": {"min": _r(vbus / 6), "max": _r(vbus * 15)},
                            "slow": {"min": 0, "max": 1}, "dpfc": {"min": 0, "max": 1},
                            "pvd": {"min": -_r(id_lim), "max": _r(id_lim)},
                            "pvq": {"min": -_r(iq_lim), "max": _r(iq_lim)},
                            "pid": {"min": -_r(vbus / 2), "max": _r(vbus / 2)},
                            "piq": {"min": -_r(vbus / 2), "max": _r(vbus / 2)}}},
    }

    comps = sim["components"]
    notes = []
    if phases[0]["order_note"]:
        notes.append(f"三相滤波电感的编号看不出相别，按元件表的顺序取 {phases[0]['order_note']}；"
                     "不对时用 params.phases 按 a、b、c 列出三只电感")
    inv_delay = _carrier_offset(fs_pfc, fs_inv)
    for sw in fast:
        comps[sw] = _gate(comps.get(sw), fs_pfc, model=model)
    for sw in slow:
        comps[sw] = _gate(comps.get(sw), fs_pfc, model="average")   # line leg: always averaged
    for p in phases:
        for sw in p["leg"]:
            comps[sw] = _gate(comps.get(sw), fs_inv, inv_delay, model=model)
    if coss := _leg_coss(comps, [fast, *(p["leg"] for p in phases)], model):
        notes.append(_leg_coss_note(coss))
    notes.append(f"逆变载波延时 {inv_delay * 1e6:.3g} µs，避开 PFC 载波顶点（两路载波顶点重合时 ngspice 会报步长过小）")
    notes.append(f"母线电压测量经 {1 / fs_pfc * 1e6:.3g} µs（一个 PFC 开关周期）一阶滤波后再进控制器："
                 "不滤波时，换流瞬间母线电压的小跌落会被电压环和电流环的比例项当即送回 PWM，积分步长一小求解器就解不出来")
    if model == "switching":
        notes.append("开关桥臂的体二极管串联电阻设为 0：放宽的求解精度下，带串联电阻的体二极管偶尔被算成反向导通，母线被瞬间拉低")
    # the filter capacitors' star point: when only they meet there it has no DC path, and the SVPWM
    # zero sequence at start-up stops the solver ("timestep too small" at t ~ 0); one capacitor gets
    # a 1 MΩ numerical reference at that end (zero-sequence current only, line voltages unchanged)
    first = phases[0]["cf"]
    star_pin = "b" if cf_pin[first] == "a" else "a"
    star = nets.get(f"{first}.{star_pin}")
    on_star = {pin.split(".")[0] for pin, net in nets.items() if net == star}
    if star is not None and on_star <= {p["cf"] for p in phases}:
        comps.setdefault(first, {})[f"reference_{star_pin}"] = "1e6"
        notes.append(f"滤波电容星点悬空：{first}.{star_pin} 对地加 1 MΩ 数值参考（不是实际器件，只流零序电流）。"
                     "不加时平均模型在启动瞬间报步长过小")
    if precharge:
        comps.setdefault(cbus, {})["initial"] = f"{vbus:g}"
        notes.append(f"{cbus} 初值设为 {vbus:g} V（母线已预充电后起动）；要从整流电压起动，用 set_simulation 改回")
    sim["transient"] = _transient(model, 1 / fs_pfc, stop, paired_pwm=True)
    # The bus voltage is read through a filter of one PFC switching period, as a controller's ADC
    # front end does.  Read raw, the bus node's dip at a commutation (switch current x capacitor
    # ESR) goes through the proportional terms of both loops straight back into the PWM compare
    # within the same instant: a regenerative loop the solver cannot step through once the
    # integration step resolves the edge ("timestep too small" at max_step <= T/200).
    bus = {"probe": vdc, "filter": _r(1 / fs_pfc, 6)}
    inputs = {"vref": {"value": vbus}, "vdc1": dict(bus), "vdc2": dict(bus), "vdc3": dict(bus),
              "vs1": {"probe": vs}, "vs2": {"probe": vs}, "vs3": {"probe": vs}, "il": {"probe": il},
              "w0": {"value": _r(2 * math.pi * output_frequency, 8)}, "va": {"probe": vph[0]}, "vb": {"probe": vph[1]},
              "vc": {"probe": vph[2]},
              "ia": {"probe": iph[0]}, "ib": {"probe": iph[1]},
              "vdr": {"value": _r(vd, 6), "ramp": ramp}, "vdf": {"value": _r(vd, 6), "ramp": ramp},
              "vqr": {"value": 0}}
    if not ramp:
        for k in ("vdr", "vdf"):
            del inputs[k]["ramp"]
    gate = lambda leg, m: {"switches": [leg[0]], "complement": [leg[1]], "dead_time": dead_time, "model": m}
    table["closed_loop"] = {"control": control, "inputs": inputs, "outputs": {
        "dpfc": gate(fast, model), "slow": {**gate(slow, "average"), "dead_time": dead_time},
        "sv.da": gate(phases[0]["leg"], model), "sv.db": gate(phases[1]["leg"], model),
        "sv.dc": gate(phases[2]["leg"], model)}}
    # the output frequency is the constant w0: a batch case can only change it through this bench command
    command = {"output_frequency": {"input": "w0", "scale": FREQUENCY_SCALE}}
    if isinstance(table.get("bench"), dict) and "commands" not in table["bench"]:
        table["bench"] = {**table["bench"], "commands": command}
    notes.append("输出频率给定是 closed_loop.inputs 的 w0（= 2π·f）。批量工况要按工况改输出频率，在 bench 里写 commands："
                 + json.dumps(command, ensure_ascii=False))
    loops = [
        {**{k: inner[k] for k in ("fc", "pm", "gm", "basis", "fc_target", "lowered", "peak_scaled")}, "loop": "pfc_current", "name": "PFC 电流内环",
         "block": "gi", "kp": inner["kp"] * vbus, "ki": inner["ki"] * vbus,
         "note": "输出为电感电压 u；占空比 = (v_s − u)/v_dc（负半周再加 1）"},
        {**{k: outer[k] for k in ("fc", "pm", "gm", "basis", "fc_target", "lowered", "peak_scaled")}, "loop": "bus_voltage", "name": "母线电压外环",
         "block": "gv", "kp": outer["kp"], "ki": outer["ki"],
         "note": f"输出为输入电流幅值，限 0～{outer['limits']['max']:.3g} A"},
        {**{k: inv_i[k] for k in ("fc", "pm", "gm", "fc_target", "lowered", "peak_scaled")}, "loop": "inverter_current", "name": "逆变 dq 电流内环",
         "block": "pid/piq", "kp": kpi_inv, "ki": kii_inv, "basis": f"对象 1/(sL)·PWM 延时，Lf {lf_val:g} H",
         "note": f"输出为桥臂电压（dq），d 轴加参考电压 {vd:.4g} V 前馈；未加 ωL 交叉解耦，靠积分消除"},
        {**{k: inv_v[k] for k in ("fc", "pm", "gm", "fc_target", "lowered", "peak_scaled")}, "loop": "inverter_voltage", "name": "逆变 dq 电压外环",
         "pm_goal": cd.NO_LOAD_PM,
         "block": "pvd/pvq", "kp": inv_v["kp"], "ki": inv_v["ki"],
         "basis": f"对象 1/(sCf)×电流闭环，Cf {cf_val:g} F；增益朝 1/R负载 提高、零点上移，"
                  f"空载仍留 ≥{cd.NO_LOAD_PM:g}° 裕量（表中 fc/PM 为空载值）",
         "note": f"输出为电感电流参考：d 轴限 ±{id_lim:.3g} A、q 轴限 ±{iq_lim:.3g} A，合成不超过 {i_lim:.3g} A"
                 f"（额定峰值 1.5 倍）。这是控制给定的限幅，不是硬件逐周期过流保护；参考电压软启动 {ramp:g} s"},
    ]
    notes += pfc["checks"] + inv["checks"][:1]
    notes.append(f"限幅按输出功率 {power:.4g} W（{rating_basis}）和最低输入 {vac_min:.4g} V"
                 + ("" if vac_min_given else "（没给 vac_min，按电源有效值的 0.8 倍取）")
                 + f"：PFC 输入电流幅值限 {outer['limits']['max']:.3g} A，逆变电流限 {i_lim:.3g} A。"
                 "题目最大负载比图中大、或输入下限更低时，按题目给 power 和 vac_min；"
                 "仿真前会拿每次运行的负载和输入电压核对（结果的 load_rating）")
    if len(loads) == 3:
        # what the limits were sized for: each run's three-phase load and input voltage are compared with it
        table["load_rating"] = {"kind": "pfc_inverter3", "loads": loads, "source": src, "vll": vll,
                                "power": _r(power), "vac_min": _r(vac_min), "basis": rating_basis,
                                "id_max": _r(id_lim)}
    return {"table": table, "control": control, "loops": loops, "notes": notes,
            "map": {"pfc_leg": list(fast), "line_leg": list(slow), "boost_inductor": lb, "bus_capacitor": cbus,
                    "inverter_legs": [list(p["leg"]) for p in phases], "phases": [p["lf"] for p in phases],
                    "bench_commands": command,
                    "probes": {"v_dc": vdc, "v_s": vs, "i_L": il, "v_a": vph[0], "v_b": vph[1], "v_c": vph[2],
                               "i_a": iph[0], "i_b": iph[1]}}}


# ---------------------------------------------------------------- current sharing
def _sharing_modules(nets, els, legs, out_hint=None) -> list[dict]:
    """The parallel modules of current_sharing: legs whose midpoint drives an inductor (not one to another
    leg), grouped by the output the inductors reach; the one group of two or more (the one on the output
    probe's net when there are several), else a refusal listing the groups."""
    mids = {_mid_of(els, nets, leg) for leg in legs}
    groups: dict = {}
    for upper, lower in legs:
        mid = _mid_of(els, nets, (upper, lower))
        lf = [lid for lid in _on(nets, els, mid, "L")
              if not {nets.get(f"{lid}.a"), nets.get(f"{lid}.b")} - {mid} <= mids]
        if len(lf) > 1:
            raise LoopError(f"{upper}/{lower} 的中点 {mid} 接了几只电感（{'、'.join(lf)}）：用 params.modules 指明每个模块的 "
                            "{upper, lower, inductor}")
        if lf:
            far = next((nets.get(f"{lf[0]}.{p}") for p in ("a", "b") if nets.get(f"{lf[0]}.{p}") != mid), None)
            groups.setdefault(far, []).append({"upper": upper, "lower": lower, "inductor": lf[0]})
    shared = {out: g for out, g in groups.items() if len(g) >= 2}
    if out_hint in shared:
        shared = {out_hint: shared[out_hint]}
    if len(shared) == 1:
        return next(iter(shared.values()))
    every = ["{}/{} → {} → {}".format(m["upper"], m["lower"], m["inductor"], out) for out, g in groups.items() for m in g]
    if not shared:
        raise LoopError(f"均流需要至少两个接到同一输出的“桥臂＋电感”模块，找到 {len(every)} 个"
                        + (f"（{'；'.join(every)}）" if every else ""))
    listed = "；".join(f"接到 {out} 的 {'、'.join(m['inductor'] for m in g)}" for out, g in shared.items())
    first = next(iter(shared.values()))
    raise LoopError(f"有 {len(shared)} 组并联模块：{listed}。用 params.output_probe 指明均流输出上的电压通道，或用 params.modules "
                    f"列出均流的那一组，如 {json.dumps(first, ensure_ascii=False)}")


def _output_loads(nets, els, sim, out_net, ret) -> list[tuple[str, float]]:
    """(id, ohms of the series resistors in front of it) of each resistor and current source from the output
    to the return: on the output itself, or behind resistors in series (a current-sense resistor)."""
    front, via, todo = {out_net: 0.0}, {out_net: []}, [out_net]
    while todo:
        n = todo.pop(0)
        for eid, x in els.items():
            if x["kind"] != "R" or len(x["pins"]) != 2:
                continue
            a, b = (nets.get(f"{eid}.{p}") for p in x["pins"])
            if ret in (a, b) or n not in (a, b):
                continue
            m = b if a == n else a
            if m is not None and m not in front:
                front[m], via[m] = front[n] + _value(sim, eid, unit="Ohm"), via[n] + [eid]
                todo.append(m)
    found = []
    for eid, x in els.items():
        if x["kind"] not in ("R", "I") or len(x["pins"]) != 2:
            continue
        a, b = (nets.get(f"{eid}.{p}") for p in x["pins"])
        top = a if b == ret else b if a == ret else None
        if top in front and eid not in via[top]:
            found.append((eid, front[top]))
    return found


def current_sharing(table: dict, *, vref: float, ratio: list | None = None, modules: list | None = None,
                    output_probe: str | None = None, vin: float | None = None, fs: float | None = None,
                    fc_i: float | None = None, fc_v: float | None = None, pm: float = cd.DEFAULT_PM,
                    current_max: float | None = None, model: str = "switching", dead_time: str = DEAD,
                    ramp: float = 0.0, stop: float = 0.02, load_step: list | None = None,
                    max_deviation: float | None = None, protection: dict | None = None,
                    select: list | float | None = None) -> dict:
    """Bind a voltage loop with ratio-weighted inductor-current loops to n parallel buck modules.

    ``load_step`` [from, to] (A) reports the output-voltage deviation of that
    load step, both ways, from a time-domain run of the averaged loops; with
    ``max_deviation`` (V) the voltage-loop crossover is raised until the
    deviation is DEVIATION_MARGIN of it.  ``protection`` {trip, filter, reset}
    adds an over-current trip on the sum of the module currents (closed_loop
    protection) and probes ``oc`` / ``rst`` for its state and reset button.
    ``ratio`` may list several settings ([[2, 1, 1], [1, 2, 3]]): the operator
    switches between them with a selection button while the converter runs
    (closed_loop.selector; ``select`` = press times, s) and probe ``sel`` records
    the setting in force (SEL: 0 = the first, 1 = the second, ...).
    """
    if model not in ("switching", "average"):
        raise LoopError("model 只能是 switching 或 average")
    if not vref > 0 or not stop > 0:
        raise LoopError("vref、stop 必须为正")
    table = copy.deepcopy(table)
    nets, sim, els = _nets(table), _sim(table), _elements(table)
    layout = Layout.from_dict(table)
    switches = [e for e, x in els.items() if x["kind"] in _HIGH_LOW]
    probes = {p["name"]: p for p in sim.get("probes", [])}
    if modules is None:
        hint = probes.get(output_probe, {}).get("positive") if output_probe else None
        modules = _sharing_modules(nets, els, _legs(layout, nets, switches), nets.get(hint) if hint else None)
    else:
        for m in modules:
            missing = [m.get(k) for k in ("upper", "lower", "inductor") if m.get(k) not in els]
            if missing or set(m) - {"upper", "lower", "inductor"}:
                raise LoopError(f"modules 每项为 {{upper, lower, inductor}}，且都是图中器件：{m}")
    if len(modules) < 2:
        raise LoopError(f"均流需要至少两个“桥臂＋电感”模块，找到 {len(modules)} 个")
    n = len(modules)
    settings = [list(r) for r in ratio] if ratio and all(isinstance(r, (list, tuple)) for r in ratio) \
        else [list(ratio or [1] * n)]
    for r in settings:
        if len(r) != n or not all(isinstance(k, (int, float)) and not isinstance(k, bool) and k > 0 for k in r):
            raise LoopError(f"ratio 需要 {n} 个正数（按模块顺序），几种设定时写成 [[k1, k2, ...], [k1, k2, ...]]")
    if select is not None and len(settings) < 2:
        raise LoopError("select（切换按钮按下时刻）要和几种分流比一起用：ratio 写成 [[...], [...]]")
    ratio = settings[0]
    # each inductor's a end on the switch node so its probe reads the module's output current
    for m in modules:
        _, lo = _HIGH_LOW[els[m["upper"]]["kind"]]
        if nets.get(f"{m['inductor']}.a") != nets.get(f"{m['upper']}.{lo}"):
            raise LoopError(f"{m['inductor']} 的 a 端须接 {m['upper']} 的开关节点，电流探针才是流向输出为正")
    # the output the modules share (each inductor's far end) and the return of their legs
    ends = {nets.get(f"{m['inductor']}.b") for m in modules}
    ret = nets.get(f"{modules[0]['lower']}.{_HIGH_LOW[els[modules[0]['lower']]['kind']][1]}")
    volts = [p for p in probes.values() if p.get("kind") == "voltage"]
    if output_probe is None:
        on_out = [p for p in volts if len(ends) == 1 and ends & {nets.get(p.get("positive")), nets.get(p.get("negative"))}]
        if len(on_out) == 1 or (not on_out and len(volts) == 1):
            output_probe = (on_out or volts)[0]["name"]
        elif volts:
            raise _ambiguous("输出电压的测量通道", "output_probe",
                             [(p["name"], f"{p.get('positive')} 对 {p.get('negative')}") for p in (on_out or volts)])
        else:
            raise LoopError("没有电压测量通道：先用 set_simulation 加一个跨在输出上的电压通道，再用 output_probe 指明")
    if output_probe not in probes or probes[output_probe].get("kind") != "voltage":
        raise LoopError(f"{output_probe} 不是电压测量通道")
    out_net = next(iter(ends)) if len(ends) == 1 else nets.get(probes[output_probe]["positive"])
    l_values = [_value(sim, m["inductor"], unit="H") for m in modules]
    # output capacitors: from the output to the legs' return (a snubber or a cap to another node is not one)
    caps = [c for c in _on(nets, els, out_net, "C") if {nets.get(f"{c}.a"), nets.get(f"{c}.b")} == {out_net, ret}]
    if not caps:
        raise LoopError(f"输出 {out_net} 与回流 {ret} 之间没有电容")
    c_total = sum(_value(sim, c, unit="F") for c in caps)
    if vin is None:
        hi, _ = _HIGH_LOW[els[modules[0]["upper"]]["kind"]]
        rail = nets[f"{modules[0]['upper']}.{hi}"]
        dc = [v for v in _on(nets, els, rail, "V") if "dc" in sim["components"].get(v, {})]
        if len(dc) != 1:
            feeders = sorted(e for e in els if e not in {m["upper"] for m in modules}
                             and any(nets.get(f"{e}.{p}") == rail for p in els[e]["pins"]))
            raise LoopError(f"模块的输入母线 {rail} 上{'有几个' if dc else '没有'}直流电压源"
                            + (f"（{'、'.join(dc)}）" if dc else f"（接在它上面的是 {'、'.join(feeders)}）" if feeders else "")
                            + "：用 params.vin 给模块的输入电压（V）")
        vin = _value(sim, dc[0], "dc", "V")
    if fs is None:
        fs = number(sim["components"][modules[0]["upper"]].get("frequency", "100k"), "frequency")
    d_lo, d_hi = _duty_limits(fs, dead_time)
    prot = _sharing_protection(protection)
    # output loads: resistors and current sources from the output to the return, directly or behind series
    # resistors (a current-sense resistor in front of the load is not a load of its own)
    reached = _output_loads(nets, els, sim, out_net, ret)
    out_loads = [eid for eid, _ in reached]
    if current_max is None:
        loads = [(eid, front) for eid, front in reached if els[eid]["kind"] == "R"]
        if not loads:
            raise LoopError(f"输出 {out_net} 与回流 {ret} 之间没有负载电阻，请给 current_max")
        drawn = sum(vref / (front + _value(sim, r, unit="Ohm")) for r, front in loads)
        current_max = 1.2 * drawn
        rating_basis = f"按图中负载 {drawn:.3g} A 的 1.2 倍"
        if prot and TRIP_HEADROOM * prot["trip"] > current_max:
            current_max = TRIP_HEADROOM * prot["trip"]
            rating_basis = f"按保护动作值 {prot['trip']:g} A 的 {TRIP_HEADROOM:g} 倍"
    else:
        rating_basis = "按给定的 current_max"
    if prot and prot["trip"] >= current_max:
        raise LoopError(f"保护动作值 trip {prot['trip']:g} A 不低于电流限幅 current_max {current_max:g} A："
                        f"限幅先起作用，电流到不了动作值，保护不会动作；把 current_max 设到 trip 以上（如 "
                        f"{TRIP_HEADROOM * prot['trip']:.3g} A）")
    steps = _load_step(load_step, max_deviation)
    delay = cd._delay(cd.PWM_DELAY / fs)
    l_min = min(l_values)
    plant_i = lambda s: vin / (s * l_min) * delay(s)
    inner = cd.tune_pi(plant_i, fc_i or cd.INNER_FRACTION * fs, pm)
    got_i = cd._check(lambda s: cd._pi(inner["kp"], inner["ki"])(s) * plant_i(s), 1.0, fs)
    ti = lambda s: cd._pi(inner["kp"], inner["ki"])(s) * plant_i(s)
    plant_v = lambda s: 1 / (s * c_total) * ti(s) / (1 + ti(s))     # no load: the slowest case
    def text(r):
        return ":".join(f"{k:g}" for k in r)

    def deviation(o):
        # every ratio setting: the load step may come under any of them
        return {f"{a:g}→{b:g} A" + (f"（{text(r)}）" if len(settings) > 1 else ""): step_deviation(
            vref=vref, vin=vin, inductances=l_values, c=c_total, fs=fs, kpv=o["kp"], kiv=o["ki"],
            kpi=inner["kp"], kii=inner["ki"], current_max=current_max, shares=[k / sum(r) for k in r],
            i_from=a, i_to=b, sense_filter=prot["filter"] if prot else 0.0)
            for r in settings for a, b in steps["cases"]} if steps else {}

    fc_try = fc_v or cd.OUTER_RATIO * got_i["fc"]
    outer = cd.tune_pi(plant_v, fc_try, pm)
    step_report = deviation(outer)
    if steps and steps["limit"] is not None:
        goal, top = DEVIATION_MARGIN * steps["limit"], FC_V_MAX * got_i["fc"]
        while max(r["deviation"] for r in step_report.values()) > goal:
            fc_try *= 1.1
            if fc_try > top:
                worst = max(r["deviation"] for r in step_report.values())
                raise LoopError(
                    f"电压环穿越提到 {outer['fc']:.4g} Hz（电流环的 {FC_V_MAX:g} 倍为上限）时，负载 "
                    f"{steps['text']} 阶跃的电压偏差仍有 {worst:.3g} V，要求 ≤ {steps['limit']:g} V（按 "
                    f"{DEVIATION_MARGIN:g} 倍留余量）。加大输出电容到约 {c_total * worst / goal * 1e6:.0f} µF，"
                    "或提高开关频率／电流环带宽")
            outer = cd.tune_pi(plant_v, fc_try, pm)
            step_report = deviation(outer)
    got_v = cd._check(lambda s: cd._pi(outer["kp"], outer["ki"])(s) * plant_v(s), 1.0, fs)

    ys = [-1.4 * j for j in range(n)]
    hub = (n - 1) // 2                      # the voltage loop sits on this module's row
    mid_y = ys[hub]
    blocks = [_tag("vref", 0.7, mid_y, "$V_{o}^{*}$", "ref"), _sum("ev", 2.0, mid_y, {"w": "+", "s": "-"}),
              _tag("vo", 2.0, mid_y - 1.0, "$v_{o}$"), _blk("gv", 3.2, mid_y, "PI")]
    links = [{"from": "vref.e", "to": "ev.w"}, {"from": "vo.n", "to": "ev.s"}, {"from": "ev.e", "to": "gv.w"},
             {"from": "gv.e", "to": f"m{hub + 1}.w", "label": "$i_{o}^{*}$", "label_at": 0.4}]
    tf = {"gv": {"pi": {"kp": _r(outer["kp"]), "ki": _r(outer["ki"])}}}
    limits = {"gv": {"min": 0, "max": _r(current_max)}}
    outputs, inputs = {}, {"vref": {"value": vref}, "vo": {"probe": output_probe}}
    if ramp:
        inputs["vref"]["ramp"] = ramp
    total = sum(ratio)
    for j, (m, y) in enumerate(zip(modules, ys), 1):
        blocks += [{"id": f"m{j}", "type": "mul", "at": [4.7, y]},
                   _tag(f"k{j}", 4.7, y + 0.75, f"$k_{{{j}}}$", "ref", 0.6),
                   _sum(f"e{j}", 5.9, y, {"w": "+", "s": "-"}), _tag(f"i{j}", 5.9, y - 0.75, f"$i_{{{j}}}$", w=0.6),
                   _blk(f"gi{j}", 7.1, y, "PI")]
        if j != hub + 1:
            links.append({"from": [3.95, mid_y], "via": [[3.95, y]], "to": f"m{j}.w"})
        links += [{"from": f"k{j}.s", "to": f"m{j}.n"}, {"from": f"m{j}.e", "to": f"e{j}.w"},
                  {"from": f"i{j}.n", "to": f"e{j}.s"}, {"from": f"e{j}.e", "to": f"gi{j}.w"},
                  {"from": f"gi{j}.e", "to": [8.8, y], "open": True,
                   "label": f"${_sub(m['upper'])}, {_sub(m['lower'])}$", "label_at": 0.6}]
        tf[f"gi{j}"] = {"pi": {"kp": _r(inner["kp"]), "ki": _r(inner["ki"])}}
        limits[f"gi{j}"] = {"min": _r(d_lo), "max": _r(d_hi)}
        inputs[f"k{j}"] = ({"values": [_r(r[j - 1] / sum(r), 6) for r in settings]} if len(settings) > 1
                           else {"value": _r(ratio[j - 1] / total, 6)})
        inputs[f"i{j}"] = {"probe": _probe(sim, {"name": f"i_{j}", "kind": "current", "element": m["inductor"]})}
        outputs[f"gi{j}"] = {"switches": [m["upper"]], "complement": [m["lower"]], "dead_time": dead_time,
                             "model": model}
        for sw in (m["upper"], m["lower"]):
            sim["components"][sw] = _gate(sim["components"].get(sw), fs, model=model)
    control = {"kind": "control", "name": "current_sharing", "profile": table.get("profile", "ieee-double"),
               "title": "Output-voltage loop with ratio-weighted current sharing",
               "blocks": blocks, "links": links, "loop": {"params": {}, "tf": tf},
               "code": {"fs": fs, "method": "tustin", "arith": "float",
                        "outputs": [f"gi{j}" for j in range(1, n + 1)], "blocks": limits}}
    sim["transient"] = _transient(model, 1 / fs, stop, paired_pwm=True)
    table["closed_loop"] = {"control": control, "inputs": inputs, "outputs": outputs}
    # what the total current limit was sized for: each run's own load is compared with it (load_rating.check)
    table["load_rating"] = {"kind": "current_sharing", "loads": out_loads, "vout": vref,
                            "current_max": _r(current_max), "trip": prot["trip"] if prot else None,
                            "basis": rating_basis}
    signals = {}
    if len(settings) > 1:
        press = [] if select is None else (list(select) if isinstance(select, (list, tuple)) else [select])
        try:
            press = [[float(p[0]), int(p[1])] if isinstance(p, (list, tuple)) else float(p) for p in press]
        except (TypeError, ValueError, IndexError):
            raise LoopError("select 写成按键时刻列表（秒）：时刻 = 切到下一种，[时刻, 序号] = 直接选第几种（从 0 数）") from None
        table["closed_loop"]["selector"] = {"press": press}
        signals["sel"] = _probe(sim, {"name": "sel", "kind": "control", "signal": "selector.state"})
    if prot:
        table["closed_loop"]["protection"] = {
            "sense": [inputs[f"i{j}"]["probe"] for j in range(1, n + 1)], "trip": prot["trip"],
            "filter": prot["filter"], "restart_ramp": prot["restart_ramp"], "restart_inputs": ["vref"],
            **({"reset": prot["reset"]} if prot["reset"] else {})}
        signals.update(oc=_probe(sim, {"name": "oc", "kind": "control", "signal": "protection.state"}),
                       rst=_probe(sim, {"name": "rst", "kind": "control", "signal": "protection.reset"}))
    loops = [
        {"loop": "current", "name": "各模块电流内环", "block": "gi1…", "kp": inner["kp"], "ki": inner["ki"],
         "fc_target": inner["fc_target"], "lowered": inner["lowered"], "peak_scaled": inner["peak_scaled"],
         **got_i, "basis": f"对象 Vin/(sL)·PWM 延时，Vin {vin:g} V、L {l_min:g} H", "note": "输出为占空比"},
        {"loop": "voltage", "name": "输出电压外环", "block": "gv", "kp": outer["kp"], "ki": outer["ki"], **got_v,
         "fc_target": outer["fc_target"], "lowered": outer["lowered"], "peak_scaled": outer["peak_scaled"],
         "basis": f"对象 1/(sC)（空载最慢）×电流闭环，C 合计 {c_total:g} F",
         "note": f"输出为总电流参考，限 0～{current_max:.3g} A；k_j 按比例分给各模块"},
    ]
    if len(settings) > 1:
        notes = [f"分流比 {len(settings)} 种设定：" + "；".join(
                     f"SEL={i}：{text(r)} → k = {[_r(k / sum(r), 4) for k in r]}" for i, r in enumerate(settings))
                 + "。开机为 SEL=0，每按一次切换按钮（closed_loop.selector.press，时刻 s）换到下一种，运行中切换；"
                 f"监测点 {signals['sel']}（SEL）"]
    else:
        notes = [f"分流比 {text(ratio)} → k = {[_r(k / total, 4) for k in ratio]}；"
                 "改比例只改 closed_loop.inputs 的 k_j"]
    notes.append(f"总电流限幅 {current_max:.4g} A，{rating_basis}"
                 + ("。题目最大负载比图中大时，按最大负载给 current_max；仿真前会拿每次运行的负载核对（结果的 load_rating）"
                    if rating_basis.startswith("按图中") else ""))
    if step_report:
        loops[1]["load_step"] = {"limit": steps["limit"], "cases": step_report,
                                 "basis": "平均模型时域计算（含 PWM 延时、占空比与电流限幅），理想阶跃"}
        worst = max(r["deviation"] for r in step_report.values())
        notes.append(f"负载 {steps['text']} 阶跃：预计输出电压偏差 {worst:.3g} V"
                     + (f"（要求 ≤ {steps['limit']:g} V，电压环穿越 {outer['fc']:.4g} Hz）" if steps["limit"] else ""))
        if prot and max(r["sense_peak"] for r in step_report.values()) >= prot["trip"]:
            notes.append(f"注意：阶跃时滤波后的总电流最高 {max(r['sense_peak'] for r in step_report.values()):.3g} A，"
                         f"达到保护动作值 {prot['trip']:g} A，会误动作；加大 filter 或提高 trip")
    if prot:
        notes.append(f"过流保护：各模块电流之和经 {prot['filter']:g} s 一阶滤波超过 {prot['trip']:g} A 即关断全部开关并锁存，"
                     f"控制器积分清零；复位按钮 closed_loop.protection.reset.press（时刻，秒）解除，参考电压在 {prot['restart_ramp']:g} s 内重新爬升。"
                     f"监测点：{signals['oc']}（保护状态，1 = 保护中）、{signals['rst']}（复位按钮）")
    return {"table": table, "control": control, "loops": loops, "notes": notes,
            "map": {"modules": modules, "output_probe": output_probe, **({"signals": signals} if signals else {})}}



# ---------------------------------------------------------------- storage port holding a DC bus
U_LIMIT = 0.3     # the inductor-voltage command is limited to this fraction of the lower port voltage
MARGIN_IN = 0.05 # storage_bus: regulate the input current at least this share below its limit
MARGIN_IN_MAX = 0.2   # a load step needing more margin than this is refused: the loops are too slow for it
# margin over the predicted 1 ms-average overshoot of the input current.  The prediction takes the worse of
# the highest and the lowest storage voltage and is already on the safe side: on the round-5 supercap stage
# (four-switch, 20 kHz, 33 mF bus behind 21 mOhm) ngspice's averaged model gave 0.16 / 0.21 / 0.24 A at a
# storage voltage of 14 / 10 / 9.2 V against 0.31 A predicted, so no further factor is added
MARGIN_SAFETY = 1.0
AVERAGE_SPAN = 1e-3   # the input limit is judged as a 1 ms moving average (supercap 发挥 4a)
FEEDBACK_PM_SLACK = 10.0
GM_MIN = 6.0      # dB: the limiter's loop stays this far below 1 where its phase passes -180 (an input-path LC)
BUS_GAP_MIN = 0.005       # bus reference this far (of vbus, at least 50 mV) below the bus the input holds   # the input-current feedback limiter is kept while its margin is this close to pm
CV_BAND = 0.01    # the storage-voltage limit takes the full charging current away over this fraction


def _duty_limits(fs: float, dead_time: str, rise=EDGE, fall=EDGE) -> tuple[float, float]:
    """(lowest, highest) duty a generated leg can take: control_design's MIN..MAX_DUTY, narrowed to what
    the switched PWM still produces at this frequency, edge time and dead time (closed_loop.leg_duty_span:
    0.94 at 100 kHz, 0.88 at 200 kHz with 50 ns edges and 100 ns dead time)."""
    from .closed_loop import leg_duty_span
    lo = leg_duty_span(fs, number(rise, "rise"), number(fall, "fall"), number(dead_time, "dead_time"))
    return max(cd.MIN_DUTY, lo), min(cd.MAX_DUTY, 1 - lo)


def _storage_leg_limits(comps, outputs) -> tuple[float, float]:
    from .closed_loop import pair_edge_times
    limits = []
    for output in outputs:
        for upper, lower in zip(output["switches"], output["complement"], strict=True):
            high, low = ({edge: number(comps[sw][edge], f"{sw}.{edge}") for edge in ("rise", "fall")}
                         for sw in (upper, lower))
            fs = number(comps[upper]["frequency"], f"{upper}.frequency")
            limits.append(_duty_limits(fs, output["dead_time"], *pair_edge_times(high, low)))
    return max(lo for lo, hi in limits), min(hi for lo, hi in limits)


def storage_pwm_problem(table, sizing) -> str | None:
    """Compare a stored four-switch controller with the PWM the current circuit will generate."""
    if sizing.get("topology") == "four_switch":
        outputs = table["closed_loop"]["outputs"]
        _, available = _storage_leg_limits(table["simulation"]["components"], [outputs["db"], outputs["ds"]])
        designed = sizing["k_m"]
        if available < designed and not math.isclose(available, designed):
            return (f"当前桥臂 PWM 占空比最高 {available:.4g}，低于控制器整定的 {designed:.4g}。"
                    "请按当前开关边沿、频率和死区重新 add_control_loop（gains=retune），再核对供电能力")
    return None


def _rail_of(els, nets, leg) -> str:
    hi, _ = _HIGH_LOW[els[leg[0]]["kind"]]
    return nets[f"{leg[0]}.{hi}"]


def _mid_of(els, nets, leg) -> str:
    _, lo = _HIGH_LOW[els[leg[0]]["kind"]]
    return nets[f"{leg[0]}.{lo}"]


def _caps_across(nets, els, net, ground) -> list[str]:
    return [c for c in _on(nets, els, net, "C") if {nets.get(f"{c}.a"), nets.get(f"{c}.b")} == {net, ground}]


def _volt_probe(sim, name, cap, nets, net):
    pos = "a" if nets.get(f"{cap}.a") == net else "b"
    return _probe(sim, {"name": name, "kind": "voltage", "positive": f"{cap}.{pos}",
                        "negative": f"{cap}.{'b' if pos == 'a' else 'a'}"})


def _resistive_reach(sim, nets, els, ground, start: set) -> set:
    """Nets reached from ``start`` through resistors and two-pin switches not held off, never through an
    inductor, a capacitor or ground: the nets a bank sits on behind a disconnect switch, a fuse or a sense
    resistor, up to the switch node of the leg in front of it."""
    comps = sim["components"]
    edges = []
    for eid, x in els.items():
        if len(x["pins"]) != 2:
            continue
        if x["kind"] == "R" or (x["kind"] in _HIGH_LOW and _held(comps.get(eid, {})) != "off"):
            edges.append(tuple(nets.get(f"{eid}.{p}") for p in x["pins"]))
    seen, todo = set(start), list(start)
    while todo:
        n = todo.pop()
        for a, b in edges:
            for p, q in ((a, b), (b, a)):
                if p == n and q not in seen and q not in (ground, None):
                    seen.add(q)
                    todo.append(q)
    return seen


def _storage_inductor(sim, nets, els, ground, mids, port, given, storage) -> tuple[str, str, str]:
    """(id, net of a, net of b) of the storage converter's inductor: ``given`` (params.inductor), else the
    only inductor with an end on a leg midpoint; with several, the ones whose port reaches the storage
    capacitor (params.storage or bench.storage) through resistors and switches.  Inductors between the
    same two port rails are legs in parallel (interleaved), which storage_bus does not drive."""
    found = []
    for lid, x in els.items():
        if x["kind"] == "L" and (nets.get(f"{lid}.a") in mids or nets.get(f"{lid}.b") in mids):
            found.append((lid, nets.get(f"{lid}.a"), nets.get(f"{lid}.b")))

    def side(net):
        return f"{mids[net][0]}/{mids[net][1]} 中点 {net}" if net in mids else str(net)

    def rails(f):
        return frozenset((port(f[1])[0], port(f[2])[0]))

    def parallel_refusal(group):
        between = "、".join(sorted(str(r) for r in rails(group[0])))
        return LoopError(f"{'、'.join(f[0] for f in group)} 都接在 {between} 之间（几个桥臂交错并联）：storage_bus 只驱动一个桥臂和"
                         "一只电感。交错的储能变换器用 kind generic 写：每相一个电流环（current 读各自的电感），"
                         "interleave 列出这几个环让载波错开")
    if given is not None:
        _given(els, given, "inductor", ("L",), "电感")
        pick = [f for f in found if f[0] == given]
        if not pick:
            raise LoopError(f"{given} 两端都不接桥臂中点（两只开关串成的桥臂）：storage_bus 驱动电感一端（四开关时两端）的桥臂"
                            + (f"；接桥臂中点的电感有 {'、'.join(f[0] for f in found)}" if found else ""))
    if isinstance(storage, str) and els.get(storage, {}).get("kind") == "C":
        # the candidates whose port reaches the storage capacitor through resistors and switches held on
        near = _resistive_reach(sim, nets, els, ground,
                                {nets.get(f"{storage}.{p}") for p in els[storage]["pins"]} - {ground, None})
        reaching = [f for f in found if rails(f) & near or {f[1], f[2]} & near]
    else:
        reaching = None
    if given is not None:
        if reaching and pick[0] not in reaching:
            raise LoopError(f"{given} 的两端都通不到储能电容 {storage}（经电阻、常通开关）：它不是储能变换器的电感；"
                            f"通到 {storage} 的是 {'、'.join(f[0] for f in reaching)}")
    else:
        if not found:
            raise LoopError("找不到一端接桥臂中点（两只开关串成的桥臂）的电感：storage_bus 驱动电感一端（四开关时两端）的桥臂")
        pick = (reaching or found) if len(found) > 1 else found
        if len(pick) > 1:
            if len({rails(f) for f in pick}) == 1:
                raise parallel_refusal(pick)
            raise _ambiguous("接桥臂中点的电感（储能变换器的电感）", "inductor",
                             [(f[0], f"{side(f[1])} — {side(f[2])}") for f in pick],
                             extra="" if storage else "也可以用 params.storage 指明储能电容，只留通到它的那只")
    chosen = pick[0]
    twins = [f for f in found if f[0] != chosen[0] and rails(f) == rails(chosen)]
    if twins:
        raise parallel_refusal([chosen, *twins])
    return chosen


def storage_bus(table: dict, *, vbus: float, vstorage_max: float, charge_current: float,
                discharge_current: float | None = None, input_current_max: float | None = None,
                vstorage_min: float | None = None, storage: str | None = None, input_source: str | None = None,
                input_current_margin: float | None = None,
                fs: float | None = None, fc_i: float | None = None, fc_v: float | None = None,
                pm: float = cd.DEFAULT_PM, model: str = "switching", dead_time: str = DEAD,
                stop: float = 0.02, input_filter: float | None = None,
                load_step: float | list | None = None, source_resistance: float | None = None,
                input_limiter: str = "auto", takeover: bool | dict = False, inductor: str | None = None,
                load: str | None = None) -> dict:
    """Bind a bus-voltage / storage-limit / inductor-current controller to a bidirectional storage port.

    The storage port (a capacitor bank or battery modelled as a capacitor) sits behind a
    four-switch buck-boost (one leg on the bus, one on the storage, the inductor between the
    two switch nodes) or a half bridge (one leg, the inductor to the other port).  Inductor
    current positive = charging (bus -> storage), so the inductor's a end must face the bus.

        i_v   = PI_v(v_bus - V_bus*)         limited -I_dis .. I_ch   bus above its reference: charge
        i_cv  = K_cv (V_sc,max - v_sc)       limited 0 .. I_ch        taper the charge near the limit
        i_lim = i_L + (I_in,set + i_in)/k     limited -I_dis .. I_ch   input current over its limit: discharge
        i_L*  = min(i_v, i_cv, i_lim)
        u     = PI_i(i_L* - i_L)             the voltage across the inductor
        four-switch: d_bus = (KM v_sc + u)/v_bus, d_sc = (KM v_bus - u)/v_sc, KM = the duty limit: one leg
                     held at the limit in the buck or boost region, both modulating where the ports meet
        half bridge on the bus:     d = (v_sc + u)/v_bus
        half bridge on the storage: d = (v_bus - u)/v_sc

    With V_bus* set below the bus voltage the input holds, the bus loop sits at its charging limit
    while the input is there (constant-current charge, tapered by the storage-voltage limit) and
    takes over the bus as soon as the input goes; no mode switch is needed.  i_in is the input
    source's own current probe (into its + terminal: negative while it supplies), hence the plus
    sign at the input-current junction.

    The input limit is judged as a 1 ms moving average in the contest problems, so a load step
    may push the input over it only briefly.  i_lim adds the measured inductor current to the
    scaled excess: with the inner loop holding i_L at i_L*, the step response is that of the
    inner loop itself (input = load + k i_L, so i_L* lands on (I_in,set - load)/k at once), and
    I_in,set sits below I_in,max by input_current_margin to cover what is left.

    The input current does not follow the converter at once: the bus capacitors and the
    resistance between the input source and the bus (source resistance, input switch, sense
    resistor) make a low pass, tau = R_src C_bus.  The limiter's loop gain is checked with it.
    When it leaves too little phase margin (a big bus capacitor behind a few milliohms: the loop
    rings for tens of milliseconds and its 1 ms average overshoots), the limiter takes the
    measured load current instead, which has no such lag:

        i_lim = (I_in,set - i_load)/k + x,  x = integral of k_t (I_in,set - i_in), limited -D..0

    The feedforward places the storage current at once; the slow trim x only takes away what the
    estimate misses (losses, the storage below the bus).  The 1 ms-average overshoot after a load
    step of load_step A (default input_current_max) is computed in the time domain from the same
    loops at the highest and the lowest storage voltage, and the default margin is the larger (at least 5 %); a step that needs more
    than MARGIN_IN_MAX of the limit is refused with the switching frequency that would do.
    """
    if model not in ("switching", "average"):
        raise LoopError("model 只能是 switching 或 average")
    for name, v in (("vbus", vbus), ("vstorage_max", vstorage_max), ("charge_current", charge_current),
                    ("stop", stop)):
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not v > 0:
            raise LoopError(f"{name} 必须为正数")
    table = copy.deepcopy(table)
    nets, sim, els = _nets(table), _sim(table), _elements(table)
    layout = Layout.from_dict(table)
    ground = nets.get(sim.get("ground", ""))
    if ground is None:
        raise LoopError("仿真没有地（simulation.ground）：先 set_simulation(fill_defaults=true)")
    switches = [e for e, x in els.items() if x["kind"] in _HIGH_LOW]
    legs = _legs(layout, nets, switches)
    mids = {_mid_of(els, nets, leg): leg for leg in legs}
    bench = table.get("bench") if isinstance(table.get("bench"), dict) else {}
    storage = storage or bench.get("storage")

    def port(net_end):
        """(rail net, leg or None) of one end of the inductor."""
        if net_end in mids:
            return _rail_of(els, nets, mids[net_end]), mids[net_end]
        return net_end, None
    lid, na, nb = _storage_inductor(sim, nets, els, ground, mids, port, inductor, storage)
    (rail_a, leg_a), (rail_b, leg_b) = port(na), port(nb)
    if rail_a == rail_b:
        raise LoopError(f"{lid} 两端通到同一条母线，不是储能端口与母线之间的双向变换器")

    def has_supply(net):
        return any(x["kind"] in ("V", "I", "R") for eid, x in els.items()
                   if any(nets.get(f"{eid}.{p}") == net for p in x["pins"]))
    if storage is not None:
        if storage not in els or els[storage]["kind"] != "C":
            raise LoopError(f"storage 须是图中储能电容的 id：{storage}")
        rails = {nets.get(f"{storage}.a"), nets.get(f"{storage}.b")}
        storage_path = []
        if rail_b in rails:
            bus_side, sc_side = "a", "b"
        elif rail_a in rails:
            bus_side, sc_side = "b", "a"
        else:
            # a storage bank behind a closed series switch or resistor (a disconnect switch, a fuse): the
            # converter's port is the filter capacitor on the rail, the bank charges through the path
            start = {n: 0.0 for n in rails - {ground, None}}
            reach = _series_reach(sim, nets, els, ground, start, skip={lid}, stop={rail_a, rail_b})
            hit = [(side, reach[rail]) for side, rail in (("b", rail_b), ("a", rail_a)) if rail in reach]
            if not hit:
                off = _series_reach(sim, nets, els, ground, start, skip={lid}, stop={rail_a, rail_b}, with_off=True)
                held_off = sorted({eid for rail in (rail_a, rail_b) if rail in off for eid in off[rail][1]
                                   if _held(sim["components"].get(eid, {})) == "off"})
                raise LoopError(f"{storage} 不接在 {lid} 两侧任一端口上，也没有经串联开关、电阻接到端口上"
                                + (f"（{'、'.join(held_off)} 设为常断：储能和端口是断开的）" if held_off else ""))
            sc_side, (_, storage_path, unsettled) = min(hit, key=lambda h: h[1][0])
            if unsettled:
                raise LoopError(f"{storage} 经 {'、'.join(unsettled)} 接到端口，它不是常通（PWM、按时刻切换或由控制器驱动），"
                                "储能何时接在端口上随它变：把它设为 state=on，或不指定 storage、只按端口电容调")
            bus_side = "a" if sc_side == "b" else "b"
    else:
        sup_a, sup_b = has_supply(rail_a), has_supply(rail_b)
        if sup_a == sup_b:
            raise LoopError(f"分不出 {lid} 哪一侧是母线、哪一侧是储能：用 params.storage 指明储能电容")
        bus_side, sc_side = ("a", "b") if sup_a else ("b", "a")
    if bus_side != "a":
        raise LoopError(f"{lid} 的 a 端须朝母线一侧（电流探针以充电方向为正）：把电感翻转为 a 端接母线侧")
    bus_net, sc_net, bus_leg, sc_leg = rail_a, rail_b, leg_a, leg_b
    bus_caps = _caps_across(nets, els, bus_net, ground)
    sc_caps = _caps_across(nets, els, sc_net, ground)
    if storage is None:
        # the biggest capacitor to ground on the storage rail or behind switches held on and resistors
        # from it (a bank behind a disconnect switch); one behind a switch that is not held on is ambiguous
        reach = _series_reach(sim, nets, els, ground, {sc_net: 0.0}, skip={lid}, stop={bus_net})
        found = []
        for cid, x in els.items():
            if x["kind"] != "C" or ground not in {nets.get(f"{cid}.{p}") for p in x["pins"]}:
                continue
            top = next((nets.get(f"{cid}.{p}") for p in x["pins"] if nets.get(f"{cid}.{p}") != ground), None)
            if top in reach and top != bus_net:
                found.append((_value(sim, cid, unit="F"), cid, reach[top]))
        if not found:
            raise LoopError("储能一侧没有接到地的电容（储能元件用电容表示）")
        _, storage, (_, storage_path, unsettled) = max(found, key=lambda f: f[0])
        if unsettled:
            raise LoopError(f"储能一侧最大的电容 {storage} 经 {'、'.join(unsettled)} 接到端口，它不是常通："
                            "用 params.storage 指明储能电容，并把串联开关设为 state=on")
    # the converter's storage port: the storage itself, or the filter capacitor on the rail in front of it
    port_cap = storage if not storage_path else (max(sc_caps, key=lambda c: _value(sim, c, unit="F"))
                                                 if sc_caps else None)
    if port_cap is None:
        raise LoopError(f"{storage} 经 {'、'.join(storage_path)} 接到端口，端口上还要有一只接地的滤波电容")
    if not bus_caps:
        raise LoopError("母线上没有接到地的电容")
    c_bus = sum(_value(sim, c, unit="F") for c in bus_caps)
    c_sc = _value(sim, storage, unit="F") + (_value(sim, port_cap, unit="F") if port_cap != storage else 0.0)
    l_val = _value(sim, lid, unit="H")
    vmin_given = vstorage_min is not None
    vstorage_min = vstorage_min if vmin_given else 0.6 * vstorage_max
    if not 0 < vstorage_min < vstorage_max:
        raise LoopError("vstorage_min 须在 0 和 vstorage_max 之间")
    if bus_leg and sc_leg:
        topology = "four_switch"
    elif bus_leg:
        topology = "half_bridge_bus"        # leg across the bus, inductor to the (lower) storage
        if vstorage_max >= vbus:
            raise LoopError("半桥接在母线上时储能电压须低于母线（降压充电、升压放电）；储能电压跨过母线时用四开关升降压")
    else:
        topology = "half_bridge_storage"    # leg across the storage, inductor to the (lower) bus
        if vstorage_min <= vbus:
            raise LoopError("半桥接在储能上时储能电压须始终高于母线；储能电压跨过母线时用四开关升降压")
    lead = bus_leg or sc_leg
    if fs is None:
        fs = number(sim["components"].get(lead[0], {}).get("frequency", "100k"), "frequency")
    # four-switch modulation: each leg's duty is k_m x the other port / its own port, k_m the highest duty the
    # switched PWM still gives at this frequency, so the leg on the lower port is held at that limit and the
    # switch node sits at k_m x the lower port (the averaged model and the switched one stop at the same duty)
    legs = {"db": bus_leg, "ds": sc_leg} if topology == "four_switch" else {"dd": lead}
    outputs = {}
    bound = (table.get("closed_loop") or {}).get("control")
    rebuilding = isinstance(bound, dict) and bound.get("name") == "storage_bus"
    for bid, leg in legs.items():
        outputs[bid] = {"switches": [leg[0]], "complement": [leg[1]], "dead_time": dead_time, "model": model}
        for sw in leg:
            old = sim["components"].get(sw, {})
            gate = _gate(old, fs, model=model)
            if rebuilding:
                gate.update({edge: old[edge] for edge in ("rise", "fall") if edge in old})
            sim["components"][sw] = gate
    d_lo, KM = _storage_leg_limits(sim["components"], outputs.values())
    if KM < 0.7:
        raise LoopError(f"开关频率 {fs:g} Hz 时死区 {dead_time} 和开关边沿占去太多，占空比最高只到 {KM:.3g}："
                        "降低开关频率或减小死区")
    # bus loads: they size the discharge limit when it is not given
    bus_loads, drawn = [], 0.0
    for eid, x in els.items():
        on_bus = any(nets.get(f"{eid}.{p}") == bus_net for p in x["pins"])
        if not on_bus or eid in bus_caps:
            continue
        cfg = sim["components"].get(eid, {})
        if x["kind"] == "I" and "dc" in cfg:
            bus_loads.append(eid)
            drawn = max(drawn, abs(_value(sim, eid, "dc", "A")))
        elif x["kind"] == "R" and ground in {nets.get(f"{eid}.{p}") for p in x["pins"]}:
            bus_loads.append(eid)
            drawn = max(drawn, vbus / _value(sim, eid, unit="Ohm"))
    # the share of i_L that reaches the bus at the lowest storage voltage: the four-switch leg on the lower
    # port sits at k_m, a leg across the bus passes v_sc/v_bus of it, an inductor to the bus all of it
    rating = {"vbus": vbus, "topology": topology, **({"k_m": KM} if topology == "four_switch" else {})}
    from .load_rating import STORAGE_EFFICIENCY, bus_share
    if discharge_current is None:
        if not drawn:
            raise LoopError("母线上找不到负载（电流源或接地电阻），请给 discharge_current（放电电流上限，A）")
        discharge_current = 1.5 * drawn / bus_share(rating, vstorage_min)
        rating_basis = f"按图中负载 {drawn:.3g} A 的 1.5 倍"
    else:
        rating_basis = "按给定的 discharge_current"
    if not discharge_current > 0:
        raise LoopError("discharge_current 必须为正")
    if input_current_max is not None:
        sources = [e for e, x in els.items() if x["kind"] == "V" and "dc" in sim["components"].get(e, {})]
        input_source = input_source or bench.get("input")
        if input_source is None:
            if len(sources) != 1:
                raise LoopError("限输入电流需要知道输入电源：用 params.input_source 指明")
            input_source = sources[0]
        if input_source not in els or els[input_source]["kind"] != "V":
            raise LoopError(f"input_source 须是图中的直流电压源：{input_source}")
        if not _value(sim, input_source, "dc", "V") > 0:
            raise LoopError(f"{input_source} 的 dc 须为正（探针读流入正端的电流，供电时为负）")
        if not input_current_max > 0:
            raise LoopError("input_current_max 必须为正")
        if input_current_margin is not None and not 0 <= input_current_margin < input_current_max:
            raise LoopError("input_current_margin 须在 0 和 input_current_max 之间（A，留给负载阶跃时的冲出）")
        if input_limiter not in ("auto", "feedback", "feedforward"):
            raise LoopError("input_limiter 填 auto、feedback（输入电流反馈）或 feedforward（负载电流前馈加输入电流微调）")
    elif input_current_margin is not None or load_step is not None or load is not None:
        raise LoopError("input_current_margin、load_step、load 只和 input_current_max 一起用")

    # ---- probes
    pins = lambda eid, net: next(f"{eid}.{p}" for p in els[eid]["pins"] if nets.get(f"{eid}.{p}") == net)
    vb = _volt_probe(sim, "v_bus", bus_caps[0], nets, bus_net)
    st_net = next((nets.get(f"{storage}.{p}") for p in ("a", "b") if nets.get(f"{storage}.{p}") != ground), sc_net)
    vs = _volt_probe(sim, "v_sc", storage, nets, st_net)
    # the modulation divides by the port voltage; the storage-voltage limit reads the bank itself
    vport = vs if port_cap == storage else _volt_probe(sim, "v_port", port_cap, nets, sc_net)
    il = _probe(sim, {"name": "i_L", "kind": "current", "element": lid})
    iv = _probe(sim, {"name": "i_in", "kind": "current", "element": input_source}) if input_current_max else None

    # ---- tuning on averaged models
    delay = cd._delay(cd.PWM_DELAY / fs)
    plant_i = lambda s: 1 / (s * l_val) * delay(s)
    inner = cd.tune_pi(plant_i, fc_i or cd.INNER_FRACTION * fs, pm)
    got_i = cd._check(lambda s: cd._pi(inner["kp"], inner["ki"])(s) * plant_i(s), 1.0, fs)
    ti = lambda s: cd._pi(inner["kp"], inner["ki"])(s) * plant_i(s)
    ci = lambda s: ti(s) / (1 + ti(s))
    # the bus gives up k x i_L to the charging inductor; k is largest at the top of the storage range
    if topology == "four_switch":
        k_bus = KM * min(vbus, vstorage_max) / vbus
    elif topology == "half_bridge_bus":
        k_bus = vstorage_max / vbus
    else:
        k_bus = 1.0
    plant_v = lambda s: k_bus / (s * c_bus) * ci(s)
    outer = cd.tune_pi(plant_v, fc_v or cd.OUTER_RATIO * got_i["fc"], pm)
    got_v = cd._check(lambda s: cd._pi(outer["kp"], outer["ki"])(s) * plant_v(s), 1.0, fs)
    k_cv = charge_current / (CV_BAND * vstorage_max)
    # near the top of the storage range only part of i_L reaches the bank: the storage-side leg
    # passes d_sc x i_L (four-switch d_sc = KM min(vbus, vsc)/vsc, a leg across the storage
    # vbus/vsc); the storage-voltage loop crosses over at k_cv x that ratio / (2 pi C_sc)
    if topology == "four_switch":
        k_sc = KM * min(vbus, vstorage_max) / vstorage_max
    elif topology == "half_bridge_bus":
        k_sc = 1.0
    else:
        k_sc = vbus / vstorage_max
    # under-voltage stop, the mirror of the charge limit: within the band above vstorage_min the
    # discharge current is taken away, at vstorage_min it is zero.  Its loop crosses over at
    # k_dv x the storage-side current ratio at the bottom of the range / (2 pi C_sc); kept at or
    # below the bus loop's crossover (the band widens instead)
    k_sc_min = (KM * min(vbus, vstorage_min) / vstorage_min if topology == "four_switch"
                else 1.0 if topology == "half_bridge_bus" else vbus / vstorage_min)
    k_dv = discharge_current / (CV_BAND * vstorage_max)
    k_dv = min(k_dv, got_v["fc"] * 2 * math.pi * c_sc / k_sc_min)
    uv_band = discharge_current / k_dv
    loops = [
        {"loop": "current", "name": "电感电流内环", "block": "gi", "kp": inner["kp"], "ki": inner["ki"], **got_i,
         "fc_target": inner["fc_target"], "lowered": inner["lowered"], "peak_scaled": inner["peak_scaled"],
         "basis": f"对象 1/(sL)·PWM 延时，L {l_val:g} H", "note": "输出为电感两端电压 u，经调制换成两桥臂占空比"},
        {"loop": "voltage", "name": "母线电压环", "block": "gv", "kp": outer["kp"], "ki": outer["ki"], **got_v,
         "fc_target": outer["fc_target"], "lowered": outer["lowered"], "peak_scaled": outer["peak_scaled"],
         "basis": f"对象 k/(sC_bus)×电流闭环，C_bus {c_bus:g} F，k {k_bus:.3g}（储能电压最高时，最快）",
         "note": f"母线高于给定时充电、低于给定时放电；输出为电感电流参考，限 −{discharge_current:.3g}～{charge_current:g} A"},
        {"loop": "storage_voltage", "name": "储能限压", "block": "gcv", "kp": k_cv, "ki": 0.0,
         "fc": k_cv * k_sc / (2 * math.pi * c_sc),
         "basis": f"比例环，对象 k_sc/(sC_sc)，C_sc {c_sc:g} F，k_sc {k_sc:.3g}（储能侧电流比，储能 {vstorage_max:g} V 时）",
         "note": f"储能电压在 {vstorage_max:g} V 以下 {CV_BAND * vstorage_max:.3g} V 内逐步减小充电电流，到 {vstorage_max:g} V 为零"},
        {"loop": "storage_undervoltage", "name": "储能欠压停放", "block": "gdv", "kp": k_dv, "ki": 0.0,
         "fc": k_dv * k_sc_min / (2 * math.pi * c_sc),
         "basis": f"比例环，对象 k_sc/(sC_sc)，C_sc {c_sc:g} F，k_sc {k_sc_min:.3g}（储能 {vstorage_min:g} V 时）",
         "note": f"储能电压在 {vstorage_min:g} V 以上 {uv_band:.3g} V 内逐步减小放电电流，到 {vstorage_min:g} V 为零"
                 "（输入限流要求的放电也一起停）"},
    ]
    limiter = None
    takeover_row = None
    if input_current_max:
        limiter = _input_limiter(
            sim=sim, nets=nets, els=els, ground=ground, bus_net=bus_net, bus_caps=bus_caps, c_bus=c_bus,
            input_source=input_source, topology=topology, k_bus=k_bus, l_val=l_val, fs=fs, inner=inner,
            got_i=got_i, ti=ti, pm=pm, u_max=U_LIMIT * min(vbus, vstorage_min), vbus=vbus,
            vstorage_min=vstorage_min, input_current_max=input_current_max, margin=input_current_margin,
            input_filter=input_filter, load_step=load_step, source_resistance=source_resistance,
            mode=input_limiter, discharge_current=discharge_current, charge_current=charge_current, KM=KM,
            load_given=load, load_default=bench.get("load"))
        input_current_margin = limiter["margin"]
        loops.append(limiter["row"])

    # ---- diagram (y up; three reference rows feed two MIN blocks into the current loop)
    lab = lambda leg: f"${_sub(leg[0])}, {_sub(leg[1])}$"
    blocks = [
        _tag("vref", 0.6, 0, "$V_{bus}^{*}$", "ref", 1.0), _sum("ev", 2.0, 0, {"w": "-", "s": "+"}),
        _tag("vbus", 2.0, -1.0, "$v_{bus}$"), _blk("gv", 3.3, 0, "PI"),
        _blk("mn1", 4.9, 0, "MIN", 0.9),
        _blk("mx", 7.7, 0, "MAX", 0.9),
        _sum("ei", 9.3, 0, {"w": "+", "s": "-"}), _tag("il", 9.3, -1.0, "$i_{L}$"), _blk("gi", 10.6, 0, "PI"),
        _tag("vmax", 0.6, -2.0, "$V_{sc,max}$", "ref", 1.25), _sum("ecv", 2.0, -2.0, {"w": "+", "s": "-"}),
        _tag("vsc", 2.0, -3.0, "$v_{sc}$"), _blk("gcv", 3.3, -2.0, "$K_{cv}$"),
        _tag("vmin", 0.6, 1.6, "$V_{sc,min}$", "ref", 1.25), _sum("edv", 2.0, 1.6, {"w": "+", "n": "-"}),
        _tag("vscu", 2.0, 2.6, "$v_{sc}$"), _blk("gdv", 3.3, 1.6, "$K_{dv}$"),
    ]
    links = [
        {"from": "vref.e", "to": "ev.w"}, {"from": "vbus.n", "to": "ev.s"}, {"from": "ev.e", "to": "gv.w"},
        {"from": "gv.e", "to": "mn1.w"}, {"from": "ei.e", "to": "gi.w"}, {"from": "il.n", "to": "ei.s"},
        {"from": "vmax.e", "to": "ecv.w"}, {"from": "vsc.n", "to": "ecv.s"}, {"from": "ecv.e", "to": "gcv.w"},
        {"from": "gcv.e", "via": [[4.9, -2.0]], "to": "mn1.s"},
        {"from": "vmin.e", "to": "edv.w"}, {"from": "vscu.s", "to": "edv.n"}, {"from": "edv.e", "to": "gdv.w"},
        {"from": "gdv.e", "via": [[7.7, 1.6]], "to": "mx.n"},
        {"from": "mx.e", "to": "ei.w", "label": "$i_{L}^{*}$", "label_at": 0.45},
    ]
    functions = {"mn1": {"fn": "min", "in": {"a": "w", "b": "s"}, "out": {"y": "e"}},
                 "mx": {"fn": "max", "in": {"a": "w", "b": "n"}, "out": {"y": "e"}}}
    tf = {"gv": {"pi": {"kp": _r(outer["kp"]), "ki": _r(outer["ki"])}},
          "gi": {"pi": {"kp": _r(inner["kp"]), "ki": _r(inner["ki"])}},
          "gcv": {"gain": _r(k_cv)}, "gdv": {"gain": _r(k_dv)}}
    limits = {"gv": {"min": -_r(discharge_current), "max": _r(charge_current)},
              "gcv": {"min": 0, "max": _r(charge_current)}, "gdv": {"min": -_r(discharge_current), "max": 0}}
    inputs = {"vref": {"value": vbus}, "vbus": {"probe": vb}, "il": {"probe": il},
              "vmax": {"value": vstorage_max}, "vsc": {"probe": vs},
              "vmin": {"value": vstorage_min}, "vscu": {"probe": vs}}
    if input_current_max:
        blocks.append(_blk("mn2", 6.3, 0, "MIN", 0.9))
        links += [{"from": "mn1.e", "to": "mn2.w"},
                  {"from": "mn2.e", "to": "mx.w"},
                  {"from": "eil.e", "via": [[6.3, -4.0]], "to": "mn2.s"}]
        functions["mn2"] = {"fn": "min", "in": {"a": "w", "b": "s"}, "out": {"y": "e"}}
        limits["eil"] = {"min": -_r(discharge_current), "max": _r(charge_current)}
        sensed = {"probe": iv, **({"filter": _r(input_filter, 6)} if input_filter else {})}
        i_set = _r(input_current_max - input_current_margin)
        if limiter["mode"] == "feedback":
            blocks += [_tag("imax", 0.6, -4.0, "$I_{in,set}$", "ref", 1.25),
                       _sum("ein", 2.0, -4.0, {"w": "+", "s": "+"}),
                       _tag("iv", 2.0, -5.0, "$i_{in}$"), _blk("gin", 3.3, -4.0, "$K_{in}$", 0.85),
                       _sum("eil", 4.6, -4.0, {"w": "+", "s": "+"}), _tag("il2", 4.6, -5.0, "$i_{L}$")]
            links += [{"from": "imax.e", "to": "ein.w"}, {"from": "iv.n", "to": "ein.s"},
                      {"from": "ein.e", "to": "gin.w"},
                      {"from": "gin.e", "to": "eil.w"}, {"from": "il2.n", "to": "eil.s"}]
            tf["gin"] = {"gain": _r(limiter["row"]["kp"])}
            inputs.update(imax={"value": i_set}, il2={"probe": il}, iv=sensed)
        else:
            # load-current feedforward (no bus lag) plus a slow input-current trim that may only lower it.
            # The bus current the storage gives is k i_L with k = V_m / v_bus (four-switch, V_m = k_m min(v_bus,
            # v_sc)) or v_sc / v_bus (half bridge on the bus): the feed-forward divides by the measured k, so it
            # is right at every storage voltage and the trim only covers the losses
            blocks += [_tag("imax", 0.6, -4.0, "$I_{in,set}$", "ref", 1.25),
                       _sum("eff", 2.0, -4.0, {"w": "+", "s": "-" if limiter["load_sign"] > 0 else "+"}),
                       _tag("iload", 2.0, -5.0, "$i_{o}$"), _sum("eil", 5.4, -4.0, {"w": "+", "s": "+"})]
            links += [{"from": "imax.e", "to": "eff.w"}, {"from": "iload.n", "to": "eff.s"},
                      {"from": "gff.e", "to": "eil.w"}]
            trim_y = -6.0
            if topology in ("four_switch", "half_bridge_bus"):
                blocks += [{"id": "pff", "type": "mul", "at": [3.0, -4.0]}, _tag("vbus4", 3.0, -5.0, "$v_{bus}$"),
                           {"id": "gff", "type": "div", "at": [4.4, -4.0]}]
                links += [{"from": "eff.e", "to": "pff.w"}, {"from": "vbus4.n", "to": "pff.s"},
                          {"from": "pff.e", "to": "gff.w"}]
                inputs["vbus4"] = {"probe": vb}
                limits["gff"] = {"num": "w", "min": -_r(discharge_current), "max": _r(charge_current)}
                if topology == "four_switch":
                    blocks += [_tag("ckm", 3.0, -3.0, "$1/k_{m}$", "ref", 0.95),
                               _tag("vbus5", 2.4, -5.75, "$v_{bus}$"), _tag("vsc5", 2.4, -6.45, "$v_{sc}$"),
                               _blk("mnv2", 3.8, -6.1, "MIN", 0.9, 1.0)]
                    links += [{"from": "ckm.s", "to": "pff.n"},
                              {"from": "vbus5.e", "to": "mnv2.w+0.35"}, {"from": "vsc5.e", "to": "mnv2.w-0.35"},
                              {"from": "mnv2.e", "via": [[4.4, -6.1]], "to": "gff.s"}]
                    functions["mnv2"] = {"fn": "min", "in": {"a": "w+0.35", "b": "w-0.35"}, "out": {"y": "e"}}
                    inputs.update(ckm={"value": _r(1 / KM)}, vbus5={"probe": vb}, vsc5={"probe": vport})
                    trim_y = -8.0
                else:
                    blocks.append(_tag("vsc5", 4.4, -5.0, "$v_{sc}$"))
                    links.append({"from": "vsc5.n", "to": "gff.s"})
                    inputs["vsc5"] = {"probe": vport}
            else:
                blocks.append(_blk("gff", 3.5, -4.0, "$1/k$", 0.85))
                links.append({"from": "eff.e", "to": "gff.w"})
                tf["gff"] = {"gain": _r(1 / k_bus)}
            # the takeover's detection row goes where the trim row was, the trim one row group lower; the
            # detection's output runs back left under the k-division (route_y) into the setpoint switch
            det_y, route_y = trim_y - 0.4, (-6.9 if topology == "four_switch" else -5.6)
            if takeover:
                trim_y -= 2.4
            blocks += [_tag("imax2", 0.6, trim_y, "$I_{in,set}$", "ref", 1.25),
                       _sum("ein", 2.0, trim_y, {"w": "+", "s": "+"}), _tag("iv", 2.0, trim_y - 1.0, "$i_{in}$"),
                       _blk("gin", 3.3, trim_y, "$k_{t}/s$", 1.05)]
            links += [{"from": "imax2.e", "to": "ein.w"}, {"from": "iv.n", "to": "ein.s"},
                      {"from": "ein.e", "to": "gin.w"}, {"from": "gin.e", "via": [[5.4, trim_y]], "to": "eil.s"}]
            tf["gin"] = {"num": [_r(limiter["row"]["ki"])], "den": [1, 0]}
            limits["gin"] = {"min": -_r(limiter["trim_range"]), "max": 0}
            inputs.update(imax={"value": i_set}, imax2={"value": i_set}, iload={"probe": limiter["load_probe"]},
                          iv=sensed)
            if takeover:
                take = _takeover(takeover, limiter=limiter, sensed=sensed, i_set=i_set,
                                 input_current_max=input_current_max, det_y=det_y, route_y=route_y)
                blocks = [blk for blk in blocks if blk.get("id") != "imax"] + take["blocks"]
                links[:] = [lk for lk in links if lk not in take["replaces"]] + take["links"]
                functions.update(take["functions"])
                tf.update(take["tf"])
                inputs.update(take["inputs"])
                takeover_row = take["row"]
    else:
        links.append({"from": "mn1.e", "to": "mx.w"})
    if takeover and not (input_current_max and limiter["mode"] == "feedforward"):
        raise LoopError("takeover（断电快切）要测负载电流：给 input_current_max，且输入限流用负载电流前馈"
                        "（input_limiter=auto 选中前馈，或写 feedforward）")
    low = min(vbus, vstorage_min)
    limits["gi"] = {"min": -_r(U_LIMIT * low), "max": _r(U_LIMIT * low)}
    x0 = 12.0
    if topology == "four_switch":
        # each leg from the other port's voltage: d_bus = (k_m v_sc + u)/v_bus, d_sc = (k_m v_bus - u)/v_sc with
        # k_m the duty limit.  Storage below the bus (buck): d_sc asks above k_m and is held at the limit, only
        # the bus leg modulates; above the bus (boost) the other way round; close to the bus both modulate.
        # The inductor sees u in all three (the held leg gives exactly k_m x its port), and the switch-node
        # voltage stays at k_m x the lower port: the inductor carries the least current for the power
        blocks += [_sum("sb", x0 + 1.3, 1.2, {"s": "+", "w": "+"}), _sum("ss", x0 + 1.3, -1.2, {"n": "-", "w": "+"}),
                   _tag("vsc2", x0 - 1.3, 1.2, "$v_{sc}$"), _blk("kms", x0, 1.2, "$k_{m}$", 0.7),
                   _tag("vbus2", x0 - 1.3, -1.2, "$v_{bus}$"), _blk("kmb", x0, -1.2, "$k_{m}$", 0.7),
                   {"id": "db", "type": "div", "at": [x0 + 2.6, 1.2]}, _tag("vbus3", x0 + 2.6, 2.3, "$v_{bus}$"),
                   {"id": "ds", "type": "div", "at": [x0 + 2.6, -1.2]}, _tag("vsc3", x0 + 2.6, -2.3, "$v_{sc}$")]
        links += [{"from": "gi.e", "via": [[x0 + 1.3, 0]], "to": "sb.s", "label": "$u$", "label_at": 0.3},
                  {"from": [x0 + 1.3, 0], "to": "ss.n"},
                  {"from": "vsc2.e", "to": "kms.w"}, {"from": "kms.e", "to": "sb.w"},
                  {"from": "vbus2.e", "to": "kmb.w"}, {"from": "kmb.e", "to": "ss.w"},
                  {"from": "sb.e", "to": "db.w"}, {"from": "vbus3.s", "to": "db.n"},
                  {"from": "ss.e", "to": "ds.w"}, {"from": "vsc3.n", "to": "ds.s"},
                  {"from": "db.e", "to": [x0 + 4.4, 1.2], "open": True, "label": lab(bus_leg), "label_at": 0.6},
                  {"from": "ds.e", "to": [x0 + 4.4, -1.2], "open": True, "label": lab(sc_leg), "label_at": 0.6}]
        tf.update(kms={"gain": KM}, kmb={"gain": KM})
        limits.update(db={"num": "w", "min": _r(d_lo), "max": _r(KM)},
                      ds={"num": "w", "min": _r(d_lo), "max": _r(KM)})
        inputs.update(vbus2={"probe": vb}, vsc2={"probe": vport}, vbus3={"probe": vb}, vsc3={"probe": vport})
        modulation = (f"四开关升降压：d_bus = ({KM:g}·v_sc + u)/v_bus，d_sc = ({KM:g}·v_bus − u)/v_sc，占空比限 "
                      f"{d_lo:.4g}～{KM:.4g}（{fs / 1e3:g} kHz、死区 {dead_time} 时 PWM 能给出的范围）。储能低于母线（降压）时储能侧桥臂停在上限、只有母线侧调制，"
                      "高于母线（升压）时反过来，两边接近时两桥臂一起调制；三区连续过渡，不需要切换模式。"
                      f"开关节点电压为 {KM:g}×较低端口电压，电感电流是同功率下最小的")
    else:
        on_bus = topology == "half_bridge_bus"
        other, other_text, rail_text = ("vsc2", "$v_{sc}$", "$v_{bus}$") if on_bus else ("vbus2", "$v_{bus}$", "$v_{sc}$")
        blocks += [_sum("sd", x0 + 0.4, 0, {"w": "+" if on_bus else "-", "n": "+"}),
                   _tag(other, x0 + 0.4, 1.0, other_text),
                   {"id": "dd", "type": "div", "at": [x0 + 1.8, 0]}, _tag("rail", x0 + 1.8, -1.0, rail_text)]
        links += [{"from": "gi.e", "to": "sd.w", "label": "$u$", "label_at": 0.5},
                  {"from": f"{other}.s", "to": "sd.n"}, {"from": "sd.e", "to": "dd.w"},
                  {"from": "rail.n", "to": "dd.s"},
                  {"from": "dd.e", "to": [x0 + 3.6, 0], "open": True, "label": lab(lead), "label_at": 0.6}]
        limits["dd"] = {"num": "w", "min": _r(d_lo), "max": _r(KM)}
        inputs.update({other: {"probe": vport if on_bus else vb}, "rail": {"probe": vb if on_bus else vport}})
        modulation = ("半桥接母线：d = (v_sc + u)/v_bus" if on_bus else "半桥接储能：d = (v_bus − u)/v_sc")
    control = {"kind": "control", "name": "storage_bus", "profile": table.get("profile", "ieee-double"),
               "title": "Bus-voltage loop with storage charge limits and an inductor-current inner loop",
               "blocks": blocks, "links": links, "functions": functions, "loop": {"params": {}, "tf": tf},
               "code": {"fs": fs, "method": "tustin", "arith": "float", "outputs": list(outputs),
                        "blocks": limits}}
    sim["transient"] = _transient(model, 1 / fs, stop, paired_pwm=True)
    table["closed_loop"] = {"control": control, "inputs": inputs, "outputs": outputs}
    # what the discharge limit was sized for: each run's load while the input is off is compared with it
    dc_sources = [e for e, x in els.items() if x["kind"] == "V" and "dc" in sim["components"].get(e, {})]
    rating_source = input_source or bench.get("input") or (dc_sources[0] if len(dc_sources) == 1 else None)
    table["load_rating"] = {"kind": "storage_bus", "loads": bus_loads, "vbus": vbus,
                            "vstorage_min": _r(vstorage_min), "discharge_current": _r(discharge_current),
                            **rating, "uv_band": _r(uv_band), "storage": storage, "source": rating_source, "bus_capacitors": list(bus_caps), "basis": rating_basis}
    table.pop("input_limit", None)
    if input_current_max and limiter.get("load"):
        # what the limiter was sized for: simulate_candidate steps the run's own load and switch timeline
        # through the same loops before it runs (input_limit.check)
        table["input_limit"] = {
            "source": input_source, "load": limiter["load"][0], "load_sign": limiter["load"][1],
            "bus_capacitors": list(bus_caps), "limit": input_current_max,
            "setpoint": _r(input_current_max - input_current_margin),
            "model": {k: (_r(v, 9) if isinstance(v, float) else v) for k, v in limiter["model"].items()},
            # the under-voltage stop takes the discharge away near vstorage_min: the check reads the run's
            # own storage voltage against it
            "storage": {"id": storage, "farad": _r(c_sc, 9), **rating, "vstorage_min": _r(vstorage_min),
                        "uv_band": _r(uv_band), "discharge_current": _r(discharge_current)},
            "note": "add_control_loop 生成：仿真前按实际负载和开关时序核算输入电流 1 ms 平均；改控制器后请重新生成"}
    limit_check = None
    if table.get("input_limit"):
        from .input_limit import check as input_limit_check
        limit_check = input_limit_check(table)
    notes = [
        f"母线给定 {vbus:g} V 要低于有输入时母线的实际电压：有输入时母线电压环停在充电上限（{charge_current:g} A 恒流充电，"
        f"储能接近 {vstorage_max:g} V 时限压环把电流减到零）；输入断开、母线跌到给定时同一个环自动转为放电接管，不用切换模式",
        f"调制：{modulation}",
        f"充电方向为正：{lid} 的电流探针 {il} 以从母线流向储能为正",
        f"放电上限 {discharge_current:.4g} A（{rating_basis}），储能降到 {vstorage_min + uv_band:.4g} V 时能给母线 "
        f"{discharge_current * bus_share(rating, vstorage_min + uv_band) * STORAGE_EFFICIENCY:.4g} A（效率按 "
        f"{STORAGE_EFFICIENCY:.0%} 估），再往下到 {vstorage_min:g} V 线性降到零"
        + ("。题目最大负载比图中大时按它给 discharge_current；仿真前会拿每次运行输入断开时的负载核对（结果的 load_rating）"
           if rating_basis.startswith("按图中") else ""),
        f"欠压停放：储能低于 {vstorage_min:g} V 时停止放电（输入限流要求的放电也停）"
        + ("" if vmin_given else f"。vstorage_min 没给，按上限的 0.6 倍取 {vstorage_min:g} V，请按题目的储能电压下限给"),
    ]
    if input_current_max:
        i_set = input_current_max - input_current_margin
        notes.append(f"输入限流：{iv} 是 {input_source} 流入正端的电流（供电时为负），所以求和点两个都是 +："
                     f"I_in,set + i_in = I_in,set − 输入电流")
        notes += limiter["notes"]
        if limit_check and not limit_check["guaranteed"]:
            notes.append("按图中现在的负载和开关时序：" + limit_check["note"])
    if takeover_row:
        loops.append(takeover_row)
        notes.append("断电快切：" + takeover_row["basis"] + "；" + takeover_row["note"] +
                     "。记录判别结果用控制量测量通道 {\"kind\": \"control\", \"signal\": \"lost.y\"}")
    slowest = min((r for r in loops if r.get("fc")), key=lambda r: r["fc"])
    notes.append(f"最慢的环是{slowest['name']}，穿越 {slowest['fc']:.4g} Hz"
                 + (f"（按储能 {c_sc:g} F；它与储能电容成反比，换容量时按 {k_cv * k_sc:.4g}/(2π·C) 算，{k_sc:.3g} 是储能侧电流比）"
                    if slowest["loop"] == "storage_voltage" else "")
                 + "：plan_evidence 一档复核的 compare.slowest_loop_hz 填它，量漂移的平稳段至少 10 个穿越周期")
    return {"table": table, "control": control, "loops": loops, "notes": notes, "slowest_loop_hz": slowest["fc"],
            **({"input_limit": limit_check} if limit_check else {}),
            "map": {"topology": topology, "inductor": lid, "storage": storage, "bus_capacitors": bus_caps,
                    **({"storage_path": storage_path, "storage_port": port_cap} if storage_path else {}),
                    "bus_leg": list(bus_leg) if bus_leg else None, "storage_leg": list(sc_leg) if sc_leg else None,
                    **({"input_source": input_source} if input_current_max else {}),
                    "probes": {"v_bus": vb, "v_sc": vs, "i_L": il, **({"v_port": vport} if vport != vs else {}),
                   **({"i_in": iv} if iv else {})}}}


def _held(cfg) -> str | None:
    """"on" / "off" for a switch held so for the whole run; None when it is PWM, switched at listed
    instants or driven by the controller (its state is not known before the run)."""
    raw = cfg.get("state", "pwm") if isinstance(cfg, dict) else "pwm"
    if isinstance(raw, str) and raw.strip() in ("on", "off"):
        return raw.strip()
    return None


def _series_reach(sim, nets, els, ground, start, *, skip=(), stop=(), with_off=False) -> dict:
    """Least series resistance from the nets in ``start`` to every net reached through two-pin
    resistors, inductor windings and switches: {net: (ohm, path, unsettled)}.

    A switch held on counts with its ron; one held off is open (``with_off`` keeps it, at roff, only
    to name it when nothing else connects); a PWM, scheduled or controller-driven switch counts as
    closed but is listed in ``unsettled``, so a caller can tell a path that holds for the whole run
    from one that comes and goes.  Nets in ``stop`` are reached but not gone through."""
    import heapq
    comps = sim["components"]

    def edge(eid, x):
        cfg = comps.get(eid, {})
        try:
            if x["kind"] == "R":
                return number(cfg.get("value", "0"), "Ohm"), None
            if x["kind"] == "L":
                return number(cfg.get("series_resistance", "0"), "Ohm"), None
            if x["kind"] in _HIGH_LOW:
                held = _held(cfg)
                if held == "off":
                    return (number(cfg.get("roff", "1G"), "Ohm"), "off") if with_off else None
                return number(cfg.get("ron", "0"), "Ohm"), (None if held == "on" else "unsettled")
        except (TypeError, ValueError):
            return None
        return None
    edges = {}
    for eid, x in els.items():
        if eid in skip or len(x["pins"]) != 2:
            continue
        got = edge(eid, x)
        a, b = (nets.get(f"{eid}.{p}") for p in x["pins"])
        if got is None or ground in (a, b) or None in (a, b) or a == b:
            continue
        edges.setdefault(a, []).append((b, got, eid))
        edges.setdefault(b, []).append((a, got, eid))
    queue = [(r, n, [], []) for n, r in start.items()]
    heapq.heapify(queue)
    out = {}
    while queue:
        r, n, path, unsettled = heapq.heappop(queue)
        if n in out:
            continue
        out[n] = (r, path, unsettled)
        if n in stop:
            continue
        for m, (dr, flag), eid in edges.get(n, []):
            if m not in out:
                heapq.heappush(queue, (r + dr, m, path + [eid], unsettled + ([eid] if flag else [])))
    return out


SOURCE_STATES_MAX = 6      # switches that come and go on the input path whose on/off combinations are tried


def _effective_ohm(edges, start, target) -> float:
    """Resistance between the nets in ``start`` (tied together) and ``target`` of a network of two-terminal
    resistances [(a, b, ohm)], parallel branches included; inf when nothing connects them."""
    import numpy as np
    parent = {}

    def find(n):
        parent.setdefault(n, n)
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    def tie(a, b):
        parent[find(a)] = find(b)
    first = next(iter(start))
    for n in start:
        tie(n, first)
    for a, b, r in edges:
        find(a), find(b)
        if r <= 1e-12:
            tie(a, b)
    src, dst = find(first), find(target)
    if src == dst:
        return 0.0
    adj = {}
    for a, b, r in edges:
        a, b = find(a), find(b)
        if r > 1e-12 and a != b:
            adj.setdefault(a, []).append((b, 1 / r))
            adj.setdefault(b, []).append((a, 1 / r))
    seen, todo = {src}, [src]
    while todo:
        for m, _ in adj.get(todo.pop(), []):
            if m not in seen:
                seen.add(m)
                todo.append(m)
    if dst not in seen:
        return math.inf
    free = [n for n in seen if n != dst]
    idx = {n: i for i, n in enumerate(free)}
    g = np.zeros((len(free), len(free)))
    for n in free:
        for m, y in adj.get(n, []):
            g[idx[n], idx[n]] += y
            if m in idx:
                g[idx[n], idx[m]] -= y
    rhs = np.zeros(len(free))
    rhs[idx[src]] = 1.0
    return float(np.linalg.solve(g, rhs)[idx[src]])


def _input_network(sim, nets, els, ground, source, bus_net, *, skip=()) -> dict:
    """The resistive network between the input source and the bus: {"own": the source's series
    resistance, "start": its nets, "fixed": [(id, a, b, ohm)] of resistors, winding resistances and
    switches held on, "coming": the same for switches that come and go (PWM, listed instants, driven
    by the controller), "off": ids of switches held off that would connect it}.  Only the part between
    the source and the bus counts: the converter behind the bus is not a parallel input path."""
    comps = sim["components"]
    own = number(comps.get(source, {}).get("series_resistance", "0") or "0", "Ohm")
    start = {nets.get(f"{source}.{p}") for p in els[source]["pins"]} - {ground, None}
    fixed, coming, off = [], [], []
    for eid, x in els.items():
        if eid in skip or eid == source or len(x["pins"]) != 2:
            continue
        a, b = (nets.get(f"{eid}.{p}") for p in x["pins"])
        if ground in (a, b) or None in (a, b) or a == b:
            continue
        cfg = comps.get(eid, {})
        try:
            if x["kind"] == "R":
                fixed.append((eid, a, b, number(cfg.get("value", "0"), "Ohm")))
            elif x["kind"] == "L":
                fixed.append((eid, a, b, number(cfg.get("series_resistance", "0"), "Ohm")))
            elif x["kind"] in _HIGH_LOW:
                held = _held(cfg)
                item = (eid, a, b, number(cfg.get("ron", "0"), "Ohm"))
                (off if held == "off" else fixed if held == "on" else coming).append(item)
        except (TypeError, ValueError):
            continue
    # the nets between the source and the bus: reached from the source without going through the bus
    near, todo = set(start), list(start)
    while todo:
        n = todo.pop()
        for _, a, b, _ in fixed + coming + off:
            for p, q in ((a, b), (b, a)):
                if p == n and q != bus_net and q not in near:
                    near.add(q)
                    todo.append(q)
    keep = lambda e: {e[1], e[2]} <= near | {bus_net} and {e[1], e[2]} & near
    return {"own": own, "start": start, "fixed": [e for e in fixed if keep(e)],
            "coming": [e for e in coming if keep(e)], "off": [e for e in off if keep(e)]}


def _network_ohm(net, bus_net, on) -> float:
    """The source-to-bus resistance with the switches in ``on`` (ids of net["coming"]) closed; inf when
    nothing connects them."""
    edges = [(a, b, r) for eid, a, b, r in net["fixed"]] + [(a, b, r) for eid, a, b, r in net["coming"] if eid in on]
    return net["own"] + _effective_ohm(edges, net["start"], bus_net)


def _source_resistance(sim, nets, els, ground, source, bus_net, *, skip=(), measured=None) -> dict:
    """Series resistance from the input source to the bus: resistors, switches' on-resistance and
    inductors' winding resistance between them, parallel branches included.

    A switch held off is open (a gate held at 0 on a precharge bypass leaves the resistor it bypasses);
    one held on counts with its ron.  A switch that comes and goes (PWM, switched at listed instants,
    driven by the controller) gives the network more than one resistance: every on/off combination is
    tried and {"ohm": [lowest, highest]} spans the ones that connect the source (a scheduled input
    disconnect has nothing to limit while open).  "path" is the least-resistance chain with all of them
    on, "switching" the ones that change the result. A measured resistance replaces the resistance
    calculation, while the drawn path still identifies any series inductance."""
    import itertools
    net = _input_network(sim, nets, els, ground, source, bus_net, skip=skip)
    own, start = net["own"], net["start"]
    reach = _series_reach(sim, nets, els, ground, {n: own for n in start}, skip={source, *skip}, stop={bus_net})
    path = reach.get(bus_net, (own, [], []))[1]
    if measured is not None:
        values = measured if isinstance(measured, (list, tuple)) else [measured]
        if not 1 <= len(values) <= 2 or any(not isinstance(v, (int, float)) or isinstance(v, bool)
                                            or not math.isfinite(v) or v < 0 for v in values):
            raise LoopError("source_resistance 须 ≥ 0（Ω，输入电源到母线的串联电阻；随开关变化时写 [最小, 最大]）")
        return {"ohm": [min(values), max(values)], "path": path or ["source_resistance"], "switching": []}
    if bus_net in start or not start:
        return {"ohm": [own, own], "path": [], "switching": []}
    coming = net["coming"]
    if len(coming) > SOURCE_STATES_MAX:
        raise LoopError(f"{source} 到母线之间有 {len(coming)} 只会切换的开关（{'、'.join(e[0] for e in coming)}），"
                        "源阻抗的组合太多：用 params.source_resistance 给实测的输入到母线串联电阻（Ω，或 [最小, 最大]）")
    found = {}
    for states in itertools.product((False, True), repeat=len(coming)):
        r = _network_ohm(net, bus_net, {e[0] for e, st in zip(coming, states) if st})
        if math.isfinite(r):
            found[states] = r
    if not found and net["off"] and math.isfinite(_network_ohm(
            {**net, "fixed": net["fixed"] + net["off"]}, bus_net, {e[0] for e in coming})):
        raise LoopError(f"{source} 到母线没有输入通路：{'、'.join(e[0] for e in net['off'])} 设为常断。"
                        "输入一直断开时不需要限输入电流（去掉 input_current_max），否则把开关设为常通或按时刻接通")
    if not found:
        return {"ohm": [own, own], "path": [], "switching": []}
    lo, hi = min(found.values()), max(found.values())
    switching = [e[0] for i, e in enumerate(coming)
                 if any(abs(found.get(st[:i] + (not st[i],) + st[i + 1:], v) - v) > 1e-12
                        for st, v in found.items())] if hi - lo > 1e-12 else []
    return {"ohm": [lo, hi], "path": path, "switching": switching}


def _bus_loads(nets, els, ground, bus_net, skip) -> list[tuple[str, int]]:
    """The loads on the bus (current sources and resistors to ground): (id, +1 when its current probe
    reads positive while it draws from the bus, else -1)."""
    found = []
    for eid, x in els.items():
        if eid in skip or x["kind"] not in ("I", "R") or len(x["pins"]) != 2:
            continue
        a, b = (nets.get(f"{eid}.{p}") for p in x["pins"])
        if {a, b} == {bus_net, ground}:
            found.append((eid, 1 if a == bus_net else -1))
    return found


def _bus_load(nets, els, ground, bus_net, skip, given=None, default=None) -> tuple[str, int] | None:
    """The load the feed-forward measures: ``given`` (params.load), else ``default`` (bench.load) when it
    is one of the bus loads, else the only one; None when the bus has none or several."""
    found = _bus_loads(nets, els, ground, bus_net, skip)
    if given is not None:
        hit = [f for f in found if f[0] == given]
        if not hit:
            raise LoopError(f"params.load 须是母线 {bus_net} 与地之间的电流源或电阻（负载电流前馈测它的电流），{given!r} 不是"
                            + (f"；母线上的负载有 {'、'.join(f[0] for f in found)}" if found else ""))
        return hit[0]
    hit = [f for f in found if f[0] == default]
    return hit[0] if hit else found[0] if len(found) == 1 else None


COMPOSITE_SPAN = 3e-3     # s: relative timings of a load step and a source-resistance drop searched
COMPOSITE_STEP = 1e-4     # s between searched timings


def _composite(model, *, step, c_bus, r_hi, r_lo, i_max, need) -> dict:
    """Margin that keeps the 1 ms input average within i_max when a load step of ``step`` A and a source
    resistance drop r_hi -> r_lo happen at any relative timing within +-COMPOSITE_SPAN, from the
    timeline model at both storage-voltage ends.  The drop's overshoot grows with the regulated input
    current, so the margin is iterated: I_set = i_max - m, m = worst overshoot at that I_set."""
    import numpy as np
    from . import input_limit as il
    dt = 2 * il.step_of(model)        # the search runs at half the check's resolution
    offsets = np.round(np.arange(-COMPOSITE_SPAN, COMPOSITE_SPAN + COMPOSITE_STEP / 2, COMPOSITE_STEP), 9)
    t_load = COMPOSITE_SPAN + il.AVERAGE_SPAN
    grid = dt * np.arange(int((t_load + COMPOSITE_SPAN + il.settle(model, r_hi * c_bus)) / dt))
    k_ends = np.array(model["k_ends"], dtype=float)
    lanes = [(off, k) for off in offsets for k in range(len(k_ends))]
    load = np.array([np.where(grid >= t_load, step, 0.0) for _ in lanes])
    inv_r = np.array([np.where(grid >= t_load + off, 1 / r_lo, 1 / r_hi) for off, _ in lanes])
    k_plant = np.array([k_ends[k] for _, k in lanes])
    k_ctrl = k_plant if model.get("measured") else np.full(len(lanes), k_ends[0])
    m = need
    for _ in range(8):
        got = il.timeline(model, i_set=i_max - m, c_bus=c_bus, dt=dt, load=load, inv_r=inv_r,
                          k_plant=k_plant, k_ctrl=k_ctrl)
        over = got["worst"] - (i_max - m)
        new = max(need, float(over.max()))
        if abs(new - m) < 1e-4:
            m = new
            break
        m = new
    worst = int(np.argmax(over))
    # timings unsafe with the separate-event margin alone
    got_sep = il.timeline(model, i_set=i_max - need, c_bus=c_bus, dt=dt, load=load, inv_r=inv_r,
                          k_plant=k_plant, k_ctrl=k_ctrl)
    unsafe = sorted({float(lanes[i][0]) for i in range(len(lanes)) if got_sep["worst"][i] - (i_max - need) > need + 1e-9})
    return {"margin_a": m, "worst_offset_s": float(lanes[worst][0]),
            "unsafe_offsets_s": [unsafe[0], unsafe[-1]] if unsafe else None,
            "searched_offsets_s": [-COMPOSITE_SPAN, COMPOSITE_SPAN],
            "basis": "负载阶跃与源阻抗下降按相对时差逐一试算（每 0.1 ms，±3 ms），母线电容状态连续，取整段最大 1 ms 平均"}


def _shave_step(*, mode, l, kp, ki, u_max, fs, k, tau, tau_f, g=0.0, kt=0.0, trim_min=0.0, step,
                i_dis, i_ch, horizon=None, k_plant=None, i0=0.0) -> dict:
    """Input-current overshoot after a load step of ``step`` A while the input limiter holds the input at
    its setpoint, from a time-domain run of the same averaged loops as the generated controller: limiter
    (feedback i_L + g (I_set - i_in), or feedforward (I_set - i_load)/k + trim), current PI (output
    clamped at +-u_max, integrator held while clamped) delayed by the PWM delay, the inductor, the bus
    low pass tau = R_src C_bus and the input-current filter.  Deviations from the steady point (limiter
    active, storage current 0).  ``k`` is the ratio the controller was designed with (its feed-forward
    1/k), ``k_plant`` the converter's at the storage voltage of the run (default the same).  Returns the
    largest 1 ms moving average above the setpoint (A) and when.  ``i0`` starts the input current that
    far above the setpoint with no load step: the source resistance has just fallen (a bypass closing),
    the bus is still at the old drop and recharges through the input."""
    k_plant = k if k_plant is None else k_plant
    dt = 1 / (fs * 100)
    lag = max(1, round(cd.PWM_DELAY / fs / dt))
    span = max(1, round(AVERAGE_SPAN / dt))
    horizon = horizon or max(0.01, 6 * tau + 4 * AVERAGE_SPAN, 6 / max(kt * k, 1e-9) if mode == "feedforward" else 0)
    horizon = min(horizon, 0.2)
    il = x = trim = 0.0
    i_in = meas = i0
    pipe, pos = [0.0] * lag, 0
    ring, rpos, total = [0.0] * span, 0, 0.0
    worst, at, low = 0.0, 0.0, 0.0
    for n in range(int(horizon / dt)):
        ref = il + g * (-meas) if mode == "feedback" else -step / k + trim
        ref = min(max(ref, -i_dis), i_ch)
        e = ref - il
        u = kp * e + x
        uc = min(max(u, -u_max), u_max)
        if uc == u or (u > u_max and e < 0) or (u < -u_max and e > 0):
            x += ki * e * dt
        late, pipe[pos] = pipe[pos], uc
        pos = (pos + 1) % lag
        il += late / l * dt
        target = step + k_plant * il
        i_in = target if tau <= 0 else i_in + (target - i_in) * min(1.0, dt / tau)
        meas = i_in if not tau_f else meas + (i_in - meas) * min(1.0, dt / tau_f)
        if mode == "feedforward":
            trim = min(max(trim - kt * meas * dt, trim_min), 0.0)
        total += i_in - ring[rpos]
        ring[rpos] = i_in
        rpos = (rpos + 1) % span
        mean = total / span
        if mean > worst:
            worst, at = mean, (n + 1) * dt
        low = min(low, mean)
    return {"overshoot": worst, "at_s": at, "undershoot": -low, "final": i_in}


TAKEOVER_SHARE = 0.3    # storage_bus takeover: the input counts as lost below this share of the load current
TAKEOVER_BAND = 0.05    # the detection's dead band, a share of the input current limit


def _takeover(spec, *, limiter, sensed, i_set, input_current_max, det_y, route_y) -> dict:
    """Input-loss fast takeover of storage_bus (takeover=True).

    Without it the storage takes the bus over only after the bus has fallen to its reference
    and the bus loop has unwound from its charging limit.  With it the controller watches the
    input current against the load current it already measures for the limiter:

        x    = s k_l i_load + i_in       (i_in < 0 while the input supplies: x < 0 then)
        lost = hysteresis(x), on at +band, off at -band
        I_in,set -> 0 while lost

    so the load feed-forward (I_in,set - i_load)/k asks at once for the whole load from the
    storage: the input is taken as lost when it supplies less than ``share`` of the load,
    whatever the storage and the load are doing (charging, full, peak shaving below 1/share of
    the load).  Returns the blocks, links, functions, gains and inputs to add, the link it
    replaces and the report row."""
    takeover_settings = spec if isinstance(spec, dict) else {}
    if not isinstance(spec, (bool, dict)) or set(takeover_settings) - {"share"}:
        raise LoopError("takeover 写 true，或 {\"share\": 0.3}（输入电流低于负载电流的这一比例就判为断电）")
    share = takeover_settings.get("share", TAKEOVER_SHARE)
    if not isinstance(share, (int, float)) or isinstance(share, bool) or not 0.05 <= share <= 0.8:
        raise LoopError("takeover.share 在 0.05～0.8 之间：输入电流低于负载电流的这一比例就判为断电")
    band = TAKEOVER_BAND * input_current_max
    y = det_y
    sign = "+" if limiter["load_sign"] > 0 else "-"
    blocks = [{"id": "sim", "type": "block", "at": [0.6, -4.0], "shape": "mux", "size": [1.2, 1.6],
               "port_labels": {"w+0.45": "1", "w-0.45": "0"}},
              _tag("izero", -1.0, -3.55, "$0$", "ref", 0.6), _tag("imax", -1.0, -4.45, "$I_{in,set}$", "ref", 1.4),
              _tag("ilost", 0.6, y, "$i_{o}$"), _blk("klost", 1.8, y, f"${_r(share, 3):g}$", 0.95),
              _sum("elost", 3.0, y, {"w": sign, "s": "+"}), _tag("ivl", 3.0, y - 1.0, "$i_{in}$"),
              {"id": "lost", "type": "block", "at": [4.2, y], "size": [0.8, 0.6], "icon": "hysteresis",
               "label": f"${_r(band, 3):g}\\,/\\,{-_r(band, 3):g}$"}]
    links = [{"from": "izero.e", "to": "sim.w+0.45"}, {"from": "imax.e", "to": "sim.w-0.45"},
             {"from": "sim.e", "to": "eff.w"},
             {"from": "ilost.e", "to": "klost.w"}, {"from": "klost.e", "to": "elost.w"},
             {"from": "ivl.n", "to": "elost.s"}, {"from": "elost.e", "to": "lost.w"},
             {"from": "lost.e", "via": [[4.9, y], [4.9, route_y], [0.6, route_y]], "to": "sim.s"}]
    functions = {"sim": {"fn": "select", "in": {"a": "w+0.45", "b": "w-0.45", "s": "s"}, "out": {"y": "e"}},
                 "lost": {"fn": "hysteresis", "in": {"x": "w"}, "out": {"y": "e"},
                          "params": {"on": _r(band, 6), "off": -_r(band, 6), "initial": 0.0}}}
    row = {"loop": "takeover", "name": "断电快切", "block": "lost", "share": share, "band_a": _r(band, 6),
           "basis": f"输入电流低于负载电流的 {share:g} 倍（死区 ±{band:.3g} A）判为断电：输入限流的设定值切到 0，"
                    "负载电流前馈 (0 − i_o)/k 立即让储能出全部负载电流，不等母线跌到给定",
           "note": "有输入时不论储能在充电、充满还是削峰（负载不超过输入设定值的 1/share 倍）都判为有输入"}
    return {"blocks": blocks, "links": links, "replaces": [{"from": "imax.e", "to": "eff.w"}],
            "functions": functions, "tf": {"klost": {"gain": _r(share, 6)}},
            "inputs": {"izero": {"value": 0.0}, "ilost": {"probe": limiter["load_probe"]}, "ivl": dict(sensed)},
            "row": row}


def _input_limiter(*, sim, nets, els, ground, bus_net, bus_caps, c_bus, input_source, topology, k_bus, l_val,
                   fs, inner, got_i, ti, pm, u_max, vbus, vstorage_min, input_current_max, margin, input_filter,
                   load_step, source_resistance, mode, discharge_current, charge_current, KM, load_given=None,
                   load_default=None) -> dict:
    """Design the input-current limiter of storage_bus (see its docstring)."""
    got = _source_resistance(sim, nets, els, ground, input_source, bus_net, measured=source_resistance)
    (r_lo, r_hi), path, switching = got["ohm"], got["path"], got["switching"]
    # The largest resistance gives the lowest loaded bus voltage and the longest RC lag.
    r_src = r_hi
    tau, tau_lo = r_hi * c_bus, r_lo * c_bus
    tau_f = input_filter or 0.0
    if load_step is None:
        step = input_current_max
    else:
        try:
            pair = [float(v) for v in (load_step if isinstance(load_step, (list, tuple)) else [0, load_step])]
            step = abs(pair[1] - pair[0]) if len(pair) == 2 else None
        except (TypeError, ValueError):
            step = None
        if not step:
            raise LoopError("load_step 写成负载阶跃量（A）或 [起始电流, 终止电流]（A）")
    lpf = cd._lpf(tau_f)
    # an inductor on the input path (an input filter, or the inductor of an input stage held on or run at a
    # fixed duty) makes the bus an LC with the bus capacitors: the input current answers the converter's bus
    # current through 1/(L C s^2 + R C s + 1), resonant at 1/(2 pi sqrt(L C)) with Q = sqrt(L/C)/R.  The loop
    # checks use it with a gain margin, so a resonance inside the limiter's band moves the limiter to the load
    # feed-forward and slows its trim below the resonance (2026-12-03: an input stage, Li 22 uH, in front of the
    # storage converter; on the resistive model the trim crossed at 1 kHz and the 2 kHz resonance grew)
    l_src = sum(_value(sim, e, unit="H") for e in path if els.get(e, {}).get("kind") == "L")

    def check_bus_loop(loop, lowest_hz):
        def at(time_constant):
            return cd._check(lambda s: loop(s) / (1 + s * time_constant + s * s * l_src * c_bus), lowest_hz, fs)

        high_r = at(tau)
        if not l_src or tau_lo == tau:
            return high_r
        # Lower resistance damps the LC less. Keep fc with the limiting phase margin.
        ends = [high_r, at(tau_lo)]
        phase = min(ends, key=lambda g: -math.inf if g["pm"] is None else g["pm"])
        return {**phase, "gm": min((g["gm"] for g in ends if g["gm"] is not None), default=None)}

    stable = lambda g, floor: g["pm"] is not None and g["pm"] >= floor and (g["gm"] is None or g["gm"] >= GM_MIN)
    # feedback: i_L* = i_L + g e, loop gain g k F T_i / (1 + s tau)
    gain_in = lambda a: (lambda s: a * lpf(s) * ti(s))
    trials = [(a / 20, check_bus_loop(gain_in(a / 20), 1.0)) for a in range(20, 1, -1)]
    goal = min(pm, got_i["pm"])
    scale, got_fb = next(((a, g) for a, g in trials if stable(g, goal - 0.5)),
                         max(trials, key=lambda t: (t[1]["gm"] is None or t[1]["gm"] >= GM_MIN, t[1]["pm"] or -999)))
    load = _bus_load(nets, els, ground, bus_net, set(bus_caps), load_given, load_default)
    feedback_ok = stable(got_fb, goal - FEEDBACK_PM_SLACK)
    f_r = 1 / (2 * math.pi * math.sqrt(l_src * c_bus)) if l_src > 0 else None
    # what the input-current feedback is left with, and why: the R C lag, or the input path's LC resonance
    fb_left = ("只剩 " + (f"{got_fb['pm']:.0f}° 相位裕度" if got_fb["pm"] is not None else "无穿越")
               + (f"、{got_fb['gm']:.1f} dB 增益裕度" if got_fb["gm"] is not None and got_fb["gm"] < GM_MIN else ""))
    lag = (f"输入通路的 {l_src * 1e6:.3g} µH 电感与母线电容 {c_bus * 1e3:.4g} mF 在 {f_r:.4g} Hz 谐振" if f_r else
           f"母线电容 {c_bus * 1e3:.4g} mF 和输入串联电阻 {r_src * 1e3:.3g} mΩ 让输入电流滞后 {tau * 1e6:.2g} µs")
    if mode == "feedback" or (mode == "auto" and feedback_ok):
        chosen = "feedback"
    elif load is None:
        why = (f"{lag}：按输入电流反馈的限流环{fb_left}，会振荡、1 ms 平均冲出上限。" if mode == "auto" else "")
        several = _bus_loads(nets, els, ground, bus_net, set(bus_caps))
        if several:
            raise _ambiguous(why + "负载电流前馈要测母线上的负载，母线上的负载", "load",
                             [(eid, "电流源" if els[eid]["kind"] == "I" else "接地电阻") for eid, _ in several],
                             extra="写在 bench.load 里也可以")
        raise LoopError(
            why + "需要前馈负载电流，但母线上找不到负载（母线与地之间的电流源或电阻）。把负载画在母线上，或减小母线电容"
            "（给 source_resistance 指明实际串联电阻也可以）")
    else:
        chosen = "feedforward"
    # the storage voltage below the bus lowers k: the converter's bus current rises more slowly for the same
    # inductor-current slope, so the step is predicted at both ends of the storage voltage
    k_min = {"four_switch": KM * min(vbus, vstorage_min) / vbus,
             "half_bridge_bus": vstorage_min / vbus}.get(topology, k_bus)
    common = dict(l=l_val, kp=inner["kp"], ki=inner["ki"], u_max=u_max, fs=fs, k=k_bus, tau_f=tau_f,
                  step=step, i_dis=discharge_current, i_ch=charge_current)
    taus = sorted({tau, tau_lo})
    row = {"loop": "input_current", "name": "输入限流环", "block": "gin", "limit": input_current_max,
           # the feedback limiter is kept down to this margin (below it the feed-forward one is used)
           "pm_goal": goal - FEEDBACK_PM_SLACK if chosen == "feedback" else pm,
           "mode": chosen, "bus_time_constant_s": tau, "source_resistance_ohm": r_src,
           "source_path": path, "load_step_a": step}
    if r_hi - r_lo > 1e-12:
        row.update(source_resistance_range_ohm=[r_lo, r_hi], bus_time_constant_range_s=[tau_lo, tau],
                   **({"source_switching": switching} if switching else {}))
    lc_note = None
    if f_r:
        q = math.sqrt(l_src / c_bus) / r_lo if r_lo > 0 else math.inf
        row.update(source_inductance_h=l_src, bus_resonance_hz=f_r, bus_q=q)
        coils = "、".join(e for e in path if els.get(e, {}).get("kind") == "L")
        lc_note = (f"输入经电感 {coils}（共 {l_src * 1e6:.3g} µH）接母线，与母线电容 {c_bus * 1e3:.4g} mF 在 {f_r:.4g} Hz 谐振"
                   f"（最大 Q ≈ {q:.2g}）：限流环按输入电阻两端分别核对相位、增益裕度（增益裕度目标至少 {GM_MIN:g} dB），"
                   "1 ms 平均的时域预测和仿真前的输入限流核算仍按电阻通路算，没算谐振，以仿真读数为准"
                   + (f"。Q 大于 1：负载阶跃后输入电流在 {f_r:.4g} Hz 振荡、逐渐衰减；要压住就在母线上并一条阻尼支路，"
                      f"约 {math.sqrt(l_src / c_bus):.3g} Ω 串 {4 * c_bus * 1e3:.3g} mF（R ≈ √(L/C_bus)、C ≈ 4·C_bus）"
                      if q > 1 else ""))
    bus_text = (f"输入经 {'、'.join(path) if path and path != ['source_resistance'] else '串联电阻'} 约 {r_src * 1e3:.3g} mΩ 接母线，"
                f"母线电容 {c_bus * 1e3:.4g} mF：输入电流相对储能电流有 τ = {tau * 1e6:.2g} µs 的滞后，计入环路增益"
                + (f"（{'、'.join(switching) or '会切换的开关'} 接通时源阻抗降到 {r_lo * 1e3:.3g} mΩ、τ {tau_lo * 1e6:.2g} µs，"
                   "负载阶跃更快传到输入，冲出按两种情况中较大的留余量）" if len(taus) > 1 else "")) if tau else \
        "输入电源直接接母线（串联电阻 0），输入电流随储能电流即时变化"
    out = {"mode": chosen, "notes": [lc_note] if lc_note else []}
    if chosen == "feedback":
        g_in = scale / k_bus
        run = lambda kp_, **kw: _shave_step(mode="feedback", g=g_in, k_plant=kp_, **{**common, **kw})
        model = {"mode": "feedback", "g": g_in, "measured": False}
        pred = max((run(kp_, tau=t_) for kp_ in (k_bus, k_min) for t_ in taus), key=lambda r: r["overshoot"])
        row.update(kp=g_in, ki=0.0, **got_fb,
                   basis=(f"i_L* = i_L + g·(I_in,set − 输入电流)：输入电流 ≈ (负载电流 + k·i_L)/(1 + sτ)，k {k_bus:.3g}"
                          "（储能电压最高时）；" + bus_text + "；" +
                          (f"输入电流经 {tau_f * 1e6:.3g} µs 一阶滤波（与控制器相同），" if tau_f else
                           "输入电流与 i_L 同样直接采样、不另加滤波，") + f"g = {scale:.3g}/k"))
        if not feedback_ok:
            out["notes"].append(f"input_limiter=feedback：{lag}，限流环{fb_left}，阶跃后会振荡；"
                                "建议 input_limiter=auto 改用负载电流前馈")
    else:
        eid, sign = load
        out["load_probe"] = _probe(sim, {"name": "i_load", "kind": "current", "element": eid})
        out["load_sign"] = sign
        # the feed-forward divides by the measured k where the topology gives it: the trim covers the losses
        # (a tenth of the limit); with a fixed 1/k it also covers k falling with the storage voltage
        trim = (0.0 if topology in ("four_switch", "half_bridge_bus")
                else input_current_max * (1 / k_min - 1 / k_bus)) + 0.1 * input_current_max / k_min
        ci = lambda s: ti(s) / (1 + ti(s))
        f_t = min(got_i["fc"] / 10, 1 / (2 * math.pi * tau) if tau else got_i["fc"] / 10)
        for _ in range(60):
            kt = 2 * math.pi * f_t / k_bus
            got_t = check_bus_loop(lambda s: kt / s * k_bus * ci(s) * lpf(s), f_t / 100)
            if stable(got_t, goal):
                break
            f_t *= 0.8
        measured = topology in ("four_switch", "half_bridge_bus")
        run = lambda kp_, **kw: _shave_step(mode="feedforward", kt=kt, trim_min=-trim, k_plant=kp_,
                                            **{**common, "k": kp_ if measured else k_bus, **kw})
        model = {"mode": "feedforward", "kt": kt, "trim_min": -trim, "measured": measured}
        pred = max((run(kp_, tau=t_) for kp_ in (k_bus, k_min) for t_ in taus), key=lambda r: r["overshoot"])
        row.update(kp=0.0, ki=kt, **got_t, trim_range=trim, load_element=eid,
                   basis=(f"i_L* = (I_in,set − 负载电流)/k + ∫k_t(I_in,set − 输入电流)：前馈 {eid} 的负载电流，不经母线滞后；"
                          + {"four_switch": f"k = {KM:g}·min(v_bus, v_sc)/v_bus 由实测电压算，储能电压变化时前馈仍准；",
                             "half_bridge_bus": "k = v_sc/v_bus 由实测电压算，储能电压变化时前馈仍准；"}.get(
                              topology, f"k 取 {k_bus:.3g}；") +
                          f"{bus_text}；" + (f"输入电流经 {tau_f * 1e6:.3g} µs 一阶滤波（与控制器相同）；" if tau_f else "") +
                          f"输入电流反馈在这里{fb_left}，所以只作慢速微调，"
                          f"k_t = {kt:.4g} /s，穿越 {got_t['fc']:.3g} Hz，限 −{trim:.3g}～0 A（只往保守方向调）"))
        out["trim_range"] = trim
        out["notes"].append(
            f"输入限流用负载电流前馈：{lag}，按输入电流反馈的限流环{fb_left}（会振荡）。"
            f"改为测 {eid} 的电流直接算储能该放的电流，输入电流只用来慢速修正损耗和 k 的偏差")
    over = pred["overshoot"]
    need = max(MARGIN_IN * input_current_max, MARGIN_SAFETY * over)
    # the source resistance falling while the input is limited (a bypass closing): the bus is still at the
    # old drop I (R_hi - R_lo) below its new level and recharges C_bus through the input, which the limiter
    # cannot stop through the bus lag.  The 1 ms average then rises by c x I_set, so I_set = I_max - m with
    # m = c (I_max - m), i.e. m = c I_max/(1 + c)
    event = None
    if r_hi - r_lo > 1e-12:
        if r_lo <= 0:
            raise LoopError(
                f"{'、'.join(switching) or '输入路径上的开关'} 接通时输入电源到母线的电阻为 0：接通瞬间母线电容直接从输入充电，"
                "输入电流不受限。给这条支路画上实际电阻，或用 params.source_resistance 给实测值")
        unit = _r(input_current_max * (r_hi / r_lo - 1), 6)
        hit = max((run(kp_, tau=tau_lo, step=0.0, i0=unit) for kp_ in (k_bus, k_min)), key=lambda r: r["overshoot"])
        c_ev = hit["overshoot"] / input_current_max
        event = {"overshoot_1ms_per_a": c_ev, "at_s": hit["at_s"], "margin_a": c_ev * input_current_max / (1 + c_ev),
                 "source_resistance_ohm": [r_hi, r_lo], "switches": switching}
        need = max(need, event["margin_a"])
    model.update(l=l_val, kp=inner["kp"], ki=inner["ki"], u_max=u_max, fs=fs, k_ends=[k_bus, k_min],
                 tau_f=tau_f, i_dis=discharge_current, i_ch=charge_current)
    # a load step and the source resistance falling at nearly the same time add up: the bus is still
    # recharging from one when the other comes.  Their worst relative timing is searched on the same
    # loops; when even that fits within MARGIN_IN_MAX the limit holds whatever the timing
    composite = None
    if event:
        composite = _composite(model, step=step, c_bus=c_bus, r_hi=r_hi, r_lo=r_lo, i_max=input_current_max,
                               need=need)
        if composite["margin_a"] <= MARGIN_IN_MAX * input_current_max:
            need = max(need, composite["margin_a"])
    row["predicted"] = {"overshoot_1ms_a": over, "at_s": pred["at_s"], "load_step_a": step,
                        "basis": "平均模型时域计算：同样的限流律、电流 PI（含限幅与 PWM 延时）、电感、母线低通和输入滤波，理想阶跃；"
                                 f"储能电压最高（k {k_bus:.3g}）和最低（k {k_min:.3g}）两端取较大者"
                                 + (f"；源阻抗随 {'、'.join(switching) or '开关'} 在 {r_lo * 1e3:.3g}～{r_hi * 1e3:.3g} mΩ 间变化，"
                                    f"τ 两端（{tau_lo * 1e6:.3g}、{tau * 1e6:.3g} µs）都算" if len(taus) > 1 else "")}
    if event:
        row["predicted"]["source_drop"] = {
            **event, "basis": f"输入正在限流时源阻抗由 {r_hi * 1e3:.3g} 降到 {r_lo * 1e3:.3g} mΩ：母线电容要多充 I·ΔR 的电压，"
                              "这部分电荷经输入流入、限流环隔着母线滞后来不及压住；1 ms 平均多出的电流与输入电流成正比，"
                              "余量按 m = c·I_max/(1 + c) 留"}
    if composite:
        row["predicted"]["composite"] = composite
    if margin is None:
        if need > MARGIN_IN_MAX * input_current_max and chosen == "feedback" and not feedback_ok:
            raise LoopError(
                f"负载阶跃 {step:g} A 后，输入电流 1 ms 滑动平均预计冲出 {over:.3g} A：{lag}，按输入电流反馈的限流环"
                f"{fb_left}，阶跃后振荡。用 input_limiter=auto（负载电流前馈）")
        if event and need > MARGIN_IN_MAX * input_current_max and event["margin_a"] >= need:
            raise LoopError(
                f"输入正在限流时 {'、'.join(switching) or '输入路径上的开关'} 接通，源阻抗由 {r_hi * 1e3:.3g} 降到 "
                f"{r_lo * 1e3:.3g} mΩ：母线电容经输入补充电，1 ms 平均预计多出设定值的 {event['overshoot_1ms_per_a']:.0%}，"
                f"要留 {need:.3g} A，超过上限的 {MARGIN_IN_MAX:.0%}。让它在输入电流还小时（限流起作用之前，如预充电结束时）接通"
                "并保持，用 state 写成常通后再生成；或减小两种情况的电阻差")
        if need > MARGIN_IN_MAX * input_current_max:
            fs_need = fs * need / (MARGIN_IN_MAX * input_current_max)
            raise LoopError(
                f"负载阶跃 {step:g} A 后，输入电流 1 ms 滑动平均预计冲出 {over:.3g} A（{chosen}，开关频率 {fs / 1e3:.4g} kHz，"
                f"电流环穿越 {got_i['fc']:.3g} Hz）：要留 {need:.3g} A 余量，超过上限的 {MARGIN_IN_MAX:.0%}，"
                f"设定值太低，平均负载可能就超过它、储能被放空。电流环太慢：把开关频率提到约 {fs_need / 1e3:.3g} kHz 以上"
                "（电流环随之加快），或减小电感；确实只有这么大的余量时自己给 input_current_margin")
        margin = need
    elif margin < max(over, event["margin_a"] if event else 0.0):
        raise LoopError(
            f"input_current_margin {margin:.3g} A 小于预计的 1 ms 平均冲出（负载阶跃 {step:g} A 后 {over:.3g} A"
            + (f"，源阻抗随 {'、'.join(switching) or '开关'} 降低时 {event['margin_a']:.3g} A" if event else "")
            + f"），判 1 ms 平均时会超上限；至少给 {need:.3g} A，或提高开关频率让电流环更快")
    i_set = input_current_max - margin
    row["setpoint"] = _r(i_set)
    row["margin"] = margin
    if composite:
        composite["guaranteed"] = composite["margin_a"] <= margin + 1e-9
        if not composite["guaranteed"]:
            bad = composite["unsafe_offsets_s"]
            out["notes"].append(
                f"注意：负载阶跃 {step:g} A 和 {'、'.join(switching) or '输入路径上的开关'} 接通若在 "
                f"{bad[0] * 1e3:.3g}～{bad[1] * 1e3:.3g} ms 的相对时差内先后发生（正值为开关在阶跃之后），"
                f"两者的冲出叠加，要留 {composite['margin_a']:.3g} A，超过上限的 {MARGIN_IN_MAX:.0%}，这时不保证 1 ms 平均"
                f"不超过 {input_current_max:g} A。仿真前会按实际时序再核一次（结果的 input_limit）")
    out["model"] = model
    out["load"] = load
    out["notes"].append(
        f"输入上限 {input_current_max:g} A 按 1 ms 滑动平均判：负载阶跃 {step:g} A 后预计冲出 {over:.3g} A"
        f"（{pred['at_s'] * 1e3:.2g} ms 处）"
        + (f"，{'、'.join(switching) or '输入路径上的开关'} 接通、源阻抗由 {r_hi * 1e3:.3g} 降到 {r_lo * 1e3:.3g} mΩ 时"
           f"多出 {event['overshoot_1ms_per_a'] * i_set:.3g} A" if event else "")
        + f"，所以按 {i_set:.4g} A 调节，留 {margin:.3g} A。"
        "设定值还要高于削峰周期的平均负载电流（加损耗），否则储能越放越低；仿真后用 1 ms 滑动平均核对，"
        "仍超就加大 input_current_margin，不要改上限")
    # with the input there the bus sits at V_in - I_in R_src, lowest at the regulated input current: the
    # bus reference must stay below it, or the bus loop discharges the storage while the input is present
    v_in = _value(sim, input_source, "dc", "V")
    v_hold = v_in - i_set * r_src
    gap = v_hold - vbus
    row["bus_hold_v"] = v_hold
    if gap <= 0:
        raise LoopError(
            f"母线给定 {vbus:g} V 不低于有输入时母线的电压：{input_source} {v_in:g} V 经 {r_src * 1e3:.3g} mΩ、"
            f"输入 {i_set:.4g} A 时母线只有 {v_hold:.4g} V，母线电压环会在有输入时就放储能。把 vbus 设到 "
            f"{v_hold - max(BUS_GAP_MIN * vbus, 0.05):.4g} V 以下")
    if gap < max(BUS_GAP_MIN * vbus, 0.05):
        out["notes"].append(
            f"注意：有输入、输入电流 {i_set:.4g} A 时母线约 {v_hold:.4g} V，只比母线给定 {vbus:g} V 高 {gap * 1e3:.3g} mV；"
            "采样误差、电源电压偏低或输入路径上的采样电阻都会吃掉这点余量，使储能在有输入时放电。"
            f"建议 vbus 不高于 {v_hold - max(BUS_GAP_MIN * vbus, 0.05):.4g} V（母线允许范围内）")
    out.update(margin=margin, row=row)
    return out


DEVIATION_MARGIN = 0.85   # tune the voltage loop to this fraction of the allowed deviation
FC_V_MAX = 0.4            # the voltage loop crosses at most at this fraction of the current loop's crossover
TRIP_HEADROOM = 1.1       # default current limit above the trip level


def _sharing_protection(raw) -> dict | None:
    if raw is None or raw is False:
        return None
    if not isinstance(raw, dict) or set(raw) - {"trip", "filter", "reset", "restart_ramp"} or "trip" not in raw:
        raise LoopError("protection 写成 {trip: 动作电流 A, filter: 滤波时间常数 s（默认 1 ms）, "
                        "restart_ramp: 复位后参考重新爬升的时长 s（默认 10 ms）, "
                        "reset: [复位按下时刻 s, ...] 或 {press: [...], width: s}}")
    try:
        trip = float(raw["trip"])
        flt = float(raw.get("filter", 1e-3))
        restart = float(raw.get("restart_ramp", 0.01))
    except (TypeError, ValueError):
        raise LoopError("protection.trip、filter、restart_ramp 须为数值") from None
    if not trip > 0 or flt < 0 or restart < 0:
        raise LoopError("protection.trip 须为正，filter、restart_ramp 不能小于 0")
    reset = raw.get("reset")
    if isinstance(reset, (list, int, float)):
        reset = {"press": reset if isinstance(reset, list) else [reset]}
    return {"trip": trip, "filter": flt, "reset": reset, "restart_ramp": restart}


def _load_step(load_step, max_deviation) -> dict | None:
    if load_step is None:
        if max_deviation is not None:
            raise LoopError("给了 max_deviation 也要给 load_step [起始电流, 终止电流]（A）")
        return None
    try:
        a, b = (float(x) for x in load_step)
        limit = None if max_deviation is None else float(max_deviation)
    except (TypeError, ValueError):
        raise LoopError("load_step 写成 [起始电流, 终止电流]（A），max_deviation 为允许的电压偏差（V）") from None
    if a < 0 or b < 0 or a == b or (limit is not None and limit <= 0):
        raise LoopError("load_step 的两个电流须 ≥ 0 且不相等；max_deviation 须为正")
    return {"cases": [(a, b), (b, a)], "limit": limit, "text": f"{a:g}↔{b:g} A"}


def step_deviation(*, vref, vin, inductances, c, fs, kpv, kiv, kpi, kii, current_max, shares, i_from, i_to,
                   sense_filter=0.0, horizon=None) -> dict:
    """Output-voltage deviation after an ideal load step, from a time-domain run
    of the averaged modules with the same loops as the generated controller:
    voltage PI -> total current (0..current_max) -> share k_j -> current PI ->
    duty (MIN..MAX_DUTY) delayed by the PWM delay -> inductor -> output capacitor.
    Starts in steady state at i_from.  Euler steps of a hundredth of a switching
    period; integrators stop while their output is clamped (as the simulated
    controller's back-calculation does)."""
    dt = 1 / (fs * 100)
    lag = max(1, round(cd.PWM_DELAY / fs / dt))
    n = len(inductances)
    v, cur = vref, [k * i_from for k in shares]
    xv, d0 = i_from, vref / vin
    xi = [d0] * n
    pipe = [[d0] * lag for _ in range(n)]
    pos, worst, at = 0, 0.0, 0.0
    sense, sense_peak = sum(cur), sum(cur)
    alpha = dt / sense_filter if sense_filter else 1.0
    # the deviation peaks well inside the voltage PI's zero time constant kp/ki
    horizon = horizon or min(0.02, max(8 * kpv / kiv if kiv else 0.01, 5 * sense_filter))
    for k in range(int(horizon / dt)):
        ev = vref - v
        uv = kpv * ev + xv
        ref = min(max(uv, 0.0), current_max)
        if not ((uv > current_max and ev > 0) or (uv < 0 and ev < 0)):
            xv += kiv * ev * dt
        dv = (sum(cur) - i_to) / c
        for j in range(n):
            e = shares[j] * ref - cur[j]
            u = kpi * e + xi[j]
            d = min(max(u, cd.MIN_DUTY), cd.MAX_DUTY)
            if not ((u > cd.MAX_DUTY and e > 0) or (u < cd.MIN_DUTY and e < 0)):
                xi[j] += kii * e * dt
            late, pipe[j][pos] = pipe[j][pos], d
            cur[j] += (vin * late - v) / inductances[j] * dt
        pos = (pos + 1) % lag
        v += dv * dt
        sense += min(alpha, 1.0) * (sum(cur) - sense)
        sense_peak = max(sense_peak, sense)
        if abs(v - vref) > worst:
            worst, at = abs(v - vref), (k + 1) * dt
    return {"deviation": _r(worst, 4), "at": _r(at, 3), "sense_peak": _r(sense_peak, 4)}



KEEP_BAND = 0.01          # gains re-tuned to within this of the bound controller's are not changed
GAINS = ("auto", "keep", "retune")


def _number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _gain_text(item: dict) -> str:
    if "pi" in item:
        return f"kp {item['pi']['kp']:g}、ki {item['pi']['ki']:g}"
    if "gain" in item:
        return f"增益 {item['gain']:g}"
    return f"num {item['num']}、den {item['den']}"


def _pi_gains(control) -> dict:
    """{block: (values, item)} of every tuned block of a control diagram: PI (kp, ki), plain gains
    (the storage limits K_cv / K_dv, the input limiter's K_in) and num/den transfer functions (k_t/s)."""
    tf = ((control or {}).get("loop") or {}).get("tf") or {}
    found = {}
    for block, item in tf.items():
        if not isinstance(item, dict):
            continue
        if control.get("name") == "storage_bus" and block in ("kms", "kmb"):
            # Physical PWM duty ceilings must follow the gates even when the tuned loop gains are kept.
            continue
        pi = item.get("pi")
        if isinstance(pi, dict) and all(_number(pi.get(k)) for k in ("kp", "ki")):
            found[block] = ((float(pi["kp"]), float(pi["ki"])), copy.deepcopy(item))
        elif _number(item.get("gain")):
            found[block] = ((float(item["gain"]),), copy.deepcopy(item))
        elif isinstance(item.get("num"), list) and isinstance(item.get("den"), list) \
                and all(_number(v) for v in item["num"] + item["den"]):
            found[block] = (tuple(float(v) for v in item["num"] + item["den"]), copy.deepcopy(item))
    return found


def _carry_gains(made: dict, before: dict, gains: str) -> None:
    """Keep the bound controller's gains when the new tuning is the same design.

    A circuit that already carries this controller is tuned again whenever the model kind, a ratio or
    a protection setting is changed.  A parasitic added in between (1 uF on 3600 uF) moves the gains
    in their fourth digit, and records taken before and after would then belong to two controllers:
    the averaged and the switching model could no longer be compared.  So gains within KEEP_BAND of
    the bound ones are left as they were; a larger change is made and said, never made silently.
    Every tuned block counts: PI blocks, and the gains of the limit and limiter loops beside them.
    """
    after = _pi_gains(made["control"])
    if set(after) != set(before) or any(len(after[b][0]) != len(before[b][0]) for b in after):
        if gains == "keep":
            raise LoopError("电路里已有的控制器和这次生成的环路不一样（整定的方块 "
                            f"{'、'.join(sorted(before))} 对 {'、'.join(sorted(after))}），不能沿用参数")
        made["notes"].insert(0, "注意：控制器结构变了（整定的方块 " + "、".join(sorted(before)) + " → "
                                + "、".join(sorted(after)) + "），参数按这次重新整定；此前用原控制器跑出的波形"
                                "不属于这一版设计")
        made["gains"] = {"mode": "restructured", "before": sorted(before), "after": sorted(after)}
        return
    moved = {b: (before[b], after[b]) for b in after if before[b][0] != after[b][0]}
    if not moved:
        return
    worst = max(abs(new - old) / abs(old) if old else (0.0 if new == old else math.inf)
                for (olds, _), (news, _) in moved.values() for old, new in zip(olds, news))
    shown = "；".join(f"{b}：{_gain_text(o[1])} → {_gain_text(n[1])}" for b, (o, n) in moved.items())
    if gains == "keep" or gains == "auto" and worst <= KEEP_BAND:
        for control in (made["control"], made["table"]["closed_loop"]["control"]):
            for block, (_, item) in before.items():
                control["loop"]["tf"][block] = copy.deepcopy(item)
        for row in made["loops"]:
            block = row["block"].split("/")[0].rstrip("…")
            if block in moved:
                item = before[block][1]
                if "pi" in item:
                    row.update(kp=item["pi"]["kp"], ki=item["pi"]["ki"], kept=True)
                elif "gain" in item:
                    row.update(kp=item["gain"], kept=True)
                else:
                    row.update(ki=item["num"][0], kept=True)
                if worst > KEEP_BAND:
                    for key in ("fc", "pm", "gm"):      # those were worked out for the re-tuned gains
                        row.pop(key, None)
        made["gains"] = {"mode": "kept", "difference": worst,
                         "blocks": {b: {"kept": list(o[0]), "tuned": list(n[0])} for b, (o, n) in moved.items()}}
        why = (f"相差最多 {worst * 100:.2g}%，不超过 {KEEP_BAND * 100:g}% 时自动沿用" if gains == "auto"
               else f"相差最多 {worst * 100:.3g}%，按 gains=\"keep\" 沿用；各环的穿越频率和裕度没有按沿用的参数重算")
        made["notes"].insert(0, "控制器参数沿用电路里已有的，没有改（按现在的元件值重新整定会是 " + shown + f"；{why}）。"
                                "这样换模型、改比例或加一点寄生参数之后仍是同一版控制器，平均模型和开关模型的波形可以放在一起比。"
                                "要改用重新整定的参数，传 gains=\"retune\"")
        return
    made["gains"] = {"mode": "retuned", "difference": worst,
                     "blocks": {b: {"before": list(o[0]), "tuned": list(n[0])} for b, (o, n) in moved.items()}}
    made["notes"].insert(0, "注意：控制器参数变了（" + shown + f"，相差最多 {worst * 100:.3g}%）。这是按现在的元件值和指标重新整定的结果；"
                            "此前用原参数跑出的波形不属于这一版设计，不能和这一版的波形拼在一起判定。"
                            "要保留原来的参数，传 gains=\"keep\"")


PM_SLACK = 5.0      # a loop this many degrees under its phase-margin goal is reported


def tuning_notes(loops: list[dict], pm: float) -> list[str]:
    """What the tuning gave up, per loop: a crossover lowered for want of phase, a gain lowered under a
    resonance, a margin left short.  Without them the caller reads the bandwidth it asked for."""
    notes = []
    for r in loops:
        if r.get("kept"):
            continue        # gains carried over: the crossover and margins worked out were the re-tuned gains'
        fc = r.get("fc")
        if r.get("lowered") and r.get("fc_target") and fc is not None:
            notes.append(f"{r['name']}：目标穿越 {r['fc_target']:.4g} Hz 处相位不够 {r.get('pm_goal', pm):g}° 裕度，"
                         f"已降到 {fc:.4g} Hz，带宽比目标低")
        if r.get("peak_scaled") and fc is not None:
            notes.append(f"{r['name']}：穿越频率以上有谐振峰，为不再穿越已压低增益，实际穿越 {fc:.4g} Hz")
        goal = r.get("pm_goal", pm)
        if r.get("pm") is not None and r["pm"] < goal - PM_SLACK:
            notes.append(f"{r['name']}：相位裕度只有 {r['pm']:.1f}°，低于目标 {goal:g}°，需复核")
        gm = r.get("gm")
        if gm is not None and not math.isinf(gm) and gm < cd.MIN_GM:
            notes.append(f"{r['name']}：增益裕度只有 {gm:.1f} dB，低于 {cd.MIN_GM:g} dB，需复核")
    return notes


# what a circuit's table sets for the solver besides its times: a controller's run needs none of them changed
KEPT_SOLVER = ("node_capacitance", "current_tolerance", "voltage_tolerance", "trtol")


def _set_by_table(cfg: dict, key: str, fields) -> float | None:
    """The value a table gives a setting, None when it is absent or the form's own default."""
    default = next((d for k, _, d in fields if k == key), "0")
    try:
        value = number(cfg[key], key)
    except (KeyError, TypeError, ValueError):
        return None
    return value if not math.isclose(value, number(default, key), rel_tol=1e-9) else None


def keep_settings(new: dict, old: dict) -> list[str]:
    """Put back what the circuit's own table set for the simulation where the switched run with the new controller can
    use it (times that resolve the carrier, solver tolerances, gate edges), and say what was changed and why.  Until
    2026-12-30 the times, the tolerances and the edges were all written over without a word."""
    from .spice import FIELDS, TRANSIENT_FIELDS
    made, had = (t.get("simulation") or {} for t in (new, old))
    tr, before = made.get("transient") or {}, had.get("transient") or {}
    comps, old_comps = made.get("components") or {}, had.get("components") or {}
    kept, changed, notes = [], [], []
    if tr and tr != before and "trtol" in tr:           # a switched run (_transient)
        carriers = [number(c["frequency"], "frequency") for c in comps.values()
                    if isinstance(c, dict) and c.get("frequency") and "state" not in c]
        carriers += [number(o["frequency_max"], "frequency_max")
                     for o in ((new.get("closed_loop") or {}).get("outputs") or {}).values() if o.get("frequency_max")]
        step, max_step = (_set_by_table(before, k, TRANSIENT_FIELDS) for k in ("step", "max_step"))
        # the generator's own setting resolves a bridge leg's edges with half the output interval
        paired = number(tr["max_step"], "max_step") < number(tr["step"], "step") * (1 - 1e-9)
        stop, most = number(tr["stop"], "stop"), 1 / max(carriers) / 50 * (1 + 1e-9) if carriers else 0.0
        # a finer output interval than the generated one is not kept: the record of every long case grows with it, past
        # the row limit the case is no longer run in one piece (it is said below, set_simulation sets it back)
        fits = (step is not None and "fine_start" not in tr and number(tr["step"], "step") <= step * (1 + 1e-9)
                and step <= most and stop / step <= MAX_ROWS and abs(stop / step - round(stop / step)) < 1e-6)
        record = step if fits else number(tr["step"], "step")
        if fits and step != number(tr["step"], "step"):
            tr["step"] = before["step"]
            kept.append(f"step {before['step']}")
        if max_step is not None and "fine_start" not in tr and max_step <= min(most / (2 if paired else 1), record) * (1 + 1e-9) \
                and stop / max_step <= 10**6:
            if max_step != number(tr["max_step"], "max_step"):
                tr["max_step"] = before["max_step"]
                kept.append(f"max_step {before['max_step']}")
        elif number(tr["max_step"], "max_step") > record:
            tr["max_step"] = tr["step"]
        for key, value in (("step", step), ("max_step", max_step)):
            if value is not None and not math.isclose(value, number(tr[key], key), rel_tol=1e-9):
                changed.append(f"{key} {before[key]} → {tr[key]}")
        for key in KEPT_SOLVER:
            value = _set_by_table(before, key, TRANSIENT_FIELDS)
            if value is not None and value != number(tr.get(key, 0), key):
                tr[key] = before[key]
                kept.append(f"{key} {before[key]}")
        for key in ("reltol", "gear_reltol"):
            value = _set_by_table(before, key, TRANSIENT_FIELDS)
            if value is not None and value != number(tr.get(key, 0), key):
                changed.append(f"{key} {before[key]} → {tr.get(key, '0')}")
    edged, blunt = {}, {}
    # an edge shorter than half the largest step is not resolved: a 20 ns edge at 100 ns steps put 0.1 mV of numerical
    # noise on an output that read to 0.1 uV before
    resolved = number(tr["max_step"], "max_step") / 2 * (1 - 1e-9) if tr.get("max_step") else 0.0
    for sw, cfg in comps.items():
        old_cfg = old_comps.get(sw)
        if not isinstance(cfg, dict) or not isinstance(old_cfg, dict) or cfg.get("rise") != EDGE or cfg.get("fall") != EDGE:
            continue
        for key in ("rise", "fall"):
            value = _set_by_table(old_cfg, key, FIELDS["nmos"])
            # the generated duty limits hold for edges up to EDGE (_duty_limits)
            if value is not None and value < number(EDGE, "edge"):
                if value >= resolved:
                    cfg[key] = old_cfg[key]
                    edged.setdefault(old_cfg[key], []).append(f"{sw}.{key}")
                else:
                    blunt.setdefault(old_cfg[key], []).append(f"{sw}.{key}")
            elif value is not None and value > number(EDGE, "edge") * (1 + 1e-9):
                changed.append(f"{sw}.{key} {old_cfg[key]} → {EDGE}")
    kept += [f"{'、'.join(where)} {value}" for value, where in edged.items()]
    if blunt and "trtol" in tr:
        notes.append("开关边沿按 " + EDGE + " 仿真：" + "；".join(f"{'、'.join(where)} 原来写的 {value}" for value, where in blunt.items())
                     + f"，最大步长 {tr['max_step']} 分辨不了。要用原来的边沿（最低占空也随之变小），用 set_simulation 把 max_step "
                       "改到边沿的 2 倍以内，同时把 rise、fall 写回去")
    if kept:
        notes.append("沿用电路表里已设的仿真设置：" + "；".join(kept))
    if changed:
        notes.append("改了电路表里已设的仿真设置：" + "；".join(changed)
                     + "（开关模型每个开关周期至少 50 个输出点，桥臂再细一倍，相对容差 1m 才起得来；"
                       "要用别的值，在接好控制器以后用 set_simulation 改）")
    return notes


def build(kind: str, table: dict, params: dict | None = None) -> dict:
    params = dict(params or {})
    gains = params.pop("gains", "auto")
    if gains not in GAINS:
        raise LoopError(f"gains 只能是 {'、'.join(GAINS)}")
    if kind == "pfc_inverter3":
        fn = pfc_inverter3
    elif kind == "current_sharing":
        fn = current_sharing
    elif kind == "storage_bus":
        fn = storage_bus
    elif kind == "generic":
        from .control_generic import generic as fn
        if gains != "auto":
            raise LoopError("generic 的增益由 loops 里各环的 controller 给出，不用 gains")
    else:
        raise LoopError(f"kind 只能是 {KINDS}")
    bound = (table.get("closed_loop") or {}).get("control")
    before = (_pi_gains(bound) if isinstance(bound, dict) and bound.get("name") == kind and kind != "generic"
              else {})
    if gains == "keep" and not before:
        raise LoopError("gains=\"keep\" 要沿用电路里已有的同一种控制器的参数，这个电路里还没有；去掉 gains 由工具整定")
    try:
        inspect.signature(fn).bind(table, **params)
    except TypeError as exc:
        raise LoopError(f"{kind} 的参数有误：{exc}") from exc
    made = fn({k: v for k, v in table.items() if k != "load_rating"}, **params)
    if before:
        _carry_gains(made, before, gains)
    made["notes"] += keep_settings(made["table"], table)
    made["notes"] += tuning_notes(made["loops"], params.get("pm", cd.DEFAULT_PM))
    from .load_rating import check as load_check
    if (rating := load_check(made["table"])) and not rating["ok"]:
        # the load drawn now already exceeds what the limits carry (the limits were given too small)
        made["notes"].append("按图中现在的负载：" + rating["note"])
    if rating:
        made["load_rating"] = rating
    return made
