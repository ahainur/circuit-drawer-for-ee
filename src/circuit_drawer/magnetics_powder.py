"""Powder-core toroid inductors (粉芯磁环): inductance that falls with DC bias, designed from the waveforms.

Powder cores have the air gap distributed through the material, so they are not gapped. Their incremental
permeability falls as the field H = N·i/le grows; Magnetics publishes the curve as

    μ(H)/μi = 1 / (a + b·H^c) / 100          (H in A/m, a = 0.01)

and the core loss of the toroids as P = a·B^b·f^c (W/m³, B peak in T, f in Hz). Both coefficient sets come
from the Magnetics 2025 powder-core catalogue tables as transcribed in OpenMagnetics MAS
(data/core_materials.ndjson, "default" = toroid rows; catalogue page numbers in POWDER_SOURCES).

For one core and N turns:
1. L(i) = AL·N² · μ(N·i/le)/μi is the incremental inductance the converter sees at current i;
2. the turn count is the smallest giving L at the steady peak current ≥ the simulated inductance with AL at the
   low end of its ±8 % tolerance;
3. at the saturation-check current × k_sat (the same basis as the ferrite design: whole-run peak, steady
   peak or current limit) L must stay ≥ floor × the simulated inductance (default one half: the ripple at
   worst at most doubles) and B under Bsat;
4. the flux waveform is B(t) = μ0·μe·∫μ(h)/μi dh up to H(t), so the iGSE core loss follows the real swing
   around the DC operating point; copper loss uses Dowell per harmonic with the layers wound on the
   inner circumference, temperature rise the same McLyman expression as the E cores.

Every part is used with its own datasheet numbers: the nominal AL (nH/turn², ±8 %) of each material and
size from the Magnetics part-number finder, and the size's Ae, le, Ve, window area and coated outline limits
from the single-part datasheets (checked on the 13 Kool Mµ 60 datasheets). The bias curve only scales that
AL: L(i) = AL·N²·μ(N·i/le)/μi, and the flux density is scaled by the same effective permeability
μe = AL·le/(μ0·Ae), so that zero-bias inductance is exactly the datasheet value.
"""
from dataclasses import dataclass
import math

from .parameter_search import interval

MU0 = 4e-7 * math.pi
FILL_MAX = 0.4  # copper share of the finished inner-hole area a hand winder reaches on a toroid
AL_TOLERANCE = 0.08  # Magnetics AL tolerance ±8 % (printed on every single-part datasheet)
DATASHEETS = "https://www.mag-inc.com/Media/Magnetics/Datasheets/<型号>.pdf"
PART_FINDER = "https://www.mag-inc.com/advanced-part-number-finder?t=PowderCoresSearch"
CATALOGUE = "Magnetics 2025 Powder Cores Catalog（经 OpenMagnetics MAS data/core_materials.ndjson 转录）"


@dataclass(frozen=True)
class PowderMaterial:
    name: str
    alloy: str
    mu_i: float
    bias: tuple  # (a, b, c): μ/μi = 1/(a + b·H^c)/100, H in A/m
    loss: tuple  # (a, b, c): W/m³ = a·B^b·f^c, B peak T, f Hz
    bsat: float  # T
    pages: str

    def ratio(self, h):
        a, b, c = self.bias
        return 1 / (a + b * abs(h) ** c) / 100

    def flux_density(self, h):
        """B(H) = μ0·μi·∫0^H μ(h)/μi dh (odd in H), by Simpson's rule."""
        sign, h = (1 if h >= 0 else -1), abs(h)
        if h == 0:
            return 0.0
        n = 64
        step = h / n
        total = self.ratio(0) + self.ratio(h)
        total += math.fsum((4 if k % 2 else 2) * self.ratio(k * step) for k in range(1, n))
        return sign * MU0 * self.mu_i * total * step / 3


POWDERS = {m.name: m for m in (
    PowderMaterial("Kool Mµ 26", "FeSiAl", 26, (0.01, 1.8367793571795752e-10, 1.818949624018169), (1.24738247415621, 1.988, 1.541), 1.0, "直流偏置 PDF 第 65 页，损耗第 111 页"),
    PowderMaterial("Kool Mµ 40", "FeSiAl", 40, (0.01, 1.256394774462745e-09, 1.703915585105366), (1.24738247415621, 1.988, 1.541), 1.0, "直流偏置 PDF 第 65 页，损耗第 111 页"),
    PowderMaterial("Kool Mµ 60", "FeSiAl", 60, (0.01, 6.371745710213364e-10, 1.855283246313657), (1.0553675249259, 1.988, 1.541), 1.0, "直流偏置 PDF 第 65 页，损耗第 111 页"),
    PowderMaterial("Kool Mµ 90", "FeSiAl", 90, (0.01, 2.0332507842887594e-09, 1.818949624018169), (1.0553675249259, 1.988, 1.541), 1.0, "直流偏置 PDF 第 65 页，损耗第 111 页"),
    PowderMaterial("High Flux 26", "FeNi", 26, (0.01, 1.029006563707211e-13, 2.426), (93.80849879033582, 2.218, 1.24), 1.5, "直流偏置 PDF 第 65 页，损耗第 111 页"),
    PowderMaterial("High Flux 60", "FeNi", 60, (0.01, 2.839653013895906e-12, 2.290504771041697), (28.76605757517416, 2.218, 1.311), 1.5, "直流偏置 PDF 第 65 页，损耗第 111 页"),
    PowderMaterial("XFlux 26", "FeSi", 26, (0.01, 4.377305933098937e-15, 2.7138308977134473), (152.25781465996693, 2.015, 1.194), 1.6, "直流偏置 PDF 第 65 页，损耗第 111 页"),
    PowderMaterial("XFlux 60", "FeSi", 60, (0.01, 1.610347253854835e-13, 2.612552871704276), (145.91423397577125, 2.015, 1.194), 1.6, "直流偏置 PDF 第 65 页，损耗第 111 页"),
    PowderMaterial("MPP 60", "FeNiMo", 60, (0.01, 2.730030858775994e-12, 2.435964999551126), (3.245161653055071, 2.103, 1.449), 0.8, "直流偏置 PDF 第 65 页，损耗第 111 页"),
    PowderMaterial("MPP 125", "FeNiMo", 125, (0.01, 6.656360924587128e-12, 2.51757308069497), (1.291011190560444, 2.103, 1.561), 0.8, "直流偏置 PDF 第 65 页，损耗第 111 页"),
    PowderMaterial("Edge 60", "FeNi", 60, (0.01, 1.5087506282227952e-15, 3.043619851825779), (16.950203800018045, 2.2626297986747, 1.321482814213529), 1.5, "直流偏置 PDF 第 65 页，损耗第 111 页"),
)}


@dataclass(frozen=True)
class Toroid:
    """One toroid size from the Magnetics single-part datasheet: coated limits (mm), Ae mm², le mm, Ve mm³, Wa mm²."""
    size: str  # Magnetics size code (the three digits of the part number)
    od: float  # coated outer diameter, maximum
    id: float  # coated inner diameter, minimum
    ht: float  # coated height, maximum
    ae: float
    le: float
    ve: float
    wa: float

    @property
    def effective(self):
        """(Ae mm², le mm, Ve mm³) as printed in the datasheet."""
        return self.ae, self.le, self.ve

    @property
    def window_area(self):
        return self.wa

    @property
    def name(self):
        return f"环形 {self.od:g}/{self.id:g}/{self.ht:g}"


# Magnetics toroid sizes: coated outline limits and magnetic data from the Kool Mµ 60 single-part datasheets
# (0077<size>A7.pdf, page 1); material-specific magnetic dimensions are resolved by magnetic_geometry().
TOROIDS = (
    Toroid("051", 13.46, 6.99, 5.51, 10.9, 31.2, 340, 38.3),
    Toroid("121", 17.27, 9.53, 7.11, 19.2, 41.2, 791, 71.2),
    Toroid("848", 21.08, 12.07, 7.11, 22.1, 50.9, 1120, 114.0),
    Toroid("059", 23.62, 13.34, 8.38, 31.7, 56.7, 1800, 139.0),
    Toroid("894", 27.69, 14.1, 11.94, 65.4, 63.5, 4150, 156.0),
    Toroid("586", 35.18, 22.56, 9.78, 46.4, 89.5, 4150, 399.0),
    Toroid("076", 36.7, 21.54, 11.35, 67.9, 89.7, 6090, 364.0),
    Toroid("083", 40.77, 23.32, 15.37, 107.0, 98.4, 10600, 427.0),
    Toroid("090", 47.63, 27.89, 16.13, 134.0, 116.0, 15600, 610.0),
    Toroid("439", 47.63, 23.32, 18.92, 199.0, 107.4, 21400, 427.0),
    Toroid("110", 58.04, 34.75, 14.86, 144.0, 143.0, 20700, 948.0),
    Toroid("192", 58.04, 25.58, 16.13, 229.0, 125.0, 28600, 514.0),
    Toroid("617", 63.09, 31.7, 25.91, 360.0, 144.0, 51800, 789.0),
)
_SIZES = [t.size for t in TOROIDS]
PARTS = {  # MAS data/cores.ndjson, Magnetics references, same order as TOROIDS
    "Kool Mµ 26": "0077052A7 0077122A7 0077208A7 0077312A7 0077932A7 0077587A7 0077326A7 0077256A7 0077091A7 0077440A7 0077111A7 0077191A7 0077615A7",
    "Kool Mµ 40": "0077056A7 0077113A7 0077847A7 0077316A7 0077936A7 0077591A7 0077330A7 0077260A7 0077095A7 0077431A7 0077212A7 0077189A7 0077616A7",
    "Kool Mµ 60": "0077051A7 0077121A7 0077848A7 0077059A7 0077894A7 0077586A7 0077076A7 0077083A7 0077090A7 0077439A7 0077110A7 0077192A7 0077617A7",
    "Kool Mµ 90": "0077054A7 0077224A7 0077210A7 0077314A7 0077934A7 0077589A7 0077328A7 0077258A7 0077093A7 0077442A7 0077213A7 0077194A7 0077619A7",
    "High Flux 26": "0058052A2 0058122A2 0058208A2 0058312A2 0058932A2 0058587A2 0058326A2 0058256A2 0058091A2 0058440A2 0058111A2 0058191A2 0058615A2",
    "High Flux 60": "C058051A2 C058121A2 C058848A2 C058059A2 C058894A2 C058586A2 C058076A2 C058083A2 C058090A2 C058439A2 C058110A2 C058192A2 0058617A2",
    "XFlux 26": "0078052A7 0078122A7 0078208A7 0078312A7 0078932A7 0078587A7 0078326A7 0078256A7 0078091A7 0078440A7 0078111A7 0078191A7 0078615A7",
    "XFlux 60": "0078051A7 0078121A7 0078848A7 0078059A7 0078894A7 0078586A7 0078076A7 0078083A7 0078090A7 0078439A7 0078110A7 0078192A7 0078617A7",
    "MPP 60": "C055051A2 C055121A2 C055848A2 C055059A2 C055894A2 C055586A2 C055076A2 C055083A2 C055090A2 C055439A2 C055110A2 C055192A2 0055617A2",
    "MPP 125": "C055050A2 C055120A2 C055206A2 C055310A2 C055930A2 C055585A2 C055324A2 C055254A2 C055089A2 C055438A2 C055109A2 C055195A2 0055620A2",
    "Edge 60": "0059051A2 0059121A2 0059848A2 0059059A2 0059894A2 0059586A2 0059076A2 0059083A2 0059090A2 0059439A2 0059110A2 0059192A2 0059617A2",
}
PART = {m: dict(zip(_SIZES, refs.split())) for m, refs in PARTS.items()}
AL_NH = {  # nominal AL (nH/turn²) of each part, Magnetics part-number finder / datasheets, same order as TOROIDS
    "Kool Mµ 26": "12 15 14 19 32 16 24 35 37 59 33 60 82",
    "Kool Mµ 40": "18 24 21 29 50 25 37 54 57 90 50 92 126",
    "Kool Mµ 60": "27 35 32 43 75 38 56 81 86 135 75 138 189",
    "Kool Mµ 90": "40 52 49 65 113 57 84 121 128 202 112 207 284",
    "High Flux 26": "12 15 14 19 32 16 24 35 37 59 33 60 82",
    "High Flux 60": "27 35 32 43 75 38 56 81 86 135 75 138 189",
    "XFlux 26": "12 15 14 19 32 16 24 35 37 59 33 60 82",
    "XFlux 60": "27 35 32 43 75 38 56 81 86 135 75 138 189",
    "MPP 60": "27 35 32 43 75 38 56 81 86 135 75 138 189",
    "MPP 125": "56 72 68 90 157 79 117 168 178 281 156 287 394",
    "Edge 60": "27 35 32 43 75 38 56 81 86 135 75 138 189",
}
AL = {m: dict(zip(_SIZES, (float(x) for x in values.split()))) for m, values in AL_NH.items()}


def magnetic_geometry(material, toroid):
    """Ae, le and Ve for this part; use the single-part sheet when it differs from the selector."""
    if toroid.size == "439" and material.name != "Kool Mµ 60":
        return 199.0, 107.0, 21300
    if toroid.size == "076" and material.name != "Kool Mµ 60":
        return 67.8, 89.8, 6090
    if toroid.size == "617" and material.name in ("Kool Mµ 26", "XFlux 26"):
        return 360.2, 144.0, 51900
    if toroid.size == "121" and material.name == "Kool Mµ 40":
        return 19.2, 41.2, 790
    return toroid.effective


def al_h(material, toroid):
    """Nominal AL of the part in H/turn²."""
    return AL[material.name][toroid.size] * 1e-9


def flux_scale(material, toroid):
    """μe/μi: the part's effective permeability AL·le/(μ0·Ae) over the material's nominal μi."""
    ae, le, _ = magnetic_geometry(material, toroid)
    return al_h(material, toroid) * (le * 1e-3) / (MU0 * material.mu_i * ae * 1e-6)


def _flux(material, fields, points=400):
    """B for each field value, interpolated from a cumulative integral over the fields' range."""
    lo, hi = min(fields), max(fields)
    if hi - lo <= 0:
        return [material.flux_density(lo)] * len(fields)
    step = (hi - lo) / points
    grid = [lo + k * step for k in range(points + 1)]
    table = [material.flux_density(lo)]
    for a, b in zip(grid, grid[1:]):
        mid = (a + b) / 2
        table.append(table[-1] + MU0 * material.mu_i * step * (material.ratio(a) + 4 * material.ratio(mid) + material.ratio(b)) / 6)
    out = []
    for h in fields:
        x = min(points - 1e-9, (h - lo) / step)
        k = int(x)
        out.append(table[k] + (table[k + 1] - table[k]) * (x - k))
    return out


def inductance(material, toroid, turns, current, al_scale=1.0):
    """Incremental inductance at a DC current: AL·N²·μ(H)/μi, AL scaled by al_scale (tolerance)."""
    le = magnetic_geometry(material, toroid)[1]
    return al_h(material, toroid) * al_scale * turns * turns * material.ratio(turns * current / (le * 1e-3))


def _layers(turns, conductor, toroid):
    """Layers on the inner circumference: [(turns in layer, positions)], or None when the hole is full."""
    out, left, k = [], turns, 0
    d = conductor.outer_mm
    per_turn = conductor.positions_per_turn
    while left > 0:
        circumference = math.pi * (toroid.id - (2 * k + 1) * d)
        per = int(circumference // d) // per_turn  # whole turns: a turn's strands stay in one layer
        if per < 1:
            return None
        here = min(per, left)
        out.append((here, here * per_turn, circumference))
        left -= here
        k += 1
    return out


def winding(spec, toroid, turns, conductor, temp, rho):
    """Copper loss, layers and build of one winding on the toroid, or None if it does not fit."""
    from .magnetics_design import HARMONICS, dowell, skin_depth
    from .magnetics_windings import PACKING
    layers = _layers(turns, conductor, toroid)
    if layers is None:
        return None
    w = spec["windings"][0]
    d = conductor.outer_mm
    rdc = 0.0
    for k, (t, _, _) in enumerate(layers):
        mlt = 2 * toroid.ht + (toroid.od - toroid.id) + 8 * (k + 0.5) * d
        rdc += rho * t * mlt * 1e-3 / conductor.area_m2
    # copper fraction across the inner circumference: strands side by side, or √n strands across each bundle
    across = layers[0][1] * (1 if conductor.kind == "round" else math.sqrt(conductor.strands))
    porosity = min(1.0, across * conductor.strand_mm / layers[0][2])
    m = len(layers) * conductor.sublayers

    def fr(frequency):
        return dowell(PACKING * math.sqrt(porosity) * conductor.strand_mm * 1e-3 / skin_depth(frequency, temp), m)
    ac = math.fsum(fr(f) * r2 for f, r2 in w["bins"])
    loss = rdc * (w["slow_ms"] + ac + fr((HARMONICS + 1) * w["fsw"]) * w["residual"])
    build = len(layers) * d
    copper = turns * conductor.area_m2 * 1e6
    return dict(name=w["name"], turns=turns, rms_a=w["rms"], ratio=1.0, wire_mm=conductor.strand_mm,
                strands=conductor.strands, conductor=conductor.as_dict(), conductor_label=conductor.label(),
                outer_mm=d, layers=len(layers), build_mm=build, rdc_ohm=rdc,
                rdc_20c_ohm=rdc * (1 / (1 + 0.00393 * (temp - 20))), copper_mm2=copper, copper_w=loss,
                mlt_mm=rdc / turns * conductor.area_m2 / rho * 1e3, per_layer=[int(t) for t, _, _ in layers])


def design_on_toroid(spec, material, toroid, cfg, sat_current, conductors):
    """Fewest turns meeting the inductance at the steady peak with AL at its −8 % limit; lowest-loss wire; or a reason."""
    from .magnetics_design import copper_resistivity, igse_density
    name = f"{material.name} {PART[material.name][toroid.size]}"
    base = dict(core=PART[material.name][toroid.size], shape=f"{toroid.name} {PART[material.name][toroid.size]}", material=material.name,
                family="powder")
    target = spec["inductance"]
    steady = spec["steady_peak_a"]
    ae, le, ve = magnetic_geometry(material, toroid)
    temp = cfg["temperature_c"]
    rho = copper_resistivity(temp)
    low = 1 - AL_TOLERANCE  # a core at the bottom of the AL tolerance must still reach the inductance
    check = sat_current * cfg["k_sat"]
    floor = cfg.get("powder_floor", 0.5)
    best_at_check = None
    for n in range(1, 400):
        if inductance(material, toroid, n, steady, low) < target:
            continue
        l_sat = inductance(material, toroid, n, check, low)
        if l_sat >= floor * target:
            break
        best_at_check = max(best_at_check or 0.0, l_sat)
    else:
        if best_at_check is not None:
            return dict(base, ok=False, reason=f"{name}：满足稳态要求的匝数在 {check:.3g} A 下最多 "
                        f"{best_at_check * 1e6:.3g} µH，低于设计值的 {floor:.0%}。")
        return dict(base, ok=False, reason=f"{name}：1～399 匝在稳态峰值 {steady:.3g} A 下均未达到 {target * 1e6:.3g} µH。")
    h_check = n * check / (le * 1e-3)
    scale = flux_scale(material, toroid)
    b_check = material.flux_density(h_check) * scale
    if b_check > material.bsat:
        return dict(base, ok=False, reason=f"{name} {n} 匝：核对电流下磁密 {b_check:.3g} T 超过 Bsat {material.bsat:g} T。")
    fill_limit = min(cfg["ku"], FILL_MAX)
    best = None
    for cond in conductors:
        part = winding(spec, toroid, n, cond, temp, rho)
        if part is None:
            continue
        if part["copper_mm2"] > fill_limit * toroid.window_area:
            continue
        if best is None or part["copper_w"] < best["copper_w"]:
            best = part
    if best is None:
        return dict(base, ok=False, reason=f"{name} {n} 匝：内孔绕不下（铜面积超过内孔的 {fill_limit:.0%} 或层数太多）。")
    times = spec["times"]
    current = [lam / target for lam in spec["lambda_steady"]]
    flux = [b * scale for b in _flux(material, [n * i / (le * 1e-3) for i in current])]
    k, beta, alpha = material.loss
    core_w = igse_density(times, flux, spec["bounds"], k, alpha, beta) * ve * 1e-9
    total = core_w + best["copper_w"]
    od_w, ht_w = toroid.od + 2 * best["build_mm"], toroid.ht + 2 * best["build_mm"]
    id_w = max(toroid.id - 2 * best["build_mm"], 0.0)
    area_cm2 = (2 * math.pi / 4 * (od_w ** 2 - id_w ** 2) + math.pi * (od_w + id_w) * ht_w) / 100
    rise = 450 * (total / area_cm2) ** 0.826
    al = al_h(material, toroid)
    l_op = inductance(material, toroid, n, steady)
    candidate = dict(base, turns=n, windings=[best], gap_mm=None, spacer_mm=None, al_nh=al * 1e9,
                     l_zero_bias_h=al * n * n, l_at_steady_h=l_op, l_at_check_h=l_sat, check_current_a=check,
                     mu_ratio_steady=material.ratio(n * steady / (le * 1e-3)), mu_ratio_check=material.ratio(h_check),
                     b_peak_t=material.flux_density(n * steady / (le * 1e-3)) * scale, b_check_t=b_check, bsat_t=material.bsat,
                     b_pp_t=max(flux) - min(flux), core_w=core_w, copper_w=best["copper_w"], total_w=total,
                     temperature_rise_k=rise, window_fill=best["copper_mm2"] / toroid.window_area,
                     steinmetz_extrapolated=False, box_volume_cm3=od_w * od_w * ht_w / 1000,
                     toroid=dict(od_mm=toroid.od, id_mm=toroid.id, ht_mm=toroid.ht, ae_mm2=ae, le_mm=le, ve_mm3=ve),
                     l_at_steady_low_h=inductance(material, toroid, n, steady, low), al_tolerance=AL_TOLERANCE,
                     warnings=[])
    if l_op > 1.5 * target:
        candidate["warnings"].append(f"稳态峰值下电感 {l_op * 1e6:.3g} µH 比设计值大很多：最少匝数已经偏多，纹波会比仿真小。")
    candidate["ok"] = rise <= cfg["dt_max"]
    if not candidate["ok"]:
        candidate["over_temperature"] = True
        candidate["reason"] = f"温升 {rise:.1f} K 超过 {cfg['dt_max']:g} K。"
    return candidate


def design(spec, cfg, sat_current, conductors):
    """Every selected powder material on every toroid size."""
    choice = cfg.get("powder_material", "auto")
    materials = list(POWDERS.values()) if choice == "auto" else [POWDERS[choice]]
    return [design_on_toroid(spec, m, t, cfg, sat_current, conductors) for m in materials for t in TOROIDS]


def provenance():
    return {"powder": f"{CATALOGUE}：初始磁导率、直流偏置曲线拟合系数（环形，PDF 第 65 页）与损耗系数（环形，PDF 第 111 页），"
                      "Bsat 取目录材料表（PDF 第 12 页）；各型号的标称 AL（±8 %）取 Magnetics 型号查询页（"
                      f"{PART_FINDER}），各尺寸的 Ae、le、Ve、窗口面积与涂层后外形极限取单件手册（{DATASHEETS}，"
                      "以 Kool Mµ 60 的 13 份手册核对）。"}
