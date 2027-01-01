"""The start chain of a closed-loop converter: precharge, release, soft start, and the same again after a trip.

The SEPIC rehearsal of 2026-12-23 built "precharge 10 ms, close the bypass, release the converter, ramp up,
and ramp up again after an over-current retry" on a peak-current controller and got only parts of it, with
nothing saying which part was missing:

1. the main switch could not be shut during the precharge, so a few milliamperes kept flowing through the
   precharge resistor and the bypass closed on the difference left (7.85 A at 32 V into a constant-current load);
2. the reference's ramp counted from t = 0, so 10 ms of it had gone by when the converter was released;
3. the bypass was closed by a delay in the controller, and the inrush check only read timetables: the
   review wrote "no switch that changes on a timetable" and "within the allowed range" over a 5.6 A surge.

``describe`` reads the chain back from the checked controller (``closed_loop.Loop``), the one the simulation
runs: for every converter output who releases it, which ramps soften its first start and which of them start
again after a trip, and it flags a link that is missing.  ``contact_times`` works out when the controller's
logic closes each contact, so that the inrush check and the start-up timeline see it.  ``Precharge`` answers
the one question both of them ask of a precharge bypass, whoever closes it: is everything behind the resistor
shut until then?  "Yes" only when it is worked out; the inrush estimate rests on it.

``contact_times`` marches the logic together with the converter's passive circuit, its switches open
(``passive_charge``).  A logic chain that reads only set values and voltages a DC source feeds through resistors
and contacts has a closing time; one that also reads something the converter makes (an output voltage, a
current) or keeps a sampled window has none here, and is reported with the signals it waits for.  Nothing is
guessed.
"""
from __future__ import annotations

import copy
import math
from bisect import bisect_left

from . import inrush
from .passive_charge import Network

STEP_CAP = 200            # the longest step of the march is stop / STEP_CAP ...
STEP_GROW = 1.3           # ... reached from FIRST_STEP by this factor a step
FIRST_STEP = 1e-7         # s
EVENT_TOL = 1e-4          # a logic change is located to this share of its time ...
EVENT_TOL_MIN = 1e-6      # ... and no finer than this (s): the deck's own latches settle in about 1 us
MOVE_MAX = 0.02           # the capacitors move at most this share of the largest one in a step
STEPS_MAX = 20000         # a chain that keeps switching is given up
SAMPLES_MAX = 20000       # controller samples run to see a command before a contact closes
DUTY_MIN = 1e-3           # a duty cycle or phase-shift command up to this never turns the switch on
LATE_RAMP = 0.05          # a ramp may have run this share of its time when the converter is released
MODULATION_NAMES = {"pwm": "PWM", "peak_current": "峰值电流", "hysteresis": "滞环", "phase_shift": "移相", "vco": "调频"}
LOGIC_KINDS = ("hysteresis", "latch", "timer")
MARCHED = (*LOGIC_KINDS, "ratelimit", "hold")      # stateful blocks a variable step can carry


def load(table: dict, base_dir=None):
    """The table's checked controller, or None when it has none or it does not check."""
    from .closed_loop import ClosedLoopError, load_circuit
    from .layout import Layout
    section, sim = table.get("closed_loop"), table.get("simulation")
    if not isinstance(section, dict) or not isinstance(sim, dict):
        return None
    try:
        if "modules" in table:
            from .spice import resolved_layout
            flat = resolved_layout(Layout.from_dict(table))[0]
            sim = flat.extra.get("simulation", sim)
        else:
            flat = Layout.from_dict(table)
        return load_circuit(section, base_dir, sim.get("components") or {}, flat.elements, sim.get("probes") or [])
    except (ClosedLoopError, ValueError, KeyError, TypeError, AttributeError):
        return None


def drives_contacts(table: dict) -> bool:
    """Whether the controller drives a switch directly from a logic level (cheap: no controller is loaded)."""
    section = table.get("closed_loop")
    outs = section.get("outputs") if isinstance(section, dict) else None
    return isinstance(outs, dict) and any(isinstance(c, dict) and c.get("modulation") == "gate" for c in outs.values())


# ---------------------------------------------------------------- when the logic changes
class _Unknown(Exception):
    """A signal the march cannot follow; the text says why."""


class _Network(Network):
    """The converter's passive circuit with its switches open; what a probe on it shows as the logic runs."""

    def __init__(self, table: dict, driven):
        super().__init__(table, driven)
        self.stiff = {s["net"] for s in inrush.stores(table) if s["farad"] == math.inf and not s["ohm"]}
        self.fed = {s["net"] for s in inrush.stores(table) if s["farad"] == math.inf}
        edges = [*inrush._series(table), *_contact_edges(table, driven)]
        while more := {n for e in edges for n in (e["a"], e["b"]) if {e["a"], e["b"]} & self.fed} - self.fed:
            self.fed |= more
        self.trace: list = []           # (t, net voltages) of the march

    def held(self, probe: dict) -> bool:
        """Whether both ends of a voltage probe sit on a DC source or ground: nothing the converter does moves it."""
        fixed = {self.ground} | self.stiff
        return all(self.nets.get(probe.get(k, "")) in fixed for k in ("positive", "negative"))

    def reading(self, probe: dict, v, *, fed: bool = True) -> float:
        """The probe's reading; with ``fed`` only on nets a DC source feeds through resistors and contacts: any
        other capacitor (the output, the bus of a second stage) is where the converter puts it."""
        pins = probe.get("positive", ""), probe.get("negative", "")
        got = self.voltage(v, *pins)
        if got is None or fed and any(self.nets[p] not in self.fed | {self.ground} for p in pins):
            raise _Unknown(probe["name"])
        return got


def _contact_edges(table: dict, ids) -> list[dict]:
    """The driven switches between two nets off ground, as inrush._series lists the timed ones."""
    from .sim_setup import _HIGH_LOW
    _, comps, nets, els, ground = inrush._context(table)
    out = []
    for eid in ids:
        pins = _HIGH_LOW.get((els.get(eid) or {}).get("kind"))
        a, b = (nets.get(f"{eid}.{p}") for p in pins) if pins else (None, None)
        if None not in (a, b) and ground not in (a, b) and a != b:
            out.append({"id": eid, "a": a, "b": b, "ohm": inrush._num(comps.get(eid) or {}, "ron")})
    return out


def contact_times(loop, table: dict) -> dict:
    """When the controller's logic changes: {"contacts": {switch: entry}, "enables": {signal: entry}}, an
    entry being {"signal", "schedule": [(t, on), ...]} from t = 0, or {"signal", "waits_for": [names]} when
    the time depends on something only a run shows.  "charged" lists the measured voltages of a schedule that a
    converter behind the precharge resistor would move.  "network" holds the marched input network."""
    gates = {sw: bid for bid, cfg in loop.outputs.items() if cfg.get("modulation") == "gate" for sw in cfg["switches"]}
    signals = sorted({*gates.values(), *loop.enables.values()})
    if not signals:
        return {"contacts": {}, "enables": {}, "network": None}
    # one signal at a time: a chain that cannot be followed does not hide the others.  The contacts a
    # followed chain closes move the network the next one reads, so they are marched together
    known, blocked = [], {}
    for sig in signals:
        why = _unknowns(loop, table, sig, set(gates))
        if why:
            blocked[sig] = why
        else:
            known.append(sig)
    # a contact nobody can place leaves the network open there: what reads a voltage behind it waits too
    schedules, network = {}, None
    if known:
        try:
            schedules, network = _march(loop, table, known, {sw: sig for sw, sig in gates.items() if sig in known})
        except _Unknown as exc:
            blocked.update({sig: [str(exc)] for sig in known})

    still = _Network(table, set(gates))

    def entry(sig):
        if sig in schedules:
            soft = [loop.inputs[i]["probe"] for i in _steps_for(loop, sig)[1] if "probe" in loop.inputs[i]
                    and not still.held(_probe_of(table, loop.inputs[i]["probe"]))]
            return {"signal": sig, "schedule": schedules[sig], **({"charged": soft} if soft else {})}
        return {"signal": sig, "waits_for": blocked.get(sig, [])}
    return {"contacts": {sw: entry(sig) for sw, sig in gates.items()},
            "enables": {sig: entry(sig) for sig in sorted(set(loop.enables.values()))}, "network": network}


def recorded(times: dict, table: dict, wave) -> dict:
    """The same with the instants a finished run shows: a control probe on the signal of a contact or of an
    enable gives its changes, whatever they waited for.  ``wave`` has ``t`` and ``column(probe name)``."""
    probes = {p.get("signal"): p.get("name") for p in (table.get("simulation") or {}).get("probes") or []
              if isinstance(p, dict) and p.get("kind") == "control"}

    def seen(got):
        try:
            level = wave.column(probes[got["signal"]])
        except Exception:                 # not recorded: what the logic says stands
            return got
        on = bool(len(level)) and level[0] > 0.5
        schedule = [(0.0, on)]
        for t, x in zip(wave.t, level):
            if (x > 0.5) != on:
                on = x > 0.5
                schedule.append((float(t), bool(on)))
        return {"signal": got["signal"], "schedule": schedule, "recorded": True,
                **({"derived": got["schedule"]} if "schedule" in got else {})}
    return {**times, **{k: {name: seen(got) for name, got in times[k].items()} for k in ("contacts", "enables")}}


def _steps_for(loop, sig: str) -> list:
    from .control.codegen import _needed
    need = _needed(loop.plan, [sig])
    return [st for st in loop.plan.steps if st.id in need], [i for i in loop.plan.inputs if i in need]


def _probe_of(table: dict, name: str) -> dict:
    return next((p for p in (table.get("simulation") or {}).get("probes") or []
                 if isinstance(p, dict) and p.get("name") == name), {})


def _unknowns(loop, table: dict, sig: str, contacts: set[str], *, fed: bool = True) -> list[str]:
    """What keeps ``sig`` from being followed: measured signals outside the passive network, and blocks
    that only a sampled run carries.  ``fed``: see _Network.reading."""
    from .control.functions import STATEFUL
    if loop.digital:
        return ["采样控制器（C 代码、digital）"]
    steps, inputs = _steps_for(loop, sig)
    why = []
    for st in steps:
        if st.kind == "fn" and (st.data["fn"] == "c" or st.data["fn"] in STATEFUL and st.data["fn"] not in MARCHED):
            why.append(f"{st.id}（{st.data['fn']}）")
        elif st.delay or st.kind in ("pi", "sos") and _lag(loop, st) is None:
            why.append(f"{st.id} 的调节器")
    network = _Network(table, contacts)
    at_rest = network.at_rest()
    for bid in inputs:
        cfg = loop.inputs[bid]
        if "probe" not in cfg:
            if len(set(cfg.get("values") or [0])) > 1:
                why.append(f"{bid} 的选择按钮")
            continue
        probe = _probe_of(table, cfg["probe"])
        try:
            if probe.get("kind") != "voltage":
                raise _Unknown(cfg["probe"])
            network.reading(probe, at_rest, fed=fed)
        except _Unknown:
            why.append(str(cfg["probe"]))
    return list(dict.fromkeys(why))


def _lag(loop, st) -> tuple[float, float] | None:
    """(gain, rad/s) of a first-order low-pass block, None for any other dynamics."""
    tf = loop.tf.get(st.id)
    if st.kind != "sos" or tf is None or tf.zeros or len(tf.poles) != 1:
        return None
    pole = complex(tf.poles[0])
    if abs(pole.imag) > 1e-9 * abs(pole) or not pole.real < 0:
        return None
    return float(tf.k) / -pole.real, -pole.real


def _march(loop, table: dict, signals: list[str], gates: dict[str, str], *,
           fed: bool = True) -> tuple[dict[str, list], _Network]:
    from .control.codegen import SELECT_THRESHOLD, _clamp, _run
    from .control.functions import step as run_fn
    from .spice import number
    stop = float(number(((table.get("simulation") or {}).get("transient") or {}).get("stop", 0) or 0, "stop"))
    if not stop > 0:
        raise _Unknown("transient.stop 没有写")
    network = _Network(table, set(gates))
    need = {st.id: st for sig in signals for st in _steps_for(loop, sig)[0]}
    steps = [st for st in loop.plan.steps if st.id in need]
    inputs = [i for i in loop.plan.inputs if any(i in _steps_for(loop, sig)[1] for sig in signals)]
    probes = {bid: _probe_of(table, loop.inputs[bid]["probe"]) for bid in inputs if "probe" in loop.inputs[bid]}
    lags = {st.id: _lag(loop, st) for st in steps if st.kind == "sos"}
    timed = sorted({t for _, schedule, _, _ in network.contacts for t, _ in schedule or [] if t > 0})

    def advance(volts, state, t, dt, closed):
        """Everything at t + dt from everything at t: (capacitors, net voltages, state, watched signals)."""
        volts, nets = network.moved(volts, t, dt, closed)
        state = copy.deepcopy(state)
        now = t + dt
        v = {}
        for bid in inputs:
            cfg = loop.inputs[bid]
            if bid in probes:
                x = network.reading(probes[bid], nets, fed=fed)
                if cfg.get("filter"):
                    held = state.setdefault(bid, {"q": 0.0})
                    held["q"] += (x - held["q"]) * (1 - math.exp(-dt / cfg["filter"]))
                    x = held["q"]
            else:
                x = cfg["value"] * (min(now / cfg["ramp"], 1.0) if cfg["ramp"] > 0 and cfg.get("ramp_from") != "enable" else 1.0)
            v[bid] = x
        for st in steps:
            x = [v[s] for s in st.srcs]
            if st.kind == "sos":
                k, w = lags[st.id]
                held = state.setdefault(st.id, {"q": 0.0})
                held["q"] += (k * x[0] - held["q"]) * (1 - math.exp(-dt * w))
                v[st.id] = _clamp(held["q"], st.lo, st.hi)
            elif st.kind == "fn" and st.data["fn"] == "timer":
                held, p = state.setdefault(st.id, {"q": st.data["params"].get("initial", 0.0), "t": 0.0}), st.data["params"]
                level = 1.0 if x[0] > SELECT_THRESHOLD else 0.0
                held["t"] = held["t"] + dt if level != held["q"] else 0.0
                if level != held["q"] and held["t"] >= p["on_delay" if level else "off_delay"] * (1 - 1e-9):
                    held.update(q=level, t=0.0)
                v[st.data["outs"][0]] = held["q"]
            elif st.kind == "fn":
                res = run_fn(st.data["fn"], dict(zip(st.data["names"], x)), st.data.get("params", {}),
                             state.setdefault(st.id, {}), 1 / dt)
                v.update({f"{st.id}.{k}": y for k, y in res.items()})
            else:
                v[st.id] = _run(st, v, state)
        return volts, nets, state, {sig: v[sig] > SELECT_THRESHOLD for sig in signals}

    def levels(state):
        return {sid: st["q"] for sid, st in state.items() if isinstance(st, dict) and "q" in st
                and sid in need and need[sid].kind == "fn" and need[sid].data["fn"] in LOGIC_KINDS}

    volts, state, t, dt = network.volts, {}, 0.0, FIRST_STEP
    was = {sig: False for sig in signals}
    out = {sig: [(0.0, False)] for sig in signals}
    rest = network.at_rest()
    scale = max([abs(float(x)) for x in (*volts, *rest)] or [1.0]) or 1.0
    network.trace = [(0.0, rest)]
    for _ in range(STEPS_MAX):
        if t >= stop * (1 - 1e-12):
            return out, network
        closed = frozenset(sw for sw, sig in gates.items() if was[sig])
        dt = min(dt, stop / STEP_CAP, stop - t, *(x - t for x in timed if x > t + 1e-15))
        new_volts, nets, new_state, now = advance(volts, state, t, dt, closed)
        tol = max(EVENT_TOL * t, EVENT_TOL_MIN)
        changed = now != was or levels(new_state) != {**dict.fromkeys(levels(new_state), 0.0), **levels(state)}
        moved = max((abs(float(a - b)) for a, b in zip(new_volts, volts)), default=0.0)
        if (changed and dt > tol) or (moved > MOVE_MAX * scale and dt > FIRST_STEP):
            dt /= 4
            continue
        volts, state, t = new_volts, new_state, t + dt
        network.trace.append((t, nets))
        for sig in signals:
            if now[sig] != was[sig]:
                out[sig].append((t, now[sig]))
        was = now
        dt = FIRST_STEP if changed else dt * STEP_GROW
    raise _Unknown("逻辑反复动作，时刻太多")


def closes_at(entry: dict | None) -> float | None:
    """The first instant an entry of contact_times turns on, None when it does not or cannot be told."""
    return next((t for t, on in (entry or {}).get("schedule") or [] if on), None)


# ---------------------------------------------------------------- the chain
def _edges(table: dict, contacts: dict) -> list[dict]:
    """inrush._series with the controller's contacts whose instants are known."""
    return inrush._series(table) + [{**e, "schedule": contacts[e["id"]]["schedule"]}
                                    for e in _contact_edges(table, contacts) if "schedule" in contacts[e["id"]]]


def _bypassed(table: dict, edges: list[dict], contact: str, t: float) -> dict | None:
    """What ``contact`` shorts when it closes at t: {"path": [ids], "near": net, "far": net, "volts", "ohm"}, or
    None unless it is a precharge bypass, that is a DC source reaches both of its sides already and the way to the
    far one leads through a resistor the way to the near one does not.  volts / ohm = the source over the closed
    contact and what feeds it: the most that can surge."""
    els = inrush._context(table)[3]
    edge = next((e for e in _contact_edges(table, [contact])), None)
    if edge is None:
        return None
    just = math.nextafter(t, 0.0)
    for s in inrush.stores(table):
        if s["farad"] != math.inf:
            continue
        way = inrush._reach(edges, s["net"], just, skip=contact)
        if edge["a"] not in way or edge["b"] not in way:
            continue
        near, far = sorted((edge["a"], edge["b"]), key=lambda n: way[n][0])
        path = [x for x in way[far][1] if x not in way[near][1]]
        if any((els.get(x) or {}).get("kind") == "R" for x in path):
            return {"path": path, "near": near, "far": far, "volts": abs(s["volts"]),
                    "ohm": way[near][0] + s["ohm"] + edge["ohm"]}
    return None


def _behind(table: dict, edges: list[dict], contact: str, t: float, way: dict) -> set[str]:
    """The parts on the far side of the resistor a contact bypasses: everything joined to its far net, not
    counting ground, the nets on the near side and the bypassed path.  A series contact that has stayed open
    until t passes nothing on but what its body diode does (low side to high side)."""
    nets, ground = table.get("netlist") or {}, inrush._context(table)[4]
    path = {*way["path"], contact}
    rest = [e for e in edges if e["id"] not in path]
    held = {ground} | set(inrush._reach(rest, way["near"], math.nextafter(t, 0.0)))
    els = inrush._context(table)[3]
    shut = {e["id"]: e["b"] if (els[e["id"]].get("opts") or {}).get("diode", True) is not False else None
            for e in rest if e["schedule"] is not None and not any(on and at < t for at, on in e["schedule"])}
    pins: dict[str, set] = {}
    for pin, net in nets.items():
        eid = pin.rsplit(".", 1)[0]
        if eid not in path:
            pins.setdefault(eid, set()).add(net)
    seen, parts, grew = {way["far"]}, set(), True
    while grew:
        grew = False
        for eid, on in pins.items():
            if eid not in parts and on & seen and (eid not in shut or shut[eid] in seen):
                parts.add(eid)
                seen |= on - held
                grew = True
    return parts


def _running_before(loop, bid: str, until: float, network) -> tuple[bool | None, str]:
    """(whether an output with no EN turns its switches on before ``until``, why): None when the program
    cannot tell.  What the controller measures of the input network is what the march found; everything
    the converter makes is still at zero then."""
    from .control.codegen import CodeError, _needed, simulate
    cfg = loop.outputs[bid]
    kind = cfg.get("modulation", "pwm")
    if kind == "peak_current":
        return True, "峰值电流输出在指令压到 0 时也会有很窄的导通"
    if kind == "vco":
        return True, "调频桥臂没有占空比为 0 的状态，一直以半周期导通在开关"
    plan = copy.copy(loop.plan)
    need = _needed(plan, [bid])
    plan.steps = [st for st in plan.steps if st.id in need]
    plan.inputs, plan.outputs, plan.enables = [i for i in plan.inputs if i in need], [bid], {}
    n = math.ceil(until * plan.fs)
    if not 1 <= n <= SAMPLES_MAX or loop.digital:
        return None, "采样点太多，没有推算"
    times = [k / plan.fs for k in range(n)]
    given = {}
    for i in plan.inputs:
        src = loop.inputs[i]
        if "probe" not in src:
            ramp = src.get("ramp") or 0
            given[i] = [src["value"] * (min(t / ramp, 1.0) if ramp else 1.0) for t in times]
            continue
        trace = network.trace if network is not None else []
        try:
            probe = next(p for p in network.probes if p.get("name") == src["probe"] and p.get("kind") == "voltage")
            shown = [network.reading(probe, v, fed=False) for _, v in trace]
            given[i] = [float(x) for x in network.np.interp(times, [row[0] for row in trace], shown)]
        except (StopIteration, AttributeError, _Unknown):
            given[i] = [0.0] * n
    try:
        command = simulate(plan, given or {"": [0.0] * n}, holds={})[bid]
    except (CodeError, ValueError, KeyError, OverflowError, ZeroDivisionError):
        return None, "控制器不能逐拍推算"
    top = max(command, default=0.0)
    if kind == "hysteresis":
        return top > cfg["band"] / 2, f"电流指令在合闸前已经到 {top:.3g} A"
    return top > DUTY_MIN, f"{'移相' if kind == 'phase_shift' else '占空比'}指令在合闸前已经到 {top:.3g}"


def _slack(t: float) -> float:
    """How far a derived instant may lie from the one the simulation has."""
    return t * inrush.DRIVEN_EARLY + inrush.DRIVEN_EARLY_S


class Precharge:
    """Whether what sits behind a precharge resistor is shut until the bypass closes.

    ``rows(contact, t)``: one row for each converter output behind the resistor that ``contact`` shorts at t,
    {"output", "switches", "enable", "running", "why"}.  ``running`` is False only when the output is worked out
    to be shut all the way to t (by its enable, a command at zero or the switches' own start delay), True when it is
    released before, None when neither can be told.  No rows where the whole source voltage could not push more
    than ``threshold`` amperes through the closed contact.  Current drawn through the resistor leaves a voltage
    across it that the passive charge does not know of, and the bypass closes on that voltage: the estimate stands
    only where every row says False.

    An enable that reads what a converter makes (a bus or output voltage) is followed with every switch open:
    until the first of them is released nothing but the passive circuit sets those voltages, so the first release
    found that way is the real one."""

    def __init__(self, table: dict, base_dir=None, *, loop=None, times: dict | None = None):
        self.table = table
        self.loop = loop if loop is not None else load(table, base_dir)
        self.unread = self.loop is None and isinstance(table.get("closed_loop"), dict)
        self.times = times or (contact_times(self.loop, table) if self.loop is not None else
                               {"contacts": {}, "enables": {}, "network": None})
        self._still: dict | None = None
        self._wave = None

    def record(self, wave) -> None:
        self.times, self._wave = recorded(self.times, self.table, wave), wave

    @property
    def contacts(self) -> dict:
        return self.times["contacts"]

    def rows(self, contact: str, t: float, threshold: float) -> list[dict]:
        edges = _edges(self.table, self.contacts)
        way = _bypassed(self.table, edges, contact, t)
        if way is None or way["volts"] <= threshold * way["ohm"]:
            return []
        behind = _behind(self.table, edges, contact, t, way)
        out, driven = [], set()
        outputs = self.loop.outputs if self.loop is not None else {}
        alone = all(behind & {*cfg["switches"], *cfg["complement"]} for cfg in outputs.values()
                    if cfg.get("modulation") != "gate")
        for bid, cfg in outputs.items():
            names = [*cfg["switches"], *cfg["complement"]]
            driven |= set(names)
            if not behind & set(names):
                continue
            running, why = (self._output if cfg.get("modulation") != "gate" else self._contact)(bid, contact, t, alone)
            out.append({"output": bid, "switches": names, "enable": self.loop.enables.get(bid), "running": running, "why": why})
        return out + self._undriven(behind - driven, t)

    def unplaced(self, contact: str) -> list[dict]:
        """rows() for a contact whose closing instant is not known: only outputs with no enable can be told."""
        from .spice import number
        stop = float(number(((self.table.get("simulation") or {}).get("transient") or {}).get("stop", 0) or 0, "stop"))
        edges = _edges(self.table, self.contacts)
        way = _bypassed(self.table, edges, contact, stop)
        behind = _behind(self.table, edges, contact, stop, way) if way else set()
        out = []
        for bid, cfg in self.loop.outputs.items():
            names, kind = [*cfg["switches"], *cfg["complement"]], cfg.get("modulation", "pwm")
            if kind in MODULATION_NAMES and bid not in self.loop.enables and behind & set(names):
                always = kind in ("peak_current", "vco")
                out.append({"output": bid, "switches": names, "enable": None, "running": True if always else None,
                            "why": "" if always else "合闸时刻推算不出来"})
        return out

    def _contact(self, bid: str, contact: str, t: float, alone: bool) -> tuple[bool | None, str]:
        """Another contact behind the resistor, a load switch say: the passive charge counts it from the instant
        it closes, which has to be known."""
        got = next((self.contacts[sw] for sw in self.loop.outputs[bid]["switches"] if sw in self.contacts), {})
        still = self._still_schedules().get(got.get("signal")) if alone and "schedule" not in got else None
        if "schedule" in got or still is not None and not any(on and x < t for x, on in still):
            return False, ""
        return None, f"合上的时刻要看 {'、'.join(got.get('waits_for', [])) or '仿真'}，它后面的电路取不取电不知道"

    def _undriven(self, behind: set[str], t: float) -> list[dict]:
        """The PWM switches no loop drives: they run at their own duty from their own delay."""
        from .spice import PWM_SWITCHES, SpiceError, switch_state
        _, comps, _, els, _ = inrush._context(self.table)
        found = []
        for eid in sorted(behind):
            cfg = comps.get(eid)
            if (els.get(eid) or {}).get("kind") not in PWM_SWITCHES or not isinstance(cfg, dict):
                continue
            try:
                if switch_state(cfg, eid) is not None:
                    continue
            except SpiceError:
                pass
            found.append((eid, inrush._num(cfg, "delay")))
        if not found:
            return []
        if self.unread:
            return [{"output": None, "switches": [x for x, _ in found], "enable": None, "running": None,
                     "why": "控制器没有读出来"}]
        early = [(x, at) for x, at in found if at < t]
        return [{"output": None, "switches": [x for x, _ in early], "enable": None, "running": True,
                 "why": f"固定占空比，从 {_s(min(at for _, at in early))} 起就在开关"}] if early else []

    def _output(self, bid: str, contact: str, t: float, alone: bool) -> tuple[bool | None, str]:
        kind = self.loop.outputs[bid].get("modulation", "pwm")
        en = self.loop.enables.get(bid)
        if kind not in MODULATION_NAMES:
            return None, f"{kind} 调制没有使能"
        cfg, comps = self.loop.outputs[bid], inrush._context(self.table)[1]
        # a switched gate waits for its own start delay (closed_loop.gate_start); an averaged leg does not have one
        start = 0.0 if cfg["model"] == "average" else min(
            inrush._num(comps.get(sw) or {}, "delay") for sw in [*cfg["switches"], *cfg["complement"]])
        if start >= t:
            return False, ""
        if en is None:
            network = self.times.get("network")
            if network is None:
                try:
                    network = self.times["network"] = _march(self.loop, self.table, [], {})[1]
                except _Unknown as exc:
                    return None, str(exc)
            return _running_before(self.loop, bid, t, network)
        shut, got = self.contacts.get(contact, {}), self.times["enables"].get(en, {})
        at, schedule = t, got.get("schedule")
        read = [bool(x.get("recorded")) and x.get("signal") != other.get("signal") for x, other in ((got, shut), (shut, got))]
        # a sample interval may hold release and closing in either order: where the record agrees with the logic, the
        # logic's instants are compared
        holds = bool(got.get("recorded")) and self._agrees(got)
        if shut.get("recorded"):
            placed = min((x for x, on in shut.get("derived", []) if on), key=lambda x: abs(x - t), default=None)
            agrees = placed is not None and abs(placed - t) <= _slack(t) + self._interval(t)
            if not agrees and not got.get("recorded"):
                return None, f"{en} 的放行时刻没有录下来，{contact} 实际合上的时刻和按控制逻辑推算的对不上"
            holds = holds and agrees
            if holds or not got.get("recorded"):
                at, read[1] = placed, False
        if holds:
            schedule, read[0] = got["derived"], False
        if schedule is None and alone:
            schedule = self._still_schedules().get(en)
        if schedule is None:
            return None, f"{en} 的放行时刻要看 {'、'.join(got.get('waits_for', [])) or '仿真'}"
        # a change seen in a record happened within the sample interval before it
        early, late = (self._interval if on else lambda x: 0.0 for on in read)
        slack = late(at) + (0.0 if all(x.get("recorded") for x in (got, shut)) and any(read) else _slack(at))
        past = [(x, level) for x, level in schedule if x - early(x) < at]
        on = [x for x, level in past if level]
        if not on:
            return False, ""
        if past[-1][1]:
            if on[-1] >= at - slack and len(on) == 1:
                return None, f"{en} 放行和 {contact} 合上只差不到 {max(slack, early(on[-1])) * 1e6:.2g} µs，先后分不清"
            return True, f"{en} 在 {_s(max(on[-1], start))} 就放行，{contact} 到 {_s(at)} 才合"
        return None, f"{en} 在 {_s(on[-1])} 放行过，后来又封锁，变换器已经动过电容电压"

    def _agrees(self, got: dict) -> bool:
        """Whether a recorded signal changed where the logic puts it, to a sample interval."""
        made, seen = got.get("derived", []), got["schedule"]
        made = [x for x in made if x[0] <= float(self._wave.t[-1])]
        return bool(made) and len(made) == len(seen) and all(
            a[1] == b[1] and abs(a[0] - b[0]) <= _slack(b[0]) + self._interval(b[0]) for a, b in zip(made, seen))

    def _interval(self, t: float) -> float:
        """The recorded run's sample interval just before t."""
        i = bisect_left(self._wave.t, t) if self._wave is not None else 0
        return float(t - self._wave.t[i - 1]) if i else 0.0

    def _still_schedules(self) -> dict:
        """Every enable's changes with all converters shut, also those that read a voltage behind the diodes."""
        if self._still is None:
            loop, table = self.loop, self.table
            gates = {sw: bid for bid, cfg in loop.outputs.items() if cfg.get("modulation") == "gate" for sw in cfg["switches"]}
            known = [sig for sig in sorted({*gates.values(), *loop.enables.values()})
                     if not _unknowns(loop, table, sig, set(gates), fed=False)]
            try:
                self._still = _march(loop, table, known, {sw: sig for sw, sig in gates.items() if sig in known},
                                     fed=False)[0]
            except _Unknown:
                self._still = {}
        return self._still


def _soft_starts(loop, out: str, ends: dict) -> list[dict]:
    """The ramps upstream of one output: fixed references with a ramp and rate limiters."""
    from .closed_loop import hold_terms, restart_ramped
    holds = hold_terms(loop)
    prot = loop.protection or {}
    soft = restart_ramped(loop.plan, prot) if prot.get("restart") else set()
    params = {st.id: st.data["params"] for st in loop.plan.steps if st.kind == "fn" and st.data.get("fn") == "ratelimit"}
    rows = []
    for name, (found, _bad) in ends.items():
        if out not in found:
            continue
        # what restarts it: an EN it follows, a latch that sends it back
        ways = [w for w in holds.get(name, []) if w[1] is None or w[1] == loop.enables.get(out)]
        by_latch = bool(ways) and all(cover for cover, _ in ways)
        if name in params:
            rows.append({"name": name, "kind": "ratelimit", "restarts_on_enable": any(en for _, en in ways),
                         "restarts_after_trip": by_latch})
            continue
        cfg = loop.inputs[name]
        ramp, again = cfg.get("ramp", 0), name in soft
        if ramp > 0 or again:
            follows = cfg.get("ramp_from") == "enable"
            rows.append({"name": name, "kind": "reference", "value": cfg["value"], "ramp_s": ramp or None,
                         "restarts_on_enable": follows, "restarts_after_trip": again or (follows and by_latch),
                         **({"restart_ramp_s": prot["restart"]} if again else {})})
    return rows


def _rest_frequency(loop, out: str) -> float | None:
    """The command a VCO output starts from when its controller has just been cleared, in Hz."""
    from .control.codegen import CodeError, _needed, simulate
    st = next((s for s in loop.plan.steps if s.kind == "fn" and out in s.data["outs"]), None)
    sig = dict(zip(st.data["names"], st.srcs))["d"] if st is not None and st.data["fn"] == "enable" else out
    plan = copy.copy(loop.plan)
    need = _needed(plan, [sig])
    plan.steps = [s for s in plan.steps if s.id in need]
    plan.inputs, plan.outputs, plan.enables = [i for i in plan.inputs if i in need], [sig], {}
    at_rest = {i: [0.0 if "probe" in loop.inputs[i] or loop.inputs[i].get("ramp") else loop.inputs[i]["value"]]
               for i in plan.inputs}
    if sig in plan.inputs:
        return at_rest[sig][0]
    try:
        return simulate(plan, at_rest or {"": [0.0]}, holds={})[sig][0]
    except (CodeError, ValueError, KeyError):
        return None


def _s(seconds: float) -> str:
    return f"{seconds * 1e3:.4g} ms"


def describe(loop, table: dict, times: dict | None = None) -> dict:
    """{"outputs", "contacts", "unblocked", "facts", "flags"}: the start chain the simulation runs, in fields
    and in words; ``flags`` are the links that are missing, each with what to write."""
    from .closed_loop import followed_ramps
    from .control.codegen import downstream
    times = contact_times(loop, table) if times is None else times
    contacts, enables = times["contacts"], times["enables"]
    facts, flags, outputs = [], [], []
    for sw, got in contacts.items():
        if "schedule" not in got:
            facts.append(f"{sw}：由控制器的 {got['signal']} 合上，时刻要看 {'、'.join(got['waits_for'])}，这里算不出来，以仿真为准")
        elif len(got["schedule"]) == 1:
            facts.append(f"{sw}：由控制器的 {got['signal']} 合上，按控制逻辑推算这段仿真里一直不合")
        else:
            facts.append(f"{sw}：由控制器的 {got['signal']} 驱动，按控制逻辑推算 " + "，".join(
                f"{_s(t)} {'合' if on else '断'}" for t, on in got["schedule"][1:7])
                + ("……" if len(got["schedule"]) > 7 else ""))
    chain = Precharge(table, loop=loop, times=times)
    timed = {e["id"]: next(t for t, on in e["schedule"] if on and t > 0) for e in inrush._series(table)
             if e["schedule"] and any(on and t > 0 for t, on in e["schedule"])}
    closings = {**timed, **{sw: closes_at(got) for sw, got in contacts.items() if "schedule" in got}}
    before = {sw: chain.rows(sw, shut, inrush.allowed(table)[1]) for sw, shut in closings.items() if shut}
    before.update({sw: chain.unplaced(sw) for sw, got in contacts.items() if "schedule" not in got})
    able = followed_ramps(loop)
    converters = {bid: cfg for bid, cfg in loop.outputs.items() if cfg.get("modulation", "pwm") in MODULATION_NAMES}
    starts = [bid for bid, cfg in loop.inputs.items() if "probe" not in cfg] + [
        st.id for st in loop.plan.steps if st.kind == "fn" and st.data.get("fn") == "ratelimit"]
    ends = downstream(loop.plan, list(loop.outputs), loop.enables.values(), starts=starts)
    for bid, cfg in converters.items():
        names = "、".join([*cfg["switches"], *cfg["complement"]])
        kind = MODULATION_NAMES[cfg.get("modulation", "pwm")]
        en = loop.enables.get(bid)
        when = closes_at(enables.get(en)) if en else None
        ramps = _soft_starts(loop, bid, ends)
        latches = [p for p in loop.latches() if bid in p["outputs"]]
        clears = [p["name"] or "protection" for p in latches if p["retry"] or p["press"]]
        outputs.append({"output": bid, "switches": [*cfg["switches"], *cfg["complement"]],
                        "modulation": cfg.get("modulation", "pwm"), "enable": en,
                        **({"enabled_at_s": when} if when is not None else {}),
                        "soft_start": ramps, "latches": [p["name"] or "protection" for p in latches]})
        waits = (enables.get(en) or {}).get("waits_for") if en else None
        said = [f"由 {en} 放行" + (f"（按控制逻辑推算 {_s(when)}）" if when is not None else
                                 f"（时刻要看 {'、'.join(waits)}，以仿真为准）" if waits else "（按控制逻辑推算这段仿真里一直没有放行）")
                if en else "没有使能，从 t = 0 起就随指令动作"]
        for r in ramps:
            if r["kind"] == "ratelimit":
                said.append(f"{r['name']} 限速" + ("，每次放行都从初值重走" if r["restarts_on_enable"] else "，从 t = 0 起走"))
            elif r["ramp_s"]:
                said.append(f"给定 {r['name']} 用 {_s(r['ramp_s'])} 爬升，" + ("从放行那一刻算起" if r["restarts_on_enable"] else "从 t = 0 算起"))
        if not any(r["kind"] == "ratelimit" or r["ramp_s"] for r in ramps):
            said.append("给定没有斜坡")
        if clears:
            again = [f"{r['name']} 回到初值按限速器自己的速率重走" if r["kind"] == "ratelimit" else
                     f"{r['name']} 用 {_s(r.get('restart_ramp_s') or r['ramp_s'])} 重新爬升" for r in ramps if r["restarts_after_trip"]]
            said.append(f"保护 {'、'.join(clears)} 解除后" + (f" {'、'.join(again)}" if again else "给定一步到位"))
        facts.append(f"{names}（{kind}）：" + "；".join(said))

        # ---- links that are missing
        for sw, rows in before.items():
            row, shut = next((x for x in rows if x["output"] == bid), None), closings.get(sw)
            if row is None:
                continue
            if row["running"] and en:
                flags.append(f"{row['why']}旁路预充电阻：{names} 先经预充电阻取电，{sw} 合上时压差还在，会有冲击。"
                             + (f"使能改用 {sw} 合上之后的逻辑量" if sw in contacts else f"使能再加延时，等 {sw} 合上之后才放行"))
            elif row["running"]:
                flags.append(f"{sw} 旁路预充电阻{f'（约 {_s(shut)}）' if shut else ''}之前 {names} 没有封锁"
                             + (f"：{row['why']}" if row["why"] else "") +
                             f"，预充电阻上一直有电流，压差降不到零，{sw} 合上时会有冲击。给这个环写 output.enable，"
                             f"用 {sw} 合上之后再延时一点的逻辑量放行")
            elif row["running"] is None:
                facts.append(f"{sw} 合上之前 {names} 有没有封锁确认不了（{row['why']}），请看仿真波形")
            elif en and shut and when == shut:
                facts.append(f"{names} 和 {sw} 在同一时刻动作：仿真里压差已经放完，实际接触器的触点会晚几毫秒才合，"
                             "这段时间变换器仍经预充电阻取电；放行再延时一点更稳妥")
        for r in ramps:
            if not (en and r["kind"] == "reference" and r["ramp_s"]) or r["restarts_on_enable"]:
                continue
            if when is not None and when <= LATE_RAMP * r["ramp_s"]:
                continue                        # released as the ramp sets off
            got = f"，放行时已经走到 {r['value'] * min(when / r['ramp_s'], 1):.4g}" if when else ""
            flags.append(f"给定 {r['name']} 的斜坡从 t = 0 就开始走{got}，不等 {en} 放行，掉电后重新放行也不重走。" + (
                f"在 closed_loop.inputs.{r['name']} 写 \"ramp_from\": \"enable\"（重新调用 add_control_loop 会自动写上）"
                if r["name"] in able else "这个给定还通到没有使能的输出，斜坡没有唯一的放行时刻：给那些输出也写使能，"
                                          "或让各输出用各自的给定"))
        soft = [r for r in ramps if r["kind"] == "ratelimit" or r["ramp_s"]]
        if clears and soft and not any(r["restarts_after_trip"] for r in ramps):
            flags.append(f"{names}：首次启动有软启动（{'、'.join(r['name'] for r in soft)}），保护 {'、'.join(clears)} 解除后却没有，"
                         "给定一步到位，冲击可能比首次启动大，也可能再次动作。给保护写 restart_ramp（秒）")
        if cfg.get("modulation") == "vco" and (en or clears):
            hz = _rest_frequency(loop, bid)
            lo, hi = cfg["frequency_min"], cfg["frequency_max"]
            if hz is not None and hz <= lo * 1.001:
                flags.append(f"{names}：每次重新放行时环的输出从 0 起，频率落在下限 {lo:g} Hz；谐振变换器通常频率越低增益越高，"
                             "等于没有软启动。在 signals 里加一条从上限往下走的频率斜坡 "
                             f"{{\"name\": \"fss\", \"kind\": \"ratelimit\", \"input\": {lo:g}, \"initial\": {hi:g}, \"rise\": 1e9, "
                             f"\"fall\": {hi - lo:g} ÷ 软启动秒数}}，环的输出和它取大再送调频：{{\"select\": \"max\", \"of\": [环名, \"fss\"], …}}")
    for sw, rows in before.items():
        for row in rows:
            if row["output"] is None and row["running"]:
                flags.append(f"{sw} 旁路预充电阻（{_s(closings[sw])}）之前 {'、'.join(row['switches'])} 没有封锁：{row['why']}，"
                             f"{sw} 合上时会有冲击。把它们的 delay 放到 {sw} 合上之后，或改由控制器放行")
            elif row["running"] is None and loop.outputs.get(row["output"], {}).get("modulation") == "gate":
                facts.append(f"{sw} 旁路预充电阻后面的 {'、'.join(row['switches'])} {row['why']}")
    unblocked = {sw: left for sw, rows in before.items() if (left := [r for r in rows if r["running"] is not False])}
    return {"outputs": outputs, "contacts": contacts, "unblocked": unblocked, "facts": facts,
            "flags": list(dict.fromkeys(flags))}


def of_table(table: dict, base_dir=None) -> dict | None:
    """describe() of a circuit table; None without a controller that loads."""
    loop = load(table, base_dir)
    return describe(loop, table) if loop is not None else None
