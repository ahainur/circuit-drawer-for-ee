"""Retain the solver's actual samples bracketing measured cycle levels, alongside the regular record."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from . import spec_evidence

NATIVE = "cycle-native.raw"
EXTRA = "cycle-edges.dat"
# Bound memory independently of both the length of the record and the number of channels.
CHUNK_VALUES = 128 * 1024


def rules_for(case, inds, spec):
    return [row["cycle"] for i in case.indicators
            if (row := spec_evidence.rule(spec, inds[i])) and row.get("cycle", {}).get("time_tolerance", 0) > 0]


def thresholds(deck, bench, rules):
    from . import waveform_readout
    from .spec_run import Wave, SpecRunError

    result = {}
    if any(col not in deck.probe_expressions for col in deck.columns[1:]):
        return result
    for rule in rules:
        if not rule.get("time_tolerance", 0) > 0:
            continue
        probe = (bench.get("probes") or {}).get(rule["signal"], rule["signal"])
        if isinstance(probe, list):
            probe = probe[0] if probe else None         # the same channel as Wave.role
        if not probe or probe.lstrip("-").startswith(waveform_readout.PERIOD_AVG):
            continue
        try:
            column = Wave.resolve(deck.columns[1:], probe)
        except SpecRunError:
            continue
        if column not in deck.probe_expressions:
            continue
        sign = -1 if probe.startswith("-") else 1
        levels = [p["value"] for p in rule["phases"]]
        tol = rule.get("tolerance", 0)
        cuts = {sign * (level + delta) for level in levels for delta in (-tol, tol)}
        cuts.update(sign * (a + b) / 2 for a, b in zip(levels, levels[1:] + levels[:1]))
        result.setdefault(deck.columns.index(column), set()).update(cuts)
    return {j: sorted(values) for j, values in result.items()}


def enable(deck, bench, case, inds, spec, scale=1):
    if case is None or getattr(deck, "cycle_edges", None):
        return
    if not (rules := rules_for(case, inds, spec)):
        return
    step = max(deck.step, (deck.fine or {}).get("step", 0)) * scale
    # A uniform record already inside half the time tolerance needs no duplicate native capture.
    cuts = thresholds(deck, bench, [rule for rule in rules if 2 * step > rule["time_tolerance"]])
    if not cuts:
        return
    from .control.codegen import SELECT_THRESHOLD
    for index in deck.comparator_columns:
        cuts[index] = sorted({*cuts.get(index, ()), SELECT_THRESHOLD})
    if "\nlinearize\n" in deck.text:
        deck.cycle_edges = cuts


def recipe(deck):
    return [[j, cuts] for j, cuts in sorted(deck.cycle_edges.items())]


def recording_signature(deck, engine=None):
    from .waveform_source import run_signature
    electrical = run_signature(deck, engine)
    if not getattr(deck, "cycle_edges", None):
        return electrical
    record = json.dumps([electrical, "cycle-edges-v1", recipe(deck)], separators=(",", ":"))
    return hashlib.sha256(record.encode()).hexdigest()


def restore(deck, saved):
    from .spice import SpiceError
    try:
        edges = saved["edges"]
        if not isinstance(edges, list) or any(
                type(j) is not int or not 0 < j < len(deck.columns) or not isinstance(cuts, list)
                or not all(type(x) in (int, float) and math.isfinite(x) for x in cuts) for j, cuts in edges):
            raise ValueError()
        deck.cycle_edges = dict(edges)
        if recording_signature(deck) != saved["signature"]:
            raise ValueError()
    except (TypeError, KeyError, ValueError, OverflowError) as exc:
        raise SpiceError("原录波设置与电路或保存的周期边沿不一致") from exc


def program(deck):
    # Only expressions already compiled for visible probes enter the program. Computing all probes on
    # one solver clock also preserves the other electrical readings in each additional CSV row.
    names = [f"cd_edge_{i}" for i in range(len(deck.columns) - 1)]
    commands = [f"let {name} = 0*time + ({deck.probe_expressions[col]})"
                for name, col in zip(names, deck.columns[1:])]
    commands += ["set filetype=binary", f"write {NATIVE} " + " ".join(names)]
    before, marker, after = deck.text.partition("\nlinearize\n")
    if not marker:
        from .spice import SpiceError
        raise SpiceError("周期边沿记录缺少求解后的输出段")
    return before + "\n" + "\n".join(commands) + marker + after


def _header(stream, width):
    from .spice import SpiceError
    fields, names = {}, []
    while line := stream.readline(16384):
        if not line.endswith(b"\n"):
            break
        key, sep, value = line.decode("ascii", errors="replace").strip().partition(":")
        if key == "Binary" and sep:
            if (fields.get("Flags") == "real" and int(fields.get("No. Variables", 0)) == width
                    and names == ["time", *(f"cd_edge_{i}" for i in range(width - 1))]):
                points = int(fields.get("No. Points", 0))
                if points > 0:
                    return points
            break
        if sep:
            fields[key] = value.strip()
        elif "Variables" in fields:
            terms = key.split()
            if len(terms) < 2 or terms[0] != str(len(names)):
                break
            names.append(terms[1].removeprefix("v(").removesuffix(")"))
    raise SpiceError("ngspice 周期边沿记录缺少完整的实数时间轴或测量通道")


def extract(stage: Path, width, thresholds, *, stop=None, chunk_rows=None):
    """Stream the binary transient (time, then visible probes), keeping genuine neighbouring samples."""
    import numpy as np
    from . import run_budget
    from .spice import SpiceError
    native, extra = stage / NATIVE, stage / EXTRA
    temp = extra.with_suffix(".tmp")
    extra.unlink(missing_ok=True)
    try:
        with native.open("rb") as src, temp.open("w", encoding="ascii", newline="\n") as dst:
            remaining = _header(src, width)
            chunk = chunk_rows or max(1, CHUNK_VALUES // width)
            last = None
            last_written = -math.inf
            retained = 0
            while remaining:
                count = min(remaining, chunk)
                block = np.fromfile(src, dtype="=f8", count=count * width)
                if block.size != count * width:
                    raise SpiceError("ngspice 周期边沿记录提前结束")
                block = block.reshape(count, width)
                if last is not None:
                    block = np.vstack((last, block))
                if not np.all(np.isfinite(block)) or np.any(np.diff(block[:, 0]) <= 0):
                    raise SpiceError("ngspice 周期边沿记录时间顺序或数值无效")
                changed = np.zeros(len(block) - 1, dtype=bool)
                for j, cuts in thresholds.items():
                    values = block[:, j]
                    for cut in cuts:
                        # Equality matters on the boundary of a plateau, including a zero-width band.
                        changed |= np.diff(values >= cut) | np.diff(values > cut)
                keep = np.zeros(len(block), dtype=bool)
                keep[:-1] |= changed
                keep[1:] |= changed
                selected = block[keep & (block[:, 0] > last_written)]
                if len(selected):
                    retained += len(selected)
                    run_budget.count_cycle_rows(extra, retained)
                    np.savetxt(dst, selected, fmt="%.17g")
                    last_written = selected[-1, 0]
                last = block[-1].copy()
                remaining -= count
            if stop is not None and not math.isclose(last[0], stop, rel_tol=1e-9, abs_tol=8 * math.ulp(stop)):
                raise SpiceError("ngspice 周期边沿记录未覆盖实际仿真终点")
            if src.read(1):
                raise SpiceError("ngspice 周期边沿记录长度与文件头不符")
        temp.replace(extra)
    except SpiceError:
        raise
    except (OSError, ValueError) as exc:
        raise SpiceError(f"无法读取 ngspice 周期边沿记录：{exc}") from exc
    finally:
        native.unlink(missing_ok=True)
        temp.unlink(missing_ok=True)


def merged(regular, stream, width, duration):
    """Merge two ordered local clocks. A native point coincident with a regular row is stored once."""
    from .spice import SpiceError

    def extra_rows():
        from . import run_budget
        last = -math.inf
        count = 0
        for count, line in enumerate(stream, 1):
            if count % 4096 == 0:
                run_budget.count_cycle_rows(Path(stream.name), count)
            row = line.split()
            values = [float(x) for x in row]
            if len(values) != width or not all(map(math.isfinite, values)) or values[0] <= last:
                raise SpiceError("周期边沿记录的通道、数值或时间顺序无效")
            last = values[0]
            if 0 <= last <= duration:
                yield last, row
        run_budget.count_cycle_rows(Path(stream.name), count)

    extras = extra_rows()
    extra = next(extras, None)
    for t, row in regular:
        while extra and extra[0] < t and not math.isclose(extra[0], t, rel_tol=2e-14, abs_tol=0):
            yield extra
            extra = next(extras, None)
        if extra and math.isclose(extra[0], t, rel_tol=2e-14, abs_tol=0):
            extra = next(extras, None)
        yield t, row
    if extra:
        yield extra
        yield from extras
