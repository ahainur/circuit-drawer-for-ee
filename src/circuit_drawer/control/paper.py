"""Paper presets for control diagrams: black and white, and the tinted paper look.

Published control figures are drawn in black ink on white: reference and
measurement tags lose their cyan and yellow, emphasised blocks lose their
tint, regions become dashed outlines. The preset only writes appearance
fields the figure workspace may change, so geometry, links and the
controller itself stay exactly as they were; the result is undoable like any
other style edit.
"""
from __future__ import annotations

import re
from typing import Any

from .model import block_fill, block_fill_name

INK = "black"
# A box keeps a text colour of its own under the paper look only when it still reads on the tint:
# a contrast of at least 3:1 (WCAG's floor for large text and graphics; red on the pale blue is
# about 4.3, white on it 1.2).  Below that the text turns black (review 12-10: white text set
# for a dark box vanished on the pale tint).
MIN_CONTRAST = 3.0


def is_black(color: Any) -> bool:
    """Whether an ink is black however it is written ("black", "Black", "黑", "#000000")."""
    from ..regions import ink_rgb, valid_ink
    return color is not None and valid_ink(color) and ink_rgb(color) == (0, 0, 0)


def contrast(color: Any, fill: Any) -> float:
    """WCAG contrast ratio of an ink on a block fill (1 to 21); 21 when either cannot be read."""
    from ..regions import ink_rgb, valid_ink
    try:
        tint = block_fill(fill)
    except Exception:
        return 21.0
    if not valid_ink(color) or not isinstance(tint, str) or not tint.startswith("#"):
        return 21.0

    def luminance(rgb):
        channel = [(v / 255) / 12.92 if v / 255 <= 0.03928 else ((v / 255 + 0.055) / 1.055) ** 2.4 for v in rgb]
        return 0.2126 * channel[0] + 0.7152 * channel[1] + 0.0722 * channel[2]
    a, b = luminance(ink_rgb(color)), luminance(tuple(int(tint[i:i + 2], 16) for i in (1, 3, 5)))
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


def text_colors(raw: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(boxes whose own text colour the paper look keeps, boxes whose colour it turns black because it
    would not read on the box's tint), by ID."""
    kept, dimmed = [], []
    for block in raw.get("blocks") or []:
        if not isinstance(block, dict) or block.get("type", "block") not in TINTED:
            continue
        color = block.get("color")
        if color in (None, "") or is_black(color):
            continue
        (kept if contrast(color, block_class(block)[0]) >= MIN_CONTRAST else dimmed).append(str(block.get("id")))
    return kept, dimmed


KEEP_FILLS = ("white", "none", "transparent")


def mono_edits(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """{path, value} edits that turn a control table into the black-and-white paper preset."""
    edits: list[dict[str, Any]] = []

    def put(path: list, current: Any, value: Any) -> None:
        if current != value:
            edits.append({"path": path, "value": value})

    for index, block in enumerate(raw.get("blocks") or []):
        if not isinstance(block, dict):
            continue
        kind = block.get("type", "block")
        base = ["blocks", index]
        fill = block.get("fill")
        # A tag's colours come from its style until a field overrides them.
        if kind == "tag" or (fill is not None and block_fill_name(fill) not in KEEP_FILLS):
            put([*base, "fill"], fill, "white")
        border = block.get("border")
        if border != "none" and (kind == "tag" or border not in (None, INK)):
            put([*base, "border"], border, INK)
        color = block.get("color")
        # A switch's toggle arrow and a tag's text default to red.
        if kind in ("tag", "switch") or color not in (None, INK):
            put([*base, "color"], color, INK)
        if block.get("icon_color"):
            put([*base, "icon_color"], True, False)
    for index, link in enumerate(raw.get("links") or []):
        if isinstance(link, dict) and link.get("color") not in (None, INK):
            put(["links", index, "color"], link["color"], INK)
    for index, text in enumerate(raw.get("texts") or []):
        if isinstance(text, dict) and text.get("color") not in (None, INK):
            put(["texts", index, "color"], text["color"], INK)
    for index, region in enumerate(raw.get("regions") or []):
        if not isinstance(region, dict):
            continue
        base = ["regions", index]
        if region.get("fill", "gray") not in ("none", "transparent"):
            put([*base, "fill"], region.get("fill"), "none")
        if region.get("border", "none") == "none":
            put([*base, "border"], region.get("border"), "dashed")
        put([*base, "border_color"], region.get("border_color"), INK)
    return edits


# The tinted paper look the owner approved on 2026-11-24 ("对味了", supercap_test_v1/10):
# blocks of one function share one fill, rounded with a raised shadow and no black
# frame; reference and measurement tags are black text without a box; groups are
# pale rounded panels with a shadow (2026-12-01). The first class whose words appear in a block's text wins.
CLASSES = (
    ("green", "调制与驱动", re.compile(r"PWM|SVM|\b[SDTE]PS\b|调制|驱动|载波|区间|模式|移相|死区|门极|开关信号", re.I)),
    ("orange", "选择与限幅", re.compile(r"\bMAX\b|\bMIN\b|限幅|饱和|限制|选择|limit", re.I)),
    ("purple", "检测与变换", re.compile(r"检测|测量|观测|PLL|锁相|滤波|采样|sens|abc|dq|αβ|alpha|Park|Clarke|变换", re.I)),
    ("blue", "调节器", re.compile(r"\bP\s*I\b|\bPID\b|\bPR\b|PI\b|\bPD\b|MPC|[Cc]ontrol|K_\{?[pi]|调节|控制|补偿|"
                               r"G_\{?\\?(?:mathrm\{)?c|环")),
)
DEFAULT_CLASS = ("gray", "其他")
# Groups (功率电路, 双闭环, 保护...) are pale rounded panels with the same raised shadow
# (owner 2026-12-01: "虚线框也可以改成圆角阴影淡色色块框"), paler than any block fill,
# and neighbouring groups differ ("不同的色块框可以不一样"): pale blue-grey, green,
# warm and lavender, in the order the groups are listed.
GROUP_FILLS = ("#eef2f7", "#eff5ea", "#fbf2e8", "#f3eff8")
GROUP_FILL = GROUP_FILLS[0]
GROUP_CORNER = 0.15
FRAMELESS_TINTED = ("block", "compare")   # the limiter keeps its frame: its curve is drawn in the frame's ink
TYPE_CLASS = {"limiter": "orange", "compare": "green"}
CORNER = 0.1
TINTED = ("block", "limiter", "compare")


def block_class(block: dict[str, Any]) -> tuple[str, str]:
    """(fill, class name) of a box in the paper look."""
    kind = block.get("type", "block")
    if block.get("shape"):
        return DEFAULT_CLASS        # a logic gate or multiplexer: whatever its id says
    if kind in TYPE_CLASS:
        return next((fill, name) for fill, name, _ in CLASSES if fill == TYPE_CLASS[kind])
    text = str(block.get("text") or "") + " " + str(block.get("id") or "")
    return next(((fill, name) for fill, name, words in CLASSES if words.search(text)), DEFAULT_CLASS)


def paper_edits(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """{path, value} edits for the tinted paper look (see CLASSES)."""
    edits: list[dict[str, Any]] = []

    def put(path: list, current: Any, value: Any) -> None:
        if current != value:
            edits.append({"path": path, "value": value})

    for index, block in enumerate(raw.get("blocks") or []):
        if not isinstance(block, dict):
            continue
        kind = block.get("type", "block")
        base = ["blocks", index]
        if kind in TINTED:
            fill, _ = block_class(block)
            put([*base, "fill"], block.get("fill"), fill)
            put([*base, "corner_radius"], block.get("corner_radius"), CORNER)
            put([*base, "shadow"], block.get("shadow"), True)
            # a logic gate or multiplexer keeps its outline: the shape is the symbol
            if kind in FRAMELESS_TINTED and not block.get("shape"):
                put([*base, "border"], block.get("border"), "none")
            # a colour someone gave a box's text (a fault block in red) stays: the look tints the
            # box, it does not undo a choice (review 12-09: red text turned black); unless it
            # would not read on the tint (white text of a dark box), then black (MIN_CONTRAST)
            color = block.get("color")
            if color is not None and not is_black(color) and contrast(color, fill) < MIN_CONTRAST:
                put([*base, "color"], color, INK)
        elif kind == "tag":
            put([*base, "fill"], block.get("fill"), "none")
            put([*base, "border"], block.get("border"), "none")
            put([*base, "color"], block.get("color"), INK)
    for index, link in enumerate(raw.get("links") or []):
        if isinstance(link, dict) and link.get("color") not in (None, INK):
            put(["links", index, "color"], link["color"], INK)
    groups = 0
    for index, region in enumerate(raw.get("regions") or []):
        if not isinstance(region, dict):
            continue
        base = ["regions", index]
        put([*base, "fill"], region.get("fill"), GROUP_FILLS[groups % len(GROUP_FILLS)])
        groups += 1
        put([*base, "border"], region.get("border"), "none")
        put([*base, "corner_radius"], region.get("corner_radius"), GROUP_CORNER)
        put([*base, "shadow"], region.get("shadow"), True)
    return edits


def classes(raw: dict[str, Any]) -> dict[str, list[str]]:
    """{class name: block IDs} as the paper look groups them, for the summary line."""
    out: dict[str, list[str]] = {}
    for block in raw.get("blocks") or []:
        if isinstance(block, dict) and block.get("type", "block") in TINTED:
            out.setdefault(block_class(block)[1], []).append(str(block.get("id")))
    return out
