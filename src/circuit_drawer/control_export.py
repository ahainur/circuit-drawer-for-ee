"""The closed-loop controller of a circuit table as native control blocks of
the Simulink and PLECS exports.

``build`` reads the ``Loop`` that ``closed_loop.load`` checked (the control
table's plan from ``control.codegen``, every block's continuous transfer
function, the ``inputs`` and ``outputs`` of the ``closed_loop`` section) and
turns it into a target-independent panel: a list of blocks, the links between
their ports, and the circuit signals the panel produces (each PWM switch's
gate).  ``simulink.py`` and ``plecs.py`` only map block kinds onto their own
library blocks and port numbers.

Two modes:

continuous   every transfer function as a continuous block (TransferFcn /
             TransferFunction, a limited PI as the PID block with clamping
             anti-windup), the same model ngspice simulates, for comparison.
discrete     the discretised controller the DSP code runs: ``code.fs`` and
             ``code.method`` of the control table, coefficients from
             ``control.codegen`` (DiscreteTransferFcn / DiscreteTransferFunction
             with Ts = 1/fs, a limited PI as the discrete PID block), and a
             unit delay where ``code.blocks.<id>.delay`` asks for one.

PWM is the same in both modes and the same as ngspice: a single switch
compares its duty against a sawtooth carrier (on while duty > carrier), a
bridge leg against a triangle, the upper switch on below duty - dead/T and
the lower above duty + dead/T.  An ``average`` leg has no averaged form in
the native libraries and is exported as this switching leg, said in a note.

Block kinds (``Block.kind``) and their ports, 1-based, inputs then outputs:

input     a circuit signal: ``source`` "probe" (``origin`` = the sensor part
          or drive signal, ``ref`` = the measurement name) or "signal" (a
          generator in the drive panel, ``ref`` = its name).  0 in, 1 out
const     ``value``.  0 in, 1 out
sum       ``signs`` "+-...".  n in, 1 out
gain      ``k``.  1 in, 1 out
product   ``ops`` "**" or "*/".  n in, 1 out
tf        ``num`` / ``den`` in descending powers of s.  1 in, 1 out
dtf       ``num`` / ``den`` in descending powers of z, equal length, ``ts``
pi        limited continuous PI: ``kp``, ``ki``, ``lo``, ``hi``
dpi       limited discrete PI: ``kp``, ``ki``, ``lo``, ``hi``, ``ts``, ``method``
sat       ``lo`` / ``hi`` (None = unbounded)
delay     one sample of ``ts``
carrier   0..1 ``shape`` "saw" or "tri" at ``f`` Hz, ``delay`` s.  0 in, 1 out
compare   output 1 while input 1 > input 2.  2 in, 1 out
step      0 before ``time``, 1 after.  0 in, 1 out
mux       n scalars to one vector (``dq``: a dq pair; Simulink pads dq0)
demux     one vector to n scalars (``dq``: a dq pair; Simulink drops the 0)
abc2dq    amplitude-invariant abc -> dq at the angle on input 2 (the native
          3ph->RRF / Park Transform block).  in 1 = abc, in 2 = theta
dq2abc    the inverse.  in 1 = dq, in 2 = theta
minmax    ``op`` "max" or "min" of n inputs
fcn       ``expr`` over ``{u1}``..``{un}`` with cos, sin, floor only
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from .closed_loop import (C_NOTE, CONTINUOUS_NOTE, GATE_THRESHOLD, HOLD_RATE, LATCH_TAU, MIN_PULSE_EDGES,
                          RETRY_DISCHARGE, ClosedLoopError, Loop, gate_timing, hold_terms, pwm_drives,
                          restart_ramped)
from .control.codegen import SELECT_THRESHOLD
from .control.functions import KINDS, LOGIC, LOGIC_THRESHOLD, PEAK_GATE, SIGNAL, TIMER_DISCHARGE, sample_gate

MODES = ("continuous", "discrete")
COLUMN = 170          # px between columns of control blocks (a PLECS PID block is 88 px wide)
ROW = 80              # px between rows (the tallest native block is 60 px)
TWO_PI = 2 * math.pi
_SAFE = re.compile(r"[^A-Za-z0-9_]")


@dataclass
class Block:
    name: str
    kind: str
    params: dict = field(default_factory=dict)
    inputs: int = 1
    outputs: int = 1
    label: str = ""                          # the control-table block it comes from
    pos: tuple[int, int] = (0, 0)            # px from the panel's top-left corner


@dataclass
class Link:
    src: tuple[str, int]                     # (block, output port)
    dst: tuple[str, int]                     # (block, input port)


@dataclass
class Panel:
    mode: str
    ts: float | None
    blocks: list[Block] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    exports: dict[str, tuple[str, int]] = field(default_factory=dict)   # circuit signal -> (block, port)
    warnings: list[str] = field(default_factory=list)
    size: tuple[int, int] = (0, 0)

    def block(self, name: str) -> Block:
        return next(b for b in self.blocks if b.name == name)

    def fed(self) -> set[tuple[str, int]]:
        """Input ports a link reaches."""
        return {lk.dst for lk in self.links}

    def used(self) -> set[tuple[str, int]]:
        """Output ports a link or an export reads."""
        return {lk.src for lk in self.links} | set(self.exports.values())

    def dangling(self) -> list[tuple[str, int]]:
        """Input ports nothing drives: a bug in the builder, never legal."""
        fed = self.fed()
        return [(b.name, i) for b in self.blocks for i in range(1, b.inputs + 1) if (b.name, i) not in fed]

    def unused_outputs(self) -> list[tuple[str, int]]:
        """Output ports nothing reads (a transform output the table does not use)."""
        used = self.used()
        return [(b.name, i) for b in self.blocks for i in range(1, b.outputs + 1) if (b.name, i) not in used]

    def kinds(self) -> set[str]:
        return {b.kind for b in self.blocks}


class _Builder:
    def __init__(self, panel: Panel):
        self.panel = panel
        self.names: set[str] = set()
        self.consts: dict[float, tuple[str, int]] = {}
        self.carriers: dict[tuple, tuple[str, int]] = {}

    def add(self, kind: str, base: str, params: dict | None = None, inputs: int = 1, outputs: int = 1,
            label: str = "") -> str:
        name = "ctl_" + _SAFE.sub("_", base)
        candidate, n = name, 1
        while candidate in self.names:
            n += 1
            candidate = f"{name}_{n}"
        self.names.add(candidate)
        self.panel.blocks.append(Block(candidate, kind, params or {}, inputs, outputs, label))
        return candidate

    def link(self, src: tuple[str, int], dst: tuple[str, int]) -> None:
        self.panel.links.append(Link(src, dst))

    def const(self, value: float) -> tuple[str, int]:
        if value not in self.consts:
            self.consts[value] = (self.add("const", f"k_{_num_name(value)}", {"value": float(value)}, 0, 1), 1)
        return self.consts[value]

    def one(self, kind: str, base: str, src: tuple[str, int], params: dict | None = None,
            label: str = "") -> tuple[str, int]:
        """A single-input, single-output block fed by ``src``."""
        name = self.add(kind, base, params, 1, 1, label)
        self.link(src, (name, 1))
        return name, 1

    def many(self, kind: str, base: str, srcs: list[tuple[str, int]], params: dict | None = None,
             label: str = "") -> tuple[str, int]:
        name = self.add(kind, base, params, len(srcs), 1, label)
        for i, s in enumerate(srcs, 1):
            self.link(s, (name, i))
        return name, 1

    def limited(self, src: tuple[str, int], lo, hi, base: str) -> tuple[str, int]:
        if lo is None and hi is None:
            return src
        return self.one("sat", base + "_sat", src, {"lo": lo, "hi": hi})

    def sum(self, base: str, terms: list[tuple[float, tuple[str, int]]], label: str = "") -> tuple[str, int]:
        """Signed sum; a single term is a gain of +-1."""
        if len(terms) == 1:
            sign, src = terms[0]
            return src if sign > 0 else self.one("gain", base, src, {"k": -1.0}, label)
        signs = "".join("+" if sign > 0 else "-" for sign, _ in terms)
        return self.many("sum", base, [src for _, src in terms], {"signs": signs}, label)

    def carrier(self, f: float, shape: str, delay: float) -> tuple[str, int]:
        key = (f, shape, delay)
        if key not in self.carriers:
            self.carriers[key] = (self.add("carrier", f"carrier_{len(self.carriers) + 1}",
                                           {"f": f, "shape": shape, "delay": delay}, 0, 1), 1)
        return self.carriers[key]


def _num_name(v: float) -> str:
    return _SAFE.sub("_", f"{v:g}")


# ---- transforms (amplitude invariant, the project's own conventions) -----------
def _vector(b: _Builder, base: str, srcs: list[tuple[str, int]], dq: bool) -> tuple[str, int]:
    return b.many("mux", base, srcs, {"n": len(srcs), "dq": dq})


def _scalars(b: _Builder, base: str, src: tuple[str, int], n: int, dq: bool) -> list[tuple[str, int]]:
    name = b.add("demux", base, {"n": n, "dq": dq}, 1, n)
    b.link(src, (name, 1))
    return [(name, i) for i in range(1, n + 1)]


def _abc_to_dq(b: _Builder, base: str, abc: tuple[str, int], theta: tuple[str, int]) -> tuple[str, int]:
    name = b.add("abc2dq", base, {}, 2, 1)
    b.link(abc, (name, 1))
    b.link(theta, (name, 2))
    return name, 1


def _dq_to_abc(b: _Builder, base: str, dq: tuple[str, int], theta: tuple[str, int]) -> tuple[str, int]:
    name = b.add("dq2abc", base, {}, 2, 1)
    b.link(dq, (name, 1))
    b.link(theta, (name, 2))
    return name, 1


def _function(b: _Builder, st, x: dict[str, tuple[str, int]],
              hold: tuple[str, int] | None = None) -> dict[str, tuple[str, int]]:
    """Output name -> port of one function block, built from the native
    transform blocks: Clarke is 3ph->RRF at angle 0, Park is the inverse
    Clarke (RRF->3ph at 0) followed by 3ph->RRF at theta, and so on."""
    kind, sid = st.data["fn"], st.id
    zero = b.const(0.0)
    if kind == "clarke":
        c = x["c"] if "c" in x else b.sum(f"{sid}_c", [(-1.0, x["a"]), (-1.0, x["b"])])
        abc = _vector(b, f"{sid}_abc", [x["a"], x["b"], c], False)
        alpha, beta = _scalars(b, f"{sid}_out", _abc_to_dq(b, sid, abc, zero), 2, True)
        return {"alpha": alpha, "beta": beta}
    if kind == "park":
        ab = _vector(b, f"{sid}_ab", [x["alpha"], x["beta"]], True)
        abc = _dq_to_abc(b, f"{sid}_abc", ab, zero)
        d, q = _scalars(b, f"{sid}_out", _abc_to_dq(b, sid, abc, x["theta"]), 2, True)
        return {"d": d, "q": q}
    if kind == "ipark":
        dq = _vector(b, f"{sid}_dq", [x["d"], x["q"]], True)
        abc = _dq_to_abc(b, sid, dq, x["theta"])
        alpha, beta = _scalars(b, f"{sid}_out", _abc_to_dq(b, f"{sid}_ab", abc, zero), 2, True)
        return {"alpha": alpha, "beta": beta}
    if kind == "iclarke":
        ab = _vector(b, f"{sid}_ab", [x["alpha"], x["beta"]], True)
        a, bb, c = _scalars(b, f"{sid}_out", _dq_to_abc(b, sid, ab, zero), 3, False)
        return {"a": a, "b": bb, "c": c}
    if kind == "svpwm":
        ab = _vector(b, f"{sid}_ab", [x["alpha"], x["beta"]], True)
        phases = _scalars(b, f"{sid}_abc", _dq_to_abc(b, sid, ab, zero), 3, False)
        top = b.many("minmax", f"{sid}_max", phases, {"op": "max"})
        bottom = b.many("minmax", f"{sid}_min", phases, {"op": "min"})
        offset = b.one("gain", f"{sid}_offset", b.sum(f"{sid}_span", [(1.0, top), (1.0, bottom)]), {"k": 0.5})
        half = b.const(0.5)
        out = {}
        for name, ph in zip(("da", "db", "dc"), phases):
            centred = b.sum(f"{sid}_{name}_ac", [(1.0, ph), (-1.0, offset)])
            scaled = b.many("product", f"{sid}_{name}_pu", [centred, x["vdc"]], {"ops": "*/"})
            out[name] = b.limited(b.sum(f"{sid}_{name}", [(1.0, scaled), (1.0, half)]), 0.0, 1.0, f"{sid}_{name}")
        return out
    if kind == "npc_pwm":
        ab = _vector(b, f"{sid}_ab", [x["alpha"], x["beta"]], True)
        phases = _scalars(b, f"{sid}_abc", _dq_to_abc(b, sid, ab, zero), 3, False)
        top = b.many("minmax", f"{sid}_max", phases, {"op": "max"})
        bottom = b.many("minmax", f"{sid}_min", phases, {"op": "min"})
        offset = b.one("gain", f"{sid}_offset", b.sum(f"{sid}_span", [(1.0, top), (1.0, bottom)]), {"k": 0.5})
        one = b.const(1.0)
        out = {}
        for p, ph in zip("abc", phases):
            terms = [(1.0, ph), (-1.0, offset)] + ([(1.0, x["offset"])] if "offset" in x else [])
            centred = b.sum(f"{sid}_{p}_ac", terms)
            # m = 2 (v - offset) / vdc in -1..1: the outer pair on its upper half, the inner on its lower
            m = b.one("gain", f"{sid}_{p}_m2", b.many("product", f"{sid}_{p}_pu", [centred, x["vdc"]], {"ops": "*/"}),
                      {"k": 2.0})
            out[p + "1"] = b.limited(m, 0.0, 1.0, f"{sid}_{p}1")
            out[p + "2"] = b.limited(b.sum(f"{sid}_{p}_up", [(1.0, m), (1.0, one)]), 0.0, 1.0, f"{sid}_{p}2")
        return out
    if kind == "sogi":
        # the two states of the ngspice deck (functions.spice_state_lines): native integrators whose
        # rates are Fcn blocks of the states and the input
        p = st.data.get("params", {})
        w, k = TWO_PI * p["frequency"], p["k"]
        alpha, beta = _state(b, f"{sid}_alpha"), _state(b, f"{sid}_beta")
        _dynamics(b, alpha, [beta, x["x"]], f"{w!r}*({k!r}*({{u3}}-{{u1}})-{{u2}})")
        _dynamics(b, beta, [alpha], f"{w!r}*{{u2}}")
        return {"alpha": alpha, "beta": beta}
    if kind == "power":
        g = st.data.get("params", {}).get("gain", 1.5)
        srcs = [x["v_alpha"], x["v_beta"], x["i_alpha"], x["i_beta"]]
        return {"p": b.many("fcn", f"{sid}_p", srcs, {"expr": f"{g!r}*(({{u1}})*({{u3}})+({{u2}})*({{u4}}))", "n": 4}),
                "q": b.many("fcn", f"{sid}_q", srcs, {"expr": f"{g!r}*(({{u2}})*({{u3}})-({{u1}})*({{u4}}))", "n": 4})}
    if kind in ("min", "max"):
        return {"y": b.many("minmax", sid, [x["a"], x["b"]], {"op": kind})}
    if kind == "wrap":
        expr = f"({{u1}}) - {TWO_PI!r}*floor(({{u1}})/{TWO_PI!r})"
        return {"y": b.one("fcn", sid, x["x"], {"expr": expr, "n": 1})}
    if kind == "enable":
        # the duty while enabled, else 0; the gates themselves are masked by build() (closed_loop.enables)
        on = b.many('compare', f'{sid}_en', [x["en"], b.const(LOGIC_THRESHOLD)])
        return {"y": _two_way(b, sid, on, x["d"], b.const(0.))}
    if kind in LOGIC:
        return {KINDS[kind].outputs[0]: _logic(b, sid, kind, x, st.data.get("params", {}))}
    if kind in SIGNAL:
        return {KINDS[kind].outputs[0]: _signal(b, sid, kind, x, st.data.get("params", {}), hold)}
    if kind == "mppt":
        raise ClosedLoopError(f"{sid}：MPPT 只在 ngspice 仿真和生成的 C 代码里实现；PLECS／Simulink 里请换成它们自带的 MPPT 方块"
                              "（或 C-Script，代码见生成的 C）")
    raise ClosedLoopError(f"{sid}：函数方块 {kind} 不能导出为原生控制方块")


# Fcn bodies both the PLECS Function block and the Simulink Fcn block read (no min/max, no sign():
# sqrt of a negative input reads it as 0 through (u + |u|)/2)
MATH_FCN = {"abs": "abs({u1})", "sqrt": "sqrt(({u1}+abs({u1}))/2)", "square": "({u1})*({u1})",
            "sin": "sin({u1})", "cos": "cos({u1})", "atan2": "atan2({u1}, {u2})"}


def _signal(b: _Builder, sid: str, kind: str, x: dict[str, tuple[str, int]], params: dict,
            hold: tuple[str, int] | None = None) -> tuple[str, int]:
    """A math, shaping or source block from native blocks: the same model as the ngspice deck
    (functions.spice_state_lines / expressions).  The rate limiter and the hold are an integrator
    settling with LATCH_TAU; a source is a function of the clock."""
    if kind in MATH_FCN:
        srcs = [x["y"], x["x"]] if kind == "atan2" else [x["x"]]
        return b.many("fcn", sid, srcs, {"expr": MATH_FCN[kind], "n": len(srcs)})
    if kind == "sign":
        zero = b.const(0.0)
        return b.sum(sid, [(1., b.many("compare", f"{sid}_pos", [x["x"], zero])),
                           (-1., b.many("compare", f"{sid}_neg", [zero, x["x"]]))])
    if kind == "deadzone":
        # x minus x limited to the band: 0 inside it, the excess outside
        inside = b.one("sat", f"{sid}_band", x["x"], {"lo": params["lower"], "hi": params["upper"]})
        return b.sum(sid, [(1., x["x"]), (-1., inside)])
    if kind in ("sinewave", "trianglewave"):
        clock = (b.add("clock", f"{sid}_clock", {}, 0, 1), 1)
        u = f"{params['frequency']!r}*{{u1}}+{params['phase'] / 360.0!r}"
        unit = (f"sin({TWO_PI!r}*({u}))" if kind == "sinewave" else
                f"(1-4*abs(({u}+0.25)-floor({u}+0.25)-0.5))")
        return b.one("fcn", sid, clock, {"expr": f"{params['offset']!r}+{params['amplitude']!r}*{unit}", "n": 1})
    if kind == "delay":
        # a transport delay of x - initial (its output starts at 0), plus initial
        init = params["initial"]
        moved = b.sum(f"{sid}_less", [(1., x["x"]), (-1., b.const(init))]) if init else x["x"]
        late = b.one("transport_delay", f"{sid}_line", moved, {"seconds": params["time"]})
        return b.sum(sid, [(1., late), (1., b.const(init))]) if init else late
    if kind in ("average", "rms"):
        # J = integral of (v - base); (J - J delayed by the window)/window is the mean of the last window
        init, T = params["initial"], params["window"]
        base = init * init if kind == "rms" else init
        v = b.one("fcn", f"{sid}_sq", x["x"], {"expr": "({u1})*({u1})", "n": 1}) if kind == "rms" else x["x"]
        j = _state(b, f"{sid}_int")
        b.link(b.sum(f"{sid}_less", [(1., v), (-1., b.const(base))]) if base else v, j)
        late = b.one("transport_delay", f"{sid}_line", j, {"seconds": T})
        mean = b.one("gain", f"{sid}_mean", b.sum(f"{sid}_gap", [(1., j), (-1., late)]), {"k": 1 / T})
        if base:
            mean = b.sum(f"{sid}_plus", [(1., mean), (1., b.const(base))])
        return mean if kind == "average" else b.one("fcn", sid, mean, {"expr": MATH_FCN["sqrt"], "n": 1})
    if kind == "peak":
        # as the ngspice deck: at each window's start q copies m for PEAK_GATE, then m restarts from x
        # for PEAK_GATE, then m follows x upwards only; the gates compare the time into the window
        T, init = params["window"], params["initial"]
        clock = (b.add("clock", f"{sid}_clock", {}, 0, 1), 1)
        into = b.one("fcn", f"{sid}_into", clock, {"expr": f"{{u1}}-{T!r}*floor({{u1}}/{T!r})", "n": 1})
        copy = b.many("compare", f"{sid}_copy", [b.const(PEAK_GATE), into])
        early = b.many("compare", f"{sid}_early", [b.const(2 * PEAK_GATE), into])
        m = _state(b, f"{sid}_max", init)
        up = b.many("compare", f"{sid}_up", [x["x"], m])
        # restart = early - copy; dm/dt = (1 - copy) (restart + up - restart up) (x - m)/tau
        _dynamics(b, m, [copy, early, up, x["x"]],
                  f"(1-{{u2}})*(({{u3}}-{{u2}})+{{u4}}-({{u3}}-{{u2}})*{{u4}})*({{u5}}-{{u1}})/{LATCH_TAU!r}")
        q = _state(b, f"{sid}_state", init)
        _dynamics(b, q, [copy, m], f"{{u2}}*({{u3}}-{{u1}})/{LATCH_TAU!r}")
        return q
    if kind == "sample":
        # as the ngspice deck: from the first period on, q tracks x (time constant a tenth of the
        # gate) during the first gate of each period and holds it for the rest
        T = 1.0 / params["frequency"]
        d = sample_gate(T)
        clock = (b.add("clock", f"{sid}_clock", {}, 0, 1), 1)
        into = b.one("fcn", f"{sid}_into", clock, {"expr": f"{{u1}}-{T!r}*floor({{u1}}/{T!r})", "n": 1})
        gate = b.many("compare", f"{sid}_gate", [b.const(d), into])
        started = b.many("compare", f"{sid}_started", [clock, b.const(T / 2)])
        q = _state(b, f"{sid}_state", params["initial"])
        _dynamics(b, q, [gate, started, x["x"]], f"{{u2}}*{{u3}}*({{u4}}-{{u1}})/{d / 10!r}")
        return q
    q = _state(b, f"{sid}_state", params.get("initial", 0.))
    if kind == "ratelimit":
        # dq/dt = (x - q)/tau limited to [-fall, rise]: native sum, gain and saturation into the integrator
        gap = b.sum(f"{sid}_gap", [(1., x["x"]), (-1., q)])
        pull = b.one("gain", f"{sid}_pull", gap, {"k": 1 / LATCH_TAU})
        rate = b.one("sat", f"{sid}_rate", pull, {"lo": -params["fall"], "hi": params["rise"]})
        if hold is not None:
            # a soft-start ramp of a disabled PWM goes back to its initial value (closed_loop.enable_holds)
            back = b.sum(f"{sid}_back", [(1., b.const(params.get("initial", 0.))), (-1., q)])
            rate = _two_way(b, f"{sid}_held", hold, rate, b.one("gain", f"{sid}_reset", back, {"k": 1 / LATCH_TAU}))
        b.link(rate, q)
        return q
    if kind == "hold":
        track = b.many("compare", f"{sid}_track", [x["track"], b.const(LOGIC_THRESHOLD)])
        _dynamics(b, q, [track, x["x"]], f"{{u2}}*({{u3}}-{{u1}})/{LATCH_TAU!r}")
        return q
    raise ClosedLoopError(f"{sid}：函数方块 {kind} 不能导出为原生控制方块")


def _two_way(b: _Builder, sid: str, moved, high, low) -> tuple[str, int]:
    """high while ``moved`` (0 or 1) is 1, else low."""
    stays = b.sum(f'{sid}_stays', [(1., b.const(1.)), (-1., moved)])
    return b.sum(sid, [(1., b.many('product', f'{sid}_high', [moved, high], {'ops': '**'})),
                       (1., b.many('product', f'{sid}_low', [stays, low], {'ops': '**'}))])


def _state(b: _Builder, name: str, initial: float = 0.) -> tuple[str, int]:
    """A continuous state (an integrator) whose rate a ``_dynamics`` block sets."""
    return (b.add('integrator', name, {'initial': initial}), 1)


def _dynamics(b: _Builder, q: tuple[str, int], sources: list[tuple[str, int]], expr: str) -> None:
    """dq/dt = expr, with {u1} the state itself and {u2}... the sources."""
    derivative = b.many('fcn', q[0] + '_rate', [q, *sources], {'expr': expr})
    b.link(derivative, q)


def _logic(b: _Builder, sid: str, kind: str, x: dict[str, tuple[str, int]], params: dict) -> tuple[str, int]:
    """A logic block from native compare, min/max and integrator blocks: the same model as the
    ngspice deck (functions.spice_state_lines), a stateful one settling with LATCH_TAU.  The rate
    expressions combine 0/1 compare outputs with + and * only (or = a + b - ab, and = ab), which
    the Simulink Fcn block reads as well as the PLECS one."""
    half = b.const(LOGIC_THRESHOLD)

    def bit(src, name):
        return b.many('compare', f'{sid}_{name}', [src, half])
    if kind == "compare":
        return b.many('compare', sid, [x["a"], x["b"]])
    if kind == "select":
        return _two_way(b, sid, bit(x["s"], "s"), x["a"], x["b"])
    if kind in ("and", "or"):
        bits = [bit(x[n], n) for n in ("a", "b", "c", "d") if n in x]
        return b.many('minmax', sid, bits, {'op': 'min' if kind == 'and' else 'max'})
    if kind == "not":
        return b.sum(sid, [(1., b.const(1.)), (-1., bit(x["x"], "x"))])
    q = _state(b, f'{sid}_state', params.get('initial', 0.))
    held = b.many('compare', f'{sid}_held', [q, half])
    tau = f'/{LATCH_TAU!r}'
    if kind == "hysteresis":
        on, off = params["on"], params["off"]
        if on > off:
            past_on = b.many('compare', f'{sid}_on', [x["x"], b.const(on)])
            within = b.many('compare', f'{sid}_off', [x["x"], b.const(off)])
        else:
            past_on = b.many('compare', f'{sid}_on', [b.const(on), x["x"]])
            within = b.many('compare', f'{sid}_off', [b.const(off), x["x"]])
        # next = past_on or (held and within the band)
        _dynamics(b, q, [past_on, held, within], f'({{u2}}+{{u3}}*{{u4}}-{{u2}}*{{u3}}*{{u4}}-{{u1}}){tau}')
    elif kind == "latch":
        if "r" in x:
            _dynamics(b, q, [bit(x["s"], "s"), held, bit(x["r"], "r")],
                      f'((1-{{u4}})*({{u2}}+{{u3}}-{{u2}}*{{u3}})-{{u1}}){tau}')
        else:
            _dynamics(b, q, [bit(x["s"], "s"), held], f'({{u2}}+{{u3}}-{{u2}}*{{u3}}-{{u1}}){tau}')
    elif kind == "timer":
        level = bit(x["x"], "x")
        timer = _state(b, f'{sid}_timer')
        # counts seconds while the input differs from the output, empties at once when they agree
        _dynamics(b, timer, [level, held],
                  f'({{u2}}-{{u3}})*({{u2}}-{{u3}})-(1-({{u2}}-{{u3}})*({{u2}}-{{u3}}))*{TIMER_DISCHARGE!r}*{{u1}}')
        due_on = b.many('compare', f'{sid}_on_due', [timer, b.const(params["on_delay"] - 1e-12)])
        due_off = b.many('compare', f'{sid}_off_due', [timer, b.const(params["off_delay"] - 1e-12)])
        _dynamics(b, q, [level, held, due_on, due_off],
                  f'({{u2}}*({{u3}}+{{u4}}-{{u3}}*{{u4}})+(1-{{u2}})*{{u3}}*(1-{{u5}})-{{u1}}){tau}')
    else:
        raise ClosedLoopError(f"{sid}：函数方块 {kind} 不能导出为原生控制方块")
    return b.limited(q, 0., 1., f'{sid}_out')


# ---- the controller ---------------------------------------------------------------
def _operator_inputs(b, loop, probes):
    """Keypad contacts drive the selector's tracking latch. The OC latch reads plant sensors."""
    signals = {}
    run = soft = None
    clock = None

    def table(name, points):
        nonlocal clock
        if len(points) == 1:
            return b.const(points[0][1])
        if clock is None:
            clock = (b.add('clock', 'operator_clock', inputs=0), 1)
        # Hold the last value. Lookup1D extrapolates its final slope.
        t, value = points[-1]
        return b.one('lookup', name, clock, {'points': points + [(t + (t - points[-2][0]), value)]})

    def button(name, times, width):
        points = [(0., 0.)]
        for t in times:
            points.extend([(t, 0.), (t + width / 100, 1.), (t + width, 1.), (t + width * 1.01, 0.)])
        return table(name, points)

    def state(name, initial=0.):
        return (b.add('integrator', name, {'initial': initial}), 1)

    def dynamics(q, sources, expr):
        derivative = b.many('fcn', q[0] + '_rate', [q, *sources], {'expr': expr})
        b.link(derivative, q)

    if sel := loop.selector:
        width, initial = sel['width'], sel['initial']
        key = button('selector_button', [t for t, _ in sel['press']], width)
        points = [(0., initial)]
        for t, position in sel['press']:
            if position != points[-1][1]:
                ready = t - min(width / 2, t / 2)
                start = max(0., ready - width / 100)
                if start > points[-1][0]:
                    points.append((start, points[-1][1]))
                points.append((ready, position))
        code = table('selector_code', points)
        held = b.many('compare', 'key_down', [key, b.const(.5)])
        q = state('selector_state', initial)
        dynamics(q, [held, code], f'{{u2}}*({{u3}}-{{u1}})/{LATCH_TAU!r}')
        signals.update({'selector.state': q, 'selector.button': key, 'selector.code': code})

    if prot := loop.protection:
        runs = {}
        for item in prot['items']:
            sensors = []
            for ref in item['sense']:
                out = probes[ref]
                sensors.append((1., (b.add('input', 'sense_' + ref, {'source': 'probe', 'ref': out['name'],
                                                                      'origin': out['origin']}, 0), 1)))
            tag = item['signal'].replace('.', '_')
            single = item['signal'] == 'protection'
            name = 'protection_sense' if single else tag + '_sense'
            low_pass = {'num': [1.], 'den': [item['filter'], 1.]}
            if item['combine'] == 'any':
                # each channel through its own filter, the largest compared
                each = [b.one('tf', f'{name}_{j}', port, low_pass) if item['filter'] else port
                        for j, (_, port) in enumerate(sensors, 1)]
                sense = b.many('minmax', name + '_max', each, {'op': 'max'})
            else:
                sense = b.sum('sense_sum' if single else tag + '_sense_sum', sensors)
                if item['filter']:
                    sense = b.one('tf', name, sense, low_pass)
            signals[item['signal'] + '.sense'] = sense
            if item['mode'] != 'latch':
                # The ngspice deck holds the gate off for the rest of the carrier period; the native
                # modulators have no per-period latch yet.  Said in the export, never left out quietly.
                b.panel.warnings.append(
                    f"{item['signal']}：逐周期限流（{item['trip']:g}）只在 ngspice 仿真里执行，PLECS 导出的门极没有这条关断；"
                    "动作值高于正常峰值时稳态读数（效率、纹波）不受影响，保护动作以 ngspice 波形为准")
                continue
            name = (lambda base: base) if single else (lambda base: f'{tag}_{base}')
            reset = button(name('reset_button'), item['press'], item['width'])
            trip = b.many('compare', name('overcurrent'), [sense, b.const(item['trip'])])
            q = state(name('protection_state'))
            latched = b.many('compare', name('tripped'), [q, b.const(.5)])
            if item['retry']:
                # hiccup timer: counts 1/s while tripped, empties at once when the latch clears
                timer = state(name('retry_timer'))
                dynamics(timer, [latched], f'{{u2}}-(1-{{u2}})*{RETRY_DISCHARGE!r}*{{u1}}')
                expired = b.many('compare', name('retry_due'), [timer, b.const(item['retry'])])
                reset = b.many('minmax', name('reset_any'), [reset, expired], {'op': 'max'})
                signals[item['signal'] + '.timer'] = timer
            pressed = b.many('compare', name('reset_pressed'), [reset, b.const(.5)])
            dynamics(q, [trip, latched, pressed], f'((1-{{u4}})*max({{u2}},{{u3}})-{{u1}})/{LATCH_TAU!r}')
            runs[id(item)] = b.limited(b.sum(name('run'), [(1, b.const(1)), (-1, q)]), 0., 1., name('run'))
            signals.update({item['signal'] + '.state': q, item['signal'] + '.reset': reset})
        latches = loop.latches()
        if latches:
            parts = [runs[id(item)] for item in latches]
            run = parts[0] if len(parts) == 1 else b.many('product', 'protection_run', parts, {'ops': '*' * len(parts)})
            if prot['restart']:
                soft = state('restart_ramp', 1.)
                dynamics(soft, [run], f'{{u2}}*min(max((1-{{u1}})*100,0),1)/{prot["restart"]!r}'
                         f'-(1-{{u2}})*{HOLD_RATE!r}*{{u1}}')
                soft = b.limited(soft, 0., 1., 'soft')
            signals['protection.runs'] = {bid: [runs[id(item)] for item in latches if bid in item['outputs']]
                                          for bid in loop.outputs}
            signals['protection.run_of'] = {item['signal']: runs[id(item)] for item in latches}
        if not prot['single'] and (first := prot['items'][0]['signal']):
            for part in ('state', 'reset', 'sense', 'timer'):
                if f'{first}.{part}' in signals:
                    signals[f'protection.{part}'] = signals[f'{first}.{part}']
    return signals, run, soft


def _protected_transfer(b, st, loop, src, run, permit, mode):
    """Expose filter memory so loss of run can discharge or clear each state."""
    from .closed_loop import _anti_windup, sections

    def linear(name, coefficients, inputs):
        terms = [(k, port) for k, port in zip(coefficients, inputs) if k]
        if not terms:
            return b.const(0.)
        expr = '+'.join(f'({k!r})*{{u{i}}}' for i, (k, _) in enumerate(terms, 1))
        return b.many('fcn', st.id + name, [port for _, port in terms], {'expr': expr})

    if mode == 'discrete':
        ts = loop.plan.ts
        def memory(name):
            return (b.add('delay', st.id + name, {'ts': ts}), 1)

        def store(state, value):
            enabled = b.many('product', state[0] + '_enabled', [value, permit], {'ops': '**'})
            b.link(enabled, state)

        src = b.one('dtf', st.id + '_sample', src, {'num': [1.], 'den': [1.], 'ts': ts})
        if st.kind == 'pi':
            d = st.data
            previous, integral = memory('_error_z'), memory('_integral_z')
            update = linear('_update', [1., d['c0'], d['c1']], [integral, src, previous])
            update = b.limited(update, st.lo, st.hi, st.id + '_integral')
            store(previous, src)
            store(integral, update)
            return b.limited(linear('_out', [d['kp'], 1.], [src, update]), st.lo, st.hi, st.id)

        # Keep the firmware's SOS cascade and feed its limited final output back into the section.
        cascade = st.data['sos']
        y = linear('_gain', [cascade.gain], [src])
        for i, section in enumerate(cascade.sections):
            u = y
            z1, z2 = memory(f'_{i}_z1'), memory(f'_{i}_z2')
            y = linear(f'_{i}_out', [section.b[0], 1.], [u, z1])
            if i == len(cascade.sections) - 1:
                y = b.limited(y, st.lo, st.hi, st.id)
            store(z1, linear(f'_{i}_next1', [section.b[1], -section.a[1], 1.], [u, y, z2]))
            store(z2, linear(f'_{i}_next2', [section.b[2], -section.a[2]], [u, y]))
        return y

    gain, stages = sections(loop.tf[st.id], st.id)
    y = linear('_gain', [gain], [src])
    limited = st.lo is not None or st.hi is not None
    antiwindup = _anti_windup(stages) if limited else None
    feedback = None
    for i, stage in enumerate(stages):
        num, den = stage.coeffs()
        order = len(den) - 1
        xs = [(b.add('integrator', f'{st.id}_{i}_x{j}', {'initial': 0.}), 1) for j in range(order)]
        # Scaled companion form in ascending state order (x0, x1).
        last = linear(f'_{i}_dx', [stage.w, *[-a * stage.w for a in den[:0:-1]]], [y, *xs])
        for j, x in enumerate(xs):
            rate = last if j + 1 == order else linear(f'_{i}_dx{j}', [stage.w], [xs[j + 1]])
            if antiwindup and antiwindup[0] == i:
                correction = b.add('sum', st.id + '_antiwindup', {'signs': '++'}, 2)
                b.link(rate, (correction, 1))
                feedback = (correction, 2)
                rate = (correction, 1)
            rate = b.many('fcn', x[0] + '_rate', [run, rate, x],
                          {'expr': f'{{u1}}*{{u2}}-(1-{{u1}})*{HOLD_RATE!r}*{{u3}}'})
            b.link(rate, x)
        y = linear(f'_{i}_out', [num[0], *[n - num[0] * a for n, a in zip(num[:0:-1], den[:0:-1])]], [y, *xs])
    out = b.limited(y, st.lo, st.hi, st.id)
    if feedback:
        i, factor = antiwindup
        rate = min([stages[i].w, *[.5 * s.w for s in stages[i + 1:]]]) / factor
        b.link(linear('_backcalc', [rate, -rate], [out, y]), feedback)
    return out


def build(loop: Loop, mode: str, switches: dict[str, tuple[str, dict]], probes: dict[str, dict],
          references: dict[str, str]) -> Panel:
    """``switches``: switch id -> (its gate signal's name, its PWM values);
    ``probes``: measurement name -> the circuit output it is read from;
    ``references``: controller input -> the drive-panel generator of its
    fixed value."""
    if mode not in MODES:
        raise ClosedLoopError(f"闭环控制器导出模式须为 {list(MODES)}，不是 {mode!r}")
    if loop.digital and not loop.digital.implicit:
        raise ClosedLoopError("digital 的逐拍量化模型请使用 ngspice 导出。Simulink/PLECS 的当前原生控制方块尚未实现该舍入与延迟模型")
    if peak := [bid for bid, cfg in loop.outputs.items() if cfg.get("modulation") == "peak_current"]:
        raise ClosedLoopError(f"{'、'.join(peak)}：峰值电流模式（电流比较 + RS 触发器 + 斜坡补偿）暂只在 ngspice 里仿真，"
                              "PLECS / Simulink 导出还没有这套方块；导出前请先改回 PWM（平均电流模式）")
    if shifted := [bid for bid, cfg in loop.outputs.items() if cfg.get("modulation") == "phase_shift"]:
        raise ClosedLoopError(f"{'、'.join(shifted)}：移相全桥的移相调制暂只在 ngspice 里仿真，PLECS / Simulink "
                              "导出还没有这个方块；在目标软件里用两路互差可调相位的 50 % 方波（如 PLECS 的 "
                              "Symmetrical PWM 加相位输入）自己接")
    if hyst := [bid for bid, cfg in loop.outputs.items() if cfg.get("modulation") == "hysteresis"]:
        raise ClosedLoopError(f"{'、'.join(hyst)}：滞环电流控制（滞环比较器直接驱动开关）暂只在 ngspice 里仿真，"
                              "PLECS / Simulink 导出还没有这套方块；导出前请先改回 PWM（平均电流模式），"
                              "或在目标软件里用 Relay（滞环继电器）方块自己接")
    pl = loop.plan
    panel = Panel(mode, pl.ts if mode == "discrete" else None)
    b = _Builder(panel)
    enabled = None
    if loop.digital and loop.digital.implicit:
        # Enable between sample hits so native solvers see the new value at Ts.
        enabled = (b.add("step", "first_sample", {"time": pl.ts / 2}, 0, 1), 1)
    sig: dict[str, tuple[str, int]] = {}
    run = soft = None
    if loop.selector or loop.protection:
        sig, run, soft = _operator_inputs(b, loop, probes)
    permit = b.many('compare', 'gates_enabled', [run, b.const(.5)]) if run else None
    runs = sig.pop('protection.runs', {})
    run_of = sig.pop('protection.run_of', {})
    ramped = restart_ramped(pl, loop.protection)
    holds = hold_terms(loop)
    every = tuple(p['signal'] for p in loop.latches())
    ens = set()

    def hold_level(sid):
        """0..1: whether anything this block serves still runs (closed_loop.hold_terms): per way,
        the covering latches' run times the EN level, the largest of the ways.  The EN signals are
        computed later in the plan, so they are read through placeholders."""
        ways = holds[sid]
        levels = []
        for i, (cover, en) in enumerate(ways):
            suffix = '' if len(ways) == 1 else str(i + 1)
            factors = [run_of[s] for s in cover]
            if en:
                ens.add(en)
                factors.append(b.limited((f"?en:{en}", 1), 0., 1., f'{sid}_en_level{suffix}'))
            levels.append(factors[0] if len(factors) == 1 else
                          b.many('product', f'{sid}_way{suffix}', factors, {'ops': '*' * len(factors)}))
        return levels[0] if len(levels) == 1 else b.many('minmax', f'{sid}_run_any', levels, {'op': 'max'})

    def rise(bid, ramp):
        """0..1 over ``ramp`` seconds from each enable (closed_loop.enable_ramp_lines)."""
        from .control.codegen import Step
        st = Step(f'{bid}_rise', 'fn', data={"fn": "ratelimit", "names": ["x"], "outs": [f'{bid}_rise.y'],
                                              "params": {"rise": 1 / ramp, "fall": HOLD_RATE, "initial": 0.}})
        return _function(b, st, {"x": b.const(1.)}, hold_level(bid))["y"]

    for bid in pl.inputs:
        cfg = loop.inputs[bid]
        follows = cfg.get("ramp_from") == "enable"
        if "probe" in cfg:
            out = probes[cfg["probe"]]
            port = (b.add("input", bid, {"source": "probe", "ref": out["name"], "origin": out["origin"]},
                          0, 1, bid), 1)
            if cfg.get("filter"):
                port = b.one("tf", f"{bid}_filter", port, {"num": [1.0], "den": [cfg["filter"], 1.0]}, bid)
        elif 'values' in cfg:
            port = b.one('lookup', bid, sig['selector.state'], {'points': list(enumerate(cfg['values']))}, bid)
            if cfg['ramp'] and not follows:
                ramp = (b.add('input', bid + '_ramp', {'source': 'signal', 'ref': references[bid]}, 0), 1)
                port = b.many('product', bid + '_ramped', [port, ramp], {'ops': '**'})
        else:
            port = (b.add("input", bid, {"source": "signal", "ref": references[bid]}, 0, 1, bid), 1)
        if follows:
            port = b.many('product', bid + '_ramped', [port, rise(bid, cfg['ramp'])], {'ops': '**'})
        if soft and 'probe' not in cfg and bid in ramped:
            port = b.many('product', bid + '_restart', [port, soft], {'ops': '**'})
        sig[bid] = port
    # a block read one sample late (code.blocks.<id>.delay) is read before it
    # is computed: its consumers link to the delay block, or in continuous
    # mode to a placeholder resolved once the block exists (as ngspice reads
    # the value directly)
    placeholders: dict[str, tuple[str, int]] = {}
    for st in pl.steps:
        if st.delay:
            if mode == "discrete":
                sig[st.id] = (b.add("delay", f"{st.id}_z", {"ts": pl.ts}, 1, 1, st.id), 1)
            else:
                sig[st.id] = placeholders[st.id] = (f"?{st.id}", 1)
                panel.warnings.append(f"{st.id}：code.blocks.{st.id}.delay 的一拍延时在连续模式下不建模（与 ngspice 相同）")
    for st in pl.steps:
        x = [sig[s] for s in st.srcs]
        if st.kind == "fn":
            if st.data["fn"] == "c":
                if mode != "discrete":
                    raise ClosedLoopError("C 代码方块需要离散控制器导出；请选择 discrete，采样率使用 code.fs")
                sources = x + ([enabled] if enabled else [])
                name = b.add("c", st.id, {**st.data, "ts": pl.ts, "enabled": bool(enabled)},
                             len(sources), len(st.data["outs"]), st.id)
                for i, source in enumerate(sources, 1):
                    b.link(source,(name,i))
                for i, signal in enumerate(st.data["outs"],1):
                    sig[signal] = (name,i)
                continue
            outs = _function(b, st, dict(zip(st.data["names"], x)),
                             hold_level(st.id) if st.id in holds else None)
            for signal in st.data["outs"]:
                sig[signal] = outs[signal.split(".", 1)[1]]
            continue
        if st.kind == "copy":
            port = x[0]
        elif st.kind == "select":
            # the drawn throw while sel is below one half, the other above
            port = _two_way(b, st.id, b.many('compare', f'{st.id}_moved', [x[0], b.const(SELECT_THRESHOLD)]),
                            x[1], x[2])
        elif st.kind == "limit":
            port = b.limited(x[0], st.lo, st.hi, st.id)
        elif st.kind == "sum":
            port = b.limited(b.sum(st.id, list(zip(st.signs, x)), st.id), st.lo, st.hi, st.id)
        elif st.kind == "gain":
            port = b.limited(b.one("gain", st.id, x[0], {"k": st.data["k"]}, st.id), st.lo, st.hi, st.id)
        elif st.kind in ("mul", "div"):
            ops = "*" * len(x) if st.kind == "mul" else "*" + "/" * (len(x) - 1)
            port = b.limited(b.many("product", st.id, x, {"ops": ops}, st.id), st.lo, st.hi, st.id)
        elif st.id in holds and holds[st.id] == [(every, None)]:
            # every latch stops everything it serves: the shared run and permit, as without ENs
            port = _protected_transfer(b, st, loop, x[0], run, permit, mode)
        elif st.id in holds:
            # cleared while every output it serves is stopped (closed_loop.hold_terms)
            level = hold_level(st.id)
            port = _protected_transfer(b, st, loop, x[0], level,
                                       b.many('compare', f'{st.id}_permit', [level, b.const(.5)]), mode)
        elif st.kind == "pi":
            port = _pi(b, st, loop, mode, x[0])
        elif st.kind == "sos":
            port = _sos(b, st, loop, mode, x[0], panel.warnings)
        else:
            raise ClosedLoopError(f"{st.id}：无法导出的控制步骤 {st.kind}")
        if st.delay and mode == "discrete":
            if permit:
                port = b.many('product', st.id + '_delay_enabled', [port, permit], {'ops': '**'})
            b.link(port, (sig[st.id][0], 1))
            continue
        if st.delay:
            placeholders[st.id] = port
            continue
        sig[st.id] = port
    def latch_mask(bid, name):
        """1 while every latch covering the output runs."""
        if len(runs.get(bid, [])) == len(loop.latches()):
            return permit
        covering = runs[bid]
        joint = covering[0] if len(covering) == 1 else b.many(
            'product', f'{bid}_run', covering, {'ops': '*' * len(covering)})
        return b.many('compare', f'{name}_enabled', [joint, b.const(.5)])

    lags: dict[str, tuple[str, float]] = {}
    for bid, cfg in loop.outputs.items():
        duty = sig[bid]
        if cfg.get("modulation") == "sps":
            _sps(b, panel, bid, cfg, switches, duty)
            continue
        if cfg.get("modulation") == "vco":
            masks = [b.many('compare', f'{bid}_en', [sig[loop.enables[bid]], b.const(.5)])] if bid in loop.enables else []
            if loop.protects(bid):
                masks.append(latch_mask(bid, bid))
            _vco(b, panel, bid, cfg, switches, duty, masks)
            continue
        if cfg.get("modulation") == "gate":
            _gate(b, panel, bid, cfg, switches, duty)
            continue
        bridge = bool(cfg["complement"])
        if cfg["model"] == "average":
            panel.warnings.append(f"{bid}：桥臂 {cfg['switches'] + cfg['complement']} 的 average 模型在原生库里没有对应方块，"
                                  f"按逐开关模型导出（三角载波、死区 {cfg['dead_time']:g} s）")
        drives = list(pwm_drives(cfg, switches))
        if edge := min(((v["rise"] + v["fall"]) / 2 for _, (_, v), _ in drives), default=0.):
            duty = b.one("tf", f"{bid}_edge", duty, {"num": [1.0], "den": [edge, 1.0]}, bid)
            lags[duty[0]] = (bid, edge)
        for sw, drive, low in drives:
            _modulator(b, panel, sw, drive, duty, bid, bridge, cfg["dead_time"], low)
            if bid in loop.enables:
                # the PWM block's EN input (closed_loop.enables) masks every gate of the output
                on = b.many('compare', f'{sw}_en', [sig[loop.enables[bid]], b.const(.5)])
                panel.exports[drive[0]] = b.many('product', sw + '_gated', [panel.exports[drive[0]], on],
                                                  {'ops': '**'})
            if loop.protects(bid):
                # Mask each actual gate, including the lower device's complementary PWM.
                panel.exports[drive[0]] = b.many('product', sw + '_protected',
                                                  [panel.exports[drive[0]], latch_mask(bid, sw)], {'ops': '**'})
    for out in probes.values():
        if out.get('kind') == 'control':
            port = sig[out['signal']]
            panel.exports[out['origin']] = placeholders[port[0][1:]] if port[0].startswith('?') else port
    for e in ens:
        placeholders[f"en:{e}"] = sig[e]
    for lk in panel.links:
        if lk.src[0].startswith("?"):
            lk.src = placeholders[lk.src[0][1:]]
    _keep_edge_lags(panel, lags)
    panel.warnings += [w for w in loop.warnings if (mode == "continuous" or w != CONTINUOUS_NOTE) and w != C_NOTE]
    if loop.digital and loop.digital.implicit:
        panel.warnings.append(C_NOTE)
    _drop_unread(panel)
    _layout(panel)
    return panel


def _drop_unread(panel: Panel) -> None:
    """Remove blocks whose every output nothing reads, then whatever only fed them.

    Some blocks are built before the mode decides whether they are needed: the
    gate permits (``gates_enabled``, ``<block>_permit``) are only read by the
    discrete state updates and by a gate mask.  Left in a continuous panel, each
    is a comparator with an unwired output, and PLECS refuses to run a schematic
    where a straight signal wire crosses such a terminal ("Unconnected terminals
    overlapped by other elements").  A block that drives nothing changes no
    signal, so the panel is the same controller without it.  A block with
    several outputs stays while any of them is read (a transform's unused axis)."""
    while True:
        read = {name for name, _ in panel.used()}
        unread = {b.name for b in panel.blocks if b.outputs and b.name not in read}
        if not unread:
            return
        panel.blocks = [b for b in panel.blocks if b.name not in unread]
        panel.links = [lk for lk in panel.links if lk.dst[0] not in unread]


def _pi(b: _Builder, st, loop: Loop, mode: str, src: tuple[str, int]) -> tuple[str, int]:
    limited = st.lo is not None or st.hi is not None
    d, ts = st.data, loop.plan.ts
    kp, ki = d["kp"], (d["c0"] + d["c1"]) / ts          # c0 + c1 = ki Ts for every method
    if mode == "continuous":
        zpk = loop.tf[st.id]
        if not limited:
            return b.one("tf", st.id, src, {"num": zpk.num(), "den": zpk.den()}, st.id)
        return b.one("pi", st.id, src, {"kp": kp, "ki": ki, "lo": st.lo, "hi": st.hi}, st.id)
    if limited:
        return b.one("dpi", st.id, src, {"kp": kp, "ki": ki, "lo": st.lo, "hi": st.hi,
                                          "ts": ts, "method": d["method"]}, st.id)
    # y = kp e + I, I += c0 e[k] + c1 e[k-1]:  (kp + c0 + (c1 - kp) z^-1) / (1 - z^-1)
    return b.one("dtf", st.id, src, {"num": [d["kp"] + d["c0"], d["c1"] - d["kp"]], "den": [1.0, -1.0], "ts": ts},
                 st.id)


def _sos(b: _Builder, st, loop: Loop, mode: str, src: tuple[str, int], warnings: list[str]) -> tuple[str, int]:
    limited = st.lo is not None or st.hi is not None
    if mode == "continuous":
        zpk = loop.tf[st.id]
        if len(zpk.zeros) > len(zpk.poles):
            raise ClosedLoopError(f"{st.id}：零点多于极点（含纯微分），原生传递函数方块无法实现；给微分项加滤波（pid 的 fd）")
        port = b.one("tf", st.id, src, {"num": zpk.num(), "den": zpk.den()}, st.id)
        integrator = any(abs(p) < 1e-6 for p in zpk.poles)
    else:
        d = st.data["z"]
        port = b.one("dtf", st.id, src, {"num": d.num(), "den": d.den(), "ts": loop.plan.ts}, st.id)
        integrator = any(abs(p - 1) < 1e-9 for p in d.poles)
    if limited and integrator:
        warnings.append(f"{st.id}：传递函数后接限幅，积分环节没有抗饱和（ngspice 模型有反算抗饱和，DSP 代码钳位节状态）")
    return b.limited(port, st.lo, st.hi, st.id)


def _vco(b: _Builder, panel: Panel, out: str, cfg: dict,
         switches: dict[str, tuple[str, dict]], command: tuple[str, int], masks=()) -> None:
    """One continuously integrated phase per output, including sampled control.
    ``masks`` (0 or 1: the output's EN, its latches) switch every gate off ahead of the dead time,
    while the phase keeps running (closed_loop.vco_lines).

    Delaying turn-on (min of each raw pulse and its time-delayed copy) keeps
    dead time in seconds when the command changes partway through a cycle.
    The complete SPICE validation has already checked group delays and timing.
    """
    frequency = b.limited(command, cfg["frequency_min"], cfg["frequency_max"], f"{out}_frequency")
    if panel.mode == "discrete":
        frequency = b.one("dtf", f"{out}_frequency_hold", frequency,
                          {"num": [1.0], "den": [1.0], "ts": panel.ts})
    delay = switches[cfg["switches"][0]][1]["delay"]
    enable = (b.add("step", f"{out}_enable", {"time": delay}, 0, 1), 1)
    rate = b.many("product", f"{out}_rate", [frequency, enable], {"ops": "**"})
    phase = b.one("tf", f"{out}_phase", rate, {"num": [1.0], "den": [1.0, 0.0]})
    wave = b.one("fcn", f"{out}_wave", phase, {"expr": f"sin({TWO_PI!r}*{{u1}})", "n": 1})
    zero = b.const(0.0)
    for suffix, group, inputs in (("high", cfg["switches"], [wave, zero]),
                                   ("low", cfg["complement"], [zero, wave])):
        if not group:
            continue
        raw = b.many("compare", f"{out}_{suffix}_raw", inputs)
        gate = b.many("product", f"{out}_{suffix}_enabled", [raw, enable, *masks], {"ops": "**" + "*" * len(masks)})
        if cfg["dead_time"]:
            delayed = b.one("pulse_delay", f"{out}_{suffix}_delay", gate, {"seconds": cfg["dead_time"]})
            gate = b.many("minmax", f"{out}_{suffix}_gate", [gate, delayed], {"op": "min"})
        for sw in group:
            panel.exports[switches[sw][0]] = gate
    panel.warnings.append(f"{out}：VCO 使用 Hz 限幅、共享连续相位和秒死区；原生开关采用理想边沿，"
                          "与 ngspice 的有限 rise/fall 边沿存在差别。")


def _gate(b: _Builder, panel: Panel, out: str, cfg: dict,
          switches: dict[str, tuple[str, dict]], command: tuple[str, int]) -> None:
    """A sampled switch state straight onto the gates, as closed_loop.gate_lines:
    on above the threshold, the complement group on at or below it, every turn-on
    delayed by dead_time. The command is already held by the discrete block."""
    continuous = panel.ts is None
    # a continuous controller's level (a bypass contactor) switches whenever it crosses the threshold
    _edge, dead = (None, cfg['dead_time']) if continuous else gate_timing(cfg, switches, panel.ts)
    threshold = b.const(GATE_THRESHOLD)
    high = b.many("compare", f"{out}_high_gate", [command, threshold])
    enabled = None if continuous else (b.add("step", f"{out}_enable", {"time": panel.ts}, 0, 1), 1)
    for suffix, group in (("high", cfg["switches"]), ("low", cfg["complement"])):
        if not group:
            continue
        gate = high
        if suffix == "low":
            gate = b.sum(f"{out}_low_gate", [(1, b.const(1)), (-1, high)])
        if enabled:
            gate = b.many("product", f"{out}_{suffix}_enabled", [gate, enabled], {"ops": "**"})
        if dead:
            delayed = b.one("pulse_delay", f"{out}_{suffix}_delay", gate, {"seconds": dead})
            gate = b.many("minmax", f"{out}_{suffix}_dead", [gate, delayed], {"op": "min"})
        for sw in group:
            panel.exports[switches[sw][0]] = gate
    panel.warnings.append(f"{out}：直接门极输出，命令大于 {GATE_THRESHOLD:g} 时 {', '.join(cfg['switches'])} 导通"
                          + (f"，{', '.join(cfg['complement'])} 取反" if cfg['complement'] else "")
                          + (f"，开通延迟 {dead:g} s 作死区" if dead else "")
                          + "；原生开关为理想边沿，ngspice 用开关 rise/fall 时间的边沿。")


EDGE_LAG_NOTE = "PWM 占空比经一阶滞后（开关边沿时间）再比较载波："
EDGE_LAG_WHY = ("；这些占空比不经任何状态直接读测量量。原生开关和比较器是理想的，测量量若随开关状态跳变（如电容 ESR 后的电压），"
                "比较器会在同一时刻来回翻转、仿真停在原地；ngspice 的开关有有限边沿，同一条路径也只按边沿速度变化")
# blocks whose output does not move at the instant their input does: a state (integrator, strictly
# proper transfer function, delay line) or a sampled block, which changes only at its sample hits
HOLDING = {"integrator", "dtf", "delay", "dpi", "c", "pulse_delay", "transport_delay"}


def _reads_plant_directly(panel: Panel, port: tuple[str, int]) -> bool:
    """Whether a plant measurement reaches ``port`` along a path without any holding block."""
    into: dict[str, list[str]] = {}
    for lk in panel.links:
        into.setdefault(lk.dst[0], []).append(lk.src[0])
    seen, todo = set(), [port[0]]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        blk = panel.block(name)
        if blk.kind == "input" and blk.params.get("source") == "probe":
            return True
        if blk.kind in HOLDING or blk.kind == "tf" and len(blk.params["num"]) < len(blk.params["den"]):
            continue
        todo += into.get(name, [])
    return False


def _keep_edge_lags(panel: Panel, lags: dict[str, tuple[str, float]]) -> None:
    """Each PWM duty that reads a plant measurement directly reaches the carrier compare through a
    first-order lag of one switch edge; the others go straight to it as before.

    The ngspice deck switches with finite edges (tanh gate, conductance over rise/fall), so a duty
    reading a measurement that jumps with the switch state (the node behind a capacitor's ESR, as an
    input-voltage feedforward divides by) moves only as fast as the edge.  A native solver's switches
    and comparators are ideal: the crossing flips the switch, the switch moves the duty back across the
    carrier, and both flip again at the same instant without end (PLECS stops advancing).  With the lag
    the duty moves at most (jump / edge) per second: once the carrier is faster nothing flips back, else
    it flips at edge pace until the carrier has passed.  A duty behind a state or a sampled block does
    not jump with the switch and needs none."""
    kept = []
    for name, (out, edge) in lags.items():
        duty = next(lk.src for lk in panel.links if lk.dst == (name, 1))
        if _reads_plant_directly(panel, duty):
            kept.append(f"{out} {edge:g} s")
            continue
        panel.blocks = [blk for blk in panel.blocks if blk.name != name]
        panel.links = [lk for lk in panel.links if lk.dst[0] != name]
        for lk in panel.links:
            if lk.src == (name, 1):
                lk.src = duty
    if kept:
        panel.warnings.append(EDGE_LAG_NOTE + "、".join(kept) + EDGE_LAG_WHY)


def _modulator(b: _Builder, panel: Panel, sw: str, drive: tuple[str, dict], duty: tuple[str, int], out: str,
               triangle: bool, dead: float, low: bool) -> None:
    """PWM of one switch from the controller's duty (0..1), as closed_loop.modulator."""
    signal, val = drive
    period = 1 / val["frequency"]
    if not triangle:
        carrier = b.carrier(val["frequency"], "saw", val["delay"])
        gate = b.many("compare", f"{sw}_pwm", [duty, carrier], {}, sw)
    else:
        carrier = b.carrier(val["frequency"], "tri", val["delay"])
        margin = dead / period
        edge = (val["rise"] + val["fall"]) / 2
        lo = margin + MIN_PULSE_EDGES * 2 * edge / period
        clamped = b.limited(duty, lo, 1 - lo, f"{out}_{sw}")
        if margin:
            shifted = b.sum(f"{sw}_shift", [(1.0, clamped), ((1.0 if low else -1.0), b.const(margin))])
        else:
            shifted = clamped
        gate = b.many("compare", f"{sw}_pwm", [carrier, shifted] if low else [shifted, carrier], {}, sw)
    if val["delay"] > 0:
        enable = (b.add("step", f"{sw}_enable", {"time": val["delay"]}, 0, 1), 1)
        gate = b.many("product", f"{sw}_gate", [gate, enable], {"ops": "**"})
    panel.exports[signal] = gate


# ---- placement -------------------------------------------------------------------
def _layout(panel: Panel) -> None:
    """Columns by signal depth, left to right; a column's blocks stacked in
    creation order.  Back edges (a loop inside the controller) are ignored,
    so every block has a finite depth."""
    into: dict[str, list[str]] = {b.name: [] for b in panel.blocks}
    for lk in panel.links:
        into[lk.dst[0]].append(lk.src[0])
    depth: dict[str, int] = {}
    for blk in panel.blocks:
        feeders = [depth[s] for s in into[blk.name] if s in depth]
        depth[blk.name] = 1 + max(feeders) if feeders else 0
    rows: dict[int, int] = {}
    for blk in panel.blocks:
        col = depth[blk.name]
        row = rows.get(col, 0)
        # Simulink keeps custom C state in separate delays below the C Function.
        rows[col] = row + 1 + (len(blk.params['c']['states']) if blk.kind == 'c' else 0)
        blk.pos = (col * COLUMN, row * ROW)
    panel.size = ((max(depth.values(), default=0) + 1) * COLUMN, max(rows.values(), default=0) * ROW)


def describe(panel: Panel) -> dict[str, Any]:
    """The manifest's record of the controller: JSON only."""
    return {"mode": panel.mode, "ts": panel.ts,
            "blocks": [{"name": b.name, "kind": b.kind, "label": b.label, "params": b.params,
                        "inputs": b.inputs, "outputs": b.outputs, "pos": list(b.pos)} for b in panel.blocks],
            "links": [{"from": list(lk.src), "to": list(lk.dst)} for lk in panel.links],
            "exports": {k: list(v) for k, v in panel.exports.items()},
            "warnings": list(panel.warnings)}


def _sps(b, panel, out, cfg, switches, command):
    from .sps import Timing, OUTPUTS, c_spec
    t = Timing(cfg['frequency'], cfg['phase_min'], cfg['phase_max'], cfg['dead_time'], cfg['samples_per_cycle'])
    names = [out + '.' + name for name in OUTPUTS]
    name = b.add('c', out+'_sps', {'names':['command'], 'outs':names, 'c':c_spec(t), 'ts':t.ts}, 1, 8, out)
    b.link(command, (name, 1))
    for i, sw in enumerate(cfg['switches'] + cfg['complement'], 1):
        panel.exports[switches[sw][0]] = (name, i)
    panel.warnings.append(f'{out}：SPS 理想离散门极，步长 {t.ts:g} s，死区向上量化为 {t.dead_ticks*t.ts:g} s。'
        '相移命令为弧度，正值副桥滞后；首周期关断；周期边界采样并作用于下一周期，'
        '每周期相移变化不超过 pi/2。原生模型尚须目标软件求解验收；ngspice 仅有连续单组受限实验模式，使用数值 PWL 边沿，不能代替原生验收。')
