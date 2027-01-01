"""A PV cell, module or string as a current source with the one-diode model.

The current source's own value (DC and wave) is the photocurrent I_ph, about the short-circuit
current at the present irradiance; the datasheet's four points at standard test conditions
(Voc, Isc, Vmp, Imp) fix the diode and the series resistance::

    I = I_ph - I_0 (exp((V + I R_s) / a) - 1) - (V + I R_s) / R_sh

a = n N_s k T / q is the modified ideality voltage (the cells' thermal voltage times their ideality
factor and count).  With R_sh left out, three conditions give a, I_0 and R_s:

1. open circuit: I_0 = I_sc / (exp(V_oc / a) - 1);
2. the maximum power point lies on the curve: R_s = (a ln((I_sc - I_mp) / I_0 + 1) - V_mp) / I_mp;
3. the power is flat there, dI/dV = -I_mp / V_mp: g / (1 + g R_s) = I_mp / V_mp with
   g = (I_sc - I_mp + I_0) / a (the diode's conductance at the maximum power point).

a is found by bisection on 3 over the range where R_s >= 0.  R_sh is then set to
RSH_FACTOR V_oc / I_sc (it moves the maximum power point by under 0.1 %), a DC path that keeps
the solver's junction node defined.  A knee too sharp for any R_s >= 0 (some small modules) is
fitted with R_s = 0 and the shunt resistance taking up the slope instead.  ngspice takes the diode as IS = I_0 and N = a / V_t at
TEMP_C.
"""
from __future__ import annotations

import math

BOLTZMANN_Q = 8.617333262e-5      # k / q, V per K
TEMP_C = 27.0                      # ngspice's default circuit temperature
RSH_FACTOR = 1000.0
FIELDS = ("pv_voc", "pv_isc", "pv_vmp", "pv_imp")


class PVError(ValueError):
    pass


def thermal_voltage(temp_c: float = TEMP_C) -> float:
    return BOLTZMANN_Q * (temp_c + 273.15)


def fit(voc: float, isc: float, vmp: float, imp: float) -> dict[str, float]:
    """The one-diode model of a datasheet's four points: a, i0, rs, rsh, and the diode's N."""
    for name, v in (("pv_voc", voc), ("pv_isc", isc), ("pv_vmp", vmp), ("pv_imp", imp)):
        if not (isinstance(v, (int, float)) and math.isfinite(v) and v > 0):
            raise PVError(f"{name} 要为正数")
    if not (vmp < voc and imp < isc):
        raise PVError("最大功率点要在开路电压、短路电流以内：pv_vmp < pv_voc，pv_imp < pv_isc")
    ff = vmp * imp / (voc * isc)
    if not 0.5 <= ff < 0.9:
        raise PVError(f"填充因数 Vmp·Imp/(Voc·Isc) = {ff:.3f}，实际光伏组件在 0.6～0.85 之间；请核对四个数")

    def model(a: float) -> tuple[float, float, float]:
        i0 = isc / math.expm1(voc / a)
        rs = (a * math.log((isc - imp) / i0 + 1) - vmp) / imp
        g = (isc - imp + i0) / a
        return i0, rs, g / (1 + g * rs) - imp / vmp

    # R_s >= 0 for a up to about (V_oc - V_mp) / -ln(1 - I_mp / I_sc); a small a makes R_s large
    hi = (voc - vmp) / -math.log(1 - imp / isc)
    lo = max(hi * 1e-3, voc / 600)       # exp(V_oc / a) stays within a double
    while model(hi)[1] < 0:
        hi *= 0.999
    if model(lo)[2] * model(hi)[2] <= 0:
        a = _bisect(lambda x: model(x)[2], lo, hi)
        i0, rs, _ = model(a)
        return {"a": a, "i0": i0, "rs": max(rs, 0.0), "rsh": RSH_FACTOR * voc / isc, "n": a / thermal_voltage()}
    # a knee sharper than R_sh = infinity allows (the slope at the maximum power point is too steep
    # even with R_s = 0): R_s = 0, and the shunt conductance G takes up the slope.  For a given a,
    # open circuit and the maximum power point are linear in I_0 and G:
    #   I_0 (exp(V_oc/a) - 1) + G V_oc = I_sc,   I_0 (exp(V_mp/a) - 1) + G V_mp = I_sc - I_mp
    def shunt(a: float) -> tuple[float, float, float]:
        e_oc, e_mp = math.expm1(voc / a), math.expm1(vmp / a)
        det = e_oc * vmp - e_mp * voc
        i0 = (isc * vmp - (isc - imp) * voc) / det
        g = (e_oc * (isc - imp) - e_mp * isc) / det
        return i0, g, (i0 / a) * (e_mp + 1) + g - imp / vmp
    a_lo, a_hi = lo, hi * 4
    found = [x for x in (a_lo * (a_hi / a_lo) ** (k / 400) for k in range(401))
             if shunt(x)[0] > 0 and shunt(x)[1] >= 0]
    pairs = [(x, y) for x, y in zip(found, found[1:]) if shunt(x)[2] * shunt(y)[2] <= 0]
    if not pairs:
        raise PVError("这组 Voc、Isc、Vmp、Imp 拟合不出单二极管模型（最大功率点处斜率对不上）；请核对四个数")
    a = _bisect(lambda x: shunt(x)[2], *pairs[0])
    i0, g, _ = shunt(a)
    rsh = 1 / g if g > 0 else RSH_FACTOR * voc / isc
    return {"a": a, "i0": i0, "rs": 0.0, "rsh": min(rsh, RSH_FACTOR * voc / isc), "n": a / thermal_voltage()}


def _bisect(f, lo: float, hi: float) -> float:
    f_lo = f(lo)
    for _ in range(200):
        mid = (lo + hi) / 2
        f_mid = f(mid)
        if (f_mid > 0) == (f_lo > 0):
            lo, f_lo = mid, f_mid
        else:
            hi = mid
    return (lo + hi) / 2


def current(params: dict[str, float], v: float, iph: float) -> float:
    """The source's current at terminal voltage v (Newton on the implicit equation)."""
    a, i0, rs, rsh = params["a"], params["i0"], params["rs"], params["rsh"]
    i = iph
    for _ in range(100):
        vj = v + i * rs
        e = math.exp(min(vj / a, 700))
        f = iph - i0 * (e - 1) - vj / rsh - i
        df = -i0 * e * rs / a - rs / rsh - 1
        step = f / df
        i -= step
        if abs(step) < 1e-12:
            break
    return i


def spice_lines(name: str, a_node: str, b_node: str, photocurrent: str, params: dict[str, float]) -> list[str]:
    """The model between the source's pins: the photocurrent into the junction, the diode and R_sh
    back to a, R_s out to b (the + terminal, as the current source's arrow points)."""
    j = f"cd_{name}_pvj"
    g = lambda v: f"{v:.15g}"
    lines = [f"B{name} {a_node} {j} I = {photocurrent}",
             f"D{name} {j} {a_node} Dpv_{name}",
             f".model Dpv_{name} D(IS={g(params['i0'])} N={g(params['n'])} RS=0 TNOM={g(TEMP_C)})",
             f"Rsh_{name} {j} {a_node} {g(params['rsh'])}"]
    if params["rs"] > 0:
        lines.append(f"Rs_{name} {j} {b_node} {g(params['rs'])}")
    else:
        lines.append(f"Vpv_{name} {j} {b_node} 0")
    return lines
