# 数据图：结果曲线、直方图和三维图

数据图画的是结果，不是波形：效率随负载变化、纹波随频率变化、伯德图、谐波对限值线、容差的离散程度。还可以画三维图：两个参数扫出来的曲面，和一排波形或频谱前后排开的瀑布图。随时间变化的波形用 `export_waveform_figure`，一次 THD 读数的频谱用 `export_harmonic_figure`。

一张图是一个单独的小 JSON（`circuit-drawer.data-figure/1`），不写进电路表：它可以同时画几个电路的结果，电路的含义也不依赖它。JSON 里只写“画哪个文件的哪几列、怎么画”，不写任何仿真数值。

## 一、怎么用

1、外部助手经 MCP 调用 `export_data_figure`。第一次只给数据文件，工具列出有哪些列、单位、范围，以及哪些值缺失或待确认，不画图：

```json
{"data": "agent-output/runs/buck/report.json"}
```

2、按列名写 `figure` 再调用一次，得到 PDF、SVG、PNG：

```json
{"kind": "curves", "data": "agent-output/runs/buck/report.json",
 "x": {"column": "output_current", "label": "I_o"},
 "panels": [{"label": "Efficiency", "unit": "%",
             "series": [{"column": "eff", "by": "input_voltage", "label": "V_in = {} V"}]}]}
```

3、命令行重画同一张图，或先看有哪些列：

```bash
circuit-drawer data-figure examples/data_figures/buck_ripple_scan.json -o out/data-figure
circuit-drawer data-figure out/search/run-1/results.json --columns
```

4、数据来源有三种：
   a. `run_design_cases` 的 `report.json`，每行一个工况，列有 `input_voltage`、`output_current` 等工况条件和各个指标编号。
   b. 参数范围搜索的 `results.json`，每行一组参数。列名写结尾就行，如 `L1.value`。
   c. 带表头的 CSV。`_V`、`_A`、`_s`、`_Hz` 等列名后缀当作单位。

5、画出的文件在 `agent-output/data-figures/<名>/`：
   a. `<名>.json` 是图的工程，用到的几列另存在 `data/` 里并记 SHA-256。整个文件夹可以搬走重画。
   b. PDF、SVG、PNG，可另要 TeX。
   c. `<名>.receipt.json` 记下原文件和它的 SHA-256、画了哪些点、哪些点没画以及原因，另附中英文图注。

## 二、哪些值不画

1、没跑成、没稳定、中途停下的点不画，线在那里断开，程序不补点、不插值、不平滑。

2、判定还是“未判定”的读数默认也不画。加 `"unconfirmed": "mark"` 后画成空心符号，图例写明“待确认”。

3、这些点都列在返回值和回执的 `left_out` 里，写图注时要说明缺了什么。从没问过的指标不算缺失，不列。

4、曲面上缺的点留空，在两侧邻点之间打叉；两侧不全有邻点的，叉打在底面上，被曲面挡住几个写在建议图注里。和它相邻的格子只画剩下的三角形。

5、下面几种情况直接拒绝，不出图：
   a. 同一横坐标上有两个不同的值。说明还有别的条件在变，要用 `where` 选定一组，或用 `by` 分成几条线。
   b. 单位对不上，例如把安培列标成伏特。
   c. 文件没写单位，却要标成 `%`、`µH` 这类带倍数的单位。要写 `factor` 说明乘多少，免得 0.97 被印成“0.97 %”。
   d. 快速筛查的数据。
   e. 散点（随机取样、拉丁方取样）连成曲面。能画的点不到网格的一半时也不画。

6、`range` 比数据窄时照画，超出的点数写在返回值的 `outside_range`。竖轴和色条不能比数据窄，窄了会拒绝。

7、数据图不是判定。合格与否仍以 `run_design_cases` 为准。

## 三、字段

### A、曲线（`kind: curves`）

| 字段 | 写法 |
| --- | --- |
| `data` | 一个路径，或 `{名字: 路径}`，最多 12 份 |
| `x` | `column` 必写。另有 `label`、`unit`、`factor`、`scale`（`linear`／`log`）、`range`、`ticks`、`lines`、`bands` |
| `panels` | 1～6 格，上下排，共用横轴。每格 `label`、`unit`、`series`，可加 `scale`、`range`、`ticks`、`lines`、`bands`、`limit` |
| `series` | 每格最多 6 条：`column`、`label`、`data`（哪份数据）、`where`、`by`（按这一列的每个值分一条，标签里 `{}` 代入该值）、`by_factor`、`x`（另一列横轴）、`factor`、`mark`、`line`、`color` |
| `mark` | `line`、`points`、`line+points`、`step`、`stem`（棒状，适合谐波） |
| `lines`、`bands` | 参考线 `[{"at": 5, "label": "额定"}]`，阴影带 `[{"from": 3, "to": 8, "label": "常用负载"}]` |
| `limit` | 阶梯限值线 `{"steps": [[2, 11, 4], [11, 17, 2]], "label": "IEEE 519 limit"}`，每段是起点、终点、限值 |
| `height_cm` | 每格坐标区的高 |

1、单位不同的量上下分格画，不设右侧第二纵轴。

2、`range`、`ticks`、`lines` 这些自己写的数，按所写的 `unit` 理解；没写 `unit` 时按文件的单位，程序不再自动换成 kHz、µH。

### B、直方图（`kind: histogram`）

```json
{"kind": "histogram", "data": "tolerance.csv",
 "value": {"column": "vo_V", "label": "V_o"}, "bins": 20, "scale": "count", "fit": "normal"}
```

1、`bins` 写格数，或各格边界。`scale` 可选 `count`、`percent`、`density`。

2、`fit: normal` 按样本均值和标准差叠一条正态曲线，角上注明样本数、均值和 σ。它只是参照，不代表检验过分布。

### C、三维曲面（`kind: surface`）

```json
{"kind": "surface", "data": "out/search/run-1/results.json",
 "x": {"column": "S1.duty", "label": "Duty ratio"},
 "y": {"column": "RL.value", "label": "R_L", "unit": "Ω", "factor": 1, "scale": "log"},
 "z": {"column": "mean_v", "label": "V_o"}}
```

1、`x`、`y` 要成网格，每个交点一组结果，最多 2500 个点。先用参数范围搜索扫两个参数，组数不够用时命令行加 `--max-cases`，见 [参数范围与 Pareto 比较](PARAMETER_SEARCH.md)。

2、颜色默认表示高度。写 `"color": {"column": "eff", "label": "Efficiency", "unit": "%"}` 时颜色表示另一个量。

3、点与点之间直线相连，不做平滑。`"points": true` 标出每个仿真点。

### D、瀑布图（`kind: waterfall`）

1、几条波形前后排开，每条写一份记录、时间窗和它在纵深轴上的位置：

```json
{"kind": "waterfall", "data": {"a": "runs/L1.csv", "b": "runs/L5.csv"},
 "x": {"label": "Time", "relative": true}, "z": {"column": "i_a_A", "label": "Phase current"},
 "depth": {"label": "L_d", "unit": "mH"},
 "traces": [{"data": "a", "at": 1, "window": [0.16, 0.18]}, {"data": "b", "at": 5, "window": [0.16, 0.18]}]}
```

   a. `at` 写数时按大小排，相差几个数量级时加 `"scale": "log"` 或 `"even"`（等距）。写名字时按书写顺序等距排。
   b. `depth` 加 `"reverse": true`，前后对调。
   c. `"fill": true` 在每条线下面加半透明的幕。

2、频谱：加 `"spectrum": {"frequency_hz": 50, "show_to": 31}`，每条画成各次谐波的尖峰，取法与谐波柱状图、THD 判定完全相同。
   a. 基波比谐波高很多时在图框顶端截断，图注会写明。不想画基波就写 `"show_from": 2`。
   b. `"scale": "rms"` 画有效值，默认画占基波的百分数。
   c. 横轴是谐波次数，写给时间轴的 `relative`、`label`、`unit` 要去掉，留着 `relative` 会被拒绝。
   d. 取样窗不足 100 ms 等达不到判定要求的情况，写在返回值每条的 `warnings` 和图注里。

3、扫参结果：写 `"by": "S1.frequency"`，按这一列的每个值分一条，不用逐条写 `traces`。
   a. 整张图共用的条件写在图的 `where`，某一条自己的写在它的 `where`，两处都算数。同一列只能写在一处。
   b. `where` 只用于结果表。取一段记录用 `window`。

4、圆点：`"mark": "points"` 或 `"line+points"`。再写 `"color": {"column": "mean_v", "label": "V_o"}`，圆点的颜色就表示又一个量，旁边带色条。颜色那个量没有稳定读数的点不画，还未判定的点随 `unconfirmed`，和点高那个量一样处理。

5、一张图 2～24 条。

### E、三维图共有的字段

| 字段 | 写法 |
| --- | --- |
| `limit` | 分段限值 `{"steps": [[2, 11, 15], [11, 17, 7]], "label": "Limit"}`，画成一堵半透明的台阶墙。超过的部分涂红，超了几个点、最多的是哪个写在返回值的 `above_limit`。`range` 以外超过的另记在 `outside_range`，图上没有。这是读数，不是合格判定 |
| `tag` | 图上的名字，如 `"i_a"`，写在空白处的圆角方框里。没有空处时不画，写在返回值的 `tags_without_room` |
| `view` | `{"azimuth": -30, "elevation": 20}`，方位角 -70～70 度，仰角 10～60 度 |
| `aspect` | 三条边的比例 `[1, 1, 0.4]` |
| `map` | 色图：`coral`（默认）、`ember`、`viridis`、`slate`、`gray`。都是从浅到深，黑白打印不会乱序 |

例子：[反极性升降压电路的输出电压曲面](../examples/data_figures/inverting_buck_boost_surface.json)、[同一次扫描的纹波，颜色表示输出电压](../examples/data_figures/inverting_buck_boost_dots.json)、[可控整流的谐波和限值墙](../examples/data_figures/rectifier_harmonics_limit.json)。

### F、文字和配色

1、标签按平常写法：`V_in`、`f_{sw,max}`、`η`、`µH`、`10^3` 会排成下标、希腊字母和上标，其余符号原样印出。

2、`profile` 选 `ieee-single`（单栏）或 `ieee-double`（双栏）。`style` 写配色预设的名字，或一份画法（见下一节）。

3、默认画法照期刊里数据图的样子：近白底、细黑框、极淡网格、刻度朝里、细线。

4、一格里有 2～4 条线、每条旁边都有空位时，名字写在线边的圆角方框里，框边是这条线的颜色。有一条放不下，就全部列到图的上方。

5、限值线是红色，名字写在红边方框里。

6、每条线除颜色外还有各自的符号或线型，黑白打印也分得开。

### G、画法

颜色、线宽、底色、网格和名字的方框集中在一份画法里，用 `style` 传入，没写的字段取默认值：

```json
{"plot": {"ground": "#ffffff", "grid_dash": "dashed", "colors": ["#1f77b4", "#d62728"], "frame": "axes"},
 "space": {"azimuth": -40, "ramp": ["#ffe8a3", "#d9602b", "#5a1020"]}}
```

`plot` 里的底色、边框、刻度、网格、限值线、名字方框和曲线颜色，二维图和三维图共用。

| 管什么 | 字段 |
| --- | --- |
| 曲线颜色、宽度 | `colors`（依次用，不写就取配色预设的颜色）、`curve_pt`、`stem_pt`（棒） |
| 数据点 | `markers`（依次用的符号）、`marker_mm` |
| 底色和边框 | `ground`、`ink`（边框颜色）、`axis_pt`（边框线宽）、`frame`（`box` 四边封闭，`axes` 只留左边和下边） |
| 刻度 | `tick_color`、`tick_pt`、`tick_mm`（0 是不画） |
| 网格 | `grid_color`（`none` 是不画）、`grid_pt`、`grid_dash` |
| 直方图的柱 | `edge_pt`（柱边线宽）、`bar_tint`（填色浓淡，1 是实色） |
| 参考线和阴影带 | `reference_color`、`reference_pt`、`reference_dash`、`band_opacity` |
| 限值线 | `limit_color`、`limit_pt` |
| 待确认的空心点 | `open_color`、`open_pt` |
| 名字的方框 | `label_place`（`beside` 写在线边，`above` 列在图上方）、`label_fill`、`label_border`（`series` 随线的颜色，`ink` 随边框，`none` 不描边）、`label_border_pt`、`label_corner_mm`、`label_pad_mm` |

`space` 只管三维图：

| 管什么 | 字段 |
| --- | --- |
| 视角和盒子 | `azimuth`、`elevation`、`depth`、`height`（后两个是和宽的比）、`rear_color`（后面几条边） |
| 色带 | `ramp`（从低到高 2～12 个颜色；只写一个就从浅到深展开）、`bar_mm`（色条宽） |
| 曲面 | `mesh_pt`（`none` 是不画网线）、`mesh_shade`、`underside`（背面加深多少）、`dot_pt` |
| 瀑布图的曲线 | `trace_pt`、`fill`（下面是否带幕）、`fill_tint`、`fill_opacity`、`ramp_shade` |
| 谐波 | `spike_width`（根部半宽，以次数计）、`spike_pt`、`spike_tint`、`base_pt` |
| 彩色圆点 | `dot_mm`、`dot_edge`、`dot_edge_pt`、`join_color`（连线） |
| 限值墙 | `sheet_color`、`sheet_opacity`、`riser_opacity`（竖直部分）、`sheet_edge`、`sheet_edge_pt`、`step_pt`（每条曲线处的红色台阶）、`over_tint`（超出部分的浓淡） |

1、颜色写 `#rrggbb`。名字里的 `pt` 是线宽，`mm` 是印出来的尺寸，超出范围会报出该写多少。

2、画法里没有数据、通道和限值，写进来会被拒绝。它只改样子，画出来的数不变。

3、颜色不够分时，后面的线自动换线型或符号；连线型也不够时拒绝出图。

4、图里自己写的 `view`、`aspect`、`map`、`fill` 和单条线的 `color` 优先于画法。

5、出图时用的画法随图存进工程文件，重画时照旧。命令行 `--style` 可以换成另一个预设，或写着画法的 JSON 文件。
