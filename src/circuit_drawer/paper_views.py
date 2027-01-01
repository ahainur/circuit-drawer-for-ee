"""Plan editable publication views from the checked circuit and its live module sheets."""
from collections import defaultdict
from copy import deepcopy
import json

from .figure_candidates import _nets
from .figure_composition import CAPTION_ALLOWANCE_CM, panel_caption, paper_rows, validate_compositions
from .figure_style import PAPER_HEIGHT_CM, PAPER_LAYOUT_VERSION, paper_profile
from .layout import Layout
from .modules import _definitions, _merge
from .profiles import get_profile
from .validate import check, extent
from . import paper_arms, paper_branches, paper_chb, paper_overview, paper_parallel, paper_phase_system
from .paper_wiring import refine_paper_geometry


def _store_page(saved, stem, panels, *, fit_content=False, preset="paper", gap_mm=2, surface=None):
    comp = {"preset": preset, "gap_mm": gap_mm, "align": "content" if fit_content else "width",
            "caption_position": "below", "font_pt": 8.5 if fit_content else 8, "subfigures": panels}
    if surface:
        comp["surface"] = surface
    return _save_page(saved, stem, comp)


def _save_page(saved, stem, comp):
    # Generator diagnostics describe the same page when it is composed again.
    content = {k: v for k, v in comp.items() if k != "skipped_frames"}
    for old in saved:
        if {k: v for k, v in old.items() if k not in ("id", "skipped_frames")} == content:
            if "skipped_frames" in comp:
                old["skipped_frames"] = comp["skipped_frames"]
            return old
    used = {c["id"] for c in saved}
    suffix, identifier = 1, stem
    while identifier in used:
        suffix += 1
        identifier = f"{stem}-{suffix}"
    comp["id"] = identifier
    validate_compositions([comp])
    saved.append(comp)
    return comp


def _page_height(sizes, width):
    # Leave room for the native captions and the 2 mm inter-row gap.
    gap = .2
    height = -gap
    for row in paper_rows(sizes, width, gap):
        scale = min(1., (width-gap*(len(row)-1))/sum(sizes[i][0] for i in row))
        height += max(sizes[i][1] for i in row)*scale + CAPTION_ALLOWANCE_CM + gap
    return height


def compose(raw, profile, path, *, intent="auto", focus_instance=None, ripple_rail=None, language=None, prefer_front=False):
    """Return an ordinary saved composition on a copy of the electrical drawing.

    language (zh/en) sets captions and automatic stage titles; by default it follows the
    drawing's own text."""
    from .paper_stages import caption, language as drawing_language, stage_frames, record_skipped_frames
    lang = drawing_language(raw, language)
    if intent not in ("auto", "overview", "branches", "principle", "structure", "layers"):
        raise ValueError("intent must be auto, overview, branches, principle, structure or layers")
    if ripple_rail is not None and (ripple_rail not in ("input", "output") or intent != "principle"):
        raise ValueError("ripple_rail 仅用于原理图，取 input 或 output")
    if raw.get("kind") == "control":
        raise ValueError("自动论文图需要电路工程")
    table = deepcopy(raw)
    checked = _nets(table, profile)
    straightened, anchored = [], []
    original_nets, original_report, original_assembly = checked
    system = (paper_phase_system.describe(table, original_assembly, original_nets)
              if original_report.ok and intent in ("auto", "principle") and not focus_instance else None)
    if original_report.ok and not original_assembly and not focus_instance and intent in ("auto", "principle", "structure"):
        pair = paper_parallel.identify(table, original_report.nets)
        if pair:
            return _parallel_page(table, profile, path, intent, pair, checked, ripple_rail)
        if intent == "auto":
            from .closed_loop_figure import plan
            proposal = plan(table, profile, path, "power", language=lang)
            if "table" in proposal:
                from .figure_composition import sources
                drawing = proposal["table"]
                drawing["profile"] = get_profile(profile).name
                page = dict(proposal["composition"])
                page.pop("id")
                comp = _save_page(drawing.setdefault("figure", {}).setdefault("compositions", []),
                                  "phase-power", page)
                _, status = sources(drawing, profile, path, comp)
                return {"table": drawing, "composition": comp, "composition_id": comp["id"],
                        "composition_ids": [comp["id"]], "sources": status, "evidence": proposal["evidence"],
                        "presentation": {"family": "three_phase", "purpose": "power"},
                        "groups": [], "branch_connections": [], "arm_connections": None, "bus_overview": None,
                        "straightened_wires": [], "anchored_ratios": [], "oversized_panels": [], "notes": []}
    if ripple_rail and original_report.ok:
        raise ValueError("此工程未识别出可从两相电感电流核对该侧纹波的功率级")
    if system:
        return _phase_page(table, profile, path, system, checked)
    cascade = (paper_chb.describe(table, original_assembly, original_nets)
               if original_report.ok and intent in ("auto", "principle", "structure") else None)
    layers = None
    if intent == "layers" and (focus_instance or not original_assembly):
        raise ValueError("层叠总览需要多模块工程且不能指定局部实例")
    if intent == "layers" or (intent == "structure" and original_assembly and not cascade and not focus_instance):
        from . import paper_layers
        layers = paper_layers.describe(table, checked, front=prefer_front and intent == "layers")
        cascade = None
    if original_report.ok and intent in ("principle", "structure") and not cascade and not layers:
        raise ValueError("此工程尚无可验证的专用原理图或结构框图。可选 auto 查看当前工程的原生论文组合。")
    if intent != "branches" and not cascade and not layers:
        checked, straightened, anchored = refine_paper_geometry(
            table, profile, checked, focus_instance=focus_instance, anchor_ratios=True)
    nets, report, assembly = checked
    if not report.ok:
        raise ValueError("电路校验未通过 " + " · ".join(i.message for i in report.errors))
    stages = None
    if intent in ("auto", "overview") and not cascade and not focus_instance and not assembly:
        # Frame each stage found from the DC buses; author-made regions take priority.
        if table.get("regions"):
            stages = {"status": "kept", "reason": "保留原有分区"}
        else:
            # The parts may move as whole columns so neighbouring frames share one gap.
            table, regions, stages = stage_frames(table, profile, lang)
            if regions:
                table["regions"] = regions
                checked = _nets(table, profile)
                nets, report, assembly = checked
    spec = table.get("modules", {})
    prof = paper_profile(get_profile(profile), table)
    width = prof.width_cm - 2*prof.margin_mm/10
    height = PAPER_HEIGHT_CM
    if width <= 0:
        raise ValueError("当前页边距超过纸面宽度")
    main_box = extent(assembly.view if assembly else Layout.from_dict(table), report.scale, prof)
    if main_box is None:
        raise ValueError("当前图纸为空")
    main_size = (main_box.x1-main_box.x0, main_box.y1-main_box.y0)
    instances = spec.get("instances", [])
    by_id = {i["id"]: i for i in instances}
    if focus_instance is not None and focus_instance not in by_id:
        raise ValueError(f"工程中找不到模块实例 {focus_instance}")
    families = defaultdict(list)
    for inst in instances:
        families[inst["definition"]].append(inst)
    definitions = _definitions(spec) if instances else {}
    details, branches, groups, connections = [], [], [], []
    detail_sheets, projections, notes = {}, {}, []
    for name, family in families.items():
        ids = [i["id"] for i in family]
        definition = definitions[name]
        if not definition["layout"]["elements"]:
            continue
        representative = focus_instance if focus_instance in ids else ids[0]
        variants = {json.dumps(_merge(definition.get("defaults", {}), i.get("overrides", {})),
                               sort_keys=True) for i in family}
        groups.append({"definition": name, "instances": ids, "representative": representative,
                       "parameter_variants": len(variants)})
        if focus_instance and focus_instance not in ids:
            continue
        detail_key = json.dumps([definition["layout"], definition["ports"], sorted(variants)], sort_keys=True)
        groups[-1]["detail_instance"] = detail_sheets.setdefault(detail_key, representative)
        if detail_sheets[detail_key] == representative:
            details.append({"kind": "detail", "instance": representative, "paper_labels": True})
        if not cascade and not layers and len(ids) > 1 and intent != "overview":
            rows = paper_branches.describe(table, ids, assembly, nets)
            if rows:
                panel = {"kind": "branches", "instances": ids, "connection_signature": rows["signature"],
                         "caption": "Branch connections (" + ", ".join(ids) + ")"}
                try:
                    projections[panel["caption"]] = paper_branches.project(table, panel, profile, checked)
                except ValueError as exc:
                    notes.append(f"{name}: {exc}")
                    continue
                connections.extend(rows["connections"])
                branches.append(panel)
    if intent == "branches" and not branches:
        raise ValueError(" · ".join(["当前实例组中未找到可逐一校验的端口电感或电容支路", *notes]))
    overview = {"kind": "circuit", "caption": caption("overview", lang)}
    overview_data = None
    arm_data = paper_arms.describe(table, assembly, nets) if not cascade and not layers and intent != "branches" else None
    arm_panels = []
    if arm_data:
        witness = {"connection_signature": arm_data["signature"]}
        panels = [{"kind": "arm_overview", "caption": "Six arms and star-connected load", **witness}]
        if intent == "auto" or focus_instance:
            selected = focus_instance or arm_data["phases"][0]["upper"][0].owner
            _, side, cells = paper_arms.representative(arm_data, selected)
            panels.append({"kind": "arm_detail", "layout_version": PAPER_LAYOUT_VERSION,
                           "instance": selected, **witness,
                           "caption": f"{side.title()} arm (" + ", ".join(c.owner for c in cells) + ")"})
        try:
            for panel in panels:
                projections[panel["caption"]] = paper_arms.project(table, panel, profile, checked)
            overview, *arm_panels = panels
            if arm_panels:
                # Trace the expanded cell to the arm on the same publication.
                group = next(g for g in groups if selected in g["instances"])
                group["representative"] = group["detail_instance"] = selected
                details = [{"kind": "detail", "instance": selected, "paper_labels": True}]
        except ValueError as exc:
            notes.append(str(exc))
            arm_data = None
    if not cascade and not layers and not arm_data and intent != "branches" and _page_height([main_size], width) > height and assembly:
        overview_data = paper_overview.bus_groups(table, assembly, nets)
        if overview_data:
            caption = "Module groups and shared buses"
            try:
                projections[caption] = paper_overview.project(table, profile, checked)
                overview = {"kind": "module_overview", "caption": caption}
            except ValueError as exc:
                notes.append(str(exc))
                overview_data = None
    panels = [] if intent == "branches" else [overview, *arm_panels]
    if intent == "auto" or intent == "branches":
        panels.extend(branches)
    if intent == "auto" or (intent == "overview" and focus_instance):
        panels.extend(details)
    presentation = None
    if layers:
        overview = {"kind": "module_layers", "connection_signature": layers["signature"],
                    "caption": "模块端口与共用母线" if lang == "zh" else "Module interfaces and shared rails"}
        if intent == "layers" and prefer_front:
            expanded = dict(overview, expand_front=True, layout_version=PAPER_LAYOUT_VERSION,
                            caption=caption("circuit", lang))
            try:
                projections[expanded["caption"]] = paper_layers.project(table, expanded, profile, checked)
            except ValueError as exc:
                if not any(g["shared"] for g in layers["groups"]):
                    raise ValueError(f"没有可共用的母线，串联关系也无法展开。{exc}") from exc
                notes.append(f"保留接口与独立详图。{exc}")
            else:
                overview = expanded
        if not overview.get("expand_front"):
            projections[overview["caption"]] = paper_layers.project(table, overview, profile, checked)
        panels = [overview]
        if intent == "layers" and not overview.get("expand_front"):
            panels.extend(details)
        presentation = {"family": "module_layers", "rails": layers["names"],
                        "groups": layers["groups"], "expand_front": overview.get("expand_front", False)}
        if overview.get("expand_front"):
            from .geometry import is_diagonal, stacked_port_segment
            scene = Layout.from_dict(projections[overview["caption"]])
            taps = {e.pins["p"]: scene.netlist[e.id+".p"] for e in scene.elements
                    if e.kind == "port" and e.opts.get("bare")}
            presentation["layout"] = ("separate_series" if not any(g["shared"] for g in layers["groups"])
                                      else "expanded_stack")
            presentation["slanted_nets"] = sorted({taps[a] for w in scene.wires for a, b in zip(w, w[1:])
                                                  if is_diagonal(a, b) and stacked_port_segment(scene, a, b)})
    if cascade:
        purpose = "structure" if intent == "structure" else "principle"
        caption = "Cascaded H-bridge " + ("interfaces" if purpose == "structure" else "power circuit")
        overview = {"kind": "chb_" + purpose, "caption": caption, "connection_signature": cascade.signature}
        projections[caption] = paper_chb.project(table, overview, profile, checked)
        panels = [overview, *(details if focus_instance else [])]
        presentation = cascade.presentation(purpose)
    table["profile"] = prof.name
    saved = table.setdefault("figure", {}).setdefault("compositions", [])
    pages, page, sizes, oversized = [], [], [], []
    for panel in panels:
        size = main_size
        if panel["kind"] != "circuit":
            if panel.get("caption") in projections:
                lay = Layout.from_dict(projections[panel["caption"]])
            else:
                from .modules import instance_detail
                lay = instance_detail(spec, panel["instance"], paper_labels=panel["paper_labels"], prof=prof)
            rep = check(lay, prof)
            if not rep.ok:
                raise ValueError("论文子图校验未通过 " + " · ".join(i.message for i in rep.errors))
            box = extent(lay, rep.scale, prof)
            size = (box.x1-box.x0, box.y1-box.y0)
        if _page_height([size], width) > height:
            oversized.append(panel)
            continue
        if page and (len(page) == 26 or _page_height(sizes + [size], width) > height):
            pages.append(page)
            page, sizes = [], []
        page.append(panel)
        sizes.append(size)
    if page:
        pages.append(page)
    pages.extend([panel] for panel in oversized)
    if overview in oversized:
        pages.remove([overview])
        pages.insert(0, [overview])
    views = [_store_page(saved, "paper-"+intent if not i else f"paper-{intent}-p{i+1}", group,
                         fit_content=cascade is not None or layers is not None, surface="frosted" if layers else None)
             for i, group in enumerate(pages)]
    comp = views[0]
    for view in views:
        record_skipped_frames(view, stages)
    statuses = [{"index": i, "kind": p["kind"], "source": p.get("instance") or ", ".join(p.get("instances", [])) or str(path),
                 "status": "current", "note": "当前工程已校验"} for i, p in enumerate(comp["subfigures"])]
    return {"table": table, "composition": comp, "composition_id": comp["id"],
            "composition_ids": [c["id"] for c in views], "groups": groups, "bus_overview": overview_data,
            "branch_connections": connections, "arm_connections": arm_data, "sources": statuses,
            "presentation": presentation, "stages": stages,
            "straightened_wires": straightened, "anchored_ratios": anchored,
            "oversized_panels": [panel_caption(table, p) for p in oversized], "notes": notes}


def _parallel_page(table, profile, path, intent, pair, checked, ripple_rail):
    from .figure_composition import sources
    table, note = paper_parallel.rearrange(table, pair, profile, checked)
    table["profile"] = get_profile(profile).name
    panels = [{"kind": "circuit", "caption": "Two-phase power stage"}]
    presentation = {"family": "parallel_branches", "purpose": intent, "rearranged": note is None,
                    "phase_devices": [{role: key for role, (key, _) in leg.items()} for leg in pair.legs]}
    if intent == "principle":
        panel, evidence = paper_parallel.operating_panel(table, pair, path, ripple_rail)
        if panel["kind"] == "modes":
            panels = [panel]  # Each conduction state already contains the complete circuit.
        else:
            panels.append(panel)
        if evidence:
            presentation["current_ripple"] = evidence
    # Capture the wave/mode signature before deduplicating a saved composition.
    bound, status = sources(table, profile, path, {"id": "probe", "subfigures": panels}, capture=True)
    unavailable = [s["note"] for s in status if s["status"] not in ("current", "external", "unaccepted")]
    if unavailable:
        raise ValueError(" · ".join(unavailable))
    notes = [note] if note else []
    notes.extend(s["note"] for s in status if s["status"] in ("external", "unaccepted"))
    saved = table.setdefault("figure", {}).setdefault("compositions", [])
    comp = _store_page(saved, "paper-" + intent, bound["subfigures"], fit_content=True)
    return {"table": table, "composition": comp, "composition_id": comp["id"],
            "composition_ids": [comp["id"]], "sources": status, "groups": [],
            "bus_overview": None, "arm_connections": None, "branch_connections": [],
            "presentation": presentation,
            "straightened_wires": [], "anchored_ratios": [], "oversized_panels": [], "notes": notes}


def _phase_page(table, profile, path, system, checked):
    from .figure_composition import sources, source_table
    figure = table.setdefault("figure", {})
    # Size actual mathematical scripts for the composed double column, keeping the
    # paper styling separate from the coordinates and parameters of all device sheets.
    figure.setdefault("font_pt", 9.5)
    figure.setdefault("line_pt", .65)
    table["profile"] = get_profile(profile).name
    cell = system.strings[system.phases[0]][0][0]
    panels = [{"kind": "phase_system", "caption": "Power circuit (phase "+system.phases[0]+" expanded)",
               "connection_signature": system.signature, "layout_version": PAPER_LAYOUT_VERSION},
              {"kind": "detail", "instance": cell, "paper_labels": True, "caption": system.cell_title+" cell"},
              {"kind": "detail", "instance": system.stage, "paper_labels": True, "caption": system.stage_title}]
    prof = paper_profile(get_profile(profile), table)
    width = prof.width_cm-2*prof.margin_mm/10
    sizes = []
    for panel in panels:
        detail = (paper_phase_system.project(table, panel, profile, checked) if panel["kind"] == "phase_system"
                  else source_table(table, path, panel, profile)[0])
        lay = Layout.from_dict(detail)
        rep = check(lay, prof)
        box = extent(lay, rep.scale, prof)
        sizes.append((box.x1-box.x0, box.y1-box.y0))
    # Leave room for the two captions plus TeX leading. Allocate the device row by its
    # natural widths; reduce wire spacing in the projections before scaling any printed ink.
    # The typeset ink and line leading can extend beyond the geometric estimate.
    detail_height = max(.5, PAPER_HEIGHT_CM-sizes[0][1]-2*CAPTION_ALLOWANCE_CM-.90)
    for panel, (w, _) in zip(panels[1:], sizes[1:]):
        panel["layout_version"] = PAPER_LAYOUT_VERSION
        panel["fit_cm"] = [round((width-.45)*w/sum(s[0] for s in sizes[1:]), 3), round(detail_height, 3)]
    current = _store_page(figure.setdefault("compositions", []), "phase-power-circuit", panels,
                          fit_content=True, preset="main_plus_two", gap_mm=1, surface="frosted")
    # Measure the independent paper graph before returning an adoptable candidate.
    _, status = sources(table, profile, path, current)
    if any(s["status"] != "current" for s in status):
        raise ValueError("整机图来源已改变，请重新生成")
    return {"table": table, "composition": current, "composition_id": current["id"],
            "composition_ids": [current["id"]], "presentation": system.presentation(), "sources": status,
            "groups": [], "bus_overview": None, "arm_connections": None, "branch_connections": [],
            "straightened_wires": [], "anchored_ratios": [], "oversized_panels": [], "notes": []}
