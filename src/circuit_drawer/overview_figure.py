"""One dense overview of a project, set the way papers set theirs (自动总览图).

A composition with ``preset: "overview"`` is typeset here: (a) the main circuit with its controller in one drawing, the
measured signals running from the circuit to the blocks that use them, (b), (c) ... the simulated waveforms in framed axes
with common edges, and one small table with the values.  No cards, bars, icons or block arrows: the drawing itself is the page.

Where the drawing comes from, in this order:

1. ``overview.arrangement``, the table of ``draw_in_style`` (figure system, content.arrangement): a model placed the blocks,
2. the program's own combined drawing (``overview_auto``, ``joint_sheet``),
3. circuit and controller under each other as (a) and (b), where neither can be drawn; the page says why.

Nothing is stored but the panels, their titles and the author's choices (``overview``): positions are worked out from the
measured size of every part whenever the figure is drawn, and the texts are read from the project (``overview_content``).  A
page that cannot keep its lettering readable is refused with what to change, never shrunk until it cannot be read.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import copy
import json
import math
from pathlib import Path
import re

from .geometry import Box
from .overview_content import Content, Fact, read

PROFILE = "ieee-double"
HEIGHT_CM = 22.0         # a full IEEE page is 24.1 cm of text; the rest is for the caption
FONT_PT = 8.0
CAPTION_PT = 7.5
NAME_PT = 9.0            # the names of zones along the left edge
READABLE = 0.75          # smallest printed scale of a drawing: 8 pt lettering stays 6 pt
STEP = .025
MAX_WAVES = 8
WAVES_PER_ROW = 4
PT_CM = 2.54 / 72.27
CAPTION_CM = .5          # one line under a drawing
GAP_CM = .35             # between two columns
ROW_CM = (1.05, 2.3)     # height of one waveform axis
WAVE_CM = (4.6, 6.2)     # narrowest column of waveforms, and the width that costs nothing
OPTION_KEYS = {"input_icon", "load_icon", "hide", "input", "load", "language", "arrangement", "table"}
# *_icon and hide "signals" are from the first version of the page, which had cards; saved projects may still carry them
HIDEABLE = ("input", "load", "switches", "inductors", "transformer", "capacitors", "protection", "signals")
SENSE = "#6B7683"        # measured signals that belong to no phase


class OverviewError(ValueError):
    pass


def validate_options(comp: dict) -> None:
    """The composition's own checks: which panels an overview takes and what the author may set."""
    options = comp.get("overview", {})
    if not isinstance(options, dict) or set(options) - OPTION_KEYS:
        raise ValueError("overview may contain " + ", ".join(sorted(OPTION_KEYS)))
    from .glyphs import KINDS
    for key in ("input_icon", "load_icon"):
        if key in options and options[key] not in KINDS:
            raise ValueError(f"overview.{key} must be one of " + ", ".join(KINDS))
    for key in ("input", "load"):
        if key in options and not isinstance(options[key], str):
            raise ValueError(f"overview.{key} must be an element id")
    if options.get("language", "zh") not in ("zh", "en"):
        raise ValueError("overview.language must be zh or en")
    if "arrangement" in options and not isinstance(options["arrangement"], dict):
        raise ValueError("overview.arrangement must be the table draw_in_style takes as content.arrangement")
    if not isinstance(options.get("table", True), bool):
        raise ValueError("overview.table must be true or false")
    hide = options.get("hide", [])
    if not isinstance(hide, list) or any(h not in HIDEABLE for h in hide):
        raise ValueError("overview.hide may list " + ", ".join(HIDEABLE))
    kinds = [p.get("kind") for p in comp["subfigures"]]
    if set(kinds) - {"circuit", "control", "waveform"}:
        raise ValueError("an overview takes circuit, control and waveform subfigures")
    if kinds.count("circuit") != 1 or kinds.count("control") > 1 or kinds.count("waveform") > MAX_WAVES or len(kinds) < 2:
        raise ValueError(f"an overview needs one circuit and at least one of: a control subfigure, 1..{MAX_WAVES} waveforms")
    if any(p.get("source") for p in comp["subfigures"] if p["kind"] == "circuit"):
        raise ValueError("the overview's circuit is the project itself")


# ---- texts -------------------------------------------------------------------------------------
def width_of(text: str, pt: float = CAPTION_PT, bold: bool = False) -> float:
    from .geometry import text_size
    text = text.replace(r"$\rightarrow$", "xx").replace(r"$\mu$", "u").replace(r"$\Omega$", "O").replace("--", "-")
    return text_size(text, pt, "bold" if bold else "normal")[0]


def wrap(text: str, room: float, pt: float = CAPTION_PT, lines: int = 2) -> list[str]:
    """A caption on at most ``lines`` lines, broken at a space or between Chinese characters."""
    text = " ".join(text.split())
    if width_of(text, pt) <= room:
        return [text]
    tokens = re.findall(r"[　-鿿＀-￯]|(?:\$[^$]*\$|[^\s　-鿿＀-￯$])+\s*", text)
    out, line = [], ""
    for token in tokens:
        if line and width_of((line + token).strip(), pt) > room:
            out.append(line.strip())
            line = ""
        line += token
    out.append(line.strip())
    if len(out) > lines or any(width_of(t, pt) > room for t in out):
        raise OverviewError(f"标题“{text}”在 {room:.1f} cm 宽的地方排不下，请写短一些")
    # no single word on the last line: the lines are made about equally long
    parts = [("".join(tokens[:k]).strip(), "".join(tokens[k:]).strip()) for k in range(1, len(tokens))] if len(out) == 2 else []
    even = min((p for p in parts if all(p) and width_of(p[0], pt) <= room and width_of(p[1], pt) <= room),
               key=lambda p: abs(width_of(p[0], pt) - width_of(p[1], pt)), default=out)
    return list(even)


def _letter(n: int) -> str:
    return f"({chr(ord('a') + n)}) "


@dataclass
class Values:
    """The small table: a symbol and its value in each row."""
    rows: list[tuple[str, str]]
    facts: list[Fact] = field(default_factory=list)     # what each row was read from

    def listing(self) -> list[dict]:
        return [{"id": f.id, "text": f"{a} = {b}", "from": list(f.source)} for (a, b), f in zip(self.rows, self.facts)]

    def blocks(self, form: str, pt: float) -> list[list[tuple[str, str]]]:
        n = len(self.rows)
        return [self.rows] if form == "tall" else [self.rows[:(n + 1) // 2], self.rows[(n + 1) // 2:]]

    def widths(self, form: str, pt: float) -> list[tuple[float, float]]:
        """(symbols, values) of every block of the tall forms; (column, 0) of the flat one."""
        if form == "flat":
            return [(max(width_of(a, pt), width_of(b, pt)) + .32, 0.0) for a, b in self.rows]
        return [(max(width_of(a, pt) for a, _ in block), max(width_of(b, pt) for _, b in block)) for block in self.blocks(form, pt)]

    def size(self, form: str, pt: float) -> tuple[float, float]:
        line = pt * PT_CM * 1.42
        each = self.widths(form, pt)
        if form == "flat":
            return sum(w for w, _ in each), 2 * line + .1
        return sum(a + b + .3 for a, b in each) + .45 * (len(each) - 1), max(map(len, self.blocks(form, pt))) * line + .1


def values_of(content: Content, raw: dict, says=frozenset()) -> Values:
    """The rows of the table without what the drawing itself ``says``: "dead_time", "guards"."""
    zh = content.lang == "zh"
    upright = any("\\mathrm" in str(e.get("label")) for e in raw.get("elements", []) if isinstance(e, dict))
    symbol = lambda a, b: f"${a}_{{\\mathrm{{{b}}}}}$" if upright else f"${a}_{{{b}}}$"
    labels = {e.get("id"): e.get("label") for e in raw.get("elements", []) if isinstance(e, dict)}

    def named(fact, plain):
        parts = {s.split(".")[2] for s in fact.source if s.startswith("simulation.components.") and s.count(".") > 2}
        parts |= {s.split(".")[1] for s in fact.source if s.startswith("elements.")}
        label = labels.get(next(iter(parts))) if len(parts) == 1 else None
        return label if label and "$" in label else plain
    rows = []
    for fact, plain in ((content.supply, "电源" if zh else "Supply"), (content.load, "负载" if zh else "Load")):
        if fact is not None:
            rows.append((named(fact, plain), fact.lines[-1], fact))
    for fact in content.facts:
        if fact.id == "switches":
            for part in fact.lines[1:]:
                for text in re.split(r"[,，]\s*", part):
                    if m := re.fullmatch(r"(?:dead time|死区)\s*(.+)", text):
                        if "dead_time" not in says:
                            rows.append((symbol("t", "d"), m[1], fact))
                    elif re.search(r"\d", text):
                        rows.append((symbol("f", "s"), text, fact))
            continue
        if fact.id == "transformer":
            ratio = " ".join(line for line in fact.lines if " = " not in line)
            rows.append((named(fact, "变压器" if zh else "Transformer"), re.sub(r"^\D*(?=\d)", "", ratio) or ratio, fact))
        for text in fact.lines:
            if " = " in text:
                rows.append((*text.split(" = ", 1), fact))
    for fact in [] if "guards" in says else content.guards:
        if m := re.match(r"(.+?)\s*(\$[<>]\$.*)", fact.lines[0]):
            rows.append((m[1] + (" 保护" if zh else " trip"), m[2], fact))
        else:
            rows.append(("保护" if zh else "Trip", fact.lines[0], fact))
    # what an author's own note on the sheet says is not said twice
    bare = lambda text: re.sub(r"\\(?:mathrm|text|mathit|rm)(?![A-Za-z])|\\[,;: !]|[${}\s~]", "", text)
    notes = " ".join(bare(str(a.get("text", ""))) for a in raw.get("annotations") or [] if isinstance(a, dict))
    rows = [row for row in rows if re.search(r"\d", row[1]) and
            not re.search(re.escape(bare(f"{row[0]}={row[1]}")) + r"(?![\w.])", notes) and
            not (row[2].id == "transformer" and bare("=" + row[1]) in notes)]
    return Values([row[:2] for row in rows], [row[2] for row in rows])



# ---- the arrangement of the page ------------------------------------------------------------------
@dataclass
class Piece:
    """One drawing at its own size, 8 pt lettering."""
    panels: tuple[int, ...]             # the subfigures it stands for
    w: float
    h: float
    caption: str
    ink: list[Box] = field(default_factory=list)        # from its lower left corner, y up
    tex: str = ""                       # the whole document, or
    table: dict | None = None           # the sheet to typeset
    closed: float = 0.0                 # how much of its white space was taken out
    says: set = field(default_factory=set)              # "dead_time", "guards": values the table need not repeat
    placed: str = "apart"               # how circuit and controller stand: see PLACED


@dataclass
class Plan:
    """Every number the page needs, in centimetres from its top left corner."""
    width: float
    height: float = 0.0
    pt: float = FONT_PT                 # lettering of the waveforms and the table
    pieces: list[tuple[Piece, float, float, float]] = field(default_factory=list)       # centre x, y and printed scale
    panels: dict[int, tuple[float, ...]] = field(default_factory=dict)                  # index -> centre x, y, w, h, scale
    waves: list[tuple] = field(default_factory=list)    # wave, x, y of the top left corner of its first axis, width, row, left
    captions: list[tuple[float, float, str]] = field(default_factory=list)              # centre x, y
    table: tuple[str, float, float] | None = None       # form, x, y of its top left corner
    values: Values | None = None
    placed: str = ""                    # how circuit and controller stand, one of PLACED
    notes: list[str] = field(default_factory=list)      # where the drawing comes from
    cost: float = 0.0
    colors: dict[int, dict[str, str]] = field(default_factory=dict)     # waveform -> {column: colour}
    zones: list[Box] = field(default_factory=list)      # frames that divide the page, y down
    names: list[tuple[float, float, str]] = field(default_factory=list)                 # centre of a zone's name, running upwards
    finish: dict | None = None          # style section "page": how zones and names look; None = the program's own
    letters: dict[int, str] = field(default_factory=dict)       # panel -> the letter under it


@dataclass(frozen=True)
class Form:
    """How the page is divided: what a reference picture that is an overview itself says (style section ``page``)."""
    waves: str | None = None            # right | left | below
    per_row: int | None = None
    control: str | None = None          # below | right
    zones: str | None = None            # groups | each
    title: str = "below"                # below | above | side
    letters: bool = True

    @classmethod
    def of(cls, page: dict) -> Form:
        title = page["title"] if not (page["title"] == "side" and page["zones"] == "each") else "above"
        return cls(page["waves"], page["per_row"], page["control"], page["zones"], title, page["letters"])

    @property
    def pad(self) -> float:
        return .24 if self.zones else 0.0

    @property
    def edge(self) -> float:
        """Room for the names that run up along the left edge."""
        return .5 if self.title == "side" else 0.0

    def letter(self, n: int) -> str:
        return _letter(n) if self.letters else ""

    def eased(self) -> list[tuple[Form, str]]:
        """This form, then with fewer wishes, and what was given up."""
        from dataclasses import replace
        sides = {"right": "右边", "left": "左边", "below": "下面"}
        out = [(self, "")]
        if self.control:
            out.append((replace(self, control=None), f"控制没有放在主电路{sides[self.control]}"))
        if self.waves or self.per_row:
            wish = "波形没有" + (f"放在{sides[self.waves]}" if self.waves else f"排成每行 {self.per_row} 个")
            out.append((replace(self, waves=None, per_row=None), wish))
            if self.control:
                out.append((replace(self, waves=None, per_row=None, control=None), f"{out[1][1]}，{wish}"))
        if self.zones:
            out.append((Form(title=self.title if self.title != "side" else "below", letters=self.letters), "分区框、波形和控制的位置都没有照搬"))
        return out


GROUPS = {"zh": ("主电路和控制", "波形"), "en": ("Power stage and control", "Waveforms")}


def _rim(b: Box) -> list[Box]:
    return [Box(b.x0, b.y0, b.x1, b.y0 + .02), Box(b.x0, b.y1 - .02, b.x1, b.y1), Box(b.x0, b.y0, b.x0 + .02, b.y1), Box(b.x1 - .02, b.y0, b.x1, b.y1)]


@dataclass
class _Group:
    """The drawings side by side or under each other at one scale, with the frames round them and the names at their edge."""
    w: float
    h: float
    at: list[tuple[Piece, float, float]]                # centre of each
    captions: list[tuple[float, float, str]]
    ink: list[Box]                      # y down
    zones: list[Box] = field(default_factory=list)
    names: list[tuple[float, float, str]] = field(default_factory=list)                 # centre of a name running upwards


def _grouped(pieces: list[Piece], scale: float, across: bool, alone: bool = False, form: Form = Form(), lang: str = "zh") -> _Group:
    """``alone``: nothing else is on the page, so the one drawing needs no name: the caption of the figure says it."""
    named = len(pieces) == 1 and (alone or form.title == "side")            # else the name of the zone is that of its one drawing
    captions = [[] if named else wrap(form.letter(n) + p.caption, max(p.w * scale, 5.0)) for n, p in enumerate(pieces)]
    each = [len(c) * CAPTION_CM * .8 + .12 if c else 0.0 for c in captions]
    line, top, apart = CAPTION_CM * .8, form.title == "above", form.pad if form.zones == "each" else 0.0
    at, texts, ink, zones, names = [], [], [], [], []
    pad, x0 = form.pad, form.edge + form.pad
    if across:
        body, most, x = max(p.h for p in pieces) * scale, max(each), x0
        for p, c in zip(pieces, captions):
            middle, high = x + p.w * scale / 2, pad + (most if top else 0)
            at.append((p, middle, high + body / 2))
            texts += [(middle, pad + line * (k + .5) if top else high + body + .12 + line * (k + .5), t) for k, t in enumerate(c)]
            if apart:
                zones.append(Box(x - pad, 0, x + p.w * scale + pad, body + most + 2 * pad))
            x += p.w * scale + (GAP_CM if apart else .5) + 2 * apart
        w, h = x - (GAP_CM if apart else .5) - 2 * apart + pad, body + most + 2 * pad
    else:
        inner, y = max(p.w for p in pieces) * scale, pad
        middle = x0 + inner / 2
        for p, c, more in zip(pieces, captions, each):
            high = y + (more if top else 0)
            at.append((p, middle, high + p.h * scale / 2))
            texts += [(middle, y + line * (k + .5) if top else high + p.h * scale + .12 + line * (k + .5), t) for k, t in enumerate(c)]
            if apart:
                zones.append(Box(form.edge, y - pad, x0 + inner + pad, y + p.h * scale + more + pad))
            y += p.h * scale + more + .25 + 2 * apart
        w, h = x0 + inner + pad, y - .25 - 2 * apart + pad
    if form.zones == "groups":
        zones.append(Box(form.edge, 0, w, h))
    if form.edge:
        names.append((form.edge * .4, h / 2, pieces[0].caption if named else GROUPS[lang][0]))
    group = _Group(w, h, at, texts, ink, zones, names)
    for z in zones:
        ink += _rim(z)
    ink += [Box(0, 0, form.edge, h)] if names else []
    for p, cx, cy in at:
        left, top = cx - p.w * scale / 2, cy - p.h * scale / 2
        for b in p.ink or [Box(0, 0, p.w, p.h)]:
            ink.append(Box(left + b.x0 * scale, top + (p.h - b.y1) * scale, left + b.x1 * scale, top + (p.h - b.y0) * scale))
    ink += [Box(x - width_of(t) / 2, y - .2, x + width_of(t) / 2, y + .2) for x, y, t in texts]
    return group


GRID_CM = .1


def _hole(ink: list[Box], w: float, h: float, need_w: float, need_h: float, clear: float = .22) -> tuple[float, float] | None:
    """Top left corner of an empty place of this size inside a drawing: the one with most air around it."""
    nx, ny = int(w / GRID_CM), int(h / GRID_CM)
    kx, ky = math.ceil(need_w / GRID_CM), math.ceil(need_h / GRID_CM)
    if kx > nx or ky > ny:
        return None
    sums = [[0] * (nx + 1) for _ in range(ny + 1)]
    taken = [bytearray(nx) for _ in range(ny)]
    for b in ink:
        for j in range(max(int(b.y0 / GRID_CM), 0), min(int(b.y1 / GRID_CM) + 1, ny)):
            for i in range(max(int(b.x0 / GRID_CM), 0), min(int(b.x1 / GRID_CM) + 1, nx)):
                taken[j][i] = 1
    for j in range(ny):
        run = 0
        for i in range(nx):
            run += taken[j][i]
            sums[j + 1][i + 1] = sums[j][i + 1] + run

    def free(i, j, m):
        # the page beyond the drawing's own edge is free as well
        x0, y0, x1, y1 = max(i - m, 0), max(j - m, 0), min(i + kx + m, nx), min(j + ky + m, ny)
        return sums[y1][x1] - sums[y0][x1] - sums[y1][x0] + sums[y0][x0] == 0
    best = None
    least = math.ceil(clear / GRID_CM)
    for j in range(ny - ky + 1):
        for i in range(nx - kx + 1):
            if not free(i, j, least):
                continue
            m = least
            while m < 6 and free(i, j, m + 1):
                m += 1
            mark = (m, i + j)
            if best is None or mark > best[0]:
                best = mark, (i * GRID_CM, j * GRID_CM)
    return best and best[1]


def _captioned(wave, letter: str, room: float) -> list[str]:
    text = letter + wave.caption
    if wave.point:
        whole = f"{text}（{wave.point}）" if wave.zh else f"{text} ({wave.point})"
        try:
            lines = wrap(whole, room)
            if len(lines) == 1 or width_of(text) > room:
                return lines
        except OverviewError:
            pass
        first = wrap(text, room)
        return first + [wave.point] if len(first) == 1 and width_of(wave.point) <= room else first
    return wrap(text, room)


def _placed(plan: Plan, group: _Group, scale: float, dx: float, dy: float, within: Box | None = None) -> None:
    """``within``: the room the drawings have; a frame at their edge is drawn out to it."""
    for z in group.zones:
        out = Box(z.x0 + dx, z.y0 + dy, z.x1 + dx, z.y1 + dy)
        if within:
            edge = group.names[0][0] / .4 if group.names else 0.0
            out = Box(within.x0 + edge if z.x0 <= edge + 1e-6 else out.x0, within.y0 if z.y0 <= 1e-6 else out.y0,
                      within.x1 if z.x1 >= group.w - 1e-6 else out.x1, within.y1 if z.y1 >= group.h - 1e-6 else out.y1)
        plan.zones.append(out)
    plan.names += [((within.x0 if within else dx) + x, y + dy, t) for x, y, t in group.names]
    for p, cx, cy in group.at:
        plan.pieces.append((p, cx + dx, cy + dy, scale))
        for index in p.panels:
            plan.panels[index] = (cx + dx, cy + dy, p.w * scale, p.h * scale, scale)
    plan.captions += [(x + dx, y + dy, t) for x, y, t in group.captions]


def _side(width: float, group: _Group, scale: float, waves: list, values: Values, first: int, most: float, form: Form = Form(), lang: str = "zh") -> Plan | None:
    """The drawing on one side, all waveforms in one column on the other, the right one unless ``form`` says left."""
    look, whole = form, width - group.w - GAP_CM            # the column with its frame and its name
    pad, top, each = look.pad, look.title == "above", look.zones == "each"
    col = whole - look.edge - 2 * pad
    if not waves or col < WAVE_CM[0]:
        return None
    start = 0.0 if look.waves == "left" else group.w + GAP_CM
    x0, gx = start + look.edge + pad, whole + GAP_CM if look.waves == "left" else 0.0
    pt = max(6.0, round(FONT_PT * scale, 1))
    plan = Plan(width, pt=pt, values=values)
    left = max(w.left(pt) for w in waves)
    axes = col - left - max(w.right(pt) for w in waves)
    captions = [_captioned(w, look.letter(first + n), col) for n, w in enumerate(waves)]
    line = CAPTION_CM * .8
    between = GAP_CM + 2 * pad if each else .25
    fixed = sum(w.fixed(pt) + .1 + len(c) * line for w, c in zip(waves, captions)) + between * (len(waves) - 1) + 2 * pad
    rows = sum(w.rows for w in waves)
    low, high = max(ROW_CM[0], *(w.least(pt) for w in waves)), ROW_CM[1]
    if low > high:
        return None
    extra, spot, form = 0.0, None, None
    if values.rows:
        for form in ("tall", "double"):
            if spot := _hole(group.ink, group.w, group.h, *values.size(form, pt)):
                break
        else:
            form = "tall"
            tall = values.size("tall", pt)
            if tall[0] <= col and fixed + rows * low + tall[1] + .35 <= group.h:
                extra = tall[1] + .35
            else:
                form = "flat"
                if values.size("flat", pt)[0] > width:
                    return None
    row = min(max((group.h - fixed - extra) / rows, low), high)
    need = fixed + rows * row + extra
    body = max(group.h, need)
    under = values.size("flat", pt)[1] + .3 if form == "flat" else 0.0
    if body + under > most:
        return None
    down = (body - group.h) / 2
    _placed(plan, group, scale, gx, down, Box(gx, 0, gx + group.w, body))
    y, x = pad, x0 + left
    spare = min((body - need) / len(waves), .6) if len(waves) > 1 else 0.0
    if look.zones and not extra:        # the frames reach down as far as that of the drawing, the curves stand in their middle
        spare = (body - need) / len(waves)
        y += spare / 2
    for w, c in zip(waves, captions):
        begin = y
        if top:
            plan.captions += [(x0 + col / 2, y + line * (k + .5), t) for k, t in enumerate(c)]
            y += len(c) * line + .1
        y += w.head(pt)
        plan.waves.append((w, x, y, axes, row, left))
        plan.panels[w.index] = (x0 + col / 2, y + w.rows * row / 2, col, w.fixed(pt) + w.rows * row, pt / FONT_PT)
        y += w.rows * row + (w.rows - 1) * .16 + w.foot(pt)
        if not top:
            y += .1
            middle = x + axes / 2 if max(map(width_of, c)) <= axes + .08 else x0 + col / 2
            plan.captions += [(middle, y + line * (k + .5), t) for k, t in enumerate(c)]
            y += len(c) * line
        if each:
            plan.zones.append(Box(start, begin - pad - spare / 2, start + whole, y + pad + spare / 2))
        y += between + spare
    if look.zones == "groups":
        plan.zones.append(Box(start + look.edge, 0, start + whole, body))
    if look.edge:
        plan.names.append((start + look.edge * .4, body / 2, GROUPS[lang][1]))
    if form == "flat":
        w, _ = values.size("flat", pt)
        plan.table = "flat", (width - w) / 2, body + .3
    elif spot:
        plan.table = form, spot[0] + gx, spot[1] + down
    elif extra:
        w, h = values.size("tall", pt)
        plan.table = "tall", x + (axes - w) / 2, y - spare - between + .35 + (pad if each else 0)
    plan.height = body + under
    blank = abs(group.h - need) * (col if group.h > need else group.w) / width
    plan.cost = plan.height + 14 * (1 - scale) + 2.2 * max(0.0, WAVE_CM[1] - col) + .6 * blank + (.4 if form == "flat" else 0)
    return plan


def _below(width: float, group: _Group, scale: float, waves: list, values: Values, first: int, most: float, form: Form = Form(), lang: str = "zh") -> Plan | None:
    """The drawing across the page, the waveforms in rows under it."""
    look, pad, top, single = form, form.pad, form.title == "above", form.zones == "each"
    if group.w > width + .01:
        return None
    pt = max(6.0, round(FONT_PT * scale, 1))
    plan = Plan(width, pt=pt, values=values)
    form, spot, beside = None, None, 0.0
    if values.rows:
        for form in ("tall", "double"):
            if spot := _hole(group.ink, group.w, group.h, *values.size(form, pt)):
                break
        else:
            for form in ("tall", "double"):
                w, h = values.size(form, pt)
                if group.w + .5 + w <= width and h <= group.h:
                    beside = w + .5
                    break
            else:
                form = "flat"
                if values.size("flat", pt)[0] > width:
                    return None
    dx = (width - group.w - beside) / 2
    y = group.h
    if form == "flat":
        w, h = values.size("flat", pt)
        if w > width - look.edge - 2 * pad:
            return None
        plan.table = "flat", (width + look.edge - w) / 2, y - pad + .25
        y += h + .25
    _placed(plan, group, scale, dx, 0.0, Box(0, 0, width, y))
    if form == "flat":
        pass
    elif spot:
        plan.table = form, spot[0] + dx, spot[1]
    elif beside:
        w, h = values.size(form, pt)
        plan.table = form, dx + group.w - pad + .5, max((group.h - CAPTION_CM - h) / 2, 0.0)
    line, narrow, begin, frame = CAPTION_CM * .8, 0.0, y + .35, pad if single else 0.0
    per_row = min(len(waves), look.per_row or WAVES_PER_ROW)
    x_first, room = look.edge + (pad if look.zones == "groups" else 0), width - look.edge - (2 * pad if look.zones == "groups" else 0)
    if waves and look.zones == "groups":
        y += pad
    if look.per_row is None and per_row == 4 and len(waves) > 4 and len(waves) % 4 and len(waves) <= 6:
        per_row = 3
    for start in range(0, len(waves), per_row or 1):
        row_of = waves[start:start + per_row]
        y += .35
        n = len(row_of)
        each = (room - GAP_CM * (n - 1)) / n if n > 1 else min(room, room if single else 11.0)
        left = max(w.left(pt) for w in row_of)
        axes = each - 2 * frame - left - max(w.right(pt) for w in row_of)
        if axes < 2.4:
            return None
        narrow += max(0.0, 5.2 - each)
        captions = [_captioned(w, look.letter(first + start + k), each - 2 * frame) for k, w in enumerate(row_of)]
        low = max(max(ROW_CM[0], w.least(pt)) * w.rows + .16 * (w.rows - 1) for w in row_of)
        body = max(low, 2.6)
        head = max(w.head(pt) for w in row_of)
        foot = max(w.foot(pt) for w in row_of)
        x, words = x_first + (room - each * n - GAP_CM * (n - 1)) / 2, line * max(map(len, captions)) + .1
        for w, c in zip(row_of, captions):
            high, upper, at = (body - .16 * (w.rows - 1)) / w.rows, y + frame + (words if top else 0), x + frame
            plan.waves.append((w, at + left, upper + head, axes, high, left))
            plan.panels[w.index] = (x + each / 2, upper + (head + body + foot) / 2, each, head + body + foot, pt / FONT_PT)
            middle = at + left + axes / 2 if not top and max(map(width_of, c)) <= axes + .08 else x + each / 2
            under = y + frame if top else upper + head + body + foot + .1
            plan.captions += [(middle, under + line * (k + .5), t) for k, t in enumerate(c)]
            if single:
                plan.zones.append(Box(x, y, x + each, y + 2 * frame + head + body + foot + words))
            x += each + GAP_CM
        y += head + body + foot + words + 2 * frame
    if waves and look.zones == "groups":
        y += pad
        plan.zones.append(Box(look.edge, begin, width, y))
    if waves and look.edge:
        plan.names.append((look.edge * .4, (begin + y) / 2, GROUPS[lang][1]))
    if y > most:
        return None
    plan.height = y
    blank = max(0.0, width - group.w - beside) * group.h / width
    plan.cost = y + 14 * (1 - scale) + .8 * narrow + .5 * blank + (.4 if form == "flat" else 0)
    return plan


def arrange(width: float, choices: list[list[Piece]], waves: list, values, most: float | None = None, form: Form = Form(), lang: str = "zh") -> Plan | None:
    """The page that costs least: its height, type below 8 pt, narrow waveforms, blank paper, drawings pressed together.

    ``values``: the table for one choice of drawings (a drawing may already say some of it)."""
    best, most = None, HEIGHT_CM if most is None else most
    for pieces in choices:
        table = values(pieces)
        for k in range(round((1 - READABLE) / STEP) + 1):
            scale = 1 - STEP * k
            for across in {None: (False, True), "right": (True,), "below": (False,)}[form.control] if len(pieces) > 1 else (False,):
                group = _grouped(pieces, scale, across, not waves, form, lang)
                if group.w > width + .01 or group.h > most:
                    continue
                for way in (_side, _below) if not (waves and form.waves) else (_below,) if form.waves == "below" else (_side,):
                    plan = way(width, group, scale, waves, table, 0 if form.title == "side" and len(pieces) == 1 else len(pieces), most, form, lang)
                    if plan is None or any(width_of(t, NAME_PT, True) > max([z.y1 - z.y0 for z in plan.zones if z.y0 <= y <= z.y1] or [plan.height])
                                           for _, y, t in plan.names):
                        continue
                    plan.cost += 2.5 * sum(p.closed for p in pieces) + (3 if len(pieces) > 1 else 0)
                    if best is None or plan.cost < best.cost - 1e-6:
                        best = plan
                        best.letters = _letters(pieces, waves, form)
    return best


def _letters(pieces: list[Piece], waves: list, form: Form) -> dict[int, str]:
    """{panel: the letter under it}; none where the page has none."""
    if not form.letters or len(pieces) == 1 and not waves:
        return {}
    named = form.title == "side" and len(pieces) == 1
    order = [*([] if named else [p.panels for p in pieces]), *((w.index,) for w in waves)]
    return {i: chr(ord("a") + n) for n, panels in enumerate(order) for i in panels}


def _too_big(choices: list[list[Piece]], width: float, waves: list) -> str:
    """Why no page fits, in centimetres at the smallest type it may use."""
    least = f"{FONT_PT * READABLE:g} pt"
    lines = []
    for pieces in choices:
        name = "主电路和控制合成的图" if len(pieces[0].panels) > 1 else "主电路" + ("和控制图上下放" if len(pieces) > 1 else "")
        w, h = max(p.w for p in pieces) * READABLE, sum(p.h for p in pieces) * READABLE
        lines.append((w > width, h, f"{name}缩到 {least} 仍要 {w:.1f} cm 宽、{h:.1f} cm 高"))
    over, h, text = min(lines)
    if over:
        advice = "先把它收窄，或拆成总图和分图"
    elif waves and h < HEIGHT_CM - 3:
        advice = "可以减少波形，或先把主电路和控制图整理得更紧凑"
    else:
        advice = "先把主电路和控制图整理得更紧凑，或把控制图单独出一张"
    return f"总览图排不下：字再小就读不清，{text}，一页只有 {width:.1f} cm 宽、{HEIGHT_CM:g} cm 高。{advice}"


CLOSER = (1.0, .92, .84, .76, .68, .6, .52)     # how far a drawing's white space is closed up, step by step


# ---- drawings that close up ------------------------------------------------------------------
@dataclass
class Sheet:
    """One checked drawing at one printed size; lettering and symbols keep theirs."""
    table: dict
    w: float
    h: float
    left: float = 0.0         # printed x of its left edge at unit scale
    unit: float = 1.0         # printed centimetres per layout unit
    closed: float = 1.0       # how far its rows were closed up


class Circuit:
    """The main circuit, its white space closed up as far as its own check allows."""

    def __init__(self, table: dict, profile: str):
        from .figure_style import paper_profile
        from .layout import Layout
        from .profiles import get_profile
        self.table = table
        self.prof = paper_profile(get_profile(profile), table)
        self.found: dict[tuple, Sheet] = {}
        self.natural, self.usual = self._sheet(Layout.from_dict(table))

    def _sheet(self, drawing):
        from .validate import check_with_assembly, extent
        report, assembly = check_with_assembly(drawing, self.prof)
        if not report.ok:
            raise OverviewError("主电路校验未通过：" + " · ".join(i.message for i in report.errors))
        box = extent(assembly.view if assembly else drawing, report.scale, self.prof)
        if box is None:
            raise OverviewError("主电路是空的")
        sheet = Sheet(drawing.to_dict(), box.x1 - box.x0, box.y1 - box.y0, box.x0, report.scale.x)
        return sheet, Counter(i.code for i in report.issues if i.level != "note")

    def fit(self, w: float, h: float) -> Sheet | None:
        """The loosest sheet within w x h that gives the checker nothing new to find; None without one."""
        i = next((i for i, k in enumerate(CLOSER) if self.natural.w * k <= w + .01), None)
        j = next((j for j, k in enumerate(CLOSER) if self.natural.h * k <= h + .01), None)
        if i is None or j is None:
            return None
        # rows or columns alone that cannot close this far rule the pair out as well
        return self._pair(i, j) if self._pair(i, 0) and self._pair(0, j) else None

    def _pair(self, i: int, j: int) -> Sheet | None:
        if (i, j) not in self.found:
            looser = [(a, b) for a, b in ((i - 1, j), (i, j - 1)) if a >= 0 and b >= 0 and (a == 0 or b == 0)]
            if (i, j) == (0, 0):
                self.found[i, j] = self.natural
            elif 0 in (i, j) and any(self._pair(*p) is None for p in looser):
                self.found[i, j] = None
            else:
                self.found[i, j] = self._closed([self.natural.w * CLOSER[i], self.natural.h * CLOSER[j]])
        return self.found[i, j]

    def _closed(self, budget):
        from .figure_composition import _fit_detail
        from .layout import Layout
        drawing = Layout.from_dict(self.table)
        if "modules" in drawing.extra or "instances" in drawing.extra:
            return None         # a sheet of modules is spaced by its own compiler
        try:
            _fit_detail(drawing, self.prof, budget)
            sheet, issues = self._sheet(drawing)
        except ValueError:
            return None
        small = sheet.w <= budget[0] + .05 and sheet.h <= budget[1] + .05
        return sheet if small and not issues - self.usual else None


def _controls(table: dict, profile: str) -> list[Sheet]:
    """The controller, its rows closer and closer together while its check finds nothing new."""
    from .control.check import check, extent
    from .figure_composition import squeezed
    from .figure_style import paper_profile
    from .profiles import get_profile
    prof = paper_profile(get_profile(table.get("profile") or profile), table)
    out, usual = [], None
    for k in (1.0, .85, .7, .55, .4):
        view = table if k == 1 else squeezed(table, k, profile)
        report = check(view, prof)
        found = Counter(re.sub(r"-?\d+(\.\d+)?", "#", w) for w in report.warnings)
        if k == 1:
            if not report.ok:
                raise OverviewError("控制图校验未通过：" + " · ".join(report.errors))
            usual = found
        elif not report.ok or found - usual:
            break
        box = extent(report.diagram, report.geometry, prof)
        sheet = Sheet(view, box.x1 - box.x0, box.y1 - box.y0, closed=k)
        if not out or sheet.h < out[-1].h - .05:
            out.append(sheet)
    return out


PLACED = {"arrangement": "控制方块按给的 arrangement 摆放", "columns": "每相的控制排在自己的桥臂正下方，测量线从主电路直接连过来",
          "below": "控制在主电路下方，信号按同名对应或连线", "apart": "主电路和控制分成两张图", "circuit": "只有主电路，没有控制"}


# ---- the drawings ---------------------------------------------------------------------------------
JOINT = {"zh": "主电路和控制", "en": "Power stage and control"}


def _title(titles: list[str], lang: str) -> str:
    """One caption for circuit and controller together: the author's own words where there are some."""
    from .overview_plan import TITLES
    own = [t for t, usual in zip(titles, (TITLES["circuit"], TITLES["control"])) if t and t not in usual]
    if not own:
        return JOINT[lang]
    return ("，" if lang == "zh" else ", ").join(own)


def _look(raw: dict, content: Content, mono: bool) -> dict:
    """The style table of the combined drawing: that of a reference picture, else the program's own without stage blocks;
    colour tells the phases apart and nothing else."""
    from . import drawing_style as ds
    from .overview_tex import colors
    own = (raw.get("figure") or {}).get("style")
    if isinstance(own, dict) and not mono:
        style = ds.load(own)
        if style["page"]["zones"] and style["page"]["fill"] and not own.get("frames"):      # one tinted ground inside another is one too many
            style["frames"] = {**style["frames"], "fill": None, "border": None}
        return style
    look = ds.house()
    look["frames"] = {**look["frames"], "fill": None, "shadow": False, "control": False}
    look["signals"] = {**look["signals"], "line_pt": .8, "head_pt": 4.5}
    style = ds.load(look)
    phases = [] if mono else [line for line, _ in colors(raw, mono).phases]
    found = {s.phase for s in content.signals if not s.up and s.phase is not None}
    style["signals"]["own"] = {s.probe: phases[s.phase % len(phases)] if phases and len(found) > 1 and s.phase is not None
                               else "#404040" if mono else SENSE for s in content.signals if not s.up and s.probe}
    return style


def _finish(raw: dict, mono: bool) -> dict:
    """How the page is divided and its zones look (style section ``page``); in greys on a page without colour."""
    from . import drawing_style as ds
    from .figure_family import WHITE, contrast, mix
    own = (raw.get("figure") or {}).get("style")
    page = ds.load(own if isinstance(own, dict) else {})["page"]
    if not page["zones"]:
        return page
    fills = page["fill"] or ()
    if mono:
        return {**page, "fill": ["#f4f4f4"] if fills else None, "border": page["border"] and "#666666", "title_color": None}
    pale = []
    for color in fills:
        while contrast(color, "#000000") < 17:          # lines, names and readings stand on it
            color = mix(color, WHITE, .1)
        pale.append(color)
    return {**page, "fill": pale or None}


_DRAWN: dict[str, object] = {}


def _sheet(table: dict, style: dict, wanted: dict, lang: str):
    """The checked combined drawing; the same question is not worked out twice in a row (planning, preview, export)."""
    from .style_figure import _draw
    key = json.dumps([{k: table.get(k) for k in table if k != "waveform"}, style, wanted, lang], sort_keys=True, default=str)
    if key not in _DRAWN:
        made = _draw(table, "system", style, wanted, lang, None, "")[0]
        while len(_DRAWN) > 7:
            _DRAWN.pop(next(iter(_DRAWN)))
        _DRAWN[key] = made
    return _DRAWN[key]


def _piece(sheet, panels, caption, **more) -> Piece:
    ink = [*sheet.trace["ink"], *sheet.trace.get("frame_boxes", ())]         # the values stand beside a tinted stage, not across its edge
    x0, y0 = min(b.x0 for b in ink), min(b.y0 for b in ink)
    x1, y1 = max(b.x1 for b in ink), max(b.y1 for b in ink)
    return Piece(tuple(panels), x1 - x0, y1 - y0, caption, [Box(b.x0 - x0, b.y0 - y0, b.x1 - x0, b.y1 - y0) for b in ink], sheet.tex, **more)


def _together(raw, control: dict, content: Content, comp, at: tuple[int, int], mono: bool) -> tuple[list[Piece], list[str]]:
    """Circuit and controller in one drawing, one entry for every way it could be drawn, and what was in the way of the others."""
    from .overview_content import without_chains
    from .paper_control import closed
    panels = comp["subfigures"]
    caption = _title([panels[i].get("caption", "") for i in at], content.lang)
    look = _look(raw, content, mono)
    given = comp.get("overview", {}).get("arrangement")
    bound = lambda table: {**raw, "closed_loop": {**raw["closed_loop"], "control": table}}

    def measured(table):
        """The colours of the quantities this controller reads; the arrangement takes no others."""
        blocks, inputs = {b["id"] for b in table["blocks"]}, raw["closed_loop"].get("inputs") or {}
        read_back = {item.get("probe") for k, item in inputs.items() if isinstance(item, dict) and k.partition(".")[0] in blocks}
        return {k: v for k, v in look["signals"].get("own", {}).items() if k in read_back}
    if given is not None:
        # protections the author's table does not place are in the table of values, as on an automatic page
        named = json.dumps({k: given.get(k) for k in ("blocks", "merge", "drivers", "trips")}, default=str)
        lean = without_chains(control, raw) if content.guards else None
        gone = {b["id"] for b in control["blocks"]} - {b["id"] for b in lean["blocks"]} if lean else set()
        whole = lean is None or any(f'"{b}"' in named for b in gone)
        used = control if whole else lean
        colors = {**measured(used), **(given.get("colors") or {})}
        try:
            sheet = _sheet(bound(used), look, {"frames": [], "arrangement": {**given, "colors": colors}}, content.lang)
        except ValueError as exc:
            raise OverviewError(f"按 arrangement 画不出主电路和控制：{exc}") from None
        return [_piece(sheet, at, caption, says={"dead_time", "guards"} if whole else {"dead_time"}, placed="arrangement")], []
    loops = without_chains(control, raw) if content.guards else None
    says = {"dead_time"} if loops is not None or not content.guards else {"dead_time", "guards"}
    frames = {"frames": []} if "own" in look["signals"] else {}         # a reference picture decides about its own frames
    out, why = [], []
    table = bound(loops or control)
    try:            # parallel phases: one column under each leg, as a model would place them
        from .overview_auto import columns
        given = {**columns(table, look, content.lang), "colors": measured(loops or control)}
    except ValueError:
        given = None
    for framed in ([frames, {"frames": []}] if frames != {"frames": []} else [frames]) if given else []:
        try:        # where the frames of a reference picture stand in the way of the measured lines, the lines matter more
            return [_piece(_sheet(table, look, {**framed, "arrangement": given}, content.lang), at, caption, says=says, placed="columns")], []
        except ValueError:
            continue
    try:
        table = closed(loops or control)
        try:        # what is measured comes from above here: into the top of the summing point, not around it
            sheet = _sheet(bound(_from_above(table)), look, frames, content.lang)
        except ValueError:
            sheet = _sheet(bound(table), look, frames, content.lang)
        out.append(_piece(sheet, at, caption, says=says, placed="below"))
    except ValueError as exc:
        why.append(str(exc).splitlines()[0][:200])
    return out, why


def _from_above(control: dict) -> dict:
    """The controller with each measured quantity that enters a summing point from below entering it from above, with the same
    sign.  Only where the top is free and the name stands straight below."""
    control = copy.deepcopy(control)
    blocks = {b["id"]: b for b in control["blocks"]}
    ends = [str(link.get(k, "")) for link in control["links"] for k in ("from", "to")]
    for link in control["links"]:
        tag, _, side = str(link.get("from", "")).partition(".")
        point, _, port = str(link.get("to", "")).partition(".")
        a, b = blocks.get(tag), blocks.get(point)
        if not (a and b and a["type"] == "tag" and a.get("style") == "meas" and b["type"] == "sum" and (side, port) == ("n", "s")):
            continue
        if link.get("via") or f"{point}.n" in ends or "n" in b["signs"] or ends.count(f"{point}.s") != 1 \
                or sum(e.partition(".")[0] == tag for e in ends) != 1 or abs(a["at"][0] - b["at"][0]) > 1e-6:
            continue
        b["signs"] = {**{k: v for k, v in b["signs"].items() if k != "s"}, "n": b["signs"]["s"]}
        a["at"] = [a["at"][0], 2 * b["at"][1] - a["at"][1]]
        link.update({"from": f"{tag}.s", "to": f"{point}.n"})
    return control


def _apart(raw, profile, path, comp, content: Content, at, mono) -> list[list[list[Piece]]]:
    """Circuit and controller as two drawings: with the circuit in the look of the combined drawing, then as the project
    has it, loose and closed up, for a page that has no room for the first."""
    from .figure_composition import source_table
    from .overview_content import without_chains
    panels = comp["subfigures"]
    table, _ = source_table(raw, path, panels[at[0]], profile, caption_pt=FONT_PT)
    circuit = Circuit(_once(table, content) if len(at) > 1 else table, profile)
    lang = content.lang
    says, controls = set(), []
    if len(at) > 1:
        table, _ = source_table(raw, path, panels[at[1]], profile, caption_pt=FONT_PT)
        loops = without_chains(table, raw) if content.guards else None
        says = {"guards"} if content.guards and loops is None else set()
        controls = _controls(loops or table, profile)
    name = lambda i: panels[i].get("caption") or ({"circuit": "主电路", "control": "控制"} if lang == "zh" else
                                                  {"circuit": "Power stage", "control": "Control"})[panels[i]["kind"]]
    second = [Piece((at[1],), c.w, c.h, name(at[1]), table=c.table, closed=1 - c.closed, says=says) for c in controls]
    paired = lambda first: [[first, c] for c in second] or [[first]]
    house, own = [], []
    try:
        look = _look(raw, content, mono)
        house = paired(_piece(_sheet(circuit.table, look, {"control": False, **({"frames": []} if "own" in look["signals"] else {})}, lang),
                              at[:1], name(at[0]), says=says))
    except ValueError:
        pass
    for k in (1.0, .84, .68):
        sheet = circuit.fit(circuit.natural.w * k + .02, circuit.natural.h * k + .02) if k < 1 else circuit.natural
        if sheet is not None:
            own += paired(Piece((at[0],), sheet.w, sheet.h, name(at[0]), table=sheet.table, closed=1 - k, says=says))
    return [house, own]


# ---- the page ---------------------------------------------------------------------------------
def content_of(raw: dict, profile: str, path, comp: dict) -> Content:
    """The texts of an overview, with the author's choices applied."""
    from .paper_stages import language
    options = comp.get("overview", {})
    captions = {"figure": {"compositions": [comp]}}
    lang = options.get("language") or language({**raw, "figure": {**(raw.get("figure") or {}), **captions["figure"]}})
    bench = {**(raw.get("bench") or {}), **{k: options[k] for k in ("input", "load") if k in options}}
    known = {e.get("id") for e in raw.get("elements", []) if isinstance(e, dict)}
    for key in ("input", "load"):
        if key in options and options[key] not in known:
            raise OverviewError(f"overview.{key} 写的元件 {options[key]} 不在电路里")
    return read({**raw, **({"bench": bench} if bench else {})}, profile, path, lang, options.get("hide", ()))


def _once(table: dict, content: Content) -> dict:
    """The circuit without its own small picture of the controller, which has a zone of its own.

    That is a ``control_view``, or a function block whose arrows to and from the circuit carry
    nothing but the controller's signals."""
    signals = {n for s in content.signals for n in s.names}
    blocks, arrows = (table.get(k) if isinstance(table.get(k), list) else [] for k in ("blocks", "callouts"))
    drop, gone = [], []
    for block in blocks:
        (x0, y0), (x1, y1) = block["from"], block["to"]

        def touches(p):
            return min(x0, x1) - .05 <= p[0] <= max(x0, x1) + .05 and min(y0, y1) - .05 <= p[1] <= max(y0, y1) + .05
        own = [a for a in arrows if a.get("style") == "line" and (touches(a["from"]) or touches(a["to"]))]
        names = {n.strip() for a in own for n in str(a.get("label") or "").split(",")}
        if own and names <= signals:
            drop.append(block)
            gone += own
    return {k: v for k, v in {**table, "blocks": [b for b in blocks if b not in drop],
                              "callouts": [a for a in arrows if a not in gone]}.items()
            if k != "control_view" and (v or k not in ("blocks", "callouts"))}


def _looked_over(raw, profile, path, comp) -> tuple[dict, dict]:
    """The project's controller drawn with the lines its panel names (polished_lines), and the page without that name: the
    zone cuts the drawing up and closes it, which a second look at the file would undo."""
    from .figure_composition import source_table
    i = next((i for i, p in enumerate(comp["subfigures"]) if p["kind"] == "control" and p.get("lines")), None)
    if i is None:
        return raw, comp
    panel = comp["subfigures"][i]
    table, _ = source_table(raw, path, {k: panel[k] for k in ("kind", "source", "lines") if k in panel}, profile)
    panels = [{k: v for k, v in p.items() if k != "lines"} if n == i else p for n, p in enumerate(comp["subfigures"])]
    return {**raw, "closed_loop": {**(raw.get("closed_loop") or {}), "control": table}}, {**comp, "subfigures": panels}


def _curve_colors(raw, waves: list, content: Content, mono: bool) -> dict[int, dict[str, str]]:
    """{waveform: {column: colour}}: a phase keeps the colour its measuring line has in the drawing, a curve alone is plain."""
    from .overview_tex import colors
    look = colors(raw, mono)
    phase = {s.probe: s.phase for s in content.signals if not s.up and s.probe and s.phase is not None}
    several = len(set(phase.values())) > 1
    out = {}
    for w in waves:
        made = out[w.index] = {}
        for group in w.groups:
            free = [c for c, _ in look.phases]
            for c in group:
                n = phase.get(c["column"].rsplit("_", 1)[0]) if several else None
                if mono or not look.phases:
                    made[c["column"]] = look.ink if mono else c["color"]
                elif n is not None:
                    made[c["column"]] = look.phase(n)[0]
                elif len(group) == 1:
                    made[c["column"]] = look.ink
            left = [c for c in free if c not in made.values()] or free
            for k, c in enumerate(c for c in group if c["column"] not in made):
                made[c["column"]] = left[k % len(left)]
    return out


def compose(raw, profile, path, comp, *, mono=False, check_panel=None, for_export=False):
    """(plan, typeset drawings, content, print profile) of one overview."""
    from . import overview_waves
    from .figure_composition import _content, source_table
    from .figure_style import paper_profile
    from .profiles import get_profile
    if raw.get("kind") == "control":
        raise OverviewError("总览图从主电路工程生成，控制图放在它的 closed_loop.control 里")
    if get_profile(profile).name != PROFILE:
        raise OverviewError("总览图按双栏整页宽排版，请把栏宽改成双栏（ieee-double）")
    content = content_of(raw, profile, path, comp)
    prof = paper_profile(get_profile(profile), raw)
    listed = comp.get("overview", {}).get("table", True)
    waves, printed = [], {b for _, b in values_of(content, raw).rows} if listed else set()
    for i, panel in enumerate(comp["subfigures"]):
        if panel["kind"] == "waveform":
            _same_circuit(raw, profile, path, panel)
            waves.append(overview_waves.prepare(raw, profile, path, panel, i, content, printed, mono))
    raw, comp = _looked_over(raw, profile, path, comp)
    panels = comp["subfigures"]
    kinds = [p["kind"] for p in panels]
    at = [kinds.index(k) for k in ("circuit", "control") if k in kinds]
    where, control = {}, None
    for i in at:
        table, where[i] = source_table(raw, path, panels[i], profile, caption_pt=FONT_PT)
        if panels[i]["kind"] == "control":
            control = table
            if check_panel:
                from .control.circuit import validate_binding
                check_panel(i, table, where[i], validate_binding(table, where[i].parent, allow_missing=True))
        elif check_panel:
            check_panel(i, table, where[i], None)
    width = prof.width_cm - 2 * prof.margin_mm / 10
    table_of = lambda pieces: values_of(content, raw, pieces[0].says) if listed else Values([])
    plan, choices, notes = None, [], []
    given = comp.get("overview", {}).get("arrangement") is not None
    joined = control is not None and isinstance(raw.get("closed_loop"), dict) and not panels[at[1]].get("source")
    if given and not joined:
        raise OverviewError("arrangement 排的是主电路和绑定的控制图，这张总览图没有绑定的控制图")
    finish = _finish(raw, mono)
    drawn: dict[str, tuple | list] = {}
    for form, lost in Form.of(finish).eased():          # what a reference overview asks for, as far as this circuit has room for it
        fits = lambda some: arrange(width, some, waves, table_of, form=form, lang=content.lang)
        if joined and (given or form.control != "right"):
            if "together" not in drawn:
                drawn["together"] = _together(raw, control, content, comp, tuple(at), mono)
                choices += [[p] for p in drawn["together"][0]]
            plan = fits([[p] for p in drawn["together"][0]])
        if plan is None and not given:
            if "apart" not in drawn:
                drawn["apart"] = _apart(raw, profile, path, comp, content, at, mono)
                choices += [c for more in drawn["apart"] for c in more]
            for more in drawn["apart"]:
                plan = plan or fits(more)
            if plan and joined and form.control != "right":
                why = drawn["together"][1]
                notes.append("主电路和控制没有合成一张，分成 (a) 和 (b)：" + (why[0] if why else "合成的图放不进一页") +
                             "。要合成一张就给 arrangement，写法同 draw_in_style 的 content.arrangement")
        if plan:
            if lost:
                notes.append(f"没有完全照参考图的版面：{lost}，这个电路那样排不下（字会小于 6 pt）")
            break
    else:
        raise OverviewError(_too_big(choices, width, waves))
    plan.finish = finish
    plan.notes = notes + [f"波形“{w.caption or w.index + 1}”的时间从取样窗口起点算起，窗口在整次仿真的 {w.cfg['window'][0]:.6g} s 到 {w.cfg['window'][1]:.6g} s"
                          for w in waves if overview_waves.from_its_start(w.cfg) and not w.cfg.get("relative_time")]
    plan.placed = PLACED[plan.pieces[0][0].placed if control is not None else "circuit"]
    plan.colors = _curve_colors(raw, waves, content, mono)
    done = {}
    for piece, *_ in plan.pieces:
        i = piece.panels[0]
        if piece.tex:
            done[i] = piece.tex, [piece.w, piece.h]
            continue
        plain = {k: v for k, v in panels[i].items() if k not in ("source", "squeeze", "font_pt")}
        table = piece.table
        if panels[i]["kind"] == "control":
            # the same bound controller, closed up; a drawing from a file of its own is not this project's loop
            table = {**raw, "closed_loop": {**(raw.get("closed_loop") or {}), "control": table}}
        done[i] = _content(table, profile, where[i], plain, mono, index=i, for_export=for_export, caption_pt=FONT_PT)
    return plan, done, content, prof


def _same_circuit(raw, profile, path, panel) -> None:
    from .figure_composition import source_table
    from .overview_plan import Agreement
    if not panel.get("source"):
        return
    table, source = source_table(raw, path, panel, profile)
    if why := Agreement(raw, profile, Path(path).parent).problem(table, Path(source).parent):
        raise OverviewError(f"波形“{panel.get('caption') or panel['source']}”不能放在这张图上：{why}")


def render(raw, profile, path, comp, rows, *, mono=False, check_panel=None, for_export=False):
    """TeX of the page; ``rows`` (figure_composition.sources) receive each panel's printed scale."""
    from .compile import _panel_label
    from .drawing_style import dressed
    from .figure_composition import _page_head
    from .overview_tex import page
    from .waveforms import _body
    plan, panels, content, prof = compose(raw, profile, path, comp, mono=mono, check_panel=check_panel, for_export=for_export)
    boxes = {i: r"\CDpanel" + _panel_label(i) for i in panels}
    setup = []
    for piece, _, _, scale in plan.pieces:
        i = piece.panels[0]
        box = boxes[i]
        setup.append(rf"\newsavebox{{{box}}}\sbox{{{box}}}{{{_body(panels[i][0]).strip()}\unskip}}%")
        # the measured ink decides at the last moment, so an estimate a little short never leaves its place
        fit = (rf"min({scale:.5f}, {piece.w * scale + .1:.4f}cm / \the\wd{box}, "
               rf"{piece.h * scale + .1:.4f}cm / (\the\ht{box}+\the\dp{box}))")
        setup.append(rf"\expandafter\edef\csname CDfit{box[1:]}\endcsname{{\fpeval{{{fit}}}}}%")
        for index in piece.panels:
            setup.append(rf"\typeout{{CD-panel-scale {index}=\csname CDfit{box[1:]}\endcsname}}%")
    for i, spot in plan.panels.items():
        rows[i]["scale"] = spot[4]
    for w, *_ in plan.waves:
        setup.append(rf"\typeout{{CD-panel-scale {w.index}={plan.pt / FONT_PT:.5f}}}%")
    body = page(plan, raw, boxes, prof.line_pt, mono)
    head, cjk = _page_head(prof, [r"\usetikzlibrary{arrows.meta}", *(tex for tex, _ in panels.values())], [body])
    tex = head + rf"\fontsize{{{FONT_PT:g}}}{{{FONT_PT * 1.2:g}}}\selectfont" + "%\n" + "\n".join(setup) + "\n" + body + "%\n"
    # the face and the bold letters of the drawings are those of the page
    return dressed(tex + ("\\end{CJK}%\n" if cjk else "") + "\\end{document}\n", _look(raw, content, mono)["text"]["family"]), rows
