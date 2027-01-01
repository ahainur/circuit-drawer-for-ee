# @CTL@ · NUCLEO-G474RE

1、接线。采样和驱动板与开发板共模拟参考地，VREF+ 为 3.3 V，ADC1 为 12 位。表中增益是每伏或每安培在 ADC 引脚上产生的伏数。换算用 (raw × 3.3 / 4095 − 偏置) / 增益。所有采样和比较器输入限于 0–3.3 V。连接 Morpho 排针上标明的 MCU 管脚。

| 控制信号 | ADC1 通道／管脚 | 采样周期 | 增益 | 偏置 V | 滤波 τ (µs) |
|---|---|---:|---:|---:|---:|
@ADC_TABLE@

| 输出 | 主输出接驱动输入 | 互补输出接驱动输入 | 占空比范围 |
|---|---|---|---|
@PWM_TABLE@

2、时序。HSI16 经 PLL 到 170 MHz。TIM1 实际开关频率 @HZ@ Hz，死区 @NS@ ns。CH4 在载波中点触发 ADC1 顺序采样，最后一通道完成后进入中断，每 @DIV@ 个序列调用一次控制器，实际 @FS@ Hz。逐通道采样有时间差。采样按电路闭环输入的时间常数做一阶滤波，比较器直接监视调理信号。控制器输入使用采样和电路表的给定值，@REF@ 在 @MS@ ms 内从 @ORIGIN@ 斜坡到目标。

3、模拟保护。按下表将同一调理信号送至 ADC 和比较器管脚，两列管脚不同时需两根连线。高限向下、低限向上取最邻近的 DAC 码。内部 DAC 提供比较门限，各比较器输出在 TIM1 BRK 上做逻辑或。越限时定时器硬件立即撤除主输出和互补输出，故障锁存。阈值为名义值，实板精度取决于传感器、VREF+、DAC 及比较器失调。

| 信号和方向 | 阈值 | 比较器输入 | 内部 DAC／12 位码 |
|---|---:|---|---|
@TRIP_TABLE@

4、启动。PC6 是带内部下拉的 ARM 输入。保持 PC6 低，接好已供电的传感器并清除故障条件，按 NRST。第一帧完成自检后，将 PC6 接到 3.3 V 并保持即可软启动；拉低可停机。故障后须恢复采样范围、拉低 PC6 并按 NRST，再重新给 ARM。上电时预偏置和欠压保护范围须符合示例条件。

5、编译与下载。将 Arm GNU 工具链和 GNU Make 的 bin 目录加入 PATH，在此目录运行 `make`，得到 `firmware.elf`。STM32CubeIDE 中用 File → Import → Existing Projects into Workspace 导入此目录，Project → Build Project 使用同一 Makefile。ST-LINK 接 CN1、功率级断电后，在 STM32CubeProgrammer 选择 ST-LINK/SWD 并下载 ELF，或运行 `STM32_Programmer_CLI -c port=SWD -w firmware.elf -v -rst`。

6、上电前。确保栅极驱动输入有下拉，核对高低桥臂和电流采样方向，检查放大器输出阻抗与采样时间。先断开驱动与功率管，用限流电源和信号源核对实际换算、软启动、双路关断、锁存及复位。用示波器量频率、死区、控制运算耗时和关断延迟，再接功率级。示例尚未上板。

7、外设寄存器、启动向量和链接脚本按 ST 的 RM0440、DS12288 和 PM0214 编写，工程只使用片上 SRAM1。开发板引脚见 MB1367 原理图。工程可离线构建。[RM0440](https://www.st.com/resource/en/reference_manual/rm0440-stm32g4-series-advanced-armbased-32bit-mcus-stmicroelectronics.pdf) · [DS12288](https://www.st.com/resource/en/datasheet/stm32g474re.pdf) · [PM0214](https://www.st.com/resource/en/programming_manual/pm0214-stm32-cortexm4-mcus-and-mpus-programming-manual-stmicroelectronics.pdf) · [MB1367-G474RE](https://www.st.com/resource/en/schematic_pack/mb1367-g474re-c04_schematic.pdf)
