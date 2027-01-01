"""Run pdflatex and convert the PDF to SVG and PNG."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from subprocess import DEVNULL, TimeoutExpired

from .runtime import POPPLER_OFFLINE_FLAGS, find_tool, latex_environment, path_problem, poppler_environment

FORMATS = ("tex", "pdf", "svg", "png")
# Made only when asked for: an SVG whose words stay text (PowerPoint, Visio).
OPTIONAL_FORMATS = ("svg-text",)
ALL_FORMATS = FORMATS + OPTIONAL_FORMATS
FILE_SUFFIX = {"svg-text": "-text.svg"}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# A page takes the converter seconds.  Once, on Windows, a run stood still for over an hour with one left over (12-31).
CONVERT_SECONDS = 180


class CompileError(RuntimeError):
    pass


def have_latex() -> bool:
    return find_tool("pdflatex") is not None


def _compile(tex_file: Path) -> Path:
    with tex_file.open(encoding="utf-8") as stream:
        system_font = stream.readline().strip() == "% !TEX program = xelatex"
    engine = "xelatex" if system_font else "pdflatex"
    executable = find_tool(engine)
    if executable is None:
        if system_font:
            raise CompileError("宋体与 Times New Roman 出图需要 XeLaTeX、xeCJK 和这两款本机字体。可在绘图区字体中选择期刊默认。")
        raise CompileError("pdflatex not found; install TeX Live with circuitikz")
    run = subprocess.run([executable, "-interaction=nonstopmode", "-halt-on-error", tex_file.name],
                         cwd=tex_file.parent, env=latex_environment(executable), capture_output=True,
                         text=True, errors="replace", creationflags=_NO_WINDOW)
    if run.returncode != 0:
        log_file = tex_file.with_suffix(".log")
        log = log_file.read_text(encoding="utf-8", errors="replace") if log_file.exists() else run.stdout
        lines = log.splitlines()
        errors = ["\n".join(lines[i:i + 6]) for i, line in enumerate(lines) if line.startswith("!")]
        problem = path_problem()
        raise CompileError(engine + " failed:\n" + (problem + "\n" if problem else "")
                           + "\n".join(errors[:3] or [(log + run.stderr)[-800:]]))
    return tex_file.with_suffix(".pdf")


def convert_pdf(pdf: Path, target: Path, png_dpi: int = 600, *, editable_text: bool = False) -> None:
    """Poppler on Windows needs ASCII arguments even when the working directory is Unicode.

    ``editable_text`` (SVG only) keeps the words as <text> instead of outlines,
    see svg_text.py; the drawing is then kept at the PDF's exact scale."""
    if target.suffix not in (".svg", ".png"):
        raise ValueError("PDF conversion requires an .svg or .png target")
    if editable_text and target.suffix != ".svg":
        raise ValueError("editable text needs an .svg target")
    executable = find_tool("pdftocairo")
    if executable is None:
        raise CompileError("pdftocairo not found (install poppler-utils)")
    env = poppler_environment(executable)
    # The offline MiKTeX subset includes the converter and its DLLs, without maintenance tools.
    flags = POPPLER_OFFLINE_FLAGS if env else ()
    with tempfile.TemporaryDirectory() as tmp:
        tmpd = Path(tmp)
        shutil.copyfile(pdf, tmpd / "input.pdf")
        # Without -noshrink pdftocairo scales an SVG page by about 0.995; the
        # text layer is placed in the PDF's own points, so it needs scale 1.
        args = ["-svg", *(["-noshrink"] if editable_text else []), "input.pdf", "output.svg"] \
            if target.suffix == ".svg" else ["-png", "-singlefile", "-r", str(png_dpi), "input.pdf", "output"]
        for again in (True, False):
            try:
                run = subprocess.run([executable, *flags, *args], cwd=tmpd, env=env, capture_output=True,
                                     stdin=DEVNULL, creationflags=_NO_WINDOW, timeout=CONVERT_SECONDS)
                break
            except TimeoutExpired as exc:          # run() has ended the converter
                if not again:
                    raise CompileError(f"PDF 转 {target.suffix[1:].upper()} 时转换程序 pdftocairo 没有响应："
                                       f"等了 {CONVERT_SECONDS} 秒，重试一次仍是这样。请再导出一次；"
                                       "还不行就先只导出 PDF。") from exc
        if run.returncode != 0:
            problem = path_problem()
            raise CompileError("pdftocairo failed: " + (problem + "\n" if problem else "")
                               + run.stderr.decode(errors="replace")[-800:])
        converted = tmpd / f"output{target.suffix}"
        if target.suffix == ".svg":
            # Some Cairo builds emit PDF points without units, which SVG interprets as CSS pixels.
            def physical_size(root):
                return re.sub(rb'(\s(?:width|height)="[0-9.eE+-]+)"', rb'\1pt"', root[0])

            svg = converted.read_bytes()
            if editable_text:
                from .svg_text import TextLayerError, editable
                try:
                    svg = editable(svg, tmpd / "input.pdf")
                except TextLayerError as exc:
                    raise CompileError(str(exc)) from exc
            target.write_bytes(re.sub(rb"<svg\b[^>]*>", physical_size, svg, count=1))
        else:
            shutil.copyfile(converted, target)


def _export_pdf(pdf: Path, out_dir: Path, stem: str,
                formats: tuple[str, ...], png_dpi: int) -> dict[str, Path]:
    staged = {}
    for fmt in ("pdf", "svg", "svg-text", "png"):
        if fmt in formats:
            staged[fmt] = pdf.with_name(pdf.stem + FILE_SUFFIX.get(fmt, f".{fmt}"))
            if fmt != "pdf":
                convert_pdf(pdf, staged[fmt], png_dpi, editable_text=fmt == "svg-text")
    made = {}
    for fmt, source in staged.items():
        target = out_dir / f"{stem}{FILE_SUFFIX.get(fmt, f'.{fmt}')}"
        shutil.copyfile(source, target)
        made[fmt] = target
    return made


# Greek letters as people type them into a label (ω_m, Δi, θ): without a declaration pdfLaTeX stops at them.
GREEK = {symbol: "\\" + name for symbol, name in zip(
    "αβγδεζηθκλνξπρστυφχψωΓΔΘΛΞΠΣΦΨ",
    ("alpha beta gamma delta varepsilon zeta eta theta kappa lambda nu xi pi rho sigma tau upsilon varphi chi psi omega "
     "Gamma Delta Theta Lambda Xi Pi Sigma Phi Psi").split())}


def build(tex: str, out_dir: Path, stem: str,
          formats: tuple[str, ...] = FORMATS, png_dpi: int = 600, *, log_path: Path | None = None) -> dict[str, Path]:
    from . import screen_mark
    from .figure_images import unpack_tex
    from .waveform_insets import print_fonts
    tex = print_fonts(tex)
    tex, assets = unpack_tex(tex)
    if not tex.startswith("% !TEX program = xelatex"):
        # Use maths glyphs available in the offline pdfTeX bundle.
        symbols = {"→": r"\rightarrow", "Ω": r"\Omega", "μ": r"\mu"}
        if r"\begin{CJK" not in tex:           # a page with Chinese takes its other Greek letters from the Chinese font
            symbols |= GREEK
        declarations = [rf"\DeclareUnicodeCharacter{{{ord(symbol):04X}}}{{\ensuremath{{{command}}}}}"
                        for symbol, command in symbols.items() if symbol in tex]
        if declarations:
            tex = tex.replace(r"\begin{document}", "\n".join([*declarations, r"\begin{document}"]), 1)
    looked = screen_mark.UNACCEPTED in tex or any(screen_mark.TOKEN in data for data in assets.values())
    if looked and screen_mark.UNACCEPTED not in tex:    # an embedded picture brings its origin along
        tex += f"% {screen_mark.TOKEN.decode()}\n"
    out_dir.mkdir(parents=True, exist_ok=True)
    made: dict[str, Path] = {}
    if "tex" in formats:
        for name, data in assets.items():
            asset = out_dir / name
            asset.write_bytes(data)
            made[name] = asset
        tex_path = out_dir / f"{stem}.tex"
        tex_path.write_text(tex, encoding="utf-8")
        made["tex"] = tex_path
    if not set(formats) - {"tex"}:
        return made
    with tempfile.TemporaryDirectory() as tmp:
        tmpd = Path(tmp)
        for name, data in assets.items():
            (tmpd / name).write_bytes(data)
        (tmpd / "fig.tex").write_text(tex, encoding="utf-8")
        pdf = _compile(tmpd / "fig.tex")
        if log_path is not None:
            shutil.copyfile(pdf.with_suffix(".log"), log_path)
        figures = _export_pdf(pdf, out_dir, stem, formats, png_dpi)
        if looked:                                      # drawn from a quick screening: every file says so itself
            for path in figures.values():
                screen_mark.stamp(path)
        made.update(figures)
    return made


def _panel_label(index: int) -> str:
    label = ""
    number = index + 1
    while number:
        number, remainder = divmod(number - 1, 26)
        label = chr(ord("a") + remainder) + label
    return label


def build_sheet(pdfs: list[Path], captions: list[str], out_dir: Path, stem: str,
                formats: tuple[str, ...] = FORMATS, cols: int = 2, font_pt: float = 8.0,
                png_dpi: int = 300) -> dict[str, Path]:
    """All mode figures on one page, (a), (b), ... captions under each:
    an overview to check a set at a glance, or a figure* for a paper."""
    names = [f"m{i}.pdf" for i in range(len(pdfs))]
    cells = []
    for i, (name, cap) in enumerate(zip(names, captions)):
        cells.append(r"\begin{tabular}[t]{@{}c@{}}\includegraphics{" + name + r"}\\[2pt]"
                     + f"({_panel_label(i)}) {cap}" + r"\end{tabular}")
    rows = [" & ".join(cells[i:i + cols]) for i in range(0, len(cells), cols)]
    left = len(cells) % cols
    if left and len(cells) > cols:     # a last row with a gap is centred under the full ones
        rows[-1] = rf"\multicolumn{{{cols}}}{{c}}{{" + r"\hspace{2em}".join(cells[-left:]) + "}"
    from .geometry import has_wide
    cjk = any(map(has_wide, captions))
    tex = (r"\documentclass[border=2pt]{standalone}" "\n"
           r"\usepackage{mathptmx}\usepackage{graphicx}" "\n"
           + (r"\usepackage{CJKutf8}" "\n" if cjk else "")
           + r"\begin{document}" "\n" + (r"\begin{CJK}{UTF8}{gbsn}" "\n" if cjk else "") +
           rf"\fontsize{{{font_pt:g}}}{{{font_pt * 1.2:g}}}\selectfont" "\n"
           rf"\begin{{tabular}}{{@{{}}{'c' * cols}@{{}}}}" "\n"
           + " \\\\[10pt]\n".join(rows) + "\n"
           r"\end{tabular}" "\n" + (r"\end{CJK}" "\n" if cjk else "") + r"\end{document}" "\n")
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmpd = Path(tmp)
        for src, name in zip(pdfs, names):
            shutil.copy(src, tmpd / name)
        (tmpd / "sheet.tex").write_text(tex, encoding="utf-8")
        pdf = _compile(tmpd / "sheet.tex")
        return _export_pdf(pdf, out_dir, stem, formats, png_dpi)
