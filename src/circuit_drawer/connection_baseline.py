"""An owner-confirmed record of what is connected to what, kept apart from every drawing.

A coordinate table is the source of truth of one drawing, and every check it passes is a check
against itself: redraw the figure from scratch, or regenerate its netlist, and a load moved to
another output still validates.  Owner's roadmap item 2.1 (2026-12-13) therefore keeps the
agreed wiring where no drawing tool writes:

*  ``connection-baseline/<design>.json`` beside the drawings holds, for every confirmed version,
   the devices, the module instances, their pins, the polarity and the net grouping, with the
   owner's own words.  Saving, redrawing, exporting and ``update_netlist`` never touch it;
*  a drawing is compared with the newest version of its design, and what differs is listed
   device by device: which end left which net for which;
*  a wiring change becomes the baseline only when the owner confirms the listed differences.
   That appends a version; the older ones stay in the file;
*  a drawing with no baseline is reported as 未核对, never as checked.

A device is identified by its element id (``M1/Q1`` inside a module instance), so a redraw has to
keep the ids.  Polarity is carried by the pin names (``layout.PIN_NAMES``: a diode's ``a`` is its
anode, a source's ``b`` its plus, a winding's dotted end comes first), so a reversed part shows as
its two ends exchanging nets.  What the pins do not say is recorded as ``polarity``: a
transformer's dots, a diode or source drawn against its pins (``invert``), a switch without its
antiparallel diode.  For R, L and C a reversal is a note only when neither record fixes a reference
direction through ground, a voltage or current measurement, or a nonzero initial state.  The record holds no component values and no coordinates.

The server cannot see whether a person really answered (as in design_flow): ``owner_words`` is
what the caller reports the owner said, and the file keeps it so the owner can tell a
confirmation that never happened.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

FOLDER = "connection-baseline"
KIND = "connection-baseline"
FORMAT = 1
# Two-terminal parts without polarity: drawn the other way round they are the same circuit.
UNPOLARISED = {"R", "L", "C"}
# A status answer lists this many differences; connection_baseline(action="check") lists all.
MAX_LISTED = 12
# Pins named when a message describes a net; a longer net ends with its size.
NET_SHOWN = 4
# An unbound drawing sharing at least this fraction of a baseline's devices gets a pointer to it
# (never a verdict): below a half the two are more likely different circuits with common names.
HINT_SHARE = 0.5
OWNER_WORDS_MAX = 600
# Pairing the nets of a drawing with those of the baseline (_pairing): a pin of a part with
# polarity weighs 2, a pin of an R, L, C or of a display terminal 1.
POLARISED_PIN = 2
LIGHT = UNPOLARISED | {"port"}
# Bounds on the improvement of that pairing.  A drawing that differs from its baseline in a few
# wires has a handful of doubtful nets and settles in as many moves; one that differs everywhere
# is reported as it stands after these many.
PAIRING_NETS = 40
PAIRING_MOVES = 200

UNCHECKED, SAME, DIFFERENT, UNDECIDED = "未核对", "一致", "不一致", "无法核对"
NO_BASELINE = ("这张图没有用户确认过的接线基准：只做了画法校验，接线没有和确认过的设计比对。"
               "用户确认接线后用 connection_baseline 保存基准")

_LOCK = threading.RLock()
_NAME = re.compile(r'[^\\/:*?"<>|\x00-\x1f]{1,80}\Z')
# Net names the program numbers by itself (update_netlist, electrical.reconcile) say nothing to a reader.
_NUMBERED = re.compile(r"[Nn]\d+\Z")


class BaselineError(ValueError):
    """A baseline file that cannot be trusted, or a request the baseline refuses."""


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _owner(pin: str) -> str:
    return pin.rsplit(".", 1)[0]


def _end(pin: str) -> str:
    return pin.rsplit(".", 1)[1]


# ---------------------------------------------------------------- the record of one drawing
def describe(table: dict, profile: str) -> dict:
    """The connections of a circuit table as a record: devices, module instances and nets.

    Connectivity is the drawing's real one (wires, net labels and the private sheets of module
    instances), not its ``netlist`` section.  Raises ValueError when it cannot be resolved."""
    from .figure_candidates import _nets
    from .layout import Layout, SWITCHES, TWO_TERMINAL
    if not isinstance(table, dict) or table.get("kind") == "control":
        raise ValueError("接线基准只用于电路图")
    nets, report, assembly = _nets(table, profile)
    modules = table.get("modules") if isinstance(table.get("modules"), dict) else {}
    if assembly is None and modules.get("instances"):
        # the module sheets were not put together, so the devices inside them are not known
        reason = next((issue.message for issue in report.issues if issue.level == "error"), "模块没有装配成功")
        raise ValueError(reason)
    source = assembly.sheets if assembly else Layout.from_dict(table)
    simulated = (table.get("simulation") or {}).get("components") or {}
    devices, arrowed = {}, []
    for el in source.elements:
        item = {"kind": el.kind, "pins": sorted(el.pins)}
        if el.kind in UNPOLARISED and len(el.pins) == 2 and el.opts.get("current"):
            arrowed.append(el.id)       # its current arrow is drawn from its first pin to its second
        if isinstance(el.label, str) and el.label.strip():
            item["label"] = el.label.strip()
        polarity = {}
        if el.kind == "transformer":
            # which ends carry the dots, besides the pin order of each winding
            polarity["dots"] = el.opts.get("dots", "same")
            cfg = simulated.get(el.id)
            if isinstance(cfg, dict) and cfg.get("polarity") in ("same", "opposite"):
                polarity["simulation"] = cfg["polarity"]
        elif el.kind in TWO_TERMINAL - UNPOLARISED and el.opts.get("invert"):
            polarity["drawn"] = "reversed"      # the symbol points against its pins: the figure reads reversed
        elif el.kind in SWITCHES and el.opts.get("diode") is False:
            polarity["diode"] = False           # no antiparallel diode: conducts one way only
        if polarity:
            item["polarity"] = polarity
        devices[el.id] = item
    known = {f"{device}.{pin}" for device, item in devices.items() for pin in item["pins"]}
    groups = sorted({tuple(sorted(known & {pin, *peers})) for pin, peers in nets.items() if pin in known})
    instances = {i["id"]: i.get("definition") for i in modules.get("instances", [])
                 if isinstance(i, dict) and isinstance(i.get("id"), str)}
    names = _net_names(table, groups)
    # An otherwise interchangeable passive end can be the fixed reference for a measurement.
    # Keep only pin names, never measured values or geometry. Old records remain readable.
    sim = table.get("simulation") or {}
    refs = [sim.get("ground")]
    for probe in sim.get("probes") or []:
        if isinstance(probe, dict):
            refs.extend((probe.get("positive"), probe.get("negative")))
    # A current probe reads its element from a to b, and an initial value is given in that direction:
    # turning such a part round changes the sign of a reading (or of a controller's feedback) and of
    # the stored charge, so both its ends are references too.
    directed = {probe.get("element") for probe in sim.get("probes") or []
                if isinstance(probe, dict) and probe.get("kind") == "current"}
    directed |= {name for name, cfg in (sim.get("components") or {}).items()
                 if isinstance(cfg, dict) and _nonzero(cfg.get("initial"))}
    for name in directed:
        if isinstance(name, str) and name in devices and len(devices[name]["pins"]) == 2:
            refs.extend(f"{name}.{pin}" for pin in devices[name]["pins"])
    for ref in sorted({ref for ref in refs if isinstance(ref, str) and ref in known}):
        device = devices[_owner(ref)]
        if device["kind"] in UNPOLARISED:
            device.setdefault("reference_pins", []).append(_end(ref))
    # The figure can state a current direction that follows the pin order of an R, L or C as well:
    # the part's own current arrow, and the arrows of a mode loop that takes its sense from the part.
    # Turned round, the part leaves the circuit as it was and reverses what the figure says.  Only
    # that it is so is kept (no arrow text, no mode name); records without it remain readable.
    for name in arrowed:
        devices[name].setdefault("current_sense", {})["arrow"] = True
    group_of = {pin: number for number, group in enumerate(groups) for pin in group}
    for name, loops in _loop_senses(table.get("modes"), source, devices, group_of).items():
        devices[name].setdefault("current_sense", {})["loops"] = loops
    return {"devices": dict(sorted(devices.items())), "instances": dict(sorted(instances.items())),
            "nets": [{"pins": list(group), **({"name": name} if name else {})}
                     for group, name in zip(groups, names)]}


def _loop_senses(modes, source, devices, group_of) -> dict:
    """{device: [[mode number, loop number], ...]} for the R, L and C that give a mode loop its sense.

    A loop is read in the order written.  Only when it closes either way round (all its branches
    between the same two nets) does that order not fix the sense, and the mode solver then takes the
    first branch from its first pin to its second: the solver itself says which part that is
    (``modes.loop_sense_giver``), so names are read and nets are followed as it does.  Arrows placed
    by hand (``arrows``) do not follow the loop, so such a mode states nothing through it.
    ``modes`` are the table's own; ``source`` is the sheet they are solved on (module sheets put together)."""
    from .modes import Mode, loop_sense_giver
    senses = {}
    for m, raw in enumerate(modes if isinstance(modes, list) else [], 1):
        try:
            mode = Mode.from_dict(raw)
        except (ValueError, TypeError, KeyError, AttributeError):
            continue                    # the mode check reports a mode it cannot read
        if mode.arrows is not None:
            continue
        for n, loop in enumerate(mode.loops, 1):
            first = loop_sense_giver(source, loop, lambda element, pin: group_of[f"{element}.{pin}"])
            item = devices.get(first)
            if item and item["kind"] in UNPOLARISED and len(item["pins"]) == 2:
                senses.setdefault(first, []).append([m, n])
    return senses


def _sense_text(device, base, now) -> str:
    """What the figure says about the current through an R, L or C drawn the other way round."""
    sense = now["devices"][device].get("current_sense")
    if not sense:       # only the confirmed drawing stated a direction through it
        return "基准里这只器件的端点顺序定着图上的电流方向（它带电流箭头，或给模态回路定方向），请核对"
    shown = ["它带的电流箭头"] if sense.get("arrow") else []
    if sense.get("loops"):      # the loop's sense; whether arrows are drawn along it is the mode figure's matter
        shown.append("、".join(f"第 {m} 个模态第 {n} 条回路" for m, n in sense["loops"]) + "的参考方向")
    return "图上" + "和".join(shown) + "跟着反向了"


def _turned_text(device, base, now) -> tuple:
    """(what to check, measured, shown) for an R, L or C with a direction, turned round."""
    measured = any(record["devices"][device].get("reference_pins") for record in (base, now))
    shown = any(record["devices"][device].get("current_sense") for record in (base, now))
    return ("；".join(["请核对接地端、测量方向或非零初值的参考方向"] * measured
                      + [_sense_text(device, base, now)] * shown), measured, shown)


def _rival(device, ends, new_nets, home, pins):
    """(part, pin, pin) when the two nets ``device`` exchanged its ends between read as well with
    exactly one other part turned round instead, else None.

    Looked at in the current drawing only: there the two nets hold nothing but these two parts
    (of the pins both records have).  The baseline may have had more on them."""
    (p, ip, jp), (q, iq, jq) = ends
    # as paired, only the two ends of ``device`` are away from home on these two nets ...
    if ({pin for pin in new_nets[jp] & pins if home[pin] != iq}
            | {pin for pin in new_nets[jq] & pins if home[pin] != ip}) != {p, q}:
        return None
    # ... and had the two nets taken each other's partner, these would be
    away = ({pin for pin in new_nets[jp] & pins if home[pin] != ip}
            | {pin for pin in new_nets[jq] & pins if home[pin] != iq})
    if len(away) != 2 or len(owners := {_owner(pin) for pin in away}) != 1 or device in owners:
        return None
    r, t = sorted(away)
    if {home[r], home[t]} != {ip, iq}:
        return None
    return owners.pop(), r, t


def _nonzero(value) -> bool:
    """An initial value that is given and is not zero (unreadable text counts as given)."""
    if value is None or isinstance(value, bool) or value == "":
        return False
    # Share the solver's engineering notation: "0u" and "0" both generate IC=0.
    from .spice import SpiceError, number
    try:
        return number(value, "initial") != 0
    except SpiceError:
        return True


def _net_names(table, groups):
    """A display name per net where the drawing gives exactly one and no other net shares it."""
    declared = table.get("netlist") if isinstance(table.get("netlist"), dict) else {}
    stable = {}
    section = table.get("electrical")
    if isinstance(section, dict) and isinstance(section.get("nodes"), list):
        for node in section["nodes"]:
            if isinstance(node, dict) and isinstance(node.get("pins"), list):
                for pin in node["pins"]:
                    stable[pin] = node.get("name") or node.get("id")
    names = []
    for group in groups:
        found = ({declared[p] for p in group if isinstance(declared.get(p), str)}
                 or {stable[p] for p in group if isinstance(stable.get(p), str)})
        name = next(iter(found)) if len(found) == 1 else None
        names.append(None if name and _NUMBERED.match(name) else name)
    count = Counter(name for name in names if name)
    return [name if name and count[name] == 1 else None for name in names]


def _parts(record) -> set:
    """What makes two records the same design: every device and its kind (display terminals aside)."""
    return {(device, item["kind"]) for device, item in record["devices"].items() if item["kind"] != "port"}


# ---------------------------------------------------------------- comparison
def _net_text(pins, name=None) -> str:
    pins = sorted(pins)
    shown = "、".join(pins[:NET_SHOWN]) + (f" 等 {len(pins)} 个端点" if len(pins) > NET_SHOWN else "")
    return f"{name}（{shown}）" if name and pins else name or shown


def _title(device, item) -> str:
    return f"{device}（{item['label']}）" if item.get("label") else device


POLARITY_TEXT = {("dots", "same"): "同名端在同侧", ("dots", "opposite"): "同名端在异侧", ("dots", False): "不画同名端",
                 ("simulation", "same"): "仿真按同侧", ("simulation", "opposite"): "仿真按异侧",
                 ("drawn", "reversed"): "符号反着画（invert）", ("diode", False): "不带反并联二极管"}


def _polarity_text(polarity) -> str:
    if not polarity:
        return "按引脚顺序，没有另外的设置"
    return "、".join(POLARITY_TEXT.get((key, value), f"{key}={value}") for key, value in sorted(polarity.items()))


def compare(base: dict, now: dict) -> dict:
    """What the connections of a drawing (``now``) differ in from a confirmed record (``base``).

    ``differences`` change the circuit, or what the figure says about it, and need the owner's
    confirmation.  ``notes`` do not: a reversed R, L or C without a reference direction, a renamed
    label, a display terminal added or removed."""
    differences, notes = [], []
    old, new = base["devices"], now["devices"]
    old_instances, new_instances = base.get("instances", {}), now.get("instances", {})
    gone, fresh = [], []
    for name in sorted(old_instances.keys() | new_instances.keys()):
        if name not in new_instances:
            gone.append(name)
            inside = sum(device.startswith(name + "/") for device in old)
            differences.append({"kind": "instance-missing", "instance": name,
                                "message": f"模块实例 {name}（{old_instances[name]}，含 {inside} 个器件）在这张图里没有了"})
        elif name not in old_instances:
            fresh.append(name)
            inside = sum(device.startswith(name + "/") for device in new)
            differences.append({"kind": "instance-added", "instance": name,
                                "message": f"这张图多了模块实例 {name}（{new_instances[name]}，含 {inside} 个器件），基准里没有"})
        elif old_instances[name] != new_instances[name]:
            differences.append({"kind": "instance-changed", "instance": name,
                                "message": f"模块实例 {name} 由 {old_instances[name]} 换成了 {new_instances[name]}"})

    def within(device, names):
        return any(device.startswith(name + "/") for name in names)

    for device in sorted(old.keys() - new.keys()):
        if not within(device, gone):
            item = {"kind": "missing", "device": device,
                    "message": f"基准里的 {_title(device, old[device])} 在这张图里没有了"}
            (notes if old[device]["kind"] == "port" else differences).append(item)
    for device in sorted(new.keys() - old.keys()):
        if not within(device, fresh):
            item = {"kind": "added", "device": device,
                    "message": f"这张图多了 {_title(device, new[device])}，基准里没有"}
            (notes if new[device]["kind"] == "port" else differences).append(item)
    shared = sorted(old.keys() & new.keys())
    for device in shared:
        a, b = old[device], new[device]
        if a["kind"] != b["kind"]:
            differences.append({"kind": "kind-changed", "device": device,
                                "message": f"{device} 的器件类型由 {a['kind']} 变成了 {b['kind']}"})
        if a["pins"] != b["pins"]:
            lost, extra = sorted(set(a["pins"]) - set(b["pins"])), sorted(set(b["pins"]) - set(a["pins"]))
            text = "，".join(part for part in ("少了 " + "、".join(lost) if lost else "",
                                              "多了 " + "、".join(extra) if extra else "") if part)
            differences.append({"kind": "pins-changed", "device": device, "message": f"{device} 的引脚变了：{text}"})
        if a.get("polarity") != b.get("polarity"):
            differences.append({"kind": "polarity-changed", "device": device,
                                "message": f"{device} 的极性设置变了：原来{_polarity_text(a.get('polarity'))}，"
                                           f"现在{_polarity_text(b.get('polarity'))}"})
    _labels(old, new, shared, differences, notes)
    pins = {f"{device}.{pin}" for device in shared for pin in set(old[device]["pins"]) & set(new[device]["pins"])}
    _wiring(base, now, pins, {device: old[device]["kind"] if old[device]["kind"] == new[device]["kind"] else None
                              for device in shared}, differences, notes)
    return {"differences": differences, "notes": notes}


def _labels(old, new, shared, differences, notes):
    """A label that moved to another device reads as the two devices changing places."""
    holders = {}
    for device, item in old.items():
        if item.get("label"):
            holders.setdefault(item["label"], []).append(device)
    done = set()
    for device in shared:
        was, now = old[device].get("label"), new[device].get("label")
        if was == now or device in done:
            continue
        others = [other for other in holders.get(now, []) if other != device] if now else []
        if not others:
            notes.append({"kind": "label", "device": device,
                          "message": f"{device} 的标注由 {was or '无'} 改成了 {now or '无'}"})
            continue
        other = next((o for o in others if o in new and o not in done and new[o].get("label") == was), None)
        if other is not None:
            done.update((device, other))
            differences.append({"kind": "labels-exchanged", "devices": [device, other],
                                "message": f"{device} 和 {other} 的标注对调了：{device} 现在标成 {now}，"
                                           f"{other} 现在标成 {was}。图上读起来是这两个器件换了位置"})
        else:
            differences.append({"kind": "label-taken", "device": device,
                                "message": f"{device} 现在标成 {now}，这是基准里 {others[0]} 的标注"})


def _pairing(old_nets, new_nets, home, here, pins, kinds, fixed) -> dict:
    """Current net -> baseline net, so that as few devices as possible come out rewired.

    Which net is which is not always given: after two inductors change places, the short net
    between one of them and its capacitor can be read as "the inductor left" or as "the
    capacitor left".  The pairing starts from the most pins in common and is then improved
    while exchanging the partners of two nets, or taking a free baseline net, blames fewer
    devices.  Between readings that blame as many, the one that moves fewer pins of parts with
    polarity wins: it turns the resistor round and leaves the source and the diode in place."""
    weight = {pin: 1 if kinds.get(_owner(pin)) in LIGHT else POLARISED_PIN for pin in pins}
    # A fixed measurement end outweighs all unanchored pins together.
    weight.update({pin: POLARISED_PIN * len(pins) + 1 for pin in fixed})
    common = Counter()
    for pin in sorted(pins):
        common[home[pin], here[pin]] += weight[pin]
    paired, taken = {}, {}
    for i, j in sorted(common, key=lambda ij: (-common[ij], ij)):
        if j not in paired and i not in taken:
            paired[j], taken[i] = i, j
    members = [sorted(net & pins) for net in new_nets]
    foreign = Counter(_owner(pin) for pin in pins if paired.get(here[pin]) != home[pin])

    def cost(changes):
        """(devices, weighted pins) blamed more (+) or less (-) once ``changes`` (net -> partner) apply."""
        devices, weighed = Counter(), 0
        for j, partner in changes.items():
            for pin in members[j]:
                was, will = paired.get(j) != home[pin], partner != home[pin]
                if was != will:
                    devices[_owner(pin)] += 1 if will else -1
                    weighed += weight[pin] if will else -weight[pin]
        return (sum((foreign[d] + change > 0) - (foreign[d] > 0) for d, change in devices.items()), weighed), devices

    for _ in range(PAIRING_MOVES):
        doubtful = sorted({here[pin] for pin in pins if paired.get(here[pin]) != home[pin]}
                          | {taken[home[pin]] for pin in pins
                             if paired.get(here[pin]) != home[pin] and home[pin] in taken})[:PAIRING_NETS]
        moves = [{a: paired.get(b), b: paired.get(a)} for n, a in enumerate(doubtful) for b in doubtful[n + 1:]]
        moves += [{j: i} for j in doubtful for i in sorted({home[pin] for pin in members[j]}) if i not in taken]
        best = min(((cost(move), n) for n, move in enumerate(moves)), default=None, key=lambda item: (item[0][0], item[1]))
        if best is None or best[0][0] >= (0, 0):
            break
        (_, devices), n = best
        for j in moves[n]:
            taken.pop(paired.pop(j, None), None)
        for j, partner in moves[n].items():
            if partner is not None:
                paired[j], taken[partner] = partner, j
        foreign.update(devices)
    return paired


def _wiring(base, now, pins, kinds, differences, notes):
    """Compare the two net groupings over the pins both records have.

    Every current net is paired with a baseline net (``_pairing``); a pin whose net is paired
    with another baseline net than its own has been rewired.  One stray wire joining two nets,
    or one missing wire, is reported once, not once per pin on those nets."""
    names, new_names, old_nets, new_nets = [], [], [], []
    for net in base["nets"]:
        if members := frozenset(net["pins"]) & pins:
            old_nets.append(members)
            names.append(net.get("name"))
    for net in now["nets"]:
        if members := frozenset(net["pins"]) & pins:
            new_nets.append(members)
            new_names.append(net.get("name"))
    home = {pin: i for i, net in enumerate(old_nets) for pin in net}
    here = {pin: j for j, net in enumerate(new_nets) for pin in net}
    pins = pins & home.keys() & here.keys()
    fixed = {pin for pin in pins if any(_end(pin) in record["devices"][_owner(pin)].get("reference_pins", [])
                                        or record["devices"][_owner(pin)].get("current_sense")
                                        for record in (base, now))}
    paired = _pairing(old_nets, new_nets, home, here, pins, kinds, fixed)
    found, said = [], []          # differences and notes of the wiring alone
    moved, joined, parted = {}, [], []
    for j, net in enumerate(new_nets):
        foreign = {}
        for pin in net & pins:
            if paired.get(j) != home[pin]:
                foreign.setdefault(home[pin], set()).add(pin)
        for i, group in sorted(foreign.items()):
            several = len({_owner(pin) for pin in group}) > 1
            if several and j in paired and group == old_nets[i]:
                joined.append((paired[j], i))
            elif several and j not in paired and group == net:
                parted.append((i, j))
            else:
                for pin in sorted(group):
                    moved.setdefault(_owner(pin), []).append((pin, i, j))
    carried = {(i, j) for device, ends in moved.items() if kinds.get(device) != "port" for _, i, j in ends}
    for device, ends in sorted(moved.items()):
        if kinds.get(device) == "port" and all((i, j) in carried for _, i, j in ends):
            continue        # a display terminal that went along with the device it sits on
        own = {pin for pin in pins if _owner(pin) == device}
        ends = sorted(ends)
        if len(ends) == 2:
            (p, ip, jp), (q, iq, jq) = ends
            if paired.get(jp) == iq and paired.get(jq) == ip:      # the two ends took each other's place
                def turned(part, x, y):         # (what turning this part round means, whether that is a difference)
                    if kinds.get(part) not in UNPOLARISED:
                        return f"它接反了（{_end(x)}、{_end(y)} 两端对调）", kinds.get(part) != "port"
                    if fixed.intersection((x, y)):
                        return _turned_text(part, base, now)[0], True
                    return "接法等效", False
                unclear = None
                if rival := _rival(device, ends, new_nets, home, pins):
                    # Two parts alone between the same two nets: one of them turned round, and the
                    # pin groups read either way.  The pairing chose the part whose turn matters
                    # least.  A name both drawings give a net says which net is which, hence which
                    # part turned; without one, either part may be the one, and when the turn of
                    # one of them is a difference (a polarity, a direction) that is said.
                    other, r, t = rival
                    def named(*partners):       # nets that carry the name of the baseline net they are read as
                        return sum(new_names[j] is not None and new_names[j] == names[i] for j, i in partners)
                    chosen, instead = named((jp, iq), (jq, ip)), named((jp, ip), (jq, iq))
                    if instead > chosen:
                        device, p, q = other, r, t
                    elif instead == chosen and kinds.get(other) != "port" and (
                            turned(device, p, q)[1] or turned(other, r, t)[1]):
                        unclear = other
                if unclear:
                    (mine, _), (theirs, _) = turned(device, p, q), turned(other, r, t)
                    found.append({"kind": "turned-unclear", "devices": [device, other],
                                  "message": f"{device} 和 {other} 中有一只两端对调了，只凭接线分不出是哪一只："
                                             "它们单独并接在当前图的一对网络之间，这两个网络没有两张图都认得的名字。"
                                             f"请对着图核对：若对调的是 {other}，{theirs}；若对调的是 {device}，{mine}"})
                elif kinds.get(device) in UNPOLARISED and not fixed.intersection((p, q)):
                    said.append({"kind": "ends-exchanged", "device": device,
                                  "message": f"{device} 两端对调画了（{_end(p)}、{_end(q)} 互换），接法等效；"
                                             "它带初值或被测量时，电流和电压的参考方向也随之相反"})
                else:
                    message, shown = f"{device} 接反了：{_end(p)}、{_end(q)} 两端对调", False
                    if kinds.get(device) in UNPOLARISED:
                        text, measured, shown = _turned_text(device, base, now)
                        message = f"{device} 的 {_end(p)}、{_end(q)} 两端对调，{text}" + (
                            "" if measured else "（接法本身等效）")
                    found.append({"kind": "reversed", "device": device, "pins": [p, q], "message": message,
                                  **({"figure_current_reversed": True} if shown else {})})
                continue
        texts, detail = [], []
        for pin, i, j in ends:
            was, at = old_nets[i] - own, new_nets[j] - own
            text = (f"{_end(pin)} 端原来" + (f"接 {_net_text(was, names[i])}" if was else "没有接别的端点")
                    + "，现在" + (f"接 {_net_text(at)}" if at else "没有接别的端点"))
            left = sorted(old_nets[paired[j]] - new_nets[j] - own) if j in paired else []
            if 0 < len(left) <= NET_SHOWN:
                text += f"（原来接在这里的是 {'、'.join(left)}）"
            texts.append(text)
            detail.append({"pin": pin, "was": sorted(was), "now": sorted(at)})
        found.append({"kind": "rewired", "device": device, "ends": detail,
                            "message": f"{device} 改接了：" + "；".join(texts)})
    for a, b in sorted(joined):
        found.append({"kind": "nets-joined", "nets": [sorted(old_nets[a]), sorted(old_nets[b])],
                            "message": "原来分开的两个网络现在连在了一起："
                                       f"{_net_text(old_nets[a], names[a])} 和 {_net_text(old_nets[b], names[b])}"})
    for i, j in sorted(parted):
        found.append({"kind": "net-parted", "nets": [sorted(new_nets[j]), sorted(old_nets[i] - new_nets[j])],
                            "message": f"原来相连的端点断开了：{_net_text(new_nets[j])} 不再和 "
                                       f"{_net_text(old_nets[i] - new_nets[j], names[i])} 相连"})
    if found and (pairs := _exchanges(old_nets, new_nets, here, pins, kinds)):
        # Of several pairs that fit, first the one the pairing blamed, then parts without polarity.
        blamed = sorted({item["device"] for item in found + said if "device" in item})
        pairs.sort(key=lambda pair: (pair != blamed, kinds[pair[0]] not in LIGHT, pair))
        if len(found) == 1 and not said and found[0]["kind"] in ("reversed", "rewired"):
            # One part says it in fewer words; the other reading is given with it.
            found[0]["same_as"] = pairs
            found[0]["message"] += "；" + _also(pairs)
        else:
            # Two parts changing places is the whole difference.  The pairing's reading of it,
            # often "the neighbours of the two were rewired", is dropped.
            found, said = [_exchanged(pairs, old_nets, new_nets, home, here, pins, names)], []
    differences += found
    notes += said


def _exchanges(old_nets, new_nets, here, pins, kinds) -> list:
    """Pairs of parts of one kind whose changing places is all that separates the two net groupings.

    A pairing of nets reads such an exchange as it likes: two filter resistors that changed places
    came out as "the two capacitors beside them were rewired".  Tried pair by pair: with the pins
    of the two renamed for each other, every net of the drawing is a net of the baseline."""
    old = set(old_nets)
    changed = {j for j, net in enumerate(new_nets) if net not in old}
    ends = {}
    for pin in pins:
        ends.setdefault(_owner(pin), set()).add(_end(pin))
    # Each of the two has an end on a net the baseline does not have.
    touched = sorted(device for device in {_owner(pin) for j in changed for pin in new_nets[j]} & ends.keys()
                     if kinds.get(device) not in (None, "port"))
    pairs = []
    for n, x in enumerate(touched):
        for y in touched[n + 1:]:
            if kinds[x] != kinds[y] or ends[x] != ends[y] or len(changed) > 2 * len(ends[x]):
                continue
            rename = {f"{a}.{end}": f"{b}.{end}" for a, b in ((x, y), (y, x)) for end in ends[x]}
            theirs = {here[pin] for pin in rename}
            if changed <= theirs and all(frozenset(rename.get(pin, pin) for pin in new_nets[j]) in old for j in theirs):
                pairs.append([x, y])
    return pairs


def _exchanged(pairs, old_nets, new_nets, home, here, pins, names) -> dict:
    (x, y), others = pairs[0], pairs[1:]
    texts, detail = [], []
    for device in (x, y):
        own = {pin for pin in pins if _owner(pin) == device}
        for pin in sorted(own):
            was, at = old_nets[home[pin]] - own, new_nets[here[pin]] - own
            if was != at:
                texts.append(f"{device} 的 {_end(pin)} 端原来" + (f"接 {_net_text(was, names[home[pin]])}" if was else "没有接别的端点")
                             + "，现在" + (f"接 {_net_text(at)}" if at else "没有接别的端点"))
                detail.append({"pin": pin, "was": sorted(was), "now": sorted(at)})
    message = f"{x} 和 {y} 换了位置：" + "；".join(texts)
    if others:
        message += "；" + _also(others)
    return {"kind": "exchanged", "devices": [x, y], "ends": detail, "message": message,
            **({"same_as": others} if others else {})}


def _also(pairs) -> str:
    return "说成 " + "，或 ".join(f"{x} 和 {y} 换了位置" for x, y in pairs) + "，是同一种接法"


# ---------------------------------------------------------------- the files
def design_name(name) -> str:
    name = str(name).strip()
    if not _NAME.match(name) or name[0] == "." or name[-1] in ". ":
        raise BaselineError('design 是基准的名字，也用作文件名：不超过 80 个字符，不以点开头或结尾，'
                            '不含 \\ / : * ? " < > |')
    return name


def _digest(previous: str, entry: dict) -> str:
    body = {key: value for key, value in entry.items() if key != "digest"}
    return hashlib.sha256(_json([previous, body]).encode("utf-8")).hexdigest()


def _file_problem(data, design) -> str | None:
    if not isinstance(data, dict) or data.get("kind") != KIND:
        return "不是接线基准文件"
    if data.get("format") != FORMAT:
        return f"的格式版本是 {data.get('format')!r}，这一版程序只认 {FORMAT}"
    if data.get("design") != design:
        return "里写的名字和文件名不一致"
    documents, versions = data.get("documents"), data.get("versions")
    if not isinstance(documents, list) or not all(isinstance(d, str) for d in documents):
        return "的 documents 不是文件名列表"
    if not isinstance(versions, list) or not versions:
        return "没有任何已确认的版本"
    previous = ""
    for number, entry in enumerate(versions, 1):
        record = entry.get("record") if isinstance(entry, dict) else None
        if (not isinstance(record, dict) or entry.get("version") != number
                or not isinstance(record.get("devices"), dict) or not isinstance(record.get("nets"), list)
                or not isinstance(record.get("instances"), dict)
                or not all(isinstance(d, dict) and isinstance(d.get("kind"), str) and isinstance(d.get("pins"), list)
                           for d in record["devices"].values())
                or not all(isinstance(n, dict) and isinstance(n.get("pins"), list) for n in record["nets"])):
            return f"的第 {number} 版内容不完整"
        if entry.get("digest") != _digest(previous, entry):
            return f"的第 {number} 版校验值对不上（确认之后被改动过或已损坏）"
        previous = entry["digest"]
    return None


class Store:
    """The baselines of the drawings in one folder: ``<folder>/connection-baseline/<design>.json``."""

    def __init__(self, folder):
        self.folder = Path(folder) / FOLDER

    def designs(self) -> list[str]:
        if not self.folder.is_dir():
            return []
        return sorted(p.stem for p in self.folder.iterdir() if p.suffix.lower() == ".json" and p.is_file())

    def path(self, design) -> Path:
        return self.folder / f"{design_name(design)}.json"

    def load(self, design) -> dict | None:
        path = self.path(design)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise BaselineError(f"接线基准文件 {path.name} 读不出来：{exc}") from None
        if problem := _file_problem(data, design):
            raise BaselineError(f"接线基准文件 {path.name} {problem}，不能用来核对")
        return data

    def confirm(self, design, record, *, owner_words, expected, document=None, revision=None,
                changes=(), notes=()) -> dict:
        """Append a confirmed version; ``expected`` is the version the owner was shown the
        differences from (None: no baseline yet).  Older versions are never rewritten."""
        with _LOCK:
            data = self.load(design) or {"kind": KIND, "format": FORMAT, "design": design_name(design),
                                         "documents": [], "versions": []}
            head = data["versions"][-1] if data["versions"] else None
            if (head["version"] if head else None) != expected:
                raise BaselineError("这份基准在比对之后有了新的版本，请重新比对并给用户看过再确认")
            entry = {"version": (head["version"] if head else 0) + 1, "confirmed_at": _now(),
                     "owner_words": owner_words, "source": {"document": document, "revision": revision},
                     "changes": list(changes), "notes": list(notes), "record": record}
            entry["digest"] = _digest(head["digest"] if head else "", entry)
            data["versions"].append(entry)
            if document and document not in data["documents"]:
                data["documents"].append(document)
            self.folder.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(data, ensure_ascii=False, indent=1, allow_nan=False) + "\n"
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.folder, prefix=".baseline-",
                                             suffix=".tmp", delete=False) as stream:
                stream.write(payload)
                temporary = Path(stream.name)
            try:
                os.replace(temporary, self.path(design))
            finally:
                temporary.unlink(missing_ok=True)
        return entry


# ---------------------------------------------------------------- which baseline a drawing answers to
def _baselines(folders):
    loaded, broken = [], []
    for folder in dict.fromkeys(Path(f) for f in folders):
        store = Store(folder)
        for name in store.designs():
            try:
                data = store.load(name)
            except BaselineError as exc:
                broken.append((name, str(exc)))
            else:
                if data is not None:
                    loaded.append((store, data))
    return loaded, broken


def _bound_name(store, document) -> str | None:
    """How a baseline names a drawing it is bound to: the path from the folder the baseline is in,
    so ``buck.json`` in a subfolder is not taken for the ``buck.json`` beside the baseline."""
    if document is None:
        return None
    try:
        return Path(document).resolve().relative_to(store.folder.parent.resolve()).as_posix()
    except ValueError:
        return None


def _bound(loaded, document):
    """A file already present in two baselines cannot be resolved by a timestamp."""
    if document is None:
        return None
    matches = [(store, data) for store, data in loaded
               if (name := _bound_name(store, document)) is not None
               and any(Path(name) == Path(d) for d in data["documents"])]
    if len(matches) > 1:
        raise BaselineError(f"{Path(document).name} 同时绑定多份接线基准，请先核实归属")
    return matches[0] if matches else None


def _select(loaded, record, document, design):
    """(store, data, matched_by) of the baseline a drawing is compared with, or None.

    In order: the design the caller names; the baseline its file is bound to (``document`` is the
    drawing's path); a baseline with exactly the same devices (the same design redrawn or saved
    under another name).  A drawing that only resembles a baseline is not judged against it."""
    if design is not None:
        return next(((store, data, "design") for store, data in loaded if data["design"] == design), None)
    newest = lambda item: item[1]["versions"][-1]["confirmed_at"]
    bound = _bound(loaded, document)
    if bound:
        return (*bound, "document")
    parts = _parts(record)
    alike = [item for item in loaded if _parts(item[1]["versions"][-1]["record"]) == parts]
    if not alike:
        return None
    # several designs share these devices: the one this drawing differs least from
    fewest = lambda item: len(compare(item[1]["versions"][-1]["record"], record)["differences"])
    best = min(fewest(item) for item in alike)
    return (*max((item for item in alike if fewest(item) == best), key=newest), "devices")


def _reference(store, data, matched_by) -> dict:
    head = data["versions"][-1]
    return {"design": data["design"], "version": head["version"], "confirmed_at": head["confirmed_at"],
            "matched_by": matched_by, "file": str(store.path(data["design"]))}


MATCHED_TEXT = {"design": "", "document": "", "devices": "（这张图没有绑定基准，按器件完全相同对上的）"}


def status(folders, table: dict, profile: str, *, document=None, design: str | None = None,
           full: bool = False) -> dict:
    """Where a circuit drawing stands against the owner-confirmed wiring.

    ``folders`` are searched for baselines (the drawing's folder, then the workspace);
    ``document`` is the path of the drawing's file when it has one.  ``status`` is 未核对 (no baseline
    applies), 一致, 不一致 (with ``differences``) or 无法核对 (the drawing's connections or the
    baseline file cannot be read)."""
    try:
        if design is not None:
            design = design_name(design)
        loaded, broken = _baselines(folders)
    except BaselineError as exc:
        return {"status": UNDECIDED, "text": str(exc)}
    stem = Path(document).stem if document else None
    for name, problem in broken:
        if name in (design, stem):
            return {"status": UNDECIDED, "text": problem}
    warnings = [problem for _, problem in broken]
    if not loaded:
        text = NO_BASELINE if design is None else f"没有名为「{design}」的接线基准"
        return {"status": UNCHECKED, "text": text, **({"warnings": warnings} if warnings else {})}
    try:
        record = describe(table, profile)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        return {"status": UNDECIDED, "text": f"这张图的连接解析不出来，无法与接线基准比对：{exc}"}
    try:
        chosen = _select(loaded, record, document, design)
    except BaselineError as exc:
        return {"status": UNDECIDED, "text": str(exc), "binding_conflict": True,
                "next_step": "。请核实冲突的接线基准再导出"}
    if chosen is None:
        result = {"status": UNCHECKED,
                  "text": NO_BASELINE if design is None else f"没有名为「{design}」的接线基准"}
        if design is None and (hint := _nearest(loaded, record)):
            result["text"] = hint
        if warnings:
            result["warnings"] = warnings
        return result
    store, data, matched_by = chosen
    head = data["versions"][-1]
    found = compare(head["record"], record)
    result = {"status": DIFFERENT if found["differences"] else SAME, "baseline": _reference(store, data, matched_by)}
    title = f"用户确认过的接线基准「{data['design']}」第 {head['version']} 版"
    if found["differences"]:
        listed = found["differences"] if full else found["differences"][:MAX_LISTED]
        result["differences"] = listed if full else [{k: item[k] for k in ("kind", "device", "devices", "instance",
                                                                             "message") if k in item}
                                                     for item in listed]
        more = len(found["differences"]) - len(listed)
        text = f"接线与{title}不一致，共 {len(found['differences'])} 处：" + "".join(
            f"{n}、{item['message']}。" for n, item in enumerate(listed, 1))
        if more:
            text += f"另有 {more} 处，用 connection_baseline(action=\"check\") 看全。"
        older = next((entry["version"] for entry in reversed(data["versions"][:-1])
                      if not compare(entry["record"], record)["differences"]), None)
        if older is not None:
            result["same_as_version"] = older
            text += f"这张图和旧的第 {older} 版相同。"
        result["text"] = text + MATCHED_TEXT[matched_by]
        result["next_step"] = ("画错了就把接线改回去。确实要改线：connection_baseline(action=\"propose\") 取确认页给用户看，"
                               f"用户确认后 action=\"confirm\" 存成第 {head['version'] + 1} 版，旧版保留")
    else:
        result["text"] = f"接线与{title}一致" + MATCHED_TEXT[matched_by]
    if found["notes"]:
        result["notes"] = [item["message"] for item in found["notes"]]
    if warnings:
        result["warnings"] = warnings
    return result


def _nearest(loaded, record) -> str | None:
    """Point at the baseline an unbound drawing most resembles, without judging against it."""
    parts = {device for device, _ in _parts(record)}
    best = None
    for _, data in loaded:
        known = {device for device, _ in _parts(data["versions"][-1]["record"])}
        share = len(parts & known) / max(len(parts | known), 1)
        if share >= HINT_SHARE and (best is None or share > best[0]):
            best = (share, data["design"], sorted(known - parts), sorted(parts - known))
    if best is None:
        return None
    _, name, lacking, extra = best
    differs = "；".join(part for part in ("少 " + "、".join(lacking[:NET_SHOWN]) if lacking else "",
                                         "多 " + "、".join(extra[:NET_SHOWN]) if extra else "") if part)
    return (f"这张图没有和接线基准比对。这个文件夹里有用户确认过的基准「{name}」，这张图的器件和它不完全相同"
            f"（{differs}），所以没有自动对上。若是同一设计，用 connection_baseline(design=\"{name}\") 核对")


# ---------------------------------------------------------------- confirmation
def _proposal_id(design, head, record, store, document, table, profile) -> str:
    # Two tabs can have identical wiring but different documents, or different unsaved content.
    scope = [str(store.path(design).resolve()), str(Path(document).resolve()) if document else None,
             profile, hashlib.sha256(_json(table).encode("utf-8")).hexdigest()]
    return hashlib.sha256(_json([design, head["digest"] if head else "", record, scope]).encode("utf-8")).hexdigest()[:16]


def _default_design(loaded, record, table, document) -> str:
    chosen = _select(loaded, record, document, None)
    if chosen is not None:
        return chosen[1]["design"]
    if document:
        return design_name(Path(document).stem)
    name = table.get("name")
    if isinstance(name, str) and name.strip() and name.strip() != "figure":
        return design_name(name)
    raise BaselineError("这张图没有文件名，也没有自己的 name：用 design 给这份接线基准起个名字")


def propose(folders, table: dict, profile: str, *, document=None, design: str | None = None) -> dict:
    """What the owner is asked to confirm: the whole wiring the first time, afterwards what
    differs from the current version.  Nothing is written."""
    loaded, broken = _baselines(folders)
    record = describe(table, profile)
    named = design is not None
    design = design_name(design) if named else _default_design(loaded, record, table, document)
    for name, problem in broken:
        if name == design:
            raise BaselineError(problem)
    current = next(((store, data) for store, data in loaded if data["design"] == design), None)
    bound = _bound(loaded, document)
    if bound and (not current or current[0].folder != bound[0].folder or current[1]["design"] != bound[1]["design"]):
        raise BaselineError(f"{Path(document).name} 已经绑定接线基准「{bound[1]['design']}」。改线请对它确认新版，不要另起一份")
    if current and not named:
        # the name came from the file or the table: it must be this drawing's own baseline
        chosen = _select(loaded, record, document, None)
        if chosen is None or chosen[1]["design"] != design:
            raise BaselineError(f"已有名为「{design}」的接线基准，它的器件和这张图不同，也没有绑定这个文件。"
                                f"同一设计增减了器件就写 design=\"{design}\"；是另一张图就用 design 另起名字")
    head = current[1]["versions"][-1] if current else None
    found = compare(head["record"], record) if head else {"differences": [], "notes": []}
    terminals = sum(item["kind"] == "port" for item in record["devices"].values())
    result = {"design": design, "based_on": head["version"] if head else None,
              "new_version": (head["version"] if head else 0) + 1,
              "differences": [item["message"] for item in found["differences"]],
              "notes": [item["message"] for item in found["notes"]],
              "wiring": {"devices": len(record["devices"]) - terminals, "terminals": terminals,
                         "instances": len(record["instances"]), "nets": len(record["nets"])}}
    source = f"（来自 {Path(document).name}）" if document else ""
    if head and not found["differences"] and not found["notes"]:
        result["page"] = f"接线与基准「{design}」第 {head['version']} 版一致，没有需要确认的改动。"
        return result
    lines = []
    if head is None:
        lines.append(f"接线基准「{design}」第 1 版，待确认{source}")
        lines.append(f"器件 {len(record['devices']) - terminals} 个"
                     + (f"，端口标记 {terminals} 个" if terminals else "")
                     + (f"，模块实例 {len(record['instances'])} 个" if record["instances"] else "")
                     + f"，网络 {len(record['nets'])} 个。每个网络连着的端点：")
        lines += [f"{n}、" + (f"{net['name']}：" if net.get("name") else "") + "、".join(net["pins"])
                  for n, net in enumerate(record["nets"], 1)]
        lines.append("端点写作“器件.引脚”：二极管 a 为阳极、b 为阴极；电压源 b 为正；电流源由 a 流向 b；"
                     "开关管 d/s（c/e）；变压器各绕组的第一个端点是同名端。")
        lines.append("确认后，这份接线是以后每次重画、改图、导出时的比对依据。")
    else:
        lines.append(f"接线基准「{design}」第 {result['new_version']} 版，待确认{source}")
        if found["differences"]:
            lines.append(f"与第 {head['version']} 版相比，接线有 {len(found['differences'])} 处不同：")
            lines += [f"{n}、{text}" for n, text in enumerate(result["differences"], 1)]
        if found["notes"]:
            lines.append("不改变电路的变化：")
            lines += [f"{n}、{text}" for n, text in enumerate(result["notes"], 1)]
        lines.append(f"确认后第 {head['version']} 版保留，以后按第 {result['new_version']} 版比对。")
    lines.append("回复“确认”或“同意本版”即可，要留备注就写成“确认。备注：……”；要改就直接说哪里不对。")
    result["page"] = "\n".join(lines)
    store = current[0] if current else Store(folders[0])
    result["proposal_id"] = _proposal_id(design, head, record, store, document, table, profile)
    return result


def confirm(folders, table: dict, profile: str, *, proposal_id: str, owner_words: str, write_to,
            document=None, revision: str | None = None, design: str | None = None) -> dict:
    """Record the owner's confirmation of the page ``propose`` returned as a new version."""
    from .owner_reply import read
    words = (owner_words or "").strip()
    if not words:
        raise BaselineError("owner_words 填用户这次回复的原话。用户还没回复时不要调用：停下来等")
    if len(words) > OWNER_WORDS_MAX:
        raise BaselineError(f"owner_words 只填用户回复的原话，不超过 {OWNER_WORDS_MAX} 个字符")
    reply = read(words)
    if reply.kind != "approve":
        raise BaselineError(f"没有保存基准，这句话不是确认，或确认后面还有别的意思：{reply.why}。说哪里不对的，按用户说的改，再取确认页；"
                            "其余只把这一点问清楚；用户说那句只是记一笔，就请他单独回复“确认”，那句话由你写进说明。不要替用户改写原话")
    # Recheck the document binding and the proposed store under the same lock as the append.
    with _LOCK:
        page = propose(folders, table, profile, document=document, design=design)
        if "proposal_id" not in page:
            raise BaselineError(page["page"])
        if proposal_id != page["proposal_id"]:
            raise BaselineError("proposal_id 对不上这张图现在的接线或基准的当前版本：重新取确认页给用户看")
        loaded, _ = _baselines(folders)
        store = next((store for store, data in loaded if data["design"] == page["design"]), None) or Store(write_to)
        if not page["based_on"] and store.folder.resolve() != Store(folders[0]).folder.resolve():
            raise BaselineError("接线基准目录已变，请重新取确认页")
        record = describe(table, profile)
        entry = store.confirm(page["design"], record, owner_words=words, expected=page["based_on"],
                              document=_bound_name(store, document), revision=revision, changes=page["differences"],
                              notes=page["notes"])
    return {"design": page["design"], "version": entry["version"], "confirmed_at": entry["confirmed_at"],
            "file": str(store.path(page["design"])), "kept_versions": list(range(1, entry["version"])),
            "text": f"已保存接线基准「{page['design']}」第 {entry['version']} 版" + (
                "" if entry["version"] == 1 else "，第 1 版保留" if entry["version"] == 2
                else f"，第 1～{entry['version'] - 1} 版保留")}


def history(folders, *, design: str | None = None) -> dict:
    """Every confirmed version of the baselines in these folders, newest last."""
    loaded, broken = _baselines(folders)
    designs = []
    for store, data in loaded:
        if design is not None and data["design"] != design:
            continue
        designs.append({"design": data["design"], "file": str(store.path(data["design"])),
                        "documents": data["documents"],
                        "versions": [{"version": e["version"], "confirmed_at": e["confirmed_at"],
                                      "owner_words": e["owner_words"], "source": e["source"],
                                      "changes": e.get("changes", []), "devices": len(e["record"]["devices"]),
                                      "nets": len(e["record"]["nets"])} for e in data["versions"]]})
    return {"designs": designs, **({"unreadable": [problem for _, problem in broken]} if broken else {})}
