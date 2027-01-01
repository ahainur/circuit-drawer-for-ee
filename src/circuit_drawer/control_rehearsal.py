"""Control action rehearsal for the design review: how the bound controller reacts to the problem's actions.

12-09 run (supercapacitor problem, generic controller built by hand): design_review answered nine
items over sixteen cases with no flag.  The model then read its own controller's formulas and found two
defects the checklist names ("断电与重接") but never exercised:

1. the input-loss criterion 0.3 i_L - i_in trips on a 5 -> 2 A load drop with a small bus overshoot, and the
   controller, having set the input's share to zero, keeps the input from supplying: the criterion stays
   true and the bank carries the load with the input still there;
2. on input loss the input-limit integrator's set value and its measurement both fall to zero, so it freezes
   at the negative value it had and keeps that offset in the bus loop's current reference.

The checklist read the circuit's structure and the controller's limits; nothing ran the controller through
an action.  This module does, before any batch run, whatever the controller is (a fixed kind or generic,
catalogued blocks or a hand-built criterion):

a. the actions are the spec's own events (load steps, input off and on, input-voltage steps) as each case
   walks through them, one run per distinct action (two are one only when their runs would be given the
   same thing, a late action's storage level included: actions()); a spec without load events gets a step
   down and up across its output-current range, without input events one across its DC input range;
b. each run is short and uses the averaged model (a switching controller's PWM legs are averaged as the
   two-stage runs average them): the controller settles, the action comes, the run goes on for OBSERVE
   seconds.  An action late in a long case is moved to just after the case's start-up: the circuit starts
   with the storage where a sped-up run of the case (storage_speedup) put it just before the action, runs
   its own start-up as written (precharge, enables), settles for PRE_QUIET seconds and then takes the
   action; the bench's own steps between the start-up and the action come at the start of that quiet
   stretch, those after the action keep their distance to it;
c. the start of every distinct case runs from t = 0 as the case writes it, the bench's timetable included,
   up to the case's first event; watched longer (a sequence that stops short), the case's events come along.

A result is stored by what its runs read (cache_key) and reused only when it is complete: a run that failed
or a time budget that ran out leaves it for diagnosis, and the next review runs again.

It records every logic output (compare, hysteresis, timer, latch, gates), every latching
protection and every integrator (a PI, a transfer function with a pole at zero) with the two signals its
error is made of, and flags:

1. ``protection``: a protection latch that trips during a start or a normal action (a load step inside the
   problem's range, an input-voltage step, input off or on while a storage element is there to carry the
   load).  A step the rehearsal made up above the rated load only gives a fact: the problem may test its
   over-current protection there (the round-5 parallel buck trips at 10.35 A by design);
2. ``input_dropped``: with a storage element, the input is there but supplies less than a quarter of the load
   at the end of a start or of a normal action: the controller has taken the input for lost and holds it so.
   The logic outputs that changed with it are named;
3. ``not_restored``: after the input comes back it still supplies less than a quarter of the load at the end
   of the run;
4. ``frozen``: after an action an integrator's set value and measurement have both fallen to nothing while
   it holds a value that is still added to another loop's live signal: it keeps part of that loop's
   authority (the 12-09 input-limit integrator);
5. ``stalled``: a logic output that changes in the other cases' start-ups never changes in one case's, run as
   long as the slowest of them needed (a bypass threshold above what the bus reaches at the lowest input).

An action whose run is not at rest just before it (a protection already tripped, or the input already not
supplying) is not judged: the fact says so.  Each action's logic transitions and the integrators that reach
their clamps are listed as facts.  Nothing here judges an indicator: these are short rehearsals, not evidence.

Every rehearsal deck starts with a ladder of solver breakpoints (LADDER): the controller's 1 us filters and
latches start at 0 while a storage may start at its full voltage, and a first 20 us step of the
second-order solver overshoots such a jump by about 2 % (12-05 project: the bank's over-voltage sense read
15.17 V from a 14.89 V bank against a 14.98 V trip).
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import shutil
import threading
import time
from pathlib import Path

from . import spice
from .layout import Layout

VERSION = 3
SETTLE_MIN, SETTLE_MAX = 0.04, 0.4     # s: the controller's settling before an action (timers and ramps add)
OBSERVE = 0.05                         # s: watched after an action
OFF_SPAN = 0.05                        # s: the input stays off this long before it comes back (or its own, if shorter)
DIRECT_MAX = 1.0                       # s: an action this early runs in the case's own time, from t = 0
STARTUP_MAX = 1.0                      # s: the longest start-up rehearsed
PRE_SPAN = 0.4                         # s: a sped-up run reaches the action within this much simulated time
K_MAX = 100.0                          # fastest sped-up run; a later action takes a longer one (12-05 project:
                                       # k = 88 and 112 ran, k = 337 to the 135 s peak-shave stopped in its first pulse)
PRE_QUIET = 0.03                       # s: a moved action comes this long after the start-up
LADDER = (1e-8, 3e-8, 1e-7, 3e-7, 1e-6, 3e-6, 1e-5, 3e-5)   # s: breakpoints that keep the first solver steps short
SLOW_CONTACT = 100e-6                  # s: the input switch's edge when a run stopped on its 1 us edge is repeated
MAX_STEP = 20e-6                       # s: largest integration step of a rehearsal (and its record interval)
RUN_TIMEOUT = 240                      # s: one rehearsal run
MAX_PASSES = 3                         # runs of one deck to record every watched signal (channels per run are limited)
PARALLEL = max(1, min(4, os.cpu_count() or 1))   # ngspice runs side by side
BUDGET_S = 900                         # s: all runs of one review
MAX_RUNS = 12                          # action runs (starts and sped-up runs not counted)
SUPPLY_SHARE = 0.25                    # an input giving less than this share of the load's current is not supplying
PERIODIC = 4                           # a logic output changing more often than this in one window keeps toggling
STALL_WAIT, STALL_MIN = 5.0, 0.2       # a start-up step is waited for 5x as long as the slowest other case took, >= 0.2 s
SETTLED = 0.01                         # an input whose mean moves less than this share of its size has stopped
SAME_LEVEL = SETTLED                   # one action from storage levels this close (share of the level) is rehearsed
                                       # once (12-05 peak shave: ten 5 -> 2 A steps from 14.68 to 14.75 V)
LOGIC_FNS = ("latch", "hysteresis", "timer", "compare", "and", "or")    # most telling first ("not" repeats its input)
ITEM_OF = {"startup": "startup", "load": "voltage_limits", "input_off": "power_loss", "input_on": "power_loss",
           "input_voltage": "corners"}
ADVICE = {
    "protection": "保护不该在题目要求的正常动作里跳：核对保护的门限和滤波是否按最坏的正常动作（启动、最大阶跃、断电接管）留了余量",
    "input_dropped": "输入还在却不供电：判为断电后控制器把输入给定置零，输入电流就一直是 0，只看电流差的判据永远复不了位；"
                     "按输入端电压判断电（低于最低正常输入置位、回到正常输入复位），要更快就和电流差判据取“与”",
    "not_restored": "复电后判据要能回到有输入：按输入端电压判断有无输入（回到正常输入就复位），不要只看被自己置零的输入电流",
    "frozen": "断电（或模式切换）后这个积分器的给定和反馈都没了，积分值却还加在另一条环上：给定取断电切换之前的常数，"
              "或失去作用时把它清零，或改成不需要积分的前馈",
    "stalled": "启动顺序在某个工况停住：核对每一级门槛在题目整个输入、负载范围内都到得了（例如旁路、使能的电压门槛要低于最低输入下"
               "母线能充到的电压），到不了的要改门槛或加超时",
}
TEXT = {"load": "负载", "input_off": "断电", "input_on": "复电", "input_voltage": "输入电压", "startup": "启动"}


class RehearsalSkipped(Exception):
    pass


def _g(x: float) -> str:
    return f"{x:.6g}"


def _ms(x: float) -> str:
    return f"{x:.4g} s" if abs(x) >= 1 else f"{x * 1e3:.3g} ms"


# ---------------------------------------------------------------- what to watch
def watch(loop) -> dict:
    """The controller signals a rehearsal records: logic outputs, protection latches, integrators."""
    made = {}
    for st in loop.plan.steps:
        for sig in (st.data["outs"] if st.kind == "fn" else [st.id]):
            made[sig] = st
    readers: dict[str, list] = {}
    for st in loop.plan.steps:
        for src in st.srcs:
            readers.setdefault(src, []).append(st)
    logic = [{"signal": sig, "fn": st.data["fn"], "block": st.id, "srcs": list(st.srcs)}
             for st in loop.plan.steps if st.kind == "fn" and st.data["fn"] in LOGIC_FNS
             for sig in st.data["outs"]]
    # a controller input is a circuit probe or a fixed value: read the probe's own channel, or the value
    inputs = {}
    for bid in loop.plan.inputs:
        cfg = loop.inputs.get(bid) or {}
        if isinstance(cfg.get("probe"), str):
            inputs[bid] = {"probe": cfg["probe"]}
        elif isinstance(cfg.get("value"), (int, float)) and not cfg.get("values") and not cfg.get("ramp"):
            inputs[bid] = {"value": float(cfg["value"])}
    protections = [{"signal": f"{p['signal']}.state", "name": p.get("name") or p["signal"]} for p in loop.latches()]
    integrators = []
    for st in loop.plan.steps:
        if not _integrates(st):
            continue
        err = st.srcs[0] if st.srcs else None
        terms = []
        es = made.get(err)
        if es is not None and es.kind == "sum" and len(es.srcs) >= 2:
            terms = [{"signal": s, "sign": sign} for s, sign in zip(es.srcs, es.signs)]
        integrators.append({"id": st.id, "error": err, "terms": terms, "lo": st.lo, "hi": st.hi,
                            "joins": _joins(st.id, readers)})
    return {"logic": logic, "protections": protections, "integrators": integrators, "inputs": inputs}


def _integrates(st) -> bool:
    if st.kind == "pi":
        return True
    if st.kind == "sos":
        z = st.data.get("z")
        return bool(z is not None and any(abs(p - 1) < 1e-6 for p in getattr(z, "poles", [])))
    return False


def _joins(start: str, readers: dict) -> list[dict]:
    """Where an integrator's value is added to other signals: the first sum down its path (through limits,
    gains and copies), with that sum's other inputs."""
    out, seen, todo = [], set(), [start]
    while todo:
        sig = todo.pop()
        if sig in seen:
            continue
        seen.add(sig)
        for st in readers.get(sig, []):
            if st.kind in ("limit", "gain", "copy"):
                todo.append(st.id)
            elif st.kind == "sum":
                others = [{"signal": s, "sign": g} for s, g in zip(st.srcs, st.signs) if s != sig]
                if others:
                    out.append({"sum": st.id, "via": sig, "others": others})
    return out


def _recorded(w: dict) -> list[str]:
    """Signals to record, most telling first (a run has spice.MAX_PROBES channels; more go in another pass)."""
    rank = {fn: k for k, fn in enumerate(LOGIC_FNS)}
    logic = sorted(w["logic"], key=lambda x: rank[x["fn"]])
    out = [p["signal"] for p in w["protections"]] + [x["signal"] for x in logic if x["fn"] in ("latch", "hysteresis", "timer")]
    out += [i["id"] for i in w["integrators"]]
    out += [t["signal"] for i in w["integrators"] for t in i["terms"]]
    out += [o["signal"] for i in w["integrators"] for j in i["joins"] for o in j["others"]]
    out += [x["signal"] for x in logic]
    return [sig for sig in dict.fromkeys(out) if sig not in w.get("inputs", {})]


# ---------------------------------------------------------------- what to play
def _events(values: dict) -> list[dict]:
    return sorted((dict(ev) for ev in values.get("events") or [] if isinstance(ev, dict)), key=lambda e: e["at"])


def _level(values: dict, key: str, default=None):
    v = values.get(key, default)
    return v if isinstance(v, (int, float)) else default


def actions(spec: dict, cases) -> list[dict]:
    """One entry per distinct action: the case it comes from, when, what before and after.

    Two actions are one when their rehearsal runs would be given the same thing (review of 4964db11: an
    outage of 5 ms and one of 40 ms were one action because the key only said whether the input came back).
    The key is the run itself as _plan writes it: the levels, the off stretch as rehearsed, the case's own
    steps inside the watched stretch, the case's settings (fixtures, frequencies, load ramp) and, for an
    action taken in the case's own time, everything before it.  A moved action (later than DIRECT_MAX) starts
    with the storage where the case's history put it, and that history is the case's settings, its events
    before the action and the action's own time (review of b855da49: two outages at 5 s and 35 s of one
    charging case were one action, and the case listed first decided which was rehearsed): one whose history
    is the same as an earlier one's is the same action; one whose history differs keeps ``same`` (its run
    without the storage level) and is compared by that level once the sped-up runs have placed it
    (_distinct)."""
    out, seen = [], set()
    any_load = any(ev.get("kind") == "load" for c in cases for ev in _events(c.values))
    any_input = any(ev.get("kind") in ("input_off", "input_on", "input_voltage") for c in cases for ev in _events(c.values))
    for case in cases:
        v = case.values
        load, vin, on = _level(v, "output_current"), _level(v, "input_voltage"), True
        evs = _events(v)
        for k, ev in enumerate(evs):
            kind = ev.get("kind")
            if kind == "load":
                item = {"kind": "load", "before": load, "after": ev.get("output_current")}
            elif kind == "input_off":
                if not on:
                    continue
                back = next((e for e in evs[k + 1:] if e.get("kind") == "input_on"), None)
                item = {"kind": "input_off", "load": load, "off_s": (back["at"] - ev["at"]) if back else None}
            elif kind == "input_on":
                on = True
                continue        # rehearsed with the input_off before it
            elif kind == "input_voltage":
                item = {"kind": "input_voltage", "before": vin, "after": ev.get("input_voltage")}
            else:
                continue
            # what the case does next within the rehearsed stretch goes with the action (review of 02855be5:
            # a load step from 1 to 5 A while the input was off, and the reconnect rehearsed at 1 A)
            horizon = (item.get("off_s") or 0.0) + OBSERVE
            follow = [{**e, "rel": float(e["at"]) - float(ev["at"])} for e in evs[k + 1:]
                      if float(e["at"]) - float(ev["at"]) <= horizon + 1e-12
                      and not (kind == "input_off" and e.get("kind") == "input_on" and e is back)]
            end_load = item.get("after") if kind == "load" else load
            for e in follow:
                if e.get("kind") == "load":
                    end_load = e.get("output_current")
            act = {**item, "case": case.id, "at": float(ev["at"]), "index": k, "load": load, "vin": vin,
                   "input_on": on, "follow": follow, "load_end": end_load}
            if item.get("before", 0) is not None:
                values, _, _, direct = _plan(act, case, 0.0)
                if direct:
                    key = ("direct", _canon(values))
                else:
                    act["same"] = _canon({x: y for x, y in values.items() if x != "storage_voltage"})
                    key = ("moved", act["same"], _canon(_history(v, evs[:k], act["at"])))
                if key not in seen:
                    seen.add(key)
                    act["key"] = _canon(key)
                    out.append(act)
            if kind == "load":
                load = ev.get("output_current")
            elif kind == "input_off":
                on = False
            elif kind == "input_voltage":
                vin = ev.get("input_voltage")
    # the made-up range steps start from one case: the one at the nominal input, then by its settings (not the
    # one the problem happens to list first)
    nominal = ((spec.get("input") or {}).get("voltage") or {}).get("nominal")
    first = min(cases, key=lambda c: (_level(c.values, "input_voltage") != nominal, _canon(_settings(c.values))),
                default=None)
    if first is not None and not any_load:
        rng = ((spec.get("output") or {}).get("current") or {})
        lo, hi, nom = rng.get("min"), rng.get("max"), rng.get("nominal")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and hi > lo >= 0:
            # to the rated load and back; the step to the top of the range last (a protection may be meant to
            # act up there: an over-current test of the problem)
            pairs = ([(nom, lo), (lo, nom), (lo, hi)] if isinstance(nom, (int, float)) and lo < nom < hi
                     else [(hi, lo), (lo, hi)])
            for i, (a, b) in enumerate(pairs):
                out.append({"kind": "load", "before": a, "after": b, "case": first.id, "range": True,
                            "load": a, "vin": _level(first.values, "input_voltage"), "key": _canon(("range", i, a, b))})
    if first is not None and not any_input and (spec.get("input") or {}).get("kind", "dc") == "dc":
        rng = ((spec.get("input") or {}).get("voltage") or {})
        lo, hi = rng.get("min"), rng.get("max")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and hi > lo > 0:
            for i, (a, b) in enumerate(((lo, hi), (hi, lo))):
                out.append({"kind": "input_voltage", "before": a, "after": b, "case": first.id, "range": True,
                            "load": _level(first.values, "output_current"), "vin": a, "key": _canon(("range", i, a, b))})
    # the input going and coming back first, then the largest load steps; the rest by what they are, so that
    # the order the problem lists its cases in does not decide which actions fit in MAX_RUNS.  Every part of
    # the sort is what the key says: the off stretch as rehearsed, not as written (review of b855da49: of two
    # outages past OFF_SPAN, one action, the one listed first set where it sorted)
    order = {"input_off": 0, "load": 1, "input_voltage": 2}
    out.sort(key=lambda a: (order[a["kind"]], -abs((a.get("after") or 0) - (a.get("before") or 0)),
                            min(OFF_SPAN, a["off_s"]) if a.get("off_s") is not None else math.inf,
                            a.get("at") or 0.0,
                            a["key"]))      # the key last: every two distinct actions are in one order
    return out


def _canon(x) -> str:
    return json.dumps(x, sort_keys=True, ensure_ascii=False, default=str)


# a case's fields that are about its own clock or its reading, not about what the circuit does in a rehearsal:
# every rehearsal run is in real time (the sped-up run sets its own storage_speedup), the events come per run.
# Leaving storage_speedup in shrank a start-up and its events k times (review of 06603ab6: a 20 ms outage in a
# case with storage_speedup 100 fell 0.2 ms into the start-up)
NOT_RUN = ("events", "duration", "settle", "storage_speedup", "steady_since_s", "cycle")


def _settings(values: dict) -> dict:
    """A case's values as every rehearsal run starts from them."""
    return {x: y for x, y in values.items() if x not in NOT_RUN}


def _history(v: dict, before: list[dict], at: float | None = None) -> dict:
    """What a case did before an action: its settings, its earlier events and how long it has run by then
    (where its storage stands)."""
    return {"case": _settings(v), "events": before, **({"at": at} if at is not None else {})}


def label(a: dict) -> str:
    if a["kind"] == "load":
        head = f"负载 {a['before']:g}→{a['after']:g} A"
    elif a["kind"] == "input_voltage":
        head = f"输入 {a['before']:g}→{a['after']:g} V"
    else:
        tail = f"，{a['load']:g} A" if isinstance(a.get("load"), (int, float)) else ""
        off = a.get("off_s")
        back = ("" if off is None else f" {_ms(off)} 后复电" if off <= OFF_SPAN + 1e-12
                else f" {_ms(OFF_SPAN)} 以上后复电（按 {_ms(OFF_SPAN)} 演练）")
        head = "断电" + back + tail
    then = [_follow_text(e, a) for e in a.get("follow") or []]
    return head + (f"（接着{'、'.join(then)}）" if then else "")


def _follow_text(e: dict, a: dict) -> str:
    off = a.get("off_s") if a["kind"] == "input_off" else None
    when = (f"断电中 {_ms(e['rel'])}" if off is not None and e["rel"] <= off else f"{_ms(e['rel'])} 时")
    if e.get("kind") == "load":
        return f"{when}负载→{e.get('output_current'):g} A"
    if e.get("kind") == "input_voltage":
        return f"{when}输入→{e.get('input_voltage'):g} V"
    return f"{when}{TEXT.get(e.get('kind'), e.get('kind'))}"


# ---------------------------------------------------------------- the runs
def settle_time(table: dict) -> float:
    """How long the controller needs before an action: timers, ramps and soft starts, plus a margin."""
    loop = table.get("closed_loop") or {}
    control = loop.get("control") if isinstance(loop.get("control"), dict) else {}
    span, after = 0.0, 0.0
    for fn in (control.get("functions") or {}).values():
        params = (fn or {}).get("params") or {}
        if fn.get("fn") == "timer":
            span += float(params.get("on_delay", 0) or 0)
        elif fn.get("fn") == "ratelimit":
            rise = float(params.get("rise", 0) or 0)
            span = max(span, 30.0 / rise if rise > 0 else 0.0)  # a ramp up to tens of units
    for cfg in (loop.get("inputs") or {}).values():
        if isinstance(cfg, dict) and isinstance(cfg.get("ramp"), (int, float)):
            if cfg.get("ramp_from") == "enable":
                after = max(after, float(cfg["ramp"]))      # sets off when the timers have run out
            else:
                span = max(span, float(cfg["ramp"]))
    return min(SETTLE_MAX, max(SETTLE_MIN, SETTLE_MIN + 1.5 * (span + after)))


def _remapped(t: float, remap: tuple[float, float]) -> float:
    """A sped-up run's clock: the start-up (to t_s) in real time, everything after it shortened k times."""
    t_s, k = remap
    return t if t <= t_s else t_s + (t - t_s) / k


def _timed_fixtures(lay: Layout, bench: dict, when) -> None:
    """The bench's own timetables (switch states, stepped sources) with every instant t moved to when(t)."""
    comps = lay.extra["simulation"]["components"]
    kinds = {e.id: e.kind for e in lay.elements}
    for eid in bench.get("fixtures") or []:
        cfg = comps.get(eid)
        if not isinstance(cfg, dict) or eid == bench.get("input_switch"):
            continue
        if kinds.get(eid) in spice.PWM_SWITCHES:
            try:
                pts = spice.switch_state(cfg, eid)
            except spice.SpiceError:
                continue
            if pts and len(pts) > 1:
                cfg["state"] = [[_g(when(t)), "on" if lv > 0.5 else "off"] for t, lv in pts]
        elif isinstance(cfg.get("wave"), dict):
            wave = cfg["wave"]
            try:
                if wave.get("kind") == "step" and "delay" in wave:
                    wave["delay"] = _g(when(spice.number(wave["delay"], eid)))
                elif wave.get("kind") == "steps":
                    pts = spice.pairs(wave["steps"], eid, third=True)
                    wave["steps"] = [[_g(when(spice.number(p[0], eid))), *p[1:]] for p in pts]
            except (spice.SpiceError, KeyError, TypeError, ValueError):
                pass


def _moved(t_s: float, t_act: float, t0: float):
    """The clock of a moved action: the start-up as written, the bench's steps between it and the action at the
    start of the quiet stretch, later ones as far from the moved action as from the real one."""
    def when(t: float) -> float:
        if t <= t_s:
            return t
        if t <= t_act:
            return t_s + 0.1 * (t0 - t_s)
        return t0 + (t - t_act)
    return when


def _with_ladder(text: str) -> str:
    """The deck with a breakpoint ladder (LADDER) on an otherwise unused node, ahead of its .tran line."""
    corners = " ".join(f"{t:g} 0" for t in (0.0, *LADDER))
    lines = text.splitlines()
    at = next((i for i, line in enumerate(lines) if line.lower().startswith(".tran ")), None)
    if at is None:
        return text
    lines[at:at] = [f"Vrh_ladder rh_ladder 0 PWL({corners})", "Rrh_ladder rh_ladder 0 1e9"]
    return "\n".join(lines) + "\n"


def _level_storage(lay: Layout, bench: dict, at: float) -> None:
    """A storage started at its voltage from part-way through a case: the capacitors tied to it at ``at``
    through resistors, closed switches and inductors (its port capacitor, an ESR branch) start at the same
    voltage, as they are by then; left at their own start value, the storage would dump into them at t = 0."""
    from . import inrush
    table = lay.to_dict()
    sid = bench.get("storage")
    stores = {s["id"]: s for s in inrush.stores(table)}
    if sid not in stores:
        return
    nets = table.get("netlist") or {}
    edges = inrush._series(table)
    comps = lay.extra["simulation"]["components"]
    for e in lay.elements:
        a, b = nets.get(f"{e.id}.a"), nets.get(f"{e.id}.b")
        if e.kind == "L" and a and b and a != b:
            edges.append({"id": e.id, "a": a, "b": b, "ohm": 0.0, "schedule": None})
    reached = inrush._reach(edges, stores[sid]["net"], at)
    volts = stores[sid]["volts"]
    for other in stores.values():
        if other["id"] == sid or other["farad"] == math.inf or other["net"] not in reached:
            continue
        ground = inrush._context(table)[4]
        sign = 1.0 if nets.get(f"{other['id']}.b") == ground else -1.0
        comps[other["id"]]["initial"] = _g(sign * volts)


def spice_edge() -> float:
    from . import spec_run
    return spec_run.EDGE


class _Runner:
    def __init__(self, layout: Layout, bench: dict, spec: dict, w: dict, *, profile, base_dir, out: Path,
                 engine: str, budget_s: float):
        self.layout, self.bench, self.spec, self.w = layout, bench, spec, w
        self.profile, self.base_dir, self.out, self.engine = profile, base_dir, out, engine
        self.deadline = time.monotonic() + budget_s
        self.passes = 1
        self.notes: list[str] = []
        self.missed: list[str] = []     # what was left undone (time budget, a run that failed): not reusable

    def left(self) -> float:
        return self.deadline - time.monotonic()

    def run(self, name: str, values: dict, **how):
        """run_once; a run that stops with "timestep too small" while the input switch moves (12-05 project:
        re-plugging the input with the storage converter running, on the 1 us contact edge) is repeated once
        with that edge SLOW_CONTACT long, and says so.  Without an input switch the same goes for the bench's
        own contact on the input source (spec_run.apply_case)."""
        self._in_budget()
        try:
            return self.run_once(name, values, **how)
        except spice.SpiceError as exc:
            if not spice.STOPPED.search(str(exc)) or how.get("contact"):
                raise
            if not any(ev.get("kind") in ("input_off", "input_on") for ev in _events(values)):
                raise
            self._in_budget()         # the repeat is a run too (review of b855da49)
            out = self.run_once(name, values, **how, contact=SLOW_CONTACT)
            at = float(spice.STOPPED.search(str(exc))[1])
            what = "输入开关" if self.bench.get("input_switch") else "输入源断电接点"
            return (*out[:3], f"求解在演练的 {at:.6g} s 停住，{what}的通断沿由 {spice_edge() * 1e6:g} µs 放慢到 "
                              f"{SLOW_CONTACT * 1e6:g} µs 重跑")

    def _in_budget(self) -> None:
        """No run starts once the budget is spent (review of 06603ab6: sped-up runs still started after the
        start-ups had used it up, each with its 10 s floor)."""
        if self.left() <= 0:
            self.short("演练超出时间预算，后面的仿真没跑")
            raise spice.SpiceError("演练超出时间预算，没跑")

    def run_once(self, name: str, values: dict, *, when=None, record=True, level_storage=False, contact=None,
                 extra=()):
        """One rehearsal run: the case set up by spec_run.apply_case, the bench's timetables moved by ``when``,
        averaged, the watched signals recorded (in as many passes of the same deck as the channels need, run
        side by side).  Returns (trace, ctx, seconds)."""
        from concurrent.futures import ThreadPoolExecutor
        from . import spec_run
        from .pipeline import LayoutRejected
        try:
            # the run's own limits are checked when its deck is built, at the rehearsal's step: the table's
            # switching step would refuse a one-second averaged run (review of 06603ab6: the supercap_ups example's
            # 0.96 s sped-up run at 125 ns, which threw the whole rehearsal away)
            lay, ctx = spec_run.apply_case(self.layout, self.bench, values, self.spec, check_rows=False)
        except (spec_run.SpecRunError, LayoutRejected) as exc:
            raise spice.SpiceError(f"工况设不上：{exc}") from None
        if when is not None:
            _timed_fixtures(lay, self.bench, when)
        if level_storage:
            _level_storage(lay, self.bench, 0.0)
        if contact is not None:
            comps = lay.extra["simulation"]["components"]
            if self.bench.get("input_switch"):
                cfg = comps.get(self.bench["input_switch"])
                if isinstance(cfg, dict):
                    cfg["rise"] = cfg["fall"] = _g(contact)
            elif isinstance((comps.get(self.bench["input"]) or {}).get("contact"), dict):
                comps[self.bench["input"]]["contact"]["edge"] = _g(contact)
        if ctx["model"] == "switching":
            from . import two_stage
            try:
                table, _, _ = two_stage.averaged_table(lay)
                lay = Layout.from_dict(table)
            except two_stage.TwoStageError as exc:
                raise RehearsalSkipped(f"控制器只有开关模型（{exc}），演练不跑开关模型") from None
        sim = lay.extra["simulation"]
        tr = sim["transient"]
        step = min(spice.number(tr.get("max_step", tr.get("step")), "max_step"), MAX_STEP)
        tr["max_step"] = _g(step)
        tr["step"] = _g(max(step, ctx["stop"] / 50000))
        tr.pop("timeout_s", None)
        kept, groups = self._probes(sim, extra)
        if record:
            self.passes = len(groups)
        else:
            groups = [{}]
        began = time.monotonic()
        jobs = []
        for k, group in enumerate(groups):
            one = copy.deepcopy(lay.to_dict())
            one["simulation"]["probes"] = kept + [{"name": n, "kind": "control", "signal": sig} for sig, n in group.items()]
            stage = self.out / (name if k == 0 else f"{name}-{k + 1}")
            shutil.rmtree(stage, ignore_errors=True)
            stage.mkdir(parents=True)
            (stage / "circuit.json").write_text(json.dumps(one, ensure_ascii=False, indent=1), encoding="utf-8")
            try:
                deck = spec_run._deck(Layout.from_dict(one), self.profile, self.base_dir)
            except LayoutRejected as exc:
                raise spice.SpiceError(f"网表没生成：{exc}") from None
            deck.text = _with_ladder(deck.text)
            jobs.append((deck, stage))
        timeout = max(10.0, min(RUN_TIMEOUT, self.left()))
        with ThreadPoolExecutor(max_workers=min(PARALLEL, len(jobs))) as pool:
            # loosen=False: further tries would run past the rehearsal's own time limit
            done = list(pool.map(lambda job: spice._simulate(job[0], self.engine, job[1], timeout, loosen=False,
                                                             auto_timeout=True), jobs))
        del done
        trace = None
        for (deck, stage), group in zip(jobs, groups):
            wave = spec_run.Wave(stage / "waveforms.csv", self.bench)
            trace = _Trace(wave, group, self.w["inputs"]) if trace is None else trace.merge(wave, group)
        return trace, ctx, time.monotonic() - began, ""

    def _probes(self, sim: dict, extra=()) -> tuple[list, list[dict]]:
        """The circuit's probes the controller and the bench read, and the watched controller signals in
        groups that fit the channels left."""
        loop = self.layout.extra.get("closed_loop") or {}
        needed = {str(v).lstrip("-") for v in (self.bench.get("probes") or {}).values() if isinstance(v, str)}
        for cfg in (loop.get("inputs") or {}).values():
            if isinstance(cfg, dict) and isinstance(cfg.get("probe"), str):
                needed.add(cfg["probe"])
        prot = loop.get("protection")
        for p in (prot if isinstance(prot, list) else [prot] if isinstance(prot, dict) else []):
            sense = p.get("sense")
            needed.update(s for s in (sense if isinstance(sense, list) else [sense]) if isinstance(s, str))
        for out in (loop.get("outputs") or {}).values():
            sense = (out or {}).get("sense")
            needed.update(s for s in (sense if isinstance(sense, list) else [sense]) if isinstance(s, str))
        kept = [p for p in sim.get("probes", []) if isinstance(p, dict) and p.get("name") in needed
                and p.get("kind") != "control"]
        room = spice.MAX_PROBES - len(kept)
        if room <= 0:
            raise RehearsalSkipped(f"电路自己的测量通道已占满 {spice.MAX_PROBES} 个，记不下控制量")
        used = {p["name"].lower() for p in kept}
        signals = [sig for sig in dict.fromkeys([*extra, *_recorded(self.w)]) if sig not in self.w.get("inputs", {})]
        passes = -(-len(signals) // room)
        if passes > MAX_PASSES:
            self.note(f"要记的控制量 {len(signals)} 个，只记了前 {MAX_PASSES * room} 个")
            signals = signals[:MAX_PASSES * room]
        groups = []
        for i, sig in enumerate(signals):
            if i % room == 0:
                groups.append({})
            name = f"rh{i}"
            while name.lower() in used:
                name += "x"
            used.add(name.lower())
            groups[-1][sig] = name
        return kept, groups or [{}]

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def short(self, text: str) -> None:
        """Something the rehearsal should have run and did not: said in the notes, and the result is not
        complete (rehearse does not reuse it)."""
        self.note(text)
        if text not in self.missed:
            self.missed.append(text)


# ---------------------------------------------------------------- reading a run
class _Trace:
    def __init__(self, wave, names: dict, inputs: dict | None = None):
        self.t = list(wave.t)
        self.cols = {}
        self.wave = wave
        self._read(wave, names)
        for sig, src in (inputs or {}).items():
            if "value" in src:
                self.cols[sig] = [src["value"]] * len(self.t)
            else:
                try:
                    self.cols[sig] = list(wave.column(src["probe"]))
                except Exception:  # noqa: BLE001 - a probe the run did not keep
                    continue

    def _read(self, wave, names: dict) -> None:
        import numpy as np
        same = len(wave.t) == len(self.t) and (not self.t or (wave.t[0] == self.t[0] and wave.t[-1] == self.t[-1]))
        for sig, name in names.items():
            try:
                col = list(wave.column(name))
            except Exception:  # noqa: BLE001 - a channel the run did not write is simply not read
                continue
            self.cols[sig] = col if same else list(np.interp(self.t, list(wave.t), col))

    def merge(self, wave, names: dict) -> "_Trace":
        """Another pass of the same run with other channels."""
        self._read(wave, names)
        return self

    def index(self, t: float) -> int:
        from bisect import bisect_right
        return max(0, min(len(self.t) - 1, bisect_right(self.t, t) - 1))

    def at(self, sig: str, t: float) -> float | None:
        col = self.cols.get(sig)
        return None if col is None else col[self.index(t)]

    def mean(self, col, a: float, b: float) -> float | None:
        i, j = self.index(a), self.index(b)
        seg = col[i:j + 1]
        return sum(seg) / len(seg) if seg else None

    def edges(self, sig: str, a: float, b: float) -> list[tuple[float, int]]:
        col = self.cols.get(sig)
        if col is None:
            return []
        i, j = self.index(a), self.index(b)
        out, prev = [], col[i] > 0.5
        for k in range(i + 1, j + 1):
            cur = col[k] > 0.5
            if cur != prev:
                out.append((self.t[k], int(cur)))
                prev = cur
        return out

    def role(self, role: str):
        try:
            return list(self.wave.role(role)) if self.wave.bench.get("probes", {}).get(role) else None
        except Exception:  # noqa: BLE001
            return None


def _supplying(tr: _Trace, a: float, b: float, load_a: float | None, spec: dict) -> tuple[float | None, float | None]:
    """(the input's mean current over [a, b], the current it would carry for the whole load)."""
    col = tr.role("input_current")
    if col is None or not isinstance(load_a, (int, float)) or load_a <= 0:
        return None, None
    got = tr.mean(col, a, b)
    vo = ((spec.get("output") or {}).get("voltage") or {}).get("nominal")
    vi = ((spec.get("input") or {}).get("voltage") or {}).get("nominal")
    share = load_a * (vo / vi if isinstance(vo, (int, float)) and isinstance(vi, (int, float)) and vi > 0 else 1.0)
    return (abs(got) if got is not None else None), share


def _logic_changes(tr: _Trace, w: dict, a: float, b: float, *, origin: float) -> list[str]:
    """Each logic output's changes in [a, b]; one that keeps toggling (a polarity detector on the line) is
    summed up in one entry, after the others."""
    out, busy = [], []
    for x in w["logic"]:
        edges = tr.edges(x["signal"], a, b)
        if len(edges) > PERIODIC:
            busy.append(f"{x['signal']} 来回翻转 {len(edges)} 次")
            continue
        for t, lv in edges:
            out.append(f"{x['signal']} {1 - lv}→{lv}（{_ms(t - origin)}）")
    return out + busy


def _settling_edges(tr: _Trace, w: dict, a: float, b: float) -> list[tuple[float, int]]:
    """The edges of logic outputs that change a few times only (a sequence, not a polarity detector)."""
    out = []
    for x in w["logic"]:
        edges = tr.edges(x["signal"], a, b)
        if len(edges) <= PERIODIC:
            out += edges
    return out


def _clamped(tr: _Trace, w: dict, a: float, b: float, origin: float) -> list[str]:
    out = []
    for i in w["integrators"]:
        col = tr.cols.get(i["id"])
        if col is None:
            continue
        for end, word in (("hi", "上限"), ("lo", "下限")):
            lim = i.get(end)
            if lim is None:
                continue
            tol = 0.005 * max(abs(lim), abs((i.get("hi") or 0) - (i.get("lo") or 0)), 1e-9)
            k0, k1 = tr.index(a), tr.index(b)
            hits = [k for k in range(k0, k1 + 1) if abs(col[k] - lim) <= tol]
            if hits and not (k0 > 0 and abs(col[k0] - lim) <= tol):
                left = next((k for k in range(hits[0], k1 + 1) if abs(col[k] - lim) > tol), None)
                out.append(f"积分器 {i['id']} {_ms(tr.t[hits[0]] - origin)} 顶到{word} {lim:g}" +
                           (f"，{_ms(tr.t[left] - origin)} 退出" if left is not None else "，到记录结束仍在"))
    return out


def _frozen(tr: _Trace, w: dict, a: float, b: float, pre: tuple[float, float]) -> list[dict]:
    """Integrators whose loop is gone after an action but whose value still sits in a live sum."""
    out = []
    tail = (b - 0.2 * (b - a), b)
    for i in w["integrators"]:
        col = tr.cols.get(i["id"])
        if col is None or not i["terms"] or not i["joins"]:
            continue
        x_end = tr.mean(col, *tail)
        x_start = col[tr.index(tail[0])]
        dead = True
        for term in i["terms"]:
            tc = tr.cols.get(term["signal"])
            if tc is None:
                dead = False
                break
            scale = max((abs(v) for v in tc[tr.index(pre[0]):tr.index(pre[1]) + 1]), default=0.0)
            now = max((abs(v) for v in tc[tr.index(tail[0]):tr.index(tail[1]) + 1]), default=0.0)
            if scale <= 0 or now > 0.02 * scale:
                dead = False
                break
        if not dead or x_end is None:
            continue
        moved = abs(col[tr.index(tail[1])] - x_start)
        if moved > 0.01 * max(abs(x_end), 1e-12):
            continue
        for j in i["joins"]:
            live = []
            for o in j["others"]:
                oc = tr.cols.get(o["signal"])
                v = None if oc is None else tr.mean(oc, *tail)
                if v is not None and abs(v) > 1e-6:
                    live.append((o["signal"], v))
            if live and any(abs(x_end) >= 0.02 * abs(v) for _, v in live):
                out.append({"id": i["id"], "value": x_end, "sum": j["sum"], "live": live,
                            "terms": [t["signal"] for t in i["terms"]]})
                break
    return out


def _protections(tr: _Trace, w: dict, a: float, b: float, origin: float) -> list[str]:
    out = []
    for p in w["protections"]:
        col = tr.cols.get(p["signal"])
        if col is None:
            continue
        k0, k1 = tr.index(a), tr.index(b)
        hit = next((k for k in range(k0, k1 + 1) if col[k] > 0.5), None)
        if hit is not None:
            out.append(f"保护 {p['name']} 在{_ms(tr.t[hit] - origin)}跳闸")
    return out


def _input_before(values: dict, t0: float) -> bool:
    """Whether the run's input is there just before t0 (its events up to then)."""
    on = True
    for ev in _events(values):
        if ev["at"] < t0 - 1e-12:
            if ev.get("kind") == "input_off":
                on = False
            elif ev.get("kind") == "input_on":
                on = True
    return on


def _unsettled(tr: _Trace, w: dict, pre: tuple[float, float], load: float | None, spec: dict, input_on: bool,
               t0: float) -> str:
    """Why the run is not at rest just before the action ('' when it is): a protection already tripped, or
    the input there but not supplying."""
    why = []
    for p in w["protections"]:
        v = tr.at(p["signal"], t0 - 1e-9)
        if v is not None and v > 0.5:
            why.append(f"保护 {p['name']} 已经跳了")
    if input_on:
        got, share = _supplying(tr, *pre, load, spec)
        if got is not None and share and got < SUPPLY_SHARE * share:
            why.append(f"输入只给 {got:.3g} A（负载要 {share:.3g} A）")
    return "、".join(why)


# ---------------------------------------------------------------- the whole rehearsal
def cache_key(table: dict, spec: dict, *, base_dir=None, profile=None, engine=None) -> str:
    """What a stored rehearsal was computed from: everything its runs read.  The table alone is not enough
    (review of 02855be5): closed_loop.control may name a controller file, which changes while the table
    stays the same; so do the code that builds the decks and the engine.  The key covers the table with its
    controller file read in, the spec, the profile, the ngspice release and this package's source with the
    data its decks are built from (the module library).

    The rehearsal decks read no other file: a part sheet (parts/.../power.json, read by the efficiency
    estimate) or a figure's waveform CSV changes nothing a rehearsal runs, and reading them made every key
    read the whole file (review of 4964db11: a 2 MB CSV read on each check)."""
    resolved = copy.deepcopy(table)
    loop = resolved.get("closed_loop")
    if isinstance(loop, dict) and isinstance(loop.get("control"), str):
        from . import closed_loop
        try:
            loop["control"] = closed_loop._table(loop["control"], base_dir)
        except closed_loop.ClosedLoopError as exc:
            loop["control"] = {"unreadable": str(exc)}
    data = {"v": VERSION, "table": resolved, "spec": spec, "profile": profile,
            "release": spice.engine_release(engine) if engine else None, "code": _code_hash()}
    return hashlib.sha256(_canon(data).encode()).hexdigest()[:16]


_CODE: list[str] = []
DECK_DATA = ("*.py", "module_library/*.json")     # this package's files a rehearsal deck is built from


def _deck_files() -> list[Path]:
    root = Path(__file__).resolve().parent
    return sorted({p for pattern in DECK_DATA for p in root.rglob(pattern)})


def _code_hash() -> str:
    """This package's source and deck data: a change in how decks are built changes what a rehearsal reads."""
    if not _CODE:
        root = Path(__file__).resolve().parent
        h = hashlib.sha256()
        for path in _deck_files():
            h.update(str(path.relative_to(root).as_posix()).encode())
            with path.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        _CODE.append(h.hexdigest())
    return _CODE[0]


def rehearse(table: dict, spec: dict | None, *, base_dir=None, profile=None, out_dir=None, engine=None,
             budget_s: float = BUDGET_S) -> dict | None:
    """Rehearse the problem's actions on the bound controller.  None: nothing to rehearse (no controller,
    no spec); {"skipped": reason} when it cannot run; else findings, facts and the runs made.

    A stored result is reused only when it is complete (review of 4964db11: a review cut short by its
    time budget, 2 of 6 runs done, was returned as it was to the next review with 900 s).  An incomplete one
    is kept beside the new one as result.incomplete.json and the rehearsal runs again."""
    if not spec or not isinstance(table.get("closed_loop"), dict) or not table.get("bench"):
        return None
    engine = spice.executable(engine)
    if not engine:
        return {"skipped": "没有 ngspice，演练没跑"}
    key = cache_key(table, spec, base_dir=base_dir, profile=profile, engine=engine)
    out = Path(out_dir) if out_dir is not None else None
    if out is not None:
        saved = out / f"rehearsal-{key}" / "result.json"
        if saved.exists():
            try:
                old = json.loads(saved.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                old = None
            if isinstance(old, dict) and old.get("complete") is True:
                return {**old, "reused": True}
            try:
                saved.replace(saved.with_name("result.incomplete.json"))
            except OSError:
                pass
    import tempfile
    work = (out / f"rehearsal-{key}") if out is not None else Path(tempfile.mkdtemp(prefix="rehearsal-"))
    try:
        result = _rehearse(table, spec, base_dir=base_dir, profile=profile, work=work, engine=engine, budget_s=budget_s)
    except RehearsalSkipped as exc:
        result = {"skipped": str(exc), "complete": True}
    except (spice.SpiceError, ValueError, KeyError, TypeError, OSError) as exc:
        result = {"skipped": "演练没跑成：" + spice.brief(exc, 200), "complete": False}
    result["key"] = key
    if out is not None:
        work.mkdir(parents=True, exist_ok=True)
        (work / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        result["folder"] = str(work)
    return result


def _rehearse(table, spec, *, base_dir, profile, work: Path, engine, budget_s) -> dict:
    from . import closed_loop, design_spec, spec_run
    layout = Layout.from_dict(table)
    try:
        bench = spec_run.bench_of(layout)
        layout, bench = spec_run.measured_load(layout, bench)
    except spec_run.SpecRunError as exc:
        raise RehearsalSkipped(f"测试台不完整（{exc}）") from None
    sim = table.get("simulation") or {}
    try:
        loop = closed_loop.load_circuit(table["closed_loop"], base_dir, sim.get("components") or {},
                                        layout.elements, sim.get("probes") or [])
    except closed_loop.ClosedLoopError as exc:
        raise RehearsalSkipped(f"控制器读不出来（{exc}）") from None
    w = watch(loop)
    if not (w["logic"] or w["protections"] or w["integrators"]):
        raise RehearsalSkipped("控制器里没有逻辑、保护或积分器，没什么可演练")
    cases = design_spec.cases(spec)
    todo = actions(spec, cases)
    by_id = {c.id: c for c in cases}
    runner = _Runner(layout, bench, spec, w, profile=profile, base_dir=base_dir, out=work, engine=engine,
                     budget_s=budget_s)
    settle = settle_time(table)
    storage = bench.get("storage")
    findings, facts, runs = [], {}, []

    def fact(item, text):
        facts.setdefault(item, []).append(text)

    # 1. starts: each distinct initial condition from t = 0, the bench's timetable as written, in the case that
    # keeps it longest (its first event latest)
    groups_s: dict[str, list] = {}
    for case in cases:
        groups_s.setdefault(_canon(_settings(case.values)), []).append(case)
    starts, started, start_of = {}, {}, {}
    for key, members in groups_s.items():
        rep = max(members, key=lambda c: (_first_event(c.values), _canon(_events(c.values))))
        starts[key] = (rep, _settings(rep.values))
        for c in members:
            start_of[c.id] = rep.id
    seqs = {}
    for n, (case, v) in enumerate(starts.values(), 1):
        if runner.left() <= 0:
            runner.short("演练超出时间预算，后面的启动没跑")
            break
        bound = min(STARTUP_MAX, _first_event(case.values))
        span = max(settle, min(bound, max(settle, _last_edge(layout, bench) + OBSERVE)))
        try:
            tr, stop, end, last, secs = _start_run(runner, w, n, v, span, bound, events=_events(case.values))
        except RehearsalSkipped:
            raise
        except spice.SpiceError as exc:
            runs.append({"run": f"start{n}", "case": case.id, "error": spice.brief(exc, 200)})
            fact("startup", f"{case.id} 启动演练没跑成：{spice.brief(exc, 120)}")
            runner.short(f"{case.id} 启动演练没跑成")
            continue
        seqs[case.id] = {"n": n, "v": v, "bound": bound, "tr": tr, "end": end, "stop": stop, "last": last,
                         "secs": secs, "first": _first_edges(tr, w, end)}
    # a start-up whose sequence stops short of what the other cases' start-ups go through (a threshold the
    # sequence never reaches at one end of the input range): run as long as the others needed, then flag it
    def early(cid, st):
        """The case acts before the controller has settled: its start-up record ends there."""
        return st["end"] < settle and _first_event(by_id[cid].values) <= st["end"] + 1e-12

    def faults(cid, st):
        """(protections tripped, (input given, load's share) when the input is there and not supplying).  A
        start-up cut short by the case's own action before the controller settled is not judged on its supply
        (review of 06603ab6: the same "not settled, a fact" as an action's)."""
        tr, end = st["tr"], st["end"]
        trips = _protections(tr, w, 0.0, end, 0.0)
        got, share = _supplying(tr, end - 0.2 * OBSERVE, end, _level(st["v"], "output_current"), spec)
        dropped = (storage and not trips and got is not None and share and got < SUPPLY_SHARE * share
                   and _input_on_at(bench, layout, end) and not early(cid, st))
        return trips, ((got, share) if dropped else None)
    # a start-up's sequence is what the start-ups that went through cleanly do: a flag that turns on in a
    # start-up that trips or holds its input off is that start-up's fault (reported as such), not a step the
    # others missed (review of 4964db11: the loss flag of the 3 A and 5 A start-ups that held their input
    # off made the 1 A start-up "stall")
    clean = {cid for cid, st in seqs.items() if not any(faults(cid, st))}
    # every start-up is compared with the others as they first ran (a longer watch of one does not change what
    # the next one is compared with: review of 06603ab6)
    firsts = {cid: dict(st["first"]) for cid, st in seqs.items()}
    for cid, st in seqs.items():
        others = {}       # each signal at its slowest among the other cases
        for oid, first in firsts.items():
            for sig, t in first.items():
                if oid != cid and oid in clean and t > others.get(sig, (-1.0, ""))[0]:
                    others[sig] = (t, oid)
        missing = sorted(set(others) - set(st["first"]))
        if not missing:
            continue
        _stall(runner, w, cid, st, by_id[cid], missing, others, fact, findings)
    for cid, st in seqs.items():
        case, v, tr, end = by_id[cid], st["v"], st["tr"], st["end"]
        started[cid] = min(STARTUP_MAX, max(settle, st["last"] + 0.01))
        trips, dropped = faults(cid, st)
        changes = _logic_changes(tr, w, 0.0, end, origin=0.0)
        line = f"{cid} 启动 0～{_ms(end)}：" + ("；".join(trips + changes[:6]) or "逻辑量没有翻转、保护没有跳")
        if early(cid, st):
            # the case acts before the controller has settled: what the start-up does after that is the case's
            # own action, not evidence about the start-up (review of 4964db11)
            first_ev = _events(case.values)[0]
            line += f"；本工况 {_event_text(first_ev)}，控制器还没稳住（{_ms(settle)}），启动段只看到这里，输入供电不判"
        fact("startup", line)
        for text in trips:
            findings.append({"rule": "protection", "item": "startup", "action": f"{cid} 启动",
                             "text": f"{cid} 启动（0～{_ms(end)}）：{text}"})
        if dropped:
            got, share = dropped
            findings.append({"rule": "input_dropped", "item": "startup", "action": f"{cid} 启动",
                             "text": f"{cid} 启动到 {_ms(end)}：输入接着却只给 {got:.3g} A（负载要 {share:.3g} A）"
                                     + (f"；逻辑量 {'、'.join(changes[:3])}" if changes else "")})
        runs.append({"run": f"start{st['n']}", "case": cid, "stop_s": st["stop"], "seconds": round(st["secs"], 1),
                     **({"start_until_s": end} if end < st["stop"] - 1e-9 else {})})
        del st["tr"]

    findings = _same_starts(findings)

    # 2. actions: first one sped-up run per case for where its storage is (the same action from another
    # storage level is another action), then the actions, side by side
    from concurrent.futures import ThreadPoolExecutor
    pre_runs: dict[str, tuple] = {}
    t_start = {c.id: started.get(start_of[c.id], settle) for c in cases}
    for act in todo:
        if not act.get("range"):
            act["until"] = max(a["at"] for a in todo if a["case"] == act["case"] and not a.get("range"))

    def estimate(act):
        try:
            return _storage_at(runner, act, by_id[act["case"]], storage, pre_runs, t_start[act["case"]])[0]
        except spice.SpiceError:
            return _UNKNOWN     # the action's own call repeats it and reports
    groups: dict[str, list[dict]] = {}
    for act in todo:
        if act.get("same"):
            groups.setdefault(act["same"], []).append(act)
    shared = [a for g in groups.values() if len(g) > 1 for a in g]
    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        for act, volts in zip(shared, pool.map(estimate, shared)):
            act["level"] = volts
    distinct = _distinct(todo)
    chosen = distinct[:MAX_RUNS]
    moved = {a["case"]: a for a in chosen if not a.get("range") and not a["at"] <= DIRECT_MAX}
    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        list(pool.map(estimate, moved.values()))

    def one(item):
        n, act = item
        if runner.left() <= 0:
            return n, act, None, "演练超出时间预算，没跑"
        case = by_id[act["case"]]
        try:
            return n, act, _action_run(runner, n, act, case, layout, bench, spec, settle, storage, pre_runs,
                                       t_start[case.id]), None
        except spice.SpiceError as exc:
            return n, act, None, spice.brief(exc, 200)
    with ThreadPoolExecutor(max_workers=max(1, PARALLEL // max(1, runner.passes))) as pool:
        done = list(pool.map(one, enumerate(chosen, 1)))
    for n, act, row, error in done:
        if row is None:
            runs.append({"run": f"act{n}", "action": label(act), "error": error})
            runner.short(f"有动作没演练成（{spice.brief(error, 60)}）")
            fact(ITEM_OF[act["kind"]], f"{label(act)} 演练没跑成：{spice.brief(error, 120)}")
            continue
        runs.append(row["run"])
        for item, text in row["facts"]:
            fact(item, text)
        findings += row["findings"]
    if len(distinct) > MAX_RUNS:
        runner.notes.append(f"题目里共 {len(distinct)} 个不同的动作，只演练了前 {MAX_RUNS} 个")
    missed = runner.missed
    return {"findings": findings, "facts": facts, "runs": runs, "notes": runner.notes,
            "complete": not missed, **({"missed": missed} if missed else {}),
            "watched": {"logic": [x["signal"] for x in w["logic"]], "protections": [p["name"] for p in w["protections"]],
                        "integrators": [i["id"] for i in w["integrators"]]},
            "settle_s": settle, "observe_s": OBSERVE}


_UNKNOWN = object()     # a storage level the sped-up run could not give


def _distinct(todo: list[dict]) -> list[dict]:
    """The actions less those that repeat another (the same run, ``same``) from a storage level within
    SAME_LEVEL of it; the one kept lists them under ``repeats``.  Within one run the levels are taken lowest
    first and each joins the lowest kept level it is close to, so the result does not depend on the order the
    cases come in (review of 06603ab6: 14.70 / 14.80 / 14.90 V kept two or one by their order); the one kept
    is the lowest storage of its kind.  No storage at all (None) is the same as no storage.  A level that
    could not be estimated (the case's sped-up run failed) is the same only as another of the same case: they
    all wait on that run, and the first one reports it."""
    def same_level(a, b):
        x, y = a["level"], b["level"]
        if x is _UNKNOWN or y is _UNKNOWN:
            return x is y and a["case"] == b["case"]
        if x is None or y is None:
            return x is y
        return abs(x - y) <= SAME_LEVEL * max(abs(x), abs(y))

    def lowest(i):
        x = todo[i]["level"]
        return (0, 0.0, "") if x is None else (2, 0.0, todo[i]["case"]) if x is _UNKNOWN else (1, abs(x), "")
    groups: dict[str, list[int]] = {}
    for i, act in enumerate(todo):
        if act.get("same") is not None and "level" in act:
            groups.setdefault(act["same"], []).append(i)
    dropped = set()
    for members in groups.values():
        kept: list[int] = []
        for i in sorted(members, key=lambda i: (lowest(i), i)):
            twin = next((k for k in kept if same_level(todo[i], todo[k])), None)
            if twin is None:
                kept.append(i)
            else:
                dropped.add(i)
                todo[twin].setdefault("repeats", []).append(todo[i])
    out = [act for i, act in enumerate(todo) if i not in dropped]
    for act in out:
        if act.get("repeats"):
            act["repeats"] = [f"{a['case']} {a['at']:g} s" for a in sorted(act["repeats"], key=lambda a: (a["at"], a["key"]))]
            lv = act.get("level")
            act["same_why"] = ("电路没有储能" if lv is None else "这个工况估储能的加速预跑没跑成" if lv is _UNKNOWN
                               else f"储能相差不到 {SAME_LEVEL:.0%}，这一处储能最低")
        if act.get("level") is _UNKNOWN:
            act.pop("level")
    return out


def _first_event(values: dict) -> float:
    return min((float(ev["at"]) for ev in _events(values)), default=math.inf)


def _stall(runner, w, cid, st, case, missing, others, fact, findings) -> None:
    """A start-up in which logic outputs that the other start-ups flip (``missing``) have not flipped by the
    end of its run: run it longer, with the inputs of that logic recorded, and judge.

    Waited for long enough, and the logic's inputs recorded: a sequence still on its way (a slower bus at the
    lowest input) is not stalled (review of 02855be5: reported at 40 ms, the bypass closed at 45.3 ms).
    The longer run is the case itself: its own events up to where the run ends come with it (review of
    4964db11: a case raising its load from 1 to 5 A at 25 ms was watched for 1 s held at 1 A, and its loss
    flag, which turned on at 38.7 ms after that step, was reported as a start-up that stops).  A signal that
    turns only after the case's first event is no evidence either way about the start-up: a fact, not judged.
    The start-up's own record (protections, supply, the sequence's end) stays before that event."""
    feeds = _logic_inputs(w, missing)
    need = max(st["stop"], min(STARTUP_MAX, max(STALL_WAIT * max(others[sig][0] for sig in missing), STALL_MIN)))
    t_ev = _first_event(case.values)
    moving, ran, tr, end, failed = [], False, None, st["stop"], None
    while True:
        if runner.left() <= 0:
            runner.short(f"{cid} 启动的停住判断没跑完：演练超出时间预算")
            break
        try:
            tr, end, _, _, secs = _start_run(runner, w, st["n"], st["v"], need, need, extra=feeds,
                                             events=_events(case.values))
        except spice.SpiceError as exc:
            failed = spice.brief(exc, 120)
            runner.short(f"{cid} 启动延长观察没跑成：{failed}")
            break
        ran = True
        st["secs"] += secs
        if all(tr.edges(sig, 0.0, end) for sig in missing):
            break
        moving = _moving(tr, feeds, end)
        if not moving or need >= STARTUP_MAX:
            break
        need = STARTUP_MAX
    if ran:
        until = min(end, t_ev)
        st.update(tr=tr, end=until, stop=end, first=_first_edges(tr, w, until),
                  last=max((t for t, _ in _settling_edges(tr, w, 0.0, until)), default=0.0))
    # any change counts, however often the signal then toggles (review of 06603ab6: a flag toggling more than
    # PERIODIC times after the event was taken for one that never changed)
    if ran:
        still = [sig for sig in missing if not tr.edges(sig, 0.0, st["end"])]
        flips = {sig: tr.edges(sig, st["end"], end)[0][0] for sig in still if tr.edges(sig, st["end"], end)}
    else:
        still, flips = [sig for sig in missing if sig not in st["first"]], {}
    if not still:
        return

    def seen(sigs):
        by_case: dict[str, list[str]] = {}
        for sig in sigs:
            by_case.setdefault(others[sig][1], []).append(f"{others[sig][0] * 1e3:.3g}")
        return "，".join(f"{oid} 在 {'、'.join(ts)} ms" for oid, ts in by_case.items())
    head = f"{cid}{_case_text(st['v'])} 启动到 {_ms(st['end'])}：{'、'.join(still)} 一直没翻（{seen(still)} 依次翻了）"
    first_ev = next((e for e in _events(case.values) if e["at"] < end), None) if ran else None
    late = [sig for sig in still if sig in flips]
    if first_ev is not None and late:
        fact("startup", f"{cid}{_case_text(st['v'])} 启动到 {_ms(st['end'])}：{'、'.join(late)} 一直没翻"
                        f"（{seen(late)} 依次翻了）；本工况 {_ms(first_ev['at'])} 起有自己的动作（{_event_text(first_ev)}），"
                        + "、".join(f"{sig} 在 {_ms(flips[sig])} 才翻" for sig in late[:3])
                        + "，翻在动作之后，启动段里看不出是否停住，没判")
        still = [sig for sig in still if sig not in late]
        if not still:
            return
        head = f"{cid}{_case_text(st['v'])} 启动：{'、'.join(still)} 一直没翻（{seen(still)} 依次翻了）"
    if moving or not ran:
        fact("startup", head + "，" + ("、".join(f"它的输入 {sig} 还在变（{a:.4g}→{b:.4g}）" for sig, a, b in moving[:2])
                                      or ("延长观察没跑成" if failed else "没能延长观察")) + "，没判")
        return
    rest = [f"{sig} 停在 {tr.mean(tr.cols[sig], 0.8 * end, end):.4g}" for sig in feeds if sig in tr.cols][:3]
    with_events = f"（看到 {_ms(end)}，算上本工况自己的动作：{_event_text(first_ev)} 起）" if first_ev is not None else \
        f"（看到 {_ms(end)}）"
    findings.append({"rule": "stalled", "item": "startup", "action": f"{cid} 启动",
                     "text": head + with_events + (f"，它的输入已不再变化（{'、'.join(rest)}）" if rest else "")
                             + "，启动顺序在这个工况停住"})


def _event_text(e: dict) -> str:
    if e.get("kind") == "load":
        return f"{_ms(e['at'])} 负载→{e.get('output_current'):g} A"
    if e.get("kind") == "input_voltage":
        return f"{_ms(e['at'])} 输入→{e.get('input_voltage'):g} V"
    return f"{_ms(e['at'])} {TEXT.get(e.get('kind'), e.get('kind'))}"


def _start_run(runner, w, n, v, span, bound, extra=(), events=()):
    """A start-up from t = 0 with the case's own events that fall inside the run (a run longer than the case's
    first event, the controller's settle time or a longer watch, is the case as written: review of
    4964db11); one still stepping through its sequence near the end of the start-up runs again, twice as long
    (up to ``bound``).  Returns (trace, end of the run, end of the start-up: the run's end or the case's first
    event, last sequence edge before it, seconds)."""
    evs = [{x: y for x, y in e.items() if x != "note"} for e in events]
    t_ev = min((float(e["at"]) for e in evs), default=math.inf)
    secs = 0.0
    while True:
        values = {**v, "events": [e for e in evs if e["at"] < span], "duration": span}
        tr, ctx, took, _ = runner.run(f"start{n}", values, extra=extra)
        secs += took
        stop = tr.t[-1]
        end = min(stop, t_ev)
        last = max((t for t, _ in _settling_edges(tr, w, 0.0, end)), default=0.0)
        if last <= 0.7 * end or span >= bound:
            return tr, stop, end, last, secs
        if runner.left() <= 0:
            runner.short(f"start{n} 启动到 {_ms(end)} 还在走，演练超出时间预算，没再延长")
            return tr, stop, end, last, secs
        span = min(bound, 2 * span)


def _logic_inputs(w: dict, signals) -> list[str]:
    """The continuous signals the given logic outputs decide on, through any logic in between (a timer on a
    hysteresis reads what the hysteresis reads)."""
    by_sig = {x["signal"]: x for x in w["logic"]}
    by_block = {x["block"]: x for x in w["logic"]}
    out, seen, todo = [], set(), list(signals)
    while todo:
        sig = todo.pop(0)
        x = by_sig.get(sig) or by_block.get(sig.split(".")[0])
        if x is None or x["block"] in seen:
            if x is None and sig not in out:
                out.append(sig)
            continue
        seen.add(x["block"])
        for src in x.get("srcs") or []:
            if src in by_sig or src.split(".")[0] in by_block:
                todo.append(src)
            elif src not in out:
                out.append(src)
    return out


def _moving(tr, signals, end) -> list[tuple[str, float, float]]:
    """The signals whose mean still moves between the last two fifths of a run, with both means."""
    out = []
    for sig in signals:
        col = tr.cols.get(sig)
        if col is None:
            continue
        a, b = tr.mean(col, 0.6 * end, 0.8 * end), tr.mean(col, 0.8 * end, end)
        size = max((abs(x) for x in col), default=0.0)
        if a is not None and b is not None and size > 0 and abs(b - a) > SETTLED * size:
            out.append((sig, a, b))
    return out


def _first_edges(tr, w, end) -> dict:
    """The first change of each logic output that changes a few times only during a start-up."""
    out = {}
    for x in w["logic"]:
        edges = tr.edges(x["signal"], 0.0, end)
        if edges and len(edges) <= PERIODIC:
            out[x["signal"]] = edges[0][0]
    return out


def _case_text(values: dict) -> str:
    """（输入 31 V，负载 2 A）: what sets a case apart, for a finding."""
    parts = []
    vin, load = _level(values, "input_voltage"), _level(values, "output_current")
    if isinstance(vin, (int, float)):
        parts.append(f"输入 {vin:g} V")
    if isinstance(load, (int, float)):
        parts.append(f"负载 {load:g} A")
    return f"（{'，'.join(parts)}）" if parts else ""


def _same_starts(findings: list[dict]) -> list[dict]:
    """Start-up findings of the same rule in several cases: the first, with how many more."""
    out, seen = [], {}
    for f in findings:
        if f["item"] != "startup":
            out.append(f)
            continue
        if f["rule"] in seen:
            seen[f["rule"]]["more"].append(f["action"].removesuffix(" 启动"))
            continue
        f = {**f, "more": []}
        seen[f["rule"]] = f
        out.append(f)
    for f in seen.values():
        more = f.pop("more")
        if more:
            f["text"] += f"（{'、'.join(more[:4])}{' 等' if len(more) > 4 else ''} 启动同样）"
    return out


def _last_edge(layout: Layout, bench: dict) -> float:
    """The last instant the bench's own timetable changes something (a hot-plug, an enable)."""
    comps = layout.extra["simulation"]["components"]
    last = 0.0
    for eid in bench.get("fixtures") or []:
        cfg = comps.get(eid)
        if not isinstance(cfg, dict) or eid == bench.get("input_switch"):
            continue
        try:
            pts = spice.switch_state(cfg, eid) if "state" in cfg else None
        except spice.SpiceError:
            pts = None
        if pts and len(pts) > 1:
            last = max(last, max(t for t, _ in pts if t <= STARTUP_MAX) if any(t <= STARTUP_MAX for t, _ in pts) else 0)
        wave = cfg.get("wave") if isinstance(cfg.get("wave"), dict) else None
        if wave and wave.get("kind") == "step":
            try:
                d = spice.number(wave.get("delay", 0), eid) + spice.number(wave.get("rise", 0), eid)
            except spice.SpiceError:
                continue
            if d <= STARTUP_MAX:
                last = max(last, d)
    return last


def _input_on_at(bench, layout, t) -> bool:
    sw = bench.get("input_switch")
    if not sw:
        return True
    cfg = (layout.extra["simulation"]["components"] or {}).get(sw) or {}
    try:
        pts = spice.switch_state(cfg, sw)
    except spice.SpiceError:
        return True
    if not pts:
        return True
    return [lv for tt, lv in pts if tt <= t][-1] > 0.5


def _storage_at(runner, act, case, storage, pre_runs, t_start) -> tuple[float | None, str]:
    """Where the storage is just before the action: one sped-up run of the case up to its last rehearsed action
    (act["until"]).  The start-up runs in real time (its timers and the bench's own steps do not scale), what
    follows k times faster (the storage divided by k, as storage_speedup does)."""
    v = case.values
    if not storage or "storage_voltage" not in v:
        return None, ""
    t_last = max(act["at"], act.get("until") or 0.0)
    k = 1.0 if t_last <= t_start + PRE_SPAN else min(K_MAX, (t_last - t_start) / PRE_SPAN)
    with pre_runs.setdefault(("lock", case.id), threading.Lock()):
        if case.id not in pre_runs:
            try:
                _sped_up(runner, case, pre_runs, t_start, t_last, k)
            except spice.SpiceError as exc:
                pre_runs[case.id] = exc         # every action of the case reports it; none runs it again
    if isinstance(pre_runs[case.id], Exception):
        raise pre_runs[case.id]
    tr, col, remap, _ = pre_runs[case.id]
    if col is None:
        return None, "储能电压没有测量通道，按工况初值起"
    t_run = _remapped(act["at"], remap)
    volts = abs(tr.mean(col, t_run - 0.02 * max(t_run - t_start, 0.0) - MAX_STEP, t_run))
    k = remap[1]
    if k == 1.0:
        return volts, f"储能从 {volts:.4g} V 起（按原时间跑到 {act['at']:g} s 的储能电压）"
    return volts, f"储能从 {volts:.4g} V 起（启动后按 {k:.3g} 倍加速跑到 {act['at']:g} s 的储能电压）"


def _sped_up(runner, case, pre_runs, t_start, t_last, k) -> None:
    """The case run to t_last with everything after its start-up k times faster (_remapped)."""
    v = case.values
    remap = (t_start, k)
    # apply_case divides every event time by k: written so that it lands on the remapped clock
    written = lambda t: k * _remapped(t, remap)  # noqa: E731
    evs = [{**e, "at": written(e["at"])} for e in _events(v) if e["at"] < t_last]
    values = {**_settings(v), "events": evs, "duration": written(t_last), "storage_speedup": k}
    tr, ctx, secs, _ = runner.run(f"pre-{case.id}", values, when=lambda t: _remapped(t, remap), record=False)
    pre_runs[case.id] = (tr, tr.role("storage_voltage"), remap, secs)


def _followed(act: dict, t0: float, off_span: float | None) -> list[dict]:
    """The case's own events after the action (act["follow"]) on the rehearsal's clock: inside a shortened
    off stretch in proportion, after the input is back at their own distance from it."""
    out = []
    off = act.get("off_s")
    for e in act.get("follow") or []:
        rel = e["rel"]
        if off_span is not None and off:
            at = t0 + rel * off_span / off if rel <= off else t0 + off_span + (rel - off)
        else:
            at = t0 + rel
        out.append({k: x for k, x in e.items() if k != "rel"} | {"at": at})
    return out


def _plan(act: dict, case, t_start: float) -> tuple[dict, float, float | None, bool]:
    """What the rehearsal run of an action is given: (values, t0 the action's time in the run, the off stretch
    as rehearsed, direct).  A moved action's storage starts at the case's own initial value here; the run
    replaces it by where the sped-up run puts it (_storage_at)."""
    v = case.values
    base = _settings(v)
    kind = act["kind"]
    direct = not act.get("range") and act["at"] <= DIRECT_MAX
    off_span = None
    if kind == "input_off" and act.get("off_s") is not None:
        off_span = min(OFF_SPAN, act["off_s"])
    if direct:
        # the case as written up to the action, the input back after off_span
        t0 = act["at"]
        evs = [e for e in _events(v) if e["at"] <= t0 + 1e-12]
        if off_span is not None:
            evs.append({"at": t0 + off_span, "kind": "input_on"})
        evs += _followed(act, t0, off_span)
    else:
        # moved to just after the start-up: the storage starts where it is before the action, the start-up
        # runs as written, PRE_QUIET of rest, then the action
        t0 = t_start + PRE_QUIET
        if isinstance(act.get("load"), (int, float)):
            base["output_current"] = act["load"]
        if kind == "load":
            base["output_current"] = act["before"]
        if isinstance(act.get("vin"), (int, float)):
            base["input_voltage"] = act["vin"]
        if kind == "input_voltage":
            base["input_voltage"] = act["before"]
        if act.get("input_on") is False:
            # an action taken with the input off: the input goes at the start of the quiet stretch
            t0 += PRE_QUIET
        if kind == "load":
            evs = [{"at": t0, "kind": "load", "output_current": act["after"]}]
        elif kind == "input_voltage":
            evs = [{"at": t0, "kind": "input_voltage", "input_voltage": act["after"]}]
        else:
            evs = [{"at": t0, "kind": "input_off"}]
            if off_span is not None:
                evs.append({"at": t0 + off_span, "kind": "input_on"})
        if act.get("input_on") is False:
            evs.insert(0, {"at": t_start, "kind": "input_off"})
        evs += _followed(act, t0, off_span)
    evs = [{x: y for x, y in e.items() if x != "note"} for e in sorted(evs, key=lambda e: e["at"])]
    return {**base, "events": evs, "duration": t0 + (off_span or 0) + OBSERVE}, t0, off_span, direct


def _action_run(runner, n, act, case, layout, bench, spec, settle, storage, pre_runs, t_start) -> dict:
    kind = act["kind"]
    values, t0, off_span, direct = _plan(act, case, t_start)
    note = ""
    when = None
    level = False
    if not direct and not act.get("range"):
        volts, note = _storage_at(runner, act, case, storage, pre_runs, t_start)
        if volts is not None:
            values["storage_voltage"] = volts
            level = True
        when = _moved(t_start, act["at"], t0)
    tr, ctx, secs, retried = runner.run(f"act{n}", values, when=when, level_storage=level)
    if retried:
        note = (note + "；" if note else "") + retried
    w = runner.w
    end = tr.t[-1]
    name = label(act)
    where = f"{case.id} {act['at']:g} s" if not act.get("range") else f"题目范围内，按 {case.id} 的条件"
    item = ITEM_OF[kind]
    facts, findings = [], []
    pre = (max(0.0, t0 - (0.5 * PRE_QUIET if not direct else 0.5 * settle)), t0)
    t1 = t0 + off_span if off_span is not None else end
    trips = _protections(tr, w, t0, end, t0)
    changes = _logic_changes(tr, w, t0, t1, origin=t0)
    clamps = _clamped(tr, w, t0, t1, t0)
    same = act.get("repeats") or []
    if same:
        more = f" 等 {len(same)} 处" if len(same) > 4 else ""
        note = (note + "；" if note else "") + f"{'、'.join(same[:4])}{more}是同一动作（{act['same_why']}），只演练这一处"
    head = f"{name}（{where}{'，' + note if note else ''}）："
    facts.append((item, head + ("；".join(trips + changes[:6] + clamps[:3]) or "逻辑量没有翻转、保护没有跳、积分器没有顶到限幅")))
    run = {"run": f"act{n}", "action": name, "case": case.id, "at_s": act.get("at"), "rehearsed_at_s": t0,
           "stop_s": end, "seconds": round(secs, 1), "direct": direct, **({"repeats": same} if same else {})}
    unsettled = _unsettled(tr, w, pre, act.get("before") if kind == "load" else act.get("load"), spec,
                           _input_before(values, t0), t0)
    if unsettled:
        facts = [(item, f"{name}（{where}）：动作前（{_ms(pre[0] - t0)}～0）{unsettled}，演练的起点没稳住，这一动作不判")]
        run["unsettled"] = unsettled
        return {"run": run, "facts": facts, "findings": []}
    normal, above = True, False
    if kind == "load":
        rng = ((spec.get("output") or {}).get("current") or {})
        hi, nom = rng.get("max"), rng.get("nominal")
        after = act["after"] if isinstance(act["after"], (int, float)) else None
        normal = not (isinstance(hi, (int, float)) and after is not None and after > hi * (1 + 1e-9))
        above = isinstance(nom, (int, float)) and after is not None and after > nom * (1 + 1e-9)
    carried = bool(storage) or kind in ("load", "input_voltage")
    if trips and normal and carried:
        if above and act.get("range"):
            # a step the rehearsal made up, above the rated load: a fact, the problem may want the trip there
            facts.append((item, f"{name}：{'、'.join(trips)}；负载高于额定 {nom:g} A，题目若在这一档考过流保护就是预期，"
                                "否则门限要再往上留余量"))
        else:
            for text in trips:
                findings.append({"rule": "protection", "item": item, "action": name,
                                 "text": f"{name}（{where}）：{text}"
                                         + ("（题目若要求这一步保护动作，在评审回答里说明即可）" if above else "")})
    # the load at the end of the run (after the case's own steps inside it) and just before the action
    load_after = act.get("load_end", act["after"] if kind == "load" else act.get("load"))
    load_before = act.get("before") if kind == "load" else act.get("load")
    input_at_end = _input_before(values, end + 1e-9)
    if kind in ("load", "input_voltage") and normal and not trips and storage and input_at_end:
        # (a protection that tripped explains an input that stops: it is reported, or expected, above)
        got, share = _supplying(tr, end - 0.2 * OBSERVE, end, load_after, spec)
        before, _ = _supplying(tr, pre[0], pre[1], load_before, spec)
        if got is not None and share and got < SUPPLY_SHARE * share:
            findings.append({"rule": "input_dropped", "item": item, "action": name,
                             "text": f"{name}（{where}）后输入一直在，{_ms(end - t0)} 时却只给 {got:.3g} A"
                                     f"（动作前 {before:.3g} A，负载要 {share:.3g} A）："
                                     + ("、".join(changes[:3]) + " 之后输入就不再供电" if changes else "控制器把输入当成断了")})
    if kind == "input_off":
        if off_span is not None and input_at_end:
            back = _logic_changes(tr, w, t1, end, origin=t1)
            facts.append((item, f"复电后（{where} + {_ms(off_span)}）：" + ("；".join(back[:6] + _clamped(tr, w, t1, end, t1)[:3])
                                                                          or "逻辑量没有翻转、积分器没有顶到限幅")))
            got, share = _supplying(tr, end - 0.2 * OBSERVE, end, load_after, spec)
            before, _ = _supplying(tr, pre[0], pre[1], load_before, spec)
            if got is not None and share and got < SUPPLY_SHARE * share:
                held = [x["signal"] for x in w["logic"] if tr.at(x["signal"], end) is not None
                        and tr.at(x["signal"], t0 - 1e-6) is not None
                        and (tr.at(x["signal"], end) > 0.5) != (tr.at(x["signal"], t0 - 1e-6) > 0.5)]
                findings.append({"rule": "not_restored", "item": item, "action": name,
                                 "text": f"{name}（{where}）：复电 {_ms(end - t1)} 后输入只给 {got:.3g} A"
                                         f"（断电前 {before:.3g} A）" + (f"，{'、'.join(held[:3])} 仍停在断电时的状态" if held else "")})
    for fz in _frozen(tr, w, t0, t1, pre):
        live = "、".join(f"{s} = {val:.3g}" for s, val in fz["live"][:2])
        findings.append({"rule": "frozen", "item": item, "action": name,
                         "text": f"{name}（{where}）后积分器 {fz['id']} 的输入 {'、'.join(fz['terms'])} 都成了 0，"
                                 f"它停在 {fz['value']:.3g} 不动，却仍加在 {fz['sum']} 上（另一路 {live} 还在调节），"
                                 "占着那条环的调节量"})
    return {"run": run, "facts": facts, "findings": findings}


# ---------------------------------------------------------------- into the checklist
QUESTION = ("按题目里的负载阶跃、断电、复电和启动，各让绑定的控制器跑一小段平均模型：判据和锁存有没有在正常动作里误动作、"
            "复电后回不来？保护有没有在正常动作里跳？有没有积分器在某个动作后给定和反馈都没了、却还占着另一条环的调节量？")
TITLE = "控制动作演练"
ITEM_ID = "control_actions"


def checklist_row(result: dict | None) -> dict | None:
    """The flagged checklist item for what the rehearsal found, or None."""
    if not result or result.get("skipped") or not result.get("findings"):
        return None
    found = result["findings"]
    facts = [f["text"] for f in found]
    facts += [f"演练记录：{result.get('folder', '')}"] if result.get("folder") else []
    rules = list(dict.fromkeys(f["rule"] for f in found))
    return {"id": ITEM_ID, "title": TITLE, "question": QUESTION, "facts": facts, "flag": True,
            "concern": found[0]["text"] + (f"（另有 {len(found) - 1} 处）" if len(found) > 1 else ""),
            "suggestion": "；".join(ADVICE[r] for r in rules[:2])}


def add_to(rows: list[dict], result: dict | None) -> list[dict]:
    """The checklist with the rehearsal's facts under their items and, when it found something, its own item."""
    if not result:
        return rows
    if result.get("skipped"):
        for row in rows:
            if row["id"] == "power_loss":
                row["facts"] = row["facts"] + [f"控制动作演练没跑：{result['skipped']}"]
        return rows
    for row in rows:
        lines = (result.get("facts") or {}).get(row["id"])
        if lines:
            row["facts"] = row["facts"] + ["演练：" + x for x in lines]
    if result.get("missed"):
        for row in rows:
            if row["id"] == "power_loss":
                row["facts"] = row["facts"] + [f"控制动作演练没跑完（{'；'.join(result['missed'][:3])}），没跑的动作没判；"
                                               "下次评审会重跑，不复用这次的结果"]
    if extra := checklist_row(result):
        rows = rows + [extra]
    return rows


def summary(result: dict) -> dict:
    """What design_review returns about the rehearsal: how many runs, what it flagged, where its runs are."""
    if result.get("skipped"):
        return {"skipped": result["skipped"], "complete": result.get("complete") is True}
    runs = result.get("runs") or []
    return {"runs": len(runs), "failed": [r["action"] if "action" in r else r.get("case") for r in runs if r.get("error")],
            "findings": [f["text"] for f in result.get("findings") or []], "notes": result.get("notes") or [],
            "folder": result.get("folder"), "reused": bool(result.get("reused")),
            "complete": result.get("complete") is True, **({"missed": result["missed"]} if result.get("missed") else {})}
