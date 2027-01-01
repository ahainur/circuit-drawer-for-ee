"""Grid-forming power loops for the generic controller, written as one ``signals`` item.

kind ``droop``  P-omega and Q-E droop with filtered power::

                    v_abc -> Clarke --+
                                      +-> PQ calc. -> P -> (P* - P) m_p / (1 + tau_p s) + omega_0 -> omega
                    i_abc -> Clarke --+            -> Q -> (Q* - Q) n_q / (1 + tau_q s) + E_0     -> E
                    omega -> 1/s -> mod 2 pi -> theta

kind ``vsm``    a virtual synchronous machine: the same with the swing equation
                J d(Delta omega)/dt = P* - P - D Delta omega in place of the P droop, drawn
                (P* - P) -> 1 / (J s + D) -> + omega_0 -> omega; the Q-E droop as above

With ``output`` (and ``vdc``) the item also drives the three-phase bridge: inverse Park of
(E, 0) at theta -> SVPWM, the reference voltage taken as the bridge voltage (no inner
voltage or current loop: the bridge's own filter inductance couples it to the network), as
in examples/grid_forming.  Without it other loops read ``name.theta``, ``name.omega``,
``name.e`` (the internal voltage amplitude), ``name.p`` and ``name.q``.

Steady state: droop omega = omega_0 + m_p (P* - P); a VSM settles at
omega = omega_0 + (P* - P) / D, so D = 1 / m_p (and J = tau_p / m_p) gives a VSM the
droop's steady state and filtered response.  E = E_0 + n_q (Q* - Q).  Sources in parallel
share P in the inverse ratio of m_p (of 1 / D) when their output impedances are scaled the
same way.
"""
from __future__ import annotations

import math

from .control_loops import LoopError
from .control_pll import NAME_MAX, SHORT_NAME, _number, _r, _rename

KINDS = ("droop", "vsm")
INPUTS = ("voltages", "currents")
COMMON = ("frequency", "amplitude", "p_ref", "q_ref", "nq", "tau_q", "output", "vdc", "title")
OWN = {"droop": ("mp", "tau_p"), "vsm": ("inertia", "damping")}
REQUIRED = {"droop": ("mp",), "vsm": ("inertia", "damping")}
TAU = 0.03                       # s, default power-measurement filter (one and a half line periods)
TITLE = {"droop": "下垂控制", "vsm": "虚拟同步机"}
LABEL = "下垂／虚拟同步"
HELP = {
    "droop": "下垂控制：voltages、currents（输出端相电压、相电流测量，各 2～3 项，只给两项按三相之和为零）、"
             "amplitude（空载内电势相电压峰值 E₀，V）、mp（有功-频率下垂系数，rad/s 每 W）、nq（无功-电压下垂系数，V 每 var）；"
             "可选 frequency（默认 50 Hz）、p_ref、q_ref（默认 0）、tau_p、tau_q（功率测量低通时间常数，默认 0.03 s）、"
             "output（{switches 三个上管, complement 三个下管, frequency, dead_time}，加 vdc：直接经反 Park 和 SVPWM 驱动三相桥）。"
             "输出 名字.theta、名字.omega、名字.e（内电势幅值）、名字.p、名字.q",
    "vsm": "虚拟同步机：voltages、currents、amplitude、inertia（虚拟惯量 J，W·s²/rad）、damping（阻尼 D，W·s/rad）、nq；"
           "可选 frequency、p_ref、q_ref、tau_q、output、vdc，同 droop。稳态 ω = ω₀ + (P* − P)/D，取 D = 1/mp、J = tau_p/mp "
           "与下垂的稳态和动态相同",
}


def _signals(n: str, key: str, value) -> list:
    if not (isinstance(value, list) and 2 <= len(value) <= 3):
        raise LoopError(f"signals.{n}.{key} 写成 2～3 项的列表（a、b、c 三相，只给 a、b 按三相之和为零），"
                        "每项和反馈一样写，如 {\"probe\": \"v_a\"}")
    return value


def _one(item: dict) -> tuple[list[dict], list[dict], dict, dict]:
    """(loops, signals, alias, report) of one droop / VSM item."""
    n, kind = item["name"], item["kind"]
    if len(n) > NAME_MAX:
        raise LoopError(f"signals.{n}：{TITLE[kind]}的名字最多 {NAME_MAX} 个字母数字（内部方块的名字要在它后面加两个字母）")
    allowed = {"name", "kind", *INPUTS, *COMMON, *OWN[kind]}
    unknown = set(item) - allowed
    if unknown:
        hint = "（虚拟同步机用 inertia、damping，不用 mp、tau_p）" if kind == "vsm" and unknown & {"mp", "tau_p"} else \
            "（下垂用 mp、tau_p，虚拟同步机才用 inertia、damping）" if unknown & {"inertia", "damping"} else ""
        raise LoopError(f"signals.{n}（{kind}）有不认识的字段 {sorted(unknown)}{hint}，可用 {sorted(allowed)}")
    missing = [k for k in (*INPUTS, "amplitude", "nq", *REQUIRED[kind]) if k not in item]
    if missing:
        raise LoopError(f"signals.{n}（{kind}）缺 {missing}：{HELP[kind]}")
    volts, amps = _signals(n, "voltages", item["voltages"]), _signals(n, "currents", item["currents"])
    f0 = _number(n, "frequency", item.get("frequency", 50.0))
    w0 = 2 * math.pi * f0
    e0 = _number(n, "amplitude", item["amplitude"])
    nq = _number(n, "nq", item["nq"])
    tau_q = _number(n, "tau_q", item.get("tau_q", TAU), positive=False)
    p_ref = _number(n, "p_ref", item.get("p_ref", 0.0), positive=False)
    q_ref = _number(n, "q_ref", item.get("q_ref", 0.0), positive=False)
    if tau_q < 0:
        raise LoopError(f"signals.{n}.tau_q 是功率测量低通的时间常数（秒），不能为负")
    if kind == "droop":
        mp = _number(n, "mp", item["mp"])
        tau_p = _number(n, "tau_p", item.get("tau_p", TAU), positive=False)
        if tau_p < 0:
            raise LoopError(f"signals.{n}.tau_p 是功率测量低通的时间常数（秒），不能为负")
        p_ctl = {"num": [_r(mp)], "den": [_r(tau_p), 1]} if tau_p > 0 else {"gain": _r(mp)}
        p_text = "$\\frac{m_{p}}{1+\\tau_{p}s}$" if tau_p > 0 else "$m_{p}$"
        params = {"mp": _r(mp), "tau_p": _r(tau_p)}
        basis = (f"稳态 ω = ω₀ + m_p(P* − P)：每 1 kW 频率降 {_r(mp * 1000 / (2 * math.pi)):g} Hz；"
                 f"功率测量低通 τ_p = {_r(tau_p):g} s")
    else:
        j, d = _number(n, "inertia", item["inertia"]), _number(n, "damping", item["damping"])
        p_ctl = {"num": [1], "den": [_r(j), _r(d)]}
        p_text = "$\\frac{1}{Js+D}$"
        params = {"inertia": _r(j), "damping": _r(d)}
        basis = (f"摇摆方程 J dΔω/dt = P* − P − DΔω：稳态 ω = ω₀ + (P* − P)/D，每 1 kW 频率降 "
                 f"{_r(1000 / d / (2 * math.pi)):g} Hz；时间常数 J/D = {_r(j / d):g} s（等效下垂 m_p = 1/D = {_r(1 / d):g}）")
    basis += f"；E = E₀ + n_q(Q* − Q)：每 1 kvar 内电势降 {_r(nq * 1000):g} V（E₀ = {e0:g} V）"
    q_ctl = {"num": [_r(nq)], "den": [_r(tau_q), 1]} if tau_q > 0 else {"gain": _r(nq)}
    q_text = "$\\frac{n_{q}}{1+\\tau_{q}s}$" if tau_q > 0 else "$n_{q}$"
    out = item.get("output")
    if out is not None:
        if not isinstance(out, dict) or "switches" not in out:
            raise LoopError(f"signals.{n}.output 写 {{\"switches\": [三个上管], \"complement\": [三个下管], \"frequency\": Hz}}，"
                            "直接驱动三相桥；不写 output 时用 名字.theta、名字.e 自己接")
        if "vdc" not in item:
            raise LoopError(f"signals.{n}：写了 output 要同时写 vdc（直流母线电压：定值或测量，SVPWM 用它换成占空比）")
    elif "vdc" in item:
        raise LoopError(f"signals.{n}.vdc 只和 output 一起用")
    abc = ("a", "b", "c")
    signals = [{"name": f"{n}cv", "kind": "clarke", **dict(zip(abc, volts))},
               {"name": f"{n}ci", "kind": "clarke", **dict(zip(abc, amps))},
               {"name": f"{n}pq", "kind": "power", "v_alpha": {"from": f"{n}cv.alpha"},
                "v_beta": {"from": f"{n}cv.beta"}, "i_alpha": {"from": f"{n}ci.alpha"},
                "i_beta": {"from": f"{n}ci.beta"}},
               {"name": f"{n}i", "kind": "integrator", "input": {"from": f"{n}w", "text": "$\\omega$"}},
               {"name": f"{n}th", "kind": "wrap", "input": {"from": f"{n}i"}}]
    title = item.get("title") or TITLE[kind]
    loops = [{"name": f"{n}w", "title": f"{title}：有功-频率", "ref": {"value": p_ref, "text": "$P^{*}$"},
              "feedback": {"from": f"{n}pq.p", "text": "$P$"}, "controller": p_ctl, "controller_text": p_text,
              "feedforward": [{"value": _r(w0), "text": "$\\omega_{0}$"}]},
             {"name": f"{n}e", "title": f"{title}：无功-电压", "ref": {"value": q_ref, "text": "$Q^{*}$"},
              "feedback": {"from": f"{n}pq.q", "text": "$Q$"}, "controller": q_ctl, "controller_text": q_text,
              "feedforward": [{"value": _r(e0), "text": "$E_{0}$"}]}]
    if out is not None:
        signals += [{"name": f"{n}ip", "kind": "ipark", "d": {"from": f"{n}e", "text": "$E$"},
                     "q": {"value": 0, "text": "$0$"}, "theta": {"from": f"{n}th", "text": "$\\theta$"}},
                    {"name": f"{n}sv", "kind": "svpwm", "alpha": {"from": f"{n}ip.alpha"},
                     "beta": {"from": f"{n}ip.beta"}, "vdc": item["vdc"], "output": out}]
    alias = {"theta": f"{n}th", "omega": f"{n}w", "e": f"{n}e", "p": f"{n}pq.p", "q": f"{n}pq.q"}
    report = {"name": n, "kind": kind, "title": title, "frequency": f0, "amplitude": e0, "p_ref": p_ref,
              "q_ref": q_ref, **params, "nq": _r(nq), "tau_q": _r(tau_q), "basis": basis, "outputs": dict(alias),
              "blocks": [x["name"] for x in (*signals, *loops)],
              **({"drives": [*out["switches"], *out.get("complement", [])]} if out is not None else {})}
    return loops, signals, alias, report


def expand(loops: list, signals: list | None, logic: list | None):
    """(loops, signals, reports) with every droop / VSM item of ``signals`` replaced by its blocks
    and every reference to its outputs renamed.  Lists that hold none come back unchanged."""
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
            raise LoopError(f"signals 里{TITLE[item['kind']]}的 name 要是字母开头的短名（字母数字，≤{NAME_MAX} 个），如 u1")
        lo, si, alias, report = _one(item)
        names = {x["name"] for x in (*lo, *si)}
        clash = sorted(names & taken)
        if clash:
            raise LoopError(f"signals.{n}：{TITLE[item['kind']]}内部方块要用名字 {clash}，已被别的环、信号或逻辑占用，请换个名字")
        taken |= names
        new_loops += lo
        new_signals += si
        reports.append(report)
        aliases[n] = alias
    loops = [_rename(x, aliases, f"loops.{x.get('name') if isinstance(x, dict) else i}", LABEL)
             for i, x in enumerate(loops)] if isinstance(loops, list) else loops
    new_signals = [_rename(x, aliases, f"signals.{x.get('name') if isinstance(x, dict) else i}", LABEL)
                   for i, x in enumerate(new_signals)]
    return [*loops, *new_loops] if isinstance(loops, list) else loops, new_signals, reports


def rename_logic(logic: list | None, reports: list[dict]):
    """``logic`` with references to droop / VSM outputs renamed (a frequency check)."""
    if not reports or not isinstance(logic, list):
        return logic
    aliases = {r["name"]: r["outputs"] for r in reports}
    return [_rename(x, aliases, f"logic.{x.get('name') if isinstance(x, dict) else i}", LABEL)
            for i, x in enumerate(logic)]
