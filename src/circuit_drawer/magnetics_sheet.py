"""Winding instruction sheet (绕制工艺单) and winding cross-section drawing for designed magnetics.

Turns the recommended design of each inductor and transformer into what a person needs at the bench:
the parts to buy, the winding steps in radial order (turns, conductor, layers, tape), how to close the
core and set the gap, and the readings a finished part must give (inductance, leakage, DC resistance,
turns ratio). The cross-section is a to-scale half window of the ETD set with every layer drawn.
"""
import html
import math

from . import magnetics_windings as mw
from .magnetic_catalog import FERROXCUBE_PQ_E_AL, TDK_PQ_E, core_named

COLOURS = ("#1f5fa8", "#c0392b", "#2e8b57", "#8e44ad", "#d35400", "#16a085")
LEAD_MM = 50  # lead length left at each end of a winding for the wire estimate
MEASURE = "LCR 表 10 kHz、0.3 V（小信号）"


def _core(name):
    return core_named(name)


def _n(value, digits=4):
    return "—" if value is None else f"{value:.{digits}g}"


def _section_names(sections):
    """Readable name of each section: primary halves of an interleaved build are told apart."""
    counts, seen, out = {}, {}, []
    for sec in sections:
        counts[sec["winding"]] = counts.get(sec["winding"], 0) + 1
    for sec in sections:
        seen[sec["winding"]] = seen.get(sec["winding"], 0) + 1
        if counts[sec["winding"]] > 1:
            out.append(f"{sec['winding']}（第 {seen[sec['winding']]} 段，共 {counts[sec['winding']]} 段）")
        else:
            out.append(sec["winding"])
    return out


def _inductor_layout(rec, core):
    """Section data for an inductor designed by the original single-winding path."""
    w = rec["windings"][0]
    per_layer = int(core.bobbin_width * 0.95 // w["outer_mm"]) // w["strands"] * w["strands"]
    return dict(arrangement=None, breadth_mm=core.bobbin_width * 0.95, margin_mm=0.0, build_mm=w["build_mm"],
                room_mm=core.build_height,
                sections=[dict(winding=w["name"], turns=w["turns"], layers=w["layers"], per_layer=per_layer,
                               r0_mm=0.0, r1_mm=w["build_mm"], insulation_after_mm=0.0,
                               conductor=f"φ{w['wire_mm']:g} mm×{w['strands']} 股")])


def layout_of(rec):
    core = _core(rec["core"])
    return rec.get("winding_layout") or _inductor_layout(rec, core), core


def _positions_per_turn(rec, name):
    w = next(x for x in rec["windings"] if x["name"] == name)
    cond = w.get("conductor") or {"type": "round", "strands": w["strands"]}
    return cond["strands"] if cond["type"] == "round" else 1, w


def toroid_svg(ref, rec):
    """To-scale top view of a wound toroid: ring, and every turn of every layer at the inner and outer edge."""
    t, w = rec["toroid"], rec["windings"][0]
    d = w["outer_mm"]
    span = t["od_mm"] + 2 * w["build_mm"] + 4
    scale = 360 / span
    cx, cy = 40 + 180, 50 + 180
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="720" height="470" viewBox="0 0 720 470" font-family="sans-serif" font-size="12">',
           '<rect width="100%" height="100%" fill="#ffffff"/>',
           f'<text x="40" y="22" font-size="15" font-weight="bold">{html.escape(ref)} 绕组俯视（{html.escape(rec["shape"])}，按比例）</text>',
           f'<circle cx="{cx}" cy="{cy}" r="{t["od_mm"] / 2 * scale:.2f}" fill="#b9b9b9" stroke="#555"/>',
           f'<circle cx="{cx}" cy="{cy}" r="{t["id_mm"] / 2 * scale:.2f}" fill="#ffffff" stroke="#555"/>']
    for k, count in enumerate(w["per_layer"]):
        for radius in (t["id_mm"] / 2 - (k + 0.5) * d, t["od_mm"] / 2 + (k + 0.5) * d):
            n = count * (w["strands"] if w["conductor"]["type"] == "round" else 1)
            for j in range(n):
                angle = 2 * math.pi * j / n
                out.append(f'<circle cx="{cx + radius * scale * math.cos(angle):.2f}" cy="{cy + radius * scale * math.sin(angle):.2f}" '
                           f'r="{max(d * scale / 2 - 0.3, 0.4):.2f}" fill="{COLOURS[k % len(COLOURS)]}" fill-opacity="0.75"/>')
    lx = 440
    lines = [f"磁环 {rec['core']}（{rec['material']}）", f"{w['turns']} 匝，{len(w['per_layer'])} 层",
             f"每层匝数：{'、'.join(str(x) for x in w['per_layer'])}", w["conductor_label"],
             f"零偏置电感 {rec['l_zero_bias_h'] * 1e6:.3g} µH", f"稳态峰值电流下 {rec['l_at_steady_h'] * 1e6:.3g} µH",
             f"{rec['check_current_a']:.3g} A 下 {rec['l_at_check_h'] * 1e6:.3g} µH（AL 取 −8 %）"]
    for i, text in enumerate(lines):
        out.append(f'<text x="{lx}" y="{70 + i * 22}">{html.escape(text)}</text>')
    out.append('<text x="40" y="455" fill="#555">灰色为磁环，彩色圆为导线截面：内孔一圈和外圈各画一次，颜色区分层。</text>')
    out.append("</svg>")
    return "\n".join(out)


def section_svg(ref, rec):
    """To-scale half cross-section of the wound part (core window, bobbin, every layer, tape, gap)."""
    if rec.get("family") == "powder":
        return toroid_svg(ref, rec)
    lay, core = layout_of(rec)
    scale = 360 / (2 * core.D)  # px per mm: the window height fills 360 px
    left, top = 40, 50
    leg = core.F / 2
    outer_leg_in, outer_leg_out = core.E / 2, core.A / 2
    yoke = core.B - core.D
    width_mm, height_mm = outer_leg_out, 2 * core.B
    w_px, h_px = left + width_mm * scale + 260, top + height_mm * scale + 60
    x = lambda mm: left + mm * scale
    y = lambda mm: top + mm * scale
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w_px:.0f}" height="{h_px:.0f}" '
           f'viewBox="0 0 {w_px:.0f} {h_px:.0f}" font-family="sans-serif" font-size="12">',
           '<rect width="100%" height="100%" fill="#ffffff"/>',
           f'<text x="{left}" y="22" font-size="15" font-weight="bold">{html.escape(ref)} 绕组截面（{html.escape(rec["shape"])}，半边窗口，按比例）</text>']
    grey = 'fill="#b9b9b9" stroke="#555" stroke-width="0.8"'
    # core: centre leg (half), yokes, outer leg
    out.append(f'<rect x="{x(0)}" y="{y(0)}" width="{leg * scale:.2f}" height="{height_mm * scale:.2f}" {grey}/>')
    out.append(f'<rect x="{x(0)}" y="{y(0)}" width="{outer_leg_out * scale:.2f}" height="{yoke * scale:.2f}" {grey}/>')
    out.append(f'<rect x="{x(0)}" y="{y(height_mm - yoke)}" width="{outer_leg_out * scale:.2f}" height="{yoke * scale:.2f}" {grey}/>')
    out.append(f'<rect x="{x(outer_leg_in)}" y="{y(0)}" width="{(outer_leg_out - outer_leg_in) * scale:.2f}" '
               f'height="{height_mm * scale:.2f}" {grey}/>')
    if rec.get("gap_mm"):
        g = max(rec["gap_mm"] * scale, 2)
        out.append(f'<rect x="{x(0)}" y="{y(core.B) - g / 2:.2f}" width="{leg * scale:.2f}" height="{g:.2f}" fill="#ffffff" stroke="#c00" stroke-width="0.8"/>')
        out.append(f'<text x="{x(0) + 2}" y="{y(core.B) - g / 2 - 4:.2f}" fill="#c00">气隙 {rec["gap_mm"]:.2f} mm</text>')
    # bobbin: tube and flanges
    tube_in, tube_out = leg, core.tube_half
    b0 = core.B - core.bobbin_width / 2
    out.append(f'<rect x="{x(tube_in)}" y="{y(b0 - 0.6)}" width="{max(tube_out - tube_in, 0.3) * scale:.2f}" '
               f'height="{(core.bobbin_width + 1.2) * scale:.2f}" fill="#f3e9c6" stroke="#a08b4a" stroke-width="0.6"/>')
    flange_r = core.tube_half + core.build_height + 0.4
    for yy in (b0 - 0.6, core.B + core.bobbin_width / 2):
        out.append(f'<rect x="{x(tube_in)}" y="{y(yy)}" width="{(flange_r - tube_in) * scale:.2f}" height="{0.6 * scale:.2f}" '
                   'fill="#f3e9c6" stroke="#a08b4a" stroke-width="0.6"/>')
    # winding region starts here
    start_y = core.B - lay["breadth_mm"] / 2
    margin = lay.get("margin_mm") or 0.0
    if margin:
        for yy in (start_y - margin, start_y + lay["breadth_mm"]):
            out.append(f'<rect x="{x(tube_out)}" y="{y(yy)}" width="{lay["build_mm"] * scale:.2f}" height="{margin * scale:.2f}" '
                       'fill="#fff7d6" stroke="#b59a2a" stroke-width="0.5" stroke-dasharray="3 2"/>')
    names = sorted({sec["winding"] for sec in lay["sections"]}, key=[s["winding"] for s in lay["sections"]].index)
    colour = {n: COLOURS[i % len(COLOURS)] for i, n in enumerate(names)}
    for sec in lay["sections"]:
        per_turn, w = _positions_per_turn(rec, sec["winding"])
        d = w["outer_mm"]
        positions = sec["turns"] * per_turn
        r = tube_out + sec["r0_mm"]
        for k in range(sec["layers"]):
            here = min(sec["per_layer"], positions)
            cx = x(r + d / 2 + k * d)
            for j in range(here):
                cy = y(start_y + d / 2 + j * d)
                out.append(f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="{max(d * scale / 2 - 0.3, 0.4):.2f}" '
                           f'fill="{colour[sec["winding"]]}" fill-opacity="0.75" stroke="none"/>')
            positions -= here
        if sec.get("insulation_after_mm"):
            tx = x(tube_out + sec["r1_mm"] + sec["insulation_after_mm"] / 2)
            out.append(f'<line x1="{tx:.2f}" y1="{y(start_y - margin):.2f}" x2="{tx:.2f}" '
                       f'y2="{y(start_y + lay["breadth_mm"] + margin):.2f}" stroke="#d4a017" '
                       f'stroke-width="{max(sec["insulation_after_mm"] * scale, 1):.2f}"/>')
    # legend
    lx, ly = x(outer_leg_out) + 20, top + 10
    for i, (sec, label) in enumerate(zip(lay["sections"], _section_names(lay["sections"]))):
        yy = ly + i * 34
        out.append(f'<rect x="{lx}" y="{yy}" width="14" height="14" fill="{colour[sec["winding"]]}" fill-opacity="0.75"/>')
        out.append(f'<text x="{lx + 20}" y="{yy + 11}">{i + 1}. {html.escape(label)}：{sec["turns"]} 匝，{sec["layers"]} 层</text>')
        out.append(f'<text x="{lx + 20}" y="{yy + 26}" fill="#555">{html.escape(sec["conductor"])}</text>')
    yy = ly + len(lay["sections"]) * 34 + 6
    out.append(f'<line x1="{lx}" y1="{yy + 7}" x2="{lx + 14}" y2="{yy + 7}" stroke="#d4a017" stroke-width="3"/>')
    out.append(f'<text x="{lx + 20}" y="{yy + 11}">绝缘胶带</text>')
    if margin:
        out.append(f'<rect x="{lx}" y="{yy + 18}" width="14" height="10" fill="#fff7d6" stroke="#b59a2a" stroke-dasharray="3 2"/>')
        out.append(f'<text x="{lx + 20}" y="{yy + 28}">安规挡墙，每边 {margin:.1f} mm</text>')
    out.append(f'<text x="{left}" y="{h_px - 18:.0f}" fill="#555">左为中柱（对称轴），从骨架内侧向外依次绕。'
               f'绕组总厚 {lay["build_mm"]:.2f} mm / 骨架可绕厚度 {lay["room_mm"]:.2f} mm。</text>')
    out.append("</svg>")
    return "\n".join(out)


# Ungapped core-set AL (nH/turn²) printed in the core datasheet (low-level test, 25 °C), with its tolerance.
SET_AL = {
    ("ETD29", "N87"): (2200.0, (-0.20, 0.30), "TDK B66358G0000X187 手册第 2 页"),
    ("ETD29", "N97"): (2250.0, (-0.20, 0.30), "TDK B66358G0000X197 手册第 2 页"),
    ("ETD34", "N87"): (2600.0, (-0.20, 0.30), "TDK B66361G0000X187 手册第 2 页"),
    ("ETD34", "N97"): (2650.0, (-0.20, 0.30), "TDK B66361G0000X197 手册第 2 页"),
    ("ETD39", "N87"): (2700.0, (-0.20, 0.30), "TDK B66363G0000X187 手册第 2 页"),
    ("ETD39", "N97"): (2800.0, (-0.20, 0.30), "TDK B66363G0000X197 手册第 2 页"),
    ("ETD44", "N87"): (3500.0, (-0.20, 0.30), "TDK B66365G0000X187 手册第 2 页"),
    ("ETD44", "N97"): (3600.0, (-0.20, 0.30), "TDK B66365G0000X197 手册第 2 页"),
    ("ETD49", "N87"): (3800.0, (-0.20, 0.30), "TDK B66367G0000X187 手册第 2 页"),
    ("ETD49", "N97"): (3900.0, (-0.20, 0.30), "TDK B66367G0000X197 手册第 2 页"),
    ("ETD54", "N87"): (4450.0, (-0.20, 0.30), "TDK B66395G0000X187 手册第 2 页"),
    ("ETD54", "N97"): (4600.0, (-0.20, 0.30), "TDK B66395G0000X197 手册第 2 页"),
    ("ETD59", "N87"): (5300.0, (-0.20, 0.30), "TDK B66397G0000X187 手册第 2 页"),
    ("ETD59", "N97"): (5500.0, (-0.20, 0.30), "TDK B66397G0000X197 手册第 2 页"),
    ("ETD29", "3C90"): (2350.0, (-0.25, 0.25), "Ferroxcube ETD29/16/10-3C90 手册 PDF 第 541 页"),
    ("ETD29", "3C95"): (2860.0, (-0.25, 0.25), "Ferroxcube ETD29/16/10-3C95 手册 PDF 第 541 页"),
    ("ETD34", "3C90"): (2700.0, (-0.25, 0.25), "Ferroxcube ETD34/17/11-3C90 手册 PDF 第 545 页"),
    ("ETD34", "3C95"): (3270.0, (-0.25, 0.25), "Ferroxcube ETD34/17/11-3C95 手册 PDF 第 545 页"),
    ("ETD39", "3C90"): (3000.0, (-0.25, 0.25), "Ferroxcube ETD39/20/13-3C90 手册 PDF 第 551 页"),
    ("ETD39", "3C95"): (3650.0, (-0.25, 0.25), "Ferroxcube ETD39/20/13-3C95 手册 PDF 第 551 页"),
    ("ETD44", "3C90"): (3800.0, (-0.25, 0.25), "Ferroxcube ETD44/22/15-3C90 手册 PDF 第 554 页"),
    ("ETD44", "3C95"): (4640.0, (-0.25, 0.25), "Ferroxcube ETD44/22/15-3C95 手册 PDF 第 554 页"),
    ("ETD49", "3C90"): (4200.0, (-0.25, 0.25), "Ferroxcube ETD49/25/16-3C90 手册 PDF 第 557 页"),
    ("ETD49", "3C95"): (5140.0, (-0.25, 0.25), "Ferroxcube ETD49/25/16-3C95 手册 PDF 第 557 页"),
    ("ETD54", "3C90"): (5000.0, (-0.25, 0.25), "Ferroxcube ETD54/28/19-3C90 手册 PDF 第 560 页"),
    ("ETD54", "3C95"): (6120.0, (-0.25, 0.25), "Ferroxcube ETD54/28/19-3C95 手册 PDF 第 560 页"),
    ("ETD59", "3C90"): (6000.0, (-0.25, 0.25), "Ferroxcube ETD59/31/22-3C90 手册 PDF 第 563 页"),
    ("ETD59", "3C95"): (7340.0, (-0.25, 0.25), "Ferroxcube ETD59/31/22-3C95 手册 PDF 第 563 页"),
}
for shape, (_, _, _, _, materials) in TDK_PQ_E.items():
    for grade, (part, al) in materials.items():
        SET_AL[shape, grade] = al, (-0.20, 0.30), f"TDK {part} 成套磁芯手册"
for shape, materials in FERROXCUBE_PQ_E_AL.items():
    for grade, al in materials.items():
        SET_AL[shape, grade] = al, (-0.25, 0.25), f"Ferroxcube {shape}-{grade} 成套磁芯手册"
# Nominal initial permeability at 25 °C (material datasheets); the catalogue μi above is the hot value.
MU_25C = {"N87": 2200.0, "N97": 2300.0, "3C90": 2300.0, "3C95": 3000.0, "PC40": 2300.0}
ESTIMATE_TOLERANCE = (-0.30, 0.40)  # wider band when AL is estimated rather than printed


def _residual_gap_m():
    """Mating-face gap of a clamped ungapped set, fitted so ETD29 N87 reproduces its printed AL."""
    core = _core("ETD29")
    al, _, _ = SET_AL[("ETD29", "N87")]
    return mw.MU0 * core.ae * 1e-6 / (al * 1e-9) - core.le * 1e-3 / MU_25C["N87"]


def ungapped_al(core_name, material):
    """(AL nH/turn², (low, high) tolerance, source words) of an ungapped core set at room temperature."""
    if (core_name, material) in SET_AL:
        return SET_AL[(core_name, material)]
    core = _core(core_name)
    reluctance = core.le * 1e-3 / MU_25C[material] + _residual_gap_m()
    al = mw.MU0 * core.ae * 1e-6 / reluctance * 1e9
    return al, ESTIMATE_TOLERANCE, (f"估算：材料 25 °C 初始磁导率 {MU_25C[material]:g}，加上按 ETD29 N87 手册 AL 反推的"
                                    f"合缝气隙 {_residual_gap_m() * 1e6:.1f} µm；以磁芯手册的 AL 为准")


def _open_inductance(rec):
    """Ungapped open-circuit inductance of the first winding: (nominal, low, high) H and the source words."""
    n = rec["windings"][0]["turns"]
    al, (lo, hi), source = ungapped_al(rec["core"], rec["material"])
    nominal = al * 1e-9 * n * n
    return nominal, nominal * (1 + lo), nominal * (1 + hi), source


def toroid_sheet(part, image=None):
    rec = part["recommended"]
    w, t = rec["windings"][0], rec["toroid"]
    ref = part["ref"]
    lines = [f"## {ref} 绕制工艺单（粉芯磁环电感）", ""]
    if image:
        lines.extend([f"![{ref} 绕组俯视]({image})", ""])
    length = w["turns"] * w["mlt_mm"] * 1.1 + 2 * LEAD_MM
    lines.extend(["### 物料", "",
                  f"1. 磁环：Magnetics {rec['core']}（{rec['material']}），成品外形约 {t['od_mm']:g}×{t['id_mm']:g}×{t['ht_mm']:g} mm"
                  "（外径×内径×高）。粉芯不开气隙。",
                  f"2. 导线：{w['conductor_label']}，约 {length / 1000:.2f} m（含两端各 {LEAD_MM} mm 引线、10 % 余量）。",
                  "3. 需要时备一个环形电感底座或卧式固定夹。", "",
                  "### 绕制步骤", "",
                  f"1. 绕 {w['turns']} 匝，共 {len(w['per_layer'])} 层，每层匝数依次为 {'、'.join(str(x) for x in w['per_layer'])}；"
                  "导线贴紧磁环，在内孔里排紧，外圈均匀散开，整圈绕满不要挤在一边。",
                  "2. 起头和收尾相隔一小段（约 30°），引线不要交叉，避免首尾匝间电压高的地方挨在一起。",
                  "3. 多层时第二层反向回绕到起点附近，层间包一层胶带。", "",
                  f"### 绕好后的检验（{MEASURE}，20 °C）", "",
                  f"1. 零偏置电感 = 手册 AL {rec['al_nh']:.4g} nH × {w['turns']}² = {rec['l_zero_bias_h'] * 1e6:.4g} µH，"
                  f"在 {rec['l_zero_bias_h'] * 0.92e6:.4g}～{rec['l_zero_bias_h'] * 1.08e6:.4g} µH（AL ±8 %）内合格。",
                  f"2. 有直流偏置电源或电感分析仪时：在稳态峰值电流 {part['inputs'].get('steady_peak_a', 0):.3g} A 下电感应不低于设计值 "
                  f"{part['inputs']['inductance'] * 1e6:.4g} µH（按 AL 下限算约 {rec.get('l_at_steady_low_h', rec['l_at_steady_h']) * 1e6:.4g} µH）；"
                  f"在 {rec['check_current_a']:.3g} A 下约 {rec['l_at_check_h'] * 1e6:.3g} µH（按 AL 下限估算）。",
                  f"3. 直流电阻 {w['rdc_20c_ohm'] * 1e3:.3g} mΩ，不超过它的 1.1 倍。",
                  f"4. 装到样机满载运行到温度稳定，温升应接近估算的 {rec['temperature_rise_k']:.3g} K。粉芯在高温下会慢慢老化（尤其铁粉），"
                  "长期温度不要超过材料手册的推荐值。", ""])
    return "\n".join(lines)


def sheet(part, settings, image=None):
    """Markdown winding instruction sheet for one designed part."""
    rec = part["recommended"]
    if rec.get("family") == "powder":
        return toroid_sheet(part, image)
    lay, core = layout_of(rec)
    ref, kind = part["ref"], part["kind"]
    lines = [f"## {ref} 绕制工艺单（{'电感' if kind == 'L' else '变压器'}）", ""]
    if image:
        lines.extend([f"![{ref} 绕组截面]({image})", ""])
    lines.extend(["### 物料", ""])
    gap = rec.get("gap_mm")
    items = [f"磁芯：{rec['shape']} 一对，材料 {rec['material']}；"
             + ("不开气隙。" if gap is None else f"中柱研磨气隙 {gap:.2f} mm（或买不开气隙的磁芯，三柱各垫 {rec['spacer_mm']:.2f} mm 垫片）。"),
             (f"骨架：{core.bobbin_part}（Ferroxcube {core.mount}单槽骨架，或同尺寸），引脚数按电路板选。" if core.bobbin_part
              else f"骨架：{core.name} 卧式单槽骨架（Ferroxcube CPH 系列或同尺寸），引脚数按电路板选。")]
    if rec.get("core_part"):
        items[0] += f" 无气隙磁芯订购料号 {rec['core_part']}。"
        if rec["core_part"].startswith("B"):
            items[1] += " 绕线尺寸取该参考骨架。装配前按所购骨架图核对中柱配合、绕宽和可绕厚度。"
    for w in rec["windings"]:
        label = w.get("conductor_label") or f"φ{w['wire_mm']:g} mm 漆包线 {w['strands']} 股并绕"
        length = w["turns"] * w["mlt_mm"] * 1.1 + 2 * LEAD_MM
        items.append(f"{w['name']} 绕组导线：{label}，每根约 {length / 1000:.2f} m（含两端各 {LEAD_MM} mm 引线、10 % 余量）。")
    items.append(f"聚酯绝缘胶带，宽 {core.bobbin_width:.0f} mm（与骨架绕线宽度相同）。")
    if lay.get("margin_mm"):
        items.append(f"挡墙胶带，宽 {lay['margin_mm']:.1f} mm，厚度绕到与绕组齐平。")
    lines.extend(f"{i}. {t}" for i, t in enumerate(items, 1))
    lines.extend(["", "### 绕制步骤（从骨架内侧往外）", ""])
    steps = []
    if len(rec["windings"]) > 1:
        steps.append("所有绕组按同一方向绕，每个绕组都从同名端（•）起头；起头、收尾分别标记好再焊到骨架引脚上。")
    if lay.get("margin_mm"):
        steps.append(f"骨架两端先各绕一圈宽 {lay['margin_mm']:.1f} mm 的挡墙胶带，后面每个绕组都绕在两道挡墙之间，引出线套绝缘套管穿过挡墙。")
    names = _section_names(lay["sections"])
    halves = {}
    for sec, name in zip(lay["sections"], names):
        per_turn, _ = _positions_per_turn(rec, sec["winding"])
        per_layer_turns = max(1, sec["per_layer"] // per_turn)
        counts = [min(per_layer_turns, sec["turns"] - k * per_layer_turns) for k in range(sec["layers"])]
        strands = "，同一匝的几股并排在同一层" if per_turn > 1 else ""
        text = f"绕 {name}：{sec['turns']} 匝，{sec['conductor']}，" + (
            f"共 {sec['layers']} 层，由内往外各层 {'+'.join(map(str, counts))} 匝{strands}，排紧不交叉。" if sec["layers"] > 1
            else f"1 层绕完（这一层最多能排 {per_layer_turns} 匝{strands}），排紧不交叉。")
        if sec.get("insulation_after_mm"):
            wraps = round(sec["insulation_after_mm"] / mw.TAPE_MM)
            text += (f"绕完包 {wraps} 层胶带（原副边之间的加强绝缘）。" if wraps >= mw.SAFETY_TAPE_LAYERS
                     else "绕完包 2 层胶带。")
        steps.append(text)
        halves.setdefault(sec["winding"], 0)
        halves[sec["winding"]] += 1
    for wname, count in halves.items():
        if count > 1:
            steps.append(f"{wname} 分 {count} 段绕：第 1 段的收尾接第 2 段的起头，两段串联、同一方向，合起来 "
                         f"{next(w['turns'] for w in rec['windings'] if w['name'] == wname)} 匝。")
    steps.append("最外层包 2 层胶带收口。")
    if gap is None:
        steps.append("插入两半磁芯，用磁芯夹或胶带夹紧，磁芯端面保持干净、不留气隙。")
    else:
        steps.append(f"插入两半磁芯：中柱已研磨 {gap:.2f} mm 的直接合紧；用垫片时三柱各垫 {rec['spacer_mm']:.2f} mm，"
                     "垫片放在骨架外，夹紧后再测电感量，偏大就加厚垫片、偏小就减薄。")
    lines.extend(f"{i}. {t}" for i, t in enumerate(steps, 1))
    lines.extend(["", f"### 绕好后的检验（{MEASURE}，20 °C）", ""])
    checks = []
    inputs = part["inputs"]
    first = rec["windings"][0]
    if kind == "L":
        checks.append(f"电感量 {inputs['inductance'] * 1e6:.4g} µH，±10 % 内合格；超出就调气隙。")
    elif inputs.get("magnetizing_inductance"):
        checks.append(f"{first['name']} 端开路电感（其余绕组开路）≈ 励磁电感 {inputs['magnetizing_inductance'] * 1e6:.4g} µH，"
                      "±10 % 内合格；超出就调气隙。")
    else:
        nominal, low, high, source = _open_inductance(rec)
        al = nominal / first["turns"] ** 2 * 1e9
        values = (f"{first['name']} 端开路电感（其余绕组开路，不开气隙）AL×N² = {al:.4g} nH × "
                  f"{first['turns']}² = {nominal * 1e3:.3g} mH")
        if (rec["core"], rec["material"]) in SET_AL:
            checks.append(f"{values}，在 {low * 1e3:.3g}～{high * 1e3:.3g} mH 内合格（AL 依据：{source}）。")
        else:
            checks.append(f"{values}（估算）。验收时查实际料号的成套 AL 和公差，乘以匝数平方。{source}。")
    for name, value in (rec.get("leakage_h") or {}).items():
        checks.append(f"漏感：{first['name']} 端测、{name} 短路，约 {value * 1e6:.3g} µH（估算，±30 %）。")
    for w in rec["windings"]:
        rdc20 = w.get("rdc_20c_ohm")
        if rdc20 is None:
            rdc20 = w["rdc_ohm"] * (1 / (1 + 0.00393 * (settings["temperature_c"] - 20)))
        checks.append(f"{w['name']} 直流电阻 {rdc20 * 1e3:.3g} mΩ，不超过它的 1.1 倍；明显偏大查焊点和股线是否都接上。")
    if kind != "L":
        for w in rec["windings"][1:]:
            checks.append(f"匝比：{first['name']} 加 1 V、10 kHz 正弦，{w['name']} 开路电压约 {w['turns'] / first['turns']:.4g} V（误差 1 % 内）。")
    if lay.get("margin_mm"):
        checks.append("原副边之间按所依据安规标准的耐压值做 1 分钟耐压测试，不击穿、漏电流不超标。")
    checks.append(f"装到样机满载运行到温度稳定，温升应接近估算的 {rec['temperature_rise_k']:.3g} K；明显偏高先查饱和（电流波形尖峰）。")
    lines.extend(f"{i}. {t}" for i, t in enumerate(checks, 1))
    notes = []
    leak = rec.get("leakage_h") or {}
    if len(leak) > 1 and max(leak.values()) > 1.5 * min(leak.values()):
        notes.append("两个副边半绕组漏感差别大（一个贴着原边、一个在外面），两半换流不对称。"
                     "可把两半副边双线并绕（同一层里交替排），两半漏感就基本相同。")
    alt = rec.get("alternative")
    if alt and "copper_w" in alt:
        word = "交错绕法（原边分两半夹住副边）" if alt["arrangement"] == "interleaved" else "依次绕法"
        leak_alt = "、".join(f"{k} {v * 1e6:.3g} µH" for k, v in alt["leakage_h"].items())
        notes.append(f"同样的磁芯和匝数改用{word}：铜损 {alt['copper_w']:.3g} W（本方案 {rec['copper_w']:.3g} W），漏感 {leak_alt}。")
    sim_leak = inputs.get("simulated_leakage")
    if leak and sim_leak:
        notes.append(f"仿真里填的漏感是 {sim_leak * 1e6:.3g} µH，设计估算 {min(leak.values()) * 1e6:.3g}～{max(leak.values()) * 1e6:.3g} µH："
                     "差别大时请把估算值回填到仿真里复核。")
    elif leak:
        notes.append("仿真里没有填漏感：可把估算值回填到变压器的 leakage_inductance 里复核开关过程（尖峰、占空比丢失）。"
                     "LLC、DAB 里与变压器串联的电感也可以把这部分漏感算进去，外加电感相应减小。")
    if notes:
        lines.extend(["", "### 说明", ""])
        lines.extend(f"{i}. {t}" for i, t in enumerate(notes, 1))
    lines.append("")
    return "\n".join(lines)


def document(report, images):
    """Whole winding sheet file; images: {ref: relative SVG path}."""
    lines = [f"# {report['circuit']} 磁件绕制工艺单", "",
             "按磁件设计的推荐方案整理，给绕样品的人用。计算依据、各磁芯的比较和数据来源见 magnetics.md。", ""]
    count = 0
    for part in report["parts"]:
        if part.get("recommended"):
            lines.append(sheet(part, report["settings"], images.get(part["ref"])))
            count += 1
    if not count:
        lines.extend(["没有通过全部检查的方案，没有工艺单。原因见 magnetics.md。", ""])
    return "\n".join(lines)
