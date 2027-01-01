"""Phase 2 of the artwork tools: small hardware pictures inside waveform figures.

A picture becomes a ``waveform.insets`` entry of kind ``image``, the waveform editor's own
format, anchored to one channel's axis by ``at`` (fractions of the free travel) and
``width_cm``.  Where it may go is computed from what that axis really draws at the printed
width: every sampled trace of the row, its notes, the other insets with their probe leaders
and the time ticks.  The search uses the same ``paper()`` / ``insets.objects()`` geometry as
``wave_tex``, so the box that is checked is the box that is printed.

Only ``waveform.insets`` changes.  The first picture of a figure without a plot style also
writes an explicit ``waveform.plot_style`` that keeps the present look (white plot, journal
fonts, the same row height): without it the renderer would switch to the tinted default with
4.8 cm rows the moment an inset appears.
"""
from __future__ import annotations

from copy import deepcopy
import json
import math
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any

import numpy as np

from . import figure_images
from . import waveform_insets as insets
from .artwork_polish import ArtworkGuardError, TruthLockError, _check_mono, _verified_asset, _write_json, read_provenance

# A picture keeps this much clear paper (printed cm) to any trace, note, tick or other inset.
CLEAR_CM = 0.08
# Suggested slots also stay this far inside the axis frame.
EDGE_CM = 0.06
CELL_CM = 0.025                     # raster pitch of the free-space search
LEVELS_CM = (CLEAR_CM, 0.2, 0.4)    # clearance levels a slot is graded by
WIDTH_STEP_CM = 0.1
DEFAULT_MIN_W, DEFAULT_MAX_W = 1.0, 2.6
MIN_INSET_CM = .35  # lower bound of the waveform image width control
BOX_EPS_CM = .001  # printed box precision; at_for rounds the available travel to four decimals
MAX_TRIES = 60                      # exact checks per width and clearance level (the raster is conservative)
CROSSING_COST = 1e3                 # ranks a slot over a time boundary after all others
PREFER = ("auto", "upper-right", "upper-left", "lower-right", "lower-left")
INSET_ID = re.compile(r"[A-Za-z][\w-]{0,63}")
PROFILES = ("ieee-single", "ieee-double")
OPTIONAL_LOOK = ("border", "background", "shadow")


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def load(doc_path: Path, raw: bytes | None = None) -> tuple[dict[str, Any], Any, Any]:
    """The table, its Layout and the CSV data; the waveform settings must already be valid.

    ``raw`` is the file as already read, so a later guarded write compares with what was checked.
    """
    from .layout import Layout
    from .waveforms import WaveStore, validate_settings
    doc_path = Path(doc_path)
    if raw is None:
        if not doc_path.is_file():
            raise ArtworkGuardError(f"目标图纸文件不存在：{doc_path}")
        raw = doc_path.read_bytes()
    try:
        table = json.loads(raw)
    except ValueError as exc:
        raise ArtworkGuardError(f"图纸不是有效的 JSON：{exc}") from None
    if not isinstance(table, dict):
        raise ArtworkGuardError("图纸需要是 JSON 对象。")
    if not isinstance(table.get("waveform"), dict):
        raise ArtworkGuardError("这张图纸没有波形图（waveform）；先在主程序里载入 CSV、选好通道和时间范围。")
    lay = Layout.from_dict(table)
    try:
        data = WaveStore(doc_path).read(lay.extra["waveform"])
        validate_settings(lay, lay.extra["waveform"], data)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise ArtworkGuardError(f"波形设置读不通：{exc}") from None
    return table, lay, data


def profiles_for(table: dict[str, Any], cfg: dict[str, Any], profile_name: str | None) -> tuple[list[str], list[str]]:
    """Widths the picture must be clean at (hard) and widths only reported (soft)."""
    from .profiles import get_profile
    try:
        main = get_profile(profile_name or table.get("profile") or "ieee-single").name
    except KeyError as exc:
        raise ArtworkGuardError(str(exc)) from None
    hard = [main]
    if cfg.get("arrange") == "side" and "ieee-single" not in hard:
        hard.append("ieee-single")      # the side-by-side export draws the chart one column wide
    return hard, [p for p in PROFILES if p not in hard]


def prepared(cfg: dict[str, Any], row_cm: float | None = None) -> tuple[dict[str, Any], list[str]]:
    """Settings with an explicit plot style, and what that changes in the printed look."""
    from .waveforms import ROW_CM
    cfg = deepcopy(cfg)
    changes = []
    if "plot_style" not in cfg:
        cfg["plot_style"] = {**insets.DEFAULT_STYLE, "tint": 0, "row_cm": ROW_CM, "font": "journal"}
        changes.append(f"第一次放插图：写入 plot_style（白底、journal 字体、行高 {ROW_CM:g} cm），曲线、坐标和字体不变。")
        unbound = [i for i in range(0, len(cfg["intervals"]), 2) if cfg["intervals"][i] is None]
        if cfg.get("slice_style", "shade") == "shade" and unbound:
            changes.append("带插图的波形图不给未绑定模态的区间画灰底，这些区间的灰底会去掉。")
    if row_cm is not None:
        if type(row_cm) not in (int, float) or not math.isfinite(row_cm) or not ROW_CM <= row_cm <= 12:
            raise ArtworkGuardError(f"row_cm 需在 {ROW_CM:g}～12 cm 之间。")
        old = cfg["plot_style"].get("row_cm", insets.DEFAULT_STYLE["row_cm"])
        if row_cm != old:
            cfg["plot_style"]["row_cm"] = float(row_cm)
            changes.append(f"每个子图行高 {old:g} → {row_cm:g} cm（整张图随之变高，曲线按新行高重画）。")
    return cfg, changes


# ---------------------------------------------------------------------------
# Geometry of what is drawn in each axis
# ---------------------------------------------------------------------------

def _anchored(ax: float, ay: float, w: float, h: float, anchor: str) -> tuple[float, float, float, float]:
    fx = {"west": 0, "south west": 0, "east": 1}.get(anchor, .5)
    fy = {"south": 0, "south west": 0, "north": 1}.get(anchor, .5)
    return ax - fx * w, ay - fy * h, ax - fx * w + w, ay - fy * h + h


def _note_shapes(note: dict[str, Any], X, Y, font_pt: float) -> tuple[list, list]:
    """Segments and boxes of one note, as _notes_tex draws it (text boxes slightly generous)."""
    from .geometry import text_size
    from .waveforms import (DIMENSION_CAP_CM, DIMENSION_LABEL_OFFSET, DIMENSION_TAIL_CM, DOT_CM,
                            DOT_LABEL_OFFSET, PT_CM, _note_text, note_anchor)
    segments, boxes = [], []
    dx, dy = note.get("offset", [0, 0])
    if note["kind"] in ("arrow", "dimension"):
        (ta, va), (tb, vb) = note["from"], note["to"]
        a, b = (X(ta), Y(va)), (X(tb), Y(vb))
        at, anchor = a, note_anchor(b[0] - a[0], b[1] - a[1])
        segments.append((a, b))
        if note["kind"] == "dimension":
            at, anchor = ((a[0] + b[0]) / 2, a[1]), "south"
            if "offset" not in note:
                dx, dy = DIMENSION_LABEL_OFFSET
            segments += [((p[0], p[1] - DIMENSION_CAP_CM), (p[0], p[1] + DIMENSION_CAP_CM)) for p in (a, b)]
            if abs(b[0] - a[0]) < DIMENSION_TAIL_CM:
                low, high = sorted((a, b))
                segments += [((low[0] - DIMENSION_TAIL_CM, low[1]), low), (high, (high[0] + DIMENSION_TAIL_CM, high[1]))]
    else:
        at, anchor = (X(note["at"][0]), Y(note["at"][1])), "center"
        if note["kind"] == "dot":
            r = note.get("radius_cm", DOT_CM)
            boxes.append((at[0] - r, at[1] - r, at[0] + r, at[1] + r))
            anchor = "south west"
            if "offset" not in note:
                dx, dy = DOT_LABEL_OFFSET
    text = note.get("text", "").strip()
    if text:
        w, h = text_size(_note_text(text), note.get("font_pt", font_pt))
        boxes.append(_anchored(at[0] + dx, at[1] + dy, w * 1.1 + 2 * PT_CM, h * 1.1 + 2 * PT_CM, anchor))
    return segments, boxes


def axes(data, cfg: dict[str, Any], names: list, profile: str) -> dict[str, Any]:
    """Every axis row at one printed width, with what is drawn inside it (row-local cm, y up)."""
    from .waveforms import UNITS, axis_groups, nice_ticks, paper, plot_channels
    plotted = plot_channels(data, cfg)
    sizes = paper(cfg, profile, "standalone", names, channels=plotted)
    groups = axis_groups(plotted)
    channels = [c for g in groups for c in g]
    objects = insets.objects(data, cfg, sizes, channels)
    width, height = sizes["width_cm"], sizes["row_cm"]
    left, right = cfg["window"]
    factor = UNITS[cfg["display_unit"]]
    origin = left if cfg.get("relative_time", False) else 0
    X = lambda t: (t - left) / (right - left) * width
    ticks = [X(t * factor + origin) for t in nice_ticks((left - origin) / factor, (right - origin) / factor, 5)]
    notes = [n for n in cfg.get("notes", [])
             if all(left <= p[0] <= right for p in (n.get("at"), n.get("from"), n.get("to")) if p)]
    rows = []
    for row_paper, group in zip(sizes["rows"], groups):
        lo, hi = group[0]["axis"]["range"]
        Y = lambda v, lo=lo, hi=hi: (v - lo) / (hi - lo) * height
        segments, boxes = [], []          # (what, owner, a, b) and (what, owner, box)
        for channel in group:
            what = f"曲线 {channel.get('label') or channel['column']}"
            pts = [(X(t), Y(v)) for t, v in channel["points"]]
            segments += [(what, None, a, b) for a, b in zip(pts, pts[1:])]
        segments += [("时间轴刻度", None, (tx, 0.0), (tx, .06)) for tx in ticks]
        for note in notes:
            if note.get("channel") not in row_paper["columns"]:
                continue
            what = f"注释 {note.get('text', '').strip() or note['kind']}"
            segs, bxs = _note_shapes(note, X, Y, sizes["font_pt"])
            segments += [(what, None, a, b) for a, b in segs]
            boxes += [(what, None, b) for b in bxs]
        for obj in objects:
            if obj["channel"] not in row_paper["columns"]:
                continue
            box = inset_box(obj, height)
            boxes.append((f"插图 {obj['id']}", obj["id"], box))
            if "probe" in obj:
                t, value = obj["probe"]
                px, py = X(t), Y(value)
                tx, ty = max(box[0], min(box[2], px)), max(box[1], min(box[3], py))
                segments.append((f"测点引线 {obj['id']}", obj["id"], (px, py), (tx, ty)))
                boxes.append((f"测点 {obj['id']}", obj["id"], (px - .045, py - .045, px + .045, py + .045)))
        marks = cfg["boundaries"]
        rows.append({"columns": list(row_paper["columns"]), "title": row_paper["title"],
                     "segments": segments, "boxes": boxes,
                     "boundaries": [(f"t{i} 分界线", X(t)) for i, t in enumerate(marks) if 0 < i < len(marks) - 1]})
    return {"profile": sizes["profile"], "width": width, "height": height, "rows": rows, "objects": objects,
            "sizes": sizes, "channels": channels, "data": data, "cfg": cfg,
            "total_cm": [sizes["total_width_cm"], sizes["total_height_cm"]]}


def inset_box(obj: dict[str, Any], height: float) -> tuple[float, float, float, float]:
    """An inset object's box in row-local cm, y up (objects() measures y down from the row top)."""
    top = height - obj["y"]
    return obj["x"], top - obj["h"], obj["x"] + obj["w"], top


def row_of(geo: dict[str, Any], channel: str) -> dict[str, Any]:
    row = next((r for r in geo["rows"] if channel in r["columns"]), None)
    if row is None:
        shown = ", ".join(c for r in geo["rows"] for c in r["columns"])
        raise ArtworkGuardError(f"通道 {channel!r} 不在波形图里；可选：{shown}")
    return row


def object_of(geo: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """Exactly what insets.objects() makes of ``item`` at this width."""
    found = insets.objects(geo["data"], {**geo["cfg"], "insets": [item]}, geo["sizes"], geo["channels"])
    if not found:
        raise ArtworkGuardError(f"通道 {item.get('channel')!r} 不在波形图里。")
    return found[0]


def _seg_hits(a, b, r) -> bool:
    """Liang-Barsky: does segment a-b touch rectangle r = (x0, y0, x1, y1)?"""
    x0, y0, x1, y1 = r
    dx, dy = b[0] - a[0], b[1] - a[1]
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, a[0] - x0), (dx, x1 - a[0]), (-dy, a[1] - y0), (dy, y1 - a[1])):
        if p == 0:
            if q < 0:
                return False
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return False
    return True


def _grow(box, by: float):
    return box[0] - by, box[1] - by, box[2] + by, box[3] + by


def conflicts(row: dict[str, Any], box, owner: str | None) -> tuple[list[str], list[str]]:
    """What a box at ``box`` would cover (errors) and which time boundaries it crosses (warnings)."""
    wide = _grow(box, CLEAR_CM)
    hits = []
    if "_bounds" not in row:          # segment bounding boxes, for a quick reject of far segments
        ends = np.array([(a[0], a[1], b[0], b[1]) for _, _, a, b in row["segments"]] or [(0, 0, 0, 0)], dtype=float)
        row["_bounds"] = (np.minimum(ends[:, 0], ends[:, 2]), np.minimum(ends[:, 1], ends[:, 3]),
                          np.maximum(ends[:, 0], ends[:, 2]), np.maximum(ends[:, 1], ends[:, 3]))
    lx, ly, hx, hy = row["_bounds"]
    near = np.nonzero((hx >= wide[0]) & (lx <= wide[2]) & (hy >= wide[1]) & (ly <= wide[3]))[0]
    for k in near[:len(row["segments"])]:
        what, who, a, b = row["segments"][k]
        if (owner is None or who != owner) and what not in hits and _seg_hits(a, b, wide):
            hits.append(what)
    for what, who, other in row["boxes"]:
        if (owner is None or who != owner) and what not in hits and not (other[2] <= wide[0] or wide[2] <= other[0]
                                                      or other[3] <= wide[1] or wide[3] <= other[1]):
            hits.append(what)
    crosses = [what for what, x in row["boundaries"] if box[0] < x < box[2]]
    return hits, crosses


def all_conflicts(geo: dict[str, Any]) -> set[tuple[str, str]]:
    """(inset id, covered thing) for every inset now in the figure."""
    pairs = set()
    for obj in geo["objects"]:
        row = row_of(geo, obj["channel"])
        hits, _ = conflicts(row, inset_box(obj, geo["height"]), obj["id"])
        pairs.update((obj["id"], what) for what in hits)
    return pairs


# ---------------------------------------------------------------------------
# Free-space search
# ---------------------------------------------------------------------------

def _occupancy(row: dict[str, Any], width: float, height: float, owner: str | None) -> np.ndarray:
    nx, ny = max(1, math.ceil(width / CELL_CM)), max(1, math.ceil(height / CELL_CM))
    occ = np.zeros((ny, nx), dtype=bool)
    segs = [(a, b) for _, who, a, b in row["segments"] if owner is None or who != owner]
    if segs:
        a = np.array([s[0] for s in segs], dtype=float)
        b = np.array([s[1] for s in segs], dtype=float)
        counts = np.maximum(2, np.ceil(np.hypot(*(b - a).T) / (CELL_CM / 2)).astype(int) + 1)
        index = np.repeat(np.arange(len(segs)), counts)
        start = np.repeat(np.cumsum(counts) - counts, counts)
        t = (np.arange(index.size) - start) / np.repeat(counts - 1, counts)
        pts = a[index] + (b - a)[index] * t[:, None]
        ix, iy = np.floor(pts[:, 0] / CELL_CM).astype(int), np.floor(pts[:, 1] / CELL_CM).astype(int)
        keep = (ix >= 0) & (ix < nx) & (iy >= 0) & (iy < ny)
        occ[iy[keep], ix[keep]] = True
    for _, who, box in row["boxes"]:
        if owner is not None and who == owner:
            continue
        x0, y0 = max(0, math.floor(box[0] / CELL_CM)), max(0, math.floor(box[1] / CELL_CM))
        x1, y1 = min(nx, math.ceil(box[2] / CELL_CM)), min(ny, math.ceil(box[3] / CELL_CM))
        if x0 < x1 and y0 < y1:
            occ[y0:y1, x0:x1] = True
    return occ


def _table(grid: np.ndarray) -> np.ndarray:
    s = np.zeros((grid.shape[0] + 1, grid.shape[1] + 1), dtype=np.int64)
    s[1:, 1:] = grid.astype(np.int64).cumsum(0).cumsum(1)
    return s


def _dilate(occ: np.ndarray, k: int) -> np.ndarray:
    s = _table(occ)
    ny, nx = occ.shape
    y0 = np.clip(np.arange(ny) - k, 0, ny)
    y1 = np.clip(np.arange(ny) + k + 1, 0, ny)
    x0 = np.clip(np.arange(nx) - k, 0, nx)
    x1 = np.clip(np.arange(nx) + k + 1, 0, nx)
    total = s[y1][:, x1] - s[y0][:, x1] - s[y1][:, x0] + s[y0][:, x0]
    return total > 0


def _levels(occ: np.ndarray) -> list[np.ndarray]:
    # One extra cell absorbs rasterisation: a slot free here passes the exact check.
    return [_table(_dilate(occ, math.ceil(level / CELL_CM) + 1)) for level in LEVELS_CM]


def _free(level_table: np.ndarray, bw: int, bh: int, edge: int) -> np.ndarray:
    """free[iy, jx]: the bw x bh cell box with its lower-left cell at (edge+jx, edge+iy) is empty."""
    ny, nx = level_table.shape[0] - 1, level_table.shape[1] - 1
    my, mx = ny - 2 * edge - bh + 1, nx - 2 * edge - bw + 1
    if my <= 0 or mx <= 0:
        return np.zeros((0, 0), dtype=bool)
    ys, xs = edge + np.arange(my), edge + np.arange(mx)
    s = level_table
    total = s[ys + bh][:, xs + bw] - s[ys][:, xs + bw] - s[ys + bh][:, xs] + s[ys][:, xs]
    return total == 0


def _corner_cost(x0, y0, w, h, width, height, prefer: str) -> float:
    right, upper = {"upper-right": (1, 1), "upper-left": (0, 1), "lower-right": (1, 0), "lower-left": (0, 0),
                    "auto": (1, 1)}[prefer]
    cx = (width - (x0 + w)) if right else x0
    cy = (height - (y0 + h)) if upper else y0
    return cx * cx + cy * cy


def at_for(box, w: float, h: float, width: float, height: float) -> list[float]:
    """``at`` (fractions of the free travel from the upper left) that puts the w x h box at ``box``."""
    u = box[0] / (width - w) if width - w > 1e-9 else 0.0
    v = (height - box[1] - h) / (height - h) if height - h > 1e-9 else 0.0
    return [round(min(1.0, max(0.0, u)), 4), round(min(1.0, max(0.0, v)), 4)]


def picture_item(ident: str, channel: str, at: list[float], width_cm: float, asset: dict[str, Any],
                 label: str | None = None, look: dict[str, Any] | None = None) -> dict[str, Any]:
    item = {"kind": "image", "id": ident, "channel": channel, "at": [float(at[0]), float(at[1])],
            "width_cm": round(float(width_cm), 3), "source": asset["source"], "mono_source": asset["mono_source"],
            "size": [int(asset["pixel_size"][0]), int(asset["pixel_size"][1])], "border": False,
            "background": "transparent"}
    if label:
        item["label"] = label
    for key, value in (look or {}).items():
        if key not in OPTIONAL_LOOK:
            raise ArtworkGuardError(f"插图外观只接受 {', '.join(OPTIONAL_LOOK)}。")
        item[key] = value
    return item


def search(geo: dict[str, Any], asset: dict[str, Any], *, channel: str | None = None,
           min_width_cm: float = DEFAULT_MIN_W, max_width_cm: float = DEFAULT_MAX_W, label: str | None = None,
           prefer: str = "auto", owner: str | None = None, others: list[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    """The best free slot of each axis row (or of ``channel``'s row), best first.

    ``others`` are the same figure at the other hard widths: a slot must be clean there too.
    """
    if prefer not in PREFER:
        raise ArtworkGuardError(f"prefer 只能是 {', '.join(PREFER)}。")
    for name, value in (("min_width_cm", min_width_cm), ("max_width_cm", max_width_cm)):
        if type(value) not in (int, float) or not math.isfinite(value) or not MIN_INSET_CM <= value <= 18:
            raise ArtworkGuardError(f"{name} 需在 0.35～18 cm 之间。")
    if min_width_cm > max_width_cm:
        raise ArtworkGuardError("min_width_cm 不能大于 max_width_cm。")
    width, height = geo["width"], geo["height"]
    rows = [row_of(geo, channel)] if channel else geo["rows"]
    edge = math.ceil(EDGE_CM / CELL_CM)
    widths = []
    w = float(max_width_cm)
    while w >= min_width_cm - 1e-9:
        widths.append(round(w, 3))
        w -= WIDTH_STEP_CM
    slots = []
    for row in rows:
        levels = _levels(_occupancy(row, width, height, owner))
        best = None
        for width_cm in widths:
            found = _best_at_width(geo, row, levels, asset, width_cm, label, prefer, owner, others, edge)
            if found is None:
                continue
            # Comfortable clearance first, then off the dashed time boundaries, then size.
            key = (min(found[0], 1), not found[1]["crosses"], width_cm, found[0])
            if best is None or key > best[0]:
                best = (key, found[1])
            if key[:2] == (1, True):
                break      # widest clean width at a comfortable clearance: no smaller width can beat it
        if best is not None:
            slots.append(best)
    slots.sort(key=lambda s: s[0], reverse=True)
    return [s[1] for s in slots]


def _best_at_width(geo, row, levels, asset, width_cm, label, prefer, owner, others, edge):
    """(clearance rank, slot) of the best clean box of this width in this row, or None."""
    width, height = geo["width"], geo["height"]
    probe = object_of(geo, picture_item("probe", row["columns"][0], [0, 0], width_cm, asset, label))
    w, h = probe["w"], probe["h"]
    if w < width_cm - 1e-6:
        return None        # the row height caps this width; a smaller width gives the same box
    bw, bh = math.ceil(w / CELL_CM), math.ceil(h / CELL_CM)
    for rank in range(len(LEVELS_CM) - 1, -1, -1):
        free = _free(levels[rank], bw, bh, edge)
        if not free.any():
            continue
        iy, jx = np.nonzero(free)
        xs, ys = (edge + jx) * CELL_CM, (edge + iy) * CELL_CM
        marks = np.array([x for _, x in row["boundaries"]] or [-1.0])
        crossing = ((marks[None, :] > xs[:, None]) & (marks[None, :] < xs[:, None] + w)).sum(1)
        # A picture over a dashed time boundary is allowed but ranked after every clean spot.
        cost = [_corner_cost(x, y, w, h, width, height, prefer) for x, y in zip(xs, ys)] + CROSSING_COST * crossing
        order = np.argsort(cost, kind="stable")
        for k in order[:MAX_TRIES]:
            box = (float(xs[k]), float(ys[k]), float(xs[k]) + w, float(ys[k]) + h)
            item = picture_item(owner or "candidate", row["columns"][0], at_for(box, w, h, width, height),
                                width_cm, asset, label)
            real = inset_box(object_of(geo, item), height)
            hits, crosses = conflicts(row, real, owner)
            if hits or any(conflicts(row_of(o, item["channel"]), inset_box(object_of(o, item), o["height"]), owner)[0]
                           for o in others):
                continue
            return rank, {"channel": item["channel"], "row_title": row["title"], "at": item["at"],
                          "width_cm": width_cm, "box_cm": [round(v, 3) for v in real],
                          "clearance_cm": LEVELS_CM[rank], "crosses": crosses}
    return None


def no_room_hint(geo: dict[str, Any], asset: dict[str, Any], min_width_cm: float, label: str | None) -> str:
    probe = object_of(geo, picture_item("probe", geo["rows"][0]["columns"][0], [0, 0], min_width_cm, asset, label))
    return (f"每个子图只有 {geo['width']:.2f} × {geo['height']:.2f} cm，最小宽度 {min_width_cm:g} cm 的图需要 "
            f"{probe['w']:.2f} × {probe['h']:.2f} cm 外加 {CLEAR_CM:g} cm 留白，曲线之间放不下。可以传 row_cm 加高子图"
            f"（带插图的波形图默认 {insets.DEFAULT_STYLE['row_cm']:g} cm），或减小 min_width_cm，或换一个通道。")


# ---------------------------------------------------------------------------
# Suggest, place, preview
# ---------------------------------------------------------------------------

def check_label(label: str | None) -> None:
    """Captions under a picture print as plain text (only a bare ``L_1`` becomes a subscript)."""
    if label is None:
        return
    if not isinstance(label, str) or len(label) > 60:
        raise ArtworkGuardError("label（图下小标题）最多 60 字。")
    if "$" in label or "\\" in label:
        raise ArtworkGuardError("label 按纯文字印刷，不认 $…$ 或 TeX 命令；整段只写 L_1 这种形式时会印成下标。")


def _aspect_asset(asset: dict[str, Any] | None, aspect_ratio: float | None, base_dir: Path) -> dict[str, Any]:
    if asset is not None:
        return _verified_asset(asset, base_dir)
    if type(aspect_ratio) not in (int, float) or not math.isfinite(aspect_ratio) or not .1 <= aspect_ratio <= 10:
        raise ArtworkGuardError("没有 asset 时需要 aspect_ratio（宽/高，0.1～10）。")
    return {"name": "probe", "source": "figure-assets/" + "0" * 64 + ".png", "mono_source": "figure-assets/" + "0" * 64 + ".png",
            "pixel_size": [round(1000 * aspect_ratio), 1000]}


def suggest_waveform_slots(doc_path: Path, *, asset: dict[str, Any] | None = None, aspect_ratio: float | None = None,
                           channel: str | None = None, min_width_cm: float = DEFAULT_MIN_W,
                           max_width_cm: float = DEFAULT_MAX_W, label: str | None = None, prefer: str = "auto",
                           row_cm: float | None = None, profile_name: str | None = None) -> dict[str, Any]:
    doc_path = Path(doc_path)
    table, lay, data = load(doc_path)
    cfg, look = prepared(lay.extra["waveform"], row_cm)
    names = [m.get("name") for m in lay.modes]
    hard, soft = profiles_for(table, cfg, profile_name)
    geos = [axes(data, cfg, names, p) for p in hard]
    check_label(label)
    picture = _aspect_asset(asset, aspect_ratio, doc_path.parent)
    slots = search(geos[0], picture, channel=channel, min_width_cm=min_width_cm, max_width_cm=max_width_cm,
                   label=label, prefer=prefer, others=geos[1:])
    soft_geos = {p: axes(data, cfg, names, p) for p in soft}
    for slot in slots:
        slot["other_widths"] = _soft_report(soft_geos, slot, picture, label)
    result = {"profile": hard[0], "checked_profiles": hard, "plot_cm": [round(geos[0]["width"], 3), round(geos[0]["height"], 3)],
              "rows": [{"channels": r["columns"], "title": r["title"]} for r in geos[0]["rows"]],
              "slots": slots, "look_changes": look}
    if not slots:
        result["hint"] = no_room_hint(geos[0], picture, min_width_cm, label)
    return result


def _soft_report(geos: dict[str, dict[str, Any]], slot: dict[str, Any], picture: dict[str, Any],
                 label: str | None) -> dict[str, list[str]]:
    """What the slot would cover when the figure is printed at the other column widths."""
    report = {}
    for prof, geo in geos.items():
        item = picture_item("candidate", slot["channel"], slot["at"], slot["width_cm"], picture, label)
        hits, _ = conflicts(row_of(geo, slot["channel"]), inset_box(object_of(geo, item), geo["height"]), "candidate")
        report[prof] = hits
    return report


def _strip(table: dict[str, Any]) -> str:
    rest = deepcopy(table)
    rest["waveform"].pop("insets", None)
    rest["waveform"].pop("plot_style", None)
    return json.dumps(rest, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def truth_hash(table: dict[str, Any]) -> str:
    import hashlib
    return hashlib.sha256(_strip(table).encode("utf-8")).hexdigest()


def _replacement(geos, old, picture, label, look):
    """Size the complete inset, caption and probe included, at every required width."""
    old_boxes = [inset_box(object_of(geo, old), geo["height"]) for geo in geos]
    style = {**{k: old[k] for k in OPTIONAL_LOOK if k in old}, **look}

    def make(ticks):
        item = picture_item(old["id"], old["channel"], old["at"], ticks / 1000, picture,
                            old.get("label") if label is None else label, style)
        if "probe_s" in old:
            item["probe_s"] = old["probe_s"]
        return item

    def fits(ticks):
        item = make(ticks)
        for geo, box in zip(geos, old_boxes):
            obj = object_of(geo, item)
            if obj["w"] > box[2] - box[0] + 1e-6 or obj["h"] > box[3] - box[1] + 1e-6:
                return False
        return True

    # picture_item stores thousandths of a centimetre. Search only representable widths.
    lo, hi = round(MIN_INSET_CM * 1000), round(old["width_cm"] * 1000)
    if hi < lo or not fits(lo):
        return None
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(mid):
            lo = mid
        else:
            hi = mid - 1
    item = make(lo)
    geo, box = geos[0], old_boxes[0]
    obj = object_of(geo, item)
    w, h = obj["w"], obj["h"]
    item["at"] = at_for(((box[0] + box[2] - w) / 2, (box[1] + box[3] - h) / 2),
                        w, h, geo["width"], geo["height"])
    return item


def _kept_box(before, after):
    return all(before[i] - BOX_EPS_CM <= after[i] and after[i+2] <= before[i+2] + BOX_EPS_CM
               and abs(after[i] + after[i+2] - before[i] - before[i+2]) <= 2 * BOX_EPS_CM
               for i in (0, 1))


def place_waveform_artwork(doc_path: Path, *, asset: dict[str, Any], placement: dict[str, Any],
                           label: str | None = None, row_cm: float | None = None,
                           profile_name: str | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Put one picture into an axis of the waveform figure, or swap one in place; all or nothing.

    placement: {id, auto: true, channel?, min_width_cm?, max_width_cm?, prefer?} lets the program
    choose; {id, channel, at, width_cm} is a slot from suggest_waveform_artwork_slots (or your own);
    {replace: <image inset id>} keeps that picture's centre and never grows past its box.
    Optional look keys in placement: border, background, shadow.
    """
    doc_path = Path(doc_path)
    if not doc_path.is_file():
        raise ArtworkGuardError(f"目标图纸文件不存在：{doc_path}")
    original_bytes = doc_path.read_bytes()
    original, lay, data = load(doc_path, original_bytes)
    if not isinstance(placement, dict):
        raise ArtworkGuardError("placement 需要是对象。")
    check_label(label)
    picture = _verified_asset(asset, doc_path.parent)
    names = [m.get("name") for m in lay.modes]
    before_cfg = lay.extra["waveform"]
    cfg, look_changes = prepared(before_cfg, row_cm)
    hard, soft = profiles_for(original, cfg, profile_name)
    geos = [axes(data, cfg, names, p) for p in hard]
    items = cfg.setdefault("insets", [])
    look = {k: placement[k] for k in OPTIONAL_LOOK if k in placement}

    if "replace" in placement:
        old = next((i for i in items if i.get("id") == placement["replace"]), None)
        if old is None:
            raise ArtworkGuardError(f"replace 指向的插图 {placement['replace']!r} 不存在。")
        if old["kind"] != "image":
            raise ArtworkGuardError(f"插图 {old['id']} 是 {old['kind']}，这里只换图片插图；图例、拓扑和图标在波形编辑器里改。")
        item = _replacement(geos, old, picture, label, look)
        if item is None:
            return {"committed": False, "rolled_back": True, "errors": ["换图后连最小宽度也放不进原框"],
                    "warnings": [], "truth_hash": truth_hash(original),
                    "note": "原文件没有改动，请换一张比例更接近原图的图片，或另选位置。"}
        ident = old["id"]
    else:
        ident = placement.get("id")
        if not isinstance(ident, str) or not INSET_ID.fullmatch(ident):
            raise ArtworkGuardError("placement.id 需要是字母开头的标识，如 pic_supercap。")
        if any(i.get("id") == ident for i in items):
            raise ArtworkGuardError(f"插图 {ident} 已存在；换掉它请用 placement={{\"replace\": \"{ident}\"}}，位置不变。")
        if placement.get("auto"):
            slots = search(geos[0], picture, channel=placement.get("channel"),
                           min_width_cm=placement.get("min_width_cm", DEFAULT_MIN_W),
                           max_width_cm=placement.get("max_width_cm", DEFAULT_MAX_W), label=label,
                           prefer=placement.get("prefer", "auto"), others=geos[1:])
            if not slots:
                raise ArtworkGuardError("找不到不压曲线的位置。" + no_room_hint(
                    geos[0], picture, placement.get("min_width_cm", DEFAULT_MIN_W), label))
            slot = slots[0]
            channel, at, width_cm = slot["channel"], slot["at"], slot["width_cm"]
        elif {"channel", "at", "width_cm"} <= set(placement):
            channel, at, width_cm = placement["channel"], placement["at"], placement["width_cm"]
            row_of(geos[0], channel)
            insets.vector(at, 2, 0, 1, "placement.at")
            insets.number(width_cm, MIN_INSET_CM, 18, "placement.width_cm")
        else:
            raise ArtworkGuardError("placement 需提供 {id, auto: true, channel?}、{id, channel, at, width_cm}"
                                    " 或 {replace: 已有图片插图 id}。")
        item = picture_item(ident, channel, at, width_cm, picture, label, look)
        items.append(item)
    cfg["insets"] = [item if i.get("id") == ident else i for i in items]

    updated = deepcopy(original)
    updated["waveform"] = cfg
    if _strip(updated) != _strip(original):
        raise TruthLockError("真值锁触发：本次操作改到了波形插图以外的内容，已放弃。")
    if [i for i in cfg["insets"] if i["id"] != ident] != [i for i in before_cfg.get("insets", []) if i.get("id") != ident]:
        raise TruthLockError("真值锁触发：其他插图被改动，已放弃。")

    errors, warnings, boxes = [], [], {}
    try:
        from .layout import Layout
        from .waveforms import validate_settings
        validate_settings(Layout.from_dict(updated), cfg, data)
    except (ValueError, KeyError, TypeError) as exc:
        errors.append(f"bad-waveform: {exc}")
    if not errors:
        for other in cfg["insets"]:
            if other.get("kind") != "image" or other["id"] == ident:
                continue     # the new picture was verified before its box was computed
            try:
                if _verified_asset(other, doc_path.parent)["pixel_size"] != list(other["size"]):
                    raise ArtworkGuardError("像素尺寸与图纸记录不符。")
            except ArtworkGuardError as exc:
                errors.append(f"image-asset: 插图 {other['id']} {exc}")
    if not errors:
        old_cfg = deepcopy(before_cfg)
        for prof in hard:
            before = all_conflicts(axes(data, old_cfg, names, prof)) if old_cfg.get("insets") else set()
            geo = axes(data, cfg, names, prof)
            after = all_conflicts(geo)
            fresh = sorted(after - before)
            errors += [f"inset-covers ({prof}): 插图 {who} 压住了{what}" for who, what in fresh
                       if who == ident or what != f"插图 {ident}"]
            obj = next(o for o in geo["objects"] if o["id"] == ident)
            box = inset_box(obj, geo["height"])
            if "replace" in placement:
                previous = object_of(geo, old)
                old_box = inset_box(previous, geo["height"])
                if not _kept_box(old_box, box) or obj.get("probe") != previous.get("probe"):
                    errors.append(f"换图 ({prof}) 无法保持原框、中心或原测点，已放弃替换")
            boxes[prof] = [round(v, 3) for v in box]
            warnings += [f"crosses ({prof}): 插图 {ident} 跨过{what}" for what in conflicts(row_of(geo, item["channel"]), box, ident)[1]]
        for prof in soft:
            geo = axes(data, cfg, names, prof)
            obj = next(o for o in geo["objects"] if o["id"] == ident)
            hits, _ = conflicts(row_of(geo, item["channel"]), inset_box(obj, geo["height"]), ident)
            warnings += [f"other-width ({prof}): 按 {prof} 宽度出图时会压住{what}" for what in hits]
    if errors:
        return {"committed": False, "rolled_back": True, "errors": errors, "warnings": warnings,
                "truth_hash": truth_hash(original),
                "note": "未通过检查，原文件没有改动；按 errors 换位置、缩小 width_cm 或改用 auto。"}
    if not dry_run:
        _write_json(doc_path, updated, expected=original_bytes)
    size_before = axes(data, deepcopy(before_cfg), names, hard[0])["total_cm"]
    size_after = axes(data, cfg, names, hard[0])["total_cm"]
    return {"committed": not dry_run, "dry_run": dry_run, "rolled_back": False, "inset": item,
            "box_cm": boxes, "checked_profiles": hard, "warnings": warnings, "look_changes": look_changes,
            "figure_cm": {"before": [round(v, 3) for v in size_before], "after": [round(v, 3) for v in size_after]},
            "truth_hash": truth_hash(updated), "path": str(doc_path)}


def waveform_layers(table: dict[str, Any], base_dir: Path) -> list[dict[str, Any]]:
    """Picture insets of the waveform figure, for layered exports and in-place regeneration."""
    cfg = table.get("waveform")
    if not isinstance(cfg, dict):
        return []
    layers = []
    for item in cfg.get("insets", []):
        if not isinstance(item, dict) or item.get("kind") != "image":
            continue
        note = read_provenance(base_dir, item.get("source", "")) or {}
        layers.append({"figure": "waveform", "id": item.get("id"), "channel": item.get("channel"),
                       "at": item.get("at"), "width_cm": item.get("width_cm"), "source": item.get("source"),
                       "mono_source": item.get("mono_source"), "origin": note.get("origin", "unknown"),
                       "model": note.get("model"), "raw": note.get("raw")})
    return layers


def render_waveform_preview(doc_path: Path, out_dir: Path, *, profile_name: str | None = None,
                            mono: bool = False) -> dict[str, Any]:
    """Compile the waveform figure alone (mono: grey traces and black notes, as composed sheets print it)."""
    from .compile import build
    from .emit import preamble
    from .profiles import get_profile
    from .waveforms import wave_tex
    doc_path = Path(doc_path)
    table, lay, data = load(doc_path)
    cfg = deepcopy(lay.extra["waveform"])
    hard, _ = profiles_for(table, cfg, profile_name)
    if mono:
        for item in cfg.get("insets", []):
            if isinstance(item, dict) and item.get("kind") == "image":
                _check_mono(figure_images.read(item["mono_source"], doc_path.parent))
        for channel in cfg["channels"]:
            channel["color"] = "#333333"
        for note in cfg.get("notes", []):
            note["color"] = "black"
    else:
        from .style_presets import wave_settings
        cfg, _ = wave_settings(table, cfg, hard[0])
    names = [m.get("name") for m in lay.modes]
    tex = preamble(get_profile(hard[0])) + wave_tex(data, cfg, hard[0], names, base_dir=doc_path.parent, mono=mono)
    tex += "\n\\end{document}\n"
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{doc_path.stem}_waveform{'_mono' if mono else ''}"
    with tempfile.TemporaryDirectory() as tmp:
        made = build(tex, Path(tmp), stem, ("pdf", "png"))
        files = {kind: out_dir / path.name for kind, path in made.items()}
        for kind, path in made.items():
            shutil.copyfile(path, files[kind])
    return {"profile": hard[0], "mono": mono, "truth_hash": truth_hash(table),
            "pdf_path": str(files.get("pdf")) if files.get("pdf") else None,
            "png_path": str(files.get("png")) if files.get("png") else None,
            "layers": waveform_layers(table, doc_path.parent)}
