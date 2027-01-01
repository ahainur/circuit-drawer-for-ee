"""The marks a scene figure is made of: paths, rectangles, circles in millimetres on paper, y downwards.

One mark is a small object (``{"d": "M0,0 L4,0", "line": "ink", "w": 0.6}``).  The parts of the library and the
parts a model draws itself use the same marks, so either can be read, copied and changed.  Colour is kept for the
story of the figure: a mark is grey, or it carries one of the few colours the scene names (``Inks``).
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re

GREYS = {"ink": "#23282D", "mid": "#6B747C", "soft": "#A9B1B8", "pale": "#E4E8EB", "panel": "#F4F4F1",
         "shade": "#DCDCD8", "white": "#FFFFFF", "lamp": "#8D4A3E"}         # lamp: a tail or signal lamp, never more
# name: (direction, stops); a sheen for metal, glass and ground, light from the top left
GRADIENTS = {"body": ("down", ("#FFFFFF", "#EDF0F2", "#BCC4CA")), "front": ("down", ("#FBFCFC", "#E3E7EA")),
             "side": ("down", ("#C9D0D5", "#AEB7BE")), "glass": ("down", ("#56626D", "#2F3941")),
             "round": ("right", ("#D9DEE1", "#F2F4F5", "#AEB6BC")), "can": ("right", ("#BAC3C9", "#EEF1F3", "#98A3AB")),
             "soil": ("down", ("#E9E8E4", "#FFFFFF"))}
GREY_SPREAD = 40                # the largest difference between the channels of a raw colour that still reads as grey
MAX_COLORS = 4
TINT_LIGHT = (.70, .83, .76, .89)       # how light the tints are in greyscale, in the order the colours are named
KINDS = ("d", "rect", "circle", "ellipse")
MARK_KEYS = {"d", "rect", "r", "circle", "ellipse", "fill", "line", "w", "dash", "from_mm", "id"}
HEX = re.compile(r"#[0-9A-Fa-f]{6}")
NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
COUNT = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7, "Z": 0}
KAPPA = .5522847498


class SceneError(ValueError):
    pass


def need(ok, text: str) -> None:
    if not ok:
        raise SceneError(text)


def number(value, where: str, low: float = -1e4, high: float = 1e4) -> float:
    need(type(value) in (int, float) and math.isfinite(value) and low <= value <= high, f"{where} 须为 {low:g}～{high:g} 的数")
    return float(value)


# ---- colour ----------------------------------------------------------------------------------------------
def rgb(color: str) -> tuple[int, int, int]:
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def light(color: str) -> float:
    """How light a colour prints in greyscale, 0 to 1."""
    r, g, b = rgb(color)
    return (.299 * r + .587 * g + .114 * b) / 255


def tint(color: str, goal: float) -> str:
    """The colour mixed with white until it prints as light as ``goal``."""
    now = light(color)
    k = min(max((goal - now) / max(1 - now, 1e-6), 0), 1)
    return "#" + "".join(f"{round(c + (255 - c) * k):02X}" for c in rgb(color))


class Inks:
    """The colours a scene may use: greys and sheens by name, and the few it names itself."""

    def __init__(self, named: dict | None):
        named = {} if named is None else named
        need(isinstance(named, dict) and len(named) <= MAX_COLORS,
             f"colors 是 {{名字: \"#rrggbb\"}}，最多 {MAX_COLORS} 种；颜色只给功率路径或本文的重点，其余用灰")
        self.named, self.tints, self.finish = {}, {}, {}            # finish: what the look of the scene adds
        for i, (key, value) in enumerate(named.items()):
            need(isinstance(key, str) and re.fullmatch(r"[A-Za-z][\w]{0,20}", key) and key not in GREYS and key not in GRADIENTS,
                 f"colors 的名字 {key!r} 须以字母开头，且不能和现成的灰色重名")
            line, pale = (value.get("line"), value.get("tint")) if isinstance(value, dict) else (value, None)
            for c in (line, *([pale] if pale is not None else [])):
                need(isinstance(c, str) and HEX.fullmatch(c), f"colors.{key} 写 \"#rrggbb\"，或 {{line, tint}}")
            self.named[key] = line
            self.tints[key + "-tint"] = pale or tint(line, TINT_LIGHT[i])

    def solid(self, name, where: str) -> str:
        """A flat colour as #rrggbb."""
        need(isinstance(name, str), f"{where} 须为颜色名")
        for table in (self.named, self.tints, GREYS, self.finish):
            if name in table:
                return table[name]
        need(HEX.fullmatch(name), f"{where} 没有颜色 {name}；可用 {'、'.join([*self.named, *self.tints, *GREYS])}")
        need(max(rgb(name)) - min(rgb(name)) <= GREY_SPREAD,
             f"{where} 的 {name} 不是灰色；要用彩色，先在 colors 里起名字（最多 {MAX_COLORS} 种）")
        return name


def tikz(color: str) -> str:
    r, g, b = rgb(color)
    return f"{{rgb,255:red,{r};green,{g};blue,{b}}}"


def filling(name: str, inks: Inks, where: str) -> str:
    """The TikZ option that fills a shape."""
    if name in GRADIENTS:
        way, stops = GRADIENTS[name]
        ends = ("top", "bottom") if way == "down" else ("left", "right")
        words = [f"{ends[0]} color={tikz(stops[0])}", f"{ends[1]} color={tikz(stops[-1])}"]
        if len(stops) == 3:
            words.append(f"middle color={tikz(stops[1])}")
        return ", ".join(words)
    return f"fill={tikz(inks.solid(name, where))}"


# ---- outlines ----------------------------------------------------------------------------------------------
def _arc(p, q, rx, ry, turn, large, sweep) -> list[tuple]:
    """An SVG arc as Bézier curves (SVG 1.1, appendix F.6)."""
    rx, ry = abs(rx), abs(ry)
    if p == q:
        return []
    if rx < 1e-9 or ry < 1e-9:
        return [("L", *q)]
    c, s = math.cos(math.radians(turn)), math.sin(math.radians(turn))
    dx, dy = (p[0] - q[0]) / 2, (p[1] - q[1]) / 2
    x, y = c * dx + s * dy, -s * dx + c * dy
    if (over := (x / rx) ** 2 + (y / ry) ** 2) > 1:
        rx, ry = rx * over ** .5, ry * over ** .5
    low = (rx * y) ** 2 + (ry * x) ** 2
    k = max(((rx * ry) ** 2 - low) / low, 0) ** .5 * (-1 if large == sweep else 1)
    u, v = k * rx * y / ry, -k * ry * x / rx
    cx, cy = c * u - s * v + (p[0] + q[0]) / 2, s * u + c * v + (p[1] + q[1]) / 2
    a0 = math.atan2((y - v) / ry, (x - u) / rx)
    span = math.atan2((-y - v) / ry, (-x - u) / rx) - a0
    span += 2 * math.pi if sweep and span < 0 else -2 * math.pi if not sweep and span > 0 else 0
    n = max(1, math.ceil(abs(span) / (math.pi / 2) - 1e-9))
    step, out = span / n, []
    t = 4 / 3 * math.tan(step / 4)

    def at(a, b):                       # a point of the unit circle's frame on the page
        return c * rx * a - s * ry * b + cx, s * rx * a + c * ry * b + cy
    for i in range(n):
        a, b = a0 + i * step, a0 + (i + 1) * step
        out.append(("C", *at(math.cos(a) - t * math.sin(a), math.sin(a) + t * math.cos(a)),
                    *at(math.cos(b) + t * math.sin(b), math.sin(b) - t * math.cos(b)), *at(math.cos(b), math.sin(b))))
    return out


def outline(d: str, where: str) -> list[tuple]:
    """An SVG path as absolute M, L, C and Z steps."""
    need(isinstance(d, str) and 0 < len(d) <= 6000, f"{where}.d 须为不超过 6000 字的 SVG 路径")
    out, at, begin, last, i, letter = [], (0., 0.), (0., 0.), None, 0, None
    text = d.strip()
    while i < len(text):
        if text[i] in " ,\t\n\r":
            i += 1
            continue
        if text[i].isalpha():
            letter = text[i]
            need(letter.upper() in COUNT, f"{where}.d 里有不认识的命令 {letter}")
            i += 1
            if letter in "Zz":
                need(out, f"{where}.d 须以 M 开头")
                out.append(("Z",))
                at, last = begin, None
                continue
        need(letter and letter not in "Zz", f"{where}.d 第 {i + 1} 个字符处缺少命令")
        kind, values = letter.upper(), []
        while len(values) < COUNT[kind]:
            while i < len(text) and text[i] in " ,\t\n\r":
                i += 1
            if kind == "A" and len(values) in (3, 4) and i < len(text) and text[i] in "01":     # flags may stick together
                values.append(float(text[i]))
                i += 1
                continue
            m = NUMBER.match(text, i)
            need(m, f"{where}.d 里 {letter} 后面的数不够")
            values.append(float(m[0]))
            i = m.end()
        need(out or kind == "M", f"{where}.d 须以 M 开头")
        ox, oy = at if letter.islower() else (0., 0.)
        if kind in "HV":
            at = (ox + values[0], at[1]) if kind == "H" else (at[0], oy + values[0])
            out.append(("L", *at))
            last = None
        elif kind == "A":
            to = (ox + values[5], oy + values[6])
            out += _arc(at, to, values[0], values[1], values[2], bool(values[3]), bool(values[4]))
            at, last = to, None
        else:
            v = [value + (oy if k % 2 else ox) for k, value in enumerate(values)]
            if kind in "ML":
                out.append((kind, *v))
                if kind == "M":
                    begin, letter = tuple(v), "l" if letter == "m" else "L"
                last = None
            else:
                if kind in "ST":        # the first handle mirrors the one before
                    seen = last if last and last[0] == ("C" if kind == "S" else "Q") else None
                    v = [*((2 * at[0] - seen[1], 2 * at[1] - seen[2]) if seen else at), *v]
                if kind in "QT":
                    last = ("Q", v[0], v[1])
                    v = [at[0] + 2 / 3 * (v[0] - at[0]), at[1] + 2 / 3 * (v[1] - at[1]),
                         v[2] + 2 / 3 * (v[0] - v[2]), v[3] + 2 / 3 * (v[1] - v[3]), v[2], v[3]]
                else:
                    last = ("C", v[2], v[3])
                out.append(("C", *v))
            at = tuple(v[-2:])
    need(len(out) > 1, f"{where}.d 没有画出东西")
    return out


def rectangle(x, y, w, h, r=0.) -> list[tuple]:
    r = min(r, w / 2, h / 2)
    if r <= 0:
        return [("M", x, y), ("L", x + w, y), ("L", x + w, y + h), ("L", x, y + h), ("Z",)]
    k = r * (1 - KAPPA)
    return [("M", x + r, y), ("L", x + w - r, y), ("C", x + w - k, y, x + w, y + k, x + w, y + r),
            ("L", x + w, y + h - r), ("C", x + w, y + h - k, x + w - k, y + h, x + w - r, y + h),
            ("L", x + r, y + h), ("C", x + k, y + h, x, y + h - k, x, y + h - r),
            ("L", x, y + r), ("C", x, y + k, x + k, y, x + r, y), ("Z",)]


def ellipse(x, y, a, b) -> list[tuple]:
    u, v = a * KAPPA, b * KAPPA
    return [("M", x + a, y), ("C", x + a, y + v, x + u, y + b, x, y + b), ("C", x - u, y + b, x - a, y + v, x - a, y),
            ("C", x - a, y - v, x - u, y - b, x, y - b), ("C", x + u, y - b, x + a, y - v, x + a, y), ("Z",)]


def moved(steps: list[tuple], place) -> list[tuple]:
    """The outline with every point put through ``place(x, y)``."""
    out = []
    for step in steps:
        v = step[1:]
        out.append((step[0], *(c for k in range(0, len(v), 2) for c in place(v[k], v[k + 1]))))
    return out


def flat(steps: list[tuple], n: int = 10) -> list[list[tuple[float, float]]]:
    """The outline as polylines; a closed one ends where it began."""
    out, at = [], None
    for step in steps:
        if step[0] == "M":
            out.append([step[1:]])
        elif step[0] == "L":
            out[-1].append(step[1:])
        elif step[0] == "C":
            p, a, b, q = at, step[1:3], step[3:5], step[5:]
            out[-1] += [tuple((1 - t) ** 3 * p[k] + 3 * (1 - t) ** 2 * t * a[k] + 3 * (1 - t) * t * t * b[k] + t ** 3 * q[k]
                              for k in (0, 1)) for t in (i / n for i in range(1, n + 1))]
        else:
            out[-1].append(out[-1][0])
        at = out[-1][-1]
    return out


def closed(steps: list[tuple]) -> bool:
    return any(s[0] == "Z" for s in steps)


def inside(point, rings: list[list[tuple]]) -> bool:
    """Even-odd test against the polylines of an outline."""
    x, y, hit = *point, False
    for ring in rings:
        for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
            if (y0 > y) != (y1 > y) and x < (x1 - x0) * (y - y0) / (y1 - y0) + x0:
                hit = not hit
    return hit


def path_tex(steps: list[tuple]) -> str:
    n = lambda v: f"{v:.3f}".rstrip("0").rstrip(".") if abs(v) >= .0005 else "0"
    p = lambda x, y: f"({n(x)},{n(y)})"
    out = []
    for step in steps:
        v = step[1:]
        out.append(p(*v) if step[0] == "M" else f"--{p(*v)}" if step[0] == "L" else "--cycle" if step[0] == "Z"
                   else f"..controls {p(*v[:2])} and {p(*v[2:4])}..{p(*v[4:])}")
    return "".join(out)


# ---- marks ---------------------------------------------------------------------------------------------------
@dataclass
class Mark:
    """One outline on the page, ready to draw."""
    steps: list
    fill: str | None
    line: str | None
    w: float                    # points
    dash: str | None = None
    from_mm: float = 0          # left out of a part drawn narrower than this


def mark(raw, inks: Inks, where: str) -> Mark:
    need(isinstance(raw, dict), f"{where} 须为对象")
    kind = [k for k in KINDS if k in raw]
    need(len(kind) == 1, f"{where} 须恰好写 {'、'.join(KINDS)} 中的一种")
    extra = sorted(set(raw) - MARK_KEYS)
    need(not extra, f"{where} 没有 {'、'.join(extra)}；可用 {'、'.join(sorted(MARK_KEYS))}")
    kind = kind[0]
    if kind == "d":
        steps = outline(raw["d"], where)
    else:
        size = {"rect": 4, "circle": 3, "ellipse": 4}[kind]
        value = raw[kind]
        need(isinstance(value, (list, tuple)) and len(value) == size, f"{where}.{kind} 须为 {size} 个数")
        v = [number(x, f"{where}.{kind}") for x in value]
        need(all(x > 0 for x in v[2:]), f"{where}.{kind} 的尺寸须大于零")
        steps = rectangle(*v, number(raw.get("r", 0), f"{where}.r", 0, 100)) if kind == "rect" else \
            ellipse(v[0], v[1], v[2], v[-1])
    fill, line = raw.get("fill"), raw.get("line")
    fill, line = (None if c == "none" else c for c in (fill, line))
    need(fill or line, f"{where} 既没有 fill 也没有 line，画出来看不见")
    if fill:
        filling(fill, inks, f"{where}.fill")
    if line:
        inks.solid(line, f"{where}.line")
    need(raw.get("dash") in (None, "dashed", "dotted"), f"{where}.dash 可用 dashed、dotted")
    return Mark(steps, fill, line, number(raw.get("w", .5), f"{where}.w", .1, 12), raw.get("dash"),
                number(raw.get("from_mm", 0), f"{where}.from_mm", 0, 400))


def mark_tex(m: Mark, inks: Inks) -> str:
    from .drawing_style import dash
    options = []
    if m.fill:
        options.append(filling(m.fill, inks, "fill"))
    if m.line:
        options += [f"draw={tikz(inks.solid(m.line, 'line'))}", f"line width={m.w:.3g}pt"]
        if m.dash:
            options.append(dash(m.dash, m.w))
    return rf"\path[{', '.join(options)}] {path_tex(m.steps)};" + "\n"
