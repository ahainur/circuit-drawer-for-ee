"""Inrush when a switch parallels one stiff voltage onto another.

The sixth trial run (2026-11-30) closed a switch between the converter's storage-port filter capacitor
(11.97 V) and the supercapacitor bank (9 V) through about 25 mOhm: roughly 119 A for a few microseconds.
The charge-current limiter regulates the inductor current, and this current does not flow through the
inductor, so nothing limits it.  A design review asks "who limits the current when this closes?";
this module finds the places where the answer is "only the wiring resistance".

A *store* is a capacitor to ground or a DC voltage source to ground.  At every instant a series switch
closes (and at t = 0 for whatever is already connected), the stores on the two sides that reach the
switch through resistors and closed switches only (an inductor in the way limits di/dt and ends the
search) are paired:

    peak current = voltage difference / loop resistance        (ESR, switch on-resistance, resistors)
    time constant = loop resistance x series capacitance

The voltage difference is the stores' initial values, unless
1. the two were already joined through a resistor before the switch closed (a precharge resistor being
   bypassed): the difference left after that time is used, for an input precharge with everything else
   the resistor charges or feeds (``passive_charge``);
2. ``voltage_at`` is given (a finished run with voltage probes across both stores): the voltages
   measured just before the closing instant are used.  A converter regulating one side before the
   switch closes moves it away from its initial value, and only the run shows that.

A contact the controller closes (a precharge bypass driven by a delay in the logic) counts like one on a
timetable: ``start_chain`` works out from the controller when it closes.  A time that depends on something only
a run shows is reported as such, never left out silently.

The charge left across a precharge resistor is worked out with every converter shut.  Whoever closes the
bypass, ``start_chain.Precharge`` says whether they are until then; where one is released earlier, or that
cannot be told, the current it draws holds a voltage across the resistor this estimate knows nothing about.
The closing is then flagged ("unblocked"), whatever the estimate, until a run has measured it: the voltages on
both sides, or the current through the contact (``current_at``).  A record is evidence of a small surge only if
its samples around the closing lie no further apart than the surge lasts, whatever they read: between two samples
20 us apart a surge of 0.3 us comes and goes, and a converter released there has pulled its capacitor down.  A
probe that is missing or a record that does not reach the closing is no evidence either; the text says what to add.
A reading over the limit always counts.
"""
from __future__ import annotations

import heapq
import math
from typing import Callable

from .sim_setup import _HIGH_LOW
from .spice import SpiceError, number, switch_state

INRUSH_RATIO = 2.0      # a surge above twice the largest working current is a design-review item: contacts,
                        # fuses and connectors are commonly rated 1.5 to 2 times the working current
DELTA_MIN = 0.01        # suppress small voltage differences only when the resulting current is also small
NO_YARDSTICK_A = 5.0    # no problem limit and no load current in the circuit: surges above 10 A are flagged
EVENTS_MAX = 12         # events listed at most, largest surge first
DRIVEN_EARLY = 5e-4     # voltages before a controller-driven closing are read this share of its time ...
DRIVEN_EARLY_S = 2e-6   # ... plus this (s) earlier than the derived instant: start_chain places each logic step to
                        # 1e-4 of its time or 1 us, and a chain has a few steps
CHARGE_MARGIN = 1.05    # the whole passive circuit replaces the two-store estimate when it leaves this much more ...
CHARGE_NOISE = 1e-6     # ... and more than this share of the voltages paired: the march's own error
FINE_TAUS = 1.0         # a record can clear a closing with samples at most this many time constants apart; it is asked
FINE_ASKED = 1 / 3      # for this many, where the decay between two samples hides less than a third of the surge
PEAK_TAUS = 5.0         # a recorded surge is looked for this many time constants after the closing ...
PULSE_SAMPLES = 10      # resolve a known PWM pulse as finely as spice.check_pwm_timing requires of the solver
PULSE_ASKED = 0.9       # the interval asked for, of the one that will do: the number is rounded in the text and a
                        # recorded interval lies a hair over the one that was set
CONTACT_S = 2e-6        # ... plus the time (s) a contact takes to follow its signal in the deck


def _num(cfg: dict, key: str, default: float = 0.0) -> float:
    try:
        return number(cfg.get(key, default) if cfg.get(key, "") != "" else default, key)
    except (SpiceError, TypeError, ValueError):
        return default


def _context(table: dict):
    sim = table.get("simulation") or {}
    comps = sim.get("components") or {}
    nets = table.get("netlist") or {}
    els = {e["id"]: e for e in table.get("elements", []) if isinstance(e, dict) and "id" in e}
    return sim, comps, nets, els, nets.get(sim.get("ground", ""))


def stores(table: dict) -> list[dict]:
    """Capacitors and DC voltage sources with one end on ground: {id, net, volts, ohm, farad}."""
    sim, comps, nets, els, ground = _context(table)
    out = []
    for eid, x in els.items():
        cfg = comps.get(eid)
        if x.get("kind") not in ("C", "V") or not isinstance(cfg, dict) or ground is None:
            continue
        a, b = nets.get(f"{eid}.a"), nets.get(f"{eid}.b")
        if (a == ground) == (b == ground) or None in (a, b):
            continue
        ohm = _num(cfg, "series_resistance")
        if x["kind"] == "C":
            if "initial" not in cfg or "value" not in cfg:
                continue
            v = _num(cfg, "initial")                       # the capacitor's a - b voltage
            volts, net, farad = (v, a, _num(cfg, "value")) if b == ground else (-v, b, _num(cfg, "value"))
            if not farad > 0:
                continue
        else:
            if "dc" not in cfg or cfg.get("wave") or _num(cfg, "series_inductance") > 0:
                continue                                   # a source behind its own inductance is not stiff
            v = _num(cfg, "dc")                            # the source's b (+) - a voltage
            volts, net, farad = (v, b, math.inf) if a == ground else (-v, a, math.inf)
        out.append({"id": eid, "net": net, "volts": volts, "ohm": ohm, "farad": farad})
    return out


def _series(table: dict) -> list[dict]:
    """Resistors and switches between two nets off ground: {id, a, b, ohm, schedule}.  ``schedule`` is
    [(t, on)] for a switch held or switched at listed instants, None for a resistor (always there);
    PWM and controller-driven switches are left out: they are the converter, not a contactor."""
    sim, comps, nets, els, ground = _context(table)
    out = []
    for eid, x in els.items():
        kind, cfg = x.get("kind"), comps.get(eid, {})
        if kind == "R":
            pins = ("a", "b")
        elif kind in _HIGH_LOW:
            pins = _HIGH_LOW[kind]
        else:
            continue
        a, b = (nets.get(f"{eid}.{p}") for p in pins)
        if None in (a, b) or ground in (a, b) or a == b:
            continue
        if kind == "R":
            out.append({"id": eid, "a": a, "b": b, "ohm": _num(cfg, "value"), "schedule": None})
            continue
        try:
            got = switch_state(cfg, eid)
        except SpiceError:
            got = None
        if got is None:
            continue
        out.append({"id": eid, "a": a, "b": b, "ohm": _num(cfg, "ron"),
                    "schedule": [(t, level > 0.5) for t, level in got]})
    return out


def _closed(edge: dict, t: float) -> bool:
    if edge["schedule"] is None:
        return True
    return [on for at, on in edge["schedule"] if at <= t][-1]


def _reach(edges: list[dict], start: str, t: float, skip: str | None = None) -> dict:
    """{net: (ohm, [element ids])} reached from ``start`` through what is closed at ``t``."""
    adj = {}
    for e in edges:
        if e["id"] != skip and _closed(e, t):
            adj.setdefault(e["a"], []).append((e["b"], e))
            adj.setdefault(e["b"], []).append((e["a"], e))
    out, queue, n = {}, [(0.0, 0, start, [])], 0
    while queue:
        r, _, net, path = heapq.heappop(queue)
        if net in out:
            continue
        out[net] = (r, path)
        for other, e in adj.get(net, []):
            if other not in out:
                n += 1
                heapq.heappush(queue, (r + e["ohm"], n, other, path + [e["id"]]))
    return out


def _working_current(table: dict) -> float:
    """The largest current the circuit is set up to carry on purpose: current-source loads and
    resistor loads on a DC source's voltage."""
    sim, comps, nets, els, ground = _context(table)
    best, volts = 0.0, [abs(s["volts"]) for s in stores(table)]
    for eid, x in els.items():
        cfg = comps.get(eid, {})
        if x.get("kind") == "I":
            wave = cfg.get("wave") if isinstance(cfg.get("wave"), dict) else {}
            levels = [cfg.get("dc"), wave.get("initial"), wave.get("final")]
            levels += [p[1] for p in wave.get("points", []) if isinstance(p, (list, tuple)) and len(p) == 2]
            for v in levels:
                try:
                    best = max(best, abs(number(v, eid)))
                except (SpiceError, TypeError, ValueError):
                    pass
        elif x.get("kind") == "R" and ground in (nets.get(f"{eid}.a"), nets.get(f"{eid}.b")) and volts:
            r = _num(cfg, "value")
            if r > 0:
                best = max(best, max(volts) / r)
    return best


def allowed(table: dict, limit_a: float | None = None) -> tuple[float, float]:
    """(the current a surge is weighed against, the surge above which it is flagged)."""
    yardstick = limit_a or _working_current(table) or NO_YARDSTICK_A
    return yardstick, limit_a or INRUSH_RATIO * yardstick


def _ohm(r: float) -> str:
    return f"{r * 1e3:.3g} mΩ" if r < 1 else f"{r:.3g} Ω"


def _text(ev: dict, limit: float | None) -> str:
    """One event in words: the estimate, then what the record adds to it."""
    if ev.get("unblocked") and not ev.get("settled"):
        return _unblocked_text(ev)
    if ev.get("unblocked") and ev["basis"] != "measured":       # the estimate does not hold: the current recorded does
        return f"{_when(ev)}，{_who(ev)}" + _measured_text(ev) + (f"。{_cure(ev)}" if ev["flag"] else "")
    return _estimate_text(ev, limit) + _measured_text(ev) + (
        f"。{_who(ev)}" + (f"。{_cure(ev)}" if ev["flag"] else "") if ev.get("unblocked") else "")


def _measured_text(ev: dict) -> str:
    if ev.get("measured_a") is None:
        return ""
    return (f"。仿真录到的电流峰值 {ev['measured_a']:.3g} A（{ev['measured_on']}）"
            + ("，超过允许范围" if ev["measured_a"] > ev["threshold_a"] else "，在允许范围内" if ev.get("unblocked") else ""))


def _who(ev: dict) -> str:
    """The converters behind the resistor that are, or may be, running when its bypass closes."""
    row = _first(ev)
    names = "、".join(dict.fromkeys(n for r in ev["unblocked"] if r["running"] is row["running"] for n in r["switches"]))
    if row["running"]:
        return f"合闸前 {names} 没有封锁" + (f"（{row['why']}）" if row["why"] else "")
    return f"合闸前 {names} 有没有封锁确认不了（{row['why']}）"


def _first(ev: dict) -> dict:
    return next((r for r in ev["unblocked"] if r["running"]), ev["unblocked"][0])


def _cure(ev: dict) -> str:
    row = _first(ev)
    if row["enable"]:
        return f"把放行改到 {ev['switch']} 合上之后"
    if row["output"] is None:
        return f"把它们的 delay 放到 {ev['switch']} 合上之后，或改由控制器放行"
    return f"给变换器加使能（output.enable），{ev['switch']} 合上之后再放行"


def _when(ev: dict) -> str:
    if ev["switch"] is None:
        return "上电瞬间（t = 0）"
    if ev.get("driven"):
        how = "仿真记录" if ev.get("recorded") else "按控制逻辑推算约"
        return f"{ev['switch']} 由控制器合上时（{how} {ev['t_s'] * 1e3:.5g} ms）"
    return f"{ev['t_s'] * 1e3:.6g} ms {ev['switch']} 合上时"


def _unblocked_text(ev: dict) -> str:
    """A precharge bypass that closes while a converter behind the resistor runs, or may run, with nothing
    measured: no estimate."""
    text = f"{_when(ev)}，{_who(ev)}，冲击电流这里估不准" + (
        f"（只按预充剩下的压差 {ev['delta_v']:.3g} V 就已经约 {ev['peak_a']:.3g} A）" if ev["peak_a"] > ev["threshold_a"] else "")
    ohm = (ev.get("precharge") or {}).get("ohm")
    if ohm and ev["loop_ohm"] > 0:
        text += (f"。预充回路 {_ohm(ohm)} 上每流过 1 mA，合到 {_ohm(ev['loop_ohm'])} 上就是 {1e-3 * ohm / ev['loop_ohm']:.3g} A，"
                 f"超过 {ev['threshold_a'] * ev['loop_ohm'] / ohm * 1e3:.3g} mA 就越过 {ev['threshold_a']:.3g} A")
    return text + f"。{ev['wanted']}" + (f"。{_cure(ev)}" if _first(ev)["running"] else "")


def _estimate_text(ev: dict, limit: float | None) -> str:
    a, b = ev["between"]
    when = _when(ev)
    if ev["basis"] == "precharged":
        how = (f"两侧此前已经经 {'、'.join(ev['precharge']['through']) or '电阻'} 相连 "
               f"{ev['precharge']['for_s'] * 1e3:.4g} ms，按剩下的压差 {ev['delta_v'] * 1e3:.3g} mV 估算"
               + ("，已计入经电感和二极管一起充电的其他电容和负载" if ev["precharge"].get("whole_circuit") else "")
               + ("；前提是合闸前没有变换器在充放这两个电容，有的话以实测的合闸前电压为准" if ev["precharge"].get("two_capacitors") else ""))
    else:
        how = {"initial": "按两侧初始电压估算", "measured": "按仿真里合闸前一刻两侧的实测电压"}[ev["basis"]]
    tau = f"，时间常数约 {ev['tau_s'] * 1e6:.3g} µs" if math.isfinite(ev["tau_s"]) else ""
    if ev["peak_a"] <= ev["threshold_a"]:
        return (f"{when}，{a}（{ev['volts'][0]:.4g} V）并到 {b}（{ev['volts'][1]:.4g} V），回路电阻 {_ohm(ev['loop_ohm'])}："
                f"冲击电流约 {ev['peak_a']:.3g} A{tau}（{how}），" +
                ("估算在允许范围内" if ev["flag"] else "在允许范围内"))
    if ev["basis"] == "precharged" and limit and ev["loop_ohm"] > 0 and ev["precharge"].get("tau_s"):
        ends, target = ev["precharge"].get("ends_v", 0.0), limit * ev["loop_ohm"]
        said = (f"{when}，{a} 和 {b} 之间的预充还没完成：压差还有 {ev['delta_v']:.3g} V，旁路回路只有 {_ohm(ev['loop_ohm'])}，"
                f"冲击电流约 {ev['peak_a']:.3g} A{tau}（{how}）")
        if ends >= target:
            return (f"{said}。预充电阻后面一直有负载取电，再等压差也只能降到 {ends:.3g} V（要降到 {target * 1e3:.3g} mV 以下）："
                    f"{ev['switch'] or '旁路'} 合上之前先断开这个负载")
        more = ev["precharge"]["tau_s"] * math.log((ev["delta_v"] - ends) / (target - ends))
        return (f"{said}。预充时间常数约 {ev['precharge']['tau_s'] * 1e3:.3g} ms，"
                f"{ev['switch'] or '旁路'} 至少再晚 {more * 1e3:.3g} ms 合（压差降到 {limit * ev['loop_ohm'] * 1e3:.3g} mV 以下），"
                f"或减小预充电阻")
    fix = ("合闸前先把两侧电压拉平（让变换器把端口电容调到储能电压再合闸），或串预充电阻，压差降下来后再旁路"
           + (f"：预充电阻不小于 {ev['delta_v'] / limit:.3g} Ω（{ev['delta_v']:.3g} V ÷ {limit:.3g} A），"
              f"压差小于 {limit * ev['loop_ohm'] * 1e3:.3g} mV（{limit:.3g} A × {_ohm(ev['loop_ohm'])}）后再旁路"
              if limit and ev["loop_ohm"] > 0 else ""))
    peak = (f"冲击电流约 {ev['peak_a']:.3g} A{tau}" if math.isfinite(ev["peak_a"])
            else "回路里没有电阻（没有填电容 ESR 和开关导通电阻），冲击电流不受限")
    return (f"{when}，{a}（{ev['volts'][0]:.4g} V）和 {b}（{ev['volts'][1]:.4g} V）之间只隔着 "
            f"{_ohm(ev['loop_ohm'])}，没有电感：{peak}（{how}）。"
            f"这股电流不经过电感，电感电流的限流环管不到。{fix}")


def check(table: dict, *, limit_a: float | None = None,
          voltage_at: Callable[[str, float], float | None] | None = None,
          current_at: Callable[[list[str], float, float], list[dict]] | None = None,
          wave=None, base_dir=None) -> dict | None:
    """Hard-parallel events of a circuit table, largest surge first; None when the table has no
    simulation set-up or no two stores.

    ``limit_a``: the current the problem allows on this path (a charge-current or input-current limit);
    without it an event is flagged when its surge passes INRUSH_RATIO times the largest working
    current.  ``voltage_at(store id, t)``: the voltage measured across a store at t, or None.
    ``current_at(element ids, t0, t1)``: the peak current recorded through each of them (``current_reader``).
    ``wave``: the finished run, for closing times recorded by a control probe.  ``base_dir``: where a
    controller kept in its own file is."""
    from . import start_chain
    sim, comps, nets, els, ground = _context(table)
    found = stores(table)
    if ground is None or len(found) < 2:
        return None
    edges = _series(table)
    chain, contacts, unplaced, unread = None, {}, [], []
    if start_chain.drives_contacts(table):
        chain = start_chain.Precharge(table, base_dir)
        if chain.unread:
            unread = sorted({sw for cfg in table["closed_loop"]["outputs"].values() if cfg.get("modulation") == "gate"
                             for sw in cfg.get("switches") or []})
        if wave is not None:
            chain.record(wave)
        contacts = chain.contacts
        for e in start_chain._contact_edges(table, contacts):
            got = contacts[e["id"]]
            if "schedule" in got:
                edges.append({**e, "schedule": got["schedule"], "driven": True, "recorded": got.get("recorded", False)})
            elif all(any(s["net"] in _reach(edges, e[side], 0.0) for s in found) for side in ("a", "b")):
                unplaced.append({"switch": e["id"], "signal": got["signal"], "waits_for": got["waits_for"]})
    times = sorted({0.0, *(t for e in edges if e["schedule"] for t, on in e["schedule"] if on and t > 0)})
    working = _working_current(table)
    yardstick, threshold = allowed(table, limit_a)
    events, sides = [], {}
    marched: dict = {}

    def charged(t):
        """The net voltages of the whole passive circuit just before t (passive_charge.before), or None."""
        if not marched:
            from .passive_charge import before
            try:
                marched.update(before(table, {sw: got["schedule"] for sw, got in contacts.items() if "schedule" in got}, times))
            except (ValueError, ArithmeticError):           # LinAlgError is a ValueError
                pass
            marched.setdefault(None, None)
        return marched.get(t)

    judged: dict = {}

    def running(switch, t):
        """The outputs behind the resistor ``switch`` shorts at t that are not known to be shut until then."""
        nonlocal chain
        if (switch, t) not in judged:
            if start_chain._bypassed(table, edges, switch, t) is None:
                judged[switch, t] = []
            else:
                if chain is None:
                    chain = start_chain.Precharge(table, base_dir)
                    if wave is not None:
                        chain.record(wave)
                judged[switch, t] = [row for row in chain.rows(switch, t, threshold) if row["running"] is not False]
        return judged[switch, t]

    def pair(p, q, t, loop_ohm, switch, r_before, since, through=(), edge=None):
        driven = bool(edge and edge.get("driven"))
        if not math.isfinite(p["farad"]) and not math.isfinite(q["farad"]):
            return                                  # two sources: a steady divider current, not a surge
        vp, vq, basis, pre = p["volts"], q["volts"], "initial", None
        series_c = min(p["farad"], q["farad"]) if math.inf in (p["farad"], q["farad"]) else (
            p["farad"] * q["farad"] / (p["farad"] + q["farad"]))
        seen = t - (t * DRIVEN_EARLY + DRIVEN_EARLY_S if driven and not edge.get("recorded") else 0.0)
        unsure = bool(switch) and bool(running(switch, t))
        look, apart = getattr(voltage_at, "apart", None), None
        if unsure and look:            # a converter may move the voltages until the contact makes: the most they part
            apart = look(p["id"], q["id"], seen, 2 * t - seen + CONTACT_S)
            measured = apart["volts"] if apart else [None, None]
        else:
            measured = [voltage_at(s["id"], seen) for s in (p, q)] if voltage_at and t > 0 else [None, None]
        if None not in measured:
            (vp, vq), basis = measured, "measured"
        elif r_before is not None and t > since:
            tau_pre = (r_before + p["ohm"] + q["ohm"]) * series_c
            left = (vp - vq) * (math.exp(-(t - since) / tau_pre) if tau_pre > 0 else 0.0)
            # charge is conserved: the two meet at the capacitance-weighted voltage (a source does not move)
            wp = 1.0 if not math.isfinite(p["farad"]) else 0.0 if not math.isfinite(q["farad"]) else (
                p["farad"] / (p["farad"] + q["farad"]))
            mid = wp * vp + (1 - wp) * vq
            vp, vq = mid + left * (1 - wp), mid - left * wp
            basis = "precharged"
            pre = {"through": list(through), "ohm": r_before + p["ohm"] + q["ohm"], "tau_s": tau_pre,
                   "since_s": since, "for_s": t - since, "residual_v": abs(left),
                   **({"two_capacitors": True} if math.inf not in (p["farad"], q["farad"]) else {})}
            # an input precharge also charges what sits behind coils and diodes, and feeds a load there: more is
            # left.  (Between two capacitors it is the converter that sets the voltages, not its passive parts.)
            nets_at = charged(t) if math.inf in (p["farad"], q["farad"]) else None
            if nets_at and all(s["net"] in nets_at[0] for s in (p, q)):
                now, rate, ends = (x[p["net"]] - x[q["net"]] for x in nets_at)
                if abs(now) > abs(left) * CHARGE_MARGIN and abs(now) > CHARGE_NOISE * max(abs(p["volts"]), abs(q["volts"])):
                    vp, vq = nets_at[0][p["net"]], nets_at[0][q["net"]]
                    pre.update(residual_v=abs(now), whole_circuit=True, ends_v=abs(ends),
                               tau_s=abs((now - ends) / rate) if rate else math.inf)
        delta = abs(vp - vq)
        peak = delta / loop_ohm if loop_ohm > 0 else (math.inf if delta else 0.0)
        tau = loop_ohm * series_c
        window = 2 * (t - seen) + CONTACT_S + PEAK_TAUS * tau
        got = current_at([switch, p["id"], q["id"]], seen, seen + window) if current_at and switch else []
        for side, s in zip(sides.setdefault((t, switch), (set(), set())), (p, q)):
            side.add(s["id"])
        # a value that would hide the surge between two samples is not one; one over the limit is, however coarse
        shown = max((x for x in got if x["peak_a"] > threshold or _held(x, tau, threshold)), key=lambda x: x["peak_a"], default=None)
        if basis != "precharged" and peak <= threshold and not (shown and shown["peak_a"] > threshold) \
                and delta <= DELTA_MIN * max(abs(vp), abs(vq), 1e-12) and not unsure:
            return
        ev = {"t_s": t, "switch": switch, "between": [p["id"], q["id"]], "volts": [vp, vq], "delta_v": delta,
              "loop_ohm": loop_ohm, "peak_a": peak, "tau_s": tau, "basis": basis,
              "threshold_a": threshold}
        if driven:
            ev.update(driven=True, **({"recorded": True} if edge.get("recorded") else {}))
        if shown:
            ev.update(measured_a=shown["peak_a"], measured_on=shown["probe"], measured_window_s=window)
        if unsure:
            # Voltage probes span the terminals. Neither store's internal resistance is between those probes.
            ev["record"] = {"currents": got, "apart": apart, "farad": [s["farad"] for s in (p, q)],
                            "path_ohm": loop_ohm - p["ohm"] - q["ohm"]}
        if pre:
            ev["precharge"] = pre
        events.append(ev)

    for t in times:
        if t == 0:
            # whatever is joined from the start: every pair once, over its least-resistance path
            for i, p in enumerate(found):
                reach = _reach(edges, p["net"], 0.0)
                for q in found[i + 1:]:
                    if q["net"] in reach:
                        r, path = reach[q["net"]]
                        pair(p, q, 0.0, r + p["ohm"] + q["ohm"], None, None, 0.0)
            continue
        for s in (e for e in edges if e["schedule"] and any(at == t and on for at, on in e["schedule"])):
            side_a, side_b = _reach(edges, s["a"], t, skip=s["id"]), _reach(edges, s["b"], t, skip=s["id"])
            for p in found:
                for q in found:
                    if p is q or p["net"] not in side_a or q["net"] not in side_b:
                        continue
                    ra, rb = side_a[p["net"]][0], side_b[q["net"]][0]
                    # each store sits on the side it reaches with less resistance
                    if p["net"] in side_b and side_b[p["net"]][0] < ra or q["net"] in side_a and side_a[q["net"]][0] < rb:
                        continue
                    # joined before the switch closed (a precharge resistor it now bypasses)?  since when
                    r_before, through, since = None, [], t
                    for earlier in reversed([x for x in times if x < t]):
                        got = _reach(edges, p["net"], earlier, skip=s["id"])
                        if q["net"] not in got:
                            break
                        if since == t:
                            r_before, through = got[q["net"]]
                        since = earlier
                    pair(p, q, t, ra + s["ohm"] + rb + p["ohm"] + q["ohm"], s["id"], r_before, since, through, s)
    left = "。".join([f"{u['switch']} 由控制器的 {u['signal']} 合上，时刻要看 {'、'.join(u['waits_for'])}，合闸冲击这里算不出来："
                     f"在它两侧各放一个电压测量通道，再加一个控制量通道 {{\"kind\": \"control\", \"signal\": \"{u['signal']}\"}}，"
                     "跑完仿真后这里按实测给出" for u in unplaced]
                    + ([f"控制器没有读出来，由它合上的 {'、'.join(unread)} 没有检查"] if unread else []))
    more = {**({"limit_a": limit_a} if limit_a else {}), **({"unplaced": unplaced} if unplaced else {}),
            **({"pending": left} if left else {})}
    if not events:
        return {"events": [], "flagged": 0, "working_a": working, **more,
                "note": left or "没有发现需提示的直接并接冲击"}
    # one row per closing: the largest surge of each (t, switch)
    best = {}
    for ev in events:
        key = (ev["t_s"], ev["switch"])
        if key not in best or _worst(ev) > _worst(best[key]):
            best[key] = ev
    rows = sorted(best.values(), key=lambda e: -e["peak_a"])[:EVENTS_MAX]
    for ev in rows:
        # a converter drawing through the precharge resistor: only a measured voltage or current settles it
        rows_on = running(ev["switch"], ev["t_s"]) if ev["switch"] else []
        if rows_on:
            near, far = sides[ev["t_s"], ev["switch"]]
            entry = contacts.get(ev["switch"], {})
            pairs = [x for x in events if (x["t_s"], x["switch"]) == (ev["t_s"], ev["switch"])]
            readings = _through(ev["record"]["currents"], ev["switch"], near, far)
            interval = _pwm_interval(rows_on, comps)
            small = next((x for x in readings if x["interval_s"] <= interval and _current_clears(x, pairs, threshold)), None)
            # a closing time worked out from a voltage the converter moves is not the real one
            ev["settled"] = ev.get("measured_a", 0) > threshold or (not entry.get("charged") or entry.get("recorded", False)) and (
                ev["basis"] == "measured" and ev["peak_a"] > threshold or small is not None
                or _voltages_clear(pairs, threshold, interval))
            ev["unblocked"] = rows_on
            if small and ev.get("measured_a") is None:
                ev.update(measured_a=small["peak_a"], measured_on=small["probe"])
            if not ev["settled"]:
                ev["wanted"] = _wanted(ev, table, near, far, entry, wave is not None, pairs, interval)
        ev["flag"] = bool(ev["peak_a"] > threshold or ev.get("measured_a", 0) > threshold
                          or (rows_on and not ev["settled"]))
        ev["text"] = _text(ev, yardstick)
        ev.pop("record", None)
        if not math.isfinite(ev["peak_a"]):
            ev["peak_a"] = None                     # JSON has no infinity
    flagged = [ev for ev in rows if ev["flag"]]
    basis = (f"题目允许 {limit_a:g} A" if limit_a else f"最大工作电流 {working:.3g} A 的 {INRUSH_RATIO:g} 倍" if working
             else f"{INRUSH_RATIO * NO_YARDSTICK_A:g} A（电路里没有电流源负载，也没有给题目限值）")
    note = ("合闸冲击：" + flagged[0]["text"] if flagged else
            f"合闸冲击：{len(rows)} 处合闸的估算冲击都不超过 {basis}")
    if any(ev["basis"] == "initial" and ev["t_s"] > 0 for ev in rows):
        note += "。t > 0 的合闸按初始电压估算；合闸前有变换器在调某一侧电压时，以仿真里合闸前一刻的电压为准"
    if left:
        note += f"。{left}"
    return {"events": rows, "flagged": len(flagged), "working_a": working, **more, "note": note}


def after_run(table: dict, csv, *, limit_a: float | None = None, base_dir=None) -> dict | None:
    """``check`` again on a finished run's waveform file: closing times, voltages and currents as recorded.  None
    when the file has nothing to add."""
    from pathlib import Path

    from .spec_run import Wave
    try:
        names = wanted_probes(table)
        if not names:
            return None
        wave = Wave(Path(csv), {}, signals=names)
        return check(table, limit_a=limit_a, wave=wave, base_dir=base_dir, voltage_at=probe_reader(table, wave),
                     current_at=current_reader(table, wave))
    except Exception:                      # a record without those columns: the estimate before the run stands
        return None


def _worst(ev: dict) -> float:
    return max(ev["peak_a"], ev.get("measured_a", 0.0))


def _held(x: dict, tau: float, threshold: float) -> bool:
    """Whether a recorded current shows that a surge decaying with ``tau`` stayed within ``threshold``: samples close
    enough to meet one at all, and what they read, grown back over a sample interval, still inside."""
    return 0 < x["interval_s"] <= FINE_TAUS * tau and _grown(x, tau) <= threshold


def _grown(x: dict, tau: float) -> float:
    return x["peak_a"] * math.exp(min(x["interval_s"] / tau, 700.0))


def _slowest(pairs: list[dict]) -> dict:
    """Of the stores a closing pairs, the two whose surge lasts longest: the one a record can hold."""
    return max(pairs, key=lambda x: x["tau_s"] if math.isfinite(x["tau_s"]) else 0.0)


def _current_clears(x: dict, pairs: list[dict], threshold: float) -> bool:
    """A recorded current against every pair of a closing.  Between capacitors in parallel the smaller one's surge is
    over sooner: the longest one tells the voltage there was, and the least resistance what that drives."""
    slow = _slowest(pairs)
    least = min(p["loop_ohm"] for p in pairs)
    return least > 0 and _held({**x, "peak_a": x["peak_a"] * slow["loop_ohm"] / least}, slow["tau_s"], threshold)


def _charge_tau(pairs: list[dict]) -> float:
    """How long a converter that draws the allowed current takes to pull the capacitors behind the resistor down by the
    voltage that drives that current through the contact: least loop resistance x their capacitance together."""
    farad = {p["between"][k]: f for p in pairs for k, f in enumerate(p["record"]["farad"]) if math.isfinite(f)}
    return min(p["loop_ohm"] for p in pairs) * sum(farad.values())


def _pwm_interval(rows: list[dict], comps: dict) -> float:
    """An unblocked fixed-duty load can draw a shorter pulse than the capacitor's RC decay.

    Use the actual PWM widths, never the component's placeholder duty under feedback control.
    """
    limit = math.inf
    for row in rows:
        if row["output"] is not None or row["running"] is not True:
            continue
        for name in row["switches"]:
            cfg = comps[name]
            frequency, duty = _num(cfg, "frequency"), _num(cfg, "duty")
            if frequency > 0 and 0 < duty < 1:
                on = duty / frequency - (_num(cfg, "rise") + _num(cfg, "fall")) / 2
                limit = min(limit, min(on, (1 - duty) / frequency) / PULSE_SAMPLES)
    return limit


def _voltages_clear(pairs: list[dict], threshold: float, interval: float) -> bool:
    """Whether the voltages recorded around a closing show that no pair surges past ``threshold``: every pair was
    read, close enough together that a converter released between two samples cannot have opened a gap unseen."""
    tau = _charge_tau(pairs)
    return tau > 0 and all(
        p["record"]["apart"] is not None and p["record"]["apart"]["interval_s"] <= min(interval, FINE_TAUS * tau)
        and p["record"]["path_ohm"] > 0
        and p["delta_v"] / p["record"]["path_ohm"] + threshold * p["record"]["apart"]["interval_s"] / tau <= threshold
        for p in pairs)


def _through(readings: list[dict], switch: str, near: set, far: set) -> list[dict]:
    """The recorded currents that hold the whole surge: through the contact itself, or through the only store on
    one of its sides (with two capacitors there, each carries a part)."""
    alone = {switch, *(near if len(near) == 1 else ()), *(far if len(far) == 1 else ())}
    return [x for x in readings if x["element"] in alone]


def _wanted(ev: dict, table: dict, near: set, far: set, entry: dict, ran: bool, pairs: list[dict], interval: float) -> str:
    """What to measure so that a closing over a converter that is not known to be shut is settled."""
    from .spice import CURRENT_PROBE_KINDS
    sim, _, _, els, _ = _context(table)
    switch, tau = ev["switch"], min(_slowest(pairs)["tau_s"], _charge_tau(pairs))
    asked = min(tau * FINE_ASKED, interval * PULSE_ASKED)
    fine = f"合闸前后的记录间隔不大于 {tau * FINE_ASKED * 1e6:.2g} µs" if 0 < tau < math.inf else "合闸前后记录得足够细"
    if 0 < asked < tau * FINE_ASKED:
        fine = f"为看清固定占空比脉冲，合闸前后的记录间隔不大于 {asked * 1e9:.3g} ns"
    volts = f"给 {'、'.join(sorted(near | far))} 各放一个电压测量通道"
    if entry.get("charged") and not entry.get("recorded"):
        return (f"{switch} 的合闸时刻是按 {'、'.join(entry['charged'])} 的无源充电推算的，变换器取电后不准：加一个控制量通道 "
                f"{{\"kind\": \"control\", \"signal\": \"{entry['signal']}\"}} 记下实际时刻，再{volts}（{fine}），跑完仿真后这里按实测给出")
    alone = [x for x in (switch, *(near if len(near) == 1 else ()), *(far if len(far) == 1 else ()))
             if (els.get(x) or {}).get("kind") in CURRENT_PROBE_KINDS]
    probes = [p["name"] for p in sim.get("probes") or [] if isinstance(p, dict) and p.get("kind") == "current"
              and p.get("element") in alone and p.get("name")]
    across = _volt_probes(table)
    both = [across[x][0] for x in sorted(near | far)] if near | far <= set(across) else []
    place = (f"给 {' 或 '.join(alone)} 放一个电流测量通道，或" if alone else "") + volts
    named = "、".join(dict.fromkeys([*probes, *both]))
    if not ran:
        return f"跑完仿真后按 {named} 录到的数值给出（{fine}）" if named else f"{place}（{fine}），跑完仿真后这里按实测给出"
    if not named:
        return f"这次仿真没有录合闸电流，不能当成冲击不大：{place}（{fine}），再跑一次"
    seen = [x for x in ev["record"]["currents"] if x["probe"] in probes]
    gaps = [p["record"]["apart"] for p in pairs if p["record"]["apart"]] if both else []
    if not seen and not gaps:
        return f"{named} 没有录到合闸那一刻，不能当成冲击不大：让记录包含 {ev['t_s'] * 1e3:.5g} ms（{fine}）"
    every = max(x["interval_s"] for x in [*seen, *gaps])
    read = [f"{x['peak_a']:.3g} A" for x in seen[:1]]
    if gaps:
        read.append(f"{max(abs(g['volts'][0] - g['volts'][1]) for g in gaps) * 1e3:.3g} mV 压差")
    read = "、".join(read)
    if every > interval:
        return f"{named} 可能漏掉合闸时的开关脉冲，录到的 {read} 不能当成冲击不大。{fine}，再跑一次"
    if gaps and not seen and any(p["delta_v"] > ev["threshold_a"] * p["record"]["path_ohm"] for p in pairs):
        where = next((x for x in alone if els[x]["kind"] != "C"), alone[0] if alone else "合闸支路")
        return f"端子压差不能排除合闸电流超限，电容内阻不在两个测点之间。请测 {where} 的电流（{fine}）"
    if every <= FINE_TAUS * tau:
        near_it = f"{named} 录到 {read}，加上两点之间可能漏掉的部分，不能确定在 {ev['threshold_a']:.3g} A 以内"
        return f"{near_it}：{fine}" if every > asked * 1.05 else f"{near_it}。记录间隔已经合要求，是读数离门槛太近，再记细也未必分得清"
    return (f"{named} 在合闸前后每 {every * 1e6:.3g} µs 才记一点，冲击的时间常数只有 {tau * 1e6:.2g} µs，"
            f"峰值或放行会漏在两点之间，录到的 {read} 不能当成冲击不大：{fine}")


def _volt_probes(table: dict) -> dict[str, tuple[str, float]]:
    """{store: (voltage probe across it, sign)}, either way round."""
    sim, _, nets, _, ground = _context(table)
    out = {}
    for s in stores(table):
        for probe in sim.get("probes") or []:
            if not isinstance(probe, dict) or probe.get("kind") != "voltage":
                continue
            pos, neg = nets.get(probe.get("positive", "")), nets.get(probe.get("negative", ""))
            if (pos, neg) == (s["net"], ground):
                out[s["id"]] = (probe["name"], 1.0)
            elif (neg, pos) == (s["net"], ground):
                out[s["id"]] = (probe["name"], -1.0)
    return out


def probe_reader(table: dict, wave) -> Callable[[str, float], float | None]:
    """voltage_at for ``check`` from a finished run: ``wave`` has ``t`` and ``column(probe name)``.
    A store is read by a voltage probe placed across it (either way round).  ``voltage_at.apart(p, q, start, stop)``:
    the two voltages where they lay furthest apart from the last sample before ``start`` to the first after ``stop``,
    and the widest interval between those samples; None where either is not read or the record does not span it."""
    from bisect import bisect_left
    by_store = _volt_probes(table)
    cache = {}

    def column(store: str):
        if store not in by_store:
            return None
        name, sign = by_store[store]
        try:
            return cache.setdefault(name, wave.column(name)), sign
        except Exception:
            return None

    def voltage_at(store: str, t: float):
        got = column(store)
        if got is None:
            return None
        y, sign = got
        i = bisect_left(wave.t, t) - 1               # the last record strictly before the closing instant
        return sign * y[i] if 0 <= i < len(y) else None

    def apart(p: str, q: str, start: float, stop: float):
        a, b = column(p), column(q)
        lo, hi = bisect_left(wave.t, start) - 1, bisect_left(wave.t, stop)
        if None in (a, b) or lo < 0 or hi >= min(len(wave.t), len(a[0]), len(b[0])):
            return None
        volts = max(((float(a[1] * a[0][i]), float(b[1] * b[0][i])) for i in range(lo, hi + 1)), key=lambda v: abs(v[0] - v[1]))
        times = [float(x) for x in wave.t[lo:hi + 1]]
        return {"volts": list(volts), "interval_s": max(y - x for x, y in zip(times, times[1:]))}
    voltage_at.apart = apart
    return voltage_at


def current_reader(table: dict, wave) -> Callable[[list[str], float, float], list[dict]]:
    """current_at for ``check``: for every current probe on one of the elements, the largest |i| recorded from
    the last sample before ``start`` to the first after ``stop`` and the widest interval between those samples:
    [{"element", "probe", "peak_a", "interval_s"}].  Empty where the record does not span it."""
    from bisect import bisect_left
    probes = {p.get("element"): p.get("name") for p in reversed((table.get("simulation") or {}).get("probes") or [])
              if isinstance(p, dict) and p.get("kind") == "current" and p.get("name")}

    def current_at(ids: list[str], start: float, stop: float):
        out = []
        if not len(wave.t) or wave.t[0] > start or wave.t[-1] < stop:
            return out
        lo, hi = max(bisect_left(wave.t, start) - 1, 0), bisect_left(wave.t, stop) + 1
        times = [float(x) for x in wave.t[lo:hi]]
        for eid in ids:
            if eid not in probes:
                continue
            try:
                y = [abs(float(x)) for x in wave.column(probes[eid])[lo:hi]]
            except Exception:
                continue
            out.append({"element": eid, "probe": probes[eid], "peak_a": max(y),
                        "interval_s": max(b - a for a, b in zip(times, times[1:]))})
        return out
    return current_at


def wanted_probes(table: dict) -> list[str]:
    """The channels of a finished run ``check`` reads: the voltages, the currents of the stores and
    contacts, and the controller signals: they close contacts and release converters."""
    from . import start_chain
    probes = [p for p in (table.get("simulation") or {}).get("probes") or [] if isinstance(p, dict) and p.get("name")]
    outputs = ((table.get("closed_loop") or {}) if start_chain.drives_contacts(table) else {}).get("outputs") or {}
    gates = {sig: cfg for sig, cfg in outputs.items() if isinstance(cfg, dict) and cfg.get("modulation") == "gate"}
    contacts = {e["id"] for e in _series(table) if e["schedule"] and any(on and t > 0 for t, on in e["schedule"])} | {
        sw for cfg in gates.values() for sw in cfg.get("switches", [])}
    ids = contacts | {s["id"] for s in stores(table)} if contacts else set()
    return [p["name"] for p in probes if p.get("kind") == "voltage" or p.get("kind") == "current" and p.get("element") in ids
            or p.get("kind") == "control" and contacts]
