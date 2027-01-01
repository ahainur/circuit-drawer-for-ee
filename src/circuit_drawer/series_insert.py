"""Insert cloned two-port modules into checked series connections on a candidate copy."""
from collections import defaultdict
from copy import deepcopy
import math
import re

try:
    from typing_extensions import TypedDict
except ImportError:  # The command-line parser also loads without the optional MCP extra.
    from typing import TypedDict

from . import paper_arms, paper_chb
from .figure_composition import ARM_KINDS, CHB_KINDS
from .editor.module_clearance import GRID, transform_source_points
from .figure_candidates import _nets
from .layout import Layout
from .module_authoring import _drop_routes, _sync_unconnected
from .modules import (AUTO_GAP, ModuleError, _UnionFind, _definitions, _name,
                      _provisional_nets, _wire_contacts, upgrade_links)


class _SeriesEnds(TypedDict):
    start: str
    end: str
    like: str
    new_id: str


class SeriesInsertion(_SeriesEnds, total=False):
    ports: list[str]
    at: list[float]


def _next_id(iid, used):
    stem, suffix = re.fullmatch(r"(.*?)(\d*)", iid).groups()
    number = int(suffix or 0) + 1
    while f"{stem}{number}" in used:
        number += 1
    return f"{stem}{number}"


def _arm_insertions(data, used):
    if not data:
        raise ModuleError("无法从接线识别六条串联桥臂，请指定 start、end、like 和 new_id")
    changes = []
    for phase in data["phases"]:
        for side in ("upper", "lower"):
            path = phase[side]
            last = path[-2] if side == "upper" else path[-1]
            end = path[-1].first if side == "upper" else data["source"] + ".a"
            new_id = _next_id(last.owner, used)
            used.add(new_id)
            changes.append(dict(start=last.last, end=end, like=last.owner, new_id=new_id,
                                ports=[pin.rsplit(".", 1)[1] for pin in last]))
    return changes


def _clone(change, instances, definitions, used):
    if not isinstance(change, dict) or set(change) - SeriesInsertion.__annotations__.keys():
        raise ModuleError("插入参数包含未知字段")
    for key in ("start", "end", "like", "new_id"):
        if not isinstance(change.get(key), str) or not change[key]:
            raise ModuleError(f"插入需要非空的 {key}")
    like, new_id = change["like"], _name(change["new_id"], "新模块 ID")
    if new_id in used or like not in instances:
        raise ModuleError(f"新 ID {new_id} 已占用或源实例 {like} 不存在")
    used.add(new_id)
    clone = deepcopy(instances[like])
    port_names = definitions[clone["definition"]]["ports"]
    if len(port_names) != 2:
        raise ModuleError(f"{like} 需要恰好两个公开端口才能串入")
    ports = change.get("ports")
    if ports is None:
        for index, ref in enumerate((change["end"], change["start"])):
            owner, _, port = ref.rpartition(".")
            if owner == like and port in port_names:
                other = next(p for p in port_names if p != port)
                ports = [port, other] if index == 0 else [other, port]
                break
    if not isinstance(ports, list) or len(ports) != 2 or not all(isinstance(p, str) for p in ports) or set(ports) != set(port_names):
        raise ModuleError(f"请用 ports 指定串入方向，可用端口为 {list(port_names)}")
    clone["id"] = new_id
    clone.pop("bindings", None)
    clone.pop("unconnected", None)
    style = clone.get("appearance", {})
    if "title" in style:
        style["title"] = re.sub(r"(?<![A-Za-z0-9])" + re.escape(like) + r"(?![A-Za-z0-9])",
                                lambda _: new_id, style["title"])
    return clone, ports


def _placements(tasks, raw, assembly):
    """Insert one strip per aligned row of cells, retaining all authored pin contacts."""
    cuts, offsets = {}, {}
    for change, clone, ports in tasks:
        if "at" in change:
            at = change["at"]
            if not isinstance(at, list) or len(at) != 2 or not all(type(x) in (int, float) and math.isfinite(x) for x in at):
                raise ModuleError("at 须为两个有限坐标")
            clone["at"] = list(at)
            continue
        like = change["like"]
        if not any(r.rpartition(".")[0] == like for r in (change["start"], change["end"])) or like not in assembly.frames:
            raise ModuleError("请用 at 指定新实例的位置，或选相邻的可见实例作为 like")
        a, b = [assembly.ports[f"{like}.{p}"] for p in ports]
        axis = max(range(2), key=lambda k: abs(a[k] - b[k]))
        if a[axis] == b[axis]:
            raise ModuleError("重合端口需要指定新实例位置 at")
        sign = 1 if b[axis] > a[axis] else -1
        if change["end"].rpartition(".")[0] == like:
            sign = -sign
        box = assembly.frames[like]
        edge = box[axis + (2 if sign > 0 else 0)]
        cut = (axis, sign, round(edge + sign * GRID / 2, 4))
        pitch = box[axis + 2] - box[axis] + AUTO_GAP
        cuts[cut] = max(cuts.get(cut, 0), pitch)
        offsets[clone["id"]] = cut

    def shifted(p):
        xy = list(p)
        for (axis, sign, edge), pitch in cuts.items():
            if (p[axis] - edge) * sign > 0:
                xy[axis] += sign * pitch
        return [round(v, 4) for v in xy]

    if cuts:
        transform_source_points(raw, shifted)
        for inst in raw["modules"]["instances"]:
            iid = inst["id"]
            if iid not in assembly.origins:
                continue
            at = assembly.origins[iid]
            frame = assembly.frames.get(iid)
            center = [(frame[k] + frame[k + 2]) / 2 for k in range(2)] if frame else at
            target = shifted(center)
            inst["at"] = [round(v + a - b, 4) for v, a, b in zip(at, target, center)]
    by_id = {i["id"]: i for i in raw["modules"]["instances"]}
    for change, clone, _ in tasks:
        if clone["id"] in offsets:
            cut = offsets[clone["id"]]
            axis, sign, _ = cut
            clone["at"] = list(by_id[change["like"]]["at"])
            clone["at"][axis] = round(clone["at"][axis] + sign * cuts[cut], 4)


def _check_split(before, after, assembly, tasks):
    # Short ONLY the new module ports in the measured result. The partition of
    # every old physical pin, including private module pins, must then match.
    keys = {pin: min([pin, *peers]) for pin, peers in after.items()}
    contracted = _UnionFind()
    def key(ref):
        return keys[assembly.port_refs.get(ref, ref)]

    for change, clone, ports in tasks:
        left, right = key(change["start"]), key(change["end"])
        if left == right or [left, right] != [key(clone["id"] + "." + p) for p in ports]:
            raise ModuleError(f"{clone['id']} 的两端未正确串接，请检查旁路或改选一段独立连线")
        source_prefix, new_prefix = change["like"] + "/", clone["id"] + "/"
        for pin, peers in before.items():
            if not pin.startswith(source_prefix):
                continue
            new_pin = new_prefix + pin[len(source_prefix):]
            expected = {new_prefix + p[len(source_prefix):] for p in peers if p.startswith(source_prefix)}
            actual = set(after[new_pin])
            internal = {p for p in actual if p.startswith(new_prefix)}
            if internal != expected or (key(new_pin) not in (left, right) and actual != internal):
                raise ModuleError(f"{clone['id']} 的内部接线与源实例不一致")
        contracted.union(left, right)
    groups = defaultdict(set)
    for pin in before:
        groups[contracted.find(keys[pin])].add(pin)
    if any(groups[contracted.find(keys[pin])] != {pin, *peers} for pin, peers in before.items()):
        raise ModuleError("串入会改变其他端点的连接，原候选已保留")


def insert(raw, profile, insertions):
    raw = deepcopy(raw)
    source = Layout.from_dict(raw)
    before, report, assembly = _nets(raw, profile)
    if not report.ok or not assembly:
        raise ModuleError("请先打开一个通过校验且含模块实例的电路工程")
    if "links" not in raw["modules"]:
        raw = upgrade_links(source).to_dict()
        source = Layout.from_dict(raw)
        _, _, assembly = _nets(raw, profile)
    old_arms = paper_arms.describe(raw, assembly, before)
    saved = raw.get("figure", {}).get("compositions", [])
    old_chb = (paper_chb.describe(raw, assembly, before)
               if any(p["kind"] in CHB_KINDS for c in saved for p in c["subfigures"]) else None)
    spec = raw["modules"]
    instances = {i["id"]: i for i in spec["instances"]}
    used = instances.keys() | {e.id for e in source.elements} | {p["id"] for p in spec.get("parts", [])}
    each_arm = insertions == "each_arm"
    if each_arm:
        insertions = _arm_insertions(old_arms, set(used))
    if not isinstance(insertions, list) or not insertions:
        raise ModuleError("请选择 each_arm 或提供至少一组串入端口")
    definitions = _definitions(spec)
    tasks = [(c, *_clone(c, instances, definitions, used)) for c in insertions]
    targets = {c[k] for c, _, _ in tasks for k in ("start", "end")}
    if each_arm:
        targets = set(assembly.ports)
    contacts, wires, _ = _wire_contacts(source, assembly.view, assembly.ports,
                                        _provisional_nets(source), only=targets)
    links = spec.setdefault("links", [])
    for pair in contacts:
        if pair not in links and pair[::-1] not in links:
            links.append(pair)
    raw["wires"] = [[list(p) for p in w] for w in wires]
    added = []
    for change, clone, ports in tasks:
        start, end = change["start"], change["end"]
        hits = [pair for pair in links if set(pair) == {start, end}]
        if len(hits) != 1:
            raise ModuleError(f"{start} 与 {end} 之间需要一条直接连接，请选择实际相邻的端口")
        links.remove(hits[0])
        _drop_routes(spec, hits)
        added.extend([[start, clone["id"] + "." + ports[0]], [clone["id"] + "." + ports[1], end]])
    _placements(tasks, raw, assembly)
    links.extend(added)
    for _, clone, _ in tasks:
        spec["instances"].append(clone)
        if "module_authoring" in raw:
            raw["module_authoring"]["terminals"].extend(
                f"{clone['id']}/{ref.rsplit('.', 1)[0]}" for ref in definitions[clone["definition"]]["ports"].values())
    _sync_unconnected(spec, joined=[ref for pair in [*contacts, *added] for ref in pair])
    if "electrical" in raw:
        from .electrical import synchronize
        raw["electrical"] = synchronize(Layout.from_dict(raw), profile)
    after, report, assembly = _nets(raw, profile)
    if not assembly or not report.ok:
        raise ModuleError("串入后的图纸未通过校验，可用 at 调整位置：" + "；".join(i.message for i in report.errors[:6]))
    _check_split(before, after, assembly, tasks)
    updated = []
    changes = {}
    if old_arms and (arms := paper_arms.describe(raw, assembly, after)):
        changes.update({(kind, old_arms["signature"]): arms["signature"] for kind in ARM_KINDS})
    if old_chb and (chb := paper_chb.describe(raw, assembly, after)):
        changes.update({(kind, old_chb.signature): chb.signature for kind in CHB_KINDS})
    for comp in saved:
        for panel in comp["subfigures"]:
            signature = changes.get((panel["kind"], panel.get("connection_signature")))
            if signature:
                panel["connection_signature"] = signature
                if comp["id"] not in updated:
                    updated.append(comp["id"])
    return raw, {"inserted": [clone["id"] for _, clone, _ in tasks], "links_added": added,
                 "updated_compositions": updated,
                 "authored_annotations": [{"index": i, "text": a["text"]} for i, a in enumerate(raw.get("annotations", [])) if a.get("text")]}
