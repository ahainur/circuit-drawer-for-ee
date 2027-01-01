"""The main circuit as a figure of a paper: in one column wherever its lettering stays at 6 pt or more.

A sheet drawn for the page width is often too wide for a column as it stands.  Two things make it fit: its gaps are sized
for print (``spacing.tidy``: order and connections stay), and it is laid out on a wider sheet whose print is reduced, with
lettering of 8 down to 6 pt, the way the control figure is.  Only a circuit that is unreadable in one column, or far too high
there, takes the page.  The project itself is not changed."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

from .figure_style import paper_profile
from .paper_control import LETTERING_PT, LOWER, page
from .paper_figures import COLUMN_HIGH_CM, FILLED, one_column
from .profiles import Profile

BASE_PT = LETTERING_PT[0]


@dataclass
class Drawn:
    layout: object
    report: object
    profile: Profile
    factor: float
    wide: bool
    respaced: bool

    @property
    def size_cm(self) -> tuple[float, float]:
        from .validate import extent
        box = extent(self.layout, self.report.scale, self.profile)
        return (box.x1 - box.x0) * self.factor, (box.y1 - box.y0) * self.factor

    @property
    def lettering_pt(self) -> float:
        return self.profile.font_pt * self.factor

    @property
    def blemishes(self) -> int:
        return sum(i.level == "warning" for i in self.report.issues)

    def tex(self, path: Path) -> str:
        """The document of the figure at its printed size."""
        from .emit import emit
        tex = emit(self.layout, self.profile, self.report, base_dir=Path(path).parent)
        if self.factor == 1:
            return tex
        start, end = r"\begin{circuitikz}", r"\end{circuitikz}"
        head, body = tex.split(start, 1)
        body, tail = body.rsplit(end, 1)
        return f"{head}\\scalebox{{{self.factor:g}}}{{%\n{start}{body}{end}}}{tail}"


def _tries(raw: dict, width: str, factor: float):
    """The sheet as it is drawn, then with its gaps sized for this print; only those that pass the check."""
    from .layout import Layout
    from .mode_sheet import _tidied
    from .validate import check
    layout, prof = Layout.from_dict(raw), paper_profile(page(width, factor), raw)
    report = check(layout, prof)
    if report.ok:
        yield Drawn(layout, report, prof, factor, width == "ieee-double", False)
    if report.issues and (other := _tidied(raw, prof)[0]).changed and (report := check(other.layout, prof)).ok:
        yield Drawn(other.layout, report, prof, factor, width == "ieee-double", True)


def _one_column(raw: dict) -> Drawn | None:
    """The largest lettering at which nothing touches; else the drawing with the fewest blemishes."""
    if not any(_tries(raw, "ieee-single", LETTERING_PT[-1] / BASE_PT)):
        return None                     # not even with the smallest: the larger ones need more room still
    best = None
    for pt in LETTERING_PT:
        for made in _tries(raw, "ieee-single", pt / BASE_PT):
            if best is None or made.blemishes < best.blemishes:
                best = made
            if not best.blemishes:
                return best
    return best


def fit(raw: dict, columns: int | None = None) -> tuple[Drawn, str]:
    """(the main circuit laid out for a paper, why it is not in the ``columns`` asked for or "")."""
    raw = {k: v for k, v in raw.items() if k != "profile"}
    narrow, wide = _one_column(raw), None
    if narrow is None or columns == 2 or narrow.blemishes or narrow.size_cm[1] > COLUMN_HIGH_CM:
        wide = min(_tries(raw, "ieee-double", 1.0), key=lambda d: d.blemishes, default=None)
    if narrow is None:
        if wide is None:
            from .editor.figure_output import _document
            _document(raw, "ieee-double", Path("."), False)         # says what is wrong with the drawing
            raise ValueError("主电路图的坐标表有错误，先修好再出稿")
        return wide, "一栏放不下（字会小于 6 pt），仍占两栏" if columns == 1 else ""
    if wide is None or columns == 1:
        return narrow, ""
    if columns == 2:
        if wide.size_cm[0] >= FILLED * wide.profile.width_cm:
            return wide, ""
        return narrow, f"内容少，排成双栏只有 {wide.size_cm[0]:.1f} cm 宽，占不满，仍放在一栏里"
    fills = wide.size_cm[0] >= FILLED * wide.profile.width_cm
    lower = narrow.size_cm[1] > COLUMN_HIGH_CM and wide.size_cm[1] <= LOWER * narrow.size_cm[1]
    return (wide if lower or fills and wide.blemishes < narrow.blemishes else narrow), ""


def again(item: dict, folder: Path) -> Path | None:
    """The PDF of a main circuit of draw_in_style (``paper_figures.read``) that was drawn for the page, laid out once more for one
    column with the very style and content of its receipt; None where it is unreadable there."""
    from .compile import CompileError, build
    from .style_figure import _draw
    home, receipt = item["receipt"].parent, json.loads(item["receipt"].read_text(encoding="utf-8"))
    beside = lambda key: json.loads((home / Path(receipt[key]).name).read_text(encoding="utf-8"))
    try:
        table, style = beside("circuit"), beside("style")
        for pt in LETTERING_PT:
            style["sheet"]["width_cm"] = round(page("ieee-single", pt / BASE_PT).width_cm, 2)
            try:
                sheet, _ = _draw(table, "system", style, receipt["content"], "zh" if receipt.get("chinese") else "en", None, "")
                pdf = Path(build(sheet.tex, folder, "circuit", ("pdf",))["pdf"])
            except (ValueError, CompileError):          # no room for its frames or its parts at this width
                continue
            if one_column(pdf):
                return pdf
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None
