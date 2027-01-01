"""Plan and inspect a small number of real publication candidates through AgentWorkspace."""
from copy import deepcopy

from .figure_candidates import verify
from .figure_style import PAPER_HEIGHT_CM, paper_profile
from .paper_stages import caption, language as select_language
from .paper_panels import PALETTES, SURFACES, palette as swatches
from .profiles import get_profile

# The images in assets/ are native exports, not external papers. Their gates,
# net names, choice of representative and colours are never layout inputs.
REFERENCES = {
    "interfaces": {
        "use": "多个同类模块有共用端口和独立支路",
        "learn": "并联时前层展开，后层各一个块。串联逐级展开，独立电源随对应级分区。重复的 SM 等子单元可以共用一张详图。",
        "avoid": "同名、相似、参数相同均不足以合并端口。以编译后的实际接线为准。"},
    "phases": {
        "use": "多相、多单元且共享变换级",
        "learn": "前层展开一相，后层保留各自输入与输出，共用级在框外只出现一次。",
        "avoid": "不能把不同支路、独有的保护器件或不同拓扑藏在背面。"},
    "feedback": {
        "use": "有实际控制器绑定，需要说明采样与驱动",
        "learn": "测量用虚线，驱动用实线，符号对应真实端点，下图再展开控制器。",
        "avoid": "未绑定时不推测驱动关系，复杂环路改用接口图。"},
    "power": {
        "use": "功率级与负载的工作原理",
        "learn": "主回路优先，保留极性、端点、隔离和跨线。多级结构才需要继续细分区域。",
        "avoid": "不要仅为填色而添加框或缩小字号。"},
}

# At double-column scale 9 pt leaves room for 6 pt subscripts. The extra ink
# keeps a 0.5 pt line legible when a panel is fitted at slightly below 1:1.
PAPER_TYPE = {"font_pt": 9.0, "line_pt": .62}
# A comparison is a choice between two readable compositions, not a sweep.
OPTION_COUNT = 2


def reference_for(table):
    if table.get("modules"):
        return "interfaces"
    return "feedback" if table.get("closed_loop") else "power"


def _controller_height(table, profile, path, panel, surface):
    """Measure the projected controller using the same profile as the renderer."""
    from .control.check import check, extent
    from .figure_composition import CAPTION_ALLOWANCE_CM, source_table
    from .paper_panels import EDGE

    control, _ = source_table(table, path, panel, profile, surface=surface)
    prof = paper_profile(get_profile(control.get("profile") or profile), control)
    report = check(control, prof)
    if not report.ok:
        raise ValueError("控制子图校验未通过 " + " · ".join(report.errors))
    box = extent(report.diagram, report.geometry, prof)
    return box.y1 - box.y0 + CAPTION_ALLOWANCE_CM + (EDGE if surface else 0)


def _custom(table, profile, path, mode, lang, surface="frosted"):
    from .ai.nudge import fit_candidate_labels
    from .paper_views import _store_page
    from . import paper_paths
    candidate = deepcopy(table)
    candidate["profile"] = profile
    fig = candidate.setdefault("figure", {})
    for key, value in PAPER_TYPE.items():
        fig.setdefault(key, value)
    if not candidate.get("modules"):
        candidate = fit_candidate_labels(candidate, paper_profile(get_profile(profile), candidate)) or candidate
    comps = candidate.setdefault("figure", {}).setdefault("compositions", [])
    power = {"kind": "circuit", "caption": caption("circuit", lang)}
    panels = [power]
    evidence = {}
    if mode in ("linked", "control"):
        if not table.get("closed_loop"):
            raise ValueError("没有实际绑定的控制器，请先核实采样和驱动")
        if mode == "linked":
            info = paper_paths.bindings(candidate, path, profile)
            proof = {"kind": "loop_paths", "connection_signature": info["signature"]}
            _, form = paper_paths.project(candidate, path, proof, profile, info, surface=surface)
            proof["caption"] = ("采样与驱动" if lang == "zh" else "Feedback and gate signals")
            evidence = dict(info, layout=form)
            panels = [proof] if form == "overlay" else [power, proof]
        panels.append({"kind": "control", "caption": caption("control", lang), "paper_labels": True})
    notes = {"signals": evidence} if evidence else {}
    # A controller taller than the entire paper budget gets a separate
    # width-fitted proof. Keep its actual height warning and every control link.
    tall = False
    if panels[-1]["kind"] == "control":
        height = _controller_height(candidate, profile, path, panels[-1], surface)
        tall = height > PAPER_HEIGHT_CM
        if tall:
            notes["controller_height_cm"] = height
    split = tall or evidence.get("layout") == "interfaces"
    pages = [panels[:-1], panels[-1:]] if split else [panels]
    ids = []
    for i, group in enumerate(pages):
        attachment = tall and i == 1
        page = _store_page(comps, "paper-"+mode+("-controller" if i else ""), group,
                           preset="vertical" if attachment else "paper", fit_content=not attachment,
                           gap_mm=1, surface=surface)
        ids.append(page["id"])
    return candidate, ids, notes


def _ordered_modes(raw, purpose):
    modular = bool(raw.get("modules"))
    if purpose == "control":
        return ["linked", "control"]
    if purpose == "structure":
        return ["structure"]
    if purpose == "auto" and raw.get("closed_loop"):
        return ["linked", "control", "auto", "clean"]
    return ["layers", "auto", "overview", "clean"] if modular else ["auto", "clean"]


def _power_type(draft, page, profile):
    """Leave room for the backing card on a standalone power proof."""
    from .layout import Layout
    from .validate import check
    panels = page["subfigures"]
    if (len(panels) != 1 or panels[0]["kind"] != "circuit" or panels[0].get("source")
            or "font_pt" in draft["figure"] or "font_pt" in panels[0] or draft.get("modules")):
        return
    prof = get_profile(profile)
    # The surface consumes width. Use the same type as the other paper
    # captions, without changing the project font or any stored drawing.
    if prof.font_pt < 8.5:
        larger = paper_profile(prof, {"figure": {**draft["figure"], "font_pt": 8.5}})
        if check(Layout.from_dict(draft), larger).ok:
            panels[0]["font_pt"] = 8.5
            page["font_pt"] = max(8.5, page.get("font_pt", 8))


def _plan(workspace, source_id, mode, profile, lang, surface, slanted_bus=False):
    source = workspace._get(source_id)
    raw = source.table
    path = source.source_path or source.base_dir/"drawing.json"
    if mode in ("linked", "control", "clean"):
        draft, ids, notes = _custom(raw, profile, path, mode, lang, surface)
        proposal = workspace.create_candidate(draft, profile=profile, base_candidate_id=source_id)
    else:
        proposal = workspace.compose_paper_view(source_id, mode, profile=profile, language=lang)
        ids = proposal["composition_ids"]
        # An existing manual composition can be identical to a planner's
        # default. Add the print finish as a new page in that case, leaving
        # the user's saved content untouched.
        from .paper_views import _save_page
        draft = deepcopy(workspace._get(proposal["candidate_id"]).table)
        saved = draft["figure"]["compositions"]
        # Restyle only auto-generated stage frames, never author regions.
        if not raw.get("regions"):
            shades = swatches(surface)["zones"]
            for index, region in enumerate(draft.get("regions", [])):
                if region.get("id", "").startswith("paper-stage-"):
                    region.update(corner_radius=.15, shadow=True, border="none", fill=shades[index % len(shades)])
        originals = {p["id"] for p in raw.get("figure", {}).get("compositions", [])}
        has_taps = False
        for i, key in enumerate(ids):
            page = next(c for c in saved if c["id"] == key)
            fresh = deepcopy(page)
            fresh["surface"] = surface
            if mode == "auto" and raw.get("closed_loop") and key not in originals:
                _power_type(draft, fresh, profile)
            if slanted_bus:
                for panel in fresh["subfigures"]:
                    if panel["kind"] == "phase_system":
                        panel["slanted_bus"] = True
                        has_taps = True
                    elif panel["kind"] == "module_layers" and panel.get("expand_front"):
                        has_taps = bool(proposal["presentation"].get("slanted_nets"))
            if fresh != page:
                if key in originals:
                    fresh.pop("id")
                    ids[i] = _save_page(saved, "paper-"+mode, fresh)["id"]
                else:
                    page.update(fresh)
        if slanted_bus and not has_taps:
            raise ValueError("未识别出经接线核对的多相共用输出，不能使用斜母线")
        if draft != workspace._get(proposal["candidate_id"]).table:
            proposal = {**proposal, **workspace.create_candidate(draft, profile=profile, base_candidate_id=source_id)}
        notes = {k: proposal[k] for k in ("presentation", "notes", "stages", "groups", "oversized_panels")
                 if proposal.get(k)}
    candidate = workspace._get(proposal["candidate_id"])
    # 'profile' is an output format, not a circuit change.
    before = dict(raw, profile=profile)
    after = dict(candidate.table, profile=profile)
    check = verify(before, after, source.profile, profile)
    if not all(check["guard"][k] for k in ("electrical", "parameters", "bindings")):
        raise ValueError("视图未通过原工程的连接、参数或绑定核对，已排除")
    if check["errors"]:
        from .agent_tools import _error_summary
        errors = [f"{e['code']} {e['message']}" for e in check["errors"]]
        raise ValueError("候选图校验未通过，已排除。" + _error_summary({"errors": errors}))
    return {"candidate_id": proposal["candidate_id"], "mode": mode, "composition_ids": ids,
            "verified": ["pin_groups", "parameters", "bindings"], "evidence": notes}


def _exports(workspace, option, mono):
    pages = []
    for comp in option["composition_ids"]:
        result = workspace.render_candidate(option["candidate_id"], ["pdf", "svg", "png"], comp, mono=mono)
        pages.append({key: result[key] for key in ("composition_id", "files", "print_checks", "status",
                                                "status_of", "skipped_frames") if key in result})
    return pages


def _issues(option):
    checks = [c for page in option["pages"] for c in page.get("print_checks", []) if c["status"] != "pass"]
    unmapped = option["evidence"].get("signals", {}).get("unmapped", [])
    return list(dict.fromkeys([c["label"]+" "+c["value"] for c in checks]+[x["reason"] for x in unmapped]))


def _print_fit(option):
    """Worst fraction of a print target across all pages, using unrounded measurements."""
    fit = 1.0
    for page in option["pages"]:
        for row in page.get("print_checks", []):
            if row["status"] != "warn":
                continue
            if row.get("measured_cm") and row.get("limit_cm"):
                fit = min(fit, row["limit_cm"] / row["measured_cm"])
            for field, limit in (("measured_pt", "limit_pt"), ("script_pt", "script_limit_pt")):
                if row.get(field) is not None and row.get(limit):
                    fit = min(fit, row[field] / row[limit])
    # If pdfinfo is unavailable the controller is still a long-form proof.
    if option["evidence"].get("controller_height_cm"):
        fit = min(fit, PAPER_HEIGHT_CM / option["evidence"]["controller_height_cm"])
    return fit


def preview(workspace, candidate_id, purpose, profile, language, compare, mono, palette, slanted_bus=False, *,
            include_references=True):
    """Export on copies. Preserve failed alternatives and never silently replace an explicit request."""
    if palette not in SURFACES:
        raise ValueError("palette 请选择 duo、blue、teal、coral 或 cream")
    if purpose not in ("auto", "power", "structure", "control"):
        raise ValueError("purpose 请选择 auto、power、structure 或 control")
    if type(slanted_bus) is not bool or slanted_bus and purpose not in ("auto", "power"):
        raise ValueError("slanted_bus 需要布尔值且只用于多相功率图")
    if slanted_bus:
        purpose = "power"
    source = workspace._get(candidate_id)
    if source.kind != "circuit":
        raise ValueError("请打开主电路工程。独立控制图请使用 apply_paper_look 和 render_candidate。")
    table = source.table
    profile = get_profile(profile or table.get("profile") or "ieee-double").name
    lang = select_language(table, language)
    available, declined = [], []
    modes = _ordered_modes(table, purpose)
    if slanted_bus:
        modes = [m for m in modes if m in ("layers", "auto")]
    for mode in modes:
        try:
            if mode == "auto" and any((o["evidence"].get("presentation") or {}).get("expand_front")
                                      for o in available):
                # Compare with the full circuit, without redundant detail sheets.
                continue
            option = _plan(workspace, candidate_id, mode, profile, lang, SURFACES[palette], slanted_bus)
            option["pages"] = _exports(workspace, option, False)
            option["review"] = _issues(option)
            if option["evidence"].get("controller_height_cm"):
                option["review"].append("控制图超出论文图高，已另存完整长图，投稿前请分组排版")
            if table.get("closed_loop") and purpose in ("auto", "control") and mode != "linked":
                option["review"].append("未画出采样与驱动连线" if mode == "control" else "仅功率图，未包含闭环控制")
            images = [p["files"]["png"]["sha256"] for p in option["pages"]]
            if any(images == [p["files"]["png"]["sha256"] for p in other["pages"]] for other in available):
                continue
            option["project"] = workspace.save_candidate(option["candidate_id"])["path"]
            available.append(option)
            if not compare and not option["review"]:
                break
            if len(available) >= OPTION_COUNT:
                # Two shrunken loop views must not exhaust the comparison
                # before we can measure the standalone power circuit.
                if not (purpose == "auto" and mode == "control"
                        and all(_print_fit(o) < 1 for o in available)):
                    break
        except ValueError as exc:
            declined.append({"mode": mode, "reason": str(exc)})
    if not available:
        raise ValueError("无法生成所需视图。" + " · ".join(r["reason"] for r in declined))
    # Compare physical legibility before using coverage as a tie-breaker.
    # Explicit control requests never include a power-only candidate.
    def priority(option):
        if table.get("closed_loop") and purpose in ("auto", "control"):
            coverage = {"linked": 0, "control": 1}.get(option["mode"], 2)
        else:
            coverage = 0
        # A system overview alone omits the live device details. Prefer
        # a complete power view over it whenever both need review.
        return -_print_fit(option), coverage, bool(option["review"]), option["mode"] == "overview", len(option["review"])
    available = sorted(available, key=priority)[:OPTION_COUNT]
    preferred = available[0]
    if mono:
        preferred["monochrome"] = _exports(workspace, preferred, True)
        extra = _issues(dict(preferred, pages=preferred["monochrome"]))
        preferred["review"].extend("黑白图 "+x for x in extra if x not in preferred["review"])
    guidance = {}
    if include_references:
        topic = reference_for(table)
        if preferred["mode"] == "linked":
            topic = "feedback"
        elif (preferred["evidence"].get("presentation") or {}).get("phases"):
            topic = "phases"
        colors = PALETTES[palette]
        guidance = {"palette_sources": colors.get("sources", [colors["url"]] if "url" in colors else []),
                    "palette_source": colors.get("url"), "reference": {"topic": topic, **REFERENCES[topic]}}
    return {"source": candidate_id, "purpose": purpose, "profile": profile, "palette": palette, "slanted_bus": slanted_bus,
            "recommended": preferred["mode"], "options": available, "declined": declined, **guidance,
            "next": "按图页查看彩色和黑白预览。对照实际端口复核接线和标注，处理 review 中的问题。"
                    "保留原工程，用候选 ID 调整并重新导出。"}
