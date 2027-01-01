"""Submission checks that a reading comes from the device itself and from one unchanged unit.

the review of the 2013 A unattended trial run (2026-12-01) lost two items on how the work was
shown, not on the circuit: the problem asked the device to measure and show its power factor, and
the submission had no meter in the device (the PF was computed by the judge's script); the problem
asked for a power factor settable from 0.80 to 1.00, and the five set-points were shown on two
different builds (775/351 nF in one, 541/421 nF in the other).  A bench examiner would have marked
both down the same way.  Two checks make those requirements testable:

1. check_device_meter.  A quantity the device must measure and show (PF, output voltage, current) is
   a signal of the device's controller: computed from the controller's own sampled inputs and
   recorded with a ``control`` probe.  The check follows that signal back through the controller and
   requires at least one sampled (``probe``) input on its way (a constant or a set-point is not a
   meter), then reads it (its mean over the window: what the display shows) against an independent
   reading of the same window from the circuit's own voltage and current channels (the reference
   meter of the bench), within the absolute error the problem allows.  The result says what is
   implemented in the device, what the reference is, and what is still unverified.

2. check_setpoint_sweep.  A quantity the problem makes settable over a range is shown on one unit:
   every run has the same parts and values, the same wiring, the same controller and protection, and
   the same bench declarations.  Only the declared setting inputs (``closed_loop.inputs.<name>``,
   their ``value`` or ``values``) and the test excitation (the bench's input source, its load, the
   sources bench.commands sets; the timetables of the bench's own switches; initial conditions; the
   operator's presses) may differ.  Both ends of the range are run, and a mid-point the check picks
   from the unit's own fingerprint (so it cannot be chosen before the design is frozen, and any
   change to the design moves it); each run's reading must be within the tolerance of its set-point.

Neither check judges an acceptance item; they say whether the evidence for one is the device's own.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

try:
    from typing_extensions import TypedDict
except ImportError:  # pydantic needs typing_extensions' TypedDict before Python 3.12
    from typing import TypedDict

MAX_POINTS = 8
MAX_RUNS = 12
MAX_SETTINGS = 4
MAX_SHOWN = 20                    # differences listed in a result
MIDDLE = (0.25, 0.75)             # the checked mid-point lies in the middle half of the range
# drawing-only fields of a control table: where a block sits and what it prints
COSMETIC = frozenset({"at", "size", "text", "label", "label_pos", "title", "profile", "note", "via", "texts",
                      "regions", "breaks", "closed", "freq", "anchor", "callouts", "annotations"})
TIMETABLE = ("state", "delay", "initial", "transition")  # a bench part's switching times, starting state, edge law
CIRCUIT_PROBES = ("voltage", "current")
_MISSING = object()


class SameUnitError(ValueError):
    pass


class _ReadingSignals(TypedDict):
    signals: list[str]
    statistic: str


class Reading(_ReadingSignals, total=False):
    frequency_hz: float
    cycle_signal: str
    harmonics: int
    unit: str


class MeterPoint(TypedDict):
    path: str
    window: list[float]


class SweepRun(TypedDict):
    path: str
    setpoint: float
    window: list[float]


# ---------------------------------------------------------------- records and their circuits
def _record(ws, path: str) -> tuple[Path, dict]:
    from . import quick_screen
    from .waveform_publish import PublishError, _inline_control, circuit_of
    source = ws._path(path)
    quick_screen.refuse(source, "同一台装置的核对")
    if source.suffix.lower() != ".csv" or not source.is_file():
        raise SameUnitError(f"{path}：请给工作目录下仿真记录的 CSV")
    try:
        found = circuit_of(source, ws.root)
        table = found["table"]
        folders = [p for p in (found.get("base_dir"), source.parent, ws.root) if p]
        _inline_control(table, [Path(p) for p in folders])
    except PublishError as exc:
        raise SameUnitError(f"{path}：{exc}") from None
    stamp = source.with_name(source.name + ".source.json")
    if stamp.is_file():
        try:
            signed = json.loads(stamp.read_text(encoding="utf-8"))
            want = signed.get("sha256")
        except (OSError, ValueError, AttributeError):
            want = None
        if not isinstance(want, str) or _sha(source) != want:
            raise SameUnitError(f"{path}：记录与仿真时写下的 SHA-256 不一致（文件被改过），不能作为装置的读数")
        if found["origin"] == "simulate_candidate":
            from .layout import Layout
            from .spice import make_deck
            from .waveform_source import run_signature
            deck = make_deck(Layout.from_dict(table), found["profile"] or "ieee-single", found["base_dir"])
            if signed.get("signature") != run_signature(deck):
                raise SameUnitError(f"{path}：当前电路或控制器与仿真记录的网表签名不符，请用原运行的电路")
    return source, {**found, "table": table}


def _sha(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def _window(window, what: str) -> list[float]:
    if (not isinstance(window, (list, tuple)) or len(window) != 2
            or not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in window)
            or window[0] >= window[1]):
        raise SameUnitError(f"{what}：window 写 [起, 止] 秒，起小于止")
    return [float(window[0]), float(window[1])]


def _reading_args(reading) -> dict:
    from .waveform_readout import STATISTICS
    if not isinstance(reading, dict) or not isinstance(reading.get("signals"), list) or not reading["signals"] \
            or not all(isinstance(s, str) and s.strip() for s in reading["signals"]):
        raise SameUnitError("读数写 {signals: [通道…], statistic, frequency_hz?, cycle_signal?, harmonics?, unit?}")
    statistic = reading.get("statistic")
    if statistic not in STATISTICS or statistic in ("samples", "ripple_vpp", "peak_to_peak"):
        raise SameUnitError(f"statistic 用 {'、'.join(s for s in STATISTICS if s not in ('samples', 'ripple_vpp', 'peak_to_peak'))} 之一")
    bad = set(reading) - {"signals", "statistic", "frequency_hz", "cycle_signal", "harmonics", "unit"}
    if bad:
        raise SameUnitError(f"读数不支持字段 {', '.join(sorted(bad))}")
    return {k: reading[k] for k in ("signals", "statistic", "frequency_hz", "cycle_signal", "harmonics", "unit")
            if reading.get(k) is not None}


def _read(source: Path, reading: dict, window: list[float]) -> dict:
    """One reading of a record's window without limits: {value, window_s, missing}."""
    from . import evidence
    from .spec_run import SpecRunError
    signals = reading["signals"]
    try:
        wave = evidence._load(source, signals, reading.get("cycle_signal"))
        unit = evidence._unit_of(wave, signals, reading.get("unit"))
        got = evidence._read(wave, signals, reading["statistic"], window, unit=unit,
                             frequency_hz=reading.get("frequency_hz"), cycle_signal=reading.get("cycle_signal"),
                             harmonics=reading.get("harmonics"))
    except (SpecRunError, ValueError) as exc:
        raise SameUnitError(f"{source.name}：{exc}") from None
    out = {"value": got.get("value"), "window_s": got.get("window_s"), "missing": list(got.get("missing") or []),
           "unit": got.get("unit")}
    if reading["statistic"] != "power_factor" and len(signals) > 1:
        out["channels"] = {s: c.get("value") for s, c in (got.get("channels") or {}).items()}
    return out


def _probe(table: dict, signal: str) -> dict | None:
    """The simulation probe behind a record column or probe name ("pf" or "pf_1")."""
    name = signal.lstrip("-")
    probes = [p for p in ((table.get("simulation") or {}).get("probes") or []) if isinstance(p, dict)]
    for candidate in (name, name.rsplit("_", 1)[0] if "_" in name else None):
        hit = [p for p in probes if p.get("name") == candidate]
        if candidate and len(hit) == 1:
            return hit[0]
    return None


def _physical_channels(table, reading):
    signals = reading["signals"] + ([reading["cycle_signal"]] if reading.get("cycle_signal") else [])
    kinds = []
    for name in signals:
        probe = _probe(table, name)
        if not probe or probe.get("kind") not in CIRCUIT_PROBES:
            raise SameUnitError(f"参考通道 {name} 需要来自电路的电压或电流探针")
        kinds.append(probe["kind"])
    if reading["statistic"] == "power_factor" and kinds[:len(reading["signals"])] != ["voltage", "current"]:
        raise SameUnitError("功率因数的参考通道应依次为电压、电流探针")
    return signals


# ---------------------------------------------------------------- where a controller signal comes from
def trace(table: dict, base_dir, signal: str) -> dict:
    """The controller inputs a controller signal is computed from: {found, measured: {input: probe}, fixed}."""
    from . import closed_loop
    loop = table.get("closed_loop")
    if not isinstance(loop, dict) or "control" not in loop:
        return {"found": False, "note": "电路没有 closed_loop 控制器，读数不是装置控制器算出来的"}
    try:
        _, plan, _ = closed_loop.controller(loop["control"], base_dir)
    except Exception as exc:  # the controller cannot be read: nothing can be traced
        return {"found": False, "note": f"控制表读不出：{str(exc).splitlines()[0][:200]}"}
    producers = {}
    for st in plan.steps:
        for sig in (st.data.get("outs") or [] if st.kind == "fn" else [st.id]):
            producers[sig] = st
    if signal not in producers and signal not in plan.inputs:
        return {"found": False, "note": f"{signal} 不是控制器方块算出的信号（保护、选择按钮的状态不是表计读数）"}
    seen, stack, reached, blocks = set(), [signal], set(), []
    while stack:
        sig = stack.pop()
        if sig in seen:
            continue
        seen.add(sig)
        if sig in plan.inputs:
            reached.add(sig)
            continue
        st = producers.get(sig)
        if st is not None:
            blocks.append(st.id)
            stack.extend(st.srcs)
    inputs = loop.get("inputs") if isinstance(loop.get("inputs"), dict) else {}
    measured = {b: inputs[b]["probe"] for b in sorted(reached) if isinstance(inputs.get(b), dict) and "probe" in inputs[b]}
    return {"found": True, "measured": measured, "fixed": sorted(reached - set(measured)),
            "blocks": list(dict.fromkeys(blocks))}


# ---------------------------------------------------------------- what makes one unit
def _canon(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    return value


def _flatten(value, prefix: str, out: dict, skip=frozenset()) -> None:
    if isinstance(value, dict):
        for k in sorted(value):
            if k not in skip:
                _flatten(value[k], f"{prefix}.{k}", out, skip)
    elif isinstance(value, list) and any(isinstance(v, (dict, list)) for v in value):
        for i, v in enumerate(value):
            key = v.get("id") if isinstance(v, dict) and isinstance(v.get("id"), str) else i
            _flatten(v, f"{prefix}[{key}]", out, skip)
    else:
        out[prefix] = _canon(value)


def _bench(table: dict) -> tuple[set, set, dict]:
    """(the test excitation's parts, the bench's other parts, the bench section)."""
    bench = table.get("bench") if isinstance(table.get("bench"), dict) else {}
    load = bench.get("load")
    excitation = {bench.get("input"), *(load if isinstance(load, list) else [load]),
                  *[c.get("source") for c in (bench.get("commands") or {}).values() if isinstance(c, dict)]}
    held = {bench.get("storage"), bench.get("input_switch"),
            *[str(x) for x in bench.get("fixtures") or [] if isinstance(x, str)]}
    excitation.discard(None)
    held.discard(None)
    return excitation, held - excitation, bench


def unit_view(table: dict, settings=(), signals=()) -> dict:
    """{item: value} of everything one unit keeps from run to run.

    Left out: the declared setting inputs' value/values, the test excitation (bench input, load, the
    sources bench.commands sets), the timetables and starting state of the bench's own parts, every
    part's initial condition, the operator's presses (selector, protection reset), the probes and the
    solver settings, and where things are drawn."""
    excitation, held, bench = _bench(table)
    out = {}
    kinds = {e["id"]: e.get("kind") for e in table.get("elements", []) if isinstance(e, dict) and "id" in e}
    load = bench.get("load")
    loads = load if isinstance(load, list) else [load]
    controls = {v.get("source") for v in (bench.get("commands") or {}).values() if isinstance(v, dict)}
    for key in ("input", "input_switch", "load", "storage", "fixtures", "commands"):
        if key in bench:
            out[f"bench.{key}"] = _canon(bench[key])
    for e in table.get("elements") or []:
        if isinstance(e, dict) and isinstance(e.get("id"), str) and e.get("kind") != "port":
            out[f"器件 {e['id']}"] = e.get("kind")
    sim = table.get("simulation") or {}
    for key, value in sim.items():
        if key not in ("probes", "transient", "version", "components"):
            _flatten(value, f"simulation.{key}", out)
    for eid, cfg in (sim.get("components") or {}).items():
        if not isinstance(cfg, dict):
            out[eid] = _canon(cfg)
            continue
        for k, v in cfg.items():
            if eid in excitation and (
                    (eid in loads and kinds.get(eid) == "R" and k == "value")
                    or (eid in loads and kinds.get(eid) == "I" and k in ("dc", "wave"))
                    # the input's level, waveform and the case's own power-loss contact (spec_run.apply_case)
                    or (eid == bench.get("input") and kinds.get(eid) in ("V", "vac") and k in ("dc", "wave", "contact"))
                    or (eid in controls and kinds.get(eid) in ("V", "I") and k in ("dc", "wave"))):
                continue
            if k == "initial" or (eid in held and k in TIMETABLE):
                continue
            out[f"{eid}.{k}"] = _canon(v)
    for pin, net in (table.get("netlist") or {}).items():
        out[f"接线 {pin}"] = net
    loop = table.get("closed_loop")
    if isinstance(loop, dict):
        signals = list(signals) + [cfg["probe"] for cfg in (loop.get("inputs") or {}).values()
                                   if isinstance(cfg, dict) and isinstance(cfg.get("probe"), str)]
        for key, value in loop.items():
            if key == "note":
                continue
            if key == "inputs" and isinstance(value, dict):
                for name, cfg in value.items():
                    if not isinstance(cfg, dict):
                        out[f"closed_loop.inputs.{name}"] = _canon(cfg)
                        continue
                    for k, v in cfg.items():
                        if not (name in settings and k in ("value", "values")):
                            out[f"closed_loop.inputs.{name}.{k}"] = _canon(v)
            elif key == "selector":
                out["closed_loop.selector"] = "有"          # its presses are the operator's
                if isinstance(value, dict) and "width" in value:
                    out["closed_loop.selector.width"] = value["width"]
            elif key == "control" and isinstance(value, dict):
                for section, content in value.items():
                    if section not in COSMETIC:
                        _flatten(content, f"控制器.{section}", out, COSMETIC if section in ("links", "blocks") else ())
            elif key == "protection":
                _flatten(value, "closed_loop.protection", out, frozenset({"press"}))
            else:
                _flatten(value, f"closed_loop.{key}", out)
    for signal in set(signals):
        if probe := _probe(table, signal):
            _flatten(probe, f"探针 {probe['name']}", out)
    return out


def _plain(value):
    """A value as its number when it is one, so "10k", "10000" and 1e4 give the same fingerprint."""
    from .design_page import number
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return value
    x = number(value)
    return value if x is None or x != x else float(f"{x:.12g}")


def fingerprint(view: dict) -> str:
    """The unit's identity: writing a value another way ("775n", "0.775u") does not change it, so the
    mid-point setting it picks cannot be re-drawn without a real change to the design."""
    plain = {k: _plain(v) for k, v in view.items()}
    return hashlib.sha256(json.dumps(plain, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def differences(views: list[dict]) -> list[dict]:
    """Where each run's unit differs from the first run's."""
    first, out = views[0], []
    for i, view in enumerate(views[1:], 1):
        for key in sorted(set(first) | set(view)):
            a, b = first.get(key, _MISSING), view.get(key, _MISSING)
            if a is _MISSING or b is _MISSING or _plain(a) != _plain(b):
                out.append({"item": key, "runs": [0, i],
                            "values": ["（没有）" if a is _MISSING else a, "（没有）" if b is _MISSING else b]})
    return out


def _differences_text(diffs: list[dict]) -> str:
    shown = "；".join(f"{d['item']}：第 {d['runs'][0] + 1} 次 {d['values'][0]} / 第 {d['runs'][1] + 1} 次 {d['values'][1]}"
                     for d in diffs[:4])
    more = f"；另有 {len(diffs) - 4} 处" if len(diffs) > 4 else ""
    return shown + more


# ---------------------------------------------------------------- check 1: the device's own meter
def device_meter(ws, device_signal: str, reference: dict, points: list, tolerance: float) -> dict:
    if not isinstance(device_signal, str) or not device_signal.strip() or device_signal.startswith("-"):
        raise SameUnitError("device_signal 写作品读数的通道名（控制器信号的 control 探针，如 \"pf_meter\"），不加负号")
    device_signal = device_signal.strip()
    ref = _reading_args(reference)
    if type(tolerance) not in (int, float) or not math.isfinite(tolerance) or tolerance <= 0:
        raise SameUnitError("tolerance 写题目允许的绝对误差（如功率因数测量误差 ≤ 0.02 就写 0.02）")
    if not isinstance(points, list) or not 1 <= len(points) <= MAX_POINTS:
        raise SameUnitError(f"points 写 1～{MAX_POINTS} 个 {{path, window}}（同一台装置的几个工况）")
    if device_signal in [s.lstrip("-") for s in ref["signals"]]:
        raise SameUnitError("参考读数不能用作品读数通道本身")
    rows, views, unverified, failed = [], [], [], []
    for n, point in enumerate(points, 1):
        if not isinstance(point, dict) or not isinstance(point.get("path"), str):
            raise SameUnitError(f"points[{n - 1}] 写 {{path, window}}")
        window = _window(point.get("window"), f"points[{n - 1}]")
        source, found = _record(ws, point["path"])
        table = found["table"]
        probe = _probe(table, device_signal)
        # the reference is the bench's meter: the circuit's own voltage and current channels
        reference_signals = _physical_channels(table, ref)
        row = {"point": n, "path": str(source), "window_s": window}
        if probe is None:
            raise SameUnitError(f"{point['path']}：记录的电路里没有名为 {device_signal} 的测量通道")
        if probe.get("kind") == "control":
            t = trace(table, found.get("base_dir"), probe["signal"])
            row["device"] = {"probe": probe["name"], "controller_signal": probe["signal"], **t}
            if not t["found"]:
                failed.append(f"第 {n} 点：{t['note']}")
            elif not any((_probe(table, s) or {}).get("kind") in CIRCUIT_PROBES for s in t["measured"].values()):
                failed.append(f"第 {n} 点：作品读数 {probe['signal']} 只由定值输入 {'、'.join(t['fixed']) or '（无）'} 算出，"
                              "不来自任何采样输入，不是表计")
        else:
            row["device"] = {"probe": probe.get("name"), "kind": probe.get("kind")}
            unverified.append(f"第 {n} 点：作品读数 {device_signal} 是电路上的 {probe.get('kind')} 测量通道，"
                              "工具无法确认它是装置表计的输出（表计请做成控制器里的方块，用 control 探针记录）")
        dev = _read(source, {"signals": [device_signal], "statistic": "mean"}, window)
        lo = _read(source, {"signals": [device_signal], "statistic": "min"}, window)
        hi = _read(source, {"signals": [device_signal], "statistic": "max"}, window)
        refd = _read(source, ref, window)
        row["device_reading"] = {"mean": dev["value"], "min": lo["value"], "max": hi["value"]}
        row["reference_reading"] = refd["value"]
        missing = dev["missing"] + refd["missing"]
        if missing or dev["value"] is None or refd["value"] is None:
            row["status"] = "open"
            row["missing"] = missing or ["读数不全"]
            unverified.append(f"第 {n} 点：" + "；".join(row["missing"]))
        else:
            err = abs(dev["value"] - refd["value"])
            row.update(error=err, status="ok" if err <= tolerance else "fail")
            if err > tolerance:
                failed.append(f"第 {n} 点：作品读数 {dev['value']:.6g}，参考 {refd['value']:.6g}，误差 {err:.4g} > {tolerance:g}")
        rows.append(row)
        loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
        meter_inputs = row["device"].get("fixed", [])
        fixed = [k for k, v in (loop.get("inputs") or {}).items() if k not in meter_inputs
                 and isinstance(v, dict) and ("value" in v or "values" in v)]
        views.append(unit_view(table, fixed, [device_signal, *reference_signals]))
    diffs = differences(views) if len(views) > 1 else []
    if diffs:
        failed.append("这几个读数点不是同一台装置（除给定值外有改动）：" + _differences_text(diffs))
    refs = [r["reference_reading"] for r in rows if r["reference_reading"] is not None]
    if len(refs) < 2 or max(refs) - min(refs) <= 2 * tolerance:
        unverified.append("请补测两个参考读数相差超过两倍允许误差的工况，以区分随输入变化的表计和固定显示值")
    status = "fail" if failed else "open" if unverified else "ok"
    first = rows[0]["device"]
    implemented = (f"作品自带读数 {first.get('probe')}：控制器信号 {first['controller_signal']}，由采样输入 "
                   + "、".join(f"{b}（{p}）" for b, p in first.get("measured", {}).items()) + " 算出"
                   if first.get("measured") else f"作品读数通道 {first.get('probe')}（来源未确认）")
    sig = "、".join(ref["signals"])
    out = {"status": status, "tolerance": tolerance, "points": rows,
           "submission": {"implemented": implemented,
                          "reference": f"外部参考：记录里 {sig} 的 {ref['statistic']}（同一取样窗）",
                          "unverified": unverified, "failed": failed},
           "note": {"ok": f"作品读数与参考在 {len(rows)} 个工况的误差都不超过 {tolerance:g}；交卷写明读数来自装置自己的表计",
                    "open": "作品读数还不能确认：" + "；".join(unverified),
                    "fail": "；".join(failed)}[status]}
    if diffs:
        out["differences"] = diffs[:MAX_SHOWN]
    return out


# ---------------------------------------------------------------- check 2: set-points on one unit
def _position(selector, positions: int, at: float) -> int | None:
    from .design_page import number
    if not isinstance(selector, dict):
        return None
    width = number(selector.get("width", 1e-3))
    pos = selector.get("initial", 0)
    items = selector.get("press", [])
    for item in (items if isinstance(items, list) else [items]):
        t = number(item[0] if isinstance(item, list) else item)
        if t is None or width is None or t + width > at:
            break
        pos = item[1] if isinstance(item, list) else (pos + 1) % positions
    return pos


def _settings_of(table: dict, settings: list[str], at: float) -> dict:
    from .design_page import number
    loop = table.get("closed_loop") if isinstance(table.get("closed_loop"), dict) else {}
    inputs = loop.get("inputs") if isinstance(loop.get("inputs"), dict) else {}
    out = {}
    for name in settings:
        cfg = inputs.get(name)
        if not isinstance(cfg, dict) or not ("value" in cfg or "values" in cfg):
            have = sorted(k for k, v in inputs.items() if isinstance(v, dict) and ("value" in v or "values" in v))
            raise SameUnitError(f"closed_loop.inputs.{name} 不是定值给定（value 或 values），不能作为设定接口；"
                                f"这个电路的定值给定有 {'、'.join(have) or '（无）'}")
        if "value" in cfg:
            out[name] = number(cfg["value"])
        else:
            values = cfg["values"] if isinstance(cfg["values"], list) else []
            pos = _position(loop.get("selector"), len(values), at) if values else None
            out[name] = number(values[pos]) if pos is not None and 0 <= pos < len(values) else None
    return out


def _round_to(x: float, step: float) -> float:
    return float(f"{round(x / step) * step:.12g}")


def mid_point(view: dict, lo: float, hi: float, resolution: float | None) -> float:
    """A set-point inside the range picked from the unit's fingerprint: fixed once the design is."""
    frac = MIDDLE[0] + (MIDDLE[1] - MIDDLE[0]) * int(fingerprint(view)[:8], 16) / 0xFFFFFFFF
    x = lo + frac * (hi - lo)
    if resolution:
        last = math.ceil((hi - lo) / resolution - 1e-10) - 1
        if last < 1:
            raise SameUnitError("resolution 在范围两端之间没有可测中间点，请核对实际设定步进")
        index = min(last, max(1, round((x - lo) / resolution)))
        return float(f"{lo + index * resolution:.12g}")
    return _round_to(x, 10 ** math.floor(math.log10((hi - lo) / 100)))


def setpoint_sweep(ws, settings: list[str], runs: list, quantity: dict, setpoint_range: list, tolerance: float,
                   resolution: float | None = None) -> dict:
    if isinstance(settings, str):
        settings = [settings]
    if not isinstance(settings, list) or not 1 <= len(settings) <= MAX_SETTINGS \
            or not all(isinstance(s, str) and s for s in settings):
        raise SameUnitError(f"settings 写 1～{MAX_SETTINGS} 个设定接口：closed_loop.inputs 里的定值给定名（如 \"pfref\"）")
    q = _reading_args(quantity)
    if (not isinstance(setpoint_range, (list, tuple)) or len(setpoint_range) != 2
            or not all(type(x) in (int, float) and math.isfinite(x) for x in setpoint_range)
            or not setpoint_range[0] < setpoint_range[1]):
        raise SameUnitError("range 写题目给的设定范围 [下限, 上限]（如功率因数 0.80～1.00 写 [0.8, 1.0]）")
    lo, hi = float(setpoint_range[0]), float(setpoint_range[1])
    if type(tolerance) not in (int, float) or not math.isfinite(tolerance) or tolerance <= 0:
        raise SameUnitError("tolerance 写题目允许的设定误差（绝对值，与读数同单位）")
    if resolution is not None and (not isinstance(resolution, (int, float)) or isinstance(resolution, bool)
                                   or not 0 < resolution <= hi - lo):
        raise SameUnitError("resolution 写设定的步进（如 0.01），不超过设定范围")
    if not isinstance(runs, list) or not 2 <= len(runs) <= MAX_RUNS:
        raise SameUnitError(f"runs 写 2～{MAX_RUNS} 次运行 {{path, setpoint, window}}：同一台装置在各个设定下的记录"
                            "（同一份记录的不同时间窗也可以，按钮在运行中改设定时）")
    rows, views, failed, open_ = [], [], [], []
    by_stimulus = {}
    design = None
    for n, run in enumerate(runs, 1):
        if not isinstance(run, dict) or not isinstance(run.get("path"), str) \
                or type(run.get("setpoint")) not in (int, float) or not math.isfinite(run["setpoint"]):
            raise SameUnitError(f"runs[{n - 1}] 写 {{path, setpoint, window}}")
        window = _window(run.get("window"), f"runs[{n - 1}]")
        source, found = _record(ws, run["path"])
        table = found["table"]
        setting = _settings_of(table, settings, window[0])
        quantity_signals = _physical_channels(table, q)
        got = _read(source, q, window)
        row = {"run": n, "path": str(source), "setpoint": float(run["setpoint"]), "window_s": window,
               "settings": setting, "reading": got["value"]}
        if not lo <= run["setpoint"] <= hi:
            raise SameUnitError(f"第 {n} 次设定 {run['setpoint']:g} 在题目范围 {lo:g}～{hi:g} 以外")
        if got["missing"] or got["value"] is None:
            row.update(status="open", missing=got["missing"] or ["读数不全"])
            open_.append(f"第 {n} 次：" + "；".join(row["missing"]))
        else:
            err = abs(got["value"] - run["setpoint"])
            row.update(error=err, status="ok" if err <= tolerance else "fail")
            if err > tolerance:
                failed.append(f"第 {n} 次：设定 {run['setpoint']:g}，读数 {got['value']:.6g}，误差 {err:.4g} > {tolerance:g}")
        rows.append(row)
        views.append(unit_view(table, settings, quantity_signals))
        if design is None:
            design = unit_view(table, settings)
        excitation, fixtures, _ = _bench(table)
        components = (table.get("simulation") or {}).get("components") or {}
        stimulus = {}
        for part in excitation | fixtures:
            _flatten(components.get(part, {}), part, stimulus)
        by_stimulus.setdefault(fingerprint(stimulus), []).append(row)
    diffs = differences(views)
    if diffs:
        failed.insert(0, "这几次运行不是同一台装置：除声明的设定和测试激励外还有改动——" + _differences_text(diffs)
                      + "。同一次设定扫描只能改设定接口和测试激励，元件、接线、控制器和保护都要相同")
    # a set-point that moved without its setting: the reading changed for another reason
    by_setting = {}
    for row in rows:
        by_setting.setdefault(json.dumps(row["settings"], sort_keys=True), []).append(row)
    for group in by_setting.values():
        points = sorted({r["setpoint"] for r in group})
        if len(points) > 1 and not math.isclose(points[-1], points[0], rel_tol=1e-12, abs_tol=1e-14):
            failed.append("第 " + "、".join(str(r["run"]) for r in group) + " 次的设定接口取值相同，宣称的设定却不同"
                          f"（{'、'.join(f'{p:g}' for p in points)}）：读数的变化不是设定改出来的")
    cover = (hi - lo) * 1e-8
    middle = mid_point(design, lo, hi, resolution)
    required = [("下限", lo), ("上限", hi), ("工具选的中间点", middle)]
    def coverage_for(group):
        return [{"what": what, "setpoint": x, "covered": any(abs(r["setpoint"] - x) <= cover for r in group)}
                for what, x in required]
    group = max(by_stimulus.values(), key=lambda g: sum(c["covered"] for c in coverage_for(g)))
    coverage = coverage_for(group)
    absent = [c for c in coverage if not c["covered"]]
    status = "fail" if failed else "open" if (open_ or absent) else "ok"
    out = {"status": status, "settings": settings, "range": [lo, hi], "tolerance": tolerance, "runs": rows,
           "coverage": coverage, "coverage_runs": [r["run"] for r in group], "unit_fingerprint": fingerprint(design)[:16]}
    if diffs:
        out["differences"] = diffs[:MAX_SHOWN]
    if absent:
        out["next_step"] = ("保持同一输入、负载和测试台条件，只改设定接口 " + "、".join(settings) + "，再跑 "
                            + "、".join(f"{c['what']} {c['setpoint']:g}" for c in absent)
                            + "，把记录加进 runs 后再查。中间点由工具按这台装置的设计取，设计一改它就跟着变")
    notes = {"ok": f"同一台装置（元件、接线、控制器、保护都相同）在 {len(rows)} 个设定下读数都在 ±{tolerance:g} 以内，"
                   "覆盖两端和工具选的中间点",
             "open": "；".join(open_ + [f"还缺 {c['what']} {c['setpoint']:g} 的运行" for c in absent]),
             "fail": "；".join(failed)}
    out["note"] = notes[status]
    return out
