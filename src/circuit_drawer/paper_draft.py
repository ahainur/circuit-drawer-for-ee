"""An IEEE two-column paper draft of a project: LaTeX source, figures, a zip for Overleaf and a PDF.

What the project and its simulation results state is written by the tool: figures, parameter tables,
the conditions of every waveform and the table of readings.  Every such number stands once in
``numbers.tex`` beside the field or file it was read from, and the text prints it with ``\\val{key}``.
The connecting prose may be given (``sections``, see ``paper_text``).  Contributions, experiments,
authors and the statement on the use of AI belong to the author and are always left as red boxes.
A reading keeps the standing it has: a quick screening is called a screening and nothing "passes".
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from fractions import Fraction
from functools import cache
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import zipfile

from . import paper_circuit, paper_control, paper_figures
from .geometry import has_wide
from .spice import VOLTAGE_SOURCES
from .overview_content import (UNSEEN, _bench, _controller, _fixtures, _guards, _load, _supply, _symbol, _valued, joined, operating_levels,
                               operating_parts, operating_point, quantity)
from .paper_look import Dress, tinted
from .paper_text import DraftError, bibliography, citations, prose, to_tex

COLUMN_CM, PAGE_CM = 8.89, 18.13     # IEEEtran: \columnwidth and \textwidth
PARAMETER_COLUMNS = "@{}" + r"@{\hspace{6pt}}".join(rf">{{\raggedright\arraybackslash}}p{{{w}\columnwidth}}" for w in (.41, .34, .2)) + "@{}"
MAX_PARAMETERS = 24                  # rows a one-column table holds beside its caption on one page; more go on in the next one
MAX_PARAMETER_TABLES = 4
MAX_READINGS = 40                    # rows of the table of readings on one page
SECTIONS = ("abstract", "keywords", "introduction", "circuit", "control", "simulation", "discussion", "conclusion")
RESERVED = {"contributions": "贡献", "contribution": "贡献", "experiments": "实验", "experiment": "实验",
            "authors": "作者信息", "acknowledgment": "致谢（含 AI 使用说明）"}
FOLDER = "paper-drafts"
ESTIMATE = "efficiency.json"         # of efficiency_estimate, beside the circuit it was made for
KEY = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]*")
# (element kinds, field, words, unit) of the parameter table
PARTS = ((("L",), "value", "Inductance", "H"), (("L",), "series_resistance", "Winding resistance", r"$\Omega$"),
         (("C",), "value", "Capacitance", "F"), (("C",), "series_resistance", "Series resistance", r"$\Omega$"),
         (("R",), "value", "Resistance", r"$\Omega$"),
         (("transformer",), "magnetizing_inductance", "Magnetizing inductance", "H"),
         (("transformer",), "leakage_inductance", "Leakage inductance", "H"),
         (("nmos", "pmos", "igbt"), "ron", "On-resistance (model)", r"$\Omega$"),
         (("nmos", "pmos", "igbt"), "output_capacitance", "Output capacitance (model)", "F"))
SHORT = {"series_resistance": "r", "magnetizing_inductance": "Lm", "leakage_inductance": "Lk", "ron": "ron",
         "output_capacitance": "coss"}
QUANTITY = {
    "output_voltage": "Output voltage", "output_current": "Output current", "output_frequency": "Output frequency",
    "output_ripple": "Output ripple, peak to peak", "power_factor": "Input power factor",
    "thd_input_current": "Input-current THD", "thd_output_voltage": "Output-voltage THD", "efficiency": "Efficiency",
    "load_regulation": "Load regulation", "line_regulation": "Line regulation", "temperature_rise": "Temperature rise",
    "recovery_time": "Recovery time", "holdup_time": "Hold-up time", "charge_time": "Charge time",
    "input_current": "Input current", "storage_current": "Storage current", "storage_voltage": "Storage voltage"}
SCREENED = {"余量够": "Margin", "超线": "Exceeds limit", "待验证": "Pending"}
SCREENING = "Quick screening, not verified"      # waveform_source.UNACCEPTED in the language of the paper
JUDGED = {"pass": "Within limit", "fail": "Exceeds limit", "open": "Pending"}
# the ends of a case: the port, its value and unit, its frequency
ENDS = (("input", "input_voltage", "V", "input_frequency"), ("load", "output_current", "A", "output_frequency"))
RUN_ONLY = {"duration", "settle", "steady_since_s", "storage_speedup"}      # of a case: how it is run, not what it is


# Words projects write on their zones, beside the stage names the tool gives itself (paper_stages.TITLES).
WORDS = {"直流输入": "DC input", "交流输入": "AC input", "输入": "Input", "输出": "Output", "输出滤波": "Output filter",
         "输入滤波": "Input filter", "三相交错桥臂": "Three-phase interleaved legs", "两相交错桥臂": "Two-phase interleaved legs", "负载": "Load", "电机": "Motor", "电网": "Grid",
         "控制器": "Controller", "主电路": "Power stage", "控制": "Control", "保护": "Protection", "驱动": "Gate drive"}


class Numbers:
    """The printed numbers: {key: (text, source)}, each stated once."""

    def __init__(self):
        self.items: dict[str, tuple[str, str]] = {}

    def add(self, key: str, text: str, source: str) -> str:
        key = re.sub(r"[^A-Za-z0-9_.\-]", "-", key)
        key = key if KEY.fullmatch(key) else f"n{key}"
        text = re.sub(r"(?<=\d) (?=[A-Za-z$])", "~", text)      # a line never breaks between a number and its unit
        base, k = key, 2
        while key in self.items and self.items[key] != (text, source):
            key, k = f"{base}-{k}", k + 1
        self.items[key] = (text, source)
        return rf"\val{{{key}}}"

    @property
    def printed(self) -> dict[str, str]:
        return {k: text for k, (text, _) in self.items.items()}

    def tex(self) -> str:
        rows = [rf"\defval{{{k}}}{{{text}}}% {source}" for k, (text, source) in self.items.items()]
        return "\n".join(["% Every number printed with \\val{key}, beside the project field or result file it was read from.",
                          "% Change a number here and it changes everywhere in the paper.", *rows, ""])


@dataclass
class Draft:
    raw: dict
    profile: str
    path: Path
    numbers: Numbers = field(default_factory=Numbers)
    figures: list[dict] = field(default_factory=list)       # {name, label, caption, wide, pdf, sentence}
    left: list[dict] = field(default_factory=list)          # {what, why}
    loose: dict[str, list[str]] = field(default_factory=dict)
    todo: list[str] = field(default_factory=list)
    apart: dict[str, tuple[str, str]] = field(default_factory=dict)      # {"input": (set in the project, in the runs shown)}
    runs: dict[tuple[str, str], set[float]] = field(default_factory=dict)   # {("load", "A"): levels in the runs the paper shows}
    scene: dict = field(default_factory=dict)               # which number of the paper each one on the scene figure is
    page: dict = field(default_factory=dict)                # {drawn, why}: is the overview page in the paper
    dress: Dress | None = None                              # the accents of circuit and controller; None: drawn with the areas of the project

    def skip(self, what, why):
        self.left.append({"what": what, "why": why})

    def ask(self, text: str) -> str:
        """A red box only the author can fill in."""
        self.todo.append(text)
        return rf"\authortodo{{{text}}}"

    def ran(self, table: dict, window) -> None:
        """Supply and load of a run the paper shows: the table of parameters must not state another one alone."""
        for end, (levels, unit) in operating_levels(table, window).items():
            self.runs.setdefault((end, unit), set()).update(v for v in levels if v or end == "load")       # a supply that is cut is no level


def _name(element) -> str:
    symbol = _symbol(element)
    return rf"$\mathrm{{{re.sub(r'[^A-Za-z0-9]', '-', element.id)}}}$" if has_wide(symbol) else symbol


def _and(names: list[str]) -> str:
    return " and ".join(filter(None, [", ".join(names[:-1]), *names[-1:]]))


def _parts(draft: Draft, elements, nets: dict, of=()) -> str:
    """The parts of one row by the names the figure prints.  Of a group drawn with one name (three equal filter capacitors, one
    of them labelled) the row prints that name and the number of parts; the tool's own id of a part means nothing to a reader.
    ``of``: all parts of the circuit: the only transformer in it needs no name."""
    named, silent = [e for e in elements if e.label], [e for e in elements if not e.label]
    names = ", ".join(joined([_name(e) for e in named]))
    if not silent:
        return names
    if len(elements) == 1 and sum(e.kind == silent[0].kind for e in of) == 1:
        return "--"
    near, left = {nets.get(f"{e.id}.{p}") for e in named for p in e.pins}, list(silent)
    while more := [e for e in left if near & {nets.get(f"{e.id}.{p}") for p in e.pins}]:      # wired to a named one, or to one that is
        near |= {nets.get(f"{e.id}.{p}") for e in more for p in e.pins}
        left = [e for e in left if e not in more]
    if named and not left:
        return f"{names} ({len(elements)} parts)"
    draft.skip("、".join(e.id for e in left), "图上没有给它们标名字，参数表里写成 no label；请在电路图里补上标签后重新生成")
    return "; ".join(filter(None, [names and (names if len(left) == len(silent) else f"{names} ({len(elements) - len(left)} parts)"),
                                   f"{len(left)} without label" if len(left) > 1 else "no label"]))


def _ratio(value) -> str:
    """A turns ratio as a reader writes it: as the project has it when that is short (0.5, 0.48), else 1:3 for
    0.3333333333333333, else four digits."""
    from .spice import number
    if len(re.sub(r"[eE].*|\D", "", str(value)).strip("0")) <= 4:
        return to_tex(value)
    try:
        x = number(value, "ratio")
        near = Fraction(x).limit_denominator(100)
    except (ValueError, TypeError, OverflowError):
        return to_tex(value)
    if 0 < near.numerator <= 100 and abs(float(near) - x) <= 1e-6 * abs(x):
        return f"{near.numerator}:{near.denominator}"
    return f"{x:.4g}"


def _parameters(draft: Draft, view) -> list[tuple[str, str, str]]:
    """(words, parts, number) of the main circuit, equal parts on one row."""
    raw, add = draft.raw, draft.numbers.add
    from .content_check import read_nets
    components = (raw.get("simulation") or {}).get("components") or {}
    nets = read_nets({"elements": [{"id": e.id, "pins": e.pins} for e in view.elements], "wires": view.wires})
    rows = []
    for end, side, find in (("input", "Input", _supply), ("load", "Load", _load)):
        names = _bench(raw, end)
        if not names:           # not named by the project: only the one part that can be it
            fact, why = find(raw, view, components, "en")
            if fact is None:
                draft.skip("供电" if end == "input" else "负载", f"{why}；参数表和图注里缺这部分工况")
            elif len(fact.lines) > 1:
                ids = [where.split(".")[2] for where in fact.source if where.startswith("simulation.components.")]
                rows.append((fact.lines[0], _parts(draft, [e for e in view.elements if e.id in ids], nets),
                             add(end, fact.lines[1], ", ".join(fact.source))))
            continue
        point = operating_point({**raw, "bench": {end: names}}, (0.0, 0.0), "en") if names else ""
        if point:
            shown = _parts(draft, [e for e in view.elements if e.id in names], nets)
            what = "current" if point.endswith("A") else "voltage" if point.endswith("V") else "resistance"
            rows.append((f"{side} {what}", shown,
                         add(end, point, ", ".join(f"simulation.components.{n}" for n in names))))
    rows += _other_supplies(draft, view, components, nets)
    parts = [e for e in view.elements if e.id not in _fixtures(raw)]
    for kinds, key, words, unit in PARTS:
        for kind in kinds:
            groups, missing = _valued(parts, components, kind, unit, key)
            for value, elements in groups:
                ident = elements[0].id + (f".{SHORT[key]}" if key in SHORT else "")
                rows.append((words, _parts(draft, elements, nets, parts),
                             add(ident, quantity(value, unit), ", ".join(f"simulation.components.{e.id}.{key}" for e in elements))))
            if missing and key == "value":
                draft.skip("、".join(e.id for e in missing), "工程没有写这几个元件的参数，参数表里没有它们")
    for e in parts:
        ratio = components.get(e.id, {}).get("ratio") if e.kind == "transformer" and isinstance(components.get(e.id), dict) else None
        if ratio is not None:
            rows.append(("Turns ratio (secondary to primary)", _parts(draft, [e], nets, parts),
                         add(f"{e.id}.ratio", _ratio(ratio), f"simulation.components.{e.id}.ratio")))
            if (third := components[e.id].get("ratio_w3")) is not None and any(p.startswith("w3") for p in e.pins):
                rows.append(("Turns ratio (third winding to primary)", _parts(draft, [e], nets, parts),
                             add(f"{e.id}.ratio_w3", _ratio(third), f"simulation.components.{e.id}.ratio_w3")))
    return rows


def _other_supplies(draft: Draft, view, components: dict, nets: dict) -> list[tuple[str, str, str]]:
    """Voltage sources beside the one the project calls its input: the grid of a converter that is graded at its battery."""
    from .overview_content import _source_text
    if not (named := _bench(draft.raw, "input")):
        return []
    groups: dict[str, list] = {}
    for e in view.elements:
        if e.kind in VOLTAGE_SOURCES and e.id not in named:          # also one of the test bench: it is in the figure
            text, where = _source_text(components, e.id, "V", "en")
            if text and text != "0 V":
                groups.setdefault(text, []).append((e, where))
    return [("Source voltage", _parts(draft, [e for e, _ in group], nets),
             draft.numbers.add(f"{group[0][0].id}.supply", text, ", ".join(w for _, w in group))) for text, group in groups.items()]


def _ranges(draft: Draft, rows: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """The supply and the load over all runs the paper shows, under keys of their own (input.runs, load.runs).  The project
    holds one operating point; printed alone in the table it reads as the rated one although the results are taken at another.
    \\val{input} and \\val{load} always stay that one point: until 2026-12-30 they turned into the range as soon as a figure
    of a step was put in, and a sentence "at \\val{input}" read "at 77 V to 137.5 V"."""
    now = operating_levels(draft.raw, (0.0, 0.0))
    for (end, unit), levels in draft.runs.items():
        k = next((i for i, r in enumerate(rows) if r[2] == rf"\val{{{end}}}"), None)
        if k is None or end not in now or now[end][1] != unit:
            continue
        shown = {quantity(v, unit) for v in levels}
        text, source = draft.numbers.items[end]
        if shown <= {text.replace("~", " ")}:
            continue
        low, high = quantity(min(levels), unit), quantity(max(levels), unit)
        told = low if low == high else f"{low} to {high}"
        made = draft.numbers.add(f"{end}.runs", told, f"runs shown in this paper (the project itself is set to "
                                                      f"{text.replace('~', ' ')}, {source})")
        rows[k] = (rows[k][0] + ("" if low == high else " (range of the runs)"), rows[k][1], made)
        draft.apart[end] = (text.replace("~", " "), told)
    return rows


def _split(draft: Draft, rows: list) -> list[list]:
    """The rows of the parameter table, a page each; what no page holds is named in the last one."""
    pages = [rows[i:i + MAX_PARAMETERS] for i in range(0, len(rows), MAX_PARAMETERS)]
    if len(pages) > MAX_PARAMETER_TABLES:
        lost = [r for page in pages[MAX_PARAMETER_TABLES:] for r in page]
        draft.skip("、".join(r[1] or r[0] for r in lost), f"参数表最多排 {MAX_PARAMETER_TABLES * MAX_PARAMETERS} 行，其余没有排进去；表下已写明还有几行")
        pages = pages[:MAX_PARAMETER_TABLES]
    return pages


def _timing(draft: Draft, view) -> list[tuple[str, str, str]]:
    """Switching frequency and dead time, when the switches agree on them."""
    from .overview_content import _switches
    components = (draft.raw.get("simulation") or {}).get("components") or {}
    parts = [e for e in view.elements if e.id not in _fixtures(draft.raw)]
    fact, skipped = _switches(draft.raw, parts, components, "en")
    for item in skipped:
        draft.skip(item["what"], f"{item['why']}；参数表里没有这一行")
    if fact is None:
        return []
    rows = []
    from .overview_content import dead_times
    from .spice import number
    # the card names a source only when every switch agrees on the number, and so does the table
    stated = [s for s in fact.source if s.endswith(".frequency")]
    if stated:
        table, name = stated[0].rsplit(".", 1)[0].split(".", 2)[1:]
        owner = components if table == "components" else draft.raw["closed_loop"]["outputs"]
        rows.append(("Switching frequency", "", draft.numbers.add(
            "fsw", quantity(number(owner[name]["frequency"], "frequency"), "Hz"), ", ".join(stated))))
    dead = [s for s in fact.source if s.endswith(".dead_time")]
    if dead:
        rows.append(("Dead time", "", draft.numbers.add("dead", quantity(dead_times(draft.raw)[dead[0]], "s"), ", ".join(dead))))
    return rows


def _regulated(control: dict, block: str, inputs: dict | None = None) -> str | None:
    """The quantity a regulator works on, as printed: what its own summing junction compares.

    Only the junction right before the regulator is read.  Looking further back finds a signal that merely
    passes by (the angle of a Park transform before the current loop), so then there is no name.  Neither
    has a junction of more than one reference and one measurement: it regulates a sum or a difference,
    and the name of one of them would be wrong.  ``inputs``: of ``closed_loop``, where a constant is no measurement;
    one that is written as a reference (``i_d^*``) still tells what is regulated."""
    from .style_presets import _links
    blocks = {b.get("id"): b for b in control.get("blocks") or [] if isinstance(b, dict)}
    links = _links(control)
    said = {}
    for wire in control.get("links") or []:
        if isinstance(wire, dict) and isinstance(wire.get("to"), str) and isinstance(wire.get("label"), str):
            said.setdefault(wire["to"].partition(".")[0], []).append(wire["label"])
    before = [a for a, b in links if b == block]
    if len(before) != 1 or blocks[before[0]].get("type") != "sum":
        return None
    ends = [a for a, b in links if b == before[0]]
    if len(ends) > 2:
        return None
    star = re.compile(r"\^\{?(?:\*|\\ast)\}?|_\{?(?:\\mathrm\{|\\rm\s*)?ref\}?\}?")
    constant = lambda a: "value" in ((inputs or {}).get(a) if isinstance((inputs or {}).get(a), dict) else {})
    names = [blocks[a].get("text") for a in ends if blocks[a].get("type") == "tag" and not (constant(a) and not star.search(blocks[a].get("text") or ""))]
    names = list(dict.fromkeys(n for n in names + said.get(before[0], []) if isinstance(n, str) and "$" in n and not has_wide(n)))
    measured = [n for n in names if not star.search(n)]
    named = measured or list(dict.fromkeys(star.sub("", n) for n in names))
    return named[0] if len(named) == 1 else None


def _setpoints(draft: Draft, control: dict, loop: dict) -> list[tuple[str, str]]:
    """Constant references compared with a measured voltage or current; its probe tells the unit."""
    from .style_presets import _links
    closed = draft.raw.get("closed_loop") or {}
    inputs = closed.get("inputs") if isinstance(closed.get("inputs"), dict) else {}
    kinds = {p.get("name"): p.get("kind") for p in (draft.raw.get("simulation") or {}).get("probes") or [] if isinstance(p, dict)}
    blocks = {b.get("id"): b for b in control.get("blocks") or [] if isinstance(b, dict)}
    into: dict[str, list[str]] = {}
    for a, b in _links(control):
        into.setdefault(b, []).append(a)
    # a low-pass has a gain of one at DC: what is behind it is still the measured quantity
    through = lambda b: into[b][0] if "lpf" in (loop.get("tf") or {}).get(b, {}) and len(into.get(b, [])) == 1 else b
    rows = []
    for name, block in blocks.items():      # a constant beside more than one feedback is the reference of their sum: no name
        ends = [through(a) for a in into.get(name, [])] if block.get("type") == "sum" else []
        given = [a for a in ends if isinstance(inputs.get(a), dict) and type(inputs[a].get("value")) in (int, float)]
        units = {kinds.get(inputs[a].get("probe")) for a in ends if isinstance(inputs.get(a), dict) and "probe" in inputs[a]}
        unit = {"voltage": "V", "current": "A"}.get(next(iter(units))) if len(units) == 1 else None
        if len(given) == 1 and len(ends) == 2 and unit:
            read = next(blocks[a].get("text") for a in ends if a != given[0] and a in inputs and "probe" in inputs[a])
            if isinstance(read, str) and "$" in read and not has_wide(read):
                rows.append((f"Reference for {read}", draft.numbers.add(f"{given[0]}.value", quantity(inputs[given[0]]["value"], unit),
                                                                       f"closed_loop.inputs.{given[0]}.value")))
        elif len(given) == 1 and len(ends) > 2 and units:
            draft.skip(f"给定值 {given[0]}", f"汇合点 {name} 除它以外接了 {len(ends) - 1} 路信号，它不是其中一个量的给定值，没有写进控制器表")
    return rows


def _gain(loop: dict, value) -> float:
    """A gain written as a number or as a formula over the controller's parameters."""
    from .control.loop import evaluate
    known: dict[str, float] = {}
    for name, given in (loop.get("params") or {}).items():
        known[name] = evaluate(given, known, f"loop.params.{name}")
    return evaluate(value, known, "loop.tf")


def _settings(draft: Draft, control: dict | None) -> list[tuple[str, str]]:
    """(what, setting) of the controller: set-points, regulator gains, then protections."""
    rows, add = [], draft.numbers.add
    loop = control.get("loop") if control and isinstance(control.get("loop"), dict) else {}
    if control:
        rows += _setpoints(draft, control, loop)
    closed = draft.raw.get("closed_loop") or {}
    inputs = closed.get("inputs") if isinstance(closed.get("inputs"), dict) else {}
    groups: dict[tuple, list[tuple[str, str | None]]] = {}       # {(kp, ki) as written: regulators}
    for block, tf in (loop.get("tf") or {}).items():
        form = tf.get("pi") if isinstance(tf, dict) else None
        if isinstance(form, dict) and {"kp", "ki"} <= form.keys():
            groups.setdefault((form["kp"], form["ki"]), []).append((block, _regulated(control, block, inputs)))
    for (kp, ki), blocks in groups.items():
        names = [n for _, n in blocks]
        what = f"PI regulator{'s' if len(blocks) > 1 else ''} of {', '.join(joined(names))}" if all(names) else \
            f"PI regulator{'s' if len(blocks) > 1 else ''} {', '.join(to_tex(b) for b, _ in blocks)}"
        source = f"closed_loop.control.loop.tf.{blocks[0][0]}.pi"
        shown = [f"{_gain(loop, v):.4g}" for v in (kp, ki)]
        shown = [re.sub(r"e([+-])0*(\d+)", lambda m: rf"$\times 10^{{{'-' if m[1] == '-' else ''}{m[2]}}}$", v) for v in shown]
        rows.append((what, rf"$k_p$ = {add(f'{blocks[0][0]}.kp', shown[0], source + '.kp')}, "
                           rf"$k_i$ = {add(f'{blocks[0][0]}.ki', shown[1], source + '.ki')}"))
    for guard in _guards(draft.raw, "en"):
        what, _, trip = guard.lines[0].partition(" $>$ ")
        shown = add(f"{guard.id}.trip", trip, guard.source[1])
        then = re.sub(r"^Trip(?:,| and) ", "", guard.lines[1])
        then = add(f"{guard.id}.action", then[:1].lower() + then[1:], guard.source[2])
        rows.append((f"Protection on {what}", f"trips above {shown}, {then}"))
    return rows


def _english(raw: dict) -> dict:
    """A copy whose zone names are English where the tool knows the word; the project keeps its own."""
    from .paper_stages import TITLES
    words = {**{zh: en for zh, en in TITLES.values()}, **WORDS}
    raw = deepcopy(raw)
    loop = raw.get("closed_loop") if isinstance(raw.get("closed_loop"), dict) else {}
    for table in (raw, loop.get("control")):
        for key in ("blocks", "regions", "callouts", "annotations", "texts") if isinstance(table, dict) else ():
            for item in table.get(key) or []:
                for name in ("text", "label", "title"):
                    if isinstance(item, dict) and isinstance(item.get(name), str) and item[name].strip() in words:
                        item[name] = words[item[name].strip()]
    return raw


# ---- readings ---------------------------------------------------------------------------------
def _other_design(agree, table: dict, folder: Path, speedup: float = 1) -> str | None:
    """Why a run is not one of this very design; None when it is.

    A paper prints the parameters in full, so every value of a part counts, not only those a card shows.
    ``speedup``: the storage_speedup of the case, whose circuit was stored with the storage divided by it."""
    from . import design_match
    from .spice import number
    storage = (table.get("bench") or {}).get("storage") if isinstance(table.get("bench"), dict) else None
    if speedup != 1 and isinstance(storage, str):
        table = deepcopy(table)
        part = table["simulation"]["components"][storage]
        part["value"] = number(part["value"], "value") * speedup
    if why := agree.problem(table, folder):
        return why
    if other := design_match.parts(agree.raw, table):
        return f"它仿真时的参数和当前工程不同：{design_match.said(other)}"
    return None


def _case_table(report: Path, case: str) -> dict | None:
    try:
        table = json.loads((report.parent / case / "circuit.json").read_text(encoding="utf-8"))
        return table if isinstance(table, dict) else None
    except (OSError, ValueError):
        return None


def _doings(table: dict, values: dict, stop: float) -> str:
    """What else happens in a run besides supply and load, as far as its own circuit says it: ``start-up`` where the reading
    takes in a run that begins with the output uncharged, ``$K_a$ opening`` where a switch changes on a timetable."""
    from .content_check import read_nets
    from .spice import number
    components = (table.get("simulation") or {}).get("components") or {}
    elements = {e["id"]: e for e in table.get("elements") or [] if isinstance(e, dict) and e.get("id")}
    out = []
    if values.get("settle") in (0, "0"):
        named = ((table.get("bench") or {}).get("probes") or {}).get("output_voltage")
        probe = next((p for p in (table.get("simulation") or {}).get("probes") or [] if p.get("name") == named), {})
        nets = read_nets({"elements": list(elements.values()), "wires": table.get("wires") or []}) if named else {}
        ends = {nets.get(probe.get(k)) for k in ("positive", "negative")}
        first = [components.get(i, {}).get("initial") for i, e in elements.items()
                 if e.get("kind") == "C" and len(ends) == 2 and {nets.get(f"{i}.{p}") for p in e.get("pins") or {}} == ends]
        if first and all(v is not None and number(v, "initial") == 0 for v in first):
            out.append("start-up")
    done: dict[tuple, list[str]] = {}
    for i, entry in components.items():
        states = entry.get("state") if isinstance(entry, dict) else None
        if i in elements and isinstance(states, list):
            words = tuple("opening" if s == "off" else "closing" for t, s, *_ in states if 0 < number(t, "state") < stop * (1 - UNSEEN))
            if words:
                label = elements[i].get("label")
                done.setdefault(words, []).append(label if isinstance(label, str) and label.strip() and not has_wide(label)
                                                  else rf"$\mathrm{{{re.sub(r'[^A-Za-z0-9]', '-', i)}}}$")
    out += [f"{', '.join(joined(names))} {' and '.join(words[:3])}" for words, names in done.items()]
    return ", ".join(out)


def _condition(report: Path, cases: list[dict]) -> str:
    """``220 V, 50 Hz, 40 A / 60 A``: supply, load and their frequencies in the cases a reading was taken in, and what else
    happens there (``_doings``)."""
    from .spice import number
    points, doings = [], set()
    for case in cases:
        table = _case_table(report, case["id"])
        stop = case.get("stop") or ((table or {}).get("simulation") or {}).get("transient", {}).get("stop") or 0
        values, point = case.get("values") or {}, {}
        try:
            said = operating_parts(table, (0.0, number(stop, "stop")), "en") if table else {}
            doings.add(_doings(table, values, number(stop, "stop")) if table else "")
        except (ValueError, TypeError, AttributeError):
            said = {}
        for end, field_, unit, clock in ENDS:
            # a sinusoidal source has no level to read off, so the case says it
            if text := said.get(end) or (quantity(float(values[field_]), unit) if values.get(field_) is not None else ""):
                point[end] = text
            if values.get(clock) is not None:
                point[clock] = quantity(float(values[clock]), "Hz") + ("" if text else " input" if end == "input" else " output")
        if point:
            points.append(point)
    if not points or len({tuple(p) for p in points}) > 1:
        return ""
    also = doings.pop() if len(doings) == 1 else ""
    return ", ".join([*(" / ".join(dict.fromkeys(p[key] for p in points)) for key in points[0]), *([also] if also else [])])


def _real(cases: list[dict]) -> tuple[str, ...]:
    """What the cases of a reading are, to tell two conditions apart: every value that is not only a way to run them.
    Events count from the first one, so a longer lead-in is the same condition."""
    from .design_match import plain
    out = set()
    for case in cases:
        values = {k: plain(v) for k, v in (case.get("values") or {}).items() if k not in RUN_ONLY and v is not None}
        events = values.get("events")
        if isinstance(events, list) and all(isinstance(e, dict) and isinstance(e.get("at"), float) for e in events):
            first = min((e["at"] for e in events), default=0)
            values["events"] = [{**e, "at": float(f"{e['at'] - first:.9g}")} for e in events]
        out.add(json.dumps(values, sort_keys=True, default=str))
    return tuple(sorted(out))


def _tell_apart(draft: Draft, rows: list[dict]) -> None:
    """Two rows of one quantity must not read the same when their cases differ in something the page does not print."""
    groups: dict[tuple, dict[tuple, list[dict]]] = {}
    for row in rows:
        groups.setdefault((row["quantity"], row["condition"]), {}).setdefault(row["real"], []).append(row)
    for (what, condition), kinds in groups.items():
        if len(kinds) < 2:
            continue
        each = [[json.loads(one) for one in real] for real in kinds]
        fields = sorted({k for real in each for one in real for k in one
                         if len({json.dumps([o.get(k) for o in r], sort_keys=True) for r in each}) > 1})
        for i, same in enumerate(kinds.values()):
            for row in same:
                row["condition"] = ", ".join(filter(None, (condition, f"condition {chr(65 + i % 26)}{i // 26 or ''}")))
        draft.skip(f"结果表里 {'、'.join(dict.fromkeys(str(r['indicator']) for same in kinds.values() for r in same))}（{what}）的条件说明",
                   f"几行印出的供电、负载和频率相同，实际工况的 {'、'.join(fields) or '其他设置'} 不同；表里先写成 condition A、B，"
                   "请在 numbers.tex 里改成读者看得懂的说法")


def _reports(folders: list[Path]) -> list[Path]:
    """Result files of the runs in a workspace, efficiency estimates included."""
    return _ordered([f for folder in folders if Path(folder).is_dir()
                     for pattern in ("cases-*/report.json", "screen-*/screen.json", f"run-*/{ESTIMATE}") for f in Path(folder).glob(pattern)])


def _ordered(files: list[Path]) -> list[Path]:
    """The formal results newest first, then the quick screenings: a screening of the same design settles less,
    so it never takes the place of a formal reading (the same rule as for waveform figures)."""
    found = {file.resolve(): file for file in files}
    return sorted(found.values(), key=lambda f: (f.name == "screen.json", -f.stat().st_mtime if f.is_file() else 0))


def _limit(text: str) -> str:
    """The limit as design_spec words it, with its Chinese addition in English."""
    within = "within" if text.startswith("≥") else "to"         # a hold-up time lasts while the output is within its band
    # the reading beside it is printed in ms or us, and so is its limit
    text = re.sub(r"(?<![\w.])(0\.\d+|\d(?:\.\d+)?e-\d+) s(?![\w/])", lambda m: f"{float(m[1]) * 1e3:.4g} ms", text)
    return re.sub(r"（(回到|充到)\s*([^（）]*)）", lambda m: f" ({within if m[1] == '回到' else 'charged to'} {m[2]})", text)


def _apart(row: dict) -> float | None:
    """How far a reading at the time step of the run and at a finer one lie apart; None where the result file does not say."""
    value, half = row.get("value"), row.get("step_check") if isinstance(row.get("step_check"), dict) else {}
    real = lambda v: type(v) in (int, float) and math.isfinite(v)
    for other in (half.get("value_half_step"), row.get("value_at_run_step")):
        if real(value) and real(other):
            return abs(value - other)
    # a regulation compares several runs: a screening says the difference in words only (quick_screen.classify)
    found = re.search(r"原步长和细步长相差 ([\d.]+(?:e[+-]?\d+)?)%", str(row.get("why") or ""))
    return float(found[1]) / 100 if found else None


def _sides(value: float, unit: str, limit: str) -> list[bool] | None:
    """On which side of each end of its limit a printed reading lies; None where the two are not in one unit."""
    number_ = r"(-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)"
    if found := re.match(rf"{number_} ± {number_}\s*(\S*)", limit):
        middle, width = float(found[1]), float(found[2])
        ends, theirs = tuple(float(f"{e:.12g}") for e in (middle - width, middle + width)), found[3]
    elif found := re.match(rf"[≤≥] {number_}\s*(\S*)", limit):
        ends, theirs = (float(found[1]),), found[2]
    else:
        return None
    return [s for e in ends for s in (value > e, value < e)] if theirs == unit.strip() else None


def _to_the_step(row: dict) -> str:
    """The reading in the digits that both time steps agree on: 1.42 ms, not 1.424 ms, where they differ by 0.015 ms, and
    $<$ 0.01 % where the difference is larger than the reading itself.  All digits stay where fewer would put it on its limit."""
    text, apart = str(row.get("value_text") or ""), _apart(row)
    found = re.fullmatch(r"(-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)(\s*\D*)", text)
    if not found or not apart or not row["value"] or not float(found[1]):
        return text
    shown, unit, limit = float(found[1]), found[2], _limit(str(row.get("target") or ""))
    apart *= shown / row["value"]                       # in the unit that is printed
    now = _sides(shown, unit, limit)
    if apart <= 0 or now is None:
        return text
    if "e" in found[1] and limit.startswith("≤") and _sides(.001, unit, limit) == now and 0 < shown < .001:
        return f"$<$ 0.001{unit}"                       # 5.029e-06% beside a limit of 1 %: the digits of an ideal model say nothing
    if abs(shown) <= apart:
        if not limit.startswith("≤"):
            return text
        most, power = abs(shown) + apart, 10.0 ** math.floor(math.log10(abs(shown) + apart))
        bound = next(k * power for k in (1, 2, 5, 10) if k * power >= most * (1 - 1e-9))
        return f"$<$ {bound:.12g}{unit}" if _sides(bound, unit, limit) == now else text
    places = max(0, math.floor(1e-9 - math.log10(apart / 3)))              # off by at most three units of the last digit
    if places >= len(found[1].partition(".")[2]) or "e" in found[1]:
        return text
    fewer = f"{shown:.{places}f}"
    return fewer + unit if _sides(float(fewer), unit, limit) == now else text


def _estimated(draft: Draft, files: list[Path], base: Path, agree, rows: list[dict]) -> None:
    """Put the efficiency estimated from datasheet losses into the efficiency rows the batch left pending (it reads the
    conduction losses alone), when it was made for this very design at the operating point of the row."""
    from . import bench_point
    waiting = [r for r in rows if r["quantity"] == QUANTITY["efficiency"] and r["state"] == "Pending"]
    for file in files:
        if not waiting:
            return
        name = f"{file.parent.name}/{file.name}"
        try:
            report = json.loads(file.read_text(encoding="utf-8"))
            window = float(report["window"]["start_s"]), float(report["window"]["end_s"])
            value = float(report["efficiency"]) if report.get("complete") else None
            table = json.loads((file.parent / "circuit.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            draft.skip(name, "旁边没有当时仿真的电路（circuit.json），无法确认是不是这个电路的效率；用现在的工具重算一次（只改损耗时不会重跑仿真）")
            continue
        except (OSError, ValueError, KeyError, TypeError):
            draft.skip(name, "效率估算文件读不出来")
            continue
        if not report.get("complete"):
            draft.skip(name, "效率估算还缺损耗项：" + "；".join(map(str, report.get("missing") or []))[:200])
            continue
        if why := _other_design(agree, table, file.parent):
            draft.skip(name, why)
            continue
        try:
            point = bench_point.read(table, window)
        except bench_point.Unclear as exc:
            draft.skip(name, f"估算的供电和负载说不清（{exc}），无法确认和哪一项是同一工况")
            continue
        apart = {id(r): r["point"] if isinstance(r["point"], str) else
                 bench_point.differs(r["point"], point) or bench_point.readings_differ({"value": r["read_as"]}, report) for r in waiting}
        same = [r for r in waiting if apart[id(r)] is None]
        if not same:
            draft.skip(name, "结果表里没有同一工况、还没定的效率项：" +
                       "；".join(f"{r['case']} 的 {apart[id(r)]}" for r in waiting)[:300])
        for r in same:
            r.update(state="Estimate", texts=[r["texts"][0], to_tex(f"{100 * value:.3g}%")], halved=False,
                     source=file.relative_to(base).as_posix() if file.is_relative_to(base) else name,
                     read=", efficiency_estimate: losses from datasheets and the values given for it")
            waiting.remove(r)


def _point(report: Path, row: dict, cases: list[dict]) -> dict | str:
    """The operating point an efficiency row was read at (bench_point.read), or why it cannot be told."""
    from . import bench_point
    if len(cases) != 1:
        return "读数来自几个工况"
    try:
        return bench_point.read(_case_table(report, cases[0]["id"]) or {}, bench_point.reading_window(row))
    except bench_point.Unclear as exc:
        return f"供电和负载说不清（{exc}）"


def _readings(draft: Draft, files: list[Path], base: Path, agree, estimates: list[Path] = ()) -> list[dict]:
    """The rows of the result table, the newest reading of each item, from runs of this very design.

    Each row answers for itself: every case it cites must have been this design.  Of one item under one
    condition (``_real``, not only what is printed of it) the newest run counts even when it settled nothing, so an earlier "within limit" never
    stands for a later "pending"."""
    from .design_margin import upgrade_report
    from .design_spec import QUANTITIES
    from .spice import number
    english = {q.label: QUANTITY[k] for k, q in QUANTITIES.items()}
    keys = {q.label: k for k, q in QUANTITIES.items()}
    rows, seen = [], {}                                  # item: read by a formal run
    for file in files:
        name = file.parent.name
        try:
            report = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            draft.skip(name, "结果文件读不出来")
            continue
        screening = report.get("tier") == "quick_screen"
        if not screening:           # a report of an older version is printed as this version judges it
            report = upgrade_report(report)
        cases = {str(c["id"]): c for c in report.get("cases") or [] if isinstance(c, dict) and c.get("id")}
        found = [r for r in report.get("readings" if screening else "results") or [] if isinstance(r, dict)]
        cited = [[c.strip() for c in str(row.get("case") or "").split(",") if c.strip()] or list(cases) for row in found]

        @cache
        def doubt(case: str, file=file, cases=cases) -> str | None:
            """Why a reading of this case may not stand in the paper."""
            if case not in cases:
                return "这次没有跑这个工况"
            table = _case_table(file, case)
            if table is None:
                return "结果目录里没有当时仿真的电路（circuit.json），无法确认是不是这个电路的结果"
            return _other_design(agree, table, file.parent / case, float((cases[case].get("values") or {}).get("storage_speedup") or 1))
        if all(any(map(doubt, ids)) or not ids for ids in cited):       # none of it can be used: said once
            reasons = list(dict.fromkeys(why for ids in cited for c in ids if (why := doubt(c))))
            draft.skip(name, "；".join(reasons[:2]) + ("等" if len(reasons) > 2 else "") or "结果文件里没有可用的读数")
            continue
        source = file.relative_to(base).as_posix() if file.is_relative_to(base) else f"{name}/{file.name}"
        for row, ids in zip(found, cited):
            if bad := [c for c in ids if doubt(c)]:
                draft.skip(f"{name} 的 {row.get('indicator')}（{'、'.join(bad)}）", doubt(bad[0]))
                continue
            label = row.get("label")
            condition, real = _condition(file, [cases[c] for c in ids]), _real([cases[c] for c in ids])
            item = (row.get("indicator"), condition, real)
            if item in seen:
                continue
            # a screening of the tightest cases alone cannot compare a sweep: the formal run that did has settled it
            if screening and any(i == item[0] and formal and set(real) <= set(cases_) for (i, _, cases_), formal in seen.items()):
                continue
            state = (SCREENED if screening else JUDGED).get(row.get("state") if screening else row.get("status"))
            told = _to_the_step(row)
            texts = [to_tex(_limit(row.get("target") or "")), to_tex(told)]
            if label not in english or state is None or any(has_wide(t) for t in texts):
                draft.skip(f"{name} 的 {row.get('indicator')}", "这一项没有可写进英文表格的名称")
                continue
            seen[item] = not screening
            if state != "Pending" and not re.search(r"\d", texts[1]):
                draft.skip(f"{name} 的 {row.get('indicator')}", "这次仿真没有读出这一项的数值")
                continue
            for case in ids:
                table = _case_table(file, case)
                try:
                    draft.ran(table, (0.0, float(number(((table.get("simulation") or {}).get("transient") or {}).get("stop") or 0, "stop"))))
                except (ValueError, TypeError):
                    pass
            half = row.get("step_check") if isinstance(row.get("step_check"), dict) else {}
            rows.append({"point": _point(file, row, [cases[c] for c in ids]) if keys[label] == "efficiency" else "",
                         "read_as": row.get("value"),
                         "quantity": english[label], "condition": condition, "real": real, "state": state, "screening": screening,
                         "key": f"{keys[label]}.{(row.get('case') or 'run').split(',')[0]}", "case": row.get("case"), "texts": texts,
                         "source": source, "read": "" if told == str(row.get("value_text") or "") else f", read as {row['value_text']}; "
                         "two time steps agree to the digits printed",
                         # read again at half the time step with the same verdict (step_check.verdict)
                         "halved": bool(half.get("converged") or half.get("settled_by_margin")),
                         "indicator": row.get("indicator"), "why": str(row.get("why") or row.get("note") or "")[:300], "file": source})
    _estimated(draft, estimates, base, agree, rows)
    _tell_apart(draft, rows)
    for r in rows:
        key, source, (limit, value) = r["key"], r["source"], r["texts"]
        r["at"] = draft.numbers.add(f"{key}.at", r["condition"], f"{source.rpartition('/')[0] or '.'}/{r['case']} "
                                    "(supply, load and frequency of the simulated case)") if r["condition"] else ""
        r["limit"] = draft.numbers.add(f"{key}.limit", limit, f"{source} ({r['indicator']}, target)")
        # an unsettled number (a filter still charging, conduction loss alone) is no result: it is not printed
        r["value"] = "--" if r["state"] == "Pending" else draft.numbers.add(key, value, f"{source} ({r['indicator']}, {r['case']}{r['read']})")
    if len(rows) > MAX_READINGS:
        draft.skip("、".join(str(r["indicator"]) for r in rows[MAX_READINGS:]), f"结果表一页最多排 {MAX_READINGS} 行，其余没有排进去")
    order = {v: i for i, v in enumerate(QUANTITY.values())}
    return sorted(rows[:MAX_READINGS], key=lambda r: order[r["quantity"]])


# ---- figures -------------------------------------------------------------------------------------
def _figure(draft: Draft, folder: Path, name: str, tex: str, caption: str, wide: bool, sentence: str = "", more: str = ""):
    from . import screen_mark
    from .compile import build
    looked = screen_mark.UNACCEPTED in tex
    made = build(tex.replace(screen_mark.UNACCEPTED, SCREENING), folder, name, ("pdf",))
    if looked:                  # the mark is printed in the paper's language; the file says it for the program
        screen_mark.stamp(made["pdf"])
    if has_wide(re.sub(r"(?m)^%.*$", "", tex.replace(screen_mark.UNACCEPTED, SCREENING))):
        draft.skip(f"figures/{name}.pdf", "图里还有中文字，英文稿投出前请把工程里的这些文字改成英文")
    draft.figures.append({"name": name, "label": f"fig:{name}", "caption": caption, "wide": wide, "sentence": f"{sentence} {more}".strip(), "more": more,
                          "screening": looked})


def _styled(draft: Draft, folder: Path, item: dict, name: str, sentence: str) -> None:
    """A figure of draw_in_style as it was made, with the caption and the sentence of the caller."""
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(item["pdf"], folder / f"{name}.pdf")
    words, loose = prose(item["caption"], f"图 {name} 的标题", draft.numbers.printed)
    if loose:
        draft.loose[f"{name} caption"] = loose
    text = ""
    if item.get("text"):
        text, loose = prose(item["text"], f"图 {name} 的说明", draft.numbers.printed)
        if loose:
            draft.loose[f"{name} text"] = loose
    if item["chinese"]:
        draft.skip(f"figures/{name}.pdf", "图里还有中文字：" + ("把坐标表里的文字改成英文，" if name == "scene" else "用 language=\"en\" ") + "重新画一次再放进来")
    if item["apart"]:
        draft.skip(f"figures/{name}.pdf 的栏数", item["apart"])
    if small := paper_figures.shrunk(item["pdf"], item["wide"]):
        draft.skip(f"figures/{name}.pdf", f"印出来最小的字只有 {small[1]:.1f} pt，看不清：把坐标表里的字号加大，重新画一次" if name == "scene"
                   else f"图比一页大，印出来缩到 {small[0]:.0%}，字只有 {small[1]:.1f} pt，看不清：少画几个模态（content.modes）、每行多排几个，或拆成两幅"
                   if small[0] < .995 else f"最小的字只有 {small[1]:.1f} pt，看不清：把画法表的 text.size_pt 和图上单独设过的字号加大，重画一次")
    if item["extra"]:
        names = [e for e in item["extra"] if not has_wide(e)]
        text = " ".join(filter(None, [rf"Fig.~\ref{{fig:{name}}} is drawn from a partial circuit of the converter, in which "
                                      f"{_and(joined(names)) or 'added sources'} stand{'s' if len(names) == 1 else ''} for the parts that are not shown.", text]))
    draft.figures.append({"name": name, "label": f"fig:{name}", "caption": words.rstrip(".") + ".", "wide": item["wide"],
                          "sentence": f"{sentence} {text}".strip(), "more": text, "screening": False, "section": item["section"]})


def _overview(draft: Draft, folder: Path, raw: dict, inside: list[tuple[int, dict]], style, tabled: bool) -> None:
    """The overview page: circuit and controller, with the waveforms ``inside`` in place of figures of their own.
    ``tabled``: the tables of the paper hold every value the page would list, so it does not list them again."""
    from .figure_composition import render
    from .overview_figure import PROFILE, OverviewError
    from .overview_plan import plan
    said = [_said(draft, i, panel, table, cfg) for i, panel in inside for table, _, cfg, _ in [_wave_table(draft, panel)]]
    cards = [{**{k: p[k] for k in ("source", "channels", "window") if k in p}, "caption": p["short"]} for _, p in inside]
    page = lambda cards: plan(raw, draft.profile, draft.path, waveforms=cards, language="en", style=style, table=not tabled)
    try:
        made = page(cards)
    except OverviewError as exc:
        if "标题" not in str(exc) or not cards:
            raise
        # a heading too long for its waveform: numbered ones, and the caption of the figure names them
        made = page([{**c, "caption": f"Waveforms {i}"} for i, c in enumerate(cards, 1)])
        draft.skip("总览图里的波形标题", "写不下，改成了 Waveforms 1、2…；可以给每幅波形写 short 短标题")
    tex, _ = render(made["table"], PROFILE, draft.path, made["composition"], for_export=True)
    shown = [d for d in made["evidence"]["drawings"] if d["shows"] != ["waveform"]]
    letters = [d["letter"] for d in made["evidence"]["drawings"] if d["shows"] == ["waveform"]]
    words = [" and ".join({"circuit": "power stage", "control": "controller"}[k] for k in d["shows"]) for d in shown]
    if said:
        parts = [(d["letter"], w[:1].upper() + w[1:]) for d, w in zip(shown, words)] + [(x, w["caption"].rstrip(".")) for x, w in zip(letters, said)]
        caption = "Overview of the converter. " + " ".join((f"({x}) " if x else "") + f"{t}." for x, t in parts)
    else:
        caption = f"Overview of the converter: {' and '.join(words)}."
    _figure(draft, folder, "overview", tex, caption, True, r"Fig.~\ref{fig:overview} gives an overview of the converter.")
    draft.figures[-1]["parts"] = [(x, w["label"]) for x, w in zip(letters, said)]
    draft.figures += [{**w, "wide": True, "screening": False, "wave": True, "inside": "overview"} for w in said]
    for note in made["evidence"]["notes"]:
        if "标注没有画" in note:
            draft.skip("总览图里的波形", f"{note}。要带标注就去掉这幅的 in_overview，单独成图")


def _drawings(draft: Draft, folder: Path, overview: bool | None, inside: list[tuple[int, dict]], style: str | None, given: dict[str, dict],
              columns: dict[str, int], tabled: bool = False) -> str:
    """The figures of circuit and controller: "overview" where one figure shows both, else "circuit".

    The overview page is drawn only for a converter that needs it (``overview_content.worth_a_page``) or on request
    (``overview`` True, or waveforms ``inside`` it); ``draft.page`` says why it is there or not.  Otherwise circuit and controller
    share one figure if the program can lay it out well in one column, else each has its own, in one column where it is
    readable there.  ``given``: figures of draw_in_style that take the place of one of them, {"circuit", "control" or
    "overview": figure}.  ``columns``: {"circuit", "control": 1 or 2} where the caller chose the width, which is a figure each."""
    from .overview_content import worth_a_page
    from .overview_figure import OverviewError
    from .style_presets import choose
    raw = choose(draft.raw, style) if style else draft.raw
    asked = overview or bool(inside)
    if "overview" in given:
        _styled(draft, folder, given["overview"], "overview", r"Fig.~\ref{fig:overview} shows the converter with its controller.")
        draft.page = {"drawn": True, "why": "用 figures 里指定的那张"}
        return "overview"
    if given:
        draft.page = {"drawn": False, "why": "主电路或控制图已经指定用自己画的那张，总览图不再另画；要总览图就去掉 stands_for"}
    elif columns:
        draft.page = {"drawn": False, "why": "已经指定了主电路图或控制图的栏数，两张分开画；要总览图或合成图就不写 columns"}
    elif overview is False:
        draft.page = {"drawn": False, "why": "按要求不放总览图"}
    else:
        why = worth_a_page(raw, draft.profile, draft.path) or ("点名要的" if asked else None)
        if why is None:
            draft.page = {"drawn": False, "why": "电路简单（不是多相、多端口，主电路与控制之间的信号也不多），主电路和控制用单栏图就能看清；"
                                                 "仍想要就写 overview=true"}
        else:
            try:
                _overview(draft, folder, raw, inside, style, tabled)
                draft.page = {"drawn": True, "why": why}
                return "overview"
            except OverviewError as exc:
                draft.page = {"drawn": False, "why": f"{why}，本该放总览图，但{exc}。改用主电路和控制的图"}
    if (asked or draft.page["why"].endswith("改用主电路和控制的图")) and overview is not False:
        draft.skip("总览图", draft.page["why"])
    control = _controller(raw, draft.path)
    together = overview is not False and not given and not columns and control is not None and raw.get("closed_loop")
    if together and draft.dress:
        draft.skip("主电路和控制合成一张图", "用小花边时两张分开画。要合成一张就写 look=\"tints\"，或者用 draw_in_style 画 system 图，stands_for 写 overview")
    elif together:
        try:
            with tempfile.TemporaryDirectory() as scratch:
                tex = paper_control.combined(raw, control, Path(scratch))
            _figure(draft, folder, "overview", tex, "Main circuit and its controller.", False,
                    r"Fig.~\ref{fig:overview} shows the converter with its controller.")
            return "overview"
        except paper_control.Apart as exc:
            draft.skip("主电路和控制合成一张图", f"{exc}，已分成两张。想要一张合成图可以自己排：draw_in_style 画 system 图，不需要样图，"
                       "也不用写画法表，content.arrangement 先写 \"measure\" 量尺寸；画好后写进 figures，stands_for 写 overview")
    plain = {k: v for k, v in raw.items() if k != "profile"}
    if "circuit" in given:
        _own_circuit(draft, folder, given["circuit"])
    else:
        if draft.dress:
            drawn, why, tex, says = draft.dress.circuit(columns.get("circuit"))
        else:
            drawn, why, bare = tinted(plain, draft.profile, columns.get("circuit"))
            tex, says = drawn.tex(draft.path), []
            if bare:
                draft.skip("主电路图的色块", bare)
        if why:
            draft.skip("主电路图的栏数", why)
        _figure(draft, folder, "circuit", tex, " ".join(["Main circuit.", *says]), drawn.wide, r"Fig.~\ref{fig:circuit} shows the main circuit.")
        if drawn.respaced or drawn.factor < 1:
            draft.skip("主电路图", f"按论文的版面印成{'双栏' if drawn.wide else '单栏'}，{'元件间距重新排匀，' if drawn.respaced else ''}"
                       f"字 {drawn.lettering_pt:.1f} pt；元件和接线都和工程里的一样，工程里的图没有改")
    if "control" in given:
        _styled(draft, folder, given["control"], "control", r"Fig.~\ref{fig:control} shows the main circuit with its controller.")
    elif control is not None:
        if style:
            control = choose(control, style)
        try:
            sheets = paper_control.fit(control, columns.get("control"))
        except paper_control.Unfit as exc:
            sheets = paper_control.fit(control)
            draft.skip("控制图的栏数", f"{exc}，仍{'占两栏' if sheets[0].wide else '放在一栏里'}")
        told: list[str] = []
        for i, sheet in enumerate(sheets):
            name = f"control{i + 1}" if i else "control"
            tex, says = draft.dress.control(sheet) if draft.dress else (sheet.tex(draft.path.parent), [])
            says, told = [s for s in says if s not in told], [*told, *says]
            _figure(draft, folder, name, tex, " ".join(["Controller (continued)." if i else "Controller.", *says]), sheet.wide,
                    "" if i else rf"Fig.~\ref{{fig:control}} shows the controller." if len(sheets) == 1 else
                    rf"Figs.~\ref{{fig:control}} to~\ref{{fig:control{len(sheets)}}} show the controller.")
            seen = paper_figures.printed(folder / f"{name}.pdf", sheet.wide)
            # a fraction, and the number of a stack in the corner of its block, is set at three quarters of the text, as a subscript is
            least = paper_figures.SMALLEST_PT * (.75 if "frac{" in json.dumps(sheet.table) or any(b.get("index") for b in sheet.table["blocks"]) else 1)
            if sheet.small:
                draft.skip(f"figures/{name}.pdf", f"标注 {'、'.join(sheet.small)} 印出来不到 6 pt：加大就会压住旁边的文字或连线，"
                           "所以保持原来的字号。在工程的控制图里把它们挪开一些，再重新出稿")
            elif seen and seen[1] < least - .05:
                draft.skip(f"figures/{name}.pdf", f"最小的字印出来只有 {seen[1]:.1f} pt，看不清：在工程的控制图里把它的字号加大")
        if sheets[0].factor < 1:
            draft.skip("控制图", f"按论文的版面印成{'双栏' if sheets[0].wide else '单栏'}，{'收紧了空白，' if sheets[0].closed else ''}"
                       f"字 {_pt(sheets)}；方块、连线和文字都和工程里的一样，工程里的控制图没有改")
    for what, why in draft.dress.notes if draft.dress else ():
        draft.skip(what, why)
    return "circuit"


def _own_circuit(draft: Draft, folder: Path, item: dict) -> None:
    """A main circuit of draw_in_style.  One that was drawn for the page goes in one column where the same drawing is readable there."""
    says = r"Fig.~\ref{fig:circuit} shows the main circuit."
    if not item["wide"] or item["columns"] == 2 or item["controlled"]:
        return _styled(draft, folder, item, "circuit", says)
    with tempfile.TemporaryDirectory() as scratch:
        if narrow := paper_circuit.again(item, Path(scratch)):
            _styled(draft, folder, {**item, "pdf": narrow, "wide": False, "apart": None}, "circuit", says)
            seen = paper_figures.printed(narrow, False)
            return draft.skip("主电路图", f"给的那张是按页宽画的；用它自己的画法和内容重排成单栏，最小的字 {seen[1]:.1f} pt。要保持双栏就在 figures 的那一项写 columns: 2")
    _styled(draft, folder, item, "circuit", says)
    if not item["apart"]:
        draft.skip("主电路图的栏数", "按给的画法排不进一栏（字会小于 6 pt，或者分组的框会相压），仍占两栏；工具自己画的多半排得下，去掉 figures 里的这一张就会用它")


def _pt(sheets) -> str:
    """The lettering of the control figure as printed; two sizes where labels have one of their own."""
    least, body = min(s.least_pt for s in sheets), sheets[0].lettering_pt
    return f"{body:.1f} pt" if least > body - .05 else f"{least:.1f} 到 {body:.1f} pt"


def _exported_wide(table: dict, source: Path) -> bool:
    """Whether a waveform figure was made for the full page width: its notes sit right only at that width."""
    if table.get("profile") in ("ieee-single", "ieee-double"):
        return table["profile"] == "ieee-double"
    for receipt in source.parent.glob("*.receipt.json"):
        try:
            return json.loads(receipt.read_text(encoding="utf-8"))["profile"] == "ieee-double"
        except (OSError, ValueError, KeyError, TypeError):
            pass        # made before the receipt named the width: the exported picture tells
    for picture in source.parent.glob(f"{source.stem}*.svg"):
        with picture.open(encoding="utf-8", errors="replace") as stream:
            if width := re.search(r'<svg\b[^>]*?\swidth="([0-9.]+)pt"', stream.read(2000)):
                return float(width[1]) > 72 / 2.54 * COLUMN_CM * 1.1
    return False


def _wave_table(draft: Draft, panel: dict, style: str | None = None):
    """(the exported figure, its file, what is drawn of it, its records) of one waveform; no records for a spectrum."""
    from .figure_composition import source_table, wave_view
    from .style_presets import choose, of
    table, source = source_table(draft.raw, draft.path, {"kind": "waveform", "source": panel["source"]}, draft.profile)
    wanted = style or (of(draft.raw).value if of(draft.raw) else None)
    if wanted and of(table) is None:
        table = choose(table, wanted)
    if "spectrum" in table["waveform"]:
        return table, Path(source), table["waveform"], None
    cfg, data = wave_view(table, draft.profile, Path(source), {k: panel[k] for k in ("channels", "window") if panel.get(k)})
    if len(cfg["boundaries"]) == 2 and not any(cfg["intervals"]) and "time_marks" not in table["waveform"]:
        cfg = {**cfg, "time_marks": False}        # t0 and t1 at the two ends of a figure without intervals name nothing
    return table, Path(source), cfg, data


def _said(draft: Draft, i: int, panel: dict, table: dict, cfg: dict) -> dict:
    """What the paper says of a waveform, whether it is a figure of its own or a part of the overview."""
    from .waveform_source import unaccepted
    name = panel.get("ref") or f"wave{i}"
    point = operating_point(table, cfg["window"], "en")
    shown = draft.numbers.add(f"{name}.point", point, f"{panel['source']} (supply and load of the run)") if point else ""
    words, loose = prose(panel["caption"], f"第 {i} 幅波形的标题", draft.numbers.printed) if not panel.get("asked") \
        else (panel["caption"], [])
    if loose:
        draft.loose[f"{name} caption"] = loose
    text = ""
    if panel.get("text"):
        text, loose = prose(panel["text"], f"第 {i} 幅波形的说明", draft.numbers.printed)
        if loose:
            draft.loose[f"{name} text"] = loose
    if unaccepted(cfg):
        text = f"{text} The record of Fig.~\\ref{{fig:{name}}} comes from a quick screening and has not been verified.".strip()
    what = "harmonic spectrum" if "spectrum" in table["waveform"] else "simulated waveforms"
    sentence = rf"Fig.~\ref{{fig:{name}}} shows the {what}{f' at {shown}' if shown else ''}."
    return {"name": name, "label": f"fig:{name}", "caption": words.rstrip(".") + (f" ({shown})" if shown else "") + ".",
            "sentence": f"{sentence} {text}".strip(), "more": text}


def _waves(draft: Draft, folder: Path, panels: list[tuple[int, dict]], style: str | None):
    """Each waveform figure in the column width it was exported for, with its operating point."""
    from .emit import preamble
    from .profiles import get_profile
    from .waveforms import wave_tex
    for i, panel in panels:
        table, source, cfg, data = _wave_table(draft, panel, style)
        said, wide = _said(draft, i, panel, table, cfg), _exported_wide(table, source)
        prof = get_profile("ieee-double" if wide else "ieee-single")
        if data is None:
            from .style_presets import wave_settings
            from .waveform_spectrum import tex as spectrum_tex
            cfg, preset = wave_settings(table, table["waveform"], draft.profile)
            chart = spectrum_tex(cfg, prof, source.parent, preset=preset)
        else:
            chart = wave_tex(data, cfg, prof, [m.get("name") for m in table.get("modes") or []], base_dir=source.parent)
        words = [c.get("label", "") for c in cfg["channels"]] + [n.get("label", n.get("text", "")) for n in cfg.get("notes") or []]
        cjk = any(has_wide(w) for w in words)
        _figure(draft, folder, said["name"], preamble(prof, cjk) + chart + ("\n\\end{CJK}" if cjk else "") + "\n\\end{document}\n",
                said["caption"], wide)
        draft.figures[-1].update(sentence=said["sentence"], more=said["more"], wave=True)


# ---- the page --------------------------------------------------------------------------------------
PREAMBLE = r"""% !TeX program = pdflatex
% Draft made by eedrawer from a circuit project. To edit it online: Overleaf > New Project > Upload Project > this zip.
% numbers.tex holds every number of the project beside its source. Search for \authortodo before you submit:
% those boxes (contributions, experiments, authors, statement on AI use) are for the author. A number in orange
% (\unsourced) was typed into the text and matches nothing in the project.
\documentclass[journal]{IEEEtran}
\usepackage{amsmath}
\usepackage{array}
\usepackage{graphicx}
\usepackage{xcolor}
\graphicspath{{figures/}}
\makeatletter
\newcommand{\defval}[3][]{\expandafter\gdef\csname val@#2\endcsname{#3}}
\DeclareRobustCommand{\val}[1]{\ifcsname val@#1\endcsname\csname val@#1\endcsname\else\textcolor{red}{[no value #1]}\fi}
\makeatother
\newcommand{\authortodo}[1]{\textcolor{red}{[\textbf{Author to complete:} #1]}}
\newcommand{\unsourced}[1]{\textcolor{orange}{#1}}
% \partlabel{(b)}{fig:surge}: a reference to fig:surge prints the number of the figure and the letter of its part.
\makeatletter
\newcommand{\partlabel}[2]{{\edef\@currentlabel{\thefigure#1}\label{#2}}}
\makeatother
% A figure keeps its size, so its lettering stays as designed; only one larger than the page is scaled.
\newsavebox{\fitbox}
\newcommand{\fitgraphic}[2]{\sbox{\fitbox}{\includegraphics{#2}}%
  \ifdim\wd\fitbox>#1\sbox{\fitbox}{\resizebox{#1}{!}{\usebox{\fitbox}}}\fi
  \ifdim\ht\fitbox>0.9\textheight\sbox{\fitbox}{\resizebox{!}{0.9\textheight}{\usebox{\fitbox}}}\fi
  \usebox{\fitbox}}
\input{numbers}
% Figures and tables fill the top of a page before they are put off to the next.
\setcounter{topnumber}{3}\setcounter{dbltopnumber}{2}\setcounter{totalnumber}{4}
\renewcommand{\topfraction}{0.95}\renewcommand{\dbltopfraction}{0.95}\renewcommand{\textfraction}{0.05}
\renewcommand{\floatpagefraction}{0.8}\renewcommand{\dblfloatpagefraction}{0.8}
"""


def _float(fig: dict) -> str:
    star, width = ("*", r"\textwidth") if fig["wide"] else ("", r"\columnwidth")
    return "\n".join([rf"\begin{{figure{star}}}[t]", r"\centering", rf"\fitgraphic{{{width}}}{{{fig['name']}}}",
                      rf"\caption{{{fig['caption']}}}", rf"\label{{{fig['label']}}}",
                      *(rf"\partlabel{{{x and f'({x})'}}}{{{label}}}" for x, label in fig.get("parts", ())), rf"\end{{figure{star}}}"])


def _table(label, caption, columns, head, rows, wide=False, note="") -> str:
    star = "*" if wide else ""
    body = " \\\\\n".join(" & ".join(r) for r in rows)
    return "\n".join([rf"\begin{{table{star}}}[t]", r"\renewcommand{\arraystretch}{1.15}", rf"\caption{{{caption}}}",
                      rf"\label{{{label}}}", r"\centering", rf"\begin{{tabular}}{{{columns}}}", r"\hline",
                      " & ".join(head) + r" \\", r"\hline", body + r" \\", r"\hline", r"\end{tabular}",
                      *([rf"\par\smallskip\parbox{{{'0.92' + chr(92) + 'textwidth' if wide else chr(92) + 'columnwidth'}}}"
                         rf"{{\footnotesize {note}}}"] if note else []), rf"\end{{table{star}}}"])


def _setup(draft: Draft) -> str:
    """One paragraph on how the runs were made, from the project's simulation settings."""
    simulation = draft.raw.get("simulation") or {}
    step = (simulation.get("transient") or {}).get("max_step")
    words = "The main circuit and its controller are simulated together in ngspice." if draft.raw.get("closed_loop") \
        else "The main circuit is simulated in ngspice."
    if step not in (None, ""):
        from .spice import number
        words += f" The maximum time step is {draft.numbers.add('max_step', quantity(number(step, 'max_step'), 's'), 'simulation.transient.max_step')}."
    return words + " All waveforms and readings in this section are simulated. No hardware has been measured."


def _parameter_tables(draft: Draft, rows: list) -> list[str]:
    """The parameter table; rows beyond one page go on in a table of the same number, and none is dropped without a word."""
    pages, out = _split(draft, rows), []
    lost = len(rows) - sum(map(len, pages))
    for i, page in enumerate(pages):
        made = _table("tab:parameters" if not i else f"tab:parameters-{i + 1}", "Parameters of the Simulated Circuit" + (" (Continued)" if i else ""),
                      PARAMETER_COLUMNS, ("Parameter", "Part", "Value"), page,
                      note=f"{lost} more parameters are not listed here." if lost and i == len(pages) - 1 else "")
        out += [made.replace(r"\caption{", r"\addtocounter{table}{-1}" + "\n" + r"\caption{", 1) if i else made, ""]
    return out


def _document_tex(draft: Draft, title, text: dict[str, str], drawing: str, rows, timing, settings, readings, refs: bool) -> str:
    ask, figs = draft.ask, {f["name"]: f for f in draft.figures}
    scene = figs.get("scene")
    body = " ".join(text.get(k) or "" for k in ("circuit", "control", "simulation"))
    # the author's own text already leads to this figure: "Fig. 5 shows the simulated waveforms" would say it twice
    say = lambda fig: fig["more"] if rf"\ref{{{fig['label']}}}" in body else fig["sentence"]
    waves = [f for f in draft.figures if f.get("wave")]
    screened = any(r["screening"] for r in readings) or any(f["screening"] for f in draft.figures)
    kind = "simulation screening results" if screened else "simulation results"
    out = [PREAMBLE, r"\begin{document}", "", rf"\title{{{title or ask('title')}}}", "",
           rf"\author{{{ask('author names, affiliations, funding')}\thanks{{Draft for internal review. "
           rf"All results are {kind}. No experimental result is included.}}}}",
           rf"\markboth{{Draft: {kind}, no experiments}}{{Draft: {kind}, no experiments}}", r"\maketitle",
           r"\suppressfloats[t]   % no table above the abstract", "",
           r"\begin{abstract}", text.get("abstract") or ask("abstract: problem, approach, main results, and what is new"),
           r"\end{abstract}", "", r"\begin{IEEEkeywords}", text.get("keywords") or ask("keywords"), r"\end{IEEEkeywords}", "",
           r"\section{Introduction}\label{sec:intro}", "",
           *([_float(scene), ""] if scene else []),
           text.get("introduction") or ask(r"background and prior work, with a reference for each statement"), "",
           *([scene["more" if r"\ref{fig:scene}" in " ".join(text.values()) else "sentence"], ""] if scene else []),
           ask("contributions: the gap this paper addresses and what is new in it. The tool does not claim any for you"), "",
           r"\section{Circuit and Control}\label{sec:circuit}", ""]
    if drawing == "overview":
        out += [_float(figs["overview"]), "", figs["overview"]["sentence"]
                + (r" Table~\ref{tab:parameters} lists the parameters of the simulated circuit." if rows else "")]
    else:
        out += [_float(figs["circuit"]), "", figs["circuit"]["sentence"]
                + (r" Table~\ref{tab:parameters} lists its simulated parameters." if rows else "")]
    out += ["", text.get("circuit") or ask("operating principle and the choice of the component values"), ""]
    for fig in (f for f in draft.figures if f.get("section") == "circuit" and f["name"] not in ("overview", "circuit", "control")):
        out += [_float(fig), "", say(fig), ""]
    if rows or timing:
        out += _parameter_tables(draft, [*rows, *timing])
    for fig in (f for name, f in figs.items() if re.fullmatch(r"control\d*", name)):
        out += [_float(fig), "", fig["sentence"], ""]
    if settings:
        out += [_table("tab:control", "Controller Settings", "@{}p{0.44\\columnwidth}@{\\hspace{6pt}}p{0.5\\columnwidth}@{}",
                       ("Block", "Setting"), settings,
                       note="The regulators are $k_p + k_i/s$, with the gains in SI units." if any(r"$k_p$" in s for _, s in settings)
                       else ""), "", r"Table~\ref{tab:control} lists the controller settings.", ""]
    if draft.raw.get("closed_loop"):
        out += [text.get("control") or ask("control structure and the choice of the controller parameters"), ""]
    out += [r"\section{Simulation Results}\label{sec:simulation}", "", _setup(draft), ""]
    if text.get("simulation"):
        out += [text["simulation"], ""]
    for fig in (f for f in draft.figures if f.get("section") == "simulation"):
        out += [_float(fig), "", say(fig), ""]
    for fig in waves:
        out += [*([] if fig.get("inside") else [_float(fig), ""]), say(fig), ""]
    if not waves:
        out += [ask("waveforms: export them from the simulation records and make the draft again"), ""]
    if readings:
        count = {s: sum(r["state"] == s for r in readings) for s in ("Exceeds limit", "Pending")}
        said = []
        if count["Exceeds limit"]:
            said.append(f"{count['Exceeds limit']} of them exceed{'s' if count['Exceeds limit'] == 1 else ''} the limit")
        if count["Pending"]:
            said.append(f"{count['Pending']} {'is' if count['Pending'] == 1 else 'are'} pending")
        out += [rf"Table~\ref{{tab:readings}} compares the {len(readings)} simulated reading{'s' if len(readings) > 1 else ''} "
                rf"with the limits{'; ' + ' and '.join(said) if said else ''}.", ""]
        notes = []
        if any(r["screening"] for r in readings):
            notes.append("``Margin'' is a quick-screening reading that is clear of its limit by the design margin. It is not an acceptance result.")
        judged = [r for r in readings if not r["screening"] and r["state"] not in ("Pending", "Estimate")]
        if judged:
            notes.append("``Within limit'' and ``Exceeds limit'' are judged on simulated readings"
                         + (", each checked at half the time step." if all(r["halved"] for r in judged) else
                            "." if not any(r["halved"] for r in judged) else
                            f". {sum(r['halved'] for r in judged)} of these {len(judged)} readings were also checked at half the time step."))
        if any(r["state"] == "Estimate" for r in readings):
            notes.append("``Estimate'' is calculated: the simulated terminal powers with the losses of the devices, the magnetics "
                         "and the auxiliary supply from datasheets and calculation. It has to be measured on hardware.")
        if count["Pending"]:
            notes.append("``Pending'' means that the simulation record does not settle the item yet, or that it has to be measured on hardware; "
                         "no value is given for it.")
        out += [_table("tab:readings", "Requirements and Simulated Readings", "@{}l@{\\hspace{12pt}}l@{\\hspace{12pt}}l@{\\hspace{12pt}}l@{\\hspace{12pt}}l@{}",
                       ("Item", "Operating condition", "Limit", "Simulated", "Status"),
                       [(r["quantity"], r["at"] or "--", r["limit"], r["value"], r["state"]) for r in readings],
                       wide=True, note=" ".join(notes)), ""]
    else:
        out += [ask("table of requirements and simulated readings: run the requirement table and make the draft again"), ""]
    out += [r"\section{Experimental Verification}\label{sec:experiment}", "",
            ask("experiments: prototype, instruments, measured waveforms and efficiency, and the comparison with the simulated "
                "values. The tool writes nothing here"), "",
            r"\section{Discussion}\label{sec:discussion}", "",
            text.get("discussion") or ask("limitations of the model and of the results"), "",
            r"\section{Conclusion}\label{sec:conclusion}", "", text.get("conclusion") or ask("conclusion"), "",
            r"\section*{Acknowledgment}", "",
            ask("funding, and the disclosure IEEE asks for when AI wrote text, figures or code: which system, which sections, "
                "to what extent" + (r". Fig.~\ref{fig:scene} was laid out by a language model and set by a program. It is not a generated image"
                                    if scene else "")), ""]
    if refs:
        out += [r"\bibliographystyle{IEEEtran}", r"\bibliography{refs}", ""]
    else:
        out += ["% No references were given. Put them in refs.bib, cite them, and add:",
                r"% \bibliographystyle{IEEEtran}", r"% \bibliography{refs}", ""]
    return "\n".join([*out, r"\end{document}", ""])


# ---- typesetting ------------------------------------------------------------------------------------
def typeset(source: Path, target: Path) -> str | None:
    """Compile the draft; None when done, else why there is no PDF. The zip does not depend on it."""
    from .runtime import find_tool, latex_environment
    engines = list(dict.fromkeys(e for e in (find_tool("pdflatex"), shutil.which("pdflatex")) if e))
    if not engines:
        return "这台电脑没有 pdflatex。压缩包可以直接传到 Overleaf 编译"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    why = ""
    for engine in engines:
        # the draft contains text given from outside: no shell, and no file outside its own folder
        env = {**(latex_environment(engine) or os.environ), "openin_any": "p", "openout_any": "p", "shell_escape": "f"}
        run = lambda *cmd, cwd: subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, errors="replace",
                                               timeout=300, creationflags=flags)
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "paper"
            shutil.copytree(source, work)
            latex = (engine, "-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error", "main.tex")
            first = run(*latex, cwd=work)
            log = (work / "main.log").read_text(encoding="utf-8", errors="replace") if (work / "main.log").is_file() else first.stdout
            if first.returncode:
                if missing := re.search(r"File `([^']+\.(?:cls|sty))' not found", log):
                    why = (f"这台电脑的 LaTeX 里没有 {missing[1]}（随软件附带的精简 LaTeX 只管画图）。"
                           "压缩包可以直接传到 Overleaf 编译，或装一份完整的 TeX Live 或 MiKTeX 后重试")
                    continue
                lines = log.splitlines()
                raise DraftError("初稿编译失败：\n" + "\n".join(
                    next(("\n".join(lines[i:i + 6]) for i, line in enumerate(lines) if line.startswith("!")), log[-600:]).splitlines()))
            if (work / "refs.bib").is_file():
                bibtex = shutil.which("bibtex", path=str(Path(engine).parent)) or shutil.which("bibtex")
                if bibtex:
                    done = run(bibtex, "main", cwd=work)
                    if done.returncode:
                        raise DraftError("参考文献编译失败：\n" + done.stdout[-600:])
                else:
                    why = "这台电脑没有 bibtex，PDF 里的引用显示为问号；传到 Overleaf 编译就正常"
            for _ in range(2):
                run(*latex, cwd=work)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(work / "main.pdf", target)
            return why or None
    return why


def bundle(source: Path, target: Path) -> Path:
    """The zip Overleaf takes: main.tex at its root, the same bytes for the same draft."""
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for file in sorted(p for p in source.rglob("*") if p.is_file()):
            info = zipfile.ZipInfo(file.relative_to(source).as_posix(), (2020, 1, 1, 0, 0, 0))
            info.compress_type, info.external_attr = zipfile.ZIP_DEFLATED, 0o644 << 16
            z.writestr(info, file.read_bytes())
    return target


def _references(given) -> tuple[str, set[str]]:
    if given is None or not str(given).strip():
        return "", set()
    text = bibliography(str(given).strip() + "\n")
    keys = re.findall(r"@\w+\s*\{\s*([^,\s]+)\s*,", text)
    if not keys:
        raise DraftError("references 需为 BibTeX 条目，如 @article{key, author = {...}, ...}")
    if twice := sorted({k for k in keys if keys.count(k) > 1}):
        raise DraftError(f"参考文献的键重复：{'、'.join(twice)}")
    return text, set(keys)


def _panels(draft: Draft, given: list[dict] | None, folders: list[Path], agree) -> list[dict]:
    from .figure_composition import source_table
    from .overview_plan import collect
    if given is None:
        taken, left = collect(folders, draft.path.parent, agree, lambda table, folder: _other_design(agree, table, folder), spectra=True)
        draft.left += [{"what": item["figure"], "why": item["why"]} for item in left]
        out = []
        for i, panel in enumerate(taken, 1):
            if has_wide(panel["caption"]):
                box = draft.ask(f"caption of waveform {i}")
                out.append({**panel, "caption": box, "short": f"Waveforms {i}", "asked": True})
            else:
                words = panel["caption"][:1].upper() + panel["caption"][1:]
                out.append({**panel, "caption": to_tex(words), "short": words, "asked": True})
        return out
    out, refs = [], set()
    for i, item in enumerate(given, 1):
        if not isinstance(item, dict) or set(item) - {"source", "caption", "short", "text", "channels", "window", "ref", "in_overview"} \
                or not all(isinstance(item.get(k), str) and item[k].strip() for k in ("source", "caption")):
            raise DraftError(f"第 {i} 幅波形要写 source 和 caption，可加 short（放进总览图时的短标题）、text、channels、window、"
                             "ref（正文引用它用的名字）、in_overview（true：放进总览图，不再单独成图）")
        if (ref := item.get("ref")) is not None:
            if not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", ref) or re.fullmatch(
                    r"(wave|overview|circuit|control|modes|scene)\d*", ref):
                raise DraftError(f"第 {i} 幅波形的 ref 用字母开头，只含字母、数字和连字符，如 surge（正文写 \\ref{{fig:surge}}）；"
                                 "wave1、overview、circuit、control、modes、scene 这类名字由工具自己用")
            if ref in refs:
                raise DraftError(f"两幅波形的 ref 都是 {ref}，请换一个")
            refs.add(ref)
        table, source = source_table(draft.raw, draft.path, {"kind": "waveform", "source": item["source"]}, draft.profile)
        spectrum = isinstance(table.get("waveform"), dict) and "spectrum" in table["waveform"]
        if not isinstance(table.get("waveform"), dict):
            raise DraftError(f"第 {i} 幅波形 {item['source']} 不是导出的波形图或谐波图")
        if spectrum and (item.get("channels") or item.get("window")):
            raise DraftError(f"第 {i} 幅是谐波图，不能再选 channels 和 window：它的取样窗口在导出时就定了")
        if why := _other_design(agree, table, Path(source).parent):
            raise DraftError(f"第 {i} 幅波形“{item['caption']}”不能放进这篇稿子：{why}")
        if item.get("in_overview") not in (None, True, False):
            raise DraftError(f"第 {i} 幅波形的 in_overview 只能写 true 或 false")
        if spectrum and item.get("in_overview"):
            raise DraftError(f"第 {i} 幅是谐波图，不能放进总览图：去掉 in_overview，它单独成图")
        if item.get("short"):
            prose(item["short"], f"第 {i} 幅波形的短标题", draft.numbers.printed)       # set by the overview, with the same commands
        short = item.get("short") or re.split(r"\.(?!\d)|[,;(]", re.sub(r"\\val\{[^}]*\}|\$[^$]*\$|\\\w+", "", item["caption"]))[0].strip()
        short = re.sub(r"(\$[^$]*\$)|(?<!\\)([%&#_])", lambda m: m[1] or "\\" + m[2], short)      # the overview sets it as TeX
        out.append({**item, "short": short or f"Waveforms {i}"})
    return out


def _seen(draft: Draft, panels: list[dict]) -> None:
    """Supply and load in the windows of the waveform figures; their records may give the accents their small curves.

    Never those of a quick screening: its mark stands in the waveform figure, and a curve taken out of it would reach
    the circuit or the controller without one."""
    from .figure_composition import source_table
    from .waveform_source import unaccepted
    looked = []
    for panel in panels:
        table, source = source_table(draft.raw, draft.path, {"kind": "waveform", "source": panel["source"]}, draft.profile)
        window = panel.get("window") or table["waveform"].get("window")
        if window:
            draft.ran(table, window)
            if draft.dress and unaccepted(table["waveform"]):
                looked.append(panel["source"])
            elif draft.dress and isinstance(table["waveform"].get("source"), str):
                draft.dress.records.append(((Path(source).parent / table["waveform"]["source"]).resolve(), window))
    if looked:
        draft.dress.notes.append(("主电路图和控制图的小波形", f"{'、'.join(looked)} 来自快速筛查，还没有验收，没有用它画小波形和负载突变；波形图本身照排，带筛查说明"))


def compose(raw: dict, profile: str, path, target: Path, *, name: str = "paper", title: str | None = None,
            sections: dict | None = None, waveforms: list[dict] | None = None, results: list | None = None,
            references: str | None = None, numbers: dict | None = None, overview: bool | None = None, style: str | None = None,
            figures: list[dict] | None = None, columns: dict[str, int] | None = None, folders: list[Path] = (),
            lines: Path | None = None, look: str | None = None) -> dict:
    """Write the draft into the new folder ``target``: source/, <name>_Overleaf.zip and <name>.pdf.

    ``lines``: a result of polish_control_figure; the controller is drawn as there, in the overview and on its own.

    ``overview`` None puts the overview page in where the converter needs it, and says why; True and False decide.

    ``waveforms`` / ``results`` None takes those of ``folders`` that belong to this very circuit; ``figures``: figures of
    draw_in_style and a scene figure, by their receipts (paper_figures); ``columns``: {"circuit", "control": 1 or 2},
    the width of the figures the program draws, which it chooses itself where nothing is said.

    ``look``: "accents" or "tints" for the main circuit and the control figure (``paper_look``)."""
    from . import paper_look
    from .overview_plan import Agreement
    from .style_presets import of, sheet
    if not isinstance(raw, dict) or raw.get("kind") == "control" or not (raw.get("elements") or raw.get("modules")):
        raise DraftError("论文初稿从主电路工程生成；请传主电路，控制图放在它的 closed_loop.control 里")
    if not re.fullmatch(r"[\w-]+", name):
        raise DraftError("name 只能包含文字、数字、下划线与连字符")
    sections = dict(sections or {})
    for key in sections:
        if key in RESERVED:
            raise DraftError(f"{RESERVED[key]}由作者自己写，初稿里固定留空，不能代写")
        if key not in SECTIONS:
            raise DraftError(f"sections 没有 {key} 这一节；可用 {'、'.join(SECTIONS)}")
    columns = dict(columns or {})
    if columns.keys() - {"circuit", "control"} or any(v not in (1, 2) for v in columns.values()):
        raise DraftError("columns 写 {\"control\": 1 或 2, \"circuit\": 1 或 2}：1 单栏，2 双栏；波形图的宽度在导出时用 profile 定")
    path, target = Path(path), Path(target)
    bib, known = _references(references)
    from .polished_lines import applied
    given, raw = raw, _english(applied(raw, lines, profile) if lines else raw)         # results are compared with the project itself
    draft = Draft(raw, profile, path)
    look, whose = paper_look.chosen(raw, style, look)
    if look == paper_look.ACCENTS:
        style = style if style is not None or of(raw) else paper_look.PRESET      # accents, controller and curves in the colours of one preset
        draft.dress = paper_look.Dress(raw, profile, path, style, list(folders), target.parent / paper_look.STORE)
    view, _ = sheet(raw, profile)
    agree = Agreement(given, profile, path.parent)
    rows, timing = _parameters(draft, view), _timing(draft, view)
    control = _controller(raw, path)
    settings = _settings(draft, control)
    files = _reports(folders) if results is None else _ordered([Path(f) for f in results])
    estimates, files = [f for f in files if f.name == ESTIMATE], [f for f in files if f.name != ESTIMATE]
    readings = _readings(draft, files, path.parent.resolve(), agree, estimates)
    if results is not None and not readings and files:
        raise DraftError("给的结果文件都不能用：" + "；".join(f"{i['what']}：{i['why']}" for i in draft.left))
    for key, item in (numbers or {}).items():
        if not KEY.fullmatch(key) or not isinstance(item, dict) or not all(
                isinstance(item.get(k), str) and item[k].strip() for k in ("text", "source")):
            raise DraftError(f"numbers.{key} 要写 text（印出来的样子）和 source（出处）；键以字母开头")
        if key in draft.numbers.items:
            raise DraftError(f"numbers.{key} 和工程里的数值同名，请换一个键")
        text, own = prose(item["text"], f"numbers.{key}.text", {})
        for number in own:          # its source is given beside it
            text = text.replace(rf"\unsourced{{{number}}}", number, 1)
        draft.numbers.add(key, text, " ".join(item["source"].split()))
    panels = _panels(draft, waveforms, folders, agree)
    styled = paper_figures.read(figures, given, lambda table, folder: _other_design(agree, table, folder))
    own = {f["stands_for"] for f in styled}
    if taken := [k for k in columns if own & {k, "overview"}]:
        raise DraftError(f"columns 的 {'、'.join(taken)} 已经用 figures 里的图代替：把 columns 写进 figures 的那一项")
    _seen(draft, panels)
    rows = _ranges(draft, rows)
    for i, item in enumerate(styled, 1):
        if item["figure"] == "scene":
            draft.scene = paper_figures.scene_numbers(item, draft.numbers.items, f"figures 第 {i} 张")
    target.mkdir(parents=True)
    try:
        return {**_write(draft, target, name, title, sections, bib, known, panels, rows, timing, settings, readings, overview, style, styled, columns),
                "look": {"look": look, "name": paper_look.LOOKS[look], "why": whose}}
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)      # this call made the folder; half a draft helps nobody
        raise


def publish(raw: dict, profile: str, path, output_dir: Path, *, name: str = "paper", **given) -> dict:
    """``compose`` into a folder of its own below ``output_dir``; an earlier draft, perhaps edited since, is never touched."""
    home, target, k = Path(output_dir) / FOLDER, Path(output_dir) / FOLDER / str(name), 2
    while target.exists():
        target, k = home / f"{name}-{k}", k + 1
    return compose(raw, profile, path, target, name=name, **given)


def _write(draft: Draft, target: Path, name: str, title, sections: dict, bib: str, known: set[str], panels: list[dict],
           rows, timing, settings, readings, overview: bool | None, style, styled: list[dict] = (), columns: dict | None = None) -> dict:
    source = target / "source"
    inside = [(i, p) for i, p in enumerate(panels, 1) if p.get("in_overview")]
    drawing = _drawings(draft, source / "figures", overview, inside, style, {f["stands_for"]: f for f in styled if f["stands_for"]}, columns or {},
                        bool(rows) and (bool(settings) or not _guards(draft.raw, "en")))
    drawn, draft.figures = draft.figures, []
    here = [f for f in drawn if f.get("inside")]
    if inside and not here:
        draft.skip("、".join(p["short"] for _, p in inside), "总览图没有放，这几幅波形单独成图")
    # a waveform is printed once: in the overview or as a figure of its own
    _waves(draft, source / "figures", [(i, p) for i, p in enumerate(panels, 1) if not here or not p.get("in_overview")], style)
    waves, draft.figures = [*here, *draft.figures], [f for f in drawn if not f.get("inside")]
    for item in (f for f in styled if not f["stands_for"]):
        if item["figure"] == "scene":
            _styled(draft, source / "figures", item, "scene", r"Fig.~\ref{fig:scene} shows the application of the converter.")
            draft.figures.insert(0, draft.figures.pop())        # Fig. 1
            continue
        k = 1 + sum(re.fullmatch(rf"{item['figure']}\d*", f["name"]) is not None for f in draft.figures)
        label = item["figure"] + (str(k) if k > 1 else "")
        _styled(draft, source / "figures", item, label, rf"Fig.~\ref{{fig:{label}}} shows the "
                + ("operating modes." if item["figure"] == "modes" else "main circuit with its controller." if item["controlled"] else "main circuit."))
    draft.figures += waves
    _setup(draft)      # states max_step before the prose may use it
    text = {}
    for key, value in sections.items():
        if value is None or not str(value).strip():
            continue
        text[key], loose = prose(value, f"sections.{key}", draft.numbers.printed)
        if loose:
            draft.loose[key] = loose
    shown = None
    if title:
        shown, loose = prose(title, "title", draft.numbers.printed)
        if loose:
            draft.loose["title"] = loose
    written = " ".join([*text.values(), shown or "", *(f["caption"] + f.get("more", "") for f in draft.figures)])
    for end, (own, runs) in draft.apart.items():
        if rf"\val{{{end}}}" in written:
            draft.skip(rf"正文里的 \val{{{end}}}", f"印的是工程现在的设定 {own}，稿子里的波形和读数取自 {runs}；"
                                                  rf"要写全部工况的范围，用 \val{{{end}.runs}}")
    numbered = sorted({m for t in text.values() for m in re.findall(r"\\ref\{fig:(wave\d+)\}", t)})
    if numbered and len(waves) > 1:
        cites = "、".join(rf"\ref{{fig:{n}}}" for n in numbered)
        draft.skip(f"正文里的 {cites}",
                   "按序号引用，以后调换波形的先后，正文会指到另一幅图；给那几幅波形写 ref（如 surge），正文改用 \\ref{fig:surge}")
    cited = [c for t in [*text.values(), *(f["sentence"] for f in draft.figures)] for c in citations(t)]
    if missing := sorted(set(cited) - known):
        raise DraftError(f"正文引用了参考文献里没有的 {'、'.join(missing)}；请在 references 里给出条目，不要编造")
    tex = _document_tex(draft, shown, text, drawing, rows, timing, settings, readings, bool(cited))
    body = tex.split(r"\begin{document}", 1)[1]
    there = re.findall(r"\\(?:label|partlabel\{[^}]*\})\{([^}]*)\}", body)
    if lost := sorted(set(re.findall(r"\\(?:eq|page)?ref\{([^}]*)\}", body)) - set(there)):
        raise DraftError(f"正文引用了稿子里没有的 {'、'.join(lost)}，印出来是“??”："
                         + ("指标读数表要先跑指标表仿真才有；" if "tab:readings" in lost else "") + f"可以引用的有 {'、'.join(there)}")
    (source / "main.tex").write_text(tex, encoding="utf-8")
    (source / "numbers.tex").write_text(draft.numbers.tex(), encoding="utf-8")
    if bib:
        (source / "refs.bib").write_text(bib, encoding="utf-8")
    zipped = bundle(source, target / f"{name}_Overleaf.zip")
    pdf = target / f"{name}.pdf"
    why = typeset(source, pdf)
    return {"folder": str(target), "source": str(source), "zip": str(zipped), "pdf": str(pdf) if pdf.is_file() else None,
            "pdf_note": why, "figures": [{**{k: f[k] for k in ("name", "caption", "wide")}, "ref": f["label"], **({"inside": f["inside"]} if f.get("inside") else {})}
                                             for f in draft.figures], "overview": draft.page,
            "numbers": {k: {"text": t, "source": s} for k, (t, s) in draft.numbers.items.items()},
            "readings": [{k: r[k] for k in ("indicator", "quantity", "condition", "state", "why", "file")} for r in readings],
            "author_to_complete": list(dict.fromkeys(draft.todo)), "numbers_without_source": draft.loose,
            **({"scene": {**draft.scene, "not_checked": paper_figures.SCENE_UNCHECKED}} if any(f["name"] == "scene" for f in draft.figures) else {}),
            "references_not_cited": sorted(known - set(cited)), "left_out": draft.left}
