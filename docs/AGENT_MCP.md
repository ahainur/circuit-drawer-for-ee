# Agent 与本机 MCP 绘图接口

## 只做一件事

1、直接说要拿到什么。模型按每次请求选择操作，不用先报模式或工具名。只说“画个拓扑图”时，默认给普通线图的 PDF 和 SVG。指定了格式就按指定格式交付。电赛整题、写报告和做汇报默认不启动论文图预览，需要时可以说“请把主电路整理成论文图”或“美化出图”。所有操作都受工作目录和原有校验约束。

| 用户说法 | 一次调用的例子 |
| --- | --- |
| 画个 Vienna 整流器的拓扑图 | `render_candidate(template="vienna_rectifier")` |
| 半桥 LLC 谐振变换器，只给 PDF | `render_candidate(template="llc_halfbridge", formats=["pdf"])` |
| 给我 Boost 普通拓扑图，SVG 和 PDF，别仿真 | `render_candidate(template="boost", formats=["svg","pdf"])` |
| 跑一次默认 Buck，给我 18～20 ms 的平均值和 CSV | `simulate_candidate(template="buck", window=[0.018,0.020])` |
| 用已有 buck.json，把 Vin 改到 18 V、RL 改为 8 Ω，跑一次，原文件保留 | `simulate_candidate(path="buck.json", components={"Vin":{"dc":"18"},"RL":{"value":"8"}})` |
| 只读现有波形，看 18～20 ms 输出电压和电感电流的均值 | `measure_waveform(path="circuit.csv", signals=["v_out_V","i_L_A"], statistic="mean", window=[0.018,0.020], auto_recheck=false)` |

2、`render_candidate` 和 `simulate_candidate` 每次只提供一种来源，选电路模板 `template`、工作目录内的工程 `path` 或本次会话的 `candidate_id`。表中改值和读波形所用的编号与列名来自 Buck 示例，其他工程请使用实际名称。改值沿用 `set_simulation` 规则，返回新候选和改动清单。继续微调时可复用返回的 ID。要留一份工程再明确要求另存。控制图模板、指定纸宽或指定仿真预设仍可分步建立候选。

3、半桥、全桥、交错、同步整流等变体请核对 `capabilities` 中的 `templates.circuit` 和 `template_titles`，选用准确名称。用模板直接出图和仿真会返回 `template` 与 `template_title`，使用别名时还会返回 `template_alias`。简称有多种解释时先选定变体，例如 `llc` 可能指全桥、半桥或输入并联输出串联的双模块。直接用 `template` 或 `path` 导出普通拓扑图时，默认同时生成 PDF 和 SVG。分步调用原有的 `candidate_id` 接口时，请明确传 `formats=["pdf","svg"]` 取得两者。

4、只有自带仿真设置的模板能直接运行。用 `capabilities` 的 `templates_with_simulation` 查名单。没有设置时，工具会返回可继续使用的候选 ID，先调用 `set_simulation` 配好参数再运行。需要示例值时可用 `fill_defaults=true`，仍需核对参数和模型。改值后 `template_simulation_note` 说明模板原始设置，实际调整见 `changes`。

5、`window` 只选取读数区间，单位为秒。改仿真时长用 `transient`，例如只观察启动前 2 ms 可以传 `transient={"stop":"2m"}`。用户明确只查 CSV 或不要复跑时用 `auto_recheck=false`，需要判稳则给 `check_steady` 传 `extend=false`。问稳态限值或是否合格时，应先核对稳态窗口和步长复核证据。若证据不足，说明目前能读到的数值和还缺的证据，不能用启动段极值代替稳态结论。

6、专项分析只补必要的前置步骤和检查。给出整题并要求设计到验收时继续走完整流程，遵守确认和证据要求。模型可通过 `capabilities` 的 `task_scopes` 查看三类任务的工具示例。服务只收到调用参数，任务范围由模型根据当轮要求选择。

## 系统架构图

1、按现场设备、控制器、远程服务等分层画图时，先读 `table_reference(kind="architecture")`。把层、部件、接口和连接写成 `system_architecture` 表。用 `preview_paper_figures(purpose="architecture", architecture=表, profile="double")` 生成，也可改传工作区内的 `path`。下面的内容可存为 `site.architecture.json`。

```json
{
  "kind":"system_architecture","style":"light","size":[508,150],"layers":[
    {"id":"control","header":"corner","title":"Control","box":[2,3,504,50],
     "components":[
       {"id":"logic","title":"Controller","box":[144,14,220,30],"icon":"chip",
        "ports":{"read":{"side":"s","direction":"in","protocol":"Modbus"}}}]},
    {"id":"field","header":"corner","title":"Field","box":[2,89,504,56],
     "components":[
       {"id":"meter","title":"Meter","box":[144,14,220,30],"icon":"meter",
        "ports":{"send":{"side":"n","direction":"out","protocol":"Modbus"}}}]}],
  "links":[{"from":"meter.send","to":"logic.read","type":"data","label_box":[263,65,55,16]}]
}
```

2、核对 `options[0].evidence.interfaces` 里的两端、协议、方向及所属层，再核对 `review`、彩色、黑白校样和 PDF 字号。每次预览另存源表、PNG、SVG、PDF 和 TeX。修改时把 `options[0].project` 传回 `path`，文件和内联表二选一。

3、内联新建默认使用 `style=light` 和 `header=corner`，新副本会记录选择。可在重点部件上单独指定 `color`。要保留旧工程外观，请按 `path` 打开，旧文件省略样式和标题位置时仍用 `standard` 和 `left`。手写文件请像上例一样明确填写这两项。左上角为标题留出 86 × 16 的区域，跨层线避开此处。

4、架构图只校验声明的逻辑连接。需要从已有电路检查实际引脚时用 `purpose="structure"`。架构表不能作为电路工程进入仿真。

## 科研方法框架图

1、按研究内容画目标、方法、环境、训练与反馈时，先读 `table_reference(kind="framework")`。让模型把论文原文或参考图整理成一份独立的 `research_framework` 表。文字、公式、箭头方向与不确定的下标都需要对照原稿。曲线只作原理示意，实测图用 `export_waveform_figure`。

2、调用 `preview_paper_figures(purpose="framework", framework=表, profile="double")`。也可只传 `purpose="framework"` 和工作区内的 `path`，例如 `method.framework.json`。文件和表二选一。框架图直接用表内的配色和语言，无需电路工程、候选 ID 或网表。可把下面的内容直接保存为 `method.framework.json`，上行表示动作，下行返回状态。`box` 的四个数依次为左、上、宽、高，`via` 中各点相对于全页左上角。完整字段用 `table_reference(kind="framework")` 查询。

```json
{
  "kind": "research_framework",
  "size": [508, 100],
  "nodes": [
    {"id": "actor", "box": [30, 12, 184, 40], "text": "Policy $\\pi_\\theta$", "color": "blue"},
    {"id": "env", "box": [294, 12, 184, 40], "text": "Environment", "color": "green"}
  ],
  "links": [
    {"from": "actor.e", "to": "env.w"},
    {"from": "env.s", "via": [[386, 80], [122, 80]], "to": "actor.s"}
  ]
}
```

3、`options[0].project` 是可复用的 JSON。`pages[0].files` 提供 PDF、SVG、PNG 和 TeX，`monochrome` 包含黑白校样。`mono=false` 只出彩色，`include_image=false` 只回文件信息。每次另建目录，保留前一版。修改 JSON 后仍用上述 `purpose` 和 `path` 重画。

4、交稿前检查 `print_checks` 和 `review`。先按报告中的节点名处理文字超框、重叠和穿字连线，再按最终栏宽核对 PDF 的正文和脚标。另需目视核对图例、箭头尖端、支路连接处和下标含义。框架图只表达研究方法，不参与电气校验或仿真。

## 从现有电路生成论文图

1、可以说“把当前工程整理成双栏论文图，重复模块层叠，闭环标出采样和驱动，给我彩色、黑白和可编辑版本。”调用 `preview_paper_figures(path="main.json", profile="double")`。工程已打开时改传 `candidate_id`，两者选一。输出写入工作区，可再次打开 `project`。建议保留工程依赖的控制文件及素材。

2、`purpose="auto"` 先比较导出后字号、下标、线宽和纸面尺寸，同样清晰时优先表现实际绑定的闭环。若整张控制图已超出论文图高，另给按栏宽排版的长图供核查。仅推荐功率页时，`review` 会注明缺少闭环。检查每页的 `print_checks` 和 `review` 后再交稿。需要功率总图与模块详图时用 `power`，只看结构用 `structure`，只检查闭环表达用 `control`。单独生成重复模块层叠候选可用 `compose_paper_view(intent="layers")`。共同端口必须接到同一实际网络。新展开的模块图会尝试让各自独立且回线共网的单个负载跟随所属层平移。若版面有冲突，先退回外排，仍放不下时再尝试接口图及详图。不同端口的引脚分组、不同实例的参数和互补驱动均需保留。

2a、对共享正、负输出的分相整机，调用 `preview_paper_figures(path="main.json", purpose="power", slanted_bus=true, profile="double")`，将各相的共网输出沿层叠方向用 45° 短线连接，保留正负母线间的绝缘跨线。若整机还有共用隔离级，后层从缺口边缘水平引出，在 P 主线上方共用一条斜线。分相整机省略该选项时使用直连。该选项也可要求简单并联模块提供已验证的斜接，不能与 `control` 或 `structure` 同用。若选择 `auto` 并指定斜接，返回的 `purpose` 为 `power`。

2b、按接线选择布局。简单并联支路直接展开前层，后层一层一个块，共用端自动汇接。独立供电的小型串联系统逐级展开，各自的电源跟随所属级。大电路内部串联的小单元可用编号和一张共享详图表示。保留 `module_layers.expand_front`，改线后重新生成。只有明确要接口总览时才选 `structure`。

3、`palette` 默认 `duo`，还可选 `cream`、`coral`、`blue` 或 `teal`。先用 `paper_references(topic="phases", palette="cream")` 看样图。可选主题还包括 `interfaces`、`feedback`、`power` 与 `all`。设 `mono=true` 查看灰度版。所有样图在本地，无需上传工程或下载论文。见[论文图参考](PAPER_GALLERY.md)。

4、工具默认比较至多两个方案。按 `recommended` 在 `options` 中找到对应 `mode`，逐页查看 `pages` 与 `monochrome` 的 PDF、SVG 或 PNG。消息只附各方案第一页和推荐方案的黑白首页。设 `include_image=false` 仅返回清单。设 `compare=false` 在得到无待查项的方案后停止，设 `mono=false` 省略黑白导出。

5、核对 `evidence` 中的引脚或信号方向，查看 `review`、`declined` 和每页的 `print_checks`。缺少可核实的采样和驱动时，普通控制子图仍可能被保留，不能据此声称已经画出反馈路径。改线后重新生成。若要调整，请编辑候选后调用 `render_candidate`。工程核对只保证本次变更没有改变受保护的电路内容，电路性能需另作仿真或实测。

## 论文图参考库与空白盲测

1、普通出图时，在启动器“连接外部助手”中选择论文图参考库，或给服务加 `--paper-library "D:/Paper References"`。所选文件夹内应有 `catalog.json`，并与图纸工作目录彼此独立。索引在服务启动时只读加载，更新后请重连。未选本地库时，原来的内置样图仍可用。

2、要求论文图时，可先用 `paper_references(query="电表", include_image=false)` 查找编号，或用 `paper_references(category="architecture", native_only=true)` 查找有原生架构接口的例子。再用 `paper_references(reference_id="选中的编号", include_source=true)` 查看该项预览、可编辑原表和可选的组件。模型能看到选中的资料。只挂载允许交给该模型的内容。参照物的接线、器件参数和读数不能当作当前工程的依据。

3、空白盲测要在新会话使用独立空目录。勾选“空白盲测”，或运行 `circuit-drawer-mcp --workspace "D:/New Exam" --blind`。服务不注册 `paper_references`，不读取参考库索引，预览也不返回参考卡。即使同时指定了独立的库目录也不会启用。通过 `capabilities` 核实 `blind=true` 和 `paper_library.enabled=false`。表格语法、绘图和检查仍可用。不要在该会话另接普通模式的服务或能读取答案目录的文件工具。

4、`--unattended` 单独控制是否需要人工确认。空目录、提示词中的“盲测”和运行测试前的 `blind-check` 均不会切换已启动服务的模式。切换时请重启服务并用新会话，避免先前读取的资料留在上下文中。

## 一、安装与启动

1、使用带有 **连接 Codex / DeepSeek Harness…** 按钮的启动器，点击并选择一个图纸文件夹。在 Windows 上用 PowerShell 执行复制的命令。助手使用自己的模型配置，手工绘图、本机仿真和这个接口都可直接使用。

需要助手独立完成工程时，在连接窗口勾选 **无人模式**，再复制注册命令或保存 Harness 配置。方案、仿真结果和出图清单都可以留档，助手会自行继续。默认模式会把这三个阶段的页面交给用户确认。

2、**Codex**。点 **复制 Codex 注册命令**，运行后执行 `codex mcp get circuit_drawer --json` 确认工作目录，在新的 Codex 对话中使用。重复注册同名服务会切换它的图纸目录。

3、**DeepSeek Harness**。点 **保存 Harness 配置并复制启动命令**，将附加配置保存为 YAML，运行复制的 `dsh web --patch …`。已有 profile 可在其启动命令中加同一 `--patch` 参数。用 `dsh web --patch "配置文件路径" --dump-config` 可核对 `mcp-circuit-drawer` 和工作目录。启动后工具名称以 `mcp__circuit_drawer__` 开头。[DeepSeek Harness MCP 客户端](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/mcp/mcp-client/README.zh.md)

4、在任一助手中试说：“从 Buck 模板起图，使用 Buck 示例工况，先仿真，再将 L1 从 500 µH 改成 1 mH。比较两次最后一个开关周期的电感电流峰峰值，保存新图并导出 SVG。”服务连接期间可以接着修改同一候选。重开客户端后可读取已保存的 JSON 继续。

### 源码安装与其他 MCP 客户端

1、具有 MCP 接口的源码版本提供 `circuit-drawer-mcp` 命令。Windows 安装版也可运行 “circuit-drawer.exe mcp --workspace 图纸目录”。使用 Python 3.10 或更新版本安装可选依赖。在源码根目录运行下面的命令。

```powershell
python -m pip install -e ".[mcp]"
circuit-drawer-mcp --workspace "D:/Circuit Projects"
```

选器件（`choose_parts`）按损耗排序开关管、算热态导通电阻和结温，要可选的损耗库 powerdesignkit（不在上面的可选依赖里）。Windows 安装包从 3.0.0 起附带这个库；用 Python 安装的版本不含，目前也没有公开下载；有源码权限的在同一 Python 环境执行 `python -m pip install <powerdesignkit 源码目录>`。没装时 `choose_parts` 照样列出耐压和电流够的开关管，但不替你选，并在回答的 `loss_library` 里写明缺这个库和装法；`next_step` 会说哪些开关没绑定，这时要估效率就在 `efficiency_estimate` 的 `losses` 里手填开关损耗，并把 `power_file` 里原有的 `losses` 各项（辅助用电、采样电阻）一起写上，因为 `losses` 会整表替换文件里的。

在 MCP 客户端的服务器启动参数中追加 `--unattended` 即可启用无人模式，例如 `circuit-drawer-mcp --workspace "D:/Circuit Projects" --unattended`。切换模式后重新启动该服务。

**先核对权限。** `--unattended` 处理服务内的检查点，客户端仍可能请求工具审批。需要用户确认方案的任务保留交互模式。只对信任的服务预先授权，使用配置里的实际服务名。整题实跑要用到二三十种工具，只放行几项时其余工具第一次调用仍会停下等审批，所以无人值守时按下表放行整个服务、把清理单独留作确认；只画图、只读结果等单项任务可以逐个工具放行。开始前先试 `capabilities` 和 `list_documents`，核对工作目录和可见文件。只读调用成功只说明连接可用，写入和作业仍按客户端规则判断。

| 客户端 | 无人值守实跑（整服务放行，清理仍确认） | 只放行几项 |
| --- | --- | --- |
| [Antigravity](https://antigravity.google/docs/permissions/) | 保留 Auto 或 Request Review。Allow 加 `mcp(circuit_drawer/*)`，Ask 加 `mcp(circuit_drawer/cleanup_outputs)`。优先级为 Deny、Ask、Allow，清理照样询问。Turbo 还会关闭终端沙盒并扩大文件权限，运行本服务无需切换 | Allow 里逐项写 `mcp(circuit_drawer/capabilities)` 等 |
| [Gemini CLI](https://geminicli.com/docs/tools/mcp-server/) | `mcpServers.circuit_drawer` 下写 `"trust": true` 和 `"excludeTools": ["cleanup_outputs"]`。`trust` 覆盖整个服务，所以把清理排除在外，排除的工具不可用 | 不写 `trust`，用 `"includeTools": [...]` 限定可见工具，其余逐次审批 |
| [Claude Code](https://code.claude.com/docs/en/permissions) | `permissions.allow` 加 `mcp__circuit_drawer`，`permissions.ask` 加 `mcp__circuit_drawer__cleanup_outputs` | `permissions.allow` 逐项写 `mcp__circuit_drawer__capabilities` 等 |
| [Codex](https://developers.openai.com/codex/mcp/) | 支持此项的版本在 `config.toml` 的 `[mcp_servers.circuit_drawer]` 设 `default_tools_approval_mode = "approve"`，在 `[mcp_servers.circuit_drawer.tools.cleanup_outputs]` 设 `approval_mode = "prompt"`。可选值为 `auto`、`prompt`、`writes`、`approve`，`writes` 会询问未标只读的工具 | 服务级设 `"prompt"`，在 `[mcp_servers.circuit_drawer.tools.<工具名>]` 逐项设 `approval_mode = "approve"` |

**清理和计时。** `cleanup_outputs` 可以删除或精简波形，建议保留确认，或在无人值守时禁用。遵守客户端和组织的限制，遇到审批时记录开始和恢复时间。12-12 的一次 Antigravity 会话中，28 种工具各在首次调用出现权限相关等待，后续 441 次具名调用未见相同记录。其他版本、会话和策略下以实际记录为准。

2、工作目录须已存在。服务通过标准输入输出与 MCP 客户端通信，客户端负责启动和关闭进程。出图默认写入工作目录的 `agent-output`，可用 `--output-dir` 指定工作目录内的其他位置。PDF 使用现有 LaTeX 工具，SVG 和 PNG 同时使用 Poppler。`capabilities` 返回本机可用格式。

3、采用 `command` 和 `args` 配置的 MCP 客户端可填写下面的服务器定义。请将 Python 路径与工作目录替换为实际位置，并将定义加入客户端对应的 MCP 配置区。

```json
{
  "command": "D:/CircuitEnv/Scripts/python.exe",
  "args": [
    "-m", "circuit_drawer.mcp_server",
    "--workspace", "D:/Circuit Projects"
  ]
}
```

4、外部客户端使用它自己的模型和 API 设置。MCP 服务执行本机图纸操作。编辑器内置 Agent 使用“AI 接口设置”中的模型与密钥，操作方法见第四节。

4a、工具调用失败时，返回的错误文字就是程序给出的原因，例如“当前工程没有关联闭环控制器”或保存被拒时的前几条校验错误，助手可据此修改下一次调用。原因以“程序内部错误”开头时，说明是程序缺陷而不是表格写法问题，请保留这次调用的参数并反馈。手写或修改坐标表前，可先调用 `table_reference` 查字段写法。

5、论文图按读者要辨认的对象标注。可以用浅色标出被比较的功率级，用带名称的虚线框表示测量范围。区域引用实际元件或模块，颜色之外保留文字和边界样式。项目或用户明确标识被测件时才使用 CUT 等实验角色。对闭环控制图，`compose_closed_loop_figure` 能从三相调制、互补门极和实际节点识别三相桥及可确认的电阻负载，返回的 `evidence.drawing` 列出每个新框的成员和布线改动。已有分组优先。

4b、自由排版的论文图：可以直接改元件引脚坐标、导线和间距，把很长的导线画成两个写了同一 `opts.join` 的 `port` 端子（网络标签，校验、网表和仿真都按相连处理）。每改一次用 `render_candidate(candidate_id, formats=["pdf"], include_image=true)` 看图，用 `compare_candidates(原候选, 新候选)` 核对电气差异和排版检查，再决定下一步。对照结果只是提示；确实故意不画的项，把它的 `key` 写进 `figure.omitted`。

5a、对三相主电路调用 `read_document → compose_power_figure → save_candidate → render_candidate`。排布工具只接收工程候选 ID。其 `evidence.phase_layout` 列出识别到的桥臂、各相串联和并联器件。状态为 `arranged` 表示已逐引脚验证排布。其他状态采用原布局，`reason` 说明是哪一步没对上，例如前级不是“两个桥臂加一条输入支路”，或图中已有按坐标摆放的标注。导出时一并传入返回的 `composition_id`。

5a-0、自动论文化（2026-11-24）：

（1）共母线前级：前级（如图腾柱 PFC）与逆变桥共用直流母线时，工具在同一母线的全部桥臂中找出唯一能接成三相的三个，其余两个桥臂及它们中点之间的输入支路画在左侧，`front_legs`、`front_feed` 列出这部分器件。每相并联支路可以分别回到两个星点（星接滤波电容加星接负载），`star_points` 给出星点数。

（2）分级框：多级电路在没有作者分区时，按直流母线与桥臂中点把电路切成级（PFC、整流桥、Boost 级、直流母线、三相逆变桥、H 桥、谐振腔、变压器、输出整流、LC 滤波器、负载、电网等），每级一块底色，圆角、带浅阴影、不画边线，负载和电网也一样。相邻框间距一致、上下边对齐、标题同在上方，底色深浅交替以便黑白打印区分。框按最终字号核对，任何框会压到文字或漏掉开关桥时整组不加，原因写在 `stages.notes` 或 `stages.reason`。几条桥臂共用母线时，各相电感会合成一个直流端口的标“交错桥臂”，各相分开或只在负载星点会合的标“三相逆变桥”或“H 桥”。接线两种都说得通时看表内闭环的驱动：同一个 `svpwm` 驱动三条桥臂的是三相逆变桥，载波在一个周期里均匀错开的是交错桥臂；仍说不准就标“开关桥”。靠载波定名和标“开关桥”时都在 `stages.notes` 写明，知道用途时用 `quick_edit` 的 `{"op":"style","target":分区,"label":"三相逆变桥"}` 直接改标题。电流源按箭头方向区分：从负母线（可隔着采样电阻）往上送电流的是电源，反过来的是负载。反激、正激、推挽这类没有桥臂的隔离变换器从变压器处切开，分成输入级、钳位（RCD 或有源）、主开关、磁复位、变压器、输出整流和负载；跨在开关、二极管或绕组上的吸收电路归它保护的器件，多路输出按路编号。主开关画在变压器下方时标题放在下面。单桥臂的非隔离直流变换器不加分级框。已有分区一律保留（`stages.status` 为 `kept`）。`compose_power_figure`、`compose_closed_loop_figure`（控制器未能识别三相桥时）和 `compose_paper_view` 的 auto、overview 都会做这一步，结果分别在 `evidence.phase_layout.stages`、`evidence.stages` 和 `stages` 中。

（3）语言：三个组合工具都接受 `language`（`zh`、`en` 或 `auto`）。`auto` 时，图中元件标签、标注或分区文字含中文就用中文图注和级名，否则用英文。

（4）闭环组合：`compose_closed_loop_figure(purpose="control")` 使用 paper 版式，主电路与控制器按自然印刷尺寸排布、同一字号；放得下时左右并排。总高超过 12 cm 时，先逐步收紧最高子图的竖向空白（子图的 `squeeze`，电路缩短导线和直立器件引线、控制图收紧方框行距，字号和符号不变，每一步都要求子图检查不出现新的问题），结果在 `evidence.height`：`fits` 表示已压进 12 cm，`partial` 表示压到极限仍超高，`advice` 给出整体缩小的比例和建议（分成单独的图或减少内容）。仍超高时，若左右并排缩得更少就改为并排，否则整体等比缩到 12 cm，缩放后的字号由 `print_checks` 报告。

（5）采样点与驱动信号：闭环组合会把控制器输入标签上的符号（如 $i_\mathrm{s}$、$u_\mathrm{dc}$）标到电路里对应的测量位置：电流探针在被测器件上加电流箭头，电压探针在被测器件旁（否则在正端引脚旁）加文字。图中已有同样符号的保留，会压到别的东西的跳过并说明。`signal_style: "sensor"` 改画测量符号：电流探针在被测器件旁的导线上画传感器圈，电压探针在正端引脚的导线上画电压测量短横，都标上同一个符号（写进 `meters`，字段写法用 `table_reference(search="meters")` 查询）。`evidence.signals.inputs` 逐项列出 `marked`／`kept`／`skipped`，`evidence.signals.gates` 列出每个控制输出驱动的开关与线旁文字，便于图注对应。

（6）只出图的控制器：电路没有 `closed_loop`（不做闭环仿真）时，给 `compose_closed_loop_figure` 传 `control_source="xxx.control.json"`（工作目录内的相对路径），控制图只按普通控制框图检查后放进组合，`evidence.display_only` 为 `true`。有 `closed_loop` 的电路不接受 `control_source`，组合里用的就是 `closed_loop.control`。

（7）黑白论文配色：控制框图候选可调用 `apply_mono_preset(candidate_id)`，把输入标签的青底黄底、方块底色、红字改成白底黑字，分区改为虚线框，只改外观字段，返回新候选；已经是黑白时不改动并说明。电路图不用此工具，导出时给 `render_candidate` 传 `mono=true`，色块按灰度打印，返回清单里记 `mono`。

（7a）彩色论文样式：控制框图候选可调用 `apply_paper_look(candidate_id)`，方框按功能分组同色（调节器蓝、选择与限幅橙、调制与驱动绿、检测与变换紫、其余灰），圆角加阴影、不画黑边，标签改黑字无框，分区改浅色圆角阴影色块；结果的 `classes` 写明每组有哪些方框。方框自己设的文字颜色保留（结果的 `kept_text_colors`），在论文底色上对比度不到 3:1、看不清的改成黑字（`text_colors_to_black`）。`add_control_loop` 返回的控制框图候选和写进电路 `closed_loop.control` 的控制器都已是这个样式，从工程里直接导出控制图也一样；12-08 之前保存的工程里的控制器是平铺样式（青、黄标签，黑框方块），`render_candidate` 导出这种表时返回 `look` 提醒，对电路或控制图候选调用一次 `apply_paper_look` 即可。

（7a-1）没有标工作模态的波形图（负载阶跃、启动），两端的 t0、t1 对读者没有意义，`export_waveform_figure` 传 `time_marks=false` 去掉它们。论文初稿自己处理，不用传。

（7b）风格预设：`apply_style_preset(candidate_id, preset)` 一次给整套论文图换配色，`preset` 为 `slate-trio`（蓝灰·三色，默认）、`navy-trio`（沉稳·藏蓝）或 `none`（还原）。电路候选管主电路、模态图、内嵌控制器和工程里的波形；控制框图候选管它自己。只写 `figure.style`，仿真、网表和判定都不变。返回的 `preset` 写明按什么配色（`rule`：`phases` 并联相，`chains` 单独一张控制框图里结构相似的支路，`groups` 分区与功能；`phases` 列出每一相或每条支路的成员）、哪些自定颜色保留（`kept_colors`）、主电路有没有看得见的变化（`visible`）。从仿真记录出波形时给 `export_waveform_figure`、`export_harmonic_figure` 传同一个 `style`，三类图才是一套颜色。
   a. `look` 定论文初稿里主电路图和控制图画什么：`accents`（小花边，默认）或 `tints`（色块），写进 `figure.look`，和配色一起跟着工程走。只传 `look` 时配色不变。内容和取舍见 7d 的 e-2。
   b. 没有“哪种电路该用哪种”的规则。用户拿不定时两种各出一份给他挑，挑中的再用本工具存下来。以后随时可以改。

（7c）整页总览图：`compose_overview_figure(candidate_id, waveforms, titles, ...)` 把主电路、绑定的控制图和已导出的波形图排成一页，再用 `render_candidate(..., composition_id="overview")` 导出。
   a. `waveforms` 写 `export_waveform_figure` 生成的工程 JSON 和短标题；省略时自动收集输出目录里属于这个电路的全部波形图，没收的写在 `evidence.waveforms_left_out`。
   a-1. 画法：主电路是主角，控制画在它下面，两者是同一张图 (a)；波形放在右边或下面，带框，曲线旁直接写名称；数值收在一张小表里。没有标题条、图标卡片和区名。
      i. 每相有自己的电流环时，每相的控制排在自己的桥臂正下方，测量线从主电路直接连过来，一相一种颜色，曲线用同一种颜色。别的控制器整块放在主电路下面，两端写同一个名称。`evidence.placed` 写明用的是哪一种。
      ii. 自动排得不好时写 `arrangement`，写法和 `draw_in_style` 的 `content.arrangement` 一样，先用 `"measure"` 量尺寸。
      iii. `style` 可以是风格预设，也可以是从参考图读出的画法表。参考图本身就是总览图时，画法表的 `page` 一节决定怎么分区、波形放哪边、一行几幅、控制在下面还是右边、标题的样子；放不下的部分逐项放弃，`evidence.notes` 写明放弃了什么。
   b. 每个数值的出处在 `evidence.printed`，写不出来的在 `evidence.not_printed`（多半是缺 `bench.input`、`bench.load` 或元件参数，补进工程即可）。
   c. 波形所在工程的接线、图上写出的参数、控制器（给定值、反馈接哪个测量量、增益、限幅、每路输出驱动哪些管和死区、保护）和当前工程不同就拒绝，写明是哪一项；供电、负载、启动初值可以不同，换单位写法或只改控制图颜色不算不同。改过参数后要重新仿真并导出波形。
   c-1. 开关频率和死区逐管、逐输出核对：有一路不同或没写，小表就不写这一项，原因在 `evidence.not_printed`。负载是阶跃电流源时写“电流阶跃负载”和各级电流。
   c-2. 控制图最好直接写在 `closed_loop.control` 里。它是单独的文件时，那次仿真的结果目录里要留有自己的副本才能核对；路径指回工程那份文件，或导出波形时从那份文件现读、又没有运行签名证明的，一律按“不能确认”拒绝。
   c-3. 省略 `waveforms` 时标题取自文件名，`evidence.notes` 会提醒；给读者看的标题用 `caption` 写。
   d. 适用范围是一份主电路加至多一份控制图。放不下时返回主电路和控制图各要多高，用 `control=false` 去掉控制图，或减少波形；不会把字缩到 6 pt 以下。

（7d）论文初稿：`compose_paper_draft(candidate_id, name, title, sections, ...)` 从主电路工程生成 IEEE 双栏英文初稿，写到 `agent-output/paper-drafts/<name>/`：`source/`、`<name>_Overleaf.zip` 和 `<name>.pdf`。
   a. 先不带 `sections` 调一次，返回的 `numbers` 是可用的键；再写各节文字，工程数值一律写 `\val{键}`。带单位、工程里又没有的数会标橙色并列在 `numbers_without_source`。
   a-1. 正文用列出的命令：公式、`\cite`、`\ref`、`\val`、`\footnote`、`itemize` 等列表和强调；其他命令会拒绝并写明是哪一个。负号、正号和强调里的数同样检查出处，工程写的是 12 V 时 `-12 V` 算没有出处，写的是 3 A 时 `1e-3 A` 也算没有出处；公式里的数不查。
   b. `sections` 只有 `abstract`、`keywords`、`introduction`、`circuit`、`control`、`simulation`、`discussion`、`conclusion`；贡献、实验、作者和致谢留给作者，传了会拒绝。`author_to_complete` 是剩下的红框，请转告用户。
   c. 自己算的数用 `numbers={键: {text, source}}` 传，`source` 写清算法或读数出处。
   d. `references` 传核对过的 BibTeX；引用了里面没有的键会拒绝，条目里可以有重音字母、公式和 `\url`。
   e. `waveforms`、`results` 省略时自动收集属于这个设计的波形图和结果，没收的写在 `left_out`。
      i. 两者用同一次核对，比 7c 的总览图更严：接线、每个元件的参数（不只图上写出的）、控制器全部要一致。改过参数后先重新仿真。控制图是单独文件、结果目录里又没有留下它自己的副本时，说明读不出控制器，不收。
      ii. 每条读数引用的每个工况都要有当时的 `circuit.json` 并对得上，否则只去掉这一条。
      iii. 同一项、同一工况用最近一次正式结果，它没有判定就写 Pending；快速筛查只在没有正式结果时才用。工况只差频率也算两个工况，各占一行并印出频率。表里出现 condition A、condition B 时，说明印出来的条件相同、实际工况不同，差在哪里见 `left_out`，请改成读者看得懂的说法。
      iv. 开关频率、死区各路不同时参数表不写，原因也在 `left_out`。
      v. 批量读数的效率只含导通损耗，写 Pending。工作区里有同一电路、同一供电和负载的完整 `efficiency_estimate` 时，这一行改用估算值，状态写 Estimate，表注说明它是算出来的。估算缺损耗项、电路或工况不同的不用，原因在 `left_out`。
   e-0. 正文要引用的每幅波形都给 `ref`，例如 `{"source": ..., "ref": "surge"}`，正文写 `\ref{fig:surge}`。不给时按次序叫 `fig:wave1`、`fig:wave2`，换了次序正文就会指到别的图。
   e-0-1. `\val{input}`、`\val{load}` 永远是工程自己的设定。各幅波形里供电或负载不同时，范围另给 `input.runs`、`load.runs`。
   e-1. 快速筛查的读数写 Margin、Exceeds limit、Pending，波形印 “Quick screening, not verified”，都不要说成合格。Pending 的项目表里不印数值，原因在 `readings[].why`。
   e-2. 主电路图和控制图默认带小花边（`look="accents"`）：
      i. 主电路：主功率回路加粗，并联相一相一色；电流、电压画箭头，每种开关状态画一个弯箭头，旁边放两个周期的小波形，底色标出其中一段。桥式电路只给一种开关状态上色。
      ii. 控制图：从最外层被调量到驱动信号的主通路加粗带光晕；初稿里有负载突变的波形时，被调量旁边画出它的响应，写明从多少安到多少安。
      iii. 方向、开关状态和小波形都取自这个电路自己的仿真（和 `identify_modes` 同一套识别），首次最多等 90 s，结果存在 `paper-drafts/.evidence`，电路不变就不再算。算不完、有交流源或电机时，改用初稿里已有的波形记录；连记录也没有，就只按接线加粗，不画状态和小波形。原因写在 `left_out`。
      iv. 位置不够的箭头和小波形不画，名字列在 `left_out`；字不小于 6 pt，不压线。
      v. 用小花边时，工程里的分区底色、标注线和方框不画进这张图，工程不改；主电路和控制分成两张。要保留就写 `look="tints"`。
      vi. 先后次序：这次写的 `look`，这次给的参考图，工程里存的选择，工程里存的参考图，最后是默认。返回的 `look` 写明用了哪种、为什么。画法表里可以写 `shared.look`，说明参考图本身是哪一种；不写时，带分区框的主电路参考图算色块。
      vii. 整页总览图有自己的画法，不受 `look` 影响；`figures` 里给的图也原样使用。
   f. `pdf` 为空时看 `pdf_note`，多半是本机 LaTeX 没有 IEEEtran，压缩包仍可用。上传 Overleaf 由用户自己做。
   g. `figures` 放 `draw_in_style` 画好的图：`[{source: 收据, caption, stands_for, section, text, columns}]`。
      i. `stands_for` 写 `circuit`、`control`（主电路连同控制器）或 `overview`，代替程序自己画的那一张；不写就是另加一幅，放在 `section` 指定的 `circuit` 或 `simulation` 一节，例如各工作模态。
      ii. 论文里最好用一张主电路和控制的合成图：用 `draw_in_style` 画 `system`，`content.arrangement` 排好位置，作 `overview`，不需要样图。宽度不超过 10.7 cm 时，缩进一栏后字还有 6 pt。
      iii. 图和当前工程不是同一个设计，或文件在出图后被改过，就拒绝。模态图可以取自一部分电路（把整流级换成直流源，或省掉电池后面的滤波），器件参数和相互接线要相同，正文会写明哪些电源代表没有画出的部分。
      iv. 图上有中文时会提醒，用 `language: "en"` 重画。返回值里每幅图的 `ref` 就是正文 `\ref` 用的键；正文已经提到的图，程序不再另写“Fig. x shows …”。
      v. 图比一页大、缩小后字小于 6 pt 时写进 `left_out`：少画几个模态，或拆成两幅。
   g-1. `figures` 也收 `draw_scene_figure` 出的场景图：`{source: 收据, caption, text}`，不写 `stands_for` 和 `section`。它固定作图 1，放在引言开头，`\ref` 用 `fig:scene`；一篇只收一张。
      i. 图上每个带单位的数都要能在这篇稿子里找到：工程参数、读数，或 `numbers` 里传的数。找不到就拒绝，并逐个写明。改过设计以后，旧场景图多半会因此被拒绝，按现在的数重画。图上的数按写出的位数比，最多差 1%，差得多就在图上多写一位；写成别的单位（0.36 kW 和 360 W）算同一个数。`36–48 V` 这样的范围两端都要找得到。
      ii. 工程里没有写的数，例如电网线电压、额定功率，在 `numbers` 里写上 `{text, source}`。
      iii. 返回的 `scene.numbers` 写明图上每个数对上了稿子里的哪个键。程序只比大小和单位，不分正负、交流和直流，所以请看一眼是不是同一个量。稿子里有几个量一样大时（输出 400 V、电池上限也是 400 V），`scene.confirm` 单独列出来，按这个数在图上的位置确认是哪一个；范围的两端对上不同的量时，写明每一端对上了哪个。`scene.without_unit` 是有数但没带单位的字，没有核对。导线接法也没有核对，对照收据里的 `connections` 和主电路看一遍。
      iv. 致谢的红框会加一句：这张图由语言模型排布、程序排版，不是生成的图片。怎么声明由作者决定。
   h. `waveforms` 省略时也收 `export_harmonic_figure` 的谐波图，图注写明基波和取样窗。波形图注里的供电和负载取自图上那段时间，窗口里有负载阶跃时写成前后两个值。
   h-1. 主电路和控制的图按这个次序选，不用另外指定：
      i. 默认不排总览图。有两相以上并联、三个以上端口（0.1 F 以上的储能电容算一个端口），或主电路与控制之间有八个以上信号时，才排整页总览图。返回的 `overview` 写明画没画（`drawn`）和原因（`why`），请转告用户。用户点名要就传 `overview=true`，明确不要就传 `overview=false`，这时主电路和控制分成两张。
      ii. 没排总览图又写了 `look="tints"` 时，把主电路和控制合成一张（用小花边时分成两张），用程序自带的画法，占一栏。只有测量量都能从主电路连到方块、缩进一栏字还有 6 pt 时才用它，原因写在 `left_out`。
      iii. 都不行就分成两张。主电路图占一栏，字 8 pt，排不下时逐级减到 6 pt，并把器件间距拉匀；仍然排不下、太高，或排成两栏能占满宽度而且毛病更少，才占两栏。`draw_in_style` 画的主电路图如果是整页宽，也照它的画法重新排进一栏。工程里的图不改。
      iii-1. 控制图照论文的习惯占一栏，收紧空白，字 6 到 8 pt；一条链太长，或叠起来超过 13 cm 而排成两栏能明显矮下来，才占两栏。单独设过字号的标注一起核对，印出来小于 6 pt 的加大到 6 pt。旁边没有地方加大的保持原字号，`left_out` 点名，把它们在工程里挪开以后重新出稿。方块、连线、文字内容都不变，工程里的控制图也不改。
      iv. 这时更好的做法是自己排一张合成图放进来，见上面 g 的 ii。
   h-1a. 同一份内容只印一次：
      i. 总览图上印了的主电路、控制和波形，不再单独出图。要让哪条波形上总览图，在 `waveforms` 那一项里写 `"in_overview": true`，没有写的单独成图。
      ii. 正文仍写 `\ref{fig:键}`，上了总览图的波形会印成“Fig. 1(b)”。
      iii. 论文里有参数表时，总览图不再印那张小表。
      iv. 没有排总览图时，写了 `in_overview` 的波形照常单独成图。
   h-1b. 图注按 IEEE 的习惯靠左，表题居中，不要改成图注居中。
   h-2. 单栏还是双栏：先用程序定的，看过整页再改选。
      i. 程序画的图用 `columns={"control": 1 或 2, "circuit": 1 或 2}`，写了就分成主电路和控制两张；自己画的图在 `figures` 那一项里写 `columns`；波形图和谐波图在导出时用 `profile` 定（`ieee-single`、`ieee-double`），初稿照这个宽度放。
      ii. 用单栏：一个控制环、一张主电路、一组波形。
      iii. 用双栏：放进一栏字会小于 6 pt；几部分有先后关系、要连着看（例如控制器后面接调制器）；几个工况要并排对比。双栏图要把页面宽度用满。
      iv. 选单栏而字会小于 6 pt，或选双栏而用不到页面宽度的四分之三时，程序不照做，`left_out` 写明原因。四分之三只管改选；放进一栏看不清的图，程序仍会排成两栏。
      v. 几个工况的波形目前是一个工况一幅图，不能拼成一张多行多列的大图。
   i. 负载或供电在各张图、各条读数里不止一个值时，参数表写成范围。参数表一页最多 24 行，再多就接着排同一个表号的下一张，最多四张；还有剩下的，表下写明行数，`left_out` 列出是哪几行。输入以外的电源（例如以电池为输入时的电网）和第三绕组的变比也各占一行。
   i-1. 正文 `\ref` 了稿子里没有的图、表或公式时拒绝，并列出可以引用的键。还没有跑指标表仿真时没有 `tab:readings`。
   j. 读数按两种步长都一致的位数印，限值和读数用同一个单位；几条读数同名时在条件一栏写明是启动还是哪只开关动作。

5a-1、精确快改（2026-11-24）：要把某个框填色、在两个对象之间加箭头、几个框对齐或等距、移动某个器件、改字号时，不必自己算坐标，也不必改整张表：

（1）先调用 `figure_objects(candidate_id)`，得到每个器件（含引脚位置）、框、箭头、文字、测量符号、方块的名字和纸面位置（厘米，x 向右、y 向上）。框的 `frames_parts` 表示它是否框住了电路器件。

（2）再调用 `quick_edit(candidate_id, commands)`，`commands` 是按顺序执行的命令列表，用名字点对象：器件 ID（`S1`）、`region:标题或 ID`、`arrow:文字`、`text:内容`、`meter:文字`、`block:ID`，或 `region#0` 这样的序号；箭头端点还可以写引脚 `S1.g`（没接线的开关门极也行）或 `{"target": 名字, "side": "left|right|top|bottom", "at": 0～1}`。13 条命令：`style`（改外观）、`add_arrow`、`add_region`、`add_text`、`add_block`、`add_meter`、`move`、`resize`、`align`、`distribute`、`delete`（只删标注）、`font`、`drive`（控制器加全部驱动线，程序找交叉最少的位置，避不开交叉时改画标签箭头）。工具说明里有每条命令的字段。

（3）程序负责算坐标：箭头先试直线，再试一折、两折的走法，从侧边或门极直着出入，挑不压元件、不穿文字、不贴着已有导线的那条；框住器件的框对齐或等距时只伸缩边、不动器件；移动器件时导线跟着走。

（4）整批检查：任何一条找不到对象、字段写错，或改完多出检查错误，整批都不生效，错误逐条写明“第几条、为什么”（例如“这条命令让图超出栏宽，整图缩到 98%”）；改完电路连接只要有一处不同也整批拒绝。成功时返回新候选、每条命令做了什么、新出现和已消除的提醒，并附改后的 PNG（`include_image=false` 可不要），看图后可以再发下一批。

（5）例：`[{"op":"style","target":"region:PFC 级","fill":"橙色"},{"op":"add_block","id":"pwm","text":"SPWM","near":"region:三相逆变桥","side":"bottom"},{"op":"add_arrow","from":{"target":"block:pwm","side":"top","at":0.2},"to":"S6.g"},{"op":"distribute","targets":["region:PFC 级","region:直流母线","region:三相逆变桥"],"axis":"x"}]`。

（6）快改只改图，不增删器件、不改接线；要加器件或改拓扑仍用 `edit_candidate` 或 `create_candidate`。控制框图能用的命令见下一条。

（7）控制框图候选同样用这两个工具：名字为方块 ID（`pid`）或 `block:文字`、`region:标题`、`link#序号`、`text#序号`。8 条命令：`style`（方块、分区框、信号线、文字的外观，方块可改 `stack`、`index`）、`move`（方块、文字或分区框；相连信号线重新走线，分区框连同成员一起移动）、`align`、`distribute`、`add_region`（按成员画贴合的分区框，默认虚线无底色，框边避开信号线文字）、`fit_region`（按成员重新贴合）、`add_text`、`delete`（只删分区框和文字）。分区框记下 `members`，成员移动后自动按原留白重新贴合。方块和信号连接不能用快改增删或改接。只为交图把线理顺，用 `polish_control_figure`，结果另存，不改工程（见“交图前自查控制图的走线”一节）。

5b、三相排布成功后，`evidence.printed_type` 给出试排结果。导出 PDF、SVG 或 PNG 后，在 `print_checks` 的“缩放后最小字号”行读取 `measured_pt`、`glyph` 和 `page`。测量取自最终 PDF，包含数学上下标。状态 `warn` 表示低于目标，`unknown` 表示缺少可测结果。

### 连接现有的 MATLAB、Simulink 和 Visio 服务

1、普通计算和脚本交给 [MathWorks MATLAB MCP Server](https://github.com/matlab/matlab-mcp-server)。需要查看、编辑或诊断 Simulink 模型时，在同一个服务中加载 [Simulink Agentic Toolkit](https://github.com/matlab/simulink-agentic-toolkit)。普通 Visio 文档、图形编辑和动态连接线交给 [Microsoft Visio Desktop MCP](https://support.microsoft.com/en-us/visio/visio-desktop-mcp/visio-desktop-mcp-tools-and-capabilities)。本地软件、插件和许可需可用。Visio 的预览版先在副本上验证。

2、已有单服务配置可以继续用。需要联用时，在项目源码目录运行以下命令。`ee.json` 是仅含 `circuit_drawer` 的普通连接配置，`vendors.json` 是按厂商文档安装验证后的本机配置。两份文件都使用 `{"mcpServers": {...}}` 格式。厂商配置里只放 `matlab`、`visio` 中的一项或两项，每项使用本机 stdio 的 `command`、`args` 和可选字符串字典 `env`。使用可信的绝对路径，不要把账号、令牌或本机配置提交到仓库。

```text
python scripts/compose_mcp_profile.py --base ee.json --providers vendors.json --workspace "projects/demo" --output combined.json
```

3、把生成的文件交给客户端使用。需要 Codex 项目配置时把输出名换为 `config.toml` 并加 `--codex`。命令只创建新配置，不安装软件或运行模型。它将选定服务指向同一个已存在的工程目录，要求 MATLAB 按需新开会话。工作目录不能限制 MATLAB 脚本的文件访问能力。请在独立的普通工程里使用。空白盲测和直接操作软件的对照环境均不要加载这份配置。脚本拒绝 `--blind` 和位于 `blind-runs` 下的工程或输出目录，无法辨认任意命名的隔离目录。

4、从同一份工程导出可打开的模型，等用户选好工况和求解器再运行。常规分析可以直接在 MATLAB 完成。涉及验收时，必须核对设计版本、工况、测点、取样窗和求解设置。外部波形读数不能直接当作冻结判据的结论。Visio 文件另存后还需按端子核对连接基准。普通连接线跟随图形移动只能说明两端绑定，无法证明端子接对。

5、接入只配置工具，不扩展电路导出器支持的器件或控制功能。若导出器提示不支持电子负载低压特性、保护逻辑或内部测点，应保留原设计和错误信息，不能删去相应设置后当成同一个电路。大型 Simulink 模型的回读结果若标为截断，先核对模型身份和临时文件位置，再读取完整清单。

## 二、可调用的工具

| 工具 | 用途 |
| --- | --- |
| `capabilities` | 查询图纸类型、纸宽、导出格式和工具可用性 |
| `list_documents` | 列出配置的工作目录里的 JSON 文件名，支持分页 |
| `read_document` | 读取工作目录内已保存的电路或控制 JSON，返回图纸及候选 ID。目录里只有一份 JSON 时可省略文件名 |
| `create_from_template` | 按 `capabilities.templates` 中的名字从电路或控制图模板起稿，返回坐标表。常用功率模板自带网表和一组开环仿真参数，建好就能 `simulate_candidate`；结果的 `simulation_note` 说明这组参数代表的工况，`simulation.ready` 说明能否直接仿真。匹配的电路可显式指定 `simulation_preset` 为 `buck` 或 `boost` |
| `update_netlist` | 编辑器“编辑 → 按图更新网表”：把图上画出的连接记为网表，返回新候选、网表和变化（新增／删去的引脚、合并／拆开的网络、新网络）。有意加器件或改接线后调用；带模块的表请在编辑器里更新 |
| `set_simulation` | 设置仿真参数（SPICE 仿真窗口里的内容）：参考地 `ground`、器件参数 `components`（逐字段合并，写 `null` 删字段）、仿真时间 `transient`、测量通道 `probes`（整表替换）。`fill_defaults=true` 先给没有参数的器件填默认值，同一桥臂的两只开关自动互补并留 1% 死区，再套用本次给的值。同一桥臂只改一只开关的频率、占空比或延时，另一只自动跟随，两段死区保持原值；两只都改而开通时间重叠的，拒绝并报出重叠时长。`transient.trtol` 是读数段的 ngspice 截断误差系数（0 为默认 7）：没有 `fine_start` 的单次仿真全程用，有 `fine_start` 时只用于记录段，超过 100 万步分段续跑时只用于最后一段，前面的启动和稳定过程用默认值；`add_control_loop` 给开关模型设 0.03，相对容差 1m 下默认 7 会让 PWM 开关沿落在一个步长里的任意位置，纹波和 THD 读高几倍（均值一般变化很小，输入电流和效率见过偏 2%）。收紧后报“积分步长过小”的那段，先给没有电容的换流节点加 47 pF 串 2.2 kΩ 的数值缓冲、按同一系数重跑；仍停下才按默认 7 重跑（重跑共用 `timeout_s` 的总时限，用完就停），那段的纹波、THD、输入电流和效率要缩小 `max_step` 复核。`notes` 写明走了哪一种。ngspice 44 以前的版本（如 Ubuntu 24.04 自带的 42）不收紧：它在收紧的系数下会在开关开通沿上接受不收敛的解（开关管和二极管同时导通，36 V 的 Boost 读成 32.8 V），按默认 7 跑，`notes` 写明纹波、THD 可能读高；结果里的网表和波形来源签名记录实际生效的系数。有开关动作的电路 `gear_reltol`／`reltol` 最松按 1m 运行（整段，含分段、细步长段、开关短窗和局部复跑），写得更松时收紧到 1m，`notes` 写明；两个都不填时按 1e-5 算，没有控制器的 LLC 这类电路在换流处停下时自动放宽到 1e-4、再到 1e-3（配 `trtol` 0.03）重跑，`notes` 以“默认相对容差已放宽”开头写明；放松容差会读出假的跌落和尖峰（12-08 超级电容 11 V、5 A 短窗 5m 读到 7.7 V），跑不通时减小 `max_step` 或改电路，不要放松。按时刻表（`state` 表）切换的开关和周期脉冲电源也算开关动作：没有平均桥臂时切换一次就算；有平均桥臂时，接触器类门极输出和相邻切换间隔不短于最慢平均桥臂 20 个开关周期的时刻表、脉冲算事件，按表里的值，切得更快的（如按时刻表 100 kHz 开关一只功率管）照样收紧。返回每条改动和能否仿真 |
| `add_control_loop` | 给电路生成并绑定控制器。`generic`：任意控制器按环写（给定、反馈、调节器、限幅、前馈、驱动哪几只开关；取小／取大选择；一个外环分给几路；过流过压保护），框图自动排布，每个环都有求和点，保护单独成链、排在各环下方，新题都用它。叠加的环太多、一张图连不下线时不再退回控制器：环与环之间的线改画成网络标签（信号离开处写名字，进入处用同名标签接上；不同信号同名时编号，如 EN$_1$、EN$_2$），各段按信号先后上下叠放；再不行出草图。这时返回 `layout`（`how` 为 `net_labels` 或 `draft`、`net_labels`、`reason`），`notes` 第一句说明；控制器和仿真与画法无关，照常仿真即可。储能维持母线、输入掉电由储能接管负载的题先看 `storage_bus` 的 `takeover`，不必用 `logic` 自己搭。`protection` 可写成列表（最多 4 条，每条带 `name`，如 oc、pk）；`reset` 写 `{"auto_retry_delay": 0.1}` 为跳闸后延时自动重试（打嗝，经 `restart_ramp` 软启动），写 `{"press": [...]}` 为按键复位；一条保护的 `sense` 填两三个检测量时是**相加**后再和 `trip` 比较，写 `combine: "any"` 改成任一路超过就动作（半桥 LLC 的两只谐振电容电流相反，相加恒为 0，要用这个）；几个量的变化会互相抵消时 `notes` 和 `design_review` 都会提示（只是筛查，直流和瞬态没有算，不判断保护会不会动作）；`mode: "cycle_by_cycle"` 为逐周期限流：检测量超过动作值就关断到本周期结束，下一周期开头消隐（`blanking`，默认周期的 2%）后自动恢复，不锁存，只用于锯齿波 PWM 的单管，检测量宜取开关电流（源极采样电阻）；有它时仿真自动用 Gear 积分（`transient.gear_reltol` 1m，默认梯形积分会在电流贴着动作值时卡住）。仿真照声明执行；控制图上的保护方块、连线、印的动作值／滤波时间／重试延时与声明不一致，或有别的东西连进 PWM 方块，校验报 `protection-diagram-mismatch`，要改保护就带新的 `protection` 重新调用。`logic` 写条件动作（最多 16 个）：`compare`（a > b）、`hysteresis`（`on`/`off` 回差，on < off 为欠压式）、`timer`（`on_delay`/`off_delay` 秒）、`latch`（`set`，可选 `reset`，复位优先）、`and`/`or`（`inputs` 2～4 个）、`not`、`select`（`select` 为 1 时取 `high`，否则取 `low`）；输入写法和 feedback 一样（probe、current、value、数字），或 `{"from": 名字}` 读另一个逻辑量或环的输出；环的 ref、feedforward、multiply_by、divide_by 和取小取大的 of 也可以 `{"from": 逻辑名}`。每个逻辑量画成论文里的符号（比较器三角带 +／−、滞环回线、Delay 方框下标各沿延时、S/R/Q 锁存、AND／OR／NOT 门形、1／0 选择梯形；写 `text` 则画成写着该文字的方框），仿真执行的就是图上的方块；记录用 `{"kind": "control", "signal": "名字.y"}`（锁存是 `名字.q`）。比较、滞环、计时、锁存、与或非可以写 `output: {"switches": ["Sby"]}`，逻辑量为 1 时这些单管导通（预充电阻的旁路开关、输入开关、图腾柱 PFC 的工频桥臂）。环的 `output` 写 `enable: {"from": 逻辑名}` 时多一个 EN 输入（PWM、峰值电流、滞环、移相、调频都可以）：逻辑量为 0 时封锁这些开关，给定的 `ramp` 从放行那一刻算起，只服务于被封锁 PWM 的 PI、补偿器积分清零、软启动斜坡回到起点，所以欠压锁定、预充完再使能时每次都从零软启动；和只管某几路的保护锁存（`outputs`）一起用时，一路跳闸只清这一路的电流环，共用的电压环、斜坡和其他模块照常运行。峰值电流模式：环的 `output` 写 `"modulation": "peak_current"`、`sense`（比较的电流：测量通道名、`{"current": "L1", "text": ...}` 或最多三个的列表，取和）和 `slope`（斜坡补偿斜率 A/s，必填：占空比可能超过 50% 时取电感电流下降斜率的一半以上，Boost 为 $(U_o-U_{in})/(2L)$，Buck 为 $U_o/(2L)$，否则次谐波振荡；始终低于 50% 可写 0），可选 `max_duty`（默认 0.9）、`blanking`（前沿消隐秒数，默认周期的 2%），可带 `complement`／`dead_time` 做同步整流桥臂；环必须写 `limit`，环的输出就是峰值电流指令（A），上限就是逐周期限流值；只用开关模型、只在 ngspice 里仿真（PLECS／Simulink 导出拒绝），仿真自动用 Gear 积分。实际峰值 = 指令 − 斜率 × 导通时间，平均值再低半个纹波。图上画成 指令 − 电流（求和点，电流从下方进）→ 比较器 − 端、Ramp（斜坡）→ + 端，比较器 → RS 触发器 R、CLK（时钟）→ S、Q → 开关；图和声明对不上时校验报 `protection-diagram-mismatch`。移相全桥：环的 `output` 写 `"modulation": "phase_shift"`，`switches` 为 [超前臂上管, 滞后臂上管]、`complement` 为 [超前臂下管, 滞后臂下管]、`dead_time`（零电压开通的换流时间）；环的输出是有效占空比 D（0～1，上限写在环的 `limit`，如 [0, 0.95]）：两臂都是 50% 方波，滞后臂动作开始传输、超前臂动作结束传输，超前臂上管比滞后臂上管晚 D × 180° 开通，桥臂电压每半周期有 D 的时间为 ±Uin；中心抽头全波整流输出约 $D U_{in}/n$（n 为原边对半个副边的匝比），再减去漏感丢失的占空比 $4L_k I_o f_s/(n U_{in})$；超前臂靠负载电流零电压开通，滞后臂只靠漏感（谐振电感）能量，轻载或死区过长时先失去零电压开通。图上画成 PS-PWM 方块；保护锁存和 `enable` 可以封锁四只管，不能写 `cycle_by_cycle`、`phase`、`interleave`；只用开关模型、只在 ngspice 里仿真（PLECS／Simulink 导出拒绝），仿真自动用 Gear 积分；读零电压开通时 `transient` 的 `step`、`max_step` 取死区的五分之一左右（死区 100 ns 取 20 ns），50 ns 步长分辨不出几十纳秒的结电容换流；生成的 C 只算 D。滞环电流控制：环的 `output` 写 `"modulation": "hysteresis"`、`sense`（同峰值电流模式）和 `band`（滞环宽度 A，上下沿之差）：电流低于 指令 − band/2 开通 switches、高于 指令 + band/2 关断（complement 相反，`dead_time` 推迟各自开通）；没有载波，电流纹波约等于 band，开关频率随工作点变（Buck 约 $U_{in}D(1-D)/(L\cdot band)$，Boost 约 $U_{in}D/(L\cdot band)$，逆变器在一个工频周期里变几倍），`output.frequency` 只定仿真步长，取预计的最高开关频率；环的 `limit` 限电流指令；只用开关模型、只在 ngspice 里仿真（PLECS／Simulink 导出、数字控制器拒绝），不能写 slope、max_duty、blanking、phase、interleave。图上画成 指令 − 电流（求和点）→ 滞环方块（下面印 ±band/2）→ 开关，校验同峰值电流模式。典型用法：Boost PFC 电压环 × $|v_s|$ → 滞环跟踪电感电流（THD 低、频率变）；并网逆变器电流跟踪。交错并联：环的 `output` 写 `phase`（载波相位，度，0 ≤ phase < 360，只用于 pwm、peak_current），这一路载波晚 相位/360 个周期起步（同一桥臂的上下管一起）；`interleave: ["i1", "i2", "i3"]`（几组各自交错写成 `[["i1", "i2"], ["i3", "i4"]]`）按顺序给这几路 0、360°/n、2×360°/n……（开关频率要相同，不要再写 `output.phase`），交错的几相或并联模块的纹波电流在共用的输入、输出电容上部分抵消，电容看到的纹波频率是开关频率的 n 倍（两相交错 Boost 占空比 0.5 时输入纹波抵消）；相位印在 PWM 方块下（峰值电流模式印在时钟下），导出到 PLECS／Simulink 的载波，返回 `loops[].phase_deg`；生成的 C 只算占空比，相位在单片机 PWM 外设里设（移相寄存器）；平均模型没有载波，看纹波用 `model: "switching"`。恒流转恒压充电器：一个电压环、`limit` 为 [0, 电流上限]、峰值电流输出。几个模块共用一个电压环（共用 COMP）：每个模块写一个“分配环” `{"name": "i1", "ref": {"from": "v", "gain": 0.5}, "limit": [0, 8], "output": {...}}`，不写 feedback 和 controller，图上是 比例 → 限幅 → 输出；各模块电流 = 比例 × 指令 − 同一个偏差（斜坡 × 导通时间 + 半个纹波），所以不严格按比例分，要严格均流用各模块平均电流环加 PWM。`signals` 写数学运算和给定发生器（最多 16 个，和 `logic` 同一套名字与 `{"from": 名字}`）：`abs`、`sqrt`、`square`、`sin`、`cos`、`sign`（`input`）、`atan2`（`y`、`x`，输出 `名字.theta`）、`deadzone`（`input`、`lower`、`upper`）、`ratelimit`（`input`、`rise`，可选 `fall`、`initial`，单位每秒：给定软启动）、`hold`（`input`、`track`：track 为 1 跟随，为 0 保持）、`sinewave`／`trianglewave`（`frequency`，可选 `amplitude`、`phase`（度）、`offset`，不需要输入：如三相各一个正弦给定，相位 0、−120、120）、`delay`（`input`、`time` 秒：纯延时）、`average`／`rms`（`input`、`window` 秒：最近一个窗口的滑动平均／有效值，工频量取一个工频周期，如逆变输出电压有效值环 `{"kind": "rms", "input": {"probe": "v_ab"}, "window": 0.02}`）、`peak`（`input`、`window` 秒，不短于 1 ms：上一个完整窗口里的最大值，每个窗口刷新一次）；`initial` 是 0 时刻以前的输入（`peak` 是第一个窗口结束前的输出）；`sample`（`input`、`frequency` Hz，可选 `initial`：零阶保持，在 k/frequency 时刻取值并保持，数字控制器的 ADC）。坐标变换有几个输出，读作 `名字.输出`：`clarke`（`a`、`b`，可选 `c`）→ alpha、beta，`iclarke`（`alpha`、`beta`）→ a、b、c，`park`（`alpha`、`beta`、`theta`）→ d、q，`ipark`（`d`、`q`、`theta`）→ alpha、beta，`svpwm`（`alpha`、`beta`、`vdc`）→ da、db、dc（每相占空比 0～1，已注入零序）；`svpwm` 写 `output`（`switches` 三个上管、`complement` 三个下管、`dead_time`、`frequency`）就自己驱动三相桥臂，此时不必再有环写 output。`npc_pwm`（`alpha`、`beta` 为相电压给定（伏），`vdc` 为直流母线总电压）→ a1、a2、b1、b2、c1、c2 是三相三电平二极管箝位（NPC）的调制：同相层叠载波，零序与 svpwm 相同，每相 x1 驱动外上管、x2 驱动内上管；写 `output`（`legs` 为三相各 [外上管, 内上管, 内下管, 外下管]、`dead_time`、`frequency`）就驱动十二只管（外上与内下、内上与外下互补，只用开关模型）；写 `balance`（`upper`、`lower` 为上下电容电压，如 `{"voltage": "C1"}`，`gain` 为 K，可选 `filter` 低通截止频率 Hz、`text`、`gain_text`）做中点电位平衡：零序再加 K ×（上 − 下），逆变（功率从直流流向交流）K 为正，整流为负，符号反了中点电压会越跑越偏。`integrator`（`input`，可选 `gain`，k/s）和 `wrap`（角度取模 2π）组成锁相环：环 `pll` 给定 0、反馈 `{"from": "pv.q"}`、`error: "feedback-ref"`、前馈额定角频率，`th` 积分 `{"from": "pll"}`，`ang` 取模 `{"from": "th"}`，各 Park 的 `theta` 写 `{"from": "ang"}`；控制器内部的回路必须经过积分器（生成代码时在积分器上读上一拍）。锁相环也可以一项写完：`{"kind": "pll", "a", "b", 可选 "c", "amplitude": 相电压峰值}`（三相）或 `{"kind": "sogi_pll", "input", "amplitude": 电压峰值}`（单相，SOGI → Park），可选 `frequency`（默认 50）、`bandwidth`（锁相环自然频率，默认三相 30 Hz、单相 20 Hz）、`damping`、`limit`、`controller`（直接给 PI 时不用 amplitude），名字最多 10 个字母数字；展开成 Clarke（或 SOGI）→ Park → PI 加 ω₀ → 限幅 → 1/s → mod 2π 的方块，PI 自动整定（返回 `pll[]` 有增益、依据和记录名）；读 `名字.theta`（$v_a = V\cos\theta$，与电压同相的电流写 $I\cos\theta$）、`名字.omega`、`名字.d`、`名字.q`，单相另有 `名字.alpha`、`名字.beta`；单相电流给定用 `ipark`（`d` 有功幅值、`q` 无功幅值、θ 来自锁相环）取 `.alpha`。`sogi`（`input`、`frequency`，可选 `k`）单独作正交信号发生器，`tf`（`input`、`num`、`den`，可选 `text`）写任意传递函数（带通、滤波）。`notch`（`input`、`frequency` Hz，可选 `q`，默认 1，越大越窄）是陷波器 $(s^2+\omega_0^2)/(s^2+\omega_0 s/q+\omega_0^2)$，画成 Notch 方块、下面写 $f_n$；只滤一个测量量时直接在环的 `feedback` 里写 `"notch": 100`（或 `{"frequency": 100, "q": 2}`），单相 PFC、单相逆变器的直流母线电压环用它滤掉 100 Hz 二倍频，电压环就不必为了滤纹波压得很慢；只放在穿越频率远低于陷波频率（约五分之一以下）的慢环里，放进直接驱动开关的电流环或快电压环会让环振荡。测量量的增益方块默认印数值，`gain_text` 改印文字（如 `"$1/\\hat{V}_{s}$"`）。构网（下垂、虚拟同步机）也一项写完：`{"kind": "droop", "voltages": [a, b, c], "currents": [a, b, c], "amplitude": 空载内电势相电压峰值 E₀, "mp": rad/s 每 W, "nq": V 每 var}`，或 `vsm`（把 `mp` 换成 `inertia` J、`damping` D，稳态 ω = ω₀ + (P* − P)/D，取 D = 1/mp、J = tau_p/mp 与下垂相同），可选 `frequency`、`p_ref`、`q_ref`、`tau_p`、`tau_q`（功率低通，默认 0.03 s）、`title`；写 `output`（三个上管、三个下管、`frequency`）加 `vdc` 时经反 Park(E, 0, θ) → SVPWM 直接驱动三相桥。展开成 Clarke ×2 → PQ calc. → (P* − P) 经 $m_p/(1+\tau_p s)$（虚拟同步为 $1/(Js+D)$）加 ω₀ → 1/s → mod 2π 得 θ，(Q* − Q) 经 $n_q/(1+\tau_q s)$ 加 E₀ 得 E；读 `名字.theta`、`.omega`、`.e`、`.p`、`.q`，返回 `gfm[]` 有依据（每 kW 降几 Hz、每 kvar 降几 V）和记录名；两台并联按 mp 的反比（1/D 的反比）分有功。`power`（`v_alpha`、`v_beta`、`i_alpha`、`i_beta`，可选 `gain`，三相 1.5、单相 SOGI 两路 0.5）单独算瞬时有功、无功。直流下垂写在环上：`"droop": {"probe": 模块输出电流, "gain": R_d}`，给定变成 U₀ − R_d·i（图上电流经 $R_d$ 从上方进求和点），几个模块各自电压环加下垂并联时按 $i_j = (U_{0j} - u_o)/R_{dj}$ 分电流，不需要共用控制器；dq 环不能加。LCL（或 LC）滤波的电容电流有源阻尼也写在环上：`"active_damping": {"current": "Cf", "gain": H}`（dq 环写 `{"from": "pc.d", "gain": H, "lcl": ["La", "Ca", "Lga"]}`，pc 是三相电容电流的 Park），H × 电容电流从控制器输出里减掉（图上 $H_c$ 方块从下方进控制器后的求和点，有一个前馈时与前馈共用这个求和点），相当于在滤波电容上并联电阻 $L_1/(k_{pwm} H C)$；直接读电容电流时自动认出 L1（接开关的一侧）、C、L2，读的是变换后的电流时写 `lcl`（LC 写两个）；`kpwm` 是环输出到桥臂电压的增益（环输出是电压指令、之后再除以母线电压或进 SVPWM 时为 1，默认）；返回 `loops[].active_damping` 有谐振频率、阻尼比 $\zeta = k_{pwm}H/(2L_1\omega_r)$、等效电阻和 ζ = 0.7 要的 H，ζ 取 0.5～0.7。网侧电流反馈的 LCL 不加阻尼环不稳定；LC 带独立负载轻载时谐振几乎无阻尼。只用于输出电压（占空比）指令的环。最大功率点跟踪：`{"kind": "mppt", "voltage": 光伏电压测量, "current": 光伏电流测量, "frequency": 每秒调整次数, "step": 每次调整量, "limit": [下限, 上限]}`，可选 `method`（`po` 扰动观察，默认，碰到上下限就掉头；`inc` 电导增量）、`adjusts`（`voltage`：输出光伏电压给定，默认，接电压环，占空比增大光伏电压下降时环写 `error: "feedback-ref"`；`duty`：输出直接是占空比，经分配环 `{"name": "d", "ref": {"from": "mp"}, "limit": [...], "output": {...}}` 送开关）、`initial`；读 `名字.y`；图上是画着 P-V 曲线和最大功率点的方块，下面写 MPPT, P&O 或 INC。`frequency` 要慢于功率级稳定；直接调占空比给电池、超级电容充电时负载电压在两次调整之间变，P&O 会把这个变化当成自己扰动的结果来回抖、偏离最大功率点，改用 `inc` 或光伏电压环。只在 ngspice 和生成的 C 里实现，PLECS／Simulink 导出拒绝。光伏源是电流源加 `pv_voc`、`pv_isc`、`pv_vmp`、`pv_imp` 四个仿真字段（手册标准测试条件的开路电压、短路电流、最大功率点），按单二极管模型仿真，电流源的值和波形是光生电流（满光照等于 Isc，按光照比例减小，光照突变写 step 或 steps 波形），b 端为 +，画法 `opts.pv`。环的反馈来自坐标变换（如 `{"from": "pc.d"}`）而给定是数值时，图上反馈从左边进求和点、给定从上方或下方进来，同论文里的 dq 双环画法。电机的测量通道（相电流、转速、转子角）也可以作反馈和 `theta`。环的 `feedback` 也可以写 `{"from": 名字, "text": ...}` 读这些量（如有效值外环）。其余三种是固定结构：`pfc_inverter3`（单相 PFC 平均电流环加母线电压环，三相逆变 dq 电感电流内环加电容电压外环再经 SVPWM）、`current_sharing`（输出电压外环加按 `ratio` 分配的各模块电流环）或 `storage_bus`（储能端口经四开关升降压或半桥维持直流母线，如超级电容：母线电压环、储能限压、输入限流经取小给电感电流环，再换成两侧桥臂占空比；全部画成方块，论文图能看到每个环；`takeover: true` 加断电快切：输入电流低于负载电流的 30% 就判为断电，输入限流设定切成 0，负载前馈立刻向储能要全部负载）。自动找桥臂、电感、母线和滤波电容、负载；自动认的部件都能写明（`storage_bus` 的 `inductor`、`load`、`storage`，`pfc_inverter3` 的 `source`、`boost_inductor`、`phases`（a、b、c 三只滤波电感），`current_sharing` 的 `modules`、`output_probe`、`vin`），只有一个候选时才自动选，几个候选时报错列出候选和该写的参数，交错并联的储能桥臂或 PFC 升压电感改用 generic 加 `interleave`。`storage_bus` 可用 `source_resistance` 填入实测源电阻或其范围，限流整定仍计入图上输入通路的电感，并在电阻范围两端分别核对裕度。缺的测量通道自动补上，按平均模型整定 PI，设好开关的频率、死区和仿真时间，返回电路候选、控制框图候选（`control_candidate_id`）、各环的穿越频率和相位裕度、器件角色表 `map` 和能否仿真。电路里已经绑着同一种控制器时（换模型、改比例、加保护时再调用），重新整定和原参数相差 1% 以内就沿用原参数，超过才换并在 `notes` 第一句写明；`params.gains` 写 `"keep"` 一律沿用、`"retune"` 一律重新整定 |
| `create_candidate` | 从完整坐标表建立候选，修改现有图纸时带上原候选 ID |
| `inspect_candidate` | 查看候选表、原文件位置、源版本和校验结果 |
| `edit_candidate` | 按字段路径修改候选，返回新候选及修改前后值 |
| `figure_objects` | 列出图里每个可点名对象的名字和纸面位置，供 `quick_edit` 使用；电路图为器件、框、箭头、文字、测量符号、方块等，控制框图为方块、信号线、文字和分区框；加 `view=组合图名` 列出那张论文图上可挪的器件、印刷位置、已有位移和锁定状态 |
| `quick_edit` | 按名字执行精确快改命令（改外观、加箭头／框／文字／方块／测量符号、移动、改框大小、对齐、等距、删除标注、字号、控制器驱动线），程序算坐标并整批检查，成功返回新候选和改后图片，失败逐条说明原因且不改动；加 `view=组合图名` 时改为在那张论文图上按印刷毫米挪器件，位移记在论文图上，电气部分不动 |
| `insert_series_modules` | 在指定端口之间串入同型两端口模块，或给每条已识别的 MMC 桥臂各加一个单元 |
| `table_reference` | 返回坐标表的字段说明、硬性规则和符号尺寸，内容由校验器的声明生成，与编辑器内置绘图 AI 读到的一致。传 `search`（如 `control_view`、`regions`）只返回提到该字段的段落；`kind` 设为 `control` 时返回控制框图表的字段 |
| `validate_candidate` | 使用现有电路／控制图检查器校验候选。电路引用的控制器无法在 `control_view` 中展开时，在这里就报 `bad-control-view`；`closed_loop` 引用了不存在的探针、开关或控制器通不过检查时报 `bad-closed-loop`（与仿真前的检查相同） |
| `compare_candidates` | 把论文图候选与原图对照，只出报告、不拦截：断开或接到一起的连接、少了或多了的器件、参数与测量／控制绑定的变化（同一 `join` 的端子算相连，`figure.omitted` 里的项标为有意省略），以及印刷排版检查（图宽、12 cm 图高、重叠、间距、几乎对齐、斜线、交叉是否多于原图、标签字号种数） |
| `save_candidate` | 将通过检查的候选另存为原文件旁的 JSON 副本 |
| `connection_baseline` | 接线基准：把电路和用户确认过的接线比对（`check`），取给用户确认的一页（`propose`），记下用户的确认并存成新一版（`confirm`），查看各版记录（`history`）。基准单独存在图纸文件夹的 `connection-baseline/`，重画、保存、导出都不改它，见下文“接线基准” |
| `compose_power_figure` | 从实际引脚连接识别三相主电路（含共母线前级与两个星点），返回候选布线、分级框与打印字号检查 |
| `compose_closed_loop_figure` | 用工程关联的控制器或已记录的输入阶跃运行生成闭环论文图；控制器输入的测量量标到电路上，超过 12 cm 时先收紧空白；没有闭环设置的电路可用 `control_source` 指定只出图的控制框图；控制器默认换成论文彩色样式（`evidence.look` 写明分组），`control_look="as_is"` 保留原配色 |
| `compose_overview_figure` | 把主电路、控制图和已导出的波形图自动排成一页论文总览图；数值从工程读出并注明出处，接线、参数或控制器对不上的波形拒绝，字小于 6 pt 时拒绝并写明还差多少 |
| `compose_paper_draft` | 从主电路工程生成 IEEE 双栏英文初稿：PDF 和可导入 Overleaf 的压缩包；数值注明出处，别的电路的结果不收，贡献和实验留给作者 |
| `polish_control_figure` | 交图前自查控制图的走线：返回标着刻度和可疑线编号的图，按你写的改动挪方块、改线，和工程逐条核对后另存；工程不变，总览图、闭环图和论文初稿自动用改好的那份 |
| `read_figure_style` | 看一张参考图（PNG、JPEG 或 PDF），返回画法表的每一项怎么读；给出小方框时量出颜色、线宽、虚线和字号（见“论文用图和参考图的画法”一节） |
| `draw_in_style` | 画工程自己的主电路和控制合成图、模态图或示意波形。不需要样图，不写 `style` 就用程序自带的画法；画完读回成图和工程逐项核对，不一致就不出图 |
| `scene_figure_guide` | 场景图（论文图 1）怎么画：论文的画法、坐标表格式、现成零件和一份完整例子，附零件图 |
| `draw_scene_figure` | 按模型自己写的坐标表画场景图，返回图片和检查结果；`final=true` 出 PDF、SVG、PNG（见“自己画场景图”一节） |
| `preview_paper_figures` | 从工程副本生成论文候选，返回预览、图页路径、连接核对、黑白校样和可编辑文件 |
| `paper_references` | 选用内置样图、查找挂载的本地论文图或按编号取可编辑资料。空白盲测不提供此工具 |
| `compose_paper_view` | 从电路工程生成可编辑的论文组合图，可指定模块或单独输出分相支路；多级电路自动分级加框 |
| `publish_paper_figure` | 按用途一次交付可编辑工程、PDF 和 SVG，返回所识别的级联接口或并联相支路 |
| `revise_paper_stage` | 根据原句更换有匹配直流端口的模块，沿用整机图布局，另存工程、PDF 和 SVG |
| `render_candidate` | 校验并导出 TeX、PDF、SVG、PNG，返回文件路径及 SHA256；`formats` 写 `"svg-text"` 另出文字可编辑的 SVG（`figure-text.svg`，PowerPoint、Visio 里可改字）。`include_image=true` 时另出 PNG 并作为图片内容随结果返回（不超过 5 MB），客户端模型可以直接看图再改；`mono=true` 导出黑白版本。导出控制图时会检查实际绘制的方块，包括从文件读取的控制器及组合图中的控制子图。遇到分行框名，或程序从受支持的 C 表达式识别到同一方块内有反馈求差和状态调节时，按报错的编号修改框名，或把求差、调节、限幅和选择拆成与仿真相连的环节。 |
| `arrange_control` | 自动排布控制框图：手写的控制器通不过检查（连线穿块、方块重叠、斜线）时，按连线写的端口（`方块.方向`，分支从同一端口再连一条）重新放置全部方块并布线；可传控制框图候选或内嵌 `closed_loop.control` 的电路候选，只改图，仿真网表不变 |
| `apply_paper_look` | 把控制框图候选改成论文彩色样式（同类方框同色、圆角阴影无黑边、黑字标签，分区为淡色圆角阴影块），只改外观，返回新候选和分组；传电路候选时改它 `closed_loop.control` 里的控制器（旧工程存的是平铺样式），网表不变 |
| `apply_style_preset` | 一次给整套图（主电路、模态、控制图、波形）换论文配色：`slate-trio` 蓝灰·三色、`navy-trio` 沉稳·藏蓝、`none` 还原；并联相自动一相一色，只改外观。`look` 存下论文初稿用小花边还是色块 |
| `apply_mono_preset` | 把控制框图候选改成黑白论文配色（白底黑字、虚线分区），只改外观，返回新候选 |
| `simulate_candidate` | 执行 ngspice，返回取样窗内每个通道的读数（`readings`）、每路波形的整段概貌和文件路径，不带逐点采样（见下文“用原题核对参考表和波形”第 16 条）；设计和上一次不同时用 `change_note` 写为什么改 |
| `export_simulation_model` | 从电路或已关联功率电路的控制图导出 Simulink builder 或 PLECS 模型，在相应软件中建模或求解 |
| `identify_modes` | 仿真开关变换器，按各支路实测电流找出每个开关周期里的导通状态，每种出一张图，另把全部状态合成一张 (a)(b)(c)（见“模态图”一节） |
| `analyse_loop` | 分析控制框图的穿越频率、相位裕度、增益裕度并导出波特图 |
| `design_spec_guide` | 说明设计指标表（`*.spec.json`）的字段、可考核的指标及各自的验证方式，附一个示例 |
| `check_design_spec` | 校验指标表（直接传入或读取工作目录内的文件），返回推导量、去重后的仿真工况和逐项验证方式 |
| `save_design_spec` | 把通过校验的指标表保存为工作目录内的 `.spec.json`，覆盖已有的不同内容须显式同意 |
| `size_components` | 按指标表或给定拓扑算电感、电容、开关频率初稿（Buck、Boost、四开关升降压、Boost PFC、图腾柱 PFC、三相逆变 LC），列公式、依据和假设。传 `candidate_id` 时按实际接线认拓扑，其他拓扑、图与网表不一致或功率方向不符时明确拒绝，由模型自己计算；开关频率取实装级。`quick=true` 输出理论计算书和初步用料表。`write=true` 时把所算那一级的电感、电容和开关频率写进电路候选的仿真参数，返回新候选；`roles` 指到别的功率级或台架元件时拒绝，台架负载开关和别的级的开关不动 |
| `check_calculation` | 把模型自己的计算表和这一版电路的仿真记录逐条对照：理论对仿真（相符、不符）和应力余量（余量够、余量不够、超额定），读不了的写“无法核对”和原因。只读已有波形，不启动仿真，不含任何拓扑的公式，不给“合格”。见[计算表核算](#计算表核算理论对仿真和应力余量) |
| `tune_controller` | 按拓扑套控制模板（直流变换单环／双环、PFC 双环、三相逆变 dq 双环），在平均模型上按穿越频率和相位裕度整定 PI，给出裕度和限幅；可写进已有控制框图候选的 PI 方块，或为直流变换新建控制框图 |
| `generate_firmware` | 传 `control_path`、`map_path` 和可选的 `target="stm32g474"`。读取映射内的电路文件，返回独立工程目录、文件列表、传感器增益和偏置、PWM 实际频率与死区、比较器引脚和 DAC 门限。输入和输出均在所选工作区内 |
| `run_design_cases` | 改完设计先用 `screen=true` 快速筛查最紧的一到三个工况，都有余量了再交整张表（见“改完设计先快速筛查”一节）。整张表按指标表和电路的 `bench` 逐工况运行 ngspice，报告读数、判定、余量、依据和标注波形图；设计和上一次不同时用 `change_note` 写为什么改，返回的 `design_change` 列出同一工况各项读数改前改后；同一工作目录里指纹完全相同的运行不重跑（见下文第 17 条），`preview=true` 只列哪些工况读已有记录、哪些要跑及原因，不启动仿真 |
| `measure_waveform` | 直接读取工作目录中的原始 CSV，按给定窗口与限值出读数和 SVG 图。支持交流有效值、带宽受限纹波、均值、极值和逐点界限，以及频率（`frequency`）、THD（`thd`）和功率因数（`power_factor`）。判合格前要有步长减半复核：`simulate_candidate` 生成的 CSV 会自动找已有的复核记录，补跑时间短（约 1 分钟内）就当场补；时间长则返回未判定，并在 `missing` 写明缺哪次复核、在 `next_step` 给出补跑的调用和预计时间 |
| `export_harmonic_figure` | 交流题 THD 项的谐波柱状图：参数与读 THD 的 `measure_waveform` 相同（`path`、`signal`、`window`、`frequency_hz`、`harmonics`、`cycle_signal`），柱子是那次读数的各次谐波，THD 与读数逐位相同。写出可在编辑器重开的波形工程（时间窗为读数用的整周期，另附谐波分量表）、编辑器原生 PDF／SVG／PNG 和回执（原始记录及其 SHA-256、实际窗、基波、THD 计到 40／100 次和 20 kHz、最大的几次谐波、对应的 `measure_waveform` 调用），并给一句建议题注。读不出 THD、电路不在给定频率或记录太稀的拒绝并说明原因 |
| `export_data_figure` | 横轴不是时间的结果图：效率对负载、纹波对频率、伯德图、谐波对阶梯限值线、容差直方图；三维曲面加色条、波形或频谱瀑布图，可加彩色圆点和限值墙。数据直接取自 `run_design_cases` 的 `report.json`、参数范围搜索的 `results.json` 或带表头的 CSV；只传 `data` 时先列出有哪些列。没跑成、没稳定的点不画，线在那里断开；未判定的读数默认不画。写出图的工程、数据快照、PDF／SVG／PNG 和回执，见[数据图](DATA_FIGURES.md) |
| `recheck_half_step` | 对 `simulate_candidate` 的波形 CSV 只补跑一个窗口的步长减半复核：从原仿真在窗口前保存的全部状态接着跑到窗口末，最大积分步长减半、窗口内记录间隔减半，不重跑全程。跑完后再调 `measure_waveform` 会自动用上 |
| `check_steady` | 按验收表 README 第四节 1b 判稳：读数窗口前连续三个窗口（直流至少 20 ms 且为整数个开关周期，交流整周期统计量为整数个基波周期且至少 100 ms）的统计量两两差是否小于门槛（允差的十分之一；单侧限值取读数到界限距离的十分之一）。不稳时给出记录里最早判稳的时刻；传 `wait_s` 时按 1c.iv 算提前取样误差 E |
| `compare_models` | 按 3a 量平均模型与开关级的偏差 δ：从平均模型仿真保存的状态接着跑一段开关级（只把平均桥臂改成逐开关，其余元件、控制器参数、探头不变），同窗读两边，δ 加在不利方向后判，出两种模型的叠图。同一段可供窗口在段内的其他读数沿用；预计较长时可 `background=true` |
| `close_out` | 收尾计划：`run_design_cases` 之后，按设计日志里这版电路的每条读数（指标、工况、台架设置）给一个动作，不启动仿真。`keep` 合格；`redesign` 不合格或可信读数余量不够，先改设计；`deliver` 未判定但余量够、结果页交读数和波形，不再补；`windows` 余量够但读数用的模型看不到这个量（平均模型读恢复时间等），把电路的桥臂换成开关模型（其余不动）登记为新候选，`runs[].call` 是对它跑这个工况的 `run_design_cases`（两段跑：平均全程加事件前后开关短窗，`reuse=true`），新读数在结果页替换平均模型那一行，两段跑时调用里带 `averaged_max_step`（平均全程按这版设计自己的步长，比默认 5 µs 宽时才带）；同一工况、同一台架上要重跑或重画图的读数并进这次开关变体运行，不另跑平均模型；桥臂已是开关模型的电路（两段跑后某行最不利时刻落在短窗外）也走 `windows`，电路不变；`whole_switching` 两段跑做不了（如桥臂换不了平均模型、整段开关级又太长），只列原因不开跑；`rerun` 改电路后没重跑、没跑完或没跑过的工况；`original_axis` 时间轴压缩的读数；`review` 在 `review` 里点名、余量不够仍要补精确证据的项；`efficiency` 批量读数里的效率只含导通损耗（平均模型的长工况，是上限）：从那一批的记录找出储能电压过区间两端和中点（如 13／12／11 V）的时刻，`runs[].call` 是对读数那一批电路的 `efficiency_estimate(at_s=…)`，端口、储能元件和器件数据文件都已填好，数据文件只认这版电路绑定的选型（`choose_parts` 写进电路的 `parts.power_file`，不按器件编号在工作区里找），缺哪个开关或二极管写在 `missing`；还没有绑定时先在这版电路上 `choose_parts`，选型会把开关 Ron 换成所选器件的，用它返回的候选重跑这几个工况（平均模型工况按记录复用），并用 `simulate_candidate` 在这个候选上跑一次开关模型（效率点的数值设置取自这次），再 `close_out`；只含导通损耗的上限已经余量不够或超限的，是 `redesign`，不排效率点；`gap` 程序补不了的缺口（缺器件手册损耗等）。`bench` 实测项（见第 2 条 h）：交估算和波形，不补证；估算越限或余量不够的给 `redesign`，给不出估算的写明缺什么，不为它单独开跑。补跑按工况和台架设置分开（`runs[].under`），每次都用读数那一批的测试台：电路取这版设计，测试台元件（电容组、负载、热插开关等）的设置取那一批的，不是候选自己的台架时另登记候选。跑完再调一次 |
| `plan_evidence` | 证据规划器：传入冻结验收表的若干项（每项一个 `measure_waveform` 读数，加 `kind`：`steady` 或 `event`），逐项列出读数、步长减半复核、三窗判稳、平均与开关级对照 δ 哪块齐了、哪块缺、补跑要多久；几项共用的复核或对照段只列一次。`run=true` 时按顺序补齐（前台最多 600 秒），`background=true` 在后台补齐 |
| `design_review` | 九项设计自查和独立评审；绑定了控制器又给了指标表时，先按题目的负载阶跃、断电、复电、输入变化和各工况启动让控制器各跑一小段平均模型（控制动作演练，结果按电路和指标表缓存，超出时间预算或有仿真没跑成的下次重跑），保护误跳、输入被判据锁死、复电回不来、积分器冻结或启动顺序停住时多一项“控制动作演练”（`control_actions`，已标出问题），也要答，返回的 `rehearsal` 给出跑了几次、发现什么、是否跑完（`complete`、`missed`）和记录目录；工具估出某个工况的积分步数按每秒约 4,000 步（或这台电脑实测的速度）超过一次仿真的时长预算，或平均模型跑得较久而控制器里有门限比较器不经锁存或延时直接改变控制器输出时，多一项“仿真耗时”（`run_cost`，已标出问题），也要答；指标表要效率时多一项“磁件损耗来源”（`magnetic_loss`），逐个列出磁芯损耗或交流铜损没有来源的电感和变压器，这一项不用作答，补上来源就不再标出，用法见下文“磁件损耗先找到来源”。`answers` 逐项作答，`reviewer` 和 `findings` 登记独立意见。有测试台时，`execution_check.cases` 给出各工况开关网表的指纹与实际取值。`execution_check.issues` 列出阻止方案页提交的具体差异。 |
| `checkpoint` | 三处用户检查点：`stage` 为 `plan`（方案定稿）、`results`（仿真结果）、`figures`（出图清单）；`action="open"` 生成给用户看的一页（`show_owner`，同时存到 `agent-output/checkpoints/`）和一份附录（`appendix_file`），之后停下等用户；`summary` 只写两三句结论，长说明放 `details`，要用户定的事用 `question` 加 `options`，批量表之外读到的不合格项用 `problems`，没有成套读数的改动用 `change_results` 写结果；用户回复后用 `approve` 或 `revise` 连同 `owner_words`（用户原话）记录；`status` 读统计和逐次修改的记录（`changes`）：仿真次数、每次修改为什么改和同一工况前后的读数、点头和要求修改的次数；`change_notes` 补写某次修改的原因 |
| `read_result` | 分段读回仿真类工具答案里没放进来的内容：`path` 写答案里 `record` 给出的文件，`part` 写位置（如 `/waveforms/0/samples`、`/results/3/readout`），长列表按 `offset` 一页页读 |
| `job_status` | 查后台任务的进度、取结果或取消。`simulate_candidate`、`run_design_cases`、`recheck_half_step`、`compare_models`、`plan_evidence` 传 `background=true` 时返回 `job_id`；`wait_s` 最多等 600 秒，不给 `job_id` 时列出全部任务 |

### 快速选型与初步用料表

1、将题面读成指标表后，可以用 `size_components` 的 `quick=true` 先计算初值。也可给定拓扑及 SI 参数。例如输入 `{"topology":"buck","params":{"vin":12,"vout":5,"power":10},"quick":true}`。不需要电路候选或求解器。保留原表，不同时传入 `write=true`、`stage` 或 `roles`。

2、储能容量可用法拉单值或范围。例如 `{"path":"project.spec.json","params":{"storage_capacitance":[2.2,2.8],"fs":50000},"quick":true}`。按最大容量算充电，按最小容量算保持。若断电时的储能电压有依据，可补充 `params.holdup_start`（V），注明是实测输入还是假设。缺值时保持时间待验证。不要将开机电压、充电目标或端口耐压直接代入断电时刻。

3、储能电压范围用 `params.storage_min` 和 `params.storage_max` 表示。快速选型遇到未知参数名会列出可用名并停止计算。给定的参数优先于指标表。若未给 `charge_current_max`，工具会按相同充电条件取各启动方式中最严格的全段峰值上限。所需平均电流已高于此上限时，充电项标为“超线”。

4、保持时间按给定功率或断电时的恒流负载估算。恒流工况下，按额定电压与假设效率估算时长，另按允许的最低母线电压、不计损耗计算理论上界。仅当上界也低于要求时才标“超线”。任一项超线，整页标“超线”，其余均为“待验证”。估算结果不写入验收成绩。

5、`page` 指向文字计算书，`data` 指向同版 JSON。两份材料的 `revision` 相同，每次调用都使用新目录。计算书列出初值、公式和假设。`bom` 列出功率级主要器件及估算数量，`devices` 仅按静态耐压至少高出最高端电压 5% 初筛，附手册摘要和页码。采购前还要核对瞬时应力、温升、动态与多周期漂移。需要把参数应用到候选时，另行使用 `write=true`。

6、传 `candidate_id` 时按候选的实际接线认拓扑，计算书开头写电路指纹和认出的各级。公式只覆盖 Buck、Boost、四开关升降压（两侧桥臂各两只开关）、Boost PFC（四二极管整流桥后接 Boost）、图腾柱 PFC 和三相逆变 LC 滤波，且一对母线上只有一个单元。SEPIC、Cuk、Zeta、反激、正激、DAB、LLC、移相全桥、反相或两开关升降压、交错或多模块并联、晶闸管和模块化电路直接拒绝。不在这些单元里的开关管和电感也会导致拒绝，返回的原因列出器件。拒绝后由模型自己给出计算，再用工具核对接线、应力和仿真。`topology` 须与实际接线一致。指标表只决定是直流变换、PFC 还是三相逆变，Buck 还是 Boost 由接线决定。图与网表对不上时（校验报 `netlist-open`、`netlist-short` 等接线类错误）不计算，纯排版提醒不影响。带二极管的 Buck、Boost 单元只能单向传递功率，电源接在它输出侧时拒绝，原因里写出两侧的网络名。从电源沿每条路径走到第一个功率端口，二极管只按导通方向走。经过该端口才能到达的另一侧属于旁路，不单独算作供电路径。若两侧都有独立路径，结合串联电阻与电源直连情况判断。单电源下仍无法区分方向的单向级拒绝计算。单向级串联且共用母线和回流时，沿已确认的供电方向检查后级：某一级的输出侧接在已供电的母线上，而它的输入侧只有负载（或另一个单向级的输入）、没有电源或储能时拒绝，原因里写出耗电的位号。输入侧有电源或 `bench.storage` 标出的储能时，它是这条母线的另一路供电（备用电源、双输入），照常计算。没写 `bench.load` 时，输入侧接到回流线的电阻按负载看待。两级之间隔着滤波电感、或前一级是同步整流时，这项检查不覆盖。`bench.storage` 须填写电容位号。电容两端要各有直流通路接到同一级的功率端口和回流线，途中可以有接触器、采样电阻或任意阻值的串联电阻，等效串联电阻画在上侧或下侧均可。途中再串有电容（含带均压电阻的串联成组）时，一只的容量不是整组的容量，不能按单只电容计算：电路照常识别，只是储能要求不计算并写明原因，没有储能要求的指标表不受影响。指标表有储能要求时，先找出该电容所在的级，再核对 `topology`。电路没有写 `bench.storage`、储能元件没有接在任何一级的端口上、或 `params.stage_inductor` 指的不是储能级时，不计算，不把储能要求套到按名称选的那一级上。一组要求只描述一级直流变换，`topology` 里写两级直流变换（如两次 `buck_boost`）时拒绝，请一次只算一级。没有储能要求而电路里有几级同名又分不出时，用 `params.stage_inductor` 填要算那一级的电感位号。即使只有一级符合拓扑名，指定的电感也须属于所选级，否则停止计算和写回。开关频率取所算那一级实装开关的 `frequency`，计算书写明取自哪些开关；图里读不到或同一级各开关频率不一致时用默认值并写明是假设值，不是实装值；给了 `params.fs` 而与实装不同时，按给定值算并写明两者不同。电路里指标表没有描述的级标为“未计算”。频率不高于 10 Hz 的定时开关（负载阶跃、投切）只列为备注。不传 `candidate_id` 时，计算书注明拓扑按需求推荐，没有核对任何接线。`revision` 含电路指纹，只挪画面位置或改标注不变，改接线、改值、改开关延迟、测点定义、反馈绑定或保护设置就变。

### 工程初设草稿

1、已有电路候选和指标表时，调用 `size_components`，例如 `{"initial":true,"candidate_id":"候选编号","path":"project.spec.json"}`。也可以用 `spec` 直接传表。一次选择一种模式，初设时不传 `quick`、`write`、`stage` 或 `roles`。若有多级载波，请分别核实各级估算所用的频率。

2、先打开 `page`。对照理论和实装的功率级、开关数、电感和电容。功率级按实际接线识别，规则同[快速选型](#快速选型与初步用料表)第 6 条。计算书按电路指纹对应到实装级，电感和电容按角色比较，例如功率电感、母线侧电容、储能侧电容，并联电容合计。计算书属于另一版电路、识别不出或级数不符时，不逐级套用，按位号人工核对。拓扑不在公式范围时，理论部分写“未计算”及原因，草稿其余部分照常生成。比值仅供对照，不能据此判断余量或采购数量。`sizing` 是计算书，`input` 保存当次输入，`data` 是本版的检查明细。更换候选、参数、指标或记录后重新生成。

3、按启动、断电、复电、模式切换和保护误触发逐项查看。`planned` 是网表激励给出的候选事件数。`located` 是在同版普通平均轨迹上覆盖的诊断时段数。`observed` 只计有有效开关短窗局部读数的事件。开关短窗须从零开始或从已核实的前史接续，首周期无法证明后续没有漂移。

   模式行列出断电、复电和升载等候选触发。即使在平均轨迹上看到这些时刻，也不会计为已定位的控制切换沿。看 `missing` 了解缺项。储能电压交越单列在 `references` 和 `references_located`，分别为参考区间数和已找到两端交越的区间数。

   普通批量平均记录须核对同一候选、工况、初态、快照、网表、仿真版本和波形指纹。裁剪分窗仅在保留全部采样且解压后与原始指纹一致时使用。只剩片段或抽稀概览时无法确认完整时段。

4、初设不启动仿真。缺少符合条件的本机记录、测点或必要的前史时，保留“待验证”。按页上列出的时段补查。三相测点、单独导入的外部波形须另外核实。把同一 `revision` 的草稿和输入交给独立评审者。器件逐项列出待核内容，暂缓采购。正式流程仍须完成 `design_review`、用户确认和规定的验收。

5、“本版仿真读数”一节先按实装电感推算纹波：取计算书工作点，按连续导通时纹波与电感成反比估算，不需仿真。推算值达到设计纹波两倍时写入 `issues`。随后读取本工作目录里最近一次属于本版的 `simulate_candidate` 或 `run_design_cases` 记录。一份记录同时满足三条才算本版的：电路的电气身份相同（接线、取值、开关延迟、测点定义、台架用途、读入的控制器、反馈绑定、驱动和保护设置，与“改版后旧结论失效”用同一套判断）；按本版候选重建的网表签名与波形旁的来源记录一致（改了负载、仿真时长或步长也算另一次仿真）；波形文件摘要与记录时相同。批量工况逐个按该工况的网表和运行记录核对，工况定义须与当前指标表相同；两段式和已裁剪的记录这里不读。读数段取记录自身时间轴的末尾：开关记录取最后 20 个开关周期，各级按自己的开关频率计，输出电压按最慢的一级计，表中写实际读到的起止时刻和周期数。记录不足 20 个周期（只容许记录首个采样点那一步的误差，19.5 个周期不算 20 个）、每周期不足 8 个采样点或读不到该级唯一的开关频率时，只列数值，不作稳态判断，也不出纹波倍数提示。读数段够长时，按时间四等分，各段取时间加权均值。用均值绝对值的最大值和全段峰峰值中较大的一项作为基准。四段均值的最大值与最小值之差超过基准的 1% 时，视为仍在启动或过渡过程。此时只列原始范围，不与设计纹波比较。`long_enough` 记读数段是否够长，`steady` 记是否稳态，两者分开。列出各功率电感电流和输出电压的均值、最小、最大和峰峰值。输出电压取 `bench.probes.output_voltage` 指明的测点，写有负号的按负号读；没有绑定时写缺测，不按测点顺序猜。绑定的名称去掉负号后须是图中的电压测点，记录里该列的单位须是伏；绑定到电流、驱动或控制信号测点时写缺测并说明原因，不把它标成电压。列表绑定逐项核对。电感电流同样只读单位为安的列。电感电流再与计算书的设计纹波，以及按实装电感推算的纹波对照。实测峰峰值达到设计纹波两倍时写入 `issues`，同一电感不再重复推算的提示。提示核对电感量、饱和电流、峰值电流和是否断续。工作点与计算书最坏点不同时不能直接比较，所以只提示，不判不合格。最近的记录属于改动前的电路或工况时，`readings.status` 为 `old`，写明改了哪些值，旧读数不代入本版。本版只认最近一次仿真，说明和 `readings.record` 写出是哪一次。`readings.status` 为 `unverified` 时，那一次核对不上：文件缺失或损坏，波形被替换，报告少了工况、重复或跑成没跑成说法相反，设计日志里它那一条前后矛盾，或目录不在、无法确认跑的是哪一版。为 `unread` 时，那一次对得上，但一个读数也没读出来，例如没跑成、波形已裁剪或没有测点。这两种情形都不列读数，也不拿更早的记录顶替，重新仿真即可。只有确认那次跑的是别的版本，才继续往前找。设计日志从 2026-12-24 起记下每次仿真输入文件的摘要（`input_sha256`），用来分清“跑的是另一版电路”和“输入文件后来被改过”。一批里没有跑成的工况逐个写明。

   下面五类风险按工况取批量记录时用同一套判断：每个工况取最近给到它的那一批，那一批核对不上就写明是哪一批、为什么，不往前找。是不是同一个工况，看它让电路怎样跑：把那一批的指标表和台架与本版的各自布置到电路上，得到的电路相同就是同一个工况。台架由电路自带还是调用时传入、指标表改了标题或限值、前面插入工况使编号后移，都不影响。测点只决定怎样读波形，本页一律按本版自己的测点读。没有给到这个工况的批次，以及确认负载、输入、事件或时长不同的工况，不算它的记录。各工况都找到以后，更早的批次好坏都不影响结果。

   平均模型记录不含开关纹波，取末尾一成，只列均值和范围。

### 计算表核算：理论对仿真和应力余量

1、用途。计算由模型自己做，工具不再逐个拓扑补公式。`check_calculation` 把这份计算和这一版电路自己的仿真记录逐条对照，回答两件事：算出来的数和仿真读数对不对得上（理论对仿真）；器件额定值离仿真读到的应力还有多少（应力余量）。它只读已有波形，不启动仿真，不含任何拓扑的公式，也不给“合格”。合格仍只由 `run_design_cases` 按验收表给出，核算结果是并排的第二栏。

2、什么时候用。电路已经用 `run_design_cases` 或 `simulate_candidate` 跑过之后调用，例如 `{"candidate_id":"候选编号","sheet":{…}}`；也可以把计算表存成工作目录里的 JSON，传 `path`。批量仿真有多个工况时，一张表对一个工况：在表里写 `case`，或调用时传 `case`，值是批量报告里的工况编号（如 `case1`）。两处都写时必须一致，不一致就拒绝。要不要写工况看最近那批设计里有几个工况，和其中几个还留着波形无关。小电路一张表不到 1 秒；记录长的工程要几秒，因为要核对这个工况的记录是不是这一版电路跑出来的。

3、计算表的写法。

```json
{
  "format": "circuit-drawer.calculation/1",
  "title": "SEPIC，9 V 转 10.3 V 的手算",
  "window": [0.007, 0.008],
  "claims": [
    {"id": "la_max", "signal": "i_la", "statistic": "max", "value": 0.668, "tolerance": 0.04, "unit": "A",
     "basis": "平均电流加半个纹波，纹波 = Vin·D/(La·fs)"}
  ],
  "ratings": [
    {"id": "qm_vds", "device": "Qm", "signal": "v_qm", "statistic": "max", "rating": 30, "unit": "V",
     "source": "所选 MOSFET 手册的漏源耐压 VDSS"}
  ]
}
```

   a. `claims` 是算出来的数。每条写 `id`、`signal`（波形里的通道名，电压源电流这类方向相反的量在前面加 `-`）、`statistic`、`value`、`tolerance`（绝对量，单位和 `value` 相同）和 `basis`（一句话说明怎么算的）。取样窗用表头的 `window`，也可以逐条写。`unit` 可以不写，写了就和通道的单位核对。
   b. `ratings` 是器件的额定值。每条写 `id`、`device`（图上这只器件的编号）、`signal`、`statistic`、`rating` 和 `source`（出处：型号和手册里的参数名）。`window` 不写时取整段记录，起动冲击也算在内；只想看稳态就自己写窗口，这时结果会注明只核了取样窗：`max` 和 `abs_peak` 另列窗外那部分记录的最高值和按它算的结论（`outside_window`，只看落在窗外的点），其余统计写明窗外没有核；窗口盖住整段记录时没有这一项。余量不写时按额定值的 5% 留，和验收读数的余量规则相同；`margin` 可以写成要留的绝对量。
   c. `statistic` 可用 `mean`、`min`、`max`、`abs_peak`、`rms`、`pp`（额定值不用 `min`）。`rms` 要给 `frequency_hz`，按窗口里实测的整周期读。`pp` 是窗口内记录的最高值减最低值，用来对电感纹波电流和输出纹波的手算，窗口取几个开关周期；它不是 `measure_waveform` 的 `ripple_vpp`（题面的示波器读法，10 Hz 交流耦合）。
   d. 表本身有问题时不核，一次列出全部要改的地方。

4、结果怎么读。
   a. 理论对仿真每条给 `相符`（读数在 `value` 加减 `tolerance` 之内）、`不符` 或 `无法核对`。`tolerance_share` 是容差占计算值的比例；计算值为 0 时没有比例，只按绝对容差核，说明里写明。
   b. 应力余量每条给 `余量够`、`余量不够`（没超额定值，但留的余量不足）、`超额定` 或 `无法核对`。
   c. 每条带仿真读数、取样窗和取样时刻（峰值出现在什么时候）。有效值另带整周期数和每周期点数（`cycles`、`samples_per_cycle`）。`flagged` 列出不符、余量不够、超额定和频率不符的条目，`unread` 列出无法核对的条目，`beyond_window` 列出取样窗之外贴近或超过额定值的条目（只提醒，不计入结论），`unrated` 列出图上没写额定值的开关管、二极管、电感、电容和变压器。`record` 说明读的是哪一次仿真（工具、时间、目录 `run`、工况编号和定义 `values`、平均模型还是开关模型、记录范围）；无法核对时同样写明是哪一次。批量仿真的读数，在 `text` 和结果页第 1 条里就写出批次、工况和它的取值。`files` 是结果的 JSON 和一页可读的表。
   d. 整体 `status`：有一条被点出就是 `不符`；没有被点出、但有读不了的是 `无法核对`；全部对上才是 `相符`。

5、哪些情况是“无法核对”。无法核对不算相符，每条都带原因。
   a. 这一版电路最近一次含这个工况的仿真不能用：没有跑成（`failed`），或者波形已裁剪、缺失、和运行记录不符、时间被压缩、是两段式记录（`unverified`）。这时写明是哪一批、工况怎么定义的、为什么不能用，不拿更早一批的同名工况顶替：同一个 `case1`，两批的输入电压可以不同。
   b. 说不清最近一批跑了哪些工况，或者认不出它跑的是不是这一版电路。一批跑了哪些工况以设计日志（`design-log.json`）为准，报告要和它一致：报告缺了工况、同一工况有两条、有条目没有编号、跑成没跑成和日志说法相反、报告读不出来，都算对不上，写 `unverified` 和差在哪里。字段按写下的类型认：`ok` 只能是 true 或 false，工况清单只能是工况编号的列表，运行记录、指标表和电路表缺了必要的部分或类型不对，都算不可信，不替它解释。日志里的那一条自己也要前后一致：写的是单次仿真却带着 `report_file`、工况清单等批量才有的字段（或反过来），缺了该有的字段，两条写着同一个目录，都停在这一次，不按它写的工具名或候选编号去猜。存下的输入文件要对上日志记的摘要（`input_sha256`，2026-12-24 起记录），对不上就是文件坏了或被改过，不当成“别的电路”跳过；没有这项摘要的旧日志，只能认出同一个候选自己跑的批次，它的电路表不会变，存下的和它对不上也按损坏处理（外接的控制器文件改过除外，那是改版）。只有日志和报告都没有提到这个工况，或者那一次确实是单次仿真，才读更早含有它的那一批，并在说明里写出。旧版本留下的日志没有写全的，同样按说不清处理。遇到这几种情况，把这个工况重跑一次就能核。日志按跑完的先后写，后台又可以同时跑两次仿真，所以排在最后的一次可能提出得更早：先在后台用 24 V 跑，没跑完时把指标改成 21 V 只补跑这个工况，后台那批最后才跑完。每次在同一工作区提出仿真时，先在设计日志中预留序号（`last_asked`），完成后在该次记录中写 `asked`。取消可留下空号。两批完成顺序与提出顺序相反，或旧版为两批分配了同一序号时，要核实两份记录、工况取值和实际运行设置都一致才能沿用。核实不了就写 `unverified`，列出两批（另一批见 `record.asked_later`），把要核的工况重跑一次。没有序号的旧记录仍按日志顺序读取，所以升级后要把还开着的旧版服务一起重开：旧版服务跑的仿真不带序号，和新版服务同时跑时分不出谁先提出。另外，读数之后又开始过、还没有记进设计日志的批量仿真（在跑、取消或中断），会在说明里写出目录名，跑完后再核一次。如果后来只重跑了别的工况，而且那时指标表已经改过，读数仍取自最近真正含这个工况的一批，但会在 `text` 里写明它没有证明适用于后来的指标表（`record.later_spec` 给出是哪一批）；要按新指标表下结论，先把这个工况重跑。
   c. 这一版电路还没有自己的仿真记录。改过电气参数后没有重跑也算：旧波形不代表这一版电路，结果会列出改了什么（例如 `Cf.value 47u → 33u`）。只平移或重画、接线和参数都没变的，原记录照样算数。判断“日志里这一条是谁的仿真”和工程初设的读数、风险表用的是同一处代码，同一处损坏在两边的说法一致。
   d. 波形里没有这个通道（先加测点再跑）、取样窗超出记录范围、单位对不上、图上没有这只器件、表里写的工况在记录里没有。
   e. 应力读数是零或负数：这个方向上没有应力，多半是 `signal` 的正负号写反或测点没接上，不能算余量够。
   f. 记录来自平均模型：没有开关纹波，只能核平均值；峰值、有效值、峰峰值要用开关模型重跑后再核。

6、不符之后怎么办。不符、余量不够、超额定是提示，不拦任何流程。逐条看是计算错了还是电路没按计算搭：电路错就改电路重跑，计算错就改计算表再核。不要放宽容差来凑；容差超过数值的四分之一时，结果里会加一句“这条相符说明不了多少”。有效值实测的基波和表里写的 `frequency_hz` 不一致，说明电路没有运行在计算所用的频率上。写在 `claims` 里的判不符。写在 `ratings` 里的，读数和余量的结论照留（余量不够、超额定的提醒不会丢），另记频率不符：`frequency` 写出表里的和实测的频率，条目进 `flagged`，整体 `status` 是 `不符`。

7、它点得出什么、点不出什么。它只对计算表里写了、波形里又有测点的量有效。陌生电路回归集里，冻结判定把指标全判合格、设计其实错了的反例有 14 个（电感或电容差一位、励磁电感取小、开关频率减半、开关管选低一档、效率算高），它点出 13 个。没点出的一个是 SEPIC 第二只电感少一位：表里没有这只电感的电流，波形里也没有它的测点。所以每只储能元件和每只开关管，至少各写一条能反映它的量。实测结果和做法记在陌生电路回归集说明的第 9 条（开发文档，不随发布包提供）。

8、范围和没做的。
   a. 表里的 `efficiency` 一栏可以写，当前不核。功率平衡、参数和接线是否对应，属于后面的步骤，还没有做。
   b. 核算结果目前不进结果页，也不进仿真结构化记录。
   c. 不核 `device` 和 `signal` 是不是同一只器件上的量：通道写错，会把别处的读数当成这只器件的应力。没写额定值的器件只列名，不代它们判断。
   d. 波形裁剪以后不能再核，只能重跑；没有按需保留的开关，也不能指定读哪一个历史批次。
   e. 读数是单次仿真记录的原始值，没有半步长复核，也不套用验收判定的取证规则（例如有效值要 100 ms 整周期）。和手算对照不是验收。


### 通过 MCP 修改 MMC 图

1、试用包在安装目录的 `examples/MMC` 内提供 `MMC-2.json`。把它复制到图纸文件夹。在 Codex 或 DeepSeek Harness 的 MCP 配置中，按第一节指定同一工作目录。

2、在新的对话中输入“把这张 MMC 的每条桥臂从两个串联半桥单元改成三个，沿用上一版双栏排版，更新六臂总览、A 相上桥臂和半桥单元详图，保存新的可编辑工程并导出 PDF 和 SVG。”

3、智能体读取工程，用 `insert_series_modules` 的 `insertions="each_arm"` 对六条实测串联支路各插入一个实例。返回值列出新增实例、两端的端口连接和可沿用的组合 ID。图上手写的数量说明随返回值列出，智能体可按原意更新文字、另存 JSON，并用原组合导出。重开后可以移动单元，连接点跟随端口；在“美化出图 → 组合出图”查看子图，在“导出检查”查看最终 PDF 字号与线宽。

4、仅改指定支路时，给 `insertions` 传一个或多个 `{"start":"M2.N","end":"L1.a","like":"M2","new_id":"M3"}`。两个端点须直接相连。`like` 指定要复制的实例，`ports` 可明确新实例的入口与出口，`at` 可指定其原点。整个批次校验通过后才返回新候选。

### 读取、保存与导出候选

1、读取、编辑、校验、保存、出图构成一次完整操作。每次编辑都返回新的候选 ID，后续操作使用新 ID。原候选仍可查询。源文件发生人工修改后，重新调用 `read_document` 可取得新的源版本。

1a、自动分区遇到重叠或标题冲突时，按组合 ID 导出的 `manifest.json` 在 `skipped_frames` 里列出生成该组合时跳过分区的原因。

2、`edit_candidate` 的每项修改由 `path` 和 `value` 组成。对象使用字段名，列表使用从零开始的整数索引。父对象须已存在，增加或删除列表成员时可替换整个列表。下面把现有仿真输入电压字段设为 48 V。

```json
{
  "candidate_id": "读取工具返回的候选ID",
  "changes": [
    {
      "path": ["simulation", "components", "Vin", "dc"],
      "value": "48"
    }
  ]
}
```

3、完整重画时调用 `create_candidate`，将新坐标表放在 `table`，将原候选 ID 放在 `base_candidate_id`。这样会保留原图的相对文件查找目录和源版本信息。校验失败的候选仍可查看、修改，保存及出图要求检查通过。仿真入口另外检查电气参数、器件支持范围与求解结果。

4、`save_candidate` 默认生成带内容摘要的文件名。也可用 `filename` 指定同目录下的普通 `.json` 文件名。已有不同内容时会要求换名，相同内容可重复保存。副本与源文件使用同一目录，控制表、波形数据等相对引用可以继续解析。随后可从 Circuit Drawer 启动器打开该 JSON。

5、导出结果分别放在独立目录中，成功结果带 `manifest.json`，记录候选版本、栏宽、原文件查找目录、校验和成品摘要。出图失败的暂存文件会被清理。候选保存在本次服务进程内，关闭服务前可先保存所需的 JSON 副本。

5a、在 Codex 或其他 MCP 客户端中可说“用双栏从这个工程出论文图，把各相回线画清楚，导出 PDF 和可编辑工程”。客户端调用 `read_document(path, profile="double")`，然后调用 `compose_paper_view(candidate_id)`。返回新候选、`composition_ids`、代表实例、参数变体数量以及逐支路的器件、内部引脚和外部网络。以新候选调用 `save_candidate`，并对每个组合 ID 调用 `render_candidate(candidate_id, formats=["pdf","svg"], composition_id=...)`。PDF 及其他成品格式返回实测纸宽、图高、字号、线宽和字体嵌入结果。TeX 单独导出时没有印刷测量值。

5a-1、`print_checks` 的 PDF 最小字号分开判定正文与上下标。成功测量时，`measured_pt` 为正文最小字形的纸面点数，`page` 和 `glyph` 给出其位置线索；有上下标时另给 `script_pt`、`script_glyph`。正文须达到阈值（默认 8 pt），上下标须达到阈值的四分之三（6 pt），任一不足时检查记录为 `warn`。自动调字号按两者中差得多的一项放大，不再只因下标偏小而放大整图。无法读取文字的 PDF 记录为 `unknown`。修改工程后重新渲染即可复查。SVG 宽高自带物理单位。

5b、`intent="overview"` 只取总览，`intent="branches"` 只取可校验的重复 L、C 支路。可用 `focus_instance="M2"` 选择关心的实例。未记录栏宽的工程若单栏校验失败，工具会尝试双栏。可在 `compose_paper_view` 中用 `profile="single"` 固定栏宽。总图优先沿用现有布线。过高的纯模块图在有可区分的公共母线时生成模块分组和母线图。长详图会单列，`oversized_panels` 提醒需要核对高度。分相图描述画出来的那部分端口连接。电路仿真通过 `simulate_candidate` 另行运行。

5c、`auto` 和 `overview` 会检查 T 接点与固定引脚。导线可沿器件轴线直接进入引脚时，候选会消除多余折返，复核附近的分支、跨线及整机引脚连接。`straightened_wires` 列出改过的导线路径。匝比文字与变压器分离时，候选会尝试恢复绕组旁的默认位置，`anchored_ratios` 列出通过纸面净距检查的变压器路径。指定 `focus_instance` 时，整理范围限于该实例的共用定义。

5d、三相六臂与星形电阻负载匹配时，`arm_connections.phases` 逐相返回负载引脚对，以及从上母线到相端、从相端到下母线的有序器件引脚对。可用 `focus_instance` 指定代表单元及其所在臂。省略时自动展开第一条上臂及它的首个单元。重新接线后请对新的电路候选重新调用 `compose_paper_view`。

5e、对于电源独立、交流侧串接的全桥，可说“画这张电路的工作原理图。”或“画这张电路的系统结构框图，标出级联接口。”选定文件夹只有一个工程时，直接调用 `publish_paper_figure(intent="principle")` 或 `publish_paper_figure(intent="structure")`。文件夹中有多份工程时传 `path`，已有候选时传 `candidate_id`。结果中的 `project.path` 是可重开的副本，`exports` 给出 PDF、SVG 和纸面实测值，`presentation.interfaces` 列出每一处级联的两端。需要先审图时，同一用途也可传给 `compose_paper_view`。目前可识别单相开口或串联 R、L 返回支路，以及末端共星点、各相开口的三串。超出可核对范围时工具会说明原因。

6、`simulate_candidate` 的 `window` 使用秒，`signals` 使用实际 CSV 列名或可唯一对应的探针名。省略区间时取数据末段 10%，指标按完整采样数据计算时间加权平均值、RMS、最小值、最大值及峰峰值。波形缩采样仅用于屏幕显示。结果的 `run_id`、图纸摘要、软件版本、时间区间、文件路径及 SHA256 写入 `run.json`。

6a、常用功率模板建好就能仿真。改了电路之后按这个顺序：加、删器件或改接线后调用 `update_netlist`，核对返回的 `changes`（新增引脚、合并或拆开的网络是否都是有意的）；再用 `set_simulation` 给新器件填参数、改设计值、选参考地和测量通道，新器件多时加 `fill_defaults=true` 先填默认值；返回的 `simulation.ready` 为真后调用 `simulate_candidate`。例如给模板加一个超级电容 `Csc` 后：`update_netlist(candidate_id)` → `set_simulation(candidate_id, fill_defaults=true, components={"Csc": {"value": "0.5", "initial": "16.9"}})` → `simulate_candidate`。模板的默认参数只是能跑通的开环工况，不代表任何题目的设计值。要闭环时调用 `add_control_loop`：如 `add_control_loop(candidate_id, "current_sharing", {"vref": 15, "ratio": [2, 1, 1]})`，或 `add_control_loop(candidate_id, "pfc_inverter3", {"vbus": 65, "vll": 32, "output_frequency": 60})`，或超级电容 `add_control_loop(candidate_id, "storage_bus", {"vbus": 11.85, "vstorage_max": 14.9, "charge_current": 1.0, "input_current_max": 3.0})`，再 `simulate_candidate`。`input_current_max` 填题目的上限（如“输入电流 1 ms 滑动平均不超过 3.00 A”就填 3.0）：限流环按 `input_current_max − input_current_margin`（默认上限的 5%，即 2.85 A）调节，给定直接取 `i_L + (I_in,set − 输入电流)/k`，输入电流默认和 `i_L` 一样直接采样，环路和电流内环一样快（10 kHz、61°），负载阶跃时只冲出几十微秒；填了 `input_filter` 时滤波计入环路，增益相应降低（10 µs 时约 4.2 kHz、42°，是这种结构能到的最大裕度）；仿真后按题目的 1 ms 滑动平均核对，仍超就加大 `input_current_margin`，不要把上限改大。限幅默认按图里画的负载算：题目最大负载比图中大时，并联题给 `current_max`、超级电容给 `discharge_current` 和 `vstorage_min`（储能低于它停止放电）、单相转三相给 `power` 和 `vac_min`（题目输入下限）。生成时这些依据写进表的 `load_rating`，之后每次 `simulate_candidate`／`run_design_cases` 都先拿这次的负载核对，带不动就在结果的 `load_rating` 里点名要重给的参数。选器件时把题目里更难的工况（过流动作前、最低输入、储能最低时削峰）写进 `choose_parts` 的 `worst_cases`，开关额定和电感饱和按其中最大的核。不要把整套控制写进一个 C 代码方块：它在论文图上只能画成一个方框，`compose_closed_loop_figure` 会在 `evidence.black_box` 里提示。自己搭的控制框图坐标排不开时，连线写对端口后调用 `arrange_control` 自动排布。单相转三相的开关模型 300 ms 约 2.5 分钟；先用 `"model": "average"` 看稳态（约 6 秒）。开关模型现在会多算 PFC 的开关沿损耗，效率另按器件手册估算。

6a、对带仿真设置的电路候选调用 `stress_table(candidate_id, window="last:8", factors={"k_sat":1.4})`。后两项可省略。一次 ngspice 瞬态产生 `stress_table.rows`、`windows` 和 `source_steps`。各指标的 `steady` 和 `full` 对应末尾完整周期与全程，缺测时值为 null 并附原因。结果附降额系数、额定下限和 JSON、CSV、Markdown 文件。`source_steps` 另给出电源阶跃后电感峰值及其相对稳态的增量。

6b、可再传 `power_file="power-data.json"`。索引相对于电路，器件文件相对于索引，两者均须位于这个 MCP 服务的工作目录内。`losses.rows` 按器件给出 `window_s`、导通／开关／器件内总损耗及热阻估温 `tj_c`。给定 `tj` 时只计算损耗。无数据的元件返回 `reason`，原应力和额定下限照常返回。

6c、`design_magnetics(candidate_id, window="last:8", material="N87", options={"dt_max":40})` 用一次仿真的波形设计每个电感和变压器。`magnetics.parts[*].recommended` 是通过饱和、窗口和温升检查的最小 ETD 磁芯方案，含匝数、气隙 `gap_mm`／垫片 `spacer_mm`、各绕组线径股数层数、峰值磁密、磁损、铜损和温升；`candidates` 列出每个磁芯的结果或不通过原因。电感的 `series_resistance_ohm` 可写回该电感的 `series_resistance` 再仿真复核。材料可选 N87、N97、3C90、3C95、PC40。`magnetics.window` 给出损耗窗口：有工频正弦源时为最后一个完整工频周期（`line_hz`），逆变器的正弦参考在控制表里时请在 `options` 里填 `line_hz`。`options` 还可填：`saturation`（`full` 默认按全程峰值；`limit` 加 `current_limit_a` 按限流保护点；`steady` 按稳态峰值，后两种要求实物有软启动或逐周期限流；反激变压器按原边限流点核对，正激、LLC、桥式变压器的磁通由伏秒决定，限流点不参与，`saturation_basis` 会写明）、`wire`（`round`／`litz`／`auto`）、`arrangement`（变压器 `sequential`／`interleaved`）、`creepage_mm`（安规挡墙宽度合计，按标准查表填）、`core_family`（`etd`／`pq`／`e`／`ferrite` 三种铁氧体都试／`powder` 粉芯磁环／`all`）、`powder_material`、`powder_floor`。粉芯方案另给 `l_zero_bias_h`、`l_at_steady_h`、`l_at_check_h`（电感量随电流下降）。变压器另给 `leakage_h`（各副边单独导通时折算到原边的估算漏感）和 `alternative`（换一种绕法的铜损与漏感）。输出还有绕制工艺单 `winding_sheet.md` 和截面图 `section_*.svg`，可直接给绕样品的人。

6e、选器件和带损耗效率：控制器调好后，在开关模型、最重工况（满载、使开关应力最大的输入电压）调用 `choose_parts(candidate_id)`。工具仿真一次，按应力表给每个 N 沟道 MOSFET 从内置器件库（BSC010N04LS 40 V、CSD18540Q5B 60 V、BSC070N10LS5 100 V、CSD19536KCS 100 V，手册快照，数字注明页码）里挑耐压、电流够且估算损耗最小的型号；实测峰值或降额后的峰值要求超过手册脉冲电流 IDM 的型号一律拒绝（例外：电路填了数值稳定电容 `node_capacitance` 时，工具同时记下开关和电阻各端节点上数值电容的电流，把经电阻和导通开关连到开关一端的节点归成一组，逐点核对其他支路可提供的电流，只扣能归到该开关的数值电容电流。分组触及未测支路时保留原峰值或采用有完整测量的较小分组；超过 IDM 的只是这部分、扣掉后在 IDM 以内的，型号不拒绝也不算通过，`peak_check.status` 记“待核”，`pending` 写明原始峰值、该峰值在实际来源工况中的时刻和怎么核：去掉或减小数值电容、改填手册 Coss 后重跑，或由人核对那一时刻的波形；扣掉后仍超过的照样拒绝），自动挑和指定型号同样适用，没超过时结果里的 `peak_check` 只给数字并注明脉宽、占空比、温度和 SOA 仍要另行核对，不作“安全”结论（同一桥臂上下管同型号，没有两只管都够的型号时两只都不选，`reason` 写明是桥臂的原因；`parts={"S1": "CSD18540Q5B"}` 可指定，`"*"` 表示全部，不够的会被拒绝；没装损耗库 powerdesignkit 时不自动选也不收指定，见上面源码安装一节）；每个电感按 `design_magnetics` 选最小 ETD 方案。返回新候选：开关的导通电阻换成结温 `tj_c`（默认 100 °C）下手册最大值，电感填上设计的串联电阻；`parts.power_file` 里有器件、驱动条件、辅助用电（UCC27211 驱动、MSPM0G3507 控制器、控制器读取的每个电流测点一套 INA240 + 5 mΩ 采样电阻、分压、LDO、LMR38010 辅助降压，逐项附手册依据）和电感设计；另为每个开关和体二极管生成 PLECS 热描述 XML。之后 `efficiency_estimate(新候选, power_file=parts.power_file, input, output, window)` 不用再填 `losses`：辅助用电、采样电阻 R·I²、电感磁芯损耗（按窗口内电流用 iGSE 计算）自动计入，`complete` 为真即四-4 要求的损耗齐全。`export_simulation_model(target="plecs")` 不填 `plecs_thermal` 时自动用这些 XML，`plecs_run.efficiency` 不填 `losses` 时自动计入固定辅助用电，并分别从 PLECS 原步和半步 CSV 的同一效率窗计算采样电阻 R·I² 和磁芯 iGSE 损耗。`record_window` 在 `efficiency.window` 两端各多留至少一个开关周期，以测到跨越窗界的完整磁通摆幅。积分只计入窗内能量。每档 `extra_losses` 都列出测量通道、瓦数、焦耳数和窗界，缺少电流或完整周期的项目列在 `efficiency_pending` 和 `missing`。改了电感量或开关频率后重新调用。二极管（`D`）按应力表的反向电压和平均正向电流，从库里的肖特基二极管（MBRS340T3G 40 V 3 A、MBRS540T3G 40 V 5 A、SBRB1045T4G 45 V 10 A，手册快照注明页码）挑估算损耗最小的；导通损耗按手册 25 °C 正向压降最大值 × 平均电流作上界，只用测试电流不低于工作电流峰值的那一项；工作电流峰值超过手册所有测试电流时不给损耗，选器件列为缺数据、效率报告不完整；平均正向电流额定值带手册的引脚温度条件，写进结果和结温提示，实装散热要保证；肖特基不计反向恢复；这次仿真里没有正向电流的二极管（如储能放电时的输入二极管）损耗记 0 W。`parts` 给二极管指定的必须是库里的二极管，`"*"` 只代表开关。IGBT 暂不在库里，会在 `missing` 里列出。放电、削峰这类按平均模型跑的长工况，效率在 `efficiency_estimate` 里加 `at_s`（这个工况里取点的时刻列表，`close_out` 给出）：工具把这个工况按平均模型自己跑一遍，在各点前存下整个电路的状态（控制器的锁存和积分一起），每点把平均桥臂换回开关，从这个状态接着跑 20 ms 加 110 个开关周期，按时间读最后 101 个载波周期，窗里至少 100 个完整开关周期（`window` 默认 `last:100`；某个开关的最后 100 个边沿可能挤在不到 100 个周期里，所以不按边沿数取），再以半步长跑一遍作对照；平均段和存态留在工作区，同一工况再取点时接着用。不要另搭一张给电容、电感写初值的工作点表：控制器会从零开始，隔离、使能这类锁存不动作。

6e 补充：数值容差放得较松时（如 `transient.gear_reltol` 3m），求解器偶尔在占空比跳变处接受没收敛的二极管状态，读出的二极管电流远超它在端电压下能流过的电流（12-05 读到 135 万安）；开关按器件模型映射、带串联电流表时，这几个采样点的二极管电流按电流表读数减去沟道和其他并联支路（输出电容、吸收、米勒）的电流取值，`numeric_repairs` 列出器件、点数、时刻和原读数；没有电流表、缺哪一路电流或减出来的值也不合理时，原样保留，这个器件在碰到这段采样的读数窗口里电流、应力和损耗记“未确认”：应力表不给数并写原因，选器件把额定值记为没核对（最坏工况里的也算），效率估算不计它的损耗、报告不完整。出现这些提示时把 `gear_reltol` 或 `reltol` 收紧到 1m 再跑；开关模型现在最松就按 1m 运行（CHANGELOG 162），这类提示多出现在平均模型或 1m 下仍不收敛的电路。

6d、`bench_test_steps(path="题目.spec.json", candidate_id=..., reports=["spec_run", "out/stress", "out/magnetics"])` 按指标表生成样机台架测试步骤，不跑仿真。返回 `plan.instruments`（每台仪器本题需要的量程）、`plan.safety`（ES1 可致电击电压、储能 ½CV² 与危险能量、隔离与探头要求）、`plan.sessions`（上电前检查、首次上电，然后每个工况一项：接线与设置、测量通道、按时刻的操作、示波器时基与采样间隔、逐项指标的读法与合格判据；有应力表时另加实测峰值与额定值核对）和 `plan.records`（记录表行）。`candidate_id` 用电路候选把测点落到具体器件和仿真通道上；`reports` 是工作目录里 `run_design_cases`、`stress_table`、`design_magnetics` 的输出文件夹或 JSON，填了就会附仿真预期值、探头量程和上电前要实测的电感量。另写出 Markdown、CSV、JSON 文件。

7、例如调用 `revise_paper_stage(request="把 IDC 换成PSFB 移相全桥，其他沿用原排版")`。工作区可包含一份电路及其控制文件。多份电路时用 `path` 指定源工程。返回值中的 `replacement` 记录端口核对、解除的旧门极和探针，`selection` 记录原版式或自动选定的相、子模块串和共用隔离级，`exports[0].print_checks` 给出首份成图的检查结果。更换到二极管整流 PSFB 后，应按新变换级配置驱动，再进行时域仿真。

8、对共用直流输入、输出和回线的两相功率级，可以说“画一张结构图，看清两相怎样接到同一个输入和输出”，或“画一张原理图，解释交错对电流纹波的影响”。分别调用 `publish_paper_figure(intent="structure")` 或 `publish_paper_figure(intent="principle")`。结构图用真实引脚识别两个相节点，遇到跨线或回折时可重排候选。原理图优先叠放工程中与两只电感对应的安培通道（列名为 `i_<器件ID>_A`），否则使用工程已定义的两相各自导通模态。结果的 `presentation.current_ripple` 给出所用电流方向、采样窗口和母线电流的峰峰值。随工程附带的理想解析波形会在图注中标明来源。需要沿用既有位置时选择 `compose_paper_view(intent="overview", candidate_id=...)`。

8a、用户点名输入或输出电流纹波时，在原理图调用中传入 `ripple_rail="input"` 或 `"output"`。带仿真探针的工程按探针实际绑定的器件识别通道。若两相电感电流不能给出指定侧的汇流，工具会提示补充该侧的记录。

9、从题目要求起步时，先调用 `design_spec_guide`，再把题目读成指标表，`confirmed` 写 `false`，用 `check_design_spec` 校验到没有问题。把读出的输入、输出、工况和指标列给用户核对，用户确认后才把 `confirmed` 改为 `true`，再用 `save_design_spec` 保存。可以对助手说：“这是赛题截图，先读成设计指标表给我核对，不要直接开始设计。”字段说明见 [设计指标表](../examples/design_spec/README.md)。电路画好并配好仿真参数后，在电路里写 `bench`（输入源、负载、测量通道），可先用 `size_components` 按指标算出电感、电容、开关频率写进去，`tune_controller` 整定控制器，再用 `run_design_cases` 按指标表批量仿真并逐项判定。仿真通过后可调用 `stress_table`、`design_magnetics` 给出器件与磁件方案，再用 `bench_test_steps` 生成样机的台架测试步骤和记录表。

### 接线基准：重画后仍按确认过的接线核对

1、坐标表只管一张图。把图重画一遍，再按图更新一次网表，原有的检查都能通过，接到另一路输出上的负载也查不出来。接线基准把用户确认过的接线另存一份，内容是器件、模块实例、每个器件的端点、极性，以及哪些端点连在一起，不含参数和坐标。文件在图纸所在文件夹的 `connection-baseline/<名字>.json`。保存、重画、导出、按图更新网表和清理输出都不改它。

2、电路类结果都带 `connections`，包括 `read_document`、`create_candidate`、`edit_candidate`、`inspect_candidate`、`validate_candidate`、`save_candidate` 和 `render_candidate`。其中 `status` 有四种。

a. `未核对`：这张图没有用户确认过的基准，只做过画法校验。没有建过基准的旧工程都属于这一种，交付时照实说明。

b. `一致`：接线与基准的当前版本相同。标注改名、端口标记增减，以及电阻、电感、电容的等效端子互换，都记在 `notes` 里。若基准或当前图中有接地端、电压测点、电流测点或非零初值固定了该器件的参考方向，两端对调会判为不一致。零初值可写成 0 或 0u，均不单独固定方向。图上的电流方向跟着器件端点顺序走时也一样：器件自带电流箭头（`opts.current`，从第一个端点画向第二个端点），或者它给某个模态回路定方向（回路的各条支路都并在同两个网络之间时，方向取自第一条支路第一只器件的端点顺序，两只器件并联最常见；模态自己写了 `arrows` 的不算）。回路里的器件名按模态求解的同一套规则读，前后带空格、`A | B` 这样的并联写法都认。这样的器件两端对调后接法等效，但图上的电流箭头反了，判为不一致，差异里写明是它带的箭头还是第几个模态第几条回路的参考方向。确实要调转电流方向时：器件自带的箭头靠对调器件两端来调转，然后按第 5 条取确认页、由用户确认成新一版；模态回路的方向直接把两条支路换个书写顺序（`["RL", "Co"]` 改成 `["Co", "RL"]`），这是明写的方向，不算接线变化。当前图上只有两只器件单独并在一对网络之间、其中一只两端对调时，接线上两种说法都通（只看当前图，基准里这对网络上原来还接着别的端点也算）：两张图都给这对网络起了同样的名字时，按名字认出是哪一只（电源反接不会被说成负载电阻对调）；没有这样的名字（`update_netlist` 按图重建网表后原来的名字不保留），而两只里有一只对调了就算不同（电源、二极管等有极性的器件，或带方向的电阻、电感、电容）时，差异写“只凭接线分不出是哪一只”（`kind` 为 `turned-unclear`，`devices` 是这两只），并写明两只各自对调意味着什么，请对着图核对；两只都是不带方向的电阻、电感、电容时仍只是备注。
   在内置出图助手的自由模式中，只有电气标号的图若把二端器件的 a、b 原地对调，标号会留在原来的导线上。若同时重画导线，程序会先核对实际接线。翻转器件后若交叉重接使原来的端子仍然相连，网络名保持原样。采用后应对照已确认的基准复核，旧图中已经互换的标号需要人工检查。

c. `不一致`：`differences` 逐个器件写出哪一端原来接哪里、现在接哪里，另有接反的器件、标注对调的器件、连到一起或断开的网络、多出或少掉的器件。两只同类器件互换了位置、此外接线没有别的变化时，只写一条“X 和 Y 换了位置”（`kind` 为 `exchanged`，`devices` 是这两只）。同一种接法有时能说成另一对器件换位，或者一只器件接反（中心抽头整流里对调两只二极管，等于副边接反），这时在后面写“说成……是同一种接法”，`same_as` 列出那几对。

d. `无法核对`：这张图的连接解析不出来，或者基准文件读不出来、确认之后被改动过。

3、`不一致` 的图不出图。`render_candidate`、`preview_paper_figures`、`publish_paper_figure` 返回“未出图”和差异清单。画错了就把接线改回去。只想先给用户看草图时，`render_candidate` 加 `unconfirmed_wiring=true`，结果的 `connections` 仍写着不一致，转述时要说明接线未经确认。`save_candidate` 照常另存，结果里带着同样的状态。

4、第一次建立基准，先调用 `connection_baseline(candidate_id, action="propose")`。它返回给用户看的一页 `page` 和这一页的编号 `proposal_id`，不写文件。`page` 列出每个网络连着的端点。把这一页原样给用户看，然后停下等回复。用户回复“确认”“同意本版”或“可以”时，调用 `action="confirm"`，`proposal_id` 填那一页的编号，`owner_words` 填用户回复的原话。要留备注，请用户写成“确认。备注：……”；确认后面还有别的话（“确认，但 D1 反了”）不保存，先问清楚。用户提出修改不算确认，照改之后重新取页。无人模式不能确认。

5、确实要改线时步骤相同。这次 `propose` 只列出与当前版本的差异，用户确认后存成新一版，旧版留在文件里。`action="history"` 列出各版的确认时间、用户原话和改动。`action="check"` 给出全部差异，其他结果里的 `connections` 最多列 12 处。

6、一张图按下面的顺序找自己的基准。先看调用时写的 `design`，再看它的文件名绑定的基准（确认时用的那个文件），最后找同一文件夹或工作目录里器件编号和类型完全相同的基准。只是相似的图不拿来比，`connections.text` 会说明有哪份基准、差在哪些器件，可以用 `design` 指名核对。

7、器件按编号认，模块实例里的器件写作 `实例/器件`。重画时请保留编号。端点写作 `器件.引脚`。二极管 `a` 为阳极、`b` 为阴极，电压源 `b` 为正，电流源由 `a` 流向 `b`，开关管为 `d`、`s`（或 `c`、`e`），变压器各绕组的第一个端点是同名端。有极性的器件两端对调时报“接反了”。引脚顺序表达不了的三种设置另记为极性：变压器的同名端画法，二极管或电源的符号反着画（`invert`），开关管不带反并联二极管（`diode: false`）。这三种改了也算不同。

8、例如三路 SEPIC 的 A、B、C 三路分别带负载 RA、RB、RC，接线已经用户确认。之后把 RB、RC 对调，丢掉旧图重新出图。这份工程自身的校验全部通过，`connections.text` 写的是：

```text
接线与用户确认过的接线基准「sepic」第 1 版不一致，共 1 处：
1、RB 和 RC 换了位置：RB 的 a 端原来接 B/Co.a、B/D.b、B/PinOP.p，现在接 C/Co.a、C/D.b、C/PinOP.p；RC 的 a 端原来接 C/Co.a、C/D.b、C/PinOP.p，现在接 B/Co.a、B/D.b、B/PinOP.p。
```

9、这项核对目前接在 MCP 和内置 Agent 的出图上。编辑器界面和命令行的 `check`、`render` 还不显示核对状态，也没有确认入口。

### 论文图上挪器件：位移记在论文图上，按印刷毫米

1、层叠图、相系统图、桥臂图这些论文子图每次出图都从工程重新投影。在工程里改器件坐标或 `modules.parts` 的 `offset`，这张图不会变；在模块定义里改标注偏移，后面几层会整体重排。要挪这张图上的器件、标注或文字，用 `quick_edit` 加 `view`。位移记在这张论文图自己的 `placement` 里，器件、导线、模块、网表和接线基准都不动。

2、先调用 `figure_objects(candidate_id, view="paper-layers")`。`view` 是组合图的名字；一张组合图里有几幅这类子图时再加 `panel`（第几幅，从 1 起，或它的图题）。返回：

a. `objects`：可挪的器件，含 `id`、印刷位置 `at_mm`、已有位移 `moved_mm`。

b. `labels`：可单独挪的标注，名字是 `label:器件名`，例如 `label:A/Cs`，附标注文字。

c. `texts`：图上的独立文字，名字是 `text:序号`（从 0 起），附文字内容和印刷位置。

d. `page_scale` 和 `page_scale_source`：整页印刷比例及其来源。`排版实测` 表示程序把这一页不带位移排了一次，读的是排版实际用的比例；`估算` 表示本机排不了版（例如没装 LaTeX），用的是排版前的估算，几幅子图拼成的页面上估算会差百分之几到一成。

e. `lock`：锁定状态（`未锁定`、`有效`、`已变`、`解除`）；锁定了画幅时 `frame_locked` 为真。

3、再调用 `quick_edit(candidate_id, commands, view="paper-layers")`。这时只认四条命令：

a. `{"op":"move","target":"RC","by_mm":[3,0]}`，或用 `targets` 一次点几个作为一组。`by_mm` 是 `[右移, 上移]` 的印刷毫米，累加在已有位移上。`target` 可以是器件、`label:器件名`（只挪标注）或 `text:序号`（只挪那处文字）。

b. `{"op":"reset"}` 撤销全部位移，`{"op":"reset","target":"RC"}` 只撤销一个。

c. `{"op":"lock"}` 按现在的自动排版锁定整张子图，`{"op":"lock","targets":["A/L1","A/Q"]}` 只盯这几个对象。加 `"frame": true` 连子图外框一起锁住。

d. `{"op":"unlock"}` 解除锁定。

4、挪器件时只有点到的器件动。沿位移方向的引线伸长或缩短；端点接在同方向的导线上就沿导线滑动；其余情况从原接点补一小段线。器件夹在两个固定接点之间又要沿自身方向挪时，前面的接点不动，符号在两端之间滑动，器件相应变短。返回的 `placement` 写明伸缩了几根线、补了几段线。

5、一组器件。位移相同、又彼此直接相连（共用接点，或中间只隔着别的对象不碰的导线）的几个器件按一个整体平移：它们之间的接点和导线跟着走，只调整这个整体对外的引线，`placement.moved_together` 是这样一起走的器件数。分一条命令还是几条命令给出，结果相同。位移不同、或者中间那段线上还接着别的对象时，各走各的。

6、挪标注和文字。`label:器件名` 只挪标注，符号和导线不动；毫米数从标注现在印出来的位置算起，要 2 mm 就印 2 mm。这件事不要用 `opts.label_offset` 做：带偏移的标注换了一种定位方式，头一次偏移会多跳出一截（三路 SEPIC 上写 0.2，按整页比例应是 2.3 mm，实印 3.05 mm），写在模块定义里还会让后面几层重排。器件和它的标注都有位移时，标注印出来的是两者之和。变压器的标注和变比、分行的标注暂不能单独挪。

7、下面几种情况整批不生效，原候选不变，错误里写明原因：引线不够长；挪过去会压到别的器件、导线、标注，或者让底色块的边穿过符号或标注；标注压到它自己的符号上；任何端点换了所连的一组；符号、标注或文字从一层的底色挪到另一层上；已锁定的图上位移会让整页缩放；锁定了画幅的图上位移会改变子图外框。

8、锁定。第一次位移会自动锁定整张子图：记下此时自动排版把每个对象放在哪里，标注记的是它在器件哪一侧、偏移多少（不记文字内容，所以只改名不算排版变化）。之后工程有改动，只要自动排版没有把锁定的对象放到别处，照常出图，位移还在。排版变了，`render_candidate` 不出图，说明哪些器件、底色块、文字、标注的位置和锁定时不同；`figure_objects` 的 `lock` 为 `已变`。这时要么撤销那次工程改动，要么发 `{"op":"lock"}` 按新排版重新锁定（原位移保留，请重新看图）。解除锁定后整页可以随位移缩放，工程改动后按新的自动排版出图。

9、锁定画幅。普通锁定下，挪最靠边的器件或把标注推到外框以外，子图会变大，页面随之变宽，或者这幅子图在它那一行里重新居中。`{"op":"lock","frame":true}` 再加一条：位移不得改变这幅子图的外框，页面大小因此不变，页面上别的内容一律不动。两种锁定都不允许用整页缩放来抵消位移。整页比例由排版时量到的版面大小决定的页面（几幅子图拼在带底色的卡片上、高度顶到页面上限），或者位移改了子图外框时，`quick_edit` 会当场把这一页排一次：排出来的比例和不带位移时不同，位移不生效，并写明从多少变成多少。导出时再核一次，比例变了不出图。本机排不了版时只按估算拦。页面上已经有位移时再发 `lock`，如果那些位移已经让这幅子图的比例或外框变了，锁定会被拒绝，原因里写明是哪一幅子图的哪些位移；先撤销或改小它们再锁定。

10、`render_candidate(candidate_id, formats, composition_id="paper-layers")` 的结果里有 `placement`，其中 `printed_mm` 是按最终排版比例折算的实际印刷位移。这个毫米数是被挪对象相对同一幅子图里其余对象的位移。导出 PDF 或 SVG 时，程序把同一页不带位移再排一次，逐字符比较两页的 PDF，结果在 `placement_check` 里：

a. `status`：`一致`，要挪的字符按要求的毫米数挪了，其余字符没动；`一致，其余内容整体挪动`，子图外框变了，图题等随版面重新居中，`carried_along` 写明各挪了多少；`未能逐个核对`，没锁定的图整页缩放了，字符逐个对不上，位移按排版比例换算；`未能实测`，PDF 里读不出字符位置。后两种照常出图，`note` 末尾写明“图已照常导出，但这次的位移没有逐个核对过”，转述结果时要把这句话带上。

b. `moves`：每个要求的位移 `asked_mm`、量到的 `measured_mm`、最大偏差 `error_mm` 和对上的字符数 `characters`。另有 `max_error_mm`、带位移和不带位移两页的尺寸 `page_mm`、`page_was_mm`。

c. 比较不一致时不出图，错误里写明原因：偏差超过 0.05 mm，有字符去了没要求的地方，或者标注、文字的位移在页面上没有体现。只出 PNG 预览时不做这项比较。

11、例如三路 SEPIC 的论文图上把负载 RC 右移 3 mm：导出的 PDF 里 RC 的标注右移 3.000 mm，其余标注不动；图宽了 3 mm，居中的图题随之右移 1.5 mm。把 Cs 的标注改名为 C_x 再上移 2 mm（`{"op":"move","target":"label:A/Cs","by_mm":[0,2]}`）：PDF 里 C、x 两个字符上移 2.000 mm，其余 38 个字符不动，页面仍是 163.198 × 88.537 mm。保存、在新会话里重开再出图，结果相同。

12、目前的范围：可挪器件、器件的标注和独立文字；底色块和分组框跟着成员定位，不能单独挪；变压器等多端器件沿绕组方向挪不了；普通电路子图和控制框图不用这个字段，仍用原来的快改命令改源图。编辑器界面还没有在论文图上拖动的入口；编辑器自己的导出按估算的整页比例折算位移，也不做逐字符比较，要核对毫米数请走 `render_candidate`。

### 交图前自查控制图的走线

1、控制图交出去之前，由画图的模型自己看一遍走线，把影响美观的线改掉。单独交的控制图、总览图、闭环图和论文初稿里的控制图都要看。改好的图是另外一份结果，工程只读，不会写回去。

2、第一次调用 `polish_control_figure(candidate_id, name)`，不写 `changes`。程序先把自己能理直的线理直，然后返回：

   a. 一张图，边上有坐标刻度，可疑的地方用红圈圈出，编号写在旁边。
   b. `look_at`：每个编号是哪条线、为什么可疑，例如“绕过终点再折回来”“拐出一个小台阶”“绕了远路”。这只是程序的怀疑，以看到的图为准，没列出来的也可以改。
   c. `canvas`：全部方块和线的坐标。`how`：改法的说明。

3、看图以后再调用，把要改的写进 `changes`：

   a. `blocks` 挪方块：`{"isel": [6.2, 4]}`，或 `{"isel": {"by": [0.6, 0], "flip": true}}`。`flip` 上下翻转，`faces` 换接线边，`label` 换说明文字的位置。
   b. `via` 改线：键是线的终点，值是拐弯的点，例如 `{"e1.s": [[2, -1.3]]}`。`[]` 是直着连，`null` 交给程序走。
   c. `labels` 挪线上的名称：`{"gc.w": {"at": 0.4, "pos": "below"}}`。
   d. 坐标可以写数字，也可以写要对齐的东西，例如 `"isel"`、`"cmp.w+0.42"`、`"isel-1.2"`；不改的那一轴写 `null`。

4、一次改一两处，看新图再改下一处，通常两三轮。每次都接着最新的一份往下改；`start="project"` 从工程原来的走线重新开始，写某一份的 `receipt` 就从那一份开始。

5、下面几种改动不采用，`adopted` 为 `false`，`why` 写明原因，附上试出来的图，什么都不写入：

   a. 线穿过方块、离方块不到 2 mm、和别的线重合。
   b. 整张图的总分比原来差。总分是拐弯数，加上每处交叉或绕远算 3 个拐弯，每处挨得太近算 5 个拐弯。总分相同时，线长了 5% 以上也不采用。
   c. 图变宽，整张要缩小 3% 以上。

   按总分比较，所以单独某一样可以变多，例如少一处交叉、多两个拐弯会采用。这时返回的 `traded` 写明哪一样变多了，看图以后不满意就从上一份重新改。程序自己理直的时候更严：交叉、绕远、挨得太近和拐弯哪一样都不能变多。

6、每份结果都和工程逐条核对：每条线接在哪两个端口、方块的文字、符号、参数、名称都一样才存。结果在 `agent-output/control-lines/<name>/`，有 PDF、SVG、PNG、改过走线的控制图和一份 `receipt.json`，里面记着每一轮改了什么、改前改后的折弯数和交叉数。

7、交图时用哪一份：

   a. `compose_overview_figure`、`compose_closed_loop_figure`、`compose_paper_draft` 和 `draw_in_style` 的整图（没有写 `arrangement` 时）自动用这个工程文件最新的、还能读出来的一份。前三个工具可以用 `control_lines` 指定某一份的 `receipt`，写 `project` 则用工程原来的走线。给别的工程文件做的结果不会自动使用，控制图内容相同也一样；另存过工程以后要接着用原来那份，就用 `control_lines` 指定。指定的那份读不出来会直接报错。
   b. 结果里的 `control_lines` 写明用了哪一份。还没有看过走线的图，这里列出可疑的线。
   c. 组合图里只记这份结果的路径（子图的 `lines`），工程里的控制图不变。

8、控制图的内容改过以后，旧的那份就过期：方块、文字、符号、参数、函数、连线有任何一处不同都算，只改颜色和位置不算。位置有含义时也算内容：开关闭合的是哪个触点（没有写 `on` 时是 `throws` 的第一个）、分区框里框住哪些方块、独立文字挨着哪个方块或哪条线。过期的图不会自动使用，指定它会被拒绝，已经保存的组合图导出时也会拒绝，并写明是哪里改了。对新的控制图再调一次 `polish_control_figure` 即可。

9、适用范围：信号框图。算法流程图不改；控制器放在单独文件里时，先用 `read_document` 读那张控制图再调用；只改画法，要改接线、文字或参数请改控制图本身。编辑器里还没有入口。

### 用原题核对参考表和波形

有周期要求的工况在 `cycle` 中填写 `event=load` 或 `input_voltage` 时，默认从测量通道进入第一个规定相位的起变沿开始计时，到规定的最后一个周期结束。`window=all` 和 `full` 都使用这个范围。首个滑动平均使用起变沿之前的完整真实记录。若指标写了 `start`、`end`、`entry` 或 `while`，以这些显式条件为准。仅有 `cycle` 时继续核实周期数，普通工况沿用既有取样窗。

在默认事件周期窗口下，`run_design_cases` 在预览、提交后台任务或开始求解前先核对选中的全部工况。首个指定切换前后值相同会被指出。例如初始负载已为 2 A，0.5 s 又设为 2 A，这一步没有起变沿。若提示完整周期 `9/10`，请按题面检查初始状态、事件顺序、各段时长和末段是否完整。预检通过后仍须用实际测量通道核实周期。

1、在每个指标里填一次量、限值和读法。可在同一行用 `text` 保留题目原句。查看持续限值时填 `window: "full"`，从启动第一点开始检查。电流上限默认看瞬时幅值，需要滑动平均时才填 `average`，单位为实际秒。

2、例如使能后至温度升至 60 °C 期间，输出应保持 24 ± 0.5 V。指标可以写成：

```json
{"id":"rail","condition":"rated","quantity":"output_voltage","target":24,"tolerance":0.5,
 "text":"使能后至测温点升至 60 °C 期间，输出始终保持 24 ± 0.5 V。",
 "start":{"signal":"enabled","edge":"rising","level":1},
 "end":{"signal":"temperature","edge":"rising","level":60}}
```

3、`entry` 核实入口实测值，`while` 要求状态持续成立。`statistic` 可选 `samples/mean/rms/peak`。保持时间从断开输入计时，题目允许切换恢复时在指标中填 `recovery`；恢复后第一次越界即停止计时。连续循环要求在工况中填一次 `cycle`，本工况的各项指标共用实测周期数。

4、用 `run_design_cases` 查看各指标的 `coverage`、原始时间 `witness_s` 和模型。适用区间内已观察到的逐点越限显示为 `fail`，缺少指定触发、周期或模型时显示为 `open`。原句也可以外置在按指标 ID 索引的字符串表中，通过 `--requirements` 或 MCP 同名参数传入；以前保存的结构化条款仍可读取。

4a、储能端电流（`storage_current`）是充电电流上限，按流入电容组为正、取最大正值判；电容组向外放电的负值不计入（接入瞬间电容组向端口电容放一下电，不是充电过流）。输入电流仍按最大绝对值判。
   a. 工具用电容组自己的端电压核对电流通道的正方向：电流为正时电容组电压应当上升。每行的 `direction` 写结果。
   b. `confirmed`：方向对，`basis` 写“最大正值（流入储能组为正）”。负方向更大时，`note` 写出负方向最大值和时刻，`signed` 给两个方向的最大值。
   c. `reversed`：通道接反了（电容组电压上升时通道读负值）。这一行没有读数、不判，`status` 为 `open`，`signed` 仍给通道里两个方向的最大值。在 `bench.probes.storage_current` 的通道名前加 `-`（已有的去掉）后重跑。
   d. `unknown`：核对不了，按最大绝对值判，和以前一样。原因有三种：没有 `storage_voltage` 测点或 `bench.storage`；这段记录里电容组几乎没有充放电；`storage_voltage` 不是接在 `bench.storage` 那只电容自己的两端（例如接在热插开关靠变换器的一侧，开关合上时电压跳变）。把测点接到电容两端即可。
   e. 没有电流通道、由电容电压算出来的充电电流（C·dv/dt）本来就是流入为正，直接按最大正值判。

5、三相电阻可填 `"load":["Ra","Rb","Rc"]`。在 `bench.probes` 中按 AB、BC、CA 顺序填写三个线电压通道，按 A、B、C 顺序填写三个线电流通道。星形负载按线电压除以 √3 倍线电流设置每相电阻，三角形每支路为该值的三倍。工具在同一组实测整基波周期内对每一路作时间加权 RMS 积分，取最接近或超过界限的一路。窗口至少 100 ms。显式的瞬时值、峰值或均值条款按其指定统计量读数。

6、复读已有波形可调用 `measure_waveform(path="case1/waveforms.csv", signals=["ia","ib","ic"], statistic="rms", window=[0.45,0.65], frequency_hz=60, cycle_signal="uab", expected_channels=3, minimum=1.95, maximum=2.05)`。图中上下限对应整窗 RMS，橙点标在最差通道的读数上。窗口实际起止、各通道的平方积分和时长见返回值。

7、纹波使用 `statistic="ripple_vpp"`，电压通道单位为 V。从原始记录起点连续运行 10 Hz 一阶高通和 20 MHz 一阶低通，取指定 10 ms 窗内的最小值与最大值之差。保留窗前波形。若已核实稳态起点和该记录段的仿真最大步长，可传入 `steady_since_s` 和 `recorded_max_step_s`。工具逐间隔检查 10 ns 上限，并核对稳态后等待 5 s 的依据。读数附两处极值的时刻、伏数和图，缺少这些测量条件时返回 `open`。

7b、题目写明测量带宽、或者要直流耦合的峰峰值时：
   a. `bandwidth_hz`：任意通道先过一阶低通再读，单位 Hz。相邻记录点之间按直线变化求精确解，不受记录间隔是否均匀影响。可用于 `min`、`max`、`abs_peak`、`samples`、`mean`、`rms` 和 `peak_to_peak`。步长减半的记录按同一带宽读。取样窗里记录点间隔超过 0.2 ÷ 带宽（20 MHz 是 10 ns）时，峰值类读数两个方向都不评余量：`not_judged` 写明原因和要用的 `fine_step`，照它重跑再读。
   b. `statistic="peak_to_peak"`：窗内最高减最低，不去直流、不加高通，电压电流都能读。标准示波器口径（10 Hz～20 MHz）的输出纹波仍用 `ripple_vpp`，它不接受 `bandwidth_hz`。
   c. 取样窗前要有 10 个时间常数的记录（从仿真起点开始的记录除外），不够时返回未判定。`bandwidth.start` 写明低通从哪一点的值起算、到取样窗起点还剩多少影响；从 0 s 起跑的记录按第一个采样点起算，等于假定仿真开始前信号一直停在这个值。记录点间隔比带宽的时间常数还大时，`bandwidth.note` 会写明读数受记录间隔限制。
   d. 列进结果页时，加了 `bandwidth_hz` 的读数只作补充，不计入该工况，也不顶替主表读数。批量表对写了 `bench.output_bandwidth_hz` 的输出电压按记录的瞬时值判，不取开关周期平均，也不加低通（验收说明第四节 2c vii），同一项不能混用两种读法。低通后的值带着取样窗以前的历史，窗内的最高、最低值可能比原始采样大，也可能比它小：母线刚从过冲回落时开始取样，原始采样已在限值内，低通后仍可能超限。所以两种读数不能互相推断。开关周期平均同样含窗前最多一个周期。主表和附录对批量表之外的读数写明用的是哪种读法；`peak_to_peak` 不能列。
   e. 整段记录被硬盘预算删掉后，可以直接读留下的取样窗：`path` 写 `waveforms.windows.csv.gz` 或原来的 `waveforms.csv` 都行，窗口要落在其中一段以内，返回的 `kept_window_s` 写明是哪一段。步长减半的记录也只剩取样窗时同样能用。这种读数列进结果页只作补充，因为原始波形的指纹已经核对不了。

7a、交流指标的三种读数与有效值共用实测整周期窗口，都要给 `frequency_hz` 作搜索提示：
   a. `statistic="frequency"`：每个通道各读一次基波频率，等于窗内第一个和最后一个同向过零点之间的整周期数除以时间，单位 Hz。提示给错（按 30 Hz 去读 60 Hz 的波形）时读到的是实际的 60 Hz。
   b. `statistic="thd"`：THD 等于 2 次到 `harmonics` 次谐波的方和根除以基波，返回小数（0.02 表示 2%）。`harmonics` 按题目写（如 100）；不写时显示计到 40 次的值，并且只有计到 20 kHz 的结论相同才下结论。每个通道另列 `to_order`（计到 40、100 次）、`to_20khz` 和 `between_harmonics`（落在谐波之间的成分，不计入 THD）。记录点间隔分辨不到所要的次数时返回未判定。
   c. `statistic="power_factor"`：`signals=[电压, 电流]`，读平均功率除以两个有效值之积，窗口取电压的整周期。电流以供电时为正，电压源电流在通道名前加 `-`；平均功率为负时返回未判定并提示取反。通道里另有 `power_w` 和基波位移因数 `displacement_factor`。
   d. `run_design_cases` 对 `output_frequency`、`thd_output_voltage`、`thd_input_current`、`power_factor` 用同样的读数逐工况下结论，THD 的谐波次数写在指标的 `harmonics`。功率因数需要 `bench.probes` 的 `input_voltage` 和 `input_current`。THD 和功率因数只认开关模型（验收第五节 2g）：工况是平均模型时行里照列读数，状态为未判定，`note` 写明要补多长的开关段，余量记“没有开关模型读数”；平均模型读数已经超限的仍判不合格。
   e. 工况里的 `output_frequency` 默认只是读数用的标签。在 `bench` 里写 `"commands": {"output_frequency": {"input": "w0", "scale": 6.283185307}}` 后，批量运行会把每个工况的频率乘 `scale` 写进 `closed_loop.inputs.w0`（角频率给定），30 Hz 工况才真的按 30 Hz 运行；频率给定是电路里的源时写 `{"source": "元件 ID"}`。`add_control_loop(kind="pfc_inverter3")` 返回的 `map.bench_commands` 就是这一项，电路已有 `bench` 时会直接写进去。没有这一项而实测频率与工况不符时，读数记未判定并说明原因。可以对助手说：“30 Hz 的工况要真的把逆变器频率给定改成 30 Hz 再跑，不能只按 30 Hz 读数。”

8、CSV 第一列使用秒数 `time_s`，原生电压、电流列名分别以 `_V`、`_A` 结尾。复读其他列名时可用 `unit="V"` 或 `unit="A"` 声明实际数值单位。
   a. 纹波记录从稳态起点之后开始时，可用 `scope_state` 传入已保存的示波器状态。每个通道填 `time_s`、`lowpass_10hz_v`、`lowpass_20mhz_v`，即记录时刻和该时刻原始电压经两个独立低通后的伏数。时刻可取首行或取样窗开始前的实际样点，也可取窗起点本身。所有通道及步长减半记录须有同一时刻的样点，滤波从此处开始。
   b. 每份记录单独计算实际保存的稳态历史。没有 `scope_state`、未按规则缩短等待且稳态记录未满 5 s 时，查看原记录的 `scope_settled` 或减半记录的 `step_check.scope_settled_half_step`。其中 `value` 从窗均值起步，只作诊断，可能抹掉慢纹波。`bound` 需要从稳态起点与记录首行中较晚的时刻起有至少 5 个时间常数（约 79.6 ms）的窗前记录。起始状态分别取这段稳态记录的最低值和最高值，再取较大的读数。
   c. 每份记录的 `note` 说明如何补测。已知稳态起点且历史不足时，`earliest_window_start_s` 给出可直接输入的取样窗起点。需要延长仿真时，`record_until_s` 给出覆盖整个窗口的最早结束时刻。验收窗已经固定时，请保留原窗，补齐窗前的稳态记录或给出两份记录共有时刻的 `scope_state`。
   d. 余量按各自的设计读数评估。等满 5 s 或已知状态的记录用原读数，需要上界的记录用 `bound`，缺少所需上界时不评余量（`margin.class` 为 `unread`，`basis` 为 `scope_unsettled`）。两份都有依据时按较差值和差幅评估，结果见 `margin.text`。读数和正式验收规则保持不变。
   e. 批量工况（`run_design_cases`）的纹波用同一套规则评余量。没写 `steady_since_s` 时，程序从波形找出输出稳下来的时刻（此后每段的平均值都在终值 2% 以内），示波器从这一刻走起，满 80 ms 才评余量。`settle` 写了的不早于它，窗口前有事件的从最后一个事件算起。读数、取样窗和正式判定不变。
      i. 评了余量的，`margin.basis` 为 `scope_bound`，`margin.shown` 同时写出稳态段读数和原样读数，结果页和 `close_out` 都按稳态段的数。
      ii. 记录不够长的，`margin.class` 为 `unread`，`margin.lacks` 写明输出到几秒才稳、`duration` 要加长到几秒；加长后记录行数会超上限的，同时给出 `transient.step` 该放粗到多少。照着重跑一次即可，不要因为原样读数偏大去改设计。取样窗由原题固定（如 `window=full` 从开机取样）的，加长时长移不动它，说明里改为要求把事件往后挪或另列稳态工况。
      iii. 两段跑的工况不评纹波余量：开关短窗从头走示波器的交流耦合，可能把慢纹波抵消掉。请另列一个稳态工况，用 `two_stage=false` 整段跑。压缩了时间轴（`storage_speedup`）的工况不评纹波余量。
   f. 批量工况的效率没写 `settle` 时，从时长的 20% 处开始取样，这是冻结的取样规则。这段里含启动过程的，行里多一项 `steady_part`（稳态段的起止时刻和读数），余量估算只按稳态段，`margin.basis` 为 `steady_part`；到记录结束或第一个事件时输出功率还在上升、或输入功率还没稳住（包括末尾变化已很小、按走势还要再变 2% 以上）的，写明缺稳态读数，不作估算。只去掉启动：输出到过工作水平又掉下去的（断电、跌落、保护重启），不论之前站了多久，掉落那一段都留在里面一起算，行里写 `left_s`（掉落时刻），说明里提示先看波形；那时输入还在充电的，多写 `input_from_s`（输入稳住的时刻），两者占的损耗分不开，都算在读数里。写了 `settle` 的工况按写的区间估算，不再另找。稳态段的效率仍低于要求时照样建议改设计。软启动较长的工况请写 `settle`，正式读数也会从那里开始。
   g. 输出电压、输出电流（直流 `window=all`、交流有效值）、输出频率、THD、功率因数和交流调整率，没写 `settle` 时同样从时长的 20% 处取样。启动过程落在取样段里、去掉它结论就不同的，行里记“未判定”，多一项 `start_up`（`until_s` 启动结束时刻、`settle_s` 该填的稳定时间、`value` 去掉启动过程后的读数、`within_limits`、有越过另一侧界限的过冲时写 `overshoot`）。按说明补填 `settle` 重跑，不要改设计。
      i. 稳态超限、运行中跌落、反复重启、一直没稳住的，照样是“不合格”，要改设计。输出工作过又掉下去的都算运行中跌落，刚启动完就掉的也算。写了 `settle` 的工况按写的判，不走这一条。
      ii. 去掉启动过程后反而越界的，也记“未判定”，说明里写明启动结束以后的读数超限，`margin.class` 为 `over`，`close_out` 建议改设计。
      iii. 说明见[判读规则](JUDGING.zh-CN.md)第四节 1d。

9、步长减半复核只补读数窗口。`simulate_candidate` 跑 5 万个积分步以上的电路时，会在 10 个等间隔时刻和读数窗口之前保存电路的全部状态（每只电容的电压、每只电感的电流、控制器的内部量），随结果写出 `circuit.checkpoints.json`。之后的复核从窗口前最近的保存时刻接着跑到窗口末：最大积分步长减半，窗口内的记录间隔减半，窗口之前沿用原记录。接续点至少比窗口早一个窗口长度；窗口从 0 开始或之前没有保存时刻时，从 0 跑起。
   a. `simulate_candidate(step_check=true)` 按这个办法复核读数窗口，结果里的 `step_check.restart_s` 是接续时刻。复核没跑成时，原步长的波形和读数照常返回，`step_check.error` 写原因。
   b. `measure_waveform` 读到界内时：已有覆盖该窗口的复核记录就直接用；没有且预计 1 分钟内能补完就当场补；否则返回未判定，`next_step` 给出 `recheck_half_step` 的参数和预计时间，照着调用后把原来的 `measure_waveform` 再调一次即可。读数越界时不需要复核，直接报不合格。
   c. 最小值、最大值、绝对峰值和逐点界限这几种读数，可以只复核最差点附近的一小段（最差点前后各 200 个记录点），对应冻结判定规则“在最差点和穿越界限的时刻附近，把步长再减半重跑一段”。结果的 `step_check.scope` 为 `worst_point`，`compared_window_s` 是实际比较的时间段。平均值、有效值和纹波要复核整个窗口。
   d. 这种复核适用于读数窗口之前电路已经稳定的项。启动峰值、负载跳变这类由前面过程决定的读数，把窗口取到事件之前（启动项从 0 开始），复核就会把事件一起重跑。
   e. 不是 `simulate_candidate` 直接生成的 CSV 没有保存的状态，仍需自己提供 `half_step_path`。`run_design_cases` 批量工况的复核自动选择：有结论的各项都从工况后段读数、局部补跑能省一成以上时间时，只从最早读数窗口之前一个窗口长度处起把步长减半（工况结果的 `step_check.scope` 为 `local`，`restart_s` 是步长开始减半的时刻）；否则整段减半重跑。整段重跑时输出行数超过一次仿真的上限的，自动分段运行，只在读数窗口内加密输出（`step_check.record` 为 `window`）。几种做法都不用另外调用。
   f. 复核后两次读数相差超过容差时，结论是未判定，说明里写“未收敛”和两次的读数，后面跟一句“下一步”：开关模型的最大积分步长大于最高开关频率周期的 1/100 时，写明现在是周期的几分之一、该改到多少秒；已经满足时提示再减半。照着用 `set_simulation` 改 `transient.max_step`，重新仿真后再读。输出行数超过上限时用 `fine_start` 只细记读数窗口；有效值、THD、功率因数、频率这类整周期读数，输出间隔可以取最大步长的 2 倍或更大，峰值、最大偏差这类瞬时值读数不行。THD 这类很小的比值，变化量按限值衡量（说明里写“变化量为限值的 x%”）。
   g. 闭环开关模型把最大步长改小以后报“积分步长过小”而中断，先看报错里列出的“没有滤波的电压测量”。这里只列换流时真会跳变的测量：例如母线电容带 ESR 时的母线电压（跳变量为电流乘 ESR）。理想电压源两端的电压、直接跨在 1 µF 以上电容两端的电压（交流电源电压、LC 滤波电容电压）不会跳，不列，也不用给它们加滤波；报错里没有这一句时，不要靠加测量滤波来解决。控制器直接读开关电流流入的母线电压时，换流瞬间的电压小跌落会经比例环节当即回到 PWM，步长越小越解不出来。在 `closed_loop.inputs` 里给这类输入加测量滤波，例如 `{"probe": "v_dc", "filter": 2.5e-5}`（秒，取一个开关周期左右），再重新仿真。`add_control_loop pfc_inverter3` 新生成的控制已经带这个滤波；以前生成的工程要自己补上或重新生成。滤波属于控制器的一部分，写进报告的电路说明里。
   h. 复核被 `timeout_s` 打断时不白算。复核按每段至多 10 万个积分步分段，每段跑完保存进度；报错写明已跑完几段、按最近几段的速度还要多久、下一次把 `timeout_s` 设到多少可以跑完。用同样的参数再调用一次 `recheck_half_step` 就从最后跑完的一段接着跑，读数窗口内也一样。几个复核不要同时发起：它们抢同一台电脑的 CPU，每个都会变慢。同一个窗口补过一次复核后，这个窗口的其他读数（线电压、线电流、频率、THD、输入功率因数）共用这份记录，不用按各自的基波频率再补。

10、长仿真被 `timeout_s` 打断时不再白跑。分段运行的仿真每跑完一段就保存进度；超时的报错会写明已跑到第几段、按已跑速度剩下的还要多久。用同样的电路和参数再调用一次（`simulate_candidate`、`run_design_cases`、`recheck_half_step` 都一样），会从上次停下的地方接着跑。电路或参数改过就从头开始。某一段在 ngspice 里报“积分步长过小”而中断时，程序会从这一段的起点把最大步长缩到 0.9 倍、0.8 倍、0.5 倍各重试一次，重试通过会在结果说明里写明。ngspice 不报错却不再往前走（仿真时间 120 秒一点没动，或照这个速度 24 小时也跑不完）时，看门狗把这一次停下，报“不报错也不再前进”和停在的时刻，分段运行的仿真同样换下一个更小的最大步长重试；每次停在哪里、什么原因写进这一段的日志、`parts.json` 和结果说明。几次都停下时，先看报错里“停在哪里”的节点：开关节点（桥臂中点）没有电容、换流是硬跳变是常见原因，`add_control_loop` 的 `pfc_inverter3` 生成开关模型时已给 PFC 快桥臂和三个逆变桥臂的上管补 1 nF 串 100 Ω 的输出电容。

10a、长工况自动两段跑（2026-12-03 起）。`run_design_cases` 里开关模型的工况，按本机实测速度预计要 15 分钟以上（本机还没测过速度时按 1000 万个积分步算），且控制器的桥臂都是上下管成对的 PWM 桥臂时，不再整段跑开关级：先用同一电路的平均模型（只把这些桥臂换成平均模型，元件值、控制器、事件都不变）跑完整个工况，各行按平均模型的记录判定、照常做步长减半复核；再在每个事件前后（事件前 2 ms 到事件后 10 ms，有恢复时间限值时取它的两倍）、工况开头和结尾各跑一段开关级短窗，每段从平均模型在短窗前 20 ms 保存的整机状态接着跑，步长不大于开关周期的 1/100，并在同一状态上再按半步长跑一遍。每个指标在每个短窗里按判定程序自己的读法再读一次，写进该行的 `two_stage.windows`（读数、半步长读数、两者是否一致）；余量 `margin` 把短窗读数一起算。指标里有 THD 或功率因数时，结尾短窗加长到放得下 100 ms 以上的整工频周期（50 Hz 约 141 ms，60 Hz 约 134 ms），这两项按短窗的读数判，行里的读数、图和取样窗都换成短窗的，平均模型的读数留在 `averaged_reading`；短窗读不成时未判定，不退回平均模型的读数。恢复时间要在原步长和半步长记录中分别观察到窗内每次对应指令，漏掉的时刻写入该行。保持时间（`holdup_time`，2026-12-06 起）也两段跑：平均模型全程读出保持时间（断电到输出第一次出范围）；断电处的短窗核开关模型在那里不出范围；平均模型掉出范围的时刻另放一个短窗（`windows_at`，`close_out` 放在掉出前 10 ms 到后 2 ms），按开关模型自己第一次出范围的时刻、从断电起算再读一次。短窗里一直没出范围的，记“短窗内输出一直在范围内”，半步长也要一样；开关模型在短窗起点已经出了范围的，掉出时刻早于短窗，这个短窗不算读数，`close_out` 下一次把掉出窗挪到它前面，往前到断电恢复时限还是这样就记证据缺口；平均模型掉出之后的短窗不读。保持时间、模型偏差和窗间核查用同一个观察区间：断电加恢复时限起，到第一次出范围或下一个事件为止，下一个事件之后的扰动不算进这次断电。两个短窗之间是平均模型的读数：各短窗量出两种模型都在电压带内时的最大偏差 δmax（原步、半步都量），没有短窗覆盖的时段平均模型离电压带至少要 2·δmax（验收第五节 2f），不够记证据缺口。短窗读到观察终点仍在范围内的，读数写“≥ …”；储能漂移（第五节 2d）还没有自动量，交出的保持时间是设计读数，同一行写明漂移还未计入。此前整个工况按开关模型连续运行，超级电容 40.5 s 的断电工况约一天。结论只会变严：平均模型判合格、但某个短窗读数超限或半步长不一致的行改为未判定并写明原因；短窗不会把未判定改成合格，恢复时间这类“只认开关模型”的行仍记未判定。工况行的 `two_stage` 写明预计时间和各短窗；长工况不能两段跑时（移相、峰值电流、滞环调制，或有不受控制器驱动的 PWM 开关）照旧整段跑，`two_stage.why` 写原因。结果页：两段跑的行，所有短窗都跑成、每个读数都在限值内且半步长一致，平均读数和短窗读数一起算余量够的，记“余量够（判定程序未判定）”，交读数和短窗波形，不算合格；恢复时间这类行因此不必再整段开关级重跑。平均全程默认按 5 µs 最大步长跑；`averaged_max_step`（`{工况编号: 秒}`）可让它按这版设计平均模型自己的步长跑，`close_out` 给出的补短窗调用在设计自己的步长比 5 µs 宽时自动带上（只会更快，不会更慢）。开关短窗并排跑：每个短窗和它的半步长重跑占一个求解位，整个进程共用 `CIRCUIT_DRAWER_SIM_WORKERS` 个（默认 4，不超过本机核数），几个任务同时要时总数也不超过这个设置，空出的位先给还没有短窗在跑的任务；另一个后台任务正在算时，这次的短窗照旧一个接一个跑，不和它的仿真抢核，它算完再并排；读数仍按短窗顺序写进各行，和一个接一个跑的结果逐行相同。要整段开关级时传 `two_stage=false`。批量自己决定每个工况怎么跑（2026-12-11 起），工况行的 `auto_run` 和 report.md 写明选了什么：开关模型没有细步长段、输出间隔粗于开关周期的 1/50 时，按 1/50 记录（max_step 本身粗于它时不改，照旧报步长过大，由电路改 max_step）；只超过默认 100 万步、每段记录不超过 100 万行的，自动按需要的步数分段续跑（最多到步数上限的一半，留给步长减半复核）；记录超过 100 万行、超过调用方自己设的 `max_steps` 或步数上限的开关工况，不看估时，一律两段跑；都做不到的只拒一次，写明整段要多少步多少行、为什么不能两段跑，方案评审的仿真耗时一项会提前标出。100 万行记录上限不变。按 12-03 云端实测，100 s 的削峰工况整段开关级约 6.6 小时（含步长减半约 20 小时），两段跑约 1 小时。

10b、直流工况的输入电压和电路里存的电源电压不同时（2026-12-11 起），直接并在输入源两端、存档初值等于存档电源电压的电容（随电源预充，如三模块并联模板的 C_in），初值改成该工况的输入电压，像电源早已接通的测试台那样起跑。其余电容照用自己的初值：存档为 0 V 或部分预充的（要判合闸冲击时就这样写）、没写初值的、工况 `fixtures` 里明确写了初值的（含 0），以及接在输入开关后面的。要按空电容起跑，在 `fixtures` 里把 `initial` 明确写成 0；写 null 会按合并补丁删掉这个必填字段，这个工况就出不了网表。

11、交流有效值的 `frequency_hz` 只是找基波用的提示。实测基波与它相差超过 25% 时（例如工况写 30 Hz、电路实际按 60 Hz 运行），读数照常给出，但结论为未判定，并写明实测频率：批量工况里的 `output_frequency` 默认只用于读数，不会改电路；要跑 30 Hz 工况，在 `bench.commands` 里写明频率给定（见 7a 的 e 项），批量运行就会按工况改；也可以把控制器的频率给定（闭环模板里是 `closed_loop.inputs` 的 `w0` = 2π·f）改掉，另存候选后只跑这一工况。

12、`measure_waveform` 不给 `minimum`／`maximum` 时只读数、不判定。这时可以一次读几个通道，电压和电流通道也可以放在一起：`channels` 列出每个通道的读数，`units` 列出各自的单位，`value` 和图是第一个通道的，不比较最差通道。要判定就给限值，一个限值只能判同一种单位的通道，电压和电流分两次读。`samples`（逐点对照限值）必须给限值。不属于这次读数的参数会被忽略并写在结果的 `ignored` 里：读 THD 以外的量时的 `harmonics`，读最小值、最大值、平均值、纹波时的 `frequency_hz` 和 `cycle_signal`。没有单位的通道（开关状态、标志位）不用传 `unit`，传 `unit=""` 也可以。

13、步长减半复核怎样算通过。两次读数结论相同、变化不超过 2%（THD 按限值的 2%）时，`step_check.converged` 为 `true`，结论保留。平均值、有效值、频率、THD、功率因数这类整窗统计量，变化超过 2% 但两次读数离限值的距离都不少于这次变化量的 10 倍时，结论也保留：`converged` 仍是 `false`，另有 `settled_by_margin: true`、`margin`（离限值最近的距离）和 `margin_ratio`（它是变化量的多少倍），结果的 `notes` 写明“读数未收敛，按余量保留结论”。报告这一项时把两次读数都写上。峰值、最大值、最小值、纹波峰峰值和逐点判定不按余量保留：尖峰没采到时两次读数会一样偏低，变化超过 2% 就要在最差点附近继续加密。其余情况未判定。减半记录上的读数自己未判定时，`missing` 会写出它未判定的原因（`step_check.half_step_open`），按这个原因处理，不要去减小步长。最常见的是整周期窗口不足 100 ms：六个 60 Hz 周期名义上正好 100 ms，实测频率稍高就不够，提示里会给出能装下足够周期的窗口起点，照它把窗口加长后再读。

14、算得久的仿真转到后台。一次调用里等不完的仿真（长时间工况、开关模型的长窗口、步长减半复核），不要反复加大 `timeout_s` 干等，改成后台任务：
   a. `simulate_candidate`、`run_design_cases`、`recheck_half_step` 传 `background=true`，调用马上返回 `job_id` 和 `next_step`；`simulate_candidate` 还返回 `run_plan`（积分步数、记录点数、预计分钟数和估计的依据）。后台任务不受 `transient.timeout_s` 限制，上限 24 小时（`recheck_half_step` 给了 `timeout_s` 时以它为上限）。
   b. `job_status(job_id)` 返回 `status`：`queued`（排队）、`running`、`done`、`failed`、`cancelled`、`interrupted`。运行中带 `progress`：`case`（第几个工况）、`run`（跑完几段、仿真时间到多少、按最近几段的速度还要多少秒）。`done` 时 `result` 就是那次调用在前台会返回的答案（同样按第 16 条缩短）。
   c. 想等结果就传 `wait_s`（一次最多 600 秒），到时间没算完会照常返回进度，再调用一次接着等。等的时候可以先做别的：读已有波形、改图、跑别的短仿真都不受影响。
   d. 同时至多 2 个后台任务在算（它们抢同一台电脑的 CPU），多出来的排队。一个任务还在排队或运行时，参数完全相同的再次调用不会重复算，返回的是同一个 `job_id`。
   e. `job_status(job_id, cancel=true)` 取消；已跑完的段留着，以后同样的调用接着跑。`job_status()` 不给参数时列出这个工作目录的全部任务。
   f. MCP 服务重启后任务记录还在（`agent-output/jobs/`）。重启时没跑完的任务状态是 `interrupted`，用同样的参数再调用一次，从保存的进度接着跑。
   g. 前台调用因 `timeout_s` 超时，或工具估计这次调用里跑不完时，报错文字和 `next_step` 会直接给出带 `background=true` 的调用，照着发即可。

15、同一版设计只有一组控制器参数。冻结表要求同一道题各项用同一版设计，平均模型的读数还要用同一版设计的开关模型量偏差。所以：
   a. 开关模型定下来以后，要平均模型就在这个候选上再调用一次 `add_control_loop`，只改 `model`，其余参数照原样写。返回里没有 `gains`，或 `gains.mode` 是 `kept`，说明控制器参数没有变，两种模型的波形可以放在一起比。
   b. 返回的 `notes` 第一句是“控制器参数变了”（`gains.mode` 为 `retuned`）时，这已经是另一版设计：此前的波形不能和之后的拼在一起判定。要么传 `gains="keep"` 重新生成，保留原来的参数；要么认定新参数，把已经跑过的工况在新参数下重跑。
   c. 自己用 `edit_candidate` 改过 PI 参数的，之后每次 `add_control_loop` 都传 `gains="keep"`，否则相差超过 1% 时会被重新整定的值换掉（会明说）。
   d. 交卷时写明控制器参数，并核对每份波形对应的候选里是同一组数（`inspect_candidate` 的 `closed_loop.control.loop.tf`）。

16、仿真类工具的答案只带读数和文件路径，不把逐点数据塞回客户端。以前 `simulate_candidate` 把每路波形约 2400 个显示采样点放在答案里，一个 Buck 约 40 万字，16 管的四有源桥约 190～270 万字，超过 MCP 客户端的上限（Claude Code 默认 2.5 万 token 截断）。现在：
   a. `simulate_candidate`、`identify_modes` 的答案用 `readings` 给取样窗读数：`window` 是取样窗，`rows` 每个通道一行（`mean`、`rms`、`min`、`max`、`peak_to_peak`），数值和 `run.json` 里的 `metrics` 完全相同，只是按通道归成一行。`waveforms[]` 留通道名、单位、时间范围、取样窗和 CSV 位置（`data_ref`），另有 `overview`：把整段仿真等分成几段，每段给 `[起始时刻, 最小值, 最大值]`，只用来看起动、收敛的趋势，不是读数。
   b. PF、THD 等电能质量读数各自保留整周期取样窗、测量条件（`conditions`）和标记（`flag`）。完整结果在 `record` 指向的 `run.json`。用 `read_result(path=record, part=waveforms[i].samples_at)` 读显示采样点，按 `next_offset` 续读至 `null`。列表按项计数，文本按字符计数。单项过长时按 `omitted` 中的位置展开，字段名较多时可以逐页读取 `keys`。测量用 `measure_waveform`，出图用 `export_waveform_figure`，THD 项的谐波柱状图用 `export_harmonic_figure`。
   c. 其余仿真类工具（`run_design_cases`、`job_status`、`stress_table`、`compare_models`、`plan_evidence` 等）的答案超过约 2 万字时，按“细节先走”逐类去掉最重的字段：先去掉每行的读数明细（如 `results[].readout`）、复核明细，最后才动编号、判定、数值、单位、工况条件、文件路径和修改记录、余量、合闸冲击等提示（`design_change`、`design_margin`、`inrush`、`load_rating`、`input_limit`、`formal_evidence`、`missing`、`notes`）。去掉了什么写在 `omitted`（位置里的 `*` 代表列表的每一项），完整结果在 `record`（后台任务是 `agent-output/jobs/<job_id>.json`，其余存到 `agent-output/mcp-results/`），用 `read_result(path=record, part="/results/3/readout")` 读回。
   d. 判定程序、读数、余量和存盘的记录都没有改，编辑器里看到的仿真结果也照旧带全部显示采样点。

17、同一段仿真不算两遍。`run_design_cases` 默认（`reuse=true`）先在本工作目录里找指纹完全相同的运行：
   a. 指纹取自 ngspice 实际执行的网表（元件、控制器、激励和负载时序、初态、步长与时长、求解器设置、记录脚本）、测点节点、记录的通道、ngspice 版本和构建、保存电路状态的时刻，以及执行网表和写记录的那部分程序的版本（`runner`）。全部相同且记录的 CSV 摘要没变才读回，差一处就重跑；没有记下程序版本的旧记录也重跑一次；判读、余量和半步复核的比较每次都按现在的规则重做，改了指标表或判定代码不用重跑仿真。
   b. 同一段正由别的任务在跑时（两批工况重叠、换了候选编号重交同一份电路），等它跑完后直接读，不另开一份；对方中断或失败时由本任务接着跑。设了 `timeout_s`（表里的或调用时给的）时，等的时间也算在里面：自己接着跑只用剩下的，已经用完就停下说明，不再启动。同一份电路和同一组参数的后台任务，换候选编号再交也接到原任务上。
   c. 答案的 `runs` 是这一批的账：`ran`、`reused`、`waited` 是段数，`ran_s`、`saved_s` 是求解秒数，`text` 是一句话总结；`list` 每段一行，`record` 为 `ran` 或 `reused`，新跑的带 `why`（如 `网表不同：电路元件（Cbus）`、`这个工况此前没有记录`、`记录已按保留上限裁剪，不能整段重读`）和 `nearest`（拿来比的那份记录）。原因只是说明，不参与能否复用的判断。
   d. 改了设计或指标表后先用 `preview=true` 看范围：`reuse` 是读已有记录的工况，`run` 是要跑的工况，`cases[]` 每个工况给 `why`、上次求解秒数 `last_run_s` 和估计分钟数 `estimate_min`。`estimate_min` 是这个工况一共要等多久，含主仿真、步长减半复核和开关短窗，分项在 `estimate_parts_min`；全批合计在返回结果最外层的 `estimate_min` 和 `text`。这个工作区还没有按同样求解设置计过时的电路，预览会启动 ngspice 试跑开头一段来量速度，一般几秒，一次预览里所有试跑合计最多 1 分钟；用了 `fine_start` 或 `trtol` 细读后半段的，细读段接着开头的状态另外试跑一段，单独量速度。量到的速度存在工作区，积分方法、容差、最大步长、开关周期或 ngspice 版本变了就重新量，返回的 `trials` 写明试跑了几份、用了几秒。试跑到时限还没跑完时没有量到速度，这个工况带 `estimate_at_least`，表示后面若不比开头快，至少要这么久，不存进工作区。只想看范围、不想启动求解器时加 `trial=false`，时间按以前的用时或一般速度估，依据写在 `estimate_from` 和 `text`。中途报积分步长过小会自动重跑，要重跑几次事先不知道，不含在内。两个工况只差读数窗口（如只有 `settle` 不同）时是同一段仿真，批次只跑一次，各按自己的窗口读，预览里后一个带 `same_as`。预览不跑工况、不建批次、不写设计日志。程序不猜“这个改动影响不到哪些工况”：网表有一处不同就跑，说不清的一律算要跑。只想先跑一部分时用 `cases=[…]` 点名，其余工况在结果页仍是“这版未跑”。
   e. `reuse=false` 强制全部重跑（怀疑记录、或要对比求解器时用）。整段记录超过保留上限（默认 300 MB）的，批次判读完后只留取样窗的压缩件：取样窗盖住整段的（读数取全程的长工况）没有丢数据，下次读回时解压还原，摘要和原记录一致才用，判读完再回到压缩形式，和原批次共用一份；只留了部分时段的不能整段重读，会重跑，`why` 里写明。
   f. `cleanup_outputs` 的清单按文件的硬链接计数：几批共用的同一份记录只算一次，`frees_bytes` 是删掉这一项真正释放的字节，`shared` 说明为什么是 0；同一段仿真被存了两份的列为 `duplicate_record`，执行时并成硬链接，不丢数据；这版设计（设计日志里最后一次改动之后）的批次记录默认保留并标 `current`，确实要清时传 `include_current=true`；每项的 `rerun_s` 是删掉后重跑要花的求解秒数。
   g. 开关短窗裁剪后，报告仍保留窗内波形及概貌。工作区在 `.window-cache` 中另存窗前预热段和窗后缺行，按原步和半步分别保存。重读时先核对电路、初态、求解器、步长与时间窗，再还原完整 CSV 并核对原始摘要。缺行、过期或不一致时重新求解。每个工作区默认上限 512 MiB，超出时优先保留较新的补充记录。补充记录保存 6 小时，后续写入时清理过期项。将环境变量 `CIRCUIT_DRAWER_WINDOW_CACHE_MB` 设为 `0` 可停用这项短窗缓存。

### 先设计后作证：余量、评审清单和三处检查点

保护延迟可从开关网表核对。`control.块名.threshold` 给出固定的比较参考，滞环的两条门槛分别为 `turn_on_threshold` 和 `turn_off_threshold`。`control.块名.half_response_s` 给出单位阶跃持续作用时锁存状态从 0 升到 0.5 的秒数。内建锁存保护也有 `protection.名称.half_response_s`。整条关断链还需计入后续门极延迟。

1、方案页会用当前电路展开工况并编译开关网表。`design_review` 返回各工况的 `execution_check.cases[].facts`。开关接入时刻、分段负载和保护比较器读数来自网表。方案页也列出判定器能在运行前确定的取样区间。

2、把定量承诺写入指标表的 `plan_checks`。例如 `{"condition":"startup","fact":"switch.K1.rising_s","value":[0.5]}` 核对全部闭合时刻，`{"condition":"startup","fact":"pwm.QH.ideal_buck_ceiling_v","min":11.7}` 核对指定桥臂独自作为输入降压级时的理想上限。`value` 为单个数时约束该量的每一条边，数组按顺序逐项比较。`min`、`max` 为界限，`tolerance` 为绝对容差。阈值用 `protection.名称.trip`，采样窗用 `window.指标编号.s`，时间均为原工况秒数。用测量信号触发的窗口要在波形上确定。导通压降、实际门极波形和动态余量仍须单独取证。

3、电子负载的 10%～90% 时间写在 `output.load.transition_10_90_s`，单工况可用 `load_transition_10_90_s` 覆盖。10 µs 对应 12.5 µs 的完整线性斜坡。没有显式设置时，新增的负载事件也继承工程的默认斜坡。同一时刻、同一目标电平的事件保留自己的专用斜坡。工程未给斜坡时才使用 1 µs 全斜坡。方案核对会报告工况、声明值和实际值。正文未点名工况的开关动作按实际有该方向动作的工况核对；限定某个工况可用工况键名或 `plan_checks`。

2026-11-30 起，做题的顺序是先把余量设计出来，再少量取证，关键处停下来请用户看一眼。原来“每一项都凑齐证据再交卷”的做法，只留给改过设计仍贴着限值的项和用户点名要严格复核的项。

1、默认的人工确认流程有三处检查点。
   a. 检查点 1，方案定稿。拓扑、主要参数和控制器定下来后，调用 `design_review(candidate_id, path=指标表)`。它列出九项问题和工具查到的事实（工况要跑得太久时多一项“仿真耗时”；控制器在题目动作里误动作时多一项“控制动作演练”，第一次评审要多花几分钟跑演练），`flagged` 里的项先改电路。逐项用 `answers` 作答，写清“由谁、限到多少、依据是什么”，只写“已考虑”不算答。把清单、回答和原理图交给另一个模型（不是做设计的模型自己）按 `reviewer_prompt` 评审，把它有疑问的项用 `findings` 连同 `reviewer` 再调用一次；没有疑问交 `findings=[]`。然后 `checkpoint("plan", summary=一句方案, tightest=[最紧的 2～3 项余量], question=..., options=[...], approves=["a"])`，把返回的 `show_owner` 原样给用户。九项是评审替用户看的，用户只看结论；没有交 `findings` 的方案页第一行会加粗写明“这一版没有请第二个模型评审”。
   b. 检查点 2，仿真结果。请求正式批准前，用定下来的设计跑完全部工况（`run_design_cases` 不带 `cases`），再用 `checkpoint("results", summary=..., attachments=[关键波形])` 提交完整结果。同一版电路分几次跑的工况合起来算（每次只跑几个工况也行，指标表要是同一份）；批量表之外手工读的数用 `readings` 列进来（见第 5 条 d）。一页只放一张指标表的结果，默认取最后一份整表报告；还跑过别的指标表时，页面最上面逐份列出漏了哪几份报告和其中的不合格、余量不够、未判定、没跑的工况，返回值里是 `other_tables`。改动以前的电路、加了测试零件的电路上跑的也列（`this_circuit` 为 false，`changed_since` 是之后改过什么）。工具不判断新读数能不能代替旧读数，只有一字不差的同一张表重跑才换掉旧读数。这版电路跑的可以用 `report` 逐份开页，或把指标并成一张表重跑；旧电路跑的不能开成现在的结果页，请说明它还算不算数，或重跑。若同一项连改三次仍没有余量，先用 `report` 指向当前设计的局部复跑报告，写明尝试、未跑工况和待决策事项，展示该页后等用户决定。部分结果页（还有工况没跑）用户明确同意本版时，就按现有结果点头，可以开检查点 3；出图页第一行会加粗写明它依据的是部分结果页、哪几个工况没跑（2026-12-02 起；以前部分结果页不能点头，一条龙卡在出图前一步）。
   c. 检查点 3，出图清单。`checkpoint("figures", summary=..., figures=[每张图画什么、数据来自哪次仿真])`，用户同意后再出图。开关变换器的清单默认带一张模态图：清单没提模态时由工具补上；这条电路画不了时，页面上写明原因；不想出就在清单里写“不出模态图：原因”。
   d. 展示页面后等真实回复。整版同意时调用 `checkpoint(stage, action="approve", owner_words=用户原话, page_id=该页编号)`。用户可以回复“同意本版”或“可以”；要留备注就写成“同意本版。备注：保持时间按 3.15 s 复核”，备注只记下来，不会照它改设计。备注可以写读数和核对依据。写到撤回、停下、改件、跳步或无法确认意图时，应先问清，页面继续等待，日志不写同意。确认后完整原话写入日志，备注可从 `tally.pages[stage].owner_note` 读回。用户要求修改、只批准局部或选了不等于同意的选项时用 `revise`，改完重新展示。部分结果页列出未跑工况，用户明确接受本页后可进入出图清单。
      i. 页面带选项时，开页就用 `approves` 写明选哪个选项等于整版同意、进入下一步，例如 `approves=["a"]`，可以不止一个，都不等于就写 `[]`，页面会写明“上面几项都不等于整版同意”。页面在标出的选项后注明“选它就是整版同意”。选项以“同意本版”开头时不用写，其余情况漏写会被拒绝。
      ii. 用户回复该选项的字母（“a”“选 A”）、选项原文或它的前半句，都按整版同意记，选了哪一项存在 `owner_option`。用按钮让用户选时，按钮文字以选项字母开头。
      iii. 同意（“同意本版”“可以”“接受”或标出的选项）后面还有别的话时，每一小句都要从头到尾认得出不带要求，才算同意：这一页的下一步（方案页是“开始仿真”，结果页是“进入出图”）、图面写法（“图注写中文”）、写进说明，或对图和整体说不用改（“其余不用改”）。有一个词认不出就不记录，页面仍在等回复：“A，但先把预充加长”“同意本版，电感减半”“同意本版，禁止仿真”。跳过一步的（方案页上说“不用等仿真，直接出图”）、不要某个功能的（“不用限流”）也先问。
      iv. 写了“备注：”的，备注也逐句核对。读数、核对依据和第 iii 条认得的话随同意一起存下，在返回的下一步里原样写出来。其余的备注（“过流靠 6 A 保护兜底”）先问一次：不带要求的，请用户单独回复“同意本版”，那句话由设计者写进说明；带要求的用 `revise`。
      v. 问句（“同意本版？”）、把选择交回来的（“你帮我选吧”）、只说往下做的（“出图吧”）和看不出同意的（“看着不错”）同样不记录，也不算要求修改。
      vi. 不记录的回复，明说要改电路、指标或重新读数的，用 `revise` 记原话；其余只问清这一点，不要替用户改写原话。
      vii. 用户说过“后两页你代点”这类话时，照常开页，再用 `checkpoint(stage, action="approve", delegated_by=用户那句原话, page_id=...)`，不填 `owner_words`。记录和后面的页面都写明是模型受委托代点。整句话都是在把这一页交给你才算数：“不要你代点，我自己看”这样的拒绝、“你代点行吗”这样的疑问、“先补限流再代点”这样的条件，或说的是别的页（在方案页用“后两页你代点”），都不记录，这一页继续等。页名写在前半句也算：“后两页不用给我看了，你代点”只管结果页和出图清单。“你代点”“这一页你代点”只管一页，下一页要用户再说；“同意本版，你代点”“方案我自己看，你代点”分不清代点哪一页，要再问一句。只认明说的：代点、点头、批准、同意、通过、代我确认，或写明授权、委托、全权；“你确认”“你定”“你看着办”“交给你”还要写明不用用户看（“不用给我看了，你定”），或点名的那一页不用等（“后两页不用等我，你确认就行”）。“请你确认一下”“结果页你处理一下”是让你去核对或处理，“我在忙”“我没空”只是原因，都不算；拿不准就再问一句。用户没有说过就把页面给用户看；盲测里不能代点；不要替用户写“同意本版”。
   e. 启用 `--unattended` 后，助手自行核对题面并开始仿真，遇到求解失败时查看日志、修正设计或仿真设置、复跑并保留结果。需要阶段记录时调用 `checkpoint(stage, action="open")`，返回 `recorded` 后继续。未实测的项目在报告中保留为未验证，用户批准次数只统计真实回复。

2、余量。`run_design_cases` 的每行多一个 `margin`，报告多一段 `design_margin`；`measure_waveform` 给了限值时结果里也有 `margin`。判定结论（合格、不合格、未判定）不变，余量是另一栏。
   a. `class` 为 `wide`（余量够）、`thin`（没超限但余量不够）、`over`（超限）、`unread`（没读到数）或 `implausible`（读数不可信：效率或功率因数超过 100%，不算有余量，先查读数）。
   b. 默认余量：只有上限或下限的项留限值的 5%；`target` ± `tolerance` 或同时有 `min`、`max` 的项留半个范围的四分之一；效率和功率因数留离 1 那段距离的四分之一；储能电压上限配有 `charge_time` 的 `level` 时，留两者间隔一半的四分之一。指标表的某项可写 `margin`（与读数同单位），`measure_waveform` 也可传 `margin`。
   c. 原步长和步长减半的读数都算，取不利的那个；两次读数的差比剩下的余量还大，按 `thin` 处理。
   d. `thin` 和 `over` 的项在 `design_margin` 里带 `knobs`：该动哪个参数，如 `add_control_loop` 的 `charge_current`、`input_current_margin`、`fc_v`、`vstorage_max`，或母线电容、器件。一次改一个参数，重跑受影响的工况；余量够之前不要补步长复核、判稳和模型对照。
   f. 不合格或余量不够的项不是“记下来、接着做别的工况”的事。改电路再重跑那个工况：元件值、给定值和限幅之外，接线（加预充支路、滤波电容）和各开关合上的先后、时刻都可以改。
   e. 改过设计仍调不出余量的项，才交 `plan_evidence` 取精确证据，并在检查点 2 的说明里写明。
   g. 开检查点 2 前调 `close_out(candidate_id)`：它逐条说明每个读数下一步是交读数、先改设计、补开关短窗还是缺口，并给出补跑的调用。按 `prompt` 的说法处理：余量够、结果页已算交读数的项不补证；余量够但还交不了的，照 `runs[].call` 补；余量不够或超限的先改设计。
   h. 实测项（2026-12-06 起，指标表默认 `bench_items: "estimate"`）：效率、输出纹波、温升由实物测，仿真只给估算；THD 和功率因数读数在限值以内但不在允许范围靠里的一半（THD 上限 2% 时大于 1%，功率因数下限 0.98 时小于 0.99）也是；直流储能端电流、输入电流没写 `average` 的，本行按一个开关周期的滑动平均判（一个周期流过的电荷超过限值 × 开关周期的冲击判得出，如 1.2 A × 12.5 µs = 15 µC；更短的脉冲会被平均掉，器件脉冲电流、电感饱和和保护动作照旧按瞬时波形核），行里的 `split_basis` 写明用了哪种取量；含开关纹波的瞬时峰值是实测项估算（行里的 `bench.kind` 为 `ripple_peak`，原步、半步都算，取大的；平均模型最紧时刻没有短窗时为外推估算，不是上界）。这些行带 `bench`，状态文字为“待实测（估算余量够）”等，汇总单列“待实测 N 项”，不算合格也不算未判定。纹波和含开关纹波的瞬时峰值只有平均模型的读数时，写“待实测，还没有估算”，不评余量。估算越限或余量不够照样改设计；余量够就停，不补步长减半、器件手册最不利值、PLECS 或整段开关模型；效率和纹波只按启动结束后的稳态段估算（见“用原题核对参考表和波形”第 8 条 e、f）；给不出估算的（如缺器件损耗数据，或记录里没有够长的稳态段），结果页写“待实测，还没有估算（缺 X）”，不挡出图。某项要按原规则正式判，在指标里写 `bench: false`（THD、功率因数也不再按靠里一半分），或整表写 `bench_items: "judge"`；别的量要当实测项写 `bench: true`。命令行 `spec-run` 的退出码按同样的计数：待实测不算没判完（不返回 2），估算越限返回 1。
   含开关纹波的电流峰值估算保留所有时间窗和两种步长下的峰值。`bench.margin.spread` 只比较同一窗内的原步和半步，取各对差值的最大值。未配对的峰值和外推值仍参与最坏峰值估算。没有成对读数时不报告步长差。


3、合闸冲击。`simulate_candidate` 的 `inrush`、`run_design_cases` 每个工况的 `inrush`、`design_review` 的第一项，都列出“开关把一个电容或电源直接并到另一个电压上”的时刻：两侧电压、回路电阻、冲击电流、时间常数。
   a. 这股电流不经过电感，电感电流的限流环管不到。仿真前按初始电压估算；仿真后按合闸前一刻实测的电压重算（`basis` 为 `measured`）。变换器在空着的储能口上会把端口电容充高，所以实测值常比估算大。
   b. 两侧已经经电阻连着时（预充），按预充了多久估算剩下的压差；预充没完成就旁路的，写明旁路至少再晚多少毫秒。输入预充按整个无源电路算（开关全断，电感按导线电阻，二极管单向导通），预充电阻经电感一起充的耦合电容、阻尼支路和经二极管带的负载都计入；只按输入电容算会偏小，SEPIC 预充 3.5 ms 时按输入电容只剩 4 µV，实际剩 0.545 V、合闸 28.6 A。两个电容之间的预充仍按这两个电容估算，前提是合闸前没有变换器在充放它们、也没有负载从中取电；说明里写明这个前提，不满足时以仿真实测为准。
   c. 判为问题的门槛：指标表里储能电流或输入电流的上限；没有指标表时取电路里最大工作电流的 2 倍。
   d. 控制器合上的开关（逻辑量的 `output.switches`，如延时合上的旁路管）也列出：合闸时刻由控制逻辑推算，仿真里有这个逻辑量的 `control` 通道时用记录的时刻；推算不出来的列在 `unplaced`，写明在等哪个信号。输入源、电容或开关有电流通道时，附合闸时录到的峰值（`measured_a`）。
   e. 上面的预充估算只在“旁路合上之前，预充电阻后面的变换器一直封锁”时成立，工具逐个输出核对（`start_chain.py`，按时刻表合上和控制器合上的旁路都查）。没有使能、放行比旁路早、固定占空比从头就在开关，或放行时刻分不清时，预充电阻上可能一直有电流，压差放不完：该次合闸写进 `unblocked`（哪几只开关、为什么），直接标为有问题，不拿估算放行。例：32 V、10 Ω 预充，放行条件是输入欠压比较，上电就满足，旁路 10 ms 才合，无源估算 0.03 A，实际 324 A。
   f. 这种合闸由仿真实测来定：两侧各有一个电压通道，或合闸支路上有一个电流通道，记录要盖住合闸前后。记录间隔先单独把关，间隔超过冲击的时间常数，不论读到多小都不能解除告警。15 mΩ 对 22 µF 的冲击只有约 0.4 µs 宽，每 20 µs 记一点时，324 A 可能只读到 1.1 A，也可能和合闸前一样大；变换器在最后一个记录点之后才放行的，电压通道同样看不出来。间隔够细的，再把两点之间最多可能漏掉的部分加回去和门槛比。录到的值已经超过门槛的，不论间隔粗细都算数。合闸前已运行的固定占空比开关，还要按导通或关断的较短时段至少记录十步。电压通道量的是端子之间的压差，不能把电容内阻算进测点之间的电阻来排除超限。若仍不能排除，按提示加电流通道复核。
      i. 说明里写缺哪个通道、间隔要多细。长仿真不必全程细记，把 `transient.fine_start` 提前到合闸之前、`fine_step` 取到要求的间隔即可；也可以另跑一次只到合闸之后的短仿真。
      ii. 放行条件要看变换器电流、跑前分不清先后的，也可以给放行信号和合闸信号各加一个 `control` 通道：跑完按记录的先后判，两者落在同一个记录间隔里仍算分不清。

4、每次修改的记录。每次仿真，工具把这次的设计值（元件值、给定值、限幅、控制器参数、被测装置自己的开关的动作时刻、接线）和上一次比，不同就记为一次修改；电源、负载、初始电压和 `bench` 里写明的储能元件、输入开关、`fixtures` 属于工况或被测条件，不算。
   a. 设计和上一次不同时，给 `simulate_candidate` 或 `run_design_cases` 传 `change_note`：为什么改（针对哪一项，预期怎样）。返回的 `design_change` 就是这次修改的记录。
   b. `design_change.effects`：改动前后都读过的每一项（同一指标、同一工况、被测条件相同），列出改前、改后的读数和余量档，`trend` 为 `better`、`worse` 或 `same`；余量掉档或判定变差的带 `broke`，从不够变成够的带 `fixed`。读数离设计目标的距离变化不到 5% 的算持平。
   c. 先看 `design_change.worse`，检查这次修改是否把别的项改坏。`unchecked` 列出改动后尚未重跑的工况。交局部结果时把这些工况列给用户，请求整版批准前再用当前设计补齐。
   g. 同一版设计接着再跑（先重跑不合格的工况，再跑全部工况），读数并进同一条记录，返回的 `design_change` 带 `continued`，不另算一次修改。
   h. 被测条件（测试台指定的储能元件、电源的 `value` 和串联电阻，如电容组 2.2 F、2.8 F）不同的两次仿真不互相比。改动前没跑过的被测条件，读数列在 `elsewhere`（没有改前的数可比，只列读数和余量档）；改动前跑过、改动后没重跑的，列在 `unchecked` 并注明是哪个条件。
   d. 例：超级电容题加大端口电容、减小预充电阻后，充电电流峰值 1.206 A → 0.986 A（超限 → 余量够），同一工况的充电时间 20.68 s → 22.42 s（变慢，仍余量够）。只说前一半不算完整记录。
   e. 测试台自己的元件写进电路的 `bench.fixtures`，例如 `"fixtures": ["Ksc"]`（电容组的热插开关；附加负载和它的开关同理）。它们的取值和动作时刻和电容组容量一样算被测条件：电容组热插还是已接好，是同一版电路的两个被测条件，各自留各自的读数，不算改电路。没写进 `fixtures` 的开关一律算被测装置自己的：预充旁路晚合 60 ms 会改变冲击电流，所以改它的动作时刻就是改电路，之前的读数要用这一版重跑。工具不按元件名猜。只改了开关动作时刻的那次，返回值里有 `fixture_hint` 提醒这一点。接线变了也算改电路。
   f. 没写原因的修改，`checkpoint("results")` 不收；用 `change_notes={"序号": "原因"}` 补。检查点 2 的页面有“每次修改的记录”一节，`checkpoint(stage, action="status")` 的 `changes` 是同一份；`agent-output/design-log.json` 是完整记录。
   g. 改了电路却只跑了单次仿真、没有成套工况读数的修改，也不收：用 `change_results={"序号": "针对的那一项改前读多少、改后读多少"}` 写一句结果。
   h. 进展看这份记录，不看改了几次。

5、检查点的页面。用户是电类工程师，不是程序员，页面是在别的工作间隙里看的，所以由工具排版，做设计的模型只填几样东西。
   a. `summary`：方案页写一句方案（拓扑、主要参数、控制方式），不超过 150 字；结果页和出图页写两三句结论（定了什么、哪一项没过、卡在哪里），不超过 200 字。超了工具不收。
   b. `details`：测了什么、试过哪些改法、还差哪些工况，长短不限，进附录。
   c. `question` 和 `options`：要用户定的一件事和 2～4 个选项，每个选项一句话，说清选了之后做什么。结果页只要有不合格、未判定、余量不够、没读到数、读数不可信、没跑完或改电路后没重跑的项，就必须给。余量够、判定程序只因缺器件手册最不利参数或缺精度复核而记未判定的项（见 f）不算，不用为它们问用户。
   d. `problems`：批量工况表之外读到的不合格项（例如开关级局部复跑里的越界），每项写 `indicator`、`reading`（带单位）、`why`（一句话）、可选的 `requirement` 和 `figure`（一张波形图）。它会顶掉该指标在批量表里的读数，页面不会一边写“余量够”一边在说明里写不合格。
   d2. `readings` 登记批量表之外的波形读数。每项填 `{"readout": readout_id, "indicator": 指标编号, "case": 单个工况编号}`。先用 `measure_waveform` 按原题的通道、方向、统计量和限值读取。检查点按 `report` 指定的指标表核对工况，用仿真保存的电路核对输入、负载、事件和给定。来自同一工况的 `simulate_candidate`、`run_design_cases` 和 `extend_run` 记录都可登记。每项指标都对上才计入工况覆盖。窗口未覆盖原题、时间压缩或旧报告缺少测台的读数会在附录注明原因。正文读数表和附录中的“查看波形”可打开对应的图。
   e. 方案页的第一屏：方案一句话；`tightest` 列的预计最紧的 2～3 项余量（每项一句：哪个量、设计到多少、限值多少）；评审结论，没有疑问的项合成一句“其余几项没有疑问”，有疑问的每项一行并附建议，标明是评审提的还是工具提的；要用户定的问题和选项（有疑问时必须给）。九项的问题、工具查到的事实和回答在附录。工具自己会提的一种疑问：控制给定落在指标的允许范围里，却贴着设计目标的边（离边不到设计目标半宽的四分之一），例如 11.8～12.2 V 的母线给定取 11.865 V。
   f. 结果页的第一屏只有四行：合格且余量够的有几项；不合格的每项一句话加一张波形；还没有结论的有几项；要用户定的问题和选项。下面是一张表（每个指标一行，取电路最后一次改动以来各条件里最差的读数）和改电路的记录。“合格”指 `run_design_cases` 判了合格。读数在要求之内、余量也够，但判定程序记未判定的，分两种（2026-12-02 起）：只差器件手册的最不利参数或精度复核（步长减半、三窗判稳、与开关级的偏差、精确窗口），并且是开关模型实时跑出来的（平均模型只在不靠开关纹波、不是启动或切换类的量上算）、有波形图的，按先设计后作证交读数和波形即可，第一屏写进“余量够”一行并注明判定程序记未判定、原因是什么，不算合格，也不进“还没有结论”，附录照抄判定程序的原话留给二档复核；其余（改电路后没重跑、仿真没跑完、测试条件或取样不对、原题条款没对应、时间压缩的估算）仍算“还没有结论”，不算合格；读数超出要求而判定程序还没下结论的，也列在“还没有结论”里并写明读数是怎么取的，不算不合格。表里“判定”和“余量”分两栏。最后一次改电路之前读的、之后没重跑的读数，表里标“改前读的，没有重跑”，不计入合格。“还没有结论的”按原因分开列：改电路后没重跑、仿真没跑完（求解中断、超时、超出预算）、缺器件或实物数据、精度复核没过或没做、测试条件或取样不对、其他，表里“判定”一栏也写上原因；分类只读判定程序自己的说明，不改判定。“这版电路”按电路本身认：改了又改回去（例如给定先改成七档再改回 36 V），改回后的电路和之前那次是同一版，之前那次的读数照样算数。换过搭法的测台（零件或内阻换过，例如电源的 120 mΩ 内阻挪进电路成了输入电感的电阻）上读的旧读数，只要这版电路已在新测台上重跑同一指标、同一工况，就列进附录“旧测台的读数”，不算待重跑；同一测台换个设定（电容组 2.2 F 和 2.8 F、接入时刻不同）仍算要重跑的条件。
   g. 元件值用元件名和工程单位（`Cport 470 nF → 22 µF`，`Dfree 导通电阻 3 mΩ → 1.31 mΩ`），四位有效数字；开关时序写成“60.4 ms 合上”“一直合着”。
   h. 详细说明、逐项读数、全部修改记录、改动后没有重跑的清单、文件路径、设计编号、报告校验值和页面编号都在附录文件里。把 `show_owner` 和 `figures_to_show` 里的图给用户看；附录不要贴给用户，用户要核对时再给。
   i. 同一个被测条件写成 `20m` 和 `0.02` 算同一个条件，同一个元件值写成两种写法不算修改。

6、开关级局部复跑的接续点。`compare_models` 从平均模型保存的状态接着跑开关级电路，只有开关级才有的储能元件（吸收电容、开关的输出电容）在接续点从 0 起步。返回值里的 `restart` 写明接续时刻、到读数窗口之前跑了多少个开关周期（`lead_periods`）、哪些元件从 0 起步（`zero_started`）。不足 100 个开关周期时 `settled` 为 `false`，窗口里的尖峰和越界读数不可信，要加大 `lead_s` 重跑。够 100 个周期时，也先把 `lead_s` 加大一倍重跑一次，尖峰还在、幅度不变，再据此改电路。100 个周期是针对吸收电容这类快状态的经验数，不说明输出滤波、环路这些慢状态已经回到接续前的轨迹；这一段只是提醒，不进判定。充电电流、输入电流按绝对值判：最大绝对值出现在负方向时，读数的说明里同时给出负方向和正方向的最大值，题目只限一个方向时先核对电流通道的正方向。

### 模态图

1、`identify_modes(candidate_id)` 按这条电路现在的工况仿真，读每个支路在最后一个开关周期的电流，得到有哪几种导通状态、各占周期多少、电流走哪条回路。返回 `figure`（全部模态合成一张，(a)(b)(c) 编号，SVG、PDF、PNG）和 `modes`（每种一项：标题、导通的器件、`share_of_period`、回路、单张图路径）。

2、能画的电路：开环 PWM；闭环时控制输出用开关模型（`model` 为 `switching`），包括 PWM、峰值电流、移相和变频。平均模型、滞环或由控制器直接给通断信号的开关、IGBT、交流源和三相电路会被拒绝，并写明原因。设计用的是平均模型时，保留原工程，在副本里把对应 `closed_loop.outputs` 的 `model` 改为 `switching`，核对开关绑定、频率和仿真步长，再运行 `identify_modes`。只有外部平均模型、没有开关电路或驱动时，先补齐，或在出图清单里写“不出模态图：原因”。

3、要等电路稳下来才能画。程序核对末尾八个周期的电流、电压和开关时刻是否重复。不重复时不出图，原因里写哪一路漂了多少、允许多少，或者哪一路是数值振荡、该改哪个仿真参数。这八个周期之后直到仿真结束，每只开关还要照同样的节拍动作；保护刚动作、使能刚关断或开始跳周期时会拒绝，并写明从哪一刻起不对。想画停机前的模态，把仿真停在动作之前再识别。

4、图上只放占得住时间的状态。导通的器件相同、但绕组平均电流的方向（正、负或接近零）不同，并且占到周期 5% 以上时，分成两个模态。很短的换流过程不单独出图，占比写在 `notes`，逐段记录在 `mode_analysis.candidates`。某个模态带 `notes` 时要看一眼，它说的是哪条支路有电流但图上没有画出来。

5、同一条电路在不同负载下模态可能不同，例如反激在轻载时多一段“开关和二极管都不导通”。图注里写明输入电压和负载。

6、`modes_candidate_id` 是写入了这些模态的新候选，原候选不变。改标题或回路时改它的 `modes`；要和别的图排在一起时，在 `figure.compositions` 里加一个 `kind` 为 `modes` 的面板。标题语言随图中文字，也可用 `language` 指定 `zh` 或 `en`。

### 论文用图和参考图的画法

`draw_in_style` 画三种论文用图。不需要样图：不写 `style`（或写 `"house"`）就用程序自带的画法，也就是浅色块、圆角、没有黑边、每个测量量一种颜色。想把主电路和控制画成一张图，直接看下面第 5 条 b 和第 10 条，第 2 到第 4 条可以跳过。

用户给一张论文图，说“照这张图的样子画”时，先用 `read_figure_style` 读它的画法。样图只提供画法：线宽、颜色各代表什么、停用器件淡到什么程度、箭头、色块、字体、坐标轴。电路、控制器、模态和波形全部来自工程和仿真记录，样图里的电路和数值进不了成图。

1、三种图（`figure`）：

a. `modes`：各个工作模态的电流路径。电流可以压在导线上画成粗线（到电容两极板处断开，不会看成短接），可以在导线旁边另画一条，也可以让导通的导线自己变色；开关旁边可以单独画出体二极管和结电容。

b. `system`：主电路和控制器画在同一张图里。每个测量量从传感器连到用它的方块，一路一种颜色；驱动线从控制器连到驱动框。只要主电路时在 `content` 里写 `control: false`，没有控制器的工程也能画。

c. `waves`：示意波形。从仿真记录里取一到三个开关周期，竖线标开关时刻，可以并排放最多六个工况。

2、有样图时先看样图：`read_figure_style(path, figure=…)`。`path` 是工作目录里的 PNG、JPEG 或 PDF；一页里有几张图时用 `crop` 裁出一张；图片要给 `width_cm`（印在纸上的宽度，IEEE 单栏 8.8、双栏 18.1），PDF 按页面尺寸换算。返回图片和 `style_guide`，后者列出画法表的每一项、可填的值和怎么从图上读。

3、再量：颜色、线宽、虚线和字号用眼睛看不准。对同一张图再调用一次，`spots` 里给出要量的小方框（每框只圈一样东西：一段普通导线、一段电流路径、一条停用的线、框的一条边、一个大写字母）。返回底色、墨色（`#rrggbb`）、线宽（pt）、虚线类型和字号。

3-1、一张参考图带出整套图。先不写 `figure` 调用一次，`classify` 列出各类图怎么分辨；认出参考图里有哪几类以后，逐类带 `figure` 再读。画法表的 `seen` 写认出的几类，`shared` 写它们共用的颜色、线宽、圆角和底色，再用 `apply_style_preset` 交给整个工程。

a. `seen` 里的那几类图照参考图画，其余的图保持平时的画法，只换成参考图的颜色和形状，包括数据图、三维图和场景图。

b. 参考图本身是总览图时，`seen` 写 `overview`，版面写在 `page` 一节：`waves`（波形在右、左、下）、`per_row`（一行几幅）、`control`（控制在下面或右边）、`zones`（分区框）、`fill`、`border`、`corner_mm`、`title`、`letters` 等。只照搬版面和配色；分区之间的箭头、图标和深色底不画，深色底会换成同色相的浅色。

4、写画法表，只填读到的项，其余用默认值；`source` 写明论文、图号和地址。[示例画法表](../examples/drawing_style/three_figures.style.json)是本项目自拟的，三种图共用一份。样图把电感和变压器绕组画成实心黑块、变压器衬灰底、旁边有功率流箭头时，参考[另一份示例](../examples/drawing_style/solid_magnetics.style.json)：`circuit.coils: "block"`、`circuit.core`（两条线、一条虚线或不画）、`circuit.transformer_fill`，以及 `flow` 一组（箭头的颜色、粗细和字放在哪里）。存在工作目录里的画法表可以直接写 `style: {"path": "x.style.json"}`。

5、出图：`draw_in_style(candidate_id, figure, name, style=…, content=…)`。`style` 是上面写的画法表，没有样图就不写。`content` 只选内容，不能写电路和数值：

a. `modes`：`modes` 选哪几个模态和次序，`titles` 改标题，`commutation: true` 加上换流过程。回路是手写的时候，同时给 `record`（仿真记录）和 `spans`（每个模态对应的时间段），程序会把电流方向和驱动逐个和仿真比对。

b. `system`：`frames` 写 `[{title, parts: [器件编号]}]`，指定哪些器件放进同一个色块或虚线框；不写时按程序认出的功能级分。`arrangement` 写每个控制方块、驱动框和连线摆在哪里，把主电路和控制排成一张图。论文用图要写 `arrangement`，做法见下面第 10 条；不写时程序把工程里的控制图放在主电路下面，只适合先看一眼。
   i. `flows`：功率流箭头，`[{from: 器件.引脚, to: 器件.引脚, side, text, by, color}]`，后三项可以不写。箭头和这两个引脚平行，方向从 `from` 到 `to`，画在 `side` 那一侧（`above`、`below`、`left`、`right`）离导线最近的空位，不压器件、文字、分级框和控制部分；没有空位就拒绝。方向和文字是调用时写的，程序没有和仿真核对，`notes` 会写明，要转告用户。
   ii. `control: false`：只画主电路，同样可以加分级框、灰底和功率流箭头。这时用 `circuit: {open, redraw}` 拉开或重摆主电路，写法和 `arrangement.circuit` 一样。
   iii. 分级框的边压到器件名、器件或变压器的灰底时，程序先把边挪到旁边的空处，没有空处就把那一列拉开一点；图纸不够宽时按原来的位置画，或者拒绝并写明是哪一处。

c. `waves`：`panels` 写每个工况的记录和取样窗，`rows` 写每一行放哪些曲线、驱动或导通区间，`period` 写以哪一路驱动的上升沿作周期起点。标题里的频率和平均值写 `{fs}`、`{mean:通道名}`，由程序从记录里算。

6、画完自动核对。程序读回成图上的线，和工程逐项比较，`checks` 写明每项比了多少处：主电路接线逐引脚、控制连线、测量点位置、两端的名称、驱动对象、每条电流路径的方向、曲线与仿真记录。有一处不一致就不出图，并写明是哪一处。

7、走线（没有写 `arrangement` 时）。`system` 里测量量和驱动线少而直时才连线；全部连线要交叉或绕行超过 3 处时，改为两端写同一个名称、同一种颜色，不连线，驱动框移到控制图旁边，一路一行。`signals.link` 可以指定 `line`（一定连线）或 `name`（一定写名称），默认 `auto`。写名称要求控制图里每个量有自己的名称；同一个名称指两个量、连线又要交叉或绕行超过 25 处时不出图，并写明该改哪里。`modes` 里画在导线旁边的电流路径会绕开栅极、极板、器件名和别的回路，器件名挡路时把器件名挪开，原位附近放不下才垫白底。

8、看返回的图，和样图对照，改画法表再画。`notes` 要如实告诉用户，常见的有：“没有和仿真核对电流方向”“还没有完全稳定，图上这个周期不能当稳态”“控制框里的字按几 pt 印”。快速筛查的记录会在图上印“快速筛查，未验收”，拿它核对电流方向的模态图也一样。

9、文件写到 `agent-output/style-figures/<name>/`：PDF、SVG、PNG、画法表和一份收据（工程版本、用了哪几份记录及其 SHA256、核对结果）；要 TeX 时在 `formats` 里加 `tex`。示意波形另存每个工况画图用的那几个周期的数据。同一份画法表可以用在别的电路上。样图留在原处，成图和收据里都没有它；对外发表时，借用了哪篇论文的画法由作者决定是否致谢。

10、把主电路和控制排成一张图（`content.arrangement`）。工程里的控制图是按计算次序排的，直接贴在主电路下面，测量线和驱动线会交叉、绕行。论文里的图是一起排的：方块放在它要接的那一处下面，信号朝主电路的方向走。位置由你来定，线由程序画并核对。

a. 先量：`content={"frames": [...], "arrangement": "measure"}`，不出图。返回 `canvas`，单位 cm，x 从图的左边算，y 向上，主电路下沿是 0，控制部分在 y < 0。里面有每个框和器件引脚的位置、每个测量量可以在哪几段导线上取（`measured`；`straight_down` 是能直着往下走出主电路的 x 范围，空着时 `open_first` 写明先在哪一列拉开多少）、每个方块的尺寸、接线点和正负号（`blocks`）、哪些信号从哪里到哪里（`signals`）、每个驱动输出管哪些开关、驱动框至少多大（`outputs`）。同一份答案里还有 `how_to_arrange`（下面 b 到 d 的要点）和一个别的电路的例子，看不到本文件的客户端照它做即可。要加宽主电路或去掉图上另写的文字，用 `{"measure": true, "circuit": {...}, "texts": {...}}` 再量一次。

b. 再定版面。先看样图里主环路往哪边走、保护放哪里、驱动框在哪里，照这个次序摆。几条经验：
   i. 驱动框放在它驱动的桥臂正下方，调制方块放在驱动框下面，箭头朝上。
   ii. 读输出电压的误差点放在输出端下方，主环路从右往左走（方块写 `flow: "left"`），这样测量线一条直线就到。
   iii. 三相的坐标变换放在电流、电压测量点正下方，几条测量线平行下来。
   iv. 每条线最多拐两个弯。先摆信号多的方块，再摆常数和给定值。

c. 写 `arrangement`。坐标可以写数字，也可以写要对齐的东西，例如 `"S7"`（器件）、`"S7.d+0.3"`（引脚）、`"pi-1.2"`（方块）、`"cmp.w+0.42"`（方块的接线点）、`"PFC stage.left-0.2"`（框的边，另有 `right`、`middle`、`top`、`bottom`）、`"circuit.right+0.5"`。能写对齐关系就不写数字，改一处其余跟着走。
   i. `blocks`：每个控制方块 `[x, y]`，或 `{at, size, flow, faces, flip, label, text, caption}`。`flow` 是信号走向（`right`、`left`、`up`、`down`）。`faces: {"w": "s"}` 把一条边上的接线换到另一条边，`{"w-0.4": "s"}` 只换一个接线点。`flip` 把一条边上几个接线点的次序倒过来。`label` 是说明文字放在哪一侧。
   ii. `drivers`：每个驱动框 `{at, size, inputs: {驱动输出: 进入的边}}`。框里的文字由程序按死区和调制方式写。线从哪里引出由工程决定，`canvas.outputs` 的 `from` 写明是哪个接线点：峰值电流控制是触发器的 Q，滞环控制是滞环方块，这两种控制的输出名指的是给出电流指令的方块，不是线的起点。
   iii. `via`：某条线的途经点，键是线的终点（如 `"ev.s"`、`"drive:pwm"`）。只写拐弯的点，进出方块的最后一个拐角可以不写；一个信号分几支时，后写的那支第一个点是分出来的地方；`[]` 是直着连。没写的由程序走线。
   iv. `circuit`：`open: [{right_of: 器件, by: cm}]` 在某一列右边拉开；`from`、`to` 是主电路的左右边界；`redraw: {parts: {器件: {pins: {引脚: [x, y]}, label_pos}}, wires, hops}` 把主电路重新摆放，接线逐引脚核对，改了连接就不出图。
   v. `merge`：几个方块画成一个框 `{名字: {blocks, text, at, size, ports: {接线点: 边}}}`，例如四路保护的锁存和重试延时。接在同一条边上、没写偏移的几根线由程序错开，次序照它们从哪里来、到哪里去排。调制方块并进框里以后可以直接接驱动框：`drivers` 的 `inputs` 仍写驱动输出的名字，`ports` 里写它从框的哪一边出来（例如 `"pwm.e": "n"`）。`trips`：保护锁存到驱动框的关断线 `[{from, port, to, label}]`。
   v-1. 控制图里用同名标签断开的长线（标签的 `reads` 写着它读哪个端口），在整张图里直接画成从那个端口来的线，标签不用摆；`measure` 的答案在 `net_labels_drawn_as_lines` 里列出是哪些。
   vi. `sensors` 指定测量点（电流的圆圈压在器件上时会拒绝，并给出最近的空位），`labels` 指定名称的位置，`colors` 改某个信号的颜色，`say` 给工程里没有名称的信号写名称，`names` 列出只写名称、不连线的测量量，`texts` 移动或去掉主电路上另写的文字，`panels` 画控制分区。

d. 画出来先看图，再改。方块重叠、线从方块或文字上穿过、主电路的导线从控制方块后面穿过、指定位置的名称压在线上、线头几乎碰到别的线、箭头放不下，程序都会拒绝并写明位置。没有被拒绝也要看：间距是否均匀、有没有多余的拐弯、同类方块是否对齐。一般改两三次。

e. 哪些可以自己写，哪些不行。`text`（方块里的文字）、`caption`（旁边的说明）、`merge` 的文字和 `say` 的名称可以按样图的习惯写，`notes` 会逐条列出“调用时写的”和工程里原来的写法，要转告用户。工程里是数字的地方只能换词头，不能换数也不能换单位：65000 可以写 65 kHz，8 A 可以写 8000 mA，不能写 60 kHz 或 8 V；取舍只到写出的最后一位（311.13 V 可以写 311 V，8 A 不能写 8.03 A）。`trips` 的 `label` 也算调用时写的。方块、连线、正负号、端口名（锁存的 S、R）、测量点和驱动对象照工程核对，不一致不出图；同一个驱动框的输入和箭头左右次序相反，或者一个箭头把几路输出的开关拆开拼在一起（S1 和 S4、S3 和 S2），也不出图。工程里有保护、图上没有画关断线的，`notes` 按保护逐个列出它关断哪几路输出。

f. 例子在 [examples/drawing_style/arrangements](../examples/drawing_style/arrangements)：单相转三相（`pfc_inverter_bench`）、LLC、双有源桥、三相并网逆变、带预充电的 Buck、电机矢量控制、构网型逆变器的下垂控制（`gfm_droop`，把八个功率运算方块并成一个框），配 [虚线分级框的画法表](../examples/drawing_style/dashed_frames.style.json)。文件里就是 `content`，可以直接传入，再照自己的电路改。

11、画不了的会直接拒绝并说明原因：

a. 带模块的图，先在编辑器里解散成普通器件。

b. 控制器里有 C 代码方块，图上只能画成一个黑框。

c. 别的电路的仿真记录。接线相同、只是参数、给定值、死区或保护定值改过时照样出图，`notes` 逐项写明哪一项和当前工程不同。图上用到的测量通道换了器件或换了两端（名称没变）时拒绝，写明现在量哪里、记录里量的是哪里。

d. 超过十六个模态，或超过六个工况。

e. 斜着画的开关要单独画二极管和结电容时，先把它转成横的或竖的。

### 自己画场景图

场景图是论文的图 1：电网、电池、汽车、风机这些真实设备站在一条地面线上，旁边把本文的变换器放大画成符号，功率路径用颜色标出。这张图由外部助手自己写坐标表来画，程序排成矢量图并检查，不调用图像生成服务，不收费。

1、先看说明：`scene_figure_guide()` 返回画法要点、坐标表的每个字段、现成零件（电杆、电池柜、充电桩、电动汽车、开关变换器、二极管整流、电容、绕组、磁芯、端子、电网和电池标志）的尺寸和接线点、一份完整例子，附一张零件图。

2、写坐标表。所有位置是印在纸上的毫米数，单栏宽 88.9。建议存成工作目录里的 `x.scene.json`，用 `scene: {"path": "x.scene.json"}` 传，改起来方便。

a. 设备和符号：`{"part": "ev_charger", "id": "charger", "at": [36, "ground"], "height": 18}`。没有现成的设备就在 `parts` 里用路径、矩形和圆自己画；画好的零件存成文件，下次用 `libraries` 读进来。例子见 [风电制氢](../examples/scene_figures/wind_hydrogen.scene.json) 和它的[零件](../examples/scene_figures/wind_hydrogen.parts.json)。

b. 导线和电缆：`wire` 的端点写成 `"编号.接线点"`，设备挪动时导线跟着走。

c. 功率带：`flow` 只写功率、起止节点和出处，宽度和印出来的功率由程序算。

d. 数字：图上每个带单位的数都要在 `numbers` 里写出处，没有出处不能出成图。一个数连同单位要写完整：`1500 V`、`1.5 V`、`36–48 V`、`$1.2\times10^{3}$ V` 都认；`1,5 V`、`1/4 W`、`4k7 Ω`、`Phase 3, 48 V` 这类能读成两种意思的会要求改写。复合单位写成 `5 V/µs`、`3 A/mm²`、`5 kW/phase`，斜杠两边有没有空格都行；单位后面还跟着看不懂的内容（`3 kW h`、`5 V/(m·s)`）也要求改写，不会当成 3 kW 或 5 V。范围整个写出处，只写 `48 V` 的出处不能代替 `36–48 V`。没带单位的数在 `notes` 里提醒，不核对。

3、画图：`draw_scene_figure(scene, name)` 返回图片和三份清单。

a. `problems` 必须改，不改完不能出成图：文字压线、压字、被盖住或出界；线头离该接的地方差一点；某个节点的功率进出对不上；数字没有出处；两种功率颜色在黑白打印里分不开。

b. `loose_ends` 是两头悬空的线，`connections` 写明每根线接到哪里、从谁身上穿过。程序不知道你要画的是哪个电路，接线对不对要自己拿主电路逐条对照。

c. 没有 `problems` 不等于画得好。先看整张，再用 `zoom: [x, y, 宽, 高]` 逐块放大，用 `mono=true` 看黑白效果，改比例、间距和拥挤的地方，一般两三轮。

4、出成图：加 `final=true`，在 `agent-output/scene-figures/<name>/` 里写 PDF、SVG、PNG、坐标表和收据（数字的出处、连接清单、每个文件的 SHA256）。同名时另开一个文件夹，不覆盖旧图。需要 TeX 时在 `formats` 里加 `tex`。

5、告诉用户两件事：图里省掉了哪些真实器件；这张图是语言模型写坐标、程序排版的，不是生成的图片，投稿时要不要声明由作者按期刊要求决定。

6、只有用户点名要生成图片时，才用论文场景插图 MCP（`python -m circuit_drawer.artwork_mcp`，单独启动）的 `generate_artwork`，并传 `owner_asked=true`。

7、放进论文初稿：把收据传给 `compose_paper_draft` 的 `figures`，它就是图 1，图上的数会和稿子里的数逐个比。规则见“论文初稿”g-1。

8、限制：编辑器里还没有入口。

### 仿真提交前的检查

仿真开跑前先核对下面几项，写错的当场拒绝，不启动求解器：

1. 单次仿真（`simulate_candidate`，前台和后台相同）。一次列出全部问题，每条写明能用的数值，改完一次就能过。
   a. `signals` 和 `power_quality` 里的通道名要能对上测点；对不上的全部列出，并给出实际通道名。
   b. 取样区间 `window` 要在仿真时间以内。
   c. 细记录段的起点要是 `step` 的整数倍，时长要是 `fine_step` 的整数倍。给出的起点只会提前，结束时间只会延后，不会截掉想看的一段。
   d. 开关电路的采样间隔和 `max_step` 太粗时，写明这路开关最多能取多大。
   e. 积分步数、记录行数超过上限时一起列出。
2. 后台提交的单次仿真在返回里带 `run_plan`：积分约多少步、前段和细记录段各多少点、预计多少分钟。本工作区跑过这个电路时按实测速度估，没跑过时按一般速度估，可能差几倍，`estimate_from` 写明是哪一种。
3. 恢复时间的记录够不够长。带工况编号的恢复时间从越过实测斜坡中点的第一个记录点起算，规定了观察时长（`hold`）的要看满这段时长，没有规定的要看满限值再加限值的一半。工况的 `duration` 只按斜坡起点算时，记录会差半个斜坡，跑完读不出结论。
   a. `run_design_cases` 的预览、后台提交的返回和 `design_review` 的返回里，`short_records` 列出差的行，写明要加长到多少毫秒。按这批仿真实际用的记录间隔推算；中点正好落在记录点上、差一个采样就变结论的，写“可能不足”。断电、复电按接点自己的切换中点算。这一项只提示，不拦截。
   b. 批量跑完后，只对仍未判定的行再提示一次。
   c. 计时口径和判定没有改。`duration` 是工况的一部分，在方案页确认之前改最省事。
   d. 后面还有别的事件时，观察到下一个事件为止，不提示；按周期取窗的行另有核对。

### 磁件损耗先找到来源

1、指标表要求效率时，每个电感和变压器的磁芯损耗、铜损都要有来源，否则效率估算不完整，只能报“待实测”。电路里的串联电阻只算直流铜损，交流铜损也要有来源。`design_review` 在仿真之前就逐个查，缺的列进清单项“磁件损耗来源”，方案页照样列出。没有效率指标，或电路里没有磁件时，不出这一项。

2、电感有三条路，选一条。
   a. `choose_parts` 选能算损耗的磁芯。选出的设计绑定在电路上（`parts.power_file`），电感量没有改过就算有来源。
   b. 用厂家的损耗计算器，按本设计的开关频率、直流电流和纹波电流算一次，写进 `design_review(..., losses=[...])`。格式和 `efficiency_estimate` 的 `losses` 相同，`category` 写 `core` 或 `copper`，`ref` 写电感编号，`basis` 写出处和计算条件。之后电感量、匝比改了，或电路里任何一个开关、控制器输出的频率改了（两级电路两种频率时，分不清磁件属于哪一级，所以哪一级改都算），这条就不再算数，清单项写明改了什么，要重新算。效率核算时把同一份 `losses` 交给 `efficiency_estimate`。
   c. 换一个厂家给损耗数据的型号。

2a、变压器不能用 `choose_parts` 自动选。用 `design_magnetics` 按仿真波形选磁芯和绕组，把算出的磁芯损耗和绕组铜损填进 `losses`；或由厂家按本设计的频率、伏秒和绕组电流给出；或换一个有损耗数据的变压器。

2b、绑定的器件文件按效率核算的同一套规则查：文件缺 `format`、`source`，或某一项缺 `watts`、`name`、`basis`，都不算来源，清单项点名文件、第几项和器件。

3、清单项里还写明按效率设计目标全部损耗最多多少瓦，磁件的损耗从这里面出。

4、效率核算里仍缺磁芯损耗时，结论不变（`complete=false`），`budget.magnetic` 另外给出两个数：到设计余量线、到限值各还能容纳多少瓦，折合这几只磁件共同的 Q 是多少。没有写 `minimum` 时，用评审过的指标表里的效率下限。
   a. Q = 2πf·L·I²／损耗。f 是开关频率，I 是逐个开关周期去掉平均值后的纹波有效值，工频包络不计入。几个电感都缺时，按它们的 Q 相同来算，只供比较：要看的是各只损耗加起来有没有超过上面的瓦数，一只低于这个数、另一只高于它，合计仍可能放得下，不能单凭它排除某个型号。
   b. 厂家的 Q 多是小信号值，测试频率、直流偏置和纹波与本设计不同，不能当损耗来源，仍要拿到损耗数据。
   c. 图上写给各个开关的频率要全部相同，窗口里也确实都按这个频率开关、不跳周期，才折合 Q。频率不止一种（两路只差 2 % 也算）、会变、图里没写，或有跳周期时，只给瓦数。

### 改版后核对旧读数

1、用 `inspect_candidate(candidate_id)` 看指定候选的 `evidence`。用 `checkpoint(stage="results", action="status")` 看工作区的 `tally.evidence`。查看其他候选不会切换当前电路。退出前请用 `save_candidate` 保存要继续使用的版本。

2、`current` 表示电路与最近一次仿真的设计相符。是否合格仍看每项的冻结判定。挪标签、换颜色、把 `68u` 改写成 `0.000068` 都可以沿用读数。台架声明的负载和储能元件仍按不同工况分别记录。

3、改电感、接线、器件模型、非台架器件的触发或起始延迟、控制器增益、测点接法或用途后，`stale` 表示旧读数待复核。`changed` 列出变更，`affected` 列出要核对的工况和读数。旧结果页和关联图单保留作历史记录，不能拿旧页面编号批准新版。源文件或外部控制表无法读取时，先恢复文件再核对。

   从整表创建候选时，工作区根据器件位号集合跟踪改版。位号不变、器件种类改变时，旧读数也会标为待复核。若增删了器件或改了位号，请用 `base_candidate_id` 指明原候选。两张独立的图若所有位号都一样，请分工作区保存。单独仿真带关联电路的控制图时，会记录当次控制图，并在复核时重读关联电路。

   只增加未接入台架判读、控制或保护的观察通道，可以沿用已有读数。要拿到新增通道的波形仍须运行仿真。删除或改接原有测点、让新测点参与台架判读或闭环控制，都要复核。旧日志若只记有全部测点的合并摘要，一次添加多个测点时可能仍提示待复核。

4、用改过的候选运行 `run_design_cases`，在 `change_note` 写明改动原因。只重跑部分工况时，`partial` 表示仍有旧读数待复核。结果页保留这些数值，标出改前条件，留空当前余量。重跑完再提交新版结果页。

5、本功能随仿真记录保存来源。旧日志若没有来源信息，工具只能核对当时记下的设计值。再次运行后才能持续核对磁盘上的工程文件和外部控制器。

### 改完设计先快速筛查

1、先筛最紧的工况，再跑整张表。改了电路或控制器，整张表的每个工况都要重跑，还要各做一遍步长减半复核。先调用 `run_design_cases(candidate_id=…, path="design.spec.json", cases=["case4"], screen=true, fine_step=1e-8)`，只跑点名的工况，几分钟就知道有没有超线。方案页点头后，`checkpoint` 的 `next_step` 直接给出这条调用：按 `tightest` 写的几项选好工况（最多三个，同一项优先取负载最重、输入电压最低的），并按开关周期的千分之一给出 `fine_step`。不写 `cases` 会被拒绝，说明里也列出先筛哪几个。

2、每个工况做两件事。
   a. 按电路自己的步长跑一遍，在短窗起点存下整机状态。
   b. 从存下的状态用 `fine_step` 重算几段短窗：每个事件前 2 个到后 20 个开关周期、工况末尾 20 个周期，以及每项读数离限值最近的时刻前后各 10 个周期。接续后的第一个周期不用。读数出在新的时刻，就再补一两轮。预计很长的开关工况照整批的两段跑：平均模型跑全程，开关短窗的第二遍用 `fine_step`。`fine_step` 不细于原步长的一半时，短窗改用原步长的一半，`note` 会写明：同一份记录不和自己比。`windows_at={"case4": [0.0123]}` 可以多加短窗，`preview=true` 先看短窗、行数和时间。

3、每项读数只有三种说法，没有“合格”。
   a. `超线`：超出限值，按 `knobs` 改设计后再筛。只有细步长读到超出时，工具会把细步长再减半核一段，读数稳得住才这样写。
   b. `余量够`：离限值的距离不小于设计余量，而且原步长和细步长的差别比剩下的余量小。峰值和纹波还要求细步长不粗于开关周期的 1/500，更粗时两档步长都可能漏掉换流尖峰，只写 `待验证`，`why` 给出该用的步长。
   c. `待验证`：余量不够、步长没稳住、短窗核不了，或判定程序本来就缺依据。`why` 写明是哪一种。

4、短窗核不了的，留给整张表。
   a. 频率、THD 和功率因数一律写 `待验证`，读数照列。
   b. 短窗从原步长的状态接着算，看不到更早阶段由粗步长累积的误差。
   c. 尖峰比 `fine_step` 还窄时读数不作数，换更细的再筛。每个工况的短窗合计最多 100 万行，超出时会写明 `fine_step` 至少取多少。
   d. 调整率要各扫描工况一起比，缺哪几个会写出来。

5、筛查不是验收证据。波形和报告放在 `screen-…` 文件夹（`screen.json`、`screen.md`），整批运行不会拿它当已有记录。`measure_waveform` 读它不会给合格，也不能列进结果页，把它写成 `half_step_path` 会被拒收；`plan_evidence`、`export_harmonic_figure`、`check_device_meter`、`check_setpoint_sweep`、`recheck_half_step`、`extend_run`、`check_steady`、`compare_models` 和结果检查点都会拒收，导入别的工程或复制到别处也一样。`export_waveform_figure` 可以拿它出图，图上印“快速筛查，未验收”，图放在这次筛查的文件夹里；交卷用的图等整张表跑过后再从正式记录导出。设计日志另记一条筛查，写明改了什么、为什么（`change_note`）和同一项改前改后的读数；之后交整张表时没写 `change_note` 的，沿用筛查时写过的原因。`cleanup_outputs` 会把它的大波形换成概貌，读数和标注图保留。

6、筛查不和 `debug_events`、`step_tolerance`、`averaged_max_step`、`two_stage=false` 一起用。长工况可加 `background=true`。

### 调试直流工况的输入电流峰值

1、想知道断电、重接或切换负载时有没有漏掉输入电流尖峰，先用 `run_design_cases(candidate_id=…, path="design.spec.json", cases=["case4"], debug_events=true, preview=true)`。只选一项，工况编号取自自己的指标表。`edges` 列出实际网表中电压源和电流源的变化时刻，包括台架自身的动作。`plan` 是拟用的分段和步长。预览不启动求解器。命令行等价用法是 `circuit-drawer spec-debug circuit.json design.spec.json --case case4 --preview`。

2、确认后去掉 `preview` 或 `--preview`，长工况可用 `background=true`。适用于未缩时的直流平均模型或直流电路，`bench.probes.input_current` 要绑定单路瞬时电流。调试从零算到工况结束，保留原排程分界，平稳长段最多放宽至原步长的五倍，上限 1 ms。首尾、切换前后及较晚的最后一次变化之后保留原分辨率或加密。每个斜坡至少分十步，随后把记录步长和最大积分步长都减半再跑一遍。

3、`base.peaks` 和 `half.peaks` 的第一项是全程，后面逐项对应 `edges` 的 `window_s`。`native_A` 取求解器原始点，`sample_A` 取记录点，保留绝对值最大处的符号和时刻。它们用于查漏峰。指标本身的读法仍按指标表，查看 `readings` 中的两档读数和 `missing_evidence`。瞬时峰值与 1 ms 平均电流要分开看。

4、`route=original` 表示预览建议保留原排程，或实跑已从头按原排程复算。`reasons` 列明原因，复算读数在 `original`。没有可核实的变化、已有专用细窗或周期取证、加密超过步数上限等情况会保留原排程。两档原始峰值和记录峰值的极差超过最大绝对值的 2%、指标跨线、贴近非零限值的 0.1% 或步长复核不稳定时，也会复算。原排程的记录仍可能漏峰，需结合保留的疑点检查。取消或求解超时会停止调试。

5、这项操作只返回“待验证”的调试读数，不读写正式运行缓存，不更新设计结论，不保留整段波形。它不覆盖开关应力、完整器件损耗或实物测试。要留存波形和取得判定证据，请去掉 `debug_events`，按下节进行正式验证。

### 按冻结验收表取得判定证据

1、先把每一项列成“工况、测点及正方向、统计量、起止条件、限值”。保存同一版候选、器件参数和指标表的提交号或哈希，分别记录题面工况与附加验证。可以用 `run_design_cases(candidate_id=cid, path="requirements.spec.json", cases=["rated"])` 批跑已有条款。核对每行的 `coverage`、见证时刻、原始记录和 `step_check`。端点电压、电流、开关状态都从实际端口读取（三题共用规则第四节第 5、6 条）。

2、按指标选择模型和时间窗。“稳定”用连续三个窗口确认。稳态直流窗口各含整数个开关周期且至少 20 ms，交流窗口含整数个实测基波周期。三个统计量的两两差均小于该项允差的十分之一；单侧限值取最近一个窗口读数到界限距离的十分之一，多路取离界限最近的一路（2026-11-28 修订）。从第三窗结束起，才开始计条款规定的等待时间。

| 指标 | 模型和测点 | 取样与计算 |
|---|---|---|
| 超级电容的充电、断电与削峰 | 充电电流取储能端口正向瞬时峰值，母线取电子负载端电压（逐点判时通道写 `period_avg:`，见下面第 8 条）。用真实开关记录接入、使能和输入通断沿。几秒至几十秒的慢段可用已校核偏差的平均模型 | 容量取 2.2 F 和 2.8 F，均串 20 mΩ ESR。两种启动分别从接入沿、使能沿看到 35 s，取电流正峰、母线和电容端电压极值以及充满后持续入带的起点。断电从自然充满的整机状态续跑，观察至断电后 100 ms 确定恢复时刻，再从恢复时刻量足 3 s。拔插两沿相隔 1 s，查断电至重接、重接至随后 100 ms 两段。削峰保留至少 8 s 的 2 A 前史，连续观察 100 s 的 20 次阶跃，逐点查电容电压、母线入带并保持到下一阶跃的时刻，输入电流取后向 1 ms 滑动平均（超级电容基本 1、2 和发挥 1、4）。削峰这类长工况交给 `run_design_cases` 时自动两段跑（第 10a 条），不必自己把整个工况换成开关级。 |
| 超级电容独立供电的母线 | 由自然充满状态断开输入，确认实际输入开关断开、装置已稳定只靠电容供电。用逐开关模型或已校核偏差的慢模型 | 两种容量各在 1、3、5 A 下，取电容端电压首次降到 13 V 至首次降到 11 V 的整段，含两端。有纹波时以开关周期均值定位交越。逐点核对负载端母线 11.8～12.2 V，效率积分也取这个窗口（超级电容发挥 2、3）。 |
| 单相转三相的电压、电流、频率、调整率 | 稳态基波量可用经过同工况开关模型对照的慢模型。测负载端 AB、BC、CA 三个线电压和 A、B、C 三个线电流 | 稳态后取整数个**实测输出**基波周期且至少 100 ms，另以 200 ms 窗复查。各路算时间加权 RMS，频率取基波同向过零间周期数除以时长。30 Hz 时，负载扫 0.2、0.5、1.0、1.5、2.0 A，输入电压扫 31、33.5、36、38.5、41 V，逐线用最大最小之差除以该线的额定负载点或 36 V 点 RMS，再取三线最差值（单相转三相要求 1、5～7）。 |
| 总功率因数和线电压 THD | 用含实际调制与开关频率成分的模型，保留同步瞬时电压、电流 | 沿用交流额定工况同一窗。T 次级端口总 PF 为平均输入有功功率除以输入电压、电流 RMS 的乘积，另报基波位移因数。三条线电压各按实测频率分解，第 2～100 次的 RMS 平方和开根再除以基波 RMS，另报至 40 次和 20 kHz 的结果。核对频谱可分辨范围与工具实际窗界，保留原始数据（单相转三相要求 2、4）。读数用 `measure_waveform` 的 `power_factor`、`thd`（`harmonics=100`），见上文 7a。 |
| 三模块并联的稳态电压、分流误差与调整率 | 三模块均投入，测公共输入、负载端和每支路。原时间轴慢段可用已校核的平均模型 | 每点稳定后等待 5 s，取随后同一 1 s 内的均值。支路目标用实测总电流均值乘新比例所占份额。电压调整率在同一次运行依次施加 32、36、44 V，最高与最低输出电压均值之差除以 15 V，按百分数报告（三模块并联基本 (1)～(4)）。 |
| 并联满载纹波 | 9 A、1:1:1 的逐开关模型，采用有来源的器件参数和输出电容 ESR、ESL | 稳定后等待 5 s。负载端 UO 的 10 Hz 一阶高通与 20 MHz 一阶低通在窗前运行，连续取 10 ms 的峰峰值。窗内最大积分步长和最大记录间隔均 ≤10 ns。保留两处极值、滤波前史或已保存的滤波状态。参数有范围时取纹波上界（三模块并联发挥 (1)）。 |
| 并联负载阶跃、在线分流、过流与复位 | 事件前有实际运行，事件处用逐开关模型。测 IO、UO、I1～I3 和装置引出的 SEL、OC、RST。保护和复位各跑 Vmin 为 0.5 V、2 V 的电子负载 | 每次负载阶跃或分流切换前，在原工况稳定后至少等待 5 s。负载双向阶跃各做 10 µs 和 0.50 ms 的 10%～90% 转换，从实测 IO 首过 6 A 起看 50 ms。UO 用直流耦合加 20 MHz 低通。分流双向切换从 SEL 跳变量的 50% 起看 100 ms，用带前史的 1 ms 滑动平均查三路何时全部入带并保持。过流从 9 A 稳定 5 s 后按 1 A/s 升到 11.20 A，取 OC 首次 50% 上升沿前 10 ms 平均 IO，查沿后 20～200 ms 的 OC 和 IO 的 1 ms 滑动平均。若未出现 OC，负载设定到达 11.20 A 后继续观察 2 s，再按表判动作。动作后 200 ms 开始降至 3 A，从设定到位起检查 OC 连续保持高电平 100 ms，取 RST 50% 上升沿起的 200 ms，查 UO 和 1 ms 平均 IO 同时恢复并保持的最早时刻（三模块并联发挥 (2)～(6)）。 |
| 三题效率 | 日常用开关级 ngspice 与 `efficiency_estimate`，列明手册公式、工作温度和代入值。最终用本机含开关损耗的 PLECS 复核 | 分子、分母取同窗的瞬时功率积分或均值。超级电容在 1、3、5 A 分别从周期平均 Usc 首降 13 V 到首降 11 V，分母为 ∫Usc·(−Isc)dt，分子为 ∫Ubus·ILdt 加内部储能变化。交流在额定同一整周期窗取三相负载功率之和与 T 次级输入功率，将外接驱动、控制和辅助功率计入输入。并联满载稳定后连续运行 60 s，再取随后 1 s。并联器件结温按 40 °C 环温加损耗乘热阻估计；没有热估算时按表取 100 °C 的器件参数。逐项列管子导通、开关、二极管、铜损、磁芯和辅助用电，计清电端已含的损耗；有范围取效率下界（三题共用规则第四节第 4 条）。 |

3、慢段采用平均模型时，按验收表 README 第四节 3a 量偏差 δ（2026-11-27 修订）：两种模型的元件值、控制器参数逐项相同，初态、探头和统计口径相同；稳态量在两边各自判稳后取同样长度的一个窗口相比，不必用开关模型重跑整个长窗口，事件类的量要包含事件前稳态、事件和整个观察窗；一组只差一个设定量的工况，比最小和最大两端，两端用各自的 δ，中间工况用两端较大 δ 的 2 倍；加上 δ 后离界限不到允差十分之一的中间工况单独再比；多路、多相的量各路分别算或取最大的共用。同一个设计、同一种运行方式、同一个被判量已比过并留有记录的工况，重判时可以沿用。记录 δ 及其工况，判下限从读数减 δ，判上限给读数加 δ。电流峰值的 δ 包含开关纹波峰值。

3a、上表里的“稳定后等待 5 s”“至少等待 5 s”“稳定 5 s 后”“连续运行 60 s”是纯等待。按验收表 README 第四节 1c，四条都满足时可以从稳定时刻直接取样或施加事件：这段时间里原文没有要判的量；要判的统计量（事件项是事件前的 UO、IO、各支路电流）已按 1b 判稳，三个判稳窗口的总跨度不短于最慢控制环的一个穿越周期；软启动已结束，被跳过的时间里没有定时动作，模型带温度状态时温度也已稳定；E = 三个窗口里相邻两个之差的最大值 × 原文等待时长 ÷ 窗口长度，小于判稳门槛，并加在读数的不利方向上，结论不变。报告写明原文等待时长、实际等待时长和 E。有一条不满足就照原文等够。取样时长和观察窗口不缩短。

4、瞬时项的基准最大步长 ≤ 开关周期的 1/100，输出点不稀于求解点。并联纹波的积分步长和记录间隔均 ≤10 ns。局部复核时保持模型、激励和绝对时间不变，从原仿真在窗口前保存的整机状态续跑，只在读数窗口补半步长记录。启动项从 0 开始，跳变项保留事件前史。均值、RMS、积分及纹波须覆盖整个取样窗；峰值和逐点界限可定位到最差点附近。按冻结表另查穿越界限的时刻，核对 `restart_s`、`refined_s` 或 `compared_window_s` 的实际范围。批量 `run_design_cases` 的复核目前仍按整个工况运行。

从 `simulate_candidate` 的原始 CSV 调用 `measure_waveform`。它会使用已有复核记录，短窗口可自动补跑。若返回 `open` 并给出 `next_step`，按其中的 `arguments` 调用 `recheck_half_step`，再用原参数读一次。以下示例的通道及窗口需换成实际工况。

```python
run = simulate_candidate(candidate_id=cid, signals=["uab", "ia", "ib", "ic"],
                         window=[0.44, 0.66], step_check=True)
csv = next(f["path"] for f in run["files"] if f["path"].endswith("circuit.csv"))
args = dict(path=csv, signals=["ia", "ib", "ic"], statistic="rms", cycle_signal="uab",
            frequency_hz=60, expected_channels=3, window=[0.44, 0.66], minimum=1.95, maximum=2.05)
reading = measure_waveform(**args)
if reading.get("next_step", {}).get("tool") == "recheck_half_step":
    recheck_half_step(**reading["next_step"]["arguments"])
    reading = measure_waveform(**args)
```

4a、`measure_waveform` 只管读数和步长减半复核。需要严格复核时（用户要求，或某项改过设计仍贴着限值），把这些项交给 `plan_evidence`；余量够的项不必。`measure_waveform` 对本程序仿真出来的 CSV 会在结果里附 `formal_evidence`：说明正式判定还缺什么（稳态项的三窗判稳；平均模型记录与开关级的偏差 δ），并给出填好 `reading` 的 `plan_evidence` 调用，只需补上 `id` 和 `kind`。平均模型记录上读数在界内时，状态仍照读数写 `pass`，另加说明；余量不够或超限时 `next_step` 是 `change_design`（先改设计），缺步长减半复核时 `next_step` 仍是 `recheck_half_step`。`run_design_cases` 有未判定行时，报告的 `formal_evidence` 列出各工况的记录文件。

核对交付效率时调用 `plan_evidence(items=items, candidate_id=交付电路编号)`。用交付电路的编号，工作点的报告路径仍放在 `efficiency` 中。原步和半步都要与所选电路的功率级及控制器一致。负载、储能组和初值可随工况变化。功率器件、接线或控制器增益变更后，请用本版 `efficiency_estimate` 重新生成对应报告。

**只改损耗时不重跑仿真**

1、`efficiency_estimate`、`choose_parts`、`stress_table` 和 `design_magnetics` 都要读每个器件的电流、电压，各自要跑一次开关模型仿真。这次仿真的器件探针会存在输出目录的 `device-probes/` 里，电路、工况和求解设置没变时直接读回，几秒算完。

2、哪些改动不重跑：损耗表、器件数据文件、辅助供电、效率下限、读数窗口、储能电容清单、应力系数；`choose_parts` 换型号、结温、驱动、磁芯材料或 `inductor`；`worst_cases` 只跑新加的那几条。

3、哪些改动要重跑：电路元件、控制器、电源和负载、初态、步长、时长、容差、换了 ngspice 或仿真流程的版本。`choose_parts` 会把导通电阻和电感电阻写进新电路，所以换了型号后的新候选第一次核算效率仍要跑一次。这几个工具要的探针不完全相同，同一电路换一个工具第一次也要跑。

4、结果里的 `device_probes` 写明这次是读回（`reused=true`）还是重跑，当时求解用了多久；重跑时 `why` 列出和上次相比变了哪一类。求解中停过、换过步长或放宽过容差的，写在 `solver_notes`，读回时一样带着。读回前核对每个文件的摘要，缺失或改动过就重跑。效率、应力和损耗每次都重新计算，不沿用以前的结论。

5、这些记录合计最多占输出目录硬盘预算的四分之一（默认 10 GB）。放不下时先删最久没用的，正被某个调用读写的不删；还腾不出地方，这次的探针就只用一次不存，结果里写 `kept=false`。`cleanup_outputs` 清单里列为 `device_probes`，删掉只是下次多跑一次。

**先看效率差在哪里**

1、储能供电工况有电压下穿区间时，先看 `close_out` 中对应工况的 `port_energy`。工具核对批次网表和波形指纹，按两个下穿时刻分别插值电压、电流，按实际时间间隔积分。`storage_port_j` 是储能端送出的能量，`load_port_j` 是负载收到的能量。核对电源隔离、探针与正负方向。两端能量差还受内部储能变化影响，不能直接当作损耗。

2、按清单调用 `efficiency_estimate`。给出 `minimum=0.90` 后，`budget.remaining_w` 等于（输出功率加内部储能变化率）除以 0.90，再减去估算输入功率。它只计入当前已知损耗。若为 −0.15 W，在有效输出不变时还要降低 0.15 W，并另计 `missing` 中的缺项。正值也不代表验收合格。

3、只修改辅助供电或器件手册的损耗数据时，沿用同一工程和整组 `at_s`，加 `replay_only=true`。若用 `losses` 覆盖文件里的列表，须带齐所有仍适用的行。工具检查平均网表、续跑状态、求解器和开关短窗，再用原步及半步的端口、器件记录各算一次，分别生成新报告。只复算时缺失任一记录会提示原因并停止。省略该选项时，缺少的仿真会重跑。没有 `at_s` 的单次开关仿真不用加这个选项，电路没变时会自动读回。

4、`point.reused` 标记该档实际复用了波形。`step_diagnostic.half_minus_report_pp` 为半步效率减原步效率的百分点数。`cycle_changes` 中每对数字分别是启用反向恢复模型的周期数和总周期数，`recovery_delta_w` 已包含对管承担的部分，在总损耗里只计一次。若计数明显变化，先核查换流时刻的分辨率。判定仍由 `plan_evidence` 核对原步、半步及完整损耗证据。

每项的 `design_binding` 记录核对依据。`matched` 表示已读报告的版本相符，是否满足验收条件仍看 `status`。`mismatch` 表示版本不符，`unavailable` 表示缺少核对依据。省略 `candidate_id` 时优先取最近一次仿真或已登记的设计评审，重开会话可用该批次的输入快照。没有这些记录时只自动选用唯一的电路候选。未载入任何候选也没有设计记录的独立复算标为 `unbound`，不得引用为交付结论。设计者补充的文字仍需另行核实。`close_out` 列出的开关短窗调用用的是它新建的开关变体（桥臂换成开关模型，功率级版本与交付电路不同），跑完后最近一次仿真就是变体；所以按 `close_out` 补效率点时，照它 `next_step` 写的交付电路编号传 `candidate_id`。没传而按推断出的电路核对不符时，`missing` 里会写明是按哪个电路推断的。选器件只绑定了器件文件、工况没有重跑时，效率点的工况电路会带上交付电路的器件绑定；工况电路与交付电路的功率级或控制器版本仍不同时，`close_out` 把这一项列为缺口，要求先在这版电路上重跑这个工况。

若 `bench.commands` 把工况给定写入控制器输入，`close_out` 会在交付电路副本上按指标表独立重放这条指令，再核对工况的完整功率级和控制器版本。需要单独核对的工况会在绑定器件后给出 `evidence_candidate_id`。估算用 `call` 中的工况编号，`plan_evidence` 用该项的 `evidence_candidate_id`。不同给定的工况分别核对。若功率端口不全，先按 `missing` 核对电压、电流通道的配对。多通道的线电压和相电流不能直接一一配对，清单会保留缺口并暂缓生成估算调用。

读数、复核、判稳和 δ 可以一次列齐。把要判的项写成 `plan_evidence` 的 `items`，先不加 `run` 调一次，看每项缺哪块证据和预计时间；再加 `background=true` 补齐，用 `job_status` 取结果。每项的 `pieces` 依次是：

   a. `reading`：`measure_waveform` 的读数和窗口，`reading` 里的参数与直接调 `measure_waveform` 相同。
   b. `half_step`：步长减半复核，缺时补跑 `recheck_half_step`。
   c. `steady`：`kind` 为 `steady` 时按 1b 判稳。读数窗口前不稳会给出最早判稳时刻，读数窗口要挪到这之后。给了 `steady.wait_s`（原文的纯等待时长）时按 1c.iv 算 E，并和 δ 一起加在不利方向。
   d. `model_delta`：记录来自平均模型时，按 3a 从平均模型保存的状态起跑开关级对照段。稳态项取读数窗口前后同一工况里离保存时刻最近的一个判稳窗口长度，两边各自判稳后比；事件项比整个读数窗口。图腾柱 PFC 的工频桥臂两种模型里都是平均桥臂，这类记录按开关级记录判，不要求 δ。δ 用到的开关级读数也要做步长减半复核：规划器另跑一段最大步长和记录间隔都减半的对照段，读数变化不超过 2%（整窗统计量结论相同且余量不少于变化量 10 倍也算），两段的 δ 取大者；单独调用 `compare_models` 时要自己用减半的 `max_step_s`、`record_step_s` 再调一次。已有的对照段只在最大积分步长和记录间隔都不粗于这次所需时沿用；只把积分步长减半、记录间隔没减半的段（如 125 ns 积分、250 ns 记录）不算减半复核，会重跑。

```python
items = [
    {"id": "要求1 线电压", "kind": "steady",
     "reading": {"path": csv, "signals": ["v_ab", "v_bc", "v_ca"], "statistic": "rms", "window": [0.6, 0.8],
                 "frequency_hz": 60, "cycle_signal": "v_ab", "minimum": 31.9, "maximum": 32.1}},
    {"id": "要求4 THD", "kind": "steady",
     "reading": {"path": csv, "signals": ["v_ab", "v_bc", "v_ca"], "statistic": "thd", "harmonics": 100,
                 "window": [0.6, 0.8], "frequency_hz": 60, "cycle_signal": "v_ab", "maximum": 0.02}},
]
plan = plan_evidence(items=items)                     # 只列缺项和预计时间，不跑仿真
job = plan_evidence(items=items, background=True)     # 后台补齐
result = job_status(job_id=job["job_id"], wait_s=600)["result"]
```

   e. 每项 `status` 为 `pass`、`fail` 或 `open`。`open` 的 `missing` 逐条写明缺什么，`calls` 是补这一块的调用；结果顶层的 `next_steps` 已去重，`serves` 列出它服务的各项。
   f. 开关级读数越界记 `fail`。平均模型读数越界而开关级在界内，两种模型结论不同，记 `open`，要用开关级把整个观察窗口直接跑出来。两边都在界内、但读数加上 δ 后越界，也记 `open`，要改用开关级读数或改设计留出余量。δ 加在本项正式读数窗口的读数上（逐通道、不利方向，有 E 时再加 E），不只加在对照窗口上：稳态项的对照窗口是同一工况的另一个窗口，结果里的 `final` 列出正式读数加 δ 后的上下界和余量。
   g. 开关级对照段按开关频率每周期 100 个积分步跑，几十毫秒的稳态窗通常要几分钟；预计超过 100 秒的，`next_steps` 里已带 `background=true`。

5、先把指标表中的断电、复电、负载斜坡与按键落实到待导出的候选电路。用实际输入串联开关执行通断，用 `simulation.components` 设置激励，用 `closed_loop.selector` 及 `closed_loop.protection.reset` 设置操作。导出工具读取当前候选的电路和控制器；指标表中的事件由 `run_design_cases` 施加。导出开关级 PLECS 时，`export_simulation_model(candidate_id=cid, target="plecs")` 保留门极、互补死区、电子负载设定曲线和低压折返，SEL 取控制器锁存位置，OC 取检测锁存，RST 取操作输入。使用 C 控制器的工程选 `control="discrete"`。在 PLECS 中核对输入串联开关确实断开、支路电流转移、保护时上下管均关断；桥臂由平均改为逐开关后，按照原校验提示设置能分辨载波的仿真参数。若负载在恒流段只与电感、串联 ESL 或另一理想电流源构成回路，核对真实负载端并联阻抗与初态，将仍无法求解的工况记入缺项。

6、用选定器件的 PLECS 半导体 XML 复核效率时，绑定器件 ID、XML 及壳温。体二极管可用 `S1.diode` 单独指定；每个独立器件块选用相应类型的热描述。下例中的 65 °C 为示例壳温，实际取值须给出热计算或测量依据。将返回的 `*_plecs/` 目录和模型一同打开，按清单中的原生器件路径查看结温、导通功耗及每次开关能量，窗内开关能量求和除以窗长。电端已计入的导通等损耗用同项热损耗替换，逐项对账。源工程使用 SPICE LEVEL=1 时，只有明确接受按各管 Ron/Roff 近似才传 `approximate_mosfet=True`。PLECS 导出返回的 `ran=false` 表示仍须在原生软件运行并保存数据。

```python
export_simulation_model(candidate_id=cid, target="plecs", plecs_thermal={
    "S1": {"xml": "devices/switch.xml", "case_temperature_c": 65},
    "D1": {"xml": "devices/diode.xml", "case_temperature_c": 65},
})
```

7、交付每项的模型版本、实测工况、原始 CSV、实际窗界和最差点的时刻与值。图上标出界限、窗口和最差点，整窗 RMS 标出最差通道，峰峰值标出两个极值。积分、频谱、调整率保留分子、分母和各工况数据。`measure_waveform` 发现越界即返回 `fail`。保留越界波形，并按冻结条款在最差点和交越点复核。两次结论不同或复核未收敛时记 `open`（未判定）。尚未观察到越界、但缺少规定的观察窗、开关记录或损耗时，也记 `open` 并列出缺项。原生效率复核与日常估算有出入时，以满足冻结条款的本机 PLECS 结果为准。

8、直流母线电压和直流输出电压按一个开关周期的滑动平均判（[判读规则](JUDGING.zh-CN.md)第四节 2c）。题目验收用万用表或限带宽示波器，读不到比一个开关周期还窄的尖峰。
   a. `run_design_cases`：开关级记录上的直流输出电压、恢复时间、保持时间自动这样判，读数的说明里写“按一个开关周期的滑动平均判”，并列出瞬时最低、最高值。原文写明输出电压测量带宽的题目（三模块并联的 UO 是 20 MHz），在电路的 `bench` 里写 `"output_bandwidth_hz": 20e6`：批量工况按记录的瞬时值判，`period_avg:` 也被拒绝。尖峰读不读得到取决于记录间隔：100 ns 一个点读不准窄尖峰，多数偏低，记录点正好落在尖峰上时也会偏高；取样段的步长要减小到读数不再变，通常在 5 ns 以内。只想让某一项按瞬时值判，在该指标里写 `average: 0`。
   b. `measure_waveform`、`check_steady`、`compare_models`、`plan_evidence`：通道名前加 `period_avg:`，如 `signals=["period_avg:v_bus"]`，配 `min`、`max`、`abs_peak` 或 `samples`。开关周期由工具从这份记录的电路里取（最高的开关频率），不用也不能自己填。`compare_models` 生成的开关级局部复跑记录（`model_compare/…/switching.csv`）也能直接这样读，工具靠同目录的 `compare.json` 找回原仿真的电路和开关频率。
   c. 返回值的 `period_average`：`span_s` 是平均时长，`instant` 是这段记录的瞬时最低、最高值和时刻。瞬时值不计入合格判定，只用来核对接在母线上的器件耐压（开关管、电容的额定电压）。
   d. 只用于电路的输出电压测点，也就是电路 `bench.probes.output_voltage` 写的那个通道；电路没写 `bench.probes` 的先补上。电容组端电压（Usc 按瞬时值判，15.4 V 的过压平均后会读成 14.91 V）、开关节点、别的电压，以及电流（如充电电流含纹波的峰值）、纹波、有效值都照原样读，通道加这个前缀工具拒绝。
   e. 看到开关级记录里母线上有窄尖峰时，先用 `period_avg:` 读一遍：平均后在带内，就不要为它加滤波、阻尼或吸收；`instant` 超过器件额定电压时才需要处理。持续超过一个开关周期的跌落照样不合格，要改设计。

### 通过 MCP 调用本机 PLECS

1、在 PLECS Standalone 的首选项中启用 RPC。工具默认连接本机 1080 端口。使用其他端口时，在 MCP 服务的启动环境设置 `CIRCUIT_DRAWER_PLECS_RPC=http://127.0.0.1:端口`。原生调用使用独立模型名，运行结束后关闭该模型。PLECS 同一实例一次处理一个求解请求。[PLECS RPC 手册](https://docs.plexim.com/plecs/latest/scripting/)

2、`export_simulation_model` 省略 `plecs_run` 时仅导出，传 `plecs_run={}` 时从零求解。用 `plecs_run.record_window` 选择要保存的时间段，行数按实际记录的窗口计算。从零到窗末都计入积分预算。交流测量要把所需的基波过零点包含在记录中，纹波测量要把滤波器所需的前史包含在记录中。

   只在末段需要细采样时，在工程的 `simulation.transient` 里设置 `fine_start`。此前采用 `step` 和 `max_step`，此后采用 `fine_step` 和 `fine_max_step`，分别控制记录间隔和最大积分步长。两段积分步长不同时，PLECS 把分界时刻的完整状态接给后段。查看回执 `plecs_run.base.segments` 和 `plecs_run.half.segments` 可核对各段的绝对起止时间和实际设置的最大步长。`plecs_run.timeout_s` 是每一档求解两段共用的墙钟上限。带自定义 C 控制器的自动运行使用已有的标量 C 子集。

3、在 `readouts` 填写与 `measure_waveform` 相同的测量参数。工具用同一原生模型按工程最大积分步长和记录间隔运行，再将两者减半重跑，将两份 CSV 交给测量工具。下例用三条线电压和共同基波参考判整周期有效值。接口返回实际取窗、逐通道读数、标注 SVG 和复核记录。

```python
run = export_simulation_model(candidate_id=cid, target="plecs", plecs_run={
    "record_window": [0.44, 0.66], "timeout_s": 900,
    "readouts": [{"signals": ["uab", "ubc", "uca"], "statistic": "rms",
                 "window": [0.45, 0.65], "minimum": 31.9, "maximum": 32.1,
                 "frequency_hz": 60, "cycle_signal": "uab", "expected_channels": 3}]
})
```

4、测效率时按上表选取工况。并联使用三路满载稳定后第 60～61 s，交流使用额定点同一实测整周期窗，超级电容分别使用 1、3、5 A 下端电压周期均值从 13 V 到 11 V 的完整区间。先用实际波形定位两端，再从相同初态复跑该窗。输入取供电为正，输出取负载吸收为正，三相功率填相应的同步测点对。以下为并联工况的调用形式，`win`、`device_xml`、`loss_rows` 和文字依据由本次实际工程给出。

```python
run = export_simulation_model(candidate_id=cid, target="plecs", plecs_thermal=device_xml,
    plecs_run={"record_window": win, "timeout_s": 3600, "efficiency": {
        "window": win, "minimum_pct": 90, "input": [{"voltage": "uin", "current": "iin", "current_sign": -1}],
        "output": [{"voltage": "uo", "current": "io"}], "losses": loss_rows,
        "window_basis": measured_condition_and_window, "parameter_basis": device_data_at_temperature}})
```

5、`losses` 每项写 `name, category, ref, watts, basis`。磁芯用 `core`，图中没有绕组铜阻时用 `copper`，辅助用电用 `auxiliary`。已在输入端承担的项目记外加 0 W，并给出模型位置或测量依据。输入已承担所有辅助用电时也可在 `auxiliary_none` 说明。超级电容在 `storage` 中列出边界内的母线等电容编号，工具按原生电容状态的起止电压计算储能变化。供能的超级电容放在输入端口。

6、`plecs_run.efficiency` 给出两次的端口功率、分子和分母（J）、各器件热描述指纹及损耗。工具从输入端功率扣除器件已计的电端导通功率，加回热模型的导通功率、窗内开关能量除以窗长，以及有依据的额外损耗。原生周期脉冲平均器捕获求解器里的开关能量，离散输出在窗末更新后读取。`status` 仅比较给定工况窗口的效率与下限。整项判定还需核对上表的实测工况、稳定性、器件参数和完整矩阵。缺热描述、损耗或减半证据时返回 `open` 并列明原因。[PLECS 开关损耗和导通损耗的取法](https://www.plexim.com/support/solutions/145)

## 三、与编辑器的接入约定

1、候选的 `revision` 是规范化坐标表的 SHA256，`source.revision` 是读取源图时的版本。编辑器接入时以采用前的当前文档版本作冲突检查，再将候选表送入现有采用与撤销事务。

2、MCP 读取已保存的文件。正在编辑的画布内容可由接入客户端作为完整表传入 `create_candidate`。内置 Agent 直接读取编辑器当前画布及其递增版本号。

3、两种入口共用 `circuit_drawer.agent_tools.AgentWorkspace`。MCP 协议层使用官方 Python SDK 的 stdio 服务，工具返回结构化 JSON。[官方 Python SDK](https://py.sdk.modelcontextprotocol.io/)

## 四、内置 Agent 的使用

候选卡可分别试算单栏与双栏。用「手动修改候选」在独立草稿补线、移标签，再保存、校验和采用。标签压线、压元件、互相重叠和留白过小均为可保留的提醒，候选可以直接采用、预览和导出。原图有改动时，以新版原图重新生成。


1、在电路或控制框图编辑器点击 **Agent**，选择空白画布或当前图纸。提示词库支持分类、搜索和折叠的“我的提示词”。从同一模板选“只画图”或“示例仿真”，点“填入需求（仍可编辑）”，改好文字后点“开始”。

2、“只画图”保留未填数值的符号。“示例仿真”先请你采用图纸，再按实际连接匹配示例工况，并补充参数建议。核对当前值、建议值、依据和假设，再采用工况以运行。即使沿用全部现值也需要确认。改变图纸的采用操作可撤销，点编辑器的“保存”写入 JSON。打开“仿真 → SPICE 仿真…”可继续编辑同一份参数，点待补项可跳到对应字段。

3、运行中可以继续编辑。每次运行关联开始时的图纸版本，手工改图后旧候选显示“基于旧版本”，采用按钮变灰。点击“按当前图重新生成”可取得新的候选。任务撤销仅在当前图纸与对应历史记录一致时提供。

4、结果抽屉展示实际求解波形、指标、模态区间及文件。波形默认放大到取样区间，可切换“完整波形”。已确认输出目标且有 `v_out` 测量时，摘要显示均值和目标偏差。固定频率、内部 PWM 工况还比较末尾八个周期的重复性，展开可查看漂移及阈值；采样过粗、时间不足或其他驱动工况会列明未核查原因。稳态判断仍需结合完整波形及工况。点击“在新标签页打开”可查看独立结果页。“打开波形窗口并绑定到图纸”复用现有波形编辑与导出功能，绑定时核对图纸版本。

5、“停止”会取消当前工作，已经完成的运行记录可继续查看。停止或失败后可从当前步骤重试。运行中的补充要求会在步骤边界处理，处理前可以撤回。API 鉴权失败、限流、求解错误和出图错误显示在任务卡片中。限流按照服务的 Retry-After 等待，最多自动重试三次。

6、Ctrl+Shift+A 打开并聚焦输入框，Enter 发送，Shift+Enter 换行。焦点位于候选卡片时，Ctrl+Enter 采用。Ctrl+. 停止，Esc 收起面板，F6 在画布、输入区与结果区之间切换。拖动侧栏或面板分隔条调整大小，也可用 Tab 聚焦后按方向键。双击或按 Enter 恢复单块，“恢复布局”还原当前编辑器的尺寸。窄窗改为单列，各区可滚动，折叠和恢复均保留输入。

7、任务历史属于当前编辑器服务会话。图纸旁的 `agent-output` 目录保存任务与运行记录，可下载 JSON、CSV 和图形文件。关闭服务前通过“保存”保存所需图纸。

8、能力列表按当前编辑器与已安装的工具显示。电路支持 ngspice、参数候选与模态识别，控制框图支持环路分析。完整反馈控制图可通过 `circuit` 关联同目录已保存电路，采用后运行相应 ngspice 后端，或生成 Simulink builder／PLECS 模型。MCP 可经本机 RPC 运行 PLECS，Simulink 模型在 MATLAB 中运行。SPS ngspice 的适用条件见 SPS 说明。

9、参数生成沿用“先看结构”的思考强度，绘图沿用“生成／修改”的思考强度。参数候选列出具体值、单位、选择依据及模型假设，采用前可查看。追问追加到同一任务，保留原请求和已完成步骤。提示词库可以关闭后再次展开，已填写的值保留。

10、完整闭环可在控制图中一次描述并采用。先把功率电路保存到控制图所在目录，再说明文件名、反馈通道、参考值、PI 和调制设置。Agent 按实际连线生成绑定，将本次使用的完整电路保存为运行记录中的 `circuit-input.json`。结果中的模型导出项标明等待目标软件求解，可下载 builder 或模型继续操作。
