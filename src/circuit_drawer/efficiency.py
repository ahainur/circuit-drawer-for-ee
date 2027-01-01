"""Efficiency estimate: ngspice power flow with datasheet device losses in place of the model's own.

The README of docs/acceptance (section 4-4b) fixes how efficiency is judged in
daily runs: the ngspice result plus switching losses estimated from the chosen
devices' datasheets, with every key loss present.  One switching-model run gives

    Pin_sim, Pout   (the named input and output ports, averaged over the window)
    P_sim(device)   the loss the simulation itself put in each switch and diode
                    (v * i of the device, channel + body diode + Coss branch)
    P_ds(device)    the datasheet loss of the same device at the simulated
                    currents and voltages: conduction, turn-on/off, Coss,
                    reverse conduction and recovery, gate drive, plus the share a
                    device's recovery or junction charge puts in the opposite
                    switch (powerdesignkit, cycle by cycle over the window)

and the efficiency is

    eta = (Pout + Pstore) / (Pin_sim - sum P_sim + sum P_ds + sum P_extra)

Pstore is the signed change of the energy stored in named capacitors inside the
converter over the window (end minus start, divided by its length), for
windows that are not periodic, e.g. a hold-up discharge where the bus
capacitors give up energy; it is zero unless `storage` names them.

A comparator fed with switching ripple can cross its carrier several times in one
transition; rising gate edges closer than 5 % of the gate period are taken as
one transition (counted in the device row as merged_gate_glitches); the gate period is the median
of the edge gaps not shorter than their mean, so many chatter edges cannot shrink it.

where P_extra are the losses the circuit does not contain: inductor core loss,
copper loss of inductors drawn without series resistance, and auxiliary power
(gate drivers' supply, controller, sensing, auxiliary supply, fan), each with
its value and basis.  A device the tool cannot estimate (a line-frequency leg of
the average model) can be covered by a hand-computed `device` loss with its ref.  A key loss that is missing makes the result incomplete
(the acceptance verdict is then "not judged"), never a pass.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import time
from bisect import bisect_left, bisect_right
from pathlib import Path

from . import design_margin, magnetic_loss, spice
from .parameter_search import interval, mean
from .power_design import FORMAT, LIBRARY_MISSING, PowerDesign, PowerError, positive_moments, read_json
from .stress_table import (BODY_THRESHOLD_A, SWITCHES, DeviceTrace, _read, averaged_leg_point, edge_window_bounds,
                           last_cycles, rising_edges, unconfirmed)

CATEGORIES = {"core": "磁芯损耗", "copper": "绕组铜损（图中电感未含串联电阻时）",
              "device": "工具算不了的器件损耗（如平均模型里的工频桥臂），ref 填该器件，按手册手算",
              "auxiliary": "辅助用电（驱动供电、控制器、采样、辅助电源转换、风扇）", "other": "其他"}
PLATEAU = 0.999      # a gate drive at or above this is fully on
GLITCH = 0.05        # rising edges closer than this share of the gate period are one transition
EDGE = 0.05          # switched current: time average over this share of the on-time at each end
NOTE = ("开关损耗、反向恢复和驱动损耗按器件手册估算（powerdesignkit 一阶模型），代替仿真模型里理想开关的损耗；"
        "按验收表 README 第四节 4b，最终以 PLECS 含开关损耗的复核为准。")


class EfficiencyError(ValueError):
    pass


def _ports(raw, what):
    if not isinstance(raw, list) or not raw:
        raise EfficiencyError(f"{what} 写成 [{{voltage: 电压测量通道, current: 电流测量通道, current_sign: ±1}}, ...]")
    out = []
    for item in raw:
        if not isinstance(item, dict) or set(item) - {"voltage", "current", "current_sign"} \
                or not isinstance(item.get("voltage"), str) or not isinstance(item.get("current"), str):
            raise EfficiencyError(f"{what} 每项为 {{voltage, current, current_sign}}，通道名取 simulation.probes 的 name")
        sign = item.get("current_sign", 1)
        if sign not in (1, -1):
            raise EfficiencyError(f"{what}.current_sign 只能是 1 或 -1（电流按功率流入该端口为正）")
        out.append({"voltage": item["voltage"], "current": item["current"], "current_sign": sign})
    return out


def _extras(raw, aux_none):
    items = []
    for item in raw or []:
        if not isinstance(item, dict) or set(item) - {"name", "category", "ref", "watts", "basis", "watts_at_choose"}:
            raise EfficiencyError("losses 每项为 {name, category, ref?, watts, basis}")
        if item.get("category") not in CATEGORIES:
            raise EfficiencyError(f"losses.category 只能是 {list(CATEGORIES)}")
        watts = item.get("watts")
        if isinstance(watts, bool) or not isinstance(watts, (int, float)) or not math.isfinite(watts) or watts < 0:
            raise EfficiencyError(f"{item.get('name')}: watts 须为不小于 0 的数（W）")
        for key in ("name", "basis"):
            if not isinstance(item.get(key), str) or not item[key].strip():
                raise EfficiencyError(f"losses 每项都要写 {key}（名称和依据：手册、公式或实测）")
        items.append({"name": item["name"], "category": item["category"], "ref": item.get("ref"),
                      "watts": float(watts), "basis": item["basis"]})
    if aux_none is not None and (not isinstance(aux_none, str) or not aux_none.strip()):
        raise EfficiencyError("auxiliary_none 写明为什么没有辅助用电")
    return items


def check_shunt(item) -> None:
    shunt = item["shunt"]
    if not isinstance(shunt, dict) or not isinstance(shunt.get("probe"), str) \
            or not isinstance(shunt.get("ohm"), (int, float)) or not shunt["ohm"] >= 0:
        raise EfficiencyError("shunt 写成 {probe: 电流测量通道, ohm: 电阻}")


def _shunt_losses(items, header, columns, start, end):
    """Sense resistors: R x mean(i^2) of the probe they sit in, over the window."""
    out = []
    for item in items:
        check_shunt(item)
        shunt = item["shunt"]
        i = columns[_probe_index(header, shunt["probe"], "A")]
        ts, sq = interval(columns[0], [x * x for x in i], start, end)
        rms2 = mean(ts, sq)
        out.append({"name": item["name"], "category": item.get("category", "other"), "ref": item.get("ref"),
                    "watts": shunt["ohm"] * rms2,
                    "basis": f"{item.get('basis', '')}：{shunt['ohm'] * 1e3:.4g} mΩ × ({math.sqrt(rms2):.4g} A)²"})
    return out


def _cycles(edges, start, end) -> list[float]:
    """The switching cycles of the window: the rising edges of the gate with the most of them."""
    lo, hi = edge_window_bounds(start, end)
    gates = [[t for t in ticks if lo <= t <= hi] for ticks in edges.values()]
    return max(gates, key=len) if gates else []


def _core_losses(designs, extras, layout, times, data, edges, start, end):
    """Core loss of each inductor bound by choose_parts, by iGSE on this window's current."""
    from .parts import core_loss
    out = []
    components = layout.extra["simulation"]["components"]
    given = {item.get("ref") for item in extras if item["category"] == "core"}
    bounds = _cycles(edges, start, end)
    for ref, design in designs.items():
        if ref in given or "i:" + ref not in data:
            continue
        if not magnetic_loss.designed(ref, components, designs):
            continue   # the inductor changed since choose_parts: its core loss is reported missing
        if len(bounds) < 2:
            continue
        ts, amps = interval(times, data["i:" + ref], bounds[0], bounds[-1])
        watts, fsw, extrapolated = core_loss(design, list(ts), list(amps), bounds)
        out.append({"name": f"{ref} 磁芯损耗", "category": "core", "ref": ref, "watts": watts,
                    "basis": (f"choose_parts 选定 {design['core']} {design['material']}、{design['turns']} 匝、"
                              f"气隙 {design['gap_mm']:.3g} mm；iGSE，{design['temperature_c']:g} °C，"
                              f"本窗口 {len(bounds) - 1} 个开关周期（{fsw / 1e3:.4g} kHz）的电感电流"
                              + ("；开关频率超出材料数据范围，为外推值" if extrapolated else ""))})
    return out


def _column(path: Path, columns: list[str], *, since=None):
    """Probe name -> (times, values) from the run's waveform CSV."""
    with path.open(encoding="utf-8") as stream:
        reader = csv.reader(stream)
        header = next(reader)
        data = [[] for _ in header]
        previous = None
        for row in reader:
            if since is not None and float(row[0]) < since:
                previous = row
                continue
            # Keep one sample for interpolation, not the entire settling interval.
            if previous is not None:
                for k, v in enumerate(previous):
                    data[k].append(float(v))
                previous = None
            for k, v in enumerate(row):
                data[k].append(float(v))
    return header, data


def _probe_index(header, name, unit):
    found = [k for k, col in enumerate(header) if k and col.rsplit("_", 1)[0] == name]
    if len(found) != 1:
        raise EfficiencyError(f"没有名为 {name!r} 的测量通道；现有 {[c.rsplit('_', 1)[0] for c in header[1:]]}")
    index = found[0]
    if header[index] != f"{name}_{unit}":
        actual = header[index].rsplit("_", 1)[-1]
        raise EfficiencyError(f"测量通道 {name!r} 的单位是 {actual}，这里需要 {unit}。请核对所选探针。")
    return index


def _port_indices(header, port):
    return _probe_index(header, port["voltage"], "V"), _probe_index(header, port["current"], "A")


def _port_power(header, data, ports, start, end):
    total, rows = 0.0, []
    times = data[0]
    for port in ports:
        v_index, i_index = _port_indices(header, port)
        v, i = data[v_index], data[i_index]
        product = [a * b * port["current_sign"] for a, b in zip(v, i)]
        ts, ps = interval(times, product, start, end)
        watts = mean(ts, ps)
        total += watts
        rows.append({**port, "watts": watts})
    return total, rows


EDGE_SHARE = 0.1   # the storage voltage "at" each end of a window: its mean over this share of the window


def _operating(layout, header, data, ins, outs, start, end):
    """Where the window sits: each port's mean voltage and current, and the storage bank of the circuit's
    bench (its capacitance, and its voltage at the two ends of the window and on average).  plan_evidence
    checks a set of efficiency points against the operating points the problem asks for with these."""
    times = data[0]

    def means(ports):
        rows = []
        for port in ports:
            v_index, i_index = _port_indices(header, port)
            ts, v = interval(times, data[v_index], start, end)
            _, i = interval(times, data[i_index], start, end)
            rows.append({"voltage": port["voltage"], "current": port["current"], "voltage_mean_v": mean(ts, v),
                         "current_mean_a": port["current_sign"] * mean(ts, i)})
        return rows
    out = {"input": means(ins), "output": means(outs)}
    bench = layout.extra.get("bench") if isinstance(layout.extra.get("bench"), dict) else {}
    ref, probe = bench.get("storage"), (bench.get("probes") or {}).get("storage_voltage")
    if isinstance(ref, str):
        store = {"ref": ref}
        try:
            store["capacitance_f"] = spice.number(layout.extra["simulation"]["components"][ref]["value"], ref)
        except (KeyError, TypeError, spice.SpiceError):
            store["capacitance_f"] = None
        if isinstance(probe, str):
            sign = -1.0 if probe.startswith("-") else 1.0
            try:
                col = [sign * x for x in data[_probe_index(header, probe.lstrip("-"), "V")]]
            except EfficiencyError:
                col = None
            if col:
                edge = (end - start) * EDGE_SHARE
                store.update(probe=probe, voltage_mean_v=mean(*interval(times, col, start, end)),
                             voltage_start_v=mean(*interval(times, col, start, start + edge)),
                             voltage_end_v=mean(*interval(times, col, end - edge, end)))
        out["storage"] = store
    return out


STOP_SLACK = 1e-6   # relative: a window end this close above the last saved point is clipped to it


def _window(raw, edges, stop):
    if isinstance(raw, list) and len(raw) == 2 and all(isinstance(x, (int, float)) for x in raw):
        start, end = float(raw[0]), float(raw[1])
        # a window ending at the simulation stop: the last saved point can fall a fraction of a step
        # before it (output interpolation); that much is clipped, more is refused
        if not 0 <= start < end <= stop * (1 + STOP_SLACK):
            raise EfficiencyError("window 写成 [起点, 终点]（秒），在仿真时间内")
        return start, min(end, stop), "given"
    import re
    m = re.fullmatch(r"last:([1-9]\d{0,6})", raw) if isinstance(raw, str) else None
    if not m:
        raise EfficiencyError("window 写成 last:N（最后 N 个开关周期）或 [起点, 终点]（秒）")
    tail = last_cycles(edges, int(m[1]), stop)
    if tail["reason"]:
        raise EfficiencyError(f"取不到最后 {m[1]} 个完整开关周期：{tail['reason']}")
    return tail["start_s"], tail["end_s"], f"last {m[1]} switching cycles"


def _slice(times, values, a, b):
    i, j = bisect_left(times, a), bisect_right(times, b)
    return times[i:j], values[i:j]


def _time_median(times, values, start, end):
    """Median of a sampled signal over [start, end], each segment weighted by its duration."""
    t, v = interval(times, values, start, end)
    segs = sorted(((a + b) / 2, tb - ta) for ta, tb, a, b in zip(t, t[1:], v, v[1:]))
    half, acc = (end - start) / 2, 0.0
    for value, width in segs:
        acc += width
        if acc >= half:
            return value
    return segs[-1][0]


def _gate_pulses(times, gate, level=.5):
    """(rise, fall) of each gate pulse above level, crossings interpolated (a pulse still on at the end falls there)."""
    pulses, rise = [], None
    for ta, tb, a, b in zip(times, times[1:], gate, gate[1:]):
        if a <= level < b:
            rise = ta + (level - a) * (tb - ta) / (b - a)
        elif b <= level < a and rise is not None:
            pulses.append((rise, ta + (a - level) * (tb - ta) / (a - b)))
            rise = None
    if rise is not None:
        pulses.append((rise, times[-1]))
    return pulses


def _switch_cycles(ref, kind, times, data, start, end, threshold):
    """Operating point of each complete gate period inside [start, end];
    (cycles, merged glitches, static, gate pulses shorter than the record step)."""
    gate, current = data["gate:" + ref], data.get("channel:" + ref)
    if current is None:
        raise PowerError("模型没有独立的沟道电流，算不了开关损耗。")
    if kind == "pmos":
        current = [-c for c in current]
    body = data.get("body:" + ref)
    volts = data["v:" + ref]
    # gate pulses shorter than half the record step are solver events (a comparator crossing back within one
    # step near zero or full duty), not a switching cycle: no real gate drive turns a MOSFET on in picoseconds.
    # The ideal switch still discharges the node capacitance in them (kiloamperes for picoseconds), which is
    # simulated loss, replaced here like every other simulated device loss.
    first, last = bisect_left(times, start), bisect_right(times, end)
    spacing = sorted(b - a for a, b in zip(times[first:last], times[first + 1:last]))
    step = spacing[len(spacing) // 2] if spacing else 0.0
    lo, hi = edge_window_bounds(start, end)
    edges, short = [], []
    for rise, fall in _gate_pulses(times, gate):
        if lo <= rise <= hi:
            (short if fall - rise < step / 2 else edges).append((rise, fall))
    blank = set()
    for rise, fall in short:
        blank.update(range(bisect_left(times, rise), bisect_right(times, fall)))
    edges = [rise for rise, _ in edges]
    # A comparator fed with switching ripple can cross its carrier several times within one transition
    # (gate pulses of a few solver steps). A rising edge closer than GLITCH x the median gate period to the
    # previous one is part of that transition, not a new switching cycle.
    merged = 0
    if len(edges) > 2:
        # the gate period: median of the gaps not shorter than the mean gap (chatter gaps are far shorter
        # than the mean, and may outnumber the real ones when the solver resolves every crossing)
        gaps = [b - a for a, b in zip(edges, edges[1:])]
        mean_gap = (edges[-1] - edges[0]) / len(gaps)
        real = sorted(g for g in gaps if g >= mean_gap)
        floor = GLITCH * real[len(real) // 2]
        kept = [edges[0]]
        for t in edges[1:]:
            if t - kept[-1] < floor:
                merged += 1
            else:
                kept.append(t)
        edges = kept
    if len(edges) < 2:
        # held on or off over the window (an input switch, a line-frequency leg): conduction and body diode
        # over the whole window, no switching transition counted, at most one gate period per window
        idx = range(bisect_left(times, start), min(bisect_right(times, end) + 1, len(times)))
        sq = mean(*interval(times, current, start, end), square=True)
        point = {"fsw": 1 / (end - start), "v_block": max(abs(volts[k]) for k in idx), "i_rms": math.sqrt(max(sq, 0.0)),
                 "i_on": 0.0, "i_off": 0.0, "t_rev": 0.0, "i_rev": 0.0}
        if body is not None:
            bt, bv = interval(times, body, start, end)
            duration, charge, _ = positive_moments(bt, bv, threshold)
            point.update(t_rev=duration, i_rev=charge / duration if duration else 0.0)
        return [(start, end, point)], merged, True, len(short)
    cycles = []
    for a, b in zip(edges, edges[1:]):
        i, j = bisect_left(times, a), bisect_right(times, b)
        idx = range(max(i - 1, 0), min(j + 1, len(times)))
        amps = [current[k] for k in idx]
        stamps = [times[k] for k in idx]
        period = b - a
        on = [k for k in range(i, j) if gate[k] >= PLATEAU and k not in blank]
        if on and times[on[-1]] > times[on[0]]:
            # the switched current, as the time-weighted median over the first and last EDGE of the on-time:
            # the samples right at the gate edge can hold the discharge spike of the node capacitance through
            # the ideal switch (picoseconds long, tens of amperes), which is the Coss loss counted on its own
            ta, tb = times[on[0]], times[on[-1]]
            edge = EDGE * (tb - ta)
            i_on, i_off = _time_median(times, current, ta, ta + edge), _time_median(times, current, tb - edge, tb)
        elif on:
            i_on, i_off = current[on[0]], current[on[-1]]
        else:
            i_on = i_off = 0.0
        sq = mean(*interval(stamps, amps, a, b), square=True)
        point = {"fsw": 1 / period, "v_block": max(abs(volts[k]) for k in idx), "i_rms": math.sqrt(max(sq, 0.0)),
                 "i_on": i_on, "i_off": i_off, "t_rev": 0.0, "i_rev": 0.0}
        if body is not None:
            bt, bv = interval(times, body, a, b)
            duration, charge, _ = positive_moments(bt, bv, threshold)
            point.update(t_rev=duration, i_rev=charge / duration if duration else 0.0)
        cycles.append((a, b, point))
    return cycles, merged, False, len(short)


def _external(model):
    """Watts a device's switching puts outside itself (driver and external gate resistor, opposite switch)."""
    total = 0.0
    for item in model["items"]:        # powerdesignkit writes an item's extra fields beside its own
        if "driver_total_watts" in item:
            total += item["driver_total_watts"] - item["watts"]
        if "opposite_switch_watts" in item:
            total += item["opposite_switch_watts"]
    return total


def _recovery_watts(model):
    """Recovery's share of datasheet_w, including the part dissipated in the opposite switch."""
    return sum((item["watts"] if item["in_device"] else 0.0) + _external({"items": [item]})
               for item in model["items"] if item["key"] == "recovery")


def _device_losses(spec, path, root, trace, times, data, start, end):
    rows = []
    threshold = spice.number(spec.get("current_threshold_a", BODY_THRESHOLD_A), "current_threshold_a")

    def read(p):
        p = p.resolve()
        if root is not None and not p.is_relative_to(Path(root).resolve()):
            raise PowerError("器件数据文件超出当前工程目录。")
        return read_json(p)[0]

    model = trace.layout.extra.get("model_mapping", {}).get("switch", {}).get("model")
    for ref, kind, _ in trace.rows:
        if kind not in SWITCHES and kind != "D":
            continue
        row = {"ref": ref, "kind": kind}
        rows.append(row)
        if ref in trace.averaged:
            point = averaged_leg_point(trace, times, data, ref, start, end)
            if ref in spec["devices"] and not point.get("reason") and kind == "nmos":
                try:
                    raw, op = PowerDesign.device_input(ref, spec["devices"][ref], "switch", lambda f: read(path.parent / f))
                    from powerdesignkit.device.schema import Device
                    from powerdesignkit.losses import models
                    r, _, notes = models.rds_at(Device.from_json(raw), "max", op["vgs_on"], op["tj"])
                except ImportError:
                    row["reason"] = LIBRARY_MISSING
                    continue
                except (OSError, ValueError, KeyError) as exc:
                    row["reason"] = str(exc)
                    continue
                watts = r * point["i_rms"] ** 2
                # the averaged leg is an ideal controlled source: nothing of it is in the simulated input power
                row.update(simulated_w=0.0, datasheet_w=watts, in_device_w=watts, outside_w=0.0, conduction_w=watts,
                           switching_w=0.0, gate_w=0.0, operating=op, line_leg={**point, "rds_on_ohm": r, "rds_basis": notes},
                           static=("工频桥臂（平均模型）：导通损耗 = 手册 RDS(on)（最大值，结温 tj）× 窗口内本管电流方均值；"
                                   "每个工频周期只在过零处翻转两次，翻转时电压电流都接近零，开关损耗按零计"))
                continue
            row["reason"] = point.get("reason") or (
                "平均桥臂模型没有逐管开关波形；效率估算要用开关模型（model switching）。"
                "工频桥臂可按手册 RDS(on) 手算，写进 losses（category device，ref 填该器件）。")
            continue
        # the simulated loss of the device as drawn (its total terminal current)
        v, i = data.get("v:" + ref), data.get("i:" + ref)
        if v is None or i is None:
            row["reason"] = "模型没有该器件的电压或电流。"
            continue
        if note := unconfirmed(trace, ref, start, end):
            # its currents in the window hold an unconverged diode state with no meter to read them off: neither
            # its simulated loss (left in Pin - Pout as simulated) nor a datasheet loss can be put in its place
            row["reason"] = note
            continue
        sign = -1 if kind == "pmos" else 1
        ts, ps = interval(times, [a * b * sign for a, b in zip(v, i)], start, end)
        row["simulated_w"] = mean(ts, ps)
        if ref not in spec["devices"]:
            row["reason"] = "没有指定器件数据文件（devices）。"
            continue
        role = "diode" if kind == "D" else "igbt" if kind == "igbt" or model == "igbt" else "switch"
        try:
            raw, op = PowerDesign.device_input(ref, spec["devices"][ref], role, lambda f: read(path.parent / f))
            if role == "diode":
                current = data["i:" + ref]
                ts, amps = interval(times, current, start, end)
                period = end - start
                _, charge, square = positive_moments(ts, amps)
                lo, hi = edge_window_bounds(start, end)
                edges = [t for t in rising_edges(times, current, threshold) if lo <= t <= hi]
                fsw = (len(edges) - 1) / (edges[-1] - edges[0]) if len(edges) > 1 else 1 / period
                _, volts = interval(times, data["v:" + ref], start, end)
                point = {"fsw": fsw, "i_avg": charge / period, "i_rms": math.sqrt(square / period),
                         "v_block": max(0.0, -min(volts))}
                _, result = PowerDesign.device_loss(ref, raw, {**op, **point})
                model_json = result.to_json()
                watts = {"total": result.total, "external": _external(model_json)}
                for item in model_json["items"]:
                    if item["in_device"]:
                        watts[item["key"]] = watts.get(item["key"], 0.0) + item["watts"]
                row.update(cycles=1, span_s=[start, end], operating={**op, **point}, model=model_json)
                if point["i_avg"] > 0:
                    # an efficiency that is a lower bound needs a conduction loss that is an upper bound: the
                    # datasheet's largest forward drop over the currents the diode carried here (review 12-06
                    # review of #421: 0.50 V given only at 3 A was used for 3.8 A); none such, no number
                    from .parts import diode_vf_bound
                    peak = max(amps) if len(amps) else 0.0
                    vf, entry, why = diode_vf_bound(raw, peak)
                    if vf is None:
                        row["reason"] = why
                        continue
                    bound = vf * point["i_avg"]
                    if bound > watts.get("conduction", 0.0):
                        watts["total"] += bound - watts.get("conduction", 0.0)
                        watts["conduction"] = bound
                    row["conduction_bound"] = {"vf_v": vf, "test": entry.get("cond"), "page": entry.get("page"),
                                               "peak_a": peak, "note": "导通损耗取手册正向压降最大值 × 平均电流"
                                               "（测试电流不低于窗口内电流峰值、25 °C 的那一项）与损耗模型两者中较大的"}
            else:
                cycles, merged, static, short = _switch_cycles(ref, kind, times, data, start, end, threshold)
                if merged:
                    row["merged_gate_glitches"] = merged
                if short:
                    row["short_gate_pulses"] = short
                if static:
                    row["static"] = "门极在窗口内少于两个上升沿：按常通／常断计导通和体二极管损耗，不计开关过程"
                if not cycles:
                    raise PowerError("窗口内没有完整的门极周期。")
                energy, span = {}, cycles[-1][1] - cycles[0][0]
                last = None
                recovery_cycles = 0
                recovery_j = 0.0
                for a, b, point in cycles:
                    # a body diode that did not conduct in this cycle has nothing to recover
                    hard = bool(op.get("hard_recovery")) and point["t_rev"] > 0
                    recovery_cycles += int(hard)
                    _, result = PowerDesign.device_loss(ref, raw, {**op, **point, "hard_recovery": hard})
                    last = result.to_json()
                    per = b - a
                    recovery_j += _recovery_watts(last) * per
                    energy["total"] = energy.get("total", 0.0) + result.total * per
                    energy["external"] = energy.get("external", 0.0) + _external(last) * per
                    for item in last["items"]:
                        if item["in_device"]:
                            energy[item["key"]] = energy.get(item["key"], 0.0) + item["watts"] * per
                watts = {k: e / span for k, e in energy.items()}
                row.update(cycles=len(cycles), span_s=[cycles[0][0], cycles[-1][1]], last_cycle_model=last,
                           operating=op, hard_recovery_cycles=recovery_cycles, recovery_w=recovery_j / span)
        except ImportError:
            row["reason"] = LIBRARY_MISSING
            continue
        except (OSError, ValueError) as exc:
            row["reason"] = str(exc)
            continue
        row.update(datasheet_w=watts["total"] + watts["external"], in_device_w=watts["total"],
                   outside_w=watts["external"],
                   conduction_w=watts.get("conduction", 0.0) + watts.get("reverse_conduction", 0.0),
                   switching_w=sum(watts.get(k, 0.0) for k in ("turn_on", "turn_off", "coss", "recovery")),
                   gate_w=watts.get("gate", 0.0))
    for ref in sorted(spec["devices"].keys() - {r["ref"] for r in rows}):
        rows.append({"ref": ref, "reason": "电路中没有可对应的 MOSFET、IGBT 或二极管。"})
    return rows


def _storage(raw, layout, components, times, data, start, end):
    """Signed energy change of each named capacitor over [start, end] (the capacitance itself, not its ESR/ESL)."""
    if raw is None:
        return []
    kinds = {e.id: e.kind for e in layout.elements}
    if not isinstance(raw, list) or not all(isinstance(r, str) for r in raw) or len(set(raw)) != len(raw):
        raise EfficiencyError("storage 写成电容编号列表，如 [\"C1\", \"C2\"]")
    rows = []
    for ref in raw:
        if kinds.get(ref) != "C" or "v:" + ref not in data or "i:" + ref not in data:
            raise EfficiencyError(f"storage 里的 {ref} 不是电路里的电容")
        cfg = components.get(ref, {})
        esr = spice.number(cfg.get("series_resistance", 0), ref)
        esl = spice.number(cfg.get("series_inductance", 0), ref)
        ts, vi = interval(times, [v * i for v, i in zip(data["v:" + ref], data["i:" + ref])], start, end)
        _, sq = interval(times, [i * i for i in data["i:" + ref]], start, end)
        terminal = mean(ts, vi) * (end - start)
        i_a, i_b = (interval(times, data["i:" + ref], start, end)[1][k] for k in (0, -1))
        # energy into the terminals minus the ESR loss and the ESL's own stored energy
        joules = terminal - esr * mean(ts, sq) * (end - start) - 0.5 * esl * (i_b ** 2 - i_a ** 2)
        rows.append({"ref": ref, "joules": joules, "watts": joules / (end - start), "esr_ohm": esr, "esl_h": esl})
    return rows


def power_data(path: Path) -> dict:
    """The device data file, refused as a whole when its format or its source is missing."""
    spec = read_json(path)[0]
    if not isinstance(spec, dict) or spec.get("format") != FORMAT or not isinstance(spec.get("devices"), dict):
        raise EfficiencyError(f"器件数据配置须使用 {FORMAT}，并包含 devices")
    if not isinstance(spec.get("source"), str) or not spec["source"].strip() or type(spec.get("demo")) is not bool:
        raise EfficiencyError("器件数据配置需注明 source 并填写 demo")
    if not isinstance(spec.get("magnetics", {}), dict):
        raise EfficiencyError("器件数据配置的 magnetics 须为 {电感编号: 设计}")
    return spec


def _prepare(power_file, input, output, losses, auxiliary_none, base_dir, workspace_root) -> dict:
    """The ports, the device data file and the losses the circuit lacks, checked before anything runs."""
    ins, outs = _ports(input, "input"), _ports(output, "output")
    if not isinstance(power_file, (str, Path)):
        raise EfficiencyError("power_file 填器件数据配置文件路径（工程目录内）")
    path = Path(base_dir or ".") / power_file
    if workspace_root is not None and not path.resolve().is_relative_to(Path(workspace_root).resolve()):
        raise EfficiencyError("器件数据配置超出当前工程目录。")
    spec = power_data(path)
    # choose_parts writes the auxiliary power, sense resistors and inductor designs into the same file;
    # losses given in the call replace that list as a whole
    stated = spec.get("losses") if losses is None else losses
    if not isinstance(stated, (list, type(None))):
        raise EfficiencyError("器件数据配置的 losses 须为列表")
    if auxiliary_none is None and losses is None:
        auxiliary_none = spec.get("auxiliary_none")
    shunts = [item for item in stated or [] if isinstance(item, dict) and "shunt" in item]
    extras = _extras([item for item in stated or [] if item not in shunts], auxiliary_none)
    return {"ins": ins, "outs": outs, "path": path, "spec": spec, "stated": stated, "shunts": shunts,
            "extras": extras, "auxiliary_none": auxiliary_none, "power_file": power_file,
            "workspace_root": workspace_root}


def resolved_layout(layout, base_dir):
    """Freeze a file-backed controller before both simulation and hashing, as for a case batch."""
    control = (layout.extra.get("closed_loop") or {}).get("control")
    if not isinstance(control, str):
        return layout
    from . import closed_loop
    from .layout import Layout
    table = layout.to_dict()
    table["closed_loop"]["control"] = closed_loop._table(control, base_dir)
    return Layout.from_dict(table)


def run(layout, *, power_file, input, output, losses=None, auxiliary_none=None, window="last:20", storage=None,
        profile="ieee-single", base_dir=None, workspace_root=None, ngspice=None, timeout=300, should_stop=None):
    """One switching-model run; returns the efficiency report (see module docstring).

    In a workspace the run's device probes are kept and read again while the circuit, the case and the solver are
    the same (probe_records.py): a call that only changes the losses, the device data or the window runs nothing."""
    since = time.monotonic()
    layout = resolved_layout(layout, base_dir)
    prep = _prepare(power_file, input, output, losses, auxiliary_none, base_dir, workspace_root)
    trace = DeviceTrace(with_losses=True)
    deck = spice.make_deck(layout, profile, base_dir, capture=trace.capture)
    for port in prep["ins"] + prep["outs"]:
        _port_indices(deck.columns, port)
    engine = spice.executable(ngspice)
    if not engine:
        raise EfficiencyError("未找到 ngspice，请指定 ngspice 可执行文件。")
    from .probe_records import probed
    with probed(deck, trace, engine, timeout, prefix="cd_efficiency_", should_stop=should_stop, since=since) as made:
        # a run in parts (fine_start, or a long run) captures the devices over its last part only
        times, data = _read(made.states, trace, deck, spice.capture_start(deck))
        header, columns = _column(made.waves, deck.columns)
        csv_sha = made.waves_sha256()
    report = _report(layout, deck, trace, times, data, header, columns, csv_sha, prep, window, storage)
    report["device_probes"] = made.about()
    return report


def _report(layout, deck, trace, times, data, header, columns, csv_sha, prep, window, storage) -> dict:
    """The efficiency of one recorded switching run (its device capture and its waveforms)."""
    ins, outs, path, spec = prep["ins"], prep["outs"], prep["path"], prep["spec"]
    stated, shunts, auxiliary_none = prep["stated"], prep["shunts"], prep["auxiliary_none"]
    extras = list(prep["extras"])
    power_file, workspace_root = prep["power_file"], prep["workspace_root"]
    edges = {key[5:]: rising_edges(times, values) for key, values in data.items() if key.startswith("gate:")}
    start, end, how = _window(window, edges, min(times[-1], columns[0][-1]))
    extras += _shunt_losses(shunts, header, columns, start, end)
    extras += _core_losses(spec.get("magnetics", {}), extras, layout, times, data, edges, start, end)
    p_in, in_rows = _port_power(header, columns, ins, start, end)
    p_out, out_rows = _port_power(header, columns, outs, start, end)
    devices = _device_losses(spec, path, workspace_root, trace, times, data, start, end)

    components = layout.extra["simulation"]["components"]
    missing, passive, waiting = [], [], []
    periods = magnetic_loss.one_rate(edges, *edge_window_bounds(start, end), layout.to_dict())
    by_device = {}
    for item in extras:
        if item["category"] == "device":
            by_device.setdefault(item.get("ref"), []).append(item["name"])
    rows_by_ref = {row["ref"]: row for row in devices}
    for ref in by_device:
        row = rows_by_ref.get(ref)
        if row is None or "reason" not in row:
            raise EfficiencyError(f"losses 里 category device 的 ref={ref!r} 只能填工具算不了的器件"
                                  "（报告 missing 里列出的开关或二极管），工具已算的器件不能再手算一遍")
    for row in devices:
        if "reason" in row and row["ref"] in by_device:
            row["covered_by"] = by_device[row["ref"]]
        elif "reason" in row:
            missing.append(f"{row['ref']}：{row['reason']}")
    by_ref = {}
    for item in extras:
        by_ref.setdefault((item["category"], item.get("ref")), []).append(item)
    for element in layout.elements:
        ref, kind = element.id, element.kind
        if kind == "L":
            ts, amps = interval(times, data["i:" + ref], start, end) if "i:" + ref in data else (None, None)
            dcr = spice.number(components.get(ref, {}).get("series_resistance", 0), ref)
            sim_cu = dcr * mean(ts, amps, square=True) if amps else None
            passive.append({"ref": ref, "kind": "L", "series_resistance_ohm": dcr, "copper_in_simulation_w": sim_cu})
            if not dcr and not by_ref.get(("copper", ref)):
                missing.append(f"{ref}：铜损（图里电感没有 series_resistance，losses 里也没有 copper 项）")
            if not by_ref.get(("core", ref)):
                missing.append(f"{ref}：磁芯损耗（losses 里没有 core 项；空心电感写 0 W 并说明）")
                waiting.append({"ref": ref, **(magnetic_loss.ripple_va(
                    times, data.get("i:" + ref), periods,
                    spice.number(components.get(ref, {}).get("value", "0"), ref)) or {})})
        elif kind == "transformer":
            if not by_ref.get(("core", ref)):
                missing.append(f"{ref}：变压器磁芯损耗（losses 里没有 core 项）")
            if not by_ref.get(("copper", ref)):
                missing.append(f"{ref}：变压器绕组铜损（losses 里没有 copper 项）")
        elif kind == "C":
            esr = spice.number(components.get(ref, {}).get("series_resistance", 0), ref)
            item = {"ref": ref, "kind": "C", "esr_ohm": esr}
            if esr and "i:" + ref in data:
                ts, amps = interval(times, data["i:" + ref], start, end)
                item["esr_in_simulation_w"] = esr * mean(ts, amps, square=True)
            passive.append(item)
    if not any(item["category"] == "auxiliary" for item in extras) and not auxiliary_none:
        missing.append("辅助用电：losses 里没有 auxiliary 项（驱动供电、控制器、采样、辅助电源、风扇），"
                       "确实没有时用 auxiliary_none 写明理由")
    stored = _storage(storage, layout, components, times, data, start, end)
    p_store = sum(r["watts"] for r in stored)
    sim_dev = sum(r.get("simulated_w", 0.0) for r in devices)
    ds_dev = sum(r.get("datasheet_w", 0.0) for r in devices)
    extra_w = sum(item["watts"] for item in extras)
    useful = p_out + p_store
    p_loss = p_in - useful - sim_dev + ds_dev + extra_w
    eta = useful / (useful + p_loss) if useful > 0 and useful + p_loss > 0 else None
    report = {
        "format": "circuit-drawer.efficiency/1", "circuit": layout.name, "window": {"start_s": start, "end_s": end, "basis": how},
        "input": {"watts": p_in, "ports": in_rows}, "output": {"watts": p_out, "ports": out_rows},
        "storage": {"watts": p_store, "capacitors": stored},
        "efficiency_simulated": useful / p_in if p_in > 0 else None,
        "devices": devices, "passives": passive, "extra_losses": extras,
        "auxiliary_none": auxiliary_none,
        "sums": {"device_simulated_w": sim_dev, "device_datasheet_w": ds_dev, "extra_w": extra_w,
                 "input_estimated_w": p_in - sim_dev + ds_dev + extra_w, "loss_estimated_w": p_loss},
        "efficiency": eta, "complete": not missing, "missing": missing,
        **({"core_loss_missing": waiting} if waiting else {}),
        **({"numeric_repairs": [r["note"] for r in trace.diode_repairs.values()]} if trace.diode_repairs else {}),
        "operating": _operating(layout, header, columns, ins, outs, start, end),
        "provenance": provenance(layout, path, devices, ins, outs,
                                 setup={"losses": stated, "auxiliary_none": auxiliary_none, "storage": storage,
                                        "window": window}),
        "power_data": {"file": str(power_file), "source": spec["source"], "demo": spec["demo"]},
        "formula": ("η = (Pout + P储能变化) ÷ (Pin_sim − ΣP_仿真器件 + ΣP_手册器件 + ΣP_补充)" if stored
                    else "η = Pout ÷ (Pin_sim − ΣP_仿真器件 + ΣP_手册器件 + ΣP_补充)"),
        "note": NOTE, "deck_sha256": hashlib.sha256(deck.text.encode("ascii")).hexdigest(),
        "waveforms_sha256": csv_sha,
    }
    if spec["demo"]:
        report["missing"].append("器件数据标为 demo（演示数据），不能作为判定依据")
        report["complete"] = False
    return report


STEP_KEYS = ("step", "max_step", "fine_step", "fine_max_step", "timeout_s", "max_steps", "max_control_samples")


POINT_SETTLE_S = 20e-3      # model_compare.MIN_LEAD_S: the switching model runs this long before a point is read
POINT_CYCLES = 110          # switching cycles run after it; the window reads the last ones asked for


def validate_minimum(minimum):
    if minimum is not None and (type(minimum) not in (int, float) or not 0 < minimum <= 1):
        raise EfficiencyError("minimum 填效率下限的比值（大于 0 且不超过 1），例如 0.90")


def asked_minimum(spec) -> float | None:
    """The efficiency a design spec asks for, when all its efficiency indicators ask for the same."""
    asked = {i.get("min") for i in (spec or {}).get("indicators", [])
             if isinstance(i, dict) and i.get("quantity") == "efficiency"}
    one = asked.pop() if len(asked) == 1 else None
    return one if type(one) in (int, float) and 0 < one <= 1 else None


def loss_budget(report, minimum):
    """How much *additional* loss fits at unchanged useful output. Never a grading result."""
    validate_minimum(minimum)
    useful = report["output"]["watts"] + report["storage"]["watts"]
    adjusted = report["sums"]["input_estimated_w"]
    limit = useful / minimum if minimum and useful > 0 and adjusted > 0 else None
    if limit is None or not math.isfinite(limit) or not math.isfinite(adjusted):
        return {"minimum": minimum, "remaining_w": None, "note": "有效输出或估算输入功率无效，无法计算损耗预算"}
    aim = minimum + design_margin.needs(minimum, None, quantity="efficiency")[0]
    budget = {"minimum": minimum, "useful_w": useful, "max_loss_w": limit - useful,
              "remaining_w": limit - adjusted, "aim": aim, "aim_remaining_w": useful / aim - adjusted,
              "incomplete": not report["complete"],
              "note": "按当前有效输出和已计损耗估算，负值表示还需降低的损耗。缺项须另核，不作验收结论。"}
    waiting = report.get("core_loss_missing") or []
    if left := magnetic_loss.room(budget, waiting, len(report["missing"]) - len(waiting)):
        budget["magnetic"] = left
    return budget


def _step_diagnostic(report, half):
    """Count the decisions actually passed to the loss model, without changing that model."""
    rows = {r["ref"]: r for r in half["devices"]}
    changed = []
    for r in report["devices"]:
        other = rows.get(r["ref"], {})
        if "hard_recovery_cycles" not in r or "hard_recovery_cycles" not in other:
            continue
        if (r["hard_recovery_cycles"], r["cycles"]) != (other["hard_recovery_cycles"], other["cycles"]):
            changed.append({"ref": r["ref"], "report": [r["hard_recovery_cycles"], r["cycles"]],
                            "half_step": [other["hard_recovery_cycles"], other["cycles"]],
                            "recovery_delta_w": other["recovery_w"] - r["recovery_w"]})
    a, b = report["efficiency"], half["efficiency"]
    return {"half_minus_report_pp": None if a is None or b is None else (b - a) * 100,
            "cycle_changes": changed,
            "note": "每对数字为启用反向恢复模型的周期数、总周期数。恢复损耗含对管部分。差值均为半步减原步，仅用于定位步长敏感性。"}


def _average_files(stage):
    from . import run_budget, run_records
    files = {}
    for name in ("waveforms.csv", "waveforms.csv.source.json", "waveforms.checkpoints.json", "recheck-context.json"):
        path = stage / name
        # A single-part run has no saved state. Bind the absence too: a new sidecar
        # must not turn a from-zero run into a continuation on the next call.
        if name == "waveforms.checkpoints.json" and not os.path.lexists(path):
            files[name] = None
            continue
        if not run_budget._inside(path, stage.parent) or not path.is_file():
            raise EfficiencyError(f"缺少可信的平均模型记录 {name}")
        files[name] = run_records._sha(path)
    return files


def _average_ready(stage, identity, replay_only):
    from . import run_budget, run_records
    marker = stage / "done.json"
    try:
        if not identity["build"] or not run_budget._inside(marker, stage.parent):
            raise EfficiencyError("没有匹配当前平均网表、取样时刻和求解器的记录")
        record = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or run_records.digest(record.get("identity")) != run_records.digest(identity):
            raise EfficiencyError("平均模型记录与请求不符")
        if record.get("files") != _average_files(stage):
            raise EfficiencyError("平均模型波形、续跑状态或仿真现场已变更")
        return True
    except (OSError, ValueError, RecursionError) as exc:
        if replay_only:
            raise EfficiencyError(f"仅复算，未启动仿真。{exc}") from None
        return False


def run_points(layout, at_s, *, power_file, input, output, losses=None, auxiliary_none=None, window="last:100",
               storage=None, profile="ieee-single", base_dir=None, workspace_root=None, ngspice=None,
               folder: Path, should_stop=None, settle_s: float | None = None, cycles: int | None = None,
               replay_only: bool = False, minimum=None) -> dict:
    """Efficiency points of a long case on the averaged model (README 第五节 3f): at each instant of ``at_s``
    the same circuit on the switching model, continued from the averaged run's own full state.

    1. The case runs once as it is (``layout``: its averaged legs, its own steps, its bench), saving the whole
       circuit state, the controller's latches and integrators included, ``settle_s`` and half a window
       before each instant.  The run and its saved states stay in ``folder`` for the next call.
    2. Each point: the averaged legs set back to switching, nothing else changed (model_compare: the same
       design, the same state, rule 4.3a), run from that state for ``settle_s`` and ``cycles`` switching
       cycles at 1/100 of the period with every device recorded; the efficiency over ``window`` (the last
       whole cycles) as one efficiency_estimate run gives it.  Then the same again at half the step and
       half the record interval: the twin the item needs.
    3. Later calls reprice matching port and device records from both steps, never a saved answer.
       replay_only refuses any missing or mismatched capture without starting a simulation.
    A table set up by hand at the operating point starts its controller from zero: the 12-05 supercap's
    isolation latch stayed open and the bus fell from 12 V to 2.4 V in 21 ms."""
    since = time.monotonic()
    from . import evidence, model_compare, run_budget, run_records, two_stage
    from .waveform_source import run_signature
    validate_minimum(minimum)
    settle_s = POINT_SETTLE_S if settle_s is None else settle_s
    cycles = POINT_CYCLES if cycles is None else cycles
    prep = _prepare(power_file, input, output, losses, auxiliary_none, base_dir, workspace_root)
    if not isinstance(at_s, list) or not at_s or not all(isinstance(t, (int, float)) and not isinstance(t, bool)
                                                         and math.isfinite(t) for t in at_s):
        raise EfficiencyError("at_s 写成这个工况里取效率点的时刻列表（秒），如 [37.06, 37.81, 38.51]")
    layout = resolved_layout(layout, base_dir)
    table = layout.to_dict()
    source_stage = stage_sha256(table)
    switching, flipped, _ = model_compare.switching_table(table, model_compare.line_legs(table, base_dir))
    if not flipped:
        raise EfficiencyError("at_s 用于平均模型的长工况：这个电路没有平均模型的桥臂，直接按开关模型调 efficiency_estimate")
    fs = evidence._switching_hz(switching)
    if not fs:
        raise EfficiencyError("电路里查不到开关频率，效率点的步长和窗口定不下来")
    span = cycles / fs
    # "last:N" is read as N + 1 whole carrier periods back from the end, by time: the last N edges of one
    # switch can come closer than N periods (12-05 supercap, 5 A with the bank at 12 V: one switch's last 100
    # edges spanned 88 periods), and a window of whole periods at any phase holds N complete gate periods
    tail = re.fullmatch(r"last:([1-9]\d{0,6})", window) if isinstance(window, str) else None
    if tail and int(tail[1]) + 1 > cycles:
        raise EfficiencyError(f"效率点每点只跑 {cycles} 个开关周期，window 最多 last:{cycles - 1}")
    deck = spice.make_deck(layout, profile, base_dir)
    for port in prep["ins"] + prep["outs"]:
        _port_indices(deck.columns, port)
    stop = deck.stop
    marks = sorted({round(t - settle_s - span / 2, 12) for t in at_s})
    if marks[0] <= 0 or max(at_s) + span / 2 > stop:
        raise EfficiencyError(f"at_s 的每个时刻前要留 {(settle_s + span / 2) * 1e3:.4g} ms、后要留 {span / 2 * 1e3:.4g} ms，"
                              f"都在工况 0～{stop:g} s 之内")
    engine = spice.executable(ngspice)
    if not engine:
        raise EfficiencyError("未找到 ngspice，请指定 ngspice 可执行文件。")
    identity = {"signature": run_signature(deck, engine), "marks": marks,
                "build": spice.engine_build(engine), "runner": run_records.runner()}
    stage = Path(folder) / ("a" + run_records.digest(identity)[:16])
    csv_path = stage / "waveforms.csv"
    if not _average_ready(stage, identity, replay_only):
        for path in (stage, stage / "waveforms.csv.source.json", stage / "waveforms.checkpoints.json",
                     stage / "recheck-context.json", stage / "parts.json", Path(folder) / ".progress"):
            if os.path.lexists(path) and not run_budget._inside(path, Path(folder)):
                raise EfficiencyError(f"平均模型记录路径无效，不能覆盖 {path.name}")
        stage.mkdir(parents=True, exist_ok=True)
        for name in ("waveforms.csv", "checkpoints.json", "done.json"):
            (stage / name).unlink(missing_ok=True)
        spice.simulate_marked(deck, engine, stage, None, marks, should_stop=should_stop,
                              progress_dir=Path(folder) / ".progress",
                              deadline=spice.ends_after(deck.limits.get("timeout_s"), since))
        two_stage.publish(stage, deck, table, profile, base_dir)
        marker = {"identity": identity, "files": _average_files(stage)}
        (stage / "done.json").write_text(json.dumps(marker) + "\n", encoding="utf-8")
    points = []
    for t in at_s:
        got = {"at_s": t}
        for label, divide in (("report", 1), ("half_step", 2)):
            trace = DeviceTrace(with_losses=True)
            h = 1 / (model_compare.STEP_PER_PERIOD * fs) / divide
            try:
                # the circuit asked about now: a cached averaged run (same averaged netlist) may have been made
                # of a table whose switches differ (review of #424: Ron 8 mOhm asked, 4 mOhm switched)
                seg = model_compare.run(csv_path, [t - span / 2, t + span / 2], lead_s=settle_s, max_step_s=h,
                                        record_step_s=h, capture=trace.capture, should_stop=should_stop, table=table,
                                        engine=engine, replay_only=replay_only)
            except model_compare.CompareError as exc:
                raise EfficiencyError(f"{t:g} s 那一点的开关模型续跑不成：{exc}") from None
            seg_deck = seg.pop("deck")
            where = Path(seg["path"]).parent
            times, data = _read(where / "device_states.dat", trace, seg_deck, seg["capture_start_s"])
            header, columns = _column(Path(seg["path"]), seg_deck.columns, since=seg["capture_start_s"])
            periods = int(tail[1]) + 1 if tail else None
            report = _report(trace.layout, seg_deck, trace, times, data, header, columns,
                             seg["sha256"], prep,
                             [t + span / 2 - periods / fs, t + span / 2] if tail else window, storage)
            # The actual switching stage remains in stage_sha256 for cross-point comparison.
            # A delivery candidate may have averaged legs before this point is continued.
            report["provenance"]["source_stage_sha256"] = source_stage
            if minimum is not None:
                report["budget"] = loss_budget(report, minimum)
            if tail:
                report["window"]["basis"] = f"last {periods} carrier periods ({fs:g} Hz), by time"
            report["point"] = {"at_s": t, "restart_s": seg["restart_s"], "settle_s": t - span / 2 - seg["restart_s"],
                               "reused": seg.get("reused", False), "device_states_sha256": seg["device_states_sha256"],
                               "base_sha256": seg["base_sha256"], "state_sha256": seg["state_sha256"],
                               "ngspice": seg["ngspice"], "build": seg["build"], "runner": seg["runner"],
                               "max_step_s": seg["max_step_s"], "segment": str(where),
                               "averaged_run": str(csv_path), "switched_outputs": seg.get("switched_outputs")}
            got[label] = report
        got["step_diagnostic"] = _step_diagnostic(got["report"], got["half_step"])
        got["report"]["step_diagnostic"] = got["step_diagnostic"]
        points.append(got)
    return {"points": points, "averaged_run": str(csv_path), "marks": marks}


def parameter_basis(devices) -> str:
    """Which datasheet column the device losses used: lower_bound (all max), typical (all typ), mixed or none.

    Losses taken from the max column are the largest, so the efficiency is a lower bound; the typ column
    gives the typical estimate.  An averaged line leg is always costed at the maximum RDS(on)."""
    stats = set()
    for row in devices:
        if "datasheet_w" not in row:
            continue
        stats.add("max" if "line_leg" in row else (row.get("operating") or {}).get("stat", "typ"))
    if not stats:
        return "none"
    if stats == {"max"}:
        return "lower_bound"
    return "typical" if stats == {"typ"} else "mixed"


# version of stage_sha256: reports of an earlier version left the circuit's own sources out (1) and are
# not compared across points (re-review of #354, round 3)
STAGE_VERSION = 3
STATE_KINDS = ("C", "L")      # a capacitor's voltage and an inductor's current at t = 0 are operating state


def stage_sha256(table: dict) -> str:
    """The power stage, its parts and its control without the operating point: what every point of one
    efficiency item must share (plan_evidence, 第五节 3f; review of #354).

    Left out: the simulation settings, and only the parts the bench declares as the
    test's own (input, load, storage bank, input switch, fixtures, and the sources bench.commands sets),
    whose values set the operating point.  Kept: every other part's value, parasitics and timetable,
    including the circuit's own sources (an input current limit, a reference, an enable) and their
    waveforms, the wiring, the set-points and the controller (re-review of #354: a 0.82 -> 0.60 A
    current limit and a 1.00 -> 0.98 V enable source were left out as plain V and I sources).  Only the
    starting state of a capacitor or an inductor (its ``initial``) is left out: the initial value of a
    source's waveform (an enable held at 0 V for 832 ms, then 1 V) and the controller's settings, a
    selector's starting position included, are design (round 3)."""
    bench = table.get("bench") if isinstance(table.get("bench"), dict) else {}
    load = bench.get("load")
    under_test = {bench.get("input"), bench.get("storage"), bench.get("input_switch"),
                  *[str(x) for x in bench.get("fixtures") or [] if isinstance(x, str)],
                  *[c.get("source") for c in (bench.get("commands") or {}).values() if isinstance(c, dict)],
                  *(load if isinstance(load, list) else [load])}
    kinds = {e["id"]: e.get("kind") for e in table.get("elements", []) if isinstance(e, dict) and "id" in e}
    comps = {eid: ({k: v for k, v in cfg.items() if k != "initial"}
                   if kinds.get(eid) in STATE_KINDS and isinstance(cfg, dict) else cfg)
             for eid, cfg in ((table.get("simulation") or {}).get("components") or {}).items() if eid not in under_test}
    stage = {k: v for k, v in table.items() if k not in ("simulation", "bench", "wires", "hops", "annotations", "name")}
    stage["components"] = comps
    return hashlib.sha256(json.dumps(stage, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def provenance(layout, power_path: Path, devices, ins, outs, setup=None) -> dict:
    """What a half-step estimate has to share with this one, and the step it was run at (rule 四.2b).

    design_sha256 hashes the circuit table without its step settings, so the same design run at half
    the step has the same hash and any other change to parts, control or loads does not.
    setup_sha256 hashes how the estimate was set up: the extra losses and auxiliary statement, the
    storage term and the window rule (the integration bounds themselves are in the report's window)."""
    table = layout.to_dict()
    stage = stage_sha256(table)
    tr = dict((table.get("simulation") or {}).get("transient") or {})
    steps = {k: tr.pop(k) for k in STEP_KEYS if k in tr}
    table.setdefault("simulation", {})["transient"] = tr
    for k in ("wires", "hops", "annotations"):
        table.pop(k, None)
    design = hashlib.sha256(json.dumps(table, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
    def num(key):
        return spice.number(steps[key], key) if steps.get(key) not in (None, 0, "0") else None

    return {"design_sha256": design, "stage_sha256": stage, "stage_version": STAGE_VERSION,
            "setup_sha256": hashlib.sha256(json.dumps(setup or {}, sort_keys=True, ensure_ascii=False,
                                                      default=str).encode()).hexdigest(),
            "record_step_s": num("step"), "fine_record_step_s": num("fine_step"),
            "power_file_sha256": hashlib.sha256(Path(power_path).read_bytes()).hexdigest(),
            "max_step_s": spice.number(steps["max_step"], "max_step") if "max_step" in steps else None,
            "fine_max_step_s": (spice.number(steps["fine_max_step"], "fine_max_step")
                                if steps.get("fine_max_step") not in (None, 0, "0") else None),
            "parameter_basis": parameter_basis(devices), "port_units_checked": True,
            "ports": {"input": sorted(json.dumps(p, sort_keys=True) for p in ins),
                      "output": sorted(json.dumps(p, sort_keys=True) for p in outs)}}


def markdown(report) -> str:
    f = lambda x: "—" if x is None else f"{x:.6g}"
    w = report["window"]
    lines = [f"# 效率估算：{report['circuit']}", "",
             f"窗口 {f(w['start_s'])}～{f(w['end_s'])} s（{w['basis']}）。{report['formula']}", "",
             f"1. 输入功率（仿真）{f(report['input']['watts'])} W，输出功率 {f(report['output']['watts'])} W，"
             f"仿真效率 {f(report['efficiency_simulated'] and report['efficiency_simulated'] * 100)} %。",
             *([f"   内部电容储能变化（期末减期初）计入分子：{f(report['storage']['watts'])} W（"
                + "，".join(f"{c['ref']} {f(c['joules'])} J" for c in report['storage']['capacitors']) + "）。"]
               if report.get("storage", {}).get("capacitors") else []),
             f"2. 器件损耗：仿真里 {f(report['sums']['device_simulated_w'])} W，按手册 {f(report['sums']['device_datasheet_w'])} W。",
             f"3. 补充损耗（磁芯、铜损、辅助用电等）{f(report['sums']['extra_w'])} W。",
             f"4. 估算效率 {f(report['efficiency'] and report['efficiency'] * 100)} %"
             + ("。" if report["complete"] else "，但损耗不全，只能报“未判定”。"), "",
             "| 器件 | 仿真损耗 W | 手册损耗 W | 导通 W | 开关 W | 驱动(器件内) W | 器件外 W | 周期数 | 说明 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for r in report["devices"]:
        notes = [("手算：" + "、".join(r["covered_by"]) + "（" + r["reason"] + "）") if r.get("covered_by") else r.get("reason", "")]
        if r.get("merged_gate_glitches"):
            notes.append(f"并入 {r['merged_gate_glitches']} 个比较器抖动脉冲")
        if "hard_recovery_cycles" in r:
            notes.append(f"启用反向恢复模型 {r['hard_recovery_cycles']}/{r['cycles']} 周期，含对管 {f(r['recovery_w'])} W")
        if r.get("static"):
            notes.append(r["static"])
        lines.append(f"| {r['ref']} | {f(r.get('simulated_w'))} | {f(r.get('datasheet_w'))} | {f(r.get('conduction_w'))} | "
                     f"{f(r.get('switching_w'))} | {f(r.get('gate_w'))} | {f(r.get('outside_w'))} | {r.get('cycles', '—')} | "
                     f"{'；'.join(n for n in notes if n)} |")
    if budget := report.get("budget"):
        lines += ["", f"效率目标 {f(budget['minimum'] * 100)} %，剩余损耗预算 {f(budget['remaining_w'])} W。"
                  + budget["note"]]
        if budget.get("magnetic"):
            lines += ["", budget["magnetic"]["text"] + "。"]
    if probes := report.get("device_probes"):
        took = "" if probes["solver_s"] is None else f"{probes['solver_s']:g} s"
        lines += ["", (probes["note"] + "。") if probes["reused"] else
                  f"器件探针由这次仿真得到（求解 {took}）" + "".join("，" + w for w in probes.get("why", []))
                  + "。只改损耗、器件数据或窗口再算一次时直接读回，不会重跑。"]
        from .probe_records import solver_lines
        lines += solver_lines(report)
    if report.get("point", {}).get("reused"):
        lines += ["", "已核对并复用同一工况的端口波形和器件记录，按本次输入重算损耗。"]
    if diagnostic := report.get("step_diagnostic"):
        lines += ["", f"半步与原步的效率差为 {f(diagnostic['half_minus_report_pp'])} 个百分点。"
                  + diagnostic["note"]]
        for index, change in enumerate(diagnostic["cycle_changes"], 1):
            a, n = change["report"]
            b, m = change["half_step"]
            lines.append(f"{index}、{change['ref']} 从 {a}/{n} 到 {b}/{m}，恢复损耗变化 {f(change['recovery_delta_w'])} W。")
    if report["extra_losses"]:
        lines += ["", "| 补充损耗 | 类别 | 对应器件 | W | 依据 |", "|---|---|---|---|---|"]
        lines += [f"| {i['name']} | {CATEGORIES[i['category']]} | {i.get('ref') or ''} | {f(i['watts'])} | {i['basis']} |"
                  for i in report["extra_losses"]]
    if report["missing"]:
        lines += ["", "缺少的损耗项："] + [f"{k}. {m}" for k, m in enumerate(report["missing"], 1)]
        if report.get("core_loss_missing"):
            lines += ["", "电感的磁芯损耗有三条路：" + "；".join(magnetic_loss.WAYS) + "。"]
    lines += ["", report["note"]]
    return "\n".join(lines) + "\n"


def export(report, folder: Path) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    data = folder / "efficiency.json"
    data.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    text = folder / "efficiency.md"
    text.write_text(markdown(report), encoding="utf-8")
    return [data, text]
