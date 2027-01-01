"""Design inductors and transformers from the simulated waveforms (磁件设计).

One instrumented ngspice transient (the same probes as the stress table) gives,
for every inductor and transformer, the flux-linkage waveform and the winding
currents. For each built-in gapped ETD core set the program then picks:

1. turns: the fewest turns that keep B = λ/(N·Amin) under the material Bsat at the
   design temperature with the k_sat current margin, then every larger count the
   window allows; the lowest-loss count wins;
2. air gap: solved so that N² · μ0·Ae·F(lg)/(lg + le/μi) equals the simulated L
   (F = McLyman fringing factor). A transformer without a modelled magnetising
   inductance gets an ungapped core;
3. wire: IEC 60317 enamelled round wire and parallel strand count, layered on the
   bobbin, with Dowell's AC resistance factor for each current harmonic;
4. losses and temperature: core loss by iGSE on each switching cycle, copper loss
   from the harmonic spectrum, and McLyman's natural-convection temperature rise.

The smallest core that passes saturation, window and temperature checks is
recommended. It is a first pass for buying parts and winding a sample, not a
substitute for bench measurement. User notes: docs/USER_MANUAL.zh-CN.md §6.3.
"""
from bisect import bisect_left, bisect_right
import csv
import hashlib
import json
import math
from pathlib import Path
import tempfile
import time
from uuid import uuid4

from . import spice, stress_table
from . import magnetics_powder as mp, magnetics_sheet, magnetics_windings as mw
from .magnetic_catalog import ALL_CORES, CORES, FAMILY_CORES, LITZ, MATERIALS, WIRES, core_named, matched_core, provenance, wire_area
from .parameter_search import interval, mean

FORMAT = "circuit-drawer.magnetics/1"
MU0 = 4e-7 * math.pi
RHO_CU_20 = 1.7241e-8  # Ω·m, IEC 60028 annealed copper
ALPHA_CU = 0.00393  # 1/K at 20 °C
INSULATION_MM = 0.1  # tape between windings of a transformer (functional, not safety, insulation)
MAX_TURNS = 400
STOP_AFTER_WORSE = 12  # stop the turn sweep once the loss has risen this many steps after its minimum
HARMONICS = 16  # switching-frequency harmonics resolved in each cycle
RESAMPLE = 64  # points per switching cycle for those harmonics
MIN_SAMPLES_PER_CYCLE = 8  # fewer simulator output points cannot resolve the ripple shape
# A transformer whose core stores the energy it passes on (flyback) saturates with its magnetising current, as an
# inductor does; one that hands it over while the primary is fed (forward, LLC, bridges) with its volt-seconds.
# The DC ampere-turns tell them apart (energy_storage): 1 or more for a flyback at any load, 0 for a bridge or an LLC,
# negative for a forward converter.
HELD_STORING = 0.5     # from here on the primary's current limit bounds the flux
HELD_MIXED = 0.1       # from here to HELD_STORING (asymmetrical half bridge): the volt-second check stays and says so
# The turns that hit the ratio are taken over a lower-loss count that misses it, up to this much more loss (12-30: a 3:1
# flyback was given 34:11 = 3.09, which moves the duty and the switch voltage by 3 %).
RATIO_EXACT = 2e-3     # a ratio written 0.333 for 1:3 counts as hit
RATIO_LOSS = 1.15

SETTINGS = {
    "material": ("N87", "磁芯材料：N87、N97、3C90、3C95、PC40。"),
    "temperature_c": (100.0, "设计温度（°C）：Bsat、磁损和铜电阻都按这一温度取值。"),
    "k_sat": (stress_table.FACTORS["k_sat"][0], "饱和裕量：全程峰值电流（或磁链）乘以该倍数后，磁密仍不超过 Bsat。默认值与应力表的电感饱和系数相同。"),
    "j_max": (5.0, "电流密度上限（A/mm²）：决定最少用多少股线，最终以温升判断。"),
    "ku": (0.5, "铜面积占骨架绕线面积的上限。McLyman 窗口利用系数 Ku≈0.4 除以骨架占用系数约 0.8。"),
    "dt_max": (40.0, "温升上限（K）：按 McLyman 自然对流经验式估算。"),
    "ratio_tol": (0.03, "变压器各绕组整数匝比相对仿真匝比的允许误差。"),
    "max_strands": (40, "每匝并绕股数上限。"),
    "min_gap_mm": (0.05, "气隙小于此值时提示：电感量对气隙公差敏感。"),
    "max_gap_ratio": (0.25, "中柱气隙上限，占单边窗口高度 D 的比例。气隙太大时边缘磁通强、靠近气隙的绕组局部发热，电感量估算也不准。"),
    "saturation": ("full", "饱和核对依据：full 按仿真全程峰值（含启动冲击，默认）；steady 按损耗窗口内的峰值（实物须有软启动，保证启动时不超过）；"
                   "limit 按限流保护点 current_limit_a（电感和反激这类靠磁芯储能的变压器），磁通由伏秒决定的变压器（正激、LLC、桥式）仍按损耗窗口内磁链。"),
    "current_limit_a": (0.0, "限流保护点（A）：saturation=limit 时，电感和反激变压器（原边电流）按 max(限流点, 稳态峰值) × k_sat 核饱和。"
                             "可写一个数（全部共用），也可写 {元件编号: 数值}。"),
    "wire": ("round", "导线：round 漆包圆线多股并绕（默认）；litz 利兹线；auto 两种都试，取损耗低的。"),
    "arrangement": ("sequential", "变压器绕法：sequential 原边、副边依次绕；interleaved 原边分两半夹住副边（P/2–S–P/2），"
                                  "漏感和邻近效应铜损更小，但多一道原副边绝缘。"),
    "core_family": ("etd", "磁芯：etd 铁氧体 ETD 双 E 磁芯（默认）；pq 铁氧体 PQ 磁芯（立式骨架，体积小）；e 铁氧体 E 磁芯（方中柱）；"
                           "ferrite 以上三种铁氧体都试；powder 粉芯磁环（只用于电感，不开气隙，电流越大电感量越低）；"
                           "all 全部都试，取体积最小的通过方案。"),
    "powder_material": ("auto", "粉芯材料：auto 逐个试 Kool Mµ 26/40/60/90、High Flux 26/60、XFlux 26/60、MPP 60/125、Edge 60；也可指定其中一个。"),
    "powder_floor": (0.5, "粉芯电感在饱和核对电流 × k_sat 下的电感量下限，占设计值的比例。默认 0.5：最坏时纹波最多变成两倍。"),
    "creepage_mm": (0.0, "安规爬电距离（mm）：大于 0 时变压器骨架两端各留一半宽度的挡墙，原副边之间包 3 层胶带（加强绝缘的做法）。"
                         "数值按所依据的安规标准和工作电压查表填写；0 为只做功能绝缘。"),
    "line_hz": (0.0, "工频（Hz）：铜损、磁损和温升按最后一个完整工频周期计算。0 为自动：电路里有正弦源时取最低的正弦频率，否则取最后 N 个开关周期；逆变器的正弦参考写在控制表里时请手动填写。"),
}
NOTES = [
    "磁芯默认为 ETD29 至 ETD59 双 E 磁芯配标准骨架（core_family 可加 PQ、E 磁芯或粉芯磁环），数据来源见下方；手册公差、批次差异未计入。",
    "电感量按仿真里的数值反算气隙；电感、磁密、损耗都未计公差、直流偏磁对磁损的影响和温度变化。",
    "电感（默认圆线）铜损按 Dowell 公式逐次谐波计算；变压器和选了利兹线的电感按窗口里逐层磁势分布计算"
    "（广义 Dowell 公式，各绕组电流按仿真里的相位叠加），能反映交错绕法和中心抽头两半轮流导通。并绕股线假设均流，"
    "利兹线假设完全换位；未计端部效应和气隙边缘磁场对绕组的附加损耗。",
    "漏感按同一磁势分布的磁场能量估算（一维模型），实测一般在 ±30 % 内。",
    "温升用 McLyman 经验式 ΔT=450·(P/At)^0.826（P 单位 W，At 为整件外表面积 cm²），只适合自然对流下的初选。",
    "安规：creepage_mm 大于 0 时按挡墙加 3 层胶带的做法排绕组，爬电距离数值须按所依据的标准和工作电压自行查表；"
    "未做三层绝缘线方案，也不判定标准是否满足，须做耐压测试。",
    "选定后请把建议的等效串联电阻、估算漏感回填到仿真里复核，并按工艺单绕制样品实测电感量、漏感、温升。",
]


def settings(values=None):
    values = dict(values or {})
    unknown = values.keys() - SETTINGS.keys()
    if unknown:
        raise ValueError("未知磁件设计参数：" + "、".join(sorted(unknown)) + "。可用：" + "、".join(SETTINGS))
    out = {}
    for key, (default, _) in SETTINGS.items():
        value = values.get(key, default)
        if key == "material":
            if value not in MATERIALS:
                raise ValueError("磁芯材料只支持 " + "、".join(MATERIALS))
        elif key in CHOICES:
            if value not in CHOICES[key]:
                raise ValueError(f"{key} 只能是 " + "、".join(CHOICES[key]) + "。")
        elif key == "current_limit_a" and isinstance(value, dict):
            for ref, limit in value.items():
                if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not math.isfinite(limit) or limit < 0:
                    raise ValueError(f"current_limit_a 里 {ref} 的限流点须为非负数字。")
            value = {str(ref): float(limit) for ref, limit in value.items()}
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"{key} 须为有限数字。")
        elif key == "k_sat" and value < 1:
            raise ValueError("k_sat 不能小于 1。")
        elif key == "ku" and not 0 < value <= 1:
            raise ValueError("ku 须在 0 到 1 之间。")
        elif key == "powder_floor" and not 0 < value <= 1:
            raise ValueError("powder_floor 须在 0 到 1 之间。")
        elif key == "max_gap_ratio" and not 0 < value <= 1:
            raise ValueError("max_gap_ratio 须在 0 到 1 之间。")
        elif key == "ratio_tol" and not 0 < value < 0.5:
            raise ValueError("ratio_tol 须在 0 到 0.5 之间。")
        elif key in ("j_max", "dt_max", "max_strands") and value <= 0:
            raise ValueError(f"{key} 须大于 0。")
        elif key in ("min_gap_mm", "line_hz", "current_limit_a", "creepage_mm") and value < 0:
            raise ValueError(f"{key} 不能为负。")
        out[key] = int(value) if key == "max_strands" else value
    if out["saturation"] == "limit" and not out["current_limit_a"]:
        raise ValueError("saturation=limit 需要填写 current_limit_a（限流保护点，A）。")
    return out


CHOICES = {"saturation": ("full", "steady", "limit"), "wire": ("round", "litz", "auto"),
           "arrangement": ("sequential", "interleaved"), "core_family": ("etd", "pq", "e", "ferrite", "powder", "all"),
           "powder_material": ("auto", *mp.POWDERS)}


def current_limit(cfg, ref):
    limit = cfg.get("current_limit_a") or 0.0
    return limit.get(ref, 0.0) if isinstance(limit, dict) else limit


def follows_current(spec):
    """Whether this part's flux follows its winding current: an inductor, or a transformer that stores the energy it
    passes on (flyback).  A current limit then bounds the flux; it does not in a transformer fed by volt-seconds."""
    return spec["kind"] == "L" or (spec.get("stored") or {}).get("kind") == "storing"


def saturation_flux(spec, cfg):
    """(flux linkage the saturation check uses, its basis in words)."""
    steady = max(abs(x) for x in spec["lambda_steady"])
    basis = cfg.get("saturation", "full")
    if basis == "full":
        return spec["lambda_peak"], "全程峰值"
    if basis == "steady":
        return steady, "损耗窗口内峰值"
    if not follows_current(spec):
        return steady, "损耗窗口内峰值（磁通由伏秒决定，限流点不参与）"
    limit = current_limit(cfg, spec["ref"])
    if not limit:
        return spec["lambda_peak"], "全程峰值（未给该" + ("电感" if spec["kind"] == "L" else "变压器") + "的限流点）"
    if spec["kind"] == "L":
        return spec["inductance"] * max(limit, spec["steady_peak_a"]), f"限流点 {limit:g} A"
    return max(spec["magnetizing_inductance"] * limit, steady), f"原边限流点 {limit:g} A（储能型变压器，磁通跟着原边电流走）"


def energy_storage(times, primary_i, magnetising):
    """Whether the core holds the secondaries' DC ampere-turns, over whole switching cycles: {kind, held}.

    im = ip + (the secondaries' ampere-turns, referred to the primary).  A flyback's secondary conducts after the
    primary has let go, so the core carries its DC on top of the primary's: held = mean(im) over the mean of what the
    secondaries carry is at least 1, at any load, with an active clamp and in an asymmetrical half-bridge flyback too.
    In a bridge or an LLC both polarities cancel (0); in a forward converter the primary carries the secondary's
    current at the same instant and im only adds to it (below 0)."""
    other = [m - i for i, m in zip(primary_i, magnetising)]
    carried = mean(times, [abs(x) for x in other])
    held = 0.0 if carried <= 0 else mean(times, magnetising) * math.copysign(1.0, mean(times, other)) / carried
    kind = "storing" if held >= HELD_STORING else "mixed" if held >= HELD_MIXED else "volt_seconds"
    return dict(kind=kind, held=held)


# ---------------------------------------------------------------- physics


def copper_resistivity(temperature):
    return RHO_CU_20 * (1 + ALPHA_CU * (temperature - 20))


def skin_depth(frequency, temperature):
    return math.sqrt(copper_resistivity(temperature) / (math.pi * frequency * MU0))


def dowell(delta, layers):
    """Dowell AC/DC resistance ratio for `layers` layers of equivalent thickness delta = h/δ."""
    if delta <= 0:
        return 1.0
    m2 = layers * layers
    if delta < 0.05:  # series expansion avoids cancellation in cosh − cos
        return 1 + (5 * m2 - 1) / 45 * delta ** 4
    if delta > 15:  # hyperbolic ratios tend to one
        return delta * (1 + 2 * (m2 - 1) / 3)
    first = (math.sinh(2 * delta) + math.sin(2 * delta)) / (math.cosh(2 * delta) - math.cos(2 * delta))
    second = (math.sinh(delta) - math.sin(delta)) / (math.cosh(delta) + math.cos(delta))
    return delta * (first + 2 * (m2 - 1) / 3 * second)


def fringing(gap_m, ae_m2, window_m):
    """McLyman fringing flux factor F = 1 + lg/√Ae · ln(2G/lg)."""
    if gap_m <= 0:
        return 1.0
    return 1 + gap_m / math.sqrt(ae_m2) * math.log(max(2 * window_m / gap_m, 1.0))


def solve_gap(inductance, turns, core, mu_r):
    """Total magnetic-path gap (m) giving the inductance; None if the ungapped core is too small."""
    ae, le, window = core.ae * 1e-6, core.le * 1e-3, core.window_height * 1e-3
    reluctance_core = le / mu_r
    if MU0 * turns ** 2 * ae / reluctance_core <= inductance:
        return None
    gap = MU0 * turns ** 2 * ae / inductance - reluctance_core
    for _ in range(40):
        new = MU0 * turns ** 2 * ae * fringing(gap, ae, window) / inductance - reluctance_core
        if abs(new - gap) <= 1e-12:
            gap = new
            break
        gap = new
    return gap if gap > 0 else None


def igse_density(times, flux, bounds, k, alpha, beta, *, window=None):
    """Time-averaged iGSE core-loss density (W/m³); each switching cycle [bounds[i], bounds[i+1]]
    is one flux loop with its own peak-to-peak swing, so a line-frequency envelope is followed."""
    integral = 2 * math.sqrt(math.pi) * math.exp(math.lgamma((alpha + 1) / 2) - math.lgamma(alpha / 2 + 1))
    ki = k / ((2 * math.pi) ** (alpha - 1) * 2 ** (beta - alpha) * integral)
    start, end = window or (bounds[0], bounds[-1])
    if not bounds[0] <= start < end <= bounds[-1]:
        raise ValueError("磁通周期没有覆盖损耗窗口")
    energy = 0.0
    for a, b in zip(bounds, bounds[1:]):
        if b <= start or a >= end:
            continue
        ts, bs = interval(times, flux, a, b)
        swing = max(bs) - min(bs)
        if swing <= 0:
            continue
        # Use the whole loop's swing, but charge only energy inside the requested window.
        if a < start or b > end:
            ts, bs = interval(ts, bs, max(a, start), min(b, end))
        acc = math.fsum(abs((y1 - y0) / (t1 - t0)) ** alpha * (t1 - t0)
                        for t0, t1, y0, y1 in zip(ts, ts[1:], bs, bs[1:]) if t1 > t0)
        energy += ki * swing ** (beta - alpha) * acc
    return energy / (end - start)


def cycle_spectrum(times, values, bounds, phasors=None):
    """Split a winding current, cycle by cycle, into its slow part and its switching ripple.

    Returns the time-weighted mean square of the cycle averages (DC plus any line-frequency
    envelope, Rac≈Rdc), the RMS² of each switching harmonic h·fsw (h ≤ HARMONICS) with fsw the
    average cycle rate, and the ripple RMS² left above them. With a `phasors` list, each cycle's
    (weight, [complex rms phasor of harmonic h]) is appended: a transformer's windings are then
    combined with their measured phases (magnetics_windings).
    """
    total = bounds[-1] - bounds[0]
    cos = [[math.cos(2 * math.pi * h * j / RESAMPLE) for j in range(RESAMPLE)] for h in range(1, HARMONICS + 1)]
    sin = [[math.sin(2 * math.pi * h * j / RESAMPLE) for j in range(RESAMPLE)] for h in range(1, HARMONICS + 1)]
    slow = ripple = 0.0
    harmonics = [0.0] * HARMONICS
    for a, b in zip(bounds, bounds[1:]):
        ts, ys = interval(times, values, a, b)
        weight = (b - a) / total
        avg = mean(ts, ys)
        slow += weight * avg * avg
        ripple += weight * max(0.0, mean(ts, ys, square=True) - avg * avg)
        grid, k = [], 0
        for j in range(RESAMPLE):
            t = a + (b - a) * j / RESAMPLE
            while k + 2 < len(ts) and ts[k + 1] <= t:
                k += 1
            t0, t1 = ts[k], ts[k + 1]
            grid.append(ys[k] + (ys[k + 1] - ys[k]) * (t - t0) / (t1 - t0) - avg if t1 > t0 else ys[k] - avg)
        cycle = []
        for h in range(HARMONICS):
            re = math.fsum(g * c for g, c in zip(grid, cos[h]))
            im = math.fsum(g * c for g, c in zip(grid, sin[h]))
            harmonics[h] += weight * 2 * (re * re + im * im) / RESAMPLE ** 2
            cycle.append(complex(re, -im) * math.sqrt(2) / RESAMPLE)
        if phasors is not None:
            phasors.append((weight, cycle))
    fsw = (len(bounds) - 1) / total
    bins = [((h + 1) * fsw, r2) for h, r2 in enumerate(harmonics) if r2 > 0]
    residual = max(0.0, ripple - math.fsum(harmonics))
    return slow, ripple, bins, residual


def winding_loss(winding, wire, turns, layer_start_mm, core, temp):
    """Copper loss, Rdc and layer data for one winding wound from layer_start_mm."""
    d_cu, d_out = wire
    area = wire_area(d_cu) * 1e-6
    strands = max(1, math.ceil(winding["rms"] / (winding["j_max"] * 1e6 * area)))
    if strands > winding["max_strands"]:
        return None
    # whole turns per layer: one turn's parallel strands lie side by side in the same layer
    per_layer = int(core.bobbin_width * 0.95 // d_out) // strands * strands
    if per_layer < 1:
        return None
    positions = turns * strands
    layers = math.ceil(positions / per_layer)
    build = layers * d_out
    mean_diameter = core.bobbin_inner + 2 * layer_start_mm + build
    mlt = math.pi * mean_diameter * 1e-3
    rho = copper_resistivity(temp)
    rdc = rho * turns * mlt / (strands * area)
    porosity = d_cu * min(per_layer, positions) / core.bobbin_width
    factor = (math.pi / 4) ** 0.75 * math.sqrt(porosity)
    def fr(frequency):
        return dowell(factor * d_cu * 1e-3 / skin_depth(frequency, temp), layers)
    ac = math.fsum(fr(f) * r2 for f, r2 in winding["bins"])
    # Ripple above the resolved harmonics is charged at the highest resolved frequency.
    loss = rdc * (winding["slow_ms"] + ac + fr((HARMONICS + 1) * winding["fsw"]) * winding["residual"])
    fr_fund = dowell(factor * d_cu * 1e-3 / skin_depth(winding["fsw"], temp), layers) if winding["fsw"] else 1.0
    return dict(wire_mm=d_cu, outer_mm=d_out, strands=strands, layers=layers, build_mm=build,
                copper_mm2=turns * strands * area * 1e6, mlt_mm=mlt * 1e3, rdc_ohm=rdc,
                fr_at_fsw=fr_fund, copper_w=loss)


def best_wire(winding, turns, layer_start_mm, room_mm, core, temp):
    best = None
    for wire in WIRES:
        result = winding_loss(winding, wire, turns, layer_start_mm, core, temp)
        if result is None or result["build_mm"] > room_mm + 1e-9:
            continue
        if best is None or result["copper_w"] < best["copper_w"]:
            best = result
    return best


def _conductors(rms, cfg):
    """Conductor choices for one winding at the current-density limit."""
    need = rms / (cfg["j_max"] * 1e6)
    out = []
    if cfg["wire"] in ("round", "auto"):
        for d, d_out in WIRES:
            strands = max(1, math.ceil(need / (wire_area(d) * 1e-6)))
            if strands <= cfg["max_strands"]:
                out.append(mw.Conductor("round", d, strands, d_out))
    if cfg["wire"] in ("litz", "auto"):
        for d, bundles in LITZ.items():
            for n, outer in bundles:
                if n * wire_area(d) * 1e-6 >= need:
                    out.append(mw.Conductor("litz", d, n, outer))
                    break
    return out


def build_layout(core, cfg, windings, turns):
    """Sections inside to outside, the insulation after each, the winding breadth and the side margin (mm)."""
    margin = cfg.get("creepage_mm", 0.0) / 2 if len(windings) > 1 else 0.0
    breadth = core.bobbin_width * 0.95 - 2 * margin
    if len(windings) > 1 and cfg.get("arrangement") == "interleaved":
        first = (turns[0] + 1) // 2
        sections = [(0, first)] + [(i, t) for i, t in enumerate(turns) if i] + ([(0, turns[0] - first)] if turns[0] - first else [])
    else:
        sections = list(enumerate(turns))
    reinforced = cfg.get("creepage_mm", 0.0) > 0
    gaps = []
    for (wa, _), (wb, _) in zip(sections, sections[1:]):
        crossing = (wa == 0) != (wb == 0)
        gaps.append(mw.SAFETY_TAPE_LAYERS * mw.TAPE_MM if crossing and reinforced else INSULATION_MM)
    return sections, gaps, breadth, margin


def place_windings(spec, core, cfg, turns, temp, conductors=None):
    """Wire, layers and copper loss of every winding from the field across the window; or a reason string.

    Conductors are chosen by coordinate descent on the total copper loss (two passes over the windings),
    starting from the thickest wire of each winding that keeps the whole build inside the bobbin."""
    windings = spec["windings"]
    rho = copper_resistivity(temp)
    sections, gaps, breadth, margin = build_layout(core, cfg, windings, turns)
    if breadth <= 0:
        return "安规挡墙占满了骨架宽度。"
    room = core.build_height
    harmonic = spec.get("_harmonic")
    if harmonic is None:
        phasors = [w.get("phasors") or [] for w in windings]
        if len(windings) == 1 and not phasors[0]:
            # an inductor: its own spectrum is enough (no cross terms)
            grams = [(f, [[r2]]) for f, r2 in windings[0]["bins"]]
            harmonic = mw.HarmonicSpecs([dict(w) for w in windings], grams, (HARMONICS + 1) * windings[0]["fsw"])
            signs = [1]
        else:
            if not all(phasors):
                raise ValueError("变压器绕组缺少逐周期谐波相量，不能按磁势分布计算铜损。")
            weights = [wt for wt, _ in phasors[0]]
            cycles = [[c for _, c in p] for p in phasors]
            signs = mw.mmf_signs(windings, cycles, weights)
            harmonic = mw.harmonic_specs([dict(w) for w in windings], cycles, weights, windings[0]["fsw"],
                                         HARMONICS, (HARMONICS + 1) * windings[0]["fsw"])
        for w, sign in zip(harmonic, signs):
            w["sign"] = sign
        spec["_harmonic"] = harmonic

    def build_with(choice):
        try:
            build = mw.Build(core, sections, choice, harmonic, breadth, rho, gaps)
        except ValueError:
            return None
        return build if build.height <= room + 1e-9 else None

    options = conductors or [_conductors(w["rms"], cfg) for w in windings]
    if any(not o for o in options):
        return "按电流密度上限找不到可用的导线（股数超过上限）。"
    # start: for each winding the conductor whose layers take the least height (whole turns per layer)
    def height(cond, t):
        laid = mw.lay_section(None, t, cond, breadth)
        return math.inf if laid is None else len(laid) * cond.outer_mm
    choice = [min(o, key=lambda c, t=t: (height(c, t), c.outer_mm)) for o, t in zip(options, turns)]
    if build_with(choice) is None:
        return "绕组在骨架里排不下（层数超出骨架高度）。"
    best_loss = math.fsum(build_with(choice).copper_loss(harmonic, rho))
    for _ in range(2):
        changed = False
        for i, opts in enumerate(options):
            for cand in opts:
                if cand is choice[i]:
                    continue
                trial = choice[:i] + [cand] + choice[i + 1:]
                build = build_with(trial)
                if build is None:
                    continue
                loss = math.fsum(build.copper_loss(harmonic, rho))
                if loss < best_loss - 1e-12:
                    best_loss, choice, changed = loss, trial, True
        if not changed:
            break
    build = build_with(choice)
    losses = build.copper_loss(harmonic, rho)
    to20 = copper_resistivity(20.0) / rho
    parts = []
    for i, (w, t, cond, loss) in enumerate(zip(windings, turns, choice, losses)):
        layers = sum(sec["layers"] for sec in build.sections if sec["winding"] == i)
        rdc = build.rdc(i)
        parts.append(dict(name=w["name"], turns=t, rms_a=w["rms"], ratio=w["ratio"], wire_mm=cond.strand_mm,
                          strands=cond.strands, conductor=cond.as_dict(), conductor_label=cond.label(),
                          outer_mm=cond.outer_mm, layers=layers, rdc_ohm=rdc, rdc_20c_ohm=rdc * to20,
                          copper_mm2=t * cond.area_m2 * 1e6, copper_w=loss,
                          mlt_mm=1e3 * math.fsum(l["mlt"] * l["turns"] for l in build.layers if l["winding"] == i) / t))
    fill = math.fsum(p["copper_mm2"] for p in parts) / core.window_area
    leakage = {}
    if len(windings) > 1:
        for i in range(1, len(windings)):
            leakage[windings[i]["name"]] = build.leakage(0, i, turns)
    names = [w["name"] for w in windings]
    layout = dict(arrangement=cfg.get("arrangement", "sequential") if len(windings) > 1 else None,
                  breadth_mm=breadth, margin_mm=margin, build_mm=build.height, room_mm=room,
                  sections=[dict(winding=names[sec["winding"]], turns=sec["turns"], layers=sec["layers"],
                                 per_layer=sec["per_layer"], r0_mm=sec["r0"], r1_mm=sec["r1"],
                                 insulation_after_mm=sec.get("insulation_after_mm", 0.0),
                                 conductor=parts[sec["winding"]]["conductor_label"]) for sec in build.sections])
    return parts, fill, dict(leakage_h=leakage, winding_layout=layout)


def design_on_core(spec, core, cfg):
    """Best turn count on one core, or a rejection reason."""
    material = MATERIALS[cfg["material"]]
    selected = matched_core(core, material.name)
    if selected is None:
        return dict(core=core.name, shape=core.shape, material=material.name, ok=False,
                    reason=f"{core.name} {material.name} 缺可核对的厂家料号和有效截面。")
    core = selected
    temp = cfg["temperature_c"]
    bsat = material.saturation(temp)
    mu_r = material.permeability(temp)
    amin, ae = core.amin * 1e-6, core.ae * 1e-6
    lam_basis, _ = saturation_flux(spec, cfg)
    lam_peak = lam_basis * cfg["k_sat"]
    n_min = max(1, math.ceil(lam_peak / (bsat * amin) - 1e-12))
    if spec["gap_inductance"]:
        while n_min <= MAX_TURNS and solve_gap(spec["gap_inductance"], n_min, core, mu_r) is None:
            n_min += 1
    windings = spec["windings"]
    k_core, alpha, beta, extrapolated = material.coefficients(spec["fsw"], temp)
    best, exact, worse, reason = None, None, 0, None
    if n_min > MAX_TURNS:
        reason = f"饱和所需匝数超过 {MAX_TURNS} 匝，磁芯太小。"
    for n_p in range(n_min, MAX_TURNS + 1):
        turns = [max(1, round(n_p * w["ratio"])) for w in windings]
        errors = [abs(t / n_p - w["ratio"]) / w["ratio"] for t, w in zip(turns, windings)]
        if max(errors) > cfg["ratio_tol"]:
            reason = reason or "找不到满足匝比误差的整数匝数组合。"
            continue
        copper_min = math.fsum(t * w["rms"] / (cfg["j_max"] * 1e6) for t, w in zip(turns, windings))
        if copper_min > cfg["ku"] * core.window_area * 1e-6:
            reason = reason or "按电流密度上限所需的铜面积超过骨架窗口。"
            break
        gap = None
        if spec["gap_inductance"]:
            gap = solve_gap(spec["gap_inductance"], n_p, core, mu_r)
            if gap is None:
                continue
            if gap * 1e3 > cfg["max_gap_ratio"] * core.D:
                # The gap only grows with more turns.
                reason = reason or (f"按饱和所需的 {n_p} 匝，气隙要 {gap * 1e3:.2f} mm，超过工艺上限 "
                                    f"{cfg['max_gap_ratio'] * core.D:.2f} mm，磁芯太小。")
                break
        extra = {}
        if spec["kind"] != "L" or cfg.get("wire", "round") != "round":
            placed = place_windings(spec, core, cfg, turns, temp)
            if isinstance(placed, str):
                reason = reason or placed
                continue
            parts, fill, extra = placed
            if fill > cfg["ku"]:
                reason = reason or "铜面积超过骨架窗口利用上限。"
                continue
        else:
            # Each winding gets a radial build share in proportion to its ampere-turns.
            weights = [t * w["rms"] for t, w in zip(turns, windings)]
            room = core.build_height - INSULATION_MM * (len(windings) - 1)
            layer_start, parts, ok = 0.0, [], True
            for t, w, weight in zip(turns, windings, weights):
                share = room * weight / sum(weights) if sum(weights) > 0 else room / len(windings)
                part = best_wire(dict(w, j_max=cfg["j_max"], max_strands=cfg["max_strands"]), t, layer_start, share, core, temp)
                if part is None:
                    ok = False
                    break
                parts.append(dict(part, name=w["name"], turns=t, rms_a=w["rms"], ratio=w["ratio"]))
                layer_start += part["build_mm"] + INSULATION_MM
            if not ok:
                reason = reason or "绕组在骨架里排不下（层数超出骨架高度）。"
                continue
            fill = math.fsum(p["copper_mm2"] for p in parts) / core.window_area
            if fill > cfg["ku"]:
                reason = reason or "铜面积超过骨架窗口利用上限。"
                continue
        flux = [lam / (n_p * ae) for lam in spec["lambda_steady"]]
        b_peak = lam_basis / (n_p * amin)
        density = igse_density(spec["times"], flux, spec["bounds"], k_core, alpha, beta)
        core_w = density * core.ve * 1e-9
        copper_w = math.fsum(p["copper_w"] for p in parts)
        total = core_w + copper_w
        rise = 450 * (total / (core.surface_area / 100)) ** 0.826
        candidate = dict(core=core.name, shape=core.shape, material=material.name, core_part=core.core_part, turns=n_p, windings=parts,
                         gap_mm=None if gap is None else gap * 1e3,
                         spacer_mm=None if gap is None else gap * 1e3 / 2,
                         al_nh=None if not spec["gap_inductance"] else spec["gap_inductance"] / n_p ** 2 * 1e9,
                         b_peak_t=b_peak, b_check_t=b_peak * cfg["k_sat"], bsat_t=bsat,
                         b_pp_t=max(flux) - min(flux), core_w=core_w, copper_w=copper_w, total_w=total,
                         temperature_rise_k=rise, window_fill=fill, steinmetz_extrapolated=extrapolated,
                         box_volume_cm3=core.box_volume / 1000, warnings=[], ratio_error=max(errors), **extra)
        if gap is not None and gap * 1e3 < cfg["min_gap_mm"]:
            candidate["warnings"].append(f"气隙 {gap * 1e3:.3f} mm 很小，电感量对研磨公差敏感。")
        if extrapolated:
            candidate["warnings"].append("开关频率超出材料损耗数据的频率范围，磁损为外推值。")
        if rise > cfg["dt_max"]:
            reason = reason or f"温升超过 {cfg['dt_max']:g} K。"
            candidate["over_temperature"] = True
        rank = lambda c: (not c.get("over_temperature"), -c["total_w"])
        if candidate["ratio_error"] <= RATIO_EXACT and (exact is None or rank(candidate) > rank(exact)):
            exact = candidate
        if best is None or rank(candidate) > rank(best):
            best, worse = candidate, 0
        else:
            worse += 1
            if worse >= STOP_AFTER_WORSE and not best.get("over_temperature"):
                break
    if best is None:
        return dict(core=core.name, shape=core.shape, ok=False,
                    reason=reason or "没有可行的匝数。", n_min=n_min)
    if exact is not None and exact.get("over_temperature") == best.get("over_temperature") and exact["total_w"] <= RATIO_LOSS * best["total_w"]:
        best = exact
    if best["ratio_error"] > RATIO_EXACT:
        best["warnings"].append(ratio_note(best["windings"], best["ratio_error"]))
    best["ok"] = not best.get("over_temperature")
    if not best["ok"]:
        best["reason"] = f"最低损耗方案温升 {best['temperature_rise_k']:.1f} K，超过 {cfg['dt_max']:g} K。"
    return best


def ratio_note(windings, error):
    """The wound ratio beside the simulated one, when whole turns miss it."""
    first = windings[0]
    told = "，".join(f"{first['name']}:{w['name']} = {first['turns']}:{w['turns']}（{first['turns'] / w['turns']:.4g}，仿真 {1 / w['ratio']:.4g}）"
                    if w["ratio"] <= 1 else
                    f"{w['name']}:{first['name']} = {w['turns']}:{first['turns']}（{w['turns'] / first['turns']:.4g}，仿真 {w['ratio']:.4g}）"
                    for w in windings[1:])
    return f"实际匝比和仿真差 {error * 100:.1f} %：{told}。占空比和器件电压跟着变，绕制前按实际匝比复核仿真；要更准就把 ratio_tol 填小。"


def ferrite_cores(family, kind):
    """Ferrite core sets tried for a core_family; transformers fall back to ETD when only powder is asked for."""
    if family in ("ferrite", "all"):
        return ALL_CORES
    if family == "powder":
        return () if kind == "L" else CORES
    return FAMILY_CORES[family]


def design(spec, cfg, cores=None):
    """Every core's best design and the smallest passing one."""
    family = cfg.get("core_family", "etd")
    if cores is None:
        cores = ferrite_cores(family, spec["kind"])
    results = [design_on_core(spec, core, cfg) for core in cores]
    if family in ("powder", "all") and spec["kind"] == "L":
        flux, _ = saturation_flux(spec, cfg)
        results += mp.design(spec, cfg, flux / spec["inductance"], _conductors(spec["windings"][0]["rms"], cfg))
    passing = [r for r in results if r["ok"]]
    recommended = min(passing, key=lambda r: (r["box_volume_cm3"], r["total_w"])) if passing else None
    warnings = []
    full, window = spec["lambda_peak"], max(abs(x) for x in spec["lambda_steady"])
    used, basis = saturation_flux(spec, cfg)
    if window > 0 and full > 1.5 * window:
        if used >= full and cfg.get("saturation") == "limit":
            pass                                     # the limit is above everything the run saw: nothing to advise
        elif used >= full:
            warnings.append(f"饱和由启动或动态过程决定：全程峰值是损耗窗口内峰值的 {full / window:.1f} 倍。"
                            "若实物有软启动或限流，可把 saturation 设为 limit（填限流点）或 steady 再设计，磁芯可小很多。")
        else:
            low = f"饱和按{basis}核对，比仿真全程峰值低 {(1 - used / full) * 100:.0f} %："
            warnings.append(low + ("实物必须有软启动或逐周期限流，保证启动和故障时电流不超过这个值，否则磁芯会饱和。" if follows_current(spec) else
                                   "实物必须有软启动。逐周期限流管不住伏秒，启动和突变时磁通超过这个值，磁芯会饱和。"))
    if cfg.get("saturation") == "limit" and follows_current(spec):
        limit = current_limit(cfg, spec["ref"])
        if limit and limit < spec["steady_peak_a"]:
            warnings.append(f"限流点 {limit:g} A 低于稳态峰值电流 {spec['steady_peak_a']:.4g} A：正常工作就会触发限流，饱和改按稳态峰值核对。")
    elif cfg.get("saturation") == "limit" and (spec.get("stored") or {}).get("kind") == "mixed":
        warnings.append(f"磁芯承担了副边约 {spec['stored']['held'] * 100:.0f} % 的直流安匝，磁通既跟伏秒也跟电流走，限流点没有参与核对："
                        "请把 saturation 设为 full，并让仿真包含过流或启动的最坏情况。")
    elif cfg.get("saturation") != "limit" and current_limit(cfg, spec.get("ref")):
        warnings.append(f"填了限流点 {current_limit(cfg, spec['ref']):g} A，但饱和核对依据是 {cfg.get('saturation', 'full')}，限流点没有用上；"
                        "要按它核对请把 saturation 设为 limit。")
    if recommended:
        recommended = dict(recommended, warnings=warnings + recommended["warnings"])
        if spec["kind"] == "L":
            winding = recommended["windings"][0]
            recommended["series_resistance_ohm"] = winding["copper_w"] / winding["rms_a"] ** 2
        elif len(spec["windings"]) > 1:
            recommended["alternative"] = _other_arrangement(spec, recommended, cfg)
    return dict(recommended=recommended, candidates=results, warnings=warnings,
                saturation_basis=basis, saturation_flux_wb=used)


def _other_arrangement(spec, rec, cfg):
    """Copper loss and leakage of the recommended transformer wound the other way, same core and turns."""
    other = "interleaved" if cfg.get("arrangement", "sequential") == "sequential" else "sequential"
    core = core_named(rec["core"])
    turns = [w["turns"] for w in rec["windings"]]
    placed = place_windings(spec, core, dict(cfg, arrangement=other), turns, cfg["temperature_c"])
    if isinstance(placed, str):
        return dict(arrangement=other, reason=placed)
    parts, fill, extra = placed
    return dict(arrangement=other, copper_w=math.fsum(p["copper_w"] for p in parts), leakage_h=extra["leakage_h"],
                windings=[dict(name=p["name"], conductor=p["conductor_label"], layers=p["layers"]) for p in parts],
                window_fill=fill)


# ---------------------------------------------------------------- simulation


class MagneticTrace(stress_table.DeviceTrace):
    """Stress-table probes plus each transformer's magnetising-inductance current."""

    def extra_vectors(self, layout, names, node):
        components = layout.extra["simulation"]["components"]
        self.magnetising = {}
        for element in layout.elements:
            if element.kind != "transformer":
                continue
            value = components.get(element.id, {}).get("magnetizing_inductance", "0")
            if spice.number(value, element.id) > 0:
                name = names[element.id]
                self.vectors["im:" + element.id] = f"i(Lmag_{name})"
                self.magnetising[element.id] = spice.number(value, element.id)


def _ratios(element, cfg):
    from .layout import windings
    ratio = spice.number(cfg.get("ratio", "1"), element.id)
    out = []
    for w, *_ in windings(element):
        if w == "p":
            out.append((w, 1.0))
        elif w == "s":
            out.append((w, ratio))
        elif w in ("s1", "s2"):
            out.append((w, ratio / 2))
        else:
            out.append((w, spice.number(cfg.get(f"ratio_{w}", "1"), element.id)))
    return out


def _winding(name, ratio, times, current, bounds, phases=True):
    phasors = [] if phases else None
    slow, ripple, bins, residual = cycle_spectrum(times, current, bounds, phasors)
    out = dict(name=name, ratio=ratio, rms=math.sqrt(mean(times, current, square=True)), dc=mean(times, current),
               ac_rms=math.sqrt(ripple), slow_ms=slow, bins=bins, residual=residual,
               fsw=(len(bounds) - 1) / (bounds[-1] - bounds[0]))
    if phases:
        out["phasors"] = phasors
    return out


def line_frequency(layout, fsw):
    """Lowest sine-source frequency well below the switching rate, else 0."""
    found = []
    for ref, cfg in layout.extra["simulation"]["components"].items():
        wave = cfg.get("wave") if isinstance(cfg, dict) else None
        if isinstance(wave, dict) and wave.get("kind") == "sine":
            f = spice.number(wave.get("frequency", "50"), ref)
            if 0 < f < fsw / 10:
                found.append(f)
    return min(found, default=0.0)


def thermal_window(edges, cycles, line_hz, start_time):
    """Switching-cycle boundaries for the loss and temperature estimate, or a reason.

    With a line frequency the window is the last whole line period, rounded to whole switching
    cycles: a PFC or inverter winding stopped near a zero crossing or a peak then gives the same
    RMS. Without one it is the last `cycles` switching cycles.
    """
    if not line_hz:
        return edges[-cycles - 1:], None
    begin = edges[-1] - 1 / line_hz
    if begin < start_time or begin < edges[0]:
        return None, (f"仿真不足一个完整工频周期（{line_hz:g} Hz，需要最后 {1e3 / line_hz:g} ms 都在开关），"
                      "不推荐线径、损耗和温升；请延长仿真时间。")
    first = bisect_left(edges, begin)
    if first > 0 and begin - edges[first - 1] < edges[first] - begin:
        first -= 1
    return edges[first:], None


def _flux_from_voltage(times, voltage):
    lam, out = 0.0, [0.0]
    for ta, tb, a, b in zip(times, times[1:], voltage, voltage[1:]):
        lam += (a + b) / 2 * (tb - ta)
        out.append(lam)
    centre = (max(out) + min(out)) / 2
    return [x - centre for x in out]


def specs(trace, times, data, cycles, line_hz=0.0):
    """Design inputs for every magnetic part, or the reason it cannot be designed."""
    edges = {key[5:]: stress_table.rising_edges(times, values) for key, values in data.items() if key.startswith("gate:")}
    steady = stress_table.last_cycles(edges, cycles, times[-1])
    components = trace.layout.extra["simulation"]["components"]
    elements = {e.id: e for e in trace.layout.elements}
    reason, bounds = steady["reason"], None
    if not reason:
        ticks = edges[steady["reference"]]
        line_hz = line_hz or line_frequency(trace.layout, cycles / (steady["end_s"] - steady["start_s"]))
        bounds, reason = thermal_window(ticks, cycles, line_hz, times[0])
    if not reason:
        a, b = bisect_left(times, bounds[0]), bisect_right(times, bounds[-1])
        if (b - a) / (len(bounds) - 1) < MIN_SAMPLES_PER_CYCLE:
            reason = (f"仿真输出平均每个开关周期不足 {MIN_SAMPLES_PER_CYCLE} 个采样点，算不出开关纹波的谐波，"
                      "不推荐线径、损耗和温升；请减小最大步长。")
    info = dict(reference=steady["reference"], line_hz=line_hz or None, reason=reason,
                  cycles=None if bounds is None else len(bounds) - 1,
                  start_s=None if bounds is None else bounds[0], end_s=None if bounds is None else bounds[-1])
    out = []
    if reason:
        for element in elements.values():
            if element.kind in ("L", "transformer"):
                out.append(dict(ref=element.id, kind=element.kind, reason=reason))
        return info, out
    start, end = bounds[0], bounds[-1]
    fsw = (len(bounds) - 1) / (end - start)

    def window(key):
        ts, ys = interval(times, data[key], start, end)
        return list(ts), list(ys)

    for ref, element in elements.items():
        if element.kind not in ("L", "transformer"):
            continue
        if ref in trace.averaged:
            out.append(dict(ref=ref, kind=element.kind, reason="平均桥臂模型没有开关纹波，不能设计磁件。"))
            continue
        cfg = components.get(ref, {})
        if element.kind == "L":
            key = "i:" + ref
            if key not in data:
                out.append(dict(ref=ref, kind="L", reason="模型未提供电感电流。"))
                continue
            inductance = spice.number(cfg.get("value", "0"), ref)
            ts, current = window(key)
            peak = max(abs(x) for x in data[key])
            if peak <= 0 or inductance <= 0:
                out.append(dict(ref=ref, kind="L", reason="电感电流为零或电感量未填写。"))
                continue
            out.append(dict(ref=ref, kind="L", inductance=inductance, gap_inductance=inductance, fsw=fsw,
                            times=ts, lambda_steady=[inductance * i for i in current], lambda_peak=inductance * peak,
                            peak_current_a=peak, steady_peak_a=max(abs(i) for i in current), bounds=bounds,
                            windings=[_winding("L", 1.0, ts, current, bounds)]))
            continue
        ratios = _ratios(element, cfg)
        windings = []
        for name, ratio in ratios:
            key = f"i:{ref}:{name}"
            if key not in data:
                break
            ts, current = window(key)
            windings.append(_winding(name, ratio, ts, current, bounds))
        if len(windings) != len(ratios):
            out.append(dict(ref=ref, kind="transformer", reason="模型未提供全部绕组电流。"))
            continue
        lm = trace.magnetising.get(ref)
        if lm:
            ts, im = window("im:" + ref)
            lam_steady = [lm * i for i in im]
            lam_peak = lm * max(abs(x) for x in data["im:" + ref])
            basis = "励磁电感电流"
            stored = energy_storage(ts, window(f"i:{ref}:p")[1], im)
        else:
            ts, vp = window(f"v:{ref}:p")
            lam_steady = _flux_from_voltage(ts, vp)
            swing_full = stress_table.flux_swing(times, data[f"v:{ref}:p"])
            lam_peak = max(max(abs(x) for x in lam_steady), swing_full / 2)
            basis = "原边伏秒积分（无直流偏磁假设）"
            stored = None
        if lam_peak <= 0:
            out.append(dict(ref=ref, kind="transformer", reason="原边磁链为零，变压器未工作。"))
            continue
        out.append(dict(ref=ref, kind="transformer", gap_inductance=lm or None, magnetizing_inductance=lm or None,
                        fsw=fsw, times=ts, lambda_steady=lam_steady, lambda_peak=lam_peak, flux_basis=basis,
                        bounds=bounds, windings=windings, stored=stored,
                        steady_peak_a=max(abs(i) for i in im) if lm else None,
                        simulated_leakage=spice.number(cfg.get("leakage_inductance", "0"), ref) or None))
    return info, out


def run(layout, *, window="last:8", options=None, profile="ieee-single", base_dir=None,
        ngspice=None, timeout=180, should_stop=None):
    since = time.monotonic()
    cycles, _ = stress_table.settings(window, None)
    cfg = settings(options)
    trace = MagneticTrace()
    deck = spice.make_deck(layout, profile, base_dir, capture=trace.capture)
    engine = spice.executable(ngspice)
    if not engine:
        raise ValueError("未找到 ngspice，请指定 ngspice 可执行文件。")
    from .probe_records import probed
    with probed(deck, trace, engine, timeout, prefix="cd_magnetics_", should_stop=should_stop, since=since) as made:
        made.inspect(deck)
        times, data = stress_table._read(made.states, trace, deck)
    steady, items = specs(trace, times, data, cycles, cfg["line_hz"])
    parts = []
    for spec in items:
        if "reason" in spec:
            parts.append(dict(ref=spec["ref"], kind=spec["kind"], reason=spec["reason"]))
            continue
        result = design(spec, cfg)
        summary = {k: v for k, v in spec.items()
                   if k not in ("times", "lambda_steady", "windings", "bounds") and not k.startswith("_")}
        summary["windings"] = [{k: w[k] for k in ("name", "ratio", "rms", "dc", "ac_rms")} for w in spec["windings"]]
        parts.append(dict(ref=spec["ref"], kind=spec["kind"], inputs=summary, **result))
    report = dict(format=FORMAT, circuit=layout.name, window=steady, settings=cfg,
                  setting_notes={k: v[1] for k, v in SETTINGS.items()}, parts=parts,
                  catalog={**provenance(), **mp.provenance()}, notes=NOTES, device_probes=made.about())
    report["deck_sha256"] = hashlib.sha256(deck.text.encode("ascii")).hexdigest()
    return report


# ---------------------------------------------------------------- report


def _n(value, digits=4):
    return "—" if value is None else f"{value:.{digits}g}"


def _wires(windings):
    return "；".join(f"{w['name']} {w['turns']} 匝 " + (w.get("conductor_label") or f"φ{w['wire_mm']:g} mm×{w['strands']} 股")
                    + f" {w['layers']} 层" for w in windings)


SATURATION_WORDS = {"full": "饱和按全程峰值核对", "steady": "饱和按损耗窗口内的峰值核对（实物须有软启动）",
                    "limit": "饱和按限流保护点核对，磁通由伏秒决定的变压器除外（见各磁件的核对依据）"}


def markdown(report):
    from .probe_records import solver_lines
    cfg = report["settings"]
    w = report["window"]
    lines = [f"# {report['circuit']} 磁件设计", "",
             f"材料 {cfg['material']}，设计温度 {cfg['temperature_c']:g} °C，饱和裕量 ×{cfg['k_sat']:g}，"
             f"电流密度上限 {cfg['j_max']:g} A/mm²，温升上限 {cfg['dt_max']:g} K。"
             + (w["reason"] if w.get("reason") else
                (f"损耗、线径和温升按最后一个完整工频周期（{w['line_hz']:g} Hz，{w['reference']} 的 {w['cycles']} 个开关周期，"
                 if w.get("line_hz") else f"损耗、线径和温升按 {w['reference']} 最后 {w['cycles']} 个开关周期（")
                + f"{_n(w['start_s'])}–{_n(w['end_s'])} s）计算；" + SATURATION_WORDS[cfg.get("saturation", "full")] + "。"),
             *solver_lines(report), ""]
    if cfg.get("wire", "round") != "round" or cfg.get("arrangement", "sequential") != "sequential" or cfg.get("creepage_mm"):
        lines.extend([f"导线 {cfg.get('wire', 'round')}，变压器绕法 {cfg.get('arrangement', 'sequential')}，"
                      f"安规爬电距离 {cfg.get('creepage_mm', 0):g} mm。", ""])
    for part in report["parts"]:
        lines.append(f"## {part['ref']}（{'电感' if part['kind'] == 'L' else '变压器'}）")
        lines.append("")
        if "reason" in part:
            lines.extend([part["reason"], ""])
            continue
        inp = part["inputs"]
        if part["kind"] == "L":
            lines.append(f"仿真电感 {_n(inp['inductance'] * 1e6)} µH，全程峰值电流 {_n(inp['peak_current_a'])} A"
                         f"（损耗窗口内 {_n(inp['steady_peak_a'])} A），损耗窗口有效值 {_n(inp['windings'][0]['rms'])} A，"
                         f"开关频率 {_n(inp['fsw'] / 1e3)} kHz。")
        else:
            lines.append(f"磁通依据：{inp['flux_basis']}。开关频率 {_n(inp['fsw'] / 1e3)} kHz。各绕组有效值："
                         + "，".join(f"{x['name']} {_n(x['rms'])} A" for x in inp["windings"]) + "。")
        if part.get("saturation_basis"):
            lines.append(f"饱和核对依据：{part['saturation_basis']}。")
        lines.append("")
        rec = part["recommended"]
        if rec:
            gap = ("粉芯磁环，不开气隙" if rec.get("family") == "powder" else "无气隙（不开气隙的整套磁芯）" if rec["gap_mm"] is None else
                   f"中柱磨气隙 {rec['gap_mm']:.3f} mm，或三柱垫片各 {rec['spacer_mm']:.3f} mm，AL≈{_n(rec['al_nh'])} nH/匝²")
            lines.extend([f"**推荐：{rec['shape']} {rec['material']}**，{_wires(rec['windings'])}；{gap}。", "",
                          f"峰值磁密 {_n(rec['b_peak_t'] * 1e3)} mT（乘裕量后 {_n(rec['b_check_t'] * 1e3)} mT ≤ Bsat {_n(rec['bsat_t'] * 1e3)} mT），"
                          f"稳态磁密峰峰 {_n(rec['b_pp_t'] * 1e3)} mT；磁损 {_n(rec['core_w'])} W，铜损 {_n(rec['copper_w'])} W，"
                          f"估算温升 {_n(rec['temperature_rise_k'], 3)} K，铜占骨架 {_n(rec['window_fill'] * 100, 3)} %。"])
            if rec.get("family") == "powder":
                lines.append(f"电感量随电流下降：零偏置 {_n(rec['l_zero_bias_h'] * 1e6)} µH（手册 AL {_n(rec['al_nh'])} nH/匝²），"
                             f"稳态峰值电流下 {_n(rec['l_at_steady_h'] * 1e6)} µH、AL 取 −8 % 下限时 {_n(rec['l_at_steady_low_h'] * 1e6)} µH"
                             f"（磁导率剩 {_n(rec['mu_ratio_steady'] * 100, 3)} %），饱和核对电流 {_n(rec['check_current_a'])} A 下 "
                             f"{_n(rec['l_at_check_h'] * 1e6)} µH（AL 取 −8 % 下限）。")
            if rec.get("leakage_h"):
                lines.append("估算漏感（折算到 " + rec["windings"][0]["name"] + " 侧，只有该副边导通时）："
                             + "，".join(f"{k} {_n(v * 1e6, 3)} µH" for k, v in rec["leakage_h"].items()) + "。")
            alt = rec.get("alternative")
            if alt and "copper_w" in alt:
                lines.append(f"同磁芯同匝数改用 {alt['arrangement']} 绕法：铜损 {_n(alt['copper_w'])} W，漏感 "
                             + "，".join(f"{k} {_n(v * 1e6, 3)} µH" for k, v in alt["leakage_h"].items()) + "。")
            if rec.get("series_resistance_ohm") is not None:
                lines.append(f"回填仿真：{part['ref']} 的等效串联电阻约 {_n(rec['series_resistance_ohm'] * 1e3)} mΩ（含交流铜损）。")
            for warn in rec["warnings"]:
                lines.append(f"提示：{warn}")
        else:
            lines.append("内置磁芯里没有满足全部检查的方案，见下表原因；可提高温升上限、换材料或改用更大磁芯。")
            for warn in part["warnings"]:
                lines.append(f"提示：{warn}")
        lines.extend(["", "| 磁芯 | 结果 | 匝数 | 气隙 (mm) | 绕组 | 峰值磁密 (mT) | 磁损 (W) | 铜损 (W) | 温升 (K) | 铜占比 |",
                      "|---|---|---:|---:|---|---:|---:|---:|---:|---:|"])
        for c in part["candidates"]:
            if "turns" not in c:
                lines.append(f"| {c['shape']} | {c['reason']} | | | | | | | | |")
                continue
            status = "通过" if c["ok"] else c["reason"]
            lines.append(f"| {c['shape']} | {status} | {c['turns']} | {_n(c['gap_mm'])} | {_wires(c['windings'])} | "
                         f"{_n(c['b_peak_t'] * 1e3)} | {_n(c['core_w'])} | {_n(c['copper_w'])} | "
                         f"{_n(c['temperature_rise_k'], 3)} | {_n(c['window_fill'] * 100, 3)} % |")
        lines.append("")
    lines.extend(["## 计算前提", ""])
    lines.extend(f"{i}. {note}" for i, note in enumerate(report["notes"], 1))
    lines.extend(["", "## 数据来源", "", f"1. 磁芯：{report['catalog']['cores']}（{report['catalog']['cores_url']}）。",
                  f"2. 材料 {cfg['material']}：" + "；".join(report["catalog"]["materials"][cfg["material"]]) + "。",
                  f"3. 导线：{report['catalog']['wires']}。", f"4. {report['catalog']['litz']}。"]
                 + _extra_sources(report, cfg.get("core_family", "etd")) + [""])
    return "\n".join(lines)


CSV_FIELDS = ["ref", "kind", "core", "recommended", "ok", "reason", "material", "turns", "winding", "winding_turns",
              "wire_mm", "strands", "layers", "rdc_ohm", "rms_a", "gap_mm", "spacer_mm", "al_nh", "b_peak_t", "b_check_t",
              "bsat_t", "b_pp_t", "core_w", "copper_w", "total_w", "temperature_rise_k", "window_fill"]


def _extra_sources(report, family):
    extra = []
    if family in ("pq", "e", "ferrite", "all") and report["catalog"].get("cores_pq_e"):
        extra.append(f"PQ／E 磁芯：{report['catalog']['cores_pq_e']}。")
    if family in ("powder", "all") and report["catalog"].get("powder"):
        extra.append(f"粉芯磁环：{report['catalog']['powder']}")
    return [f"{i}. {text}" for i, text in enumerate(extra, 5)]


def write_csv(report, stream):
    writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for part in report["parts"]:
        base = dict(ref=part["ref"], kind=part["kind"])
        if "reason" in part:
            writer.writerow(dict(base, reason=part["reason"]))
            continue
        rec = part["recommended"]
        for c in part["candidates"]:
            row = dict(base, **{k: c.get(k) for k in CSV_FIELDS if k in c})
            row.update(core=c["shape"], recommended=bool(rec and rec["core"] == c["core"]))
            if "turns" not in c:
                writer.writerow(row)
                continue
            for w in c["windings"]:
                writer.writerow(dict(row, winding=w["name"], winding_turns=w["turns"], wire_mm=w["wire_mm"],
                                     strands=w["strands"], layers=w["layers"], rdc_ohm=w["rdc_ohm"], rms_a=w["rms_a"]))


def export(report, parent):
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / ("magnetics-" + uuid4().hex)
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        stage = Path(temp) / "report"
        stage.mkdir()
        (stage / "magnetics.json").write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")
        (stage / "magnetics.md").write_text(markdown(report), encoding="utf-8")
        made = sheets(report)
        for name, svg in made["sections"].items():
            (stage / name).write_text(svg, encoding="utf-8")
        (stage / "winding_sheet.md").write_text(made["markdown"], encoding="utf-8")
        with (stage / "magnetics.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            write_csv(report, stream)
        stage.rename(target)
    names = ["magnetics.json", "magnetics.csv", "magnetics.md", "winding_sheet.md", *made["sections"]]
    return [str(target / name) for name in names]


def sheets(report):
    """Winding instruction sheet (Markdown) and one cross-section SVG per designed part."""
    sections, images = {}, {}
    for part in report["parts"]:
        if part.get("recommended"):
            name = f"section_{_safe(part['ref'])}.svg"
            sections[name] = magnetics_sheet.section_svg(part["ref"], part["recommended"])
            images[part["ref"]] = name
    return {"markdown": magnetics_sheet.document(report, images), "sections": sections}


def _safe(ref):
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in ref) or "part"
