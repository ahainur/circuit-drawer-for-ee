"""Datasheet losses for the last measured device cycle of the stress transient."""
import math
from pathlib import Path

from . import spice
from .parameter_search import interval, mean
from .power_design import FORMAT, LIBRARY_MISSING, PowerDesign, PowerError, positive_moments, read_json, switching_currents
from .stress_table import BODY_THRESHOLD_A, SWITCHES, last_cycles, rising_edges


def _point(ref, kind, role, times, data, threshold):
    gate = data.get("gate:" + ref)
    if role == "diode":
        current = data["i:" + ref]
        edges = rising_edges(times, current, threshold)
    else:
        current = data.get("channel:" + ref)
        if current is None or gate is None:
            raise PowerError("模型未提供独立的沟道电流和门极波形。")
        if kind == "pmos":
            current = [-i for i in current]  # Drain reference is negative during forward conduction.
        edges = rising_edges(times, gate)
    tail = last_cycles({ref: edges}, 1, times[-1])
    if tail["reason"]:
        raise PowerError("末段没有足够的完整器件开关周期。")
    start, end = tail["start_s"], tail["end_s"]
    period = end - start
    ts, amps = interval(times, current, start, end)
    _, volts = interval(times, data["v:" + ref], start, end)
    point = {"fsw": 1 / period, "v_block": max(map(abs, volts))}
    if role in ("diode", "igbt"):
        _, charge, square = positive_moments(ts, amps)
        point.update(i_avg=charge / period, i_rms=math.sqrt(square / period))
    if role == "diode":
        point["v_block"] = max(0., -min(volts))
        return point, [start, end]
    on, off, pulse = switching_currents(times, {"gate:" + ref: gate, "current:" + ref: current}, ref, end, period)
    if pulse[0] < start:
        raise PowerError("末周期没有完整的 PWM 导通平台。")
    if role == "igbt":
        point.update(i_on=max(0., on), i_off=max(0., off))
    else:
        body = data.get("body:" + ref)
        if body is None:
            raise PowerError("模型未提供独立的体二极管电流，无法核对反向导通损耗。")
        _, values = interval(times, body, start, end)
        duration, charge, _ = positive_moments(ts, values, threshold)
        point.update(i_rms=math.sqrt(mean(ts, amps, square=True)), i_on=on, i_off=off,
                     t_rev=duration, i_rev=charge / duration if duration else 0.)
    return point, [start, end]


def evaluate(path, root, trace, times, data):
    def read(p):
        p = p.resolve()
        if root is not None and not p.is_relative_to(Path(root).resolve()):
            raise PowerError("器件数据文件超出当前工程目录。")
        return read_json(p)[0]

    report = {"source": None, "demo": None, "rows": [],
              "note": "合计含模型分配给器件内部的损耗。对侧换相和外部栅极驱动份额见模型明细。IGBT 估温针对晶体管芯片，续流二极管需单独核对。"}
    try:
        spec = read(path)
        if not isinstance(spec, dict) or spec.get("format") != FORMAT or not isinstance(spec.get("devices"), dict):
            raise PowerError(f"损耗配置需使用 {FORMAT}，并包含 devices。")
        if not isinstance(spec.get("source"), str) or not spec["source"].strip() or type(spec.get("demo")) is not bool:
            raise PowerError("损耗配置需注明 source 并填写 demo。")
        threshold = spice.number(spec.get("current_threshold_a", BODY_THRESHOLD_A), "current_threshold_a")
        if threshold <= 0:
            raise PowerError("导通电流阈值须大于零。")
        report.update(source=spec["source"], demo=spec["demo"], threshold_a=threshold)
    except (OSError, ValueError) as exc:
        report["reason"] = str(exc)
        return report
    model = trace.layout.extra.get("model_mapping", {}).get("switch", {}).get("model")
    for ref, kind, _ in trace.rows:
        if kind not in SWITCHES and kind != "D":
            continue
        row = {"ref": ref, "kind": kind}
        report["rows"].append(row)
        if ref not in spec["devices"]:
            row["reason"] = "未指定器件数据文件。"
            continue
        if ref in trace.averaged:
            row["reason"] = "平均桥臂未解析开关纹波。"
            continue
        from .stress_table import unconfirmed
        if len(times) and (note := unconfirmed(trace, ref, times[0], times[-1])):
            row["reason"] = note
            continue
        role = "diode" if kind == "D" else "igbt" if kind == "igbt" or model == "igbt" else "switch"
        try:
            raw, op = PowerDesign.device_input(ref, spec["devices"][ref], role, lambda f: read(path.parent / f))
            point, bounds = _point(ref, kind, role, times, data, threshold)
            op.update(point)
            _, result = PowerDesign.device_loss(ref, raw, op)
        except ImportError:
            row["reason"] = LIBRARY_MISSING
            continue
        except (OSError, ValueError) as exc:
            row["reason"] = str(exc)
            continue
        watts = {item.key: item.watts for item in result.items if item.in_device}
        row.update(operating=op, window_s=bounds, model=result.to_json(), total_w=result.total,
                   conduction_w=sum(watts.get(k, 0.) for k in ("conduction", "reverse_conduction")),
                   switching_w=sum(watts.get(k, 0.) for k in ("turn_on", "turn_off", "coss", "recovery")),
                   gate_w=watts.get("gate"), tj_c=result.tj if "tc" in op else None)
        if "tc" not in op:
            row["temperature_reason"] = "使用给定结温计算损耗；热阻估温需要壳温 tc。"
    known = {row["ref"] for row in report["rows"]}
    for ref in sorted(spec["devices"].keys() - known):
        report["rows"].append({"ref": ref, "reason": "电路中没有可对应的 MOSFET、IGBT 或二极管。"})
    return report
