"""Prose of a paper draft: what an author or a model may write into it, made safe for LaTeX.

The text is ordinary LaTeX with maths, ``\\cite``, ``\\ref`` and ``\\val{key}`` for a number of the
project.  Only the commands and environments listed here are taken, and a number with a
unit that is neither ``\\val`` nor equal to one of the project's numbers is set in orange, so the
author sees at a glance what nobody has stated a source for.
"""
from __future__ import annotations

import re

from .geometry import has_wide

# The commands a passage may use: a list of what is allowed, since no list of what is dangerous is complete.
TEXT_COMMANDS = set("emph textbf textit textrm textsf texttt textsc textsuperscript textsubscript textmu textohm textdegree "
                    "cite ref eqref label val footnote item begin end par noindent ldots dots quad qquad".split())
MATH_COMMANDS = set(
    "alpha beta gamma delta epsilon varepsilon zeta eta theta vartheta iota kappa lambda mu nu xi pi varpi rho varrho sigma "
    "varsigma tau upsilon phi varphi chi psi omega Gamma Delta Theta Lambda Xi Pi Sigma Upsilon Phi Psi Omega "
    "frac dfrac tfrac binom sqrt sum prod int iint oint lim partial nabla infty cdot times div pm mp ast star circ prime dagger "
    "leq geq le ge neq ne approx equiv sim simeq cong propto ll gg to gets rightarrow leftarrow Rightarrow Leftarrow leftrightarrow "
    "Leftrightarrow mapsto longrightarrow in notin subset subseteq cup cap setminus forall exists neg land lor oplus otimes "
    "mathrm mathbf mathit mathsf mathtt mathcal boldsymbol text operatorname hat bar vec dot ddot tilde widehat widetilde overline "
    "underline underbrace overbrace overset underset left right big Big bigg Bigg bigl bigr Bigl Bigr biggl biggr Biggl Biggr "
    "sin cos tan cot arcsin arccos arctan sinh cosh tanh exp log ln max min sup inf arg det angle parallel perp mid vert Vert "
    "lvert rvert lVert rVert lfloor rfloor lceil rceil langle rangle cdots vdots ddots nonumber notag tag displaystyle textstyle "
    "scriptstyle Re Im ell hbar imath jmath limits nolimits substack middle".split())
BIB_COMMANDS = set("url textendash textemdash textquotesingle textquoteright textquoteleft o O l L i j ss ae AE oe OE aa AA c v u H k r d b t "
                   "textless textgreater textregistered texttrademark newblock relax".split())          # accents and letters of names, on top of the two lists above
SYMBOLS = set("\\%&_#$ {}()[],;:!/-|\n\t'`\"^~=.")       # \% \, \( \" ...
_COMMAND = re.compile(r"\\([A-Za-z@]+|.|\n|$)", re.S)
KEYED = ("val", "cite", "ref", "eqref", "label")             # their argument is a key, not text
_KEYS = re.compile(r"[A-Za-z0-9_:.,\-+/ ]+")
ENVIRONMENTS = {"equation", "equation*", "align", "align*", "itemize", "enumerate", "cases", "aligned", "bmatrix", "pmatrix"}
UNICODE = {"→": r"$\rightarrow$", "↔": r"$\leftrightarrow$", "Ω": r"$\Omega$", "Ω": r"$\Omega$", "μ": r"$\mu$", "µ": r"$\mu$",
           "×": r"$\times$", "±": r"$\pm$", "≤": r"$\leq$", "≥": r"$\geq$", "°": r"$^\circ$", "≈": r"$\approx$", "−": "$-$",
           "–": "--", "—": "---", "“": "``", "”": "''", "‘": "`", "’": "'", "…": r"\ldots{}", "\u00a0": "~", "～": "--", "·": r"$\cdot$"}
# One symbol between dollars belongs to the number beside it, not to a formula: $-$12 V, 1.5 $\\mu$H, 25 $^\\circ$C.
SINGLE = {"$-$": "−", "$+$": "+", r"$\pm$": "±", r"$\mu$": "µ", r"$\Omega$": "Ω", r"$^\circ$": "°", r"$^{\circ}$": "°"}
_MATH = re.compile(r"(\\begin\{(equation|align)(\*?)\}.*?\\end\{\2\3\}|(?<!\\)\$[^$]+\$|\\\(.+?\\\)|\\\[.+?\\\])", re.S)
_REFERENCE = re.compile(r"(\\(?:val|cite|ref|eqref|label)(?:\[[^\]]*\])?\{[^{}]*\})")
UNIT = (r"(?:k|M|G|m|n|p|u|\$\\mu\$|\\textmu\s?)?(?:Hz|V|A|W|VA|F|H|s|T|\$\\Omega\$|\\textohm|ohms?)(?![A-Za-z])|\\%|percent\b|"
        r"(?:\$\^\\circ\$|\\textdegree\s?)(?:C)?|dB\b|K\b")
# A number with its exponent: 12, 1,200, 0.5, .5, 1.2e-3, 1.2x10-3, and 1.2\times10^{-3} where maths is written.
_DIGITS = r"(?:\d[\d,]*(?:\.\d+)?|\.\d+)(?:[eE][-+]?\d+|\s?x\s?10[-+]\d+)?"
_POWER = r"\s*\\(?:times|cdot)\s*10\s*\^\s*(?:\{\s*[-+]?\s*\d+\s*\}|\d)"
_SIGN = r"(?:\$[-+]\$|[-+])"
_GAP = r"(?:~|\s|-|\\,)?"                      # between a number and its unit
# A number with a unit, its sign and a range with it: 97.3\%, 12 V, $-$12 V, 36--60 V.  A hyphen after a word is no sign,
# the 3 of 1e-3 and 10-3 no number of its own, and the 1H of $S_{1H}$ no inductance.
_NUMBER = re.compile(rf"(?:(?<![\w.\\)\]-]){_SIGN}[~\s]?)?(?<![\w.\\])(?<!_{{)(?<!\d[-+])(?<!\d[eE][-+]){_DIGITS}"
                     rf"(?:[~\s]?(?:--?|\$\\pm\$)[~\s]?{_SIGN}?{_DIGITS})?{_GAP}(?:{UNIT})")
_INSIDE = re.compile(rf"(\\(?:emph|text[a-z]+)\{{(?:{_SIGN}[~\s]?)?{_DIGITS})\}}({_GAP}(?:{UNIT}))")
# a number that is a formula of its own, its unit in the text behind it: $1.2\times10^{-3}$ A
_ALONE = re.compile(rf"(?:\$|\\\()\s*[-+]?\s*{_DIGITS}(?:{_POWER})?\s*(?:\$|\\\))")
_BEHIND = re.compile(rf"{_GAP}(?:{UNIT})")
_SPLIT_POWER = re.compile(r"(\d[\d.]*)\s*(?:×|\$\s*\\times\s*\$)\s*10\s*\$\s*\^\s*(\{\s*[-+]?\s*\d+\s*\}|\d)\s*\$")
# "36 V - 60 V": what stands before a dash that is no sign
_DASHED = re.compile(rf"\d{_GAP}(?:{UNIT})?\s*$")


class DraftError(ValueError):
    """The draft cannot be made; the message names what to change."""


def to_tex(text: str) -> str:
    """Plain symbols of a reading or limit (``≤ 0.6%``, ``12 ± 0.12 V``) as TeX."""
    out = re.sub(r"(?<!\\)([%&#_])", r"\\\1", str(text))
    for symbol, tex in UNICODE.items():
        out = out.replace(symbol, tex)
    return out


def plain(text: str) -> str:
    """The words of a printed number without TeX spacing, to compare two of them."""
    out = re.sub(r"[\s~{}]|\\[,()]|\$|(?<=\d)-(?=[A-Za-z\\])", "", text).replace("--", "-").removeprefix("+")
    return re.sub(r"(?<=\d)[eE]\+?(?=-?\d)", "e", re.sub(r"(?<![\d.])\.(?=\d)", "0.", out))


def _stated(known: dict[str, str]) -> set[str]:
    """The numbers the project states, also those inside a longer text: ``15 +- 0.15 V`` states 15 V."""
    out = set()
    for text in known.values():
        out |= {plain(text), *(plain(found[0]) for found in _NUMBER.finditer(text))}
        for a, b, unit in re.findall(rf"({_SIGN}?{_DIGITS})[~\s]*(?:\$\\pm\$|--)[~\s]*({_SIGN}?{_DIGITS})[~\s]*({UNIT})", text):
            out |= {plain(a + unit), plain(b + unit)}
    return out


def citations(text: str) -> list[str]:
    return [key.strip() for keys in re.findall(r"\\cite(?:\[[^\]]*\])?\{([^{}]*)\}", text) for key in keys.split(",") if key.strip()]


def _balanced(text: str) -> bool:
    depth = 0
    for c in re.sub(r"\\[{}]", "", text):
        depth += (c == "{") - (c == "}")
        if depth < 0:
            return False
    return depth == 0


def _refused(text: str, allowed: set[str]) -> str | None:
    """The first command outside the allowed ones, or the first key that is no key."""
    for found in _COMMAND.finditer(text):
        name = found[1]
        if name not in (allowed if name[:1].isalpha() or name[:1] == "@" else SYMBOLS):
            return found[0]
    for found in re.finditer(rf"\\({'|'.join(KEYED)})(?![A-Za-z])(?:\[[^\]]*\])?(\{{[^{{}}]*\}})?", text):
        if found[2] is None or not _KEYS.fullmatch(found[2][1:-1]):
            return found[0]
    return None


def bibliography(text: str) -> str:
    """BibTeX entries as they are given; its fields are typeset, so the same commands are allowed there."""
    if re.search(r"@\s*preamble\b", text, re.I):
        raise DraftError("references 里不能用 @preamble：它会改写整篇稿子的命令")
    if "^^" in text or re.search(r"[\x00-\x08\x0b-\x1f]", text.replace("\r\n", "\n")):
        raise DraftError("references 里不能用 ^^ 转义或控制字符")
    if odd := _refused(text, TEXT_COMMANDS | MATH_COMMANDS | BIB_COMMANDS):
        raise DraftError(f"references 里不能用 {odd}：参考文献只收字母重音、公式和 \\url")
    return text


def prose(text, where: str, known: dict[str, str]) -> tuple[str, list[str]]:
    """(LaTeX of one passage, the numbers in it without a source). ``known``: {key: printed text}."""
    if not isinstance(text, str):
        raise DraftError(f"{where} 需为文字")
    if has_wide(text):
        raise DraftError(f"{where} 里有中文；IEEE 稿是英文，请写英文")
    if "^^" in text or re.search(r"[\x00-\x08\x0b-\x1f]", text.replace("\r\n", "\n")):
        raise DraftError(f"{where} 里不能用 ^^ 转义或控制字符")
    opened = re.findall(r"\\(begin|end)\{([^{}]*)\}", text)
    if len(opened) != len(re.findall(r"\\(?:begin|end)(?![A-Za-z])", text)):
        raise DraftError(f"{where} 的 \\begin、\\end 后面要紧跟环境名，如 \\begin{{equation}}")
    if odd := {name for _, name in opened} - ENVIRONMENTS:
        raise DraftError(f"{where} 里不能用 {'、'.join(sorted(odd))} 环境；可用 {'、'.join(sorted(ENVIRONMENTS))}")
    if odd := _refused(text, TEXT_COMMANDS | MATH_COMMANDS):
        raise DraftError(f"{where} 里不能用 {odd}：正文只收公式、\\cite、\\ref、\\val、\\footnote、列表和强调")
    if any(sum(kind == "begin" and n == name for kind, n in opened) != sum(kind == "end" and n == name for kind, n in opened)
           for _, name in opened) or not _balanced(text):
        raise DraftError(f"{where} 的花括号或 \\begin、\\end 不成对")
    if len(re.findall(r"(?<!\\)\$", text)) % 2:
        raise DraftError(f"{where} 的 $ 不成对")
    if unknown := [k for k in re.findall(r"\\val\{([^{}]*)\}", text) if k not in known]:
        raise DraftError(f"{where} 引用了没有的数值 {'、'.join(dict.fromkeys(unknown))}；可用的键见返回的 numbers")
    stated = _stated(known)
    loose: list[str] = []

    def mark(found):
        lead, said = "", found[0]
        if (dash := re.match(r"(?:\$-\$|-)[~\s]", said)) and _DASHED.search(found.string[:found.start()]):
            lead, said = dash[0], said[dash.end():]
        if plain(said) in stated:
            return found[0]
        loose.append(said)
        return rf"{lead}\unsourced{{{said}}}"

    text = _SPLIT_POWER.sub(r"$\1\\times10^\2$", text)
    text = _MATH.sub(lambda m: SINGLE.get(re.sub(r"\s", "", m[0]), m[0]), text)       # to_tex prints them as before
    out, at = [], 0
    for formula in [*_MATH.finditer(text), None]:
        words = text[at:formula.start() if formula else len(text)]
        for i, part in enumerate(_REFERENCE.split(words)):
            # the unit of an emphasised number goes inside with it, so both are marked: \emph{12} V
            out.append(part if i % 2 else _NUMBER.sub(mark, _INSIDE.sub(r"\1\2}", to_tex(part))))
        if formula:
            unit = _BEHIND.match(text, formula.end()) if _ALONE.fullmatch(formula[0]) else None
            at = unit.end() if unit else formula.end()
            shown = re.sub(r"(?<!\\)%", r"\\%", formula[0]) + (to_tex(unit[0]) if unit else "")
            if unit and plain(shown) not in stated:
                loose.append(shown)
                shown = rf"\unsourced{{{shown}}}"
            out.append(shown)
    return "".join(out).strip(), loose
