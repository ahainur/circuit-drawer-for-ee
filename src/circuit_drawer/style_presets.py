"""Named colour presets for a whole figure set (风格预设).

A preset is data: three series tones (a line, a darker text shade and a pale tint each,
with a second line for a fourth to sixth item) and neutral slate/off-white shades.  The
table stores only its name, ``"figure": {"style": "slate-trio"}``.  Nothing else in the
table changes: the colours are worked out when a figure is drawn, so taking the field out
gives the old figure back, and one name dresses the main circuit, the controller and the
waveforms alike.

What is coloured follows one rule, taken from the overview samples the owner compared on
2026-12-29: colour carries the story, everything else is neutral.

* A circuit with parallel phases (interleaved legs, three-phase bridges, paralleled
  modules) gives each phase one tone in the circuit, the control chain that serves only
  that phase and that phase's traces.  Stage panels and shared blocks turn neutral.
* Without parallel phases the tones tell stages, block functions and traces apart.

``figure.style`` may also hold the table of a reference picture (``figure_family``): its colours
then make the preset, and a paper keeps one look for the kinds of figure the picture never showed.

A colour the author chose (a ``#rrggbb`` the program never writes itself) stays.  Black and
white figures ignore the preset: their greys are tuned by hand (``regions.PALETTE``).
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, replace
import colorsys
import json
import re
from typing import Any

from .layout import SWITCHES, Layout


@dataclass(frozen=True)
class Tone:
    line: str      # symbols, traces and signal lines
    text: str      # labels: the line shade darkened until it reads on the tint
    tint: str      # panels and blocks
    second: str    # line of a fourth to sixth item, same hue, different lightness


@dataclass(frozen=True)
class Preset:
    id: str
    name: str                     # Chinese display name
    name_en: str
    tones: tuple[Tone, Tone, Tone]
    ink: str                      # slate for frames, curves in boxes and the main neutral trace
    soft: str                     # lighter slate for a second neutral trace and grey inks
    faint: str                    # third neutral trace
    accent: str                   # the conducting path of an operating mode
    panels: tuple[str, ...]       # neutral stage and group panels, in turn
    box: str                      # neutral function block
    regulator: str
    limiter: str
    # what only a reference picture says; the built-in presets keep the program's own frame finish
    table: str | None = None      # its style table as JSON, what figure.style then holds
    corner_cm: float | None = None
    shadow: bool = True
    ground: str | None = None     # of plotting areas
    grid: str | None = None
    tag: tuple[str, str | None] | None = None       # small boxes behind names: (fill, edge)
    frame: dict | None = None     # frames around stages as in the picture: fill (list or None), border, colors, width
    block: dict | None = None     # control blocks as in the picture: fill (list), border, corner_cm

    @property
    def value(self) -> str | dict:
        """What ``figure.style`` holds for this preset."""
        return json.loads(self.table) if self.table else self.id

    @property
    def finish(self) -> dict:
        """The edge, corners and shadow of a tinted area of the circuit."""
        from .frame_fit import HOUSE_LOOK
        look = dict(HOUSE_LOOK)
        if self.corner_cm is not None:
            look["corner_radius"] = round(self.corner_cm, 3)
        look["shadow"] = self.shadow
        return look

    def line(self, index: int) -> str:
        tone = self.tones[index % 3]
        return tone.line if index < 3 else tone.second

    def tone(self, index: int) -> Tone:
        return self.tones[index % 3]


PRESETS: dict[str, Preset] = {p.id: p for p in (
    Preset("slate-trio", "蓝灰·三色", "Slate trio",
           (Tone("#2F5B8C", "#244870", "#E3EBF4", "#6A90BE"),
            Tone("#C4633C", "#9C4A28", "#F8E8E0", "#7E3517"),
            Tone("#57A08D", "#2F6F5F", "#E2F0EB", "#23594B")),
           ink="#3F5468", soft="#8893A0", faint="#5F6C7B", accent="#C4633C",
           panels=("#F8F5F0", "#EFF2F6", "#F3F1EC", "#E8ECF1"),
           box="#DFE4EA", regulator="#E3E9F0", limiter="#D3DCE6"),
    Preset("navy-trio", "沉稳·藏蓝", "Navy trio",
           (Tone("#004488", "#003A74", "#DDE8F5", "#6699CC"),
            Tone("#AA7F12", "#7A5A08", "#FBF3DA", "#6B4E00"),
            Tone("#994455", "#7D3546", "#FAE6EA", "#C97283")),
           ink="#2F4358", soft="#8893A0", faint="#5F6C7B", accent="#994455",
           panels=("#F4F6F9", "#EEF1F5", "#F6F4EF", "#E6EBF1"),
           box="#DDE2E8", regulator="#E0E7EF", limiter="#D0DAE5"),
)}
DEFAULT = "slate-trio"
MAX_PHASES = 6


def names() -> dict[str, str]:
    return {p.id: p.name for p in PRESETS.values()}


def find(value: Any) -> Preset:
    """A preset by id or display name, or the one a reference picture's table makes; ValueError names the choices."""
    if isinstance(value, dict):
        from .figure_family import preset
        return preset(value)
    if isinstance(value, str):
        key = re.sub(r"[\s·・.．_-]", "", value).casefold()
        for p in PRESETS.values():
            if key in {re.sub(r"[\s·・.．_-]", "", n).casefold() for n in (p.id, p.name, p.name_en)}:
                return p
    raise ValueError("figure.style must be one of "
                     + ", ".join(f"{p.id} ({p.name})" for p in PRESETS.values()) + ", or the table of a reference picture (read_figure_style)" + f"; got {value!r}")


def of(raw: Any) -> Preset | None:
    """The preset a table asks for, or None."""
    figure = raw.get("figure") if isinstance(raw, dict) else None
    value = figure.get("style") if isinstance(figure, dict) else None
    return find(value) if value is not None else None


# ---- the program's own colours -------------------------------------------------
def _own_colors() -> frozenset[str]:
    from .control.model import TAG_FILLS
    from .control.paper import GROUP_FILLS
    from .frame_fit import FORMER_EDGE, OUTER_FILL
    from .regions import INKS, PALETTE
    from .waveform_spectrum import BAR_COLOR, DC_COLOR, FUNDAMENTAL_COLOR
    from .waveforms import COLORS
    known = [c for fill, edge, _ in PALETTE.values() for c in (fill, edge)]
    known += [*INKS.values(), *COLORS, *GROUP_FILLS, OUTER_FILL, FORMER_EDGE["border_color"],
              BAR_COLOR, FUNDAMENTAL_COLOR, DC_COLOR, *(fill for fill, _ in TAG_FILLS.values())]
    return frozenset(c.lower() for c in known)


def _own(color: Any) -> bool:
    """Whether a colour is one the program names or writes, which a preset may replace."""
    if color is None:
        return True
    if not isinstance(color, str):
        return False
    c = color.strip()
    return not c.startswith("#") or c.lower() in _own_colors()


def _hls(color: str) -> tuple[float, float]:
    """(hue in degrees, saturation) of #rrggbb."""
    r, g, b = (int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    h, _, s = colorsys.rgb_to_hls(r, g, b)
    return h * 360, s


GREY_SATURATION = 0.12


def _match(colors: dict[str, str], slots: list[str], neutral: list[str], more: list[str] = ()) -> dict[str, str]:
    """original -> replacement.  ``colors`` maps each distinct original to the #rrggbb that shows
    its hue.  Closest hues are served first, two originals share a slot only when all of them,
    ``more`` and the neutrals are taken, and an original without a hue takes a neutral."""
    out: dict[str, str] = {}
    grey = [k for k, c in colors.items() if _hls(c)[1] < GREY_SATURATION]
    for i, k in enumerate(grey):
        out[k] = neutral[i % len(neutral)]
    coloured = [k for k in colors if k not in out]

    def distance(k, slot):
        d = abs(_hls(colors[k])[0] - _hls(slot)[0]) % 360
        return min(d, 360 - d)
    order = {k: i for i, k in enumerate(coloured)}
    pairs = sorted((distance(k, s), order[k], j, k, s) for k in coloured for j, s in enumerate(slots))
    used: set[str] = set()
    for _, _, _, k, s in pairs:
        if k not in out and s not in used:
            out[k] = s
            used.add(s)
    spare = [*more, *(n for n in neutral if n not in out.values())]
    for k in coloured:
        if k not in out:
            out[k] = spare.pop(0) if spare else min(slots, key=lambda s: distance(k, s))
    return out


# ---- parallel phases -------------------------------------------------------------
# Parts whose two ends are alike; the pins of every other part are told apart.
_ALIKE = {"R", "L", "C"}
_RECTIFIERS = {"D", "scr"}
_SOURCES = {"V", "vac"}
MODULE = "module:"      # kind of a module drawn as one box; its ports are its pins


def _natural(text: str) -> list:
    return [(0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.split(r"(\d+)", text) if t]


def _groups(parts: dict[str, str], pins: dict[str, list[tuple[str, int]]], keep: set[str]) -> list[list[set[str]]]:
    """Isomorphic pieces left when every part and net that exists only once is taken away.

    Colour refinement (Weisfeiler-Lehman) on the graph of parts and nets: a part or net that
    keeps a colour of its own is shared by the phases, those that come N alike belong to them.
    """
    colour: dict = {e: parts[e] for e in keep}
    at: dict[int, list[tuple[str, str]]] = {}
    for e in keep:
        for role, net in pins[e]:
            at.setdefault(net, []).append((e, role))
    for net in at:
        colour[net] = "net"
    count = len(set(colour.values()))
    while True:
        new = {e: (colour[e], tuple(sorted((role, colour[net]) for role, net in pins[e]))) for e in keep}
        new.update({net: (colour[net], tuple(sorted((role, colour[e]) for e, role in ends)))
                    for net, ends in at.items()})
        table = {c: str(i) for i, c in enumerate(sorted(set(new.values()), key=repr))}
        colour = {k: table[c] for k, c in new.items()}
        if len(table) == count:
            break
        count = len(table)
    sizes = Counter(colour.values())
    many = {k for k in colour if sizes[colour[k]] > 1}
    seen, pieces = set(), []
    for start in sorted((k for k in many if isinstance(k, str)), key=_natural):
        if start in seen:
            continue
        stack, piece = [start], set()
        seen.add(start)
        while stack:
            k = stack.pop()
            piece.add(k)
            near = [net for _, net in pins[k]] if isinstance(k, str) else [e for e, _ in at[k]]
            for n in near:
                if n in many and n not in seen:
                    seen.add(n)
                    stack.append(n)
        pieces.append(piece)
    alike: dict[tuple, list[set]] = {}
    for piece in pieces:
        alike.setdefault(tuple(sorted(colour[k] for k in piece)), []).append(piece)
    return [group for group in alike.values() if len(group) > 1]


def _paths(kind: str, pins: list[tuple[str, int]]) -> list[list[int]]:
    """The nets a part passes its main current between; one list per winding of a transformer."""
    if kind != "transformer":
        return [[net for _, net in pins]]
    windings: dict[str, list[int]] = {}
    for pin, net in pins:
        windings.setdefault(pin[:2] if pin.startswith("w") else pin[:1], []).append(net)
    return list(windings.values())


def _one_converter(pieces: list[set], parts: dict[str, str], pins: dict[str, list[tuple[str, int]]],
                   ported: set[int]) -> bool:
    """Whether alike pieces work together, and are not converters of their own on one supply.

    Two Bucks that make 5 V and 3.3 V from one input look like two interleaved phases, except that
    their outputs never meet: outside themselves they share the input and nothing else.  So the
    pieces must share a second pair of nets (the common output), be the legs of one motor or one
    three-phase load, supply or port, or carry a supply each into one load.
    """
    everything = set(parts)
    home = {k: i for i, piece in enumerate(pieces) for k in piece}
    at: dict[int, list[str]] = {}
    for e in everything:
        for _, net in pins[e]:
            at.setdefault(net, []).append(e)

    # one motor, or parts from leg to leg (a delta), hold them together
    ties = {e: {home[net] for _, net in pins[e] if net in home} for e in everything if e not in home}
    if any(parts[e] == "pmsm" and len(tie) == len(pieces) for e, tie in ties.items()):
        return True
    if len(pieces) >= 3:
        joined = {0}
        while more := [tie for tie in ties.values() if tie & joined and not tie <= joined]:
            joined = joined.union(*more)
        if len(joined) == len(pieces):
            return True
    # what hangs on one piece only is part of it here
    pieces = [set(piece) for piece in pieces]
    grown = True
    while grown:
        grown = False
        for e in everything - set(home):
            near = {home[net] for _, net in pins[e] if net in home}
            if len(near) == 1:
                i = near.pop()
                home[e] = i
                pieces[i].add(e)
                grown = True
                for _, net in pins[e]:
                    if net not in home and all(home.get(x) == i for x in at[net]):
                        home[net] = i
                        pieces[i].add(net)

    def midpoint(net):
        """A shared net held by supplies or capacitors from two sides, the return of a load."""
        return net not in home and len({x for e in at[net] if e not in home and parts[e] in _SOURCES | {"C"}
                                        for _, x in pins[e]} - {net}) > 1

    def switched(net):                    # a resistor at a switch senses its current
        return any(parts[e] in SWITCHES | _RECTIFIERS for e in at[net])

    def shared_ends(piece):
        """For every conducting zone of a piece, how many shared nets it reaches."""
        own = [e for e in piece if isinstance(e, str)]
        filtered = {frozenset(net for _, net in pins[e]) for e in own if parts[e] == "C"}
        zones: list[set[int]] = []
        for e in own:
            ends = [net for _, net in pins[e]]
            if len(pieces) < 3:
                # a load of its own takes the current; a small resistor in the way passes it on
                if parts[e] in ("C", "I") or parts[e] == "R" and (
                        frozenset(ends) in filtered or any(map(midpoint, ends)) and not any(
                            net in home and switched(net) for net in ends)):
                    continue
            for path in _paths(parts[e], pins[e]):
                path = set(path)
                for zone in [z for z in zones if any(net in home for net in z & path)]:
                    path |= zone
                    zones.remove(zone)
                zones.append(path)
        return [sum(net not in home for net in zone) for zone in zones]

    for piece in pieces:
        reached = shared_ends(piece)
        if sum(max(0, n - 1) for n in reached) >= 2:
            continue                      # in at one pair of shared nets, out at another
        own = {parts[e] for e in piece if isinstance(e, str)}
        nets = {net for e in piece if isinstance(e, str) for _, net in pins[e]}
        if max(reached, default=0) == 2:
            if len(pieces) >= 3 and "vac" in own:
                continue                  # one phase of a supply each, into one load
            loads = [e for net in nets - set(home) for e in at[net] if e not in home]
            if own & _SOURCES and not own & {"I"} and any(parts[e] in ("R", "I") for e in loads) \
                    and not any(parts[e] in _SOURCES for e in loads):
                continue                  # a supply each, into one load
            if len(pieces) >= 3 and nets & ported & set(home) and not own & {"C", "R", "I"}:
                continue                  # legs that end in the terminals of a three-phase port
        return False
    return True


def phases(elements: list[tuple[str, str]], nets: dict[str, int]) -> list[list[str]]:
    """Parts of each parallel phase, in reading order of their names; [] without parallel phases.

    ``elements`` are (id, kind), ``nets`` maps "id.pin" to a net number.  A phase holds a switch
    or a rectifier and an inductor, a winding, a supply or a motor terminal.  Two legs joined by
    one shared part (the load, filter or transformer of an H bridge) are one converter, not two
    phases, and neither are converters that share only their supply (``_one_converter``).  Parts
    between phases (delta capacitors) belong to none.  Two stages with as many phases each have
    none either: the wiring does not say which leg of one goes with which of the other.
    """
    ends: dict[str, list[tuple[str, int]]] = {}
    for ref in sorted(nets):
        ident, _, pin = ref.rpartition(".")
        ends.setdefault(ident, []).append((pin, nets[ref]))
    parts, pins = {}, {}
    for ident, kind in elements:
        # a gate lead carries a drive signal, not a branch
        found = [(pin, net) for pin, net in ends.get(ident, []) if not (pin == "g" and kind in SWITCHES)]
        if kind == "port" or not found:
            continue
        parts[ident] = kind
        pins[ident] = [("" if kind in _ALIKE or kind == "pmsm" else pin, net) for pin, net in found]
    everything = set(parts)
    ported = {net for ident, kind in elements if kind == "port" for _, net in ends.get(ident, [])}
    motors = {net for e in everything if parts[e] == "pmsm" for _, net in pins[e]}

    def legs(group):
        out = []
        for piece in group:
            own = [k for k in piece if isinstance(k, str)]
            kinds = {parts[e] for e in own}
            if not kinds & (SWITCHES | _RECTIFIERS) and not any(k.startswith(MODULE) for k in kinds):
                return None
            feeds = kinds & ({"L", "transformer"} | _SOURCES) or any(net in motors for e in own for _, net in pins[e])
            if not feeds:
                return None
            if kinds & _SOURCES and not kinds & {"L", "transformer"} and len(group) < 3:
                return None
            out.append(set(piece))
        return out

    def differential(pieces):
        """Whether one shared part ties the two pieces together."""
        own = set().union(*pieces)
        for e in everything - own:
            touched = {i for _, net in pins[e] for i, piece in enumerate(pieces) if net in piece}
            if len(touched) > 1:
                return True
        return False

    def search(keep):
        found = []
        for group in _groups(parts, pins, keep):
            pieces = legs(group)
            if pieces and not (len(pieces) == 2 and differential(pieces)) \
                    and _one_converter(pieces, parts, pins, ported):
                found.append(pieces)
        return found

    found = search(everything)
    if not found:
        # Capacitors, resistors and sources between three phases (a delta) tie them into one piece.
        bridging = {"C", "R", "I"} | _SOURCES
        found = [g for g in search({e for e in everything if parts[e] not in bridging}) if len(g) >= 3]
        for group in found:
            shared = Counter(net for piece in group for net in piece if not isinstance(net, str))
            for e in everything - set().union(*group):
                homes = {i for _, net in pins[e] for i, piece in enumerate(group) if net in piece and shared[net] == 1}
                if parts[e] in bridging and len(homes) == 1:
                    group[homes.pop()].add(e)
    if not found:
        return []
    most = max(len(g) for g in found)
    if most > MAX_PHASES or sum(len(g) == most for g in found) > 1:
        return []

    def key(piece):
        own = sorted((e for e in piece if isinstance(e, str)), key=_natural)
        lead = [e for e in own if parts[e] in ("L", "transformer")] or [e for e in own if parts[e] in _SOURCES] or own
        return _natural(lead[0])
    group = next(g for g in found if len(g) == most)
    return [sorted((e for e in piece if isinstance(e, str)), key=_natural) for piece in sorted(group, key=key)]


def circuit_phases(view: Layout, nets: dict[str, int]) -> list[list[str]]:
    """``phases`` of a drawn sheet; a module drawn as one box counts as one part."""
    inside: dict[str, list] = {}
    for el in view.elements:
        if "/" in el.id:
            inside.setdefault(el.id.rpartition("/")[0], []).append(el)
    boxes = {name: els for name, els in inside.items() if all(e.kind == "port" for e in els)}
    parts = [(e.id, e.kind) for e in view.elements if e.id.rpartition("/")[0] not in boxes]
    if boxes:
        nets = dict(nets)
        for name, els in boxes.items():
            ports = sorted(e.id.rpartition("/")[2] for e in els)
            parts.append((name, MODULE + ",".join(ports)))
            for e in els:
                if f"{e.id}.p" in nets:
                    nets[f"{name}.{e.id.rpartition('/')[2]}"] = nets.pop(f"{e.id}.p")
    return phases(parts, nets)


def sheet(raw: dict, profile: str | None = None) -> tuple[Layout, dict[str, int]]:
    """(the drawn sheet of a circuit table, its nets with every module's inside)."""
    from .profiles import get_profile
    from .validate import check_with_assembly
    layout = Layout.from_dict(raw)
    # which parts connect does not depend on the column width: a table too wide for one column
    # has no nets there, but has them at the double column
    for name in dict.fromkeys((profile or raw.get("profile") or "ieee-double", "ieee-double")):
        prof = get_profile(name)
        report, assembly = check_with_assembly(layout, prof)
        if assembly or report.nets:
            break
    return (assembly.view, assembly.connectivity(prof, report.scale).nets) if assembly else (layout, report.nets)


def _phases_and_nets(raw: dict, profile: str | None = None) -> tuple[list[list[str]], dict[str, int]]:
    try:
        view, nets = sheet(raw, profile)
        return circuit_phases(view, nets), nets
    except (ValueError, KeyError, TypeError):
        return [], {}


def table_phases(raw: dict, profile: str | None = None) -> list[list[str]]:
    """Parallel phases of a circuit table; [] when it cannot be read or has none."""
    return _phases_and_nets(raw, profile)[0]


# ---- the main circuit --------------------------------------------------------------
@dataclass
class CircuitLook:
    """A drawn sheet in the preset's colours, and what was coloured."""
    preset: Preset
    layout: Layout
    labels: dict[str, str]          # element id -> colour of its text
    phases: list[list[str]]
    kept: list[str]                 # objects whose own colour stayed

    def controller(self, source: dict) -> dict:
        """What its controller needs to wear the same colours (``control``)."""
        owner = {e: i for i, group in enumerate(self.phases) for e in group}
        return {"style": self.preset.value, "seeds": output_phases(source, owner), "phased": bool(owner)}


def _framed(frame: dict, index: int) -> dict:
    """The fields of the ``index``-th frame that follow a reference picture."""
    out = {"fill": frame["fill"][index % len(frame["fill"])] if frame["fill"] else "none", "border": frame["border"] or "none"}
    if frame["border"]:
        out.update(border_color=frame["colors"][index % len(frame["colors"])], border_width=frame["width"])
    return out


GATE_REACH = 0.5        # layout units: a signal arrow ending this near a gate belongs to it


def _phase_of_callout(raw: dict, view: Layout, owner: dict[str, int]) -> int | None:
    """The phase a gate or measurement arrow serves: by its label, else by the part it points at."""
    text = raw.get("label")
    if isinstance(text, str) and text.strip():
        found = {owner[e.id] for e in view.elements if e.id in owner and e.label and e.label.strip() == text.strip()}
        if len(found) == 1:
            return found.pop()
    found = set()
    for end in ("from", "to"):
        p = raw.get(end)
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            continue
        for e in view.elements:
            g = e.pins.get("g") if e.kind in SWITCHES else None
            if g and abs(g[0] - p[0]) <= GATE_REACH and abs(g[1] - p[1]) <= GATE_REACH and e.id in owner:
                found.add(owner[e.id])
    return found.pop() if len(found) == 1 else None


def _distinct(items: list[tuple[str, str]]) -> dict[str, str]:
    """canonical original -> #rrggbb of its hue, in order of appearance."""
    out: dict[str, str] = {}
    for name, hue in items:
        out.setdefault(name, hue)
    return out


def circuit(view: Layout, nets: dict[str, int], style: str | dict, *, shadows: bool = True) -> CircuitLook:
    """The sheet as a preset draws it.  Only colours and the frame finish change: no coordinate,
    part, value or text does.  ``shadows`` False keeps frames without one as they are."""
    preset = find(style)
    from .regions import INKS, PALETTE, canon, ink_canon
    groups = circuit_phases(view, nets)
    owner = {e: i for i, group in enumerate(groups) for e in group}
    look = replace(view, elements=[replace(e, opts=dict(e.opts)) for e in view.elements],
                   annotations=[replace(a) for a in view.annotations], extra=deepcopy(view.extra))
    kept: list[str] = []
    labels: dict[str, str] = {}

    # -- inks: parts, free text, thin arrows, meters, source marks
    def ink_name(color):
        return ink_canon(color) if isinstance(color, str) else color

    used = [e.opts.get("color") for e in view.elements if e.id not in owner]
    used += [a.color for a in view.annotations]
    dicts = {key: [d for d in look.extra.get(key) or [] if isinstance(d, dict)]
             if isinstance(look.extra.get(key), list) else [] for key in ("callouts", "meters", "wave_symbols", "blocks", "regions")}
    thin = [c for c in dicts["callouts"] if c.get("style", "block") != "block"]
    used += [c.get("color", "red") for c in thin] + [m.get("color") for m in dicts["meters"] + dicts["wave_symbols"]]
    named = _distinct([(ink_name(c), INKS.get(ink_name(c), ink_name(c))) for c in used
                       if isinstance(c, str) and _own(c) and ink_name(c) not in ("black", "#000000")
                       and re.fullmatch(r"#[0-9a-fA-F]{6}", INKS.get(ink_name(c), ink_name(c)))])
    quiet = [preset.ink, preset.soft, preset.faint]
    if groups:
        inks = {n: quiet[i % 3] for i, n in enumerate(named)}
    else:
        inks = _match(named, [preset.line(i) for i in range(3)], [preset.soft, preset.faint, preset.ink],
                      [preset.line(i) for i in range(3, 6)])

    def ink(color, where):
        name = ink_name(color)
        if name in inks:
            return inks[name]
        if isinstance(color, str) and color.startswith("#") and name not in ("#000000",):
            kept.append(where)
        return color

    # one label for all phases (a single "C_f" beside three capacitors) stays black
    named_parts = Counter((e.kind, owner[e.id]) for e in view.elements if e.id in owner and e.label)
    shared = {e.kind for e in view.elements if e.id in owner
              and len({named_parts[e.kind, i] for i in range(len(groups))}) > 1}
    for el in look.elements:
        if el.id in owner:
            if _own(el.opts.get("color")):
                el.opts["color"] = preset.line(owner[el.id])
                labels[el.id] = "#000000" if el.kind in shared else preset.tone(owner[el.id]).text
            else:
                kept.append(el.id)
        elif el.opts.get("color") is not None:
            el.opts["color"] = ink(el.opts["color"], el.id)
    for i, a in enumerate(look.annotations):
        if a.color is not None:
            a.color = ink(a.color, f"annotations[{i}]")
    for key in ("meters", "wave_symbols"):
        for i, d in enumerate(dicts[key]):
            if d.get("color") is not None:
                d["color"] = ink(d["color"], f"{key}[{i}]")
    for i, c in enumerate(thin):
        phase = _phase_of_callout(c, view, owner) if owner else None
        if phase is not None and _own(c.get("color", "red")):
            c["color"] = preset.tone(phase).text if phase >= 3 else preset.line(phase)
        else:
            c["color"] = ink(c.get("color", "red"), c.get("id") or f"callouts[{i}]")

    # -- tints: stage panels, function blocks, broad arrows
    def tint_key(color, default):
        c = canon(color if color is not None else default)
        return c.lower() if isinstance(c, str) else c
    areas = [(r, "fill", "gray") for r in dicts["regions"]] + [(b, "fill", "white") for b in dicts["blocks"]]
    areas += [(c, "color", "gray") for c in dicts["callouts"] if c.get("style", "block") == "block"]
    plain = ("none", "white", "#ffffff", None)
    wanted = _distinct([(k, PALETTE[k][1] if k in PALETTE else k) for d, f, default in areas
                        for k in [tint_key(d.get(f), default)] if k not in plain and _own(d.get(f))
                        and (k in PALETTE or re.fullmatch(r"#[0-9a-f]{6}", k))])
    if groups:
        tints = {k: preset.panels[i % len(preset.panels)] for i, k in enumerate(wanted)}
    else:
        tints = _match(wanted, [t.tint for t in preset.tones], [preset.panels[3], preset.panels[0], preset.panels[1]])

    for i, r in enumerate(dicts["regions"]):
        where = r.get("label") or r.get("id") or f"regions[{i}]"
        members = r.get("members") if isinstance(r.get("members"), list) else []
        homes = {owner.get(m) for m in members} or {None}
        box = str(r.get("id") or "").rpartition("/")[0] if str(r.get("id") or "").endswith("/box") else ""
        phase = homes.pop() if len(homes) == 1 else None
        phase = owner.get(box, phase)
        key = tint_key(r.get("fill"), "gray")
        if key == "none":
            if box and phase is not None:
                r.update(fill=preset.tone(phase).tint, border_color=preset.line(phase))
            elif r.get("border", "none") != "none" and _own(r.get("border_color")) and not box:
                r["border_color"] = preset.ink
            continue
        if not _own(r.get("fill")):
            kept.append(str(where))
            continue
        r["fill"] = preset.tone(phase).tint if phase is not None else tints.get(key, r.get("fill", "gray"))
        if not box:
            r.pop("border_color", None)
            r.pop("border_width", None)
            r.update({k: v for k, v in preset.finish.items() if shadows or k != "shadow"})
            if preset.frame:
                r.update(_framed(preset.frame, i))
    for i, b in enumerate(dicts["blocks"]):
        key = tint_key(b.get("fill"), "white")
        if _own(b.get("color")) and ink_name(b.get("color")) not in (None, "black"):
            b["color"] = inks.get(ink_name(b["color"]), preset.ink)
        if key in plain:
            continue
        if not _own(b.get("fill")):
            kept.append(str(b.get("id") or f"blocks[{i}]"))
            continue
        b["fill"] = preset.box if _hls(wanted[key])[1] < GREY_SATURATION or groups else tints[key]
    for i, c in enumerate(c for c in dicts["callouts"] if c.get("style", "block") == "block"):
        key = tint_key(c.get("color"), "gray")
        if _own(c.get("color")):
            c["color"] = tints.get(key, c.get("color", "gray"))
        else:
            kept.append(str(c.get("id") or f"callouts[{i}]"))
    return CircuitLook(preset, look, labels, groups, list(dict.fromkeys(kept)))


def mode_inks(extra: dict, default: str, loops: list[str]) -> tuple[str, list[str]]:
    """(colour of the conducting path, colour of each loop) of an operating mode."""
    from .modes import Style
    preset = of(extra)
    if preset is None:
        return default, loops
    path = preset.accent if default == Style().color else default
    named = _distinct([(c, c) for c in loops if c != default and _own(c) and c.lower() != "#000000"])
    inks = _match(named, [preset.line(i) for i in range(3)], [preset.soft, preset.faint, preset.ink],
                  [preset.line(i) for i in range(3, 6)])
    return path, [path if c == default else inks.get(c, c) for c in loops]


# ---- control diagrams -----------------------------------------------------------------
def _links(raw: dict) -> list[tuple[str, str]]:
    """(from block, to block) of every signal line; a branch counts from the port it carries."""
    from .control.ai_structure import endpoint
    from .control.arrange import loose_structure
    out = []
    try:
        for link in loose_structure(raw)[0]["links"]:
            out.append((endpoint(link["from"])[0], endpoint(link["to"])[0]))
    except (ValueError, KeyError, TypeError):
        pass
    for b in raw.get("blocks") or []:
        if isinstance(b, dict) and b.get("type") == "tag" and isinstance(b.get("reads"), str):
            out.append((b["reads"].partition(".")[0], b.get("id")))
    blocks = {b.get("id") for b in raw.get("blocks") or [] if isinstance(b, dict)}
    return [(a, b) for a, b in out if a in blocks and b in blocks]


def controller_of(circuit_raw: dict, profile: str | None = None) -> dict | None:
    """``CircuitLook.controller`` of a circuit table; None when the table asks for no preset."""
    preset = of(circuit_raw)
    if preset is None:
        return None
    owner = {e: i for i, group in enumerate(table_phases(circuit_raw, profile)) for e in group}
    return {"style": preset.value, "seeds": output_phases(circuit_raw, owner), "phased": bool(owner)}


def output_phases(circuit_raw: dict, owner: dict[str, int]) -> dict[str, int]:
    """The controller blocks that drive one phase only. One modulator for the whole three-phase
    bridge (``sv.da``, ``sv.db``, ``sv.dc``) belongs to none of them."""
    loop = circuit_raw.get("closed_loop")
    out: dict[str, set[int | None]] = {}
    for ref, gate in ((loop.get("outputs") if isinstance(loop, dict) else None) or {}).items():
        if not isinstance(gate, dict):
            continue
        names = [n for key in ("switches", "complement") for n in gate.get(key) or [] if isinstance(n, str)]
        out.setdefault(str(ref).partition(".")[0], set()).update({owner.get(n) for n in names} or {None})
    return {block: homes.pop() for block, homes in out.items() if len(homes) == 1 and None not in homes}


def _alike_chains(raw: dict, links: list[tuple[str, str]]) -> dict[str, int]:
    """Blocks of N like chains of a standalone diagram that each end in their own modulator."""
    from .control.paper import CLASSES, TYPE_CLASS
    drive = next(words for fill, _, words in CLASSES if fill == "green")
    blocks = {b["id"]: b for b in raw.get("blocks") or [] if isinstance(b, dict) and isinstance(b.get("id"), str)}

    def looks(b):
        text = re.sub(r"\d+|[abc](?=[}\s$]|$)", "#", str(b.get("text") or ""))
        return repr((b.get("type", "block"), b.get("shape"), b.get("icon"), text if b.get("type") != "tag" else ""))

    def modulates(b):
        return b.get("type", "block") not in TYPE_CLASS and not b.get("shape") and b.get("type") != "tag" \
            and bool(drive.search(f"{b.get('text') or ''} {b.get('id')}"))
    colour = {i: looks(b) for i, b in blocks.items()}
    after, before = {i: [] for i in blocks}, {i: [] for i in blocks}
    for a, b in links:
        after[a].append(b)
        before[b].append(a)
    while True:
        new = {i: (colour[i], tuple(sorted(colour[j] for j in after[i])), tuple(sorted(colour[j] for j in before[i])))
               for i in blocks}
        table = {c: str(n) for n, c in enumerate(sorted(set(new.values())))}
        if len(table) == len(set(colour.values())):
            break
        colour = {i: table[c] for i, c in new.items()}
    sizes = Counter(colour.values())
    seen: set[str] = set()
    groups: dict[tuple, list[set[str]]] = {}
    for start in blocks:
        if start in seen or sizes[colour[start]] < 2:
            continue
        stack, piece = [start], set()
        seen.add(start)
        while stack:
            i = stack.pop()
            piece.add(i)
            for j in after[i] + before[i]:
                if j not in seen and sizes[colour[j]] > 1:
                    seen.add(j)
                    stack.append(j)
        if len(piece) > 1 and any(modulates(blocks[i]) for i in piece):
            groups.setdefault(tuple(sorted(colour[i] for i in piece)), []).append(piece)
    found = [g for g in groups.values() if 2 <= len(g) <= MAX_PHASES]
    if not found:
        return {}
    best = max(found, key=lambda g: (len(g), len(g[0])))
    best.sort(key=lambda piece: _natural(min(piece, key=_natural)))
    return {i: n for n, piece in enumerate(best) for i in piece}


def _serving(raw: dict, links: list[tuple[str, str]], seeds: dict[str, int]) -> dict[str, int]:
    """Every block whose signal ends up in the outputs of one phase only."""
    reach: dict[str, set[int]] = {b: {p} for b, p in seeds.items()}
    before: dict[str, list[str]] = {}
    for a, b in links:
        before.setdefault(b, []).append(a)
    stack = list(seeds)
    while stack:
        b = stack.pop()
        for a in before.get(b, ()):
            old = reach.setdefault(a, set())
            if not reach[b] <= old:
                old |= reach[b]
                stack.append(a)
    # the net labels and gate names a modulator feeds belong to it
    after: dict[str, list[str]] = {}
    for a, b in links:
        after.setdefault(a, []).append(b)
    for b, p in seeds.items():
        for n in after.get(b, ()):
            if n not in reach and len({x for x, y in links if y == n}) == 1:
                reach[n] = {p}
    return {b: next(iter(ps)) for b, ps in reach.items() if len(ps) == 1}


@dataclass
class ControlLook:
    table: dict
    phases: dict[str, int]          # block -> phase
    kept: list[str]


def control(raw: dict, *, style: str | dict | None = None, seeds: dict[str, int] | None = None,
            phased: bool | None = None) -> ControlLook | None:
    """A control table as its preset draws it (None without one): the rounded, raised paper look in
    the preset's colours.

    A controller drawn with its circuit takes the circuit's ``style``; ``phased`` says whether
    that circuit has parallel phases and ``seeds`` which phase each output block drives.  A circuit whose
    phases do not name their blocks leaves them all neutral: which chain serves which leg is not
    guessed.  On its own (``phased`` None), like chains that each end in their own modulator get
    a tone each, as "like chains", for a diagram alone does not tell phases from separate loops."""
    preset = find(style) if style else of(raw)
    if preset is None:
        return None
    from .control.model import block_fill_name
    from .control.paper import (INK, KEEP_FILLS, MIN_CONTRAST, TINTED, block_class, contrast, is_black,
                                paper_edits)
    from .regions import INKS, ink_canon
    links = _links(raw)
    owner = _serving(raw, links, seeds) if seeds else _alike_chains(raw, links) if phased is None else {}
    neutral = bool(owner) or phased is True     # a function colour would read as a phase
    out = deepcopy(raw)
    kept: list[str] = []
    for edit in paper_edits(raw):
        section, index, field = edit["path"]
        original = out[section][index].get(field)
        if field in ("fill", "color") and not _own(original):
            continue
        out[section][index][field] = edit["value"]
    for section in ("blocks", "regions"):       # a reference picture has corners and shadows of its own
        for item in out.get(section) or []:
            if isinstance(item, dict) and item.get("shadow") and not preset.shadow:
                item["shadow"] = False
            if section == "regions" and preset.corner_cm is not None and isinstance(item, dict) and item.get("corner_radius"):
                item["corner_radius"] = round(preset.corner_cm, 3)
    # a label printed in several phases (an enable every modulator reads) names one shared signal
    printed: dict[str, set[int]] = {}
    for block in raw.get("blocks") or []:
        if isinstance(block, dict) and block.get("type") == "tag" and block.get("id") in owner:
            printed.setdefault(str(block.get("text")), set()).add(owner[block["id"]])
    for block in raw.get("blocks") or []:
        if isinstance(block, dict) and block.get("type") == "tag" and len(printed.get(str(block.get("text")), ())) > 1:
            owner.pop(block.get("id"), None)
    # a panel around one phase only carries its tint; the blocks on it stay neutral, as on the
    # coloured bands of the overview sample
    bands: dict[int, int] = {}
    for i, region in enumerate(raw.get("regions") or []):
        members = region.get("members") if isinstance(region, dict) and isinstance(region.get("members"), list) else []
        homes = {owner.get(m) for m in members}
        if len(homes) == 1 and None not in homes and _own(region.get("fill")):
            bands[i] = homes.pop()
    banded = {m for i in bands for m in raw["regions"][i]["members"]}
    # function colours: regulators, limits and modulation take a tone, the rest is neutral
    function = {"blue": preset.tones[0].tint, "orange": preset.tones[1].tint, "green": preset.tones[2].tint,
                "purple": preset.box, "gray": preset.panels[3]}
    shared = {"blue": preset.regulator, "orange": preset.limiter}
    kinds = {}
    for old, block in zip(raw.get("blocks") or [], out.get("blocks") or []):
        if not isinstance(block, dict):
            continue
        kind, ident = block.get("type", "block"), block.get("id")
        kinds[ident] = kind
        phase = owner.get(ident)
        own_ink = old.get("color") not in (None, INK)
        if kind in TINTED:
            if not _own(old.get("fill")) and block_fill_name(old["fill"]) not in KEEP_FILLS:
                kept.append(str(ident))
            else:
                name = block_class(old)[0]
                block["fill"] = (preset.tone(phase).tint if phase is not None and ident not in banded
                                 else shared.get(name, preset.box) if neutral else function[name])
            if block.get("shape") and _own(old.get("border")):
                block["border"] = preset.ink                # the outline of a gate is the symbol
            elif kind == "limiter" and _own(old.get("border")):
                # a tint, no frame, like the other blocks; a deck of layers needs its edges
                block["border"] = preset.ink if int(block.get("stack") or 1) > 1 else "none"
            if own_ink and _own(old["color"]) and not is_black(old["color"]):
                block["color"] = preset.ink if neutral else _match({"": INKS.get(ink_canon(old["color"]), old["color"])},
                                                                   [t.text for t in preset.tones], [preset.ink])[""]
            if block.get("color") and contrast(block["color"], block["fill"]) < MIN_CONTRAST:
                block["color"] = INK
        elif kind == "tag":
            if own_ink and not _own(old["color"]):
                block["color"] = old["color"]
                kept.append(str(ident))
            else:
                block["color"] = preset.tone(phase).text if phase is not None else INK
        elif kind == "switch" and _own(old.get("color")):
            block["color"] = preset.ink if neutral else preset.accent
    ends = set(owner) - {a for a, b in links if kinds.get(b) != "tag"}
    for old, link in zip(raw.get("links") or [], out.get("links") or []):
        if not isinstance(link, dict):
            continue
        start = link["from"].partition(".")[0] if isinstance(link.get("from"), str) else None
        if old.get("color") is not None and not _own(old["color"]):
            kept.append(f"{old.get('from')} → {old.get('to')}")
        elif start in owner and (kinds.get(start) == "tag" or start in ends):
            link["color"] = preset.line(owner[start])       # a phase's measurement in, its drive out
    if preset.block:
        _blocks_of_picture(raw, out, preset.block, kept)
    count = 0
    for i, (old, region) in enumerate(zip(raw.get("regions") or [], out.get("regions") or [])):
        if not isinstance(region, dict):
            continue
        if not _own(old.get("fill")):
            kept.append(str(old.get("label") or f"regions[{i}]"))
        elif i in bands:
            region["fill"] = preset.tone(bands[i]).tint
        else:
            region["fill"] = preset.panels[count % len(preset.panels)]
            if preset.frame:
                region.update(_framed(preset.frame, count))
            count += 1
    return ControlLook(out, owner, list(dict.fromkeys(kept)))


def _blocks_of_picture(raw: dict, out: dict, look: dict, kept: list[str]) -> None:
    """The function blocks filled and edged as in the reference picture; one fill for all, or one a function."""
    from .control.paper import TINTED, block_class
    turn = {"blue": 0, "orange": 1, "green": 2}
    for old, block in zip(raw.get("blocks") or [], out.get("blocks") or []):
        if not isinstance(block, dict) or block.get("type", "block") not in TINTED or str(block.get("id")) in kept:
            continue
        fills = look["fill"]
        block["fill"] = fills[turn.get(block_class(old)[0], 3) % len(fills)]
        if _own(old.get("border")):
            block["border"] = look["border"] or "none"
        block["corner_radius"] = look["corner_cm"]


def control_report(report, prof, look: dict | None = None):
    """The checked diagram in its preset's colours: the same blocks, links and texts in the same
    places, checked again (a new shadow at the edge of a full-width diagram scales it a trifle).
    ``look``: what the circuit it belongs to asks for (``CircuitLook.controller``)."""
    from .control.check import check
    raw = report.diagram.raw
    look = control(raw, **(look or {}))
    if look is None:
        return report
    if _without_look(look.table) != _without_look(raw):
        raise ValueError("风格预设改动了控制框图里颜色以外的内容，已停止出图")
    styled = check(look.table, prof)
    if report.ok and not styled.ok:
        raise ValueError("换上风格预设后控制框图校验未通过，已停止出图：" + "；".join(styled.errors[:3]))
    return styled


def _without_look(raw: dict) -> dict:
    from .control.house import SECTIONS
    out = dict(raw)
    for section, keys in SECTIONS:
        out[section] = [{k: v for k, v in item.items() if k not in keys} if isinstance(item, dict) else item
                        for item in raw.get(section) or []]
    return out


# ---- waveforms ---------------------------------------------------------------------------
@dataclass
class WaveLook:
    config: dict
    phases: dict[str, int]          # column -> phase
    kept: list[str]


def _signal_owner(raw: dict, owner: dict[str, int], nets: dict[str, int]) -> dict[str, int]:
    """{probe or controller signal: phase}: a reading taken on parts of one phase only."""
    out: dict[str, int] = {}
    on_net: dict[int, set] = {}
    for pin, net in nets.items():
        if (part := pin.rpartition(".")[0]) in owner:
            on_net.setdefault(net, set()).add(owner[part])
    simulation = raw.get("simulation")
    for probe in (simulation.get("probes") if isinstance(simulation, dict) else None) or []:
        if not isinstance(probe, dict) or not isinstance(probe.get("name"), str):
            continue
        refs = [probe.get("element")] + [str(probe.get(k) or "").rpartition(".")[0] for k in ("positive", "negative")]
        homes = {owner.get(r) for r in refs if r}
        if probe.get("kind") == "motor":  # a winding current belongs to the leg its terminal is wired to
            winding = str(probe.get("quantity") or "")
            homes = on_net.get(nets.get(f"{probe.get('element')}.{winding[1:]}"), set()) if winding[:1] == "i" else set()
        if len(homes) == 1 and None not in homes:
            out[probe["name"]] = homes.pop()
    out.update({k: p for k, p in output_phases(raw, owner).items()})
    return out


def _column_phase(column: str, signals: dict[str, int], owner: dict[str, int]) -> int | None:
    name = column.removeprefix("minus_")
    for signal in sorted(signals, key=len, reverse=True):
        if name == signal or re.match(re.escape(signal) + r"(?![A-Za-z0-9])", name):
            return signals[signal]
    words = set(re.split(r"[^A-Za-z0-9]+", name))
    homes = {owner[e] for e in owner if e in words}
    if not homes:
        # "g1", "vgs2", "pwm3": the drive of the switch with that number
        drives = {m[1] for w in words if (m := re.fullmatch(r"(?:v?gs?|pwm)([0-9]+[A-Za-z]?)", w, re.I))}
        homes = {owner[e] for e in owner if re.sub(r"^[A-Za-z]+", "", e) in drives and e[0] in "SQMT"}
    return homes.pop() if len(homes) == 1 else None


def waveform(raw: dict, cfg: dict, profile: str | None = None) -> WaveLook | None:
    """Waveform settings with the preset's trace colours (None without a preset)."""
    preset = of(raw)
    if preset is None:
        return None
    from .waveforms import COLORS
    groups, nets = _phases_and_nets(raw, profile) if raw.get("kind") != "control" else ([], {})
    owner = {e: i for i, group in enumerate(groups) for e in group}
    signals = _signal_owner(raw, owner, nets) if owner else {}
    out = deepcopy(cfg)
    kept, homes = [], {}
    quiet = (preset.ink, preset.soft, preset.faint, *(t.second for t in preset.tones))
    sequence = [preset.line(i) for i in range(6)]
    rows: dict[Any, int] = {}
    pairs: Counter = Counter()
    for channel in out.get("channels") or []:
        column = str(channel.get("column"))
        color = channel.get("color")
        phase = _column_phase(column, signals, owner) if owner else None
        if not _own(color):
            kept.append(column)
        elif phase is not None:
            homes[column] = phase
            # a second trace of the same phase on the same axis keeps the hue, not the shade
            place = (channel.get("axis_group") or column, phase)
            channel["color"] = (preset.line(phase), preset.tone(phase).second, preset.ink)[min(pairs[place], 2)]
            pairs[place] += 1
        elif owner:
            row = channel.get("axis_group") or column
            channel["color"] = quiet[rows.get(row, 0) % len(quiet)]
            rows[row] = rows.get(row, 0) + 1
        else:
            known = [c.lower() for c in COLORS]
            at = known.index(color.lower()) if isinstance(color, str) and color.lower() in known else 0
            channel["color"] = sequence[at % 6]
    if preset.table and not {"plot_style", "grid"} & set(out):
        out["plot_box"] = {"ground": preset.ground or "#ffffff", "grid": preset.grid}       # for drawing only, never saved
    return WaveLook(out, homes, kept)


def wave_settings(raw: dict, cfg: dict, profile: str | None = None) -> tuple[dict, Preset | None]:
    """(waveform settings to draw, preset) for the exporters; the settings as they are without one."""
    look = waveform(raw, cfg, profile)
    return (look.config, of(raw)) if look else (cfg, None)


# ---- choosing one -------------------------------------------------------------------------
def catalogue() -> list[dict]:
    """The presets for a menu, with the colours of their swatches."""
    return [{"id": p.id, "name": p.name, "name_en": p.name_en, "colors": [t.line for t in p.tones]}
            for p in PRESETS.values()]


NONE = ("", "none", "off", "无", "原配色")


def choose(raw: dict, value: Any) -> dict:
    """The table with this preset (one of ``NONE``: with none); nothing but ``figure.style`` differs."""
    out = deepcopy(raw)
    figure = out.get("figure")
    if figure is not None and not isinstance(figure, dict):
        raise ValueError("figure must be an object")
    if value is None or isinstance(value, str) and value.strip().casefold() in NONE:
        if isinstance(figure, dict):
            figure.pop("style", None)
            if not figure:
                del out["figure"]
        return out
    out["figure"] = {**(figure or {}), "style": find(value).value}
    return out


def summary(raw: dict, profile: str | None = None, look: CircuitLook | None = None, before: Layout | None = None) -> dict:
    """What the table's preset does to its drawing: the rule used, the phases found, what stays.
    ``look`` and ``before`` (its sheet) are given when the caller has them already."""
    preset = of(raw)
    if preset is None:
        return {"style": None, "note": "没有风格预设，按图里原来的颜色出图"}
    if raw.get("kind") == "control":
        look = control(raw)
        phases = [sorted(b for b, p in look.phases.items() if p == i) for i in sorted(set(look.phases.values()))]
        kept, colored = look.kept, True
    else:
        if look is None:
            before, nets = sheet(raw, profile)
            look = circuit(before, nets, preset.value)
        phases, kept = look.phases, look.kept
        colored = bool(phases) or look.layout.to_dict() != before.to_dict()
    control_only = raw.get("kind") == "control"
    if phases and control_only:
        lines = [f"认出 {len(phases)} 条结构相似的控制支路，每条一种颜色，共用部分用中性色。"]
    elif phases:
        lines = [f"认出 {len(phases)} 条并联相，每相一种颜色，共用部分用中性色。"]
    elif control_only:
        lines = ["没有结构相似的控制支路，按功能配色。"]
    elif colored:
        lines = ["没有并联相，按分区和标注原来的颜色分组配色。"]
    else:
        lines = ["主电路没有并联相、色块或彩色标注，这张图看不出变化；控制图、模态图和波形仍会换色。"]
    if kept:
        lines.append(f"保留了 {len(kept)} 处自己指定的颜色。")
    lines.append("只换颜色，黑白版不受影响。")
    if preset.table:
        from .figure_family import told
        reference = {"reference": told(preset.value), "colors": [t.line for t in preset.tones]}
        lines[-1:] = ["参考图里有的那几类图照它的画法，其余各类用默认画法配它的颜色、线宽、圆角和名称框。", *reference["reference"].get("unread", []),
                      "只换画法，电路、数值和曲线不动；黑白版不受影响。"]
    else:
        reference = {}
    return {"style": preset.id, **reference, "name": preset.name, "rule": ("chains" if control_only else "phases") if phases else "groups",
            "phases": [sorted(p, key=_natural) for p in phases], "kept_colors": kept, "visible": colored, "lines": lines, "note": f"风格预设「{preset.name}」：" + "".join(lines)}
