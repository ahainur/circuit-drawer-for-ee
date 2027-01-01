"""Controller templates per topology and PI tuning on averaged models (题目→仿真 item 4).

Each structure is a cascade of PI loops tuned from the inside out:

    dc-dc  voltage single loop, or voltage outer / inductor-current inner loop
    PFC    average-current inner loop on Vbus/(sL), bus-voltage outer loop on the
           power-balance model, slow enough to leave the 2·fl ripple alone
    3-phase inverter  per-phase (dq) inductor-current inner loop on (Vdc/2)/(sL),
           capacitor-voltage outer loop on R/(1+sRC)

A PI is placed so that the loop crosses at the target frequency: its zero
sits a fifth of a decade below the crossover unless the target phase
margin needs it lower, and when the plant leaves no room at the target
the crossover is lowered until it does.  The loop is then swept to report
the crossover, phase margin and gain margin it really has, including the
PWM delay and measurement filters.  These are small-signal first drafts;
the batch cases (spec_run) are the check.
"""
from __future__ import annotations

import cmath
import json
import math
from copy import deepcopy

from .control.loop import _model, margins, sweep, unwrap

TWO_PI = 2 * math.pi
DEFAULT_PM = 60.0          # deg, a minimum
INNER_FRACTION = 0.1       # inner-loop crossover fs/10
OUTER_RATIO = 0.1          # outer loop a decade below the inner one
SINGLE_FRACTION = 0.05     # voltage single loop fs/20 at most
RHP_FRACTION = 0.2         # at most a fifth of a right-half-plane zero
PFC_OUTER = 0.2            # PFC voltage loop at 0.2 × 2·fl (20 Hz at 50 Hz)
ZERO_RATIO = 0.2           # PI zero at fc/5 when the phase allows
RESONANCE_FRACTION = 0.2   # a PI-only voltage loop crosses at most f0/5
MIN_GM = 6.0               # dB
PFC_LOADS = ("resistive", "constant_power")
NO_LOAD_PM = 45.0          # deg: an inverter voltage loop tuned on the rated load keeps this with no load
DIGITAL_DELAY = 1.0        # extra switching periods (sample + update) the inverter voltage loop is checked with
PEAK_LIMIT = 0.5           # |T| above 3·fc stays under −6 dB (a resonance must not cross again)
PWM_DELAY = 0.5            # periods of delay from the PWM (continuous controller)
MIN_DUTY, MAX_DUTY = 0.05, 0.95
SEARCH_STEP = 0.9
SEARCH_LIMIT = 200
MODELS = {"buck": "buck", "boost": "boost", "buck_boost": "buckboost"}
STRUCTURES = ("voltage", "dual")
LOOP_TEXT = {"inner": "电流内环", "outer": "电压外环", "voltage": "电压单环"}


class TuneError(ValueError):
    pass


def _fmt(value: float, unit: str = "") -> str:
    for prefix, scale in (("M", 1e6), ("k", 1e3), ("", 1.0), ("m", 1e-3), ("µ", 1e-6), ("n", 1e-9)):
        if abs(value) >= scale * (1 - 1e-12):
            return f"{value / scale:.3g} {prefix}{unit}".strip()
    return f"{value:.3g} {unit}".strip()


def _phase_at(fn, fc: float) -> tuple[float, float]:
    """|G| and the continuously unwrapped phase (deg) at fc, swept up from fc/1000."""
    _, vals = sweep(fn, fc / 1000, fc)
    return abs(vals[-1]), unwrap(vals)[-1]


def tune_pi(fn, fc: float, pm: float = DEFAULT_PM, lowest: float | None = None) -> dict:
    """PI kp + ki/s putting |PI·G| = 1 at fc with at least ``pm`` degrees of margin.

    Lowers fc in 10 % steps when the plant has too little phase there.
    """
    if fc <= 0 or not 0 < pm < 90:
        raise TuneError("穿越频率须为正，相位裕度须在 0～90° 之间")
    lowest = lowest or fc / 100
    target = fc
    for _ in range(SEARCH_LIMIT):
        gain, phase = _phase_at(fn, fc)
        lag = phase + 180 - pm            # phase the PI may still take away
        if lag > 1 and gain > 0:
            ratio = min(ZERO_RATIO, math.tan(math.radians(min(lag, 89))))
            wc = TWO_PI * fc
            kp = 1 / (gain * math.sqrt(1 + ratio * ratio))
            ki = kp * ratio * wc
            # a resonance above the crossover must stay below PEAK_LIMIT, else lower the gain
            _, above = sweep(lambda s: (kp + ki / s) * fn(s), 3 * fc, 1000 * fc)
            mags = [abs(v) for v in above]
            top = max(range(len(mags)), key=mags.__getitem__)
            # only a peak that rises again (a resonance), not the falling edge of the crossover
            scale = min(1.0, PEAK_LIMIT / mags[top]) if top > 0 and mags[top] > mags[0] else 1.0
            return {"kp": kp * scale, "ki": ki * scale, "fc_target": target, "fc": fc,
                    "zero": ratio * fc, "plant_gain_db": 20 * math.log10(gain), "plant_phase": phase,
                    "lowered": fc < target * (1 - 1e-9), "peak_scaled": scale < 1}
        fc *= SEARCH_STEP
        if fc < lowest:
            break
    raise TuneError(f"对象在 {_fmt(lowest, 'Hz')}～{_fmt(target, 'Hz')} 之间相位都不够 {pm:g}° 裕度，PI 无法整定；"
                    "可降低相位裕度、减小滤波延时或改用带超前的补偿")


def _check(fn, lo: float, hi: float) -> dict:
    m = margins(fn, lo, hi)
    return {"fc": m.fc, "pm": m.pm, "gm": m.gm}


def _pi(kp, ki):
    return lambda s: kp + ki / s


def _delay(seconds):
    return lambda s: cmath.exp(-s * seconds)


def _lpf(tau):
    return (lambda s: 1 / (1 + s * tau)) if tau else (lambda s: 1)


def _loop_row(name, tuned, got, basis, formula, limits):
    return {"loop": name, "name": LOOP_TEXT[name], "kp": tuned["kp"], "ki": tuned["ki"],
            "zero_hz": tuned["zero"], "fc_target": tuned["fc_target"], "fc": got["fc"], "pm": got["pm"],
            "gm": got["gm"], "lowered": tuned["lowered"], "peak_scaled": tuned["peak_scaled"],
            "basis": basis, "formula": formula,
            "limits": limits}


# ---------------------------------------------------------------- dc-dc
def _duty(model, vin, vo):
    if model == "buck":
        if not vo < vin:
            raise TuneError("Buck 要求输出低于输入")
        return vo / vin
    if model == "boost":
        if not vo > vin:
            raise TuneError("Boost 要求输出高于输入")
        return 1 - vin / vo
    return vo / (vin + vo)


def _plants(model, vin, vo, power, l, c, rl):
    r = vo * vo / power
    d = _duty(model, vin, vo)
    spec = {"model": model, "vin": vin, "l": l, "c": c, "r": r, "rl": rl}
    if model != "buck":
        spec["d"] = d
    gv, _ = _model({**spec, "out": "v"}, {}, "plant")
    gi, _ = _model({**spec, "out": "i"}, {}, "plant")
    rhp = None
    if model != "buck":
        dp = 1 - d
        rhp = r * dp * dp / (TWO_PI * l * (1 if model == "boost" else d))
    return gv, gi, d, r, rhp


def dc_dc(topology: str, vin: float, vo: float, power: float, l: float, c: float, fs: float, *,
          rl: float = 0.0, structure: str = "dual", pm: float = DEFAULT_PM, fc_i: float | None = None,
          fc_v: float | None = None, tau_i: float = 0.0, tau_v: float = 0.0, vm: float = 1.0,
          current_limit: float | None = None, corners: list | None = None) -> dict:
    """Tune a buck / boost / four-switch (both legs together, Vo/Vin = D/(1−D)) controller.

    vin is the source-side voltage of the direction being regulated. The
    controller output is the duty cycle (vm = 1) or a control voltage over a
    carrier of vm volts.  corners: extra (vin, power) points to re-check.
    """
    if topology not in MODELS:
        raise TuneError(f"拓扑 {topology!r} 不是 {sorted(MODELS)} 之一")
    if structure not in STRUCTURES:
        raise TuneError(f"控制结构应为 {STRUCTURES} 之一")
    for name, value in (("vin", vin), ("vo", vo), ("power", power), ("l", l), ("c", c), ("fs", fs)):
        if not value > 0:
            raise TuneError(f"{name} 必须为正")
    model = MODELS[topology]
    gv, gi, d, r, rhp = _plants(model, vin, vo, power, l, c, rl)
    delay = _delay(PWM_DELAY / fs)
    fi_v, fi_i = _lpf(tau_v), _lpf(tau_i)
    out = {"topology": topology, "structure": structure, "duty": d, "load_resistance": r,
           "operating_point": {"vin": vin, "vout": vo, "power": power, "l": l, "c": c, "fs": fs},
           "rhp_zero_hz": rhp, "loops": [], "checks": [], "assumptions": []}
    out["assumptions"].append(f"工作点 Vin {vin:g} V、Vo {vo:g} V、P {power:g} W（R = {r:.3g} Ω），D = {d:.3g}")
    if topology == "buck_boost":
        out["assumptions"].append("四开关两桥臂同占空比切换，Vo/Vin = D/(1−D)，按平均模型 buckboost")
    out["assumptions"].append(f"PWM 延时按 {PWM_DELAY:g} 个开关周期；控制器输出为占空比"
                              + ("" if vm == 1 else f"，载波幅值 {vm:g} V"))
    if tau_i or tau_v:
        out["assumptions"].append("测量滤波：" + "，".join(
            t for t in (f"电流 {_fmt(tau_i, 's')}" if tau_i else "", f"电压 {_fmt(tau_v, 's')}" if tau_v else "") if t))
    lo, hi = 1.0, fs
    duty_limits = {"min": MIN_DUTY, "max": MAX_DUTY}
    if structure == "voltage":
        target = fc_v or SINGLE_FRACTION * fs
        if rhp:
            target = min(target, RHP_FRACTION * rhp)
        # a PI alone cannot add phase: cross well below the LC resonance
        f0 = (1 if model == "buck" else 1 - d) / (TWO_PI * math.sqrt(l * c))
        if not fc_v and target > RESONANCE_FRACTION * f0:
            target = RESONANCE_FRACTION * f0
            out["checks"].append(f"LC 谐振 {_fmt(f0, 'Hz')}：PI 单环只能穿越在它的 1/5 以下（{_fmt(target, 'Hz')}），"
                                 "要更快的动态请用双环或 Type III 补偿")
        plant = lambda s: gv(s) * delay(s) * fi_v(s) / vm
        tuned = tune_pi(plant, target, pm)
        got = _check(lambda s: _pi(tuned["kp"], tuned["ki"])(s) * plant(s), lo, hi)
        out["loops"].append(_loop_row("voltage", tuned, got,
                                      f"对象 Gvd·延时·滤波，目标 fc = {_fmt(target, 'Hz')}",
                                      "Kp = 1/(|G(jωc)|·√(1+(ωz/ωc)²))，Ki = Kp·ωz", duty_limits))
        loops = {"voltage": tuned}
    else:
        target_i = fc_i or INNER_FRACTION * fs
        plant_i = lambda s: gi(s) * delay(s) * fi_i(s) / vm
        inner = tune_pi(plant_i, target_i, pm)
        ci = _pi(inner["kp"], inner["ki"])
        ti = lambda s: ci(s) * plant_i(s)
        got_i = _check(ti, lo, hi)
        out["loops"].append(_loop_row("inner", inner, got_i, f"对象 Gid·延时·滤波，目标 fc = fs/10 = {_fmt(target_i, 'Hz')}"
                                      if not fc_i else f"对象 Gid·延时·滤波，目标 fc = {_fmt(target_i, 'Hz')}",
                                      "Kp = 1/(|G(jωc)|·√(1+(ωz/ωc)²))，Ki = Kp·ωz", duty_limits))
        target_v = fc_v or OUTER_RATIO * got_i["fc"]
        if rhp:
            target_v = min(target_v, RHP_FRACTION * rhp)
        # current reference -> vo: the closed inner loop times vo/iL = Gvd/Gid
        plant_v = lambda s: gv(s) / gi(s) * ci(s) * gi(s) * delay(s) / vm / (1 + ti(s)) * fi_v(s)
        outer = tune_pi(plant_v, target_v, pm)
        got_v = _check(lambda s: _pi(outer["kp"], outer["ki"])(s) * plant_v(s), lo, hi)
        il = vo * vo / (r * vo) / (1 - d) if model != "buck" else vo / r
        limit = current_limit or 1.5 * il
        out["loops"].append(_loop_row("outer", outer, got_v,
                                      f"对象 电流闭环 × Gvd/Gid，目标 fc = 内环 fc/10" if not fc_v else
                                      f"对象 电流闭环 × Gvd/Gid，目标 fc = {_fmt(target_v, 'Hz')}",
                                      "同上，对象为电流参考到输出电压", {"min": -limit if model == "buckboost" else 0,
                                                                     "max": limit}))
        out["checks"].append(f"满载电感平均电流 {il:.3g} A；电流参考限幅 ±{limit:.3g} A"
                             + ("（给定）" if current_limit else "（1.5 倍满载，按指标改）"))
        loops = {"inner": inner, "outer": outer}
    if structure == "voltage" and out["loops"][0]["fc"] and out["loops"][0]["fc"] < 0.05 * f0:
        out["checks"].append(f"这组 L、C 下 PI 电压单环带宽只剩 {_fmt(out['loops'][0]['fc'], 'Hz')}，不建议使用；"
                             "改用电压外环电流内环（structure=dual）")
    if rhp:
        out["checks"].append(f"右半平面零点 {_fmt(rhp, 'Hz')}，电压环穿越频率不超过其 1/5")
    for row in out["loops"]:
        if row["peak_scaled"]:
            out["checks"].append(f"{row['name']}：穿越频率以上有谐振峰，增益已压低到峰值 ≤ −6 dB，实际穿越降为 "
                                 f"{_fmt(row['fc'], 'Hz')}")
        if row["lowered"]:
            out["checks"].append(f"{row['name']}在 {_fmt(row['fc_target'], 'Hz')} 处相位不够，已降到 {_fmt(row['fc'], 'Hz')}")
        if row["gm"] is not None and not math.isinf(row["gm"]) and row["gm"] < MIN_GM:
            out["checks"].append(f"{row['name']}增益裕度只有 {row['gm']:.1f} dB，低于 {MIN_GM:g} dB，需复核")
        if row["pm"] is not None and row["pm"] < pm - 5:
            out["checks"].append(f"{row['name']}实际相位裕度 {row['pm']:.0f}° 低于目标 {pm:g}°，"
                                 "滤波或高频极点影响较大，需复核")
    for vin_c, power_c in corners or []:
        gv_c, gi_c, *_ = _plants(model, vin_c, vo, power_c, l, c, rl)
        if structure == "voltage":
            k = loops["voltage"]
            got = _check(lambda s: _pi(k["kp"], k["ki"])(s) * gv_c(s) * delay(s) * fi_v(s) / vm, lo, hi)
            out["checks"].append(f"换到 Vin {vin_c:g} V、P {power_c:g} W：fc {_fmt(got['fc'], 'Hz')}、PM {got['pm']:.0f}°")
        else:
            a, b = loops["inner"], loops["outer"]
            ci_c = _pi(a["kp"], a["ki"])
            ti_c = lambda s: ci_c(s) * gi_c(s) * delay(s) * fi_i(s) / vm
            got_i = _check(ti_c, lo, hi)
            got_v = _check(lambda s: _pi(b["kp"], b["ki"])(s) * gv_c(s) * ci_c(s) * delay(s) / vm
                           / (1 + ti_c(s)) * fi_v(s), lo, hi)
            out["checks"].append(f"换到 Vin {vin_c:g} V、P {power_c:g} W：内环 fc {_fmt(got_i['fc'], 'Hz')}、"
                                 f"PM {got_i['pm']:.0f}°；外环 fc {_fmt(got_v['fc'], 'Hz')}、PM {got_v['pm']:.0f}°")
    return out


# ---------------------------------------------------------------- PFC
def pfc(vac: float, vbus: float, power: float, l: float, c: float, fs: float, *, line_frequency: float = 50.0,
        pm: float = DEFAULT_PM, fc_i: float | None = None, fc_v: float | None = None,
        tau_i: float = 0.0, vac_min: float | None = None, load: str = "resistive") -> dict:
    """Average-current-mode PFC: inner loop on the inductor current, outer loop on the bus voltage.

    ``load`` is what the bus feeds: "resistive" (a resistor, which damps the bus) or
    "constant_power" (a regulated stage such as an inverter with bus-voltage feed-forward: it draws
    the same power whatever the bus voltage, so the bus is a pure integrator).
    """
    if load not in PFC_LOADS:
        raise TuneError(f"load 只能是 {'、'.join(PFC_LOADS)}")
    for name, value in (("vac", vac), ("vbus", vbus), ("power", power), ("l", l), ("c", c), ("fs", fs)):
        if not value > 0:
            raise TuneError(f"{name} 必须为正")
    delay, fi_i = _delay(PWM_DELAY / fs), _lpf(tau_i)
    plant_i = lambda s: vbus / (s * l) * delay(s) * fi_i(s)
    target_i = fc_i or INNER_FRACTION * fs
    inner = tune_pi(plant_i, target_i, pm)
    ti = lambda s: _pi(inner["kp"], inner["ki"])(s) * plant_i(s)
    got_i = _check(ti, 1.0, fs)
    r = vbus * vbus / power
    vpk = math.sqrt(2) * vac
    # Ipk* -> Vbus from the bus energy balance C·V·s·v = p_in − p_out, p_in = vpk·Ipk/2:
    # a resistor draws p_out = v²/R (2V/R·v small-signal), a constant-power stage draws nothing extra
    if load == "resistive":
        plant_bus = lambda s: (vpk / 2) * r / (2 * vbus) / (1 + s * r * c / 2)
        plant_text = "(Vpk/2)·(R/2Vbus)/(1+sRC/2)"
    else:
        plant_bus = lambda s: (vpk / 2) / (s * c * vbus)
        plant_text = "(Vpk/2)/(s·C·Vbus)（后级恒功率）"
    plant_v = lambda s: plant_bus(s) * ti(s) / (1 + ti(s))
    target_v = fc_v or PFC_OUTER * 2 * line_frequency
    outer = tune_pi(plant_v, target_v, pm, lowest=target_v / 20)
    tv = lambda s: _pi(outer["kp"], outer["ki"])(s) * plant_v(s)
    got_v = _check(tv, 0.1, fs)
    ripple = 20 * math.log10(abs(tv(TWO_PI * 2 * line_frequency * 1j)))
    ipk = math.sqrt(2) * power / (vac_min or vac)
    out = {"topology": "boost_pfc", "structure": "pfc", "loops": [
        _loop_row("inner", inner, got_i, f"对象 Vbus/(sL)·延时，目标 fc = {_fmt(target_i, 'Hz')}",
                  "Kp = 1/(|G(jωc)|·√(1+(ωz/ωc)²))，Ki = Kp·ωz", {"min": MIN_DUTY * 0, "max": MAX_DUTY}),
        _loop_row("outer", outer, got_v, f"对象 {plant_text}，目标 fc = 0.2×2fl = {_fmt(target_v, 'Hz')}",
                  "同上；输出为电流幅值参考，乘 |sin ωt| 作内环参考", {"min": 0, "max": 1.2 * ipk})],
        "checks": [f"电压环在 2fl = {2 * line_frequency:g} Hz 处环路增益 {ripple:.0f} dB，二倍工频纹波进入电流参考的比例约 "
                   f"{10 ** (ripple / 20):.2g}，影响输入电流 THD",
                   f"电流幅值参考上限 {1.2 * ipk:.3g} A（低压满载峰值 {ipk:.3g} A 的 1.2 倍）"],
        "assumptions": [f"工作点 {vac:g} Vrms、Vbus {vbus:g} V、P {power:.4g} W（R = {r:.3g} Ω）",
                        "母线负载按" + ("电阻（随母线电压变功率，给母线阻尼）" if load == "resistive" else
                                    "恒功率（后级稳压且有母线电压前馈，母线对象是纯积分，没有负载阻尼）"),
                        f"PWM 延时按 {PWM_DELAY:g} 个开关周期；占空比到电感电压增益 Vbus",
                        "内环参考 = 电压环输出 × |sin ωt|（单位幅值的输入电压形状）"]}
    return out


# ---------------------------------------------------------------- three-phase inverter
def inverter3(vdc: float, vll: float, power: float, l: float, c: float, fs: float, *,
              output_frequency: float = 50.0, pm: float = DEFAULT_PM, fc_i: float | None = None,
              fc_v: float | None = None, tau_i: float = 0.0) -> dict:
    """dq dual loop for an LC-filtered inverter: inductor current inside, capacitor voltage outside."""
    for name, value in (("vdc", vdc), ("vll", vll), ("power", power), ("l", l), ("c", c), ("fs", fs)):
        if not value > 0:
            raise TuneError(f"{name} 必须为正")
    # The generated controller is exported as sampled C code.  A digital controller adds a sample-
    # and-update delay of about one switching period on top of the PWM's half period; both loops are
    # tuned with it (DIGITAL_DELAY) and re-checked without it (the continuous simulation).  Tuned on
    # the PWM delay alone, the current loop kept only 25 deg / 3.8 dB once sampled at fs, and an
    # explicit 1 kHz voltage loop went to -20 deg.
    fi_i = _lpf(tau_i)
    delay_c, delay_d = _delay(PWM_DELAY / fs), _delay((PWM_DELAY + DIGITAL_DELAY) / fs)
    plant_i = lambda s: (vdc / 2) / (s * l) * delay_d(s) * fi_i(s)
    plant_ic = lambda s: (vdc / 2) / (s * l) * delay_c(s) * fi_i(s)
    target_i = fc_i or INNER_FRACTION * fs
    inner = tune_pi(plant_i, target_i, pm)
    ti_digital = lambda s: _pi(inner["kp"], inner["ki"])(s) * plant_i(s)
    ti = lambda s: _pi(inner["kp"], inner["ki"])(s) * plant_ic(s)
    got_i = _check(ti_digital, 1.0, fs)
    got_id = got_i
    got_ic = _check(ti, 1.0, fs)
    vph = vll / math.sqrt(3)
    r = vph * vph / (power / 3)
    # The voltage loop sees the capacitor and the load in parallel.  Tuned on the capacitor alone at
    # inner fc/10, its proportional gain is far below 1/R: at rated load the loop is then only ki·R/s,
    # crossing at a few hertz, and the output takes tens of milliseconds to recover from every step.
    # So the gain is raised toward kp = 1/R (the load then sees the full loop) and the PI zero pushed
    # toward the crossover -- each only as far as the unloaded filter (the capacitor alone: a double
    # integrator with the PI) keeps NO_LOAD_PM of phase margin and MIN_GM of gain margin, sampled
    # and continuous.  An explicit fc_v is lowered the same way when it leaves less.
    plant_v = lambda s: 1 / (s * c) * ti(s) / (1 + ti(s))
    loaded = lambda s: r / (1 + s * r * c) * ti(s) / (1 + ti(s))
    plant_digital = lambda s: 1 / (s * c) * ti_digital(s) / (1 + ti_digital(s))
    target_v = fc_v or OUTER_RATIO * got_i["fc"]

    def unloaded_ok(trial):
        for plant in (plant_v, plant_digital):
            got = _check(lambda s: _pi(trial["kp"], trial["ki"])(s) * plant(s), 1.0, fs)
            if (got["pm"] or 0) < NO_LOAD_PM or (got["gm"] is not None and got["gm"] < MIN_GM):
                return False
        return True

    f = target_v
    outer = tune_pi(plant_digital, f, pm)
    while not unloaded_ok(outer) and f > target_v / 100:
        f *= SEARCH_STEP
        outer = tune_pi(plant_digital, f, pm)
    lowered = f < target_v * 0.999
    if fc_v is None and not lowered:
        while outer["kp"] * r < 1 and f * 1.1 < got_i["fc"] / 2:
            f *= 1.1
            trial = tune_pi(plant_digital, f, pm)
            if not unloaded_ok(trial):
                break
            outer = trial
    w_c = TWO_PI * outer["fc"]
    for ratio in (1.0, 0.8, 0.65, 0.5, 0.4, 0.3):
        if ratio * w_c <= outer["ki"] / outer["kp"]:
            break
        trial = dict(outer, ki=outer["kp"] * ratio * w_c, zero_hz=ratio * outer["fc"])
        if unloaded_ok(trial):
            outer = trial
            break
    outer["fc_target"] = target_v
    outer["lowered"] = outer["fc"] < target_v * 0.999
    got_v = _check(lambda s: _pi(outer["kp"], outer["ki"])(s) * plant_v(s), 1.0, fs)
    got_r = _check(lambda s: _pi(outer["kp"], outer["ki"])(s) * loaded(s), 1.0, fs)
    got_vd = _check(lambda s: _pi(outer["kp"], outer["ki"])(s) * plant_digital(s), 1.0, fs)
    ipk = math.sqrt(2) * power / (math.sqrt(3) * vll)
    return {"topology": "inverter3", "structure": "dq", "loops": [
        _loop_row("inner", inner, got_i, f"对象 (Vdc/2)/(sL)·延时（PWM {PWM_DELAY:g} + 采样更新 {DIGITAL_DELAY:g} 个开关周期），"
                  f"目标 fc = {_fmt(target_i, 'Hz')}",
                  "Kp = 1/(|G(jωc)|·√(1+(ωz/ωc)²))，Ki = Kp·ωz", {"min": -1, "max": 1}),
        _loop_row("outer", outer, got_vd, f"对象 1/(sC)（空载）×电流闭环，"
                  + (f"指定 fc = {_fmt(target_v, 'Hz')}" if fc_v else f"起点 fc = 内环 fc/10 = {_fmt(target_v, 'Hz')}")
                  + (f"，为保空载裕量降到 {_fmt(outer['fc'], 'Hz')}" if outer["fc"] < target_v * 0.999 else "")
                  + (f"，为让额定负载下 Kp·R 接近 1 提到 {_fmt(outer['fc'], 'Hz')}"
                     if outer["fc"] > target_v * 1.001 else ""),
                  f"Kp 同上；零点提到 {_fmt(outer['ki'] / outer['kp'] / TWO_PI, 'Hz')}，让额定负载下积分也够快；"
                  "输出为 dq 电流参考", {"min": -1.5 * ipk, "max": 1.5 * ipk})],
        "checks": [f"空载（只有电容）PM {(got_vd['pm'] or 0):.0f}°（要求 ≥ {NO_LOAD_PM:g}°）；额定负载（每相 {r:.3g} Ω）"
                   f"时电压恢复时间常数约 {_fmt(1 / (outer['ki'] * r), 's')}（Ki·R）"
                   + (f"，环路穿越 {_fmt(got_r['fc'], 'Hz')}（PM {(got_r['pm'] or 0):.0f}°）" if got_r["fc"] else ""),
                   f"两个环都按数字控制整定：PWM 延时 {PWM_DELAY:g} 个开关周期，再加采样更新 {DIGITAL_DELAY:g} 个开关周期"
                   f"（按开关频率采样、计算延迟 1 拍）；不加这 1 拍的连续仿真里电流内环 PM {(got_ic['pm'] or 0):.0f}°，"
                   f"电压环空载 PM {(got_v['pm'] or 0):.0f}°"
                   + (f"、GM {got_v['gm']:.1f} dB" if got_v["gm"] is not None else "")
                   + "。采样更慢或延迟更多拍时须重新整定",
                   f"dq 坐标下按直流量整定；电流环加 ωL 交叉解耦、电压环加 ωC 交叉解耦（输出频率 {output_frequency:g} Hz）",
                   f"内环输出为调制比（±1，SPWM）；电流参考限幅 ±{1.5 * ipk:.3g} A（额定峰值的 1.5 倍）"],
        "assumptions": [f"Vdc {vdc:g} V、Vll {vll:g} V、P {power:.4g} W（每相 R = {r:.3g} Ω，星接电容 {_fmt(c, 'F')}）",
                        f"PWM 延时按 {PWM_DELAY:g} 个开关周期，数字控制再加 {DIGITAL_DELAY:g} 个；调制比到相电压增益 Vdc/2"]}


# ---------------------------------------------------------------- from a sizing result
def from_sizing(stage: dict, *, structure: str = "dual", pm: float = DEFAULT_PM, **extra) -> dict:
    """Tune the template that fits one sizing stage (sizing.design()['stages'][i])."""
    req, values, topology = stage["requirements"], stage["values"], stage["topology"]
    fs = values["frequency"]
    if topology in MODELS:
        if req.get("storage_min") is not None:
            # discharge: the storage feeds the bus; the empty end of the range is re-checked
            vin = (req["storage_min"] + req["storage_max"]) / 2
            vo = req.get("vin")
            cap = values["a_capacitor"]
            others = [req["storage_min"], req["storage_max"]]
        else:
            vin, vo = req.get("vin"), req.get("vout")
            cap = values.get("output_capacitor") or values.get("b_capacitor")
            others = [req.get("vin_min"), req.get("vin_max")]
        power = extra.pop("power", None) or req.get("power")
        if power is None and req.get("output_current") and vo:
            power = vo * req["output_current"]
        if power is None or vin is None or vo is None:
            raise TuneError("需要输入、输出电压和额定功率（或输出电流）")
        corners = [(v, power) for v in others if v and v != vin]
        return dc_dc(topology, vin, vo, power, values["inductor"], cap, fs, structure=structure, pm=pm,
                     corners=corners, **extra)
    if topology in ("boost_pfc", "totem_pole_pfc"):
        result = pfc(req.get("vac") or req.get("vac_min"), values["vbus"], req["power"], values["inductor"],
                     values["bus_capacitor"], fs, line_frequency=req.get("line_frequency", 50.0), pm=pm,
                     vac_min=req.get("vac_min"), **extra)
        result["topology"] = topology
        return result
    if topology == "inverter3":
        power = req.get("power") or math.sqrt(3) * req["vll"] * req["output_current"]
        return inverter3(values["vbus"], req["vll"], power, values["filter_inductor"], values["filter_capacitor"],
                         fs, output_frequency=req.get("output_frequency", 50.0), pm=pm, **extra)
    raise TuneError(f"没有 {topology} 的控制模板")


# ---------------------------------------------------------------- writing gains into a control diagram
def apply_gains(control: dict, result: dict, blocks: dict) -> tuple[dict, list]:
    """Write kp / ki (and limits) into the PI blocks of a control diagram.

    blocks maps a loop (inner / outer / voltage) to a block id whose loop.tf is
    a {"pi": {"kp", "ki"}}; a gain written as a parameter name updates loop.params.
    """
    table = deepcopy(control)
    loop = table.get("loop") or {}
    tf, params = loop.get("tf") or {}, loop.setdefault("params", {})
    rows = {row["loop"]: row for row in result["loops"]}
    changes = []
    for name, block in blocks.items():
        if name not in rows:
            raise TuneError(f"结果里没有 {name}，可用 {sorted(rows)}")
        pi = (tf.get(block) or {}).get("pi")
        if not isinstance(pi, dict):
            raise TuneError(f"控制框图 loop.tf.{block} 不是 PI（应为 {{\"pi\": {{\"kp\", \"ki\"}}}}）")
        for key in ("kp", "ki"):
            value = float(f"{rows[name][key]:.4g}")
            ref = pi.get(key)
            if isinstance(ref, str) and ref in params:
                before, params[ref] = params[ref], value
                changes.append({"where": f"loop.params.{ref}", "before": before, "after": value})
            else:
                before, pi[key] = pi.get(key), value
                changes.append({"where": f"loop.tf.{block}.pi.{key}", "before": before, "after": value})
    return table, changes


# ---------------------------------------------------------------- text
def format_text(result: dict, changes: list | None = None) -> str:
    lines = ["| 环路 | Kp | Ki | PI 零点 | 目标 fc | 实际 fc | 相位裕度 | 增益裕度 | 限幅 |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for row in result["loops"]:
        gm = "∞" if row["gm"] is None or math.isinf(row["gm"]) else f"{row['gm']:.1f} dB"
        pm = "—" if row["pm"] is None else f"{row['pm']:.0f}°"
        fc = "—" if row["fc"] is None else _fmt(row["fc"], "Hz")
        lim = f"{row['limits']['min']:.3g}～{row['limits']['max']:.3g}"
        lines.append(f"| {row['name']} | {row['kp']:.4g} | {row['ki']:.4g} | {_fmt(row['zero_hz'], 'Hz')} | "
                     f"{_fmt(row['fc_target'], 'Hz')} | {fc} | {pm} | {gm} | {lim} |")
    lines.append("")
    lines += [f"{i}. {row['name']}：{row['basis']}；{row['formula']}" for i, row in enumerate(result["loops"], 1)]
    if result["checks"]:
        lines += ["", "核对："] + [f"{i}. {t}" for i, t in enumerate(result["checks"], 1)]
    lines += ["", "假设："] + [f"{i}. {t}" for i, t in enumerate(result["assumptions"], 1)]
    lines += ["", "平均模型小信号初稿：大信号、限幅饱和与模式切换要用 spec-run 批量仿真核对。"]
    if changes is not None:
        lines += ["", "写入的控制参数："] + [f"{i}. {c['where']}：{c['before']} → {c['after']}"
                                         for i, c in enumerate(changes, 1)]
    return "\n".join(lines) + "\n"


def dumps(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=1, default=float)


# ---------------------------------------------------------------- dc-dc control diagram + closed_loop
TEMPLATE_DIR = __import__("pathlib").Path(__file__).parent / "control" / "templates"
FILTER_FREE = 5.0          # without a measurement filter the LPF blocks sit at 5·fs


def control_table(result: dict, *, vin: float, vo: float, power: float, l: float, c: float, fs: float,
                  tau_i: float = 0.0, tau_v: float = 0.0, name: str = "auto_loop") -> dict:
    """A dc-dc control diagram from the single_loop / dual_loop template with the tuned gains.

    loop: the averaged plant for Bode / margins (the editor's 环路分析); code.blocks:
    the limits.  The PWM's own delay is left to the switching simulation.
    """
    if result.get("structure") not in STRUCTURES:
        raise TuneError("只有直流变换的电压单环、双环能生成控制框图；PFC 和逆变暂只给参数")
    model = MODELS[result["topology"]]
    rows = {row["loop"]: row for row in result["loops"]}
    dual = result["structure"] == "dual"
    table = json.loads((TEMPLATE_DIR / ("dual_loop.json" if dual else "single_loop.json")).read_text(encoding="utf-8"))
    table["name"] = name
    for block in table["blocks"]:
        if block["id"] == "pwm":
            block["text"] = block["text"].replace("100", f"{fs / 1e3:g}")
    plant = {"model": model, "vin": "Vin", "l": "L", "c": "C", "r": "Rload"}
    if model != "buck":
        plant["d"] = "D"
    params = {"Vin": vin, "L": l, "C": c, "Rload": float(f"{vo * vo / power:.6g}"), "fs": fs, "VM": 1}
    if model != "buck":
        params["D"] = float(f"{result['duty']:.6g}")
    lpf = lambda tau: {"lpf": {"fc": float(f"{1 / (TWO_PI * tau):.6g}") if tau else FILTER_FREE * fs}}
    pi = lambda row: {"pi": {"kp": float(f"{row['kp']:.4g}"), "ki": float(f"{row['ki']:.4g}")}}
    if dual:
        outer, inner = rows["outer"], rows["inner"]
        tf = {"piv": pi(outer), "pii": pi(inner), "pwm": {"gain": "1/VM"}, "lpfv": lpf(tau_v), "lpfi": lpf(tau_i)}
        plants = [{"from": "pwm", "to": "vo", **plant, "out": "v"}, {"from": "pwm", "to": "il", **plant, "out": "i"}]
        breaks = [{"at": "pwm", "label": "$T_{d}$ (cut at $d$)"}, {"at": "lpfv", "label": "$T_{v}$ (voltage loop)"}]
        limits = {"piv": outer["limits"], "lim": outer["limits"], "pii": inner["limits"], "pwm": inner["limits"]}
        closed = [{"from": "vref", "to": "vo", "label": "$v_{o}/V_{o,\\mathrm{ref}}$"}]
    else:
        row = rows["voltage"]
        tf = {"pi": pi(row), "pwm": {"gain": "1/VM"}, "lpf": lpf(tau_v)}
        plants = [{"from": "pwm", "to": "vo", **plant, "out": "v"}]
        breaks = [{"at": "pwm", "label": "$T(s)$"}]
        limits = {"pi": row["limits"], "lim": row["limits"], "pwm": row["limits"]}
        closed = [{"from": "ref", "to": "vo", "label": "$v_{o}/V_{o,\\mathrm{ref}}$"}]
    table["loop"] = {"params": params, "tf": tf, "plant": plants, "breaks": breaks, "closed": closed,
                     "freq": [10, fs]}
    table["code"] = {"fs": fs, "method": "tustin", "arith": "float",
                     "blocks": {k: {"min": float(f"{v['min']:.4g}"), "max": float(f"{v['max']:.4g}")}
                                for k, v in limits.items()}}
    return table


def closed_loop_section(result: dict, control: str, *, vref: float, voltage_probe: str,
                        current_probe: str | None = None, switches: list, complement: list | None = None,
                        dead_time: str | None = None, ramp: float | None = None) -> dict:
    """The circuit's closed_loop section that drives ``switches`` from the generated diagram."""
    dual = result["structure"] == "dual"
    if dual and not current_probe:
        raise TuneError("双环需要电感电流测量通道")
    ref = {"value": vref}
    if ramp:
        ref["ramp"] = ramp
    inputs = {("vref" if dual else "ref"): ref, "vo": {"probe": voltage_probe}}
    if dual:
        inputs["il"] = {"probe": current_probe}
    out = {"switches": list(switches)}
    if complement:
        out["complement"] = list(complement)
    if dead_time:
        out["dead_time"] = dead_time
    return {"control": control, "inputs": inputs, "outputs": {"pwm": out}}


# ---------------------------------------------------------------- one entry for CLI / MCP
DIRECT_KEYS = {"vin", "vout", "power", "fs", "l", "c", "rl", "vac", "vac_min", "vbus", "line_frequency",
               "vll", "output_frequency", "current_limit"}


def tune(spec: dict | None = None, topology: str | None = None, params: dict | None = None, *,
         structure: str = "dual", pm: float = DEFAULT_PM, fc_inner: float | None = None,
         fc_outer: float | None = None, filter_i: float = 0.0, filter_v: float = 0.0, stage: int | None = None,
         layout=None) -> dict:
    """Tune from a spec (via the sizing of item 3) or from direct values.

    Direct values (SI): dc-dc vin, vout, power, l, c, fs (rl, current_limit);
    PFC vac, vbus, power, l, c, fs (line_frequency); inverter3 vbus, vll, power, l, c, fs.
    With a spec, params override sizing requirements and l / c / fs override the sized parts.
    """
    params = dict(params or {})
    unknown = sorted(set(params) - DIRECT_KEYS - set(__import__("circuit_drawer.sizing", fromlist=["PARAMS"]).PARAMS))
    if unknown:
        raise TuneError(f"未知参数 {unknown}")
    common = {"pm": pm}
    if spec is not None:
        from . import sizing
        parts = {k: params.pop(k) for k in ("l", "c", "rl", "current_limit") if k in params}
        plan = sizing.design(spec, topology, {k: v for k, v in params.items() if k in sizing.PARAMS}, layout)
        if stage is None and len(plan["stages"]) > 1:
            raise TuneError(f"有 {len(plan['stages'])} 级，请用 stage 指明整定哪一级（1 起）")
        chosen = deepcopy(plan["stages"][(stage or 1) - 1])
        values = chosen["values"]
        for key, role in (("l", ("inductor", "filter_inductor")), ("c", ("a_capacitor", "output_capacitor",
                                                                            "bus_capacitor", "filter_capacitor"))):
            if key in parts:
                for name in role:
                    if name in values:
                        values[name] = parts[key]
        extra = {}
        if chosen["topology"] in MODELS:
            extra = {"structure": structure, "tau_i": filter_i, "tau_v": filter_v, "fc_i": fc_inner,
                     "fc_v": fc_outer, "rl": parts.get("rl", 0.0), "current_limit": parts.get("current_limit")}
            if chosen["requirements"].get("charge_current_max") and "current_limit" not in parts:
                extra["current_limit"] = None
        else:
            extra = {"fc_i": fc_inner, "fc_v": fc_outer, "tau_i": filter_i}
            if chosen["topology"] in ("boost_pfc", "totem_pole_pfc") and len(plan["stages"]) > 1:
                extra["load"] = "constant_power"      # the PFC feeds the inverter stage
        result = from_sizing(chosen, **common, **extra)
        result["sizing"] = {k: v for k, v in values.items()}
        return result
    if topology in MODELS:
        need = ("vin", "vout", "power", "l", "c", "fs")
        missing = [k for k in need if k not in params]
        if missing:
            raise TuneError(f"{topology} 需要 {missing}")
        return dc_dc(topology, params["vin"], params["vout"], params["power"], params["l"], params["c"],
                     params["fs"], rl=params.get("rl", 0.0), structure=structure, pm=pm, fc_i=fc_inner,
                     fc_v=fc_outer, tau_i=filter_i, tau_v=filter_v, current_limit=params.get("current_limit"))
    if topology in ("boost_pfc", "totem_pole_pfc"):
        missing = [k for k in ("vac", "vbus", "power", "l", "c", "fs") if k not in params]
        if missing:
            raise TuneError(f"{topology} 需要 {missing}")
        result = pfc(params["vac"], params["vbus"], params["power"], params["l"], params["c"], params["fs"],
                     line_frequency=params.get("line_frequency", 50.0), pm=pm, fc_i=fc_inner, fc_v=fc_outer,
                     tau_i=filter_i, vac_min=params.get("vac_min"))
        result["topology"] = topology
        return result
    if topology == "inverter3":
        missing = [k for k in ("vbus", "vll", "power", "l", "c", "fs") if k not in params]
        if missing:
            raise TuneError(f"inverter3 需要 {missing}")
        return inverter3(params["vbus"], params["vll"], params["power"], params["l"], params["c"], params["fs"],
                         output_frequency=params.get("output_frequency", 50.0), pm=pm, fc_i=fc_inner,
                         fc_v=fc_outer, tau_i=filter_i)
    raise TuneError("请给指标表，或用 topology 指定 buck / boost / buck_boost / boost_pfc / totem_pole_pfc / inverter3")
