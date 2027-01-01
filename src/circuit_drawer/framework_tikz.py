"""Native vector marks for a checked research framework. Input units are page points."""
from __future__ import annotations

import math

from .emit import preamble
from .geometry import BOX_SHADOW_LAYERS
from .profiles import get_profile
from .research_framework import BAR_LABEL, COLORS, INSET_PAD, SYSTEM_ICONS, Diagram, Node

# Caller may use a different paper profile. The actual PDF is measured after scaling.
HEADER_EM = 1.65
INSET = 3
# Curves keep distinct strokes without colour. A bell is a schematic, not data.
DASH = ("solid", "dashed", "dotted", "dash dot", "densely dashed",
        "densely dotted", "loosely dashed", "loosely dotted")


def _xy(x, y):
    return f"({x:.4f},{y:.4f})"


def _line(points):
    return " -- ".join(_xy(*p) for p in points)


def _stroke(color, index, points, mono):
    style = DASH[index] if mono else "solid"
    return rf"\draw[fw{color},{style},line width=1.05pt] {_line(points)};"


def _link(edge, mono):
    if "sample" in edge:
        return _stroke(edge["color"], edge["sample"], edge["points"], mono)
    width = edge["width"]
    tip = f"{{Latex[length={3.2+1.45*width:.2f}pt,width={2.7+1.35*width:.2f}pt]}}"
    head = {"end": "-"+tip, "both": tip+"-"+tip, "none": "-"}[edge["head"]]
    style = "dashed," if edge["dashed"] else ""
    return (rf"\draw[{style}draw=fw{edge['color']},line width={width:.3f}pt,{head}] "
            + _line(edge["points"])+";")


def _plot(node, mono):
    x, y, w, h = node.box
    baseline = y+h
    cutoff = node.data.get("threshold")
    if cutoff is not None:
        a = x+w*cutoff
        yield (rf"\fill[fwgray!10] {_xy(a,y)} rectangle {_xy(x+w,baseline)};"
               rf"\draw[fwgray,densely dashed,line width=.45pt] {_xy(a,y)} -- {_xy(a,baseline)};")
    for i, series in enumerate(node.data["series"]):
        if "bell" in series:
            mean, sd, height = series["bell"]
            points = [(j/100, height*math.exp(-.5*((j/100-mean)/sd)**2)) for j in range(101)]
        else:
            points = series["points"]
        pts = [(x+w*u, baseline-h*v) for u, v in points]
        yield _stroke(series["color"], i, pts, mono)
    axis = baseline-h*node.data.get("zero", 0)
    if "zero" in node.data:
        yield rf"\draw[fwink,line width=.48pt] {_xy(x,y)} -- {_xy(x,baseline)};"
    yield (rf"\draw[fwink,line width=.48pt,-{{Latex[length=3pt,width=2.4pt]}}] "
           rf"{_xy(x,axis)} -- {_xy(x+w,axis)};")


# Small path marks, not raster assets or an extra icon font. Local grid is 12 by 12.
_ICONS = {
    "coins": r"""\draw (4.6,2.7) ellipse (3.9 and 1.6);
\draw (.7,2.7) -- (.7,8.3) .. controls (1.1,10.3) and (8.1,10.3) .. (8.5,8.3) -- (8.5,2.7);
\draw (.7,5.5) .. controls (1.1,7.5) and (8.1,7.5) .. (8.5,5.5);
\draw[fill=white] (8,7.7) circle (3.55);
\draw (9.1,6.3) -- (7.4,6.3) .. controls (6.2,6.3) and (6.2,7.7) .. (7.4,7.7)
 -- (8.6,7.7) .. controls (9.8,7.7) and (9.8,9.1) .. (8.6,9.1) -- (6.9,9.1);
\draw (8,5.6) -- (8,9.8);""",
    "shield": r"""\path[draw,fill=.] (6,.4) -- (11,2.3) .. controls (11,8) and (9,10) ..
(6,11.5) .. controls (3,10) and (1,8) .. (1,2.3) -- cycle;
\draw[white,line width=1pt] (3.4,5.7) -- (5.3,7.6) -- (8.9,4);""",
    "leaf": r"""\fill (2,9.7) .. controls (-1,3) and (6,2) .. (11,.7)
.. controls (11,8) and (7,11) .. cycle;
\draw[white] (2.1,9.7) -- (8.3,4);
\draw (1,11) -- (3.7,8.4);""",
    "solar_outline": r"""\draw (2,2)--(10,2)--(11.5,8.3)--(.5,8.3)--cycle;
\draw (1.25,5.15)--(10.75,5.15) (4.67,2)--(4.17,8.3) (7.33,2)--(7.83,8.3)
 (6,8.3)--(6,10.5) (3.8,10.5)--(8.2,10.5);""",
    "solar": r"""\fill[fwgold] (3.1,3) circle (1.7);
\draw[fwgold,line width=.55pt] (3.1,.1)--(3.1,.7) (.2,3)--(.8,3) (1,1)--(1.5,1.5)
 (5.2,1)--(4.7,1.5) (5.5,3)--(6,3) (1,5)--(1.5,4.5);
\draw[fill=white] (3.6,4.5)--(10.5,4.5)--(11.7,9.2)--(2.3,9.2)--cycle;
\draw (3,6.85)--(11,6.85) (5.9,4.5)--(5.4,9.2) (8.2,4.5)--(8.7,9.2)
(7,9.2)--(7,11.1) (5,11.1)--(9,11.1);""",
}


def _shadow(box, style, scale=1):
    """Reuse the drawing engine's two opaque shadow layers, in TeX points."""
    x, y, w, h = box
    for offset, gray in BOX_SHADOW_LAYERS:
        d = scale*offset*72.27/2.54
        yield (rf"\fill[black!{round(100*(1-gray))},{style}] "
               rf"{_xy(x+d,y+d)} rectangle {_xy(x+w+d,y+h+d)};")


def _raised(box, color, tint):
    x, y, w, h = box
    style = f"rounded corners={min(2.6,w/4,h/4):.2f}pt"
    yield from _shadow(box, style)
    # Narrow bottom lip and top highlight. All paths stay vector in SVG and PDF.
    yield rf"\fill[{color}!{tint+16},{style}] {_xy(x,y)} rectangle {_xy(x+w,y+h)};"
    yield rf"\fill[{color}!{tint},{style}] {_xy(x,y)} rectangle {_xy(x+w,y+h-.95)};"
    yield rf"\draw[white,line width=.6pt] {_xy(x+2,y+.8)} -- {_xy(x+w-2,y+.8)};"
    yield rf"\draw[{color}!67,line width=.55pt,{style}] {_xy(x,y)} rectangle {_xy(x+w,y+h)};"


def _shapes(node: Node, mono: bool):
    x, y, w, h = node.box
    kind, c = node.kind, "fw"+node.color
    a, b = _xy(x, y), _xy(x+w, y+h)
    light = node.data.get("light", False)
    if kind == "lane" and light:
        yield (rf"\draw[fwgray!72,dash pattern=on 4pt off 2pt,line width=.5pt,"
               rf"rounded corners=1.5pt] {a} rectangle {b};")
    elif kind == "tile" and light:
        style = "rounded corners=1.8pt"
        yield from _shadow(node.box, style, scale=.7)
        yield (rf"\path[draw={c}!85,fill={c}!8,{style},line width=.55pt] "
               rf"{a} rectangle {b};")
    elif kind == "lane":
        yield (rf"\path[draw={c}!68,dash pattern=on 4pt off 2pt,line width=.55pt,"
               rf"fill={c}!2,rounded corners=3pt] {a} rectangle {b};")
    elif kind == "heading":
        yield from _raised(node.box, c, 20)
    elif kind == "tile" or (kind == "block" and node.data.get("shadow")):
        yield from _raised(node.box, c, 11)
    elif kind == "bar":
        run = (w-BAR_LABEL)*node.data["value"]/node.data["max"]
        t = min(7, h*.6)
        y0 = y+(h-t)/2
        if run > 0:
            yield rf"\fill[{c}] {_xy(x,y0)} rectangle {_xy(x+run,y0+t)};"
    elif kind in ("band", "panel", "block"):
        is_group = kind != "block"
        radius = min(w/4, h/4, 7 if is_group else 3.2)
        border = "63" if is_group else "34"
        weight = ".78" if is_group else ".48"
        tint = "3" if is_group else "6"
        style = f"rounded corners={radius:.2f}pt"
        if node.data.get("shadow"):
            style = "rounded corners=3pt"
            yield from _shadow(node.box, style)
        elif is_group:
            yield rf"\fill[fwink!10,{style}] {_xy(x+.65,y+1.3)} rectangle {_xy(x+w+.65,y+h+1.3)};"
        yield (rf"\path[draw={c}!{border},line width={weight}pt,fill={c}!{tint},{style}] "
               rf"{a} rectangle {b};")
        if kind == "band":
            r, s = _xy(x+4, y-1.2), _xy(x+w-4, y+HEADER_EM*node.size-1.2)
            yield rf"\fill[fwink!18,rounded corners=3pt,yshift=-1.25pt] {r} rectangle {s};"
            yield rf"\fill[{c},rounded corners=3pt] {r} rectangle {s};"
    elif kind == "triangle":
        points = [(x+w/2, y), (x, y+h), (x+w, y+h)]
        path = _line(points)+" -- cycle;"
        yield rf"\fill[fwink!15,rounded corners=2pt,xshift=1pt,yshift=-1.6pt] {path}"
        yield rf"\path[fill={c}!12,draw=white,line width=.85pt,rounded corners=2pt] {path}"
    elif kind == "dot":
        yield rf"\fill[{c}] {_xy(x+w/2,y+w/2)} circle[radius={w/2:.3f}pt];"
    elif kind in ("sum", "product"):
        u, v, r = x+w/2, y+w/2, w/2
        yield rf"\draw[{c},fill=white,line width=.75pt] {_xy(u,v)} circle[radius={r:.3f}pt];"
        p = r if kind == "sum" else 0
        q = 0 if p else r/math.sqrt(2)
        yield (rf"\draw[{c},line width=.7pt] {_xy(u-p-q,v-q)} -- {_xy(u+p+q,v+q)} "
               rf"{_xy(u-q,v+p+q)} -- {_xy(u+q,v-p-q)};")
    elif kind == "plot":
        yield from _plot(node, mono)
    elif kind == "icon" and node.data["icon"] in SYSTEM_ICONS:
        from .glyphs import tikz as glyph_tikz
        # Library marks use an upward y-axis, the page uses a downward one.
        yield rf"\begin{{scope}}[shift={{{_xy(x,y+h)}}},yscale=-1,line width=.75pt]"
        yield glyph_tikz({"kind": node.data["icon"], "from": [0, 0], "to": [w, h]}, "color="+c)
        yield r"\end{scope}"
    elif kind == "icon":
        unit = min(w, h)/12
        origin = _xy(x+w/2-unit*6, y+h/2-unit*6)
        icon = node.data["icon"]
        if light and icon == "solar":
            icon = "solar_outline"
        yield (rf"\begin{{scope}}[shift={{{origin}}},scale={unit:.5f},{c},line width=.75pt]"
               + "\n" + _ICONS[icon] + "\n" + r"\end{scope}")


def _label(node, index):
    x, y, w, h = node.box
    cx, cy = x+w/2, y+h/2
    color = "fw"+node.color
    bold = node.data.get("bold", False)
    pt = node.size
    if node.kind == "heading":
        w -= 4
        h -= 2
        color = "fwink"
    elif node.kind == "bar":
        cx, w = x+w-BAR_LABEL/2, BAR_LABEL
        bold = True
    elif node.kind in ("band", "panel"):
        h = pt*HEADER_EM
        cy = y+h/2-(1.2 if node.kind == "band" else 0)
        w -= 2*INSET
        bold = True
        if node.kind == "band":
            w -= 8
            color = "white"
    elif node.kind == "block":
        w -= 2*INSET
        h -= 2
        if not bold:
            color = "fwink"
    body = r"\\".join(node.lines)
    font = rf"\normalfont\fontsize{{{pt:.3f}}}{{{pt*1.12:.3f}}}\selectfont" + (r"\bfseries" if bold else "")
    # The box measured in the TeX log is the very box that lands on the page.
    margin = ""
    if node.data.get("inset"):
        # Keep the same left inset for short and long captions.
        cx = x
        margin = f"fill=white,inner xsep={INSET_PAD}pt,anchor=west,"
    return (rf"\node[inner sep=0pt,{margin}outer sep=0pt,text={color}] at {_xy(cx,cy)} {{%"
            "\n" rf"\sbox{{\fwbox}}{{{font}\shortstack[c]{{{body}}}}}%"
            "\n" rf"\typeout{{FW:{index}:\the\wd\fwbox:\the\dimexpr\ht\fwbox+\dp\fwbox\relax}}%"
            "\n" r"\usebox{\fwbox}};",
            (node.name, w, h, cx, cy))


def tex(diagram: Diagram, profile, mono=False):
    from .geometry import has_wide

    cjk = any(has_wide(s) for n in diagram.nodes for s in n.lines)
    prof = get_profile(profile)
    head = preamble(prof, cjk).replace(r"\begin{document}",
                                      "\\usepackage{amssymb}\n\\usetikzlibrary{arrows.meta}\n\\begin{document}")
    out = [head.rstrip()+"%", r"\newsavebox{\fwbox}%"]
    for name, value in COLORS.items():
        if mono:
            value = "161616" if name == "ink" else "393939"
        out.append(rf"\definecolor{{fw{name}}}{{HTML}}{{{value}}}%")
    width, height = diagram.size
    out += [rf"\resizebox{{\dimexpr {prof.width_cm:.5f}cm-2pt\relax}}{{!}}{{%",
            r"\begin{tikzpicture}[x=1pt,y=-1pt,line join=round,line cap=round]",
            rf"\path[use as bounding box] (0,0) rectangle {_xy(width,height)};"]
    limits = []
    labels = []
    for n in diagram.nodes:
        out.extend(_shapes(n, mono))
        if any(n.lines):
            label, limit = _label(n, len(limits))
            labels.append(label)
            limits.append(limit)
    out.extend(_link(edge, mono) for edge in diagram.links)
    out += labels
    out.append(r"\end{tikzpicture}}")
    if cjk:
        out.append(r"\end{CJK}")
    out.append(r"\end{document}")
    return "\n".join(out)+"\n", limits
