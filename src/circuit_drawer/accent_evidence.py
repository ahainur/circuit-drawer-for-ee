"""What the accents of a main circuit may say: its switching states and one period of its currents and voltages.

Taken from the circuit's own simulation (``auto_modes``), which is run once and kept beside the drafts under the signature of
the circuit, so a changed circuit is never explained by an old run.  Circuits it does not take (an ac supply, a machine) or that
need longer than ``LIMIT_S`` give their finished records instead: curves, but no switching states."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time

import numpy as np

from .figure_accents import Evidence

LIMIT_S = 90.0              # for one recognition run inside a draft
LONGER = (1, 4, 15)         # times the duration of the project, for a circuit that has not settled by its end
SAMPLES = 400               # of one period
REPEATS = .04               # mean difference of two periods, as a share of the curve, up to which a record is steady
JOINED = .01                # of the period: a gap between two pieces of one state that nobody sees


def _resampled(times, columns: dict[str, list[float]], begin: float, end: float) -> dict[str, list[float]]:
    at = np.linspace(begin, end, SAMPLES + 1)
    return {name: [float(f"{v:.5g}") for v in np.interp(at, times, values)] for name, values in columns.items()}


def _longer(layout, times: float):
    """The circuit with a longer run, recorded over the same length at its end."""
    from .layout import Layout
    from .spice import number
    if times == 1:
        return layout
    raw = layout.to_dict()
    transient = raw["simulation"]["transient"]
    more = number(transient["stop"], "stop") * (times - 1)
    for key in ("stop", "start", "fine_start"):
        if transient.get(key) not in (None, 0, "0"):
            transient[key] = f"{number(transient[key], key) + more:.9g}"
    return Layout.from_dict(raw)


def _table(path: Path, begin: float, end: float) -> tuple[list[float], dict[str, list[float]]]:
    """The rows of a record between two times, one before and one after included."""
    before, times, rows = None, [], []
    with path.open(encoding="utf-8-sig") as stream:
        head = [c.strip() for c in next(stream).split(",")]
        for line in stream:
            t = float(line[:line.index(",")])
            if t < begin:
                before = line
                continue
            if before is not None:
                rows.append([float(v) for v in before.split(",")])
                before = None
            rows.append([float(v) for v in line.split(",")])
            if t > end:
                break
    columns = list(zip(*rows)) if rows else [()] * len(head)
    times = list(columns[0])
    return times, {name: list(values) for name, values in zip(head[1:], columns[1:])}


def of_run(result: dict, folder: Path) -> Evidence | None:
    """The evidence of a finished recognition run; None where its states do not repeat."""
    if not result.get("ready") or not result.get("main"):
        return None
    begin, end = result["window"]
    period, traces = result["period_s"], {}
    end = begin + period
    for name, mark in (("device_states.csv", ""), ("waveforms.csv", "probe:")):
        times, columns = _table(Path(folder) / name, begin, end)
        if len(times) < 3:
            return None
        traces |= _resampled(times, {mark + key: values for key, values in columns.items()}, begin, end)
    at = {s["index"]: ((s["begin"] - begin) / period, (s["end"] - begin) / period) for s in result["segments"]}
    modes = []
    for mode in result["main"]:
        spans: list[tuple[float, float]] = []
        for a, b in sorted(at[i] for i in mode["segments"] if i in at):
            a, b = max(0.0, a), min(1.0, b)
            if b <= a:
                continue
            if spans and a - spans[-1][1] < JOINED:
                spans[-1] = (spans[-1][0], b)
            else:
                spans.append((a, b))
        modes.append({"mode": {k: mode["mode"][k] for k in ("on", "loops")}, "fraction": mode["fraction"], "spans": spans})
    return Evidence(period, modes, traces)


def _kept(path: Path) -> tuple[Evidence | None, str] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if "why" in data:
            return None if data.get("limit_s", LIMIT_S) < LIMIT_S else (None, data["why"])
        return Evidence(data["period"], [{**m, "spans": [tuple(s) for s in m["spans"]]} for m in data["modes"]], data["traces"]), ""
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _finished(folders, signature: str) -> Evidence | None:
    """A recognition run of the workspace that belongs to this very circuit."""
    for folder in folders:
        for pattern in ("run-*/candidates.json", "*/run-*/candidates.json"):
            for path in Path(folder).glob(pattern) if Path(folder).is_dir() else ():
                try:
                    result = json.loads(path.read_text(encoding="utf-8"))
                    if result.get("signature") == signature and (got := of_run(result, path.parent)):
                        return got
                except (OSError, ValueError, KeyError, TypeError, IndexError):
                    continue
    return None


def gather(raw: dict, profile: str, base_dir: Path, *, folders=(), store: Path | None = None) -> tuple[Evidence | None, str]:
    """(switching states and one period of the circuit, "" or why there is none)."""
    from . import auto_modes
    from .layout import Layout
    from .spice import SpiceCancelled, SpiceTimeout, brief
    if not isinstance(raw.get("simulation"), dict) or not raw["simulation"].get("components"):
        return None, "工程里没有仿真设置"
    try:
        layout = Layout.from_dict({k: v for k, v in raw.items() if k not in ("profile", "regions", "blocks", "callouts")})
        signature = auto_modes.physical_signature(auto_modes.make_deck(layout, profile, base_dir))
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return None, f"仿真设置还不完整（{exc}）"
    kept = Path(store) / f"{signature[:20]}.json" if store else None
    found = _kept(kept) if kept is not None else None
    if found is not None and found[0] is not None:
        return found
    got, why, slow = _finished(folders, signature), "", False       # one finished since a failure was kept goes before it
    if got is None and found is not None:
        return found
    if got is None:
        with tempfile.TemporaryDirectory(prefix="cd_accents_") as folder:
            begun, last = time.monotonic(), 0.0
            for times in LONGER:
                left = LIMIT_S - (time.monotonic() - begun)
                if last * times > left:         # ``last``: what the project's own duration took
                    break
                try:
                    result = auto_modes.run(_longer(layout, times), folder, profile=profile, base_dir=base_dir, timeout=left,
                                            should_stop=lambda: time.monotonic() - begun > LIMIT_S)
                    home = Path(next(f for f in result["files"] if str(f).endswith("candidates.json"))).parent
                    got = of_run(result, home)
                    why = "" if got else result.get("reason") or "开关状态没有逐周期重复"
                except (SpiceTimeout, SpiceCancelled):
                    why, slow = why or f"模态识别 {LIMIT_S:.0f} s 内没有算完；先用 identify_modes 单独跑一次，再出稿就能用上", not why
                    break
                except (ValueError, OSError) as exc:
                    why = why or brief(exc)
                    break
                last = last or time.monotonic() - begun
                if got or all(c["ok"] for c in result["steady"]):       # only a circuit that is still settling gets more time
                    break
    if kept is not None:
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text(json.dumps({"period": got.period, "modes": got.modes, "traces": got.traces} if got else
                                   {"why": why, **({"limit_s": LIMIT_S} if slow else {})}, ensure_ascii=False), encoding="utf-8")
    return got, why


def of_step(csv: Path, raw: dict, window) -> dict | None:
    """What a load step in the window of a record does: {"from", "to", "curves", "changes"}, averaged over the switching period.

    None unless the load current rests, changes once and rests again."""
    from .spice import number
    bench = raw.get("bench") if isinstance(raw.get("bench"), dict) else {}
    role = str((bench.get("probes") or {}).get("output_current") or "")
    load, toward = role.lstrip("-"), -1 if role.startswith("-") else 1       # the probe may point against the load current
    if not load or not window:
        return None
    components = (raw.get("simulation") or {}).get("components") or {}
    try:
        times, columns = _table(Path(csv), float(window[0]), float(window[1]))
        speeds = [number(c["frequency"], "frequency") for c in components.values() if isinstance(c, dict) and c.get("frequency")]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if f"{load}_A" not in columns or len(times) < 60 or not speeds:
        return None
    n = 2400
    grid = np.linspace(times[0], times[-1], n)
    width = max(1, round(n / max(1e-12, times[-1] - times[0]) / min(speeds)))

    def average(values):
        out = np.interp(grid, times, values)
        kernel = np.ones(width) / width
        for _ in range(2 if width > 1 else 0):
            out = np.convolve(np.pad(out, width, mode="edge"), kernel, "same")[width:-width]
        return out
    current = toward * average(columns[f"{load}_A"])            # as the load draws it; the channels below stay as they are measured
    # the first change in the window, up to the next one
    before, reach = float(np.median(current[:n // 20])), float(current.max() - current.min())
    if reach < .1 * max(abs(before), 1e-9):
        return None
    away = np.abs(current - before) > .1 * reach
    at = int(away.argmax())
    after = float(np.median(current[at + n // 50:at + n // 16]))
    size = abs(after - before)
    settled = np.abs(current - after) < .15 * size
    begin = at + n // 50 + 2 * width
    if at < n // 40 or size < .1 * max(abs(before), abs(after)) or begin >= n or not settled[begin]:
        return None
    end = begin + int((~settled[begin:]).argmax()) if (~settled[begin:]).any() else n
    end = min(end, n - 1) - (2 * width + n // 100 if end < n else 0)
    if end - at < n // 12:
        return None
    after = float(np.median(current[begin + (end - begin) // 2:end]))       # a load may still be creeping up right after the step
    curves, changes = {}, {}
    for name, values in columns.items():
        base, unit = name.rpartition("_")[::2]
        if unit not in ("V", "A"):
            continue
        v = average(values)
        rest, late = float(np.median(v[:max(1, at - width - n // 100)])), float(np.median(v[end - (end - at) // 5:end]))
        changes[base] = (late - rest) / max(abs(late), abs(rest), 1e-12)
        # a little rest, the dip or rise, and the way back
        peak = at + int(np.abs(v[at:end] - rest).argmax())
        shown = min(end, at + max(n // 12, 5 * (peak - at)))
        lead = max(1, (shown - at) // 6)
        cut = v[max(0, at - lead):shown + 1]
        curves[base] = [float(f"{q:.5g}") for q in np.interp(np.linspace(0, len(cut) - 1, 81), np.arange(len(cut)), cut)]
    return {"from": f"{before:.3g}", "to": f"{after:.3g} A", "curves": curves, "changes": changes}


def of_record(csv: Path, raw: dict) -> Evidence | None:
    """The last whole period of a finished record: of the mains where the circuit has ac sources, else of the switches, and then
    only where it repeats the one before."""
    from .spice import number
    components = {k: v for k, v in ((raw.get("simulation") or {}).get("components") or {}).items() if isinstance(v, dict)}
    kinds = {e["id"]: e["kind"] for e in raw.get("elements") or []}
    try:
        mains = {number(v["wave"]["frequency"], "frequency") for k, v in components.items()
                 if kinds.get(k) == "vac" and isinstance(v.get("wave"), dict) and v["wave"].get("kind") == "sine"}
        speeds = mains or {number(v["frequency"], "frequency") for v in components.values() if v.get("frequency")}
        if len(speeds) != 1 or not mains and "vac" in kinds.values():
            return None
        period = 1 / next(iter(speeds))
        with Path(csv).open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 65536))
            last = float(stream.read().decode("ascii", "ignore").strip().splitlines()[-1].split(",")[0])
        times, columns = _table(Path(csv), last - 2 * period, last)
    except (OSError, ValueError, KeyError, ZeroDivisionError, IndexError):
        return None
    if len(times) < 40 or times[-1] - times[0] < .98 * period:
        return None
    named = {"probe:" + k: v for k, v in columns.items()}
    if sum(t > last - period for t in times) < 40:
        return None
    one = _resampled(times, named, last - period, last)
    before = _resampled(times, named, last - 2 * period, last - period) if times[-1] - times[0] >= 1.98 * period else {}
    if not mains:
        if not before:
            return None
        for name, values in one.items():
            now, then = np.array(values), np.array(before[name])
            if np.abs(now - then).mean() > REPEATS * max(np.abs(now).mean(), 1e-9):
                return None
    return Evidence(period, [], one, bool(mains), before)
