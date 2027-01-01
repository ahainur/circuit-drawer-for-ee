"""Checked, standalone method diagrams for the paper MCP. No electrical semantics."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from .profiles import get_profile
from .glyphs import ICONS as SYSTEM_ICONS

# Keep one preview comfortably below the compiler and MCP image budgets.
MAX_BYTES, MAX_NODES, MAX_LINKS, MAX_POINTS = 512_000, 250, 400, 6000
MAX_DEPTH = 6
MAX_RATIO = 2.5  # portrait proof at double-column width
COLORS = {"ink": "182940", "red": "B72B30", "blue": "285CB2", "green": "307145",
          "purple": "714C9B", "orange": "B85C15", "cyan": "087DA1", "gold": "CA8105",
          "gray": "536478", "teal": "087772"}
SHAPES = ("panel", "band", "block", "text", "triangle", "sum", "product", "dot", "plot", "bar", "icon")
ICONS = ("coins", "shield", "leaf", "solar", *SYSTEM_ICONS)
INSET_PAD = 3  # white margin between a left-anchored layer caption and its rule
BAR_LABEL = 30  # reserve the same width on each row for e.g. 14.7%
HEADS = ("end", "both", "none")
# Allow mathematical notation, never arbitrary TeX instructions, comments, or catcodes.
MATH = frozenset(r"""alpha beta gamma delta epsilon varepsilon zeta eta theta vartheta iota kappa
lambda mu nu xi pi rho varrho sigma tau upsilon phi varphi chi psi omega Gamma Delta Theta Lambda
Xi Pi Sigma Upsilon Phi Psi Omega infty partial nabla ell sum prod int max min exp log ln lim
sin cos tan arg det sup inf sqrt frac tfrac mathrm mathbf mathcal mathbb mathit operatorname text
left right mid vert Vert lvert rvert lVert rVert langle rangle le leq ge geq ne neq nleq approx
equiv sim in notin subset subseteq forall exists cdot times div pm mp otimes oplus circ odot
to mapsto rightarrow leftarrow Rightarrow Leftrightarrow dots cdots ldots hat bar tilde overline
underline vec prime displaystyle textstyle quad qquad""".split())
_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,47}")
_PORT = re.compile(r"([a-zA-Z][a-zA-Z0-9_-]*)\.([nsew])(?:@(0(?:\.\d+)?|1(?:\.0+)?))?")


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _keys(item, names, where):
    _require(isinstance(item, dict), f"{where} 应为对象")
    unknown = set(item) - set(names.split())
    if unknown:
        raise ValueError(f"{where} 未知字段 {sorted(unknown)}，可用 {names}")


def _number(value, where, lo=0, hi=2000):
    _require(type(value) in (int, float) and lo <= value <= hi,
             f"{where} 应为 {lo} 到 {hi} 的有限数值")
    return float(value)


def _numbers(values, n, where, lo=0, hi=2000):
    _require(isinstance(values, list) and len(values) == n, f"{where} 需要 {n} 个数值")
    return tuple(_number(v, where, lo, hi) for v in values)


def _color(name, where):
    _require(isinstance(name, str) and name in COLORS, f"{where} color 可用 {', '.join(COLORS)}")
    return name


def _label(text, where):
    """One or more lines, alternating literal text and restricted $math$."""
    from .waveforms import TEX_ESCAPES
    _require(isinstance(text, str) and len(text) <= 600 and all(
        ch.isprintable() or ch == "\n" for ch in text), f"{where} text 需要可打印的短文本")
    lines = []
    for line in text.split("\n"):
        parts = line.split("$")
        _require(len(parts) % 2, f"{where} 的公式缺少配对的 $")
        for i, part in enumerate(parts):
            if not i % 2:
                parts[i] = "".join(TEX_ESCAPES.get(c, c) for c in part)
                continue
            _require(part.strip() and re.fullmatch(r"[a-zA-Z0-9 +\-*/=.,:;!|<>()\[\]{}_^'\\]+", part)
                     and "^^" not in part, f"{where} 公式包含不支持的字符")
            depth = 0
            for token in re.findall(r"\\[a-zA-Z]+|\\.|.", part):
                if token.startswith("\\"):
                    _require(token[1:] in MATH or token[1:] in (",", "!", " ", ";", "{", "}", "|"),
                             f"{where} 不支持公式命令 {token}")
                elif token in ("{", "}"):
                    depth += 1 if token == "{" else -1
                    _require(0 <= depth <= 12, f"{where} 公式花括号未配对或过深")
            _require(not depth, f"{where} 公式花括号未配对")
        lines.append("$".join(parts))
    return lines


@dataclass(frozen=True)
class Node:
    name: str
    kind: str
    box: tuple[float, float, float, float]
    color: str
    size: float
    lines: list[str]
    data: dict


@dataclass(frozen=True)
class Diagram:
    size: tuple[float, float]
    nodes: list[Node]
    links: list[dict]
    frames: tuple = ()  # named layer boundaries for checking measured label boxes


def _plot(raw, name):
    series = raw.get("series")
    _require(isinstance(series, list) and 1 <= len(series) <= 8, f"{name} 需要 1 到 8 条 series")
    count = 0
    for s in series:
        _keys(s, "color bell points", name)
        _color(s.get("color"), name)
        _require(("points" in s) != ("bell" in s), f"{name} 选 points 或 bell 其一")
        if "points" in s:
            pts = s["points"]
            _require(isinstance(pts, list) and len(pts) >= 2, f"{name} 至少需要两个点")
            last = -1
            for pt in pts:
                x, _ = _numbers(pt, 2, name, 0, 1)
                _require(x > last, f"{name} points 横坐标应当递增")
                last = x
            count += len(pts)
        else:
            _, sd, height = _numbers(s["bell"], 3, name, 0, 1)
            _require(sd >= .02 and height > 0, f"{name} bell 宽度至少 0.02，高度应为正")
            count += 101   # 0.01 sampling grid, including both endpoints
    if "zero" in raw:
        _number(raw["zero"], name+".zero", 0, 1)
    if "threshold" in raw:
        _number(raw["threshold"], name, 0, 1)
    return count


def check(table: dict) -> Diagram:
    """Resolve panel-local boxes and named ports on a copy, never moving source nodes."""
    _keys(table, "kind size nodes links note", "framework")
    _require(table.get("kind") == "research_framework", "需要 kind=research_framework 的独立框架图表")
    _require(isinstance(table.get("note", ""), str), "note 应为文字")
    width, height = _numbers(table.get("size"), 2, "size", 50, 1200)
    _require(height <= MAX_RATIO * width, "框架图过高，请拆成多页")
    index = {}
    point_count = 0

    def visit(rows, parent, level=1):
        nonlocal point_count
        _require(isinstance(rows, list) and rows and level <= MAX_DEPTH, "nodes/children 需要非空数组，最多六层")
        px, py, pw, ph = parent
        for row in rows:
            _require(isinstance(row, dict), "节点需要对象")
            name = row.get("id")
            _require(isinstance(name, str) and _NAME.fullmatch(name), "节点 id 需以字母开头，可含数字和 _ -")
            _require(name not in index and len(index) < MAX_NODES, f"{name} id 重复或节点过多")
            kind = row.get("kind", "block")
            _require(kind in SHAPES, f"{name} kind 可用 {', '.join(SHAPES)}")
            group = kind in ("panel", "band")
            extra = {"plot": "series threshold zero", "bar": "value max unit font", "icon": "icon",
                     "triangle": "children",
                     "block": "text bold font children shadow", "text": "text bold font"}.get(kind, "")
            _keys(row, "id kind box color " + ("text font children shadow" if group else extra), name)
            x, y, w, h = _numbers(row.get("box"), 4, name + ".box")
            _require(w > 0 and h > 0 and x+w <= pw+1e-6 and y+h <= ph+1e-6, f"{name} 尺寸为零或越出父框")
            _require(type(row.get("bold", False)) is bool, f"{name} bold 应为布尔值")
            _require(type(row.get("shadow", False)) is bool, f"{name} shadow 应为布尔值")
            color = _color(row.get("color", "ink"), name)
            size = _number(row.get("font", 11 if group else 8.4), name+".font", 5, 36)
            lines = _label(row.get("text", ""), name)
            if group or kind == "text":
                _require(row.get("text", "").strip(), f"{name} 需要 text")
            if group:
                _require(h > size*1.6 and w > 16, f"{name} 标题空间不足")
            if kind in ("sum", "product", "dot"):
                _require(w == h, f"{name} 圆形需要宽高相同")
            if kind == "plot":
                point_count += _plot(row, name)
                _require(point_count <= MAX_POINTS, "框架图曲线点数过多，请用波形图输出原始数据")
            if kind == "bar":
                limit = _number(row.get("max"), name+".max", 1e-9, 1e12)
                _number(row.get("value"), name+".value", 0, limit)
                unit = row.get("unit", "")
                _require(isinstance(unit, str) and w > BAR_LABEL, f"{name} 请检查 unit 及数值标签空间")
                lines = _label(str(row["value"])+unit, name)
            if kind == "icon":
                _require(row.get("icon") in ICONS, f"{name} icon 可用 {', '.join(ICONS)}")
            box = (px+x, py+y, w, h)
            index[name] = Node(name, kind, box, color, size, lines, row)
            if "children" in row:
                visit(row["children"], box, level+1)

    visit(table.get("nodes"), (0, 0, width, height))

    def point(v, where):
        x, y = _numbers(v, 2, where)
        _require(x <= width and y <= height, f"{where} 越出画布")
        return x, y

    def port(v, where):
        if isinstance(v, list):
            return point(v, where)
        m = isinstance(v, str) and _PORT.fullmatch(v)
        _require(m and m[1] in index, f"{where} 未知端口 {v}，例 module.e 或 module.w@0.25")
        node = index[m[1]]
        x, y, w, h = node.box
        f = float(m[3] or .5)
        _require(node.kind not in ("dot", "sum", "product") or f == .5, f"{where} 圆形只支持中心端口")
        if node.kind == "triangle":
            # Hit the sloping sides, not the enclosing rectangle.
            return {"n": (x+w*f, y+h*abs(2*f-1)), "s": (x+w*f, y+h),
                    "w": (x+w*(1-f)/2, y+h*f), "e": (x+w*(1+f)/2, y+h*f)}[m[2]]
        return {"n": (x+w*f, y), "s": (x+w*f, y+h),
                "w": (x, y+h*f), "e": (x+w, y+h*f)}[m[2]]

    links = table.get("links", [])
    _require(isinstance(links, list) and len(links) <= MAX_LINKS, "links 应为不超过 400 条的列表")
    paths = []
    for i, row in enumerate(links):
        where = f"links[{i}]"
        _keys(row, "from to via head color width dashed sample", where)
        via = row.get("via", [])
        _require(isinstance(via, list) and len(via) <= 24, f"{where} via 需要至多 24 个点")
        path = [port(row.get("from"), where), *(point(p, where) for p in via), port(row.get("to"), where)]
        _require(all(a != b for a, b in zip(path, path[1:])), f"{where} 线段长度为零")
        if "sample" in row:
            _keys(row, "from to sample", where)
            v = row["sample"]
            match = isinstance(v, str) and re.fullmatch(r"([a-zA-Z][a-zA-Z0-9_-]*):([0-7])", v)
            _require(match and match[1] in index and index[match[1]].kind == "plot",
                     f"{where} sample 需要 plotId:序号")
            series = index[match[1]].data["series"]
            which = int(match[2])
            _require(which < len(series), f"{where} sample 曲线序号越界")
            paths.append(dict(points=path, sample=which, color=series[which]["color"]))
            continue
        head = row.get("head", "end")
        _require(head in HEADS and type(row.get("dashed", False)) is bool, f"{where} 检查 head 或 dashed")
        paths.append(dict(points=path, head=head, dashed=row.get("dashed", False),
                          color=_color(row.get("color", "ink"), where),
                          width=_number(row.get("width", .8), where, .2, 3)))
    return Diagram((width, height), list(index.values()), paths)


def _fit(log: Path, limits, links, frames=()):
    from .geometry import Box

    report = log.read_text(encoding="utf-8", errors="replace")
    widths = re.findall(r"FW:(\d+):([\d.]+)pt:([\d.]+)pt", report)
    _require([int(i) for i, _, _ in widths] == list(range(len(limits))), "无法复核全部文字尺寸")
    issues, boxes = [], {}
    inset_labels = {name for _, _, name in frames if name is not None}
    if "Missing character:" in report:
        issues.append("字体缺字，请核对标签、中文字体与公式写法")
    for i, w, h in widths:
        name, width, height, x, y = limits[int(i)]
        dx, dy = float(w)/2, float(h)/2
        if dx == 0 or dy == 0:
            issues.append(f"{name} 未排出可见的文字")
        if name in inset_labels:
            x += dx+INSET_PAD  # west anchor, then margin, then text
        box = Box(x-dx, y-dy, x+dx, y+dy)
        for other, previous in boxes.items():
            if box.overlaps(previous):
                issues.append(f"{name} 与 {other} 文字重叠")
        boxes[name] = box
        for frame, rect, inset in frames:
            corners = [(rect.x0, rect.y0), (rect.x1, rect.y0), (rect.x1, rect.y1), (rect.x0, rect.y1)]
            # Only the inset caption is meant to interrupt its own top rule.
            edges = list(zip(corners, corners[1:]+corners[:1]))
            if name == inset:
                edges = edges[1:]
            if any(box.hits_segment(a, b) for a, b in edges):
                issues.append(f"{name} 文字压住 {frame} 分层边框")
        for j, edge in enumerate(links):
            pts = edge["points"]
            if any(box.hits_segment(a, b) for a, b in zip(pts, pts[1:])):
                issues.append(f"links[{j}] 穿过 {name} 文字")
        if float(w) > width or float(h) > height:
            issues.append(f"{name} 文字需 {float(w):.1f}×{float(h):.1f}，可用 {width:.1f}×{height:.1f}")
    return {"label": "文字框", "status": "warn" if issues else "pass",
            "value": "、".join(issues[:12]) if issues else f"{len(limits)} 处文字已核对",
            "issue_count": len(issues)}


def preview(workspace, table, path, profile, mono, purpose="framework"):
    """Shared publication path. Save only the authored table, never its derived geometry."""
    from .compile import build
    from .framework_tikz import tex
    from .pdf_text import pdf_font_check
    from .paper_review import _issues

    _require(purpose in ("framework", "architecture"), "未知独立图用途")
    _require((table is None) != (path is None), f"请选择 {purpose} 表或一个 JSON 路径")
    if path is not None:
        source = workspace._path(path)
        _require(source.suffix.lower() == ".json" and source.is_file(), "需要工作区内的 JSON")
        with source.open("rb") as stream:
            raw = stream.read(MAX_BYTES+1)
        _require(len(raw) <= MAX_BYTES, "独立图 JSON 太大")
        table = json.loads(raw.decode("utf-8-sig"))
    try:
        prof = get_profile(profile or "ieee-double")
    except KeyError as exc:
        raise ValueError(str(exc)) from exc
    if purpose == "architecture":
        from . import system_architecture
        # Persist a new diagram's choices in its JSON. Reopening a file, including
        # one predating style/header, must not reinterpret or overwrite its layout.
        if path is None:
            table = system_architecture.creation_defaults(table)
        diagram, evidence = system_architecture.check(table)
        status = "系统架构示意，按声明的端口与方向核对，未验证实物或电气连接"
        advice = "核对接口、协议、方向和 review"
    else:
        diagram = check(table)
        evidence = {"nodes": len(diagram.nodes), "links": len(diagram.links),
                    "plots": [n.name for n in diagram.nodes if n.kind == "plot"]}
        status = "科研方法示意图，曲线仅作图示"
        advice = "核对每个公式、箭头、图例和 review"
    payload = (json.dumps(table, ensure_ascii=False, allow_nan=False, indent=2)+"\n").encode()
    if len(payload) > MAX_BYTES:
        payload = (json.dumps(table, ensure_ascii=False, separators=(",", ":"))+"\n").encode()
    _require(len(payload) <= MAX_BYTES, "独立图 JSON 太大")
    revision = hashlib.sha256(payload).hexdigest()
    # Use a new URL even if only the renderer changed, to avoid stale desktop previews.
    key = f"{purpose}-{revision[:8]}-{uuid4().hex[:8]}"
    root = workspace._path(workspace.output_dir/(purpose+"s"))
    root.mkdir(parents=True, exist_ok=True)
    dest = root/key
    project = f"{key}.{purpose}.json"
    option = {"mode": purpose, "project": str(dest/project), "composition_ids": [purpose], "evidence": evidence}
    with tempfile.TemporaryDirectory(dir=root) as folder:
        stage = Path(folder)/key
        stage.mkdir()
        (stage/project).write_bytes(payload)
        for proof in ([False, True] if mono else [False]):
            code, limits = tex(diagram, prof, proof)
            log = Path(folder)/"measure.log"
            made = build(code, stage, key+("-mono" if proof else ""), png_dpi=260, log_path=log)
            checks = [_fit(log, limits, diagram.links, diagram.frames), pdf_font_check(made["pdf"], prof.font_pt)]
            files = {fmt: {"path": str(dest/file.name), "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}
                     for fmt, file in made.items()}
            option["monochrome" if proof else "pages"] = [
                {"composition_id": purpose, "files": files, "print_checks": checks, "status": status}]
        option["review"] = _issues(option)
        if mono:
            proof_issues = _issues({"pages": option["monochrome"], "evidence": option["evidence"]})
            option["review"].extend("黑白图 "+s for s in proof_issues if s not in option["review"])
        result = {"source": str(path) if path is not None else "inline", "revision": revision,
                  "purpose": purpose, "profile": prof.name, "recommended": purpose,
                  "options": [option], "declined": [],
                  "next": f"{advice}。修改副本后用 purpose={purpose} 和 path 重画。"}
        (stage/"manifest.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        stage.rename(dest)
    return result
