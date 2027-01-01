"""Device ratings from a single, instrumented ngspice transient."""
from array import array
from bisect import bisect_left, bisect_right
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import tempfile
import time
from uuid import uuid4

import numpy as np

from . import auto_modes, spice
from .layout import windings
from .parameter_search import interval, mean
from .power_design import positive_moments


NOTE = "这是选型起点，不代替对照厂家额定值和热设计的核对。"
BODY_THRESHOLD_A = auto_modes.DEFAULTS["current_floor"]
SWITCHES = {"nmos", "pmos", "igbt"}
RECTIFIERS = {"D", "scr"}
ECSS = "https://ecss.nl/wp-content/uploads/2022/07/ECSS-Q-ST-30-11C-Rev.2%2823June2021%29.pdf"
FACTORS = {
    "k_v": (1.25, "开关耐压。ECSS-Q-ST-30-11C Rev.2 表 6-36 的 FET 漏源电压负载率 80%；IGBT 可另设。", ECSS),
    "k_reverse": (1.25, "整流耐压。TI LM2596 Catch Diode Selection 的 Buck 续流二极管示例；SCR 可另设。", "https://www.ti.com/lit/ds/symlink/lm2596.pdf"),
    "k_i": (4/3, "半导体电流。ECSS-Q-ST-30-11C Rev.2 整流二极管和 FET 电流负载率 75%；脉冲额定值另核 SOA。", ECSS),
    "k_sat": (1.2, "电感饱和。ADI MAX20733 式 15 对峰值电流留 20% 裕量。", "https://www.analog.com/media/en/technical-documentation/data-sheets/MAX20733.pdf"),
    "k_winding": (1., "绕组 RMS 基线。ADI Buck Power Stage Design Equations 要求额定 RMS 电流覆盖实际 RMS，另核温升。", "https://www.analog.com/en/resources/app-notes/buck-power-stage-design-equations.html"),
    "k_cap_v": (1.25, "电容耐压。TI LM2675 输入铝电解电容示例，其他介质按手册调整。", "https://www.ti.com/lit/ds/symlink/lm2675.pdf"),
    "k_ripple": (1., "电容纹波。TDK 铝电解电容技术手册按温度和频率给出允许纹波电流，1 倍表示直接对照该限值。", "https://www.tdk-electronics.tdk.com/download/185386/31a5416e653dd6e4e428b8208d65cc2e/pdf-generaltechnicalinformation.pdf"),
    "k_power": (2., "电阻平均功率。Vishay PEP 系列降额功率约为额定功率一半；脉冲另核负载曲线。", "https://ir.vishay.com/news-releases/news-release-details/vishay-intertechnology-thin-film-wraparound-chip-resistor-offers"),
}

# Each recommendation names the datasheet rating associated with its measurement.
METRICS = {
    "blocking_v": ("最高阻断电压", "V", "k_v", "阻断耐压"),
    "reverse_v": ("最高反向电压", "V", "k_reverse", "重复反向耐压"),
    "peak_a": ("峰值电流（绝对值）", "A", "k_i", "脉冲电流"),
    "device_peak_a": ("峰值电流（扣除数值稳定电容，绝对值）", "A", "k_i", "脉冲电流"),
    "rms_a": ("有效值电流", "A", "k_i", "有效值电流能力"),
    "avg_a": ("平均电流（带方向）", "A", None, None),
    "body_peak_a": ("反并联二极管正向峰值", "A", "k_i", "二极管脉冲电流"),
    "body_time_s": ("反并联二极管累计导通时间", "s", None, None),
    "frequency_hz": ("实测开关频率", "Hz", None, None),
    "forward_peak_a": ("正向峰值电流", "A", "k_i", "正向脉冲电流"),
    "forward_avg_a": ("正向平均电流", "A", "k_i", "正向平均电流"),
    "forward_rms_a": ("正向有效值电流", "A", "k_i", "正向有效值电流能力"),
    "inductor_peak_a": ("电感峰值电流", "A", "k_sat", "饱和电流"),
    "winding_rms_a": ("绕组有效值电流", "A", "k_winding", "绕组热额定电流"),
    "winding_peak_a": ("绕组峰值电流", "A", None, None),
    "dc_a": ("直流分量", "A", None, None),
    "ripple_pp_a": ("电流峰峰纹波", "A", None, None),
    "cap_peak_v": ("最高电压（绝对值）", "V", "k_cap_v", "额定耐压"),
    "ripple_rms_a": ("去直流纹波电流 RMS", "A", "k_ripple", "额定纹波电流"),
    "ripple_pp_v": ("电压峰峰纹波", "V", None, None),
    "volt_seconds": ("绕组磁链摆幅", "V·s", None, None),
    "avg_w": ("平均耗散功率", "W", "k_power", "连续额定功率"),
    "peak_w": ("峰值耗散功率", "W", None, None),
}
SWITCH_METRICS = ("blocking_v", "peak_a", "device_peak_a", "rms_a", "avg_a", "body_peak_a", "body_time_s",
                  "frequency_hz")
# The numerical node capacitance (transient.node_capacitance, spice.py Cnum_<net>) sits from every net to ground.
# A switch that closes within one solver step (ngspice's SW, a timed switch, a logic-driven gate) charges or
# discharges the ones on its nodes through its on-resistance in picoseconds: on the 12-08 supercap trial run
# choose_parts read 2.9 kA through Q2 at a 5 A point (99.8 % from 330 pF node capacitors by the local diagnosis)
# and refused every part; the synchronous buck template with 330 pF reads 2.5 kA against 8.7 A without.  Through
# switches that are on and through resistors, the capacitors of the nodes further along charge through it too
# (12-05 supercap: the back-to-back isolation pair Q9/Q10 and the bank switch Ksc in series, Q9 read 1.9 kA and
# its own two nodes explained 1.5 kA; Q7 read 2.8 kA, 207 A of it into the node behind the 3 mOhm shunt Rsd).
# So the current of the numerical capacitor of every switch and resistor terminal is recorded, and on each side of
# a switch, connected nodes give alternative cuts. Measured competing feeds limit the capacitor current
# attributable to the switch in each cut (device_current). The raw peak stays as read.
BY_KIND = {
    **dict.fromkeys(SWITCHES, SWITCH_METRICS),
    **dict.fromkeys(RECTIFIERS, ("reverse_v", "forward_peak_a", "forward_avg_a", "forward_rms_a")),
    "L": ("inductor_peak_a", "winding_rms_a", "dc_a", "ripple_pp_a"),
    "C": ("cap_peak_v", "ripple_rms_a", "ripple_pp_v"),
    "transformer": ("winding_peak_a", "winding_rms_a", "volt_seconds"),
    "R": ("avg_w", "peak_w"),
}


def settings(window, factors):
    match = re.fullmatch(r"last:([1-9]\d{0,8})", window) if isinstance(window, str) else None
    if not match:
        raise ValueError("窗口格式为 last:N，N 为正整数。")
    if factors is None:
        factors = {}
    if not isinstance(factors, dict) or factors.keys() - FACTORS.keys():
        raise ValueError("未知降额系数。支持 " + ", ".join(FACTORS))
    result = {}
    for key, (default, source, url) in FACTORS.items():
        value = factors.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 1:
            raise ValueError(f"{key} 须为不小于 1 的有限倍数。")
        result[key] = dict(value=value, default=default, source=source, url=url)
    return int(match[1]), result


class DeviceTrace:
    """Request only branches emitted by the selected physical device models."""

    def __init__(self, with_losses=False, numerical=False):
        """``numerical``: also record the numerical node capacitor current on each switch terminal (device_peak_a;
        the stress table and choose_parts) -- other captures keep their decks as they were."""
        self.with_losses = with_losses
        self.numerical = numerical
        self.vectors = {}
        self.rows = []
        self.unavailable = {}

    def capture(self, layout, names, node, loop):
        self.layout = layout
        transient = layout.extra["simulation"].get("transient", {})
        numerical = self.numerical and spice.number(transient.get("node_capacitance", 0) or 0,
                                                    "transient.node_capacitance") > 0
        # Signed branch endpoints and node capacitor currents are used only for the numerical-capacitance check.
        self.numerical_terminals = None
        switch_nets, resistor_nets = {}, []
        # (ref, diode current key, terminal voltage key, its sign, model, [(key holding coef x the current, coef)],
        #  meter: (series meter key, channel key, coef, [(key, sign) of the other branches behind the meter]) with
    #  diode current = coef x (meter - channel + sum(sign x branch)), or None)
        self.diode_checks = []
        self.diode_repairs = {}
        mapping = layout.extra.get("model_mapping", {})
        components = layout.extra["simulation"]["components"]
        averaged = loop.averaged if loop else {}
        self.averaged = {*averaged, *(lo for lo, _ in averaged.values())}
        # an averaged leg: its current, duty and DC-link voltage (line-frequency legs are costed from these)
        self.averaged_legs = {}
        kinds = {e.id: e.kind for e in layout.elements}
        for upper, (lower, out) in averaged.items():
            from .closed_loop import average_duty_node
            hi = ("c", "e") if kinds[upper] == "igbt" else ("s", "d") if kinds[upper] == "pmos" else ("d", "s")
            lo = ("c", "e") if kinds[lower] == "igbt" else ("s", "d") if kinds[lower] == "pmos" else ("d", "s")
            self.averaged_legs[upper] = lower
            self.vectors["avg_i:" + upper] = f"i(Vavg_{names[upper]})"
            self.vectors["avg_d:" + upper] = f"v({average_duty_node(loop, out, names[upper])})"
            self.vectors["avg_v:" + upper] = spice._voltage_vector(node(f"{upper}.{hi[0]}"), node(f"{lower}.{lo[1]}"))
        for element in layout.elements:
            ref, kind = element.id, element.kind
            if kind == "port":
                continue
            name = names[ref]
            def pin(p):
                return node(f"{ref}.{p}")
            def voltage(a, b):
                return spice._voltage_vector(pin(a), pin(b))
            if kind == "R" and numerical:
                resistor_nets.append((pin("a"), pin("b")))
            if kind == "transformer":
                for winding, a, b in windings(element):
                    key = f"{ref}:{winding}"
                    self.rows.append((ref, kind, winding))
                    self.vectors["i:" + key] = auto_modes.winding_current(name, winding)
                    # Core volts exclude the drop across explicit primary leakage.
                    self.vectors["v:" + key] = (spice._voltage_vector(f"cd_{name}_p", pin(b))
                                                 if winding == "p" else voltage(a, b))
                continue
            self.rows.append((ref, kind, None))
            if kind not in BY_KIND or ref in self.averaged:
                continue
            if kind in SWITCHES:
                pins = ("c", "e") if kind == "igbt" else ("d", "s")
                self.vectors["v:" + ref] = voltage(*pins)
                self.vectors["gate:" + ref] = f"v(ctl_{name})"
                self._switch(element, name, mapping.get("switch", {}), components[ref],
                             loop and ref in loop.driven)
                switch_nets[ref] = (pin(pins[0]), pin(pins[1]))
            elif kind in RECTIFIERS:
                self.vectors["v:" + ref] = voltage("a", "b")
                self.vectors["i:" + ref] = (f"@{name.lower()}[id]" if kind == "D"
                                             else f"@bchannel_{name.lower()}[i]")
                if kind == "D":
                    self.diode_checks.append((ref, "i:" + ref, "v:" + ref, 1.0, f"md_{name.lower()}", [], None))
                if kind == "scr":
                    self.vectors["gate:" + ref] = f"v(ctl_{name})"
            elif kind == "L":
                self.vectors["i:" + ref] = f"i({name})"
            elif kind == "C":
                self.vectors["i:" + ref] = f"@{name.lower()}[i]"
                self.vectors["v:" + ref] = voltage("a", "b")
            elif kind == "R":
                # Dissipation in the resistive element, including in an RLC package.
                self.vectors["i:" + ref] = f"@{name.lower()}[i]"
        nets = {net for pair in (*switch_nets.values(), *resistor_nets) for net in pair} - {"0"}
        # deck: "Cnum_<net> <net> 0" for every net; a net name ngspice would not read in an expression: no grouping
        if numerical and switch_nets and all(re.fullmatch(r"[A-Za-z0-9_]+", net) for net in nets):
            for net in sorted(nets):
                self.vectors["cnum:" + net] = f"@cnum_{net.lower()}[i]"     # from the net into the capacitor
            # Bound other feeds with signed terminal currents. A cut touching an unmetered port
            # cannot establish which device supplied the numerical capacitance.
            branches, unmetered = {}, set()
            for element in layout.elements:
                ref, kind = element.id, element.kind
                if kind == "port":
                    continue
                cfg = components[ref]
                pins = None
                if (ref in switch_nets and mapping.get("switch", {}).get("model") != "mosfet"
                        and not any(spice.number(cfg.get(key, 0), ref) for key in ("gate_capacitance", "miller_capacitance"))):
                    branches[ref] = (*switch_nets[ref], kind)
                    pins = ("g",) if "g" in element.pins else ()
                elif kind in ("R", "L", "C", "D") and mapping.get(kind, {}).get("model") != "parasitic":
                    branches[ref] = (node(f"{ref}.a"), node(f"{ref}.b"), kind)
                    pins = [p for p in ("a", "b") if spice.number(cfg.get("reference_" + p, 0), ref)]
                for pin_name in (element.pins if pins is None else pins):
                    unmetered.add(node(f"{ref}.{pin_name}"))
            self.numerical_terminals = {"switches": switch_nets, "resistors": resistor_nets,
                                        "branches": branches, "unmetered": unmetered}
        self.extra_vectors(layout, names, node)
        if not self.vectors:
            self.vectors["time"] = "time"
        dependencies = set()
        for expr in self.vectors.values():
            dependencies.update(re.findall(r"@[^\s()+*/]+\[\w+\]|[vi]\([^)]+\)", expr, re.I))
        return sorted(dependencies), auto_modes.trace_commands(self.vectors)

    def extra_vectors(self, layout, names, node):
        """Hook for analyses that need probes beyond the device ratings."""

    def _switch(self, element, name, mapping, cfg, driven):
        ref, kind, part = element.id, element.kind, name.lower()
        contact = spice.continuous_contact(spice.switch_state(cfg, ref), cfg.get("transition", spice.DEFAULT_TRANSITION))
        body = f"@dbody_{part}[id]"
        has_body = element.opts.get("diode", True) is not False
        if mapping.get("model") == "mosfet":
            self.unavailable["body:" + ref] = "LEVEL=1 的本征体二极管与沟道共端，无法独立测得总反向导通。"
        elif has_body:
            self.vectors["body:" + ref] = body
        else:
            self.unavailable["body:" + ref] = "该模型未包含反并联二极管。"
        checked = has_body and mapping.get("model") != "mosfet" and kind in ("nmos", "pmos")
        # anode on the source of an N-channel switch, on the drain of a P-channel one (spice.py)
        coef = 1.0 if kind == "pmos" else -1.0
        if mapping or kind == "igbt":
            self.vectors["i:" + ref] = f"i(Vsense_{name})"
            metered = False
            if self.with_losses and mapping.get("model") != "mosfet":
                branch = "bchannel"
                if mapping.get("model") == "ideal_switch":
                    branch = "bmap" if "g" in element.pins or contact else "smap"
                self.vectors["channel:" + ref] = f"@{branch}_{part}[i]"
                metered = True
            if checked:
                # the 0 V meter in series with the device carries every branch behind it: the channel, the body
                # diode, the output capacitance and the snubber, and the Miller capacitance brings the gate's
                # current in there (spice.py, model_mapping.switch_lines).  What the diode carried is the meter
                # less all the others (12-06 review: Coss's 0.5 A was counted as diode current)
                others = []
                if metered:
                    for key, probe, sign, present in (
                            ("coss:", f"@coss_{part}[i]", -1.0, spice.number(cfg.get("output_capacitance", 0), ref)),
                            ("snub:", f"@rsnub_{part}[i]", -1.0, spice.number(cfg.get("snubber_resistance", 0), ref)),
                            ("miller:", f"@cmiller_{part}[i]", 1.0, "g" in element.pins
                             and spice.number(cfg.get("miller_capacitance", 0), ref))):
                        if present:
                            self.vectors[key + ref] = probe
                            others.append((key + ref, sign))
                self.diode_checks.append((ref, "body:" + ref, "v:" + ref, coef, f"mbody_{part}", [],
                                          ("i:" + ref, "channel:" + ref, coef, others) if metered else None))
            return
        if checked:
            self.diode_checks.append((ref, "body:" + ref, "v:" + ref, coef, f"mbody_{part}", [("i:" + ref, coef)], None))
        # The loss vector must name the channel actually emitted by the deck.
        behavioural = "g" in element.pins or driven or contact
        channel = auto_modes.switch_channel(name, behavioural)
        if self.with_losses:
            self.vectors["channel:" + ref] = channel
        # Signed drain terminal current, including the parallel branches in this deck.
        terms = [channel]
        if has_body:
            terms.extend(["+" if kind == "pmos" else "-", body])
        if spice.number(cfg.get("output_capacitance", 0), ref):
            terms.extend(["+", f"@coss_{part}[i]"])
        if spice.number(cfg.get("snubber_resistance", 0), ref):
            terms.extend(["+", f"@rsnub_{part}[i]"])
        if "g" in element.pins and spice.number(cfg.get("miller_capacitance", 0), ref):
            terms.extend(["-", f"@cmiller_{part}[i]"])
        self.vectors["i:" + ref] = " ".join(terms)


EDGE_WINDOW_ABS_S = 1e-11       # 10 ps: absorbs sub-fs..few-ps SPICE simultaneous-crossing interpolation jitter
EDGE_WINDOW_RTOL = 1e-12        # absorbs IEEE-754 double & window-endpoint rounding at large t (e.g. 100 s -> 0.1 ns)
EDGE_WINDOW_MAX_S = 1e-10       # 100 ps hard ceiling: keeps >= 1 ns offsets at least 10x outside on late windows
EDGE_WINDOW_SPAN_FRAC = 1e-6    # never exceed 1 ppm of the window length (protects very small spans)


def edge_window_tol(start: float, end: float) -> float:
    """Numerical boundary slack for matching interpolated crossing timestamps to [start, end].

    Simultaneous comparator/gate crossings in ngspice can differ by sub-femtosecond to picosecond
    amounts due to Newton-Raphson voltage residuals (vntol/reltol projected across a transient
    step dt -- e.g. 0.19 fs observed at t = 12 ms, dt = 23 ns; up to ~5 ps at vntol = 1 uV,
    dt = 1 us) plus IEEE-754 double rounding of timestamps and window bounds. The slack is
    capped at ``EDGE_WINDOW_MAX_S`` (100 ps) as well as 1 ppm of the window span so genuine
    physical phase shifts, deadtimes, and switching offsets (>= 1 ns) always exceed the
    boundary tolerance by at least a factor of ten, even on late windows (e.g. t = 1200 s or
    10000 s).
    """
    span = end - start
    if not (math.isfinite(start) and math.isfinite(end)) or span <= 0.0:
        return 0.0
    scale = max(abs(start), abs(end))
    return min(
        EDGE_WINDOW_MAX_S,
        span * EDGE_WINDOW_SPAN_FRAC,
        max(EDGE_WINDOW_ABS_S, EDGE_WINDOW_RTOL * scale),
    )


def edge_window_bounds(start: float, end: float) -> tuple[float, float]:
    """Return (start - tol, end + tol) for edge-timestamp window membership checks."""
    tol = edge_window_tol(start, end)
    return start - tol, end + tol


def rising_edges(times, values, threshold=.5):
    return [ta + (threshold - a) * (tb - ta) / (b - a)
            for ta, tb, a, b in zip(times, times[1:], values, values[1:]) if a <= threshold < b]


def last_cycles(edges, cycles, stop):
    candidates = []
    for ref, ticks in edges.items():
        if len(ticks) > cycles and stop - ticks[-1] <= 1.5 * (ticks[-1] - ticks[-2]):
            candidates.append((ticks[-1] - ticks[-cycles-1], ref))
    if not candidates:
        return dict(cycles=cycles, start_s=None, end_s=None, reference=None,
                    reason=f"末段没有可观察到的 {cycles} 个完整开关周期。")
    _, ref = min(candidates)
    ticks = edges[ref]
    return dict(cycles=cycles, start_s=ticks[-cycles-1], end_s=ticks[-1], reference=ref, reason=None)


def flux_swing(times, voltage):
    """Range of the integral of piecewise-linear winding voltage, including interior extrema."""
    flux = low = high = 0.
    for ta, tb, a, b in zip(times, times[1:], voltage, voltage[1:]):
        dt = tb - ta
        if a * b < 0:
            turning = flux + .5 * a * dt * (a / (a - b))
            low, high = min(low, turning), max(high, turning)
        flux += .5 * (a + b) * dt
        low, high = min(low, flux), max(high, flux)
    return high - low


def _group(start, links, stop):
    """The nets joined to ``start`` through ``links`` ({net: {net, ...}}), never ground or ``stop`` (the switch's
    other terminal): a link to either stays on the group's boundary, so Kirchhoff's law over the group holds."""
    if start == "0":
        return set()
    seen, todo = {start}, [start]
    while todo:
        for other in links.get(todo.pop(), ()):
            if other not in seen and other not in ("0", stop):
                seen.add(other)
                todo.append(other)
    return seen


def device_current(ref, current, data, numerical):
    """Remove only capacitor current that the target must carry, even if every competing feed
    at the boundary serves the numerical capacitors first. Each terminal and each larger cut
    (through conducting switches, then resistors as well) gives a conservative bound."""
    i = np.asarray(current, dtype=float)
    if "branches" not in numerical:
        return i  # no terminal-current evidence for competing feeds
    switches = numerical["switches"]
    first, second = switches[ref]
    others = [(r, a, b) for r, (a, b) in switches.items() if r != ref and "gate:" + r in data]
    on = (np.column_stack([np.asarray(data["gate:" + r], dtype=float) > 0.5 for r, _, _ in others])
          if others else np.zeros((len(i), 0), dtype=bool))
    patterns, inverse = np.unique(on, axis=0, return_inverse=True)
    inverse = np.asarray(inverse).reshape(-1)
    branches = numerical["branches"]
    best = np.abs(i)
    for k, pattern in enumerate(patterns):
        rows = inverse == k
        current = i[rows]
        magnitude = np.abs(current)
        bound = magnitude.copy()
        closed = {r: (a, b) for (r, a, b), on_ in zip(others, pattern) if on_}
        seen = set()
        for edges in ((), closed.values(), [*closed.values(), *numerical["resistors"]]):
            links = {}
            for a, b in edges:
                links.setdefault(a, set()).add(b)
                links.setdefault(b, set()).add(a)
            for start, stop, sign in ((first, second, -1), (second, first, 1)):
                group = frozenset(_group(start, links, stop))
                if not group or (sign, group) in seen or group.intersection(numerical["unmetered"]):
                    continue
                seen.add((sign, group))
                direction = sign * np.sign(current)
                cap = direction * sum(np.asarray(data["cnum:" + n])[rows] for n in group)
                credit = cap.copy()
                for other, (a, b, kind) in branches.items():
                    if other == ref or (a not in group and b not in group):
                        continue
                    if a in group and b in group and (kind == "R" or other in closed):
                        continue  # measured transport within this cut, not an external feed
                    amps = data.get("i:" + other)
                    if amps is None:
                        break
                    flow = direction * np.asarray(amps)[rows]
                    if a in group:
                        credit -= np.maximum(-flow, 0.)
                    if b in group:
                        credit -= np.maximum(flow, 0.)
                else:
                    residual = np.maximum(np.abs(magnitude - cap), magnitude - credit)
                    bound = np.minimum(bound, residual)
        best[rows] = bound
    return np.sign(i) * best


def measurements(ref, kind, times, data, edges, cfg, numerical=None):
    """Values and peak times on this one window; absent signals stay absent.  ``numerical``: the switches'
    terminal nets with numerical node capacitor currents recorded (DeviceTrace.numerical_terminals)."""
    values, peaks = {}, {}
    def peak(key, samples, transform=abs):
        i = max(range(len(samples)), key=lambda j: transform(samples[j]))
        values[key], peaks[key] = transform(samples[i]), times[i]
    current, voltage = data.get("i:" + ref), data.get("v:" + ref)
    if kind in SWITCHES:
        if voltage is not None:
            peak("blocking_v", voltage)
        if current is not None:
            peak("peak_a", current)
            if numerical and ref in numerical["switches"]:
                peak("device_peak_a", device_current(ref, current, data, numerical))
            values.update(avg_a=mean(times, current), rms_a=math.sqrt(mean(times, current, square=True)))
        body = data.get("body:" + ref)
        if body is not None:
            peak("body_peak_a", body, lambda v: max(0., v))
            values["body_time_s"] = positive_moments(times, body, BODY_THRESHOLD_A)[0]
        ticks = edges.get(ref, ())
        lo, hi = edge_window_bounds(times[0], times[-1])
        a, b = bisect_left(ticks, lo), bisect_right(ticks, hi)
        if b - a >= 2:
            values["frequency_hz"] = (b - a - 1) / (ticks[b-1] - ticks[a])
    elif kind in RECTIFIERS:
        if voltage is not None:
            peak("reverse_v", voltage, lambda v: max(0., -v))
        if current is not None:
            peak("forward_peak_a", current, lambda v: max(0., v))
            _, charge, square = positive_moments(times, current)
            duration = times[-1] - times[0]
            values.update(forward_avg_a=charge / duration, forward_rms_a=math.sqrt(square / duration))
    elif kind in {"L", "transformer"}:
        if current is not None:
            peak("inductor_peak_a" if kind == "L" else "winding_peak_a", current)
            values["winding_rms_a"] = math.sqrt(mean(times, current, square=True))
            if kind == "L":
                values.update(dc_a=mean(times, current), ripple_pp_a=max(current) - min(current))
        if kind == "transformer" and voltage is not None:
            values["volt_seconds"] = flux_swing(times, voltage)
    elif kind == "C":
        if voltage is not None:
            peak("cap_peak_v", voltage)
            values["ripple_pp_v"] = max(voltage) - min(voltage)
        if current is not None:
            dc = mean(times, current)
            ac = array("d", (x - dc for x in current))
            values["ripple_rms_a"] = math.sqrt(mean(times, ac, square=True))
    elif kind == "R" and current is not None:
        resistance = spice.number(cfg["value"], ref)
        peak("peak_w", current, lambda i: resistance * i**2)
        values["avg_w"] = resistance * mean(times, current, square=True)
    return values, peaks


DIODE_MODEL = re.compile(r"^\.model\s+(\S+)\s+D\(([^)]*)\)", re.I | re.M)


def _diode_params(text):
    """{model name: (IS, N, RS)} of the deck's diode models."""
    out = {}
    for name, body in DIODE_MODEL.findall(text):
        given = {k.lower(): v for k, v in re.findall(r"(\w+)\s*=\s*([^\s)]+)", body)}
        try:
            out[name.lower()] = (float(given.get("is", "1e-14")), float(given.get("n", "1")), float(given.get("rs", "0")))
        except ValueError:
            continue
    return out


def repair_diode_states(trace, deck, times, data):
    """Diode currents that the diode cannot carry at its own terminal voltage: read off the series meter, or
    left unconfirmed.

    With a loose tolerance ngspice may accept a time point whose diode state is not converged: on 12-05 a
    body diode read 1.35 MA at 0.78 V across it (junction state 0.90 V, above the terminal voltage), while a
    0 V meter in series read -11.6 A and the bus, inductor and other switch agreed with that.  At terminal
    voltage V the diode carries I = IS*(exp((V - I*RS)/(N*Vt)) - 1); a sample above 1.5 times that (and
    0.1 A) is not a current the circuit carried (a converged one is within the solver's tolerance of it).

    Where the device has a 0 V meter in series and its channel is probed (a switch mapped to a datasheet
    model, as efficiency_estimate and a stress table with device data run it), the diode carried the meter's
    current less the channel's, and that is what such a sample takes when the diode can carry it there.
    Otherwise nothing in the record says what flowed: the samples stay as read and the device is unconfirmed
    (trace.diode_repairs[ref]["unconfirmed"], with the stretch), so that its stress and losses over that stretch
    are not given as numbers.  A line between the neighbours is no answer: a freewheeling pulse whose samples are
    all unconverged lies between two off states, and the line erased it (review of PR #422, 12-06)."""
    checks = getattr(trace, "diode_checks", None)
    if not checks:
        return
    from .simulation_export import THERMAL_VOLTAGE
    params = _diode_params(deck.text)
    for ref, key, vkey, sign, model, sums, meter in checks:
        if model not in params or key not in data or vkey not in data:
            continue
        IS, N, RS = params[model]
        current, volts = data[key], data[vkey]

        def carried(v):
            """The most this diode carries at terminal voltage v: I = IS*(exp((v - I*RS)/(N*Vt)) - 1), by bisection."""
            hi = IS * math.expm1(min(v / (N * THERMAL_VOLTAGE), 700.0))
            if RS > 0:
                hi = min(hi, max(v, 0.0) / RS)
                lo = 0.0
                for _ in range(60):
                    mid = 0.5 * (lo + hi)
                    if mid < IS * math.expm1(min((v - mid * RS) / (N * THERMAL_VOLTAGE), 700.0)):
                        lo = mid
                    else:
                        hi = mid
            return hi

        def possible(amps, v):
            return amps <= 0.1 or amps <= 1.5 * carried(v) + 0.1

        bad = [k for k in range(len(current)) if not possible(current[k], sign * volts[k])]
        if not bad:
            continue
        reported = max(current[k] for k in bad)
        span = f"{len(bad)} 个采样点（{times[bad[0]]:.7g}～{times[bad[-1]]:.7g} s）"
        why = (f"二极管电流读数超过它在该端电压下最多能流过的电流（报告值最大 {reported:.3g} A），"
               "是求解器在容差内接受了没收敛的状态")
        record = {"samples": len(bad), "first_s": times[bad[0]], "last_s": times[bad[-1]], "reported_max_a": reported,
                  "stretches": _stretches(times, bad)}
        if meter and all(k in data for k in (meter[0], meter[1], *(key for key, _ in meter[3]))):
            total, channel, coef, others = data[meter[0]], data[meter[1]], meter[2], meter[3]
            read = {k: coef * (total[k] - channel[k] + sum(sign * data[key][k] for key, sign in others)) for k in bad}
            if all(possible(amps, sign * volts[k]) for k, amps in read.items()):
                for k, amps in read.items():
                    current[k] = amps
                record.update(source="meter", note=(f"{ref}：{span}{why}；这几点按串联电流表读数减去沟道和其他并联支路（输出电容、吸收、米勒）的电流取值"
                                                    f"（最大 {max(read.values()):.3g} A）。收紧 transient.gear_reltol 或 "
                                                    "reltol（如 1m）可以消除"))
                trace.diode_repairs[ref] = record
                continue
        record.update(unconfirmed=True, note=(f"{ref}：{span}{why}，又没有串联电流表可核对，这段时间里该器件的电流、"
                                              "应力和损耗未确认。收紧 transient.gear_reltol 或 reltol（如 1m）重跑"))
        trace.diode_repairs[ref] = record


def _stretches(times, bad):
    """Each run of unconverged samples as (the good sample before it, the good sample after it): what flowed
    between those is not known either.  None where the run reaches the record's end."""
    out, first = [], None
    for n, k in enumerate(bad):
        first = k if first is None else first
        if n + 1 == len(bad) or bad[n + 1] != k + 1:
            out.append((times[first - 1] if first > 0 else None, times[k + 1] if k + 1 < len(times) else None))
            first = None
    return out


def unconfirmed(trace, ref, start, end):
    """The note when ``ref``'s currents over [start, end] hold samples repair_diode_states could not confirm:
    only a window that reaches into one of its unconverged stretches (12-06 review: bad samples at 1 ms
    and 5 ms took a clean 2-4 ms window with them)."""
    got = (getattr(trace, "diode_repairs", None) or {}).get(ref)
    if not got or not got.get("unconfirmed"):
        return None
    for lo, hi in got.get("stretches") or [(None, None)]:
        if (hi is None or start < hi) and (lo is None or end > lo):
            return got["note"]
    return None


CURRENT_METRICS = ("peak_a", "device_peak_a", "rms_a", "avg_a", "body_peak_a", "body_time_s", "forward_peak_a",
                   "forward_avg_a", "forward_rms_a")


def _read(path, trace, deck, start=0.0):
    """Device probes over [start, stop]; start is fine_start for a continued run's record segment."""
    if spice.capture_start(deck) and not start:
        raise ValueError("这项分析要从 0 开始的器件探针，不能和 fine_start 或长时间分段续跑一起用。")
    times = array("d")
    data = {key: array("d") for key in trace.vectors}
    columns = [times, *data.values()]
    for row in auto_modes.trace_rows(path, data):
        for column, value in zip(columns, row):
            column.append(value)
    if (len(times) < 2 or times[0] > start + deck.step * .011
            or not math.isclose(times[-1], deck.stop, rel_tol=1e-9, abs_tol=1e-15)):
        raise ValueError("器件探针没有覆盖完整瞬态。")
    repair_diode_states(trace, deck, times, data)
    return times, data


def step_peaks(trace, times, data, steady, rows):
    """Compare an explicit source transition with the last cycles, separately from startup."""
    events = []
    for ref, cfg in trace.layout.extra["simulation"]["components"].items():
        wave = cfg.get("wave", {})
        if wave.get("kind") == "step":
            events.append((spice.number(wave["delay"], ref), ref))
    times_of_events = sorted({t for t, _ in events} | {times[-1]})
    results = []
    for start, source in sorted(events):
        end = next((t for t in times_of_events if t > start), times[-1])
        if steady["start_s"] is not None and start < steady["start_s"] < end:
            end = steady["start_s"]
        start = max(start, times[0])
        if start >= end:
            continue
        peaks = []
        for row in rows:
            if row["kind"] != "L":
                continue
            ref = row["ref"]
            metric = row["metrics"]["inductor_peak_a"]
            if metric["full"] is None:
                peaks.append(dict(ref=ref, peak_a=None, at_s=None, steady_peak_a=metric["steady"],
                                  difference_a=None, difference_pct=None, reason=metric["full_reason"]))
                continue
            t, amps = interval(times, data["i:" + ref], start, end)
            idx = max(range(len(t)), key=lambda i: abs(amps[i]))
            peak = abs(amps[idx])
            baseline = metric["steady"]
            reason = steady["reason"]
            if steady["start_s"] is not None and steady["start_s"] <= start:
                baseline, reason = None, "稳态窗口未完整落在阶跃之后。"
            peaks.append(dict(ref=ref, peak_a=peak, at_s=t[idx], steady_peak_a=baseline,
                              difference_a=None if baseline is None else peak - baseline,
                              difference_pct=None if not baseline else 100 * (peak / baseline - 1),
                              comparison_reason=reason or ("稳态峰值为零。" if baseline == 0 else None)))
        results.append(dict(source=source, start_s=start, end_s=end, inductors=peaks))
    return results


def analyse(trace, times, data, cycles, factors):
    edges = {key[5:]: rising_edges(times, values) for key, values in data.items() if key.startswith("gate:")}
    steady = last_cycles(edges, cycles, times[-1])
    windows = {"full": dict(start_s=times[0], end_s=times[-1]), "steady": steady}
    samples = {"full": (times, data)}
    if not steady["reason"]:
        start, end = steady["start_s"], steady["end_s"]
        tail = {key: interval(times, values, start, end)[1] for key, values in data.items()}
        stamps = [start, *times[bisect_right(times, start):bisect_left(times, end)], end]
        samples["steady"] = stamps, tail
    rows = []
    comps = trace.layout.extra["simulation"]["components"]
    for ref, kind, winding in trace.rows:
        key = f"{ref}:{winding}" if winding else ref
        row = dict(ref=ref, kind=kind, winding=winding, metrics={})
        rows.append(row)
        if kind not in BY_KIND:
            row["reason"] = f"{kind} 未定义选型指标。"
            continue
        averaged = "平均桥臂模型没有逐管开关波形。" if ref in trace.averaged else None
        numerical = getattr(trace, "numerical_terminals", None)
        measured = {w: measurements(key, kind, ts, ys, edges, comps[ref], numerical) for w, (ts, ys) in samples.items()}
        doubt = {w: unconfirmed(trace, ref, ts[0], ts[-1]) for w, (ts, _) in samples.items()}
        if any(doubt.values()):
            row["unconfirmed"] = next(n for n in doubt.values() if n)
        for metric in BY_KIND[kind]:
            if metric == "device_peak_a" and not (numerical and ref in numerical["switches"]):
                continue        # no numerical node capacitance: the table stays as it was
            label, unit, factor, rating = METRICS[metric]
            item = dict(label=label, unit=unit)
            for w in windows:
                vals, peaks = measured.get(w, ({}, {}))
                value = vals.get(metric)
                if metric in CURRENT_METRICS and doubt.get(w):
                    # samples of an unconverged diode state with nothing to check them against: no number
                    value = None
                    item[w + "_reason"] = doubt[w]
                item[w] = value
                if value is None and not item.get(w + "_reason"):
                    reason = (w == "steady" and steady["reason"]) or averaged
                    if not reason and metric in ("body_peak_a", "body_time_s"):
                        reason = trace.unavailable.get("body:" + ref)
                    if metric == "frequency_hz":
                        reason = reason or "窗口内不足两个门极上升沿。"
                    item[w + "_reason"] = reason or f"模型未提供计算{label}的测量信号。"
                elif metric in peaks:
                    item[w + "_at_s"] = peaks[metric]
            if factor:
                item.update(rating=rating, factor=factor, minimum=None)
                available = [item[w] for w in windows if item[w] is not None]
                # a switch on a switching leg keeps its rating check when another leg is averaged;
                # a passive part's ripple is only resolved when no leg is averaged
                unresolved = averaged if kind in SWITCHES or kind == "D" else trace.averaged
                doubted = next((doubt[w] for w in windows if metric in CURRENT_METRICS and doubt.get(w)), None)
                if available and not unresolved and not doubted:
                    item["minimum"] = max(available) * factors[factor]["value"]
                elif unresolved:
                    item["rating_reason"] = "平均桥臂未解析开关纹波，请用逐开关模型核对额定值。"
                elif doubted:
                    item["rating_reason"] = doubted
            row["metrics"][metric] = item
    return dict(format="circuit-drawer.stress/1", circuit=trace.layout.name, windows=windows, rows=rows,
                source_steps=step_peaks(trace, times, data, steady, rows),
                samples=len(times), factors=factors, body_threshold_a=BODY_THRESHOLD_A, note=NOTE)


def run(layout, *, window="last:8", factors=None, profile="ieee-single", base_dir=None,
        ngspice=None, timeout=180, should_stop=None, power_file=None, workspace_root=None):
    since = time.monotonic()
    cycles, factors = settings(window, factors)
    if power_file is not None and not isinstance(power_file, (str, Path)):
        raise ValueError("器件数据配置须为文件路径。")
    trace = DeviceTrace(with_losses=bool(power_file), numerical=True)
    deck = spice.make_deck(layout, profile, base_dir, capture=trace.capture)
    engine = spice.executable(ngspice)
    if not engine:
        raise ValueError("未找到 ngspice，请指定 ngspice 可执行文件。")
    from .probe_records import probed
    with probed(deck, trace, engine, timeout, prefix="cd_stress_", should_stop=should_stop, since=since) as made:
        made.inspect(deck)
        times, data = _read(made.states, trace, deck)
    result = analyse(trace, times, data, cycles, factors)
    result["device_probes"] = made.about()
    if trace.diode_repairs:
        result["numeric_repairs"] = [r["note"] for r in trace.diode_repairs.values()]
    if power_file:
        from .stress_losses import evaluate
        path = Path(base_dir or ".") / power_file
        result["losses"] = evaluate(path, workspace_root, trace, times, data)
    result["deck_sha256"] = hashlib.sha256(deck.text.encode("ascii")).hexdigest()
    return result


def _number(value):
    return "—" if value is None else f"{value:.6g}"


def markdown(report):
    from .probe_records import solver_lines
    full, tail = report["windows"]["full"], report["windows"]["steady"]
    window = tail["reason"] or (f"取 {tail['reference']} 最后 {tail['cycles']} 个完整周期，"
                                f"{_number(tail['start_s'])}–{_number(tail['end_s'])} s")
    lines = [f"# {report['circuit']} 器件应力与选型表", "",
             f"全程 {_number(full['start_s'])}–{_number(full['end_s'])} s。稳态窗口{window.rstrip('。')}。"
             f"反并联二极管导通阈值 {_number(report['body_threshold_a'])} A。", *solver_lines(report), "",
             "| 器件 | 指标 | 单位 | 稳态窗口 | 全程 | 全程峰值时刻 (s) | 推荐额定下限 |",
             "|---|---|---|---:|---:|---:|---|"]
    for row in report["rows"]:
        ref = row["ref"] + (":" + row["winding"] if row["winding"] else "")
        if "reason" in row:
            lines.append(f"| {ref} | {row['reason']} | | | | | |")
        for m in row["metrics"].values():
            steady = m.get("steady_reason") or _number(m["steady"])
            whole = m.get("full_reason") or _number(m["full"])
            minimum = (f"{m['rating']} ≥ {_number(m['minimum'])}" if m.get("minimum") is not None
                       else m.get("rating_reason", ""))
            lines.append(f"| {ref} | {m['label']} | {m['unit']} | {steady} | {whole} | "
                         f"{_number(m.get('full_at_s'))} | {minimum} |")
    if report["source_steps"]:
        lines.extend(["", "| 阶跃源 | 观察区间 (s) | 电感 | 阶跃后峰值 (A) | 时刻 (s) | 对稳态峰值差 (A) | 差值 (%) |",
                      "|---|---|---|---:|---:|---:|---:|"])
        for event in report["source_steps"]:
            for peak in event["inductors"]:
                lines.append(f"| {event['source']} | {_number(event['start_s'])}–{_number(event['end_s'])} | "
                             f"{peak['ref']} | {peak.get('reason') or _number(peak['peak_a'])} | {_number(peak['at_s'])} | "
                             f"{_number(peak['difference_a'])} | {peak.get('comparison_reason') or _number(peak['difference_pct'])} |")
    lines.extend(["", "| 系数 | 实际倍数 | 默认值出处及适用范围 |", "|---|---:|---|"])
    for key, f in report["factors"].items():
        lines.append(f"| {key} | {_number(f['value'])} | {f['source']} [出处]({f['url']}) |")
    if "losses" in report:
        losses = report["losses"]
        lines.extend(["", "## 末周期器件损耗与热阻估温", "",
                      ("演示数据。 " if losses["demo"] else "") + (losses.get("reason") or losses["source"]),
                      "", "| 器件 | 型号 | 导通 (W) | 开关 (W) | 器件内合计 (W) | 壳温 (°C) | 估算结温 (°C) | 说明 |",
                      "|---|---|---:|---:|---:|---:|---:|---|"])
        for row in losses["rows"]:
            note = row.get("reason") or row.get("temperature_reason", "")
            lines.append(f"| {row['ref']} | {row.get('model', {}).get('part', '—')} | {_number(row.get('conduction_w'))} | "
                         f"{_number(row.get('switching_w'))} | {_number(row.get('total_w'))} | "
                         f"{_number(row.get('operating', {}).get('tc'))} | {_number(row.get('tj_c'))} | {note} |")
        lines.extend(["", losses["note"]])
    return "\n".join([*lines, "", report["note"], ""])


def write_csv(report, stream):
    fields = ["record", "ref", "kind", "winding", "metric", "label", "unit", "steady", "full", "steady_at_s", "full_at_s",
              "steady_reason", "full_reason", "rating", "minimum", "factor", "multiplier", "factor_source", "rating_reason",
              "step_source", "step_start_s", "step_end_s", "step_peak_a", "step_at_s", "difference_a", "difference_pct",
              "start_s", "end_s", "default", "note"]
    if "losses" in report:
        fields.extend(["part", "conduction_w", "switching_w", "gate_w", "total_w", "tc_c", "tj_c"])
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    for row in report["rows"]:
        identity = {k: row[k] for k in ("ref", "kind", "winding")}
        identity["record"] = "measurement"
        if "reason" in row:
            writer.writerow({**identity, "steady_reason": row["reason"], "full_reason": row["reason"]})
        for key, m in row["metrics"].items():
            factor = report["factors"].get(m.get("factor"), {})
            writer.writerow({**identity, "metric": key, **m, "multiplier": factor.get("value"),
                             "factor_source": factor.get("url")})
    for event in report["source_steps"]:
        for peak in event["inductors"]:
            writer.writerow(dict(record="source_step", ref=peak["ref"], kind="L", metric="source_step_peak_a", unit="A",
                                 steady=peak["steady_peak_a"], step_source=event["source"],
                                 step_start_s=event["start_s"], step_end_s=event["end_s"],
                                 step_peak_a=peak["peak_a"], step_at_s=peak["at_s"],
                                 difference_a=peak["difference_a"], difference_pct=peak["difference_pct"],
                                 note=peak.get("reason") or peak.get("comparison_reason")))
    for name, w in report["windows"].items():
        writer.writerow(dict(record="window", metric=name, start_s=w["start_s"], end_s=w["end_s"],
                             ref=w.get("reference"), note=w.get("reason")))
    for key, f in report["factors"].items():
        writer.writerow(dict(record="factor", factor=key, default=f["default"], multiplier=f["value"],
                             factor_source=f["url"], note=f["source"]))
    if "losses" in report:
        losses = report["losses"]
        writer.writerow(dict(record="loss_source", label="演示数据" if losses["demo"] else "",
                             note=losses.get("reason") or losses["source"]))
        writer.writerow(dict(record="loss_note", note=losses["note"]))
        for row in losses["rows"]:
            begin, end = row.get("window_s", (None, None))
            writer.writerow(dict(record="loss", start_s=begin, end_s=end, part=row.get("model", {}).get("part"),
                                 tc_c=row.get("operating", {}).get("tc"),
                                 note=row.get("reason") or row.get("temperature_reason"),
                                 **{k: row.get(k) for k in ("ref", "kind", "conduction_w", "switching_w",
                                                           "gate_w", "total_w", "tj_c")}))
    writer.writerow(dict(record="note", note=report["note"]))


def export(report, parent):
    """Publish the three files together under a fresh name for every invocation."""
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / ("stress-" + uuid4().hex)
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        stage = Path(temp) / "report"
        stage.mkdir()
        (stage / "stress.json").write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")
        (stage / "stress.md").write_text(markdown(report), encoding="utf-8")
        with (stage / "stress.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            write_csv(report, stream)
        stage.rename(target)
    return [str(target / name) for name in ("stress.json", "stress.csv", "stress.md")]


LINE_LEG_MID_FRACTION = 0.05


def averaged_leg_point(trace, times, data, ref, start=None, end=None):
    """Conduction point of a switch on an averaged leg over [start, end] (default: the whole capture).

    The upper switch carries the leg current for the duty d, the lower one for 1 - d, so the mean
    square current is mean(d i^2) or mean((1 - d) i^2).  This holds for a line-frequency leg (d is 0
    or 1 except at the zero crossings); a leg that switches at the PWM frequency has switching loss the
    average model cannot give, so the point carries ``reason`` when d sits between 0 and 1 for more than
    5 % of the time."""
    legs = getattr(trace, "averaged_legs", {})
    upper = ref if ref in legs else next((u for u, lo in legs.items() if lo == ref), None)
    if upper is None or "avg_i:" + upper not in data:
        return {"reason": "平均桥臂没有可读的桥臂电流。"}
    start = times[0] if start is None else start
    end = times[-1] if end is None else end
    i = data["avg_i:" + upper]
    d = [min(max(x, 0.0), 1.0) for x in data["avg_d:" + upper]]
    share = d if ref == upper else [1.0 - x for x in d]
    from .parameter_search import interval, mean
    ts, sq = interval(times, [a * b * b for a, b in zip(share, i)], start, end)
    _, mid = interval(times, [1.0 if 0.02 < x < 0.98 else 0.0 for x in d], start, end)
    _, volts = interval(times, data["avg_v:" + upper], start, end)
    fraction = mean(ts, mid)
    point = {"i_rms": math.sqrt(max(mean(ts, sq), 0.0)), "v_block": max(map(abs, volts)),
             "pwm_fraction": fraction, "leg": [upper, legs[upper]], "span_s": [start, end]}
    if fraction > LINE_LEG_MID_FRACTION:
        point["reason"] = (f"平均桥臂的占空比有 {fraction:.0%} 的时间在 0 与 1 之间，是按 PWM 开关的桥臂，"
                           "平均模型给不出开关损耗；这只开关要用开关模型（model switching）")
    return point
