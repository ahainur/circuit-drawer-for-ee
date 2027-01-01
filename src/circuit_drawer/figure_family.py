"""One reference picture for all the figures of a paper (整套画法).

A picture shows one or a few kinds of figure.  The model that looks at it says which (``seen``), fills in the
sections of those kinds, and may write down what they have in common (``shared``).  Here the rest follows:

* a kind the picture shows is drawn with the fields read off it;
* every other kind keeps the program's own way of drawing, with the colours, line weight, corners, shadow and name
  boxes of the picture, so that a circuit, a waveform and a surface plot still look like one set.

What is common is taken from ``shared``, else from the sections that were read, else from the program's own style.
Colours read off a picture are made fit for their new use: dark enough for a thin line or a word on white, pale
enough for the ground under a circuit.  ``preset`` gives the same colours to the figures that go through
``style_presets``, so a project carries one table (``figure.style``) for all of them.
"""
from __future__ import annotations

from copy import deepcopy
import colorsys
from functools import lru_cache
import json
from typing import Any

from . import drawing_style as ds

# kind: (name, how to recognise it, sections that say how it is drawn)
KINDS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "circuit": ("主电路", "a power circuit: switches, inductors, capacitors, sources; no control blocks", ("circuit", "frames", "flow")),
    "control": ("控制框图", "function blocks joined by signal lines (PI, limiter, PWM, sums); no power circuit", ("blocks", "signals", "frames")),
    "system": ("主电路和控制合成图", "a power circuit with its control blocks in the same picture", ("circuit", "frames", "flow", "signals", "blocks", "switch", "sheet")),
    "modes": ("工作模态", "the same circuit several times, the current path marked in each", ("circuit", "path", "active", "inactive", "switch", "caption", "sheet")),
    "waves": ("波形", "quantities against time, one above the other", ("waves",)),
    "plot": ("数据图", "curves, points or bars over any other axis: load, frequency, a parameter, harmonic order", ("plot",)),
    "space": ("三维图", "anything drawn in perspective: a surface, a waterfall, spectra one behind the other", ("plot", "space")),
    "scene": ("场景图", "devices and buildings as a reader would see them, joined by cables or arrows", ()),
    "overview": ("总览图", "several of the kinds above on one page, side by side or in zones: write the kinds as well, page says how they are laid out",
                 ("page",)),
}
WHITE = "#ffffff"


def is_family(raw: Any) -> bool:
    """Whether a style table speaks for a whole set; one without ``seen`` and ``shared`` speaks for the figure it is given to."""
    return isinstance(raw, dict) and ("seen" in raw or "shared" in raw)


# ---- colours --------------------------------------------------------------------------------------------------
def _rgb(color: str) -> tuple[float, float, float]:
    return tuple(int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))


def _hex(rgb) -> str:
    return "#" + "".join(f"{round(min(1, max(0, v)) * 255):02x}" for v in rgb)


def mix(a: str, b: str, share: float) -> str:
    """``a`` with ``share`` of ``b`` in it."""
    return _hex(x + (y - x) * share for x, y in zip(_rgb(a), _rgb(b)))


def _luminance(color: str) -> float:
    r, g, b = (v / 12.92 if v <= .03928 else ((v + .055) / 1.055) ** 2.4 for v in _rgb(color))
    return .2126 * r + .7152 * g + .0722 * b


def contrast(a: str, b: str) -> float:
    x, y = sorted((_luminance(a), _luminance(b)))
    return (y + .05) / (x + .05)


def _shade(color: str, lightness: float) -> str:
    h, _, s = colorsys.rgb_to_hls(*_rgb(color))
    return _hex(colorsys.hls_to_rgb(h, lightness, s))


def _hls(color: str) -> tuple[float, float, float]:
    return colorsys.rgb_to_hls(*_rgb(color))


def legible(color: str, ratio: float, ground: str = WHITE) -> str:
    """``color``, or the same hue as much darker as it takes to stand out from ``ground``."""
    while contrast(color, ground) < ratio and _hls(color)[1] > .02:
        color = _shade(color, _hls(color)[1] - .02)
    return color


def pale(color: str, lightest: float = .80) -> str:
    """``color`` thinned with white until black type and thin lines on it read as they do on paper."""
    while _luminance(color) < lightest:
        color = mix(color, WHITE, .12)
    return color


def _oklab(color: str) -> tuple[float, float, float]:
    """Lightness and the two hue axes of B. Ottosson's OKLab, in which equal distances look about equally different."""
    r, g, b = (v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in _rgb(color))
    x = (.4122214708 * r + .5363325363 * g + .0514459929 * b) ** (1 / 3)
    y = (.2119034982 * r + .6806995451 * g + .1073969566 * b) ** (1 / 3)
    z = (.0883024619 * r + .2817188376 * g + .6299787005 * b) ** (1 / 3)
    return (.2104542553 * x + .7936177850 * y - .0040720468 * z, 1.9779984951 * x - 2.4285922050 * y + .4505937099 * z,
            .0259040371 * x + .7827717662 * y - .8086757660 * z)


def _from_oklab(light: float, a: float, b: float) -> str:
    x, y, z = ((light + p * a + q * b) ** 3 for p, q in ((.3963377774, .2158037573), (-.1055613458, -.0638541728), (-.0894841775, -1.2914855480)))
    rgb = (4.0767416621 * x - 3.3077115913 * y + .2309699292 * z, -1.2684380046 * x + 2.6097574011 * y - .3413193965 * z,
           -.0041960863 * x - .7034186147 * y + 1.7076147010 * z)
    return _hex(12.92 * v if v <= .0031308 else 1.055 * v ** (1 / 2.4) - .055 for v in (max(0.0, v) for v in rgb))


def _far(a: str, b: str) -> float:
    """How different two colours look."""
    return sum((x - y) ** 2 for x, y in zip(_oklab(a), _oklab(b))) ** .5


APART = .09


def series(colors: list[str], count: int, ink: str) -> list[str]:
    """At least ``count`` colours for thin lines that tell each other apart: those of the picture first, then other
    shades of them.  A picture in black and white gives greys."""
    out: list[str] = []

    def take(color):
        if all(_far(color, c) >= APART for c in out):
            out.append(color)
    for c in colors:
        take(legible(c, 3))
    own = list(out) or [ink]
    if not out:
        out.append(legible(ink, 3))
    for step in (.18, -.16, .3, -.28):
        for c in own:
            if len(out) >= count:
                return out
            h, light, s = _hls(c)
            if .12 <= light + step <= .72:
                take(legible(_hex(colorsys.hls_to_rgb(h, light + step, s)), 2.2))
    return out


def low_to_high(colors: list[str]) -> list[str]:
    """Seven colours from the lowest to the highest value: from the warmest colour of the set, made light, to its
    coldest, made dark.  They darken evenly, so a grey print keeps their order."""
    by_warmth = sorted(colors, key=lambda c: _oklab(c)[2] + .5 * _oklab(c)[1])
    (_, a, b), (_, p, q) = _oklab(by_warmth[-1]), _oklab(by_warmth[0])
    bend = .05 if min(a * a + b * b, p * p + q * q) > .03 ** 2 else 0        # through ochre, not through mud
    out = []
    for i in range(7):
        t = i / 6
        out.append(_from_oklab(.77 - .39 * t, a + (p - a) * t, b + (q - b) * t + bend * 4 * t * (1 - t) * (1 - t)))
    return out


# ---- what the figures have in common ----------------------------------------------------------------------------
def _first(raw: dict, *places: str):
    """The first of these fields the table sets itself."""
    for place in places:
        section, _, key = place.partition(".")
        value = (raw.get(section) or {}).get(key)
        if value not in (None, "none", []):
            return value
    return None


def _several(raw: dict, *places: str) -> list[str] | None:
    """The first of these colour lists with more than one colour, else all single ones together."""
    single: list[str] = []
    for place in places:
        value = _first(raw, place)
        value = [value] if isinstance(value, str) else value or []
        if len(value) > 1:
            return value
        single += [v for v in value if v not in single]
    return single or None


# shared field: where it stands in the sections that were read, the likeliest place first
READ_FROM = {
    "colors": ("plot.colors", "signals.colors", "waves.colors", "path.colors", "flow.colors", "frames.border_colors", "waves.gate_colors", "space.ramp"),
    "accent": ("plot.limit_color", "path.colors"),
    "ink": ("circuit.color", "plot.ink", "waves.axis_color", "signals.other", "blocks.border", "active.color"),
    "soft": ("inactive.color", "waves.instant_color"),
    "tints": ("frames.fill", "waves.panel_fills", "waves.interval_fills", "page.fill", "blocks.fill"),
    "ground": ("plot.ground", "waves.ground"), "grid": ("plot.grid_color", "waves.grid_color"), "ramp": ("space.ramp",),
    "line_pt": ("circuit.line_pt", "signals.line_pt", "waves.axis_pt", "plot.axis_pt"),
    "corner_mm": ("frames.corner_mm", "page.corner_mm", "blocks.corner_mm", "plot.label_corner_mm"),
    "shadow": ("frames.shadow", "page.shadow", "blocks.shadow"),
    "tag_fill": ("plot.label_fill", "waves.label_fill", "frames.title_fill", "caption.fill"),
    "tag_border": ("waves.label_border", "frames.title_border"), "tag_corner_mm": ("plot.label_corner_mm", "waves.label_corner_mm", "frames.title_corner_mm"),
}


def _measured(raw: dict, key: str):
    """What the picture says about one shared field; None when it says nothing."""
    own = raw.get("shared") or {}
    if key in own:
        return own[key]
    if key in ("colors", "tints", "ramp"):
        return _several(raw, *READ_FROM[key])
    if key == "tag_border" and _first(raw, "plot.label_border") == "ink":
        return _first(raw, "plot.ink") or "#000000"
    value = _first(raw, *READ_FROM[key])
    return value[0] if isinstance(value, list) else value


def _loudest(colors: list[str]) -> str:
    """The colour a reader takes for "look here": the reddest strong one, else the strongest."""
    def pull(color):
        _, a, b = _oklab(color)
        return a + .25 * b + .3 * (a * a + b * b) ** .5
    return max(colors, key=pull)


def coldest(colors: list[str]) -> str:
    return min(colors, key=lambda c: _oklab(c)[2] + .5 * _oklab(c)[1])


def common(raw: dict) -> dict:
    """Every shared field, from the picture where it says something; ``from`` names the fields it did say."""
    house = ds.house()
    said = {key: _measured(raw, key) for key in READ_FROM}
    own = raw.get("shared") or {}
    told = {k for k, v in said.items() if v is not None or k in own}
    ink = said["ink"] or house["circuit"]["color"]
    ink = legible(ink, 7)
    coloured = [c for c in said["colors"] or [] if contrast(c, WHITE) > 1.25]
    colors = series(coloured or ([] if "ink" in told and "colors" in told else house["signals"]["colors"]), 6, ink)
    accent = legible(said["accent"] or _loudest([*(said["colors"] or colors), *((raw.get("frames") or {}).get("border_colors") or [])]), 3)
    soft = said["soft"] or mix(ink, WHITE, .45)
    tints = [pale(c) for c in said["tints"]] if said["tints"] else [pale(mix(c, WHITE, .86)) for c in colors[:3]]
    ground = said["ground"] if "ground" in told else None
    ramp = said["ramp"] if said["ramp"] and len(said["ramp"]) > 1 else None
    ramp = ramp or low_to_high(colors[:5])
    return {"colors": colors, "accent": accent, "ink": ink, "soft": soft, "tints": tints, "ground": ground,
            "grid": said["grid"] or mix(ink, WHITE, .88), "ramp": ramp, "line_pt": said["line_pt"] or house["circuit"]["line_pt"],
            "corner_mm": house["frames"]["corner_mm"] if said["corner_mm"] is None else said["corner_mm"],
            "shadow": house["frames"]["shadow"] if said["shadow"] is None else said["shadow"],
            "tag_fill": pale(said["tag_fill"]) if said["tag_fill"] else None, "tag_border": said["tag_border"],
            "tag_corner_mm": said["tag_corner_mm"] if said["tag_corner_mm"] is not None else 1.0,
            "from": sorted(told)}


# ---- one table for every kind ------------------------------------------------------------------------------------
def _echo(s: dict) -> dict:
    """The fields of the program's own style that speak the language of the picture."""
    two = s["colors"][:2]
    faded = mix(s["ink"], WHITE, .72)
    corner = min(s["corner_mm"], 4)
    tag = {"title": "tag", "title_fill": s["tag_fill"], "title_border": s["tag_border"], "title_corner_mm": min(s["tag_corner_mm"], 3)} if s["tag_fill"] else {}
    return {
        "circuit": {"color": s["ink"], "line_pt": s["line_pt"]},
        "path": {"colors": [s["accent"], next(c for c in [*s["colors"], s["ink"]] if _far(c, s["accent"]) >= APART)]},
        "active": {"color": s["ink"]}, "inactive": {"color": faded},
        "caption": {"color": s["ink"], **({"fill": s["tag_fill"]} if s["tag_fill"] else {})},
        "frames": {"fill": s["tints"], "border": None, "border_colors": s["colors"][:max(3, len(s["tints"]))], "corner_mm": corner, "shadow": s["shadow"],
                   "title_color": s["ink"], **tag},
        "signals": {"colors": s["colors"], "other": s["ink"], "gate": s["ink"]},
        "blocks": {"border": s["ink"], "corner_mm": min(corner, 1.2)},
        "flow": {"colors": s["colors"][:3]},
        "waves": {"colors": s["colors"], "gate_colors": two, "axis_color": s["ink"], "instant_color": s["soft"], "dimension_color": s["ink"],
                  "ground": s["ground"], "grid_color": s["grid"] if s["ground"] else None,
                  **({"axis_pt": min(s["line_pt"], .8), "instant_label_color": s["ink"]} if s["ground"] else {}),
                  **({"label_fill": s["tag_fill"], "label_border": s["tag_border"], "label_corner_mm": min(s["tag_corner_mm"], 3)} if s["tag_fill"] else {})},
        # a series in the colour of the limit would read as one: those come last
        "plot": {"colors": sorted(s["colors"], key=lambda c: _far(c, s["accent"]) < APART), "limit_color": s["accent"], "ink": s["ink"], "grid_color": s["grid"], "reference_color": s["ink"],
                 "ground": s["ground"] or WHITE, "label_fill": s["tag_fill"], "label_corner_mm": min(s["tag_corner_mm"], 3),
                 "label_border": ("ink" if s["tag_border"] else "series") if s["tag_fill"] else None},
        "space": {"ramp": s["ramp"]},
    }


def _sections() -> dict:
    from . import chart_look
    return {**ds.SECTIONS, **chart_look.SECTIONS}


def charts(raw: dict) -> dict:
    """The sections of the data figures (``chart_look``) in the table of a whole set."""
    from . import chart_look
    full = spread(raw)
    return {name: full[name] for name in chart_look.SECTIONS}


def spread(raw: dict) -> dict:
    """The table of a whole set: what was read, and for all other kinds the program's own style in the colours and
    line work of the picture."""
    out = ds.house()
    sections = _sections()
    out.update({k: raw[k] for k in ("name", "source", "seen", "shared") if k in raw})
    out.setdefault("name", "")
    if "source" not in raw:
        out["source"] = ""
    for section, fields in _echo(common(raw)).items():
        out.setdefault(section, {}).update(fields)
    for section in sections:
        if isinstance(raw.get(section), dict) and section != "shared":
            out.setdefault(section, {}).update(raw[section])
    if {"border", "border_colors"} & set(raw.get("frames") or {}) and "title_color" not in raw["frames"]:
        out["frames"]["title_color"] = None         # frames that were read off the picture: a title has the colour of its frame
    return out


# a picture of one kind that shows how the others are drawn too
COVERS = {"system": ("circuit", "control")}


def seen(raw: dict) -> list[str]:
    """The kinds of figure the picture shows, checked."""
    items = raw.get("seen", [])
    items = [items] if isinstance(items, str) else items
    if not isinstance(items, list) or not all(isinstance(k, str) for k in items) or set(items) - set(KINDS):
        raise ds.StyleError("seen 写参考图里有哪几类图，可选 " + "、".join(f"{k}（{v[0]}）" for k, v in KINDS.items()))
    return list(dict.fromkeys(items))


def told(raw: dict) -> dict:
    """For the reader: which kinds follow the picture itself, which only take its colours and line work, and what those are."""
    kinds = seen(raw)
    follows = list(dict.fromkeys([*kinds, *(c for k in kinds for c in COVERS.get(k, ()))]))
    s = common(raw)
    missing = [k for k in kinds if KINDS[k][2] and not any(raw.get(x) for x in KINDS[k][2] if x in _sections())]
    return {"seen": [{"kind": k, "name": KINDS[k][0]} for k in follows],
            "echoed": [{"kind": k, "name": KINDS[k][0]} for k in KINDS if k not in follows],
            "shared": {k: v for k, v in s.items() if k != "from"}, "read_from_picture": s["from"],
            **({"unread": [f"seen 里有{KINDS[k][0]}，但 {'、'.join(KINDS[k][2])} 一项都没写，这一类会按默认画法加参考图配色画。" for k in missing]} if missing else {})}


def guide() -> dict:
    """What to do with a picture before anything is measured: say what kinds it shows."""
    return {"first": "说出这张图里有哪几类图，写进 seen；一张图里有几类就都写，用 crop 分别放大量",
            "kinds": {k: {"name": name, "recognise": how, "sections": list(sections)}
                      for k, (name, how, sections) in KINDS.items()},
            "then": "每一类用 read_figure_style(path, figure=类名, crop, spots) 量，把读到的字段写进对应的 section；shared 写整套图共用的配色和线条，"
                    "不写就从读到的 section 里取。没有出现在图里的类不用写：它们按程序自带的画法画，换上同一套颜色、线宽、圆角和名称框",
            "shared": ds.guide(["shared"])["sections"]["shared"]}


def _scene_look(style: dict, s: dict) -> dict:
    """How the enlarged views, the converter boxes and the words of a scene are finished, as far as the picture says it:
    its frames become the edge of a view, its name boxes stand under the powers on the bands."""
    read = {name: style.get(name) or {} for name in ("frames", "blocks", "signals")}
    frames, whole, out = read["frames"], ds.load(style), {}
    if "shadow" in s["from"]:
        out["shadow"] = s["shadow"]
    if "corner_mm" in s["from"]:
        out |= {"corner_mm": min(s["corner_mm"], 4), "box_corner_mm": min(s["corner_mm"], .8)}
    if {"fill", "border"} & set(frames):
        look = whole["frames"]
        edge = look["border_colors"][0] if look["border"] else None
        out |= {"panel": pale(look["fill"][0]) if look["fill"] else None, "border": edge}
        if edge:
            out |= {"border_dash": "dashed" if look["border"] == "dashdot" else look["border"], "border_pt": min(look["border_pt"], 1.2)}
        if "title_style" in frames:
            out["title"] = look["title_style"]
        out["title_color"] = legible(look["title_color"] or edge or s["ink"], 4.5)
    elif s["ground"] or "tints" in s["from"]:
        out["panel"] = pale(s["ground"] or s["tints"][0])
    if "corner_mm" in read["blocks"]:
        out["box_corner_mm"] = min(whole["blocks"]["corner_mm"], .8)
    if "label_style" in read["signals"]:
        out["named"] = whole["signals"]["label_style"]
    if s["tag_fill"]:
        out |= {"tag": s["tag_fill"], "tag_border": s["tag_border"], "tag_corner_mm": min(s["tag_corner_mm"], 2)}
    return out


def scene(raw: dict, style: dict) -> tuple[dict, list[str]]:
    """A scene table (``scene_figure``) with its named colours taken from the picture, each to the nearest hue, and what
    changed.  A tint stays as light as it was: bands that a grey print keeps apart stay apart."""
    from .scene_shapes import Inks, light, tint
    from .style_presets import _match
    old = Inks(raw.get("colors") if isinstance(raw, dict) else None)
    s = common(spread(style) if is_family(style) else style)
    if isinstance(raw, dict):
        raw = {**raw, "look": {**_scene_look(style, common(style)), **(raw.get("look") or {})}}
    if not old.named:
        return raw, []
    slots = [legible(c, 4.5) for c in s["colors"][:max(3, len(old.named))]]
    new = _match(old.named, slots, [legible(s["soft"], 4.5), legible(s["ink"], 4.5)])
    colors = {name: {"line": new[name], "tint": tint(new[name], light(old.tints[name + "-tint"]))} for name in old.named}
    return {**raw, "colors": colors}, [f"{name}：{old.named[name]} 换成 {new[name]}" for name in old.named]


# ---- the same colours for the figures that go through a preset ----------------------------------------------------
@lru_cache(maxsize=32)
def _preset(text: str):
    from .style_presets import Preset, Tone
    raw = json.loads(text)
    s = common(raw)
    lines = [*s["colors"], *[mix(s["ink"], WHITE, k) for k in (.2, .45, .6)]]

    read = s["tints"] if "tints" in s["from"] else []

    def tone(i):
        line = lines[i]
        tint = read[i] if len(read) > i else pale(mix(line, WHITE, .86))
        light = _hls(line)[1]
        return Tone(line, legible(line, 4.5, tint), tint, lines[i + 3] if len(lines) > i + 3 else _shade(line, light - .16 if light > .42 else light + .2))
    cold = coldest(lines[:5])
    grey = mix(s["ink"], cold, .4)
    panels = [mix(grey, WHITE, k) for k in (.95, .92, .96, .90)]       # neutral: a tint beside parallel phases would read as one
    name = str(raw.get("name") or "").strip() or "参考图"
    # what was read off frames and blocks themselves goes to the ordinary circuit and controller as it stands
    frames, blocks = raw.get("frames") or {}, raw.get("blocks") or {}
    whole = ds.load(raw)
    frame = {"fill": whole["frames"]["fill"], "border": {"dashdot": "dashed"}.get(whole["frames"]["border"], whole["frames"]["border"]),
             "colors": whole["frames"]["border_colors"], "width": whole["frames"]["border_pt"]} if {"fill", "border"} & set(frames) else None
    block = {"fill": whole["blocks"]["fill"] or [WHITE], "border": whole["blocks"]["border"],
             "corner_cm": min(whole["blocks"]["corner_mm"] / 10, .3)} if {"fill", "border"} & set(blocks) else None
    return Preset("reference", name, name, (tone(0), tone(1), tone(2)), ink=mix(mix(s["ink"], WHITE, .22), cold, .3), soft=mix(s["ink"], WHITE, .45),
                  faint=mix(s["ink"], WHITE, .28), accent=s["accent"], panels=tuple(panels), box=pale(mix(s["ink"], WHITE, .86), .7),
                  regulator=pale(mix(lines[0], WHITE, .84), .7), limiter=pale(mix(lines[1], WHITE, .8), .66), table=text,
                  corner_cm=min(s["corner_mm"], 4) / 10, shadow=s["shadow"], ground=s["ground"], grid=s["grid"],
                  tag=(s["tag_fill"], s["tag_border"]) if s["tag_fill"] else None, frame=frame, block=block)


def compact(raw: dict) -> dict:
    """The table as a project keeps it: checked, without the fields nobody read."""
    ds.load(raw)
    out = {"format": ds.FORMAT, **{k: deepcopy(raw[k]) for k in ("name", "source", "shared", *_sections()) if raw.get(k)}, "seen": seen(raw)}
    return out


def preset(raw: dict):
    """The preset (``style_presets.Preset``) that belongs to a table of a whole set."""
    if not is_family(raw):
        raise ds.StyleError("这份画法表没有 seen 和 shared，只管一张图；要用到整套图，先写 seen（参考图里有哪几类图）")
    return _preset(json.dumps(compact(raw), ensure_ascii=False, sort_keys=True))
