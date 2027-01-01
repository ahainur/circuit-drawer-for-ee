"""What an overview figure says besides its panels, read from the project (总览图的内容清单).

An overview puts the main circuit, its controller and the simulated waveforms on one sheet.
The short texts between them (supply, load, part values, the signals that run between circuit
and controller, the operating point of each waveform) are never typed in: they are read from
the table when the figure is drawn, so a changed parameter changes the figure, and every text
names the field it came from.  What the project does not state is left out and listed with
the reason; nothing is guessed from a name or a position.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import re

from .layout import MOSFETS, SWITCHES, Layout

# Modulations that keep the switching frequency written with the switch.
FIXED_FREQUENCY = {"pwm", "peak_current", "sps", "phase_shift"}
SMALL_CAPACITOR = 5e-8       # below this a capacitor is a snubber or a junction, not worth a card
MAX_NAMES = 3                # more names than this in one text are counted instead of listed
MANY_SIGNALS = 8             # as many lines between circuit and controller are hard to match up across two figures
STORAGE_F = .1               # a capacitor from here on is an energy store, a port of its own


@dataclass
class Fact:
    """One small card: an icon and one or two lines, with the fields they were read from."""
    id: str
    icon: str
    lines: tuple[str, ...]
    source: tuple[str, ...]


@dataclass
class Signal:
    """One arrow between circuit and controller. ``x`` is where the circuit has it, in layout units."""
    up: bool                  # True: a drive signal to the circuit; False: a measurement
    names: tuple[str, ...]
    x: float
    source: tuple[str, ...]
    phase: int | None = None
    probe: str | None = None  # the measuring channel of a measurement


@dataclass
class Content:
    lang: str
    supply: Fact | None = None
    load: Fact | None = None
    facts: list[Fact] = field(default_factory=list)
    guards: list[Fact] = field(default_factory=list)        # what each protection does
    guarded: bool = False                                   # the diagram itself shows the protections
    signals: list[Signal] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)       # {"what", "why"}

    def listing(self) -> list[dict]:
        """Every text of the figure beside the field it was read from."""
        rows = [{"id": f.id, "text": " ".join(f.lines), "from": list(f.source)}
                for f in (self.supply, self.load, *self.facts, *self.guards) if f is not None]
        rows += [{"id": "signal", "text": ", ".join(s.names), "to": "circuit" if s.up else "controller",
                  "from": list(s.source)} for s in self.signals]
        return rows


# ---- numbers and names -------------------------------------------------------------
def quantity(value: float, unit: str) -> str:
    """1e-05 H -> ``10 $\\mu$H``; four digits at most, capacitors from 1 nF up to 9999 uF in nF / uF."""
    if value == 0:
        return f"0 {unit}"
    size = abs(value)
    if unit == "F" and 1e-6 <= size < 1e-2:
        power = -6
    else:
        power = max(-12, min(9, 3 * math.floor(math.log10(size) / 3 + 1e-9)))
        if unit in ("V", "A") and -1 <= math.log10(size) < 4:
            power = 0
    prefix = {-12: "p", -9: "n", -6: r"$\mu$", -3: "m", 0: "", 3: "k", 6: "M", 9: "G"}[power]
    return f"{float(f'{value / 10 ** power:.4g}'):g} {prefix}{unit}"


def _read(components: dict, part: str, key: str) -> float | None:
    from .spice import number
    entry = components.get(part)
    value = entry.get(key) if isinstance(entry, dict) else None
    if value is None:
        return None
    try:
        out = number(value, key)
    except (ValueError, TypeError):
        return None
    return out if math.isfinite(out) else None


def _symbol(element) -> str:
    """The part's printed label, or its id set upright."""
    label = element.label if isinstance(element.label, str) and element.label.strip() else None
    if label:
        return label if "$" in label else _plain(label)
    return rf"$\mathrm{{{_plain(element.id)}}}$"


def _plain(text: str) -> str:
    return re.sub(r"([_%&#])", r"\\\1", text)


_INDEXED = re.compile(r"^\$\s*([A-Za-z]+)_\{?\s*(?:\\mathrm\{)?([A-Za-z]*)(\d+)([A-Za-z]*)\}?\s*\}?\s*\$$")


def joined(names: list[str]) -> list[str]:
    """Names as one text: a run ``$L_{1}$ $L_{2}$ $L_{3}$`` becomes ``$L_{1}$--$L_{3}$``."""
    names = list(dict.fromkeys(names))
    found = [_INDEXED.match(n) for n in names]
    if len(names) > 2 and all(found) and len({(m[1], m[2], m[4]) for m in found}) == 1:
        run = sorted(zip((int(m[3]) for m in found), names))
        if [k for k, _ in run] == list(range(run[0][0], run[0][0] + len(run))):
            return [f"{run[0][1]}--{run[-1][1]}"]
    return names


# ---- parts ---------------------------------------------------------------------------
def _bench(raw: dict, end: str) -> list[str]:
    """The elements a project names as its input or load: one id, or a list for a three-phase end."""
    bench = raw.get("bench") if isinstance(raw.get("bench"), dict) else {}
    given = bench.get(end)
    return [e for e in (given if isinstance(given, list) else [given]) if isinstance(e, str)]


def _fixtures(raw: dict) -> set[str]:
    return {e for end in ("fixtures", "input", "load") for e in _bench(raw, end)}


def _outputs(raw: dict) -> dict:
    loop = raw.get("closed_loop")
    outputs = loop.get("outputs") if isinstance(loop, dict) else None
    return {k: v for k, v in outputs.items() if isinstance(v, dict)} if isinstance(outputs, dict) else {}


def _driven(cfg: dict) -> list[str]:
    return [n for key in ("switches", "complement") for n in cfg.get(key) or [] if isinstance(n, str)]


def switching(raw: dict, timed: list, components: dict) -> tuple[dict[str, float], list[str]]:
    """{field: switching frequency} of every switch or output that states one, and the switches that state none.

    A shifted-phase output (``sps``) carries the frequency of its eight switches itself; the lower
    switch of a leg follows the upper one, so it may leave its own out."""
    from .spice import number
    outputs = _outputs(raw)
    rates, follows = {}, {s for cfg in outputs.values() for s in cfg.get("complement") or [] if isinstance(s, str)}
    shifted = {k: cfg for k, cfg in outputs.items() if cfg.get("modulation") == "sps"}
    for k, cfg in shifted.items():
        try:
            rates[f"closed_loop.outputs.{k}.frequency"] = number(cfg.get("frequency"), "frequency")
        except (ValueError, TypeError):
            pass
        follows |= set(_driven(cfg))
    missing = []
    for e in timed:
        value = _read(components, e.id, "frequency")
        if value and not any(e.id in _driven(cfg) for cfg in shifted.values()):
            rates[f"simulation.components.{e.id}.frequency"] = value
        elif e.id not in follows and "state" not in (components.get(e.id) or {}):
            missing.append(e.id)
    return rates, missing


def dead_times(raw: dict) -> dict[str, float]:
    """{field: dead time} of every output that drives both switches of a leg; none written means 0."""
    from .spice import number
    out = {}
    for k, cfg in _outputs(raw).items():
        if cfg.get("complement"):
            try:
                out[f"closed_loop.outputs.{k}.dead_time"] = number(cfg.get("dead_time") or 0, "dead_time")
            except (ValueError, TypeError):
                pass
    return out


def _switches(raw, parts, components, lang) -> tuple[Fact | None, list[dict]]:
    skipped = []
    switches = [e for e in parts if e.kind in SWITCHES]
    if not switches:
        return None, skipped
    outputs = _outputs(raw)
    varying = sorted(k for k, cfg in outputs.items() if cfg.get("modulation", "pwm") not in FIXED_FREQUENCY | {"gate"})
    switched = {s for cfg in outputs.values() if cfg.get("modulation", "pwm") in FIXED_FREQUENCY for s in _driven(cfg)}
    timed = [e for e in switches if not outputs or e.id in switched]
    # relays and load switches stay at one level: the card is about those that switch every period
    driven = {s for cfg in outputs.values() for s in _driven(cfg)}
    switches = timed or [e for e in switches if e.id in driven] or switches
    where = [f"elements.{e.id}" for e in switches]
    kinds = {"mosfet" if e.kind in MOSFETS else "igbt" for e in switches}
    n = len(switches)
    first = f"{n} 只开关管" if lang == "zh" else f"{n} switch{'es' if n > 1 else ''}"
    second = []
    rates, silent = switching(raw, timed, components)
    values = set(rates.values())
    if varying:
        skipped.append({"what": "开关频率", "why": f"输出 {'、'.join(varying)} 的频率随控制变化"})
    elif len(values) == 1 and silent:
        skipped.append({"what": "开关频率", "why": f"{'、'.join(silent)} 没有写开关频率，不能只按其余开关管写"})
    elif len(values) == 1:
        second.append(quantity(values.pop(), "Hz"))
        where += rates
    elif len(values) > 1:
        skipped.append({"what": "开关频率", "why": "各开关管写的频率不同：" + "、".join(quantity(v, "Hz") for v in sorted(values))})
    else:
        skipped.append({"what": "开关频率", "why": "工程没有写开关频率"})
    dead = dead_times(raw)
    if len(set(dead.values())) == 1 and any(dead.values()):
        text = quantity(next(iter(dead.values())), "s")
        second.append(f"死区 {text}" if lang == "zh" else f"dead time {text}")
        where += dead
    elif any(dead.values()):
        skipped.append({"what": "死区", "why": "各输出的死区不同：" + "、".join(
            f"{k.split('.', 2)[2].rpartition('.')[0]} {quantity(v, 's') if v else '没有死区'}" for k, v in dead.items())})
    lines = (first, *([("，" if lang == "zh" else ", ").join(second)] if second else []))
    return Fact("switches", kinds.pop() if len(kinds) == 1 else "mosfet", lines, tuple(where)), skipped


def _valued(parts, components, kind: str, unit: str, key: str = "value", least: float = 0.0):
    """[(value, elements)] of one kind, largest first, and the parts that state no value."""
    groups, missing = {}, []
    for e in parts:
        if e.kind != kind:
            continue
        value = _read(components, e.id, key)
        if value is None or value <= 0:
            missing.append(e)
        elif value >= least:
            groups.setdefault(float(f"{value:.4g}"), []).append(e)
    return sorted(groups.items(), key=lambda item: -item[0]), missing


def _equation(elements, value: float, unit: str) -> str | None:
    # of three equal parts of which the figure names one, the card names that one
    names = joined([_symbol(e) for e in [e for e in elements if e.label] or elements])
    if len(names) > MAX_NAMES:
        return None
    return f"{', '.join(names)} = {quantity(value, unit)}"


def _parts_card(ident, icon, groups, unit, count_text) -> Fact | None:
    """Two lines at most: one value counts its parts, two values name each group."""
    if not groups:
        return None
    where = tuple(f"simulation.components.{e.id}.value" for _, es in groups[:2] for e in es)
    if len(groups) == 1:
        value, elements = groups[0]
        text = _equation(elements, value, unit) or quantity(value, unit)
        return Fact(ident, icon, (count_text(len(elements)), text), where)
    lines = [_equation(es, v, unit) for v, es in groups[:2]]
    if None in lines:
        return None
    return Fact(ident, icon, tuple(lines), where)


def _transformer(parts, components, lang) -> Fact | None:
    found = [e for e in parts if e.kind == "transformer"]
    if len(found) != 1:
        return None
    part = found[0]
    ratio = _read(components, part.id, "ratio")
    if not ratio or ratio < 0 or any(p.startswith("w") for p in part.pins):
        return None
    turns = f"1 : {ratio:.4g}" if ratio >= 1 else f"{1 / ratio:.4g} : 1"
    lines = [("变压器 " if lang == "zh" else "Transformer ") + turns]
    where = [f"simulation.components.{part.id}.ratio"]
    magnetizing = _read(components, part.id, "magnetizing_inductance")
    if magnetizing:
        lines.append(rf"$L_{{m}}$ = {quantity(magnetizing, 'H')}")
        where.append(f"simulation.components.{part.id}.magnetizing_inductance")
    return Fact("transformer", "transformer", tuple(lines), tuple(where))


# ---- supply and load -------------------------------------------------------------------
def _source_text(components: dict, part: str, unit: str, lang: str) -> tuple[str | None, str | None]:
    """The rating a source states, and the field it is in."""
    entry = components.get(part) if isinstance(components.get(part), dict) else {}
    wave = entry.get("wave") if isinstance(entry.get("wave"), dict) else {}
    if wave.get("kind") == "sine":
        amplitude, rate = (_read({part: wave}, part, k) for k in ("amplitude", "frequency"))
        if amplitude and rate:
            peak = "峰值" if lang == "zh" else "peak"
            return f"{peak} {quantity(amplitude, unit)}, {quantity(rate, 'Hz')}", f"simulation.components.{part}.wave"
        return None, None
    if stepped(entry):
        return _steps(_levels(entry, (0.0, math.inf)), unit, lang), f"simulation.components.{part}.wave"
    value = _read(components, part, "dc")
    return (quantity(value, unit), f"simulation.components.{part}.dc") if value else (None, None)


def stepped(entry) -> bool:
    """Whether a source changes its level during the run."""
    try:
        return len(set(_levels(entry, (0.0, math.inf)) or [])) > 1
    except (ValueError, KeyError, TypeError):
        return False


def _three_phase(components: dict, names: list[str]) -> bool:
    """Three equal sine sources a third of a period apart: a count of three alone proves nothing."""
    waves = []
    for n in names:
        entry = components.get(n) if isinstance(components.get(n), dict) else {}
        wave = entry.get("wave") if isinstance(entry.get("wave"), dict) else {}
        row = [_read({n: {"phase": 0, "delay": 0, **wave}}, n, k) for k in ("amplitude", "frequency", "phase", "delay")]
        if wave.get("kind") != "sine" or None in row or not row[0] or not row[1]:
            return False
        waves.append((row[0], row[1], (row[2] - 360 * row[1] * row[3]) % 360))
    first = waves[0]
    if any(abs(w[k] - first[k]) > 1e-3 * abs(first[k]) for w in waves for k in (0, 1)):
        return False
    return all(any(abs((w[2] - first[2]) % 360 - at) < 1 for w in waves[1:]) for at in (120, 240))


def _supply(raw, view, components, lang):
    parts = {e.id: e for e in view.elements}
    names = _bench(raw, "input")
    if not names or any(n not in parts for n in names):
        sources = [e for e in view.elements if e.kind in ("V", "vac")]
        mains = [e for e in sources if e.kind == "vac"]
        if len(mains) == len(sources) == 3 and not _three_phase(components, [e.id for e in mains]):
            return None, ("工程没有写明输入电源（bench.input）；图里有 3 个交流源，但它们不是幅值、频率相同、相位互差 120° 的"
                          "三相电源，不能替你认定")
        if len(sources) != 1 and not len(mains) == len(sources) == 3:
            return None, ("工程没有写明输入电源（bench.input），图里有 "
                          f"{len(sources)} 个电压源，不能替你认定") if sources else "图里没有电压源"
        names = [e.id for e in sources]
    kinds = {parts[n].kind for n in names}
    kind = kinds.pop() if len(kinds) == 1 else None
    if kind not in ("V", "vac", "I"):
        return None, f"输入 {'、'.join(names)} 不是同一种电源元件"
    texts = [_source_text(components, n, "A" if kind == "I" else "V", lang) for n in names]
    if len({t for t, _ in texts}) > 1:
        return None, f"输入 {'、'.join(names)} 的数值各不相同"
    title = {"V": ("直流输入", "DC input"), "vac": ("交流输入", "AC input"), "I": ("电流源输入", "Current input")}[kind]
    if len(names) == 3 and kind == "vac" and _three_phase(components, names):
        title = ("三相交流输入", "Three-phase AC")
    elif len(names) > 1:
        title = (f"{len(names)} 路{title[0]}", f"{len(names)} x {title[1]}")
    return Fact("input", kind, (title[lang != "zh"], *([texts[0][0]] if texts[0][0] else [])),
                tuple(where or f"elements.{n}" for n, (_, where) in zip(names, texts))), None


def _load(raw, view, components, lang):
    parts = {e.id: e for e in view.elements}
    names = _bench(raw, "load")
    if not names or any(n not in parts for n in names):
        motors = [e for e in view.elements if e.kind == "pmsm"]
        if len(motors) != 1:
            return None, "工程没有写明哪个元件是负载（bench.load）"
        return Fact("load", "pmsm", (("永磁同步电机" if lang == "zh" else "PMSM"),), (f"elements.{motors[0].id}",)), None
    kinds = {parts[n].kind for n in names}
    if len(kinds) > 1:
        return None, f"负载 {'、'.join(names)} 不是同一种元件"
    kind, texts = kinds.pop(), []
    title = {"I": ("恒流负载", "Constant-current load"), "R": ("电阻负载", "Resistive load")}.get(kind, ("负载", "Load"))
    for name in names:
        if kind == "I":
            texts.append(_source_text(components, name, "A", lang))
        elif kind == "R" and (value := _read(components, name, "value")):
            texts.append((quantity(value, r"$\Omega$"), f"simulation.components.{name}.value"))
        else:
            texts.append((None, None))
    if len({t for t, _ in texts}) > 1:
        return None, f"负载 {'、'.join(names)} 的数值各不相同"
    if kind == "I" and any(stepped(components.get(n)) for n in names):
        title = ("电流阶跃负载", "Stepped current load")
    if len(names) > 1:
        title = (f"{len(names)} 个{title[0]}", f"{len(names)} x {title[1].lower()}")
    return Fact("load", kind, (title[lang != "zh"], *([texts[0][0]] if texts[0][0] else [])),
                tuple(where or f"elements.{n}" for n, (_, where) in zip(names, texts))), None


# ---- signals between circuit and controller ----------------------------------------------
def _controller(raw: dict, folder) -> dict | None:
    from .figure_composition import source_table
    if not isinstance(raw.get("closed_loop"), dict):
        return None
    try:
        table, _ = source_table(raw, folder, {"kind": "control"})
    except (OSError, ValueError):
        return None
    return table if table.get("kind") == "control" else None


def _probe_x(probe: dict, parts: dict) -> float | None:
    """Where the circuit has the quantity a probe reads."""
    names = [probe.get("element")] if probe.get("element") else [probe.get("positive"), probe.get("negative")]
    for name in names:
        part, _, pin = str(name or "").partition(".")
        element = parts.get(part)
        if element is not None:
            if pin in element.pins:
                return element.pins[pin][0]
            return sum(p[0] for p in element.pins.values()) / len(element.pins)
    return None


def _measured_name(name: str) -> str:
    """i_L1 -> $i_{L1}$; what the figure prints when the controller gives the probe no symbol."""
    name = name.lstrip("-")
    base, _, sub = name.partition("_")
    if not sub and re.fullmatch(r"[iuvIUV][A-Za-z0-9]{1,5}", name):         # iQ, vbus
        base, sub = name[0], name[1:]
    if base.isalpha() and len(base) == 1 and sub:
        return f"${base}_{{{_plain(sub).replace(chr(92) + '_', ',')}}}$"
    return rf"$\mathrm{{{_plain(name)}}}$"


def _signals(raw: dict, view: Layout, controller: dict, owner: dict[str, int]) -> list[Signal]:
    from .paper_signals import _tag_text
    parts = {e.id: e for e in view.elements}
    out: list[Signal] = []
    loop = raw["closed_loop"]
    for ref, cfg in _outputs(raw).items():
        names = [n for n in _driven(cfg) if n in parts]
        if not names:
            continue
        xs = [sum(p[0] for p in parts[n].pins.values()) / len(parts[n].pins) for n in names]
        homes = {owner.get(n) for n in names}
        out.append(Signal(True, tuple(_symbol(parts[n]) for n in names), sum(xs) / len(xs),
                          (f"closed_loop.outputs.{ref}",), homes.pop() if len(homes) == 1 else None))
    probes = {p["name"]: p for p in (raw.get("simulation") or {}).get("probes") or []
              if isinstance(p, dict) and isinstance(p.get("name"), str)}
    found: dict[str, tuple[str, list[str]]] = {}

    def sense(name, text, where):
        if not isinstance(name, str):
            return
        name = name.lstrip("-")
        if name in probes:
            old = found.get(name)
            found[name] = (old[0] if old else text or "", [*(old[1] if old else []), where])
            if text and not found[name][0]:
                found[name] = (text, found[name][1])

    for ref, cfg in (loop.get("inputs") or {}).items():
        if isinstance(cfg, dict) and cfg.get("probe"):
            sense(cfg["probe"], _tag_text(controller, ref.partition(".")[0]), f"closed_loop.inputs.{ref}")
    protections = loop.get("protection") or []
    protections = protections if isinstance(protections, list) else [protections]
    for where, items in (("outputs", _outputs(raw).items()), ("protection", enumerate(protections))):
        for ref, cfg in items:
            if isinstance(cfg, dict):
                senses = cfg.get("sense") or []
                for name in [senses] if isinstance(senses, str) else senses:
                    if isinstance(name, str):
                        sense(name, (cfg.get("sense_labels") or {}).get(name), f"closed_loop.{where}.{ref}.sense")
    for name, (text, where) in found.items():
        x = _probe_x(probes[name], parts)
        if x is None:
            continue
        element = probes[name].get("element")
        out.append(Signal(False, (text or _measured_name(name),), x, tuple(dict.fromkeys(where)),
                          owner.get(element) if element else None, name))
    return out


# ---- protections -----------------------------------------------------------------------------
def _declared(raw: dict) -> list[dict]:
    """The protections the simulation runs (closed_loop.protection), one or several."""
    loop = raw.get("closed_loop")
    given = loop.get("protection") if isinstance(loop, dict) else None
    return [p for p in (given if isinstance(given, list) else [given]) if isinstance(p, dict)]


def _guards(raw: dict, lang: str) -> list[Fact]:
    """One card per protection: what trips it and what happens then, from its declaration."""
    from .protection_chain import time_text
    from .spice import number
    zh = lang == "zh"
    given = _declared(raw)
    kinds = {p.get("name"): p.get("kind") for p in (raw.get("simulation") or {}).get("probes") or [] if isinstance(p, dict)}
    out = []
    for i, item in enumerate(given):
        senses = item.get("sense")
        senses = [senses] if isinstance(senses, str) else [s for s in senses or [] if isinstance(s, str)]
        try:
            trip = number(item.get("trip"), "trip")
        except ValueError:
            continue
        if not senses:
            continue
        labels = item.get("sense_labels") or {}
        names = [labels.get(s) or _measured_name(s) for s in senses]
        found = {kinds.get(s.lstrip("-")) for s in senses}
        unit = {"current": "A", "voltage": "V"}.get(next(iter(found)) if len(found) == 1 else None, "")
        joint = " + " if item.get("combine", "sum") == "sum" else ", "
        what = names[0] if len(names) == 1 else joint.join(names) if len(names) <= MAX_NAMES else joined(names)[0]
        if len(names) > 1 and joint == ", ":
            what = f"max({what})"
        first = f"{what} $>$ {quantity(trip, unit).strip()}"
        reset = item.get("reset") if isinstance(item.get("reset"), dict) else {}
        if item.get("mode") == "cycle_by_cycle":
            then = "逐周期限流" if zh else "Cycle-by-cycle limit"
        elif reset.get("auto_retry_delay"):
            wait = time_text(number(reset["auto_retry_delay"], "retry"))
            then = f"封锁，{wait} 后重试" if zh else f"Trip, retry after {wait}"
        elif reset.get("press"):
            then = "封锁，手动复位" if zh else "Trip, manual reset"
        else:
            then = "封锁并保持" if zh else "Trip and latch"
        path = f"closed_loop.protection{f'.{i}' if len(given) > 1 else ''}"
        out.append(Fact(f"protection{i + 1}", "breaker", (first, then), (f"{path}.sense", f"{path}.trip", f"{path}.reset")))
    return out


def without_chains(control: dict, raw: dict) -> dict | None:
    """The controller without the drawn protection chains, which the cards then state instead.

    None when nothing can be taken out: no protection is drawn, or one is wired into the loops
    (then the drawing stays whole).  The declaration still runs; only this drawing leaves them out,
    which ``protection_chain.mismatches`` allows."""
    from copy import deepcopy
    from .protection_chain import MAX_SENSE, ROLES
    given = _declared(raw)
    blocks = {b.get("id") for b in control.get("blocks") or [] if isinstance(b, dict)}
    roles = [f"t{j}" for j in range(1, MAX_SENSE + 1)] + list(ROLES)
    drawn = {pre + role for item in given for pre in [item.get("name") or "p" if len(given) > 1 else "p", item.get("name") or "p"]
             for role in roles} & blocks
    if not drawn or not any(b.endswith("cmp") for b in drawn):
        return None

    def end(ref):
        return ref.split(".")[0] if isinstance(ref, str) else None

    def inside(link):
        ends = [e for e in (end(link.get("from")), end(link.get("to"))) if e is not None]
        return [e in drawn for e in ends]
    links = [k for k in control.get("links") or [] if isinstance(k, dict)]
    if any(len(set(inside(k))) > 1 for k in links):
        return None
    out = deepcopy(control)
    out["blocks"] = [b for b in out["blocks"] if b.get("id") not in drawn]
    out["links"] = [k for k in out["links"] if not any(inside(k))]
    if not out["blocks"]:
        return None
    out.pop("code", None)         # what is generated from the controller, never drawn, and it names every block
    if isinstance(out.get("functions"), dict):
        out["functions"] = {k: v for k, v in out["functions"].items() if k not in drawn}
    regions = []
    for region in out.get("regions") or []:
        members = region.get("members")
        if isinstance(members, list):
            kept = [m for m in members if m not in drawn]
            if members and not kept:
                continue
            region["members"] = kept
        regions.append(region)
    if len(regions) == 1 and not regions[0].get("label"):
        regions = []          # one unnamed frame around everything: the card already is that frame
    if "regions" in out:
        out["regions"] = regions
    return out


# ---- the whole list ------------------------------------------------------------------------
def read(raw: dict, profile: str, path, lang: str, hide=()) -> Content:
    """The texts of the overview of one circuit table. ``hide`` names cards the author dropped."""
    from .style_presets import circuit_phases, sheet
    view, nets = sheet(raw, profile)
    try:
        phases = circuit_phases(view, nets)
    except (ValueError, KeyError, TypeError):
        phases = []
    owner = {e: i for i, group in enumerate(phases) for e in group}
    components = (raw.get("simulation") or {}).get("components") or {}
    content = Content(lang)
    note = content.skipped.append
    for name, find, what in (("input", _supply, "输入电源"), ("load", _load, "负载")):
        if name in hide:
            continue
        fact, why = find(raw, view, components, lang)
        if name == "input":
            content.supply = fact
        else:
            content.load = fact
        if why:
            note({"what": what, "why": why})
    outside = _fixtures(raw)
    parts = [e for e in view.elements if e.id not in outside]
    switches, why = _switches(raw, parts, components, lang)
    if "switches" not in hide:
        content.skipped += why
        if switches:
            content.facts.append(switches)
    for ident, icon, kind, unit, least, words in (
            ("inductors", "L", "L", "H", 0.0, ("{n} 只电感", "{n} inductor{s}")),
            ("capacitors", "C", "C", "F", SMALL_CAPACITOR, ("{n} 只电容", "{n} capacitor{s}"))):
        if ident in hide:
            continue
        groups, missing = _valued(parts, components, kind, unit, least=least)
        card = _parts_card(ident, icon, groups, unit,
                           lambda n, words=words: words[lang != "zh"].format(n=n, s="s" if n > 1 else ""))
        if card:
            content.facts.append(card)
        if ident == "inductors" and "transformer" not in hide:
            transformer = _transformer(parts, components, lang)
            if transformer:
                content.facts.append(transformer)
        if missing:
            note({"what": "、".join(e.id for e in missing), "why": "没有写参数，不上图"})
        if len(groups) > 2:
            note({"what": "、".join(e.id for _, es in groups[2:] for e in es), "why": "同类参数超过两种，只写数值最大的两种"})
    controller = _controller(raw, path)
    if controller is not None and "protection" not in hide:
        content.guards = _guards(raw, lang)
    if controller is not None and "signals" not in hide:
        content.signals = _signals(raw, view, controller, owner)
    return content


# ---- the operating point of a waveform --------------------------------------------------------
UNSEEN = .005       # of a window: narrower than the lines of a figure it fills


def _levels(entry: dict, window) -> list[float] | None:
    """The values a source takes inside a window, in turn; None when it is no constant or step source."""
    from .spice import number, pairs
    wave = entry.get("wave") if isinstance(entry, dict) else None
    if not isinstance(wave, dict):
        value = entry.get("dc") if isinstance(entry, dict) else None
        return [number(value, "dc")] if value is not None else None
    if wave.get("kind") == "step":
        rows = [(number(wave["delay"], "delay"), number(wave["final"], "final"))]
    elif wave.get("kind") == "steps":
        rows = [(number(t, "steps"), number(v, "steps")) for t, v, *_ in pairs(wave["steps"], "steps", third=True)]
    else:
        return None
    level, out = number(wave["initial"], "initial"), []
    span = window[1] - window[0]
    edge = UNSEEN * span if math.isfinite(span) else 0          # a step right at an end of the window is not seen in it
    for at, value in rows:
        if at <= window[0] + edge:
            level = value
        elif at < window[1] - edge:
            out.append(value)
    return [level, *out]


def _steps(levels: list[float], unit: str, lang: str) -> str:
    """The levels of a source in turn, or their range when there are more than three."""
    levels = [v for i, v in enumerate(levels) if not i or v != levels[i - 1]]
    if len(levels) > 3:
        low, high = min(levels), max(levels)
        return f"{quantity(low, unit)}～{quantity(high, unit)}" if lang == "zh" else f"{quantity(low, unit)}--{quantity(high, unit)}"
    return r" $\rightarrow$ ".join(quantity(v, unit) for v in levels)


def operating_levels(raw: dict, window) -> dict[str, tuple[list[float], str]]:
    """{"input": ([48], "V"), "load": ([15, 30], "A")}: the values of supply and load in a run, in turn; only what is certain."""
    out = {}
    kinds = {e.get("id"): e.get("kind") for e in raw.get("elements", []) if isinstance(e, dict)}
    components = (raw.get("simulation") or {}).get("components") or {}
    for key in ("input", "load"):
        names = _bench(raw, key)
        found = {kinds.get(n) for n in names}
        unit = {"V": "V", "I": "A"}.get(next(iter(found))) if len(found) == 1 else None
        if unit is None:
            continue
        try:
            each = [_levels(components.get(n) or {}, window) for n in names]
        except (ValueError, KeyError, TypeError):
            continue
        if each[0] and all(e == each[0] for e in each):
            out[key] = each[0], unit
    return out


def operating_parts(raw: dict, window, lang: str) -> dict[str, str]:
    """{"input": ``48 V``, "load": ``15 A -> 30 A``} of the run a record was taken from; what cannot be told is not there."""
    levels = operating_levels(raw, window)
    components = (raw.get("simulation") or {}).get("components") or {}
    kinds = {e.get("id"): e.get("kind") for e in raw.get("elements", []) if isinstance(e, dict)}
    out = {}
    for key in ("input", "load"):
        names = _bench(raw, key)
        found = {kinds.get(n) for n in names}
        if key in levels:
            out[key] = _steps(*levels[key], lang)
        elif found == {"R"}:
            values = {_read(components, n, "value") for n in names}
            if len(values) == 1 and (value := values.pop()):
                out[key] = quantity(value, r"$\Omega$")
    return out


def operating_point(raw: dict, window, lang: str) -> str:
    """``48 V, 15 A -> 30 A``: supply and load of the run a waveform was taken from."""
    return ("，" if lang == "zh" else ", ").join(operating_parts(raw, window, lang).values())


# ---- is an overview worth a page ---------------------------------------------------------------------
def _ports(raw: dict, view: Layout) -> list[str]:
    """What feeds the converter, what it feeds and what stores energy; three phases, or the equal parts bench names together, are one port."""
    components = (raw.get("simulation") or {}).get("components") or {}
    parts = {e.id: e for e in view.elements}
    ends = [[n for n in _bench(raw, end) if n in parts] for end in ("input", "load")]
    taken = {n for end in ends for n in end} | set(_bench(raw, "fixtures"))
    rest = [e for e in view.elements if e.id not in taken]
    mains = [e.id for e in rest if e.kind == "vac"]
    if len(mains) == 3 and _three_phase(components, mains):
        ends.append(mains)
        rest = [e for e in rest if e.id not in mains]
    ends += [[e.id] for e in rest if e.kind in ("V", "vac", "I", "pmsm")]
    ends += [[e.id] for e in rest if e.kind == "C" and (_read(components, e.id, "value") or 0) >= STORAGE_F]
    return [end[0] if len(end) < 2 else f"{end[0]} 等 {len(end)} 个" for end in ends if end]


def worth_a_page(raw: dict, profile: str, path) -> str | None:
    """Why circuit and controller of this converter are easier to follow on one overview page than as two figures: phases side
    by side, several ports, or many signals between the two.  None for a simple converter, which needs no such page."""
    from .style_presets import circuit_phases, sheet
    view, nets = sheet(raw, profile)
    try:
        phases = len(circuit_phases(view, nets))
    except (ValueError, KeyError, TypeError):
        phases = 0
    why = [f"主电路有 {phases} 相"] if phases > 1 else []
    if len(ports := _ports(raw, view)) > 2:
        why.append(f"有 {len(ports)} 个端口（{'、'.join(ports)}）")
    controller = _controller(raw, path)
    if controller is None:
        return None
    count = len(_signals(raw, view, controller, {}))
    if count >= MANY_SIGNALS:
        why.append(f"主电路与控制之间有 {count} 路信号")
    return "，".join(why) or None
