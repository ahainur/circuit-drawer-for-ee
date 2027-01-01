"""A clear place near a point for a short name, among everything already drawn (printed centimetres)."""
from __future__ import annotations

import math
import re

from .geometry import Box, text_size

STEPS = (.0, .12, .25, .4)
AROUND = ((-1, 1), (1, 1), (-1, -1), (1, -1), (0, 1), (0, -1), (-1, 0), (1, 0))


# Commands that read or write files or change what TeX means; a caption has no use for any of them.
FOREIGN = re.compile(r"\\(?:input|include\w*|open\w*|read\w*|write\w*|immediate|csname|catcode|\w*def|let|new\w+|renew\w+|usepackage|special|"
                     r"loop|expandafter|begin|end|verb\w*|jobname|par|everypar|directlua|pdf\w+)(?![a-zA-Z])|\^\^")


def words(text, where: str, limit: int = 120) -> str:
    """A caption as TeX: formulas between $ stay, signs that mean something to TeX outside them are plain signs."""
    if not isinstance(text, str) or not text.strip() or len(text) > limit or "\n" in text or "\r" in text:
        raise ValueError(f"{where} 须为一行不超过 {limit} 字的文字")
    if m := FOREIGN.search(text):
        raise ValueError(f"{where} 里不能用 {m[0]}；只写文字和 $公式$")
    parts = re.split(r"(?<!\\)\$", text)
    if len(parts) % 2 == 0:
        raise ValueError(f"{where} 里的 $ 没有成对")
    out = []
    for i, part in enumerate(parts):
        bare = re.sub(r"\\.", "", part)
        depth = 0
        for ch in bare:
            depth += (ch == "{") - (ch == "}")
            if depth < 0:
                break
        if depth:
            raise ValueError(f"{where} 里的大括号没有成对")
        out.append(part if i % 2 else re.sub(r"(?<!\\)([%&#_])", r"\\\1", part).replace("→", r"$\rightarrow$").replace("~", r"$\sim$"))
    return "".join(f"${p}$" if i % 2 else p for i, p in enumerate(out))


def line_box(a, b, half: float) -> Box:
    return Box(min(a[0], b[0]) - half, min(a[1], b[1]) - half, max(a[0], b[0]) + half, max(a[1], b[1]) + half)


def spot(at, text: str, pt: float, taken: list[Box], *, gap: float = .07, width: float = 1.0,
         size: tuple[float, float] | None = None, around=AROUND, others=()) -> Box | None:
    """The nearest box for ``text`` beside ``at`` that meets nothing in ``taken`` and is nearer to it than to ``others``."""
    w, h = size or text_size(text, pt)
    w *= width
    for step in STEPS:
        for dx, dy in around:
            cx = at[0] + dx * (w / 2 + gap + step)
            cy = at[1] + dy * (h / 2 + gap + step)
            box = Box(cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
            if not any(box.overlaps(t, .02) for t in taken) and all(off(box, at) + .1 < off(box, o) for o in others):
                return box
    return None


def off(box: Box, p) -> float:
    """Distance from a point to a box."""
    return math.hypot(max(box.x0 - p[0], 0, p[0] - box.x1), max(box.y0 - p[1], 0, p[1] - box.y1))


def centre(box: Box) -> tuple[float, float]:
    return ((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)


def along(points, text: str, pt: float, taken: list[Box], *, gap: float = .06, width: float = 1.0) -> Box | None:
    """A box for ``text`` beside the longest run of a line that has room."""
    runs = sorted(((math.dist(a, b), a, b) for a, b in zip(points, points[1:])), key=lambda r: -r[0])
    w, h = text_size(text, pt)
    w *= width
    for _, a, b in runs:
        level = abs(a[1] - b[1]) < abs(a[0] - b[0])
        between = sorted((i / 40 for i in range(2, 39)), key=lambda t: abs(t - .5))
        for t in (.5, .3, .7, .15, .85, *between):
            x, y = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
            for sign in (1, -1):
                cx, cy = (x, y + sign * (h / 2 + gap)) if level else (x + sign * (w / 2 + gap), y)
                box = Box(cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
                if not any(box.overlaps(o, .02) for o in taken):
                    return box
    return None
