"""Layered paper architecture. Named interfaces are authored, not inferred from artwork."""
from __future__ import annotations

from dataclasses import dataclass

from .geometry import Box
from .research_framework import (
    Diagram, Node, MAX_LINKS, MAX_NODES, ICONS, INSET_PAD, _NAME, _color, _keys, _label, _numbers,
    _number, _require,
)

# Three independent channels in colour and in print: thin, broken, heavy.
FLOWS = {"data": ("blue", .85, False), "control": ("orange", 1, True),
         "power": ("teal", 1.75, False)}
SIDES = {"n": (0, -1), "s": (0, 1), "w": (-1, 0), "e": (1, 0)}
DIRECTIONS = ("in", "out", "io")
STYLES = ("standard", "light")
HEADERS = ("left", "top", "corner")
# In page coordinates, at ~508 units for a two-column sheet.
TITLE_HEIGHT = 24
# The corner caption and its white margin sit in the top rule.
CORNER_WIDTH, CORNER_HEIGHT = 86, 16
SIDE_HEADER = 68
TOP_HEADER = 19
KEY_WIDTH = 78
CARD_MIN = (42, 22)
DOT_SIZE = 3
EPS = 1e-6


@dataclass(frozen=True)
class Port:
    owner: str
    at: tuple[float, float]
    side: str
    direction: str
    protocol: str
    bus_flow: str | None


def _id(value, where):
    _require(isinstance(value, str) and _NAME.fullmatch(value), f"{where} 需要字母开头的 id")
    return value


def _word(value, where):
    _require(isinstance(value, str) and value.strip(), f"{where} 需要非空文字")
    return value


def _rows(value, where):
    _require(isinstance(value, list) and value, f"{where} 需要非空数组")
    return value


def _box(raw, parent, where):
    x, y, w, h = _numbers(raw, 4, where+".box")
    _require(w and h and x+w <= parent[2]+EPS and y+h <= parent[3]+EPS,
             f"{where} 尺寸为零或越出父框")
    return x+parent[0], y+parent[1], w, h


def _rect(box):
    x, y, w, h = box
    return Box(x, y, x+w, y+h)


def _flow(value, where):
    _require(isinstance(value, str) and value in FLOWS, f"{where} type 可用 {', '.join(FLOWS)}")
    return value


def _stroke(kind, points, head):
    color, width, dashed = FLOWS[kind]
    return dict(points=points, color=color, width=width, dashed=dashed, head=head)


def _ports(owner, raw, box, bus_flow, ports):
    _require(isinstance(raw, dict) and 0 < len(raw) <= 32, f"{owner} 需要 1 到 32 个命名 ports")
    x, y, w, h = box
    used = set()
    for key, obj in raw.items():
        name = owner+"."+_id(key, owner)
        _keys(obj, "side at direction protocol", name)
        side, direction = obj.get("side"), obj.get("direction")
        _require(isinstance(side, str) and side in SIDES, f"{name} side 可用 n s w e")
        _require(direction in DIRECTIONS, f"{name} direction 可用 in out io")
        if bus_flow:
            _require(side in (("n", "s") if w else ("w", "e")), f"{name} 抽头应垂直于总线")
        f = _number(obj.get("at", .5), name+".at", 0, 1)
        point = {"n": (x+f*w, y), "s": (x+f*w, y+h),
                 "w": (x, y+f*h), "e": (x+w, y+f*h)}[side]
        _require(point not in used, f"{name} 与已有端口重合")
        used.add(point)
        protocol = obj.get("protocol", "")
        if "protocol" in obj:
            _word(protocol, name+".protocol")
            _label(protocol, name)
        ports[name] = Port(owner, point, side, direction, protocol, bus_flow)


def _validate_path(pts, start, end, where):
    for a, b in zip(pts, pts[1:]):
        _require((abs(a[0]-b[0]) < EPS) != (abs(a[1]-b[1]) < EPS),
                 f"{where} 请用 via 指定正交折点，线段不能为零")
    for port, other in ((start, pts[1]), (end, pts[-2])):
        dx, dy = SIDES[port.side]
        _require(dx*(other[0]-port.at[0])+dy*(other[1]-port.at[1]) > EPS,
                 f"{where} 未从 {port.owner} 的 {port.side} 侧进出")


def _on_segment(pt, a, b):
    return all(min(u, v)-EPS <= p <= max(u, v)+EPS for p, u, v in zip(pt, a, b))


def _overlap(a, b, c, d):
    """Interior overlap of parallel orthogonal segments. A crossing is not a junction."""
    for i in (0, 1):
        j = 1-i
        if abs(a[i]-b[i])+abs(c[i]-d[i])+abs(a[i]-c[i]) < EPS:
            return min(max(a[j], b[j]), max(c[j], d[j])) > max(min(a[j], b[j]), min(c[j], d[j]))+EPS
    return False


def creation_defaults(table):
    """Resolve defaults only on a new, inline source. Keep unversioned files reproducible."""
    _require(isinstance(table, dict), "architecture 应为对象")
    if table.get("style", "light") != "light":
        return table
    layers = _rows(table.get("layers"), "layers")
    _require(all(isinstance(layer, dict) for layer in layers), "layers[] 应为对象")
    return {**table, "style": "light",
            "layers": [{"header": "corner", **layer} for layer in layers]}


def check(table):
    """Compile local coordinates into temporary marks and a source-to-drawing interface list."""
    _keys(table, "kind size title legend layers links note style", "architecture")
    style = table.get("style", "standard")
    _require(style in STYLES, f"style 可用 {', '.join(STYLES)}")
    light = style == "light"
    _require(table.get("kind") == "system_architecture", "需要 kind=system_architecture 的系统架构图")
    _require(isinstance(table.get("note", ""), str), "note 应为文字")
    width, height = _numbers(table.get("size"), 2, "size", 50, 1200)
    _require(height <= 2.5*width, "架构图过高，请拆成多页")
    page = 0, 0, width, height
    layers = _rows(table.get("layers"), "layers")
    links = _rows(table.get("links"), "links")
    _require(len(links) <= MAX_LINKS, "连接过多，请分图")
    marks, paths, evidence, frames = [], [], [], []
    ids, regions, obstacles, ports, membership = set(), {}, {}, {}, {}
    buses, visited = {}, set()

    def declare(item, where):
        name = _id(item.get("id"), where)
        _require(name not in ids and len(ids) < MAX_NODES, f"{name} id 重复或部件过多")
        ids.add(name)
        return name

    def mark(name, kind, box, color, text="", pt=8.4, **data):
        lines = _label(_word(text, name), name) if kind in ("text", "heading") else []
        marks.append(Node(name, kind, box, color, pt, lines, data))

    def reserve(name, box, occupied):
        rect = _rect(box)
        for old, other in occupied.items():
            _require(not other.overlaps(rect), f"{name} 与 {old} 重叠")
        occupied[name] = rect

    legend = table.get("legend", {})
    _keys(legend, " ".join(FLOWS), "legend")
    title_width = width-KEY_WIDTH*len(legend)
    _require(title_width >= 0, "图例超出画布")
    if "title" in table:
        _require(title_width > 0, "标题空间不足")
        mark("title", "text", (0, 0, title_width, TITLE_HEIGHT), "ink", table["title"], 12.4, bold=True)
    if legend or "title" in table:
        reserve("page heading", (0, 0, width, TITLE_HEIGHT), regions)
        obstacles["page heading"] = regions["page heading"]
    for i, (flow, caption) in enumerate(legend.items()):
        x = (title_width if "title" in table else title_width/2)+i*KEY_WIDTH
        paths.append(_stroke(flow, [(x, 12), (x+19, 12)], "end"))
        mark("legend."+flow, "text", (x+19, 1, KEY_WIDTH-19, 22), "ink" if light else FLOWS[flow][0], caption, 8.7)

    for layer in layers:
        _keys(layer, "id title box color header components buses", "layers[]")
        lid = declare(layer, "layer")
        region = _box(layer.get("box"), page, lid)
        reserve(lid, region, regions)
        x, y, w, h = region
        color = _color(layer.get("color", "gray" if light else "blue"), lid)
        header = layer.get("header", "left")
        _require(header in HEADERS, f"{lid} header 可用 {', '.join(HEADERS)}")
        corner = header == "corner"
        header_box = {"left": (x, y, SIDE_HEADER, h), "top": (x, y, w, TOP_HEADER),
                      "corner": (x, y, CORNER_WIDTH, CORNER_HEIGHT)}[header]
        _require(w >= header_box[2] and h >= header_box[3], f"{lid} 标题超出层")
        rule_y = y + (CORNER_HEIGHT/2 if corner else 0)
        frame = Box(x, rule_y, x+w, y+h)
        frames.append((lid, frame, lid+".heading" if corner else None))
        mark(lid, "lane", (x, rule_y, w, y+h-rule_y), "gray" if light else color, light=light)
        reserve(lid+".heading", header_box, obstacles)
        tx, ty, tw, th = header_box
        _require(tw > 12 and th > 12, f"{lid} 层标题空间不足")
        badge = min(32, th-6)
        if corner:
            mark(lid+".heading", "text", (tx+8, ty+1, tw-8-2*INSET_PAD, th-2), "ink",
                 layer.get("title"), 9.6, bold=True, inset=True)
        else:
            mark(lid+".heading", "text" if light else "heading", (tx+3, ty+(th-badge)/2, tw-6, badge),
                 "ink" if light else color, layer.get("title"), 9.2, bold=True)
        for obj in _rows(layer.get("components"), lid+".components"):
            _keys(obj, "id title subtitle icon color box ports", lid+".components[]")
            name = declare(obj, lid)
            box = _box(obj.get("box"), region, name)
            cx, cy, cw, ch = box
            _require(cy >= rule_y, f"{name} 越出层的上沿")
            _require(cw >= CARD_MIN[0] and ch >= CARD_MIN[1], f"{name} 部件过小")
            membership[name] = lid
            reserve(name, box, obstacles)
            _ports(name, obj.get("ports"), box, None, ports)
            tone = _color(obj.get("color", color), name)
            mark(name, "tile", box, tone, light=light)
            if "icon" in obj:
                icon = obj["icon"]
                _require(icon in ICONS, f"{name} icon 可用 {', '.join(ICONS)}")
                side = min(19 if light else 22, ch-5, cw*.32)
                mark(name+".icon", "icon", (cx+3, cy+(ch-side)/2, side, side),
                     "ink" if light else tone, icon=icon, light=light)
                cx += side+2
                cw -= side+2
            split = "subtitle" in obj
            # Keep title and subtitle together even inside tall components.
            if split:
                text_height = min(ch, 24)
                cy += (ch-text_height)/2
                ch = text_height
            top = ch*.52 if split else ch
            mark(name+".title", "text", (cx+2, cy, cw-4, top), "ink", obj.get("title"), 9.1, bold=split)
            if split:
                mark(name+".subtitle", "text", (cx+2, cy+top-1, cw-4, ch-top), "gray", obj["subtitle"], 8.2)

        rows = layer.get("buses", [])
        _require(isinstance(rows, list), f"{lid}.buses 应为数组")
        for bus in rows:
            _keys(bus, "id from to type ports", lid+".buses[]")
            name = declare(bus, lid)
            flow = _flow(bus.get("type"), name)
            ax, ay = _numbers(bus.get("from"), 2, name)
            bx, by = _numbers(bus.get("to"), 2, name)
            _require((ax == bx) != (ay == by) and ax <= bx <= w and rule_y-y <= ay <= by <= h,
                     f"{name} 总线须在层内从左到右或从上到下")
            membership[name] = lid
            _ports(name, bus.get("ports"), (x+ax, y+ay, bx-ax, by-ay), flow, ports)
            buses[name] = _stroke(flow, [(x+ax, y+ay), (x+bx, y+by)], "none")

    segments = []

    def route(name, stroke, ends=()):
        pts = stroke["points"]
        for a, b in zip(pts, pts[1:]):
            for other, rect in obstacles.items():
                _require(not rect.hits_segment(a, b), f"{name} 穿过 {other}，请调整 via 或部件坐标")
            for c, d, other in segments:
                _require(not _overlap(a, b, c, d), f"{name} 与 {other} 共线重叠，请改用命名总线")
            # Pass-through crossings need no dot. At a bend or endpoint
            # require a declared tap, so a T cannot imply an extra connection.
            for bus_id, line in buses.items():
                if name == bus_id:
                    continue
                c, d = line["points"]
                for pt in (a, b):
                    if _on_segment(pt, c, d):
                        _require(any(p.owner == bus_id and p.at == pt for p in ends),
                                 f"{name} 接触总线 {bus_id}，请用已声明的抽头")
            segments.append((a, b, name))
        paths.append(stroke)

    for name, stroke in buses.items():
        route(name, stroke)
    active = set()
    for i, row in enumerate(links):
        where = f"links[{i}]"
        _keys(row, "from to type duplex via label label_box", where)
        first, last = row.get("from"), row.get("to")
        for key in (first, last):
            _require(isinstance(key, str) and key in ports, f"{where} 未知端口 {key}")
            _require(key not in visited, f"{where} {key} 已使用，多点连接请声明总线或独立端口")
            visited.add(key)
        p, q = ports[first], ports[last]
        _require(p.owner != q.owner, f"{where} 请连接两个不同部件")
        flow = _flow(row.get("type"), where)
        active.add(flow)
        _require(all(not t.bus_flow or t.bus_flow == flow for t in (p, q)), f"{where} 总线类型不符")
        duplex = row.get("duplex", False)
        _require(type(duplex) is bool, f"{where} duplex 必须为布尔值")
        _require(p.direction != "in" and q.direction != "out" and
                 (not duplex or p.direction == q.direction == "io"), f"{where} {first} 与 {last} 方向不符")
        _require(not p.protocol or not q.protocol or p.protocol == q.protocol,
                 f"{where} {first} 与 {last} 协议不一致")
        via = row.get("via", [])
        _require(isinstance(via, list) and len(via) <= 16, f"{where} via 最多 16 个点")
        pts = [p.at, *(_numbers(pt, 2, where) for pt in via), q.at]
        _require(all(_rect(page).contains(pt) for pt in pts), f"{where} 折点在画布外")
        _validate_path(pts, p, q, where)
        route(where, _stroke(flow, pts, "both" if duplex else "end"), (p, q))
        if "label_box" in row or "label" in row:
            box = _box(row.get("label_box"), page, where)
            for name, rect in obstacles.items():
                _require(not rect.overlaps(_rect(box)), f"{where} 标注框与 {name} 重叠")
            caption = row.get("label", p.protocol or q.protocol)
            mark(where+".label", "text", box, "ink" if light else FLOWS[flow][0], caption, 8.2)
        evidence.append({"from": first, "to": last, "type": flow, "duplex": duplex,
                         "protocol": p.protocol or q.protocol,
                         "layers": [membership[p.owner], membership[q.owner]]})

    if legend:
        _require(active == set(legend), "legend 必须与实际使用的连接类型一致")
    for name in buses:
        taps = [ports[k] for k in sorted(visited) if ports[k].owner == name]
        _require(len(taps) >= 2, f"{name} 至少需要两个已连接抽头")
        for j, tap in enumerate(taps):
            x, y = tap.at
            for a, b, other in segments:
                if other != name and tap.at not in (a, b):
                    _require(not _on_segment(tap.at, a, b), f"{other} 穿过 {name} 的抽头")
            mark(f"{name}.tap{j}", "dot", (x-DOT_SIZE/2, y-DOT_SIZE/2, DOT_SIZE, DOT_SIZE),
                 FLOWS[tap.bus_flow][0])
    unused = sorted(set(ports)-visited)
    _require(not unused, "未连接的端口 " + ", ".join(unused))
    return Diagram((width, height), marks, paths, tuple(frames)), {
        "layers": [layer["id"] for layer in layers], "components": len(membership)-len(buses),
        "buses": list(buses), "ports": len(ports), "links": len(links), "interfaces": evidence}
