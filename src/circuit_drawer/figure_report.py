"""What a free figure edit changed electrically, and how the page reads, as a report.

The publication figure may move parts, reroute wires and break a long wire into two
terminals with the same join name (a net label, connected like the wire it replaces). Nothing here refuses such an edit: the electrical
comparison lists what differs from the source drawing, and the layout checks measure
the printed page. Both feed the figure model's own review and the user's decision.
"""
from __future__ import annotations

from itertools import pairwise
import re

from .layout import Layout
from .profiles import get_profile

OMIT_LIMIT, OMIT_TEXT = 200, 300
OVERLAP = {"body-overlap", "text-overlap", "text-on-symbol", "text-on-line"}
SPACING = {"too-close", "too-cramped", "text-clearance", "short-lead-margin", "too-short"}
NEAR = (0.005, 0.04)   # printed cm: coordinates this close are meant to be one line
PAPER_HEIGHT = 12.0
BINDINGS = {"closed_loop", "control_view", "modules"}


def omitted(table):
    """Comparison items the author marked as intentionally left out of the figure."""
    figure = table.get("figure", {}) if isinstance(table, dict) else {}
    keys = figure.get("omitted", []) if isinstance(figure, dict) else []
    return {key for key in keys if isinstance(key, str)} if isinstance(keys, list) else set()


def validate_omitted(value):
    if (not isinstance(value, list) or len(value) > OMIT_LIMIT or
            not all(isinstance(key, str) and 0 < len(key) <= OMIT_TEXT for key in value)):
        raise ValueError(f"figure.omitted must be a list of at most {OMIT_LIMIT} comparison keys")


def _groups(table, profile):
    """Pin groups of the physical connection, where terminals with the same join name are one net."""
    from .figure_candidates import _nets
    nets, _, _ = _nets(table, profile)
    return {pin: frozenset([pin, *others]) for pin, others in nets.items()}


def _ports(table):
    return {e.get("id") for e in table.get("elements", []) if e.get("kind") == "port"}


def _partition(pins, groups):
    parts = {}
    for pin in pins:
        parts.setdefault(groups[pin], set()).add(pin)
    return sorted((sorted(part) for part in parts.values()), key=lambda part: part[0])


def _connections(before, after, profile, after_profile):
    a, b = _groups(before, profile), _groups(after, after_profile)
    common, items = a.keys() & b.keys(), []
    for kind, old, new in (("split", a, b), ("merge", b, a)):
        for group in sorted({old[pin] for pin in common}, key=min):
            parts = _partition(group & common, new)
            if len(parts) > 1:
                shown = "；".join("、".join(part) for part in parts)
                items.append({"kind": kind, "key": f"{kind}:" + ",".join(sorted(group & common)),
                              "groups": parts,
                              "message": ("原来相连的端点在候选里分成了几组：" if kind == "split" else
                                          "候选把原来互不相连的几组连在了一起：") + shown +
                                         ("。若是用两个端子表示断线，给它们写相同的 join（网络标签）"
                                          if kind == "split" else "")})
    terminals = _ports(before) | _ports(after)
    for kind, pins in (("removed", a.keys() - b.keys()), ("added", b.keys() - a.keys())):
        for element in sorted({pin.rsplit(".", 1)[0] for pin in pins} - terminals):
            items.append({"kind": kind, "key": f"{kind}:{element}", "element": element,
                          "message": ("候选里没有 " if kind == "removed" else "候选新增了 ") + element})
    return items


def _without_terminals(raw, terminals):
    """Net names and identities of display terminals follow the wire they end; not compared."""
    owner = lambda pin: pin.rsplit(".", 1)[0]
    if isinstance(raw.get("netlist"), dict):
        raw["netlist"] = {pin: name for pin, name in raw["netlist"].items() if owner(pin) not in terminals}
    section = raw.get("electrical")
    if isinstance(section, dict) and isinstance(section.get("nodes"), list):
        raw["electrical"] = {**section, "nodes": [
            {**node, "pins": [p for p in node.get("pins", []) if owner(p) not in terminals]}
            if isinstance(node, dict) else node for node in section["nodes"]]}
    return raw


def _semantic(before, after):
    from .figure_candidates import _protected
    items = []
    terminals = _ports(before) | _ports(after)
    old, new = (_without_terminals(_protected(raw), terminals) for raw in (before, after))
    elements = lambda raw: {e.get("id"): e for e in raw.get("elements", []) if e.get("kind") != "port"}
    a, b = elements(old), elements(new)
    for element in sorted(a.keys() & b.keys(), key=str):
        if a[element] != b[element]:
            items.append({"kind": "parameter", "key": f"parameter:{element}", "element": element,
                          "message": f"{element} 的器件类型、引脚名或参数与原图不同"})
    for key in sorted((old.keys() | new.keys()) - {"elements"}):
        a, b = old.get(key), new.get(key)
        if a == b:
            continue
        if key == "simulation" and isinstance(a, dict) and isinstance(b, dict):
            fields = [("simulation.probes", a.get("probes") != b.get("probes"), "binding"),
                      ("simulation", {k: v for k, v in a.items() if k != "probes"} !=
                       {k: v for k, v in b.items() if k != "probes"}, "setting")]
        else:
            fields = [(key, True, "binding" if key in BINDINGS else "setting")]
        for field, differs, kind in fields:
            if differs:
                items.append({"kind": kind, "key": f"field:{field}", "field": field,
                              "message": f"{field} 与原图不同" + ("（测量或控制绑定）" if kind == "binding" else "")})
    return items


def electrical_report(before, after, profile, after_profile=None):
    """Differences against the source drawing; never a reason to refuse the figure."""
    after_profile = after_profile or profile
    try:
        items = _connections(before, after, profile, after_profile)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        items = [{"kind": "unresolved", "key": "unresolved", "message": f"无法比较连接：{exc}"}]
    items += _semantic(before, after)
    marked = omitted(after)
    for item in items:
        item["omitted"] = item["key"] in marked
    active = [item for item in items if not item["omitted"]]
    counts = {}
    for item in active:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    if not items:
        summary = "连接、参数与控制绑定都与原图一致"
    elif not active:
        summary = f"有 {len(items)} 处与原图不同，均已标为有意省略"
    else:
        summary = f"有 {len(active)} 处与原图不同，仅作提示，不影响采用"
    return {"status": "same" if not active else "differs", "items": items, "counts": counts,
            "summary": summary, "stale_omissions": sorted(marked - {item["key"] for item in items})}


def _near(values):
    values = sorted(set(round(v, 4) for v in values))
    return sum(NEAR[0] < b - a < NEAR[1] for a, b in pairwise(values))


def layout_checks(table, profile, before=None, before_profile=None):
    """Printed-page constraints the figure model reviews alongside the picture."""
    from .figure_style import paper_profile
    from .paper_routing import _crossings
    from .validate import check_with_assembly, extent
    layout = Layout.from_dict(table)
    prof = paper_profile(get_profile(profile), table)
    report, assembly = check_with_assembly(layout, prof)
    rows = []

    def row(code, label, value, limit, ok):
        rows.append({"code": code, "label": label, "value": value, "limit": limit,
                     "status": "pass" if ok else "warn"})

    errors = [i.message for i in report.issues if i.level == "error"]
    rows.append({"code": "errors", "label": "校验错误", "value": len(errors), "limit": 0,
                 "status": "pass" if not errors else "fail", "details": errors[:5]})
    if errors:
        return rows
    view = assembly.view if assembly else layout
    box = extent(view, report.scale, prof)
    width, height = box.x1 - box.x0, box.y1 - box.y0
    row("width", "图宽 (cm)", round(width, 2), round(prof.width_cm, 2), width <= prof.width_cm + 1e-6)
    row("height", "图高 (cm)", round(height, 2), PAPER_HEIGHT, height <= PAPER_HEIGHT + 1e-6)
    for code, label, kinds in (("overlap", "重叠（器件、文字、导线）", OVERLAP),
                               ("spacing", "间距不足", SPACING)):
        found = [i.message for i in report.issues if i.code in kinds]
        rows.append({"code": code, "label": label, "value": len(found), "limit": 0,
                     "status": "pass" if not found else "warn", "details": found[:5]})
    s = report.scale
    points = [p for e in view.elements for p in e.pins.values()] + [p for w in view.wires for p in w]
    near = _near(p[0] * s.x for p in points) + _near(p[1] * s.y for p in points)
    row("near_aligned", "几乎对齐但差一点的坐标", near, 0, not near)
    diagonal = sum(abs(p[0] - q[0]) > 1e-6 and abs(p[1] - q[1]) > 1e-6 for w in view.wires for p, q in pairwise(w))
    row("diagonal", "斜线导线段", diagonal, 0, not diagonal)
    crossings = len(_crossings([[tuple(p) for p in w] for w in view.wires]))
    limit = crossings
    if before is not None:
        try:
            old = Layout.from_dict(before)
            old_report, old_assembly = check_with_assembly(old, paper_profile(get_profile(before_profile or profile), before))
            old_view = old_assembly.view if old_assembly else old
            limit = len(_crossings([[tuple(p) for p in w] for w in old_view.wires]))
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            pass
    row("crossings", "导线交叉（不超过原图）", crossings, limit, crossings <= limit)
    sizes = {e.opts.get("label_size") for e in view.elements if e.label}
    row("font_sizes", "标签字号种数", len(sizes), 2, len(sizes) <= 2)
    return rows


def figure_report(before, after, profile, after_profile=None):
    after_profile = after_profile or profile
    if after.get("kind") == "control":
        return {"electrical": None, "layout": []}
    return {"electrical": electrical_report(before, after, profile, after_profile),
            "layout": layout_checks(after, after_profile, before, profile)}


def review_text(report):
    """Short plain lines for the model's look round."""
    lines = []
    electrical = report.get("electrical")
    if electrical:
        lines.append("Electrical comparison: " + electrical["summary"])
        lines += ["  - " + item["message"] for item in electrical["items"] if not item["omitted"]][:12]
    for item in report.get("layout", []):
        if item["status"] != "pass":
            lines.append(f"Layout check {item['code']}: {item['value']} (limit {item['limit']})" +
                         ("; " + "; ".join(item.get("details", [])[:3]) if item.get("details") else ""))
    return "\n".join(lines) or "All program checks pass."
