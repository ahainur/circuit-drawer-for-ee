"""What goes on an overview page: the project's waveform figures, checked against its circuit.

``plan`` stages the composition ``overview_figure`` draws.  A waveform figure is a project of its
own (``waveform_publish``: the circuit of the run it was cut from, plus the curves), so before one
stands beside the main circuit it must be that circuit: the same connections, the same values
wherever the page prints one, and the same controller (``design_match``).  Its supply and load may
differ; each card states its own.
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import re

from .overview_content import read
from .overview_figure import FONT_PT, MAX_WAVES, PROFILE, OverviewError

ID = "overview"
TITLES = {"circuit": ("主电路拓扑", "Circuit topology"), "control": ("控制框图", "Control diagram")}


def _stated(table: dict, source: str):
    """The value behind one printed text (``overview_content.Fact.source``); None for a mere part."""
    from .design_match import plain
    if source.startswith("simulation.components."):
        part, _, key = source.removeprefix("simulation.components.").rpartition(".")
        entry = ((table.get("simulation") or {}).get("components") or {}).get(part)
        value = entry.get(key) if isinstance(entry, dict) else None
    elif source.startswith("closed_loop.outputs."):
        # the name of an output may hold a dot (``i3m.y``), that of its field does not
        output, _, key = source.removeprefix("closed_loop.outputs.").rpartition(".")
        entry = ((table.get("closed_loop") or {}).get("outputs") or {}).get(output)
        value = entry.get(key, 0 if key == "dead_time" else None) if isinstance(entry, dict) else None
    elif source.startswith("closed_loop."):
        value = table
        for step in source.split("."):
            value = value.get(step) if isinstance(value, dict) else \
                value[int(step)] if isinstance(value, list) and step.isdigit() and int(step) < len(value) else None
    else:
        return None
    return plain(value)


class Agreement:
    """Compares the project a waveform came from with the circuit on the page.

    ``folder`` is where the project's own file is: its controller may be a file beside it."""

    def __init__(self, raw: dict, profile: str, folder: Path | None = None):
        from .connection_baseline import describe
        self.raw, self.profile, self.folder = raw, profile, Path(folder or ".")
        self._controller: dict | None = None
        self.wiring = describe(raw, profile)
        content = read(raw, profile, Path("drawing.json"), "zh")
        self.printed = [s for f in content.facts for s in f.source if not s.startswith("elements.")]

    def problem(self, table: dict, folder: Path | None = None) -> str | None:
        """Why the curves of ``table`` (a file in ``folder``) may not stand beside this circuit; None when they may."""
        from . import design_match
        from .connection_baseline import compare, describe
        try:
            differences = compare(self.wiring, describe(table, self.profile))["differences"]
        except ValueError as exc:
            return f"读不出它的接线：{exc}"
        if differences:
            more = f"（共 {len(differences)} 处）" if len(differences) > 1 else ""
            return f"它仿真的电路和当前主电路接线不同（以当前主电路为基准）：{differences[0]['message']}{more}"
        for source in self.printed:
            ours, theirs = _stated(self.raw, source), _stated(table, source)
            if not design_match.same(ours, theirs):
                return f"它仿真时的参数和图上写的不同：{source} 现在是 {ours}，那次仿真{'没有写这一项' if theirs is None else f'是 {theirs}'}"
        try:
            if self._controller is None and isinstance(self.raw.get("closed_loop"), dict):
                try:
                    self._controller = design_match.controller(self.raw, self.profile, self.folder)
                except design_match.Unreadable:
                    pass        # then only a run with the very same controller can stand here (``loops``)
            differences = design_match.loops(self.raw, table, self.profile, self.folder, Path(folder or self.folder),
                                             known=self._controller)
        except design_match.Unreadable as exc:
            return f"读不出控制器，不能确认它仿真时的控制器和当前工程相同：{exc}"
        if differences:
            return f"它仿真时的控制器和当前工程不同：{design_match.said(differences)}"
        return None

    def other_values(self, table: dict) -> list[str]:
        """Parts whose value differs although no card prints it: said, not refused."""
        from .design_match import parts
        return list(dict.fromkeys(d.where.split(".", 2)[2].rpartition(".")[0] for d in parts(self.raw, table)))


def collect(folders: list[Path], base: Path, agree: Agreement, problem=None, *, spectra: bool = False) -> tuple[list[dict], list[dict]]:
    """The waveform figures already exported for this circuit, oldest first, and those left out with the reason.

    ``problem``: the comparison to use, ``agree.problem`` or a stricter one with the same arguments.
    ``spectra``: harmonic charts are taken too, marked ``spectrum``.

    A figure of a quick screening stays in the screening's own folder; its card carries the mark that figure has."""
    from .figure_composition import source_table
    from .screen_mark import PREFIX, home
    from .waveform_publish import FOLDER
    taken, left = [], []
    roots = dict.fromkeys((g / FOLDER).resolve() for f in map(Path, folders) for g in (f, *sorted(f.glob(PREFIX + "*"))))
    files = [f / f"{f.name}.json" for root in roots if root.is_dir() for f in root.iterdir() if f.is_dir()]
    # a folder made a second time is name-2 with the project name.json in it
    files = [f if f.is_file() else next((g for g in sorted(f.parent.glob("*.json")) if not g.name.endswith(".receipt.json")), f)
             for f in files]
    fits = []
    shown = lambda f: f.parent.name + ("（快速筛查）" if home(f) is not None else "")
    for file in sorted((f for f in files if f.is_file()), key=lambda f: (f.stat().st_mtime, f.name)):
        try:
            source = file.resolve().relative_to(base.resolve()).as_posix()
        except ValueError:
            left.append({"figure": shown(file), "why": "不在工程文件所在的目录里，请把工程存到工作目录的顶层"})
            continue
        panel = {"kind": "waveform", "source": source}
        try:
            table, _ = source_table(agree.raw, base / "drawing.json", panel, agree.profile)
            spectrum = isinstance(table.get("waveform"), dict) and "spectrum" in table["waveform"]
            if not isinstance(table.get("waveform"), dict) or spectrum and not spectra:
                why = "不是时间波形图"
            else:
                if spectrum:
                    panel["spectrum"] = True
                why = (problem or agree.problem)(table, file.parent)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            why = str(exc)
        if why:
            left.append({"figure": shown(file), "why": why})
        else:
            fits.append((file, panel))
    # of several under one name the last formal one stands, else the last one of a screening
    best = {f.stem: f for f, _ in sorted(fits, key=lambda item: home(item[0]) is None)}
    for file, panel in fits:
        if (kept := best[file.stem]) != file:
            left.append({"figure": shown(file), "why": f"同名波形图后来又导出过一次，用最新的 {kept.parent.name}"
                         if (home(kept) is None) == (home(file) is None) else "已有同名的正式波形图，用正式的那幅"})
        elif len(taken) == MAX_WAVES:
            left.append({"figure": shown(file), "why": f"一张总览图最多放 {MAX_WAVES} 幅波形"})
        else:
            taken.append({**panel, "caption": re.sub(r"[\s_-]+", " ", file.stem).strip()})
    return taken, left


def plan(raw: dict, profile: str, path, *, folder=None, waveforms: list[dict] | None = None, control: bool = True,
         language: str | None = None, style: str | None = None, titles: dict | None = None,
         hide: list[str] | None = None, lines: str | None = None, arrangement: dict | None = None,
         table: bool = True) -> dict:
    """The table with its overview composition, laid out once to be sure that it fits.

    ``lines``: a result of polish_control_figure beside the project, whose drawing of the controller the page takes.

    ``arrangement``: where the control blocks stand, written as for draw_in_style (figure system, content.arrangement).

    ``table``: False leaves the small table of values out, for a paper that lists them in a table of its own.

    ``waveforms`` None takes every figure exported for this circuit into ``folder`` (one or several)."""
    from .closed_loop_figure import paper_controller
    from .overview_figure import compose
    from .paper_stages import language as project_language
    from .style_presets import DEFAULT, choose, of
    if not isinstance(raw, dict) or raw.get("kind") == "control":
        raise OverviewError("总览图从主电路工程生成；请传主电路，控制图放在它的 closed_loop.control 里")
    path = Path(path)
    raw = deepcopy(raw)
    if style:
        raw = choose(raw, style)
    elif of(raw) is None:
        raw = choose(raw, DEFAULT)
    notes = []
    loop = raw.get("closed_loop") if isinstance(raw.get("closed_loop"), dict) else {}
    has_control = bool(loop.get("control"))
    if control and has_control:
        raw, _ = paper_controller(raw)
    elif control:
        notes.append("工程没有绑定控制图（closed_loop.control），总览图里没有控制部分")
    agree = Agreement(raw, PROFILE, path.parent)
    left = []
    if waveforms is None:
        folders = folder if isinstance(folder, list) else [folder] if folder else []
        panels, left = collect(folders, path.parent, agree)
        if panels:
            notes.append(f"波形标题 {'、'.join(p['caption'] for p in panels)} 取自文件名；给读者看的标题用 waveforms 里的 caption 写")
    else:
        panels = [{"kind": "waveform", **{k: v for k, v in w.items() if v is not None}} for w in waveforms]
    if raw.get("waveform") and not panels and waveforms is None:
        panels = [{"kind": "waveform", "caption": ""}]
    zh = (language or project_language(raw)) == "zh"
    titles = titles or {}
    given = {k: v.strip() for k, v in titles.items() if isinstance(v, str) and v.strip()}
    if set(titles) - set(TITLES):
        raise OverviewError("titles 只能给 circuit 和 control 两个标题")
    for i, panel in enumerate(panels):
        if not panel.get("caption"):
            panel["caption"] = f"波形 {i + 1}" if zh else f"Waveform {i + 1}"
    subfigures = [{"kind": "circuit", "caption": given.get("circuit", TITLES["circuit"][not zh])}]
    if control and has_control:
        subfigures.append({"kind": "control", "caption": given.get("control", TITLES["control"][not zh]),
                           **({"lines": lines} if lines else {})})
    subfigures += panels
    if len(subfigures) < 2:
        raise OverviewError("只有主电路，拼不成总览图：先用 export_waveform_figure 导出波形，或给工程绑定控制图。"
                            + "".join(f"\\n{item['figure']}：{item['why']}" for item in left))
    options = {**({"hide": hide} if hide else {}),
               **({"arrangement": arrangement} if arrangement else {}),
               **({} if table else {"table": False}),
               **({"language": language} if language else {})}
    comp = {"id": ID, "preset": "overview", "font_pt": FONT_PT, **({"overview": options} if options else {}),
            "subfigures": subfigures}
    raw["profile"] = PROFILE
    from .figure_composition import source_table, validate_compositions
    validate_compositions([comp])
    page, _, content, _ = compose(raw, PROFILE, path, comp)
    for panel in panels:
        if panel.get("source"):
            table, _ = source_table(raw, path, panel, PROFILE)
            if extra := sum(len(table["waveform"].get(k) or []) for k in ("notes", "insets")):
                notes.append(f"波形“{panel['caption']}”上的 {extra} 处标注没有画：标注是按单独一张图的宽度摆的，这里会叠在一起")
            if other := agree.other_values(table):
                notes.append(f"波形“{panel['caption']}”仿真时 {'、'.join(other[:6])} 的参数和当前工程不同（图上没有写这些值）")
    return {"table": raw, "composition": comp, "evidence": {
        "size_cm": [round(page.width, 2), round(page.height, 2)],
        "type_pt": round(FONT_PT * min(p[4] for p in page.panels.values()), 2),
        "placed": page.placed,
        "drawings": [{"shows": [subfigures[i]["kind"] for i in piece.panels], "letter": page.letters.get(piece.panels[0], "")} for piece, *_ in page.pieces]
        + [{"shows": ["waveform"], "letter": page.letters.get(i, "")} for i, p in enumerate(subfigures) if p["kind"] == "waveform"],
        "printed": page.values.listing(),
        "signals": {way: [", ".join(s.names) for s in content.signals if s.up == up]
                    for way, up in (("to_circuit", True), ("to_controller", False))},
        "not_printed": content.skipped, "waveforms_left_out": left, "notes": [*page.notes, *notes]}}
