"""Standalone stdio MCP server for AI hardware/scene pictures in paper figures.

Kept apart from the main ``circuit-drawer-mcp`` server so the tool list the
outside model sees during contest runs does not change:

    python -m circuit_drawer.artwork_mcp --workspace <drawing folder>

``register_artwork_tools(server, workspace_root, output_dir)`` adds the same
eight tools to any MCPServer when the owner decides to merge them.
"""
from __future__ import annotations

import argparse
import base64
import functools
import json
from pathlib import Path
from typing import Annotated, Any, Callable, Literal

from mcp.types import CallToolResult, ImageContent, TextContent

from . import artwork_polish as ap
from . import artwork_waveform as aw
from .artwork_backends import ImageBackend, backend_from_env, image_mime

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_SOURCE_BYTES = 16 * 1024 * 1024

ARTWORK_MCP_INSTRUCTIONS = (
    "Circuit_Drawer artwork tools: AI pictures of physical hardware for paper figures.\n"
    "1. Image models draw ONLY isolated hardware / energy-scene pictures (generate_artwork). Circuits, symbols, "
    "blocks, arrows, text, formulas and waveform curves stay native vector drawing; requests for them are refused.\n"
    "2. Build the figure itself (blocks, arrows, frames around parts) with the main circuit-drawer MCP; save it; "
    "then add pictures here with place_artwork. Prefer placement {id, near, side, max_w, max_h} so the program "
    "computes coordinates; suggest_artwork_slots lists free frames outside the drawing.\n"
    "3. A placement may change only images, regions, annotations and callouts; it is refused if the picture covers "
    "a part, wire, block, text or arrow, straddles a frame edge, or if a frame written here encloses circuit parts.\n"
    "4. To regenerate one picture without moving anything: generate_artwork again, then place_artwork with "
    "placement {replace: <image id>}. To re-cut a picture offline, pass its raw_source as source_image_path.\n"
    "5. Always call render_artwork_preview (colour and mono=true) and look at the result before showing it.\n"
    "6. Waveform figures: place_waveform_artwork puts a small hardware picture inside one channel's axis where no "
    "trace, note, tick or other inset is drawn (placement {id, auto: true}); suggest_waveform_artwork_slots lists the "
    "free spots per axis; render_waveform_artwork_preview shows the result. Only waveform.insets changes."
)


def _resolve(root: Path, raw_path: str, what: str) -> Path:
    """A path inside the workspace (relative, or absolute but inside)."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ap.ArtworkGuardError(f"{what} 需要是工作区内的路径。")
    root = root.resolve()
    candidate = Path(raw_path)
    target = (candidate if candidate.is_absolute() else root / candidate).resolve()
    if not target.is_relative_to(root):
        raise ap.ArtworkGuardError(f"{what} 超出工作区范围：{raw_path}")
    return target


def _read_image(root: Path, raw_path: str, what: str) -> tuple[Path, bytes]:
    path = _resolve(root, raw_path, what)
    if not path.is_file():
        raise ap.ArtworkGuardError(f"{what} 不存在：{raw_path}")
    if path.stat().st_size > MAX_SOURCE_BYTES:
        raise ap.ArtworkGuardError(f"{what} 超过 16 MiB。")
    data = path.read_bytes()
    if image_mime(data) is None:
        raise ap.ArtworkGuardError(f"{what} 不是 PNG、JPEG 或 WebP 图片。")
    return path, data


def _error_text(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    if not isinstance(exc, (ValueError, OSError)):
        return f"程序内部错误（{type(exc).__name__}: {text}）"
    return text[:4000]


def register_artwork_tools(server: Any, workspace_root: Path, output_dir: Path,
                           backend_factory: Callable[[str | None], ImageBackend] | None = None) -> None:
    """Register the eight artwork tools.  ``backend_factory(model)`` defaults to the environment's backend."""
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    root = Path(workspace_root).resolve()
    make_backend = backend_factory or (lambda model: backend_from_env(model))
    read_only = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
    writes = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
    calls_out = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)

    def tool(annotations: ToolAnnotations):
        def decorate(fn):
            @functools.wraps(fn)
            def wrapped(*args, **kwargs):
                try:
                    return fn(*args, **kwargs)
                except Exception as exc:
                    raise ToolError(_error_text(exc)) from None
            return server.tool(annotations=annotations)(wrapped)
        return decorate

    @tool(read_only)
    def artwork_guide() -> dict[str, Any]:
        """Workflow, style presets and the rules every artwork call is checked against."""
        return {
            "first": "场景图（论文图 1）默认由你自己画：用主 MCP 的 scene_figure_guide 和 draw_scene_figure，矢量、可改、不收费。"
                     "generate_artwork 会调用收费的图像生成服务，只在用户点名要生成图片时用。",
            "workflow": [
                "1. Main MCP: build and save the figure (blocks, arrows, frames around parts).",
                "2. generate_artwork(subject, name, role, preset) -> asset (transparent PNG + grey copy) and raw_source.",
                "3. place_artwork(target_path, asset, placement={id, near: 'block:<id>', side, max_w, max_h}, "
                "region?, caption?, callouts?) -> all-or-nothing edit.",
                "4. render_artwork_preview(target_path) and render_artwork_preview(target_path, mono=true); look at both.",
                "5. Regenerate one picture: generate_artwork, then place_artwork(asset, placement={replace: <id>}).",
                "6. Waveform figure: place_waveform_artwork(target_path, asset, placement={id, auto: true, channel?}) "
                "-> render_waveform_artwork_preview (colour and mono). If no spot is free, pass row_cm to make the axes "
                "taller, or a smaller max_width_cm.",
            ],
            "presets": {k: v["summary"] for k, v in ap.ARTWORK_PRESETS.items()},
            "roles": list(ap.ARTWORK_ROLES),
            "placement_forms": {
                "near": "{id, near: 'block:<id>'|'region:<id>'|'image:<id>'|<element id>, side: left|right|top|bottom, "
                        "gap (table units, default 0.5), max_w, max_h}",
                "center": "{id, center: [x, y], max_w, max_h}",
                "box": "{id, from, to} with the picture's aspect ratio (within 8 %)",
                "replace": "{replace: <existing image id>} keeps that layer's box and id",
                "waveform_auto": "{id, auto: true, channel?, min_width_cm?, max_width_cm?, prefer?} (place_waveform_artwork)",
                "waveform_slot": "{id, channel, at: [u, v], width_cm} as returned by suggest_waveform_artwork_slots",
                "waveform_replace": "{replace: <image inset id>} keeps its centre, never grows past its box",
            },
            "hard_constraints": [
                "Image models draw hardware and scene pictures only; schematics, block diagrams, formulas and curves are refused.",
                "Only images, regions, annotations and callouts may change (truth fingerprint over the rest of the table).",
                "A picture may not cover parts, wires, blocks, text, arrows or other pictures, nor straddle a frame edge.",
                "Frames written here may not enclose circuit parts; frames around parts come from quick_edit add_region.",
                "The native checker must pass with no new warnings before anything is written.",
                f"Waveform pictures keep {aw.CLEAR_CM:g} cm clear of every trace, note, time tick and inset at the "
                "printed width; only waveform.insets changes (plus an explicit plot_style that keeps the look, the first time).",
            ],
        }

    @tool(calls_out)
    def generate_artwork(
        subject: str,
        name: str,
        role: Literal["hardware", "scene", "inset"] = "hardware",
        preset: Literal["ieee-editorial", "ieee-morandi", "ieee-mono-ready"] = "ieee-editorial",
        target_dir: str = ".",
        model: str | None = None,
        source_image_path: str | None = None,
        reference_image_path: str | None = None,
        clean_interior_holes: bool = False,
        hole_seeds: list[list[float]] | None = None,
        remember: bool = False,
        owner_asked: bool = False,
    ) -> dict[str, Any]:
        """Generate one hardware/scene picture (or import one) and store it beside the drawing.

        Calling the image service costs the owner money for every picture. A scene figure is drawn by yourself
        with draw_scene_figure of the main server; call the service only when the owner asked for a generated
        picture in so many words, and say so with owner_asked=true. Importing a file is free and needs no flag.

        The prompt is fixed by the server from subject + role + preset. The service and key are the
        ones the person configured; ``model`` may only name another model of that service.
        ``source_image_path`` imports a workspace image instead of calling the service (a previous
        ``raw_source`` re-cuts offline and keeps its AI origin). ``reference_image_path`` (workspace
        image) asks the model to match its style. Choose one of the two paths. Set target_dir to
        the drawing folder. Returned raw_source and provenance are relative to the workspace.
        White pockets stay opaque unless ``hole_seeds``
        ([x, y] fractions, top-left 0,0) point at them. Returns ``asset`` for place_artwork.
        """
        dest = _resolve(root, target_dir, "target_dir")
        for folder in (ap.RAW_DIR, "figure-assets"):
            directory = _resolve(dest, folder, folder)
            if directory.exists() and not directory.is_dir():
                raise ap.ArtworkGuardError(f"{folder} 需要是目录。")
        source_bytes = source_label = source_base = reference = None
        if source_image_path is not None:
            src_path, source_bytes = _read_image(root, source_image_path, "source_image_path")
            source_base = root
            if src_path.parent.name == ap.RAW_DIR and src_path.parent != root:
                source_base = src_path.parent.parent
            source_label = src_path.relative_to(source_base).as_posix()
        if reference_image_path is not None:
            _, reference = _read_image(root, reference_image_path, "reference_image_path")
        backend = None
        if source_bytes is None:
            ap.build_locked_prompt(subject, role=role, preset=preset)   # refuse before touching the network
            if not owner_asked:
                raise ap.ArtworkGuardError(
                    "这一步会调用收费的图像生成服务。场景图请自己画：主 MCP 的 scene_figure_guide 和 draw_scene_figure。"
                    "用户点名要生成图片时，再传 owner_asked=true；已有图片用 source_image_path 导入，不收费")
            backend = make_backend(model)
        dest.mkdir(parents=True, exist_ok=True)
        result = ap.generate_artwork(subject=subject, name=name, base_dir=dest, role=role, preset=preset,
                                     backend=backend, source_bytes=source_bytes, source_label=source_label,
                                     source_base_dir=source_base,
                                     reference_bytes=reference, clean_interior_holes=clean_interior_holes,
                                     hole_seeds=hole_seeds, remember=remember)
        # Tool inputs are workspace-relative. The asset itself stays relative to the drawing.
        for key in ("raw_source", "provenance"):
            result[key] = (dest / result[key]).relative_to(root).as_posix()
        return result

    @tool(read_only)
    def suggest_artwork_slots(target_path: str, aspect_ratio: float = 1.0, profile: str | None = None) -> dict[str, Any]:
        """Three free frames outside the drawing (right, left, below), each with an aspect-locked picture box."""
        return ap.suggest_slots(_resolve(root, target_path, "target_path"), aspect_ratio=aspect_ratio,
                                profile_name=profile)

    @tool(writes)
    def place_artwork(
        target_path: str,
        asset: dict[str, Any] | None = None,
        placement: dict[str, Any] | None = None,
        region: dict[str, Any] | None = None,
        caption: dict[str, Any] | None = None,
        callouts: list[dict[str, Any]] | None = None,
        profile: str | None = None,
        strict_warnings: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Add a picture (with optional frame, caption and arrows) or replace one in place; all or nothing.

        placement: {id, near, side, max_w, max_h} | {id, center, max_w, max_h} | {id, from, to} |
        {replace: <image id>}. Refused without writing if it changes anything but images, regions,
        annotations and callouts, covers a drawn object, straddles a frame edge, encloses circuit
        parts in a new frame, or the native checker reports an error. New warnings block the
        edit by default. Inspect them with dry_run before considering strict_warnings=false.
        """
        return ap.place_artwork_transactional(_resolve(root, target_path, "target_path"), asset=asset,
                                              placement=placement, region=region, caption=caption,
                                              callouts=callouts, profile_name=profile,
                                              strict_warnings=strict_warnings, dry_run=dry_run)

    @tool(writes)
    def render_artwork_preview(
        target_path: str,
        profile: str | None = None,
        mono: bool = False,
        include_image: bool = True,
    ) -> Annotated[CallToolResult, dict[str, Any]]:
        """Compile the figure to PDF + PNG (mono=true: the grey print version) and list its picture layers."""
        target = _resolve(root, target_path, "target_path")
        relative = Path("artwork-previews") / target.parent.relative_to(root)
        out = _resolve(Path(output_dir), str(relative), "artwork-previews")
        result = ap.render_preview(target, out, profile_name=profile, mono=mono)
        content: list[Any] = [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, indent=2))]
        png = Path(result["png_path"]) if result.get("png_path") else None
        if include_image and png and png.is_file() and png.stat().st_size <= MAX_IMAGE_BYTES:
            content.append(ImageContent(type="image", mime_type="image/png",
                                        data=base64.b64encode(png.read_bytes()).decode("ascii")))
        return CallToolResult(content=content, structured_content=result)


    @tool(read_only)
    def suggest_waveform_artwork_slots(
        target_path: str,
        asset: dict[str, Any] | None = None,
        aspect_ratio: float | None = None,
        channel: str | None = None,
        min_width_cm: float = aw.DEFAULT_MIN_W,
        max_width_cm: float = aw.DEFAULT_MAX_W,
        label: str | None = None,
        prefer: Literal["auto", "upper-right", "upper-left", "lower-right", "lower-left"] = "auto",
        row_cm: float | None = None,
        profile: str | None = None,
    ) -> dict[str, Any]:
        """Free spots for a picture inside the waveform figure's axes, best first (one per axis row).

        Give the generated ``asset`` (or an ``aspect_ratio`` width/height). Each slot is
        {channel, at, width_cm, box_cm, clearance_cm, crosses, other_widths} and can be passed to
        place_waveform_artwork as placement {id, channel, at, width_cm}. ``row_cm`` previews taller axes.
        """
        return aw.suggest_waveform_slots(_resolve(root, target_path, "target_path"), asset=asset,
                                         aspect_ratio=aspect_ratio, channel=channel, min_width_cm=min_width_cm,
                                         max_width_cm=max_width_cm, label=label, prefer=prefer, row_cm=row_cm,
                                         profile_name=profile)

    @tool(writes)
    def place_waveform_artwork(
        target_path: str,
        asset: dict[str, Any],
        placement: dict[str, Any],
        label: str | None = None,
        row_cm: float | None = None,
        profile: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Put a hardware picture inside one axis of the waveform figure, or swap one in place; all or nothing.

        placement: {id, auto: true, channel?, min_width_cm?, max_width_cm?, prefer?} | {id, channel, at, width_cm}
        | {replace: <image inset id>}; optional border/background/shadow. ``label`` is a caption under
        the picture (60 characters). Refused without writing if the picture covers a trace, note, time
        tick or another inset at the printed width, or if anything but waveform.insets would change.
        ``row_cm`` makes every axis taller (reported in look_changes).
        """
        return aw.place_waveform_artwork(_resolve(root, target_path, "target_path"), asset=asset,
                                         placement=placement, label=label, row_cm=row_cm,
                                         profile_name=profile, dry_run=dry_run)

    @tool(writes)
    def render_waveform_artwork_preview(
        target_path: str,
        profile: str | None = None,
        mono: bool = False,
        include_image: bool = True,
    ) -> Annotated[CallToolResult, dict[str, Any]]:
        """Compile the waveform figure to PDF + PNG (mono=true: grey traces and grey pictures) with its picture layers."""
        target = _resolve(root, target_path, "target_path")
        relative = Path("artwork-previews") / target.parent.relative_to(root)
        out = _resolve(Path(output_dir), str(relative), "artwork-previews")
        result = aw.render_waveform_preview(target, out, profile_name=profile, mono=mono)
        content: list[Any] = [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, indent=2))]
        png = Path(result["png_path"]) if result.get("png_path") else None
        if include_image and png and png.is_file() and png.stat().st_size <= MAX_IMAGE_BYTES:
            content.append(ImageContent(type="image", mime_type="image/png",
                                        data=base64.b64encode(png.read_bytes()).decode("ascii")))
        return CallToolResult(content=content, structured_content=result)


def create_artwork_server(workspace: Path, output_dir: str | Path = "agent-output",
                          backend_factory: Callable[[str | None], ImageBackend] | None = None) -> Any:
    from mcp.server import MCPServer
    root = Path(workspace).resolve()
    if not root.is_dir():
        raise ValueError(f"Workspace directory does not exist: {root}")
    out = Path(output_dir)
    if not out.is_absolute():
        out = (root / out).resolve()
    server = MCPServer("circuit-drawer-artwork", instructions=ARTWORK_MCP_INSTRUCTIONS)
    register_artwork_tools(server, root, out, backend_factory)
    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Circuit Drawer artwork MCP server (stdio)")
    parser.add_argument("--workspace", required=True, type=Path, help="Folder with the drawing JSON files")
    parser.add_argument("--output-dir", default="agent-output", help="Preview output folder")
    args = parser.parse_args(argv)
    create_artwork_server(args.workspace, args.output_dir).run(transport="stdio")


if __name__ == "__main__":
    main()
