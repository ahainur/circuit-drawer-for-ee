"""Soft vector backplates for measured panels, outside all electrical geometry."""

# Sizes in printed cm. About 4.5pt on every edge, plus the down-right shadow.
PAD = .16
DEPTH = .075
EDGE = 2*PAD+DEPTH
RADIUS = .19
# A small offline library. Keep provenance with each palette so a client can
# show the source without visiting a site or transmitting a project.
PALETTES = {
    "blue": {
        "name": "Nature Materials 2025-01", "url": "https://color.amfe.space/palette/140",
        "colors": ["#1A3B58", "#25668E", "#2E7DAC", "#A17523", "#DFBE78"],
        "use": "蓝色功率图。用深蓝标信号，用中蓝的浅色分层。大面积底色不使用金色。",
    },
    "teal": {
        "name": "Nature 2024-11", "url": "https://color.amfe.space/palette/136",
        "colors": ["#306778", "#F37C61", "#89BDC9", "#E3BC9E", "#6EA7A4"],
        "use": "青色功率图。用深青标信号，以同色系浅底区分层级。大面积底色不使用橙色。",
    },
}
PALETTES["duo"] = {
    "name": "蓝青分区", "url": PALETTES["blue"]["url"],
    "sources": [PALETTES[k]["url"] for k in ("blue", "teal")],
    "colors": [*PALETTES["blue"]["colors"][:3], PALETTES["teal"]["colors"][0], PALETTES["teal"]["colors"][4]],
    "use": "同一组沿用同色深浅。用蓝色表示第一类模块和驱动，青色表示第二类模块和反馈。颜色不表示电气连接。",
}
# Layer order is front to back. These are original light tints for the
# publication proofs, not sampled artwork or downloaded figure files.
PALETTES.update({
    "coral": {
        "name": "柔粉 · 奶黄 · 浅青", "colors": ["#FAD6D2", "#FFF0C9", "#D1EAF2"],
        "use": "按相别或层次着色。前层柔粉，中层奶黄，后层浅青。各组同一层保持同色。",
    },
    "cream": {
        "name": "奶黄 · 浅绿 · 浅蓝", "colors": ["#FFF0C9", "#E0EDCF", "#D0E3F6"],
        "use": "适合有大量器件的展开图。奶黄主图，浅绿和浅蓝后层，控制和反馈另作标识。",
    },
})
SURFACES = {key: "frosted" if key == "blue" else "frosted-"+key for key in PALETTES}
MONO = (242, 242, 242)


# Use the source hue in HSL. A simple white mix made the back sheet
# look grey when the native stack added its shadow. Keep saturation on
# broad surfaces and cap it for teal to avoid fluorescent backgrounds.
def wash(source, lightness):
    import colorsys
    h, _, _ = colorsys.rgb_to_hls(*(int(source[i:i+2], 16)/255 for i in (1, 3, 5)))
    saturation = .73 if source == _BLUE[2] else .39
    return "#" + "".join(f"{round(v*255):02X}" for v in colorsys.hls_to_rgb(h, lightness, saturation))


# Standard region palette entries have separate measured greys. Keep the
# three sheets 21+ grey levels apart in the actual monochrome vector export.
# The editor also requires a distinct 8-bit grey for every named swatch.
_BLUE = PALETTES["blue"]["colors"]
_TEAL = PALETTES["teal"]["colors"]
REGION_COLORS = {
    "ice": (wash(_BLUE[2], .936), _BLUE[0], .970),
    "sky": (wash(_BLUE[2], .876), _BLUE[0], .875),
    "slate": (wash(_BLUE[2], .816), _BLUE[0], .780),
    "marine": (wash(_BLUE[2], .765), _BLUE[0], .690),
    "deepsea": (wash(_BLUE[2], .725), _BLUE[0], .600),
    "mist": (wash(_TEAL[4], .936), _TEAL[0], .975),
    "foam": (wash(_TEAL[4], .864), _TEAL[0], .870),
    "lagoon": (wash(_TEAL[4], .824), _TEAL[0], .773),
    "tide": (wash(_TEAL[4], .766), _TEAL[0], .678),
    "reef": (wash(_TEAL[4], .707), _TEAL[0], .580),
    "blush": (PALETTES["coral"]["colors"][0], "#985551", .866),
    "butter": (PALETTES["cream"]["colors"][0], "#8A6C36", .953),
    "aquaice": (PALETTES["coral"]["colors"][2], "#3E7186", .750),
    "leaf": (PALETTES["cream"]["colors"][1], "#52704B", .850),
    "powder": (PALETTES["cream"]["colors"][2], "#416381", .760),
    "porcelain": ("#F1F7FA", "#486679", .685),
}


def palette(surface=None):
    if surface in (SURFACES["coral"], SURFACES["cream"]):
        rose = surface == SURFACES["coral"]
        layers = ("blush", "butter", "aquaice") if rose else ("butter", "leaf", "powder")
        face, middle, rear = (REGION_COLORS[k][0] for k in layers)
        return {"ink": "#243E54", "line": "#295D82", "front": rear,
                "layers": layers, "rails": "porcelain" if not rose else "ice",
                "families": (layers,), "zones": layers, "dual": True,
                "feedback": "#425F4A", "accent": "#E0EED5", "secondary": "#E9F3FC",
                "emphasis": middle, "block": rear, "latent": face,
                "paper": "#F7FAFC", "detail": "#FFF5DD" if rose else "#EEF5E5"}
    blue = ("ice", "sky", "slate", "marine", "deepsea")
    teal = ("mist", "foam", "lagoon", "tide", "reef")
    dual = surface == SURFACES["duo"]
    if surface == SURFACES["teal"]:
        ink, base = _TEAL[0], _TEAL[4]
        line, family = ink, teal
    else:
        ink, line, base = _BLUE[:3]
        family = blue
    secondary = teal if dual else family
    accent_base = _TEAL[4] if dual else base
    face, middle, rear = family[:3]
    return {"ink": ink, "line": line, "front": REGION_COLORS[middle][0],
            "layers": family[:3], "rails": face, "families": (family[1:4], secondary[2:5]),
            "zones": (face, secondary[1], rear), "dual": dual,
            "feedback": _TEAL[0] if dual else ink, "accent": wash(accent_base, .824),
            "secondary": wash(accent_base, .926),
            "emphasis": wash(base, .782), "block": wash(base, .816),
            "latent": wash(base, .89), "paper": wash(base, .975), "detail": wash(base, .932)}


def decorate(box, index, width, mono, surface):
    """Wrap already typeset ink. Reusing the measured box avoids nesting circuitikz.

    Opaque vector bands survive SVG and grayscale conversion. Only constants and
    the renderer's own box identifiers enter TeX, never project text.
    """
    colors = palette(surface)
    fill = colors["paper" if not index else "detail" if index % 2 else "secondary"]
    base = MONO if mono else tuple(int(fill[i:i+2], 16) for i in (1, 3, 5))
    def color(white):
        r, g, b = (round(c+(255-c)*white) for c in base)
        return rf"{{rgb,255:red,{r};green,{g};blue,{b}}}"

    # Set the master node by the ink's real size, measure it once and reuse
    # its corners. Shadows sit behind the panel; the fine light rim is inset.
    return (rf"\sbox{{{box}}}{{\begin{{tikzpicture}}[rounded corners={RADIUS}cm]"
            rf"\node[inner sep={PAD}cm,outer sep=0pt,minimum width={max(0, width-DEPTH):g}cm,"
            rf"minimum height=\dimexpr\CDcardheight-{DEPTH:g}cm\relax] (paperink) {{\phantom{{\usebox{{{box}}}}}}};"
            + "".join(rf"\fill[black!{gray}] ([shift={{({delta:g}cm,-{delta:g}cm)}}]paperink.south west)"
                      rf" rectangle ([shift={{({delta:g}cm,-{delta:g}cm)}}]paperink.north east);"
                      for delta, gray in ((DEPTH, 5), (.055, 9), (.034, 14)))
            + rf"\fill[fill={color(0)}] (paperink.south west) rectangle (paperink.north east);"
            + rf"\draw[draw={color(.70)},line width=.55pt] ([shift={{(.025cm,.025cm)}}]paperink.south west)"
              r" rectangle ([shift={(-.025cm,-.025cm)}]paperink.north east);"
            + rf"\node[inner sep=0pt,outer sep=0pt] at (paperink.center) {{\usebox{{{box}}}}};"
            + r"\end{tikzpicture}}%")
