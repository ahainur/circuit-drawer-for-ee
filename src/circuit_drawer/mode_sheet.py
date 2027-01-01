"""Operating-mode figure in a style read off a reference picture (``drawing_style``).

The circuit, the modes and the current directions are the project's.  The circuit is drawn by the
ordinary emitter; this module fades and thickens parts through ``modes.Paint`` and lays the current
path, panel titles and marks over it.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field, replace
import json
import math
import re
import time

from . import drawing_style as ds, mode_paths, style_parts, switch_cells
from .emit import emit, weighted
from .free_text import along, centre, line_box, spot, words
from .geometry import Box, Scale, annotation_box, text_size
from .layout import SWITCHES, Layout
from .mode_scene import ModeScene
from .modes import WINDINGS, Mode, ModeError, Paint, Style, _k
from .profiles import Profile, get_profile
from .validate import check, extent

PT = 2.54 / 72.27                  # cm
MAX_MODES = 16
WINDING = .1                       # cm from the middle of a winding to its edge
CLEAR = .22                        # cm between the head of a path and the corner at the part it stops at
SYMBOLS = (1, .92, .85, .78, .7, .62)       # symbol sizes tried until the circuit fits its panel


class SheetError(ValueError):
    pass


@dataclass
class Panel:
    name: str
    tex: str
    box: Box
    color: str
    record: dict = field(default_factory=dict)


@dataclass
class Sheet:
    tex: str
    evidence: dict
    notes: list[str]
    trace: dict = field(default_factory=dict)      # what was put on the page, for ``content_check``


class _Paint(Paint):
    """Idle names fade with their parts when the style asks for it."""
    faded = ""

    def label_ink(self, el_id: str) -> str:
        return self.faded if self.faded and el_id not in self.lit.parts else self.ink


def bare(raw: dict) -> dict:
    """The circuit alone: the house look's frames, arrows and pictures belong to another style."""
    out = deepcopy(raw)
    if "modules" in out:
        raise SheetError("带模块的图还不能按参考图画法出图：先在编辑器里把模块解散成普通器件，再存一份")
    for key in ("regions", "callouts", "blocks", "images", "glyphs", "meters", "figure", "control_view", "closed_loop",
                "waveform"):
        out.pop(key, None)
    for e in out["elements"]:
        if isinstance(e.get("opts"), dict):
            for key in ("color", "current", "current_side"):
                e["opts"].pop(key, None)
    return out


def fitted(make, width_cm: float, style: dict, *, name: str, spread: bool = True):
    """(drawing, layout, profile, report, added parts) at the largest symbol size that passes the checker.

    ``make((x, y))`` returns the drawing for a scale: parts added beside the switches
    keep a printed distance, so their coordinates depend on it.  A drawing too crowded for the
    width gets its columns and rows spaced for print (``spacing.tidy``: order and connections stay);
    without ``spread`` only when it cannot be drawn otherwise, not to free a name."""
    text, circuit = style["text"], style["circuit"]
    base = get_profile("ieee-single")

    def lettered(scale):
        raw, added = make(scale)
        for e in raw["elements"]:
            opts = {k: v for k, v in (e.get("opts") or {}).items() if k != "font_weight"}
            e["opts"] = {**opts, "font_weight": "bold"} if text["bold"] else opts
        return raw, added
    problem, best, too_large = "电路校验未通过", None, False      # too_large: for the search of ``tidy``, at any size
    for size in SYMBOLS:
        k = size * circuit["symbol_scale"]
        # the checker measures text in Times; wider faces get the room they need
        prof = Profile(name, width_cm=width_cm, font_pt=round(text["size_pt"] * ds.WIDTH[text["family"]], 3),
                       line_pt=circuit["line_pt"], bipole_len=round(base.bipole_len * k, 4),
                       transistor_scale=round(base.transistor_scale * k, 4), dot_pt=circuit["dot_pt"],
                       min_scale=.55, max_scale=1.2, y_min_scale=.75, y_max_scale=1.1)
        scale = (.8, 1.0)
        for _ in range(4):
            raw, added = lettered(scale)
            layout = Layout.from_dict(raw)
            report = check(layout, prof)
            if not added or math.dist(scale, (report.scale.x, report.scale.y)) < 1e-3:
                break
            scale = (report.scale.x, report.scale.y)
        if not report.ok and report.scale.y < 1:
            # the width sets the horizontal scale; rows that then stand too close may keep their height
            tall = replace(prof, y_min_scale=1.0)
            higher = check(layout, tall)
            if higher.ok:
                prof, report = tall, higher
        if report.ok:
            raw, layout, report = _names_off_lines(raw, layout, prof, report)
        covered = _covered(report) if report.ok else 99
        if covered and (spread or not report.ok) and not too_large:
            # columns or rows that stand too close for this width, or a name printed over its neighbour
            plain, more = lettered((1.0, 1.0))
            result, hopeless = _tidied(plain, prof)
            too_large = too_large or hopeless
            now = check(result.layout, prof) if result.changed else report
            if now.ok and _covered(now) < covered:
                raw, layout, report, added = result.layout.to_dict(), result.layout, now, more
                covered = _covered(now)
        if report.ok and covered and report.scale.y < 1:
            # still crowded, and the rows were lowered along with the width: they keep their height before all symbols shrink
            tall = replace(prof, y_min_scale=1.0)
            more = _names_off_lines(raw, layout, tall, check(layout, tall))
            if more[2].ok and _covered(more[2]) < covered:
                prof, (raw, layout, report) = tall, more
                covered = _covered(report)
        if report.ok and (best is None or covered < best[0]):
            best = covered, (raw, layout, replace(prof, font_pt=text["size_pt"]), report, added)
        if best and (not best[0] or not spread):
            break
        if not report.ok:
            problem = "；".join(str(i) for i in report.errors[:3])
    if best is None:
        raise SheetError(f"电路在 {width_cm:.1f} cm 宽里画不下：{problem}")
    return best[1]


_TIDIED: dict[tuple[str, Profile], object] = {}


def _tidied(raw: dict, prof: Profile):
    """(what ``spacing.tidy`` makes of a drawing, whether it ran out of time for nothing).  Its search takes seconds on a large
    circuit, so it is done once for each drawing and size: a figure is measured first and then drawn several times over."""
    from .spacing import BUDGET_S, tidy
    key = json.dumps(raw, sort_keys=True, ensure_ascii=False, default=str), prof
    if key not in _TIDIED:
        while len(_TIDIED) >= 64:
            _TIDIED.pop(next(iter(_TIDIED)), None)
        began = time.monotonic()
        result = tidy(Layout.from_dict(raw), prof)
        _TIDIED[key] = result, not result.changed and time.monotonic() - began >= BUDGET_S
    return _TIDIED[key]


LABEL_HITS = ("text-on-line", "text-overlap", "text-on-symbol")


def _covered(report) -> int:
    """How many names stand on a line, on another name or on a symbol."""
    return sum(i.code in LABEL_HITS for i in report.issues)


def _names_off_lines(raw: dict, layout: Layout, prof: Profile, report):
    """A part's name that a wire runs through moves to the part's other side when that side is free: a thick
    current path over that wire would cover the name altogether."""
    for k, e in enumerate(raw["elements"]):
        name = f"label of {e['id']} "
        if len(e.get("pins") or {}) != 2 or not any(i.code == "text-on-line" and i.message.startswith(name) for i in report.issues):
            continue
        (ax, ay), (bx, by) = e["pins"].values()
        sides = ("left", "right") if abs(ay - by) > abs(ax - bx) else ("above", "below")
        for side in sides:
            if side == e.get("label_pos"):
                continue
            moved = {**raw, "elements": [{**q, "label_pos": side} if n == k else q for n, q in enumerate(raw["elements"])]}
            tried = Layout.from_dict(moved)
            now = check(tried, prof)
            if now.ok and _covered(now) < _covered(report):
                raw, layout, report = moved, tried, now
                break
    return raw, layout, report


def circuit_tex(layout, prof, report, style, paint=None) -> str:
    """The circuit's own picture, coordinates in layout units, without the document around it."""
    layout, behind = style_parts.dressed(layout, report.scale, prof, style, paint)
    tex = emit(layout, prof, report, paint=paint)
    body = style_parts.symbols(tex.split(r"\begin{circuitikz}", 1)[1].split("\n", 1)[1].rsplit(r"\end{circuitikz}", 1)[0], style)
    if paint is None and style["circuit"]["color"] != "#000000":
        body = rf"\begin{{scope}}[color={ds.tikz_ink(style['circuit']['color'])}]" + "\n" + body + "\\end{scope}\n"
    return behind + body


def document(body: str, style: dict, *, cjk: bool) -> str:
    """A standalone page around finished pictures."""
    from .emit import preamble
    base = get_profile("ieee-single")
    head = preamble(replace(base, font_pt=style["text"]["size_pt"]), cjk)
    return ds.dressed(head + body + ("\\end{CJK}\n" if cjk else "") + "\\end{document}\n", style["text"]["family"])


def picture(body: str, prof: Profile, scale: Scale, *, box: Box | None = None) -> str:
    """One circuitikz picture at the printed scale; symbol sizes are set for it alone."""
    n = lambda v: f"{v:.5g}"
    bound = ("" if box is None else
             rf"\path[use as bounding box] ({box.x0 / scale.x:.4f},{box.y0 / scale.y:.4f}) rectangle "
             rf"({box.x1 / scale.x:.4f},{box.y1 / scale.y:.4f});" + "\n")
    return (rf"{{\ctikzset{{bipoles/length={n(prof.bipole_len)}cm, transistors/scale={n(prof.transistor_scale)}}}%" + "\n"
            rf"\begin{{circuitikz}}[x={n(scale.x)}cm, y={n(scale.y)}cm, line width={n(prof.line_pt)}pt, cute inductors, "
            "european resistors, american voltages, baseline=(current bounding box.north)]\n"
            + bound + body + "\\end{circuitikz}}")


def caption_text(text, where: str, limit: int = 120) -> str:
    try:
        return words(text, where, limit)
    except ValueError as exc:
        raise SheetError(str(exc)) from None


# ---- one panel ---------------------------------------------------------------------------------------
def lettering_room(prof: Profile, style: dict) -> Profile:
    """The profile that measures names in the figure's own face (the built-in metrics are Times)."""
    return replace(prof, font_pt=round(prof.font_pt * ds.WIDTH[style["text"]["family"]], 3))


def obstacles(layout, report, prof, without: str = "") -> list[Box]:
    """Everything the drawing holds; ``without``: a part whose name is about to move."""
    from .validate import footprints
    s = report.scale
    fps = footprints(layout, s, prof)
    boxes = [b for k, f in fps.items() for b in f.bodies + (f.labels if k != without else [])]
    boxes += [line_box(p, q, .02) for f in fps.values() for p, q in f.leads]
    boxes += [annotation_box(a, s, prof) for a in layout.annotations]
    boxes += [line_box((p[0] * s.x, p[1] * s.y), (q[0] * s.x, q[1] * s.y), .02) for w in layout.wires for p, q in zip(w, w[1:])]
    return boxes


def node_labels(layout, report, prof, nodes: dict[str, str], taken: list[Box],
                width: float) -> tuple[str, list[str], list[Box]]:
    """Names of circuit nodes, each beside the pin it was given for."""
    pins = {f"{e.id}.{n}": p for e in layout.elements for n, p in e.pins.items()}
    out, missed, boxes = "", [], []
    for ref, text in nodes.items():
        if ref not in pins:
            raise SheetError(f"nodes 里的 {ref} 不是图上的引脚（写成 器件.引脚，如 S1.s）")
        text = caption_text(text, f"nodes 里 {ref} 的名字", 40)
        s = report.scale
        at = (pins[ref][0] * s.x, pins[ref][1] * s.y)
        box = spot(at, text, prof.font_pt, taken, width=width)
        if box is None:
            missed.append(ref)
            continue
        taken.append(box)
        boxes.append(box)
        x, y = centre(box)
        out += rf"\node[inner sep=0pt] at ({x:.3f}cm,{y:.3f}cm) {{{text}}};" + "\n"
    return out, missed, boxes


STEP = {"high": "(0,0) -- (.10,0) -- (.10,.24) -- (.40,.24)", "low": "(0,.24) -- (.10,.24) -- (.10,0) -- (.40,0)",
        "rise": "(0,0) -- (.10,0) -- (.30,.24) -- (.40,.24)", "fall": "(0,.24) -- (.10,.24) -- (.30,0) -- (.40,0)"}


def node_level(cells: set[str], leg: tuple[str, str], mode: dict, before: set[str]) -> str | None:
    """The level of a leg's middle node: which switch holds it, or which one held it before."""
    upper, lower = leg
    if mode.get("commutation"):
        if upper in cells and lower in cells:
            return "fall" if upper in before else "rise"
        return None
    if (upper in cells) == (lower in cells):
        return None
    return "high" if upper in cells else "low"


def state_colors(cells: list[set[str]], modes: list[dict], style: dict) -> tuple[list[str], dict]:
    """(colour of each panel, what each colour stands for)."""
    path = style["path"]
    inks, meaning = path["colors"], {}
    if path["color_by"] == "mode":
        out = [inks[i % len(inks)] for i in range(len(modes))]
        return out, {m["name"]: c for m, c in zip(modes, out)}
    if path["color_by"] in ("one", "loop"):
        return [inks[0]] * len(modes), {"电流路径": inks[0]}
    out = []
    keys: list[frozenset] = []
    for here, mode in zip(cells, modes):
        if mode.get("commutation"):
            color = path["commutation_color"] or inks[-1]
            meaning["换流（只有结电容通过电流）"] = color
        else:
            key = frozenset(here)
            if key not in keys:
                keys.append(key)
            color = inks[keys.index(key) % len(inks)]
            meaning["、".join(sorted(key)) + " 导通" if key else "开关都不导通"] = color
        out.append(color)
    return out, meaning


def _arch_repair(points, scale, layout, graph, lit, prof, style) -> str:
    """Wipe the thin arches the path covers with wider ones, and mend the wire they cross."""
    out = ""
    s = style
    for x, y in points:
        out += (rf"\draw[white,line width={max(s['circuit']['line_pt'], s['active']['line_pt'] or 0) * 2.2 + .6:.2f}pt] "
                rf"({x - mode_paths.HOP_R:.4f}cm,{y:.4f}cm) arc[start angle=180,end angle=0,radius={mode_paths.HOP_R}cm];" + "\n")
        at = (x / scale.x, y / scale.y)
        for i, e in enumerate(graph.edges):
            if e.wire >= 0 and abs(e.a[0] - at[0]) < 1e-3 and abs(e.b[0] - at[0]) < 1e-3 \
                    and min(e.a[1], e.b[1]) < at[1] < max(e.a[1], e.b[1]):
                on = i in lit.edges
                ink = s["active"]["color"] if on else s["inactive"]["color"]
                wide = (s["active"]["line_pt"] or prof.line_pt) if on else prof.line_pt
                r = mode_paths.HOP_R * 1.6
                out += rf"\draw[color={ds.tikz_ink(ink)},line width={wide:.3g}pt] ({x:.4f}cm,{y - r:.4f}cm) -- ({x:.4f}cm,{y + r:.4f}cm);" + "\n"
    return out


def _bodies(layout, fps, scale: Scale) -> dict[str, list[Box]]:
    """The symbols a path beside the wires goes round: of a transformer each winding, not the whole."""
    out = {k: f.bodies for k, f in fps.items()}
    for e in layout.elements:
        if e.kind == "transformer":
            at = {n: (p[0] * scale.x, p[1] * scale.y) for n, p in e.pins.items()}
            out[e.id] = [Box(at[a][0] - WINDING, min(at[a][1], at[b][1]), at[a][0] + WINDING, max(at[a][1], at[b][1]))
                         for a, b in WINDINGS.values() if a in at and b in at]
            # the core between the windings is nobody's way
            left, right = sorted((at["p1"][0], at["s1"][0]))
            if right - left > 2 * WINDING:
                middle = (left + right) / 2
                out[f"{e.id} core"] = [Box(middle - .08, min(y for _, y in at.values()), middle + .08, max(y for _, y in at.values()))]
    return out


def grown(b: Box, d: float) -> Box:
    return Box(b.x0 - d, b.y0 - d, b.x1 + d, b.y1 + d)


def _moved_name(box: Box, taken: list[Box], own: list[Box] = (), others: list[Box] = ()) -> Box | None:
    """The name's box moved as little as possible to where nothing touches it.

    A tight place near beats a roomy one far off; farther off it has to stay nearer to its own part than to any other."""
    steps = sorted(((i * .04, j * .04) for i in range(-38, 39) for j in range(-38, 39)), key=lambda d: math.hypot(*d))
    apart = lambda p, q: math.hypot(max(p.x0 - q.x1, q.x0 - p.x1, 0), max(p.y0 - q.y1, q.y0 - p.y1, 0))
    for reach, room in ((.25, .03), (.25, .01), (1.5, .03), (1.5, .01)):
        for dx, dy in steps:
            if math.hypot(dx, dy) > reach:
                break
            there = Box(box.x0 + dx, box.y0 + dy, box.x1 + dx, box.y1 + dy)
            if any(there.overlaps(o, room) for o in taken):
                continue
            here = min((apart(there, o) for o in own), default=0)
            if reach < 1 or here < .45 and here + .05 < min((apart(there, o) for o in others), default=9):
                return there
    return None


def path_layer(paths: list, color_of, mode: dict, layout, graph, lit, prof, report, style) -> tuple[str, list, dict]:
    """(TikZ of the path, its finished lines, what could not be done)."""
    p, s = style["path"], report.scale
    from .validate import footprints
    fps = footprints(layout, s, lettering_room(prof, style))
    width_cm = p["width_pt"] * PT
    head_cm = p["head_pt"] * PT
    out, done, arches_at = [], [], []
    dash = ds.dash(p["commutation_dash"] if mode.get("commutation") else p["dash"], p["width_pt"])
    radius = mode_paths.arch_radius(width_cm)
    finished = []
    hits = []
    bodies = _bodies(layout, fps, s)
    marks = [((x * s.x, y * s.y), mode_paths.HOP_R) for x, y in layout.hops] + \
        [((x * s.x, y * s.y), prof.dot_pt * PT) for x, y in report.junctions]
    # the ratio of a transformer stays where the symbol has it; its polarity dots may be passed over
    windings = {e.id for e in layout.elements if e.kind == "transformer"}
    printed = {k: [grown(b, .04) for b in f.labels if k not in windings or b.x1 - b.x0 > .2] for k, f in fps.items()}
    dots = [grown(b, .02) for k, f in fps.items() if k in windings for b in f.labels if b.x1 - b.x0 <= .2]
    wires = [((e.a[0] * s.x, e.a[1] * s.y), (e.b[0] * s.x, e.b[1] * s.y)) for e in graph.edges if e.wire >= 0]
    texts = [annotation_box(a, s, lettering_room(prof, style)) for a in layout.annotations]
    laid, heads = [], []
    for line in paths:
        if p["place"] == "beside":
            line, met = mode_paths.placed_beside(line, p["offset_mm"] / 10 * (1 + .9 * line.loop), bodies, printed, windings, laid, wires, dots, texts)
            hits += met
            laid.append(line)
        end = mode_paths.finish(line, heads=p["heads"] if p["head"] else None, spacing=p["spacing_mm"] / 10,
                                head_cm=head_cm, width_cm=width_cm, clear=CLEAR, ring=p["place"] == "beside",
                                avoid=[b for f in fps.values() for b in (*f.bodies, *f.labels)] + heads if p["place"] == "beside" else [],
                                marks=marks if p["place"] != "beside" else ())
        finished.append(end)
        heads += [Box(x - head_cm, y - head_cm, x + head_cm, y + head_cm) for (x, y), _ in end.heads]      # two heads do not touch
    for end in finished:
        color = color_of(end.loop)
        arches = mode_paths.hops_on(end, layout.hops, s, radius) if p["place"] == "on" else {}
        arches_at += [(x, end.points[i][1]) for i, xs in arches.items() for x in xs]
        open_at = mode_paths.between_plates(end, layout, bodies) if p["place"] == "on" else {}
        text = mode_paths.path_tex(end.points, arches, radius, open_at)
        if p["place"] in ("on", "beside"):
            if p["place"] == "on" and p["halo_pt"]:
                for i, xs in arches.items():
                    way = 1 if end.points[i + 1][0] > end.points[i][0] else -1
                    for x in xs:
                        out.append((1, rf"\draw[white,line width={p['width_pt'] + 2 * p['halo_pt']:.3g}pt] ({x - radius:.4f},{end.points[i][1]:.4f}) "
                                       rf"arc[start angle=180,end angle=0,radius={radius:.4f}cm];" + "\n"))
            at_end = p["heads"] == "end" and end.heads and math.dist(end.heads[-1][0], end.points[-1]) < 1e-6
            opts = [f"color={ds.tikz_ink(color)}", f"line width={p['width_pt']:g}pt", "line join=round"]
            if dash:
                opts.append(dash)
            if at_end:
                opts.append("-{" + ds.head(p["head"], p["head_pt"]) + "}")
            out.append((2 if arches else 0, rf"\draw[{', '.join(opts)}] {text};" + "\n"))
            rest = [] if at_end else end.heads
        else:
            rest = end.heads
        for (x, y), angle in rest:
            back = head_cm * 1.02
            x0, y0 = x - math.cos(math.radians(angle)) * back, y - math.sin(math.radians(angle)) * back
            wide = p["width_pt"] if p["place"] != "wire" else style["active"]["line_pt"] or prof.line_pt
            out.append((3, rf"\draw[color={ds.tikz_ink(color)},line width={wide:g}pt,-{{{ds.head(p['head'], p['head_pt'])}}}] "
                           rf"({x0:.4f},{y0:.4f}) -- ({x:.4f},{y:.4f});" + "\n"))
        done.append(end)
    out.sort(key=lambda item: item[0])
    body = _arch_repair(arches_at, s, layout, graph, lit, prof, style)
    body += "\\begin{scope}[x=1cm,y=1cm]\n" + "".join(t for _, t in out) + "\\end{scope}\n"
    # a name the path runs through moves aside, or stands on a white ground where there is no room;
    # ``draw`` leaves it out of the circuit
    over = [n for n in dict.fromkeys(hits) if layout.element(n).label and layout.element(n).kind != "transformer"]
    names = []
    for name in over:
        el = layout.element(name)
        fade = style["inactive"]["labels"] and name not in lit.parts
        ink = f",text={ds.tikz_ink(style['inactive']['color'])}" if fade else ""
        text = weighted(el.label, el.opts.get("font_weight", "normal"))
        for box in fps[name].labels:
            if el.label.startswith("$") and el.label.endswith("$"):        # letters of mathematics are never as wide as Courier
                w, h = text_size(el.label, prof.font_pt * min(ds.WIDTH[style["text"]["family"]], ds.WIDTH["computer-modern"]))
                box = Box(*(c - z / 2 for c, z in zip(centre(box), (w, h))), *(c + z / 2 for c, z in zip(centre(box), (w, h))))
            rest = obstacles(layout, report, lettering_room(prof, style), without=name) + \
                [line_box(a, b, width_cm / 2 + .02) for l in finished for a, b in zip(l.points, l.points[1:])]
            there = _moved_name(box, rest + names, fps[name].bodies, [b for k, f in fps.items() if k != name for b in f.bodies])
            names.append(there or box)
            x, y = centre(there or box)
            fill = "" if there else "fill=white,"
            body += (rf"\node[{fill}inner sep=.8pt{ink}] at ({x:.3f}cm,{y:.3f}cm) {{{text}}};" + "\n")
    return body, done, {"over_names": over, "names": names}


def _in_series(layout, loop) -> list[str]:
    """The inductors that carry the whole current of a loop; one with a branch in parallel carries a share."""
    return [g.strip().partition(":")[0] for g in map(str, loop) if "|" not in g and layout.element(g.strip().partition(":")[0]).kind == "L"]


def current_name(layout, loop, modes) -> str | None:
    """$i_{Lr}$ from the inductor in series in the loop, the one that is so in most modes first."""
    often = Counter(n for m in modes for n in {n for l in m["loops"] for n in _in_series(layout, l)})
    here = _in_series(layout, loop)
    if not here:
        return None
    el = layout.element(max(here, key=lambda n: often[n]))
    inner = re.sub(r"\\(?:mathrm|text|rm)\b|[\s{}$_]", "", el.label or el.id) or el.id
    return rf"$i_{{{inner}}}$"


def draw(raw: dict, style: dict, *, modes: list[str] | None = None, titles: dict[str, str] | None = None,
         nodes: dict[str, str] | None = None, commutation: bool = False, lang: str | None = None, mark: str = "") -> Sheet:
    """The figure as one TeX document, with what was drawn and what every panel was checked for.

    ``mark`` is printed under it: the word on a record that no acceptance rests on."""
    from .paper_stages import language
    if not isinstance(raw.get("modes"), list) or not raw["modes"]:
        raise SheetError("工程里还没有模态。先用 identify_modes 从仿真识别，或在 modes 里写出每个模态的回路")
    lang = language(raw, lang)
    clean = bare(raw)
    path, sheet, notes = style["path"], style["sheet"], []
    shows = style["switch"]["shows"] or []
    if commutation and "capacitance" not in shows:
        raise SheetError("换流区间里电流只走结电容：画法表的 switch.shows 须含 capacitance")
    names = [str(m.get("name", "mode")) for m in clean["modes"]]
    if modes is not None:
        if missing := [m for m in modes if m not in names]:
            raise SheetError(f"工程里没有模态 {'、'.join(missing)}；现有 {'、'.join(names)}")
        clean["modes"] = [clean["modes"][names.index(m)] for m in modes]
    if any(not m.get("loops") for m in clean["modes"]):
        lacking = [str(m.get("name")) for m in clean["modes"] if not m.get("loops")]
        raise SheetError(f"模态 {'、'.join(lacking)} 只写了导通器件，没有回路，画不出电流方向；"
                         "用 identify_modes 识别，或在 modes 里补上 loops")
    has_switch = any(e["kind"] in SWITCHES for e in clean["elements"])
    columns = sheet["columns"]
    gap = sheet["gap_mm"] / 10
    tried = []

    def make(scale):
        if not shows or not has_switch:
            return clean, {}
        errors = []
        for side in ("left", "right"):
            try:
                out, added = switch_cells.split(clean, shows, scale, side=side)
            except switch_cells.CellError as exc:
                errors.append(str(exc))
                continue
            tried.append(side)
            return out, added
        raise SheetError(errors[0])

    while True:
        width = (sheet["width_cm"] - gap * (columns - 1)) / columns - .1
        try:
            drawn, layout, prof, report, added = fitted(make, width, style, name="mode-sheet")
            break
        except SheetError:
            if columns == 1:
                raise
            columns -= 1
    if columns != sheet["columns"]:
        notes.append(f"电路较宽，每行改排 {columns} 个（画法表要 {sheet['columns']} 个）")
    todo = drawn["modes"]
    if commutation:
        todo, more = switch_cells.commutations(drawn, report.nets, added)
        notes += more
        if len(todo) == len(drawn["modes"]):
            notes.append("相邻模态之间没有找到桥臂换流，没有增加换流区间")
    if len(todo) > MAX_MODES:
        raise SheetError(f"一张图最多画 {MAX_MODES} 个模态，现在 {len(todo)} 个；用 modes 选出要画的")
    switches = {e.id for e in layout.elements if e.kind in SWITCHES}
    cells = [set().union(*(switch_cells.cells_of(l, switches, added) for l in m["loops"])) for m in todo]
    colors, meaning = state_colors(cells, todo, style)
    scene = ModeScene(layout, prof, report)
    graph = scene.graph
    legs = switch_cells.legs(layout, report.nets)
    width = ds.WIDTH[style["text"]["family"]]
    base_taken = obstacles(layout, report, lettering_room(prof, style))
    names_tex, missed, name_boxes = node_labels(layout, report, prof, nodes or {}, base_taken, width)
    if missed:
        notes.append(f"{'、'.join(missed)} 旁边没有空位，节点名没有写上")
    pins = {f"{e.id}.{n}": _k(p) for e in layout.elements for n, p in e.pins.items()}
    off = style["inactive"]["color"]
    body_box = union([extent(layout, report.scale, lettering_room(prof, style)), *name_boxes, *style_parts.bands(layout, report.scale, prof, style)])
    panels: list[Panel] = []
    traced = []
    for i, (item, here, color) in enumerate(zip(todo, cells, colors)):
        mode = Mode.from_dict(item)
        try:
            lit = scene.draw(mode, 0)
        except ModeError as exc:
            raise SheetError(str(exc)) from None
        if lit.problems:
            raise SheetError("模态和器件的导通方向对不上：" + "；".join(lit.problems[:3]))
        conducting = {k: set(v) for k, v in lit.parts.items()}
        if style["active"]["whole_switch"]:
            for name in here:
                extra = [p for p in (added.get(name, {}).get("diode"), added.get(name, {}).get("capacitance")) if p]
                for part in (name, *extra):
                    lit.parts.setdefault(part, set()).add("")
                lit.channel.add(name)
                low, high = switch_cells.ENDS[layout.element(name).kind]
                for end in (0, 1):
                    points = [pins[f"{name}.{(low, high)[end]}"]]
                    points += [min((pins[f"{p}.a"], pins[f"{p}.b"]), key=lambda q: abs(q[1] - points[0][1])) for p in extra]
                    lit.edges |= graph.tree(points) or set()
        wire = path["place"] == "wire"
        active = color if wire else style["active"]["color"]
        st = Style(color=active, off_color=off, width=(style["active"]["line_pt"] or prof.line_pt) / prof.line_pt,
                   symbol_width=(style["active"]["line_pt"] or prof.line_pt) / prof.line_pt, arrows=0)
        paint = _Paint(layout, lit, graph, prof, st)
        paint.faded = ds.tikz_ink(off).strip("{}") if style["inactive"]["labels"] else ""
        body = circuit_tex(layout, prof, report, style, paint)
        # which loops get a path, and along what
        shown = [k for k, l in enumerate(mode.loops) if path["loops"] == "all" or switch_cells.cells_of(l, switches, added)]
        lines, opposed, broken = [], [], []
        by_loop = path["place"] == "beside" or path["color_by"] == "loop"
        if path["place"] and shown:
            solved = mode_paths.trace(layout, report.nets, graph, lit_of(lit, shown), [mode.loops[k] for k in shown], report.scale,
                                      breaks=path["breaks"] or [], by_loop=by_loop)
            lines, opposed, broken = solved.lines, solved.opposed, solved.broken
        off_line = [p for l in lines for p in mode_paths.off_lit(l, layout, graph, lit, report.scale)]
        if off_line:
            raise SheetError(f"程序内部错误：{mode.name} 的电流路径有 {len(off_line)} 处离开了导通的导线")
        ink_of = (lambda loop: path["colors"][loop % len(path["colors"])]) if path["color_by"] == "loop" else (lambda loop: color)
        layer, finished, met = path_layer(lines, ink_of, item, layout, graph, lit, prof, report, style) if lines else ("", [], {})
        if met.get("over_names"):
            rest = replace(layout, elements=[replace(e, label=None) if e.id in met["over_names"] else e for e in layout.elements])
            body = circuit_tex(rest, prof, report, style, paint)
        traced.append({"mode": item, "shown": shown, "by_loop": by_loop, "lit": conducting, "lines": lines, "finished": finished,
                       "opposed": opposed, "broken": broken})
        taken = list(base_taken)
        taken += met.get("names", [])
        taken += [line_box(a, b, path["width_pt"] * PT / 2 + .02) for l in finished for a, b in zip(l.points, l.points[1:])]
        extra_tex, said = "", []
        if path["label"] and finished:
            named = {}                         # a current is named once, beside a loop it runs in
            for j, k in enumerate(shown):
                if name := current_name(layout, mode.loops[k], todo):
                    named.setdefault(name, j)
            if not by_loop:
                named = dict(list(named.items())[:1])
            for name, j in named.items():
                own = [l for l in finished if l.loop == j or not by_loop]
                longest = sorted(own, key=lambda l: -sum(math.dist(a, b) for a, b in zip(l.points, l.points[1:])))
                for line, clear in ((l, c) for c in (.24, .12) for l in longest):          # well away from the other loops, if it can be
                    apart = [line_box(a, b, clear) for l in finished if l not in own for a, b in zip(l.points, l.points[1:])]
                    if box := along(line.points, name, prof.font_pt, taken + apart, width=width):
                        break
                else:
                    notes.append(f"{mode.name}：路径旁边没有空位，电流名 {name} 没有写上")
                    continue
                taken.append(box)
                said.append(box)
                x, y = centre(box)
                extra_tex += (rf"\node[inner sep=0pt,text={ds.tikz_ink(ink_of(j) if by_loop else color)}] at ({x:.3f}cm,{y:.3f}cm) "
                              rf"{{{ds.lettered(name, 'bold')}}};" + "\n")
            if not named:
                notes.append(f"{mode.name}：路径不经过电感，电流名没有写上")
        if style["switch"]["node_mark"]:
            before = cells[i - 1] if i else cells[-1]
            for upper, lower in legs:
                level = node_level(here, (upper, lower), item, before)
                if level is None:
                    continue
                low, _ = switch_cells.ENDS[layout.element(upper).kind]
                at = pins[f"{upper}.{low}"]
                box = spot((at[0] * report.scale.x, at[1] * report.scale.y), "", prof.font_pt, taken, size=(.44, .34),
                           around=((-1, -1), (-1, 1), (1, -1), (1, 1), (-1, 0), (1, 0)))
                if box:
                    taken.append(box)
                    said.append(box)
                    extra_tex += (rf"\draw[color={ds.tikz_ink(color)},line width=.9pt,x=1cm,y=1cm,shift={{({box.x0 + .02:.3f}cm,{box.y0 + .05:.3f}cm)}}] "
                                  rf"{STEP[level]};" + "\n")
        devices = [name for name in conducting if layout.element(name).kind in SWITCHES | {"D", "scr"}]
        record = {"mode": mode.name, "loops": [" → ".join(l) for l in mode.loops], "conducting": sorted(devices),
                  "color": color, "path_lines": len(finished), "stops_at": broken,
                  "directions": directions(layout, report.nets, mode.loops)}
        if opposed:
            record["no_path"] = opposed
            notes.append(f"{mode.name}：{'、'.join(opposed)} 里两个回路方向相反，净方向不能从回路判断，没有画路径")
        if met.get("over_names"):
            record["path_over_names"] = met["over_names"]
        if item.get("commutation"):
            record["derived"] = "由前后两个模态推出的换流区间"
        box = union([body_box, *said, *met.get("names", []), *(Box(x - .12, y - .12, x + .12, y + .12) for line in finished for x, y in line.points)])
        panels.append(Panel(mode.name, body + layer + names_tex + extra_tex, box, color, record))
    if tried and tried[-1] == "right":
        notes.append("体二极管和结电容画在开关右边，左边放不下")
    common = union([p.box for p in panels])
    tex = arrange(panels, common, prof, report.scale, style, columns, titles or {}, layout, lang, mark)
    evidence = {"figure": "modes", "panels": [p.record for p in panels], "color_meaning": meaning if path["place"] else {},
                "scale_cm_per_unit": [round(report.scale.x, 4), round(report.scale.y, 4)], "columns": columns,
                "symbol_scale": round(prof.bipole_len / get_profile("ieee-single").bipole_len, 3),
                **({"added_parts": {k: {n: v for n, v in a.items() if n != "value"} | (
                    {"output_capacitance": a["value"] or "工程里没有填，按开关自带的结电容画出"} if "capacitance" in a else {})
                    for k, a in added.items()}} if added else {})}
    return Sheet(tex, evidence, notes, {"drawn": drawn, "layout": layout, "nets": report.nets, "scale": report.scale, "profile": prof,
                                        "added": added, "panels": traced, "place": path["place"]})


def union(boxes: list[Box]) -> Box:
    return Box(min(b.x0 for b in boxes), min(b.y0 for b in boxes), max(b.x1 for b in boxes), max(b.y1 for b in boxes))


def lit_of(lit, shown: list[int]):
    """The solver's traces of the chosen loops, renumbered in their order."""
    back = {k: i for i, k in enumerate(shown)}
    return replace(lit, traces=[replace(t, loop=back[t.loop]) for t in lit.traces if t.loop in back])


def directions(layout, nets, loops) -> dict[str, int]:
    """{branch: +1 when its current enters at the first pin, -1 at the second, 0 when loops oppose}."""
    from .modes import _member, _net_sequence
    out: dict[str, set[int]] = {}
    for loop in loops:
        groups = [[_member(layout, r) for r in str(g).split("|")] for g in loop]
        net = lambda m, i: nets[f"{m.el}.{m.pins[i]}"]
        seq = _net_sequence(groups, net)
        for n, group in zip(seq or [], groups):
            for m in group:
                out.setdefault(m.el + (f":{m.part}" if m.part else ""), set()).add(1 if net(m, 0) == n else -1)
    return {k: next(iter(v)) if len(v) == 1 else 0 for k, v in out.items()}


def _device_text(layout, names) -> str:
    said = []
    for name in names:
        label = (layout.element(name).label or "").strip()
        said.append(label if re.fullmatch(r"\$[^$]+\$|[A-Za-z0-9]+", label) else name.replace("_", r"\_"))
    return ", ".join(dict.fromkeys(said))


def arrange(panels: list[Panel], box: Box, prof, scale, style, columns: int, titles: dict, layout, lang: str, mark: str = "") -> str:
    """All panels on one page, each with its title where the style puts it."""
    from .compile import _panel_label
    from .geometry import has_wide
    cap, sheet = style["caption"], style["sheet"]
    size = rf"\fontsize{{{cap['size_pt']:g}}}{{{cap['size_pt'] * 1.2:g}}}\selectfont "
    unknown = set(titles) - {p.name for p in panels}
    if unknown:
        raise SheetError(f"titles 里的 {'、'.join(sorted(unknown))} 不是图上的模态；图上有 {'、'.join(p.name for p in panels)}")
    cells, texts = [], []
    for i, p in enumerate(panels):
        text = caption_text(titles.get(p.name, p.name), f"模态 {p.name} 的标题")
        texts.append(text)
        title = ds.lettered(text, cap["style"])
        title = (f"({_panel_label(i)}) " if cap["number"] else "") + title
        colored = rf"{{{size}\color{ds_color(cap['color'])}{title}}}"
        body, frame = p.tex, box
        if cap["place"] == "tag":
            w, h = text_size(title, cap["size_pt"])
            w = w * ds.WIDTH[style["text"]["family"]] + .24
            h = max(h, .3) + .14
            frame = Box(box.x0, box.y0, box.x1, box.y1 + h + .12)
            body += (rf"\node[fill={ds.tikz_ink(cap['fill'])},anchor=north west,minimum width={w:.3f}cm,minimum height={h:.3f}cm,inner sep=0pt] "
                     rf"at ({frame.x0:.3f}cm,{frame.y1:.3f}cm) {colored};" + "\n")
        pic = picture(body, prof, scale, box=frame)
        rows = [pic]
        if cap["states"]:
            said = _device_text(layout, [n for n in p.record["conducting"] if layout.element(n).kind != "C"])
            line = (f"{said} " + ("导通" if lang == "zh" else "on")) if said else ("开关和二极管都不导通" if lang == "zh" else "no device on")
            texts.append(line)
            rows.append(rf"{{{size}{line}}}")
        if cap["place"] == "below":
            rows.append(colored)
        elif cap["place"] == "above":
            rows.insert(0, colored)
        cells.append(r"\begin{tabular}[t]{@{}c@{}}" + r"\\[2pt]".join(rows) + r"\end{tabular}")
    gap = sheet["gap_mm"] / 10
    rows = [cells[i:i + columns] for i in range(0, len(cells), columns)]
    lines = [rf"\hspace{{{gap:.3f}cm}}".join(r) for r in rows]
    if len(rows) > 1 and len(rows[-1]) < columns:
        lines[-1] = rf"\multicolumn{{1}}{{c}}{{{lines[-1]}}}"
    if mark:
        lines.append(rf"\multicolumn{{1}}{{r}}{{{size}{mark}}}")
    table = r"\begin{tabular}{@{}c@{}}" + "\n" + (rf"\\[{max(gap, .35):.3f}cm]" + "\n").join(lines) + "\n\\end{tabular}\n"
    cjk = any(has_wide(t) for t in [*texts, mark]) or any(has_wide(e.label) for e in layout.elements)
    return document(table, style, cjk=cjk)


def ds_color(color: str) -> str:
    return "[RGB]{" + ",".join(str(int(color[i:i + 2], 16)) for i in (1, 3, 5)) + "}"
