"""Accents on the control figure of a paper: the way of the regulated quantity to the gates, and what a load step does to it.

The way is read from the drawing itself: from the measurement of the outermost loop through its regulators to the gate signals.
Small curves and rising arrows come from a finished record with a load step; without one only the way is drawn."""
from __future__ import annotations

from collections import defaultdict
import math

from .figure_accents import Accents, Field, _around, _n, _p, _thinned, ink, text
from .geometry import region_rect, text_size

WAY_PT = 1.35
GLOW = ((9.0, .12), (7.2, .17), (5.4, .24), (3.8, .36))
RISES = .05                 # of its value: a smaller change after the step gets no arrow


def _darker(color: str, k: float = .78) -> str:
    return "#" + "".join(f"{round(int(color[i:i + 2], 16) * k):02x}" for i in (1, 3, 5))


def _on(p, path) -> bool:
    for a, b in zip(path, path[1:]):
        long = math.dist(a, b)
        if long and abs(math.dist(a, p) + math.dist(p, b) - long) < 1e-4:
            return True
    return False


def arrows(report) -> list[tuple[str | None, str | None]]:
    """(from block, to block) of every link, a branch counted from the block its line starts at."""
    links, paths = report.diagram.links, report.geometry.paths
    first = [lk.start.block for lk in links]
    for _ in range(4):
        for i, lk in enumerate(links):
            if first[i] is None and paths[i]:
                first[i] = next((first[j] for j, path in enumerate(paths) if j != i and path and first[j] and _on(paths[i][0], path)), None)
    return [(a, lk.end.block) for a, lk in zip(first, links)]


def main_way(report, closed_loop: dict, whole=None) -> tuple[list[int], list[str]]:
    """(links of this drawing on the way from the outermost regulated measurement to the gate signals, the blocks of that
    measurement).  ``whole``: the report of the complete controller, whose net labels say which chains belong together; a
    drawing closed up or split over two figures no longer does."""
    whole = whole or report
    read = {k for k, v in (closed_loop.get("inputs") or {}).items() if isinstance(v, dict) and v.get("probe")}

    def lines(drawn) -> dict[int, tuple[str, str | None]]:
        """link -> (from block, to block), without angles: they turn the frame of the other signals, no loop regulates them."""
        ends, links, held = arrows(drawn), drawn.diagram.links, {b.id for b in drawn.diagram.blocks}
        found = {i: end for i, end in enumerate(ends) if links[i].dash == "solid" and end[0] in held and end[0] not in turns}
        angles = {a for i, (a, _) in found.items() if r"\theta" in (links[i].label or "")}
        return {i: end for i, end in found.items() if end[0] not in angles}

    blocks = {b.id: b for b in whole.diagram.blocks}
    turns = {b.id for b in whole.diagram.blocks if b.type == "tag" and r"\theta" in (b.text or "")}
    all_lines, out = lines(whole), defaultdict(list)
    for a, b in all_lines.values():
        out[a].append(b)
    labels = {b.id: b.reads.block for b in whole.diagram.blocks if b.reads is not None and b.id not in turns}
    for label, source in labels.items():
        out[source].append(label)

    def ahead(start, stop=()):
        seen, todo = {start}, [start]
        while todo:
            for b in out[todo.pop()]:
                if b is not None and b not in seen:
                    seen.add(b)
                    if b not in stop:
                        todo.append(b)
        return seen
    # a gate signal leaves the figure on an open line behind the block that closed_loop.outputs names, or enters the power stage
    driving = {d for ref in closed_loop.get("outputs") or {} if (d := str(ref).split(".")[0]) in blocks}
    behind = {q for d in driving for q in ahead(d, read)} - read

    def gate(a, b, link) -> bool:
        return a in behind and (b in read or b is None and not (link.label or "").startswith("Disable"))
    last = {a for i, (a, b) in all_lines.items() if gate(a, b, whole.diagram.links[i])}
    if not last:
        return [], []

    def sums(start) -> int:
        """Comparisons with a setpoint on the longest way from a measurement to a gate."""
        best, todo = 0, [(start, 0, frozenset((start,)))]
        for _ in range(4000):
            if not todo:
                break
            at, n, seen = todo.pop()
            if at in last:
                best = max(best, n)
            todo += [(b, n + (blocks[b].type == "sum"), seen | {b}) for b in out[at] if b in blocks and b not in seen]
        return best
    scored = {b: sums(b) for b in blocks if b in read or blocks[b].type == "tag" and blocks[b].style == "meas"}
    most = max(scored.values(), default=0)
    if not most:
        return [], []
    starts = [b for b, n in scored.items() if n == most]
    reached = {q for b in starts for q in ahead(b)}
    to_gate = {b for b in reached if ahead(b) & last}
    # an open line on the way carries the name of a net label that goes on with it
    named = {(source, blocks[label].text) for label, source in labels.items() if label in to_gate}
    links = report.diagram.links
    way = [i for i, (a, b) in sorted(lines(report).items())
           if a in to_gate and (b in to_gate or gate(a, b, links[i]) or b is None and (a, links[i].label) in named)]
    here = {b.id for b in report.diagram.blocks}
    return way, [b for b in starts if b in here]


def complete(closed_loop: dict, table: dict, profile):
    """The report of the controller as the project holds it, or None where it is not the one ``table`` was drawn from."""
    from .control.check import check
    control = closed_loop.get("control")
    if not isinstance(control, dict) or not {b["id"] for b in table["blocks"]} <= {b.get("id") for b in control.get("blocks") or []}:
        return None
    report = check(control, profile)
    return report if report.diagram is not None and report.geometry is not None else None


class Control:
    def __init__(self, report, prof, preset, factor: float):
        g = report.geometry
        self.report, self.prof, self.tones, self.s = report, prof, preset.tones, g.s
        self.note_pt = max(6.05 / factor, .95 * prof.font_pt)
        cm = lambda p: (p[0] * g.s, p[1] * g.s)
        lines = [(cm(p), cm(q)) for path in g.paths if path for p, q in zip(path, path[1:])]
        boxes = [b for k, b in g.bodies.items() if report.diagram.blocks and b is not None] + [lb.box for lb in g.labels]
        self.regions = []
        for r in report.diagram.regions:
            rect = region_rect(r, g.scale, 0)
            self.regions.append(rect)
            corners = [(rect.x0, rect.y0), (rect.x1, rect.y0), (rect.x1, rect.y1), (rect.x0, rect.y1)]
            lines += list(zip(corners, corners[1:] + corners[:1]))
        self.field, self.out = Field(boxes, lines), Accents()

    def way(self, links: list[int]) -> None:
        paths = [[(p[0] * self.s, p[1] * self.s) for p in self.report.geometry.paths[i]] for i in links]
        tone = self.tones[2].line
        strokes = " ".join(" -- ".join(map(_p, path)) for path in paths)
        self.out.under += [rf"\draw[{ink(tone)}, opacity={o}, line width={w}pt, line cap=round, line join=round] {strokes};" for w, o in GLOW]
        dark = ink(_darker(tone))
        self.out.runs += [rf"\draw[{dark}, line width={WAY_PT}pt, -{{Stealth[length=.21cm, width=.18cm]}}] {' -- '.join(map(_p, path))};" for path in paths]

    def _wave(self, curve, x, y, w, h) -> None:
        low, high = min(curve), max(curve)
        n, size = len(curve) - 1, (high - low) or 1
        shape = _thinned([(k / n, (v - low) / size) for k, v in enumerate(curve)], .008)
        self.out.over.append(rf"\draw[{ink(self.tones[1].line)}, line width=1.25pt, line join=round] " + " -- ".join(_p((x + w * a, y + h * b)) for a, b in shape) + ";")

    def _near(self, w: float, h: float, block: str, far: float):
        """The free window nearest to a block, on the same panel."""
        body = self.report.geometry.bodies[block]
        cx, cy = (body.x0 + body.x1) / 2, (body.y0 + body.y1) / 2
        home = next((r for r in self.regions if r.x0 < cx < r.x1 and r.y0 < cy < r.y1), None)
        best = None
        for x, y in self.field.openings(w, h, clear=.07):
            if home and not (home.x0 < x < home.x1 and home.y0 < y < home.y1):
                continue
            d = max(0.0, abs(x - cx) - w / 2) + max(0.0, abs(y - cy) - h / 2)
            if d <= far and (best is None or d < best[0] - 1e-9):
                best = (d, float(x), float(y))
        return best and best[1:]

    def step(self, block: str, curve, words: tuple[str, str]) -> bool:
        """The regulated quantity at the load step beside its measurement, and what the step was."""
        sizes = [text_size(t.replace(" ", "~"), self.note_pt) for t in words]
        tw, line = max(w for w, _ in sizes), self.note_pt * 1.2 / 28.45
        w, h = 1.15, .66
        for upright in (True, False):
            full = (max(tw, w) + .1, h + 2 * line + .42) if upright else (w + .4 + tw + .1, max(h, 2 * line) + .1)
            at = self._near(*full, block, 2.2)
            if at is None:
                continue
            x, y = at[0] - full[0] / 2 + .05, at[1] - full[1] / 2 + .05
            self._wave(curve, x, y, w, h)
            tip = "-{Stealth[length=.24cm, width=.2cm]}"
            if upright:
                top = y + h + .32
                self.out.over.append(text(r"\\".join(words), (x, top), anchor="south west", size=self.note_pt, more=", align=left"))
                self.out.over.append(rf"\draw[black!72, line width=1.3pt, {tip}] {_p((x + w * .62, top - .05))} to[bend left=38] {_p((x + w * .24, y + h * .62 + .05))};")
            else:
                self.out.over.append(text(r"\\".join(words), (x + w + .4, y + h / 2), anchor="west", size=self.note_pt, more=", align=left"))
                self.out.over.append(rf"\draw[black!72, line width=1.3pt, {tip}] {_p((x + w + .34, y + h * .62))} to[bend right=38] {_p((x + w * .3, y + h * .95))};")
            self.field.take(_around(*at, *full))
            return True
        return False

    def curve(self, block: str, values, name: str) -> bool:
        tw, th = text_size(name, self.note_pt)
        w, h = 1.05, .52
        at = self._near(w + tw + .14, h + .06, block, 1.6)
        if at is None:
            return False
        x, y = at[0] - (w + tw + .14) / 2, at[1] - h / 2
        self.out.over.append(text(name, (x + tw / 2 + .02, y + h * .7), size=self.note_pt))
        self._wave(values, x + tw + .12, y, w, h)
        self.field.take(_around(*at, w + tw + .14, h + .06))
        return True

    def rise(self, block: str, up: bool) -> bool:
        """A small arrow beside a measured quantity: which way it goes after the step."""
        label = next((lb.box for lb in self.report.geometry.labels if lb.owner.split()[0] == block), None) or self.report.geometry.bodies[block]
        y, size = (label.y0 + label.y1) / 2, .32
        for x in (label.x1 + .13, label.x0 - .13):
            if self.field.free(_around(x, y, .16, size), .02):
                a, b = (y - size / 2, y + size / 2) if up else (y + size / 2, y - size / 2)
                self.out.over.append(rf"\draw[{ink(self.tones[1].line)}, line width=1.25pt, -{{Stealth[length=.17cm, width=.16cm]}}] {_p((x, a))} -- {_p((x, b))};")
                self.field.take(_around(x, y, .16, size))
                return True
        return False


def accent(sheet, closed_loop: dict, preset, step: dict | None) -> Accents:
    """The accents of one control figure (``paper_control.Sheet``).  ``step``: ``accent_evidence.of_step``."""
    from .control.check import check
    report = check(sheet.table, sheet.profile)
    painter = Control(report, sheet.profile, preset, sheet.factor)
    way, starts = main_way(report, closed_loop, complete(closed_loop, sheet.table, sheet.profile))
    if not way:
        return painter.out
    painter.way(way)
    painter.out.says.append("The highlighted line is the way of the regulated quantity to the gate signals.")
    if step is None:
        return painter.out
    start = starts[0] if starts else None
    inputs = closed_loop.get("inputs") or {}
    blocks = {b.id: b for b in report.diagram.blocks}
    probe = (inputs.get(start) or {}).get("probe")
    if probe in step["curves"]:
        words = ("Load step", f"{step['from']} to {step['to']}")
        if painter.step(start, step["curves"][probe], words):
            painter.out.says.append("The small curves are the simulated response to the load step.")
        else:
            painter.out.left_out.append("负载突变的小波形和说明（控制图里没有空地方）")
    ends = arrows(report)
    on_way = {b for i in way for b in ends[i] if b}
    drawn = False
    sensed = {label: name for out in (closed_loop.get("outputs") or {}).values() if isinstance(out, dict) for name, label in (out.get("sense_labels") or {}).items()}
    for i, (a, b) in enumerate(ends):
        if i in way or a is None or b not in on_way or blocks[a].type != "tag" or blocks[a].style != "meas":
            continue
        name = (inputs.get(a) or {}).get("probe") or sensed.get(blocks[a].text)
        change = step["changes"].get(name)
        if change is None or abs(change) < RISES:
            continue
        painter.rise(a, change > 0)
        if not drawn and name in step["curves"]:
            drawn = painter.curve(a, step["curves"][name], blocks[a].text or "")
    return painter.out


def into(tex: str, accents: Accents) -> str:
    """The emitted control figure with its accents."""
    scope = lambda lines: "\\begin{scope}[x=1cm, y=1cm]\n" + "\n".join(lines) + "\n\\end{scope}\n" if lines else ""
    mark = "% ---- links ----"
    if tex.count(mark) != 1:
        raise ValueError(f"no single {mark!r} in the drawing")
    tex = tex.replace(mark, scope(accents.under) + mark)
    # the heavy lines over the thin ones, under dots, blocks and texts
    first = tex.index("% ---- ", tex.index(mark) + len(mark))
    tex = tex[:first] + scope(accents.runs) + tex[first:]
    head, _, tail = tex.rpartition(r"\end{tikzpicture}")
    return head + scope(accents.over) + r"\end{tikzpicture}" + tail
