"""AI hardware/scene pictures for paper figures, kept apart from the native drawing.

Boundary (what an image model may draw and what it may not):

1. An image model draws only isolated pictures of physical things: a PV array, a
   battery container, a transmission tower, a motor cutaway, a probe.  The prompt
   is built here from ``subject + role + preset``; requests for schematics,
   control diagrams, formulas or data curves are refused before any call.
2. Circuits, symbols, blocks, arrows, text, formulas and waveform curves stay the
   program's own vector drawing.  A picture enters a drawing only as one entry of
   the existing ``images`` section (``figure_images``), so it is one replaceable
   layer: its ``id`` and box stay put when the picture is regenerated.
3. Placing a picture may change only ``images``, ``regions``, ``annotations`` and
   ``callouts``.  Everything else in the table is fingerprinted before and after
   (``truth_fingerprint``); a difference aborts the edit.  A picture may not cover
   a part, wire, block, text or arrow, may not straddle a frame edge, and a frame
   written here may not enclose circuit parts (frames around parts follow the
   owner's ``fit: "members"`` rule and are made by ``quick_edit add_region``).
4. Every generated picture keeps its raw bytes and a provenance note (model,
   prompt, date) under ``artwork-raw/``.  Re-cutting the raw file needs no image
   service and gives the same asset hash; the note also lets a figure caption or
   journal disclosure say which layers are AI-generated.
"""
from __future__ import annotations

from collections import Counter, deque
from copy import deepcopy
from datetime import datetime, timezone
import base64
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from . import figure_images
from .artwork_backends import ImageBackend, image_mime


class ArtworkGuardError(ValueError):
    """Raised when an artwork request breaks one of the rules above."""


class TruthLockError(ArtworkGuardError):
    """Raised when an artwork edit would change anything outside the decoration sections."""


# ---------------------------------------------------------------------------
# 1. Prompt lock and scope
# ---------------------------------------------------------------------------

ARTWORK_ROLES = ("hardware", "scene", "inset")

ARTWORK_PRESETS: dict[str, dict[str, str]] = {
    "ieee-editorial": {
        "summary": "Crisp 30-deg isometric IEEE/Nature editorial hardware with balanced copper/cobalt/teal tones.",
        "style": (
            "Crisp 2.5D isometric technical editorial illustration (IEEE Transactions / Nature Energy "
            "infographic style) with clean harmonious cobalt-blue, warm burnt-copper, emerald-teal, "
            "and brushed-silver accents, smooth subtle cel-shading, and uniform crisp dark charcoal "
            "architectural ink outlines (#1E293B)."
        ),
    },
    "ieee-morandi": {
        "summary": "Restrained low-saturation Morandi academic tones tailored to soft pastel paper figures.",
        "style": (
            "Restrained 2.5D isometric academic technical illustration with soft low-saturation "
            "Morandi slate-blue, muted sage-teal, warm muted terracotta-copper, and light cool-gray "
            "surfaces, flat clean technical shading, and uniform fine dark charcoal ink outlines (#263238)."
        ),
    },
    "ieee-mono-ready": {
        "summary": "High luminance-contrast technical illustration engineered for crisp IEEE B&W print.",
        "style": (
            "Clean 2.5D isometric technical illustration with distinct tonal luminance separation "
            "between dark charcoal housings, mid-tone metallic windings, and bright light-silver "
            "highlights so grayscale monochrome printing stays sharp and readable, with uniform "
            "crisp dark ink outlines (#1E293B)."
        ),
    },
}

# Subjects that belong to the native vector drawing, never to a raster picture.
FORBIDDEN_SUBJECT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b(schematics?|(?:circuit|wiring)\s+diagrams?|netlists?|spice|kirchhoff)\b"
                   r"|原理图|电路图|电路拓扑图|接线图", re.I),
        "电路原理图与接线拓扑必须由原生 Circuit_Drawer 矢量引擎绘制，禁止用 AI 图像模型生成。",
    ),
    (
        re.compile(r"\b(block\s+diagram|transfer\s+function|bode\s+plot|flowchart|equation|formula)s?\b"
                   r"|控制框图|框图|流程图|传递函数|公式", re.I),
        "控制框图、算法流程图与数学公式必须使用原生 LaTeX/TikZ 绘制，禁止生成光栅图片。",
    ),
    (
        re.compile(r"\b(data\s+plot|(?:simulation|voltage|current)\s+waveform|waveform\s+plot|"
                   r"oscillogram\s+chart|csv\s+curve|(?:bar|line)\s+chart)s?\b"
                   r"|(?:仿真|实验|实测)(?:波形|曲线)|波形图|折线图|柱状图", re.I),
        "仿真/实验波形曲线必须由原生 waveforms.py 从真实 CSV 精确渲染；AI 只允许生成示波器/电感等纯硬件外观小图标。",
    ),
)

MANDATORY_NEGATIVE_RULES = (
    "Strictly 30-degree isometric projection, centered with generous clean white margin on all sides. "
    "Pure flat solid #FFFFFF white background ONLY. "
    "ABSOLUTELY NO text, NO letters, NO numbers, NO labels, NO brand logos, NO polarity +/- symbols, "
    "NO dimension lines, NO arrows, NO dangling external wires extending off-frame, NO background grid, "
    "and NO floor shadow or cast drop shadow."
)
REFERENCE_HINT = ("Match the drawing style, palette, outline weight and viewing angle of the attached reference "
                  "picture; draw the new subject, not the reference object.")
MAX_SUBJECT_CHARS = 600


def build_locked_prompt(subject: str, role: str = "hardware", preset: str = "ieee-editorial",
                        *, with_reference: bool = False) -> str:
    """Assemble the fixed prompt; refuse subjects that belong to the vector drawing."""
    if not isinstance(subject, str) or not subject.strip():
        raise ArtworkGuardError("subject 不能为空，请描述具体的物理硬件或能源场景对象（如永磁电机剖面、磁环电感、光伏阵列）。")
    if len(subject) > MAX_SUBJECT_CHARS:
        raise ArtworkGuardError(f"subject 请保持在 {MAX_SUBJECT_CHARS} 字以内，只描述单个硬件或场景主体。")
    if role not in ARTWORK_ROLES:
        raise ArtworkGuardError(f"role 只能是 {', '.join(ARTWORK_ROLES)}，收到 {role!r}。")
    if preset not in ARTWORK_PRESETS:
        raise ArtworkGuardError(f"preset 只能是 {', '.join(ARTWORK_PRESETS)}，收到 {preset!r}。")
    for pattern, reason in FORBIDDEN_SUBJECT_PATTERNS:
        if pattern.search(subject):
            raise ArtworkGuardError(reason)
    role_hint = {
        "hardware": "Single standalone physical power-electronics / control hardware module icon.",
        "scene": "Single standalone clean isometric energy-system facility / equipment asset for a Fig. 1 overview.",
        "inset": "Compact, high-clarity standalone bench instrument or passive magnetic component icon for a waveform inset.",
    }[role]
    prompt = (
        f"Generate a single isolated icon: {subject.strip()}.\n"
        f"Role: {role_hint}\n"
        f"Style: {ARTWORK_PRESETS[preset]['style']}\n"
        f"Hard Constraints: {MANDATORY_NEGATIVE_RULES}"
    )
    return prompt + ("\n" + REFERENCE_HINT if with_reference else "")


# ---------------------------------------------------------------------------
# 2. Cutout, grey copy and quality gate
# ---------------------------------------------------------------------------

# Image models return 1024-2048 px squares; the per-pixel flood fill below is pure
# Python, so larger inputs are reduced first (1024 px takes about 1 s).
MAX_PROCESS_SIDE = 1536
MAX_STORED_SIDE = 768        # printed at most a few cm wide: 768 px is > 300 dpi at 6 cm
WHITE_TOL = 240              # JPEG ringing keeps the "white" background at 240..255
HALO_TOL = 215
HOLE_TOL = 246               # only near-pure white pockets count as interior holes
HOLE_AREA = (0.004, 0.35)    # pocket area as a fraction of the picture
HOLE_BORDER_LUMA = 145.0     # mean luminance of the pocket's rim: dark ink rim = hole outline
MIN_OPAQUE, MAX_OPAQUE = 0.03, 0.94


def _require_pillow():
    try:
        from PIL import Image, ImageOps
        return Image, ImageOps
    except ImportError as exc:
        raise ArtworkGuardError("缺少 Pillow，请 pip install pillow（或安装 circuit-drawer-for-ee[artwork]）。") from exc


def _hole_seeds(seeds: Any) -> list[tuple[float, float]]:
    if seeds is None:
        return []
    if not isinstance(seeds, list) or len(seeds) > 16:
        raise ArtworkGuardError("hole_seeds 需要是最多 16 个 [x, y] 比例点的列表（0..1，左上角为 0,0）。")
    out = []
    for seed in seeds:
        if (not isinstance(seed, (list, tuple)) or len(seed) != 2
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1 for v in seed)):
            raise ArtworkGuardError(f"hole_seeds 里的 {seed!r} 不是 0..1 的 [x, y] 比例点。")
        out.append((float(seed[0]), float(seed[1])))
    return out


def _decode_image(raw_bytes: bytes):
    """Fully decode within the import budget before processing or sending a reference."""
    Image, _ = _require_pillow()
    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) > figure_images.MAX_BYTES:
        raise ArtworkGuardError("图片需要是最多 16 MiB 的 PNG/JPEG/WebP。")
    try:
        with Image.open(io.BytesIO(raw_bytes), formats=("PNG", "JPEG", "WEBP")) as im:
            if im.width * im.height > figure_images.MAX_PIXELS:
                raise ArtworkGuardError("图片像素过大，请缩小到 4096×4096 以内。")
            return im.convert("RGBA")
    except ArtworkGuardError:
        raise
    except Exception as exc:
        raise ArtworkGuardError(f"无法解析图像字节：{exc}") from None


def process_cutout(
    raw_bytes: bytes,
    *,
    clean_interior_holes: bool = False,
    hole_seeds: list[list[float]] | None = None,
    max_side: int = MAX_STORED_SIDE,
) -> tuple[bytes, bytes, dict[str, Any]]:
    """White background -> transparent PNG, a grey copy with the same alpha, and an audit.

    Interior white pockets stay opaque unless ``hole_seeds`` points at them or
    ``clean_interior_holes`` is set: a white door panel with a dark outline looks
    exactly like a toroid's hole, and a wrongly emptied panel shows the frame tint
    through the picture.
    """
    Image, ImageOps = _require_pillow()
    seeds = _hole_seeds(hole_seeds)
    im = _decode_image(raw_bytes)
    w, h = im.size
    if w < 32 or h < 32:
        raise ArtworkGuardError(f"图像尺寸过小（{w}x{h}），至少需要 32x32 像素。")
    if max(w, h) > MAX_PROCESS_SIDE:
        im.thumbnail((MAX_PROCESS_SIDE, MAX_PROCESS_SIDE), Image.Resampling.LANCZOS)
        w, h = im.size
    px = im.load()

    def is_white(x: int, y: int, tol: int = WHITE_TOL) -> bool:
        r, g, b, a = px[x, y]
        return a == 0 or (r >= tol and g >= tol and b >= tol)

    corners = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    already_transparent = all(px[x, y][3] < 16 for x, y in corners)
    removed_holes = 0
    if not already_transparent or seeds or clean_interior_holes:
        visited = bytearray(w * h)
        queue: deque[tuple[int, int]] = deque()

        def seed(x: int, y: int) -> None:
            if not visited[y * w + x] and is_white(x, y):
                visited[y * w + x] = 1
                queue.append((x, y))

        def clear_queue() -> None:
            while queue:
                cx, cy = queue.popleft()
                px[cx, cy] = (255, 255, 255, 0)
                for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                    if 0 <= nx < w and 0 <= ny < h:
                        seed(nx, ny)

        if not already_transparent:
            for x in range(w):
                seed(x, 0)
                seed(x, h - 1)
            for y in range(h):
                seed(0, y)
                seed(w - 1, y)
            clear_queue()
        else:
            # Preserve the existing alpha mask, including white paint along the outer edge.
            visited[:] = im.getchannel("A").point(lambda a: int(a == 0)).tobytes()
        for fx, fy in seeds:
            seed(min(w - 1, int(fx * w)), min(h - 1, int(fy * h)))
            if queue:
                clear_queue()
                removed_holes += 1

        if clean_interior_holes:
            removed_holes += _clear_interior_holes(px, w, h, visited)

    if not already_transparent:
        # 1 px anti-alias fringe: near-white edge pixels fade instead of leaving a white rim
        fringe = []
        for y in range(1, h - 1):
            for x in range(1, w - 1):
                r, g, b, a = px[x, y]
                if a == 255 and r >= HALO_TOL and g >= HALO_TOL and b >= HALO_TOL:
                    if any(px[nx, ny][3] == 0 for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1))):
                        lum = (r + g + b) / 3.0
                        fringe.append((x, y, (r, g, b, int(max(0, min(255, (255.0 - lum) * 6.0))))))
        for fx_i, fy_i, value in fringe:
            px[fx_i, fy_i] = value

    alpha = im.getchannel("A")
    histogram = alpha.histogram()
    opaque = sum(histogram[21:]) / (w * h)
    clear_corners = sum(1 for cx, cy in corners if px[cx, cy][3] < 20)
    if clear_corners < 3:
        raise ArtworkGuardError(
            f"透明抠图质量检查失败：四角仅 {clear_corners}/4 透明（原图可能不是纯白底或存在满幅背景框）。")
    if opaque < MIN_OPAQUE:
        raise ArtworkGuardError("透明抠图质量检查失败：前景像素占比不足 3%，图像几乎为空。")
    if opaque > MAX_OPAQUE:
        raise ArtworkGuardError("透明抠图质量检查失败：前景像素占比超过 94%，背景未能干净分离。")
    bbox = im.getbbox()
    if bbox is None:
        raise ArtworkGuardError("图像裁剪后为空。")
    im = im.crop(bbox)
    im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

    def png_bytes(image) -> bytes:
        buffer = io.BytesIO()
        image.save(buffer, format="PNG", optimize=False)
        return buffer.getvalue()

    gray = ImageOps.grayscale(im.convert("RGB"))
    mono = Image.merge("RGBA", (gray, gray, gray, im.getchannel("A")))
    cw, ch = im.size
    audit = {
        "pixel_size": [cw, ch],
        "aspect_ratio": round(cw / ch, 4),
        "opaque_ratio_raw": round(opaque, 4),
        "transparent_corners": f"{clear_corners}/4",
        "already_transparent": already_transparent,
        "interior_holes_cleaned": removed_holes,
        "passed": True,
    }
    return png_bytes(im), png_bytes(mono), audit


def _clear_interior_holes(px, w: int, h: int, visited: bytearray) -> int:
    """Empty enclosed near-white pockets with a dark rim (toroid centre, probe loop)."""
    seen = bytearray(visited)
    removed = 0

    def white(x: int, y: int) -> bool:
        r, g, b, a = px[x, y]
        return a == 0 or (r >= HOLE_TOL and g >= HOLE_TOL and b >= HOLE_TOL)

    for y in range(1, h - 1):
        for x in range(1, w - 1):
            if seen[y * w + x] or not white(x, y):
                continue
            pocket, rim = [], []
            queue = deque([(x, y)])
            seen[y * w + x] = 1
            while queue:
                cx, cy = queue.popleft()
                pocket.append((cx, cy))
                for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                    if not (0 <= nx < w and 0 <= ny < h):
                        continue
                    if white(nx, ny):
                        if not seen[ny * w + nx]:
                            seen[ny * w + nx] = 1
                            queue.append((nx, ny))
                    else:
                        r, g, b, a = px[nx, ny]
                        if a > 200:
                            rim.append(0.299 * r + 0.587 * g + 0.114 * b)
            share = len(pocket) / (w * h)
            if HOLE_AREA[0] <= share <= HOLE_AREA[1] and rim and sum(rim) / len(rim) < HOLE_BORDER_LUMA:
                for cx, cy in pocket:
                    px[cx, cy] = (255, 255, 255, 0)
                removed += 1
    return removed


# ---------------------------------------------------------------------------
# 3. Storage, raw copy and provenance
# ---------------------------------------------------------------------------

RAW_DIR = "artwork-raw"
RAW_SOURCE = re.compile(r"artwork-raw/([a-f0-9]{64})\.(png|jpg|webp)")
EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


def _write_bytes(path: Path, data: bytes, *, expected: bytes | None = None) -> None:
    """Atomic write that keeps an existing file's permissions (temporary files start as 0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(data)
    try:
        os.chmod(temporary, mode)
        if expected is not None and (not path.is_file() or path.read_bytes() != expected):
            raise ArtworkGuardError("图纸已在校验期间发生变化，请重新读取后再放图。")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_json(path: Path, value: Any, *, expected: bytes | None = None) -> None:
    data = (json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    _write_bytes(path, data, expected=expected)


def provenance_path(base_dir: Path, source: str) -> Path:
    """Provenance note of an imported asset (keyed by its colour PNG hash)."""
    match = figure_images.SOURCE.fullmatch(source or "")
    if not match:
        raise ArtworkGuardError(f"{source!r} 不是 figure-assets 素材路径。")
    return Path(base_dir) / RAW_DIR / f"{match[1]}.json"


def read_provenance(base_dir: Path, source: str) -> dict[str, Any] | None:
    try:
        note = json.loads(provenance_path(base_dir, source).read_text(encoding="utf-8"))
        return note if isinstance(note, dict) and note.get("source") == source else None
    except (OSError, ValueError, ArtworkGuardError):
        return None


def _origin_of_raw(base_dir: Path, raw_rel: str) -> dict[str, Any] | None:
    """The first provenance note made from this raw file (to keep its AI origin on a re-cut)."""
    folder = Path(base_dir) / RAW_DIR
    for path in sorted(folder.glob("*.json")):
        try:
            note = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(note, dict) and note.get("raw") == raw_rel and note.get("origin") == "ai-generated":
            return note
    return None


def store_artwork(
    name: str,
    raw_bytes: bytes,
    base_dir: Path,
    *,
    origin: dict[str, Any],
    clean_interior_holes: bool = False,
    hole_seeds: list[list[float]] | None = None,
    remember: bool = False,
) -> dict[str, Any]:
    """Keep the raw picture, cut it out, import both PNGs and write the provenance note."""
    base_dir = Path(base_dir)
    mime = image_mime(bytes(raw_bytes))
    if mime is None:
        raise ArtworkGuardError("只接受 PNG、JPEG 或 WebP 图片。")
    color_png, mono_png, audit = process_cutout(raw_bytes, clean_interior_holes=clean_interior_holes,
                                                hole_seeds=hole_seeds)
    raw_rel = f"{RAW_DIR}/{hashlib.sha256(raw_bytes).hexdigest()}.{EXTENSIONS[mime]}"
    raw_path = base_dir / raw_rel
    if (not raw_path.is_file() or raw_path.stat().st_size != len(raw_bytes)
            or raw_path.read_bytes() != raw_bytes):
        _write_bytes(raw_path, bytes(raw_bytes))
    asset = figure_images.import_image({
        "name": name,
        "png": base64.b64encode(color_png).decode("ascii"),
        "mono_png": base64.b64encode(mono_png).decode("ascii"),
        "remember": bool(remember),
    }, base_dir)
    note_path = provenance_path(base_dir, asset["source"])
    previous = read_provenance(base_dir, asset["source"])
    if note_path.exists() and (not previous or previous.get("origin") not in ("imported", "ai-generated")):
        raise ArtworkGuardError("已有素材的来源记录损坏，请核对 artwork-raw 中的记录。")
    note = {
        "name": asset["name"],
        "source": asset["source"],
        "mono_source": asset["mono_source"],
        "pixel_size": asset["pixel_size"],
        "raw": raw_rel,
        **origin,
        "cutout": {"clean_interior_holes": bool(clean_interior_holes), "hole_seeds": hole_seeds or []},
        "quality_audit": audit,
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if previous is None:
        _write_json(note_path, note)
    elif previous.get("origin") == "imported" and origin.get("origin") == "ai-generated":
        # The same pixels may have been imported before their AI source became known.
        note["previous_import"] = previous
        _write_json(note_path, note)
    else:
        note = previous
    return {"asset": asset, "raw_source": raw_rel, "provenance": note_path.relative_to(base_dir).as_posix(),
            "quality_audit": audit, "already_stored": previous is not None,
            "origin": note.get("origin"), "backend": note.get("backend", "local-import"),
            "model": note.get("model"), "locked_prompt": note.get("prompt")}


def generate_artwork(
    *,
    subject: str,
    name: str,
    base_dir: Path,
    role: str = "hardware",
    preset: str = "ieee-editorial",
    backend: ImageBackend | None = None,
    source_bytes: bytes | None = None,
    source_label: str | None = None,
    source_base_dir: Path | None = None,
    reference_bytes: bytes | None = None,
    clean_interior_holes: bool = False,
    hole_seeds: list[list[float]] | None = None,
    remember: bool = False,
) -> dict[str, Any]:
    """Generate with ``backend`` (or take ``source_bytes``) and store the picture.

    ``source_label`` is the workspace-relative path of an imported file; a file
    under ``artwork-raw/`` keeps the AI origin recorded when it was generated.
    """
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise ArtworkGuardError("请填写 1 到 120 字的图片名称。")
    _hole_seeds(hole_seeds)
    if reference_bytes is not None:
        if source_bytes is not None:
            raise ArtworkGuardError("离线导入和参考图生成只能选一种。")
        # Validate the entire reference before making a paid request.
        _decode_image(reference_bytes)
    prompt = build_locked_prompt(subject, role=role, preset=preset, with_reference=reference_bytes is not None)
    if source_bytes is not None:
        origin: dict[str, Any] = {"origin": "imported", "imported_from": source_label, "subject": subject.strip(),
                                  "role": role, "preset": preset}
        if source_label and (match := RAW_SOURCE.fullmatch(source_label)):
            if hashlib.sha256(source_bytes).hexdigest() != match[1]:
                raise ArtworkGuardError("原图内容与记录的哈希不符，请核对原图。")
            earlier = _origin_of_raw(source_base_dir or base_dir, source_label)
            if earlier:
                origin = {k: earlier[k] for k in ("origin", "backend", "model", "prompt", "subject", "role", "preset",
                                                   "reference_used")
                          if k in earlier}
                origin["recut_from"] = earlier.get("source")
        raw = source_bytes
    else:
        if backend is None:
            raise ArtworkGuardError("没有可用的图像接口；请配置密钥，或用 source_image_path 导入图片。")
        raw = backend.generate(prompt, reference=reference_bytes)
        origin = {"origin": "ai-generated", "backend": backend.name, "model": backend.model, "prompt": prompt,
                  "subject": subject.strip(), "role": role, "preset": preset,
                  "reference_used": reference_bytes is not None}
    stored = store_artwork(name, raw, base_dir, origin=origin, clean_interior_holes=clean_interior_holes,
                           hole_seeds=hole_seeds, remember=remember)
    stored["locked_prompt"] = stored["locked_prompt"] or prompt
    return stored


def artwork_layers(table: dict[str, Any], base_dir: Path) -> list[dict[str, Any]]:
    """Each ``images`` entry (and each picture inset of the waveform figure) as a layer.

    This is the hook for layered exports (SVG/Visio) and for regenerating one
    picture in place: replace the layer by id, keep its box.
    """
    from .artwork_waveform import waveform_layers
    layers = []
    for item in figure_images.safe_items(table):
        note = read_provenance(base_dir, item["source"]) or {}
        layers.append({"figure": "circuit", "id": item["id"], "name": item.get("name", ""), "from": item["from"], "to": item["to"],
                       "source": item["source"], "mono_source": item["mono_source"],
                       "origin": note.get("origin", "unknown"), "model": note.get("model"),
                       "raw": note.get("raw"), "foreground": item.get("foreground", True)})
    return layers + waveform_layers(table, base_dir)


# ---------------------------------------------------------------------------
# 4. Truth lock
# ---------------------------------------------------------------------------

DECORATION_SECTIONS = ("images", "regions", "annotations", "callouts")


def truth_fingerprint(table: dict[str, Any]) -> str:
    """SHA-256 of everything an artwork edit must leave alone (all but the decoration sections)."""
    payload = {k: v for k, v in table.items() if k not in DECORATION_SECTIONS}
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# ---------------------------------------------------------------------------
# 5. Geometry: boxes, slots and conflicts
# ---------------------------------------------------------------------------

# A picture may touch a neighbour's box by this much (printed cm) before it counts as
# covering it: arrows usually start right at a picture's edge.
COVER_TOLERANCE_CM = 0.04
# Default gap between a picture and the object it is placed beside (table units).
NEAR_GAP = 0.5
SIDES = ("left", "right", "top", "bottom")
SCALE_SHRINK_NOTE = 0.10     # report when a placement shrinks the whole figure by more than 10 %


def _require_circuit(table: dict[str, Any]) -> None:
    if (not isinstance(table, dict) or table.get("kind") not in (None, "circuit")
            or ("links" in table and "elements" not in table)
            or not {"elements", "modules", "blocks", "images", "wires", "annotations"}.intersection(table)):
        raise ArtworkGuardError("第一阶段只支持电路图和方框场景图（Fig. 1）上的素材；控制框图请先用主 MCP 的 apply_paper_look。")


def fit_aspect_box(center, max_w: float, max_h: float, pixel_size) -> tuple[list[float], list[float]]:
    """The largest box with the picture's aspect ratio inside max_w x max_h around ``center``."""
    if not (isinstance(max_w, (int, float)) and isinstance(max_h, (int, float))) or max_w <= 0 or max_h <= 0:
        raise ArtworkGuardError("max_w 和 max_h 必须为正数。")
    pw, ph = int(pixel_size[0]), int(pixel_size[1])
    if pw <= 0 or ph <= 0:
        raise ArtworkGuardError(f"非法 pixel_size：{pixel_size}")
    aspect = pw / ph
    w, h = (max_h * aspect, max_h) if max_w / max_h > aspect else (max_w, max_w / aspect)
    cx, cy = float(center[0]), float(center[1])
    return [round(cx - w / 2, 3), round(cy - h / 2, 3)], [round(cx + w / 2, 3), round(cy + h / 2, 3)]


def _check(table: dict[str, Any], profile_name: str | None):
    """Use the same fitted, assembled view as emit(), keeping the authored table untouched."""
    from .figure_style import paper_profile
    from .layout import Layout
    from .profiles import get_profile
    from .validate import check_with_assembly
    prof = get_profile(profile_name or table.get("profile") or "ieee-double")
    layout = Layout.from_dict(table)
    report, assembly = check_with_assembly(layout, prof)
    if report.ok:
        prof = paper_profile(prof, layout.extra)
    return assembly.view if assembly else layout, prof, report, assembly


def _arc_points(center, radius, start, end):
    """Flatten only for intersection tests, chord error at most 0.0005 printed cm."""
    sweep = end - start
    n = max(1, math.ceil(abs(sweep) * math.sqrt(radius / .004)))
    for k in range(n + 1):
        a = start + sweep * k / n
        yield (center[0] + radius * math.cos(a), center[1] + radius * math.sin(a))


def _wire_segments(layout, scale):
    from .emit import HOP_R, _hop_carriers, wire_geometry
    from .geometry import scaled

    carriers = _hop_carriers(layout)
    for i, wire in enumerate(layout.wires):
        if len(wire) < 2:
            continue
        runs, jumps = wire_geometry(wire, layout.hops, scale, carriers)
        paths = [[scaled(p, scale) for p in run] for run in runs]
        for start, a0, a1 in jumps:
            x, y = scaled(start, scale)
            angle = math.radians(a0)
            center = (x - HOP_R * math.cos(angle), y - HOP_R * math.sin(angle))
            paths.append(list(_arc_points(center, HOP_R, angle, math.radians(a1))))
        for path in paths:
            for p, q in zip(path, path[1:]):
                yield f"导线 wires[{i}]", p, q


def _frame_outline(frame, scale):
    """Use the same printed radius as emit, also at inward turns of a stepped outline."""
    from .geometry import box_decoration, region_rect
    from .validate import _frame_edges

    points = [p for p, _ in _frame_edges(frame, scale)]
    radius = box_decoration(region_rect(frame, scale), frame.corner_radius, frame.shadow, scale)["radius_cm"]
    if not radius:
        return points
    outline = []
    for prev, point, nxt in zip(points[-1:] + points[:-1], points, points[1:] + points[:1]):
        x, y = point
        # The validated contour is rectilinear. Each turn cuts the two incident
        # segments back by the radius, including turns into a cutout.
        a = math.atan2(prev[1] - y, prev[0] - x)
        b = math.atan2(nxt[1] - y, nxt[0] - x)
        sweep = math.remainder(a - b, math.tau)
        if not math.isclose(abs(sweep), math.pi / 2):
            outline.append(point)
            continue
        center = (x + radius * (math.cos(a) + math.cos(b)), y + radius * (math.sin(a) + math.sin(b)))
        start = b + math.pi
        outline.extend(_arc_points(center, radius, start, start + sweep))
    return outline


def _visible_frame_edges(regions, scale, inside):
    """Walk the painted sheets front to back, including the cutouts in a stack."""
    from .geometry import Box, scaled
    from .validate import _inside_poly

    for frame in reversed(regions):
        outline = _frame_outline(frame, scale)
        for dx, dy, fill in [(0, 0, frame.fill), *frame.layers]:
            x, y = scaled((dx, dy), scale)
            local = Box(inside.x0 - x, inside.y0 - y, inside.x1 - x, inside.y1 - y)
            if any(local.hits_segment(p, q) for p, q in zip(outline, outline[1:] + outline[:1])):
                yield f"框 {frame.id or frame.name} 的边线"
            elif fill != "none" and _inside_poly(local, outline):
                # No boundary enters the box, so its centre determines coverage.
                return


def _image_conflicts(checked) -> dict[str, list[str]]:
    """Check all picture layers against the visible drawing once per transaction."""
    from .blocks import safe_blocks
    from .geometry import (Box, annotation_box, block_rect, block_text_box, callout_shape, callout_label_box,
                           footprint, image_box, region_label_box, scaled, wave_symbol)
    from .glyphs import glyphs
    from .meters import extent as meter_extent, placed
    from .regions import safe_regions
    from .source_waves import symbols as wave_symbols
    from .validate import _inside_poly, _outline

    layout, prof, report, assembly = checked
    scale = report.scale
    images = {item["id"]: image_box(item, scale) for item in figure_images.safe_items(layout.extra)}
    if not images:
        return {}
    boxes, segments, polygons = [], [], []
    if assembly:
        for ident in assembly.collapsed:
            x0, y0, x1, y1 = assembly.frames[ident]
            boxes.append((f"模块 {ident}", Box(x0 * scale.x, y0 * scale.y, x1 * scale.x, y1 * scale.y)))
    for el in layout.elements:
        fp = footprint(el, scale, prof)
        boxes += [(f"器件 {el.id}", b) for b in fp.bodies + fp.labels]
        if "source_wave" in fp.extra:
            boxes.append((f"器件 {el.id} 的波形", fp.extra["source_wave"]["box"]))
        segments += [(f"器件 {el.id} 的引线", p, q) for p, q in fp.leads]
    segments.extend(_wire_segments(layout, scale))
    for i, w in enumerate(wave_symbols(layout)):
        if w:
            boxes.append((f"波形 wave_symbols[{i}]", wave_symbol(scaled(w["at"], scale), w["wave"], w["scale"])[1]))
    for meter in placed(layout, scale, prof):
        if meter:
            boxes.append((f"测量标记 meters[{meter[0]}]", meter_extent(meter[3], label=True)))
    for i, glyph in enumerate(glyphs(layout)):
        a, b = scaled(glyph["from"], scale), scaled(glyph["to"], scale)
        boxes.append((f"图标 glyphs[{i}]", Box(min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))))
    for b in safe_blocks(layout):
        boxes.append((f"方块 {b.id}", block_rect(b, scale)))
        if (label := block_text_box(b, scale, prof)) is not None:
            boxes.append((f"方块 {b.id} 的文字", label))
    for i, a in enumerate(layout.annotations):
        boxes.append((f"文字 {a.text!r} (annotations[{i}])", annotation_box(a, scale, prof)))
    regions, callouts = safe_regions(layout, scale, prof)
    for r in regions:
        if (label := region_label_box(r, scale, prof)) is not None:
            boxes.append((f"框 {r.id or r.name} 的标题", label))
    for c in callouts:
        name = f"箭头 {c.name}"
        segments += [(name, p, q) for p, q in _outline(c, scale)]
        if c.style == "block":
            polygons.append((name, callout_shape(c, scale)))
        if (label := callout_label_box(c, scale, prof)) is not None:
            boxes.append((name + " 的文字", label))

    conflicts = {}
    for ident, box in images.items():
        # Keep a nonempty interior even for a small picture at a reduced print scale.
        pad = min(COVER_TOLERANCE_CM, (box.x1 - box.x0) / 4, (box.y1 - box.y0) / 4)
        inside = Box(box.x0 + pad, box.y0 + pad, box.x1 - pad, box.y1 - pad)
        hits = [name for name, other in boxes if inside.overlaps(other)]
        hits += [name for name, p, q in segments if inside.hits_segment(p, q)]
        hits.extend(_visible_frame_edges(regions, scale, inside))
        hits += [name for name, outline in polygons if _inside_poly(inside, outline)]
        hits += [f"图片 {key}" for key, other in images.items() if key != ident and inside.overlaps(other)]
        conflicts[ident] = list(dict.fromkeys(hits))
    return conflicts


def image_conflicts(table: dict[str, Any], image_id: str, profile_name: str | None = None) -> list[str]:
    """What the placed picture covers, and frames whose edge it straddles."""
    return _image_conflicts(_check(table, profile_name)).get(image_id, [])


def _object_box(table: dict[str, Any], target: str, profile_name: str | None):
    """Box (table units) of ``block:<id>``, ``region:<id>``, ``image:<id>`` or an element id."""
    from .blocks import safe_blocks
    from .geometry import Box, footprint
    from .regions import safe_regions
    layout, prof, rep, _ = _check(table, profile_name)
    s = rep.scale
    kind, _, ident = target.partition(":") if ":" in target else ("element", "", target)
    if kind == "block":
        for b in safe_blocks(layout):
            if b.id == ident:
                return Box(b.x0, b.y0, b.x1, b.y1)
    elif kind == "region":
        for r in safe_regions(layout, s, prof)[0]:
            if ident in (r.id, r.label):
                return Box(r.x0, r.y0, r.x1, r.y1)
    elif kind == "image":
        for item in figure_images.safe_items(table):
            if item["id"] == ident:
                return Box(*item["from"], *item["to"])
    elif kind == "element":
        for el in layout.elements:
            if el.id == ident:
                fp = footprint(el, s, prof)
                parts = (fp.bodies + fp.labels) or [Box(p[0] * s.x, p[1] * s.y, p[0] * s.x, p[1] * s.y)
                                                    for p in el.pins.values()]
                return Box(min(b.x0 for b in parts) / s.x, min(b.y0 for b in parts) / s.y,
                           max(b.x1 for b in parts) / s.x, max(b.y1 for b in parts) / s.y)
    raise ArtworkGuardError(f"找不到 near 目标 {target!r}；可用 block:<id>、region:<id>、image:<id> 或器件编号。")


def drawn_bounds(table: dict[str, Any], profile_name: str | None = None) -> tuple[float, float, float, float]:
    """Everything drawn, in table units."""
    from .validate import extent
    layout, prof, rep, _ = _check(table, profile_name)
    try:
        box = extent(layout, rep.scale, prof)
    except ValueError:      # min() of an empty drawing
        return (0.0, 0.0, 10.0, 6.0)
    return (box.x0 / rep.scale.x, box.y0 / rep.scale.y, box.x1 / rep.scale.x, box.y1 / rep.scale.y)


def suggest_slots(doc_path: Path, *, aspect_ratio: float = 1.0, profile_name: str | None = None) -> dict[str, Any]:
    """Three free frames outside the drawing (right, left, below) with an aspect-locked picture box."""
    table = json.loads(Path(doc_path).read_text(encoding="utf-8"))
    _require_circuit(table)
    if not isinstance(aspect_ratio, (int, float)) or not 0.1 <= aspect_ratio <= 10:
        raise ArtworkGuardError("aspect_ratio 需要在 0.1..10 之间（取 generate_artwork 返回的 quality_audit.aspect_ratio）。")
    x0, y0, x1, y1 = drawn_bounds(table, profile_name)
    span_y = max(y1 - y0, 4.0)
    card_w = round(max(3.6, min(5.2, span_y * 0.7)), 2)
    card_h = round(min(span_y, 5.4), 2)
    gap = 1.2

    def slot(slot_id: str, rx0: float, ry0: float, rx1: float, ry1: float) -> dict[str, Any]:
        cx, cy = round((rx0 + rx1) / 2, 3), round(ry0 + (ry1 - ry0) * 0.56, 3)
        max_w, max_h = round((rx1 - rx0) * 0.68, 3), round((ry1 - ry0) * 0.60, 3)
        img_from, img_to = fit_aspect_box((cx, cy), max_w, max_h, [int(aspect_ratio * 1000), 1000])
        return {"slot_id": slot_id,
                "region": {"from": [round(rx0, 2), round(ry0, 2)], "to": [round(rx1, 2), round(ry1, 2)]},
                "image_center": [cx, cy], "image_max_size": [max_w, max_h],
                "image_box": {"from": img_from, "to": img_to},
                "caption_at": [cx, round(ry0 + (ry1 - ry0) * 0.13, 2)]}

    mid = (y0 + y1) / 2
    return {
        "existing_bounds": [round(v, 2) for v in (x0, y0, x1, y1)],
        "recommended_slots": [
            slot("right_hardware", x1 + gap, mid - card_h / 2, x1 + gap + card_w, mid + card_h / 2),
            slot("left_source", x0 - gap - card_w, mid - card_h / 2, x0 - gap, mid + card_h / 2),
            slot("below_right", x1 - card_w, y0 - gap - card_h, x1, y0 - gap),
        ],
        "guidance": ("图片放在虚线框内、主回路外侧；也可以用 place_artwork 的 placement.near 把图片放在某个方块/框/器件旁边，"
                     "程序算坐标。"),
    }


# ---------------------------------------------------------------------------
# 6. Transactional placement
# ---------------------------------------------------------------------------

def _check_mono(data: bytes) -> None:
    """Test visible pixels, allowing transparent or genuinely grayscale source reuse."""
    image = _decode_image(data)
    from PIL import ImageChops

    red, green, blue, alpha = image.split()
    delta = ImageChops.lighter(ImageChops.difference(red, green), ImageChops.difference(red, blue))
    if ImageChops.darker(delta, alpha).getbbox():
        raise ArtworkGuardError("mono_source 含有可见彩色像素，请换用黑白素材。")


def _verified_asset(asset: Any, base_dir: Path) -> dict[str, Any]:
    """Re-read both PNGs: hashes must match their names, sizes must agree."""
    if not isinstance(asset, dict):
        raise ArtworkGuardError("asset 需要是 generate_artwork 返回的 asset 对象。")
    try:
        color = figure_images.read(asset.get("source"), base_dir)
        mono = figure_images.read(asset.get("mono_source"), base_dir)
    except (ValueError, OSError) as exc:
        raise ArtworkGuardError(f"素材文件无效：{exc}") from None
    size = list(figure_images.png_size(color))
    if list(figure_images.png_size(mono)) != size:
        raise ArtworkGuardError("素材的彩色版和黑白版尺寸不一致。")
    _check_mono(mono)
    name = asset.get("name") if isinstance(asset.get("name"), str) and asset["name"].strip() else "Artwork"
    return {"name": name[:120], "source": asset["source"], "mono_source": asset["mono_source"], "pixel_size": size}


def _region_encloses_parts(region: dict[str, Any], checked) -> list[str]:
    """Check visible component pins and body centres, including compiled module parts."""
    from .geometry import Box, footprint, region_rect, scaled
    from .regions import parse_region, point_in_outline, RegionError

    layout, prof, report, assembly = checked
    scale = report.scale
    try:
        frame = parse_region(region, 0, layout, scale, prof)
    except RegionError:
        return []  # The native checker reports malformed frame fields.
    targets = {}
    for el in layout.elements:
        targets[el.id] = [scaled(p, scale) for p in el.pins.values()]
        targets[el.id].extend(((b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2)
                              for b in footprint(el, scale, prof).bodies)
    if assembly:
        for ident in assembly.collapsed:
            box = Box(*assembly.frames[ident])
            targets[ident] = [scaled(((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2), scale)]
    enclosed = []
    for k in range(len(frame.layers) + 1):
        rect = region_rect(frame, scale, k)
        outline = frame.outline((rect.x0, rect.y0, rect.x1, rect.y1))
        for ident, points in targets.items():
            if any(point_in_outline(p, outline) if outline else rect.contains(p) for p in points):
                enclosed.append(ident)
    return list(dict.fromkeys(enclosed))


def _placement_box(placement: dict[str, Any], asset: dict[str, Any], table: dict[str, Any],
                   profile_name: str | None) -> tuple[str, list[float], list[float]]:
    pixel = asset["pixel_size"]
    if "replace" in placement:
        old = next((i for i in figure_images.safe_items(table) if i["id"] == placement["replace"]), None)
        if old is None:
            raise ArtworkGuardError(f"replace 指向的图片 {placement['replace']!r} 不存在。")
        # image_box fits each bitmap to this rectangle at print scale. Saving that fit
        # as the next rectangle would shrink the slot with every aspect-ratio change.
        return old["id"], old["from"], old["to"]
    ident = placement.get("id")
    if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ident):
        raise ArtworkGuardError("placement.id 需要是字母开头的标识，如 img_pv。")
    if any(i["id"] == ident for i in figure_images.safe_items(table)):
        raise ArtworkGuardError(f"图片 {ident} 已存在；换掉它请用 placement={{\"replace\": \"{ident}\"}}，位置和大小不变。")
    if "near" in placement:
        side = placement.get("side", "right")
        if side not in SIDES:
            raise ArtworkGuardError(f"placement.side 只能是 {', '.join(SIDES)}。")
        gap = float(placement.get("gap", NEAR_GAP))
        target = _object_box(table, str(placement["near"]), profile_name)
        frm, to = fit_aspect_box((0, 0), float(placement["max_w"]), float(placement["max_h"]), pixel)
        w, h = to[0] - frm[0], to[1] - frm[1]
        tx, ty = (target.x0 + target.x1) / 2, (target.y0 + target.y1) / 2
        cx, cy = {"right": (target.x1 + gap + w / 2, ty), "left": (target.x0 - gap - w / 2, ty),
                  "top": (tx, target.y1 + gap + h / 2), "bottom": (tx, target.y0 - gap - h / 2)}[side]
        frm, to = fit_aspect_box((cx, cy), w, h, pixel)
        return ident, frm, to
    if "center" in placement:
        frm, to = fit_aspect_box(tuple(placement["center"]), float(placement["max_w"]), float(placement["max_h"]), pixel)
        return ident, frm, to
    if "from" in placement and "to" in placement:
        bx = abs(float(placement["to"][0]) - float(placement["from"][0]))
        by = abs(float(placement["to"][1]) - float(placement["from"][1]))
        target_ar, actual_ar = pixel[0] / pixel[1], bx / max(by, 1e-6)
        if abs(actual_ar - target_ar) / target_ar > 0.08:
            raise ArtworkGuardError(
                f"图片放置框纵横比（{actual_ar:.2f}）与素材原始纵横比（{target_ar:.2f}）偏差超过 8%，"
                "请改传 placement={id, center, max_w, max_h} 或 {id, near, side, max_w, max_h}。")
        return ident, [float(v) for v in placement["from"]], [float(v) for v in placement["to"]]
    raise ArtworkGuardError("placement 需提供 {id, near, side, max_w, max_h}、{id, center, max_w, max_h}、"
                            "等比例的 {id, from, to}，或 {replace: 已有图片 id}。")


def validate_document(table: dict[str, Any], doc_path: Path, profile_name: str | None = None) -> dict[str, Any]:
    """The native checker, plus the expanded control view at the new scale."""
    return _validation(_check(table, profile_name), doc_path)


def _validation(checked, doc_path: Path) -> dict[str, Any]:
    layout, prof, rep, _ = checked
    errors = [f"{i.code}: {i.message}" for i in rep.errors]
    warnings = [f"{i.code}: {i.message}" for i in rep.issues if i.level == "warning"]
    view = layout.extra.get("control_view")
    if isinstance(view, dict) and view.get("display") == "expanded":
        try:
            from .control_view import prepare
            prepare(layout, prof, rep.scale, Path(doc_path).parent)
        except Exception as exc:     # any failure to draw the expanded controller blocks the edit
            errors.append(f"control_view-scale-collapse: {exc}")
    return {"errors": errors, "warnings": warnings, "scale_cm_per_unit": round(rep.scale.x, 4), "profile": prof.name}


def _warning_key(message: str) -> str:
    # Printed distances vary with scale. Keep IDs, pin numbers and section indices intact.
    return re.sub(r"(?<![\w.])-?\d+(?:\.\d+)?(?=\s*(?:cm|mm|pt)\b)", "#", message)


def place_artwork_transactional(
    doc_path: Path,
    *,
    asset: dict[str, Any] | None = None,
    placement: dict[str, Any] | None = None,
    region: dict[str, Any] | None = None,
    caption: dict[str, Any] | None = None,
    callouts: list[dict[str, Any]] | None = None,
    profile_name: str | None = None,
    strict_warnings: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Add one picture (and its frame, caption, arrows) or replace a picture in place, all or nothing."""
    doc_path = Path(doc_path)
    if not doc_path.is_file():
        raise ArtworkGuardError(f"目标图纸文件不存在：{doc_path}")
    original_bytes = doc_path.read_bytes()
    original = json.loads(original_bytes)
    _require_circuit(original)
    before_hash = truth_fingerprint(original)
    original_view = _check(original, profile_name)
    before = _validation(original_view, doc_path)
    updated = deepcopy(original)
    image_id = None

    if region is not None:
        if not isinstance(region, dict):
            raise ArtworkGuardError("region 需要是对象。")
        if region.get("fit") or region.get("members"):
            raise ArtworkGuardError("围住电路器件的框请用主 MCP quick_edit 的 add_region（fit: members）；这里只画素材框。")
        enclosed = _region_encloses_parts(region, original_view)
        if enclosed:
            raise ArtworkGuardError(f"region 围住了电路器件 {', '.join(enclosed[:6])}；器件框由 quick_edit add_region 生成，"
                                    "素材框只能画在器件外面。")
        old = next((r for r in updated.get("regions", []) if region.get("id") and r.get("id") == region.get("id")), None)
        if old is not None and (old.get("fit") or old.get("members") or _region_encloses_parts(old, original_view)):
            raise ArtworkGuardError(f"框 {region.get('id')} 是器件框，不能在这里替换。")
        frame = {"corner_radius": 0.18, "border": "dashed", **deepcopy(region)}
        updated["regions"] = [r for r in updated.get("regions", []) if not frame.get("id") or r.get("id") != frame.get("id")]
        updated["regions"].append(frame)

    if asset is not None or placement is not None:
        if asset is None or placement is None:
            raise ArtworkGuardError("放图片需要同时给 asset 和 placement。")
        if not isinstance(placement, dict):
            raise ArtworkGuardError("placement 需要是对象。")
        checked = _verified_asset(asset, doc_path.parent)
        image_id, frm, to = _placement_box(placement, checked, updated, profile_name)
        old = next((i for i in updated.get("images", []) if i.get("id") == image_id), {})
        entry = {"id": image_id, **checked, "from": frm, "to": to,
                 "foreground": bool(placement.get("foreground", old.get("foreground", True)))}
        updated["images"] = [entry if i.get("id") == image_id else i for i in updated.get("images", [])]
        if not old:
            updated["images"].append(entry)

    if caption is not None:
        if not isinstance(caption, dict):
            raise ArtworkGuardError("caption 需要是 {at, text} 对象。")
        updated["annotations"] = list(updated.get("annotations", [])) + [deepcopy(caption)]

    if callouts:
        if not isinstance(callouts, list) or not all(isinstance(c, dict) for c in callouts):
            raise ArtworkGuardError("callouts 需要是箭头对象列表。")
        new_ids = {c.get("id") for c in callouts if c.get("id")}
        updated["callouts"] = [c for c in updated.get("callouts", []) if c.get("id") not in new_ids] + deepcopy(callouts)

    after_hash = truth_fingerprint(updated)
    if after_hash != before_hash:
        raise TruthLockError("真值锁触发：本次操作改到了素材、框、文字、箭头以外的内容，已放弃。")

    try:
        updated_view = _check(updated, profile_name)
        report = _validation(updated_view, doc_path)
    except (ValueError, KeyError, TypeError) as exc:
        report = {"errors": [f"bad-table: {exc}"], "warnings": [], "scale_cm_per_unit": None, "profile": None}
    if not report["errors"]:
        # Check the layers that will remain on disk. A broken old layer may itself be replaced.
        for item in figure_images.safe_items(updated_view[0].extra):
            if item["id"] == image_id:
                continue  # Both files were checked before computing the placement.
            try:
                if _verified_asset(item, doc_path.parent)["pixel_size"] != item["pixel_size"]:
                    raise ArtworkGuardError("图片像素尺寸与图纸记录不符。")
            except ArtworkGuardError as exc:
                report["errors"].append(f"image-asset: 图片 {item['id']} {exc}")
        # Adding a caption, a frame or a second image can also cover an existing picture.
        # Unrelated pre-existing overlaps must not prevent the user repairing one layer.
        previous = _image_conflicts(original_view) if not before["errors"] else {}
        for ident, hits in _image_conflicts(updated_view).items():
            for what in hits:
                if ident == image_id or what not in previous.get(ident, ()):
                    report["errors"].append(f"image-covers: 图片 {ident} 压住了{what}")
    known = Counter(map(_warning_key, before["warnings"]))
    report["new_warnings"] = []
    for warning in report["warnings"]:
        key = _warning_key(warning)
        if known[key]:
            known[key] -= 1
        else:
            report["new_warnings"].append(warning)
    ok = not report["errors"] and (not strict_warnings or not report["new_warnings"])
    notes = []
    if ok and before["scale_cm_per_unit"] and report["scale_cm_per_unit"]:
        shrink = 1 - report["scale_cm_per_unit"] / before["scale_cm_per_unit"]
        if shrink > SCALE_SHRINK_NOTE:
            notes.append(f"整张图因新素材变宽，按栏宽缩小了 {shrink:.0%}（{before['scale_cm_per_unit']} → "
                         f"{report['scale_cm_per_unit']} cm/单位）；嫌字小可把素材放到图内空白处或缩小 max_w。")
    if not ok:
        return {"committed": False, "rolled_back": True, "truth_hash": before_hash, "validation": report,
                "note": "未通过检查，原文件没有改动；按 errors / new_warnings 修正后重试。"}
    if not dry_run:
        _write_json(doc_path, updated, expected=original_bytes)
    return {"committed": not dry_run, "dry_run": dry_run, "rolled_back": False, "truth_hash": after_hash,
            "image_id": image_id, "image_box": next(({"from": i["from"], "to": i["to"]} for i in updated.get("images", [])
                                                    if i.get("id") == image_id), None),
            "validation": report, "notes": notes, "path": str(doc_path)}


# ---------------------------------------------------------------------------
# 7. Preview
# ---------------------------------------------------------------------------

def render_preview(doc_path: Path, out_dir: Path, *, profile_name: str | None = None, mono: bool = False) -> dict[str, Any]:
    """Compile the figure (colour, or the grey print version) to PDF + PNG."""
    from . import pipeline
    from .layout import Layout
    doc_path = Path(doc_path)
    if not doc_path.is_file():
        raise ArtworkGuardError(f"目标图纸文件不存在：{doc_path}")
    table = json.loads(doc_path.read_text(encoding="utf-8"))
    _require_circuit(table)
    prof_name = profile_name or table.get("profile") or "ieee-double"
    if mono:
        for item in figure_images.safe_items(table):
            _check_mono(figure_images.read(item["mono_source"], doc_path.parent))
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{doc_path.stem}{'_mono' if mono else ''}"
    try:
        res = pipeline.render(Layout.from_dict(table), prof_name, out_dir, stem, formats=("pdf", "png"),
                              mono=mono, base_dir=doc_path.parent)
    except pipeline.LayoutRejected as exc:
        raise ArtworkGuardError(f"渲染前校验未通过：{exc}") from None
    return {"profile": prof_name, "mono": mono, "truth_hash": truth_fingerprint(table),
            "pdf_path": str(res.files.get("pdf")) if res.files.get("pdf") else None,
            "png_path": str(res.files.get("png")) if res.files.get("png") else None,
            "layers": artwork_layers(table, doc_path.parent)}
