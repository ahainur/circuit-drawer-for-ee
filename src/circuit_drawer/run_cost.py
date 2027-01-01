"""What the cases of a plan will take to simulate, told at the plan (design_review), before anything runs.

12-07 supercap trial run: the peak-shave case ran 144 s on the averaged model at the designer's 5 us
largest step, at least 2.9e7 integration steps, and a hysteresis comparator on the input current
switched the input bypass switch about nine times a millisecond, so ngspice added small steps at
every toggle: four to five hours a capacitor where a call may run one.  The run gate estimated the
case at 4.8 minutes, at its assumed 100,000 steps a second; these averaged models run at about
4,000.  Both are design choices that can still be made differently at the plan.

``review`` gives the design review one more item when a case will take longer than one run may, or
when a long averaged case has comparators that switch the power stage by themselves: a threshold
comparator (hysteresis or compare) on a measured signal that reaches a controller output with no
latch or timer between.  When the switch it drives changes what it measures, it toggles between its
thresholds (on/off regulation), and an averaged model cannot average that away.  Advice only: no
run is refused, no limit, window or verdict changes.

``wait`` is what a case makes the caller wait for (run_design_cases preview, close_out): the whole run at
this circuit's own pace, the half-step recheck that follows every case, and the switching windows of a
two-stage case.  Before 12-23 the preview gave the first run only, at an assumed 100,000 steps a second:
0.1 minutes for a SEPIC case that took 3.5.
"""
from __future__ import annotations

import math
import statistics

PLAN_PACE = 4000.0          # steps a second: the averaged models of the 12-05 and 12-07 supercap projects, cloud ngspice 47
RELAY_SHARE = 0.25          # a case taking this share of a run's time limit is long enough for comparators to matter
HOLDING = ("latch", "timer")  # a comparator behind one of these does not toggle the output at its own pace
SHOWN = 3                   # cases named one by one in the facts; the rest are summed up
TRIAL_FIRST = 400           # a trial starts from t = 0 with this many steps: a circuit that crawls shows it here ...
TRIAL_STEPS = 4000          # ... goes on with this many ...
TRIAL_S = 3.0               # ... and ends with one of about this long, closer to the whole run
TRIAL_WAIT_S = 20.0         # one ngspice call of a trial
TRIALS_S = 60.0             # all trials of one preview together
ALIKE = 0.05                # two runs whose reading part's share of the steps differs by less tell each other's time
BASIS = {"last": "这个工况上次的用时（之后改过元件值的，快慢可能不同）",
         "measured": "这个电路在本工作区实测的速度（之后改过元件值的，快慢可能不同）", "trial": "开头一段试跑的速度",
         "moved": "以前的用时按步数折算；从什么时刻起细读改过了，细读那一段比前面慢多少没有量过，可能差几倍",
         "begin": "开头一段试跑的速度；细读那一段试跑停了或到时限没跑完，没有量到速度，按和开头一样快算，可能差几倍",
         "workspace": "本工作区其他电路实测的速度，可能差几倍",
         "assumed": f"每秒约 {PLAN_PACE:,.0f} 步的一般速度，可能差几倍",
         "stopped": f"开头一段试跑中途停了，没有量到速度，改按每秒约 {PLAN_PACE:,.0f} 步的一般速度算，可能差几倍",
         "untimed": f"开头一段试跑太短，没有量到速度，改按每秒约 {PLAN_PACE:,.0f} 步的一般速度算，可能差几倍",
         "timeout": "开头一段试跑到时限还没跑完，没有量到速度，按开头至多这么快算；后面若不比开头快，至少要这么久，"
                    "提交前先看容差和最大步长是不是设得太严"}


def _minutes(m: float) -> str:
    return f"{m / 60:.1f} 小时" if m >= 90 else f"{max(1, round(m))} 分钟"


def _steps(n: float) -> str:
    return f"{n / 1e4:,.0f} 万步" if n >= 1e5 else f"{n:,.0f} 步"


def _seconds(x: float) -> str:
    for unit, scale in (("s", 1.0), ("ms", 1e-3), ("µs", 1e-6), ("ns", 1e-9)):
        if x >= scale:
            return f"{x / scale:.4g} {unit}"
    return f"{x:.3g} s"


def _cost(deck, extra_min: float = 0.0) -> dict:
    """Steps and minutes of a deck at this computer's measured pace, else PLAN_PACE; its time limit."""
    from . import run_budget
    est = run_budget.estimate(deck)
    pace = est["pace_steps_per_s"] if est["pace"] == "measured" else PLAN_PACE
    ranges = run_budget._ranges(deck)
    return {"steps": est["steps"], "pace": pace, "measured": est["pace"] == "measured",
            "minutes": est["steps"] / pace / 60 + extra_min,
            "limit_min": run_budget._time_limit(deck, run_budget.budgets()),
            "simulated_s": est["simulated_s"], "max_step_s": max(h for _, _, _, h in ranges)}


# ------------------------------------------------- what a case makes the caller wait for
def _trial(deck, engine: str, wait_s: float = TRIALS_S, begun: float | None = None) -> tuple[float | None, str]:
    """(steps a second, "trial") of this very netlist from its first steps, in a temporary folder.

    ``begun``, the pace of those: the same for the part that is read, with its own steps and truncation-error
    factor, from the state the circuit has after TRIAL_S of its beginning.  (From t = 0 an open-loop SEPIC did not
    get through its first diode commutations at trtol 0.03 in 20 s; read from 2.4 ms on it takes 5 s in all.)

    A trial that ends early measured nothing and says so: (what it can have run at most, "timeout") when it was
    still running at its time limit, (None, "stopped") when ngspice stopped, (None, "untimed") when the clock did
    not move while it ran: a clock that ticks every 16 ms (Windows) gives no pace of a run shorter than that."""
    import tempfile
    import time
    from dataclasses import replace
    from pathlib import Path
    from . import long_run, run_budget
    from .spice import SpiceTimeout
    ranges, ts = run_budget._ranges(deck), deck.digital_loop.plan.ts if deck.digital_loop else None
    a, b, step, h = ranges[0]
    began, steps, pace = time.monotonic(), TRIAL_FIRST, None

    def run(parts, limit, resume=None):
        """(seconds, the state at the end of the first of two parts)"""
        trial = replace(deck, notes=[], trtol_fallbacks=[], trtol_stalls=[], trtol_buffers=[],
                        read_from=parts[-1].start if begun else deck.read_from)
        with tempfile.TemporaryDirectory(prefix=run_budget.temp_prefix(run_budget.output_root())) as folder:
            started = time.perf_counter()
            long_run.run(trial, engine, Path(folder), limit, budget_s=limit, parts=parts, resume=resume)
            took = time.perf_counter() - started
            saved = long_run.load_checkpoints(Path(folder) / "checkpoints.json") if len(parts) > 1 else []
        return took, {k: saved[0][k] for k in ("state", "previous_s")} if saved else None

    def reach(steps, h, grid, most):
        """The simulated time of about so many steps, on the output grid."""
        return min(most, max(grid, math.floor(steps * h / grid * (1 + 1e-9)) * grid))
    try:
        grid, resume = long_run._grid(step, ts), None
        if begun:
            settled = long_run.Part(a, a + reach(TRIAL_S * begun, h, grid, b - a), step, h)
            a, b, step, h = ranges[-1]
            a, b, grid = settled.stop, settled.stop + (b - a), long_run._grid(step, ts)
            resume = run([settled, long_run.Part(a, a + reach(steps, h, grid, b - a), step, h)],
                         min(TRIAL_WAIT_S, wait_s))[1]
        while True:
            length = reach(steps, h, grid, b - a)
            limit = min(TRIAL_WAIT_S, began + wait_s - time.monotonic())
            if limit < 1.0:                                 # the time for trials is used up: what is known so far
                return pace, "trial" if pace else "untimed"
            try:
                took, _ = run([long_run.Part(a, a + length, step, h)], limit, resume)
            except SpiceTimeout:
                most = length / h / limit
                return min(most, pace or most), "timeout"
            pace = length / h / took if took > 0 else None
            if took >= .7 * TRIAL_S or length >= (b - a) * (1 - 1e-9):
                return pace, "trial" if pace else "untimed"
            # quick so far: longer, but not past what half the limit holds at this pace
            steps = max(2 * steps, TRIAL_S * pace, min(TRIAL_STEPS, pace * TRIAL_WAIT_S / 2)) if pace else 2 * steps
    except SpiceTimeout:                # before the part that is read
        return None, "untimed"
    except (ValueError, OSError):       # SpiceError, RunBudgetError, LimitError: ngspice stopped
        return None, "stopped"


class Trials:
    """The short trials one preview may run: each circuit once, TRIALS_S for all of them.  What one measured is
    kept in the workspace; one that ran out of time or stopped is only told, and tried again by the next preview.

    A part that is read in another way than the beginning (run_budget.stretches) is timed on its own.  How much
    longer its steps take depends on the circuit: 1.5 to 4 times in the closed loops transient.trtol was brought in
    for, 0.24 to 1.5 times in five others, where a fixed factor of 4 told up to twelve times too much (12-24)."""

    def __init__(self, engine: str, budget_s: float = TRIALS_S):
        self.engine, self.left, self.ran, self.seconds, self._found = engine, budget_s, 0, 0.0, {}

    def paces(self, deck) -> tuple[tuple[float, float] | None, str] | None:
        """((steps a second of the beginning, of the part that is read), a key of BASIS); None when the time for
        trials is used up."""
        from . import run_budget
        mine = run_budget.shape(deck)
        if mine not in self._found:
            if self.left < 1.0:
                return None
            self.ran += 1
            pace, basis = self._timed(deck)
            paces = (pace, pace) if pace else None
            if basis == "trial" and run_budget.stretches(deck)[1]:
                later, how = self._timed(deck, pace) if self.left >= 1.0 else (None, "untimed")
                paces, basis = ((pace, later), "trial") if how == "trial" else ((pace, pace), "begin")
            self._found[mine] = paces, basis
            if basis == "trial":
                run_budget.record_trial(deck, paces)
        return self._found[mine]

    def _timed(self, deck, begun: float | None = None) -> tuple[float | None, str]:
        import time
        began = time.monotonic()
        said = _trial(deck, self.engine, self.left, begun)
        took = time.monotonic() - began
        self.seconds, self.left = self.seconds + took, self.left - took
        return said


def pace_of(deck, trials: Trials | None = None, last: tuple | None = None) -> tuple[tuple[float, float], str]:
    """((steps a second of the beginning, of the part that is read), a key of BASIS).

    From ``last``, (run_budget.stretches, seconds) of this case's nearest record, else this circuit's runs in the
    workspace, else a short trial of it, else what other circuits of its kind ran at here, else PLAN_PACE.  With
    "timeout" it is the most it can be.  A run tells one time for both parts.  It tells another run's time by plain
    steps when they have about the same share in both; otherwise a trial has to say how much slower one of them is."""
    from . import run_budget
    here = run_budget.stretches(deck)
    runs, basis = ([last], "last") if last and all(last) else (run_budget.shape_runs(deck), "measured")

    def share(steps) -> float:
        return steps[1] / sum(steps)
    alike = [r for r in runs if abs(share(r[0]) - share(here)) <= ALIKE] if sum(here) else runs
    paces, how = run_budget.trial_paces(deck), "trial"
    if not paces and not alike and trials:
        paces, how = trials.paces(deck) or (None, None)
    if runs:
        near = alike or runs
        if paces and how == "trial":
            quicker = statistics.median((n[0] / paces[0] + n[1] / paces[1]) / seconds for n, seconds in near)
            return (paces[0] * quicker, paces[1] * quicker), basis
        pace = statistics.median(sum(n) / seconds for n, seconds in near)
        return (pace, pace), basis if alike else "moved"
    if paces:
        return paces, how
    if how == "stopped":                            # this very circuit stops: others say nothing about it
        return (PLAN_PACE, PLAN_PACE), how
    pace, measured = run_budget._pace(run_budget.switching(deck))
    return ((pace, pace), "workspace") if measured else ((PLAN_PACE, PLAN_PACE), "untimed" if how == "untimed" else "assumed")


def wait(deck, trials: Trials | None = None, *, recheck=2.0, staged: dict | None = None, switching=None,
         last: tuple[tuple[float, float], float] | None = None) -> dict:
    """What a batch takes for one case: {"estimate_min", "estimate_parts_min", "estimate_from"}, and
    "estimate_at_least" when a trial ran out of time: the case takes that long or longer, unless what comes after
    the beginning runs faster than it.

    ``recheck``: the half-step rerun against the run itself, or spec_run.recheck_share with its case, which is told
    here how long the parts take.  ``staged`` and ``switching`` (the whole switching deck) of a two-stage case add
    its windows.  ``last``: this case's nearest record (pace_of), which says more than the circuit's median.
    Without ``trials`` no solver starts."""
    from . import run_budget
    paces, basis = pace_of(deck, trials, last)

    def cost(ranges=None) -> float:
        return sum(n / pace for n, pace in zip(run_budget.stretches(deck, ranges), paces)) / 60
    run = cost()
    parts = {"run": run, "half_step": (recheck(cost=cost) if callable(recheck) else recheck) * run}
    from_windows = None
    if staged:
        paces, from_windows = pace_of(switching, trials)
        # a window is read from its first step on: it is solved as the reading part is (model_compare.switching_deck)
        parts["windows"] = staged["windows_steps"] / paces[bool(run_budget.stretches(switching)[1])] / 60
    out = {"estimate_min": _round(sum(parts.values())), "estimate_parts_min": {k: _round(v) for k, v in parts.items()},
           "estimate_from": basis}
    if from_windows not in (None, basis):
        out["windows_from"] = from_windows
    if "timeout" in (basis, from_windows):
        out["estimate_at_least"] = True
    return out


def waits_text(rows: list[dict]) -> str:
    """The wait for the cases of a preview that have to run, in one sentence; empty when none has an estimate."""
    known = [r for r in rows if r.get("estimate_min") is not None]
    if not known:
        return ""
    total = {}
    for row in known:
        for part, minutes in row["estimate_parts_min"].items():
            total[part] = total.get(part, 0.0) + minutes
    names = {"run": "主仿真", "half_step": "步长减半复核", "windows": "开关短窗"}
    split = "，".join(f"{names[k]} {_about(v)}" for k, v in total.items())
    said = [b for r in known for b in (r["estimate_from"], r.get("windows_from")) if b]
    basis = "；".join(BASIS[b] for b in dict.fromkeys(said))
    missing = f"，另有 {len(rows) - len(known)} 个工况估不出" if len(known) < len(rows) else ""
    least = [r["id"] for r in known if r.get("estimate_at_least") and "id" in r]
    return (f"这些工况估计{'至少要' if any(r.get('estimate_at_least') for r in known) else '共要'} {_about(sum(total.values()))}"
            f"（{split}{missing}）。依据：{basis}" + (f"（{'、'.join(least)}）" if least else "") + "。"
            "没算进去的：中途报积分步长过小时会自动重跑，要重跑几次事先不知道；几批仿真同时跑也会变慢")


def _about(minutes: float) -> str:
    if minutes < 1:
        return f"{max(1, round(minutes * 60))} 秒"
    return f"{minutes:.1f} 分钟" if minutes < 10 else _minutes(minutes)


def _round(minutes: float) -> float:
    return round(minutes, 3 if minutes < 1 else 1)


def case_costs(table: dict, spec: dict | None = None, base_dir=None, profile: str | None = None) -> list[dict]:
    """Each case of the spec as run_design_cases would run it (two stages where it would use them):
    steps, minutes, the time limit of one run.  Without a spec, the circuit's own transient."""
    from . import cycle_record, design_spec, long_run, spec_run, spice
    from .layout import Layout
    lay = Layout.from_dict(table)
    profile = profile or lay.extra.get("profile") or "ieee-double"
    if not spec or not spec.get("conditions"):
        return [{"id": "电路自带的仿真设置", "model": None, **_cost(spice.make_deck(lay, profile, base_dir))}]
    bench = spec_run.bench_of(lay, None)
    lay, bench = spec_run.measured_load(lay, bench)
    inds = {i["id"]: i for i in spec.get("indicators", []) if isinstance(i, dict) and "id" in i}
    rows = []
    for case in design_spec.cases(spec):
        try:
            with long_run.streamed_output(bool(cycle_record.rules_for(case, inds, spec))):
                case_lay, ctx = spec_run.apply_case(lay, bench, case.values, spec, check_rows=False)
                # as run_design_cases runs it: record step, parts, two stages (spec_run.prepare_case)
                deck, staged, marks, _ = spec_run.prepare_case(case_lay, ctx, case, inds, profile, base_dir)
                cycle_record.enable(staged["deck"] if marks is not None else deck, bench, case, inds, spec, ctx["k"])
        except (spec_run.SpecRunError, spice.SpiceError) as exc:
            # the batch will refuse this case as planned (a deck refused by a limit too, e.g. a sampled
            # controller's 20,000 samples): the review says so before anything runs
            rows.append({"id": case.id, "error": spice.brief(exc, 300), "refused": True})
            continue
        except Exception as exc:        # an estimate never stops a review: the run itself reports the problem
            rows.append({"id": case.id, "error": spice.brief(exc, 200)})
            continue
        if marks is not None:
            windows = staged["windows_estimate_min"]
            if staged["pace"] != "measured":
                windows *= staged["pace_steps_per_s"] / PLAN_PACE
            rows.append({"id": case.id, "model": "average", "two_stage": True, **_cost(staged["deck"], windows)})
        else:
            rows.append({"id": case.id, "model": ctx.get("model"), "two_stage": False, **_cost(deck)})
    return rows


def relay_comparators(table: dict, base_dir=None) -> list[dict]:
    """Threshold comparators on a measured signal that reach a controller output with no latch or timer
    between. A select that picks the smaller or larger of the compared signals is a continuous path;
    any separate direct gate driven by the same comparator is still reported."""
    from . import closed_loop
    section = table.get("closed_loop")
    if not isinstance(section, dict) or "control" not in section:
        return []
    _, plan, _ = closed_loop.controller(section["control"], base_dir)
    steps = {st.id: st for st in plan.steps}
    outs_of = {st.id: (st.data["outs"] if st.kind == "fn" else [st.id]) for st in plan.steps}
    owner = {sig: sid for sid, sigs in outs_of.items() for sig in sigs}
    readers: dict[str, list[str]] = {}
    for st in plan.steps:
        for src in st.srcs:
            readers.setdefault(src, []).append(st.id)
    inputs = section.get("inputs") if isinstance(section.get("inputs"), dict) else {}
    outputs = section.get("outputs") if isinstance(section.get("outputs"), dict) else {}

    def measured(signal: str, seen: set) -> set:
        if signal in seen:
            return set()
        seen.add(signal)
        if signal in plan.inputs:
            probe = (inputs.get(signal) or {}).get("probe") if isinstance(inputs.get(signal), dict) else None
            return {probe} if probe else set()
        sid = owner.get(signal)
        return set().union(*(measured(s, seen) for s in steps[sid].srcs)) if sid else set()

    def same(signal: str):
        """A controller input stands for its probe: two inputs reading one probe are one signal."""
        probe = (inputs.get(signal) or {}).get("probe") if isinstance(inputs.get(signal), dict) else None
        return ("probe", probe) if signal in plan.inputs and probe else ("signal", signal)

    def continuous_pick(compare, selector) -> bool:
        if compare.data["fn"] != "compare" or selector.kind != "fn" or selector.data["fn"] != "select":
            return False
        ports = dict(zip(selector.data["names"], selector.srcs))
        return (ports["s"] == outs_of[compare.id][0]
                and {same(ports["a"]), same(ports["b"])} == {same(s) for s in compare.srcs})

    def reached(start: str) -> list[str]:
        found, seen, todo = [], {start}, [start]
        while todo:
            sid = todo.pop()
            for sig in outs_of[sid]:
                if sig in plan.outputs and sig not in found:
                    found.append(sig)
                for nxt in readers.get(sig, []):
                    st = steps[nxt]
                    if sid == start and continuous_pick(steps[start], st):
                        continue
                    if nxt not in seen and not (st.kind == "fn" and st.data["fn"] in HOLDING):
                        seen.add(nxt)
                        todo.append(nxt)
        return found

    found = []
    for st in plan.steps:
        if st.kind != "fn" or st.data["fn"] not in ("hysteresis", "compare"):
            continue
        probes = sorted(set().union(*(measured(s, set()) for s in st.srcs)))
        if not probes:
            continue
        drives = reached(st.id)
        if not drives:
            continue
        params = st.data.get("params") or {}
        found.append({"id": st.id, "fn": st.data["fn"], "measures": probes, "drives": drives,
                      "switches": [s for o in drives for s in (outputs.get(o) or {}).get("switches", [])],
                      "thresholds": sorted(params[k] for k in ("on", "off") if isinstance(params.get(k), (int, float)))})
    return found


def _case_text(row: dict) -> str:
    stage = "平均模型（两段跑的第一段）" if row.get("two_stage") else {"average": "平均模型", "switching": "开关模型"}.get(
        row.get("model"), "")
    pace = "按这台电脑实测的速度" if row["measured"] else f"按每秒约 {PLAN_PACE:,.0f} 步（云端实测的平均模型速度）"
    over = f"，超过单次仿真的时长预算 {_minutes(row['limit_min'])}" if row["minutes"] > row["limit_min"] else ""
    return (f"{row['id']}：{stage}仿真 {_seconds(row['simulated_s'])}，最大步长 {_seconds(row['max_step_s'])}，"
            f"约 {_steps(row['steps'])}；{pace}约 {_minutes(row['minutes'])}{over}")


def _relay_text(c: dict) -> str:
    band = ("迟滞 " + "～".join(f"{x:g}" for x in c["thresholds"])) if c["thresholds"] else "比较"
    to = "、".join(c["drives"]) + (f"（{'、'.join(c['switches'])}）" if c["switches"] else "")
    return f"{c['id']}（{band}，测 {'、'.join(c['measures'])}）→ {to}"


QUESTION = ("每个工况按最大步长和时长要算多少步、大约跑多久，超过一次仿真的时长预算吗？平均模型里按门限直接改变控制器"
            "输出的比较器，被测量会不会因为它的动作来回穿过门限？")
SUGGESTION = ("平均模型没有开关纹波，最大步长取最快控制环时间常数的约十分之一即可；按门限开关功率级来调节的，"
              "改成连续调节（PI 加限幅），或在比较器后加最短导通和关断时间，不让它在平均模型里来回翻")


REFUSED_SUGGESTION = ("开关桥臂能换成平均模型的，长工况由批量自动两段跑（平均模型全程加开关短窗）；不能换的，缩短工况的 duration，"
                      "或只在读数窗口细记录（fine_start／fine_step）")


def review(table: dict, spec: dict | None = None, base_dir=None) -> dict | None:
    """The plan's run-time item (design_flow.review), or None when nothing needs saying."""
    try:
        every = case_costs(table, spec, base_dir)
    except Exception:                   # advice only: a circuit the estimate cannot build is reported by its runs
        every = []
    costs = [r for r in every if "error" not in r]
    # cases the batch will refuse as they stand (spec_run.prepare_case: too long in one piece, no two stages)
    refused = [r for r in every if r.get("refused")]
    try:
        relays = relay_comparators(table, base_dir)
    except Exception:
        relays = []
    over = [r for r in costs if r["minutes"] > r["limit_min"]]
    averaged = [r for r in costs if r.get("model") == "average" and r["minutes"] >= RELAY_SHARE * r["limit_min"]]
    if refused and not over and not (relays and averaged):
        facts = [f"{r['id']}：{r['error']}" for r in refused[:SHOWN]]
        if len(refused) > SHOWN:
            facts.append(f"另有 {len(refused) - SHOWN} 个工况同样跑不了")
        return {"facts": facts, "concern": f"{'、'.join(r['id'] for r in refused)} 照现在的设置批量跑不了",
                "suggestion": REFUSED_SUGGESTION, "costs": costs, "relays": relays, "refused": refused}
    if not over and not (relays and averaged):
        return None
    ranked = sorted(costs, key=lambda r: -r["minutes"])
    named = over[:SHOWN] or ranked[:1]
    named += [r for r in averaged if r not in named][:max(0, SHOWN - len(named))] if relays else []
    rest = [r for r in costs if r not in named]
    facts = [_case_text(r) for r in named]
    if rest:
        facts.append(f"其余 {len(rest)} 个工况各不超过 {_minutes(max(r['minutes'] for r in rest))}")
    if relays:
        facts.append("门限比较器直接改变控制器输出（中间没有锁存或延时）：" + "；".join(_relay_text(c) for c in relays))
    worst = named[0]
    concern = (f"{worst['id']} 约 {_steps(worst['steps'])}，要跑约 {_minutes(worst['minutes'])}"
               + (f"，超过单次仿真的时长预算 {_minutes(worst['limit_min'])}" if worst in over else ""))
    if relays and averaged:
        concern += (f"；平均模型里 {'、'.join(c['id'] for c in relays)} 按门限直接改变控制器输出，"
                    "若来回翻，每次翻转都要补几步小步")
    if refused:
        facts += [f"{r['id']}：{r['error']}" for r in refused[:SHOWN]]
        if len(refused) > SHOWN:
            facts.append(f"另有 {len(refused) - SHOWN} 个工况同样跑不了")
        concern += f"；{'、'.join(r['id'] for r in refused)} 照现在的设置批量跑不了"
    return {"facts": facts, "concern": concern,
            "suggestion": SUGGESTION + (f"；{REFUSED_SUGGESTION}" if refused else ""), "costs": costs,
            "relays": relays, **({"refused": refused} if refused else {})}
