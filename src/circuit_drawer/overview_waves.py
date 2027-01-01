"""Waveforms of an overview page, the way papers set them: framed axes with common left and right edges, the name of a
curve written at the curve, one time axis under each figure.

The samples, their thinning, ticks and colours are those of every other waveform figure (``waveforms``); this module only
sets them at the width and height the page gives.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re

from .geometry import has_wide, text_size

PT_CM = 2.54 / 72.27
GAP_CM = .16              # between two axes of one figure
TOP_CM = .06
TICKS_CM = .06            # numbers this far from the axis
NAME_AIR = .05            # between a name and any curve
HEADROOM = (0, .1, .2, .3, .42)       # how much higher an axis may get to make room for the names of its curves
BINS = 240
WORDS = {"V": ("电压", "Voltage"), "A": ("电流", "Current"), "W": ("功率", "Power"), "": ("幅值", "Amplitude"), "1": ("幅值", "Amplitude")}
GRID = "#e3e5e8"


def width_of(text: str, pt: float) -> float:
    return text_size(text.replace(r"$\mu$", "u"), pt)[0]


def minus(number: str) -> str:
    return "$-$" + number[1:] if number.startswith("-") else number


# ---- one name for several curves --------------------------------------------------------------------------
def family(labels: list[str], unit: str, zh: bool) -> str:
    """``$i_{L1}$, $i_{L2}$, $i_{L3}$`` -> ``$i_{L}$``; quantities without a common stem go by what they are."""
    found = [re.fullmatch(r"\$([^_$]+)(?:_(?:\{(.+)\}|(\S)))?\$", t.strip()) for t in labels]
    if all(found) and len({m[1] for m in found}) == 1:
        subs = [m[2] or m[3] or "" for m in found]
        stem = subs[0]
        while stem and not all(s.startswith(stem) for s in subs):
            stem = stem[:-1]
        stem = stem.rstrip(", ")
        if stem.count("{") == stem.count("}") and not stem.endswith("\\") and not re.search(r"\\[A-Za-z]*$", stem):
            return f"${found[0][1]}_{{{stem}}}$" if stem else f"${found[0][1]}$"
        return f"${found[0][1]}$"
    return WORDS.get(unit, WORDS[""])[not zh]


# ---- names at their curves -----------------------------------------------------------------------------------
def _envelope(channel: dict, left: float, right: float) -> list[tuple[float, float]]:
    """Lowest and highest value of the curve in each of BINS slices of the window."""
    lo, hi = [math.inf] * BINS, [-math.inf] * BINS
    at = lambda t: (t - left) / (right - left) * BINS

    def mark(k, v):
        if 0 <= k < BINS:
            lo[k], hi[k] = min(lo[k], v), max(hi[k], v)
    points = channel["points"]
    for (t0, v0), (t1, v1) in zip(points, points[1:]):
        a, b = at(t0), at(t1)
        if b < 0 or a > BINS:
            continue
        for k in range(max(int(a), 0), min(int(b), BINS - 1) + 1):
            for edge in (max(a, k), min(b, k + 1)):
                mark(k, v0 if b == a else v0 + (v1 - v0) * (edge - a) / (b - a))
        if b == a:
            mark(int(a), v1)
    for band in channel.get("bands", ()):
        for t, v in band:
            mark(int(at(t)), v)
    known = [k for k in range(BINS) if lo[k] <= hi[k]]
    for k in range(BINS):                    # a slice without a point has the value next to it
        if lo[k] > hi[k] and known:
            near = min(known, key=lambda j: abs(j - k))
            lo[k], hi[k] = lo[near], hi[near]
    return list(zip(lo, hi))


def _names(group: list[dict], edges: list, lo: float, hi: float, width: float, height: float, pt: float) -> list[dict] | None:
    """Where the name of every curve stands: over or under a stretch of its own curve, clear of all others."""
    y = lambda v: (v - lo) / (hi - lo) * height
    tall = pt * PT_CM * 1.05
    sizes = [width_of(c["label"], pt) + .04 for c in group]
    spots = []
    for n, (channel, size) in enumerate(zip(group, sizes)):
        need = max(1, math.ceil(size / width * BINS))
        own, found = edges[n], []
        for k in range(2, BINS - need - 2, 2):
            over = range(k, k + need)
            top, low = max(y(own[j][1]) for j in over), min(y(own[j][0]) for j in over)
            for up, base in ((True, top + NAME_AIR), (False, low - NAME_AIR - tall)):
                if base < .03 or base + tall > height - .03:
                    continue
                room = min((max(y(edges[m][j][0]) - base - tall, base - y(edges[m][j][1])) for m in range(len(group)) if m != n for j in over),
                           default=9.0)
                if room < NAME_AIR + .02:
                    continue
                middle = k + need // 2
                off = (base - y(own[middle][1])) if up else (y(own[middle][0]) - base - tall)
                if off > min(.3, room - .02):           # nearer to another curve than to its own
                    continue
                found.append((off + (0 if up else .06) - min(room, .4) * .1, (k + need / 2) / BINS * width, base, size))
        spots.append(sorted(found))
    chosen: list = []
    for n in sorted(range(len(group)), key=lambda n: len(spots[n])):
        # the names of one axis look best at one height
        level = [c[2][2] for c in chosen]
        ranked = sorted(spots[n], key=lambda s: s[0] + (.5 * min(abs(s[2] - b) for b in level) if level else 0))
        hit = next((s for s in ranked if all(abs(s[1] - o[1]) > (s[3] + o[3]) / 2 + .1 or abs(s[2] - o[2]) > tall + .04 for _, _, o in chosen)), None)
        if hit is None:
            return None
        chosen.append((n, group[n], hit))
    return [{"text": c["label"], "color": c["color"], "at": [s[1], s[2] + tall / 2]} for _, c, s in sorted(chosen, key=lambda c: c[0])]


# ---- one figure ---------------------------------------------------------------------------------------------------
@dataclass
class Wave:
    """One waveform figure of the page before its size is known."""
    index: int
    cfg: dict
    groups: list[list[dict]]
    caption: str
    point: str
    simulated: bool
    zh: bool
    mark: str = ""
    names: list[str] = field(default_factory=list)       # of the operating modes

    @property
    def rows(self) -> int:
        return len(self.groups)

    def titles(self) -> list[str]:
        out = []
        for group in self.groups:
            unit = group[0].get("unit", "")
            name = group[0]["label"] if len(group) == 1 else family([c["label"] for c in group], unit, self.zh)
            out.append(name + (f" [{unit}]" if unit not in ("", "1") else ""))
        return out

    def left(self, pt: float) -> float:
        """Room the numbers and titles need left of the axes."""
        ticks = max((width_of(label, pt) for g in self.groups for label in g[0]["axis"]["labels"]), default=0)
        return ticks + TICKS_CM + pt * PT_CM * 1.6 + .08

    def right(self, pt: float) -> float:
        """Room the last number of the time axis needs beyond the frame."""
        from .waveforms import nice_ticks, tick_label
        factor, origin, _ = _seconds(self.cfg, self.zh)
        a, b = self.cfg["window"]
        times = nice_ticks((a - origin) / factor, (b - origin) / factor, 5)
        beyond = width_of(tick_label(times[-1], times), pt) / 2 if times and times[-1] * factor + origin > b - .04 * (b - a) else 0
        return max(.03, beyond + .01)

    def head(self, pt: float) -> float:
        """Room over the first axis: the marks t0, t1 ... of a window that is divided."""
        return TOP_CM + (pt * PT_CM * 1.25 if self.marked else 0)

    @property
    def marked(self) -> bool:
        return len(self.cfg["boundaries"]) > 2 or any(self.cfg["intervals"])

    def foot(self, pt: float) -> float:
        """Numbers and name of the time axis."""
        return pt * PT_CM * (2.55 + (1.25 if self.mark else 0)) + .06

    def fixed(self, pt: float) -> float:
        return self.head(pt) + self.foot(pt) + GAP_CM * (self.rows - 1)

    def least(self, pt: float) -> float:
        """Smallest height of one axis: its title has to fit beside it."""
        return max(max(width_of(t, pt) for t in self.titles()) - GAP_CM, 1.0)


PROCESSED = re.compile(r"\\(?:bar|overline|hat|widehat|tilde|widetilde|langle)(?![A-Za-z])")
GREEK = {"alpha", "beta", "gamma", "delta", "theta", "phi", "psi", "omega", "lambda", "tau"}


def lettered(label: str, name: str | None, upright: bool) -> str:
    """A plain ``i_L1`` as the circuit writes its own quantities; words stay words."""
    from .waveforms import SUBSCRIPT_LABEL, _text
    if name and "$" in name:
        return name
    if SUBSCRIPT_LABEL.fullmatch(label):
        a, b = label.split("_")
        a = "\\" + a if a in GREEK else a
        return f"${a}_{{\\mathrm{{{b}}}}}$" if upright else f"${a}_{{{b}}}$"
    return label if "$" in label else _text(label)


def stated(raw: dict, window, lang: str, caption: str, printed: set[str]) -> str:
    """Supply and load of the run as far as neither the caption nor the table of the page says them."""
    from .overview_content import operating_parts
    left = []
    for text in operating_parts(raw, window, lang).values():
        amounts = re.findall(r"[\d.]+\s*(?:k|m|M|\$\\mu\$)?[VAW]", text)
        if text in printed or amounts and all(re.search(rf"(?<![\d.]){re.escape(a)}", caption) for a in amounts):
            continue
        left.append(text)
    return ("，" if lang == "zh" else ", ").join(left)


def prepare(raw: dict, profile: str, path, panel: dict, index: int, content, printed: set[str], mono: bool = False) -> Wave:
    from .figure_composition import source_table, wave_view
    from .waveform_source import unaccepted
    from .waveforms import plot_channels, axis_groups
    table, source = source_table(raw, path, panel, profile)
    preset = (raw.get("figure") or {}).get("style")
    if preset is not None and not (table.get("figure") or {}).get("style"):
        table = {**table, "figure": {**(table.get("figure") or {}), "style": preset}}
    cfg, data = wave_view(table, profile, source, panel, mono, card=True)
    bench = table.get("bench") or raw.get("bench")
    run = cfg.get("run_source")
    channels = plot_channels(data, cfg)
    # the controller may read an averaged or estimated value; the curve is the quantity itself
    names = {s.probe: s.names[0] for s in content.signals if s.probe and len(s.names) == 1 and not PROCESSED.search(s.names[0])}
    upright = any("\\mathrm" in str(e.get("label")) for e in raw.get("elements", []) if isinstance(e, dict))
    for c in channels:
        c["label"] = lettered(c["label"], names.get(c["column"].rsplit("_", 1)[0]) if c["label"] == c["column"].rsplit("_", 1)[0] else None, upright)
    return Wave(index, cfg, axis_groups(channels), panel.get("caption", ""),
                stated({**table, **({"bench": bench} if bench else {})}, cfg["window"], content.lang, panel.get("caption", ""), printed),
                isinstance(run, dict) and run.get("kind") not in (None, "external"), content.lang == "zh", unaccepted(cfg) or "",
                [m.get("name") for m in table.get("modes") or []])


def from_its_start(cfg: dict) -> bool:
    """A short stretch far from the start of its run counts from its own beginning, as papers show it.

    The export writes ``relative_time: false`` unless it was asked for, so numbers such as 19 900 are no choice of the author."""
    left, right = cfg["window"]
    far = left / max(right - left, 1e-30)
    return bool(cfg["relative_time"]) or far > 20 if "relative_time" in cfg else far > 1.5


def _seconds(cfg: dict, zh: bool):
    from .waveforms import UNITS
    left, right = cfg["window"]
    shifted = from_its_start(cfg)
    unit = r"$\mu$s" if cfg["display_unit"] == "us" else cfg["display_unit"]
    return UNITS[cfg["display_unit"]], left if shifted else 0.0, f"${'t-t_0' if shifted and left else 't'}$ [{unit}]"


def tex(wave: Wave, width: float, row: float, left: float, pt: float, line_pt: float, colors: dict[str, str], ink: str) -> str:
    """TikZ of one figure; ``width`` is that of the axes, ``left`` the room beside them, ``colors`` {column: colour}."""
    from .waveforms import nice_ticks, tick_label, chart_labels
    from .regions import ink_tikz
    from .waveform_insets import LINE_STYLES, style_of, tint
    cfg = wave.cfg
    a, b = cfg["window"]
    factor, origin, time_name = _seconds(cfg, wave.zh)
    box = cfg.get("plot_box") or {}
    ground = tint(style_of(cfg)) if style_of(cfg) else box.get("ground")
    grid = ink_tikz(box.get("grid") or GRID)
    x = lambda t: (t - a) / (b - a) * width
    times = nice_ticks((a - origin) / factor, (b - origin) / factor, 5)
    edge, thin = max(.45, line_pt * .8), .3
    out, foot = [], 0.0
    marks = cfg["boundaries"] if wave.marked else []
    for r, (group, title) in enumerate(zip(wave.groups, wave.titles())):
        foot = -(r * (row + GAP_CM)) - row
        group = [{**c, "color": colors.get(c["column"], c["color"])} for c in group]
        axis = group[0]["axis"]
        lo, hi = axis["range"]
        names, legend = [], 0.0
        if len(group) > 1:
            edges = [_envelope(c, a, b) for c in group]
            for more in HEADROOM:
                names = _names(group, edges, lo, hi + (hi - lo) * more, width, row, pt)
                if names:
                    hi += (hi - lo) * more
                    break
            else:
                names, entry = [], .3 + .08
                # no room at the curves: a line of keys inside the top of the frame, the curves kept below it
                legend = pt * PT_CM * 1.45
                hi += (hi - lo) * legend / max(row - legend, .3)
                spans = [entry + width_of(c["label"], pt) + .22 for c in group]
                at = max(width - sum(spans), .1)
                for c, span in zip(group, spans):
                    names.append({"text": c["label"], "color": c["color"], "at": [at + entry, row - legend / 2 - .02], "key": at, "line": c.get("line")})
                    at += span
        y = lambda v, lo=lo, hi=hi: (v - lo) / (hi - lo) * row
        out.append(rf"\begin{{scope}}[yshift={foot:.4f}cm]")
        if ground and ground.lower() != "#ffffff":
            out.append(rf"\fill[fill={ink_tikz(ground)}] (0,0) rectangle ({width:.4f},{row:.4f});")
        if cfg.get("slice_style", "shade") == "shade":
            for i in range(0, len(marks) - 1, 2):
                out.append(rf"\fill[black,opacity=.06] ({x(marks[i]):.4f},0) rectangle ({x(marks[i + 1]):.4f},{row:.4f});")
        for t in times:
            tx = x(t * factor + origin)
            if .02 < tx < width - .02:
                out.append(rf"\draw[draw={grid},line width={thin}pt] ({tx:.4f},0) -- ({tx:.4f},{row:.4f});")
        shown = [(v, label) for v, label in zip(axis["ticks"], axis["labels"]) if lo <= v <= hi]
        for v, label in shown:
            if .02 < y(v) < row - .02:
                out.append(rf"\draw[draw={grid},line width={thin}pt] (0,{y(v):.4f}) -- ({width:.4f},{y(v):.4f});")
            out.append(rf"\node[anchor=east,inner sep=0pt] at (-{TICKS_CM},{y(v):.4f}) {{{minus(label)}}};")
        out.append(rf"\begin{{scope}}\clip (0,0) rectangle ({width:.4f},{row:.4f});")
        for c in group:
            points = [list(p) for p in c["points"]]
            for index, neighbour, end in ((0, 1, a), (-1, -2, b)):       # the neighbours outside the window, cut at its edge
                t, value = points[index]
                if len(points) > 1 and (t < a or t > b) and points[neighbour][0] != t:
                    other_t, other = points[neighbour]
                    points[index] = [end, value + (other - value) * (end - t) / (other_t - t)]
            ink_ = ink_tikz(c["color"])
            for band in c.get("bands", ()):
                out.append(rf"\fill[fill={ink_}] " + " -- ".join(f"({x(t):.5f},{y(v):.5f})" for t, v in band) + " -- cycle;")
            style = "," + LINE_STYLES[c["line"]] if "line" in c else ""
            out.append(rf"\draw[draw={ink_}{style},line width={line_pt * 1.35:.3g}pt,line join=round] "
                       + " -- ".join(f"({x(t):.5f},{y(v):.5f})" for t, v in points) + ";")
        out.append(r"\end{scope}")
        for t in marks[1:-1]:
            out.append(rf"\draw[gray,dashed,line width=.3pt] ({x(t):.4f},0) -- ({x(t):.4f},{row:.4f});")
        for name in names:
            if "key" in name:
                style = "," + LINE_STYLES[name["line"]] if name.get("line") else ""
                out.append(rf"\draw[draw={ink_tikz(name['color'])}{style},line width={line_pt * 1.35:.3g}pt] ({name['key']:.4f},{name['at'][1]:.4f}) -- ++(.3,0);")
            anchor = "west" if "key" in name else "center"
            out.append(rf"\node[anchor={anchor},inner sep=0pt,text={ink_tikz(name['color'])}] at ({name['at'][0]:.4f},{name['at'][1]:.4f}) {{{name['text']}}};")
        out.append(rf"\draw[line width={edge:.3g}pt] (0,0) rectangle ({width:.4f},{row:.4f});")
        for t in times:
            out.append(rf"\draw[line width={thin + .1:.2g}pt] ({x(t * factor + origin):.4f},0) -- ++(0,.055);")
        for v, _ in shown:
            out.append(rf"\draw[line width={thin + .1:.2g}pt] (0,{y(v):.4f}) -- ++(.055,0);")
        out.append(rf"\node[rotate=90,inner sep=0pt] at ({-left + pt * PT_CM * .6:.4f},{row / 2:.4f}) {{{title}}};")
        out.append(r"\end{scope}")
    for label in chart_labels(cfg, width, pt, wave.names, 0, left) if marks else []:
        out.append(rf"\node[anchor=south,inner sep=1pt] at ({label['at'][0]:.4f},{label['at'][1]:.4f}) {{{label['text']}}};")
    for t in times:
        out.append(rf"\node[anchor=base,inner sep=0pt] at ({x(t * factor + origin):.4f},{foot - pt * PT_CM * 1.05:.4f}) {{{minus(tick_label(t, times))}}};")
    out.append(rf"\node[anchor=base,inner sep=0pt] at ({width / 2:.4f},{foot - pt * PT_CM * 2.25:.4f}) {{{time_name}}};")
    if wave.mark:
        out.append(rf"\node[anchor=base,inner sep=0pt] at ({width / 2:.4f},{foot - pt * PT_CM * 3.5:.4f}) {{{wave.mark}}};")
    return "\n".join(out)


def wide(wave: Wave) -> bool:
    """Chinese letters are on this figure."""
    return bool(wave.mark) or any(has_wide(t) for t in wave.titles()) or any(has_wide(c["label"]) for g in wave.groups for c in g)
