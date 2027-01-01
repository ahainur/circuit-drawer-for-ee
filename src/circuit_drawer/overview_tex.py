"""TeX of an overview page: the drawings, framed waveforms, captions and the small table (overview_figure)."""
from __future__ import annotations

from dataclasses import dataclass

from .overview_figure import CAPTION_PT, NAME_PT, PT_CM, Plan

INK = "#1F2933"


@dataclass(frozen=True)
class Colors:
    ink: str                                # text, rules, and a curve alone on its axis
    phases: tuple[tuple[str, str], ...]     # (line, text) of each parallel phase; () without a preset

    def phase(self, index) -> tuple[str, str] | None:
        return self.phases[index % len(self.phases)] if index is not None and self.phases else None


def colors(raw: dict, mono: bool) -> Colors:
    """The phases of the figure's own preset, the default preset's without one."""
    from .style_presets import DEFAULT, PRESETS, of
    if mono:
        return Colors("#1A1A1A", ())
    preset = of(raw) or PRESETS[DEFAULT]
    from .figure_family import legible
    return Colors(legible(preset.ink, 7) if preset.table else INK, tuple((preset.line(i), preset.tone(i).text) for i in range(6)))


def hexed(color: str) -> str:
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    return rf"{{rgb,255:red,{r};green,{g};blue,{b}}}"


class Page:
    """Drawing commands in page centimetres, y counted down from the top edge."""

    def __init__(self, plan: Plan, look: Colors, line_pt: float):
        self.plan, self.look, self.line = plan, look, line_pt
        self.out: list[str] = []

    def at(self, x: float, y: float) -> str:
        return f"({x:.4f},{self.plan.height - y:.4f})"

    def text(self, x, y, text, *, pt=CAPTION_PT, anchor="center"):
        self.out.append(rf"\node[inner sep=0pt,anchor={anchor},text={hexed(self.look.ink)},"
                        rf"font=\fontsize{{{pt:g}}}{{{pt * 1.2:g}}}\selectfont] at {self.at(x, y)} {{{text}}};")

    def name(self, x, y, text, *, upright=False):
        """A caption, or the name of a zone running up its edge, in the lettering of the page."""
        from . import drawing_style as ds
        page = self.plan.finish or {}
        page = page if upright or page.get("title") != "side" else {}         # the picture's lettering is that of its zones' names
        pt = NAME_PT if upright else CAPTION_PT
        color = page.get("title_color") or self.look.ink
        self.out.append(rf"\node[inner sep=0pt,{'rotate=90,' if upright else ''}text={hexed(color)},font=\fontsize{{{pt:g}}}{{{pt * 1.2:g}}}\selectfont] "
                        rf"at {self.at(x, y)} {{{ds.lettered(text, page.get('title_style') or 'normal')}}};")

    def zones(self):
        """The grounds and edges that divide the page, behind everything."""
        from . import drawing_style as ds
        page = self.plan.finish or {}
        corner = f"rounded corners={page['corner_mm']:g}mm," if self.plan.zones and page["corner_mm"] else ""
        for n, z in enumerate(self.plan.zones):
            area = lambda off=0.0: f"{self.at(z.x0 + off, z.y0 + off)} rectangle {self.at(z.x1 + off, z.y1 + off)}"
            if page["shadow"]:
                self.out += [rf"\fill[{corner}black!{grey}] {area(off)};" for off, grey in ((.07, 10), (.045, 18))]
            if page["fill"] or page["shadow"]:
                self.out.append(rf"\fill[{corner}fill={hexed(page['fill'][n % len(page['fill'])] if page['fill'] else '#ffffff')}] {area()};")
            if page["border"]:
                self.out.append(rf"\draw[{corner}draw={hexed(page['border'])},line width={page['border_pt']:g}pt,{ds.dash(page['dash'], page['border_pt'])}] {area()};")

    def rule(self, x0, x1, y, wide):
        self.out.append(rf"\draw[draw={hexed(self.look.ink)},line width={wide:g}pt] {self.at(x0, y)} -- {self.at(x1, y)};")

    def table(self):
        form, x, y = self.plan.table
        values, pt = self.plan.values, self.plan.pt
        line = pt * PT_CM * 1.42
        each = values.widths(form, pt)
        # words sit on a common line whatever is raised or lowered in them
        base = lambda n: y + .05 + line * (n + .72)
        if form == "flat":
            whole = sum(w for w, _ in each)
            left = x
            for (symbol, value), (w, _) in zip(values.rows, each):
                self.text(left + w / 2, base(0), symbol, pt=pt, anchor="base")
                self.text(left + w / 2, base(1) + .05, value, pt=pt, anchor="base")
                left += w
            for at, wide in ((y, .8), (y + line + .06, .4), (y + 2 * line + .14, .8)):
                self.rule(x, x + whole, at, wide)
            return
        for block, (a, b) in zip(values.blocks(form, pt), each):
            w = a + b + .3
            for n, (symbol, value) in enumerate(block):
                self.text(x, base(n), symbol, pt=pt, anchor="base west")
                self.text(x + w, base(n), value, pt=pt, anchor="base east")
            tall = max(map(len, values.blocks(form, pt))) * line + .1
            self.rule(x, x + w, y, .8)
            self.rule(x, x + w, y + tall, .8)
            x += w + .45


def page(plan: Plan, raw: dict, boxes: dict[int, str], line_pt: float, mono: bool) -> str:
    from .overview_waves import tex
    look = colors(raw, mono)
    p = Page(plan, look, line_pt)
    p.zones()
    for piece, cx, cy, _ in plan.pieces:
        box = boxes[piece.panels[0]]
        p.out.append(rf"\node[inner sep=0pt,outer sep=0pt] at {p.at(cx, cy)} "
                     rf"{{\scalebox{{\csname CDfit{box[1:]}\endcsname}}{{\usebox{{{box}}}}}}};")
    for wave, x, y, width, row, left in plan.waves:
        p.out.append(rf"\begin{{scope}}[shift={{{p.at(x, y)}}},font=\fontsize{{{plan.pt:g}}}{{{plan.pt * 1.2:g}}}\selectfont,text={hexed(look.ink)}]")
        p.out.append(tex(wave, width, row, left, plan.pt, line_pt, plan.colors[wave.index], look.ink))
        p.out.append(r"\end{scope}")
    for x, y, text in plan.captions:
        p.name(x, y, text)
    for x, y, text in plan.names:
        p.name(x, y, text, upright=True)
    if plan.table:
        p.table()
    shade = .08 if plan.zones and (plan.finish or {}).get("shadow") else 0
    return ("\\begin{tikzpicture}[x=1cm,y=1cm,cute inductors,european resistors,american voltages]\n"
            rf"\path[use as bounding box] (0,{-shade:g}) rectangle ({plan.width + shade:.4f},{plan.height + .1:.4f});" "\n"
            + "\n".join(p.out) + "\n\\end{tikzpicture}")
