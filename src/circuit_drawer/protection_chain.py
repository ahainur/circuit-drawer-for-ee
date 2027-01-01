"""Protection drawn from its declaration, and the check that a figure still shows the same protection.

``closed_loop.protection`` is what the simulation runs (``closed_loop.protection_lines``).
``add_control_loop(kind="generic")`` draws every protection from that same declaration as its
own small chain (``chain``)::

    latch, reset button:      sense → [Σ] → [filter] → comparator (+) ← trip (−) → S of an SR latch,
                              Reset → R, Q → "Disable S1"
    any of several channels:  sense → filter, one row per channel → [MAX] → comparator (+) ...
    latch, hiccup retry:      ... → comparator → S, Q → "Disable S1", Q → Delay (100 ms under it) → R
    cycle by cycle:           sense → [filter] → comparator ← trip → S of a flip-flop, CLK → R, Q → "Turn off Q1"

drawn as IEEE papers draw them: the comparator's inputs signed, the latch and the flip-flop boxes
with their S, R and Q pins named, the words in English.

and ``mismatches`` reads a control table bound to a circuit against the declaration: a
protection chain whose blocks, links or printed values (trip level, filter time, retry
delay) differ from it, protection-looking blocks that nothing simulates (a comparator,
"锁存", "峰值", "OC_OFF" drawn outside the controller), and lines into a PWM block that
the simulation does not read.  Each one is a "protection-diagram-mismatch" error: the
figure promises a protection the simulation does not run, or hides the one it runs.
"""
from __future__ import annotations

import re

# block id suffixes of a chain, after its prefix ("p" for a single protection, else its name)
MAX_SENSE = 3
ROLES = ("sum", "flt", *(f"flt{j}" for j in range(1, MAX_SENSE + 1)), "max", "trip", "cmp", "latch", "rst", "dly",
         "cbc", "clk")
MAX_PORTS = {2: ("w+0.4", "w-0.4"), 3: ("w+0.8", "w", "w-0.8")}      # inputs of the MAX block, top to bottom
# words that make a drawn block (or a line it starts) a protection; a block the simulation
# runs is never judged by its words
WORDS = re.compile(r"保护|锁存|封锁|关断|复位|重试|自恢复|打嗝|过流|过压|欠压|过温|峰值|逐周期|故障|跳闸|消隐|"
                   r"(?<![A-Za-z])(?:OCP?|OVP?|UVP?|OTP|SD|FAULT|TRIP|BREAK|LATCH|RESET|RST|RETRY|HICCUP|DISABLE|"
                   r"SHUTDOWN|BLANK(?:ING)?)(?![A-Za-z])", re.I)
_DECIMAL = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_NUMBER = re.compile(rf"({_DECIMAL})\s*(\\mu\s*|μ|u|m|k)?\s*([A-Za-zΩΩ]+)")
_SCALE = {"": 1.0, "k": 1e3, "m": 1e-3, "u": 1e-6, "μ": 1e-6, "\\mu": 1e-6}
FILTER_TEXT = "$\\frac{1}{1+sT_{f}}$"


def switch_text(ids, labels) -> str:
    """Print the same circuit labels on both the PWM and the protection output."""
    from .control_loops import _sub
    names = []
    for sid in ids:
        label = labels.get(sid) or ""
        names.append(label[1:-1] if len(label) > 2 and label.startswith("$") and label.endswith("$") else _sub(sid))
    return "$" + ", ".join(names) + "$"


def prefix(item: dict, single: bool) -> str:
    """Block-id prefix of a protection's chain: "p" (pt1, pcmp, platch, ...) for a single one."""
    return "p" if single else item["name"]


def time_text(seconds: float) -> str:
    if seconds >= 1:
        return f"{seconds:g} s"
    if seconds >= 1e-3:
        return f"{round(seconds * 1e3, 6):g} ms"
    return f"{round(seconds * 1e6, 6):g} $\\mu$s"


def chain(item: dict, pre: str, *, sense_texts: list[str], trip_text: str, blocked: str,
          kind: str = "过流") -> tuple[list[tuple], list[dict]]:
    """Blocks [(id, type, text, extra)] and links of one protection's drawing.

    ``item`` is a checked closed_loop protection (mode, combine: sum if absent, filter, press, retry); the texts are
    what the figure prints (the sensed signals, the trip level, the switches it blocks)."""
    blocks: list[tuple] = []
    links: list[dict] = []
    tags = []
    for j, text in enumerate(sense_texts, 1):
        tags.append(f"{pre}t{j}")
        blocks.append((tags[-1], "tag", text, {"style": "meas"}))
    port = f"{tags[0]}.e"
    each = item.get("combine") == "any"
    if each:
        # one row per channel, each with the filter the simulation gives it, into the MAX block
        largest = f"{pre}max"
        ends = []
        for j, tid in enumerate(tags, 1):
            port = f"{tid}.e"
            if item["filter"] > 0:
                blocks.append((f"{pre}flt{j}", "block", FILTER_TEXT, {"size": [1.2, 0.7]}))
                links.append({"from": port, "to": f"{pre}flt{j}.w"})
                port = f"{pre}flt{j}.e"
            ends.append(port)
        blocks.append((largest, "block", "MAX", {"size": [0.9, 1.3 if len(tags) == 2 else 2.2]}))
        links += [{"from": one, "to": f"{largest}.{side}"} for one, side in zip(ends, MAX_PORTS[len(tags)])]
        port = f"{largest}.e"
    elif len(tags) > 1:
        sid = f"{pre}sum"
        blocks.append((sid, "sum", None, {"signs": {"w": "+", **{s: "+" for s in ("n", "s")[:len(tags) - 1]}}}))
        links.append({"from": port, "to": f"{sid}.w"})
        for tid, side in zip(tags[1:], ("n", "s")):
            links.append({"from": f"{tid}.e", "to": f"{sid}.{side}"})
        port = f"{sid}.e"
    if item["filter"] > 0 and not each:
        fid = f"{pre}flt"
        blocks.append((fid, "block", FILTER_TEXT, {"size": [1.2, 0.7]}))
        links.append({"from": port, "to": f"{fid}.w"})
        port = f"{fid}.e"
    # filter 0: the comparator reads the sensed signal directly (a fast hardware trip), and so does the drawing
    level, cmp_id = f"{pre}trip", f"{pre}cmp"
    # the sensed signal above (+) against the trip level below (−), signed outside the flat side as the
    # logic and peak-current comparators are
    blocks += [(level, "tag", trip_text, {"style": "plain"}),
               (cmp_id, "compare", None, {"point": "e", "size": [1.3, 1.3], "signs": {"w+0.42": "+", "w-0.42": "-"}})]
    links += [{"from": port, "to": f"{cmp_id}.w+0.42"}, {"from": f"{level}.e", "to": f"{cmp_id}.w-0.42"}]
    if item["mode"] == "cycle_by_cycle":
        ff, clock = f"{pre}cbc", f"{pre}clk"
        # the flip-flop set by the comparator and cleared by the clock at each period's start
        blocks += [(ff, "block", None, {"size": [1.2, 1.2], "port_labels": {"w": "S", "s": "R", "e": "Q"}}),
                   (clock, "tag", CLOCK_TEXT, {"style": "plain"})]
        links += [{"from": f"{cmp_id}.e", "to": f"{ff}.w"}, {"from": f"{clock}.n", "to": f"{ff}.s"},
                  {"from": f"{ff}.e", "to": [0, 0], "open": True, "label": f"Turn off {blocked}", "label_at": 0.6}]
        return blocks, links
    latch = f"{pre}latch"
    # an SR latch: set by the comparator, reset from below (the button or the retry delay)
    pins = {"w": "S", "e": "Q", **({"s": "R"} if item["press"] or item["retry"] else {})}
    blocks.append((latch, "block", None, {"size": [1.2, 1.2], "port_labels": pins}))
    links.append({"from": f"{cmp_id}.e", "to": f"{latch}.w", "label": "$F_{oc}$" if kind == "过流" else "$F_{ov}$",
                  "label_at": 0.5})
    if item["press"]:
        rst = f"{pre}rst"
        blocks.append((rst, "tag", "Reset", {"style": "plain"}))
        links.append({"from": f"{rst}.n", "to": f"{latch}.s"})
    links.append({"from": f"{latch}.e", "to": [0, 0], "open": True, "label": f"Disable {blocked}", "label_at": 0.6})
    if item["retry"]:
        # the fault timer: started by the latch, it resets the latch a delay later
        dly = f"{pre}dly"
        blocks.append((dly, "block", "Delay", {"size": [1.2, 0.6], "label": time_text(item["retry"])}))
        links += [{"from": f"{latch}.e", "to": f"{dly}.e"}, {"from": f"{dly}.w", "to": f"{latch}.s"}]
    return blocks, links


# ---- peak current mode -------------------------------------------------------------------
PEAK_ROLES = ("sum", "err", "ramp", "cmp", "ff", "clk")
PEAK_RAMP_TEXT = "Ramp"
CLOCK_TEXT = PEAK_CLOCK_TEXT = "CLK"


def peak_prefix(output: str) -> str:
    """Block-id prefix of a peak-current-mode output's chain: its command block's id + "pk"."""
    return f"{output}pk"


def peak_chain(output: str, *, sense_texts: list[str], slope: float, blocked: str,
               enable: str | None = None) -> tuple[list[tuple], list[dict]]:
    """Blocks [(id, type, text, extra)] and links of a peak-current-mode output (closed_loop.peak_lines)::

        slope > 0:  command → Σ (+) ← sensed current from below (−) → comparator (−) ← 斜坡补偿 (+)
        slope = 0:  command → comparator (−) ← sensed current (+)
        comparator → R of the flip-flop, CLK → S, Q → "S1"
        enable:     the logic signal's port → EN of the flip-flop, from above (Q is held off while it is 0)

    The comparator turns the switch off once i + ramp reaches the command, i.e. once the ramp
    reaches i_c − i.  Drawn this way the command runs on along its row into the comparator's
    lower input, the current hangs under Σ as a loop's feedback does and the one tag beside the
    upper input stands level with it (arrange: a tag into an offset port stands just left of
    it), so modules stacked one under another keep their rows.  Several sensed currents are
    summed first."""
    pre = peak_prefix(output)
    blocks: list[tuple] = []
    links: list[dict] = []
    tags = []
    for j, text in enumerate(sense_texts, 1):
        tags.append(f"{pre}t{j}")
        blocks.append((tags[-1], "tag", text, {"style": "meas"}))
    sense = f"{tags[0]}.n" if slope else f"{tags[0]}.e"
    if len(tags) > 1:
        sid = f"{pre}sum"
        blocks.append((sid, "sum", None, {"signs": {"w": "+", **{s: "+" for s in ("n", "s")[:len(tags) - 1]}}}))
        links.append({"from": f"{tags[0]}.e", "to": f"{sid}.w"})
        for tid, side in zip(tags[1:], ("n", "s")):
            links.append({"from": f"{tid}.e", "to": f"{sid}.{side}"})
        sense = f"{sid}.e"
    cmp_id, ff, clock = f"{pre}cmp", f"{pre}ff", f"{pre}clk"
    level = f"{output}.e"
    if slope:
        err, ramp = f"{pre}err", f"{pre}ramp"
        blocks += [(err, "sum", None, {"signs": {"w": "+", "s": "-"}}),
                   (ramp, "tag", PEAK_RAMP_TEXT, {"style": "plain"})]
        links += [{"from": level, "to": f"{err}.w"}, {"from": sense, "to": f"{err}.s"}]
        level, other = f"{err}.e", f"{ramp}.e"
    else:
        other = sense
    # the comparator as the logic and protection ones, its signs printed outside the flat side;
    # the flip-flop a box with its R, S and Q pins named inside, larger for a fourth: in the smaller box EN ran into
    # R and Q once a long controller printed at 0.7 of full scale, and the table did not load
    blocks += [(cmp_id, "compare", None, {"point": "e", "size": [1.3, 1.4], "signs": {"w+0.5": "+", "w-0.5": "-"}}),
               (ff, "block", None, {"size": [1.6, 1.8] if enable else [1.2, 1.4], "port_labels": {
                   "w": "R", "s": "S", "e": "Q", **({"n": "EN"} if enable else {})}}),
               (clock, "tag", PEAK_CLOCK_TEXT, {"style": "plain"})]
    links += [{"from": other, "to": f"{cmp_id}.w+0.5"}, {"from": level, "to": f"{cmp_id}.w-0.5"},
              {"from": f"{cmp_id}.e", "to": f"{ff}.w"}, {"from": f"{clock}.n", "to": f"{ff}.s"},
              {"from": f"{ff}.e", "to": [0, 0], "open": True, "label": blocked, "label_at": 0.6}]
    if enable:
        links.append({"from": enable, "to": f"{ff}.n"})
    return blocks, links


def _enable_port(loop, out: str) -> str | None:
    """The port an output's EN line starts at, for the chain the simulation runs (only its block counts)."""
    return f"{loop.enables[out].split('.')[0]}.e" if out in loop.enables else None


def _through_labels(edges: list, blocks: dict) -> list:
    """``edges`` with a net-label tag (one that a line runs into, or that reads a port by name) replaced
    by the block it stands for: an EN drawn as a pair of labels is the same line."""
    feeds = {b: a for a, b, _ in edges if (blocks.get(b) or {}).get("type") == "tag"}
    feeds.update({bid: str(blk["reads"]).split(".")[0] for bid, blk in blocks.items() if blk.get("reads")})

    def source(a):
        seen = set()
        while a in feeds and a not in seen:
            seen.add(a)
            a = feeds[a]
        return a
    return [(source(a), b, pin) for a, b, pin in edges]


def _peak_problems(raw: dict, loop, blocks: dict, edges: list, stubs: dict, probes: dict,
                   switch_labels) -> tuple[list[str], set[str]]:
    """Each peak-current-mode output's drawn chain against closed_loop.outputs (problems, claimed ids)."""
    problems: list[str] = []
    claimed: set[str] = set()
    for out, cfg in loop.outputs.items():
        if cfg.get("modulation") != "peak_current":
            continue
        pre = peak_prefix(out)
        want, want_links = peak_chain(out, sense_texts=[""] * len(cfg["sense"]), slope=cfg["slope"], blocked="",
                                      enable=_enable_port(loop, out))
        types = {bid: kind for bid, kind, _, _ in want}
        possible = {f"{pre}t{j}" for j in range(1, MAX_SENSE + 1)} | {pre + role for role in PEAK_ROLES}
        drawn = sorted(bid for bid in possible if bid in blocks)
        name = f"{out}（峰值电流模式）"
        if not drawn:
            problems.append(f"{name}：图上没有画峰值电流比较（指令 − 电流 → 比较器 ← 斜坡，比较器 → RS 触发器 ← 时钟），"
                            f"{out} 画出来像占空比，读者看不出这是峰值电流模式")
            continue
        claimed |= set(drawn)
        for bid, kind in types.items():
            if bid not in blocks:
                problems.append(f"{name}：图上缺 {bid}（{_peak_role(bid, pre)}），按 closed_loop.outputs.{out} 应画出")
            elif blocks[bid].get("type", "block") != kind:
                problems.append(f"{name}：{bid} 应是 {kind}（{_peak_role(bid, pre)}），图上是 "
                                f"{blocks[bid].get('type', 'block')}「{blocks[bid].get('text', '')}」")
        for bid in drawn:
            if bid not in types:
                problems.append(f"{name}：图上多了 {bid}「{blocks[bid].get('text', '')}」（{_peak_role(bid, pre)}），"
                                + ("slope 为 0，仿真没有斜坡补偿" if bid in (pre + "err", pre + "ramp")
                                   else "仿真里没有这一环节"))
        labels = cfg.get("sense_labels") or {}
        for j, probe in enumerate(cfg["sense"], 1):
            bid = f"{pre}t{j}"
            if bid not in blocks:
                continue
            text = blocks[bid].get("text") or ""
            if probe in labels:
                agrees = _plain(text) == _plain(labels[probe])
            elif probes:
                agrees = _legacy_sensor(text, probes.values(), blocks, loop.inputs) == {probe}
            else:
                continue
            if not agrees:
                problems.append(f"{name}：{bid} 检测量「{text}」与通道 {probe} 对不上，请核对 sense 和 sense_labels")
        chain_ids = set(types) | set(drawn)
        expected = {(lk["from"].split(".")[0], lk["to"].split(".")[0]) for lk in want_links if isinstance(lk["to"], str)}
        ff = pre + "ff"
        present = set()
        for a, b, pin in edges:
            if b not in chain_ids and not (a in chain_ids and a != out):
                continue
            pair = (a, b)
            present.add(pair)
            if pair in expected:
                if b == pre + "cmp" and _polarity(blocks[b], *pin) != ("-" if a in (out, pre + "err") else "+"):
                    problems.append(f"{name}：{a} → {b} 比较器输入极性不符；指令（减电流）接负端，"
                                    "斜坡补偿（没有斜坡时是电流）接正端")
                if b == pre + "err" and (blocks[b].get("signs") or {}).get(pin[0]) != ("+" if a == out else "-"):
                    problems.append(f"{name}：{a} → {b} 符号不符；指令接正端，检测电流接负端")
                if b == pre + "sum" and (blocks[b].get("signs") or {}).get(pin[0]) != "+":
                    problems.append(f"{name}：{a} → {b} 几路检测电流求和都接正端")
                continue
            problems.append(f"{name}：多了连线 {a} → {b}，" + _undeclared(out, pin))
        for a, b in sorted(expected - present):
            if a in blocks and b in blocks:
                problems.append(f"{name}：缺连线 {a} → {b}（{_peak_role(b, pre)}）")
        problems += _pin_problems(name, want, want_links, blocks, edges, lambda bid: _peak_role(bid, pre))
        if ff in blocks and ff not in stubs:
            problems.append(f"{name}：{ff} 的输出没有画出去（驱动哪些开关）")
        elif ff in stubs and switch_labels is not None:
            ids = cfg["switches"] + cfg["complement"]
            want_names = _switch_names(switch_text(ids, switch_labels))
            printed = [str(l.get("label") or "") for l in raw.get("links", []) if l.get("open")
                       and isinstance(l.get("from"), str) and l["from"].split(".")[0] == ff]
            drawn_names = set()
            for label in [*printed, stubs[ff].get("label") or ""]:
                drawn_names.update(_switch_names(label))
            if drawn_names != want_names:
                problems.append(f"{name}：{ff} 画出的驱动对象 {sorted(drawn_names)} 与实际开关 {sorted(want_names)} 不一致")
    return problems, claimed


def drive_signals(control: dict, outputs: dict) -> dict[str, str]:
    """{signal of the control diagram that runs to the gates: output of closed_loop it belongs to}.

    An output is named after its command block.  In a PWM output that block is the modulator, so the gates hang on
    it; with peak current mode or hysteresis control it only gives the current command, and the gates hang on the
    flip-flop's Q or the hysteresis block at the end of the chain."""
    drawn = {b.get("id") for b in control.get("blocks") or [] if isinstance(b, dict)}
    out = {}
    for name, cfg in outputs.items():
        kind = cfg.get("modulation") if isinstance(cfg, dict) else None
        last = f"{peak_prefix(name)}ff" if kind == "peak_current" else f"{hyst_prefix(name)}hys" if kind == "hysteresis" else name
        if last != name and last not in drawn:
            raise ValueError(f"{name} 是{'峰值电流' if kind == 'peak_current' else '滞环电流'}控制，驱动从{'触发器' if kind == 'peak_current' else '滞环比较'} "
                             f"{last} 引出，控制图上没有这个方块；先用 add_control_loop 重画控制图")
        out[last] = name
    return out


# ---- hysteresis current control ------------------------------------------------------------
HYST_ROLES = ("sum", "err", "hys")


def hyst_prefix(output: str) -> str:
    """Block-id prefix of a hysteresis-current-control output's chain: its command block's id + "hy"."""
    return f"{output}hy"


def band_text(band: float) -> str:
    """The label under the hysteresis block: half the band either side of the command."""
    return f"$\\pm {round(band / 2, 6):g}$ A"


def hysteresis_chain(output: str, *, sense_texts: list[str], band: float, blocked: str,
                     enable: str | None = None) -> tuple[list[tuple], list[dict]]:
    """Blocks and links of a hysteresis-current-control output (closed_loop.hysteresis_lines)::

        command → Σ (+) ← sensed current from below (−) → hysteresis (±band/2 under it) → "S1"

    Several sensed currents are summed first, as in peak_chain; ``enable`` (a logic signal's port)
    runs into the hysteresis block from above, named EN on the line."""
    pre = hyst_prefix(output)
    blocks: list[tuple] = []
    links: list[dict] = []
    tags = []
    for j, text in enumerate(sense_texts, 1):
        tags.append(f"{pre}t{j}")
        blocks.append((tags[-1], "tag", text, {"style": "meas"}))
    sense = f"{tags[0]}.n"
    if len(tags) > 1:
        sid = f"{pre}sum"
        blocks.append((sid, "sum", None, {"signs": {"w": "+", **{s: "+" for s in ("n", "s")[:len(tags) - 1]}}}))
        links.append({"from": f"{tags[0]}.e", "to": f"{sid}.w"})
        for tid, side in zip(tags[1:], ("n", "s")):
            links.append({"from": f"{tid}.e", "to": f"{sid}.{side}"})
        sense = f"{sid}.e"
    err, hys = f"{pre}err", f"{pre}hys"
    blocks += [(err, "sum", None, {"signs": {"w": "+", "s": "-"}}),
               (hys, "block", None, {"size": [0.8, 0.6], "icon": "hysteresis", "label": band_text(band)})]
    links += [{"from": f"{output}.e", "to": f"{err}.w"}, {"from": sense, "to": f"{err}.s"},
              {"from": f"{err}.e", "to": f"{hys}.w"},
              {"from": f"{hys}.e", "to": [0, 0], "open": True, "label": blocked, "label_at": 0.6}]
    if enable:
        links.append({"from": enable, "to": f"{hys}.n", "label": "EN"})
    return blocks, links


def _hyst_problems(raw: dict, loop, blocks: dict, edges: list, stubs: dict, probes: dict,
                   switch_labels) -> tuple[list[str], set[str]]:
    """Each hysteresis-current-control output's drawn chain against closed_loop.outputs, as
    _peak_problems: the blocks, the band printed under the comparator, the sensed currents, the
    links and their signs, and the switches the comparator drives."""
    problems: list[str] = []
    claimed: set[str] = set()
    roles = {"sum": "电流求和", "err": "指令减电流", "hys": "滞环比较器"}
    for out, cfg in loop.outputs.items():
        if cfg.get("modulation") != "hysteresis":
            continue
        pre = hyst_prefix(out)
        name = f"{out}（滞环电流控制）"
        want, want_links = hysteresis_chain(out, sense_texts=[""] * len(cfg["sense"]), band=cfg["band"], blocked="",
                                            enable=_enable_port(loop, out))
        types = {bid: kind for bid, kind, _, _ in want}
        role = lambda bid: roles.get(bid[len(pre):], "检测电流")
        possible = {f"{pre}t{j}" for j in range(1, MAX_SENSE + 1)} | {pre + r for r in HYST_ROLES}
        drawn = sorted(bid for bid in possible if bid in blocks)
        if not drawn:
            problems.append(f"{name}：图上没有画滞环比较（指令 − 电流 → 滞环 → 开关），{out} 画出来像占空比，"
                            "读者看不出这是滞环电流控制")
            continue
        claimed |= set(drawn)
        for bid, kind in types.items():
            if bid not in blocks:
                problems.append(f"{name}：图上缺 {bid}（{role(bid)}），按 closed_loop.outputs.{out} 应画出")
            elif blocks[bid].get("type", "block") != kind:
                problems.append(f"{name}：{bid} 应是 {kind}（{role(bid)}），图上是 "
                                f"{blocks[bid].get('type', 'block')}「{blocks[bid].get('text', '')}」")
        for bid in drawn:
            if bid not in types:
                problems.append(f"{name}：图上多了 {bid}「{blocks[bid].get('text', '')}」（{role(bid)}），仿真里没有这一环节")
        hys = pre + "hys"
        if hys in blocks and _plain(blocks[hys].get("label") or "") != _plain(band_text(cfg["band"])):
            problems.append(f"{name}：{hys} 印的滞环「{blocks[hys].get('label') or ''}」与仿真的 band {cfg['band']:g} A"
                            f"（{band_text(cfg['band'])}）对不上")
        labels = cfg.get("sense_labels") or {}
        for j, probe in enumerate(cfg["sense"], 1):
            bid = f"{pre}t{j}"
            if bid not in blocks:
                continue
            text = blocks[bid].get("text") or ""
            if probe in labels:
                agrees = _plain(text) == _plain(labels[probe])
            elif probes:
                agrees = _legacy_sensor(text, probes.values(), blocks, loop.inputs) == {probe}
            else:
                continue
            if not agrees:
                problems.append(f"{name}：{bid} 检测量「{text}」与通道 {probe} 对不上，请核对 sense 和 sense_labels")
        chain_ids = set(types) | set(drawn)
        expected = {(lk["from"].split(".")[0], lk["to"].split(".")[0]) for lk in want_links if isinstance(lk["to"], str)}
        present = set()
        for a, b, pin in edges:
            if b not in chain_ids and not (a in chain_ids and a != out):
                continue
            present.add((a, b))
            if (a, b) in expected:
                if b == pre + "err" and (blocks[b].get("signs") or {}).get(pin[0]) != ("+" if a == out else "-"):
                    problems.append(f"{name}：{a} → {b} 符号不符；指令接正端，检测电流接负端")
                if b == pre + "sum" and (blocks[b].get("signs") or {}).get(pin[0]) != "+":
                    problems.append(f"{name}：{a} → {b} 几路检测电流求和都接正端")
                if b == hys and (pin[0] == "n") != (a != pre + "err"):
                    problems.append(f"{name}：{a} → {b} 接在 {pin[0]} 端；误差从左边进、使能（EN）从上边进")
                continue
            problems.append(f"{name}：多了连线 {a} → {b}，" + _undeclared(out, pin))
        for a, b in sorted(expected - present):
            if a in blocks and b in blocks:
                problems.append(f"{name}：缺连线 {a} → {b}（{role(b)}）")
        if hys in blocks and hys not in stubs:
            problems.append(f"{name}：{hys} 的输出没有画出去（驱动哪些开关）")
        elif hys in stubs and switch_labels is not None:
            want_names = _switch_names(switch_text(cfg["switches"] + cfg["complement"], switch_labels))
            printed = [str(l.get("label") or "") for l in raw.get("links", []) if l.get("open")
                       and isinstance(l.get("from"), str) and l["from"].split(".")[0] == hys]
            got = set()
            for label in [*printed, stubs[hys].get("label") or ""]:
                got.update(_switch_names(label))
            if got != want_names:
                problems.append(f"{name}：{hys} 画出的驱动对象 {sorted(got)} 与实际开关 {sorted(want_names)} 不一致")
    return problems, claimed


def _undeclared(out: str, pin) -> str:
    if pin[0] == "n":
        return (f"控制表 code.enables 里没有 {out} 的使能，仿真不执行；使能由 output.enable 声明，图和仿真一起生成")
    return f"closed_loop.outputs.{out} 里没有，仿真不执行"


def _peak_role(bid: str, pre: str) -> str:
    role = bid[len(pre):]
    return {"sum": "电流求和", "err": "指令减电流", "ramp": "斜坡补偿", "cmp": "峰值电流比较器", "ff": "RS 触发器",
            "clk": "周期时钟"}.get(role, "检测电流" if role.startswith("t") else role)


# ---- the check ------------------------------------------------------------------------
def _plain(text: str) -> str:
    """Remove TeX presentation commands while keeping the signal name, sign and unit."""
    return re.sub(r"\\(?:mathrm|text|rm)\b|\\[,!; ]|[{}_$]", "", text).replace("−", "-").replace("µ", "μ").strip()


def _symbol(text: str) -> str:
    return "".join(_plain(text).split()).casefold()


def _legacy_sensor(text, probes, blocks, inputs):
    """Resolve old tags from the probe name, part or a bound input bearing the same label."""
    tag = _symbol(text)
    exact, numbered = set(), set()
    for probe in probes:
        name = probe["name"]
        aliases = {_symbol(name)}
        if probe.get("kind") == "current" and isinstance(probe.get("element"), str):
            aliases.add("i" + _symbol(probe["element"]))
        aliases.update(_symbol(blocks[b].get("text") or "") for b, cfg in inputs.items()
                       if cfg.get("probe") == name and b in blocks)
        if tag and tag in aliases:
            exact.add(name)
        elif any(a and tag.startswith(a) and tag[len(a):].isdigit() for a in aliases):
            # e.g. a circuit's only iQ probe shown as i_{Q1}.
            numbered.add(name)
    return exact or numbered


def _polarity(block, side, offset):
    from .control.ai_structure import endpoint
    for ref, text in {**(block.get("signs") or {}), **(block.get("port_labels") or {})}.items():
        _, s, d = endpoint(f"b.{ref}")
        if s == side and abs(d - offset) < 1e-6 and _plain(text) in ("+", "-"):
            return _plain(text)
    return "+" if offset > 0 else "-" if offset < 0 else None


def _pin_problems(name: str, want: list[tuple], want_links: list[dict], blocks: dict, edges: list,
                  role) -> list[str]:
    """A latch's or flip-flop's printed S, R, Q against the chain the simulation runs: the pin names
    where the generator prints them, and each line on the pin the simulation gives it.  A figure
    drawn before the pins were named (a box with text) is read by its lines only."""
    from .control.ai_structure import endpoint
    from .control.functions import _pin_text
    problems = []
    for bid, _, _, block_fields in want:
        pins = block_fields.get("port_labels")
        if not pins or bid not in blocks:
            continue
        printed = blocks[bid].get("port_labels") or {}
        if printed and ({endpoint(f"b.{k}")[1:]: _pin_text(v) for k, v in printed.items()}
                        != {endpoint(f"b.{k}")[1:]: _pin_text(v) for k, v in pins.items()}):
            problems.append(f"{name}：{bid}（{role(bid)}）印的管脚 {printed} 与仿真不符，应为 {pins}"
                            "（S 置位、R 复位、Q 输出）")
        for lk in want_links:
            if not isinstance(lk["to"], str) or lk["to"].split(".")[0] != bid:
                continue
            src, (_, side, _) = lk["from"].split(".")[0], endpoint(lk["to"])
            for a, b, pin in edges:
                if (a, b) == (src, bid) and pin[0] != side:
                    problems.append(f"{name}：{src} → {bid} 接在 {pin[0]} 端，仿真里它接 {pins.get(side, side)} 端（{side}）")
    return problems


def _switch_names(label):
    return {_plain(s) for s in re.sub(r"^(关断|封锁|Turn off|Disable)\s*", "", label).split(",") if _plain(s)}


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-6 * max(abs(a), abs(b), 1e-12)


def _graph(raw: dict):
    """Edges retain the destination pin so the checker can distinguish comparator polarities."""
    from .control.ai_structure import endpoint
    from .control.arrange import loose_structure
    try:
        structure, stubs, _ = loose_structure(raw)
    except (ValueError, KeyError, TypeError, AttributeError):
        return [], {}
    edges = []
    for link in structure["links"]:
        try:
            (a, _, _), (b, side, offset) = endpoint(link["from"]), endpoint(link["to"])
        except ValueError:
            continue
        edges.append((a, b, (side, offset)))
    return edges, {ref.split(".")[0]: fields for ref, fields in stubs.items()}


def mismatches(raw: dict, loop, probe_defs=(), switch_labels=None) -> list[str]:
    """Where a controller's drawing and its simulated protection part ways (see the module text).

    ``raw`` is the control table, ``loop`` the closed_loop.Loop that runs it."""
    if not isinstance(raw, dict):
        return []
    blocks = {b["id"]: b for b in raw.get("blocks") or [] if isinstance(b, dict) and isinstance(b.get("id"), str)}
    edges, stubs = _graph(raw)
    labels: dict[str, list[str]] = {}
    for link in raw.get("links") or []:
        if isinstance(link, dict) and link.get("label") and isinstance(link.get("from"), str):
            labels.setdefault(link["from"].split(".")[0], []).append(str(link["label"]))
    for bid, fields in stubs.items():
        if fields.get("label"):
            labels.setdefault(bid, []).append(str(fields["label"]))
    plan = loop.plan
    simulated = set(plan.inputs) | {st.id for st in plan.steps}
    simulated |= {s.split(".")[0] for st in plan.steps for s in st.srcs}
    prot = loop.protection or {"items": [], "single": True}
    probes = {p["name"]: p for p in probe_defs if isinstance(p, dict) and isinstance(p.get("name"), str)}
    problems: list[str] = []
    claimed: set[str] = set()
    ends: dict[str, set[str]] = {}       # latch / limit block -> the outputs it may be wired into
    for item in prot["items"]:
        pre = prefix(item, prot["single"])
        possible = {f"{pre}t{j}" for j in range(1, MAX_SENSE + 1)} | {pre + role for role in ROLES}
        drawn = sorted(bid for bid in possible if bid in blocks)
        if not drawn:
            continue        # this protection is left out of the figure; it still runs
        want, want_links = chain(item, pre, sense_texts=[""] * len(item["sense"]), trip_text="", blocked="")
        types = {bid: kind for bid, kind, _, _ in want}
        name = item["signal"]
        claimed |= set(drawn)
        aliases = item["sense_labels"]
        for probe in aliases.keys() - set(item["sense"]):
            problems.append(f"{name}：图上标注的检测通道 {probe} 不在 protection.sense 中")
        for j, probe in enumerate(item["sense"], 1):
            bid = f"{pre}t{j}"
            if bid not in blocks:
                continue
            text = blocks[bid].get("text") or ""
            if probe in aliases:
                named = {n for n in probes if _symbol(n) == _symbol(text)}
                agrees = _plain(text) == _plain(aliases[probe]) and (len(named) != 1 or probe in named)
            elif probes:
                agrees = _legacy_sensor(text, probes.values(), blocks, loop.inputs) == {probe}
            else:
                continue  # a caller that only knows probe names cannot resolve legacy captions
            if not agrees:
                problems.append(f"{name}：{bid} 检测量「{text}」与通道 {probe} 对不上，请核对 sense 和 sense_labels")
        for bid, kind in types.items():
            if bid not in blocks:
                problems.append(f"{name}：图上缺 {bid}（{_role(bid, pre)}），按 closed_loop.protection 应画出")
            elif blocks[bid].get("type", "block") != kind:
                problems.append(f"{name}：{bid} 应是 {kind}（{_role(bid, pre)}），图上是 "
                                f"{blocks[bid].get('type', 'block')}「{blocks[bid].get('text', '')}」")
        for bid in drawn:
            if bid not in types:
                problems.append(f"{name}：图上多了 {bid}「{blocks[bid].get('text', '')}」（{_role(bid, pre)}），"
                                "closed_loop.protection 里没有这一环节，仿真不执行")
        chain_ids = set(types) | set(drawn)
        expected = {(lk["from"].split(".")[0], lk["to"].split(".")[0])
                    for lk in want_links if isinstance(lk["to"], str)}
        measuring = {bid for bid in types if bid.startswith((f"{pre}t", f"{pre}flt")) or bid in (f"{pre}sum", f"{pre}max")}
        end = f"{pre}cbc" if item["mode"] == "cycle_by_cycle" else f"{pre}latch"
        ends[end] = set(item["outputs"])
        present = set()
        for a, b, pin in edges:
            if a not in chain_ids and b not in chain_ids:
                continue
            pair = (a, b)
            present.add(pair)
            if pair in expected:
                if b == pre + "cmp" and _polarity(blocks[b], *pin) != ("-" if a == pre + "trip" else "+"):
                    problems.append(f"{name}：{a} → {b} 比较器输入极性不符；检测量接正端，动作值接负端")
                if b == pre + "sum" and (blocks[b].get("signs") or {}).get(pin[0]) != "+":
                    problems.append(f"{name}：{a} → {b} 检测量求和必须接正端")
                continue
            if a == end and b in item["outputs"]:
                continue        # the trip wired into the PWM block it blocks
            if (a in measuring and b not in chain_ids and b not in loop.outputs
                    and not _looks_protective(blocks.get(b), labels.get(b))):
                continue        # the measured value shown elsewhere (a display)
            problems.append(f"{name}：多了连线 {a} → {b}，closed_loop.protection 里没有，仿真不执行")
        for a, b in sorted(expected - present):
            if a in blocks and b in blocks:
                problems.append(f"{name}：缺连线 {a} → {b}（{_role(b, pre)}）")
        wired = {b for a, b, _ in edges if a == end and b in item["outputs"]}
        if end in blocks and end not in stubs and not wired:
            problems.append(f"{name}：{end} 的输出没有画出去（封锁哪些开关）")
        elif end not in stubs and wired != set(item["outputs"]):
            problems.append(f"{name}：{end} 缺少到输出 {sorted(set(item['outputs']) - wired)} 的关断连线")
        elif end in stubs and switch_labels is not None:
            def targets(outputs):
                ids = [sw for out in outputs for sw in loop.outputs[out]["switches"] + loop.outputs[out]["complement"]]
                return _switch_names(switch_text(ids, switch_labels))

            printed = [str(l.get("label") or "") for l in raw.get("links", []) if l.get("open")
                       and isinstance(l.get("from"), str) and l["from"].split(".")[0] == end]
            drawn_targets = targets(wired)
            for label in [*printed, stubs[end].get("label") or ""]:
                drawn_targets.update(_switch_names(label))
            if drawn_targets != targets(item["outputs"]):
                problems.append(f"{name}：{end} 画出的关断对象 {sorted(drawn_targets)} 与实际开关 "
                                f"{sorted(targets(item['outputs']))} 不一致")
        problems += _pin_problems(name, want, want_links, blocks, edges, lambda bid: _role(bid, pre))
        problems += _printed(item, pre, blocks, probes)
    named = _through_labels(edges, blocks) if loop.enables else edges
    peak, peak_ids = _peak_problems(raw, loop, blocks, named, stubs, probes, switch_labels)
    problems += peak
    claimed |= peak_ids
    hyst, hyst_ids = _hyst_problems(raw, loop, blocks, named, stubs, probes, switch_labels)
    problems += hyst
    claimed |= hyst_ids
    for bid, block in blocks.items():
        if bid in claimed or bid in simulated or not _looks_protective(block, labels.get(bid)):
            continue
        problems.append(f"图上的 {bid}「{block.get('text') or block.get('type')}」像保护环节，但不是 closed_loop.protection "
                        "里任何一条保护的一部分，仿真不执行")
    steps = {st.id: st for st in plan.steps}
    for out in loop.outputs:
        st = steps.get(out)
        read = {s.split(".")[0] for s in st.srcs} if st else set()
        for a, b, _ in edges:
            if b == out and a not in read and out not in ends.get(a, set()):
                problems.append(f"连进输出方块 {out} 的 {a} → {out} 不进仿真（{out} 只读 {sorted(read) or '无'}）：门极上的保护"
                                "要写进 closed_loop.protection，由生成器画")
    return list(dict.fromkeys(problems))


def _role(bid: str, pre: str) -> str:
    role = bid[len(pre):]
    return {"sum": "检测量求和", "max": "取最大的一路", "flt": "检测滤波", "trip": "动作值", "cmp": "比较器", "latch": "锁存",
            "rst": "复位按钮", "dly": "动作后延时复位", "cbc": "逐周期限流", "clk": "周期时钟"}.get(
        role, "检测滤波" if role.startswith("flt") else "检测量" if role.startswith("t") else role)


def _looks_protective(block: dict | None, labels: list[str] | None) -> bool:
    if not block:
        return False
    if block.get("type") == "compare":
        return True
    return any(WORDS.search(str(t)) for t in [block.get("text") or "", block.get("label") or "", *(labels or [])])


def _printed(item: dict, pre: str, blocks: dict, probes: dict) -> list[str]:
    """The trip level, filter time and retry delay the chain prints, against the declaration."""
    out = []
    units = {"current": "A", "voltage": "V"}
    measured = {units[p["kind"]] for n in item["sense"] if (p := probes.get(n)) and p.get("kind") in units}
    if len(measured) > 1:
        out.append(f"{item['signal']}：检测量包含电压和电流，动作值没有统一的单位")
    largest = blocks.get(f"{pre}max") if item.get("combine") == "any" else None
    if largest and _plain(largest.get("text") or "").upper() != "MAX":
        out.append(f"{item['signal']}：{pre}max 应是取最大值的 MAX，图上写的是「{largest.get('text') or ''}」")
    checks = [(f"{pre}trip", item["trip"], measured or ("A", "V"), "动作值"),
              *((f"{pre}flt{j}", item["filter"], ("s",), "滤波时间常数") for j in ("", *range(1, MAX_SENSE + 1))),
              (f"{pre}dly", item["retry"], ("s",), "重试延时")]
    for bid, value, units, what in checks:
        if bid not in blocks or value is None:
            continue
        # the retry delay is printed under its Delay box; older figures wrote it in the box
        text = " ".join(str(blocks[bid].get(k) or "") for k in ("text", "label")).strip()
        plain = re.sub(r"([+-])\s+(?=[.\d])", r"\1", _plain(text))
        printed = _NUMBER.findall(plain)
        if (any(unit not in units or not _same(float(n) * _SCALE[prefix.strip()], value)
                for n, prefix, unit in printed)
                or re.fullmatch(_DECIMAL, plain) and not _same(float(plain), value)):
            out.append(f"{item['signal']}：{bid} 印的{what}「{text}」与 closed_loop.protection 的 {value:g} 不一致")
    return out
