"""Look at a reference picture closely: colours, line widths, dash patterns and lettering sizes of single spots.

A model reads a figure's style off a picture well, but not its measures: 0.6 pt and 1 pt look alike, and
so do two dark blues.  It names the spots (a wire, an arrow, a letter), this module measures them and
gives printed points and #rrggbb for the fields of ``drawing_style``.  The picture is only looked at:
nothing of it is copied into a figure or a receipt except its file name and digest.

PNG and JPEG pictures and pages of a PDF are read with numpy and pdfium alone; Pillow is not needed.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import re
import struct
import zlib

import numpy as np

MAX_BYTES = 32 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_SPOTS = 24
DPI = 400                       # pages of a PDF are rendered at this
PT_PER_CM = 72.27 / 2.54
COLUMN_CM = 8.8                 # assumed printed width when nobody says one
INK = 24                        # difference from the ground that counts as drawn (0..255)
CAP_HEIGHT = .67                # height of a capital against the type size


class PictureError(ValueError):
    pass


@dataclass
class Picture:
    pixels: np.ndarray          # rows x columns x 3, uint8
    cm: float                   # printed centimetres per pixel
    name: str
    sha256: str
    assumed: bool               # the printed width was not stated


# ---- files --------------------------------------------------------------------------------------------
def open_picture(path: Path, *, page: int = 1, crop=None, width_cm: float | None = None) -> Picture:
    """A picture, or one page of a PDF; ``crop`` cuts the figure out of it, as fractions from the top left corner."""
    if not path.is_file():
        raise PictureError(f"找不到图片 {path.name}")
    if path.stat().st_size > MAX_BYTES:
        raise PictureError(f"{path.name} 超过 {MAX_BYTES // 1048576} MB")
    data = path.read_bytes()
    if width_cm is not None and (type(width_cm) not in (int, float) or not 1 <= width_cm <= 100):
        raise PictureError("width_cm 是这张图印在纸上的宽度，须为 1～100")
    cm = None
    if data[:5] == b"%PDF-":
        px, cm = _page(data, page, path.name)
    elif data[:8] == b"\x89PNG\r\n\x1a\n":
        px = _png(data, path.name)
    elif data[:2] == b"\xff\xd8":
        px = _jpeg(data, path.name)
    else:
        raise PictureError(f"{path.name} 不是 PNG、JPEG 或 PDF；请先另存为 PNG")
    if crop is not None:
        x0, y0, x1, y1 = _box(crop, "crop")
        h, w = px.shape[:2]
        px = px[int(y0 * h):max(int(y1 * h), int(y0 * h) + 1), int(x0 * w):max(int(x1 * w), int(x0 * w) + 1)]
    if min(px.shape[:2]) < 8:
        raise PictureError("图片或裁剪范围太小")
    assumed = width_cm is None and cm is None
    if width_cm is not None or cm is None:
        cm = (width_cm or COLUMN_CM) / px.shape[1]
    return Picture(px, cm, path.name, hashlib.sha256(data).hexdigest(), assumed)


def _box(raw, where: str) -> tuple[float, float, float, float]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 4 or not all(type(v) in (int, float) and 0 <= v <= 1 for v in raw) \
            or raw[0] >= raw[2] or raw[1] >= raw[3]:
        raise PictureError(f"{where} 写 [左, 上, 右, 下]，每个数是占全图的比例 0～1，从左上角量起")
    return tuple(float(v) for v in raw)


def _page(data: bytes, page: int, name: str) -> tuple[np.ndarray, float]:
    import pypdfium2 as pdfium
    try:
        doc = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise PictureError(f"{name} 打不开：{exc}") from None
    try:
        if type(page) is not int or not 1 <= page <= len(doc):
            raise PictureError(f"{name} 共 {len(doc)} 页，没有第 {page} 页")
        sheet = doc[page - 1]
        w, h = sheet.get_size()
        scale = min(DPI / 72, math.sqrt(MAX_PIXELS / max(w * h, 1)))
        px = sheet.render(scale=scale, rev_byteorder=True).to_numpy()[:, :, :3].copy()
        return px, w / 72 * 2.54 / px.shape[1]
    finally:
        doc.close()


def _pdf(objects: list[bytes]) -> bytes:
    out, at = b"%PDF-1.5\n", []
    for i, body in enumerate(objects, 1):
        at.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    table = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1) + b"".join(b"%010d 00000 n \n" % a for a in at)
    return out + b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objects) + 1, table)


def _through_pdf(stream: bytes, entries: bytes, w: int, h: int, decode):
    """An image stream as the only object of a page; pdfium takes the compression off."""
    import pypdfium2 as pdfium
    draw = b"q 1 0 0 1 0 0 cm /I Do Q"
    doc = pdfium.PdfDocument(_pdf([
        b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 1 1]/Contents 4 0 R/Resources<</XObject<</I 5 0 R>>>>>>",
        b"<</Length %d>>\nstream\n" % len(draw) + draw + b"\nendstream",
        b"<</Type/XObject/Subtype/Image/Width %d/Height %d" % (w, h) + entries
        + b"/Length %d>>\nstream\n" % len(stream) + stream + b"\nendstream"]))
    try:
        return decode(next(iter(doc[0].get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,)))))
    finally:
        doc.close()


def _size(w: int, h: int, name: str) -> None:
    if w < 1 or h < 1 or w * h > MAX_PIXELS:
        raise PictureError(f"{name} 有 {w}×{h} 像素，超出能读的范围（最多 {MAX_PIXELS // 1_000_000} 百万像素）")


def _png(data: bytes, name: str) -> np.ndarray:
    at, idat, palette, clear, head = 8, b"", None, b"", None
    while at + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[at:at + 8])
        body = data[at + 8:at + 8 + size]
        at += 12 + size
        if kind == b"IHDR":
            head = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = np.frombuffer(body, np.uint8).reshape(-1, 3)
        elif kind == b"tRNS":
            clear = body
        elif kind == b"IDAT":
            idat += body
        elif kind == b"IEND":
            break
    if head is None or not idat:
        raise PictureError(f"{name} 不是完整的 PNG")
    w, h, depth, kind, _, _, laced = head
    _size(w, h, name)
    if laced or kind not in (0, 2, 3, 4, 6) or depth == 16 and kind == 3:
        raise PictureError(f"{name} 是隔行扫描的 PNG，请重新另存一份")
    n = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[kind]
    space = {1: b"DeviceGray", 2: b"DeviceGray", 3: b"DeviceRGB", 4: b"DeviceCMYK"}[n]
    parms = b"/Filter/FlateDecode/DecodeParms<</Predictor 15/Colors %d/BitsPerComponent %d/Columns %d>>" % (n, depth, w)
    try:
        raw = _through_pdf(idat, b"/ColorSpace/" + space + b"/BitsPerComponent %d" % depth + parms, w, h,
                           lambda im: bytes(im.get_data(decode_simple=True)))
    except (StopIteration, RuntimeError) as exc:
        raise PictureError(f"{name} 读不出来：{exc}") from None
    stride = (w * n * depth + 7) // 8
    if len(raw) < stride * h:
        raise PictureError(f"{name} 的图像数据不完整")
    rows = np.frombuffer(raw[:stride * h], np.uint8).reshape(h, stride)
    if depth == 16:
        rows = rows[:, ::2]
    elif depth < 8:
        rows = np.unpackbits(rows, axis=1)[:, :w * depth].reshape(h, w, depth)
        rows = (rows * (1 << np.arange(depth - 1, -1, -1))).sum(axis=2).astype(np.uint8)
        if kind == 0:
            rows = (rows.astype(np.uint16) * 255 // ((1 << depth) - 1)).astype(np.uint8)
    px = rows.reshape(h, w, n).astype(np.uint8)
    alpha = None
    if kind == 3:
        if palette is None or int(px.max()) >= len(palette):
            raise PictureError(f"{name} 的调色板不完整")
        if clear:
            table = np.full(len(palette), 255, np.uint8)
            table[:min(len(clear), len(table))] = np.frombuffer(clear, np.uint8)[:len(table)]
            alpha = table[px[:, :, 0]]
        px = palette[px[:, :, 0]]
    elif kind in (4, 6):
        alpha, px = px[:, :, -1], px[:, :, :-1]
    if px.shape[2] == 1:
        px = np.repeat(px, 3, axis=2)
    if alpha is not None:                           # on white paper
        a = alpha[:, :, None].astype(np.float32) / 255
        px = (px * a + 255 * (1 - a) + .5).astype(np.uint8)
    return px.copy()


def _jpeg(data: bytes, name: str) -> np.ndarray:
    at, size = 2, None
    while at + 9 < len(data):
        if data[at] != 0xFF:
            at += 1
            continue
        mark = data[at + 1]
        if mark in (0xFF, 0x01) or 0xD0 <= mark <= 0xD8:
            at += 1 if mark == 0xFF else 2
            continue
        if 0xC0 <= mark <= 0xCF and mark not in (0xC4, 0xC8, 0xCC):
            h, w, n = struct.unpack(">HHB", data[at + 5:at + 10])
            size = (w, h, n)
            break
        at += 2 + struct.unpack(">H", data[at + 2:at + 4])[0]
    if size is None or size[2] not in (1, 3):
        raise PictureError(f"{name} 不是能读的 JPEG，请另存为 PNG")
    w, h, n = size
    _size(w, h, name)

    def decode(im):
        px = im.get_bitmap(render=False).to_numpy()
        px = px[:, :, None] if px.ndim == 2 else px
        return px[:, :, ::-1].copy() if px.shape[2] == 3 else np.repeat(px[:, :, :1], 3, axis=2) if px.shape[2] == 1 \
            else px[:, :, 2::-1].copy()
    try:
        return _through_pdf(data, b"/ColorSpace/" + (b"DeviceRGB" if n == 3 else b"DeviceGray")
                            + b"/BitsPerComponent 8/Filter/DCTDecode", w, h, decode)
    except (StopIteration, RuntimeError) as exc:
        raise PictureError(f"{name} 读不出来：{exc}") from None


def png_of(px: np.ndarray, longest: int = 1600) -> bytes:
    """A PNG to show, no longer than ``longest`` pixels: averaged when shrunk, repeated when enlarged."""
    side = max(px.shape[:2])
    if side > longest:
        k = math.ceil(side / longest)
        h, w = px.shape[0] // k * k, px.shape[1] // k * k
        px = px[:h, :w].reshape(h // k, k, w // k, k, 3).mean(axis=(1, 3)).astype(np.uint8)
    h, w = px.shape[:2]
    raw = np.concatenate([np.zeros((h, 1), np.uint8), px.reshape(h, w * 3)], axis=1).tobytes()
    chunk = lambda kind, body: struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


# ---- measuring ----------------------------------------------------------------------------------------
def _hex(color) -> str:
    return "#" + "".join(f"{int(round(min(max(float(v), 0), 255))):02x}" for v in color)


def _mode(px: np.ndarray) -> np.ndarray:
    """The most frequent colour of a list of pixels, averaged over its neighbourhood."""
    key = (px >> 4).astype(np.int32)
    key = key[:, 0] * 256 + key[:, 1] * 16 + key[:, 2]
    top = np.bincount(key, minlength=4096).argmax()
    middle = px[key == top].astype(np.float32).mean(axis=0)
    near = np.abs(px.astype(np.float32) - middle).max(axis=1) < 14
    return px[near].astype(np.float32).mean(axis=0)


def _deepest(color: np.ndarray, pool: np.ndarray, ground: np.ndarray) -> np.ndarray:
    """The ink itself: a hairline is hardly ever as dark as its ink, but its darkest pixels are nearly."""
    line = color - ground
    f = pool.astype(np.float32) - ground
    t = (f @ line) / max(float(line @ line), 1)
    same = np.abs(f - t[:, None] * line).max(axis=1) < 22
    if same.sum() < 4:
        return color
    top = np.quantile(t[same], .97)
    return color if top < 1.06 else pool[same & (t >= top * .97)].astype(np.float32).mean(axis=0)


def _inks(px: np.ndarray, ground: np.ndarray) -> list[np.ndarray]:
    """The colours drawn on the ground; soft edges, mixtures of a colour and the ground, are none of their own."""
    f = px.astype(np.float32)
    drawn = np.abs(f - ground).max(axis=2) > INK
    if not drawn.any():
        return []
    # the core of a stroke: hardly different from the pixel next to it, horizontally or vertically
    calm = np.zeros(drawn.shape, bool)
    for axis in (0, 1):
        step = np.abs(np.diff(f, axis=axis)).max(axis=2) < 18
        pad = [(0, 0), (0, 0)]
        pad[axis] = (1, 0)
        before = np.pad(step, pad)
        pad[axis] = (0, 1)
        calm |= before | np.pad(step, pad)
    pool = px[drawn & calm]
    if len(pool) < 12:
        pool = px[drawn]
    total, out = len(pool), []
    while len(out) < 6 and len(pool) > max(6, .02 * total):
        color = _deepest(_mode(pool), pool, ground)
        rest = pool.astype(np.float32)
        near = np.abs(rest - color).max(axis=1) < 30
        # mixtures of this colour with the ground
        line = color - ground
        t = ((rest - ground) @ line) / max(float(line @ line), 1)
        mixed = (np.abs(rest - ground - t[:, None] * line).max(axis=1) < 22) & (t > 0) & (t < 1.05)
        if near.sum() >= .02 * total:
            mixture = any(np.abs((color - ground) - s * (c - ground)).max() < 20 for c in out for s in np.linspace(.15, .92, 12))
            if not mixture or near.sum() > .15 * total:
                out.append(color)
        pool = pool[~(near | mixed)] if near.any() or mixed.any() else pool[:0]
    return out


def _runs(line: np.ndarray) -> list[tuple[int, int]]:
    edge = np.diff(np.concatenate([[0], line.astype(np.int8), [0]]))
    return list(zip(np.flatnonzero(edge == 1), np.flatnonzero(edge == -1)))


def _across(cover: np.ndarray) -> np.ndarray:
    """For every pixel the covered length of its run along the row."""
    out = np.zeros(cover.shape, np.float32)
    for i in range(cover.shape[0]):
        row = cover[i]
        for a, b in _runs(row > .12):
            out[i, a:b] = row[a:b].sum()
    return out


def _pattern(cover: np.ndarray, cm: float, wide: float) -> dict | None:
    """On and off lengths of the longest straight row, when they repeat."""
    drawn = cover > .5
    rows = drawn.sum(axis=1)
    i = int(rows.argmax())
    runs = _runs(drawn[max(i - 1, 0):i + 2].any(axis=0))
    if len(runs) < 4:
        return None
    on = np.array([b - a for a, b in runs[1:-1]], float)
    off = np.array([b[0] - a[1] for a, b in zip(runs, runs[1:])], float)
    if off.std() > .3 * off.mean() + 1.2 or runs[-1][1] - runs[0][0] < .5 * cover.shape[1]:
        return None
    pt = cm * PT_PER_CM
    two = on.std() > .3 * on.mean() + 1
    kind = "dashdot" if two else "dotted" if on.mean() < 1.8 * wide + .5 else "dashed"
    return {"kind": kind, "on_pt": round(float(on[on > on.mean()].mean() if two else np.median(on)) * pt, 2), "off_pt": round(float(np.median(off)) * pt, 2)}


def measure(picture: Picture, spots: list) -> list[dict]:
    """What stands in each spot: ground colour, inks, and for every ink a line's width or an area's fill."""
    if not isinstance(spots, list) or not 1 <= len(spots) <= MAX_SPOTS:
        raise PictureError(f"spots 写 1～{MAX_SPOTS} 处要量的地方：[{{\"name\": 名称, \"box\": [左, 上, 右, 下]}}]")
    pt = picture.cm * PT_PER_CM
    out = []
    for k, spot in enumerate(spots):
        if not isinstance(spot, dict) or set(spot) - {"name", "box"} or "box" not in spot:
            raise PictureError(f"spots[{k}] 写 {{\"name\", \"box\"}}")
        x0, y0, x1, y1 = _box(spot["box"], f"spots[{k}].box")
        h, w = picture.pixels.shape[:2]
        px = picture.pixels[int(y0 * h):math.ceil(y1 * h), int(x0 * w):math.ceil(x1 * w)]
        record = {"name": str(spot.get("name", k + 1))[:60]}
        if min(px.shape[:2]) < 3:
            out.append(record | {"note": "这一处不到 3 个像素，量不出来，把框放大"})
            continue
        ground = _mode(px.reshape(-1, 3))
        record["ground"] = _hex(ground)
        found = []
        for color in _inks(px, ground):
            line = color - ground
            f = px.astype(np.float32) - ground
            cover = np.clip((f @ line) / float(line @ line), 0, 1)
            cover[np.abs(f - cover[:, :, None] * line).max(axis=2) > 40] = 0
            cover[cover < .12] = 0
            solid = cover > .5
            if solid.sum() < 4:
                continue
            across, down = _across(cover), _across(cover.T).T
            thin = np.minimum(np.where(solid, across, np.inf), np.where(solid, down, np.inf))[solid]
            wide = float(np.median(thin))
            ys, xs = np.nonzero(solid)
            item = {"color": _hex(color), "share": round(float(solid.mean()), 3)}
            if wide > .3 * min(px.shape[:2]):
                item["area"] = True
            else:
                item["line_pt"] = round(wide * pt, 2)
                pattern = _pattern(cover, picture.cm, wide) or _pattern(cover.T, picture.cm, wide)
                if pattern:
                    item["dash"] = pattern
            tall = (ys.max() - ys.min() + 1) * pt
            item["height_pt"] = round(float(tall), 1)
            touches = ys.min() == 0 or ys.max() == px.shape[0] - 1
            if not touches and 3 < tall < 16 and "area" not in item:
                item["type_pt_if_capital"] = round(float(tall) / CAP_HEIGHT, 1)
            found.append(item)
        record["inks"] = found
        if not found:
            record["note"] = "这一处只有底色"
        out.append(record)
    return out


def look(path: Path, *, page: int = 1, crop=None, width_cm: float | None = None, spots=None) -> tuple[dict, bytes]:
    """(facts for the model, the picture as PNG)."""
    picture = open_picture(path, page=page, crop=crop, width_cm=width_cm)
    h, w = picture.pixels.shape[:2]
    facts = {"picture": {"file": picture.name, "sha256": picture.sha256, "pixels": [w, h],
                         "printed_cm": [round(w * picture.cm, 2), round(h * picture.cm, 2)],
                         "dots_per_inch": round(2.54 / picture.cm)}}
    notes = []
    if picture.assumed:
        notes.append(f"没有给出这张图印在纸上的宽度，按单栏 {COLUMN_CM} cm 折算磅值；双栏图请传 width_cm=18.1")
    if picture.cm * PT_PER_CM > .45:
        notes.append(f"图片每个像素合 {picture.cm * PT_PER_CM:.2f} pt，细线宽度只能量个大概")
    if spots:
        facts["measured"] = measure(picture, spots)
    if notes:
        facts["notes"] = notes
    return facts, png_of(picture.pixels)


def safe_source(text: str) -> str:
    """The stated source of a picture without anything that looks like a local path."""
    return re.sub(r"(?:[A-Za-z]:\\|/(?:home|Users|mnt|tmp)/)\S*", "（本机文件）", text)


__all__ = ["Picture", "PictureError", "look", "measure", "open_picture", "png_of", "safe_source"]
