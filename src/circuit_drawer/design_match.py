"""Whether a simulated circuit is the design on the page (是不是同一个设计).

An overview or a paper puts curves and readings of earlier runs beside the present project.  They
belong there only while the project still is what was simulated, so one comparison serves both:

* the parts and their values;
* the controller as the simulator reads it (``closed_loop.load_circuit``): set-points, which reading
  feeds which input, gains, limits and structure, which switches each output drives with what dead
  time, and the protections.

What a run may change is left out: the values of the bench's supply, load and fixtures, the levels
of its input switch, the inputs and sources ``bench.commands`` sets for a case, start values, the
operator's presses, and how the run was solved (an averaged or a switching leg).  Numbers are
compared as numbers, so ``50n`` is ``5e-8``; a drawing that was only tidied or recoloured is the
same design.  A side that cannot be read is said to be so, never taken for equal, and a controller in a
file of its own counts for a run only as the copy its folder keeps (``own_controller``).  The wiring
itself is compared by ``connection_baseline``.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any

RELATIVE = 1e-9             # two spellings of one number, not two values
SWITCH_TIMETABLE = {"state", "delay", "rise", "fall", "transition"}     # what a case writes to the bench's input switch
SOLVING = {"model", "samples_per_cycle"}                               # of an output: how the leg is computed
UNPRINTED = {"sense_labels", "note"}
CONTROL_READ = "control_read"       # of a waveform's settings: the control file read at export, not proven to be the run's
# How a control table looks: of the whole table, and of one block or line.  Places are no look: a line
# may start at a point of another one.
LOOK = {"regions", "texts", "callouts", "annotations", "figure", "name", "title", "profile", "note"}
ITEM_LOOK = {"fill", "color", "border", "border_width", "corner_radius", "shadow", "font_pt", "label_offset", "note"}


@dataclass(frozen=True)
class Difference:
    where: str              # the field, as the project writes it
    ours: Any               # None: not there
    theirs: Any

    def text(self) -> str:
        def said(value):
            return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        if self.theirs is None:
            return f"{self.where} 现在是 {said(self.ours)}，那次仿真没有这一项"
        if self.ours is None:
            return f"现在的工程没有 {self.where}，那次仿真是 {said(self.theirs)}"
        return f"{self.where} 现在是 {said(self.ours)}，那次仿真是 {said(self.theirs)}"


def said(differences: list[Difference]) -> str:
    more = f"（共 {len(differences)} 处）" if len(differences) > 1 else ""
    return differences[0].text() + more


def plain(value):
    """A value with every number in it as a number, whatever way it was written."""
    from .spice import number
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    try:
        return number(value, "value")
    except (ValueError, TypeError):
        return value.strip() if isinstance(value, str) else value


def same(a, b) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(map(same, a, b))
    if isinstance(a, (int, float, complex)) and isinstance(b, (int, float, complex)) and not isinstance(a, bool) \
            and not isinstance(b, bool):
        return a == b or abs(a - b) <= RELATIVE * max(abs(a), abs(b))
    return a == b


# ---- the parts ----------------------------------------------------------------------------------
def _bench(raw: dict) -> dict:
    return raw.get("bench") if isinstance(raw.get("bench"), dict) else {}


def _commands(raw: dict, key: str) -> set[str]:
    commands = _bench(raw).get("commands")
    return {c[key] for c in (commands if isinstance(commands, dict) else {}).values()
            if isinstance(c, dict) and isinstance(c.get(key), str)}


def conditions(raw: dict) -> set[str]:
    """The parts whose values belong to the test, not to the design (``bench``, spec_run)."""
    bench, out = _bench(raw), _commands(raw, "source")
    for end in ("fixtures", "input", "load"):
        given = bench.get(end)
        out |= {e for e in (given if isinstance(given, list) else [given]) if isinstance(e, str)}
    return out


def parts(ours: dict, theirs: dict) -> list[Difference]:
    """Values of the design's own parts that are not those of the run."""
    a, b = ((t.get("simulation") or {}).get("components") or {} for t in (ours, theirs))
    skip = conditions(ours) | conditions(theirs)
    switches = {_bench(t).get("input_switch") for t in (ours, theirs)}
    out = []
    for part in sorted(a.keys() | b.keys()):
        if part in skip:
            continue
        x, y = (t.get(part) if isinstance(t.get(part), dict) else {} for t in (a, b))
        for key in sorted(x.keys() | y.keys()):
            if key == "initial" or part in switches and key in SWITCH_TIMETABLE:
                continue
            if not same(plain(x.get(key)), plain(y.get(key))):
                out.append(Difference(f"simulation.components.{part}.{key}", x.get(key), y.get(key)))
    return out


# ---- the controller -------------------------------------------------------------------------------
class Unreadable(ValueError):
    pass


def _reading(raw: dict, name: str):
    """What a probe measures, for its name alone may stay while it moves to another part."""
    sign, name = ("-", name[1:]) if name.startswith("-") else ("", name)
    for probe in (raw.get("simulation") or {}).get("probes") or []:
        if isinstance(probe, dict) and probe.get("name") == name:
            return sign + json.dumps({k: v for k, v in sorted(probe.items()) if k not in ("name", "label", "unit", "note")},
                                     ensure_ascii=False)
    return sign + name


def controller(raw: dict, profile: str, folder: Path) -> dict[str, tuple]:
    """{field: (value to compare, value to show)} of the closed loop as the simulator reads it; {} without one."""
    section = raw.get("closed_loop")
    if not isinstance(section, dict):
        return {}
    from .closed_loop import load_circuit
    from .style_presets import sheet
    sim = raw.get("simulation") or {}
    try:
        view, _ = sheet(raw, profile)
        loop = load_circuit(section, folder, sim.get("components") or {}, view.elements, sim.get("probes") or [])
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Unreadable(str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__) from None
    out: dict[str, tuple] = {}

    def add(where, value, shown=None):
        out[where] = (value, value if shown is None else shown)
    given = section.get("inputs") or {}
    commanded = _commands(raw, "input")
    for name, cfg in loop.inputs.items():
        here = f"closed_loop.inputs.{name}"
        for key, value in {"filter": 0.0, "ramp": 0.0, "ramp_from": "start", **cfg}.items():
            if key == "probe":
                add(f"{here}.probe", _reading(raw, value), f"{value}（{_reading(raw, value)}）")
            elif key == "value" and ("values" in cfg or name in commanded):
                continue            # the selected position, the level a case commands
            else:
                add(f"{here}.{key}", value, given[name].get(key, value))
    for name, cfg in loop.outputs.items():
        here = f"closed_loop.outputs.{name}"
        for key, value in {"modulation": "pwm", **cfg}.items():
            if key in SOLVING | UNPRINTED | {"complement"}:
                continue
            if key == "switches":
                legs = [value, cfg["complement"]]
                if cfg.get("modulation", "pwm") == "pwm" and len(value) == len(cfg["complement"]):
                    legs = [list(leg) for leg in zip(*sorted(zip(*legs)))]          # which pair comes first says nothing
                elif not cfg["complement"]:
                    legs = [sorted(value), []] if cfg.get("modulation", "pwm") == "pwm" else legs
                add(f"{here}.switches", legs, " / ".join(", ".join(leg) for leg in legs if leg))
            elif key == "sense":
                add(f"{here}.sense", [_reading(raw, s) for s in ([value] if isinstance(value, str) else value)], value)
            else:
                add(f"{here}.{key}", value, (section["outputs"].get(name) or {}).get(key, value))
    for name, enable in loop.enables.items():
        add(f"closed_loop.outputs.{name} 的使能", enable)
    if loop.protection:
        for i, item in enumerate(loop.protection["items"], 1):
            here = "closed_loop.protection" + ("" if loop.protection["single"] else f".{item['name'] or i}")
            for key in ("mode", "combine", "trip", "filter", "blanking"):
                add(f"{here}.{key}", item.get(key))
            add(f"{here}.sense", sorted(_reading(raw, s) for s in item["sense"]), item["sense"])
            add(f"{here}.outputs", sorted(item["outputs"]))
            add(f"{here}.reset.auto_retry_delay", item.get("retry"))
            add(f"{here}.reset.press", bool(item.get("press")), "有复位按钮" if item.get("press") else "没有")      # when, is the test's
        for key in ("restart", "restart_inputs"):
            add(f"closed_loop.protection.{key}", loop.protection.get(key))
    if loop.selector:
        add("closed_loop.selector", "有")
    from .closed_loop import _table
    table = _table(section["control"], folder)
    forms = (table.get("loop") or {}).get("tf") or {}
    for step in loop.plan.steps:
        here = f"closed_loop.control 的方块 {step.id}"
        inputs = list(zip(step.srcs, step.signs)) if step.signs else step.srcs
        if step.kind in ("sum", "mul"):
            inputs = sorted(inputs)
        kind = "transfer" if step.kind in ("pi", "sos") else step.kind
        add(f"{here}（接线）", [kind, inputs, step.delay], f"{kind}：{'、'.join(map(str, step.srcs))}")
        limits = [step.lo, step.hi]
        if limits != [None, None]:
            add(f"{here}（限幅）", limits)
        if step.id in loop.tf:
            z = loop.tf[step.id]
            roots = [sorted(r, key=lambda c: (c.real, c.imag)) for r in (z.zeros, z.poles)]
            add(f"closed_loop.control.loop.tf.{step.id}", [z.k, *roots], forms.get(step.id))
        elif step.kind == "gain":
            add(f"closed_loop.control.loop.tf.{step.id}", step.data["k"], forms.get(step.id))
        elif step.kind == "fn":
            data = step.data
            add(f"closed_loop.control.functions.{step.id}", [data["fn"], data["names"], data.get("params"), repr(data.get("c"))],
                (table.get("functions") or {}).get(step.id))
    if loop.digital:
        add("closed_loop.control.digital", [repr(loop.digital), loop.plan.fs, loop.plan.arith, loop.plan.q], table.get("digital"))
    return out


def _bare(raw: dict, folder: Path) -> tuple:
    """The closed loop and the readings as they are written, without the colours of the diagram."""
    from .closed_loop import _table
    section = {k: v for k, v in raw["closed_loop"].items() if k != "note"}
    if section.get("control"):
        try:
            table = {k: v for k, v in _table(section["control"], folder).items() if k not in LOOK}
        except ValueError as exc:
            raise Unreadable(str(exc)) from None
        for key in ("blocks", "links"):
            table[key] = [{k: v for k, v in item.items() if k not in ITEM_LOOK} if isinstance(item, dict) else item
                          for item in table.get(key) or []]
        section["control"] = table
    probes = [p for p in (raw.get("simulation") or {}).get("probes") or [] if isinstance(p, dict)]
    return plain(section), {p.get("name"): _reading(raw, str(p.get("name"))) for p in probes}


def _written(ours: dict, theirs: dict) -> list[Difference]:
    """Differences between the bindings and protections as they are written."""
    def leaves(value, where, out):
        if isinstance(value, dict):
            for k, v in value.items():
                if k not in UNPRINTED | SOLVING | {"press"}:
                    leaves(v, f"{where}.{k}", out)
        elif isinstance(value, list) and any(isinstance(v, dict) for v in value):
            for i, v in enumerate(value):
                leaves(v, f"{where}.{i}", out)
        else:
            out[where] = value
        return out
    a, b = ({k: v for key in ("inputs", "outputs", "protection")
             for k, v in leaves(t["closed_loop"].get(key), f"closed_loop.{key}", {}).items()} for t in (ours, theirs))
    return [Difference(k, a.get(k), b.get(k)) for k in dict.fromkeys([*a, *b]) if not same(plain(a.get(k)), plain(b.get(k)))]


def kept(file: Path, folder: Path) -> bool:
    """Whether ``file`` lies in ``folder``, wherever its path or a link on it leads."""
    return Path(file).resolve().is_relative_to(Path(folder).resolve())


def own_controller(ours: dict, theirs: dict, folder: Path, their_folder: Path) -> None:
    """Raises Unreadable unless the controller of the run is the one it ran with, not a file that may have changed since.

    It stands in the run's own table, or in a file the run's own folder keeps.  A path that leads out of there (an
    absolute one, one with ``..``, a link) shows what the file holds today, and so does a table that
    ``waveform_publish`` completed from such a file without a signature to prove it (``CONTROL_READ``)."""
    way_out = "把控制图直接放进工程（closed_loop.control 写表本身）再仿真，以后就能核对"
    wave = theirs.get("waveform")
    if isinstance(wave, dict) and wave.get(CONTROL_READ):
        raise Unreadable(f"这幅波形导出时，控制图是从单独的文件 {wave[CONTROL_READ]} 现读的，"
                         f"没有运行记录能证明它就是仿真时的那一份。{way_out}")
    saved = theirs["closed_loop"].get("control")
    if not isinstance(saved, str):
        return
    file, name = their_folder / saved, Path(saved).name
    if not file.is_file():
        raise Unreadable(f"那次仿真的控制图是单独的文件 {name}，结果目录里没有留下它。{way_out}")
    mine, own = ours["closed_loop"].get("control"), their_folder.resolve()
    live = isinstance(mine, str) and (folder / mine).is_file() and (folder / mine).samefile(file)
    # the folder the project itself is in is no run's folder
    if live or not kept(file, own) or folder.resolve().is_relative_to(own):
        raise Unreadable(f"那次仿真的控制图是单独的文件 {name}，不在它自己的结果目录里，仿真以后可能改过。{way_out}")


def loops(ours: dict, theirs: dict, profile: str, folder: Path, their_folder: Path, *, known: dict | None = None) -> list[Difference]:
    """Where the controllers differ.  ``known`` is ``controller(ours)`` when the caller has it.  Raises Unreadable."""
    has = [isinstance(t.get("closed_loop"), dict) for t in (ours, theirs)]
    if not any(has):
        return []
    if not all(has):
        return [Difference("闭环控制（closed_loop）", *("有" if h else None for h in has))]
    try:
        own_controller(ours, theirs, Path(folder), Path(their_folder))
        if _bare(ours, folder) == _bare(theirs, their_folder):
            return []           # as written, so also for a diagram the simulator cannot read
        a = known if known is not None else controller(ours, profile, folder)
        b = controller(theirs, profile, their_folder)
    except Unreadable:
        # what stands in the table itself still tells the reader more than "cannot be read"
        if found := _written(ours, theirs):
            return found
        raise
    commanded = {f"closed_loop.inputs.{name}.value" for t in (ours, theirs) for name in _commands(t, "input")}
    # what a missing entry means to the simulator is in both lists already, so one that is not there is a difference
    return [Difference(key, a.get(key, (None, None))[1], b.get(key, (None, None))[1])
            for key in dict.fromkeys([*a, *b])
            if key not in commanded and not same(a.get(key, (None,))[0], b.get(key, (None,))[0])]


def control_changes(ours: dict, theirs: dict, profile: str, folder: Path, their_folder: Path) -> list[Difference]:
    """Where the control tables differ; the bindings, set-points and protections are not looked at.  Raises Unreadable."""
    if not all((t.get("closed_loop") or {}).get("control") for t in (ours, theirs)):
        return []
    own_controller(ours, theirs, folder, their_folder)
    if _bare(ours, folder)[0]["control"] == _bare(theirs, their_folder)[0]["control"]:
        return []
    a, b = controller(ours, profile, folder), controller(theirs, profile, their_folder)
    return [Difference(key, a.get(key, (None, None))[1], b.get(key, (None, None))[1])
            for key in dict.fromkeys([*a, *b])
            if key.startswith("closed_loop.control") and not same(a.get(key, (None,))[0], b.get(key, (None,))[0])]
