"""What a coordinate table may contain: one declaration per field.

The validator checks element fields and annotations against these
declarations, and the AI prompt's field reference is generated from them, so
a field is declared once and the model, the validator and the docs cannot
drift apart.  Values that already have a home (palette, inks, callout styles,
source waves, simulation fields, model mappings) are imported from that
module rather than copied; the module that owns them also validates them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from .geometry import FONT_RANGE, SIZE_RANGE
from .layout import PIN_NAMES, SWITCHES, TWO_TERMINAL
from .regions import CALLOUT_DASHES
from .source_waves import POSITIONS as WAVE_POSITIONS, SCALE_RANGE as WAVE_SCALE, WAVES

ALL_KINDS = frozenset(PIN_NAMES)


@dataclass(frozen=True)
class Field:
    name: str
    type: str                                # text | bool | number | enum | ink | point
    doc: str
    values: tuple[Any, ...] = ()             # enum: the accepted literals
    range: tuple[float, float] | None = None  # number: inclusive bounds
    default: Any = None
    kinds: frozenset[str] = ALL_KINDS        # element kinds an option applies to
    owner: str | None = None                 # issue code of the module that checks the value

    def accepted(self) -> str:
        """The accepted values as the prompt and error messages state them."""
        if self.type == "enum":
            return "|".join("false" if v is False else str(v) for v in self.values)
        if self.type == "number" and self.range:
            return f"{self.range[0]:g}..{self.range[1]:g}"
        return {"bool": "true|false", "ink": "ink name or #rrggbb", "point": "[dx, dy]（两个有限数值，图纸坐标单位）"}.get(self.type, "text")

    def problem(self, value: Any) -> str | None:
        """Why ``value`` is not accepted, or None; owned values are checked elsewhere."""
        if self.owner:
            return None
        if self.type == "bool":
            ok = isinstance(value, bool)
        elif self.type == "text":
            ok = isinstance(value, str)
        elif self.type == "point":
            ok = (isinstance(value, (list, tuple)) and len(value) == 2
                  and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                          and math.isfinite(v) for v in value))
        elif self.type == "number":
            ok = (isinstance(value, (int, float)) and not isinstance(value, bool)
                  and math.isfinite(value)
                  and (self.range is None or self.range[0] <= value <= self.range[1]))
        else:
            ok = any(value is v if isinstance(v, bool) else value == v for v in self.values)
        return None if ok else f"{self.name} must be {self.accepted()}, got {value!r}"


LABEL_SIDES = ("above", "below", "left", "right")

LABEL_POS = Field("label_pos", "enum", "page side of the label; default above for horizontal "
                  "parts, right for vertical ones (switches: the diode side; transformer name: below; "
                  "PMSM: below for a vertical phase row, right for a horizontal one)", LABEL_SIDES)

# opts keys of an element, by the kinds they apply to.
ELEMENT_OPTS: tuple[Field, ...] = (
    Field("symbol_style", "enum", "drawing preset only; ic uses a zigzag resistor and simplified MOSFETs "
          "with an open PMOS gate circle; physical body diodes remain and are shown when conducting in a mode",
          ("power", "ic"), default="power", kinds=frozenset({"R", "nmos", "pmos"})),
    Field("dash", "enum", "line pattern for an explicitly drawn parasitic R/L/C; drawing only",
          CALLOUT_DASHES, default="solid", kinds=frozenset({"R", "L", "C"})),
    Field("label_offset", "point", "user-dragged label offset [dx, dy] in layout units, "
          "page right/up positive, relative to label_pos; transformer: ratio text only; "
          "does not move pins, wires, current arrows or polarity dots", default=[0, 0]),
    Field("color", "ink", "draw the symbol and its label in this ink; only when the user "
          "asks for coloured marks", owner="bad-color"),
    Field("scale_length", "number", "symbol size along the pin axis (PMSM: phase lead stand-off); pin spacing and "
          "font unchanged", range=SIZE_RANGE, default=1),
    Field("scale_width", "number", "symbol size across the pin axis (PMSM: circle size, at least enclosing the phase pins)", range=SIZE_RANGE, default=1),
    Field("scale", "number", "legacy uniform symbol size; scale_length/scale_width override it",
          range=SIZE_RANGE, default=1),
    Field("font_weight", "enum", "printed label weight", ("normal", "bold"), default="normal"),
    Field("label_size", "number", "font size in pt of the label, current and ratio text; "
          "default the profile font", range=FONT_RANGE),
    Field("current", "text", 'current arrow on the lead, e.g. "$i_L$"', kinds=frozenset(TWO_TERMINAL)),
    Field("current_side", "enum", "side of the current arrow text: ^ left of travel a->b, _ right",
          ("^", "_"), default="^", kinds=frozenset(TWO_TERMINAL)),
    Field("invert", "bool", "draw the symbol reversed between its pins; drawing only, SPICE "
          "ignores it: swap the pins to reverse a real source or diode", default=False,
          kinds=frozenset(TWO_TERMINAL)),
    Field("wave", "enum", "small source waveform mark beside the source (drawing only)",
          WAVES, kinds=frozenset({"V", "I"}), owner="bad-source-wave"),
    Field("wave_pos", "enum", "where the waveform mark sits; auto = opposite the label",
          WAVE_POSITIONS, default="auto",
          kinds=frozenset({"V", "I"}), owner="bad-source-wave"),
    Field("wave_scale", "number", "size of the waveform mark", range=WAVE_SCALE, default=1,
          kinds=frozenset({"V", "I"}), owner="bad-source-wave"),
    Field("mirror", "bool", "mirror the gate side (a thyristor's gate lead to the right of anode->cathode)",
          default=False, kinds=frozenset(SWITCHES | {"scr"})),
    Field("battery", "bool", "draw the voltage source as a battery: long plate at + (b), short "
          "plate at - (a); same pins and simulation fields", default=False, kinds=frozenset({"V"})),
    Field("pv", "bool", "draw the current source as a photovoltaic cell / module (CircuitikZ pvsource): "
          "long plate at + (b, where the current leaves), light arrows on the side away from the label; "
          "simulate it as PV with the pv_voc, pv_isc, pv_vmp, pv_imp simulation fields", default=False,
          kinds=frozenset({"I"})),
    Field("zener", "bool", "draw D as a Zener diode (zD); a is anode, b cathode; simulation "
          "requires explicit breakdown_voltage > 0, never inferred from the symbol", default=False,
          kinds=frozenset({"D"})),
    Field("diode", "bool", "body / antiparallel diode; false removes it from drawing and SPICE",
          default=True, kinds=frozenset(SWITCHES)),
    Field("ratio", "text", 'turns ratio text, display only, e.g. "$1:n$"',
          kinds=frozenset({"transformer"})),
    Field("dots", "enum", "polarity dots: same = both at the top, opposite = flyback, "
          "false = none; must match the simulation polarity", ("same", "opposite", False),
          default="same", kinds=frozenset({"transformer"})),
    Field("core", "bool", "core lines between the windings; false draws a coupled inductor "
          "(same pins and simulation fields)", default=True, kinds=frozenset({"transformer"})),
    Field("bare", "bool", "no open circle: a terminal where a wire meets a block edge",
          default=False, kinds=frozenset({"port"})),
    Field("block", "text", "library-module bookkeeping: bare terminals of the same block and "
          "net are joined; do not write it yourself", kinds=frozenset({"port"})),
    Field("join", "text", "net label: top-level terminals with the same join name are connected, "
          "so a long wire can be drawn as two labelled ends", kinds=frozenset({"port"})),
)
OPTS = {f.name: f for f in ELEMENT_OPTS}

ANNOTATION_FIELDS: tuple[Field, ...] = (
    Field("arrow", "enum", "makes it a reference current arrow on a wire at at",
          ("right", "left", "up", "down")),
    Field("font_weight", "enum", "printed annotation weight", ("normal", "bold"), default="normal"),
    Field("side", "enum", "side of an arrow's text", LABEL_SIDES, default="above"),
    Field("size", "number", "font size in pt", range=FONT_RANGE),
    Field("color", "ink", "ink of the text and its arrow", owner="bad-color"),
)
ANNOTATION = {f.name: f for f in ANNOTATION_FIELDS}


def control_appearance_fields() -> dict[str, tuple[Field, ...]]:
    """Control-only reference; values remain owned by model/regions.

    Imports are lazy so the circuit schema does not depend on control parsing
    at import time. The same declarations feed the prompt and link validator.
    """
    from .control.model import BLOCK_TYPES, LABEL_GAP, MAX_LABEL_GAP, fill_names
    from .regions import BORDERS, CALLOUT_DASHES, FILLS, INKS, REGION_BORDER_COLORS
    blocks = frozenset(BLOCK_TYPES)
    weight = ANNOTATION["font_weight"]
    return {
        "blocks": (
            Field("fill", "fill", "block/contact fill; transparent also allowed", fill_names(),
                  default="white; tag: TAG_STYLE", kinds=blocks, owner="control-appearance"),
            Field("border", "ink", "outline and inner symbol strokes; none hides only the frame on types block, limiter, tag and compare", (*INKS, "none"),
                  default="black; tag: TAG_STYLE", kinds=blocks, owner="control-appearance"),
            Field("color", "ink", "text/sign ink; switch toggle arrow defaults to red", tuple(INKS),
                  default="black; tag: TAG_STYLE", kinds=blocks, owner="control-appearance"),
            Field("stack", "number", "draw the box as a staggered deck of this many identical layers "
                  "(e.g. three hysteresis comparators, one per phase); links meet the front layer",
                  range=(1, 5), default=1, kinds=frozenset({"block", "limiter"})),
            Field("stack_offset", "point", "printed cm from each layer to the next one behind it, "
                  "each within ±0.5", default=[0.1, 0.1], kinds=frozenset({"block", "limiter"})),
            Field("index", "text", 'small mark printed inside the lower right corner, e.g. "1" or "$k$" '
                  "(at most 4 characters)", kinds=frozenset({"block", "limiter"})),
            *box_appearance_fields()),
        "links": (weight,
            Field("label_gap", "number", "printed gap from a signal line to its label (cm)",
                  range=(0, MAX_LABEL_GAP), default=LABEL_GAP, kinds=frozenset({"link"})),
            Field("color", "ink", "line, arrowhead and label ink", tuple(INKS), default="black",
                  kinds=frozenset({"link"}), owner="control-appearance"),
            Field("dash", "enum", "signal line pattern", CALLOUT_DASHES, default="solid",
                  kinds=frozenset({"link"})),
            Field("vector", "bool", "double line with an open arrowhead, for a vector or three-phase "
                  "signal such as i_abc", default=False, kinds=frozenset({"link"})),
            Field("wires", "number", "bus slash across the line with this wire count, e.g. 3",
                  range=(2, 99), kinds=frozenset({"link"}))),
        "texts": (weight, Field("color", "ink", "free text ink", tuple(INKS), default="black",
                        kinds=frozenset({"text"}), owner="control-appearance"),),
        "regions": (
            Field("fill", "fill", "background tint", FILLS, default="gray",
                  kinds=frozenset({"region"}), owner="bad-region"),
            Field("border", "enum", "region outline", BORDERS, default="none; transparent: dashed",
                  kinds=frozenset({"region"})),
            Field("border_color", "fill", "palette edge or ink colour (none is forbidden)", REGION_BORDER_COLORS,
                  default="fill; transparent: gray", kinds=frozenset({"region"}), owner="bad-region"),
            *box_appearance_fields())}


def box_appearance_fields() -> tuple[Field, ...]:
    from .figure_style import BOX_FIELDS
    return (Field("corner_radius", "number", BOX_FIELDS["corner_radius"], range=(0, 1), default=0,
                  owner="bad-region"),
            Field("shadow", "bool", BOX_FIELDS["shadow"], default=False, owner="bad-region"),
            Field("inner_shadow", "bool", BOX_FIELDS["inner_shadow"], default=False, owner="bad-region"),
            Field("border_width", "number", BOX_FIELDS["border_width"], range=(0.1, 3), owner="bad-region"),
            ANNOTATION["font_weight"])


def figure_field_reference() -> str:
    from .figure_style import STYLE_LIMITS
    from .figure_composition import COMPOSITION_KEYS, PANEL_KEYS, PRESETS, KINDS
    from .figure_images import FIELDS
    from . import style_presets, waveform_insets, waveform_spectrum
    lines = ["Saved figure paper settings (preserve on ordinary drawing edits):"]
    lines += [f"waveform.insets: optional placed {', '.join(waveform_insets.KINDS)}; each id has a CSV channel and at [0..1,0..1] within that axis. "
              "The optional border boolean defaults to true. With border off, the fill can still be white or transparent. "
              "width_cm is the printed media width, probe_s binds to source time, crop is a normalized top-left snapshot rectangle. "
              f"waveform.plot_style: {', '.join(waveform_insets.DEFAULT_STYLE)}. Preserve these settings and project asset hashes.",
              "waveform.grid: optional horizontal and vertical major grid line styles (none, solid or dashed) for time and XY plots.",
              "waveform.spectrum: optional harmonic bar chart made by MCP export_harmonic_figure "
              f"(fields {', '.join(waveform_spectrum.KEYS)}); its component table is a reading of the original record: preserve it unchanged."]
    lines += [f"figure.{key}: finite number {lo}..{hi}" for key, (lo, hi) in STYLE_LIMITS.items()]
    lines += [f"figure.style: optional colour preset, {' or '.join(style_presets.names())}. It recolours the main circuit, "
              "operating modes, controller and waveforms when they are drawn: one colour per parallel phase, else per stage, "
              "function and trace. Set it only when asked for that look; preserve a saved one; keep colours in the table as they are. "
              "It may also be an object, the style table read off a reference picture (read_figure_style): leave it as it is."]
    lines += ["figure.look: optional, accents or tints: what the main circuit and the control figure wear in a paper draft. Preserve a saved one."]
    lines += [f"regions and rectangular blocks {f.name}: {f.doc}" for f in box_appearance_fields()]
    from . import overview_figure
    lines += ["figure.compositions preset=overview: one dense page (circuit, bound controller, waveform figures) that "
              "compose_overview_figure lays out; subfigures are one circuit without source, at most one control and up to "
              f"{overview_figure.MAX_WAVES} waveform panels. Optional overview object, fields {sorted(overview_figure.OPTION_KEYS)}: "
              "input and load are element ids, language zh or en, hide lists rows of its table: "
              f"{', '.join(h for h in overview_figure.HIDEABLE if h != 'signals')}; arrangement places the control blocks, as content.arrangement of "
              "draw_in_style; input_icon and load_icon of older files have no effect. Its numbers are read from simulation, bench and closed_loop: never type them."]
    lines += [f"figure.compositions: saved project source references; fields {sorted(COMPOSITION_KEYS)}",
              f"composition preset: {PRESETS}; subfigures fields {sorted(PANEL_KEYS)}; kinds {KINDS}",
              f"Circuit subfigure font_pt: {STYLE_LIMITS['font_pt']} pt, applies to this panel's inherited text. "
              "Its unsized region headings follow the caption size. Explicit object sizes take precedence.",
              "detail.instance: optional instance ID in the current drawing; show the current definition's full internal sheet. Omit source and crop_cm when using instance. paper_labels=true names unlabeled outer terminals and raises small device labels to the paper font on this sheet.",
              "branches.instances: distinct repeated module instance IDs. compose_paper_view captures connection_signature from measured source pins. Regenerate after a connection change.",
              "Optional composition surface='frosted' (blue), 'frosted-teal', 'frosted-duo' (blue and teal by role), 'frosted-coral' or 'frosted-cream' (warm to cool) uses rounded vector panels with a soft shadow. Omit to keep existing paper styling.",
              "module_layers groups repeated instances by measured nets. loop_paths shows real feedback and gate bindings. Use preview_paper_figures to generate these panels and their connection_signature, never guess one. On a bound control panel, paper_labels=true applies the print style on a copy.",
              "module_overview shows shared buses between module groups in the current circuit. The paper preset packs subfigures at readable physical sizes.",
              "chb_principle shows each measured full bridge, source and AC midpoint; chb_structure abstracts each cell and labels its real cascade interfaces. Obtain connection_signature from compose_paper_view.",
              "phase_system follows the measured grid phases, cell strings and shared isolated stage. Optional boolean slanted_bus shows 45-degree taps only for electrically verified shared phase outputs. Obtain its connection_signature from compose_paper_view. For paper_labels instance details, optional fit_cm=[width,height] sets the inset's spacing budget in printed cm.",
              "For preset=paper or main_plus_two, align=content fits the output width to the diagram within the selected page width. main_plus_two keeps the detail row together.",
              "arm_overview and arm_detail use connection_signature from compose_paper_view for the six arms and star load. arm_detail.instance selects the arm containing that actual module. Regenerate these panels after rewiring.",
              "Keep layout_version=2 on generated phase_system, arm_detail, fit_cm detail and module_layers with expand_front=true. "
              "Leave unversioned panels unversioned to preserve the original layout.",
              "placement on a panel drawn from the project (module_layers, phase_system, arm_overview, arm_detail, "
              "chb_principle, chb_structure, branches, module_overview, loop_paths, detail with instance) keeps the "
              "reader's hand moves in printed millimetres and a program-written lock, e.g. "
              '{"moves": {"RC": [3, 0]}, "lock": {...}}. A move is keyed by a part id, by "label:<part id>" '
              '(only that part\'s lettering) or by "text:<index>" (a free text). Preserve it exactly. It is written only by '
              "quick_edit(view=composition id) with move, reset, lock and unlock; never hand-write lock. "
              "Coordinates and offsets in the project do not move a part on such a panel, and opts.label_offset "
              "is not the way to nudge a label there: its first step prints longer than written.",
              "Compositions are authored by the composition workspace. Preserve their provenance signatures."]
    lines += [f"images: imported artwork list, fields {sorted(FIELDS)}. Each entry has a unique id, name, "
              "from/to rectangle in drawing coordinates, positive integer pixel_size [w,h], foreground boolean "
              "(default true), and source/mono_source content-addressed figure-assets/<sha256>.png paths. "
              "Aspect ratio is preserved inside the rectangle. Preserve existing asset paths and pixel_size. "
              "Create artwork using the import/paste workspace before referencing it. Artwork has no circuit ports."]
    return "\n".join(lines)


ALGORITHM_DOCUMENT = Field("algorithm", "bool", "control-document marker for publication algorithm steps; "
                           "preserve on edits; procedural iteration links are allowed; numerical controller "
                           "sections belong in a separate control document", default=False)


def control_appearance_reference() -> str:
    from .control.model import fill_aliases
    from .regions import COLOR_ALIASES, INK_ALIASES
    lines = [f"{ALGORITHM_DOCUMENT.name} ({ALGORITHM_DOCUMENT.type}); default {ALGORITHM_DOCUMENT.default}. "
             + ALGORITHM_DOCUMENT.doc]
    for section, fields in control_appearance_fields().items():
        for f in fields:
            values = "|".join(f.values)
            if f.type in ("fill", "ink"):
                aliases = COLOR_ALIASES if f.type == "fill" else INK_ALIASES
                if section == "blocks" and f.name == "fill":
                    aliases = fill_aliases()
                values += "|#rrggbb; aliases: " + ", ".join(
                    f"{k}={v}" for k, v in aliases.items() if k not in f.values and v in f.values)
            lines.append(f"{section}.{f.name} ({f.type}; {values}); default: {f.default}. {f.doc}")
    return "\n".join(lines)


def opts_for(kind: str) -> list[Field]:
    return [f for f in ELEMENT_OPTS if kind in f.kinds]


def element_problems(layout) -> list[tuple[str, str]]:
    """(code, message) for every element field or annotation the schema rejects.

    bad-option and bad-annotation stop validation: geometry looks label
    sides up directly and would fail on an unknown one.
    """
    out = []
    from .modes import ModeError, validate_loop_colors, validate_source
    for mode in layout.modes:
        if isinstance(mode, dict) and "source" in mode:
            try:
                validate_source(mode["source"])
            except ModeError as exc:
                out.append(("bad-mode-source", f"{mode.get('name', 'mode')}: {exc}"))
        if isinstance(mode, dict) and "loop_colors" in mode:
            try:
                validate_loop_colors(mode["loop_colors"], mode.get("loops", []))
            except ModeError as exc:
                out.append(("bad-mode-color", f"{mode.get('name', 'mode')}: {exc}"))
    for el in layout.elements:
        if el.label_pos is not None and (msg := LABEL_POS.problem(el.label_pos)):
            out.append(("bad-option", f"{el.id}: {msg}"))
        if not isinstance(el.opts, dict):
            out.append(("bad-option", f"{el.id}: opts must be an object"))
            continue
        allowed = {f.name: f for f in opts_for(el.kind)}
        for key, value in el.opts.items():
            if key not in allowed:
                reason = f"is not an option of {el.kind}" if key in OPTS else "is not a known option"
                out.append(("bad-option", f"{el.id}: opts.{key} {reason}; {el.kind} accepts "
                            f"{', '.join(sorted(allowed))}"))
            elif msg := allowed[key].problem(value):
                out.append(("bad-option", f"{el.id}: opts.{msg}"))
    for i, ann in enumerate(layout.annotations):
        for name in ("arrow", "side", "size", "font_weight"):
            value = getattr(ann, name)
            if name == "side" and not ann.arrow:
                continue
            if value is not None and (msg := ANNOTATION[name].problem(value)):
                out.append(("bad-annotation", f"annotations[{i}] {ann.text!r}: {msg}"))
    waveform = layout.extra.get("waveform")
    if isinstance(waveform, dict) and "run_source" in waveform:
        from .waveform_source import validate_source as validate_run_source
        try:
            validate_run_source(waveform["run_source"], waveform.get("sha256"))
        except ValueError as exc:
            out.append(("bad-waveform-source", str(exc)))
    return out
