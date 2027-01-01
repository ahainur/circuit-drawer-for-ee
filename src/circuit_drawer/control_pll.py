"""Phase-locked loops for the generic controller, written as one ``signals`` item.

A PLL item is expanded into the blocks ``control_generic`` already draws and simulates
(Clarke, Park, a PI loop with the nominal frequency fed forward, an integrator and the
angle wrap), so it runs in ngspice, the generated C and the PLECS / Simulink exports
alike, and the figure shows the loop a reader of a grid-tied converter paper expects.

kind ``pll``        three-phase synchronous-reference-frame PLL::

                        v_a, v_b (, v_c) -> Clarke -> Park(theta) -> v_q
                        v_q - 0 -> PI -> + omega_0 -> limit -> omega -> 1/s -> mod 2 pi -> theta

kind ``sogi_pll``   single-phase PLL on a second-order generalised integrator::

                        v -> SOGI -> v' (in phase with v), qv' (90 degrees behind)
                        v', qv' -> Park(theta) -> the same loop

                    the SOGI is one block with two outputs (control.functions "sogi"), drawn
                    as papers draw it; its two integrators and two feedbacks drawn out
                    (e = k (v - v') - qv', v' = w0/s e, qv' = w0/s v') crossed each other and
                    left the automatic layout no route

Outputs, read as ``{"from": "name.theta"}`` and so on:

theta   the angle in [0, 2 pi) with the (phase a) voltage = V cos(theta): theta is 0 at its
        positive peak, so a current in phase with it is I cos(theta) (i_d = I in dq)
omega   the angular frequency, rad/s
d, q    the voltage in the PLL's frame: d is the amplitude V once locked, q goes to 0
alpha, beta (sogi_pll)  v' (in phase with the input) and qv' (90 degrees behind it)

Gains: once locked v_q ~= V (theta_grid - theta), so the loop is V (kp + ki/s) / s with
the characteristic equation s^2 + V kp s + V ki = 0.  For a natural frequency
omega_n = 2 pi * bandwidth and damping zeta: kp = 2 zeta omega_n / V, ki = omega_n^2 / V.
The SOGI runs at the fixed omega_0 (not frequency adaptive): a grid frequency off the
nominal one leaves a small ripple at twice the line frequency on v_q.
"""
from __future__ import annotations

import math
import re

from .control_loops import LoopError

KINDS = ("pll", "sogi_pll")
# name -> what one item of that kind is expanded into: (suffix, role)
PARTS = {
    "pll": (("ab", "clarke"), ("dq", "park"), ("w", "loop"), ("i", "integrator"), ("th", "wrap")),
    "sogi_pll": (("sg", "sogi"), ("dq", "park"), ("w", "loop"), ("i", "integrator"), ("th", "wrap")),
}
OUTPUTS = {"pll": ("theta", "omega", "d", "q"), "sogi_pll": ("theta", "omega", "d", "q", "alpha", "beta")}
INPUTS = {"pll": ("a", "b", "c"), "sogi_pll": ("input",)}
PARAMS = ("frequency", "amplitude", "bandwidth", "damping", "controller", "limit", "text")
EXTRA = {"pll": (), "sogi_pll": ("k",)}
DEFAULTS = {"frequency": 50.0, "damping": 0.707}
BANDWIDTH = {"pll": 30.0, "sogi_pll": 20.0}     # Hz, natural frequency of the locking loop
SOGI_K = math.sqrt(2)
LIMIT = (0.5, 1.5)                               # omega limited to these times omega_0
NAME_MAX = 10                                    # the expanded names add up to two letters (12 at most)
SHORT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")   # as a loop's name; the length is checked with its own message
TITLE = {"pll": "SRF-PLL", "sogi_pll": "SOGI-PLL"}
HELP = {
    "pll": "三相锁相环（同步旋转坐标系）：a、b，可选 c（三相电压测量）；amplitude（相电压峰值，V，用来整定增益）；"
           "可选 frequency（额定频率 Hz，默认 50）、bandwidth（锁相环自然频率 Hz，默认 30）、damping（默认 0.707）、"
           "limit（[ω 下限, ω 上限] rad/s，默认额定的 0.5～1.5 倍）、controller（直接给 {\"pi\": {kp, ki}} 时不用 amplitude）。"
           "输出 名字.theta（v_a = V cos θ）、名字.omega、名字.d（幅值）、名字.q",
    "sogi_pll": "单相锁相环（二阶广义积分器 SOGI）：input（单相电压测量）；amplitude（电压峰值，V）；可选 frequency（默认 50）、"
                "bandwidth（默认 20 Hz）、damping、k（SOGI 增益，默认 √2）、limit、controller。"
                "输出 名字.theta（v = V cos θ）、名字.omega、名字.d（幅值）、名字.q、名字.alpha（v′）、名字.beta（qv′）",
}


def _number(n: str, key: str, value, *, positive: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or (positive and not value > 0):
        raise LoopError(f"signals.{n}.{key} 要是{'正' if positive else ''}数值")
    return float(value)


def gains(amplitude: float, bandwidth: float, damping: float) -> tuple[float, float]:
    """kp, ki of the locking PI for a voltage of peak ``amplitude``: natural frequency
    ``bandwidth`` Hz, damping ``damping`` (module text)."""
    wn = 2 * math.pi * bandwidth
    return 2 * damping * wn / amplitude, wn * wn / amplitude


def _r(x: float) -> float:
    return float(f"{x:.6g}")


def _one(item: dict) -> tuple[list[dict], list[dict], dict, dict]:
    """(loops, signals, alias, report) of one PLL item."""
    n, kind = item["name"], item["kind"]
    if len(n) > NAME_MAX:
        raise LoopError(f"signals.{n}：锁相环的名字最多 {NAME_MAX} 个字母数字（内部方块的名字要在它后面加两个字母）")
    allowed = {"name", "kind", *INPUTS[kind], *PARAMS, *EXTRA[kind]}
    unknown = set(item) - allowed
    if unknown:
        raise LoopError(f"signals.{n}（{kind}）有不认识的字段 {sorted(unknown)}，可用 {sorted(allowed)}")
    missing = [k for k in INPUTS[kind] if k != "c" and k not in item]
    if missing:
        raise LoopError(f"signals.{n}（{kind}）缺 {missing}：{HELP[kind]}")
    f0 = _number(n, "frequency", item.get("frequency", DEFAULTS["frequency"]))
    w0 = 2 * math.pi * f0
    bw = _number(n, "bandwidth", item.get("bandwidth", BANDWIDTH[kind]))
    zeta = _number(n, "damping", item.get("damping", DEFAULTS["damping"]))
    if bw >= f0:
        raise LoopError(f"signals.{n}.bandwidth 是锁相环的自然频率，要低于电网频率（{f0:g} Hz），常用 10～50 Hz（单相取低些，SOGI 不跟频率时偏离额定会在 v_q 上留二倍频波动）")
    ctl = item.get("controller")
    if ctl is not None:
        if not (isinstance(ctl, dict) and set(ctl) == {"pi"} and isinstance(ctl["pi"], dict)
                and set(ctl["pi"]) == {"kp", "ki"}):
            raise LoopError(f"signals.{n}.controller 写成 {{\"pi\": {{\"kp\": ..., \"ki\": ...}}}}（v_q 到 ω 的 PI）")
        kp = _number(n, "controller.pi.kp", ctl["pi"]["kp"])
        ki = _number(n, "controller.pi.ki", ctl["pi"]["ki"])
        basis = "增益由调用方给出"
        if "amplitude" in item:
            _number(n, "amplitude", item["amplitude"])
    else:
        if "amplitude" not in item:
            raise LoopError(f"signals.{n}：写 amplitude（{'相' if kind == 'pll' else ''}电压峰值，V），用来按 bandwidth 整定"
                            "锁相 PI；或直接给 controller {\"pi\": {kp, ki}}")
        amp = _number(n, "amplitude", item["amplitude"])
        kp, ki = gains(amp, bw, zeta)
        basis = (f"锁相 PI 按 v_q ≈ V(θ电网 − θ) 整定：V = {amp:g} V，自然频率 {bw:g} Hz，阻尼 {zeta:g} → "
                 f"kp = 2ζω_n/V = {_r(kp):g}，ki = ω_n²/V = {_r(ki):g}")
    limit = item.get("limit")
    if limit is None:
        limit = [_r(LIMIT[0] * w0), _r(LIMIT[1] * w0)]
    elif not (isinstance(limit, (list, tuple)) and len(limit) == 2
              and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in limit)
              and 0 <= limit[0] < w0 < limit[1]):
        raise LoopError(f"signals.{n}.limit 写成 [ω 下限, ω 上限]（rad/s），把额定 ω = {w0:.6g} 夹在中间")
    theta = item.get("text") or "$\\theta$"
    k = None
    if kind == "sogi_pll":
        k = _number(n, "k", item.get("k", SOGI_K))
    loops, signals = [], []
    if kind == "pll":
        signals.append({"name": f"{n}ab", "kind": "clarke", **{x: item[x] for x in ("a", "b", "c") if x in item}})
        alpha, beta = {"from": f"{n}ab.alpha"}, {"from": f"{n}ab.beta"}
        vq = "$v_{q}$"
    else:
        signals.append({"name": f"{n}sg", "kind": "sogi", "input": item["input"], "frequency": f0, "k": _r(k)})
        alpha, beta = {"from": f"{n}sg.alpha", "text": "$v'$"}, {"from": f"{n}sg.beta", "text": "$qv'$"}
        vq = "$v_{q}$"
    signals += [{"name": f"{n}dq", "kind": "park", "alpha": alpha, "beta": beta,
                 "theta": {"from": f"{n}th", "text": theta}},
                {"name": f"{n}i", "kind": "integrator", "input": {"from": f"{n}w", "text": "$\\omega$"}},
                {"name": f"{n}th", "kind": "wrap", "input": {"from": f"{n}i"}}]
    loops.append({"name": f"{n}w", "title": TITLE[kind], "ref": {"value": 0, "text": "$0$"},
                  "feedback": {"from": f"{n}dq.q", "text": vq}, "error": "feedback-ref",
                  "controller": {"pi": {"kp": _r(kp), "ki": _r(ki)}},
                  "feedforward": [{"value": _r(w0), "text": "$\\omega_{0}$"}], "limit": list(limit)})
    alias = {"theta": f"{n}th", "omega": f"{n}w", "d": f"{n}dq.d", "q": f"{n}dq.q"}
    if kind == "sogi_pll":
        alias.update(alpha=f"{n}sg.alpha", beta=f"{n}sg.beta")
    report = {"name": n, "kind": kind, "title": TITLE[kind], "frequency": f0, "bandwidth": bw, "damping": zeta,
              "controller": {"pi": {"kp": _r(kp), "ki": _r(ki)}}, "limit": list(limit), "basis": basis,
              "outputs": {o: alias[o] for o in OUTPUTS[kind]},
              "blocks": [f"{n}{s}" for s, _ in PARTS[kind]]}
    if k is not None:
        report["k"] = _r(k)
    return loops, signals, alias, report


def _rename(spec, aliases: dict[str, dict], what: str, label: str = "锁相环"):
    """``spec`` with every {"from": "pll.theta"} read as the inner block that carries it
    (``label`` names the kind of item in the message)."""
    if isinstance(spec, list):
        return [_rename(s, aliases, what, label) for s in spec]
    if isinstance(spec, dict):
        out = {k: _rename(v, aliases, f"{what}.{k}", label) for k, v in spec.items()}
        src = spec.get("from")
        if isinstance(src, str):
            base, _, o = src.partition(".")
            if base in aliases:
                if o not in aliases[base]:
                    raise LoopError(f"{what}：{label} {base} 的输出写 " + "、".join(f"{base}.{x}" for x in aliases[base])
                                    + f"，{src!r} 不是")
                out["from"] = aliases[base][o]
        return out
    return spec


def expand(loops: list, signals: list | None, logic: list | None):
    """(loops, signals, reports) with every PLL item of ``signals`` replaced by its blocks
    and every reference to its outputs renamed.  Lists that hold no PLL come back unchanged."""
    if not isinstance(signals, list) or not any(isinstance(s, dict) and s.get("kind") in KINDS for s in signals):
        return loops, signals, []
    taken = {x.get("name") for part in (loops if isinstance(loops, list) else [],
                                        signals, logic if isinstance(logic, list) else [])
             for x in part if isinstance(x, dict)}
    new_loops, new_signals, reports, aliases = [], [], [], {}
    for item in signals:
        if not (isinstance(item, dict) and item.get("kind") in KINDS):
            new_signals.append(item)
            continue
        n = item.get("name")
        if not isinstance(n, str) or not SHORT_NAME.match(n):
            raise LoopError(f"signals 里锁相环的 name 要是字母开头的短名（字母数字，≤{NAME_MAX} 个），如 pll")
        lo, si, alias, report = _one(item)
        names = {x["name"] for x in (*lo, *si)}
        clash = sorted(names & taken)
        if clash:
            raise LoopError(f"signals.{n}：锁相环内部方块要用名字 {clash}，已被别的环、信号或逻辑占用，请换个名字")
        taken |= names
        new_loops += lo
        new_signals += si
        reports.append(report)
        aliases[n] = alias
    loops = [_rename(x, aliases, f"loops.{x.get('name') if isinstance(x, dict) else i}")
             for i, x in enumerate(loops)] if isinstance(loops, list) else loops
    if isinstance(loops, list):
        # a selector's ``of`` names loops as plain strings, where a PLL output cannot be renamed
        for x in loops:
            if isinstance(x, dict) and isinstance(x.get("of"), list):
                for j, s in enumerate(x["of"]):
                    if isinstance(s, str) and s.partition(".")[0] in aliases:
                        raise LoopError(f"loops.{x.get('name')}.of：锁相环的输出写成 {{\"from\": \"{s}\"}}")
    new_signals = [_rename(x, aliases, f"signals.{x.get('name') if isinstance(x, dict) else i}")
                   for i, x in enumerate(new_signals)]
    return [*loops, *new_loops] if isinstance(loops, list) else loops, new_signals, reports


def rename_logic(logic: list | None, reports: list[dict]):
    """``logic`` with references to PLL outputs renamed (a frequency or phase check)."""
    if not reports or not isinstance(logic, list):
        return logic
    aliases = {r["name"]: r["outputs"] for r in reports}
    return [_rename(x, aliases, f"logic.{x.get('name') if isinstance(x, dict) else i}") for i, x in enumerate(logic)]
