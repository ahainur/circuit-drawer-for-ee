"""Match an outside waveform reading to the bench and measurement of a particular batch case."""
import json
from pathlib import Path

from . import design_flow, design_page, design_spec, run_budget, same_unit, spec_evidence, spec_run, waveform_readout
from .layout import Layout

INPUT_FILE = "checkpoint-input.json"


def save(folder: Path, layout: Layout, spec: dict, bench: dict | None) -> str:
    # Keep the unfitted circuit once. Partial batches need to check cases they never simulated.
    path = folder / INPUT_FILE
    path.write_text(json.dumps({"table": layout.to_dict(), "spec": spec, "bench": bench}, ensure_ascii=False),
                    encoding="utf-8")
    return design_flow.stored_digest(path)


def _same_setting(a, b):
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same_setting(v, b[k]) for k, v in a.items())
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same_setting(x, y) for x, y in zip(a, b))
    return design_page.same(a, b)


def _signal(table, signal):
    raw = signal.lstrip("-").removeprefix(waveform_readout.PERIOD_AVG)
    return (signal.startswith("-"), same_unit._probe(table, raw))


def _method(ind, spec, rule):
    quantity = ind["quantity"]
    if quantity in ("output_voltage", "output_current", "output_ripple") or (
            quantity == "input_current" and spec.get("input", {}).get("kind") == "ac" and "average" not in rule):
        role = "output_voltage" if quantity == "output_ripple" else quantity
        return spec_run.port_statistic(ind, spec, rule), [role]
    if quantity in spec_run.AC_READINGS:
        side, statistic = spec_run.AC_READINGS[quantity]
        roles = (["input_voltage", "input_current"] if quantity == "power_factor" else
                 [side + ("_current" if quantity == "thd_input_current" else "_voltage")])
        return statistic, roles
    if quantity == "input_current" and not rule.get("average", ind.get("average")):
        return "abs_peak", [quantity]
    if quantity == "storage_voltage":
        return "samples", [quantity]
    return None, []


class CaseReadings:
    """Rebuild case settings only for claimed readings. Reuse the verified CSV context across indicators."""
    def __init__(self, workspace, batch):
        self.workspace = workspace
        self.records = {}
        self.cases = {}
        path = Path(batch["report_file"]).with_name(INPUT_FILE)
        self.input = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        self.output_bandwidth_hz = None     # the measuring bandwidth the problem states for its output voltage
        if self.input:
            layout = Layout.from_dict(self.input["table"])
            self.spec = self.input["spec"]
            self.layout, self.bench = spec_run.measured_load(layout, spec_run.bench_of(layout, self.input["bench"]))
            self.output_bandwidth_hz = self.bench.get("output_bandwidth_hz")
            self.values = {case.id: case.values for case in design_spec.cases(self.spec)}
            self.indicators = {ind["id"]: ind for ind in self.spec["indicators"]}

    def match(self, reading, iid, case):
        """Return (time compression, reason if supplementary). Contradictory settings or channels are errors."""
        if not self.input:
            return None, "旧批量报告没有保存原题测台，无法核实这条补充读数的工况"
        if case not in self.cases:
            layout, ctx = spec_run.apply_case(self.layout, self.bench, self.values[case], self.spec, check_rows=False)
            self.cases[case] = (layout.to_dict(), ctx)
        expected, ctx = self.cases[case]
        source = reading["source"]
        if run_budget.kept_windows(Path(source)):
            return ctx["k"], "整段记录已按硬盘预算删除，只剩取样窗，核对不了它是不是仿真时写下的那一份"
        if source not in self.records:
            _, found = same_unit._record(self.workspace, source)
            self.records[source] = found["table"]
        actual = self.records[source]
        for key, settings in expected["simulation"]["components"].items():
            if not _same_setting(settings, actual["simulation"]["components"].get(key)):
                raise ValueError(f"{case} 的 {key} 设定与这份波形的实际仿真不同，请用该工况的记录")
        if not _same_setting((expected.get("closed_loop") or {}).get("inputs"), (actual.get("closed_loop") or {}).get("inputs")):
            raise ValueError(f"{case} 的控制器给定与这份仿真记录不同")
        ind = self.indicators[iid]
        rule = spec_evidence.rule(self.spec, ind) or {}
        statistic, roles = _method(ind, self.spec, rule)
        if not statistic:
            return ctx["k"], "这项需按原题专用读法核对，单条波形读数仅作补充"
        if reading["statistic"] != statistic:
            raise ValueError(f"{iid} 要用 statistic={statistic} 读，此记录用的是 {reading['statistic']}")
        probes = self.bench["probes"]
        wanted = []
        for role in roles:
            names = probes.get(role)
            if not names:
                return ctx["k"], f"原题测台未绑定 {role} 通道"
            wanted.extend([names] if isinstance(names, str) else names)
        want = [_signal(expected, name) for name in wanted]
        got = [_signal(actual, name) for name in reading["signals"]]
        if (any(probe is None for _, probe in want) or len(got) != len(want)
                or not all(p in got for p in want) or statistic == "power_factor" and got != want):
            raise ValueError(f"{iid} 要读原题测点 {'、'.join(wanted)}，当前记录的通道或方向不同")
        if ind.get("average") == 0 and any(s.lstrip("-").startswith(waveform_readout.PERIOD_AVG)
                                            for s in reading["signals"]):
            raise ValueError(f"{iid} 要求记录的瞬时采样，不能使用开关周期平均的读数")
        if rule.get("model") == "hardware" or rule.get("model") == "switching" and ctx["model"] != "switching":
            return ctx["k"], "原题要求的实物或开关模型与这份记录不同"
        start = 0. if spec_evidence.full(rule) else spec_run._native_start(ind, ctx, self.spec)
        stop = ctx["stop"]
        edges = [rule[k]["signal"] for k in ("start", "end", "entry", "while", "cycle") if k in rule]
        if edges:
            channels = []
            for signal in edges:
                names = probes.get(signal, signal)
                channels.extend([names] if isinstance(names, str) else names)
            wave = spec_run.Wave(Path(source), self.bench, signals=channels)
            lo, hi, observed = spec_evidence.observe(rule, wave, ctx, capture_start=0. if "cycle" in rule else start)
            if lo is None or hi is None or observed["missing"]:
                return ctx["k"], "记录未覆盖原题要求的触发或周期条件"
            start, stop = max(start, wave.t[lo]), wave.t[hi]
        if statistic == "ripple_vpp":
            stop = min(stop, start + waveform_readout.RIPPLE_DURATION)
        window = reading.get("requested_window") or reading.get("window") or []
        # The native interval may begin between recorded samples.
        eps = max(spec_evidence.clock_tol(ctx["stop"]), ctx["recorded_transient"]["step"])
        span = reading.get("recorded_span")
        if ((span and (span[0] > start + eps or span[1] < stop - eps))
                or not span and "记录范围以外" in (reading.get("note") or "")):
            return ctx["k"], "仿真记录本身没有覆盖原题的取样窗口"
        if len(window) != 2 or abs(window[0] - start) > eps or abs(window[1] - stop) > eps:
            return ctx["k"], f"读数窗口与原题工况 {start:.9g}～{stop:.9g} s 不同"
        return ctx["k"], None

    def transient_issues(self, iid, case, reading):
        if case not in self.cases:
            return []
        _, ctx = self.cases[case]
        return spec_run.transient_issues(self.indicators[iid], {"coverage": {"raw_s": reading.get("window")}}, ctx)
