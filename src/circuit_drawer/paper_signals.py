"""Sampling points and gate signals of a closed-loop figure, marked on the circuit.

A published closed-loop figure names each measured quantity in the circuit
with the symbol the controller uses for it. Every closed_loop input that reads
a probe gets the controller tag's own text at the measured place: a current
arrow on the measured part, or the voltage symbol beside the part the voltage
is across (else beside its positive pin). With style "sensor" the figure draws
the sensors instead, as control overviews do: a current-sensor ring on the wire
next to the measured part and a voltage tap on the wire at the positive pin,
each labelled with the tag's text (meters.py). Every output lists the switches
it drives, so the caption or the reader can match gate signals to switches.
Marks that would collide with the drawing are left out with a note; marks the
author already drew are kept.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import re

from .layout import TWO_TERMINAL

OFFSET = 0.6   # layout units from a part's centre to a voltage symbol beside it
SIDES = ((1, 0), (-1, 0), (0, 1), (0, -1))
STYLES = ("arrow", "sensor")
# layout units from a pin along its wire to a sensor, nearest first
SENSOR_STEPS = (0.4, 0.3, 0.5, 0.6, 0.25, 0.8)


def _tag_text(control: dict, block_id: str) -> str | None:
    """The symbol on the controller's input tag; other input blocks (a plant model
    fed by the measurement) name no measured quantity."""
    for block in control.get("blocks") or []:
        if isinstance(block, dict) and block.get("id") == block_id and block.get("type") == "tag":
            text = block.get("text")
            return text if isinstance(text, str) and text.strip() else None
    return None


def _norm(text) -> str:
    """$v_{a}$ and $v_a$ print the same symbol."""
    return re.sub(r"[\s{}$]", "", text) if isinstance(text, str) else ""


def _shown(table: dict) -> set[str]:
    """Symbols the drawing already prints: part labels, current arrows and free text."""
    out = {_norm(e.get("label")) for e in table.get("elements", [])}
    out |= {_norm(e.get("opts", {}).get("current")) for e in table.get("elements", [])}
    out |= {_norm(a.get("text")) for a in table.get("annotations", []) if isinstance(a, dict)}
    out |= {_norm(m.get("label")) for m in table.get("meters", []) if isinstance(m, dict)}
    return out - {""}


def _along_wires(table: dict, pin) -> list[list[float]]:
    """Points on the wires that leave ``pin``, a few steps along their first
    segment, nearest first; a point must stay clear of the segment's far end."""
    out = []
    for step in SENSOR_STEPS:
        for wire in table.get("wires", []):
            for end, nxt in ((wire[0], wire[1] if len(wire) > 1 else None),
                             (wire[-1], wire[-2] if len(wire) > 1 else None)):
                if nxt is None or [round(v, 4) for v in end] != [round(v, 4) for v in pin]:
                    continue
                dx, dy = nxt[0] - end[0], nxt[1] - end[1]
                length = abs(dx) + abs(dy)
                if (dx and dy) or length < step + 0.15:
                    continue
                out.append([round(end[0] + dx / length * step, 3), round(end[1] + dy / length * step, 3)])
    return out


def _sensor(draft, kind, pins, text, fits, junctions):
    """The first sensor beside one of ``pins`` that fits, or None."""
    for pin in pins:
        for at in _along_wires(draft, pin):
            # Current is only the measured branch current up to its first
            # junction, including a tee at the very pin. Voltage can cross it.
            if kind == "current" and any(all(min(round(a, 3), b) <= t <= max(round(a, 3), b)
                                              for a, b, t in zip(pin, at, dot)) for dot in junctions):
                continue
            for side in (None, "below", "left"):
                trial = deepcopy(draft)
                mark = {"kind": kind, "at": at, "label": text, **({"side": side} if side else {})}
                trial.setdefault("meters", []).append(mark)
                if fits(trial):
                    return trial, at
    return None, None


def _output_labels(control: dict, block_id: str) -> list[str]:
    labels = []
    for link in control.get("links") or []:
        start = link.get("from") if isinstance(link, dict) else None
        if isinstance(start, str) and start.partition(".")[0] == block_id and link.get("label"):
            labels.append(link["label"])
    return labels


def _pin(elements: dict, ref):
    if not isinstance(ref, str) or "." not in ref:
        return None
    part, _, pin = ref.partition(".")
    element = elements.get(part)
    return element.get("pins", {}).get(pin) if element else None


def marks(raw: dict, control: dict, profile: str, style: str = "arrow"):
    """(table with the marks, or None when nothing was added; evidence)."""
    from .figure_candidates import _nets
    if style not in STYLES:
        raise ValueError(f"采样点画法只能是 {' / '.join(STYLES)}")

    loop = raw.get("closed_loop")
    if not isinstance(loop, dict):
        return None, {"status": "skipped",
                      "reason": "没有 closed_loop，不知道控制器读哪些测量通道、驱动哪些开关"}
    probes = {p.get("name"): p for p in (raw.get("simulation") or {}).get("probes", [])
              if isinstance(p, dict)}
    try:
        _, base, _ = _nets(raw, profile)
    except ValueError as exc:
        return None, {"status": "skipped", "reason": str(exc)}
    if not base.ok:
        return None, {"status": "skipped", "reason": "电路校验未通过"}
    existing = Counter((i.code, i.message) for i in base.issues)

    def fits(table) -> bool:
        try:
            _, checked, _ = _nets(table, profile)
        except ValueError:
            return False
        return checked.ok and not (Counter((i.code, i.message) for i in checked.issues) - existing)

    draft = deepcopy(raw)
    index = {e["id"]: i for i, e in enumerate(draft.get("elements", []))}
    rows, added = [], 0
    for block_id, cfg in (loop.get("inputs") or {}).items():
        name = cfg.get("probe") if isinstance(cfg, dict) else None
        if not name:
            continue
        row = {"input": block_id, "probe": name}
        text, probe = _tag_text(control, block_id), probes.get(name)
        if text is None or probe is None:
            rows.append({**row, "status": "skipped",
                         "note": "控制图里这个输入不是带文字的输入标签" if text is None
                         else "simulation.probes 里没有这个测量通道"})
            continue
        row["text"] = text
        if _norm(text) in _shown(draft):
            rows.append({**row, "status": "kept", "note": "图中已有同样的符号"})
            continue
        elements = {e["id"]: e for e in draft.get("elements", [])}
        kind = probe.get("kind")
        if style == "sensor" and kind in ("current", "voltage"):
            if kind == "current":
                part = elements.get(probe.get("element"))
                pins = list(part["pins"].values())[:2] if part and part["kind"] in TWO_TERMINAL else []
                where = probe.get("element")
            else:
                pins = [p for p in (_pin(elements, probe.get("positive")),) if p is not None]
                where = probe.get("positive")
            if not pins:
                rows.append({**row, "status": "skipped", "note": "测量点不在图中两端元件或引脚上"})
                continue
            trial, at = _sensor(draft, kind, pins, text, fits, base.junctions)
            if trial is not None:
                draft = trial
            rows.append({**row, "status": "marked" if at else "skipped", "where": where,
                         **({"at": at, "meter": kind} if at else {"note": "旁边导线上放不下传感器符号"})})
            added += at is not None
            continue
        if kind == "current" and probe.get("element") in index \
                and elements[probe["element"]]["kind"] in TWO_TERMINAL:
            part = draft["elements"][index[probe["element"]]]
            if part.get("opts", {}).get("current"):
                rows.append({**row, "status": "kept", "note": f"{part['id']} 已有电流标注"})
                continue
            placed = False
            for side in (None, "_", "^"):
                trial = deepcopy(draft)
                opts = trial["elements"][index[part["id"]]].setdefault("opts", {})
                opts["current"] = text
                if side:
                    opts["current_side"] = side
                if fits(trial):
                    draft, placed = trial, True
                    break
            rows.append({**row, "status": "marked" if placed else "skipped", "where": part["id"],
                         **({} if placed else {"note": f"{part['id']} 上放不下电流箭头"})})
            added += placed
            continue
        if kind == "voltage":
            a, b = probe.get("positive"), probe.get("negative")
            pa, pb = _pin(elements, a), _pin(elements, b)
            if pa is None:
                rows.append({**row, "status": "skipped", "note": "测量点不在图中元件引脚上"})
                continue
            across = pb is not None and a.partition(".")[0] == b.partition(".")[0]
            centre = ((pa[0] + pb[0]) / 2, (pa[1] + pb[1]) / 2) if across else tuple(pa)
            placed = None
            for dx, dy in SIDES:
                at = [round(centre[0] + dx * OFFSET, 3), round(centre[1] + dy * OFFSET, 3)]
                trial = deepcopy(draft)
                trial.setdefault("annotations", []).append({"text": text, "at": at})
                if fits(trial):
                    draft, placed = trial, at
                    break
            rows.append({**row, "status": "marked" if placed else "skipped",
                         "where": a.partition(".")[0] if across else a,
                         **({"at": placed} if placed else {"note": "测量点附近放不下文字"})})
            added += placed is not None
            continue
        rows.append({**row, "status": "skipped", "note": f"不标注 {kind} 类测量通道"})
    gates = []
    for block_id, cfg in (loop.get("outputs") or {}).items():
        if isinstance(cfg, dict):
            gates.append({"output": block_id, "switches": list(cfg.get("switches", [])),
                          "complement": list(cfg.get("complement", [])),
                          "labels": _output_labels(control, block_id)})
    evidence = {"status": "marked" if added else "unchanged", "style": style, "inputs": rows, "gates": gates}
    return (draft if added else None), evidence
