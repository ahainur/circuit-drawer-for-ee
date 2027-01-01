"""Core, material and wire data for magnetics design.

1. Ferroxcube, Soft Ferrites and Accessories (2013-07-31), printed core /
   horizontal single-section former pages: ETD29 540/542, 34 544/546,
   39 550/551, 44 553/554, 49 556/557, 54 559/560, 59 562/563.
   Ae, Amin, le, Ve, winding area and minimum winding width are tabulated.
   Layer build and turn diameters use the OpenMagnetics MAS winding envelope.
2. TDK SIFERRIT N87 and N97 (June 2025), p. 2; Ferroxcube 3C90
   (2008-09-01) and 3C95 (2015-10-02), PDF p. 2; TDK Mn-Zn Ferrite
   (2025-02-05 p. 4, 2026-04-20 p. 6, 2026-11-23 p. 7). Bsat and typical sinusoidal loss points below come
   from these tables. See docs/MAGNETIC_CATALOG.md for the signed deviations.
   MAS supplies the underlying Steinmetz fits and hot initial permeabilities.
3. IEC 60317 grade-1 copper wire dimensions and nominal core outlines: MAS
   data/wires.ndjson and data/core_shapes.ndjson. Tolerances are not modelled.
"""
from dataclasses import dataclass, replace
import math

MAS = "https://github.com/OpenMagnetics/MAS"
HANDBOOK = "https://www.ferroxcube.com/en-global/download/download/11"
FERROXCUBE_ETD = "Ferroxcube Soft Ferrites and Accessories (2013-07-31), ETD 磁芯及卧式单槽骨架；逐层匝长按 MAS 外形计算"


@dataclass(frozen=True)
class Core:
    """One two-piece E core set and its standard coil former; lengths in mm, areas mm², volume mm³."""
    name: str
    shape: str
    ae: float
    amin: float
    le: float
    ve: float
    A: float  # overall length
    B: float  # height of one half (set height 2B)
    C: float  # depth
    D: float  # window height of one half (set window height 2D)
    E: float  # window width between outer legs
    F: float  # centre-leg diameter
    bobbin_outer: float  # maximum winding diameter d1
    bobbin_inner: float  # winding inner (tube) diameter d2
    bobbin_width: float  # minimum winding width h2
    window_area: float  # usable winding area, mm² (single-section horizontal former)
    family: str = "etd"
    tube: tuple = ()  # rectangular coil-former tube (side along A, side along C), mm; () = round tube bobbin_inner
    bobbin_part: str = ""  # coil former type number
    mount: str = "卧式"
    source: str = ""
    core_part: str = ""

    @property
    def build_height(self):
        return (self.bobbin_outer - self.bobbin_inner) / 2

    @property
    def tube_half(self):
        """Half width of the former tube in the drawn cross-section (through the window, along A)."""
        return self.tube[0] / 2 if self.tube else self.bobbin_inner / 2

    @property
    def wound_depth(self):
        """Depth of the wound former along C: the winding sticks out of the core on both sides."""
        return self.tube[1] + 2 * self.build_height if self.tube else self.bobbin_outer

    @property
    def window_height(self):
        """Core window height (2D), used for the gap fringing factor."""
        return 2 * self.D

    @property
    def surface_area(self):
        """Outer box surface of the wound part (A × 2B × max(C, d1)), mm²."""
        x, y, z = self.A, 2 * self.B, max(self.C, self.wound_depth)
        return 2 * (x * y + y * z + z * x)

    @property
    def box_volume(self):
        return self.A * 2 * self.B * max(self.C, self.wound_depth)


CORES = (
    Core("ETD29", "ETD 29/16/10", ae=76.0, amin=71.0, le=72.0, ve=5470, A=29.8, B=15.8, C=9.5, D=11.0, E=22.7, F=9.5, bobbin_outer=21.6, bobbin_inner=12.0, bobbin_width=19.4, window_area=95),
    Core("ETD34", "ETD 34/17/11", ae=97.1, amin=91.6, le=78.6, ve=7640, A=34.2, B=17.3, C=10.8, D=12.1, E=26.3, F=10.8, bobbin_outer=25.2, bobbin_inner=13.6, bobbin_width=20.9, window_area=123),
    Core("ETD39", "ETD 39/20/13", ae=125, amin=123, le=92.2, ve=11500, A=39.1, B=19.8, C=12.5, D=14.6, E=30.1, F=12.5, bobbin_outer=28.8, bobbin_inner=15.3, bobbin_width=25.7, window_area=177),
    Core("ETD44", "ETD 44/22/15", ae=173, amin=172, le=103, ve=17800, A=44.0, B=22.3, C=14.8, D=16.5, E=33.3, F=14.8, bobbin_outer=32.0, bobbin_inner=17.7, bobbin_width=29.5, window_area=214),
    Core("ETD49", "ETD 49/25/16", ae=211, amin=209, le=114, ve=24000, A=48.7, B=24.7, C=16.3, D=18.1, E=37.0, F=16.3, bobbin_outer=35.5, bobbin_inner=19.5, bobbin_width=32.7, window_area=273),
    Core("ETD54", "ETD 54/28/19", ae=280, amin=270, le=127, ve=35500, A=54.5, B=27.6, C=18.9, D=20.2, E=41.2, F=18.9, bobbin_outer=39.5, bobbin_inner=22.1, bobbin_width=36.8, window_area=316),
    Core("ETD59", "ETD 59/31/22", ae=368, amin=360, le=139, ve=51500, A=59.8, B=31.0, C=21.65, D=22.45, E=44.7, F=21.65, bobbin_outer=43.0, bobbin_inner=24.9, bobbin_width=41.2, window_area=366),
)


FERROXCUBE_PQ_E = ("Ferroxcube Soft Ferrites and Accessories 手册（PDF 页码见各磁芯 source）：磁芯 Ae、Amin、le、Ve 与外形 A～F 取单件页表格和图纸，"
                   "骨架取同页配套骨架表的绕线宽度和绕线面积；可绕厚度按外柱内侧间距 E 与骨架内筒算，留 0.5 mm 余隙，且不超过 绕线面积÷绕线宽度")
CLEARANCE_MM = 0.5  # radial room left between the finished winding and the outer legs


def _former(name, shape, family, ae, amin, le, ve, dims, tube, width, area, part, mount, pages):
    """A PQ or E core set with its coil former; the winding build and window follow from the drawing."""
    A, B, C, D, E, F = dims
    if len(tube) == 1:  # round tube
        inner, along, sides = tube[0], tube[0], ()
    else:  # rectangular tube: the equivalent diameter keeps the mean turn length 2(a+b) + 2π·r exact
        inner, along, sides = 2 * (tube[0] + tube[1]) / math.pi, tube[0], tuple(tube)
    build = min((E - along) / 2 - CLEARANCE_MM, area / width)
    return Core(name, shape, ae=ae, amin=amin, le=le, ve=ve, A=A, B=B, C=C, D=D, E=E, F=F,
                bobbin_outer=inner + 2 * build, bobbin_inner=inner, bobbin_width=width,
                window_area=min(area, width * build), family=family, tube=sides, bobbin_part=part, mount=mount,
                source=f"{HANDBOOK} 磁芯第 {pages[0]} 页、骨架第 {pages[1]} 页")


# Ferroxcube PQ cores (round centre post) with their vertical single-section formers (CPV); handbook PDF pages
# (core, former). PQ35/35 former: tube from the printed mean turn length and area, 75/π − 152/20.8.
PQ_CORES = (
    _former("PQ20/16", "PQ 20/16", "pq", 61.9, 59.1, 37.6, 2330, (21.3, 8.1, 14, 5.15, 18, 8.8), (10.8,), 7.95, 23.5, "CPV-PQ20/16-1S-14P", "立式", (719, 721)),
    _former("PQ20/20", "PQ 20/20", "pq", 62.6, 59.1, 45.7, 2850, (21.3, 10.1, 14, 7.15, 18, 8.8), (10.8,), 12.0, 36.0, "CPV-PQ20/20-1S-14P-Z", "立式", (723, 725)),
    _former("PQ26/20", "PQ 26/20", "pq", 121, 109, 45.0, 5470, (27.3, 10.1, 19, 5.75, 22.5, 12), (14.2,), 9.0, 31.1, "CPV-PQ26/20-1S-12P-Z", "立式", (727, 729)),
    _former("PQ26/25", "PQ 26/25", "pq", 120, 108, 54.3, 6530, (27.3, 12.35, 19, 8.05, 22.5, 12), (14.2,), 13.6, 47.5, "CPV-PQ26/25-1S-12P-Z", "立式", (731, 733)),
    _former("PQ32/20", "PQ 32/20", "pq", 169, 142, 55.9, 9440, (33, 10.3, 22, 5.75, 27.5, 13.5), (15.9,), 8.9, 44.8, "CPV-PQ32/20-1S-12P-Z", "立式", (735, 737)),
    _former("PQ32/30", "PQ 32/30", "pq", 167, 142, 74.7, 12500, (33, 15.15, 22, 10.65, 27.5, 13.5), (15.9,), 18.7, 53.0, "CPV-PQ32/30-1S-12P-Z", "立式", (739, 741)),
    _former("PQ35/35", "PQ 35/35", "pq", 190, 162, 86.1, 16300, (36.1, 17.35, 26, 12.5, 32, 14.4), (75.0 / math.pi - 152.0 / 20.8,), 20.8, 152.0, "CPV-PQ35/35-1S-12P-Z", "立式", (743, 745)),
)

# Ferroxcube E cores (rectangular centre leg) with a horizontal single-section former where one is listed.
E_CORES = (
    _former("E25/13/7", "E 25/13/7", "e", 52, 52, 58, 2990, (25, 12.8, 7.5, 8.7, 17.5, 7.5), (9.1, 9.1), 15.45, 63.3, "CPH-E25/13/7-1S-10P", "卧式", (245, 248)),
    _former("E30/15/7", "E 30/15/7", "e", 60, 49, 67, 4000, (30.8, 15, 7.3, 9.7, 19.5, 7.2), (9.3, 9.3), 17.1, 80.0, "CSH-E30/15/7-1S-10P", "卧式", (252, 255)),
    _former("E42/21/15", "E 42/21/15", "e", 178, 175, 97, 17300, (43, 21, 15.2, 14.8, 29.5, 12.2), (15, 18), 25.5, 178.0, "CPH-E42/21/15-1S-10P", "卧式", (271, 274)),
    _former("E42/21/20", "E 42/21/20", "e", 233, 233, 97, 22700, (43, 21, 20, 14.8, 29.5, 12.2), (14.65, 22.35), 26.3, 255.0, "CPH-E42/20-1S-12PD-Z", "卧式", (277, 280)),
    _former("E55/28/21", "E 55/28/21", "e", 353, 345, 124, 44000, (56.2, 27.5, 21, 18.5, 37.5, 17.2), (19.75, 23.7), 33.0, 278.0, "CPH-E55/28/21-1S-14P-Z", "卧式", (287, 291)),
)
FAMILY_CORES = {"etd": CORES, "pq": PQ_CORES, "e": E_CORES}
ALL_CORES = CORES + PQ_CORES + E_CORES


# Ungapped TDK core sets. Each shape's sheet is linked in docs/MAGNETIC_CATALOG.md.
# Ae, Amin, le, Ve; ordering code and AL in nH/turn² (all +30/-20%).
TDK_PQ_E = {
    "E25/13/7": (52.5, 51.5, 57.5, 3020, {"N87": ("B66317G0000X187", 1850), "N97": ("B66317G0000X197", 1950)}),
    "E30/15/7": (60, 49, 67, 4000, {"N87": ("B66319G0000X187", 1900)}),
    "E42/21/15": (178, 175, 97, 17300, {"N87": ("B66325G0000X187", 3950), "N97": ("B66325G0000X197", 4100)}),
    "E42/21/20": (234, 229, 97, 22700, {"N87": ("B66329G0000X187", 5200), "N97": ("B66329G0000X197", 5400)}),
    "E55/28/21": (354, 351, 124, 43900, {"N87": ("B66335G0000X187", 6400), "N97": ("B66335G0000X197", 6700)}),
    "PQ20/16": (63.2, 54.4, 37.2, 2360, {"N87": ("B65875B0000R087", 3100), "N97": ("B65875B0000R097", 3200)}),
    "PQ20/20": (62.9, 54.4, 45.2, 2850, {"N87": ("B65875A0000R087", 2650), "N97": ("B65875A0000R097", 2750)}),
    "PQ26/20": (122.6, 108.8, 44.4, 5440, {"N87": ("B65877B0000R087", 5000), "N97": ("B65877B0000R097", 5150)}),
    "PQ26/25": (122.2, 108.8, 53.5, 6540, {"N87": ("B65877A0000R087", 4500), "N97": ("B65877A0000R097", 4650)}),
    "PQ32/20": (154.2, 127.5, 48.4, 7460, {"N87": ("B65879A0000R087", 6300), "N97": ("B65879A0000R097", 6500)}),
    "PQ32/30": (153.8, 127.5, 67.8, 10440, {"N87": ("B65879B0000R087", 4800), "N97": ("B65879B0000R097", 5000)}),
    "PQ35/35": (171, 161, 79.7, 13650, {"N87": ("B65881A0000R087", 4500), "N97": ("B65881A0000R097", 4700)}),
}

# Ferroxcube Soft Ferrites and Accessories, core-set tables (+/-25%).
FERROXCUBE_PQ_E_AL = {
    "PQ20/16": {"3C95": 4080},
    "PQ20/20": {"3C90": 3150, "3C95": 3580},
    "PQ26/20": {"3C90": 6200, "3C95": 7020},
    "PQ26/25": {"3C90": 5250, "3C95": 6010},
    "PQ32/20": {"3C90": 6800, "3C95": 7560},
    "PQ32/30": {"3C90": 5600, "3C95": 6570},
    "PQ35/35": {"3C90": 5200, "3C95": 6000},
    "E25/13/7": {"3C90": 1900},
    "E30/15/7": {"3C90": 1900},
    "E42/21/15": {"3C90": 3950, "3C95": 5300},
    "E42/21/20": {"3C90": 5000, "3C95": 6950},
    "E55/28/21": {"3C90": 6300, "3C95": 8625},
}


def matched_core(core, material):
    """Apply the magnetic geometry of the ordered set. The winding dimensions describe its reference former."""
    if core.family == "etd":
        return core
    if material in ("3C90", "3C95"):
        if material in FERROXCUBE_PQ_E_AL.get(core.name, {}) or (core.name, material) == ("PQ20/16", "3C90"):
            return replace(core, core_part=f"{core.name}-{material}")
        return None
    ae, amin, le, ve, sets = TDK_PQ_E[core.name]
    if material not in sets:
        return None
    return replace(core, ae=ae, amin=amin, le=le, ve=ve, core_part=sets[material][0])


def core_named(name):
    return next(c for c in ALL_CORES if c.name == name)

@dataclass(frozen=True)
class Material:
    name: str
    maker: str
    bsat: tuple  # (°C, T) at about 1200 A/m
    mu_initial: tuple  # (°C, μi)
    steinmetz: tuple  # (f_min Hz, f_max Hz, k, α, β, ct0, ct1, ct2)
    sources: tuple
    loss_reference: tuple  # (Hz, Bpeak in T, ((°C, typical kW/m³), ...))

    def saturation(self, temperature):
        return _interpolate(self.bsat, temperature)

    def permeability(self, temperature):
        return _interpolate(self.mu_initial, temperature)

    def coefficients(self, frequency, temperature):
        """(k·ct(T), α, β, extrapolated) for the range holding the frequency."""
        k, alpha, beta, outside = self._mas_coefficients(frequency, temperature)
        corrections = []
        for hz, peak, values in self.loss_reference:
            scales = []
            for t, typical in values:
                base, a, b, _ = self._mas_coefficients(hz, t)
                predicted = base * hz ** a * peak ** b / 1000
                scales.append((t, math.log(typical / predicted)))
            corrections.append((math.log(hz), _interpolate(scales, temperature)))
        # Interpolate the scale in log frequency, holding the end corrections.
        log_hz = math.log(max(frequency, self.loss_reference[0][0]))
        return k * math.exp(_interpolate(corrections, log_hz)), alpha, beta, outside

    def _mas_coefficients(self, frequency, temperature):
        ranges = self.steinmetz
        row = next((r for r in ranges if r[0] <= frequency <= r[1]), None)
        extrapolated = row is None
        if row is None:
            row = ranges[0] if frequency < ranges[0][0] else ranges[-1]
        _, _, k, alpha, beta, ct0, ct1, ct2 = row
        return k * (ct0 - ct1 * temperature + ct2 * temperature ** 2), alpha, beta, extrapolated


def _interpolate(points, x):
    """Linear between tabulated temperatures, held flat outside them."""
    if x <= points[0][0]:
        return points[0][1]
    for (xa, ya), (xb, yb) in zip(points, points[1:]):
        if x <= xb:
            return ya + (yb - ya) * (x - xa) / (xb - xa)
    return points[-1][1]


MATERIALS = {
    "N87": Material("N87", "TDK", bsat=((25.0, 0.490), (100.0, 0.390)), mu_initial=((100.0, 3983.0),),
        steinmetz=((25000, 150000.0, 3.033588306643161, 1.5224303492213431, 2.887871015513804, 1.4927840709486713, 0.022452893513793756, 0.000109661227033876), (150000.0, 1000000.0, 0.0001190999921020533, 2.187913366666177, 2.335358947447829, 1.2504668180113665, 0.011870520511274928, 7.407391163281085e-05)),
        loss_reference=((25000, .2, ((100, 57),)), (100000, .2, ((100, 375),)),
                        (300000, .1, ((100, 390),)), (500000, .05, ((100, 215),))),
        sources=('https://www.tdk-electronics.tdk.com/download/528882/d6940b239127a8bab71b22168746021b/pdf-n87.pdf',)),
    "N97": Material("N97", "TDK", bsat=((25.0, 0.510), (100.0, 0.410)), mu_initial=((100.0, 4057.0),),
        steinmetz=((25000, 150000.0, 7.038000742705441, 1.400615969165153, 2.6717579682355814, 1.4642453762244516, 0.020931465181495156, 9.446600530068376e-05), (150000.0, 1000000.0, 9.049382071872554e-05, 2.179767540731704, 2.2674991158770736, 1.0779524253865767, 0.0035102178606299913, 1.56848338066769e-05)),
        loss_reference=((25000, .2, ((100, 45),)), (100000, .2, ((100, 300),)),
                        (300000, .1, ((100, 340),)), (500000, .05, ((100, 205),))),
        sources=('https://www.tdk-electronics.tdk.com/download/528886/81166f0de556e5b6a94db7793daed936/pdf-n97.pdf',)),
    "3C90": Material("3C90", "Ferroxcube", bsat=((25.0, 0.47), (100.0, 0.38)), mu_initial=((100.0, 3963.47),),
        steinmetz=((25000.0, 50020.0, 516.5371581651617, 1.0404531562870099, 3.0327102184131194, 1.487049161003165, 0.02237950986902636, 0.00011590173715599029), (50020.0, 150000.0, 2.477867040797446, 1.5343563750420057, 3.0339473319233363, 1.4882304825617887, 0.022430345630599726, 0.00011604505312512719), (150000.0, 446690.0, 0.00045752033897934497, 2.1002928390906757, 2.4047515148651164, 1.3150064628677876, 0.015004504909897267, 9.616985580743031e-05)),
        loss_reference=((100000, .2, ((100, 450),)),),
        sources=('https://www.ferroxcube.com/en-global/download/download/11', 'https://www.ferroxcube.com/upload/media/product/file/MDS/3c90.pdf')),
    "3C95": Material("3C95", "Ferroxcube", bsat=((25.0, 0.53), (100.0, 0.41)), mu_initial=((100.0, 3879.52),),
        steinmetz=((25000.0, 150000.0, 1.935966749676429, 1.477098155192831, 2.8590390773462127, 1.2604232644662028, 0.012140641983212254, 6.894845618256567e-05), (150000.0, 1000000.0, 0.0004165451876062999, 2.0735494366487917, 2.364236078533689, 1.1337216528940006, 0.00666521953480945, 5.265413676197706e-05), (1000000.0, 3000000.0, 2.735415266280405e-07, 2.5495752723861327, 2.1358766796393267, 1.0673580801749147, 0.0034780775654135896, 3.135017433668013e-05)),
        loss_reference=((100000, .2, ((25, 350), (100, 290))),),
        sources=('https://www.ferroxcube.com/en-global/download/download/11', 'https://www.ferroxcube.com/upload/media/product/file/MDS/3c95.pdf')),
    "PC40": Material("PC40", "TDK", bsat=((25.0, 0.5), (60.0, 0.45), (100.0, 0.38), (120.0, 0.35)), mu_initial=((25.0, 2300.0), (100.0, 4800.0)),
        steinmetz=((15977.3, 150000.0, 26.695606307230552, 1.2651936597578437, 2.7189200119972727, 1.3903670825345218, 0.017912433516506693, 9.191000860503284e-05), (150000.0, 1000000.0, 0.007437026087635039, 1.9516240982864677, 2.7173170733123415, 1.3900604078685133, 0.017902223828270145, 9.199230054118457e-05)),
        loss_reference=((25000, .2, ((25, 120), (100, 70))),
                        (100000, .2, ((25, 670), (60, 500), (100, 420), (120, 490)))),
        sources=('https://product.tdk.com/system/files/dam/doc/product/ferrite/ferrite/ferrite-core/catalog/ferrite_material_characteristics_en.pdf',)),
}

# (conductor diameter mm, maximum overall diameter mm), IEC 60317 grade 1.
WIRES = (
    (0.1, 0.117), (0.15, 0.171), (0.2, 0.226), (0.25, 0.281), (0.3, 0.334), (0.355, 0.392),
    (0.4, 0.439), (0.45, 0.491), (0.5, 0.544), (0.56, 0.606), (0.71, 0.762), (0.8, 0.855),
    (0.9, 0.959), (1.0, 1.062), (1.12, 1.184), (1.25, 1.316), (1.4, 1.468), (1.6, 1.67),
    (1.8, 1.872), (2.0, 2.074),
)


# Litz bundles: strand diameter mm -> ((strands, maximum overall diameter mm), ...); Elektrisola
# IEC 60317 grade-1 strands, single-served, from OpenMagnetics MAS data/wires.ndjson.
LITZ = {
    0.05: ((10, 0.277), (20, 0.381), (30, 0.461), (45, 0.555), (60, 0.635), (75, 0.705), (90, 0.769), (105, 0.827),
           (180, 1.07), (225, 1.192), (270, 1.302), (600, 1.921), (800, 2.212), (1000, 2.469)),
    0.071: ((10, 0.372), (20, 0.517), (30, 0.629), (45, 0.761), (60, 0.873), (75, 0.971), (90, 1.06), (105, 1.142),
            (135, 1.289), (180, 1.483), (225, 1.653), (270, 1.807), (600, 2.674), (800, 3.081), (1000, 3.44)),
    0.1: ((10, 0.502), (20, 0.705), (30, 0.86), (40, 0.987), (45, 1.045), (60, 1.2), (75, 1.337), (90, 1.461),
          (105, 1.575), (120, 1.681), (160, 1.934), (180, 2.049), (200, 2.158), (225, 2.286), (270, 2.501),
          (600, 3.708), (800, 4.276)),
}


def wire_area(diameter_mm):
    return math.pi * diameter_mm ** 2 / 4


def provenance():
    return {
        "cores": FERROXCUBE_ETD, "cores_url": HANDBOOK, "cores_pq_e": FERROXCUBE_PQ_E,
        "materials": {name: list(m.sources) for name, m in MATERIALS.items()}, "materials_url": MAS,
        "wires": "IEC 60317 1 级漆包圆铜线，导体与最大外径取自 OpenMagnetics MAS data/wires.ndjson",
        "litz": "利兹线：Elektrisola IEC 60317 1 级单丝、单层包丝，外径取最大值，取自 OpenMagnetics MAS data/wires.ndjson",
    }
