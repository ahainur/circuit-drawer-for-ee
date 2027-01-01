"""What a model needs to know to lay out circuit and controller as one picture.  ``measure`` returns it with the sizes, so a
client that sees nothing but the tools gets it at the moment it starts to place blocks; docs/AGENT_MCP.md tells the same at length."""

RULES = [
    "单位 cm；x 从图的左边算，y 向上，主电路下沿是 0，控制部分在 y < 0。坐标可以写数字，也可以写要对齐的东西：\"S7\"（器件或方块的中心）、\"S7.d+0.3\"（引脚）、\"pi-1.2\"、\"cmp.w+0.42\"（接线点）、\"框名.left-0.2\"（另有 right、middle、top、bottom）、\"circuit.right+0.5\"。能写对齐关系就不写数字，改一处其余跟着走。",
    "先定版面：驱动框放在它驱动的桥臂正下方（中心 y 约 -1.1），调制方块放在驱动框正下方，箭头朝上；读输出量的误差点放在测量点正下方，主环路从输出端往驱动框走，电路输出在右边时就从右往左，方块写 flow: \"left\"；坐标变换放在它读的几条测量线正下方。测量线尽量一条直线到底，每条线最多拐两个弯。",
    "间距：两个方块之间留 0.45 到 0.7，放得下一个箭头；两行之间 1.1 到 1.4；同一行的方块中心对齐，同类方块一样大，间距一致。主电路太挤、测量线下不来时，用 circuit.open: [{right_of: 器件, by: cm}] 在那一列右边拉开。",
    "blocks 要写全 canvas.blocks 里的每一个：[x, y]，或 {at, size, flow, faces, flip, label, text, caption}。flow 是信号走向（right、left、up、down）。接线从哪一边进出由方块在控制表里的边决定（canvas.blocks 的 sides），faces: {\"s\": \"n\"} 把一边的接线换到另一边，{\"w-0.4\": \"s\"} 只换一个接线点；误差点从上面进测量量、从右边进给定，都靠 faces。flip 把一边上几个接线点的次序倒过来。",
    "drivers：[{at, size, inputs: {驱动输出: 进入的边}}]，输出名照 canvas.outputs 的键写，一个输出只进一个驱动框，size 不小于 box_at_least。输入的左右次序要和上面箭头的次序一样；自己写 gates 时，一个箭头只写一路输出的开关，或几路输出各自的全部。",
    "via：线的途经点，键是线的终点（canvas.signals 里 to 的写法，如 \"ev.s\"、\"drive:pwm\"），只写拐弯的点；测量线的第一个点写在导线上，就是测量点。一个信号分几支时，后写的那支第一个点是分出来的地方。[] 是直着连。进出方块的最后一个拐角可以不写，两个途经点之间要横平竖直。没写的由程序走线，先不写，看了图再补。",
    "论文里这种图多数只占一栏。画法表的字是 8 pt 时，整张图（主电路加控制）宽不超过 10.7 cm，缩进一栏还有 6 pt；主电路太宽就用 circuit.redraw 靠拢，再用 circuit.to 限定右边界，几路保护用 merge 并成一个框。放不下再占两栏，高度不超过半页。",
    "测量点只能取在 canvas.measured 里 runs 给出的几段导线上：sensors: {名称: [x, y]}。straight_down 是能直着往下走出主电路的 x 范围，测量点取在里面，线就能一条直线到底；这一项空着就照 open_first 把那一列拉开，同一列的都写在一次 circuit.open 里，再 measure 一次（{measure: true, circuit: {open: [...]}}）。",
    "可选。merge 把几个方块画成一个框：{框名: {blocks: [编号], text, at, size, ports: {接线点: 边}}}，框里的方块不再写进 blocks，几何上只能用框名对齐。调制方块并进框里也能直接接驱动框：drivers.inputs 仍写驱动输出名，ports 里写这个接线点从哪一边出来。trips 画保护锁存到驱动框的关断线：[{from, port, to, label}]。panels 画控制分区：[{title, from: [x, y], to: [x, y]}]。circuit.redraw 重新摆放主电路：{parts: {器件: {pins: {引脚: [x, y]}, label_pos}}, wires: [[[x, y], ...]], hops: [[x, y]]}，接线逐引脚核对。",
    "可选的文字和颜色。labels: {图上的名称: [x, y]} 挪名称；say: {起点: 名称} 给没有名称的控制信号写名称，起点写成 \"pi.e\"；colors: {测量量或起点: #rrggbb}；names: [测量量] 只写名称、不连线；texts: {序号: [x, y] 或 false} 挪动或去掉主电路上另写的文字，canvas.texts 里有才写。",
    "被拒绝时照写明的位置改那一处，不用从头再来。没有被拒绝也要看图：间距是否均匀，有没有多余的拐弯，同类方块是否对齐，主电路和控制是不是左右一样宽。一般改两三次。",
]

# buck_precharge_start of the examples: input detection and bypass switch at the left, two loops running from right to left.
EXAMPLE = {'frames': [{'title': 'Buck Converter', 'parts': ['S1', 'D1', 'L1']}],
 'arrangement': {'blocks': {'byp': {'at': ['K1', -2.3], 'faces': {'e': 'n'}},
                            'uv': {'at': ['Vin+0.55', 'byp'], 'faces': {'w': 'n'}},
                            'en': {'at': ['byp+1.6', 'byp']},
                            'im': {'at': ['S1', 'byp'], 'faces': {'w': 's', 'e': 'n', 'n': 'w'}},
                            'il': {'at': ['im+1.1', -3.5], 'flow': 'left'},
                            'ic': {'at': ['il+1.1', 'il'], 'flow': 'left'},
                            'ie': {'at': ['L1.b+0.35', 'il'], 'faces': {'w': 'e', 'e': 'w', 's': 'n'}},
                            'vl': {'at': ['ie+1.0', 'il'], 'flow': 'left'},
                            'vc': {'at': ['vl+1.05', 'il'], 'flow': 'left'},
                            've': {'at': ['vc+1.1', 'il'], 'faces': {'w': 's', 'e': 'w', 's': 'n'}},
                            'vref': {'at': ['ve', 've-0.8'], 'faces': {'e': 'n'}}},
                 'drivers': [{'at': ['K1', -1.0], 'size': [1.9, 0.55], 'inputs': {'byp.y': 's'}},
                             {'at': ['S1', -1.0], 'size': [1.9, 0.55], 'inputs': {'im.y': 's'}}],
                 'via': {'uv.w': [],
                         'drive:byp.y': [],
                         'en.w': [['byp', 'byp+0.55'], ['byp+0.85', 'byp+0.55'], ['byp+0.85', 'en']],
                         'im.w': [['im', 'il']],
                         'ie.s': [],
                         've.s': [['ve', 'Ro.a']]}}}
