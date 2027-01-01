"""What the main circuit and the control figure of a paper wear (小花边 or 色块).

``accents`` (小花边, what a paper gets where nothing is said): a thick power path, arrows for currents and voltages, small
waves of the simulation, the highlighted way of the control loop.  The coloured stages, callouts and the controller block of the
project stay out of that figure, since both together are too much; the project itself is not changed.
``tints`` (色块): the drawing with the coloured areas the project has, else with one behind each stage, without accents.

One rule decides, and there is no guess from the kind of circuit: what is asked for now, else what a reference picture given now
shows, else what the project has stored (``figure.look``, next to ``figure.style``), else what its stored picture shows, else
``accents``.  Every colour comes from the preset of the paper."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ACCENTS, TINTS = "accents", "tints"
LOOKS = {ACCENTS: "小花边", TINTS: "色块"}
DEFAULT = ACCENTS
PRESET = "slate-trio"           # the colours of the accents where the paper has no preset
FRAMES = ("regions", "callouts", "blocks")      # of the project, not drawn together with accents
STORE = ".evidence"             # beside the drafts: the readings of finished recognition runs


def check(value: Any) -> str:
    """The look by its id or its Chinese name."""
    for key, name in LOOKS.items():
        if isinstance(value, str) and value.strip() in (key, name):
            return key
    raise ValueError("look 写 accents（小花边：加粗主回路、电流电压箭头、小波形）或 tints（色块：工程里的分区底色）；" f"现在是 {value!r}")


def of_picture(style: Any) -> str | None:
    """What a reference picture shows, by its style table; None where it shows no circuit, or neither of the two."""
    if not isinstance(style, dict):
        return None
    if said := (style.get("shared") or {}).get("look"):
        return check(said)
    frames = style.get("frames") or {}
    kinds = [style["seen"]] if isinstance(style.get("seen"), str) else style.get("seen") or []
    return TINTS if {"circuit", "system"} & set(kinds) and (frames.get("fill") or frames.get("border")) else None


def chosen(raw: dict, style: Any = None, look: Any = None) -> tuple[str, str]:
    """(the look of the paper's circuit and control figures, whose choice that is)."""
    figure = raw.get("figure") if isinstance(raw.get("figure"), dict) else {}
    if look is not None:
        return check(look), "这次点名要的"
    if found := of_picture(style):
        return found, "照这次给的参考图"
    if figure.get("look") is not None:
        return check(figure["look"]), "工程里存的选择"
    if style is None and (found := of_picture(figure.get("style"))):
        return found, "照工程里存的参考图"
    return DEFAULT, "默认"


def store(raw: dict, style: Any, look: Any) -> dict:
    """The table with ``figure.look``: the look asked for; a new reference picture that shows one takes the place of an older choice."""
    out = deepcopy(raw)
    figure = dict(out.get("figure") or {})
    if look is not None:
        figure["look"] = check(look)
    elif of_picture(style):
        figure.pop("look", None)
    if figure:
        out["figure"] = figure
    else:
        out.pop("figure", None)
    return out


def tinted(raw: dict, profile: str, columns: int | None):
    """(the laid-out main circuit with its coloured areas, why it is not in ``columns``, why it has none)."""
    from . import paper_circuit
    from .paper_stages import stage_frames
    drawn, why = paper_circuit.fit(raw, columns)
    if raw.get("regions"):
        return drawn, why, ""
    framed, regions, found = stage_frames(raw, profile, "en")
    if not regions:
        return drawn, why, f"没有：工程里没有分区，自动分区也没有成（{found.get('reason') or '认不出前后级'}）。要色块就先在工程里加上分区"
    try:
        other, told = paper_circuit.fit({**framed, "regions": regions}, columns)
    except ValueError:
        other = None
    if other is None or other.wide and not drawn.wide or other.blemishes > drawn.blemishes:
        return drawn, why, "没有：按前后级加上色块以后一栏放不下。要色块就写 columns={\"circuit\": 2}，或先在工程里分得粗一些"
    return other, told, ""


@dataclass
class Dress:
    """The accents of one paper: its colours, and the records they are read from."""
    raw: dict
    profile: str
    path: Path
    style: Any
    folders: list[Path] = field(default_factory=list)       # finished runs of the workspace
    store: Path | None = None
    records: list[tuple[Path, list]] = field(default_factory=list)      # (CSV, window) of the waveforms of this very circuit
    notes: list[tuple[str, str]] = field(default_factory=list)          # (what, why it is missing)

    @property
    def preset(self):
        from .style_presets import find, of
        return find(self.style) if self.style is not None else of(self.raw) or find(PRESET)

    def circuit(self, columns: int | None):
        """(the laid-out main circuit, why it is not in ``columns``, its document, sentences for the caption)."""
        from . import accent_evidence as ev, figure_accents, paper_circuit
        from .accent_layout import dressed
        plain = {k: v for k, v in self.raw.items() if k not in ("profile", *FRAMES)}
        drawn, why = paper_circuit.fit(plain, columns)
        evidence, missing = ev.gather(self.raw, self.profile, self.path.parent, folders=self.folders, store=self.store)
        for csv, _ in self.records if evidence is None else ():
            if evidence := ev.of_record(csv, self.raw):
                break
        probes = (self.raw.get("simulation") or {}).get("probes") or []
        drawn, accents = dressed(plain, drawn, self.preset, evidence, probes)
        if evidence is None:
            self.notes.append(("主电路图的开关状态和小波形", f"没有画：{missing}。电流路径和箭头只按接线判断"))
        elif not evidence.modes:
            self.notes.append(("主电路图的开关状态", f"没有标：{missing}。小波形取自已有的仿真记录"))
        if accents.left_out:
            self.notes.append(("主电路图里没有放下的小花边", "；".join(dict.fromkeys(accents.left_out))))
        if gone := [name for key, name in zip(FRAMES, ("分区底色", "标注线", "方框")) if self.raw.get(key)]:
            self.notes.append(("主电路图", f"用了小花边，工程里的{'、'.join(gone)}没有画进这张图，工程没有改；想要就写 look=\"tints\"（色块）"))
        return drawn, why, figure_accents.into(drawn.tex(self.path), accents), accents.says

    def control(self, sheet) -> tuple[str, list[str]]:
        """(the document of one control figure, sentences for the caption)."""
        from . import control_accents
        from .accent_evidence import of_step
        step = next(filter(None, (of_step(csv, self.raw, window) for csv, window in self.records)), None)
        accents = control_accents.accent(sheet, self.raw.get("closed_loop") or {}, self.preset, step)
        if accents.left_out:
            self.notes.append(("控制图里没有放下的小花边", "；".join(dict.fromkeys(accents.left_out))))
        return control_accents.into(sheet.tex(self.path.parent), accents), accents.says
