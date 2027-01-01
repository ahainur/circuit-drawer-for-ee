"""Quick edits for control diagrams: named commands the program carries out and checks.

The circuit quick edits (``circuit_drawer.quick_edit``) work on circuit tables.
A control diagram has its own objects: blocks by id, signal lines, free texts and
regions (dashed groups or panels). A model points at them by name, the program
works out every coordinate in printed centimetres, moves blocks with their
signal lines rerouted (``selection_edit``), fits a region around the blocks it
groups, and keeps the batch only when the signal connections are unchanged and
no new check error appears. Otherwise nothing changes and each failing command
gets its reason.

A region made or fitted here records its ``members``; when those blocks move,
the region is fitted again with the margins it had.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy

from ..geometry import Box, region_label_box, region_rect
from ..profiles import get_profile
from ..quick_edit import QuickEditError
from ..regions import REGION_LABEL_POS, canon
from .check import check, footprint
from .selection_edit import edit as selection_edit

OPS = ("style", "move", "align", "distribute", "add_region", "fit_region", "add_text", "delete")
MAX_COMMANDS = 40
EPS = 1e-6
ROUND = 4
REGION_PAD_CM = 0.25   # default clear space between a fitted region and its blocks
TEXT_GAP_CM = 0.15
SECTIONS = {"block": "blocks", "link": "links", "text": "texts", "region": "regions"}
KIND_TEXT = {"block": "方块", "link": "信号线", "text": "文字", "region": "分区框"}
STYLE_FIELDS = {
    "block": {"text", "label", "label_pos", "fill", "border", "color", "font_weight", "size_pt",
              "corner_radius", "shadow", "inner_shadow", "border_width", "icon_color",
              "stack", "stack_offset", "index"},
    "region": {"fill", "border", "border_color", "label", "label_pos", "font_weight", "size",
               "corner_radius", "shadow", "inner_shadow", "border_width"},
    "link": {"label", "label_pos", "label_gap", "color", "dash", "font_weight", "size_pt",
             "vector", "wires"},
    "text": {"text", "anchor", "color", "font_weight", "size_pt"},
}
COLOUR_FIELDS = {"fill", "border", "border_color", "color"}
EDGES = ("left", "right", "top", "bottom", "center_x", "center_y")
SIDE_ANCHOR = {"top": "south", "bottom": "north", "left": "east", "right": "west"}

QUICK_REFERENCE = """Quick edit commands for a control diagram (same JSON list, one checked batch).
Names (see figure_objects): a block id ("pid") or "block:<id or text>", "region:<label>" or
"region#0", "link#3" or "link:<label>", "text#0" or "text:<text>". Distances are printed cm.
1. {"op":"style","target":name or "targets":[names],...fields}: block text/label/label_pos/fill/border/
   color/corner_radius/shadow/font_weight/size_pt/stack/stack_offset/index; region fill/border/
   border_color/label/label_pos/corner_radius/shadow; link label/label_pos/color/dash/vector/wires;
   text text/color/size_pt. null removes a field.
2. {"op":"move","targets":[blocks, texts or regions],"by":[dx_cm,dy_cm]}: signal lines to moved blocks
   are rerouted; a region moves with its members; regions listing moved members are fitted again.
3. {"op":"align","targets":[blocks],"edge":"left|right|top|bottom|center_x|center_y",
   "to":"min"|"max"|"first"|"mean"|name}.
4. {"op":"distribute","targets":[blocks],"axis":"x"|"y","gap":cm (optional)}: equal gaps between them.
5. {"op":"add_region","members":[block names],"label","label_pos","fill","border","pad":cm}: a frame
   fitted around those blocks (default dashed, no fill); it records members so later moves refit it.
6. {"op":"fit_region","target":region (optional; omitted = every region with members),"pad":cm}.
7. {"op":"add_text","text":..,"near":block,"side":"top|bottom|left|right","gap":cm}.
8. {"op":"delete","target":region or text}.
Blocks and signal connections are never added, removed or rewired: use a full table edit for that."""


def _norm(text) -> str:
    return "".join(str(text).split()).strip("$").lower()


def _problem(message, n=None):
    return QuickEditError([{"command": n, "message": message}])


class View:
    """The table, its checked geometry (cm) and name lookup."""

    def __init__(self, raw: dict, profile: str):
        self.raw = raw
        self.prof = get_profile(profile)
        self.rep = check(raw, self.prof)
        self.g = self.rep.geometry
        self.s = self.g.s
        self.dia = self.rep.diagram

    def body(self, bid: str) -> Box:
        return self.g.bodies[bid]

    def whole(self, bid: str) -> Box:
        """Body, deck and the labels the block owns (cm)."""
        boxes = [footprint(self.g, bid)]
        boxes += [lb.box for lb in self.g.labels if lb.owner == bid or lb.owner.startswith(bid + " ")]
        return _union(boxes)

    def region_box(self, i: int) -> Box:
        return region_rect(self.dia.regions[i], self.g.scale)

    def resolve(self, name) -> tuple[str, object]:
        """(kind, key): a block id, or an index into links/texts/regions."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"对象名应为文字，收到 {name!r}")
        name = name.strip()
        blocks = self.raw.get("blocks", [])
        ids = [b.get("id") for b in blocks]
        if name in ids:
            return "block", name
        kind, sep, rest = name.partition(":")
        if not sep and "#" in name:
            kind, _, rest = name.partition("#")
            if kind in SECTIONS and rest.isdecimal():
                items = self.raw.get(SECTIONS[kind], [])
                i = int(rest)
                if not 0 <= i < len(items):
                    raise ValueError(f"没有 {name}（{KIND_TEXT[kind]}共 {len(items)} 个）")
                return kind, (items[i]["id"] if kind == "block" else i)
        if sep and kind in SECTIONS:
            key = _norm(rest)
            items = self.raw.get(SECTIONS[kind], [])
            words = {"block": ("id", "text", "label"), "link": ("label",), "text": ("text",),
                     "region": ("id", "label")}[kind]
            hits = [i for i, item in enumerate(items)
                    if any(isinstance(item.get(w), str) and _norm(item[w]) == key for w in words)]
            if len(hits) == 1:
                i = hits[0]
                return kind, (items[i]["id"] if kind == "block" else i)
            if len(hits) > 1:
                raise ValueError(f"{name} 指向 {len(hits)} 个{KIND_TEXT[kind]}，请改用 {kind}#序号")
            raise ValueError(f"找不到 {name}；可用 figure_objects 查看名字")
        raise ValueError(f"找不到 {name}；方块用 ID，其余用 region:标题、link#序号、text#序号")


def _union(boxes) -> Box:
    boxes = [b for b in boxes if b is not None]
    return Box(min(b.x0 for b in boxes), min(b.y0 for b in boxes),
               max(b.x1 for b in boxes), max(b.y1 for b in boxes))


def _cm(box: Box) -> list[float]:
    return [round(box.x0, 2), round(box.y0, 2), round(box.x1, 2), round(box.y1, 2)]


def _r(v: float) -> float:
    return round(v, ROUND)


def _number(value, what, lo=None, hi=None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{what} 应为数字")
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ValueError(f"{what} 应在 {lo}～{hi} 之间")
    return float(value)


def _names(cmd, minimum=1) -> list:
    names = cmd.get("targets", [cmd["target"]] if "target" in cmd else None)
    if not isinstance(names, list) or len(names) < minimum:
        raise ValueError(f"targets 至少要列 {minimum} 个对象")
    return names


def _issues(raw, prof) -> Counter:
    rep = check(raw, prof)
    return Counter([("error", e) for e in rep.errors] + [("warning", w) for w in rep.warnings])


def _signals(raw, profile):
    """Signal connections as the editor sees them (branches resolved to their source)."""
    from .ai_structure import structural_links
    try:
        logical, _, _, _ = structural_links(raw, profile)
    except Exception:   # an unreadable table is judged by the check instead
        return None
    return sorted((link["from"], link["to"]) for link in logical)


# ---- moving ------------------------------------------------------------------
def _move(view: View, work: dict, moves: dict, texts: dict | None = None, regions: dict | None = None):
    """Shift blocks (id -> (dx, dy) cm), texts and regions (index -> (dx, dy) cm), rerouting lines."""
    keys, ops = [], []
    for kind, items in (("block", moves), ("text", texts or {}), ("region", regions or {})):
        for key, (dx, dy) in items.items():
            target = f"{kind}:{key}"
            for value, pos, neg in ((dx, "right", "left"), (dy, "up", "down")):
                if abs(value) < 1e-4:
                    continue
                if abs(value) > 10:
                    raise ValueError("一次最多移动 10 cm")
                ops.append({"target": target, "move": pos if value > 0 else neg,
                            "distance_cm": abs(value)})
            keys.append(target)
    if not ops:
        return work
    try:
        return selection_edit(work, keys, {"edits": ops}, view.prof.name, lambda: False)
    except ValueError as exc:
        # The router's message ends with advice for the drawing AI; keep the finding.
        reason = str(exc).split(" — ")[0].removeprefix("control-layout: ")
        raise ValueError(f"移动后信号线走不通（{reason}）；换个距离或方向，或连同相连的方块一起移动") from None


def _refit(work: dict, profile: str, moved: set[str], margins: dict[int, tuple]) -> dict:
    """Fit again every region listing a moved block, keeping its old margins."""
    regions = work.get("regions") or []
    todo = [i for i, r in enumerate(regions) if set(r.get("members") or []) & moved]
    if not todo:
        return work
    view = View(work, profile)
    for i in todo:
        r = work["regions"][i]
        _fit(view, r, margins.get(i))
    return work


def _margins(view: View) -> dict[int, tuple]:
    out = {}
    for i, r in enumerate(view.raw.get("regions") or []):
        members = [m for m in r.get("members") or [] if m in view.g.bodies]
        if not members:
            continue
        inner, outer = _union([view.whole(m) for m in members]), view.region_box(i)
        pads = (inner.x0 - outer.x0, inner.y0 - outer.y0, outer.x1 - inner.x1, outer.y1 - inner.y1)
        out[i] = pads if min(pads) >= -EPS else None
    return out


def _fit(view: View, region: dict, pads=None, pad=REGION_PAD_CM):
    members = region.get("members") or []
    missing = [m for m in members if m not in view.g.bodies]
    if missing:
        raise ValueError(f"分区框成员 {'、'.join(missing)} 不是方块")
    inner = _union([view.whole(m) for m in members])
    left, bottom, right, top = pads or (pad, pad, pad, pad)
    rect = _clear_labels(view, [inner.x0 - left, inner.y0 - bottom, inner.x1 + right, inner.y1 + top],
                         inner, set(members))
    s = view.s
    region["from"] = [_r(rect[0] / s), _r(rect[1] / s)]
    region["to"] = [_r(rect[2] / s), _r(rect[3] / s)]
    others = [b.id for b in view.dia.blocks if b.id not in members and Box(*rect).overlaps(view.body(b.id))]
    if others:
        raise ValueError(f"框会压到不属于它的方块 {'、'.join(others)}；把它们加进 members 或先移开")


LABEL_CLEAR_CM = 0.06   # a region border keeps this far from a signal label it passes


def _clear_labels(view: View, rect: list[float], inner: Box, members: set[str]) -> list[float]:
    """Move each border off the signal labels it would cut.

    A label whose centre is inside the frame is taken in; one outside is left
    out by pulling the border in, if that still clears the blocks, else taken in.
    """
    c = LABEL_CLEAR_CM
    for _ in range(4):
        moved = False
        for lb in view.g.labels:
            if lb.owner.split(" ")[0] in members:
                continue
            b = lb.box
            x0, y0, x1, y1 = rect
            if not (b.x0 < x1 and b.x1 > x0 and b.y0 < y1 and b.y1 > y0):
                continue
            if x0 <= b.x0 and b.x1 <= x1 and y0 <= b.y0 and b.y1 <= y1:
                continue
            cx, cy = (b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2
            inside = x0 < cx < x1 and y0 < cy < y1
            # side index, crossed?, grow value, shrink value, shrink allowed?
            sides = ((0, b.x0 < x0 < b.x1, b.x0 - c, b.x1 + c, b.x1 + c <= inner.x0 - c),
                     (2, b.x0 < x1 < b.x1, b.x1 + c, b.x0 - c, b.x0 - c >= inner.x1 + c),
                     (1, b.y0 < y0 < b.y1, b.y0 - c, b.y1 + c, b.y1 + c <= inner.y0 - c),
                     (3, b.y0 < y1 < b.y1, b.y1 + c, b.y0 - c, b.y0 - c >= inner.y1 + c))
            for k, crossed, grow, shrink, can_shrink in sides:
                if crossed:
                    rect[k] = shrink if (not inside and can_shrink) else grow
                    moved = True
        if not moved:
            break
    return rect


# ---- commands ----------------------------------------------------------------
def _style(view, work, cmd, n):
    names = _names(cmd)
    fields = {k: v for k, v in cmd.items() if k not in ("op", "target", "targets")}
    if not fields:
        raise ValueError("style 没有给要改的字段")
    touched = []
    for name in names:
        kind, key = view.resolve(name)
        bad = sorted(set(fields) - STYLE_FIELDS[kind])
        if bad:
            raise ValueError(f"{KIND_TEXT[kind]}不能改 {'、'.join(bad)}；可改 {'、'.join(sorted(STYLE_FIELDS[kind]))}")
        items = work[SECTIONS[kind]]
        item = next(b for b in items if b.get("id") == key) if kind == "block" else items[key]
        for k, v in fields.items():
            if v is None:
                item.pop(k, None)
            else:
                item[k] = canon(v) if k in COLOUR_FIELDS else deepcopy(v)
        touched.append(name)
    return work, f"改了 {'、'.join(touched)} 的 {'、'.join(fields)}"


def _move_cmd(view, work, cmd, n):
    by = cmd.get("by")
    if not (isinstance(by, list) and len(by) == 2):
        raise ValueError("move 要给 by: [dx_cm, dy_cm]")
    dx, dy = (_number(v, "by", -10, 10) for v in by)
    moves, texts, regions = {}, {}, {}
    for name in _names(cmd):
        kind, key = view.resolve(name)
        if kind == "link":
            raise ValueError("信号线随方块移动，快改里不能单独移动；只为交图改走线，用 polish_control_figure（结果另存，不改工程）")
        if kind == "block":
            moves[key] = (dx, dy)
        elif kind == "text":
            texts[key] = (dx, dy)
        else:
            regions[key] = (dx, dy)
            for m in work["regions"][key].get("members") or []:
                moves[m] = (dx, dy)
    margins = _margins(view)
    work = _move(view, work, moves, texts, regions)
    work = _refit(work, view.prof.name, set(moves), margins)
    what = "、".join(_names(cmd))
    return work, f"{what} 移动 ({dx:g}, {dy:g}) cm，相连的信号线重新走线"


def _edge(box: Box, edge: str) -> float:
    return {"left": box.x0, "right": box.x1, "bottom": box.y0, "top": box.y1,
            "center_x": (box.x0 + box.x1) / 2, "center_y": (box.y0 + box.y1) / 2}[edge]


def _blocks(view, names, minimum):
    ids = []
    for name in _names({"targets": names}, minimum):
        kind, key = view.resolve(name)
        if kind != "block":
            raise ValueError(f"{name} 不是方块；对齐和等距只用于方块")
        if key in ids:
            raise ValueError(f"{name} 列了两次")
        ids.append(key)
    return ids


def _align(view, work, cmd, n):
    edge = cmd.get("edge")
    if edge not in EDGES:
        raise ValueError(f"edge 应为 {'、'.join(EDGES)}")
    ids = _blocks(view, cmd.get("targets"), 2)
    values = [_edge(view.body(b), edge) for b in ids]
    to = cmd.get("to", "first")
    if to == "min":
        goal = min(values)
    elif to == "max":
        goal = max(values)
    elif to == "first":
        goal = values[0]
    elif to == "mean":
        goal = sum(values) / len(values)
    else:
        kind, key = view.resolve(to)
        goal = _edge(view.body(key) if kind == "block" else view.region_box(key) if kind == "region"
                     else None, edge)
    horizontal = edge in ("left", "right", "center_x")
    moves = {b: ((goal - v, 0.0) if horizontal else (0.0, goal - v)) for b, v in zip(ids, values)
             if abs(goal - v) > 1e-4}
    margins = _margins(view)
    work = _move(view, work, moves)
    work = _refit(work, view.prof.name, set(moves), margins)
    return work, f"{'、'.join(ids)} 按 {edge} 对齐（移动 {len(moves)} 个）"


def _distribute(view, work, cmd, n):
    axis = cmd.get("axis", "x")
    if axis not in ("x", "y"):
        raise ValueError("axis 应为 x 或 y")
    ids = _blocks(view, cmd.get("targets"), 3 if "gap" not in cmd else 2)
    boxes = {b: view.whole(b) for b in ids}
    lo, hi = ("x0", "x1") if axis == "x" else ("y0", "y1")
    order = sorted(ids, key=lambda b: getattr(boxes[b], lo))
    sizes = [getattr(boxes[b], hi) - getattr(boxes[b], lo) for b in order]
    start, end = getattr(boxes[order[0]], lo), getattr(boxes[order[-1]], hi)
    if "gap" in cmd:
        gap = _number(cmd["gap"], "gap", 0, 10)
    else:
        gap = (end - start - sum(sizes)) / (len(order) - 1)
        if gap < 0:
            raise ValueError("这些方块在这个方向上互相重叠，排不开")
    moves, at = {}, start
    for b, size in zip(order, sizes):
        d = at - getattr(boxes[b], lo)
        if abs(d) > 1e-4:
            moves[b] = (d, 0.0) if axis == "x" else (0.0, d)
        at += size + gap
    margins = _margins(view)
    work = _move(view, work, moves)
    work = _refit(work, view.prof.name, set(moves), margins)
    return work, f"{'、'.join(order)} 沿 {axis} 等距，间隔 {gap:.2f} cm"


def _region_fields(cmd, region):
    for key in ("label", "label_pos", "fill", "border", "border_color", "corner_radius", "shadow", "size"):
        if key in cmd and cmd[key] is not None:
            region[key] = canon(cmd[key]) if key in COLOUR_FIELDS else cmd[key]
    if region.get("label_pos", "below") not in REGION_LABEL_POS:
        raise ValueError(f"label_pos 应为 {'、'.join(REGION_LABEL_POS)}")


def _add_region(view, work, cmd, n):
    ids = _blocks(view, cmd.get("members"), 1)
    pad = _number(cmd.get("pad", REGION_PAD_CM), "pad", 0, 2)
    region = {"from": [0, 0], "to": [1, 1], "fill": "none", "border": "dashed", "members": ids}
    _region_fields(cmd, region)
    _fit(view, region, pad=pad)
    work.setdefault("regions", []).append(region)
    label = f"“{region['label']}”" if region.get("label") else ""
    return work, f"加分区框{label}，框住 {'、'.join(ids)}"


def _fit_region(view, work, cmd, n):
    pad = _number(cmd.get("pad", REGION_PAD_CM), "pad", 0, 2)
    if "target" in cmd:
        kind, key = view.resolve(cmd["target"])
        if kind != "region":
            raise ValueError(f"{cmd['target']} 不是分区框")
        todo = [key]
        if not work["regions"][key].get("members"):
            raise ValueError(f"{cmd['target']} 没有 members；先用 style 之外的 add_region 重画，"
                             "或在表里给它写 members")
    else:
        todo = [i for i, r in enumerate(work.get("regions") or []) if r.get("members")]
        if not todo:
            raise ValueError("没有写了 members 的分区框")
    for i in todo:
        _fit(view, work["regions"][i], pad=pad)
    return work, f"按成员重新贴合 {len(todo)} 个分区框（留白 {pad:g} cm）"


def _add_text(view, work, cmd, n):
    text = cmd.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("add_text 要给 text")
    kind, key = view.resolve(cmd.get("near"))
    box = view.body(key) if kind == "block" else view.region_box(key) if kind == "region" else None
    if box is None:
        raise ValueError("near 应为方块或分区框")
    side = cmd.get("side", "top")
    if side not in SIDE_ANCHOR:
        raise ValueError("side 应为 top、bottom、left、right")
    gap = _number(cmd.get("gap", TEXT_GAP_CM), "gap", 0, 5)
    cx, cy = (box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2
    x, y = {"top": (cx, box.y1 + gap), "bottom": (cx, box.y0 - gap),
            "left": (box.x0 - gap, cy), "right": (box.x1 + gap, cy)}[side]
    item = {"at": [_r(x / view.s), _r(y / view.s)], "text": text, "anchor": SIDE_ANCHOR[side]}
    for k in ("color", "size_pt", "font_weight"):
        if k in cmd:
            item[k] = canon(cmd[k]) if k == "color" else cmd[k]
    work.setdefault("texts", []).append(item)
    return work, f"在 {cmd.get('near')} {side} 加文字 {text}"


def _delete(view, work, cmd, n):
    kind, key = view.resolve(cmd.get("target"))
    if kind in ("block", "link"):
        raise ValueError("控制框图的方块和信号线不能用快改删除，请改整表")
    del work[SECTIONS[kind]][key]
    return work, f"删除 {cmd.get('target')}"


COMMANDS = {"style": _style, "move": _move_cmd, "align": _align, "distribute": _distribute,
            "add_region": _add_region, "fit_region": _fit_region, "add_text": _add_text,
            "delete": _delete}


def apply(raw: dict, profile: str, commands) -> dict:
    """Run a batch on a copy; the new table with one line per command, or QuickEditError."""
    prof = get_profile(profile)
    if not isinstance(commands, list) or not commands:
        raise _problem("commands 应为非空列表")
    if len(commands) > MAX_COMMANDS:
        raise _problem(f"一批最多 {MAX_COMMANDS} 条命令")
    before = _issues(raw, prof)
    signals = _signals(raw, prof.name)
    work, current = deepcopy(raw), before
    applied, problems = [], []
    for n, cmd in enumerate(commands, 1):
        op = cmd.get("op") if isinstance(cmd, dict) else None
        if op not in COMMANDS:
            problems.append({"command": n, "message": f"第 {n} 条：op 应为 {'、'.join(OPS)}"})
            continue
        try:
            trial, summary = COMMANDS[op](View(work, prof.name), deepcopy(work), cmd, n)
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            problems.append({"command": n, "message": f"第 {n} 条 {op}：{exc}"})
            continue
        issues = _issues(trial, prof)
        added = [msg for (level, msg), k in (issues - current).items() if level == "error"]
        if added:
            problems.append({"command": n, "message": f"第 {n} 条 {op}：会带来新的错误：{added[0]}"
                                                      + (f"（另有 {len(added) - 1} 条）" if len(added) > 1 else "")})
            continue
        work, current = trial, issues
        applied.append({"command": n, "op": op, "summary": summary})
    if problems:
        raise QuickEditError(problems)
    if signals is not None and _signals(work, prof.name) != signals:
        raise _problem("这批命令会改变信号连接，未执行")
    new = [{"level": lvl, "message": msg} for lvl, msg in (current - before).elements()]
    fixed = [{"level": lvl, "message": msg} for lvl, msg in (before - current).elements()]
    return {"table": work, "applied": applied, "new_issues": new, "fixed_issues": fixed}


def objects(raw: dict, profile: str) -> dict:
    """Every nameable object of a control diagram with its printed box (cm)."""
    view = View(deepcopy(raw), profile)
    out = {"kind": "control", "units": "printed cm; x to the right, y up",
           "scale_cm_per_unit": round(view.s, 4)}
    out["blocks"] = []
    for b in view.dia.blocks:
        row = {"name": b.id, "type": b.type, "box": _cm(view.body(b.id))}
        if b.text:
            row["text"] = b.text
        if b.label:
            row["label"] = b.label
        if b.stack > 1:
            row["stack"] = b.stack
        out["blocks"].append(row)
    out["links"] = []
    for i, item in enumerate(raw.get("links") or []):
        row = {"name": f"link#{i}", "from": item.get("from"), "to": item.get("to")}
        if item.get("label"):
            row["label"] = item["label"]
        out["links"].append(row)
    labels = {lb.owner: lb.box for lb in view.g.labels}
    out["texts"] = [{"name": f"text#{i}", "text": t.text, "box": _cm(labels[t.name]) if t.name in labels else None}
                    for i, t in enumerate(view.dia.texts)]
    out["regions"] = []
    for i, r in enumerate(view.dia.regions):
        item = (raw.get("regions") or [])[i]
        row = {"name": f"region:{r.label}" if r.label else f"region#{i}", "box": _cm(view.region_box(i)),
               "fill": item.get("fill", "gray"), "border": item.get("border", "none")}
        if r.members:
            row["members"] = list(r.members)
        lb = region_label_box(r, view.g.scale, view.prof)
        if lb is not None:
            row["label_box"] = _cm(lb)
        out["regions"].append(row)
    return out
