"""Readable signal flow in a control diagram: the checks a reader of a paper makes.

A control figure in a paper shows, for every loop, the reference and the
measured feedback meeting at a summing junction (reference − feedback) before
the regulator, and shows protection or start-up logic as its own small chain,
not as one box that a dozen lines fan into.  ``flow_issues`` reads a control
table's signal graph (the links' port names) and lists where a figure breaks
that: a regulator fed straight from a reference or a measurement, and opaque
boxes.  Advice only: the table is not changed.
"""
from __future__ import annotations

import re

from .functions import KINDS as _FUNCTION_KINDS

REGULATOR_FORMS = ("pi", "pid", "pr", "comp")
REGULATOR_TEXT = re.compile(r"^\$?\s*(P\s*I|PID|PR|G_\{?c\}?(\(s\))?)\s*\$?$|调节器|控制器", re.I)
OPAQUE_MIN_LINKS = 5          # a plain box with this many lines in and out reads as a black box
# every built-in function block draws what it does (a C block is reported elsewhere)
FUNCTION_OK = tuple(k for k in _FUNCTION_KINDS if k != "c")
# a modulator written out in full ("Pulse Width\\Modulation" in buck_charger, the words split by
# spaces, hyphens or LaTeX line breaks) can have a math annotation after its title.
TRANSFORM_TEXT = re.compile(r"Park|Clarke|SVPWM|SVM|PLL|abc|dq|\\alpha|αβ|PWM|调制"
                            r"|^\s*Pulse[\s\\-]*Width[\s\\-]*Modulat(?:ion|or)(?=\s*(?:$|(?:\\\\\s*)?\$))", re.I)


def _graph(raw):
    from .arrange import loose_structure
    from .ai_structure import endpoint
    try:
        structure, _, problems = loose_structure(raw)
    except (ValueError, KeyError, TypeError):
        return None
    if problems:
        return None
    edges = []
    for link in structure["links"]:
        try:
            (a, _, _), (b, side, _) = endpoint(link["from"]), endpoint(link["to"])
        except ValueError:
            return None
        edges.append((a, b, side))
    return edges


def _c_feedback(fn):
    """Look for a cross-input error used in a stateful control decision or a proportional plus state output."""
    from .c_subset import CSubsetError, parse
    try:
        program = parse(fn["c"], list(fn.get("in") or {}), list(fn.get("out") or {}))
    except CSubsetError:
        # Native-only C may use a larger language. The checked subset cannot establish its signal flow.
        return False
    # Integer keys are input identities. The flags follow values through local aliases and both branches.
    inputs = {s.index for s in program.inputs}
    deps = {s.index: {s.index, "numeric"} for s in program.inputs}
    for s in [*program.states, *program.nexts]:
        deps[s.index] = {"state"}
    writes_state = False
    feedback = False

    def expression(expr, names):
        if expr.kind == "var":
            return names.get(expr.value.index, set())
        args = [expression(a, names) for a in expr.args]
        sources = set().union(*args)
        if expr.kind == "binary":
            if expr.value in ("+", "-", "*", "/", "%"):
                sources.add("numeric")
            else:
                sources.discard("numeric")  # comparisons and logical operators return 0 or 1
        subtracts = expr.kind == "binary" and (expr.value == "-" or expr.value == "+" and
                                               any(a.kind == "unary" and a.value == "-" for a in expr.args))
        if subtracts:
            a, b = (side & inputs for side in args)
            if a and b and a.isdisjoint(b):
                sources.add("error")
        if expr.kind == "binary" and expr.value in ("+", "-"):
            left, right = args
            if ("error" in left and "state" in right) or ("state" in left and "error" in right):
                sources.add("proportional")
        if (expr.kind == "unary" and expr.value == "!" or
                expr.kind == "cond" and not any("numeric" in branch for branch in args[1:])):
            sources.discard("numeric")
        if expr.kind == "cond" or (expr.kind == "call" and expr.value in ("fmin", "fmax")):
            sources.add("decision")
        return sources

    def walk(statements, names, guard):
        nonlocal writes_state, feedback
        for stmt in statements:
            value = expression(stmt.expr, names) | guard if stmt.expr is not None else guard
            if stmt.target is not None:
                if stmt.target.role == "next":
                    writes_state |= "numeric" in value
                names[stmt.target.index] = value
                if stmt.target.role in ("output", "next") and "error" in value:
                    feedback |= "decision" in value or stmt.target.role == "output" and "proportional" in value
            if stmt.kind in ("if", "loop"):
                branch_guard = (value - {"numeric"}) | {"decision"}
                left = walk(stmt.body + stmt.step, names.copy(), branch_guard)
                right = walk(stmt.other, names.copy(), branch_guard)
                for sym in left.keys() | right.keys():
                    names[sym] = left.get(sym, set()) | right.get(sym, set())
            elif stmt.body:
                walk(stmt.body, names, guard)
        return names

    walk(program.body, deps, set())
    return writes_state and feedback


def hidden_c_controllers(raw: dict) -> list[str]:
    """Find custom regulators which take several raw signals and hide the feedback calculation."""
    functions = raw.get("functions")
    if not isinstance(functions, dict):
        return []
    stateful = {bid for bid, fn in functions.items()
                if isinstance(fn, dict) and fn.get("fn") == "c" and isinstance(fn.get("c"), dict)
                and fn["c"].get("states") and isinstance(fn["c"].get("body"), str)}
    if not stateful:
        return []
    tags = {b["id"] for b in raw.get("blocks") or [] if b.get("type") == "tag"}
    inputs = {bid: set() for bid in stateful}
    for source, target, _ in _graph(raw) or []:
        if target in stateful and source in tags:
            inputs[target].add(source)
    return sorted(bid for bid, sources in inputs.items() if len(sources) >= 2 and _c_feedback(functions[bid]))


def flow_issues(raw: dict) -> list[dict]:
    """Where the figure hides a loop's structure: [{kind, blocks, message}]."""
    if not isinstance(raw, dict):
        return []
    blocks = {b.get("id"): b for b in raw.get("blocks") or [] if isinstance(b, dict) and b.get("id")}
    edges = _graph(raw)
    if not blocks or edges is None:
        return []
    tf = ((raw.get("loop") or {}).get("tf") or {}) if isinstance(raw.get("loop"), dict) else {}
    functions = raw.get("functions") if isinstance(raw.get("functions"), dict) else {}
    into: dict[str, list[str]] = {}
    out_of: dict[str, list[str]] = {}
    for a, b, _ in edges:
        into.setdefault(b, []).append(a)
        out_of.setdefault(a, []).append(b)
    for link in raw.get("links") or []:
        # an output arrow to a bare point (a gate signal leaving the diagram) counts as a line out
        start = link.get("from") if isinstance(link, dict) else None
        if isinstance(start, str) and "." in start and not isinstance(link.get("to"), str):
            out_of.setdefault(start.split(".", 1)[0], []).append(None)

    def regulator(bid):
        form = tf.get(bid)
        if isinstance(form, dict):
            return any(k in form for k in REGULATOR_FORMS)
        b = blocks[bid]
        return b.get("type", "block") == "block" and bool(REGULATOR_TEXT.search(str(b.get("text", ""))))

    def text(bid):
        return str(blocks.get(bid, {}).get("text") or bid)

    issues = []
    bare = []
    for bid in blocks:
        if not regulator(bid):
            continue
        sources = into.get(bid, [])
        direct = [s for s in sources if blocks.get(s, {}).get("type") == "tag"]
        # A regulator fed by a computed signal (a PLL's PI on v_q from Park) regulates it to zero; one
        # fed straight from a reference or a measurement tag has lost its summing junction.
        if not sources or direct:
            bare.append(bid)
            what = ("、".join(text(s) for s in direct) if direct else
                    "、".join(text(s) for s in sources) or "没有输入")
            issues.append({"kind": "missing_sum", "blocks": [bid, *direct], "message": (
                f"调节器 {bid}（{text(bid)}）的输入直接来自 {what}，图上没有求和点：读者看不出它调的是"
                "“给定 − 反馈”。画成 给定 → 求和点（＋给定、－反馈）→ 调节器；用 add_control_loop("
                "kind=\"generic\") 按环生成会自动画出")})
    opaque = []
    for bid, b in blocks.items():
        if b.get("type", "block") != "block" or bid in tf or regulator(bid):
            continue
        fn = functions.get(bid)
        if isinstance(fn, dict) and fn.get("fn") in (*FUNCTION_OK, "c") or TRANSFORM_TEXT.search(str(b.get("text", ""))):
            continue   # custom C blocks are reported by closed_loop_figure.black_boxes with their own advice
        n_in, n_out = len(into.get(bid, [])), len(out_of.get(bid, []))
        if n_in + n_out >= OPAQUE_MIN_LINKS or (n_in >= 2 and n_out >= 3):
            opaque.append(bid)
            issues.append({"kind": "black_box", "blocks": [bid], "message": (
                f"方框 {bid}（{text(bid)}）进 {n_in} 根线、出 {n_out} 根线，图上是一个黑盒：读者看不出里面的"
                "比较、限幅和逻辑。把它拆开：环路画成 给定 → 求和点 → 调节器 → 限幅 → PWM；保护和时序单独画成"
                " 检测 → 滤波 → 比较 → 锁存 → 封锁 一条链（add_control_loop 的 generic 带 protection 会这样画）")})
    refs_into_boxes = [(s, b) for s, b, _ in edges if blocks.get(s, {}).get("type") == "tag"
                       and blocks[s].get("style") == "ref" and b in opaque]
    for s, b in refs_into_boxes:
        issues.append({"kind": "reference_into_box", "blocks": [s, b], "message": (
            f"给定 {text(s)} 送进了方框 {b}（{text(b)}），没有进它所属环的求和点")})
    return issues
