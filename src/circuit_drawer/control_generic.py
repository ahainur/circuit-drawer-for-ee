"""A controller of any structure, written as loops, bound to a drawn circuit.

``add_control_loop(kind="generic")`` takes the controller the designer has in
mind, loop by loop, and turns it into an ordinary control table bound to the
circuit (``closed_loop``)::

    "loops": [
      {"name": "v", "ref": {"value": 36, "ramp": 0.005, "text": "$U_{o}^{*}$"},
       "feedback": {"probe": "v_out", "text": "$u_{o}$"},
       "controller": {"pi": {"kp": 0.05, "ki": 40}}, "limit": [0, 6.2]},
      {"name": "i", "ref": {"from": "v"}, "feedback": {"current": "L1"},
       "controller": {"pi": {"kp": 0.02, "ki": 300}}, "limit": [0, 0.72],
       "output": {"switches": ["S1"]}}
    ]

Every loop is drawn the way control papers draw it: its reference (a set
value, or the output of another loop or selector) and its measured feedback
meet at a summing junction (reference − feedback), then the controller, an
optional feed-forward sum, a limiter and, for a loop that drives switches, a
PWM block with the switches it drives written at the arrow.  A selector
(``{"name": "sel", "select": "min", "of": ["cv", "cc"]}``) is a MIN / MAX
block that lets the smaller or larger command win (constant current /
constant voltage charging).  An over-current or over-voltage trip
(``protection``) is simulated by the closed-loop latch and drawn as its own
chain: sensed signal → filter → comparator against the trip level → latch with
the reset button → "block the PWM" arrow, never folded into a box on the
reference path.  The layout comes from ``control.arrange`` (main path one row,
other chains above and below by the port they feed), so the diagram needs no
coordinates.  The figure and the simulation are the same table.

``logic`` adds switching decisions as their own small blocks (functions.py), e.g.
the reference moving to 12 V once the input is lost (a storage bank taking over a lost
input has its own kind: storage_bus with ``takeover: true``, where the circuit fits it).
The input-loss flag is set from the input terminal voltage: a flag set from the input
current alone never clears when the controller itself sets the input's share to 0 while
it is set (12-09 trial run: ``0.3 i_load - i_in`` tripped on a 5 -> 2 A load drop and
held the input off; control_rehearsal flags it)::

    "logic": [
      {"name": "lost", "kind": "hysteresis", "input": {"probe": "v_in"}, "on": 10.0, "off": 11.0},
      {"name": "vr", "kind": "select", "select": {"from": "lost"}, "high": 12.0, "low": 11.865}
    ],
    "loops": [{"name": "v", "ref": {"from": "vr"}, ...}]

A loop's ``output.enable`` (``{"from": logic name}``) draws an EN line into its
PWM block: while it is 0 the gates are off and every PI, compensator and soft-start
ramp that only feeds EN-gated PWMs is reset (closed_loop.enable_holds), so an
under-voltage lockout or a start after precharge restarts from rest and ramps up
again.  A compare / hysteresis / timer / latch / and / or / not item with
``output: {"switches": [...]}`` switches single switches straight from its level (a
precharge resistor's bypass, an input switch, a totem-pole PFC's line leg).

A loop's ref, feedforward, multiply_by, divide_by and a selector's of read a
logic item (or another loop) with ``{"from": name}``; a logic item's inputs are
written like a feedback (probe, current, voltage, value, text, gain, filter), a
plain number, or ``{"from": name}``.

``signals`` adds math, shaping and reference sources the same way (same names,
same ``{"from": name}``), e.g. three phase references for an inverter whose
amplitude the voltage loop sets::

    "signals": [
      {"name": "sa", "kind": "sinewave", "frequency": 50},
      {"name": "sb", "kind": "sinewave", "frequency": 50, "phase": -120},
      {"name": "soft", "kind": "ratelimit", "input": 12.0, "rise": 2400}
    ]

abs, sqrt, square, sin, cos, sign {input}; atan2 {y, x}; deadzone {input, lower,
upper}; ratelimit {input, rise, fall (default rise), initial}; hold {input,
track, initial}; sinewave / trianglewave {frequency, amplitude, phase (deg),
offset}; delay {input, time (s), initial}; average / rms {input, window (s),
initial}; peak {input, window (s, >= 1 ms), initial}.  A loop's feedback may read
one of them with {"from": name, "text": ...}, e.g. an inverter's output rms over one
line period setting the amplitude of its sine references::

      {"name": "vrms", "kind": "rms", "input": {"probe": "v_ab"}, "window": 0.02}
      {"name": "amp", "ref": 32.0, "feedback": {"from": "vrms", "text": "$U_{rms}$"}, ...}

sample {input, frequency, initial} is a zero-order hold.  The coordinate transforms
(functions.py, amplitude invariant) have several outputs, read as
``{"from": "name.output"}``: clarke {a, b, c (optional)} -> alpha, beta; iclarke
{alpha, beta} -> a, b, c; park {alpha, beta, theta} -> d, q; ipark {d, q, theta} ->
alpha, beta; svpwm {alpha, beta, vdc, output} -> da, db, dc, its optional output
``{"switches": [a, b, c upper], "complement": [lower ...]}`` driving the three legs;
wrap {input} keeps an angle in [0, 2 pi); integrator {input, gain} is k/s.  A chain
may return to where it started only through an integrator (a phase-locked loop:
vq -> PI loop + omega0 -> integrator -> wrap -> park's theta); the generated C reads
such an integrator one sample late.
"""
from __future__ import annotations

import copy
import math
import re
from fractions import Fraction

from .control_loops import DEAD, LoopError, _carrier_offset, _elements, _gate, _nets, _probe, _r, _sim, _transient
from .sim_setup import _HIGH_LOW
from .spice import STATE_EDGE, number
from .control.functions import KINDS as FN_KINDS, MPPT_METHODS, PEAK_GATE, PEAK_MIN_WINDOW

TF_TEXT = {"pi": "PI", "pid": "PID", "pr": "PR", "comp": "$G_{c}(s)$", "num": "$G_{c}(s)$", "lpf": "LPF"}
LOOP_KEYS = {"name", "title", "ref", "feedback", "controller", "controller_text", "limit", "controller_limit", "feedforward",
             "divide_by", "multiply_by", "output", "select", "of", "error", "droop", "active_damping"}
# logic item kind -> (its input keys, its parameter keys)
LOGIC_ITEMS = {
    "compare": (("a", "b"), ()),
    "hysteresis": (("input",), ("on", "off", "initial")),
    "timer": (("input",), ("on_delay", "off_delay", "initial")),
    "latch": (("set", "reset"), ("initial",)),     # reset optional: without it the latch stays set
    "and": (("inputs",), ()),
    "or": (("inputs",), ()),
    "not": (("input",), ()),
    "select": (("select", "high", "low"), ()),
}
LOGIC_REQUIRED = {"hysteresis": ("on", "off"), "timer": ()}
MAX_LOGIC = 16
# signals item kind -> (its input keys, its parameter keys); functions.py has the formulas
SIGNAL_ITEMS = {
    **{k: (("input",), ()) for k in ("abs", "sqrt", "square", "sin", "cos", "sign")},
    "atan2": (("y", "x"), ()),
    "deadzone": (("input",), ("lower", "upper")),
    "ratelimit": (("input",), ("rise", "fall", "initial")),
    "hold": (("input", "track"), ("initial",)),
    "sinewave": ((), ("frequency", "amplitude", "phase", "offset")),
    "trianglewave": ((), ("frequency", "amplitude", "phase", "offset")),
    "delay": (("input",), ("time", "initial")),
    **{k: (("input",), ("window", "initial")) for k in ("average", "rms", "peak")},
    "sample": (("input",), ("frequency", "initial")),
    "clarke": (("a", "b", "c"), ()),
    "iclarke": (("alpha", "beta"), ()),
    "park": (("alpha", "beta", "theta"), ()),
    "ipark": (("d", "q", "theta"), ()),
    "svpwm": (("alpha", "beta", "vdc"), ()),
    "npc_pwm": (("alpha", "beta", "vdc"), ()),
    "wrap": (("input",), ()),
    "integrator": (("input",), ("gain",)),
    "tf": (("input",), ("num", "den")),
    "notch": (("input",), ("frequency", "q")),
    "sogi": (("input",), ("frequency", "k")),
    "power": (("v_alpha", "v_beta", "i_alpha", "i_beta"), ("gain",)),
    "mppt": (("voltage", "current"), ("method", "frequency", "step", "initial", "limit", "adjusts")),
}
OPTIONAL_INPUTS = {("latch", "reset"), ("clarke", "c")}
# a transform's outputs, read as {"from": "name.output"}
MULTI_OUT = {k: FN_KINDS[k].outputs for k in ("clarke", "iclarke", "park", "ipark", "svpwm", "npc_pwm", "sogi", "power")}
# the transforms named by the frames they map between, as IEEE papers label them
TRANSFORM_TEXT = {"clarke": "abc/$\\alpha\\beta$", "iclarke": "$\\alpha\\beta$/abc", "park": "$\\alpha\\beta$/dq",
                  "ipark": "dq/$\\alpha\\beta$",
                  "svpwm": "SVPWM", "npc_pwm": "3L-PWM", "sogi": "SOGI", "power": "PQ calc."}
# a three-level modulator's own fields: the legs it drives and the neutral-point balance
NPC_OUTPUT_KEYS = {"legs", "dead_time", "frequency"}
NPC_BALANCE_KEYS = {"upper", "lower", "gain", "filter", "text", "gain_text"}
# a three-level leg's switch without an output capacitance gets this one: with both switches of a
# pair off, the node between them (on a clamp diode) has nothing else to hold it, and a hard
# commutation in rectifier operation (power into the DC side) then solves to kiloampere spikes that
# step the neutral point by 10-60 V within a few microseconds.  The series resistance keeps the four
# capacitances across the DC link from being a state constraint in the PLECS export; 1 ohm (a 1 ns
# branch) stalled ngspice on an LC-filtered inverter with the balance on, 100 ohm runs as fast as none.
NPC_COSS = {"output_capacitance": "1n", "output_capacitance_esr": "100"}
# Two switches each driven by its own logic output and in series as a bridge leg (a totem-pole PFC's line
# leg from two compares with a dead band around the zero crossing) are both off in the dead band, and the
# leg's midpoint then has nothing but the two body diodes to hold it: the 12-02 problem-two controller's
# switching run from zero stopped at the dead band's end (12-11).  The upper switch, where it has no output
# capacitance, gets this one, plain: through it and the bus capacitor the midpoint is held to both rails.
# Not the lower one as well: the two in series across the bus capacitor are a capacitor loop whose initial
# voltages (0 V each against a precharged bus) contradict each other at a run from zero (stopped at 49 us).
# Not with a series resistance as NPC_COSS: 100 ohm (or 10, or 1) left the midpoint floating at nanosecond
# edges, and the run continued from a checkpoint at a zero crossing (0.12 s) stopped in the dead band.
LOGIC_LEG_COSS = {"output_capacitance": "1n"}
# and both its switches change over a state switch's edge (spice.STATE_EDGE, as a timed contact), not a PWM
# edge: the line leg's dead band ends 80 ns after the PFC carrier's vertex at every zero crossing (50 Hz is
# 400 periods of 20 kHz), and with 50 ns edges the two commutations ran into each other (a run continued
# from 0.15 s stopped there)
LOGIC_LEG_EDGE = f"{STATE_EDGE * 1e6:g}u"
# A star point of three or more filter capacitors (each behind an inductor) that nothing else touches has
# no DC path; while the inverter is blocked (EN 0) the whole output network floats on it.  One of its
# capacitors gets this numerical reference to ground at that end, as pfc_inverter3 gives its own filter.
STAR_REFERENCE = "1e6"
FN_INPUT = {"input": "x"}      # a signals item's input key -> the function block's input of that name
SIGNAL_REQUIRED = {"deadzone": ("lower", "upper"), "ratelimit": ("rise",), "sinewave": ("frequency",),
                   "trianglewave": ("frequency",), "delay": ("time",), "average": ("window",),
                   "rms": ("window",), "peak": ("window",), "sample": ("frequency",), "tf": ("num", "den"),
                   "notch": ("frequency",), "sogi": ("frequency",), "mppt": ("frequency", "step", "limit")}
SECTIONS = {"logic": (LOGIC_ITEMS, LOGIC_REQUIRED), "signals": (SIGNAL_ITEMS, SIGNAL_REQUIRED)}
OUTPUT_KEYS = {"switches", "complement", "dead_time", "modulation", "frequency", "frequency_min", "phase",
               "frequency_max", "text", "block_text", "enable", "sense", "slope", "max_duty", "blanking", "band"}
PEAK_KEYS = ("sense", "slope", "max_duty", "blanking")     # modulation peak_current only
HYST_KEYS = ("sense", "band")                              # modulation hysteresis only
# logic kinds whose 0/1 output may enable a PWM block (output.enable) or switch a contactor (output)
GATE_KINDS = ("compare", "hysteresis", "timer", "latch", "and", "or", "not")
SIGNAL_KEYS = {"probe", "current", "voltage", "value", "ramp", "ramp_from", "values", "text", "gain", "gain_text", "filter", "notch",
               "sign"}
NOTCH_Q = 1.0       # a notch's default quality factor: width f0 / q between its -3 dB points
PROTECTION_KEYS = {"name", "mode", "sense", "combine", "trip", "filter", "reset", "outputs", "restart_ramp", "restart_inputs",
                   "blanking", "text", "kind"}
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,11}$")
MODULATION_TEXT = {"pwm": "PWM", "vco": "VCO", "gate": None, "peak_current": None, "hysteresis": None,
                   "phase_shift": "PS-PWM"}
MAX_LOOPS = 12


def _text_width(text: str) -> float:
    """A box wide enough for its printed text (layout units ~ cm at print size)."""
    plain = re.sub(r"\\[A-Za-z]+|[{}$^_]", "", text)
    wide = sum(1.0 if ord(ch) > 0x2e80 else 0.55 for ch in plain)
    return round(max(0.8, 0.25 + 0.26 * wide), 2)


def _constant_feedforward(ffs: list) -> float | None:
    """The sum of the feedforward terms when every one is a fixed number (value, optional gain and sign),
    else None: a measured, ramped or filtered term moves while running."""
    total = 0.0
    for ff in ffs:
        if not isinstance(ff, dict) or set(ff) - {"value", "gain", "sign", "text"} or "value" not in ff:
            return None
        value, gain = ff["value"], ff.get("gain", 1)
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (value, gain)):
            return None
        total += (-1 if ff.get("sign") == "-" else 1) * value * gain
    return total


def _controller_limit(n: str, item: dict, limit, ffs: list):
    """The controller's own clamp (its integrator stops there) in the controller's output units.

    With nothing after the controller it is the loop's limit.  When feedforward is added after it, the
    final limit is on controller + feedforward, so the controller's clamp has to leave the room the
    feedforward does not use: with a fixed feedforward d_ff the controller runs in [min - d_ff,
    max - d_ff], and the integrator stops exactly when the duty does.  (Clamping the controller at
    [min, max] itself, as before, kept a Boost with 0.60 duty feedforward from correcting downwards:
    duty >= 0.65, 50.1 V instead of 36 V.)  A measured feedforward moves, so the controller may correct
    by one full span of the limit either way, [min - max, max - min]; its integrator can then run past
    the duty's limit by up to that span (it recovers, the duty itself never leaves the limit).  After a
    multiplier or divider the controller's output is in other units (a current amplitude before x |v_ac|,
    a volt-second before / v_bus): its clamp cannot be derived and is asked for as controller_limit."""
    own = item.get("controller_limit")
    if own is not None:
        if (not isinstance(own, (list, tuple)) or len(own) != 2
                or not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in own) or not own[0] < own[1]):
            raise LoopError(f"{n}.controller_limit 写成 [下限, 上限]（控制器自身输出的范围，单位是控制器输出的单位），下限小于上限")
        return list(own)
    if limit is None:
        return None
    if item.get("multiply_by") is not None or item.get("divide_by") is not None:
        raise LoopError(
            f"{n} 的 limit 加在乘除之后，单位和控制器输出不同，推不出控制器自己的限幅：再写 {n}.controller_limit = "
            "[下限, 上限]，按控制器输出的单位（例：电压环输出电流幅值，乘 |v_ac| 后限幅，controller_limit 写电流幅值范围 [0, 12]；"
            "输出伏秒量、除以母线电压得占空比，controller_limit 写 [0, 最大母线电压 × 最大占空比]）。积分在这个范围外停住")
    if not ffs:
        return list(limit)
    fixed = _constant_feedforward([{"value": ff} if isinstance(ff, (int, float)) and not isinstance(ff, bool)
                                   else ff for ff in ffs])
    if fixed is not None:
        return [limit[0] - fixed, limit[1] - fixed]
    span = limit[1] - limit[0]
    return [-span, span]


GREEK = ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "lambda", "mu", "nu",
         "xi", "pi", "rho", "sigma", "tau", "phi", "chi", "psi", "omega", "Gamma", "Delta", "Theta",
         "Lambda", "Phi", "Psi", "Omega")


def _symbol(name: str) -> str:
    """Probe name -> printed symbol: v_out -> $v_{out}$, iL -> $i_{L}$, omega_m -> $\\omega_{m}$."""
    head, _, tail = name.partition("_")
    if head in GREEK:
        head = "\\" + head
    elif not tail and len(head) > 1:
        head, tail = head[0], head[1:]
    return f"${head}_{{{tail}}}$" if tail else f"${head}$"


def _star(text: str) -> str:
    """$v_{o}$ -> $v_{o}^{*}$, the reference of a measured signal."""
    if text.startswith("$") and text.endswith("$"):
        return text[:-1] + "^{*}$"
    return text + "*"


class _Builder:
    def __init__(self, table: dict, model: str):
        self.table = table
        self.sim = _sim(table)
        self.nets = _nets(table)
        self.els = _elements(table)
        self.model = model
        self.blocks: list[dict] = []
        self.links: list[dict] = []
        self.tf: dict = {}
        self.notches: list[tuple[str, float]] = []     # (where, f0) of every notch drawn, for the notes
        self.limits: dict = {}
        self.anchors: set = set()      # the first block of each loop: its error junction, as a rule
        self.functions: dict = {}
        self.inputs: dict = {}
        self.external: list[str] = []
        self.parts: list[list[str]] = []      # block ids of each protection chain, drawn below the loops
        self.ids: set[str] = set()
        self.out_port: dict[str, str] = {}    # loop or logic name -> the port carrying its output
        self.out_text: dict[str, str] = {}    # loop or logic name -> its printed name
        self.multi: dict[str, tuple] = {}     # transform name -> its outputs (read as name.output)
        self.pending: list[tuple] = []         # integrator inputs linked once every item is drawn
        self.current: str | None = None        # the loop / logic / signals item being drawn
        self.owner: dict[str, str | None] = {}  # block id -> the item that drew it (None: protection)

    def port_of(self, ref: str, what: str) -> str:
        """The port carrying ``ref``: a loop, logic or signals name, or name.output of a transform."""
        if ref in self.out_port:
            return self.out_port[ref]
        base, _, out = ref.partition(".")
        if base in self.multi:
            outs = "、".join(f"{base}.{o}" for o in self.multi[base])
            raise LoopError(f"{what}：{base} 有几个输出，from 写 {outs} 之一" if not out else
                            f"{what}：{base} 没有输出 {out}，可写 {outs}")
        if out and base in self.out_port:
            raise LoopError(f"{what}：{base} 只有一个输出，from 直接写 {base}")
        raise LoopError(f"{what}：from 写环名或 logic、signals 里的名字，{ref!r} 不是")

    # ------------------------------------------------------------ table pieces
    def block(self, bid: str, kind: str, text: str | None = None, **extra) -> str:
        if bid in self.ids:
            raise LoopError(f"方块编号 {bid} 重复：环的 name 不要相同")
        self.ids.add(bid)
        self.owner[bid] = self.current
        item = {"id": bid, "type": kind, **extra}
        if text is not None:
            item["text"] = text
        if kind in ("block", "tag", "limiter", "compare") and "size" not in item:
            item["size"] = [_text_width(text or ""), 0.6] if kind != "limiter" else [0.8, 0.6]
        self.blocks.append(item)
        return bid

    def link(self, src: str, dst: str, label: str | None = None) -> None:
        item = {"from": src, "to": dst}
        if label:
            item.update(label=label, label_at=0.5)
        self.links.append(item)

    def switch_text(self, ids: list[str]) -> str:
        """The switches as the circuit labels them: $S_{1}, S_{2}$."""
        from .protection_chain import switch_text
        return switch_text(ids, {sid: self.els.get(sid, {}).get("label") for sid in ids})

    # ------------------------------------------------------------ measured signals
    def probe_of(self, spec: dict, what: str) -> str:
        """The simulation probe a measured signal reads, added when it is given by part."""
        probes = {p["name"]: p for p in self.sim.get("probes", [])}
        if "probe" in spec:
            name = spec["probe"]
            if name not in probes:
                raise LoopError(f"{what}：没有名为 {name!r} 的测量通道，已有 {sorted(probes)}；"
                                "或写 {\"current\": 器件} / {\"voltage\": 器件 或 [正端, 负端]}")
            # a motor's channels (phase current, speed, rotor angle) are measurements too: a speed loop,
            # the rotor angle into a Park block
            if probes[name].get("kind") not in ("voltage", "current", "control", "motor"):
                raise LoopError(f"{what}：{name} 是 {probes[name].get('kind')} 通道，反馈要电压、电流或电机量")
            return name
        if "current" in spec:
            part = spec["current"]
            if part not in self.els:
                raise LoopError(f"{what}：图中没有器件 {part}")
            return _probe(self.sim, {"name": f"i_{part}", "kind": "current", "element": part})
        if "voltage" in spec:
            where = spec["voltage"]
            if isinstance(where, str):
                if where not in self.els or set(self.els[where]["pins"]) != {"a", "b"}:
                    raise LoopError(f"{what}：voltage 写两端器件的编号（取 a 端对 b 端），或 [\"器件.端\", \"器件.端\"]")
                pos, neg = f"{where}.a", f"{where}.b"
                name = f"v_{where}"
            elif isinstance(where, (list, tuple)) and len(where) == 2:
                pos, neg = where
                name = f"v_{str(pos).split('.')[0]}"
            else:
                raise LoopError(f"{what}：voltage 写器件编号或 [正端, 负端]")
            for pin in (pos, neg):
                if pin not in self.nets:
                    raise LoopError(f"{what}：{pin} 不是图中的器件端子（写成 器件.端，如 Co.a）")
            return _probe(self.sim, {"name": name, "kind": "voltage", "positive": pos, "negative": neg})
        raise LoopError(f"{what}：要写 probe（已有测量通道）、current（器件电流）或 voltage（器件两端电压）")

    def signal(self, spec, what: str, bid: str, *, reference: bool, default_text: str | None = None,
               side: str = "e") -> str:
        """A tag for a set value or a measured signal, with its gain and filter blocks.

        Returns the port that carries the signal onward."""
        if isinstance(spec, dict) and "from" in spec:
            if set(spec) - {"from", "text"}:
                raise LoopError(f"{what}：引用别的环或逻辑时只写 from（和 text）")
            return self.port_of(spec["from"], what)
        if isinstance(spec, (int, float)) and not isinstance(spec, bool):
            spec = {"value": spec}
        if isinstance(spec, str):
            spec = {"probe": spec}
        if not isinstance(spec, dict):
            raise LoopError(f"{what}：写成数值、测量通道名或 {{...}}")
        unknown = set(spec) - SIGNAL_KEYS
        if unknown:
            raise LoopError(f"{what}：不认识的字段 {sorted(unknown)}，可用 {sorted(SIGNAL_KEYS)}")
        if "value" in spec or "values" in spec:
            entry = {k: spec[k] for k in ("value", "values", "ramp", "ramp_from") if k in spec}
            for k in ("value", "ramp"):
                if k in entry and not isinstance(entry[k], (int, float)):
                    raise LoopError(f"{what}.{k} 要是数值")
            # without a text a set value prints as its number (36), a schedule as its name, upright:
            # the block id (softx) in math italics reads as a product of letters
            text = (spec.get("text") or default_text
                    or (f"${_tex(spec['value'])}$" if isinstance(spec.get("value"), (int, float))
                        else f"$\\mathrm{{{bid}}}$"))
            style = "ref" if reference else "plain"
        else:
            probe = self.probe_of(spec, what)
            entry = {"probe": probe}
            text = spec.get("text") or default_text or _symbol(probe)
            style = "meas"
        self.inputs[bid] = entry
        self.block(bid, "tag", text, style=style)
        port = f"{bid}.{side}"   # a tag right below (or above) the port it feeds when nothing comes between
        if spec.get("filter") or spec.get("notch") or spec.get("gain") not in (None, 1, 1.0):
            port = f"{bid}.e"
        if spec.get("notch") is not None:
            f0, q = _notch_spec(spec["notch"], f"{what}.notch")
            nid = _notch_block(self, bid + "n", f0, q, None)
            self.link(port, f"{nid}.w")
            port = f"{nid}.e"
        if spec.get("filter"):
            fc = float(spec["filter"])
            if not fc > 0:
                raise LoopError(f"{what}.filter 是测量滤波的截止频率（Hz），要为正")
            fid = self.block(bid + "f", "block", "LPF")
            self.tf[fid] = {"lpf": {"fc": _r(fc)}}
            self.link(port, f"{fid}.w")
            port = f"{fid}.e"
        if spec.get("gain") not in (None, 1, 1.0):
            k = spec["gain"]
            if not isinstance(k, (int, float)) or isinstance(k, bool) or k == 0:
                raise LoopError(f"{what}.gain 是采样增益，要为非零数值")
            gid = self.block(bid + "k", "block", spec.get("gain_text") or _gain_text(k))
            self.tf[gid] = {"gain": _r(k, 6)}
            self.link(port, f"{gid}.w")
            port = f"{gid}.e"
        return port


def _np_balance(b: "_Builder", name: str, spec: dict) -> str:
    """A three-level modulator's neutral-point balance, the port of its zero-sequence offset:
    upper − lower capacitor voltage (Σ), an optional LPF, then the gain K_np, into the
    modulator from below."""
    upper = b.signal(spec["upper"], f"signals.{name}.balance.upper", f"{name}vu", reference=False, side="e")
    lower = b.signal(spec["lower"], f"signals.{name}.balance.lower", f"{name}vl", reference=False, side="n")
    sid = b.block(f"{name}np", "sum", signs={"w": "+", "s": "-"})
    b.link(upper, f"{sid}.w")
    b.link(lower, f"{sid}.s")
    port = f"{sid}.e"
    if spec.get("filter"):
        fid = b.block(f"{name}nf", "block", "LPF")
        b.tf[fid] = {"lpf": {"fc": _r(float(spec["filter"]))}}
        b.link(port, f"{fid}.w")
        port = f"{fid}.e"
    gid = b.block(f"{name}nk", "block", spec.get("gain_text") or "$K_{np}$")
    b.tf[gid] = {"gain": _r(spec["gain"], 6)}
    b.link(port, f"{gid}.w", spec.get("text") or "$\\Delta u_{C}$")
    return f"{gid}.e"


def _notch_spec(spec, what: str) -> tuple[float, float]:
    """(f0, q) of a measured signal's notch: a frequency in Hz or {frequency, q}."""
    if isinstance(spec, (int, float)) and not isinstance(spec, bool):
        spec = {"frequency": spec}
    help_ = (f"{what} 写陷掉的频率（Hz，如 100）或 {{\"frequency\": 100, \"q\": 1}}"
             "（q 品质因数，默认 1，越大陷得越窄）")
    if not isinstance(spec, dict) or set(spec) - {"frequency", "q"} or "frequency" not in spec:
        raise LoopError(help_)
    f0, q = spec["frequency"], spec.get("q", NOTCH_Q)
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or not x > 0 for x in (f0, q)):
        raise LoopError(help_)
    return float(f0), float(q)


def _notch_block(b: "_Builder", bid: str, f0: float, q: float, text: str | None) -> str:
    """A notch (s^2 + w0^2) / (s^2 + w0 s / q + w0^2) drawn as a box marked Notch with its
    frequency under it, as a measuring block's window."""
    w0 = 2 * math.pi * f0
    shown = text or "Notch"
    label = f"$f_{{n}}={_tex(f0)}$ Hz" + ("" if q == NOTCH_Q else f", $Q={_tex(q)}$")
    bid = b.block(bid, "block", shown, size=[max(_text_width(shown), 1.1), 0.6], label=label)
    b.tf[bid] = {"num": [1, 0, _r(w0 * w0, 9)], "den": [1, _r(w0 / q, 9), _r(w0 * w0, 9)]}
    b.notches.append((bid, f0))
    return bid


def _phase_text(deg: float) -> str:
    return f"${_tex(round(deg, 3))}^{{\\circ}}$"


def _phases(interleave, driven: dict, rates: dict) -> dict[str, float]:
    """Carrier phase in degrees of each loop whose output has one: output.phase, or 360 k / n along an
    interleave group (several converters or phases sharing one input and output: their ripple currents
    cancel in part and the ripple frequency seen by the shared capacitors is n times the switching one)."""
    phases: dict[str, float] = {}
    fixed = ("pwm", "peak_current")
    for n, out in driven.items():
        if "phase" not in out:
            continue
        ph = out["phase"]
        if isinstance(ph, bool) or not isinstance(ph, (int, float)) or not math.isfinite(ph) or not 0 <= ph < 360:
            raise LoopError(f"{n}.output.phase 是载波相位（度），0 ≤ phase < 360，如 180")
        if out.get("modulation", "pwm") not in fixed:
            raise LoopError(f"{n}.output.phase 只用于定频调制（pwm、peak_current）")
        phases[n] = float(ph)
    if interleave is None:
        return phases
    help_ = ('interleave 按顺序列几路交错的环名（各路载波依次错开 360°/n），如 ["i1", "i2", "i3"]；'
             '几组各自交错写成 [["i1", "i2"], ["i3", "i4"]]')
    if not isinstance(interleave, list) or not interleave:
        raise LoopError(help_)
    groups = interleave if all(isinstance(g, list) for g in interleave) else [interleave]
    seen: set[str] = set()
    for g in groups:
        if len(g) < 2 or not all(isinstance(x, str) for x in g):
            raise LoopError(help_)
        for x in g:
            if x not in driven:
                raise LoopError(f"interleave 里的 {x!r} 不是驱动开关的环（要写 output.switches）")
            if x in seen:
                raise LoopError(f"interleave 里 {x} 出现了两次")
            if "phase" in driven[x]:
                raise LoopError(f"{x} 在 interleave 里，相位自动算，不要再写 output.phase")
            if driven[x].get("modulation", "pwm") not in fixed:
                raise LoopError(f"interleave 只用于定频调制（pwm、peak_current），{x} 是 {driven[x]['modulation']}")
            seen.add(x)
        if len({rates[x] for x in g}) > 1:
            raise LoopError(f"interleave {g} 里各环的开关频率要相同（现在是 "
                            f"{'、'.join(f'{rates[x]:g}' for x in g)} Hz）")
        for k, x in enumerate(g):
            phases[x] = 360.0 * k / len(g)
    return phases


def _peak_drawing(b: "_Builder", n: str, out: dict, drive: str, enable: str | None = None) -> dict:
    """Draw a peak-current-mode output after its command block (protection_chain.peak_chain) and
    return closed_loop's fields for it (closed_loop.peak_lines runs the same chain).  ``enable``:
    the port of the logic signal its flip-flop's EN pin reads."""
    from .protection_chain import peak_chain
    specs = out["sense"] if isinstance(out["sense"], list) else [out["sense"]]
    if len(specs) > 3:
        raise LoopError(f"{n}.output.sense：最多三个电流相加")
    names, labels = [], {}
    for j, spec in enumerate(specs, 1):
        spec = {"probe": spec} if isinstance(spec, str) else spec
        if not isinstance(spec, dict):
            raise LoopError(f"{n}.output.sense：写测量通道名、{{\"current\": 器件}} 或 {{\"probe\": 名, \"text\": 图上文字}}")
        if set(spec) - {"probe", "current", "voltage", "text"}:
            raise LoopError(f"{n}.output.sense 只写 probe／current（和 text）")
        name = b.probe_of(spec, f"{n}.output.sense")
        names.append(name)
        labels[name] = spec.get("text") or _symbol(name)
    blocked = out.get("text") or b.switch_text([*out["switches"], *out.get("complement", [])])
    blocks, links = peak_chain(drive, sense_texts=[labels[x] for x in names], slope=out["slope"], blocked=blocked,
                               enable=enable)
    _name_enable(links, out)
    for bid, kind, text, extra in blocks:
        b.block(bid, kind, text, **extra)
        # the comparator and flip-flop are the converter's analog current loop, not controller code
        b.external.append(bid)
    b.links.extend(links)
    fields = {"sense": names, "slope": out["slope"], "sense_labels": labels}
    for k in ("max_duty", "blanking"):
        if out.get(k) is not None:
            fields[k] = out[k]
    # the same check the simulation makes, so what is drawn runs
    from .closed_loop import ClosedLoopError, _peak_fields
    try:
        _peak_fields(fields, f"{n}.output", [p["name"] for p in b.sim.get("probes", [])], list(out["switches"]),
                     list(out.get("complement") or []), b.sim.get("components", {}))
    except ClosedLoopError as exc:
        raise LoopError(str(exc)) from None
    return fields


def _name_enable(links: list[dict], out: dict) -> None:
    """The caller's own text on a chain's EN line (output.enable.text) in place of the default."""
    text = (out.get("enable") or {}).get("text")
    if text:
        links[-1].update(label=text, label_at=0.5)


def _check_peak(n: str, item: dict, out: dict, model: str) -> None:
    """A peak-current-mode output, as far as the drawing needs it (closed_loop checks the rest)."""
    if model == "average":
        raise LoopError(f"{n}.output：峰值电流模式要逐周期比较开关电流，只用开关模型（model switching）")
    if "select" in item:
        raise LoopError(f"{n}.output：选择器（select）不能直接输出峰值电流模式；把峰值电流模式写在一个分配环上："
                        f"{{\"name\": ..., \"ref\": {{\"from\": \"{n}\"}}, \"limit\": [0, 5], \"output\": {{...}}}}")
    lim = item.get("limit")
    if lim is None:
        raise LoopError(f"{n}.output：峰值电流模式的环要写 limit，如 [0, 5]：环的输出是峰值电流指令（A），"
                        "上限就是逐周期限流值")
    hi = lim[1] if isinstance(lim, (list, tuple)) and len(lim) == 2 else None
    if isinstance(hi, (int, float)) and not isinstance(hi, bool) and not hi > 0:
        raise LoopError(f"{n}.limit：峰值电流模式的上限是逐周期限流值（A），要为正，如 [0, 5]")
    if out.get("sense") in (None, [], ""):
        raise LoopError(f"{n}.output.sense：峰值电流模式比较的电流，写测量通道名（如 \"i_L\"）、"
                        "{\"current\": \"L1\"}，或它们的列表（取和）")
    if out.get("slope") is None:
        raise LoopError(f"{n}.output.slope：斜坡补偿斜率（A/s）：占空比可能超过 50% 时取电感电流下降斜率的一半以上"
                        "（Boost 为 (Uo − Uin)/(2L)），否则次谐波振荡；占空比始终低于 50% 可写 0")
    if out.get("block_text") is not None:
        raise LoopError(f"{n}.output.block_text：峰值电流模式画成比较器 + RS 触发器，没有 PWM 方块可改字")


def _check_phase_shift(n: str, out: dict, model: str) -> None:
    """A phase-shift full-bridge output, as far as the drawing needs it (closed_loop checks the rest)."""
    if model == "average":
        raise LoopError(f"{n}.output：移相调制只用开关模型（model switching）：输出是两个桥臂的相位差")
    if len(out["switches"]) != 2 or len(out.get("complement") or []) != 2:
        raise LoopError(f"{n}.output：移相全桥写 switches [超前臂上管, 滞后臂上管]、complement [超前臂下管, 滞后臂下管]，"
                        "环的输出是有效占空比 0～1（超前臂上管比滞后臂上管晚 占空比 × 180° 开通）")


def _hyst_drawing(b: "_Builder", n: str, out: dict, drive: str, enable: str | None = None) -> dict:
    """Draw a hysteresis-current-control output after its command block (protection_chain.
    hysteresis_chain) and return closed_loop's fields for it (closed_loop.hysteresis_lines)."""
    from .protection_chain import hysteresis_chain
    specs = out["sense"] if isinstance(out["sense"], list) else [out["sense"]]
    if len(specs) > 3:
        raise LoopError(f"{n}.output.sense：最多三个电流相加")
    names, labels = [], {}
    for spec in specs:
        spec = {"probe": spec} if isinstance(spec, str) else spec
        if not isinstance(spec, dict):
            raise LoopError(f"{n}.output.sense：写测量通道名、{{\"current\": 器件}} 或 {{\"probe\": 名, \"text\": 图上文字}}")
        if set(spec) - {"probe", "current", "voltage", "text"}:
            raise LoopError(f"{n}.output.sense 只写 probe／current（和 text）")
        name = b.probe_of(spec, f"{n}.output.sense")
        names.append(name)
        labels[name] = spec.get("text") or _symbol(name)
    fields = {"sense": names, "band": out["band"], "sense_labels": labels}
    from .closed_loop import ClosedLoopError, _hyst_fields
    try:       # the same check the simulation makes, so what is drawn runs
        fields = _hyst_fields(fields, f"{n}.output", [p["name"] for p in b.sim.get("probes", [])],
                              list(out["switches"]), list(out.get("complement") or []))
    except ClosedLoopError as exc:
        raise LoopError(str(exc)) from None
    blocked = out.get("text") or b.switch_text([*out["switches"], *out.get("complement", [])])
    blocks, links = hysteresis_chain(drive, sense_texts=[labels[x] for x in names], band=fields["band"],
                                     blocked=blocked, enable=enable)
    _name_enable(links, out)
    for bid, kind, text, extra in blocks:
        b.block(bid, kind, text, **extra)
        b.external.append(bid)      # the comparator is the converter's analog current loop, not controller code
    b.links.extend(links)
    return fields


def _check_hyst(n: str, item: dict, out: dict, model: str) -> None:
    """A hysteresis-current-control output, as far as the drawing needs it (closed_loop checks the rest)."""
    if model == "average":
        raise LoopError(f"{n}.output：滞环电流控制的开关时刻由电流碰到滞环上下沿决定，只用开关模型（model switching）")
    if "select" in item:
        raise LoopError(f"{n}.output：选择器（select）不能直接输出滞环电流控制；把它写在一个分配环上："
                        f"{{\"name\": ..., \"ref\": {{\"from\": \"{n}\"}}, \"output\": {{...}}}}")
    if out.get("sense") in (None, [], ""):
        raise LoopError(f"{n}.output.sense：滞环跟踪的电流，写测量通道名（如 \"i_L\"）、{{\"current\": \"L1\"}}，"
                        "或它们的列表（取和）")
    if out.get("band") is None:
        raise LoopError(f"{n}.output.band：滞环宽度（A，上下沿之差）：电流低于指令 − band/2 开通，高于指令 + band/2 关断；"
                        "按允许的电流纹波取，band 越小开关频率越高")
    extra = [k for k in ("slope", "max_duty", "blanking", "block_text", "frequency_min", "frequency_max")
             if out.get(k) is not None]
    if extra:
        raise LoopError(f"{n}.output：{'、'.join(extra)} 不用于滞环电流控制（没有载波和 PWM 方块）")


def _passes(item: dict) -> bool:
    """A loop without feedback and controller: a share of another loop's output to switches."""
    return "select" not in item and "feedback" not in item and "controller" not in item


def _from_names(spec) -> list[str]:
    """The names a signal spec (or a list of them) reads with {"from": name}."""
    if isinstance(spec, list):
        return [n for s in spec for n in _from_names(s)]
    # {"from": "pk.d"} reads output d of item pk: the item is what feeds
    return [spec["from"].split(".")[0]] if isinstance(spec, dict) and isinstance(spec.get("from"), str) else []


def _first(spec):
    names = _from_names(spec)
    return names[0] if names else None


def _section(kind: str) -> str:
    return "logic" if kind in LOGIC_ITEMS else "signals"


def _logic_sources(item: dict) -> list[str]:
    ins, _ = {**LOGIC_ITEMS, **SIGNAL_ITEMS}[item["kind"]]
    return [n for key in ins for n in _from_names(item.get(key))]


def _loop_sources(item: dict) -> list[str]:
    enable = _from_names(item["output"].get("enable")) if isinstance(item.get("output"), dict) else []
    if "select" in item:
        return [x for x in item.get("of", []) if isinstance(x, str)] + _from_names(
            [x for x in item.get("of", []) if isinstance(x, dict)]) + enable
    out = _from_names(item.get("ref"))
    for key in ("feedback", "feedforward", "multiply_by", "divide_by", "droop", "active_damping"):
        out += _from_names(item.get(key))
    return out + enable


LOGIC_HELP = {
    "compare": "a、b 两个量，a > b 时输出 1",
    "hysteresis": "input 和 on、off 两个门限：on > off 时升过 on 变 1、降过 off 变 0（过压）；"
                  "on < off 时降过 on 变 1、升过 off 变 0（欠压、失电）",
    "timer": "input，和 on_delay（输入变 1 后要保持多久输出才变 1，秒）或 off_delay",
    "latch": "set、reset：set 为 1 后输出 1，reset 为 1 后输出 0，复位优先；不写 reset 就一直保持",
    "and": "inputs：2 到 4 个逻辑量，全为 1 时输出 1",
    "or": "inputs：2 到 4 个逻辑量，有一个为 1 就输出 1",
    "not": "input：为 0 时输出 1",
    "select": "select、high、low：select 为 1 时输出 high，为 0 时输出 low",
    **{k: f"input：输出 {t}" for k, t in (("abs", "|input|"), ("sqrt", "√input（负数按 0）"), ("square", "input²"),
                                         ("sin", "sin(input)，弧度"), ("cos", "cos(input)，弧度"),
                                         ("sign", "-1、0 或 1"))},
    "atan2": "y、x：输出向量 (x, y) 的角度 atan2(y, x)，-π 到 π",
    "deadzone": "input 和 lower < upper：input 在 lower 到 upper 之间输出 0，之外输出超出的部分",
    "ratelimit": "input 和 rise（每秒最多升多少），可选 fall（每秒最多降多少，默认同 rise）、initial（起始值）：给定的软启动斜坡",
    "hold": "input、track：track 为 1 时输出跟随 input，为 0 时保持最后的值（如断电瞬间的电流）",
    "sinewave": "frequency（Hz），可选 amplitude（1）、phase（度，0）、offset（0）：正弦给定，不需要输入",
    "trianglewave": "frequency（Hz），可选 amplitude、phase、offset：与同参数正弦同相的三角波",
    "delay": "input 和 time（延时，秒），可选 initial（0 时刻以前的输入，默认 0）：纯延时（传输延时）",
    "average": "input 和 window（窗口，秒，工频量取一个工频周期如 0.02），可选 initial（0 时刻以前的输入）：滑动平均",
    "rms": "input 和 window（窗口，秒，工频量取一个工频周期如 0.02），可选 initial（0 时刻以前的输入）：滑动有效值",
    "peak": "input 和 window（窗口，秒，不短于 0.001，工频量取一个工频周期），可选 initial（第一个窗口结束前的输出）："
            "上一个完整窗口里的最大值，每个窗口刷新一次",
    "sample": "input 和 frequency（采样频率，Hz），可选 initial（第一次采样前的输出）：零阶保持，每 1/frequency 秒取一次 input",
    "clarke": "a、b，可选 c（不写时按三相之和为 0）：输出 名字.alpha、名字.beta（等幅值变换）",
    "iclarke": "alpha、beta：输出 名字.a、名字.b、名字.c",
    "park": "alpha、beta、theta（弧度）：输出 名字.d、名字.q",
    "ipark": "d、q、theta（弧度）：输出 名字.alpha、名字.beta",
    "svpwm": "alpha、beta、vdc（母线电压）：输出三相占空比 名字.da、名字.db、名字.dc；可选 output "
             "{\"switches\": [a、b、c 三相上管], \"complement\": [下管], \"frequency\": Hz} 直接驱动三个桥臂",
    "npc_pwm": "alpha、beta（相电压给定，伏）、vdc（直流母线总电压）：三相三电平二极管箝位（NPC）桥臂的载波层叠（同相）调制，"
               "注入与 svpwm 相同的最小最大零序，每相两路占空比 名字.a1（外上管）、名字.a2（内上管），b、c 相同；"
               "output {\"legs\": [[a 相 外上, 内上, 内下, 外下], [b 相 …], [c 相 …]], \"dead_time\", \"frequency\"} "
               "直接驱动三个桥臂（外上与内下互补，内上与外下互补）；可选 balance {\"upper\": 上电容电压, "
               "\"lower\": 下电容电压, \"gain\": K, \"filter\": Hz} 中点电位平衡：零序再加 K ×（上 − 下），"
               "逆变（功率从直流流向交流）K 为正，整流 K 为负",
    "wrap": "input：角度折回 [0, 2π)",
    "integrator": "input，可选 gain（默认 1）：输出 gain × input 的积分（如角频率积分成角度）",
    "sogi": "input、frequency（Hz），可选 k（默认 √2）：二阶广义积分器，输出 名字.alpha（与 input 在该频率上的分量同相）、"
            "名字.beta（落后 90°），单相锁相、单相 dq 控制的正交信号；锁相环直接用 sogi_pll",
    "power": "v_alpha、v_beta、i_alpha、i_beta（电压、电流的 αβ 分量，通常来自两个 clarke），可选 gain（默认 1.5，三相；"
             "单相用 SOGI 的正交两路时写 0.5）：瞬时有功、无功功率，输出 名字.p、名字.q；下垂、虚拟同步直接用 droop、vsm",
    "mppt": "voltage、current（光伏源的电压、电流测量）、frequency（每秒调整几次，Hz，比功率级稳定所需时间慢）、"
            "step（每次调整量）、limit（[下限, 上限]），可选 method（po 扰动观察，默认；inc 电导增量）、"
            "adjusts（voltage：输出是光伏电压给定，默认；duty：输出直接是占空比，占空比增大光伏电压下降）、"
            "initial（第一次调整前的输出，默认 limit 中点）：最大功率点跟踪，输出 名字 接电压环给定或 PWM",
    "tf": "input、num、den（分子、分母按 s 的降幂排的系数，分子阶数不高于分母），可选 text（图上文字，默认 G(s)）："
          "传递函数，如带通、SOGI 的 kω₀s/(s²+kω₀s+ω₀²)",
    "notch": "input、frequency（陷掉的频率，Hz），可选 q（品质因数，默认 1，越大陷得越窄，−3 dB 宽度 frequency/q）："
             "陷波器 (s²+ω₀²)/(s²+ω₀s/q+ω₀²)，滤掉单相系统直流侧的二倍频（50 Hz 电网写 100）；"
             "只滤一个测量量时直接在 feedback 里写 \"notch\": 100 更简单",
}


def _check_logic(logic, section: str = "logic", inner: int = 0) -> dict[str, dict]:
    """The ``logic`` (or ``signals``) list: name -> item, every key known and required one given.
    ``inner``: items a phase-locked loop was expanded into, not counted against MAX_LOGIC."""
    kinds, required = SECTIONS[section]
    other = "signals" if section == "logic" else "logic"
    if not isinstance(logic, list):
        raise LoopError(f"{section} 是列表：[{{name, kind, ...}}, ...]")
    if len(logic) - inner > MAX_LOGIC:
        raise LoopError(f"{section} 最多 {MAX_LOGIC} 项")
    items = {}
    for i, item in enumerate(logic, 1):
        if not isinstance(item, dict):
            raise LoopError(f"{section} 第 {i} 项要是 {{name, kind, ...}}")
        name, kind = item.get("name"), item.get("kind")
        if not isinstance(name, str) or not NAME.match(name):
            raise LoopError(f"{section} 第 {i} 项的 name 要是字母开头的短名（字母数字，≤12 个），如 lost、pre")
        if kind not in kinds:
            hint = (f"；{kind} 写在 {other} 里" if kind in SECTIONS[other][0] else
                    "；锁相环（pll、sogi_pll）写在 signals 里" if kind in ("pll", "sogi_pll") else
                    "；下垂、虚拟同步（droop、vsm）写在 signals 里" if kind in ("droop", "vsm") else "")
            shown = list(kinds) + (["pll", "sogi_pll", "droop", "vsm"] if section == "signals" else [])
            raise LoopError(f"{section}.{name}.kind 只能是 {shown}{hint}")
        ins, params = kinds[kind]
        allowed = {"name", "kind", "text", *ins, *params, *(("output",) if kind in ("svpwm", "npc_pwm", *GATE_KINDS) else ()),
                   *(("balance",) if kind == "npc_pwm" else ())}
        if set(item) - allowed:
            raise LoopError(f"{section}.{name}（{kind}）有不认识的字段 {sorted(set(item) - allowed)}，可用 {sorted(allowed)}")
        missing = [k for k in (*ins, *required.get(kind, ())) if k not in item and (kind, k) not in OPTIONAL_INPUTS]
        if missing:
            raise LoopError(f"{section}.{name}（{kind}）缺 {missing}：{LOGIC_HELP[kind]}")
        if kind in ("and", "or") and (not isinstance(item["inputs"], list) or not 2 <= len(item["inputs"]) <= 4):
            raise LoopError(f"logic.{name}.inputs 列 2 到 4 个逻辑量，如 [{{\"from\": \"pre\"}}, {{\"from\": \"ok\"}}]")
        if kind == "timer" and not any(item.get(k) for k in ("on_delay", "off_delay")):
            raise LoopError(f"logic.{name}：计时器至少写 on_delay 或 off_delay（秒）")
        if kind == "mppt":
            _check_mppt(name, item)
        if kind == "npc_pwm" and item.get("balance") is not None:
            _check_balance(name, item["balance"])
        for k in params:
            if kind in ("tf", "mppt"):
                break
            if k in item and (isinstance(item[k], bool) or not isinstance(item[k], (int, float))):
                raise LoopError(f"{section}.{name}.{k} 要是数值")
        if kind == "tf":
            _check_tf(name, item["num"], item["den"])
        if kind == "deadzone" and not item["lower"] < item["upper"]:
            raise LoopError(f"signals.{name}：lower 要小于 upper（输出为 0 的那一段）")
        if kind == "ratelimit" and not all(item.get(k, 1) > 0 for k in ("rise", "fall")):
            raise LoopError(f"signals.{name}：rise、fall 是每秒最大变化量，写正数（下降也写正数）")
        if kind in ("sinewave", "trianglewave") and not item["frequency"] > 0:
            raise LoopError(f"signals.{name}.frequency 是频率（Hz），要为正")
        if kind == "delay" and not item["time"] > 0:
            raise LoopError(f"signals.{name}.time 是延时（秒），要为正")
        if kind in ("average", "rms", "peak") and not item["window"] > 0:
            raise LoopError(f"signals.{name}.window 是窗口长度（秒），要为正；工频量取一个工频周期，如 50 Hz 写 0.02")
        if kind == "sample" and not item["frequency"] > 0:
            raise LoopError(f"signals.{name}.frequency 是采样频率（Hz），要为正")
        if kind == "power" and item.get("gain", 1.5) == 0:
            raise LoopError(f"signals.{name}.gain 把 v·i 换成功率（三相 1.5，单相 0.5），不能为 0")
        if kind == "notch" and not (item["frequency"] > 0 and item.get("q", NOTCH_Q) > 0):
            raise LoopError(f"signals.{name}：frequency（陷掉的频率，Hz）和 q（品质因数）要为正")
        if kind == "sogi" and not (item["frequency"] > 0 and item.get("k", 1) > 0):
            raise LoopError(f"signals.{name}：frequency（Hz）和 k 要为正")
        if kind == "integrator" and item.get("gain", 1) == 0:
            raise LoopError(f"signals.{name}.gain 是积分增益，不能为 0")
        if kind == "peak" and item["window"] < PEAK_MIN_WINDOW:
            raise LoopError(f"signals.{name}.window 不短于 {PEAK_MIN_WINDOW * 1e3:g} ms：峰值按窗口刷新，"
                            f"窗口开头的 {2 * PEAK_GATE * 1e6:g} µs 先锁存上一窗口的峰值，再从当前输入重新计峰。"
                            "工频量取一个工频周期")
        if name in items:
            raise LoopError(f"{section} 名字 {name} 重复")
        items[name] = item
    return items


def _check_balance(name: str, spec) -> None:
    """A three-level modulator's neutral-point balance: the two capacitor voltages and the gain."""
    help_ = (f"signals.{name}.balance 写 {{\"upper\": 上电容电压（如 {{\"voltage\": \"C1\"}}）, \"lower\": 下电容电压, "
             "\"gain\": K（零序电压 = K ×（上 − 下），逆变为正、整流为负）, 可选 \"filter\": 低通截止频率（Hz，"
             "滤掉中点电压的三倍工频波动）、\"text\"、\"gain_text\"}")
    if not isinstance(spec, dict) or set(spec) - NPC_BALANCE_KEYS or not {"upper", "lower", "gain"} <= set(spec):
        raise LoopError(help_)
    k = spec["gain"]
    if isinstance(k, bool) or not isinstance(k, (int, float)) or not math.isfinite(k) or k == 0:
        raise LoopError(help_)
    fc = spec.get("filter")
    if fc is not None and (isinstance(fc, bool) or not isinstance(fc, (int, float)) or not fc > 0):
        raise LoopError(f"signals.{name}.balance.filter 是低通截止频率（Hz），要为正")


def _check_mppt(name: str, item: dict) -> None:
    """An MPPT item's method, adjusts, limit, frequency, step and initial."""
    if item.get("method", "po") not in MPPT_METHODS:
        raise LoopError(f"signals.{name}.method 写 po（扰动观察）或 inc（电导增量）")
    if item.get("adjusts", "voltage") not in ("voltage", "duty"):
        raise LoopError(f"signals.{name}.adjusts 写 voltage（输出是光伏电压给定，后面接电压环）或 duty"
                        "（输出直接是占空比：Boost、Buck 接在光伏侧时占空比增大、光伏电压下降）")
    lim = item["limit"]
    if not (isinstance(lim, list) and len(lim) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                                           and math.isfinite(x) for x in lim) and lim[0] < lim[1]):
        raise LoopError(f"signals.{name}.limit 写 [下限, 上限]：输出能取的范围（电压给定如 [20, 40] V，占空比如 [0.05, 0.9]）")
    for k in ("frequency", "step", "initial"):
        v = item.get(k, 1)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise LoopError(f"signals.{name}.{k} 要是数值")
    if not item["frequency"] > 0 or not item["step"] > 0:
        raise LoopError(f"signals.{name}：frequency（每秒调整次数）和 step（每次调整量）要为正")
    if "initial" in item and not lim[0] <= item["initial"] <= lim[1]:
        raise LoopError(f"signals.{name}.initial 要在 limit 范围内")


def _droop(b: "_Builder", n: str, spec, sides: tuple[str, str]) -> tuple[str, float]:
    """(port, R_d) of a loop's DC droop term: the measured current through an R_d block."""
    if sides != ("w", "s"):
        raise LoopError(f"{n}.droop：反馈来自坐标变换（dq 环）的环不加直流下垂；交流下垂用 signals 的 droop 或 vsm")
    help_ = (f"{n}.droop 写 {{\"probe\" / \"current\" / \"from\": 输出电流, \"gain\": 下垂电阻 R_d（Ω，正数）, "
             "\"text\": 电流在图上的写法, \"gain_text\": 默认 $R_{d}$}：给定按 U* = U_0 − R_d·i 下降")
    if not isinstance(spec, dict):
        raise LoopError(help_)
    k = spec.get("gain")
    if isinstance(k, bool) or not isinstance(k, (int, float)) or not math.isfinite(k) or not k > 0:
        raise LoopError(help_)
    if set(spec) - {"probe", "current", "voltage", "from", "text", "gain", "gain_text", "filter"}:
        raise LoopError(help_)
    port = b.signal({key: v for key, v in spec.items() if key not in ("gain", "gain_text")}, f"{n}.droop",
                    f"{n}dri", reference=False, side="e")
    gid = b.block(f"{n}d", "block", spec.get("gain_text") or "$R_{d}$")
    b.tf[gid] = {"gain": _r(k, 6)}
    b.link(port, f"{gid}.w", spec.get("text") if "from" in spec else None)
    return f"{gid}.e", _r(k, 6)


AD_KEYS = {"probe", "current", "from", "text", "gain", "gain_text", "filter", "lcl", "kpwm"}
SWITCH_PINS = ({"d", "s"}, {"c", "e"})


def _lc_parts(b: "_Builder", n: str, spec: dict) -> tuple[str, str, str | None] | None:
    """(L1, C, L2 or None) of the filter whose capacitor current the damping feeds back: given as lcl, or
    found around the capacitor (the inductor towards the switches is L1, the other one L2)."""
    if spec.get("lcl") is not None:
        parts = spec["lcl"]
        if not (isinstance(parts, list) and len(parts) in (2, 3) and all(isinstance(x, str) for x in parts)):
            raise LoopError(f"{n}.active_damping.lcl 写 [L1, C] 或 [L1, C, L2]：逆变侧电感、滤波电容、网侧电感的器件编号")
        for x, kind in zip(parts, ("L", "C", "L")):
            if b.els.get(x, {}).get("kind") != kind:
                raise LoopError(f"{n}.active_damping.lcl：{x} 不是图中的{'电感' if kind == 'L' else '电容'}")
        return parts[0], parts[1], parts[2] if len(parts) == 3 else None
    cap = spec.get("current")
    if cap is None and "probe" in spec:
        probe = next((p for p in b.sim.get("probes", []) if p.get("name") == spec["probe"]), {})
        cap = probe.get("element") if probe.get("kind") == "current" else None
    if cap is None or b.els.get(cap, {}).get("kind") != "C":
        return None

    def touching(net):
        return [e for e, el in b.els.items() if el.get("kind") == "L"
                and any(b.nets.get(f"{e}.{pin}") == net for pin in el.get("pins", {}))]

    for pin in ("a", "b"):
        net = b.nets.get(f"{cap}.{pin}")
        inds = touching(net) if net else []
        if not 1 <= len(inds) <= 2:
            continue

        def far(ind):
            return [b.nets.get(f"{ind}.{p}") for p in b.els[ind]["pins"] if b.nets.get(f"{ind}.{p}") != net]

        def at_switch(ind):
            nets = set(far(ind))
            return any(set(el.get("pins", {})) in SWITCH_PINS
                       and any(b.nets.get(f"{e}.{p}") in nets for p in el["pins"]) for e, el in b.els.items())

        if len(inds) == 1:
            return (inds[0], cap, None) if at_switch(inds[0]) else None
        sides = [i for i in inds if at_switch(i)]
        if len(sides) != 1:
            return None
        return sides[0], cap, next(i for i in inds if i != sides[0])
    return None


def _active_damping(b: "_Builder", n: str, spec) -> tuple[str, dict]:
    """(port, report) of a loop's capacitor-current active damping: H x i_C subtracted right after the
    controller, so the bridge voltage carries -K_pwm H i_C, a resistor L1/(K_pwm H C) across the filter
    capacitor.  With L1, C (and L2) known the report gives the resonance and its damping ratio
    zeta = K_pwm H / (2 L1 w_r):  i2/u = K_pwm / (s (L1 L2 C s^2 + K_pwm H L2 C s + L1 + L2))."""
    help_ = (f"{n}.active_damping 写 {{\"current\": 滤波电容（或 \"probe\" / \"from\": 电容电流）, \"gain\": H（正数，"
             "环输出单位每安，环输出是电压指令时为 Ω）}，可选 text、gain_text（默认 $H_{c}$）、lcl [L1, C, L2]、"
             "kpwm（环输出到桥臂电压的增益，默认 1）：H × 电容电流从控制器输出里减掉")
    if not isinstance(spec, dict) or set(spec) - AD_KEYS or not ({"probe", "current", "from"} & set(spec)):
        raise LoopError(help_)
    k = spec.get("gain")
    if isinstance(k, bool) or not isinstance(k, (int, float)) or not math.isfinite(k) or not k > 0:
        raise LoopError(help_)
    kpwm = spec.get("kpwm", 1)
    if isinstance(kpwm, bool) or not isinstance(kpwm, (int, float)) or not math.isfinite(kpwm) or not kpwm > 0:
        raise LoopError(f"{n}.active_damping.kpwm 是环输出到桥臂电压的增益，要为正数（环输出已是电压指令时为 1）")
    sig = {key: v for key, v in spec.items() if key not in ("gain", "gain_text", "lcl", "kpwm")}
    port = b.signal(sig, f"{n}.active_damping", f"{n}adi", reference=False, side="e")
    gid = b.block(f"{n}adk", "block", spec.get("gain_text") or "$H_{c}$")
    b.tf[gid] = {"gain": _r(k, 6)}
    b.link(port, f"{gid}.w", spec.get("text") if "from" in spec else None)
    report = {"gain": _r(k, 6), "kpwm": kpwm}
    parts = _lc_parts(b, n, spec)
    if parts is None:
        report["basis"] = ("没认出滤波器（电容电流来自坐标变换，或电容旁没有电感）：写 lcl [L1, C, L2] 就能算谐振频率和阻尼比 "
                           "ζ = kpwm·H/(2·L1·ω_r)")
        return f"{gid}.e", report
    l1, c, l2 = parts
    comps = b.sim.get("components", {})
    try:
        v1, vc = (float(number(comps[x]["value"], x)) for x in (l1, c))
        v2 = float(number(comps[l2]["value"], l2)) if l2 else None
    except (KeyError, TypeError, ValueError):
        report["basis"] = f"{l1}、{c}{'、' + l2 if l2 else ''} 没有仿真值，算不出谐振频率"
        return f"{gid}.e", report
    w = math.sqrt((v1 + v2) / (v1 * v2 * vc)) if l2 else 1 / math.sqrt(v1 * vc)
    zeta = kpwm * k / (2 * v1 * w)
    report.update(filter={"L1": l1, "C": c, **({"L2": l2} if l2 else {})}, resonance_hz=_r(w / (2 * math.pi), 4),
                  zeta=_r(zeta, 3), virtual_resistance_ohm=_r(v1 / (kpwm * k * vc), 4),
                  gain_for_zeta_0_7=_r(2 * 0.7 * w * v1 / kpwm, 4),
                  basis=(f"{'LCL' if l2 else 'LC'} 谐振 {w / (2 * math.pi):.0f} Hz"
                         f"（{'√((L1+L2)/(L1·L2·C))' if l2 else '1/√(L1·C)'}），"
                         f"阻尼比 ζ = kpwm·H/(2·L1·ω_r) = {zeta:.3g}，相当于电容上并联 L1/(kpwm·H·C) = "
                         f"{v1 / (kpwm * k * vc):.3g} Ω；ζ = 0.7 时 H = {2 * 0.7 * w * v1 / kpwm:.3g}"))
    return f"{gid}.e", report


def _check_tf(name: str, num, den) -> None:
    """A transfer function's coefficients: lists of finite numbers in descending powers of s, the
    denominator's first one not 0, the numerator of no higher order."""
    for key, v in (("num", num), ("den", den)):
        if not (isinstance(v, list) and v and all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                                  and math.isfinite(x) for x in v)):
            raise LoopError(f"signals.{name}.{key} 写成 s 的降幂系数列表，如 [1, 0] 表示 s")
    if den[0] == 0 or not any(num):
        raise LoopError(f"signals.{name}：den 的第一项（最高次）不能为 0，num 不能全为 0")
    if len(num) > len(den):
        raise LoopError(f"signals.{name}：分子阶数高于分母，不能实现；num 的项数不多于 den")


def _unit_text(b: "_Builder", spec) -> str:
    """" V" or " A" after a level that a measured voltage or current is held against; nothing for a scaled or
    computed signal, whose unit the drawing cannot know."""
    if isinstance(spec, str):
        spec = {"probe": spec}
    if not isinstance(spec, dict) or "from" in spec or spec.get("gain") not in (None, 1, 1.0):
        return ""
    if "probe" not in spec:
        return " A" if "current" in spec else " V" if "voltage" in spec else ""
    kind = next((p.get("kind") for p in b.sim.get("probes", []) if p.get("name") == spec["probe"]), None)
    return {"voltage": " V", "current": " A"}.get(kind, "")


def _ms(t: float) -> str:
    return f"{t * 1e3:.4g} ms" if t < 1 else f"{t:.4g} s"


MATH_TEXT = {"abs": "$|u|$", "sqrt": "$\\sqrt{u}$", "square": "$u^{2}$", "sin": "$\\sin$", "cos": "$\\cos$",
             "sign": "$\\mathrm{sgn}$"}
# measuring blocks: the box text, the window written under it
MEASURE_TEXT = {"average": "MAF", "rms": "RMS", "peak": "Peak", "delay": "$e^{-sT_{d}}$"}


def _time_label(seconds: float, symbol: str = "T") -> str:
    """$T=20$ ms, $T_{d}=150$ µs, $T=16.67$ ms (1/60 s): a window or a delay under its block,
    four significant digits."""
    for scale, unit in ((1.0, "s"), (1e-3, "ms"), (1e-6, "µs")):
        if seconds >= scale or unit == "µs":
            return f"${symbol}={float(f'{seconds / scale:.4g}'):g}$ {unit}"
    return ""   # pragma: no cover


def _tex(v: float, digits: int = 6) -> str:
    """A finite number for a paper label, including the smallest and largest floats."""
    v = float(v)
    rounded = _r(v, digits)
    if v == 0 or 1e-3 <= abs(rounded) < 1e5:
        return f"{rounded:g}"
    mantissa, exponent = f"{v:.3e}".split("e")
    m = float(mantissa)
    prefix = "" if m == 1 else "-" if m == -1 else f"{m:g}\\times"
    return f"{prefix}10^{{{int(exponent)}}}"


def _gain_text(k: float) -> str:
    """A gain printed in its block: 0.5, -0.06, 1/12 (a reciprocal four digits cannot write:
    not 0.08333), 10^{-6} (not 1e-06), 1.2\\times10^{5}; four significant digits as before."""
    k = float(k)
    if 1e-4 <= abs(k) < 1 and _r(k) != k:
        n = 1 / abs(k)
        if 2 <= round(n) <= 10000 and abs(n - round(n)) < 1e-9 * n:
            return f"${'-' if k < 0 else ''}1/{round(n)}$"
    return f"${_tex(k, 4)}$"


def _wave_label(item: dict) -> str:
    """A source's label: its frequency, and the amplitude, phase and offset that differ from 1, 0, 0."""
    hz = _tex(item["frequency"])
    parts = [f"${hz}$ Hz" if "^" in hz else f"{hz} Hz"]
    if item.get("amplitude", 1) != 1:
        parts.insert(0, f"$A={_tex(item['amplitude'])}$")
    if item.get("phase", 0):
        parts.append(f"${_tex(item['phase'])}^{{\\circ}}$")
    if item.get("offset", 0):
        parts.append(f"${'+' if item['offset'] > 0 else ''}{_tex(item['offset'])}$")
    return ", ".join(parts)


def _logic_block(b: "_Builder", item: dict) -> dict[str, str]:
    """Draw one logic or signals item as its own block, fed by its inputs; returns output -> port
    (an integrator's {"from": ...} input is linked once every item is drawn: b.pending)."""
    from .control.functions import KINDS
    name, kind = item["name"], item["kind"]
    params = {k: item[k] for k in {**LOGIC_ITEMS, **SIGNAL_ITEMS}[kind][1] if k in item}
    what = f"{_section(kind)}.{name}"

    def source(spec, key, suffix, side="e"):
        if isinstance(spec, (int, float)) and not isinstance(spec, bool):
            spec = {"value": spec, "text": f"${_tex(spec)}$"}
        return b.signal(spec, f"{what}.{key}", f"{name}{suffix}", reference=False, side=side)

    def label(spec):
        if isinstance(spec, dict) and "from" in spec and spec.get("text"):
            return spec["text"]
        return b.out_text.get(_first(spec))

    def feed(key, port, suffix=None):
        # a tag under a bottom port leaves from its top, straight up into the port (above a top port,
        # from its bottom)
        side = "n" if port.endswith(".s") else "s" if port.endswith(".n") else "e"
        b.link(source(item[key], key, suffix or key, side), port, label(item[key]))

    text = item.get("text")
    fn = {"fn": kind}
    if kind == "compare":
        # as the protection chain's comparator: the compared signal enters above, its level below; the
        # inputs 1.0 apart, so two tags (0.8 tall with a subscript) stand level with them: at 0.84 the
        # tags were spread and each line took a small detour into its input
        # + beside the input that has to be larger (a), - beside the other, outside the flat side
        # (inside, the glyphs only fit a triangle drawn about twice this size at a figure's scale)
        bid = b.block(name, "compare", text or None, size=[1.3, 1.4], point="e",
                      signs={"w+0.5": "+", "w-0.5": "-"})
        fn.update({"in": {"a": "w+0.5", "b": "w-0.5"}, "out": {"y": "e"}})
        b.link(source(item["a"], "a", "a"), f"{bid}.w+0.5", label(item["a"]))
        b.link(source(item["b"], "b", "b"), f"{bid}.w-0.5", label(item["b"]))
    elif kind == "hysteresis":
        on, off = item["on"], item["off"]
        # on < off (1 below on: under-voltage, input lost) draws the loop mirrored
        bid = b.block(name, "block", None, size=[0.8, 0.6], icon="hysteresis" if on > off else "hysteresis_low",
                      label=text or f"${_r(on, 6):g}\\,/\\,{_r(off, 6):g}$" + _unit_text(b, item["input"]))
        fn.update({"in": {"x": "w"}, "out": {"y": "e"}})
        b.link(source(item["input"], "input", "x"), f"{bid}.w", label(item["input"]))
    elif kind == "timer":
        on, off = item.get("on_delay", 0), item.get("off_delay", 0)
        # as IEEE papers draw a delay: a Delay box, and under it the delay of each edge it holds back
        # (rising, falling), as the hysteresis block gives its thresholds; a formal figure keeps box
        # text to one line (house rule)
        if text:
            # a little wider than the estimate: "接通延时 5 ms" needed 2.05 at ieee-single, the estimate gave 2.0
            bid = b.block(name, "block", text, size=[max(round(_text_width(text) + 0.15, 2), 1.2), 0.6])
        else:
            edges = " ".join(f"$\\{arrow}${_ms(t)}" for arrow, t in (("uparrow", on), ("downarrow", off)) if t)
            bid = b.block(name, "block", "Delay", size=[1.2, 0.6], label=edges)
        fn.update({"in": {"x": "w"}, "out": {"y": "e"}})
        b.link(source(item["input"], "input", "x"), f"{bid}.w", label(item["input"]))
    elif kind == "latch":
        # as the protection chain's latch: set from the left, the reset from below
        reset = item.get("reset")
        # an SR latch as papers draw it: S, R and Q named at its pins (R only when it has a reset)
        pins = {"w": "S", "e": "Q", **({"s": "R"} if reset is not None else {})}
        bid = b.block(name, "block", text, size=[1.0, 0.9] if text else [1.2, 1.2],
                      **({} if text else {"port_labels": pins}))
        fn.update({"in": {"s": "w", **({"r": "s"} if reset is not None else {})}, "out": {"q": "e"}})
        b.link(source(item["set"], "set", "s"), f"{bid}.w", label(item["set"]))
        if reset is not None:
            b.link(source(reset, "reset", "r"), f"{bid}.s", label(reset))
    elif kind in ("and", "or", "not"):
        specs = item["inputs"] if kind != "not" else [item["input"]]
        n = len(specs)
        offsets = [0.0] if n == 1 else [round(0.6 * (0.5 - k / (n - 1)), 6) for k in range(n)]
        ports = ["w" if o == 0 else f"w{o:+g}" for o in offsets]
        # the gate shapes of IEEE papers (ANSI/IEEE Std 91); a text draws a box with that text instead
        bid = b.block(name, "block", text, size=[0.8, max(0.6, 0.3 * n + 0.3)], **({} if text else {"shape": kind}))
        fn.update({"in": dict(zip(("x",) if kind == "not" else ("a", "b", "c", "d"), ports)), "out": {"y": "e"}})
        for j, (spec, port) in enumerate(zip(specs, ports)):
            b.link(source(spec, "inputs" if kind != "not" else "input", str(j + 1) if kind != "not" else "x"),
                   f"{bid}.{port}", label(spec))
    elif kind == "select":
        # the inputs as far apart as two tags feeding one side stand (arrange.TAG_PORT_PITCH)
        # a multiplexer trapezoid with 1 / 0 at its inputs, the select from below; a text draws a box
        bid = b.block(name, "block", text, size=[1.2, 1.6], port_labels={"w+0.45": "1", "w-0.45": "0"},
                      **({} if text else {"shape": "mux"}))
        fn.update({"in": {"a": "w+0.45", "b": "w-0.45", "s": "s"}, "out": {"y": "e"}})
        b.link(source(item["high"], "high", "h"), f"{bid}.w+0.45", label(item["high"]))
        b.link(source(item["low"], "low", "l"), f"{bid}.w-0.45", label(item["low"]))
        b.link(source(item["select"], "select", "s"), f"{bid}.s", label(item["select"]))
    elif kind in MATH_TEXT:
        shown = text or MATH_TEXT[kind]
        bid = b.block(name, "block", shown, size=[max(_text_width(shown), 0.9), 0.6])
        fn.update({"in": {"x": "w"}, "out": {"y": "e"}})
        b.link(source(item["input"], "input", "x"), f"{bid}.w", label(item["input"]))
    elif kind == "atan2":
        # y above x, as far apart as the select's two inputs (two tags stand level with them)
        bid = b.block(name, "block", text or "atan2", size=[1.2, 1.6], port_labels={"w+0.45": "y", "w-0.45": "x"})
        fn.update({"in": {"y": "w+0.45", "x": "w-0.45"}, "out": {"theta": "e"}})
        b.link(source(item["y"], "y", "y"), f"{bid}.w+0.45", label(item["y"]))
        b.link(source(item["x"], "x", "x"), f"{bid}.w-0.45", label(item["x"]))
    elif kind == "deadzone":
        bid = b.block(name, "block", None, size=[0.8, 0.6], icon="deadzone",
                      label=text or f"$[{_tex(item['lower'])},\\,{_tex(item['upper'])}]$")
        fn.update({"in": {"x": "w"}, "out": {"y": "e"}})
        b.link(source(item["input"], "input", "x"), f"{bid}.w", label(item["input"]))
    elif kind == "ratelimit":
        rise = item["rise"]
        fall = params.setdefault("fall", rise)
        shown = (f"$\\pm{_tex(rise)}$/s" if fall == rise else f"$+{_tex(rise)}$/s, $-{_tex(fall)}$/s")
        bid = b.block(name, "block", None, size=[0.8, 0.6], icon="ratelimit", label=text or shown)
        fn.update({"in": {"x": "w"}, "out": {"y": "e"}})
        b.link(source(item["input"], "input", "x"), f"{bid}.w", label(item["input"]))
    elif kind == "hold":
        # as the latch: the held signal from the left, the track command from below
        bid = b.block(name, "block", text or "S/H", size=[1.0, 0.9])
        fn.update({"in": {"x": "w", "track": "s"}, "out": {"y": "e"}})
        b.link(source(item["input"], "input", "x"), f"{bid}.w", label(item["input"]))
        b.link(source(item["track"], "track", "t"), f"{bid}.s", label(item["track"]))
    elif kind in ("sinewave", "trianglewave"):
        bid = b.block(name, "block", None, size=[0.8, 0.6], icon=kind, label=text or _wave_label(item))
        fn.update({"out": {"y": "e"}})
    elif kind in MEASURE_TEXT:
        seconds = item["time" if kind == "delay" else "window"]
        shown = MEASURE_TEXT[kind]
        bid = b.block(name, "block", text or shown, size=[max(_text_width(text or shown), 1.0), 0.6],
                      label=_time_label(seconds, "T_{d}" if kind == "delay" else "T"))
        fn.update({"in": {"x": "w"}, "out": {"y": "e"}})
        b.link(source(item["input"], "input", "x"), f"{bid}.w", label(item["input"]))
    elif kind == "mppt":
        # the source voltage above its current, as far apart as the select's two inputs; the method
        # under the box as a measuring block's window
        lo, hi = item["limit"]
        method = item.get("method", "po")
        # the P-V curve with its peak marked (as the dead-zone and rate-limiter icons), MPPT and the
        # method under it; a text replaces the icon
        shown = "MPPT, " + ("P\\&O" if method == "po" else "INC")
        bid = b.block(name, "block", text, size=[max(_text_width(text), 1.2) if text else 1.2, 1.3],
                      **({} if text else {"icon": "mppt"}), label=shown)
        fn.update({"in": {"v": "w+0.45", "i": "w-0.45"}, "out": {"y": "e"}})
        feed("voltage", f"{bid}.w+0.45", "v")
        feed("current", f"{bid}.w-0.45", "i")
        params = {"frequency": item["frequency"], "step": item["step"],
                  "initial": item.get("initial", (lo + hi) / 2), "lower": lo, "upper": hi,
                  "method": MPPT_METHODS[method], "sign": -1.0 if item.get("adjusts") == "duty" else 1.0}
    elif kind == "sample":
        bid = b.block(name, "block", text or "ZOH", size=[max(_text_width(text or "ZOH"), 1.0), 0.6],
                      label=_time_label(1.0 / item["frequency"], "T_{s}"))
        fn.update({"in": {"x": "w"}, "out": {"y": "e"}})
        feed("input", f"{bid}.w", "x")
    elif kind == "wrap":
        shown = text or "$\\mathrm{mod}\\ 2\\pi$"
        bid = b.block(name, "block", shown, size=[max(_text_width(shown), 1.2), 0.6])
        fn.update({"in": {"x": "w"}, "out": {"y": "e"}})
        feed("input", f"{bid}.w", "x")
    elif kind == "tf":
        shown = text or "$G(s)$"
        bid = b.block(name, "block", shown, size=[max(_text_width(shown), 1.0), 0.8])
        b.tf[bid] = {"num": [_r(x, 9) for x in item["num"]], "den": [_r(x, 9) for x in item["den"]]}
        feed("input", f"{bid}.w", "x")
        b.out_text[name] = None
        return {"y": f"{bid}.e"}
    elif kind == "notch":
        bid = _notch_block(b, name, item["frequency"], item.get("q", NOTCH_Q), text)
        feed("input", f"{bid}.w", "x")
        b.out_text[name] = None
        return {"y": f"{bid}.e"}
    elif kind == "integrator":
        # a transfer function k/s, not a function block: the controller's own integrator (C, ngspice
        # and the native exports already have it); its input may close a chain (a phase-locked loop)
        k = item.get("gain", 1)
        bid = b.block(name, "block", text or ("$\\frac{1}{s}$" if k == 1 else f"$\\frac{{{_tex(k)}}}{{s}}$"),
                      size=[0.8, 0.7])
        b.tf[bid] = {"num": [_r(k, 9)], "den": [1, 0]}
        spec = item["input"]
        if isinstance(spec, dict) and "from" in spec:
            b.pending.append((spec, f"{what}.input", f"{bid}.w", label(spec)))
        else:
            b.link(source(spec, "input", "x"), f"{bid}.w", label(spec))
        b.out_text[name] = None
        return {"y": f"{bid}.e"}
    elif kind in MULTI_OUT:
        # inputs and outputs at the select's pitch (two tags stand level with two ports); three
        # ports a step wider; the angle and the DC link from above, as drawn in papers (the angle
        # line from the phase-locked loop drops into each Park block)
        ins = [k for k in SIGNAL_ITEMS[kind][0] if k in item and k not in ("theta", "vdc")]
        outs = MULTI_OUT[kind]
        pitch = lambda n: ([0.0] if n == 1 else [0.45, -0.45] if n == 2 else [0.8, 0.0, -0.8] if n == 3
                           else [1.05, 0.35, -0.35, -1.05] if n == 4
                           else [1.5, 0.9, 0.3, -0.3, -0.9, -1.5])
        port = lambda side, o: side if o == 0 else f"{side}{o:+g}"
        tall = {3: 2.0, 4: 2.6, 6: 3.6}.get(max(len(ins), len(outs)), 1.6)
        shown = text or TRANSFORM_TEXT[kind]
        bid = b.block(name, "block", shown, size=[max(_text_width(shown), 1.2), tall])
        fn["in"] = {FN_INPUT.get(k, k): port("w", o) for k, o in zip(ins, pitch(len(ins)))}
        fn["out"] = {k: port("e", o) for k, o in zip(outs, pitch(len(outs)))}
        for k in ins:
            feed(k, f"{bid}.{fn['in'][FN_INPUT.get(k, k)]}")
        if KINDS[kind].params:
            fn["params"] = {k: float(v) for k, v in params.items()}
        for k in ("theta", "vdc"):
            if k in SIGNAL_ITEMS[kind][0]:
                fn["in"][k] = "n"
                feed(k, f"{bid}.n")
        if kind == "npc_pwm" and item.get("balance") is not None:
            fn["in"]["offset"] = "s"
            b.link(_np_balance(b, name, item["balance"]), f"{bid}.s")
        b.functions[bid] = fn
        b.multi[name] = outs
        for k in outs:
            b.out_text[f"{name}.{k}"] = None
        return {k: f"{bid}.{p}" for k, p in fn["out"].items()}
    else:   # pragma: no cover - LOGIC_ITEMS and SIGNAL_ITEMS list the kinds
        raise LoopError(kind)
    if KINDS[kind].params:
        fn["params"] = {k: float(v) for k, v in params.items()}
    b.functions[bid] = fn
    # its line needs no name: the block it leaves says what it carries (an internal name such as
    # "heavy" printed on the line read like a signal of the circuit)
    b.out_text[name] = None
    return {KINDS[kind].outputs[0]: f"{bid}.e"}


def _logic_legs(b: "_Builder", gate_driven: dict, comps: dict) -> list[str]:
    """Switches given LOGIC_LEG_COSS: the upper switch of a bridge leg whose two switches are driven by two
    different logic outputs (the upper's source or emitter is the lower's drain or collector), when the leg
    has no output capacitance on either switch; both switches of such a leg get LOGIC_LEG_EDGE.  One logic
    output on two switches (back-to-back input switches) is not a leg."""
    drive = {sw: n for n, out in gate_driven.items() for sw in out["switches"]}

    def ends(sw):
        hi, lo = _HIGH_LOW.get(b.els[sw]["kind"], ("c", "e"))       # a p-channel upper switch: source on the bus
        return b.nets.get(f"{sw}.{hi}"), b.nets.get(f"{sw}.{lo}")

    added: list[str] = []
    for up, up_by in drive.items():
        for dn, dn_by in drive.items():
            if up_by == dn_by or ends(up)[1] is None or ends(up)[1] != ends(dn)[0]:
                continue
            for sw in (up, dn):
                comps[sw].update(rise=LOGIC_LEG_EDGE, fall=LOGIC_LEG_EDGE)
            if not any(number(comps[sw].get("output_capacitance") or 0, f"{sw}.output_capacitance")
                       for sw in (up, dn)):
                comps[up].update(LOGIC_LEG_COSS)
                added.append(up)
    return added


def _power_side(b: "_Builder", switches: list[str]) -> set[str]:
    """Nets a controller's switches drive on the power side: from an inductor at any of their terminals, on
    through inductors, resistors and capacitors, never into ground or a net a switch or diode touches (the
    bridges' rails and midpoints).  Two controllers whose sets meet drive one converter: the phases of one
    three-phase bridge (their filters' or load's star), bucks in parallel on one output."""
    on_net: dict[str, list[str]] = {}
    for pin, net in b.nets.items():
        on_net.setdefault(net, []).append(pin)
    kind = lambda pin: b.els.get(pin.split(".")[0], {}).get("kind")
    bridge = {net for net, pins in on_net.items() if any(kind(q) in (*_HIGH_LOW, "igbt", "D") for q in pins)}
    ground = b.nets.get(str(b.sim.get("ground") or ""))
    passive = {eid for eid, e in b.els.items() if e.get("kind") in ("L", "R", "C") and len(e.get("pins", {})) == 2}

    def far(pin):
        eid, end = pin.split(".")
        other = next((q for q in b.els[eid]["pins"] if q != end), None)
        return b.nets.get(f"{eid}.{other}")
    todo = [far(q) for sw in switches for t in b.els.get(sw, {}).get("pins", {})
            for q in on_net.get(b.nets.get(f"{sw}.{t}"), []) if kind(q) == "L" and q.split(".")[0] in passive]
    seen: set[str] = set()
    while todo:
        net = todo.pop()
        if net is None or net in seen or net in bridge or net == ground:
            continue
        seen.add(net)
        todo += [far(q) for q in on_net.get(net, []) if q.split(".")[0] in passive]
    return seen


def _carrier_offsets(b: "_Builder", sources_of: dict, carried: list[str], rates: dict, phases: dict,
                     switches_of: dict) -> dict[str, float]:
    """Start delay (s) of the carriers of each separate controller after the first: a PFC and the inverter on
    its bus, each with its own loops, as pfc_inverter3 delays its inverter carrier.  Two carriers of one
    frequency started together put both converters' commutations on the same instant every half period; the
    generic-block 单相转三相 controller (PFC and inverter at 20 kHz) stopped there in a run continued from
    0.15 s (12-11).  Loops are one controller when they share a signal or drive one converter (_power_side:
    three phase loops of one bridge keep one carrier, review 12-11).  Of K separate controllers the
    k-th is delayed k/K of the gap between their carriers' vertices (the gcd of their half periods), so no two
    of them meet.  A controller with a carrier phase of its own (output.phase, interleave) keeps it as written.
    Known limit: two converters whose loops share any signal (a bus filter both read) count as one."""
    parent: dict[str, str] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for n, sources in sources_of.items():
        for src in sources:
            parent[find(n)] = find(src)
    if not carried:
        return {}
    sides = {n: _power_side(b, switches_of.get(n, [])) for n in carried}
    for k, n in enumerate(carried):
        for m in carried[k + 1:]:
            if sides[n] & sides[m]:
                parent[find(n)] = find(m)
    roots = list(dict.fromkeys(find(n) for n in carried))
    if len(roots) < 2:
        return {}
    try:
        # triangle vertices fall every half period: any two carriers' differ by multiples of the gcd
        halves = [Fraction(1, 2) / Fraction(rates[n]).limit_denominator(1) for n in carried]
        common = math.lcm(*(h.denominator for h in halves))
        gap = Fraction(math.gcd(*(int(h * common) for h in halves)), common)
    except (ValueError, ZeroDivisionError):
        gap = Fraction(2 * _carrier_offset(rates[carried[0]], rates[carried[0]]))
    out: dict[str, float] = {}
    for k, root in enumerate(roots):
        members = [n for n in carried if find(n) == root]
        if k == 0 or any(n in phases for n in members):
            continue
        for n in members:
            out[n] = float(gap * k / len(roots))
    return out


def _star_reference(b: "_Builder", comps: dict) -> list[str]:
    """Each star point of three or more capacitors that nothing else touches, where every capacitor's
    other end is on an inductor (an LC filter's neutral, not a charge DAC), gets STAR_REFERENCE on its
    first capacitor at that end unless one of them already has a reference there.  Returns 'C.pin's."""
    on_net: dict[str, list[str]] = {}
    for pin, net in b.nets.items():
        on_net.setdefault(net, []).append(pin)
    added = []
    for net, pins in sorted(on_net.items()):
        caps = [p for p in pins if b.els.get(p.split(".")[0], {}).get("kind") == "C"]
        if len(caps) < 3 or len(caps) != len(pins):
            continue
        filters = True
        for p in caps:
            cap, pin = p.split(".")
            far = b.nets.get(f"{cap}.{'b' if pin == 'a' else 'a'}")
            filters &= any(b.els.get(q.split(".")[0], {}).get("kind") == "L" for q in on_net.get(far, []))
        # a reference already there ("0" or left out: none, the schema's default)
        if not filters or any(number(comps.get(p.split(".")[0], {}).get(f"reference_{p.split('.')[1]}") or 0,
                                     f"{p}.reference") for p in caps):
            continue
        cap, pin = min(caps).split(".")
        comps.setdefault(cap, {})[f"reference_{pin}"] = STAR_REFERENCE
        added.append(f"{cap}.{pin}")
    return added


def generic(table: dict, *, loops: list | None = None, fs: float | None = None, model: str = "switching",
            dead_time: str = DEAD, stop: float | None = None, protection: dict | None = None,
            title: str | None = None, logic: list | None = None, signals: list | None = None,
            interleave: list | None = None) -> dict:
    """Bind a controller written as loops (see the module text) to the circuit."""
    if model not in ("switching", "average"):
        raise LoopError("model 只能是 switching 或 average")
    if loops is None:
        loops = []      # a droop / VSM item alone brings its own loops; checked again below
    if not isinstance(loops, list):
        raise LoopError("loops 要列出至少一个环：[{name, ref, feedback, controller, limit, output}, ...]")
    if len(loops) > MAX_LOOPS:
        raise LoopError(f"loops 最多 {MAX_LOOPS} 个")
    # a phase-locked loop written as one signals item becomes the blocks drawn and simulated below
    from .control_pll import expand as expand_plls, rename_logic
    from .control_gfm import expand as expand_gfm, rename_logic as rename_gfm_logic
    n_signals = len(signals) if isinstance(signals, list) else 0
    loops, signals, plls = expand_plls(loops, signals, logic)
    logic = rename_logic(logic, plls)
    # droop and virtual synchronous machines the same way (a PQ block, the two power loops, 1/s, mod 2 pi)
    loops, signals, gfms = expand_gfm(loops, signals, logic)
    logic = rename_gfm_logic(logic, gfms)
    if not loops:       # a droop / VSM item brings its own two loops
        raise LoopError("loops 要列出至少一个环：[{name, ref, feedback, controller, limit, output}, ...]"
                        "（signals 里有 droop／vsm 时可以不写）")
    table = copy.deepcopy(table)
    b = _Builder(table, model)
    items: dict[str, dict] = {}
    for i, item in enumerate(loops, 1):
        if not isinstance(item, dict):
            raise LoopError(f"loops 第 {i} 项要是 {{...}}")
        unknown = set(item) - LOOP_KEYS
        if unknown:
            raise LoopError(f"loops 第 {i} 项有不认识的字段 {sorted(unknown)}，可用 {sorted(LOOP_KEYS)}")
        name = item.get("name")
        if not isinstance(name, str) or not NAME.match(name):
            raise LoopError(f"loops 第 {i} 项的 name 要是字母开头的短名（字母数字，≤12 个），如 v、i、cc")
        if name in items:
            raise LoopError(f"环名 {name} 重复")
        if "select" in item:
            if item["select"] not in ("min", "max") or not isinstance(item.get("of"), list) or len(item["of"]) < 2:
                raise LoopError(f"{name}：选择器写成 {{\"select\": \"min\" 或 \"max\", \"of\": [环名, 环名或定值, ...]}}")
            for k in ("feedback", "controller", "ref", "droop", "active_damping"):
                if k in item:
                    raise LoopError(f"{name}：选择器只取 of 里几个环的输出，不带 {k}")
        elif _passes(item):
            # a share of another loop's output straight to its own output (the shared COMP of current-mode
            # modules in parallel): no feedback, no controller, the share and its limit drawn
            ref = item.get("ref")
            if not (isinstance(ref, dict) and isinstance(ref.get("from"), str)) or item.get("limit") is None \
                    or not isinstance(item.get("output"), dict):
                raise LoopError(f"{name}：不带 feedback 和 controller 的环是“分配”：把别的环的输出按比例送到开关，"
                                "写 ref {\"from\": 环名, \"gain\": 比例}、limit 和 output（如几个峰值电流模式模块共用一个电压环）")
            bad = sorted(set(item) & {"feedforward", "divide_by", "multiply_by", "error", "controller_text",
                                       "controller_limit", "droop", "active_damping"})
            if bad:
                raise LoopError(f"{name}：分配环只有 ref、limit、output，不带 {bad}")
        else:
            for k in ("ref", "feedback", "controller"):
                if k not in item:
                    raise LoopError(f"环 {name} 缺 {k}：每个环要写给定 ref、反馈 feedback、控制器 controller"
                                    "（只把别的环的输出按比例送到开关时，feedback 和 controller 都不写）")
        items[name] = item
    logic_items = _check_logic(logic) if logic is not None else {}
    extra = len(signals) - n_signals if isinstance(signals, list) else 0
    for name, item in (_check_logic(signals, "signals", extra) if signals is not None else {}).items():
        if name in logic_items:
            raise LoopError(f"signals 的名字 {name} 和 logic 里的重复")
        logic_items[name] = item
    for name, item in logic_items.items():
        if name in items:
            raise LoopError(f"{_section(item['kind'])} 的名字 {name} 和环名重复")

    # who feeds whom: a loop's ref {"from": x}, a selector's of, any {"from": x} a loop or logic item reads
    feeds: dict[str, list[str]] = {n: [] for n in (*items, *logic_items)}
    sources_of = {**{n: _loop_sources(item) for n, item in items.items()},
                  **{n: _logic_sources(item) for n, item in logic_items.items()}}
    for n, sources in sources_of.items():
        for s in sources:
            if s not in feeds:
                raise LoopError(f"{n} 引用的 {s} 不在 loops、logic 或 signals 里")
            if s == n:
                raise LoopError(f"{n} 不能引用自己")
            feeds[s].append(n)
    for n, users in feeds.items():
        if n in logic_items:
            if not users and logic_items[n].get("output") is None:
                raise LoopError(f"{_section(logic_items[n]['kind'])}.{n} 的输出没有去处：让环的 ref（如经 select 后 "
                                f"{{\"from\": \"{n}\"}}）、feedforward、multiply_by 或别的逻辑、信号读它")
            continue
        loop_users = [u for u in users if u in items]
        if not users and "output" not in items[n]:
            raise LoopError(f"{n} 的输出没有去处：给它 output（驱动哪些开关），或让别的环的 ref 写 {{\"from\": \"{n}\"}}")
        if loop_users and "output" in items[n]:
            raise LoopError(f"{n} 已送给 {loop_users}，不能再直接驱动开关")
    order, seen = [], set()
    # an integrator is drawn before what feeds it (its input is linked last), so a chain may come
    # back to where it started through one: a phase-locked loop (park's q -> PI -> integrator -> theta)
    integrators = {n for n, it in logic_items.items() if it["kind"] == "integrator"}

    def visit(n, path=()):
        if n in path:
            raise LoopError("环或逻辑的引用成圈：" + " → ".join((*path, n)) +
                            "；控制器内部的回路要经过积分（signals 的 integrator），如锁相环")
        if n in seen:
            return
        for s in ([] if n in integrators else sources_of[n]):
            visit(s, (*path, n))
        seen.add(n)
        order.append(n)

    for n in (*items, *logic_items):
        visit(n)

    # ------------------------------------------------------------ switches each output drives
    switch_kinds = (*_HIGH_LOW, "igbt")
    driven: dict[str, dict] = {}
    used_switches: set[str] = set()
    for n, item in items.items():
        out = item.get("output")
        if out is None:
            continue
        if not isinstance(out, dict) or not out.get("switches"):
            raise LoopError(f"{n}.output 写成 {{\"switches\": [\"S1\"], \"complement\": [...]}}")
        unknown = set(out) - OUTPUT_KEYS
        if unknown:
            raise LoopError(f"{n}.output 有不认识的字段 {sorted(unknown)}，可用 {sorted(OUTPUT_KEYS)}")
        if model == "average" and len(out.get("complement") or []) != len(out["switches"]):
            # the average model replaces a leg (upper and lower switch) by its mean voltage; a single switch
            # with a diode (Boost, SEPIC, flyback) has no such leg and used to fail only at validation
            raise LoopError(f"{n}.output：平均模型只用于桥臂，switches 和 complement 要一一对应（上管、下管）；"
                            "单管加二极管的电路（Boost、SEPIC 等）请用 model: switching")
        for sw in [*out["switches"], *out.get("complement", [])]:
            if sw not in b.els or b.els[sw]["kind"] not in switch_kinds:
                raise LoopError(f"{n}.output：{sw} 不是图中的开关管")
            if sw in used_switches:
                raise LoopError(f"开关 {sw} 被两个环驱动")
            used_switches.add(sw)
        modulation = out.get("modulation", "pwm")
        if modulation not in MODULATION_TEXT:
            raise LoopError(f"{n}.output.modulation 只能是 {list(MODULATION_TEXT)}")
        if modulation == "vco" and not ("frequency_min" in out and "frequency_max" in out):
            raise LoopError(f"{n}.output：调频（vco）要写 frequency_min、frequency_max（Hz）")
        if modulation == "peak_current":
            if "band" in out:
                raise LoopError(f"{n}.output.band 只用于滞环电流控制（modulation hysteresis）")
            _check_peak(n, item, out, model)
        elif modulation == "hysteresis":
            _check_hyst(n, item, out, model)
        elif "band" in out:
            raise LoopError(f"{n}.output.band 只用于滞环电流控制（modulation hysteresis）")
        elif set(out) & set(PEAK_KEYS):
            raise LoopError(f"{n}.output：{'、'.join(k for k in PEAK_KEYS if k in out)} 只用于峰值电流模式"
                            "（modulation peak_current）")
        if modulation == "phase_shift":
            _check_phase_shift(n, out, model)
        driven[n] = out
    sv_driven: dict[str, dict] = {}
    for n, it in logic_items.items():
        if it["kind"] != "svpwm" or it.get("output") is None:
            continue
        out = it["output"]
        if not isinstance(out, dict) or not isinstance(out.get("switches"), list) or len(out["switches"]) != 3:
            raise LoopError(f"signals.{n}.output 写成 {{\"switches\": [a、b、c 三相上管], \"complement\": "
                            "[三相下管], \"frequency\": 开关频率}}")
        unknown = set(out) - {"switches", "complement", "dead_time", "frequency"}
        if unknown:
            raise LoopError(f"signals.{n}.output 有不认识的字段 {sorted(unknown)}，可用 "
                            "['complement', 'dead_time', 'frequency', 'switches']")
        lows = out.get("complement") or []
        if lows and len(lows) != 3:
            raise LoopError(f"signals.{n}.output.complement 列三相下管，与 switches 一一对应")
        if model == "average" and not lows:
            raise LoopError(f"signals.{n}.output：平均模型只用于桥臂，要写 complement（三相下管）")
        for sw in [*out["switches"], *lows]:
            if sw not in b.els or b.els[sw]["kind"] not in switch_kinds:
                raise LoopError(f"signals.{n}.output：{sw} 不是图中的开关管")
            if sw in used_switches:
                raise LoopError(f"开关 {sw} 被两处驱动")
            used_switches.add(sw)
        sv_driven[n] = out
    npc_driven: dict[str, dict] = {}
    npc_coss: list[str] = []
    for n, it in logic_items.items():
        if it["kind"] != "npc_pwm" or it.get("output") is None:
            continue
        out = it["output"]
        help_ = (f"signals.{n}.output 写成 {{\"legs\": [[a 相外上管, 内上管, 内下管, 外下管], [b 相 …], [c 相 …]], "
                 "\"dead_time\": 秒, \"frequency\": 开关频率}：外上管与内下管互补，内上管与外下管互补")
        legs = out.get("legs") if isinstance(out, dict) else None
        if (not isinstance(legs, list) or len(legs) != 3
                or not all(isinstance(leg, list) and len(leg) == 4 for leg in legs)):
            raise LoopError(help_)
        unknown = set(out) - NPC_OUTPUT_KEYS
        if unknown:
            raise LoopError(f"signals.{n}.output 有不认识的字段 {sorted(unknown)}，可用 {sorted(NPC_OUTPUT_KEYS)}")
        if model == "average":
            raise LoopError(f"signals.{n}：三电平调制只有开关模型（model \"switching\"），平均模型没有三电平桥臂")
        for sw in [s for leg in legs for s in leg]:
            if sw not in b.els or b.els[sw]["kind"] not in switch_kinds:
                raise LoopError(f"signals.{n}.output.legs：{sw} 不是图中的开关管")
            if sw in used_switches:
                raise LoopError(f"开关 {sw} 被两处驱动")
            used_switches.add(sw)
        npc_driven[n] = {**out, "switches": [leg[0] for leg in legs]}
    gate_driven: dict[str, dict] = {}
    for n, it in logic_items.items():
        if it["kind"] not in GATE_KINDS or it.get("output") is None:
            continue
        out = it["output"]
        if not isinstance(out, dict) or not isinstance(out.get("switches"), list) or not out["switches"]:
            raise LoopError(f"logic.{n}.output 写成 {{\"switches\": [\"Sby\"]}}：逻辑量为 1 时这些开关导通"
                            "（旁路接触器、预充开关、输入开关）")
        unknown = set(out) - {"switches", "text"}
        if unknown:
            raise LoopError(f"logic.{n}.output 有不认识的字段 {sorted(unknown)}，可用 ['switches', 'text']；"
                            "逻辑量直接驱动的是单管（接触器），不写 complement、频率")
        for sw in out["switches"]:
            if sw not in b.els or b.els[sw]["kind"] not in switch_kinds:
                raise LoopError(f"logic.{n}.output：{sw} 不是图中的开关管")
            if sw in used_switches:
                raise LoopError(f"开关 {sw} 被两处驱动")
            used_switches.add(sw)
        gate_driven[n] = out
    from .closed_loop import ENABLED_MODULATIONS
    for n, out in driven.items():
        en = out.get("enable")
        if en is None:
            continue
        name = _first(en)
        if not (isinstance(en, dict) and set(en) <= {"from", "text"} and name):
            raise LoopError(f"{n}.output.enable 写成 {{\"from\": 逻辑名}}：逻辑量为 1 时变换器工作，为 0 时封锁"
                            "所驱动的开关、清零只给这些开关的环的积分（欠压锁定、预充完成后再使能）")
        if name not in logic_items or logic_items[name]["kind"] not in GATE_KINDS:
            raise LoopError(f"{n}.output.enable 读 logic 里的逻辑量（{'、'.join(GATE_KINDS)}），{en['from']!r} 不是")
        modulation = out.get("modulation", "pwm")
        if modulation not in ENABLED_MODULATIONS:
            raise LoopError(f"{n}.output.enable 用于 {'、'.join(ENABLED_MODULATIONS)} 输出；{modulation} 输出还没有使能，"
                            "用逻辑量直接驱动的开关把条件写进那个逻辑量")
        if out.get("block_text") == "" and modulation not in ("peak_current", "hysteresis"):
            raise LoopError(f"{n}.output.enable 要画出 {MODULATION_TEXT[modulation]} 方块（EN 线进这个方块），"
                            "不要把 block_text 写成空")
    if not driven and not sv_driven and not npc_driven:
        raise LoopError("没有一个环驱动开关：至少一个环要写 output.switches（或 svpwm、npc_pwm 写 output）")
    comps = b.sim["components"]

    def switch_fs(out) -> float:
        if out.get("frequency"):
            return float(number(out["frequency"], "frequency"))
        if fs:
            return float(fs)
        sw = out["switches"][0]
        if comps.get(sw, {}).get("frequency"):
            return float(number(comps[sw]["frequency"], f"{sw}.frequency"))
        raise LoopError(f"{sw} 没有开关频率：给 fs 或 output.frequency")

    rates = {n: switch_fs(out) for n, out in (*driven.items(), *sv_driven.items(), *npc_driven.items())}
    code_fs = float(fs) if fs else max(rates.values())
    phases = _phases(interleave, driven, rates)
    carried = [n for n in rates if n not in driven or driven[n].get("modulation", "pwm") in ("pwm", "peak_current")]
    switches_of = {**{n: [*out["switches"], *(out.get("complement") or [])] for n, out in driven.items()},
                   **{n: [*out["switches"], *(out.get("complement") or [])] for n, out in sv_driven.items()},
                   **{n: [sw for leg in out["legs"] for sw in leg] for n, out in npc_driven.items()}}
    offsets = _carrier_offsets(b, sources_of, carried, rates, phases, switches_of)
    # a carrier phase is the switches' start delay: the carriers (ngspice, PLECS, Simulink) start there
    shift = lambda n: phases.get(n, 0.0) / 360.0 / rates[n] + offsets.get(n, 0.0)

    # ------------------------------------------------------------ draw each loop
    out_port = b.out_port              # loop or logic name -> port carrying its command
    out_text = b.out_text              # loop or logic name -> printed name of its command (into a selector)
    drive_of: dict[str, str] = {}      # loop name -> the output block bound to its switches
    loops_report, outputs = [], {}
    ref_ids: list[str] = []
    logic_report, signals_report = [], []
    enables: dict[str, str] = {}       # peak-current / hysteresis output -> the signal its EN reads (code.enables)
    en_named: set[str] = set()         # EN sources whose line already carries its name
    from .control.functions import KINDS as FN_KINDS
    for n in order:
        b.current = n
        if n in logic_items:
            ports = _logic_block(b, logic_items[n])
            kind = logic_items[n]["kind"]
            for o, p in ports.items():
                out_port[f"{n}.{o}"] = p
            if len(ports) == 1:
                out_port[n] = next(iter(ports.values()))
            entry = {"name": n, "kind": kind,
                     "signal": n if kind in ("integrator", "tf", "notch") else f"{n}.{FN_KINDS[kind].outputs[0]}"}
            if len(ports) > 1:
                entry["outputs"] = [f"{n}.{o}" for o in ports]
            if n in gate_driven:
                out = gate_driven[n]
                port = next(iter(ports.values()))
                b.links.append({"from": port, "to": [0, 0], "open": True,
                                "label": out.get("text") or b.switch_text(out["switches"]), "label_at": 0.6})
                outputs[f"{port.split('.')[0]}.{next(iter(ports))}"] = {"switches": list(out["switches"]),
                                                                      "modulation": "gate", "model": "switching"}
                for sw in out["switches"]:
                    # a contactor: on while the logic is 1, no carrier (the frequency only sizes its checks)
                    comps[sw] = _gate(comps.get(sw), 1000.0, model="switching")
                entry["drives"] = list(out["switches"])
            if n in sv_driven:
                out = sv_driven[n]
                lows = out.get("complement") or [None] * 3
                drives = []
                for o, hi, lo in zip(ports, out["switches"], lows):
                    pair = [hi] + ([lo] if lo else [])
                    b.links.append({"from": ports[o], "to": [0, 0], "open": True,
                                    "label": b.switch_text(pair), "label_at": 0.6})
                    gate = {"switches": [hi], "model": model}
                    if lo:
                        gate.update(complement=[lo], dead_time=out.get("dead_time", dead_time))
                    outputs[f"{ports[o].split('.')[0]}.{o}"] = gate     # sv.da: a function block's output
                    drives += pair
                    for sw in pair:
                        comps[sw] = _gate(comps.get(sw), rates[n], shift(n), model=model)
                entry["drives"] = drives
            if n in npc_driven:
                # phase-disposition carriers: every pair runs the same carrier, the outer pair on the
                # upper half of the leg's command (P / O), the inner pair on the lower half (O / N)
                out = npc_driven[n]
                drives = []
                for leg, (o1, o2) in zip(out["legs"], (("a1", "a2"), ("b1", "b2"), ("c1", "c2"))):
                    for o, hi, lo in ((o1, leg[0], leg[2]), (o2, leg[1], leg[3])):
                        b.links.append({"from": ports[o], "to": [0, 0], "open": True,
                                        "label": b.switch_text([hi, lo]), "label_at": 0.6})
                        outputs[f"{ports[o].split('.')[0]}.{o}"] = {
                            "switches": [hi], "complement": [lo], "dead_time": out.get("dead_time", dead_time),
                            "model": model}
                        for sw in (hi, lo):
                            comps[sw] = _gate(comps.get(sw), rates[n], shift(n), model=model)
                            if not number(comps[sw].get("output_capacitance") or 0, f"{sw}.output_capacitance"):
                                comps[sw].update(NPC_COSS)
                                npc_coss.append(sw)
                    drives += list(leg)
                entry["drives"] = drives
                if logic_items[n].get("balance") is not None:
                    entry["balance"] = {"gain": logic_items[n]["balance"]["gain"]}
            (logic_report if kind in LOGIC_ITEMS else signals_report).append(entry)
            continue
        item = items[n]
        if "select" in item:
            fn = item["select"]
            srcs = item["of"]
            if isinstance(srcs[0], str):
                if srcs[0] not in out_port:
                    raise LoopError(f"{n}.of 第一项 {srcs[0]} 不是环名")
            else:
                raise LoopError(f"{n}.of 第一项要是环名，定值或测量量（如电流上限）写在后面")
            port = b.port_of(srcs[0], f"{n}.of")
            for j, s in enumerate(srcs[1:], 1):
                if isinstance(s, dict) and "from" in s:
                    s = s["from"]
                # inputs far enough apart that the block feeding one and the tag feeding the other
                # stand level with their ports without touching
                bid = b.block(f"{n}{j}" if len(srcs) > 2 else n, "block", fn.upper(), size=[0.9, 1.3])
                b.functions[bid] = {"fn": fn, "in": {"a": "w+0.4", "b": "w-0.4"}, "out": {"y": "e"}}
                b.link(port, f"{bid}.w+0.4", out_text.get(srcs[0]) if j == 1 else None)
                if isinstance(s, str):
                    b.link(b.port_of(s, f"{n}.of"), f"{bid}.w-0.4", out_text.get(s))
                else:   # a set value (a current limit) or a measured signal compared with the loop's command
                    other = b.signal(s, f"{n}.of[{j}]", f"{n}v{j}", reference=True)
                    if isinstance(s, (int, float)) or "value" in s or "values" in s:
                        ref_ids.append(f"{n}v{j}")
                    b.link(other, f"{bid}.w-0.4")
                port = f"{bid}.e"
            report = {"loop": n, "name": item.get("title") or f"{fn.upper()} 选择", "select": fn,
                      "of": [x if isinstance(x, str) else b.inputs.get(f"{n}v{j}") for j, x in enumerate(srcs)]}
        elif _passes(item):
            ref = item["ref"]
            if set(ref) - {"from", "text", "gain", "gain_text"}:
                raise LoopError(f"{n}.ref 分配环只写 from（和 text、gain、gain_text）")
            port = b.port_of(ref["from"], f"{n}.ref")
            if ref.get("gain") is not None:
                k = ref["gain"]
                if not isinstance(k, (int, float)) or isinstance(k, bool) or k == 0:
                    raise LoopError(f"{n}.ref.gain 要是非零数值")
                gid = b.block(f"{n}k", "block", ref.get("gain_text") or _gain_text(k))
                b.tf[gid] = {"gain": _r(k, 6)}
                b.link(port, f"{gid}.w")
                port = f"{gid}.e"
            limit = item["limit"]
            if not (isinstance(limit, list) and len(limit) == 2 and all(isinstance(x, (int, float)) for x in limit)
                    and limit[0] < limit[1]):
                raise LoopError(f"{n}.limit 写成 [下限, 上限]")
            lid = b.block(f"{n}l", "limiter")
            b.limits[lid] = {"min": _r(limit[0], 6), "max": _r(limit[1], 6)}
            b.link(port, f"{lid}.w", ref.get("text"))
            port = f"{lid}.e"
            report = {"loop": n, "name": item.get("title") or f"{n} 分配", "reference": ref["from"],
                      **({"gain": ref["gain"]} if ref.get("gain") is not None else {}),
                      "limit": list(limit), "basis": "分配：别的环的输出乘比例、限幅后直接送开关，没有自己的反馈和控制器"}
        else:
            ref = item["ref"]
            fb_flip = False     # a negative feedback gain folded into the junction's sign
            fb_spec = item["feedback"]
            fb_spec = {"probe": fb_spec} if isinstance(fb_spec, str) else fb_spec
            if not isinstance(fb_spec, dict):
                raise LoopError(f"{n}.feedback 写测量通道名或 {{probe / current / voltage, text, gain, filter}}")
            if "from" in fb_spec:
                # a measured quantity the controller computes itself (an rms, an average, a peak)
                if str(fb_spec["from"]).split(".")[0] not in logic_items:
                    raise LoopError(f"{n}.feedback 的 from 只读 signals 或 logic 里的量（如 rms、average），"
                                    f"{fb_spec['from']!r} 不是")
                fb_port = b.signal(fb_spec, f"{n}.feedback", f"{n}fb", reference=False)
                fb_text = fb_spec.get("text") or f"$\\mathrm{{{fb_spec['from']}}}$"
                fb_report = {"from": fb_spec["from"]}
            elif (set(fb_spec) <= {"value", "text"} and isinstance(fb_spec.get("value"), (int, float))
                  and not isinstance(fb_spec["value"], bool) and fb_spec["value"] == 0
                  and item.get("error", "ref-feedback") == "ref-feedback" and item.get("droop") is None):
                # a feedback of 0 subtracts nothing: no junction and no "0" (12-07 trial run drew
                # u_m - 0); the set value goes straight into the controller, the same simulation
                fb_port, fb_text, fb_report = None, "$0$", {"value": 0}
            else:
                k = fb_spec.get("gain")
                if (isinstance(k, (int, float)) and not isinstance(k, bool) and k < 0
                        and not fb_spec.get("gain_text")):
                    # a negative feedback gain into the junction's minus input subtracts a negative
                    # (12-08 trial run: I_m through "-1" into "-"): the signal goes into the other
                    # input through |k|, no block for k = -1, the same sum simulated and drawn
                    fb_spec, fb_flip = {**fb_spec, "gain": -k}, True
                fb_port = b.signal(fb_spec, f"{n}.feedback", f"{n}fb", reference=False, side="n")
                fb_text = next(x["text"] for x in b.blocks if x["id"] == f"{n}fb")
                fb_report = b.inputs[f"{n}fb"]["probe"]
            # a feedback out of a coordinate transform (i_d from a Park block) runs straight on into
            # the summing junction from the left and the set value comes from above (the upper output)
            # or below, as dq loops are drawn: the transform chain then reads left to right into the
            # loop instead of hanging under it
            ref_side, fb_side = "w", "s"
            if (isinstance(fb_spec, dict) and "from" in fb_spec and fb_port.split(".")[0] in b.multi
                    and not (isinstance(ref, dict) and "from" in ref)):
                fb_side, fb_at = "w", fb_port.split(".", 1)[1][1:]
                # below for the lower of two such loops on one transform (i_q under i_d), and when
                # another loop on the same transform takes its feedback from below (an i_q loop under
                # a speed loop): that line rises through the gap above this loop, where a set value
                # from above would stand.  A single loop (a PLL on v_q) takes it from above, which
                # leaves the room under it to the next loop's set value.
                base = fb_port.split(".")[0]
                others = [it for m, it in items.items() if m != n and isinstance(it.get("feedback"), dict)
                          and str(it["feedback"].get("from", "")).split(".")[0] == base]
                rising = any(isinstance(it.get("ref"), dict) and "from" in it["ref"] for it in others)
                ref_side = "s" if rising or (fb_at and float(fb_at) < 0 and others) else "n"
            if isinstance(ref, dict) and "from" in ref:
                if set(ref) - {"from", "text", "gain", "gain_text"}:
                    raise LoopError(f"{n}.ref 引用别的环时只写 from（和 text、gain、gain_text）")
                ref_port = b.port_of(ref["from"], f"{n}.ref")
                ref_label = ref.get("text") or _star(fb_text)
                if ref.get("gain") is not None:
                    # a share of the outer command (k_j of a total current in current sharing)
                    k = ref["gain"]
                    if not isinstance(k, (int, float)) or isinstance(k, bool) or k == 0:
                        raise LoopError(f"{n}.ref.gain 要是非零数值")
                    gid = b.block(f"{n}k", "block", ref.get("gain_text") or _gain_text(k))
                    b.tf[gid] = {"gain": _r(k, 6)}
                    b.link(ref_port, f"{gid}.w")
                    ref_port = f"{gid}.e"
            else:
                ref_port = b.signal(ref, f"{n}.ref", f"{n}ref", reference=True, default_text=_star(fb_text),
                                    side={"w": "e", "n": "s", "s": "n"}[ref_side])
                ref_label = None
                ref_ids.append(f"{n}ref")
            error = item.get("error", "ref-feedback")
            if error not in ("ref-feedback", "feedback-ref"):
                raise LoopError(f"{n}.error 只能是 ref-feedback（默认，给定减反馈）或 feedback-ref（反馈减给定，"
                                "如占空比增大反馈量减小的环）")
            plus, minus = (ref_side, fb_side) if error == "ref-feedback" else (fb_side, ref_side)
            signs = {plus: "+", minus: "-"}
            droop_port = None
            if item.get("droop") is not None:
                # DC droop: the set value falls by R_d times a current (u* = U_0 - R_d i_o), drawn as
                # that current through an R_d block into the junction from above, with the
                # feedback's sign (the same as lowering the set value)
                droop_port, droop_gain = _droop(b, n, item["droop"], (ref_side, fb_side))
                signs["n"] = signs[fb_side]
            if fb_flip:
                signs[fb_side] = "+" if signs[fb_side] == "-" else "-"
            if fb_port is None:
                sid, entry, entry_label = None, ref_port, ref_label
            else:
                sid = b.block(f"{n}e", "sum", signs=signs)
                b.link(ref_port, f"{sid}.{ref_side}", ref_label)
                b.link(fb_port, f"{sid}.{fb_side}", fb_spec.get("text") if "from" in fb_spec else None)
                if droop_port is not None:
                    b.link(droop_port, f"{sid}.n")
                entry, entry_label = f"{sid}.e", None
            ctl = item["controller"]
            if not isinstance(ctl, dict) or not ctl:
                raise LoopError(f"{n}.controller 写成传递函数，如 {{\"pi\": {{\"kp\": 0.05, \"ki\": 40}}}}、"
                                "{\"pid\": {...}}、{\"gain\": 2}、{\"num\": [...], \"den\": [...]}")
            form = next((k for k in ("pi", "pid", "pr", "comp", "lpf", "num", "gain") if k in ctl), None)
            if form is None:
                raise LoopError(f"{n}.controller 要含 pi / pid / pr / comp / num / gain 之一")
            ctext = item.get("controller_text") or (_gain_text(ctl['gain']) if form == "gain" and
                                                     isinstance(ctl["gain"], (int, float)) else
                                                     TF_TEXT.get(form, "$G_{c}$"))
            # a gain of exactly 1 straight into the loop's limit (or out) is no block: a paper does not
            # draw a box that passes its input on, and its clamp, when it has one, is the limiter's own
            # (nothing between them), so the simulation is the same without it
            unity = (form == "gain" and len(ctl) == 1 and not isinstance(ctl["gain"], bool) and ctl["gain"] == 1
                     and not item.get("controller_text") and item.get("controller_limit") is None
                     and not item.get("feedforward") and item.get("active_damping") is None
                     and item.get("multiply_by") is None and item.get("divide_by") is None)
            if unity:
                cid, port = None, entry
            else:
                cid = b.block(f"{n}c", "block", ctext)
                b.tf[cid] = copy.deepcopy(ctl)
                b.link(entry, f"{cid}.w", entry_label)
                port = f"{cid}.e"
            b.anchors.add(sid or cid or entry.split(".", 1)[0])
            limit = item.get("limit")
            if limit is not None:
                if (not isinstance(limit, (list, tuple)) or len(limit) != 2
                        or not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in limit)
                        or not limit[0] < limit[1]):
                    raise LoopError(f"{n}.limit 写成 [下限, 上限]，下限小于上限")
            ffs = item.get("feedforward") or []
            if not isinstance(ffs, list) or len(ffs) > 2:
                raise LoopError(f"{n}.feedforward 是至多两项的列表，每项和反馈一样写（probe / current / voltage / "
                                "value，sign 可写 \"-\"）")
            if limit is None and item.get("controller_limit") is not None:
                raise LoopError(f"{n}.controller_limit 和 limit 一起用：limit 是最后输出（如占空比）的限幅，"
                                "controller_limit 是控制器自身输出的限幅")
            damping = item.get("active_damping")
            if damping is not None and n in driven and driven[n].get("modulation", "pwm") != "pwm":
                raise LoopError(f"{n}.active_damping 只用于输出电压（占空比）指令的环：{driven[n].get('modulation')} "
                                "调制的环输出不是桥臂电压")
            # a capacitor-current damping term moves like a measured feedforward: the controller gets room
            own = _controller_limit(n, item, limit, ffs + ([{"probe": "active_damping"}] if damping is not None else []))
            if own is not None and cid is not None:
                # the controller is clamped too, so its integrator stops while the output is limited
                b.limits[cid] = {"min": _r(own[0], 6), "max": _r(own[1], 6)}
                if (form == "gain" and len(ctl) == 1 and not isinstance(ctl["gain"], bool) and ctl["gain"] == 1
                        and not item.get("controller_text")):
                    # a gain of 1 clamped is a saturation: drawn as a box marked 1 it hid the clamp
                    # (12-07 trial run, before a division by the bus voltage); same simulation
                    drawn = next(x for x in b.blocks if x["id"] == cid)
                    drawn.update(type="limiter", size=[0.8, 0.6])
                    drawn.pop("text", None)
                    b.tf.pop(cid, None)
            ad_report = ad_port = None
            if damping is not None:
                # capacitor-current active damping: H x i_C from below into a junction right after the
                # controller, minus (the bridge voltage loses K_pwm H i_C: a resistor across C); with one
                # feedforward it shares that junction (from above +, from below -), one column less
                ad_port, ad_report = _active_damping(b, n, damping)
                if len(ffs) != 1:
                    aid = b.block(f"{n}ad", "sum", signs={"w": "+", "s": "-"})
                    b.link(port, f"{aid}.w")
                    b.link(ad_port, f"{aid}.s")
                    port, ad_port = f"{aid}.e", None
            if ffs:
                sides = {"w": "+"}
                ff_ports = []
                for j, ff in enumerate(ffs, 1):
                    ff = {"probe": ff} if isinstance(ff, str) else ff
                    side = "n" if j == 1 else "s"
                    sign = ff.get("sign", "+") if isinstance(ff, dict) else "+"
                    if sign not in ("+", "-"):
                        raise LoopError(f"{n}.feedforward 第 {j} 项的 sign 只能是 + 或 -")
                    sides[side] = sign
                    # a plain number is a fixed term, as in a comparator's threshold; anything else is refused by name
                    term = {k: v for k, v in ff.items() if k != "sign"} if isinstance(ff, dict) else ff
                    ff_ports.append((b.signal(term, f"{n}.feedforward[{j}]",
                                              f"{n}ff{j}", reference=False, side="s" if side == "n" else "n"), side))
                if ad_port is not None:
                    sides["s"] = "-"
                fid = b.block(f"{n}f", "sum", signs=sides)
                b.link(port, f"{fid}.w")
                for p, side in ff_ports:
                    b.link(p, f"{fid}.{side}")
                if ad_port is not None:
                    b.link(ad_port, f"{fid}.s")
                port = f"{fid}.e"
            for key, kind in (("multiply_by", "mul"), ("divide_by", "div")):
                if item.get(key) is not None:
                    spec = item[key]
                    p = b.signal({"probe": spec} if isinstance(spec, str) else spec, f"{n}.{key}",
                                 f"{n}{kind[0]}v", reference=False, side="n")
                    mid = b.block(f"{n}{kind}", kind)
                    b.link(port, f"{mid}.w")
                    b.link(p, f"{mid}.s")
                    if kind == "div":
                        b.limits[mid] = {"num": "w"}
                    port = f"{mid}.e"
            if limit is not None and (ffs or damping is not None or item.get("multiply_by") or item.get("divide_by")):
                lid = b.block(f"{n}l", "limiter")
                b.limits[lid] = {"min": _r(limit[0], 6), "max": _r(limit[1], 6)}
                b.link(port, f"{lid}.w")
                port = f"{lid}.e"
            elif limit is not None:
                # the limit sits on the controller (anti-windup); draw it as the limiter the reader expects
                lid = b.block(f"{n}l", "limiter")
                b.limits[lid] = {"min": _r(limit[0], 6), "max": _r(limit[1], 6)}
                b.link(port, f"{lid}.w")
                port = f"{lid}.e"
            report = {"loop": n, "name": item.get("title") or f"{n} 环", "block": cid or sid or entry.split(".", 1)[0],
                      **({"unity_gain": "增益为 1，图上不画方块（仿真相同）"} if cid is None else {}),
                      **({"feedback_sign": "反馈增益为负：反馈改进求和点另一个符号的输入、乘增益的绝对值"
                          "（-1 不画方块），求和结果和仿真相同"} if fb_flip else {}),
                      "controller": copy.deepcopy(ctl), "feedback": fb_report,
                      "reference": ref["from"] if isinstance(ref, dict) and "from" in ref
                      else b.inputs.get(f"{n}ref"),
                      **({"limit": list(limit)} if limit is not None else {}),
                      **({"controller_limit": [_r(own[0], 6), _r(own[1], 6)]}
                         if own is not None and (ffs or damping is not None or item.get("multiply_by")
                                                 or item.get("divide_by")) else {}),
                      **({"droop": droop_gain} if droop_port is not None else {}),
                      **({"active_damping": ad_report} if ad_report is not None else {}),
                      "basis": "增益由调用方给出（未在此整定）"}
        if items[n].get("limit") is not None and "select" in item:
            limit = item["limit"]
            lid = b.block(f"{n}l", "limiter")
            b.limits[lid] = {"min": _r(limit[0], 6), "max": _r(limit[1], 6)}
            b.link(port, f"{lid}.w")
            port = f"{lid}.e"
        out_port[n] = port
        # the block that carries the loop's output: a control probe records it under this name
        report["signal"] = port.split(".", 1)[0]
        if n in driven:
            out = driven[n]
            modulation = out.get("modulation", "pwm")
            text = out.get("block_text", MODULATION_TEXT[modulation])
            if modulation in ("peak_current", "hysteresis"):
                drive = port.split(".")[0]
                en_port = None
                if out.get("enable") is not None:
                    # no PWM block to carry the EN: it runs into the flip-flop (the hysteresis block), which
                    # is drawn outside the code, so the control table names it in code.enables
                    en_port = b.port_of(out["enable"]["from"], f"{n}.output.enable")
                    enables[drive] = _logic_signal(b, en_port)
                    report["enable"] = out["enable"]["from"]
                report["drives"] = [*out["switches"], *out.get("complement", [])]
                for sw in report["drives"]:
                    comps[sw] = _gate(comps.get(sw), rates[n], shift(n), model=model)
                if modulation == "peak_current":
                    peak = _peak_drawing(b, n, out, drive, en_port)
                    if n in phases:
                        report["phase_deg"] = phases[n]
                        from .protection_chain import peak_prefix
                        clock = next(x for x in b.blocks if x["id"] == f"{peak_prefix(drive)}clk")
                        clock["label"] = _phase_text(phases[n])
                    report["peak_current"] = {k: v for k, v in peak.items() if k != "sense_labels"}
                else:
                    peak = _hyst_drawing(b, n, out, drive, en_port)
                    report["hysteresis"] = {k: v for k, v in peak.items() if k != "sense_labels"}
                entry = {"switches": list(out["switches"])}
                if out.get("complement"):
                    entry.update(complement=list(out["complement"]), dead_time=out.get("dead_time", dead_time))
                entry.update(model=model, modulation=modulation, **peak)
                outputs[drive] = entry
                drive_of[n] = drive
                loops_report.append(report)
                continue
            if text:
                pid = b.block(f"{n}m", "block", text,
                              **({"label": _phase_text(phases[n])} if n in phases else {}))
                b.link(port, f"{pid}.w")
                if out.get("enable") is not None:
                    # EN into the PWM block from above: the simulation switches its gates off and clears
                    # the integrators that only feed it while the logic is 0 (closed_loop.enables)
                    b.functions[pid] = {"fn": "enable", "in": {"d": "w", "en": "n"}, "out": {"y": "e"}}
                    src = b.port_of(out["enable"]["from"], f"{n}.output.enable")
                    # one EN signal into several PWM blocks is one branched line: name it once
                    b.link(src, f"{pid}.n", None if src in en_named else (out["enable"].get("text") or "EN"))
                    en_named.add(src)
                    report["enable"] = out["enable"]["from"]
                    drive = f"{pid}.y"
                else:
                    b.tf[pid] = {"gain": 1}
                    drive = pid
                port = f"{pid}.e"
            else:
                drive = port.split(".")[0]
            label = out.get("text") or b.switch_text([*out["switches"], *out.get("complement", [])])
            b.links.append({"from": port, "to": [0, 0], "open": True, "label": label, "label_at": 0.6})
            entry = {"switches": list(out["switches"])}
            if out.get("complement"):
                entry.update(complement=list(out["complement"]), dead_time=out.get("dead_time", dead_time))
            entry["model"] = model
            if modulation != "pwm":
                entry["modulation"] = modulation
            for k in ("frequency_min", "frequency_max"):
                if k in out:
                    entry[k] = out[k]
            outputs[drive] = entry
            drive_of[n] = drive
            report["drives"] = [*out["switches"], *out.get("complement", [])]
            rate = rates[n]
            for sw in [*out["switches"], *out.get("complement", [])]:
                comps[sw] = _gate(comps.get(sw), rate, shift(n), model=model)
            if n in phases:
                report["phase_deg"] = phases[n]
        loops_report.append(report)

    # an integrator's input, linked now that every item is drawn; one on a chain back to itself is read
    # one sample late in the generated C (the continuous models need nothing: it is a state)
    for spec, what, dst, lab in b.pending:
        b.link(b.signal(spec, what, "", reference=False), dst, lab)

    def reaches(n, target, seen=None):
        seen = set() if seen is None else seen
        for s_ in sources_of[n]:
            if s_ == target or (s_ not in seen and not seen.add(s_) and reaches(s_, target, seen)):
                return True
        return False

    for n in sorted(integrators):
        if reaches(n, n):
            b.limits[n] = {"delay": 1}
    # a transform output nothing reads (park's d when only q is used) is not declared: every
    # declared port needs its line
    starts = {link["from"] for link in b.links if isinstance(link.get("from"), str)}
    for n in b.multi:
        fn = b.functions[n]
        fn["out"] = {k: port for k, port in fn["out"].items() if f"{n}.{port}" in starts}
        for entry in signals_report:
            if entry["name"] == n and "outputs" in entry:
                entry["outputs"] = [f"{n}.{k}" for k in fn["out"]]

    b.current = None
    # ------------------------------------------------------------ protection: simulated and drawn from one declaration
    prot_section = None
    if protection is not None:
        prot_section = _protections(b, protection, driven, drive_of, ref_ids, items, logic_items)

    # ------------------------------------------------------------ the control table and its binding
    control = {"kind": "control", "name": "generic", "profile": table.get("profile", "ieee-double"),
               "title": title or "Closed-loop controller", "blocks": b.blocks, "links": b.links,
               **({"functions": b.functions} if b.functions else {}),
               "loop": {"params": {}, "tf": b.tf},
               "code": {"fs": code_fs, "method": "tustin", "arith": "float", "outputs": list(outputs),
                        "blocks": b.limits, **({"enables": enables} if enables else {}),
                        **({"external": b.external} if b.external else {})}}
    # two controllers sharing no line (a PFC and the inverter after it) are laid out one under the
    # other: laid out together the second one's rows were squeezed under the first and lines found
    # no room; the protection chains still go below both
    apart = _controller_parts(b.blocks, b.links, b.anchors | {f"{n}e" for n in items},
                              {bid for part in b.parts for bid in part})
    control, layout = _lay_out(control, b, apart)
    if layout["how"] == "routed":
        control = _en_trunk_left(control, {blk for n, it in items.items()
                                           if isinstance(it.get("output"), dict) and it["output"].get("enable")
                                           for blk in _enabled_block(n, it["output"], drive_of[n])})
    sim = b.sim
    if stop is not None:
        if not stop > 0:
            raise LoopError("stop 要为正")
        fastest = max([rates[n] for n in rates] + [float(number(c["frequency"], "frequency"))
                                                     for c in comps.values() if isinstance(c, dict) and c.get("frequency")]
                      # a VCO output has to be resolved at its highest frequency (closed_loop.vco_lines refuses less)
                      + [float(number(o["frequency_max"], "frequency_max")) for o in outputs.values() if o.get("modulation") == "vco"])
        paired_pwm = any(o.get("complement") and o.get("model", model) == "switching"
                         and o.get("modulation", "pwm") == "pwm" for o in outputs.values())
        sim["transient"] = _transient(model, 1 / fastest, stop, paired_pwm=paired_pwm)
    entries = prot_section if isinstance(prot_section, list) else [prot_section] if prot_section else []
    cycle = any(isinstance(p, dict) and p.get("mode") == "cycle_by_cycle" for p in entries)
    peak = any(out.get("modulation") == "peak_current" for out in driven.values())
    shifted = any(out.get("modulation") == "phase_shift" for out in driven.values())
    hyst = [n for n, out in driven.items() if out.get("modulation") == "hysteresis"]
    if (cycle or peak or hyst or shifted) and stop is not None and model != "average":
        # a phase-shift bridge with switch output capacitance and a 100 ns dead time: trapezoidal steps
        # stopped at a lagging-leg transition ("timestep too small" at 20-90 us), Gear ran it
        # the peak current comparator is the same latch as a cycle-by-cycle limit: trapezoidal
        # steps took 16.6 s for 0.3 ms of a 100 kHz Boost, Gear 0.06 s
        # trapezoidal steps stalled the 2007 E SEPIC with a cycle-by-cycle limit (4.64 ms into
        # the rated run, over 300 s for 10 ms); Gear ran the same 10 ms in 6 s
        sim["transient"]["gear_reltol"] = "1m"
    closed = {"control": control, "inputs": b.inputs, "outputs": outputs}
    if prot_section:
        closed["protection"] = prot_section
    table["closed_loop"] = closed
    leg_coss = _logic_legs(b, gate_driven, comps)
    star_refs = _star_reference(b, comps)
    start = _start_chain(table)
    notes = ["控制器按给出的环结构生成：每个环都画成 给定 → 求和点（给定 − 反馈）→ 控制器 → 限幅，"
             "驱动开关的环再经 PWM 方块，箭头处写所驱动的开关；仿真用的就是这张图",
             "增益由调用方给出，此工具不整定：dc-dc 可先用 tune_controller 求 kp/ki，再用 run_design_cases 核对",
             "有限幅的环，限幅同时加在控制器上（积分不饱和）；图上画成单独的限幅方块"]
    if prot_section:
        notes.append("保护：每条保护单独画成一条链（检测 → 滤波 → 比较器（检测量 +、动作值 −）→ SR 锁存的 S，Q → Disable；"
                     "复位按钮 Reset → R，动作后延时重试画成 Q → Delay → R；逐周期限流画成 比较 → 触发器 S、CLK → R、"
                     "Q → Turn off），不画在给定通路上。链上的方块和数值就是 "
                     "closed_loop.protection 仿真执行的那几条：锁存的封锁所列开关、控制器积分清零；逐周期限流只关断"
                     "当前开关周期余下的部分。图和声明对不上时校验报 protection-diagram-mismatch")
    if peak:
        notes.append("峰值电流模式：环的输出是峰值电流指令（A），限幅上限就是逐周期限流值。每个开关周期时钟置位 RS 触发器"
                     "开通（开头的前沿消隐时间内不比较），检测电流加斜坡补偿碰到指令时复位（关断到周期结束），到 max_duty（默认 0.9）"
                     "也关断。占空比可能超过 50% 时 slope 取电感电流下降斜率的一半以上，否则次谐波振荡。图上画成 "
                     "指令 − 检测电流 → 比较器 − 端、Ramp（斜坡）→ 比较器 + 端（slope 为 0 时指令 → − 端、电流 → + 端），"
                     "比较器 → R，CLK（时钟）→ S，Q → 开关；仿真执行的就是这张图。只在 ngspice 里仿真，"
                     "PLECS / Simulink 导出会拒绝；仿真用 Gear 积分" +
                     ("（已写入 transient.gear_reltol = 1m）" if stop is not None and model != "average" else
                      "，没给 stop 所以没写，请用 set_simulation 加上 transient.gear_reltol = 1m"))
    if any(out.get("modulation") == "phase_shift" for out in driven.values()):
        notes.append("移相全桥：环的输出是有效占空比 D（0～1，限幅写在环的 limit 上，常取上限 0.9～0.95 给换流留时间）。"
                     "两个桥臂都是 50 % 方波、上下管互补（dead_time 推迟各自开通，零电压开通靠这段时间给结电容充放电）；"
                     "两臂状态不同时桥臂电压为 ±Uin：滞后臂（switches[1]／complement[1]）动作开始传输，超前臂"
                     "（switches[0]／complement[0]）动作结束传输，超前臂上管比滞后臂上管晚 D × 180° 开通，"
                     "每半周期里有 D 的时间传输。超前臂关断时有折算的负载电流，零电压开通容易；滞后臂只靠漏感"
                     "（谐振电感）的能量，轻载或死区过长时先失去零电压开通。全波整流输出约 D·Uin/n（n 为原边对一个副边"
                     "绕组的匝比），漏感换流会丢掉一部分占空比（约 4·Lk·Io·fs/(n·Uin)，Io 为输出电流），由电压环补上。"
                     "图上画成 PS-PWM 方块；只在 ngspice 里仿真，PLECS / Simulink 导出会拒绝；生成的 C 只算 D，"
                     "相位在单片机 PWM 外设里设（移相寄存器 = D × 半周期计数）。仿真用 Gear 积分" +
                     ("（已写入 transient.gear_reltol = 1m）" if stop is not None and model != "average" else
                      "，没给 stop 所以没写，请用 set_simulation 加上 transient.gear_reltol = 1m") +
                     "：带开关输出电容、死区 100 ns 的桥臂，梯形积分会在滞后臂换流时步长卡死。"
                     "要读零电压开通（开通瞬间的 v_ds）时，把 transient 的 step 和 max_step 取到死区的五分之一左右"
                     "（死区 100 ns 取 20 ns）：结电容换流只有几十纳秒，步长 50 ns 时读出的开通电压偏高，像是失去了零电压开通")
    if hyst:
        notes.append(f"滞环电流控制（{'、'.join(hyst)}）：环的输出是电流指令（A），检测电流低于 指令 − band/2 时开通 switches、"
                     "高于 指令 + band/2 时关断（complement 相反，dead_time 推迟各自开通），电流纹波峰峰值约等于 band。"
                     "没有载波，开关频率随工作点变：Buck 约 V_in·D(1−D)/(L·band)，Boost 约 V_in·D/(L·band)，"
                     "逆变器在一个工频周期里变化几倍；output.frequency 只定仿真步长和开关边沿，取预计的最高开关频率。"
                     "图上画成 指令 − 检测电流（求和点，电流从下方进）→ 滞环方块（下面印 ±band/2）→ 开关，仿真执行的就是这张图。"
                     "只在 ngspice 里仿真，PLECS / Simulink 导出会拒绝；生成的 C 不含滞环比较器（它是模拟电路，"
                     "单片机里用比较器外设或高速采样另做）；仿真用 Gear 积分" +
                     ("（已写入 transient.gear_reltol = 1m）" if stop is not None and model != "average" else
                      "，没给 stop 所以没写，请用 set_simulation 加上 transient.gear_reltol = 1m"))
    if cycle:
        notes.append("有逐周期限流时仿真用 Gear 积分（transient.gear_reltol = 1m" +
                     ("，已写入" if stop is not None and model != "average" else "，没给 stop 所以没写，请用 set_simulation 加上") +
                     "）：默认梯形积分在开关电流贴着动作值时步长会缩到极小，2007 E 额定输入 10 ms 跑不完 300 s")
    if gfms:
        for rep in gfms:
            n = rep["name"]
            signal = {e.get("loop"): e.get("signal") for e in loops_report}
            for entry in loops_report:
                if entry.get("loop") in (f"{n}w", f"{n}e"):
                    entry.update(gfm=n, basis=rep["basis"])
            rep["record"] = {"omega": signal.get(f"{n}w"), "e": signal.get(f"{n}e"), "theta": f"{n}th.y",
                             "p": f"{n}pq.p", "q": f"{n}pq.q"}
        notes.append("下垂／虚拟同步：signals 里写一项 droop 或 vsm，展开成图上的 Clarke ×2 → PQ calc. → "
                     "(P* − P) 经 m_p/(1+τ_p s)（虚拟同步为 1/(Js+D)）加 ω₀ 得 ω → 1/s → mod 2π 得 θ，"
                     "(Q* − Q) 经 n_q/(1+τ_q s) 加 E₀ 得内电势 E；写 output 和 vdc 时再经反 Park(E, 0, θ) → SVPWM 直接驱动三相桥。"
                     "别的环读 名字.theta、名字.omega、名字.e、名字.p、名字.q；稳态关系见 gfm[].basis，记录波形用 gfm[].record")
    if plls:
        for rep in plls:
            for entry in loops_report:
                if entry.get("loop") == f"{rep['name']}w":
                    entry.update(pll=rep["name"], basis=rep["basis"])
                    rep["record"] = {"omega": entry.get("signal"), "theta": f"{rep['name']}th.y"}
        notes.append("锁相环：signals 里写一项 pll（三相）或 sogi_pll（单相），展开成图上的 Clarke（或 SOGI）→ Park → "
                     "v_q 经 PI 加额定 ω₀ → 限幅 → 1/s → mod 2π，仿真执行的就是这些方块。别的环和信号用 {\"from\": \"名字.theta\"}、名字.omega、名字.d（幅值）、名字.q 读它；"
                     "θ 的约定是 v_a（单相为输入电压）= V cos θ，与电压同相的电流给定写 I cos θ（dq 里 i_d = I）。"
                     "PI 按 amplitude 和 bandwidth 自动整定（见 pll[].basis）；记录波形用控制量测量通道 "
                     "{\"kind\": \"control\", \"signal\": pll[].record 里的名字}")
    if npc_driven:
        notes.append("三电平调制（npc_pwm）：每相两路占空比，x1 驱动外上管（与内下管互补）、x2 驱动内上管（与外下管互补），"
                     "同相层叠载波；桥臂停在一侧的那一对管仍按最小脉宽每周期开一次（开关上升加下降时间的 5 倍，各 50 ns 时 0.5 µs），"
                     "这段时间桥臂短暂到另一侧电平，平均电压误差约为最小脉宽占开关周期的比例。中点平衡 K 的符号随功率方向："
                     "逆变为正、整流为负，符号反了中点越跑越偏" +
                     (f"。{'、'.join(npc_coss)} 没有输出电容，按 1 nF 串 100 Ω 补上（output_capacitance、"
                      "output_capacitance_esr）：两只管都关断时桥臂内部节点只连着箝位二极管，整流方向换流时会解出"
                      "上万安的假电流、中点电压一步跳几十伏；要用器件手册的 Coes 时直接改这两个值" if npc_coss else ""))
    if b.notches:
        fast = sorted({bid[:-3] for bid, _ in b.notches if bid.endswith("fbn") and bid[:-3] in driven})
        notes.append("陷波器：(s²+ω₀²)/(s²+ω₀s/q+ω₀²) 画成 Notch 方块、下面写 f_n，仿真和生成的 C 都是它。"
                     "只放在穿越频率远低于陷波频率（约五分之一以下）的慢环里，例如单相 PFC、单相逆变器直流母线电压环"
                     "滤 100 Hz 二倍频；放进环的带宽以内（直接驱动开关的电流环、快电压环）会让环在陷波频率附近振荡。"
                     "生成单精度 C 代码时陷波频率远低于采样频率（100 Hz 对 100 kHz）系数会失准，生成代码时有提示："
                     "把这一环降频运行或改用 double" +
                     (f"。注意 loops 里 {'、'.join(fast)} 直接驱动开关，请确认它的穿越频率远低于陷波频率" if fast else ""))
    damped = [e for e in loops_report if e.get("active_damping")]
    if damped:
        found = "；".join(f"{e['loop']}：{e['active_damping']['basis']}" for e in damped)
        notes.append("有源阻尼（电容电流反馈）：H × 电容电流从控制器输出里减掉（图上从下方进控制器后的求和点，−），"
                     "桥臂电压里多了 −kpwm·H·i_C，相当于在滤波电容上并联电阻 L1/(kpwm·H·C)，LCL（或 LC）谐振的阻尼比 "
                     "ζ = kpwm·H/(2·L1·ω_r)，常取 0.5～0.7。并网电流（网侧电感电流）反馈不加阻尼时 LCL 谐振处相位穿过 −180°，"
                     "环不稳定；独立带载的 LC 滤波在空载、轻载时谐振几乎无阻尼。kpwm 是环输出到桥臂电压的增益：环输出已经是电压指令"
                     "（再除以母线电压、或进 SVPWM）时为 1，直接输出占空比时为母线电压（全桥双极性为 2 倍）。数字控制有一拍采样"
                     "加 PWM 更新延时时，谐振频率高于采样频率的六分之一处等效电阻变负，阻尼反而变差；仿真里是连续的，不含这个延时。"
                     f"{found}")
    if phases:
        shown = "、".join(f"{n} {phases[n]:g}°" for n in phases)
        notes.append(f"载波相位：{shown}（PWM 方块下标出）。仿真里这几路开关的载波按 相位/360 × 周期 延后起步，"
                     "几路交错时共用的输入、输出电容上的纹波部分抵消，纹波频率是开关频率的 n 倍。生成的 C 只算占空比，"
                     "各路载波相位在单片机 PWM 外设里设（如移相寄存器）"
                     + ("；平均模型没有载波，看不出纹波抵消，要看纹波用 model: switching" if model == "average" else ""))
    if logic_report:
        notes.append("逻辑：每个逻辑量画成论文里的符号（带 +/− 的比较器三角、滞环回线、Delay 方框下标各沿的延时、"
                     "S/R/Q 锁存、AND/OR/NOT 门形、1/0 两个输入的选择梯形），写 text 则改画成写着该文字的方框；输出 0 或 1，仿真执行的就是图上的方块；记录波形用控制量测量通道 "
                     "{\"kind\": \"control\", \"signal\": \"名字.y\"}（锁存是 名字.q）")
    po_duty = [it.get("name") for it in signals or [] if isinstance(it, dict) and it.get("kind") == "mppt"
               and it.get("adjusts") == "duty" and it.get("method", "po") == "po"]
    if po_duty:
        notes.append(f"MPPT {'、'.join(po_duty)} 用扰动观察（P&O）直接调占空比：负载电压在两次调整之间一直在变时"
                     "（给超级电容、大电容充电），同一占空比下光伏电压跟着变，P&O 把它当成自己扰动的结果而被带离最大功率点；"
                     "这种负载改用 method: \"inc\" 或光伏电压给定接法（adjusts: \"voltage\" 接电压环）。电池、稳压母线不受影响")
    if signals_report:
        notes.append("信号：每个信号量画成单独的方块（|u|、√u、u²、sin、cos、sgn、atan2、死区、限速、S/H、正弦源、三角波源、"
                     "纯延时 e^{-sTd}、滑动平均 MAF、滑动有效值 RMS、窗口峰值 Peak），"
                     "仿真执行的就是图上的方块；记录波形用控制量测量通道 {\"kind\": \"control\", \"signal\": \"名字.y\"}"
                     "（atan2 是 名字.theta）")
    if leg_coss:
        notes.append(f"{'、'.join(leg_coss)} 是两个逻辑量分别驱动、串成的桥臂的上管，桥臂没有输出电容，给上管补 1 nF"
                     "（output_capacitance）：两只管都关断时（如图腾柱 PFC 工频桥臂过零附近的死区）桥臂中点只连着两只体二极管，"
                     "开关模型会在死区结束时停住；只补上管，两只都补时它们和母线电容成环，从 0 起跑的初始电压互相矛盾。"
                     "要用器件手册的 Coss 时直接写 output_capacitance")
    if offsets:
        own = [n for n in offsets if n in driven]
        notes.append(f"载波延时：{'、'.join(f'{n} {d * 1e6:.3g} µs' for n, d in offsets.items())}。这些环和第一个控制器"
                     "不共用信号、驱动的也不是同一个变换器（如单相转三相的 PFC 和逆变），载波起点错开，避开其他控制器的载波顶点："
                     "两路载波同频同时起步时，两个变换器每半个周期在同一时刻换流，ngspice 会停在那里（与 pfc_inverter3 的逆变"
                     "载波延时相同）。" + (f"要指定相位时给 {'、'.join(own)} 写 output.phase" if own else
                                     "svpwm、npc_pwm 不能另写相位"))
    if star_refs:
        notes.append(f"滤波电容星点悬空：{'、'.join(star_refs)} 对地加 1 MΩ 数值参考（reference_a/b，不是实际器件，"
                     "只流零序电流，线电压不变；与 pfc_inverter3 相同）。不加时逆变桥封锁期间整个输出网络没有直流通路，"
                     "开关模型从 0 起会卡住")
    if layout["how"] != "routed":
        notes.insert(0, layout["note"])
    if start and start["flags"]:
        notes.insert(0, "起动链缺一环（详见 start_chain）：" + "；".join(start["flags"]))
    return {"table": table, "control": control, "loops": loops_report, "notes": notes,
            **({"start_chain": {k: start[k] for k in ("facts", "flags")}} if start else {}),
            **({"layout": layout} if layout["how"] != "routed" else {}),
            **({"logic": logic_report} if logic_report else {}),
            **({"signals": signals_report} if signals_report else {}),
            **({"pll": plls} if plls else {}),
            **({"gfm": gfms} if gfms else {}),
            "map": {"order": order, "outputs": {k: v["switches"] + v.get("complement", []) for k, v in outputs.items()},
                    "inputs": {k: v for k, v in b.inputs.items()}}}


def _lay_out(control: dict, b: _Builder, apart: list[list[str]]) -> tuple[dict, dict]:
    """The controller's drawing, which never refuses the controller: the routed layout as before;
    when it does not check (too wide, no room for a line), the lines between items (loops, logic,
    signals) drawn as net labels, the named ones first, each piece laid out alone and stacked;
    when even that fails, a draft whose lines still name both ports.  The table is the same
    controller in all three, so the simulation never depends on the drawing.
    Returns (control, {"how": "routed" | "net_labels" | "draft", ...})."""
    from .control.arrange import draft_layout, join_small_pieces, rearrange_apart, rearrange_cut
    profile = control["profile"]
    try:
        laid, _ = rearrange_apart(control, apart + b.parts, profile, same_scale=len(apart))
        return laid, {"how": "routed"}
    except ValueError as exc:
        reason = str(exc)
    prot = {bid for part in b.parts for bid in part}
    between = [i for i, lk in enumerate(control["links"])
               if isinstance(lk.get("from"), str) and isinstance(lk.get("to"), str)
               and (a := lk["from"].split(".")[0]) not in prot and (c := lk["to"].split(".")[0]) not in prot
               and b.owner.get(a) and b.owner.get(c) and b.owner[a] != b.owner[c]]
    # a signal is cut at all its lines at once (one enable into three PWM blocks: three EN tags, not
    # one): first the named signals, then also those read by several items, then every line between items
    links = control["links"]
    sources = {links[i]["from"] for i in between}
    readers = {src: {b.owner[links[i]["to"].split(".")[0]] for i in between if links[i]["from"] == src} for src in sources}
    named_src = {links[i]["from"] for i in between if links[i].get("label")}
    shared_src = named_src | {src for src, who in readers.items() if len(who) >= 2}
    tiers = [[i for i in between if links[i]["from"] in group] for group in (named_src, shared_src)] + [between]
    # each tier first with a box that would stand alone on its panel (a gain renaming a signal)
    # kept on the line from the piece it reads (join_small_pieces), then as cut; a join that keeps
    # every line is the routed drawing that did not fit
    trials = [trial for cuts in tiers if cuts
              for trial in (join_small_pieces(control, set(cuts), b.parts), set(cuts))]
    tried = []
    for cuts in trials:
        if not cuts or cuts in tried:
            continue
        tried.append(cuts)
        try:
            laid, made = rearrange_cut(control, cuts, b.parts, profile)
        except ValueError as exc:
            reason = f"{reason}；拆成网络标签后：{exc}"
            continue
        names = "、".join(dict.fromkeys(m["label"] for m in made))
        return laid, {"how": "net_labels", "net_labels": made, "reason": reason, "note": (
            f"框图按环连成一张图排不下（{_short(reason)}），已把环与环之间的 {len(made)} 根连线画成网络标签"
            f"（{names}：信号离开处写名字，进入处用同名标签接上，论文里常见的画法），各段分开排、上下叠放；"
            "控制器和仿真不变，网络标签读的就是那个端口的信号")}
    draft = draft_layout(control, b.parts, profile)
    return draft, {"how": "draft", "reason": reason, "note": (
        f"框图自动排版没有成功（{_short(reason)}），图先按信号顺序摆成草图：线可能穿过方块、文字可能超框，"
        "过不了出图检查，只用来核对控制器；要出图就减少一张图里的环（如另一级的控制单独出图），或交用户处理。"
        "控制器照常生成并可以仿真：每根线都写明了两端端口，仿真按端口读连接，与线怎么走无关")}


def _short(reason: str, n: int = 120) -> str:
    """The first reason the routed drawing failed, without the codes and the redraw advice
    meant for a hand-made table (they do not apply: the drawing here is automatic)."""
    reason = reason.split("；拆成网络标签后：", 1)[0]
    for noise in ("控制框图自动排布失败：", "自动排布没有通过检查；当前图保持原样：", "control-layout: "):
        reason = reason.replace(noise, "")
    reason = reason.split(" — ", 1)[0].strip()
    return reason if len(reason) <= n else reason[:n] + "…"


def _reference_ramps(items: dict, signals: dict) -> dict[str, list[str]]:
    """Loop -> the rate limiters (signals items) its reference comes through, for every loop whose
    reference is read from a signal: the walk goes up the logic and signals items and stops at the first
    rate limiter of each way, and at another loop (whose own reference is its own business)."""
    out = {}
    for n, item in items.items():
        start = _first(item.get("ref")) if "select" not in item else None
        if start not in signals:
            continue
        found, seen, todo = [], set(), [start]
        while todo:
            name = todo.pop()
            if name in seen or name not in signals:
                continue
            seen.add(name)
            if signals[name]["kind"] == "ratelimit":
                found.append(name)
            else:
                todo += _logic_sources(signals[name])
        out[n] = sorted(found)
    return out


def _restart_inputs(raw: dict, what: str, ref_ids: list[str], items: dict, signals: dict) -> list[str]:
    """closed_loop.protection.restart_inputs: what climbs again after a trip.  By default every fixed
    reference and every rate limiter a reference comes through; the caller may name loops with a fixed
    reference, or rate limiters.  A soft restart that would ramp nothing is refused: the converter would
    start again at full reference with nothing in the figure or the result saying so."""
    ramps = _reference_ramps(items, signals)
    limiters = [n for n, it in signals.items() if it["kind"] == "ratelimit"]
    named = raw.get("restart_inputs")
    if named is None:
        found = [r for r in ref_ids if r.endswith("ref")] + sorted({x for group in ramps.values() for x in group})
        if not found:
            loops = "、".join(ramps) or "各环"
            raise LoopError(
                f"{what}.restart_ramp 接不上：{loops} 的给定来自信号，路上没有限速（ratelimit），保护解除后给定会一步到位，"
                "没有软启动。写法二选一：在 signals 里加 {\"name\": \"vr\", \"kind\": \"ratelimit\", \"input\": 原来的给定, "
                "\"rise\": 每秒变化量}，环的 ref 写 {\"from\": \"vr\"}；或把环的 ref 写成定值 {\"value\": …, \"ramp\": …}。"
                "不要重新软启动就去掉 restart_ramp")
        return found
    bad = [x for x in named if f"{x}ref" not in ref_ids and x not in limiters]
    if bad:
        raise LoopError(f"{what}.restart_inputs 写给定为定值的环名，或 signals 里的限速（ratelimit）名：{bad} 不是")
    return [f"{x}ref" if f"{x}ref" in ref_ids else x for x in named]


def _protections(b: _Builder, protection, driven: dict, drive_of: dict, ref_ids: list[str], items: dict,
                 signals: dict):
    """closed_loop.protection from the generic tool's protection (one object or a list), and
    each protection's chain drawn from that same section (protection_chain.chain).

    Returns the section: an object for one protection (signals protection.state ...), a list
    of named objects for several."""
    from .closed_loop import ClosedLoopError, PROTECTION_NAME, _protection_item
    from .protection_chain import MAX_SENSE, chain, prefix
    single = isinstance(protection, dict)
    entries = [protection] if single else protection
    if not isinstance(entries, list) or not entries or not all(isinstance(e, dict) for e in entries):
        raise LoopError("protection 写成一个对象（一条保护），或对象列表（几条保护，每条写 name）")
    names: set[str] = set()
    sections = []
    for index, raw in enumerate(entries, 1):
        what = "protection" if single else f"protection[{index - 1}]"
        if set(raw) - PROTECTION_KEYS:
            raise LoopError(f"{what} 的字段：{sorted(PROTECTION_KEYS)}")
        name = raw.get("name", None if single else f"p{index}")
        if not single:
            if not isinstance(name, str) or not PROTECTION_NAME.match(name) or name in names:
                raise LoopError(f"{what}.name：字母开头、至多 8 个字母数字、不重复，如 oc、pk")
            names.add(name)
        trip = raw.get("trip")
        if not isinstance(trip, (int, float)) or isinstance(trip, bool) or not trip > 0:
            raise LoopError(f"{what}.trip 是动作值（A 或 V），要为正数")
        sense = raw.get("sense")
        sense = [sense] if isinstance(sense, (str, dict)) else sense
        if not sense:
            raise LoopError(f"{what}.sense 写被保护的测量量（测量通道名，或 {{current: 器件}} / {{voltage: ...}}）")
        if len(sense) > MAX_SENSE:
            raise LoopError(f"{what}.sense 至多三个量（相加，或写 combine: any 取最大的一路）")
        probes = [b.probe_of({"probe": s} if isinstance(s, str) else s, f"{what}.sense[{j}]")
                  for j, s in enumerate(sense, 1)]
        mode = raw.get("mode", "latch")
        targets = raw.get("outputs") or list(driven)
        unknown = [t for t in targets if t not in driven]
        if unknown:
            raise LoopError(f"{what}.outputs 写要封锁的环名（带 output 的环）：{unknown} 不是")
        section = {**({"name": name} if not single else {}), **({"mode": mode} if mode != "latch" else {}),
                   "sense": probes, **({"combine": raw["combine"]} if raw.get("combine", "sum") != "sum" else {}),
                   "trip": trip, "filter": float(raw.get("filter", 0 if mode == "cycle_by_cycle" else 1e-3)),
                   "outputs": [drive_of[t] for t in targets]}
        if raw.get("reset") is not None:
            reset = raw["reset"]
            section["reset"] = reset if isinstance(reset, dict) else {
                "press": list(reset) if isinstance(reset, (list, tuple)) else [reset]}
        if raw.get("blanking") is not None:
            section["blanking"] = raw["blanking"]
        if raw.get("restart_ramp"):
            section["restart_ramp"] = float(raw["restart_ramp"])
            section["restart_inputs"] = _restart_inputs(raw, what, ref_ids, items, signals)
        # the same check the simulation makes, so the drawing below is of a protection that runs
        outputs = {drive_of[t]: {"modulation": driven[t].get("modulation", "pwm"), "model": b.model,
                                 "complement": list(driven[t].get("complement", [])),
                                 "switches": list(driven[t]["switches"])} for t in driven}
        shadow = type("Shadow", (), {"outputs": outputs, "inputs": {r: {"value": 0} for r in ref_ids},
                                 "ramps": [x for x, it in signals.items() if it["kind"] == "ratelimit"]})()
        try:
            item = _protection_item({k: v for k, v in section.items() if k != "name"}, what, shadow,
                                    probes, b.sim.get("components", {}))
        except ClosedLoopError as exc:
            raise LoopError(str(exc)) from None
        texts = [(s.get("text") if isinstance(s, dict) else None) or _symbol(p) for p, s in zip(probes, sense)]
        section["sense_labels"] = dict(zip(probes, texts))
        units = {p["kind"] for p in b.sim["probes"] if p["name"] in probes}
        kind = raw.get("kind", "过压" if units == {"voltage"} else "过流")
        unit = "V" if units == {"voltage"} else "A" if units == {"current"} or kind == "过流" else "V"
        level = raw.get("text") or f"${trip:.15g}$ {unit}"
        blocked = b.switch_text([s for t in targets for s in [*driven[t]["switches"], *driven[t].get("complement", [])]])
        blocks, links = chain(item, prefix({"name": name}, single), sense_texts=texts, trip_text=level,
                              blocked=blocked, kind=kind)
        for bid, kind_, text, extra in blocks:
            b.block(bid, kind_, text, **extra)
            # drawing of a protection that closed_loop.protection runs; not controller code
            b.external.append(bid)
        b.links.extend(links)
        b.parts.append([bid for bid, *_ in blocks])
        sections.append(section)
    return sections[0] if single else sections


def _start_chain(table: dict) -> dict | None:
    """Let every reference ramp count from the enable where it can, then say what the start chain is
    (start_chain.describe).  None for a controller with no enable, latch or contact to tell about.

    A ramp that counts from t = 0 is over before a precharged converter is released, and the converter
    then starts at full reference.  A fixed reference with ``ramp`` whose every path ends at outputs with
    an EN therefore gets ``ramp_from: "enable"``, and the facts say so; a caller's own ``ramp_from`` stays as written."""
    from . import start_chain
    from .closed_loop import followed_ramps
    section = table["closed_loop"]
    inputs = section["inputs"]
    asked = [bid for bid, cfg in inputs.items() if cfg.get("ramp_from") == "enable"]
    chosen = []
    if section["control"]["code"].get("enables") or any(
            f.get("fn") == "enable" for f in (section["control"].get("functions") or {}).values()):
        bare = {bid: {k: v for k, v in cfg.items() if k != "ramp_from"} for bid, cfg in inputs.items()}
        loop = start_chain.load({**table, "closed_loop": {**section, "inputs": bare}})
        if loop is not None:
            able = followed_ramps(loop)
            if stuck := [bid for bid in asked if bid not in able]:
                raise LoopError(f"{stuck[0]}：ramp_from enable 用不了，这个给定还通到没有 output.enable 的环（或使能逻辑自己），"
                                "斜坡没有唯一的放行时刻；给那些环也写 output.enable，或去掉 ramp_from")
            for bid in able:
                if inputs[bid].get("ramp") and "ramp_from" not in inputs[bid]:
                    inputs[bid]["ramp_from"] = "enable"
                    chosen.append(bid)
    elif asked:
        raise LoopError(f"{asked[0]}：ramp_from enable 从放行那一刻起爬升，但没有一个环写了 output.enable")
    loop = start_chain.load(table)
    if loop is None or not (loop.enables or loop.latches() or start_chain.drives_contacts(table)):
        return None
    got = start_chain.describe(loop, table)
    if chosen:
        got["facts"].append(f"给定 {'、'.join(chosen)} 没有写 ramp_from，去路都带使能，自动取 \"enable\"（从放行起爬升）；"
                            "要从 t = 0 起爬升，在 ref 里写 \"ramp_from\": \"start\"")
    return got


def _enabled_block(n: str, out: dict, drive: str) -> list[str]:
    """The block a loop's EN line runs into: its PWM, VCO or phase-shift block, or the flip-flop."""
    from .protection_chain import hyst_prefix, peak_prefix
    modulation = out.get("modulation", "pwm")
    return [f"{peak_prefix(drive)}ff" if modulation == "peak_current" else
            f"{hyst_prefix(drive)}hys" if modulation == "hysteresis" else f"{n}m"]


def _logic_signal(b: "_Builder", port: str) -> str:
    """The controller signal at a logic item's port: "en.e" -> "en.y"."""
    from .control.ai_structure import endpoint
    bid, side, offset = endpoint(port)
    for name, at in b.functions[bid]["out"].items():
        if endpoint(f"{bid}.{at}")[1:] == (side, offset):
            return f"{bid}.{name}"
    raise LoopError(f"{port} 不是逻辑量的输出")


def _controller_parts(blocks: list, links: list, loop_sums: set, skip: set) -> list[list[str]]:
    """Block ids of each controller after the first one that shares no line with the others (a
    PFC and a three-phase inverter on one bus), in drawing order.  A group without a loop (a
    comparator switching a line-frequency leg) stays with the first controller."""
    ids = [bl["id"] for bl in blocks if bl["id"] not in skip]
    parent = {i: i for i in ids}

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for link in links:
        ends = [v.split(".", 1)[0] for v in (link.get("from"), link.get("to")) if isinstance(v, str)]
        ends = [e for e in ends if e in parent]
        if len(ends) == 2:
            parent[find(ends[0])] = find(ends[1])
    groups: dict[str, list[str]] = {}
    for i in ids:
        groups.setdefault(find(i), []).append(i)
    controllers = [g for g in groups.values() if any(i in loop_sums for i in g)]
    return controllers[1:]


def _en_trunk_left(control: dict, pwms: set[str]) -> dict:
    """One enable into the PWM blocks of several rows: the router runs its trunk down the right of
    the PWM column (the output arrows are drawn after routing, so it does not see them) and it
    cuts across every output arrow and its switch names.  Move that trunk to the middle of the gap
    left of the PWM column, where it crosses the line into each PWM instead, as a paper draws it.
    Kept only when the figure still checks; otherwise the routed drawing stays."""
    from copy import deepcopy
    from .control.arrange import layout_issues
    from .control.check import check
    from .profiles import get_profile
    blocks = {blk["id"]: blk for blk in control["blocks"] if "id" in blk}
    links = control["links"]
    into = [lk for lk in links if isinstance(lk.get("to"), str) and lk["to"].split(".")[0] in pwms
            and lk["to"].endswith(".n")]
    columns: dict[float, list[str]] = {}
    for lk in into:
        bid = lk["to"].split(".")[0]
        columns.setdefault(round(blocks[bid]["at"][0], 4), []).append(bid)
    trial = deepcopy(control)
    changed = False
    for x_pwm, ids in columns.items():
        if len(ids) < 2:
            continue
        right = max(blocks[i]["at"][0] + blocks[i]["size"][0] / 2 for i in ids)
        left_edge = min(blocks[i]["at"][0] - blocks[i]["size"][0] / 2 for i in ids)
        feeders = [blocks[lk["from"].split(".")[0]] for lk in links
                   if isinstance(lk.get("from"), str) and isinstance(lk.get("to"), str)
                   and lk["to"].split(".")[0] in ids and lk["to"].split(".")[1] == "w"
                   and lk["from"].split(".")[0] in blocks]
        if not feeders:
            continue
        before = max(f["at"][0] + (f.get("size") or [0, 0])[0] / 2 for f in feeders)
        x_left = round((before + left_edge) / 2, 4)
        # the trunk: corners of the EN lines right of the PWM column
        trunk = {round(pt[0], 4) for lk in into if lk["to"].split(".")[0] in ids
                 for pt in (lk.get("via") or []) if pt[0] > right + 1e-6}
        if len(trunk) != 1:
            continue
        x_trunk = trunk.pop()
        for lk in trial["links"]:
            if not (isinstance(lk.get("to"), str) and lk["to"].split(".")[0] in ids and lk["to"].endswith(".n")):
                continue
            if lk.get("via"):
                lk["via"] = [[x_left, y] if abs(x - x_trunk) < 1e-4 else [x, y] for x, y in lk["via"]]
            if isinstance(lk.get("from"), list) and abs(lk["from"][0] - x_trunk) < 1e-4:
                lk["from"] = [x_left, lk["from"][1]]
            changed = True
    if not changed:
        return control
    prof = get_profile(control.get("profile", "ieee-double"))
    return trial if not layout_issues(check(trial, prof), prof) else control
