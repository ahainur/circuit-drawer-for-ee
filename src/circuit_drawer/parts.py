"""Real parts from a built-in, datasheet-backed library, bound to a circuit (选器件).

One switching-model simulation gives every switch's stress and every inductor's waveform.  Then

  1. each MOSFET and each diode gets a part from ``parts_library/`` (a datasheet snapshot in the
     powerdesignkit device format, every number with its page): the one the caller names, or the
     passing part with the lowest estimated loss at the simulated operating point;
  2. the netlist takes the part's RDS(on) at the junction temperature (maximum column), and each
     inductor the series resistance of its design from ``magnetics_design`` (core, turns, gap);
  3. a parts folder in the workspace holds what efficiency_estimate and stress_table read
     (``power.json``: devices and their drive, auxiliary power, sense resistors, the inductor
     designs for core loss) and one PLECS thermal description per device for the PLECS export.

Nothing here judges a limit; it only makes every key loss of the acceptance rules (README 4-4)
come from a named part, so an outside model that cannot read datasheets gets a complete,
traceable efficiency.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path
from xml.sax.saxutils import escape

from . import magnetics_design, spice, stress_table
from .power_design import FORMAT as POWER_FORMAT, PowerDesign, PowerError

LIBRARY = Path(__file__).parent / "parts_library"
FORMAT = "circuit-drawer.parts/1"
TJ_DEFAULT = 100.0
RTH_JA = 50.0        # K/W: a TO-220 / SON5x6 part without a heatsink on a two-layer board (auxiliary fan.basis)
AMBIENT_C = 25.0     # °C: the lab bench the contest boards are judged on
# 2026-12-11 dry run of 三模块并联 (问题清单 4): without the optional loss library every MOSFET that fit was dropped
# from the options and the answer said the library had no fitting part; CSD18540Q5B (60 V) and two 100 V parts fit.
LOSS_LIBRARY_MISSING = ("选开关管要按损耗排序、算热态导通电阻和结温，这要可选的损耗库 powerdesignkit，"
                        "运行 MCP 的这个 Python 环境里没有装。Windows 安装包从 3.0.0 起附带这个库，"
                        "用 Python 安装的版本不含，目前也没有公开下载；有源码权限的在同一环境执行 "
                        "python -m pip install <powerdesignkit 源码目录>，重启 MCP 服务后再选。"
                        "没装时可在 efficiency_estimate 的 losses 里按手册手算开关管损耗；losses 会整表替换 power_file "
                        "里的 losses，要把文件里原有的各项（辅助用电、采样电阻）一起写上")
# What each switch and each fitting part says instead (the whole text above stays in loss_library once): repeated
# per part it made an answer of 8 switches longer than an MCP reply holds, and the whole parts report was cut
# (review of #470, blocking 2).
LOSS_LIBRARY_SHORT = "没装损耗库 powerdesignkit，损耗算不了（装法见 loss_library）"
STRESS_KEYS = ("blocking_v", "rms_a", "peak_a", "i_peak", "device_peak_a", "i_device", "avg_a")
VT = 8.617333262e-5  # Boltzmann / q, V/K


class PartsError(ValueError):
    pass


# ---------------------------------------------------------------- library


def _entries(raw, name):
    return raw.get("params", {}).get(name, [])


def _value(raw, name, stat=None, **cond):
    """First entry of a parameter matching stat and, approximately, the given conditions."""
    rows = [e for e in _entries(raw, name) if stat is None or e.get("stat") == stat]
    for key, want in cond.items():
        near = [e for e in rows if math.isclose(e.get("cond", {}).get(key, want), want, rel_tol=1e-6)]
        rows = near or rows
    return rows[0]["value"] if rows else None


def library(kind: str | None = None) -> dict[str, dict]:
    """part number -> device file contents (MOSFETs and Schottky diodes); ``kind`` keeps one kind."""
    out = {}
    for path in sorted(LIBRARY.glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("format") == "powerdesignkit.device/1" and kind in (None, raw.get("kind")):
            out[raw["part"]] = raw
    return out


def auxiliary_data() -> dict:
    return json.loads((LIBRARY / "auxiliary.json").read_text(encoding="utf-8"))


def summary(part: str, raw: dict) -> dict:
    if raw.get("kind") == "diode":
        return diode_summary(part, raw)
    ids = [v for v in (_value(raw, "id_cont", "max"), _value(raw, "id_package", "max")) if v is not None]
    return {"part": part, "kind": raw["kind"], "technology": raw.get("technology"),
            "manufacturer": raw.get("manufacturer"), "vds_max_v": _value(raw, "vds_max"),
            "id_a": min(ids) if ids else None, "rds_on_max_ohm_10v_25c": _value(raw, "rds_on", "max", vgs=10.0),
            "qg_c_10v": _value(raw, "qg", None, vgs=10.0), "rth_jc_k_per_w": _value(raw, "rth_jc"),
            "tj_max_c": _value(raw, "tj_max"), "id_pulse_a": _value(raw, "id_pulse", "max"),
            "id_pulse_page": next((e.get("page") for e in _entries(raw, "id_pulse") if e.get("stat") == "max"), None),
            "datasheet": raw["source"].get("url"), "sha256": raw["source"].get("sha256")}


def diode_ratings(raw: dict) -> list[dict]:
    """The datasheet's average forward current ratings, each with its temperature condition (MBRS340T3G:
    3 A at a lead temperature of 110 °C, 4 A at 105 °C), smallest first."""
    out = []
    for e in _entries(raw, "if_avg"):
        if e.get("stat") == "max" and isinstance(e.get("value"), (int, float)):
            cond = e.get("cond") or {}
            out.append({"a": float(e["value"]), **({"tl_c": cond["tc"]} if "tc" in cond else {}),
                        **({"page": e["page"]} if "page" in e else {})})
    return sorted(out, key=lambda r: r["a"])


def diode_vf_bound(raw: dict, peak_a: float):
    """(volts, entry, None): the most the diode drops at any forward current up to ``peak_a``, by its datasheet:
    the largest table maximum among those tested at ``peak_a`` or more at 25 °C (a Schottky's drop falls as it
    heats at these currents, so the 25 °C maximum bounds a hotter junction).  (None, None, reason) when no
    entry covers that current: MBRS340T3G gives 0.50 V only at 3 A, so it bounds nothing at 3.8 A
    (12-06 review of #421)."""
    entries = [e for e in _entries(raw, "vf") if e.get("stat") == "max" and isinstance(e.get("value"), (int, float))]
    if not entries:
        return None, None, "手册正向压降最大值没有录入，损耗上限算不了"
    cover = [e for e in entries if (e.get("cond") or {}).get("if", 0.0) >= peak_a * (1 - 1e-9)
             and (e.get("cond") or {}).get("tj", AMBIENT_C) <= AMBIENT_C]
    if not cover:
        def at(e, key):
            v = (e.get("cond") or {}).get(key)
            return "?" if v is None else f"{v:g}"
        tested = "、".join(f"{at(e, 'if')} A、{at(e, 'tj')} °C 时 {e['value']:g} V" for e in entries)
        return None, None, (f"手册只给出 {tested} 的正向压降最大值，工作电流峰值 {peak_a:.3g} A 不在其内（或没有 25 °C 的值），"
                            "损耗上限没有依据：换测试电流更大的型号，或在器件文件里补覆盖这个电流的手册最大值")
    best = max(cover, key=lambda e: e["value"])
    return float(best["value"]), best, None


def diode_summary(part: str, raw: dict) -> dict:
    currents = [e["value"] for e in _entries(raw, "if_avg") if e.get("stat") == "max"]
    vf = [e for e in _entries(raw, "vf") if e.get("stat") == "max"]
    return {"part": part, "kind": "diode", "technology": raw.get("technology"), "manufacturer": raw.get("manufacturer"),
            "vrrm_v": _value(raw, "vrrm", "max"), "if_avg_a": max(currents) if currents else None,
            "vf_max_v": [{"v": e["value"], **e.get("cond", {})} for e in vf],
            "rth_jc_k_per_w": _value(raw, "rth_jc"), "tj_max_c": _value(raw, "tj_max"),
            "datasheet": raw["source"].get("url"), "sha256": raw["source"].get("sha256")}


def catalog() -> list[dict]:
    return [summary(part, raw) for part, raw in library().items()]


# ---------------------------------------------------------------- choosing


def _metric(row, key, what="minimum"):
    m = row.get("metrics", {}).get(key)
    return None if m is None else m.get(what)


def _requirement(row):
    if row.get("kind") in stress_table.RECTIFIERS:
        # a diode: its reverse voltage and forward current, in the same keys as a switch's
        return {"blocking_v": _metric(row, "reverse_v"), "rms_a": _metric(row, "forward_rms_a"),
                "peak_a": _metric(row, "forward_peak_a"), "avg_a": _metric(row, "forward_avg_a"),
                "frequency_hz": None, "v_block": _metric(row, "reverse_v", "steady"),
                "i_rms": _metric(row, "forward_rms_a", "steady"), "i_avg": _metric(row, "forward_avg_a", "steady"),
                "i_peak": _metric(row, "forward_peak_a", "full"), "body_time_s": None}
    return {"avg_a": None, "i_avg": None, "blocking_v": _metric(row, "blocking_v"), "rms_a": _metric(row, "rms_a"),
            "peak_a": _metric(row, "peak_a"), "frequency_hz": _metric(row, "frequency_hz", "steady"),
            "v_block": _metric(row, "blocking_v", "steady"), "i_rms": _metric(row, "rms_a", "steady"),
            "i_peak": _metric(row, "peak_a", "full"), "body_time_s": _metric(row, "body_time_s", "steady"),
            # the same peaks less the numerical node capacitors around the switch (stress_table.device_current), None
            # without node_capacitance; i_peak_at_s: when the raw whole-run peak was read
            "device_peak_a": _metric(row, "device_peak_a"), "i_device": _metric(row, "device_peak_a", "full"),
            "i_peak_at_s": (row.get("metrics", {}).get("peak_a") or {}).get("full_at_s")}


def _fits(s, req):
    if req["blocking_v"] is not None and (s["vds_max_v"] or 0) < req["blocking_v"]:
        return f"耐压 {s['vds_max_v']:g} V < 应力表要求 {req['blocking_v']:.3g} V"
    if req["rms_a"] is not None and (s["id_a"] or 0) < req["rms_a"]:
        return f"连续电流 {s['id_a']:g} A < 应力表要求 {req['rms_a']:.3g} A"
    return _peak_rejects(s, req)


PEAK_NOTE = ("峰值只和手册脉冲漏极电流 IDM 的绝对上限比过，没超过不等于安全：IDM 有脉宽、占空比和温度条件，"
             "还要对照手册的安全工作区（SOA）曲线和瞬态热阻单独核对")


def _over_idm(s, req):
    """The peaks of ``req`` (measured, derated requirement) above the datasheet pulsed limit IDM, as text; ''
    when none is.  Refuse only with s['id_pulse_a'] on file."""
    got = (f"实测峰值 {req['i_peak']:.3g} A" if req.get("i_peak") is not None else "")
    need = (f"应力表要求（含降额）{req['peak_a']:.3g} A" if req.get("peak_a") is not None else "")
    if max(p for p in (req.get("peak_a"), req.get("i_peak")) if p is not None) <= s["id_pulse_a"]:
        return ""
    page = f"，手册第 {s['id_pulse_page']} 页" if s.get("id_pulse_page") else ""
    return f"{'、'.join(x for x in (got, need) if x)} > IDM {s['id_pulse_a']:g} A{page}"


def _device_side(req):
    """The peaks the circuit's own elements carry through the switch (stress_table device_peak_a), in the keys
    _over_idm reads; None when the run had no numerical node capacitance to take off."""
    if req.get("device_peak_a") is None and req.get("i_device") is None:
        return None
    return {"peak_a": req.get("device_peak_a"), "i_peak": req.get("i_device")}


def _peak_rejects(s, req):
    """Measured peak, or the derated peak requirement, above the datasheet pulsed limit IDM: refuse -- unless
    what goes over is the numerical node capacitance on the switch's terminals (and on the nets joined to them
    through resistors and switches that are on, stress_table.device_current): then the part is kept and
    its peak is pending (_peak_pending), never passed.  Shared by the automatic pick and a caller's own part
    (both go through _fits)."""
    peaks = [p for p in (req.get("peak_a"), req.get("i_peak")) if p is not None]
    if not peaks:
        return None
    if s.get("id_pulse_a") is None:
        return "手册脉冲电流 IDM 没有录入，峰值电流查不了"
    over = _over_idm(s, req)
    if not over:
        return None
    device = _device_side(req)
    if device is not None and not _over_idm(s, device):
        return None
    if device is not None:
        over += (f"；扣掉开关两端（连同经电阻或导通开关相连的）节点上数值稳定电容的电流后仍有 {max(v for v in device.values() if v is not None):.3g} A，"
                 "无法按该手册脉冲上限选用")
    return f"峰值电流超过脉冲上限：{over}"


def _peak_pending(s, req):
    """The note of a part whose raw peak is over IDM only by the numerical node capacitance on the switch's
    terminals (review 12-08: such a peak is pending, a peak the circuit carries is still refused); None otherwise."""
    if s.get("id_pulse_a") is None or not any(req.get(k) is not None for k in ("peak_a", "i_peak")):
        return None
    over, device = _over_idm(s, req), _device_side(req)
    if not over or device is None or _over_idm(s, device):
        return None
    at = f"（{req['i_peak_at_s']:.9g} s）" if req.get("i_peak_at_s") is not None else ""
    left = max(v for v in device.values() if v is not None)
    return (f"待核：{over}{at}，但这部分是开关两端（连同经电阻或导通开关相连的）节点上数值稳定电容（transient.node_capacitance）的充放电，"
            f"扣掉后电路元件流过的峰值（含降额）是 {left:.3g} A，在 IDM 以内。不拒绝也不算通过："
            "要么去掉或减小数值稳定电容、改填手册 Coss 后重跑这个工况，要么由人核对这一时刻的波形")


def peak_check(s, req):
    """What the report says about the peak of a part that passed: the numbers, never 'safe'; ``pending`` with
    the note when only the numerical node capacitance takes the raw peak over IDM."""
    if req.get("peak_a") is None and req.get("i_peak") is None:
        return None
    out = {"peak_a": req.get("i_peak"), "required_a": req.get("peak_a"), "id_pulse_a": s.get("id_pulse_a"),
           "page": s.get("id_pulse_page"), "note": PEAK_NOTE}
    if req.get("i_peak_at_s") is not None:
        out["peak_at_s"] = req["i_peak_at_s"]
    if _device_side(req) is not None:
        out.update(device_peak_a=req.get("i_device"), device_required_a=req.get("device_peak_a"))
    pending = _peak_pending(s, req)
    if pending:
        out.update(status="待核", pending=pending)
    return out


def _drive(gate):
    aux = auxiliary_data()["gate_driver"]
    out = {"vgs_on": aux["vdd_v"], "vgs_off": 0.0, "rg_on": aux["rg_external_ohm"] + aux["pull_up_ohm"],
           "rg_off": aux["rg_external_ohm"] + aux["pull_down_ohm"]}
    for key, value in (gate or {}).items():
        if key not in out:
            raise PartsError(f"gate 只能改 {sorted(out)}")
        out[key] = float(value)
    return out


def driver_misfit(drive) -> str | None:
    """Said when the built-in driver chip cannot make this gate voltage: its name must not stand in the report as
    the chip chosen (a 5 V gate was given UCC27211, whose supply is 8 to 17 V)."""
    aux = auxiliary_data()["gate_driver"]
    low, high = aux["vdd_range_v"]
    swing = drive["vgs_on"] - min(drive["vgs_off"], 0.0)
    if low <= swing <= high:
        return None
    return (f"驱动芯片没有选：内置的只有 {aux['part']}，供电范围 {low:g}～{high:g} V（TI SLUSAT7H 表 5.3），给不出这里的栅极摆幅 {swing:g} V。"
            f"没有写明的驱动电阻和自动估的驱动耗电仍按它的参数算，只作参考；请按 {swing:g} V 另选驱动芯片，"
            "在 gate 里写它的 rg_on、rg_off（芯片内阻加外接电阻），在 auxiliary 里写它的耗电")


def loss_library() -> str | None:
    """None when the optional loss library powerdesignkit imports; else LOSS_LIBRARY_MISSING."""
    try:
        from powerdesignkit.device.schema import Device  # noqa: F401
        from powerdesignkit.losses import models, operating  # noqa: F401    # what PowerDesign.device_loss imports
    except ImportError:
        return LOSS_LIBRARY_MISSING
    return None


def unpicked_reason(group, options, no_library: bool) -> str:
    """Why a switch of ``group`` (its bridge leg, or itself) got no part; ``options`` its own, passing first."""
    fits = [o["part"] for o in options if "rejected" not in o]
    if not fits:
        return "内置器件库里没有耐压和电流都够的型号"
    listed = f"耐压和电流够的型号：{'、'.join(fits)}（见 options）"
    if no_library:
        return f"{LOSS_LIBRARY_SHORT}，开关管没有自动选。{listed}"
    if len(group) > 1 and any(o.get("estimated_loss_w") is not None for o in options if "rejected" not in o):
        # this switch has parts with a loss; its leg mate has none of them that fits with a loss (review
        #of #470, blocking 1: it was told its parts' losses could not be estimated)
        return (f"同一桥臂 {'+'.join(group)} 选同一型号，没有两只管都够、损耗也都算得出的型号（另一只管的原因见它自己的 "
                f"reason）。本管{listed}，可用 parts 给两只管分别指定")
    return f"{listed}，但都算不出损耗（见 options 的 loss_reason），可用 parts 指定一个"


def next_step(report) -> str:
    """What to call after choose_parts, true to what was bound: a switch left without a part keeps its own
    on-resistance and has no thermal model, and efficiency_estimate needs its loss in losses, which replace the
    power file's own list (review of #470, blocking 3: the answer said every part was bound)."""
    power = report["power_file"]
    open_switches = [d["ref"] for d in report["devices"] if d.get("kind") != "D" and not d.get("part")]
    if not open_switches:
        return ("器件已绑到新候选（导通电阻、电感串联电阻已改）。用新候选："
                f"efficiency_estimate(candidate_id, power_file=\"{power}\", input=..., output=...)，"
                "辅助用电、采样电阻和电感磁芯损耗从这个文件读，不用再写 losses；"
                "export_simulation_model(target=\"plecs\") 不写 plecs_thermal 时用这里生成的热模型。"
                "改了电感值或换了开关后要重新调用 choose_parts。")
    if report.get("loss_library"):
        why, then = "没装损耗库，见 loss_library", "装好损耗库、重启 MCP 服务后重新调用 choose_parts。"
    else:
        why, then = "原因见 devices 各自的 reason", "按原因改好后重新调用 choose_parts，或用 parts 指定型号。"
    return (f"开关 {'、'.join(open_switches)} 没有选上型号（{why}）：新候选里它们的导通电阻没改，也没有它们的热模型；"
            f"选上的二极管和电感已绑定。{then}"
            f"现在就要估效率：efficiency_estimate(candidate_id, power_file=\"{power}\", input=..., output=..., "
            "losses=[...])，losses 会整表替换这个文件里的 losses，所以要把文件里 losses 的各项（辅助用电、采样电阻）"
            "照抄进去，再加上按手册手算的这些开关的损耗（category \"device\"，写 ref 和依据）；"
            "export_simulation_model(target=\"plecs\") 要在 plecs_thermal 里自己给这些开关的热模型。")


def _estimate(part, raw, req, drive, tj):
    """Watts of one part at the simulated point (for ranking; efficiency_estimate does it cycle by cycle)."""
    if req["i_rms"] is None:
        return None
    if not req["frequency_hz"] or req["v_block"] is None:   # held on or off in the window: conduction only
        return rds_hot(raw, drive, tj)[0] * req["i_rms"] ** 2
    i = max(abs(req["i_rms"]), 1e-3)
    t_rev = min((req["body_time_s"] or 0.0), 0.5 / req["frequency_hz"])
    op = {"format": "powerdesignkit.operating/1", "device": part, "role": "switch", "fsw": req["frequency_hz"],
          "v_block": max(req["v_block"], 1e-3), "i_rms": i, "i_on": i, "i_off": i, **drive, "tj": tj,
          "hard_recovery": True, "t_rev": t_rev, "i_rev": i if t_rev else 0.0}
    try:
        _, result = PowerDesign.device_loss(part, raw, op)
    except (ValueError, ImportError):
        return None
    return result.total


DIODE_NOTE = ("网表里的二极管模型（Is、N、串联电阻）不变。损耗按手册 25 °C 正向压降最大值 × 平均电流算，只用测试电流"
              "不低于工作电流峰值的那一项：这一项是这段电流内压降的上界（肖特基压降随结温升高而降低，25 °C 的最大值"
              "也是更热时的上界）；工作电流峰值超过手册所有测试电流时不给损耗、列为缺数据。平均电流额定值带手册的"
              "引脚温度条件。肖特基没有反向恢复。浪涌电流 IFSM 没有录入，峰值没有核")


def _diode_fits(s, req, raw):
    """Why the part does not fit (None when it does), and the rating it fits by with that rating's condition."""
    if req["blocking_v"] is not None and (s["vrrm_v"] or 0) < req["blocking_v"]:
        return f"反向耐压 {s['vrrm_v']:g} V < 应力表要求 {req['blocking_v']:.3g} V", None
    rating = None
    if req["avg_a"] is not None:
        ratings = diode_ratings(raw)
        rating = next((r for r in ratings if r["a"] >= req["avg_a"]), None)
        if rating is None:
            return f"平均正向电流 {s['if_avg_a'] or 0:g} A < 应力表要求 {req['avg_a']:.3g} A", None
        if "tl_c" in rating:
            rating = {**rating, "condition": f"手册 {rating['a']:g} A 的条件是引脚温度不超过 {rating['tl_c']:g} °C，"
                                             "实装散热要保证"}
    if not s["vf_max_v"]:
        return "手册正向压降没有录入，损耗算不了", None
    return None, rating


def _forward_peak(req):
    return next((req[k] for k in ("i_peak", "peak_a", "rms_a", "avg_a") if req.get(k) is not None), None)


def _diode_loss(part, raw, req, tj):
    """(watts, None) of a diode at the simulated point, an upper bound: the datasheet's largest forward drop
    over the currents it carries (diode_vf_bound) × the average forward current; (None, reason) without one."""
    if req.get("i_avg") is None:
        return None, "应力表没有这个二极管的平均正向电流"
    if req["i_avg"] <= 0:
        return 0.0, None      # no forward current in this run (an input diode while the bank supplies the load)
    vf, _, why = diode_vf_bound(raw, _forward_peak(req) or req["i_avg"])
    return (None, why) if vf is None else (vf * req["i_avg"], None)


def _diode_thermal(raw, s, loss_w, tj_c):
    """Junction temperature without a heatsink: the datasheet's own junction-to-ambient resistance where it
    gives one (a stated copper pad), else RTH_JA."""
    if loss_w is None:
        return {"tj_c": tj_c, "note": "没有损耗估计，结温没有核"}
    rth = _value(raw, "rth_ja") or RTH_JA
    tj = AMBIENT_C + rth * loss_w
    tj_max = s.get("tj_max_c") or 150.0
    out = {"loss_w": loss_w, "tj_estimated_c": tj, "rth_ja_k_per_w": rth, "ambient_c": AMBIENT_C,
           "rth_basis": "手册 RθJA" if _value(raw, "rth_ja") else f"未给 RθJA，按 {RTH_JA:g} °C/W"}
    if tj > tj_max:
        return {**out, "tj_c": tj_max, "ok": False,
                "note": f"不加散热时约 {loss_w:.3g} W，结温约 {tj:.0f} °C，超过上限 {tj_max:g} °C：要加散热或换压降更低的型号"}
    return {**out, "tj_c": max(tj, tj_c), "ok": True}


def choose_diode(ref, req, want, lib, tj_c):
    """The item of one diode: requirement, options (passing first, by estimated loss) and the part, the
    caller's or the lowest-loss passing one; ``part`` is left out with ``reason`` when nothing passes."""
    item = {"ref": ref, "kind": "D", "requirement": {k: req[k] for k in ("blocking_v", "avg_a", "rms_a", "peak_a")}}
    if req["blocking_v"] is None or req["avg_a"] is None:
        item["reason"] = "应力表没有这个二极管的反向电压或正向电流"
        return item
    options = []
    for part, raw in lib.items():
        s = diode_summary(part, raw)
        why, rating = _diode_fits(s, req, raw)
        option = {"part": part, "vrrm_v": s["vrrm_v"], "if_avg_a": s["if_avg_a"], "if_avg_ratings": diode_ratings(raw),
                  "vf_max_v": s["vf_max_v"]}
        if why:
            option["rejected"] = why
        else:
            loss, loss_why = _diode_loss(part, raw, req, tj_c)
            option.update(estimated_loss_w=loss, **({"loss_reason": loss_why} if loss_why else {}),
                          **({"rating": rating} if rating else {}))
        options.append(option)
    # the parts that fit, those with a loss bound first by it; a part that fits without one stays a choice
    # (its loss is then a gap, not a guess)
    passing = sorted((o for o in options if "rejected" not in o),
                     key=lambda o: (o["estimated_loss_w"] is None, o["estimated_loss_w"] or 0.0))
    item["options"] = passing + [o for o in options if "rejected" in o]
    if want is not None:
        o = next((o for o in options if o["part"] == want), None)
        if o is None:
            raise PartsError(f"{ref} 是二极管，{want} 不是库里的二极管；可选：{'、'.join(lib)}")
        if o.get("rejected"):
            raise PartsError(f"{ref} 选 {want} 不够：{o['rejected']}。应力见 requirement，可选的见 options")
        pick, item["picked_by"] = want, "caller"
    elif passing:
        pick = passing[0]["part"]
        item["picked_by"] = "lowest_estimated_loss" if passing[0]["estimated_loss_w"] is not None else "fits_no_loss_bound"
    else:
        item["reason"] = "内置器件库里没有反向耐压和平均电流都够的二极管"
        return item
    raw = lib[pick]
    chosen = next(o for o in options if o["part"] == pick)
    heat = _diode_thermal(raw, diode_summary(pick, raw), chosen.get("estimated_loss_w"), tj_c)
    item.update(part=pick, thermal=heat, tj_c=heat["tj_c"], note=DIODE_NOTE,
                datasheet=raw["source"].get("url"), sha256=raw["source"].get("sha256"),
                **{k: chosen[k] for k in ("loss_reason", "rating") if k in chosen})
    return item


def rds_hot(raw, drive, tj):
    from powerdesignkit.device.schema import Device
    from powerdesignkit.losses import models
    r, _, notes = models.rds_at(Device.from_json(raw), "max", drive["vgs_on"], tj)
    return r, notes


# ---------------------------------------------------------------- auxiliary power


def _closed_loop_probes(table):
    loop = table.get("closed_loop") or {}
    probes = {p["name"]: p for p in table.get("simulation", {}).get("probes", []) if isinstance(p, dict)}
    used = []
    for item in (loop.get("inputs") or {}).values():
        name = item.get("probe") if isinstance(item, dict) else None
        if name in probes and name not in used:
            used.append(name)
    return [(n, probes[n].get("kind")) for n in used]


def auxiliary(table, layout, rows, chosen, raws, drive, supply_v, probe_rms=None):
    """Auxiliary power of a typical build: drivers, controller, sensing, rails (each line with its basis)."""
    probe_rms = probe_rms or {}
    data = auxiliary_data()
    drv, ctl, ina, shunt = data["gate_driver"], data["controller"], data["current_sense"], data["shunt"]
    ldo, buck, divider, fan = data["ldo"], data["aux_buck"], data["divider"], data["fan"]
    legs = stress_table_legs(layout)
    switches = [r["ref"] for r in rows if r["kind"] in stress_table.SWITCHES]
    in_leg = {s for leg in legs for s in leg}
    drivers = len(legs) + len([s for s in switches if s not in in_leg])
    high = [leg[0] for leg in legs] + [s for s in switches if s not in in_leg]
    fsw = {r["ref"]: _metric(r, "frequency_hz", "steady") or 0.0 for r in rows}
    qg = {s: _value(raws[chosen[s]], "qg", "max", vgs=drive["vgs_on"]) or _value(raws[chosen[s]], "qg", None,
                                                                              vgs=drive["vgs_on"])
          for s in switches if s in chosen}
    gate_a = math.fsum(qg[s] * fsw[s] for s in qg)
    i10 = drivers * drv["quiescent_a"] + gate_a
    probes = _closed_loop_probes(table)
    currents = [n for n, kind in probes if kind == "current"]
    volts = [n for n, kind in probes if kind == "voltage"]
    i33 = ctl["current_a"] + ina["quiescent_a"] * len(currents)
    items = [
        {"name": f"驱动芯片 {drv['part']} ×{drivers} 工作电流", "category": "auxiliary",
         "watts": drivers * drv["quiescent_a"] * drv["vdd_v"],
         "basis": f"{drv['quiescent_a'] * 1e3:g} mA × {drv['vdd_v']:g} V × {drivers} 片（每个桥臂或单管一片）；{drv['basis']}"},
        {"name": "自举二极管压降损耗", "category": "auxiliary",
         "watts": math.fsum(qg[s] * fsw[s] for s in high if s in qg) * drv["bootstrap_vf_v"],
         "basis": "Σ 上管 Qg × fsw × VF " + f"{drv['bootstrap_vf_v']:g} V（" + ("、".join(
             f"{s} {qg[s] * 1e9:.3g} nC × {fsw[s] / 1e3:.4g} kHz" for s in high if s in qg)
             or ("上管没有选上型号，Qg 不知道，没有计入" if high else "没有上管，不用自举")) + "）"},
        {"name": f"控制器 {ctl['part']}", "category": "auxiliary", "watts": ctl["rail_v"] * ctl["current_a"],
         "basis": f"{ctl['rail_v']:g} V × {ctl['current_a'] * 1e3:g} mA：{ctl['basis']}"},
    ]
    if currents:
        items.append({"name": f"电流采样放大器 {ina['part']} ×{len(currents)}", "category": "auxiliary",
                      "watts": ina["rail_v"] * ina["quiescent_a"] * len(currents),
                      "basis": f"{ina['basis']} × {ina['rail_v']:g} V × {len(currents)} 路（控制器读的电流：{'、'.join(currents)}）"})
        for name in currents:
            items.append({"name": f"电流采样电阻 {shunt['part']}（{name}）", "category": "other",
                          "shunt": {"probe": name, "ohm": shunt["ohm"]},
                          "basis": f"{shunt['basis']}；按效率窗口内 {name} 的有效值算 R·I²",
                          "watts_at_choose": shunt["ohm"] * probe_rms.get(name, 0.0) ** 2})
    if volts:
        items.append({"name": f"电压采样分压 ×{len(volts)}", "category": "auxiliary",
                      "watts": len(volts) * supply_v ** 2 / divider["ohm"],
                      "basis": f"{divider['basis']}，按最高电压 {supply_v:.4g} V 计（{'、'.join(volts)}）"})
    if supply_v > buck["max_input_v"]:
        return items, (f"辅助电源自动估算只到 {buck['max_input_v']:g} V 母线（{buck['part']}）；本电路最高 {supply_v:.4g} V，"
                       "请自己在 auxiliary 里列辅助电源")
    if supply_v > ldo["max_input_v"] - 2:
        rail = buck["output_v"]
        p_rail = rail * (i10 + i33)
        items.append({"name": f"辅助电源 {buck['part']}（{supply_v:.4g} V → {rail:g} V）转换损耗", "category": "auxiliary",
                      "watts": p_rail * (1 / buck["efficiency"] - 1),
                      "basis": f"输出 {rail:g} V × {(i10 + i33) * 1e3:.4g} mA = {p_rail:.4g} W；效率 {buck['efficiency']:.0%}（{buck['basis']}）；损耗 = P × (1/η − 1)"})
    else:
        rail = supply_v
        if rail < drv["vdd_v"] + ldo["dropout_v"]:
            return items, (f"最高电压 {supply_v:.4g} V 不够给 {drv['vdd_v']:g} V 驱动轨稳压，"
                           "请自己在 auxiliary 里列辅助电源（如升压辅助电源）")
    items.append({"name": f"{drv['vdd_v']:g} V 驱动轨 {ldo['part']} 压降", "category": "auxiliary",
                  "watts": (rail - drv["vdd_v"]) * i10,
                  "basis": f"({rail:.4g} − {drv['vdd_v']:g}) V × {i10 * 1e3:.4g} mA（驱动工作 {drivers * drv['quiescent_a'] * 1e3:.3g} mA"
                           f" + 栅极电荷 {gate_a * 1e3:.3g} mA）；{ldo['basis']}"})
    items.append({"name": f"{ctl['rail_v']:g} V 控制轨 {ldo['part']} 压降", "category": "auxiliary",
                  "watts": (rail - ctl["rail_v"]) * i33,
                  "basis": f"({rail:.4g} − {ctl['rail_v']:g}) V × {i33 * 1e3:.4g} mA"})
    items.append({"name": "风扇", "category": "auxiliary", "watts": fan["watts"], "basis": fan["basis"]})
    return items, None


def stress_table_legs(layout):
    """Every half-bridge leg, also those a closed loop drives (they share one driver chip)."""
    from .sim_setup import _HIGH_LOW, _legs
    return _legs(layout, layout.netlist or {}, [e.id for e in layout.elements if e.kind in _HIGH_LOW])


# ---------------------------------------------------------------- PLECS thermal descriptions


def _axis(values):
    return " ".join(f"{v:.6g}" for v in values)


def _switch_energies(part, raw, drive, i, v, tj):
    if i <= 0 or v <= 0:
        return 0.0, 0.0
    op = {"format": "powerdesignkit.operating/1", "device": part, "role": "switch", "fsw": 1.0, "v_block": v,
          "i_rms": i, "i_on": i, "i_off": i, **drive, "tj": tj, "hard_recovery": True, "t_rev": 0.0, "i_rev": 0.0}
    _, result = PowerDesign.device_loss(part, raw, op)
    w = {item.key: item for item in result.items}
    e_on = w["turn_on"].watts + (w["coss"].watts if "coss" in w else 0.0)
    rec = w.get("recovery")
    if rec is not None:
        # the opposite body diode's reverse-recovery charge is swept out through this switch at turn-on
        e_on += rec.extra.get("opposite_switch_watts", 0.0)
    return e_on, w["turn_off"].watts


def plecs_switch_xml(part, raw, drive, i_max, temps=(25.0, 75.0, 125.0)):
    v_max = _value(raw, "vds_max")
    cond_i = [i_max * k / 8 for k in range(-8, 9)]
    # The model assigns zero hard-switching energy to reverse current or voltage.
    # Include that quadrant so a synchronous leg cannot extrapolate negative energy.
    currents = [-i_max, *cond_i[8:]]
    volts = [-v_max, *(v_max * k / 4 for k in range(5))]
    on, off = [], []
    for t in temps:
        rows = [[_switch_energies(part, raw, drive, i, v, t) for i in currents] for v in volts]
        on.append([[e[0] for e in row] for row in rows])
        off.append([[e[1] for e in row] for row in rows])
    drops = [[rds_hot(raw, drive, t)[0] * i for i in cond_i] for t in temps]

    def energy(tag, table):
        temp_xml = "".join("<Temperature>" + "".join(f"<Voltage>{_axis([e * 1e6 for e in row])}</Voltage>" for row in t)
                           + "</Temperature>" for t in table)
        return (f"<{tag}><ComputationMethod>Table only</ComputationMethod><Formula>E</Formula>"
                f"<CurrentAxis>{_axis(currents)}</CurrentAxis><VoltageAxis>{_axis(volts)}</VoltageAxis>"
                f"<TemperatureAxis>{_axis(temps)}</TemperatureAxis><Energy scale=\"1e-06\">{temp_xml}</Energy></{tag}>")
    cond = ("<ConductionLoss><ComputationMethod>Table only</ComputationMethod><Formula>V</Formula>"
            f"<CurrentAxis>{_axis(cond_i)}</CurrentAxis><TemperatureAxis>{_axis(temps)}</TemperatureAxis>"
            "<VoltageDrop scale=\"1\">" + "".join(f"<Temperature>{_axis(row)}</Temperature>" for row in drops)
            + "</VoltageDrop></ConductionLoss>")
    return _package("MOSFET", raw, energy("TurnOnLoss", on) + energy("TurnOffLoss", off) + cond, [
        "由 Circuit Drawer 按器件手册快照生成（powerdesignkit 一阶模型，与 ngspice 效率估算同一份数据）。",
        f"驱动 {drive['vgs_on']:g}/{drive['vgs_off']:g} V，外接栅阻 开通 {drive['rg_on']:g} Ω、关断 {drive['rg_off']:g} Ω。",
        "开通能量含 Eoss 和对侧体二极管 Qrr·V（硬开关、按同型号对管）；导通压降 = RDS(on)(Tj, 最大值列) × I，正反向相同。"])


def plecs_body_diode_xml(part, raw, i_max, temps=(25.0, 75.0, 125.0)):
    vsd = _value(raw, "vsd", "max") or _value(raw, "vsd")
    qrr = _value(raw, "qrr", "typ") or _value(raw, "qrr")
    if vsd is None:
        return None
    currents = [i_max * k / 8 for k in range(9)]
    v_max = _value(raw, "vds_max")
    drops = [[0.0 if i == 0 else vsd for i in currents] for _ in temps]
    # 1/4 Qrr V per recovery in the diode itself (same split as the ngspice estimate)
    # PLECS measures diode blocking voltage from anode to cathode.
    volts = [v_max * k / 4 for k in (-4, -3, -2, -1, 0, 1)]
    err = [[[0.0 if i == 0 else 0.25 * (qrr or 0.0) * max(0., -v) * 1e6 for i in currents] for v in volts] for _ in temps]
    temp_xml = "".join("<Temperature>" + "".join(f"<Voltage>{_axis(row)}</Voltage>" for row in t) + "</Temperature>"
                       for t in err)
    # PLECS requires both switching events. The body diode's recovery energy belongs to turn-off.
    body = ("<TurnOnLoss><ComputationMethod>Table only</ComputationMethod>"
            "<CurrentAxis>0</CurrentAxis><VoltageAxis>0</VoltageAxis><TemperatureAxis>25</TemperatureAxis>"
            '<Energy scale="1"><Temperature><Voltage>0</Voltage></Temperature></Energy></TurnOnLoss>'
            "<TurnOffLoss><ComputationMethod>Table only</ComputationMethod><Formula>E</Formula>"
            f"<CurrentAxis>{_axis(currents)}</CurrentAxis><VoltageAxis>{_axis(volts)}</VoltageAxis>"
            f"<TemperatureAxis>{_axis(temps)}</TemperatureAxis><Energy scale=\"1e-06\">{temp_xml}</Energy></TurnOffLoss>"
            "<ConductionLoss><ComputationMethod>Table only</ComputationMethod><Formula>V</Formula>"
            f"<CurrentAxis>{_axis(currents)}</CurrentAxis><TemperatureAxis>{_axis(temps)}</TemperatureAxis>"
            "<VoltageDrop scale=\"1\">" + "".join(f"<Temperature>{_axis(row)}</Temperature>" for row in drops)
            + "</VoltageDrop></ConductionLoss>")
    return _package("Diode", raw, body, [
        "体二极管：导通压降取手册 VSD（最大值列）为常数；反向恢复能量 ¼·Qrr·V（Qrr 取手册测试条件值）。",
        "由 Circuit Drawer 按器件手册快照生成。"], suffix=" body diode")


def _package(kind, raw, data, comments, suffix=""):
    rth = _value(raw, "rth_jc") or 0.5
    # Preserve the model's one-pole time constant; Cauer elements take thermal capacitance in J/K.
    tau_s = .001
    lines = "".join(f"<Line>{escape(c)}</Line>" for c in comments + [
        f"结壳一阶热网络的时间常数取 {tau_s*1000:g} ms（模型假设），热容 C = τ/R。",
        f"手册：{raw['source'].get('url', raw['source'].get('file'))}，SHA-256 {raw['source'].get('sha256', '')[:16]}…"])
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<SemiconductorLibrary xmlns="http://www.plexim.com/xml/semiconductors/" version="1.1">'
            f'<Package class="{kind}" vendor="{escape(raw.get("manufacturer") or "")}" '
            f'partnumber="{escape(raw["part"] + suffix)}"><Variables/>'
            f'<SemiconductorData type="{kind}">{data}</SemiconductorData>'
            f'<ThermalModel><Branch type="Cauer"><RCElement R="{rth:.6g}" C="{tau_s/rth:.6g}"/></Branch></ThermalModel>'
            f'<Comment>{lines}</Comment></Package></SemiconductorLibrary>\n')


# ---------------------------------------------------------------- simulation + binding


def simulate(layout, *, window, profile, base_dir, should_stop, timeout=600, material="N87"):
    since = time.monotonic()
    cycles, factors = stress_table.settings(window, None)
    trace = magnetics_design.MagneticTrace(with_losses=True, numerical=True)
    deck = spice.make_deck(layout, profile, base_dir, capture=trace.capture)
    engine = spice.executable(None)
    if not engine:
        raise PartsError("未找到 ngspice。")
    from .probe_records import probed
    with probed(deck, trace, engine, timeout, prefix="cd_parts_", should_stop=should_stop, since=since) as made:
        made.inspect(deck)
        # a run with a fine record segment (fine_start) or in parts captures devices over its last part only
        times, data = stress_table._read(made.states, trace, deck, spice.capture_start(deck))
        from .efficiency import _column
        header, columns = _column(made.waves, deck.columns)
    stress = stress_table.analyse(trace, times, data, cycles, factors)
    stress["device_probes"] = made.about()
    steady = stress["windows"]["steady"]
    rms = {}
    if not steady.get("reason"):
        from .parameter_search import interval, mean
        for k, name in enumerate(header[1:], 1):
            ts, sq = interval(columns[0], [x * x for x in columns[k]], steady["start_s"], steady["end_s"])
            rms[name.rsplit("_", 1)[0]] = math.sqrt(mean(ts, sq))
    stress["probe_rms"] = rms
    stress["captured_from_s"] = spice.capture_start(deck)
    # each inductor's largest current over the whole capture: a short over-current case may end before
    # the steady window the loss design needs, its peak still sizes the core
    stress["inductor_peaks"] = {e.id: max((abs(x) for x in data["i:" + e.id]), default=0.0)
                                for e in layout.elements if e.kind == "L" and "i:" + e.id in data}
    # switches on an averaged (line-frequency) leg: conduction point over the whole capture
    stress["averaged_points"] = {ref: stress_table.averaged_leg_point(trace, times, data, ref) for ref in trace.averaged}
    cfg = magnetics_design.settings({"material": material})
    _, specs = magnetics_design.specs(trace, times, data, cycles, cfg["line_hz"])
    magnetics = {}
    for spec in specs:
        if "reason" in spec:
            magnetics[spec["ref"]] = {"kind": spec["kind"], "reason": spec["reason"]}
        else:
            magnetics[spec["ref"]] = {"kind": spec["kind"], "spec": spec, **magnetics_design.design(spec, cfg)}
    return stress, magnetics, cfg, hashlib.sha256(deck.text.encode("ascii")).hexdigest()


LINE_SPAN_MAX = 0.2   # s: a common period of the line frequencies longer than this is not looked for


def line_window(table) -> dict | None:
    """Switching cycles of the fastest switch that cover whole periods of every line frequency of the
    circuit (sine sources, a three-phase output's w0), or None for a DC converter.  Ranking parts on a
    few switching cycles of an AC converter reads the switch currents at one point of the line cycle
    (near a zero crossing the switching loss wins, near the peak the conduction loss) and picks by chance."""
    from fractions import Fraction
    comps = (table.get("simulation") or {}).get("components") or {}
    lines = []
    for cfg in comps.values():
        wave = cfg.get("wave") if isinstance(cfg, dict) else None
        if isinstance(wave, dict) and wave.get("kind") == "sine":
            try:
                # the netlist's own reader: "0.05k" is 50 Hz to ngspice, so it is here
                lines.append(float(spice.number(wave.get("frequency"), "frequency")))
            except (TypeError, ValueError, AttributeError):
                pass
    for key, cfg in ((table.get("closed_loop") or {}).get("inputs") or {}).items():
        if key.startswith("w0") and isinstance(cfg, dict) and isinstance(cfg.get("value"), (int, float)):
            lines.append(cfg["value"] / (2 * math.pi))
    lines = [f for f in lines if f > 0]
    switching = []
    for cfg in comps.values():
        try:
            switching.append(float(spice.number(cfg.get("frequency"), "frequency")))
        except (TypeError, ValueError, AttributeError):
            pass
    switching = [f for f in switching if f > 0 and (not lines or f > 20 * max(lines))]
    if not lines or not switching:
        return None
    periods = [Fraction(1 / f).limit_denominator(100_000) for f in lines]
    common = periods[0]
    for q in periods[1:]:
        # least common multiple of two rational periods
        common = Fraction(math.lcm(common.numerator * q.denominator, q.numerator * common.denominator),
                          common.denominator * q.denominator)
    if float(common) <= LINE_SPAN_MAX:
        span = float(common)
    else:
        # no common period within LINE_SPAN_MAX (50 Hz in, 59.9 Hz out repeat every 10 s): take whole
        # periods of the slowest line frequency, as many as leave the others closest to whole cycles
        slow = max(float(q) for q in periods)
        best = None
        for n in range(1, max(1, int(LINE_SPAN_MAX / slow)) + 1):
            miss = max(abs(n * slow * f - round(n * slow * f)) for f in lines)
            if best is None or miss < best[0] - 1e-9 or (abs(miss - best[0]) <= 1e-9):
                best = (miss, n * slow)
        span = best[1]
    cycles = math.ceil(span * max(switching))
    per_line = {round(f, 6): round(span * f, 4) for f in sorted(set(lines))}
    whole = all(abs(c - round(c)) < 1e-3 for c in per_line.values())
    return {"window": f"last:{cycles}", "span_s": span, "line_hz": sorted(per_line),
            "switching_hz": max(switching), "line_cycles": per_line, "whole_cycles": whole}


def _worst_case_tables(table, worst_cases):
    """[(name, table)] of the stress cases: the same circuit with some simulation values changed."""
    from .sim_setup import update_simulation
    if worst_cases is None:
        return []
    if not isinstance(worst_cases, list) or not all(isinstance(c, dict) for c in worst_cases):
        raise PartsError("worst_cases 写成列表，每项 {name, components, transient}，如 "
                         "[{\"name\": \"低压满载\", \"components\": {\"Vin\": {\"dc\": \"31\"}}}]")
    out = []
    for k, case in enumerate(worst_cases, 1):
        unknown = set(case) - {"name", "components", "transient"}
        if unknown or not (case.get("components") or case.get("transient")):
            raise PartsError(f"worst_cases 第 {k} 项只能有 name、components、transient，且要改点什么：{case}")
        try:
            variant, _ = update_simulation(table, components=case.get("components"), transient=case.get("transient"))
        except ValueError as exc:
            raise PartsError(f"worst_cases 第 {k} 项：{exc}") from None
        out.append((str(case.get("name") or f"工况{k}"), variant))
    return out


def _merge_stress(stress, others):
    """The largest blocking voltage, rms and peak current of each switch over the rated run and the
    worst cases (by ref), with the case that set it; the rated point stays the loss-ranking point."""
    worst = {}
    for name, st in [("额定", stress)] + others:
        for row in st["rows"]:
            req = _requirement(row)
            line = st["averaged_points"].get(row["ref"])
            if line is not None and not line.get("reason"):
                f = st["factors"]
                req.update(blocking_v=line["v_block"] * f["k_v"]["value"], rms_a=line["i_rms"] * f["k_i"]["value"])
            got = worst.setdefault(row["ref"], {})
            if req.get("device_peak_a") is None and req.get("i_device") is None:
                # a run without numerical node capacitance: all of its peak is the circuit's own
                req.update(device_peak_a=req.get("peak_a"), i_device=req.get("i_peak"))
            else:
                got["numerical"] = True
            for key in STRESS_KEYS:
                if req.get(key) is not None and (key not in got or req[key] > got[key][0]):
                    got[key] = (req[key], name)
                    if key == "i_peak":
                        got["i_peak_at_s"] = req.get("i_peak_at_s")
    return worst


def _merge_unconfirmed(stress, others):
    """{ref: [(case, note)]} of the switches whose currents a run could not confirm (stress_table.unconfirmed),
    over the rated run and the worst cases: a rating is not checked if any of them is in doubt (review 12-06
    review: only the overload case's S1 was in doubt and S1 came back with no gap)."""
    doubt = {}
    for name, st in [("额定", stress)] + others:
        for row in st["rows"]:
            if row.get("unconfirmed"):
                doubt.setdefault(row["ref"], []).append((name, row["unconfirmed"]))
    return doubt


def _merge_inductors(magnetics, others, cfg):
    """Each inductor designed for the largest peak current of any case (saturation), with the rated
    run's steady waveform for its losses: the linear inductor of the simulation never shows saturation,
    so the core has to be sized for the worst current the converter will carry.  A worst case is read
    over its whole run (a short over-current case may never reach a steady window); an inductor a case
    gives no current for is returned as unchecked.  others: [(name, magnetics, whole-run peaks)]."""
    unchecked = []
    for ref, m in magnetics.items():
        if m.get("kind") != "L" or "spec" not in m:
            continue
        peak, case = m["spec"]["peak_current_a"], "额定"
        for name, mags, peaks in others:
            other = mags.get(ref) or {}
            got = [x for x in (peaks.get(ref), (other.get("spec") or {}).get("peak_current_a")) if x is not None]
            if not got:
                unchecked.append(f"{ref}：最坏工况“{name}”没有它的电流波形，饱和没有按这个工况核")
                continue
            if max(got) > peak:
                peak, case = max(got), name
        if case == "额定":
            m["peak_case"] = case
            continue
        spec = dict(m["spec"], lambda_peak=m["spec"]["inductance"] * peak, peak_current_a=peak)
        magnetics[ref] = {"kind": "L", "spec": spec, **magnetics_design.design(spec, cfg), "peak_case": case}
    return unchecked


def _thermal(part, raw, req, drive, tj_c, loss_w, s):
    """Junction temperature without a heatsink (RθJA × the estimated loss above the bench ambient).  Above
    tj_c the part's RDS(on) and loss are worked out again at that temperature until it settles."""
    tj_max = s.get("tj_max_c") or 150.0
    if loss_w is None:
        return {"tj_c": tj_c, "note": "没有损耗估计，结温没有核"}
    tj = AMBIENT_C + RTH_JA * loss_w
    out = {"loss_w_at_tj_c": loss_w, "tj_estimated_c": tj, "rth_ja_k_per_w": RTH_JA, "ambient_c": AMBIENT_C}
    if tj <= tj_c:
        return {**out, "tj_c": tj_c, "ok": True}
    for _ in range(8):
        at = min(tj, tj_max)
        loss = _estimate(part, raw, req, drive, at)
        if loss is None:
            break
        new = AMBIENT_C + RTH_JA * loss
        if abs(new - tj) < 0.5 or new > tj_max:
            tj = new
            break
        tj = new
    if tj > tj_max:
        return {**out, "tj_c": tj_max, "tj_estimated_c": tj, "ok": False,
                "note": (f"不加散热器时单管损耗约 {loss_w:.3g} W，按 RθJA {RTH_JA:g} °C/W 结温超过上限 {tj_max:g} °C："
                         "要加散热器或换导通电阻更小的型号；导通电阻按上限温度取")}
    return {**out, "tj_c": tj, "tj_estimated_c": tj, "ok": True,
            "note": (f"单管损耗约 {loss_w:.3g} W，按 RθJA {RTH_JA:g} °C/W 结温约 {tj:.0f} °C，高于取值温度 {tj_c:g} °C："
                     f"导通电阻按 {tj:.0f} °C 重取")}


def choose(table, layout, *, parts=None, tj_c=TJ_DEFAULT, gate=None, auxiliary_items="auto", material="N87",
           window="last:8", profile="ieee-single", base_dir=None, should_stop=None, inductor="smallest",
           worst_cases=None):
    """Pick and bind parts; returns (new table, report, {relative path: bytes}).

    ``worst_cases`` [{name, components, transient}]: the same circuit with simulation values changed (a
    low input, the load just under the over-current trip, the storage at its lowest voltage).  Each is
    simulated too: switch ratings and inductor saturation are checked against the largest stress of all
    runs, losses are still ranked at the rated run."""
    line = line_window(table) if window == "last:8" else None
    if line:
        window = line["window"]
    if not isinstance(tj_c, (int, float)) or isinstance(tj_c, bool) or not 25 <= tj_c <= 150:
        raise PartsError("tj_c 是器件取值用的结温（°C），25～150")
    if parts is not None and not isinstance(parts, dict):
        raise PartsError("parts 写成 {器件编号: 型号}，如 {\"S1\": \"CSD18540Q5B\"}；\"*\" 表示所有开关")
    if inductor not in ("smallest", "lowest_loss"):
        raise PartsError("inductor 填 \"smallest\"（通过检查的最小磁芯）或 \"lowest_loss\"（通过检查、损耗最小的磁芯）")
    lib, diodes = library("mosfet"), library("diode")
    for ref, part in (parts or {}).items():
        if part not in lib and part not in diodes:
            raise PartsError(f"{ref} 的型号 {part!r} 不在内置器件库里；可选：{'、'.join([*lib, *diodes])}")
    drive = _drive(gate)
    sim = table.get("simulation", {})
    outputs = [(o or {}).get("model") for o in ((table.get("closed_loop") or {}).get("outputs") or {}).values()]
    if sim.get("model") == "average" or (outputs and all(m == "average" for m in outputs)):
        raise PartsError("选器件要看每个开关的电流电压：用开关模型（model switching）的电路调用")
    cases = _worst_case_tables(table, worst_cases)
    stress, magnetics, cfg, deck_sha = simulate(layout, window=window, profile=profile, base_dir=base_dir,
                                                should_stop=should_stop, material=material)
    others, other_mags = [], []
    from .layout import Layout
    for name, variant in cases:
        try:
            st, mags, _, _ = simulate(Layout.from_dict(variant), window=window, profile=profile, base_dir=base_dir,
                                      should_stop=should_stop, material=material)
        except spice.SpiceError as exc:
            raise PartsError(f"最坏工况“{name}”仿真失败：{spice.brief(exc, 300)}") from None
        others.append((name, st))
        other_mags.append((name, mags, st["inductor_peaks"]))
    worst = _merge_stress(stress, others)
    doubt = _merge_unconfirmed(stress, others)
    unchecked = _merge_inductors(magnetics, other_mags, cfg)
    rows = stress["rows"]
    kinds = {e.id: e.kind for e in layout.elements}
    new = json.loads(json.dumps(table))
    components = new["simulation"]["components"]
    report = {"format": FORMAT, "tj_c": tj_c, "drive": drive, "devices": [], "inductors": [], "missing": list(unchecked),
              "window": stress["windows"]["steady"], "deck_sha256": deck_sha}
    if line:
        counts = "、".join(f"{f:g} Hz {c:g} 个" for f, c in line["line_cycles"].items())
        report["line_window"] = {**line, "note": (
            f"交流电路：按 {'、'.join(f'{f:g}' for f in line['line_hz'])} Hz 的整周期"
            f"（{line['span_s'] * 1e3:.4g} ms：{counts}）读各开关的电流电压来排序，"
            "不是只看最后几个开关周期（那只是工频周期里的一个相位）"
            if line["whole_cycles"] else
            f"交流电路，但各工频没有 {LINE_SPAN_MAX * 1e3:g} ms 以内的公共周期：只按 {line['span_s'] * 1e3:.4g} ms"
            f"（{counts}）读各开关的电流电压来排序，不是每个频率都是整周期，排名带有相位偏差（已降级）；"
            "两边频率相近的器件请用更长的 window 复核")}
    if stress["windows"]["steady"].get("reason"):
        raise PartsError(f"选器件的读数窗口不完整：{stress['windows']['steady']['reason']}"
                         + ("交流电路要整工频周期，仿真至少要比这段长；" if line else "")
                         + "先让电路在额定工况跑到稳态再调用")
    if stress["captured_from_s"]:
        report["note"] = (f"应力和电感峰值电流只取自 {stress['captured_from_s']:g} s 起的记录段（fine_start 或分段续跑的最后一段），"
                          "看不到启动和更早的阶跃峰值；要核对这些峰值请用不分段的电路调用 stress_table，"
                          "或把那个工况放进 worst_cases")
    runs = [("额定", stress), *others]
    fresh = [name for name, st in runs if not st["device_probes"]["reused"]]
    report["device_probes"] = {
        "runs": {name: st["device_probes"] for name, st in runs}, "simulated": len(fresh), "reused": len(runs) - len(fresh),
        "note": (f"这次仿真了 {len(fresh)} 个工况（{'、'.join(fresh)}）" if fresh else "这次没有重跑仿真")
                + (f"，{len(runs) - len(fresh)} 个工况的电路和求解设置与以前相同，读回存下的器件探针" if len(fresh) < len(runs) else "")
                + "；换型号、结温、驱动、磁芯材料或 inductor 再选，只要电路和工况不变就不会重跑"}
    if cases:
        report["worst_cases"] = [name for name, _ in cases]
        report["stress_note"] = ("开关耐压、电流和峰值、电感饱和按额定和 worst_cases 各次仿真中最大的核"
                                 "（worst_cases 的电感峰值取整段波形的绝对最大值，短时过流也算）；损耗排序仍按额定这一次")
    else:
        report["stress_note"] = ("开关耐压、电流和电感饱和只按这一次仿真的工况核。题目里电流更大或电压更高的工况"
                                 "（过流动作前、最低输入、储能最低时削峰）不在里面；仿真里电感是线性的，饱和看不出来。"
                                 "把这些工况写进 worst_cases（只改仿真参数，如 {\"name\": \"低压满载\", \"components\": "
                                 "{\"Vin\": {\"dc\": \"31\"}}}）再选一次")
    chosen, raws, pending, req_of, tj_of = {}, {}, {}, {}, {}
    no_library = loss_library()
    if no_library and any(row["kind"] == "nmos" for row in rows):
        report["loss_library"] = {"installed": False, "note": no_library}
    for row in rows:
        ref, kind = row["ref"], row["kind"]
        if kind not in stress_table.SWITCHES and kind != "D":
            continue
        if kind == "D":
            req = _requirement(row)
            for key in ("blocking_v", "avg_a", "rms_a", "peak_a"):
                if key in worst.get(ref, {}) and (req.get(key) is None or worst[ref][key][0] > req[key]):
                    req[key] = worst[ref][key][0]
            item = choose_diode(ref, req, (parts or {}).get(ref), diodes, tj_c)
            report["devices"].append(item)
            if item.get("part"):
                chosen[ref], raws[item["part"]], tj_of[ref] = item["part"], diodes[item["part"]], item["tj_c"]
                if item["thermal"].get("note"):
                    report.setdefault("thermal_notes", []).append(f"{ref} {item['part']}：{item['thermal']['note']}")
                if item.get("loss_reason"):
                    report["missing"].append(f"{ref} {item['part']}：{item['loss_reason']}")
                if (item.get("rating") or {}).get("condition"):
                    report.setdefault("thermal_notes", []).append(f"{ref} {item['part']}：{item['rating']['condition']}")
            else:
                report["missing"].append(f"{ref}：{item['reason']}")
            continue
        item = {"ref": ref, "kind": kind}
        report["devices"].append(item)
        if kind != "nmos":
            item["reason"] = ("内置器件库目前只有 N 沟道 MOSFET（40～100 V）和肖特基二极管；P 沟道和 IGBT 请在 "
                              "efficiency_estimate 的 power_file 里自己给器件数据")
            report["missing"].append(f"{ref}：{item['reason']}")
            continue
        req = _requirement(row)
        if doubt.get(ref):
            # an unconverged diode state the stress table could not read off a meter, in the rated run or a worst
            # case: the current ratings of this switch are not checked, whatever is picked for its voltage
            item["unconfirmed"] = "；".join(note if case == "额定" else f"最坏工况“{case}”：{note}"
                                            for case, note in doubt[ref])
            report["missing"].append(f"{ref}：电流额定值没有核对（{item['unconfirmed']}）")
        line = stress["averaged_points"].get(ref)
        merged = worst.get(ref, {})
        if line is not None:
            if line.get("reason"):
                item["reason"] = line["reason"]
                report["missing"].append(f"{ref}：{item['reason']}")
                continue
            f = stress["factors"]
            req = {"blocking_v": line["v_block"] * f["k_v"]["value"], "rms_a": line["i_rms"] * f["k_i"]["value"],
                   "peak_a": None, "frequency_hz": None, "v_block": line["v_block"], "i_rms": line["i_rms"],
                   "i_peak": None, "device_peak_a": None, "i_device": None, "body_time_s": 0.0}
            item["line_leg"] = {k: line[k] for k in ("leg", "pwm_fraction", "span_s")}
        # ratings against the largest stress of all runs; the rated point keeps v_block, i_rms for the losses
        set_by = {}
        for key in STRESS_KEYS:
            if key in merged and (req.get(key) is None or merged[key][0] > req[key]):
                req[key], set_by[key] = merged[key]
        if not merged.get("numerical"):
            req["device_peak_a"] = req["i_device"] = None      # no run took a numerical capacitor off
        if "i_peak" in set_by:
            req["i_peak_at_s"] = merged["i_peak_at_s"]
        item["requirement"] = {k: req[k] for k in ("blocking_v", "rms_a", "peak_a", "frequency_hz")}
        if set_by:
            item["requirement_case"] = set_by
        if (row.get("reason") and line is None) or req["blocking_v"] is None:
            item["reason"] = row.get("reason") or "应力表没有这个开关的电压（平均桥臂？）"
            report["missing"].append(f"{ref}：{item['reason']}")
            continue
        options = []
        for part, raw in lib.items():
            s = summary(part, raw)
            why = _fits(s, req)
            loss = None if why or no_library else _estimate(part, raw, req, drive, tj_c)
            options.append({"part": part, "vds_max_v": s["vds_max_v"], "id_a": s["id_a"], "id_pulse_a": s["id_pulse_a"],
                            "rds_on_max_ohm_10v_25c": s["rds_on_max_ohm_10v_25c"],
                            **({"rejected": why} if why else {"estimated_loss_w": loss}),
                            **({"loss_reason": LOSS_LIBRARY_SHORT if no_library else "手册数据不够，损耗算不了"}
                               if not why and loss is None else {}),
                            **({"peak_pending": True} if not why and _peak_pending(s, req) else {})})
        # the parts that fit: by estimated loss, then those whose loss cannot be estimated (listed, never dropped)
        passing = sorted((o for o in options if "rejected" not in o),
                         key=lambda o: (o["estimated_loss_w"] is None, o["estimated_loss_w"] or 0.0,
                                        o["rds_on_max_ohm_10v_25c"] or math.inf))
        item["options"] = passing + [o for o in options if "rejected" in o]
        pending[ref] = (item, item["options"])
        req_of[ref] = req
    # one part per bridge leg (the two switches share a footprint and recover into each other)
    groups = [[a, b] for a, b in stress_table_legs(layout) if a in pending and b in pending]
    grouped = {r for g in groups for r in g}
    groups += [[r] for r in pending if r not in grouped]
    for group in groups:
        total = {}
        for ref in group:
            for o in pending[ref][1]:
                if "rejected" in o or o["estimated_loss_w"] is None:
                    total[o["part"]] = None
                elif total.get(o["part"], 0.0) is not None:
                    total[o["part"]] = total.get(o["part"], 0.0) + o["estimated_loss_w"]
        ranked = sorted((w, p) for p, w in total.items() if w is not None)
        for ref in group:
            item, options = pending[ref]
            want = (parts or {}).get(ref, (parts or {}).get("*"))
            if want is not None and want not in lib:
                raise PartsError(f"{ref} 是开关，{want} 是二极管；开关可选：{'、'.join(lib)}")
            if want is not None:
                why = next(o.get("rejected") for o in options if o["part"] == want)
                if why:
                    raise PartsError(f"{ref} 选 {want} 不够：{why}。应力见 requirement，可选的见 options")
                if no_library:
                    raise PartsError(no_library)        # the hot on-resistance bound into the netlist needs it too
                pick, item["picked_by"] = want, "caller"
            elif ranked:
                pick = ranked[0][1]
                item["picked_by"] = ("lowest_estimated_loss" if len(group) == 1 else
                                     f"lowest_estimated_loss_of_leg {'+'.join(group)}")
            else:
                item["reason"] = unpicked_reason(group, options, bool(no_library))
                report["missing"].append(f"{ref}：{item['reason']}")
                continue
            raw = lib[pick]
            loss = next((o.get("estimated_loss_w") for o in options if o["part"] == pick), None)
            heat = _thermal(pick, raw, req_of[ref], drive, tj_c, loss, summary(pick, raw))
            item["thermal"] = heat
            if heat.get("note"):
                report.setdefault("thermal_notes", []).append(f"{ref} {pick}：{heat['note']}")
            tj_of[ref] = heat["tj_c"]
            r, notes = rds_hot(raw, drive, heat["tj_c"])
            before = components.get(ref, {}).get("ron")
            components.setdefault(ref, {})["ron"] = f"{r:.6g}"
            chosen[ref], raws[pick] = pick, raw
            item.update(part=pick, ron_ohm=r, ron_before=before, ron_basis=notes, tj_c=heat["tj_c"],
                        datasheet=raw["source"].get("url"), sha256=raw["source"].get("sha256"))
            peak = peak_check(summary(pick, raw), req_of[ref])
            if peak:
                item["peak_check"] = peak
                if peak.get("pending"):
                    report.setdefault("pending", []).append(f"{ref} {pick}：{peak['pending']}")
    # inductors: the smallest passing ETD design (or the lowest-loss one); its series resistance goes into the netlist
    designs = {}
    for ref, m in magnetics.items():
        if m["kind"] != "L":
            report["missing"].append(f"{ref}：变压器还不能自动选，请在 losses 里给磁芯损耗和绕组铜损")
            continue
        rec = m.get("recommended")
        if rec and inductor == "lowest_loss":
            passing = [c for c in m.get("candidates", []) if c.get("ok")]
            best = min(passing, key=lambda c: (c["total_w"], c["box_volume_cm3"]))
            if best["core"] != rec["core"]:
                winding = best["windings"][0]
                rec = dict(best, series_resistance_ohm=winding["copper_w"] / winding["rms_a"] ** 2)
        if not rec:
            reason = m.get("reason") or "ETD29～ETD59 都放不下（见 design_magnetics 的 candidates）"
            report["inductors"].append({"ref": ref, "reason": reason})
            report["missing"].append(f"{ref}：{reason}")
            continue
        before = components.get(ref, {}).get("series_resistance")
        components.setdefault(ref, {})["series_resistance"] = f"{rec['series_resistance_ohm']:.6g}"
        designs[ref] = {"core": rec["core"], "material": rec["material"], "turns": rec["turns"],
                        "gap_mm": rec["gap_mm"], "inductance_h": m["spec"]["inductance"],
                        "temperature_c": cfg["temperature_c"], "core_w_at_design": rec["core_w"],
                        "copper_w_at_design": rec["copper_w"], "series_resistance_ohm": rec["series_resistance_ohm"],
                        "wire": rec["windings"][0].get("wire"), "strands": rec["windings"][0].get("strands"),
                        "picked_by": inductor}
        report["inductors"].append({"ref": ref, **designs[ref], "series_resistance_before": before,
                                    "temperature_rise_k": rec["temperature_rise_k"], "b_peak_t": rec["b_peak_t"],
                                    "peak_current_a": m["spec"]["peak_current_a"],
                                    "peak_case": m.get("peak_case", "额定")})
    # auxiliary power
    supply = [spice.number(c.get("dc", "0"), ref) for ref, c in components.items() if kinds.get(ref) == "V"]
    supply += [_metric(r, "cap_peak_v", "steady") or 0.0 for r in rows if r["kind"] == "C"]
    supply_v = max([abs(v) for v in supply] or [0.0])
    aux_reason = None
    if auxiliary_items == "auto":
        aux, aux_reason = auxiliary(new, layout, rows, chosen, {p: lib.get(p) or diodes[p] for p in chosen.values()}, drive, supply_v,
                                    stress.get("probe_rms"))
    elif isinstance(auxiliary_items, list):
        aux = auxiliary_items
    elif isinstance(auxiliary_items, dict) and set(auxiliary_items) == {"none"} and isinstance(auxiliary_items["none"], str):
        aux = []
    else:
        raise PartsError("auxiliary 填 \"auto\"、自己的损耗列表，或 {\"none\": \"没有辅助用电的理由\"}")
    if aux_reason:
        report["missing"].append(aux_reason)
    misfit = driver_misfit(drive)
    if misfit:
        report["missing"].append(misfit)
    report["auxiliary"] = {"items": aux, "supply_v": supply_v, "total_w": math.fsum(i.get("watts", 0.0) for i in aux)}
    # files
    key = hashlib.sha256(json.dumps([chosen, designs, aux, drive, tj_c, tj_of], sort_keys=True,
                                    default=str).encode()).hexdigest()[:12]
    folder = f"parts/{key}"
    files, devices, thermal = {}, {}, {}
    for ref, part in chosen.items():
        if part in diodes:
            files[f"{folder}/{part}.json"] = json.dumps(diodes[part], ensure_ascii=False, indent=1).encode("utf-8")
            devices[ref] = {"file": f"{part}.json", "operating": {"tj": tj_of.get(ref, tj_c), "stat": "max",
                                                                 "hard_recovery": False}}
            continue
        files[f"{folder}/{part}.json"] = json.dumps(lib[part], ensure_ascii=False, indent=1).encode("utf-8")
        devices[ref] = {"file": f"{part}.json", "operating": {**drive, "tj": tj_of.get(ref, tj_c), "hard_recovery": True}}
        row = next(r for r in rows if r["ref"] == ref)
        line = stress["averaged_points"].get(ref) or {}
        # the loss tables span the currents the part carries, not a numerical node capacitor's discharge
        peak = (_metric(row, "device_peak_a", "full") or _metric(row, "peak_a", "full")
                or (line.get("i_rms", 0.0) * 2 ** 0.5) or 1.0)
        i_max = max(2 * peak, 1.0)
        files[f"{folder}/plecs/{ref}.xml"] = plecs_switch_xml(part, lib[part], drive, i_max).encode("utf-8")
        thermal[ref] = {"xml": f"{folder}/plecs/{ref}.xml", "case_temperature_c": tj_of.get(ref, tj_c)}
        element = next(e for e in layout.elements if e.id == ref)
        body = plecs_body_diode_xml(part, lib[part], i_max)
        if body and element.opts.get("diode", True) is not False:
            files[f"{folder}/plecs/{ref}_body_diode.xml"] = body.encode("utf-8")
            thermal[f"{ref}.diode"] = {"xml": f"{folder}/plecs/{ref}_body_diode.xml", "case_temperature_c": tj_of.get(ref, tj_c)}
    every = {**lib, **diodes}
    source = "；".join(f"{ref} {part}（{every[part].get('manufacturer')}，手册 SHA-256 {every[part]['source'].get('sha256', '')[:8]}…）"
                      for ref, part in chosen.items())
    power = {"format": POWER_FORMAT, "demo": False,
             "source": (f"choose_parts 内置器件库：{source or '没有选上型号'}；驱动{'没有合适的内置型号' if misfit else ' ' + auxiliary_data()['gate_driver']['part']}，"
                        f"{drive['vgs_on']:g} V，开通 {drive['rg_on']:g} Ω、关断 {drive['rg_off']:g} Ω；结温 {tj_c:g} °C"),
             "devices": devices, "losses": aux, "magnetics": designs}
    if isinstance(auxiliary_items, dict):
        power["auxiliary_none"] = auxiliary_items["none"]
    files[f"{folder}/power.json"] = json.dumps(power, ensure_ascii=False, indent=1).encode("utf-8")
    new["parts"] = {"format": FORMAT, "power_file": f"{folder}/power.json", "devices": chosen,
                    "inductors": {r: {k: d[k] for k in ("core", "material", "turns", "inductance_h")} for r, d in designs.items()},
                    "plecs_thermal": thermal, "tj_c": tj_c}
    report.update(power_file=f"{folder}/power.json", plecs_thermal=thermal)
    return new, report, files


# ---------------------------------------------------------------- efficiency hooks


def core_loss(design, times, current, bounds, *, window=None):
    """Core loss in watts over the requested window, using each full cycle's flux swing."""
    from .magnetic_catalog import CORES, MATERIALS
    core = next(c for c in CORES if c.name == design["core"])
    material = MATERIALS[design["material"]]
    fsw = (len(bounds) - 1) / (bounds[-1] - bounds[0])
    k, alpha, beta, extrapolated = material.coefficients(fsw, design["temperature_c"])
    flux = [design["inductance_h"] * i / (design["turns"] * core.ae * 1e-6) for i in current]
    watts = magnetics_design.igse_density(times, flux, bounds, k, alpha, beta, window=window) * core.ve * 1e-9
    return watts, fsw, extrapolated


def plecs_losses(spec):
    """Extract fixed entries and the measurements needed on each native waveform."""
    fixed = [item for item in spec.get("losses", []) if "shunt" not in item]
    variable = [{"name": item["name"], "probe": item["shunt"]["probe"], "ohm": item["shunt"]["ohm"],
                 "basis": item["basis"], "ref": item.get("ref"), "category": item["category"]}
               for item in spec.get("losses", []) if "shunt" in item]
    given = {x.get("ref") for x in fixed if x["category"] == "core"}
    variable += [{"name": f"{ref} 磁芯损耗", "ref": ref, "design": design, "category": "core"}
                 for ref, design in spec.get("magnetics", {}).items() if ref not in given]
    return fixed, variable
