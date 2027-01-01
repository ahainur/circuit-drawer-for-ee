"""Hand placement on a projected paper view, kept apart from the electrical drawing.

A layered or folded paper panel is projected from the project every time it is
drawn, so a part moved in the source table does not move there (the 12-13
three-output SEPIC comparison: RC shifted 3 mm in the project, the saved paper
view came out unchanged). A reader's moves are therefore stored on the panel
itself, in printed millimetres, and applied to the projected sheet after it has
been built:

    "placement": {"moves": {"RC": [3, 0]}, "lock": {"RA": "5b1c0f2a9e", ...}}

1. Only the named part moves. A wire that ends on one of its pins and runs along
   the move is lengthened or shortened; a pin on a wire that runs along the move
   slides on it; otherwise a new stub joins the old point to the pin. A level or
   upright two-pin part goes across its own line first and then along it; along
   its line a junction ahead of it stays where it is and the symbol slides
   between its two ends. No other part, wire, frame or text is touched.
2. The move is kept only when the checker finds nothing new, every pin stays in
   the group it was in and neither the symbol nor its label comes to lie across
   the edge of a tinted face or on another face. Otherwise it is refused with
   the reason.
3. ``lock`` is a witness of where the automatic layout put each object when the
   reader accepted the page. When a later change to the project makes the
   projection place a locked object elsewhere, the panel is reported as changed
   instead of being silently redrawn around the reader's moves. A locked panel
   also refuses a move that would change the scale of the whole page.

4. Several parts given the same move that are joined pin to pin, or by a wire between their
   pins, travel as one piece with the wires between them; only what ties the piece to the rest
   of the sheet is lengthened, slid or joined by a stub.
5. ``"label:<part>"`` moves the lettering of one part and ``"text:<n>"`` one free text. A part's
   label keeps the place CircuitikZ gives it and its ink is shifted inside its own box
   (``\\CDnudge``), so the printed move is the millimetres asked for. Writing ``label_offset``
   instead makes the emitter set the label as a separate node, which jumps by up to 1.6 mm
   before the offset counts: the 12-13 comparison asked for 2 mm and measured 3.05 mm.
6. A lock taken with ``frame`` also holds the outline of the panel: a move that would change
   it is refused, so the page keeps its size and nothing else shifts on it.
7. Millimetres are printed millimetres, so the scale of the page matters. The scale estimated
   before typesetting can be off by a few percent, up to a tenth on a page of several panels
   fitted to the paper height, where TeX measures the real ink. The caller therefore passes the
   scale TeX used for the same view without moves (``typeset_ratio``) when it could typeset it,
   and a PDF or SVG export compares the page with and without the moves character by character
   (``measure``): a page that does not show the asked millimetres is not exported.

Nothing here writes elements, wires, modules or the netlist of the project.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from hashlib import sha256
from itertools import combinations, product
import json
import math
import re

from .geometry import DiagBox, Scale, annotation_box, footprint, scaled, unscaled
from .layout import Layout
from .validate import check, extent

FIELD = "placement"
KEYS = ("moves", "lock")
# Panels whose sheet is rebuilt from the project on every render. A plain circuit
# panel shows the project's own coordinates and is moved there.
KINDS = ("detail", "branches", "module_overview", "module_layers", "loop_paths", "phase_system",
         "arm_overview", "arm_detail", "chb_principle", "chb_structure")
MOVE_LIMIT_MM = 100.0   # the tallest paper page is under 250 mm; a longer move is a typing mistake
MOVES_MAX = 200         # parts moved on one panel
DIGITS = 4              # sheet centimetres kept in a witness: one micrometre, quick_edit's rounding
PLACED_DIGITS = 6       # coordinates written for a moved pin
WITNESS_HEX = 10
EPS = 1e-6
LISTED = 8              # names spelled out in a message before "等 N 个"
BENDS_MAX = 4           # pins of one batch whose stub needs a corner: 2**4 routes are tried at most
SCALE_ROUNDS = 4        # passes allowed for an unlocked page to settle on its scale
SCALE_TOLERANCE = 1e-4  # relative page-scale change that counts: 0.3 µm on a 3 mm move
TYPESET_ROUNDS = 3      # builds allowed for the moves to be applied at the scale TeX then uses
WIRES = "*wires"        # witness key of all wires together
FRAME, TEXT, LABEL = "frame:", "text:", "label:"
OUTLINE = "*frame"      # witness key of the panel's outline; present only in a lock that holds the frame
NUDGE_DIGITS = 5        # centimetres written for a label shift: 0.1 micrometre
# The label is typeset once, then put back in a box of the same width, height and depth with its
# ink shifted. CircuitikZ and TikZ place that box exactly where they placed the plain label.
NUDGE_TEX = (r"\providecommand{\CDnudge}[3]{\begingroup\setbox0\hbox{#3}\dimen0=\wd0\relax\dimen2=\ht0\relax"
             r"\dimen4=\dp0\relax\setbox2\hbox to\dimen0{\kern#1\raise#2\copy0\hss}\ht2=\dimen2\relax"
             r"\dp2=\dimen4\relax\box2\endgroup}%" "\n")
SCALE_MEASURED, SCALE_ESTIMATED = "排版实测", "估算"    # where a reported page scale comes from
MEASURED_FORMATS = ("pdf", "svg", "svg-text")           # exports made from the PDF that is compared; a PNG is a preview
# Outcomes of the export check that could not compare the moves; the figure is exported all the same,
# and the note says so: a caller that only looks for an error would take the moves for checked.
UNCHECKED = ("未能逐个核对", "未能实测")
UNCHECKED_NOTE = "图已照常导出，但这次的位移没有逐个核对过，交付前请对着图确认"
ERROR_LIMIT_MM = 0.05   # a printed move further than this from what was asked is reported as wrong
MATCH_MM = 0.01         # pdfium reports glyph places to about a micrometre; TeX rounds to scaled points
SEARCH_MM = 0.5         # how far from its expected place a moved glyph is still looked for
BLOCKS_MAX = 12         # parts of a page that may shift as a whole when a panel is centred again
SHORT_RUN = 12          # characters: a block this short near an asked move is that move gone wrong, not a caption
# The checker budgets a box of a full text line for a label. On the side away from the part at
# least this much of it is blank, across the page and upright (cm): measured on the SEPIC sheet the
# ink of C_s, D, L_2 and R_A ends 0.11 to 0.19 cm inside that side. A label lifted towards a tinted
# face's edge is judged by the box without this blank band.
LABEL_AIR = (0.03, 0.05)


class PlacementError(ValueError):
    """A move that cannot be drawn; the message says why."""


class Held(PlacementError):
    """A lock stands against the moves on the page: a locked panel would print at another scale
    (kind "scale", with panel, was, now), or a panel locked with its frame would change its
    outline (kind "frame", with change).  The message is worded for an edit that moved something;
    edit() says it otherwise when its commands only locked."""

    def __init__(self, message, kind, **facts):
        super().__init__(message)
        self.kind, self.facts = kind, facts


class LayoutChanged(ValueError):
    """The automatic layout no longer puts the locked objects where they were."""


def _listed(names):
    names = list(names)
    return "、".join(names[:LISTED]) + (f" 等 {len(names)} 个" if len(names) > LISTED else "")


def validate(value, panel):
    """Shape of a panel's placement field; raises ValueError."""
    kind = panel.get("kind")
    if kind not in KINDS or (kind == "detail" and "instance" not in panel):
        raise ValueError("placement 只用于按工程重新排出来的论文子图（" + "、".join(KINDS)
                         + "）；普通电路子图直接改源图坐标")
    if not isinstance(value, dict) or not value or set(value) - set(KEYS):
        raise ValueError("placement 需要 moves（器件、label:器件 或 text:序号 → [右移, 上移] 印刷毫米）或 lock")
    moves = value.get("moves", {})
    if not isinstance(moves, dict) or len(moves) > MOVES_MAX or ("moves" in value and not moves):
        raise ValueError(f"placement.moves 需要 1..{MOVES_MAX} 个对象")
    for name, by in moves.items():
        if isinstance(name, str) and (name == LABEL or name.startswith(TEXT) and not name[len(TEXT):].isdigit()):
            raise ValueError(f"placement.moves 里 {name!r} 不是对象名：标注写 label:器件，文字写 text:序号（从 0 起）")
        if (not isinstance(name, str) or not name or len(name) > 200 or not isinstance(by, list) or len(by) != 2
                or any(type(v) not in (int, float) or not math.isfinite(v) or abs(v) > MOVE_LIMIT_MM for v in by)
                or not any(by)):
            raise ValueError(f"placement.moves 里 {name!r} 需要 [右移, 上移] 两个印刷毫米数，不全为 0，"
                             f"每个不超过 {MOVE_LIMIT_MM:g}")
    if "lock" in value and value["lock"] is not False:
        lock = value["lock"]
        if (not isinstance(lock, dict) or not lock
                or any(not isinstance(k, str) or not isinstance(v, str)
                       or not re.fullmatch(f"[a-f0-9]{{{WITNESS_HEX}}}", v) for k, v in lock.items())):
            raise ValueError("placement.lock 由程序按当时的自动排版生成，不能手写；不锁定写 false")


def _rounded(point):
    return [round(float(v), DIGITS) + 0.0 for v in point]   # + 0.0 turns -0.0 into 0.0


def positions(sheet):
    """Name -> rounded geometry of every object of a projected sheet."""
    found = {}
    for e in sheet.get("elements", []):
        found[e["id"]] = [e["kind"], sorted([k, _rounded(p)] for k, p in e["pins"].items())]
    for i, r in enumerate(sheet.get("regions") or []):
        if isinstance(r, dict) and "from" in r and "to" in r:
            found[FRAME + str(r.get("id", i))] = [_rounded(r["from"]), _rounded(r["to"])]
    for i, a in enumerate(sheet.get("annotations") or []):
        found[f"{TEXT}{i}"] = _rounded(a["at"])
    for e in sheet.get("elements", []):
        if e.get("label"):
            # Where the lettering is put by itself: its side and any offset the project gives it.
            # The wording is left out, so renaming a part does not unsettle a lock.
            found[LABEL + e["id"]] = [e.get("label_pos"), _rounded((e.get("opts") or {}).get("label_offset") or [0, 0])]
    wires = []
    for w in sheet.get("wires") or []:
        points = [_rounded(p) for p in w]
        wires.append(min(points, points[::-1]))
    found[WIRES] = sorted(wires)
    return found


def _digest(geometry):
    return sha256(json.dumps(geometry, sort_keys=True).encode()).hexdigest()[:WITNESS_HEX]


def outline(sheet, prof):
    """The box of everything the sheet draws, in sheet centimetres, as the page fitter sees it."""
    layout = Layout.from_dict(deepcopy(sheet))
    box = extent(layout, check(layout, prof).scale, prof)
    return [round(v, DIGITS) + 0.0 for v in (box.x0, box.y0, box.x1, box.y1)]


def witness(sheet, names=None, prof=None):
    """Name -> short digest of where the sheet puts it. names limits the lock to some objects;
    with prof the panel's outline is held as well (a lock of the frame)."""
    table = positions(sheet)
    if names is not None:
        missing = [n for n in names if n not in table]
        if missing:
            raise PlacementError(f"论文子图里没有 {_listed(missing)}；可锁定的对象有 {_listed(movable(sheet))} 等")
    found = {name: _digest(geometry) for name, geometry in sorted(table.items()) if names is None or name in names}
    if prof is not None:
        found[OUTLINE] = _digest(outline(sheet, prof))
    return found


def drifted(lock, sheet, prof=None):
    """Locked names the sheet now puts elsewhere (or no longer has). The outline of a lock that
    holds the frame is compared when prof is given."""
    now = witness(sheet)
    names = [name for name, digest in lock.items() if name != OUTLINE and now.get(name) != digest]
    if WIRES in lock:   # a whole-panel lock also covers objects that were not there
        # A lock written before labels were witnessed says nothing about them.
        labels = any(name.startswith(LABEL) for name in lock)
        names += [name for name in now if name not in lock and (labels or not name.startswith(LABEL))]
    if OUTLINE in lock and prof is not None and _digest(outline(sheet, prof)) != lock[OUTLINE]:
        names.append(OUTLINE)
    return names


def sorted_drift(names, sheet):
    """Parts, tinted faces, texts, and how many terminals and wires: the order a reader cares about."""
    parts = set(movable(sheet))
    found = {"parts": sorted(n for n in names if n in parts),
             "frames": sorted(n[len(FRAME):] for n in names if n.startswith(FRAME)),
             "texts": sum(n.startswith(TEXT) for n in names),
             "labels": sorted(n[len(LABEL):] for n in names if n.startswith(LABEL)),
             "outline": OUTLINE in names}
    found["terminals_and_wires"] = (len(names) - len(found["parts"]) - len(found["frames"]) - found["texts"]
                                    - len(found["labels"]) - found["outline"])
    return found


def _drift_text(names, sheet):
    found = sorted_drift(names, sheet)
    said = []
    if found["parts"]:
        said.append("器件 " + _listed(found["parts"]))
    if found["frames"]:
        said.append("底色块 " + _listed(found["frames"]))
    if found["texts"]:
        said.append(f"{found['texts']} 处文字")
    if found["labels"]:
        said.append("标注 " + _listed(found["labels"]))
    if found["outline"]:
        said.append("子图外框")
    if found["terminals_and_wires"]:
        said.append(f"{found['terminals_and_wires']} 处端口或连线")
    return "，".join(said)


def movable(sheet):
    return [e["id"] for e in sheet.get("elements", []) if e["kind"] != "port" and not e["id"].startswith("@")]


def labelled(sheet):
    """Parts and terminals whose lettering can be moved by itself."""
    return [e["id"] for e in sheet.get("elements", [])
            if e.get("label") and e["kind"] != "transformer" and not e["id"].startswith("@")]


def _same(p, q):
    return abs(p[0] - q[0]) < EPS and abs(p[1] - q[1]) < EPS


def _on_segment(p, a, b):
    ux, uy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(ux, uy)
    if length < EPS:
        return _same(p, a)
    if abs((p[0] - a[0]) * uy - (p[1] - a[1]) * ux) > EPS * length:
        return False
    along = ((p[0] - a[0]) * ux + (p[1] - a[1]) * uy) / length
    return -EPS <= along <= length + EPS


def _inside_wire(wire, p):
    """p lies on the wire other than at one of its two ends."""
    if _same(p, wire[0]) or _same(p, wire[-1]):
        return False
    return any(_on_segment(p, a, b) for a, b in zip(wire, wire[1:]))


def _covered(p, q, wires):
    """The whole way from p to q runs on existing wires."""
    length = math.hypot(q[0] - p[0], q[1] - p[1])
    if length < EPS:
        return True
    ux, uy = (q[0] - p[0]) / length, (q[1] - p[1]) / length
    spans = []
    for w in wires:
        for a, b in zip(w, w[1:]):
            if all(abs((c[0] - p[0]) * uy - (c[1] - p[1]) * ux) <= EPS for c in (a, b)):
                ends = sorted(((c[0] - p[0]) * ux + (c[1] - p[1]) * uy) for c in (a, b))
                spans.append(ends)
    reach = 0.0
    for start, end in sorted(spans):
        if start > reach + EPS:
            break
        reach = max(reach, end)
    return reach >= length - EPS


def _hold(sheet, element, pin, d):
    """What holds one pin of a part against a move d, read before anything moves.

    None                       nothing is attached
    ("lead", i, end, near, v)  one wire ends on it and runs along the move: it is lengthened or shortened
    ("slide",)                 the whole way is already wire along the move: a T junction slid on its conductor
    ("fixed",)                 a junction, or a lead across the move: a stub must join the old point to the pin
    """
    wires = sheet.get("wires") or []
    p = element["pins"][pin]
    ends = [(i, end) for i, w in enumerate(wires) for end in (0, -1) if len(w) >= 2 and _same(w[end], p)]
    junction = (any(_inside_wire(w, p) for w in wires)
                or any(_same(o, p) for e in sheet["elements"] if e is not element for o in e["pins"].values())
                or any(_same(o, p) for k, o in element["pins"].items() if k != pin))
    if not ends and not junction:
        return None
    if len(ends) == 1 and not junction:
        i, end = ends[0]
        near = wires[i][1] if end == 0 else wires[i][-2]
        lead = (p[0] - near[0], p[1] - near[1])
        if abs(lead[0] * d[1] - lead[1] * d[0]) <= EPS * max(1.0, math.hypot(*lead) * math.hypot(*d)):
            return ("lead", i, end, near, lead)
    return ("slide",) if _covered(p, (p[0] + d[0], p[1] + d[1]), wires) else ("fixed",)


def _axis(element):
    """Direction from the first to the second pin of a two-pin part drawn level or upright, else None."""
    if len(element["pins"]) != 2:
        return None
    (_, a), (_, b) = sorted(element["pins"].items())
    dx, dy = b[0] - a[0], b[1] - a[1]
    if abs(dy) <= EPS < abs(dx):
        return (math.copysign(1.0, dx), 0.0)
    if abs(dx) <= EPS < abs(dy):
        return (0.0, math.copysign(1.0, dy))
    return None


def _bends(sheet, name, d):
    """Stubs of this part that need a corner. A level or upright two-pin part never needs one: it is
    moved across its axis first and then slid along it."""
    element = next(e for e in sheet["elements"] if e["id"] == name)
    if _axis(element) is not None or abs(d[0]) <= EPS or abs(d[1]) <= EPS:
        return 0
    return sum(_hold(sheet, element, pin, d) == ("fixed",) for pin in element["pins"])


def _carry(sheet, name, d, corners, to_mm):
    """Move one part by d sheet units; lengthen the leads that run along the move, add stubs elsewhere.

    A level or upright two-pin part moves across its axis first, then along it. Along the axis a
    junction ahead of the part cannot be pushed: that pin stays, and because the symbol sits midway
    between the pins the pin behind travels twice as far, so the symbol still moves by exactly d."""
    element = next(e for e in sheet["elements"] if e["id"] == name)
    wires = sheet.setdefault("wires", [])
    done = Counter()

    def shift(pin, by, hold, corner=None):
        p = list(element["pins"][pin])
        q = [round(p[0] + by[0], PLACED_DIGITS), round(p[1] + by[1], PLACED_DIGITS)]
        element["pins"][pin] = q
        if hold is None or hold[0] == "slide":
            return
        if hold[0] == "lead":
            _, i, end, near, lead = hold
            if (q[0] - near[0]) * lead[0] + (q[1] - near[1]) * lead[1] <= EPS:
                raise PlacementError(f"{name} 的 {pin} 端引线只有 {to_mm(lead):.2f} mm 长，收不了这么多")
            wires[i][end] = q
            done["lengthened"] += 1
            return
        wires.append([p, q] if corner is None else [p, corner, q])
        done["added"] += 1

    axis = _axis(element)
    if axis is None:
        holds = [(pin, _hold(sheet, element, pin, d)) for pin in sorted(element["pins"])]
        for pin, hold in holds:
            corner = None
            if hold == ("fixed",) and abs(d[0]) > EPS and abs(d[1]) > EPS:
                p = element["pins"][pin]
                q = [round(p[0] + d[0], PLACED_DIGITS), round(p[1] + d[1], PLACED_DIGITS)]
                corner = [q[0], p[1]] if next(corners, True) else [p[0], q[1]]
            shift(pin, d, hold, corner)
        return done
    first, second = sorted(element["pins"])
    along = d[0] * axis[0] + d[1] * axis[1]
    across = (d[0] - along * axis[0], d[1] - along * axis[1])
    if math.hypot(*across) > EPS:
        holds = [(pin, _hold(sheet, element, pin, across)) for pin in (first, second)]
        for pin, hold in holds:
            shift(pin, across, hold)
    if abs(along) > EPS:
        step = (along * axis[0], along * axis[1])
        ahead, behind = (second, first) if along > 0 else (first, second)

        def behind_hold(by):
            # No wire can already lie where the part itself was: behind the part there is a lead or a stub.
            hold = _hold(sheet, element, behind, by)
            return hold if hold is None or hold[0] == "lead" else ("fixed",)

        front = _hold(sheet, element, ahead, step)
        if front is None or front[0] == "lead":
            back = behind_hold(step)
            shift(ahead, step, front)
            shift(behind, step, back)
        else:
            a, b = element["pins"][first], element["pins"][second]
            room = math.hypot(b[0] - a[0], b[1] - a[1])
            if 2 * abs(along) >= room - EPS:
                raise PlacementError(f"{name} 的 {ahead} 端接在固定的节点上，沿自身方向只能让符号在两端之间滑动，"
                                     f"两端相距 {to_mm((b[0] - a[0], b[1] - a[1])):.2f} mm，挪不了这么多")
            double = (2 * step[0], 2 * step[1])
            shift(behind, double, behind_hold(double))
            done["held"] += 1
    return done


def _touches(point, wire):
    """point lies on the wire: at an end, at a corner or along a segment."""
    return any(_on_segment(point, a, b) for a, b in zip(wire, wire[1:]))


def _rigid(sheet, names):
    """Wires that travel with parts moved together: both ends rest on a pin of those parts or on
    a wire that itself travels, and nothing that stays touches them. A bus between two of the
    parts that other parts or terminals tap stays where it is; the parts slide or reach to it."""
    wires = sheet.get("wires") or []
    pins = [p for e in sheet["elements"] if e["id"] in names for p in e["pins"].values()]
    others = [p for e in sheet["elements"] if e["id"] not in names for p in e["pins"].values()]
    rigid = {i for i, w in enumerate(wires) if len(w) >= 2 and not any(_touches(p, w) for p in others)}
    while True:
        kept = set()
        for i in rigid:
            w = wires[i]
            held = all(any(_same(end, p) for p in pins) or any(_touches(end, wires[j]) for j in rigid if j != i)
                       for end in (w[0], w[-1]))
            # A wire that stays may not end on it, and it may not end on a wire that stays.
            alone = not any(j not in rigid and len(v) >= 2
                            and (any(_touches(end, w) for end in (v[0], v[-1]))
                                 or any(_touches(end, v) for end in (w[0], w[-1])))
                            for j, v in enumerate(wires) if j != i)
            if held and alone:
                kept.add(i)
        if kept == rigid:
            return rigid
        rigid = kept


def _clusters(sheet, moves):
    """Parts that go as one piece: the same move, and joined pin to pin or by wires that run
    only between their pins. Every other part is a piece of its own."""
    elements = {e["id"]: e for e in sheet["elements"]}
    wires = sheet.get("wires") or []
    by_vector = {}
    for name in sorted(moves):
        by_vector.setdefault(tuple(round(v, PLACED_DIGITS) for v in moves[name]), []).append(name)
    clusters = []
    for names in by_vector.values():
        root = {name: name for name in names}

        def find(key):
            while root[key] != key:
                key = root[key]
            return key

        def join(a, b):
            root[find(a)] = find(b)

        for a, b in combinations(names, 2):
            if any(_same(p, q) for p in elements[a]["pins"].values() for q in elements[b]["pins"].values()):
                join(a, b)
        rigid = sorted(_rigid(sheet, set(names))) if len(names) > 1 else []
        for i in rigid:
            root[("wire", i)] = ("wire", i)
        for i in rigid:
            for name in names:
                if any(_touches(q, wires[i]) for q in elements[name]["pins"].values()):
                    join(name, ("wire", i))
            for j in rigid:
                if j > i and (any(_touches(end, wires[i]) for end in (wires[j][0], wires[j][-1]))
                              or any(_touches(end, wires[j]) for end in (wires[i][0], wires[i][-1]))):
                    join(("wire", i), ("wire", j))
        pieces = {}
        for name in names:
            pieces.setdefault(find(name), []).append(name)
        clusters += pieces.values()
    return sorted(clusters)


def _plan(sheet, names, d):
    """How parts moved together by d (sheet units) stay joined to the rest, read before anything moves.

    Returns the wires that travel with them and, for every point where something that stays
    touches a moving pin or wire, what joins the two afterwards:
      (point, "lead", i, end)  one staying wire ends there and runs along the move: lengthened or shortened
      (point, "slide")         the whole way is already staying wire: the joint slides on it
      (point, "stub")          a new piece of wire joins the old point to the moved one"""
    wires = sheet.get("wires") or []
    rigid = _rigid(sheet, names)
    staying = [w for i, w in enumerate(wires) if i not in rigid and len(w) >= 2]
    moving = [p for e in sheet["elements"] if e["id"] in names for p in e["pins"].values()]
    others = [p for e in sheet["elements"] if e["id"] not in names for p in e["pins"].values()]

    def carried(point):
        return any(_same(point, p) for p in moving) or any(_touches(point, wires[j]) for j in rigid)

    points = []

    def note(point):
        if not any(_same(point, q) for q in points):
            points.append(list(point))

    for w in staying:
        for end in (w[0], w[-1]):
            if carried(end):
                note(end)
        for p in moving:
            if _inside_wire(w, p):
                note(p)
    for p in others:
        if carried(p):
            note(p)
    plan = []
    for q in points:
        ends = [(i, end) for i, w in enumerate(wires) if i not in rigid and len(w) >= 2
                for end in (0, -1) if _same(w[end], q)]
        if (len(ends) == 1 and not any(_inside_wire(w, q) for w in staying)
                and not any(_same(q, p) for p in others)):
            i, end = ends[0]
            near = wires[i][1] if end == 0 else wires[i][-2]
            lead = (q[0] - near[0], q[1] - near[1])
            if abs(lead[0] * d[1] - lead[1] * d[0]) <= EPS * max(1.0, math.hypot(*lead) * math.hypot(*d)):
                plan.append((q, "lead", i, end))
                continue
        plan.append((q, "slide") if _covered(q, (q[0] + d[0], q[1] + d[1]), staying) else (q, "stub"))
    return rigid, plan


def _carry_together(sheet, names, d, corners, to_mm):
    """Move several parts as one piece: the wires between them travel along, and each place where
    the piece is tied to the rest is lengthened, slid or joined by a stub."""
    rigid, plan = _plan(sheet, names, d)
    wires = sheet.setdefault("wires", [])
    done = Counter(together=len(names), wires_carried=len(rigid))
    stubs = []

    def moved(point):
        return [round(point[0] + d[0], PLACED_DIGITS), round(point[1] + d[1], PLACED_DIGITS)]

    for q, how, *lead in plan:
        if how == "lead":
            i, end = lead
            near = wires[i][1] if end == 0 else wires[i][-2]
            along = (q[0] - near[0], q[1] - near[1])
            new = moved(q)
            if (new[0] - near[0]) * along[0] + (new[1] - near[1]) * along[1] <= EPS:
                raise PlacementError(f"{_listed(sorted(names))} 一起挪时，接在它们上面的一段引线只有 "
                                     f"{to_mm(along):.2f} mm 长，收不了这么多")
            wires[i][end] = new
            done["lengthened"] += 1
        elif how == "stub":
            new = moved(q)
            if abs(d[0]) > EPS and abs(d[1]) > EPS:
                stubs.append([list(q), [new[0], q[1]] if next(corners, True) else [q[0], new[1]], new])
            else:
                stubs.append([list(q), new])
            done["added"] += 1
    for i in rigid:
        wires[i] = [moved(point) for point in wires[i]]
    for element in sheet["elements"]:
        if element["id"] in names:
            element["pins"] = {pin: moved(point) for pin, point in element["pins"].items()}
    wires.extend(stubs)
    return done


def _groups(nets):
    by_net = {}
    for ref, net in nets.items():
        by_net.setdefault(net, set()).add(ref)
    return {frozenset(group) for group in by_net.values()}


def _faces(sheet, scale):
    faces = []
    for i, r in enumerate(sheet.get("regions") or []):
        if isinstance(r, dict) and "from" in r and "to" in r:
            (x0, y0), (x1, y1) = scaled(r["from"], scale), scaled(r["to"], scale)
            faces.append((str(r.get("id", i)), min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))
    return faces


def _face_states(layout, sheet, scale, prof, name):
    """For every body and label box of a part: the topmost tinted face it touches and whether it
    lies wholly on it. Faces are drawn in order, so one that holds the whole box hides those
    before it; their edges under the box do not show."""
    fp = footprint(layout.element(name), scale, prof)
    faces = _faces(sheet, scale)
    states = []
    upright = [b for b in fp.bodies if not isinstance(b, DiagBox)]
    for box in fp.bodies + fp.labels:
        bx0, by0, bx1, by1 = box.x0, box.y0, box.x1, box.y1
        if upright and not isinstance(box, DiagBox) and not any(box is b for b in fp.bodies):
            # A label: leave out the blank band on the side that faces away from the part.
            dx = (bx0 + bx1) / 2 - (min(b.x0 for b in upright) + max(b.x1 for b in upright)) / 2
            dy = (by0 + by1) / 2 - (min(b.y0 for b in upright) + max(b.y1 for b in upright)) / 2
            if abs(dy) >= abs(dx):
                by0, by1 = (by0, by1 - LABEL_AIR[1]) if dy > 0 else (by0 + LABEL_AIR[1], by1)
            else:
                bx0, bx1 = (bx0, bx1 - LABEL_AIR[0]) if dx > 0 else (bx0 + LABEL_AIR[0], bx1)
        states.append(_face_of(faces, bx0, by0, bx1, by1, upright=not isinstance(box, DiagBox)))
    return states


def _face_of(faces, bx0, by0, bx1, by1, upright=True):
    """The topmost tinted face a box touches and whether the box lies wholly on it."""
    for face, x0, y0, x1, y1 in reversed(faces):
        if bx1 <= x0 + EPS or bx0 >= x1 - EPS or by1 <= y0 + EPS or by0 >= y1 - EPS:
            continue
        within = upright and bx0 >= x0 - EPS and bx1 <= x1 + EPS and by0 >= y0 - EPS and by1 <= y1 + EPS
        return (face, "on" if within else "across")
    return (None, "clear")


def _problems(sheet, work, before, prof, names, notes=()):
    """Why the moved sheet cannot be used, as (checker code or None, message); empty when it can.
    names are the parts that moved or whose label moved, notes the indexes of moved free texts."""
    layout = Layout.from_dict(deepcopy(work))
    after = check(layout, prof)

    def issues(report):
        return Counter((i.level, i.code, i.message) for i in report.issues if i.level in ("error", "warning"))

    problems = [(code, message) for (_, code, message), _ in (issues(after) - issues(before)).items()]
    if after.ok and (abs(after.scale.x - before.scale.x) > EPS or abs(after.scale.y - before.scale.y) > EPS):
        problems.append((None, "图纸比例会变，其余对象都要跟着动"))
    if after.ok and not problems:
        was, now = _groups(before.nets), _groups(after.nets)
        if was != now:
            changed = sorted({ref for group in was ^ now for ref in group})
            problems.append((None, "接线会变，涉及 " + _listed(changed)))
    if after.ok and not problems:
        old = Layout.from_dict(deepcopy(sheet))
        for name in names:
            was = _face_states(old, sheet, before.scale, prof, name)
            now = _face_states(layout, work, after.scale, prof, name)
            for (old_face, old_how), (face, how) in zip(was, now):
                if (old_face, old_how) == (face, how):
                    continue
                if how == "across":
                    problems.append((None, f"{name} 的符号或标注会压在底色块 {face} 的边上"))
                elif face != old_face:
                    problems.append((None, f"{name} 的符号或标注会从{'底色块 ' + old_face if old_face else '空白处'}"
                                           f"挪到{'底色块 ' + face + ' 上' if face else '所有底色块之外'}，"
                                           "读图时会认错它属于哪一层"))

            def on_itself(drawing, scale):
                fp = footprint(drawing.element(name), scale, prof)
                return any(label.overlaps(body) for label in fp.labels for body in fp.bodies)

            # The checker lets a label sit on its own symbol as long as it clears the line between the pins.
            if on_itself(layout, after.scale) and not on_itself(old, before.scale):
                problems.append((None, f"{name} 的标注会压到它自己的符号上"))
        for index in notes:
            def state(drawing, raw, scale):
                box = annotation_box(drawing.annotations[index], scale, prof)
                return _face_of(_faces(raw, scale), box.x0, box.y0, box.x1, box.y1)

            (old_face, old_how), (face, how) = state(old, sheet, before.scale), state(layout, work, after.scale)
            said = repr(work["annotations"][index].get("text", ""))
            if (old_face, old_how) == (face, how):
                continue
            if how == "across":
                problems.append((None, f"文字 {said} 会压在底色块 {face} 的边上"))
            elif face != old_face:
                problems.append((None, f"文字 {said} 会从{'底色块 ' + old_face if old_face else '空白处'}"
                                       f"挪到{'底色块 ' + face + ' 上' if face else '所有底色块之外'}，"
                                       "读图时会认错它标的是哪一层"))
    return problems


def place(sheet, placement, prof, page_scale=None, report=None):
    """The projected sheet with a panel's moves applied.

    page_scale is the factor between this sheet and the printed page; with None
    only the lock is examined and nothing moves (the caller does not know the page
    yet). report, a dict, receives what was done."""
    lock = placement.get("lock")
    if lock:
        names = drifted(lock, sheet, prof)
        if names:
            raise LayoutChanged(
                f"这张论文子图锁定之后，工程的改动让自动排版变了：{_drift_text(names, sheet)} 的位置和锁定时不同，"
                "原来的微调是照旧位置做的，这次没有出图。请撤销这次工程改动，或在这张论文图上重新锁定"
                "（quick_edit 加 view，命令 {\"op\": \"lock\"}）")
    moves = placement.get("moves") or {}
    if report is not None:
        report.update(moves={k: list(v) for k, v in sorted(moves.items())},
                      locked=len(lock) - (OUTLINE in lock) if lock else 0, applied=False)
        if lock and OUTLINE in lock:
            report["frame_locked"] = True
    if not moves or page_scale is None:
        return sheet
    if not isinstance(page_scale, (int, float)) or not math.isfinite(page_scale) or page_scale <= 0:
        raise PlacementError("印刷比例无效")
    before = check(Layout.from_dict(deepcopy(sheet)), prof)
    if not before.ok:
        raise PlacementError("论文子图自身校验未通过，不能再叠加位移")
    scale = before.scale
    parts = {name: by for name, by in moves.items() if not name.startswith((LABEL, TEXT))}
    labels = {name[len(LABEL):]: by for name, by in moves.items() if name.startswith(LABEL)}
    texts = {name: by for name, by in moves.items() if name.startswith(TEXT)}
    known = set(movable(sheet))
    unknown = [name for name in parts if name not in known]
    if unknown:
        raise PlacementError(f"论文子图里没有可移动的器件 {_listed(unknown)}；现有 {_listed(sorted(known))}")
    elements = {e["id"]: e for e in sheet["elements"]}
    unknown = [LABEL + name for name in labels if name not in labelled(sheet)]
    if unknown:
        transformers = [name for name in labels if elements.get(name, {}).get("kind") == "transformer"]
        raise PlacementError(
            ("变压器的标注和变比暂不能单独精移（" + _listed(transformers) + "）" if transformers else
             f"论文子图里没有带标注的 {_listed(unknown)}；可移动的标注有 "
             + _listed(LABEL + name for name in labelled(sheet))))
    annotations = sheet.get("annotations") or []
    unknown = [name for name in texts if not name[len(TEXT):].isdigit() or int(name[len(TEXT):]) >= len(annotations)]
    if unknown:
        raise PlacementError(f"论文子图里没有文字 {_listed(unknown)}；现有 "
                             + (_listed(f"{TEXT}{i}" for i in range(len(annotations))) or "无"))

    def units(by):
        return (by[0] / 10 / page_scale / scale.x, by[1] / 10 / page_scale / scale.y)

    def to_mm(vector):
        return math.hypot(vector[0] * scale.x, vector[1] * scale.y) * page_scale * 10

    def text(name):
        dx, dy = moves[name]
        return f"{name} ({dx:g}, {dy:g}) mm"

    order = sorted(moves)
    clusters = _clusters(sheet, parts)

    def corners_of(cluster):
        d = units(parts[cluster[0]])
        if len(cluster) == 1:
            return _bends(sheet, cluster[0], d)
        if abs(d[0]) <= EPS or abs(d[1]) <= EPS:
            return 0
        return sum(how == "stub" for _, how, *_ in _plan(sheet, set(cluster), d)[1])

    bends = sum(corners_of(cluster) for cluster in clusters)
    if bends > BENDS_MAX:
        raise PlacementError(f"这批位移里有 {bends} 处引线要拐弯，超过 {BENDS_MAX} 处；请分成横、竖两步移动")
    owners = sorted({*parts, *labels})
    first = None
    for corners in product((True, False), repeat=bends):
        work = deepcopy(sheet)
        # Hold the paper scale: refitting the sheet would move every other object.
        work.setdefault("drawing_scale", [scale.x, scale.y])
        turn = iter(corners)
        done = Counter()
        for cluster in clusters:
            d = units(parts[cluster[0]])
            done += (_carry(work, cluster[0], d, turn, to_mm) if len(cluster) == 1
                     else _carry_together(work, set(cluster), d, turn, to_mm))
        for name, by in texts.items():
            note = work["annotations"][int(name[len(TEXT):])]
            note["at"] = [round(v + u, PLACED_DIGITS) for v, u in zip(note["at"], units(by))]
        # The checker is shown each moved label through label_offset, which moves the box it budgets
        # for that label. The sheet that is typeset keeps the label where it is: see typeset_nudges.
        shown = deepcopy(work) if labels else work
        for element in shown["elements"] if labels else ():
            if element["id"] in labels:
                opts = element.setdefault("opts", {})
                old = opts.get("label_offset") or [0, 0]
                opts["label_offset"] = [round(v + u, PLACED_DIGITS) for v, u in zip(old, units(labels[element["id"]]))]
        problems = _problems(sheet, shown, before, prof, owners, [int(name[len(TEXT):]) for name in texts])
        if not problems:
            break
        first = first or (problems, done["held"])
    else:
        problems, held = first
        said = "；".join(dict.fromkeys(message for _, message in problems))
        if held and any(code == "too-short" for code, _ in problems):
            # The checker's sentence asks to move the pins apart, which is the one thing a slide cannot do.
            said = ("器件前端接在固定的节点上，沿自身方向只能让符号在两端之间滑动，器件要缩短两倍位移，"
                    "现有长度不够（" + said + "）")
        raise PlacementError("移动 " + "、".join(text(n) for n in order) + " 后不能出图：" + said
                             + "。位移没有生效，可改小位移或撤销（reset）")
    untouched = {k: v for k, v in positions(sheet).items() if k not in moves and k != WIRES}
    if untouched != {k: v for k, v in positions(work).items() if k not in moves and k != WIRES}:
        raise RuntimeError("placement moved an object that was not named")
    grown = None
    if lock and OUTLINE in lock or report is not None:
        was, now = outline(sheet, prof), outline(shown, prof)
        grown = [round((now[2] - now[0] - was[2] + was[0]) * page_scale * 10, 3) + 0.0,
                 round((now[3] - now[1] - was[3] + was[1]) * page_scale * 10, 3) + 0.0] if was != now else None
        if grown and lock and OUTLINE in lock:
            corner = [round((now[0] - was[0]) * page_scale * 10, 3) + 0.0, round((now[1] - was[1]) * page_scale * 10, 3) + 0.0]
            change = (f"宽高变化 ({grown[0]:g}, {grown[1]:g}) mm" if any(grown)
                      else f"整体挪动 ({corner[0]:g}, {corner[1]:g}) mm")
            raise Held(
                "移动 " + "、".join(text(n) for n in order) + f" 会让这幅子图的外框{change}，"
                "页面上其余内容都要跟着挪。这幅子图锁定了画幅，位移没有生效；可改小位移，"
                "或重新锁定时不带 frame", "frame", change=change)
    if report is not None:
        def cm(by):
            return [round(v, PLACED_DIGITS) for v in (units(by)[0] * scale.x, units(by)[1] * scale.y)]

        report.update(applied=True, page_scale=page_scale, wires_lengthened=done["lengthened"],
                      wires_added=done["added"], slid_between_pins=done["held"],
                      sheet_cm={name: cm(moves[name]) for name in order})
        if done["together"]:
            report.update(moved_together=done["together"], wires_carried=done["wires_carried"])
        if grown:
            report["outline_grew_mm"] = grown
        if labels:
            layout = Layout.from_dict(deepcopy(shown))
            nudges = {}
            for name, by in sorted(labels.items()):
                box = footprint(layout.element(name), scale, prof).labels[0]
                nudges[name] = {"kind": elements[name]["kind"], "cm": [v / 10 / page_scale for v in by],
                                "box": [box.x0, box.y0, box.x1, box.y1]}
            # For the typesetter only; figure_composition takes it out before the report is kept.
            report["nudges"] = nudges
    return work


def _group_end(text, start):
    """Index of the brace that closes the group opened at text[start]."""
    depth, i = 0, start
    while i < len(text):
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _label_spans(block):
    """Where one part's emitted TeX holds lettering: the group of a CircuitikZ label key, and the
    text of a node that has any."""
    spans = []
    for match in re.finditer(r"(?<![A-Za-z>*])l[\^_]?=\{", block):
        end = _group_end(block, match.end() - 1)
        if end > match.end():
            spans.append((match.end(), end))
    offset = 0
    for line in block.splitlines(keepends=True):
        text = line.rstrip()
        if text.lstrip().startswith("\\node") and text.endswith("};"):
            close = len(text) - 2
            depth, i = 0, close
            while i >= 0:
                if text[i] in "{}" and (i == 0 or text[i - 1] != "\\"):
                    depth += 1 if text[i] == "}" else -1
                    if depth == 0:
                        break
                i -= 1
            if i >= 0 and close - i > 1:
                spans.append((offset + i + 1, offset + close))
        offset += len(line)
    return spans


def typeset_nudges(tex, nudges, scale, box=None):
    """The emitted TeX of a panel with each moved label shifted inside its own box.

    nudges comes from place(): part -> kind, shift in centimetres of this picture and the box the
    checker budgets for the moved label. The label stays the node CircuitikZ or the emitter made
    it, so the shift is exact and starts from where the label is printed without a move. The
    emitter marks each part's TeX with a comment line; a part whose lettering cannot be told
    apart there is refused instead of being guessed. box, the panel's outline in centimetres, is
    returned enlarged by any label that now reaches outside it, and the picture is told as much."""
    reach = []
    for name, nudge in nudges.items():
        marker = f"% ---- {name} ({nudge['kind']}) ----\n"
        if tex.count(marker) != 1:
            raise PlacementError(f"排版结果里找不到 {name} 这一个器件，它的标注位移没有生效")
        start = tex.index(marker) + len(marker)
        stops = [i for i in (tex.find("% ---- ", start), tex.find("\\end{circuitikz}", start)) if i >= 0]
        end = min(stops) if stops else len(tex)
        block = tex[start:end]
        if "\\\\" in block:
            raise PlacementError(f"{name} 的标注分了行，暂不能精移")
        spans = _label_spans(block)
        if len(spans) != 1:
            raise PlacementError(f"{name} 的排版结果里有 {len(spans)} 处文字，分不清哪一处是标注，"
                                 "它的标注位移没有生效")
        a, b = spans[0]
        dx, dy = (round(v, NUDGE_DIGITS) + 0.0 for v in nudge["cm"])
        block = block[:a] + f"\\CDnudge{{{dx:.{NUDGE_DIGITS}f}cm}}{{{dy:.{NUDGE_DIGITS}f}cm}}{{{block[a:b]}}}" + block[b:]
        tex = tex[:start] + block + tex[end:]
        if box is not None:
            x0, y0, x1, y1 = nudge["box"]
            if x0 < box[0] - EPS or y0 < box[1] - EPS or x1 > box[2] + EPS or y1 > box[3] + EPS:
                reach.append((x0, y0, x1, y1))
    if "\\begin{circuitikz}" not in tex:
        raise PlacementError("这幅子图不是电路图，标注不能精移")
    tex = tex.replace("\\begin{circuitikz}", NUDGE_TEX + "\\begin{circuitikz}", 1)
    if reach:
        # The shifted ink is outside the label's own box, so the picture does not know about it.
        paths = "".join(f"\\path ({a[0]:.5f},{a[1]:.5f}) rectangle ({b[0]:.5f},{b[1]:.5f});\n"
                        for a, b in ((unscaled(r[:2], scale), unscaled(r[2:], scale)) for r in reach))
        at = tex.rindex("\\end{circuitikz}")
        tex = tex[:at] + "% ---- room for moved labels ----\n" + paths + tex[at:]
        box = [min([box[0], *(r[0] for r in reach)]), min([box[1], *(r[1] for r in reach)]),
               max([box[2], *(r[2] for r in reach)]), max([box[3], *(r[3] for r in reach)])]
    return tex, box


def panel_index(comp, panel=None):
    """Which subfigure of a composition the reader means; panel is its 1-based number or caption."""
    choices = [i for i, p in enumerate(comp["subfigures"])
               if p["kind"] in KINDS and (p["kind"] != "detail" or "instance" in p)]
    if not choices:
        raise PlacementError(f"组合图 {comp['id']} 里没有按工程重新排出来的论文子图；普通电路子图直接改源图坐标")
    if panel is None:
        if len(choices) > 1:
            raise PlacementError("这张组合图有几幅论文子图，请用 panel 指明第几幅（从 1 起）或它的图题："
                                 + "、".join(f"{i + 1} {comp['subfigures'][i].get('caption', '')}".strip() for i in choices))
        return choices[0]
    if type(panel) is int and panel - 1 in choices:
        return panel - 1
    named = [i for i in choices if comp["subfigures"][i].get("caption") == panel]
    if len(named) != 1:
        raise PlacementError(f"找不到论文子图 {panel!r}；可选 "
                             + "、".join(f"{i + 1} {comp['subfigures'][i].get('caption', '')}".strip() for i in choices))
    return named[0]


def automatic(raw, profile, path, comp, index):
    """The panel's sheet as the projection draws it, before any hand placement."""
    from .figure_composition import source_table
    panel = {k: v for k, v in comp["subfigures"][index].items() if k != FIELD}
    return source_table(raw, path, panel, profile, caption_pt=comp.get("font_pt", 8), surface=comp.get("surface"))[0]


OPS = ("move", "reset", "lock", "unlock")
REFERENCE = """Paper-view placement (quick_edit with view = a composition id; only these commands apply).
The moves are stored on that paper view in printed millimetres; the electrical drawing, its
netlist and the confirmed wiring baseline are not touched. Names come from figure_objects(view=...):
a part ("RC"), the lettering of a part ("label:Cs") or a free text ("text:0").
1. {"op":"move","target":"RC","by_mm":[3,0]} (or "targets":[...]): right and up on the printed page,
   added to what the object already has. Only that part moves: a lead running along the move is
   lengthened or shortened, a pin on a wire running along the move slides on it, otherwise a short
   stub joins the old point to the pin; a part held between two junctions slides between them along
   its own line. Parts moved together that are joined to each other go as one piece with the wires
   between them. "label:<part>" moves only the lettering, by exactly these millimetres from where
   it is printed now (do not use opts.label_offset for that: it re-anchors the label and the first
   2 mm prints as about 3 mm). Refused, with the reason, when the checker finds a new problem, any
   pin would change its group, or a symbol or label would lie across a tinted face's edge or on
   another face.
2. {"op":"reset"} or {"op":"reset","target":"RC"}: drop all moves, or one object's.
3. {"op":"lock"} or {"op":"lock","targets":[...]}: record where the automatic layout puts things
   now. The first move on a never-locked view locks all of it. While locked, a move that would
   rescale the whole page is refused, and a later project change that makes the automatic layout
   put a locked object elsewhere stops the export (status stale) until you lock again or undo it.
   {"op":"lock","frame":true} also holds the panel's outline: a move that would change it is
   refused, so the page keeps its size and nothing else shifts on it.
4. {"op":"unlock"}: the page may rescale with the moves and follow a new automatic layout.
A PDF or SVG export is measured against the same page without the moves; the manifest's placement_check
gives the printed move of the lettering and whether anything else moved, and a page that does not
show the asked millimetres is not exported."""


def typeset_scales(log):
    """Panel index -> the scale TeX used, from the lines a composed page writes to its log."""
    return {int(i): float(v) for i, v in re.findall(r"^CD-panel-scale (\d+)=([\d.eE+-]+)$", log, re.MULTILINE)}


def edit(raw, profile, path, composition_id, commands, panel=None, typeset_ratio=None):
    """Apply placement commands to one paper panel of a copy of the project.

    move   {"op": "move", "target": "RC", "by_mm": [3, 0]}   right and up, printed millimetres, added to
                                                              what the part already has
    reset  {"op": "reset"} or with "target"                    drop the moves (all, or one part's)
    lock   {"op": "lock"} or with "targets": [...]             record where the automatic layout puts things;
                                                              with "frame": true the panel's outline as well
    unlock {"op": "unlock"}                                    the page may rescale and reflow freely

    The first move on a panel that was never locked locks all of it. typeset_ratio (panel index ->
    typeset scale over estimated scale, from a build of the view without moves) makes the check run
    at the printed scale. Returns the new table, one line per command and the panel's placement
    report. Raises PlacementError; the project is not changed."""
    from .figure_composition import UnavailableFigureSource, render
    from .figure_style import paper_profile
    from .profiles import get_profile
    if not isinstance(commands, list) or not commands or len(commands) > MOVES_MAX:
        raise PlacementError(f"commands 需要 1..{MOVES_MAX} 条命令")
    table = deepcopy(raw)
    comp = next((c for c in table.get("figure", {}).get("compositions", []) if c.get("id") == composition_id), None)
    if comp is None:
        known = [c.get("id") for c in table.get("figure", {}).get("compositions", [])]
        raise PlacementError(f"找不到组合图 {composition_id}；现有 {_listed(known) if known else '无'}")
    index = panel_index(comp, panel)
    target = comp["subfigures"][index]
    placement = deepcopy(target.get(FIELD, {}))
    moves = placement.setdefault("moves", {})
    sheet = None
    applied = []
    for number, command in enumerate(commands, 1):
        if not isinstance(command, dict) or command.get("op") not in OPS:
            raise PlacementError(f"第 {number} 条：论文图上的命令是 " + "、".join(OPS))
        op = command["op"]
        extra = set(command) - {"op", *{"move": ("target", "targets", "by_mm"), "reset": ("target",),
                                       "lock": ("targets", "frame"), "unlock": ()}[op]}
        if extra:
            raise PlacementError(f"第 {number} 条：{op} 不认识 {_listed(sorted(extra))}")
        if op == "move":
            names = command.get("targets", [command.get("target")])
            by = command.get("by_mm")
            if (("target" in command) == ("targets" in command) or not isinstance(names, list) or not names
                    or any(not isinstance(n, str) for n in names) or len(set(names)) != len(names)
                    or not isinstance(by, list) or len(by) != 2
                    or any(type(v) not in (int, float) or not math.isfinite(v) for v in by) or not any(by)):
                raise PlacementError(f"第 {number} 条：move 需要 target（或 targets 列表）和 by_mm [右移, 上移]"
                                     "（印刷毫米，不全为 0）")
            for name in names:
                if name == LABEL or name.startswith(TEXT) and not name[len(TEXT):].isdigit():
                    raise PlacementError(f"第 {number} 条：{name!r} 不是对象名：标注写 label:器件，文字写 text:序号（从 0 起）")
                old = moves.get(name, [0, 0])
                total = [round(old[0] + by[0], PLACED_DIGITS), round(old[1] + by[1], PLACED_DIGITS)]
                if any(abs(v) > MOVE_LIMIT_MM for v in total):
                    raise PlacementError(f"第 {number} 条：{name} 累计位移超过 {MOVE_LIMIT_MM:g} mm")
                if any(total):
                    moves[name] = total
                else:
                    moves.pop(name, None)
                applied.append(f"{name} 移动 ({by[0]:g}, {by[1]:g}) mm，累计 ({total[0]:g}, {total[1]:g}) mm")
            if "lock" not in placement:
                sheet = sheet or automatic(table, profile, path, comp, index)
                placement["lock"] = witness(sheet)
                applied.append(f"这张论文子图此前没有锁定，已按现在的自动排版锁定 {len(placement['lock'])} 个对象")
        elif op == "reset":
            name = command.get("target")
            if name is None:
                applied.append(f"撤销全部位移（{len(moves)} 个对象）")
                moves.clear()
            elif name in moves:
                applied.append(f"撤销 {name} 的位移 ({moves[name][0]:g}, {moves[name][1]:g}) mm")
                del moves[name]
            else:
                raise PlacementError(f"第 {number} 条：{name} 没有位移可撤销；有位移的是 {_listed(sorted(moves)) or '无'}")
        elif op == "lock":
            sheet = sheet or automatic(table, profile, path, comp, index)
            names = command.get("targets")
            if names is not None and (not isinstance(names, list) or not names
                                      or any(not isinstance(n, str) for n in names)):
                raise PlacementError(f"第 {number} 条：lock 的 targets 需要对象名列表")
            frame = command.get("frame", False)
            if type(frame) is not bool:
                raise PlacementError(f"第 {number} 条：lock 的 frame 需要 true 或 false")
            placement["lock"] = witness(sheet, names, paper_profile(get_profile(profile), sheet) if frame else None)
            applied.append((f"按现在的自动排版锁定 {len(placement['lock']) - frame} 个对象" if names is None
                            else f"锁定 {_listed(names)}")
                           + ("，并锁定画幅：位移不能改变这幅子图的外框" if frame else ""))
        else:
            placement["lock"] = False
            applied.append("解除锁定：整页可以随位移缩放，工程改动后按新的自动排版出图")
    if not moves:
        placement.pop("moves")
    if placement and not (set(placement) == {"lock"} and placement["lock"] is False):
        target[FIELD] = placement
    else:
        target.pop(FIELD, None)
    try:
        _, rows = render(table, profile, path, comp, typeset_ratio=typeset_ratio)
    except Held as exc:
        if any(command.get("op") == "move" for command in commands):
            raise PlacementError(str(exc)) from None
        raise PlacementError(_cannot_lock(exc, comp, index)) from None
    except (UnavailableFigureSource, PlacementError, LayoutChanged) as exc:
        raise PlacementError(str(exc)) from None
    report = rows[index].get("placement", {"moves": {}, "locked": 0, "applied": False})
    if report.get("applied"):
        report["page_scale_source"] = SCALE_MEASURED if index in (typeset_ratio or {}) else SCALE_ESTIMATED
    return {"table": table, "applied": applied, "composition_id": composition_id, "panel": index + 1,
            "placement": report}


def _cannot_lock(held: Held, comp, index) -> str:
    """Why a lock is refused when the commands moved nothing: moves already on the page stand
    against it.  (The refusal used to read "位移后…位移没有生效；可改小位移" for a lone lock.)"""
    if held.kind == "frame":
        moves = (comp["subfigures"][index].get(FIELD) or {}).get("moves") or {}
        return (f"第 {index + 1} 幅子图现在不能连画幅一起锁定：这幅子图上已有的位移（{_listed(sorted(moves))}）"
                f"已经让它的外框{held.facts['change']}，锁定画幅以后外框不能变。"
                "先撤销或改小这些位移（reset、move），或锁定时不带 frame")
    where = "，".join(f"第 {k + 1} 幅子图的 {_listed(sorted(moves))}" for k, moves in enumerate(
        (panel.get(FIELD) or {}).get("moves") or {} for panel in comp["subfigures"]) if moves)
    return (f"第 {held.facts['panel'] + 1} 幅子图现在不能锁定：页面上已有的位移（{where}）已经让它的印刷比例从 "
            f"{held.facts['was']:.4g} 变成 {held.facts['now']:.4g}，锁定的子图不允许这样缩放。"
            "先撤销或改小那些位移（reset、move），再锁定；不锁定时照现在的比例出图")


def objects(raw, profile, path, composition_id, panel=None, typeset_ratio=None):
    """The movable parts of one paper panel with their printed positions and moves."""
    from .figure_composition import render
    from .figure_style import paper_profile
    from .profiles import get_profile
    comp = next((c for c in raw.get("figure", {}).get("compositions", []) if c.get("id") == composition_id), None)
    if comp is None:
        raise PlacementError(f"找不到组合图 {composition_id}")
    index = panel_index(comp, panel)
    placement = comp["subfigures"][index].get(FIELD, {})
    sheet = automatic(raw, profile, path, comp, index)
    prof = paper_profile(get_profile(profile), sheet)
    lock = placement.get("lock")
    stale = drifted(lock, sheet, prof) if lock else []
    scale = None
    if not stale:
        scale = render(raw, profile, path, comp, typeset_ratio=typeset_ratio)[1][index]["scale"]
        scale *= (typeset_ratio or {}).get(index, 1.0)
    report = check(Layout.from_dict(deepcopy(sheet)), prof)
    drawing: Scale = report.scale
    moves = placement.get("moves", {})

    def at_mm(points):
        # Millimetres on the printed page from the panel's own origin, before any move.
        xs = [p[0] * drawing.x for p in points]
        ys = [p[1] * drawing.y for p in points]
        return [round(sum(xs) / len(xs) * scale * 10, 2), round(sum(ys) / len(ys) * scale * 10, 2)]

    rows = []
    for e in sheet.get("elements", []):
        if e["id"] not in movable(sheet):
            continue
        row = {"id": e["id"], "kind": e["kind"]}
        if e.get("label"):
            row["label"] = e["label"]
        if scale:
            row["at_mm"] = at_mm(e["pins"].values())
        if e["id"] in moves:
            row["moved_mm"] = list(moves[e["id"]])
        rows.append(row)
    elements = {e["id"]: e for e in sheet.get("elements", [])}
    labels = [{"id": LABEL + name, "text": elements[name]["label"],
               **({"moved_mm": list(moves[LABEL + name])} if LABEL + name in moves else {})}
              for name in labelled(sheet)]
    texts = [{"id": f"{TEXT}{i}", "text": a.get("text", ""), **({"at_mm": at_mm([a["at"]])} if scale else {}),
              **({"moved_mm": list(moves[f"{TEXT}{i}"])} if f"{TEXT}{i}" in moves else {})}
             for i, a in enumerate(sheet.get("annotations") or [])]
    return {"composition_id": composition_id, "panel": index + 1, "kind": comp["subfigures"][index]["kind"],
            "caption": comp["subfigures"][index].get("caption"), "page_scale": scale,
            **({"page_scale_source": SCALE_MEASURED if index in (typeset_ratio or {}) else SCALE_ESTIMATED}
               if scale else {}),
            "lock": ("解除" if lock is False else "未锁定" if not lock else "已变" if stale else "有效"),
            **({"locked": len(lock) - (OUTLINE in lock), "frame_locked": OUTLINE in lock} if lock else {}),
            **({"changed": sorted_drift(stale, sheet)} if stale else {}),
            "objects": rows, "labels": labels, "texts": texts}


MM_PER_PT = 25.4 / 72   # a PDF point


def tag_reference(tex, placed):
    """Give each requested label or free text its own ink in the private, unmoved PDF only.

    Read the panel and the owner's TeX before applying any nudges. This lets the PDF check identify
    the exact original characters even for repeated labels and identical moves in several panels.
    None of these colours enters the delivered TeX, PDF or SVG.
    """
    from .compile import _panel_label
    edits, targets = [], {}
    for row in placed:
        if not row.get("applied"):
            continue
        panel, moves = row["panel"], row["moves"]
        start = tex.find(r"\sbox{\CDpanel" + _panel_label(panel - 1) + "}{")
        end = tex.find(r"\end{circuitikz}", start) if start >= 0 else -1
        for name, by in moves.items():
            if not name.startswith((LABEL, TEXT)):
                continue
            owner = name[len(LABEL):] if name.startswith(LABEL) else None
            carried = moves.get(owner, (0, 0))
            vector = [a + b for a, b in zip(by, carried)]
            if not any(vector):
                continue
            # Reserve a distinct non-grey RGB triple per target. PDFium reads the original bytes.
            n = len(targets) + 1
            rgb = (17, n // 256, n % 256)
            if rgb[1] > 255:
                raise PlacementError("待核对的标注过多，请分开导出")
            targets[rgb] = {"panel": panel, "target": name, "asked_mm": vector}
            if end < 0:
                continue
            part = tex[start:end]
            if owner is not None:
                marks = list(re.finditer(r"(?m)^% ---- " + re.escape(owner) + r" \([^\n]*\) ----\n", part))
                if len(marks) != 1:
                    continue
                index, offset = 0, marks[0].end()
            else:
                mark = "% ---- annotations ----\n"
                if part.count(mark) != 1:
                    continue
                index, offset = int(name[len(TEXT):]), part.index(mark) + len(mark)
            spans = _label_spans(part[offset:].split("% ---- ", 1)[0])
            if index >= len(spans) or (owner is not None and len(spans) != 1):
                continue
            a, b = spans[index]
            edits.append((start + offset + a, start + offset + b, rgb))
    for a, b, rgb in sorted(edits, reverse=True):
        ink = ",".join(map(str, rgb))
        tex = tex[:a] + r"{\color[RGB]{" + ink + "}" + tex[a:b] + "}" + tex[b:]
    return tex, targets


def _check_targets(result, targets, colors, pairs, candidates, blocks, old, new):
    """A neighbour with the right displacement cannot account for this target's own ink."""
    matched = {i: (j, candidates[k][0]) for i, j, k, _ in pairs}
    result["targets"] = []
    for rgb, target in targets.items():
        indices = [i for i, ink in enumerate(colors) if ink == rgb]
        detail = {**target, "characters": len(indices)}
        result["targets"].append(detail)
        name = f"第 {target['panel']} 幅子图的 {target['target']}"
        if not indices or any(i not in matched for i in indices):
            result.update(status="未能逐个核对", note=f"无法逐字定位{name}，不能确认该项位移")
            return
        errors = []
        for i in indices:
            j, block = matched[i]
            x, y = blocks[block]
            dx, dy = target["asked_mm"]
            errors.append(math.hypot(new[j][1] - old[i][1] - x - dx, new[j][2] - old[i][2] - y - dy))
        detail["error_mm"] = round(max(errors), 4)
        if max(errors) > ERROR_LIMIT_MM:
            result.update(status="不一致", note=f"{name} 的实际位移与要求相差 {max(errors):.3f} mm")
            return


def _glyphs(path, colors=None):
    """Every printed character of a one-page PDF with the left and bottom of its box, and the
    page size, in millimetres."""
    import ctypes
    import pypdfium2 as pdfium
    from .pdf_text import _PDF_LOCK
    with _PDF_LOCK:
        pdf = pdfium.PdfDocument(str(path))
        try:
            page = pdf[0]
            text = page.get_textpage()
            found = []
            for i in range(text.count_chars()):
                char = text.get_text_range(i, 1)
                if char.strip():
                    left, bottom, _, _ = text.get_charbox(i)
                    found.append((char, left * MM_PER_PT, bottom * MM_PER_PT))
                    if colors is not None:
                        rgba = [ctypes.c_uint() for _ in range(4)]
                        ok = pdfium.raw.FPDFText_GetFillColor(text, i, *rgba)
                        colors.append(tuple(c.value for c in rgba[:3]) if ok else None)
            size = [v * MM_PER_PT for v in page.get_size()]
            text.close()
            page.close()
        finally:
            pdf.close()
    return found, size


def without_moves(raw, composition_id):
    """A copy of the project whose paper view has no hand moves: the page a PDF is measured against."""
    table = deepcopy(raw)
    comp = next(c for c in table["figure"]["compositions"] if c.get("id") == composition_id)
    for panel in comp["subfigures"]:
        if isinstance(panel.get(FIELD), dict):
            panel[FIELD].pop("moves", None)
            if not panel[FIELD]:
                del panel[FIELD]
    return table, comp


def expected_moves(moves, lettering=False):
    """The printed moves lettering can show for one panel's moves: a part carries its label, and
    a label moved on a moved part shows both. With lettering, only the moves of labels and texts:
    those always print characters, so a page that shows none of them did not take the move."""
    found = []
    for name, by in moves.items():
        if lettering and not name.startswith((LABEL, TEXT)):
            continue
        owner = moves.get(name[len(LABEL):]) if name.startswith(LABEL) else None
        vector = [by[0] + (owner[0] if owner else 0), by[1] + (owner[1] if owner else 0)]
        if vector not in found and any(vector):
            found.append(vector)
    return found


def _least_cost(cost):
    """Row -> column of a square cost matrix at the least total cost (Kuhn-Munkres with potentials)."""
    n = len(cost)
    u, v, match, way = [0.0] * (n + 1), [0.0] * (n + 1), [0] * (n + 1), [0] * (n + 1)
    for i in range(1, n + 1):
        match[0] = i
        column = 0
        least = [math.inf] * (n + 1)
        used = [False] * (n + 1)
        while True:
            used[column] = True
            row, delta, following = match[column], math.inf, 0
            for j in range(1, n + 1):
                if not used[j]:
                    current = cost[row - 1][j - 1] - u[row] - v[j]
                    if current < least[j]:
                        least[j], way[j] = current, column
                    if least[j] < delta:
                        delta, following = least[j], j
            for j in range(n + 1):
                if used[j]:
                    u[match[j]] += delta
                    v[j] -= delta
                else:
                    least[j] -= delta
            column = following
            if match[column] == 0:
                break
        while column:
            match[column] = match[way[column]]
            column = way[column]
    chosen = [0] * n
    for j in range(1, n + 1):
        chosen[match[j] - 1] = j - 1
    return chosen


def _pair(old, new, offsets, reach):
    """Pair the characters of two pages, like with like, so that their displacements lie as close
    as can be to the given offsets.

    Taking each character's nearest partner in turn goes wrong when two equal letters stand as
    far apart as a block of the page has shifted ("ll" 0.78 mm apart on a panel that moved
    0.78 mm): the first letter takes the second one's old place. Here every group of characters
    that could be confused is paired as a whole at the least total distance. Returns
    [(old index, new index, offset index, distance)] for pairs within reach of an offset."""
    cells = {}
    for j, (char, x, y) in enumerate(new):
        cells.setdefault((char, math.floor(x / reach), math.floor(y / reach)), []).append(j)
    edges = {}
    for i, (char, x, y) in enumerate(old):
        for k, (dx, dy) in enumerate(offsets):
            cx, cy = math.floor((x + dx) / reach), math.floor((y + dy) / reach)
            for j in (j for a in (cx - 1, cx, cx + 1) for b in (cy - 1, cy, cy + 1) for j in cells.get((char, a, b), ())):
                off = math.hypot(new[j][1] - x - dx, new[j][2] - y - dy)
                if off <= reach and off < edges.get((i, j), (math.inf, 0))[0]:
                    edges[(i, j)] = (off, k)
    group = {}

    def root(node):
        while group.setdefault(node, node) != node:
            group[node] = group[group[node]]
            node = group[node]
        return node

    for i, j in edges:
        group[root(("old", i))] = root(("new", j))
    clusters = {}
    for i, j in edges:
        clusters.setdefault(root(("old", i)), []).append((i, j))
    pairs = []
    unpaired = reach * 4    # dearer than any pair, so that a character is left alone only for want of a partner
    for members in clusters.values():
        rows, columns = sorted({i for i, _ in members}), sorted({j for _, j in members})
        if len(rows) == len(columns) == 1:
            chosen = [(rows[0], columns[0])]
        else:
            size = max(len(rows), len(columns))
            cost = [[edges.get((rows[a], columns[b]), (unpaired, 0))[0] if a < len(rows) and b < len(columns) else unpaired
                     for b in range(size)] for a in range(size)]
            chosen = [(rows[a], columns[b]) for a, b in enumerate(_least_cost(cost))
                      if a < len(rows) and b < len(columns) and (rows[a], columns[b]) in edges]
        pairs += [(i, j, edges[(i, j)][1], edges[(i, j)][0]) for i, j in chosen]
    return pairs


def measure(reference, moved, expected, grew=False, required=(), targets=None):
    """What the moves did on the printed page, read from the two PDFs.

    reference is the page without hand moves, moved the page with them, expected the moves in
    printed millimetres that lettering may show (expected_moves), required those of them that
    must show at least one character (moved labels and texts). Every character of one page is
    paired with a like character of the other so that it either kept its place or went by one
    of the expected moves (_pair). Only when a panel's outline changed (grew) or the page changed
    size can the rest move as well, a panel or caption being centred again: such blocks are found
    by the displacement most unexplained characters share, and the expected moves are then looked
    for from each block. A character near an expected move, but not on it, gives how far off the
    move is; one that fits nothing is astray."""
    try:
        colors = []
        old, old_size = _glyphs(reference, colors) if targets else _glyphs(reference)
        new, new_size = _glyphs(moved)
    except Exception as exc:   # pdfium raises its own error types; a failed reading is reported, not fatal
        return {"status": "未能实测", "note": f"读不出 PDF 里的字符位置：{exc}"}
    if sorted(g[0] for g in old) != sorted(g[0] for g in new):
        return {"status": "未能实测", "note": "带位移和不带位移的两页字符不一样多，无法逐个比对"}
    same_page = all(abs(a - b) <= MATCH_MM for a, b in zip(old_size, new_size))
    reflowed = grew or not same_page
    expected = [list(v) for v in expected]
    blocks = [(0.0, 0.0)]      # displacements of whole parts of the page; the first is "did not move"

    def tolerance(block, move):
        if move is None:
            return MATCH_MM if block == 0 else 2 * MATCH_MM
        # The typeset scale is known to about one part in ten thousand of the move.
        return MATCH_MM + 1e-3 * math.hypot(*expected[move]) + (MATCH_MM if block else 0)

    while True:
        candidates = ([(b, None, shift) for b, shift in enumerate(blocks)]
                      + [(b, e, (shift[0] + v[0], shift[1] + v[1])) for b, shift in enumerate(blocks)
                         for e, v in enumerate(expected)])
        pairs = _pair(old, new, [c[2] for c in candidates], SEARCH_MM)
        if not reflowed or len(blocks) >= BLOCKS_MAX:
            break
        fitted = [(i, j) for i, j, k, off in pairs if off <= tolerance(*candidates[k][:2])]
        placed_old, placed_new = {i for i, _ in fitted}, {j for _, j in fitted}
        was = [g for i, g in enumerate(old) if i not in placed_old]
        now = [g for j, g in enumerate(new) if j not in placed_new]
        votes = {}
        for char, x, y in was:
            for other, u, v in now:
                if other == char:
                    votes.setdefault((round((u - x) / MATCH_MM), round((v - y) / MATCH_MM)), []).append((u - x, v - y))
        found = None
        for samples in sorted(votes.values(), key=len, reverse=True):
            shift = (sum(s[0] for s in samples) / len(samples), sum(s[1] for s in samples) / len(samples))
            if len(samples) < 2:
                break
            if all(math.hypot(shift[0] - b[0], shift[1] - b[1]) > 2 * MATCH_MM for b in blocks):
                found = shift
                break
        if found is None:
            break
        blocks.append(found)
    still, carried = [], {b: [] for b in range(1, len(blocks))}
    shown = {e: [] for e in range(len(expected))}       # move -> [(block, old glyph, new glyph, exact)]
    paired = set()
    for i, j, k, off in pairs:
        block, move, _ = candidates[k]
        if move is not None:
            shown[move].append((block, old[i], new[j], off <= tolerance(block, move)))
        elif off <= tolerance(block, None):
            (carried[block] if block else still).append((old[i], new[j]))
        else:
            continue
        paired.add(i)
    astray = [g for i, g in enumerate(old) if i not in paired]
    unseen = [e for e, rows in shown.items() if not any(row[3] for row in rows)]
    for block in range(1, len(blocks)):
        # A short run that went almost, but not exactly, where a move was asked is that move gone wrong.
        if not carried[block] or len(carried[block]) > SHORT_RUN:
            continue
        near = min(((math.hypot(blocks[block][0] - blocks[other][0] - expected[e][0],
                                blocks[block][1] - blocks[other][1] - expected[e][1]), e, other)
                    for e in unseen for other in range(len(blocks)) if other != block), default=None)
        if near and near[0] <= SEARCH_MM:
            shown[near[1]] += [(near[2], o, n, False) for o, n in carried[block]]
            carried[block] = []
    by_move = []
    worst = 0.0
    for e, vector in enumerate(expected):
        rows = [(n[1] - o[1] - blocks[block][0], n[2] - o[2] - blocks[block][1]) for block, o, n, _ in shown[e]]
        entry = {"asked_mm": list(vector), "characters": len(rows)}
        if rows:
            off = max(math.hypot(dx - vector[0], dy - vector[1]) for dx, dy in rows)
            worst = max(worst, off)
            entry.update(measured_mm=[round(sum(r[0] for r in rows) / len(rows), 4),
                                      round(sum(r[1] for r in rows) / len(rows), 4)], error_mm=round(off, 4))
        by_move.append(entry)
    carried = [{"mm": [round(blocks[b][0], 2), round(blocks[b][1], 2)], "characters": len(rows)}
               for b, rows in carried.items() if rows]
    result = {"characters_still": len(still), "characters_moved": sum(len(rows) for rows in shown.values()),
              "characters_astray": len(astray), "max_error_mm": round(worst, 4),
              "page_mm": [round(v, 3) for v in new_size], "page_was_mm": [round(v, 3) for v in old_size],
              "moves": by_move}
    if carried:
        result["carried_along"] = carried
    was = astray
    astray = _listed(sorted({g[0] for g in was}))
    absent = [row["asked_mm"] for row in by_move if not row["characters"] and row["asked_mm"] in list(required)]
    if worst > ERROR_LIMIT_MM:
        result.update(status="不一致", note=f"有字符的印刷位移和要求差了 {worst:.3f} mm")
    elif absent and not was:
        result.update(status="不一致", note="要求的标注或文字位移 " + "、".join(f"({v[0]:g}, {v[1]:g}) mm" for v in absent)
                                           + " 在页面上没有任何字符体现，位移没有印出来")
    elif was and not reflowed:
        result.update(status="不一致", note=f"有 {len(was)} 个字符的位移不是要求的那几个：{astray}")
    elif was:
        result.update(status="未能逐个核对",
                      note=f"版面变了，有 {len(was)} 个字符的去向没有对上。位移按排版用的比例换算，见 printed_mm；"
                           "要页面上别的都不动，锁定时加 frame")
    elif carried:
        result.update(status="一致，其余内容整体挪动",
                      note="位移改变了子图外框，" + ("页面大小变了，" if not same_page else "")
                           + "；".join(f"有 {c['characters']} 个字符随版面重新居中，整体挪了 ({c['mm'][0]:g}, {c['mm'][1]:g}) mm"
                                       for c in carried)
                           + "。毫米数是相对同一幅子图里其余内容的位移；要页面上别的都不动，锁定时加 frame")
    else:
        result["status"] = "一致"
    if targets and result["status"].startswith("一致"):
        _check_targets(result, targets, colors, pairs, candidates, blocks, old, new)
    return result
