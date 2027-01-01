"""Figures made with draw_in_style in a paper draft: the main circuit, the circuit with its controller, operating modes.

A figure is taken by its receipt.  It goes in only while the circuit it was drawn from is still the circuit of the paper
and the file is the one the receipt was written for.  Operating modes may come from a partial circuit (a stage on its own,
with a source for what feeds it, or its own source without the filter behind it): the parts it shares with the paper's
circuit then have the same values and are wired the same way among themselves, and the paper says which parts of the
drawing stand for the rest.

A scene figure (draw_scene_figure) is Fig. 1, in the introduction.  It shows no circuit that could be compared, but every
number on it has to be a number of the paper: a figure left over from an earlier design is refused.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from .geometry import has_wide
from .paper_text import DraftError
from .scene_figure import RECEIPT_FORMAT as SCENE, in_words
from .spice import VOLTAGE_SOURCES
from .written_numbers import ABOUT, REWRITE, key as number_key, read as read_numbers

ROLES = {"circuit": "主电路图", "control": "控制图", "overview": "总览图"}
SECTIONS = {"circuit": "电路和控制一节", "simulation": "仿真结果一节"}
FIELDS = {"source", "caption", "stands_for", "section", "text", "columns"}
HIGH_CM = .9 * 696 / 72.27 * 2.54      # what \fitgraphic leaves of the text height of an IEEEtran page
COLUMN_HIGH_CM = 13        # a taller figure in one column takes the page width instead, where it can be laid out lower
SMALLEST_PT = 6            # below this the lettering of a printed figure is not read any more
FILLED = .75               # a figure across the page uses at least this much of its width
SHARED = 3                 # a partial circuit has at least this many parts of the paper's
ROUNDED = .01              # a figure may round a number to the digits it shows, by this much at most
SCENE_UNCHECKED = ("numbers 只说明稿子里有同样大小的数，stated_as 是对上的键，请看一眼是不是同一个量；正负号、交流和直流没有区分；"
                   "图里的导线接法没有和工程核对，请对照场景图回执里的 connections 和主电路看一遍")


# ---- the scene figure --------------------------------------------------------------------------------------------
def scene_numbers(item: dict, known: dict[str, tuple[str, str]], where: str) -> dict:
    """Which number of the paper each one on the figure is, refused when there is none; both ends of a range are looked up.

    {numbers: [{number, stated_as, source, scene_says}], confirm: [...], without_unit: [...]}.  ``confirm`` names the numbers
    that several of the paper's have the size of: which one is meant can only be told from where it stands on the figure."""
    texts = {k: read_numbers(text) for k, (text, _) in known.items()}
    stated = [(k, q.said, q.unit, value) for k, found in texts.items() for q in found.quantities for value, _ in q.values]
    words = [(word, in_words(word)) for word in dict.fromkeys(item["words"])]
    if unclear := [f"“{word}” 里的 {said}" for word, found in words for said in found.unclear]:
        raise DraftError(f"{where} 场景图上 {'、'.join(unclear)} 读不准是哪个数，改写后重画场景图：{REWRITE}")
    said = {number_key(k, tilde=ABOUT): source for k, source in item["said"].items()}
    out, confirm, strange = [], [], []
    for q in {q.said: q for _, found in words for q in found.quantities}.values():
        says, ends, hint = said.get(number_key(q.said)), [], ""
        for value, half in q.values:
            same = [(k, shown, abs(v - value) - 1e-9 * value) for k, shown, unit, v in stated if unit == q.unit]
            ends.append(list(dict.fromkeys(k for k, _, off in same if off <= min(half, ROUNDED * value))))
            if not ends[-1] and (near := [(k, shown) for k, shown, off in same if off <= half]):
                hint = f"稿子里 {near[0][0]} 是 {near[0][1]}，差得超过 {ROUNDED:.0%}，图上请多写一位"
        if not all(ends):
            missing = [part for part, end in zip(q.parts, ends) if not end]
            notes = [f"找不到的是 {'、'.join(missing)}"] * (len(ends) > 1) + [f"图上写的出处：{says}"] * bool(says) + [hint] * bool(hint)
            strange.append(q.said + (f"（{'；'.join(notes)}）" if notes else ""))
            continue
        keys = [k for k in ends[0] if all(k in e for e in ends)]
        # load.runs is the range of the very quantity load is (paper_draft): where both have the size, the setting is meant
        keys = [k for k in keys if not (k.endswith(".runs") and k.removesuffix(".runs") in keys)]
        if len(keys) > 1:
            confirm.append(f"图上的 {q.said} 和稿子里的 {'、'.join(keys)} 一样大：请按它在图上的位置确认是哪一个量")
        if not keys:
            keys = list(dict.fromkeys(k for e in ends for k in e))
            confirm.append(f"图上的 {q.said} 在稿子里不是同一个量：{'；'.join(f'{part} 对上 ' + ' 或 '.join(end) for part, end in zip(q.parts, ends))}。请确认说的是不是这些量")
        out.append({"number": q.said, "stated_as": keys, "source": "；".join(dict.fromkeys(known[k][1] for k in keys)), **({"scene_says": says} if says else {})})
    if strange:
        odd = "；".join(f"numbers.{k} 写的 {'、'.join(found.unclear)} 读不准，没有拿来比：{REWRITE}" for k, found in texts.items() if found.unclear)
        raise DraftError(f"{where} 场景图上的 {'、'.join(strange)} 不是这篇稿子里的数。设计改过就按现在的数重画场景图；"
                         "数是对的、只是工程里没有写，就在 numbers 里写上 {键: {text, source}}" + (f"。{odd}" if odd else ""))
    return {"numbers": out, "confirm": confirm, "without_unit": [word for word, found in words if found.without_unit]}


def _scene(item: dict, where: str, file: Path, receipt: dict) -> dict:
    if "stands_for" in item or "section" in item:
        raise DraftError(f"{where} 是场景图，固定放在引言里作图 1：去掉 stands_for 和 section")
    if not {"sha256", "files", "size_mm", "words", "numbers", "flows"} <= set(receipt) or "pdf" not in receipt["sha256"]:
        raise DraftError(f"{where} 的场景图回执缺内容（多半是旧版本画的）：用现在的版本加 final=true 重新画一次")
    pdf = file.parent / Path(receipt["files"]["pdf"]).name
    if not pdf.is_file() or hashlib.sha256(pdf.read_bytes()).hexdigest() != receipt["sha256"]["pdf"]:
        raise DraftError(f"{where} 的 {pdf.name} 不在了，或者画好以后被改过：重新画一次")
    said = {**{f["power"]: f["source"] for f in receipt["flows"]}, **receipt["numbers"]}
    wide, apart_from = _across(pdf, receipt["size_mm"][0] / 10, item.get("columns"))
    return {"pdf": pdf, "figure": "scene", "caption": item["caption"], "wide": wide, "apart": apart_from, "stands_for": None,
            "section": "introduction", "text": item.get("text"), "controlled": False, "extra": [],
            "chinese": any(has_wide(w) for w in receipt["words"]), "words": receipt["words"], "said": said}


# ---- figures of draw_in_style ------------------------------------------------------------------------------------
def _opened(item: dict, where: str) -> tuple[Path, dict]:
    file = Path(item["source"])
    if file.is_dir():
        found = sorted(file.glob("*.receipt.json"))
        if len(found) != 1:
            raise DraftError(f"{where} 的文件夹里没有找到唯一的 .receipt.json：source 写出图时返回的 receipt")
        file = found[0]
    from .polished_lines import FORMAT as LINES
    from .style_figure import FORMAT
    try:
        receipt = json.loads(file.read_text(encoding="utf-8"))
        known = receipt.get("format") in (FORMAT, SCENE)
        if receipt.get("format") == LINES:
            raise DraftError(f"{where} 是 polish_control_figure 的结果，不用放进 figures：初稿和总览图会自动用它画控制图，"
                             "要指定哪一份就写在 control_lines 里")
    except DraftError:
        raise
    except (OSError, ValueError, AttributeError):
        known = False
    if not known:
        raise DraftError(f"{where} 的 source 不是 draw_in_style 或 draw_scene_figure 的回执（.receipt.json）；波形图和谐波图放在 waveforms 里")
    return file, receipt


def _receipt(file: Path, receipt: dict, where: str) -> tuple[Path, dict]:
    from .style_figure import _sha
    if receipt["figure"] == "waves":
        raise DraftError(f"{where} 是示意波形图：论文里的波形用 export_waveform_figure 导出，放在 waveforms 里")
    if receipt.get("acceptance"):
        raise DraftError(f"{where} 用的是快速筛查的记录，不能放进稿子")
    if "circuit" not in receipt or "pdf" not in (receipt.get("sha256") or {}):
        raise DraftError(f"{where} 没有留下它画的电路，或没有导出 PDF：用现在的版本带 pdf 格式重新画一次")
    pdf = file.parent / Path(receipt["files"]["pdf"]).name
    if not pdf.is_file() or _sha(pdf) != receipt["sha256"]["pdf"]:
        raise DraftError(f"{where} 的 {pdf.name} 不在了，或者画好以后被改过：重新画一次")
    return pdf, receipt


def _table(folder: Path, receipt: dict, where: str) -> dict:
    try:
        table = json.loads((folder / Path(receipt["circuit"]).name).read_text(encoding="utf-8"))
        if isinstance(table, dict) and isinstance(table.get("elements"), list):
            return table
    except (OSError, ValueError):
        pass
    raise DraftError(f"{where} 旁边的电路文件读不出来：重新画一次")


def printed(pdf: Path, wide: bool) -> tuple[float, float, float] | None:
    """(scale, pt of the smallest lettering, height in cm) of a figure on the page; None when the file cannot be read."""
    from .paper_draft import COLUMN_CM, PAGE_CM
    from .pdf_text import _PDF_LOCK, pdf_font_check
    row = pdf_font_check(str(pdf), SMALLEST_PT)
    if not row.get("measured_pt") or not row.get("height_cm"):
        return None
    import pypdfium2 as pdfium
    with _PDF_LOCK, pdfium.PdfDocument(str(pdf)) as document:
        width = document[0].get_width() / 72 * 2.54
    scale = min(1, (PAGE_CM if wide else COLUMN_CM) / width, HIGH_CM / row["height_cm"])
    return scale, row["measured_pt"] / 72 * 72.27 * scale, row["height_cm"] * scale


def shrunk(pdf: Path, wide: bool) -> tuple[float, float] | None:
    """(scale, pt of the smallest lettering then) of a figure that is printed too small to read, or None."""
    seen = printed(pdf, wide)
    return seen[:2] if seen and seen[1] < SMALLEST_PT - .05 else None


def one_column(pdf: Path) -> bool | None:
    """Whether a figure is readable in one column and leaves room for text there; None when the file cannot be read."""
    seen = printed(pdf, False)
    return seen and seen[1] >= SMALLEST_PT - .05 and seen[2] <= COLUMN_HIGH_CM


def _across(pdf: Path, width: float, asked: int | None) -> tuple[bool, str | None]:
    """(whether a figure ``width`` cm wide goes across the page, why the columns that were ``asked`` for are not taken).  By
    itself: one column when it was drawn for one, or is readable there and leaves room for text."""
    from .paper_draft import COLUMN_CM, PAGE_CM
    fits = width <= COLUMN_CM * 1.02 or bool(one_column(pdf))
    if asked == 1 and not fits:
        seen = printed(pdf, False)
        return (False, None) if seen and seen[1] >= SMALLEST_PT - .05 else (True, "放进一栏字会小于 6 pt，仍占两栏")
    if asked == 2 and fits:
        return (True, None) if width >= FILLED * PAGE_CM else (False, f"图只有 {width:.1f} cm 宽，占不满两栏，仍放在一栏里")
    return not fits, None


def partial(whole: dict, part: dict) -> tuple[list[str], str | None]:
    """(parts only ``part`` has, why it is no part of ``whole``)."""
    from . import design_match
    from .content_check import read_nets
    from .mode_sheet import bare
    ours, theirs = ({e["id"]: e for e in t["elements"]} for t in (bare(whole), bare(part)))
    shared = ours.keys() & theirs.keys()
    if len(shared) < SHARED:
        return [], "它和这篇稿子的主电路几乎没有相同的器件"
    if other := sorted(i for i in shared if ours[i]["kind"] != theirs[i]["kind"]):
        return [], f"{'、'.join(other)} 在两边不是同一种器件"
    values = [((t.get("simulation") or {}).get("components") or {}) for t in (whole, part)]
    skip = design_match.conditions(whole) | design_match.conditions(part)
    given = lambda table, i, key: design_match.plain((table.get(i) or {}).get(key)) if isinstance(table.get(i), dict) else None
    for i in sorted(shared - skip):
        for key in ("value", "ratio", "ratio2", "magnetizing_inductance", "leakage_inductance", "ron", "frequency"):
            a, b = (given(v, i, key) for v in values)
            if a is not None and b is not None and not design_match.same(a, b):
                return [], f"{i} 的 {key} 不同：主电路 {a}，那张图 {b}"
    nets = [read_nets(bare(t)) for t in (whole, part)]
    pins = sorted(p for p in nets[0].keys() & nets[1].keys() if p.partition(".")[0] in shared)
    supply = lambda p: theirs[p.partition(".")[0]]["kind"] in VOLTAGE_SOURCES
    behind = _behind(ours, theirs, nets[0])
    stands = set()
    for k, p in enumerate(pins):
        for q in pins[:k]:
            if (nets[0][p] == nets[0][q]) == (nets[1][p] == nets[1][q]):
                continue
            fed, other = (p, q) if supply(p) else (q, p)
            if nets[1][p] == nets[1][q] and supply(fed) and not supply(other) and nets[0][other] in behind(fed):
                stands.add(fed.partition(".")[0])         # its filter or its shunt is not drawn
                continue
            return [], f"{q} 和 {p} 在主电路里{'相连' if nets[0][p] == nets[0][q] else '不相连'}，在那张图里{'相连' if nets[1][p] == nets[1][q] else '不相连'}"
    return [i for i in theirs if i not in ours or i in stands], None


def _behind(ours: dict, theirs: dict, nets: dict):
    """The nodes of the whole circuit that a pin of a source reaches through parts in series with it that the partial circuit
    leaves out (a filter inductor, a shunt, a contactor).  Followed from the pin to the first branch: what lies across the
    source, a bleeder or another converter, is no way from its plus to its minus."""
    at: dict = {}
    for i, e in ours.items():
        ends = frozenset(nets[p] for name in e["pins"] if name not in ("g", "gate") and (p := f"{i}.{name}") in nets)
        for n in ends if e["kind"] != "C" else ():
            at.setdefault(n, {})[i] = ends

    def reached(pin: str) -> set:
        source = pin.partition(".")[0]
        node, seen = nets[pin], {nets[pin]}
        far = at[node][source] - seen
        while True:
            ways = {i: ends for i, ends in at[node].items() if i != source and not ends <= seen | far}
            if len(set(ways.values())) != 1 or ways.keys() & theirs.keys() or len(ends := next(iter(ways.values()))) != 2:
                return seen
            node = next(iter(ends - {node}))
            seen.add(node)
    return reached


def read(items, raw: dict, problem) -> list[dict]:
    """The figures asked for: {pdf, receipt, columns, figure, caption, wide, apart, stands_for, section, text, extra, chinese}, ``apart`` being
    why it is not as wide as asked.  ``problem(table, folder)``: why another circuit is not the one of the paper, or None."""
    if items is None:
        return []
    if not isinstance(items, list):
        raise DraftError("figures 写成列表：[{source: draw_in_style 或 draw_scene_figure 的回执, caption, stands_for?, section?, text?, columns?}]")
    out, roles = [], {}
    for i, item in enumerate(items, 1):
        where = f"figures 第 {i} 张"
        if not isinstance(item, dict) or set(item) - FIELDS or not all(isinstance(item.get(k), str) and item[k].strip() for k in ("source", "caption")):
            raise DraftError(f"{where} 要写 source（出图时返回的回执）和 caption，可加 stands_for、section、text、columns")
        if item.get("columns") not in (None, 1, 2):
            raise DraftError(f"{where} 的 columns 写 1（单栏）或 2（双栏）；不写由程序定")
        file, receipt = _opened(item, where)
        if receipt["format"] == SCENE:
            if "scene" in roles:
                raise DraftError(f"{where} 和第 {roles['scene']} 张都是场景图，论文图 1 只能有一张")
            roles["scene"] = i
            out.append(_scene(item, where, file, receipt))
            continue
        role, section = item.get("stands_for"), item.get("section")
        if role is not None and role not in ROLES:
            raise DraftError(f"{where} 的 stands_for 可选 {'、'.join(f'{k}（代替{v}）' for k, v in ROLES.items())}；不代替就不写")
        if section is not None and (role or section not in SECTIONS):
            raise DraftError(f"{where} 的 section 可选 {'、'.join(f'{k}（{v}）' for k, v in SECTIONS.items())}，代替别的图时不写")
        pdf, receipt = _receipt(file, receipt, where)
        controlled = receipt["figure"] == "system" and (receipt.get("evidence") or {}).get("control", True) is not False
        if role and receipt["figure"] != "system":
            raise DraftError(f"{where} 是模态图，不能代替{ROLES[role]}：去掉 stands_for")
        if role in ("control", "overview") and not controlled:
            raise DraftError(f"{where} 里没有控制器，不能代替{ROLES[role]}")
        others = {k: n for k, n in roles.items() if k != "scene"}
        if role in others or "overview" in (*others, role) and others and role:
            raise DraftError(f"{where} 和第 {others.get(role) or next(iter(others.values()))} 张代替的是同一处：总览图已经包括主电路和控制，各处只能有一张")
        if role:
            roles[role] = i
        table, extra = _table(pdf.parent, receipt, where), []
        why = problem(table, pdf.parent)
        if why and receipt["figure"] == "modes":
            try:
                extra, apart = partial(raw, table)
            except ValueError as exc:
                apart = str(exc)
            why = apart and f"{why}。当成其中一部分也对不上：{apart}"
        if why:
            raise DraftError(f"{where} 画的不是现在这个电路：{why}")
        labels = {e["id"]: e.get("label") for e in table["elements"]}
        wide, apart_from = _across(pdf, receipt.get("width_cm", 99), item.get("columns"))
        out.append({"pdf": pdf, "receipt": file, "columns": item.get("columns"), "figure": receipt["figure"], "caption": item["caption"], "wide": wide, "apart": apart_from,
                    "stands_for": role, "section": section or "circuit", "text": item.get("text"), "controlled": controlled,
                    "extra": [labels[i] or i for i in extra], "chinese": bool(receipt.get("chinese"))})
    return out


__all__ = ["ROLES", "partial", "read"]
