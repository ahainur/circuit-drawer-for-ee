"""Numbers with a unit in a line of a figure or of a paper, read whole or not at all.

One reader for both sides of a comparison: what TeX prints is worked out first (``36--48\\,$\\mathrm{V}$`` is
``36–48 V``), then every number is taken together with all that belongs to it: both ends of a range, the power
of ten, the separators, the whole unit.  A number in a form that has no sure reading is reported as unclear,
never cut down to the part that could be read.  The same holds behind the unit: only what is known to end a quantity
(a word, a comma, the next number) lets it stand, anything else might belong to the unit.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

THIN, ABOUT, UNKNOWN = "\u2009", "\u223c", "\ufffd"        # a thin space, a tilde that is printed, a command nobody here knows
_UP, _DOWN = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "₀₁₂₃₄₅₆₇₈₉"
_RAISE = str.maketrans("0123456789+-", _UP)
_SIGNS = {
    r"\%": "%", r"\&": "&", r"\#": "#", r"\_": "_", r"\pm": "±", r"\mp": "±", r"\mu": "µ", r"\textmu": "µ", r"\Omega": "Ω", r"\textohm": "Ω",
    r"\ohm": "Ω", r"\circ": "°", r"\degree": "°", r"\textdegree": "°", r"\times": "×", r"\cdot": "·", r"\sim": ABOUT, r"\approx": "≈",
    r"\textasciitilde": ABOUT, r"\textendash": "-", r"\textemdash": "-", r"\ldots": "…", r"\dots": "…", r"\cdots": "…",
    r"\textellipsis": "…", r"\,": THIN, r"\:": THIN, r"\;": THIN, r"\thinspace": THIN, r"\!": "", r"\/": "", "\\ ": " ", r"\quad": "  ",
    r"\qquad": "  ", "\\\\": ";", r"\{": "(", r"\}": ")", r"\sqrt": UNKNOWN, r"\div": "÷",
    **{"\\" + arrow: "→" for arrow in "to rightarrow Rightarrow longrightarrow leftarrow Leftarrow leftrightarrow Leftrightarrow uparrow downarrow".split()},
    r"\leq": "≤", r"\le": "≤", r"\geq": "≥", r"\ge": "≥", r"\mid": "|", r"\bullet": ";",
    **dict(zip(("\\" + letter for letter in "alpha beta gamma delta epsilon varepsilon zeta eta theta vartheta iota kappa lambda nu xi pi rho sigma tau upsilon phi varphi chi psi "
                "omega Gamma Delta Theta Lambda Xi Pi Sigma Phi Psi".split()), "αβγδεεζηθθικλνξπρστυφφχψωΓΔΘΛΞΠΣΦΨ"))}
_LOOKS = r"\\(?:mathrm|mathbf|mathit|mathsf|mathtt|mathnormal|boldsymbol|operatorname|mbox|textnormal|emph|text(?:rm|bf|it|sf|tt|sc)?|rm|bf|it|sf|unsourced)(?![A-Za-z])\s?"
# Names of the trade that look like a quantity: three-phase four-wire, a crystal.
_NAMES = re.compile(r"(?<![A-Za-z0-9])(?:[13] ?(?:P|Φ|φ|ph)[ -]?[2-5]W|[346][HC]-SiC)(?![A-Za-z0-9])")

_PREFIX = {"": 1., "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "m": 1e-3, "µ": 1e-6, "u": 1e-6, "n": 1e-9, "p": 1e-12, "c": 1e-2}
_SCALED = (r"(?:VA[rR]|var|VAh|VA|V(?:AC|DC|ac|dc|rms|RMS|pk|pp|p-p)|V|A(?:AC|DC|ac|dc|rms|RMS|pk|pp|p-p)|A·?h|A|Wp|W·?h|W|[Hh][Zz]|N·?m|Pa|bar|"
           r"[oO]hms?|Ω|F|H|J|s|g|m)")
_UNIT = rf"(?:min|rpm|(?:rev|r)\s?/\s?min|p\.u\.|pu|dBm?|%|°\s?C|°|h|cm|[kKMGmµunp]?{_SCALED})(?![A-Za-zµΩ°{_DOWN}])"
_POWER = rf"[{_UP}]+"
# Behind a unit: a power, what it is multiplied with, and one thing it is divided by (what V/m·s means nobody can say).
_WHOLE_UNIT = re.compile(rf"(?P<unit>{_UNIT})(?P<power>{_POWER})?(?P<per>(?:(?:\s*·\s*|{THIN}){_UNIT}(?:{_POWER})?)*"
                         rf"(?:(?:\s*[/⁄∕÷]\s*|\s+per\s+)(?:{_UNIT}|[A-Za-z]+(?![A-Za-zµΩ°{_DOWN}]))(?:{_POWER})?)?)")
_ONE_UNIT = re.compile(rf"(?P<unit>{_UNIT})(?P<power>{_POWER})?")
# A word of the text: no unit (5 V µs), no single letter (20 W K⁻¹), not "per". "min" is a minimum, H₂ a name.
_WORD = (rf"(?:min(?![A-Za-z{_UP}])|(?!{_UNIT}|per\b)(?:[A-Za-z]{{2,}}(?![A-Za-z{_UP}{_DOWN}µΩ°])|[A-Za-z]+[{_DOWN}])|"
         rf"[^\W\d_A-Za-zµΩ°¤{_UP}{_DOWN}])")
# All that may stand behind a quantity; before anything else its unit is not known to be complete.
_ENDS = re.compile("_?(?:" + "|".join((
    r"\s*$", r"\s*[,;:)\]|=<>≤≥≈→←↔&\"”](?!\s*[/·])", r"\s*\.(?:\s|$)",
    rf"\s*[-±+×xX*·/{ABOUT}…]+\s*[+-]?\.?\d", r"\s+\.?\d",                         # the next number
    rf"\s*{_WORD}", rf"\s*-\s*(?!min){_WORD}", r"\s*[+-](?=\s*(?:$|[,;)]))",       # 48 V bus, 48 V-DC, 48 V −
    rf"[*†‡§]+(?=\s*(?:$|[,;:)])|\s+{_WORD})", rf"\s*[(\[]\s*(?:\.?\d|[<>≤≥≈±+-]|{_WORD})")) + ")")

# Whatever may belong to a number: nothing here says that it is a good one.
_LOOSE = re.compile(rf"(?:(?<![\w.])\.)?\d(?:\d|[.,'’:](?=\d)|\s*…\s*(?=[\d.+-])|,\s+(?=[\d.])|{THIN}(?=\d)|\s+(?=\.?\d)|[eE][+-]?(?=\d)|{_POWER}|"
                    rf"\s*[-±{ABOUT}×xX*·/&+⁄÷]+\s*[+-]?(?=\.?\d)|\s*to\s*[+-]?(?=\.?\d)|\s+(?:and|or)\s+(?=[\d.]))*")
_DIGITS = rf"(?:\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?|\d{{1,3}}(?:{THIN}\d{{3}})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)"
_TEN = r"10[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]{1,2}"
_NUMBER = rf"(?:{_TEN}|{_DIGITS}(?:[eE][+-]?\d{{1,2}}|\s*[×xX*·]\s*{_TEN})?)"
_BETWEEN = rf"(?:\s*(?:-|±|…|{ABOUT}|/|&)\s*[+-]?|\s*to\s*[+-]?|\s+(?:and|or)\s+|,\s+)"
_GOOD = re.compile(rf"(?:(?P<count>\d{{1,3}})\s*[×xX]\s*(?!10[-{_UP}]))?(?P<numbers>{_NUMBER}(?:{_BETWEEN}{_NUMBER})*)")
_BRACKET = re.compile(r"[(\[]\s*([+-]?[^()\[\]A-Za-z]*\d(?:\s*to\s*[^()\[\]A-Za-z]*\d)?)\s*[)\]](?=[\s" + THIN + rf"]*{_UNIT})")
REWRITE = "一个数连同单位写完整，如 1500 V、1.5 V、36–48 V、$1.2\\times10^{3}$ V、5 V/µs；小数用点，不写分数，几个数挨在一起时各带单位或用冒号隔开"


@dataclass
class Quantity:
    said: str                                                   # as it is printed: "36–48 V"
    values: list[tuple[float, float]] = field(default_factory=list)      # (value in the unit without prefix, half of its last digit)
    unit: str = ""
    parts: list[str] = field(default_factory=list)              # each number by itself, as it is printed


@dataclass
class Reading:
    quantities: list[Quantity] = field(default_factory=list)
    unclear: list[str] = field(default_factory=list)            # with a unit, but which number it is cannot be told
    without_unit: list[str] = field(default_factory=list)       # no unit that is known here: nothing is said about it


def printed(text: str, *, tilde: str = " ") -> str:
    """The line as TeX prints it, in plain characters.  ``tilde``: what ~ outside a formula is (a space, or in the words of a figure a tilde)."""
    text = re.sub(r"\\[()]", "$", text)
    text = re.sub(rf"(?<=[\w)}}])[{_DOWN}]+", lambda m: "_{" + "".join(str(_DOWN.index(c)) for c in m[0]) + "}", text)
    text = re.sub(_POWER, lambda m: "^{" + "".join("0123456789+-"[_UP.index(c)] for c in m[0]) + "}", text)
    for odd in "\u2009\u200a\u202f\u2006\u2005":
        text = text.replace(odd, r"\,")
    out = []
    for i, part in enumerate(re.split(r"(?<!\\)\$", text)):
        if i % 2:                                   # in a formula only the spaces of \text{} are printed
            part = re.sub(r"\\text(?:rm|bf|it|sf|normal)?\s?\{([^{}]*)\}", lambda m: "{" + m[1].replace(" ", "\u00a0") + "}", part)
            part = part.replace("\\ ", "\u00a0").replace("~", "\u00a0")
            out.append(re.sub("[ \\t]+", "", _commands(part)))
        else:
            out.append(_commands(part.replace("~", tilde)))
    text = "".join(out).replace("～", ABOUT)
    text = re.sub(r"\^\s*(?:\{([^{}]*)\}|(.))", lambda m: _raised(m[1] if m[1] is not None else m[2]), text)
    text = re.sub(r"(?<!\\)_\s*(?:\{([^{}]*)\}|(\w))", lambda m: _lowered(m[1] if m[1] is not None else m[2]), text)
    text = re.sub(r"\}\s*\{", " ", text)
    text = re.sub(r"[{}]", "", text)
    keep = {c: chr(0xE000 + i) for i, c in enumerate(_UP + _DOWN + THIN + ABOUT + "µ")}      # what NFKC would flatten
    text = "".join(keep.get(c, c) for c in text.replace("\u03bc", "µ"))
    text = re.sub(r"\.{2,3}(?=\s?[\d.])", "…", unicodedata.normalize("NFKC", text))
    for c, held in keep.items():
        text = text.replace(held, c)
    text = re.sub(r"\+\s?/?\s?-(?=\s*[\d.])", "±", re.sub(r"[‐‑‒–—―−﹣]", "-", text))
    return re.sub(r"-{2,3}", "-", text)


def _commands(part: str) -> str:
    part = re.sub(_LOOKS, "", part)
    part = re.sub(r"\\(?:[A-Za-z]+\s?|.)", lambda m: _SIGNS.get(m[0] if m[0] == "\\ " else m[0].rstrip(), m[0]), part)
    part = re.sub(r"\\[A-Za-z]+\s?(?=\{)", UNKNOWN, part)         # with an argument: what it makes of the number is not known
    return re.sub(r"\\[A-Za-z]+\s?|\\.", "¤", part)


def _raised(text: str) -> str:
    text = re.sub(r"[‐‑‒–—―−]", "-", text.strip())
    return text.translate(_RAISE) if re.fullmatch(r"[+-]?\d+", text) else text if "°" in text else UNKNOWN + text


def _lowered(text: str) -> str:
    return "".join(_DOWN[int(c)] for c in text) if re.fullmatch(r"[0-9]+", text) else "_"


def _show(text: str) -> str:
    """Printed characters for a message or a key: a range has a dash, a power of ten its raised digits."""
    text = re.sub(r"(?<![eE/])-(?=\s?[+\d.-])", "–", " ".join(text.replace(THIN, " ").split()))
    return text.replace(ABOUT, "～").replace("¤", "").replace(UNKNOWN, "")


def _unit(found: re.Match) -> tuple[float, str]:
    """(factor, unit without prefix); what stands behind a stroke and is no unit stays as it is written: W/phase."""
    scale, name = _plain_unit(found["unit"], found["power"])
    per = re.sub(r"\s*·\s*|\s+", "·", re.sub(r"\s*[⁄∕÷/]\s*|\s+per\s+", "/", found["per"]))
    for sign, part in re.findall(r"([/·])([^/·]+)", per):
        known = _ONE_UNIT.fullmatch(part)
        factor, unit = _plain_unit(known["unit"], known["power"]) if known else (1., part)
        scale = scale / factor if sign == "/" else scale * factor
        name += sign + unit
    return scale, {"W·h": "Wh", "A·h": "Ah", "V·A": "VA"}.get(name, name)


def _plain_unit(text: str, power: str | None) -> tuple[float, str]:
    text = re.sub(r"\s", "", text)
    n = int("".join("0123456789+-"[_UP.index(c)] for c in power)) if power and re.search(r"[⁰-⁹¹²³]", power) else 1
    if text in ("min", "rpm", "p.u.", "%", "°", "°C", "h", "dB", "dBm") or text in ("pu", "r/min", "rev/min"):
        scale, unit = 1., {"pu": "p.u.", "r/min": "rpm", "rev/min": "rpm"}.get(text, text)
    else:
        split = re.fullmatch(rf"([kKMGmµunpc]?)({_SCALED})", text)
        scale, unit = _PREFIX[split[1]], split[2]
        unit = re.sub(r"(?<=[VA])(?:AC|DC|ac|dc|rms|RMS|pk|pp|p-p)$", "", unit)
        unit = {"VAr": "var", "VAR": "var", "Wp": "W", "N·m": "Nm", "A·h": "Ah", "W·h": "Wh"}.get(unit, re.sub("^[Hh][Zz]$", "Hz", re.sub("^[oO]hms?$", "Ω", unit)))
    return scale ** n, unit + (f"^{n}" if n != 1 else "")


def _value(text: str) -> tuple[float, float]:
    """(value, half of its last digit) of one number of a form that is good."""
    text = re.sub(rf"[,{THIN}]", "", text)
    m = re.fullmatch(rf"(?P<head>[\d.]+?)(?:[eE](?P<e>[+-]?\d+)|\s*[×xX*·]\s*10(?P<up>[{_UP}]+))?|10(?P<ten>[{_UP}]+)", text)
    lower = lambda s: int("".join("0123456789+-"[_UP.index(c)] for c in s))
    power = int(m["e"]) if m["e"] else lower(m["up"] or m["ten"]) if m["up"] or m["ten"] else 0
    head = m["head"] or "1"
    return float(head) * 10. ** power, .5 * 10. ** (power - len(head.partition(".")[2]))


def key(text: str, *, tilde: str = " ") -> str:
    """The same for two writings of one number that differ in TeX, spaces or dashes alone."""
    found = read(text, tilde=tilde)
    said = found.quantities[0].said if len(found.quantities) == 1 and not found.unclear else _show(printed(text, tilde=tilde))
    return re.sub(r"(?<=\d)-(?=[A-Za-zµΩ])", "", re.sub(r"\s+", "", said).replace("–", "-").replace("～", "-"))


def read(text: str, *, tilde: str = " ") -> Reading:
    """Every number of a line, each in one of the three lists."""
    line = _NAMES.sub("¤", printed(text, tilde=tilde))
    line = _BRACKET.sub(r"\1", line)
    out, rest, at = Reading(), [], 0
    while run := _LOOSE.search(line, at):
        start, before = run.start(), line[:run.start()]
        gap = re.compile(rf"[\s{THIN}]*-?[\s{THIN}]*").match(line, run.end())
        unit = _WHOLE_UNIT.match(line, gap.end()) or _WHOLE_UNIT.match(line, run.end())
        if unit is None and UNKNOWN in line[run.end():gap.end() + 1]:             # 5 \frac{V}{µs}
            rest.append(line[at:start])
            out.unclear.append(_show(line[start:]))
            break
        if unit is None:
            rest.append(line[at:run.end()])
            at = run.end()
            continue
        number = run[0]
        named = re.search(r"[A-Za-z]$", before) and not re.search(r"\d[A-Za-z]$", before)
        if named and (name := re.match(r"\d+(?:\.\d+)?,?\s+(?=[\d.])", number)):      # Q1 48 V: the 1 is part of a name
            rest.append(line[at:start])
            start, number, before = start + name.end(), number[name.end():], before + name[0]
            named = None
        else:
            rest.append(line[at:start])
        good = _GOOD.fullmatch(number)
        said = line[start:unit.end()]
        tail = re.match(r"[A-Za-z0-9.]*", line[unit.end():])[0] if re.match(r"\d", line[unit.end():]) else ""
        if tail and named and not re.search(r"\s", number):                          # TMS320F28335: a part number, no farads
            rest.append(line[start:unit.end() + len(tail)] + " ")
            at = unit.end() + len(tail)
            continue
        length = re.search(r"m$", unit[0]) and re.match(r"\s+[23](?![\d.])", line[unit.end():])      # 10 m 2 that was 10 m²
        if not tail and (length or not _ENDS.match(line, unit.end())):               # 5 V/(m·s), 3 kW h
            tail = re.match(r"\s*\S*(?:\s+\S+)?", line[unit.end():])[0]
        broken = (tail or re.search(rf"[{UNKNOWN}√⁄]\s?$|\d[A-Za-z]$", before)      # 4V7, \frac{1}{2} kW, 4k7 Ω
                  or re.match(r"0\d*,", number) or re.fullmatch(r"([1-9])\s*/\s*(?!\1\b)(?:[2-9]|[1-9]\d)", number) and int(number[0]) < int(number.partition("/")[2])      # 1/4 W: one number or two?
                  or UNKNOWN in line[start:unit.end() + 1])
        listed = re.search(r",\s", number) and re.search(r"[\w=]\s*$", before)      # Phase 3, 48 V: a name or a value?
        if not good or broken or listed:
            head = re.search(rf"[\w{UNKNOWN}√⁄]*\s?$", before)[0]
            rest[-1] = rest[-1][:len(rest[-1]) - len(head)] if head and rest[-1].endswith(head) else rest[-1]
            out.unclear.append(_show(head + said + tail))
        else:
            scale, name = _unit(unit)
            parts = re.findall(_NUMBER, good["numbers"])
            out.quantities.append(Quantity(_show(said), [tuple(v * scale for v in _value(n)) for n in parts], name, [_show(n) for n in parts]))
            if good["count"]:
                out.without_unit.append(good["count"] + " ×")
        at = unit.end() + len(tail)
        rest.append("¤ ")
    else:
        rest.append(line[at:])
    # what is left of the line, but for the numbers in names (Q1, TMS320F28335)
    out.without_unit += [w.rstrip(".,:/-") for w in re.findall(r"(?:(?<![\w.-])|(?<![A-Za-z])[AD]C)\d[\w.,:/-]*", "".join(rest))]
    return out


__all__ = ["Quantity", "Reading", "REWRITE", "key", "printed", "read"]
