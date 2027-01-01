"""What a borrowed style changes on the magnetic parts, and the power-flow arrows beside the circuit.

The parts keep their footprint, so every check on the drawing holds as before.  A power-flow arrow is the caller's own
statement: it runs level with two pins of the circuit and is put where nothing else stands; the receipt says that its
direction was not measured.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import re

from . import drawing_style as ds
from .free_text import centre, line_box
from .geometry import COIL_HALF_W, Box, footprint, text_size

PT = 2.54 / 72.27                  # cm
BAND = (.12, .24)                  # cm the ground of a transformer goes past the outer edge of its windings, and past its ends
STEP, NEAR, FAR = .05, .22, 2.5    # cm: how an arrow looks for its place, away from the line it belongs to
SHORTEST = .8                      # cm of an arrow
MAX_FLOWS = 12
SIDES = {"above": (0, 1), "below": (0, -1), "left": (-1, 0), "right": (1, 0)}


class PartError(ValueError):
    pass


# ---- inductors, windings, cores --------------------------------------------------------------------------------
def _transformers(layout, scale, prof):
    return [(e, footprint(e, scale, prof)) for e in layout.elements if e.kind == "transformer"]


def bands(layout, scale, prof, style: dict) -> list[Box]:
    """The tinted grounds behind the transformers, in the circuit's own cm."""
    if not style["circuit"]["transformer_fill"]:
        return []
    out = []
    for e, fp in _transformers(layout, scale, prof):
        points = [p for coil in fp.extra["coils"] for p in coil]
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        (ax, ay), (bx, by) = fp.extra["coils"][0]
        across, ends = COIL_HALF_W + BAND[0], BAND[1]
        dx, dy = (ends, across) if abs(ax - bx) > abs(ay - by) else (across, ends)
        band = Box(min(xs) - dx, min(ys) - dy, max(xs) + dx, max(ys) + dy)
        for b in fp.labels:             # its own name stands on the ground altogether, not across the edge
            if b.overlaps(band):
                band = Box(min(band.x0, b.x0 - .05), min(band.y0, b.y0 - .05), max(band.x1, b.x1 + .05), max(band.y1, b.y1 + .05))
        out.append(band)
    return out


def discs(layout, scale, prof, style: dict) -> list[tuple[float, float, float, str]]:
    """(centre, radius, colour) behind every round voltage source: colours in turn from the top, light enough for its sign."""
    from .figure_family import WHITE, contrast, mix
    if not (fills := style["circuit"]["source_fill"]):
        return []
    round_ones = []
    for e in layout.elements:
        if e.kind in ("V", "vac") and not e.opts.get("battery"):
            b = max(footprint(e, scale, prof).bodies, key=lambda b: (b.x1 - b.x0) * (b.y1 - b.y0))
            round_ones.append(((b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2, min(b.x1 - b.x0, b.y1 - b.y0) / 2))
    out = []
    for k, (x, y, r) in enumerate(sorted(round_ones, key=lambda c: (-round(c[1], 2), c[0]))):
        color = fills[k % len(fills)]
        while contrast(color, style["circuit"]["color"]) < 3:
            color = mix(color, WHITE, .1)
        out.append((x, y, r, color))
    return out


def on_ground(layout, scale, prof, style: dict) -> list[tuple[str, str, str]]:
    """(transformer, other part on its ground, side it stands on)."""
    out = []
    for (e, _), band in zip(_transformers(layout, scale, prof), bands(layout, scale, prof, style)):
        for o in layout.elements:
            for b in footprint(o, scale, prof).bodies + footprint(o, scale, prof).labels if o.id != e.id else []:
                if b.overlaps(band, -.02):
                    out.append((e.id, o.id, "right" if b.x0 + b.x1 > band.x0 + band.x1 else "left"))
                    break
    return out


def dressed(layout, scale, prof, style: dict, paint=None):
    """(layout to draw, TeX behind it): grounds and cores the way the style has them."""
    look, tex = style["circuit"], ""
    corner = min(BAND) / 2
    for x, y, r, color in discs(layout, scale, prof, style) if paint is None else ():
        tex += rf"\fill[fill={ds.tikz_ink(color)}] ({x:.3f},{y:.3f}) circle ({r:.3f});" + "\n"
    for b in bands(layout, scale, prof, style):
        tex += rf"\fill[fill={ds.tikz_ink(look['transformer_fill'])},rounded corners={corner:.2f}cm] ({b.x0:.3f},{b.y0:.3f}) rectangle ({b.x1:.3f},{b.y1:.3f});" + "\n"
    if look["core"] != "lines":
        plain = []
        for e in layout.elements:
            if e.kind != "transformer" or e.opts.get("core", True) is False:
                plain.append(e)
                continue
            lines = footprint(e, scale, prof).extra["core_lines"]
            plain.append(replace(e, opts={**e.opts, "core": False}))
            if look["core"] == "dashed":
                (a, b), (c, d) = lines
                ink = f"color={ds.tikz_ink(look['color'])}" if paint is None else paint.transformer(e.id)["core"]
                wide = max(prof.line_pt, .4)
                tex += (rf"\draw[{ink},line width={wide:g}pt,{ds.dash('dashed', wide)}] ({(a[0] + c[0]) / 2:.4f},{(a[1] + c[1]) / 2:.4f}) -- "
                        rf"({(b[0] + d[0]) / 2:.4f},{(b[1] + d[1]) / 2:.4f});" + "\n")
        layout = replace(layout, elements=plain)
    return layout, "\\begin{scope}[x=1cm,y=1cm]\n" + tex + "\\end{scope}\n" if tex else ""


def symbols(body: str, style: dict) -> str:
    """The circuit with solid bars for its coils; they fill the length of the turns they stand for."""
    if style["circuit"]["coils"] != "block":
        return body
    return "{\\ctikzset{inductor=european, inductors/width=.8, bipoles/fullgeneric/height=.2}%\n" + body + "}\n"


# ---- power flow ----------------------------------------------------------------------------------------------------
@dataclass
class Flow:
    text: str
    a: str
    b: str
    side: str
    by: float | None
    color: str
    line: tuple = ()
    room: Box | None = None         # of its text


def read(items, pins: dict, style: dict, caption) -> list[Flow]:
    """The caller's arrows, checked; ``pins``: {part.pin: (x, y)} on the sheet."""
    if items is None:
        return []
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_FLOWS:
        raise PartError(f"flows 写成列表，1～{MAX_FLOWS} 个箭头")
    out, inks = [], style["flow"]["colors"]
    for i, f in enumerate(items):
        where = f"flows[{i}]"
        if not isinstance(f, dict) or set(f) - {"from", "to", "side", "text", "by", "color"} or not {"from", "to", "side"} <= set(f):
            raise PartError(f"{where} 写成 {{from: 器件.引脚, to: 器件.引脚, side: above/below/left/right, text, by, color}}，后三项可以不写")
        for key in ("from", "to"):
            if f[key] not in pins:
                raise PartError(f"{where}.{key} 的 {f[key]} 不是主电路的引脚（写成 器件.引脚，如 S1.s）")
        if f["side"] not in SIDES:
            raise PartError(f"{where}.side 可选 {'、'.join(SIDES)}")
        by = f.get("by")
        if by is not None and (type(by) not in (int, float) or not 0 < by <= 10):
            raise PartError(f"{where}.by 写离开那条线的距离，0～10 cm")
        color = f.get("color", inks[len(out) % len(inks)])
        if not isinstance(color, str) or not re.fullmatch(ds.HEX, color):
            raise PartError(f"{where}.color 写成 #rrggbb")
        text = caption(f["text"], f"{where}.text", 60) if f.get("text") else ""
        k = 0 if SIDES[f["side"]][1] else 1
        if abs(pins[f["to"]][k] - pins[f["from"]][k]) < SHORTEST:
            raise PartError(f"{where} 从 {f['from']} 到 {f['to']} 在{'横' if k == 0 else '竖'}向不到 {SHORTEST:g} cm，画不出箭头：换两个离得远些的引脚，"
                            f"或者把 side 写成 {'left、right' if k == 0 else 'above、below'}")
        out.append(Flow(text, f["from"], f["to"], f["side"], by, color))
    return out


def place(flows: list[Flow], pins: dict, taken: list[Box], style: dict, unit: float) -> None:
    """Each arrow at the first free place on its side, nearest to its line first; what is placed joins ``taken``."""
    look = style["flow"]
    pt, half = look["text_pt"], max(look["width_pt"], look["head_pt"] * .95) * PT / 2 + .02
    bold = 1.08 if "bold" in look["text_style"] else 1
    for f in flows:
        (ax, ay), (bx, by) = pins[f.a], pins[f.b]
        dx, dy = SIDES[f.side]
        level = dx == 0
        w, h = text_size(f.text, pt) if f.text else (0, 0)
        w *= unit * bold
        base = (max if dx + dy > 0 else min)((ay, by) if level else (ax, bx))
        inline = look["text"] == "inline" and f.text
        length = abs(bx - ax) if level else abs(by - ay)
        if inline and length < (w if level else h) + 1.0:
            raise PartError(f"从 {f.a} 到 {f.b} 的功率流箭头长 {length:.1f} cm，中间写不下“{f.text}”：换两个离得远些的引脚，或把画法表的 flow.text 写成 beside")
        found, off = None, f.by if f.by is not None else NEAR + half
        while found is None and off <= FAR:
            at = base + (dx + dy) * off
            line = ((ax, at), (bx, at)) if level else ((at, ay), (at, by))
            mx, my = (line[0][0] + line[1][0]) / 2, (line[0][1] + line[1][1]) / 2
            if f.text and not inline:
                mx, my = mx + dx * (half + .05 + w / 2), my + dy * (half + .05 + h / 2)
            room = Box(mx - w / 2, my - h / 2, mx + w / 2, my + h / 2) if f.text else None
            boxes = [line_box(*line, half), *([room] if room else [])]
            hit = next((t for t in taken if any(b.overlaps(t, .03) for b in boxes)), None)
            if hit is None:
                found = line, room, boxes
            elif f.by is not None:
                x, y = centre(hit)
                raise PartError(f"从 {f.a} 到 {f.b} 的功率流箭头放在离线 {f.by:g} cm 处会压到 ({x:.2f}, {y:.2f}) 那里的东西；不写 by 就由程序找最近的空位")
            off += STEP
        if found is None:
            raise PartError(f"从 {f.a} 到 {f.b} 的功率流箭头在 {f.side} 一侧 {FAR:g} cm 以内没有空位；换一侧，或换两个引脚")
        f.line, f.room, boxes = found
        taken += boxes


def flow_tex(flows: list[Flow], style: dict) -> str:
    """TikZ in cm on the sheet."""
    look, out = style["flow"], ""
    size = rf"\fontsize{{{look['text_pt']:g}}}{{{look['text_pt'] * 1.2:g}}}\selectfont "
    for f in flows:
        ink = ds.tikz_ink(f.color)
        a, b = f.line
        opts = f"color={ink},line width={look['width_pt']:g}pt"
        tip = "-{" + ds.head(look["head"], look["head_pt"]) + "}"
        pieces = [(a, b, True)]
        if look["text"] == "inline" and f.room:
            r, level = f.room, abs(a[1] - b[1]) < 1e-9
            lo, hi = (r.x0 - .1, r.x1 + .1) if level else (r.y0 - .1, r.y1 + .1)
            first, second = (lo, hi) if (b[0] + b[1]) > (a[0] + a[1]) else (hi, lo)
            at = lambda v: (v, a[1]) if level else (a[0], v)
            pieces = [(a, at(first), False), (at(second), b, True)]
        for p, q, end in pieces:
            out += rf"\draw[{opts}{',' + tip if end else ''}] ({p[0]:.3f},{p[1]:.3f}) -- ({q[0]:.3f},{q[1]:.3f});" + "\n"
        if f.room:
            x, y = centre(f.room)
            out += rf"\node[inner sep=0pt,text={ink if look['text_colored'] else 'black'}] at ({x:.3f},{y:.3f}) {{{size}{ds.lettered(f.text, look['text_style'])}}};" + "\n"
    return out


def said(flows: list[Flow]) -> tuple[list[dict], list[str]]:
    """(evidence, notes) of the arrows."""
    way = lambda f: ("right" if f.line[1][0] > f.line[0][0] else "left") if SIDES[f.side][1] else ("up" if f.line[1][1] > f.line[0][1] else "down")
    record = [{"text": f.text, "from": f.a, "to": f.b, "points": way(f), "side": f.side, "color": f.color} for f in flows]
    names = "、".join(f"“{f.text}”" if f.text else f"{f.a} 到 {f.b}" for f in flows)
    return record, [f"功率流箭头 {names} 的方向和文字是调用时写的，没有和仿真核对"] if flows else []


__all__ = ["Flow", "PartError", "bands", "dressed", "flow_tex", "on_ground", "place", "read", "said", "symbols"]
