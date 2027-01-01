"""Room for the accents of a main circuit: gaps are opened where an arrow or a small curve would not fit otherwise.

Parts keep their order and connections (``spacing``: whole columns and rows move).  A wider drawing prints smaller, so a gap is
opened only while the lettering stays at ``LEAST_PT`` and the accents gained are worth it."""
from __future__ import annotations

from dataclasses import replace

from .figure_accents import MESH, NAMED, VOLT, Accents, Evidence, accent
from .figure_style import paper_profile
from .paper_circuit import Drawn
from .paper_control import page
from .spacing import _anchors, _shift, _to_cm
from .validate import check

LEAST_PT = 6.4              # printed; the small notes of the accents then still are 6 pt
TRIES = 30                  # drawings compared at most
ROUNDS = 4
SMALLER, HIGHER = 9.0, .35  # what a drawing of twice the width, or one centimetre more height, costs in accents


def _split(layout, axis: int, low: float, high: float, most: int) -> list[int]:
    """The widest gaps between low and high that do not run through a transformer."""
    at = _anchors(layout, axis)
    cores = [sorted(p[axis] for p in e.pins.values()) for e in layout.elements if e.kind == "transformer"]
    held = {round(v, 4) for w in layout.wires for p in w for v in (p[axis],)}
    gaps = [i for i in range(len(at) - 1) if at[i] >= low - .02 and at[i + 1] <= high + .02 and at[i + 1] - at[i] > .15
            and not any(c[0] - .01 <= at[i] and at[i + 1] <= c[-1] + .01 for c in cores) and (at[i] in held or at[i + 1] in held)]
    return sorted(gaps, key=lambda i: at[i] - at[i + 1])[:most]


def _openings(layout, wishes) -> list[tuple[int, int, float]]:
    """(axis, gap, cm) worth trying, the most valuable wish first."""
    out = []
    for worth, box in sorted(wishes, key=lambda w: -w[0])[:4]:
        if worth == MESH:
            out += [(0, g, d) for g in _split(layout, 0, box.x0, box.x1, 2) for d in (.5, .9)]
            out += [(1, g, .5) for g in _split(layout, 1, box.y0, box.y1, 1)]
        elif worth == VOLT and box.x1 - box.x0 < .1:
            out += [(0, g, .6) for low, high in ((box.x0 - 2, box.x0), (box.x0, box.x0 + 2)) for g in _split(layout, 0, low, high, 1)]
        elif worth in (NAMED, VOLT):
            level = box.x1 - box.x0 > box.y1 - box.y0
            low, high = (box.x0, box.x1) if level else (box.y0, box.y1)
            out += [(0 if level else 1, g, .4) for g in _split(layout, 0 if level else 1, low, high, 1)]
    return list(dict.fromkeys(out))


def dressed(raw: dict, drawn: Drawn, preset, evidence: Evidence | None, probes) -> tuple[Drawn, Accents]:
    """The laid-out main circuit with its accents, its gaps opened where that lets more of them in."""
    width = "ieee-double" if drawn.wide else "ieee-single"
    column, font = page(width, 1).width_cm, drawn.profile.font_pt
    least = min(1.0, max(LEAST_PT / font, .5))
    raw = {k: v for k, v in raw.items() if k != "profile"}

    def made(layout, factor):
        prof = replace(paper_profile(page(width, factor), raw), max_scale=1.0)      # its coordinates are centimetres already
        report = check(layout, prof)
        if not report.ok or abs(report.scale.x - 1) > 1e-3 or abs(report.scale.y - 1) > 1e-3:
            return None
        return Drawn(layout, report, prof, factor, drawn.wide, drawn.respaced), accent(layout, report, prof, preset, evidence, probes, factor)

    def value(pair):
        box = pair[1].box
        w, h = box.x1 - box.x0, box.y1 - box.y0
        if w * least > column + .02:
            return float("-inf")
        return pair[1].worth - SMALLER * max(0.0, w / column - 1) - HIGHER * (h - base_height) - 2 * max(0, pair[0].blemishes - blemishes)

    layout, base_height, blemishes = _to_cm(drawn.layout, drawn.report.scale), 0.0, drawn.blemishes
    best = made(layout, least)
    if best is None:                    # its own scale is not one to one: accents as they fit, no gaps opened
        accents = accent(drawn.layout, drawn.report, drawn.profile, preset, evidence, probes, drawn.factor)
        return drawn, accents
    base_height = best[1].box.y1 - best[1].box.y0
    left = TRIES
    for _ in range(ROUNDS):
        better = None
        for axis, gap, d in _openings(layout, best[1].wishes):
            if left <= 0:
                break
            left -= 1
            other = made(_shift(layout, axis, gap, d), least)
            if other is not None and value(other) > max(value(best), value(better) if better else float("-inf")) + .25:
                better = other
        if better is None:
            break
        best, layout = better, better[0].layout
    factor = least
    for _ in range(3):                  # with larger lettering an accent may stand elsewhere: once more until it fills the column
        box = best[1].box
        wanted = round(min(1.0, .999 * column / (box.x1 - box.x0)), 4)
        if abs(wanted - factor) < .004 or wanted < least and factor <= least:
            break
        factor = max(least, wanted)
        best = made(layout, factor) or best
    return best
