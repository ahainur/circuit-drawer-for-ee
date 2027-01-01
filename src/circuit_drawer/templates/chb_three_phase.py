"""Three-phase cascaded H-bridge (CHB), star connected.

Each phase is a column of ``cells`` H-bridge cells, each with its own
isolated DC source. The phase terminals a, b, c sit at the top of the
columns and the last cell of every column returns to one common star point
at the bottom. Cells are drawn as collapsed module blocks with both ports on
the left; every link is routed along a short spine left of its column, so
the source drawing is tidy before any paper view is made from it. The star
point is a terminal N, so the paper views label it too.
``compose_paper_view`` turns it into the full-bridge principle drawing or
the block structure drawing, three columns side by side.
"""

from __future__ import annotations

from ..layout import Layout
from ..options import Option, OptionError

NAME = "chb_three_phase"
DEFAULT_PROFILE = "ieee-double"
TITLE = "Three-phase cascaded H-bridge (star)"
ALIASES = ("三相级联h桥", "三相级联全桥", "三相chb", "three-phase chb", "three-phase cascaded h-bridge")

CELLS = (2, 3, 4, 5)
OPTIONS = [
    Option("cells", 2, CELLS, "H-bridge cells per phase (2 to 5); a phase then has 2·cells + 1 levels",
           {"两级": 2, "三级": 3, "四级": 4, "五级": 5,
            "5电平": 2, "七电平": 3, "7电平": 3, "九电平": 4, "9电平": 4, "11电平": 5}),
]

# Collapsed cell block (layout units) and the drawing grid.
BLOCK_W, BLOCK_H = 2.6, 1.8
COLUMN = 4.4      # column pitch
ROW = 2.7         # cell pitch inside a column
SPINE = 0.6       # the series links run this far left of the blocks
LEAD = 1.0        # phase terminal above the first cell's port A
RETURN = 0.8      # star return below the last cell's port B
# Port positions inside the H-bridge definition below.
PORT_A, PORT_B = (4.0, 2.5), (4.0, 1.2)


def _bridge() -> dict:
    """The H-bridge cell: DC source, two legs, AC ports A (leg 1) and B (leg 2)."""
    return {
        "title": "H-bridge", "symbol": "text",
        "ports": {"A": "PortA.p", "B": "PortB.p"},
        "port_layout": {"A": {"order": 0, "side": "left"}, "B": {"order": 1, "side": "left"}},
        "layout": {
            "name": "h_bridge_cell", "annotations": [],
            "elements": [
                {"id": "Vin", "kind": "V", "label": "$V_{dc}$", "label_pos": "left",
                 "pins": {"a": [0, 0], "b": [0, 3.9]}},
                {"id": "S1", "kind": "nmos", "label": "$S_{1}$", "pins": {"d": [1, 3.9], "s": [1, 2.9]}},
                {"id": "S2", "kind": "nmos", "label": "$S_{2}$", "pins": {"d": [1, 1], "s": [1, 0]}},
                {"id": "S3", "kind": "nmos", "label": "$S_{3}$", "pins": {"d": [2.35, 3.9], "s": [2.35, 2.9]}},
                {"id": "S4", "kind": "nmos", "label": "$S_{4}$", "pins": {"d": [2.35, 1], "s": [2.35, 0]}},
                {"id": "PortA", "kind": "port", "label": "$A$", "label_pos": "right", "pins": {"p": list(PORT_A)}},
                {"id": "PortB", "kind": "port", "label": "$B$", "label_pos": "right", "pins": {"p": list(PORT_B)}},
            ],
            "wires": [[[0, 3.9], [2.35, 3.9]], [[0, 0], [2.35, 0]], [[1, 2.9], [1, 1]],
                      [[2.35, 2.9], [2.35, 1]], [[1, 2.5], [4, 2.5]], [[2.35, 1.2], [4, 1.2]]],
            "hops": [[2.35, 2.5]],
            "netlist": {"PortA.p": "NA", "PortB.p": "NB", "S1.d": "DCP", "S1.s": "NA", "S2.d": "NA",
                        "S2.s": "DCN", "S3.d": "DCP", "S3.s": "NB", "S4.d": "NB", "S4.s": "DCN",
                        "Vin.a": "DCN", "Vin.b": "DCP"},
        },
    }


def build(o: dict) -> Layout:
    n = o["cells"]
    if n not in CELLS:
        raise OptionError(f"cells must be one of {list(CELLS)}, got {n!r}")
    # A collapsed block with two left ports puts A a quarter of its height
    # below the top edge and B half its height below A.
    drop = BLOCK_H / 2
    top_a = (n - 1) * ROW + RETURN + drop
    bottom = 0.0
    raw = {"name": NAME, "profile": DEFAULT_PROFILE, "elements": [], "wires": [], "netlist": {},
           "modules": {"version": 1, "definitions": {"HB": _bridge()}, "instances": [], "links": [],
                       "routes": {}}}
    spec = raw["modules"]
    for col, phase in enumerate("abc"):
        x = col * COLUMN
        spine = x - SPINE
        terminal = f"P{phase}"
        raw["elements"].append({"id": terminal, "kind": "port", "label": f"${phase}$", "label_pos": "above",
                                "pins": {"p": [spine, top_a + LEAD]}})
        raw["netlist"][f"{terminal}.p"] = phase
        ports = []
        for row in range(n):
            ident = f"H{phase}{row + 1}"
            a_y = top_a - row * ROW
            spec["instances"].append({"id": ident, "definition": "HB", "display": "collapsed",
                                      "at": [x - PORT_A[0], a_y - PORT_A[1]],
                                      "collapsed_size": {"w": BLOCK_W, "h": BLOCK_H},
                                      "appearance": {"title": f"$H_{{{phase}{row + 1}}}$"}})
            ports.append((ident, a_y, a_y - drop))
        first = ports[0]
        spec["links"].append([f"{terminal}.p", f"{first[0]}.A"])
        spec["routes"][f"{terminal}.p|{first[0]}.A"] = [[spine, first[1]]]
        for (upper, _, b_y), (lower, a_y, _) in zip(ports, ports[1:]):
            spec["links"].append([f"{upper}.B", f"{lower}.A"])
            spec["routes"][f"{upper}.B|{lower}.A"] = [[spine, b_y], [spine, a_y]]
    # star point N: every column's last port B down to one return line
    last_b = top_a - (n - 1) * ROW - drop
    star = (COLUMN - SPINE, bottom)
    raw["elements"].append({"id": "PN", "kind": "port", "label": "$N$", "label_pos": "below",
                            "pins": {"p": list(star)}})
    raw["netlist"]["PN.p"] = "N"
    for col, phase in enumerate("abc"):
        spine = col * COLUMN - SPINE
        spec["links"].append([f"H{phase}{n}.B", "PN.p"])
        spec["routes"][f"H{phase}{n}.B|PN.p"] = [[spine, last_b], [spine, bottom]]
    return Layout.from_dict(raw)
