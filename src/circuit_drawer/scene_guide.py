"""What a model needs to draw a scene figure by itself: how papers do it, how the table is written, which parts there are.

``scene_figure_guide`` returns all of it, so a client that sees nothing but the tools can start at once."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile

from .scene_figure import COLUMN_MM, FORMAT, HIGHEST_MM, Look, PAGE_MM, PARTS_FORMAT, library, tex_of, _Reader
from .scene_shapes import GRADIENTS, GREYS, MAX_COLORS

EXAMPLE = Path(__file__).parent / "scene_library" / "example.scene.json"

HOW = [
    "场景图由你自己画，不调用图像生成服务。先想清楚一句话：这张图要让读者看懂什么（谁给谁供电、本文的变换器在哪里）。图里只放这句话需要的东西。",
    "版面：真实场景站在一条地面线上，设备从左到右按功率走向排；上方或旁边放一块浅色底板，放大画本文的变换器，用 callout 从那台设备引出来。单栏一般 60～70 mm 高。",
    "设备用灰色线稿，比例像真的（人高 1.7 m、轿车长 4.5 m、电杆 8～12 m，矮的设备不要画得比车还大，电杆可以截短画）。近处的面用 front、body，侧面用 side，玻璃和屏幕用 glass，柱子和圆罐用 round、can。",
    "变换器画成符号：一级一个 switch_box 或 diode_box，变压器用 winding 和 core，直流母线并 capacitor，端子用 terminal。不要画成电路板照片，也不要画成写着字的方框加箭头。",
    "设备之间用真的导线或电缆接上，线头写成 \"编号.接线点\"。地下电缆走在地面线下面，充电枪这类软线用 sag。",
    f"彩色只留给功率路径或本文的重点，最多 {MAX_COLORS} 种，写在 colors 里；其余全部是灰。flow 的宽度由程序按功率算（power × mm_per_unit），旁边的功率由程序印，合计用 total，不要自己写。",
    "字：英文论文用英文，8 pt 写名称，7 pt 写参数，一张图不超过三种字号。每个带单位的数都要在 numbers 里写出处；没有出处的数不要画上去。数和单位写完整，小数用点，范围写 36–48 V，出处也按整个范围写。",
    "先画底下的，后画上面的（draw 的次序）：callout、panel、flow、wire、方框和器件、文字；地面，设备，软线，说明文字。导线可以从方框底下穿过去，方框后画会盖住。",
    "画完一定要看图：先看整张，再用 zoom 放大看每一块，改两三轮。problems 是必须改的；程序看不出来的要靠你看：比例不自然、零件重叠、间距忽大忽小、一角空一角挤、线从设备脸上穿过。黑白打印用 mono 看一遍。",
    "没有合适的零件就在 parts 里自己画：先定真实比例，再从大轮廓画到小细节，十几到四十个图形就够。画好的零件存成文件，下次用 libraries 读进来。",
    "这是示意图。省掉了哪些真实器件（滤波器、接触器、采样）要在图注里说明；connections 列出每根导线接到哪里，对照主电路看一遍。",
    "要作论文初稿的图 1：把成图的收据传给 compose_paper_draft 的 figures。图上的数会和稿子里的数逐个比，所以只写工程里的数；工程里没有的（电网线电压、额定功率）同时写进那次调用的 numbers。",
]

TABLE = {
    "format": FORMAT,
    "size_mm": f"[宽, 高]，毫米，按印在纸上的大小写：单栏 {COLUMN_MM:g}，双栏 {PAGE_MM:g}，最高 {HIGHEST_MM:g}。x 向右，y 向下，原点在左上角",
    "title": "一句话说明，不印在图上",
    "colors": f"{{名字: \"#rrggbb\"}} 或 {{名字: {{line, tint}}}}，最多 {MAX_COLORS} 种。用 名字 取深色（线、字），用 名字-tint 取浅色（带子）",
    "mm_per_unit": "每 1 个功率单位画多宽（毫米）；power_unit 默认 kW，可选 W、MW",
    "guides": "{名字: 数}，要对齐的高度或横坐标，例如 {\"ground\": 55}；坐标里写 \"ground\"、\"ground-3\"",
    "numbers": "{\"400 V\": \"出处\"}，图上文字里每个带单位的数都要有",
    "losses": "{节点: 功率}，功率经过一个节点（既有流进又有流出）时进出差多少",
    "parts": "自己画的零件：{名字: {title, origin: [x, y]（at 对准的点，默认底边中点）, anchors: {接线点: [x, y]}, stands: true（立在地上的设备）, "
             "stretch: [y0, y1]（写 height 时只拉长这一段以外的部分）, marks: [图形]}}，单位毫米",
    "libraries": f"零件文件的清单，文件写 {{\"format\": \"{PARTS_FORMAT}\", \"parts\": {{...}}}}",
    "look": "放大图、方框和文字的样式，不写就是程序自带的样子；给了参考图画法表（style）时由程序填，不用自己写。可用 "
            + "、".join(Look.__dataclass_fields__),
    "draw": "从下往上画的清单，每项是下面的一种",
    "坐标": "每个数可以写成 \"编号.接线点\" 加减一个数，例如 [\"pole.cable\", \"ground+2.5\"]；一个点整个等于接线点时直接写 \"car.inlet\"。零件和图形都自带 left、right、top、bottom、centre",
}
ITEMS = {
    "part": "{part: 零件名, id, at: [x, y], width 或 height 或 scale, flip: true 左右翻转, color: 零件里 tone 的颜色}",
    "panel": "{panel: [x, y, 宽, 高], id, title, note} 浅色底板，自带阴影，没有边框",
    "callout": "{callout: [设备编号, 底板编号], span: [起, 止]} 从设备引到放大图的浅色楔形",
    "wire": "{wire: [点, ...], id, w: 线宽 pt（0.7 导线，2 左右电缆）, color, round: 拐角半径, sag: 两点之间垂下多少, core: 电缆中间的浅色, dash, arrow: end}",
    "flow": "{flow: [点, ...], id, power, from, to, color, source: 出处, label: [x, y] 印功率的位置, marks: [[x, y]] 白色小箭头, tip: true 末端加箭头}。x、y 都不同的两点之间自动连成 S 形",
    "head": "{head: [flow 编号, ...], length, over} 几条并排到达的带子共用一个箭头，各占各的颜色",
    "text": "{text, at: [x, y] 基线的位置, size: 8, anchor: start | middle | end, bold, color}，公式写在 $ 里",
    "total": "{total: [flow 编号, ...], at, size, anchor} 印这几条带子的功率之和",
    "d / rect / circle / ellipse": "图形：{d: SVG 路径} | {rect: [x, y, 宽, 高], r} | {circle: [x, y, r]} | {ellipse: [x, y, a, b]}，另加 fill、line、w（pt）、dash；"
                                   "零件里的图形还可以写 from_mm：画得比这窄时省掉这个细节",
    "颜色名": f"灰：{'、'.join(GREYS)}；有明暗的填充：{'、'.join(GRADIENTS)}；也可以写偏灰的 #rrggbb",
}


def sheet(names=None) -> tuple[dict, dict]:
    """A page that shows the parts with their names, and what each one offers."""
    parts = library()
    rows, x, y, tall, draw = {}, 4., 4., 0., []
    for name, part in parts.items():
        x0, y0, x1, y1 = part.box
        w, h = x1 - x0, y1 - y0
        k = min(1., 34 / h)
        rows[name] = {"what": part.title, "size_mm": [round(w, 1), round(h, 1)], "at_is": "底边中点" if part.stands else "中心",
                      "anchors": [a for a in part.anchors], **({"height": "只拉长，不变粗"} if part.stretch else {})}
        room = max(w * k, len(name) * 1.55) + 4
        if x + room > 120:
            x, y, tall = 4., y + tall + 7, 0.
        at = (x + room / 2 - 2 + (part.origin[0] - (x0 + x1) / 2) * k, y + (part.origin[1] - y0) * k)
        draw += [{"part": name, "at": [round(v, 3) for v in at], "scale": k},
                 {"text": name.replace("_", r"\_"), "at": [round(x + room / 2 - 2, 3), round(y + h * k + 3.6, 3)], "size": 7}]
        x, tall = x + room, max(tall, h * k)
    return {"format": FORMAT, "size_mm": [122, round(y + tall + 7, 1)], "draw": draw}, rows


def guide(picture_too: bool = True) -> tuple[dict, bytes | None]:
    """(everything there is to know, a picture of the parts where this computer can set one)."""
    from .compile import CompileError, build
    from .scene_figure import picture
    page, parts = sheet()
    facts = {"how": HOW, "table": TABLE, "draw_items": ITEMS, "parts": parts,
             "example": json.loads(EXAMPLE.read_text(encoding="utf-8")),
             "next": "写好坐标表，调用 draw_scene_figure(scene, name)；看图、改 problems，满意后加 final=true 出 PDF、SVG、PNG"}
    if not picture_too:
        return facts, None
    try:
        scene = _Reader(page, None).read()
        with tempfile.TemporaryDirectory() as tmp:
            made = build(tex_of(scene), Path(tmp), "parts", ("pdf",))
            return facts, picture(made["pdf"], scene.size, longest=1400)
    except CompileError as exc:
        facts["picture"] = f"这台电脑排不出零件图：{str(exc)[:200]}"
        return facts, None
