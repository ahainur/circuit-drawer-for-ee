"""Efficiency points of a batch reading: where they lie and the efficiency_estimate call (README 第五节 3、3f).

A batch reads an efficiency off its own run.  The only losses in that run are the conduction paths of the
simulation, so the number is an upper bound and the row stays undecided (design_margin.CONDUCTION_ONLY_NOTE).
Tier 1 decides the item with efficiency_estimate (ngspice plus datasheet device losses) at points: every
case the item names; on a bank that discharges or charges through a range, both ends and the middle of the
range in each case (3f iii); each point a short switching run of at least evidence.MIN_CYCLES whole cycles,
with its half-step twin.  Before 2026-12-05 the close-out listed such a row as a gap the program could not
fill, and the designer set each point up by hand (12-05 supercap: one point of the eighteen).

This module finds the points of one reading in the batch's own record of the case; it reads, it never
runs the solver.

1. Where: the instants the record's bank voltage crosses each level (the item's start and end levels and
   their middle), inside the item's window (the report's window_s).  An item without such a range has one
   point, at the middle of its window.
2. The circuit: the case as the batch ran it (its circuit.json beside the record).  efficiency_estimate with
   at_s runs it once, saving the whole state before each instant, and continues each point on the switching
   model from there (efficiency.run_points): the controller's own state comes with it.  A table set up by
   hand at the operating point starts its controller from zero (12-05 supercap: the isolation latch stayed
   open and the bus fell from 12 V to 2.4 V in 21 ms).
3. The call: the item's ports (the bank's voltage and current probes for an item whose source is the
   storage, the input's otherwise; the output's), each current's sign the one that makes its port power
   positive in the record around the first instant, the window the last evidence.MIN_CYCLES whole cycles,
   every capacitor but the bank as storage (its energy change counts as output), and the power_file
   choose_parts bound to this circuit (its ``parts``; power_file); what is missing for a complete estimate is
   said (a switch or diode the file has no data for, no file bound at all).
4. What the record read at each instant (``expect``): a point's report is compared with it before it
   stands for the case.
"""
from __future__ import annotations

import csv
import json
import math
from pathlib import Path

SIGN_SPAN_S = 5e-3       # the stretch of record, centred on the instant, that gives each port current's sign
LABEL = "补效率点：在电容组电压的两端和中点各跑一个开关短窗，按器件手册算损耗（efficiency_estimate），再跑一次步长减半"


class PointError(ValueError):
    """The points of a reading cannot be made from its record; the message says why."""


def _number(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def levels(indicator: dict, storage_probe: str | None) -> tuple[float, float] | None:
    """(from, to) of the bank voltage the item is read over, when its window is two crossings of the bank's
    own probe (start and end of the same signal); None otherwise."""
    start, end = indicator.get("start"), indicator.get("end")
    if not (isinstance(start, dict) and isinstance(end, dict) and storage_probe):
        return None
    name = storage_probe.lstrip("-")
    if start.get("signal") != name or end.get("signal") != name:
        return None
    a, b = start.get("level"), end.get("level")
    return (float(a), float(b)) if _number(a) and _number(b) and a != b else None


# ---------------------------------------------------------------- the record

def _probe(bench_probes: dict, role: str) -> tuple[str, float] | None:
    """(probe name, sign) of a bench role: "-isource" is isource with its sign turned."""
    name = (bench_probes or {}).get(role)
    if not isinstance(name, str) or not name:
        return None
    return (name[1:], -1.0) if name.startswith("-") else (name, 1.0)


class Record:
    """The columns of a batch record a set of points needs, over a stretch of time."""

    def __init__(self, path: Path, names: list[str], span: tuple[float, float] | None = None):
        self.path = Path(path)
        with self.path.open(encoding="utf-8", newline="") as stream:
            reader = csv.reader(stream)
            header = next(reader)
            self.header = header
            index = {}
            for k, col in enumerate(header[1:], 1):
                index.setdefault(col.rsplit("_", 1)[0], k)
            self.names = [n for n in dict.fromkeys(names) if n in index]
            cols = [index[n] for n in self.names]
            self.t, self.data = [], {n: [] for n in self.names}
            lo, hi = span if span else (-math.inf, math.inf)
            for row in reader:
                if not row:
                    continue
                t = float(row[0])
                if t < lo:
                    continue
                if t > hi:
                    break
                self.t.append(t)
                for n, k in zip(self.names, cols):
                    self.data[n].append(float(row[k]))
        if len(self.t) < 2:
            raise PointError(f"记录 {self.path.name} 在 {lo:g}～{hi:g} s 之间没有数据")

    def at(self, name: str, t: float) -> float | None:
        """The value of a column at t, interpolated between the two records around it."""
        if name not in self.data:
            return None
        ts, ys = self.t, self.data[name]
        if t <= ts[0]:
            return ys[0]
        if t >= ts[-1]:
            return ys[-1]
        lo, hi = 0, len(ts) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if ts[mid] <= t:
                lo = mid
            else:
                hi = mid
        f = (t - ts[lo]) / (ts[hi] - ts[lo]) if ts[hi] > ts[lo] else 0.0
        return ys[lo] + f * (ys[hi] - ys[lo])

    def crossing(self, name: str, level: float, after: float, before: float, falling: bool | None = None) -> float | None:
        """The first instant in [after, before] the column passes ``level``, interpolated, going down when
        ``falling`` (up when False, either way when None).  The interpolated instant itself must lie in
        [after, before]: a crossing in the sample step just outside is not one inside."""
        ts, ys = self.t, self.data.get(name)
        if ys is None:
            return None
        for k in range(1, len(ts)):
            if ts[k] < after:
                continue
            if ts[k - 1] > before:
                break
            a, b = ys[k - 1] - level, ys[k] - level
            if a == b or not (a == 0 or b == 0 or a * b < 0):
                continue
            if falling is not None and (b < a) != falling:
                continue
            t = ts[k - 1] + (ts[k] - ts[k - 1]) * a / (a - b)
            if after <= t <= before:
                return t
        return None

    def sample_before(self, t: float) -> float:
        """The last sample strictly before ``t`` (the first one when none is)."""
        before = [x for x in self.t if x < t]
        return before[-1] if before else self.t[0]

    def sample_after(self, t: float) -> float:
        """The first sample strictly after ``t`` (the last one when none is)."""
        return next((x for x in self.t if x > t), self.t[-1])

    def step_around(self, t: float) -> float:
        """The record's sample step at ``t`` (the larger of the two around it)."""
        ts = self.t
        k = next((k for k in range(len(ts)) if ts[k] >= t), len(ts) - 1)
        return max((ts[j] - ts[j - 1] for j in (k, k + 1) if 0 < j < len(ts)), default=0.0)

    def mean(self, fn, a: float, b: float) -> float | None:
        """Time mean of fn(row values) over [a, b] (trapezoids)."""
        ts = self.t
        rows = [k for k in range(len(ts)) if a <= ts[k] <= b]
        if len(rows) < 2:
            return None
        total = 0.0
        for k0, k1 in zip(rows, rows[1:]):
            y0 = fn({n: self.data[n][k0] for n in self.names})
            y1 = fn({n: self.data[n][k1] for n in self.names})
            total += 0.5 * (y0 + y1) * (ts[k1] - ts[k0])
        return total / (ts[rows[-1]] - ts[rows[0]])


# ---------------------------------------------------------------- parts data and ports

def power_file(output_dir: Path, table: dict, bound: dict | None = None) -> tuple[str | None, list[str], str | None]:
    """(the device data file bound to this circuit, the circuit's switches and diodes it has no device data
    for, why no file is given).

    The file is the one choose_parts bound to the circuit (``parts.power_file`` of the table, or ``bound``:
    the same field of the candidate asked about, whose design values are the batch's): never a file found in
    the workspace by its device names and age.  A newer selection made for another version of the circuit
    names the same switches (review of #424), and the selection sets their Ron, which the points switch."""
    from . import spice
    root = Path(output_dir).parent
    kinds = {e["id"]: e["kind"] for e in table.get("elements", []) if isinstance(e, dict)}
    devices_kinds = {k for k in spice.PWM_SWITCHES} | {"D", "igbt"}
    wanted = sorted(ref for ref, kind in kinds.items() if kind in devices_kinds)
    own = table.get("parts") if isinstance(table.get("parts"), dict) else None
    parts = own if own and own.get("power_file") else bound if isinstance(bound, dict) else None
    pf = parts.get("power_file") if parts else None
    if not isinstance(pf, str) or not pf:
        return None, wanted, "这版电路没有绑定器件选型（parts.power_file）"
    try:
        path = (root / pf).resolve()
        if not path.is_relative_to(root.resolve()):
            raise ValueError
        spec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, wanted, f"这版电路绑定的器件文件 {pf} 读不出来"
    devices = spec.get("devices") if isinstance(spec, dict) else None
    if not isinstance(devices, dict) or not devices:
        return None, wanted, f"这版电路绑定的器件文件 {pf} 里没有器件"
    if stray := sorted(set(devices) - set(kinds)):
        return None, wanted, f"这版电路绑定的器件文件 {pf} 写的 {'、'.join(stray)} 不是这个电路的元件"
    return pf, [ref for ref in wanted if ref not in devices], None


def ports(bench: dict, indicator: dict, record: Record, t: float) -> tuple[list[dict], list[dict], list[str]]:
    """(input ports, output ports, what is missing) of efficiency_estimate for this item, each current's sign
    the one that makes its port power positive in the record over SIGN_SPAN_S around t."""
    probes = bench.get("probes") or {}
    storage = indicator.get("source", "input") == "storage"
    roles = [("input", "storage_voltage" if storage else "input_voltage", "storage_current" if storage else "input_current"),
             ("output", "output_voltage", "output_current")]
    got, missing = {"input": [], "output": []}, []
    for side, vrole, irole in roles:
        v, i = _probe(probes, vrole), _probe(probes, irole)
        if v is None or i is None:
            role = vrole if v is None else irole
            if isinstance(probes.get(role), list):
                missing.append(f"bench.probes.{role} 是多通道，需核对各功率端口的电压和电流配对")
            else:
                missing.append(f"bench.probes 缺 {role}")
            continue
        (vn, _), (iname, _) = v, i
        p = record.mean(lambda r, vn=vn, iname=iname: r[vn] * r[iname], t - SIGN_SPAN_S / 2, t + SIGN_SPAN_S / 2) \
            if vn in record.names and iname in record.names else None
        if p is None:
            missing.append(f"记录里读不到 {vn}、{iname}")
            continue
        got[side].append({"voltage": vn, "current": iname, "current_sign": 1 if p >= 0 else -1})
    return got["input"], got["output"], missing


def port_energy(record, ins, outs, start, end, expected_sha):
    """Integrate terminal v*i at actual sample times. This excludes internal energy and loss corrections."""
    from . import efficiency, run_records
    if not expected_sha or expected_sha != run_records._sha(record.path):
        raise PointError("端口能量需要原批次的完整波形及其匹配的 SHA-256")
    times = record.t
    if (not times[0] <= start < end <= times[-1] or not all(map(math.isfinite, times))
            or any(t1 <= t0 for t0, t1 in zip(times, times[1:]))):
        raise PointError("端口能量的时间轴不连续递增或未覆盖两个端点")
    if not any(start < t < end for t in times):
        raise PointError("端口能量的两个端点之间没有采样")
    if len(ins) != 1 or len(outs) != 1 or ins[0]["current"] == outs[0]["current"]:
        raise PointError("需要独立的储能端口和负载端口测量")
    ports = [*ins, *outs]
    for port in ports:
        efficiency._port_indices(record.header, port)
    # Interpolate voltage and current separately at the two crossings. Clipping
    # to the nearest row (or interpolating power instead) changes the energy.
    def energy(port):
        v, i = port["voltage"], port["current"]
        def at(t):
            return record.at(v, t) * record.at(i, t)

        before, last = start, at(start)
        area = 0.
        for k, t in enumerate(times):
            if start < t < end:
                p = record.data[v][k] * record.data[i][k]
                area += (last + p) * .5 * (t - before)
                before, last = t, p
        total = (area + (last + at(end)) * .5 * (end - before)) * port["current_sign"]
        if not math.isfinite(total) or total <= 0:
            raise PointError("端口净能量非正或无效，请核对电流方向与取样窗")
        return total

    return {"window_s": [start, end], "storage_port_j": energy(ins[0]), "load_port_j": energy(outs[0]),
            "input": ins[0], "output": outs[0], "waveforms_sha256": expected_sha,
            "note": "仅为本批次端口积分，电流方向按起点附近的功率推断。尚需核对供电隔离、内部储能变化和器件损耗，不作效率判定。"}


# ---------------------------------------------------------------- the points of one reading

def commanded_delivery(delivery: dict, table: dict, case, report_file: str) -> dict:
    """Reapply only the declared controller setpoints to a copy of the delivery.

    Never copy a value from the case under test. A bench source is already
    excluded from the stage digest. A controller input remains fully hashed.
    """
    from . import checkpoint_reading, spec_run
    from .layout import Layout
    commands = (delivery.get("bench") or {}).get("commands") or {}
    if not commands and not (table.get("bench") or {}).get("commands"):
        return delivery
    layout = Layout.from_dict(delivery)
    bench = spec_run.bench_of(layout)
    if commands != ((table.get("bench") or {}).get("commands") or {}):
        raise PointError("工况与交付电路的台架指令不同，请核对 bench.commands")
    if not any("input" in c for c in commands.values()):
        return delivery
    try:
        source = json.loads(Path(report_file).with_name(checkpoint_reading.INPUT_FILE).read_text(encoding="utf-8"))
        used = source.get("bench")
        if used is None:
            used = source["table"]["bench"]
        if (used.get("commands") or {}) != commands or case is None:
            raise PointError("查不到与交付电路匹配的工况指令，请核对指标表和 bench.commands")
    except (OSError, KeyError, TypeError, AttributeError, json.JSONDecodeError):
        raise PointError("读不到这批工况的台架指令，请核对 checkpoint-input.json") from None
    target = layout.to_dict()
    changed = False
    for field, value in spec_run.command_values(bench, case.values).items():
        if "input" in commands[field]:
            entry = target["closed_loop"]["inputs"][commands[field]["input"]]
            # The exact digest also distinguishes a JSON integer from a float.
            changed |= json.dumps(entry["value"]) != json.dumps(value)
            entry["value"] = value
    return target if changed else delivery


def other_stage(table: dict, delivery: dict, base_dir=None, *, require_digest=False) -> str | None:
    """None when the case table (as plan_row gives it) has the delivery circuit's power-stage and controller
    digest, the one plan_evidence checks the points against; else the two digests, for the reader.  A table
    whose controller file cannot be read is left to the run that needs it (None), unless we would
    be issuing a separate target for a commanded controller, which requires a positive match."""
    from . import efficiency
    from .layout import Layout
    try:
        got, want = (efficiency.stage_sha256(efficiency.resolved_layout(Layout.from_dict(t), base_dir).to_dict())
                     for t in (table, delivery))
    except (ValueError, OSError, KeyError, TypeError):
        if require_digest:
            raise PointError("读不到控制器或电路版本，不能确认本工况的效率核对对象") from None
        return None
    return None if got == want else f"批次 {got[:12]}，交付 {want[:12]}"


def plan_row(row: dict, indicator: dict, report_file: str, output_dir: Path, profile: str | None = None,
             base_dir=None, settings: dict | None = None, bound: dict | None = None) -> dict:
    """The points of one batch efficiency reading (indicator, case, bench setting): the case's circuit as the
    batch ran it (``table``), the instants, the efficiency_estimate arguments and what is missing.  Raises
    PointError when its record cannot give them.  ``bound``: the parts binding of the candidate asked about
    (power_file)."""
    from . import evidence, spec_run
    from .layout import Layout
    from .spice import make_deck
    from .waveform_source import run_signature
    try:
        report = json.loads(Path(report_file).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        raise PointError("读数那一批的报告读不出来") from None
    got = next((r for r in report.get("results", [])
                if r.get("indicator") == row.get("indicator") and r.get("case") == row.get("case")), None)
    # the part of the window after a start-up it holds, when the batch found one: a point in the start-up is no
    # operating point of the design
    window = ((got or {}).get("steady_part") or {}).get("window_s") or (got or {}).get("window_s")
    if not (isinstance(window, list) and len(window) == 2 and all(_number(x) for x in window) and window[1] > window[0]):
        raise PointError("报告里没有这项读数的取样窗（window_s），定不下效率点的时刻")
    folder = Path(report_file).parent / str(row.get("case"))
    path = folder / "waveforms.csv"
    if not path.is_file():
        raise PointError(f"这个工况的批量记录 {path.name} 不在了（已清理）：重跑这个工况后再补效率点")
    try:
        table = json.loads((folder / "circuit.json").read_text(encoding="utf-8"))
        manifest = json.loads((folder / "record.json").read_text(encoding="utf-8"))
        ran = manifest["key"]["signature"]
    except (OSError, ValueError, KeyError, TypeError):
        raise PointError("这个工况的电路（circuit.json）或运行记录（record.json）不在了：重跑这个工况后再补效率点") from None
    try:
        lay = Layout.from_dict(table)
        from .long_run import streamed_output
        # Rebuild a completed batch only to verify its electrical identity, including dense cycle runs.
        with streamed_output(True):
            same = run_signature(make_deck(lay, profile or "ieee-single", base_dir)) == ran
    except (ValueError, OSError):
        same = False
    used = spec_run.bench_of(lay, table.get("bench"))
    store_probe = _probe(used.get("probes") or {}, "storage_voltage")
    span = levels(indicator, store_probe[0] if store_probe else None)
    names = [p["name"] for p in (table.get("simulation") or {}).get("probes") or []
             if isinstance(p, dict) and p.get("kind") in ("voltage", "current") and isinstance(p.get("name"), str)]
    a, b = window
    record = Record(path, names, (a - SIGN_SPAN_S, b + SIGN_SPAN_S))
    if span:
        # the three levels in the direction the bank travels between the item's start and end levels, in
        # time order, inside the item's own window (its ends to within a sample step, where the grader
        # interpolated them): 12-06 review of #424 found a recharge just before a discharge window
        # gave 13 and 12 V on the way up, before the window, and in the wrong order
        # A level is looked for inside the window first.  Only where the window has no crossing of it does
        # the search reach out, and then only into the sample pair that sets the window's end: the grader
        # times a crossing at the first sample past it, so the start's own crossing may lie between that
        # sample and the one before (re-review of #424, 12-06: reaching out by the larger step around the
        # start took a dip to 12.9 V and back 0.9 ms before a window whose start sample is itself 13 V).
        hi, lo = span
        falling = hi > lo
        where, after = [], a
        levels_ = (("起点", hi), ("中点", (hi + lo) / 2), ("终点", lo))
        for n, (label, level) in enumerate(levels_):
            t = record.crossing(store_probe[0], level, after, b, falling)
            if t is None and n == 0:
                t = record.crossing(store_probe[0], level, record.sample_before(a), b, falling)
            elif t is None and n == len(levels_) - 1:
                t = record.crossing(store_probe[0], level, after, record.sample_after(b), falling)
            if t is None:
                raise PointError(f"取样窗 {a:.6g}～{b:.6g} s 里电容组电压没有{'降' if falling else '升'}过 {level:g} V")
            where.append((f"{label} {level:g} V", t))
            after = t
    else:
        where = [("取样窗中点", (a + b) / 2)]
    notes = [] if same else ["这个工况的 circuit.json 重建出的网表和批量那次的运行指纹对不上（程序版本不同）：效率点按现在的程序重跑这个工况"]
    own = {k: v for k, v in (settings or {}).items() if k not in ("max_steps", "max_control_samples")}
    if own:
        # the switching model of the points needs the design's own numerical settings (12-05 supercap: without
        # node_capacitance every point stopped at a body diode within 5 us); the averaged run takes them too,
        # as the averaged stage of two stages does
        table["simulation"]["transient"].update(own)
        notes.append("数值设置取自这版设计自己的开关模型仿真（平均段和开关段都用）："
                     + "、".join(f"{k} {v}" for k, v in own.items()))
    else:
        # review 12-06: a selection changes Ron, and the batch settings were never tried on the switching model of
        # this design (12-05: without node_capacitance every point stopped at a body diode)
        notes.append("这版设计没有开关模型仿真可参照数值设置，沿用批量工况的设置；选型改了开关 Ron 等参数时，"
                     "先用 simulate_candidate 在这版设计上跑一次开关模型，再调 close_out，数值设置就取自那次")
    pf, lacking, unbound = power_file(output_dir, table, bound)
    if pf is not None and table.get("parts") in (None, {}) and isinstance(bound, dict) \
            and bound.get("power_file") == pf:
        # a selection that only bound the device file after the batch (no Ron changed, the design fingerprint
        # the same): the case as the batch ran it, with the binding its points are estimated with.  The power-
        # stage digest holds parts, so without it the points never match the delivery circuit (review of
        # #500, 12-05 fixed project: cases 5-7 read "version mismatch" even with the delivery named).  The
        # binding does not enter the netlist; a case bound to another file keeps its own (power_file above).
        table["parts"] = json.loads(json.dumps(bound))
    store = used.get("storage")
    kinds = {e["id"]: e["kind"] for e in table.get("elements", []) if isinstance(e, dict)}
    caps = sorted(ref for ref, kind in kinds.items() if kind == "C" and ref != store)
    ins, outs, missing = ports(used, indicator, record, where[0][1])
    diagnostic = {}
    if span and span[0] > span[1] and indicator.get("source") == "storage" and same and not missing:
        try:
            diagnostic["port_energy"] = port_energy(record, ins, outs, where[0][1], where[-1][1], manifest.get("sha256"))
        except (ValueError, OSError) as exc:
            notes.append(f"未列整段端口能量。{exc}")
    points = []
    for label, t in where:
        expect = {role: v for role in ("storage_voltage", "storage_current", "output_voltage", "output_current")
                  if (p := _probe(used.get("probes") or {}, role)) and (v := record.at(p[0], t)) is not None}
        points.append({"label": label, "at_s": round(t, 9), "expect": expect})
    if pf is None:
        missing.insert(0, f"{unbound}：先在这版电路上用 choose_parts 选器件（开关模型、最重工况），选型会把开关的 Ron "
                          "等改成所选器件的；用它返回的候选重跑这几个工况（run_design_cases，平均模型的工况按记录复用），"
                          "再 close_out，效率点按绑定的器件文件给出")
    elif lacking:
        missing.insert(0, f"器件数据文件 {pf} 里没有 {'、'.join(lacking)} 的器件数据：这几个器件的损耗算不进去，"
                          "效率估算会标“不完整”；用 choose_parts 选型（parts 参数可点名）或在 devices 里补器件手册数据")
    return {"table": table, "points": points, "power_file": pf, "missing": missing, "notes": notes, **diagnostic,
            "window_s": [a, b], "record": str(path), "switching_hz": evidence._switching_hz(table),
            "arguments": {"input": ins, "output": outs, "window": f"last:{evidence.MIN_CYCLES}",
                          "at_s": [p["at_s"] for p in points],
                          **({"minimum": indicator["min"]} if type(indicator.get("min")) in (int, float)
                             and 0 < indicator["min"] <= 1 else {}),
                          **({"storage": caps} if caps else {}), **({"power_file": pf} if pf else {})}}

