# Circuit Drawer 3.0.0

## 本版更新

1、外部助手可以从一句话需求做到仿真结果、论文图和论文初稿。你在方案、仿真结果和出图清单三处点头。安装、连接和每一步怎么说，见[使用操作流程](https://github.com/ahainur/circuit-drawer-for-ee/blob/v3.0.0/docs/WORKFLOW.zh-CN.md)。

2、改完设计可以先快速筛查最紧的工况，再跑整张指标表。筛查只说“超线”“余量够”“待验证”，定稿的读数用减半的步长复核。[判读规则](https://github.com/ahainur/circuit-drawer-for-ee/blob/v3.0.0/docs/JUDGING.zh-CN.md)

3、论文图新增两套整套配色、场景图和 IEEE 双栏英文初稿。场景图可以直接作初稿的图 1，主电路图和控制图按论文的大小各占一栏，默认带电流箭头和小波形，方向和波形取自你自己的仿真。多相、多端口的电路另出一张整页总览图。发一张参考图，整套图都可以照它的画法来。

4、新增数据图和三维图：效率对负载、伯德图、谐波对限值线、容差直方图、参数扫描曲面和瀑布图，都直接取自仿真结果，没跑成的点不画。

5、控制图新增锁相环、峰值电流、滞环、移相、下垂、最大功率点跟踪、保护与重试等方块，画出来就能仿真。助手交图以前可以自己看一遍走线，把多余的弯和交叉改掉。[全部改动](https://github.com/ahainur/circuit-drawer-for-ee/blob/v3.0.0/CHANGELOG.md)

## 贡献者

1、感谢 [@YouthWell](https://github.com/YouthWell) 在快速上手里补充候选图无法采用时的排查提示。

2、感谢 [@fuzhoudragon](https://github.com/fuzhoudragon) 反馈损耗库 powerdesignkit 找不到安装包。Windows 安装包现在附带这个库。没有它时，程序会直接说明哪些功能受影响。

## 当前适用范围

1、“合格”只表示仿真读数满足你给的指标。它不能代替实物测试，效率、开关纹波和温升要以实测为准。

2、设计好坏取决于你用的外部助手。我们给自己定了 12 场整题考试：给助手一份新题目，从空白做到论文图，中途不替它改设计。目前只考过一类题，第一次没有通过，重考通过，从空白到交卷用了 7 小时 23 分，用的是 3.0.0 定稿前的版本；其余 11 场还没有考。请把它当成设计助手，每一步都看过再用。

3、按损耗选开关管要用损耗库 powerdesignkit。Windows 安装包已附带，Python 安装方式不含，目前也没有公开下载。

4、论文初稿里的作者、创新点、实验和结论由你写。Windows 安装包只生成可上传 Overleaf 的压缩包，本机出 PDF 要另装 IEEEtran 模板。场景图上的数字会和初稿核对，但大小相同、含义不同的数分不出来，导线怎么接也请你对照主电路看一遍。

5、逐开关仿真较慢。小功率两管电路整张表约几分钟，多管或几秒长的工况可能要几小时。

## 已知问题

1、指标写明了示波器带宽（例如 20 MHz）时，整张指标表直接读仿真记录点上的峰值。记录约 100 ns 一个点时，很窄的开关尖峰读不准，多数偏低。纹波和过冲要求紧的，请减小最大步长（通常要到 5 ns 以内）再读一遍，直到读数不再变。

## 下载与升级

1、64 位 Windows 10／11 用户下载 `CircuitDrawer-Setup-3.0.0.exe`。先保存图纸并关闭 Circuit Drawer，再运行安装程序，图纸和设置会保留。[下载 Windows 离线安装包](https://github.com/ahainur/circuit-drawer-for-ee/releases/download/v3.0.0/CircuitDrawer-Setup-3.0.0.exe)

2、安装包尚未数字签名。Windows 提示未知发布者时，先用 `SHA256SUMS.txt` 核对下载的文件，再继续安装。[安装与升级说明](https://github.com/ahainur/circuit-drawer-for-ee/blob/v3.0.0/docs/WINDOWS_LAUNCHER.md)

3、macOS、Linux 和自备 Python 3.10+ 的用户安装 wheel。要连接外部助手时执行：

```bash
python -m pip install "circuit_drawer_for_ee-3.0.0-py3-none-any.whl[mcp]"
```

4、另有同版源码、示例试用包和三语离线手册。[查看全部附件](https://github.com/ahainur/circuit-drawer-for-ee/releases/tag/v3.0.0)

5、升级后四处仿真行为不同：
   a. 元件值写大写 `M`、`F` 会被拒绝，因为分不清是兆还是毫、是法还是飞。兆写 `Meg`，毫写小写 `m`；法不带单位字母，飞写小写 `f`。
   b. 填了 `trtol`、运行中又有负载或输入突变的工程，从突变起就按这个精细设置算。旧波形会提示和网表不一致，重跑一遍即可，用时会变长。少数突变正好落在开关周期边界上的工程也要重跑。
   c. 用平均模型仿真、桥臂在运行中途关断或重新投入的工程，关断后的母线跌落和保持时间读数会变，旧结论请重新仿真。
   d. THD、功率因数和纹波只有平均模型的读数时，不再判合格。调一次 `close_out`，按它列的调用补一段开关仿真即可。
