"""One figure of a project in a borrowed drawing style: drawn, checked against the project, exported.

``drawing_style`` holds the look a model read off a reference picture; ``mode_sheet``, ``joint_sheet`` and
``key_waveforms`` draw; ``content_check`` reads the page back.  A figure that says anything else than the
project does is not written.
"""
from __future__ import annotations

from copy import deepcopy
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
import shutil

from . import content_check, drawing_style as ds
from .geometry import has_wide
from .mode_sheet import Sheet, SheetError, bare
from .picture_style import safe_source

FORMAT = "circuit-drawer.style-figure/1"
FOLDER = "style-figures"
FIGURES = {"modes": "工作模态图", "system": "主电路加控制图", "waves": "示意波形图"}
CONTENT = {
    "modes": {"modes", "titles", "nodes", "commutation", "record", "spans"},
    "system": {"frames", "arrangement", "flows", "control", "circuit"},
    "waves": {"panels", "rows", "period", "instants", "spans", "intervals"},
}
FORMATS = ("pdf", "svg", "png", "tex")
# What TeX says when a face is not installed; the bundled Windows set has Times and Computer Modern only.
NO_FONT = re.compile(r"sfmath\.sty|helvet\.sty|courier\.sty|Font \S+=\S+ .*not loadable|\.tfm|phv|pcr|mktexpk|mktextfm", re.I)


# ---- the records of a waveform figure ----------------------------------------------------------------------
def _values(table: dict) -> dict:
    out = {}
    for part, cfg in ((table.get("simulation") or {}).get("components") or {}).items():
        for key, value in (cfg.items() if isinstance(cfg, dict) else ()):
            out[f"{part}.{key}"] = value
    return out


def _same(a, b) -> bool:
    """One value, whatever way it is written: 50n is 5e-8."""
    from .spice import number
    if a == b:
        return True
    try:
        return a is not None and b is not None and math.isclose(number(a, "value"), number(b, "value"), rel_tol=1e-9)
    except (ValueError, TypeError):
        return str(a) == str(b)


def _settings(table: dict) -> dict:
    """{field: value} of the closed loop outside the control table: set-points, dead times, driven switches, protections."""
    out = {}

    def leaves(value, where):
        if isinstance(value, dict):
            for k, v in value.items():
                if k not in ("sense_labels", "note"):
                    leaves(v, f"{where}.{k}")
        elif isinstance(value, list) and any(isinstance(v, dict) for v in value):
            for i, v in enumerate(value):
                leaves(v, f"{where}.{(v.get('name') if isinstance(v, dict) else None) or i}")
        else:
            out[where] = value
    for key in ("inputs", "outputs", "protection"):
        leaves((table.get("closed_loop") or {}).get(key), key)
    return {k: v for k, v in out.items() if v is not None}


def _bindings(table: dict) -> dict[str, tuple]:
    """{channel: what it measures}: the part, or for a voltage the two nodes, whichever of their pins is named."""
    nets, nodes = content_check.read_nets(_plain(table)), {}
    for pin, net in nets.items():
        nodes.setdefault(net, set()).add(pin)
    node = lambda pin: frozenset(nodes.get(nets.get(pin), {pin}))
    return {p.get("name"): (p.get("kind"), *(node(p.get(k)) for k in ("positive", "negative")), *(p.get(k) for k in ("element", "winding", "quantity", "signal")))
            for p in (table.get("simulation") or {}).get("probes") or [] if isinstance(p, dict)}


def _measures(table: dict, name: str) -> str:
    p = next((p for p in (table.get("simulation") or {}).get("probes") or [] if isinstance(p, dict) and p.get("name") == name), {})
    return f"{p.get('positive')} 对 {p.get('negative')}" if p.get("kind") == "voltage" else " ".join(
        str(p[k]) for k in ("element", "winding", "quantity", "signal") if p.get(k))


def _moved(project: dict, ran: dict, header: list[str]) -> dict[str, str]:
    """{column of the record: why the project's channel of that name is something else}.

    A column is the name its probe had in the run and its unit (``i_L1_A``), and a channel is found by either.  So what
    counts is what the run's own probe of the column measured: two channels renamed ``i_L2_A`` and ``i_L1_A`` across the
    parts take each other's column although no name was kept."""
    now, then, out = _bindings(project), _bindings(ran), {}
    for column in header:
        name = column.rsplit("_", 1)[0]
        for n in now:
            if n not in (column, name) or name in then and now[n] == then[name]:
                continue
            was = f"量的是 {_measures(ran, name)}" if name in then else "不是当时的测量通道"
            out[column] = f"{n} 现在量 {_measures(project, n)}，记录里{'' if n == name else f'这一列（{column}）'}{was}"
    return out


def _still_measured(record: dict, columns: list[str]) -> None:
    """Refuses a figure that uses a channel of the record which has gone to another part since the run."""
    if gone := [record["moved"][c] for c in columns if c in record["moved"]]:
        raise SheetError(f"{record['path']} 里的通道和当前工程量的不是同一处：{'；'.join(gone[:4])}。重新仿真，或把测量通道改回来")


def same_circuit(project: dict, path: Path, root: Path, profile: str = "ieee-single", base_dir=None) -> dict:
    """Which run a record is from, and in which values its circuit differs; refuses another wiring.

    ``moved``: columns of the record that the project's channel of that name no longer measures (``_moved``).
    ``doubt``: why the controllers could not be compared; one in a file of its own may have changed since the run."""
    from . import design_match
    from .waveform_publish import PublishError, circuit_of
    try:
        origin = circuit_of(path, root)
    except PublishError:
        raise SheetError(f"{path.name} 旁边没有本工具留下的电路，不能证明它是这个工程的仿真记录；"
                         "外部数据和实测数据请用编辑器导入后按普通波形图导出") from None
    ran = origin["table"]
    result = content_check.Result()
    content_check.wiring(result, _plain(project), _plain(ran), {})
    if result.problems:
        raise SheetError(f"{path.name} 是另一份电路的记录，和当前工程不同：{'；'.join(result.problems[:2])}")
    mine, theirs = _values(project), _values(ran)
    differs = [{"what": k, "project": mine.get(k), "record": theirs.get(k)} for k in sorted(set(mine) | set(theirs))
               if not _same(mine.get(k), theirs.get(k))]
    mine, theirs = _settings(project), _settings(ran)
    differs += [{"what": k, "project": mine.get(k), "record": theirs.get(k)} for k in dict.fromkeys([*mine, *theirs])
                if not _same(mine.get(k), theirs.get(k))]
    with path.open(encoding="utf-8-sig") as stream:
        moved = _moved(project, ran, [c.strip() for c in stream.readline().split(",")])
    doubt, kept = None, path.parent.parent if (origin["case"] or {}).get("half_step") else path.parent
    said = lambda v: v if v is None or isinstance(v, (str, int, float)) else json.dumps(v, ensure_ascii=False, default=str)
    try:
        differs += [{"what": d.where.removeprefix("closed_loop."), "project": said(d.ours), "record": said(d.theirs)}
                    for d in design_match.control_changes(project, ran, profile, Path(base_dir or root), kept)]
    except design_match.Unreadable as exc:
        doubt = f"不能核对控制图和当前工程是否相同：{exc}"
    return {"from": origin["origin"], **({"case": origin["case"]} if origin["case"] else {}), "differs": differs, "moved": moved,
            **({"doubt": doubt} if doubt else {})}


def _plain(table: dict) -> dict:
    return {k: v for k, v in table.items() if k in ("name", "elements", "wires", "hops", "netlist")}


# ---- drawing -------------------------------------------------------------------------------------------------
def _checked(raw, kind, where):
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not all(isinstance(k, str) and isinstance(v, kind) for k, v in raw.items()):
        raise SheetError(f"{where} 须为对象")
    return raw


def _draw(table: dict, figure: str, style: dict, content: dict, lang: str | None, open_record, mark: str) -> tuple[Sheet, content_check.Result]:
    result = content_check.Result()
    if figure == "modes":
        from . import mode_sheet
        titles, nodes = _checked(content.get("titles"), str, "titles"), _checked(content.get("nodes"), str, "nodes")
        spans = _checked(content.get("spans"), list, "spans")
        if bool(spans) != bool(content.get("record")):
            raise SheetError("和仿真核对电流方向要同时给 record（波形文件）和 spans（每个模态的起止秒数）")
        sheet = mode_sheet.draw(table, style, modes=content.get("modes"), titles=titles, nodes=nodes,
                                commutation=content.get("commutation", False), lang=lang, mark=mark)
        project = bare(table)
        content_check.wiring(result, project, sheet.trace["drawn"], sheet.trace["added"])
        content_check.modes(result, project, sheet.trace)
        if spans:
            sheet.notes += _simulated(result, table, sheet, content["record"], spans, open_record)
            if mark:
                sheet.notes.append(f"电流方向是和快速筛查的记录核对的，图下印了“{mark}”")
        elif not all(isinstance(m.get("source"), dict) for m in table["modes"]):
            sheet.notes.append("模态是写在工程里的回路，没有和仿真核对电流方向；给出 record 和 spans 就会核对")
    elif figure == "system":
        from . import joint_sheet
        frames = content.get("frames")
        frames = frames if isinstance(frames, list) else _checked(frames, str, "frames")
        control, flows = content.get("control", True), content.get("flows")
        if type(control) is not bool:
            raise SheetError("content.control 写 true 或 false；false 只画主电路")
        if not control and content.get("arrangement") is not None:
            raise SheetError("control: false 只画主电路，不能同时写 arrangement；要拉开主电路就写 content.circuit: {open: [...]}")
        if control and content.get("circuit") is not None:
            raise SheetError("content.circuit 只在 control: false 时用；主电路和控制合成一张图时写在 arrangement.circuit 里")
        if not control:
            sheet = joint_sheet.draw_circuit(table, style, lang=lang, frames=frames, flows=flows, circuit=content.get("circuit"))
        elif content.get("arrangement") is not None:
            from . import whole_sheet
            sheet = whole_sheet.draw(table, style, content["arrangement"], lang=lang, frames=frames, flows=flows)
        else:
            sheet = joint_sheet.draw(table, style, lang=lang, frames=frames, flows=flows)
        content_check.wiring(result, bare(table), sheet.trace["drawn"], sheet.trace.get("added") or {})
        if sheet.trace["groups"]:
            content_check.frames(result, sheet.trace)
        if control:
            (content_check.composed if "drivers" in sheet.trace else content_check.controller)(result, table, sheet.trace)
            content_check.sensors(result, table, sheet.trace)
            sheet.notes += joint_sheet.references(table, [n for n, s in sheet.trace["signals"].items() if s.sensor])
    else:
        from . import key_waveforms
        sheet = key_waveforms.draw(content, style, open_record=open_record, lang=lang or "en", mark=mark)
        content_check.curves(result, sheet.trace)
    if result.problems:
        raise SheetError("画出来的内容和工程对不上，没有导出：" + "；".join(result.problems[:4]))
    return sheet, result


def _canvas(table: dict, style: dict, content: dict, lang: str | None) -> dict:
    """What there is to arrange and where the circuit stands; nothing is written."""
    from . import whole_sheet
    asked = content["arrangement"] if isinstance(content["arrangement"], dict) else {}
    if strange := sorted(set(asked) - {"measure", "circuit", "texts"}):
        raise SheetError(f"量尺寸时 arrangement 只写 measure、circuit 和 texts，{'、'.join(strange)} 留到正式画图时写")
    frames = content.get("frames")
    return whole_sheet.measure(table, style, lang=lang, frames=frames if isinstance(frames, list) else _checked(frames, str, "frames"),
                               circuit=asked.get("circuit"), texts=asked.get("texts"))


def _simulated(result, table, sheet, record, spans, open_record) -> list[str]:
    from .key_waveforms import read
    from .spec_run import Wave
    names = {str(p["mode"].get("name")) for p in sheet.trace["panels"]}
    if unknown := sorted(set(spans) - names):
        raise SheetError(f"spans 里的 {'、'.join(unknown)} 不是图上的模态")
    for name, s in spans.items():
        if len(s) != 2 or not all(type(t) in (int, float) for t in s) or not s[0] < s[1]:
            raise SheetError(f"spans 里 {name} 写 [起点, 终点]（秒）")
    probes = (table.get("simulation") or {}).get("probes", [])
    wanted = [p["name"] for p in probes if p.get("kind") in ("current", "drive")]
    if not any(p.get("kind") == "current" for p in probes):
        raise SheetError("工程没有电流测量通道，不能和仿真核对电流方向")
    path = open_record(record)
    with path.open(encoding="utf-8-sig") as stream:
        header = [c.strip() for c in stream.readline().split(",")]
    found = {}
    for name in wanted:
        try:
            found[name] = Wave.resolve(header, name)
        except ValueError:
            continue
    open_record(record, found.values())         # a direction is confirmed only by the current of that very part
    window = [min(s[0] for s in spans.values()), max(s[1] for s in spans.values())]
    rec = read(path, list(found), window)
    rec.data = {name: rec.data[column] for name, column in found.items()}
    return content_check.simulated(result, table, sheet.trace, rec, spans)


def _fresh_modes(table: dict, profile: str, base_dir) -> None:
    """Modes the tool recognised belong to the circuit they were recognised on."""
    from .auto_modes import source_status
    from .layout import Layout
    if not any(isinstance(m, dict) and isinstance(m.get("source"), dict) for m in table.get("modes") or []):
        return
    status = source_status(Layout.from_dict(table), profile, base_dir)
    if status["stale_modes"] and status.get("reason"):
        raise SheetError(f"不能核对模态是不是当前电路的：按 {getattr(profile, 'name', profile)} 栏宽检查电路没有通过（{status['reason'].splitlines()[-1]}）。"
                         "调用时写识别模态时用的 profile，例如 ieee-double")
    if status["stale_modes"]:
        names = [str(table["modes"][i].get("name", i + 1)) for i in status["stale_modes"]]
        raise SheetError(f"模态 {'、'.join(names)} 是电路或仿真参数改动之前识别的，先用 identify_modes 重新识别")


def _bare_keys(node):
    """Some clients send a key with a dot in it together with its quotes: '"sm1.duty"' for sm1.duty."""
    if isinstance(node, dict):
        return {k[1:-1] if isinstance(k, str) and len(k) > 2 and k[0] == k[-1] in "\"'`" else k: _bare_keys(v) for k, v in node.items()}
    return [_bare_keys(v) for v in node] if isinstance(node, list) else node


def make(table: dict, figure: str, style: dict, content: dict, *, root: Path, output: Path, name: str, open_record,
         formats=None, language: str | None = None, profile: str = "ieee-single", base_dir=None, revision: str = "",
         connections: dict | None = None) -> dict:
    """Draw, check, compile and write the figure with its style table and receipt."""
    from . import screen_mark
    from .compile import CompileError, build
    if figure not in FIGURES:
        raise SheetError(f"figure 可选 {'、'.join(f'{k}（{v}）' for k, v in FIGURES.items())}")
    if not isinstance(name, str) or not re.fullmatch(r"[\w-]{1,60}", name):
        raise SheetError("name 是文件名：1～60 个文字、数字、下划线或连字符")
    formats = list(dict.fromkeys(formats or ["pdf", "svg", "png"]))
    if any(f not in FORMATS for f in formats):
        raise SheetError(f"formats 可选 {'、'.join(FORMATS)}")
    content = _bare_keys(content)
    if not isinstance(content, dict) or set(content) - CONTENT[figure]:
        extra = sorted(set(content) - CONTENT[figure]) if isinstance(content, dict) else ["content"]
        raise SheetError(f"{FIGURES[figure]} 的 content 没有 {'、'.join(extra)}；可用 {'、'.join(sorted(CONTENT[figure]))}")
    full = ds.load(style)
    full["source"] = safe_source(full["source"])
    wanted = content.get("arrangement") if figure == "system" else None
    if wanted == "measure" or isinstance(wanted, dict) and "measure" in wanted:
        from .arrangement_guide import EXAMPLE, RULES
        return {"figure": figure, "canvas": _canvas(deepcopy(table), full, content, language),
                "how_to_arrange": RULES, "example_of_another_circuit": EXAMPLE}
    own = ds.given(style)
    records, opened, screening = [], {}, None

    def take(raw: str, columns=()) -> Path:
        """The record; with ``columns``, those are read for what the project measures there now."""
        nonlocal screening
        if raw in opened:
            _still_measured(next(r for r in records if r["asked"] == raw), columns)
            return opened[raw]
        path = open_record(raw)
        if path.suffix.lower() != ".csv" or not path.is_file():
            raise SheetError(f"{raw} 不是工作目录里的仿真记录 CSV")
        origin = same_circuit(table, path, root, profile, base_dir)
        if screen_mark.owns(path):
            screening = screen_mark.home(path) or path.parent
        records.append({"path": path.resolve().relative_to(root.resolve()).as_posix(), "bytes": path.stat().st_size,
                        "file": path, "asked": raw, **origin})
        opened[raw] = path
        return path
    if figure == "modes":
        _fresh_modes(table, profile, base_dir)
    # every record is opened before the folder is chosen and the page is drawn: a screening decides both
    asked = [content.get("record")] if figure == "modes" and content.get("spans") else \
        [i.get("record") for i in content["panels"] if isinstance(i, dict)] if figure == "waves" and isinstance(content.get("panels"), list) else []
    for raw in asked:
        if isinstance(raw, str):
            take(raw)
    mark = screen_mark.UNACCEPTED if screening else ""
    out_root = (screening or output) / FOLDER
    folder, n = out_root / name, 1
    while folder.exists():
        n += 1
        folder = out_root / f"{name}-{n}"
    folder.mkdir(parents=True)
    try:
        notes = []
        while True:
            sheet, checked = _draw(deepcopy(table), figure, full, content, language, take, mark)
            by_name = {r["asked"]: r for r in records}
            for p, r in zip(content["panels"], sheet.trace["records"]) if figure == "waves" else []:
                _still_measured(by_name[p["record"]], list(r["data"]))
            try:
                made = build(sheet.tex, folder, name, tuple(formats), 600)
                break
            except CompileError as exc:
                if full["text"]["family"] == "times" or not NO_FONT.search(str(exc)):
                    raise
                notes.append(f"这台电脑的 LaTeX 没有 {full['text']['family']} 字体，改用 Times 重排")
                full["text"]["family"] = "times"
        for r in records:
            r["sha256"] = _sha(r.pop("file"))
            del r["asked"]
            if not r["moved"]:
                del r["moved"]
            # start values fade out of a settled record; the others say which operating point it is
            said = [f"{d['what']} = {d['record']}（工程 {d['project']}）" for d in r["differs"] if not d["what"].endswith(".initial")]
            if said:
                notes.append(f"{r['path']} 仿真时和当前工程不同：{'、'.join(said[:8])}{'等' if len(said) > 8 else ''}")
            if r.get("doubt"):
                notes.append(f"{r['path']} {r['doubt']}")
        data = _period_data(sheet, folder, name, bool(screening), records) if figure == "waves" else []
        (folder / f"{name}.style.json").write_text(json.dumps(full, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        # the circuit this figure shows, for whoever puts it into a paper later: it must still be the circuit of the paper
        (folder / f"{name}.circuit.json").write_text(json.dumps(table, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        receipt = {"format": FORMAT, "figure": figure, "content": content, "circuit_revision": revision, "circuit": f"{name}.circuit.json",
                   "width_cm": full["waves" if figure == "waves" else "sheet"]["width_cm"],
                   "style": f"{name}.style.json", "style_fields_set": own,
                   "reference": {"name": full["name"], "source": full["source"],
                                 "note": "程序自带的画法，没有用样图" if full["name"] == ds.HOUSE else "样图只提供画法；电路、控制、数值和曲线取自工程"},
                   "checks": checked.checks, "evidence": sheet.evidence, **({"records": records} if records else {}),
                   **({"data": data} if data else {}), **({"connections": connections} if connections else {}),
                   "notes": notes + sheet.notes, "files": {k: Path(v).name for k, v in made.items()},
                   "sha256": {k: _sha(Path(v)) for k, v in made.items()},
                   "chinese": has_wide(re.sub(r"(?m)^%.*$", "", sheet.tex))}
        if screening:
            receipt["acceptance"] = {"status": "未验收", "printed": screen_mark.UNACCEPTED}
        path = folder / f"{name}.receipt.json"
        path.write_text(json.dumps(receipt, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        if screening:
            screen_mark.mark(folder)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return {"figure": figure, "folder": str(folder), "files": {k: str(v) for k, v in made.items()}, "receipt": str(path),
            "style": str(folder / f"{name}.style.json"), "checks": checked.checks, "evidence": sheet.evidence,
            "notes": notes + sheet.notes, **({"records": records} if records else {}),
            **({"acceptance": receipt["acceptance"]} if screening else {}), **({"connections": connections} if connections else {})}


def _sha(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            sha.update(block)
    return sha.hexdigest()


def _period_data(sheet: Sheet, folder: Path, name: str, screening: bool, records: list[dict]) -> list[str]:
    """The samples every panel was drawn from, one file each, so the curves can be drawn again."""
    from . import screen_mark
    out = []
    for k, rec in enumerate(sheet.trace["records"], 1):
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(["time_s", *rec["data"]])
        for i, t in enumerate(rec["t"]):
            writer.writerow([repr(float(t)), *(repr(float(v[i])) for v in rec["data"].values())])
        raw = buffer.getvalue().encode()
        sha = hashlib.sha256(raw).hexdigest()
        target = folder / (screen_mark.snapshot_name(f"{name}_{k}", sha) if screening else f"{name}_{k}_{sha[:16]}.csv")
        target.write_bytes(raw)
        if screening:
            parent = next(r["sha256"] for r in records if Path(r["path"]).name == rec["name"])
            screen_mark.write_origin(target, screen_mark.origin(sha, [float(rec["t"][0]), float(rec["t"][-1])], parent))
        out.append(target.name)
    return out


__all__ = ["CONTENT", "FIGURES", "FOLDER", "make", "same_circuit"]
