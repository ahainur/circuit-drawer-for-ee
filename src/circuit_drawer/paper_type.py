"""Fit one automatically arranged power panel using its actual typeset glyphs."""
from collections import Counter
from math import ceil
from pathlib import Path
import tempfile

from .compile import CompileError, build, have_latex
from .figure_candidates import _nets
from .figure_composition import render, source_table
from .figure_style import STYLE_LIMITS, paper_profile
from .pdf_text import pdf_font_check, shortfall
from .profiles import get_profile

# Half-point settings keep the adopted sizes editable. Bound costly TeX proofs in an interactive request.
TYPE_STEP = 0.5
MAX_PROOFS = 4
TEX_PT_PER_PDF_PT = 72.27 / 72


def measure_type(raw, profile, path, comp, limits):
    """One typeset proof of the adopted drawing, for evidence after a final change."""
    target = limits["font_pt"]
    if not have_latex():
        return {"status": "unknown", "target_pt": target}
    with tempfile.TemporaryDirectory(prefix="paper-type-") as work:
        try:
            tex, _ = render(raw, profile, path, comp)
            row = pdf_font_check(build(tex, Path(work), "proof", ("pdf",))["pdf"], target)
        except (CompileError, OSError):
            return {"status": "unknown", "target_pt": target}
    return {**row, "target_pt": target}


def fit_power_type(raw, profile, path, comp, limits):
    target = limits["font_pt"]
    unknown = {"status": "unknown", "target_pt": target}
    if not have_latex():
        return comp, unknown
    low, high = STYLE_LIMITS["font_pt"]
    caption = min(high, max(low, comp.get("font_pt", 8), ceil(target * TEX_PT_PER_PDF_PT / TYPE_STEP) * TYPE_STEP))
    best = {**comp, "font_pt": caption}
    base_pt = paper_profile(get_profile(profile), raw).font_pt
    original_nets, original_report, _ = _nets(raw, profile)

    def issues(report):
        return Counter((i.code, i.message) for i in report.issues if i.level != "note")

    existing_issues = issues(original_report)

    def measure(proposal, directory):
        tex, _ = render(raw, profile, path, proposal)
        pdf = build(tex, directory, "proof", ("pdf",))["pdf"]
        return pdf_font_check(pdf, target)

    with tempfile.TemporaryDirectory(prefix="paper-type-") as work:
        directory = Path(work)
        try:
            measured = measure(best, directory)
        except (CompileError, OSError):
            return comp, unknown
        if "measured_pt" not in measured:
            return comp, unknown
        best_pt = base_pt
        tallest = max(limits["height_cm"], measured["height_cm"])
        upper = high
        proofs = 1
        while measured["status"] != "pass" and upper > best_pt and proofs < MAX_PROOFS:
            # Body text and scripts each have their own floor; scale by whichever falls shorter.
            required = max(best_pt + TYPE_STEP, best_pt * shortfall(measured))
            proposed_pt = min(upper, ceil(required / TYPE_STEP) * TYPE_STEP)
            panel = {**comp["subfigures"][0], "font_pt": proposed_pt}
            table, _ = source_table(raw, path, panel, caption_pt=caption)
            try:
                nets, report, _ = _nets(table, profile)
            except ValueError:
                upper = proposed_pt - TYPE_STEP
                continue
            if nets != original_nets or not report.ok or issues(report) - existing_issues:
                upper = proposed_pt - TYPE_STEP
                continue
            proposal = {**best, "subfigures": [panel]}
            try:
                sample = measure(proposal, directory)
            except (CompileError, OSError):
                break
            proofs += 1
            if "measured_pt" not in sample or shortfall(sample) >= shortfall(measured):
                break
            if sample["height_cm"] > tallest:
                upper = proposed_pt - TYPE_STEP
                continue
            best, best_pt, measured = proposal, proposed_pt, sample
    return best, {**measured, "target_pt": target, "panel_font_pt": best_pt, "proofs": proofs}
