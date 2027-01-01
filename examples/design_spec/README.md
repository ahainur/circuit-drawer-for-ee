# 设计指标表（*.spec.json）

“从题目要求到设计方案”工作流的第一步：把赛题、毕设任务书或产品要求里的输入、输出和每一项考核指标写成一张表。表里不画电路，后续的选拓扑、算参数、仿真工况和指标对照表都从这张表读数。

## 用法

```
circuit-drawer spec examples/design_spec/single_phase_to_three_phase.spec.json
```

输出三部分：

1. 推导量：输出功率、相电压、负载电阻、最低输入电压下的输入电流、最高输入电压的峰值等，只由指标表算出，与拓扑无关。
2. 仿真工况：把各项指标的测试条件展开成具体工作点，同一工作点只仿真一次，并列出它服务哪些指标。
3. 指标与验证方式：电气指标（电压、频率、功率因数、THD、调整率）用内置 ngspice 粗验；效率只算导通损耗，开关和磁芯损耗导出 PLECS/PSIM 精验；温升导出或实测。

加 `--json` 输出完整结果，供 Agent 和后续步骤读取。表有问题时逐条列出原因，退出码为 1。

在 Codex、Claude Code 等外部助手里，可通过绘图 MCP 服务的 `design_spec_guide`、`check_design_spec` 和 `save_design_spec` 三个工具完成同样的校验与保存，助手把题目读成指标表后先交给用户核对。见 [外部助手接入](../../docs/AGENT_MCP.md)。

## 字段

1. `format`：固定为 `circuit-drawer.design-spec/1`。
2. `input`、`output`：`kind` 为 `ac` 或 `dc`；交流写 `phases`（1 或 3）和 `frequency`；`voltage`、`current`、`power`、`frequency` 都写成 `{"nominal": 额定, "min": 下限, "max": 上限}`。三相电压默认按线电压有效值（`"measure": "line_rms"`）。输出要写 `current` 或 `power` 之一；`load` 写负载类型和接法。
3. `excluded`：题目里给定、不属于设计范围的部分，例如赛题的工频变压器 T。
4. `conditions`：工况名 → 测试条件。可写 `input_voltage`、`input_frequency`、`output_frequency`、`output_current`，没写的取额定值；写成列表表示要在这几个值之间比较，例如负载调整率写 `"output_current": [0.2, 2.0]`。
5. `indicators`：每项指标一行，`id` 用题号。`quantity` 可选 `output_voltage`、`output_current`、`output_frequency`（写 `target` 和 `tolerance`），`power_factor`、`efficiency`（写 `min`），`thd_output_voltage`、`thd_input_current`、`load_regulation`、`line_regulation`、`output_ripple`、`temperature_rise`（写 `max`）。比例一律写小数：98% 写 0.98，0.3% 写 0.003。`points` 可记分值。`margin` 可写这一项要留的设计余量（与读数同单位，如 0.2 表示 0.2 A）；不写时按默认：只有上限或下限的留限值的 5%，带偏差的留偏差的四分之一，效率和功率因数留离 1 那段的四分之一。余量只用于提示先改设计，不改合格判定。THD 两项可写 `harmonics`（计到第几次谐波，如 `100`）。
6. `confirmed`：用户核对过这张表后改为 `true`。以后由 AI 从题目截图生成指标表时，先显示给用户确认。

示例 `single_phase_to_three_phase.spec.json` 是单相 36 V 输入、三相 32 V/60 Hz 与 30 Hz 输出的电赛题，七项要求展开成 5 个仿真工况。

## 动态工况与批量判定

储能、UPS 一类题目考的多是动态指标：断电后多久恢复、能撑多久、多久充满、削峰时输入电流有没有超。这些写在工况和指标里，再用一条命令批量仿真并逐项判合格：

```
circuit-drawer spec-run examples/closed_loop/supercap_ups.json examples/closed_loop/supercap_ups.spec.json -o spec_run
```

1. 工况可另写：
   a. `events`：按时刻发生的事件，`input_off`（拔掉输入）、`input_on`（插回）、`load`（负载跳到 `output_current`）、`input_voltage`（输入改到 `input_voltage`），时刻逐个增大。
   b. `storage_voltage`：储能电容的初始电压；`duration`：仿真时长；`settle`：开头不计入判定的启动时间。
   c. `storage_speedup`：几秒到几十秒的充放电把储能电容缩小 k 倍、时间压缩 k 倍来跑，充电、保持时间按 k 还原；恢复时间是控制环的真实时间。前提是控制环比电容充放电快得多。
2. 新增指标：
   a. `recovery_time`（写 `max`）、`holdup_time`（写 `min`）：另写输出电压要回到的 `target`、`tolerance`，`after` 写从哪种事件算起。保持时间按“连续在范围内”计：第一次越界就停止计时，越界后又回来不算；只有题目明确允许切换时的短暂跌落时，才写 `recovery`（秒），表示事件后这段时间内回到并稳在范围前的跌落不计。仿真结束时仍在范围内而时长不够要求，报“未判定”。
   b. `charge_time`（写 `max` 和 `level`）：充到 `level` 伏的用时。
   c. `input_current`、`storage_current`（写 `max`）：可写 `average` 按滑动平均判，如 1 ms。
   d. `storage_voltage`：写 `min`、`max` 或两者，全程逐点判。
   e. `efficiency` 写 `"source": "storage"` 时按电容端口放出的能量算。
   f. 普通直流项的 `end` 取结束前 10%，`all` 取 `settle` 之后。交流电压、电流默认在稳态段用同一实测整周期窗口计算 RMS，窗口至少 100 ms。另有明确的统计量时可写 `statistic`。
   g. 纹波项可在工况中填写由波形确定的稳态起点 `steady_since_s`。等待 5 s 后取连续 10 ms，按 10 Hz 交流耦合、20 MHz 带宽观察两个极值。报告附记录间隔、滤波历史与最大积分步长的依据。
3. 电路要有 `bench` 段，写明谁当输入源、输入开关、负载、储能电容，哪些测量通道是输出电压、输入电流等；通道名前加 `-` 表示取反（电压源电流以 b→a 为正，供电时读数为负）。瞬时储能电流须实测端口，可在电容上直接设置电流探针。
4. 每个工况一个文件夹，存改好参数的电路和波形；`report.md`、`report.csv`、`report.json` 列出每项指标的要求、仿真值、合格／不合格／未判定和依据的时间段。仿真时长不够判定时给“未判定”，不硬判。外部助手用 MCP 工具 `run_design_cases`。

5. 交流指标与交流有效值共用一个取样窗（`settle` 之后的整基波周期，至少 100 ms）：
   a. `output_frequency`：每个线电压各读一次，取窗内第一个和最后一个同向过零点，频率 = 两者之间的整周期数 ÷ 时间；过零点在滤掉开关纹波后的波形上找。
   b. `thd_output_voltage`、`thd_input_current`：按实测基波做傅里叶分解，THD = 2 次到 `harmonics` 次谐波的方和根 ÷ 基波。没写 `harmonics` 时显示计到 40 次的值，并且只有计到 20 kHz 的结论相同才下结论。报告另列计到 40 次、100 次、20 kHz 的值和落在谐波之间的成分（不计入 THD）。
   c. `power_factor`：平均功率 ÷（输入电压有效值 × 输入电流有效值），含谐波；另报基波位移因数 cosφ1。`bench.probes` 要写 `input_voltage` 和 `input_current`，电流以供电时为正（电压源电流在通道名前加 `-`）。输出是交流时，先取整输出周期的取样窗，再在其中取整输入周期读数；两种读法结论不同时记未判定，并提示把取样窗取成两个周期的公倍数。
   d. 工况里的 `output_frequency` 默认只是读数用的标签，不会改电路。要让 30 Hz 工况真的按 30 Hz 运行，在 `bench` 里写 `"commands": {"output_frequency": {"input": "w0", "scale": 6.283185307}}`：批量运行前把工况频率乘 `scale` 写进 `closed_loop.inputs` 里的定值 `w0`（角频率给定 2π·f）。频率给定是电路里的一个电压源时写 `{"source": "Vf"}`。没有这一项而实测频率与工况不符时，相关读数记未判定并说明原因。`add_control_loop` 的 `pfc_inverter3` 会在返回的 `map.bench_commands` 里给出这一项。示例 `pfc_inverter_bench.json`。

6. 三相负载可写 `"load":["Ra","Rb","Rc"]`。`output.load.connection` 选 `star` 或 `delta`。三个线电压探头按 AB、BC、CA 顺序给 `bench.probes.output_voltage`，三个线电流探头按 A、B、C 顺序给 `output_current`。逐项波形图有取样窗、限值线和极值标记，RMS 标记表示最差一路的整窗读数。

示例 `examples/closed_loop/supercap_ups.spec.json` 是超级电容 12 V 母线供电题，6 个工况 13 项指标（充电、掉电恢复、保持 3 s、拔插各 5 ms、仅电容供电 12 ± 0.2 V 与端口效率、削峰 3 A），内置 ngspice 约 2 分钟跑完。每项可用 `text` 摘录原句，在同一行填写限值和取样方法。`cycle` 在工况中写一次。审计归档的平均模型在启动时达到 1.2968 A，独供时母线降至 11.5915 V。原开关模型在 63 µs 达到 5.280 A，断开时未满足 13 V 独供入口条件。两个模型均需以自身波形验收。

## 按指标表算 L、C、fs 初稿

```
circuit-drawer size examples/closed_loop/supercap_ups.spec.json --layout examples/closed_loop/supercap_ups.json
circuit-drawer size examples/design_spec/single_phase_to_three_phase.spec.json
circuit-drawer size --topology buck --set vin=24 --set vout=5 --set power=10 --set fs=200k
```

1. 拓扑：`buck`、`boost`、`buck_boost`（四开关升降压，双向；工况里有储能电压时两侧为母线和储能）、`boost_pfc`、`totem_pole_pfc`、`inverter3`（三相逆变 LC 滤波）。不指定时按指标表推荐：直流按输入输出电压范围选 Buck／Boost／升降压，单相交流→直流为 Boost PFC，单相交流→三相交流为 PFC + 逆变两级共用母线。
2. 公式（理想 CCM，未计 ESR 与损耗）：
   a. 直流变换：电感总在低压侧，L = V低·(V高−V低)/(V高·fs·ΔIL)，ΔIL = r·P/V低，对输入输出范围内各点取最大；低压侧电容 C = ΔIL/(8·fs·ΔV)，高压侧 C = I·D/(fs·ΔV)。有负载阶跃或断电时，母线电容还要 C ≥ ΔI/(2π·fc·ΔV)，fc 按 fs/10。
   b. PFC：L = v·(1−v/Vbus)/(fs·r·Ipk) 在输入范围和工频周期内取最大；C = P/(2π·fl·Vbus·ΔVpp)；母线建议 ≥ 1.1 × 最高输入峰值。
   c. 三相逆变：L = Vdc/(4·fs·ΔI)；LC 转折频率取 √(fs·fo)，夹在 10·fo～fs/10；电容无功不超过额定 5%。
   d. 储能：保持时间要求 C ≥ 2·P·t/(η·(V起²−V低²))，充电时间要求平均电流 ≥ C·ΔV/t，与充电电流上限对照。
3. 电感、电容向上取 E12 标称值；每个值都列出公式和代入的数，没给的量（开关频率、纹波比等）按常见取值并列在“假设”里，可用 `--set` 改。
4. `--layout 图.json --write 新图.json` 把电感、电容和开关频率写进仿真参数（开关延时按周期等比例换算，保持相位）；元件对不上时用 `--role inductor=L1 --role a_capacitor=Cbus` 指明。写好后用 `spec-run` 批量核对。MCP 工具为 `size_components`。

## 按拓扑套控制器并整定 PI

```
circuit-drawer tune examples/closed_loop/supercap_ups.spec.json --set l=33u --set c=470u --filter-i 5u --filter-v 20u
circuit-drawer tune -t buck --set vin=24 --set vout=12 --set power=14.4 --set l=500u --set c=220u --set fs=50k --new-control auto.control.json
```

1. 控制模板：
   a. 直流变换（Buck、Boost、四开关升降压）：电压外环、电感电流内环（默认），或电压单环（`--structure voltage`）。
   b. Boost PFC、图腾柱 PFC：电流内环跟踪“电压环输出 × |sin ωt|”，电压外环稳母线。
   c. 三相逆变：dq 坐标下电感电流内环、电容电压外环，另加交叉解耦。
2. 整定方法：在平均模型上按目标穿越频率放 PI，相位裕度不低于目标（默认 60°）。内环穿越 fs/10，外环再低十倍；Boost 类不超过右半平面零点的 1/5；PI 电压单环不超过 LC 谐振的 1/5；PFC 电压环取 0.2 × 2fl，避开二倍工频纹波。对象在目标频率处相位不够时自动降低穿越频率；穿越以上有谐振峰时压低增益。PWM 延时按半个开关周期，测量滤波用 `--filter-i`、`--filter-v`。
3. 结果列出每个环的 Kp、Ki、实际穿越频率、相位裕度、增益裕度和限幅，并在电压范围的另一端复核。
4. 写入：`--control 已有框图 --map outer=gv --map inner=gi --write 新框图` 把增益写进已有控制框图的 PI 方块（写成参数名的增益改 `loop.params`）；`--new-control` 为直流变换生成新的单环／双环控制框图。写好后用 `spec-run` 批量核对。MCP 工具为 `tune_controller`。


## 按指标表生成样机测试步骤

```
circuit-drawer test-steps examples/closed_loop/supercap_ups.spec.json \
  --layout examples/closed_loop/supercap_ups.json \
  --report spec_run --report out/stress --report out/magnetics --out out/test-steps
```

1. 不跑仿真，只把指标表翻成台架流程：仪器清单（每台写出本题需要的量程）、安全（已知电压超过 IEC 62368-1 ES1 就按可致电击处理；没超过也不判低风险，板内与对地电压由实验人员确认；仿真地不当地夹接点；储能 ½CV² 对照 IEC 60950-1 的 20 J，交流输入要隔离变压器和差分探头）、上电前检查、首次上电（限流先给额定输入电流的 30%），再按工况逐项给测试步骤。
2. 每个工况一项：接线与设置（电源、负载、测试开关、电容初始电压）、测量通道（接在哪两个端子上，对应仿真的哪个通道）、按时刻排的操作（断电、复电、负载跳变在第几秒，距上一步多久）、示波器时基与采样间隔，最后逐项指标写明怎么读和合格判据。断电、复电用串在电源与样机之间的测试开关，不用电源的输出开关。
3. 判据与 `spec-run` 的判法一致：输出电压写成 target ± tolerance 的范围；保持时间按连续在范围内计，第一次越界即停，写了 `recovery` 时事件后那段切换跌落不计；恢复时间要求回到范围后稳住要求值一半的时间；带 `average` 的指标写出平均窗口和对应的采样间隔要求。用 `storage_speedup` 压缩过的工况在台架上按真实时间走。
4. `--layout` 读电路的 `bench` 段，把测点落到具体器件；`--report` 可给 `spec-run`、`stress`、`magnetics` 的输出文件夹或 JSON：批量判定报告附上每项指标的仿真预期值（仿真不合格的会提醒先查原因），应力表决定探头量程并多出一项“实测峰值 × 降额系数 ≤ 所选器件额定值”的核对，磁件设计给出上电前要用 LCR 表核对的电感量（允许 ±10%）和估算温升。
5. 输出 `test_steps.md`（完整步骤）、`test_record.csv`（记录表，实测值和结论留空）、`test_steps.json`。编辑器入口为“分析 → 样机测试步骤…”，MCP 工具为 `bench_test_steps`。仪器型号、工装、接地方式和实际安规要求仍由测试人员确认。

打开超级电容主电路中保存的闭环控制组合即可导出黑白 PDF。六工况开发回归从启动时检查储能端的瞬时电流，削峰时检查输入电流在实际 1 ms 内的滑动平均。长工况按表中倍率换算等效充放电时间，端口效率只计模型导通损耗。[超级电容主电路](../closed_loop/supercap_ups.json) · [六工况指标表](../closed_loop/supercap_ups.spec.json)
