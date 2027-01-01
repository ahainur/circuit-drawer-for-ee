"""One drawing frame references the circuit's existing closed-loop controller.

The reference remains ``closed_loop.control`` (inline table or relative path).
Only the frame id and display state are stored here, never a controller copy.
A circuit without closed_loop may instead name a control diagram in
``control_view.control`` to show it only: it is drawn after the ordinary
control-diagram check and need not be simulatable.
"""
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
import base64
import json
import tempfile

from .blocks import Block, safe_blocks
from .geometry import Box, Scale, block_rect, control_view_origin, has_wide
from .profiles import Profile

KEYS = ("block", "display", "control")
DISPLAYS = ("collapsed", "expanded")
PAD_CM = 0.12  # printed clearance between the controller's ink and its frame


def problems(layout):
    if "control_view" not in layout.extra:
        return []
    cfg = layout.extra["control_view"]
    if cfg == {}:
        return []
    if not isinstance(cfg, dict):
        return ["control_view 必须是对象，填写 block 和 display"]
    unknown = sorted(set(cfg) - set(KEYS))
    if unknown:
        return [f"control_view：未知字段 {', '.join(unknown)}；可用字段 {', '.join(KEYS)}"]
    if not isinstance(cfg.get("block"), str) or not any(b.id == cfg["block"] for b in safe_blocks(layout)):
        return ["control_view.block 须引用本图 blocks 中已有的方框 id"]
    if cfg.get("display", "collapsed") not in DISPLAYS:
        return [f"control_view.display 须为 {', '.join(DISPLAYS)}"]
    loop = layout.extra.get("closed_loop")
    if "control" in cfg:
        if loop is not None:
            return ["control_view.control 只用于没有 closed_loop 的电路；有闭环时方框显示 closed_loop.control"]
        if not (isinstance(cfg["control"], dict) or isinstance(cfg["control"], str) and cfg["control"].strip()):
            return ["control_view.control 填控制框图表的相对路径或表本身"]
        return []
    if not isinstance(loop, dict) or not loop.get("control"):
        return ["control_view 需要 closed_loop.control；先设置闭环控制表，"
                "或用 control_view.control 只展示一张控制框图"]
    return []


def source(layout):
    """The control table reference a control_view draws (closed_loop or display-only)."""
    cfg = layout.extra.get("control_view") or {}
    if isinstance(cfg, dict) and "control" in cfg:
        return cfg["control"]
    return layout.extra["closed_loop"]["control"]


def _display_only(reference, base_dir):
    """A control table that passes the drawing check; no code generation."""
    from .closed_loop import _table
    from .control.check import check
    from .profiles import get_profile
    try:
        raw = _table(reference, base_dir)
    except ValueError as exc:
        raise ValueError(str(exc).replace("closed_loop.control", "control_view.control")) from None
    if raw.get("kind", "control") != "control":
        raise ValueError("control_view.control 必须是控制框图表（kind = control）")
    rep = check(raw, get_profile(str(raw.get("profile") or "ieee-double")))
    if not rep.ok:
        raise ValueError("control_view.control：控制表未通过检查：" + "；".join(rep.errors[:5]))
    return raw


@dataclass
class View:
    block: Block
    display: str
    raw: dict
    profile: Profile
    report: object = None
    bounds: Box | None = None
    base_dir: Path | None = None
    look: dict | None = None        # the circuit's colour preset (style_presets)

    def tikz(self, scale, mono=False, *, for_export=False, crop_cm=None):
        from .control.emit import body, _n
        origin = control_view_origin(self.block, scale, self.bounds)
        if for_export:
            from .control.house import require_exportable
            visible = None
            if crop_cm is not None:
                # Control bodies use printed cm relative to the inset's translated origin.
                x0, y0, x1, y1 = crop_cm
                dx, dy = origin
                crop = Box(x0 - dx, y0 - dy, x1 - dx, y1 - dy)
                visible = {bid for bid, box in self.report.geometry.bodies.items() if box.overlaps(crop)}
            require_exportable(self.raw, visible=visible)
        unit = _n(self.report.geometry.s)
        return (rf"\begin{{scope}}[shift={{({_n(origin[0])}cm,{_n(origin[1])}cm)}}, "
                rf"x={unit}cm,y={unit}cm,line join=round]" + "\n"
                + body(self.report, self.profile, mono, base_dir=self.base_dir, look=self.look) + "\\end{scope}\n")


def prepare(layout, profile, scale, base_dir=None, *, look=None):
    """Validate the same source used by simulation, then fit spacing, never type."""
    if "control_view" not in layout.extra:
        return None
    errors = problems(layout)
    if errors:
        raise ValueError("；".join(errors))
    from .closed_loop import controller
    from .control.check import check, extent
    cfg = layout.extra["control_view"]
    if not cfg:
        return None
    reference = source(layout)
    if "control" in cfg:
        raw = _display_only(reference, base_dir)
    else:
        try:
            raw, _, _ = controller(reference, base_dir)
        except KeyError as exc:
            raise ValueError("closed_loop.control：" + str(exc)) from None
    block = next(b for b in safe_blocks(layout) if b.id == cfg["block"])
    view = View(block, cfg.get("display", "collapsed"), raw, profile, look=look)
    view.base_dir = (Path(base_dir or ".") / reference).resolve().parent if isinstance(reference, str) else Path(base_dir or ".")
    if view.display == "collapsed":
        return view
    frame = block_rect(block, scale)
    # Translation must not invalidate the cache through subtraction roundoff.
    width = round(frame.x1 - frame.x0 - 2 * PAD_CM, 8)
    height = round(frame.y1 - frame.y0 - 2 * PAD_CM, 8)
    if width <= 0 or height <= 0:
        raise ValueError(f"控制方框 {block.id} 太小；请增大方框或折叠显示")
    view.profile = replace(profile, width_cm=width)
    view.report = check(raw, view.profile)
    view.bounds = extent(view.report.diagram, view.report.geometry, view.profile)
    if not view.report.ok or view.bounds is None or view.bounds.y1 - view.bounds.y0 > height:
        detail = "；".join(view.report.errors)
        raise ValueError(f"控制方框 {block.id} 无法完整展开；请增大方框或折叠显示" + (f"：{detail}" if detail else ""))
    return view


def texts(view):
    from .control.emit import _texts
    return _texts(view.report.diagram) if view and view.display == "expanded" else []


def preview(view, scale):
    """A vector preview of the same checked ink, cached independently of position."""
    frame = block_rect(view.block, scale)
    # as it is written: a switch without ``on`` stands at the first of its contacts
    return _preview(json.dumps(view.raw), view.profile,
                    round(frame.x1 - frame.x0, 8), round(frame.y1 - frame.y0, 8), str(view.base_dir),
                    json.dumps(view.look, sort_keys=True))


@lru_cache(maxsize=16)
def _preview(source, profile, width, height, base_dir=None, look="null"):
    from .blocks import Block
    from .compile import build
    from .control.check import check, extent
    from .emit import preamble
    raw = json.loads(source)
    report = check(raw, profile)
    view = View(Block("control", 0, 0, width, height), "expanded", raw, profile,
                report, extent(report.diagram, report.geometry, profile), base_dir, json.loads(look))
    cjk = any(has_wide(t) for t in texts(view))
    tex = preamble(profile, cjk).replace("border=1pt", "border=0pt").replace(
        r"\usepackage{circuitikz}", "\\usepackage{circuitikz}\n\\usetikzlibrary{arrows.meta}")
    tex += ("\\begin{tikzpicture}[x=1cm,y=1cm,line width=" + str(profile.line_pt) + "pt]\n"
            + f"\\path[use as bounding box] (0,0) rectangle ({width},{height});\n"
            + view.tikz(Scale(1, 1)) + "\\end{tikzpicture}\n"
            + ("\\end{CJK}\n" if cjk else "") + "\\end{document}\n")
    with tempfile.TemporaryDirectory() as folder:
        files = build(tex, Path(folder), "control", ("svg",))
        return "data:image/svg+xml;base64," + base64.b64encode(files["svg"].read_bytes()).decode()
