# 总览图示例

1. `three_phase_buck.json`：三相交错并联同步 Buck 的主电路工程，带控制器、两条保护和一张名为 `overview` 的整页总览图。在编辑器里打开后，“论文插图 → 组合出图”选 `overview` 即可预览；外部助手用 `render_candidate(..., composition_id="overview")` 导出。
2. `waveform-figures/ripple`、`waveform-figures/load_step`：两幅波形图工程，由 `export_waveform_figure` 从同一电路的开关级仿真记录里截出。为了减小体积，负载突变一段每 20 个采样保留 1 个，两份数据都只留 7 位有效数字；它们只用来演示排版，不作为测量依据。
3. 参数是为演示自拟的，不对应任何赛题。输入电源写了 10 mΩ 内阻：电源直接并着开关的输出电容时，PLECS 会因为状态约束拒绝仿真。
