"""How the data figures look, in one table: colours, line widths, ground, grid, names in boxes.

The fields are declared the way ``drawing_style`` declares its own (limits, default, how to read them off a picture), so
that a style read from a reference picture can carry them too.  The drawing functions take the complete, checked table
and know no colour and no width themselves.  No field can name a file, a column, a value or a limit: a look never brings
content into a figure.
"""
from __future__ import annotations

from copy import deepcopy

from . import drawing_style, figure_family
from .chart_draw import MARKERS
from .drawing_style import DASHES, Field, StyleError, flag, ink, inks, num, pick  # noqa: F401

SECTIONS: dict[str, tuple[str, dict[str, Field]]] = {
    "plot": ("results figures (curves, histogram): lines, ground, axes, names", {
        "colors": inks(None, "colours of the series in turn; none = those of the colour preset", none=True),
        "ground": ink("#f9f9f9", "fill of the plot area; white if the picture has none"),
        "ink": ink("#000000", "the frame around the plot area"),
        "axis_pt": num(.4, .1, 2, "its line width"),
        "frame": pick("box", ("box", "axes"), "box = closed on all four sides; axes = only the left and the lower line"),
        "tick_color": ink("#7a7a7a", "the short marks at the axis numbers"),
        "tick_pt": num(.35, .1, 1.5, "their line width"),
        "tick_mm": num(1.2, 0, 3, "their length into the plot; 0 = none"),
        "grid_color": ink("#e4e4e4", "grid lines", none=True),
        "grid_pt": num(.3, .1, 1.5, "their line width"),
        "grid_dash": pick("solid", DASHES, "their line style"),
        "curve_pt": num(.65, .2, 3, "width of a curve"),
        "stem_pt": num(.9, .2, 4, "width of an upright line from the axis to a point"),
        "markers": Field("choices", list(MARKERS), "signs of the data points, series after series", values=MARKERS),
        "marker_mm": num(1.1, .4, 3, "a sign from edge to edge"),
        "edge_pt": num(.4, .1, 2, "outline of a bar"),
        "bar_tint": num(.2, .05, 1, "how much of its colour a bar's fill keeps: 1 = solid, small = pale"),
        "reference_color": ink("#3f5468", "straight reference lines"),
        "reference_pt": num(.5, .1, 2, "their line width"),
        "reference_dash": pick("dashed", DASHES, "their line style"),
        "band_opacity": num(.055, .01, .4, "grey of a shaded range, as an opacity; its neighbour is twice as dark"),
        "limit_color": ink("#d8232a", "a limit, and what lies above it"),
        "limit_pt": num(.8, .2, 3, "line width of a limit"),
        "open_color": ink("#5f6c7b", "in the key: the hollow sign of a reading that is not confirmed"),
        "open_pt": num(.6, .2, 2, "outline of a hollow sign"),
        "label_place": pick("beside", ("beside", "above"), "names of the curves: in the plot beside each curve where there is room, or in a key above the plot"),
        "label_fill": ink("#fffbd9", "ground of a name in the plot", none=True),
        "label_border": pick("series", ("series", "ink"), "its edge: in the colour of what it names, or in that of the frame", none=True),
        "label_border_pt": num(.8, .1, 2, "line width of that edge"),
        "label_corner_mm": num(.9, 0, 3, "corner radius, 0 = square"),
        "label_pad_mm": num(.7, .2, 2, "room between the name and the edge"),
    }),
    "space": ("figures in space (surface, traces behind each other): view, colours, a limit as a sheet; walls, axes, grid, limit "
              "line and names as in plot", {
        "azimuth": num(None, -70, 70, "how far the view is turned to the side, in degrees: 0 = straight onto the x axis; none = this program's own", none=True),
        "elevation": num(None, 10, 60, "how far one looks down, in degrees; none = this program's own", none=True),
        "depth": num(None, .2, 5, "depth of the box against its width; none = as the column allows", none=True),
        "height": num(None, .2, 5, "height of the box against its width; none = this program's own", none=True),
        "rear_color": ink("#7d7d7d", "edges of the box behind the data"),
        "ramp": inks(None, "colours from the lowest value to the highest, evenly spaced, 2 to 12; a single colour = from pale to that colour; none = coral. "
                     "A scale whose brightness rises and falls (rainbow) cannot be read in grey print", none=True),
        "bar_mm": num(2.2, .8, 6, "width of the colour bar"),
        "mesh_pt": num(.28, .05, 1.5, "surface: lines through the computed points", none=True),
        "mesh_shade": num(.36, 0, 1, "their darkness against the surface there: 0 = the surface's own colour, 1 = black"),
        "underside": num(.28, 0, 1, "surface: how much darker its underside is"),
        "dot_pt": num(1.3, .4, 5, "surface: a computed point, where the figure shows them"),
        "trace_pt": num(.6, .2, 3, "traces: line width"),
        "fill": flag(False, "traces: tinted down to the floor"),
        "fill_tint": num(.12, .02, 1, "how much of the trace's colour that tint keeps"),
        "fill_opacity": num(.66, .05, 1, "its opacity"),
        "ramp_shade": num(.12, 0, 1, "traces coloured from the ramp: how much darker they are than the ramp"),
        "spike_width": num(.46, .1, .5, "harmonics: half their foot, in orders"),
        "spike_pt": num(.35, .1, 2, "harmonics: outline"),
        "spike_tint": num(.78, .05, 1, "harmonics: how much of its colour the fill keeps"),
        "base_pt": num(.45, .1, 2, "harmonics: the line they stand on"),
        "dot_mm": num(1.24, .4, 4, "dots that carry a value in their colour: size"),
        "dot_edge": ink("#4a4a4a", "their outline"),
        "dot_edge_pt": num(.3, .1, 1.5, "its line width"),
        "join_color": ink("#8a93a0", "the line that joins such dots"),
        "sheet_color": ink("#8f8f8f", "a limit in space: its level parts"),
        "sheet_opacity": num(.24, .02, 1, "their opacity"),
        "riser_opacity": num(.46, .02, 1, "opacity of the upright parts between two levels"),
        "sheet_edge": ink("#a8a8a8", "edges of that sheet"),
        "sheet_edge_pt": num(.3, .1, 1.5, "their line width"),
        "step_pt": num(.45, .1, 2, "the limit once more as a line at each trace; on the wall behind it is limit_pt wide"),
        "over_tint": num(.88, .1, 1, "what stands above a limit: how much of the limit's colour its fill keeps"),
    }),
}
#: the box a kind of figure is seen as where the look leaves it open: a flat one keeps the depth open
KINDS = {"surface": {"azimuth": -33, "elevation": 28, "depth": 1., "height": .42},
         "waterfall": {"azimuth": -30, "elevation": 20, "depth": 1., "height": .36}}
# lightness falls steadily along every map, so a grey print keeps the order (checked by a test)
MAPS = {"coral": ("#f3916c", "#d59159", "#b89657", "#8e9688", "#5f7f98", "#35608c", "#1b4a7e"),
        "ember": ("#fbefd2", "#f5cf93", "#e59a5f", "#bd6157", "#7f4a6d", "#46406f", "#1b2c55"),
        "viridis": ("#fde725", "#a5db36", "#4ac16d", "#1fa187", "#277f8e", "#365c8d", "#46327e", "#440154"),
        "slate": ("#e9f0f7", "#c0d2e4", "#8fb0cf", "#5f8bb5", "#3a6694", "#244870", "#142c49"),
        "gray": ("#f2f2f2", "#c9c9c9", "#9d9d9d", "#707070", "#454545", "#1f1f1f")}
DEFAULT_MAP = "coral"
#: hues of a colour preset before its lines repeat them
PRESET_HUES = 3


def _groups(raw) -> dict:
    """The groups of a table that these figures use; what belongs to the other figures of a style is left alone."""
    if not isinstance(raw, dict):
        raise StyleError("画法须为 JSON 对象，或配色预设的名字")
    if figure_family.is_family(raw):        # the table of a whole set: what its picture says about these figures
        return figure_family.charts(raw)
    if unknown := sorted(set(raw) - {"format", *drawing_style.NOTES, *drawing_style.SECTIONS, *SECTIONS}):
        raise StyleError(f"画法没有 {'、'.join(unknown)} 这一项；数据图可用 {'、'.join(SECTIONS)}，数据、通道和限值写在 figure 里")
    if raw.get("format", drawing_style.FORMAT) != drawing_style.FORMAT:
        raise StyleError(f"画法的 format 须为 {drawing_style.FORMAT}")
    return {name: raw[name] for name in SECTIONS if name in raw}


def given(raw) -> dict:
    """The fields a table sets itself, checked: what a published figure keeps."""
    out = {}
    for name, fields in _groups(raw).items():
        if not isinstance(fields, dict):
            raise StyleError(f"{name} 须为对象")
        known = SECTIONS[name][1]
        if unknown := sorted(set(fields) - set(known)):
            raise StyleError(f"{name} 没有 {'、'.join(unknown)}；可用 {'、'.join(known)}")
        out[name] = {key: known[key].check(value, f"{name}.{key}") for key, value in fields.items()}
    return out


def load(raw=None) -> dict:
    """The complete, checked table; every field it leaves out takes its default."""
    said = given(raw or {})
    return {name: {key: deepcopy(field.default) for key, field in fields.items()} | said.get(name, {}) for name, (_, fields) in SECTIONS.items()}


def series(plot: dict, preset, k: int) -> str:
    """The colour of series ``k``."""
    return plot["colors"][k % len(plot["colors"])] if plot["colors"] else preset.line(k)


def hues(plot: dict) -> int:
    """How many series differ in colour; those after them need another dash or sign."""
    return len(dict.fromkeys(plot["colors"])) if plot["colors"] else PRESET_HUES


def view(space: dict, kind: str) -> dict:
    """Azimuth, elevation, depth and height of the box of a kind of figure."""
    return {key: own if space[key] is None else space[key] for key, own in KINDS[kind].items()}


def ramp(space: dict, name: str | None = None) -> tuple[str, ...]:
    """The colours from low to high: the map the figure itself names, or the look's."""
    if name or not space["ramp"]:
        return MAPS[name or DEFAULT_MAP]
    return tuple(space["ramp"]) if len(space["ramp"]) > 1 else (mixed(space["ramp"][0], "#ffffff", .85), space["ramp"][0])


def mixed(color: str, other: str, share: float) -> str:
    """``color`` with this share of another."""
    a, b = (tuple(int(c[j:j + 2], 16) for j in (1, 3, 5)) for c in (color, other))
    return "#" + "".join(f"{round(p + (q - p) * share):02x}" for p, q in zip(a, b))


def sign(plot: dict, k: int) -> str:
    """The sign of series ``k``: those of the look first, then the rest, so that six series never share one."""
    return [*plot["markers"], *(m for m in MARKERS if m not in plot["markers"])][k]
