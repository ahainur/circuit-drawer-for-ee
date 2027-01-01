"""Function blocks: nonlinear blocks with several inputs and outputs.

A drawn block becomes one with an entry in the table's ``functions`` section::

    "functions": {
      "park": {"fn": "park",
               "in":  {"alpha": "e+0.25", "beta": "e-0.25", "theta": "s"},
               "out": {"d": "w+0.25", "q": "w-0.25"}}
    }

``in`` and ``out`` name the port each signal uses: a side (``w``, ``e``, ``n``,
``s``) and, when several lines share a side, the offset the lines are drawn
at (``"e+0.25"``), exactly as the links write it.  Every other block reads one
output of a function block by the line it draws from that port; inside the
code and simulations that signal is called ``<block>.<output>``.

These blocks are for code generation and closed-loop simulation; the linear
loop analysis cannot pass through them (Park needs the angle, SVPWM is not
linear).  Generated C uses floating point for them.

Conventions (amplitude invariant):
  clarke   alpha = (2a - b - c)/3, beta = (b - c)/sqrt(3); with only a and b
           given the phases are taken to sum to zero (c = -a - b)
  iclarke  a = alpha, b = -alpha/2 + sqrt(3)/2 beta, c = -alpha/2 - sqrt(3)/2 beta
  park     d = alpha cos(theta) + beta sin(theta), q = -alpha sin(theta) + beta cos(theta)
  ipark    alpha = d cos(theta) - q sin(theta), beta = d sin(theta) + q cos(theta)
  svpwm    phase references from iclarke, with the min-max zero sequence
           added (the carrier-based equivalent of space vector modulation):
           da = 0.5 + (va - (max + min)/2) / vdc, limited to 0..1; likewise db, dc
  npc_pwm  a three-level leg (NPC or T-type) per phase, phase-disposition carriers:
           the same min-max zero sequence plus ``offset`` (volts, optional: the
           neutral-point balance), m_a = 2 (va - (max + min)/2 + offset) / vdc in
           -1..1; a1 = m_a limited to 0..1 drives the outer upper switch (its
           complement the inner lower), a2 = m_a + 1 limited to 0..1 the inner
           upper (complement the outer lower): above zero the leg switches between
           P and O, below between O and N; likewise b1, b2, c1, c2
  wrap     y = x - 2 pi floor(x / 2 pi), an angle kept in [0, 2 pi)
  power    instantaneous active and reactive power from the alpha beta voltage and
           current: p = gain (v_alpha i_alpha + v_beta i_beta),
           q = gain (v_beta i_alpha - v_alpha i_beta); gain 1.5 for three phases
           (amplitude-invariant Clarke), 0.5 for one phase with a SOGI's quadrature pair
  min      y = min(a, b): the smaller command wins, e.g. a charge-current
           limit or a capacitor-voltage (CV) loop against the bus-voltage loop
  max      y = max(a, b): the larger command wins

Logic blocks: their outputs are 0 or 1, and an input counts as 1 above
LOGIC_THRESHOLD (0.5).  Thresholds and delays are the entry's ``params``::

    "lost": {"fn": "hysteresis", "in": {"x": "w"}, "out": {"y": "e"},
             "params": {"on": 10.0, "off": 11.0}}

  compare     y = 1 while a > b, else 0
  hysteresis  a comparator with a dead band.  on > off: y turns 1 once x rises
              above on and back to 0 once it falls below off (over-voltage);
              on < off: y turns 1 once x falls below on and back to 0 once it
              rises above off (under-voltage, input lost).  initial: y at t = 0
  timer       y follows x (as 0 / 1) only after x has stayed at its new level
              for on_delay (x went to 1) or off_delay (x went to 0) seconds;
              a shorter pulse is ignored.  initial: y at t = 0
  latch       set-reset latch, reset wins: q = 1 after s, 0 after r (without r it
              stays set).  initial
  and / or    y = 1 when all / any of a, b (c, d optional) are 1
  not         y = 1 - x as logic
  select      y = a while s is 1, else b: a signal-driven two-way switch, e.g. a
              reference that moves to another value when the input is lost

hysteresis, timer and latch hold a state: in the continuous ngspice model the
state sits on a 1 F capacitor that settles towards its new value within a few
microseconds (closed_loop.LATCH_TAU, the protection latch's form), in C and the Python reference
it is updated once per sample (the timer counts whole samples).

Signal blocks (math, shaping, sources):

  abs, sqrt, square, sin, cos, sign   y = f(x); sqrt reads a negative x as 0,
              sign is -1, 0 or 1
  atan2       theta = atan2(y, x) in (-pi, pi], the angle of the vector (x, y)
  deadzone    y = 0 while lower <= x <= upper, x - upper above, x - lower below
              (params lower < upper)
  ratelimit   y follows x, rising at most ``rise`` and falling at most ``fall``
              per second (a soft-start ramp of a reference); initial: y at t = 0
  hold        track and hold: y = x while ``track`` is 1, y keeps its last value
              while it is 0; initial: y at t = 0
  sinewave    y = offset + amplitude sin(2 pi (frequency t + phase / 360)), phase
              in degrees: a reference generator with no input
  trianglewave the same with a triangle of the same phase: 0 at phase 0, rising
              to +amplitude at a quarter period
  delay       y = x delayed by ``time`` s (a transport delay); initial: x before t = 0
  average     moving average of x over the last ``window`` s; initial: x before t = 0
  rms         moving rms of x over the last ``window`` s; initial: x before t = 0
  sample      zero-order hold: y = x taken once every 1/``frequency`` s (at t = 1/frequency,
              2/frequency, ...) and held until the next; initial: y before the first
  peak        the largest x of the last complete window, refreshed once every ``window``
              s (one line period for a peak reading); initial: y until the first
              window ends; window >= PEAK_MIN_WINDOW

ratelimit and hold settle like the logic states in ngspice (LATCH_TAU), on a 1 uF capacitor
(SIGNAL_CAP) because their values can be large;
the sources read ngspice's time; C and the Python reference step them once a
sample (a source keeps its phase in cycles, 0 <= p < 1, as a double).

  sogi        second-order generalised integrator (a quadrature signal generator), two
              outputs: alpha = k w s / (s^2 + k w s + w^2) x is x's component at
              ``frequency`` in phase with it, beta = k w^2 / (s^2 + k w s + w^2) x the same
              90 degrees behind (w = 2 pi frequency, k default sqrt 2): the front end of a
              single-phase PLL.  States alpha and beta: de/dt-form
              d alpha/dt = w (k (x - alpha) - beta), d beta/dt = w alpha; in ngspice two
              SIGNAL_CAP capacitors, in C and the Python reference the trapezoidal (Tustin)
              update of that linear system, which keeps x of the last sample (u)

delay, average and rms keep the last N = round(window x fs) samples in a ring buffer in C
and the Python reference (average and rms with a running double sum); in ngspice they are a
lossless transmission line of delay T, matched at its far end so nothing reflects: the delay
carries x - initial, average and rms carry the integral J of x - initial (of x^2 - initial^2)
and read initial + (J(t) - J(t - T))/T, so a rounding error only lasts one window.  peak
keeps the running maximum m and the output q: in C each sample, in ngspice q copies m during
the first PEAK_GATE of each window and m restarts from x during the next PEAK_GATE (two
PULSE sources mark them, so the time step lands on them).
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

SQ3 = math.sqrt(3.0)
TWO_PI = 2 * math.pi
KEYS = ("fn", "in", "out", "c", "params", "note")
PORT = re.compile(r"^([nsew])([+-]\d+(?:\.\d+)?)?$")
OFFSET_TOL = 1e-6
LOGIC_THRESHOLD = 0.5      # a logic input above this counts as 1
# ngspice: a compare is a tanh step this wide in its inputs' own unit, not a jump.  A jump at a threshold
# the input crosses mid-run is a discontinuity the solver cannot step over: the generic-block totem-pole
# slow leg (compare v_s against +-2 V straight onto a switch) stopped at the dead band's end with
# "timestep too small" (12-11).  A hundred times ngspice's default node tolerance (vntol 1 uV), so the
# iterations near the threshold settle, and far finer than any threshold a controller resolves; the
# generated C code and the exports keep the hard compare
COMPARE_WIDTH = 1e-4
TIMER_DISCHARGE = 1e7      # 1/s: a continuous timer empties within a microsecond once its input agrees
SIGNAL_CAP = 1e-6         # F: a ratelimit or hold state in ngspice (see spice_state_lines)
LINE_Z0 = 1e3              # ohm: a delay line's impedance and its matched load
PEAK_GATE = 1e-5           # s: ngspice peak: copy, then restart, each this long at a window's start
PEAK_MIN_WINDOW = 1e-3     # s: the copy and restart gates stay within 2 % of the window
SAMPLE_GATE = 1e-5         # s: ngspice sample: the hold tracks x during a gate this long (at most a
                           # twentieth of the sampling period) at the start of each period
MAX_BUFFER = 100000        # samples in one delay / average / rms ring buffer in generated C


@dataclass(frozen=True)
class Kind:
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    optional: tuple[str, ...] = ()
    doc: str = ""
    params: tuple[tuple[str, float | None], ...] = ()   # (name, default); None: required
    states: tuple[str, ...] = ()                         # held from sample to sample


KINDS = {
    "clarke": Kind(("a", "b", "c"), ("alpha", "beta"), ("c",), "abc -> alpha beta"),
    "iclarke": Kind(("alpha", "beta"), ("a", "b", "c"), (), "alpha beta -> abc"),
    "park": Kind(("alpha", "beta", "theta"), ("d", "q"), (), "alpha beta -> dq at angle theta"),
    "ipark": Kind(("d", "q", "theta"), ("alpha", "beta"), (), "dq -> alpha beta at angle theta"),
    "svpwm": Kind(("alpha", "beta", "vdc"), ("da", "db", "dc"), (), "alpha beta, DC link -> phase duty cycles"),
    "npc_pwm": Kind(("alpha", "beta", "vdc", "offset"), ("a1", "a2", "b1", "b2", "c1", "c2"), ("offset",),
                    "alpha beta, DC link, zero-sequence offset -> a three-level leg's two duty cycles per "
                    "phase (outer upper x1, inner upper x2; phase-disposition carriers)"),
    "wrap": Kind(("x",), ("y",), (), "angle -> [0, 2 pi)"),
    "power": Kind(("v_alpha", "v_beta", "i_alpha", "i_beta"), ("p", "q"), (),
                  "instantaneous active and reactive power from alpha beta voltage and current: "
                  "p = gain (v_alpha i_alpha + v_beta i_beta), q = gain (v_beta i_alpha - v_alpha i_beta), "
                  "gain 1.5 for three phases (amplitude-invariant Clarke), 0.5 for one phase",
                  (("gain", 1.5),)),
    "min": Kind(("a", "b"), ("y",), (), "the smaller of two commands (mode selection)"),
    "max": Kind(("a", "b"), ("y",), (), "the larger of two commands (mode selection)"),
    "compare": Kind(("a", "b"), ("y",), (), "1 while a > b, else 0"),
    "hysteresis": Kind(("x",), ("y",), (), "comparator with a dead band: on > off turns on rising above on, "
                       "off below off; on < off turns on falling below on, off above off",
                       (("on", None), ("off", None), ("initial", 0.0)), ("q",)),
    "timer": Kind(("x",), ("y",), (), "follows x once it has held its new level for on_delay / off_delay s",
                  (("on_delay", 0.0), ("off_delay", 0.0), ("initial", 0.0)), ("q", "n")),
    "latch": Kind(("s", "r"), ("q",), ("r",), "set-reset latch, reset wins (no r: stays set)",
                  (("initial", 0.0),), ("q",)),
    "and": Kind(("a", "b", "c", "d"), ("y",), ("c", "d"), "1 when every input is 1"),
    "or": Kind(("a", "b", "c", "d"), ("y",), ("c", "d"), "1 when any input is 1"),
    "not": Kind(("x",), ("y",), (), "1 when x is 0"),
    "select": Kind(("s", "a", "b"), ("y",), (), "y = a while s is 1, else b"),
    "enable": Kind(("d", "en"), ("y",), (), "a PWM block with an enable input: y = d while en is 1, else 0; "
                   "closed_loop also switches its gates off and clears the integrators that only feed it"),
    "abs": Kind(("x",), ("y",), (), "y = |x|"),
    "sqrt": Kind(("x",), ("y",), (), "y = sqrt(x), a negative x read as 0"),
    "square": Kind(("x",), ("y",), (), "y = x^2"),
    "sin": Kind(("x",), ("y",), (), "y = sin(x), x in rad"),
    "cos": Kind(("x",), ("y",), (), "y = cos(x), x in rad"),
    "sign": Kind(("x",), ("y",), (), "y = -1, 0 or 1 by the sign of x"),
    "atan2": Kind(("y", "x"), ("theta",), (), "theta = atan2(y, x) in (-pi, pi], the angle of the vector (x, y)"),
    "deadzone": Kind(("x",), ("y",), (), "0 while lower <= x <= upper, x - upper above, x - lower below",
                     (("lower", None), ("upper", None))),
    "ratelimit": Kind(("x",), ("y",), (), "follows x rising at most rise and falling at most fall per second",
                      (("rise", None), ("fall", None), ("initial", 0.0)), ("q",)),
    "hold": Kind(("x", "track"), ("y",), (), "track and hold: y = x while track is 1, keeps its value while 0",
                 (("initial", 0.0),), ("q",)),
    "sinewave": Kind((), ("y",), (), "offset + amplitude sin(2 pi (frequency t + phase/360)), phase in degrees",
                     (("frequency", None), ("amplitude", 1.0), ("phase", 0.0), ("offset", 0.0)), ("q", "p")),
    "trianglewave": Kind((), ("y",), (), "triangle in phase with the sine of the same params: 0 at phase 0, "
                         "+amplitude a quarter period later",
                         (("frequency", None), ("amplitude", 1.0), ("phase", 0.0), ("offset", 0.0)), ("q", "p")),
    "delay": Kind(("x",), ("y",), (), "y = x delayed by time s (transport delay); initial: x before t = 0",
                  (("time", None), ("initial", 0.0)), ("q",)),
    "average": Kind(("x",), ("y",), (), "moving average of x over the last window s; initial: x before t = 0",
                    (("window", None), ("initial", 0.0)), ("q",)),
    "rms": Kind(("x",), ("y",), (), "moving rms of x over the last window s; initial: x before t = 0",
                (("window", None), ("initial", 0.0)), ("q",)),
    "peak": Kind(("x",), ("y",), (), "largest x of the last complete window, refreshed every window s "
                 "(window >= 1 ms); initial: y until the first window ends",
                 (("window", None), ("initial", 0.0)), ("q",)),
    "sample": Kind(("x",), ("y",), (), "zero-order hold: x taken every 1/frequency s and held; initial: "
                   "y before the first sample", (("frequency", None), ("initial", 0.0)), ("q",)),
    "sogi": Kind(("x",), ("alpha", "beta"), (), "second-order generalised integrator: alpha in phase with x, "
                 "beta 90 degrees behind, at frequency (k default sqrt 2)",
                 (("frequency", None), ("k", math.sqrt(2.0))), ("q", "p", "u")),
    "mppt": Kind(("v", "i"), ("y",), (), "maximum power point tracking of a PV source: every 1/frequency s "
                 "(the first at t = 1/frequency) y moves by step towards a higher v i, method 0 perturb and observe "
                 "(keep the last direction while the power rose, else reverse; at a limit, turn back), 1 incremental "
                 "conductance (the sign of dI/dV + I/V); sign 1: a larger y raises v (a voltage reference), -1: lowers it (the duty "
                 "cycle of the converter the source feeds); y held within [lower, upper], initial before the first",
                 (("frequency", None), ("step", None), ("initial", None), ("lower", None), ("upper", None),
                  ("method", 0.0), ("sign", 1.0)), ("q", "v", "i", "d", "n")),
    "c": Kind((), (), (), "custom scalar C step with explicit old/next state; native export only"),
}


LOGIC = ("compare", "hysteresis", "timer", "latch", "and", "or", "not", "select")
GATING = ("enable",)        # the PWM block of an output with an enable input (closed_loop.enables)
MATH = ("abs", "sqrt", "square", "sin", "cos", "sign", "atan2")
SHAPING = ("deadzone", "ratelimit", "hold", "delay", "sample")
SOURCES = ("sinewave", "trianglewave")
TRACKING = ("mppt",)
MPPT_METHODS = {"po": 0.0, "inc": 1.0}     # perturb and observe, incremental conductance
MEASURE = ("average", "rms", "peak")
FILTERS = ("sogi",)
SIGNAL = MATH + SHAPING + SOURCES + MEASURE + FILTERS
# a stateful block with several outputs: output -> the state field that carries it
STATE_OUTPUTS = {"sogi": {"alpha": "q", "beta": "p"}}


def sogi_matrices(params: dict[str, float], fs: float) -> tuple[list[list[float]], list[float]]:
    """(M, N) of the SOGI's trapezoidal update [q, p](n) = M [q, p](n-1) + N (x(n) + x(n-1)):
    the linear system d[q, p]/dt = A [q, p] + B x with A = [[-k w, -w], [w, 0]], B = [k w, 0]
    (module text), M = (I - A h/2)^-1 (I + A h/2), N = (I - A h/2)^-1 B h/2, h = 1/fs."""
    w, k, h = TWO_PI * params["frequency"], params["k"], 1.0 / fs
    a11, a12, a21, a22 = -k * w * h / 2, -w * h / 2, w * h / 2, 0.0
    # (I - A h/2) = [[1 - a11, -a12], [-a21, 1 - a22]]
    d11, d12, d21, d22 = 1 - a11, -a12, -a21, 1 - a22
    det = d11 * d22 - d12 * d21
    i11, i12, i21, i22 = d22 / det, -d12 / det, -d21 / det, d11 / det
    p11, p12, p21, p22 = 1 + a11, a12, a21, 1 + a22
    m = [[i11 * p11 + i12 * p21, i11 * p12 + i12 * p22], [i21 * p11 + i22 * p21, i21 * p12 + i22 * p22]]
    b = k * w * h / 2
    return m, [i11 * b, i21 * b]
BUFFERED = ("delay", "average", "rms")      # a ring buffer of the last N samples
STATEFUL = tuple(k for k, v in KINDS.items() if v.states)
TRIANGLE = ("compare", "hysteresis")      # may be drawn as the comparator triangle


class FunctionError(ValueError):
    pass


@dataclass
class Fn:
    block: str
    kind: str
    ins: dict[str, tuple[str, float]] = field(default_factory=dict)    # name -> (side, offset)
    outs: dict[str, tuple[str, float]] = field(default_factory=dict)
    c: dict | None = None
    params: dict[str, float] = field(default_factory=dict)

    def signal(self, name: str) -> str:
        return f"{self.block}.{name}"

    def output_at(self, side: str, offset: float) -> str | None:
        for name, (s, o) in self.outs.items():
            if s == side and abs(o - offset) < OFFSET_TOL:
                return self.signal(name)
        return None

    def input_at(self, side: str, offset: float) -> str | None:
        for name, (s, o) in self.ins.items():
            if s == side and abs(o - offset) < OFFSET_TOL:
                return name
        return None


def port(text: Any) -> tuple[str, float] | None:
    if not isinstance(text, str):
        return None
    m = PORT.match(text.strip())
    return (m[1], float(m[2] or 0.0)) if m else None


def parse(raw: Any, dia) -> tuple[dict[str, Fn], list[str]]:
    """The ``functions`` section: block id -> Fn, and schema errors."""
    if raw is None:
        return {}, []
    if not isinstance(raw, dict):
        return {}, ["functions must be an object of block id: {fn, in, out}"]
    ids = {b.id: b for b in dia.blocks}
    out, errors = {}, []
    for bid, d in raw.items():
        what = f"functions.{bid}"
        if bid not in ids:
            errors.append(f"{what}: no block {bid!r} in the drawing")
            continue
        kind_name = d.get("fn") if isinstance(d, dict) else None
        if ids[bid].type != "block" and not (ids[bid].type == "compare" and kind_name in TRIANGLE):
            errors.append(f"{what}: only a plain box (type block) can be a function block"
                          + (f"; a {kind_name} may also be a comparator triangle (type compare)"
                             if kind_name in TRIANGLE else ""))
            continue
        if not isinstance(d, dict):
            errors.append(f"{what} must be an object such as {{\"fn\": \"park\", \"in\": {{...}}, \"out\": {{...}}}}")
            continue
        bad = sorted(set(d) - set(KEYS))
        if bad:
            errors.append(f"{what}: unknown keys {bad}; allowed are {list(KEYS)}")
        name = d.get("fn")
        kind = KINDS.get(name) if isinstance(name, str) else None
        if kind is None:
            errors.append(f"{what}.fn must be one of {list(KINDS)}")
            continue
        fn = Fn(bid, d["fn"])
        if fn.kind == "c":
            from .custom_c import parse as parse_c
            fn.c, c_errors = parse_c(d.get("c"), d.get("in"), d.get("out"), what + ".c")
            errors += c_errors
            if c_errors:
                continue
            kind = Kind(tuple(sorted(d["in"])), tuple(sorted(d["out"])), (), kind.doc)
        elif "c" in d:
            errors.append(f"{what}.c 仅用于 fn 为 c 的方块")
        fn.params, p_errors = _params(d.get("params"), kind, d["fn"], what)
        errors += p_errors
        for key, names, required, store in (("in", kind.inputs, set(kind.inputs) - set(kind.optional), fn.ins),
                                           ("out", kind.outputs, set(), fn.outs)):
            given = d.get(key) or {}
            if not isinstance(given, dict):
                errors.append(f"{what}.{key} must be an object of {list(names)} -> port such as \"w+0.3\"")
                continue
            unknown = sorted(set(given) - set(names))
            if unknown:
                errors.append(f"{what}.{key}: {unknown} are not {d['fn']} {key}puts; "
                              f"use {list(names)}")
            missing = sorted(required - set(given))
            if missing:
                errors.append(f"{what}.{key}: {d['fn']} needs {missing}")
            for name in names:
                if name in given:
                    p = port(given[name])
                    if p is None:
                        errors.append(f"{what}.{key}.{name}: {given[name]!r} is not a port; "
                                      f"write a side and offset such as \"e+0.25\" or \"s\"")
                    else:
                        store[name] = p
        if not fn.outs:
            errors.append(f"{what}.out: name at least one output port")
        used = list(fn.ins.values()) + list(fn.outs.values())
        if len(set(used)) != len(used):
            errors.append(f"{what}: two signals share one port")
        out[bid] = fn
    return out, errors


def _params(raw: Any, kind: Kind, name: str, what: str) -> tuple[dict[str, float], list[str]]:
    """A logic block's thresholds and delays: every name known, required ones given, numbers."""
    if not kind.params:
        return {}, ([f"{what}.params: {name} takes no params"] if raw is not None else [])
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return {}, [f"{what}.params must be an object such as "
                    + json.dumps({k: (1.0 if v is None else v) for k, v in kind.params})]
    errors, out = [], {}
    known = [k for k, _ in kind.params]
    unknown = sorted(set(raw) - set(known))
    if unknown:
        errors.append(f"{what}.params: unknown {unknown}; {name} takes {known}")
    for key, default in kind.params:
        value = raw.get(key, default)
        if value is None:
            errors.append(f"{what}.params.{key} is required ({name}: {kind.doc})")
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            errors.append(f"{what}.params.{key} must be a number")
            continue
        out[key] = float(value)
    if errors:
        return out, errors
    if name in LOGIC and "initial" in out and out["initial"] not in (0.0, 1.0):
        errors.append(f"{what}.params.initial is the output at t = 0: 0 or 1")
    if name == "deadzone" and not out["lower"] < out["upper"]:
        errors.append(f"{what}.params: lower must be below upper (the band where the output is 0)")
    if name == "ratelimit":
        for key in ("rise", "fall"):
            if not out[key] > 0:
                errors.append(f"{what}.params.{key} is the largest change per second, positive "
                              f"(fall too: write the falling rate as a positive number)")
    if name == "power" and out["gain"] == 0:
        errors.append(f"{what}.params.gain scales v i into power (1.5 three-phase, 0.5 one phase), not 0")
    if name == "sogi" and not (out["frequency"] > 0 and out["k"] > 0):
        errors.append(f"{what}.params: frequency (Hz) and k of a SOGI are positive")
    if name == "delay" and not out["time"] > 0:
        errors.append(f"{what}.params.time is the delay in seconds, positive")
    if name in MEASURE and not out["window"] > 0:
        errors.append(f"{what}.params.window is the measuring window in seconds, positive "
                      f"(one line period, e.g. 0.02 at 50 Hz)")
    elif name == "peak" and out["window"] < PEAK_MIN_WINDOW:
        errors.append(f"{what}.params.window of a peak is at least {PEAK_MIN_WINDOW * 1e3:g} ms "
                      f"(a per-cycle reading of a line quantity)")
    if name in (*SOURCES, "sample", "mppt") and not out["frequency"] > 0:
        errors.append(f"{what}.params.frequency is in Hz, positive")
    if name == "mppt":
        if not out["step"] > 0:
            errors.append(f"{what}.params.step is the change of y per update, positive (sign sets the direction)")
        if not out["lower"] < out["upper"]:
            errors.append(f"{what}.params: lower must be below upper (the range y may take)")
        elif not out["lower"] <= out["initial"] <= out["upper"]:
            errors.append(f"{what}.params.initial lies within [lower, upper]")
        if out["method"] not in MPPT_METHODS.values():
            errors.append(f"{what}.params.method is 0 (perturb and observe) or 1 (incremental conductance)")
        if out["sign"] not in (1.0, -1.0):
            errors.append(f"{what}.params.sign is 1 (a larger y raises v) or -1 (a larger y lowers v)")
    if name == "hysteresis" and out["on"] == out["off"]:
        errors.append(f"{what}.params: on and off must differ (the dead band); "
                      "on > off for a high-side trip, on < off for a low-side trip such as under-voltage")
    if name == "timer":
        for key in ("on_delay", "off_delay"):
            if out[key] < 0:
                errors.append(f"{what}.params.{key} is a time in seconds, not negative")
    return out, errors


def wiring(fns: dict[str, Fn], links, errors: list[str]) -> None:
    """Every declared port must be where a line is drawn."""
    ends_in, ends_out = {}, {}
    for lk in links:
        for end, store in ((lk.end, ends_in), (lk.start, ends_out)):
            if end.block in fns:
                store.setdefault(end.block, []).append((end.port, end.offset))
    for bid, fn in fns.items():
        for key, ports, drawn in (("in", fn.ins, ends_in.get(bid, [])), ("out", fn.outs, ends_out.get(bid, []))):
            for name, (side, off) in ports.items():
                if not any(s == side and abs(o - off) < OFFSET_TOL for s, o in drawn):
                    errors.append(f"functions.{bid}.{key}.{name}: no line {'ends' if key == 'in' else 'starts'} "
                                  f"at {bid}.{side}{off:+g}" if off else
                                  f"functions.{bid}.{key}.{name}: no line {'ends' if key == 'in' else 'starts'} "
                                  f"at {bid}.{side}")
        for side, off in ends_in.get(bid, []):
            if fn.input_at(side, off) is None:
                errors.append(f"functions.{bid}: the line ending at {bid}.{side}{off:+g} is not one of its "
                              f"inputs; name it in functions.{bid}.in" if off else
                              f"functions.{bid}: the line ending at {bid}.{side} is not one of its inputs; "
                              f"name it in functions.{bid}.in")
        for side, off in ends_out.get(bid, []):
            if fn.output_at(side, off) is None:
                errors.append(f"functions.{bid}.out：连线起点 {side}{off:+g} 未声明为输出端口")


# The names a figure prints at a logic block's pins, by the function's role at that pin: an SR
# latch's S, R and Q, a select's 1 (taken while s is 1) and 0, a comparator's + (a) and − (b).  A
# figure that prints them at other pins shows another circuit than the one simulated (a latch
# whose S and R are swapped, a select whose 1 and 0 are swapped), so check() refuses it.
PIN_NAMES = {"latch": {"s": "S", "r": "R", "q": "Q"}, "select": {"a": "1", "b": "0"}, "compare": {"a": "+", "b": "-"}}


def _pin_text(text: str) -> str:
    return re.sub(r"[\s$]|\\(?:mathrm|textrm|text)|[{}]", "", str(text)).replace("−", "-")


def printed_symbols(fns: dict[str, Fn], blocks, errors: list[str]) -> None:
    """Check the gate outline and printed pin names against the bound function."""
    by_id = {b.id: b for b in blocks}
    for bid, fn in fns.items():
        b = by_id.get(bid)
        if b is None:
            continue
        if b.shape and fn.kind in ("and", "or", "not", "select"):
            expected = "mux" if fn.kind == "select" else fn.kind
            if b.shape != expected:
                errors.append(f"functions.{bid}（{fn.kind}）要求门形 {expected}，图上画的是 {b.shape}")
        names = PIN_NAMES.get(fn.kind)
        if not names:
            continue
        roles = {**fn.ins, **fn.outs}
        printed = {**(b.signs if fn.kind == "compare" else {}), **b.port_labels}
        for key, text in printed.items():
            name = _pin_text(text)
            if name not in names.values():
                continue
            side, off = key[0], float(key[1:] or 0)
            role = next((r for r, (s, o) in roles.items() if s == side and abs(o - off) < OFFSET_TOL), None)
            if names.get(role) != name:
                right = next((f"{s}{o:+g}" if o else s for r, (s, o) in roles.items() if names.get(r) == name), "?")
                errors.append(f"{bid}: 图上在 {key} 印「{text}」，但 functions.{bid}（{fn.kind}）的 {name} 端在 {right}"
                              f"{f'，{key} 接的是它的输入 {role}' if role in fn.ins else f'，{key} 是它的输出 {role}' if role else ''}：图与仿真对不上，请把 port_labels"
                              f"{'／signs' if fn.kind == 'compare' else ''} 改回或把连线和 functions 一起改")


# ---- evaluation --------------------------------------------------------------------
def evaluate(kind: str, x: dict[str, float], params: dict[str, float] | None = None) -> dict[str, float]:
    """Python reference, the same formulas as the C and SPICE forms."""
    params = params or {}
    if kind == "c":
        raise FunctionError("C 代码方块按 code.fs 逐拍执行，不能写成连续时间表达式")
    if kind == "clarke":
        a, b = x["a"], x["b"]
        c = x["c"] if "c" in x else -a - b
        return {"alpha": (2 * a - b - c) / 3, "beta": (b - c) / SQ3}
    if kind == "iclarke":
        al, be = x["alpha"], x["beta"]
        return {"a": al, "b": -al / 2 + SQ3 / 2 * be, "c": -al / 2 - SQ3 / 2 * be}
    if kind == "park":
        c, s = math.cos(x["theta"]), math.sin(x["theta"])
        return {"d": x["alpha"] * c + x["beta"] * s, "q": -x["alpha"] * s + x["beta"] * c}
    if kind == "ipark":
        c, s = math.cos(x["theta"]), math.sin(x["theta"])
        return {"alpha": x["d"] * c - x["q"] * s, "beta": x["d"] * s + x["q"] * c}
    if kind == "svpwm":
        ph = evaluate("iclarke", x)
        off = (max(ph.values()) + min(ph.values())) / 2
        vdc = x["vdc"] if abs(x["vdc"]) > 1e-12 else 1e-12
        return {"d" + k: min(max(0.5 + (v - off) / vdc, 0.0), 1.0) for k, v in ph.items()}
    if kind == "npc_pwm":
        ph = evaluate("iclarke", x)
        off = (max(ph.values()) + min(ph.values())) / 2 - x.get("offset", 0.0)
        vdc = x["vdc"] if abs(x["vdc"]) > 1e-12 else 1e-12
        out = {}
        for p, v in ph.items():
            m = 2 * (v - off) / vdc
            out[p + "1"], out[p + "2"] = min(max(m, 0.0), 1.0), min(max(m + 1, 0.0), 1.0)
        return out
    if kind == "wrap":
        return {"y": x["x"] - TWO_PI * math.floor(x["x"] / TWO_PI)}
    if kind == "power":
        g = params.get("gain", 1.5)
        return {"p": g * (x["v_alpha"] * x["i_alpha"] + x["v_beta"] * x["i_beta"]),
                "q": g * (x["v_beta"] * x["i_alpha"] - x["v_alpha"] * x["i_beta"])}
    if kind in ("min", "max"):
        return {"y": (min if kind == "min" else max)(x["a"], x["b"])}
    if kind == "compare":
        return {"y": 1.0 if x["a"] > x["b"] else 0.0}
    if kind in ("and", "or"):
        bits = [x[k] > LOGIC_THRESHOLD for k in ("a", "b", "c", "d") if k in x]
        return {"y": 1.0 if (all if kind == "and" else any)(bits) else 0.0}
    if kind == "not":
        return {"y": 0.0 if x["x"] > LOGIC_THRESHOLD else 1.0}
    if kind == "select":
        return {"y": x["a"] if x["s"] > LOGIC_THRESHOLD else x["b"]}
    if kind == "enable":
        return {"y": x["d"] if x["en"] > LOGIC_THRESHOLD else 0.0}
    if kind in MATH:
        if kind == "atan2":
            return {"theta": math.atan2(x["y"], x["x"])}
        v = x["x"]
        return {"y": {"abs": abs, "sqrt": lambda u: math.sqrt(max(u, 0.0)), "square": lambda u: u * u,
                      "sin": math.sin, "cos": math.cos,
                      "sign": lambda u: float((u > 0) - (u < 0))}[kind](v)}
    if kind == "deadzone":
        v = x["x"]
        return {"y": v - min(max(v, params["lower"]), params["upper"])}
    if kind in STATEFUL:
        raise FunctionError(f"{kind} 有记忆，按采样逐拍计算（functions.step）")
    raise FunctionError(kind)


def wave(kind: str, cycles: float) -> float:
    """A source's unit wave at ``cycles`` (phase in periods): the sine, or the triangle in phase with it."""
    if kind == "sinewave":
        return math.sin(TWO_PI * cycles)
    u = cycles + 0.25
    return 1.0 - 4.0 * abs(u - math.floor(u) - 0.5)


def delay_samples(delay: float, fs: float) -> int:
    """Samples a timer's input must differ from its output before it follows (0: at once)."""
    return max(0, math.ceil(delay * fs - 1e-6))


def mppt_direction(method: float, d: float, v0: float, i0: float, v: float, i: float,
                   blocked: float = 0.0) -> float:
    """The way an MPPT moves the source voltage this update: +1 up, -1 down, 0 stay.
    Perturb and observe (method 0) keeps the last direction ``d`` unless the power fell, and turns
    back when the output already sits at the limit that direction pushes into (``blocked``, the
    direction the limit stops: +1 or -1, 0 none): over a flat stretch of power (a converter feeding a
    battery or supercapacitor below the duty cycle at which it conducts, the source near open circuit)
    the power never falls, and the output would stay at the limit.  Incremental conductance (1) takes
    the sign of dI/dV + I/V (positive left of the maximum, where the source voltage should rise): with
    dV = 0 the sign of dI, else sign(dI V + I dV) sign(dV) for V > 0."""
    if method == 0.0:
        d = -d if v * i < v0 * i0 else d
        return -d if blocked and d == blocked else d
    dv, di = v - v0, i - i0
    if dv == 0.0:
        return 0.0 if di == 0.0 else (1.0 if di > 0 else -1.0)
    s = (di * v + i * dv) * (1.0 if dv > 0 else -1.0)
    return 0.0 if s == 0.0 else (1.0 if s > 0 else -1.0)


def sample_gate(period: float) -> float:
    """ngspice sample: how long the hold tracks x at the start of each sampling period."""
    return min(SAMPLE_GATE, period / 20)


def window_samples(seconds: float, fs: float) -> int:
    """Samples in a delay / average / rms / peak window: round(seconds x fs), at least 1."""
    return max(1, round(seconds * fs))


def step(kind: str, x: dict[str, float], params: dict[str, float], state: dict, fs: float) -> dict[str, float]:
    """One sample of any function block; ``state`` (per block) carries a stateful one's memory."""
    if kind not in STATEFUL:
        return evaluate(kind, x, params)
    if kind in SOURCES:
        # the output at this sample's phase, then the phase moves on by one sample
        p = state.get("p", 0.0)
        q = params["offset"] + params["amplitude"] * wave(kind, p + params["phase"] / 360.0)
        p += params["frequency"] / fs
        state["p"] = p - 1.0 if p >= 1.0 else p
        state["q"] = q
        return {"y": q}
    if kind in BUFFERED:
        n = window_samples(params["time" if kind == "delay" else "window"], fs)
        init = params["initial"] ** 2 if kind == "rms" else params["initial"]
        buf = state.setdefault("buf", [init] * n)
        k = state.get("k", 0)
        v = x["x"] * x["x"] if kind == "rms" else x["x"]
        if kind == "delay":
            q = buf[k]                       # written n samples ago
        else:
            total = state.get("sum", init * n) + v - buf[k]
            state["sum"] = total
            q = total / n if kind == "average" else math.sqrt(max(total, 0.0) / n)
        buf[k] = v
        state["k"] = k + 1 if k + 1 < n else 0
        state["q"] = q
        return {"y": q}
    if kind == "sogi":
        ((m11, m12), (m21, m22)), (n1, n2) = sogi_matrices(params, fs)
        q, p, u = state.get("q", 0.0), state.get("p", 0.0), state.get("u", 0.0)
        drive = x["x"] + u
        state["q"], state["p"], state["u"] = m11 * q + m12 * p + n1 * drive, m21 * q + m22 * p + n2 * drive, x["x"]
        return {"alpha": state["q"], "beta": state["p"]}
    q = state.setdefault("q", params.get("initial", 0.0))
    if kind == "mppt":
        # one period after the last update (the first at t = 1/frequency) y moves one step
        n = state.get("n", 0)
        if n >= window_samples(1.0 / params["frequency"], fs):
            sign = params["sign"]
            # the source-voltage direction the output's limit stops (y up raises v when sign is 1)
            blocked = sign if q >= params["upper"] else -sign if q <= params["lower"] else 0.0
            d = mppt_direction(params["method"], state.get("d", 1.0), state.get("v", 0.0), state.get("i", 0.0),
                               x["v"], x["i"], blocked)
            q = min(max(q + params["sign"] * params["step"] * d, params["lower"]), params["upper"])
            state["d"], state["v"], state["i"], n = d, x["v"], x["i"], 0
        state["n"] = n + 1
    elif kind == "peak":
        n = state.get("n", 0)
        m = x["x"] if n == 0 else max(state["m"], x["x"])
        n += 1
        if n >= window_samples(params["window"], fs):
            q, n = m, 0
        state["m"], state["n"] = m, n
    elif kind == "ratelimit":
        q += min(max(x["x"] - q, -params["fall"] / fs), params["rise"] / fs)
    elif kind == "hold":
        if x["track"] > LOGIC_THRESHOLD:
            q = x["x"]
    elif kind == "sample":
        # one period after the last sample (the first at t = 1/frequency) x is taken and held
        n = state.get("n", 0)
        if n >= window_samples(1.0 / params["frequency"], fs):
            q, n = x["x"], 0
        state["n"] = n + 1
    elif kind == "hysteresis":
        on, off, v = params["on"], params["off"], x["x"]
        if (v > on) if on > off else (v < on):
            q = 1.0
        elif (v < off) if on > off else (v > off):
            q = 0.0
    elif kind == "latch":
        if x.get("r", 0.0) > LOGIC_THRESHOLD:
            q = 0.0
        elif x["s"] > LOGIC_THRESHOLD:
            q = 1.0
    elif kind == "timer":
        level = 1.0 if x["x"] > LOGIC_THRESHOLD else 0.0
        n = state.get("n", 0)
        if level != q:
            if n >= delay_samples(params["on_delay" if level else "off_delay"], fs):
                q, n = level, 0
            else:
                n += 1
        else:
            n = 0
        state["n"] = n
    state["q"] = q
    return {KINDS[kind].outputs[0]: q}


def _buffer_length(kind: str, params: dict[str, float], fs: float) -> int:
    n = window_samples(params["time" if kind == "delay" else "window"], fs)
    if n > MAX_BUFFER:
        raise FunctionError(f"{kind} 的窗口是 {n} 个采样点，超过 {MAX_BUFFER}：缩短时间或降低 code.fs")
    return n


def c_state_fields(kind: str, ctype: str, params: dict[str, float] | None = None,
                   fs: float | None = None) -> list[str]:
    """Members of a stateful block's struct in generated C (a buffered one needs params and fs)."""
    if kind in BUFFERED:
        n = _buffer_length(kind, params, fs)
        what = "x^2" if kind == "rms" else "x"
        return [f"{ctype} q;", f"{ctype} buf[{n}];   /* the last {n} samples of {what} */", "int32_t k;"] + (
            [] if kind == "delay" else ["double sum;    /* of buf, kept in double */"])
    if kind == "peak":
        return [f"{ctype} q;", f"{ctype} m;      /* the largest x so far in this window */",
                "int32_t n;     /* samples so far in this window */"]
    if kind == "mppt":
        # q in double whatever the arithmetic: it is compared with its limits to turn back there, and
        # a float q never equals a double limit (0.1f > 0.1, 0.9f < 0.9)
        return ["double q;      /* the output, held in [lower, upper] */",
                "double v;      /* the source voltage at the last update */",
                "double i;      /* and its current */", "double d;      /* the last direction: 1, -1 or 0 */",
                "int32_t n;     /* samples since the last update */"]
    if kind == "sogi":
        return ["double q;      /* alpha: in phase with x */", "double p;      /* beta: 90 degrees behind */",
                "double u;      /* x of the last sample */"]
    return [f"{ctype} q;"] + (["int32_t n;"] if kind in ("timer", "sample") else []) + (
        ["double p;      /* phase in cycles, 0 <= p < 1 */"] if kind in SOURCES else [])


def c_init_statements(kind: str, params: dict[str, float], s: str, lang: str, fs: float) -> list[str]:
    """C after memset(0) setting a stateful block's start: q = initial, a buffer full of initial."""
    f = "f" if lang == "c" else ""
    k = lambda v: f"{float(v)!r}{f}"
    init = float(params.get("initial", 0.0))
    if kind in BUFFERED:
        if not init:
            return []
        n = _buffer_length(kind, params, fs)
        v = init * init if kind == "rms" else init
        q = abs(init) if kind == "rms" else init
        return [f"for (int32_t i = 0; i < {n}; i++) {s}.buf[i] = {k(v)};"] + (
            [] if kind == "delay" else [f"{s}.sum = {float(v * n)!r};"]) + [f"{s}.q = {k(q)};"]
    if kind == "mppt":
        return ([f"{s}.q = {float(init)!r};"] if init else []) + [f"{s}.d = 1.0;   /* the first step raises v */"]
    return [f"{s}.q = {k(init)};"] if init else []


def c_statements(kind: str, x: dict[str, str], params: dict[str, float], s: str, lang: str, fs: float) -> list[str]:
    """C updating a stateful block's state ``s`` (e.g. ``s->lost``) for this sample."""
    f = "f" if lang == "c" else ""
    k = lambda v: f"{float(v)!r}{f}"
    one, zero, half = k(1.0), k(0.0), k(LOGIC_THRESHOLD)
    if kind == "hysteresis":
        on, off, v = params["on"], params["off"], x["x"]
        up, down = (">", "<") if on > off else ("<", ">")
        return [f"if (({v}) {up} {k(on)}) {s}.q = {one};",
                f"else if (({v}) {down} {k(off)}) {s}.q = {zero};"]
    if kind == "latch":
        if "r" not in x:
            return [f"if (({x['s']}) > {half}) {s}.q = {one};"]
        return [f"if (({x['r']}) > {half}) {s}.q = {zero};",
                f"else if (({x['s']}) > {half}) {s}.q = {one};"]
    if kind == "timer":
        n_on = delay_samples(params["on_delay"], fs)
        n_off = delay_samples(params["off_delay"], fs)
        return [f"if ((({x['x']}) > {half}) != ({s}.q > {half})) {{",
                f"    if ({s}.n >= ((({x['x']}) > {half}) ? {n_on} : {n_off})) {{",
                f"        {s}.q = (({x['x']}) > {half}) ? {one} : {zero};",
                f"        {s}.n = 0;",
                f"    }} else {{",
                f"        {s}.n++;",
                f"    }}",
                f"}} else {{",
                f"    {s}.n = 0;",
                f"}}"]
    if kind == "ratelimit":
        lo, hi = k(-params["fall"] / fs), k(params["rise"] / fs)
        return [f"{s}.q += fmin{f}(fmax{f}(({x['x']}) - {s}.q, {lo}), {hi});"]
    if kind == "hold":
        return [f"if (({x['track']}) > {half}) {s}.q = ({x['x']});"]
    if kind == "sample":
        n = window_samples(1.0 / params["frequency"], fs)
        return [f"if ({s}.n >= {n}) {{ {s}.q = ({x['x']}); {s}.n = 0; }}", f"{s}.n++;"]
    if kind == "mppt":
        n = window_samples(1.0 / params["frequency"], fs)
        # literals in parentheses: a negative one after a minus sign would read as -- (decrement)
        g = lambda v: f"({float(v)!r})" if float(v) < 0 else f"{float(v)!r}"
        if params["method"] == 0.0:
            # perturb and observe: keep the direction while the power rose; at a limit, turn back
            turn = [f"  const double d0 = (v*i < {s}.v*{s}.i) ? -{s}.d : {s}.d;",
                    f"  const double blocked = ({s}.q >= {g(params['upper'])}) ? {g(params['sign'])} : "
                    f"(({s}.q <= {g(params['lower'])}) ? {g(-params['sign'])} : 0.0);",
                    "  const double dn = (blocked != 0.0 && d0 == blocked) ? -d0 : d0;"]
        else:
            # incremental conductance: the sign of dI/dV + I/V
            turn = [f"  const double dv = v - {s}.v, di = i - {s}.i;",
                    f"  const double t = (dv == 0.0) ? di : (di*v + i*dv)*(dv > 0.0 ? 1.0 : -1.0);",
                    f"  const double dn = (t > 0.0) ? 1.0 : ((t < 0.0) ? -1.0 : 0.0);"]
        return [f"if ({s}.n >= {n}) {{",
                f"  const double v = (double)({x['v']}), i = (double)({x['i']});"] + turn + [
                f"  {s}.q = fmin(fmax({s}.q + {g(params['sign'] * params['step'])}*dn, "
                f"{g(params['lower'])}), {g(params['upper'])});",
                f"  {s}.d = dn; {s}.v = v; {s}.i = i; {s}.n = 0;",
                "}", f"{s}.n++;"]
    if kind in BUFFERED:
        n = _buffer_length(kind, params, fs)
        ctype = "float" if lang == "c" else "double"
        v = f"(({x['x']})*({x['x']}))" if kind == "rms" else f"({x['x']})"
        wrap = [f"if (++{s}.k >= {n}) {s}.k = 0;"]
        if kind == "delay":
            return [f"{s}.q = {s}.buf[{s}.k];   /* written {n} samples ago */",
                    f"{s}.buf[{s}.k] = {v};"] + wrap
        out = (f"{s}.q = ({ctype})({s}.sum / {float(n)!r});" if kind == "average" else
               f"{s}.q = ({ctype})sqrt(fmax({s}.sum, 0.0) / {float(n)!r});")
        return [f"{{ const {ctype} v = {v};",
                f"  {s}.sum += (double)v - (double){s}.buf[{s}.k];",
                f"  {s}.buf[{s}.k] = v; }}"] + wrap + [out]
    if kind == "peak":
        n = window_samples(params["window"], fs)
        return [f"if ({s}.n == 0 || ({x['x']}) > {s}.m) {s}.m = ({x['x']});",
                f"if (++{s}.n >= {n}) {{ {s}.q = {s}.m; {s}.n = 0; }}"]
    if kind == "sogi":
        ((m11, m12), (m21, m22)), (n1, n2) = sogi_matrices(params, fs)
        g = lambda v: f"{float(v)!r}"
        return [f"{{ const double x = (double)({x['x']}), drive = x + {s}.u;",
                f"  const double q = {g(m11)}*{s}.q + {g(m12)}*{s}.p + {g(n1)}*drive;",
                f"  {s}.p = {g(m21)}*{s}.q + {g(m22)}*{s}.p + {g(n2)}*drive;",
                f"  {s}.q = q; {s}.u = x; }}"]
    if kind in SOURCES:
        ctype = "float" if lang == "c" else "double"
        g = lambda v: f"{float(v)!r}"
        u = f"{s}.p + {g(params['phase'] / 360.0)}"
        unit = (f"sin({g(TWO_PI)}*({u}))" if kind == "sinewave" else
                f"(1.0 - 4.0*fabs(({u} + 0.25) - floor({u} + 0.25) - 0.5))")
        # the output at this sample's phase, then the phase (double) moves on by one sample
        return [f"{s}.q = ({ctype})({g(params['offset'])} + {g(params['amplitude'])}*{unit});",
                f"{s}.p += {g(params['frequency'] / fs)};",
                f"if ({s}.p >= 1.0) {s}.p -= 1.0;"]
    raise FunctionError(kind)


def spice_state_lines(kind: str, x: dict[str, str], params: dict[str, float], state: str, out: str,
                      tau: float, hold: str | None = None, outs: dict[str, str] | None = None,
                      logic_tau: float | None = None) -> list[str]:
    """A stateful block in the continuous ngspice model: its state on a 1 F capacitor (a ratelimit
    or hold on SIGNAL_CAP) at node ``state`` settles towards its next value with time constant ``tau`` (a latch, like the
    protection latch); the output node ``out`` reads it, a logic one clamped to 0..1.  A source
    needs no state there: it reads ngspice's ``time``.  ``hold`` (a 0..1 node, a ratelimit only)
    pulls the state back to its initial value while it is 0: a soft-start ramp of a disabled PWM.
    ``logic_tau`` (closed_loop.logic_tau), when longer than ``tau``: a hysteresis comparator or timer
    settles with it, so that the run's step resolves the settling (closed_loop.LOGIC_STEPS); a latch's
    set and reset still move it at ``tau`` and only its self-hold waits for ``logic_tau``."""
    g = lambda v: f"{float(v):.15g}"
    held = f"(v({state}) > {g(LOGIC_THRESHOLD)} ? 1 : 0)"
    extra = []
    if kind == "sogi":
        # ``outs``: output name -> its node (alpha, beta); the states on SIGNAL_CAP like a ratelimit
        w, k, c = g(TWO_PI * params["frequency"]), g(params["k"]), g(SIGNAL_CAP)
        a, b = state + "_a", state + "_b"
        nodes = outs or {"alpha": out}
        return [f"C{a} {a} 0 {c} IC=0", f"R{a} {a} 0 1e12",
                f"B{a} 0 {a} I = {c}*{w}*({k}*(({x['x']}) - v({a})) - v({b}))",
                f"C{b} {b} 0 {c} IC=0", f"R{b} {b} 0 1e12",
                f"B{b} 0 {b} I = {c}*{w}*v({a})"] + [
                    f"B{nodes[o]} {nodes[o]} 0 V = v({a if o == 'alpha' else b})" for o in ("alpha", "beta")
                    if o in nodes]
    if kind in SOURCES:
        u = f"({g(params['frequency'])}*time + {g(params['phase'] / 360.0)})"
        unit = (f"sin({g(TWO_PI)}*{u})" if kind == "sinewave" else
                f"(1 - 4*abs(({u} + 0.25) - floor({u} + 0.25) - 0.5))")
        return [f"B{out} {out} 0 V = {g(params['offset'])} + {g(params['amplitude'])}*{unit}"]
    c = g(SIGNAL_CAP)
    if kind in BUFFERED:
        T = params["time" if kind == "delay" else "window"]
        init = params["initial"]
        z = g(LINE_Z0)
        if kind == "delay":
            carried = f"({x['x']}) - {g(init)}"
            lines = []
        else:
            sq = kind == "rms"
            v = f"({x['x']})*({x['x']})" if sq else f"({x['x']})"
            base = init * init if sq else init
            # J = integral of (v - base): its own 1 uF capacitor, the line carries it
            lines = [f"C{state} {state} 0 {c} IC=0", f"R{state} {state} 0 1e12",
                     f"B{state} 0 {state} I = {c}*({v} - {g(base)})"]
            carried = f"v({state})"
        lines += [f"B{state}_in {state}_in 0 V = {carried}",
                  f"T{state} {state}_in 0 {state}_d 0 Z0={z} TD={g(T)}",
                  f"R{state}_d {state}_d 0 {z}"]
        if kind == "delay":
            return lines + [f"B{out} {out} 0 V = {g(init)} + v({state}_d)"]
        mean = f"({g(base)} + (v({state}) - v({state}_d))/{g(T)})"
        return lines + [f"B{out} {out} 0 V = " + (f"sqrt(max({mean}, 0))" if sq else mean)]
    if kind == "peak":
        T, init, d = params["window"], params["initial"], PEAK_GATE
        m, hold, start = state + "_m", state + "_h", state + "_r"
        # edges a tenth of a gate long, none at t = 0 (the first copy is at the end of the first
        # window): 1 ns edges forced ngspice's step down to the point where a stiff power stage
        # (the three-phase inverter's capacitor star point) failed at start
        e = g(d / 10)
        return [f"V{hold} {hold} 0 PULSE(0 1 {g(T)} {e} {e} {g(d)} {g(T)})",
                f"V{start} {start} 0 PULSE(0 1 {g(d)} {e} {e} {g(d)} {g(T)})",
                # m: frozen while q copies it, then restarts from x, then follows x upwards only
                f"C{m} {m} 0 {c} IC={g(init)}", f"R{m} {m} 0 1e12",
                f"B{m} 0 {m} I = {c}*(v({hold}) > 0.5 ? 0 : ((v({start}) > 0.5 || ({x['x']}) > v({m})) ? "
                f"(({x['x']}) - v({m}))/{g(tau)} : 0))",
                f"C{state} {state} 0 {c} IC={g(init)}", f"R{state} {state} 0 1e12",
                f"B{state} 0 {state} I = {c}*(v({hold}) > 0.5 ? (v({m}) - v({state}))/{g(tau)} : 0)",
                f"B{out} {out} 0 V = v({state})"]
    if kind == "mppt":
        # two gates a period (the first at t = T): during the first the next direction settles on
        # its own node (it reads the held direction and the last update's v and i); during the
        # second the direction, v and i are copied and y integrates sign step dn over the gate's
        # area, so it moves exactly one step and stays within [lower, upper]
        T = 1.0 / params["frequency"]
        d = sample_gate(T)
        e = d / 10
        ga, gb, dn, dd, sv, si = (state + t for t in ("_ga", "_gb", "_dn", "_d", "_v", "_i"))
        v, i = f"({x['v']})", f"({x['i']})"
        if params["method"] == 0.0:
            # at a limit (within a thousandth of a step: the integrator stops there) turn back
            keep = f"({v}*{i} < v({sv})*v({si}) ? -v({dd}) : v({dd}))"
            tol = abs(params["step"]) * 1e-3
            sg = params["sign"]
            blocked = (f"(v({state}) >= {g(params['upper'] - tol)} ? {g(sg)} : "
                       f"(v({state}) <= {g(params['lower'] + tol)} ? {g(-sg)} : 0))")
            target = f"((abs({blocked}) > 0.5 && {keep}*{blocked} > 0.5) ? -{keep} : {keep})"
        else:
            dv, di = f"({v} - v({sv}))", f"({i} - v({si}))"
            t = f"(abs({dv}) < 1e-12 ? {di} : ({di}*{v} + {i}*{dv})*sgn({dv}))"
            target = f"sgn({t})"
        rate = f"{g(params['sign'] * params['step'])}*v({dn})*v({gb})/{g(d + e)}"
        lo, hi = g(params["lower"]), g(params["upper"])
        return [f"V{ga} {ga} 0 PULSE(0 1 {g(T)} {g(e)} {g(e)} {g(d)} {g(T)})",
                f"V{gb} {gb} 0 PULSE(0 1 {g(T + d + 3 * e)} {g(e)} {g(e)} {g(d)} {g(T)})",
                f"C{dn} {dn} 0 {c} IC=1", f"R{dn} {dn} 0 1e12",
                f"B{dn} 0 {dn} I = {c}*(v({ga}) > 0.5 ? ({target} - v({dn}))/{g(e)} : 0)",
                f"C{dd} {dd} 0 {c} IC=1", f"R{dd} {dd} 0 1e12",
                f"B{dd} 0 {dd} I = {c}*(v({gb}) > 0.5 ? (v({dn}) - v({dd}))/{g(e)} : 0)",
                f"C{sv} {sv} 0 {c} IC=0", f"R{sv} {sv} 0 1e12",
                f"B{sv} 0 {sv} I = {c}*(v({gb}) > 0.5 ? ({v} - v({sv}))/{g(e)} : 0)",
                f"C{si} {si} 0 {c} IC=0", f"R{si} {si} 0 1e12",
                f"B{si} 0 {si} I = {c}*(v({gb}) > 0.5 ? ({i} - v({si}))/{g(e)} : 0)",
                f"C{state} {state} 0 {c} IC={g(params['initial'])}", f"R{state} {state} 0 1e12",
                f"B{state} 0 {state} I = {c}*(({rate} > 0 && v({state}) >= {hi}) || "
                f"({rate} < 0 && v({state}) <= {lo}) ? 0 : {rate})",
                f"B{out} {out} 0 V = min(max(v({state}), {lo}), {hi})"]
    if kind == "sample":
        T = 1.0 / params["frequency"]
        d = sample_gate(T)
        gate = state + "_g"
        # the hold tracks x with a tenth of the gate as time constant while the gate is open (edges
        # a tenth of the gate, the first at t = T), so it holds x as it was at the start of each period
        return [f"V{gate} {gate} 0 PULSE(0 1 {g(T)} {g(d / 10)} {g(d / 10)} {g(d)} {g(T)})",
                f"C{state} {state} 0 {c} IC={g(params['initial'])}", f"R{state} {state} 0 1e12",
                f"B{state} 0 {state} I = {c}*(v({gate}) > 0.5 ? (({x['x']}) - v({state}))/{g(d / 10)} : 0)",
                f"B{out} {out} 0 V = v({state})"]
    if kind in ("ratelimit", "hold"):
        if kind == "ratelimit":
            rate = (f"min(max((({x['x']}) - v({state}))/{g(tau)}, {g(-params['fall'])}), "
                    f"{g(params['rise'])})")
            if hold:
                h = f"min(max(v({hold}), 0), 1)"
                rate = f"({h}*{rate} + (1 - {h})*({g(params.get('initial', 0.0))} - v({state}))/{g(tau)})"
        else:
            rate = f"(({x['track']}) > {g(LOGIC_THRESHOLD)} ? (({x['x']}) - v({state}))/{g(tau)} : 0)"
        # a signal's state can sit at hundreds of volts: on a 1 F capacitor the current (x - q)/tau
        # moves in steps of one rounding unit of q over tau (1.8 nA at 15 V), coarser than the 1 nA
        # ngspice checks a source current to, so it never settles and the step shrinks without end;
        # on SIGNAL_CAP the same tau gives a current SIGNAL_CAP times smaller
        return [f"C{state} {state} 0 {c} IC={g(params.get('initial', 0.0))}", f"R{state} {state} 0 1e12",
                f"B{state} 0 {state} I = {c}*{rate}",
                f"B{out} {out} 0 V = v({state})"]
    if kind == "hysteresis":
        on, off, v = params["on"], params["off"], x["x"]
        up, down = (">", "<") if on > off else ("<", ">")
        target = f"(({v}) {up} {g(on)} ? 1 : (({v}) {down} {g(off)} ? 0 : {held}))"
    elif kind == "latch":
        target = (f"((({x['s']}) > {g(LOGIC_THRESHOLD)}) || (v({state}) > {g(LOGIC_THRESHOLD)}) ? 1 : 0)")
        if "r" in x:
            target = f"(({x['r']}) > {g(LOGIC_THRESHOLD)} ? 0 : {target})"
        if logic_tau is not None and logic_tau > tau:
            # set and reset are inputs, not the state: they move it at tau, so a set pulse a few tau long
            # latches on any step (a step's solution under a set input is unique whatever its length);
            # only the self-hold, the term that reads the state, waits for logic_tau
            rate = f"(({x['s']}) > {g(LOGIC_THRESHOLD)} ? (1 - v({state}))/{g(tau)} : ({held} - v({state}))/{g(logic_tau)})"
            if "r" in x:
                rate = f"(({x['r']}) > {g(LOGIC_THRESHOLD)} ? -v({state})/{g(tau)} : {rate})"
            return [f"C{state} {state} 0 1 IC={g(params.get('initial', 0.0))}", f"R{state} {state} 0 1e12",
                    f"B{state} 0 {state} I = {rate}",
                    f"B{out} {out} 0 V = min(max(v({state}), 0), 1)"]
    elif kind == "timer":
        timer = state + "_t"
        level = f"(({x['x']}) > {g(LOGIC_THRESHOLD)})"
        now = f"(v({state}) > {g(LOGIC_THRESHOLD)})"
        # counts seconds while the input differs from the output, empties at once when they agree
        extra = [f"C{timer} {timer} 0 1 IC=0", f"R{timer} {timer} 0 1e12",
                 f"B{timer} 0 {timer} I = ({level} != {now} ? 1 : -{g(TIMER_DISCHARGE)}*v({timer}))"]
        target = (f"({level} ? ({now} || (v({timer}) >= {g(params['on_delay'])}) ? 1 : 0) : "
                  f"((!{now}) || (v({timer}) >= {g(params['off_delay'])}) ? 0 : 1))")
    else:
        raise FunctionError(kind)
    if logic_tau is not None and logic_tau > tau:
        tau = logic_tau
    return extra + [f"C{state} {state} 0 1 IC={g(params.get('initial', 0.0))}", f"R{state} {state} 0 1e12",
                    f"B{state} 0 {state} I = ({target} - v({state}))/{g(tau)}",
                    f"B{out} {out} 0 V = min(max(v({state}), 0), 1)"]


def expressions(kind: str, x: dict[str, str], lang: str, params: dict[str, float] | None = None) -> dict[str, str]:
    """Output name -> expression of the input expressions ``x``.  ``lang``:
    "c" (float), "cd" (double) or "spice" (an ngspice B source)."""
    params = params or {}
    if kind == "c":
        raise FunctionError("C 代码方块按 code.fs 逐拍执行，不能写成连续时间表达式")
    f = "f" if lang == "c" else ""
    cos = (lambda a: f"cos{f}({a})")
    sin = (lambda a: f"sin{f}({a})")
    k = (lambda v: f"{v!r}{f}") if lang != "spice" else (lambda v: f"{v:.17g}")
    if kind == "clarke":
        c = x.get("c", f"(-({x['a']}) - ({x['b']}))")
        return {"alpha": f"(2*({x['a']}) - ({x['b']}) - ({c}))/{k(3.0)}",
                "beta": f"(({x['b']}) - ({c}))*{k(1 / SQ3)}"}
    if kind == "iclarke":
        al, be = x["alpha"], x["beta"]
        return {"a": f"({al})", "b": f"(-{k(0.5)}*({al}) + {k(SQ3 / 2)}*({be}))",
                "c": f"(-{k(0.5)}*({al}) - {k(SQ3 / 2)}*({be}))"}
    if kind == "park":
        al, be, th = x["alpha"], x["beta"], x["theta"]
        return {"d": f"(({al})*{cos(th)} + ({be})*{sin(th)})",
                "q": f"(-({al})*{sin(th)} + ({be})*{cos(th)})"}
    if kind == "ipark":
        d, q, th = x["d"], x["q"], x["theta"]
        return {"alpha": f"(({d})*{cos(th)} - ({q})*{sin(th)})",
                "beta": f"(({d})*{sin(th)} + ({q})*{cos(th)})"}
    if kind == "power":
        va, vb, ia, ib, g = x["v_alpha"], x["v_beta"], x["i_alpha"], x["i_beta"], k(params.get("gain", 1.5))
        return {"p": f"({g}*(({va})*({ia}) + ({vb})*({ib})))", "q": f"({g}*(({vb})*({ia}) - ({va})*({ib})))"}
    if kind == "svpwm":
        ph = expressions("iclarke", x, lang)
        if lang == "spice":
            mx = f"max(max({ph['a']}, {ph['b']}), {ph['c']})"
            mn = f"min(min({ph['a']}, {ph['b']}), {ph['c']})"
            vdc = f"max(abs({x['vdc']}), 1e-12)"
            return {"d" + p: f"min(max(0.5 + (({e}) - ({mx} + {mn})/2)/{vdc}, 0), 1)" for p, e in ph.items()}
        mx = f"fmax{f}(fmax{f}({ph['a']}, {ph['b']}), {ph['c']})"
        mn = f"fmin{f}(fmin{f}({ph['a']}, {ph['b']}), {ph['c']})"
        vdc = f"fmax{f}(fabs{f}({x['vdc']}), {k(1e-12)})"
        return {"d" + p: f"fmin{f}(fmax{f}({k(0.5)} + (({e}) - ({mx} + {mn})*{k(0.5)})/{vdc}, {k(0.0)}), {k(1.0)})"
                for p, e in ph.items()}
    if kind == "npc_pwm":
        ph = expressions("iclarke", x, lang)
        offset = x.get("offset", "0" if lang == "spice" else k(0.0))
        if lang == "spice":
            mx = f"max(max({ph['a']}, {ph['b']}), {ph['c']})"
            mn = f"min(min({ph['a']}, {ph['b']}), {ph['c']})"
            vdc = f"max(abs({x['vdc']}), 1e-12)"
            m = {p: f"(2*(({e}) - ({mx} + {mn})/2 + ({offset}))/{vdc})" for p, e in ph.items()}
            lim = lambda e: f"min(max({e}, 0), 1)"
        else:
            mx = f"fmax{f}(fmax{f}({ph['a']}, {ph['b']}), {ph['c']})"
            mn = f"fmin{f}(fmin{f}({ph['a']}, {ph['b']}), {ph['c']})"
            vdc = f"fmax{f}(fabs{f}({x['vdc']}), {k(1e-12)})"
            m = {p: f"({k(2.0)}*(({e}) - ({mx} + {mn})*{k(0.5)} + ({offset}))/{vdc})" for p, e in ph.items()}
            lim = lambda e: f"fmin{f}(fmax{f}({e}, {k(0.0)}), {k(1.0)})"
        one = "1" if lang == "spice" else k(1.0)
        out = {}
        for p, e in m.items():
            out[p + "1"], out[p + "2"] = lim(e), lim(f"({e} + {one})")
        return out
    if kind in ("min", "max"):
        return {"y": f"{kind}(({x['a']}), ({x['b']}))" if lang == "spice" else f"f{kind}{f}(({x['a']}), ({x['b']}))"}
    if kind == "wrap":
        if lang == "spice":
            return {"y": f"(({x['x']}) - {k(TWO_PI)}*floor(({x['x']})/{k(TWO_PI)}))"}
        return {"y": f"(({x['x']}) - {k(TWO_PI)}*floor{f}(({x['x']})/{k(TWO_PI)}))"}
    one, zero = (("1", "0") if lang == "spice" else (k(1.0), k(0.0)))
    half = k(LOGIC_THRESHOLD)
    if kind == "compare":
        if lang == "spice":
            return {"y": f"0.5*(1 + tanh((({x['a']}) - ({x['b']}))/{COMPARE_WIDTH:g}))"}
        return {"y": f"((({x['a']}) > ({x['b']})) ? {one} : {zero})"}
    if kind in ("and", "or"):
        op = " && " if kind == "and" else " || "
        bits = op.join(f"(({x[n]}) > {half})" for n in ("a", "b", "c", "d") if n in x)
        return {"y": f"(({bits}) ? {one} : {zero})"}
    if kind == "not":
        return {"y": f"((({x['x']}) > {half}) ? {zero} : {one})"}
    if kind == "select":
        return {"y": f"((({x['s']}) > {half}) ? ({x['a']}) : ({x['b']}))"}
    if kind == "enable":
        return {"y": f"((({x['en']}) > {half}) ? ({x['d']}) : {zero})"}
    if kind == "atan2":
        y, xx = x["y"], x["x"]
        if lang != "spice":
            return {"theta": f"atan2{f}(({y}), ({xx}))"}
        # ngspice's B source has no atan2: atan of the ratio, moved into the right quadrant
        pi = k(math.pi)
        return {"theta": f"(({xx}) > 0 ? atan(({y})/({xx})) : (({xx}) < 0 ? "
                         f"(({y}) >= 0 ? atan(({y})/({xx})) + {pi} : atan(({y})/({xx})) - {pi}) : "
                         f"(({y}) > 0 ? {k(math.pi / 2)} : (({y}) < 0 ? {k(-math.pi / 2)} : 0))))"}
    if kind in MATH:
        v = f"({x['x']})"
        if lang == "spice":
            return {"y": {"abs": f"abs{v}", "sqrt": f"sqrt(max{v[:-1]}, 0))", "square": f"{v}*{v}",
                          "sin": f"sin{v}", "cos": f"cos{v}",
                          "sign": f"({v} > 0 ? 1 : ({v} < 0 ? -1 : 0))"}[kind]}
        return {"y": {"abs": f"fabs{f}{v}", "sqrt": f"sqrt{f}(fmax{f}{v[:-1]}, {zero}))", "square": f"{v}*{v}",
                      "sin": f"sin{f}{v}", "cos": f"cos{f}{v}",
                      "sign": f"({v} > {zero} ? {one} : ({v} < {zero} ? -{one} : {zero}))"}[kind]}
    if kind == "deadzone":
        v, lo, hi = x["x"], k(float(params["lower"])), k(float(params["upper"]))
        if lang == "spice":
            return {"y": f"(({v}) - min(max(({v}), {lo}), {hi}))"}
        return {"y": f"(({v}) - fmin{f}(fmax{f}(({v}), {lo}), {hi}))"}
    if kind in STATEFUL:
        raise FunctionError(f"{kind} 有记忆，不能写成一个表达式")
    raise FunctionError(kind)
