"""Winding build, copper loss and leakage inductance from the field across the winding window.

The window is treated one-dimensionally (Dowell): every layer of every winding is a sheet across the
winding breadth, and the magnetomotive force (MMF, ampere-turns) steps up by the layer's turns times its
winding current from the inside of the build to the outside. With the boundary MMFs a and b of a layer,
the general Dowell/Ferreira factor gives that layer's copper loss for any field on either side:

    P = Rdc/t² · Δ·[ζ1·|b − a|² + 2·Re(a·b*)·(ζ1 − 2ζ2)]

with Δ = (π/4)^¾·√η·d/δ, ζ1 = (sinh2Δ + sin2Δ)/(cosh2Δ − cos2Δ), ζ2 = (sinhΔ·cosΔ + coshΔ·sinΔ)/(cosh2Δ − cos2Δ)
and t the turns in the layer. With a = (m−1), b = m layer units it reduces to Dowell's layer-m factor, so a
single winding gives exactly ``magnetics_design.dowell``. Interleaving (P/2–S–P/2) is the same formula with
a field that swings through zero inside the build. Each switching harmonic uses the measured phase between
the winding currents (through their cross-power matrix), so a centre-tapped secondary whose halves conduct
in turn, or a magnetising current, are counted as simulated.

Litz is modelled as √n strand sub-layers per bundle layer carrying equal shares of the current (perfect
transposition), with the strand diameter in Δ. Leakage inductance is the field energy of the same MMF
profile with the primary at 1 A and one secondary carrying the balancing current, referred to the primary:
L = μ0/b·∫MMF²·MLT dx (b = winding breadth). It is an estimate (typically within ±30 % of a measurement).
"""
import math

MU0 = 4e-7 * math.pi
PACKING = (math.pi / 4) ** 0.75
TAPE_MM = 0.06  # one wrap of polyester insulating tape (film plus adhesive)
SAFETY_TAPE_LAYERS = 3  # reinforced insulation between primary and secondary sides: three wraps


def zeta(delta):
    """(Δ·ζ1, Δ·(ζ1 − 2ζ2)) of the layer formula, by series below Δ = 0.05."""
    if delta <= 0:
        return 1.0, 0.0
    if delta < 0.05:
        return 1 + 4 / 45 * delta ** 4, delta ** 4 / 6
    if delta > 15:
        return delta, delta  # ζ1 → 1 and ζ2 → 0
    c2 = math.cosh(2 * delta) - math.cos(2 * delta)
    z1 = (math.sinh(2 * delta) + math.sin(2 * delta)) / c2
    z2 = (math.sinh(delta) * math.cos(delta) + math.cosh(delta) * math.sin(delta)) / c2
    return delta * z1, delta * (z1 - 2 * z2)


def skin_depth(frequency, rho):
    return math.sqrt(rho / (math.pi * frequency * MU0))


class Conductor:
    """One turn's conductor: enamelled round wire with parallel strands laid side by side, or a litz bundle."""

    def __init__(self, kind, strand_mm, strands, outer_mm, strand_outer_mm=None, name=None):
        self.kind = kind  # "round" or "litz"
        self.strand_mm = strand_mm
        self.strands = strands
        self.outer_mm = outer_mm  # position width of one strand (round) or one bundle (litz)
        self.strand_outer_mm = strand_outer_mm or outer_mm
        self.name = name

    @property
    def area_m2(self):
        return self.strands * math.pi * (self.strand_mm * 1e-3) ** 2 / 4

    @property
    def positions_per_turn(self):
        return self.strands if self.kind == "round" else 1

    @property
    def sublayers(self):
        return 1 if self.kind == "round" else max(1, round(math.sqrt(self.strands)))

    def label(self):
        if self.kind == "litz":
            return f"利兹线 {self.strands}×φ{self.strand_mm:g} mm（外径 {self.outer_mm:.2f} mm）"
        return f"φ{self.strand_mm:g} mm×{self.strands} 股"

    def as_dict(self):
        return dict(type=self.kind, wire_mm=self.strand_mm, strands=self.strands, outer_mm=self.outer_mm)


def turns_per_layer(breadth_mm, conductor):
    """Whole turns one layer holds: the parallel strands of a turn lie side by side in the same layer."""
    return int(breadth_mm // conductor.outer_mm) // conductor.positions_per_turn


def lay_section(winding, turns, conductor, breadth_mm):
    """Layers of one section, inside to outside: list of (turns in layer, positions in layer), or None.

    Layers hold whole turns only, so a hand winder never has to split one turn's strands over two layers."""
    per_layer = turns_per_layer(breadth_mm, conductor)
    if per_layer < 1 or turns < 1:
        return None
    out = []
    while turns > 0:
        here = min(per_layer, turns)
        out.append((here, here * conductor.positions_per_turn))
        turns -= here
    return out


class Build:
    """Radial stack of sections on one bobbin and the MMF coefficients of every layer boundary."""

    def __init__(self, core, sections, conductors, windings, breadth_mm, rho, gaps_mm):
        """sections: [(winding index, turns)] inside to outside; gaps_mm[i]: insulation after section i."""
        self.core, self.windings, self.breadth = core, windings, breadth_mm
        self.layers = []  # dict per layer
        self.sections = []
        radius = 0.0  # radial position from the bobbin tube, mm
        n = len(windings)
        mmf = [0.0] * n
        for i, (w, turns) in enumerate(sections):
            cond = conductors[w]
            laid = lay_section(w, turns, cond, breadth_mm)
            if laid is None:
                raise ValueError("layer")
            start = radius
            for t, positions in laid:
                a = list(mmf)
                mmf[w] += t * windings[w]["sign"]
                b = list(mmf)
                thick = cond.outer_mm
                mlt = math.pi * (core.bobbin_inner + 2 * radius + thick) * 1e-3
                rdc = rho * t * mlt / cond.area_m2
                # copper fraction across the breadth: strands side by side, or √n strands across each bundle
                across = positions if cond.kind == "round" else positions * math.sqrt(cond.strands)
                porosity = min(1.0, across * cond.strand_mm / breadth_mm)
                self.layers.append(dict(winding=w, turns=t, positions=positions, a=a, b=b, r0=radius, thick=thick,
                                        mlt=mlt, rdc=rdc, porosity=porosity, conductor=cond))
                radius += thick
            self.sections.append(dict(winding=w, turns=turns, r0=start, r1=radius, layers=len(laid),
                                      per_layer=turns_per_layer(breadth_mm, cond) * cond.positions_per_turn))
            gap = gaps_mm[i] if i < len(gaps_mm) else 0.0
            if gap:
                self.sections[-1]["insulation_after_mm"] = gap
            radius += gap
        self.height = radius

    def rdc(self, w, rho_scale=1.0):
        return rho_scale * math.fsum(l["rdc"] for l in self.layers if l["winding"] == w)

    def layer_loss(self, layer, gram, frequency, rho):
        """Loss of one layer at one harmonic; gram[w][v] = Re E[I_w·I_v*] (rms² units)."""
        cond, t = layer["conductor"], layer["turns"]
        a, b = layer["a"], layer["b"]
        k = cond.sublayers
        delta = PACKING * math.sqrt(layer["porosity"]) * cond.strand_mm * 1e-3 / skin_depth(frequency, rho)
        z1, z2 = zeta(delta)
        n = len(a)

        def quad(x, y):
            return math.fsum(x[i] * y[j] * gram[i][j] for i in range(n) for j in range(n) if x[i] and y[j])
        total = 0.0
        for j in range(k):
            aj = [a[i] + (b[i] - a[i]) * j / k for i in range(n)]
            bj = [a[i] + (b[i] - a[i]) * (j + 1) / k for i in range(n)]
            step = [bj[i] - aj[i] for i in range(n)]
            total += z1 * quad(step, step) + 2 * quad(aj, bj) * z2
        # P = (Rdc·k/t²)·Σ sub-layer terms (k = 1 for round wire)
        return layer["rdc"] * k / (t * t) * total

    def copper_loss(self, specs, rho):
        """Per-winding copper loss (W): slow part at Rdc, harmonics by the layer formula, residual at the top harmonic."""
        n = len(self.windings)
        per = [0.0] * n
        for w in range(n):
            per[w] += self.rdc(w) * specs[w]["slow_ms"]
        for h, (frequency, gram) in enumerate(specs.grams):
            for layer in self.layers:
                per[layer["winding"]] += self.layer_loss(layer, gram, frequency, rho)
        # ripple above the resolved harmonics: the current pattern of the first resolved harmonic in which this
        # winding carries current, at the top frequency; never less than the residual at Rdc
        for w in range(n):
            if specs[w]["residual"] <= 0:
                continue
            factor = 1.0
            pattern = next((g for _, g in specs.grams if g[w][w] > 0), None)
            if pattern is not None:
                at_top = math.fsum(self.layer_loss(l, pattern, specs.top_frequency, rho)
                                   for l in self.layers if l["winding"] == w)
                factor = max(1.0, at_top / (self.rdc(w) * pattern[w][w]))
            per[w] += self.rdc(w) * specs[w]["residual"] * factor
        return per

    def leakage(self, primary, secondary, turns):
        """Primary-referred leakage inductance (H) with only `secondary` carrying the balancing current."""
        n = len(self.windings)
        current = [0.0] * n
        current[primary] = 1.0 / self.windings[primary]["sign"]
        current[secondary] = -turns[primary] / turns[secondary] / self.windings[secondary]["sign"]
        breadth = self.breadth * 1e-3
        energy = 0.0  # ∫ MMF²·MLT dx
        last_r, last_mmf = 0.0, 0.0
        for layer in self.layers:
            a = math.fsum(layer["a"][i] * current[i] for i in range(n))
            b = math.fsum(layer["b"][i] * current[i] for i in range(n))
            gap = layer["r0"] - last_r
            if gap > 1e-12 and last_mmf:
                mlt = math.pi * (self.core.bobbin_inner + 2 * last_r + gap) * 1e-3
                energy += last_mmf ** 2 * gap * 1e-3 * mlt
            h = layer["thick"] * 1e-3
            energy += h * (a * a + a * b + b * b) / 3 * layer["mlt"]
            last_r, last_mmf = layer["r0"] + layer["thick"], b
        return MU0 * energy / breadth


class HarmonicSpecs(list):
    """Winding specs (list) plus the per-harmonic cross-power matrices of their switching ripple."""

    def __init__(self, windings, grams, top_frequency):
        super().__init__(windings)
        self.grams = grams  # [(frequency, [[Re E[Iw Iv*]]])]
        self.top_frequency = top_frequency


def harmonic_specs(windings, phasors, weights, fsw, harmonics, top_frequency):
    """Cross-power matrices per harmonic from each winding's per-cycle complex phasors (rms units)."""
    n = len(windings)
    grams = []
    for h in range(harmonics):
        gram = [[0.0] * n for _ in range(n)]
        for i in range(n):
            for j in range(i, n):
                value = math.fsum(wt * (pi[h] * pj[h].conjugate()).real
                                  for wt, pi, pj in zip(weights, phasors[i], phasors[j]))
                gram[i][j] = gram[j][i] = value
        if any(gram[i][i] > 0 for i in range(n)):
            grams.append(((h + 1) * fsw, gram))
    return HarmonicSpecs(windings, grams, top_frequency)


def mmf_signs(windings, phasors, weights):
    """+1 for the primary; each other winding gets the sign that makes its MMF oppose the primary's."""
    signs = [1]
    for i in range(1, len(windings)):
        cross = math.fsum(wt * sum((a * b.conjugate()).real for a, b in zip(p0, pi))
                          for wt, p0, pi in zip(weights, phasors[0], phasors[i]))
        signs.append(-1 if cross > 0 else 1)
    return signs
