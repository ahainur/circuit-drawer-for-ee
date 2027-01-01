# 论文图参考图库

1、内置样图均由本项目的电路工程导出。给模型提供参考图可以帮助确定版式和配色。接线、功率级、端口和采样方向只从当前工程读取。无需先下载论文。

2、对连接本机绘图 MCP 的助手说“把当前工程整理成双栏论文图。展开一组代表模块，其余层叠，独立输出分别画。用奶黄、浅绿、浅蓝从前向后分层，给彩色、黑白和可编辑工程。”有闭环时可再说“请把两个采样方向和驱动对象也标出来。”

3、`paper_references` 按主题返回样图与配色说明。使用 `preview_paper_figures` 在自己的工程上试色，检查每个选项的 `review` 和各页印刷检查。第一张图只代表该组合的第一页。

## 自选本地图库

1、在启动器里选择含 `catalog.json` 的文件夹。可对助手说“先找两张分层架构图，比较端口和图例布局。只取用排版方法，按我的接口表重新绘制。”空白盲测请单独用 `--blind`，该模式同时关闭内置样图和本地图库。

2、`paper_references(query="")` 每页返回至多 3 条，下一页把 `next_offset` 传回 `offset`。查询词用空格分隔，所有词都要命中，英文不区分大小写。用 `category` 选择所画内容，用 `native_only=true` 限定原生图源。六类对应 `circuit`、`control`、`algorithm`、`framework`、`architecture`、`waveform`。依据 `format` 判断实际编辑方式。留意 `estimated` 估绘、`recovered` 补档和 `notes` 中的限制。无原始波形记录时不能代替测量。

3、`include_image=false` 只看检索结果。选定后可传 `reference_id` 看图，`editable=true` 时可再传 `include_source=true` 取 JSON。存在独立模板时同时给出 `component`。原工程不随查询改变。工具不会从索引中的网址下载论文。查看结果意味着将这些资料交给当前使用的模型，请尊重来源和使用许可。

4、索引格式为版本 1 的 JSON 对象，含 `version` 和 `entries`。每条含唯一 `id`、按上面顺序从 1 起的 `category`、实际 `format`、`title`、`collection`、字符串数组 `tags`、`notes`，可附 `provenance`。把 `png` 和可选的 `mono_png`、`json`、`component` 的相对文件名放在 `files` 中，使用斜杠分隔子目录。`sha256` 使用同样的键，填各文件 SHA-256 的小写十六进制摘要。载入预览和图源时核对内容。文件需在库目录内，不支持外部路径。

## 一、按要表达的内容选图

| 主题 | 适合的工程与布局 | 需要核对 |
| --- | --- | --- |
| `interfaces` | 在前层展开一条简单支路，后层各用一个方块，沿右上方向错开 | 每个未共网的端口均有自己的名字和支路。跨线与接点可区分 |
| `phases` | 多相系统。前层完整展开，后层各自引入电源，共用级放在层叠区域外 | 逐个核对共用母线和私有回路，保留独立电容或绕组回线 |
| `feedback` | 简单回路叠加驱动与反馈，复杂回路分为功率图、接口对应图和控制图 | 电流方向、电压极性、互补开关和实际控制端口都能复核。无绑定时不补画假想信号 |
| `power` | 单一功率电路或多级变换器。将器件与引线留在同一分区内 | 不靠电感或器件名推定控制方式。纸面尺寸下仍能读清标注 |

## 二、用同一工程比较颜色

| `palette` | 用途 | 彩色稿 | 黑白版 |
| --- | --- | --- | --- |
| `duo` | 默认。蓝和青区分不同组或信号角色，同一组保持同一色系 | ![蓝青](../src/circuit_drawer/assets/paper-interfaces-duo.png) | ![蓝青黑白](../src/circuit_drawer/assets/paper-interfaces-duo-mono.png) |
| `cream` | 奶黄、浅绿、浅蓝。前层器件较多时可选 | ![奶黄](../src/circuit_drawer/assets/paper-interfaces-cream.png) | ![奶黄黑白](../src/circuit_drawer/assets/paper-interfaces-cream-mono.png) |
| `coral` | 柔粉、奶黄、浅青。多组之间需要按相别对照时可选 | ![柔粉](../src/circuit_drawer/assets/paper-interfaces-coral.png) | ![柔粉黑白](../src/circuit_drawer/assets/paper-interfaces-coral-mono.png) |
| `blue` | 蓝色深浅分层。参考 [AMFE 140](https://color.amfe.space/palette/140) | ![蓝色](../src/circuit_drawer/assets/paper-interfaces.png) | ![蓝色黑白](../src/circuit_drawer/assets/paper-interfaces-mono.png) |
| `teal` | 青色深浅分层。参考 [AMFE 136](https://color.amfe.space/palette/136) | ![青色](../src/circuit_drawer/assets/paper-interfaces-teal.png) | ![青色黑白](../src/circuit_drawer/assets/paper-interfaces-teal-mono.png) |

1、颜色不决定连接。可用元件编号、端口名、实线和虚线交叉核对黑白稿。彩色底图按色相和明度生成，黑白图单独分配灰度。只给较小的变换器符号加细色边，分区和层叠底板用圆角与浅投影。

2、直接打开[三支路可编辑工程](../examples/figures/module_layers_paper.json)中的 `paper-layers`，或[闭环可编辑工程](../examples/closed_loop/buck_vmode_paper.json)中的 `paper-linked`。移动闭环工程时保留同目录下的 [控制器](../examples/closed_loop/buck_vmode.control.json)。

## 三、斜接与层叠

1、可说“共用端口按层叠方向做 45° 斜接，正负分开，保留跨线弧，左侧各相输入单独画”。MCP 选项为 `purpose="power", slanted_bus=true`。在有共用隔离级的示例里，P 主线上方的两根水平引线来自后两层，沿同一条斜线汇接。下方三相各自的谐振电容支路保持独立。工具会拒绝无法核实的斜接。

2、打开[可编辑示例](../examples/closed_loop/sst_cllc/phase_slanted_paper.json)，选择 `phase-power-circuit`。图中空心圆是相的端口，实心点是实际接点。弧线跨越的两根导线在该处不相连。

![共用直流母线的短斜接与独立相输入](../src/circuit_drawer/assets/paper-phases-slanted.png)

3、小型串联整机逐级展示，每级独立着色。外部负载留在分区之外。大电路中重复串联的子模块可用编号方块加一张单元详图。三个及以上单元放不下时，保留首尾和指定详图的单元，用省略号代替中间部分。省略号两端不画短接线，省略部分不能藏有抽头。

## 四、其他参考

| 三相展开 | 采样与驱动 | 功率电路 |
| --- | --- | --- |
| ![三相](../src/circuit_drawer/assets/paper-phases-cream.png) | ![闭环](../src/circuit_drawer/assets/paper-feedback-duo.png) | ![功率](../src/circuit_drawer/assets/paper-power-coral.png) |

1、查看三相展开时可调用 `paper_references(topic="phases", palette="cream")`。查看黑白稿加 `mono=true`。各套样图均随绘图工具提供，无需联网。
