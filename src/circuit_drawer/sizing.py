"""First-draft L, C and fs from a design spec (题目→仿真 item 3).

Formulas are the usual CCM hand calculations with ideal switches and no ESR:
buck / boost / four-switch buck-boost share one corner formula, PFC stages
size the inductor over the line cycle and the bus capacitor on the 2·fl
ripple, the three-phase inverter places the LC corner between ten times the
output frequency and a tenth of fs.  Every value carries the formula and the
numbers it used, every default is listed as an assumption, and results are
rounded up to the E12 series.  The batch cases (spec_run) are the check.
"""
from __future__ import annotations

import math
from copy import deepcopy

from . import spice
from .layout import Layout

TOPOLOGIES = {
    "buck": "Buck",
    "boost": "Boost",
    "buck_boost": "四开关升降压（双向）",
    "boost_pfc": "Boost PFC",
    "totem_pole_pfc": "图腾柱 PFC",
    "inverter3": "三相逆变 LC 滤波",
}
DC_DC = ("buck", "boost", "buck_boost")
PFC = ("boost_pfc", "totem_pole_pfc")
DEFAULT_FS = {"buck": 100e3, "boost": 100e3, "buck_boost": 100e3,
              "boost_pfc": 65e3, "totem_pole_pfc": 65e3, "inverter3": 20e3}
DEFAULT_CURRENT_RIPPLE = {"inverter3": 0.2}          # others 0.3 of the inductor current
DEFAULT_VOLTAGE_RIPPLE = {"boost_pfc": 0.05, "totem_pole_pfc": 0.05}   # others 0.01, peak-to-peak
CURRENT_RIPPLE = 0.3
VOLTAGE_RIPPLE = 0.01
# The step-load capacitor holds the output until the voltage loop answers, so it is sized at the
# crossover the controller generators actually give: inner current loop fs/10 (INNER_FRACTION), voltage
# loop a decade below (OUTER_RATIO) -- tune_controller and add_control_loop storage_bus stop there;
# current_sharing with load_step may raise it to FC_V_MAX of the inner loop.  The step is held to
# STEP_MARGIN of the allowed deviation, the share add_control_loop's own step check aims at.
BUS_MARGIN = 1.1           # bus at least 10 % above the peak it must exceed
BUS_STEP = 5.0             # suggested bus voltages are rounded up to 5 V
STORAGE_EFFICIENCY = 0.9   # converter efficiency assumed for the hold-up energy
REACTIVE_LIMIT = 0.05      # filter capacitor reactive power at most 5 % of the rating
GRID = 41                  # samples across a voltage range / quarter line cycle
E12 = (1.0, 1.2, 1.5, 1.8, 2.2, 2.7, 3.3, 3.9, 4.7, 5.6, 6.8, 8.2)

# Requirement keys: label, unit.  Values are SI numbers (V, A, W, Hz, s, F, fractions).
PARAMS = {
    "vin": ("输入电压", "V"), "vin_min": ("输入电压下限", "V"), "vin_max": ("输入电压上限", "V"),
    "vout": ("输出电压", "V"), "vout_min": ("输出电压下限", "V"), "vout_max": ("输出电压上限", "V"),
    "vac": ("输入交流电压有效值", "V"), "vac_min": ("输入交流电压下限", "V"), "vac_max": ("输入交流电压上限", "V"),
    "line_frequency": ("电网频率", "Hz"),
    "vll": ("输出线电压有效值", "V"), "output_frequency": ("输出频率上限", "Hz"),
    "output_current": ("输出电流", "A"), "power": ("额定功率", "W"),
    "fs": ("开关频率", "Hz"), "current_ripple": ("电感电流纹波峰峰值／平均值", ""),
    "voltage_ripple": ("输出电压纹波峰峰值", "V"), "vbus": ("直流母线电压", "V"),
    "load_step": ("负载阶跃电流", "A"), "step_tolerance": ("阶跃时允许的电压偏差", "V"),
    "storage_min": ("储能电压下限", "V"), "storage_max": ("储能电压上限", "V"),
    "storage_capacitance": ("储能电容", "F"), "holdup_time": ("保持时间", "s"),
    "holdup_start": ("保持开始时储能电压", "V"), "charge_time": ("充电时间上限", "s"),
    "charge_from": ("充电起始电压", "V"), "charge_level": ("充电目标电压", "V"),
    "charge_current_max": ("充电电流上限", "A"),
}
ROLE_TEXT = {"inductor": "电感", "output_capacitor": "输出电容", "a_capacitor": "A 侧（母线）电容",
             "b_capacitor": "B 侧电容", "bus_capacitor": "母线电容", "filter_inductor": "滤波电感（每相）",
             "filter_capacitor": "滤波电容（每相，星接）", "frequency": "开关频率", "vbus": "直流母线电压"}
UNITS = {"frequency": "Hz", "vbus": "V"}


class SizingError(ValueError):
    pass


def nominal(value: float) -> float:
    """Round up to the E12 series (the next standard part at or above the value)."""
    if not value > 0 or not math.isfinite(value):
        raise SizingError(f"算出的数值 {value!r} 不是正的有限数，请检查电压、功率和频率")
    exponent = math.floor(math.log10(value))
    for decade in (exponent, exponent + 1):
        for base in E12:
            candidate = base * 10 ** decade
            if candidate >= value * (1 - 1e-9):
                return float(f"{candidate:.3g}")
    raise AssertionError


def si(value: float) -> str:
    """Engineering text that spice.number reads back (Meg, not M)."""
    if value == 0:
        return "0"
    for prefix, scale in (("G", 1e9), ("Meg", 1e6), ("k", 1e3), ("", 1.0), ("m", 1e-3),
                          ("u", 1e-6), ("n", 1e-9), ("p", 1e-12)):
        if abs(value) >= scale * (1 - 1e-12):
            return f"{value / scale:.4g}{prefix}"
    return f"{value:.4g}"


def _unit(value: float, unit: str) -> str:
    return f"{si(value).replace('Meg', 'M')}{unit}" if unit else f"{value:.3g}"


def _ceil(value: float, step: float = BUS_STEP) -> float:
    return math.ceil(value / step - 1e-9) * step


def _grid(lo: float, hi: float, n: int = GRID) -> list:
    if hi <= lo:
        return [lo]
    return [lo + (hi - lo) * i / (n - 1) for i in range(n)]


class _Sheet:
    """Collects values with their formula, the requirements used and the defaults taken."""

    def __init__(self, topology: str, req: dict):
        self.topology = topology
        self.req = dict(req)
        self.used = {}
        self.assumptions = []
        self.items = []
        self.checks = []
        self.values = {}
        self.design = {}   # numbers the formulas aimed at, for checking a simulation against (initial_readings)

    def get(self, key, default=None, why=""):
        if self.req.get(key) is not None:
            self.used[key] = self.req[key]
            return self.req[key]
        if default is None:
            label, _ = PARAMS[key]
            raise SizingError(f"{TOPOLOGIES[self.topology]} 需要 {label}（{key}）")
        label, unit = PARAMS[key]
        self.assumptions.append(f"未给{label}，取 {_unit(default, unit)}" + (f"：{why}" if why else ""))
        self.used[key] = default
        return default

    def put(self, role, value, formula, basis, rounded=True):
        unit = UNITS.get(role) or ("H" if "inductor" in role else "F")
        chosen = nominal(value) if rounded else value
        self.values[role] = chosen
        self.items.append({"role": role, "name": ROLE_TEXT[role], "value": chosen, "calculated": value,
                           "unit": unit, "text": _unit(chosen, unit), "formula": formula, "basis": basis})

    def result(self):
        return {"topology": self.topology, "name": TOPOLOGIES[self.topology], "values": self.values,
                "items": self.items, "requirements": self.used, "assumptions": self.assumptions,
                "checks": self.checks, "design": self.design}


def _range(sheet, key):
    nom = sheet.get(key) if sheet.req.get(key) is not None else None
    lo = sheet.req.get(key + "_min")
    hi = sheet.req.get(key + "_max")
    if lo is not None:
        sheet.used[key + "_min"] = lo
    if hi is not None:
        sheet.used[key + "_max"] = hi
    values = [v for v in (lo, nom, hi) if v is not None]
    if not values:
        sheet.get(key)  # raises with the label
    if any(v <= 0 for v in values):
        raise SizingError(f"{PARAMS[key][0]} 必须为正")
    return min(values), max(values)


def _dc_dc(sheet: _Sheet, a_range, b_range, power, fs, ratio):
    """Corner sweep shared by buck, boost and four-switch buck-boost.

    The inductor sits on the lower-voltage side in either direction, so with
    low / high the two port voltages:  ΔIL = low·(high−low)/(high·fs·L) and
    IL = P/low.  The low-side capacitor sees the triangular ripple, the
    high-side one the pulsed current.
    """
    corners = []
    for a in _grid(*a_range):
        for b in _grid(*b_range):
            if abs(a - b) > 1e-9 * max(a, b):
                corners.append((a, b))
    if not corners:
        raise SizingError("输入和输出电压全程相等，无需变换")
    def need(a, b):
        low, high = min(a, b), max(a, b)
        return low * (high - low) / (high * fs * ratio * power / low)
    a_l, b_l = max(corners, key=lambda c: need(*c))
    inductance = need(a_l, b_l)
    low, high = min(a_l, b_l), max(a_l, b_l)
    sheet.put("inductor", inductance, "L = V低·(V高−V低)/(V高·fs·ΔIL)，ΔIL = r·P/V低",
              f"最坏点 V低 {low:g} V、V高 {high:g} V，P {power:g} W，r {ratio:g}，fs {_unit(fs, 'Hz')}")
    duty = max(1 - min(c) / max(c) for c in corners)
    peak = max(power / min(c) * (1 + ratio / 2) for c in corners)
    sheet.checks.append(f"电压比最悬殊处 D = 1 − V低/V高 = {duty:.3g}（升压时为主管占空比，降压时为续流管占空比）")
    sheet.checks.append(f"电感峰值电流约 {peak:.3g} A（额定功率，含半个纹波），选电感饱和电流留余量")
    sheet.design.update(inductor_ripple_a=ratio * power / low, inductor_peak_a=peak, corner_v=[low, high],
                        inductance_h=inductance)
    return corners, inductance


def _side_capacitor(corners, side, power, fs, inductance, ripple_of):
    """Largest capacitor one port needs over the corners; side 0 = A (vin), 1 = B (vout)."""
    best = (0.0, "", "")
    for c in corners:
        v = c[side]
        low, high = min(c), max(c)
        dv = ripple_of(v)
        if v == low:  # inductor side: triangular ripple current
            di = low * (high - low) / (high * fs * inductance)
            need = di / (8 * fs * dv)
            text = ("C = ΔIL/(8·fs·ΔV)", f"V {v:g} V 在电感侧，ΔIL {di:.3g} A，ΔV {dv:.3g} V")
        else:          # pulsed side: carries I·D for D·Ts
            d = 1 - low / high
            need = power / high * d / (fs * dv)
            text = ("C = I·D/(fs·ΔV)", f"V {v:g} V 在脉动侧，I {power / high:.3g} A，D {d:.3g}，ΔV {dv:.3g} V")
        if need > best[0]:
            best = (need, *text)
    return best


def _voltage_crossover(sheet, fs, corners, power, inductance):
    """(fc, text) of the voltage loop the generators will tune for this stage."""
    from . import control_design as cd
    fc = cd.OUTER_RATIO * cd.INNER_FRACTION * fs
    text = f"电压环穿越 fc = 电流环 fs/10 的 1/10 = {_unit(fc, 'Hz')}（tune_controller、add_control_loop 的默认）"
    rhp = None
    if sheet.topology == "boost" or (sheet.topology == "buck_boost" and "storage_min" not in sheet.used):
        # right-half-plane zero at the lowest input, full power (control_design._plants)
        for a, b in corners:
            if sheet.topology == "boost" and a >= b:
                continue
            d = 1 - a / b if sheet.topology == "boost" else b / (a + b)
            r = b * b / power
            z = r * (1 - d) ** 2 / (2 * math.pi * inductance * (1 if sheet.topology == "boost" else d))
            rhp = z if rhp is None else min(rhp, z)
    if rhp is not None and cd.RHP_FRACTION * rhp < fc:
        fc = cd.RHP_FRACTION * rhp
        text = (f"电压环穿越 fc = 右半平面零点 {_unit(rhp, 'Hz')} 的 1/5 = {_unit(fc, 'Hz')}"
                "（最低输入、满载；比电流环的 1/10 还低）")
    return fc, text


def _step_capacitor(sheet, role, fs, corners=None, power=None, inductance=None):
    from . import control_design as cd
    from .control_loops import DEVIATION_MARGIN, FC_V_MAX
    step = sheet.req.get("load_step")
    tol = sheet.req.get("step_tolerance")
    if step is None or tol is None:
        return
    sheet.used.update(load_step=step, step_tolerance=tol)
    fc, fc_text = _voltage_crossover(sheet, fs, corners or [], power, inductance)
    need = step / (2 * math.pi * fc * DEVIATION_MARGIN * tol)
    formula = f"C ≥ ΔI/(2π·fc·{DEVIATION_MARGIN:g}·ΔV)，阶跃后电压环来得及响应前由电容顶住，偏差留到允许值的 {DEVIATION_MARGIN:g}"
    if need > sheet.values[role]:
        old = sheet.values[role]
        sheet.items = [i for i in sheet.items if i["role"] != role]
        sheet.put(role, need, formula, f"阶跃 {step:g} A，允许偏差 {tol:g} V，{fc_text}（纹波只需 {_unit(old, 'F')}）")
    else:
        sheet.checks.append(f"阶跃 {step:g} A、允许 {tol:g} V 时按{fc_text}只需 {_unit(need, 'F')}，纹波要求更大")
    if sheet.topology == "buck":
        fast = FC_V_MAX * cd.INNER_FRACTION * fs
        sheet.checks.append(
            f"多路 Buck 并联用 add_control_loop current_sharing 并传 load_step、max_deviation 时，电压环最多可提到电流环的 "
            f"{FC_V_MAX:g} 倍（{_unit(fast, 'Hz')}），输出电容最少约 {_unit(step / (2 * math.pi * fast * DEVIATION_MARGIN * tol), 'F')}；"
            "是否够由该工具按平均模型时域阶跃复核，不够会报所需电容")


def _ripple(sheet, default_fraction):
    given = sheet.req.get("voltage_ripple")
    if given is not None:
        sheet.used["voltage_ripple"] = given
        return lambda v: given
    sheet.assumptions.append(f"未给输出电压纹波，按各端电压的 {default_fraction:.0%}（峰峰值）")
    return lambda v: default_fraction * v


def _common(sheet):
    fs = sheet.get("fs", DEFAULT_FS[sheet.topology], "该拓扑常见取值；穿越频率按 fs/10 预留")
    ratio = sheet.get("current_ripple", DEFAULT_CURRENT_RIPPLE.get(sheet.topology, CURRENT_RIPPLE),
                      "CCM 常用 20%～40%")
    if not 0 < ratio <= 2:
        raise SizingError("电感电流纹波比应在 0～2 之间（常用 0.2～0.4）")
    return fs, ratio


def _power(sheet, voltage):
    if sheet.req.get("power") is not None:
        return sheet.get("power")
    if sheet.req.get("output_current") is not None:
        current = sheet.get("output_current")
        sheet.assumptions.append(f"额定功率按 {voltage:g} V × {current:g} A = {voltage * current:g} W")
        return voltage * current
    return sheet.get("power")


def _buck_boost_family(sheet: _Sheet):
    fs, ratio = _common(sheet)
    a_range = _range(sheet, "vin")
    if sheet.topology == "buck_boost" and sheet.req.get("storage_min") is not None:
        b_range = (sheet.get("storage_min"), sheet.get("storage_max", sheet.req.get("storage_min")))
        b_note = "B 侧为储能"
    else:
        b_range = _range(sheet, "vout")
        b_note = ""
    if sheet.topology == "buck" and not a_range[0] > b_range[1]:
        raise SizingError(f"Buck 要求输入（最低 {a_range[0]:g} V）始终高于输出（最高 {b_range[1]:g} V），可改用四开关升降压")
    if sheet.topology == "boost" and not a_range[1] < b_range[0]:
        raise SizingError(f"Boost 要求输入（最高 {a_range[1]:g} V）始终低于输出（最低 {b_range[0]:g} V），可改用四开关升降压")
    bus = a_range[0] if b_note else b_range[0]
    power = _power(sheet, bus)
    corners, inductance = _dc_dc(sheet, a_range, b_range, power, fs, ratio)
    ripple_of = _ripple(sheet, DEFAULT_VOLTAGE_RIPPLE.get(sheet.topology, VOLTAGE_RIPPLE))
    if sheet.topology == "buck_boost":
        roles = [("a_capacitor", 0)] if b_note else [("a_capacitor", 0), ("b_capacitor", 1)]
    else:
        roles = [("output_capacitor", 1)]
    for role, side in roles:
        need, formula, basis = _side_capacitor(corners, side, power, fs, inductance, ripple_of)
        sheet.put(role, need, formula, "最坏点 " + basis)
    _step_capacitor(sheet, "a_capacitor" if b_note else roles[-1][0], fs, corners, power, inductance)
    sheet.put("frequency", fs, "fs", "要求或默认值", rounded=False)
    if b_note:
        _storage_checks(sheet, power)
    return sheet.result()


def _storage_checks(sheet, power):
    """Hold-up energy and charge current a storage capacitor implies."""
    cap = sheet.req.get("storage_capacitance")
    # a bank given as a range (the contest's 2.2-2.8 F): hold-up is checked at the smallest, the charge
    # time at the largest -- each end is the worse one for its own requirement
    if isinstance(cap, (list, tuple)):
        if len(cap) != 2 or not all(isinstance(c, (int, float)) and c > 0 for c in cap):
            raise SizingError("储能电容（storage_capacitance）写成一个正数，或 [最小, 最大]（F），如 [2.2, 2.8]")
        c_lo, c_hi = sorted(float(c) for c in cap)
    else:
        c_lo = c_hi = cap
    ranged = cap is not None and c_lo != c_hi
    if cap is not None:
        sheet.used["storage_capacitance"] = [c_lo, c_hi] if ranged else c_lo
    lo = sheet.used.get("storage_min")
    if sheet.req.get("holdup_time") is not None:
        t = sheet.get("holdup_time")
        start = sheet.req.get("holdup_start") or sheet.used.get("storage_max")
        if not lo < start <= sheet.used["storage_max"]:
            # A delayed loss can follow charging. The initial bench voltage may be
            # the lower bound, not the voltage available at loss of input.
            sheet.checks.append("保持时间待验证，请补充断电时的储能电压 holdup_start"
                                "（应高于放电下限且不超过储能上限）")
        else:
            need = 2 * power * t / (STORAGE_EFFICIENCY * (start ** 2 - lo ** 2))
            line = (f"保持 {t:g} s：C ≥ 2·P·t/(η·(V起² − V低²)) = 2×{power:g}×{t:g}/({STORAGE_EFFICIENCY:g}×"
                    f"({start:g}² − {lo:g}²)) = {need:.3g} F（η 按 {STORAGE_EFFICIENCY:g} 假设）")
            if cap is not None:
                line += (f"；现有 {c_lo:g}～{c_hi:g} F，按最小 {c_lo:g} F 核 " if ranged else f"；现有 {c_lo:g} F ") \
                    + ("够" if c_lo >= need else "不够")
            sheet.checks.append(line)
    if sheet.req.get("charge_time") is not None and cap is not None:
        t = sheet.get("charge_time")
        v0 = sheet.get("charge_from", lo)
        v1 = sheet.get("charge_level", sheet.used.get("storage_max"))
        if v1 <= v0:
            sheet.checks.append("充电时间待验证，请核对充电起点 charge_from 和目标 charge_level")
            return
        current = c_hi * (v1 - v0) / t
        line = (f"{t:g} s 内从 {v0:g} V 充到 {v1:g} V：平均充电电流 ≥ C·ΔV/t = {c_hi:g}×{v1 - v0:g}/{t:g}"
                f" = {current:.3g} A" + (f"（C 按最大 {c_hi:g} F）" if ranged else ""))
        limit = sheet.req.get("charge_current_max")
        if limit is not None:
            sheet.used["charge_current_max"] = limit
            line += (f"；上限 {limit:g} A，" + ("可行" if current <= limit else "不可行，需加大电流或放宽时间")
                     + f"。充电电流按 {min(limit, 2 * current):.3g} A 附近设定较稳妥")
        sheet.checks.append(line)


def _pfc(sheet: _Sheet, vbus=None):
    fs, ratio = _common(sheet)
    lo, hi = _range(sheet, "vac")
    fl = sheet.get("line_frequency", 50.0)
    power = sheet.get("power")
    suggested = _ceil(BUS_MARGIN * math.sqrt(2) * hi)
    if vbus is None:
        vbus = sheet.get("vbus", suggested, f"高于最高输入峰值 √2×{hi:g} V 约 10%")
    if vbus <= math.sqrt(2) * hi:
        raise SizingError(f"母线 {vbus:g} V 不高于最高输入峰值 {math.sqrt(2) * hi:.3g} V，Boost PFC 无法工作")
    worst = (0.0, 0, 0)
    for vac in _grid(lo, hi, 11):
        ipk = math.sqrt(2) * power / vac
        for theta in _grid(0, math.pi / 2):
            v = math.sqrt(2) * vac * math.sin(theta)
            need = v * (1 - v / vbus) / (fs * ratio * ipk)
            if need > worst[0]:
                worst = (need, vac, v)
    sheet.put("inductor", worst[0], "L = v·(1 − v/Vbus)/(fs·r·Ipk)，对输入电压范围和工频周期内各点取最大",
              f"最坏点 {worst[1]:g} Vrms、瞬时 {worst[2]:.3g} V，Ipk = √2·P/Vac = {math.sqrt(2) * power / worst[1]:.3g} A，"
              f"r {ratio:g}，Vbus {vbus:g} V")
    fraction = DEFAULT_VOLTAGE_RIPPLE[sheet.topology]
    if sheet.req.get("voltage_ripple") is not None:
        dv = sheet.get("voltage_ripple")
    else:
        dv = fraction * vbus
        sheet.assumptions.append(f"未给母线纹波，按 Vbus 的 {fraction:.0%}（峰峰值，二倍工频）")
    sheet.put("bus_capacitor", power / (2 * math.pi * fl * vbus * dv),
              "C = P/(2π·fl·Vbus·ΔVpp)，二倍工频功率脉动", f"P {power:.4g} W，fl {fl:g} Hz，Vbus {vbus:g} V，ΔVpp {dv:.3g} V")
    sheet.put("vbus", vbus, "Vbus", "给定" if "vbus" in sheet.req and sheet.req["vbus"] is not None else
              f"建议值 ≥ 1.1×√2×{hi:g} V", rounded=False)
    sheet.put("frequency", fs, "fs", "要求或默认值", rounded=False)
    sheet.assumptions.append("功率按输出功率计，未计效率；实际输入功率约为 P/η")
    sheet.checks.append(f"低压满载输入电流峰值约 {math.sqrt(2) * power / lo * (1 + ratio / 2):.3g} A（含半个纹波）")
    if sheet.topology == "totem_pole_pfc":
        sheet.checks.append("图腾柱：高频桥臂按上式；工频桥臂随输入极性每半周换向，过零附近需软启动占空比以免电流尖峰")
    return sheet.result()


def _inverter3(sheet: _Sheet, vdc=None):
    fs, ratio = _common(sheet)
    vll = sheet.get("vll")
    fo = sheet.get("output_frequency", 50.0)
    if sheet.req.get("power") is not None:
        power = sheet.get("power")
        current = power / (math.sqrt(3) * vll)
    else:
        current = sheet.get("output_current")
        power = math.sqrt(3) * vll * current
        sheet.assumptions.append(f"额定功率按 √3×{vll:g} V×{current:g} A = {power:.3g} W")
    need = 2 * math.sqrt(2) * vll / math.sqrt(3)
    if vdc is None:
        vdc = sheet.get("vbus", _ceil(BUS_MARGIN * need), f"SPWM 调制比 ≤ 1 需 ≥ 2√2·Vll/√3 = {need:.3g} V，留 10%")
    m = need / vdc
    sheet.checks.append(f"SPWM 调制比 m = 2√2·Vll/(√3·Vdc) = {m:.3g}" +
                        ("" if m <= 1 else "，超过 1：需提高母线或改用 SVPWM（可到 1.155）"))
    di = ratio * math.sqrt(2) * current
    inductance = vdc / (4 * fs * di)
    basis = f"Vdc {vdc:g} V，相电流峰值 {math.sqrt(2) * current:.3g} A，r {ratio:g}，fs {_unit(fs, 'Hz')}"
    fc = min(max(math.sqrt(fs * fo), 10 * fo), fs / 10)
    if not 10 * fo <= fs / 10:
        sheet.checks.append(f"fs {_unit(fs, 'Hz')} 不到输出频率的 100 倍，LC 转折频率无法同时满足 ≥10·fo 与 ≤fs/10")
    w = 2 * math.pi * fc
    cap = 1 / (w * w * inductance)
    reactive = REACTIVE_LIMIT * power / (vll ** 2 * 2 * math.pi * fo)
    formula = "L = Vdc/(4·fs·ΔI)，桥臂纹波最大处 D = 0.5"
    if cap > reactive:
        cap = reactive
        inductance = 1 / (w * w * cap)
        formula += "；为限制电容无功，按 C 上限反算 L = 1/((2π·fc)²·C)"
    sheet.put("filter_inductor", inductance, formula, basis)
    sheet.put("filter_capacitor", cap, "C = 1/((2π·fc)²·L)，fc 取 √(fs·fo) 并夹在 10·fo～fs/10，"
              f"无功 ≤ {REACTIVE_LIMIT:.0%} 额定", f"fc {_unit(fc, 'Hz')}，fo {fo:g} Hz，Vll {vll:g} V")
    sheet.put("vbus", vdc, "Vdc", f"≥ {need:.3g} V", rounded=False)
    sheet.put("frequency", fs, "fs", "要求或默认值", rounded=False)
    real_fc = 1 / (2 * math.pi * math.sqrt(sheet.values["filter_inductor"] * sheet.values["filter_capacitor"]))
    sheet.checks.append(f"取标称值后转折频率 {_unit(real_fc, 'Hz')}，开关频率处衰减约 "
                        f"{40 * math.log10(fs / real_fc):.0f} dB")
    return sheet.result()


def size(topology: str, req: dict, *, vbus=None) -> dict:
    """Size one stage. ``req`` holds PARAMS keys as SI numbers."""
    if topology not in TOPOLOGIES:
        raise SizingError(f"拓扑 {topology!r} 不在 {sorted(TOPOLOGIES)} 之中")
    unknown = sorted(set(req) - set(PARAMS))
    if unknown:
        raise SizingError(f"未知参数 {unknown}，可用 {sorted(PARAMS)}")
    positive = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0
    for key, value in req.items():
        if key == "storage_capacitance" and isinstance(value, (list, tuple)):
            if len(value) != 2 or not all(positive(v) for v in value):
                raise SizingError("储能电容（storage_capacitance）写成一个正数，或 [最小, 最大]（F），如 [2.2, 2.8]")
            continue
        if value is not None and not positive(value):
            raise SizingError(f"{PARAMS[key][0]}（{key}）必须是正数")
    sheet = _Sheet(topology, req)
    if topology in DC_DC:
        return _buck_boost_family(sheet)
    if topology in PFC:
        return _pfc(sheet, vbus)
    return _inverter3(sheet, vbus)


# ---------------------------------------------------------------- from a spec
def _rng(block, prefix, out):
    if not isinstance(block, dict):
        return
    for key, name in (("nominal", ""), ("min", "_min"), ("max", "_max")):
        if block.get(key) is not None:
            out[prefix + name] = float(block[key])


def requirements_from_spec(spec: dict) -> tuple[list, dict]:
    """Suggested topology chain and the requirements a spec states."""
    from . import design_spec, spec_evidence
    report = design_spec.report(spec)
    if not report["ok"]:
        raise SizingError("指标表未通过检查：" + "；".join(report["issues"]))
    inp, out = spec["input"], spec["output"]
    req = {}
    conditions = spec.get("conditions") or {}
    indicators = spec.get("indicators") or []
    if inp.get("kind") == "ac":
        _rng(inp.get("voltage"), "vac", req)
        if (inp.get("frequency") or {}).get("nominal"):
            req["line_frequency"] = float(inp["frequency"]["nominal"])
    else:
        _rng(inp.get("voltage"), "vin", req)
    voltage = out.get("voltage") or {}
    if out.get("kind") == "ac":
        scale = math.sqrt(3) if voltage.get("measure") == "phase_rms" else 1.0
        req["vll"] = float(voltage["nominal"]) * scale
        freq = out.get("frequency") or {}
        if freq.get("max") or freq.get("nominal"):
            req["output_frequency"] = float(freq.get("max") or freq["nominal"])
    else:
        _rng(voltage, "vout", req)
    current = out.get("current") or {}
    if current.get("nominal") is not None:
        req["output_current"] = float(current["nominal"])
    if (out.get("power") or {}).get("nominal") is not None:
        req["power"] = float(out["power"]["nominal"])
    ripple = [i["max"] for i in indicators if i.get("quantity") == "output_ripple" and i.get("max")]
    if ripple:
        req["voltage_ripple"] = float(min(ripple))
    # step loads: the largest jump between successive load currents, or the whole load at an input loss
    steps, storage = [], []
    for name, cond in conditions.items():
        load = cond.get("output_current")
        level = load[0] if isinstance(load, list) else load
        for event in cond.get("events") or []:
            if event.get("kind") == "load" and level is not None:
                steps.append(abs(event["output_current"] - level))
                level = event["output_current"]
            elif event.get("kind") == "input_off" and level is not None and cond.get("storage_voltage") is not None:
                steps.append(abs(level))
        if cond.get("storage_voltage") is not None:
            storage.append(float(cond["storage_voltage"]))
    if steps and max(steps) > 0:
        req["load_step"] = float(max(steps))
        # a band the output must hold through a step, else the band a recovery returns to
        stepped = {n for n, c in conditions.items() if any(e.get("kind") in ("load", "input_off")
                                                           for e in c.get("events") or [])}
        tolerances = [i["tolerance"] for i in indicators if i.get("quantity") == "output_voltage"
                      and i.get("condition") in stepped and i.get("tolerance") and spec_evidence.trace_window(spec, i)]
        tolerances = tolerances or [i["tolerance"] for i in indicators
                                    if i.get("quantity") == "recovery_time" and i.get("tolerance")]
        if tolerances:
            req["step_tolerance"] = float(min(tolerances))
    for ind in indicators:
        q, cond = ind.get("quantity"), conditions.get(ind.get("condition")) or {}
        if q == "storage_voltage":
            if ind.get("min") is not None:
                storage.append(float(ind["min"]))
            if ind.get("max") is not None:
                storage.append(float(ind["max"]))
        elif q == "holdup_time" and ind.get("min"):
            req["holdup_time"] = float(ind["min"])
            if cond.get("storage_voltage") is not None:
                req["holdup_start"] = float(cond["storage_voltage"])
        elif q == "charge_time" and ind.get("max"):
            req["charge_time"] = float(ind["max"])
            req["charge_level"] = float(ind["level"])
            if cond.get("storage_voltage") is not None:
                req["charge_from"] = float(cond["storage_voltage"])
        elif q == "storage_current" and ind.get("max") and cond.get("storage_voltage") is not None:
            req["charge_current_max"] = float(ind["max"])
    in_kind, out_kind = inp.get("kind"), out.get("kind")
    if storage and in_kind == out_kind == "dc":
        req["storage_min"], req["storage_max"] = min(storage), max(storage)
        # the converter sits between the regulated bus (side A) and the storage (side B)
        for key in ("vin", "vin_min", "vin_max"):
            req.pop(key, None)
        _rng(voltage, "vin", req)
        for key in ("vout", "vout_min", "vout_max"):
            req.pop(key, None)
        return ["buck_boost"], req
    if in_kind == out_kind == "dc":
        lo_in, hi_in = req.get("vin_min", req.get("vin")), req.get("vin_max", req.get("vin"))
        lo_out, hi_out = req.get("vout_min", req.get("vout")), req.get("vout_max", req.get("vout"))
        if None in (lo_in, hi_in, lo_out, hi_out):
            raise SizingError("指标表缺少输入或输出电压")
        if lo_in > hi_out:
            return ["buck"], req
        if hi_in < lo_out:
            return ["boost"], req
        return ["buck_boost"], req
    phases_out = out.get("phases", 1)
    if in_kind == "ac" and out_kind == "dc":
        return ["boost_pfc"], req
    if in_kind == "dc" and out_kind == "ac" and phases_out == 3:
        req["vbus"] = req.pop("vin", None) or None
        if req["vbus"] is None:
            req.pop("vbus")
        return ["inverter3"], req
    if in_kind == "ac" and out_kind == "ac" and phases_out == 3:
        return ["boost_pfc", "inverter3"], req
    raise SizingError(f"暂不支持 {in_kind} → {out_kind}（{phases_out} 相）的自动选型，请指定拓扑")


STAGE_KEYS = {
    "boost_pfc": {"vac", "vac_min", "vac_max", "line_frequency", "power", "fs", "current_ripple", "vbus"},
    "totem_pole_pfc": {"vac", "vac_min", "vac_max", "line_frequency", "power", "fs", "current_ripple", "vbus"},
    "inverter3": {"vll", "output_frequency", "output_current", "power", "fs", "current_ripple", "vbus"},
}


def _charge_peak_limit(spec):
    """Only a peak bound covering a charge condition constrains its full-charge average."""
    from . import spec_evidence
    indicators = spec["indicators"]
    charging = {i.get("condition") for i in indicators if i["quantity"] == "charge_time"}
    limits = []
    for item in indicators:
        if (item["quantity"] != "storage_current" or item.get("condition") not in charging
                or not item.get("max") or not spec_evidence.trace_window(spec, item)):
            continue
        rule = spec_evidence.rule(spec, item) or {}
        if (rule.get("average") or rule.get("statistic") not in (None, "peak", "samples")
                or any(k in rule for k in ("start", "end", "entry", "while", "cycle"))):
            continue
        limits.append(float(item["max"]))
    # The quick sheet combines equivalent charge starts. Every one must meet its own limit.
    return min(limits, default=None)


def _named(topology) -> list | None:
    """The caller's topology names, refused with the covered list before any formula looks them up."""
    if not topology:
        return None
    names = [topology] if isinstance(topology, str) else list(topology)
    from .circuit_topology import NOT_COVERED
    unknown = [n for n in names if n not in TOPOLOGIES]
    if unknown:
        covered = "、".join(f"{TOPOLOGIES[k]}（{k}）" for k in TOPOLOGIES)
        raise SizingError(f"拓扑 {'、'.join(map(str, unknown))} 不在选型公式范围内。{NOT_COVERED}。"
                          f"公式只覆盖 {covered}")
    return names


def _family(topology):
    return "dc" if topology in DC_DC else "pfc" if topology in PFC else topology


# params: the inductor of the stage to size, when the names and the bench do not single one out.
STAGE_KEY = "stage_inductor"


# What a storage bank asks of the one stage it is wired to.
STORAGE_KEYS = ("storage_min", "storage_max", "storage_capacitance", "holdup_time", "holdup_start",
                "charge_time", "charge_from", "charge_level", "charge_current_max")


def against_circuit(found: dict, wanted: list, explicit: bool, req: dict, stage_ref: str | None = None) -> tuple[list, dict]:
    """The stages of the actual circuit the formulas are applied to, or SizingError with the reason.

    Named topologies must each be an actual stage. Without names, the spec's suggestion only fixes the
    kind (a DC converter, a PFC stage, a three-phase inverter); the wiring decides buck, boost or
    four-switch, boost or totem-pole PFC.

    A storage requirement belongs to one stage: the one wired to the bench storage. That stage is
    found by its port first, and names and params.stage_inductor are only checked against it. When
    the circuit does not say which stage that is (no bench.storage, a bank no stage is wired to,
    several stages on it), nothing is calculated: the requirement is never put on a stage picked by
    name, order or stage_inductor. One set of requirements describes one DC conversion, so two DC
    stages are never both sized from it. Recognised stages the spec does not describe are listed as
    not calculated, never borrowed."""
    from .circuit_topology import NOT_COVERED, describe
    if not found["ok"]:
        raise SizingError(f"实际电路：{describe(found)}。{NOT_COVERED}")
    stages = found["stages"]
    text = describe(found)
    if stage_ref is not None and not any(stage_ref in s["inductors"] for s in stages):
        raise SizingError(f"{STAGE_KEY}={stage_ref!r} 不是已识别功率级的电感：{text}")
    stores = req.get("storage_min") is not None
    bound = [s for s in stages if s.get("storage_side") is not None]

    def storage_stage():
        if not bound:
            why = ("电路没有标出储能元件（bench.storage）" if not any("storage_side" in s for s in stages)
                   else found["storage_issue"] if found.get("storage_issue")
                   else "标出的储能元件（bench.storage）没有接在任何一级功率级的端口上，或同一级两侧都接到它")
            fix = ("请核对储能电容两端的串联元件和回流接线" if found.get("storage_issue")
                   else "请先在 bench.storage 写储能元件的位号")
            raise SizingError(f"有储能要求，但{why}：无法确定储能要求属于哪一级，没有计算，也不会套到按名称或 "
                              f"{STAGE_KEY} 选的那一级上。实际电路：{text}。{fix}")
        hits = [s for s in bound if stage_ref is None or stage_ref in s["inductors"]]
        if stage_ref is not None and not hits:
            raise SizingError(f"储能要求只落在接到储能（bench.storage）的功率级上，"
                              f"{STAGE_KEY}={stage_ref!r} 那一级没有接储能，没有计算：{text}")
        if len(hits) != 1:
            raise SizingError(f"有储能要求，但实际电路中接到储能（bench.storage）的功率级不唯一：{text}。"
                              f"请用 params.{STAGE_KEY} 填储能级的电感位号")
        return hits[0]

    if explicit:
        pool, picked = list(stages), []
        dc_names = [n for n in wanted if n in DC_DC]
        if len(dc_names) > 1:
            # One vin, vout and power (or one storage range) cannot describe two conversions.
            owner = f"储能要求只属于接储能的那一级（{'、'.join(bound[0]['inductors'])}），不复制到别的级；" \
                if stores and len(bound) == 1 else ""
            raise SizingError(f"topology 里有 {len(dc_names)} 级直流变换（{'、'.join(dc_names)}），而一组要求只描述一级："
                              f"{owner}没有计算。请一次只算一级：topology 写这一级，params.{STAGE_KEY} 填它的电感位号，"
                              f"并给这一级自己的输入、输出电压。实际电路：{text}")
        for name in wanted:
            hits = [s for s in pool if s["topology"] == name]
            if stores and name in DC_DC:
                target = storage_stage()
                if target["topology"] != name:
                    raise SizingError(f"指定的拓扑 {TOPOLOGIES[name]} 与储能级不符：储能级是 {target['name']}"
                                      f"（{'、'.join(target['inductors'])}）。实际电路：{text}")
                hits = [target]
            elif stage_ref is not None and any(stage_ref in s["inductors"] for s in hits):
                hits = [s for s in hits if stage_ref in s["inductors"]]
            if not hits:
                raise SizingError(f"指定的拓扑 {TOPOLOGIES[name]} 与实际电路不符：{text}。"
                                  "请按实际接线指定拓扑，或不传 topology 由电路识别")
            if len(hits) > 1:
                raise SizingError(f"实际电路有 {len(hits)} 级{TOPOLOGIES[name]}：{text}。请用 params.{STAGE_KEY} "
                                  f"填要算那一级的电感位号（如 {hits[0]['inductors'][0]}）")
            pool.remove(hits[0])
            picked.append(hits[0])
    elif wanted == ["buck_boost"] and stores:
        picked = [storage_stage()]
        if picked[0]["topology"] != "buck_boost":
            raise SizingError(f"储能级是 {picked[0]['name']}，储能计算只覆盖四开关升降压：{text}。{NOT_COVERED}")
    else:
        want = [_family(t) for t in wanted]
        have = [_family(s["topology"]) for s in stages]
        if sorted(want) != sorted(have):
            suggested = " → ".join(TOPOLOGIES[t] for t in wanted) or "无"
            raise SizingError(f"按指标表推断应为 {suggested}，实际电路是 {text}。级数或类别不符，"
                              f"不能套用。{NOT_COVERED}")
        pool, picked = list(stages), []
        for family in want:
            hit = next(s for s in pool if _family(s["topology"]) == family)
            pool.remove(hit)
            picked.append(hit)
    if stores and (wrong := [s for s in picked if s["topology"] in DC_DC and s.get("storage_side") is None]):
        # Whatever branch picked it: a stage the bank is not wired to never carries its requirement.
        raise SizingError(f"储能要求只落在接到储能（bench.storage）的功率级上，"
                          f"{'、'.join(wrong[0]['inductors'])} 一级没有接储能，没有计算：{text}")
    if stage_ref is not None and not any(stage_ref in s["inductors"] for s in picked):
        actual = next(s for s in stages if stage_ref in s["inductors"])
        selected = "、".join(f"{s['name']}（{'、'.join(s['inductors'])}）" for s in picked)
        raise SizingError(f"{STAGE_KEY}={stage_ref!r} 属于 {actual['name']}，与所选的 {selected} 不符，"
                          "没有计算或写入。请核对拓扑名和电感位号")
    chain = [s["topology"] for s in picked]
    circuit = {"fingerprint": found["fingerprint"], "text": text, "notes": list(found["notes"]),
               "stages": [{**s, "theory": next((i for i, p in enumerate(picked) if p is s), None)} for s in stages]}
    return chain, circuit


def _carrier_note(sized: dict, given, carrier: dict | None) -> None:
    """Where this stage's fs came from, on the frequency row and in the assumptions. A default is
    called an assumption, never the installed value."""
    if carrier is None:
        return
    fs = sized["values"].get("frequency")
    listed = "、".join(f"{ref} {_unit(hz, 'Hz')}" for ref, hz in sorted(carrier["by_switch"].items()))
    refs = "、".join(sorted(carrier["by_switch"]))
    if given is not None:
        sized["frequency_source"] = "params"
        basis = "按参数给定"
        if carrier["by_switch"] and any(abs(hz - given) > 1e-9 * given for hz in carrier["by_switch"].values()):
            basis = f"按参数给定，实装是 {listed}"
            sized["assumptions"].append(f"fs 按参数取 {_unit(given, 'Hz')}，实装开关频率是 {listed}：两者不同，"
                                        "本页按参数值计算，不代表实装")
        elif carrier["hz"]:
            basis = f"按参数给定，与本级实装开关频率一致（{refs}）"
    elif carrier["hz"]:
        sized["frequency_source"] = "circuit"
        basis = f"本级实装开关频率（{refs}）"
        sized["assumptions"].append(f"fs 取本级实装开关频率 {_unit(carrier['hz'], 'Hz')}（{refs}）")
    else:
        sized["frequency_source"] = "assumed"
        why = f"本级各开关频率不一致（{listed}）" if carrier["conflict"] else "图中读不到本级开关的频率"
        basis = "假设值，不是实装值"
        sized["assumptions"].append(f"{why}：fs {_unit(fs, 'Hz')} 是假设值，不是实装值，请用 params.fs 指明")
    for item in sized["items"]:
        if item["role"] == "frequency":
            item["basis"] = basis


def design(spec: dict | None = None, topology: str | list | None = None, params: dict | None = None,
           layout: Layout | None = None, *, quick: bool = False) -> dict:
    """Size every stage the spec (or the named topology) needs.

    ``params`` override the spec, e.g. {"fs": 50e3}.  With a layout, the stages come from its
    actual wiring (circuit_topology.recognize): a circuit the formulas do not cover is refused,
    never sized as another topology.  A layout with a bench storage capacitor supplies its
    capacitance for the hold-up / charge checks.
    """
    params = dict(params or {})
    # Check the original names before the per-stage filters can silently discard a typo.
    stage_ref = params.pop(STAGE_KEY, None)
    if stage_ref is not None and (not isinstance(stage_ref, str) or layout is None):
        raise SizingError(f"{STAGE_KEY} 填实际电路里一只电感的位号（如 \"L1\"），并需要 candidate_id")
    if quick and (unknown := sorted(params.keys() - PARAMS.keys())):
        raise SizingError(f"quick 不认识参数 {unknown}，没有计算。可用参数有 {', '.join(sorted(PARAMS))}"
                          f"，以及 {STAGE_KEY}")
    named = _named(topology)
    if spec is not None:
        chain, req = requirements_from_spec(spec)
        if quick and "charge_current_max" in req:
            req.pop("charge_current_max", None)
            limit = _charge_peak_limit(spec)
            if limit is not None:
                req["charge_current_max"] = limit
    else:
        chain, req = [], {}
    if named:
        chain = named
    circuit = None
    if layout is not None:
        from . import circuit_topology
        table = layout.to_dict()
        found = circuit_topology.recognize(table)
        if not chain and not named:
            if found["ok"] and len(found["stages"]) == 1:
                chain = [found["stages"][0]["topology"]]
            elif found["ok"]:
                raise SizingError(f"实际电路有多级：{circuit_topology.describe(found)}。请给指标表或用 topology 指明要算哪一级")
        chain, circuit = against_circuit(found, chain, bool(named), {**req, **params}, stage_ref)
    if not chain:
        raise SizingError("请给指标表或指定拓扑")
    req.update(params)
    # Each stage's own carrier, read from its installed switches; a given fs stands for every stage.
    carriers = [None] * len(chain)
    if circuit is not None:
        for st in circuit["stages"]:
            if st["theory"] is not None:
                carriers[st["theory"]] = circuit_topology.carrier(table, st)
        if (req.get("storage_capacitance") is None and not found.get("storage_issue")
                and (ref := circuit_topology.storage_capacitor(table))):
            cfg = (table.get("simulation") or {}).get("components", {}).get(ref, {})
            if cfg.get("value") is not None:
                req["storage_capacitance"] = spice.number(cfg["value"], "储能电容")
    given_fs = req.get("fs")

    def sized(name, values, index, **more):
        carrier = carriers[index]
        if given_fs is None and carrier and carrier["hz"]:
            values = {**values, "fs": carrier["hz"]}
        out = size(name, values, **more)
        _carrier_note(out, given_fs, carrier)
        return out
    stages = []
    if len(chain) == 2 and chain[0] in PFC and chain[1] == "inverter3":
        pfc_req = {k: v for k, v in req.items() if k in STAGE_KEYS[chain[0]]}
        inv_req = {k: v for k, v in req.items() if k in STAGE_KEYS["inverter3"]}
        if "power" not in pfc_req:
            if "power" in inv_req:
                pfc_req["power"] = inv_req["power"]
            elif {"vll", "output_current"} <= inv_req.keys():
                pfc_req["power"] = math.sqrt(3) * inv_req["vll"] * inv_req["output_current"]
        bus = req.get("vbus")
        if bus is None:
            vac_hi = max(v for k, v in req.items() if k.startswith("vac"))
            bus = _ceil(max(BUS_MARGIN * math.sqrt(2) * vac_hi,
                            BUS_MARGIN * 2 * math.sqrt(2) * inv_req["vll"] / math.sqrt(3)))
        pfc_req.pop("vbus", None)
        inv_req.pop("vbus", None)
        first = sized(chain[0], pfc_req, 0, vbus=bus)
        second = sized("inverter3", inv_req, 1, vbus=bus)
        note = (f"两级共用母线 {bus:g} V：取 PFC（≥1.1×最高输入峰值）与逆变（SPWM ≥1.1×2√2·Vll/√3）两者较高者"
                if req.get("vbus") is None else f"两级共用给定母线 {bus:g} V")
        first["assumptions"].append(note)
        second["assumptions"].append(note)
        stages = [first, second]
    else:
        # With a circuit, the storage keys go to the stage wired to the bank and to no other.
        banked = {st["theory"] for st in circuit["stages"] if st.get("storage_side") is not None} \
            if circuit is not None else set(range(len(chain)))
        for index, name in enumerate(chain):
            keys = set(PARAMS) if name in DC_DC else STAGE_KEYS[name]
            if index not in banked:
                keys = keys - set(STORAGE_KEYS)
            stages.append(sized(name, {k: v for k, v in req.items() if k in keys}, index))
    return {"stages": stages, "topologies": chain, "circuit": circuit}


# ---------------------------------------------------------------- writing to the drawing
SIZED_ROLES = ("inductor", "output_capacitor", "a_capacitor", "b_capacitor", "bus_capacitor",
               "filter_inductor", "filter_capacitor")


def _ids(value):
    return [value] if isinstance(value, str) else list(value)


def _auto_roles(layout: Layout, result: dict) -> dict:
    bench = layout.extra.get("bench") or {}
    skip = {bench.get("storage")}
    inductors = [e.id for e in layout.elements if e.kind == "L"]
    caps = [e.id for e in layout.elements if e.kind == "C" and e.id not in skip]
    wanted = [r for r in result["values"] if r in SIZED_ROLES]
    induct_roles = [r for r in wanted if "inductor" in r]
    cap_roles = [r for r in wanted if "capacitor" in r]
    roles = {}
    if induct_roles:
        if not inductors:
            raise SizingError("图里没有电感")
        if result["topology"] != "inverter3" and len(inductors) != 1:
            raise SizingError(f"图里有多个电感 {inductors}，请用 roles 指明哪个是 {induct_roles[0]}")
        roles[induct_roles[0]] = inductors
    if cap_roles:
        if result["topology"] == "inverter3":
            if len(caps) != len(inductors):
                raise SizingError(f"电容 {caps} 与电感 {inductors} 数目不同，请用 roles 指明滤波电容")
            roles[cap_roles[0]] = caps
        elif len(cap_roles) == 1 and len(caps) == 1:
            roles[cap_roles[0]] = caps
        else:
            raise SizingError(f"无法自动分配电容 {caps} 到 {cap_roles}，请用 roles 指明，"
                              f"例如 {{\"{cap_roles[0]}\": \"{caps[0] if caps else 'C1'}\"}}")
    return roles


def capacitor_sides(stage: dict, sized: dict) -> dict:
    """{sized capacitor role: index of the stage side it sits on}, where the wiring fixes it."""
    topology = stage["topology"]
    if topology in ("buck", "boost"):
        return {"output_capacitor": 1}
    if topology in PFC:
        return {"bus_capacitor": 1}
    if topology == "buck_boost":
        if "storage_min" in sized["requirements"] and stage.get("storage_side") is not None:
            return {"a_capacitor": 1 - stage["storage_side"]}
        a = stage.get("input_side")
        return {} if a is None else {"a_capacitor": a, "b_capacitor": 1 - a}
    return {}


def _check_target(own, stages, result, role, element):
    """A role must point at a part of the stage that was calculated: SizingError when it does not."""
    here = f"{own['name']}（{'、'.join(own['inductors'])}）一级"

    def owner(key):
        return next((s for s in stages if s is not own and element in key(s)), None)

    def caps(s):
        return {r for side in s["capacitors"] for r in side} | set(s.get("filter_capacitors") or [])

    if "inductor" in role:
        if element in own["inductors"]:
            return
        other = owner(lambda s: s["inductors"])
        where = f"属于 {other['name']}（{'、'.join(other['inductors'])}）一级" if other else "不是这一级的电感"
        raise SizingError(f"这次算的是{here}，roles 把 {role} 指到 {element}，它{where}：与计算不符，没有写入。"
                          f"{role} 应填 {own['inductors']}")
    if element in caps(own):
        side = capacitor_sides(own, result).get(role)
        right = own.get("filter_capacitors") or [] if role == "filter_capacitor" \
            else own["capacitors"][side] if side is not None else None
        if right is not None and element not in right:
            raise SizingError(f"这次算的是{here}，roles 把 {role} 指到 {element}，它接在这一级的另一侧："
                              f"与计算不符，没有写入。{role} 一侧直接跨接的电容是 {right or '（没有）'}")
        return
    other = owner(caps)
    if other is not None:
        raise SizingError(f"这次算的是{here}，roles 把 {role} 指到 {element}，它接在 {other['name']}"
                          f"（{'、'.join(other['inductors'])}）一级的端口上：与计算不符，没有写入")


def apply(layout: Layout, result: dict, roles: dict | None = None,
          circuit: dict | None = None, index: int | None = None) -> tuple[Layout, list]:
    """Write one stage's L, C and fs into a copy of the drawing's simulation parameters.

    Switch delays scale with the period so phase shifts and complementary timing are kept.
    Returns the new layout and the list of changes.

    circuit, index: the circuit the result was calculated on (design()["circuit"]) and which of its
    stages. With them the write stays inside that stage: a role that points at another stage's
    inductor or capacitor, or at the wrong side of this one, is refused, and only this stage's own
    commutating switches take the frequency (not another stage's carrier, not the line-frequency leg
    of a totem pole). Bench parts (the source, the load, the storage, a timed load switch, a plug-in
    contact) are operating conditions: they are never written, with or without a circuit.
    """
    from .design_flow import bench_parts
    sim = layout.extra.get("simulation")
    if not isinstance(sim, dict) or not isinstance(sim.get("components"), dict):
        raise SizingError("图纸还没有仿真参数，请先在“仿真参数”里设置一次")
    known = {e.id: e.kind for e in layout.elements}
    own = None
    if circuit is not None:
        own = next((s for s in circuit["stages"] if index is not None and s.get("theory") == index), None)
        if own is None:
            raise SizingError("这一级计算在实际电路里没有对应的功率级，没有写入")
    if roles is None:
        roles = _auto_roles(layout, result)
    data = layout.to_dict()
    bench = bench_parts(data)
    comps = data["simulation"]["components"]
    changes = []

    def set_field(element, key, text):
        cfg = comps.setdefault(element, {})
        before = cfg.get(key)
        try:
            same = before is not None and spice.number(before, key) == spice.number(text, key)
        except (spice.SpiceError, TypeError):
            same = False
        if before != text and not same:               # "80000" is already 80k: not a change
            cfg[key] = text
            changes.append({"element": element, "field": key, "before": before, "after": text})

    for role, ids in roles.items():
        if role not in result["values"] or role not in SIZED_ROLES:
            raise SizingError(f"roles 里的 {role!r} 不是这一级算出的量，可用 "
                              f"{[r for r in result['values'] if r in SIZED_ROLES]}")
        want = "L" if "inductor" in role else "C"
        for element in _ids(ids):
            if known.get(element) != want:
                raise SizingError(f"{element} 不是{('电感' if want == 'L' else '电容')}")
            if element in bench:
                raise SizingError(f"{element} 是试验台的元件（电源、负载、储能或夹具），它的值是工况，不是这一级算出的 "
                                  f"{role}，没有写入")
            if own is not None:
                _check_target(own, circuit["stages"], result, role, element)
            set_field(element, "value", si(result["values"][role]))
    fs = result["values"].get("frequency")
    if fs:
        if own is not None:
            targets = [r for r in own["switches"] if r not in (own.get("line_switches") or [])]
        else:
            targets = [e.id for e in layout.elements]
        for ref in targets:
            cfg = comps.get(ref) or {}
            if (known.get(ref) in spice.PWM_SWITCHES and ref not in bench
                    and "frequency" in cfg and not spice.stated(cfg)):
                old = spice.number(cfg["frequency"], f"{ref} 频率")
                set_field(ref, "frequency", si(fs))
                if cfg.get("delay") not in (None, "", "0", 0) and old != fs:
                    delay = spice.number(cfg["delay"], f"{ref} 延时")
                    set_field(ref, "delay", si(delay * old / fs))
    return Layout.from_dict(data), changes


# ---------------------------------------------------------------- text
def format_text(plan: dict, changes: list | None = None) -> str:
    lines = []
    circuit = plan.get("circuit")
    if circuit:
        lines += [f"实际电路（指纹 {circuit['fingerprint'][:12]}）：{circuit['text']}", ""]
        lines += [f"未计算：{s['role']} {s['name']}（{'、'.join(s['inductors'])}），指标表没有这一级的要求，"
                  "请由模型给出计算" for s in circuit["stages"] if s["theory"] is None]
        lines += [""] if any(s["theory"] is None for s in circuit["stages"]) else []
    else:
        lines += ["未读电路：拓扑按指标或参数推荐，接线未核对。已有电路时请传 candidate_id。", ""]
    for n, stage in enumerate(plan["stages"], 1):
        lines.append(f"## {n}. {stage['name']}")
        lines.append("")
        lines.append("| 量 | 建议值 | 公式 | 依据 |")
        lines.append("| --- | --- | --- | --- |")
        for item in stage["items"]:
            calc = "" if item["value"] == item["calculated"] else f"（算得 {_unit(item['calculated'], item['unit'])}）"
            lines.append(f"| {item['name']} | {item['text']}{calc} | {item['formula']} | {item['basis']} |")
        if stage["checks"]:
            lines += ["", "核对："]
            lines += [f"{i}. {text}" for i, text in enumerate(stage["checks"], 1)]
        if stage["assumptions"]:
            lines += ["", "假设："]
            lines += [f"{i}. {text}" for i, text in enumerate(stage["assumptions"], 1)]
        lines.append("")
    lines.append("理想 CCM 手算初稿：未计 ESR、损耗、磁芯饱和与温升；电感、电容已向上取 E12 标称值。"
                 "写入仿真参数后，用 spec-run 按指标表批量仿真核对。")
    if changes is not None:
        lines += ["", "写入的仿真参数："]
        lines += [f"{i}. {c['element']}.{c['field']}：{c['before']} → {c['after']}" for i, c in enumerate(changes, 1)]
        if not changes:
            lines.append("1. 无变化")
    return "\n".join(lines) + "\n"
