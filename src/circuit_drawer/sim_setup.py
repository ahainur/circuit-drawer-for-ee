"""Netlist and simulation set-up without the editor dialogs.

Two jobs the editor does by hand, made callable for MCP clients:

- ``drawn_netlist``: the editor's "Edit → Update netlist from drawing". The
  drawn connections become the netlist; a net keeps the name its pins had,
  two nets joined on purpose take both names, new nets are N1, N2, ...
- ``update_simulation``: set the reference ground, device values, transient
  settings and probes in ``simulation``, optionally filling every device
  that has no values yet with the dialog's defaults.

Both return a new table and a report; neither changes coordinates.
"""

from __future__ import annotations

import copy
import math
import re

from .layout import Layout
from .profiles import get_profile

# Pins that carry a switch's current in the conducting direction, upper side
# first: a series pair upper.low == lower.high is one half-bridge leg.
_HIGH_LOW = {"nmos": ("d", "s"), "igbt": ("c", "e"), "pmos": ("s", "d")}
# Fraction of a period both switches of a leg stay off at each edge when a
# leg is filled with defaults (the body diodes carry the current meanwhile).
LEG_DEAD_FRACTION = 0.01


def _drawn_nets(layout: Layout, profile: str) -> dict[str, int]:
    from .validate import check
    if layout.extra.get("modules"):
        raise ValueError("带模块的表格请在编辑器里用“编辑 → 按图更新网表”，它会一并更新模块端口连接")
    report = check(layout, get_profile(profile))
    if not report.nets:
        errors = "; ".join(i.message for i in report.issues if i.level == "error")[:600]
        raise ValueError("图还不能识别连接，先修正校验错误" + (f"：{errors}" if errors else ""))
    return report.nets


def drawn_netlist(layout: Layout, profile: str = "ieee-single") -> tuple[dict[str, str], dict]:
    """The netlist the drawing shows, named like the editor names it, and what changed."""
    nets = _drawn_nets(layout, profile)
    old = dict(layout.netlist or {})
    names: dict[int, set[str]] = {}
    for ref, net in nets.items():
        if ref in old:
            names.setdefault(net, set()).add(old[ref])
    out, label, used, counter = {}, {}, set(), 1
    for ref, net in nets.items():
        if net not in label:
            name = "_".join(sorted(names[net])) if net in names else None
            while not name or name in used:
                if not name:
                    name, counter = f"N{counter}", counter + 1
                elif re.search(r"_\d+$", name):
                    name = re.sub(r"\d+$", lambda m: str(int(m.group()) + 1), name)
                else:
                    name = f"{name}_2"
            used.add(name)
            label[net] = name
        out[ref] = label[net]
    return out, _netlist_changes(old, out)


def _netlist_changes(old: dict[str, str], new: dict[str, str]) -> dict:
    def groups(table):
        result: dict[str, set[str]] = {}
        for ref, net in table.items():
            result.setdefault(net, set()).add(ref)
        return result
    before, after = groups(old), groups(new)
    merged = sorted(name for name in after if "_" in name and all(part in before for part in name.split("_"))
                    and name not in before)
    split = sorted(name for name, refs in before.items()
                   if len({new[r] for r in refs if r in new}) > 1)
    return {
        "nets": len(after),
        "unchanged": old == new,
        "added_pins": sorted(set(new) - set(old)),
        "removed_pins": sorted(set(old) - set(new)),
        "merged_nets": merged,
        "split_nets": split,
        "new_nets": sorted(name for name in after if name not in before and name not in merged),
    }


def default_component(kind: str) -> dict:
    """The simulation dialog's starting values for one device."""
    from . import spice
    cfg = {k: v for k, _, v in spice.FIELDS.get(kind, [])}
    if kind in spice.MODELS:
        cfg["model"] = spice.MODELS[kind]
    if kind == "vac":
        cfg["wave"] = {"kind": "sine", **{k: v for k, _, v in spice.SOURCE_WAVE_FIELDS["sine"]}}
    if kind == "transformer":
        cfg["polarity"] = "same"
    return cfg


def _number(text) -> float:
    from .spice import number
    return number(text, "value")


def _npc_legs(layout: Layout, nets: dict[str, str], ids: list[str]) -> list[list[str]]:
    """Three-level diode-clamped legs among ``ids``: four switches in series, S1 to S4, whose
    S1-S2 and S3-S4 joints both have a diode to one node (the neutral point).  Their switches
    that must never conduct together are S1 with S3 and S2 with S4 (S1 and S2 together put
    the leg at P), not the neighbours in the chain."""
    kinds = {e.id: e.kind for e in layout.elements}
    pins = {e.id: e.pins for e in layout.elements}
    ok = [i for i in ids if "g" not in pins[i]]
    below = {}
    for upper in ok:
        mid = nets.get(f"{upper}.{_HIGH_LOW[kinds[upper]][1]}")
        nxt = [low for low in ok if low != upper and mid is not None
               and nets.get(f"{low}.{_HIGH_LOW[kinds[low]][0]}") == mid]
        if len(nxt) == 1:
            below[upper] = nxt[0]
    tops = [x for x in below if x not in below.values()]
    diodes = [e for e in layout.elements if e.kind == "D"]

    def clamp(net):
        return {nets.get(f"{d.id}.{q}") for d in diodes for p, q in (("a", "b"), ("b", "a"))
                if nets.get(f"{d.id}.{p}") == net} - {None}

    legs = []
    for top in tops:
        chain = [top]
        while chain[-1] in below and len(chain) < 5:
            chain.append(below[chain[-1]])
        if len(chain) != 4:
            continue
        m1 = nets.get(f"{chain[0]}.{_HIGH_LOW[kinds[chain[0]]][1]}")
        m3 = nets.get(f"{chain[2]}.{_HIGH_LOW[kinds[chain[2]]][1]}")
        if clamp(m1) & clamp(m3):
            legs.append(chain)
    return legs


def _legs(layout: Layout, nets: dict[str, str], ids: list[str]) -> list[tuple[str, str]]:
    """(upper, lower) switch pairs in series among ``ids``, each switch used once; a three-level
    diode-clamped leg gives its pairs (S1, S3) and (S2, S4) (_npc_legs)."""
    kinds = {e.id: e.kind for e in layout.elements}
    pins = {e.id: e.pins for e in layout.elements}
    used, legs = set(), []
    for s1, s2, s3, s4 in _npc_legs(layout, nets, ids):
        legs += [(s1, s3), (s2, s4)]
        used.update((s1, s2, s3, s4))
    for upper in ids:
        hi, lo = _HIGH_LOW[kinds[upper]]
        mid = nets.get(f"{upper}.{lo}")
        for lower in ids:
            if lower == upper or lower in used or upper in used:
                continue
            l_hi, _ = _HIGH_LOW[kinds[lower]]
            if mid is not None and nets.get(f"{lower}.{l_hi}") == mid and "g" not in pins[upper] \
                    and "g" not in pins[lower]:
                legs.append((upper, lower))
                used.update((upper, lower))
    return legs


_TIMING_KEYS = ("frequency", "duty", "delay", "phase_shift", "rise", "fall")


def _timing(cfg) -> tuple[float, float, float] | None:
    """(period, start, on-time) of a fixed PWM gate, edges counted at 50 %; None when it is not one."""
    if not isinstance(cfg, dict) or "state" in cfg or "frequency" not in cfg or "duty" not in cfg:
        return None
    try:
        frequency, duty = _number(cfg["frequency"]), _number(cfg["duty"])
        delay, rise = _number(cfg.get("delay", "0")), _number(cfg.get("rise", "0"))
        shift = _number(cfg.get("phase_shift", "0"))
    except ValueError:
        return None
    if not frequency > 0 or not 0 <= duty <= 1:
        return None
    period = 1 / frequency
    return period, (delay + rise / 2 + shift * period / 360) % period, duty * period


def leg_overlap(a: dict, b: dict) -> float | None:
    """Seconds per period that both gates of a leg are on; None when they are not two fixed PWM gates
    at one frequency."""
    ta, tb = _timing(a), _timing(b)
    if ta is None or tb is None or not math.isclose(ta[0], tb[0], rel_tol=1e-9):
        return None
    period, sa, la = ta
    _, sb, lb = tb
    total = 0.0
    for k in (-1, 0, 1):
        lo, hi = max(sa, sb + k * period), min(sa + la, sb + lb + k * period)
        total += max(0.0, hi - lo)
    return total if total > 1e-12 * period else 0.0


def _dead_times(first: dict, second: dict) -> tuple[float, float] | None:
    """Gaps after ``first`` turns off and after ``second`` turns off, when the two never overlap."""
    t1, t2 = _timing(first), _timing(second)
    if t1 is None or t2 is None or leg_overlap(first, second) != 0:
        return None
    period, s1, l1 = t1
    _, s2, l2 = t2
    return (s2 - s1 - l1) % period, (s1 - s2 - l2) % period


def _follow(changed: dict, partner: dict, gaps: tuple[float, float]) -> dict:
    """The partner's frequency, duty and delay so that it fills the rest of the period with the same gaps."""
    period, start, on = _timing(changed)
    after, before = gaps
    rest = period - on - after - before
    if rest <= 0:
        raise ValueError("占空比太大，留下原来的两段死区后另一只管子没有导通时间")
    rise = _number(partner.get("rise", "0"))
    shift = _number(partner.get("phase_shift", "0")) * period / 360
    delay = (start + on + after - rise / 2 - shift) % period
    return {"frequency": changed["frequency"], "duty": f"{rest / period:.6g}", "delay": f"{delay:.6g}"}


def _switch_legs(layout: Layout) -> list[tuple[str, str]]:
    """Legs whose gates come from the simulation section (a closed loop's outputs drive the others)."""
    section = layout.extra.get("closed_loop")
    driven = set()
    for out in (section.get("outputs") or {}).values() if isinstance(section, dict) else ():
        if isinstance(out, dict):
            driven.update(sw for key in ("switches", "complement") for sw in out.get(key) or [] if isinstance(sw, str))
    return _legs(layout, layout.netlist or {},
                 [e.id for e in layout.elements if e.kind in _HIGH_LOW and e.id not in driven])


def _ns(seconds: float) -> str:
    return f"{seconds * 1e9:.4g} ns" if seconds < 1e-6 else f"{seconds * 1e6:.4g} µs"


def check_legs(layout: Layout, components: dict) -> list[dict]:
    """One issue per leg whose two fixed PWM gates are on at the same time (a shoot-through)."""
    issues = []
    for upper, lower in _switch_legs(layout):
        both = leg_overlap(components.get(upper), components.get(lower))
        if both:
            issues.append({"target": f"{upper}/{lower}",
                           "message": f"{upper} 和 {lower} 在同一桥臂，每周期同时导通 {_ns(both)}，会直通短路；"
                                      f"改成互补并留死区，或只改其中一只让另一只跟随"})
    return issues


UNSIZED = "unsized"
# the design values a template or the dialog only guesses: inductors, capacitors, switching frequency
UNSIZED_FIELDS = {"L": "value", "C": "value", **{k: "frequency" for k in _HIGH_LOW}}
UNSIZED_TEXT = {"L": "电感", "C": "电容"}


def mark_unsized(table: dict, ids, origin: str, components: dict | None = None) -> None:
    """Record the guessed design values of ``ids`` (as they stand now, or as in ``components``) in the
    table's ``unsized`` section; a later run names those still unchanged (``unsized``)."""
    kinds = {e["id"]: e["kind"] for e in table.get("elements", [])}
    comps = components if components is not None else (table.get("simulation") or {}).get("components") or {}
    rec = table.setdefault(UNSIZED, {}).setdefault("components", {})
    for eid in ids:
        field = UNSIZED_FIELDS.get(kinds.get(eid))
        if field and field in comps.get(eid, {}):
            rec[eid] = {"field": field, "value": comps[eid][field], "origin": origin}


def unsized(table: dict) -> dict | None:
    """{"components": [...], "note"}: guessed design values that are still in the circuit, or None."""
    rec = (table.get(UNSIZED) or {}).get("components") or {}
    kinds = {e["id"]: e["kind"] for e in table.get("elements", [])}
    comps = (table.get("simulation") or {}).get("components") or {}
    left = []
    for eid, item in rec.items():
        if not isinstance(item, dict) or eid not in kinds:
            continue
        if comps.get(eid, {}).get(item.get("field")) == item.get("value"):
            what = UNSIZED_TEXT.get(kinds[eid], "开关频率")
            left.append({"element": eid, "field": item["field"], "value": item["value"], "origin": item.get("origin"),
                         "text": f"{eid} {what} {item['value']}（{item.get('origin')}）"})
    if not left:
        return None
    return {"components": left,
            "note": "这些元件值和" + "、".join(sorted({x["origin"] for x in left})) + "相同，没有改过："
                    + "；".join(x["text"] for x in left)
                    + "。默认值只为让电路能跑，不是按题目估算的设计值：用 size_components 按指标估算后 set_simulation "
                      "改成设计值；若按题目算出来恰好是这个值，可以不管"}


def fill_defaults(layout: Layout, sim: dict) -> list[str]:
    """Give devices without values the dialog defaults; report each choice.

    A newly filled pair of switches in series (a half-bridge leg) gets
    complementary drive with a short dead time instead of two identical
    gates that would short the leg.
    """
    from . import spice
    notes = []
    components = sim.setdefault("components", {})
    missing = [e for e in layout.elements if e.kind in spice.FIELDS and e.id not in components]
    for e in missing:
        components[e.id] = default_component(e.kind)
        notes.append(f"{e.id}：按默认值填入（{e.kind}）")
    fresh = [e.id for e in missing if e.kind in _HIGH_LOW]
    for upper, lower in _legs(layout, layout.netlist or {}, fresh):
        up, low = components[upper], components[lower]
        frequency = _number(up["frequency"])
        duty = _number(up["duty"])
        low["frequency"] = up["frequency"]
        dead = LEG_DEAD_FRACTION
        up["duty"] = f"{duty - dead:.6g}"
        low["duty"] = f"{1 - duty - dead:.6g}"
        low["delay"] = f"{(duty) / frequency:.6g}"
        notes.append(f"{upper}/{lower} 是同一桥臂：{lower} 与 {upper} 互补导通，"
                     f"两侧各留 {dead:.0%} 周期死区")
    stale = sorted(k for k in components if k not in {e.id for e in layout.elements})
    for key in stale:
        del components[key]
        notes.append(f"{key}：图中已没有这个器件，删去它的参数")
    if "ground" not in sim:
        ground = next((f"{e.id}.a" for e in layout.elements if e.kind in ("V", "vac")), None)
        if ground:
            sim["ground"] = ground
            notes.append(f"参考地设为 {ground}（第一个电源的 a 端）")
    if "transient" not in sim:
        periods = [1 / _number(components[e.id]["frequency"]) for e in layout.elements
                   if e.kind in _HIGH_LOW and "frequency" in components.get(e.id, {})]
        sim["transient"] = {k: v for k, _, v in spice.TRANSIENT_FIELDS[:3]}
        if periods:
            step = min(periods) / 100
            sim["transient"].update(step=f"{step:.3g}", max_step=f"{step:.3g}")
        notes.append("仿真时间按默认值填入：" + ", ".join(f"{k}={v}" for k, v in sim["transient"].items()))
    if not sim.get("probes"):
        sim["probes"] = _default_probes(layout, sim.get("ground"))
        notes.append("测量通道按默认选：" + ", ".join(p["name"] for p in sim["probes"]))
    sim.setdefault("version", 1)
    return notes


def _default_probes(layout: Layout, ground: str | None) -> list[dict]:
    from .spice import MAX_PROBES
    nets = layout.netlist or {}
    ground_net = nets.get(ground) if ground else None
    probes, used = [], set()

    def add(probe):
        name = probe["name"]
        while name.lower() in used:
            name += "_"
        used.add(name.lower())
        probes.append({**probe, "name": name})

    for e in layout.elements:
        if e.kind == "R":
            a, b = (f"{e.id}.{p}" for p in ("a", "b"))
            positive, negative = (b, a) if nets.get(a) == ground_net else (a, b)
            add({"name": _probe_name("v", e.id), "kind": "voltage", "positive": positive, "negative": negative})
    for e in layout.elements:
        if e.kind in ("L", "V", "vac"):
            add({"name": _probe_name("i", e.id), "kind": "current", "element": e.id})
    return probes[:MAX_PROBES]


def _probe_name(prefix: str, element: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_]", "_", f"{prefix}_{element}")
    return name if name[0].isalpha() else "p" + name


def _merge(target: dict, changes: dict, label: str, notes: list[str]) -> None:
    for key, value in changes.items():
        if value is None:
            if key in target:
                del target[key]
                notes.append(f"{label}.{key}：删去")
        elif isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge(target[key], value, f"{label}.{key}", notes)
        else:
            before = target.get(key)
            target[key] = copy.deepcopy(value)
            if before != value:
                notes.append(f"{label}.{key}：{_short(before)} → {_short(value)}")


def _short(value) -> str:
    text = "（无）" if value is None else str(value)
    return text if len(text) <= 60 else text[:57] + "…"


def update_simulation(table: dict, *, ground: str | None = None, components: dict | None = None,
                      transient: dict | None = None, probes: list | None = None,
                      fill: bool = False) -> tuple[dict, list[str]]:
    """A copy of ``table`` with its simulation section changed, and one line per change.

    ``fill`` first gives every device without values the defaults; then
    ``components`` and ``transient`` merge field by field (a null value deletes
    that field, a null device deletes all its values) and ``probes`` replaces
    the whole list.
    """
    for name, value, kind in (("components", components, dict), ("transient", transient, dict),
                              ("probes", probes, list)):
        if value is not None and not isinstance(value, kind):
            raise ValueError(f"{name} 必须是 {'对象' if kind is dict else '列表'}")
    if ground is not None and not isinstance(ground, str):
        raise ValueError("ground 必须是引脚名，如 \"Vin.a\"")
    result = copy.deepcopy(table)
    layout = Layout.from_dict(result)
    if fill and (not layout.netlist or set(layout.netlist) != {f"{e.id}.{p}" for e in layout.elements for p in e.pins}):
        raise ValueError("网表不完整，先调用 update_netlist 按图更新网表，再填默认仿真参数")
    sim = result.get("simulation")
    sim = copy.deepcopy(sim) if isinstance(sim, dict) else {"version": 1}
    notes: list[str] = []
    ids = {e.id for e in layout.elements}
    # how each device was driven before this call, defaults included (a switch filled now had no values)
    drives = copy.deepcopy(sim.get("components") or {})
    filled = []
    if fill:
        # defaults first, so the values given in this same call win
        filled = [e.id for e in layout.elements if e.id not in (sim.get("components") or {})]
        notes.extend(fill_defaults(layout, sim))
        # the defaults as filled, field by field, before this call's own values are merged
        mark_unsized(result, filled, "对话框默认值", components=sim.get("components"))
        given = {eid: set(cfg) for eid, cfg in (components or {}).items() if isinstance(cfg, dict)}
        rec = (result.get(UNSIZED) or {}).get("components") or {}
        for eid in filled:
            if eid in rec and rec[eid]["field"] in given.get(eid, ()):
                del rec[eid]          # set explicitly in this call: a design value, not a default
    before = copy.deepcopy(sim.get("components", {}))
    if components:
        unknown = sorted(k for k in components if k not in ids)
        if unknown:
            raise ValueError(f"图中没有这些器件：{', '.join(unknown)}")
        target = sim.setdefault("components", {})
        for key, cfg in components.items():
            if cfg is None:
                if target.pop(key, None) is not None:
                    notes.append(f"{key}：删去全部参数")
            elif not isinstance(cfg, dict):
                raise ValueError(f"components.{key} 必须是对象，如 {{\"value\": \"47u\"}}")
            else:
                target.setdefault(key, {})
                _merge(target[key], cfg, key, notes)
    if components:
        _follow_legs(layout, before, sim.setdefault("components", {}), notes)
    _follow_drives(layout, drives, sim.get("components") or {}, components or {}, notes)
    if transient:
        _merge(sim.setdefault("transient", {}), transient, "transient", notes)
    if probes is not None:
        sim["probes"] = copy.deepcopy(probes)
        notes.append("测量通道：" + ", ".join(str(p.get("name")) if isinstance(p, dict) else "?" for p in probes))
    if ground is not None:
        if ground not in {f"{e.id}.{p}" for e in layout.elements for p in e.pins}:
            raise ValueError(f"参考地 {ground} 不是图中的引脚（写成 器件.引脚，如 Vin.a）")
        if sim.get("ground") != ground:
            notes.append(f"参考地：{sim.get('ground')} → {ground}")
        sim["ground"] = ground
    overlaps = check_legs(layout, sim.get("components", {}))
    if overlaps:
        raise ValueError("；".join(i["message"] for i in overlaps))
    result["simulation"] = sim
    return result, notes


def _follow_drives(layout: Layout, before: dict, after: dict, given: dict, notes: list[str]) -> None:
    """Keep drive-specific edge times, dropping an inherited state-only transition when returning to PWM."""
    from . import spice
    for e in layout.elements:
        if e.kind not in spice.PWM_SWITCHES:
            continue
        own = given.get(e.id)
        fields_given = set(own) if isinstance(own, dict) else set()
        cfg = after.get(e.id)
        if (isinstance(cfg, dict) and spice.stated(before.get(e.id)) and not spice.stated(cfg)
                and "transition" not in fields_given and cfg.pop("transition", None) is not None):
            # This law belongs to a held / scheduled switch. Keep an explicitly supplied one so
            # normal field validation still reports that it cannot be used with PWM.
            notes.append(f"{e.id}：改回 PWM，去掉只用于常通、常断或按时刻通断的 transition")
        changed = spice.edges_for_drive(before.get(e.id), cfg, fields_given)
        if not changed:
            continue
        fields = "/".join(changed)
        if spice.stated(after[e.id]):
            notes.append(f"{e.id}：改为常通、常断或按时刻通断，去掉原来给 PWM 用的 {fields}，默认边沿 "
                         f"{spice.STATE_EDGE * 1e6:g} µs。默认电导连续过渡，两端斜率为零。"
                         f"可用 {fields} 指定沿宽，或用 transition=instant 在沿中点瞬时切换")
        else:
            notes.append(f"{e.id}：改回 PWM，{fields} 按 PWM 默认 "
                         + "、".join(f"{k}={after[e.id][k]}" for k in changed) + " 填入")


def _follow_legs(layout: Layout, before: dict, after: dict, notes: list[str]) -> None:
    """When only one gate of a complementary leg changed, move the other so both dead times stay."""
    for upper, lower in _switch_legs(layout):
        moved = [sw for sw in (upper, lower) if _timing(before.get(sw)) != _timing(after.get(sw))]
        if len(moved) != 1:
            continue
        changed = moved[0]
        partner = lower if changed == upper else upper
        gaps = _dead_times(before.get(changed), before.get(partner))
        if gaps is None or _timing(after.get(changed)) is None:
            continue
        try:
            values = _follow(after[changed], after[partner], gaps)
        except ValueError as exc:
            raise ValueError(f"{changed}/{partner}：{exc}（两段死区 {_ns(gaps[0])}、{_ns(gaps[1])}）") from None
        after[partner].update(values)
        notes.append(f"{partner} 跟随 {changed} 互补：duty {values['duty']}，delay {values['delay']}；"
                     f"两段死区保持 {_ns(gaps[0])}、{_ns(gaps[1])}")
