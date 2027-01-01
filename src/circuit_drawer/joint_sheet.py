"""Main circuit and controller in one figure, in a style read off a reference picture.

Everything drawn is the project's: the circuit from its table, the controller from its control
table, and the lines between them from ``closed_loop`` (which probe feeds which input, which output
drives which switches).  Each measured quantity runs in one colour from its sensor on the circuit to
the block that uses it; ``wire_router`` finds the lines.  Where the lines would cross all over the page the
figure does what papers do: the same name stands at the sensor and at the block, and the controller's
outputs run straight into a driver at its side that names the switches.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import math
import re

from . import control_side as cs, drawing_style as ds, style_parts, wire_router as wr
from .control.check import text_box_size
from .free_text import along, centre, line_box, off, spot
from .geometry import Box, Scale, annotation_box, has_wide, text_size
from .layout import SWITCHES, TWO_TERMINAL, Layout
from .mode_sheet import Sheet, SheetError, bare, caption_text, circuit_tex, document, fitted, lettering_room, union
from .protection_chain import drive_signals
from .validate import check, extent, footprints

RING, DOT = .105, .055          # cm
HOP = .085
AIR = .1                        # cm between a name and the part beside it
SIDE = .55                      # cm left free at each side of the circuit for lines
MAX_GATE_LINES = 6
EASY = 3                        # crossings of its signal lines a figure may have and still read at a glance
MAZE = 25                       # and from here on nobody can follow it
MAX_BENDS = 4                   # of one line; every further one counts like a crossing
Point = tuple[float, float]
MODULATORS = {"pwm": "PWM", "vco": "VCO", "phase_shift": "Phase shift", "sps": "SPS"}


@dataclass
class Signal:
    """One measured quantity: where it can be sensed and which inputs read it."""
    probe: str
    kind: str
    text: str
    color: str
    where: str
    places: list[wr.Start] = field(default_factory=list)
    lines: list[list[Point]] = field(default_factory=list)
    sensor: Point | None = None
    dots: list[Point] = field(default_factory=list)
    named: bool = False          # shown by its name at both ends instead of a line
    name_at: Point | None = None                             # where the circuit says that name
    printed: bool = False                                    # the project's own drawing says it there


# ---- the circuit ----------------------------------------------------------------------------------------
def _wires_cm(layout, scale: Scale, dx: float, dy: float) -> list[list[Point]]:
    return [[(p[0] * scale.x + dx, p[1] * scale.y + dy) for p in w] for w in layout.wires]


def _on(p: Point, a: Point, b: Point) -> bool:
    return (min(a[0], b[0]) - 1e-3 <= p[0] <= max(a[0], b[0]) + 1e-3 and min(a[1], b[1]) - 1e-3 <= p[1] <= max(a[1], b[1]) + 1e-3)


def _arches(wires: list[list[Point]], dots: list[Point]) -> list[Point]:
    """Where two wires of the circuit cross without joining."""
    runs = [(a, b) for w in wires for a, b in zip(w, w[1:])]
    level = [r for r in runs if abs(r[0][1] - r[1][1]) < 1e-6]
    upright = [r for r in runs if abs(r[0][0] - r[1][0]) < 1e-6]
    inside = lambda v, a, b: min(a, b) + 1e-3 < v < max(a, b) - 1e-3
    out = [(c[0], a[1]) for a, b in level for c, d in upright if inside(c[0], a[0], b[0]) and inside(a[1], c[1], d[1])]
    return [p for p in out if all(math.dist(p, q) > 1e-3 for q in dots)]


def _net_runs(wires: list[list[Point]], start: Point) -> list[tuple[Point, Point]]:
    """Every wire run connected to a point (a crossing without an end on it does not connect)."""
    runs = [(a, b) for w in wires for a, b in zip(w, w[1:])]
    seen: set[int] = set()
    todo = [i for i, (a, b) in enumerate(runs) if _on(start, a, b)]
    while todo:
        i = todo.pop()
        if i in seen:
            continue
        seen.add(i)
        a, b = runs[i]
        todo += [j for j, (c, d) in enumerate(runs) if j not in seen
                 and (_on(a, c, d) or _on(b, c, d) or _on(c, a, b) or _on(d, a, b))]
    return [runs[i] for i in sorted(seen)]


def _branch(wires: list[list[Point]], pin: Point, stops: list[Point]) -> list[tuple[Point, Point]]:
    """The wire from a pin up to the first junction: the only place that carries just this part's current."""
    out, at, came = [], pin, None
    runs = [(a, b) for w in wires for a, b in zip(w, w[1:])]
    while True:
        here = [(a, b) if math.dist(a, at) < 1e-3 else (b, a) for a, b in runs
                if (math.dist(a, at) < 1e-3 or math.dist(b, at) < 1e-3) and came not in ((a, b), (b, a))]
        if len(here) != 1 or (came is not None and any(math.dist(at, s) < 1e-3 for s in stops)) \
                or any(_on(at, a, b) for a, b in runs if math.dist(a, at) > 1e-3 and math.dist(b, at) > 1e-3):
            return out
        a, b = here[0]
        tees = [s for s in stops if _on(s, a, b) and math.dist(s, a) > 1e-3]
        if tees:
            first = min(tees, key=lambda s: math.dist(a, s))
            out.append((a, first))
            return out
        out.append((a, b))
        came, at = here[0], b


def _places(runs, origin: Point, clear_end: float, cost: float = 0.0) -> list[wr.Start]:
    """Grid places along wire runs, left at a right angle."""
    out = []
    for a, b in runs:
        level = abs(a[1] - b[1]) < 1e-6
        k = 0 if level else 1
        low, high = min(a[k], b[k]) + clear_end, max(a[k], b[k]) - clear_end
        n = math.ceil((low - origin[k]) / wr.STEP - 1e-6)
        while origin[k] + n * wr.STEP <= high + 1e-9:
            v = origin[k] + n * wr.STEP
            out.append(wr.Start((v, a[1]) if level else (a[0], v), (1, 3) if level else (0, 2), cost))
            n += 1
    return out


def _modulator(cfg: dict, block_text: str) -> str:
    name = MODULATORS.get(cfg.get("modulation", "pwm"))
    return name if name and name.lower() not in block_text.lower() else ""


def _seconds(value) -> str | None:
    from .spice import number
    try:
        v = number(value, "dead_time") if value not in (None, 0) else 0
    except ValueError:
        return None
    if not v:
        return None
    for unit, k in (("ms", 1e-3), (r"\textmu s", 1e-6), ("ns", 1e-9)):
        if v >= k * .9999:
            return f"{v / k:.4g} {unit}"
    return f"{v:.3g} s"


# ---- the figure -----------------------------------------------------------------------------------------
class FramesError(SheetError):
    """Frames that do not fit beside their neighbours; ``groups``: the parts of each one left out."""
    def __init__(self, message: str, groups: list[list[str]]):
        super().__init__(message)
        self.groups = groups


def opened(clean: dict, gaps: list) -> dict:
    """The drawing with room opened in it: everything right of (or above) a part moves on by so many units.

    Only wires that run across the cut get longer, so every connection stays what it was."""
    parts = {e["id"]: e for e in clean["elements"]}
    for i, gap in enumerate(gaps):
        key = next((k for k in ("right_of", "above") if isinstance(gap, dict) and k in gap), None)
        if key is None or set(gap) != {key, "by"} or type(gap["by"]) not in (int, float) or not 0 < gap["by"] <= 10:
            raise SheetError(f"circuit.open[{i}] 写成 {{right_of 或 above: 器件编号, by: 要空出的 cm}}")
        if gap[key] not in parts:
            raise SheetError(f"circuit.open[{i}]：主电路里没有 {gap[key]}；有 {'、'.join(parts)}")
        k = 0 if key == "right_of" else 1
        cut, tiny = max(p[k] for p in parts[gap[key]]["pins"].values()), 1e-6
        moves, joined = {}, set()
        for e in clean["elements"]:
            places = [p[k] for p in e["pins"].values()]
            moves[e["id"]] = e["id"] != gap[key] and min(places) >= cut - tiny and max(places) > cut + tiny       # goes along as a whole
            if min(places) < cut - tiny and max(places) > cut + tiny and len(places) > 2:
                raise SheetError(f"circuit.open[{i}]：{e['id']} 跨在 {gap[key]} 的{'右' if k == 0 else '上'}边，不能从中间拉开；换一个器件")

        def far(p, whole=False):
            on = whole or p[k] > cut + tiny
            return [v + gap["by"] if j == k and on else v for j, v in enumerate(p[:2])] + list(p[2:])
        for e in clean["elements"]:                      # a part right at the cut leaves a wire behind
            joined |= {tuple(p[:2]) for p in e["pins"].values() if moves[e["id"]] and abs(p[k] - cut) <= tiny}
        clean = {**clean, "elements": [{**e, "pins": {n: far(p, moves[e["id"]]) for n, p in e["pins"].items()}} for e in clean["elements"]],
                 "wires": [[far(p) for p in w] for w in clean.get("wires", [])] + [[list(p), far(p, True)] for p in sorted(joined)],
                 "hops": [far(p) for p in clean.get("hops", [])],
                 "annotations": [{**a, "at": far(a["at"])} if isinstance(a.get("at"), (list, tuple)) else a for a in clean.get("annotations", [])]}
        parts = {e["id"]: e for e in clean["elements"]}
    return clean


def circuit_part(raw: dict, style: dict, *, lang: str | None, frames, room: float, gaps: list | None = None, cells: bool = False,
                 control: bool = True) -> dict:
    """The circuit of the figure in its style, with its stage frames; ``room``: cm left free at each side;
    ``cells``: diodes and capacitances of the switches as parts of their own, where the style draws them so;
    ``control``: the controller is drawn too."""
    from .paper_stages import language
    lang = language(raw, lang)
    loop = raw.get("closed_loop")
    if control:
        if not isinstance(loop, dict) or not isinstance(loop.get("control"), dict):
            raise SheetError("工程里没有控制器（closed_loop.control），画不出主电路和控制合一的图；只画主电路就在 content 里写 control: false")
        from .closed_loop_figure import black_boxes
        if hidden := black_boxes(loop["control"]):
            raise SheetError(hidden["message"])
    probes = {p.get("name"): p for p in (raw.get("simulation") or {}).get("probes", []) if isinstance(p, dict)}
    width = style["sheet"]["width_cm"]
    notes: list[str] = []
    # -- circuit
    clean = opened(bare(raw), gaps or [])
    frame_items, stage_info, fit = [], None, None
    groups, added = _groups_of(frames, clean) if isinstance(frames, list) else None, {}
    if cells and style["switch"]["shows"]:
        clean, groups, added = _with_cells(clean, groups, style, lang, frames, width - 2 * room)
        frames = None if groups else frames
    if style["frames"]["border"] or style["frames"]["fill"]:
        clean, frame_items, stage_info, fit = _framed(clean, lang, groups, width - 2 * room, style)
        if groups and len(frame_items) != len(groups):
            left = [g["members"] for g in groups if g["members"] not in [r["members"] for r in frame_items]]
            why = "；".join((stage_info or {}).get("left_out") or [])
            near = _in_the_way(groups, clean)
            if near.startswith("；"):
                near = f"：放不下的是{'、'.join('“' + (next(g['label'] for g in groups if g['members'] == m) or '、'.join(m)) + '”' for m in left)}{near}，或者先不给它画框"
            raise FramesError("frames 里的分组画不成互不相压的框" + (f"：{why}；换一种分组，或者在 arrangement.circuit.open 里拉开一点" if why and near.startswith("；") else near), left)
        (stage_info or {}).pop("left_out", None)
        if not frame_items:
            notes.append("主电路没有画色块或框：程序没有认出可以分开加框的功能级；"
                         "要画的话在 content.frames 里写 [{title, parts: [器件编号]}]")
    elif groups:
        raise SheetError("画法表的 frames 没有底色也没有边框，content.frames 没有东西可画")
    if groups:
        frames = {}
    known = [r["id"] for r in frame_items]
    if unknown := [k for k in frames or {} if k not in known]:
        raise SheetError(f"frames 里的 {'、'.join(unknown)} 不是图上的分级框；" + (f"图上有 {'、'.join(known)}" if known else "这张图没有分级框"))
    frames = {k: caption_text(v, f"frames 里 {k} 的标题", 60) for k, v in (frames or {}).items()}
    drawn, layout, prof, report, _ = fit or fitted(lambda _: (clean, {}), width - 2 * room, style, name="joint-sheet")
    return {"lang": lang, "added": added, "loop": loop, "probes": probes, "notes": notes, "frame_items": frame_items, "stage_info": stage_info,
            "groups": groups, "frames": frames, "drawn": drawn, "layout": layout, "prof": prof, "report": report}


def _with_cells(clean: dict, groups: list[dict] | None, style: dict, lang: str, frames, width: float) -> tuple[dict, list[dict] | None, dict]:
    """The circuit with each switch's body diode and capacitance beside it, and the stage frames that then hold them too."""
    from . import switch_cells
    if groups is None and (style["frames"]["border"] or style["frames"]["fill"]):      # the wiring shows the stages before the parts are added
        said = frames or {}
        _, items, _ = _frames(clean, lang, None, _search_profile(clean, style, width))
        groups = [{"members": r["members"], "label": caption_text(said.get(r["id"], r["title"]), f"frames 里 {r['id']} 的标题", 60)} for r in items] or None
    errors = []
    for side in ("left", "right"):
        try:
            out, added = switch_cells.split(clean, style["switch"]["shows"], (1.0, 1.0), side=side)
        except switch_cells.CellError as exc:
            errors.append(str(exc))
            continue
        more = lambda n: [v for k, v in added.get(n, {}).items() if k in ("diode", "capacitance")]
        return out, groups and [{**g, "members": [m for n in g["members"] for m in [n, *more(n)]]} for g in groups], added
    raise SheetError(errors[0])


def frame_boxes(frame_items: list[dict], titles: dict, s: Scale, fr: dict, unit: float) -> list[Box]:
    """The stage frames in the circuit's own cm, with room for titles that stand inside."""
    boxes = []
    for r in frame_items:
        x0, x1 = sorted((r["from"][0] * s.x, r["to"][0] * s.x))
        y0, y1 = sorted((r["from"][1] * s.y, r["to"][1] * s.y))
        boxes.append(Box(x0, y0, x1, y1))
    if boxes and fr["title"] in ("inside", "inside-bottom", "tag"):
        rows = max((t[0].count(r"\\") + 1 for t in _title_boxes(frame_items, boxes, titles, fr, unit)), default=0)
        room = rows * fr["title_pt"] * .0353 * 1.2 + .06 + 2 * _tag(fr)
        low = fr["title"] == "inside-bottom"
        boxes = [Box(b.x0, b.y0 - room * low, b.x1, b.y1 + room * (not low)) for b in boxes]
    return boxes


def clear_edges(boxes: list[Box], frame_items: list[dict], layout, prof, s: Scale, style: dict, titles: dict) -> list[Box]:
    """The stage frames with every border that ran through a name, a part or the ground of a transformer moved to a place
    beside it, the nearest with the widest gap to what stands there; its own parts stay inside, others outside.  A title inside a
    frame that then lies on a part, a name or a wire takes its border further out.  A border that has no such place stays where it was."""
    from .whole_sheet import _under_edge
    wide = lettering_room(prof, style)
    grown = lambda d: lambda b: Box(b.x0 - d, b.y0 - d, b.x1 + d, b.y1 + d)
    fps = footprints(layout, s, wide)
    grounds = style_parts.bands(layout, s, prof, style)
    pressed = lambda b, d=0.0: {side for _, side in _under_edge(b, fps, grown(d + .02 * (d > 0)), layout, s, wide)} | {
        side for g in grounds for side in _crossed(b, grown(max(d, .03))(g))}
    holds = lambda b, o: b.x0 <= o.x0 and b.y0 <= o.y0 and b.x1 >= o.x1 and b.y1 >= o.y1
    apart = lambda a, b: max(a.x0 - b.x1, b.x0 - a.x1, a.y0 - b.y1, b.y0 - a.y1)
    out = list(boxes)
    for i, r in enumerate(frame_items):
        own = [o for n in r["members"] if n in fps for o in (*fps[n].bodies, *fps[n].labels) if holds(out[i], o)]
        strange = [o for n, f in fps.items() if n not in r["members"] for o in f.bodies if not o.overlaps(out[i])]
        for side in sorted(pressed(out[i])):
            key = {"left": "x0", "right": "x1", "bottom": "y0", "top": "y1"}[side]
            for gap, step in ((gap, step) for gap in (.08, .05, .03, 0) for step in sorted((k * .02 * way for k in range(1, 31) for way in (1, -1)), key=abs)):
                b = replace(out[i], **{key: getattr(out[i], key) + step})
                if side not in pressed(b, gap) and all(holds(b, o) for o in own) and not any(o.overlaps(b) for o in strange) \
                        and all(apart(b, c) >= min(.12, apart(out[i], c)) for k, c in enumerate(out) if k != i):
                    out[i] = b
                    break
    fr, unit = style["frames"], ds.WIDTH[style["text"]["family"]]
    if fr["title"] in ("inside", "inside-bottom", "tag"):
        key, side, way = ("y0", "bottom", -1) if fr["title"] == "inside-bottom" else ("y1", "top", 1)
        things = [b for f in fps.values() for b in (*f.bodies, *f.labels)] + grounds + [annotation_box(a, s, wide) for a in layout.annotations]
        runs = [(p, q) for w in _wires_cm(layout, s, 0, 0) for p, q in zip(w, w[1:])]
        on = lambda i, b: [(any(t.overlaps(o) for o in things), any(t.hits_segment(p, q) for p, q in runs))
                           for _, t, _ in _title_boxes([frame_items[i]], [b], titles, fr, unit)]
        for i in range(len(out)):
            if not any(map(any, on(i, out[i]))):
                continue
            tries = [b for k in range(1, 61) if side not in pressed(b := replace(out[i], **{key: getattr(out[i], key) + way * .02 * k}), .03)
                     and all(apart(b, c) >= min(.12, apart(out[i], c)) for j, c in enumerate(out) if j != i)]
            now = on(i, out[i])
            out[i] = next((b for b in tries if not any(map(any, on(i, b)))),
                          next((b for b in tries if any(p for p, _ in now) and not any(p for p, _ in on(i, b))), out[i]))
    return out


def _cut(base: dict, style: dict) -> int:
    """How many parts and names the borders of the stage frames still run through."""
    from .whole_sheet import _under_edge
    layout, prof, s = base["layout"], base["prof"], base["report"].scale
    boxes = frame_boxes(base["frame_items"], base["frames"], s, style["frames"], ds.WIDTH[style["text"]["family"]])
    wide = lettering_room(prof, style)
    fps = footprints(layout, s, wide)
    grown = lambda b: Box(b.x0 - .03, b.y0 - .03, b.x1 + .03, b.y1 + .03)
    return sum(len(_under_edge(b, fps, grown, layout, s, wide)) for b, was in zip(clear_edges(boxes, base["frame_items"], layout, prof, s, style, base["frames"]), boxes) if
               _under_edge(was, fps, lambda b: b, layout, s, wide))


def _uncut(raw: dict, style: dict, lang: str | None, frames) -> dict:
    """The circuit part; where a border runs through a name and has no free place beside it, the columns are opened there."""
    from .whole_sheet import _with_room
    base = circuit_part(raw, style, lang=lang, frames=frames, room=SIDE)
    if base["frame_items"] and (cut := _cut(base, style)):
        try:
            wider, _ = _with_room(raw, style, lang, frames, SIDE, [], cells=False)
            if len(wider["frame_items"]) == len(base["frame_items"]) and _cut(wider, style) < cut:
                return wider
        except SheetError:
            pass
    return base


def _crossed(frame: Box, ground: Box) -> list[str]:
    """The sides of a frame that run over a box."""
    edges = {"bottom": ((frame.x0, frame.y0), (frame.x1, frame.y0)), "top": ((frame.x0, frame.y1), (frame.x1, frame.y1)),
             "left": ((frame.x0, frame.y0), (frame.x0, frame.y1)), "right": ((frame.x1, frame.y0), (frame.x1, frame.y1))}
    return [side for side, (p, q) in edges.items() if ground.hits_segment(p, q)]


def draw(raw: dict, style: dict, *, lang: str | None = None, frames: dict[str, str] | list[dict] | None = None, flows=None) -> Sheet:
    """The figure as one TeX document.  ``frames``: own titles for the stage frames, by stage key, or
    the frames themselves as [{"title", "parts"}] where the wiring alone gives none that suit."""
    base = _uncut(raw, style, lang, frames)
    lang, loop, probes, notes, frame_items, stage_info, groups, frames, drawn, layout, prof, report = (base[k] for k in (
        "lang", "loop", "probes", "notes", "frame_items", "stage_info", "groups", "frames", "drawn", "layout", "prof", "report"))
    control, width = loop["control"], style["sheet"]["width_cm"]
    # -- controller
    reads, doubtful = readings(loop)
    notes += doubtful
    kept = {b for b, name in reads.items() if name not in probes or probes[name].get("kind") not in ("current", "voltage")}
    if kept:
        notes.append(f"输入 {'、'.join(sorted(kept))} 读的不是电压或电流测量，保留名称，不连线")
    outputs = loop.get("outputs") or {}
    drives = drive_signals(control, outputs)
    nameable = {b for b in _nameable(loop["control"], reads) if b not in kept}

    def attempt(by_name: bool, beside: bool):
        names = kept | (nameable if by_name else set())
        narrow = 0      # steps the controller gives up so that the drive lines get past it
        for turn in range(4):
            made = _page(names, beside, narrow, turn)
            if not made[1] or turn == 3:
                break
            if any(b in outputs for b in made[1]):
                narrow += 1
            elif turn:
                names |= {b for b in made[1] if b in nameable}
        return *made, names, narrow, turn

    def _page(names, beside, narrow, turn, closer=0.0):
        room, table = _beside_room(loop, layout, lang, style) if beside else (0.0, control)
        side = cs.build(table, style, width - room - .4 * narrow, width * 1.25, probes=reads, outputs=drives, keep=names)
        return *_compose(raw, layout, prof, report, side, style, loop, probes, reads, lang, frame_items, frames,
                         roomy=turn, closer=closer, beside=beside, flows=flows), side

    # lines first; names at both ends where the lines would be a maze
    link = style["signals"]["link"]
    plans = {"line": [(False, False)], "name": [(True, True), (True, False)] if nameable else [(False, False), (False, True)]}.get(
        link, [(False, False), (False, True), (True, False), (True, True)])
    if link == "name" and (rest := sorted({n for b, n in reads.items() if b not in nameable | kept})):
        notes.append(f"{'、'.join(rest)} 仍画连线：控制图里没有写名称，或者同一个名称指两个量")
    best = trouble = first = None
    for by_name, beside in plans:
        if by_name and not nameable:
            continue
        try:
            made = attempt(by_name, beside)
        except cs.SideError as exc:
            trouble = trouble or exc
            continue
        mess = tangle(made[0].trace)
        first = mess if first is None else first
        if link == "auto" and not beside and len(made[0].trace["gate"]["record"]) > 1 and made[0].trace["gate"].get("shown") == "names":
            mess += EASY + 1        # several lines up to a box that only names the gates: the box belongs beside the controller
        unsaid = sum(sig.sensor is None for sig in made[0].trace["signals"].values())
        rank = (len(made[1]) + unsaid, max(0, mess - EASY))
        if best is None or rank < best[0]:
            best = (rank, made, beside)
        if rank == (0, 0):
            break
    if best is None:
        raise trouble
    if link == "auto" and best[0][1] > MAZE:
        alike = sorted({texts for texts in _alike(control, reads)})
        raise SheetError(f"主电路和控制合成一张图，线要交叉或绕行 {best[0][1] + EASY} 处，看不清"
                         + (f"；{'、'.join(alike)} 在控制图里各指两个测量量，也不能只写名称：先把它们写成不同的名称" if alike else "")
                         + "。或者主电路和控制图分成两张；仍要这样画就在画法表写 signals.link = line")
    _, (sheet, missed, side, names, narrow, turn), beside = best
    # room for the lines was set aside before they were laid; what stayed empty is taken out again
    spare = sheet.trace["empty"] - (.6 + .2 * style["frames"]["control"])
    if not missed and spare > .3:
        for part in (1, .5):
            again, missed, other = _page(names, beside, narrow, turn, spare * part)
            if not missed and len(again.notes) <= len(sheet.notes) and again.trace["gate"].get("shown") == sheet.trace["gate"].get("shown") \
                    and tangle(again.trace) <= max(EASY, tangle(sheet.trace)):
                sheet, side = again, other
                break
    named = sorted(n for n, sig in sheet.trace["signals"].items() if sig.named)
    if named and link == "auto":
        notes.append(f"{'、'.join(named)} 没有连线，主电路和控制图两端写同一个名称：全部连线要交叉或绕行 {first} 处；"
                     "一定要连线就在画法表写 signals.link = line")
    if side.prof.font_pt < style["text"]["size_pt"]:
        notes.append(f"控制框里的字按 {side.prof.font_pt:g} pt 印（画法表是 {style['text']['size_pt']:g} pt）：再大箭头就没有位置")
    sheet.notes[:0] = notes
    if stage_info:
        sheet.evidence["stages"] = stage_info
    sheet.trace.update(drawn=drawn, groups=[{"title": g["label"], "parts": g["members"], "from": r["from"], "to": r["to"]}
                                            for g, r in zip(groups or [], frame_items)])
    return sheet


def draw_circuit(raw: dict, style: dict, *, lang: str | None = None, frames=None, flows=None, circuit: dict | None = None) -> Sheet:
    """The main circuit alone, with its stage frames and power-flow arrows.  ``circuit``: {"open": [...]} as in an arrangement."""
    from . import whole_sheet
    if circuit is not None and (not isinstance(circuit, dict) or set(circuit) - {"open", "redraw"} or not isinstance(circuit.get("open", []), list)):
        raise SheetError("只画主电路时 circuit 写成 {open: [{right_of 或 above: 器件, by: cm}], redraw: {...}}，两项都可以不写")
    redrawn = []
    if (circuit or {}).get("redraw") is not None:
        raw, redrawn = whole_sheet._redrawn(raw, circuit["redraw"])
    base, gaps = _aired(*whole_sheet._with_room(raw, style, lang, frames, .1, (circuit or {}).get("open") or [], control=False), raw, style, lang, frames)
    layout, prof, report, fr = base["layout"], base["prof"], base["report"], style["frames"]
    s, wide, unit = report.scale, lettering_room(prof, style), ds.WIDTH[style["text"]["family"]]
    fps, still = footprints(layout, s, wide), lambda b: b
    boxes = clear_edges(frame_boxes(base["frame_items"], base["frames"], s, fr, unit), base["frame_items"], layout, prof, s, style, base["frames"])
    titles = _title_boxes(base["frame_items"], boxes, base["frames"], fr, unit)
    named = lambda i: f"“{next((x[0] for x in titles if x[2] == i), str(i + 1)).replace(chr(92) * 2, ' ')}”"
    if pressed := [f"{named(i)}的边压在 {what} 上" for i, b in enumerate(boxes) for what, _ in whole_sheet._under_edge(b, fps, still, layout, s, wide)]:
        raise SheetError("分级框" + "；".join(pressed[:3]) + "：用 circuit.open 在那里拉开一点，把压到的器件也写进这个框，或换一种分组")
    wires = _wires_cm(layout, s, 0, 0)
    pins = {f"{e.id}.{n}": (p[0] * s.x, p[1] * s.y) for e in layout.elements for n, p in e.pins.items()}
    taken = [b for f in fps.values() for b in (*f.bodies, *f.labels)] + [annotation_box(a, s, wide) for a in layout.annotations]
    taken += [line_box(a, b, .03) for f in fps.values() for a, b in f.leads] + [line_box(a, b, .03) for w in wires for a, b in zip(w, w[1:])]
    taken += _edges(boxes) + [t[1] for t in titles] + [line_box(p, p, HOP) for p in _arches(wires, [(x * s.x, y * s.y) for x, y in report.junctions])]
    arrows = _flows(flows, pins, taken, style, unit)
    back, front = _frames_tex(boxes, titles, [], fr)
    scope = "\\begin{scope}[x=1cm,y=1cm]\n"
    body = scope + back + "\\end{scope}\n" + circuit_tex(layout, prof, report, style) + scope + front + style_parts.flow_tex(arrows, style) + "\\end{scope}\n"
    from .mode_sheet import picture
    words_used = [e.label for e in layout.elements] + [a.text for a in layout.annotations] + [t[0] for t in titles] + [f.text for f in arrows]
    tex = document(picture(body, prof, s) + "\n", style, cjk=any(has_wide(t or "") for t in words_used))
    record, notes = style_parts.said(arrows)
    evidence = {"figure": "system", "control": False, "scale_cm_per_unit": [round(s.x, 4), round(s.y, 4)], **({"flows": record} if record else {}),
                **({"opened": gaps} if gaps else {}), **({"stages": base["stage_info"]} if base["stage_info"] else {})}
    trace = {"layout": layout, "nets": report.nets, "scale": s, "drawn": base["drawn"], "added": base["added"], "flows": arrows, "frame_boxes": boxes, "wires": wires, "footprints": fps, "ink": taken,
             "groups": [{"title": g["label"], "parts": g["members"], "from": r["from"], "to": r["to"]} for g, r in zip(base["groups"] or [], base["frame_items"])]}
    return Sheet(tex, evidence, base["notes"] + redrawn + notes, trace)


def _tight(base: dict, style: dict) -> dict[str, float]:
    """{part: units its right-hand side lacks} where the next part, or the lead of its gate, stands against the name of this one."""
    layout, s = base["layout"], base["report"].scale
    fps, pins = footprints(layout, s, lettering_room(base["prof"], style)), {e.id: [p[0] for p in e.pins.values()] for e in layout.elements}
    lacks: dict[float, tuple[float, str]] = {}
    for n, f in fps.items():
        for name in f.labels:
            for m, g in fps.items():
                if m == n or min(pins[m]) < max(pins[n]) + 1e-6:
                    continue
                for b in (*g.bodies, *(line_box(p, q, 0) for p, q in g.leads)):
                    space = b.x0 - name.x1
                    if b.y0 < name.y1 and b.y1 > name.y0 and name.x0 < b.x0 and space < AIR - 1e-6:
                        cut = round(max(pins[n]), 3)             # one column opens once
                        lacks[cut] = max(lacks.get(cut, (0, n)), ((AIR - space) / s.x, n))
    return {n: need for need, n in lacks.values()}


def _aired(base: dict, gaps: list, raw: dict, style: dict, lang, frames) -> tuple[dict, list]:
    """The circuit with its columns opened where a name touches the part beside it, as far as the sheet has the width."""
    from .whole_sheet import _with_room
    lacks = _tight(base, style)
    for part in (1.15, .6, .3) if lacks else ():         # the sheet keeps its width, so what one name gets the others lose: less, where all does not fit
        try:
            wider, more = _with_room(raw, style, lang, frames, .1, gaps + [{"right_of": n, "by": round(v * part + .005, 2)} for n, v in lacks.items()], control=False)
        except SheetError:
            continue
        left = _tight(wider, style)
        if len(wider["notes"]) <= len(base["notes"]) and sum(left.values()) < .9 * sum(lacks.values()):
            return _touching(wider, left), more
    return _touching(base, lacks), gaps


def _touching(base: dict, lacks: dict[str, float]) -> dict:
    """The circuit, and a remark where a name still lies on the part beside it."""
    if on := [n for n, v in lacks.items() if v * base["report"].scale.x > AIR + .02]:
        base["notes"].append(f"{'、'.join(on)} 的名称碰到右边的器件，图纸宽度不够拉开：加大 sheet.width_cm，或减小 text.size_pt")
    return base


def _edges(boxes: list[Box]) -> list[Box]:
    """The four borders of every frame, as room that is taken."""
    return [line_box(p, q, .04) for b in boxes for p, q in (((b.x0, b.y0), (b.x1, b.y0)), ((b.x0, b.y1), (b.x1, b.y1)),
                                                            ((b.x0, b.y0), (b.x0, b.y1)), ((b.x1, b.y0), (b.x1, b.y1)))]


def _flows(items, pins: dict, taken: list[Box], style: dict, unit: float) -> list:
    """The power-flow arrows, each at a free place."""
    try:
        arrows = style_parts.read(items, pins, style, caption_text)
        style_parts.place(arrows, pins, taken, style, unit)
    except style_parts.PartError as exc:
        raise SheetError(str(exc)) from None
    return arrows


def tangle(trace: dict) -> int:
    """How often the lines between circuit and controller cross something, and how often they turn beyond need."""
    lines = trace["lines"]
    fixed = [(a, b) for w in trace["wires"] for a, b in zip(w, w[1:])]
    own = {k: v for k, v in lines.items() if k.startswith("net")}
    count = lambda some: sum(len(v) for v in wr.crossings(some, fixed, HOP).values())
    return count(lines) - count(own) + sum(max(0, len(l) - 2 - MAX_BENDS) for k, v in lines.items() if k not in own for l in v)


def _plain_text(text: str) -> str:
    return re.sub(r"\\(?:mathrm|text|rm|mathit)\b|[\s{}$]", "", text or "")


def _nameable(control: dict, reads: dict[str, str]) -> set[str]:
    """Inputs whose own tag tells which quantity it is: one text per quantity, and no two quantities alike."""
    tags = {b["id"]: _plain_text(b.get("text")) for b in control.get("blocks", []) if b.get("type") == "tag"}
    said: dict[str, set[str]] = {}
    for bid, name in reads.items():
        said.setdefault(name, set()).add(tags.get(bid, ""))
    alone = {name for name, texts in said.items() if len(texts) == 1 and "" not in texts
             and not any(texts & more for other, more in said.items() if other != name)
             and not any(t in texts and reads.get(bid) != name for bid, t in tags.items())}
    return {b for b, name in reads.items() if name in alone}


def _alike(control: dict, reads: dict[str, str]) -> list[str]:
    """Names in the controller that stand for more than one measured quantity."""
    texts = {b["id"]: (b.get("text") or "").strip("$") for b in control.get("blocks", []) if b.get("type") == "tag"}
    said: dict[str, set[str]] = {}
    for bid, name in reads.items():
        if texts.get(bid):
            said.setdefault(texts[bid], set()).add(name)
    return [text for text, names in said.items() if len(names) > 1]


def readings(loop: dict) -> tuple[dict[str, str], list[str]]:
    """({block of the control table: measured channel it shows}, remarks).

    The controller's inputs, and the sensing tags of protections and current-mode comparators.  The latter are
    found by their place in the chain, so what the tag says is held against the project's other words for the
    same reading (``sense_labels``, the controller's inputs); where those disagree no line is drawn."""
    from .protection_chain import _plain, hyst_prefix, peak_prefix, prefix
    out = {b: cfg["probe"] for b, cfg in (loop.get("inputs") or {}).items() if isinstance(cfg, dict) and cfg.get("probe")}
    blocks = {b.get("id"): b for b in loop["control"].get("blocks", []) if isinstance(b, dict)}
    items = loop.get("protection") or []
    single = isinstance(items, dict)
    chains = [(prefix(p, single), p) for p in ([items] if single else items) if single or p.get("name")]
    for output, cfg in (loop.get("outputs") or {}).items():
        if cfg.get("modulation") in ("peak_current", "hysteresis"):
            chains.append(((peak_prefix if cfg["modulation"] == "peak_current" else hyst_prefix)(output), cfg))
    notes, alone = [], []
    called = {probe: {_plain(probe)} for probe in out.values()}         # {reading: what the project calls it}
    for b, probe in out.items():
        if (blocks.get(b) or {}).get("type") == "tag" and blocks[b].get("text"):
            called.setdefault(probe, set()).add(_plain(blocks[b]["text"]))
    for _, item in chains:
        for probe, text in (item.get("sense_labels") or {}).items():
            called.setdefault(probe, set()).add(_plain(text))
    for pre, item in chains:
        sense = item.get("sense") or []
        said = item.get("sense_labels") or {}
        for j, probe in enumerate([sense] if isinstance(sense, str) else sense, 1):
            block = blocks.get(f"{pre}t{j}")
            if not block or block.get("type") != "tag" or block["id"] in out:
                continue
            if probe in said and _plain(said[probe]) != _plain(block.get("text") or ""):
                notes.append(f"{block['id']} 图上写的是 {block.get('text')}，实际检测 {probe}：没有连线，先核对控制图")
                continue
            if probe not in said:
                text = _plain(block.get("text") or "")
                known = text in called.get(probe, set()) | {_plain(probe)}
                if not known and (other := [p for p, words in called.items() if p != probe and text in words]):
                    notes.append(f"{block['id']} 图上写的是 {block.get('text')}，那是 {'、'.join(other)}，实际检测 {probe}：没有连线，先核对控制图")
                    continue
                if not known:
                    alone.append(f"{block['id']}（{block.get('text') or '没有文字'}，检测 {probe}）")
            out[block["id"]] = probe
    if alone:
        notes.append(f"{'、'.join(alone)} 是按 closed_loop 里的检测量连的线，工程里没有别处的文字可以核对图上的名称")
    return out, notes


def references(raw: dict, shown: list[str]) -> list[str]:
    """A ring marks the positive end of a voltage alone; the other end is told in words."""
    from .content_check import read_nets
    probes = {p.get("name"): p for p in (raw.get("simulation") or {}).get("probes", []) if isinstance(p, dict)}
    volts = [n for n in shown if (probes.get(n) or {}).get("kind") == "voltage"]
    if not volts:
        return []
    nets = read_nets(raw)
    ends = {n: probes[n]["negative"] for n in volts}
    if len({nets.get(e, e) for e in ends.values()}) == 1:
        return [f"电压测量点标的是正端，参考端都在 {next(iter(ends.values()))} 所在的节点"]
    return ["电压测量点标的是正端，参考端是：" + "、".join(f"{n} 对 {e}" for n, e in ends.items())]


def _groups_of(frames: list, clean: dict) -> list[dict]:
    """The caller's own frames, checked against the circuit."""
    known, seen, out = [e["id"] for e in clean["elements"]], set(), []
    for i, f in enumerate(frames):
        if not isinstance(f, dict) or set(f) - {"title", "parts"} or not isinstance(f.get("parts"), list) or not f["parts"]:
            raise SheetError(f"frames[{i}] 写成 {{title, parts: [器件编号]}}")
        if strange := [str(p) for p in f["parts"] if p not in known]:
            raise SheetError(f"frames[{i}] 里的 {'、'.join(strange)} 不是主电路的器件；图上有 {'、'.join(known)}")
        if twice := [p for p in f["parts"] if p in seen or f["parts"].count(p) > 1]:
            raise SheetError(f"frames[{i}] 里的 {'、'.join(dict.fromkeys(twice))} 出现了两次，一个器件只能在一个框里")
        seen |= set(f["parts"])
        out.append({"members": list(f["parts"]), "label": caption_text(f.get("title") or "", f"frames[{i}] 的标题", 60)})
    return out


def _in_the_way(groups: list[dict], clean: dict) -> str:
    """Which parts stand in or right beside a group they are not in."""
    pins = {e["id"]: list(e["pins"].values()) for e in clean["elements"]}
    said = []
    for g in groups:
        xs, ys = ([p[k] for m in g["members"] for p in pins[m]] for k in (0, 1))
        near = [n for n, ps in pins.items() if n not in g["members"]
                and any(min(xs) - .3 < x < max(xs) + .3 and min(ys) - .3 < y < max(ys) + .3 for x, y in ps)]
        if near:
            said.append(f"“{g['label'] or '、'.join(g['members'])}”里面或紧挨着的地方还有 {'、'.join(near)}")
    return ("：" + "；".join(said) + "。把它们写进同一个框，或换一种分组") if said else "；换一种分组"


def _search_profile(clean: dict, style: dict, width: float):
    """The measure the frames are searched with: two journal columns, or the sheet itself with the symbols as they are printed
    there where the circuit is too wide for two columns at full size."""
    from .profiles import get_profile
    if check(Layout.from_dict(clean), get_profile("ieee-double")).ok:
        return "ieee-double"
    return lettering_room(fitted(lambda _: (clean, {}), width, style, name="joint-sheet", spread=False)[2], style)


def _frames(clean: dict, lang: str, groups: list[dict] | None = None, profile="ieee-double"):
    """The stage frames of the circuit: the caller's groups, or the stages the wiring shows."""
    from .paper_stages import stage_frames
    try:
        # the titles go where the style puts them, so the search places the frames alone
        table, regions, evidence = stage_frames(clean, profile, lang, groups=groups and [{**g, "label": ""} for g in groups])
        if groups and len(regions) != len(groups):
            if own := _frames_with_leads(clean, groups, profile):     # found on the drawing as it came, not as the search moved it
                table, regions = clean, own
        if groups and len(regions) == len(groups):
            regions = [next(r for r in regions if r["members"] == g["members"]) | {"label": g["label"]} for g in groups]
    except (ValueError, KeyError) as exc:
        return clean, [], {"skipped": str(exc)}
    items = [{"from": r["from"], "to": r["to"], "title": r.get("label") or "", "id": r.get("id", ""), "members": list(r.get("members", []))}
             for r in regions]
    table = {k: v for k, v in table.items() if k != "regions"}
    info = {"count": len(items), "ids": {r["id"]: r["title"] for r in items}}
    if not items:
        info.update({k: evidence[k] for k in ("reason", "notes", "stages") if k in evidence})
    if groups:
        info["left_out"] = [f"“{g['label'] or '、'.join(g['members'])}”的框会压到旁边的器件或文字" for g in groups if g["members"] not in [r["members"] for r in regions]]
    return table, items, info


def _frames_with_leads(clean: dict, groups: list[dict], profile="ieee-double") -> list[dict]:
    """The caller's own groups, each frame taking in the leads of its parts as far as their bend or junction when that is near:
    parallel branches between two buses, whose frame would otherwise cut the leads right before the bus.  Empty where they do not fit."""
    from .figure_candidates import _nets
    from .figure_style import paper_profile
    from .layout import Layout
    from .paper_stages import PIN_MARGIN, _fit_frames
    from .profiles import get_profile
    layout, near = Layout.from_dict(clean), 1.2
    report = _nets(clean, profile)[1]
    if not report.ok:
        return []
    prof = paper_profile(get_profile(profile), clean)
    fitted_to = lambda some: _fit_frames(layout, report, report.scale, prof, [g["members"] for g in some], lambda i: "")
    together, _, order, _ = fitted_to(groups)
    alone = [fitted_to([g])[0][0] for g in groups]
    if len(order) == len(groups):
        # neighbours share the gap between them; level with each other, but not down (or up) to one that reaches far past the rest
        rows = [_levelled([b.y0 for b in alone], min), _levelled([b.y1 for b in alone], max)]
        tries = [[Box(t.x0, lo, t.x1, hi) for t, lo, hi in zip(together, *rows)], together]
    else:
        tries = [alone]
    pins = [(e.id, tuple(p)) for e in layout.elements for p in e.pins.values()]
    ends = [tuple(p) for w in layout.wires for p in (w[0], w[-1])] + [p for _, p in pins]
    for frames in tries:
        out = [_lead_box(b, [p for n, p in pins if n in g["members"]], [p for n, p in pins if n not in g["members"]], layout.wires, ends, near, PIN_MARGIN)
               for g, b in zip(groups, frames)]
        out = [_short_of(b, [p for n, p in pins if n in g["members"]], [p for n, p in pins if n not in g["members"]]) for g, b in zip(groups, out)]
        clash = any(max(a[0], b[0]) < min(a[2], b[2]) + .1 and max(a[1], b[1]) < min(a[3], b[3]) + .1 for i, a in enumerate(out) for b in out[:i])       # two borders on one line read as one
        inside = any(b[0] < x < b[2] and b[1] < y < b[3] for g, b in zip(groups, out) for n, (x, y) in pins if n not in g["members"])
        if not clash and not inside:
            return [{"id": f"paper-stage-{i + 1}", "members": list(g["members"]), "from": b[:2], "to": b[2:], "label": g["label"]} for i, (g, b) in enumerate(zip(groups, out))]
    return []


def _levelled(edges: list[float], outer, near: float = 1.5) -> list[float]:
    """Edges that lie near each other brought to the outermost of them."""
    order, out = sorted(range(len(edges)), key=lambda i: edges[i]), list(edges)
    row: list[int] = []
    for i in order:
        if row and edges[i] - edges[row[-1]] > near:
            row = []
        row.append(i)
        for k in row:
            out[k] = outer(edges[j] for j in row)
    return out


def _short_of(b: list[float], own, strange, slack: float = .35) -> list[float]:
    """The box ending just before a neighbour's pin it reaches past by a little; a name that then lies on the edge is seen later."""
    b = list(b)
    for x, y in strange:
        if b[0] < x < b[2] and b[1] < y < b[3]:
            k = min(range(4), key=lambda k: abs(b[k] - (x, y)[k % 2]))
            edge = (x, y)[k % 2] + (.1 if k < 2 else -.1)
            if abs(b[k] - edge) <= slack + .1 and all((p[k % 2] > edge + .05) if k < 2 else (p[k % 2] < edge - .05) for p in own):
                b[k] = edge
    return b


def _lead_box(b, own, strange, wires, ends, near: float, margin: float) -> list[float]:
    """The box with the leads that leave ``own`` pins, each as far as another line meets it or it bends; not to a part next to it."""
    box, same = [b.x0, b.y0, b.x1, b.y1], lambda p, q: math.dist(p, q) < 1e-6
    for pin in own:
        for wire in wires:
            for path in (wire, wire[::-1]):
                for u, v in zip(path, path[1:]):
                    if same(u, pin):
                        stops = sorted((math.dist(u, p), p) for p in [*ends, tuple(v)] if not same(p, u) and _on_segment(p, u, v))
                        if stops and stops[0][0] <= near and not any(same(stops[0][1], p) for p in strange):
                            x, y = stops[0][1]
                            box = [min(box[0], x - margin), min(box[1], y - margin), max(box[2], x + margin), max(box[3], y + margin)]
    return box


def _on_segment(p, u, v) -> bool:
    return abs((v[0] - u[0]) * (p[1] - u[1]) - (v[1] - u[1]) * (p[0] - u[0])) < 1e-6 and min(u[0], v[0]) - 1e-6 <= p[0] <= max(u[0], v[0]) + 1e-6 \
        and min(u[1], v[1]) - 1e-6 <= p[1] <= max(u[1], v[1]) + 1e-6


def _framed(clean: dict, lang: str, groups: list[dict] | None, width: float, style: dict):
    """(drawing, frames, what is known of the stages, the fitted drawing).  Fitting may move columns apart; the
    frames are then found again on the moved drawing."""
    pins = lambda table: {e["id"]: e["pins"] for e in table["elements"]}
    profile = _search_profile(clean, style, width)
    for turn in range(3):
        clean, items, info = _frames(clean, lang, groups, profile)
        if not items:
            return clean, items, info, None
        table = clean
        fit = fitted(lambda _: (table, {}), width, style, name="joint-sheet", spread=turn < 2)
        if pins(fit[0]) == pins(clean):
            break
        clean = {k: v for k, v in fit[0].items() if k != "regions"}
    return clean, items, info, fit


def _compose(raw, layout, prof, report, side, style, loop, probes, reads, lang, frame_items, titles, *, roomy: int,
             closer: float = 0.0, beside: bool = False, flows=None):
    s, look = report.scale, style["signals"]
    unit = ds.WIDTH[style["text"]["family"]]
    pt = style["text"]["size_pt"]
    notes: list[str] = []
    width = style["sheet"]["width_cm"]
    fr = style["frames"]
    # -- frame boxes in the circuit's own cm, then the circuit's place on the sheet (controller: top at y = 0)
    boxes = clear_edges(frame_boxes(frame_items, titles, s, fr, unit), frame_items, layout, prof, s, style, titles)
    wide = lettering_room(prof, style)
    own = union([extent(layout, s, wide), *boxes, *style_parts.bands(layout, s, prof, style)])
    drives = [(net, loop["outputs"][net.output]) for net in side.nets if net.output]
    gates = len({n for _, c in drives for n in (*c.get("switches", []), *c.get("complement", []))})
    lines = len({name for b, name in reads.items() if b in side.dropped})
    if not beside:
        lines += len(drives) + (gates if gates <= MAX_GATE_LINES else 0)
    channel = .75 + .16 * min(lines, 10) + .5 * roomy + (1.35 if drives and not beside else 0) - closer
    cx = width / 2 - (own.x0 + own.x1) / 2
    cy = channel - own.y0
    wires = _wires_cm(layout, s, cx, cy)
    fps = footprints(layout, s, wide)
    move = lambda b: Box(b.x0 + cx, b.y0 + cy, b.x1 + cx, b.y1 + cy)
    grow = lambda b, d: Box(b.x0 - d, b.y0 - d, b.x1 + d, b.y1 + d)
    said = _row_texts(loop, _driver(drives, layout, side.report.diagram.blocks, lang, style)) if beside and drives else {}
    room = _driver(drives, layout, side.report.diagram.blocks, lang, style, rows=True, said=said)["room"] if beside and drives else 0.0
    gx = width / 2 - (side.box.x0 + side.box.x1 + room) / 2
    gy = -side.box.y1
    shift = lambda p: (p[0] + gx, p[1] + gy)
    for net in side.nets:
        net.lines = [[shift(p) for p in line] for line in net.lines]
        net.ends = [shift(p) for p in net.ends]
        net.open_ends = [shift(p) for p in net.open_ends]
        net.source = net.source and shift(net.source)
    if beside:
        side.unsaid |= _crowded(side, drives, style["text"]["size_pt"])
    bodies, words = cs.walls(side)
    inv = lambda b: Box(b.x0 + gx, b.y0 + gy, b.x1 + gx, b.y1 + gy)
    bodies, words = [inv(b) for b in bodies], [inv(b) for b in words]
    boxes = [move(b) for b in boxes]
    circuit_box = move(own)
    bar = _bar(side, drives, bodies + words, layout, lang, style, said) if beside and drives else None
    held = [bar["box"], *bar["tags"]] if bar else []
    control_frame = _control_frame(bodies + words + held, fr, unit, lang) if fr["control"] and (fr["fill"] or fr["border"]) else None
    page = Box(-.35, min([b.y0 for b in bodies + words + held] + [p[1] for n in side.nets for l in n.lines for p in l]) - .45,
               width + .35, circuit_box.y1 + .5)
    sheet = wr.Field(page)
    part_boxes = [move(b) for f in fps.values() for b in f.bodies]
    name_boxes = [move(b) for f in fps.values() for b in f.labels] + [move(annotation_box(a, s, wide)) for a in layout.annotations]
    sheet.walls = [grow(b, .06) for b in part_boxes] + [grow(b, .04) for b in name_boxes]
    sheet.walls += [grow(b, .1) for b in bodies] + [grow(b, .04) for b in words]
    for f in fps.values():
        for a, b in f.leads:
            sheet.lines.append(((a[0] + cx, a[1] + cy), (b[0] + cx, b[1] + cy), "circuit"))
    for w in wires:
        sheet.add(w, "circuit")
    dots = [(x * s.x + cx, y * s.y + cy) for x, y in report.junctions]
    sheet.dots = list(dots)
    sheet.frames = boxes + ([control_frame[0]] if control_frame else [])
    title_boxes = _title_boxes(frame_items, boxes, titles, fr, unit)
    sheet.walls += [t[1] for t in title_boxes]
    arches = _arches(wires, dots)
    # -- colours of the measured quantities
    signals: dict[str, Signal] = {}
    pins = {f"{e.id}.{n}": (p[0] * s.x + cx, p[1] * s.y + cy) for e in layout.elements for n, p in e.pins.items()}
    named = {b for b in reads if b not in side.dropped}
    origin = (page.x0, page.y0)
    texts = {b["id"]: b["text"] for b in loop["control"].get("blocks", []) if b.get("type") == "tag" and b.get("text")}
    for bid, name in reads.items():
        probe = probes.get(name)
        if probe is None or probe.get("kind") not in ("current", "voltage"):
            continue
        sig = signals.get(name)
        if sig is None:
            color = look.get("own", {}).get(name) or look["colors"][len(signals) % len(look["colors"])]
            sig = signals[name] = Signal(name, probe["kind"], "", color, "")
            _find_places(sig, probe, layout, pins, wires, dots, origin, fps, (cx, cy))
            # no sensor on the arch of a crossing or on the edge of a frame
            clear = [p for p in sig.places if all(math.dist(p.at, c) > RING + HOP + .06 for c in arches)]
            clear = [p for p in clear if not any(b.x0 < p.at[0] < b.x1 and min(abs(p.at[1] - b.y0), abs(p.at[1] - b.y1)) < RING + .05
                                                 or b.y0 < p.at[1] < b.y1 and min(abs(p.at[0] - b.x0), abs(p.at[0] - b.x1)) < RING + .05
                                                 for b in boxes)] or clear
            sig.places = clear or sig.places
        sig.text = sig.text or texts.get(bid, "")
        sig.named = sig.named or bid in named
    for sig in signals.values():
        sig.text = sig.text or next((n.said for n in side.nets if n.probe == sig.probe and n.said), "") \
            or _symbol(sig, probes[sig.probe], layout)
    nets_of = {name: [n for n in side.nets if n.probe == name] for name in signals}
    for name, nets in nets_of.items():
        for net in nets:
            net.color = signals[name].color
            for more in cs.downstream(side, net):
                more.color = signals[name].color
    for net in side.nets:
        if net.output:
            net.color = look["gate"]
        net.color = net.color or look["other"]
    # -- the controller's own lines are on the sheet first
    owner = {id(net): (net.probe or f"net{i}") for i, net in enumerate(side.nets)}
    for net in side.nets:
        if net.probe is None and net.output is None:
            for line in net.lines:
                sheet.add(line, owner[id(net)])
    missed: list[str] = []
    # -- the ports that measured quantities still have to reach
    lead = look["head_pt"] * .0353 + .12
    todo = []
    for name, sig in signals.items():
        if sig.named:
            continue
        ends = []
        for net in nets_of[name]:
            ends += [(net.lines[i][-1], _way(net.lines[i][-2], net.lines[i][-1])) for i, arrow in net.heads if i < len(net.lines)]
        if not sig.places:
            missed += [b for b in reads if reads[b] == name]
            continue
        todo += [(sig, at, way) for at, way in ends]
    kept = {(sig.probe, at): _approach(at, way, lead) for sig, at, way in todo}
    sheet.walls += kept.values()
    # -- drive signals
    gate = _drive(sheet, side, drives, layout, fps, cx, cy, circuit_box, style, lang, bar)
    missed += gate["failed"]
    # -- measured quantities: from the sensor to every port that reads them, the nearest port first
    for name, sig in signals.items():
        for net in nets_of[name]:
            if sig.named:
                for line in net.lines:
                    sheet.add(line, name)
            else:
                net.lines, net.heads = [], []
    near = lambda sig, at: min(math.dist(p.at, at) for p in sig.places)
    while todo:
        # a quantity that is on the page already goes on first, so its branches stay together
        sig, at, way = min(todo, key=lambda t: (near(t[0], t[1]) - (100 if t[0].lines else 0)))
        todo.remove((sig, at, way))
        sheet.walls = [w for w in sheet.walls if w is not kept[sig.probe, at]]
        starts = sig.places if not sig.lines else _taps(sig, origin, lead)
        path = wr.route(sheet, starts, [wr.Start(at, (way,), lead=lead)], sig.probe)
        if path is None:
            missed += [b for b in reads if reads[b] == sig.probe]
            todo = [t for t in todo if t[0] is not sig]
            continue
        if not sig.lines:
            sig.sensor = path[0]
            half = RING + .05 if sig.kind == "current" and look["sensor"] == "ring" else .1
            sheet.walls.append(Box(path[0][0] - half, path[0][1] - half, path[0][0] + half, path[0][1] + half))
        elif not any(math.dist(path[0], q) < 1e-3 for l in sig.lines for q in (l[0], l[-1])):
            sig.dots.append(path[0])
        sig.lines.append(path)
        sheet.add(path, sig.probe)
    lines_of: dict[str, list[list[Point]]] = {}
    tips: dict[tuple[str, int], bool] = {}
    colors: dict[str, str] = {}

    def put(name, points, color, head):
        group = lines_of.setdefault(name, [])
        tips[(name, len(group))] = head
        colors[name] = color
        group.append(points)
    for net in side.nets:
        name = owner[id(net)] if net.output is None else f"drive:{net.output}"
        for i, line in enumerate(net.lines):
            put(name, line, net.color, any(k == i and a in ("end", "both") for k, a in net.heads))
    for sig in signals.values():
        for line in sig.lines:
            put(sig.probe, line, sig.color, True)
    for name, line, head in gate["lines"]:
        put(name, line, look["gate"], head)
    # -- lettering of the measured quantities
    taken = [grow(b, .02) for b in part_boxes + name_boxes + bodies + words] + [t[1] for t in title_boxes] + gate["walls"]
    taken += [line_box(a, b, .03) for a, b, _ in sheet.lines]
    taken += _edges(boxes)
    taken += [line_box(a, b, .03) for group in lines_of.values() for l in group for a, b in zip(l, l[1:])]
    lettering, label_ink, lettered_from = "", {}, len(taken)
    recoloured: set[int | str] = set()
    names_at: list[tuple[Point, Box]] = []           # (sensor, its name) of the quantities shown by name
    name_ink = lambda sig: sig.color if look["label_colored"] else "#000000"
    for sig in signals.values():
        for bid in (b for b in reads if reads[b] == sig.probe and b in named):
            label_ink[bid] = name_ink(sig)
        if not sig.lines:
            if not sig.named:
                continue
            own_name = _said_there(sig, layout, s, wide, fps, (cx, cy))
            at, box = _quiet_place(sig, taken, names_at, pt, unit, own_name and own_name[0], letters=[*name_boxes, *words])
            if own_name is not None:
                # the drawing names this spot already: its lettering takes the colour, the name is not said twice
                sig.sensor = at or min((p.at for p in sig.places), key=lambda q: math.dist(q, own_name[0]))
                taken.append(_mark(sig.sensor))
                names_at.append((sig.sensor, _mark(own_name[0])))
                sig.name_at, sig.printed = own_name[0], True
                which = own_name[1]
                if look["label_colored"]:
                    recoloured.add(which)
                    (x, y), size = own_name[0], layout.annotations[which].size if isinstance(which, int) else None
                    big = rf"\fontsize{{{size:g}}}{{{size * 1.2:g}}}\selectfont " if size else ""
                    lettering += rf"\node[inner sep=0pt,text={ds.tikz_ink(name_ink(sig))}] at ({x:.3f},{y:.3f}) {{{big}{sig.text}}};" + "\n"
                continue
            if at is None:
                notes.append(f"{sig.probe} 在主电路上没有空位标出测量点")
                continue
            sig.sensor = at
            taken.append(_mark(at))
            names_at.append((at, box))
        else:
            body = sig.lines[0][1:] if len(sig.lines[0]) > 2 else sig.lines[0]
            box = along(body, sig.text, pt, taken, width=unit) or along(sig.lines[0], sig.text, pt, taken, width=unit) \
                or spot(sig.sensor, sig.text, pt, taken, width=unit, gap=RING + .04)
        if box is None:
            notes.append(f"{sig.probe} 的线旁边没有空位，名称没有写上")
            continue
        taken.append(box)
        x, y = sig.name_at = centre(box)
        lettering += (rf"\node[inner sep=0pt,text={ds.tikz_ink(name_ink(sig))}] at ({x:.3f},{y:.3f}) "
                      rf"{{{ds.lettered(sig.text, look['label_style'])}}};" + "\n")
    # an arrow among the control blocks would no longer say which conductor it belongs to
    ceiling = max(b.y1 for b in [*bodies, *words, *gate["walls"]])
    arrows = _flows(flows, pins, [*taken, Box(page.x0, page.y0, page.x1, min(ceiling, circuit_box.y0))], style, unit)
    lettering += style_parts.flow_tex(arrows, style)
    flowing, unproved = style_parts.said(arrows)
    notes += unproved
    # -- TikZ
    shown = replace(layout, annotations=[a for i, a in enumerate(layout.annotations) if i not in recoloured],
                    elements=[replace(e, label="") if e.id in recoloured else e for e in layout.elements])
    tex = _tikz(shown, prof, report, style, side, (cx, cy), (gx, gy), boxes, title_boxes, lines_of, tips, colors, signals, [gate],
                wires, fps, lettering, label_ink, [control_frame] if control_frame else [], lang)
    evidence = {"figure": "system", "scale_cm_per_unit": [round(s.x, 4), round(s.y, 4)], "control_scale": round(side.s, 3),
                "groups_moved": side.moved,
                "signals": [{"probe": sig.probe, "kind": sig.kind, "measured_at": sig.where, "color": sig.color,
                             "inputs": sorted(b for b in reads if reads[b] == sig.probe),
                             "shown": "name" if sig.named else "line" if sig.lines else "missing"} for sig in signals.values()],
                "drives": gate["record"], "drawn_links": _drawn_links(side), **({"flows": flowing} if flowing else {})}
    trace = {"layout": layout, "nets": report.nets, "scale": s, "circuit_at": (cx, cy), "control_at": (gx, gy), "side": side, "ink": taken,
             "frame_boxes": boxes + ([control_frame[0]] if control_frame else []),
             "lines": lines_of, "signals": signals, "reads": reads, "gate": gate, "wires": wires, "footprints": fps,
             "empty": _empty_band(lines_of, [*gate["walls"], *taken[lettered_from:]], circuit_box.y0)}
    return Sheet(tex, evidence, notes + gate["notes"], trace), missed


def _empty_band(lines: dict, boxes: list[Box], top: float) -> float:
    """Height of the largest level band between controller (top at 0) and circuit that holds nothing but upright lines."""
    used = [(max(b.y0, 0), min(b.y1, top)) for b in boxes if b.y1 > 0 and b.y0 < top]
    used += [(a[1], a[1]) for group in lines.values() for l in group for a, b in zip(l, l[1:])
             if abs(a[1] - b[1]) < 1e-6 and 0 < a[1] < top]
    level, best = 0.0, 0.0
    for low, high in sorted(used) + [(top, top)]:
        best, level = max(best, low - level), max(level, high)
    return best


def _symbol(sig: Signal, probe: dict, layout) -> str:
    """A name for a quantity the controller shows no tag of: the channel's own, else the part's."""
    if m := re.fullmatch(r"([A-Za-z])_([A-Za-z0-9]+)", sig.probe):
        return rf"${m[1]}_{{\mathrm{{{m[2]}}}}}$"
    part = str(probe.get("element") or probe.get("positive") or "").partition(".")[0]
    el = layout.element(part) if part in {e.id for e in layout.elements} else None
    inner = re.sub(r"\\(?:mathrm|text|rm)\b|[\s{}$_]", "", (el.label or part) if el else part)
    return rf"$i_{{{inner}}}$" if sig.kind == "current" else rf"$v_{{{inner}}}$"


def _own_lead(element, fps, pin: Point, move: Point, least: float = .28) -> list[tuple[Point, Point]]:
    """The part's own lead, between its pin and its symbol."""
    if element.kind not in TWO_TERMINAL or not fps[element.id].bodies:
        return []
    b, (x, y) = fps[element.id].bodies[0], pin
    b = Box(b.x0 + move[0], b.y0 + move[1], b.x1 + move[0], b.y1 + move[1])
    end = (min(max(x, b.x0), b.x1), min(max(y, b.y0), b.y1))
    return [(pin, end)] if math.dist(end, pin) > least else []


def _joined(runs, dots) -> list[tuple[Point, Point]]:
    """Runs in line that meet at a point nothing else touches, as one: a wire and the lead it ends at."""
    runs = list(runs)
    ends = lambda p: sum(math.dist(p, q) < 1e-3 for r in runs for q in r)
    for i, (a, b) in enumerate(runs):
        for j, (c, d) in enumerate(runs[:i]):
            for p, far, q, on in ((a, b, c, d), (a, b, d, c), (b, a, c, d), (b, a, d, c)):
                level = 0 if abs(p[1] - far[1]) < 1e-6 and abs(q[1] - on[1]) < 1e-6 else 1
                if math.dist(p, q) < 1e-3 and ends(p) == 2 and not any(math.dist(p, s) < 1e-3 for s in dots) \
                        and abs(p[1 - level] - far[1 - level]) < 1e-6 and abs(q[1 - level] - on[1 - level]) < 1e-6 \
                        and (far[level] - p[level]) * (on[level] - q[level]) < 0:
                    return _joined([r for k, r in enumerate(runs) if k not in (i, j)] + [(far, on)], dots)
    return runs


def _find_places(sig: Signal, probe: dict, layout, pins, wires, dots, origin, fps, move) -> None:
    elements = {e.id: e for e in layout.elements}
    if sig.kind == "voltage":
        ref = probe.get("positive")
        sig.where = str(ref)
        if ref not in pins:
            return
        near = pins[ref]
        runs = _joined(_net_runs(wires, near) + _own_lead(elements[ref.partition(".")[0]], fps, near, move), dots)
        sig.places = [wr.Start(p.at, p.ways, .3 * math.dist(p.at, near)) for p in _places(runs, origin, .13)]
        return
    part = str(probe.get("element"))
    sig.where = part
    element = elements.get(part)
    if element is None:
        return
    names = [n for n in element.pins if n not in ("g", "gate")]
    if element.kind not in TWO_TERMINAL and element.kind not in SWITCHES:
        names = names[:1]
    if probe.get("pin"):                       # one phase of a motor
        names = [probe["pin"]]
    for k, n in enumerate(names[:2]):
        pin = pins[f"{part}.{n}"]
        here = _places(_branch(wires, pin, dots), origin, .2, cost=.15 * k)
        here += _places(_own_lead(element, fps, pin, move), origin, .14, cost=.15 * k + .05)
        sig.places += [replace(p, cost=p.cost + .06 * math.dist(p.at, pin)) for p in here]       # near its part
    if not sig.places:                         # short of room on the wire and on the lead: both together
        for k, n in enumerate(names[:2]):
            pin = pins[f"{part}.{n}"]
            runs = _joined(_branch(wires, pin, dots) + _own_lead(element, fps, pin, move, least=.05), dots)
            sig.places += _places(runs, origin, RING + DOT + .01, cost=.15 * k)


def _way(a: Point, b: Point) -> int:
    """The direction of a run: 0 right, 1 up, 2 left, 3 down."""
    if abs(a[1] - b[1]) < 1e-6:
        return 0 if b[0] > a[0] else 2
    return 1 if b[1] > a[1] else 3


def _taps(sig: Signal, origin, lead: float) -> list[wr.Start]:
    """Where a further branch may leave a line that is there: clear of the arrowheads at its ends."""
    runs = [(a, b) for line in sig.lines for a, b in zip(line, line[1:])]
    clear = [p for p in _places(runs, origin, .15) if all(math.dist(p.at, line[-1]) > lead + .1 for line in sig.lines)]
    return clear + [wr.Start(p.at, p.ways, p.cost + 2.5) for p in sig.places]


def _approach(at: Point, way: int, lead: float) -> Box:
    """The place of an arrowhead that arrives at ``at``: no other line crosses it."""
    dx, dy = wr.MOVES[way]
    x, y = at[0] - dx * lead, at[1] - dy * lead
    return Box(min(x, at[0]) - .02, min(y, at[1]) - .02, max(x, at[0]) + .02, max(y, at[1]) + .02)


def _said_there(sig: Signal, layout, s, prof, fps, move) -> tuple[Point, int | str] | None:
    """(where, the annotation's number or the part) the drawing itself prints this quantity's name beside its
    measuring point."""
    printed = [(a.text, annotation_box(a, s, prof), i) for i, a in enumerate(layout.annotations) if not a.arrow]
    printed += [(e.label, b, e.id) for e in layout.elements for b in fps[e.id].labels]
    for text, box, which in printed:
        if _plain_text(text) and _plain_text(text) == _plain_text(sig.text):
            x, y = centre(box)
            at = (x + move[0], y + move[1])
            if sig.places and min(math.dist(p.at, at) for p in sig.places) < .9:
                return at, which
    return None


def _mark(at: Point) -> Box:
    return Box(at[0] - RING, at[1] - RING, at[0] + RING, at[1] + RING)


def _quiet_place(sig: Signal, taken, there: list[tuple[Point, Box]], pt: float, unit: float,
                 near: Point | None = None, letters: list[Box] | tuple = ()) -> tuple[Point | None, Box | None]:
    """(where the sensor's mark stands free, room for its name): every name is nearest to its own mark.

    ``near``: the drawing says the name there already, so the mark goes beside it.  ``letters``: what is written
    in the drawing; a mark covers it only where every other place is worse."""
    # a voltage's dot is smaller than a current's ring: between narrow columns its name may come closer
    gaps = (RING + .04,) if near or sig.kind == "current" else (RING + .04, RING + .005)
    order = sorted(sig.places, key=lambda p: (any(_mark(p.at).overlaps(b) for b in letters), math.dist(p.at, near) if near else p.cost))
    for gap, p in ((g, p) for g in gaps for p in order):
        if sum(_mark(p.at).overlaps(t) for t in taken) > 2 or any(off(box, p.at) < off(box, at) + .1 for at, box in there):
            continue
        if near:
            return p.at, None
        if box := spot(p.at, sig.text, pt, taken, width=unit, gap=gap, others=[at for at, _ in there]):
            return p.at, box
    return None, None


def _drawn_links(side) -> list[str]:
    """The control table's connections as the figure carries them."""
    out = []
    for lk in side.report.diagram.links:
        a = f"{lk.start.block}.{lk.start.port}" if lk.start.block else "branch"
        b = f"{lk.end.block}.{lk.end.port}" if lk.end.block else "open"
        out.append(f"{a} -> {b}")
    return out


# ---- drive signals --------------------------------------------------------------------------------------
GRAZE = .14         # a line this little inside the clearance of a name was put there by the controller's layout


def _gate(fp, el, dx, dy):
    """(gate end, the way a line reaches it)."""
    x, y = fp.extra["gate_anchor"]
    side = fp.extra["side"]
    way = {(1, 0): 0, (0, 1): 1, (-1, 0): 2, (0, -1): 3}[(round(side[0]), round(side[1]))]
    return (x + dx, y + dy), way


def _natural(name: str) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


SECOND = .85        # lettering of the dead time under the name of the driver
READABLE = .9       # and where this program sizes the box: 6 pt when an 8 pt figure is printed at 5/6, one column of a paper


def _driver(drives: list, layout, blocks, lang: str, style: dict, rows: bool = False, said: dict | None = None, second: float = READABLE) -> dict:
    """What the box between controller and gates says, read from ``closed_loop.outputs``.

    ``rows``: the box stands upright at the controller's side and names the switches of each output in its row."""
    by_id = {b.id: b for b in blocks}
    elements = {e.id: e for e in layout.elements}
    label = lambda n: (elements[n].label or n).strip()
    unit, pt = ds.WIDTH[style["text"]["family"]], style["text"]["size_pt"]
    targets, kinds, dead, pairs, record, names = [], [], [], False, [], {}
    for net, cfg in drives:
        output = net if isinstance(net, str) else net.output
        block = by_id.get(output.split(".")[0])
        kinds.append(_modulator(cfg, f"{block.text or ''} {block.id}" if block else ""))
        dead.append(_seconds(cfg.get("dead_time")))
        pairs = pairs or bool(cfg.get("complement"))
        mine = [n for n in dict.fromkeys([*cfg.get("switches", []), *cfg.get("complement", [])]) if n in elements]
        targets += [n for n in mine if n not in targets]
        names[output] = ", ".join(dict.fromkeys(label(n) for n in sorted(mine, key=_natural)))
        record.append({"output": output, "switches": list(cfg.get("switches", [])), "complement": list(cfg.get("complement", []))})
    first = [k for k in dict.fromkeys(kinds) if k]
    words = [" + ".join(first + (["gate driver"] if lang != "zh" else ["驱动"]))] if first else ["Gate driver" if lang != "zh" else "驱动"]
    words[0] = words[0][0].upper() + words[0][1:]
    if pairs and len(set(dead)) == 1 and dead[0]:
        words.append((f"dead time {dead[0]}") if lang != "zh" else f"死区 {dead[0]}")
    sizes = [text_box_size(w, pt * unit * (1 if i == 0 else second), style["blocks"]["style" if i == 0 else "second"])
             for i, w in enumerate(words)]
    thick = sum(b for _, b in sizes) + .22 + .06 * (len(sizes) - 1)
    names.update(said or {})
    widest = max((text_size(t, pt)[0] * unit for t in names.values()), default=0)
    return {"targets": targets, "record": record, "words": words, "sizes": sizes, "thick": thick, "names": names, "label": label, "second": second,
            "widest": widest, "room": BAR_GAP + thick + BAR_ARROW + .08 + widest if rows else 0.0}


BAR_GAP, BAR_ARROW = .55, .5     # cm from the controller to the upright driver, and of the arrows behind it


def _beside_room(loop: dict, layout, lang: str, style: dict) -> tuple[float, dict]:
    """(width the upright driver takes, the controller without the lettering the driver's own rows say)."""
    from types import SimpleNamespace
    control = loop["control"]
    blocks = [SimpleNamespace(id=b.get("id"), text=b.get("text")) for b in control.get("blocks", [])]
    told = _driver(list((loop.get("outputs") or {}).items()), layout, blocks, lang, style, rows=True)
    said = {_switches(t) for t in told["names"].values()}
    rows = {t for t in _row_texts(loop, told).values()}
    texts = [t for t in control.get("texts", []) if t.get("text") not in rows and _switches(t.get("text")) not in said]
    links = [{k: v for k, v in lk.items() if k != "label" or _switches(v) not in said} for lk in control.get("links", [])]
    told = _driver(list((loop.get("outputs") or {}).items()), layout, blocks, lang, style, rows=True, said=_row_texts(loop, told))
    return (told["room"] if told["record"] else 0.0), {**control, "texts": texts, "links": links}


def _switches(text: str | None) -> frozenset:
    return frozenset(t for t in re.split(r"[,，、;/]", _plain_text(text)) if t)


def _row_texts(loop: dict, told: dict) -> dict[str, str]:
    """{output: the controller's own words at the end of that output} where they name its switches and say more, such
    as the phase of the carrier."""
    out, control = {}, loop["control"]
    leaves = {output: signal for signal, output in drive_signals(control, loop.get("outputs") or {}).items()}
    every = {_plain_text(told["label"](n)) for n in told["targets"]}
    for text in control.get("texts", []):
        plain = _plain_text(text.get("text"))
        there = {n for n in every if re.search(re.escape(n) + r"(?![A-Za-z0-9])", plain)}
        for output, names in told["names"].items():
            if there and there == _switches(names) and _switches(text["text"]) != there and output not in out:
                ends = [lk["to"] for lk in control.get("links", []) if isinstance(lk.get("to"), list)
                        and str(lk.get("from", "")).split(".")[0] == leaves[output].split(".")[0]]
                if any(abs(e[1] - text["at"][1]) < .3 for e in ends):
                    out[output] = text["text"]
    return out


def _crowded(side, drives, pt: float) -> set[str]:
    """Outputs that leave so near to each other that their lettering would stand on the next line: the names of the
    switches behind the driver say which is which."""
    links = side.report.diagram.links
    rows = sorted((net.source[1], k) for k, (net, _) in enumerate(drives) if net.source)
    tight = {k for (a, i), (b, j) in zip(rows, rows[1:]) if b - a < .95 * text_size("$d_a$", pt)[1] for k in (i, j)}
    return {links[i].name for k in tight for i in drives[k][0].links if links[i].end.block is None or links[i].end.block in side.dropped}


def _bar(side, drives, walls: list[Box], layout, lang: str, style: dict, said: dict) -> dict:
    """The upright driver: every output of the controller runs straight into its row."""
    out = _driver(drives, layout, side.report.diagram.blocks, lang, style, rows=True, said=said)
    pt, unit = style["text"]["size_pt"], ds.WIDTH[style["text"]["family"]]
    pitch = max([text_size(t, pt)[1] for t in out["names"].values()] + [.2]) * .76
    source = lambda net: net.source or net.lines[0][0]
    rows = sorted(((source(net)[1], net.output) for net, _ in drives), reverse=True)
    # rows nearer than their lettering are spread around their middle
    groups = [[y, 1] for y, _ in rows]
    k = 0
    while k + 1 < len(groups):
        (a, n), (b, m) = groups[k], groups[k + 1]
        if a - b < pitch * (n + m) / 2 - 1e-9:
            groups[k:k + 2] = [[(a * n + b * m) / (n + m), n + m]]
            k = max(k - 1, 0)
        else:
            k += 1
    level = [y + pitch * ((n - 1) / 2 - i) for y, n in groups for i in range(n)]
    ports = {output: y for (_, output), y in zip(rows, level)}
    y0, y1 = level[-1] - .28, level[0] + .28
    long = max(w for w, _ in out["sizes"]) + .3
    if y1 - y0 < long:              # the name runs up the box: longer, but not beyond the controller where that can be
        low, high = min(b.y0 for b in walls), max(b.y1 for b in walls)
        middle = (y0 + y1) / 2
        if high - low >= long:
            middle = min(max(middle, low + long / 2), high - long / 2)
        y0, y1 = min(y0, middle - long / 2), max(y1, middle + long / 2)
    x0 = max([b.x1 for b in walls] + [source(net)[0] for net, _ in drives]) + BAR_GAP
    x1 = x0 + out["thick"]
    tags = [Box(x1, y - pitch / 2 + .03, x1 + BAR_ARROW + .08 + text_size(out["names"][o], pt)[0] * unit, y + pitch / 2 - .03)
            for o, y in ports.items()]
    return {**out, "box": Box(x0, y0, x1, y1), "ports": ports, "tags": tags}


def _drive(sheet, side, drives, layout, fps, dx, dy, circuit_box, style, lang, bar: dict | None = None) -> dict:
    """The box between controller and gates, its lines, and what it was read from.

    Under the circuit, with lines on to the gates or their names; or, given ``bar``, upright beside the controller."""
    out = {"lines": [], "walls": [], "record": [], "box": None, "text": "", "labels": [], "notes": [], "failed": [], "upright": bool(bar)}
    if not drives:
        out["notes"].append("控制器没有驱动任何开关，没有画驱动线")
        return out
    unit, pt = ds.WIDTH[style["text"]["family"]], style["text"]["size_pt"]
    elements = {e.id: e for e in layout.elements}
    told = bar or _driver(drives, layout, side.report.diagram.blocks, lang, style)
    targets, sizes, label = told["targets"], told["sizes"], told["label"]
    sources = [(net, net.source or net.lines[0][0]) for net, _ in drives]
    n = len(sources)
    lead = style["signals"]["head_pt"] * .0353 + .12
    lines_up = not bar and len(targets) <= MAX_GATE_LINES
    if bar:
        box = bar["box"]
        x = box.x0
    else:
        w = max([a for a, _ in sizes] + [(len(targets) if lines_up else 1) * .3]) + .3
        gates = sorted(((t, *_gate(fps[t], elements[t], dx, dy)) for t in targets), key=lambda g: (g[1][0], g[1][1]))
        want = (sum(g[1][0] for g in gates) / len(gates) + sum(p[0] for _, p in sources) / len(sources)) / 2
        y1 = circuit_box.y0 - .42
        x = min(max(want, sheet.box.x0 + w / 2 + .5), sheet.box.x1 - w / 2 - .5)
        box = Box(x - w / 2, y1 - told["thick"], x + w / 2, y1)
        ports = [box.x0 + w * (k + 1) / (n + 1) for k in range(n)]      # one arrow each, on the lower side
    out.update(box=box, second=told["second"], text=told["words"], sizes=sizes, record=told["record"])
    sheet.walls.append(Box(box.x0 - .1, box.y0 - .1, box.x1 + .1, box.y1 + .1))
    out["walls"].append(box)
    # the controller's own lines keep the places they have, however near its lettering stands
    for net, _ in sources:
        for (ax, ay), (bx, by) in (q for line in net.lines for q in zip(line, line[1:])):
            for i, b in enumerate(sheet.walls):
                if abs(ay - by) < 1e-6 and min(ax, bx) < b.x1 and max(ax, bx) > b.x0:
                    if b.y1 - GRAZE < ay <= b.y1:
                        sheet.walls[i] = Box(b.x0, b.y0, b.x1, ay - 1e-3)
                    elif b.y0 <= ay < b.y0 + GRAZE:
                        sheet.walls[i] = Box(b.x0, ay + 1e-3, b.x1, b.y1)
    # no line may pass over the port another one still has to leave from
    stubs = {}
    for net, _ in sources:
        line = net.lines[0] if net.lines else []
        if len(line) > 1 and math.dist(line[0], line[1]) > 1e-6:
            far = min(1, .2 / math.dist(line[0], line[1]))
            stubs[net.output] = (line[0], tuple(p + (q - p) * far for p, q in zip(line[0], line[1])), f"port:{net.output}")
    order = (lambda q: (abs(bar["ports"][q[0].output] - q[1][1]), -q[1][0])) if bar else (lambda q: (abs(q[1][0] - x), -q[1][1]))
    for net, at in sorted(sources, key=order):
        starts = []
        for line in net.lines or [[net.source, net.source]]:
            if len(line) < 2 or math.dist(line[0], line[1]) < 1e-6:
                starts.append(wr.Start(at, (0, 1, 3)))
                continue
            a, b = line[0], line[1]
            way = _way(a, b)
            if net.source and math.dist(a, net.source) < 1e-3:
                starts.append(wr.Start(a, (way,)))
            starts += _places(list(zip(line, line[1:])), (sheet.box.x0, sheet.box.y0), .2)
            if not any(math.dist(line[-1], e) < 1e-3 for e in net.ends):
                starts.append(wr.Start(line[-1], (_way(line[-2], line[-1]),)))      # straight on from its loose end
        if bar:
            ends = [wr.Start((box.x0, bar["ports"][net.output]), (0,), lead=lead)]
        else:
            middle = (box.y0 + box.y1) / 2
            ends = [wr.Start((p, box.y0), (1,), lead=lead) for p in ports]
            ends += [wr.Start((box.x0, middle), (0,), lead=lead), wr.Start((box.x1, middle), (2,), lead=lead)] if n == 1 else []
        stubs.pop(net.output, None)
        held = len(sheet.lines)
        sheet.lines += stubs.values()
        path = wr.route(sheet, starts, ends, f"drive:{net.output}")
        del sheet.lines[held:]
        if path is None:
            out["failed"].append(net.output)
            out["notes"].append(f"{net.output} 到驱动框的线绕不过去，没有画出")
            continue
        if not bar:
            ports = [p for p in ports if abs(p - path[-1][0]) > 1e-3]
        out["lines"].append((f"drive:{net.output}", path, True))
        sheet.add(path, f"drive:{net.output}")
        net.lines = cs._prune(net.lines, net.ends + [path[0]]) if net.lines else []
        net.heads = [(i, "end") for i, l in enumerate(net.lines) if any(math.dist(l[-1], e) < 1e-3 for e in net.ends)]
        for line in net.lines:
            sheet.add(line, f"drive:{net.output}")
    if bar:
        for output, y in bar["ports"].items():
            line = [(box.x1, y), (box.x1 + BAR_ARROW, y)]
            out["lines"].append((f"gate:{output}", line, True))
            out["labels"].append((told["names"][output], (box.x1 + BAR_ARROW + .08, y), "west"))
            sheet.add(line, f"gate:{output}")
        sheet.walls += bar["tags"]
        out["walls"] += bar["tags"]
        out["shown"] = "rows"
        return out
    if lines_up:
        tops = [box.x0 + w * (k + 1) / (len(gates) + 1) for k in range(len(gates))]
        made = []
        mark = len(sheet.lines)
        for k, (t, at, way) in sorted(enumerate(gates), key=lambda q: abs(q[1][1][0] - x)):
            path = wr.route(sheet, [wr.Start((tops[k], box.y1), (1,))], [wr.Start(at, (way,), lead=lead - .1)], f"gate:{t}")
            if path is None:
                break
            made.append((f"gate:{t}", path, True))
            sheet.add(path, f"gate:{t}")
        if len(made) == len(gates) and (style["signals"]["link"] == "line" or _over(made, sheet.lines[:mark]) <= EASY):
            out["lines"] += made
            out["shown"] = "lines"
            return out
        del sheet.lines[mark:]
    # too many, no way through or a maze: an arrow with the switches' names
    text = ("to " if lang != "zh" else "至 ") + ", ".join(dict.fromkeys(label(t) for t in sorted(targets, key=_natural)))
    level = (box.y0 + box.y1) / 2
    tw, th = text_size(text, pt)
    tw *= unit
    busy = any(math.dist(l[-1], (box.x1, level)) < 1e-3 for _, l, _ in out["lines"])
    edge, sign = (box.x0, -1) if busy or box.x1 + .5 + tw > sheet.box.x1 else (box.x1, 1)
    line = [(edge, level), (edge + sign * .4, level)]
    out["labels"].append((text, (edge + sign * .48, level), "west" if sign > 0 else "east"))
    out["lines"].append(("gate:all", line, True))
    sheet.add(line, "gate:all")
    far = edge + sign * (.5 + tw)
    sheet.walls.append(Box(min(edge, edge + sign * .5), level - .14, max(edge, edge + sign * .5), level + .14))       # its arrow
    tag = Box(min(edge + sign * .4, far), level - th / 2 - .04, max(edge + sign * .4, far), level + th / 2 + .04)
    sheet.walls.append(tag)
    out["walls"].append(tag)
    out["shown"] = "names"
    return out


def _over(made: list, there: list) -> int:
    """Crossings of these lines with each other and with what was there."""
    lines = {name: [path] for name, path, _ in made}
    return sum(len(v) for v in wr.crossings(lines, [(a, b) for a, b, _ in there], HOP).values())


# ---- TikZ -----------------------------------------------------------------------------------------------
def _tag(fr: dict) -> float:
    """How far the small box of a title reaches beyond its words, cm; 0 for a title that stands free."""
    return .055 if str(fr["title"]).startswith("tag") else 0.0


def _along(b: Box, w: float, fr: dict) -> float:
    """Middle of a title of width ``w`` along its frame; a corner title keeps clear of the round corner."""
    side = min(.12 + fr["corner_mm"] * .05, max(.06, (b.x1 - b.x0 - w) / 2)) if fr["title"] != "above" else 0
    return {"left": b.x0 + side + w / 2, "center": (b.x0 + b.x1) / 2, "right": b.x1 - side - w / 2}[fr["title_align"]]


def _title_boxes(items, boxes, titles, fr, unit):
    """(text, room, edge colour) of every frame title."""
    if not fr["title"]:
        return []
    out = []
    for i, (r, b) in enumerate(zip(items, boxes)):
        text = titles.get(r["id"], r["title"])
        if not text:
            continue
        w, h = text_size(text, fr["title_pt"])
        w *= unit * (1.08 if "bold" in fr["title_style"] else 1)
        parts = [text]
        if w > b.x1 - b.x0 + .3 and " " in text:
            words = text.split(" ")
            cut = min(range(1, len(words)), key=lambda k: abs(len(" ".join(words[:k])) - len(" ".join(words[k:]))))
            parts = [" ".join(words[:cut]), " ".join(words[cut:])]
            w = max(text_size(p, fr["title_pt"])[0] for p in parts) * unit
        h = len(parts) * fr["title_pt"] * .0353 * 1.2 + 2 * _tag(fr)
        w += 3 * _tag(fr)
        x = _along(b, w, fr)
        y0 = {"above": b.y1 + .07, "inside": b.y1 - h - .07, "inside-bottom": b.y0 + .07, "tag": b.y1 - h - .07, "tag-bottom": b.y0 + .07}[fr["title"]]
        out.append((r"\\".join(parts), Box(x - w / 2, y0, x + w / 2, y0 + h), i))
    return out


def _control_frame(walls: list[Box], fr: dict, unit: float, lang: str) -> tuple[Box, str, Box | None]:
    """(frame, title, room of the title) around the controller.  Its upper edge is where the lines come in, so the
    name stands at the lower one."""
    whole = union(walls)
    whole = Box(whole.x0 - .2, whole.y0 - .2, whole.x1 + .2, whole.y1 + .2)
    if not fr["title"]:
        return whole, "", None
    text = "Controller" if lang != "zh" else "控制器"
    w, h = text_size(text, fr["title_pt"])
    w *= unit * (1.08 if "bold" in fr["title_style"] else 1)
    w, h = w + 3 * _tag(fr), h + 2 * _tag(fr)
    if fr["title"] != "above":
        whole = Box(whole.x0, whole.y0 - h - .1, whole.x1, whole.y1)
    y0 = whole.y0 + .12 if fr["title"] != "above" else whole.y0 - h - .1
    x = _along(whole, w, fr)
    return whole, text, Box(x - w / 2, y0, x + w / 2, y0 + h)


def _frames_tex(boxes, title_boxes, control_frames: list[tuple], fr: dict) -> tuple[str, str]:
    """(behind the circuit, over it): the frames and their titles."""
    ink = ds.tikz_ink
    back = ""
    frames = list(boxes)
    captions = [(t, b, fr["border_colors"][i % len(fr["border_colors"])]) for t, b, i in title_boxes]
    for whole, text, title in control_frames:
        if text and title:
            captions.append((text, title, fr["border_colors"][len(frames) % len(fr["border_colors"])]))
        frames.append(whole)
    corner = f"rounded corners={fr['corner_mm']:g}mm," if fr["corner_mm"] else ""
    for i, b in enumerate(frames):
        area = f"({b.x0:.3f},{b.y0:.3f}) rectangle ({b.x1:.3f},{b.y1:.3f})"
        if fr["shadow"]:
            for off, gray in ((.07, 10), (.045, 18)):
                back += rf"\fill[{corner}black!{gray}] ({b.x0 + off:.3f},{b.y0 - off:.3f}) rectangle ({b.x1 + off:.3f},{b.y1 - off:.3f});" + "\n"
        if fr["fill"] or fr["shadow"]:
            back += rf"\fill[{corner}fill={ink(fr['fill'][i % len(fr['fill'])] if fr['fill'] else '#ffffff')}] {area};" + "\n"
        if fr["border"]:
            edge = ink(fr["border_colors"][i % len(fr["border_colors"])])
            back += rf"\draw[{corner}color={edge},line width={fr['border_pt']:g}pt,{ds.dash(fr['border'], fr['border_pt'])}] {area};" + "\n"
    front = ""
    size = rf"\fontsize{{{fr['title_pt']:g}}}{{{fr['title_pt'] * 1.2:g}}}\selectfont "
    for text, b, edge in captions:
        if d := _tag(fr):
            rim = ink(fr["title_border"] or edge)
            x, _ = centre(b)
            x, anchor, align = {"left": (b.x0, "west", "left"), "right": (b.x1, "east", "right")}.get(fr["title_align"], (x, "center", "center"))
            words = r"\\".join(size + r"\strut " + ds.lettered(t, fr["title_style"]) for t in text.split(r"\\"))
            front += (rf"\node[inner xsep={1.5 * d * 28.45:.2f}pt,inner ysep={d * 14:.2f}pt,align={align},anchor={anchor},fill={ink(fr['title_fill'])},draw={rim},"
                      rf"line width=.5pt,rounded corners={fr['title_corner_mm']:g}mm,text={ink(fr['title_color'] or edge)}] at ({x:.3f},{centre(b)[1]:.3f}) {{{words}}};") + "\n"
            continue
        # one row stands on a common base line, with or without letters that reach below it
        x, y = centre(b)
        base = r"\\" not in text
        y = b.y0 + .28 * (b.y1 - b.y0) if base else y
        x, anchor, align = {"left": (b.x0, "west", "left"), "right": (b.x1, "east", "right")}.get(fr["title_align"], (x, "", "center"))
        place = f"align={align},anchor=" + (f"base {anchor}".strip() if base else anchor or "center")
        rows = r"\\".join(size + ds.lettered(t, fr["title_style"]) for t in text.split(r"\\"))
        front += rf"\node[inner sep=0pt,{place},text={ink(fr['title_color'] or edge)}] at ({x:.3f},{y:.3f}) {{{rows}}};" + "\n"
    return back, front


def _tikz(layout, prof, report, style, side, circuit_at, control_at, boxes, title_boxes, lines_of, tips, colors, signals, gates: list[dict],
          wires, fps, lettering, label_ink, control_frames: list[tuple], lang, dots=()) -> str:
    """``gates``: the driver boxes; ``control_frames``: (frame, title, room of the title); ``dots``: (point, colour) of joints."""
    look, fr, bl = style["signals"], style["frames"], style["blocks"]
    s = report.scale
    (cx, cy), (gx, gy) = circuit_at, control_at
    cm = "x=1cm,y=1cm"
    ink = ds.tikz_ink
    back, front = _frames_tex(boxes, title_boxes, control_frames, fr)
    # every line, the crossings arched
    fixed = [(a, b) for w in wires for a, b in zip(w, w[1:])]
    fixed += [((a[0] + cx, a[1] + cy), (b[0] + cx, b[1] + cy)) for f in fps.values() for a, b in f.leads]
    hops = wr.crossings(lines_of, fixed, HOP) if look["crossing"] == "hop" else {}
    signal_tex = ""
    tip = ds.head(look["head"], look["head_pt"])
    for name, group in lines_of.items():
        for i, points in enumerate(group):
            spots = {k: hops[(name, i, k)] for k in range(len(points) - 1) if (name, i, k) in hops}
            opts = [f"color={ink(colors[name])}", f"line width={look['line_pt']:g}pt", "line join=round"]
            if tips[(name, i)]:
                opts.append("-{" + tip + "}")
            else:
                opts.append("line cap=round")
            signal_tex += rf"\draw[{','.join(opts)}] {wr.hopped(points, spots, HOP)};" + "\n"
    for (x, y), color in [(p, sig.color) for sig in signals.values() for p in sig.dots] + list(dots):
        signal_tex += rf"\fill[fill={ink(color)}] ({x:.3f},{y:.3f}) circle ({DOT});" + "\n"
    for sig in signals.values():
        if sig.sensor:
            x, y = sig.sensor
            if sig.kind == "current" and look["sensor"] == "ring":
                signal_tex += rf"\draw[color={ink(sig.color)},line width={max(look['line_pt'], .9):g}pt] ({x:.3f},{y:.3f}) circle ({RING});" + "\n"
            elif sig.kind != "motion":                              # an angle or a speed is read at the machine itself
                signal_tex += rf"\fill[fill={ink(sig.color)}] ({x:.3f},{y:.3f}) circle ({DOT + .01:.3f});" + "\n"
    for gate in (g for g in gates if g["box"]):
        b = gate["box"]
        round_ = f"rounded corners={bl['corner_mm']:g}mm," if bl["corner_mm"] else ""
        if bl["shadow"]:
            for off, gray in ((.06, 14), (.035, 28)):
                signal_tex += rf"\fill[{round_}black!{gray}] ({b.x0 + off:.3f},{b.y0 - off:.3f}) rectangle ({b.x1 + off:.3f},{b.y1 - off:.3f});" + "\n"
        fill = ink(bl["fill"][0]) if bl["fill"] else "white"
        edge = f"draw={ink(bl['border'])},line width={bl['border_pt']:g}pt" if bl["border"] else "draw=none"
        signal_tex += rf"\filldraw[{round_}fill={fill},{edge}] ({b.x0:.3f},{b.y0:.3f}) rectangle ({b.x1:.3f},{b.y1:.3f});" + "\n"
        pt = style["text"]["size_pt"]
        rows = [rf"\fontsize{{{pt * (1 if i == 0 else gate.get('second', SECOND)):.3g}}}{{{pt * 1.1:.3g}}}\selectfont " + ds.lettered(t, bl["style" if i == 0 else "second"])
                for i, t in enumerate(gate["text"])]
        x, y = centre(b)
        turned = ",rotate=90" if gate["upright"] else ""
        signal_tex += rf"\node[inner sep=0pt,align=center{turned}] at ({x:.3f},{y:.3f}) {{" + r"\\".join(rows) + "};\n"
        for text, at, anchor in gate["labels"]:
            signal_tex += rf"\node[inner sep=0pt,anchor={anchor},text={ink(look['gate'])}] at ({at[0]:.3f},{at[1]:.3f}) {{{text}}};" + "\n"
    by_link = {i: net.color for net in side.nets for i in net.links if net.color and net.color != look["other"]}
    under, over, letters = cs.tex(side, by_link, label_ink, slanted="italic" in bl["style"], wide_heads=look["head"] == "open")
    scope = rf"\begin{{scope}}[shift={{({gx:.4f}cm,{gy:.4f}cm)}},x={side.s:.5g}cm,y={side.s:.5g}cm,line width={bl['border_pt']:g}pt]" + "\n"
    body = (rf"\begin{{scope}}[{cm}]" + "\n" + back + "\\end{scope}\n"
            + rf"\begin{{scope}}[shift={{({cx:.4f}cm,{cy:.4f}cm)}}]" + "\n" + circuit_tex(layout, prof, report, style) + "\\end{scope}\n"
            + (scope + under + "\\end{scope}\n" if under else "")
            + rf"\begin{{scope}}[{cm}]" + "\n" + signal_tex + "\\end{scope}\n"
            + scope + over + letters + "\\end{scope}\n"
            + rf"\begin{{scope}}[{cm}]" + "\n" + lettering + front + "\\end{scope}\n")
    from .mode_sheet import picture
    words_used = [e.label for e in layout.elements] + [t[0] for t in title_boxes] + [t for g in gates for t in g["text"]] + [t for _, t, _ in control_frames] + [lettering] + \
        [lb.text for lb in side.report.geometry.labels]
    return document(picture(body, prof, s) + "\n", style, cjk=any(has_wide(t or "") for t in words_used))
