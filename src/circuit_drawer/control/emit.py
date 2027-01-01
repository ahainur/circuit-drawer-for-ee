"""Control diagram -> standalone TikZ document, in the circuit figures' style:
the same preamble (Times, 8 pt), line width, arrowheads, dots and region
tints.  Coordinates are written verbatim in layout units; ``x``/``y``
carry the scale.  Everything is drawn from the checker's ``Geometry``.
"""

from __future__ import annotations

import math

from ..emit import HOP_R, _regions, preamble, _box_decoration, weighted
from ..figure_style import paper_profile
from ..geometry import has_wide, unscaled
from ..glyphs import tikz as glyph_tikz
from ..profiles import Profile
from ..regions import LINE_HEAD, ink_tikz
from .check import CONTACT_R, SLASH_HALF, SUM_R, TOGGLE_FRAC, VECTOR_GAP, Label, Report
from .model import CIRCLE_TYPES, TAG_STYLE, Block, Diagram, block_fill

CROSS = 0.62           # half-size of the x in a multiplier, as a fraction of the radius
DIV_BAR = 0.6          # half-length of the divider's bar, fraction of the radius
DIV_DOT = (0.45, 0.09)  # divider dots: distance from centre and dot radius, fractions
LIMIT_AXES = 0.36      # limiter axes reach this fraction of the box from its centre
LIMIT_KNEE = (0.16, 0.24)   # limiter knee (x, y) as fractions of the box size
LIMIT_FLAT = 0.34      # limiter flat runs end this fraction of the box from the centre
TAG_FRAME = 0.6        # tag frame width, as a fraction of the line width


def _n(v: float) -> str:
    return f"{v:.4f}".rstrip("0").rstrip(".") if abs(v) > 1e-9 else "0"


def _p(p) -> str:
    return f"({_n(p[0])},{_n(p[1])})"


def _rgb(hex_: str) -> str:
    r, g, b = (int(hex_[i:i + 2], 16) for i in (1, 3, 5))
    return f"{{rgb,255:red,{r};green,{g};blue,{b}}}"


def _font(pt: float) -> str:
    return rf"\fontsize{{{_n(pt)}}}{{{_n(pt * 1.2)}}}\selectfont"


def _texts(dia: Diagram) -> list[str]:
    out = [b.text or "" for b in dia.blocks] + [b.label or "" for b in dia.blocks]
    out += [text for b in dia.blocks for text in b.port_labels.values()]
    out += [lk.label or "" for lk in dia.links] + [t.text for t in dia.texts]
    out += [r.label or "" for r in dia.regions]
    return out


def emit(rep: Report, prof: Profile, mono: bool = False, grid: bool = False, *, base_dir=None, look=None) -> str:
    """``look``: the colour preset of the circuit this controller belongs to (style_presets)."""
    dia, g = rep.diagram, rep.geometry
    prof = paper_profile(prof, dia.raw)
    cjk = any(has_wide(t) for t in _texts(dia))
    out = [preamble(prof, cjk).replace(r"\usepackage{circuitikz}",
                                       "\\usepackage{circuitikz}\n\\usetikzlibrary{arrows.meta}")]
    out.append(f"% {dia.name}: control diagram, 1 layout unit = {_n(g.s)} cm ({prof.name})\n")
    out.append(rf"\begin{{tikzpicture}}[x={_n(g.s)}cm, y={_n(g.s)}cm, "
               rf"line width={prof.line_pt}pt, line join=round]" "\n")
    if grid:
        out.append(_grid(rep))
    out.append(body(rep, prof, mono, base_dir=base_dir, look=look))
    out.append("\\end{tikzpicture}\n" + ("\\end{CJK}\n" if cjk else "") + "\\end{document}\n")
    return "".join(out)


def body(rep: Report, prof: Profile, mono: bool = False, *, base_dir=None, look=None) -> str:
    """The checked diagram, also used inside a circuit's controller frame."""
    if not mono:
        from ..style_presets import control_report
        rep = control_report(rep, prof, look)
    dia, g = rep.diagram, rep.geometry
    prof = paper_profile(prof, dia.raw)
    s, out = g.scale, []
    from ..figure_images import tex as image_tex
    out.append(image_tex(dia.raw, s, base_dir, mono=mono, foreground=False))
    if dia.regions:
        out.append("% ---- regions (background) ----\n")
        out += _regions(dia.regions, s, prof, mono)
    # the raised shadows (paper look) go under the lines: an arrow that ends at a block's lower or
    # right side ends inside its shadow, and drawn over the lines the shadow hid the arrow's tip
    shadows = [(b, _shadow(b, g.s)) for b in dia.blocks]
    if any(sh for _, sh in shadows):
        out.append("% ---- shadows ----\n")
        out += [f"% ---- {b.id} shadow ----\n{sh}" for b, sh in shadows if sh]
    out.append("% ---- links ----\n")
    blocks = {b.id: b for b in dia.blocks}
    hops = diagram_hops(rep)
    for i, (lk, path) in enumerate(zip(dia.links, g.paths)):
        out.append(_link(lk, path, blocks, g.s, mono, hops.get(i, {})))
    if g.dots:
        out.append("% ---- branch dots ----\n")
        out += [rf"\fill {_p(p)} circle ({_n(prof.dot_pt)}pt);" "\n" for p in g.dots]
    for b in dia.blocks:
        out.append(f"% ---- {b.id} ({b.type}) ----\n")
        out.append(_block(b, g.s, prof, mono))
    if g.signs:
        out.append("% ---- signs ----\n")
        sign_labels = (lb for lb in g.labels if lb.owner.endswith(" sign"))
        for (at, sign), lb in zip(g.signs, sign_labels):
            col = f", text={ink_tikz(lb.color, mono)}" if lb.color else ""
            out.append(rf"\node[inner sep=0pt{col}, font={_font(lb.pt)}] at {_p(unscaled(at, s))} "
                       rf"{{${'-' if sign == '-' else '+'}$}};" "\n")
    out.append("% ---- text ----\n")
    out += [_label(lb, g.s, mono) for lb in g.labels if not lb.owner.endswith(" sign")]
    out.append(image_tex(dia.raw, s, base_dir, mono=mono))
    return "".join(out)


def _label(lb: Label, s: float, mono: bool) -> str:
    c = ((lb.box.x0 + lb.box.x1) / 2 / s, (lb.box.y0 + lb.box.y1) / 2 / s)
    col = f", text={ink_tikz(lb.color, mono)}" if lb.color else ""
    return (rf"\node[inner sep=0pt, align=center, font={_font(lb.pt)}{col}] at {_p(c)} "
            rf"{{{weighted(lb.text, lb.font_weight)}}};" "\n")


def diagram_hops(report: Report) -> dict[int, dict[int, list[float]]]:
    """Paper figures use plain crossings. The run locations are shared by preview and export."""
    figure = report.diagram.raw.get("figure")
    if not isinstance(figure, dict) or figure.get("crossing_bridges") is not True:
        return {}
    g = report.geometry
    return crossings(g.paths, g.dots, g.s)


def crossings(paths, dots, s: float) -> dict[int, dict[int, list[float]]]:
    """Where a horizontal piece of one line crosses a vertical piece of another (or of itself) with
    no branch dot: {line: {segment: [x of each crossing]}}.  The horizontal line hops over the
    vertical one there (``_link``), as the circuits' crossing wires do, so a crossing never reads as
    a junction; a branch is where a dot is.  A crossing within a hop's reach of either piece's end
    (a corner, a port, an arrowhead) is left plain: no arc fits there."""
    from .check import EPS, axis_runs, wire_crossings
    reach = HOP_R / s
    runs = axis_runs(zip(path or (), (path or ())[1:]) for path in paths)
    out: dict[int, dict[int, list[float]]] = {}
    for i, k, _, x, y in wire_crossings(runs, reach):
        # Keep the wire under a nearby tee: an arc lifted off its dot looks disconnected.
        if any(abs(dx - x) <= reach + EPS and abs(dy - y) <= reach + EPS for dx, dy in dots):
            continue
        out.setdefault(i, {}).setdefault(k, []).append(x)
    return out


def hop_spans(path, hops, s):
    """Start and end x of each arch in path order, shared by TikZ and the editable SVG."""
    r = HOP_R / s
    spans = {}
    for k, xs in hops.items():
        runs = []
        for x in sorted(xs):
            if runs and x - r <= runs[-1][1] + 1e-9:
                runs[-1] = (runs[-1][0], x + r)
            else:
                runs.append((x - r, x + r))
        spans[k] = runs if path[k][0] < path[k+1][0] else [(b, a) for a, b in reversed(runs)]
    return spans


def _hopped(path, hops: dict[int, list[float]], s: float) -> str:
    text = _p(path[0])
    spans = hop_spans(path, hops, s)
    for k, (a, b) in enumerate(zip(path, path[1:])):
        for start, end in spans.get(k, ()):
            a0, a1 = (180, 0) if start < end else (0, 180)
            text += (f" -- {_p((start, a[1]))} arc[start angle={a0},end angle={a1},"
                     f"x radius={_n(abs(end - start) * s / 2)}cm,y radius={_n(HOP_R)}cm]")
        text += f" -- {_p(b)}"
    return text


def _link(lk, path, blocks: dict[str, Block], s: float, mono: bool = False, hops=None) -> str:
    if not path:
        return ""
    path = list(path)
    # a line meets a switch contact at its circle, not its centre
    for idx, end, nxt in ((0, lk.start, 1), (-1, lk.end, -2)):
        b = blocks.get(end.block) if end.block else None
        if b is not None and b.type == "switch":
            p, q = path[idx], path[nxt]
            d = math.dist(p, q)
            k = CONTACT_R / s / d
            path[idx] = (p[0] + (q[0] - p[0]) * k, p[1] + (q[1] - p[1]) * k)
        elif b is not None and b.shape:
            # a line into an OR gate's curved back or the multiplexer's slanted side runs on to it
            from .shapes import meet
            path[idx] = meet(b, path[idx], path[nxt])
    # A vector signal is a double line; its open head is the one TikZ fits to double lines.
    tip = "Implies" if lk.vector else rf"Stealth[length={_n(LINE_HEAD)}cm]"
    arrow = {"end": f"-{{{tip}}}", "start": f"{{{tip}}}-", "both": f"{{{tip}}}-{{{tip}}}",
             "none": ""}[lk.arrow]
    opts = [arrow] if arrow else []
    if lk.vector:
        opts.append(f"double, double distance={_n(VECTOR_GAP)}cm")
    if lk.color:
        opts.append(f"draw={ink_tikz(lk.color, mono)}")
    if lk.dash != "solid":
        opts.append(lk.dash)
    opt = f"[{', '.join(opts)}]" if opts else ""
    out = rf"\draw{opt} " + (_hopped(path, hops, s) if hops else " -- ".join(_p(p) for p in path)) + ";\n"
    if lk.wires:
        # Bus slash: a short stroke across the line where its count is printed.
        from .check import point_along
        (x, y), (ux, uy) = point_along(path, lk.label_at)
        k = SLASH_HALF / s / math.sqrt(2)
        dx, dy = (ux - uy) * k, (uy + ux) * k
        ink = f"[draw={ink_tikz(lk.color, mono)}]" if lk.color else ""
        out += rf"\draw{ink} {_p((x - dx, y - dy))} -- {_p((x + dx, y + dy))};" "\n"
    return out


def _fill_tex(value: str, mono: bool) -> str:
    color = block_fill(value, mono)
    return "none" if color == "none" else _rgb(color)


def _block(b: Block, s: float, prof: Profile, mono: bool) -> str:
    fill = _fill_tex(b.fill, mono) if b.fill is not None else "white"
    edge = ", draw=none" if b.border == "none" else f", draw={ink_tikz(b.border, mono)}" if b.border else ""
    stroke = f"[{edge[2:]}]" if edge else ""
    if b.type in CIRCLE_TYPES:
        c, r = _p(b.at), f"{_n(SUM_R)}cm"
        out = rf"\draw[fill={fill}{edge}] {c} circle ({r});" "\n"
        if b.type == "mul":
            k = SUM_R * CROSS * math.cos(math.pi / 4)
            out += (rf"\draw{stroke} {c} ++(-{_n(k)}cm,-{_n(k)}cm) -- ++({_n(2 * k)}cm,{_n(2 * k)}cm) "
                    rf"{c} ++(-{_n(k)}cm,{_n(k)}cm) -- ++({_n(2 * k)}cm,-{_n(2 * k)}cm);" "\n")
        elif b.type == "div":
            bar, (dd, dr) = SUM_R * DIV_BAR, DIV_DOT
            dots = f"[fill={ink_tikz(b.border, mono)}]" if b.border else ""
            out += (rf"\draw{stroke} {c} ++(-{_n(bar)}cm,0) -- ++({_n(2 * bar)}cm,0);" "\n"
                    rf"\fill{dots} {c} ++(0,{_n(SUM_R * dd)}cm) circle ({_n(SUM_R * dr)}cm) "
                    rf"{c} ++(0,-{_n(SUM_R * dd)}cm) circle ({_n(SUM_R * dr)}cm);" "\n")
        return out
    if b.type == "switch":
        return _switch(b, s, prof, mono)
    if b.shape:
        return _shaped(b, s, fill, edge)
    x0, y0, x1, y1 = b.rect()
    from ..geometry import Scale
    corners, shadow, inset = _box_decoration(b.rect(), b, Scale(s, s))
    rect = f"{_p((x0, y0))} rectangle {_p((x1, y1))}"
    if b.type == "tag":
        fill, border, _ = TAG_STYLE[b.style]
        fill = b.fill or fill
        border = b.border or border
        fill_tex = _fill_tex(fill, mono)
        draw = "none" if border == "none" else ink_tikz(border, mono)
        return (rf"\filldraw[{corners}fill={fill_tex}, draw={draw}, "
                rf"line width={_n(b.border_width or prof.line_pt * TAG_FRAME)}pt] {rect};" "\n") + inset
    if b.type == "compare":
        return rf"\draw[fill={fill}{edge}] {_triangle(b)};" "\n"
    if b.border_width is not None:
        edge += f", line width={_n(b.border_width)}pt"
    deck = ""
    for k in range(b.stack - 1, 0, -1):   # the layers behind, farthest first
        dx, dy = b.stack_offset[0] * k / s, b.stack_offset[1] * k / s
        box = (x0 + dx, y0 + dy, x1 + dx, y1 + dy)
        _, layer_shadow, _ = _box_decoration(box, b, Scale(s, s))
        deck += layer_shadow + rf"\draw[{corners}fill={fill}{edge}] {_p(box[:2])} rectangle {_p(box[2:])};" "\n"
    # one layer casts its shadow under the lines (_shadow); a stack's front layer casts it on the layers behind
    front = shadow if b.stack > 1 else ""
    out = deck + front + rf"\draw[{corners}fill={fill}{edge}] {rect};" "\n" + inset
    if b.type == "limiter":
        (cx, cy), (w, h) = b.at, b.size
        ax, ay = w * LIMIT_AXES, h * LIMIT_AXES
        thin = f"line width={_n(prof.line_pt * 0.5)}pt"
        if b.border == "none":
            edge = stroke = ""          # without a frame the curve keeps the default ink
        out += (rf"\draw[{thin}{edge}] {_p((cx - ax, cy))} -- {_p((cx + ax, cy))} "
                rf"{_p((cx, cy - ay))} -- {_p((cx, cy + ay))};" "\n")
        kx, ky = w * LIMIT_KNEE[0], h * LIMIT_KNEE[1]
        fx = w * LIMIT_FLAT
        out += (rf"\draw{stroke} {_p((cx - fx, cy - ky))} -- {_p((cx - kx, cy - ky))} -- "
                rf"{_p((cx + kx, cy + ky))} -- {_p((cx + fx, cy + ky))};" "\n")
    if b.icon:
        ink = ink_tikz("black" if b.border == "none" else (b.border or "black"), mono)
        out += glyph_tikz({"kind": b.icon, "from": [x0, y0], "to": [x1, y1]}, f"color={ink}",
                          b.icon_color, mono)
    return out


def _shaped(b: Block, s: float, fill: str, edge: str) -> str:
    """A logic gate or multiplexer (control.shapes): its outline (its shadow: _shadow)."""
    from .shapes import tikz as shape_tikz
    if b.border_width is not None:
        edge += f", line width={_n(b.border_width)}pt"
    path, rings = shape_tikz(b)
    return "".join(rf"\draw[fill={fill}{edge}] {p};" "\n" for p in (path, *rings))


def _triangle(b: Block, dx: float = 0.0, dy: float = 0.0) -> str:
    (cx, cy), (w, h) = b.at, b.size
    if b.point in ("n", "s"):
        k = 1 if b.point == "n" else -1
        flat, tip = cy - k * h / 2, cy + k * h / 2
        return (f"{_p((cx - w / 2 + dx, flat + dy))} -- {_p((cx + w / 2 + dx, flat + dy))} -- "
                f"{_p((cx + dx, tip + dy))} -- cycle")
    k = 1 if b.point == "e" else -1
    flat, tip = cx - k * w / 2, cx + k * w / 2
    return (f"{_p((flat + dx, cy - h / 2 + dy))} -- {_p((flat + dx, cy + h / 2 + dy))} -- "
            f"{_p((tip + dx, cy + dy))} -- cycle")


def _shadow(b: Block, s: float) -> str:
    """The raised shadow of a box, a tag, a comparator's triangle or a gate's outline, each cast
    by its own outline; drawn before the lines (body).  A stack keeps its shadows with its layers."""
    if not b.shadow or b.type in CIRCLE_TYPES or b.type == "switch" or b.stack > 1:
        return ""
    from ..geometry import BOX_SHADOW_LAYERS, Scale
    if b.shape:
        from .shapes import tikz as shape_tikz
        out = ""
        for off, gray in BOX_SHADOW_LAYERS:
            path, rings = shape_tikz(b, off / s, -off / s)
            out += "".join(rf"\fill[black!{_n((1 - gray) * 100)}] {p};" "\n" for p in (path, *rings))
        return out
    if b.type == "compare":
        return "".join(rf"\fill[black!{_n((1 - gray) * 100)}] {_triangle(b, off / s, -off / s)};" "\n"
                       for off, gray in BOX_SHADOW_LAYERS)
    return _box_decoration(b.rect(), b, Scale(s, s))[1]


def _switch(b: Block, s: float, prof: Profile, mono: bool) -> str:
    fill = _fill_tex(b.fill, mono) if b.fill is not None else "white"
    edge = f", draw={ink_tikz(b.border, mono)}" if b.border else ""
    stroke = f"[{edge[2:]}]" if edge else ""
    on = b.throws[b.on]
    d = math.dist(b.at, on)
    k = CONTACT_R / s / d
    a = (b.at[0] + (on[0] - b.at[0]) * k, b.at[1] + (on[1] - b.at[1]) * k)
    z = (on[0] - (on[0] - b.at[0]) * k, on[1] - (on[1] - b.at[1]) * k)
    out = rf"\draw{stroke} {_p(a)} -- {_p(z)};" "\n"
    if b.toggle:
        angles = [math.degrees(math.atan2(q[1] - b.at[1], q[0] - b.at[0]))
                  for q in b.throws.values()]
        a0, a1 = angles[0], angles[1]
        if a1 - a0 > 180:
            a1 -= 360
        elif a0 - a1 > 180:
            a1 += 360
        r = TOGGLE_FRAC * min(math.dist(b.at, q) for q in b.throws.values()) * s
        col = ink_tikz(b.color or "red", mono)
        tip = rf"Stealth[length={_n(LINE_HEAD * 0.8)}cm]"
        out += (rf"\draw[{{{tip}}}-{{{tip}}}, draw={col}, line width={_n(prof.line_pt * 0.8)}pt] "
                rf"{_p(b.at)} ++({_n(a0)}:{_n(r)}cm) arc[start angle={_n(a0)}, "
                rf"end angle={_n(a1)}, radius={_n(r)}cm];" "\n")
    for p in [b.at, *b.throws.values()]:
        out += rf"\draw[fill={fill}{edge}] {_p(p)} circle ({_n(CONTACT_R)}cm);" "\n"
    return out


def _grid(rep: Report) -> str:
    """Light 0.1-unit grid, numbered every 0.5: an editing aid only."""
    g = rep.geometry
    pts = [p for path in g.paths if path for p in path]
    pts += [(bx.x0 / g.s, bx.y0 / g.s) for bx in g.bodies.values()]
    pts += [(bx.x1 / g.s, bx.y1 / g.s) for bx in g.bodies.values()]
    if not pts:
        return ""
    x0 = math.floor(min(p[0] for p in pts) * 2) / 2 - 0.5
    x1 = math.ceil(max(p[0] for p in pts) * 2) / 2 + 0.5
    y0 = math.floor(min(p[1] for p in pts) * 2) / 2 - 0.5
    y1 = math.ceil(max(p[1] for p in pts) * 2) / 2 + 0.5
    rect = f"({_n(x0)},{_n(y0)}) grid ({_n(x1)},{_n(y1)})"
    lines = ["% ---- coordinate grid (editing aid) ----",
             rf"\draw[black!8, line width=0.2pt, step=0.1] {rect};",
             rf"\draw[black!25, line width=0.3pt, step=0.5] {rect};"]
    for i in range(round((x1 - x0) * 2) + 1):
        x = x0 + i / 2
        lines.append(rf"\node[black!55, font=\tiny, below] at ({_n(x)},{_n(y0)}) {{{_n(x)}}};")
    for i in range(round((y1 - y0) * 2) + 1):
        y = y0 + i / 2
        lines.append(rf"\node[black!55, font=\tiny, left] at ({_n(x0)},{_n(y)}) {{{_n(y)}}};")
    return "\n".join(lines) + "\n"
