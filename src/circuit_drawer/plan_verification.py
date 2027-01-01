"""Check a plan against the case compiler, native switching deck and measurement window."""
from __future__ import annotations

import hashlib
import json
import math
import re

from . import design_spec, model_compare, spec_evidence, spec_run, spice
from .layout import Layout
from .long_run import caller_plans


def check_schema(spec):
    checks = spec.get("plan_checks", [])
    if not isinstance(checks, list):
        return ["plan_checks 应为数组"]
    issues = []
    for i, check in enumerate(checks):
        where = f"plan_checks[{i}]"
        if not isinstance(check, dict) or set(check) - {"condition", "fact", "value", "min", "max", "tolerance"}:
            issues.append(f"{where} 需要 condition、fact 以及 value 或 min/max")
            continue
        if (not isinstance(check.get("condition"), str) or check["condition"] not in spec.get("conditions", {})
                or not isinstance(check.get("fact"), str) or not check["fact"].strip()):
            issues.append(f"{where} 需要已声明的工况名和实际读回量 fact")
        bounded = "min" in check or "max" in check
        expected = check.get("value")
        if (bounded == ("value" in check) or "value" in check and not
                (spec_evidence.number(expected) or isinstance(expected, list) and all(map(spec_evidence.number, expected)))
                or any(not spec_evidence.number(check[k]) for k in ("min", "max", "tolerance") if k in check)):
            issues.append(f"{where} 用有限数值、按顺序的数值数组或上下限表示预期")
        elif check.get("min", -math.inf) > check.get("max", math.inf) or check.get("tolerance", 0) < 0:
            issues.append(f"{where} 上下限或容差无效")
    return issues


_NUM = r"[-+]?(?:\d*\.?\d+)(?:[eE][-+]?\d+)?"
_UNIT = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "μs": 1e-6, "ms": 1e-3, "s": 1.}
_PERCENT = r"10\s*%\s*(?:[～~–—-]|至|到|to)\s*90\s*%"
_TIME = rf"({_NUM})\s*(ns|[uµμ]s|ms|s)(?![A-Za-z])"
_LOAD = r"(?:负载|load)[^。；;\n]{0,64}?"
_TRANSITION = r"(?:(?:转换|过渡|上升|下降)(?:时间|时长)|transition\s+time)"
_SLOPE = re.compile(rf"(?:{_LOAD}|^\s*(?:{_TRANSITION}\s*[（(]\s*)?){_PERCENT}"
                    rf"[\s）):：]*(?:{_TRANSITION}\s*)?(?:用|为|是|of|in|=|[:：])?\s*" + _TIME, re.I)
_SLOPE_FIRST = re.compile(_LOAD + _TIME + r"\s*[（(]\s*" + _PERCENT, re.I)


def load_claims(text):
    """Unambiguous legacy load 10–90% values. Free-form design estimates are not measurements."""
    return [float(value) * _UNIT[unit.lower()] for pattern in (_SLOPE, _SLOPE_FIRST)
            for value, unit in pattern.findall(text or "")]


def _named_claims(text, facts, conditions, all_conditions):
    """Read named, unit-bearing declarations; case-dependent prose can use the condition name.

    Design targets for a measured output are not static claims about a component.
    Separate assertions whose subjects or conditions differ with a sentence boundary.
    """
    claims = []
    for sentence in re.split(r"[。；;\n]", text):
        named = {c for c in all_conditions if re.search(rf"(?<![\w.-]){re.escape(c)}(?![\w.-])", sentence, re.ASCII)}
        if named and named.isdisjoint(conditions):
            continue
        if named:
            claims.extend({"fact": "load.transition_10_90_s", "value": value} for value in load_claims(sentence))
        for fact in facts:
            family, _, rest = fact.partition(".")
            ref, _, key = rest.rpartition(".")
            if not ref or ref not in sentence:
                continue
            name = rf"(?<![A-Za-z0-9_]){re.escape(ref)}(?![A-Za-z0-9_])\s*"
            eq = r"\s*(?:为|是|取|=|:|：)?\s*"
            if family in ("switch", "source") and key in ("rising_s", "falling_s"):
                verb = r"(?:闭合|合闸|上升|接入)" if key == "rising_s" else r"(?:断开|分闸|下降)"
                m = re.search(name + r"(?:在|于|@)\s*" + _TIME + r"\s*(?:时)?\s*" + verb, sentence)
                # Without a named condition, a one-off event only describes cases in
                # which it occurs. Explicit per-case or universal claims still have to hold.
                if m and (named or facts[fact] or re.search(r"(?:所有|每个|全部|各)工况", sentence)):
                    claims.append({"fact": fact, "edge_s": float(m[1]) * _UNIT[m[2]]})
            elif family == "protection" and key == "trip":
                if m := re.search(name + r"(?:的)?(?:保护)?(?:动作|跳闸|触发)?阈值" + eq + rf"({_NUM})\s*[AV]", sentence):
                    claims.append({"fact": fact, "value": float(m[1])})
            elif family == "window" and key == "s":
                if m := re.search(name + r"(?:的)?(?:取样|采样|测量)窗(?:口)?" + eq +
                                  rf"({_NUM})\s*(ns|[uµμ]s|ms|s)?\s*(?:[～~–—-]|至|到)\s*" + _TIME, sentence):
                    claims.append({"fact": fact, "value": [float(m[1]) * _UNIT[m[2] or m[4]], float(m[3]) * _UNIT[m[4]]]})
            elif family == "pwm" and key == "max_duty":
                if m := re.search(name + r"(?:的)?(?:占空比上限|最大占空比)" + eq + rf"({_NUM})\s*(%)?", sentence):
                    claims.append({"fact": fact, "value": float(m[1]) / (100 if m[2] else 1)})
            elif family == "pwm" and key == "ideal_buck_ceiling_v":
                if m := re.search(name + r"(?:输入)?降压级(?:单独|独立)供电.{0,14}?(?:至少|不低于|≥)\s*" +
                                  rf"({_NUM})\s*V", sentence):
                    claims.append({"fact": fact, "min": float(m[1])})
    return claims


def _edges(curve):
    return [(a, b, x, y) for (a, x), (b, y) in zip(curve, curve[1:]) if x != y]


def _source(lines, names):
    for name in names:
        line = lines.get(name, "")
        if pwl := re.search(r"\bPWL\(([^)]*)\)", line, re.I):
            values = [float(n) for n in pwl[1].split()]
            return list(zip(values[::2], values[1::2]))
        if dc := re.search(rf"\bDC\s+({_NUM})\s*$", line, re.I):
            return [(0., float(dc[1]))]
    return None


def _times(facts, key, curve, scale):
    edges = _edges(curve)
    facts[key + ".initial"] = curve[0][1]
    facts[key + ".rising_s"] = [a*scale for a, _, x, y in edges if y > x]
    facts[key + ".falling_s"] = [a*scale for a, _, x, y in edges if y < x]
    facts[key + ".transition_10_90_s"] = [(b-a)*.8*scale for a, b, _, _ in edges]
    facts[key + ".levels"] = [y for _, _, _, y in edges]


def _case_claims(lay, ctx, bench):
    """Independent expectations from the test schedule and the declared component settings."""
    claims = []
    components = lay.extra["simulation"]["components"]
    for element in lay.elements:
        cfg = components.get(element.id, {})
        if element.kind in spice.PWM_SWITCHES and spice.stated(cfg):
            states = spice.switch_state(cfg, element.id)
            key = f"switch.{element.id}."
            claims.append({"fact": key + "initial", "value": states[0][1]})
            for direction, level in (("rising_s", 1), ("falling_s", 0)):
                times = [t*ctx["k"] for t, y in states[1:] if y == level and t < ctx["stop"]]
                claims.append({"fact": key + direction, "value": times})
    protection = (lay.extra.get("closed_loop") or {}).get("protection")
    if protection:
        single = isinstance(protection, dict)
        for i, item in enumerate([protection] if single else protection, 1):
            name = "protection" if single else item.get("name", f"p{i}")
            claims.append({"fact": f"protection.{name}.trip", "value": spice.number(item["trip"], name)})
    if ctx["load"][0] == "I":
        initial = spice.number(components[bench["load"]]["dc"], bench["load"])
        expected = [(0., initial)]
        for t, ev in ctx["events"]:
            if ev["kind"] == "load" and t < ctx["stop"] and ev["output_current"] != expected[-1][1]:
                expected.append((t * ctx["k"], ev["output_current"]))
        for name, rising in (("rising_s", True), ("falling_s", False)):
            claims.append({"fact": f"load.{name}", "value": [t for (_, x), (t, y) in zip(expected, expected[1:])
                                                             if (y > x) == rising]})
        claims.append({"fact": "load.levels", "value": [v for _, v in expected[1:]]})
    return claims


def _matching(actual, check):
    if actual is None:
        return False
    values = actual if isinstance(actual, list) else [actual]
    tolerance = check.get("tolerance", 0)
    def equal(a, b):
        # Emitted PWL endpoints use 15 significant digits. Subtracting long timestamps
        # to read a microsecond ramp loses more precision than comparing DC quantities.
        return math.isclose(a, b, rel_tol=1e-8, abs_tol=max(1e-12, tolerance))
    if "edge_s" in check:
        return any(equal(v, check["edge_s"]) for v in values)
    if "value" in check:
        expect = check["value"]
        if isinstance(expect, list):
            return isinstance(actual, list) and len(values) == len(expect) and all(map(equal, values, expect))
        return bool(values) and all(equal(v, expect) for v in values)
    return bool(values) and all(("min" not in check or v >= check["min"] or equal(v, check["min"])) and
                                ("max" not in check or v <= check["max"] or equal(v, check["max"])) for v in values)


def _controller_facts(lines):
    """Read comparator references and first-order state equations in the compiled switching deck."""
    facts = {}
    for line in lines.values():
        # A logic comparator driven by a measured signal and a fixed right-hand reference (a tanh step
        # COMPARE_WIDTH wide since 12-11; the hard form is still read in decks written before).
        comparator = (re.fullmatch(r"Bcl_(\w+)__y \S+ 0 V = \(\(\(v\(\w+\)\) [<>] \(v\((\w+)\)\)\) \? 1 : 0\)", line)
                      or re.fullmatch(rf"Bcl_(\w+)__y \S+ 0 V = 0\.5\*\(1 \+ tanh\(\(\(v\(\w+\)\) - \(v\((\w+)\)\)\)/{_NUM}\)\)",
                                      line))
        if comparator:
            block, reference = comparator.groups()
            source = _source(lines, ("V" + reference,))
            if source and len(source) == 1:
                facts[f"control.{block}.threshold"] = source[0][1]
        # C dx/dt = (target - x) / R. The time from x=0 to 0.5 under a
        # sustained unit target is RC ln(2), even when the comparator is ideal.
        state = re.fullmatch(rf"B(cl_(\w+)__(?:mem|state)) 0 \1 I = .* - v\(\1\)\)/({_NUM})", line)
        if state:
            node, block, resistance = state.groups()
            cap = lines.get("C" + node, "").split()
            if len(cap) >= 4 and re.fullmatch(_NUM, cap[3]):
                prefix = ("protection." + (block.partition("__")[2] or "protection")
                          if block == "protection" or block.startswith("protection__") else "control." + block)
                facts[prefix + ".half_response_s"] = float(resistance) * float(cap[3]) * math.log(2)
                hysteresis = re.search(rf"\(v\((\w+)\)\) [<>] ({_NUM}) \? 1 : \(\(v\(\1\)\) [<>] ({_NUM}) \? 0", line)
                if hysteresis:
                    facts[prefix + ".turn_on_threshold"] = float(hysteresis[2])
                    facts[prefix + ".turn_off_threshold"] = float(hysteresis[3])
    return facts


def _case_facts(lay, ctx, bench, spec, indicators, profile, base_dir):
    with caller_plans():
        deck = spice.make_deck(lay, profile, base_dir)
    if ctx["model"] == "average":
        switched, _, frequencies = model_compare.switching_table(lay.to_dict())
        step = 1 / (max(frequencies) * model_compare.STEP_PER_PERIOD) if frequencies else deck.step
        deck = model_compare.switching_deck(switched, profile, base_dir, deck.stop, deck.stop, step, step)
    lines = {line.partition(" ")[0]: line for line in deck.text.splitlines() if line and line[0].isalpha()}
    scale, facts, curves = ctx["k"], _controller_facts(lines), {}
    for element in lay.elements:
        name = deck.element_names.get(element.id)
        if not name:
            continue
        if element.kind in ("V", "I"):
            curve = _source(lines, (f"Vset_{name}", name))
            family = "source"
        elif element.kind in spice.PWM_SWITCHES:
            curve = _source(lines, (f"Vctl_{name}",))
            family = "switch"
        else:
            continue
        if curve:
            curves[element.id] = curve
            _times(facts, f"{family}.{element.id}", curve, scale)
    load = bench["load"]
    if isinstance(load, str) and load in curves and ctx["load"][0] == "I":
        _times(facts, "load", curves[load], scale)
        ctx = {**ctx, "load": ("I", curves[load])}
    if bench["input"] in curves:
        ctx = {**ctx, "vin": curves[bench["input"]]}
    for ind in indicators:
        req = spec_evidence.rule(spec, ind) or {}
        window = spec_evidence.planned_reading_window(req, ctx, spec_run._native_start(ind, ctx, spec))
        if window:
            facts[f"window.{ind['id']}.s"] = [v * scale for v in window]
    for signal, value in re.findall(rf"v\(cl_(protection(?:__\w+?)?)__sense\)\s*[>-]\s*({_NUM})", deck.text):
        name = signal.partition("__")[2] or "protection"
        facts[f"protection.{name}.trip"] = float(value)
    # Use the actual upper gate's clamp, including minimum pulse and dead time.
    # The voltage fact is the lossless bound for that leg *if* used as an input-fed buck.
    vin = curves.get(bench["input"])
    for output in (lay.extra.get("closed_loop") or {}).get("outputs", {}).values():
        if not output.get("complement"):
            continue
        for ref in output.get("switches", []):
            gate = lines.get("Bctl_" + deck.element_names.get(ref, ""), "")
            clamp = re.search(rf"min\(max\(v\([^)]+\),\s*{_NUM}\),\s*({_NUM})\)\s*-\s*v\(car_", gate)
            if clamp:
                limit = float(clamp[1])
                facts[f"pwm.{ref}.max_duty"] = limit
                if vin and len({v for _, v in vin}) == 1:
                    facts[f"pwm.{ref}.ideal_buck_ceiling_v"] = vin[0][1] * limit
    return facts, hashlib.sha256(deck.text.encode()).hexdigest()


def _cycle_resolution(case, lay, ctx, spec, inds, profile, base_dir, facts, prefix, bench):
    """Check each effective cycle against the record its own measurement window can use."""
    rules = [(i, rule["cycle"]) for i in case.indicators
             if (rule := spec_evidence.rule(spec, inds[i])) and rule.get("cycle")]
    if not rules:
        return []
    record = ctx["recorded_transient"]
    from . import cycle_record, long_run
    source = "transient.step"
    deck = None
    try:
        with long_run.streamed_output(bool(cycle_record.rules_for(case, inds, spec))):
            # as run_design_cases runs it (spec_run.prepare_case), on copies: the facts read lay and ctx as laid out
            ctx = {**ctx}
            deck, staged, marks, _ = spec_run.prepare_case(Layout.from_dict(lay.to_dict()), ctx, case, inds,
                                                           profile, base_dir)
            record = ctx["recorded_transient"]
        if marks is not None:
            record = staged["ctx"]["recorded_transient"]
            deck = staged.get("deck")
            source = "两段跑的平均模型记录间隔"
    except (ValueError, OSError):
        deck = None

    by_condition, issues = {}, {}
    for iid, cycle in rules:
        name = inds[iid]["condition"]
        h, origin = record["step"] * ctx["k"], source
        solver_step = record["max_step"] * ctx["k"]
        if "fine_start" in record and "fine_step" in record:
            fine = record["fine_step"] * ctx["k"]
            start = record["fine_start"] * ctx["k"]
            window = facts.get(f"window.{iid}.s")
            if window and window[0] >= start:
                h, origin = fine, "transient.fine_step"
                solver_step = record["fine_max_step"] * ctx["k"]
            elif window is None or window[1] > start:
                # Measured or straddling bounds may place every decisive edge in the finer region.
                h, origin = min(h, fine), "分段记录可用的最小间隔"
                solver_step = min(solver_step, record["fine_max_step"] * ctx["k"])
        facts[f"record.{iid}.cycle_record_step_s"] = h
        by_condition.setdefault(name, set()).add(h)
        eps = cycle.get("time_tolerance", 0)
        if h > eps and deck is not None and cycle_record.thresholds(deck, bench, [cycle]):
            facts[f"record.{iid}.cycle_edge_max_step_s"] = solver_step
            if solver_step < h:
                h, origin = solver_step, "实测边沿的最大积分步长"
        if h > eps:
            issues.setdefault((name, h, origin, eps), []).append(iid)
    for name, steps in by_condition.items():
        if len(steps) == 1:
            facts[f"record.{name}.cycle_record_step_s"] = next(iter(steps))
    return [f"{prefix} {name} 的周期时间容差 {_seconds(eps)} 小于记录间隔 {_seconds(h)}（{origin}），"
            f"{'、'.join(users)} 的记录无法保证辨清平台时长。请保持题定容差，"
            f"加密平台边沿附近的采样（建议间隔不超过时间容差的一半），并用实际波形复核。"
            for (name, h, origin, eps), users in issues.items()]


def _seconds(x):
    return f"{x * 1e6:.4g} µs" if x < 1e-3 else f"{x * 1e3:.4g} ms" if x < 1 else f"{x:.4g} s"


def verify(table, spec, profile, base_dir, *, page_text=""):
    result = {"cases": [], "issues": []}
    if not spec:
        return result
    checks = spec.get("plan_checks", [])
    source = spec.get("source")
    notes = "\n".join([str(spec.get("note", "")), str(source.get("note", "") if isinstance(source, dict) else ""), page_text])
    # A condition can specify a different ramp (e.g. a slow stress case). Only
    # unqualified source clauses supply the common expectation for other conditions.
    legacy = [v for sentence in re.split(r"[。；;\n]", notes)
              if not any(re.search(rf"(?<![\w.-]){re.escape(c)}(?![\w.-])", sentence, re.ASCII) for c in spec["conditions"])
              for v in load_claims(sentence)]
    if not table.get("bench") and not (checks or legacy):
        return result
    if not table.get("bench"):
        result["issues"].append("需要 bench 才能从实际工况核对方案声明")
        return result
    by_id = {ind["id"]: ind for ind in spec["indicators"]}
    accounted = set()
    try:
        layout = Layout.from_dict(table)
        bench = spec_run.bench_of(layout)
        layout, bench = spec_run.measured_load(layout, bench)
        cases = design_spec.cases(spec)
        deck_cases, aliases = {}, {}
        for case in cases:
            inds = [by_id[i] for i in case.indicators]
            conditions = sorted({i["condition"] for i in inds})
            expected = [item for item in checks if item["condition"] in conditions]
            accounted.update(conditions)
            prefix = f"{case.id} ({', '.join(conditions)})"
            try:
                lay, ctx = spec_run.apply_case(layout, bench, case.values, spec, check_rows=False)
                facts, digest = _case_facts(lay, ctx, bench, spec, inds, profile, base_dir)
                # Different fixture patches can compile to the same physical bench.
                # Keep the non-fixture case settings, including the time scale, in the comparison.
                settings = {k: v for k, v in case.values.items() if k != "fixtures"}
                aliases[case.id] = deck_cases.setdefault((json.dumps(settings, sort_keys=True), digest), case.id)
                expected.extend(_case_claims(lay, ctx, bench))
                expected.extend(_named_claims(notes, facts, conditions, spec["conditions"]))
            except (ValueError, OSError) as exc:
                result["issues"].append(f"{prefix} 工况或开关网表无法生成：{exc}")
                continue
            events = [ev for ev in case.values.get("events", []) if ev["kind"] == "load"]
            if events:
                common = (spec.get("output", {}).get("load") or {}).get("transition_10_90_s")
                slope = case.values.get("load_transition_10_90_s", common)
                stated = [v for v in legacy if not ("load_transition_10_90_s" in case.values and common is not None
                                                     and math.isclose(v, common))]
                for value in dict.fromkeys([*stated, *([slope] if slope is not None else [])]):
                    expected.append({"fact": "load.transition_10_90_s", "value": value})
            for item in expected:
                name = item["fact"]
                if not _matching(facts.get(name), item):
                    target = {k: v for k, v in item.items() if k not in ("condition", "fact")}
                    result["issues"].append(f"{prefix} {name} 方案 {target}，实际 {facts.get(name, '没有可核对的静态读数')}")
            for ind in inds:
                rule = spec_evidence.rule(spec, ind) or {}
                if problem := spec_evidence.cycle_schedule_issue(ctx, rule):
                    result["issues"].append(f"{prefix} {ind['id']} {problem}")
                elif spec_evidence.event_cycle(rule) and f"window.{ind['id']}.s" not in facts:
                    # The final netlist parsed by _case_facts is an independent check of the command.
                    result["issues"].append(f"{prefix} {ind['id']} 实际激励没有要求的连续周期")
            result["issues"].extend(_cycle_resolution(case, lay, ctx, spec, by_id, profile, base_dir, facts, prefix, bench))
            result["cases"].append({"case": case.id, "conditions": conditions, "deck_sha256": digest, "facts": facts})
        result["issues"].extend(design_spec.shared_case_text(ids, names)
                                for ids, names in design_spec.shared_cases(spec, cases, aliases))
    except (ValueError, OSError) as exc:
        result["issues"].append(str(exc))
    for condition in sorted({check["condition"] for check in checks} - accounted):
        result["issues"].append(f"{condition} 没有实际展开的工况")
    return result


def appendix(result):
    rows = ["", "## 生成网表与工况核对", "", "时刻按原工况秒数。信号触发的窗口须在波形上量。", ""]
    for case in result["cases"]:
        rows += [f"### {case['case']} ({', '.join(case['conditions'])})", "",
                 f"开关网表 SHA-256 `{case['deck_sha256']}`", "", "| 读回量 | 值 |", "|---|---|"]
        for key, value in case["facts"].items():
            if value != []:
                rows.append(f"| `{key}` | {json.dumps(value, ensure_ascii=False)} |")
        rows.append("")
    return "\n".join(rows)
