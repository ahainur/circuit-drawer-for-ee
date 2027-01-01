"""Generate a standalone MCU project from a checked controller and its board map."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..layout import Layout
from ..pipeline import LayoutRejected
from ..profiles import get_profile
from ..validate import check as check_circuit
from . import codegen
from .check import check
from .render import Rejected


def generate(control_path, map_path, out_dir, target="stm32g474", *, resolve=Path.resolve):
    from . import stm32g474

    if target != "stm32g474":
        raise ValueError("Supported firmware target: stm32g474")
    control_path, map_path = Path(control_path).resolve(), Path(map_path).resolve()
    raw = json.loads(control_path.read_text(encoding="utf-8-sig"))
    mapping = json.loads(map_path.read_text(encoding="utf-8-sig"))
    if not isinstance(mapping, dict) or not isinstance(mapping.get("circuit"), str):
        raise ValueError("firmware map requires a circuit filename")
    circuit_path = resolve(map_path.parent / mapping["circuit"])
    circuit = json.loads(circuit_path.read_text(encoding="utf-8-sig"))
    circuit_report = check_circuit(Layout.from_dict(circuit), get_profile(circuit.get("profile") or "ieee-single"))
    if not circuit_report.ok:
        raise LayoutRejected(circuit_report)
    closed = circuit.get("closed_loop", {})
    if not isinstance(closed.get("control"), str) or resolve(circuit_path.parent / closed["control"]) != control_path:
        raise ValueError("circuit.closed_loop.control must name the selected control table")
    rep = check(raw, get_profile(raw.get("profile") or "ieee-double"))
    if not rep.ok:
        raise Rejected(rep)
    pl = codegen.plan(rep)
    if "digital" in raw:
        pl.warnings.append("Hardware sampling and scheduling use the firmware map and code.fs; simulator digital settings are not applied.")
    if not pl.name.endswith("_ctl"):
        pl.name += "_ctl"
    files, summary = stm32g474.project(pl, mapping, circuit)
    out = Path(out_dir).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    # Publish a whole new project in one rename. Identical repeated exports are idempotent.
    if out.is_dir() and any(out.iterdir()):
        if not all((out / name).is_file() and (out / name).read_bytes() == data.encode("utf-8")
                   for name, data in files.items()):
            raise ValueError(f"Project differs from existing files in {out}. Choose an empty output directory.")
    else:
        with TemporaryDirectory(dir=out.parent) as temp:
            stage = Path(temp) / "project"
            stage.mkdir()
            for name, data in files.items():
                (stage / name).write_bytes(data.encode("utf-8"))
            if out.is_dir():
                out.rmdir()
            stage.rename(out)
    return {"target": target, "directory": str(out), "files": [str(out / n) for n in files],
            "warnings": pl.warnings, **summary}
