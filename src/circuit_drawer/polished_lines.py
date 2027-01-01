"""The lines of a control diagram looked over once more before the figure is handed in (走线自查).

A model looks at the drawn controller, says which blocks and lines to move, and the program redraws it.  The project is
only read: the better drawing is a result of its own in ``<output>/control-lines/<name>/``, a control table with its
receipt and the exported figure, and nothing of it goes back into the project.

What the drawing says must stay what the project says.  ``content`` is everything of a control table but places and
colours (blocks and their texts, signs, functions, gains, connections port by port).  A drawing is used only while that is
the same on both sides (``dressed``): it lends its places to the control table as it stands, and is out of date
(``LinesOutdated``) as soon as anything else in the controller has changed.  So an old drawing cannot get into a paper.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import shutil

from .control import line_review as lr
from .control.model import SIDES, ControlError, stands
from .design_match import ITEM_LOOK, LOOK, plain

FORMAT = "circuit-drawer.control-lines/1"
FOLDER = "control-lines"
FORMATS = ("pdf", "svg", "png", "tex")
# Where a block, a line, a text and a panel stand; everything else but the colours is what the diagram says.  A place can say
# something too, or the order it is written in: the first of a switch's contacts is the closed one where ``on`` is left out, a
# panel means the blocks inside it, a free text what it stands beside.  ``content`` and ``differences`` read those back.
BLOCK_PLACE = ("at", "pole", "size", "port_sides", "throws", "label_pos", "label_offset", "label_gap")
LINK_PLACE = ("from", "to", "via", "label_at", "label_pos", "label_gap", "label_offset")
CROSSING, CLOSE = 3, 5          # bends a crossing (or a long way round) and a pair of lines too close are worth
LONGER = 1.05                   # a drawing with as many bends may have this much more line
REVIEW_DPI = 200


class LinesError(ValueError):
    pass


class LinesOutdated(LinesError):
    """The controller says something else than the drawing does."""


# ---- what a diagram says --------------------------------------------------------------------------------------------
def table_of(control: dict) -> dict:
    return control if control.get("kind") == "control" else {"kind": "control", **control}


def profile_of(control: dict, profile: str | None = None):
    from .figure_style import paper_profile
    from .profiles import get_profile
    return paper_profile(get_profile(control.get("profile") or profile or "ieee-double"), control)


def _read(control: dict, prof, what: str) -> lr.State:
    try:
        now = lr.read(control, prof)
    except (ControlError, ValueError, KeyError, TypeError) as exc:
        raise LinesError(f"{what}读不出来：{exc}") from None
    if now.report.errors:
        raise LinesError(f"{what}没有通过检查，先改好或用 arrange_control 重排：{'；'.join(_named(now, now.report.errors[:3]))}")
    return now


def _links(now: lr.State) -> dict[tuple, int]:
    """{what a line joins: its number}.  A line ends at a port that takes one line only; open leads of one port count on."""
    homes, out = lr.open_leads(now), {}
    for i, key in enumerate(now.keys):
        link = now.table["links"][i]
        if key:
            out[key] = i
            continue
        lead = ("open", homes.get(i), str(link.get("label") or ""), isinstance(link.get("to"), str))
        n = sum(k[:4] == lead for k in out)
        out[(*lead, n)] = i
    return out


def _called(key: tuple) -> str:
    if key[0] != "open" or len(key) != 5:
        return " → ".join(key)
    _, home, label, enters, n = key
    return f"{home or '开口'} 的{'引入' if enters else '引出'}线" + (f" {label}" if label else "") + (f" #{n + 1}" if n else "")


def content(now: lr.State) -> dict:
    """Everything the diagram says, nothing about where it stands or how it is coloured."""
    table, geom = now.table, now.report.geometry

    def bare(item, place):
        return {k: v for k, v in item.items() if k not in place and k not in ITEM_LOOK}

    def inside(region):
        (x0, x1), (y0, y1) = (sorted((region["from"][k] * now.scale, region["to"][k] * now.scale)) for k in (0, 1))
        return sorted(bid for bid, b in geom.bodies.items() if x0 <= (b.x0 + b.x1) / 2 <= x1 and y0 <= (b.y0 + b.y1) / 2 <= y1)

    def contacts(b):                # the closed one, and the two a toggle's arrow runs between, are the first where not named
        closed, between = stands(b)
        return {"throws": sorted(b["throws"]), "on": closed, **({"between": sorted(between)} if between else {})}
    blocks = {b["id"]: {**bare(b, BLOCK_PLACE), **(contacts(b) if b.get("throws") else {})} for b in table["blocks"]}
    lines = {_called(key): bare(table["links"][i], LINK_PLACE) for key, i in _links(now).items()}
    words = {"texts": [t.get("text") for t in table.get("texts") or []],
             "regions": [[r.get("label"), r.get("members"), inside(r)] for r in table.get("regions") or []]}
    rest = {k: v for k, v in table.items() if k not in LOOK and k not in ("blocks", "links", "kind")}
    return plain({"blocks": blocks, "links": lines, **words, **rest})


def key_of(said: dict) -> str:
    return hashlib.sha256(json.dumps(said, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def changes(ours: dict, theirs: dict) -> list[str]:
    """Where two contents differ, in the words of the control table."""
    names = {"blocks": "方块", "links": "连线", "texts": "文字", "regions": "分区"}
    out = []
    for part in dict.fromkeys([*ours, *theirs]):
        a, b = ours.get(part), theirs.get(part)
        if a == b:
            continue
        if not (isinstance(a, dict) and isinstance(b, dict)):
            out.append(f"{names.get(part, part)}改过")
            continue
        for name in dict.fromkeys([*a, *b]):
            if a.get(name) != b.get(name):
                said = "是后来加的" if name not in b else "已经没有了" if name not in a else "改过"
                out.append(f"{names.get(part, part + ' 的')} {name} {said}")
    return out


def differences(ours: lr.State, theirs: lr.State) -> list[str]:
    """Where a drawing does not say what the project's does."""
    found = changes(content(ours), content(theirs))
    return found or [f"文字 {ours.table['texts'][i].get('text')} 标的不是同一处" for i in lr.strayed(theirs, ours)]


# ---- the places of a drawing on the project's own table ---------------------------------------------------------------
def dressed(control: dict, drawing: dict, profile: str | None = None) -> dict:
    """The control table as it stands, drawn as in ``drawing``.  Raises LinesOutdated when they do not say the same."""
    whole = table_of(control)
    prof = profile_of(whole, profile)
    ours, theirs = _read(whole, prof, "工程里的控制图"), _read(table_of(drawing), profile_of(drawing, profile), "改过走线的控制图")
    if found := differences(ours, theirs):
        more = f"等 {len(found)} 处" if len(found) > 3 else ""
        raise LinesOutdated(f"控制图在改走线以后又改过（{'、'.join(found[:3])}{more}），那张图已经过期。"
                            "用 polish_control_figure 对现在的控制图重新做一次")
    out = deepcopy(control)
    stand = {b["id"]: b for b in theirs.table["blocks"]}
    for block in out["blocks"]:
        contacts = list(block.get("throws") or ())
        _placed(block, stand[block["id"]], BLOCK_PLACE)
        if contacts:                        # in the project's order, which may say which one is closed
            block["throws"] = {name: block["throws"][name] for name in contacts}
    at = _links(theirs)
    for name, i in _links(ours).items():
        _placed(out["links"][i], theirs.table["links"][at[name]], LINK_PLACE)
    for part, place in (("texts", ("at", "anchor")), ("regions", ("from", "to"))):
        for item, given in zip(out.get(part) or [], theirs.table.get(part) or []):
            _placed(item, given, place)
    new = _read(table_of(out), prof, "换上改过的走线以后，控制图")
    if found := differences(ours, new):
        raise LinesError(f"换上改过的走线以后和工程不一致（{'、'.join(found[:3])}），没有采用；请报告这张控制图")
    return out


def _placed(item: dict, given: dict, place) -> None:
    for k in place:
        item.pop(k, None)
        if k in given:
            item[k] = deepcopy(given[k])


def drawing_of(file) -> Path:
    """The control table of a result, named by its receipt, its folder or the table itself."""
    file = Path(file)
    receipt = _receipt_of(file) if file.is_dir() or file.name.endswith(".receipt.json") else None
    return (file if file.is_dir() else file.parent) / Path(receipt["drawing"]).name if receipt else file


def load(file) -> dict:
    file = drawing_of(file)
    try:
        data = json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise LinesError(f"{file.name} 读不出来：写 polish_control_figure 返回的 receipt") from None
    if not isinstance(data, dict) or not isinstance(data.get("blocks"), list) or not isinstance(data.get("links"), list):
        raise LinesError(f"{file.name} 不是 polish_control_figure 的结果")
    return data


def applied(raw: dict, file, profile: str | None = None) -> dict:
    """A copy of a project whose controller is drawn as in the result ``file``."""
    drawing = load(file)
    if raw.get("kind") == "control":
        return dressed(raw, drawing, profile)
    loop = raw.get("closed_loop")
    control = loop.get("control") if isinstance(loop, dict) else None
    if not isinstance(control, dict):
        raise LinesError("这个工程没有直接写在 closed_loop.control 里的控制图，用不上改过的走线")
    return {**raw, "closed_loop": {**loop, "control": dressed(control, drawing, profile)}}


def find(folder, control: dict, project: str | None = None, profile: str | None = None) -> tuple[Path | None, str | None]:
    """(the drawing of this project's newest result that can be read and still fits its controller, or None; what to tell when
    there is only one that is out of date, whose files are gone or that was made for another project).

    ``project``: the project's file, as the receipts name it.  A drawing made for another file is never taken by itself, even
    where the controllers are the same: naming it (``control_lines``) is the caller's decision."""
    root = Path(folder) / FOLDER
    if not root.is_dir():
        return None, None
    whole = table_of(control)
    now = _read(whole, profile_of(whole, profile), "工程里的控制图")
    wanted, ids = key_of(content(now)), {b["id"] for b in whole["blocks"]}
    own, others = [], []
    for file in root.glob("*/*.receipt.json"):
        try:
            receipt = json.loads(file.read_text(encoding="utf-8"))
            if receipt["format"] != FORMAT:
                continue
            item = file.stat().st_mtime_ns, file.parent / Path(receipt["drawing"]).name, receipt["content"] == wanted
            theirs, home = set(receipt["blocks"]), receipt.get("project")
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if home != project:
            others += [item] if item[2] else []
        elif item[2] or len(ids & theirs) * 2 >= len(ids | theirs):
            own.append(item)
    told = None
    for _, file, same in sorted(own, reverse=True):
        if told and not same:
            continue
        try:
            drawing = load(file)
            found = differences(now, _read(drawing, profile_of(drawing, profile), "旧图"))
        except LinesError:
            told = told or (f"改过走线的控制图 {file.parent.name} 的文件不见了或读不出来，没有用它。"
                            "要用就再调一次 polish_control_figure")
            continue
        if not found:
            return file, None
        told = told or (f"改过走线的控制图 {file.parent.name} 已经过期（{'、'.join(found[:3])}），没有用它，"
                        "图上是工程里原来的走线。要用就对现在的控制图再调一次 polish_control_figure")
    if told is None and others:
        name = max(others)[1].parent.relative_to(root.parent.parent).as_posix()
        told = (f"{name} 是给另一份工程文件做的，控制图内容和这份一样，没有自动用它。"
                f"要用就在 control_lines 写 {name}，或对这份工程再调一次 polish_control_figure")
    return None, told


# ---- what the model asks for ------------------------------------------------------------------------------------------
HOW = [
    "先看返回的图，再读 look_at。图上的红圈圈出要看的地方，旁边的数字对应 look_at 的 mark。look_at 只是程序觉得可疑的地方，以你看到的为准：没有列出来的也可以改，看着顺的可以不改。",
    "坐标是控制图自己的坐标格，x 向右，y 向上，图边上标着刻度。坐标可以写数字，也可以写要对齐的东西：\"isel\"（方块中心）、\"cmp.w+0.42\"（接线点）、\"isel-1.2\"；不改的那一轴写 null。",
    "changes.blocks 挪方块：{编号: [x, y]}，或 {at, by: [dx, dy], flip: true, faces: {\"s\": \"n\"}, label: above|below|left|right}。flip 把方块上下翻过来，正上方、正下方的小标签跟着换边；faces 把一边的接线换到另一边。没写的方块不动，接在它上面的线自动跟着走。",
    "changes.via 改线：键是线的终点（look_at 和 lines 里的 to），值是途经点 [[x, y], ...]，只写拐弯的点，两点之间横平竖直，紧挨方块的那个拐角可以不写。[] 是直着连，null 交给程序重新走。同一个信号分几支时，后面那支的第一个点写在前一支的线上，就是分出来的地方。",
    "changes.labels 挪线上的名称：{线的终点（开口的线写起点）: {at: 0 到 1, pos: above|below|left|right}}。",
    "最常见的四种毛病：线绕过方块再折回来，多半是方块正好挡在出口上方，把方块往前挪半格到一格；两头差一点没对齐，把其中一头挪平；复位、使能从远处绕进来，把那个小标签挪到接线点旁边；回来的反馈线绕一大圈，把方块翻过来或让出一条直路。",
    "一次改一两处，看新图再改下一处。整张图的总分没有变差才会采用：一处交叉或绕远算 3 个拐弯，一处挨得太近算 5 个，所以少一处交叉、多一两个拐弯也会采用，这时返回的 traded 写明哪一样变多了，你看图决定要不要。没有采用时工程和上一张图都不变。一般两三轮就够，剩下的线你看着合理就可以停。",
    "这里只改画法。要改接线、文字、参数，去改控制图本身，改完再对新的控制图做一次。",
]


# The checker's words for what a moved block or line most often runs into.
SAID = ((r": less than 2 mm of clearance to block (\w+)", r" 离方块 \1 不到 2 mm"),
        (r": passes through block (\w+)", r" 穿过方块 \1"),
        (r"^(线 .*) and (线 .*) run on top of each other; move one aside", r"\1 和 \2 重合"),
        (r"^blocks (\w+) and (\w+) overlap or are closer than.*", r"方块 \1 和 \2 叠在一起或挨得太近"),
        (r" runs through the text of a block", " 穿过方块上的字"))


def _named(now: lr.State, messages) -> list[str]:
    def name(m):
        i = int(m[1])
        return f"线 {_line(now, i)}" if i < len(now.keys) else m[0]
    out = []
    for m in messages:
        m = re.sub(r"links\[(\d+)\](?: \([^)]*\))?", name, str(m))
        for said, zh in SAID:
            m = re.sub(said, zh, m)
        out.append(m)
    return out


def _line(now: lr.State, i: int) -> str:
    key = now.keys[i]
    if key:
        return " → ".join(key)
    return f"{lr.open_leads(now).get(i) or '开口'} 的引出线"


def _numbers(now: lr.State) -> dict:
    _, crossings, close, bends, length = now.score
    return {"bends": bends, "crossings_and_detours": crossings, "too_close": close, "line_length_cm": round(length * now.scale, 1)}


MEASURES = {"bends": "拐弯", "crossings_and_detours": "交叉和绕远", "too_close": "挨得太近的线"}


def _cost(now: lr.State) -> int:
    return CROSSING * now.score[1] + CLOSE * now.score[2] + now.score[3]


def _no_worse(new: lr.State, old: lr.State) -> str | None:
    """Why a drawing the model asked for is not taken, or None."""
    a, b = _numbers(new), _numbers(old)
    if new.scale < old.scale * lr.SHRINK:
        return f"图变宽了，整张要印得更小（原来的 {new.scale / old.scale:.0%}）"
    if _cost(new) > _cost(old):
        return "比原来差：" + "，".join(f"{said} {b[k]} 变成 {a[k]}" for k, said in MEASURES.items() if a[k] != b[k])
    if _cost(new) == _cost(old) and new.score[4] > old.score[4] * LONGER:
        return f"拐弯和交叉没有变少，线却长了（{b['line_length_cm']} 变成 {a['line_length_cm']} cm）"
    return None


class _Places:
    """Coordinates in numbers.  One may name what it lines up with: a block, or one of its ports, where the call puts it."""

    def __init__(self, now: lr.State, given: dict, sides: dict):
        from .control.model import parse
        self.now, self.given, self.going = now, given, []
        turned = deepcopy(now.table)
        for b in turned["blocks"]:
            if b["id"] in sides:
                b["port_sides"] = {k: v for k, v in sides[b["id"]].items() if k != v}
        self.blocks = {b.id: b for b in parse(turned).blocks}
        self.ports = {ref for key in now.keys if key for ref in key}

    def centre(self, bid: str, axis: int) -> float:
        item, at = self.given.get(bid), self.blocks[bid].at[axis]
        if isinstance(item, dict):
            by = item.get("by")
            item = item.get("at") or ([f"{at}", f"{at}"] if by is None else [at + (by[axis] or 0)] * 2 if _pair(by) else item)
        if item is None:
            return at
        where = f"changes.blocks.{bid}"
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise LinesError(f"{where} 写成 [x, y]，或 {{at 或 by, flip, faces, label}}")
        if item[axis] is None:
            return at
        if self.going and self.going[-1] == (bid, axis):        # "ab+0.5" for ab itself: from where it stands now
            return at
        if (bid, axis) in self.going:
            raise LinesError(f"{where}：{'、'.join(dict.fromkeys(b for b, _ in self.going))} 的位置互相引用")
        self.going.append((bid, axis))
        out = self.value(item[axis], axis, where)
        self.going.pop()
        return out

    def value(self, v, axis: int, where: str) -> float:
        import math
        from .control.ai_structure import endpoint
        from .control.check import port_point
        if type(v) in (int, float) and math.isfinite(v):
            return float(v)
        m = re.fullmatch(r"([A-Za-z_]\w*)(\.\w+)?((?:[+-](?:\d+\.?\d*|\.\d+))*)", v.replace(" ", "")) if isinstance(v, str) else None
        if not m:
            try:
                return float(v)
            except (TypeError, ValueError):
                raise LinesError(f"{where} 写数，或者写要对齐的东西，例如 \"isel\"、\"cmp.w+0.42\"、\"isel-1.2\"") from None
        bid, port, more = m[1], (m[2] or "")[1:], re.findall(r"[+-][\d.]+", m[3])
        if bid not in self.blocks:
            raise LinesError(f"{where}：图上没有方块 {bid}{_like(bid, self.blocks)}")
        off = 0.0
        if port:
            ref = f"{bid}.{port}"
            if more and any(p.startswith(ref) and p[len(ref):] and abs(float(p[len(ref):]) - float(more[0])) < 1e-6 for p in self.ports):
                ref += more.pop(0)
            try:
                _, side, offset = endpoint(ref)
                off = port_point(self.blocks[bid], side, offset, self.now.scale)[axis] - self.blocks[bid].at[axis]
            except ValueError as exc:
                raise LinesError(f"{where}：{exc}") from None
        return self.centre(bid, axis) + off + sum(map(float, more))


def _pair(v) -> bool:
    return isinstance(v, (list, tuple)) and len(v) == 2 and all(x is None or type(x) in (int, float) for x in v)


def _like(name: str, names) -> str:
    from difflib import get_close_matches
    near = get_close_matches(name, list(names), 3, .5)
    return f"；相近的有 {'、'.join(near)}" if near else ""


def changed(now: lr.State, prof, asked: dict) -> dict:
    """The table with what the model asks for.  Raises LinesError, or line_review.LineError when a line finds no way."""
    if not isinstance(asked, dict) or set(asked) - {"blocks", "via", "labels"} or not any(asked.values()):
        raise LinesError("changes 写成 {blocks: {...}, via: {...}, labels: {...}}，至少写一样；只想让程序先拉直就不写 changes")
    blocks, via, labels = (asked.get(k) or {} for k in ("blocks", "via", "labels"))
    if not all(isinstance(v, dict) for v in (blocks, via, labels)):
        raise LinesError("changes 里的 blocks、via、labels 都写成对象，键是方块编号或线的终点")
    have = {b["id"]: b for b in now.table["blocks"]}
    table, moves, sides = deepcopy(now.table), {}, {}
    for bid, item in blocks.items():
        if bid not in have:
            raise LinesError(f"changes.blocks：图上没有方块 {bid}{_like(bid, have)}")
        if not isinstance(item, dict):
            continue
        if strange := sorted(set(item) - {"at", "by", "flip", "faces", "label"}):
            raise LinesError(f"changes.blocks.{bid} 没有 {'、'.join(strange)}；可写 at 或 by、flip、faces、label")
        if "at" in item and "by" in item or "by" in item and not _pair(item["by"]):
            raise LinesError(f"changes.blocks.{bid}：at 写到哪里，by 写 [dx, dy] 挪多少，只写一个")
        if item.get("flip"):
            over = lr.turned_over(now, bid)
            if over is None:
                raise LinesError(f"changes.blocks.{bid}.flip：{bid} 的上下两边不能对调（开关、比较器、标签，或者上下有开口的线）")
            for other, by in over[0].items():
                if other not in blocks:
                    moves[other] = by
            sides |= {k: v for k, v in over[1].items() if k == bid or k not in blocks}
        if item.get("faces"):
            if have[bid]["type"] in ("switch", "compare"):
                raise LinesError(f"changes.blocks.{bid}.faces：开关和比较器的接线边不能换")
            sides[bid] = _faces(sides.get(bid) or have[bid].get("port_sides") or {}, item["faces"], bid)
        if item.get("label"):
            if item["label"] not in ("above", "below", "left", "right"):
                raise LinesError(f"changes.blocks.{bid}.label 写 above、below、left 或 right")
            next(b for b in table["blocks"] if b["id"] == bid)["label_pos"] = item["label"]
    at = {key[1]: i for i, key in enumerate(now.keys) if key}
    leads = {home: i for i, home in lr.open_leads(now).items() if home}
    for name, item in labels.items():
        i = at.get(name, leads.get(name))
        if i is None or not table["links"][i].get("label"):
            raise LinesError(f"changes.labels：没有以 {name} 为终点（开口的线为起点）又带名称的线{_like(name, {**at, **leads})}")
        if (not isinstance(item, dict) or set(item) - {"at", "pos"} or item.get("pos") not in (None, "above", "below", "left", "right")
                or "at" in item and not (type(item["at"]) in (int, float) and 0 <= item["at"] <= 1)):
            raise LinesError(f"changes.labels.{name} 写成 {{at: 0 到 1, pos: above|below|left|right}}")
        link = table["links"][i]
        link.pop("label_gap", None)
        link |= {f"label_{k}": v for k, v in item.items()}
    places = _Places(now, blocks, sides)
    for bid in blocks:
        old = places.blocks[bid].at
        moves[bid] = tuple(places.centre(bid, k) - old[k] for k in (0, 1))
    routes = {}
    for name, points in via.items():
        if name not in at:
            why = "是开口的线，只能跟着方块走" if name in leads else f"不是哪条线的终点{_like(name, at)}"
            raise LinesError(f"changes.via：{name} {why}")
        if points is not None and not (isinstance(points, list) and all(isinstance(p, (list, tuple)) and len(p) == 2 for p in points)):
            raise LinesError(f"changes.via.{name} 写成 [[x, y], ...]，[] 是直着连，null 交给程序走")
        routes[at[name]] = points if points is None else [
            [places.value(p[k], k, f"changes.via.{name}") for k in (0, 1)] for p in points]
    start, failed = lr.read(table, prof) if table != now.table else now, None
    for orders in (False, True):
        found = []
        for stretch in (True, False):       # the lines of what moved keep their shape, or find a plainer way
            try:
                found.append(lr.redraw(start, prof, moves, sides, routes, stretch, orders))
            except lr.LineError as exc:
                failed = failed or exc
        if found:
            return found[0] if len(found) == 1 or found[0] == found[1] else min(found, key=lambda t: _judged(t, prof))
    raise failed


def _judged(table: dict, prof) -> tuple:
    now = lr.read(table, prof)
    return len(now.report.errors), len(now.issues), _cost(now)


def _faces(was: dict, faces, bid: str) -> dict:
    if not isinstance(faces, dict) or not all(k in SIDES and v in SIDES for k, v in faces.items()):
        raise LinesError(f"changes.blocks.{bid}.faces 写成 {{原来的边: 新的边}}，边是 e、w、n、s")
    now = {k: was.get(k, k) for k in SIDES}
    for a, b in faces.items():
        other = next(k for k, v in now.items() if v == b)
        now[other], now[a] = now[a], b
    return now


# ---- the result --------------------------------------------------------------------------------------------------------
def look_at(now: lr.State) -> list[dict]:
    """The lines a reader might ask about, numbered as on the picture."""
    out = []
    for n, item in enumerate(lr.suspects(now), 1):
        why = []
        for kind in item["kinds"]:
            by = item["by"][kind]
            if kind in ("crossing", "too_close"):
                why.append(f"{lr.KINDS[kind]}：{'、'.join(_line(now, j) for j in by[:4])}")
            else:
                why.append(f"{lr.KINDS[kind]}（{by} {'处' if kind == 'many_turns' else 'cm'}）")
        key = now.keys[item["line"]]
        out.append({"mark": n, "line": _line(now, item["line"]), **({"to": key[1]} if key else {}), "why": why,
                    "at": [round(v, 2) for v in item["at"]]})
    return out


def _canvas(now: lr.State) -> dict:
    shown = lambda p: [round(v, 2) for v in p]
    blocks = {}
    for b in now.report.diagram.blocks:
        body = now.report.geometry.bodies[b.id]
        blocks[b.id] = {"at": shown(b.at), "size": [round((body.x1 - body.x0) / now.scale, 2), round((body.y1 - body.y0) / now.scale, 2)],
                        "shows": b.text or b.type}
    return {"cm_per_unit": round(now.scale, 3), "blocks": blocks,
            "lines": [{"from": key[0], "to": key[1], "points": [shown(p) for p in path]}
                      for key, path in zip(now.keys, now.report.geometry.paths) if key and path]}


def _paper_look(control: dict) -> dict:
    from .closed_loop_figure import paper_controller
    return paper_controller({"closed_loop": {"control": control}})[0]["closed_loop"]["control"]


def _tex(control: dict, profile: str, look, base_dir, marks: list[dict] | None = None) -> str:
    from .control.check import check
    from .control.emit import emit
    prof = profile_of(control, profile)
    report = check(control, prof)
    tex = emit(report, prof, base_dir=base_dir, look=look)
    if marks is None:
        return tex
    head = re.search(r"\\begin\{tikzpicture\}\[.*?\]\n", tex)
    ruled, end = _ruler(report), r"\end{tikzpicture}"
    # the ring leaves what it points at open to view: a dot on a crossing is what tells a joint from two lines that pass
    dots = "".join(rf"\draw[red!85!black, line width=.5pt] ({m['at'][0]}, {m['at'][1]}) circle[radius=1.3mm];" "\n"
                   rf"\node[circle, fill=red!85!black, text=white, inner sep=.7pt, font=\fontsize{{5}}{{5}}\selectfont\bfseries] "
                   rf"at ([shift={{(45:2.2mm)}}] {m['at'][0]}, {m['at'][1]}) {{{m['mark']}}};" "\n" for m in marks)
    return tex[:head.end()] + ruled + tex[head.end():].replace(end, dots + end, 1)


def _ruler(report) -> str:
    """Thin lines and numbers every whole unit or two, to read positions off the picture."""
    from math import ceil, floor
    s, bodies = report.geometry.s, report.geometry.bodies.values()
    points = [p for path in report.geometry.paths if path for p in path]
    x0, y0 = (floor(min([getattr(b, k) / s for b in bodies] + [p[n] for p in points])) - 1 for n, k in enumerate(("x0", "y0")))
    x1, y1 = (ceil(max([getattr(b, k) / s for b in bodies] + [p[n] for p in points])) + 1 for n, k in enumerate(("x1", "y1")))
    step = 1 if s >= .5 else 2
    pen, font = r"\draw[black!14, line width=.2pt]", r"\fontsize{5}{5}\selectfont"
    out = ["% ---- positions, on the picture for review only ----"]
    for x in range(x0, x1 + 1, step):
        out.append(rf"{pen} ({x},{y0}) -- ({x},{y1}); \node[black!60, font={font}, below] at ({x},{y0}) {{{x}}};")
    for y in range(y0, y1 + 1, step):
        out.append(rf"{pen} ({x0},{y}) -- ({x1},{y}); \node[black!60, font={font}, left] at ({x0},{y}) {{{y}}};")
    return "\n".join(out) + "\n"


def _built(tex: str, folder: Path, name: str, formats: tuple, *dpi) -> dict[str, Path]:
    from .compile import build
    return build(tex, folder, name, formats, *dpi)


def _picture(control: dict, profile: str, look, base_dir, marks) -> bytes | None:
    import tempfile
    from .compile import CompileError
    with tempfile.TemporaryDirectory() as tmp:
        try:
            return _built(_tex(control, profile, look, base_dir, marks), Path(tmp), "review", ("png",), REVIEW_DPI)["png"].read_bytes()
        except (CompileError, ValueError, KeyError):
            return None


def make(control: dict, *, name: str, output: Path, asked: dict | None = None, start=None, formats=None, look=None,
         paper: bool = True, profile: str | None = None, base_dir=None, project: str | None = None,
         status: dict | None = None) -> tuple[dict, bytes | None]:
    """One round of the review: (what came of it, the picture to look at).

    ``start``: None goes on from the newest result that fits, "project" from the project's own drawing, or a result.
    ``look``: the colour preset of the circuit (style_presets.controller_of); ``status``: printed in the receipt."""
    from .control.house import require_exportable
    if not isinstance(name, str) or not re.fullmatch(r"[\w-]{1,60}", name):
        raise LinesError("name 是文件名：1～60 个文字、数字、下划线或连字符")
    formats = list(dict.fromkeys(formats or ["pdf", "svg", "png"]))
    if any(f not in FORMATS for f in formats):
        raise LinesError(f"formats 可选 {'、'.join(FORMATS)}")
    own = table_of(control)
    if own.get("algorithm"):
        raise LinesError("算法流程图不是信号框图，这里不改它的线")
    require_exportable(own)
    prof = profile_of(own, profile)
    project_state = _read(own, prof, "控制图")
    said, before, came, rounds = content(project_state), own, "project", []
    if start != "project":
        file = Path(start) if start else find(output, own, project, profile)[0]
        if file is not None:
            before, came = table_of(dressed(own, load(file), profile)), _receipt_of(file)
            rounds = came.get("rounds", []) if isinstance(came, dict) else []
            came = came["name"] if isinstance(came, dict) and came.get("name") else file.name
    old = _read(before, prof, "控制图")
    papered = _paper_look if paper else (lambda table: table)
    common = {"started_from": came, "before": _numbers(old)}
    if asked is None:
        table, done = lr.tidy(before, prof)
        new, refused = lr.read(table, prof), None
    else:
        done, new, refused = [], None, None
        try:
            table = changed(old, prof, asked)
            new = lr.read(table, prof)
        except lr.LineError as exc:
            refused = f"有线走不通：{exc}"
        except LinesError:
            raise
        except (ControlError, ValueError) as exc:
            refused = str(exc)
        if new is not None:
            worse = [m for m in dict.fromkeys([*new.report.errors, *new.issues]) if m not in {*old.issues, *old.report.errors}]
            refused = "；".join(_named(new, worse[:4])) or ("和上一张图一样，没有改动" if new.table == old.table else _no_worse(new, old))
    if new is not None and refused is None and (found := differences(project_state, new)):
        refused = "改完以后和工程的控制图对不上（" + "、".join(found[:3]) + "）"
    if refused is not None:
        shown = new if new is not None else old
        marks = look_at(shown) if not shown.report.errors else []
        return {"adopted": False, "why": refused, **common, **({"tried": _numbers(new)} if new is not None else {}),
                "note": "没有采用，工程和上一张图都没有动。" + ("附图是试出来的样子。" if new is not None else "附图是改之前的样子。"),
                "look_at": marks, "how": HOW}, _picture(papered(shown.table), prof.name, look, base_dir, marks)
    root = Path(output) / FOLDER
    folder, n = root / name, 1
    while folder.exists():
        n += 1
        folder = root / f"{name}-{n}"
    folder.mkdir(parents=True)
    marks, after = look_at(new), _numbers(new)
    rounds = [*rounds, {**({"changes": asked} if asked is not None else {"straightened": done}), "from": came,
                        "before": common["before"], "after": after}]
    try:
        made = _built(_tex(papered(new.table), prof.name, look, base_dir), folder, name, tuple(formats))
        drawing = folder / f"{name}.control.json"
        drawing.write_text(json.dumps(new.table, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        receipt = {"format": FORMAT, "name": folder.name, "project": project, "content": key_of(said),
                   "blocks": [b["id"] for b in own["blocks"]], "drawing": drawing.name, "profile": prof.name,
                   "checks": {"connections": len([k for k in new.keys if k]), "same_as_project": True},
                   "project_drawing": _numbers(project_state), "result": after, "rounds": rounds, "look_at": marks,
                   "files": {k: Path(v).name for k, v in made.items()},
                   "sha256": {k: hashlib.sha256(Path(v).read_bytes()).hexdigest() for k, v in made.items()}, **(status or {})}
        path = folder / f"{name}.receipt.json"
        path.write_text(json.dumps(receipt, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    traded = [f"{said} {common['before'][k]} 变成 {after[k]}" for k, said in MEASURES.items() if after[k] > common["before"][k]]
    return {"adopted": True, **common, "after": after, **({"traded": traded} if traded else {}),
            "project_drawing": receipt["project_drawing"],
            **({"straightened": [{"to": d["line"], "moved": d["moved"]} for d in done]} if asked is None else {}),
            "receipt": str(path), "folder": str(folder), "files": {k: str(v) for k, v in made.items()},
            "checks": f"{receipt['checks']['connections']} 条连线逐条和工程一致，方块、文字、符号、参数一致；工程没有改动",
            "look_at": marks, "canvas": _canvas(new), "how": HOW, **(status or {})}, \
        _picture(papered(new.table), prof.name, look, base_dir, marks)


def _receipt_of(file: Path) -> dict | None:
    for path in sorted(file.glob("*.receipt.json") if file.is_dir() else [file] if file.name.endswith(".receipt.json")
                       else file.parent.glob("*.receipt.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("format") == FORMAT:
                return data
        except (OSError, ValueError, AttributeError):
            continue
    return None


def note(control: dict, profile: str | None = None) -> dict | None:
    """What a control figure that nobody has looked over yet says about its lines, or None when there is nothing to ask."""
    try:
        own = table_of(control)
        if own.get("algorithm"):
            return None
        found = look_at(_read(own, profile_of(own, profile), "控制图"))
    except (LinesError, KeyError, TypeError):
        return None
    found = [f for f in found if any(not w.startswith(lr.KINDS["crossing"]) for w in f["why"])]
    return {"lines": [f"{f['line']}：{'；'.join(f['why'])}" for f in found[:8]], "count": len(found),
            "next_step": "交图以前先看这张控制图的走线：调 polish_control_figure(candidate_id, name)，按返回的图和说明挪线，"
                         "结果另存，不改工程"} if found else None


__all__ = ["FOLDER", "FORMAT", "HOW", "LinesError", "LinesOutdated", "applied", "changed", "changes", "content", "differences",
           "drawing_of", "dressed", "find", "key_of", "load", "look_at", "make", "note"]
