"""The controller of a joint figure: the project's control table in a borrowed look, packed to a width.

Blocks, texts and connections are the table's.  Only the look fields are changed on a copy, and
whole independent groups (a protection chain, a second loop) are moved as one piece so that a tall
controller fits under its circuit.  Tags of measured quantities and textbook plant blocks are taken
out: their lines are to be drawn from the sensors on the circuit instead (``joint_sheet``).
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field, replace
import math

from . import drawing_style as ds
from .control.check import Label, Report, _on_path, _signal_of, check, extent
from .control.functions import parse as parse_functions
from .control.paper import block_class
from .control.model import CIRCLE_TYPES
from .geometry import Box
from .profiles import Profile, get_profile

EPS = 1e-6
GAP_X, GAP_Y = .7, .55          # cm between packed groups
ALONG = .14                     # cm between a box and a line that runs along its edge
LEAST_PT = 6.5
SCALES = (1, .92, .85, .78, .72)
Point = tuple[float, float]


class SideError(ValueError):
    pass


@dataclass
class Net:
    """One signal: its lines in printed cm, and where it comes from and goes to."""
    name: str                                   # the signal, e.g. "vc" or "fm.y"
    lines: list[list[Point]]
    ends: list[Point] = field(default_factory=list)       # ports of blocks that stay
    heads: list[tuple[int, str]] = field(default_factory=list)      # (line, "end" | "start" | "both")
    links: list[int] = field(default_factory=list)
    probe: str | None = None                    # measured quantity it carries
    output: str | None = None                   # drive command it carries
    said: str = ""                              # the name written on a line of a block that is taken out
    open_ends: list[Point] = field(default_factory=list)  # drawn stubs that end nowhere
    source: Point | None = None                 # the port that drives it, also when that block is taken out
    color: str | None = None


@dataclass
class Side:
    report: Report
    prof: Profile
    s: float
    box: Box                                    # printed extent of what is drawn
    nets: list[Net]
    dropped: set[str]
    moved: int                                  # groups that were moved to pack the figure
    unit: float                                 # width factor of the lettering
    unsaid: set[str] = field(default_factory=set)        # free texts that go with a removed line


def _look(control: dict, style: dict) -> dict:
    """The table's blocks in the borrowed look; nothing that is computed changes."""
    out = deepcopy(control)
    b, k = style["blocks"], []
    out.pop("figure", None)
    out["regions"] = []
    out["images"] = []
    for block in out.get("blocks", []):
        kind = block.get("type", "block")
        for key in ("shadow", "inner_shadow", "corner_radius", "border", "border_width", "color", "font", "font_weight"):
            block.pop(key, None)
        if kind == "tag":
            block["style"] = "plain"
            block["fill"] = block["border"] = "none"
            continue
        name = block_class(block)[1]
        if name not in k and kind in ("block", "limiter", "compare"):
            k.append(name)
        fills = b["fill"]
        block["fill"] = "white" if not fills else fills[(k.index(name) if name in k else 0) % len(fills)] \
            if kind not in CIRCLE_TYPES or len(fills) == 1 else "white"
        block["border"] = b["border"] or "none"
        if b["border"] is None and kind in (*CIRCLE_TYPES, "switch"):
            block["border"] = "#000000"
        if kind in ("block", "limiter"):
            block["corner_radius"] = round(b["corner_mm"] / 10, 3)
            block["shadow"] = b["shadow"]
            if b["border"]:
                block["border_width"] = b["border_pt"]
        block["font_weight"] = "bold" if "bold" in b["style"] and kind in ("block", "compare") else "normal"
    for link in out.get("links", []):
        link.pop("color", None)
        link.pop("font", None)
    for text in out.get("texts", []):
        text.pop("color", None)
        text.pop("font", None)
    return out


def _small_tags(control: dict, gone: set[str]) -> None:
    """A tag that is taken out keeps only the port its line leaves from, so it holds no room."""
    leaves: dict[str, set[str]] = {}
    for lk in control.get("links", []):
        for end in (lk.get("from"), lk.get("to")):
            if isinstance(end, str) and "." in end:
                block, _, port = end.partition(".")
                leaves.setdefault(block, set()).add(port)
    for b in control.get("blocks", []):
        if b["id"] in gone and b.get("type") == "tag" and leaves.get(b["id"]) in ({"e"}, {"w"}):
            w, h = b.get("size", (0.8, 0.6))
            way = 1 if leaves[b["id"]] == {"e"} else -1
            b["at"] = [round(b["at"][0] + way * (w - .3) / 2, 4), b["at"][1]]
            b["size"] = [.3, h]
            b.pop("text", None)


def _roomy(control: dict, report: Report, prof: Profile) -> dict:
    """Boxes too small for their text at this size grow around their centre; at most by half."""
    from .control.check import COMPARE_TEXT, TEXT_PAD, TEXT_PAD_Y, font_of, text_box_size
    out, s = control, report.geometry.s
    for i, b in enumerate(report.diagram.blocks):
        if b.type not in ("block", "tag", "compare") or not b.text:
            continue
        w, h = text_box_size(b.text, font_of(b.font, prof), b.font_weight)
        room = COMPARE_TEXT if b.type == "compare" else 1.0
        need = [round((w + 2 * TEXT_PAD + .1) / room / s, 3), round((h + 2 * TEXT_PAD_Y) / room / s + .005, 3)]
        size = [max(a, n) for a, n in zip(b.size, need)]
        if size != list(b.size) and all(n <= 1.5 * a for a, n in zip(b.size, size)):
            if out is control:
                out = deepcopy(control)
            out["blocks"][i]["size"] = size
    return out


def _groups(control: dict, report: Report) -> list[dict]:
    """Independent pieces of the drawing: {blocks, links, texts} index sets with their box (layout units)."""
    dia, g = report.diagram, report.geometry
    root = {b.id: b.id for b in dia.blocks}

    def find(a):
        while root[a] != a:
            a = root[a]
        return a
    signal = _signal_of(dia, g.paths)
    anchor: dict[int, str] = {}
    for i, lk in enumerate(dia.links):
        for end in (lk.start, lk.end):
            if end.block in root:
                first = anchor.setdefault(signal[i], end.block)
                root[find(end.block)] = find(first)
    for b in dia.blocks:
        if b.reads is not None and b.reads.block in root:
            root[find(b.id)] = find(b.reads.block)
    groups: dict[str, dict] = {}
    s = g.s
    for i, b in enumerate(dia.blocks):
        item = groups.setdefault(find(b.id), {"blocks": [], "links": [], "texts": [], "boxes": []})
        item["blocks"].append(i)
        item["boxes"].append(g.bodies[b.id])
    owners = {b.id: find(b.id) for b in dia.blocks}
    names = {}
    for i, lk in enumerate(dia.links):
        key = owners.get(anchor.get(signal[i]), None)
        if key is None:
            return []
        groups[key]["links"].append(i)
        names[lk.name] = key
        if g.paths[i]:
            xs, ys = [p[0] * s for p in g.paths[i]], [p[1] * s for p in g.paths[i]]
            groups[key]["boxes"].append(Box(min(xs), min(ys), max(xs), max(ys)))
    for lb in g.labels:
        key = owners.get(lb.owner.split(" ")[0]) or names.get(lb.owner) or names.get(lb.owner.rsplit(" ", 1)[0])
        if key:
            groups[key]["boxes"].append(lb.box)
    for i, t in enumerate(dia.texts):
        at = (t.at[0] * s, t.at[1] * s)
        near = min(groups.values(), key=lambda q: min(max(b.x0 - at[0], 0, at[0] - b.x1) + max(b.y0 - at[1], 0, at[1] - b.y1)
                                                     for b in q["boxes"]))
        near["texts"].append(i)
    for item in groups.values():
        item["box"] = Box(min(b.x0 for b in item["boxes"]), min(b.y0 for b in item["boxes"]),
                          max(b.x1 for b in item["boxes"]), max(b.y1 for b in item["boxes"]))
    return list(groups.values())


def _moved(control: dict, shifts: list[tuple[dict, float, float]]) -> dict:
    """The table with whole groups shifted (layout units)."""
    out = deepcopy(control)
    r = lambda v: round(v, 4)
    for item, dx, dy in shifts:
        for i in item["blocks"]:
            b = out["blocks"][i]
            b["at"] = [r(b["at"][0] + dx), r(b["at"][1] + dy)]
            for name, p in (b.get("throws") or {}).items():
                b["throws"][name] = [r(p[0] + dx), r(p[1] + dy)]
        for i in item["links"]:
            lk = out["links"][i]
            for key in ("from", "to"):
                if isinstance(lk[key], list):
                    lk[key] = [r(lk[key][0] + dx), r(lk[key][1] + dy)]
            if lk.get("via"):
                lk["via"] = [[r(p[0] + dx), r(p[1] + dy)] for p in lk["via"]]
        for i in item["texts"]:
            t = out["texts"][i]
            t["at"] = [r(t["at"][0] + dx), r(t["at"][1] + dy)]
    return out


def _shrink(spans: list[tuple[float, float]]):
    """A map of one axis that closes the stretches nothing but passing lines occupy."""
    merged: list[list[float]] = []
    for low, high in sorted(spans):
        if merged and low <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], high)
        else:
            merged.append([low, high])
    if not merged:
        return lambda v: v
    starts, saved = [merged[0][0]], [0.0]
    for (_, a), (b, _) in zip(merged, merged[1:]):
        starts.append(b)
        saved.append(saved[-1] + b - a)

    def f(v):
        for (low, high), cut in zip(reversed(merged), reversed(saved)):
            if v >= low - 1e-9:
                return min(v, high) - cut if v <= high else high - cut
        return v
    return f


def _squeezed(control: dict, report: Report) -> dict:
    """Lines longer than an arrow needs are shortened: whole empty columns and rows of each group go."""
    dia, g = report.diagram, report.geometry
    s = g.s
    out = deepcopy(control)
    for item in _groups(control, report):
        ids = {dia.blocks[i].id for i in item["blocks"]}
        names = {dia.links[i].name for i in item["links"]}
        texts = {dia.texts[i].name for i in item["texts"]}
        xs, ys = [], []
        for bid in ids:
            b = g.bodies[bid]
            xs.append((b.x0 - .27, b.x1 + .27))
            ys.append((b.y0 - .2, b.y1 + .2))
        for lb in g.labels:
            if lb.owner.split(" ")[0] in ids or lb.owner in names | texts or lb.owner.rsplit(" ", 1)[0] in names:
                xs.append((lb.box.x0 - .06, lb.box.x1 + .06))
                ys.append((lb.box.y0 - .06, lb.box.y1 + .06))
        for i in item["links"]:
            for p in g.paths[i] or []:
                xs.append((p[0] * s - .14, p[0] * s + .14))
                ys.append((p[1] * s - .14, p[1] * s + .14))
        _map(out, item, s, _shrink(xs), _shrink(ys))
    return out


def _map(out: dict, item: dict, s: float, fx, fy) -> None:
    """Every position of one group through a map of each axis (cm)."""
    at = lambda p: [round(fx(p[0] * s) / s, 4), round(fy(p[1] * s) / s, 4)]
    for i in item["blocks"]:
        b = out["blocks"][i]
        b["at"] = at(b["at"])
        for name, p in (b.get("throws") or {}).items():
            b["throws"][name] = at(p)
    for i in item["links"]:
        lk = out["links"][i]
        for key in ("from", "to"):
            if isinstance(lk[key], list):
                lk[key] = at(lk[key])
        if lk.get("via"):
            lk["via"] = [at(p) for p in lk["via"]]
    for i in item["texts"]:
        out["texts"][i]["at"] = at(out["texts"][i]["at"])


def _spread(short: list[tuple[float, float, float]]):
    """A map of one axis that widens the stretches (from, to, length needed) that are too short."""
    cuts: list[tuple[float, float]] = []
    for low, high, need in sorted(short, key=lambda r: r[1]):
        missing = need - (high - low) - sum(d for v, d in cuts if low < v < high)
        if missing > 1e-3:
            cuts.append((max((low + high) / 2, high - .02), missing))
    return lambda v: v + sum(d for at, d in cuts if at < v)


def _opened(control: dict, report: Report, need: float) -> dict:
    """Room for every arrowhead: the last stretch of a line, from its last corner or branch on, is at least ``need`` cm."""
    dia, g = report.diagram, report.geometry
    s, out = g.s, None
    signal = _signal_of(dia, g.paths)
    for item in _groups(control, report):
        short: tuple[list, list] = ([], [])
        for i in item["links"]:
            path = g.paths[i]
            if not path or len(path) < 2 or dia.links[i].end.block is None or dia.links[i].arrow not in ("end", "both"):
                continue
            a, b = path[-2], path[-1]
            k = 0 if abs(a[1] - b[1]) < EPS else 1
            stops = [a] + [g.paths[j][0] for j in item["links"] if j != i and signal[j] == signal[i] and g.paths[j]
                           and _on_path(g.paths[j][0], [a, b])]
            reach = min((abs(p[k] - b[k]) for p in stops if math.dist(p, b) > 1e-6), default=1e9) * s
            if reach < need - 1e-3:
                low, high = sorted((b[k] * s, b[k] * s + (reach if a[k] > b[k] else -reach)))
                short[k].append((low, high, need))
        if short[0] or short[1]:
            out = out or deepcopy(control)
            _map(out, item, s, _spread(short[0]), _spread(short[1]))
    return out or control


def _parted(control: dict, report: Report) -> dict:
    """A line that runs along the edge of a box moves off it, past the caption the box carries on that side."""
    dia, g = report.diagram, report.geometry
    s, out = g.s, None
    for item in _groups(control, report):
        ids = {dia.blocks[i].id for i in item["blocks"]}
        short: tuple[list, list] = ([], [])
        for i in item["links"]:
            path = [(x * s, y * s) for x, y in g.paths[i] or []]
            for a, b in zip(path, path[1:]):
                k = 0 if abs(a[1] - b[1]) < EPS else 1          # 0: it runs across, so the distance is upwards
                at, (low, high) = a[1 - k], sorted((a[k], b[k]))
                span = lambda box: ((box.x0, box.x1), (box.y0, box.y1))[k]
                edges = lambda box: ((box.y0, box.y1), (box.x0, box.x1))[k]
                for bid in ids:
                    body = g.bodies[bid]
                    if min(high, span(body)[1]) - max(low, span(body)[0]) < .2:
                        continue
                    near, far = edges(body)
                    below = at <= near + 1e-6
                    away = near - at if below else at - far
                    if not -1e-6 <= away < ALONG - 1e-3:
                        continue
                    need = ALONG
                    for lb in g.labels:
                        if lb.owner.split(" ")[0] == bid and min(high, span(lb.box)[1]) > max(low, span(lb.box)[0]):
                            reach = near - edges(lb.box)[0] if below else edges(lb.box)[1] - far
                            need = max(need, reach + .08)
                    short[1 - k].append((at, near, need) if below else (far, at, need))
        if short[0] or short[1]:
            out = out or deepcopy(control)
            _map(out, item, s, _spread(short[0]), _spread(short[1]))
    return out or control


def _packed(control: dict, report: Report, width: float) -> tuple[dict, int]:
    """Groups on shelves, in the order they stand on the page (top left first)."""
    items = _groups(control, report)
    if len(items) < 2:
        return control, 0
    s = report.geometry.s
    items.sort(key=lambda q: (-q["box"].y1, q["box"].x0))
    shifts, x, top, low = [], 0.0, 0.0, 0.0
    rows: list[list] = [[]]
    for item in items:
        w = item["box"].x1 - item["box"].x0
        if rows[-1] and x + w > width + EPS:
            rows.append([])
            x = 0.0
        rows[-1].append((item, x))
        x += w + GAP_X
    for row in rows:
        height = max(q["box"].y1 - q["box"].y0 for q, _ in row)
        used = sum(q["box"].x1 - q["box"].x0 for q, _ in row)
        gap = (width - used) / (len(row) - 1) if len(row) > 1 else 0
        gap = min(gap, 2.2)
        left = (width - used - gap * (len(row) - 1)) / 2
        for q, _ in row:
            shifts.append((q, (left - q["box"].x0) / s, (top - q["box"].y1) / s))
            left += q["box"].x1 - q["box"].x0 + gap
        top -= height + GAP_Y
    return _moved(control, shifts), len(items)


def _signal_name(link, functions) -> str:
    if link.start.block is None:
        return ""
    fn = functions.get(link.start.block)
    return (fn and fn.output_at(link.start.port, link.start.offset)) or link.start.block


def _prune(lines: list[list[Point]], keep: list[Point]) -> list[list[Point]]:
    """Runs that lead nowhere are taken off: every loose end must be one of ``keep``."""
    cuts = [p for line in lines for p in line] + keep
    runs: list[tuple[Point, Point]] = []
    for line in lines:
        for a, b in zip(line, line[1:]):
            on = sorted((p for p in cuts if _on_path(p, [a, b])), key=lambda p: math.dist(a, p))
            chain = [a, *on, b]
            runs += [(p, q) for p, q in zip(chain, chain[1:]) if math.dist(p, q) > 1e-4]
    same = lambda p, q: math.dist(p, q) < 1e-4
    while True:
        loose = [i for i, (a, b) in enumerate(runs)
                 if any(not any(same(p, k) for k in keep)
                        and sum(same(p, u) + same(p, v) for u, v in runs) == 1 for p in (a, b))]
        if not loose:
            break
        runs = [r for i, r in enumerate(runs) if i not in loose]
    # joined again into lines that keep their direction
    out: list[list[Point]] = []
    for line in lines:
        piece: list[Point] = []
        for a, b in zip(line, line[1:]):
            on = [r for r in runs if _on_path(r[0], [a, b]) and _on_path(r[1], [a, b])]
            on = sorted((sorted(r, key=lambda p: math.dist(a, p)) for r in on), key=lambda r: math.dist(a, r[0]))
            for p, q in on:
                if piece and same(piece[-1], p):
                    piece.append(q)
                else:
                    if len(piece) > 1:
                        out.append(piece)
                    piece = [p, q]
        if len(piece) > 1:
            out.append(piece)
    return [_merged(line) for line in out]


def _merged(line: list[Point]) -> list[Point]:
    out = [line[0]]
    for a, b, c in zip(line, line[1:], line[2:]):
        if (abs(a[0] - b[0]) > EPS) != (abs(b[0] - c[0]) > EPS):
            out.append(b)
    return out + [line[-1]]


def _nets(report: Report, control: dict, probes: dict[str, str], outputs: dict[str, str], dropped: set[str]) -> list[Net]:
    dia, g = report.diagram, report.geometry
    s = g.s
    functions, _ = parse_functions(control.get("functions"), dia)
    signal = _signal_of(dia, g.paths)
    nets: dict[int, Net] = {}
    for i, (lk, path) in enumerate(zip(dia.links, g.paths)):
        if not path:
            continue
        net = nets.setdefault(signal[i], Net("", []))
        points = [(p[0] * s, p[1] * s) for p in path]
        net.lines.append(points)
        net.links.append(i)
        if lk.start.block is not None:
            net.name = net.name or _signal_name(lk, functions)
            net.source = points[0]
            if lk.start.block in probes:
                net.probe = probes[lk.start.block]
            if lk.start.block not in dropped:
                net.ends.append(points[0])
            elif lk.label:
                net.said = net.said or lk.label
        if lk.end.block is not None:
            if lk.end.block not in dropped:
                net.ends.append(points[-1])
                net.heads.append((len(net.lines) - 1, lk.arrow))
        elif lk.open and lk.start.block not in dropped:
            net.open_ends.append(points[-1])
            net.heads.append((len(net.lines) - 1, lk.arrow))
    for net in nets.values():
        if net.name in outputs:
            net.output = outputs[net.name]
    return list(nets.values())


def _loose_texts(report: Report, dropped: set[str], nets: list[Net]) -> set[str]:
    """Free texts at the end of a line that is taken out with its block; they name the quantity."""
    dia, g = report.diagram, report.geometry
    gone: set[str] = set()
    for net in nets:
        for i in net.links:
            lk = dia.links[i]
            if lk.start.block in dropped and lk.end.block is None and g.paths[i]:
                x, y = g.paths[i][-1]
                for t in dia.texts:
                    if math.dist(t.at, (x, y)) * g.s < .35:
                        gone.add(t.name)
                        net.said = net.said or t.text
    return gone


def build(control: dict, style: dict, width: float, tallest: float, *, probes: dict[str, str], outputs: dict[str, str],
          keep: set[str]) -> Side:
    """The controller at the largest size that is legible, no wider than ``width`` and no taller than
    ``tallest`` (cm).  ``probes``: input block -> measured quantity; ``outputs``: signal -> the output whose gates
    it drives (``protection_chain.drive_signals``); ``keep``: those that stay as names."""
    text, base = style["text"], get_profile("ieee-double")
    unit = ds.WIDTH[text["family"]]
    first = check(control, base)
    if errors := first.graph_errors():
        raise SideError("控制图本身没有通过检查，先修好再出图：" + "；".join(errors[:3]))
    drawn = _look(control, style)
    kinds = {b.id: b.type for b in first.diagram.blocks}
    dropped = {b for b in probes if b not in keep or kinds.get(b) != "tag"}
    out_nets = {l.end.block for l, sig in zip(first.diagram.links, _signal_of(first.diagram, first.geometry.paths))
                if l.end.block and kinds.get(l.end.block) == "tag"}
    dropped |= {b for b in out_nets if not any(l.start.block == b for l in first.diagram.links)}
    _small_tags(drawn, dropped)
    trouble = "画不下"
    best = None
    # wide lettering may leave the arrows too little room: smaller type first, then without the bold
    sizes = [text["size_pt"] - d for d in (0, .5, 1, 1.5, 2) if d == 0 or text["size_pt"] - d >= LEAST_PT]
    for weight, size_pt in [(w, z) for w in (("bold", "normal") if "bold" in style["blocks"]["style"] else ("bold",)) for z in sizes]:
        if best:
            break
        if weight == "normal":
            for b in drawn["blocks"]:
                b.pop("font_weight", None)
        for k in SCALES:
            prof = Profile("joint-control", width_cm=1e3, font_pt=round(size_pt * unit, 3), line_pt=style["signals"]["line_pt"],
                           bipole_len=base.bipole_len, transistor_scale=base.transistor_scale, dot_pt=1.3 * style["signals"]["line_pt"])
            sized = _roomy(drawn, check(drawn, prof, k), prof)
            one = check(sized, prof, k)
            for tight in (True, False):
                table, at = sized, one
                if tight:
                    table = _squeezed(sized, one)
                    at = check(table, prof, k)
                    for room in (lambda c, r: _opened(c, r, style["signals"]["head_pt"] * .0353 + .12), _parted):
                        more = room(table, at)
                        if more is not table:
                            wider = check(more, prof, k)
                            if not wider.errors:
                                table, at = more, wider
                table, moved = _packed(table, at, width)
                rep = check(table, prof, k)
                if not rep.errors:
                    break
            box = extent(rep.diagram, rep.geometry, prof)
            if box.x1 - box.x0 > width + .02:
                trouble = f"控制图宽 {box.x1 - box.x0:.1f} cm，图宽只有 {width:.1f} cm"
                continue
            if rep.errors:
                trouble = rep.errors[0]
                continue
            high = box.y1 - box.y0
            if high > tallest:
                trouble = f"控制图高 {high:.1f} cm，一页放不下"
                continue
            # a smaller size is worth it only when it saves a good part of the page
            if best is None or (best[0] > .55 * width and high < .8 * best[0]):
                best = (high, rep, prof, box, moved, size_pt)
    if best is None:
        raise SideError(f"主电路和控制合不到一张图里：{trouble}。把控制图和主电路分成两张画，或把图加宽")
    _, rep, prof, box, moved, size_pt = best
    nets = _nets(rep, control, probes, outputs, dropped)
    unsaid = _loose_texts(rep, dropped, nets)
    return Side(rep, replace(prof, font_pt=size_pt), rep.geometry.s, box, nets, dropped, moved, unit, unsaid)


def tex(side: Side, colors: dict[int, str], label_ink: dict[str, str], *, slanted: bool = False,
        wide_heads: bool = False) -> tuple[str, str, str]:
    """(shadows, blocks, lettering), in the controller's own layout units; ``slanted``: italics inside the blocks."""
    from .control.emit import _block, _font, _p, _shadow
    from .geometry import unscaled
    from .regions import ink_tikz
    dia, g = side.report.diagram, side.report.geometry
    shown = [b for b in dia.blocks if b.id not in side.dropped]
    under = "".join(_shadow(b, side.s) for b in shown)
    over = "".join(_block(b, side.s, side.prof, False) for b in shown)
    out = []
    signs = iter(g.signs)
    names = {b.id for b in dia.blocks}
    lettered = {b.id for b in dia.blocks if b.type in ("block", "compare")} if slanted else set()
    by_name = {lk.name: i for i, lk in enumerate(dia.links)}
    for lb in g.labels:
        owner = lb.owner.split(" ")[0]
        sign = next(signs) if lb.owner.endswith(" sign") else None
        if lb.owner in by_name and dia.links[by_name[lb.owner]].start.block in side.dropped:
            continue
        if owner in side.dropped and owner in names:
            continue
        if lb.owner in side.unsaid:
            continue
        pt = lb.pt / side.unit
        link = by_name.get(lb.owner)
        ink = label_ink.get(owner) or (colors.get(link) if link is not None else None) or lb.color
        col = f", text={ink_tikz(ink, False)}" if ink else ""
        if sign:
            at, text = sign[0], f"${'-' if sign[1] == '-' else '+'}$"
            if wide_heads and owner in g.bodies:       # clear of the strokes of an open arrowhead
                body = g.bodies[owner]
                mid = (body.x0 + body.x1) / 2, (body.y0 + body.y1) / 2
                at = tuple(m + (v - m) * 1.22 for v, m in zip(at, mid))
        else:
            at, text = ((lb.box.x0 + lb.box.x1) / 2, (lb.box.y0 + lb.box.y1) / 2), ds.heavy(lb.text) if lb.font_weight == "bold" else lb.text
            if lb.owner in lettered:
                text = r"\\".join(rf"{{\itshape {row}}}" for row in text.split(r"\\"))
        out.append(rf"\node[inner sep=0pt, align=center, font={_font(pt)}{col}] at {_p(unscaled(at, g.scale))} {{{text}}};" + "\n")
    return under, over, "".join(out)


def walls(side: Side) -> tuple[list[Box], list[Box]]:
    """(bodies, lettering) of what is drawn, in cm."""
    dia, g = side.report.diagram, side.report.geometry
    bodies = [g.bodies[b.id] for b in dia.blocks if b.id not in side.dropped]
    names = {b.id for b in dia.blocks}
    gone = {lk.name for lk in dia.links if lk.start.block in side.dropped}
    words = [lb.box for lb in g.labels
             if lb.owner not in gone | side.unsaid and not (lb.owner.split(" ")[0] in names and lb.owner.split(" ")[0] in side.dropped)]
    return bodies, words


def downstream(side: Side, net: Net) -> list[Net]:
    """Signals that still are this one quantity: behind blocks that take nothing else (a filter, a gain)."""
    dia = side.report.diagram
    arrivals: dict[str, set[int]] = {}
    leaving: dict[str, list[Net]] = {}
    for n in side.nets:
        for i in n.links:
            lk = dia.links[i]
            if lk.end.block:
                arrivals.setdefault(lk.end.block, set()).add(id(n))
            if lk.start.block:
                leaving.setdefault(lk.start.block, []).append(n)
    kinds = {b.id: b.type for b in dia.blocks}
    out, todo = [], [net]
    while todo:
        n = todo.pop()
        for i in n.links:
            bid = dia.links[i].end.block
            if bid is None or kinds.get(bid) != "block" or arrivals[bid] != {id(n)}:
                continue
            nexts = {id(m): m for m in leaving.get(bid, [])}
            if len(nexts) == 1:
                m = next(iter(nexts.values()))
                if m.output is None and m.probe is None and m not in out:
                    out.append(m)
                    todo.append(m)
    return out


__all__ = ["Label", "Net", "Side", "SideError", "build", "tex", "walls", "downstream"]
