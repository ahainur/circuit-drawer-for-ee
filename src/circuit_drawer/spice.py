"""Validated coordinate table -> ngspice transient deck -> optional CSV.

The drawing remains the connection source. No topology is recreated from its
name, no label is interpreted as a value, and no user-supplied SPICE is run.
The backend uses R/L/C, DC/step/pulse/sine V/I, generic diodes, PWM MOSFET/IGBT
approximations with separate antiparallel diodes and an optional linear output
capacitance, gate-fired thyristors that latch while they conduct forward, and
ideal transformers with optional primary-referred magnetising and leakage
inductance, and sinusoidal three-wire PMSMs with dq and mechanical dynamics.
It is not a semiconductor loss model.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
from decimal import Decimal, InvalidOperation
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from . import run_budget
from .layout import EXTRA_WINDINGS, Layout, windings
from .pipeline import LayoutRejected
from .profiles import get_profile
from .runtime import find_tool, ngspice_environment
from .validate import check
from .completeness import simulation_completeness
from . import pmsm
from . import pv_model


class SpiceError(ValueError):
    pass


class SpiceCancelled(SpiceError):
    pass


CAUSE = re.compile(r"(?i)timestep too small|singular|\berror\b|\bfatal\b|can't evaluate|out of range|aborted|没有输出")


def brief(exc, limit: int = 300) -> str:
    """One line for a table row: the heading of the message and the solver's own sentence, not the heading alone."""
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
    if not lines:
        return ""
    head = lines[0]
    if head.endswith(("：", ":")) and len(lines) > 1:
        head += next((line for line in lines[1:] if CAUSE.search(line)), lines[-1])
    return head[:limit]


class SpiceTimeout(SpiceError):
    pass


class RunBudgetError(SpiceError):
    """Refused before ngspice started: the run would pass a disk or time budget (run_budget.py)."""

    def __init__(self, message: str, estimate: dict | None = None):
        super().__init__(message)
        self.estimate = estimate or {}


class ContinuationRefused(SpiceError):
    """The circuit cannot be continued from a saved state (an element keeps state outside the netlist)."""


class StartupRetryFailed(SpiceError):
    """The startup commutation failed even after the recorded numerical retry."""


class SpiceStalled(SpiceError):
    """ngspice kept running without moving on (no error, no progress): stopped by the watchdog (_Output).

    ``at``: the last simulated time ngspice printed, on the deck's own axis (0 at the deck's start)."""

    def __init__(self, message: str, at: float):
        super().__init__(message)
        self.at = at


# A batch cancellation reaches the active engine within a quarter second.
PROCESS_CANCEL_POLL = .25
# The no-progress watchdog (12-11).  The ngspice executable prints "Reference value : t" (the simulated
# time) about every quarter second of its own CPU time while a transient moves on.  The nightly Windows
# out-of-box run of the built-in 单相转三相 controller hung in one retry of a part: CPU full, memory flat,
# no error, no new time, until the whole job's limit; the 12-11 generic-block controller crawled at about
# 1 ns a second.  Every STALL_S seconds the pace since the last look is measured: a transient that did not
# move, or that at this pace would need more than STALL_HORIZON_S (the longest wait a run may be given,
# long_run.CEILINGS) for the rest of its run, is stopped as SpiceStalled.  A long run in parts (long_run)
# counts that as one stop and tries the part with the next smaller maximum step, as after "timestep too
# small".  Between analyses (after "No. of Data Rows") nothing is timed, nor before the first time printed:
# an ngspice built or set up not to print it (the Windows GUI build, `set norefvalue`) is never stopped.
STALL_S = 120.0
# The same look for a run under a tighter truncation-error factor, which has two more runs to go on to (_run_trtol).
# Whether such a run stops at a hard edge or crawls there hangs on the last digits: a SEPIC whose bypass closes on
# volts left stopped in 23 of 24 variants of its deck and crawled in one, which cost the whole of STALL_S.  The slowest
# circuits measured move 400 times faster than the pace STALL_HORIZON_S asks for.
TIGHT_STALL_S = 20.0
# After a killed ngspice has exited, how long its output thread may take to read the rest of the pipe.
READER_JOIN_S = 10.0
STALL_HORIZON_S = 24 * 3600.0
_REFERENCE = re.compile(rb"Reference value\s*:\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*[\r\n]")
_ANALYSIS_DONE = re.compile(rb"No\. of Data Rows")
# A 50 Hz cycle with a switching PFC and LLC stage can take several minutes.
SINE_RUN_TIMEOUT = 300
# ngspice's own truncation-error factor.  A smaller one makes the solver follow switching
# edges: at reltol 1m (closed-loop switching legs) the default lets a PWM edge fall anywhere
# inside a 1 us step, which reads the 20 kHz ripple and the THD several times too high.
NGSPICE_TRTOL = 7.0
# Amperes: the absolute part of the solver's tolerance on a current, when the table sets no current_tolerance.
# ngspice takes a step when every capacitance's truncation error stays under trtol x (abstol + reltol x its current).
# Where a circuit idles (a converter that waits for its enable delay) those currents are about nothing and trtol x
# abstol is all that is left: with trtol 0.03 that floor sank from 7 nA to 0.03 nA, and the 340-400 V LLC of the
# 12-28 rehearsal took 210 s for 0.4 ms of waiting (over 50 s for its first 6 us; 0.1 s for 20 us at ngspice's own
# factor).  A tighter factor therefore takes abstol up by as much as it goes down (idle_abstol), which leaves
# the floor where ngspice's own factor has it and the switching edges to trtol x reltol x their current, up to
# ABSTOL_MOST: the usual setting for circuits that carry amperes.  The filters of what a controller measures needed
# more than that: closed_loop.measured_filter.
DEFAULT_ABSTOL = "1e-9"
ABSTOL_MOST = 1e-6
# What goes with trtol 0.03, the factor the tool sets by itself, and so in use on every reading it makes.  A table that
# sets a looser factor (1) gets a smaller one, 7 nA, and can be slower for it: 1 ms of a 130 kHz flyback took 8.2 s
# at 1 with 7 nA, 1.3 s at 1 with this and 2.8 s at 0.03 (2026-12-30).  The table is told, its setting is not changed.
USUAL_TIGHT_ABSTOL = 2.33e-7
ABSTOL_NOTE = "电流容差按 trtol 自动取值："
# the log of a run that stopped under a tighter factor and was rerun (_run_trtol)
TRTOL_LOG_EXT = "trtol.log"
# A segment that stops under the tighter factor is first run again under that same factor with this branch
# (farad, ohm) across one device of every commutating node that nothing holds (buffered).  In a dead time
# such a node has two body diodes and an inductor's current and nothing else: a step that lands there sends it
# to kilovolts and Newton does not come back.  ngspice built with --enable-predictor (the official Windows
# program; not Ubuntu's package) starts every smaller step from that diverged iterate, so it shrinks the step
# to nothing: 7 of 8 runs of one part of the three-module Buck stopped, none of 4 with Ubuntu's package.
# Falling back to ngspice's own factor at once moved the input current of that part by 2% (2.6 W of numerical
# loss in 140 W).
# The value (12-28, Windows ngspice 47): a single-phase grid inverter's four stops, each with the inductors'
# initial currents moved eight ways, still stopped in 10 of 15 runs with 22 pF + 1 kohm and in 2 of 32 with 100 pF
# + 1 kohm, in none of 32 with 47 pF + 2.2 kohm, 220 pF + 470 ohm or 1 nF + 100 ohm.  Of these the smallest
# capacitance loses the least (C V^2 f: 6 mW a leg at 36 V and 100 kHz, 130 mW with 1 nF) and its current peak at a
# switching edge is V / 2.2 kohm.  With it the Buck's part reads the input current within 0.06% of the run that did
# not stop.
BUFFER_BRANCH = (47e-12, 2.2e3)
BUFFER_TRIES = 2
# A run with a tighter factor takes this many times longer at most (measured 1.5-4x); the
# default wait of an ngspice run is stretched by it so a run that finished before still does.
TIGHT_TRTOL_SLOWDOWN = 4
# ngspice 42 (Ubuntu 24.04's package, used by cloud runs and the Linux CI) accepts an unconverged
# solution on a fast switch-on edge once trtol is tightened: for one step the switch conducts while
# its node still sits at the output voltage, kiloamperes flow through the switch and the diode
# together, and a 18 V -> 36 V Boost loses about 30 W of 90 W (reads 32.8 V).  44.2, 45.2 and 47
# solve the same deck right (43 was not checked).  An older ngspice runs with its own factor.
TIGHT_TRTOL_MIN_NGSPICE = 44
OLD_NGSPICE_TRTOL_NOTE = "截断误差系数没有收紧："
# The loosest relative tolerance a model with switching edges runs at (transient.gear_reltol or reltol; the
# table's value when tighter).  Looser, ngspice accepts unconverged states at the edges and the readings show
# events the circuit does not have: the 12-08 supercap run's 11 V, 5 A switching window read six bus dips down
# to 9.361 V and 7.724 V at 5m, none at 0.5m (lowest 11.864 V, same circuit, state and 125 ns step); the 12-05
# circuit read 1.35 MA through Q5's body diode at 3m and still left it unconverged at 2m, not at 1m.  1m is what
# the generated switching legs (control_loops) and the averaged Gear runs already use.  Applies to every part of
# the run: the settling parts set the state the reading starts from.
READ_RELTOL = 1e-3
# Written out when the table sets neither: a hundred times tighter than ngspice's own (1e-3), which reads the
# ripple of a resonant converter's input current up to 42 % too high.  A circuit that cannot be run at it goes on
# at a looser one (long_run.LOOSER_TRIES) and the result says so.
DEFAULT_RELTOL = 1e-5
DEFAULT_OPTION = ".options reltol=1e-5 "      # how the deck of such a table starts its options line
RELTOL_NOTE = "相对容差 "
LOOSENED_NOTE = "默认相对容差已放宽："
# In a model with an averaged leg, a switch on a time table or a pulse source is an event (a contactor, an
# input cut, a short-circuit test) unless two of its changes come closer than this many periods of the
# slowest averaged leg: then it switches on the legs' own time scale and the model is capped.  The 12-05
# supercap's averaged case cuts its input once (Sin off at 35.5 s) and stops there at 1m.  20 periods (100 kHz:
# 0.2 ms; a 10 kHz inverter: 2 ms) keeps a 3-5 ms cut and restore an event at 10-20 kHz (cross-review 12-10).
EVENT_PERIODS = 20
_AUTO_RUN_TIMEOUT = object()


# A drawing (from a template, the AI or by hand) has no simulation section
# until its values are filled in; say where, not which keys are missing.
NO_SIMULATION = ("还没有仿真参数。打开“仿真 → SPICE 仿真…”，填写元件值、参考地、仿真时间和测量通道，"
                 "填好后即可仿真和导出。")


# Keep the numerical transformer reference in the gigaohm range: it defines
# common mode with negligible loading, not a user-specified physical load.
MIN_TRANSFORMER_REFERENCE_OHM = 1e9
# Resolve a sinusoid well beyond Nyquist for usable phase/RMS comparisons.
MIN_SINE_SAMPLES_PER_PERIOD = 100
VOLTAGE_SOURCES = ("V", "vac")
PWM_SWITCHES = ("nmos", "pmos", "igbt")
# parts with a gate pulse train: the PWM switches and the thyristor
GATED = (*PWM_SWITCHES, "scr")
CURRENT_PROBE_KINDS = ("D", "L", "C", "R", "I", *VOLTAGE_SOURCES, "igbt", "scr", "transformer")
MAX_PROBES = 32  # Existing trace limit, shared with editor availability.
# Numerical regularisation, not device switching/recovery time: a 100 ns
# state RC and a 10 uV knee (10 times the deck's VNTOL).
SCR_STATE_WIDTH = 0.1
SCR_VOLTAGE_WIDTH = 1e-5
SCR_STATE_CAPACITANCE = 1e-7
# Gate=1 sets the latch, hold=0.5 retains either state, drive=0 resets it.
# These feedback/threshold levels leave 0.4 V margins in the 1 V state loop.
SCR_LATCH_FEEDBACK, SCR_LATCH_THRESHOLD, SCR_LATCH_HOLD = 0.8, 0.9, 0.5
# Charge the tq timer only once the continuous latch has substantially turned
# on; charging at the midpoint would cancel a refire before it can latch.
SCR_RECOVERY_ON, SCR_RECOVERY_WIDTH = 0.9, 0.01
SCR_REFIRE_IDLE = 0.1
SCR_REFIRE_DONE, SCR_REFIRE_DONE_WIDTH = 0.99, 0.001
# Below this state the channel fraction is <1.01e-8; ignore turn-on/off edges.
SCR_BLOCKED_STATE = 1e-4



# name, user-facing label, example value (SI or SPICE suffix).
FIELDS = {
    "V": [("dc", "直流值 / DC 工作点 (V，b−a)", "24")],
    "vac": [("dc", "DC 工作点 (V，b−a；瞬态由正弦参数指定)", "0")],
    "I": [("dc", "直流值 / DC 工作点 (A，a→b)", "1")],
    "R": [("value", "电阻 (Ω)", "10")],
    "L": [("value", "电感 (H)", "500u"), ("initial", "初始电流 a→b (A)", "0")],
    "C": [("value", "电容 (F)", "220u"), ("initial", "初始电压 a−b (V)", "0")],
    "transformer": [("ratio", "Ns/Np（副边全绕组匝比；抽头每半边为其一半）", "1"),
                    ("reference_resistance", "副边参考点到 p2 的数值参考电阻 (Ω；副边再无别处与原边相连时改用 0 V 连线，此值不用)", "1T")],
    "D": [("is", "饱和电流 Is (A)", "1n"), ("n", "发射系数 N", "1"),
          ("rs", "串联电阻 (Ω)", "0.01")],
    "nmos": [("ron", "导通电阻 (Ω)", "0.01"), ("roff", "关断电阻 (Ω)", "1G"),
             ("frequency", "PWM 频率 (Hz)", "50k"), ("duty", "占空比 (0–1)", "0.5"),
             ("delay", "启动延迟 (s)", "0"), ("rise", "上升时间 (s)", "10n"),
             ("fall", "下降时间 (s)", "10n")],
}
FIELDS["pmos"] = FIELDS["nmos"]
PWM_FIELDS = tuple(k for k, _, _ in FIELDS["nmos"][2:]) + ("phase_shift", "phase_ramp")
FIELDS["pmsm"] = pmsm.FIELDS
MODELS = {"D": "generic_diode", "nmos": "ideal_switch", "pmos": "ideal_switch",
          "igbt": "simplified_igbt", "scr": "simplified_thyristor", "transformer": "ideal_transformer"}
FIELDS["igbt"] = [*FIELDS["nmos"], ("vce0", "正向压降截距 Vce0 (V，≥0；非固定 Vce(sat))", "1.5")]
# A thyristor's gate is a pulse train with the PWM fields: delay is the first
# firing instant (firing angle alpha at frequency f: alpha / 360 / f), duty the
# pulse width as a fraction of the period.
FIELDS["scr"] = [("ron", "导通电阻 (Ω)", "0.01"), ("roff", "关断电阻 (Ω)", "1G"),
                 ("vf", "正向压降 Vf (V，≥0)", "1"),
                 ("frequency", "触发脉冲频率 (Hz，通常等于电网频率)", "50"),
                 ("duty", "触发脉冲宽度 / 周期 (0–1)", "0.05"),
                 ("delay", "首次触发时刻 (s；触发角 α 为 α/360/f)", "3.333m"),
                 ("rise", "脉冲上升时间 (s)", "1u"), ("fall", "脉冲下降时间 (s)", "1u")]
# An optional field left out takes its listed default; every default except
# the body diode's reproduces the deck written before the field existed.
OPTIONAL_FIELDS = {
    "D": [("breakdown_voltage", "击穿电压 Vz@Izt (V，0 不建模；端电压另加 I×rs)", "0"),
          ("breakdown_current", "击穿测试电流 Izt (A，>0)", "10m"),
          ("zener_resistance", "击穿动态电阻 Zzt (Ω，>0；不含 rs)", "5")],
    "L": [("series_resistance", "电感串联电阻 (Ω，0 禁用)", "0")],
    # a real capacitor's ESR and ESL, from its datasheet at the ripple frequency and temperature
    "C": [("series_resistance", "电容等效串联电阻 ESR (Ω，0 不建模)", "0"),
          ("series_inductance", "电容等效串联电感 ESL (H，0 不建模)", "0"),
          # a Y capacitor bank's floating star point: a DC path for the solver, not a part
          ("reference_a", "a 端对地数值参考电阻：只给悬空的星接电容中点用 (Ω，0 不加)", "0"),
          ("reference_b", "b 端对地数值参考电阻：只给悬空的星接电容中点用 (Ω，0 不加)", "0")],
    # an electronic load in constant-current mode cannot hold its current near 0 V
    "I": [("vmin", "电子负载低压特性：a−b 电压低于 vmin 时电流按 设定×电压/vmin 减小、不反向 (V，0 为理想电流源)", "0"),
          # a PV source: the four datasheet points at standard test conditions; the source's own
          # value (DC, wave) is then the photocurrent, about Isc at the present irradiance
          ("pv_voc", "光伏源：标准测试条件下的开路电压 Voc (V，0 为普通电流源；填了 Voc、Isc、Vmp、Imp 就按单二极管 I-V 曲线仿真，"
                     "电流源的值和波形是光生电流，满光照时等于 Isc，光照减半填一半)", "0"),
          ("pv_isc", "光伏源：短路电流 Isc (A)", "0"),
          ("pv_vmp", "光伏源：最大功率点电压 Vmp (V)", "0"),
          ("pv_imp", "光伏源：最大功率点电流 Imp (A)", "0")],
    # a source's internal impedance, in series with its + terminal b (a
    # battery's internal resistance, a grid's short-circuit impedance)
    "V": [("series_resistance", "内阻：串在 + 端 b 的电阻 (Ω，0 不建模)", "0"),
          ("series_inductance", "内感：串在 + 端 b 的电感 (H，0 不建模)", "0")],
    "transformer": [("magnetizing_inductance", "励磁电感 Lm，折算到原边、并在原边 (H，0 不建模)", "0"),
                    ("leakage_inductance", "漏感，折算到原边、串在 p1 (H，0 不建模)", "0"),
                    # one turns ratio per extra winding of a multi-winding
                    # transformer; required (never defaulted) when it is drawn
                    *[(f"ratio_{w}", f"{w} 绕组匝比 N{w[1:]}/Np（{w}a 端为同名端；图中有 {w} 绕组时必填）", "1")
                      for w in EXTRA_WINDINGS]],
    "nmos": [("snubber_resistance", "跨开关串联 RC：电阻 (Ω，R/C 同时为 0 禁用)", "0"),
             ("snubber_capacitance", "跨开关串联 RC：电容 (F)", "0"),
             ("phase_shift", "附加移相 (°，正值滞后，−180 至 180)", "0"),
             ("phase_ramp", "从零移相线性爬升的时长 (s，0 为固定移相)", "0"),
             ("output_capacitance", "输出电容 Coss / Coes，线性、并在开关两端 (F，0 不建模)", "0"),
             ("output_capacitance_esr", "输出电容支路的串联电阻 (Ω，0 为理想电容)", "0"),
             ("diode_is", "体二极管 / 反并联二极管 Is (A)", "1n"),
             ("diode_n", "体二极管 / 反并联二极管发射系数 N", "1"),
             ("diode_rs", "体二极管 / 反并联二极管串联电阻 (Ω)", "0.01")],
}
# Optional fields that must be > 0 rather than >= 0.
POSITIVE_OPTIONAL = ("diode_is", "diode_n", "breakdown_current", "zener_resistance")
OPTIONAL_FIELDS["vac"] = OPTIONAL_FIELDS["V"]
# The antiparallel diode written before its parameters could be set: kept
# verbatim while they hold these defaults, so earlier decks stay byte-identical.
BODY_DIODE = "IS=1e-9 N=1 RS=0.01"
BODY_DIODE_VALUES = {"diode_is": 1e-9, "diode_n": 1.0, "diode_rs": 0.01}


JUNCTION_NODE = "cd_jn_"
# V: the least move of a diode junction the Newton test asks for on its own node (junction_senses).  Well
# under a thermal voltage (26 mV, what Newton moves a junction from above per iteration) and well over
# what the solution resolves between two 24 V nodes: an open-loop 24 V Buck (examples/spice/buck.json,
# reltol 1e-5) stopped at 1.2 ms with a 1 uV floor, at 1.5 ms with 10 uV, ran with 0.1 mV and 1 mV.
JUNCTION_FLOOR = 1e-3
# V: knee half-width of the smooth forward-bias ramp 0.5*(vj + sqrt(vj^2 + JUNCTION_KNEE^2)) emitted by
# junction_senses.  Small enough that a conducting 0.6 V junction still sees 99.3% full gain and a
# reverse-biased -17 V DCM switch node sees <1e-5 slope, yet wide enough that the C-infinity bend at
# 0 V never makes Newton chatter across the zero crossing (hard max(vj, 0) hung part 3 of the 0.25 s
# pfc_inverter3 switching run for >14 min; 0.1 V finished that same part in 66 s without retry).
JUNCTION_KNEE = 0.1


def junction_senses(lines: list[str], vntol: float = 1e-6) -> list[str]:
    """Each diode's forward junction voltage, scaled, on a node of its own, ``cd_jn_<diode>``.

    ngspice calls a Newton iteration converged once every node moved less than reltol times its own
    voltage plus vntol; its diode test reads the voltage it was just loaded with, so it never sees the
    move.  A diode whose two terminals sit at 60 V is then allowed 60 mV at reltol 1m, more than two
    thermal voltages.  Coming down onto a forward junction from above, Newton moves it by about one
    thermal voltage (26 mV) an iteration, so the first such step already passes with the junction
    0.2-0.5 V too high: 1e4-1e8 A in the diode at that time point, and the charge the time point moves
    stays in the capacitors.  12-10 pfc_inverter3 switching model (bus 60 V, reltol 1m): the upper body
    diodes took 55 W of 166 W input this way and the bus sat at 58 V against 65 V; in its first 8 ms the
    PFC upper body diode read 3e6 A and the unloaded bus fell from 65 V to 61.3 V.  A lower body diode,
    its junction near 0 V, never did.

    The B source ``Bjn_<diode> cd_jn_<diode> 0 V = <gain/2>*(vj + sqrt(vj^2 + JUNCTION_KNEE^2))`` with
    ``gain = vntol / JUNCTION_FLOOR`` makes the same test hold a forward junction (``vj > 0``) to
    ``reltol x vj + JUNCTION_FLOOR``: 1.6 mV for a 0.6 V junction at reltol 1m (the 8 ms above:
    1.4 A, the bus at 65.00 V; the last 0.1 s of a 0.3 s run: 111.7 W in, 110.8 W out, the bus at
    64.98 V).  Only forward bias is sensed smoothly: under reverse bias diode current is flat ``-IS``,
    so mega-ampere false convergence cannot occur there, and letting the slope vanish in reverse bias
    avoids choking Newton when a zero-capacitance switch node enters DCM and plunges negative in
    hundreds of femtoseconds under tight ``trtol``, while keeping the ramp C-infinity across 0 V so
    Newton never chatters on a piecewise kink.  Where the terminals' own tolerance is tighter (a 24 V
    circuit at reltol 1e-5: 0.24 mV) it changes nothing.  The B source carries no current into the
    circuit and changes no reading.

    A diode whose junction is between its terminals (RS=0: the closed-loop switching legs' body diodes,
    control_loops._gate; the PV cell) is held exactly.  With series resistance the junction is an
    internal node a netlist cannot name and only the terminal voltage is held; RS limits the false
    current to the move over RS.  Diodes inside a .subckt are left as they are.
    """
    gain = vntol / JUNCTION_FLOOR
    half = 0.5 * gain
    knee2 = JUNCTION_KNEE * JUNCTION_KNEE
    out, inside = [], False
    for raw in "\n".join(lines).splitlines()[1:]:     # the first line of a deck is its title
        tokens = raw.split()
        if not tokens or tokens[0][0] in "*+":
            continue
        head = tokens[0].lower()
        if head.startswith(".subckt"):
            inside = True
        elif head.startswith(".ends"):
            inside = False
        elif not inside and head[0] == "d" and len(tokens) >= 4 and tokens[1] != tokens[2]:
            a, c = tokens[1], tokens[2]
            if c == "0":
                diff, sq = f"v({a})", f"v({a})*v({a})"
            elif a == "0":
                diff, sq = f"-v({c})", f"v({c})*v({c})"
            else:
                diff, sq = f"v({a}) - v({c})", f"(v({a}) - v({c}))*(v({a}) - v({c}))"
            out.append(f"Bjn_{tokens[0]} {JUNCTION_NODE}{head} 0 V = {half:.15g}*({diff} + sqrt({sq} + {knee2:.15g}))")
    return [f"* each diode's junction voltage (forward only) x {gain:.15g} on a node of its own: holds Newton to it "
            "(junction_senses)", *out] if out else []


def without_junction_senses(text: str) -> str:
    """A deck's text less the lines junction_senses adds: the deck as it was written before 12-10, for
    comparing with decks of that time."""
    return "".join(line for line in text.splitlines(keepends=True)
                   if not line.startswith(("Bjn_", "Ejn_", "* each diode's junction voltage")))


OPTIONAL_FIELDS["igbt"] = OPTIONAL_FIELDS["nmos"]
OPTIONAL_FIELDS["pmos"] = OPTIONAL_FIELDS["nmos"]
OPTIONAL_FIELDS["nmos"].extend([
    ("gate_voltage", "内部驱动栅极电压幅值 (V)", "10"),
    ("gate_threshold", "简化通道栅极导通阈值幅值 (V)", "3"),
    ("gate_capacitance", "线性 Cgs / Cge (F，0 不建模)", "0"),
    ("miller_capacitance", "线性 Cgd / Cgc (F，0 不建模)", "0"),
])
POSITIVE_OPTIONAL += ("gate_voltage", "gate_threshold")
GATE_DRIVES = ("internal", "external")
# Numerical gate-threshold width in volts. A discontinuous channel plus Cgd
# creates a zero-time on/off feedback loop at the Miller plateau.
GATE_TRANSITION = 0.01
OPTIONAL_FIELDS["pmsm"] = pmsm.OPTIONAL_FIELDS
# RC snubber and firing-angle phase shift / soft start, as on a PWM switch;
# holding / latching current (0: off at zero current, latched at once)
OPTIONAL_FIELDS["scr"] = [*OPTIONAL_FIELDS["nmos"][:4],
                          ("holding_current", "维持电流 IH (A，0 为电流过零才关断)", "0"),
                          ("latching_current", "擎住电流 IL (A，0 为不要求；不小于 IH)", "0"),
                          ("turn_off_time", "关断时间 tq (s，0 为不建模；反压不足 tq 时正压回来即重新导通)", "0"),
                          ("dv_dt_limit", "关断正向 dv/dt 额定值 (V/μs，0 不检查；仅仿真后提示)", "0")]
# Recovery fraction thresholds of the tq timer (1 = just turned off, 0 = recovered):
# refiring needs some reverse bias to have started and not finished
TQ_STARTED, TQ_DONE = 0.999, 0.001
TRANSIENT_FIELDS = [("step", "输出采样间隔 (s)", "200n"),
                    ("stop", "结束时间 (s)", "20m"),
                    ("max_step", "最大积分步长 (s)", "200n"),
                    ("node_capacitance", "数值稳定电容：每网络到仿真地 (F，0 禁用)", "0"),
                    ("gear_reltol", "ngspice 二阶 Gear 相对容差（0 沿用默认积分）", "0"),
                    ("current_tolerance", "ngspice 绝对电流容差 (A，0 沿用默认 1n；trtol 收紧时按比例放大)", "0"),
                    ("voltage_tolerance", "ngspice 绝对电压容差 (V，0 沿用默认)", "0"),
                    ("reltol", "ngspice 相对容差（0 沿用默认 1e-5，跑不过去时自动放宽重跑并注明；填了 gear_reltol 时以它为准）", "0"),
                    # the reading's factor: the whole of a run in one piece, else from read_from on (make_deck)
                    ("trtol", "读数段的 ngspice 截断误差系数（0 沿用默认 7；越小越贴开关沿、越慢；"
                              "分段或有 fine_start 时，从第一个负载、输入或开关动作起用，前面只求稳态）", "0"),
                    # a record window after a long settling run (ripple, spikes): from fine_start
                    # the run continues from the saved state with a finer step (continuation.py)
                    ("fine_start", "细步长记录段起点 (s，0 不分段；从此刻接着前段全部状态续跑)", "0"),
                    ("fine_step", "细步长记录段的输出采样间隔 (s)", "0"),
                    ("fine_max_step", "细步长记录段的最大积分步长 (s)", "0"),
                    # run limits (long_run.py): 0 keeps the default; a longer run is split into parts
                    ("timeout_s", "整次仿真最长等待 (s，0 为默认：每次 ngspice 运行 120 s，正弦源或细步长 300 s)", "0"),
                    ("max_steps", "积分步数上限（0 为 100 万；超过 100 万步自动分段续跑）", "0"),
                    ("max_control_samples", "数字控制拍数上限（0 为 2 万；超过时每段 2000 拍自动分段续跑）", "0")]
# not filled into a new table's transient section; the defaults apply until set
LIMIT_FIELDS = ("timeout_s", "max_steps", "max_control_samples")
SOURCE_WAVE_FIELDS = {
    "sine": [("offset", "正弦偏置 (V / A)", "0"), ("amplitude", "正弦峰值（非 RMS，V / A）", "24"),
             ("frequency", "正弦频率 (Hz)", "50"), ("delay", "正弦延迟 (s)", "0"),
             ("phase", "初相位 (°，−360 至 360；负值滞后)", "0")],
    "step": [("initial", "初始值 (V / A)", "0"), ("final", "最终值 (V / A)", "5"),
             ("delay", "跳变开始时间 (s)", "1m"), ("rise", "过渡时间 (s)", "1u")],
    "pulse": [("initial", "初始值 (V / A)", "0"), ("final", "脉冲值 (V / A)", "5"),
              ("delay", "启动延迟 (s)", "1m"), ("rise", "上升过渡时间 (s)", "1u"),
              ("fall", "返回过渡时间 (s)", "1u"), ("width", "脉冲平台宽度 (s)", "1m"),
              ("period", "重复周期 (s)", "2m")],
    # piecewise constant: from initial, each listed instant moves to a new value
    "steps": [("initial", "初始值 (V / A)", "12"), ("rise", "每次跳变的过渡时间 (s)", "1u"),
              ("steps", "跳变表：时刻 新值; 时刻 新值（如 3m 0; 1.003 12）；某项可加第三个数作本次过渡时间（如 5 11.2 2.2 为 2.2 s 斜坡），带第三个数的项可打断上一段斜坡、从当时的值开始", "3m 0; 1.003 12")],
}
LIST_WAVE_FIELDS = ("steps",)  # not a number: a list of [time, value] pairs or its text form
LIMIT_NOTE = ("简化模型：MOSFET 使用简化通道和通用反并联二极管，可由内部 PWM 或实际栅极电压驱动；"
              "IGBT 为正向分段线性通道（Vce0 + Ron·I）和独立反并联二极管，反向不走通道；"
              "变压器为无损理想变比，可选填折算到原边的线性励磁电感和漏感，副边数值参考电阻需显式填写；"
              "开关可选填线性输出电容 Coss，只能定性观察 ZVS 换流过程，可接线栅极支持线性 Cgs／Cge 和 Cgd／Cgc，器件电容均为常数；"
              "晶闸管为门极脉冲触发、正向导通（Vf + Ron）、电流将要反向时关断的简化模型；维持 / 擎住电流和关断时间 tq 是可选的简化判据，不含 dv/dt 误触发；"
              "PMSM 为三线星形、正弦磁链、恒定 Ld/Lq 和恒定负载转矩的 dq 机电动态模型，"
              "电角度以 rad 表示、机械转速以 rad/s 表示；不含铁耗、磁饱和和齿槽转矩；"
              "数值稳定电容不是器件寄生模型；不包含反向恢复和磁饱和；闭环控制按控制表配置使用连续模型或逐拍数字模型；不能用于器件损耗结论。"
              "校验只检查连接、几何与参数格式，不证明工况正确。")


# Capital suffixes that SPICE and people read differently: refused, with what to write instead.
MISREAD = {"M": "SPICE 不分大小写，M 是毫（1e-3），不是兆：要兆写 {0}Meg，要毫写 {0}m",
           "F": "SPICE 里 F 是飞（1e-15），不是法拉：要法拉直接写 {0}，要飞写 {0}f"}


def number(value, label: str) -> float:
    """Only finite numbers and explicit engineering suffixes; never expressions."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise SpiceError(f"{label} 必须是数值")
    text = str(value).strip()
    match = re.fullmatch(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(meg|[fpnuµmkgt])?",
                         text, re.I)
    if not match:
        raise SpiceError(f"{label}: 无效数值 {text!r}；例如 24、500u、50k；兆用 Meg")
    if match[2] in MISREAD:
        # SPICE takes them for milli and femto whatever the case; people write them for mega and farad.  A bleeder of
        # "10M" was a 10 mΩ short in two rehearsals and nothing said so (2026-12-30).
        raise SpiceError(f"{label}: {text!r} 有歧义，" + MISREAD[match[2]].format(match[1]))
    exponents = {"": 0, "f": -15, "p": -12, "n": -9, "u": -6,
                 "µ": -6, "m": -3, "k": 3, "meg": 6, "g": 9, "t": 12}
    # Convert once after decimal scaling so equivalent spellings share one float.
    try:
        parsed = Decimal(match[1]).as_tuple()
        exponent = parsed.exponent + exponents[(match[2] or "").lower()]
        out = float(Decimal((parsed.sign, parsed.digits, exponent)))
    except (InvalidOperation, OverflowError, ValueError):
        raise SpiceError(f"{label} 必须是有限数值") from None
    if not math.isfinite(out):
        raise SpiceError(f"{label} 必须是有限数值")
    return out


def _keys(obj, required, optional=(), label="simulation"):
    if not isinstance(obj, dict):
        raise SpiceError(f"{label} 必须是对象")
    missing, extra = set(required) - obj.keys(), obj.keys() - set(required) - set(optional)
    if missing or extra:
        parts = ([f"缺少字段 {sorted(missing)}"] if missing else []) + ([f"未知字段 {sorted(extra)}"] if extra else [])
        raise SpiceError(f"{label}: " + "；".join(parts))


SWITCH_STATES = ("pwm", "on", "off")
STATE_WORDS = {"on": 1.0, "off": 0.0}
STATE_EDGE = 1e-6  # edge time of a fixed / scheduled state when rise or fall is not given
# A state-driven ideal contact follows its rise/fall time with zero slope at both ends.
# Choose "instant" for ngspice's SW at the edge midpoint, e.g. to measure abrupt capacitor inrush.
DEFAULT_TRANSITION = "continuous"
TRANSITIONS = (DEFAULT_TRANSITION, "instant")
EDGE_FIELDS = ("rise", "fall")


# The bench's own input contact.  spec_run.apply_case writes it on the input source of a circuit that draws no input
# switch: a power loss unplugs the input, as the bench steps tell the tester to (bench_steps: a test switch between the
# supply and the input, the supply's output left on).  The supply keeps its voltage and nothing flows back into it.
# Until 2026-12-11 the source itself stepped to 0 V instead: a short across the input, which the parallel bucks'
# output capacitors fed through their high-side diodes (about 87 A, 组合检查).  Closed, the contact adds 1 uOhm to the
# source; open, it passes 1 uA per volt.  Its conductance follows the edge as a scheduled switch's does (contact_weight).
CONTACT_RON, CONTACT_ROFF = 1e-6, 1e6
# An opened input with no capacitor at it floats: what the converter's legs do sets its voltage (12-11, three
# parallel bucks without input capacitors: the averaged generic controller pumped it to 58 V)
FLOATING_INPUT_NOTE = "断电时输入断开："


def source_contact(cfg, label):
    """A V source's ``contact``: None, or ([(t, 0 | 1)], edge s).  ``{"state": [[0, "on"], [t, "off"], ...],
    "edge": s}``: the state list reads as a switch's (switch_state), each change taking ``edge`` (STATE_EDGE when not
    given) with the continuous conductance law of a scheduled switch."""
    raw = cfg.get("contact") if isinstance(cfg, dict) else None
    if raw is None:
        return None
    _keys(raw, ("state",), ("edge",), label=f"{label}.contact")
    points = switch_state({"state": raw["state"]}, f"{label}.contact")
    if points is None:
        raise SpiceError(f"{label}.contact.state 写接点的通断表（[[0, \"on\"], [时刻, \"off\"], ...]），不能是 pwm")
    edge = number(raw.get("edge", STATE_EDGE), f"{label}.contact.edge")
    if edge <= 0:
        raise SpiceError(f"{label}.contact.edge 必须大于 0")
    return points, edge


def edges_for_drive(before, cfg, given=()) -> list[str]:
    """Keep a switch's stored rise / fall meant for the way it is driven now; the fields changed.

    rise / fall serve two drives: the edges of a PWM switch (the dialog default 10 ns, which
    set_simulation's fill_defaults writes into every switch) and the transitions of a held or
    scheduled switch (STATE_EDGE when not given, continuous by default). When a change turns a PWM switch (``before``,
    None for a switch without values) into a held / scheduled one, the PWM edges it carried are not
    a choice made for the contact: each one this same change does not give (``given``: its field
    names) is dropped, so the contact switches in STATE_EDGE exactly as one never filled with PWM
    values (trial run 2026-12-05: contacts left at the filled 10 ns stopped a hot-plug and a
    power-loss run with "timestep too small", while 2 us edges ran).  Turned back to PWM, an edge
    left out takes the PWM default again, since PWM requires it."""
    if not isinstance(cfg, dict) or stated(before) == stated(cfg):
        return []
    keys = [k for k in EDGE_FIELDS if k not in given]
    if stated(cfg):
        return [k for k in keys if cfg.pop(k, None) is not None]
    pwm = {k: d for k, _, d in FIELDS["nmos"] if k in EDGE_FIELDS}
    missing = [k for k in keys if k not in cfg]
    cfg.update({k: pwm[k] for k in missing})
    return missing


def pairs(raw, label, what="值", third=False):
    """[[t, x], ...] or its text form "t x; t x" -> list of (t text, x text).

    With ``third`` an item may carry a third entry (t x r): kept as given."""
    if isinstance(raw, str):
        items = [part.split() for part in raw.replace("，", ",").replace("；", ";").replace(",", ";").split(";") if part.strip()]
    elif isinstance(raw, list):
        items = raw
    else:
        raise SpiceError(f"{label} 必须是 [[时刻, {what}], ...] 列表，或写成“时刻 {what}; 时刻 {what}”")
    if not items:
        raise SpiceError(f"{label} 不能为空")
    for i, item in enumerate(items):
        if not isinstance(item, (list, tuple)) or len(item) not in ((2, 3) if third else (2,)):
            raise SpiceError(f"{label} 第 {i + 1} 项必须是“时刻 {what}”两项"
                             + ("（或再加本次过渡时间，三项）" if third else ""))
    return [tuple(item) for item in items]


def stated(cfg) -> bool:
    """A switch held on / off or switched at listed instants instead of PWM."""
    raw = cfg.get("state", "pwm") if isinstance(cfg, dict) else "pwm"
    return not (isinstance(raw, str) and raw.strip() == "pwm")


def continuous_contact(points, transition) -> bool:
    """Only a state change needs a variable conductance. A held contact stays at Ron or Roff."""
    return bool(points and len(points) > 1 and transition == "continuous")


def contact_weight(name):
    """Zero end slopes on the authored PWL edge, followed by the contact's fourth-power conductance law."""
    d = f"min(max(v(ctl_{name}), 0), 1)"
    return f"pow((({d})*({d})*(3-2*({d}))), 4)"


def switch_state(cfg, label):
    """``state`` of a PWM switch: None for PWM, else [(t, level)] from t = 0.

    ``"on"`` / ``"off"`` hold the switch; a list ``[[t, "on" | "off"], ...]``
    starts at t = 0 and switches at each later instant (strictly increasing,
    each entry a change). An edge takes the switch's rise (turning on) or
    fall time (turning off) and must finish before the next change.
    """
    raw = cfg.get("state", "pwm")
    if isinstance(raw, str):
        raw = raw.strip()
        if raw == "pwm":
            return None
        if raw in STATE_WORDS:
            return [(0.0, STATE_WORDS[raw])]
        if not any(c.isspace() for c in raw):
            raise SpiceError(f"{label}.state 只能是 pwm、on、off，或按时刻切换的表"
                             "（[[时刻, \"on\"/\"off\"], ...]，或写成“0 on; 3m off; 1.003 on”）")
    points = []
    for i, item in enumerate(pairs(raw, f"{label}.state", "on/off")):
        if not isinstance(item[1], str) or item[1] not in STATE_WORDS:
            raise SpiceError(f"{label}.state[{i}] 必须是 [时刻, \"on\" 或 \"off\"]")
        t = number(item[0], f"{label}.state[{i}] 时刻")
        level = STATE_WORDS[item[1]]
        if not i and t != 0:
            raise SpiceError(f"{label}.state 的第一项必须从 0 时刻开始，写明开始时是 on 还是 off")
        if i and t <= points[-1][0]:
            raise SpiceError(f"{label}.state[{i}] 的时刻必须晚于前一项")
        if i and level == points[-1][1]:
            raise SpiceError(f"{label}.state[{i}] 与前一项状态相同，不是一次切换")
        points.append((t, level))
    return points


def state_table(points, rise, fall, stop, label, *, prepare_contact=False):
    """Piecewise-linear 0..1 control for a scheduled state, cut at stop."""
    table = [(0.0, points[0][1])]
    for i, (t, level) in enumerate(points[1:], 1):
        if t >= stop:
            break
        edge = rise if level else fall
        if i + 1 < len(points) and t + edge >= points[i + 1][0]:
            raise SpiceError(f"{label}.state[{i}] 的切换过渡（{edge:g} s）在下一次切换前没有结束")
        # Restart the integrator on the flat level one edge width before conductance changes.
        # A maximum step as short as the edge can still arrive with unsuitable multistep
        # history. On a short plateau the previous edge already supplies a nearby breakpoint.
        if prepare_contact and t - table[-1][0] >= 2 * edge:
            table.append((t - edge, 1 - level))
        table += [(t, 1 - level), (t + edge, level)]
    if table[-1][0] < stop:
        table.append((stop, table[-1][1]))
    return table


def component_fields(kind, external_gate=False, state=False):
    """The exporter and parameter proposals share the accepted component keys.

    A switch with a fixed or scheduled ``state`` needs none of the PWM
    fields; rise / fall, when given, still shape its edges.
    """
    free = external_gate or state
    required = [k for k, _, _ in FIELDS[kind] if not free or k not in PWM_FIELDS]
    optional = [k for k, _, _ in OPTIONAL_FIELDS.get(kind, []) if not free or k not in PWM_FIELDS]
    if kind in MODELS:
        required.append("model")
    if kind == "transformer":
        required.append("polarity")
    if kind in (*VOLTAGE_SOURCES, "I"):
        optional.append("wave")
    if kind == "V":
        optional.append("contact")
    if kind in PWM_SWITCHES:
        optional.extend(("gate_drive", "gate_source", "state"))
    if kind in PWM_SWITCHES and state:
        optional.append("transition")
    if free:
        optional.extend(PWM_FIELDS)
    return required, optional


_DRAWING_ONLY = frozenset({
    "bad-region", "bad-color", "bad-annotation", "bad-glyph", "bad-block", "bad-control-view",
    "text-on-symbol", "text-on-line", "text-on-block", "text-on-callout", "text-overlap",
    "region-cuts-symbol", "callout-on-symbol", "callout-through-block",
    "block-on-symbol", "line-through-block", "block-overlap", "block-text-overflow",
    "inline-label-end", "isolation-on-label", "arrow-as-text", "arrow-off-wire",
    "electrical-label-space", "too-cramped", "bad-drawing-scale", "drawing-scale-width",
})


def _simulation_report(report):
    """Ignore only known drawing errors, preserving nets and electrical checks.

    Unknown codes fail closed. detail-wired and geometry shared by electrical
    objects are deliberately not exempt; completeness/model checks follow.
    """
    from dataclasses import replace
    return replace(report, issues=[replace(i, level="note")
                                   if i.code in _DRAWING_ONLY and i.level == "error" else i
                                   for i in report.issues])


def _checked_for_simulation(layout, profile, report=None, *, connections=()):
    rep = _simulation_report(report if report is not None else check(layout, profile, connections=connections))
    if rep.ok and not rep.nets and layout.elements:
        # Bad annotation syntax can stop the schema pass before nets are built.
        # Recheck the untouched electrical objects; an empty report is not proof
        # of connection. The user's table is never changed by this check.
        from copy import deepcopy
        from .regions import RegionError, parse_callout, parse_region
        drawing = deepcopy(layout)
        drawing.annotations = []
        drawing.extra.pop("control_view", None)
        if any(i.code == "bad-drawing-scale" for i in rep.issues):
            drawing.extra.pop("drawing_scale", None)
        # Retain valid regions/arrows so detail-wired is still checked, even
        # when a different decoration had a syntax/colour error.
        for key, parse in (("callouts", lambda d, i: parse_callout(d, i, layout)),
                           ("regions", lambda d, i: parse_region(d, i, layout, rep.scale, profile))):
            valid = []
            raw = drawing.extra.get(key, [])
            for i, item in enumerate(raw if isinstance(raw, list) else []):
                try:
                    parse(item, i)
                except RegionError:
                    continue
                valid.append(item)
            if key in drawing.extra:
                drawing.extra[key] = valid
        if any(i.code == "bad-block" for i in rep.issues):
            drawing.extra.pop("blocks", None)
        if any(i.code == "bad-glyph" for i in rep.issues):
            drawing.extra.pop("glyphs", None)
        rep = _simulation_report(check(drawing, profile, connections=connections))
    return rep


def _connections(layout: Layout, profile: str, report=None):
    rep = _checked_for_simulation(layout, get_profile(profile), report)
    if not rep.ok:
        raise LayoutRejected(rep)
    completeness = simulation_completeness(layout)
    if not completeness["ok"]:
        raise SpiceError("仿真电路完整性检查未通过：\n" + "\n".join(completeness["issues"]))
    pins = {f"{e.id}.{p}" for e in layout.elements for p in e.pins}
    if not pins or set(layout.netlist) != pins:
        missing, extra = sorted(pins - set(layout.netlist)), sorted(set(layout.netlist) - pins)
        listed = lambda refs: "、".join(refs[:8]) + (f" 等 {len(refs)} 个" if len(refs) > 8 else "")
        raise SpiceError("SPICE 导出需要完整网表" + (f"：缺少 {listed(missing)}" if missing else "")
                         + (f"；多出已不存在的 {listed(extra)}" if extra else "")
                         + "。请先核对连接，再用“编辑 → 按图更新网表”更新")
    unsupported = [f"{e.id} ({e.kind})" for e in layout.elements if e.kind not in FIELDS and e.kind != "port"]
    if unsupported:
        raise SpiceError("第一版尚不支持这些器件：" + ", ".join(unsupported))
    return rep


def example_settings(layout: Layout, topology: str, profile="ieee-single") -> dict:
    """Explicit example preset, only after matching the actual device graph.

    ``buck`` also accepts an N-phase interleaved buck (one V, C, R; N switches,
    diodes and inductors sharing the input and output); phase k starts its PWM
    k/N of a switching period later, so the carriers are interleaved by 360°/N.
    """
    rep = _connections(layout, profile)
    if topology not in ("buck", "boost"):
        raise SpiceError("示例参数只提供 buck / boost")
    count = Counter("nmos" if e.kind == "pmos" else e.kind for e in layout.elements)
    phases = count["nmos"]
    single = Counter(("V", "R", "L", "C", "D", "nmos"))
    multi = topology == "buck" and phases > 1 and count == Counter(
        {"V": 1, "R": 1, "C": 1, "L": phases, "D": phases, "nmos": phases})
    if count != single and not multi:
        raise SpiceError("示例参数要求 V、L、C、R、D、nmos 各一个（Buck 也可为 N 相交错："
                         "V、C、R 各一个，nmos、D、L 各 N 个）；其他电路请手动填写")
    es = {e.kind: e for e in layout.elements if e.kind in ("V", "R", "C")}
    ref = lambda e, pin: f"{e.id}.{pin}"
    node = lambda e, pin: rep.nets[ref(e, pin)]
    ground, vin = node(es["V"], "a"), node(es["V"], "b")
    load = {node(es["R"], "a"), node(es["R"], "b")}
    if ground not in load or len(load) != 2:
        raise SpiceError("负载必须跨接输出与输入负母线")
    out = (load - {ground}).pop()
    ok = len({ground, vin, out}) == 3 and {node(es["C"], "a"), node(es["C"], "b")} == load
    # Pair every switch with the diode and inductor on its own switch node.
    legs, used_d, used_l = [], set(), set()
    for sw_el in [e for e in layout.elements if e.kind in ("nmos", "pmos")]:
        pin = "s" if topology == "buck" else "d"
        if sw_el.kind == "pmos":
            pin = "d" if pin == "s" else "s"
        sw = node(sw_el, pin)
        d = [e for e in layout.elements if e.kind == "D" and e.id not in used_d
             and sw in (node(e, "a"), node(e, "b"))]
        ind = [e for e in layout.elements if e.kind == "L" and e.id not in used_l
               and sw in (node(e, "a"), node(e, "b"))]
        if len(d) != 1 or len(ind) != 1 or sw in {ground, vin, out}:
            ok = False
            break
        used_d.add(d[0].id)
        used_l.add(ind[0].id)
        legs.append((sw_el, d[0], ind[0], sw))
    ok &= len({leg[3] for leg in legs}) == len(legs)
    for s_el, d_el, l_el, sw in legs if ok else ():
        expect_l = {sw, out} if topology == "buck" else {vin, sw}
        ok &= {node(l_el, "a"), node(l_el, "b")} == expect_l
        if topology == "buck":
            ok &= node(s_el, "s" if s_el.kind == "pmos" else "d") == vin and node(d_el, "a") == ground and node(d_el, "b") == sw
        else:
            ok &= node(s_el, "d" if s_el.kind == "pmos" else "s") == ground and node(d_el, "a") == sw and node(d_el, "b") == out
    if not ok:
        name = f"{phases} 相交错 buck" if multi else f"基础 {topology}"
        raise SpiceError(f"当前连接不符合{name}；不会根据名称套用错误模型")
    values = {e.id: {k: value for k, _, value in FIELDS[e.kind]} for e in layout.elements}
    for k, (s_el, d_el, _, _) in enumerate(legs):
        values[s_el.id]["model"] = "ideal_switch"
        values[d_el.id]["model"] = "generic_diode"
        if multi:
            # Interleave with the start delay: phase_shift is limited to ±180°
            # and a negative shift would need a negative delay.
            period = 1 / number(values[s_el.id]["frequency"], f"{s_el.id}.frequency")
            values[s_el.id]["delay"] = f"{k * period / phases:.6g}"
    if topology == "boost":
        values[es["R"].id]["value"] = "30"
    positive = ref(es["R"], "a" if node(es["R"], "a") == out else "b")
    transient = {k: value for k, _, value in TRANSIENT_FIELDS if k not in LIMIT_FIELDS}
    if topology == "boost":
        transient["stop"] = "80m"  # allow the startup oscillation to settle
    probes = [{"name": "v_out", "kind": "voltage", "positive": positive, "negative": ref(es["V"], "a")}]
    for k, (s_el, _, l_el, _) in enumerate(legs, 1):
        tag = str(k) if multi else ""
        probes.append({"name": "i_L" + tag, "kind": "current", "element": l_el.id})
    for k, (s_el, _, l_el, _) in enumerate(legs, 1):
        tag = str(k) if multi else ""
        probes.append({"name": "pwm" + tag, "kind": "drive", "element": s_el.id})
    return {"version": 1, "ground": ref(es["V"], "a"), "components": values,
            "transient": transient, "probes": probes}


@dataclass
class Deck:
    text: str
    columns: list[str]
    step: float
    stop: float
    notes: list[str] = field(default_factory=list)
    dv_dt_limits: dict[str, float] = field(default_factory=dict)
    pin_nodes: dict[str, str] = field(default_factory=dict)
    element_names: dict[str, str] = field(default_factory=dict)
    digital_loop: Any = None
    probe_expressions: dict[str, str] = field(default_factory=dict)
    sps_timing: Any = None
    sine_cycle_ends: dict[str, float] = field(default_factory=dict)
    # Earliest stop time each timed excitation needs (sine cycle, PWM or
    # thyristor first period, step/pulse edge). A shortened preview must
    # keep at least the largest of these.
    stop_floors: dict[str, float] = field(default_factory=dict)
    # {start, step, max_step}: continue from the state at start with a finer step
    fine: dict | None = None
    # run limits (long_run.limits) and the parts of a run split by them; one part runs as before
    limits: dict = field(default_factory=dict)
    parts: list = field(default_factory=list)
    max_step: float = 0.0     # the coarse range's maximum integration step
    first_pwm_cycles: dict[str, tuple[float, float]] = field(default_factory=dict)
    # transformers whose isolated side only the gigaohm reference and node capacitance hold
    resistor_held_sides: list[str] = field(default_factory=list)
    element_kinds: dict[str, str] = field(default_factory=dict)
    # the run's time of each segment that stopped under the tighter factor and was rerun with ngspice's own (run_deck)
    trtol_fallbacks: list = field(default_factory=list)
    # those that ran through under that same factor with BUFFER_BRANCH on their bare commutating nodes instead
    trtol_buffers: list = field(default_factory=list)
    # those of either that the watchdog stopped (no error, no progress: SpiceStalled) rather than ngspice
    trtol_stalls: list = field(default_factory=list)
    # transient.trtol of a run in parts or with a fine window: used from read_from on (run_deck text), by every part
    # that has time after it.  read_from is the start of the fine window or of the last part, or earlier: the first
    # change of a source, a load or a timed switch, and what a batch case reads (tighten_from)
    read_trtol: float = 0.0
    read_from: float = 0.0
    read_from_plan: float = 0.0     # the fine window's or the last part's start itself
    # the relative tolerance the deck runs at, and the one its table asked for (a switching model: at most READ_RELTOL)
    reltol: float = 0.0
    reltol_given: float = 0.0
    switching: tuple[str, ...] = ()    # what makes it a switching model (READ_RELTOL): switches and sources
    comparator_columns: tuple[int, ...] = ()
    cycle_edges: dict = field(default_factory=dict)  # measured probe columns and plateau thresholds


_STOP_FLOORS: ContextVar[dict | None] = ContextVar("circuit_drawer_stop_floors", default=None)
# A deck that runs a stretch of a longer run (model_compare: a switching window cut out of an averaged run).  The
# whole run was built with its own stop and passed the timing checks of its sources; a stretch may end before a
# source's first edge or first cycle (the window at the start of a two-stage case), which is no fault of the circuit.
_WHOLE_STOP: ContextVar[float | None] = ContextVar("circuit_drawer_whole_stop", default=None)


@contextmanager
def stretch_of(stop: float):
    """Build decks that run a stretch of a longer run ending at ``stop``: the timing checks of the sources hold
    against that run's stop. A source may retain waveform points beyond the stretch's own stop."""
    token = _WHOLE_STOP.set(float(stop))
    try:
        yield
    finally:
        _WHOLE_STOP.reset(token)


def _covered(tr: dict) -> float:
    """The stop a source's timing checks hold against: the deck's own, or the whole run's (stretch_of)."""
    whole = _WHOLE_STOP.get()
    return tr["stop"] if whole is None else max(tr["stop"], whole)


def require_stop(label: str, time_s: float) -> None:
    """Record the shortest stop time a timing check needs (only while a deck is built)."""
    floors = _STOP_FLOORS.get()
    if floors is not None and math.isfinite(time_s):
        floors[label] = max(floors.get(label, 0.0), time_s)


def steps_table(wave, label, stop):
    """A "steps" source wave as PWL points from 0 to stop (shared with the native exports)."""
    initial = number(wave["initial"], f"{label}.wave.initial")
    rise = number(wave["rise"], f"{label}.wave.rise")
    if rise <= 0:
        raise SpiceError(f"{label}.wave.rise 必须大于 0")
    changes = []
    for i, (t, y, *own) in enumerate(pairs(wave["steps"], f"{label}.wave.steps", third=True)):
        t, y = number(t, f"{label}.wave.steps 第 {i + 1} 项时刻"), number(y, f"{label}.wave.steps 第 {i + 1} 项数值")
        # an item's optional third entry is its own transition time (a slow ramp among fast steps)
        r = number(own[0], f"{label}.wave.steps 第 {i + 1} 项过渡时间") if own else rise
        if r <= 0:
            raise SpiceError(f"{label}.wave.steps 第 {i + 1} 项过渡时间必须大于 0")
        if t <= (changes[-1][0] if changes else 0) or (not own and changes and t <= changes[-1][0] + changes[-1][2]):
            raise SpiceError(f"{label}.wave.steps 的时刻须大于 0、逐项增大，且相隔超过上一项的过渡时间 "
                             f"{changes[-1][2] if changes else rise:g} s")
        changes.append((t, y, r))
    table, level = [(0.0, initial)], initial
    for t, y, r in changes:
        if t >= stop:
            break
        if t < table[-1][0]:
            # an item with its own transition time may cut the previous ramp short:
            # it starts from wherever that ramp has got to
            (t0, y0), (t1, y1) = table[-2], table[-1]
            level = y0 + (y1 - y0) * (t - t0) / (t1 - t0)
            table[-1] = (t, level)
            table.append((min(t + r, stop), level + (y - level) * min(1, (stop - t) / r)))
        else:
            table += [(t, level), (min(t + r, stop), level + (y - level) * min(1, (stop - t) / r))]
        level = y
    if table[-1][0] < stop:
        table.append((stop, table[-1][1]))
    return table


def source_excitation(cfg: dict, label: str, tr: dict, *, sine_cycle_ends=None) -> str:
    """Only explicit simulation parameters drive SPICE; never drawing opts.wave."""
    dc = number(cfg["dc"], f"{label}.dc")
    text = f"DC {dc:.15g}"
    if "wave" not in cfg:
        return text
    wave = cfg["wave"]
    if (not isinstance(wave, dict) or not isinstance(wave.get("kind"), str)
            or wave["kind"] not in SOURCE_WAVE_FIELDS):
        raise SpiceError(f"{label}.wave.kind 必须是 sine、step、pulse 或 steps")
    kind = wave["kind"]
    fields = [k for k, _, _ in SOURCE_WAVE_FIELDS[kind]]
    _keys(wave, ["kind", *fields], label=f"{label}.wave")
    if kind == "steps":
        table = steps_table(wave, label, tr["stop"])
        return text + " PWL(" + " ".join(f"{t:.15g} {y:.15g}" for t, y in table) + ")"
    v = {k: number(wave[k], f"{label}.wave.{k}") for k in fields}
    if kind == "sine":
        if v["amplitude"] <= 0 or v["frequency"] <= 0 or v["delay"] < 0 or not -360 <= v["phase"] <= 360:
            raise SpiceError(f"{label}: 正弦峰值、频率须 > 0，延迟须 ≥ 0，相位须在 −360 至 360 度")
        if not all(math.isfinite(v["offset"] + sign * v["amplitude"]) for sign in (-1, 1)):
            raise SpiceError(f"{label}: 正弦幅值加偏置超出有限数值范围")
        period = 1 / v["frequency"]
        if tr["step"] > period / MIN_SINE_SAMPLES_PER_PERIOD:
            raise SpiceError(f"{label}: 正弦每周期至少需要 {MIN_SINE_SAMPLES_PER_PERIOD} 个输出采样点")
        cycle_end = v["delay"] + period
        require_stop(label, cycle_end)
        # A decimal stop and the same time formed by addition may differ by one ULP.
        if _covered(tr) < math.nextafter(cycle_end, -math.inf):
            raise SpiceError(f"{label}: 结束时间须覆盖正弦延迟之后至少一个周期，"
                             f"至少需要 {cycle_end} s，当前为 {tr['stop']} s")
        if sine_cycle_ends is not None:
            sine_cycle_ends[label] = cycle_end
        return text + " SIN(" + " ".join(f"{v[k]:.15g}" for k in ("offset", "amplitude", "frequency", "delay")) + f" 0 {v['phase']:.15g})"
    if v["delay"] < 0 or v["rise"] <= 0 or v["initial"] == v["final"]:
        raise SpiceError(f"{label}: 延迟须 ≥ 0，过渡时间须 > 0，初值与终值须不同")
    end = v["delay"] + v["rise"]
    # Keep a few output samples after the edge as well.
    require_stop(label, end + 10 * tr["step"])
    if end >= _covered(tr):
        raise SpiceError(f"{label}: 仿真结束时间须晚于阶跃/脉冲上升沿结束")
    f = lambda k: f"{v[k]:.15g}"
    if kind == "step":
        pts = [(0, v["initial"])]
        if v["delay"] > 0:
            pts.append((v["delay"], v["initial"]))
        pts.append((end, v["final"]))
        if tr["stop"] > end:
            pts.append((tr["stop"], v["final"]))
        # else a stretch of a longer run that stops before or on this edge: the PWL goes on past the stop
        return text + " PWL(" + " ".join(f"{t:.15g} {y:.15g}" for t, y in pts) + ")"
    off = v["period"] - v["rise"] - v["fall"] - v["width"]
    if min(v["width"], v["fall"], off) <= 0:
        raise SpiceError(f"{label}: 脉宽、返回时间须 > 0，周期须大于两段过渡时间与脉宽之和")
    if tr["step"] > min(v["width"], off) / 10:
        raise SpiceError(f"{label}: 时间步长过大；脉冲高低平台各需至少 10 个采样点")
    return text + " PULSE(" + " ".join(f(k) for k in fields) + ")"


def _state_lines(name, val, tr, label, *, prepare_contact=False):
    """A held switch: a DC 0/1 control; a schedule: PWL edges at its instants."""
    points = val["state"]
    if len(points) == 1:
        return [f"Vctl_{name} ctl_{name} 0 DC {points[0][1]:g}"]
    table = state_table(points, val["rise"], val["fall"], tr["stop"], label, prepare_contact=prepare_contact)
    return [f"Vctl_{name} ctl_{name} 0 PWL(" + " ".join(f"{t:.15g} {y:g}" for t, y in table) + ")"]


def _pwm_lines(name, val, tr, label=None):
    """PULSE normally; explicit PWL edge times for a linear phase ramp.

    Invert u = t - phase_time * min(t/ramp, 1). Both bridge diagonals
    share this clock, preserving dead time and finite edges during startup.
    PWL covers startup through a complete falling edge after the ramp. A
    series PULSE source starts at the next rising edge; before then it is zero,
    and afterwards PWL holds zero. Both sources keep solver breakpoints without
    listing every steady-state cycle or switching a behavioral source mid-edge.
    """
    period = 1 / val["frequency"]
    label = label or name
    width = val["duty"] * period - (val["rise"] + val["fall"]) / 2
    shift = val.get("phase_shift", 0) * period / 360
    ramp = val.get("phase_ramp", 0)
    if abs(val.get("phase_shift", 0)) > 180:
        raise SpiceError(f"{label}.phase_shift 必须在 −180 至 180 度")
    if not ramp or not shift:
        delay = val["delay"] + shift
        require_stop(label, delay + period)
        if delay < 0 or delay + period > _covered(tr):
            raise SpiceError(f"{label}: 移相后的启动延迟须 ≥ 0 且保留至少一个周期")
        return [f"Vctl_{name} ctl_{name} 0 PULSE(0 1 {delay:.15g} {val['rise']:.15g} "
                f"{val['fall']:.15g} {width:.15g} {period:.15g})"]
    require_stop(label, ramp + period)
    if ramp <= abs(shift) or ramp + period > _covered(tr):
        raise SpiceError(f"{label}.phase_ramp 须大于移相时间绝对值，且结束后至少保留一个周期")
    # Negative phase shortens the startup clock period: retain the same
    # sampling/step requirements used for ordinary PWM.
    clock_rate = max(1, 1 - shift / ramp)
    if (record_step(tr) * clock_rate > period / 50
            or tr["max_step"] * clock_rate > min(width, period * (1-val["duty"])) / 10):
        raise SpiceError(f"{label}.phase_ramp 期间时间步长过大")
    def time_at(u):
        return u / (1-shift/ramp) if u < ramp-shift else u+shift
    points = [(0.0, 0)]
    for cycle in range(math.ceil((ramp + abs(shift)) / period) + 1):
        base = val["delay"] + cycle * period
        for offset, value in ((0, 0), (val["rise"], 1),
                              (val["rise"] + width, 1), (val["rise"] + width + val["fall"], 0)):
            t = time_at(base + offset)
            if t > points[-1][0]:
                points.append((t, value))
        if points[-1][0] >= ramp:
            break
    resume = val["delay"] + (cycle + 1) * period + shift
    steady = f"cd_{name}_steady"
    lines = [f"Vctl_{name} ctl_{name} {steady} PWL("]
    lines.extend("+ " + " ".join(f"{t:.15g} {v}" for t, v in points[i:i+4])
                 for i in range(0, len(points), 4))
    lines[-1] += ")"
    lines.append(f"Vsteady_{name} {steady} 0 PULSE(0 1 {resume:.15g} {val['rise']:.15g} "
                 f"{val['fall']:.15g} {width:.15g} {period:.15g})")
    return lines


def thyristor_thresholds(val):
    """Anode-cathode voltages of the holding and latching currents: the
    channel conducts Vf + Ron * I, so I > IH is Vak > Vf + Ron * IH. Shared
    with the Simulink / PLECS latch logic."""
    return (val["vf"] + val.get("holding_current", 0) * val["ron"],
            val["vf"] + val.get("latching_current", 0) * val["ron"])


def _thyristor_lines(name, anode, cathode, val):
    """Continuous latch and forward channel; IH/IL/tq retain their predicates.

    A 0/1 RC state replaces the ideal latch switch. Positive feedback retains
    its hysteresis. A bounded rational conductance suppresses numerical state
    undershoot without a hard clamp; the forward knee carries no reverse current.
    """
    a, lat = f"cd_{name}_a", f"cd_{name}_lat"
    vak = f"v({a},{cathode})"
    over, channel = f"cd_{name}_over", f"cd_{name}_current"
    f = lambda key: f"{val[key]:.15g}"
    step = lambda x, w=SCR_STATE_WIDTH: f"cd_scr_step(({x}),{w:.15g})"
    on = step(f"v({lat})-0.5")
    # With IH=0, retain an almost-zero forward current through the rounded
    # knee; the channel itself still blocks every reverse current.
    hold_zero = step(f"v({over})+{2*SCR_VOLTAGE_WIDTH:.15g}", SCR_VOLTAGE_WIDTH)
    held = f"{on}*{hold_zero}"
    extra, refire = [], "0"
    if val.get("turn_off_time", 0):
        rec = f"cd_{name}_rec"
        recovering = step(f"{SCR_RECOVERY_ON:g}-v({lat})", SCR_RECOVERY_WIDTH)
        event = (f"{step(f'{SCR_REFIRE_IDLE:g}-v({lat})', SCR_RECOVERY_WIDTH)}*"
                 f"{step(f'v({rec})-{TQ_DONE:g}', TQ_DONE/10)}*"
                 f"{step(f'{TQ_STARTED:g}-v({rec})', TQ_DONE/10)}*{step(f'v({over})', SCR_VOLTAGE_WIDTH)}")
        retry = f"cd_{name}_retry"
        refire = step(f"v({retry})-0.5")
        # Remember the refire event until turn-on completes. Otherwise the
        # continuous state cancels its own trigger midway through the ramp.
        pending = f"{refire}*(1-{step(f'v({lat})-{SCR_REFIRE_DONE:g}', SCR_REFIRE_DONE_WIDTH)})"
        extra += [f"Bretry_{name} 0 {retry} I = {step(f'{event}+{SCR_LATCH_HOLD:g}*({pending})+{SCR_LATCH_FEEDBACK:g}*v({retry})-{SCR_LATCH_THRESHOLD:g}')}",
                  f"Rretry_{name} {retry} 0 1",
                  f"Cretry_{name} {retry} 0 {SCR_STATE_CAPACITANCE:.15g}"]
        extra += [f"* {name}: turn-off time {f('turn_off_time')} s, counted under reverse bias",
                  f"Brec_{name} 0 {rec} I = (1-{recovering})*(1-v({rec})) - "
                  f"{recovering}*{step(f'-{vak}', SCR_VOLTAGE_WIDTH)}*"
                  f"{step(f'v({rec})', TQ_DONE/10)}*{1e-9/val['turn_off_time']:.15g}",
                  f"Crec_{name} {rec} 0 1n",
                  f"Rrec_{name} {rec} 0 1T"]
    if val.get("holding_current", 0) or val.get("latching_current", 0):
        flag = f"cd_{name}_latched"
        above = lambda key: step(f"v({channel})-{val.get(key, 0)*val['ron']:.15g}", SCR_VOLTAGE_WIDTH) if val.get(key, 0) else hold_zero
        held = f"{on}*{above('holding_current')}*{step(f'v({flag})-0.5')}"
        drive = f"{on}*(0.5+0.5*{above('latching_current')})+({refire})"
        extra += [f"* {name}: holding {f('holding_current')} A / latching {f('latching_current')} A",
                  f"Bflag_{name} 0 {flag} I = {step(f'{drive}+{SCR_LATCH_FEEDBACK:g}*v({flag})-{SCR_LATCH_THRESHOLD:g}')}",
                  f"Rflag_{name} {flag} 0 1",
                  f"Cflag_{name} {flag} 0 {SCR_STATE_CAPACITANCE:.15g}"]
    drive = f"v(ctl_{name})+{SCR_LATCH_HOLD:g}*({held})+({refire})"
    # Give the solver separate unknowns for Vak - Vf and Ron * I_forward. The latch then
    # sees the same channel current as the power branch, even at a floating phase's commutation.
    return [f"* {name}: simplified thyristor; smooth numerical latch/channel, not switching losses",
            f"Vsense_{name} {anode} {a} 0",
            f"Bover_{name} {over} 0 V = {vak}-{f('vf')}",
            f"Bcur_{name} {channel} 0 V = cd_scr_on(v({lat}))*cd_scr_pos(v({over}),{SCR_VOLTAGE_WIDTH:.15g})",
            f"Bchannel_{name} {a} {cathode} I = {vak}/{f('roff')} + v({channel})/{f('ron')}",
            f"Blatch_{name} 0 {lat} I = {step(f'{drive}+{SCR_LATCH_FEEDBACK:g}*v({lat})-{SCR_LATCH_THRESHOLD:g}')}",
            f"Rlatch_{name} {lat} 0 1",
            f"Clatch_{name} {lat} 0 {SCR_STATE_CAPACITANCE:.15g}", *extra]


def _transformer_lines(e, cfg, val, name, node, tied=None):
    """VCVS + sensed-current feedback: Vs=n*Vp and Ip=-n*Is.

    A centre tap splits the end-to-end ratio into two equal, series-aiding
    halves. Optional primary-referred inductances: the leakage in series
    between p1's sensor and the ideal core, the magnetising inductance across
    the core's primary, so the primary probe reads the terminal current
    (magnetising current included). A coupled inductor L1, L2, k is the same
    circuit with Lm = k²·L1, leakage = (1−k²)·L1 and ratio = √(L2/L1)/k.
    See ngspice manual 4.2.2/4.2.3 (E/F dependent sources).

    ``tied`` maps a winding ("secondary", "w3"...) whose reference joins two
    otherwise separate parts of the circuit (see isolated_windings) to the
    pin ("Csc.b", "T1.s2"...) on the part without the simulation ground that
    gets a 0 V tie to ground instead of the gigaohm resistor.  Being that
    part's only connection, the tie carries no current.
    """
    if cfg["model"] != MODELS[e.kind]:
        raise SpiceError(f"{e.id}: 仅支持 ideal_transformer；励磁电感、漏感用可选字段填写")
    polarity = cfg["polarity"]
    if polarity not in ("same", "opposite"):
        raise SpiceError(f"{e.id}.polarity 必须为 same 或 opposite")
    dots = e.opts.get("dots", "same")
    if dots is True:
        dots = "same"
    if dots not in (False, None, "same", "opposite") or (dots and dots != polarity):
        raise SpiceError(f"{e.id}: 仿真 polarity 与图中同名端 dots 不一致，请核对极性")
    # A positive explicit reference keeps isolated common-mode voltage defined;
    # never silently short the secondary to the primary return.
    if val["reference_resistance"] < MIN_TRANSFORMER_REFERENCE_OHM:
        raise SpiceError(f"{e.id}.reference_resistance 至少为 1G（数值参考，不是负载）")
    n = lambda pin: node(f"{e.id}.{pin}")
    gain = val["ratio"] * (1 if polarity == "same" else -1)
    primary = f"cd_{name}_p"
    lines = [f"* {name}: ideal transformer; ratio=Ns(total)/Np; polarity={polarity}"]
    if val["leakage_inductance"]:
        lines += [f"Vp_{name} {n('p1')} cd_{name}_pin 0",
                  f"* {name}: primary-referred leakage inductance in series with p1",
                  f"Lleak_{name} cd_{name}_pin {primary} {val['leakage_inductance']:.15g} IC=0"]
    else:
        lines.append(f"Vp_{name} {n('p1')} {primary} 0")
    if val["magnetizing_inductance"]:
        lines += [f"* {name}: primary-referred magnetising inductance across the ideal core",
                  f"Lmag_{name} {primary} {n('p2')} {val['magnetizing_inductance']:.15g} IC=0"]
    branches = [("secondary", "s1", "s2", gain)]
    if "sct" in e.pins:
        branches = [("upper", "s1", "sct", gain / 2), ("lower", "sct", "s2", gain / 2)]
    # extra windings: Vw = n_w/Np * Vp with the dot at wka, whatever the
    # secondary polarity; together the F sources give Np*Ip + sum(N*I) = 0
    extras = extra_ratios(e, cfg, val)
    branches += [(w, f"{w}a", f"{w}b", ratio) for w, ratio in extras]
    for winding, a, b, ratio in branches:
        internal, sense = f"cd_{name}_{winding}", f"V{winding}_{name}"
        lines += [f"{sense} {n(a)} {internal} 0",
                  f"E{winding}_{name} {internal} {n(b)} {primary} {n('p2')} {ratio:.15g}",
                  f"F{winding}_{name} {primary} {n('p2')} {sense} {-ratio:.15g}"]
    tied = tied or {}
    ref = n("sct" if "sct" in e.pins else "s2")
    if ref != n('p2') and "secondary" in tied:
        lines += [f"* {name}: 0 V tie to ground at {tied['secondary']}, the only connection of the side that does not",
                  f"* reach ground otherwise: no current flows in it; it fixes that side's common-mode voltage",
                  f"* without a 1e9-ohm conductance that large C/dt swamps",
                  f"Vref_{name} {node(tied['secondary'])} 0 0"]
    elif ref != n('p2'):
        lines += [f"* {name}: explicit numerical common-mode reference (not an isolation model)",
                  f"Rref_{name} {ref} {n('p2')} {val['reference_resistance']:.15g}"]
    for w, _ in extras:
        if n(f"{w}b") not in (n('p2'), ref):
            if w in tied:
                lines.append(f"Vref{w}_{name} {node(tied[w])} 0 0")
            else:
                lines.append(f"Rref{w}_{name} {n(f'{w}b')} {n('p2')} {val['reference_resistance']:.15g}")
    return lines


def isolated_windings(devices, nets, ground, components) -> dict[str, dict[str, str]]:
    """{transformer id: {winding: pin}}: references that become a 0 V tie from that pin to ground.

    A transformer winding is coupled only through dependent sources, so the
    circuit on its side is a separate island unless some element joins it to
    the primary side.  An island's sole numerical reference carries no current
    (Kirchhoff's current law across that single branch), whatever its value;
    a 1e9-ohm reference is then only a conditioning problem: next to a large
    capacitance at a small time step (a mechanical equivalent's inertia, a
    supercapacitor; C/dt reaching 1e10 S) the island's common mode drops below
    the solver's precision -- "singular matrix" or "timestep too small" on that
    side.  A 0 V tie fixes the island's common-mode voltage exactly.  It goes
    to the simulation ground, not to p2: p2 is often a bridge midpoint held
    only by switches' off-resistance, and the island would bring its
    capacitance there.  Tied to ground or to p2, it is still the island's only
    connection, so it still carries no current.

    The island is the end ("ref": sct, s2 or wkb; "p2") whose part of the
    circuit does not yet reach ground.  The tie goes on the island's largest
    capacitor, at its b pin, or on that end when the island has no capacitor.
    Any node of the island gives the same voltages and currents, but not the
    same numbers: tied at a rectifier's AC input (the winding end), a storage
    capacitor on the DC side jumps with the rectifier's common mode every
    half period, and at a small step its C/dt current on both rows of the
    matrix (1e8 A and more for 15 F) leaves no digits for the amperes that
    matter -- 2019 A crawled at the first bridge edges.  Tied at the
    capacitor, both its pins stay quiet.  Every element pin and a capacitor's
    reference_a/_b count as connections.  node_capacitance is left to the
    caller: its capacitors to ground would carry current through a tie, so a
    deck with it keeps the resistors.  Ties are made in device order, repeating until a cascade
    (coil pair, then a motor's mechanical side) is all tied.  A reference
    between two parts already joined -- through another element or an earlier
    tie -- keeps the resistor, as before; so does one between two parts that
    never reach ground.
    """
    parent = {}
    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    def join(a, b):
        parent[find(a)] = find(b)
    net = lambda e, pin: nets.get(f"{e.id}.{pin}")
    transformers, capacitors = [], []
    for e in devices:
        if e.kind == "transformer":
            sides = [("p1", "p2"), tuple(p for p in ("s1", "sct", "s2") if p in e.pins)]
            sides += [(f"{w}a", f"{w}b") for w, *_ in windings(e) if w in EXTRA_WINDINGS]
            transformers.append(e)
        else:
            sides = [tuple(e.pins)]
            if e.kind == "C":
                cfg = components.get(e.id)
                cfg = cfg if isinstance(cfg, dict) else {}
                sides += [(pin, None) for pin in "ab" if _nonzero(cfg.get(f"reference_{pin}"))]
                value = _nonzero(cfg.get("value"))
                pin = "b" if net(e, "b") is not None else "a" if net(e, "a") is not None else None
                if value and pin:
                    capacitors.append((value, f"{e.id}.{pin}", net(e, pin)))
        for pins in sides:
            ends = [ground if pin is None else net(e, pin) for pin in pins]
            ends = [x for x in ends if x is not None]
            for x in ends[1:]:
                join(ends[0], x)
    pending = []
    for e in transformers:
        p2 = net(e, "p2")
        refs = [("secondary", "sct" if "sct" in e.pins else "s2")]
        refs += [(w, f"{w}b") for w, *_ in windings(e) if w in EXTRA_WINDINGS]
        pending += [(e.id, w, pin, net(e, pin), p2) for w, pin in refs
                    if None not in (p2, net(e, pin)) and net(e, pin) != p2]
    tied, changed = {}, True
    while changed:
        changed, waiting = False, []
        for item in pending:
            tid, winding, pin, ref, p2 = item
            if find(ref) == find(p2):
                continue                                   # already joined: the resistor stays
            grounded = {end: find(x) == find(ground) for end, x in (("ref", ref), ("p2", p2))}
            if grounded["ref"] == grounded["p2"]:          # neither reaches ground yet
                waiting.append(item)
                continue
            end, pin = (p2, "p2") if grounded["ref"] else (ref, pin)
            on_island = [(value, -k, at) for k, (value, at, x) in enumerate(capacitors) if find(x) == find(end)]
            tied.setdefault(tid, {})[winding] = max(on_island)[2] if on_island else f"{tid}.{pin}"
            join(ref, p2)
            changed = True
        pending = waiting
    return tied


def _nonzero(value) -> float:
    """A component value as a number; 0 when it is missing, zero or not a number (reported elsewhere)."""
    if value in (None, ""):
        return 0.0
    try:
        return number(value, "")
    except SpiceError:
        return 0.0


def extra_ratios(e, cfg, val) -> list[tuple[str, float]]:
    """(winding, N_w/Np) for each extra winding drawn on transformer e.
    A drawn winding needs its ratio written out: a silent 1:1 would hide a
    missing design value."""
    out = []
    for w, *_ in windings(e):
        if w not in EXTRA_WINDINGS:
            continue
        key = f"ratio_{w}"
        if key not in cfg:
            raise SpiceError(f"{e.id}: 图中画了 {w} 绕组，请在仿真参数里填写 {key}（N{w[1:]}/Np）")
        if val[key] <= 0:
            raise SpiceError(f"{e.id}.{key} 必须大于 0")
        out.append((w, val[key]))
    return out


def _pmsm_lines(name: str, pins: dict[str, str], val: dict[str, float]) -> list[str]:
    """dq states with a floating star point; no zero-sequence current path.

    State voltages represent id, iq, mechanical rad/s and electrical radians.
    Two terminal current sources enforce ia+ib+ic=0 without grounding a hidden
    neutral. The state capacitors are numerical integrators, not phase losses.
    """
    from .control.functions import expressions

    node = lambda quantity: f"cd_{name}_{quantity}"
    v = lambda quantity: f"v({node(quantity)})"
    s = lambda key: f"{val[key]:.15g}"
    out = [f"* {name}: amplitude-invariant PMSM, theta_e=0: d axis aligned with phase a"]
    stationary = expressions("clarke", {phase: f"v({pins[phase]})" for phase in "abc"}, "spice")
    rotating = expressions("park", {**stationary, "theta": v("theta_e")}, "spice")
    for axis in "dq":
        out.append(f"B{node('v' + axis)} {node('v' + axis)} 0 V = {rotating[axis]}")
    stationary_i = expressions("ipark", {"d": v("id"), "q": v("iq"), "theta": v("theta_e")}, "spice")
    phase_i = expressions("iclarke", stationary_i, "spice")
    for phase in "ab":
        out.append(f"B{node('i' + phase)} {node('i' + phase)} 0 V = {phase_i[phase]}")
        out.append(f"Bphase_{name}_{phase} {pins[phase]} {pins['c']} I = {v('i' + phase)}")
    out.append(f"B{node('ic')} {node('ic')} 0 V = -{v('ia')} - {v('ib')}")
    out.append(f"B{node('torque')} {node('torque')} 0 V = 1.5*{s('pole_pairs')}*"
               f"({s('flux_linkage')}*{v('iq')} + ({s('ld')} - {s('lq')})*{v('id')}*{v('iq')})")
    omega_e = f"({s('pole_pairs')}*{v('omega_m')})"
    rates = {
        "id": f"({v('vd')} - {s('resistance')}*{v('id')} + {omega_e}*{s('lq')}*{v('iq')})/{s('ld')}",
        "iq": f"({v('vq')} - {s('resistance')}*{v('iq')} - {omega_e}*"
              f"({s('ld')}*{v('id')} + {s('flux_linkage')}))/{s('lq')}",
        "omega_m": f"({v('torque')} - {s('load_torque')} - {s('friction')}*{v('omega_m')})/{s('inertia')}",
        "theta_e": omega_e,
    }
    for state, initial in (("id", "initial_id"), ("iq", "initial_iq"),
                           ("omega_m", "initial_speed"), ("theta_e", "initial_angle")):
        out += [f"C{node(state)} {node(state)} 0 1 IC={s(initial)}",
                f"Bstate_{name}_{state} 0 {node(state)} I = {rates[state]}"]
    return out


def _element_names(devices):
    """Opt-in named decks use drawing IDs, never electrical branch numbers.

    SPICE's first letter selects the primitive. Preserve valid IDs where that
    letter is suitable; encode namespaced/unusual IDs injectively otherwise.
    Reserve all literal IDs first so an encoded name cannot shadow a real one.
    """
    prefixes = {"nmos": "S", "pmos": "S", "igbt": "Q", "vac": "V", "transformer": "T", "scr": "SCR", "pmsm": "M"}
    names, used = {}, set()
    for e in devices:
        prefix = prefixes.get(e.kind, e.kind)
        suitable = e.id[:1].upper() == prefix or e.kind in ("igbt", "transformer", "scr")
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", e.id) and suitable:
            if e.id.lower() in used:
                raise SpiceError(f"{e.id}: SPICE 器件名忽略大小写后必须唯一，请修改元件 ID")
            names[e.id] = e.id
            used.add(e.id.lower())
    for e in sorted(devices, key=lambda e: e.id):
        if e.id in names:
            continue
        name = prefixes.get(e.kind, e.kind) + "_id_" + e.id.encode("utf-8").hex()
        while name.lower() in used:
            name += "_"
        names[e.id] = name
        used.add(name.lower())
    return names


def connected_layout(layout: Layout, profile="ieee-single"):
    """Resolve modules and stable identities for simulation exporters."""
    layout, rep, _ = resolved_layout(layout, profile)
    return layout, rep


def _module_simulation_source(layout):
    """Let the existing assembler handle modules, without malformed decorations.

    Only a private copy is cleaned. A region declaring stacked electrical
    instances is deliberately retained: its completeness must still be checked.
    Valid decoration geometry and all electrical/module data stay untouched.
    """
    from copy import deepcopy
    from .blocks import parse_block
    from .regions import RegionError, parse_callout, parse_region
    from .schema import element_problems
    raw = deepcopy(layout.to_dict())
    # A paper conversion is irrelevant to the electrical assembly. Keep the
    # authored coordinates and all model data, including malformed connections.
    raw.pop("drawing_scale", None)
    def clean(value):
        if not isinstance(value, dict):
            return  # the assembler reports malformed definitions itself
        if value is raw:
            value.pop("control_view", None)
        for key, parse in (("callouts", parse_callout), ("blocks", parse_block),
                           ("regions", lambda d, i: parse_region(d, i, schema_only=True))):
            if key not in value:
                continue
            valid = []
            items = value[key]
            for i, item in enumerate(items if isinstance(items, list) else []):
                try:
                    parse(item, i)
                except RegionError:
                    usage = value.get("stack_usage", {})
                    if key != "regions" or not isinstance(item, dict) or not (
                            "stack" in item or (isinstance(usage, dict) and item.get("id") in usage)):
                        continue
                valid.append(item)
            value[key] = valid
        drawing = Layout.from_dict(value)
        if any(code == "bad-annotation" for code, _ in element_problems(drawing)):
            value["annotations"] = []
    clean(raw)
    spec = raw.get("modules")
    definitions = spec.get("definitions", {}) if isinstance(spec, dict) else {}
    for definition in definitions.values() if isinstance(definitions, dict) else ():
        if isinstance(definition, dict):
            clean(definition.get("layout"))
            partial = definition.get("partial")
            if isinstance(partial, dict):
                clean(partial.get("layout"))
    return Layout.from_dict(raw)


def resolved_layout(layout: Layout, profile="ieee-single"):
    """``connected_layout`` plus, for a table with modules, its Assembly: the
    Simulink / PLECS exporters draw its collapsed instances as subsystems."""
    rep, assembly = None, None
    if "modules" in layout.extra:
        from .modules import checked
        layout = _module_simulation_source(layout)
        completeness = simulation_completeness(layout)
        if not completeness["ok"]:
            raise SpiceError("仿真电路完整性检查未通过：" + "；".join(completeness["issues"]))
        assembly, rep, visible_report = checked(layout, get_profile(profile))
        visible_report = _simulation_report(visible_report)
        if not visible_report.ok:
            raise LayoutRejected(visible_report)
        rep = _checked_for_simulation(assembly.sheets, get_profile(profile), rep, connections=assembly.sheet_links)
        from .module_authoring import spice_identity
        layout, rep = spice_identity(layout, assembly.full, rep)
    rep = _connections(layout, profile, rep)
    return layout, rep, assembly




def capacitor_star_points(text: str) -> list[str]:
    """Deck nodes that three or more capacitors share and nothing else touches.

    A Y-connected capacitor bank (a three-phase LC filter's neutral) has no DC path to ground.
    ngspice tolerates it until a fast common-mode step -- an SVPWM zero sequence at start-up, say --
    makes the matrix ill-conditioned and the step collapses to 1e-18 s.  Nothing is added
    automatically: the same shape is a charge-redistribution DAC, whose output any resistor would
    discharge.  The convergence hint names such nodes; a star point is then given a reference with
    the capacitor field reference_a / reference_b.
    """
    caps, others, inside = {}, set(), False
    for raw in text.splitlines()[1:]:     # the first line of a deck is its title
        tokens = raw.split()
        if not tokens or tokens[0][0] in "*+":
            continue
        head = tokens[0].lower()
        if head.startswith(".subckt"):
            inside = True
        if head.startswith(".ends"):
            inside = False
            continue
        if inside or head[0] == ".":
            continue
        if head[0] == "c":
            for node in tokens[1:3]:
                caps[node] = caps.get(node, 0) + 1
        else:      # anything else touching the node, controlled sources' sense pins included
            others.update(t for t in tokens[1:] if "=" not in t and "(" not in t)
    return [node for node, count in caps.items() if count >= 3 and node != "0" and node not in others]

def circuit_deck(layout: Layout, profile="ieee-single") -> Deck:
    """Validate circuit edits, including self-contained inline controllers.

    External control paths are handled by callers that know the source folder.
    Inline controllers retain their actual bridge model during edit validation.
    """
    closed = layout.extra.get("closed_loop")
    if isinstance(closed, dict) and isinstance(closed.get("control"), str):
        layout = Layout.from_dict({k: v for k, v in layout.to_dict().items() if k != "closed_loop"})
    return make_deck(layout, profile)


def record_step(transient: dict) -> float:
    """The output interval of the window that is read: the fine record window's when there is one.

    A long settling run before a fine window only needs its integration step
    (max_step) to resolve the switching; its own output interval can be coarse.
    """
    return transient.get('fine_step') or transient['step'] if transient.get('fine_start') else transient['step']


def check_pwm_timing(label: str, values: dict, transient: dict, *, windowed: bool = True) -> None:
    """Resolution required whenever a backend actually emits carrier edges.

    ``windowed``: ngspice records a fine window at its own interval; the native exports
    write one output interval for the whole run, so they pass False.
    """
    period = 1 / values['frequency']
    width = values['duty'] * period - (values['rise'] + values['fall']) / 2
    shortest = min(width, period * (1-values['duty'])) / 10
    fits = f"（采样间隔不超过 {period / 50:.6g} s，max_step 不超过 {shortest:.6g} s）" if shortest > 0 else ""
    if transient['max_step'] > shortest:
        raise SpiceError(f"{label}: 时间步长过大；每周期至少 50 个采样点，导通/关断段至少 10 步{fits}")
    # a step written to 12 digits may sit a hair over period / 50 (review of #468)
    if (record_step(transient) if windowed else transient['step']) > period / 50 * (1 + 1e-9):
        raise SpiceError(f"{label}: 时间步长过大；每周期至少 50 个采样点，导通/关断段至少 10 步{fits}"
                         "（长时间运行可只在读数窗口细记录：fine_start／fine_step 每周期至少 50 点，"
                         "前段的输出间隔 step 可放大，积分精度由 max_step 保证）")
    require_stop(label, values['delay'] + period)
    if values['delay'] + period > _covered(transient):
        raise SpiceError(f"{label}: 结束时间须覆盖启动延迟之后至少一个周期")


def make_deck(layout: Layout, profile="ieee-single", base_dir=None, *, capture=None) -> Deck:
    """``base_dir``: where a closed_loop.control path is read from (the circuit file's folder)."""
    return _collect_floors(_make_deck, layout, profile, base_dir, capture=capture)


def native_metadata(layout: Layout, profile="ieee-single", base_dir=None, *, plecs_options=None) -> Deck:
    """The same electrical/timing checks, without an executable ngspice deck."""
    return _collect_floors(_make_deck, layout, profile, base_dir, native=True, plecs_options=plecs_options)


def _collect_floors(build, *args, **kwargs) -> Deck:
    floors: dict[str, float] = {}
    token = _STOP_FLOORS.set(floors)
    try:
        deck = build(*args, **kwargs)
    finally:
        _STOP_FLOORS.reset(token)
    deck.stop_floors = {**floors, **deck.sine_cycle_ends}
    return deck


def gate_drives(layout, nets, loop=None, *, partial=False):
    """Resolve explicit electrical gates and optional PWM-controlled V drivers."""
    components = layout.extra["simulation"]["components"]
    elements = {e.id: e for e in layout.elements}
    gates, sources = {}, {}
    for e in layout.elements:
        if e.kind not in PWM_SWITCHES or partial and e.id not in components:
            continue
        cfg = components[e.id]
        if not isinstance(cfg, dict):
            raise SpiceError(f"{e.id}: 仿真参数必须为对象")
        mode = cfg.get("gate_drive", "external" if "g" in e.pins else "internal")
        source = cfg.get("gate_source", "")
        if mode not in GATE_DRIVES or not isinstance(source, str):
            raise SpiceError(f"{e.id}: gate_drive 必须为 {GATE_DRIVES}，gate_source 必须为电压源 ID")
        if "g" not in e.pins:
            if mode != "internal" or source or any(number(cfg.get(k, 0), k) for k in ("gate_capacitance", "miller_capacitance")):
                raise SpiceError(f"{e.id}: 请先在属性中启用可接线栅极 g")
            continue
        reference = "e" if e.kind == "igbt" else "s"
        voltage = number(cfg.get("gate_voltage", "10"), f"{e.id}.gate_voltage")
        threshold = number(cfg.get("gate_threshold", "3"), f"{e.id}.gate_threshold")
        mapped = layout.extra.get("model_mapping", {}).get("switch", {})
        if mapped.get("model") == "mosfet":
            threshold = number(mapped["vto"], "model_mapping.switch.vto")
        if voltage <= 0 or threshold <= 0 or mode == "internal" and voltage <= threshold:
            raise SpiceError(f"{e.id}: 栅极幅值和阈值须大于 0，内部驱动幅值须高于通道阈值")
        bound = loop and e.id in loop.driven
        if mode == "external" and (source or bound):
            raise SpiceError(f"{e.id}: 外部栅极由接线电路驱动；使用 PWM／闭环控制时请选择 internal 并指定驱动电压源")
        if bound and loop.outputs[loop.driven[e.id]].get("model") == "average":
            raise SpiceError(f"{e.id}: 实际栅极电压需要 switching 模型，请修改闭环输出设置")
        if source:
            driver = elements.get(source)
            if driver is None or driver.kind != "V" or source in sources:
                raise SpiceError(f"{e.id}: gate_source 必须为独占的 V 元件 ID")
            if not isinstance(components.get(source), dict):
                raise SpiceError(f"{source}: 仿真参数必须为对象")
            if "wave" in components[source]:
                raise SpiceError(f"{source}: 已绑定内部栅极驱动，请将源激励设为 DC，避免重复配置 wave")
            if nets[f"{source}.a"] != nets[f"{e.id}.{reference}"]:
                raise SpiceError(f"{source}.a 必须连接 {e.id}.{reference}，驱动电压以源极／发射极为参考")
            sources[source] = e.id
        gates[e.id] = {"mode": mode, "source": source, "reference": reference,
                       "voltage": voltage * (-1 if e.kind == "pmos" else 1),
                       "threshold": threshold, "polarity": -1 if e.kind == "pmos" else 1}
    return gates, sources


def component_values(e, cfg, external_gate=False):
    """Validate numeric device values for both the parameter editor and the deck."""
    state = switch_state(cfg, e.id) if e.kind in PWM_SWITCHES and isinstance(cfg, dict) else None
    if state is not None and external_gate:
        raise SpiceError(f"{e.id}: 外部接线驱动的开关不能再设 state；改为内部驱动，或把 state 删去")
    free = external_gate or state is not None
    fields = [k for k, _, _ in FIELDS[e.kind] if not free or k not in PWM_FIELDS]
    defaults = {k: d for k, _, d in OPTIONAL_FIELDS.get(e.kind, [])}
    optional = [k for k in defaults if not free or k not in PWM_FIELDS]
    required_keys, optional_keys = component_fields(e.kind, external_gate, state is not None)
    _keys(cfg, required_keys, optional_keys, label=e.id)
    val = {k: number(cfg[k], f"{e.id}.{k}") for k in fields}
    for k in optional:
        val[k] = number(cfg.get(k, defaults[k]), f"{e.id}.{k}")
        if k in POSITIVE_OPTIONAL and val[k] <= 0:
            raise SpiceError(f"{e.id}.{k} 必须大于 0")
        if k != "phase_shift" and val[k] < 0:
            raise SpiceError(f"{e.id}.{k} 不能小于 0")
    for k, v in val.items():
        if k in optional:
            continue
        if k not in ("initial", "dc", "delay", "rs", "vce0", "vf") and v <= 0:
            raise SpiceError(f"{e.id}.{k} 必须大于 0")
        if k in ("delay", "rs", "vce0", "vf") and v < 0:
            raise SpiceError(f"{e.id}.{k} 不能小于 0")
    if external_gate:
        # These fields describe a disabled internal command generator.
        val.update({k: number(v, k) for k, _, v in FIELDS[e.kind] if k in PWM_FIELDS})
        val.update(phase_shift=0, phase_ramp=0)
    if state is not None:
        # unused carrier fields keep their listed defaults; given edges shape the changes
        val.update({k: number(cfg.get(k, d if k in ("frequency", "duty", "delay") else STATE_EDGE), f"{e.id}.{k}")
                    for k, _, d in FIELDS[e.kind] if k in PWM_FIELDS})
        if min(val["rise"], val["fall"]) <= 0:
            raise SpiceError(f"{e.id}.rise / fall 必须大于 0")
        if any(number(cfg.get(k, 0), f"{e.id}.{k}") for k in ("phase_shift", "phase_ramp")):
            raise SpiceError(f"{e.id}: 设了 state 的开关不用 PWM，phase_shift / phase_ramp 须为 0")
        val.update(phase_shift=0, phase_ramp=0, state=state)
        val["transition"] = cfg.get("transition", DEFAULT_TRANSITION)
        if val["transition"] not in TRANSITIONS:
            raise SpiceError(f"{e.id}.transition 只能是 continuous（默认，边沿两端斜率为零）或 instant（边沿中点瞬间切换）")
    if e.kind in PWM_SWITCHES:
        if val.get("output_capacitance_esr", 0) and not val.get("output_capacitance", 0):
            raise SpiceError(f"{e.id}.output_capacitance_esr 需要正的 output_capacitance")
        if not 0 < val["duty"] < 1:
            raise SpiceError(f"{e.id}: 占空比 {val['duty']:g} 超出范围，应大于 0、小于 1")
        if val["ron"] >= val["roff"]:
            raise SpiceError(f"{e.id}: 导通电阻 Ron = {val['ron']:g} Ω 必须小于关断电阻 Roff = {val['roff']:g} Ω")
    return val


def _transient(settings) -> tuple[dict, list[str], dict | None]:
    """(the numbers, everything about the times that does not fit, the fields that make them fit: None when only
    the caller can tell what was meant)."""
    # logic_step: set by the tool on a rerun at half the step (step_check.halved, model_compare), not a form field
    _keys(settings, ("step", "stop", "max_step"), optional=(*(k for k, _, _ in TRANSIENT_FIELDS[3:]), "logic_step"),
          label="transient")
    tr = {k: number(v, f"transient.{k}") for k, v in settings.items()}
    if tr.get("node_capacitance", 0) < 0:
        raise SpiceError("transient.node_capacitance 必须 ≥ 0；0 表示禁用数值稳定电容")
    if not 0 <= tr.get("gear_reltol", 0) < 1:
        raise SpiceError("transient.gear_reltol 须在 [0, 1) 内；0 沿用默认积分配置")
    if not 0 <= tr.get("reltol", 0) < 1:
        raise SpiceError("transient.reltol 须在 [0, 1) 内；0 沿用默认 1e-5")
    if tr.get("logic_step", 1) <= 0:
        raise SpiceError("transient.logic_step 须为正数")
    if not 0 <= tr.get("trtol", 0) <= 100:
        raise SpiceError("transient.trtol 须在 [0, 100] 内；0 沿用 ngspice 默认 7")
    for key in ("current_tolerance", "voltage_tolerance"):
        if tr.get(key, 0) < 0:
            raise SpiceError(f"transient.{key} 不能小于 0")
    problems, fit = [], {}
    if not 0 < tr["max_step"] <= tr["step"] < tr["stop"]:
        problems.append("时间设置要求 0 < 最大积分步长 ≤ 输出采样间隔 < 结束时间")
        fit = None
    if tr.get("fine_start", 0):
        t1, fs, fm = tr["fine_start"], tr.get("fine_step", 0), tr.get("fine_max_step", 0)
        if not 0 < t1 < tr["stop"] or not 0 < fm <= fs < tr["stop"] - t1:
            problems.append("细步长记录段要求 0 < fine_start < 结束时间，0 < fine_max_step ≤ fine_step < 记录段时长")
            fit = None
        elif not problems:
            if not _whole(t1, tr["step"]):
                # an earlier start keeps all that was asked for; a step longer than fine_start has none
                fit["fine_start"] = t1 = max(1, math.floor(t1 / tr["step"])) * tr["step"]
                problems.append(f"fine_start 须为输出采样间隔 step 的整数倍：fine_start 可改成 {t1:.12g}")
            if not _whole(tr["stop"] - t1, fs):
                fit["stop"] = t1 + math.ceil((tr["stop"] - t1) / fs - 1e-6) * fs
                problems.append(f"记录段时长（stop − fine_start）须为 fine_step 的整数倍：stop 可改成 {fit['stop']:.12g}")
    elif tr.get("fine_step", 0) or tr.get("fine_max_step", 0):
        problems.append("fine_step、fine_max_step 只和 fine_start 一起用")
        fit = None
    return tr, problems, fit


def _whole(value: float, unit: float) -> bool:
    return abs(value / unit - round(value / unit)) <= 1e-6


def transient_problems(settings) -> tuple[dict, list[str], dict | None]:
    """_transient, with the step and row limits the run is over.  A limit of steps is one the caller can raise."""
    from . import long_run
    tr, problems, fit = _transient(settings)
    try:
        lim = long_run.limits(tr)
        if _solvable(tr):
            over = long_run.refusals(tr, lim)           # a sampled controller's limits are checked in make_deck
            if over:
                problems += over
                fit = None if fit is None else {**fit, "max_steps": long_run.CEILINGS["max_steps"]}
                if long_run.refusals(tr, {**lim, "max_steps": long_run.CEILINGS["max_steps"], "set": ["max_steps"]}):
                    fit = None
        if not problems:
            long_run.plan(tr, lim)
    except long_run.LimitError as exc:
        problems.append(str(exc))
        fit = None
    return tr, problems, fit


def _solvable(tr: dict) -> bool:
    """The steps and their ranges are ones a count can be taken of."""
    if not 0 < tr["max_step"] <= tr["step"] < tr["stop"]:
        return False
    return not tr.get("fine_start") or (0 < tr["fine_start"] < tr["stop"]
                                        and 0 < tr.get("fine_max_step", 0) <= tr.get("fine_step", 0))


def transient_parameters(settings):
    tr, problems, _ = _transient(settings)
    if problems:
        raise SpiceError("；".join(problems))
    return tr


def transient_values(settings):
    tr, problems, _ = transient_problems(settings)
    if problems:
        raise SpiceError("；".join(problems))
    return tr


def probe_definition(probe, i, ids, nets, used):
    if not isinstance(probe, dict):
        raise SpiceError("每个 probe 必须是对象")
    kind = probe.get("kind")
    fields = ("positive", "negative") if kind == "voltage" else ("signal",) if kind == "control" else ("element",)
    if kind == "motor":
        fields += ("quantity",)
    target = ids.get(probe.get("element")) if isinstance(probe.get("element"), str) else None
    winding = ("winding",) if kind == "current" and target and target.kind == "transformer" else ()
    _keys(probe, ("name", "kind", *fields, *winding), label=f"probe[{i}]")
    label = probe["name"]
    if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,40}", label) or label.lower() in used:
        raise SpiceError("通道名称必须是互不重复的英文字母/数字/下划线，以字母开头")
    used.add(label.lower())
    if kind == "voltage":
        if any(not isinstance(probe[k], str) or probe[k] not in nets for k in fields):
            raise SpiceError(f"{label}: 测量引脚已不存在，请重新选择")
    elif kind == "motor":
        if target is None or target.kind != "pmsm":
            raise SpiceError(f"{label}: motor 测量通道的 element 必须是 PMSM 元件 ID")
        quantity = probe["quantity"]
        if not isinstance(quantity, str) or quantity not in pmsm.QUANTITIES:
            raise SpiceError(f"{label}: quantity 必须为 {', '.join(pmsm.QUANTITIES)}")
    elif kind == "control":
        # a closed-loop controller signal, checked against the controller in make_deck
        if not isinstance(probe["signal"], str) or not probe["signal"]:
            raise SpiceError(f"{label}: control 测量通道的 signal 填控制器信号名，如 protection.state 或方块 ID")
    elif kind in ("current", "drive"):
        if target is None or (kind == "current" and target.kind not in CURRENT_PROBE_KINDS) or (kind == "drive" and target.kind not in GATED):
            raise SpiceError(f"{label}: 电流通道支持 {'/'.join(CURRENT_PROBE_KINDS)}；驱动通道支持 {'/'.join(GATED)}")
    else:
        raise SpiceError(f"不支持的 probe.kind: {kind}")
    return label, kind, target


def _voltage_vector(a, b):
    # In ngspice's control language the reference node has no saved waveform.
    return " - ".join("0" if net == "0" else f"v({net})" for net in (a, b))


def _make_deck(layout: Layout, profile, base_dir, *, native=False, capture=None, plecs_options=None) -> Deck:
    closed = layout.extra.get("closed_loop")
    layout, rep = connected_layout(layout, profile)
    # Terminals name nodes; they have no SPICE device or independent parameters.
    devices = [e for e in layout.elements if e.kind != "port"]
    sim = layout.extra.get("simulation", {})
    if not sim:
        raise SpiceError(NO_SIMULATION)
    _keys(sim, ("version", "ground", "components", "transient", "probes"))
    if type(sim["version"]) is not int or sim["version"] != 1:
        raise SpiceError("不支持的 simulation.version（当前为 1）")
    if not isinstance(sim["ground"], str) or sim["ground"] not in rep.nets:
        raise SpiceError("ground 必须指向当前电路的一个引脚，例如 Vin.a")
    ids = {e.id: e for e in devices}
    _keys(sim["components"], ids, label="components（必须与元件逐一对应）")
    if plecs_options is None:
        tr = pwm_tr = transient_values(sim["transient"])
    else:
        from .plecs_run import preflight
        tr = transient_parameters(sim["transient"])
        pwm_tr = preflight(tr, plecs_options)
    skipped_esl = []
    probes = sim["probes"]
    if not isinstance(probes, list) or not 1 <= len(probes) <= MAX_PROBES:
        raise SpiceError(f"probes 需要 1–{MAX_PROBES} 个测量通道")
    used = set()
    channels = [probe_definition(p, i, ids, rep.nets, used) for i, p in enumerate(probes)]
    loop = None
    if closed is not None:
        from .closed_loop import ClosedLoopError, load_circuit
        try:
            loop = load_circuit(closed, base_dir, sim["components"], devices, probes)
        except ClosedLoopError as exc:
            raise SpiceError(str(exc)) from None
    gates, gate_sources = gate_drives(layout, rep.nets, loop)
    # Every probe the controller reads -- an input or the protection's sense --
    # enters a behavioural-source equation, where ngspice accepts node
    # voltages and voltage-source branch currents only; currents written as
    # device parameters (@r1[i], @d1[id]) are post-processing vectors.
    feedback_probes = ({cfg['probe'] for cfg in loop.inputs.values() if isinstance(cfg.get('probe'), str)}
                       | loop.protection_probes()) if loop else set()
    # A zero-volt ammeter in the deck measures total a-to-b terminal current,
    # including any parasitic model. Repeated probes share this branch.
    terminal_probes = {e.id for _, kind, e in channels if kind == "current" and e.kind in ("C", "I")}
    sensed = {e.id for label, kind, e in channels if kind == "current" and label in feedback_probes}
    driven = {}
    ground = rep.nets[sim["ground"]]
    nodes = {n: ("0" if n == ground else f"n{i}") for i, n in enumerate(sorted(set(rep.nets.values())), 1)}
    if "electrical" in layout.extra:
        from .electrical import pin_names
        stable = pin_names(layout.extra["electrical"])
        nodes = {net: ("0" if net == ground else stable[ref]) for ref, net in rep.nets.items()}
        # ngspice treats a node called gnd (any case) as ground: a net that is
        # not the simulation ground must not use that name in the deck
        taken = {name.lower() for name in nodes.values()}
        for net, name in nodes.items():
            if name != "0" and name.lower() == "gnd":
                alias = next(f"gnd_net{k or ''}" for k in range(len(nodes) + 1) if f"gnd_net{k or ''}" not in taken)
                nodes[net] = alias; taken.add(alias)
    node = lambda ref: nodes[rep.nets[ref]]
    mapping = layout.extra.get("model_mapping", {})
    prefixes = {"nmos": "S", "pmos": "S", "igbt": "Q", "vac": "V", "transformer": "T", "scr": "SCR", "pmsm": "M"}
    names = {e.id: f"{prefixes.get(e.kind, e.kind)}{i}" for i, e in enumerate(devices, 1)}
    if "electrical" in layout.extra:
        branch_ids = layout.extra["electrical"]["branches"]
        names = _element_names(devices)
    lines = ["Circuit Drawer - ngspice simplified switching model",
             "* Generated from the validated JSON table. Do not use for device losses or ZVS.",
             "* Startup uses UIC with explicit L/C initial conditions; all units are SI.",
             "* PWM control is normalized 0/1, not a physical gate-voltage model."]
    if gates:
        lines[-1] = "* Explicit g pins solve source/emitter-referenced gate voltages; ctl nodes report normalized threshold states."
    if any(e.kind == "scr" for e in devices):
        # C1 joins avoid discontinuous conductance/Jacobian during commutation.
        lines += [".func cd_scr_on(q) {q*q/(q*q+(1-q)*(1-q))}",
                  ".func cd_scr_step(x,w) {0.5*(1+tanh(x/w))}",
                  ".func cd_scr_pos(x,w) {x <= 0 ? 0 : (x >= w ? x-w/2 : x*x/(2*w))}"]
    for ref in sorted(rep.nets):
        lines.append(f"* pin {json.dumps(ref, ensure_ascii=True)} -> {node(ref)}")
    tied_windings = isolated_windings(devices, rep.nets, ground, sim["components"])
    # With node capacitance every island node has a capacitor to ground: a tie would carry their
    # common-mode current and change the result, so such a deck keeps its resistors (unchanged).
    held_by_resistor = sorted(tied_windings) if tr.get("node_capacitance", 0) else []
    if held_by_resistor:
        tied_windings = {}
    dvdt_commands, dvdt_vectors, dvdt_limits = [], [], {}
    sine_cycle_ends = {}
    # sources of switching edges in this deck (READ_RELTOL): switches on a carrier or a controller's modulator,
    # a firing pulse train, a gate drawn from the circuit; a controller's direct gate output (a contactor, or a
    # gate the controller computes itself) on its own list; the switches on a time table and the pulse sources
    # with the shortest time between two of their changes before stop (0: none, inf: one)
    edged, gated, timed, pulsed = [], [], [], []
    beats = []                # switching period of each switch a controller modulates (first_event)
    clocked = False           # a gate that follows the circuit's own pulse source, whose period no field states
    self_clocked = False      # a controller that computes its own gates: no field states their period either
    floating = []             # sources whose bench contact opens a + terminal no capacitor holds
    leg_periods = []          # switching period of each averaged leg
    for e in devices:
        cfg = sim["components"][e.id]
        if e.kind == "pmsm":
            try:
                val = pmsm.parameters(cfg, e.id, number)
            except ValueError as exc:
                raise SpiceError(str(exc)) from None
            name = names[e.id]
            lines.append(f"* element {json.dumps(e.id, ensure_ascii=True)} -> {name}")
            if "electrical" in layout.extra:
                lines.append(f"* branch {branch_ids[e.id]}: {json.dumps(e.id, ensure_ascii=True)} -> {name}")
            lines.extend(_pmsm_lines(name, {pin: node(f"{e.id}.{pin}") for pin in "abc"}, val))
            continue
        external_gate = e.id in gates and gates[e.id]["mode"] == "external"
        val = component_values(e, cfg, external_gate)
        body = (BODY_DIODE if all(val.get(k, v) == v for k, v in BODY_DIODE_VALUES.items()) else
                f"IS={val['diode_is']:.15g} N={val['diode_n']:.15g} RS={val['diode_rs']:.15g}")
        terminals = {pin: node(f"{e.id}.{pin}") for pin in e.pins if f"{e.id}.{pin}" in rep.nets}
        n = terminals.__getitem__
        s = lambda key: f"{val[key]:.15g}"
        name = names[e.id]
        lines.append(f"* element {json.dumps(e.id, ensure_ascii=True)} -> {name}")
        pulse = cfg.get("wave") if e.kind in (*VOLTAGE_SOURCES, "I") else None
        if isinstance(pulse, dict) and pulse.get("kind") == "pulse":
            pulsed.append((e.id, pulse))      # spacing read after the loop, once the source is checked
        if e.id in terminal_probes:
            terminals['a'] = f"cd_{name}_sense"
            lines.append(f"Vmeasure_{name} {node(f'{e.id}.a')} {n('a')} 0")
        if "electrical" in layout.extra:
            for ref, branch in branch_ids.items():
                if ref == e.id or (e.kind == "transformer" and ref.startswith(e.id + ":")):
                    lines.append(f"* branch {branch}: {json.dumps(ref, ensure_ascii=True)} -> {name}")
        if e.kind in (*VOLTAGE_SOURCES, "I"):
            if e.kind == "vac" and (not isinstance(cfg.get("wave"), dict) or cfg["wave"].get("kind") != "sine"):
                raise SpiceError(f"{e.id}: vac 必须显式填写 wave.kind=sine 及正弦参数，不能由图标猜测激励")
            pins = ("b", "a") if e.kind in VOLTAGE_SOURCES else ("a", "b")
            top, inner = n(pins[0]), []
            if e.kind in VOLTAGE_SOURCES and (val["series_resistance"] or val["series_inductance"]):
                # the internal impedance runs from the EMF to the + terminal
                top, end = f"cd_{name}_emf", n(pins[0])
                if val["series_inductance"]:
                    middle = f"cd_{name}_series" if val["series_resistance"] else top
                    inner.append(f"Lseries_{name} {middle} {end} {s('series_inductance')} IC=0")
                    end = middle
                if val["series_resistance"]:
                    inner.append(f"Rseries_{name} {top} {end} {s('series_resistance')}")
            contact = source_contact(cfg, e.id) if e.kind == "V" else None
            if contact:
                if e.id in gate_sources or any(val.get(k) for k in pv_model.FIELDS) or val.get("vmin"):
                    raise SpiceError(f"{e.id}.contact 只用于普通电压源（输入源）")
                # the bench's own input contact (CONTACT_RON): from the source's own + to the rest
                plug, command = f"cd_{name}_plug", f"plug_{name}"
                points, edge = contact
                cval = {"state": points, "rise": edge, "fall": edge}
                lines.extend(_state_lines(command, cval, tr, f"{e.id}.contact",
                                          prepare_contact=continuous_contact(points, DEFAULT_TRANSITION)))
                on = contact_weight(command) if len(points) > 1 else f"{points[0][1]:g}"
                vplug = f"v({plug},{top})"
                inner.append(f"* {name}: the bench's input contact, opened by a power loss (the supply keeps its voltage)")
                inner.append(f"Bplug_{name} {plug} {top} I = {vplug}*({1 / CONTACT_RON:.15g}*({on}) + "
                             f"{1 / CONTACT_ROFF:.15g}*(1 - ({on})))")
                timed.append((e.id, _state_spacing(points, tr["stop"])))
                terminal = n(pins[0])
                if len(points) > 1 and not any(d.kind == "C" and terminal in (
                        node(f"{d.id}.{pin}") for pin in "ab" if f"{d.id}.{pin}" in rep.nets) for d in devices):
                    floating.append(e.id)
                top = plug
            if e.id in gate_sources:
                switch = gate_sources[e.id]
                drive = gates[switch]
                # E keeps the voltage-source branch current available to probes.
                lines += [f"{name} {top} cd_driver_{name} 0",
                          f"Edriver_{name} cd_driver_{name} {n(pins[1])} ctl_cmd_{names[switch]} 0 {drive['voltage']:.15g}"]
            elif e.kind == "I" and any(val.get(k) for k in pv_model.FIELDS):
                # a PV source (pv_model): the source's value is the photocurrent into the one-diode model
                try:
                    pv = pv_model.fit(*(val[k] for k in pv_model.FIELDS))
                except pv_model.PVError as err:
                    raise SpiceError(f"{e.id}: {err}") from None
                if val.get("vmin"):
                    raise SpiceError(f"{e.id}: 光伏源不用 vmin（电子负载的低压特性）；清掉 vmin 或 pv_* 之一")
                excitation = source_excitation(cfg, e.id, tr, sine_cycle_ends=sine_cycle_ends)
                lines += [f"Vset_{name} cd_{name}_set 0 {excitation}",
                          *pv_model.spice_lines(name, top, n(pins[1]), f"v(cd_{name}_set)", pv)]
            elif e.kind == "I" and val.get("vmin"):
                # electronic load in constant-current mode: below vmin the current
                # falls in proportion to the terminal voltage, and never reverses
                excitation = source_excitation(cfg, e.id, tr, sine_cycle_ends=sine_cycle_ends)
                lines += [f"Vset_{name} cd_{name}_set 0 {excitation}",
                          f"B{name} {top} {n(pins[1])} I = v(cd_{name}_set)*"
                          f"min(max(v({top},{n(pins[1])})/{s('vmin')}, 0), 1)"]
            else:
                excitation = source_excitation(cfg, e.id, tr, sine_cycle_ends=sine_cycle_ends)
                lines.append(f"{name} {top} {n(pins[1])} {excitation}")
            lines += inner
        elif e.kind in ("R", "L", "C"):
            if e.kind == "C":
                for pin in "ab":
                    if val[f"reference_{pin}"] and n(pin) != "0":
                        lines += [f"* {name}.{pin}: numerical DC reference for a floating capacitor star point",
                                  f"Rref_{name}_{pin} {n(pin)} 0 {s('reference_' + pin)}"]
            if mapping.get(e.kind, {}).get("model") == "parasitic":
                from .model_mapping import passive_lines
                lines.extend(passive_lines(e.kind, mapping[e.kind], name, n('a'), n('b'), s('value'),
                                           s('initial') if e.kind != 'R' else None, sense=e.id in sensed))
                continue
            end = n('b')
            if e.kind == "L" and val["series_resistance"]:
                end = f"cd_{name}_series"
                lines.append(f"Rseries_{name} {end} {n('b')} {s('series_resistance')}")
            if e.kind == "C" and val["series_inductance"] and unresolved_esl(val["series_inductance"], tr):
                skipped_esl.append(f"{e.id} {s('series_inductance')}")
                val = {**val, "series_inductance": 0}
            if e.kind == "C" and (val["series_resistance"] or val["series_inductance"]):
                # ESR then ESL from terminal a to the capacitance; branch current unchanged
                start = n('a')
                for key, prefix in (("series_resistance", "Resr"), ("series_inductance", "Lesl")):
                    if val[key]:
                        inner = f"cd_{name}_{prefix[1:4].lower()}"
                        lines.append(f"{prefix}_{name} {start} {inner} {s(key)}"
                                     + (" IC=0" if prefix == "Lesl" else ""))
                        start = inner
                lines.append(f"{name} {start} {end} {s('value')} IC={s('initial')}")
                continue
            if e.kind in ("L", "R") and e.id in sensed:
                # B-source feedback uses a voltage-source branch current so
                # ngspice includes the measurement in its simultaneous solve.
                # A 0 V source in series changes neither branch's current.
                lines.append(f"Vfeedback_{name} cd_{name}_sense {end} 0")
                end = f"cd_{name}_sense"
            line = f"{name} {n('a')} {end} {s('value')}"
            lines.append(line + (f" IC={s('initial')}" if e.kind != "R" else ""))
        elif e.kind == "D":
            if cfg["model"] != MODELS[e.kind]:
                raise SpiceError(f"{e.id}: 仅支持 generic_diode 模型")
            if e.opts.get("zener") and not val["breakdown_voltage"]:
                raise SpiceError(f"{e.id}: 已画成稳压管，请在“仿真 → SPICE 仿真…”填写大于 0 的 "
                                 "breakdown_voltage（击穿电压 Vz）；图标不会自动生成击穿参数")
            breakdown = ""
            if val["breakdown_voltage"]:
                # Share the exporter's 27 °C operating temperature; import at
                # call time because that exporter also uses make_deck validation.
                from .simulation_export import THERMAL_VOLTAGE
                nbv = val["zener_resistance"] * val["breakdown_current"] / THERMAL_VOLTAGE
                if not math.isfinite(nbv) or nbv <= 0:
                    raise SpiceError(f"{e.id}: 击穿系数超出数值范围，请核对 Izt 和 Zzt")
                breakdown = f" BV={s('breakdown_voltage')} IBV={s('breakdown_current')} NBV={nbv:.15g}"
            end = n('b')
            if e.id in sensed:
                lines.append(f"Vfeedback_{name} cd_{name}_sense {end} 0")
                end = f"cd_{name}_sense"
            lines += [f"{name} {n('a')} {end} md_{name}",
                      f".model md_{name} D(IS={s('is')} N={s('n')} RS={s('rs')}{breakdown})"]
        elif e.kind == "transformer":
            lines.extend(_transformer_lines(e, cfg, val, name, node, tied_windings.get(e.id)))
        else:
            gate = gates.get(e.id)
            external = gate and gate["mode"] == "external"
            command = f"cmd_{name}" if gate else name
            model = MODELS[e.kind]
            if cfg["model"] != model:
                raise SpiceError(f"{e.id}: {e.kind} 仅支持 {model} 模型")
            output = loop.outputs[loop.driven[e.id]] if loop and e.id in loop.driven else {}
            is_vco = output.get('modulation') == 'vco'
            is_sps = output.get('modulation') == 'sps'
            # A direct gate output drives the switch from controller samples; its PWM fields are unused.
            is_gate = output.get('modulation') == 'gate'
            paired_pwm = not is_vco and not is_sps and bool(output.get('complement'))
            held = val.get("state")
            if held and loop and e.id in loop.driven:
                raise SpiceError(f"{e.id}: 闭环驱动的开关不能再设 state；常通／常断或定时切换的开关不要接控制器输出")
            timing = {**val, 'frequency': loop.outputs[loop.driven[e.id]]['frequency_max'], 'duty': .5} if is_vco else val
            if is_sps:
                timing = {**val, 'frequency': loop.outputs[loop.driven[e.id]]['frequency'], 'duty': .5}
            period = 1 / timing["frequency"]
            # Duty is measured between the 50% rising/falling threshold crossings.
            width = timing["duty"] * period - (val["rise"] + val["fall"]) / 2
            if not held and not paired_pwm and not is_gate and not (width > 0 and width + val["rise"] + val["fall"] < period):
                raise SpiceError(f"{e.id}: 上升 / 下降时间（{val['rise']:g} s / {val['fall']:g} s）相对开关周期 "
                                 f"{period:g} s 和占空比 {val['duty']:g} 过长，导通或关断段放不下")
            is_averaged = loop and any(e.id in (upper, lower) for upper, (lower, _) in loop.averaged.items())
            # An averaged leg has no carrier edges to sample. Physical switches
            # (including independent load switches) still need PWM resolution.
            if not held and not is_averaged and not is_vco and not is_sps and not is_gate and not paired_pwm and not external:
                check_pwm_timing(e.id, val, pwm_tr)
            if e.kind == "scr":
                if loop and e.id in loop.driven:
                    raise SpiceError(f"{e.id}: 晶闸管暂不支持闭环驱动；用 delay 设触发时刻，phase_ramp 做触发角软启动")
                if val["latching_current"] and val["latching_current"] < val["holding_current"]:
                    raise SpiceError(f"{e.id}: latching_current 不能小于 holding_current（0 表示不要求擎住电流）")
                lines.extend(_pwm_lines(name, val, tr, e.id))
                lines.extend(_thyristor_lines(name, n('a'), n('b'), val))
                edged.append(e.id)
                if val["dv_dt_limit"]:
                    i = len(dvdt_limits)
                    dvdt_limits[e.id] = val["dv_dt_limit"]
                    dvdt_commands += [f"let cd_vak_{i} = {_voltage_vector(n('a'), n('b'))}",
                                       f"let cd_state_{i} = v(cd_{name}_lat)"]
                    dvdt_vectors += [f"cd_vak_{i}", f"cd_state_{i}"]
                sr, sc = val["snubber_resistance"], val["snubber_capacitance"]
                if bool(sr) != bool(sc):
                    raise SpiceError(f"{e.id}: snubber_resistance / snubber_capacitance 须同时 > 0，或同时为 0 禁用")
                if sr:
                    # behind the anode sensor, so the terminal current includes it
                    lines += [f"Rsnub_{name} cd_{name}_a cd_{name}_snub {sr:.15g}",
                              f"Csnub_{name} cd_{name}_snub {n('b')} {sc:.15g} IC=0"]
                continue
            if loop and e.id in loop.driven:
                if val.get("phase_shift") or val.get("phase_ramp"):
                    raise SpiceError(f"{e.id}: 闭环驱动的开关不支持 phase_shift / phase_ramp")
                if is_sps:
                    cfg = loop.outputs[loop.driven[e.id]]
                    if e.id == cfg['switches'][0]:
                        def sps_pins(sw):
                            kind = ids[sw].kind
                            a, b = ('c', 'e') if kind == 'igbt' else ('s', 'd') if kind == 'pmos' else ('d', 's')
                            return node(f'{sw}.{a}'), node(f'{sw}.{b}')
                        for first in (0, 2):
                            u1, u2 = (sps_pins(sw) for sw in cfg['switches'][first:first+2])
                            l1, l2 = (sps_pins(sw) for sw in cfg['complement'][first:first+2])
                            if u1[0] != u2[0] or l1[1] != l2[1] or u1[1] == u2[1] or u1[0] == l1[1]:
                                raise SpiceError('SPS：每桥两桥臂须共用不同的正负母线，且两个中点必须不同')
                    if e.id in cfg['switches']:
                        lower = cfg['complement'][cfg['switches'].index(e.id)]
                        pins = ('c', 'e') if e.kind == 'igbt' else ('s', 'd') if e.kind == 'pmos' else ('d', 's')
                        low = ids[lower]
                        lpins = ('c', 'e') if low.kind == 'igbt' else ('s', 'd') if low.kind == 'pmos' else ('d', 's')
                        if node(f'{e.id}.{pins[1]}') != node(f'{lower}.{lpins[0]}'):
                            raise SpiceError(f'{e.id}/{lower}: SPS 上下管不属于同一桥臂，请核对实际端子绑定')
                driven[e.id] = (command, val)
                averaged = {lo: up for up, (lo, _) in loop.averaged.items()}
                if e.id in loop.averaged or e.id in averaged:
                    if e.id in loop.averaged:
                        leg_periods.append(period)
                        lower, out = loop.averaged[e.id]
                        pins = ("c", "e") if e.kind == "igbt" else ("s", "d") if e.kind == "pmos" else ("d", "s")
                        low = ids[lower]
                        lpins = ("c", "e") if low.kind == "igbt" else ("s", "d") if low.kind == "pmos" else ("d", "s")
                        if node(f"{e.id}.{pins[1]}") != node(f"{lower}.{lpins[0]}"):
                            raise SpiceError(f"{e.id} / {lower}: 不是同一桥臂（上管的 {pins[1]} 须接下管的 "
                                             f"{lpins[0]}），不能按 average 模型仿真")
                        from .closed_loop import average_duty_node, average_leg, enable_node
                        lines.extend(average_leg(name, average_duty_node(loop, out, name), n(pins[0]), n(pins[1]),
                                                 node(f"{lower}.{lpins[1]}"), enable_node(loop, out)))
                    continue
                # a sampled controller's gates on a leg (complement) switch it; single switches may be contactors
                (gated if is_gate and not output.get("complement") else edged).append(e.id)
                if is_gate:
                    self_clocked = True
                else:
                    beats.append(period)
            elif held:
                ideal = (mapping["switch"]["model"] == "ideal_switch" if "switch" in mapping
                         else e.kind in ("nmos", "pmos"))
                prepare = ideal and not gate and continuous_contact(held, val["transition"])
                lines.extend(_state_lines(command, val, tr, e.id, prepare_contact=prepare))
                timed.append((e.id, _state_spacing(held, tr["stop"])))
            elif not external:
                lines.extend(_pwm_lines(command, val, tr, e.id))
                edged.append(e.id)
            else:
                edged.append(e.id)        # a gate driven from the circuit's own pulse source
                clocked = True
            if gate:
                reference = n(gate["reference"])
                if gate["mode"] == "internal" and not gate["source"]:
                    lines.append(f"Egate_{name} {n('g')} {reference} ctl_{command} 0 {gate['voltage']:.15g}")
                lines.append(f"Bgate_{name} ctl_{name} 0 V = 0.5*(1+tanh(({gate['polarity']}*v({n('g')},{reference})-{gate['threshold']:.15g})/{GATE_TRANSITION:g}))")
                if val["gate_capacitance"]:
                    lines.append(f"Cgate_{name} {n('g')} {reference} {s('gate_capacitance')} IC=0")
                if val["miller_capacitance"]:
                    other = n('c' if e.kind == 'igbt' else 'd')
                    if "switch" in mapping:
                        other = f"cd_{name}_channel"
                    elif e.kind == "igbt":
                        other = f"cd_{name}_c"
                    lines.append(f"Cmiller_{name} {n('g')} {other} {s('miller_capacitance')} IC=0")
            sr, sc = val["snubber_resistance"], val["snubber_capacitance"]
            if bool(sr) != bool(sc):
                raise SpiceError(f"{e.id}: snubber_resistance / snubber_capacitance 须同时 > 0，或同时为 0 禁用")
            if "switch" in mapping:
                from .model_mapping import switch_lines
                positive, negative = (n('c'), n('e')) if e.kind == "igbt" else (n('d'), n('s'))
                lines.extend(switch_lines(mapping["switch"], e, name, positive, negative, val, body,
                                          gate=n('g') if gate else None))
                a, b = negative, f"cd_{name}_channel"
            elif e.kind == "igbt":
                collector, emitter = f"cd_{name}_c", n('e')
                vce = f"v({collector},{emitter})"
                # Follow the authored finite gate edges under open- and closed-loop drive.
                on = f"min(max(v(ctl_{name}), 0), 1)"
                lines += [f"* {name}: forward-only channel; separate e-to-c diode; finite bidirectional leakage",
                          f"Vsense_{name} {n('c')} {collector} 0",
                          f"Bchannel_{name} {collector} {emitter} I = {vce}/{s('roff')} + "
                          f"{on}*max({vce}-{s('vce0')},0)/{s('ron')}"]
                a, b = emitter, collector
            elif gate or e.id in driven or continuous_contact(held, val.get("transition")):
                vds = f"v({n('d')},{n('s')})"
                # A solver iterate or delayed edge can undershoot zero. Keep
                # the normalized gate inside physical conductance bounds;
                # Ron/Roff can differ by eleven orders of magnitude.
                # Fourth power suppresses overlap of the two tanh gate tails during dead time.
                # A single PWM switch with a freewheel diode has no complementary gate; the
                # squared transfer preserves its switching edge and restart trajectory.
                single_pwm = output and not output["complement"] and output.get("modulation", "pwm") == "pwm"
                power = 2 if single_pwm and not gate else 4
                on = (contact_weight(name) if held and not gate
                      else f"pow(min(max(v(ctl_{name}), 0), 1), {power})")
                lines += [f"* {name}: conductance follows the {'closed-loop drive' if gate or e.id in driven else 'scheduled state'} (0..1) continuously",
                          f"Bsw_{name} {n('d')} {n('s')} I = {vds}*({1 / val['ron']:.15g}*({on}) + "
                          f"{1 / val['roff']:.15g}*(1 - ({on})))"]
                a, b = n('s'), n('d')
            else:
                lines += [f"{name} {n('d')} {n('s')} ctl_{name} 0 ms_{name}",
                          f".model ms_{name} SW(RON={s('ron')} ROFF={s('roff')} VT=0.5 VH=0)"]
                a, b = n('s'), n('d')
            if "switch" not in mapping and e.opts.get("diode", True) is not False:
                anode, cathode = (b, a) if e.kind == "pmos" else (a, b)
                lines += [f"Dbody_{name} {anode} {cathode} mbody_{name}",
                          f".model mbody_{name} D({body})"]
            if sr:
                # Keep the IGBT's zero-volt sensor outside every parallel
                # branch, so its terminal current includes the snubber too.
                lines += [f"Rsnub_{name} {b} cd_{name}_snub {sr:.15g}",
                          f"Csnub_{name} cd_{name}_snub {a} {sc:.15g} IC=0"]
            if val["output_capacitance"]:
                # linear Coss behind the sensor too, like the snubber
                cap = b
                if val["output_capacitance_esr"]:
                    cap = f"cd_{name}_coss"
                    lines.append(f"Rloss_{name} {b} {cap} {s('output_capacitance_esr')}")
                lines.append(f"Coss_{name} {cap} {a} {s('output_capacitance')} IC=0")
    if tr.get("node_capacitance", 0):
        lines.append("* Explicit numerical node capacitance; NOT device parasitics. Changes fast transients.")
        lines.extend(f"Cnum_{n} {n} 0 {tr['node_capacitance']:.15g}" for n in nodes.values() if n != "0")
    commands, vectors, columns, exprs = [], [], ["time_s"], {}
    diode_currents, current_feedback = [], {}
    control_nodes = loop.signals() if loop else {}
    for i, (probe, (label, kind, target)) in enumerate(zip(probes, channels)):
        if kind == "control":
            if probe["signal"] not in control_nodes:
                raise SpiceError(f"{label}: 控制器没有信号 {probe['signal']!r}；可选 {sorted(control_nodes)}"
                                 if loop else f"{label}: control 测量通道需要闭环控制器（closed_loop）")
            expr, unit = f"v({control_nodes[probe['signal']]})", "1"
        elif kind == "voltage":
            a, b = node(probe["positive"]), node(probe["negative"])
            expr = _voltage_vector(a, b)
            unit = "V"
        elif kind == "motor":
            quantity = probe["quantity"]
            expr = f"v(cd_{names[target.id]}_{quantity})"
            unit = pmsm.QUANTITIES[quantity]["unit"]
        elif kind in ("current", "drive"):
            e = target
            expr = f"i({names[e.id]})" if kind == "current" else f"v(ctl_{names[e.id]})"
            if loop and kind == "current" and e.id in {*loop.averaged, *(lo for lo, _ in loop.averaged.values())}:
                raise SpiceError(f"{label}: {e.id} 按闭环 average 模型仿真，没有单管电流；改测桥臂所接电感的电流")
            if kind == "current" and e.kind in ("igbt", "scr"):
                expr = f"i(Vsense_{names[e.id]})"
            if kind == "current" and e.id in terminal_probes:
                expr = f"i(Vmeasure_{names[e.id]})"
            if kind == "current" and e.kind == "D":
                expr = f"@{names[e.id].lower()}[id]"
                diode_currents.append(expr)
            if kind == "current" and e.kind == "R":
                # a resistor's own a-to-b current: no sensing source, so the solver sees the same circuit
                if mapping.get("R", {}).get("model") == "parasitic":
                    raise SpiceError(f"{label}: 全图 R 寄生模型下电阻支路含并联电容，不能直接测电阻电流；改用理想电阻或测串联的电感电流")
                expr = f"@{names[e.id].lower()}[i]"
                diode_currents.append(expr)
            if kind == "current" and e.kind in ("L", "D", "R") and e.id in sensed:
                current_feedback[label] = f"i(Vfeedback_{names[e.id]})"
            if e.kind == "transformer":
                accepted = (("primary", "upper", "lower") if "sct" in e.pins else ("primary", "secondary")) \
                    + tuple(w for w, *_ in windings(e) if w in EXTRA_WINDINGS)
                if probe["winding"] not in accepted:
                    raise SpiceError(f"{label}.winding 必须为 {accepted}")
                part = "p" if probe["winding"] == "primary" else probe["winding"]
                expr = f"i(V{part}_{names[e.id]})"
            unit = "A" if kind == "current" else "1"
        exprs[label] = expr
        vector = f"cd_probe_{i}"
        commands.append(f"let {vector} = 0*time + ({expr})")
        vectors.append(vector)
        columns.append(f"{label}_{unit}")
    first_pwm_cycles = {}
    if loop:
        from .closed_loop import lines as loop_lines
        feedback = {**exprs, **current_feedback}
        for label in sorted(feedback_probes):
            if "@" in feedback[label]:
                # a guard for any probe kind added later without a sensing source
                raise SpiceError(f"{label}: 控制器要读这个电流，但它在 ngspice 里只是仿真后才算的器件参数 "
                                 f"{feedback[label]}，不能进反馈方程；请改测串联电感或电压")
        try:
            lines += loop_lines(loop, feedback, driven, pwm_tr, native=native,
                                first_pwm_cycles=first_pwm_cycles)
        except ClosedLoopError as exc:
            raise SpiceError(str(exc)) from None
    sps_output = loop and any(cfg.get("modulation") == "sps" for cfg in loop.outputs.values())
    saved_vectors = []
    if not native and tr.get("gear_reltol") and not dvdt_limits and not sps_output:
        # Long switching transients can have millions of adaptive points. Store the
        # requested signals and sampled feedback, not every internal device node.
        vectors_to_keep = set(diode_currents)
        for expression in exprs.values():
            vectors_to_keep.update(re.findall(r"[vi]\([^)]+\)", expression))
        if loop and loop.digital:
            from .closed_loop import node as control_node
            vectors_to_keep.update(f"v({control_node(bid)})" for bid in loop.inputs)
            vectors_to_keep.add("v(cd_sample_tick)")
        saved_vectors = sorted(vectors_to_keep)
    elif diode_currents:
        # Save device currents before transient analysis, without adding a
        # sensing source or changing decks that have no diode current probes.
        saved_vectors = ["all", *dict.fromkeys(diode_currents)]
    capture_commands = []
    if capture is not None:
        # Declare adaptive measurements before scheduling digital breakpoints.
        # ngspice assigns a debug-condition ID to every saved vector.
        extra, capture_commands = capture(layout, names, node, loop)
        saved_vectors = saved_vectors or ["all"]
        if "all" in saved_vectors:
            extra = [v for v in extra if v.startswith("@")]
        saved_vectors = list(dict.fromkeys([*saved_vectors, *extra]))
    if saved_vectors:
        lines.append(".save " + " ".join(saved_vectors))
    # Inspect adaptive solver points BEFORE linearize; the user's output
    # sampling can miss fast blocking-voltage edges. Do not add visible probes.
    ratings_output = (["set wr_singlescale", "set wr_vecnames", "set numdgt=15",
                       *dvdt_commands, "wrdata thyristor_dvdt.dat " + " ".join(dvdt_vectors)]
                      if dvdt_limits else [])
    run_commands = ["run"]
    sps_timing = None
    from .long_run import LimitError, limits as run_limits, plan as run_plan
    try:
        limits = run_limits(tr)
        parts = [] if native else run_plan(tr, limits, loop.plan.ts if loop and loop.digital else None)
    except LimitError as exc:
        raise SpiceError(str(exc)) from None
    if loop and loop.digital and not native:
        from .digital_spice import commands as digital_commands, sample_clock
        # a run split into parts gets each part's own clock and script (long_run.py); this is the first
        span = parts[0].stop if len(parts) > 1 else tr["stop"]
        try:
            if tr.get("gear_reltol"):
                lines.extend(sample_clock(loop, span, limit=limits["max_control_samples"]))
            run_commands = digital_commands(loop, span, saved_vectors=len(saved_vectors),
                                           exact_knots=bool(tr.get("gear_reltol")),
                                           limit=limits["max_control_samples"])
        except ValueError as exc:
            raise SpiceError(str(exc)) from None
    if sps_output and not native:
        from .closed_loop import validate_sps, duty_node
        from .sps_spice import commands as sps_commands
        bid, cfg = next(iter(loop.outputs.items()))  # loop_lines checked single-group scope
        sps_timing = validate_sps(cfg, driven, tr)
        gates = ['ctl_' + driven[sw][0] for sw in cfg['switches'] + cfg['complement']]
        try:
            run_commands = sps_commands(sps_timing, duty_node(loop, bid), gates, tr['stop'],
                                        saved_vectors=len(saved_vectors))
        except ValueError as exc:
            raise SpiceError(str(exc)) from None
    given = tr.get("gear_reltol") or tr.get("reltol") or DEFAULT_RELTOL
    reltol = given
    # An averaged model (any PWM leg averaged) whose only edges are direct gate outputs keeps the table's value:
    # those are the contactors two_stage leaves switching (#416), they switch at events, not every period, and
    # the 12-05 supercap's averaged 42.5 s case (Q9/Q10 on the isolation latch) runs at its 2m and stops at the
    # 35.5 s input cut at 1m ("timestep too small", bcl_iic).  A gate output of a model with no averaged leg
    # (a digital controller computing its own gates) is a switching model and is capped.
    # A switch on a time table and a pulse source switch the model like a carrier does when the model has no
    # averaged leg and they change at all; with an averaged leg, when they change faster than EVENT_PERIODS
    # periods of its slowest leg (a 100 kHz table on a power switch), not when they are events.
    timed += [(i, _pulse_spacing(wave, i, tr["stop"])) for i, wave in pulsed]
    event_gap = EVENT_PERIODS * max(leg_periods) if leg_periods else 0.0
    timed = [i for i, gap in timed if gap > 0 and (gap < event_gap or not leg_periods)]
    switching = edged + timed + (gated if not leg_periods else [])
    if switching and not native and given > READ_RELTOL * (1 + 1e-9):
        # a switching model is read at READ_RELTOL at most, in every part of the run: the parts before the
        # reading set the state it starts from, and a false edge event there (a latch, a hysteresis flip) is
        # carried into it.  No way back to the table's value: a run that cannot go through at READ_RELTOL stops
        # with the usual remedies (smaller max_step, the stretch rerun from saved states), never a loose reading.
        reltol = READ_RELTOL
    options = (f".options method=gear maxord=2 itl4=100 chgtol=1e-13 trtol=15 reltol={reltol:.15g}"
               if tr.get("gear_reltol") else
               f".options reltol={reltol:.15g}" if tr.get("reltol") else DEFAULT_OPTION.rstrip())
    options += " abstol=" + (f"{tr['current_tolerance']:.15g}" if tr.get("current_tolerance") else DEFAULT_ABSTOL)
    options += " vntol=" + (f"{tr['voltage_tolerance']:.15g}" if tr.get("voltage_tolerance") else "1e-6")
    # transient.trtol is the reading's factor: a run in parts settles with ngspice's own and follows the edges
    # closely only from read_from on: the fine window or its last part, or the first event before that.  What an event
    # does (a load step, a surge) is read where it happens, not at the end of the record: at ngspice's own factor a
    # flyback's 0.1 us commutation read 262 V on a switch that sees 282 V (2026-12-30).
    plan_from = tr["fine_start"] if tr.get("fine_start") else parts[-1].start if len(parts) > 1 else 0.0
    if tr.get("trtol") and not plan_from:
        options = with_trtol(options, tr["trtol"])
    lines += junction_senses(lines, tr.get("voltage_tolerance") or 1e-6)
    if corners_meet(lines, tr["stop"]):
        options += f" minbreak={MIN_BREAK:g}"
    lines += [f".tran {tr['step']:.15g} {tr['stop']:.15g} 0 {tr['max_step']:.15g} uic",
              options, ".control", "set noaskquit",
              *run_commands, *ratings_output, *capture_commands, "linearize", *commands, "set wr_singlescale", "set wr_vecnames",
              "set numdgt=15", "wrdata waveforms.dat " + " ".join(vectors), "quit", ".endc", ".end"]
    fine = None
    if tr.get("fine_start") and not native:
        if sps_output or dvdt_limits:
            raise SpiceError("细步长分段续跑（fine_start）不支持 SPS 时序和晶闸管 dv/dt 检查："
                             "它们的状态不在电路里，无法从前段接上")
        fine = {"start": tr["fine_start"], "step": tr["fine_step"], "max_step": tr["fine_max_step"]}
    deck = Deck("" if native else "\n".join(lines) + "\n", columns, tr["step"], tr["stop"], loop.warnings if loop else [],
                dvdt_limits, {ref: node(ref) for ref in rep.nets}, names, loop if loop and loop.digital else None,
                dict(zip(columns[1:], exprs.values())), sps_timing, sine_cycle_ends)
    if loop:
        from .control.functions import TRIANGLE
        comparator_outputs = {name for st in loop.plan.steps if st.kind == "fn" and st.data["fn"] in TRIANGLE
                              for name in st.data["outs"]}
        deck.comparator_columns = tuple(i for i, probe in enumerate(probes, 1)
                                        if probe["kind"] == "control" and probe["signal"] in comparator_outputs)
    deck.fine = fine
    deck.first_pwm_cycles = first_pwm_cycles
    deck.resistor_held_sides = held_by_resistor
    deck.element_kinds = {e.id: e.kind for e in devices}
    deck.limits, deck.parts, deck.max_step = limits, parts, tr["max_step"]
    if plan_from and tr.get("trtol"):
        deck.read_trtol, deck.read_from, deck.read_from_plan = tr["trtol"], plan_from, plan_from
        clocks = [loop.plan.ts] if loop and loop.digital else []
        clocks += [1 / out["frequency_min"] for out in loop.outputs.values() if out.get("modulation") == "vco"] if loop else []
        first = first_event(lines, tr["stop"], beats + leg_periods, set(names.values()), clocks=clocks,
                            drawn_gates=clocked, self_clocked=self_clocked)
        if first is not None:
            tighten_from(deck, first)
        _say_settling(deck)
    if plecs_options is not None:
        # The native exporter uses these two fields for its own carrier timing checks.
        deck.step, deck.max_step = pwm_tr["step"], pwm_tr["max_step"]
    if skipped_esl:
        deck.notes.append(esl_note(skipped_esl, tr))
    for ref in floating:
        deck.notes.append(f"{FLOATING_INPUT_NOTE}{ref} 的 + 端没有接电容，断开期间这一点悬空，电压只由接在上面的开关和"
                          "二极管决定：断电期间这里的读数没有意义，开关模型还可能在这一点停下（步长过小）。"
                          "真实样机输入端都有电容：把它画进电路")
    deck.reltol, deck.reltol_given = reltol, given
    deck.switching = tuple(switching)
    if reltol != given:
        deck.notes.append(reltol_note(given, switching))
    own = float(idle_abstol(tr["trtol"])) if tr.get("trtol") else 0.0
    if (switching and not tr.get("current_tolerance") and 0 < tr.get("trtol", 0) < NGSPICE_TRTOL
            and own < USUAL_TIGHT_ABSTOL * 0.99):
        deck.notes.append(f"{ABSTOL_NOTE}trtol={tr['trtol']:g} 时是 {own * 1e9:.3g} nA。电流很小的时段（等待放行、断续）"
                          "会因此走得很慢，可能比 trtol=0.03 还慢；比预期慢时填 current_tolerance = "
                          f"{USUAL_TIGHT_ABSTOL:g}（trtol=0.03 时工具自己用的值），"
                          "开关沿附近的精度由相对容差决定，不受影响")
    return deck


def reltol_note(given: float, switching=()) -> str:
    by = "、".join(switching[:3]) + ("等" if len(switching) > 3 else "")
    return (f"{RELTOL_NOTE}{given:g} 松于开关模型允许的 {READ_RELTOL:g}，本次整段按 {READ_RELTOL:g} 运行"
            + (f"（开关动作来自 {by}）" if by else "") +
            "（容差放松时 ngspice 会在开关沿上接受没收敛的解，读出假的跌落和尖峰；放松容差换不来可用的读数）")


SETTLING_NOTE = "前段只求稳态："


def tighten_from(deck: Deck, t: float) -> None:
    """Follow the switching edges closely (transient.trtol) from ``t`` on at the latest: a run in parts gets a
    boundary at the output point before it, so that what lies before still settles at ngspice's own factor."""
    if not deck.read_trtol or t >= deck.read_from:
        return
    from . import long_run
    loop = deck.digital_loop
    deck.parts, deck.read_from = long_run.cut_before(deck.parts, max(0.0, t), loop.plan.ts if loop else None)
    if any(n.startswith(SETTLING_NOTE) for n in deck.notes):
        _say_settling(deck)


def settling_until(deck: Deck, engine: str | None = None) -> float:
    """The end of the stretch from t = 0 that runs at ngspice's own truncation-error factor although the table asks
    for a tighter one (0: none): its peaks read low, and a rerun at half the step does not show it."""
    if not 0 < deck.read_trtol < _own_trtol(deck.text) or old_engine(engine) is not None:
        return 0.0
    return deck.read_from


def _own_trtol(text: str) -> float:
    """The factor a deck runs at where the table's own is not used."""
    values = _trtol_values(text)
    return values[-1] if values else NGSPICE_TRTOL


def _say_settling(deck: Deck) -> None:
    deck.notes[:] = [n for n in deck.notes if not n.startswith(SETTLING_NOTE)]
    if 0 < deck.read_trtol < (own := _own_trtol(deck.text)) and deck.read_from:
        deck.notes.append(f"{SETTLING_NOTE}0～{deck.read_from:.9g} s 按截断误差系数 {own:g} 算（为了省时间），"
                          f"表里的 trtol={deck.read_trtol:g} 从 {deck.read_from:.9g} s 起用。前一段的开关沿跟得粗，"
                          "管压、尖峰、钳位电压和纹波会读低，步长减半也看不出来，不要拿来判；要读那一段，"
                          "把 fine_start 提前到它之前，或单独跑一个短工况")


def _state_spacing(points, stop: float) -> float:
    """Shortest time between two changes of a time table before stop; inf for one change, 0 for none."""
    changes = [t for t, _ in points[1:] if t < stop]
    if not changes:
        return 0.0
    return min((b - a for a, b in zip(changes, changes[1:])), default=math.inf)


def _pulse_spacing(wave: dict, label: str, stop: float) -> float:
    """Shortest time between two changes of a pulse source before stop, as _state_spacing: its shorter plateau
    once both have started before stop; inf for one change (the rise), 0 if it starts after stop."""
    v = {k: number(wave.get(k, 0), f"{label}.wave.{k}") for k in ("delay", "rise", "fall", "width", "period")}
    if v["delay"] >= stop:
        return 0.0
    high = v["rise"] + v["width"]
    if v["delay"] + high >= stop:
        return math.inf
    if v["delay"] + v["period"] >= stop:
        return max(high, 0.0)
    return max(min(high, v["period"] - high), 0.0)


class Schedule(NamedTuple):
    """What one independent source of a deck does at stated times."""
    name: str
    pulses: bool          # written as a pulse train
    first: float          # its first move after t = 0; inf: none before the stop
    start: float          # where its pattern begins
    period: float         # of the pattern, when it keeps one until the stop; 0: it keeps none
    moves: int            # how often it moves before the stop


EVEN = 0.01               # of a period: how far the moves of a time table may stand off an even beat


def _scheduled(lines: list[str]) -> list[tuple[str, str, list[float]]]:
    """(name, PWL / PULSE / SIN, numbers) of every independent source of a deck that changes at stated times."""
    joined: list[str] = []
    for line in lines:
        for raw in line.split("\n"):
            if raw.startswith("+") and joined:
                joined[-1] += " " + raw[1:]
            else:
                joined.append(raw)
    out = []
    for line in joined:
        if line[:1] in "VvIi" and (found := re.search(r"(?i)\b(PWL|PULSE|SIN)\s*\(([^)]*)\)", line)):
            try:
                out.append((line.split()[0], found[1].upper(), [float(x) for x in found[2].split()]))
            except ValueError:
                pass
    return out


def _schedule(name: str, kind: str, v: list[float], stop: float) -> Schedule:
    never = Schedule(name, kind == "PULSE", math.inf, 0.0, 0.0, 0)
    if kind == "SIN":                     # runs from t = 0, or is switched on at its delay
        return never._replace(first=v[3], start=v[3]) if len(v) > 3 and 0 < v[3] < stop else never
    if kind == "PULSE":
        if len(v) != 7:                   # not one of ours: an event wherever it begins
            return never._replace(first=v[2] if len(v) > 2 else 0.0)
        _, _, start, rise, _, width, period = v
        first = start if start > 0 else rise + width        # up from t = 0 on: its first change is the fall
        if first >= stop or period <= 0:
            return never
        begun, into = divmod(stop - start, period)
        return Schedule(name, True, first, start, period, 2 * int(begun) + (into > 0) + (into > rise + width))
    corners = list(zip(v[::2], v[1::2]))
    at, way = [], 0                       # (when, from, to) of every move: a rise or a fall, however many corners it has
    for (t, y), (after, to) in zip(corners, corners[1:]):
        turn = (to > y) - (to < y)
        if turn and turn == way:
            at[-1] = (*at[-1][:2], to)
        elif turn:
            at.append((t, y, to))
        way = turn
    at = [move for move in at if 0 < move[0] < stop]        # one that begins at t = 0 is the start itself
    if not at:
        return never
    cycles, period = (len(at) - 1) // 2, 0.0
    if cycles:
        beat = (at[2 * cycles][0] - at[0][0]) / cycles
        even = all(abs(t - at[k % 2][0] - k // 2 * beat) <= EVEN * beat
                   and abs(a - at[k % 2][1]) + abs(b - at[k % 2][2]) <= EVEN * abs(b - a) for k, (t, a, b) in enumerate(at))
        period = beat if even and stop - at[-1][0] <= beat * (1 + EVEN) else 0.0
    return Schedule(name, False, at[0][0], at[0][0], period, len(at))


def first_event(lines: list[str], stop: float, driven: list[float], own=frozenset(), *, clocks: list[float] = (),
                drawn_gates: bool = False, self_clocked: bool = False) -> float | None:
    """The first instant at which something happens that is not known to be the converter's own beat or its start; None:
    nothing does.  transient.trtol holds from there on (tighten_from).

    Read off the deck, source by source, so that a supply's ripple and the contact that cuts the same supply are two
    things, and one the tool did not think of is an event.  An event taken too early costs time; one that is missed lies
    in the stretch no verdict is given on, and the user has to run again (three reviews of #565 found one more each).

    No event is a train that begins with the converter (within its own first period, one more of the converter's allowed:
    templates hold their gates for a period), keeps its pattern until the stop, moves EVENT_PERIODS times or more, and does
    so at the converter's rate.  That is the fastest period stated: ``driven`` (the legs of a controller), a switch on its
    own PWM, a pulse source at a drawn gate (``drawn_gates``).  A switch on its own PWM may be up to EVENT_PERIODS times
    slower (another stage); a source, a contact or a time table repeats at half to twice the period: a load chopped at 1 kHz
    on a 50 kHz converter is a load step every time.  Beside a controller that computes its own gates (``self_clocked``) a
    switch on its own PWM may as well chop the load and states nothing.  Of a controller's own sources (names not in ``own``)
    the clocks and carriers run from the start, and the gates are released within two of its periods (``clocks``: its
    sampling, the slowest of an oscillator); a selector or a reset pressed is an event.  What moves from t = 0 on, a
    reference that rises or a phase that is ramped, belongs to the start."""
    found = {s.name: s for s in (_schedule(*source, stop) for source in _scheduled(lines))}
    for name in [n for n in found if n.startswith("Vsteady_")]:      # one PWM in two sources: the ramp's edges, then a train
        steady, gate = found.pop(name), "Vctl_" + name.removeprefix("Vsteady_")
        found[gate] = steady._replace(name=gate, first=found[gate].first, start=found[gate].first)
    pwm = {n for n, s in found.items() if s.pulses and n.startswith("Vctl_")}
    trains = {n: s.period for n, s in found.items()
              if s.period and s.start <= 2 * s.period * (1 + 1e-9) and s.moves >= EVENT_PERIODS}
    stated = [*driven]
    if drawn_gates:
        stated += [t for n, t in trains.items() if n in own and found[n].pulses and n[0] in "Vv"]
    if stated or not self_clocked:
        stated += [t for n, t in trains.items() if n in pwm]
    beat, events = min(stated, default=0.0), []
    for name, s in found.items():
        if name not in own and name.startswith("Vcd_"):              # the first sample, the gates' release
            known = name == "Vcd_sample_tick" or s.first <= 2 * max([*driven, *clocks], default=0.0) * (1 + 1e-9)
        elif name not in own and name.startswith(("Vcar_", "Vcl_")):  # carriers, clocks; not a key, not a set-point's step
            known = s.pulses and s.start <= 2 * s.period * (1 + 1e-9)
        else:
            fast, slow = (0.0, EVENT_PERIODS * beat) if name in pwm else (beat / 2, 2 * beat)
            known = (name in trains and fast * (1 - 1e-9) <= s.period <= slow * (1 + 1e-9)
                     and s.start <= (s.period + beat) * (1 + 1e-9))
        if not known and s.first < stop:
            events.append(s.first)
    return min(events, default=None)


# An ESL rings with the numerical node capacitance at 2*pi*sqrt(L*Cnum) (8 nH, 500 pF: 12.6 ns).
# ngspice has to follow that undamped ringing after every switching edge, which made a 0.65 s
# PFC + inverter run take about a day; a step that cannot place this many points per ring
# cannot show the ringing anyway, so the ESL is left out and the result says so.
ESL_POINTS_PER_RING = 10


def _finest_step(tr: dict) -> float:
    return min(x for x in (tr.get("max_step") or tr["step"], tr.get("fine_max_step") or math.inf))


def unresolved_esl(esl: float, tr: dict) -> bool:
    """True when the capacitor's ESL only rings with numerical node capacitance faster than the step resolves."""
    cnum = tr.get("node_capacitance", 0)
    if not cnum or esl <= 0:
        return False
    return 2 * math.pi * math.sqrt(esl * cnum) < ESL_POINTS_PER_RING * _finest_step(tr)


def esl_note(skipped: list[str], tr: dict) -> str:
    cnum = tr["node_capacitance"]
    return (f"未计入电容 ESL（{'、'.join(skipped)}）：它与数值稳定电容 {cnum:.3g} F 的谐振周期比最大步长的 "
            f"{ESL_POINTS_PER_RING} 倍还短，这个步长看不到 ESL 振荡，只会让 ngspice 跟着振荡走极小步。"
            "要看 ESL 引起的尖峰，把 max_step（或 fine_max_step）减到谐振周期的 1/10 以下")


def executable(value=None) -> str | None:
    requested = value or os.environ.get("CIRCUIT_DRAWER_NGSPICE")
    return find_tool("ngspice", requested)


MIN_NGSPICE = 47  # the release this program is verified with; 42 cannot write const. vectors


def _version_hint(log: str) -> str:
    """Name an old ngspice once a run has failed, instead of leaving a cryptic log."""
    found = re.search(r"ngspice-(\d+)", log)
    if not found or int(found[1]) >= MIN_NGSPICE:
        return ""
    return (f"\n提示：当前使用的是 ngspice-{found[1]}，本程序按 ngspice {MIN_NGSPICE} 及以上验证。"
            f"旧版不支持数字控制等功能（Ubuntu 软件源自带的 42 就会这样失败）。"
            f"请安装 {MIN_NGSPICE} 或更新版本，并在启动器里或用环境变量 CIRCUIT_DRAWER_NGSPICE 指定它的路径。")


STOPPED = re.compile(r"(?i)timestep too small;\s*time\s*=\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)\b([^\r\n]*)")
STOP_LOOKBACK_S = 1e-3    # where_stopped lists every probe this long before the stop and at the last record


def where_stopped(deck: Deck, log: str, stage: Path | None = None, start: float = 0.0) -> str:
    """Where ngspice gave up, said on the drawing: the time on the run's own axis (``start``: where
    this deck begins on it), the drawn part behind the instance or node ngspice names, and the
    probes one STOP_LOOKBACK_S and one record step before it.

    12-07 supercap trial run, charge case A: ngspice named "B-instance bcl_busfbf__0x0" at 0.587 s
    and the hint pointed at capacitor ESL; the run's own probes showed the bus at 4.8 V with the
    input path switched off long before, which is what the outside model needed to see."""
    found = STOPPED.search(log)
    if not found:
        return ""
    local = float(found[1])
    text = f"\n停在哪里：{start + local:.9g} s"
    if detail := re.search(r"trouble with (.+)", found[2], re.I):
        cause = detail[1].strip()
        text += f"，ngspice 报 {cause}"
        if part := _drawn_part(deck, cause):
            text += f"，即{part}"
    return text + "。" + (_probes_before(deck, stage / "waveforms.dat", local, start) if stage else "")


def stop_report(exc) -> dict:
    """What a table row keeps whole of a run that stopped on "timestep too small" (its error is one
    line, spice.brief): where it stopped (where_stopped) and what its part was run with (long_run.tried_steps)."""
    text, out = str(exc), {}
    for key, pattern in (("where", r"(?m)^停在哪里：.*$"), ("tried", r"(?m)^第 \d+ 段（.*重跑了.*$")):
        if found := re.search(pattern, text):
            out[key] = found[0].strip()
    return out


def _drawn_part(deck: Deck, cause: str) -> str:
    """The drawing's name for an ngspice instance or node: a switch's body diode (an averaged leg's
    upper or lower one), a controller block, a drawn element, with the pins on its terminals."""
    by_name = {name.lower(): ref for ref, name in deck.element_names.items()}
    node = re.fullmatch(r'node "([^"]+)"', cause)
    if node:
        low = node[1].lower()
        if low.startswith(JUNCTION_NODE):
            cause, node = f"D-instance {low[len(JUNCTION_NODE):]}", None   # a diode's junction (junction_senses)
        elif low.startswith(("bjn_", "ejn_")) and low.endswith("#branch"):
            cause, node = f"D-instance {low[4:-len('#branch')]}", None     # a diode's junction sense branch
    if node:
        pins = _pins_on(deck, node[1])
        return f"节点 {node[1]}" + (f"（{pins}）" if pins else "")
    instance = re.search(r"-instance (\S+)", cause)
    if not instance:
        return ""
    name = instance[1].lower()
    if name.startswith(("bjn_", "ejn_")):
        name = name[4:]                                    # a diode's junction sense (junction_senses)
    line = next((row.split() for row in deck.text.splitlines()
                 if row.split()[:1] and row.split()[0].lower() == name), [])
    nets = [net for net in line[1:3] if net != "0"]
    on = "；".join(f"{net}：{pins}" for net in nets if (pins := _pins_on(deck, net)))
    body = re.fullmatch(r"d(lo|hi|body)_(\w+)", name)
    if body and body[2] in by_name:
        what = (f"{by_name[body[2]]} 的体二极管" if body[1] == "body" else
                f"{by_name[body[2]]} 所在桥臂（平均模型）{'下' if body[1] == 'lo' else '上'}管的体二极管")
    elif name.startswith("bcl_"):
        block = name[4:].split("__")[0]
        what = f"控制器里 {block} 的行为源（closed_loop 的方块或保护）"
    elif name in by_name or name.rpartition("_")[2] in by_name:
        what = f"元件 {by_name.get(name) or by_name[name.rpartition('_')[2]]}"
    else:
        return ""
    return what + (f"，接在 {on}" if on else "")


def _pins_on(deck: Deck, net: str, limit: int = 6) -> str:
    pins = sorted(ref for ref, node in deck.pin_nodes.items() if node.lower() == net.lower())
    return "、".join(pins[:limit]) + ("等" if len(pins) > limit else "")


def _probes_before(deck: Deck, raw: Path, local: float, start: float) -> str:
    """Every probe one STOP_LOOKBACK_S before the stop and at the last record step before it, the
    ones that moved most first (a state that went wrong long before, like the 12-07 bus at 4.8 V,
    shows by its value).  linearize fills the whole grid even after an aborted run: rows
    past the stop are left out."""
    try:
        with raw.open(encoding="ascii") as source:
            next(source, None)
            first = last = None
            for line in source:
                values = line.split()
                if len(values) != len(deck.columns):
                    return ""
                if float(values[0]) > local:
                    break
                if first is None:
                    first = values
                last = values
            if last is first:
                return ""
            last = list(map(float, last))
            cutoff = last[0] - STOP_LOOKBACK_S
            source.seek(0)
            next(source, None)
            for line in source:
                values = line.split()
                if float(values[0]) > cutoff:
                    break
                first = values
            first = list(map(float, first))
    except (OSError, ValueError):
        return ""
    moved = sorted(range(1, len(last)), key=lambda k: -abs(last[k] - first[k]) / max(abs(first[k]), abs(last[k]), 1e-12))
    shown = "、".join(f"{deck.columns[k]} {first[k]:.4g} → {last[k]:.4g}" for k in moved)
    return f"停下前的探头读数（{start + first[0]:.6g} s → {start + last[0]:.6g} s，变化大的在前）：{shown}。"


def _convergence_hint(deck: Deck, log: str) -> str:
    """Point at the documented startup checks; never change the deck itself."""
    if not re.search(r"(?i)timestep too small", log):
        held = _resistor_held_hint(deck) if re.search(r"(?i)singular matrix", log) else ""
        return "\n提示：" + held.lstrip("。") if held else ""
    text = "\n提示：积分步长过小通常来自浮空节点或开关不连续。先核对初始条件、电源上升沿和 PWM 启动延迟"
    if getattr(deck, "reltol_given", 0) > getattr(deck, "reltol", 0) > 0:
        text += (f"。表里的相对容差 {deck.reltol_given:g} 已按开关模型的上限收紧到 {deck.reltol:g}，"
                 "不要再把它放松：放松后跑得通，读数却会有假的跌落和尖峰")
    if DEFAULT_OPTION in deck.text and (deck.digital_loop or deck.dv_dt_limits or deck.sps_timing):
        # long_run.may_loosen: nothing is loosened on its own in these
        text += ("。表里没有填相对容差，按默认的 1e-5 算；这类仿真（数字控制、移相时序、晶闸管 dv/dt 检查）不会自动放宽，"
                 "可以在 transient.reltol 填 100u 再试，并用更小的 max_step 核对读数")
    if "MOS(LEVEL=1 " in deck.text:
        text += ("。检测到 LEVEL=1 MOSFET，请在“仿真 → SPICE 仿真…”的对应开关参数中，"
                 "核对“输出电容 Coss / Coes”（output_capacitance），按实际器件在工作电压下的参数填写并比较波形；"
                 "线性 Coss 会改变换流过程，演示值见 examples/spice/buck_level1.json")
    if "Cnum_" not in deck.text:
        if re.search(r"(?m)^Lesl_", deck.text):
            text += ("。电路里填了电容等效串联电感 ESL（series_inductance），却没有数值稳定电容：开关换流的瞬间 ESL "
                     "里的电流没有去处，是这类中断最常见的原因。先在瞬态设置填数值稳定电容 node_capacitance"
                     "（如 330p），或先把 ESL 设为 0 对比")
        else:
            text += "；也可在瞬态设置中填写数值稳定电容（如 100p–1n），并比较不同取值下关注的指标是否一致"
    stars = capacitor_star_points(deck.text)
    if stars:
        pins = {node: sorted(re.findall(rf'(?m)^\* pin "([^"]+)" -> {re.escape(node)}$', deck.text)) for node in stars}
        text += ("。电路里有只接电容的星点（" + "；".join("、".join(pins[n][:3]) or n for n in stars) + "）：它没有直流通路，"
                 "共模电压突变时最容易在这里中断。若它是三相滤波电容悬空的中点，在其中一个电容的仿真参数里填 "
                 "reference_a 或 reference_b（接中点那一端，如 1e6 Ω）给它一个数值参考；它只流零序电流，"
                 "线电压不受影响。电容 DAC 等靠电荷工作的电路不要加")
    raw = _unfiltered_jumping_inputs(deck)
    if raw and re.search(r"(?m)^Bctl_\w+ .*tanh\(", deck.text):
        text += ("。这是闭环开关模型，控制器直接读取没有滤波的电压测量（" + "、".join(raw[:6]) + "）：换流瞬间被测节点的"
                 "电压突变会经比例环节当即送回 PWM，积分步长越小越容易在开关沿上解不出来。给这些输入加测量滤波，"
                 "例如 closed_loop.inputs 里写 {\"probe\": \"v_dc\", \"filter\": 2.5e-5}（秒，约一个开关周期），"
                 "开关电流直接流入的母线电压最要紧")
    return text + _resistor_held_hint(deck) + _bare_node_hint(deck, log) + "。详见使用说明书 SPICE 仿真一章的收敛建议。"


HELD_CAPACITANCE = 1e-6     # F: a capacitor this large drawn right across a measurement holds it through a commutation


def _unfiltered_jumping_inputs(deck: Deck) -> list[str]:
    """Controller inputs that read a voltage probe without a filter, and whose voltage can jump.

    A voltage across an ideal voltage source or straight across a capacitor of HELD_CAPACITANCE
    or more (no ESR in between) does not move at a commutation, so filtering it cannot help: the
    12-10 single-phase PFC + three-phase inverter listed its source voltage and the three filter
    capacitor voltages here, an outside model added filters, Coss and numerical capacitors in
    turn, and the run still stopped (the cause was in the generated carrier and start delay)."""
    lines = [line.split() for line in deck.text.split(".control")[0].splitlines()
             if line.strip() and not line.startswith(("*", ".", "+"))]
    same = {}                                        # nodes tied by a 0 V current sensor
    find = lambda n: n if same.get(n, n) == n else find(same[n])
    for tok in lines:
        if tok[0][0].upper() == "V" and len(tok) == 4 and tok[3] == "0":
            same[find(tok[1].lower())] = find(tok[2].lower())
    held = set()
    for tok in lines:
        letter = tok[0][0].upper()
        if len(tok) >= 4 and (letter == "V" or (letter == "C" and not tok[0].startswith("Cnum_")
                                                and _capacitance(deck, tok[0]) >= HELD_CAPACITANCE)):
            held.add(frozenset((find(tok[1].lower()), find(tok[2].lower()))))
    out = []
    for name, expr in re.findall(r"(?m)^Bcl_(\w+) cl_\1 0 V = (v\((?!cl_).*)$", deck.text):
        if re.search(r"__m\d?$", name):               # "__m" feeds a measurement filter
            continue
        pair = (re.fullmatch(r"v\((\w+)\)(?: - (?:v\((\w+)\)|0))?", expr.strip())
                or re.fullmatch(r"v\((\w+), *(\w+)\)", expr.strip()))
        if pair and frozenset((find(pair[1].lower()), find((pair[2] or "0").lower()))) in held:
            continue
        out.append(name)
    return out


def _bare_node_hint(deck: Deck, log: str) -> str:
    """Name the parts on the node ngspice gave up on when none of them holds charge there.

    A bridge midpoint (two switches and a series resonant capacitor) or a rectifier's input
    has only switches, diodes, resistors and inductors when no Coss, snubber or junction
    capacitance is modelled: at a commutation its voltage has nothing to slow it.  ngspice
    names either the node or a device instance (a body diode, a rectifier diode); for an
    instance both its terminals are looked at.
    """
    if "Cnum_" in deck.text:
        return ""
    found = re.search(r'trouble with node "([^"]+)"', log)
    junction_node = found and (
        found[1].lower().startswith(JUNCTION_NODE)
        or (found[1].lower().startswith(("bjn_", "ejn_")) and found[1].lower().endswith("#branch"))
    )
    if found and not junction_node:
        nets = [found[1]]
    else:
        found = (re.search(rf'trouble with node "{JUNCTION_NODE}([^"]+)"', log, re.I)
                 or re.search(r'trouble with node "(?:bjn_|ejn_)([^"]+)#branch"', log, re.I)
                 or re.search(r"trouble with \S+-instance (\S+)", log))
        target = found[1].lower() if found else ""
        if target.startswith(("bjn_", "ejn_")):
            target = target[4:]
        line = target and next((line for line in deck.text.splitlines()
                                if line.split()[:1] and line.split()[0].lower() == target), None)
        if not line:
            return ""
        # a terminal behind a 0 V current sensor (an IGBT's collector) is the sensor's outer node
        sensed = {m[2]: m[1] for m in re.finditer(r"(?m)^V\w+ (\S+) (cd_\S+) 0$", deck.text)}
        nets = [sensed.get(net, net) for net in line.split()[1:3]]
    bare = [(net, pins) for net in nets if (pins := _pins_without_buffer(deck, net))]
    if not bare:
        return ""
    where = "；".join(f"{net}（{'、'.join(pins[:6])}）" for net, pins in bare)
    return (f"。ngspice 停在节点 {where}，这个节点上没有能缓冲换流的电容（开关自身的 Coss、吸收电容、跨在开关或二极管两端的电容、"
            "接地或接母线的电容；串联谐振电容不算），开关或二极管换流时电压无处缓冲。"
            "若它是桥臂中点，给这些开关按器件手册填输出电容 Coss（output_capacitance，可带 output_capacitance_esr）"
            "或吸收 RC（snubber_resistance / snubber_capacitance）；若是整流管节点，在二极管两端并上手册里的结电容。"
            "数值稳定电容也能让它跑通，但它在理想电源节点上会让 0 时刻的电源电流出现很大的假尖峰，读启动冲击电流时要排除")


SWITCH_TERMINALS = {"nmos": ("d", "s"), "pmos": ("d", "s"), "igbt": ("c", "e"), "scr": ("a", "b"), "D": ("a", "b")}


def _pins_without_buffer(deck: Deck, net: str) -> list[str]:
    """The pins on a node, when nothing there buffers a commutation; [] when something does.

    Buffering: a switch's own Coss or snubber; a capacitor from the node to ground, to a
    source's or a bulk capacitor's node (10 uF or more), or across a switch or diode on the
    node (a drawn junction capacitance or snubber).  A capacitor from the node to anything
    else (a series resonant capacitor to the coil) does not.
    """
    net = net.lower()
    on = lambda ref: deck.pin_nodes.get(ref, "").lower()
    pins = sorted(ref for ref, node in deck.pin_nodes.items() if node.lower() == net)
    if not pins:
        return []
    element = lambda ref: ref.split(".")[0]
    kind = lambda ref: deck.element_kinds.get(element(ref), "")
    name = lambda ref: deck.element_names.get(element(ref), "")
    switched = [ref for ref in pins if ref.rsplit(".", 1)[1] in SWITCH_TERMINALS.get(kind(ref), ())]
    if not switched:
        return []                                  # not a commutating node
    if any(re.search(rf"(?m)^(Coss|Csnub)_{re.escape(name(ref))} ", deck.text) for ref in switched):
        return []
    partners = {on(f"{element(ref)}.{other}") for ref in switched for other in SWITCH_TERMINALS[kind(ref)]}
    rails = {"0"} | {on(ref) for ref in deck.pin_nodes if kind(ref) in VOLTAGE_SOURCES}
    for ref in deck.pin_nodes:
        if kind(ref) == "C" and _capacitance(deck, name(ref)) >= 10e-6:
            rails.add(on(ref))
    if net in rails:
        return []                                  # ground, a source or a bulk capacitor holds it
    for ref in pins:
        if kind(ref) == "C":
            other = on(f"{element(ref)}.{'b' if ref.endswith('.a') else 'a'}")
            if other in rails or other in partners:
                return []
    return pins


def buffered(deck: Deck) -> tuple[str, list[str]]:
    """The deck's text with BUFFER_BRANCH across as many switches and diodes as it takes for the two ends of every
    one to be tied together by something that holds a voltage, and the drawn ids of those that got one; the text as
    it is and no id when none is needed (or a node capacitance was asked for: every node has one then).

    Tied: through voltage sources, capacitors (a drawn one, a switch's Coss or snubber) and resistors no larger than
    the branch's own, one after the other.  A leg's midpoint gets one branch; so does the grid between two legs'
    midpoints, whose source holds its two ends to each other but to nothing else; a series resonant capacitor into a
    winding ties nothing.  The branch is no part of the circuit: a run's saved state, its readings and the exports
    do not know it."""
    at = re.search(r"(?im)^\.tran ", deck.text)
    if at is None or "Cnum_" in deck.text:
        return deck.text, []
    farad, ohm = BUFFER_BRANCH
    tied: dict[str, str] = {}

    def root(node):
        while node in tied:
            node = tied[node]
        return node

    def tie(a, b):
        if root(a) != root(b):
            tied[root(a)] = root(b)

    pins: dict[str, dict[str, str]] = {}
    for ref, node in deck.pin_nodes.items():
        element, pin = ref.rsplit(".", 1)
        pins.setdefault(element, {})[pin] = node
    devices = []
    for element, nodes in pins.items():
        kind, name = deck.element_kinds.get(element, ""), deck.element_names.get(element, "")
        ends = [nodes[p] for p in SWITCH_TERMINALS.get(kind, ("a", "b")) if p in nodes]
        if len(ends) != 2 or not name:
            continue
        if kind in SWITCH_TERMINALS:
            devices.append((element, name, *ends))
            if re.search(rf"(?m)^(Coss|Csnub)_{re.escape(name)} ", deck.text):
                tie(*ends)
        elif (kind in VOLTAGE_SOURCES or (kind == "C" and _capacitance(deck, name) > 0)
              or (kind == "R" and _resistance(deck, name) <= ohm)):
            tie(*ends)
    lines, given = [], []
    for element, name, a, b in devices:
        if root(a) != root(b):
            tie(a, b)
            lines += [f"Rbuf_{name} {a} cd_buf_{name} {ohm:.15g}", f"Cbuf_{name} cd_buf_{name} {b} {farad:.15g} IC=0"]
            given.append(element)
    if not lines:
        return deck.text, []
    lines.insert(0, "* Numerical buffer of commutating nodes without capacitance; NOT parts of the circuit.")
    return deck.text[:at.start()] + "\n".join(lines) + "\n" + deck.text[at.start():], given


def _capacitance(deck: Deck, name: str) -> float:
    found = re.search(rf"(?m)^{re.escape(name)} \S+ \S+ (\S+)", deck.text)
    return _nonzero(found[1]) if found else 0.0


def _resistance(deck: Deck, name: str) -> float:
    found = re.search(rf"(?m)^{re.escape(name)} \S+ \S+ (\S+)", deck.text)
    return _nonzero(found[1]) if found else math.inf


def _resistor_held_hint(deck: Deck) -> str:
    if not deck.resistor_held_sides:
        return ""
    names = "、".join(deck.resistor_held_sides[:4])
    return (f"。变压器 {names} 的隔离一侧只靠 1 GΩ 以上的参考电阻和数值稳定电容定电位；这一侧挂着超级电容、"
            "机械等效的惯量电容等大电容时，小步长下电位超出求解精度，常报 singular matrix 或步长过小。"
            "把瞬态设置的数值稳定电容 node_capacitance 设为 0 再试：这时程序把这一侧用 0 V 连线接地（不流电流），"
            "桥臂中点改填开关的输出电容 Coss（output_capacitance）或吸收 RC 来稳定换流")


def _run_library(deck: Deck, engine: str, stage: Path, timeout, should_stop):
    """A sampled controller's deck through the ngspice shared library: (finished run or None, seconds it took).

    None means the executable has to run the deck; the seconds are 0 when the library was not tried.

    The solver and the commands it is given are the same; only the controller's arithmetic between two
    samples is done outside ngspice's script interpreter (see ngspice_library).  Whatever the library
    run does not finish cleanly is run again by the executable, so every error message is ngspice's own.
    """
    from . import ngspice_library
    if not deck.digital_loop:
        return None, 0.0
    try:
        path = ngspice_library.library(engine)
    except FileNotFoundError as exc:
        raise SpiceError(str(exc)) from None
    if path is None:
        return None, 0.0
    before = {item.name for item in stage.iterdir()}
    began = time.monotonic()
    proc = _run_process(ngspice_library.command(path), stage, timeout, should_stop, engine=engine)
    spent = time.monotonic() - began
    log = proc.stdout.decode("utf-8", errors="replace")
    if ngspice_library.finished(log):
        return proc, spent
    if not any(n.startswith(LIBRARY_NOTE) for n in deck.notes):       # the parts of one run share the notes
        deck.notes.append(f"{LIBRARY_NOTE}用 ngspice 动态库跑没有正常结束，已改用 ngspice 程序按同一网表、同一设置从头重跑"
                          "（失败日志在 simulation.library.log）")
    for item in stage.iterdir():
        if item.name not in before and item.is_file():
            item.unlink()               # cd_state.txt is appended to: the executable starts from a clean folder
    (stage / "simulation.library.log").write_text(log, encoding="utf-8")
    return None, spent


def tran_span(text: str) -> tuple[float, float] | None:
    """(start, stop) of the deck's (first) transient, None for a deck without one."""
    found = re.search(r"(?im)^\s*\.?tran\s+([^\s*;]+)\s+([^\s*;]+)(?:\s+([^\s*;]+))?", text)
    if not found:
        return None
    try:
        stop = number(found[2], ".tran stop")
        start = number(found[3], ".tran start") if found[3] and found[3].lower() != "uic" else 0.0
    except (SpiceError, ValueError):
        return None
    return (start, stop) if stop > start else None


class _Output:
    """ngspice's output, read as it comes (a thread), and what it says about the transient's progress.

    ``span``: (start, stop) of the deck's transient (tran_span); None keeps no watch (the shared-library
    worker prints no progress).  The pace is measured from the first time ngspice prints, not from the
    start: a slow operating point or a long set-up before it is not a stall, and a deck that saves from
    a later time (``.tran step stop tstart``) still runs, and prints, from 0 (12-11 review)."""

    def __init__(self, stream, span: tuple[float, float] | None):
        import threading
        self._chunks: list[bytes] = []
        self._tail = b""
        self._lock = threading.Lock()         # the reading thread and stalled() share what follows
        self.span = span
        self.value: float | None = None       # the last simulated time ngspice printed
        self.mark: tuple[float, float] | None = None   # (when, time) the pace is measured from
        self.analysing = True                 # False after "No. of Data Rows": between analyses
        self.pace = 0.0                       # simulated seconds per second over the last look
        self._thread = threading.Thread(target=self._read, args=(stream,), daemon=True)
        self._thread.start()

    def _read(self, stream) -> None:
        try:
            while chunk := (stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)):
                self._chunks.append(chunk)
                text = self._tail + chunk
                self._tail = text[-80:]
                last = None
                for found in _REFERENCE.finditer(text):
                    last = found
                done = [m.start() for m in _ANALYSIS_DONE.finditer(text)]
                with self._lock:
                    if last is not None and not (done and done[-1] > last.start()):
                        value = float(last[1])
                        if self.value is None or not self.analysing or value < self.value:
                            # the first time printed, or a new analysis (another run in the same deck):
                            # the pace is measured from here
                            self.mark = (time.monotonic(), value)
                        self.value, self.analysing = value, True
                    elif done:
                        self.analysing = False
        except (OSError, ValueError):
            pass                              # the pipe closed under us: the process is gone

    def stalled(self, window: float = None) -> float | None:
        """The simulated time ngspice is stuck at, when over the last ``window`` seconds (STALL_S) it did not
        move or its pace leaves the rest of the transient more than STALL_HORIZON_S; else None.  Nothing
        is timed before the first time printed, nor between analyses."""
        window = STALL_S if window is None else window
        with self._lock:
            if self.span is None or not self.analysing or self.mark is None:
                return None
            now = time.monotonic()
            when, before = self.mark
            if now - when < window:
                return None
            current = self.value
            self.pace = max(current - before, 0.0) / (now - when)
            self.mark = (now, current)
            rest = self.span[1] - current
            if self.pace <= 0 or rest / self.pace > STALL_HORIZON_S:
                return current
            return None

    def output(self, timeout: float | None = None) -> bytes:
        """Everything read; waits for the reading thread (at most ``timeout`` seconds)."""
        self._thread.join(timeout)
        return b"".join(self._chunks)


def _watched_span(args, cwd) -> tuple[float, float] | None:
    """The transient an ngspice executable runs in batch mode (``-b deck``), watched for progress; None for
    anything else (the shared-library worker prints no progress)."""
    if "-b" not in args[1:-1]:
        return None
    try:
        return tran_span((Path(cwd) / args[-1]).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


def _run_process(args, cwd, timeout, should_stop=None, *, engine=None, stall_s=None):
    """Run ``args`` (ngspice, or the shared-library worker) and return its CompletedProcess.

    An ngspice transient in batch mode is watched (_Output.stalled): a run that does not move on is killed
    and SpiceStalled says at what time; ``stall_s`` replaces STALL_S."""
    stall_s = STALL_S if stall_s is None else stall_s
    options = dict(cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                   env=ngspice_environment(engine or args[0]),
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    should_stop = run_budget.monitor_process(cwd, should_stop)
    span = _watched_span(args, cwd)
    if should_stop is None and span is None:
        # nothing to watch while it runs: wait for the end as before
        return subprocess.run(args, timeout=timeout, **options)
    if should_stop is not None and should_stop():
        raise SpiceCancelled("已取消，未启动仿真。")
    with subprocess.Popen(args, **options) as process:
        reader = _Output(process.stdout, span)
        deadline = math.inf if timeout is None else time.monotonic() + timeout
        try:
            while True:
                if should_stop is not None and should_stop():
                    raise SpiceCancelled("已取消，当前仿真已停止。")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, timeout)
                try:
                    # Poll cancellation, the shared run deadline and the progress while ngspice is active.
                    process.wait(timeout=min(PROCESS_CANCEL_POLL, remaining))
                    return subprocess.CompletedProcess(args, process.returncode, reader.output())
                except subprocess.TimeoutExpired:
                    pass
                if (at := reader.stalled(stall_s)) is not None:
                    raise SpiceStalled(f"ngspice 不报错也不再前进：最近 {stall_s:g} 秒" + (
                        f"只前进了 {reader.pace * stall_s:.3g} s，照这个速度跑完还要 {STALL_HORIZON_S / 3600:g} 小时以上"
                        if reader.pace > 0 else "仿真时间一点没动") + "，已停止这次运行", at)
        except BaseException as exc:
            if process.poll() is None:
                process.kill()
            process.wait()
            # whatever stopped the wait, let the reading thread see the end of the pipe before Popen closes
            # it (bounded: the process is gone, its pipe ends with it)
            output = reader.output(timeout=READER_JOIN_S)
            if isinstance(exc, (SpiceCancelled, subprocess.TimeoutExpired, SpiceStalled)):
                exc.output = output
            raise


def quoted_log(log: str, limit: int = 3500) -> str:
    """The end of the log. The solver's error lines that later output pushed out of it are put first:
    stdout and stderr share one pipe, so an error can sit thousands of lines before the end."""
    tail = log[-limit:]
    lost = dict.fromkeys(line.strip() for line in log[:-limit].splitlines() if CAUSE.search(line))
    lost = [line for line in lost if line not in tail][:3]
    return "\n".join(lost + ["……"] * bool(lost) + [tail])


def _trtol_values(text: str) -> list[float]:
    return [float(v) for line in re.findall(r"(?im)^\.options [^\n]*", text)
            for v in re.findall(r"(?i)\btrtol\s*=\s*([0-9.eE+-]+)", line)]


def tight_trtol(text: str) -> float | None:
    """The deck's truncation-error factor when it is tighter than ngspice's own, else None."""
    values = _trtol_values(text)
    return values[-1] if values and values[-1] < NGSPICE_TRTOL else None


def idle_abstol(trtol: float) -> str:
    """The absolute current tolerance that goes with a truncation-error factor (DEFAULT_ABSTOL).  Its exponent has one
    digit, which tells it from a table's own value (written 1e-09, 1e-05)."""
    if not 0 < trtol < NGSPICE_TRTOL:
        return DEFAULT_ABSTOL
    digits, exponent = f"{min(float(DEFAULT_ABSTOL) * NGSPICE_TRTOL / trtol, ABSTOL_MOST):.2e}".split("e")
    return f"{float(digits):g}e{int(exponent)}"


def _set_abstol(options: str, trtol: float) -> str:
    """An .options line whose absolute current tolerance follows ``trtol``; one the table set stays."""
    return re.sub(r"(?i)\babstol=\d(?:\.\d+)?e-\d(?!\d)", f"abstol={idle_abstol(trtol)}", options)


#: Corners of two sources closer than this are one breakpoint.  ngspice (built with XSPICE) keeps two apart down to ten
#: times its smallest step, 1e-17 s at a 100 ns maximum step, and an event on a carrier's corner is often further off
#: than that by rounding alone: 45 ms and the 6750th period of 6.66666666666667 us lie 2.4e-17 s apart.  The step after
#: the first corner is then a tenth of the gap, too short for the solver, and the run stops with "timestep too small".
MIN_BREAK = 1e-12
MEET_PERIODS = 1000         # of a pulse slower than the carrier that are looked at: 1 s of a load at 1 kHz


def _corners(lines: list[str]) -> tuple[list[tuple[int, float]], list[tuple[int, float, float, tuple]]]:
    """((source, instant) of every PWL corner, (source, delay, period, edges in the period) of every pulse)."""
    points, trains = [], []
    for n, (_, kind, values) in enumerate(_scheduled(lines)):
        if kind == "PWL":
            points += [(n, t) for t in values[::2] if t > 0]
        elif kind == "PULSE" and len(values) == 7 and values[6] > 0:
            _, _, delay, rise, fall, width, period = values
            trains.append((n, delay, period, (0.0, rise, rise + width, rise + width + fall)))
    return points, trains


def corners_meet(lines: list[str], stop: float) -> bool:
    """Whether a corner of one source falls on a corner of another, but for rounding (see MIN_BREAK).

    Tables against tables, tables against pulses, and a pulse against a faster one (a load pulse on a carrier).
    Pulses of one period are not compared: ngspice works their corners out alike, and the gates of one converter would
    all count.  A sine has no corner.  A corner at ``stop`` does not count either: a source's table usually ends
    there, and no step follows it.
    """
    points, trains = _corners(lines)
    points = [(n, t, 0.0) for n, t in points if t < stop - MIN_BREAK]
    ordered = sorted(points, key=lambda p: p[1])
    if any(0 < b[1] - a[1] < MIN_BREAK and a[0] != b[0] for a, b in zip(ordered, ordered[1:])):
        return True
    fastest = min((period for _, _, period, _ in trains), default=0.0)
    for n, delay, period, edges in trains:
        if period > fastest * (1 + 1e-9):
            begun = min(MEET_PERIODS, math.ceil(max(0.0, stop - delay) / period))
            points += [(n, t, period) for k in range(begun) for e in edges
                       if 0 < (t := delay + k * period + e) < stop - MIN_BREAK]
    for t, own in {(t, own) for _, t, own in points}:
        for _, delay, period, edges in trains:
            if own and period >= own * (1 - 1e-9) or t < delay:
                continue
            into = (t - delay) % period
            if any(min(abs(into - e), period - abs(into - e)) < MIN_BREAK for e in edges):
                return True
    return False


def with_trtol(text: str, value: float) -> str:
    """The deck (or one .options line) with its last .options line setting trtol to ``value``
    (0: no setting, ngspice's own), and the absolute current tolerance that goes with it (idle_abstol)."""
    lines = list(re.finditer(r"(?im)^\.options [^\n]*", text))
    if not lines:
        return text
    last = lines[-1]
    line = re.sub(r"(?i)\s+trtol\s*=\s*[0-9.eE+-]+", "", last[0])
    line = _set_abstol(line, value)
    if value:
        line += f" trtol={value:.15g}"
    return text[:last.start()] + line + text[last.end():]


def _trtol_log(stage: Path) -> Path | None:
    """The failure log of a run (a single run, its record window or its last part) rerun with
    ngspice's own factor; the record window and the parts copy theirs up to the run's folder."""
    log = stage / f"simulation.{TRTOL_LOG_EXT}"
    return log if log.is_file() else None


def keep_trtol_log(folders, stage: Path) -> None:
    """Copy the failure log of a tighter factor from the folder of a part up to the run's folder."""
    for folder in folders:
        if Path(folder).resolve() != stage.resolve() and (log := Path(folder) / f"simulation.{TRTOL_LOG_EXT}").is_file():
            shutil.copyfile(log, stage / log.name)


def relax_trtol(text: str) -> str:
    """The deck with every tighter-than-ngspice truncation-error factor taken off its .options lines."""
    return "\n".join(_set_abstol(re.sub(r"(?i)\s+trtol\s*=\s*[0-9.eE+-]+", "", line), 0)
                     if line.lower().startswith(".options ") and (t := _trtol_values(line)) and t[-1] < NGSPICE_TRTOL
                     else line for line in text.split("\n"))


TRTOL_NOTE = "截断误差系数 trtol="
BUFFER_NOTE = "换流节点数值缓冲："
STARTUP_NOTE = "首次 PWM 换流遇到积分步长过小"
LIBRARY_NOTE = "数字控制改用程序重跑："


def rerun_notes(notes) -> list[str]:
    """The notes that say a run went through only on another try, or on other solver settings than the table's."""
    return [n for n in notes if "重跑通过" in n or n.startswith(
        (BUFFER_NOTE, TRTOL_NOTE, STARTUP_NOTE, LIBRARY_NOTE, OLD_NGSPICE_TRTOL_NOTE))]


_RELEASES: dict[str, int | None] = {}
_BUILDS: dict[str, str | None] = {}


def _engine_says(engine: str) -> bytes | None:
    """What ``engine --version`` prints, None when it cannot be asked."""
    try:
        return subprocess.run([engine, "--version"], capture_output=True, timeout=10,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def engine_release(engine: str) -> int | None:
    """The ngspice release number of ``engine`` (42 for ngspice-42), None when it does not say."""
    if engine not in _RELEASES:
        out = _engine_says(engine)
        found = re.search(rb"ngspice-(\d+)", out) if out is not None else None
        _RELEASES[engine] = int(found[1]) if found else None
        _BUILDS.setdefault(engine, hashlib.sha256(b"\n".join(out.split())).hexdigest()[:16] if out else None)
    return _RELEASES[engine]


def engine_build(engine: str) -> str | None:
    """Which build of ngspice ``engine`` is: a digest of everything it says of itself (release, linear solver,
    creation date).  Two builds of one release can differ in the last digits of a waveform, so a run record names
    its build (run_records.py).  None when the program does not say."""
    if engine not in _BUILDS:
        out = _engine_says(engine)
        _BUILDS[engine] = hashlib.sha256(b"\n".join(out.split())).hexdigest()[:16] if out else None
    return _BUILDS[engine]


def old_engine(engine: str | None) -> int | None:
    """The release of ``engine`` when it is too old to tighten trtol (below TIGHT_TRTOL_MIN_NGSPICE), else None."""
    release = engine_release(engine) if engine else None
    return release if release is not None and release < TIGHT_TRTOL_MIN_NGSPICE else None


def as_run(text: str, engine: str | None = None) -> str:
    """The deck text as ``engine`` (default: the configured ngspice) runs it: an old ngspice runs
    without the tighter truncation-error factor.  The run signature is taken from this text."""
    if tight_trtol(text) is None:
        return text
    return relax_trtol(text) if old_engine(engine or executable()) else text


def read_trtol_as_run(deck: Deck, engine: str | None = None) -> float:
    """The record segment's truncation-error factor as ``engine`` runs it (0: ngspice's own)."""
    read = getattr(deck, "read_trtol", 0.0)
    return 0.0 if read and old_engine(engine or executable()) else read


def run_deck(deck: Deck, engine: str, stage: Path, timeout: float, *, should_stop=None, start: float = 0.0,
             deadline: float | None = None) -> None:
    """Run one deck (_run_trtol); a stop on "timestep too small" says where, on the drawing (where_stopped).
    ``timeout``: the longest wait for each ngspice run of it.  ``deadline`` (on time.monotonic()'s clock): the end of
    a total wait that all of them share (long_run.run)."""
    try:
        _run_trtol(deck, engine, stage, timeout, should_stop=should_stop, start=start, deadline=deadline)
    except SpiceStalled as exc:
        # where on the run's axis, as for "timestep too small" (stop_report keeps this line)
        raise SpiceStalled(f"{exc}\n停在哪里：{start + exc.at:.9g} s，ngspice 没有报错，也几乎不再前进"
                           "（看门狗停下，不是积分步长过小）。", exc.at) from None
    except SpiceError as exc:
        text = str(exc)
        if type(exc) is not SpiceError or "\n停在哪里：" in text or not STOPPED.search(text):
            raise
        try:
            log = (stage / "simulation.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            log = text
        where = where_stopped(deck, log if STOPPED.search(log) else text, stage, start)
        cut = text.find("\n提示：")
        raise SpiceError(text + where if cut < 0 else text[:cut] + where + text[cut:]) from None
    finally:
        if deck.cycle_edges:
            from .cycle_record import NATIVE
            (stage / NATIVE).unlink(missing_ok=True)


def ends_after(wait: float | None, since: float | None = None) -> float | None:
    """The instant (time.monotonic) a total wait of ``wait`` seconds ends, counted from ``since`` or from now.  None
    without a wait, and in a background job, whose own limit counts instead (background.py).

    A wait begins with the work it is for, not with the solver: the function that takes one fixes its end in its first
    statement, or notes the time there (``since``) when the wait is only known later, from the circuit's table."""
    from . import background
    if not wait or background.remaining() is not None:
        return None
    return (time.monotonic() if since is None else since) + wait


def first_end(*ends: float | None) -> float | None:
    """The earliest of these ends (ends_after); None when there is none."""
    return min((end for end in ends if end is not None), default=None)


def time_left(end: float | None, wait: float | None) -> float | None:
    """What is left until ``end`` (ends_after), 0 once it has passed; ``wait`` where nothing ends."""
    return wait if end is None else max(0.0, end - time.monotonic())


def _run_trtol(deck: Deck, engine: str, stage: Path, timeout: float, *, should_stop=None, start: float = 0.0,
               deadline: float | None = None) -> None:
    """Run one deck.  A deck with a tighter truncation-error factor (transient.trtol)
    that stops with "timestep too small", or that the watchdog stops (SpiceStalled), is run again under the
    same factor with a small numerical branch on its commutating nodes that have no capacitance (buffered);
    a deck without such a node, or one that does not get through with it either, with ngspice's own factor
    (and after BUFFER_TRIES of those, every later part of that run that stops, without trying the branch).
    The result says which: the tighter factor follows switching edges, but some
    circuits (a PFC current loop crossing zero on its body diodes) cannot be followed that closely, and with
    ngspice's own the means move too.  ``start``: where this
    deck (a part or a record window) begins on the run's time axis, for the note.
    On an ngspice older than TIGHT_TRTOL_MIN_NGSPICE the factor is not tightened at all.

    With a ``deadline`` every run gets what is left of the total wait (the version check above and the runs before it
    count), and none starts when nothing is; without one each waits up to ``timeout`` of its own."""
    from dataclasses import replace
    from . import background

    def wait() -> float:
        if deadline is None:
            return timeout
        left = deadline - time.monotonic()
        if left <= 0:
            raise SpiceTimeout("总等待时间已用完，没有再开始下一次 ngspice 运行")
        return left
    tight = tight_trtol(deck.text)
    release = old_engine(engine) if tight is not None else None
    if release is not None:
        # the parts of one run share the deck's notes: say it once
        if not any(n.startswith(OLD_NGSPICE_TRTOL_NOTE) for n in deck.notes):
            deck.notes.append(f"{OLD_NGSPICE_TRTOL_NOTE}ngspice-{release} 在收紧的 trtol={tight:g} 下会在开关开通沿上"
                              "接受不收敛的解（开关管和二极管同时导通，均值也会读错），本次按 ngspice 默认 trtol 运行，"
                              f"开关纹波、THD 可能读高；装 ngspice {TIGHT_TRTOL_MIN_NGSPICE} 或更新版本后自动收紧")
        _run_deck(replace(deck, text=relax_trtol(deck.text)), engine, stage, wait(), should_stop=should_stop)
        return
    def again(number: int, how: str) -> None:
        """What a background job shows while the solver tries once more (job_status)."""
        background.report("solver", try_number=number, how=how, stopped_at_s=at)
    try:
        _run_deck(deck, engine, stage, wait(), should_stop=should_stop)
    except (SpiceTimeout, SpiceCancelled):
        raise
    except SpiceError as exc:
        tight = tight_trtol(deck.text)
        failure = re.search(r"(?i)timestep too small;\s*time\s*=\s*([0-9.eE+-]+)", str(exc))
        stalled = isinstance(exc, SpiceStalled)
        if tight is None or not (stalled or re.search(r"(?i)timestep too small", str(exc))):
            raise
        log, failed = stage / "simulation.log", stage / f"simulation.{TRTOL_LOG_EXT}"
        if log.exists():
            shutil.copyfile(log, failed)
        at = start + exc.at if stalled else start + float(failure[1]) if failure else None
        if stalled:
            deck.trtol_stalls.append(at)
        # parts it did not help stopped elsewhere (most of those of pfc_inverter3, whose legs have a Coss), and a try
        # costs as long as the part takes to stop: none after BUFFER_TRIES parts of the run went back to ngspice's own
        # factor (a part the branch did help does not count).  One is not enough: a part may stop where a comparator
        # turns over (an under-voltage lock-out), and a later one at a midpoint
        text, given = buffered(deck) if len(deck.trtol_fallbacks) < BUFFER_TRIES else (deck.text, [])
        if given:
            again(2, "在没有电容的换流节点加数值缓冲，按同一 trtol 重跑")
            try:
                _run_deck(replace(deck, text=text), engine, stage, wait(), should_stop=should_stop)
            except (SpiceCancelled, RunBudgetError):
                raise
            except SpiceError as second:
                if isinstance(second, SpiceTimeout) and (deadline is not None or background.remaining() is not None):
                    raise       # it had all that was left of the total wait (of the background job's limit)
                # it stopped, stood still or ran out of its own time with the branch too: ngspice's own factor
                if log.exists():
                    with failed.open("a", encoding="utf-8") as out:
                        out.write("\n* 换流节点加数值缓冲后同一 trtol 重跑，仍未跑完：" + str(second).splitlines()[0] + "\n"
                                  + log.read_text(encoding="utf-8"))
            else:
                deck.trtol_buffers.append(at)
                _say_rerun(deck, BUFFER_NOTE, deck.trtol_buffers, tight, lambda segments: (
                    f"。{'、'.join(given)} 所接的换流节点没有电容，管子都关断时电压悬空。已在"
                    f"{'它' if len(given) == 1 else '它们'}两端{'' if len(given) == 1 else '各'}加 "
                    f"{BUFFER_BRANCH[0] * 1e12:g} pF 串 {BUFFER_BRANCH[1] / 1e3:g} kΩ，按同一 trtol 重跑{segments}。"
                    "这不是实际器件，只写在重跑的网表里，不随电路导出，每条每个开关周期约多耗 C·V²。"
                    "按器件手册给开关填输出电容 Coss（output_capacitance）后就不需要它"))
                return
        again(3 if given else 2, "按 ngspice 默认 trtol 重跑")
        # a startup failure of the rerun goes on to long_run.retry_startup, which starts from this deck too
        _run_deck(replace(deck, text=relax_trtol(deck.text)), engine, stage, wait(), should_stop=should_stop)
        deck.trtol_fallbacks.append(at)
        _say_rerun(deck, TRTOL_NOTE, deck.trtol_fallbacks, tight, lambda segments: (
            f"，已按 ngspice 默认 trtol 重跑{segments}：开关纹波、THD 可能读高，输入电流、功率、效率的均值也可能偏"
            "（开关沿上的数值损耗，见过输入电流偏 2%），读这些量时缩小 max_step 复核"))


def _say_rerun(deck: Deck, note: str, at: list, tight: float, what) -> None:
    """One note on the deck for all the segments rerun in one way (``at``: where each stopped, None: it did not
    say); the parts of one run share the deck's lists."""
    known = [t for t in at if t is not None]
    times = [f"{t:.6g}" for t in known]
    deck.notes[:] = [n for n in deck.notes if not n.startswith(note)]
    deck.notes.append(note + ("trtol=" if note != TRTOL_NOTE else "") + f"{tight:g} "
                      + (f"在 {'、'.join(times)} s " if times else "")
                      + ("积分步长过小或不报错也不再前进" if set(known) & set(deck.trtol_stalls) else "积分步长过小")
                      + what("这一段" if len(at) == 1 else f"这 {len(at)} 段")
                      + f"（失败日志随结果存为 .{TRTOL_LOG_EXT}）")


def _run_deck(deck: Deck, engine: str, stage: Path, timeout: float, *, should_stop=None) -> None:
    from . import background
    unattended = background.remaining()
    if unattended is not None:
        # a background job: the wait of one call does not apply, the job's own limit does
        timeout = unattended
    from . import cycle_record
    if deck.cycle_edges:
        for name in (cycle_record.NATIVE, cycle_record.EXTRA):
            (stage / name).unlink(missing_ok=True)
    program = cycle_record.program(deck) if deck.cycle_edges else deck.text
    (stage / "circuit.cir").write_text(program, encoding="ascii")
    try:
        proc, spent = _run_library(deck, engine, stage, timeout, should_stop)
        if proc is None:
            # the wait covers the whole call: what an unfinished library run used is taken off
            left = timeout if timeout is None or not spent else max(timeout - spent, 1.0)
            sooner = {} if tight_trtol(deck.text) is None else {"stall_s": min(STALL_S, TIGHT_STALL_S)}
            proc = _run_process([engine, "-n", "-b", "circuit.cir"], stage, left, should_stop, **sooner)
    except (subprocess.TimeoutExpired, SpiceCancelled, SpiceStalled) as exc:
        (stage / "simulation.log").write_text((getattr(exc, "output", None) or b"").decode("utf-8", errors="replace"), encoding="utf-8")
        if isinstance(exc, (SpiceCancelled, SpiceStalled)):
            raise
        if unattended is not None:
            raise SpiceTimeout(f"后台运行超过上限 {background.limit():g} 秒，已停止；请缩短仿真时间") from exc
        raise SpiceTimeout(f"ngspice 超过 {round(timeout, 1) or timeout:g} 秒，已停止；请缩短仿真时间，"
                           "或在 transient.timeout_s 设更长的等待（整次仿真的总秒数，最长 24 小时）") from exc
    log = proc.stdout.decode("utf-8", errors="replace")
    (stage / "simulation.log").write_text(log, encoding="utf-8")
    checked_log = log
    if (deck.digital_loop and "CD_DIGITAL_COMPLETE" in log) or (deck.sps_timing and "CD_SPS_COMPLETE" in log):
        # The controller deliberately pauses at each sample. Actual solver
        # errors and the complete output time range are still checked.
        checked_log = re.sub(r"(?im)^(?:run )?simulation interrupted\s*$", "", log)
    if proc.returncode or re.search(r"(?im)^\s*(?:error\b|fatal\b|syntax error\b)|timestep too small|simulation interrupted", checked_log):
        hint = ""
        if deck.digital_loop and re.search(r"argument out of range|Can't evaluate", log):
            hint = ("\n控制脚本计算出错：C 代码或控制器在某一拍出现除以 0 或函数定义域错误"
                    "（如负数开方、负底数的分数次幂）；请在代码里先判断除数和参数范围。")
        # the continuation's state vectors are scalars; linearize warns once per vector, which would
        # push the solver's own message out of the quoted tail
        shown = re.sub(r"(?m)^Warning: cd_state_\w+ is a scalar - interpolation is not possible\r?\n?", "", log)
        if not shown.strip():
            shown = f"ngspice 没有输出就退出了（返回码 {proc.returncode}）"
        raise SpiceError("ngspice 仿真失败：\n" + quoted_log(shown) + hint + _version_hint(log)
                         + _convergence_hint(deck, log))
    if "\nprint cd_gear_end\n" in deck.text:
        # linearize can fill the requested grid even when the actual analysis stopped early.
        endpoint = re.search(r"(?im)^cd_gear_end\s*=\s*([^\s]+)\s*$", log)
        try:
            actual = float(endpoint[1]) if endpoint else math.nan
        except ValueError:
            actual = math.nan
        if not math.isclose(actual, deck.stop, rel_tol=1e-9, abs_tol=deck.step * 1e-6):
            raise SpiceError(f"一阶 Gear 真实积分终点 {actual:.12g} s 与预期 {deck.stop:.12g} s 不符")
    if deck.cycle_edges:
        cycle_record.extract(stage, len(deck.columns), deck.cycle_edges, stop=deck.stop)
    if deck.sps_timing:
        if 'CD_SPS_COMPLETE' not in log:
            raise SpiceError('SPS 时序运行未完成，未发布仿真结果')
        from .sps_spice import inspect as inspect_sps
        try:
            result = inspect_sps(deck.sps_timing, deck.stop, stage)
        except (OSError, ValueError) as exc:
            raise SpiceError(f'SPS 时序验收失败，未发布仿真结果：{exc}') from exc
        (stage / 'sps.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def _run_continued(deck: Deck, engine: str, stage: Path, timeout: float, should_stop=None, *,
                   deadline: float | None = None) -> list[tuple]:
    """Part one to fine_start, then part two from its saved state with the fine step."""
    from dataclasses import replace
    from .continuation import ContinuationError, phase_one, phase_two, read_state
    fine = deck.fine
    try:
        first, names = phase_one(deck.text, fine["start"])
    except ContinuationError as exc:
        raise SpiceError(str(exc)) from None
    if deck.read_trtol and deck.read_from < fine["start"]:
        first = with_trtol(first, deck.read_trtol)      # an event right at the start: nothing settles before it
    parts = []
    one = stage / "part1"
    one.mkdir()
    run_deck(replace(deck, text=first, stop=fine["start"]), engine, one, timeout, should_stop=should_stop,
             deadline=deadline)
    try:
        state = read_state(one / "cd_state.txt", names)
        if not math.isclose(state[("T", "time")], fine["start"], rel_tol=1e-9, abs_tol=deck.step * 1e-6):
            raise ContinuationError(f"第一段停在 {state[('T', 'time')]:.12g} s，不是 fine_start")
        second = phase_two(deck.text, fine["start"], state, fine["step"], fine["max_step"], deck.stop)
        if deck.read_trtol:
            second = with_trtol(second, deck.read_trtol)
    except ContinuationError as exc:
        raise SpiceError(str(exc)) from None
    two = stage / "part2"
    two.mkdir()
    run_deck(replace(deck, text=second, step=fine["step"], stop=deck.stop - fine["start"]), engine, two, timeout,
             should_stop=should_stop, start=fine["start"], deadline=deadline)
    log = ("* 第一段（0 到 fine_start）\n" + (one / "simulation.log").read_text(encoding="utf-8")
           + "\n* 第二段（从 fine_start 的全部状态续跑，细步长）\n" + (two / "simulation.log").read_text(encoding="utf-8"))
    (stage / "simulation.log").write_text(log, encoding="utf-8")
    keep_trtol_log((one, two), stage)
    # the decks as they ran (run_deck may have dropped the tighter factor: an old ngspice, or a
    # segment that stopped under it), so that the published parts reproduce the waveform
    shutil.copyfile(one / "circuit.cir", stage / "circuit.part1.cir")
    shutil.copyfile(two / "circuit.cir", stage / "circuit.part2.cir")
    (stage / "continuation_state.txt").write_text((one / "cd_state.txt").read_text(encoding="ascii"), encoding="ascii")
    from .long_run import save_checkpoints
    save_checkpoints(stage, [{"t": fine["start"], "previous_s": fine["start"],
                              "state": [[kind, ref, value] for (kind, ref), value in state.items()]}])
    if (two / "device_states.dat").exists():
        # device capture of the record segment, back on the original time axis
        with (two / "device_states.dat").open(encoding="ascii") as src, \
                (stage / "device_states.dat").open("w", encoding="ascii") as dst:
            dst.write(next(src))
            for line in src:
                head, _, rest = line.strip().partition(" ")
                if head:
                    dst.write(f"{float(head) + fine['start']!r} {rest}\n")
    return [(one / "waveforms.dat", 0.0, deck.step, fine["start"], False),
            (two / "waveforms.dat", fine["start"], fine["step"], deck.stop, True)]


def capture_start(deck: Deck) -> float:
    """Where a device capture (device_states.dat) starts: a run in parts records its last part only."""
    if len(deck.parts) > 1:
        return deck.parts[-1].start
    return deck.fine["start"] if deck.fine else 0.0


def _run_whole(deck: Deck, engine: str, stage: Path, timeout: float, should_stop=None, *,
               deadline: float | None = None) -> list[tuple]:
    """The deck as one run; a stop at the first PWM commutation starts again with first-order Gear."""
    more = {name: value for name, value in (("should_stop", should_stop), ("deadline", deadline)) if value is not None}
    try:
        run_deck(deck, engine, stage, timeout, **more)
        return [(stage / "waveforms.dat", 0.0, deck.step, deck.stop, False)]
    except SpiceError as exc:
        from .long_run import retry_startup, startup_commutation
        if isinstance(exc, (SpiceCancelled, SpiceTimeout)) or not startup_commutation(deck, exc):
            raise
        return retry_startup(deck, engine, stage, stage, exc, timeout, should_stop, deadline=deadline)


def _may_go_on(deck: Deck, exc: SpiceError) -> bool:
    """Whether a run that stopped is tried again at looser tolerances: the solver stopped or stood still, the table
    sets no tolerance, and the run can be made in parts (long_run.run)."""
    from .long_run import may_loosen
    return (not isinstance(exc, (SpiceCancelled, SpiceTimeout)) and bool(deck.parts) and may_loosen(deck)
            and (isinstance(exc, SpiceStalled) or bool(STOPPED.search(str(exc)))))


def _go_on(deck: Deck, engine: str, stage: Path, timeout: float, should_stop, stop: SpiceError,
           deadline: float | None) -> list[tuple]:
    """The tries after a run's first one stopped (long_run.run).  A wait the caller chose holds for the first try and
    these together (``deadline``); the default wait is granted once more, stretched as for a tight factor. A
    smaller step at the default tolerance is not one of them: on the LLC example without its node capacitance it
    stands still, which takes the no-progress watch two minutes to see, while 1e-3 runs through at once."""
    from .long_run import run as run_parts
    if deadline is not None and time.monotonic() >= deadline:
        raise stop
    wait = timeout * TIGHT_TRTOL_SLOWDOWN if timeout and deadline is None else None
    try:
        # a run with a fine window starts over: its first part may well get through again
        return run_parts(deck, engine, stage, timeout, should_stop, budget_s=wait, deadline=deadline, loosen="at once",
                         stopped_try=None if deck.fine else stop)
    except SpiceTimeout as exc:
        raise SpiceTimeout(f"{stop}\n放宽相对容差重跑，到时限还没跑完：{exc}") from None


@run_budget.solver_budget
def _simulate(deck: Deck, engine: str, stage: Path, timeout: float, *, should_stop=None, progress_dir=None,
              auto_timeout=False, loosen=True, deadline=None) -> None:
    """``timeout``: the total wait the caller allows this run.  Every solver run made for it counts (the parts, the
    restart with Gear, the reruns after a stop, the looser tolerances) and none starts after it; the table's own total
    ``timeout_s`` holds too, whichever ends first.  With ``auto_timeout`` it is a default of the program instead, which
    each solver run gets anew and which the table's ``timeout_s`` replaces.  ``deadline`` (ends_after): when the total
    wait ends, for a caller whose request makes more than this run.

    ``progress_dir``: where a long run in parts keeps its finished parts, so that a run stopped
    by its time budget continues from there when the same circuit is run again.

    ``loosen``: a circuit whose table sets no tolerance and that stops at the default one goes on with looser ones
    (long_run.LOOSER_TRIES), in a run in parts after the smaller steps it has always tried.  False for a caller that
    has another try at the default first.

    Before ngspice starts, the run's disk and time are estimated and checked against the
    budgets of run_budget.py; a run past one is refused with cheaper ways to the same reading.
    Once the joined table is written, ngspice's raw output (the same rows again) is removed."""
    began = time.monotonic()
    if not auto_timeout:
        deadline = first_end(deadline, ends_after(timeout))
    # A reused case directory may still contain a step record from an earlier run.
    (stage / "parts.json").unlink(missing_ok=True)
    if len(deck.parts) > 2 or deck.limits.get("timeout_s") or (deck.digital_loop and deck.fine) \
            or (len(deck.parts) == 2 and not deck.fine):
        # a long run in parts (long_run.py), or a total time budget for the whole run
        from .long_run import run as run_parts
        cache = None
        if progress_dir is not None and len(deck.parts) > 1:
            from .cycle_record import recording_signature
            cache = Path(progress_dir) / recording_signature(deck, engine)[:24]
            run_budget.prune_progress(Path(progress_dir), keep=cache)
        segments = run_parts(deck, engine, stage, timeout, should_stop, cache=cache, auto_timeout=auto_timeout,
                             loosen=loosen, deadline=deadline)
    else:
        try:
            segments = (_run_continued if deck.fine else _run_whole)(deck, engine, stage, timeout, should_stop,
                                                                     deadline=deadline)
        except SpiceError as exc:
            if not loosen or not _may_go_on(deck, exc):
                raise
            segments = _go_on(deck, engine, stage, timeout, should_stop, exc, deadline)
    log = (stage / "simulation.log").read_text(encoding="utf-8")
    for raw, *_ in segments:
        if not raw.exists():
            raise SpiceError("ngspice 未生成波形：\n" + log[-3500:])
    with waveform_output(stage / "waveforms.csv") as target:
        writer = csv.writer(target)
        writer.writerow(deck.columns)
        write_segments(writer, deck.columns, segments, cycle_edges=bool(deck.cycle_edges))
    for raw, *_ in segments:
        # A completed cache still belongs to the current export until publication succeeds.
        if raw.is_relative_to(stage):
            raw.unlink(missing_ok=True)
            if deck.cycle_edges:
                from .cycle_record import EXTRA
                raw.with_name(EXTRA).unlink(missing_ok=True)
    run_budget.record_pace(deck, time.monotonic() - began)


def simulate_marked(deck: Deck, engine: str, stage: Path, timeout: float, marks=(), **more) -> None:
    """_simulate, saving the circuit's full state at ten evenly spaced instants and at ``marks``.

    The saved states (long_run.with_checkpoints) let a half-step rerun of a reading window start
    near the window, and let a part that stops with "timestep too small" be repeated from its own
    start.  A circuit that cannot be continued from a saved state runs in its own plan, as before, within the same
    total wait (_simulate).
    """
    from .long_run import with_checkpoints
    if more.get("deadline") is None and not more.get("auto_timeout") and (end := ends_after(timeout)) is not None:
        more["deadline"] = end
    total = first_end(more.get("deadline"), ends_after(deck.limits.get("timeout_s")))
    plain = deck.parts
    if deck.parts and not deck.dv_dt_limits and not deck.sps_timing:
        deck.parts = with_checkpoints(deck.parts, deck.stop, deck.digital_loop.plan.ts if deck.digital_loop else None,
                                      marks)
    try:
        _simulate(deck, engine, stage, timeout, **more)
    except ContinuationRefused:
        if deck.parts == plain:
            raise
        for k in range(len(deck.parts)):
            shutil.rmtree(stage / f"part{k + 1}", ignore_errors=True)
        deck.parts = plain
        if total is not None:
            more["deadline"] = total
        _simulate(deck, engine, stage, timeout, **more)


@contextmanager
def waveform_output(path):
    """A failed streamed write leaves earlier records and their hard links intact."""
    temp = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=path.name + ".", suffix=".tmp",
                                       delete=False, encoding="utf-8", newline="")
    try:
        with temp:
            yield temp
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def write_segments(writer, columns: list[str], segments: list[tuple], previous: float = -math.inf, *,
                   cycle_edges=False) -> None:
    """Join regular grids and their actual cycle-edge samples on the original circuit clock."""
    from contextlib import ExitStack
    from . import cycle_record

    for raw, offset, step, stop, joined in segments:
        with ExitStack() as files:
            source = files.enter_context(raw.open(encoding="ascii"))
            rows = _regular_rows(source, columns, step, stop - offset, joined)
            if cycle_edges:
                extra = files.enter_context(raw.with_name(cycle_record.EXTRA).open(encoding="ascii"))
                rows = cycle_record.merged(rows, extra, len(columns), stop - offset)
            for local, fields in rows:
                stamp = local + offset
                if joined and local == 0:
                    continue
                if stamp <= previous:
                    raise SpiceError("续跑两段的时间轴没有接上")
                if offset:
                    fields[0] = repr(stamp) if cycle_edges else f"{stamp:.15e}"
                writer.writerow(fields)
                previous = stamp


def _regular_rows(source, columns, step, duration, joined):
    """Validate the entire ngspice linearize grid before a completed record can be published."""
    next(source, None)  # wr_vecnames header
    count, first, last, past = 0, None, -math.inf, None
    for line in source:
        parts = line.split()
        if not parts:
            continue
        try:
            values = [float(v) for v in parts]
        except ValueError as exc:
            raise SpiceError("ngspice 波形包含非数值数据") from exc
        if len(values) != len(columns) or not all(map(math.isfinite, values)) or values[0] <= last:
            raise SpiceError("ngspice 波形列数、有限值或时间顺序无效")
        if past is not None:
            last = past     # a further row: the run went a whole step past its stop
            break
        if count and not math.isclose(values[0] - last, step, rel_tol=1e-5, abs_tol=step*1e-5):
            raise SpiceError("ngspice 输出时间轴不是设置的均匀采样")
        if count and step * 0.01 < values[0] - duration < step * 0.51:
            # linearize rounds the number of points to the nearest grid point: a stop off the
            # grid can end with one sample up to half a step past the run's end, which is not
            # part of the run (12-05 supercap return case: 36.6001 s on a 0.2 ms grid, last row
            # 36.6002 s); the record ends at the grid point before the stop
            past = values[0]
            continue
        first = values[0] if first is None else first
        last = values[0]
        count += 1
        if not (joined and count == 1):
            yield values[0], parts
    if (count < 2 or abs(first) > step * 0.01
            or not duration - step * 1.01 <= last <= duration + step * 0.01):
        raise SpiceError("ngspice 仿真未覆盖设置的完整时间范围")


def _check_dvdt(deck: Deck, stage: Path) -> list[dict]:
    """Positive Vak rise while both ends of an interval are forward-blocking.

    A sampled rating comparison, never a false claim of modelling dv/dt firing.
    Validate all solver data before publishing any new output files.
    """
    if not deck.dv_dt_limits:
        return []
    records = [{"element": eid, "limit_v_per_us": limit, "peak_v_per_us": 0.0,
                "time_s": None, "interval_s": None, "blocking_intervals": 0}
               for eid, limit in deck.dv_dt_limits.items()]
    raw = stage / "thyristor_dvdt.dat"
    if not raw.is_file():
        raise SpiceError("ngspice 未生成晶闸管 dv/dt 检查数据；没有发布本次结果")
    previous, first, count = None, None, 0
    with raw.open(encoding="ascii") as source:
        next(source, None)
        for line in source:
            if not line.strip():
                continue
            try:
                values = [float(v) for v in line.split()]
            except ValueError as exc:
                raise SpiceError("晶闸管 dv/dt 检查数据包含非数值") from exc
            if (len(values) != 1 + 2 * len(records) or not all(map(math.isfinite, values))
                    or (previous is not None and values[0] <= previous[0])):
                raise SpiceError("晶闸管 dv/dt 检查数据的列数、数值或时间顺序无效")
            if previous is not None:
                dt = values[0] - previous[0]
                for i, record in enumerate(records):
                    v0, q0 = previous[1+2*i:3+2*i]
                    v1, q1 = values[1+2*i:3+2*i]
                    if max(abs(q0), abs(q1)) > SCR_BLOCKED_STATE or min(v0, v1) < 0:
                        continue
                    record["blocking_intervals"] += 1
                    rate = max(0.0, (v1-v0) / dt / 1e6)  # V/s -> V/us
                    if not math.isfinite(rate):
                        raise SpiceError("晶闸管 dv/dt 检查结果超出数值范围")
                    if record["time_s"] is None or rate > record["peak_v_per_us"]:
                        record.update(peak_v_per_us=rate, time_s=values[0], interval_s=dt)
            first = values[0] if first is None else first
            previous, count = values, count + 1
    if (count < 2 or not 0 <= first <= deck.step
            or not math.isclose(previous[0], deck.stop, rel_tol=1e-9, abs_tol=1e-15)):
        raise SpiceError("晶闸管 dv/dt 检查数据未覆盖完整仿真时间")
    for record in records:
        eid, peak, limit = record["element"], record["peak_v_per_us"], record["limit_v_per_us"]
        if not record["blocking_intervals"]:
            record.update(status="not_evaluated", message=f"{eid}：没有可检查的正向阻断区间，未完成 dv/dt 额定值检查。")
        else:
            exceeded = peak > limit
            record.update(status="exceeded" if exceeded else "within_sampled_limit",
                          message=f"{eid}：关断正向 dv/dt 峰值 {peak:.6g} V/μs，额定值 {limit:g} V/μs，"
                          + ("已超限；请核对 RC 吸收和器件额定值。" if exceeded else "本次采样未发现超限。")
                          + "这是积分点间的估算，请减小最大积分步长复核；不模拟误触发或反向恢复。")
    return records


def export_spice(layout: Layout, out_dir: str | Path, stem="circuit", *,
                 profile="ieee-single", run=False, ngspice=None, timeout=_AUTO_RUN_TIMEOUT, base_dir=None,
                 should_stop=None, progress_dir=None, checkpoints=None, deadline=None, since=None) -> dict:
    """Validate everything before creating output; stage runs to prevent stale CSV.

    A given ``timeout`` and the table's ``timeout_s`` count from ``since`` (time.monotonic: when the call this run is
    made for began), else from here; building the netlist is part of the wait either way.
    ``deadline`` (ends_after): when the total wait of the request this run belongs to ends (_simulate).

    ``progress_dir`` keeps the finished parts of a long run that its time budget stopped.
    ``checkpoints`` (a list of times, may be empty): also save the circuit's full state at ten evenly
    spaced instants and at these times, so that a half-step rerun of a reading window can start
    near the window (long_run.with_checkpoints); a circuit that cannot be continued runs as before."""
    since = time.monotonic() if since is None else since
    deck = make_deck(layout, profile, base_dir)
    auto_timeout = timeout is _AUTO_RUN_TIMEOUT
    if auto_timeout:
        # a fine record window is up to a million steps on its own
        timeout = SINE_RUN_TIMEOUT if deck.sine_cycle_ends or deck.fine else 120
        if tight_trtol(deck.text) is not None or 0 < deck.read_trtol < NGSPICE_TRTOL:
            timeout *= TIGHT_TRTOL_SLOWDOWN
    elif timeout is not None and (not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0):
        raise SpiceError("ngspice timeout 必须是有限的正秒数")
    deadline = first_end(deadline, ends_after(None if auto_timeout else timeout, since),
                         ends_after(deck.limits.get("timeout_s"), since))
    if not isinstance(stem, str) or not re.fullmatch(r"[\w-]+", stem):
        raise SpiceError("输出名称只能包含字母、数字、下划线或连字符")
    engine = executable(ngspice) if run else None
    if run and not engine:
        raise SpiceError("未找到 ngspice。命令行可去掉 --run 先导出 .cir；运行仿真请安装并设置 CIRCUIT_DRAWER_NGSPICE 为可执行文件路径")
    destination = Path(out_dir).resolve()
    with tempfile.TemporaryDirectory(prefix=run_budget.temp_prefix(run_budget.output_root())) as temp:
        stage = Path(temp)
        (stage / "circuit.cir").write_text(deck.text, encoding="ascii")
        sources = {"cir": stage / "circuit.cir"}
        startup_log = stage / "simulation.startup.log"
        retry = stage / "startup-gear"

        def keep_startup_logs(error: SpiceError) -> None:
            if not startup_log.is_file():
                return
            try:
                destination.mkdir(parents=True, exist_ok=True)
                folder = Path(tempfile.mkdtemp(prefix=f"{stem}.startup-failed-", dir=destination))
                saved = []
                for source, name in ((startup_log, "startup.log"), (retry / "simulation.log", "gear.log"),
                                     (_trtol_log(stage), "startup.trtol.log")):
                    if source is not None and source.is_file():
                        saved.append(shutil.copyfile(source, folder / name))
                detail = "启动复跑日志：" + "、".join(map(str, saved))
            except OSError as exc:
                detail = f"启动复跑日志未能完整保存：{exc}"
            error.args = (f"{error}\n{detail}",)

        rating_checks = []
        digital_result = None
        if run:
            more = {} if progress_dir is None else {"progress_dir": progress_dir}
            if auto_timeout:
                more["auto_timeout"] = True
            if should_stop is not None:
                more["should_stop"] = should_stop
            if deadline is not None:
                more["deadline"] = deadline
            try:
                if checkpoints is None:
                    _simulate(deck, engine, stage, timeout, **more)
                else:
                    simulate_marked(deck, engine, stage, timeout, checkpoints, **more)
            except SpiceError as exc:
                keep_startup_logs(exc)
                raise
            sources.update(csv=stage / "waveforms.csv", log=stage / "simulation.log")
            if _trtol_log(stage) is not None:
                # the segment that stopped under the tighter factor and was rerun with ngspice's own
                sources[TRTOL_LOG_EXT] = _trtol_log(stage)
            if startup_log.is_file():
                sources.update({"startup.log": startup_log, "startup.gear.cir": retry / "circuit.cir",
                                "log": retry / "simulation.log"})
            if (stage / "checkpoints.json").exists():
                # the state at each part boundary: a local half-step rerun starts from one of these
                sources["checkpoints.json"] = stage / "checkpoints.json"
            if deck.fine and (stage / "circuit.part1.cir").exists():
                sources.update({"part1.cir": stage / "circuit.part1.cir", "part2.cir": stage / "circuit.part2.cir",
                                "continuation_state.txt": stage / "continuation_state.txt"})
            if (stage / "parts.json").exists():
                # a long run in parts: each part's netlist and the boundaries
                sources["parts.json"] = stage / "parts.json"
                for k in range(1, len(deck.parts) + 1):
                    sources[f"part{k}.cir"] = stage / f"part{k}" / "circuit.cir"
            rating_checks = _check_dvdt(deck, stage)
            if deck.sps_timing:
                sources.update({'sps.json': stage / 'sps.json', 'sps_samples.dat': stage / 'sps_samples.dat',
                                'sps_gates.dat': stage / 'sps_gates.dat'})
            if deck.digital_loop:
                from .digital_spice import inspect
                try:
                    digital_result = inspect(deck.digital_loop, deck.stop, stage,
                                             limit=deck.limits.get("max_control_samples", 20000))
                except ValueError as exc:
                    raise SpiceError(str(exc)) from None
                (stage / "digital.json").write_text(json.dumps(digital_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                sources.update({"digital.csv": stage / "digital.csv", "digital.json": stage / "digital.json"})
            if rating_checks:
                ratings = stage / "ratings.json"
                ratings.write_text(json.dumps({"sampling": "adaptive_solver_points", "checks": rating_checks},
                                              ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                sources["ratings.json"] = ratings
            from .waveform_source import write_run_sources
            sources.update(write_run_sources(deck, sources, engine))
        if should_stop and should_stop():
            cancelled = SpiceCancelled("已取消")
            keep_startup_logs(cancelled)
            raise cancelled
        destination.mkdir(parents=True, exist_ok=True)
        files = []
        for ext, source in sources.items():
            target = destination / f"{stem}.{ext}"
            shutil.copyfile(source, target)
            files.append(str(target))
        if run and startup_log.is_file():
            # A previous export to this stem may have checkpoints from a different integration.
            for ext in ("checkpoints.json", "parts.json", "continuation_state.txt"):
                (destination / f"{stem}.{ext}").unlink(missing_ok=True)
            for path in destination.glob(f"{stem}.part*.cir"):
                if re.fullmatch(rf"{re.escape(stem)}\.part\d+\.cir", path.name):
                    path.unlink()
        elif run:
            for ext in ("startup.log", "startup.gear.cir"):
                (destination / f"{stem}.{ext}").unlink(missing_ok=True)
        if run and "parts.json" not in sources:
            (destination / f"{stem}.parts.json").unlink(missing_ok=True)
        if run and TRTOL_LOG_EXT not in sources:
            (destination / f"{stem}.{TRTOL_LOG_EXT}").unlink(missing_ok=True)
        if getattr(deck, "progress_cache", None):
            shutil.rmtree(deck.progress_cache, ignore_errors=True)   # the run is complete and published
    return {"files": files, "out_dir": str(destination), "columns": deck.columns,
            "ran": bool(run), "notes": [LIMIT_NOTE, *deck.notes, *[r["message"] for r in rating_checks],
                                       *(digital_result["messages"] if digital_result else [])],
            "rating_checks": rating_checks, **({"digital": digital_result} if digital_result else {})}

