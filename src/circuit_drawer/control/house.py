"""House rules for control diagrams handed in by an outside model (MCP).

Trial runs on 2026-12-01 showed the outside model drawing its own system
charts: hex colours, rounded tinted panels, a big title, legend sentences and
two-line boxes, passed straight through ``create_candidate``.  A person who
draws a control figure for a paper or a contest report draws it plainly, so
the program, not the model, decides how a control diagram looks:

1. ``normalize`` drops every appearance field the model wrote (fills, frames,
   inks, corners, shadows, font sizes, bold, figure-wide sizes) and applies
   the owner's paper look (``control.paper``): one fill per function, rounded
   boxes with a shadow, groups as pale rounded panels.
2. ``text_problems`` refuses what belongs in the caption or the report body:
   a title or sentence drawn inside the figure, boxes with two lines, long
   region names.  The diagram's ``title`` key is kept as the caption and is
   never drawn.
3. A controller bound to a circuit is laid out by the program
   (``arrange.rearrange``, groups refitted by ``fit_groups``); a diagram tied to
   no circuit is marked as an interface sketch that was not simulated.

Publication also checks saved drawings without modifying their data or simulation.
"""
from __future__ import annotations

import re
from typing import Any

from .paper import paper_edits

BOX_APPEARANCE = ("fill", "border", "color", "corner_radius", "shadow", "inner_shadow", "border_width",
                  "font_weight", "size_pt", "icon_color")
LINK_APPEARANCE = ("color", "font_weight", "size_pt")
TEXT_APPEARANCE = ("color", "font_weight", "size_pt")
REGION_APPEARANCE = ("fill", "border", "border_color", "corner_radius", "shadow", "inner_shadow",
                     "border_width", "font_weight", "size", "stack")

# Widths in characters of Chinese text: a Latin letter or digit counts half,
# a formula ($...$) counts one, so "$S_{1H},S_{1L}$" is one symbol; words written
# inside a formula (\\text{...}, Chinese characters) count as words.
MAX_BOX = 8          # a box names one thing: 电压 PI, SEPIC 变换器, TPS63020 升降压
MAX_LABEL = 8        # a signal or limit label: $i_{L}^{*}$, 0~6.5 A, 100 ms 后复位
MAX_REGION = 8       # a group's short name: 数字双闭环, 过流保护
SENTENCE = re.compile(r"[。；！？]|[，、：:;](?=.*\S)")
BREAK = re.compile(r"\\\\|\n|\\newline|\\par\b")
GROUP_PAD = 0.3      # layout units between a group's members and its panel edge
GROUP_TITLE = 0.45   # extra room at the top of a panel for its name


TEXT_IN_MATH = re.compile(r"\\(?:text|textrm|textnormal|textsf|mbox|hbox)\s*\{([^{}]*)\}")
FULL_WIDTH = re.compile(r"[。，、；：！？]")
# Typesetting commands that change colour, size or weight: the program owns the look.
STYLE = re.compile(r"\\(textcolor|color|colorbox|fcolorbox|textbf|bfseries|textit|itshape|emph|underline|"
                   r"tiny|scriptsize|footnotesize|small|normalsize|large|Large|LARGE|huge|Huge|fontsize|"
                   r"selectfont|heiti|kaishu|songti|fangsong|CJKfamily)(?![A-Za-z])")


def _math_width(formula: str) -> float:
    """A formula prints as one symbol, plus whatever words are written inside it
    (\\text{...} or Chinese characters), which count like words outside."""
    words = TEXT_IN_MATH.findall(formula)
    rest = TEXT_IN_MATH.sub("", formula)
    return 1 + sum(width(w) for w in words) + sum(1 for ch in rest if ord(ch) > 0x2e7f)


def width(text: str) -> float:
    """Printed width in Chinese characters (see MAX_BOX)."""
    formulas = re.findall(r"\$([^$]*)\$", text or "")
    text = re.sub(r"\$[^$]*\$", "", text or "")
    text = re.sub(r"\\[A-Za-z]+\*?", "", text)
    text = re.sub(r"[{}_^~\\]", "", text)
    return sum(map(_math_width, formulas)) + sum(0 if ch.isspace() else 1 if ord(ch) > 0x2e7f else 0.5
                                                 for ch in text)


def _sentence(text: str) -> bool:
    """Sentence punctuation outside formulas, in words written inside a formula, or
    full-width punctuation anywhere in a formula."""
    formulas = re.findall(r"\$([^$]*)\$", text)
    if SENTENCE.search(re.sub(r"\$[^$]*\$", "", text)):
        return True
    return any(SENTENCE.search(w) for f in formulas for w in TEXT_IN_MATH.findall(f)) or \
        any(FULL_WIDTH.search(TEXT_IN_MATH.sub("", f)) for f in formulas)


def _drop(obj: dict, keys) -> int:
    n = 0
    for key in keys:
        if key in obj:
            del obj[key]
            n += 1
    return n


def look(raw: dict) -> dict:
    """The owner's paper look (control.paper) on a table, in place."""
    for edit in paper_edits(raw):
        *parents, key = edit["path"]
        target = raw
        for step in parents:
            target = target[step]
        target[key] = edit["value"]
    return raw


SECTIONS = (("blocks", BOX_APPEARANCE), ("links", LINK_APPEARANCE), ("texts", TEXT_APPEARANCE),
            ("regions", REGION_APPEARANCE))
FIGURE_APPEARANCE = ("font_pt", "line_pt", "margin_mm", "crossing_bridges", "style")


def normalize(raw: dict, before: dict | None = None) -> tuple[dict, dict]:
    """(table in the house look, {section: number of appearance values the program overrode}).

    Every appearance field is dropped and the paper look written afresh, so a value
    counts as overridden only when the model wrote one the look does not give.
    Geometry, text and data stay."""
    from copy import deepcopy
    written = deepcopy(raw)
    for section, keys in SECTIONS:
        for item in raw.get(section) or []:
            if isinstance(item, dict):
                _drop(item, keys)
    figure = raw.get("figure")
    if isinstance(figure, dict):
        _drop(figure, FIGURE_APPEARANCE)
        if not figure:
            raw.pop("figure")
    # The crossing convention belongs to the saved drawing, including after a model edit.
    previous = (before or {}).get("figure")
    if isinstance(previous, dict) and isinstance(previous.get("crossing_bridges"), bool):
        if isinstance(raw.get("figure", {}), dict):
            raw.setdefault("figure", {})["crossing_bridges"] = previous["crossing_bridges"]
    # So does the colour preset the user picked: a preset only recolours, the table keeps the house look.
    if isinstance(previous, dict) and isinstance(previous.get("style"), str) and isinstance(raw.get("figure", {}), dict):
        raw.setdefault("figure", {})["style"] = previous["style"]
    look(raw)
    changed = {}
    for section, keys in SECTIONS:
        for mine, final in zip(written.get(section) or [], raw.get(section) or []):
            if isinstance(mine, dict) and isinstance(final, dict):
                n = sum(1 for key in keys if key in mine and mine[key] != final.get(key))
                if n:
                    changed[section] = changed.get(section, 0) + n
    figure = written.get("figure")
    saved = raw.get("figure", {})
    if isinstance(figure, dict) and (n := sum(1 for key in FIGURE_APPEARANCE
                                              if key in figure and (key not in saved or figure[key] != saved[key]))):
        changed["figure"] = n
    return raw, changed


def _strings(raw: dict):
    """(where, what it is, text, width limit) of every string the figure prints.  ``what``
    names the item by what it is (block id, the two ends of a line, a text's place), so a
    string the base table already had is recognised there and only there."""
    for i, block in enumerate(raw.get("blocks") or []):
        if not isinstance(block, dict):
            continue
        name, bid = f"blocks[{i}] ({block.get('id')})", block.get("id")
        if block.get("text"):
            yield (f"{name}.text", ("block", bid, "text"), str(block["text"]),
                   MAX_BOX if block.get("type") != "tag" else MAX_LABEL)
        if block.get("label"):
            yield f"{name}.label", ("block", bid, "label"), str(block["label"]), MAX_LABEL
        for key, text in (block.get("port_labels") or {}).items():
            yield f"{name}.port_labels.{key}", ("block", bid, "port", key), str(text), MAX_LABEL
    for i, link in enumerate(raw.get("links") or []):
        if isinstance(link, dict) and link.get("label"):
            yield (f"links[{i}].label", ("link", repr(link.get("from")), repr(link.get("to"))),
                   str(link["label"]), MAX_LABEL)
    for i, text in enumerate(raw.get("texts") or []):
        if isinstance(text, dict) and text.get("text"):
            yield f"texts[{i}]", ("text", repr(text.get("at"))), str(text["text"]), MAX_LABEL
    for i, region in enumerate(raw.get("regions") or []):
        if isinstance(region, dict) and region.get("label"):
            where = region.get("members") or [region.get("from"), region.get("to")]
            yield f"regions[{i}].label", ("region", repr(where)), str(region["label"]), MAX_REGION


def text_problems(raw: dict, before: dict | None = None) -> list[str]:
    """What a person would not write inside a control figure.  A string the base table
    (``before``) already had on the same item is not judged again; copied onto another
    item it is a new string."""
    seen = {(what, text) for _, what, text, _ in _strings(before)} if isinstance(before, dict) else set()
    problems = []
    for where, what, text, limit in _strings(raw):
        if (what, text) in seen:
            continue
        if (style := STYLE.search(text)):
            problems.append(f"{where}「{text}」用了排版命令 \\{style[1]}：颜色、字号、粗细由程序统一，图里只写文字和公式")
        elif BREAK.search(text):
            problems.append(f"{where}「{text}」分了行：方框和标注只写一行（名称或传递函数），参数写进 label 或报告正文")
        elif _sentence(text):
            problems.append(f"{where}「{text}」是一句说明：图里不写句子，说明写进报告正文，图名写在表的 title（只作图注，不画进图里）")
        elif width(text) > limit:
            problems.append(f"{where}「{text}」太长（约 {width(text):g} 个字，上限 {limit}）：图里只写短名称或符号，"
                            "标题写在表的 title（图注），说明写进报告正文")
    return problems


def require_exportable(raw: dict, *, visible: set[str] | None = None) -> None:
    """Check the boxes that will actually be printed, including controllers opened from disk."""
    if raw.get("algorithm"):
        return
    from .flow import hidden_c_controllers
    problems = []
    multiline = {b["id"]: b["text"] for b in raw.get("blocks", [])
                 if (visible is None or b["id"] in visible) and BREAK.search(b.get("text") or "")}
    if multiline:
        # A saved copy of a shipped drawing retains its original typesetting, even after renaming.
        from .render import TEMPLATES, template
        key = controller_key(raw)
        for name in TEMPLATES:
            original = template(name)
            if key is not None and key == controller_key(original):
                for b in original["blocks"]:
                    if b.get("text") == multiline.get(b["id"]):
                        multiline.pop(b["id"], None)
                break
        problems.extend(f"方框 {bid} 的文字分了行：保留一行短名称，参数移至标注或报告。" for bid in multiline)
    for bid in hidden_c_controllers(raw):
        if visible is not None and bid not in visible:
            continue
        problems.append(f"方框 {bid} 在有状态 C 代码内直接处理多路给定或采样，图中看不到反馈如何进入调节器。"
                        "请将误差求和、调节、限幅或保护拆为图上可运行的方块，再重新仿真。")
    if problems:
        raise ValueError("控制框图尚不能正式导出：\n" + "\n".join(problems))


def graph_key(raw: Any) -> tuple | None:
    """The diagram's signal graph, to tell whether two tables draw the same controller.

    Each line is (from block and port, to block and how it enters).  A port is named by
    what it carries when the block's function names it (Park's d and q outputs), else by
    its side and its order along that side; a summing point's input by its sign, a
    comparator's by upper or lower.  So a copy whose feedback enters with the wrong sign,
    or whose d and q lines are crossed, is not the controller the circuit runs.  Tags
    (signal names at the edge) carry one signal each, and the layout may move their ports,
    so their ports are not compared.  Block types and function kinds count too."""
    import json
    from .ai_structure import endpoint
    from .arrange import loose_structure
    if not isinstance(raw, dict):
        return None
    try:
        structure, stubs, problems = loose_structure(raw)
    except (ValueError, KeyError, TypeError):
        return None
    if problems:
        return None
    blocks = {b["id"]: b for b in raw.get("blocks") or [] if isinstance(b, dict) and b.get("id")}
    functions = raw.get("functions") if isinstance(raw.get("functions"), dict) else {}
    try:
        ends = [(endpoint(l["from"]), endpoint(l["to"])) for l in structure["links"]] + \
               [(endpoint(ref), None) for ref in stubs]
        # a net label carries its port's signal as a line would
        ends += [(endpoint(b["reads"]), (bid, "w", 0.0)) for bid, b in blocks.items()
                 if b.get("type") == "tag" and isinstance(b.get("reads"), str)]
    except ValueError:
        return None
    # each block's used offsets per side, to name a port without a function by its order
    used: dict = {}
    for pair in ends:
        for end in pair:
            if end is not None:
                used.setdefault((end[0], end[1]), set()).add(round(end[2], 6))

    def role(bid, side, offset):
        fn = functions.get(bid) if isinstance(functions.get(bid), dict) else {}
        for group in ("in", "out"):
            for name, port in (fn.get(group) or {}).items() if isinstance(fn.get(group), dict) else ():
                try:
                    _, s2, o2 = endpoint(f"{bid}.{port}")
                except ValueError:
                    continue
                if s2 == side and abs(o2 - offset) < 1e-6:
                    return f"{group}:{name}"
        order = sorted(used.get((bid, side), {0.0}), reverse=True)
        return f"{side}#{order.index(round(offset, 6)) if round(offset, 6) in order else '?'}"

    def leaves(end):
        bid, side, offset = end
        return (bid, None if (blocks.get(bid) or {}).get("type") == "tag" else role(bid, side, offset))

    def enters(end):
        bid, side, offset = end
        kind = (blocks.get(bid) or {}).get("type")
        if kind == "tag":
            return bid, None
        if kind == "sum":
            return bid, "sign:" + str((blocks[bid].get("signs") or {}).get(side, "?"))
        if kind == "compare":
            return bid, "upper" if offset > 0 else "lower" if offset < 0 else "middle"
        if kind == "mul":
            return bid, None      # a product does not care which input is which
        return bid, role(bid, side, offset)
    edges = frozenset((leaves(a), enters(b) if b is not None else ("open", None)) for a, b in ends)
    if not edges:
        return None
    kinds = frozenset((bid, str(b.get("type")), str((functions.get(bid) or {}).get("fn"))
                       if isinstance(functions.get(bid), dict) else None) for bid, b in blocks.items())
    signs = frozenset((bid, json.dumps(b.get("signs"), sort_keys=True)) for bid, b in blocks.items()
                      if b.get("type") == "sum")
    return kinds, signs, edges


def controller_key(raw: Any):
    """graph_key, or for a drawing whose graph cannot be read, its blocks, connections and
    functions as written: two tables with the same key draw the same controller."""
    import json
    key = graph_key(raw)
    if key is not None or not isinstance(raw, dict):
        return key
    blocks = sorted((str(b.get("id")), str(b.get("type")), json.dumps(b.get("signs"), sort_keys=True))
                    for b in raw.get("blocks") or [] if isinstance(b, dict))
    links = sorted((json.dumps(l.get("from")), json.dumps(l.get("to")))
                   for l in raw.get("links") or [] if isinstance(l, dict))
    if not links:
        return None
    return "as written", tuple(blocks), tuple(links), json.dumps(raw.get("functions"), sort_keys=True)


WORDING = {"blocks": ("text", "label", "port_labels", "label_pos"),
           "links": ("label", "label_pos", "label_at", "label_gap"),
           "texts": (), "regions": ("label", "label_pos")}


def same_drawing(raw: Any, before: Any) -> bool:
    """Whether a table draws the same boxes, lines and groups at the same places as
    ``before``: only wording (box text, signal labels, the caption) or appearance changed."""
    if not isinstance(raw, dict) or not isinstance(before, dict):
        return False

    def shape(table):
        out = {}
        for section, appearance in SECTIONS:
            items = []
            for item in table.get(section) or []:
                if isinstance(item, dict):
                    item = {k: v for k, v in item.items() if k not in appearance and k not in WORDING[section]}
                items.append(item)
            out[section] = items
        return out
    return shape(raw) == shape(before)


def fit_groups(arranged: dict, regions: list, profile: str) -> tuple[dict, list[str]]:
    """Put the model's groups back around their members after the program laid the
    diagram out (rearrange starts from an empty canvas).  A group needs ``members``
    (block ids); one whose panel would take in a block that is not a member, or would
    overlap another drawn item, is left out.  Returns (table, ["name：why", ...] left out)."""
    from copy import deepcopy
    from ..profiles import get_profile
    from .check import check
    prof = get_profile(profile)
    rep = check(arranged, prof)
    if not rep.ok:
        return arranged, [f"{r.get('label') or r.get('id') or i}：排版后的图没有通过检查" for i, r in enumerate(regions)]
    s = rep.geometry.s
    bodies = {bid: (bx.x0 / s, bx.y0 / s, bx.x1 / s, bx.y1 / s) for bid, bx in rep.geometry.bodies.items()}
    kept, dropped = [], []
    for i, region in enumerate(regions):
        name = str(region.get("label") or region.get("id") or f"regions[{i}]")
        members = [m for m in region.get("members") or [] if m in bodies]
        if not members:
            dropped.append(f"{name}：没有写 members（方块 id）")
            continue
        x0 = min(bodies[m][0] for m in members) - GROUP_PAD
        y0 = min(bodies[m][1] for m in members) - GROUP_PAD
        x1 = max(bodies[m][2] for m in members) + GROUP_PAD
        y1 = max(bodies[m][3] for m in members) + GROUP_PAD + (GROUP_TITLE if region.get("label") else 0)
        fitted = {k: v for k, v in region.items() if k not in ("from", "to", "fit")}
        fitted.update({"from": [round(x0, 3), round(y0, 3)], "to": [round(x1, 3), round(y1, 3)],
                       "members": members})
        if region.get("label"):
            fitted["label_pos"] = "inside"
        # after the program's layout a panel round its members may take in other boxes
        others = sorted(bid for bid, (bx0, by0, bx1, by1) in bodies.items()
                        if bid not in members and bx0 < x1 and bx1 > x0 and by0 < y1 and by1 > y0)
        if others:
            dropped.append(f"{name}：排版后会圈进非成员方块 {', '.join(others)}")
            continue
        trial = deepcopy(arranged)
        trial["regions"] = kept + [fitted]
        if check(trial, prof).ok:
            kept.append(fitted)
        else:
            dropped.append(f"{name}：色块和别的图元重叠")
    out = deepcopy(arranged)
    out["regions"] = kept
    return look(out), dropped
