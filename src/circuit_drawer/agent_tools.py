"""Checked drawing candidates shared by local Agent and MCP callers."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from copy import deepcopy
from dataclasses import dataclass
from functools import cached_property, wraps
from inspect import signature
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from uuid import uuid4

from . import run_budget
from .compile import ALL_FORMATS
from .layout import Layout
from .profiles import PROFILES, get_profile


def _json(value: Any) -> str:
    def text(value, **how):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False, **how)
    plain = text(value, sort_keys=True)
    if '"throws":' not in plain:
        return plain
    from .control.model import in_order
    return text(in_order(value))        # sorting the contacts of a switch would let it stand at another one


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _wait_from_the_call(name: str = "timeout_s"):
    """The longest wait a call is given (its argument ``name``, seconds) ends at one instant, fixed here before the call
    does anything: registering with the workspace, checking where a record comes from and reading it all count.

    The method gets that instant as ``deadline`` (spice.ends_after) and passes it on to whatever starts a solver.  One
    that also takes ``since`` gets when the call was made, for the wait only its circuit's table gives (``timeout_s``).
    Every method of the workspace that takes a wait wears this, outermost (tests/test_remaining_wait.py)."""
    def decorate(method):
        takes = signature(method)

        @wraps(method)
        def call(*args, **kwargs):
            now = time.monotonic()
            from .spice import ends_after, first_end
            given = takes.bind(*args, **kwargs).arguments
            wait = given.get(name)
            if name == "timeout_s":
                if wait is not None and (type(wait) not in (int, float) or not 0 < wait <= 24 * 3600):
                    raise ValueError("timeout_s 须为正数，最长 24 小时")
            elif isinstance(wait, bool):        # auto_recheck: a number is a wait, true and false are not
                wait = None
            kwargs["deadline"] = first_end(given.get("deadline"), ends_after(wait, now))
            if "since" in takes.parameters:
                kwargs.setdefault("since", now)
            return method(*args, **kwargs)
        call.waits_from_the_call = name
        return call
    return decorate


# Appearance values that draw what no value draws: they choose nothing (review 12-10: an editor
# that clears a colour leaves "color": null; shadow false, corner 0, normal weight are the defaults)
NEUTRAL_LOOK = {"shadow": False, "inner_shadow": False, "corner_radius": 0, "font_weight": "normal",
                "icon_color": False}
RED_BY_DEFAULT = ("tag", "switch")      # a tag's text and a switch's arrow print red unless set


def _chosen_look(section: str, item: dict, key: str) -> bool:
    """Whether an appearance field draws something other than the default (_unstyled_controller)."""
    from .control.paper import is_black
    value = item.get(key)
    if value is None or value == "" or (key in NEUTRAL_LOOK and value == NEUTRAL_LOOK[key]):
        return False
    kind = item.get("type", "block")
    if key in ("color", "border") and is_black(value):
        return section == "blocks" and kind in RED_BY_DEFAULT if key == "color" else kind == "tag"
    if section == "blocks" and key == "fill" and kind != "tag" and str(value).strip().lower() in ("white", "none"):
        return False
    if section == "regions" and ((key == "fill" and value == "gray") or (key == "border" and value == "none")):
        return False
    return True


def _unstyled_controller(table: dict) -> str | None:
    """A note when a controller table (one that simulates: loop, functions or code) is exported in
    the plain look no one chose: no box, line, text or group draws any appearance of its own (fill,
    frame, ink, corner, shadow, weight, size), while the controller add_control_loop returns and the
    composed figures use the paper look.  The 12-08 trial run exported a project's
    closed_loop.control saved that way and its figure changed style.  One field set by hand (a
    box's text in red) is a look someone chose: no note (review 12-09); a field holding its
    default (null, shadow false, black text on a box) chooses nothing (review 12-10)."""
    from .control.house import SECTIONS
    from .control.paper import paper_edits
    if not any(table.get(key) for key in ("loop", "functions", "code")):
        return None
    if any(_chosen_look(section, item, key) for section, keys in SECTIONS for item in table.get(section) or []
           if isinstance(item, dict) for key in keys) or not paper_edits(table):
        return None
    return ("这张控制图是原始平铺样式（青、黄标签，黑框方块，灰色分区），不是论文外观；add_control_loop 返回的 "
            "control_candidate_id 和组合图都用论文外观。要一样的样子：对这张表（或带内嵌控制器的电路）先 "
            "apply_paper_look 再导出，只改外观，仿真不变")


def _kind(table: dict) -> str:
    if not isinstance(table, dict):
        raise ValueError("A drawing must be a JSON object.")
    kind = table.get("kind")
    if kind == "control" or (kind is None and "links" in table and "elements" not in table):
        return "control"
    if kind in (None, "circuit") and ("elements" in table or "modules" in table):
        return "circuit"
    raise ValueError("Expected a circuit coordinate table or a control diagram.")


@dataclass(frozen=True)
class Candidate:
    text: str
    kind: str
    profile: str
    base_dir: Path
    source_path: Path | None = None
    source_revision: str | None = None

    @property
    def table(self) -> dict:
        # Each caller receives a copy. Concurrent edits always branch from their snapshot.
        return json.loads(self.text)

    @property
    def revision(self) -> str:
        return _digest(self.text)

    @cached_property
    def _input_limit(self) -> dict | None:
        table = self.table
        if self.kind == "circuit" and "input_limit" in table:
            from .input_limit import check
            return check(table)
        return None

    def input_limit(self) -> dict | None:
        """Each caller receives its own copy of this immutable circuit's preflight result."""
        return deepcopy(self._input_limit)


# A refused save lists this many validation errors; the rest stay in validate_candidate.
MAX_SAVE_ERRORS = 5
# One table_reference search answer; about a quarter of the full circuit prompt.
MAX_REFERENCE_CHARS = 20000
# Longer prose paragraphs are cut to the lines around each mention: the wrapped
# sentence before it and the explanation and example usually following it.
WHOLE_PARAGRAPH_CHARS, LINES_BEFORE, LINES_AFTER = 1500, 3, 8


def _excerpts(paragraph: str, term: str) -> list[str]:
    if len(paragraph) <= WHOLE_PARAGRAPH_CHARS:
        return [paragraph]
    lines = paragraph.splitlines()
    windows = []
    for i, line in enumerate(lines):
        if term in line.lower():
            start, stop = max(0, i - LINES_BEFORE), min(len(lines), i + LINES_AFTER + 1)
            if windows and start <= windows[-1][1]:
                windows[-1][1] = stop
            else:
                windows.append([start, stop])
    return ["\n".join(lines[a:b]) for a, b in windows]


def _function_reference() -> str:
    """The functions section's block kinds, generated from control.functions.KINDS."""
    from .control.functions import KINDS, LOGIC, SIGNAL, SOURCES, TRIANGLE

    def one(name, k):
        ins = ", ".join(n + ("?" if n in k.optional else "") for n in k.inputs)
        params = "; params " + ", ".join(n if d is None else f"{n}={d:g}" for n, d in k.params) if k.params else ""
        return f"{name}({ins} -> {', '.join(k.outputs)}{params}): {k.doc}"
    return ("functions{block id: {fn, in: {input: port}, out: {output: port}, params}} makes a drawn box a "
            "function block; another block reads output o of block f as the line from its port (code: f.o). "
            + "; ".join(one(n, k) for n, k in KINDS.items() if n != "c")
            + f". Logic kinds ({', '.join(LOGIC)}) read a logic input above 0.5 as 1 and, but for select, "
            "output 0 or 1; "
            f"{' and '.join(TRIANGLE)} may be a compare triangle (inputs on its flat side). "
            f"Signal kinds ({', '.join(SIGNAL)}): {', '.join(SOURCES)} take no input (a reference generator); "
            "ratelimit, hold, delay, average, rms, peak and sample keep their output from sample to sample "
            "(delay, average and rms a ring buffer of round(seconds x fs) samples; sample takes x every "
            "round(fs / frequency) samples). A loop through a transform (a PLL's Park angle from an integrator "
            "of its own q output) needs code.blocks.<integrator>.delay = 1. An enable block whose y is a "
            "closed_loop output (a PWM block with EN) also switches that output's gates off while en is 0, "
            "and the PI, compensator and ratelimit blocks whose every path ends at such outputs are reset "
            "then (simulation, export and generated C alike); with protection latches too, an output runs "
            "while its EN is 1 and none of the latches covering it has tripped, and such a block is held "
            "only while none of the outputs it serves runs (a latch on one module clears that module's loop, "
            "not a shared voltage loop). A switch with "
            "select: true and a line into sel passes its drawn throw (on) while sel < 0.5, the other throw above.")


def _control_structure() -> str:
    """The saved control table's own geometry, generated from the parser's value lists."""
    from .control import model as m
    alts = lambda values: "|".join(values)
    return "\n".join([
        "Saved control diagram (top-level \"kind\": \"control\"). Coordinates are layout units, y up.",
        f"blocks[]: id (letters, digits, _; not starting with a digit); type {alts(m.BLOCK_TYPES)}. "
        f"at [x,y] is the centre (a switch uses pole instead). {alts(m.BOX_TYPES)} need size [w,h], "
        f"each at least {m.MIN_BOX:g}. text (LaTeX), size_pt, label with label_pos {alts(m.LABEL_POS)} "
        "(default below), color, fill, border (\"none\" only for type block).",
        f"sum: signs maps each incoming side {alts(m.SIDES)} to + or -, at least two signed inputs. "
        f"compare: point {alts(m.COMPARE_POINTS)} is the tip side; optional signs {{\"w+0.5\": \"+\", \"w-0.5\": \"-\"}} "
        "print + / - outside the flat side beside those inputs. "
        f"tag: style {alts(m.TAG_STYLES)}. "
        "switch: throws (at least two names), on, toggle, select (adds input sel). "
        "port_labels {\"w+0.3\": \"text\"} for block/compare. icon/icon_color for block only, text then goes in label.",
        "port_sides permutes the sides of a symmetric block, e.g. {\"n\":\"s\",\"s\":\"n\"}.",
        f"links[]: from/to as \"id.side\" with an optional offset (\"pi.e\", \"pwm.n-0.3\") or a point [x,y]; "
        f"via is a list of corner points; arrow {alts(m.ARROWS)} (default end); label, label_pos "
        f"{alts(m.LABEL_POS)} (default above), label_at 0..1, label_gap 0..{m.MAX_LABEL_GAP:g} cm, "
        "size_pt, color, dash, open.",
        f"texts[]: at [x,y], text, anchor {alts(m.ANCHORS)}, size_pt, color.",
        f"Data sections, kept by drawing edits: {', '.join(m.DATA_SECTIONS)}.",
        _function_reference(),
        "Copy a working geometry with create_from_template(kind=\"control\") before writing a new table.",
        "A custom C block (functions fn c) is drawn as one box: the paper figure cannot show the loops coded "
        "inside it. Build loops from blocks (sum, PI with code.blocks limits, gain, MIN/MAX, mul/div) or "
        "add_control_loop (generic for any loop structure; storage_bus, current_sharing, pfc_inverter3) when "
        "the figure must show them. Every regulator (PI) is fed by a summing junction (+reference, -feedback), "
        "never straight from a measurement tag.",
        "Coordinates need not be right: write each link as block.side to block.side (a branch is another "
        "link from the same port) and call arrange_control; it places every block and routes every link.",
    ])


def _error_summary(report: dict) -> str:
    if "errors" in report:  # control diagrams report plain messages
        errors = [str(e) for e in report["errors"]]
    else:
        errors = [i["message"] for i in report.get("issues", []) if i.get("level", "error") == "error"]
    shown = "; ".join(errors[:MAX_SAVE_ERRORS])
    more = len(errors) - MAX_SAVE_ERRORS
    return shown + (f" (and {more} more; call validate_candidate)" if more > 0 else "")


# measure_waveform makes a missing local half-step rerun itself when it is estimated to take at most this
# long (an MCP client's usual call timeout is one to two minutes); a longer one is named as the next step
AUTO_RECHECK_S = 60.0
# Rows of the original record kept on each side of the worst point when only its neighbourhood is
# rechecked (frozen rule 4.2.b: "在最差点和穿越界限的时刻附近，把步长再减半重跑一段").  The record has at
# least 50 rows per switching period, so 200 rows are up to four periods on each side.
NEAR_WORST_ROWS = 200
PEAK_STATISTICS = ("min", "max", "abs_peak", "samples")
# a rerun estimated to take longer than this is suggested as a background job
BACKGROUND_FROM_S = 100.0
BACKGROUND_HINT = ("同样的参数加 background=true 再调用一次，仿真转到后台跑"
                   "（不受 transient.timeout_s 限制，已跑完的段接着用），调用马上返回 job_id；"
                   "先做别的事，再用 job_status(job_id) 查进度、取结果")


def _wait_text(seconds: float) -> str:
    if seconds < 90:
        return f"{max(1, round(seconds))} 秒"
    return f"{seconds / 3600:.1f} 小时" if seconds >= 5400 else f"{math.ceil(seconds / 60)} 分钟"


def _reading_method(got: dict) -> str:
    """How the signal of a kept reading was prepared, in words for the results page."""
    from . import waveform_readout
    if got.get("bandwidth_hz"):
        return f"先过 {got['bandwidth_hz']:g} Hz 一阶低通"
    if got.get("statistic") == "ripple_vpp":
        return "10 Hz～20 MHz 示波器口径"
    if any(str(s).lstrip("-").startswith(waveform_readout.PERIOD_AVG) for s in got.get("signals") or []):
        return "开关周期平均值"
    return "记录的原始采样，未加低通"


def _record_spacing(t, window):
    """Median interval between recorded points inside a window, or None without two points."""
    import statistics
    inside = [x for x in t if window[0] <= x <= window[1]]
    gaps = [b - a for a, b in zip(inside, inside[1:]) if b > a]
    return statistics.median(gaps) if gaps else None


INLINE_CONTINUATION_S = 100     # a longer continuation of check_steady goes to the background
CONTINUATION_ROUNDS = 3
CONTINUATION_WINDOWS = 10      # a steady test may continue a short run by up to ten of its windows


# validate_candidate codes that mean the drawing and the netlist are not one circuit.
_ELECTRICAL_CODES = ("netlist-", "open-pin", "dangling-wire", "shorted-pins", "invalid-table")


class AgentWorkspace:
    """In-memory candidates with checked exports inside one local workspace.

    Source files remain the editor's responsibility. A caller adopts a returned
    candidate table through the editor's existing version check and undo stack.
    """

    def __init__(self, workspace: str | Path, output_dir: str | Path = "agent-output", *,
                 unattended: bool = False, blind: bool = False, paper_library: str | Path | None = None):
        self.root = Path(workspace).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("The workspace must be a directory.")
        self.output_dir = self._path(output_dir)
        from .screen_mark import workspace as noted
        noted(self.root, self.output_dir)
        self.unattended = unattended
        self.blind = blind
        self.paper_library = None
        if paper_library is not None:
            from .paper_library import PaperLibrary
            root = Path(paper_library).resolve()
            if root.is_relative_to(self.root) or self.root.is_relative_to(root):
                raise ValueError("The paper library and workspace must be separate directories.")
            if not blind:
                self.paper_library = PaperLibrary(root)
        self._cleanup_preview: str | None = None
        self._candidates: dict[str, Candidate] = {}
        self._typeset: dict[str, dict | None] = {}     # paper view without hand moves -> scales TeX used
        self._lock = threading.Lock()
        from .background import Jobs
        from .design_flow import DesignLog
        self.jobs = Jobs(self.output_dir / "jobs")
        self.design_log = DesignLog(self.output_dir, self.root)
        self._review: dict = {}      # the last design review of this session: rows, spec, candidate

    def _path(self, path: str | Path) -> Path:
        resolved = (self.root / path).resolve()
        if not resolved.is_relative_to(self.root):
            raise ValueError("The path must be inside the configured workspace.")
        return resolved

    def _get(self, candidate_id: str) -> Candidate:
        with self._lock:
            candidate = self._candidates.get(candidate_id)
        if candidate is None:
            raise ValueError("Unknown candidate. Read the document or create a candidate again.")
        return candidate

    def _store(self, table: dict, profile: str | None, base_dir: Path,
               source_path: Path | None = None, source_revision: str | None = None) -> dict:
        kind = _kind(table)
        default = table.get("profile") or ("ieee-double" if kind == "control" else "ieee-single")
        profile = get_profile(profile or default).name
        text = _json(table)
        candidate = Candidate(text, kind, profile, base_dir, source_path, source_revision)
        candidate_id = _digest(_json([text, profile, str(base_dir),
                                     str(source_path) if source_path else None, source_revision]))
        with self._lock:
            self._candidates.setdefault(candidate_id, candidate)
        return self.inspect_candidate(candidate_id, include_table=False)

    def capabilities(self) -> dict:
        """Report currently installed export tools and the candidate operations."""
        from . import templates
        from .control.render import available as control_templates
        from .runtime import find_tool
        from .style_presets import names as style_names

        latex = find_tool("pdflatex") is not None
        poppler = find_tool("pdftocairo") is not None
        circuits = templates.available()
        return {
            "document_kinds": ["circuit", "control"],
            "paper_architecture": {"purpose": "architecture", "reference": "table_reference(kind='architecture')",
                                   "source": "architecture object or workspace JSON path",
                                   "new_defaults": {"style": "light", "header": "corner"}},
            "paper_framework": {"purpose": "framework", "reference": "table_reference(kind='framework')",
                                "source": "framework object or workspace JSON path"},
            "templates": {"circuit": sorted(circuits), "control": sorted(control_templates())},
            "template_titles": {name: tpl.TITLE for name, tpl in circuits.items()},
            "templates_with_simulation": sorted(name for name, tpl in circuits.items()
                                                if getattr(tpl, "table", {}).get("simulation")),
            "simulation_presets": ["buck", "boost"],
            "profiles": list(PROFILES),
            "style_presets": style_names(),
            "formats": list(ALL_FORMATS),
            "available_formats": [fmt for fmt in ALL_FORMATS if fmt == "tex" or
                                  (latex and (fmt == "pdf" or poppler))],
            "workspace": str(self.root),
            "unattended": self.unattended,
            "blind": self.blind,
            "paper_library": ({"enabled": False} if self.paper_library is None else
                              {"enabled": True, "entries": len(self.paper_library.entries),
                               "tool": "paper_references"}),
            "output_dir": str(self.output_dir),
            "operations": ["list_documents", "read_document", "create_from_template", "create_candidate", "inspect_candidate",
                           "edit_candidate", "figure_objects", "quick_edit", "validate_candidate", "compare_candidates", "save_candidate",
                           "render_candidate", "apply_mono_preset", "apply_paper_look", "apply_style_preset", "arrange_control",
                           "insert_series_modules", "compose_paper_view", "publish_paper_figure", "revise_paper_stage",
                           "preview_paper_figures", *([] if self.blind else ["paper_references"]),
                           "compose_closed_loop_figure", "compose_power_figure", "compose_overview_figure", "compose_paper_draft",
                           "polish_control_figure", "read_figure_style", "draw_in_style", "scene_figure_guide", "draw_scene_figure",
                           "simulate_candidate",
                           "export_simulation_model", "identify_modes", "analyse_loop", "stress_table", "efficiency_estimate", "choose_parts", "design_magnetics",
                           "table_reference", "design_spec_guide", "check_design_spec", "save_design_spec",
                           "update_netlist", "set_simulation", "add_control_loop", "connection_baseline",
                           "run_design_cases", "check_calculation", "measure_waveform", "export_waveform_figure", "export_harmonic_figure", "export_data_figure", "check_device_meter", "check_setpoint_sweep", "recheck_half_step", "extend_run", "job_status", "read_result", "cleanup_outputs",
                           "check_steady", "compare_models", "plan_evidence", "close_out", "design_review", "checkpoint", "size_components",
                           "tune_controller",
                           "bench_test_steps", "generate_firmware"],
            "adoption": "Return the candidate table to the editor for version-checked adoption and undo.",
        }

    def list_documents(self, offset: int = 0) -> dict:
        """List top-level JSON filenames in the folder selected in the launcher."""
        if offset < 0:
            raise ValueError("offset must be nonnegative.")
        names = sorted((p.name for p in self.root.iterdir() if p.suffix.lower() == ".json"
                        and p.is_file() and p.resolve().is_relative_to(self.root)), key=str.casefold)
        page = names[offset:offset + 50]
        end = offset + len(page)
        return {"files": page, "total": len(names), "next_offset": end if end < len(names) else None}

    def read_document(self, path: str | None = None, profile: str | None = None) -> dict:
        """Read a saved JSON drawing and return its table plus an immutable candidate ID."""
        if path is None:
            listing = self.list_documents()
            if listing["total"] != 1:
                raise ValueError(f"Expected one JSON in the selected folder, found {listing['total']}.")
            path, = listing["files"]
        source = self._path(path)
        if source.suffix.lower() != ".json":
            raise ValueError("Choose a .json drawing file.")
        table = json.loads(source.read_text(encoding="utf-8-sig"))
        result = self._store(table, profile, source.parent, source, _digest(_json(table)))
        # Older circuit files can omit their paper width. Some only validate at two columns.
        if (profile is None and not table.get("profile") and result["profile"] == "ieee-single"
                and not result["validation"]["ok"]):
            wide = self._store(table, "ieee-double", source.parent, source, result["source"]["revision"])
            if wide["validation"]["ok"]:
                result = wide
        result["table"] = table
        return result

    def create_candidate(self, table: dict, profile: str | None = None,
                         base_candidate_id: str | None = None, *, by_model: bool = False,
                         _derived: bool = False) -> dict:
        """Stage a complete table, optionally inheriting an existing candidate's source context.

        by_model: the table was written by the outside model (MCP create/edit), so its control
        diagrams follow the house rules (control.house): the program's look, short one-line
        text, and the program's layout for a controller bound to a circuit."""
        house = None
        if by_model:
            base = self._get(base_candidate_id) if base_candidate_id is not None else None
            if base is not None:
                # the same profile _store gives the edit: a single-column figure stays single-column
                drawn = profile or (table.get("profile") if table.get("profile") != base.table.get("profile")
                                    else base.profile)
                folder = base.source_path.parent if base.source_path else base.base_dir
                table, house = self._house(table, base.table, drawn, base.source_path, folder)
            else:
                table, house = self._house(table, None, profile, None, self.root)
        if base_candidate_id is None:
            result = self._store(table, profile, self.root)
            if not _derived:
                self.design_log.edited(None, None, self._get(result["candidate_id"]))
        else:
            base = self._get(base_candidate_id)
            if _kind(table) != base.kind:
                raise ValueError("An edited candidate must keep its document kind.")
            inherited_profile = base.profile
            if table.get("profile") != base.table.get("profile"):
                inherited_profile = table.get("profile")
            result = self._store(table, profile or inherited_profile, base.base_dir,
                                 base.source_path, base.source_revision)
            if not _derived:
                self.design_log.edited(base_candidate_id, base, self._get(result["candidate_id"]))
        if house:
            if table.get("circuit") and not result["validation"]["ok"]:
                house.update(status="接口示意，未仿真", status_hint="关联电路未通过校验，详见 validation")
            result["house_style"] = house
        return result

    def _bound_control(self, control: dict, source: Path | None = None, folder: Path | None = None) -> bool:
        """Whether a control table draws a controller that a circuit runs: its ``circuit``
        section names a local power circuit for layout, or it connects its blocks exactly as a
        controller some circuit runs: one written inline in a circuit of this session, or a
        controller file that such a circuit, or a circuit next to this table's own file, names
        in closed_loop.control.  A file name alone is not enough: an unsaved edit of the
        controller file is compared with the file as it is on disk."""
        from .control.house import controller_key
        folder = folder or (source.parent if source else self.root)
        if control.get("circuit") is not None:
            # Routing can repair the submitted geometry. Validate its actual mapping after layout.
            from .control.circuit import load_source
            try:
                load_source(control["circuit"], folder)
            except (ValueError, TypeError, KeyError):
                return False
            return True
        key = controller_key(control)
        if key is None:
            return False
        runs: list = []          # controllers circuits run: inline tables and file paths

        def named(circuit_dir: Path, loop: Any) -> None:
            if not isinstance(loop, dict):
                return
            if isinstance(loop.get("control"), dict):
                runs.append(loop["control"])
            elif isinstance(loop.get("control"), str) and loop["control"].strip():
                runs.append((circuit_dir / loop["control"]).resolve())
        with self._lock:
            candidates = list(self._candidates.values())
        for candidate in candidates:
            if candidate.kind == "circuit" and '"closed_loop"' in candidate.text:
                named(candidate.source_path.parent if candidate.source_path else candidate.base_dir,
                      candidate.table.get("closed_loop"))
        if source is not None:
            here = source.resolve()
            for path in sorted(here.parent.glob("*.json"))[:200]:
                if path == here or path.stat().st_size > 4_000_000:
                    continue
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and isinstance(data.get("closed_loop"), dict) \
                        and isinstance(data["closed_loop"].get("control"), str):
                    named(path.parent, data["closed_loop"])
        seen = set()
        for item in runs:
            if isinstance(item, Path):
                if item in seen:
                    continue
                seen.add(item)
                try:
                    item = json.loads(item.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
            if isinstance(item, dict) and controller_key({"kind": "control", **item}) == key:
                return True
        return False

    def _house_control(self, control: dict, before: dict | None, profile: str, bound: bool) -> tuple[dict, dict]:
        """A model-written control table under the house rules (see control.house)."""
        from .control.arrange import rearrange
        from .control.house import fit_groups, normalize, same_drawing, text_problems
        problems = text_problems(control, before)
        if problems:
            shown = []
            for kind in ("排版命令", "分了行", "是一句说明", "太长"):
                same = [p for p in problems if kind in p]
                shown += same[:4] + ([f"……另有 {len(same) - 4} 处同类问题（{kind}）"] if len(same) > 4 else [])
            raise ValueError("控制框图没有收下，像人画的框图只写短名称：\n" + "\n".join(shown))
        control, dropped = normalize(control, before)
        note = {"look": "论文彩色（程序统一样式）"}
        if dropped:
            note["dropped_appearance"] = dropped
            note["why"] = "颜色、边框、圆角、阴影、字号由程序统一决定，表里写的这些字段已去掉"
        if bound and same_drawing(control, before):
            note["arranged"] = "kept"
            note["layout"] = "只改了文字或外观，方框和连线保持原位"
        elif bound:
            regions = [r for r in control.get("regions") or [] if isinstance(r, dict)]
            texts = [t.get("text") for t in control.get("texts") or [] if isinstance(t, dict)]
            try:
                arranged, how = rearrange(control, profile)
            except ValueError as exc:
                raise ValueError(f"绑定到电路的控制器由程序排版，这张图排不了：{exc}") from None
            control, left_out = fit_groups(arranged, regions, profile)
            note["arranged"] = how
            note["layout"] = "绑定到电路的控制器由程序排版，方框坐标和连线拐点以返回的表为准"
            if left_out:
                note["groups_left_out"] = left_out
                note["groups_hint"] = "分组要写 members（方块 id），程序按成员重新围框；圈进非成员方块的分组不画"
            if texts:
                note["texts_left_out"] = texts
                note["texts_hint"] = "自由文字不画：信号名写在连线 label，图名写在 title（图注）"
        else:
            note["status"] = "接口示意，未仿真"
            note["status_hint"] = ("这张图没有和电路里运行的控制器对上（没有 circuit，也不是某个电路 closed_loop.control "
                                   "的同一张图）；可仿真的闭环用 add_control_loop 生成")
        return control, note

    def _house(self, table: dict, base: dict | None, profile: str | None, source: Path | None = None,
               folder: Path | None = None) -> tuple[dict, dict | None]:
        """Apply the house rules to the control diagrams in a model-written table."""
        table = deepcopy(table)
        kind = _kind(table)
        if kind == "control" and table.get("algorithm"):
            # an algorithm flowchart has its own rules (control/algorithm.py): steps may take
            # two lines and its start and end boxes are rounded; it draws no controller
            return table, None
        if kind == "control":
            before = base if isinstance(base, dict) and _kind(base) == "control" else None
            return self._house_control(table, before, profile or table.get("profile") or "ieee-double",
                                       self._bound_control(table, source, folder))
        notes = None
        for section, bound in (("closed_loop", True), ("control_view", False)):
            holder = table.get(section)
            control = holder.get("control") if isinstance(holder, dict) else None
            old = ((base or {}).get(section) or {}).get("control") if isinstance(base, dict) else None
            if not isinstance(control, dict) or control == old:
                continue
            embedded = {"kind": "control", **control}
            styled, notes = self._house_control(
                embedded, {"kind": "control", **old} if isinstance(old, dict) else None,
                control.get("profile") or "ieee-double", bound)
            if "kind" not in control:
                styled.pop("kind", None)
            holder["control"] = styled
        from .frame_fit import house_regions
        table, dropped = house_regions(table, base if isinstance(base, dict) else None)
        if dropped:
            notes = dict(notes or {})
            notes["frames_dropped"] = dropped
            notes["frames_hint"] = ("框只认 members 和 label：范围和形状由程序按成员和它们的引线算（默认矩形，"
                                    "大块空角才切成 L 型），颜色、边框、圆角由程序统一给，表里写的坐标和外观字段已去掉")
        return table, notes

    def create_from_template(self, name: str, kind: str = "circuit", profile: str | None = None,
                             simulation_preset: str | None = None, *, inspect_simulation: bool = True) -> dict:
        # Saved templates can carry artwork or waveform snapshots into the drawing directory.
        self._path("figure-assets")
        self._path("waveforms-data")
        if kind == "control":
            from .control.render import template
            if simulation_preset is not None:
                raise ValueError("Simulation presets apply to matching power circuits.")
            table = template(name, asset_dir=self.root)
        elif kind == "circuit":
            from . import templates
            from .pipeline import from_template
            from .spice import example_settings
            layout = from_template(name, asset_dir=self.root)
            profile = profile or layout.extra.get("profile") or getattr(templates.get(name), "DEFAULT_PROFILE", None)
            if simulation_preset is not None:
                layout.extra["simulation"] = example_settings(layout, simulation_preset, profile or "ieee-single")
            table = layout.to_dict()
            # the template's L, C and switching frequency are a runnable open-loop point, not a design:
            # a later run names those still unchanged (sim_setup.unsized)
            from .sim_setup import mark_unsized
            mark_unsized(table, [e["id"] for e in table.get("elements", [])], "模板默认值")
        else:
            raise ValueError("kind must be circuit or control.")
        result = self.create_candidate(table, profile)
        result["table"] = table
        # A plain render still validates the drawing, but needs no SPICE deck.
        if kind == "circuit" and inspect_simulation:
            note = getattr(templates.get(name), "SIMULATION_NOTE", "")
            if simulation_preset is None and note:
                result["simulation_note"] = note
            result["simulation"] = self._readiness(result["candidate_id"])
        return result

    def _readiness(self, candidate_id: str) -> dict:
        """Whether a circuit candidate can be simulated as it stands, and what is missing."""
        from .simulation_readiness import inspect
        candidate = self._get(candidate_id)
        if not isinstance(candidate.table.get("simulation"), dict):
            return {"ready": False, "issues": [{"target": "simulation", "message": "还没有仿真参数：调用 set_simulation(fill_defaults=true) 填默认值，再改成设计值"}]}
        try:
            report = inspect(Layout.from_dict(candidate.table), candidate.profile, candidate.base_dir)
        except (ValueError, KeyError, TypeError) as exc:
            return {"ready": False, "issues": [{"target": "drawing", "message": str(exc)}]}
        from .sim_setup import check_legs
        legs = check_legs(Layout.from_dict(candidate.table), candidate.table["simulation"].get("components") or {})
        return {"ready": report["ready"] and not legs, "issues": report["issues"] + legs, "ground": report["ground"],
                "channels": report["channels"], "transient": report["transient"]}

    def update_netlist(self, candidate_id: str) -> dict:
        """The editor's "Update netlist from drawing": the drawn connections become the netlist."""
        from .sim_setup import drawn_netlist
        candidate = self._get(candidate_id)
        if candidate.kind != "circuit":
            raise ValueError("网表只属于电路候选")
        netlist, changes = drawn_netlist(Layout.from_dict(candidate.table), candidate.profile)
        table = deepcopy(candidate.table)
        table["netlist"] = netlist
        result = self.create_candidate(table, base_candidate_id=candidate_id)
        result["changes"] = changes
        result["netlist"] = netlist
        result["simulation"] = self._readiness(result["candidate_id"])
        return result

    def set_simulation(self, candidate_id: str, ground: str | None = None, components: dict | None = None,
                       transient: dict | None = None, probes: list | None = None,
                       fill_defaults: bool = False) -> dict:
        """Change a circuit candidate's simulation section; report each change and readiness."""
        from .sim_setup import update_simulation
        candidate = self._get(candidate_id)
        if candidate.kind != "circuit":
            raise ValueError("仿真参数只属于电路候选")
        table, changes = update_simulation(candidate.table, ground=ground, components=components,
                                           transient=transient, probes=probes, fill=fill_defaults)
        result = self.create_candidate(table, base_candidate_id=candidate_id)
        result["changes"] = changes
        result["simulation"] = self._readiness(result["candidate_id"])
        if result["validation"]["ok"]:
            # the controller's limits against this run's load, and the run's energy budget (load_rating.py)
            from .load_rating import check
            if (rating := check(table, self._review.get("spec"))) and not rating["ok"]:
                result["load_rating"] = rating
        return result

    def add_control_loop(self, candidate_id: str, kind: str, params: dict | None = None) -> dict:
        """Generate a multi-output controller for the circuit and bind it as closed_loop."""
        from . import sense_cancel
        from .control_loops import build
        candidate = self._get(candidate_id)
        if candidate.kind != "circuit":
            raise ValueError("控制器要绑定到电路候选")
        made = build(kind, candidate.table, params)
        # channels of one protection or comparator are added up: said, with what the wiring makes of the sum
        for row in sense_cancel.check(made["table"], candidate.profile, candidate.base_dir):
            made["notes"].append(row["text"] + (f"。{sense_cancel.advice(row)}" if row["cancels"] else ""))
        # The standalone diagram starts in the owner-approved paper look (rounded tinted
        # blocks with a shadow, black text), as the composed figure draws the same controller;
        # so does the controller kept in the circuit (closed_loop.control), so a figure exported
        # from the saved project looks the same (12-08 trial run: the outside model exported the
        # project's own table and got cyan and yellow tags in black frames).  Only appearance
        # fields change: the simulation is the same.
        from .control.house import look
        control = self.create_candidate(look(deepcopy(made["control"])))
        table = made["table"]
        if isinstance((table.get("closed_loop") or {}).get("control"), dict):
            table = deepcopy(table)
            look(table["closed_loop"]["control"])
        result = self.create_candidate(table, base_candidate_id=candidate_id)
        result.update(control_candidate_id=control["candidate_id"], loops=made["loops"], notes=made["notes"],
                      map=made["map"], simulation=self._readiness(result["candidate_id"]))
        if "slowest_loop_hz" in made:
            result["slowest_loop_hz"] = made["slowest_loop_hz"]
        if "input_limit" in made:
            result["input_limit"] = made["input_limit"]
        for key in ("start_chain", "logic", "signals", "pll", "gfm", "layout"):   # generic: the start chain; each logic / signals item's recordable signal; the PLLs
            if key in made:
                result[key] = made[key]
        if "load_rating" in made:
            result["load_rating"] = made["load_rating"]
        if "gains" in made:      # the circuit already carried this controller: kept, or re-tuned and said
            result["gains"] = made["gains"]
        return json.loads(json.dumps(result, default=float))

    @run_budget.workspace_operation
    def choose_parts(self, candidate_id: str, parts: dict | None = None, tj_c: float = 100.0,
                     gate: dict | None = None, auxiliary: Any = "auto", material: str = "N87",
                     window: str = "last:8", inductor: str = "smallest", worst_cases: list | None = None,
                     should_stop=None) -> dict:
        """Pick real parts from the built-in datasheet library and bind them (see parts.choose)."""
        from . import parts as parts_module
        from .layout import Layout
        candidate = self._get(candidate_id)
        if candidate.kind != "circuit":
            raise ValueError("选器件要对电路候选调用")
        if not self.validate_candidate(candidate_id)["ok"]:
            raise ValueError("校验未通过，请先修正候选")
        new, report, files = parts_module.choose(
            candidate.table, Layout.from_dict(candidate.table), parts=parts, tj_c=tj_c, gate=gate,
            auxiliary_items=auxiliary, material=material, window=window, profile=candidate.profile,
            base_dir=candidate.base_dir, should_stop=should_stop, inductor=inductor, worst_cases=worst_cases)
        written = []
        for rel, data in files.items():
            path = self._path(Path(candidate.base_dir) / rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            written.append(str(path))
        result = self.create_candidate(new, base_candidate_id=candidate_id)
        result.update(parts=report, files=written, simulation=self._readiness(result["candidate_id"]),
                      next_step=parts_module.next_step(report))
        return json.loads(json.dumps(result, default=float))

    def insert_series_modules(self, candidate_id: str, insertions) -> dict:
        from .series_insert import insert
        candidate = self._get(candidate_id)
        table, changes = insert(candidate.table, candidate.profile, insertions)
        return {**self.create_candidate(table, base_candidate_id=candidate_id), **changes}

    def inspect_candidate(self, candidate_id: str, include_table: bool = True) -> dict:
        """Return a candidate's source revision, validation and optionally its full table."""
        candidate = self._get(candidate_id)
        result = {
            "candidate_id": candidate_id, "revision": candidate.revision,
            "kind": candidate.kind, "profile": candidate.profile,
            "base_dir": str(candidate.base_dir),
            "source": {"path": str(candidate.source_path), "revision": candidate.source_revision}
            if candidate.source_path else None,
            "validation": self.validate_candidate(candidate_id),
        }
        if include_table:
            result["table"] = candidate.table
        if evidence := self.design_log.evidence(candidate):
            result["evidence"] = evidence
        if result["validation"]["ok"] and (limit := candidate.input_limit()):
            result["input_limit"] = limit
        if (connections := self._connections(candidate)) is not None:
            result["connections"] = connections
        return result

    def _connections(self, candidate: Candidate, design: str | None = None, full: bool = False) -> dict | None:
        """Where a circuit stands against the wiring its owner confirmed (connection_baseline.py)."""
        if candidate.kind != "circuit":
            return None
        from . import connection_baseline
        return connection_baseline.status(
            [candidate.base_dir, self.root], candidate.table, candidate.profile, design=design, full=full,
            document=candidate.source_path)

    def _confirmed_wiring(self, candidate: Candidate, unconfirmed_wiring: bool = False) -> dict | None:
        """The connection status for an export; a drawing that differs from its baseline is not exported."""
        connections = self._connections(candidate)
        if connections and not unconfirmed_wiring and (
                connections["status"] == "不一致" or connections.get("binding_conflict")):
            raise ValueError("未出图。" + connections["text"] + connections["next_step"]
                             + "。只想先看草图，加 unconfirmed_wiring=true，结果会标明接线未确认")
        return connections

    def connection_baseline(self, candidate_id: str, action: str = "check", design: str | None = None,
                            owner_words: str | None = None, proposal_id: str | None = None) -> dict:
        """Compare a circuit with the wiring its owner confirmed, or record the owner's confirmation."""
        from . import connection_baseline as baseline
        if action not in ("check", "propose", "confirm", "history"):
            raise ValueError("action 是 check（比对）、propose（取确认页）、confirm（记下用户的确认）或 history（看各版）")
        candidate = self._get(candidate_id)
        if candidate.kind != "circuit":
            raise ValueError("接线基准只用于电路图")
        folders = [candidate.base_dir, self.root]
        document = candidate.source_path
        if action == "history":
            return baseline.history(folders, design=design)
        if action == "check":
            return {"candidate_id": candidate_id, **self._connections(candidate, design, full=True)}
        if action == "confirm" and self.unattended:
            raise ValueError("无人模式不能确认接线基准：确认只能来自用户本人。交付时如实写未核对或不一致")
        report = self.validate_candidate(candidate_id)
        if not report["ok"]:
            raise ValueError("先修正这张图的校验错误，再确认接线：" + _error_summary(report))
        if action == "propose":
            page = baseline.propose(folders, candidate.table, candidate.profile, document=document, design=design)
            if "proposal_id" in page:
                page["next_step"] = ("把 page 原样给用户看并等回复。用户确认后调用 connection_baseline(action=\"confirm\", "
                                     "proposal_id=..., owner_words=用户回复的原话)；用户要改就照改，再取新的确认页")
            return {"candidate_id": candidate_id, **page}
        if not proposal_id:
            raise ValueError("proposal_id 填 action=\"propose\" 返回、且已给用户看过的那一页的编号")
        if document is not None:
            try:
                saved_revision = _digest(_json(json.loads(document.read_text(encoding="utf-8-sig"))))
            except (OSError, ValueError):
                raise ValueError("电路文件已不可读，请重新读取并核对接线") from None
            if saved_revision not in (candidate.source_revision, candidate.revision):
                raise ValueError("电路文件已变更，请重新读取并取得接线确认页")
        saved = baseline.confirm(folders, candidate.table, candidate.profile, proposal_id=proposal_id,
                                 owner_words=owner_words or "", write_to=candidate.base_dir, document=document,
                                 revision=candidate.revision, design=design)
        return {"candidate_id": candidate_id, **saved, "connections": self._connections(candidate, saved["design"])}

    def edit_candidate(self, candidate_id: str, changes: list[dict[str, Any]], *, by_model: bool = False) -> dict:
        """Set fields on a copy. Each change has path (keys/zero-based indices) and value.

        Parent containers must exist. Replace a whole list to add/remove entries,
        or use create_candidate for a completely rewritten table.
        """
        candidate = self._get(candidate_id)
        table = candidate.table
        differences = []
        if not isinstance(changes, list) or not changes:
            raise ValueError("changes must be a nonempty list of {path, value} objects.")
        for change in changes:
            if not isinstance(change, dict) or set(change) != {"path", "value"}:
                raise ValueError("Each change must contain exactly path and value.")
            path = change["path"]
            if not isinstance(path, list) or not path:
                raise ValueError("A change path must be a nonempty list of keys or indices.")
            parent = table
            for index, key in enumerate(path):
                is_object = isinstance(parent, dict) and isinstance(key, str)
                is_item = isinstance(parent, list) and type(key) is int and 0 <= key < len(parent)
                if not (is_object or is_item):
                    raise ValueError(f"Invalid change path {path!r} at {key!r}.")
                if index < len(path) - 1:
                    if is_object and key not in parent:
                        raise ValueError(f"Missing parent in change path {path!r}.")
                    parent = parent[key]
                else:
                    existed = is_item or key in parent
                    differences.append({"path": path, "existed": existed,
                                        "before": deepcopy(parent[key]) if existed else None,
                                        "after": deepcopy(change["value"])})
                    parent[key] = deepcopy(change["value"])
        result = self.create_candidate(table, base_candidate_id=candidate_id, by_model=by_model)
        result["changes"] = differences
        result["base_candidate_id"] = candidate_id
        return result

    def validate_candidate(self, candidate_id: str, *, allow_missing_source: bool = False) -> dict:
        """Run the product checker on the exact candidate table and selected print profile."""
        candidate = self._get(candidate_id)
        prof = get_profile(candidate.profile)
        try:
            if candidate.kind == "control":
                from .control.check import check
                report = check(candidate.table, prof).to_dict()
                if report["ok"] and candidate.table.get("circuit"):
                    from .control.circuit import validate_binding
                    validate_binding(candidate.table, candidate.base_dir, allow_missing=allow_missing_source)
                return report
            from .validate import Issue, check
            layout = Layout.from_dict(candidate.table)
            report = check(layout, prof)
            if "closed_loop" in candidate.table:
                # Simulation and the closed-loop composition read it; report a broken one now.
                from .closed_loop import add_issue
                add_issue(report, layout, candidate.base_dir)
            if "control_view" in candidate.table:
                # Rendering prepares the referenced controller; check it here as the CLI does.
                from .control_view import prepare
                try:
                    prepare(layout, prof, report.scale, candidate.base_dir)
                except ValueError as exc:
                    if not any(i.code == "bad-control-view" for i in report.issues):
                        report.issues.append(Issue("bad-control-view", str(exc)))
            return report.to_dict()
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            return {"ok": False, "issues": [{"code": "invalid-table", "level": "error",
                                            "message": str(exc)}]}

    def save_candidate(self, candidate_id: str, filename: str | None = None) -> dict:
        """Save a checked copy next to its source, preserving relative references and existing files."""
        candidate = self._get(candidate_id)
        report = self.validate_candidate(candidate_id)
        if not report["ok"]:
            raise ValueError("Fix the candidate's validation errors before saving a copy: " + _error_summary(report))
        if filename is None:
            stem = candidate.source_path.stem if candidate.source_path else "drawing"
            filename = f"{stem}-agent-{candidate.revision[:12]}.json"
        if Path(filename).name != filename or "/" in filename or "\\" in filename or ":" in filename:
            raise ValueError("filename must be a plain .json filename.")
        target = self._path(candidate.base_dir / filename)
        if target.suffix.lower() != ".json":
            raise ValueError("filename must end in .json.")
        payload = (json.dumps(candidate.table, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        # Windows rename refuses replacement, including on filesystems without hard links.
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".candidate-", delete=False) as stream:
            temporary = Path(stream.name)
        try:
            temporary.write_bytes(payload)
            try:
                if os.name == "nt":
                    temporary.rename(target)
                else:
                    os.link(temporary, target)
            except FileExistsError:
                if target.read_bytes() != payload:
                    raise ValueError("That filename already contains different content. Choose a new filename.")
        finally:
            temporary.unlink(missing_ok=True)
        result = {"candidate_id": candidate_id, "revision": candidate.revision,
                  "path": str(target), "sha256": hashlib.sha256(payload).hexdigest(), "validation": report}
        if candidate.kind == "circuit":
            self.design_log.saved(candidate, target)
        if evidence := self.design_log.evidence(candidate):
            result["evidence"] = evidence
        if (connections := self._connections(candidate)) is not None:
            result["connections"] = connections
        return result

    def compose_closed_loop_figure(self, candidate_id: str, purpose: str, simulation_csv: str | None = None,
                                   language: str | None = None, control_source: str | None = None,
                                   signal_style: str = "arrow", control_look: str = "paper",
                                   control_lines: str | None = None) -> dict:
        """Stage a paper composition using the actual controller or an input-step run.

        control_source: a control diagram JSON in the project, shown (not simulated) when
        the circuit has no closed_loop.  signal_style "sensor" marks the sampling points
        with sensor rings and voltage taps instead of current arrows and text.  control_look
        "paper" draws the controller in the tinted paper look; "as_is" keeps its colours.
        control_lines: which result of polish_control_figure draws the controller (_control_lines)."""
        return self._compose(candidate_id, purpose, simulation_csv, language, control_source, signal_style,
                             control_look, control_lines)

    def compose_power_figure(self, candidate_id: str, language: str | None = None) -> dict:
        """Stage a power panel with checked three-phase placement inferred from connectivity."""
        return self._compose(candidate_id, "power", language=language)

    def compose_overview_figure(self, candidate_id: str, waveforms: list[dict] | None = None, control: bool = True,
                                style: str | None = None, language: str | None = None, titles: dict | None = None,
                                hide: list[str] | None = None, control_lines: str | None = None,
                                arrangement: dict | None = None) -> dict:
        """Stage one page of a project: circuit with its controller, and the waveform figures exported for it."""
        from .editor.figure_output import request
        from .overview_plan import plan
        candidate = self._get(candidate_id)
        path = candidate.source_path or candidate.base_dir / "drawing.json"
        items = self._beside(path, waveforms)
        lines, told = self._control_lines(candidate, control_lines, beside=path) if control else (None, None)
        proposal = plan(candidate.table, candidate.profile, path, folder=self.output_dir, waveforms=items, control=control,
                        style=self._preset(style), language=language, titles=titles, hide=hide, lines=lines, arrangement=arrangement)
        if told:
            proposal["evidence"]["control_lines"] = told
        comp = proposal["composition"]
        saved = request(proposal["table"], proposal["table"]["profile"], path, self.output_dir,
                        {"action": "save-composition", "composition": comp})
        result = self.create_candidate(saved["table"], proposal["table"]["profile"], base_candidate_id=candidate_id)
        return {**result, "composition_id": comp["id"], "sources": saved["sources"], "evidence": proposal["evidence"]}

    def _control_lines(self, candidate: Candidate, asked: str | None, beside: Path | None = None) -> tuple:
        """(the result of polish_control_figure that draws the controller, or None; what to say about it).

        ``asked``: None takes the newest one that still says what the project says, "project" the project's own lines,
        anything else names a result, which is refused once the controller has changed.  ``beside``: the project file a
        composition is kept in; the result is then named from its folder."""
        from . import polished_lines
        loop = candidate.table.get("closed_loop")
        control = loop.get("control") if isinstance(loop, dict) else None
        if asked in ("", "auto"):
            asked = None
        if asked == "project" or asked is None and not isinstance(control, dict):
            return None, None
        if not isinstance(control, dict):
            raise ValueError("control_lines 只用于直接写在 closed_loop.control 里的控制图")
        if asked is not None:
            file = self._path(asked)
            polished_lines.dressed(control, polished_lines.load(file))       # says what is wrong with it
            found = polished_lines.drawing_of(file)
        else:
            try:
                found, old = polished_lines.find(self._path(self.output_dir), control, self._project_name(candidate))
            except polished_lines.LinesError:
                return None, None               # the figure's own check says what is wrong with the diagram
            if found is None:
                return None, {"used": None, "note": old} if old else polished_lines.note(control)
        shown = found.resolve().relative_to(self.root.resolve()).as_posix()
        if beside is None:
            return found, {"used": shown}
        home = beside.parent.resolve()
        if not found.resolve().is_relative_to(home):
            why = f"改过走线的控制图 {shown} 不在工程文件所在的目录里，请把工程存到工作目录的顶层"
            if asked is not None:
                raise ValueError(why)
            return None, {"used": None, "note": why + "；这张图用的是工程里原来的走线"}
        return found.resolve().relative_to(home).as_posix(), {"used": shown}

    def _lines_to_review(self, candidate: Candidate) -> dict:
        """What the export of a controller with the project's own lines adds: the lines nobody has looked over yet, or the
        better drawing there is already."""
        from . import polished_lines
        control = candidate.table if candidate.kind == "control" else (candidate.table.get("closed_loop") or {}).get("control")
        if not isinstance(control, dict) or control.get("algorithm"):
            return {}
        try:
            found, old = polished_lines.find(self._path(self.output_dir), control, self._project_name(candidate))
        except polished_lines.LinesError:
            return {}
        if found:
            return {"line_review": {"note": f"这张图用的是工程里原来的走线；改好的在 {found.parent.relative_to(self.root).as_posix()}，交图用那一份"}}
        told = {"note": old} if old else polished_lines.note(control)
        return {"line_review": told} if told else {}

    def _project_name(self, candidate: Candidate) -> str | None:
        """The project's file as the results of polish_control_figure name it: from the workspace, since two folders may each
        have a buck.json.  None while the candidate has no file yet."""
        file = candidate.source_path
        if file is None:
            return None
        file, root = file.resolve(), self.root.resolve()
        return file.relative_to(root).as_posix() if file.is_relative_to(root) else file.name

    def polish_control_figure(self, candidate_id: str, name: str, changes: dict | None = None, start: str | None = None,
                              formats: list[str] | None = None, unconfirmed_wiring: bool = False) -> tuple[dict, bytes | None]:
        """Look over the lines of a controller's figure: what the caller wants moved is drawn, checked against the project
        and kept as a result of its own.  Neither the candidate nor the project file changes."""
        from . import polished_lines
        from .style_presets import controller_of
        candidate = self._get(candidate_id)
        connections = self._confirmed_wiring(candidate, unconfirmed_wiring)
        table, look, status = candidate.table, None, {}
        if candidate.kind == "control":
            control = table
            if not control.get("algorithm") and not self._bound_control(control, candidate.source_path, candidate.base_dir):
                status = {"status": "接口示意，未仿真", "status_of": "控制框图"}
        else:
            loop = table.get("closed_loop")
            control = loop.get("control") if isinstance(loop, dict) else None
            if isinstance(control, str):
                raise ValueError(f"控制器在单独的文件 {control} 里：先 read_document 读那张控制图，再用它的 candidate_id")
            if not isinstance(control, dict):
                raise ValueError("这个电路没有绑定控制图（closed_loop.control）")
            look = controller_of(table, candidate.profile)
        if start not in (None, "", "auto", "project"):
            start = str(self._path(start))
        else:
            start = "project" if start == "project" else None
        if connections:
            status["connections"] = connections
        result, png = polished_lines.make(
            control, name=name, output=self._path(self.output_dir), asked=changes, start=start, formats=formats, look=look,
            profile=candidate.profile if candidate.kind == "control" else None, base_dir=candidate.base_dir,
            project=self._project_name(candidate), status=status)
        return result, png

    def _beside(self, path: Path, waveforms: list[dict] | None) -> list[dict] | None:
        """Waveform projects named from the workspace, renamed from the folder of the project at ``path``."""
        if waveforms is None:
            return None
        home = path.parent.resolve()
        return [{**w, "source": self._path(w["source"]).relative_to(home).as_posix()
                 if self._path(w["source"]).is_relative_to(home) else w["source"]} for w in waveforms]

    def compose_paper_draft(self, candidate_id: str, name: str = "paper", title: str | None = None,
                            sections: dict | None = None, waveforms: list[dict] | None = None,
                            results: list[str] | None = None, references: str | None = None,
                            numbers: dict | None = None, overview: bool | None = None, style: str | None = None,
                            figures: list[dict] | None = None, control_lines: str | None = None,
                            columns: dict | None = None, look: str | None = None) -> dict:
        """An IEEE two-column draft of a project in a new folder: source, figures, Overleaf zip and PDF."""
        from .paper_draft import publish
        candidate = self._get(candidate_id)
        path = candidate.source_path or candidate.base_dir / "drawing.json"
        lines, told = self._control_lines(candidate, control_lines)
        draft = publish(candidate.table, candidate.profile, path, self.output_dir, name=name, title=title, sections=sections,
                       waveforms=self._beside(path, waveforms),
                       results=None if results is None else [self._path(f) for f in results],
                       references=references, numbers=numbers, overview=overview, style=self._preset(style), folders=[self.output_dir], columns=columns,
                       figures=figures and [{**f, "source": str(self._path(f["source"]))} if isinstance(f, dict) and isinstance(f.get("source"), str) else f
                                            for f in figures], lines=lines, look=look)
        return {**draft, "control_lines": told} if told else draft

    def _compose(self, candidate_id, purpose, simulation_csv=None, language=None, control_source=None,
                 signal_style="arrow", control_look="paper", control_lines=None):
        from .closed_loop_figure import plan
        from .editor.figure_output import request
        candidate = self._get(candidate_id)
        path = candidate.source_path or candidate.base_dir / "drawing.json"
        csv = self._path(simulation_csv) if simulation_csv is not None else None
        raw = candidate.table
        lines, told = self._control_lines(candidate, control_lines, beside=path) if purpose == "control" else (None, None)
        proposal = plan(raw, candidate.profile, path, purpose, csv, language=language,
                        control_source=control_source, signal_style=signal_style, control_look=control_look, lines=lines)
        if told and (lines is None or any(p.get("lines") for p in proposal["composition"]["subfigures"])):
            proposal["evidence"]["control_lines"] = told
        raw = proposal.get("table", raw)
        if purpose == "power":
            raw["profile"] = candidate.profile
        comp = proposal["composition"]
        if csv is not None and "waveform" not in raw:
            # Make the first attached run available to the editor's waveform workspace too.
            raw["waveform"] = comp["subfigures"][0]["waveform"]
        saved = request(raw, candidate.profile, path, self.output_dir,
                        {"action": "save-composition", "composition": comp})
        result = self.create_candidate(saved["table"], base_candidate_id=candidate_id)
        return {**result, "composition_id": comp["id"], "sources": saved["sources"], "evidence": proposal["evidence"]}

    def compose_paper_view(self, candidate_id: str, intent: str = "auto",
                           focus_instance: str | None = None, profile: str | None = None,
                           ripple_rail: str | None = None, language: str | None = None) -> dict:
        from .paper_views import compose
        candidate = self._get(candidate_id)
        path = candidate.source_path or candidate.base_dir / "drawing.json"
        table = candidate.table
        waveform = table.get("waveform")
        if intent == "principle" and isinstance(waveform, dict) and isinstance(waveform.get("source"), str):
            self._path(path.parent / waveform["source"])
        selected = get_profile(profile or candidate.profile).name
        try:
            plan = compose(table, selected, path, intent=intent, focus_instance=focus_instance,
                           ripple_rail=ripple_rail, language=language, prefer_front=True)
        except ValueError as first_error:
            if profile is not None or table.get("profile") or selected != "ieee-single" or candidate.kind != "circuit":
                raise
            try:
                plan = compose(table, "ieee-double", path, intent=intent, focus_instance=focus_instance,
                               ripple_rail=ripple_rail, language=language, prefer_front=True)
            except ValueError:
                raise first_error from None
            plan["notes"].append("原工程未指定栏宽，单栏检查未通过，已采用通过检查的双栏版式")
        staged = self.create_candidate(plan.pop("table"), base_candidate_id=candidate_id)
        return {**staged, **plan}

    def preview_paper_figures(self, candidate_id=None, *, path=None, purpose="auto", profile=None,
                              language=None, compare=True, mono=True, palette="duo", slanted_bus=False,
                              framework=None, architecture=None):
        """Native paper views with guarded sources, real print checks and a monochrome proof."""
        if framework is not None and purpose != "framework":
            raise ValueError("请用 purpose=framework 传框架图")
        if architecture is not None and purpose != "architecture":
            raise ValueError("请用 purpose=architecture 传系统架构图")
        if purpose in ("framework", "architecture"):
            from . import research_framework
            if candidate_id is not None or slanted_bus or palette != "duo" or language is not None:
                raise ValueError("独立图使用表中的文字与颜色，请勿传电路候选或电路样式")
            source = architecture if purpose == "architecture" else framework
            return research_framework.preview(self, source, path, profile, mono, purpose)
        from .paper_review import preview
        if candidate_id is not None and path is not None:
            raise ValueError("请选择工程文件或一个候选")
        if candidate_id is None:
            candidate_id = self.read_document(path, profile)["candidate_id"]
        self._confirmed_wiring(self._get(candidate_id))
        return preview(self, candidate_id, purpose, profile, language, compare, mono, palette, slanted_bus,
                       include_references=not self.blind)

    def publish_paper_figure(self, intent: str, path: str | None = None,
                             candidate_id: str | None = None, ripple_rail: str | None = None) -> dict:
        """Deliver a native drawing and its vector exports using the standard composition workflow."""
        if intent not in ("principle", "structure"):
            raise ValueError("请选择 principle（工作原理图）或 structure（系统结构框图）")
        if path is not None and candidate_id is not None:
            raise ValueError("请选择已有候选或工程文件中的一个")
        if candidate_id is None:
            candidate_id = self.read_document(path)["candidate_id"]
        self._confirmed_wiring(self._get(candidate_id))
        view = self.compose_paper_view(candidate_id, intent, ripple_rail=ripple_rail)
        exports = [self.render_candidate(view["candidate_id"], ["pdf", "svg"], identifier)
                   for identifier in view["composition_ids"]]
        return {"project": self.save_candidate(view["candidate_id"]), "exports": exports,
                "presentation": view["presentation"], "oversized_panels": view["oversized_panels"],
                "notes": view["notes"]}

    def revise_paper_stage(self, request: str, path: str | None = None) -> dict:
        """Replace a stage and publish the first whole-system figure without client-selected views."""
        from .stage_replacement import replace
        from .figure_composition import sources
        if path is None:
            listing = self.list_documents()
            if listing["total"] > 1 and listing["next_offset"] is None:
                # A closed-loop project often has one circuit and a companion control drawing.
                circuits = [name for name in listing["files"] if
                            _kind(json.loads(self._path(name).read_text(encoding="utf-8-sig"))) == "circuit"]
                if len(circuits) == 1:
                    path = circuits[0]
        initial = self.read_document(path)
        original = self._get(initial["candidate_id"])
        profile = original.table.get("profile") or "ieee-double"
        table, change = replace(original.table, request, profile)
        # Honour a saved whole-system manuscript that already has a detail of this instance.
        # A connections-only sheet or a waveform page is not a substitute for the main circuit.
        saved = table.get("figure", {}).get("compositions", [])
        prior = next((c for c in saved if any(p["kind"] in ("circuit", "phase_system") and not p.get("source")
                       for p in c["subfigures"]) and any(p.get("instance") == change["instance"]
                       for p in c["subfigures"] if p["kind"] == "detail")), None)
        if prior:
            _, refs = sources(table, profile, original.source_path, prior)
            if any(r["status"] != "current" for r in refs):
                raise ValueError("现有整机图含失效的子图来源，请先核对")
            candidate = self.create_candidate(table, profile, initial["candidate_id"])
            composition, selection = prior["id"], "saved whole-system layout"
        else:
            staged = self.create_candidate(table, profile, initial["candidate_id"])
            candidate = self.compose_paper_view(staged["candidate_id"], profile=profile)
            composition, selection = candidate["composition_id"], candidate["presentation"]
        # the owner asked for this stage change: it is exported, and connections says it is not the baseline
        export = self.render_candidate(candidate["candidate_id"], ["pdf", "svg"], composition, unconfirmed_wiring=True)
        return {"request": request, "source": str(original.source_path), "replacement": change,
                "selection": selection, "project": self.save_candidate(candidate["candidate_id"]), "exports": [export]}

    def compare_candidates(self, base_candidate_id: str, candidate_id: str) -> dict:
        """Report, never refuse, how a figure differs from its source, plus printed-layout checks."""
        from .figure_candidates import verify_control
        from .figure_report import figure_report
        base, candidate = self._get(base_candidate_id), self._get(candidate_id)
        if base.kind != candidate.kind:
            raise ValueError("两个候选应同为电路图或同为控制框图")
        if candidate.kind == "control":
            report = verify_control(base.table, candidate.table, base.profile, candidate.profile, free=True)["report"]
        else:
            report = figure_report(base.table, candidate.table, base.profile, candidate.profile)
        return {"base_candidate_id": base_candidate_id, "candidate_id": candidate_id, **report}

    def _paper_view(self, candidate: Candidate) -> Path:
        if candidate.kind == "control":
            raise ValueError("论文图上的位移用于电路工程里的组合图，控制框图直接用快改命令")
        return candidate.source_path or candidate.base_dir / "drawing.json"

    TYPESET_KEPT = 32       # measured views remembered per session; one entry is a few numbers

    def _unmoved_view(self, candidate: Candidate, composition_id: str, directory: Path, mono: bool = False,
                      placed=()) -> dict:
        """Typeset a paper view without its hand moves; the PDF and, per panel, the scale TeX used
        and the scale estimated before typesetting. The result is remembered for this session."""
        from .compile import build
        from .figure_composition import render as render_panels
        from .paper_placement import tag_reference, typeset_scales, without_moves
        path = self._paper_view(candidate)
        plain_table, plain_comp = without_moves(candidate.table, composition_id)
        tex, panels = render_panels(plain_table, candidate.profile, path, plain_comp, mono=mono, for_export=True)
        tex, targets = tag_reference(tex, placed)
        log = Path(directory) / "unmoved.log"
        pdf = build(tex, Path(directory) / "unmoved", "figure", ("pdf",), log_path=log)["pdf"]
        typeset = typeset_scales(log.read_text(errors="replace"))
        found = {"typeset": typeset, "estimate": {row["index"]: row["scale"] for row in panels}}
        key = hashlib.sha256(json.dumps([plain_table, candidate.profile, composition_id, str(path)], sort_keys=True,
                                        ensure_ascii=False, default=str).encode()).hexdigest()
        if len(self._typeset) >= self.TYPESET_KEPT:
            self._typeset.pop(next(iter(self._typeset)), None)
        self._typeset[key] = found
        return {**found, "pdf": pdf, "targets": targets}

    def _typeset_view(self, candidate: Candidate, composition_id: str) -> dict | None:
        """The scales TeX uses for a paper view without its hand moves, measured once per session.

        The scale estimated before typesetting can be several percent off on a page fitted to the
        paper height (TeX measures the real ink there), and hand moves are in printed millimetres.
        None when the view cannot be typeset here (no LaTeX, a draft that may not be exported):
        the caller then works from the estimate and says so."""
        from .compile import CompileError
        from .figure_composition import UnavailableFigureSource
        from .paper_placement import without_moves
        try:
            path = self._paper_view(candidate)
            plain_table, _ = without_moves(candidate.table, composition_id)
        except (ValueError, StopIteration, KeyError, TypeError):
            return None
        key = hashlib.sha256(json.dumps([plain_table, candidate.profile, composition_id, str(path)], sort_keys=True,
                                        ensure_ascii=False, default=str).encode()).hexdigest()
        if key not in self._typeset:
            try:
                with tempfile.TemporaryDirectory(prefix="cd-typeset-") as directory:
                    self._unmoved_view(candidate, composition_id, Path(directory))
            except (CompileError, UnavailableFigureSource, ValueError, OSError):
                self._typeset[key] = None
        return self._typeset.get(key)

    def _typeset_ratio(self, candidate: Candidate, composition_id: str) -> dict | None:
        measured = self._typeset_view(candidate, composition_id)
        if not measured:
            return None
        return {i: scale / measured["estimate"][i] for i, scale in measured["typeset"].items()
                if measured["estimate"].get(i)}

    @staticmethod
    def _rescaled_under_lock(comp: dict, panels: list, was: dict, moved: bool = True) -> str | None:
        """Why a typeset page with hand moves may not be kept: a locked panel's moves made TeX
        rescale a panel. panels are the rows of the moved page with the typeset scale, was the
        typeset scales of the same page without moves. moved=False: the edit only locked, the
        moves were on the page before it."""
        from .paper_placement import SCALE_TOLERANCE
        rescaled = [row["index"] for row in panels
                    if abs(row["scale"] / was.get(row["index"], row["scale"]) - 1) > SCALE_TOLERANCE]
        held = [i for i, p in enumerate(comp["subfigures"]) if (p.get("placement") or {}).get("lock")]
        if not rescaled or not held:
            return None
        i = rescaled[0]
        if not moved:
            return (f"第 {held[0] + 1} 幅子图现在不能锁定：页面上已有的位移改了版面大小，排版为了放进页面把第 {i + 1} 幅子图"
                    f"重新缩放，印刷比例从 {was[i]:.5g} 变成 {panels[i]['scale']:.5g}，锁定的子图不允许这样缩放。"
                    "先撤销或改小那些位移（reset、move），再锁定；不锁定时照现在的比例出图")
        # The estimate made before typesetting cannot see this: where a page is fitted to the
        # paper by what TeX measures, a move that changes a panel's size rescales it.
        return (f"位移后第 {i + 1} 幅子图排版出来的印刷比例从 {was[i]:.5g} 变成 {panels[i]['scale']:.5g}："
                "位移改了版面大小，排版为了放进页面把子图重新缩放，页面上别的对象都跟着挪。"
                f"第 {held[0] + 1} 幅子图已锁定，位移没有生效；可改小位移，"
                "或先解除锁定（quick_edit 加 view，命令 {\"op\": \"unlock\"}）")

    def _typeset_trial(self, candidate: Candidate, table: dict, composition_id: str, ratio: dict,
                       moved: bool = True) -> str | None:
        """Typeset a view with freshly edited moves once and say why they cannot be kept, if so.

        Only a typeset shows whether TeX rescales the page for the moves, and a locked panel does
        not allow that. Returns None when the page keeps its scales, or cannot be typeset here."""
        from .compile import CompileError, build
        from .figure_composition import UnavailableFigureSource, render as render_panels
        from .paper_placement import typeset_scales
        measured = self._typeset_view(candidate, composition_id)
        comp = next(c for c in table["figure"]["compositions"] if c.get("id") == composition_id)
        try:
            tex, panels = render_panels(table, candidate.profile, self._paper_view(candidate), comp, for_export=True,
                                        typeset_ratio=ratio)
            with tempfile.TemporaryDirectory(prefix="cd-typeset-") as directory:
                log = Path(directory) / "moved.log"
                build(tex, Path(directory) / "moved", "figure", ("pdf",), log_path=log)
                typeset = typeset_scales(log.read_text(errors="replace"))
        except (CompileError, UnavailableFigureSource, ValueError, OSError):
            return None
        rows = [{**row, "scale": typeset.get(row["index"], row["scale"])} for row in panels]
        return self._rescaled_under_lock(comp, rows, measured["typeset"], moved)

    def figure_objects(self, candidate_id: str, view: str | None = None, panel: int | str | None = None) -> dict:
        """Every nameable object of a candidate with its printed position, for quick_edit.

        view names a saved composition: the movable parts of its projected paper panel, their
        printed millimetres, hand moves and lock state (paper_placement.py)."""
        candidate = self._get(candidate_id)
        if view is not None:
            from .paper_placement import objects as placed_objects
            return {"candidate_id": candidate_id,
                    **placed_objects(candidate.table, candidate.profile, self._paper_view(candidate), view, panel,
                                     typeset_ratio=self._typeset_ratio(candidate, view))}
        if candidate.kind == "control":
            from .control.quick_edit import objects
        else:
            from .quick_edit import objects
        return {"candidate_id": candidate_id, **objects(candidate.table, candidate.profile)}

    def quick_edit(self, candidate_id: str, commands: list, view: str | None = None,
                   panel: int | str | None = None) -> dict:
        """Run named quick-edit commands as one checked batch; a new candidate, or ValueError with reasons.

        With view (a saved composition id) the commands place parts on that paper view in printed
        millimetres (paper_placement.edit): the moves are kept on the view, the electrical drawing
        is not touched."""
        candidate = self._get(candidate_id)
        if view is not None:
            from .paper_placement import SCALE_TOLERANCE, PlacementError, edit as place
            try:
                ratio = self._typeset_ratio(candidate, view)
                result = place(candidate.table, candidate.profile, self._paper_view(candidate), view, commands, panel,
                               typeset_ratio=ratio)
                report = result["placement"]
                # A page whose scale TeX decides (the estimate was off), or a panel whose outline the
                # moves change, is typeset once now: what an export would refuse is refused here.
                edited = next(c for c in result["table"]["figure"]["compositions"] if c["id"] == view)
                neighbour = any((p.get("placement") or {}).get("lock")
                                for i, p in enumerate(edited["subfigures"], 1) if i != result["panel"])
                if ratio and report.get("applied") and (neighbour or (report.get("locked") and (
                        report.get("outline_grew_mm") or any(abs(r - 1) > SCALE_TOLERANCE for r in ratio.values())))):
                    refused = self._typeset_trial(candidate, result["table"], view, ratio,
                                                  moved=any(c.get("op") == "move" for c in commands))
                    if refused:
                        raise PlacementError(refused)
            except PlacementError as exc:
                raise ValueError(f"论文图上的命令未执行，原图没有改动：{exc}") from None
            created = self.create_candidate(result["table"], candidate.profile, base_candidate_id=candidate_id)
            return {**created, "base_candidate_id": candidate_id, "applied": result["applied"], "view": view,
                    "panel": result["panel"], "placement": result["placement"]}
        from .quick_edit import QuickEditError
        if candidate.kind == "control":
            from .control.quick_edit import apply
        else:
            from .quick_edit import apply
        try:
            result = apply(candidate.table, candidate.profile, commands)
        except QuickEditError as exc:
            raise ValueError("快改未执行，原图没有改动：\n" + "\n".join(
                p["message"] for p in exc.problems)) from None
        created = self.create_candidate(result["table"], candidate.profile, base_candidate_id=candidate_id)
        return {**created, "base_candidate_id": candidate_id, "applied": result["applied"],
                "new_issues": result["new_issues"], "fixed_issues": result["fixed_issues"]}

    def apply_mono_preset(self, candidate_id: str) -> dict:
        """Black-and-white paper colours for a control diagram, as an edited candidate."""
        candidate = self._get(candidate_id)
        if candidate.kind != "control":
            raise ValueError("黑白论文预设用于控制框图表；电路图请用 render_candidate(mono=true) "
                             "导出黑白版本，色块会按灰度打印")
        from .control.paper import mono_edits
        edits = mono_edits(candidate.table)
        if not edits:
            return {"candidate_id": candidate_id, "changes": [], "note": "已是黑白论文配色，未改动"}
        return self.edit_candidate(candidate_id, edits)

    def apply_paper_look(self, candidate_id: str) -> dict:
        """The tinted paper look for a control diagram, as an edited candidate; on a circuit, for
        the controller written in its closed_loop.control (a project saved before that table was
        given the look), as a new circuit candidate."""
        from .control.paper import MIN_CONTRAST, classes, paper_edits, text_colors
        candidate = self._get(candidate_id)

        def kept(table):
            """Boxes whose own text colour the look keeps, or turns black, said in the result."""
            ids, dimmed = text_colors(table)
            out = {"kept_text_colors": ids, "kept_note": "这些方框原来设的文字颜色保留：" + "、".join(ids)} if ids else {}
            if dimmed:
                out.update(text_colors_to_black=dimmed, dimmed_note="这些方框原来的文字颜色在论文底色上对比度不到 "
                           f"{MIN_CONTRAST:g}:1（看不清），改成黑字：" + "、".join(dimmed))
            return out
        if candidate.kind == "circuit" and isinstance((candidate.table.get("closed_loop") or {}).get("control"), dict):
            from .closed_loop_figure import paper_controller
            styled, info = paper_controller(candidate.table)
            if not info.get("changes"):
                return {"candidate_id": candidate_id, "changes": [], "classes": info.get("classes"),
                        "note": "电路里的控制器已是论文彩色样式，未改动"}
            result = self.create_candidate(styled, base_candidate_id=candidate_id)
            return {**result, "base_candidate_id": candidate_id, "changes": info["changes"],
                    "classes": info["classes"], "note": "已给电路里的控制器（closed_loop.control）上论文彩色样式，"
                    "只改外观，仿真不变；save_candidate 保存后，从工程导出的控制图就是这个样子",
                    **kept(candidate.table["closed_loop"]["control"])}
        if candidate.kind != "control":
            raise ValueError("论文彩色样式用于控制框图表，或带内嵌控制器（closed_loop.control）的电路；"
                             "电路图的分级框配色由 compose_paper_view、quick_edit 的 style 命令给出")
        edits = paper_edits(candidate.table)
        groups = classes(candidate.table)
        if not edits:
            return {"candidate_id": candidate_id, "changes": [], "classes": groups,
                    "note": "已是论文彩色样式，未改动"}
        return {**self.edit_candidate(candidate_id, edits), "classes": groups, **kept(candidate.table)}

    def apply_style_preset(self, candidate_id: str, preset: str | dict | None = None, look: str | None = None) -> dict:
        """One look for a project's whole figure set, a colour preset or the table of a reference picture, as a new
        candidate: only ``figure.style`` and ``figure.look`` (accents or tints) are written, so "none" gives the earlier
        look back exactly.  With ``look`` alone the preset stays."""
        from . import paper_look
        from .style_presets import catalogue, choose, of, summary
        candidate = self._get(candidate_id)
        preset = self._preset(preset)
        if preset is None:
            kept = of(candidate.table) if look is not None else None
            preset = kept.value if kept else paper_look.PRESET
        table = choose(candidate.table, preset)
        if candidate.kind == "circuit":
            table = paper_look.store(table, preset, look)
        elif look is not None:
            raise ValueError("look 写在主电路工程里，论文初稿的主电路图和控制图一起照它画；请传主电路的候选")
        info = summary(table, candidate.profile)
        if candidate.kind == "circuit":
            now, whose = paper_look.chosen(table)
            info["paper_look"] = {"look": now, "name": paper_look.LOOKS[now], "why": whose}
        if table == candidate.table:
            return {"candidate_id": candidate_id, "changed": False, "preset": info,
                    "presets": {p["id"]: p["name"] for p in catalogue()}}
        created = self.create_candidate(table, candidate.profile, base_candidate_id=candidate_id)
        return {**created, "base_candidate_id": candidate_id, "changed": True, "preset": info,
                "presets": {p["id"]: p["name"] for p in catalogue()}}

    def arrange_control(self, candidate_id: str) -> dict:
        """Place every block and route every link of a controller automatically, as a new candidate.

        Works on a control candidate or on a circuit whose closed_loop.control is embedded.
        When the drawn geometry cannot be read, the links' port names (block.side) give the
        signal graph and the diagram is laid out from scratch.  Only the drawing changes."""
        from .control.arrange import rearrange
        candidate = self._get(candidate_id)
        table = candidate.table
        if candidate.kind == "control":
            control = table
        else:
            loop = table.get("closed_loop")
            control = loop.get("control") if isinstance(loop, dict) else None
            if isinstance(control, str):
                raise ValueError("控制器在单独的文件 " + control + " 里：先 read_document 读那个控制图，排好后保存回去")
            if not isinstance(control, dict):
                raise ValueError("这个电路没有绑定控制器（closed_loop.control）")
            control = {"kind": "control", **control}
        arranged, how = rearrange(control, candidate.profile if candidate.kind == "control" else
                                  (control.get("profile") or "ieee-double"))
        if candidate.kind == "control":
            new_table = arranged
        else:
            new_table = deepcopy(table)
            if "kind" not in table["closed_loop"]["control"]:
                arranged.pop("kind", None)
            new_table["closed_loop"]["control"] = arranged
            if isinstance(table.get("simulation"), dict):
                from .layout import Layout
                from .spice import make_deck
                directory = candidate.source_path.parent if candidate.source_path else candidate.base_dir
                try:
                    before = make_deck(Layout.from_dict(table), candidate.profile, directory)
                except ValueError:
                    before = None  # the old drawing did not compile; nothing to compare
                if before is not None:
                    after = make_deck(Layout.from_dict(new_table), candidate.profile, directory)
                    if before.text != after.text:
                        raise ValueError("自动排布改变了仿真网表，已放弃；请报告这个控制图")
        created = self.create_candidate(new_table, base_candidate_id=candidate_id)
        note = ("按连线的端口名重新排布了全部方块和连线：主通路一行，外环按所接端口放上方或下方，测量量贴着端口"
                if how == "rebuilt" else "有分支只能从原图几何读出，按原图整体整理并重新布线")
        result = {**created, "base_candidate_id": candidate_id, "arranged": how, "note": note}
        from .control.flow import flow_issues
        if flow := flow_issues(arranged):
            result["flow"] = flow
        return result

    def render_candidate(self, candidate_id: str, formats: list[str] | None = None,
                         composition_id: str | None = None, mono: bool = False, *,
                         unconfirmed_wiring: bool = False) -> dict:
        """Validate and export a candidate to a new directory, returning paths and SHA256 values.

        mono draws the black-and-white print preview: regions, callouts, coloured
        ink and control fills become greys; the candidate table is not changed.
        A circuit whose connections differ from the wiring its owner confirmed
        (connection_baseline.py) is not exported unless unconfirmed_wiring is set;
        the result then says so in connections.
        """
        candidate = self._get(candidate_id)
        formats = ["svg"] if formats is None else formats
        if not formats or any(fmt not in ALL_FORMATS for fmt in formats):
            raise ValueError(f"formats must be a nonempty list drawn from {ALL_FORMATS}.")
        connections = self._confirmed_wiring(candidate, unconfirmed_wiring)
        # Resolve again in case a previously unused output directory became a symlink.
        output = self._path(self.output_dir)
        output.mkdir(parents=True, exist_ok=True)
        destination = output / f"run-{uuid4().hex}"

        def unbound_part(table, source, folder, bound):
            if _kind(table) == "control" and not table.get("algorithm"):
                if bound is None:
                    bound = self._bound_control(table, source, folder)
                if not bound:
                    return "控制框图"
            view = table.get("control_view")
            if isinstance(view, dict) and view.get("control"):
                return "control_view.control（电路里展示用的控制框图，不参与仿真）"
            return None

        with tempfile.TemporaryDirectory(prefix=".pending-", dir=output) as temporary:
            stage = Path(temporary) / "result"
            publication = {}
            requested = [*formats, "pdf"] if any(fmt != "tex" for fmt in formats) else formats
            requested = tuple(dict.fromkeys(requested))
            if composition_id is not None:
                from .compile import build
                from .editor.figure_output import embedded_fonts, printed_composition
                from .figure_composition import render as render_panels
                validation = self.validate_candidate(candidate_id, allow_missing_source=True)
                if not validation["ok"]:
                    errors = validation.get("errors") or [i["message"] for i in validation.get("issues", [])
                                                           if i.get("level") == "error"]
                    raise ValueError("原工程校验未通过：" + " · ".join(errors))
                table = candidate.table
                comp = next((c for c in table.get("figure", {}).get("compositions", [])
                             if c["id"] == composition_id), None)
                if comp is None:
                    raise ValueError(f"找不到组合图 {composition_id}")
                path = candidate.source_path or candidate.base_dir / "drawing.json"
                unbound = []

                def check_panel(index, data, source, bound):
                    if part := unbound_part(data, source, source.parent, bound):
                        unbound.append(f"子图 {index + 1} · {part}")

                from .paper_placement import MEASURED_FORMATS, SCALE_TOLERANCE, TYPESET_ROUNDS
                # Inspect the same PDF used for a vector or raster export.
                log = Path(temporary) / "paper.log"
                moved = any(isinstance(p.get("placement"), dict) and p["placement"].get("moves")
                            for p in comp.get("subfigures", []) if isinstance(p, dict))
                # Start from the scales TeX used for this view without the moves, when this session
                # has measured them: the first build is then already at the printed scale.
                ratio = self._typeset_ratio(candidate, composition_id) if moved else None
                for build_number in range(1, TYPESET_ROUNDS + 1):
                    unbound.clear()
                    tex, panels = render_panels(table, candidate.profile, path, comp, mono=mono,
                                                check_panel=check_panel, for_export=True, typeset_ratio=ratio)
                    estimated = {row["index"]: row["scale"] for row in panels}
                    made = build(tex, stage, "figure", requested, log_path=log if "pdf" in requested else None)
                    if "pdf" not in made:
                        break
                    checks = printed_composition(table, candidate.profile, path, comp, panels, made["pdf"], log)["checks"]
                    # Hand moves are in printed millimetres. They were applied at the scale estimated
                    # for the page, and printed_composition has just put the scale TeX used in each
                    # row: where the two differ, typeset again with the moves at TeX's scale.
                    off = {row["index"]: row["scale"] / estimated[row["index"]] for row in panels
                           if row.get("placement", {}).get("applied")
                           and abs(row["scale"] / row["placement"]["page_scale"] - 1) > SCALE_TOLERANCE}
                    if not off:
                        break
                    ratio = {**(ratio or {}), **off}
                    if build_number == TYPESET_ROUNDS:
                        raise ValueError("排版后的印刷比例和位移所用的比例对不上，未出图；请改小位移或解除锁定后重试")
                if unbound:
                    publication.update(status="接口示意，未仿真", status_of="；".join(unbound))
                publication["composition_id"] = composition_id
                if comp.get("skipped_frames"):
                    publication["skipped_frames"] = comp["skipped_frames"]
                if any(p["kind"] == "control" and not p.get("lines") and not p.get("source") for p in comp["subfigures"]):
                    publication |= self._lines_to_review(candidate)
                if "pdf" in made:
                    publication["print_checks"] = checks
                    publication["fonts"] = embedded_fonts(made["pdf"])
                placed = [{"panel": row["index"] + 1, **row["placement"],
                           **({"printed_mm": {name: [round(v * row["scale"] / row["placement"]["page_scale"], 3)
                                                     for v in by] for name, by in row["placement"]["moves"].items()}}
                              if "pdf" in made and row["placement"].get("applied") else {})}
                          for row in panels if row.get("placement")]
                if placed:
                    publication["placement"] = placed
                applied = "pdf" in made and any(row.get("applied") for row in placed)
                reference = None
                if applied and any(fmt in formats for fmt in MEASURED_FORMATS):
                    # Read the printed moves off the page itself: the same view typeset without
                    # them is the reference. A PNG preview skips this extra build.
                    reference = self._unmoved_view(candidate, composition_id, Path(temporary), mono, placed)
                unmoved = reference or (self._typeset_view(candidate, composition_id) if applied else None)
                was = unmoved["typeset"] if unmoved else {}
                rescaled = [row["index"] for row in panels
                            if abs(row["scale"] / was.get(row["index"], row["scale"]) - 1) > SCALE_TOLERANCE]
                if applied and (refused := self._rescaled_under_lock(comp, panels, was)):
                    raise ValueError(refused + "。这次没有出图")
                if reference:
                    from .paper_placement import UNCHECKED, UNCHECKED_NOTE, expected_moves, measure
                    plain = reference["pdf"]
                    expected, lettering = [], []
                    for row in placed:
                        if row.get("applied"):
                            expected += [v for v in expected_moves(row["moves"]) if v not in expected]
                            lettering += [v for v in expected_moves(row["moves"], lettering=True) if v not in lettering]
                    if rescaled:
                        i = rescaled[0]
                        publication["placement_check"] = {
                            "status": "未能逐个核对",
                            "note": f"位移后第 {i + 1} 幅子图的印刷比例从 {was[i]:.5g} 变成 {panels[i]['scale']:.5g}，"
                                    "整页每个字符都挪了位置，不能逐个比对。位移按排版用的比例换算，见 printed_mm；"
                                    "要逐个核对请先锁定这幅子图再移动"}
                    else:
                        publication["placement_check"] = measure(
                            plain, made["pdf"], expected, grew=any(row.get("outline_grew_mm") for row in placed),
                            required=lettering, targets=reference["targets"])
                    if publication["placement_check"]["status"] == "不一致":
                        raise ValueError("带位移的 PDF 和不带位移的同一页逐字符比对不一致，未出图："
                                         + publication["placement_check"]["note"]
                                         + "。请撤销最近的位移（quick_edit 加 view，命令 {\"op\": \"reset\"}）后重试")
                    if publication["placement_check"]["status"] in UNCHECKED:
                        publication["placement_check"]["note"] += "。" + UNCHECKED_NOTE
            else:
                bound = None
                if candidate.kind == "control":
                    from .control.render import render
                    result = render(candidate.table, candidate.profile, stage, "figure", requested,
                                    mono=mono, base_dir=candidate.base_dir)
                    bound = result.bound
                    from .control.flow import flow_issues
                    if flow := flow_issues(candidate.table):
                        publication["flow"] = flow
                    if not mono and (unstyled := _unstyled_controller(candidate.table)):
                        publication["look"] = unstyled
                    publication |= self._lines_to_review(candidate)
                else:
                    from .pipeline import render
                    result = render(Layout.from_dict(candidate.table), candidate.profile, stage,
                                    "figure", requested, mono=mono, base_dir=candidate.base_dir)
                if part := unbound_part(candidate.table, candidate.source_path, candidate.base_dir, bound):
                    publication.update(status="接口示意，未仿真", status_of=part)
                made, validation = result.files, result.report.to_dict()
                if "pdf" in made:
                    from .editor.figure import DEFAULT_ADVICE
                    from .pdf_text import pdf_font_check
                    publication["print_checks"] = [pdf_font_check(made["pdf"], DEFAULT_ADVICE["font_pt"])]
            if "pdf" in made and "pdf" not in formats:
                made.pop("pdf").unlink()
            files = {fmt: {"path": str(destination / file.name),
                           "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}
                     for fmt, file in made.items()}
            manifest = {"candidate_id": candidate_id, "revision": candidate.revision,
                        "profile": candidate.profile, "base_dir": str(candidate.base_dir),
                        "validation": validation, "files": files, **publication,
                        **({"mono": True} if mono else {}),
                        **({"connections": connections} if connections is not None else {})}
            (stage / "manifest.json").write_text(_json(manifest) + "\n", encoding="utf-8")
            stage.rename(destination)
        return {**manifest, "manifest": str(destination / "manifest.json")}

    def _started(self, tool: str, arguments: dict, work, **more) -> dict:
        """A long simulation handed to the background (background.py); the call returns at once.

        ``same`` (in ``more``): what makes two calls the same job when it is not the arguments as given
        (run_design_cases: the circuit's table in place of its candidate id)."""
        job = self.jobs.start(tool, arguments, lambda stop: run_budget.in_workspace(self.output_dir, work, stop), **more)
        job.setdefault("note", "已转到后台运行，这次调用不用等；transient.timeout_s 不限制后台运行。"
                               "先做别的事，再用 job_status(job_id) 查进度；结束后它返回的 result "
                               "就是这个工具平时的返回结果")
        job["next_step"] = {"tool": "job_status", "arguments": {"job_id": job["job_id"], "wait_s": 60}}
        return job

    def job_status(self, job_id: str | None = None, wait_s: float = 0, cancel: bool = False) -> dict:
        """Progress or result of a background simulation; without job_id the jobs of this session."""
        return self.jobs.status(job_id, wait_s, cancel)

    def _current_batches(self) -> list[Path]:
        """The batch folders of the design as it stands: every run_design_cases since its last change
        (design log).  The results page and a batch that judges again read their whole records."""
        try:
            events = self.design_log.load()["events"]
        except (OSError, ValueError, KeyError, TypeError):
            return []
        runs = [e for e in events if e.get("kind") == "run"]
        last = max((i for i, e in enumerate(runs) if e.get("changed")), default=0)
        found = []
        for event in runs[last:]:
            if event.get("report_file"):
                found.append(Path(event["report_file"]).parent)
        return found

    def cleanup_outputs(self, apply: bool = False, runs: bool = False, min_mb: float | None = None,
                        preview_id: str | None = None, include_current: bool = False) -> dict:
        """List (apply=true: remove) the large files of old runs; reports and sampling windows stay.

        The whole records of the current design's batches stay too unless ``include_current``; a record another
        batch shares counts once, and the same run kept twice is merged into one file (run_budget.cleanup)."""
        from . import run_budget
        if min_mb is not None and (type(min_mb) not in (int, float) or not math.isfinite(min_mb) or min_mb <= 0):
            raise ValueError("min_mb 须为正数（MB）")
        if apply:
            with self.jobs._lock:
                running = [j.id for j in self.jobs._jobs.values() if j.status in ("queued", "running")]
            if running:
                raise ValueError(f"后台还有任务在算（{'、'.join(running)}）：等它们结束，或 job_status(job_id, cancel=true) "
                                 "停掉后再清理")
        with self._lock:
            expected = preview_id if preview_id is not None else self._cleanup_preview
        result = run_budget.cleanup(self.output_dir, apply=apply, runs=runs, min_mb=min_mb, preview_id=expected,
                                    current=self._current_batches(), include_current=bool(include_current))
        with self._lock:
            self._cleanup_preview = None if apply else result["preview_id"]
        result["budgets"] = run_budget.budgets()
        return result

    def simulate_candidate(self, candidate_id: str, window: list[float] | None = None,
                           signals: list[str] | None = None, power_quality: dict | None = None,
                           step_check: bool | float = False, background: bool = False,
                           change_note: str | None = None) -> dict:
        """Run ngspice and measure full-resolution samples in an explicit window."""
        since = time.monotonic()
        from .agent_results import run_candidate
        from .spice import SpiceTimeout
        options = {"window": window, "signals": signals, "power_quality": power_quality, "step_check": step_check,
                   "change_note": change_note}
        candidate = self._get(candidate_id)
        numbered = {**options, "asked": self.design_log.ask()}      # not part of what makes two calls the same job
        if background:
            if not self.validate_candidate(candidate_id)["ok"]:
                raise ValueError("校验未通过，请先修正候选")
            limit, circuit, base_dir, profile = (candidate.input_limit(), candidate.table, candidate.base_dir,
                                                 candidate.profile)
            if candidate.kind == "control" and candidate.table.get("circuit"):
                # Linked files are mutable. The worker checks the resolved circuit again when it starts.
                from .control.circuit import resolve
                from .input_limit import check
                circuit, source, _ = resolve(candidate.table, candidate.base_dir)
                limit, base_dir, profile = check(circuit), source.parent, circuit.get("profile") or "ieee-double"
            # what the worker would refuse is refused by this call, and the caller learns how long to wait
            from . import run_check
            deck = run_check.deck_for(Layout.from_dict(circuit), profile, base_dir, window=window, signals=signals,
                                      power_quality=power_quality)
            plan = run_budget.in_workspace(self.output_dir, run_check.forecast, deck,
                                           rechecked=step_check not in (None, False))
            if candidate.kind == "circuit" and not self.design_log.aside(candidate.table):
                self.design_log.target = candidate
            job = self._started("simulate_candidate", {"candidate_id": candidate_id, **options},
                                lambda stop: run_candidate(self, candidate_id, "simulate", options=numbered,
                                                           should_stop=stop),
                                # a general pace can be several times off: it is told once, not counted down
                                estimate_s=60 * plan["estimate_min"] if plan["estimate_from"] == "measured" else None)
            job["run_plan"] = plan
            if limit:
                job["input_limit"] = limit
            return job
        try:
            if candidate.kind == "circuit" and not self.design_log.aside(candidate.table):
                self.design_log.target = candidate
            return run_candidate(self, candidate_id, "simulate", options=numbered, since=since)
        except SpiceTimeout as exc:
            raise SpiceTimeout(f"{exc}。不想在调用里等这么久时：{BACKGROUND_HINT}") from None

    def identify_modes(self, candidate_id: str, language: str | None = None) -> dict:
        """Simulate the circuit, find its switching modes and draw them, one figure each and all on one page."""
        since = time.monotonic()
        from .agent_results import run_candidate
        return run_candidate(self, candidate_id, "modes", options={"language": language}, since=since)

    def analyse_loop(self, candidate_id: str) -> dict:
        """Calculate a control diagram's loop margins and export its Bode curves."""
        from .agent_results import run_candidate
        return run_candidate(self, candidate_id, "loop")

    def table_reference(self, kind: str = "circuit", search: str | None = None,
                        profile: str | None = None) -> dict:
        """The table format and field lists the built-in drawing AI receives, generated from the validator."""
        from .ai import prompt
        if kind == "circuit":
            sections = [("format", prompt._FORMAT, "\n\n"), ("fields", prompt.field_reference(), "\n"),
                        ("rules", prompt._RULES, "\n\n")]
        elif kind == "control":
            sections = [("structure", _control_structure(), "\n"), ("fields", prompt.control_field_reference(), "\n")]
        elif kind == "framework":
            sections = [("fields", prompt.framework_reference(), "\n")]
        elif kind == "architecture":
            sections = [("fields", prompt.architecture_reference(), "\n")]
        else:
            raise ValueError("kind must be circuit, control, framework or architecture.")
        if search is None or not search.strip():
            result = {"kind": kind, **{name: text for name, text, _ in sections if name != "format"}}
            if kind == "circuit":
                result["sizes"] = prompt._sizes(get_profile(profile or "ieee-double").name)
                result["more"] = ("The format prose (modules, closed_loop, control_view, modes, figure) is "
                                  "longer: pass search with a field name, e.g. \"control_view\" or \"regions\".")
            return result
        term = search.strip().lower()
        matches, used, truncated = [], 0, False
        for name, text, separator in sections:
            for paragraph in text.split(separator):
                paragraph = paragraph.strip()
                if not paragraph or term not in paragraph.lower():
                    continue
                for part in _excerpts(paragraph, term):
                    if used + len(part) > MAX_REFERENCE_CHARS:
                        truncated = True
                        continue
                    matches.append({"section": name, "text": part})
                    used += len(part)
        result = {"kind": kind, "search": search, "matches": matches, "truncated": truncated}
        if not matches:
            result["note"] = "No paragraph mentions this term. Call table_reference without search for the field lists."
        return result

    def design_spec_guide(self) -> dict:
        """Field rules and an example for writing a requirement (design spec) table."""
        from . import design_spec
        return design_spec.guide(unattended=self.unattended)

    @_wait_from_the_call("auto_recheck")
    @run_budget.workspace_operation
    def measure_waveform(self, path, signals, statistic, window, minimum=None, maximum=None,
                         frequency_hz=None, cycle_signal=None, expected_channels=None,
                         steady_since_s=None, recorded_max_step_s=None, unit=None, scope_state=None,
                         half_step_path=None, step_tolerance=None, auto_recheck=True, harmonics=None,
                         step_rule="engineering", wait_shortened=None, margin=None, bandwidth_hz=None, *, deadline=None,
                         compared=False):
        """Replay only the requested columns of a workspace recording, retaining the filter prehistory.

        ``bandwidth_hz``: every signal goes through a first-order low pass first (waveform_readout.low_pass), as
        a problem that states its measuring bandwidth reads it; the half-step record is read the same way.
        A record that was cut down to its kept windows (run_budget.trim) is read inside one of them, named by
        the windows file or by the record's own name.

        ``step_rule``: "engineering" (tier 1, README 第五节 2i: the two readings agree when on the same
        side of the limits and their spread is under a tenth of their distance to the limit) or
        "strict" (tier 2: the 2 % tolerance of ``step_tolerance``).  ``wait_shortened``: the early-
        reading check of rule 1c (evidence.check_steady on the ripple voltage's mean) that lets a
        ripple be read before the 5 s wait; only plan_evidence passes it.

        A pass stands only next to a half-step record of the same run that reads the same within
        ``step_tolerance``; a fail without it stays a fail.  The record is ``half_step_path``, or one
        made earlier for this run (recheck_half_step, simulate_candidate with step_check); a short
        local rerun is made here when ``auto_recheck`` allows (a number: within so many seconds of this call)
        and until ``deadline`` (spice.ends_after: when the wait of the request this reading belongs to ends).
        Otherwise the result says which rerun is missing and gives the call that makes it (``next_step``).

        A quantity only a switching model shows (README 第五节 2g) is no pass on an averaged record, however far
        inside its limits it reads.  ``compared``: the caller lays the switching model beside this reading itself
        (evidence.evaluate, rule 4.3a) and gives the verdict from both."""
        from . import half_step_local, quick_screen, spec_run, waveform_readout
        from .waveforms import column_defaults
        source = run_budget.whole_record(self._path(path))
        if source.suffix.lower() != ".csv" or not signals or not all(isinstance(s, str) and s for s in signals):
            raise ValueError("请选择工作目录下的 CSV（或 .windows.csv.gz）和实测通道")
        # a quick screening's rows are only looked at: no half-step pair, no pass, no reading a page can list
        looked = quick_screen.owns(source) or quick_screen.owns(self._path(path))
        if bandwidth_hz is not None and (problem := waveform_readout.bandwidth_issue(statistic, signals, bandwidth_hz)):
            raise ValueError(problem)
        if half_step_path is not None:          # both records are evidence, whichever is the finer one
            quick_screen.refuse(self._path(half_step_path), "步长减半复核（half_step_path）")
        names = [*signals, *([cycle_signal] if cycle_signal else [])]
        whole = isinstance(window, (list, tuple)) and len(window) == 2 and all(waveform_readout.number(x) for x in window)
        wave = spec_run.Wave(source, {}, signals=names, window=window if whole else None)
        wave.bandwidth_hz = bandwidth_hz
        columns = [wave.resolve(wave.columns, s) for s in signals]
        each = {s: column_defaults(c)["unit"] for s, c in zip(signals, columns)}
        declared = set(each.values())
        if unit is not None and not unit.strip():
            unit = None                     # "" for a channel without a unit (a switch state, a flag)
        if unit is not None and declared - {"", unit}:
            raise ValueError(f"unit 须与 CSV 列名已标明的单位一致：传的是 {unit!r}，列名标的是 "
                             f"{'、'.join(sorted(declared - {''}))}；列名带 _V、_A 这类后缀时不用传 unit")
        units = {unit} if unit is not None else declared
        pair = statistic == "power_factor"
        if pair and len(signals) != 2:
            raise ValueError("功率因数需要两个通道：signals=[电压, 电流]，供电时电流为正（电压源电流在通道名前加 -）")
        if len(set(columns)) != len(signals):
            raise ValueError("signals 里同一个通道列了两次")
        mixed = len(units) != 1 and not pair
        if mixed and (minimum is not None or maximum is not None):
            raise ValueError("一个限值只能判同一种单位的通道：这次的通道单位有 " + "、".join(sorted(u or "无单位" for u in units))
                             + "。请按单位分开读（电压一次、电流一次）；不给 minimum / maximum 时可以一起读数")
        if mixed and statistic == "ripple_vpp":
            raise ValueError("纹波需要以 V 为单位的电压通道。列名可用 _V 后缀，无单位列可传 unit='V'")
        if mixed:
            units = {each[signals[0]]}      # reading only: the figure and value are the first channel's
        if statistic == "ripple_vpp" and units != {"V"}:
            raise ValueError("纹波需要以 V 为单位的电压通道。列名可用 _V 后缀，无单位列可传 unit='V'")
        if statistic in waveform_readout.CYCLE_STATISTICS and frequency_hz is None:
            raise ValueError("交流有效值、频率、THD 和功率因数需要 frequency_hz 作为实测基波的搜索提示")
        out = self._path(self.output_dir / ("readout-" + uuid4().hex))
        units = {""} if pair else units
        result = waveform_readout.measure(wave.t, {s: wave.column(s) for s in signals}, statistic, window,
                                          unit=next(iter(units)), minimum=minimum, maximum=maximum, frequency_hz=frequency_hz,
                                          reference=wave.column(cycle_signal) if cycle_signal else None,
                                          expected_channels=expected_channels, steady_since_s=steady_since_s,
                                          recorded_max_step_s=recorded_max_step_s, scope_state=scope_state,
                                          figure=out / "waveform.svg", harmonics=harmonics,
                                          wait_shortened=wait_shortened, bandwidth_hz=bandwidth_hz)
        result["source"] = str(source)
        if wave.kept:
            result["kept_window_s"] = wave.kept
            result.setdefault("notes", []).append(
                f"整段记录已按硬盘预算删除，这次读的是保留下来的 {wave.kept[0]:.9g}～{wave.kept[1]:.9g} s 一段原始记录")
        smoothed = [s for s in signals if s.lstrip("-").startswith(waveform_readout.PERIOD_AVG)]
        if smoothed and result.get("window_s"):
            # the record's own extremes: not judged, kept for the voltage rating of the parts on the bus
            from bisect import bisect_left, bisect_right
            a, b = result["window_s"]
            i0 = bisect_left(wave.t, a)
            i1 = max(i0, bisect_right(wave.t, b) - 1)
            instant = {}
            for s in smoothed:
                col = wave.columns[wave.resolve(wave.columns, s)][i0:i1 + 1]
                sign = -1 if s.startswith("-") else 1
                lo, hi = min(col, key=lambda v: sign * v), max(col, key=lambda v: sign * v)
                instant[s] = {"min": [wave.t[i0 + col.index(lo)], sign * lo], "max": [wave.t[i0 + col.index(hi)], sign * hi]}
            result["period_average"] = {
                "span_s": wave.period(), "instant": instant, "rule": "验收表总则第四节 2c",
                "note": f"这些通道按一个开关周期（{wave.period() * 1e6:.4g} µs）的滑动平均判。比一个开关周期窄的尖峰不计入"
                        "合格判定；instant 里的瞬时最低、最高值用来核对接在母线上的器件耐压（开关管、电容的额定电压）"}
        if mixed:
            result["units"] = each
        reading = {"path": path, "signals": list(signals), "statistic": statistic, "window": list(window),
                   **{k: v for k, v in dict(minimum=minimum, maximum=maximum, frequency_hz=frequency_hz,
                                            cycle_signal=cycle_signal, expected_channels=expected_channels,
                                            steady_since_s=steady_since_s, recorded_max_step_s=recorded_max_step_s,
                                            unit=unit, scope_state=scope_state, harmonics=harmonics,
                                            half_step_path=half_step_path, step_tolerance=step_tolerance,
                                            bandwidth_hz=bandwidth_hz).items()
                      if v is not None}}
        settled = half_step_local.settling_until(source) if statistic != "frequency" else 0.0
        if settled and window[0] < settled * (1 - 1e-9):
            said = (f"取样窗从 {window[0]:.9g} s 起，这份记录 {settled:.9g} s 以前按 ngspice 自己的截断误差系数算（为了省时间，"
                    "只求稳态）：开关沿跟得粗，管压、尖峰、钳位电压和纹波读不准，步长减半也看不出来，不能拿来判。"
                    "把取样窗移到那之后；一定要读这一段时，把 fine_start 提前到取样窗之前，或单独跑一个短工况")
            if limited := minimum is not None or maximum is not None:
                result["not_judged"] = said
                if result.get("status") in ("pass", "fail"):       # either way no verdict (annotate_reading says which)
                    result["status"] = "open"
            result.setdefault("missing" if limited else "notes", []).append(said)
        if not looked:
            result = self._half_step_reading(
                result, source, half_step_path, step_tolerance, wave, signals, units, statistic, window,
                dict(minimum=minimum, maximum=maximum, frequency_hz=frequency_hz, expected_channels=expected_channels,
                     steady_since_s=steady_since_s, scope_state=scope_state, recorded_max_step_s=recorded_max_step_s,
                     harmonics=harmonics, wait_shortened=wait_shortened, bandwidth_hz=bandwidth_hz),
                cycle_signal, auto_recheck, step_rule=step_rule, deadline=deadline)
        from . import design_margin
        if margin is not None and (isinstance(margin, bool) or not isinstance(margin, (int, float)) or margin < 0):
            raise ValueError("margin 是这一项要留的设计余量，单位与读数相同，须为非负数")
        design_margin.annotate_reading(result, explicit=margin)
        limited = minimum is not None or maximum is not None
        if limited and not compared and result.get("status") != "fail" and not result.get("not_judged") and (
                blind := _averaged_blind(source, statistic, bandwidth_hz)):
            result["status"] = "open"
            result.setdefault("missing", []).insert(0, blind)
            if (result.get("margin") or {}).get("class") == "wide":     # short of its margin, it still goes to the design
                result["not_judged"] = blind
                design_margin.annotate_reading(result, explicit=margin)
        if (result.get("scope_settled") or {}).get("note"):
            result.setdefault("notes", []).insert(0, result["scope_settled"]["note"])
        if looked:
            if (out / "waveform.svg").is_file():
                quick_screen.screen_mark.print_on_reading(out / "waveform.svg")
            if result.get("status") == "pass":
                result["status"] = "open"
            result.setdefault("missing", []).append("这是快速筛查的波形，不能当验收证据，也不能列进结果页："
                                                    "整张表跑过后（run_design_cases 不带 screen）再读那一次的记录")
            return result
        if (minimum is not None or maximum is not None) and result.get("margin"):
            self._keep_reading(result, source, statistic, signals, [minimum, maximum], out.name,
                               [wave.t[0], wave.t[-1]])
        return _point_to_evidence_plan(result, source, reading)

    @run_budget.workspace_operation
    def check_calculation(self, candidate_id: str, sheet: dict | None = None, path: str | None = None,
                          case: str | None = None) -> dict:
        """A designer's calculation sheet against this version's own simulation record: each number against
        the reading (理论对仿真), each rating against the stress read (应力余量).  Reads only; runs and grades
        nothing (calculation_check.py)."""
        from . import calculation_check
        candidate = self._get(candidate_id)
        if (sheet is None) == (path is None):
            raise ValueError("给 sheet（计算表内容）或 path（工作区里的计算表 JSON 文件）其中一个")
        if path is not None:
            try:
                sheet = json.loads(self._path(path).read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                raise ValueError(f"计算表文件读不出来：{exc}") from None
        return calculation_check.check(self, candidate, sheet, case, candidate_id)

    def _keep_reading(self, result: dict, source: Path, statistic: str, signals, limits: list, readout: str,
                      recorded_span: list) -> None:
        """Keep a reading taken against limits in the design log, with the run it was read from, so that
        checkpoint(stage="results", readings=[{readout, indicator, case}]) can list it on the results page
        (a step response, a protection trip read by hand on a run outside the batch table)."""
        from . import design_margin, evidence
        try:
            origin = self._record_origin(source)
            model = evidence.model_kind(source)[0] if "case_folder" not in origin else None
        except Exception:          # a record of another tool: it is still a reading, only not listable
            origin, model = {}, None
        check = result.get("step_check") if isinstance(result.get("step_check"), dict) else {}
        self.design_log.reading(
            readout=readout, source=str(source), statistic=statistic, signals=list(signals), limits=limits,
            value=result.get("value"), unit=result.get("unit") or "", status=result.get("status"),
            value_half_step=check.get("value_half_step"), window=result.get("window_s"),
            **({"half_step_source": check["half_step_source"]} if check.get("half_step_source") else {}),
            # a ripple read without the problem's wait is graded on the scope's bound, never on the reading
            **design_margin.scope_readings(result),
            requested_window=result.get("requested_window_s"), recorded_span=recorded_span,
            figure=result.get("figure"), note="，".join(str(m) for m in result.get("missing") or [])[:200],
            **({"not_judged": result["not_judged"]} if result.get("not_judged") else {}),
            **({"bandwidth_hz": result["bandwidth"]["low_pass_hz"]} if result.get("bandwidth") else {}),
            **({"model": "average" if model == "mixed" else model} if model else {}), **origin)
        result["readout_id"] = readout
        result.setdefault("notes", []).append(
            f"这次读数编号 {readout}：要把它列进结果页，开检查点时写 checkpoint(stage=\"results\", "
            f"readings=[{{\"readout\": \"{readout}\", \"indicator\": 指标编号, \"case\": 工况编号}}])")

    def _record_origin(self, source: Path) -> dict:
        """Which simulation of the design log a record comes from: {"run": index of the run event} for a
        simulate_candidate run or a run_design_cases case (with "case_folder", the case the folder is), or
        the design values of the circuit saved next to it ({"design", "under"}) for a record another tool
        continued (extend_run, check_steady).  {} when neither is known."""
        from . import design_flow, evidence
        runs = [e for e in self.design_log.load()["events"] if e.get("kind") == "run"]
        out = self.output_dir.resolve()
        for folder in source.parents:
            if folder == out or not folder.is_relative_to(out):
                break
            for index, e in enumerate(runs):
                if folder.name.startswith("run-") and e.get("run_id") == folder.name[4:]:
                    return {"run": index}
                if (folder.name.startswith("cases-") and e.get("report_file")
                        and Path(e["report_file"]).resolve().parent == folder):
                    parts = source.relative_to(folder).parts
                    return {"run": index, **({"case_folder": parts[0]} if len(parts) > 1 else {})}
        table = evidence._context_table(source)
        if isinstance(table, dict):
            return {"design": design_flow.fingerprint(table), "under": design_flow.conditions(table)}
        return {}

    def export_waveform_figure(self, path, channels, window, name, formats=None, profile="ieee-single",
                               display_unit="auto", relative_time=False, notes=None, style=None, time_marks=True) -> dict:
        """A formal waveform figure: an editor project with its own window of the record, exported natively."""
        from .waveform_publish import publish
        return publish(self, path, channels, window, name, formats=formats, profile=profile,
                       display_unit=display_unit, relative_time=relative_time, notes=notes, style=self._preset(style), time_marks=time_marks)

    def read_figure_style(self, path, page: int = 1, crop=None, width_cm=None, spots=None, figure: str | None = None) -> tuple[dict, bytes]:
        """A reference picture close up: the picture, measures of the named spots and the style fields to fill in."""
        from . import drawing_style, figure_family, picture_style
        if figure is not None and figure not in figure_family.KINDS:
            raise ValueError(f"figure 可选 {'、'.join(figure_family.KINDS)}")
        facts, png = picture_style.look(self._path(path), page=page, crop=crop, width_cm=width_cm, spots=spots)
        if figure is not None:
            facts["style_guide"] = drawing_style.guide(drawing_style.USED.get(figure) or [*figure_family.KINDS[figure][2]] or ["shared"])
        else:
            facts["classify"] = figure_family.guide()
        return facts, png

    def _saved_style(self, style):
        """A style table, {"path": file} for one saved in the workspace, or the program's own style for None and "house"."""
        from . import drawing_style
        if style == drawing_style.HOUSE or style is None:
            return drawing_style.house()
        if not (isinstance(style, str) or isinstance(style, dict) and set(style) in ({"path"}, {"file"}) and isinstance(next(iter(style.values())), str)):
            return style
        name = style if isinstance(style, str) else next(iter(style.values()))
        file = self._path(name)
        if file.suffix.lower() != ".json" or not file.is_file():
            raise ValueError(f"没有画法表文件 {name}；不写 style 就用程序自带的画法；要用别的就写画法表本身，或 {{path: 工作目录里的 .style.json}}")
        try:
            return json.loads(file.read_text(encoding="utf-8-sig"))
        except ValueError as exc:
            raise ValueError(f"画法表 {name} 不是能读的 JSON：{exc}") from None

    def _preset(self, style):
        """What ``figure.style`` may hold: a preset's name, a style table, or the one saved in a file."""
        if isinstance(style, str) and style.lower().endswith(".json") or isinstance(style, dict) and set(style) in ({"path"}, {"file"}):
            return self._saved_style(style)
        return style

    def draw_in_style(self, candidate_id, figure, style, name, content=None, formats=None, language=None,
                      unconfirmed_wiring: bool = False) -> dict:
        """One figure of a circuit (modes, circuit with controller, key waveforms) in the program's own style or a given one."""
        from . import style_figure
        from .waveform_publish import _inline_control
        candidate = self._get(candidate_id)
        if candidate.kind != "circuit":
            raise ValueError("draw_in_style 用主电路的候选；控制图绑定在主电路里（closed_loop.control）")
        table = candidate.table
        if style is None:           # the look the project's other figures have
            own = (table.get("figure") or {}).get("style")
            style = own if isinstance(own, dict) else None
        style = self._saved_style(style)
        connections = self._confirmed_wiring(candidate, unconfirmed_wiring)
        if figure != "modes":
            _inline_control(table, [candidate.base_dir, self.root])
        told = None
        if figure == "system" and (not isinstance(content, dict) or content.get("arrangement") is None and content.get("control", True)):
            # no arrangement of the caller's own: the controller stands as in the project, or as it was looked over
            from . import polished_lines
            lines, told = self._control_lines(candidate, None)
            if lines:
                table = polished_lines.applied(table, lines)
        made = style_figure.make(table, figure, style, content or {}, root=self.root, output=self._path(self.output_dir), name=name,
                                 open_record=self._path, formats=formats, language=language, profile=candidate.profile,
                                 base_dir=candidate.base_dir, revision=candidate.revision, connections=connections)
        return {**made, "control_lines": told} if told else made

    def scene_figure_guide(self) -> tuple[dict, bytes | None]:
        """How to draw a scene figure, the format of its table, the parts there are and a picture of them."""
        from .scene_guide import guide
        return guide()

    def draw_scene_figure(self, scene, name: str, final: bool = False, zoom=None, mono: bool = False,
                          formats=None, style=None) -> tuple[dict, bytes]:
        """A scene figure from a model's own table: a draft to look at, or the finished files."""
        from . import figure_family, scene_figure
        if isinstance(scene, dict) and set(scene) == {"path"}:
            scene = self._json(scene["path"], "场景图")
        recoloured = []
        if style is not None:
            style = self._preset(style)
            if not figure_family.is_family(style):
                raise ValueError("场景图的 style 用参考图的画法表（有 seen 或 shared 的那种），或 {path: 工作目录里的 .style.json}；"
                                 "不跟参考图时颜色写在场景表的 colors 里")
            scene, recoloured = figure_family.scene(scene, style)
        result = scene_figure.make(scene, output=self._path(self.output_dir), name=name, final=final, formats=formats,
                                   open_library=lambda file: self._json(file, "零件"))
        if recoloured:
            result["recoloured"] = recoloured
        return result, scene_figure.picture(Path(result["files"]["pdf"]), tuple(result["size_mm"]), zoom, mono)

    def _json(self, name, what: str) -> dict:
        file = self._path(name) if isinstance(name, str) else None
        if file is None or file.suffix.lower() != ".json" or not file.is_file():
            raise ValueError(f"没有{what}文件 {name}；写工作目录里的 .json")
        try:
            return json.loads(file.read_text(encoding="utf-8-sig"))
        except ValueError as exc:
            raise ValueError(f"{what}文件 {name} 不是能读的 JSON：{exc}") from None

    def export_harmonic_figure(self, path, signal, window, frequency_hz, name, harmonics=None, show_to=None,
                               cycle_signal=None, label=None, unit=None, x_axis="order", scale="percent",
                               y_max=None, include_dc=False, annotate=True, formats=None,
                               profile="ieee-single", style=None) -> dict:
        """A harmonic bar chart: the components of the THD reading of one channel, as a reopenable project."""
        from .waveform_spectrum import publish
        return publish(self, path, signal, window, frequency_hz, name, harmonics=harmonics, show_to=show_to,
                       cycle_signal=cycle_signal, label=label, unit=unit, x_axis=x_axis, scale=scale, y_max=y_max,
                       include_dc=include_dc, annotate=annotate, formats=formats, profile=profile, style=self._preset(style))

    def export_data_figure(self, figure, name=None, formats=None, profile="ieee-single", style=None) -> dict:
        """Results over any quantity, drawn from the result files themselves; with only ``data``, their columns."""
        from .data_figure import publish
        return publish(self, figure, name, formats=formats, profile=profile, style=self._preset(style))

    def check_device_meter(self, device_signal, reference, points, tolerance) -> dict:
        """The device's own meter (a controller signal from its sampled inputs) against an independent reading."""
        from .same_unit import device_meter
        return device_meter(self, device_signal, reference, points, tolerance)

    def check_setpoint_sweep(self, settings, runs, quantity, setpoint_range, tolerance, resolution=None) -> dict:
        """Set-points shown on one unchanged unit: both ends and a mid-point the check picks, each within tolerance."""
        from .same_unit import setpoint_sweep
        return setpoint_sweep(self, settings, runs, quantity, setpoint_range, tolerance, resolution)

    @_wait_from_the_call()
    @run_budget.workspace_operation
    def recheck_half_step(self, path, window, timeout_s=None, background: bool = False, *, deadline=None,
                          since=None) -> dict:
        """Rerun one window of a simulate_candidate record at half the step, from the run's own saved state.

        ``deadline`` (spice.ends_after): when the wait of the request this rerun is part of ends, ``timeout_s`` from
        this call at the latest."""
        from . import half_step_local, quick_screen
        from .spice import SpiceTimeout
        source = self._path(path)
        if source.suffix.lower() != ".csv":
            raise ValueError("请选择 simulate_candidate 生成的波形 CSV")
        quick_screen.refuse(source, "步长减半复核")
        if (not isinstance(window, (list, tuple)) or len(window) != 2
                or any(type(x) not in (int, float) for x in window)):
            raise ValueError("window 须给出起止秒数")
        if background:
            done = half_step_local.find(source, list(window))
            if done:
                return self._recheck_summary(done)
            plan = half_step_local.estimate(source, list(window))      # refuses a window it cannot rerun, now
            return self._started("recheck_half_step", {"path": str(source), "window": list(window)},
                                 lambda stop: self._recheck_summary(
                                     half_step_local.run(source, list(window), should_stop=stop)),
                                 limit_s=timeout_s, estimate_s=plan["seconds"])
        try:
            record = half_step_local.run(source, list(window), budget_s=timeout_s, deadline=deadline, since=since)
        except SpiceTimeout as exc:
            raise SpiceTimeout(f"{exc}。不想在调用里等这么久时：{BACKGROUND_HINT}") from None
        return self._recheck_summary(record)

    @_wait_from_the_call()
    @run_budget.workspace_operation
    def extend_run(self, path, stop_s, timeout_s=None, background: bool = False, *, deadline=None, since=None) -> dict:
        """Continue a simulate_candidate run past its end from its own saved state: a new, longer record."""
        from . import quick_screen, run_extension
        source = self._path(path)
        if source.suffix.lower() != ".csv":
            raise ValueError("请选择 simulate_candidate 生成的波形 CSV")
        quick_screen.refuse(source, "延长仿真")
        if type(stop_s) not in (int, float) or not math.isfinite(stop_s):
            raise ValueError("stop_s 须为秒数（延长后的终止时刻）")
        plan = run_extension.plan(source, float(stop_s))      # refuses a run it cannot continue, now
        out = self._path(self.output_dir)
        if background:
            return self._started("extend_run", {"path": str(source), "stop_s": stop_s},
                                 lambda stop: self._extended(run_extension.extend(source, float(stop_s), out,
                                                                                  should_stop=stop)),
                                 limit_s=timeout_s, estimate_s=plan["estimated_s"])
        return self._extended(run_extension.extend(source, float(stop_s), out, budget_s=timeout_s, deadline=deadline,
                                                   since=since))

    def _extended(self, record: dict) -> dict:
        path = Path(record["path"])
        start = f"从原运行 {record['restart_s']:.9g} s 的保存状态接续" if record["restart_s"] else "原记录缺少中间状态，从 0 时刻重建"
        return {**record, "path": path.relative_to(self.root).as_posix() if path.is_relative_to(self.root) else str(path),
                "note": (f"{start}到 {record['stop_s']:.9g} s，"
                         "新记录保留原始采样，可继续读数、判稳、步长减半复核和出图")}

    @_wait_from_the_call()
    def check_steady(self, path, signals, statistic, before_s, minimum=None, maximum=None, gate=None,
                     window_s=None, frequency_hz=None, cycle_signal=None, harmonics=None, unit=None,
                     wait_s=None, extend=None, timeout_s=None, background: bool = False, *, deadline=None) -> dict:
        """Rule 4.1b: three windows before ``before_s`` agree within the gate; 4.1c.iv: E for a shortened wait.

        A record that ends before it is steady is continued from its saved state (extend; on by default
        in unattended mode): the reading window moves to the end of the longer record and is rechecked
        at half the step."""
        from . import evidence, quick_screen, run_extension
        source = self._path(path)
        if source.suffix.lower() != ".csv" or not signals:
            raise ValueError("请选择工作目录下的 CSV 和实测通道")
        quick_screen.refuse(source, "稳态核对")
        if type(before_s) not in (int, float) or not math.isfinite(before_s):
            raise ValueError("before_s 须为秒数（读数窗口的起点）")
        if wait_s is not None and (type(wait_s) not in (int, float) or wait_s < 0):
            raise ValueError("wait_s 须为非负秒数（原文的等待时长）")
        args = dict(signals=signals, statistic=statistic, minimum=minimum, maximum=maximum, gate=gate,
                    window_s=window_s, frequency_hz=frequency_hz, cycle_signal=cycle_signal, harmonics=harmonics,
                    unit=unit, wait_s=wait_s)
        first = evidence.check_steady(source, signals, statistic, float(before_s), **{k: v for k, v in args.items()
                                                                                       if k not in ("signals", "statistic")})
        later = first.get("earliest_steady_s")
        if first["status"] not in ("not_steady", "open") or (
                later is not None and later + first["window_s"] <= first["record_s"][1] + 1e-12):
            return first          # steady, or steady later in this record: move the reading window there
        stop = self._next_stop(first)
        try:
            plan = run_extension.plan(source, stop, self._most(first))
        except run_extension.ExtendError as exc:
            first["continuation"] = {"status": "refused", "note": str(exc)}
            return first
        if extend is None:
            extend = self.unattended
        call = {"tool": "check_steady", "arguments": {"path": path, **{k: v for k, v in args.items() if v is not None},
                                                      "before_s": before_s, "extend": True}}
        if not extend:
            first["next_step"] += (f"。可以从这次运行保存的状态接着跑（不用从头重跑）：extend_run(path, stop_s={stop:g})，"
                                   "或 check_steady 加 extend=true 自动续跑、重判并做步长减半复核"
                                   + (f"（约 {plan['estimated_s']} 秒）" if plan["estimated_s"] is not None else ""))
            first["continue_with"] = call
            return first
        # in the background the wait is the job's own, from its start
        work = lambda halt, deadline=None: self._steady_by_continuation(source, args, first, budget_s=timeout_s,
                                                                        should_stop=halt, deadline=deadline)
        if background or (plan["estimated_s"] or 0) > INLINE_CONTINUATION_S:
            job = self._started("check_steady", call["arguments"], work, limit_s=timeout_s,
                                estimate_s=plan["estimated_s"])
            return {**job, "first_check": {k: first[k] for k in ("status", "note", "record_s", "at_reading") if k in first},
                    "continuation": {"status": "running", "plan": plan,
                                     "note": "记录在判稳之前就结束了：已在后台从这次运行保存的状态接着跑、重判稳并做步长减半复核；"
                                             "用 job_status 取结果"}}
        return work(None, deadline)

    @staticmethod
    def _most(check: dict) -> float:
        """The latest a steady test continues a run: four times the record, or ten windows past its end."""
        from .run_extension import MAX_FACTOR
        end, length = check["record_s"][1], check["window_s"]
        return max(end * MAX_FACTOR, end + CONTINUATION_WINDOWS * length)

    @staticmethod
    def _next_stop(check: dict) -> float:
        end, length = check["record_s"][1], check["window_s"]
        return float(f"{end + max(4 * length, 0.3 * end):.6g}")

    def _steady_by_continuation(self, source, args, first, *, budget_s=None, should_stop=None, deadline=None) -> dict:
        """Continue the run until three windows agree (at most three continuations), then read the last
        window and recheck it at half the step.  All of it within ``budget_s`` from here, or until ``deadline``."""
        from . import evidence, run_extension, waveform_readout
        from .spice import SpiceCancelled, SpiceError
        ends = deadline if deadline is not None or budget_s is None else time.monotonic() + budget_s
        length = first["window_s"]
        reading_span = length
        if args["statistic"] in waveform_readout.CYCLE_STATISTICS and args.get("frequency_hz"):
            # Leave room for complete measured cycles even when the run ends between zero crossings.
            reading_span = max(length, waveform_readout.AC_MIN_WINDOW) + 2 / args["frequency_hz"]
        limit = self._most(first)
        kw = {k: v for k, v in args.items() if k not in ("signals", "statistic")}
        record, check, rounds, why = source, first, [], None
        for _ in range(CONTINUATION_ROUNDS):
            end = check["record_s"][1]
            stop = min(limit, self._next_stop(check))
            left = None if ends is None else ends - time.monotonic()
            if stop <= end * (1 + 1e-9) or (left is not None and left <= 5):
                why = f"已到续跑上限（{limit:.9g} s：原记录的 4 倍或再加十个判稳窗口）或时间预算"
                break
            try:
                ext = run_extension.extend(record, stop, self._path(self.output_dir), budget_s=left,
                                           should_stop=should_stop, most=limit, deadline=ends)
            except SpiceCancelled:
                raise
            except (run_extension.ExtendError, SpiceError) as exc:
                why = str(exc).splitlines()[0][:300]
                break
            record = Path(ext["path"])
            before = max(first["before_s"], stop - reading_span)
            check = evidence.check_steady(record, args["signals"], args["statistic"], before, **kw)
            rounds.append({"path": str(record.relative_to(self.root)), "restart_s": ext["restart_s"], "stop_s": stop,
                           "elapsed_s": ext["elapsed_s"], "status": check["status"],
                           "windows_s": check["at_reading"].get("windows_s"),
                           "spread": check["at_reading"].get("largest_spread"), "gate": check.get("gate")})
            if check["status"] == "steady" and before + reading_span <= check["record_s"][1] + 1e-12:
                break
            if check["status"] == "steady":
                check.update(status="open", note="已到判稳时刻，后续记录尚未覆盖完整读数窗口")
        out = {"from": {"path": str(source.relative_to(self.root)), "status": first["status"], "note": first["note"]},
               "rounds": rounds}
        if check["status"] == "steady":
            start = check["before_s"]
            window = [start, min(start + reading_span, check["record_s"][1])]
            rel = str(record.relative_to(self.root))
            out["reading_window_s"] = window
            measure = dict(minimum=args.get("minimum"), maximum=args.get("maximum"),
                           frequency_hz=args.get("frequency_hz"), cycle_signal=args.get("cycle_signal"),
                           harmonics=args.get("harmonics"), unit=args.get("unit"))
            try:
                reading = self.measure_waveform(rel, args["signals"], args["statistic"], window, auto_recheck=False,
                                                **measure)
                step = evidence._half_step_call(reading)
                left = None if ends is None else ends - time.monotonic()
                has_value = reading.get("value") is not None and not reading.get("missing")
                if not reading.get("step_check") and (step or has_value) and (left is None or left > 5):
                    try:
                        pad = .25 / args["frequency_hz"] if args.get("frequency_hz") else 0.0
                        region = step["arguments"]["window"] if step else [
                            max(check["record_s"][0], window[0] - pad), min(check["record_s"][1], window[1] + pad)]
                        rerun = self.recheck_half_step(rel, region, timeout_s=left, deadline=ends)
                        reading = self.measure_waveform(rel, args["signals"], args["statistic"], window,
                                                        auto_recheck=False, half_step_path=rerun["half_step_path"], **measure)
                    except SpiceCancelled:
                        raise
                    except (ValueError, OSError) as exc:
                        out["half_step_error"] = str(exc).splitlines()[0][:300]
                sc = reading.get("step_check") or {}
                out["reading"] = {k: reading[k] for k in ("status", "value", "worst_signal", "window_s", "unit", "missing")
                                  if k in reading}
                out["half_step"] = {k: sc[k] for k in ("converged", "settled_by_margin", "value_half_step", "restart_s",
                                                       "note") if k in sc} or {"status": "missing",
                                                                              "note": (reading.get("missing") or [""])[-1]}
            except SpiceCancelled:
                raise
            except (ValueError, OSError) as exc:
                out["reading"] = {"status": "open", "note": str(exc).splitlines()[0][:300]}
            drift = run_extension.bench_drift(record, evidence._context_table(record), check["at_reading"].get("windows_s") or [])
            if drift:
                out["bench_drift"] = drift
            step_result = out.get("half_step", {})
            confirmed = step_result.get("converged") or step_result.get("settled_by_margin")
            out["status"] = "steady" if confirmed else "open"
            out["note"] = (f"续跑到 {check['record_s'][1]:.9g} s，读数前三窗一致。"
                           f"读数窗口为 {window[0]:.9g}～{window[1]:.9g} s。"
                           + ("步长减半复核一致。" if confirmed else "步长减半复核尚未证实该读数。"))
        else:
            why = why or f"已续跑 {len(rounds)} 次，仍缺稳定证据"
            if check.get("gate") == 0:
                why += "，本次窗口的读数触及或跨过限值，请核对设计余量"
            detail = "；".join(check["at_reading"].get("not_steady") or [])
            out["status"] = check["status"]
            out["note"] = (f"续跑到 {check['record_s'][1]:.9g} s 后仍不能判为稳定：{why}"
                           + (f"（{detail}）" if detail else "") + "；交卷时写明稳态未证实和原因")
        return {**check, "path": record.relative_to(self.root).as_posix(), "continuation": out}

    @_wait_from_the_call()
    @run_budget.workspace_operation
    def compare_models(self, path, signals, statistic, window, minimum=None, maximum=None, frequency_hz=None,
                       cycle_signal=None, harmonics=None, unit=None, steady_window_s=None, gate=None, lead_s=None,
                       max_step_s=None, record_step_s=None, timeout_s=None, background: bool = False,
                       keep_averaged=None, *, deadline=None, since=None) -> dict:
        """Rule 4.3a: delta between an averaged-model record and the switching model of the same design."""
        from . import evidence, model_compare, quick_screen
        from .spice import SpiceTimeout
        source = self._path(path)
        if source.suffix.lower() != ".csv" or not signals or not all(isinstance(s, str) and s for s in signals):
            raise ValueError("请选择 simulate_candidate 生成的平均模型 CSV 和实测通道")
        quick_screen.refuse(source, "平均模型与开关模型的比对")
        if (not isinstance(window, (list, tuple)) or len(window) != 2
                or any(type(x) not in (int, float) for x in window) or window[1] <= window[0]):
            raise ValueError("window 须给出递增的起止秒数")
        for name, value in (("lead_s", lead_s), ("max_step_s", max_step_s), ("record_step_s", record_step_s),
                            ("steady_window_s", steady_window_s)):
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value <= 0):
                raise ValueError(f"{name} 须为正数")
        window = [float(window[0]), float(window[1])]
        steady = None
        if steady_window_s is not None:
            steady = {"window_s": steady_window_s, "gate": gate}
            lead_s = max(lead_s or 0.0, 4 * steady_window_s)
        if keep_averaged is not None and (not isinstance(keep_averaged, list)
                                          or not all(isinstance(x, str) for x in keep_averaged)):
            raise ValueError("keep_averaged 须是 closed_loop 输出名的列表")
        opts = dict(lead_s=lead_s, max_step_s=max_step_s, record_step_s=record_step_s, keep_averaged=keep_averaged)
        reading = dict(minimum=minimum, maximum=maximum, frequency_hz=frequency_hz, cycle_signal=cycle_signal,
                       harmonics=harmonics, unit=unit, steady=steady)

        def finish(segment):
            return evidence.compare_readings(source, segment, signals, statistic, window, **reading,
                                             figure_dir=Path(segment["path"]).parent)

        done = model_compare.find(source, window, max_step_s, keep_averaged, record_step_s=record_step_s,
                                  start_by=model_compare.start_by_of(window, lead_s))
        if done:
            return finish(done)
        if background:
            plan = model_compare.estimate(source, window, **opts)
            return self._started("compare_models", {"path": str(source), "signals": list(signals),
                                                    "statistic": statistic, "window": window, **reading, **opts},
                                 lambda stop: finish(model_compare.run(source, window, should_stop=stop, **opts)),
                                 limit_s=timeout_s, estimate_s=plan["seconds"])
        try:
            segment = model_compare.run(source, window, budget_s=timeout_s, deadline=deadline, since=since, **opts)
        except SpiceTimeout as exc:
            raise SpiceTimeout(f"{exc}。不想在调用里等这么久时：{BACKGROUND_HINT}") from None
        return finish(segment)

    @run_budget.workspace_operation
    def close_out(self, candidate_id: str, review: list[str] | None = None) -> dict:
        """What each reading of the circuit as it stands needs next, and the calls that make it (close_out.py).

        Reads only, except that a case needing switching windows gets its switching variant staged as a
        candidate (the same circuit, its bridge legs on the switching model) for the run_design_cases call."""
        from . import close_out
        if review is not None and not (isinstance(review, list) and all(isinstance(x, str) for x in review)):
            raise ValueError("review 写成指标编号的列表，如 [\"4a\"]：只有点名的指标在余量不够时补精确证据")
        got = close_out.plan(self, candidate_id, review=review or ())
        spec_file = self._path(self.output_dir / "close-out" / f"{got['spec_sha256'][:12]}.spec.json")
        given = json.loads((self._path(self.output_dir) / got["batch"] / "checkpoint-input.json").read_text(encoding="utf-8"))
        spec_file.parent.mkdir(parents=True, exist_ok=True)
        spec_file.write_text(json.dumps(given["spec"], ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        def variant(table):
            # Staging a proposed rerun is not an edit of the delivery circuit.
            return self.create_candidate(table, base_candidate_id=candidate_id, _derived=True)["candidate_id"]

        runs, plain = [], {}
        for item in got["runs"]:
            x = {k: v for k, v in item.items() if k not in ("table", "evidence_table")}
            on = {"bench": item["bench"]} if item.get("bench") else {}
            if item["action"] == "windows":
                x["candidate_id"] = variant(item["table"])
                x["call"] = {"tool": "run_design_cases", "arguments": {
                    "candidate_id": x["candidate_id"], "path": str(spec_file), "cases": [item["case"]], "reuse": True,
                    **({"windows_at": {item["case"]: item["windows_at"]}} if item.get("windows_at") else {}),
                    **({"averaged_max_step": {item["case"]: item["averaged_max_step"]}}
                       if item.get("averaged_max_step") else {}), **on}}
            elif item["action"] in ("rerun", "redraw"):
                # the cases of one bench setting in one call, on the bench their readings were taken on
                group = plain.setdefault(item.get("under"), {"cases": [], "table": item.get("table"), "on": on})
                group["cases"].append(item["case"])
            elif item["action"] == "original_axis":
                x["next_step"] = ("按原时间轴补跑：指标表里这个工况去掉 storage_speedup（时长和事件时刻按原值）再用 "
                                  "run_design_cases 跑这个工况")
            elif item["action"] == "review":
                x["next_step"] = "点名复核：用 plan_evidence 按这几项列出的证据补齐（tier=strict 为正式复核）"
            elif item["action"] == "efficiency":
                # the case as the batch ran it: efficiency_estimate continues each point from its saved state
                x["candidate_id"] = variant(item["table"])
                target_id, target_name = candidate_id, "交付电路"
                if item.get("power_file") and "evidence_table" in item:
                    target_id = variant(item["evidence_table"])
                    target_name = f"交付电路 {candidate_id} 按 {item['case']} 的台架指令给定"
                    x["evidence_candidate_id"] = target_id
                if item.get("power_file") and any(item["arguments"].get(side) == [] for side in ("input", "output")):
                    x["next_step"] = "效率端口不全，先核对电压、电流测量通道：" + "；".join(item["missing"])
                elif item.get("power_file"):
                    x["call"] = {"tool": "efficiency_estimate",
                                 "arguments": {"candidate_id": x["candidate_id"], **item["arguments"]}}
                    # the delivery circuit by name: the switching-window variants close_out stages run later than the
                    # design and have another power-stage digest (#497 review: all three points read "version mismatch")
                    x["next_step"] = ("调 call（一次算齐各点，每点原步一次、步长减半一次）；各点报告的工作点（operating）"
                                      "与 points 里 expect 记录的读数对得上，再用 plan_evidence 的 efficiency.points 交这一项，"
                                      f"并传 candidate_id=\"{target_id}\"（{target_name}；不要用开关短窗变体的编号）")
                else:
                    x["next_step"] = item["missing"][0]
            runs.append(x)
        if plain:
            runs = [r for r in runs if r.get("action") not in ("rerun", "redraw")]
            for under, group in plain.items():
                cid = variant(group["table"]) if group["table"] is not None else candidate_id
                runs.append({"cases": group["cases"], "action": "rerun", "under": under,
                             **({"candidate_id": cid} if cid != candidate_id else {}),
                             "call": {"tool": "run_design_cases", "arguments": {
                                 "candidate_id": cid, "path": str(spec_file), "cases": group["cases"], "reuse": True,
                                 **group["on"]}}})
        return {**got, "runs": runs, "spec_path": str(spec_file)}

    def _efficiency_target(self, candidate_id):
        """Bind once before queueing. Never infer the current design from the submitted reports."""
        from . import checkpoint_reading, efficiency
        source = "candidate"
        event = None
        if candidate_id is None:
            event = next((e for e in reversed(self.design_log.load()["events"])
                          if e.get("kind") in ("run", "review")), None)
            if event is not None:
                candidate_id, source = event.get("candidate_id"), event["kind"]
            else:
                with self._lock:
                    circuits = [cid for cid, c in self._candidates.items() if c.kind == "circuit"]
                if not circuits:
                    return {"status": "unbound", "note": "只复算所给报告，未核对交付版本。交付时请指定 candidate_id"}
                if len(circuits) != 1:
                    return {"status": "unavailable", "note": "有多份电路候选，请用 candidate_id 指定交付版本"}
                candidate_id, source = circuits[0], "only_candidate"
        with self._lock:
            candidate = self._candidates.get(candidate_id)
        if candidate is not None:
            if candidate.kind != "circuit":
                raise ValueError("效率证据需要电路候选的 candidate_id")
            layout = efficiency.resolved_layout(Layout.from_dict(candidate.table), candidate.base_dir)
        elif event is not None:
            # The in-memory candidates are gone after restart. Use precisely this batch's frozen input,
            # never an older available run or a controller file that may since have been edited.
            try:
                path = Path(event["report_file"]).with_name(checkpoint_reading.INPUT_FILE)
                table = json.loads(self._path(path).read_text(encoding="utf-8"))["table"]
                if isinstance((table.get("closed_loop") or {}).get("control"), str):
                    raise ValueError("unresolved controller")
                layout = Layout.from_dict(table)
                source = "checkpoint"
            except (KeyError, TypeError, ValueError, OSError):
                return {"status": "unavailable", "note": "缺少当前设计的批次快照，请重新读取电路并指定 candidate_id"}
        else:
            raise ValueError("未知电路候选，请重新读取电路并指定 candidate_id")
        return {"source": source, "candidate_id": candidate_id, "stage_version": efficiency.STAGE_VERSION,
                "stage_sha256": efficiency.stage_sha256(layout.to_dict())}

    @_wait_from_the_call()
    def plan_evidence(self, items, run: bool = False, timeout_s=None, background: bool = False,
                      candidate_id: str | None = None, *, deadline=None) -> dict:
        """Every piece of evidence each item needs under the frozen rules: present, missing, and the calls that make it."""
        from . import evidence
        deadline = evidence.wait_ends(run, timeout_s, deadline)       # without timeout_s: ten minutes, from here as well
        evidence.check_items(items)
        target = self._efficiency_target(candidate_id) if any(i.get("kind") == "efficiency" for i in items) else None
        if background:
            args = {"items": items, "run": True}
            if target:
                args["design_binding"] = target
            return self._started("plan_evidence", args,
                                 lambda stop: evidence.plan(self, items, run=True, should_stop=stop, target=target),
                                 limit_s=timeout_s)
        return evidence.plan(self, items, run=run, timeout_s=timeout_s, target=target, deadline=deadline)

    @staticmethod
    def _recheck_summary(record: dict) -> dict:
        start, (a, b) = record["restart_s"], record["refined_s"]
        return {"half_step_path": record["path"], "restart_s": start, "refined_s": [a, b],
                "max_step_s": record["max_step_s"], "record_step_s": record["record_step_s"],
                "elapsed_s": record.get("elapsed_s"), "notes": record.get("notes", []),
                "note": (f"从原仿真 {start:.9g} s 时保存的全部状态接着跑" if start else "从 0 时刻跑起")
                        + f"到 {b:.9g} s，最大积分步长减半；{a:.9g}～{b:.9g} s 的记录间隔减半。"
                          "对同一份 CSV、落在这段时间内的窗口再调 measure_waveform，会自动用这份记录复核。"}

    @staticmethod
    def _find_half_step(source, region):
        """A half-step record of this run that covers ``region``: a local one, or simulate_candidate's whole rerun."""
        from . import half_step_local
        found = half_step_local.find(source, region)
        if found:
            return found
        whole = source.parent / "half_step" / source.name
        if (whole.is_file() or run_budget.kept_window(whole, region)) and (source.parent / half_step_local.CONTEXT).is_file():
            return {"path": str(whole), "restart_s": 0.0, "refined_s": None}
        return None

    def _half_step_reading(self, result, source, half_step_path, step_tolerance, wave, signals, units, statistic,
                           window, options, cycle_signal, auto_recheck=True, step_rule="engineering", deadline=None):
        from . import half_step_local, spec_run, step_check, waveform_readout
        from .spice import SpiceCancelled, SpiceError, ends_after, first_end, time_left
        tolerance = step_check.tolerance_of(step_tolerance)
        names = [*signals, *([cycle_signal] if cycle_signal else [])]
        compared, found, scope = window, None, "window"
        if half_step_path is None:
            if result["status"] != "pass":
                return result
            a, b = result.get("window_s", window)
            # the measured-cycle search looks a quarter cycle beyond both ends of the window
            pad = .25 / options["frequency_hz"] if options["frequency_hz"] else 0.0
            # and a measuring bandwidth needs its low pass settled on the halved record too
            lead = waveform_readout.settling_s(options["bandwidth_hz"])
            region = [max(wave.t[0], min(a, window[0]) - max(pad, lead)), min(wave.t[-1], max(b, window[1]) + pad)]
            near = None
            if statistic in PEAK_STATISTICS and result.get("channels"):
                spacing = _record_spacing(wave.t, [a, b])
                point = result["channels"][result["worst_signal"]]["points"][0][0]
                if spacing:
                    near = [max(a, point - NEAR_WORST_ROWS * spacing - lead), min(b, point + NEAR_WORST_ROWS * spacing)]
            found = self._find_half_step(source, region)
            if found is None and region[0] < min(a, window[0]):
                # a record made for another reading of the same window (a different fundamental, so a
                # different quarter cycle of search room) serves: the window itself is refined in it
                # and the rerun was already running through the search room before it
                found = half_step_local.find(source, [min(a, window[0]), region[1]], lead=region[0])
            if found is None and near:
                found = half_step_local.find(source, near)
                if found:
                    scope, compared = "worst_point", near
            failure = ""
            if found is None:
                try:
                    plans = [("window", region, half_step_local.estimate(source, region))]
                    if near and near != region:
                        plans.append(("worst_point", near, half_step_local.estimate(source, near)))
                except half_step_local.RecheckError as exc:
                    result["status"] = "open"
                    result.setdefault("missing", []).append(
                        f"缺步长减半复核，不判合格：没有步长减半的同一次仿真记录（half_step_path）。{exc}")
                    return result
                # both tries within one wait: the neighbourhood of the worst point gets what the window left.  It ends
                # with the request's own wait, of which reading the records above has already used some
                most = 2 * AUTO_RECHECK_S
                ends = first_end(deadline, ends_after(most))
                for kind, where, plan in (plans if auto_recheck else []):
                    if plan["seconds"] is None or plan["seconds"] > AUTO_RECHECK_S:
                        continue
                    if time_left(ends, most) <= 0:
                        failure = failure or "等待时限已到，没有再启动仿真"
                        break
                    try:
                        found = half_step_local.run(source, where, budget_s=most, deadline=ends)
                        scope, compared = kind, (window if kind == "window" else where)
                        break
                    except SpiceCancelled:
                        raise
                    except SpiceError as exc:
                        failure = str(exc).strip().splitlines()[-1][:300]
                if found is None:
                    kind, where, plan = plans[0]
                    seconds = plan["seconds"]
                    budget = max(120, math.ceil((seconds or 300) * 2 / 60) * 60)
                    call = {"tool": "recheck_half_step",
                            "arguments": {"path": str(source), "window": where, "timeout_s": budget},
                            "restart_s": plan["restart_s"], "estimated_s": None if seconds is None else round(seconds)}
                    lengthy = seconds is None or seconds > BACKGROUND_FROM_S
                    if lengthy:
                        call["arguments"] = {"path": str(source), "window": where, "background": True}
                    text = (f"缺步长减半复核，不判合格：读数窗口 {where[0]:.9g}～{where[1]:.9g} s 还没有"
                            "“最大积分步长和记录间隔各减半”的重跑记录。补法：调用 recheck_half_step"
                            f"(path, window=[{where[0]:.9g}, {where[1]:.9g}], timeout_s={budget})，它从原仿真 "
                            f"{plan['restart_s']:.9g} s 时保存的状态接着跑，不重跑全程"
                            + (f"，预计约 {_wait_text(seconds)}" if seconds else "")
                            + ("。这次补跑较长：把 timeout_s 换成 background=true 可以转到后台跑，"
                               "调用马上返回，期间能继续读别的数，用 job_status 查它跑完没有" if lengthy else "")
                            + "；跑完后原样再调一次 measure_waveform，会自动用上这份记录")
                    if len(plans) > 1:
                        _, close, cheap = plans[1]
                        call["or_worst_point_only"] = {"window": close, "restart_s": cheap["restart_s"],
                                                       "estimated_s": None if cheap["seconds"] is None else round(cheap["seconds"])}
                        text += (f"。峰值类读数也可以只复核最差点附近：window=[{close[0]:.9g}, {close[1]:.9g}]"
                                 "（冻结判定规则允许“在最差点附近把步长减半重跑一段”）")
                    if failure:
                        text += f"。刚才自动补跑没跑成：{failure}"
                    result.update(status="open", next_step=call)
                    result.setdefault("missing", []).append(text)
                    return result
            other = Path(found["path"])
        else:
            other = run_budget.whole_record(self._path(half_step_path))     # a kept-windows file, as for path
            if other.suffix.lower() != ".csv" or other == source:
                raise ValueError("half_step_path 须是同一电路步长减半后另存的 CSV（或它的 .windows.csv.gz），不能是原记录本身")
        half = spec_run.Wave(other, {}, signals=names, window=compared)
        half.period_from, half.bandwidth_hz = source, options["bandwidth_hz"]
        spacing = [_record_spacing(w.t, compared) for w in (wave, half)]
        if None in spacing or spacing[1] > spacing[0] * 0.6:
            if half_step_path is None:
                result["status"] = "open"
                result.setdefault("missing", []).append(
                    "缺步长减半复核，不判合格：已有的减半记录在读数窗口内记录间隔没有减半（行数上限）。"
                    f"补法：调用 recheck_half_step(path, window=[{compared[0]:.9g}, {compared[1]:.9g}]) 只细记这个窗口")
                return result
            raise ValueError(f"half_step_path 在读数窗口内的记录间隔（{spacing[1]}）不到原记录（{spacing[0]}）的一半，"
                             "不是步长减半的记录")
        if options["recorded_max_step_s"] is not None:
            options["recorded_max_step_s"] /= 2
        if options["scope_state"]:
            # the twin starts its scope from the same recorded instant (review of #469: the state was dropped
            # whenever it was not at the twin's first row, and a 20 mV ripple was read as 365 mV at half step)
            _, problem = waveform_readout.scope_state_start(half.t, options["scope_state"], compared)
            if problem and half_step_path is not None:
                raise ValueError(f"half_step_path 的记录接不上 scope_state：{problem}")
            if problem:
                result["status"] = "open"
                result.setdefault("missing", []).append(
                    f"缺步长减半复核，不判合格：步长减半的记录 {other.name} 接不上 scope_state（{problem}），"
                    "示波器起始状态带不过去，不能读。补法：重给减半记录里那一时刻的 scope_state，或换一份从该时刻起有记录的减半记录")
                return result
        first = result
        if scope == "worst_point":
            # frozen rule 4.2.b: the stretch around the worst point is read on both records
            first = waveform_readout.measure(wave.t, {s: wave.column(s) for s in signals}, statistic, compared,
                                             unit=next(iter(units)), **options)
        reading = waveform_readout.measure(half.t, {s: half.column(s) for s in signals}, statistic, compared,
                                           unit=next(iter(units)), reference=half.column(cycle_signal) if cycle_signal else None,
                                           **options)
        # a THD is a small ratio: its change at half step is weighed against the limit, as for a regulation
        scale = options["maximum"] or 0.0 if statistic == "thd" else 0.0
        history_hint = waveform_readout.ripple_history_hint(first, reading) if statistic == "ripple_vpp" else None
        checked = step_check.verdict(first, reading, tolerance, scale=scale,
                                     limits=[options["minimum"], options["maximum"]], statistic=statistic,
                                     rule=step_rule, suggest_halving=not history_hint)
        record = {**checked["step_check"], "half_step_source": str(other), "scope": scope}
        twin = reading.get("scope_settled")
        if isinstance(twin, dict):
            # the twin's own design reading of a ripple read without the problem's wait: design_margin grades both
            record["scope_settled_half_step"] = {
                "value": twin.get("value"), "bound": twin.get("bound"), "usable": twin.get("usable"),
                "start_tail_v": twin.get("start_tail_v"), "note": twin.get("note"),
                "earliest_window_start_s": twin.get("earliest_window_start_s"), "record_until_s": twin.get("record_until_s")}
        if found:
            record.update(compared_window_s=list(compared), restart_s=found.get("restart_s"),
                          refined_s=found.get("refined_s"))
        status = checked["status"] if first is result or checked["status"] != "pass" else result["status"]
        result.update(status=status, step_check=record)
        if checked["step_check"].get("margin_note"):
            result.setdefault("notes", []).append(checked["step_check"]["margin_note"])
        if record.get("note"):
            result.setdefault("missing", []).append(record["note"])
            if "half_step_open" not in record and not history_hint:
                try:
                    table = half_step_local._context(source)["table"]
                except half_step_local.RecheckError:
                    table = None       # a record of another tool: no circuit to name the step from
                result["missing"].append(step_check.advice(table))     # a smaller step is the remedy only when the reading moved
        if history_hint:
            result.setdefault("missing", []).append(history_hint)
        return result

    def _spec(self, spec: dict | None, path: str | None) -> dict | None:
        from . import design_spec
        if spec is not None and path is not None:
            raise ValueError("Pass either spec or path.")
        if path is not None:
            source = self._path(path)
            if not source.name.lower().endswith(".spec.json"):
                raise ValueError("Choose a .spec.json file.")
            spec = design_spec.load(source)
        if spec is not None:
            issues = design_spec.check(spec)
            if issues:
                raise ValueError("指标表有问题：" + "；".join(issues))
        return spec

    def design_review(self, candidate_id: str, spec: dict | None = None, path: str | None = None,
                      answers: dict | None = None, reviewer: str | None = None, findings: list | None = None,
                      losses: list | None = None) -> dict:
        """The design-review checklist of a circuit candidate, with what the program can see for each question."""
        from . import control_rehearsal, design_flow, magnetic_loss, plan_verification
        candidate = self._get(candidate_id)
        if candidate.kind != "circuit":
            raise ValueError("设计评审对着电路候选做")
        if self.unattended and (reviewer or findings is not None):
            raise ValueError("无人模式仅记录设计者自己的 answers。独立评审须由另一次评审流程登记。")
        full = self._spec(spec, path)
        # in this workspace: the run-time item reads the pace this workspace's runs measured (run_budget._pace;
        # cross-review of #439: 20,000 steps a second on record, the plan still estimated at the plan pace)
        rows = run_budget.in_workspace(self.output_dir, design_flow.review, candidate.table, full,
                                       base_dir=candidate.base_dir, profile=candidate.profile)
        # the problem's actions run once on the bound controller (control_rehearsal.py): facts under their
        # items, and a flagged item of its own when a latch, a protection or an integrator misbehaves
        rehearsal = run_budget.in_workspace(self.output_dir, control_rehearsal.rehearse, candidate.table, full,
                                            base_dir=candidate.base_dir, profile=candidate.profile,
                                            out_dir=self.output_dir / "control_rehearsal")
        rows = control_rehearsal.add_to(rows, rehearsal)
        given = magnetic_loss.stated(losses, candidate.table) if losses is not None else self._stated_losses(candidate_id)
        of_parts, designs, refused = magnetic_loss.bound(candidate.table, [candidate.base_dir, self.root])
        if magnetic := magnetic_loss.plan_row(candidate.table, full, of_parts, designs, refused, given):
            rows.append(magnetic)
        known = {row["id"] for row in rows}
        if answers is not None:
            if not isinstance(answers, dict) or set(answers) - known or not all(isinstance(v, str) for v in answers.values()):
                raise ValueError(f"answers 写成 {{清单项 id: 回答}}，id 可用 {sorted(known)}")
        if findings is not None:
            findings = design_flow.check_findings(findings, known)
            if not (reviewer or "").strip():
                raise ValueError("findings 是评审的结论：reviewer 写明是谁评审的（哪个模型或哪位用户），不能是做设计的模型自己")
        if answers is not None or findings is not None or losses is not None:
            self.design_log.add("review", candidate_id=candidate_id, answers=answers or {}, reviewer=reviewer or "",
                                **({"findings": findings} if findings is not None else {}),
                                **({"losses": given} if losses is not None else {}))
        recorded, who, doubts = {}, "", None
        for event in self.design_log.load()["events"]:
            if event["kind"] == "review" and event.get("candidate_id") == candidate_id:
                recorded.update(event.get("answers", {}))
                who = event.get("reviewer") or who
                if "findings" in event:
                    doubts = event["findings"]
        for row in rows:
            row["answer"] = recorded.get(row["id"])
        execution = plan_verification.verify(candidate.table, full, candidate.profile, candidate.base_dir,
                                             page_text="\n".join(recorded.values()))
        self._review = {"rows": rows, "spec": full, "path": path, "candidate_id": candidate_id,
                        "reviewer": who, "findings": doubts}
        self.design_log.target = candidate
        open_items = design_flow.need_answers(rows, recorded)
        flagged = [row["title"] for row in rows if row["flag"]]
        result = {"candidate_id": candidate_id, "checklist": rows, "flagged": flagged, "unanswered": open_items,
                  "reviewed": doubts is not None, "findings": doubts or [], "execution_check": execution,
                  **({"rehearsal": control_rehearsal.summary(rehearsal)} if rehearsal else {}),
                  "reviewer_prompt": design_flow.REVIEWER_PROMPT, "tally": self.design_log.tally()}
        # told before the spec goes on the plan page: a duration changed after its approval is another spec
        from . import run_check
        _with_short_records(result, run_check.short_records(
            Layout.from_dict(candidate.table), full, profile=candidate.profile, base_dir=candidate.base_dir) if full else [])
        if self.unattended:
            result.pop("reviewer_prompt")
            if open_items:
                result["next_step"] = {"tool": "design_review", "note":
                    "自行核对清单并用 answers 填写设计依据，先处理工具标出的问题。还没答的：" + "、".join(open_items)}
            else:
                result["next_step"] = {"tool": "checkpoint", "arguments": {"stage": "plan", "action": "open"},
                                       "note": "可记录方案、预计最紧的余量及尚待运行核实的问题，然后自行仿真。"}
        elif open_items:
            result["next_step"] = {"tool": "design_review", "note": (
                "逐项回答（由谁、限到多少、依据），工具发现问题的项先改电路再答；把清单、回答和原理图交给另一个模型"
                "（不是你自己）按 reviewer_prompt 评审，然后带 answers、reviewer 和 findings 再调用一次。还没答的：" + "、".join(open_items))}
        elif doubts is None:
            result["next_step"] = {"tool": "design_review", "note": (
                "清单已答完，还没有评审：把清单、回答和原理图交给另一个模型（不是你自己）按 reviewer_prompt 评审，"
                "把它有疑问的项用 findings=[{item, concern, suggestion}] 连同 reviewer 交回来，没有疑问交 []。"
                "用户不会自己再审一遍九项。实在没有第二个模型时才直接开检查点 1，页面会醒目写明这一版没有评审")}
        else:
            result["next_step"] = {"tool": "checkpoint", "arguments": {"stage": "plan", "action": "open"},
                                   "note": "已评审：summary 写一句方案（拓扑、主要参数、控制方式），tightest 列预计最紧的 2～3 项余量，"
                                           "有疑问的项用 question 和 options 请用户定，开检查点 1"}
        if execution["issues"]:
            result["next_step"] = {"tool": "design_review", "note": "修订工程或工况后重新核对：" + "；".join(execution["issues"])}
        return result

    def _stated_losses(self, candidate_id: str) -> list[dict]:
        """The magnetic losses last given at a design review of this circuit or, while it has none, of the design:
        each counts only while its part keeps the value it was worked out for (magnetic_loss.current)."""
        given = [e for e in self.design_log.load()["events"] if e["kind"] == "review" and "losses" in e]
        own = [e for e in given if e.get("candidate_id") == candidate_id]
        return (own or given or [{"losses": []}])[-1]["losses"]

    def _execution_check(self, candidate_id, spec, path, page_text):
        from . import plan_verification
        candidate = self._get(candidate_id)
        if path and self._spec(None, path) != spec:
            raise ValueError("指标表在评审后改过，请按当前文件重新 design_review")
        if candidate.source_path:
            saved = _digest(_json(json.loads(candidate.source_path.read_text(encoding="utf-8-sig"))))
            if saved not in (candidate.source_revision, candidate.revision):
                raise ValueError("电路文件在评审后改过，请重新读取并 design_review")
        checked = plan_verification.verify(candidate.table, spec, candidate.profile, candidate.base_dir, page_text=page_text)
        if checked["issues"]:
            raise ValueError("方案和实际工况不符：" + "；".join(checked["issues"]))
        return checked

    def checkpoint(self, stage: str, action: str = "open", summary: str | None = None,
                   owner_words: str | None = None, report: str | None = None,
                   attachments: list[str] | None = None, figures: list[str] | None = None,
                   problem: str | None = None, change_notes: dict | None = None, page_id: str | None = None,
                   details: str | None = None, question: str | None = None, options: list[str] | None = None,
                   problems: list[dict] | None = None, change_results: dict | None = None,
                   tightest: list[str] | None = None, readings: list[dict] | None = None,
                   approves: list[str] | None = None, delegated_by: str | None = None) -> dict:
        """One of the three owner checkpoints: open it with a page for the owner, or record the owner's answer."""
        with self.design_log.transaction():
            return self._checkpoint(stage, action, summary, owner_words, report, attachments, figures, problem,
                                    change_notes, page_id, details, question, options, problems, change_results, tightest,
                                    readings, approves, delegated_by)

    def _outside_readings(self, readings, data: dict, batch: dict) -> list[dict]:
        """The readings taken outside the batch table that the designer lists on the results page, each checked:
        measure_waveform read it against limits in this workspace (its readout id is in the design log), from
        a run of the circuit as it stands, against the indicator's own limits, with a statistic that reads
        that quantity; the case is one of the spec's and the indicator belongs to it.  Its margin is graded
        again with the indicator's own needed margin."""
        from . import checkpoint_reading, design_flow, design_margin, design_page, design_spec, evidence, quick_screen
        if readings is None:
            return []
        if not isinstance(readings, list) or not all(isinstance(r, dict) for r in readings):
            raise ValueError("readings 写成列表，每项 {\"readout\": measure_waveform 返回的 readout_id, "
                             "\"indicator\": 指标编号, \"case\": 工况编号}")
        events = data["events"]
        runs = [e for e in events if e.get("kind") == "run"]
        marks = design_page.versions(runs)
        now = marks[-1] if marks else 0
        kept = {e["readout"]: e for e in events if e.get("kind") == "reading" and e.get("readout")}
        indicators = batch.get("indicators") or {}
        all_cases = batch.get("all_cases") or {}
        checks = checkpoint_reading.CaseReadings(self, batch)
        labels = {}
        for e in runs:
            for r in e.get("rows") or []:
                labels.setdefault(r.get("indicator"), (r.get("label"), r.get("target")))
        reads = {"output_ripple": ("ripple_vpp",), "thd_input_current": ("thd",), "thd_output_voltage": ("thd",),
                 "power_factor": ("power_factor",), "output_frequency": ("frequency",)}
        elsewhere = {"efficiency": "效率按器件手册补齐损耗，用 efficiency_estimate 算",
                     "load_regulation": "调整率由 run_design_cases 按几个工况的读数合算",
                     "line_regulation": "调整率由 run_design_cases 按几个工况的读数合算",
                     "temperature_rise": "温升要按损耗和热阻估算"}
        out = []
        for n, item in enumerate(readings, 1):
            where = f"readings 第 {n} 项"
            readout, iid, case = (str(item.get(k) or "").strip() for k in ("readout", "indicator", "case"))
            if not readout or not iid or not case:
                raise ValueError(f"{where} 要写 readout（measure_waveform 返回的 readout_id）、indicator 和 case")
            got = kept.get(readout)
            if got is None:
                raise ValueError(f"{where}：没有编号 {readout} 的读数。只能登记 measure_waveform 在这个工作区按限值"
                                 "（minimum / maximum）读出、返回了 readout_id 的读数")
            for key in ("source", "half_step_source"):
                if got.get(key):
                    quick_screen.refuse(got[key], f"{where}（{readout}）")
            if "run" in got:
                if not 0 <= got["run"] < len(runs) or marks[got["run"]] != now:
                    raise ValueError(f"{where}：{readout} 读的是改电路之前那一版的仿真记录。用现在这版电路重跑这个工况再读")
                origin = runs[got["run"]]
                under = origin.get("conditions")
            elif isinstance(got.get("design"), dict) and isinstance(data.get("design"), dict):
                same = (got["design"].keys() == data["design"].keys()
                        and all(design_page.same(got["design"][k], data["design"][k]) for k in got["design"]))
                if not same:
                    raise ValueError(f"{where}：{readout} 的记录不是现在这版电路仿真的。用现在这版电路重跑这个工况再读")
                origin, under = None, got.get("under")
            else:
                raise ValueError(f"{where}：查不到 {readout} 的记录是哪一版电路仿真的（不是 simulate_candidate、"
                                 "run_design_cases 或它们接续出来的记录），不能列进结果页")
            if got.get("case_folder") and got["case_folder"] != case:
                raise ValueError(f"{where}：{readout} 读的是批量工况 {got['case_folder']} 的记录，case 要写 {got['case_folder']}")
            if got.get("case_folder") and not origin.get("report_file"):
                raise ValueError(f"{where}：{readout} 属于另一份指标表，请用本页指标表的工况记录")
            ind = indicators.get(iid)
            if ind is None:
                raise ValueError(f"{where}：指标表里没有 {iid}（这一版电路跑过的 run_design_cases 用的指标表里查不到）；"
                                 "先用 run_design_cases 把这份指标表跑一次，哪怕只跑一个工况")
            if iid not in all_cases.get(case, []):
                raise ValueError(f"{where}：工况 {case} 不在指标表里，或 {iid} 不在这个工况里。指标表的工况："
                                 + "；".join(f"{c}（{'、'.join(v)}）" for c, v in list(all_cases.items())[:12]))
            lower, upper = ind.get("limits") or [None, None]
            given = got.get("limits") or [None, None]
            def differs(a, b):
                return (a is None) != (b is None) or a is not None and abs(a - b) > 1e-9 * max(1.0, abs(a), abs(b))
            if differs(given[0], lower) or differs(given[1], upper):
                raise ValueError(f"{where}：{readout} 读数时给的限值 {given} 和指标 {iid} 的限值 {[lower, upper]} 不一样，"
                                 "按指标的 minimum / maximum 重读一次")
            quantity = ind.get("quantity")
            if quantity in elsewhere:
                raise ValueError(f"{where}：{iid} 不是一段波形上的读数，{elsewhere[quantity]}")
            allowed = reads.get(quantity)
            if allowed and got.get("statistic") not in allowed:
                raise ValueError(f"{where}：{iid} 要用 statistic={allowed[0]} 读，{readout} 用的是 {got.get('statistic')}")
            expected = design_spec.QUANTITIES[quantity].unit if quantity in design_spec.QUANTITIES else None
            if expected is not None and (got.get("unit") or "") != expected:
                raise ValueError(f"{where}：{iid} 的读数单位应是 {expected or '无单位'}，{readout} 读出的是 "
                                 f"{got.get('unit') or '无单位'}（恢复、保持、充电这类时间量 measure_waveform 读不了，"
                                 "用 run_design_cases 跑那个工况）")
            model = got.get("model")
            if origin is not None and got.get("case_folder"):
                model = (design_page._report_details(origin.get("report_file"))[0].get(case) or {}).get("model")
            elif model == "switching" and evidence.model_kind(Path(got["source"]))[0] == "mixed":
                model = "average"       # logged as a switching record by an older version: a PWM leg of it is averaged
            if got.get("statistic") == "peak_to_peak":
                raise ValueError(f"{where}：{readout} 是直流耦合的峰峰值，指标表里没有按它判的指标；输出纹波用 statistic=ripple_vpp 读")
            speedup, supplement = checks.match(got, iid, case)
            gaps = checks.transient_issues(iid, case, got)
            if speedup is not None and speedup != 1:
                supplement = "时间压缩的波形只作设计估算"
            elif model in (None, "unknown") or model == "average" and quantity in design_page.SWITCHING_ONLY:
                supplement = "仿真模型无法确认这项读数"
            elif not isinstance(got.get("value"), (int, float)):
                supplement = "这条记录没有得到读数"
            elif band := got.get("bandwidth_hz"):
                # one method per item: the table reads the record as it is, with a stated measuring bandwidth too
                # (docs/acceptance/README.md 2c vii drops the period average then, and adds no filter)
                supplement = (f"先过 {band:g} Hz 一阶低通再读的，和指标表的读法不同，两种数不能互相顶替。指标表这一项"
                              + (f"写了测量带宽 {checks.output_bandwidth_hz:g} Hz，按记录的瞬时值判，不加低通"
                                 if quantity == "output_voltage" and checks.output_bandwidth_hz else "不加低通"))
            unit = got.get("unit") or ""
            values, lacks = [got.get("value"), got.get("value_half_step")], None
            if got.get("statistic") == "ripple_vpp":
                # its design readings; the log of an older version kept the reading only, start-up and all
                early = design_margin.NO_RIPPLE_WAIT in str(got.get("note") or "")
                values = got.get("scope_readings", [None] if early else values)
                if "scope_readings" in got and None in values or values == [None]:
                    values, lacks = [], ("缺稳态纹波读数：取样窗前的稳态记录不够示波器交流耦合走 80 ms，"
                                         "按 measure_waveform 的 scope_settled.note 重读再登记")
            if got.get("not_judged"):
                values, lacks = [], got["not_judged"]
            margin = design_margin.grade(values, lower, upper, explicit=ind.get("margin"), quantity=quantity, unit=unit)
            label, target = labels.get(iid, (None, None))
            window = got.get("window") or []
            out.append({"indicator": iid, "case": case, "readout": readout, "source": got.get("source"),
                        "value_text": design_margin.show(margin["value"], unit) if "value" in margin else "—",
                        **({"lacks": lacks} if lacks else {}),
                        "status": "open" if gaps else got.get("status") or "open",
                        "class": margin["class"], "margin": margin.get("margin"),
                        "needed": margin.get("needed"), "label": label or "",
                        "target": target or design_flow._span((lower, upper)) + (f" {unit}" if unit else ""),
                        "quantity": quantity, "speedup": speedup, "under": under,
                        **({"supplement": supplement} if supplement else {}),
                        **({"case_gap": True} if gaps else {}),
                        **({"model": model} if model else {}), **({"figure": got["figure"]} if got.get("figure") else {}),
                        "method": (method := _reading_method(got)),
                        "basis": f"measure_waveform {got.get('statistic')}，{method}"
                                 + (f"，{window[0]:.9g}～{window[1]:.9g} s" if len(window) == 2 else ""),
                        "note": "，".join(filter(None, [got.get("note"), *gaps]))})
        return out

    def _list_mode_figure(self, figures, candidate_id, log):
        """The figure list with the mode figure of a converter in it, unless the list speaks of the modes itself.

        Returns (figures, a line for the owner when the modes of a switching circuit cannot be drawn)."""
        from .auto_modes import MODES_NAMED, figure_item
        if any(MODES_NAMED.search(str(item)) for item in figures):
            return figures, None
        runs = [e.get("candidate_id") for e in reversed(log.load()["events"]) if e["kind"] == "run"]
        known = [cid for cid in (candidate_id, *runs, self._review.get("candidate_id")) if cid in self._candidates]
        circuit = next((c for c in map(self._get, known) if c.kind == "circuit"), None)
        if circuit is None:
            return figures, None
        item, reason = figure_item(circuit.table, circuit.profile, circuit.base_dir)
        return ([*figures, item] if item else figures), (f"模态图没有列入：{reason}" if reason else None)

    def _efficiency_estimates(self, report, folder, indicators) -> tuple[list[dict], list[dict]]:
        """(taken, left): the newest complete efficiency_estimate of the circuit each efficiency row was run on, at its
        supply and load (bench_point), graded against the limits of the row; and for a row without one, why the newest
        estimate of this circuit was not taken.  An estimate of another circuit is not spoken of: one whose design values
        differ (design_flow.fingerprint).  That list leaves out what no page prints, a switch's delay and its timetable
        and what the controller drives with which dead time, so an estimate that agrees in it is compared in full
        (design_match), as the paper draft does: 60 degrees of phase shift are another operating point."""
        from . import bench_point, design_flow, design_margin, design_match, design_page
        from .paper_draft import ESTIMATE
        files = None
        out, left = [], []
        for row in report.get("results", []):
            if not design_margin.conduction_only(row):
                continue
            try:
                ran = json.loads((folder / str(row["case"]) / "circuit.json").read_text(encoding="utf-8"))
                design, point, unclear = design_flow.fingerprint(ran), None, None
                try:
                    point = bench_point.read(ran, bench_point.reading_window(row))
                except bench_point.Unclear as exc:
                    unclear = f"这个工况的供电和负载说不清（{exc}）"
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            why = None
            if files is None:
                files = sorted(self.output_dir.glob(f"run-*/{ESTIMATE}"), key=lambda f: -f.stat().st_mtime)
            for file in files:
                try:
                    made = json.loads(file.read_text(encoding="utf-8"))
                    table = json.loads((file.parent / "circuit.json").read_text(encoding="utf-8"))
                    window = float(made["window"]["start_s"]), float(made["window"]["end_s"])
                    there = design_flow.fingerprint(table)
                    value = float(made["efficiency"]) if made.get("complete") else None
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    continue
                if there.keys() != design.keys() or not all(design_page.same(there[k], design[k]) for k in design):
                    continue
                if not (problem := unclear or ("损耗项还不全" if value is None else None)):
                    try:
                        if other := bench_point.differs(point, bench_point.read(table, window)):
                            problem = f"工况不同：{other}（本工况在前）"
                        else:
                            problem = bench_point.readings_differ(row, made)
                    except bench_point.Unclear as exc:
                        problem = f"估算的供电和负载说不清（{exc}）"
                if not problem:
                    try:
                        if other := design_match.parts(ran, table) or design_match.loops(
                                ran, table, "ieee-single", folder / str(row["case"]), file.parent):
                            problem = f"设置不同：{design_match.said(other)}"
                    except design_match.Unreadable as exc:
                        problem = f"读不出控制器，不能确认两次仿真的控制器相同：{exc}"
                if problem:
                    why = why or f"{file.parent.name} 的效率估算没有采用：{problem}"
                    continue
                limits = (row.get("margin") or {}).get("limits") or [None, None]
                got = design_margin.grade([value], *limits, quantity="efficiency", unit=row.get("unit") or "",
                                          explicit=(indicators.get(row["indicator"]) or {}).get("margin"))
                out.append({"indicator": row["indicator"], "case": row["case"], "class": got["class"],
                            "margin": got.get("margin"), "needed": got.get("needed"),
                            "value_text": f"{100 * value:.4g}%（估算；批量读数 {row.get('value_text') or '—'} 只含导通损耗）",
                            "source": f"{file.parent.name}/{file.name}"})
                break
            else:
                if why:
                    left.append({"indicator": row["indicator"], "case": row["case"], "why": why})
        return out, left

    def _delegated(self, stage, action, owner_words, words) -> str | None:
        """The owner's own sentence that hands the nod on this page to the model (owner_reply.handed_over), None without
        one.  The log then says who nodded: until 2026-12-30 the only way was to write the owner's 同意本版 for them.
        Whether the owner really said it is not for the tool to know; what it says is."""
        from . import owner_reply
        words = (words or "").strip()
        if not words:
            return None
        if action != "approve":
            raise ValueError("delegated_by 只和 action=\"approve\" 一起用；要改就按用户说的改")
        if (owner_words or "").strip():
            raise ValueError("用户自己回复了就只填 owner_words；delegated_by 是用户没看这一页、让你代点时用的")
        if self.blind:
            raise ValueError("盲测里检查点由用户自己点头，不能代点")
        got = owner_reply.handed_over(words, stage)
        why = got.why
        if got.ok and got.once and any(e.get("kind") == "checkpoint" and e.get("delegated_by") == words[:200]
                                       for e in self.design_log.load()["events"]):
            why = "这句话已经用来代点过一页，它没有说到别的页"
        if why:
            raise ValueError(f"没有记录，这一页还在等用户回复。{why}。delegated_by 只填用户把这一页的点头交给你的原话，"
                             "如“这一页你代点”“后两页你代点”；用户没有这样说过就把这一页给用户看，等回复，不要替用户改写原话")
        return words[:200]

    def _checkpoint(self, stage, action, summary, owner_words, report, attachments, figures, problem, change_notes,
                    page_id, details=None, question=None, options=None, problems=None, change_results=None, tightest=None,
                    readings=None, approves=None, delegated_by=None):
        from . import design_flow, design_margin, design_page, other_tables, owner_reply, quick_screen
        if stage not in design_flow.STAGES:
            raise ValueError(f"stage 是 {list(design_flow.STAGES)} 之一")
        if action not in ("open", "approve", "revise", "status"):
            raise ValueError("action 是 open（把这一步交给用户看）、approve（用户同意）、revise（用户要求修改）或 status")
        if self.unattended and (action in ("approve", "revise") or owner_words or delegated_by):
            raise ValueError("无人模式用 open 记录阶段，人工回复由交互模式接收。")
        log = self.design_log
        if problem:
            data = log.load()
            data["problem"] = str(problem)[:200]
            log._save(data)
        if change_notes or change_results:
            if not all(isinstance(x, dict) for x in (change_notes, change_results) if x):
                raise ValueError("change_notes 写成 {修改序号: 原因}，change_results 写成 {修改序号: 改完读到什么}")
            log.note(change_notes, change_results)
        tally = log.tally()
        if action == "status":
            marks = log.changes()
            return {"stage": stage, "tally": tally, "text": design_flow.tally_text(tally),
                    "changes": [design_flow.record_of(n, e, closed=n < len(marks)) for n, e in enumerate(marks, 1)]}
        state = tally["checkpoints"]
        if stage in ("results", "figures") and tally.get("evidence", {}).get("status") == "stale":
            raise ValueError(tally["evidence"]["note"])
        if action in ("approve", "revise"):
            if state[stage] != "waiting_for_owner":
                raise ValueError(f"{design_flow.STAGE_TEXT[stage]} 现在没有等用户看的页面：先用 action=\"open\" 把它交给用户")
            words, delegated = owner_words or "", self._delegated(stage, action, owner_words, delegated_by)
            if not (words.strip() or delegated):
                raise ValueError("owner_words 填用户这次回复的原话。用户还没回复时不要调用：停下来等")
            page = tally["pages"][stage]
            if page_id != page["page_id"]:
                raise ValueError("page_id 必须是这次给用户看的页面编号。页面已换版时请重新展示")
            if delegated and page.get("options") and not page.get("approves"):
                raise ValueError("这一页的选项没有一个等于整版同意，要用户自己选，不能代点")
            reply = (owner_reply.Reply("approve") if delegated else
                     owner_reply.read(words, page.get("options"), page.get("approves"), stage=stage))
            if action == "approve" and reply.kind == "unclear":
                raise ValueError(f"没有记录，这一页还在等用户回复。{reply.why}。工具不替用户定。"
                                 "明说要改电路、指标或重新读数的，用 action=\"revise\" 记这句原话，改完重新开页；"
                                 "其余只把这一点问清楚，再用用户的新回复；用户说那句只是记一笔，"
                                 "就请他单独回复“同意本版”，那句话由你写进说明（读数和核对依据也可以写成"
                                 "“同意本版。备注：……”）。不要替用户改写原话")
            if action == "revise" and reply.kind == "approve" and not reply.note and (reply.option or words.strip() == "同意本版"):
                raise ValueError(f"没有记录。用户回复的“{words.strip()}”就是整版同意，没有要改的内容：用 action=\"approve\"")
            asked = action                                          # what the model took the reply for
            if reply.kind != "approve":
                action = "revise"
            owner_note = reply.note if action == "approve" else None
            if action == "approve" and page.get("execution_sha256"):
                snapshot = self._path(page["execution_inputs"]).read_text(encoding="utf-8")
                if _digest(snapshot) != page["execution_inputs_sha256"]:
                    raise ValueError("方案核对所用的输入快照已变化，请重新评审")
                inputs = json.loads(snapshot)
                source = inputs["source"]
                cid = page["candidate_id"]
                if cid not in self._candidates:
                    if "table" in inputs:
                        cid = self._store(inputs["table"], inputs["profile"], self._path(inputs["base_dir"]),
                                          self._path(source) if source else None, inputs["source_revision"])["candidate_id"]
                    elif source:
                        cid = self.read_document(source, inputs["profile"])["candidate_id"]
                if self._get(cid).revision != inputs["revision"]:
                    raise ValueError("电路已换版，请重新评审并展示方案页")
                checked = self._execution_check(cid, inputs["spec"], inputs["spec_path"], "")
                if _digest(_json(checked["cases"])) != page["execution_sha256"]:
                    raise ValueError("开关网表或实际工况已变化，请重新评审并展示方案页")
            # a partial results page the owner approves as it stands opens the figures list (owner's nod, 2026-12-02:
            # a partial page that could never be approved stopped the whole chain one step before the figures)
            log.add("checkpoint", stage=stage, action=action, page_id=page_id, owner_words=words,
                    **({"delegated_by": delegated} if delegated else {}),
                    **({"owner_note": owner_note} if owner_note else {}),
                    **({"owner_option": reply.option} if reply.option else {}))
            tally = log.tally()
            after = {"plan": "按定稿的方案仿真：先用快速筛查（run_design_cases 的 screen=true）跑最紧的几个工况，都有余量了再跑整张表；"
                             "每项读数留够余量（design_margin），不够就改参数再筛，然后开检查点 2",
                     "results": "列出要出的图（主电路、控制框图、关键波形，开关变换器还有模态图），开检查点 3"
                                + ("；这是用户按部分结果点的头，图单页会注明没跑的工况" if page.get("partial") else ""),
                     "figures": "按清单出图并交付"}[stage]
            note = after if action == "approve" else "按用户说的改，改完重新开这个检查点"
            if asked == "approve" and action == "revise":
                note = f"没有按同意记：{reply.why}。" + note
            elif delegated:
                note = f"记成你受用户委托代点，不是用户点头，后面的页面和日志都这样写。{after}"
            elif owner_note:
                note = (f"用户同意时还写了“{owner_note[:200]}”，已记进日志，做图、写说明时照它办；它不是改电路或指标的要求，"
                        f"看着像要求就先问用户。{after}")
            return {"stage": stage, "status": tally["checkpoints"][stage], "tally": tally,
                    **({"owner_option": reply.option} if reply.option else {}),
                    "text": design_flow.tally_text(tally), "next_step": self._after_reply(stage, action, page, note)}
        # ---- open
        if not (summary or "").strip():
            raise ValueError("summary 写给用户看的结论，两三句：这一步定了什么、哪一项没过、卡在哪里。过程和细节写进 details")
        design_page.check_note(stage, summary, details)
        problems = design_page.check_problems(problems)
        if problems and stage != "results":
            raise ValueError("problems 只用在检查点 2：批量工况表之外的复跑里读到的不合格项")
        if readings and stage != "results":
            raise ValueError("readings 只用在检查点 2：把批量工况表之外读到的数（measure_waveform 的 readout_id）列进结果页")
        for item in problems:
            if item.get("figure"):
                quick_screen.refuse(self._path(item["figure"]), "结果页的配图")
                item["figure"] = str(self._path(item["figure"]))
        before = design_flow.STAGES[:design_flow.STAGES.index(stage)]
        missing = [design_flow.STAGE_TEXT[s] for s in before if state[s] != "approved"]
        if missing and not self.unattended:
            raise ValueError("前面的检查点用户还没点头：" + "、".join(missing))
        review_rows = answers = loaded = covered = None
        outside = []
        binding = {}
        partial = False
        if stage == "plan":
            review_rows = self._review.get("rows")
            answers = {}
            for event in log.load()["events"]:
                if event["kind"] == "review" and event.get("candidate_id") == self._review.get("candidate_id"):
                    answers.update(event.get("answers", {}))
            if review_rows is None:
                raise ValueError("方案定稿前先过设计评审清单：调用 design_review(candidate_id, path=指标表)")
            left = design_flow.need_answers(review_rows, answers)
            if left:
                raise ValueError("设计评审清单还有没答的项：" + "、".join(left) + "。用 design_review(answers=...) 逐项回答")
            binding["candidate_id"] = self._review["candidate_id"]
            tightest = design_page.check_tightest(tightest)
            candidate = self._get(binding["candidate_id"])
            execution = self._execution_check(binding["candidate_id"], self._review["spec"], self._review["path"],
                                              "\n".join([summary, details or "", *answers.values(), *(tightest or [])]))
            if execution["cases"]:
                binding["execution_sha256"] = _digest(_json(execution["cases"]))
                inputs = {"spec": self._review["spec"], "spec_path": self._review["path"], "revision": candidate.revision,
                          "source": str(candidate.source_path) if candidate.source_path else None, "profile": candidate.profile}
                if not candidate.source_path or candidate.source_revision != candidate.revision:
                    # Unsaved and branched candidates must still be reviewable after a broker restart.
                    inputs.update(table=candidate.table, base_dir=str(candidate.base_dir), source_revision=candidate.source_revision)
            doubts = design_page.concerns(review_rows, self._review.get("findings"))
            question, options = design_page.check_question(
                question, options, required="评审或工具对这版方案有疑问" if doubts and not self.unattended else None)
        if stage == "results":
            every = [e for e in log.load()["events"] if e["kind"] == "run"]
            current = max((i for i, e in enumerate(every) if e.get("changed")), default=0)
            runs = [e for e in every[current:] if e.get("report_file")]
            full = [e for e in runs if not e.get("partial")]
            latest = full or runs
            source = self._path(report) if report else (self._path(latest[-1]["report_file"]) if latest else None)
            if source is None:
                if any(e.get("report_file") for e in every[:current]):
                    raise ValueError("上次报告之后设计又改过参数：先用当前设计重跑问题工况，即可提交部分结果")
                raise ValueError("还没有批量工况的结果：先 run_design_cases，或用 report 指明它的 report.json")
            if source.is_dir():
                source = source / "report.json"
            quick_screen.refuse(source, "结果页")
            contents = source.read_bytes()
            # a report of an older version is judged as the current one would (the file stays as it was)
            loaded = design_margin.upgrade_report(json.loads(contents))
            if "design_margin" not in loaded:
                raise ValueError("这份 report.json 没有余量表：用现在的版本重跑 run_design_cases")
            mine = next((e for e in reversed(runs) if Path(e["report_file"]) == source), None)
            if mine is None:
                raise ValueError("请使用当前设计在本工作区运行生成的报告。旧版或另存的报告无法对应当前设计")
            same_full = [e for e in full if e.get("spec_sha256") == mine.get("spec_sha256")]
            if not mine.get("partial") and same_full and mine is not same_full[-1]:
                raise ValueError("当前设计已有更新的全工况报告，请展示新报告")
            data = log.load()
            # what this page will not show: the readings of every other table run here (a small table run after the
            # main one made a page that said "没有不合格" for all of it; rehearsal, 2026-12-31)
            others = other_tables.find(design_margin.upgrade_events(data["events"]), mine)
            data["events"] = design_page.report_events(data["events"], mine)
            outside = self._outside_readings(readings, data, mine)
            # the cases run on the circuit as it stands: every batch of it under this spec, and the cases whose
            # every indicator has a listed reading from outside the batch table, not only the bound report
            covered = design_page.coverage(data["events"], outside)
            unrun = covered["unrun"] if covered is not None else loaded.get("source_review", {}).get("unrun_cases")
            partial = bool(mine.get("partial") if unrun is None else unrun) or bool(loaded["design_margin"].get("unmapped"))
            binding = {"candidate_id": mine.get("candidate_id"), "report_file": str(source),
                       "report_sha256": hashlib.sha256(contents).hexdigest(), "partial": partial,
                       **({"unrun_cases": list(unrun)} if unrun else {}),
                       **({"unmapped": list(loaded["design_margin"]["unmapped"])} if loaded["design_margin"].get("unmapped") else {}),
                       **({"readings": [r["readout"] for r in outside]} if outside else {}),
                       **({"other_tables": other_tables.brief(others)} if others else {})}
            marks = log.changes()
            silent = [str(n) for n, e in enumerate(marks, 1) if not e.get("reason")]
            if silent:
                raise ValueError("第 " + "、".join(silent) + " 次修改没有写原因。每次修改都要说明针对哪一项、预期改善多少："
                                 "用 change_notes={\"" + silent[0] + "\": 原因, ...} 补上再开检查点 2")
            blind = [str(n) for n, e in enumerate(marks, 1) if design_page.needs_result(e)]
            if blind:
                raise ValueError("第 " + "、".join(blind) + " 次改了电路，记录里却没有它起了什么作用（改完只跑了单次仿真，没有成套工况读数）。"
                                 "用 change_results={\"" + blind[0] + "\": \"针对的那一项改前读多少、改后读多少\", ...} 各写一句再开检查点 2")
            # what the owner has to decide is read from the page's own table: a reading the judging tool left
            # undecided but that keeps its margin is handed in with its value and waveform (owner 2026-11-30),
            # it is not a question (design_page.delivered)
            loaded["efficiency_estimates"], loaded["efficiency_estimates_left"] = self._efficiency_estimates(
                loaded, source.parent, mine.get("indicators") or {})
            table = design_page.results_table(design_margin.upgrade_events(data["events"]), loaded, problems,
                                              design_flow.rows_of(loaded, base=source.parent), outside)
            stale = design_page.not_rerun(data["events"])
            open_items = bool(problems or partial or stale or design_page.still_open(table))
            unsettled = [t for t in others if other_tables.unsettled(t)]
            question, options = design_page.check_question(
                question, options, required=None if self.unattended else
                "这一页有不合格、未判定、余量不够、没读到数、没跑完或改电路后没重跑的项" if open_items else
                f"还有 {len(unsettled)} 张指标表没放进这一页，里面有不合格、没有结论或没跑的项（"
                + "、".join(Path(t["report_file"]).parent.name for t in unsettled[:3]) + "）" if unsettled else None)
        elif stage == "figures":
            question, options = design_page.check_question(question, options, required=None)
        approves = owner_reply.mark(options, approves, required=not self.unattended)
        if stage == "figures" and not figures:
            raise ValueError("figures 列出准备出的每一张图（画什么、给谁看、数据从哪次仿真来）")
        basis_note = None
        if stage == "figures" and state["results"] in ("recorded", "approved", "waiting_for_owner"):
            results_page = tally["pages"]["results"]
            binding["results_page_id"] = results_page["page_id"]
            binding["candidate_id"] = results_page.get("candidate_id")
            if results_page.get("partial"):
                binding["results_partial"] = True
                left, unmapped = results_page.get("unrun_cases") or [], results_page.get("unmapped") or []
                said = []
                if left:
                    said.append(f"还有 {len(left)} 个工况没跑（{'、'.join(left[:design_page.LIST_MAX])}"
                                + ("等" if len(left) > design_page.LIST_MAX else "") + "）")
                if unmapped:
                    said.append(f"原题条款 {'、'.join(unmapped[:design_page.LIST_MAX])} 还没对应到指标")
                basis_note = ("这份图单依据的是部分结果页" + ("（无人模式记录）" if self.unattended else
                                                      "，由模型按你的委托代点，按现有结果出图" if results_page.get("delegated_by") else
                                                      "，你已点头按现有结果出图")
                              + "：" + ("；".join(said) or "有工况没跑") + "，图里没有这些的波形。")
        figures_note = None
        if stage == "figures":
            figures, figures_note = self._list_mode_figure(figures, binding.get("candidate_id"), log)
        for item in [*(attachments or [])]:
            self._path(item)
        status = "recorded" if self.unattended else "waiting_for_owner"
        tally["checkpoints"][stage] = status
        folder = self._path(self.output_dir / "checkpoints")
        folder.mkdir(parents=True, exist_ok=True)
        events = data["events"] if stage == "results" else log.load()["events"]
        count = sum(e["kind"] == "checkpoint" and e["action"] == "open" for e in events) + 1
        target = folder / f"{count:02d}-{stage}.md"
        appendix = target.with_name(f"{target.stem}-appendix.md")
        page_id = f"{target.stem}-{uuid4().hex[:12]}"
        identifiers = []
        if binding.get("candidate_id"):
            identifiers.append(f"设计编号 `{binding['candidate_id']}`")
        if stage == "results":
            identifiers.append(f"报告 `{source.relative_to(self.root).as_posix()}`，SHA-256 `{binding['report_sha256']}`")
        if stage == "figures":
            if binding.get("results_page_id"):
                label = ("依据部分结果页" if self.unattended else "依据已确认的部分结果页") if binding.get("results_partial") \
                    else "依据结果页" if self.unattended else "依据已确认的结果页"
                identifiers.append(f"{label} `{binding['results_page_id']}`")
            else:
                identifiers.append("图单单独记录，未关联当前设计的结果页。")
        identifiers.append(f"页面编号 `{page_id}`")
        text, more = design_flow.pack(
            stage, summary=summary, tally=tally, review_rows=review_rows, answers=answers,
            reviewer=self._review.get("reviewer", ""), report=loaded, attachments=attachments, figures=figures,
            changes=log.changes(), partial=partial, details=details, question=question, options=options,
            problems=problems, events=events, report_dir=source.parent if stage == "results" else None,
            tightest=tightest if stage == "plan" else None, findings=self._review.get("findings") if stage == "plan" else None,
            page_dir=folder, root=self.root, appendix_name=appendix.name, identifiers=identifiers, unattended=self.unattended,
            outside=outside if stage == "results" else None, cases=covered if stage == "results" else None,
            basis_note=basis_note, approves=approves, figures_note=figures_note,
            others=others if stage == "results" else None)
        if stage == "plan" and execution["cases"]:
            from . import plan_verification
            snapshot = target.with_name(target.stem + "-inputs.json")
            payload = _json(inputs)
            snapshot.write_text(payload, encoding="utf-8")
            binding.update(execution_inputs=str(snapshot), execution_inputs_sha256=_digest(payload))
            text += f"\n\n已从 {len(execution['cases'])} 个工况的开关网表核对方案，实际时序与取样区间见附录。"
            more += plan_verification.appendix(execution)
        target.write_text(text + "\n", encoding="utf-8")
        appendix.write_text(more + "\n", encoding="utf-8")
        if stage == "plan":
            binding["reviewed"] = self._review.get("findings") is not None
        log.add("checkpoint", stage=stage, action="open", file=str(target), appendix=str(appendix), page_id=page_id,
                **({"question": question, "options": options, "approves": approves} if question else {}),
                **({"unattended": True} if self.unattended else {}), **({"tightest": tightest} if stage == "plan" else {}),
                **binding)
        shown = [str(Path(folder, unquote(m)).resolve()) for m in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", text)]
        if stage == "results":
            shown = list(dict.fromkeys([*shown, *(str(Path(t["figure"]).resolve())
                                                  for t in table if design_page.delivered(t))]))
        if not self.unattended:
            note = ("把 show_owner 原样给用户看，连同 figures_to_show 里的图；附录文件不要贴给用户，用户要核对时再给。"
                    "然后停下来等用户回复，不要继续往下做。"
                    "带回本页 page_id 和用户原话。" + owner_reply.how_to_record(options, approves))
        elif stage == "plan":
            note = "自行运行仿真，先筛最紧的工况再跑整张表；遇到不收敛时查看日志、定位问题、修改候选并重新运行。"
        elif stage == "results" and (open_items or unsettled):
            note = "自行排查未完成的工况、重新测量并记录结果。交付时列明仍缺的证据。"
            if unsettled:
                note += "没放进这一页的指标表也有没了结的项（other_tables）：这版电路跑的用 report 逐份开页，或并成一张指标表重跑；旧电路跑的说明还算不算数，或重跑。"
        else:
            note = "按实际读数导出图纸并交付工程和报告。"
        from .auto_modes import FIGURE_ITEM
        if stage == "figures" and str(figures[-1]).startswith(FIGURE_ITEM):
            note += "图单末尾的模态图是开关变换器的默认项，由工具列入：用 identify_modes 出图；不出就在 figures 里写明“不出模态图：原因”。"
        return {"stage": stage, "status": status, "file": str(target), "appendix_file": str(appendix),
                "show_owner": text, "figures_to_show": shown, "page_id": page_id, **binding,
                "tally": log.tally(), "next_step": self._after_plan(binding, tightest, note)
                if self.unattended and stage == "plan" else {"note": note}}

    def _after_reply(self, stage: str, action: str, page: dict, note: str) -> dict:
        """What comes after the owner's reply: an approved plan starts with the screening of its tightest items."""
        return (self._after_plan(page, page.get("tightest") or [], note) if stage == "plan" and action == "approve"
                else {"note": note})

    def _after_plan(self, page: dict, tightest: list[str], note: str) -> dict:
        try:
            if page.get("execution_inputs"):
                inputs = json.loads(self._path(page["execution_inputs"]).read_text(encoding="utf-8"))
            else:
                inputs = {"spec": self._review["spec"], "spec_path": self._review["path"]}
                if self._review["candidate_id"] != page["candidate_id"]:
                    raise KeyError(page["candidate_id"])
            first = self._first_screen(page["candidate_id"], inputs["spec"], inputs.get("spec_path"), tightest)
        except (KeyError, TypeError, ValueError, OSError):
            first = None                # the page is already recorded: a missing suggestion never undoes that
        return {**first, "note": f"{first['note']}。{note}"} if first else {"note": note}

    def check_design_spec(self, spec: dict | None = None, path: str | None = None, requirements: dict | None = None) -> dict:
        """Check a spec given inline or as a .spec.json file in the workspace; report cases and routes."""
        from . import design_spec
        if (spec is None) == (path is None):
            raise ValueError("Pass either spec or path.")
        source = None
        if path is not None:
            source = self._path(path)
            if not source.name.lower().endswith(".spec.json"):
                raise ValueError("Choose a .spec.json file.")
            spec = design_spec.load(source)
        result = design_spec.report(design_spec.with_requirements(spec, requirements))
        if source is not None:
            result["path"] = str(source)
        if result["ok"] and not result["confirmed"]:
            result["notice"] = ("无人模式：自行按原题核对输入、输出、工况和各项指标，保留 confirmed=false 并继续。"
                                if self.unattended else "confirmed 为 false：请把输入、输出、工况和各项指标列给用户核对，"
                                "用户确认后再改为 true。")
        return result

    @run_budget.workspace_operation
    def run_design_cases(self, candidate_id: str, spec: dict | None = None, path: str | None = None,
                         cases: list[str] | None = None, bench: dict | None = None, requirements: dict | None = None,
                         step_tolerance: float | None = None, background: bool = False,
                         change_note: str | None = None, two_stage: bool = True, reuse: bool = True,
                         windows_at: dict | None = None, averaged_max_step: dict | None = None,
                         preview: bool = False, debug_events: bool = False, trial: bool = True,
                         screen: bool = False, fine_step: float | None = None) -> dict:
        """Run every case of a spec on a circuit candidate with ngspice and judge each indicator.

        ``screen``: quick screening of the named ``cases`` instead (quick_screen.py): no batch half-step recheck, short
        windows solved again at ``fine_step``, and only 超线 / 余量够 / 待验证 for an answer.

        ``two_stage``: a long switching case runs as an averaged whole and short switching windows
        (two_stage.py); False keeps every case in one piece.  ``reuse`` (the default): a run a batch of this
        workspace made of the same netlist, ngspice release and plan is read again, not run, and one another
        batch is making right now is waited for (run_records.py); every reading is still judged anew.  False
        makes every run again.  ``preview``: no case runs; the answer says which cases a batch would read again
        and which it would run, with the reason and the time it takes, half-step rerun and switching windows
        included (spec_run.plan_runs, run_cost.wait).  For the time it starts ngspice on the first steps of a
        circuit this workspace has not timed yet (run_cost.Trials: a minute at most for the whole preview, kept
        for the next one); ``trial`` False starts no solver.
        ``windows_at``: {case id: [instants s]} where a two-stage case also puts a switching window
        (close_out gives them: where an averaged run came closest to a limit, away from every event).
        ``averaged_max_step``: {case id: seconds}, the largest step of a two-stage case's averaged stage in place
        of two_stage.AVERAGE_MAX_STEP (close_out gives the step the design's own averaged runs took)."""
        from . import checkpoint_reading, design_flow, design_spec, spec_run
        if (spec is None) == (path is None):
            raise ValueError("Pass either spec or path.")
        if path is not None:
            source = self._path(path)
            if not source.name.lower().endswith(".spec.json"):
                raise ValueError("Choose a .spec.json file.")
            spec = design_spec.load(source)
        candidate = self._get(candidate_id)
        if candidate.kind != "circuit":
            raise ValueError("批量工况需要电路候选")
        report = self.validate_candidate(candidate_id)
        if not report["ok"]:
            raise ValueError("校验未通过，请先修正候选")
        # Resolve once, before the queue decides whether another job is identical. The worker must
        # also run this snapshot if the controller file changes while the job is waiting.
        table = candidate.table
        control = (table.get("closed_loop") or {}).get("control")
        if isinstance(control, str):
            from .closed_loop import _table
            table = deepcopy(table)
            table["closed_loop"]["control"] = _table(control, candidate.base_dir)
        layout, full = Layout.from_dict(table), design_spec.with_requirements(spec, requirements)
        if windows_at is not None and not (isinstance(windows_at, dict) and all(
                isinstance(k, str) and isinstance(v, list) and all(type(t) in (int, float) and math.isfinite(t)
                                                                  and t >= 0 for t in v)
                for k, v in windows_at.items())):
            raise ValueError("windows_at 写成 {工况编号: [时刻（秒）, ...]}")
        if averaged_max_step is not None and not (isinstance(averaged_max_step, dict) and all(
                isinstance(k, str) and type(v) in (int, float) and math.isfinite(v) and 0 < v < 1
                for k, v in averaged_max_step.items())):
            raise ValueError("averaged_max_step 写成 {工况编号: 平均段最大步长（秒）}")

        from . import run_records

        def short() -> list[dict]:
            from . import run_check
            return run_check.short_records(layout, full, bench, cases, profile=candidate.profile,
                                           base_dir=candidate.base_dir, two_stage=two_stage,
                                           averaged_max_step=averaged_max_step)

        def records():
            # every batch of this workspace, the one being made included: a case whose run another case of the
            # same batch already made reads that record too
            return run_records.Records(root=self._path(self.output_dir)) if reuse else None

        if fine_step is not None and not screen:
            raise ValueError("fine_step 是快速筛查的细步长，和 screen=true 一起写；整批复核的步长由电路的 transient 决定")
        if screen:
            return self._screen_cases(candidate, candidate_id, layout, full, table, cases, bench, fine_step, windows_at,
                                      refused={"debug_events": debug_events, "step_tolerance": step_tolerance is not None,
                                               "averaged_max_step": averaged_max_step is not None,
                                               "two_stage=false": not two_stage},
                                      preview=preview, trial=trial, background=background, change_note=change_note)

        if debug_events:
            from . import event_debug
            if not isinstance(cases, list) or len(cases) != 1 or not isinstance(cases[0], str):
                raise ValueError("事件调试只选一个工况，写 cases=[工况编号]")
            if any(x is not None for x in (windows_at, averaged_max_step, step_tolerance)) or not two_stage:
                raise ValueError("事件调试单独排程，不与两阶段或步长覆盖选项一起使用")

            def diagnose(should_stop=None):
                result = event_debug.run(layout, full, cases[0], base_dir=candidate.base_dir,
                                         profile=candidate.profile, bench=bench, should_stop=should_stop,
                                         preview=preview)
                return {**result, "candidate_id": candidate_id}

            if preview or not background:
                return diagnose()
            spec_run.preflight_cases(layout, full, bench, cases)
            args = dict(candidate_id=candidate_id, spec=full, bench=bench, cases=cases, debug_events=True)
            return self._started("run_design_cases", args, diagnose,
                                 same={**args, "table": table, "profile": candidate.profile,
                                       "base_dir": str(candidate.base_dir)})
        if preview:
            plan = spec_run.plan_runs(layout, full, records(), base_dir=candidate.base_dir,
                                      profile=candidate.profile, bench=bench, only=cases, two_stage=two_stage,
                                      windows_at=windows_at, averaged_max_step=averaged_max_step, trial=trial)
            return _with_short_records(_preview_answer(plan, candidate_id, reuse), short())

        asked = self.design_log.ask()                 # now, not when its turn in the queue comes
        gaps = short()

        def work(should_stop=None) -> dict:
            out = self._path(self.output_dir / ("cases-" + uuid4().hex))
            result = spec_run.run(layout, full, out, base_dir=candidate.base_dir,
                                  profile=candidate.profile, bench=bench, only=cases, step_check=step_tolerance,
                                  progress_dir=self._path(self.output_dir / ".progress"), should_stop=should_stop,
                                  two_stage=two_stage, reuse=records(), windows_at=windows_at,
                                  averaged_max_step=averaged_max_step,
                                  # one structured line per case, kept for the whole workspace (sim_records.py)
                                  record={"store": out.parent / "sim-records"})
            _say_runs(result)
            result["candidate_id"] = candidate_id
            result["output_dir"] = str(out)
            _with_short_records(result, gaps, [r for r in result["results"] if r["status"] == "open"])
            from .sim_setup import unsized
            if left := unsized(candidate.table):
                result["unsized"] = left
            stored = checkpoint_reading.save(out, layout, full, bench)
            record = self.design_log.run("run_design_cases", candidate.table, reason=change_note, report=result,
                                         bound_candidate=candidate, resolved=table,
                                         candidate_id=candidate_id, report_file=str(out / "report.json"),
                                         partial=bool(cases), margins=result["design_margin"]["counts"],
                                         input_sha256=stored, asked=asked,
                                         **design_flow.spec_record(full, [row["id"] for row in result["cases"] if row.get("ok")],
                                                                   [row["id"] for row in result["cases"]]))
            if record:
                result["design_change"] = record
            refused = [row for row in result["cases"] if row.get("budget")]
            if refused:
                result["budget_refused"] = {
                    "cases": [row["id"] for row in refused],
                    "why": refused[0]["budget"]["refused"],
                    "sample_points": [p for row in refused for p in row["budget"].get("sample_points", [])],
                    "note": "这些工况按硬盘或时长预算没有开跑，相应各行未判定；按 why 里的换法改跑法，不要来回改步长重试"}
            return _point_cases_to_evidence_plan(result, unattended=self.unattended)

        if background:
            # the job's key: two calls differing only in their windows or averaged step are different jobs
            arguments = {"candidate_id": candidate_id, "spec": full, "cases": cases,
                         "bench": bench, "step_tolerance": step_tolerance,
                         "two_stage": two_stage, "reuse": reuse,
                         **({"windows_at": windows_at} if windows_at else {}),
                         **({"averaged_max_step": averaged_max_step} if averaged_max_step else {})}
            # the same circuit handed in as another candidate is the same job: what runs is the table, not its id
            same = {**arguments, "candidate_id": None, "profile": candidate.profile,
                    "base_dir": str(candidate.base_dir) if candidate.base_dir else None,
                    "table": hashlib.sha256(json.dumps(table, sort_keys=True, ensure_ascii=False,
                                                       default=str).encode()).hexdigest()}
            self.design_log.target = candidate
            spec_run.preflight_cases(layout, full, bench, cases)
            return _with_short_records(self._started("run_design_cases", arguments, work, same=same), gaps)
        self.design_log.target = candidate
        result = work()
        late = [row["id"] for row in result["cases"] if row.get("timed_out")]
        if late:
            result["next_step"] = {
                "tool": "run_design_cases", "arguments": {"cases": late, "background": True},
                "note": f"工况 {'、'.join(late)} 在等待时间内没算完。{BACKGROUND_HINT}。"
                        "其余参数照这次的写，只重跑这几个工况即可"}
        return result

    def _screen_cases(self, candidate, candidate_id, layout, spec, table, cases, bench, fine_step, windows_at, *,
                      refused, preview, trial, background, change_note) -> dict:
        """run_design_cases(screen=true): see quick_screen.py.  Kept in the design log beside the runs, not as one."""
        from . import quick_screen, spec_run
        if given := [name for name, set_ in refused.items() if set_]:
            raise ValueError(f"快速筛查不和 {'、'.join(given)} 一起用：它只有原步长一遍和细步长短窗")
        if not cases:
            from . import design_spec
            if issues := design_spec.check(spec):
                raise ValueError("指标表有问题：" + "；".join(issues))
            first = quick_screen.suggest(table, spec, self._tightest())
            raise ValueError(f"快速筛查只跑点名的工况，写 cases。{first['text']}")
        fine_step = quick_screen.check_fine(fine_step)
        common = dict(fine_step=fine_step, windows_at=windows_at, base_dir=candidate.base_dir, profile=candidate.profile,
                      bench=bench)

        def short() -> list[dict]:
            from . import run_check
            return run_check.short_records(layout, spec, bench, cases, profile=candidate.profile, base_dir=candidate.base_dir)

        if preview:
            return _with_short_records({**quick_screen.preview(layout, spec, cases, trial=trial, **common),
                                        "candidate_id": candidate_id}, short())

        def work(should_stop=None) -> dict:
            out = self._path(self.output_dir / (quick_screen.PREFIX + uuid4().hex))
            result = quick_screen.run(layout, spec, out, cases, should_stop=should_stop, **common)
            result.update(candidate_id=candidate_id, output_dir=str(out))
            if change := self.design_log.screen(candidate.table, result["readings"], reason=change_note, candidate_id=candidate_id,
                                                cases=cases, fine_step=fine_step, file=str(out / "screen.json")):
                result["design_change"] = change
            return _with_short_records(result, gaps, [r for r in result["readings"] if r["state"] == quick_screen.OPEN])

        gaps = short()
        if not background:
            return work()
        spec_run.preflight_cases(layout, spec, bench, cases)
        arguments = {"candidate_id": candidate_id, "spec": spec, "cases": cases, "bench": bench, "screen": True,
                     "fine_step": fine_step, **({"windows_at": windows_at} if windows_at else {})}
        return _with_short_records(self._started("run_design_cases", arguments, work, same={
            **arguments, "candidate_id": None, "profile": candidate.profile,
            "base_dir": str(candidate.base_dir) if candidate.base_dir else None, "table": _digest(_json(table))}), gaps)

    def _tightest(self) -> list[str]:
        """The margins the latest plan page calls tightest."""
        events = self.design_log.load()["events"]
        return next((e["tightest"] for e in reversed(events) if e["kind"] == "checkpoint" and e.get("tightest")), [])

    def _first_screen(self, candidate_id: str, spec: dict, path: str | None, tightest: list[str]) -> dict | None:
        """The screening call an approved plan starts with; None when the spec has nothing to screen."""
        from . import design_spec, quick_screen
        if not isinstance(spec, dict) or design_spec.check(spec):
            return None
        first = quick_screen.suggest(self._get(candidate_id).table, spec, tightest)
        given = {"path": path} if path else {"spec": spec}
        return {"tool": "run_design_cases", "arguments": {"candidate_id": candidate_id, **given, **first["arguments"]},
                "note": f"{first['text']}。只报超线、余量够、待验证；超线就先改参数再筛，都有余量了再交整张表（不带 screen）"}

    def size_components(self, spec: dict | None = None, path: str | None = None,
                        topology: str | list[str] | None = None, params: dict | None = None,
                        candidate_id: str | None = None, stage: int | None = None,
                        roles: dict | None = None, write: bool = False, quick: bool = False,
                        initial: bool = False) -> dict:
        """First-draft L, C and fs with formulas; with write=true a new candidate holds them."""
        from . import design_spec, sizing
        if initial:
            from . import initial_design
            if quick or write or stage is not None or roles is not None:
                raise ValueError("initial 只读候选，不能同时传 quick、write、stage 或 roles")
            full = self._spec(spec, path)
            if not candidate_id or not full:
                raise ValueError("工程初设需要 candidate_id 和指标表 spec 或 path")
            candidate = self._get(candidate_id)
            if candidate.kind != "circuit":
                raise ValueError("工程初设需要电路候选")
            if candidate.source_path:
                current = _digest(_json(json.loads(candidate.source_path.read_text(encoding="utf-8-sig"))))
                if current not in (candidate.source_revision, candidate.revision):
                    raise ValueError("电路文件已改动，请重新读取后生成初设")
            if not self.validate_candidate(candidate_id)["ok"]:
                raise ValueError("校验未通过，请先修正候选")
            target = self._path(self.output_dir / ("initial-" + uuid4().hex))
            return initial_design.preview(self, candidate_id, candidate, full, topology, params or {}, target)
        if spec is not None and path is not None:
            raise ValueError("Pass spec or path, not both.")
        if path is not None:
            source = self._path(path)
            if not source.name.lower().endswith(".spec.json"):
                raise ValueError("Choose a .spec.json file.")
            spec = design_spec.load(source)
        layout = None
        if candidate_id is not None:
            candidate = self._get(candidate_id)
            if candidate.kind != "circuit":
                raise ValueError("参数计算需要电路候选")
            # The stages are read from the netlist: one that the drawing contradicts describes no circuit.
            # Layout remarks (spacing, crossings, text) do not stop a calculation.
            wrong = [i for i in self.validate_candidate(candidate_id).get("issues", [])
                     if i.get("level", "error") == "error" and str(i.get("code", "")).startswith(_ELECTRICAL_CODES)]
            if wrong:
                listed = "；".join(f"{i['code']}：{str(i.get('message', '')).splitlines()[0][:160]}" for i in wrong[:4])
                raise ValueError(f"图与网表不一致，没有计算。先修正接线或网表再算：{listed}")
            from .circuit_topology import with_control
            # Quick: the controller file read in, so the fingerprint matches the engineering draft's.
            # write=true keeps the link as it is in the new candidate.
            layout = Layout.from_dict(with_control(candidate.table, candidate.base_dir) if quick
                                      else candidate.table)
        if quick and (write or roles is not None or stage is not None):
            raise ValueError("quick 仅生成理论估算页，不能同时写入参数或指定写入级和器件")
        plan = sizing.design(spec, topology, params, layout, quick=quick)
        if quick:
            from . import quick_sizing
            target = self._path(self.output_dir / ("sizing-" + uuid4().hex))
            result = quick_sizing.preview(plan, spec, params or {}, target)
            # Which candidate was read is reported, not hashed: the circuit fingerprint is in the revision.
            return {**result, "candidate_id": candidate_id} if candidate_id else result
        plan["text"] = sizing.format_text(plan)
        if write:
            if layout is None:
                raise ValueError("write=true 需要 candidate_id")
            if stage is None and len(plan["stages"]) > 1:
                raise ValueError(f"有 {len(plan['stages'])} 级，请用 stage 指明写入哪一级（1 起）")
            index = (stage or 1) - 1
            if not 0 <= index < len(plan["stages"]):
                raise ValueError("stage 超出范围")
            # The write stays inside the stage that was calculated (plan["circuit"] says which it is).
            updated, changes = sizing.apply(layout, plan["stages"][index], roles, plan.get("circuit"), index)
            plan["changes"] = changes
            if changes:
                result = self.create_candidate(updated.to_dict(), base_candidate_id=candidate_id)
                plan["candidate_id"] = result["candidate_id"]
        return plan

    def generate_firmware(self, control_path: str, map_path: str, target: str = "stm32g474") -> dict:
        from uuid import uuid4
        from .control.firmware import generate
        return generate(self._path(control_path), self._path(map_path),
                        self._path(self.output_dir / f"firmware-{uuid4().hex}"), target, resolve=self._path)

    def tune_controller(self, spec: dict | None = None, path: str | None = None, topology: str | None = None,
                        params: dict | None = None, structure: str = "dual", pm: float = 60.0,
                        fc_inner: float | None = None, fc_outer: float | None = None, filter_i: float = 0.0,
                        filter_v: float = 0.0, stage: int | None = None, candidate_id: str | None = None,
                        blocks: dict | None = None, new_control: bool = False) -> dict:
        """PI gains per topology; optionally write them into a control candidate or make a new diagram."""
        from . import control_design, design_spec
        if spec is not None and path is not None:
            raise ValueError("Pass spec or path, not both.")
        if path is not None:
            source = self._path(path)
            if not source.name.lower().endswith(".spec.json"):
                raise ValueError("Choose a .spec.json file.")
            spec = design_spec.load(source)
        result = control_design.tune(spec, topology, params, structure=structure, pm=pm, fc_inner=fc_inner,
                                     fc_outer=fc_outer, filter_i=filter_i, filter_v=filter_v, stage=stage)
        if candidate_id is not None:
            candidate = self._get(candidate_id)
            if candidate.kind != "control":
                raise ValueError("写入增益需要控制框图候选")
            if not blocks:
                raise ValueError("blocks 指明哪个 PI 方块对应哪个环，如 {\"inner\": \"gi\", \"outer\": \"gv\"}")
            table, changes = control_design.apply_gains(candidate.table, result, blocks)
            result["changes"] = changes
            result["candidate_id"] = self.create_candidate(table, base_candidate_id=candidate_id)["candidate_id"]
        if new_control:
            if "operating_point" not in result:
                raise ValueError("新建控制框图只适用于直流变换（buck、boost、buck_boost）")
            op = result["operating_point"]
            table = control_design.control_table(result, vin=op["vin"], vo=op["vout"], power=op["power"], l=op["l"],
                                                 c=op["c"], fs=op["fs"], tau_i=filter_i, tau_v=filter_v)
            result["control_candidate_id"] = self.create_candidate(table)["candidate_id"]
        result["text"] = control_design.format_text(result, result.get("changes"))
        return json.loads(control_design.dumps(result))

    def bench_test_steps(self, spec: dict | None = None, path: str | None = None,
                         candidate_id: str | None = None, reports: list | None = None,
                         bench: dict | None = None) -> dict:
        """Bench-test steps for a prototype, from the spec and (optionally) the circuit and earlier reports."""
        from . import bench_steps, design_spec
        if (spec is None) == (path is None):
            raise ValueError("Pass either spec or path.")
        if path is not None:
            source = self._path(path)
            if not source.name.lower().endswith(".spec.json"):
                raise ValueError("Choose a .spec.json file.")
            spec = design_spec.load(source)
        layout = None
        if candidate_id is not None:
            candidate = self._get(candidate_id)
            if candidate.kind != "circuit":
                raise ValueError("测试步骤需要电路候选")
            layout = Layout.from_dict(candidate.table)
        found = bench_steps.load_reports([self._path(p) for p in reports or []])
        plan = bench_steps.build(spec, layout=layout, bench=bench, reports=found)
        out = self._path(self.output_dir)
        files = bench_steps.export(plan, out)
        return {"plan": plan, "files": files, "candidate_id": candidate_id}

    def save_design_spec(self, spec: dict, filename: str, overwrite: bool = False) -> dict:
        """Save a checked spec as a .spec.json file inside the workspace."""
        from . import design_spec
        report = design_spec.report(spec)
        if not report["ok"]:
            raise ValueError("Fix the spec first: " + "; ".join(report["issues"]))
        target = self._path(filename)
        if not target.name.lower().endswith(".spec.json") or target.name.startswith("."):
            raise ValueError("filename must end in .spec.json.")
        if not target.parent.is_dir():
            raise ValueError("The folder for this filename does not exist in the workspace.")
        payload = (json.dumps(spec, ensure_ascii=False, indent=1, allow_nan=False) + "\n").encode("utf-8")
        receipt = {"path": str(target), "sha256": hashlib.sha256(payload).hexdigest(),
                   "confirmed": report["confirmed"], "cases": len(report["cases"])}
        existing = target.read_bytes() if target.exists() else None
        if existing == payload:
            return receipt
        if self.unattended and report["confirmed"]:
            raise ValueError("无人模式保存新指标或修改指标时须用 confirmed=false。已有人工确认的文件可直接读取。")
        if existing is not None and not overwrite:
            if self.unattended:
                raise ValueError("That file already holds a different spec. Choose a new filename to keep both versions.")
            raise ValueError("That file already holds a different spec. Ask the user, then pass overwrite=true "
                             "or choose a new filename.")
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".spec-", delete=False) as stream:
            temporary = Path(stream.name)
        try:
            temporary.write_bytes(payload)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return receipt


def _averaged_blind(source: Path, statistic: str, bandwidth_hz=None) -> str | None:
    """Why a reading of an averaged record is no verdict: only a switching model shows it (README 第五节 2g)."""
    from . import evidence, waveform_readout
    what = {"thd": "THD", "power_factor": "功率因数", "ripple_vpp": "纹波", "peak_to_peak": "峰峰值"}.get(statistic)
    if what is None and bandwidth_hz is not None and statistic in waveform_readout.POINT_STATISTICS:
        what = "按测量带宽读的瞬时峰值"
    if what is None:
        return None
    try:
        kind, averaged = evidence.model_kind(source)
    except Exception:          # a record of another tool: its model is not known
        return None
    if kind not in ("average", "mixed"):
        return None
    which = "是平均模型" if kind == "average" else f"里 {'、'.join(averaged)} 还是平均模型"
    return (f"{what}只认开关模型，这份记录{which}，不能判定：把控制器桥臂改成 model: switching，"
            "从这份记录存的状态接着跑一段（close_out 会列出现成的调用），在那份记录上再读一次")


def _point_to_evidence_plan(result: dict, source: Path, reading: dict) -> dict:
    """Say what else a formal verdict of this reading needs, and hand over the plan_evidence call that finds it.

    measure_waveform checks the reading and its half-step recheck (rule 4.2b) only.  The frozen rules also
    want three steady windows for a steady item (4.1b) and, on a record of an averaged model, the delta
    from the switching model (4.3a).  The fifth trial run read every item with measure_waveform and never
    called plan_evidence: nothing it returned named that tool.  The status is not changed here."""
    from . import evidence
    try:
        kind, averaged = evidence.model_kind(source)
    except Exception:          # a record of another tool, or a damaged context file: nothing about evidence
        return _design_first(result)
    if kind == "unknown" or result.get("status") == "fail" and kind != "average":
        return _design_first(result)          # a switching-record fail stands without more evidence
    of_average = kind in ("average", "mixed")
    record = "这是平均模型的记录" if kind == "average" else f"这份记录里 {'、'.join(averaged)} 还是平均模型"
    if reading.get("bandwidth_hz") or result.get("statistic") == "peak_to_peak":
        # plan_evidence has no rule for these two: the reading and its half-step recheck are all there is
        if of_average:
            result.setdefault("notes", []).append(
                f"{record}，看不到开关纹波和尖峰：按测量带宽读的峰值和峰峰值要用开关模型的记录再读一次")
        return _design_first(result)
    item = {"id": "<验收项编号，如 基本1b>", "kind": "steady 或 event", "reading": reading}
    still = ["稳态项（有效值、均值、THD、功率因数、调整率等读点）：读数窗前三个窗口判稳（四.1b），题目要求的等待被缩短时还有 E（四.1c）"]
    if of_average:
        still.insert(0, f"{record}：还要与同一设计开关级在同一状态下的偏差 δ（四.3a），δ 加在不利一侧后才是正式读数")
    text = ("严格复核（用户要求，或这一项改了设计仍调不出余量）时才需要：measure_waveform 只给读数和步长减半复核，正式判定还要："
            + "；".join(f"{n}、{t}" for n, t in enumerate(still, 1))
            + "。把这项写进 plan_evidence 的 items（kind 填 steady 或 event，reading 就是这次的参数），"
              "它逐块列出缺什么、补跑要多久；加 background=true 一次补齐，用 job_status 取结果。"
              "几项共用的复核或开关级对照段只跑一次，所以最好把整张验收表的项一起传。")
    result["formal_evidence"] = {"model": kind, **({"averaged_legs": averaged} if averaged else {}),
                                 "still_needed": still, "note": text,
                                 "call": {"tool": "plan_evidence", "arguments": {"items": [item]}}}
    if of_average:
        if result.get("status") == "pass":
            result.setdefault("notes", []).append(
                "平均模型读数在界内，按冻结规则 四.3a 这还不是严格复核意义上的“合格”：缺与开关级的偏差 δ，见 formal_evidence")
        elif result.get("status") == "fail":
            result.setdefault("notes", []).append(
                "平均模型读数越界，按冻结规则 四.3a 要开关级在同一状态下也越界才算“不合格”，见 formal_evidence")
        if result.get("statistic") in POINTWISE:
            result.setdefault("notes", []).append(
                "平均模型看不到开关纹波、合闸尖峰和启动冲击：逐点、峰值类的项至少在最差时刻附近用开关模型再读一次")
    return _design_first(result)


POINTWISE = ("min", "max", "abs_peak", "samples", "ripple_vpp")


def _design_first(result: dict) -> dict:
    """Design before proof (owner 2026-11-30): a reading short of its margin is sent back to the design,
    not on to more evidence; a reading with margin is enough for the results checkpoint."""
    margin = result.get("margin") or {}
    if margin.get("class") in ("thin", "over"):
        result.setdefault("notes", []).append("先设计后作证：" + margin["text"])
        result["next_step"] = {"action": "change_design",
                               "note": "改一个设计参数（给定值、限幅、元件值）后重新仿真再读；余量够之前不要补步长复核、"
                                       "判稳或模型对照。哪个旋钮见 run_design_cases 的 design_margin.knobs 或 design_review"}
    elif margin.get("class") == "wide" and result.get("status") in ("pass", "open"):
        result.setdefault("notes", []).append(
            "余量够：这项读数加波形图即可交检查点 checkpoint(stage=\"results\")（批量表之外的读数用 readings 列进结果页）；"
            "判定程序记未判定也不用补器件手册最不利参数或精确证据，plan_evidence 的严格证据只在用户要求时补")
    return result


def _minutes(seconds: float) -> str:
    return f"{seconds:.0f} 秒" if seconds < 90 else f"{seconds / 60:.1f} 分钟"


def _say_runs(report: dict) -> None:
    """One sentence on a batch's runs (spec_run.runs_summary): how many it read again and what that saved, how many
    it ran and, for the cases themselves, why no record served."""
    runs = report.get("runs") or {}
    if not runs.get("list"):
        return
    said = []
    if runs.get("reused"):
        text = f"读已有记录 {runs['reused']} 段"
        if runs.get("waited"):
            text += f"（其中 {runs['waited']} 段另一个任务正在跑，等它跑完后直接读）"
        if runs.get("saved_s"):
            text += f"，省掉求解约 {_minutes(runs['saved_s'])}"
        said.append(text)
    if runs.get("ran"):
        text = f"新跑 {runs['ran']} 段"
        if runs.get("ran_s"):
            text += f"，求解用时 {_minutes(runs['ran_s'])}"
        said.append(text)
    cases = {row.get("id") for row in report.get("cases", [])}
    reasons: dict[str, list[str]] = {}
    for run in runs["list"]:
        if run["record"] == "ran" and run.get("why") and run["what"] in cases:
            reasons.setdefault(run["why"], []).append(run["what"])
    text = f"本批 {len(runs['list'])} 段仿真：" + "；".join(said) + "。"
    if reasons:
        text += "新跑的原因：" + "；".join(f"{'、'.join(which)}：{why}" for why, which in reasons.items()) + "。"
    if runs.get("reused"):
        text += "读回的记录都按现在的判定规则重新判读。"
    runs["text"] = text


def _with_short_records(answer: dict, gaps: list[dict], undecided=None) -> dict:
    """Say in ``answer`` which recovery times the batch's records are too short for (run_check.recovery_gaps).

    ``undecided``: the rows the finished batch left open; a case that recovered early was read all the same, and says
    nothing about another case of the same indicator."""
    if undecided is not None:
        left = {(r["case"], r["indicator"]) for r in undecided}
        gaps = [g for g in gaps if (g["case"], g["indicator"]) in left]
    if gaps:
        from . import run_check
        answer["short_records"] = {"text": run_check.short_note(gaps), "rows": gaps}
    return answer


def _preview_answer(plan: dict, candidate_id: str, reuse: bool) -> dict:
    """What run_design_cases(preview=true) answers (spec_run.plan_runs)."""
    run, again, waiting = plan["run"], plan["reuse"], plan["waiting"]
    known = [r for r in plan["cases"] if r["run"] == "run"]
    plan.update(preview=True, candidate_id=candidate_id)
    said = [f"共 {len(plan['cases'])} 个工况"]
    twins = [r for r in plan["cases"] if r.get("same_as")]
    if len(again) > len(twins):
        said.append(f"{len(again) - len(twins)} 个预计复用，执行时再核验波形"
                    + (f"（当初求解约 {_minutes(plan['saved_s'])}）" if plan.get("saved_s") else ""))
    if twins:
        said.append(f"{len(twins)} 个和本批另一个工况是同一段仿真、只跑一次（"
                    + "、".join(f"{r['id']} 同 {r['same_as']}" for r in twins) + "）")
    if waiting:
        said.append(f"{len(waiting)} 个另一个任务正在跑，提交后等它跑完直接读")
    if run:
        said.append(f"{len(run)} 个要跑（{'、'.join(run)}）")
    from . import run_cost
    wait = run_cost.waits_text(known)
    trials = plan.get("trials")
    plan["text"] = ("，".join(said) + "。" + (wait + "。" if wait else "")
                    + (f"这是预览，没有运行工况，也没有记进设计记录；为估时间试跑了 {trials['ran']} 份网表的开头一段，"
                       f"用了 {trials['seconds']:g} 秒。" if trials else "这是预览，没有运行任何仿真，也没有记进设计记录。"))
    if wait:
        plan["estimate_min"] = round(sum(r["estimate_min"] for r in known if r.get("estimate_min") is not None), 1)
        if any(r.get("estimate_at_least") for r in known):
            plan["estimate_at_least"] = True
    plan["note"] = ("要跑的工况各有 why（和同一工况最近一份记录相比哪里不同）；看不出是否受影响的工况一律算要跑。"
                    "半步长复算和开关短窗跟着各自的整段记录走：整段读回的，它们在原批次里有就一并读回；整段要跑的，它们也重跑。"
                    + ("" if reuse else "这次写了 reuse=false：所有工况都会重跑。"))
    if run or waiting or again:
        plan["next_step"] = {
            "tool": "run_design_cases",
            "arguments": {"candidate_id": candidate_id, "preview": False},
            "note": "其余参数照这次的写。改过设计、最紧的几项还没筛过的，先用 screen=true 只跑那几个工况，都有余量了再交整张表。"
                    "整张表一起提交时，不用跑的工况只读记录重新判读（几秒到几十秒），报告是这版电路的完整结果；"
                    "只交一部分（cases）时，没提交的工况在结果页上记为这版未跑"}
    return plan


def _point_cases_to_evidence_plan(report: dict, *, unattended: bool = False) -> dict:
    """Name plan_evidence next to the undecided rows of a run_design_cases report (see _point_to_evidence_plan)."""
    from . import bench_items, undecided
    open_n = bench_items.counts(report)["open"]  # bench items (待实测) are not undecided
    if not open_n:
        return report
    causes = undecided.counts(undecided.open_rows(report.get("results", [])))
    trimmed = {row["file"]: row for row in report.get("trimmed_records", [])}
    records = {row["id"]: row["waveforms"] for row in report.get("cases", [])
               if row.get("waveforms") and row["waveforms"] not in trimmed}
    averaged = sorted(row["id"] for row in report.get("cases", []) if row.get("model") == "average")
    report["formal_evidence"] = {
        "tool": "plan_evidence", "records": records,
        "undecided_causes": {undecided.LABEL[k]: n for k, n in causes.items()},
        "note": (f"有 {open_n} 项未判定（{undecided.counts_text(causes)}）。"
                 "原题条款没对应到指标的，先把那条要求写进指标表；仿真没跑完、测试条件不对的先处理（换跑法、改测试条件），它们和精度复核是不同的事。再看 design_margin：余量不够或超限的项先改设计；"
                 + "余量够而判定程序仍记未判定的项（缺器件手册最不利参数、步长复核、判稳、精确窗口这类原因），按先设计后作证"
                   "交读数和波形即可：结果页把它们算作“余量够”，不再列进“还没有结论”，也不用为它们问用户；"
                   "不要为它们去补最不利参数或精确证据。"
                 + "用户要求严格复核，或某项改了设计仍调不出余量时，再把它交给 plan_evidence："
                 "每项一条，reading 写该工况记录（records 里的 CSV）上的 measure_waveform 参数，kind 填 steady 或 event。"
                 "它会列出每项缺的步长减半复核、三窗判稳"
                 + ("、平均模型与开关级的偏差 δ（这些工况用的是平均模型：" + "、".join(averaged) + "）" if averaged else "")
                 + "，给出补跑调用和预计时间；加 background=true 一次补齐。效率项不在其内，用 choose_parts 和 efficiency_estimate。")}
    if trimmed:
        report["formal_evidence"]["note"] += " 大记录的保留窗和概貌见 trimmed_records。需要全分辨率复核时，只补跑相应短窗。"
    if bench_items.counts(report)["bench"]:
        report["formal_evidence"]["note"] += (" 标“待实测”的行（实测项）不算未判定，也不交 plan_evidence：只交估算和余量，"
                                              "估算越限或余量不够就改设计。")
    return report
