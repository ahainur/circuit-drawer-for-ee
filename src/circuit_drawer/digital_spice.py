"""Execute a discrete controller at ngspice time breakpoints and inspect samples.

The electrical solver keeps its capacitor/inductor states across stop/resume.
Only controller voltage sources are altered, implementing a zero-order hold.
"""
from __future__ import annotations

import csv
import math
from pathlib import Path

from .closed_loop import GATE_THRESHOLD, ClosedLoopError, duty_node, node

MAX_SAMPLES = 20000  # default bound of one run's samples; transient.max_control_samples raises it
SEGMENT_SAMPLES = 2000  # samples per part of a continued long run: the script's cost grows with the plot
MIN_CYCLES = 4       # Repetition alone is evidence for a candidate, not its cause.
MAX_PERIOD = 256     # samples, includes oscillations well below the switching rate
TIME_TOL = 1e-9      # fraction of Ts for a breakpoint merged with a carrier edge
SAMPLE_TIME_TOL = 1e-8  # fraction of Ts accepted in the executed ADC sample log
COMMAND_REL_TOL = 1e-10  # Ignore roundoff relative to the command's unit scale (duty or Hz).
STOP_CHUNK = 256     # stops scheduled at once; ngspice checks each active stop at every time point


def sample_count(loop, stop: float, *, limit: int = MAX_SAMPLES, resume: bool = False) -> int:
    """Samples of one run: at Ts, 2 Ts, ... (a continued part: at 0, Ts, ...) before ``stop``."""
    count = stop * loop.plan.fs
    if not math.isfinite(count) or count > limit + 1:
        raise ClosedLoopError(f"数字闭环最多 {limit} 拍，请缩短瞬态时间或降低 code.fs；"
                              "确需长时间仿真时把 transient.max_control_samples 设大（超过 "
                              f"{SEGMENT_SAMPLES} 拍时自动分段续跑，控制器状态逐段接上）")
    # The final point belongs to the completed run (or the next part), not a further controller step.
    # Part edges far into a long run carry roundoff of ~1e-15 s * fs; a millionth of a sample is still exact.
    count = math.ceil(count - 1e-6) - (0 if resume else 1)
    if count < 1:
        raise ClosedLoopError("数字闭环的瞬态时间须大于一个采样周期")
    return count


def _number(value: float) -> str:
    return f"{value:.17g}"


def sample_clock(loop, stop: float, *, limit: int = MAX_SAMPLES, resume: bool = False) -> list[str]:
    """Put real breakpoints at ADC samples without stopping just before a power edge.

    The clock reads t * fs: the sample at time t is tick round(t * fs).
    """
    count = sample_count(loop, stop, limit=limit, resume=resume)
    # The integer comparator can be installed from a running control script.
    # This offset admits the last few ULPs of interpolation at each PWL corner.
    dead_times = sorted({output["dead_time"] for output in loop.outputs.values()
                         if output.get("modulation") == "gate" and output.get("dead_time")})
    knots = []
    # ticks 0 .. the last executed sample (a fresh run has none at tick 0)
    for i in range(count if resume else count + 1):
        t = i / loop.plan.fs
        knots.append(f"{_number(t)} {_number(i + TIME_TOL)}")
        # A direct gate changes only after an ADC update. All legs sharing a
        # dead time share this solver breakpoint, including the last partial cycle.
        if i:
            for delay in dead_times:
                if t + delay < stop:
                    knots.append(f"{_number(t + delay)} {_number(i + delay * loop.plan.fs + TIME_TOL)}")
    knots.append(f"{_number(stop)} {_number(stop * loop.plan.fs + TIME_TOL)}")
    chunks = [" ".join(knots[i:i + 16]) for i in range(0, len(knots), 16)]
    return ["Vcd_sample_tick cd_sample_tick 0 PWL(" + chunks[0],
            *("+ " + chunk for chunk in chunks[1:]), "+ )"]


def _clamp(expr: str, lo, hi) -> str:
    if lo is not None:
        expr = f"max({expr}, {_number(lo)})"
    if hi is not None:
        expr = f"min({expr}, {_number(hi)})"
    return expr


def drive_column(loop, bid):
    modulation = loop.outputs[bid].get('modulation')
    return {'vco': 'frequency_Hz_', 'gate': 'gate_'}.get(modulation, 'duty_') + bid


def _safe(signal: str) -> str:
    return signal.replace(".", "__")


def c_programs(loop):
    """Block id -> checked C subset program, for every C block of the plan."""
    from .control.c_subset import CSubsetError, parse
    from .control.custom_c import is_step
    programs = {}
    for st in loop.plan.steps:
        if is_step(st):
            try:
                programs[st.id] = parse(st.data["c"], st.data["names"], [o.split(".", 1)[1] for o in st.data["outs"]])
            except CSubsetError as exc:
                raise ClosedLoopError(f"{st.id}：C 代码超出 ngspice 可执行子集：{exc}。"
                                      "原样 C 代码仍可用 PLECS／Simulink 离散导出") from None
    return programs


def trace_columns(loop) -> list[str]:
    """digital.csv columns, in the order the control script records them."""
    columns = ["time_s"]
    for bid in loop.plan.inputs:
        columns += [f"raw_{bid}", f"sample_{bid}"]
    for bid in loop.outputs:
        if loop.outputs[bid].get('modulation') == 'gate':
            columns.append(f"command_{_safe(bid)}")
        columns.append(_safe(drive_column(loop, bid)))
    for block, program in c_programs(loop).items():
        columns += [f"state_{block}__{s.name}" for s in program.states]
    return columns


def commands(loop, stop: float, *, saved_vectors: int = 0, exact_knots: bool = False,
             limit: int = MAX_SAMPLES, resume: bool = False, initial: dict | None = None,
             first_point: float = 0.0) -> list[str]:
    """The control-script commands replacing a single uninterrupted ``run``.

    ``resume``: a later part of a continued run. Its first sample is at its own
    t = 0 (the instant the previous part ended), every controller variable is
    then overwritten with the previous part's final values (continuation.py),
    and the first sample is not the start-up sample.
    """
    pl, cfg = loop.plan, loop.digital
    count = sample_count(loop, stop, limit=limit, resume=resume)
    offset = 0 if resume else 1        # sample index i is at (i + offset) Ts
    init, step = [], []
    programs = c_programs(loop)
    names = {bid: f"const.cd_v{i}" for i, bid in enumerate([*pl.inputs, *(st.id for st in pl.steps)])
             if bid not in programs}

    def declare(name, value=0):
        init.append(f"let {name} = {_number(value)}")
        return name

    def rounding(expr):
        if cfg.word_bits is None:
            return expr
        scale = 2 ** cfg.fraction_bits
        expr = f"floor(({expr})*{scale} + 0.5)/{scale}"
        return _clamp(expr, *cfg.limits)

    def assign(name, expr, lo=None, hi=None):
        step.append(f"let {name} = {rounding(_clamp(expr, lo, hi))}")

    for name in names.values():
        declare(name)
    writers = {}
    for i, st in enumerate(pl.steps):
        if st.id in programs:
            from .control.c_subset import SpiceWriter
            writers[st.id] = SpiceWriter(programs[st.id], f"const.cd_c{i}")
            init += writers[st.id].declarations()
            for signal in st.data["outs"]:
                names[signal] = writers[st.id].output(signal.split(".", 1)[1])
    trace, columns = ["const.cd_time"], ["time_s"]
    for i, bid in enumerate(pl.inputs):
        raw = declare(f"const.cd_raw{i}")
        step.append(f"let {raw} = v({node(bid)})[length(time)-1]")
        expr = raw
        if bid in cfg.adc:
            adc = cfg.adc[bid]
            quantum = (adc["max"] - adc["min"]) / 2 ** adc["bits"]
            code = _clamp(f"floor(({raw} - {_number(adc['min'])})/{_number(quantum)} + 0.5)",
                          0, 2 ** adc["bits"] - 1)
            expr = f"{_number(adc['min'])} + ({code})*{_number(quantum)}"
        assign(names[bid], expr)
        trace += [raw, names[bid]]
        columns += [f"raw_{bid}", f"sample_{bid}"]

    delayed = []
    for i, st in enumerate(pl.steps):
        if st.id in writers:
            step += writers[st.id].step([names[s] for s in st.srcs])
            continue
        x, target = [names[s] for s in st.srcs], names[st.id]
        if st.delay:
            target = declare(f"const.cd_next{i}")
            delayed.append((names[st.id], target))
        if st.kind == "pi":
            integ, prev = declare(f"const.cd_i{i}"), declare(f"const.cd_e{i}")
            d = st.data
            assign(integ, f"{integ} + {_number(d['c0'])}*{x[0]} + {_number(d['c1'])}*{prev}", st.lo, st.hi)
            step.append(f"let {prev} = {x[0]}")
            expr = f"{_number(d['kp'])}*{x[0]} + {integ}"
        elif st.kind == "sos":
            u = declare(f"const.cd_u{i}")
            y = declare(f"const.cd_y{i}")
            assign(u, f"{x[0]}*{_number(st.data['sos'].gain)}")
            sections = st.data["sos"].sections
            for j, sec in enumerate(sections):
                a, b, c, d = [declare(f"const.cd_s{i}_{j}_{k}") for k in range(4)]
                values = zip(sec.coeffs(), [u, a, b, c, d], [1, 1, 1, -1, -1])
                expr = " + ".join(f"{_number(coef * sign)}*{value}" for coef, value, sign in values)
                assign(y, expr, st.lo if j == len(sections) - 1 else None,
                       st.hi if j == len(sections) - 1 else None)
                step += [f"let {b} = {a}", f"let {a} = {u}", f"let {d} = {c}",
                         f"let {c} = {y}", f"let {u} = {y}"]
            expr = u
        elif st.kind == "gain":
            expr = f"{_number(st.data['k'])}*{x[0]}"
        elif st.kind == "sum":
            expr = " + ".join(f"{_number(g)}*{v}" for g, v in zip(st.signs, x))
        elif st.kind == "select":
            from .control.codegen import SELECT_THRESHOLD
            expr = f"({x[0]} gt {_number(SELECT_THRESHOLD)} ? {x[1]} : {x[2]})"
        elif st.kind == "mul":
            expr = "*".join(x)
        elif st.kind == "div":
            den = "*".join(x[1:])
            expr = f"(({den}) <> 0 ? {x[0]}/({den}) : 0)"
        else:
            expr = x[0]
        assign(target, expr, st.lo, st.hi)

    for st in pl.steps:
        for signal in st.data["outs"] if st.kind == "fn" else [st.id]:
            step.append(f"alter V{node(signal)} = {names[signal]}")
    for i, bid in enumerate(loop.outputs):
        output = loop.outputs[bid]
        bounds = (output['frequency_min'], output['frequency_max']) if output.get('modulation') == 'vco' else (0, 1)
        applied = declare(f"const.cd_duty{i}", bounds[0])
        value = _clamp(names[bid], *bounds)
        if output.get('modulation') == 'gate':
            step += ["if const.cd_index eq 0", f"alter Vcd_gate_{i}_enable = 1", "end"] if not resume else []
            value = f"({names[bid]} gt {GATE_THRESHOLD} ? 1 : 0)"
            trace.append(names[bid])
            columns.append(f"command_{_safe(bid)}")
        elif cfg.pwm_bits:
            scale = 2 ** cfg.pwm_bits
            value = f"floor(({value})*{scale} + 0.5)/{scale}"
        queue = [declare(f"const.cd_q{i}_{j}", bounds[0]) for j in range(cfg.delay_samples)]
        new_value = queue[-1] if queue else value
        if exact_knots and output.get("modulation") == "gate" and output["dead_time"]:
            first = "" if resume else "(const.cd_index eq 0) or "
            step += [f"if {first}(({new_value}) ne {applied})",
                     f"let const.cd_change_tick = const.cd_index + {offset}",
                     f"alter Vcd_gate_{i}_changed = const.cd_change_tick", "end"]
        step.append(f"let {applied} = {new_value}")
        for j in range(len(queue) - 1, 0, -1):
            step.append(f"let {queue[j]} = {queue[j-1]}")
        if queue:
            step.append(f"let {queue[0]} = {value}")
        step.append(f"alter V{duty_node(loop, bid)} = {applied}")
        trace.append(applied)
        columns.append(_safe(drive_column(loop, bid)))
    for block, writer in writers.items():
        for state in programs[block].states:
            trace.append(writer.var(state))
            columns.append(f"state_{block}__{state.name}")
    assert columns == trace_columns(loop)
    step += [f"let {name} = {value}" for name, value in delayed]
    for column, value in zip(columns, trace):
        init.append(f"let const.cd_trace_{column} = vector({count})")
        step.append(f"let const.cd_trace_{column}[const.cd_index] = {value}")
    # $& substitution formats scalars with only six significant digits. Keep
    # times as literals and use vector expressions for alter and recorded data.
    vectors = " ".join(f"cd_trace_{c}" for c in columns[1:])
    # Each vector in a .save card consumes one ngspice debug-condition ID.
    check = [f"if abs(const.cd_time - (const.cd_index + {offset}) * {_number(pl.ts)}) gt {_number(pl.ts * SAMPLE_TIME_TOL)}",
             "echo Error: transient stopped before the scheduled control sample", "quit 1", "end"]
    if resume:
        # ngspice stores no point at t = 0 under uic: the part's first sample is
        # taken at its first solver point (within one max_step of the boundary)
        # and recorded at the boundary itself.
        check = ["if const.cd_index eq 0", f"if const.cd_time gt {_number(first_point)}",
                 "echo Error: the continued part's first point is later than its first control sample", "quit 1",
                 "end", "let const.cd_time = 0", "else", *check, "end"]
    body = [f"let const.cd_break = const.cd_index + {1 + saved_vectors}", "delete $&const.cd_break",
            "let const.cd_time = time[length(time)-1]", *check, *step]
    # ngspice tests every scheduled stop at every time point, so stops are
    # scheduled STOP_CHUNK at a time while the run is paused at the previous
    # chunk's last sample. Stop numbers stay sequential after any saved vectors.
    # a continued part starts from the previous part's final controller values
    script = ["set numdgt=16", *init, *(f"let {name} = {_number(value)}" for name, value in (initial or {}).items())]
    if exact_knots:
        # The breakpoint number on the physical clock is an integer. Install
        # only the next stop, even for long power-electronics switching runs.
        script += [f"stop when v(cd_sample_tick) ge {offset}", "run", "set cd_tranplot = $curplot",
                   "let const.cd_index = 0", f"while const.cd_index < {count}", *body,
                   "let const.cd_index = const.cd_index + 1", f"if const.cd_index lt {count}",
                   f"let const.cd_next_tick = const.cd_index + {offset}",
                   "stop when v(cd_sample_tick) ge $&const.cd_next_tick",
                   "resume", "end", "end"]
    else:
        for start in range(0, count, STOP_CHUNK):
            end = min(count, start + STOP_CHUNK)
            script += [f"stop when time ge {_number((i + offset - 1 - TIME_TOL) * pl.ts)}"
                       for i in range(start + 1, end + 1)]
            script += ["run", "set cd_tranplot = $curplot", "let const.cd_index = 0"] if start == 0 else ["resume"]
            script += [f"while const.cd_index < {end}", *body, f"if const.cd_index lt {end - 1}", "resume", "end",
                       "let const.cd_index = const.cd_index + 1", "end"]
    return [*script, "resume",
            "setplot const", "setscale cd_trace_time_s", "set wr_singlescale", "set wr_vecnames",
            "wrdata digital_samples.dat " + vectors, "setplot $cd_tranplot", "echo CD_DIGITAL_COMPLETE"]


def state_names(script: list[str]) -> list[str]:
    """The controller's scalar variables (integrators, filter and C states, held outputs) in a script."""
    import re
    names = []
    for line in script:
        m = re.fullmatch(r"let (const\.cd_\w+) = [-+0-9.eE]+", line.strip())
        if m and not m[1].startswith("const.cd_trace_") and m[1] not in names:
            names.append(m[1])
    return names


def inspect(loop, stop: float, stage: Path, *, limit: int = MAX_SAMPLES) -> dict:
    """Check the complete sample log and report short periodic output candidates."""
    path = stage / "digital_samples.dat"
    if not path.is_file():
        raise ClosedLoopError("数字控制采样记录缺失")
    lines = path.read_text(encoding="ascii").splitlines()
    columns = trace_columns(loop)
    if not lines or lines[0].split() != [f"cd_trace_{c}" for c in columns]:
        raise ClosedLoopError("数字控制采样记录列名错误")
    try:
        rows = [[float(v) for v in line.split()] for line in lines[1:] if line.strip()]
    except ValueError:
        raise ClosedLoopError("数字控制采样记录包含非数值") from None
    if len(rows) != sample_count(loop, stop, limit=limit):
        raise ClosedLoopError("数字控制采样记录未覆盖完整时间范围")
    for i, row in enumerate(rows, 1):
        if (len(row) != len(columns) or not all(map(math.isfinite, row))
                or not math.isclose(row[0], i * loop.plan.ts, rel_tol=1e-10, abs_tol=loop.plan.ts * SAMPLE_TIME_TOL)):
            raise ClosedLoopError("数字控制采样记录的数值或采样时刻错误")
    with (stage / "digital.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)
    candidates, gates, messages = [], {}, []
    cfg = loop.digital
    for bid in loop.outputs:
        values = [r[columns.index(_safe(drive_column(loop, bid)))] for r in rows]
        if loop.outputs[bid].get('modulation') == 'gate':
            commands = [r[columns.index(f"command_{_safe(bid)}")] for r in rows]
            gates[bid] = gate_report(values, commands, loop.plan.ts, loop.outputs[bid])
            if gates[bid]["non_binary_commands"]:
                messages.append(f"{bid} 有 {gates[bid]['non_binary_commands']} 拍命令不是 0 或 1，"
                                f"已按大于 {GATE_THRESHOLD:g} 导通处理；请检查 C 代码的门极输出")
            continue
        tolerance = (0.25 / 2 ** cfg.pwm_bits if cfg.pwm_bits else
                     COMMAND_REL_TOL * max(1, max(map(abs, values))))
        for period in range(2, min(MAX_PERIOD, len(rows) // MIN_CYCLES) + 1):
            tail = values[-MIN_CYCLES * period:]
            if max(tail) - min(tail) <= tolerance:
                continue
            if any(abs(tail[k] - tail[k-period]) > tolerance for k in range(period, len(tail))):
                continue
            # Require the physical input to repeat too, excluding an output
            # stuck against a periodic quantizer while startup still drifts.
            repeated = True
            for inp in loop.plan.inputs:
                signal = [r[columns.index(f"raw_{inp}")] for r in rows[-MIN_CYCLES * period:]]
                adc = cfg.adc.get(inp)
                eps = (adc["max"] - adc["min"]) / 2 ** adc["bits"] / 4 if adc else 1e-7 * max(1, max(map(abs, signal)))
                repeated &= all(abs(signal[k] - signal[k-period]) <= eps for k in range(period, len(signal)))
            if repeated:
                measure = 'frequency_peak_to_peak_hz' if loop.outputs[bid].get('modulation') == 'vco' else 'duty_peak_to_peak'
                candidates.append({"output": bid, "period_samples": period,
                                   "frequency_hz": loop.plan.fs / period,
                                   measure: max(tail) - min(tail)})
                break
    messages += [f"{c['output']} 出现周期 {c['period_samples']} 拍的重复振荡，疑似量化极限环。请增加采样量化分辨率或定点字长并比较尾段波形。"
                 for c in candidates]
    check = replay(loop, rows, columns)
    if check.get("max_abs_error") is not None and not check["ok"]:
        messages.append(f"ngspice 控制脚本与 Python 参考控制器逐拍结果最大相差 {check['max_abs_error']:.3g}，"
                        "超出数值舍入范围；请保留本次 digital.csv 并报告")
    return {"samples": len(rows), "fs_hz": loop.plan.fs, "delay_samples": cfg.delay_samples,
            "execution": execution(loop), "candidate_cycles": candidates,
            **({"gates": gates} if gates else {}), "replay": check, "messages": messages}


REPLAY_REL_TOL = 1e-9   # ngspice and Python math libraries differ by a few ulps per operation


def replay(loop, rows, columns) -> dict:
    """Feed the recorded input samples through codegen.simulate and compare each output sample.

    The Python reference runs C blocks through the same checked subset; its
    results match the compiled C (tests compare against gcc where available).
    Quantized or delayed digital settings are covered by their own tests.
    """
    cfg = loop.digital
    if cfg.delay_samples or cfg.adc or cfg.pwm_bits or cfg.word_bits is not None:
        return {"ok": None, "reason": "quantized_or_delayed"}
    from .control.codegen import CodeError, simulate
    inputs = {bid: [r[columns.index(f"sample_{bid}")] for r in rows] for bid in loop.plan.inputs}
    try:
        reference = simulate(loop.plan, inputs)
    except CodeError as exc:
        return {"ok": False, "reason": "reference_failed", "message": str(exc)}
    worst, per_output = 0.0, {}
    for bid, cfg_out in loop.outputs.items():
        modulation = cfg_out.get("modulation")
        column = f"command_{_safe(bid)}" if modulation == "gate" else _safe(drive_column(loop, bid))
        lo, hi = ((cfg_out["frequency_min"], cfg_out["frequency_max"]) if modulation == "vco" else
                  (None, None) if modulation in ("gate", "sps") else (0.0, 1.0))
        recorded = [r[columns.index(column)] for r in rows]
        expected = [min(max(v, lo), hi) if lo is not None else v for v in reference[bid]]
        scale = max(1.0, *(abs(v) for v in expected)) if expected else 1.0
        error = max((abs(a - b) for a, b in zip(recorded, expected)), default=0.0)
        per_output[bid] = {"max_abs_error": error, "scale": scale}
        worst = max(worst, error / scale)
    return {"ok": worst <= REPLAY_REL_TOL, "compared_samples": len(rows), "max_abs_error":
            max((o["max_abs_error"] for o in per_output.values()), default=0.0),
            "outputs": per_output, "reference": "codegen.simulate (Python, C subset)"}


def execution(loop) -> dict:
    """The executed timing contract, saved with every run."""
    return {"mode": "sampled", "first_sample_s": loop.plan.ts, "ts_s": loop.plan.ts,
            "input_read": "same_instant", "output_update": "same_instant_after_compute",
            "delay_samples": loop.digital.delay_samples,
            "state_commit": "once_per_sample_after_body", "initial_output": 0,
            "c_blocks": sorted(c_programs(loop))}


def gate_report(applied, commands, ts, cfg, keep=40) -> dict:
    """Switching instants and the shortest on/off pulses of one direct gate output.

    ``applied[k]`` holds from sample k + 1 (time (k + 1) Ts) until the next sample.
    """
    times, durations = [], {1: [], 0: []}
    level, since = 0.0, 0.0                 # before the first sample the state is off
    for k, value in enumerate(applied):
        t = (k + 1) * ts
        if value != level:
            times.append(t)
            if since or level:
                durations[int(level)].append(t - since)
            level, since = value, t
    on = sum(applied) / len(applied) if applied else 0.0
    dead = cfg.get("dead_time", 0.0)
    shortest_on = min(durations[1], default=None)
    return {"transitions": len(times), "first_transitions_s": times[:keep],
            "shortest_on_s": shortest_on, "shortest_off_s": min(durations[0], default=None),
            "on_fraction": on, "dead_time_s": dead,
            "shortest_on_after_dead_time_s": None if shortest_on is None else shortest_on - dead,
            "complement": list(cfg.get("complement", [])),
            "non_binary_commands": sum(1 for c in commands if c not in (0.0, 1.0))}
