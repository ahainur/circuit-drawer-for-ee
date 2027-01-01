"""Continue a transient from the state at a given time with a finer solver step.

A ripple or spike reading over a short record window after a long settling run
cannot use one fine maximum step for the whole run (the one-million-step limit,
and the run time).  The run is split, as a bench test keeps the converter
running and only changes the oscilloscope's time base:

1. Part one runs 0 .. t1 with the deck's own maximum step and saves, at its last
   solver point, every energy-storage state: each capacitor's voltage (this
   includes every controller integrator, filter, latch and selector, which the
   deck writes as 1 F capacitors), each inductor's current and every node voltage.
2. Part two is the same circuit with those values as its initial conditions and
   every independent source shifted by t1 (a PWM carrier keeps its phase, a
   load step or reference ramp keeps its time), run t1 .. stop with the fine step.

Only decks whose elements hold no other state are accepted: R, C, L, K, V, I,
B, E, F, G, H, D (no junction charge) and S (no hysteresis).  A sampled (digital)
controller keeps its integrators, filters and held outputs in control-script
variables; part one also saves those (``extra``) and long_run.py hands them to
the next part.  SPS timing and dv/dt checks are refused.  The parts are joined
on one time axis; the record window has its own output interval.

The same two steps chain any number of parts (long_run.py): a run longer than
one solver run may take is split, each part starting from the previous part's
saved state.
"""
from __future__ import annotations

import math
import re

ALLOWED = set("RCLKVIBEFGHDS")
_NUM = r"[-+0-9.eE]+"


class ContinuationError(ValueError):
    pass


def _f(text: str) -> float:
    from .spice import number
    return number(text, "source")


def _join(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith("+") and out:
            out[-1] += " " + line[1:].strip()
        else:
            out.append(line)
    return out


def _control_span(lines: list[str]) -> tuple[int, int]:
    start = next(i for i, l in enumerate(lines) if l.strip().lower() == ".control")
    end = next(i for i, l in enumerate(lines) if l.strip().lower() == ".endc")
    return start, end


def elements(text: str) -> tuple[list[tuple[str, str, str]], list[str], list[str]]:
    """(capacitors as (name, a, b)), inductor names, node names; refuses stateful elements."""
    lines = _join(text)
    c0, c1 = _control_span(lines)
    caps, inds, nodes = [], [], set()
    for i, line in enumerate(lines):
        if i == 0 or c0 <= i <= c1 or not line.strip() or line.startswith(("*", ".")):
            continue  # line 0 is the deck's title
        tok = line.split()
        letter = tok[0][0].upper()
        if letter not in ALLOWED:
            raise ContinuationError(f"分段续跑不支持带内部状态的元件 {tok[0]}（只接受 R、C、L、K、V、I、B、E、F、G、H、D、S）")
        if letter == "K":
            continue
        pins = 4 if letter in "EGS" else 2
        for n in tok[1:1 + pins]:
            if n != "0":
                nodes.add(n)
        if letter == "C":
            caps.append((tok[0], tok[1], tok[2]))
        elif letter == "L":
            inds.append(tok[0])
    for line in lines:
        low = line.lower()
        if low.startswith(".model") and re.search(r"\b(cjo|cj0|tt|vh)\s*=\s*(?!0\b)", low):
            raise ContinuationError(f"分段续跑不支持带电荷或滞回状态的模型：{line.strip()}")
    return caps, inds, sorted(nodes)


def _v(node: str, at: str) -> str:
    return "0" if node == "0" else f"v({node})[{at}]"


def phase_one(text: str, t1: float, extra=()) -> tuple[str, list[str]]:
    """Part one: the deck stopped at t1, plus state capture at its last solver point.

    ``extra`` names control-script scalars (``const.cd_...``) saved as kind "D".
    """
    caps, inds, nodes = elements(text)
    lines = _join(text)
    tran = [i for i, l in enumerate(lines) if l.lower().startswith(".tran ")]
    if len(tran) != 1:
        raise ContinuationError("分段续跑需要恰好一条 .tran")
    tok = lines[tran[0]].split()
    tok[2] = f"{t1:.15g}"
    lines[tran[0]] = " ".join(tok)
    names, cmds = [], []
    at = "length(time)-1"
    for k, (name, a, b) in enumerate(caps):
        cmds.append(f"let cd_state_c{k} = {_v(a, at)} - {_v(b, at)}")
        names.append(("C", name, f"cd_state_c{k}"))
    for k, name in enumerate(inds):
        cmds.append(f"let cd_state_l{k} = i({name})[{at}]")
        names.append(("L", name, f"cd_state_l{k}"))
    for k, node in enumerate(nodes):
        cmds.append(f"let cd_state_n{k} = v({node})[{at}]")
        names.append(("N", node, f"cd_state_n{k}"))
    for k, name in enumerate(extra):
        cmds.append(f"let cd_state_d{k} = {name}")
        names.append(("D", name, f"cd_state_d{k}"))
    cmds.append(f"let cd_state_t = time[{at}]")
    names.append(("T", "time", "cd_state_t"))
    # print one vector per line: "name = value"
    cmds += ["set numdgt=17", *(f"print {v} >> cd_state.txt" for _, _, v in names)]
    # a device-state capture (stress_table.DeviceTrace) is recorded in the fine segment only
    lines = [l for l in lines if not l.strip().startswith(("wrdata device_states.dat", "let cd_mode_"))]
    # the state vectors are read back at the end; save just those, not "all": every vector at every
    # solver point of a million-step switching part is many GB and slows ngspice tenfold
    need = [f"v({n})" for _, a, b in caps for n in (a, b) if n != "0"]
    need += [f"i({name})" for name in inds] + [f"v({node})" for node in nodes]
    for i, line in enumerate(lines):
        if line.lower().startswith(".save ") and "all" not in line.lower().split()[1:]:
            have = {w.lower() for w in line.split()[1:]}
            add = [w for w in dict.fromkeys(need) if w.lower() not in have]
            lines[i] = " ".join([line, *add])
    # after the whole run (a digital controller's script resumes it many times), before linearize
    spot = next((i for i, l in enumerate(lines) if l.strip().lower() == "linearize"), None)
    if spot is None:
        spot = next(i for i, l in enumerate(lines) if l.strip().lower() == "run") + 1
    lines[spot:spot] = cmds
    return "\n".join(lines) + "\n", names


def read_state(path, names) -> dict:
    values = {}
    for line in path.read_text(encoding="ascii", errors="replace").splitlines():
        m = re.match(r"\s*(cd_state_\w+)\s*=\s*(" + _NUM + r")\s*$", line)
        if m:
            values[m[1]] = float(m[2])
    missing = [v for _, _, v in names if v not in values]
    if missing:
        raise ContinuationError(f"第一段没有写出全部状态：缺 {missing[:5]}")
    return {(kind, ref): values[v] for kind, ref, v in names}


def _shift_pwl(body: str, rest: str, t1: float, end: float | None = None) -> str:
    """The PWL seen from t1 on.  ``end``: the part's length as its .tran states it (span); a corner that
    lands on it, or on the part's start, within the roundoff of the shift is put exactly there."""
    nums = [_f(x) for x in body.split()]
    pts = list(zip(nums[0::2], nums[1::2]))
    pwl_options = dict(re.findall(r"(\w+)\s*=\s*([-+0-9.eE]+[a-zA-Z]*)", rest))
    td = _f(pwl_options.pop("td", "0"))
    if set(pwl_options) - {"r"}:
        raise ContinuationError(f"分段续跑不支持 PWL 选项 {sorted(pwl_options)}")

    def value(t):
        if t <= pts[0][0]:
            return pts[0][1]
        for (ta, ya), (tb, yb) in zip(pts, pts[1:]):
            if t <= tb:
                return ya if tb == ta else ya + (yb - ya) * (t - ta) / (tb - ta)
        return pts[-1][1]

    if "r" in pwl_options:
        r = _f(pwl_options["r"])
        if r != pts[0][0] or td < 0:
            raise ContinuationError("分段续跑只支持从第一点重复（r=起点）的周期 PWL")
        period = pts[-1][0] - r
        shift = (t1 - td - r) % period
        tol = period * 1e-9
        if shift < tol or period - shift < tol:
            shift = 0.0                      # a whole number of periods
        cuts = []
        for c in sorted({0.0, period, *(((t - r) - shift) % period for t, _ in pts)}):
            if cuts and c - cuts[-1] <= tol or period - c <= tol and c != period:
                continue                     # rounding twins of one corner
            cuts.append(c)
        new = [(c, value(r + (c + shift) % period if c < period else r + shift)) for c in cuts]
        new = [(round(t, 15), round(y, 12)) for t, y in new]
        if t1 < td:
            raise ContinuationError("周期 PWL 的延迟晚于续跑时刻，暂不支持")
        return "PWL(" + " ".join(f"{t:.15g} {y:.15g}" for t, y in new) + f") r=0 td=0"
    # td - t1 first: the two large times cancel (exactly when within a factor of two) and the corner's own
    # offset is added to the small difference, so a 4 ps tail after a start at 100000 s stays 4 ps instead
    # of rounding to 0 or to a multiple of 15 ps (review of #420, 12-06)
    local = [(t + (td - t1), y) for t, y in pts]
    if end is not None:
        # 12-05: a corner at the run's stop (35.5 s) seen from 35.46 s is 0.0399999999999991 s, 9e-16 s
        # before the part's .tran end of 0.04 s; ngspice stops there with "timestep too small".
        # a few units in the last place of the largest time in the sum, not a share of it: at 100000 s a
        # relative 1e-12 was 100 ns and took a real 50 ns edge for roundoff (review of #420)
        tol = ROUNDOFF_ULPS * math.ulp(max(1.0, abs(t1), abs(t1 + end), abs(td)))
        local = [(end if abs(t - end) <= tol else t, y) for t, y in local]
    else:
        tol = 0.0
    # A corner within roundoff after the start is put on it with its own value: an edge that ends there has
    # arrived (review of #420: a 1 ns rise ending 0.1 ns after a start at 100000 s was dropped and the
    # start kept the 0.9 V it read mid-edge, so the 1 V plateau after it became a 40 ms ramp from 0.9 V).
    # Corners beyond the roundoff stay where they are.  A corner that the shift put on the start itself, or
    # within roundoff before it, has arrived as well (review of #420, 12-06: the 4 ps tail of a 1 ns rise
    # summed to exactly 0, was dropped, and the start kept 0.996 V read mid-edge).
    arrived = [y for t, y in local if -tol <= t <= tol]
    head = arrived[-1] if arrived else value(t1 - td)
    later = [(t, y) for t, y in local if t > tol]
    new = [(0.0, head), *later]
    return "PWL(" + " ".join(f"{t:.15g} {y:.15g}" for t, y in new) + ")"


def _shift_pulse(args: list[float], t1: float) -> str:
    if len(args) > 7:
        raise ContinuationError("分段续跑不支持限定脉冲个数的 PULSE")
    v1, v2, td, tr, tf, pw, per = (args + [0.0] * 7)[:7]
    if td >= t1:
        td -= t1
    else:
        busy = tr + pw + tf                  # the pulse itself; v1 for the rest of the period
        if per <= 0:
            if t1 - td < busy:
                raise ContinuationError("续跑时刻落在单个 PULSE 脉冲中间，请换一个续跑时刻")
            return f"DC {v1:.15g}"
        phi = (t1 - td) % per
        phi = 0.0 if phi < per * 1e-9 or per - phi < per * 1e-9 else phi
        if math.isclose(phi, per, rel_tol=0, abs_tol=per * 1e-9) or phi <= per * 1e-9:
            td = 0.0
        elif phi >= busy:
            td = round(per - phi, 15)        # v1 until the next pulse, as before
        else:
            # Mid-pulse (a PWM carrier or gate at any instant of a long run): a negative delay
            # starts the same periodic PULSE phi into its period.  Not a repeating PWL: ngspice
            # keeps its period count as state and, after a rejected time step, now and then reads
            # the wrong corner at a period boundary (a one-step gate pulse).
            td = -round(phi, 15)
    return "PULSE(" + " ".join(f"{x:.15g}" for x in (v1, v2, td, tr, tf, pw, per)) + ")"


def _shift_sin(args: list[float], t1: float) -> str:
    vo, va, freq, td, theta, phase = (args + [0.0] * 6)[:6]
    if theta:
        raise ContinuationError("分段续跑不支持衰减正弦")
    if td >= t1:
        td -= t1
    else:
        phase = (phase + 360.0 * freq * (t1 - td)) % 360.0
        td = 0.0
    return "SIN(" + " ".join(f"{x:.15g}" for x in (vo, va, freq, td, theta, phase)) + ")"


ROUNDOFF_ULPS = 8   # what shifting the time axis (t + td - t1) and the part's length (span) leave on a time that
                    # was exact: each is one or two roundings of the largest time involved


def span(start: float, stop: float, step: float) -> float:
    """stop - start as a whole number of output intervals when it is one within roundoff.

    A short part far into a long run (30 us at t = 0.1 s) carries the roundoff of its two ends:
    3.00000000000002e-05 instead of 3e-05.  ngspice then has a source breakpoint 2e-19 s before
    the end of the run and stops with "timestep too small".
    """
    length = stop - start
    n = round(length / step)
    return n * step if n and abs(length - n * step) <= step * 1e-6 else length


def phase_two(text: str, t1: float, state: dict, step: float, max_step: float, stop: float,
              hold=None) -> str:
    """The deck continued from ``state`` at t1 and run to ``stop`` (both on the original time axis).

    ``hold`` {V source: offset}: sources a control script sets while running; each starts
    at its node's saved value plus the offset, instead of its value in the deck.
    """
    hold = hold or {}
    lines = _join(text)
    c0, c1 = _control_span(lines)
    out = []
    for i, line in enumerate(lines):
        if i == 0 or c0 <= i <= c1 or not line.strip() or line.startswith("*"):
            out.append(line)
            continue
        low = line.lower()
        if low.startswith(".tran "):
            out.append(f".tran {step:.15g} {span(t1, stop, step):.15g} 0 {max_step:.15g} uic")
            continue
        if line.startswith("."):
            out.append(line)
            continue
        tok = line.split()
        letter = tok[0][0].upper()
        if letter == "C":
            line = re.sub(r"\s+IC=\S+", "", line) + f" IC={state[('C', tok[0])]:.15g}"
        elif letter == "L":
            line = re.sub(r"\s+IC=\S+", "", line) + f" IC={state[('L', tok[0])]:.15g}"
        elif tok[0] in hold:
            line = f"{tok[0]} {tok[1]} {tok[2]} DC {state[('N', tok[1])] + hold[tok[0]]:.15g}"
        elif letter in "VI":
            m = re.search(r"\b(PWL|PULSE|SIN|EXP|SFFM|AM|TRNOISE|TRRANDOM)\s*\((.*?)\)(.*)$", line, re.I)
            if m:
                kind, body, rest = m[1].upper(), m[2], m[3]
                if kind == "PWL":
                    new = _shift_pwl(body, rest, t1, span(t1, stop, step))
                    rest = ""
                elif kind == "PULSE":
                    new = _shift_pulse([_f(x) for x in body.split()], t1)
                elif kind == "SIN":
                    new = _shift_sin([_f(x) for x in body.split()], t1)
                else:
                    raise ContinuationError(f"分段续跑不支持 {kind} 激励：{tok[0]}")
                line = line[:m.start()] + new + (rest if kind != "PWL" else "")
        elif letter == "B":
            line = re.sub(r"\btime\b", f"(time+{t1:.15g})", line)
        out.append(line)
    # a held source sets its node; the sample clock restarts at 0 in every part
    driven = {line.split()[1] for line in out if line.split() and line.split()[0] in hold} | {"cd_sample_tick"}
    ics = [f"v({ref})={value:.15g}" for (kind, ref), value in state.items() if kind == "N" and ref not in driven]
    if ics:
        tran = next(i for i, l in enumerate(out) if l.lower().startswith(".tran "))
        out[tran:tran] = [".ic " + " ".join(ics[k:k + 8]) for k in range(0, len(ics), 8)]
    return "\n".join(out) + "\n"
