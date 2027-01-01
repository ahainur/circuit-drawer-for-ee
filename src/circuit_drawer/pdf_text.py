"""Measure visible type at its final printed size, including math inside PDF forms."""
import ctypes
from math import hypot
import threading

from .profiles import CM_PER_IN

# PDFium calls, including object teardown, must be serialized across editor requests.
_PDF_LOCK = threading.Lock()
_CLIP_PIXELS_PER_EM = 8  # Resolve subscript ink when testing a clipped detail.


def _visible(document, page, obj, raw, font_size):
    if raw.FPDFClipPath_CountPaths(raw.FPDFPageObj_GetClipPath(obj)) <= 0:
        return True
    bitmap = raw.FPDFTextObj_GetRenderedBitmap(document, page, obj, max(1.0, _CLIP_PIXELS_PER_EM / font_size))
    if not bitmap:
        return None
    try:
        length = raw.FPDFBitmap_GetStride(bitmap) * raw.FPDFBitmap_GetHeight(bitmap)
        pixels = ctypes.string_at(raw.FPDFBitmap_GetBuffer(bitmap), length)
        return any(pixels[3::4])  # Alpha in the rendered BGRA text object.
    finally:
        raw.FPDFBitmap_Destroy(bitmap)


# Sub- and superscripts are judged against their own floor: 6 pt with 8 pt body text.
SCRIPT_RATIO = 0.75
# PDF sizes are PostScript points (1/72 in). TeX sets "8 pt" in TeX points (1/72.27 in),
# which measure 7.97 pt here; a size counts as reaching its floor in either unit.
TEX_PT = 72 / 72.27
SIGN_GLYPHS = frozenset("+-\u2212")   # plus, hyphen-minus, minus sign


def reaches(size, limit):
    """True when a measured PDF size is at least limit, read as TeX points."""
    return size >= limit * TEX_PT - 1e-3
# A script is at most this fraction of a nearby glyph's size and sits off its baseline.
SCRIPT_SIZE = 0.9
SCRIPT_SHIFT = (0.1, 0.9)  # baseline offset, in sizes of the larger glyph
SCRIPT_REACH = (-0.5, 2.0)  # position along the larger glyph's text direction, in its sizes


class _Glyph:
    __slots__ = ("char", "size", "x", "y", "along", "up", "obj", "font_size")

    def __init__(self, char, size, x, y, matrix, obj, font_size):
        self.char, self.size, self.x, self.y, self.obj, self.font_size = char, size, x, y, obj, font_size
        a, b, c, d = matrix.a, matrix.b, matrix.c, matrix.d
        self.along = (a / (hypot(a, b) or 1), b / (hypot(a, b) or 1))
        self.up = (c / (hypot(c, d) or 1), d / (hypot(c, d) or 1))

    def offset(self, other):
        """(along, across) position of other relative to this glyph's origin and baseline."""
        dx, dy = other.x - self.x, other.y - self.y
        return dx * self.along[0] + dy * self.along[1], dx * self.up[0] + dy * self.up[1]


def _scripts(glyphs):
    """Indexes of glyphs typeset as sub- or superscripts.

    A glyph is a script when it is clearly smaller than a glyph just before it on
    the line and its baseline is raised or lowered; the rest of the same run
    (same size and baseline, letter by letter) follows it."""
    if not glyphs:
        return set()
    cell = 2 * max(g.size for g in glyphs)
    grid = {}
    for i, g in enumerate(glyphs):
        grid.setdefault((int(g.x // cell), int(g.y // cell)), []).append(i)

    def near(g):
        cx, cy = int(g.x // cell), int(g.y // cell)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                yield from grid.get((cx + dx, cy + dy), ())

    found = set()
    for i, g in enumerate(glyphs):
        for j in near(g):
            h = glyphs[j]
            if g.size > SCRIPT_SIZE * h.size:
                continue
            along, across = h.offset(g)
            if SCRIPT_REACH[0] * h.size <= along <= SCRIPT_REACH[1] * h.size and \
               SCRIPT_SHIFT[0] * h.size <= abs(across) <= SCRIPT_SHIFT[1] * h.size:
                found.add(i)
                break
    queue = list(found)
    while queue:
        h = glyphs[queue.pop()]
        for j in near(h):
            g = glyphs[j]
            if j in found or abs(g.size - h.size) > 0.02 * h.size:
                continue
            along, across = h.offset(g)
            if abs(across) <= 0.05 * h.size and abs(along) <= 1.2 * h.size:
                found.add(j)
                queue.append(j)
    return found


def script_limit(limit):
    return round(limit * SCRIPT_RATIO, 2)


def shortfall(row):
    """Scale factor the type needs so body text and scripts both reach their floors (1 = enough)."""
    need = row["limit_pt"] * TEX_PT / row["measured_pt"]
    if row.get("script_pt"):
        need = max(need, row["script_limit_pt"] * TEX_PT / row["script_pt"])
    return need


def pdf_font_check(path, limit):
    """Smallest visible body glyph and smallest sub/superscript at printed size.

    Body text must reach limit; scripts must reach SCRIPT_RATIO of it (6 pt for 8 pt),
    so a figure is never enlarged only because its subscripts are smaller by design."""
    floor = script_limit(limit)
    row = {"label": "缩放后最小字号", "target": f"≥ {limit:g} pt / ≥ {floor:g} pt", "status": "unknown",
           "value": "待核对"}
    try:
        import pypdfium2 as pdfium
        from pypdfium2 import raw
    except (ImportError, OSError):
        return row
    best = {"body": None, "script": None}  # (size, page, char)
    height = 0.0
    try:
        with _PDF_LOCK, pdfium.PdfDocument(path) as document:
            for page_number, page in enumerate(document, 1):
                height = max(height, page.get_height() * CM_PER_IN / 72)
                left, bottom, right, top = page.get_bbox()
                text = page.get_textpage()
                matrix = raw.FS_MATRIX()
                x, y = ctypes.c_double(), ctypes.c_double()
                glyphs = []
                for index in range(text.count_chars()):
                    char = chr(raw.FPDFText_GetUnicode(text, index))
                    if char.isspace():
                        continue
                    obj = raw.FPDFText_GetTextObject(text, index)
                    if not obj or raw.FPDFTextObj_GetTextRenderMode(obj) in (
                        raw.FPDF_TEXTRENDERMODE_INVISIBLE, raw.FPDF_TEXTRENDERMODE_CLIP
                    ):
                        continue
                    if not raw.FPDFText_GetMatrix(text, index, matrix):
                        return row
                    font_size = abs(raw.FPDFText_GetFontSize(text, index))
                    # The vertical em includes rotation and enclosing Form XObject scales.
                    size = font_size * hypot(matrix.c, matrix.d)
                    if size <= 0:
                        continue
                    x0, y0, x1, y1 = text.get_charbox(index)
                    if x1 <= left or y1 <= bottom or x0 >= right or y0 >= top:
                        continue
                    if not raw.FPDFText_GetCharOrigin(text, index, ctypes.byref(x), ctypes.byref(y)):
                        x.value, y.value = (x0 + x1) / 2, y0
                    glyphs.append(_Glyph(char if char.isprintable() else "", size, x.value, y.value,
                                         matrix, obj, font_size))
                # Sum-junction signs are set small on purpose, like scripts: held to the script floor.
                scripts = _scripts(glyphs) | {i for i, g in enumerate(glyphs) if g.char in SIGN_GLYPHS}
                for kind, members in (("body", [g for i, g in enumerate(glyphs) if i not in scripts]),
                                      ("script", [glyphs[i] for i in scripts])):
                    for g in sorted(members, key=lambda g: g.size):
                        if best[kind] is not None and g.size >= best[kind][0]:
                            break
                        visible = _visible(document, page, g.obj, raw, g.font_size)
                        if visible is None:
                            return row
                        if visible:
                            best[kind] = (g.size, page_number, g.char)
                            break
                page.close()
    except (OSError, pdfium.PdfiumError):
        return row
    body, script = best["body"], best["script"]
    if body is None and script is not None:
        # Only scripts were measured (for example a lone subscript run): hold them to the body floor.
        body, script = script, None
    if body is not None:
        ok = reaches(body[0], limit) and (script is None or reaches(script[0], floor))
        row.update(status="pass" if ok else "warn", measured_pt=body[0], page=body[1], glyph=body[2],
                   height_cm=height, limit_pt=limit,
                   # shown in TeX points, the unit of every font_pt setting
                   value=f"{body[0] / TEX_PT:.2f} pt" + (f" / {script[0] / TEX_PT:.2f} pt" if script else ""))
        if script is not None:
            row.update(script_pt=script[0], script_page=script[1], script_glyph=script[2], script_limit_pt=floor)
    return row
    smallest = float("inf")
    height = 0.0
    try:
        with _PDF_LOCK, pdfium.PdfDocument(path) as document:
            for page_number, page in enumerate(document, 1):
                height = max(height, page.get_height() * CM_PER_IN / 72)
                left, bottom, right, top = page.get_bbox()
                text = page.get_textpage()
                matrix = raw.FS_MATRIX()
                for index in range(text.count_chars()):
                    char = chr(raw.FPDFText_GetUnicode(text, index))
                    if char.isspace():
                        continue
                    obj = raw.FPDFText_GetTextObject(text, index)
                    if not obj or raw.FPDFTextObj_GetTextRenderMode(obj) in (
                        raw.FPDF_TEXTRENDERMODE_INVISIBLE, raw.FPDF_TEXTRENDERMODE_CLIP
                    ):
                        continue
                    if not raw.FPDFText_GetMatrix(text, index, matrix):
                        return row
                    font_size = abs(raw.FPDFText_GetFontSize(text, index))
                    # The vertical em includes rotation and enclosing Form XObject scales.
                    size = font_size * hypot(matrix.c, matrix.d)
                    if 0 < size < smallest:
                        x0, y0, x1, y1 = text.get_charbox(index)
                        if x1 <= left or y1 <= bottom or x0 >= right or y0 >= top:
                            continue
                        visible = _visible(document, page, obj, raw, font_size)
                        if visible is None:
                            return row
                        if visible:
                            smallest, sample = size, (page_number, char if char.isprintable() else "")
                page.close()
    except (OSError, pdfium.PdfiumError):
        return row
    if smallest != float("inf"):
        row.update(status="pass" if smallest >= limit else "warn", value=f"{smallest:.2f} pt",
                   measured_pt=smallest, page=sample[0], glyph=sample[1], height_cm=height)
    return row
