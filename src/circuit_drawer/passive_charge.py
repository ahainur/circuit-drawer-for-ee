"""Node voltages of a converter whose switches are all still off: what a precharge resistor charges, and how far.

A precharge bypass closes on the voltage left across its resistor.  Counting the input capacitor alone put that
at 4 uV after 3.5 ms in the SEPIC rehearsal (10 ohm x 22 uF); the run had 0.545 V and 28.6 A, because the same
resistor also charges the coupling capacitor and the damping branch through the coils (79 uF).  So everything
passive is marched together with the converter's switches open:

1. resistors, capacitors with their ESR, contacts (a switch on a timetable, or one the controller closes);
2. coils as their winding resistance: a coil only delays the charge by L/R, microseconds against milliseconds;
3. diodes, and the body diodes of open switches, as ideal one-way resistances (no forward drop);
4. a constant-current load follows its ``vmin`` (the electronic load's current fades below it).

Transformers and machines carry nothing here: with every bridge switch open no steady current enters them.  A
source that moves (an AC input, a step) is not followed, and neither is any net joined to it."""
from __future__ import annotations

from .inrush import _context, _num
from .sim_setup import _HIGH_LOW
from .spice import SpiceError, switch_state

OHM_MIN = 1e-3        # ohm: a coil, diode or contact given no resistance; far below any precharge resistor
SOURCE_OHM = 1e-4     # ohm: a source's own resistance when none is given
LEAK = 1e-12          # of the largest conductance, from every net to ground: a floating one has a voltage too
SWAPS_MAX = 40        # rounds of settling which diodes conduct in one step
FIRST_STEP = 1e-7     # s
STEP_GROW = 1.3       # steps grow by this factor from FIRST_STEP ...
STEP_SHARE = 0.02     # ... up to this share of the time marched so far ...
MOVE_MAX = 0.02       # ... while no capacitor moves by more than this share of the largest voltage in one
STEPS_MAX = 20000
AT_REST, FOREVER = 1e-9, 1e12     # s: steps that leave the capacitors where they are, and at their steady state


class Network:
    """The passive circuit of a table; ``driven`` are the switches whose state the caller gives at each step."""

    def __init__(self, table: dict, driven=()):
        import numpy as np
        self.np = np
        sim, comps, nets, els, self.ground = _context(table)
        self.nets = nets
        self.probes = [p for p in sim.get("probes") or [] if isinstance(p, dict)]
        self.at = {n: i for i, n in enumerate(sorted({n for n in nets.values() if n != self.ground}, key=str))}
        fixed, caps, sources, diodes, loads, self.contacts = [], [], [], [], [], []
        moving, ties = set(), []
        for eid, x in els.items():
            kind = x.get("kind")
            cfg = comps.get(eid) if isinstance(comps.get(eid), dict) else {}
            on = {net for pin, net in nets.items() if pin.rsplit(".", 1)[0] == eid}
            if len(on) < 2:
                continue
            ties.append(on - {self.ground})
            a, b = (nets.get(f"{eid}.{p}") for p in _HIGH_LOW.get(kind, ("a", "b")))
            if kind == "vac" or kind == "V" and (cfg.get("wave") or cfg.get("contact") or "dc" not in cfg):
                moving |= on - {self.ground}
            elif None in (a, b):
                continue
            elif kind == "R":
                fixed.append((a, b, 1 / max(_num(cfg, "value"), OHM_MIN)))
            elif kind == "L":
                fixed.append((a, b, 1 / max(_num(cfg, "series_resistance"), OHM_MIN)))
            elif kind == "C" and _num(cfg, "value") > 0:
                caps.append((a, b, _num(cfg, "value"), _num(cfg, "series_resistance"), _num(cfg, "initial")))
            elif kind == "V":
                sources.append((b, a, 1 / max(_num(cfg, "series_resistance"), SOURCE_OHM), _num(cfg, "dc")))
            elif kind == "D":
                diodes.append((a, b, 1 / max(_num(cfg, "rs"), OHM_MIN)))
            elif kind == "I" and not any(cfg.get(k) for k in ("pv_voc", "pv_isc")):
                wave = cfg.get("wave") if isinstance(cfg.get("wave"), dict) else {}
                loads.append((a, b, _num(wave, "initial", _num(cfg, "dc")), _num(cfg, "vmin")))
            elif kind in _HIGH_LOW:
                if (x.get("opts") or {}).get("diode", True) is not False:
                    diodes.append((b, a, 1 / OHM_MIN))
                try:
                    schedule = switch_state(cfg, eid)
                except SpiceError:
                    schedule = None
                if eid in driven or schedule:
                    self.contacts.append((eid, None if eid in driven else schedule, self._row(a, b),
                                          1 / max(_num(cfg, "ron"), OHM_MIN)))
        while more := {n for tie in ties for n in tie if tie & moving} - moving:
            moving |= more
        self.unknown = moving

        def rows(parts):
            return np.array([self._row(p[0], p[1]) for p in parts]).reshape(len(parts), len(self.at))

        def column(parts, k):
            return np.array([p[k] for p in parts], dtype=float)
        self.cap, self.farad, self.esr = rows(caps), column(caps, 2), column(caps, 3)
        self.volts = column(caps, 4)               # the capacitors at t = 0
        self.diode, self.diode_g = rows(diodes), column(diodes, 2)
        self.load, self.amps, self.vmin = rows(loads), column(loads, 2), column(loads, 3)
        fix, g, src, y = rows(fixed), column(fixed, 2), rows(sources), column(sources, 2)
        self.base = (fix.T * g) @ fix + (src.T * y) @ src
        self.drive = src.T @ (y * column(sources, 3))

    def _row(self, a, b):
        row = self.np.zeros(len(self.at))
        for net, sign in ((a, 1.0), (b, -1.0)):
            if net in self.at:
                row[self.at[net]] += sign
        return row

    def _step(self, volts, t: float, dt: float, closed):
        """(capacitor voltages, net voltages) after one backward Euler step."""
        np = self.np
        y = 1 / (self.esr + dt / self.farad)
        g = self.base + (self.cap.T * y) @ self.cap
        for eid, schedule, row, s in self.contacts:
            if eid in closed if schedule is None else [level for at, level in schedule if at <= t][-1] > 0.5:
                g = g + s * np.outer(row, row)
        rhs = self.drive + self.cap.T @ (y * volts)
        on, full = np.zeros(len(self.diode), bool), np.ones(len(self.load), bool)
        some = ~full                                    # loads between 0 V and their vmin; none below 0 V
        for _ in range(SWAPS_MAX):
            fading = np.divide(self.amps, self.vmin, out=np.zeros(len(full)), where=some)
            m = g + (self.diode.T * (self.diode_g * on)) @ self.diode + (self.load.T * fading) @ self.load
            m += np.eye(len(m)) * LEAK * max(np.diag(m).max(initial=0.0), 1.0)
            v = np.linalg.solve(m, rhs - self.load.T @ (self.amps * full))
            across = self.load @ v
            state = self.diode @ v > 0, (self.vmin <= 0) | (across >= self.vmin), (across > 0) & (across < self.vmin)
            if all(np.array_equal(x, y) for x, y in zip(state, (on, full, some))):
                break
            on, full, some = state
        return volts + (self.cap @ v - volts) * y * dt / self.farad, v

    def at_rest(self):
        """The net voltages at t = 0, the capacitors at their initial voltages and the driven contacts open."""
        return self._step(self.volts, 0.0, AT_REST, frozenset())[1]

    def moved(self, volts, t: float, dt: float, closed=frozenset()):
        """(capacitor voltages, net voltages) dt after t, ``closed`` being the driven contacts that conduct.
        Two half steps against a whole one cancel backward Euler's first-order error: over a dozen time
        constants that error alone made the voltage left half again too large."""
        whole, v_whole = self._step(volts, t, dt, closed)
        half, _ = self._step(volts, t, dt / 2, closed)
        ends, v = self._step(half, t, dt / 2, closed)
        return 2 * ends - whole, 2 * v - v_whole

    def voltage(self, v, plus: str, minus: str) -> float | None:
        """The voltage between two pins from a step's net voltages; None where a moving source reaches."""
        out = 0.0
        for pin, sign in ((plus, 1.0), (minus, -1.0)):
            net = self.nets.get(pin)
            if net == self.ground:
                continue
            if net not in self.at or net in self.unknown:
                return None
            out += sign * float(v[self.at[net]])
        return out


def before(table: dict, schedules: dict[str, list], instants) -> dict[float, tuple]:
    """{t: (net voltages, rates in V/s, where they are heading)} just before each of ``instants``, every one
    as {net: number}; ``schedules`` = {contact: [(t, on)]} for the contacts the controller closes."""
    net = Network(table, set(schedules))
    np = net.np
    scale = max([abs(float(x)) for x in (*net.volts, *_levels(table))] or [1.0]) or 1.0
    wanted = sorted({t for t in instants if t > 0})
    edges = sorted({t for rows in schedules.values() for t, _ in rows} |
                   {t for _, rows, _, _ in net.contacts for t, _ in rows or []} | set(wanted))
    volts, t, dt, out = net.volts, 0.0, FIRST_STEP, {}
    v = net.at_rest()
    for _ in range(STEPS_MAX):
        if not wanted:
            break
        closed = frozenset(sw for sw, rows in schedules.items() if [on for at, on in rows if at <= t][-1])
        stop = next(x for x in edges if x > t)
        step = min(dt, stop - t)
        new, now = net.moved(volts, t, step, closed)
        if np.max(np.abs(new - volts), initial=0.0) > MOVE_MAX * scale and step > FIRST_STEP:
            dt = step / 4
            continue
        rate, v, volts = (now - v) / step, now, new
        t = stop if step == stop - t else t + step
        if t == wanted[0]:
            ends = net._step(volts, t - step, FOREVER, closed)[1]
            known = {n: i for n, i in net.at.items() if n not in net.unknown}
            out[t] = tuple({n: float(x[i]) for n, i in known.items()} for x in (v, rate, ends))
            wanted.pop(0)
        dt = FIRST_STEP if t == stop else min(step * STEP_GROW, max(STEP_SHARE * t, FIRST_STEP))
    return out


def _levels(table: dict) -> list[float]:
    sim, comps, _nets, els, _ground = _context(table)
    return [_num(comps.get(eid) or {}, "dc") for eid, x in els.items() if x.get("kind") == "V"]
