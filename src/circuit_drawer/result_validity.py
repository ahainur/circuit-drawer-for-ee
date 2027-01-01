"""Compare live circuit inputs with the last run. Never rewrite reports, pages or grades."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _controller(control):
    from .control.house import controller_key

    # controller_key normalizes port/route geometry. Its sets need a stable order across processes.
    graph = json.dumps(controller_key(control), default=lambda items: sorted(items, key=str), sort_keys=True)
    return _hash([graph, control.get("loop"), control.get("code")])


def _drawing(table):
    """Fast path for an unchanged drawing. Do not run the paper layout checker on every status call."""
    pins = {e["id"]: [e.get("pins"), (e.get("opts") or {}).get("join")] for e in table.get("elements", [])}
    return _hash([pins, table.get("wires")])


def components(table, *, with_kind=False):
    """Identify a whole-table edit by designators. Part kinds belong to the electrical comparison."""
    elements = table.get("elements") or []
    if not all(isinstance(e, dict) and isinstance(e.get("id"), str) and isinstance(e.get("kind"), str)
               for e in elements):
        return None
    items = sorted((e["id"], e["kind"]) if with_kind else e["id"] for e in elements)
    return _hash(items) if items else None


def _nets(table):
    groups = {}
    for pin, name in (table.get("netlist") or {}).items():
        groups.setdefault(name, set()).add(pin)
    return groups


def _check_wires(table, profile):
    from .connection_baseline import describe

    # A wire can move before the user refreshes the netlist. A reroute preserving
    # the same pin groups is harmless. Modules are checked inside physical().
    groups = _nets(table)
    drawn = describe(table, profile)
    return {frozenset(net["pins"]) for net in drawn["nets"]} == {frozenset(g) for g in groups.values()}


def _bench(table, sim):
    """Compare effective roles including the input switch's implicit drive (spec_run.bench_of)."""
    bench = {k: v for k, v in (table.get("bench") or {}).items() if k != "note"}
    if switch := bench.get("input_switch"):
        drives = [p["name"] for p in sim.get("probes") or []
                  if p.get("kind") == "drive" and p.get("element") == switch]
        roles = dict(bench.get("probes") or {})
        if len(drives) == 1 and "input_state" not in roles:
            from .spec_run import PROBE_ROLES
            name, = drives
            # Historical snapshots also stored the drive as a redundant name -> same name.
            if name not in PROBE_ROLES and roles.get(name) == name:
                del roles[name]
            roles["input_state"] = name
            bench["probes"] = roles
    return bench


def physical(table: dict, profile: str) -> dict:
    """Supplement design_flow.fingerprint with the *resolved* controller and electrical bindings.
    Leave out block positions, text, colours and the batch's average/switching implementation choice.
    """
    from .design_flow import bench_parts
    from .design_page import number
    from .spice import MAX_PROBES
    sim = table.get("simulation") or {}
    if "modules" in table:
        from .connection_baseline import describe
        drawn = describe(table, profile)
        parts = {name: (part["kind"], part["pins"], part.get("polarity"))
                 for name, part in drawn["devices"].items()}
        nets = [net["pins"] for net in drawn["nets"]]
    else:
        parts = {e["id"]: (e["kind"], sorted(e.get("pins") or {}), (e.get("opts") or {}).get("diode", True),
                           (e.get("opts") or {}).get("invert", False), (e.get("opts") or {}).get("dots", "same"))
                 for e in table.get("elements", [])}
        nets = None
    groups = _nets(table)
    ground = sim.get("ground")
    if isinstance(ground, str) and ground in groups:
        ground = sorted(groups[ground])
    fixtures = bench_parts(table)
    delays = {}
    for ref, cfg in (sim.get("components") or {}).items():
        if ref not in fixtures and isinstance(cfg, dict) and "delay" in cfg:
            parsed = number(cfg["delay"])
            delays[ref] = parsed if parsed is not None else cfg["delay"]
    # A protection-only sensor or a bench readout may never appear in the controller inputs.
    probes = sim.get("probes") or []
    if not isinstance(probes, list) or len(probes) > MAX_PROBES:
        raise ValueError(f"测点应为列表，且不能超过 {MAX_PROBES} 个")
    names = [p["name"].lower() for p in probes]
    if len(names) != len(set(names)) or "" in names:
        raise ValueError("测点名称为空或重复")
    bench = _bench(table, sim)
    result = {"器件与引脚": _hash([parts, nets, ground]),
              "引脚分组": _hash(sorted(sorted(group) for group in groups.values())),
              "器件模型": _hash(table.get("model_mapping") or {}),
              "器件延迟": _hash(delays), "测点": sorted(_hash(p) for p in probes), "台架用途": _hash(bench)}
    loop = table.get("closed_loop") or {}
    if loop:
        result["控制器"] = _controller(loop.get("control") or {})
        inputs = {name: x.get("probe") for name, x in (loop.get("inputs") or {}).items()
                  if isinstance(x, dict) and "probe" in x}
        outputs = {name: {k: v for k, v in x.items() if k != "model"} if isinstance(x, dict) else x
                   for name, x in (loop.get("outputs") or {}).items()}
        protections = loop.get("protection") or []
        if isinstance(protections, dict):
            protections = [protections]
        settings = [{k: v for k, v in p.items() if k not in ("sense_labels", "note")} for p in protections]
        result["反馈与驱动"] = _hash([inputs, outputs, settings])
    return result


def _comparable(binding, measured=None):
    """Keep a compact change record. Extra channels cannot alter any previously recorded definition.

    New consumers are independently checked in the bench, feedback and protection bindings.
    """
    probes = binding.get("测点")
    if not isinstance(probes, list):
        return binding
    digest = _hash(probes)
    if isinstance(measured, list) and set(measured) < set(probes):
        digest = _hash(measured)
    elif isinstance(measured, str) and digest != measured:
        # The original log stored just the aggregate digest. A single addition can still be
        # proved by omitting one channel. Do not guess when the remaining definitions differ.
        if any(_hash(probes[:i] + probes[i + 1:]) == measured for i in range(len(probes))):
            digest = measured
    return {**binding, "测点": digest}


def design_changes(before, after, prior, current):
    from .design_flow import changed
    values = changed(before, after)
    if prior is not None and current is not None:
        # An empty binding denotes a run we could not verify. Keep its readings apart
        # even after a single different case is rerun with a valid binding.
        if prior.get("引脚分组") and prior["引脚分组"] == current.get("引脚分组"):
            values = [item for item in values if item["name"] != "接线"]
        values.extend(changed(_comparable(prior), _comparable(current, prior.get("测点"))))
    return values


def source(root: Path, candidate, resolved: dict) -> dict:
    """Use the snapshot passed to the solver, even if the file changed during a queued job."""
    raw = candidate.table
    control = (raw.get("closed_loop") or {}).get("control")
    linked = candidate.kind == "control"
    profile = (resolved.get("profile") or "ieee-double") if linked else candidate.profile
    bound = {"base": str(candidate.base_dir.relative_to(root)),
             "file": str(candidate.source_path.relative_to(root)) if candidate.source_path else None,
             "control": control if isinstance(control, str) else None,
             "revision": candidate.source_revision, "profile": profile, "drawing": _drawing(resolved),
             "component_ids": components(resolved), "physical": physical(resolved, profile)}
    if linked:
        # Keep the exact unsaved controller that drove this run. Re-resolve its power file on each
        # live check, including the first check after a file changed while the solver was running.
        bound["linked"] = raw
        power = (candidate.base_dir / raw["circuit"]["source"]).resolve()
        bound["power_file"] = str(power.relative_to(root))
    return bound


def _read(root, path):
    path = (root / path).resolve()
    if not path.is_relative_to(root):
        raise ValueError("工程文件不在工作区内")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def same_components(root, bound, table, target):
    """Follow replacements even when a device's kind changed, including verifiable older logs."""
    ids = components(table)
    if not ids:
        return False
    if "component_ids" in bound:
        return ids == bound["component_ids"]
    old = bound.get("components")
    if not old:
        return False
    if old == components(table, with_kind=True):
        return True
    # Recover the old designators only from a table that matches the legacy digest.
    if target is not None and old == components(target.table, with_kind=True):
        return ids == components(target.table)
    if path := bound.get("power_file") or bound.get("file"):
        try:
            saved = _read(root, path)
            return old == components(saved, with_kind=True) and ids == components(saved)
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            return False
    return False


def _diff(root, data, candidate, live):
    from .design_flow import fingerprint

    bound = data.get("evidence_source", {})
    if bound.get("unverified"):
        return ["仿真输入无法核对"]
    # A candidate may have been simulated without saving it. Its unmodified parent file
    # is not an edit. A later independent edit to that file does need checking.
    tables = []
    if candidate is not None:
        tables.append((candidate.table, candidate.base_dir))
    if bound.get("linked") and (live or candidate is None):
        from .control.circuit import resolve
        raw = bound["linked"]
        if bound.get("file"):
            disk = _read(root, bound["file"])
            if _hash(disk) != bound["revision"]:
                raw = disk
        folder = (root / bound["base"]).resolve()
        if not folder.is_relative_to(root):
            raise ValueError("关联电路目录不在工作区内")
        circuit, power, _ = resolve(raw, folder)
        tables.append((circuit, power.parent))
    elif live and (saved := data.get("saved_copy")):
        path = root / saved["file"]
        disk = _read(root, path)
        if candidate is None or _hash(disk) != saved["revision"]:
            tables.append((disk, path.parent))
    elif bound.get("file") and (live or candidate is None or candidate.source_path == root / bound["file"]):
        disk = _read(root, bound["file"])
        if _hash(disk) != bound["revision"]:
            tables.append((disk, root / bound["base"]))
    if not tables and bound.get("control"):
        control = _read(root, root / bound["base"] / bound["control"])
        return [] if _controller(control) == bound["physical"]["控制器"] else ["控制器"]
    differences = []
    for table, folder in tables:
        if "elements" not in table and "modules" not in table:
            raise ValueError("电路表无法读取")
        design = fingerprint(table)
        current = None
        if bound:
            control = (table.get("closed_loop") or {}).get("control")
            if isinstance(control, str):
                table["closed_loop"]["control"] = _read(root, folder / control)
            profile = table.get("profile") or bound["profile"]
            try:
                if "modules" not in table and _drawing(table) != bound["drawing"] and not _check_wires(table, profile):
                    differences.append({"name": "图上接线"})
                current = physical(table, profile)
            except ValueError as exc:
                return [f"电路连接或参数无法解析（{str(exc)[:160]}）"]
        differences.extend(design_changes(data["design"], design, bound.get("physical"), current))
    return sorted({item["name"] for item in differences})


def check(root: Path, data: dict, candidate=None, *, live=False) -> dict | None:
    """Project evidence onto a specific candidate or the live source after reopening the workspace."""
    from . import design_page

    if "design" not in data or (candidate is None and not data.get("evidence_source") and not data.get("saved_copy")):
        return None
    try:
        names = _diff(root, data, candidate, live)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
        names = ["工程或控制器文件缺失、不可读或不完整"]
    events = data["events"]
    if not names and not any(e.get("changed") for e in events):
        return {"status": "current"}
    # Use the same indicator/case/bench coverage as the results page. A new version with
    # no runs yet needs every reading checked, without inventing a run in the saved log.
    if names:
        events = [*events, {"kind": "run", "changed": True}]
    affected = [{"indicator": r["indicator"], "case": r["case"], "under": r["under"],
                 "status": "open", "status_text": "待复核"} for r in design_page.earlier_readings(events)]
    if names:
        runs = [e for e in data["events"] if e["kind"] == "run"]
        versions = design_page.versions(runs)
        for reading in data["events"]:
            i = reading.get("run")
            if (reading["kind"] == "reading" and reading.get("readout") and isinstance(i, int)
                    and 0 <= i < len(versions) and versions[i] == versions[-1]):
                affected.append({"readout": reading["readout"], "signals": reading.get("signals", []),
                                 "status": "open", "status_text": "待复核"})
        return {"status": "stale", "changed": names, "affected": affected,
                "note": "旧读数待复核。请用当前电路重跑受影响的工况。变更项为" + "、".join(names[:8])}
    if affected:
        return {"status": "partial", "affected": affected, "note": f"改版后还有 {len(affected)} 条旧读数待复核。"}
    return {"status": "current"}
