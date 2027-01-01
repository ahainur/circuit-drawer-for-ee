"""Task guidance and source selection for the local MCP server.

The server receives tool arguments, not the conversation. The caller chooses
the smallest scope that covers the request on each turn. Scopes neither change
permissions nor add state to a candidate, a workspace or a design review.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .agent_tools import AgentWorkspace


def task_scopes() -> dict:
    """Examples for discovery. All tools remain available across task changes."""
    return {
        "light": {
            "when": "One drawing, edit, simulation or saved waveform reading",
            "tools": ["render_candidate", "simulate_candidate", "measure_waveform",
                      "preview_paper_figures", "export_waveform_figure"],
        },
        "engineering": {
            "when": "A specific analysis, sizing, tuning, control design or comparison",
            "tools": ["read_document", "set_simulation", "add_control_loop", "analyse_loop",
                      "stress_table", "choose_parts", "tune_controller", "compare_models",
                      "check_calculation"],
        },
        "full": {
            "when": "Design and verify a complete solution against a problem statement",
            "tools": ["design_spec_guide", "check_design_spec", "design_review", "checkpoint",
                      "run_design_cases", "plan_evidence", "close_out"],
        },
    }


TASK_GUIDE = (
    "Choose scope silently from the requested deliverable each turn. Respect explicit limits and stop "
    "when that deliverable is ready. A follow-up can change scope. No scope selection call is needed. "
    "Light (单项): for an ordinary topology, including 画个拓扑图 without a stated purpose, use a plain "
    "render_candidate with template or path. Deliver PDF and SVG together unless formats were specified. "
    "Keep every requested variant (half/full bridge, levels, interleaving, synchronous rectification). "
    "Use exact names from capabilities for variants. Never guess a shorter alias or substitute another "
    "circuit. Check the returned template and template_title before delivery. "
    "For one simulation call simulate_candidate directly with template, path "
    "or candidate_id. It returns readings and CSV paths. Known components and transient changes can go "
    "in that same call. Keep the candidate_id for follow-ups in this session. Inspect once if names or "
    "settings are unknown. Use measure_waveform directly on an existing CSV. Only when explicitly "
    "limited to existing data or no reruns, pass auto_recheck=false and never extend the run. "
    "For steady-state limits or compliance check_steady before judging, using extend=false for "
    "read-only work. Use appropriate whole cycles and step checks. If evidence is missing, report "
    "that the result is undecided. Never substitute a startup dip for a steady-state violation. "
    "Do not start simulation for a plain drawing, save a project without a request, or add design "
    "checkpoints, parts selection, redesign or a report to an isolated task. "
    "Engineering (专项): perform just the requested design or analysis, its prerequisites and relevant "
    "checks. A failed check alone gives no permission to redesign a fixed circuit. "
    "Full design (完整设计): apply the complete design workflow below to an end-to-end design brief. "
    "A question about one part of a competition problem can still be Light or Engineering. "
    "All scopes: preserve validation, settings, model fidelity and requested time span. Never infer "
    "steady state or compliance from an example or a short run. Honor pending approvals. "
)


def _direct_template(name: str) -> dict:
    """Don't silently pick a family member when the caller bypasses inspection."""
    from . import templates

    key = name.strip().lower()
    try:
        chosen = templates.get(key)
    except templates.UnknownTemplateError:
        from .control.render import available
        if key in available():
            raise ValueError(f'控制图模板请先调用 create_from_template(name="{key}", kind="control")，'
                             '再用返回的 candidate_id。') from None
        raise
    info = {"template": chosen.NAME, "template_title": chosen.TITLE}
    # An exact registered name takes priority over aliases and related names.
    if key == chosen.NAME:
        return info
    registry = templates.available()
    matches = {chosen.NAME}
    for canonical, item in registry.items():
        if any(key == alias.lower() for alias in getattr(item, "ALIASES", ())):
            matches.add(canonical)
    # A shorthand can be a shared part of several variant names even when
    # the historical alias table only points at one of them.
    stem = "_".join(key.replace("-", " ").split())
    family = {n for n in registry if n.startswith(stem + "_") or n.endswith("_" + stem)}
    if chosen.NAME in family:
        matches.update(family)
    if len(matches) > 1:
        choices = "、".join(f"{n} ({registry[n].TITLE})" for n in sorted(matches))
        raise ValueError(f"模板简称 {name!r} 有歧义，未出图或仿真。按请求选用确切的 template 名称，"
                         f"无法区分时请先确认。可选 {choices}")
    return {**info, "template_alias": name}


def resolve_candidate(workspace: AgentWorkspace, candidate_id: str | None, template: str | None,
                      path: str | None, *, drawing_only: bool = False) -> tuple[str, dict]:
    """Use the same immutable sources, workspace boundary and validation as staged calls."""
    sources = [value for value in (candidate_id, template, path) if value is not None]
    if len(sources) != 1 or not sources[0].strip():
        raise ValueError("请明确指定一个来源，candidate_id、template、path 三选一。")
    if candidate_id is not None:
        return candidate_id, {}
    info = {}
    if template is not None:
        info = _direct_template(template)
        created = workspace.create_from_template(info["template"], inspect_simulation=not drawing_only)
        if note := created.get("simulation_note"):
            info["simulation_note"] = note
    else:
        created = workspace.read_document(path)
    source = created["candidate_id"]
    if not drawing_only and created["kind"] == "circuit" and not created["table"].get("simulation"):
        label = f'模板 {info["template"]} ({info["template_title"]})' if info else f"工程 {path}"
        raise ValueError(f'{label} 没有仿真设置，尚未启动仿真。候选已保留。请用 '
                         f'set_simulation(candidate_id="{source}", fill_defaults=true) 填示例值，'
                         '或指定实际参数、参考地、时长和探针。检查设置后用新 candidate_id 仿真。')
    return source, info
