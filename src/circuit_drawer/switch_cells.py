"""A switch drawn with its body diode and output capacitance beside it, and the commutation intervals
in which only those capacitances conduct.

Published soft-switching papers draw the two as parts of their own because the operating modes turn
on them.  They belong to the device, so the project's table has no element for them; here they are
added to a copy of the drawing (never to the project), always from drain to source of their switch,
and the figure's check confirms it.  A leg's commutation is derived from the two modes around it:
the current that flowed through the switch that turns off, and flows through the diode of the other
one next, passes through both capacitances in between.
"""
from __future__ import annotations

from copy import deepcopy
import re

from .geometry import switch_frame
from .layout import SWITCHES, Element, Layout
from .modes import ModeError

DIODE_AT, CAP_AT = .92, 1.62       # printed cm from the switch's channel to the added parts, past its gate
FLAT = (.68, 1.22)                 # the same on the side without a gate, for a switch drawn along a rail
SMALL = .78                        # their size against the drawing's own symbols
ENDS = {"nmos": ("s", "d"), "igbt": ("e", "c"), "pmos": ("d", "s")}     # anode and cathode of the body diode


class CellError(ValueError):
    pass


def ids(switch: str) -> dict[str, str]:
    return {"diode": f"{switch}_Dbody", "capacitance": f"{switch}_Coss"}


def _name(label, switch) -> str:
    """$S_1$ -> S1, for the index of its capacitance."""
    text = re.sub(r"\\(?:mathrm|text|rm)\b|[\s{}$_]", "", label or "") or switch.replace("_", "")
    return re.sub(r"[^A-Za-z0-9']", "", text) or switch


def _covers(p, q, a, b) -> bool:
    """The piece p-q runs over the whole of the level or upright piece a-b."""
    k = 0 if abs(a[1] - b[1]) < 1e-6 else 1
    return all(abs(r[1 - k] - a[1 - k]) < 1e-6 for r in (p, q)) \
        and min(p[k], q[k]) <= min(a[k], b[k]) + 1e-6 and max(p[k], q[k]) >= max(a[k], b[k]) - 1e-6


def capacitance(raw: dict, switch: str) -> str | None:
    simulation = raw.get("simulation") if isinstance(raw.get("simulation"), dict) else {}
    part = (simulation.get("components") or {}).get(switch)
    value = part.get("output_capacitance") if isinstance(part, dict) else None
    return str(value) if value not in (None, 0, "0") else None


def split(raw: dict, shows: list[str], scale: tuple[float, float], *, side: str = "left") -> tuple[dict, dict]:
    """(copy of the drawing with the parts added, what was added).

    An upright switch gets them on ``side``, one drawn along a rail on the side away from its gate.
    Its column or row is opened by the width they need: everything on that side of it moves over,
    wires stretch, nothing else changes."""
    out = deepcopy(raw)
    out.pop("electrical", None)                # names of nodes that know nothing of the added pins
    elements = {e["id"]: e for e in out["elements"]}
    cells = [e for e in out["elements"] if e["kind"] in SWITCHES]
    if not cells:
        return out, {}
    taken = [n for e in cells for n in ids(e["id"]).values() if n in elements]
    if taken:
        raise CellError(f"图里已有名为 {taken[0]} 的器件")
    frames = {e["id"]: switch_frame(Element.from_dict(e)) for e in cells}
    if slanted := [n for n, f in frames.items() if f is None]:
        raise CellError(f"{'、'.join(slanted)} 的两端不在一条横线或竖线上，旁边放不下体二极管和结电容")
    level = {n for n, (u, _) in frames.items() if abs(u[1]) < .5}
    upright = [e for e in cells if e["id"] not in level]
    way = -1 if side == "left" else 1
    room = (CAP_AT if "capacitance" in shows else DIODE_AT) + (.75 if "capacitance" in shows else .3)
    room /= scale[0]
    reach = .56 / scale[0]                     # gate lead and body of the switch itself
    columns = sorted({round(e["pins"][ENDS[e["kind"]][0]][0], 4) for e in upright})
    cuts = [x + way * (.02 if side == "right" else reach) for x in columns]
    depth = {"diode": FLAT[0], "capacitance": FLAT["diode" in shows]}
    tall = (max(depth[k] for k in shows) + (.6 if "capacitance" in shows else .25)) / scale[1]
    rows = sorted({(round(e["pins"][ENDS[e["kind"]][0]][1], 4), round(frames[e["id"]][1][1])) for e in cells if e["id"] in level})

    def moved(x):
        """Everything beyond a cut, counted from the switches' side, shifts away by the room."""
        n = sum(1 for c in cuts if (x < c if way < 0 else x > c))
        return round(x + way * room * n, 4)

    def lifted(y):
        return round(y + tall * sum(up for at, up in rows if (y - at) * up > 1e-6), 4)
    for e in out["elements"]:
        crossed = {(sum(1 for c in cuts if p[0] < c), lifted(p[1]) - p[1]) for p in e["pins"].values()}
        if e["kind"] == "transformer" and len(crossed) > 1:
            raise CellError(f"{e['id']} 跨在要让出的位置上，开关旁边放不下体二极管和结电容")
        if e["kind"] in SWITCHES:              # rigid: the gate goes with the channel
            at = e["pins"][ENDS[e["kind"]][0]]
            dx, dy = moved(at[0]) - at[0], lifted(at[1]) - at[1]
            first = e["pins"][ENDS[e["kind"]][1]]
            far = (moved(first[0]) - first[0], lifted(first[1]) - first[1])
            if e["id"] in level:               # a switch along a rail stretches with it
                e["pins"] = {n: [round(p[0] + (far[0] if n == ENDS[e["kind"]][1] else dx), 4), round(p[1] + dy, 4)]
                             for n, p in e["pins"].items()}
            else:
                e["pins"] = {n: [round(p[0] + dx, 4), round(p[1] + (far[1] if n == ENDS[e["kind"]][1] else dy), 4)]
                             for n, p in e["pins"].items()}
        else:
            e["pins"] = {n: [moved(p[0]), lifted(p[1])] for n, p in e["pins"].items()}
    gates = {tuple(round(v, 4) for v in p): tuple(elements[e["id"]]["pins"][n]) for e in raw["elements"]
             if e["kind"] in SWITCHES for n, p in e["pins"].items()}
    out["wires"] = [[list(gates.get((round(p[0], 4), round(p[1], 4)), (moved(p[0]), lifted(p[1])))) for p in wire]
                    for wire in out["wires"]]
    out["hops"] = [[moved(p[0]), lifted(p[1])] for p in out.get("hops", [])]
    for a in out.get("annotations", []):
        a["at"] = [moved(a["at"][0]), lifted(a["at"][1])]
    added = {}
    for e in cells:
        low, high = (e["pins"][n] for n in ENDS[e["kind"]])
        name, flat = ids(e["id"]), e["id"] in level
        up = round(frames[e["id"]][1][1])
        here, far = {}, 0.0

        def beside(pin, off):
            return [pin[0], round(pin[1] + up * off / scale[1], 4)] if flat else [round(pin[0] + way * off / scale[0], 4), pin[1]]
        if "diode" in shows:
            far = depth["diode"] if flat else DIODE_AT
            out["elements"].append({"id": name["diode"], "kind": "D", "pins": {"a": beside(low, far), "b": beside(high, far)},
                                    "opts": {"scale": SMALL}})
            e.setdefault("opts", {})["diode"] = False
            here["diode"] = name["diode"]
        if "capacitance" in shows:
            far = depth["capacitance"] if flat else CAP_AT if "diode" in shows else DIODE_AT
            out["elements"].append({"id": name["capacitance"], "kind": "C", "label": f"$C_{{{_name(e.get('label'), e['id'])}}}$",
                                    "label_pos": ("above" if up > 0 else "below") if flat else side,
                                    "pins": {"a": beside(high, far), "b": beside(low, far)}, "opts": {"scale": SMALL}})
            here["capacitance"] = name["capacitance"]
        if flat and e.get("label_pos") in (None, "above" if up > 0 else "below"):
            e["label_pos"] = "below" if up > 0 else "above"
        for pin in (low, high):
            end = beside(pin, far)
            if not any(_covers(p, q, pin, end) for w in out["wires"] for p, q in zip(w, w[1:])):
                out["wires"].append([end, list(pin)])
        added[e["id"]] = {**here, "value": capacitance(raw, e["id"])}
    out["modes"] = [_rewritten(m, added) for m in out.get("modes", [])]
    return out, added


def _rewritten(mode: dict, added: dict) -> dict:
    """A mode's references to a body diode, once the diode is a part of its own."""
    def ref(text):
        def one(r):
            name, _, part = r.strip().partition(":")
            return added[name]["diode"] if part == "diode" and added.get(name, {}).get("diode") else r.strip()
        return "|".join(one(r) for r in text.split("|"))
    mode = deepcopy(mode)
    if mode.get("on") is not None:
        mode["on"] = [ref(r) for r in mode["on"]]
    loops = mode.get("loops") or []
    if loops and isinstance(loops[0], str):
        loops = [loops]
    mode["loops"] = [[ref(r) for r in loop] for loop in loops]
    return mode


def owner(part: str, added: dict) -> str:
    """The switch a drawn part belongs to; the part itself when it is none of the added ones."""
    for switch, here in added.items():
        if part in (here.get("diode"), here.get("capacitance")):
            return switch
    return part


def cells_of(loop, switches, added) -> set[str]:
    """The switches a loop runs through, by channel, diode or capacitance."""
    return {o for group in loop for r in str(group).split("|")
            for o in [owner(r.strip().partition(":")[0], added)] if o in switches}


def legs(layout: Layout, nets: dict[str, int]) -> list[tuple[str, str]]:
    """(upper, lower) switches in series between two rails: the lower end of one is the upper of the other."""
    ends = {}
    for e in layout.elements:
        if e.kind in SWITCHES:
            low, high = ENDS[e.kind]
            ends[e.id] = (nets[f"{e.id}.{high}"], nets[f"{e.id}.{low}"])
    return [(a, b) for a, (_, mid) in ends.items() for b, (top, _) in ends.items() if a != b and mid == top]


def between(first: str, second: str) -> str:
    """The name of the interval between two modes: t4-t5 and t6-t7 leave t5-t6, other names are joined."""
    a, b = (re.fullmatch(r"\s*(.+?)\s*(--|–|-|~|～)\s*(.+?)\s*", t) for t in (first, second))
    if a and b and a[3] != b[1]:
        return f"{a[3]}{a[2]}{b[1]}"
    return f"{first}→{second}"


def commutations(raw: dict, nets: dict[str, int], added: dict) -> tuple[list[dict], list[str]]:
    """The modes with a commutation interval between every two that hand a leg's current over.

    Loops of the earlier mode through the switch that opens now run through its capacitance, loops
    of the later mode through the diode that closes run through that one's; loops of the earlier mode
    that touch neither go on.  The two halves must drive the leg's current the same way (the current
    of an inductor does not turn round), else no interval is made and the reason is returned."""
    layout = Layout.from_dict(raw)
    switches = {e.id for e in layout.elements if e.kind in SWITCHES}
    if not all(added.get(s, {}).get("capacitance") for s in switches):
        raise CellError("换流区间要画出开关的结电容：switch.shows 里加上 capacitance")
    pairs = legs(layout, nets)
    modes = raw.get("modes", [])
    out, notes = [], []
    for i, mode in enumerate(modes):
        out.append(mode)
        after = modes[(i + 1) % len(modes)]
        if len(modes) < 2:
            break
        now = set().union(*(cells_of(l, switches, added) for l in mode["loops"])) if mode["loops"] else set()
        nxt = set().union(*(cells_of(l, switches, added) for l in after["loops"])) if after["loops"] else set()
        handed = [(a, b) if a in now else (b, a) for a, b in pairs
                  if (a in now and a not in nxt and b in nxt and b not in now)
                  or (b in now and b not in nxt and a in nxt and a not in now)]
        if not handed:
            continue
        opens, closes = {a for a, _ in handed}, {b for _, b in handed}

        def through(loop, names):
            def one(r):
                o = owner(r.strip().partition(":")[0], added)
                return added[o]["capacitance"] if o in names else r.strip()
            return ["|".join(one(r) for r in str(g).split("|")) for g in loop]
        loops = [through(l, opens) for l in mode["loops"] if cells_of(l, opens, added)]
        loops += [through(l, closes) for l in after["loops"] if cells_of(l, closes, added)]
        loops = _without_cancelled(loops, layout, nets, {added[s]["capacitance"] for s in opens | closes})
        idle = [l for l in mode["loops"] if not cells_of(l, opens, added)]
        new = {"name": between(str(mode.get("name", i + 1)), str(after.get("name", i + 2))), "loops": loops + idle,
               "commutation": True}
        clash = opposite(layout, nets, loops)
        if clash:
            notes.append(f"{new['name']}：前后两段里 {'、'.join(clash)} 的电流方向相反，没有画换流区间")
            continue
        out.append(new)
    return out, notes


def _without_cancelled(loops, layout, nets, needed: set[str]) -> list:
    """Two loops that run through a source against each other cancel there: with split resonant
    capacitors each capacitance keeps its own loop, the current through the source is nought."""
    sources = {e.id for e in layout.elements if e.kind in ("V", "vac")}
    against = set(opposite(layout, nets, loops, kinds=("V", "vac")))
    rest = [l for l in loops if not {str(r).partition(":")[0] for g in l for r in str(g).split("|")} & sources & against]
    covered = {r.strip() for l in rest for g in l for r in str(g).split("|")}
    return rest if needed <= covered else loops


def opposite(layout: Layout, nets: dict[str, int], loops, kinds=("L", "transformer")) -> list[str]:
    """Parts of these kinds (inductors, windings) that two loops run through in opposite directions."""
    from .modes import _member, _net_sequence
    way: dict[str, set[int]] = {}
    for loop in loops:
        try:
            groups = [[_member(layout, r) for r in str(g).split("|")] for g in loop]
        except ModeError:
            continue
        net = lambda m, i: nets[f"{m.el}.{m.pins[i]}"]
        seq = _net_sequence(groups, net)
        if seq is None:
            continue
        for n, group in zip(seq, groups):
            for m in group:
                if layout.element(m.el).kind in kinds:
                    way.setdefault(m.ref, set()).add(1 if net(m, 0) == n else -1)
    return sorted(ref for ref, signs in way.items() if len(signs) > 1)
