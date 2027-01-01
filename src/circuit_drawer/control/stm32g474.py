"""NUCLEO-G474RE, TIM1 complementary outputs and one injected ADC1 sequence.

Pin/AF assignments: DS12288 LQFP64 pin and alternate-function tables.
COMP/DAC/BKIN signal routing, clock tree and ADC triggers: ST RM0440 rev 9.
"""
from __future__ import annotations

import math
from pathlib import Path
import re

from ..spice import number
from . import codegen

CLOCK = 170_000_000
ADC_CLOCK = CLOCK // 4
ADC_PINS = {1: "PA0", 2: "PA1", 6: "PC0", 7: "PC1", 8: "PC2", 9: "PC3", 15: "PB0"}
SAMPLE_CYCLES = (2.5, 6.5, 12.5, 24.5, 47.5, 92.5, 247.5, 640.5)
PWM_PINS = {1: ("PA8", "PB13"), 2: ("PA9", "PB14"), 3: ("PA10", "PB15")}
# COMP number -> positive input (IO1), internal DAC number/channel, INMSEL
COMP = {1: ("PA1", 3, 1, 4), 2: ("PA7", 1, 2, 5),
        3: ("PA0", 1, 1, 5), 4: ("PB0", 3, 2, 4)}
TEMPLATES = Path(__file__).with_name("g474_project")


def fields(obj, allowed, label):
    if not isinstance(obj, dict) or set(obj) - set(allowed):
        raise ValueError(f"{label} expects fields {', '.join(allowed)}")


def integer(value, choices, label):
    if type(value) is not int or value not in choices:
        raise ValueError(f"{label}: unsupported value {value!r}")
    return value


def sensors_for(mapping):
    sensors = []
    if not isinstance(mapping, dict) or not 1 <= len(mapping) <= 4:
        raise ValueError("adc requires one to four ADC1 injected ranks")
    for name, cfg in mapping.items():
        fields(cfg, ("adc", "channel", "sample_cycles", "v_per_v", "mv_per_a", "offset_v"), name)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or cfg.get("adc") != "ADC1":
            raise ValueError(f"{name}: expected an ADC1 sensor with an identifier")
        ch = integer(cfg.get("channel"), ADC_PINS, name)
        cycles = number(cfg.get("sample_cycles"), name)
        if cycles not in SAMPLE_CYCLES or any(s["channel"] == ch for s in sensors):
            raise ValueError(f"{name}: unsupported sample_cycles or repeated ADC1 channel")
        voltage = "v_per_v" in cfg
        if voltage == ("mv_per_a" in cfg):
            raise ValueError(f"{name}: specify one of v_per_v or mv_per_a")
        gain = number(cfg["v_per_v"], name) if voltage else number(cfg["mv_per_a"], name) / 1000
        offset = number(cfg.get("offset_v", 0), name)
        if gain <= 0 or (voltage and gain > 1) or not 0 <= offset < 3.3:
            raise ValueError(f"{name}: invalid sensor gain or offset")
        sensors.append(dict(name=name, adc="ADC1", channel=ch, pin=ADC_PINS[ch], sample_cycles=cycles,
                            sample_code=SAMPLE_CYCLES.index(cycles), v_per_unit=gain, offset_v=offset,
                            unit="V" if voltage else "A"))
    return sensors


def protections_for(rows, sensors):
    if not isinstance(rows, list) or not rows:
        raise ValueError("protection must list physical trip thresholds")
    trips = []
    for row in rows:
        fields(row, ("sensor", "comp", "limit", "threshold"), "protection")
        comp = integer(row.get("comp"), COMP, "comp")
        key, limit = row.get("sensor"), row.get("limit")
        s = next((s for s in sensors if s["name"] == key), None)
        if s is None or limit not in ("high", "low") or any(t["comp"] == comp for t in trips):
            raise ValueError("protection: unknown sensor, invalid limit or repeated comparator")
        pin, dac, channel, sel = COMP[comp]
        if any(other["pin"] == pin and other is not s for other in sensors):
            raise ValueError(f"COMP{comp} input {pin} is wired to a different ADC sensor")
        level = number(row.get("threshold"), f"{key} threshold")
        codes = (level * s["v_per_unit"] + s["offset_v"]) * 4095 / 3.3
        code = math.floor(codes) if limit == "high" else math.ceil(codes)
        if not 1 <= code <= 4094:
            raise ValueError(f"{key}: threshold outside usable DAC range")
        trips.append(dict(sensor=key, index=sensors.index(s), comp=comp, pin=pin, dac=dac,
                          channel=channel, select=sel, limit=limit, threshold=level, unit=s["unit"], code=code))
    required = {("A", "high"), ("V", "high"), ("V", "low")}
    if not required.issubset((t["unit"], t["limit"]) for t in trips):
        raise ValueError("map overcurrent, overvoltage and undervoltage to hardware comparators")
    for low in (t for t in trips if t["limit"] == "low"):
        if any(t["sensor"] == low["sensor"] and t["limit"] == "high" and t["code"] <= low["code"] for t in trips):
            raise ValueError(f"{low['sensor']}: crossed protection thresholds")
    return trips


def deadtime(ns):
    if ns < 0:
        raise ValueError("dead_time_ns must be nonnegative")
    ticks = math.ceil(ns * CLOCK / 1e9)
    for first, base, step, count in [(0, 0, 1, 128), (128, 128, 2, 64), (192, 256, 8, 32), (224, 512, 16, 32)]:
        offset = max(0, math.ceil((ticks - base) / step))
        if offset < count:
            return first + offset, base + step * offset
    raise ValueError("dead_time_ns outside TIM1 DTG range")


def outputs_for(pl, mapping, circuit):
    outputs = mapping.get("pwm")
    wiring = circuit["closed_loop"].get("outputs", {})
    if (not isinstance(outputs, dict) or not isinstance(wiring, dict) or
            set(outputs) != set(pl.outputs) or set(wiring) != set(outputs)):
        raise ValueError("pwm must map every controller and closed-loop output")
    components = circuit["simulation"]["components"]
    gates, frequencies = set(), set()
    channels = []
    for name, cfg in outputs.items():
        fields(cfg, ("timer", "channel", "complementary", "min", "max"), name)
        ch = integer(cfg.get("channel"), PWM_PINS, name)
        complement = cfg.get("complementary")
        binding = wiring[name]
        if not isinstance(binding, dict) or binding.get("modulation", "pwm") != "pwm":
            raise ValueError(f"{name}: TIM1 requires duty-cycle PWM modulation")
        direct = binding.get("switches", [])
        inverse = binding.get("complement", [])
        if not all(isinstance(group, list) and all(isinstance(g, str) for g in group)
                   for group in (direct, inverse)):
            raise ValueError(f"{name}: switches and complement must be lists of gate IDs")
        if (cfg.get("timer") != "TIM1" or any(c["channel"] == ch for c in channels)
                or type(complement) is not bool or complement != bool(inverse) or not direct):
            raise ValueError(f"{name}: check TIM1 channel and closed-loop complementary wiring")
        for gate in [*direct, *inverse]:
            if gate in gates or gate not in components:
                raise ValueError(f"{name}: repeated or missing switch {gate}")
            gates.add(gate)
            frequencies.add(number(components[gate].get("frequency"), gate))
        lo, hi = number(cfg.get("min"), name), number(cfg.get("max"), name)
        if not 0 <= lo < hi <= 1:
            raise ValueError(f"{name}: require 0 <= min < max <= 1")
        main_pin, n_pin = PWM_PINS[ch]
        channels.append(dict(name=name, channel=ch, pin=main_pin, n_pin=n_pin if complement else None,
                             switches=direct, complement=inverse, min=lo, max=hi))
    if len(frequencies) != 1 or min(frequencies) <= 0:
        raise ValueError("all mapped switches must use the same positive simulation frequency")
    hz = frequencies.pop()
    period = round(CLOCK / hz)
    divisor = round(hz / pl.fs)
    if not 2 <= period <= 65535 or not 1 <= divisor <= 65535 or not math.isclose(hz, divisor * pl.fs, rel_tol=1e-8):
        raise ValueError("code.fs must divide the switching frequency and TIM1 must fit the period")
    return channels, period, divisor, hz


def literal(value):
    text = format(value, ".9g")
    return text + ("f" if "." in text or "e" in text else ".0f")


def project(pl, mapping, circuit):
    fields(mapping, ("target", "clock_hz", "vref_v", "adc_bits", "circuit", "adc", "pwm",
                     "dead_time_ns", "protection", "soft_start"), "firmware")
    if (mapping.get("target"), mapping.get("clock_hz"), mapping.get("vref_v"), mapping.get("adc_bits")) != (
            "stm32g474", CLOCK, 3.3, 12):
        raise ValueError("target requires stm32g474, 170000000 Hz, 3.3 V and 12 ADC bits")
    sensors = sensors_for(mapping.get("adc"))
    trips = protections_for(mapping.get("protection"), sensors)
    pwm, period, divisor, nominal = outputs_for(pl, mapping, circuit)
    ns = number(mapping.get("dead_time_ns"), "dead_time_ns")
    dtg, ticks = deadtime(ns)
    for output in pwm:
        if output["n_pin"]:
            sim_dt = circuit["closed_loop"]["outputs"][output["name"]].get("dead_time")
            if ns <= 0 or (sim_dt is not None and not math.isclose(ns * 1e-9, number(sim_dt, "dead time"))):
                raise ValueError("complementary dead time must be positive and agree with the circuit")
            if 2 * ticks >= period:
                raise ValueError("dead time exceeds usable switching period")
    scan = sum(s["sample_cycles"] + 12.5 for s in sensors) + 3  # ADC trigger synchronisation
    if scan * (CLOCK // ADC_CLOCK) >= period:
        raise ValueError("ADC scan exceeds one PWM period; shorten sample times or reduce frequency")
    for sensor in sensors:
        binding = circuit["closed_loop"].get("inputs", {}).get(sensor["name"], {})
        tau = number(binding.get("filter", 0), f"{sensor['name']} sensor filter")
        if tau < 0:
            raise ValueError("sensor filter time constant must be nonnegative")
        sensor["filter_s"] = tau
        sensor["alpha"] = -math.expm1(-period / (CLOCK * tau)) if tau else 1.0
    known = {s["name"] for s in sensors}
    args = {}
    fixed_limit = 2 ** (31 - pl.q)
    for key in pl.inputs:
        if key in known:
            idx = next(i for i, s in enumerate(sensors) if s["name"] == key)
            s = sensors[idx]
            bounds = [(v - s["offset_v"]) / s["v_per_unit"] for v in (0, 3.3)]
            args[key] = f"fw.value[{idx}]"
        else:
            cfg = circuit["closed_loop"].get("inputs", {}).get(key, {})
            val = number(cfg.get("value"), f"{key}: map an ADC sensor or a closed_loop input value")
            bounds = [val]
            args[key] = literal(val)
        if pl.arith == "fixed" and max(abs(v) for v in bounds) >= fixed_limit:
            raise ValueError(f"{key} exceeds controller Q{pl.q} range")
    soft = mapping.get("soft_start")
    fields(soft, ("input", "time_ms", "from_sensor"), "soft_start")
    ref = soft.get("input")
    ms = number(soft.get("time_ms"), "soft_start.time_ms")
    steps = round(ms * pl.fs / 1000)
    if ref not in args or not 1 <= steps <= 0xffffffff:
        raise ValueError("soft_start needs a controller input and a positive ramp duration")
    start = soft.get("from_sensor")
    if start is not None and (start not in args or start not in known):
        raise ValueError("soft_start.from_sensor must name a sampled control input")
    summary = dict(adc=sensors, protection=trips, pwm=pwm, clock_hz=CLOCK, timer_ticks=period,
                   requested_pwm_hz=nominal, pwm_hz=CLOCK / period, control_hz=CLOCK / (period * divisor),
                   code_fs=pl.fs, control_divider=divisor, dead_time_ns=ticks * 1e9 / CLOCK,
                   soft_start={"input": ref, "steps": steps, "time_ms": ms, "from_sensor": start})
    files = render_project(pl, summary, args, args.get(start, "0.0f"), dtg)
    return files, summary

def render_project(pl, cfg, args, start, dtg):
    sensors, trips, pwm = cfg["adc"], cfg["protection"], cfg["pwm"]
    soft = cfg["soft_start"]
    ref = soft["input"]
    inputs = []
    for key, expr in args.items():
        value = "fw.reference" if key == ref else expr
        if pl.arith == "fixed":
            value = f"input_q({value})"
        inputs.append(f"    in.{codegen.cid(key)} = {value};")
    conversion = ""
    commands = [f"out.{codegen.cid(o['name'])}" for o in pwm]
    if pl.arith == "fixed":
        # The G474 FPU is single precision. Avoid software-double calls in every ISR.
        conversion = f"""static inline int32_t input_q(float x)
{{
    float scaled = x * {literal(2**pl.q)};
    if (scaled >= 2147483648.0f) return INT32_MAX;
    if (scaled <= -2147483648.0f) return INT32_MIN;
    return (int32_t)(scaled + (scaled >= 0.0f ? 0.5f : -0.5f));
}}
"""
        commands = [f"(float){v} * {literal(2**-pl.q)}" for v in commands]

    sensor_rows, adc_table = [], []
    for s in sensors:
        gain = s["v_per_unit"]
        factor = literal(3.3 / (4095 * gain))
        zero = literal(s["offset_v"] / gain)
        sensor_rows.append(f"    {{{s['channel']}, {s['sample_code']}, {factor}, {zero}, {literal(s['alpha'])}}}, /* {s['name']}, {s['pin']} */")
        adc_table.append(f"| {s['name']} | IN{s['channel']} / {s['pin']} | {s['sample_cycles']} | "
                         f"{gain:g} V/{s['unit']} | {s['offset_v']:g} | {s['filter_s'] * 1e6:g} |")
    trip_rows, trip_table = [], []
    for t in trips:
        values = [str(t[k]) for k in ("index", "comp", "dac", "channel", "select", "code")]
        values.append("true" if t["limit"] == "low" else "false")
        trip_rows.append("    {" + ", ".join(values) + "},")
        trip_table.append(f"| {t['sensor']} {t['limit']} | {t['threshold']:g} {t['unit']} | "
                          f"COMP{t['comp']} / {t['pin']} | DAC{t['dac']}_CH{t['channel']} / {t['code']} |")
    pwm_rows, pwm_table = [], []
    for o in pwm:
        paired = "true" if o["n_pin"] else "false"
        pwm_rows.append(f"    {{{o['channel']}, {paired}, {literal(o['min'])}, {literal(o['max'])}}},")
        inverse = f"{o['n_pin']} → {', '.join(o['complement'])}" if o["n_pin"] else "—"
        pwm_table.append(f"| {o['name']} | {o['pin']} → {', '.join(o['switches'])} | {inverse} | "
                         f"{o['min']:g}–{o['max']:g} |")

    tokens = dict(CTL=pl.name, CONVERSION=conversion, PERIOD=cfg["timer_ticks"], DIV=cfg["control_divider"], STEPS=soft["steps"],
                  INCREMENT=literal(1 / soft["steps"]), DTG=dtg, SENSORS=len(sensors), TRIPS=len(trips),
                  OUTPUTS=len(pwm), SENSOR_ROWS="\n".join(sensor_rows), TRIP_ROWS="\n".join(trip_rows),
                  PWM_ROWS="\n".join(pwm_rows), START=start, TARGET=args[ref], INPUTS="\n".join(inputs),
                  COMMANDS=", ".join(commands), ADC_TABLE="\n".join(adc_table), PWM_TABLE="\n".join(pwm_table),
                  TRIP_TABLE="\n".join(trip_table), HZ=f"{cfg['pwm_hz']:.3f}", FS=f"{cfg['control_hz']:.3f}",
                  NS=f"{cfg['dead_time_ns']:.2f}", REF=ref, MS=soft["time_ms"], ORIGIN=soft["from_sensor"] or "0")
    names = {"project.xml": ".project", "cproject.xml": ".cproject", "readme.md": "README.md"}
    files = codegen.emit_c(pl)
    for template in sorted(TEMPLATES.iterdir()):
        if template.is_file():
            content = template.read_text(encoding="utf-8")
            files[names.get(template.name, template.name)] = re.sub(
                r"@([A-Z_]+)@", lambda m: str(tokens[m[1]]), content)
    return files
