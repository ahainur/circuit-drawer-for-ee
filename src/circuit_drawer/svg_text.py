"""SVG with editable words.

pdftocairo draws every letter as an outline, so PowerPoint, Visio or
Inkscape show a label as a group of shapes.  This module keeps the
drawing from pdftocairo and swaps each label's outlines for <text>:
one <text> per run of letters in one font, size and baseline, and the
runs of one label (a symbol and its subscript) in one <g>.  Letters come
from the PDF's own text layer through pdfium, in the same order as the
outlines, so a letter pdfium cannot name keeps its outline.

Faces map to fonts that Office readers have: Times New Roman for the
serif text and maths, SimSun / KaiTi / SimHei for Chinese, Arial and
Courier New for sans and monospace.  A reader without the face uses its
own fallback, so the words stay right while the letter shapes may move
slightly from the PDF."""

from __future__ import annotations

import ctypes
import math
import re
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
HREF = f"{{{XLINK_NS}}}href"
GLYPH = re.compile(r"#glyph")

# Fonts whose letters are symbols, not text: never set in italic.
SYMBOLIC = ("cmsy", "cmex", "msam", "msbm", "symbol", "txsy", "txex", "pxsy", "pxex",
            "esint", "wasy", "rsfs", "eufm", "bbm", "stmary", "dingbat", "zapf")
FAMILIES = (
    (r"gbsn|song|simsun|stsong|fandolsong|ming|serifcjk|notoserifcjk", "SimSun"),
    (r"gkai|kaiti|stkaiti|fandolkai|\bkai", "KaiTi"),
    (r"gbhei|simhei|fandolhei|stheiti|sanscjk|\bhei", "SimHei"),
    (r"courier|mono|cmtt|txtt|lmtt|pcr", "Courier New"),
    (r"helvet|arial|nimbussan|sans|cmss|lmss|phv|txss", "Arial"),
)
FLAG_ITALIC = 64
SAME_LINE = 0.08      # of the font size: baseline wobble within one run
TIGHT = 0.10          # of the font size: kerning still inside one run
SPACE = (0.12, 0.55)  # of the font size: a word space joins two runs into one
NEAR = 0.40           # of the font size: runs this close form one label


class TextLayerError(RuntimeError):
    pass


@dataclass
class Char:
    text: str
    x: float          # origin on the baseline, SVG user units (PDF points, y down)
    y: float
    size: float
    family: str
    italic: bool
    bold: bool
    fill: str
    opacity: float
    angle: float      # degrees as SVG rotate() takes them: clockwise on screen
    advance: float
    box: tuple[float, float, float, float]  # left, top, right, bottom
    space_before: bool = False
    known: bool = True
    lead: str = ""    # " " when a word space joins this letter to the one before


@dataclass
class Run:
    chars: list[Char] = field(default_factory=list)

    @property
    def first(self) -> Char:
        return self.chars[0]

    def box(self):
        return (min(c.box[0] for c in self.chars), min(c.box[1] for c in self.chars),
                max(c.box[2] for c in self.chars), max(c.box[3] for c in self.chars))


def _family(font: str, text: str) -> str:
    name = font.lower()
    for pattern, family in FAMILIES:
        if re.search(pattern, name):
            return family
    if any(unicodedata.east_asian_width(ch) in "WF" for ch in text):
        return "SimSun"
    return "Times New Roman"


def _letter(code: int) -> tuple[str, bool, bool]:
    """(text, italic hint, known).  Maths alphanumerics and ligatures fold to
    plain letters; control, private-use and missing codes are unknown."""
    if code < 0x20 or code in (0xFFFE, 0xFFFF) or 0xE000 <= code <= 0xF8FF or 0xD800 <= code <= 0xDFFF:
        return "", False, False
    ch = chr(code)
    if 0x1D400 <= code <= 0x1D7FF or 0xFB00 <= code <= 0xFB06:
        italic = "ITALIC" in unicodedata.name(ch, "")
        return unicodedata.normalize("NFKC", ch), italic, True
    return ch, False, True


def read_chars(pdf: Path) -> list[Char]:
    """The printed letters of page 1, in content order (generated spaces and
    line breaks are folded into ``space_before``)."""
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    doc = pdfium.PdfDocument(str(pdf))
    try:
        page = doc[0]
        left, _bottom, _right, top = page.get_cropbox()
        textpage = page.get_textpage()
        chars: list[Char] = []
        space = False
        name = ctypes.create_string_buffer(512)
        flags = ctypes.c_int()
        x, y = ctypes.c_double(), ctypes.c_double()
        r, g, b, a = (ctypes.c_uint() for _ in range(4))
        loose, tight = raw.FS_RECTF(), [ctypes.c_double() for _ in range(4)]
        for i in range(raw.FPDFText_CountChars(textpage.raw)):
            code = raw.FPDFText_GetUnicode(textpage.raw, i)
            if raw.FPDFText_IsGenerated(textpage.raw, i) == 1:
                space = True
                continue
            text, italic_hint, known = _letter(code)
            if raw.FPDFText_HasUnicodeMapError(textpage.raw, i) == 1:
                known = False
            raw.FPDFText_GetFontInfo(textpage.raw, i, name, len(name), ctypes.byref(flags))
            font = name.value.decode("utf-8", "replace").split("+")[-1]
            raw.FPDFText_GetCharOrigin(textpage.raw, i, ctypes.byref(x), ctypes.byref(y))
            raw.FPDFText_GetLooseCharBox(textpage.raw, i, ctypes.byref(loose))
            raw.FPDFText_GetCharBox(textpage.raw, i, *(ctypes.byref(v) for v in tight))
            if not raw.FPDFText_GetFillColor(textpage.raw, i, ctypes.byref(r), ctypes.byref(g),
                                             ctypes.byref(b), ctypes.byref(a)):
                r.value = g.value = b.value = 0
                a.value = 255
            # pdfium measures the angle clockwise on the page, as SVG's y-down rotate() does
            radians = raw.FPDFText_GetCharAngle(textpage.raw, i)
            angle = round(math.degrees(radians), 3) % 360 if radians >= 0 else 0.0
            lower = font.lower()
            symbolic = any(s in lower for s in SYMBOLIC)
            italic = not symbolic and (italic_hint or "ital" in lower or "oblique" in lower
                                       or lower.startswith("cmmi") or bool(flags.value & FLAG_ITALIC))
            bold = any(s in lower for s in ("bold", "medi", "black", "heavy", "semibold")) or lower.startswith("cmbx")
            cos, sin = math.cos(math.radians(angle)), math.sin(math.radians(angle))
            width, height = loose.right - loose.left, loose.top - loose.bottom
            advance = abs(width) if abs(cos) >= abs(sin) else abs(height)
            l, rr, bb, tt = (v.value for v in tight)
            chars.append(Char(
                text=text, x=x.value - left, y=top - y.value,
                size=raw.FPDFText_GetFontSize(textpage.raw, i),
                family=_family(font, text), italic=italic, bold=bold,
                fill=f"#{r.value:02x}{g.value:02x}{b.value:02x}", opacity=a.value / 255,
                angle=angle, advance=advance,
                box=(min(l, rr) - left, top - max(bb, tt), max(l, rr) - left, top - min(bb, tt)),
                space_before=space, known=known and bool(text)))
            space = False
        textpage.close()
        page.close()
        return chars
    finally:
        doc.close()


def _same_style(a: Char, b: Char) -> bool:
    return (a.family, a.italic, a.bold, a.fill, a.opacity, a.angle) == (b.family, b.italic, b.bold, b.fill, b.opacity, b.angle) \
        and abs(a.size - b.size) <= 0.01 * max(a.size, b.size)


def _along(a: Char, b: Char) -> tuple[float, float]:
    """b's origin relative to a's, along a's baseline and across it."""
    t = math.radians(a.angle)
    dx, dy = b.x - a.x, b.y - a.y
    return dx * math.cos(t) + dy * math.sin(t), dy * math.cos(t) - dx * math.sin(t)


def runs(chars: list[Char]) -> list[Run]:
    out: list[Run] = []
    for c in chars:
        if not c.known:
            continue
        last = out[-1].chars[-1] if out else None
        if last is not None and _same_style(last, c):
            along, across = _along(last, c)
            gap = along - last.advance
            if abs(across) <= SAME_LINE * c.size:
                if abs(gap) <= TIGHT * c.size:
                    out[-1].chars.append(c)
                    continue
                if c.space_before and SPACE[0] * c.size <= gap <= SPACE[1] * c.size:
                    c.lead = " "
                    out[-1].chars.append(c)
                    continue
        out.append(Run([c]))
    return out


def labels(all_runs: list[Run]) -> list[list[Run]]:
    """Consecutive runs that touch (a symbol and its sub/superscript) form one label."""
    out: list[list[Run]] = []
    for run in all_runs:
        if out:
            prev = out[-1][-1]
            pl, pt, pr, pb = prev.box()
            l, t, r, b = run.box()
            reach = NEAR * max(prev.first.size, run.first.size)
            if prev.first.angle == run.first.angle and l <= pr + reach and r >= pl - reach \
                    and t <= pb + reach and b >= pt - reach:
                out[-1].append(run)
                continue
        out.append([run])
    return out


def _number(v: float) -> str:
    text = f"{v:.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def _text_element(run: Run) -> ET.Element:
    c = run.first
    attrs = {"x": _number(c.x), "y": _number(c.y), "font-family": c.family,
             "font-size": _number(c.size), "fill": c.fill}
    if c.italic:
        attrs["font-style"] = "italic"
    if c.bold:
        attrs["font-weight"] = "bold"
    if c.opacity < 0.999:
        attrs["fill-opacity"] = _number(c.opacity)
    if c.angle:
        attrs["transform"] = f"rotate({_number(c.angle)} {_number(c.x)} {_number(c.y)})"
    text = "".join(ch.lead + ch.text for ch in run.chars)
    if "  " in text:
        attrs["{http://www.w3.org/XML/1998/namespace}space"] = "preserve"
    element = ET.Element(f"{{{SVG_NS}}}text", attrs)
    element.text = text
    return element


def editable(svg: bytes, pdf: Path) -> bytes:
    """``svg``: pdftocairo's drawing of ``pdf`` (made with -noshrink, so its
    user units are the PDF's points).  Returns the same drawing with the
    outlined words replaced by text."""
    ET.register_namespace("", SVG_NS)
    ET.register_namespace("xlink", XLINK_NS)
    root = ET.fromstring(svg)
    parent = {child: node for node in root.iter() for child in node}
    defs = {node for d in root.iter(f"{{{SVG_NS}}}defs") for node in d.iter()}
    uses = [n for n in root.iter(f"{{{SVG_NS}}}use") if n not in defs and GLYPH.match(n.get(HREF, ""))]
    chars = read_chars(pdf)
    if len(chars) != len(uses):
        raise TextLayerError(f"文字层有 {len(chars)} 个字符，图形里有 {len(uses)} 个字形，无法逐字对应；请改用普通 SVG。")
    use_of = {id(c): u for c, u in zip(chars, uses)}

    def anchor(node):
        """Where a label goes: just before ``node``, or before its outermost
        ancestor that moves or clips it.  Text coordinates are absolute, and
        Cairo clips each outlined letter to its own box, which would cut a
        whole word down to its first letter."""
        chain, n = [], node
        while n in parent:
            chain.append(n)
            n = parent[n]
        outer = next((a for a in reversed(chain) if any(a.get(k) for k in ("transform", "clip-path", "mask", "filter"))), None)
        return outer if outer is not None else node

    emptied = set()
    for label in labels(runs(chars)):
        members = [use_of[id(ch)] for run in label for ch in run.chars]
        spot = anchor(members[0])
        holder = parent[spot]
        elements = [_text_element(run) for run in label]
        if len(elements) == 1:
            node = elements[0]
        else:
            node = ET.Element(f"{{{SVG_NS}}}g")
            node.extend(elements)
        holder.insert(list(holder).index(spot), node)
        parent[node] = holder
        for use in members:
            owner = parent[use]
            owner.remove(use)
            emptied.add(owner)
    _drop_empty(root, parent, emptied)
    _drop_unused_glyphs(root)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")


def _drop_empty(root, parent, emptied):
    for node in emptied:
        n = node
        while n is not root and n.tag == f"{{{SVG_NS}}}g" and len(n) == 0 and n in parent:
            up = parent[n]
            up.remove(n)
            n = up


def _drop_unused_glyphs(root):
    used = {n.get(HREF, "")[1:] for n in root.iter(f"{{{SVG_NS}}}use")}
    for defs in root.iter(f"{{{SVG_NS}}}defs"):
        for holder in list(defs.iter()):
            for child in list(holder):
                ident = child.get("id", "")
                if ident.startswith("glyph") and ident not in used:
                    holder.remove(child)
        for holder in list(defs):
            if holder.tag == f"{{{SVG_NS}}}g" and len(holder) == 0 and not holder.get("id"):
                defs.remove(holder)
    for node in list(root):
        if node.tag == f"{{{SVG_NS}}}defs" and len(node) == 0:
            root.remove(node)
