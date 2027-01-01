"""The operating point of a run inside a window, for telling whether two runs were made at the same one.

An efficiency_estimate counts for a row of the result table only when it was made at that row's supply and load.  The
texts a page prints of them (overview_content.operating_parts) cannot tell: they leave out what they cannot name, so a
pulsed load of 5 A and one of 15 A both read ``110 V``, and they round to four digits (review of #566).  Here a part
that cannot be read is said (Unclear), never left out, and the numbers are compared as the table states them.

Where it is not plain that two windows read the same thing they do not: what a window may be off by is the rounding of
the numbers it is written with, never a share of the window that a pulse could fit in.  Whatever is missed here still
has to pass ``readings_differ``: at one operating point two runs of one circuit read one efficiency.
"""
from __future__ import annotations

import math

from .overview_content import _bench

SAME = 1e-4         # of a level: 110 V and 110.01 V are one supply, 1.666667 A and 1.66667 A one load; of a turn: a phase
EDGE = 1e-6         # of a window: a change this close to its end falls on the end, but for rounding
WHOLE = 5e-4        # of a window: how far it may be from whole cycles, a period written with four digits (16.67 ms)
NEAR = .01          # of the input power: how far the efficiencies two runs read of themselves may be apart (0.6 seen)
ENDS = {"input": "供电", "load": "负载"}


class Unclear(ValueError):
    """The operating point cannot be told, and why."""


class Phase(float):
    """Where a periodic source stands, in turns: 0.99999 and 0.00001 are the same place."""


def _place(start: float, period: float, window, plain: bool = True) -> tuple:
    """How a periodic source (its cycle begins at ``start``) lies in the window: (phase,) where the window holds whole
    cycles and the source gives in it what it gives in a cycle (``plain``), else also where in the cycle the window begins
    and how many cycles it holds.  Two runs of one source with another delay stand differently to the rest of the circuit:
    a phase-shifted bridge, one phase of three.  Half a cycle of a sine is a part like any other: behind a half-wave
    rectifier one half feeds the circuit and the other does not (third review of #566)."""
    a, b = window
    cycles = (b - a) / period
    if plain and round(cycles) and abs(cycles - round(cycles)) <= WHOLE * cycles:
        return (Phase(start / period % 1),)
    return Phase(start / period % 1), Phase((a - start) / period % 1), cycles


def _pulse_place(start: float, period: float, rise: float, width: float, fall: float, window) -> tuple:
    """``_place`` of a train of pulses.  The bit that a window holds beyond whole cycles must not bring another piece of a
    pulse: 1.015 periods read one or two of a load's 10 us pulses (third review of #566)."""
    def on(t: float) -> float:                                 # how long the train has been on from its start to t
        cycles, x = divmod(max(t - start, 0.0), period)
        y = min(max(x - rise - width, 0.0), fall)
        return cycles * (width + (rise + fall) / 2) + (
            x * x / (2 * rise) if x < rise else rise / 2 + min(x - rise, width) + (y - y * y / (2 * fall) if y else 0.0))
    a, b = window
    share, duty = (on(b) - on(a)) / (b - a), (width + (rise + fall) / 2) / period
    return _place(start, period, window, abs(share - duty) <= 2 * WHOLE * min(duty, 1 - duty))


def _level(entry: dict, window) -> tuple:
    """What a V or I source gives in the window: ("dc", value) all through it, or ("sine", offset, peak, frequency, …)."""
    from .spice import number, steps_table
    wave, (a, b) = entry.get("wave"), window
    edge = EDGE * (b - a)                                      # a change on an end of the window is not seen in it
    if not isinstance(wave, dict):
        if entry.get("dc") is None:
            raise Unclear("没有写电压或电流值")
        return "dc", number(entry["dc"], "dc")
    kind = wave.get("kind")
    v = {k: number(x, k) for k, x in wave.items() if k not in ("kind", "steps")}
    if kind == "sine":
        if b <= v["delay"] + edge:                             # ngspice holds the value it will begin with
            return "dc", v["offset"] + v["amplitude"] * math.sin(math.radians(v["phase"]))
        if a < v["delay"] - edge:
            raise Unclear("取样窗里正弦源才起振")
        if v["frequency"] <= 0:
            raise Unclear("正弦源没有频率")
        period = 1 / v["frequency"]
        return ("sine", v["offset"], v["amplitude"], v["frequency"], 
                *_place(v["delay"] - v["phase"] / 360 * period, period, window))
    if kind in ("step", "steps"):
        # the very points the solver is given: a ramp may be cut short by the next change
        points = ([(0.0, v["initial"]), (v["delay"], v["initial"]), (v["delay"] + v["rise"], v["final"])] if kind == "step"
                  else steps_table(wave, "", b))
        seen = [_at(points, a + edge), _at(points, b - edge), *(y for t, y in points if a + edge < t < b - edge)]
        if max(seen) - min(seen) > SAME * max(map(abs, seen)):
            raise Unclear("取样窗里有跳变")
        return "dc", seen[1]
    if kind == "pulse":
        if b <= v["delay"] + edge:
            return "dc", v["initial"]
        into, span, top = (a - v["delay"]) % v["period"], b - a, v["rise"] + v["width"]
        if into > v["period"] - edge:
            into -= v["period"]
        if a >= v["delay"] - edge:
            if into >= v["rise"] - edge and into + span <= top + edge:
                return "dc", v["final"]
            if into >= top + v["fall"] - edge and into + span <= v["period"] + edge:
                return "dc", v["initial"]
        raise Unclear("取样窗跨过了脉冲的跳变")
    raise Unclear(f"{kind} 波形不支持核对")


def _at(points, t: float) -> float:
    """The value of a line of points at t."""
    for (t0, y0), (t1, y1) in zip(points, points[1:]):
        if t0 <= t < t1:
            return y0 + (y1 - y0) * (t - t0) / (t1 - t0)
    return points[-1][1]


def _held(points, window) -> int:
    """The state of a timed switch or contact all through the window."""
    a, b = window
    edge, state = EDGE * (b - a), points[0][1]
    for at, value in points[1:]:
        if value == state or at >= b - edge:
            continue
        if at > a + edge:
            raise Unclear("取样窗里动作了一次")
        state = value
    return state


def _chopped(entry: dict, window) -> tuple:
    """A switch of the test bench on a PWM of its own (a chopped load): what it does in the window."""
    from .spice import number
    v = {k: number(entry.get(k) or 0, k) for k in ("frequency", "duty", "delay", "phase_shift", "phase_ramp", "rise", "fall")}
    if v["frequency"] <= 0:
        raise Unclear("没有写开关频率")
    period, (a, b) = 1 / v["frequency"], window
    start = v["delay"] + v["phase_shift"] / 360 * period
    if b <= start + EDGE * (b - a):
        return ("off",)
    if a < max(start, v["phase_ramp"]) - EDGE * (b - a):
        raise Unclear("取样窗里开关才开始动作")
    return "pwm", v["frequency"], v["duty"], *_pulse_place(start, period, v["rise"], max(0.0, v["duty"] * period - (v["rise"] + v["fall"]) / 2), v["fall"], window)


def _part(eid: str, kind: str | None, entry: dict, window, *, end: bool, storage: bool, driven: bool = False) -> dict:
    """One part of the test bench inside the window: {field: what it is}, a zero or a default left out alike."""
    from . import pv_model, spice
    rest = {k: v for k, v in entry.items() if k not in ("dc", "wave", "contact", "state")}
    if not storage:
        rest.pop("initial", None)                              # a steady reading does not know where the run began
    out = {}
    if kind in ("V", "I", "vac"):
        if any(spice.number(entry.get(k) or 0, k) for k in pv_model.FIELDS):
            raise Unclear("光伏源的工作点由负载决定")
        wave = entry.get("wave") if isinstance(entry.get("wave"), dict) else {}
        if not end and wave.get("kind") == "pulse" and spice.number(wave["period"], "period") <= (window[1] - window[0]) * (1 + WHOLE):
            # a gate or clock source of the circuit's own, a pulsed fixture: not a level, the same source when its timing
            # is and it runs; one that begins after the window gave nothing in it (second review of #566)
            v = {k: spice.number(wave.get(k, 0), k) for k in ("initial", "final", "rise", "fall", "width", "period", "delay")}
            edge = EDGE * (window[1] - window[0])
            if window[1] <= v["delay"] + edge:
                out["level"] = ("dc", v["initial"])
            elif window[0] < v["delay"] - edge:
                raise Unclear("取样窗里脉冲源才开始动作")
            else:
                out["level"] = ("pulse", *(v[k] for k in ("initial", "final", "rise", "fall", "width", "period")),
                                *_pulse_place(v["delay"], v["period"], v["rise"], v["width"], v["fall"], window))
        else:
            out["level"] = _level(entry, window)
        if contact := spice.source_contact(entry, eid) if kind == "V" else None:
            if not _held(contact[0], window):
                raise Unclear("取样窗里供电接点是断开的")
    elif (held := spice.switch_state(entry, eid) if kind in spice.PWM_SWITCHES else None):
        out["level"] = ("on" if _held(held, window) else "off",)
        rest = {k: v for k, v in rest.items() if k not in ("frequency", "duty", "delay")}      # a held switch uses none
    elif kind in spice.PWM_SWITCHES and not driven:
        out["level"] = _chopped(entry, window)
        rest = {k: v for k, v in rest.items() if k not in ("frequency", "duty", "delay", "phase_shift", "phase_ramp")}
    for key, value in rest.items():
        try:
            number = spice.number(value, key)
        except (spice.SpiceError, ValueError, TypeError):
            out[key] = value
        else:
            if number:
                out[key] = number
    return out


def _setpoints(raw: dict, window) -> dict:
    """What the controller is told in the window by the case (``bench.commands``) or by the operator's selection button
    (``closed_loop.selector``).  The comparison of two designs leaves both out (design_match): one converter at 5 V and
    at 12 V, or before and after the button is pressed, is one design at two operating points."""
    from .design_match import _commands
    from .spice import number
    loop = raw.get("closed_loop") if isinstance(raw.get("closed_loop"), dict) else {}
    inputs = {k: v for k, v in (loop.get("inputs") or {}).items() if isinstance(v, dict)}
    told = {name: cfg["value"] for name, cfg in inputs.items() if name in _commands(raw, "input") and "value" in cfg}
    chosen = {name: cfg["values"] for name, cfg in inputs.items() if "values" in cfg}
    if chosen:
        button = loop.get("selector") or {}
        presses, positions = button.get("press", []), len(next(iter(chosen.values())))
        points = [(0.0, button.get("initial", 0))]
        for press in presses if isinstance(presses, list) else [presses]:
            at, to = press if isinstance(press, list) else (press, (points[-1][1] + 1) % positions)
            points.append((number(at, "press"), to))
        told |= {name: values[_held(points, window)] for name, values in chosen.items()}
    return {f"给定 {name}": {"level": ("dc", number(value, name))} for name, value in told.items()}


def read(raw: dict, window) -> dict:
    """{part: {field: value}} of the whole test bench in the window: supply, load, storage, input switch, fixtures,
    every other source, and what the controller is told.  Raises Unclear where a supply or a load is not named, or
    cannot be read."""
    from .design_flow import bench_parts
    try:
        a, b = (float(x) for x in window)
    except (TypeError, ValueError):
        raise Unclear("没有写明取样窗") from None
    if not (math.isfinite(a) and math.isfinite(b) and b > a):
        raise Unclear("没有写明取样窗")
    kinds = {e.get("id"): e.get("kind") for e in raw.get("elements", []) if isinstance(e, dict)}
    components = (raw.get("simulation") or {}).get("components") or {}
    # a switch the controller or a drawn gate turns: its own frequency and duty are not used
    loop = raw.get("closed_loop") if isinstance(raw.get("closed_loop"), dict) else {}
    driven = {sw for cfg in (loop.get("outputs") or {}).values() if isinstance(cfg, dict)
              for sw in [*(cfg.get("switches") or []), *(cfg.get("complement") or [])]}
    driven |= {e.get("id") for e in raw.get("elements", []) if isinstance(e, dict) and "g" in (e.get("pins") or {})
               and (components.get(e.get("id")) or {}).get("gate_drive", "external") == "external"}
    out = {}
    for end, what in ENDS.items():
        names = _bench(raw, end)
        if not names or any(n not in components or n not in kinds for n in names):
            raise Unclear(f"工程没有写明哪个元件是{what}（bench.{end}）")
    ends, storage = {n for end in ENDS for n in _bench(raw, end)}, set(_bench(raw, "storage"))
    for eid in sorted(bench_parts(raw) & components.keys()):
        entry = components[eid] if isinstance(components[eid], dict) else {}
        try:
            out[eid] = _part(eid, kinds.get(eid), entry, (a, b), end=eid in ends, storage=eid in storage,
                             driven=eid in driven)
        except Unclear as exc:
            raise Unclear(f"{eid}：{exc}") from None
        except (KeyError, ValueError, TypeError) as exc:
            raise Unclear(f"{eid}：参数读不出来（{str(exc)[:60]}）") from None
    try:
        return out | _setpoints(raw, (a, b))
    except Unclear as exc:
        raise Unclear(f"控制器给定：{exc}") from None
    except (KeyError, IndexError, ValueError, TypeError, AttributeError) as exc:
        raise Unclear(f"控制器给定读不出来（{str(exc)[:60]}）") from None


def _alike(x, y) -> bool:
    if isinstance(x, tuple) and isinstance(y, tuple):
        return len(x) == len(y) and all(map(_alike, x, y))
    if isinstance(x, Phase) and isinstance(y, Phase):
        return abs((x - y + .5) % 1 - .5) <= SAME
    if isinstance(x, (int, float)) and isinstance(y, (int, float)):
        return math.isclose(x, y, rel_tol=SAME, abs_tol=1e-15)
    return x == y


def _said(value) -> str:
    if isinstance(value, tuple):
        kind, *numbers = value
        if kind == "dc":
            return f"{numbers[0]:.6g}"
        texts = [f"起点 {360 * x:.4g}°" if isinstance(x, Phase) else f"{x:.6g}" for x in numbers]
        return {"sine": "正弦", "pulse": "脉冲", "pwm": "斩波"}.get(kind, kind) + ("（" + "，".join(texts) + "）" if numbers else "")
    return "没有写" if value is None else f"{value:.6g}" if isinstance(value, float) else str(value)[:40]


def _other_part(x, y) -> str:
    """One periodic source, but one window at least does not hold whole cycles, and the two read different parts of them."""
    def split(level):
        n = next((i for i, v in enumerate(level) if isinstance(v, Phase)), len(level)) + 1
        return level[:n], level[n:]
    if not (isinstance(x, tuple) and isinstance(y, tuple)) or not _alike(split(x)[0], split(y)[0]):
        return ""
    said = " 和 ".join(f"从 {360 * rest[0]:.4g}° 起 {rest[1]:.4g} 个周期" if rest else "整周期" for rest in (split(x)[1], split(y)[1]))
    return f"的取样窗至少有一个不是整周期，两边读的不是同一段（{said}）；两边都取整个周期再比"


def differs(one: dict, other: dict) -> str | None:
    """What sets two operating points (``read``) apart, None when they are the same."""
    if one.keys() != other.keys():
        return "测试台的元件不同：" + "、".join(sorted(one.keys() ^ other.keys())[:4])
    for eid, mine in one.items():
        for key in sorted(mine.keys() | other[eid].keys()):
            if not _alike(mine.get(key), other[eid].get(key)):
                if key == "level" and (cut := _other_part(mine.get(key), other[eid].get(key))):
                    return f"{eid} {cut}"
                name = eid if key == "level" else f"{eid}.{key}"
                return f"{name} 不同：{_said(mine.get(key))} 和 {_said(other[eid].get(key))}"
    return None


def readings_differ(row: dict, report: dict) -> str | None:
    """Why an estimate cannot belong to a row at the same operating point: the efficiency each simulation reads of itself,
    before any loss from a datasheet is put in.  None where they agree, or where one of them does not say."""
    try:
        mine, theirs = float(row["value"]), float(report["output"]["watts"]) / float(report["input"]["watts"])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    if abs(mine - theirs) <= NEAR:
        return None
    return (f"两次仿真自己读出的效率相差太多（{100 * mine:.4g}% 和 {100 * theirs:.4g}%，都没有补手册损耗），不像同一工况；"
            "在这一行的取样窗里重算效率估算")


def reading_window(row: dict):
    """Where a row of the result table was read: its steady part where it names one; None when it does not say."""
    from .spec_run import _row_window
    return (row.get("steady_part") or {}).get("window_s") or _row_window(row)
