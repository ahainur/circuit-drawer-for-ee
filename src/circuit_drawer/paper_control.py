"""The control diagram as a paper prints it: one column wide, with smaller but readable lettering.

A project draws its controller for reading on a screen: two columns wide, 8 pt lettering, loose rows.  In a paper that
takes half a page for one figure.  Papers print the same content in one column with lettering of 6 to 8 pt, so this module

1. keeps the drawing when it already fits one column,
2. else closes the empty space in every chain of it (``control.tighten``: nothing changes places, no line runs another way)
   and prints it with the largest lettering of ``LETTERING_PT`` that fits one column,
3. and takes the page width only for a chain that is still too wide, or for a stack too tall for one column; the chains
   that do fit a column then stand in two.  ``columns`` lets the caller choose instead: 1 or 2.

The lettering of the program is laid out on a wider page and printed reduced, so the checks of the control diagram
(clearances, text in its box, arrowheads) hold for the printed figure too.  A label with a size of its own is raised where
it would print below 6 pt (``_lifted``), and no text may come to lie on another text or on a line that it kept clear of in
the project (``_more``); where only the raising does that and no other arrangement helps, those labels keep their size and
``Sheet.small`` names them.  Subscripts, fractions, signs and the index of a stack are set smaller by TeX's own
ratio.  Only the figure of the paper changes: the controller of the project, its blocks, links, labels and values, is the
same, and ``same`` makes sure of it."""
from __future__ import annotations

import json
import math
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path

from .control.model import stands
from .figure_style import paper_profile
from .paper_figures import COLUMN_HIGH_CM, FILLED, SMALLEST_PT
from .profiles import Profile, get_profile

LETTERING_PT = (8.0, 7.2, 6.8, 6.4, 6.0)    # printed lettering in one column, the largest that fits; never smaller
ACROSS_PT = (6.8, 6.4, 6.0, 7.2, 8.0)       # across the page, where larger lettering only makes a taller figure
ONE_COLUMN_CM = COLUMN_HIGH_CM      # a taller stack takes two columns side by side
PAGE_CM = 20.5                      # the text height less a caption
LOWER = .75                         # the page width is worth taking when the figure is at most this high there
PAD, GAP, COLUMN_GAP = .2, .26, .4  # printed cm: panel to content, between chains, between the two columns


@dataclass
class Sheet:
    table: dict
    profile: Profile
    factor: float
    wide: bool
    height_cm: float
    closed: bool            # its empty space was closed (``control.tighten``), not only its size reduced
    small: tuple[str, ...] = ()     # texts left below ``SMALLEST_PT``: raised they would lie on a text or a line

    @property
    def lettering_pt(self) -> float:
        return paper_profile(self.profile, self.table).font_pt * self.factor

    @property
    def least_pt(self) -> float:
        """The smallest ordinary text as printed, labels with a size of their own included."""
        return min(_sizes(self.table, self.profile), default=self.lettering_pt / self.factor) * self.factor

    def tex(self, base_dir=None) -> str:
        """The document of this figure at its printed size."""
        from .control.check import check
        from .control.emit import emit
        report = check(self.table, self.profile)
        if not report.ok:
            raise ValueError(" · ".join(report.errors))
        tex = emit(report, self.profile, base_dir=base_dir)
        if self.factor == 1:
            return tex
        start, end = r"\begin{tikzpicture}", r"\end{tikzpicture}"
        head, body = tex.split(start, 1)
        body, tail = body.rsplit(end, 1)
        return f"{head}\\scalebox{{{self.factor:g}}}{{%\n{start}{body}{end}}}{tail}"


def page(width: str, factor: float) -> Profile:
    """The column (``ieee-single``) or page width to draw on, so that the figure printed at ``factor`` fills it."""
    base = get_profile(width)
    if factor == 1:
        return base
    return replace(base, name=f"{width}@{factor:g}", width_cm=base.width_cm / factor, line_pt=base.line_pt / factor)


def _sizes(table: dict, prof: Profile) -> list[float]:
    """pt of every text of the drawing, but not of the signs and the index of a stack, which are set small like scripts."""
    from .control.check import check
    from .geometry import font_of
    report, prof = check(table, prof), paper_profile(prof, table)
    return [lb.pt for lb in report.geometry.labels if lb.owner.split()[-1] not in ("sign", "index")] \
        + [font_of(r.size, prof) for r in report.diagram.regions if r.label]


def _lifted(control: dict, factor: float, spare: frozenset = frozenset()) -> dict:
    """``control`` with every text that would print below ``SMALLEST_PT`` at ``factor`` raised to it, but not those of
    ``spare``; the table itself when there is none."""
    least = math.ceil(SMALLEST_PT / factor * 100) / 100
    low = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < .999 * SMALLEST_PT / factor
    own = paper_profile(get_profile("ieee-single"), control).font_pt
    where = [(key, i, field) for key, field in (("blocks", "size_pt"), ("links", "size_pt"), ("texts", "size_pt"), ("regions", "size"))
             for i, item in enumerate(control.get(key) or []) if low(item.get(field)) and _says(item) not in spare]
    if not where and not low(own):
        return control
    out = deepcopy(control)
    for key, i, field in where:
        out[key][i][field] = least
    if low(own):
        out["figure"] = {**(out.get("figure") or {}), "font_pt": least}
    return out


def _says(item: dict) -> str | None:
    return item.get("text") or item.get("label")


def _known(control: dict) -> Counter:
    """The texts that lie on another text or on a line in the project's own drawing."""
    from .control.check import check
    return Counter(check(control, get_profile("ieee-double")).geometry.clashes)


def _more(report, known: Counter) -> Counter:
    """The texts that lie on a text or a line in this figure and did not in the project."""
    return Counter(report.geometry.clashes) - known


def _placed(control: dict, width: str, factor: float, known: Counter, spare: bool) -> Sheet | None:
    """The drawing as it is, printed at ``factor`` on the column or the page; None when it fails its checks there.  ``spare``:
    labels that would lie on something once they are raised keep the size they have."""
    from .control.check import check
    prof, small = page(width, factor), frozenset()
    table = _lifted(control, factor)
    report = check(table, prof)
    if spare and (more := _more(report, known)):
        small = frozenset(text for texts in more for text in texts)
        table = _lifted(control, factor, small)
        report = check(table, prof)
    if not report.ok or _more(report, known):
        return None
    left = tuple(dict.fromkeys(lb.text for lb in report.geometry.labels if lb.text in small and lb.pt * factor < .999 * SMALLEST_PT))
    return Sheet(table, prof, factor, width == "ieee-double", _height(table, prof) * factor, False, left)


_DONE: dict[str, list[Sheet]] = {}


def fit(control: dict, columns: int | None = None) -> list[Sheet]:
    """The figure of ``control`` for a two-column paper; more than one when it is taller than a page.  ``columns``: 1 or 2
    where the caller chooses; None: one column when it is readable there.  ``Unfit`` when the wish cannot be met."""
    # in the order it is written: a switch without ``on`` stands at the first of its throws
    key = json.dumps([columns, control], ensure_ascii=False, default=str)
    if key not in _DONE:
        while len(_DONE) >= 16:
            _DONE.pop(next(iter(_DONE)), None)
        _DONE[key] = _fit(control) if columns is None else _wished(control, columns)
    return _DONE[key]


class Unfit(ValueError):
    """Why the controller cannot take the column width that was asked for."""


def _fit(control: dict) -> list[Sheet]:
    known = _known(control)

    def direct(spare):
        sheet = _placed(control, "ieee-single", 1, known, spare)
        return [sheet] if sheet and sheet.height_cm <= ONE_COLUMN_CM else []
    prof = get_profile("ieee-double")
    return (direct(False) or _tightened(control) or _as_drawn(control) or direct(True)
            or _as_drawn(control, 2, spare=True) or _as_drawn(control, 1, spare=True)      # reduced, a small label gets smaller still
            or [Sheet(control, prof, 1, True, _height(control, prof), False)])


def _wished(control: dict, columns: int) -> list[Sheet]:
    """The figure in the column width the caller asked for."""
    own = _fit(control)
    if columns == 1:
        for sheets in (own, _tightened(control, 1), _as_drawn(control, 1), _as_drawn(control, 1, spare=True)):
            if sheets and not sheets[0].wide:
                return sheets
        raise Unfit("控制图放进一栏字会小于 6 pt、标注会压在一起，或者比一页还高")
    if own[0].wide:
        return own
    for sheets in (_tightened(control, 2), _as_drawn(control, 2), _as_drawn(control, 2, spare=True)):
        if sheets and _filled(sheets[0]) >= FILLED:
            return sheets
    raise Unfit("控制图内容少，排成双栏占不满页面的宽度")


def _filled(sheet: Sheet) -> float:
    """How much of the width of its column or of the page a figure uses."""
    from .control.check import check, extent
    report = check(sheet.table, sheet.profile)
    box = extent(report.diagram, report.geometry, sheet.profile)
    return (box.x1 - box.x0) / sheet.profile.width_cm if box else 0


def _high(sheets: list[Sheet]) -> float:
    return sum(s.height_cm for s in sheets)


def _lower(tall: list[Sheet], across: list[Sheet]) -> list[Sheet]:
    """What to take when one column is higher than ``ONE_COLUMN_CM``: across the page only where that is much lower."""
    if tall and not (across and len(across) == 1 and across[0].height_cm <= LOWER * tall[0].height_cm):
        return tall
    return across


def closed(control: dict) -> dict:
    """The drawing with its empty space closed, chains beside each other where the page width allows: what stands under the
    main circuit in one picture.  The table itself when that is not possible."""
    from .control.check import check
    prof = get_profile("ieee-double")
    structure = _structure(control)
    drawn = check(control, prof)
    if control.get("images") or control.get("regions") and any(r.get("label") for r in control["regions"]) or structure is None or not drawn.ok:
        return control
    known = Counter(drawn.geometry.clashes)
    cells = [_close(part, 1, True, False, known) for part in _parts(control, _chains(control, structure), drawn)]
    if not all(cells):
        return control
    bare = {k: v for k, v in control.items() if k != "regions"}
    rows = _rows([(0, c) for c in cells], prof.width_cm, GAP)
    height = sum(max(c.height for _, c in row) for row in rows) + GAP * (len(rows) - 1)
    table = _compose(bare, [(0.0, 0.0, prof.width_cm, [(0, rows, height)])], 0, GAP, prof)
    sheets = [Sheet(table, prof, 1, True, height, True)] if table else []
    return table if sheets and _clear(sheets, known) and same(control, sheets) else control


def _factors(control: dict, sizes=LETTERING_PT) -> list[float]:
    """Printed size / drawn size for each lettering in turn; a drawing is never printed larger than it is."""
    own = paper_profile(get_profile("ieee-single"), control).font_pt
    return list(dict.fromkeys(round(min(1.0, pt / own), 4) for pt in sizes))


def _height(table: dict, prof: Profile) -> float:
    from .control.check import check, extent
    report = check(table, prof)
    box = extent(report.diagram, report.geometry, prof)
    return box.y1 - box.y0 if box else 0


def _as_drawn(control: dict, columns: int | None = None, spare: bool = False) -> list[Sheet]:
    """The drawing itself, reduced to one column when it passes its checks at that size, else across the page; [] when it
    passes nowhere.  ``columns``: only that width.  ``spare``: see ``_placed``; the least reduced then comes first."""
    known, tall = _known(control), []
    for width, factors in (("ieee-single", _factors(control)), ("ieee-double", _factors(control, LETTERING_PT if spare else ACROSS_PT))):
        wide = width == "ieee-double"
        if columns == (1 if wide else 2):
            continue
        for factor in factors:
            made = [_placed(control, width, factor, known, spare)]
            if made[0] is None:
                continue
            if wide:
                return _lower(tall, made)
            if made[0].height_cm <= ONE_COLUMN_CM:
                return made
            if made[0].height_cm <= PAGE_CM:
                tall = made             # the lowest of them
    return tall


# ---- closed up --------------------------------------------------------------------------------
def _tightened(control: dict, columns: int | None = None) -> list[Sheet]:
    """The controller closed up for the paper; [] when it cannot be, or when something of it would be lost.  ``columns``:
    only that width."""
    from .control.check import check
    if control.get("images") or any(r.get("label") for r in control.get("regions") or []):
        return []           # placed by hand on this drawing
    structure = _structure(control)
    drawn = check(control, get_profile("ieee-double"))
    if structure is None or not drawn.ok:
        return []
    chains = _chains(control, structure)
    panels = _panels(control, chains)
    if control.get("regions") and panels is None:
        return []           # a tint behind a part of a chain

    known = Counter(drawn.geometry.clashes)

    def parts(factor):
        table = _lifted(control, factor)
        report = drawn if table is control else check(table, get_profile("ieee-double"))
        return table, _parts(table, chains, report)
    tall: list[Sheet] = []
    for factor in _factors(control) if columns != 2 else ():
        table, own = parts(factor)
        cells = [_close(part, factor, False, bool(panels), known) for part in own]
        if all(cells):
            cells = _in_step(cells, page("ieee-single", factor))
            height, sheets = _assemble(table, cells, [False] * len(cells), panels, factor)
            if sheets and height <= PAGE_CM and _clear(sheets, known) and same(control, sheets):
                if height <= ONE_COLUMN_CM:
                    return sheets
                tall = sheets           # the lowest of them
    best: list[Sheet] = []
    for factor in _factors(control, ACROSS_PT) if columns != 1 else ():
        table, own = parts(factor)
        narrow = [_close(part, factor, False, bool(panels), known) for part in own]
        long = [_close(part, factor, True, bool(panels), known) if columns == 2 or n is None else None for part, n in zip(own, narrow)]
        room = page("ieee-single", factor).width_cm
        # a chain takes the page where a column is too narrow for it; when the page was asked for, also where it likes to be longer
        ways = [[n is None for n in narrow]]
        if columns == 2:
            ways.append([n is None or l is not None and l.width > room for n, l in zip(narrow, long)])
        for wide in ways:
            cells = [l if w else n for n, l, w in zip(narrow, long, wide)]
            if not all(cells):
                continue
            for way, width in ((False, "ieee-single"), (True, "ieee-double")):
                mine = [i for i, w in enumerate(wide) if w is way]
                for i, cell in zip(mine, _in_step([cells[i] for i in mine], page(width, factor))):
                    cells[i] = cell
            _, sheets = _assemble(table, cells, wide, panels, factor, across=True)
            if sheets and (columns is None or _filled(sheets[0]) >= FILLED) and _clear(sheets, known) and same(control, sheets):
                if columns is None:
                    return _lower(tall, sheets)
                if not best or _high(sheets) <= LOWER * _high(best):     # smaller lettering only where the figure gets much lower
                    best = sheets
    return best or tall


def _clear(sheets: list[Sheet], known: Counter) -> bool:
    """Whether no text lies on a text or a line that it kept clear of in the project."""
    from .control.check import check
    return not sum((Counter(check(s.table, s.profile).geometry.clashes) for s in sheets), Counter()) - known


def _structure(control: dict) -> dict | None:
    """The signal graph of the drawing (``loose_structure``), or None where a line of it cannot be followed."""
    from .control.arrange import loose_structure
    try:
        structure, _, problems = loose_structure(control)
    except (ValueError, KeyError, TypeError):
        return None
    return None if problems else structure


def _chains(control: dict, structure: dict) -> list[list[str]]:
    """Block ids of each chain (blocks joined by lines), in the order of the drawing: top to bottom, left to right."""
    order = [b["id"] for b in control["blocks"]]
    parent = {i: i for i in order}

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for link in structure["links"]:
        parent[find(link["from"].split(".", 1)[0])] = find(link["to"].split(".", 1)[0])
    groups: dict[str, list[str]] = {}
    for i in order:
        groups.setdefault(find(i), []).append(i)
    at = {b["id"]: b.get("at") or b.get("pole") or [0, 0] for b in control["blocks"]}
    return sorted(groups.values(), key=lambda ids: (-round(max(at[i][1] for i in ids), 1), min(at[i][0] for i in ids)))


def _panels(control: dict, chains: list[list[str]]) -> list[int] | None:
    """The tinted panel each chain stands on (index of the region), or None when the drawing has none that hold whole chains."""
    held = [set(r.get("members") or _inside(control, r)) for r in control.get("regions") or []]
    out = []
    for ids in chains:
        on = [i for i, members in enumerate(held) if members & set(ids)]
        if len(on) != 1 or not set(ids) <= held[on[0]]:
            return None
        out.append(on[0])
    return out if held else None


def _inside(control: dict, region: dict) -> list[str]:
    """Blocks whose middle stands on a region that does not name its members."""
    if not (region.get("from") and region.get("to")):
        return []
    (x0, x1), (y0, y1) = (sorted((region["from"][n], region["to"][n])) for n in (0, 1))
    at = {b["id"]: b.get("at") or b.get("pole") for b in control["blocks"]}
    return [bid for bid, p in at.items() if p and x0 <= p[0] <= x1 and y0 <= p[1] <= y1]


def _sources(report) -> list[tuple | None]:
    """(block, port, offset) each line of a checked drawing comes from, followed through the lines it branches off; None
    where it starts at nothing."""
    from .control.check import _on_path
    links, paths = report.diagram.links, report.geometry.paths

    def source(i, seen=frozenset()):
        start = links[i].start
        if start.block is not None:
            return start.block, start.port, start.offset or 0
        ways = (source(j, seen | {i}) for j, path in enumerate(paths)
                if j != i and j not in seen and path and paths[i] and _on_path(paths[i][0], path))
        return next(filter(None, ways), None)
    return [source(i) for i in range(len(links))]


def _parts(control: dict, chains: list[list[str]], drawn) -> list[dict]:
    """Every chain as a control table of its own, its layout units turned into the centimetres it is drawn with.
    ``drawn``: the report of the drawing."""
    from .control.arrange import _scale_table
    scale, chain = drawn.geometry.s, {bid: n for n, ids in enumerate(chains) for bid in ids}
    links = [chain[(source or (k.end.block,))[0]] for source, k in zip(_sources(drawn), drawn.diagram.links)]
    texts = _texts_of(control, chains, links, drawn)
    out = []
    for n, ids in enumerate(chains):
        keep, own, words = set(ids), [x for x, c in zip(control["links"], links) if c == n], texts[n]
        part = {"kind": "control", "name": "chain", "links": deepcopy(own), "regions": [], "texts": deepcopy(words),
                "blocks": [deepcopy({k: v for k, v in b.items() if k != "reads"}) for b in control["blocks"] if b["id"] in keep],
                "functions": {k: deepcopy(v) for k, v in (control.get("functions") or {}).items() if k in keep}}
        if control.get("figure"):
            part["figure"] = deepcopy(control["figure"])
        _scale_table(part, scale, part["functions"])
        for text in part["texts"]:
            text["at"] = [round(v * scale, 6) for v in text["at"]]
        out.append(part)
    return out


def _texts_of(control: dict, chains: list[list[str]], links: list[int], drawn) -> list[list[dict]]:
    """The free texts of the drawing, each with the chain of the block or of the free end of a line it is next to."""
    from .control.tighten import _nearest
    owner = {bid: n for n, ids in enumerate(chains) for bid in ids}
    out: list[list[dict]] = [[] for _ in chains]
    for text in control.get("texts") or []:
        kind, which, *_ = _nearest(text["at"], drawn.diagram, drawn.geometry)
        out[owner[which] if kind == "b" else links[which]].append(text)
    return out


def _close(part: dict, factor: float, wide: bool, panels: bool, known: Counter) -> _Cell | None:
    """One chain closed up to the width of a column or of the page, or None when it stays wider or fails its checks."""
    from .control.arrange import layout_issues
    from .control.check import check, extent
    from .control.tighten import tighten
    prof = page("ieee-double" if wide else "ieee-single", factor)
    room = prof.width_cm - (2 * PAD / factor if panels else 0) - .02
    for aligned in (True, False):
        table = tighten(part, prof, room, aligned=aligned)
        if table is None:
            continue
        report = check(table, prof, 1.0)
        if report.ok and not layout_issues(report, prof, automatic=False) and not _more(report, known):
            box = extent(report.diagram, report.geometry, prof)
            return _Cell(table, (box.x0, box.x1, box.y0, box.y1))
    return None


@dataclass
class _Cell:
    table: dict                 # in printed-page units: 1 unit = 1 cm of the drawing
    box: tuple                  # x0, x1, y0, y1 of everything it prints

    @property
    def width(self): return self.box[1] - self.box[0]

    @property
    def height(self): return self.box[3] - self.box[2]


def _in_step(cells: list[_Cell], prof: Profile) -> list[_Cell]:
    """Chains built alike (two protections, one loop a phase) with their blocks under each other: closed up one by one, a
    longer threshold in one of them moves everything behind it by a millimetre."""
    from .control.arrange import layout_issues
    from .control.check import check, extent
    groups: dict = {}
    for i, cell in enumerate(cells):
        groups.setdefault(_build(cell.table), []).append(i)
    out = list(cells)
    for members in (m for m in groups.values() if len(m) > 1):
        for lead in sorted(members, key=lambda i: -cells[i].width):
            made = {}
            for i in members:
                table = _abscissas(cells[i].table, cells[lead].table)
                report = check(table, prof, 1.0)
                if not report.ok or layout_issues(report, prof, automatic=False):
                    break
                box = extent(report.diagram, report.geometry, prof)
                made[i] = _Cell(table, (box.x0, box.x1, box.y0, box.y1))
            if len(made) == len(members):       # one common left and right edge, so that they are also placed alike
                x0, x1 = min(c.box[0] for c in made.values()), max(c.box[1] for c in made.values())
                for i, c in made.items():
                    out[i] = _Cell(c.table, (x0, x1, *c.box[2:]))
                break
    return out


def _build(table: dict) -> str:
    """What two chains have in common when they are built alike: their blocks in order and the lines between them."""
    order = {b["id"]: str(n) for n, b in enumerate(table["blocks"])}

    def end(v):
        if not isinstance(v, str):
            return "free"
        block, _, port = v.partition(".")
        return f"{order.get(block, block)}.{port}"
    return json.dumps([[(b.get("type"), "" if b.get("type") == "tag" else b.get("size")) for b in table["blocks"]],
                       [(end(k.get("from")), end(k.get("to")), len(k.get("via") or [])) for k in table["links"]], len(table["texts"])])


def _abscissas(table: dict, lead: dict) -> dict:
    """``table`` with every x taken from the chain ``lead``, which is built alike."""
    out = deepcopy(table)
    for mine, theirs in ((out["blocks"], lead["blocks"]), (out["texts"], lead["texts"])):
        for a, b in zip(mine, theirs):
            for key in ("at", "pole"):
                if isinstance(a.get(key), list) and isinstance(b.get(key), list):
                    a[key] = [b[key][0], a[key][1]]
    for a, b in zip(out["links"], lead["links"]):
        for key in ("from", "to"):
            if isinstance(a.get(key), list):
                a[key] = [b[key][0], a[key][1]]
        if a.get("via"):
            a["via"] = [[q[0], p[1]] for p, q in zip(a["via"], b["via"])]
    return out


def _rows(cells: list, width: float, gap: float) -> list[list]:
    """Chains in rows: one narrow enough to stand beside the one before it does."""
    rows: list[list] = []
    for cell in cells:
        if rows and rows[-1][-1][0] == cell[0] and sum(c[1].width + gap for c in rows[-1]) + cell[1].width <= width + 1e-6:
            rows[-1].append(cell)
        else:
            rows.append([cell])
    return rows


def _assemble(control: dict, cells: list[_Cell], wide: list[bool], panels: list[int] | None, factor: float,
              across: bool = False) -> tuple[float, list[Sheet]]:
    """(printed height, figures) of the chains on their panels: in one column, or ``across`` the page with the ``wide``
    ones on top and the others in two columns of about the same height below."""
    pad, gap = PAD / factor if panels else 0, GAP / factor
    column, whole = page("ieee-single", factor), page("ieee-double", factor)
    named = [(panels[n] if panels else 0, cell) for n, cell in enumerate(cells)]

    def stack(items, width):
        """(height, [(panel, rows, height)]) of the chains in a column."""
        blocks: list = []
        for row in _rows(items, width - 2 * pad, gap):
            if panels and blocks and blocks[-1][0] == row[0][0]:
                blocks[-1][1].append(row)
            else:
                blocks.append((row[0][0], [row]))
        tall = [2 * pad + sum(max(c.height for _, c in r) for r in rows) + gap * (len(rows) - 1) for _, rows in blocks]
        return sum(tall) + gap * (len(blocks) - 1), [(p, rows, h) for (p, rows), h in zip(blocks, tall)]

    if not across:
        height, blocks = stack(named, column.width_cm)
        made = _compose(control, [(0.0, 0.0, column.width_cm, blocks)], pad, gap, column)
        return height * factor, [Sheet(made, column, factor, False, _height(made, column) * factor, True)] if made else []
    between = COLUMN_GAP / factor
    side = (whole.width_cm - between) / 2
    long = [x for x, w in zip(named, wide) if w]
    rest = [x for x, w in zip(named, wide) if not w]
    room, sheets, total = PAGE_CM / factor, [], 0.0
    while long or rest:
        areas, top = [], 0.0
        if long:                                # as many of the wide ones as a page holds
            n = next((n for n in range(len(long), 0, -1) if stack(long[:n], whole.width_cm)[0] <= room), 0)
            if not n:
                return 0.0, []                  # one chain is taller than a page
            width, (height, blocks) = whole.width_cm, stack(long[:n], whole.width_cm)
            own = max(c.width for _, c in long[:n]) + 2 * pad
            spare = whole.width_cm - own - between
            chosen: list = []                   # short chains fill the space beside them
            for x in rest:
                if x[1].width <= spare - 2 * pad and stack([*chosen, x], spare)[0] <= height:
                    chosen.append(x)
            if chosen:
                width = own
                areas.append((own + between, 0.0, spare, stack(chosen, spare)[1]))
                rest = [x for x in rest if not any(x is c for c in chosen)]
            areas.insert(0, (0.0, 0.0, width, blocks))
            top, long = height + gap, long[n:]
        if rest and not long:
            left, right = _balanced(rest, lambda items: stack(items, side)[0] if items else 0.0, room - top)
            if not left and not areas:
                return 0.0, []
            for x, items in ((0.0, left), (side + between, right)):
                if items:
                    areas.append((x, -top, side, stack(items, side)[1]))
            rest = [x for x in rest if not any(x is c for c in (*left, *right))]
        made = _compose(control, areas, pad, gap, whole)
        if made is None:
            return 0.0, []
        sheets.append(Sheet(made, whole, factor, True, _height(made, whole) * factor, True))
        total += sheets[-1].height_cm
    return total, sheets


def _balanced(items: list, height, room: float) -> tuple[list, list]:
    """The chains of the next figure's two columns: as many as fit ``room``, in their order, the taller column as low as
    can be.  Read down the left column and then the right one, or, when that is lower, from one column to the other."""
    for n in range(len(items), 0, -1):
        ways = [(items[:cut], items[cut:n]) for cut in range(1, n + 1)]
        left, right = [], []
        for x in items[:n]:
            (left if height([*left, x]) <= height([*right, x]) + 1e-6 else right).append(x)
        ways.append((left, right))
        tall = lambda way: max(height(way[0]), height(way[1]))
        best = min(ways[:-1], key=tall)
        if tall(ways[-1]) < .93 * tall(best):
            best = ways[-1]
        if tall(best) <= room:
            return best
    return [], []


def _level(areas: list, gap: float) -> list:
    """Panels that stand side by side end at the same height: those of the shorter stack are made a little taller."""
    tall = lambda blocks: sum(h for *_, h in blocks) + gap * (len(blocks) - 1)
    out = []
    for left, top, width, blocks in areas:
        spare = max(tall(b) for _, y, _, b in areas if y == top) - tall(blocks)
        out.append((left, top, width, [(p, rows, h + spare / len(blocks)) for p, rows, h in blocks]))
    return out


def _compose(control: dict, areas: list, pad: float, gap: float, prof: Profile) -> dict | None:
    """One control table of chains placed in ``areas`` (left, top, width, panels), checked; None when it does not pass."""
    from .control.arrange import _restore_reads, _shift, layout_issues
    from .control.check import check
    table = {k: deepcopy(v) for k, v in control.items() if k not in ("blocks", "links", "regions", "texts", "control_ai", "profile")}
    table.update(blocks=[], links=[], regions=[], texts=[])
    functions = deepcopy(table.get("functions") or {})
    for left, top, width, blocks in _level(areas, gap) if pad else areas:
        y = top
        for panel, rows, height in blocks:
            inside = sum(max(c.height for _, c in row) for row in rows) + gap * (len(rows) - 1)
            members, at = [], y - (height - inside) / 2
            for row in rows:
                tall, spare = max(c.height for _, c in row), width - 2 * pad - sum(c.width for _, c in row)
                x = left + pad
                between = spare / (len(row) - 1) if len(row) > 1 else 0
                for _, cell in row:
                    piece = deepcopy(cell.table)
                    _shift(piece, x - cell.box[0], at - (tall - cell.height) / 2 - cell.box[3])
                    table["blocks"] += piece["blocks"]
                    table["links"] += piece["links"]
                    for text in piece["texts"]:
                        text["at"] = [round(text["at"][0] + x - cell.box[0], 6), round(text["at"][1] + at - (tall - cell.height) / 2 - cell.box[3], 6)]
                    table["texts"] += piece["texts"]
                    functions.update(piece["functions"])
                    members += [b["id"] for b in piece["blocks"]]
                    x += cell.width + between
                at -= tall + gap
            if pad:
                look = {k: v for k, v in control["regions"][panel].items() if k not in ("from", "to", "fit", "members")}
                table["regions"].append({**look, "from": [round(left, 4), round(y - height, 4)], "to": [round(left + width, 4), round(y, 4)],
                                         "members": members})
            y -= height + gap
    if functions:
        table["functions"] = functions
    if not table["texts"]:
        table.pop("texts")
    # what ``reads`` repeats may stand in another chain, or in another figure of the same controller
    ids = {b["id"] for b in table["blocks"]}
    names = {b["id"]: b["reads"] for b in control["blocks"] if b.get("reads") and b["id"] in ids and b["reads"].split(".", 1)[0] in ids}
    _restore_reads(table, names, control.get("functions") or {})
    if len(ids) < len(control["blocks"]):
        if table.get("functions"):
            table["functions"] = {k: v for k, v in table["functions"].items() if k in ids}
        for section in ("code", "loop", "circuit"):
            table.pop(section, None)
    report = check(table, prof)
    return table if report.ok and not layout_issues(report, prof, automatic=False) else None


def same(control: dict, sheets: list[Sheet]) -> bool:
    """Whether the figures show the controller of the project: the same blocks with the same text and switches at the same
    contact, joined the same way, every signal name on its own line and every free text beside what it stood beside.  A line
    drawn as a name at both ends counts as the line.  Not the same where the lines of a drawing cannot be followed."""
    from .control.house import graph_key
    tables = [_lines_for_names(s.table) for s in sheets]
    drawn = _lines_for_names(control)
    if Counter(_content(b) for t in tables for b in t["blocks"]) != Counter(map(_content, drawn["blocks"])):
        return False
    keys, whole = [graph_key(t) for t in tables], graph_key(drawn)
    if whole is None or None in keys or any(frozenset().union(*(k[i] for k in keys)) != whole[i] for i in range(3)):
        return False
    before = _named(control, get_profile("ieee-double"))
    after = [_named(s.table, s.profile) for s in sheets]
    if before is None or None in after or Counter(before[0]) != sum((Counter(names) for names, _ in after), Counter()):
        return False
    left = [t for _, texts in after for t in texts]
    for text, beside in before[1]:
        mine = next((t for t in left if t[0] == text and t[1] & beside), None)
        if mine is None:
            return False
        left.remove(mine)
    return not left


def _content(b: dict) -> str:
    """What a block says, without its place, size and look."""
    throws = b.get("throws") or {}
    stood, between = stands(b) if throws else (None, None)
    return json.dumps([b["id"], *(b.get(k) for k in ("type", "text", "label", "shape", "point", "index", "stack", "toggle", "select")),
                       list((b.get("port_labels") or {}).values()), list((b.get("signs") or {}).values()) if b.get("type") == "compare" else 0,
                       sorted(throws), stood, sorted(between or ())], ensure_ascii=False, default=str)


def _named(table: dict, prof: Profile) -> tuple[list, list] | None:
    """([(line, its label)], [(free text, what it stands beside)]) of a drawing; a line is known by the port it comes from and
    the port it enters.  None where a line comes from nowhere."""
    from .control.ai_structure import endpoint
    from .control.check import check
    report = check(table, prof)
    dia, geom = report.diagram, report.geometry
    here = {b["id"] for b in table["blocks"]}
    reads = {b["id"]: endpoint(b["reads"]) for b in table["blocks"] if b.get("reads") and b["reads"].split(".", 1)[0] in here}
    ends = [(a and reads.get(a[0], a), (k.end.block, k.end.port, k.end.offset or 0) if k.end.block is not None else None)
            for a, k in zip(_sources(report), dia.links)]
    if any(a is None for a, _ in ends):
        return None
    used: dict = {}
    for end in (e for pair in ends for e in pair if e):
        used.setdefault(end[:2], set()).add(round(end[2], 4))       # a port is known by its order on its side: a drawing is scaled
    port = lambda e: e and (*e[:2], sorted(used[e[:2]]).index(round(e[2], 4)))
    lines = [(port(a), port(b)) for a, b in ends]
    names = [(lines[i], k.label, str(k.wires)) for i, k in enumerate(dia.links) if k.label or k.wires]
    own, texts = {t.name: t.text for t in dia.texts}, []
    for lb in geom.labels:
        if lb.owner in own:
            away = {("b", bid): _apart(lb.box, (b.x0, b.y0, b.x1, b.y1)) for bid, b in geom.bodies.items()}
            for line, path in zip(lines, geom.paths):
                near = min(_apart(lb.box, [f(p[n], q[n]) * geom.s for f in (min, max) for n in (0, 1)]) for p, q in zip(path, path[1:]))
                away["l", line] = min(near, away.get(("l", line), near))
            texts.append((own[lb.owner], frozenset(k for k, d in away.items() if d <= min(away.values()) + .05)))
    return names, texts


def _apart(box, other) -> float:
    """cm between two boxes (x0, y0, x1, y1); a straight run is one without width."""
    x0, y0, x1, y1 = other
    return math.hypot(max(x0 - box.x1, box.x0 - x1, 0), max(y0 - box.y1, box.y0 - y1, 0))


def _lines_for_names(table: dict) -> dict:
    """``table`` with every name that repeats a signal (``reads``) replaced by a line from that signal."""
    here = {b["id"] for b in table["blocks"]}
    reads = {b["id"]: b["reads"] for b in table["blocks"] if b.get("reads") and b["reads"].split(".", 1)[0] in here}
    links = []
    for link in table["links"]:
        source = link["from"].split(".", 1)[0] if isinstance(link.get("from"), str) else None
        links.append({k: v for k, v in {**link, "from": reads[source]}.items() if k != "via"} if source in reads else link)
    return {**table, "blocks": [b for b in table["blocks"] if b["id"] not in reads], "links": links}


# ---- circuit and controller in one figure ---------------------------------------------------------------
ROOMY_PT = 6.8      # a controller that needs smaller lettering in one column by itself has no room for a circuit beside its lines


class Apart(ValueError):
    """Why circuit and controller stay two figures."""


def combined(raw: dict, control: dict, folder: Path) -> str:
    """The document of circuit and controller in one figure, in the style of the program, for one column of a paper: only
    when every measured signal really runs from the circuit to its block and the lettering stays readable there.
    ``control``: the controller read from the project; ``folder``: scratch space."""
    from . import drawing_style as ds
    from .compile import CompileError, build
    from .paper_figures import one_column
    from .style_figure import _draw
    alone = fit(control)
    if len(alone) > 1 or alone[0].wide or alone[0].lettering_pt < ROOMY_PT - .05:
        raise Apart("控制图单独放进一栏就已经排满，和主电路合成一张要占两栏")
    table = deepcopy(raw)
    table["closed_loop"]["control"] = deepcopy(closed(control))
    try:
        sheet, _ = _draw(table, "system", ds.load(ds.house()), {}, "en", None, "")
        signals = sheet.trace["signals"]
        by_name = sorted(n for n, s in signals.items() if s.named or not s.lines)
        if by_name:
            raise Apart(f"自动排的合成图里 {'、'.join(by_name)} 只能在两端写名称，连不成线")
        if not signals or any("不连线" in n or "没有连线" in n for n in sheet.notes):
            raise Apart("控制图有输入对不到主电路的测量点，合成一张图也连不成线")
        pdf = build(sheet.tex, folder, "combined", ("pdf",))["pdf"]
    except Apart:
        raise
    except (ValueError, CompileError) as exc:       # refusals of the figure, its style table and its controller
        raise Apart(f"自动排不出合成图：{str(exc).splitlines()[0][:160]}") from exc
    if not one_column(pdf):             # the page reduces it to the column
        raise Apart("自动排的合成图放进一栏字会小于 6 pt，或者太高")
    return sheet.tex
