"""A drawing style read off a reference picture (画法表).

The table holds how a figure is drawn and nothing about what it shows: line widths, colours and
what they stand for, how idle parts fade, frames, lettering, axes.  A model looks at the picture,
measures single spots with ``picture_style`` and fills the fields in; ``mode_sheet``,
``joint_sheet`` and ``key_waveforms`` then draw the project's own circuit, controller and records
that way.  No field can name a part, a connection, a value or a curve, so nothing of the picture's
content can reach the figure.

Every field is declared once here (type, limits, default, how to read it off a picture).  The
checker, the defaults and the guide the model reads are made from the declaration.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import math
import re
from typing import Any

FORMAT = "circuit-drawer.drawing-style/1"
HEX = re.compile(r"#[0-9a-fA-F]{6}")


class StyleError(ValueError):
    """A style table that cannot be drawn; the text says which field and what it accepts."""


@dataclass(frozen=True)
class Field:
    kind: str                       # number | choice | color | colors | flag | choices | dashes
    default: Any
    doc: str
    low: float = 0
    high: float = 0
    values: tuple[str, ...] = ()
    none: bool = False              # "none" (or null) switches it off

    def check(self, value: Any, where: str) -> Any:
        if self.none and value in (None, "none"):
            return None
        if self.kind == "number":
            if type(value) not in (int, float) or not math.isfinite(value) or not self.low <= value <= self.high:
                raise StyleError(f"{where} 须为 {self.low:g}～{self.high:g} 的数，收到 {value!r}")
            return float(value)
        if self.kind == "flag":
            if not isinstance(value, bool):
                raise StyleError(f"{where} 须为 true 或 false")
            return value
        if self.kind == "choice":
            if value not in self.values:
                raise StyleError(f"{where} 可选 {'、'.join(self.values)}，收到 {value!r}")
            return value
        if self.kind == "color":
            if not isinstance(value, str) or not HEX.fullmatch(value):
                raise StyleError(f"{where} 须写成 #rrggbb，收到 {value!r}")
            return value.lower()
        items = [value] if isinstance(value, str) else value
        if not isinstance(items, list) or not 1 <= len(items) <= 12:
            raise StyleError(f"{where} 须为 1～12 项的列表")
        if self.kind == "colors":
            return [Field("color", None, "").check(v, f"{where}[{i}]") for i, v in enumerate(items)]
        for i, v in enumerate(items):
            if v not in self.values:
                raise StyleError(f"{where}[{i}] 可选 {'、'.join(self.values)}，收到 {v!r}")
        return list(items) if self.kind == "dashes" else list(dict.fromkeys(items))

    def accepts(self) -> str:
        text = {"number": f"{self.low:g}..{self.high:g}", "choice": " | ".join(self.values), "color": "#rrggbb",
                "colors": "list of #rrggbb", "flag": "true | false", "choices": "list of " + ", ".join(self.values),
                "dashes": "list of " + ", ".join(self.values)}[self.kind]
        return text + (" | none" if self.none else "")


def num(default, low, high, doc, none=False):
    return Field("number", default, doc, low, high, none=none)


def pick(default, values, doc, none=False):
    return Field("choice", default, doc, values=tuple(values), none=none)


def ink(default, doc, none=False):
    return Field("color", default, doc, none=none)


def inks(default, doc, none=False):
    return Field("colors", default, doc, none=none)


def flag(default, doc):
    return Field("flag", default, doc)


DASHES = ("solid", "dashed", "dotted", "dashdot")
HEADS = ("triangle", "stealth", "open")
LETTERING = ("normal", "italic", "bold", "bold-italic")
FAMILIES = ("times", "computer-modern", "helvetica", "courier")

SECTIONS: dict[str, tuple[str, dict[str, Field]]] = {
    "text": ("lettering of the whole figure", {
        "family": pick("times", FAMILIES, "serif journal face = times; thin LaTeX serif = computer-modern; sans = helvetica; typewriter = courier"),
        "size_pt": num(8, 5, 14, "size of the part names as printed"),
        "bold": flag(False, "the part names are bold"),
    }),
    "circuit": ("the main circuit in every figure", {
        "line_pt": num(.6, .2, 3, "width of an ordinary wire"),
        "color": ink("#000000", "colour of wires and symbols"),
        "dot_pt": num(1.2, .4, 4, "radius of a junction dot"),
        "symbol_scale": num(1, .5, 1.6, "symbol size against the lettering; 1 is this program's own"),
        "coils": pick("turns", ("turns", "block"), "inductors and transformer windings: turns of wire, or a solid bar"),
        "core": pick("lines", ("lines", "dashed"), "core of a transformer: two lines, or one dashed line", none=True),
        "transformer_fill": ink(None, "tinted ground behind the windings and core of a transformer", none=True),
        "source_fill": inks(None, "circuit alone or with controller: fills of the round voltage sources, in turn from the top; "
                            "the sources of a three-phase set take one each", none=True),
    }),
    "path": ("operating modes: how the current path is shown", {
        "place": pick("on", ("on", "beside", "wire"), "on = a thick line laid over wires and parts; beside = a line running next to the wire; "
                      "wire = no extra line, the conducting wires themselves change width or colour", none=True),
        "width_pt": num(2.7, .3, 6, "width of that line"),
        "colors": inks(["#c8102e"], "its colours, in the order color_by asks for them"),
        "color_by": pick("state", ("one", "state", "mode", "loop"), "what a colour stands for: one = no meaning; state = which switches conduct; "
                         "mode = every panel its own; loop = every current loop its own"),
        "commutation_color": ink(None, "colour of the intervals in which only switch capacitances carry the current", none=True),
        "dash": pick("solid", DASHES, "line style of the path"),
        "commutation_dash": pick("solid", DASHES, "line style of the path through switch capacitances"),
        "head": pick("triangle", HEADS, "arrowhead: triangle = filled, stealth = filled with a notch, open = two strokes", none=True),
        "head_pt": num(6.5, 2, 16, "length of the arrowhead"),
        "heads": pick("end", ("end", "middle", "along"), "where arrowheads sit: at the end of each piece, in the middle of it, or repeated along it"),
        "spacing_mm": num(9, 3, 40, "distance between repeated arrowheads"),
        "offset_mm": num(1.4, .4, 5, "beside: distance from the wire"),
        "halo_pt": num(.9, 0, 3, "on: white edge that keeps the path clear of what it crosses"),
        "loops": pick("all", ("all", "switched"), "switched = only the loops through a switch get the path, the others are just drawn active"),
        "breaks": Field("choices", ["source", "transformer"], "parts the path stops at instead of running over them",
                        values=("source", "load", "transformer", "inductor", "capacitor", "switch"), none=True),
        "label": flag(False, "print the current's name next to the path"),
    }),
    "active": ("operating modes: conducting parts", {
        "color": ink("#000000", "colour of conducting wires and symbols"),
        "line_pt": num(None, .2, 4, "their line width; none = as an ordinary wire", none=True),
        "whole_switch": flag(False, "a switch that takes part stays active with its diode and capacitance, whichever of them conducts"),
    }),
    "inactive": ("operating modes: idle parts", {
        "color": ink("#bfbfbf", "colour of idle wires and symbols; the same as active if the picture does not fade them"),
        "labels": flag(False, "the names of idle parts fade as well"),
    }),
    "switch": ("operating modes, and circuit with controller when it is composed freely (content.arrangement): how a switch is drawn", {
        "shows": Field("choices", None, "drawn as parts of their own beside each switch: its body diode, its output capacitance",
                       values=("diode", "capacitance"), none=True),
        "node_mark": flag(False, "small step sign for the level of the switch node in each panel"),
    }),
    "caption": ("operating modes: the title of a panel", {
        "place": pick("below", ("below", "above", "tag"), "tag = a filled box in the top left corner", none=True),
        "number": flag(True, "(a), (b), ... in front"),
        "style": pick("normal", LETTERING, "lettering"),
        "color": ink("#000000", "colour of the title"),
        "fill": ink("#dbe8f5", "tag: fill of the box"),
        "size_pt": num(8, 5, 14, "size of the title"),
        "states": flag(False, "a line under the circuit that names the conducting devices"),
    }),
    "sheet": ("operating modes: the arrangement of the panels", {
        "width_cm": num(18.1, 6, 30, "printed width of the whole figure (IEEE: 8.8 one column, 18.1 two)"),
        "columns": num(2, 1, 4, "panels side by side"),
        "gap_mm": num(5, 0, 20, "space between panels"),
    }),
    "frames": ("blocks around parts of the circuit", {
        "fill": inks(None, "fills in turn", none=True),
        "border": pick("dashed", DASHES, "edge line", none=True),
        "border_colors": inks(["#5b2d91", "#c0262d", "#0f766e"], "colours of the edges in turn"),
        "border_pt": num(1.1, .2, 3, "width of the edge"),
        "corner_mm": num(0, 0, 6, "corner radius, 0 = square"),
        "shadow": flag(False, "soft shadow under the block"),
        "title": pick("above", ("above", "inside", "inside-bottom", "tag"), "above the frame, or inside it at the top or the bottom; tag = in a small "
                      "box of its own at the top, inside", none=True),
        "title_align": pick("center", ("left", "center", "right"), "where along that edge; a title in a corner is left or right"),
        "title_color": ink(None, "none = the colour of the frame's own edge", none=True),
        "title_style": pick("italic", LETTERING, "lettering"),
        "title_pt": num(10, 5, 16, "size of the title"),
        "title_fill": ink("#ffffff", "tag: fill of the box behind the title"),
        "title_border": ink(None, "tag: its edge; none = the colour of the frame", none=True),
        "title_corner_mm": num(.8, 0, 3, "tag: its corner radius"),
        "control": flag(False, "the controller sits in a frame of its own"),
    }),
    "signals": ("circuit and controller in one figure: the signal lines", {
        "colors": inks(["#2a55b0", "#17a34a", "#e8742a", "#c0262d", "#c99700", "#5b2d91"],
                       "one colour per measured quantity, from the sensor to the block that uses it; one entry = all alike"),
        "other": ink("#000000", "every other line of the controller"),
        "gate": ink("#000000", "drive signals"),
        "line_pt": num(1.0, .2, 3, "width of a signal line"),
        "head": pick("triangle", HEADS, "arrowhead"),
        "head_pt": num(5.5, 2, 12, "its length"),
        "sensor": pick("ring", ("ring", "dot"), "current sensor: a ring around the wire, or a plain dot on it"),
        "label_style": pick("normal", LETTERING, "lettering of the names of measured quantities"),
        "label_colored": flag(True, "a name has the colour of its line"),
        "crossing": pick("hop", ("hop", "plain"), "where two unconnected lines cross: a small arch, or straight across"),
        "link": pick("auto", ("auto", "line", "name"), "sensor to block and controller to switch: a drawn line, or the same "
                     "name at both ends; auto = lines as long as they hardly cross anything"),
    }),
    "blocks": ("circuit and controller in one figure: the function blocks", {
        "fill": inks(None, "one fill = all alike; several = one per kind of block (regulator, limiter, modulation, other)", none=True),
        "border": ink("#000000", "edge colour", none=True),
        "border_pt": num(1.0, .2, 3, "edge width"),
        "corner_mm": num(0, 0, 4, "corner radius"),
        "shadow": flag(False, "soft shadow"),
        "style": pick("bold", LETTERING, "lettering in the blocks"),
        "second": pick("normal", LETTERING, "lettering of the second line of a block, the smaller one"),
    }),
    "flow": ("circuit, with or without the controller: power-flow arrows beside it", {
        "colors": inks(["#2f6690", "#d9822b", "#3a7d44"], "the arrows in turn"),
        "width_pt": num(2.4, .4, 8, "width of the shaft"),
        "head": pick("stealth", HEADS, "arrowhead"),
        "head_pt": num(7, 3, 20, "its length"),
        "text": pick("beside", ("beside", "inline"), "its name: beside the arrow, or in a gap in the middle of it"),
        "text_style": pick("bold", LETTERING, "lettering"),
        "text_pt": num(8, 5, 16, "size of the name"),
        "text_colored": flag(True, "the name has the colour of the arrow"),
    }),
    "waves": ("key waveforms", {
        "width_cm": num(8.8, 6, 20, "printed width of the figure"),
        "row_cm": num(1.5, .6, 5, "height of one axis"),
        "axis_color": ink("#000000", "axes"),
        "axis_pt": num(.8, .2, 2, "their width"),
        "axis_head": pick("triangle", HEADS, "arrowheads of the axes and dimension arrows", none=True),
        "upright_axis": flag(True, "an upright axis at the left"),
        "time_name": pick(None, ("last", "every"), "the letter t at the end of the lowest axis, or of every axis", none=True),
        "periods": num(1, 1, 3, "switching periods side by side in one panel"),
        "curve_pt": num(1.1, .3, 3, "width of a curve"),
        "colors": inks(["#c0262d", "#2a55b0", "#17a34a", "#e8742a", "#5b2d91", "#8a6d00"], "curves in turn"),
        "dashes": Field("dashes", ["solid"], "line styles of the curves in turn", values=DASHES),
        "label": pick("left", ("left", "curve"), "names of the curves left of the axis, or beside the curve at its right end"),
        "label_sample": flag(False, "a piece of the curve's own line under its name"),
        "label_colored": flag(False, "a name has the colour of its curve"),
        "label_style": pick("normal", LETTERING, "lettering of the names"),
        "gates": pick("line", ("line", "filled", "boxed"), "drive signals: a line, solid blocks, or outlined blocks with the name inside"),
        "gate_colors": inks(["#c0262d", "#2a55b0"], "drive signals in turn"),
        "conduction": pick("boxed", ("line", "filled", "boxed"), "conduction intervals of a device, the same choice"),
        "conduction_dash": pick("dashed", DASHES, "edge of an outlined conduction block"),
        "instant_color": ink("#9a9a9a", "upright lines at the switching instants", none=True),
        "instant_dash": pick("dashed", DASHES, "their line style"),
        "instant_pt": num(.5, .1, 2, "their width"),
        "instant_label": pick("below", ("below", "above"), "where t0, t1, ... stand", none=True),
        "instant_label_color": ink("#000000", "their colour"),
        "interval_fills": inks(None, "tints of the intervals between instants, in turn", none=True),
        "interval_titles": flag(False, "names of the intervals over the top axis"),
        "interval_bar": flag(False, "a bar with end marks over the top axis that names the intervals"),
        "fill_under": num(0, 0, .8, "tint between a curve and its axis, as an opacity"),
        "dimension_color": ink("#000000", "dimension arrows for the period and named spans", none=True),
        "panel_fills": inks(None, "tint behind each operating point, in turn", none=True),
        "panel_tag": ink(None, "fill of the box that names an operating point", none=True),
        "columns": num(1, 1, 3, "operating points side by side"),
        "ground": ink(None, "ground of the plotting area; with it every axis stands in a thin frame", none=True),
        "grid_color": ink(None, "with ground: faint upright lines, one every quarter period", none=True),
        "label_fill": ink(None, "fill of a small rounded box behind the name of a curve", none=True),
        "label_border": ink(None, "edge of that box; none = the colour of the curve", none=True),
        "label_corner_mm": num(.8, 0, 3, "its corner radius"),
    }),
    "page": ("an overview page: circuit, control and waveforms on one page", {
        "waves": pick(None, ("right", "left", "below"), "where the curves stand against the circuit; none = whichever makes the better page", none=True),
        "per_row": num(None, 1, 4, "curves side by side when they stand below; none = as many as fit well", none=True),
        "control": pick(None, ("below", "right"), "where the function blocks stand against the circuit; none = under it, joined to it where that works", none=True),
        "zones": pick(None, ("groups", "each"), "frames or tinted areas that divide the page: groups = one round circuit with control and one round all "
                      "waveforms; each = one round every drawing; none = nothing round them", none=True),
        "fill": inks(None, "ground of the zones in turn; a dark one is made pale, black lines stand on it", none=True),
        "border": ink("#9aa5b1", "edge of the zones", none=True),
        "border_pt": num(.7, .2, 3, "its width"),
        "dash": pick("solid", DASHES, "its line style"),
        "corner_mm": num(1.5, 0, 6, "corner radius of the zones"),
        "shadow": flag(False, "the zones have a shadow"),
        "title": pick("below", ("below", "above", "side"), "the names: under each drawing, over it, or of the zones and running up along the left edge"),
        "title_style": pick("normal", LETTERING, "lettering of the names"),
        "title_color": ink(None, "their colour; none = the dark colour of the page", none=True),
        "letters": flag(True, "(a), (b), ... before the names"),
    }),
    "shared": ("what all figures of the set have in common, whatever they show; fields left out are taken from the sections above", {
        "colors": inks(["#2f6690"], "the colours that tell things apart, the most used one first; not the greys and not the black"),
        "accent": ink("#c8553d", "the one colour that says look here: a limit, the current path, the part the paper is about"),
        "ink": ink("#000000", "the dark colour of lines, axes and ordinary words"),
        "soft": ink("#9aa5b1", "the grey of secondary lines"),
        "tints": inks(["#e4eef5"], "pale fills behind groups of things"),
        "ground": ink(None, "ground of plotting areas; none = the paper", none=True),
        "grid": ink("#e5e5e5", "grid lines"),
        "ramp": inks(["#c8553d", "#2f6690"], "colours from the lowest to the highest value of a surface or colour bar"),
        "line_pt": num(.6, .2, 3, "width of an ordinary line as printed"),
        "corner_mm": num(1.5, 0, 6, "corner radius of filled areas; 0 = square"),
        "shadow": flag(False, "filled areas have a soft shadow"),
        "tag_fill": ink(None, "fill of the small boxes that names stand in; none = names stand free", none=True),
        "tag_border": ink(None, "edge of those boxes; none = the colour of the thing named", none=True),
        "tag_corner_mm": num(1, 0, 4, "their corner radius"),
        "look": pick(None, ("accents", "tints"), "how circuit and controller are filled: accents = current and voltage arrows, a thick power path, small waves on "
                     "the drawing; tints = coloured areas or frames behind groups of parts; none = the picture shows neither, or no circuit", none=True),
    }),
}
NOTES = {"name": "short name of the style", "source": "the picture it was read from: paper, figure number, address"}


# Which groups a figure uses, for a guide no longer than it has to be.
USED = {"modes": ["text", "circuit", "path", "active", "inactive", "switch", "caption", "sheet"],
        "system": ["text", "circuit", "frames", "flow", "signals", "blocks", "switch", "sheet"],
        "waves": ["text", "waves"], "overview": ["page"]}
# A table speaks for one figure and has every section, or for a whole set (figure_family) and then has these two as well.
OF_A_SET = ("shared",)


# The style that comes with the program, for a figure without a reference picture: pale tints without a border,
# rounded and shaded, one colour a quantity.  examples/drawing_style/three_figures.style.json is the same table.
HOUSE = "house"
_HOUSE = {
    "format": FORMAT, "name": HOUSE, "source": "程序自带，不取自任何论文",
    "text": {"family": "times", "size_pt": 8}, "circuit": {"line_pt": .6, "color": "#1f2933"},
    "path": {"place": "on", "width_pt": 2, "colors": ["#c8553d", "#2f6690"], "color_by": "state", "head": "stealth", "head_pt": 6.5,
             "heads": "along", "spacing_mm": 18, "halo_pt": 1, "breaks": ["source"]},
    "active": {"color": "#1f2933"}, "inactive": {"color": "#c4cad0"}, "caption": {"place": "below", "number": True, "size_pt": 8},
    "sheet": {"width_cm": 18.1, "columns": 2, "gap_mm": 6},
    "frames": {"fill": ["#e4eef5", "#eef1e6", "#f6ece4"], "border": None, "corner_mm": 1.5, "shadow": True, "title": "inside",
               "title_align": "left", "title_color": "#1f2933", "title_style": "bold", "title_pt": 8.5, "control": True},
    "signals": {"colors": ["#2f6690", "#3a7d44", "#c8553d", "#8a5a9e", "#b3781a", "#1c8c8c", "#a0436a"], "other": "#1f2933",
                "gate": "#1f2933", "line_pt": .9, "head": "stealth", "head_pt": 5, "sensor": "ring", "label_colored": True, "crossing": "hop"},
    "blocks": {"fill": ["#ffffff"], "border": "#1f2933", "border_pt": .7, "corner_mm": .8, "style": "normal"},
    "waves": {"width_cm": 8.8, "row_cm": 1.3, "periods": 2, "colors": ["#2f6690", "#c8553d", "#3a7d44"], "curve_pt": 1.1,
              "axis_head": "stealth", "gates": "filled", "gate_colors": ["#2f6690", "#c8553d"], "label_colored": True,
              "instant_color": "#9aa5b1", "instant_dash": "dashed", "time_name": "last"},
}


def house() -> dict:
    """The table of the style that comes with the program."""
    return deepcopy(_HOUSE)


def default(section: str) -> dict:
    return {key: deepcopy(field.default) for key, field in SECTIONS[section][1].items()}


def load(raw: Any) -> dict:
    """The complete, checked table; every field it leaves out takes its default."""
    if not isinstance(raw, dict):
        raise StyleError("画法表须为 JSON 对象")
    from . import chart_look, figure_family
    known = {"format", "seen", *NOTES, *SECTIONS, *chart_look.SECTIONS}
    if unknown := sorted(set(raw) - known):
        raise StyleError(f"画法表没有 {'、'.join(unknown)} 这一项；只能写画法（{'、'.join([*SECTIONS, *chart_look.SECTIONS])}），"
                         "电路、数值和波形取自工程，不写在这里")
    if raw.get("format", FORMAT) != FORMAT:
        raise StyleError(f"画法表的 format 须为 {FORMAT}")
    for name in [*SECTIONS, *chart_look.SECTIONS]:
        if not isinstance(raw.get(name, {}), dict):
            raise StyleError(f"{name} 须为对象")
    chart_look.given({name: raw[name] for name in chart_look.SECTIONS if name in raw})
    asked = raw
    if figure_family.is_family(raw):
        figure_family.seen(raw)
        _checked(raw, [name for name in SECTIONS if name in raw])       # what was read, before anything is taken from it
        raw = figure_family.spread(raw)
    out: dict[str, Any] = {"format": FORMAT}
    for key in NOTES:
        value = raw.get(key, "")
        if not isinstance(value, str) or len(value) > 300:
            raise StyleError(f"{key} 须为不超过 300 字的文字")
        out[key] = value.strip()
    if asked is not raw:
        out["seen"] = figure_family.seen(raw)
        if "shared" in raw:
            out["shared"] = {k: SECTIONS["shared"][1][k].check(v, f"shared.{k}") for k, v in raw["shared"].items()}
    out.update(_checked(raw, [name for name in SECTIONS if name not in OF_A_SET]))
    out.update({name: deepcopy(raw[name]) for name in chart_look.SECTIONS if name in raw})     # chart_look fills them in
    for section, key in (("sheet", "columns"), ("waves", "columns"), ("waves", "periods")):
        if out[section][key] != int(out[section][key]):
            raise StyleError(f"{section}.{key} 须为整数")
        out[section][key] = int(out[section][key])
    if (n := out["page"]["per_row"]) is not None:
        if n != int(n):
            raise StyleError("page.per_row 须为整数")
        out["page"]["per_row"] = int(n)
    return out


def _checked(raw: dict, names: list[str]) -> dict:
    """These sections, complete: every value checked, the defaults for what is left out."""
    out = {}
    for name in names:
        fields, given = SECTIONS[name][1], raw.get(name, {})
        if unknown := sorted(set(given) - set(fields)):
            raise StyleError(f"{name} 没有 {'、'.join(unknown)}；可用 {'、'.join(fields)}")
        out[name] = {key: field.check(given[key], f"{name}.{key}") if key in given else deepcopy(field.default)
                     for key, field in fields.items()}
    return out


def given(raw: dict) -> list[str]:
    """The fields a table sets itself, as "section.field"."""
    return [f"{name}.{key}" for name in SECTIONS if isinstance(raw.get(name), dict) for key in raw[name]]


def guide(sections: list[str] | None = None) -> dict:
    """The fields and how to read them, for the model that looks at the picture."""
    from . import chart_look
    known = {**SECTIONS, **chart_look.SECTIONS}
    wanted = sections or [name for name in SECTIONS if name not in OF_A_SET]
    if unknown := sorted(set(wanted) - set(known)):
        raise StyleError(f"没有 {'、'.join(unknown)} 这一组；可选 {'、'.join(known)}")
    return {"format": FORMAT, **NOTES,
            "sections": {name: {"about": known[name][0],
                                "fields": {key: {"accepts": f.accepts(), "default": f.default, "read": f.doc}
                                           for key, f in known[name][1].items()}} for name in wanted}}


# ---- TikZ words shared by the three figures ----------------------------------------------------
def tikz_ink(color: str) -> str:
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return f"{{rgb,255:red,{r};green,{g};blue,{b}}}"


def dash(kind: str, width_pt: float) -> str:
    """A dash pattern in proportion to its line; "" for a solid one."""
    k = max(width_pt, .5)
    return {"solid": "", "dashed": f"dash pattern=on {3.2 * k ** .5:.2f}pt off {2.2 * k ** .5:.2f}pt",
            "dotted": f"dash pattern=on {.9 * k:.2f}pt off {1.3 * k + .4:.2f}pt",
            "dashdot": f"dash pattern=on {4.5 * k ** .5:.2f}pt off {1.8 * k ** .5:.2f}pt on {.9 * k:.2f}pt off {1.8 * k ** .5:.2f}pt"}[kind]


def head(kind: str | None, length_pt: float) -> str:
    """An arrow tip for ``-{...}``; "" without one."""
    return {None: "", "triangle": f"Triangle[length={length_pt:g}pt,width={length_pt * .95:g}pt]",
            "stealth": f"Stealth[length={length_pt:g}pt,width={length_pt * .85:g}pt]",
            "open": f"Straight Barb[length={length_pt * .55:g}pt,width={length_pt:g}pt]"}[kind]


def lettered(text: str, style: str) -> str:
    """Text in one of LETTERING; mathematics keeps its own italics and turns bold with it."""
    if style in ("bold", "bold-italic"):
        text = heavy(text)
    return rf"{{\itshape {text}}}" if style in ("italic", "bold-italic") else text


TOKEN = re.compile(r"\\(?:mathrm|text|textrm|mathbf)\{([^{}\\]*)\}|(\\(?:(?:frac|sqrt|left|right|quad)(?![A-Za-z])|,|;|:|!|\s|[{}]))|(\\[A-Za-z]+)|([A-Za-z]+)|(\d+(?:\.\d+)?)|([{}_^&\s~])|(.)")


def _heavy_math(inner: str) -> str:
    """Mathematics in the bold cuts of the face; what has none (Greek, operators) is thickened as elsewhere."""
    out = []
    for m in TOKEN.finditer(inner):
        said, layout, command, letters, digits, mark, other = m.groups()
        if said is not None:
            out.append(rf"\mathbf{{{said}}}" if m[0].startswith((r"\mathrm", r"\mathbf")) else rf"\text{{\bfseries {said}}}")
        elif letters or digits:
            out.append(rf"\stylebold{{{letters}}}" if letters else rf"\mathbf{{{digits}}}")
        else:
            out.append(rf"{{\pmb{{{command or other}}}}}" if command or other else layout or mark)
    return "".join(out)


def heavy(text: str) -> str:
    """``emit.weighted`` for a figure in a borrowed style: "$u_{in}$" in the face's own bold italics."""
    from .emit import weighted
    if re.search(r"\\\(|\\(?:color|begin|overline|bar|hat|tilde|dot|vec|mathcal|mathbb|operatorname|big|Big)\b", text):
        return weighted(text, "bold")
    return r"\\".join(r"{\fontseries{bx}\selectfont " + re.sub(r"(?<!\\)\$(.+?)(?<!\\)\$", lambda m: f"${_heavy_math(m[1])}$", row) + "}"
                       for row in text.split(r"\\"))


BOLD_MATH = {"times": "{OT1}{ptm}{b}{it}", "computer-modern": "{OML}{cmm}{b}{it}", "helvetica": "{OT1}{phv}{b}{it}", "courier": "{OT1}{pcr}{b}{it}"}

# Widths of the faces against Times, for the room a text needs (Times metrics are built in).
WIDTH = {"times": 1.0, "computer-modern": 1.17, "helvetica": 1.13, "courier": 1.35}
PACKAGES = {"times": r"\usepackage{mathptmx}", "computer-modern": "\\usepackage{fix-cm}",
            "helvetica": "\\usepackage[scaled=.92]{helvet}\\renewcommand{\\familydefault}{\\sfdefault}\\usepackage[helvet]{sfmath}",
            "courier": "\\usepackage{courier}\\renewcommand{\\familydefault}{\\ttdefault}"}


def dressed(tex: str, family: str) -> str:
    """A document of ``emit.preamble`` in another face, with the arrow tips the styles use."""
    times = "\\usepackage{mathptmx}  % Times text and math\n"
    if times not in tex:
        raise StyleError("程序内部错误：文档头里没有字体一行")
    out = tex.replace(times, PACKAGES[family] + "\n" if family != "times" else times, 1)
    if "arrows.meta" not in out:
        out = out.replace(r"\usepackage{circuitikz}", "\\usepackage{circuitikz}\n\\usetikzlibrary{arrows.meta}", 1)
    if r"\stylebold{" in out:
        out = out.replace(r"\begin{document}", rf"\DeclareMathAlphabet{{\stylebold}}{BOLD_MATH[family]}" + "\n\\begin{document}", 1)
    return out
