"""Do the changes of the channels summed by a protection (or a current comparator) cancel in this very circuit?

A protection's ``sense`` with several channels compares their SUM with the trip level.  Two channels that
always carry the same current in opposite directions add up to nothing, and an over-current in them is not seen:
the two halves of a split resonant capacitor (12-28 LLC rehearsal: Cr1 from the bus to the tank, Cr2 from
the tank to ground), a part and the one in series with it read the other way round, the three line currents
of a circuit without a neutral.

``check`` reads the sums out of the netlist the simulation runs and asks the wiring, not a run: whatever
the switches do, does the sum stay near zero?  Every part that is not a plain R, L, C, transformer or
controlled source (switches, diodes, averaged legs, loads) is replaced by a random conductance with a random
current beside it, the DC sources hold their voltage, and the small-signal currents are solved from a
thousandth of the switching frequency to thirty times it.  The sum over the largest channel, at the worst of
the frequencies that carry the channels' currents, says how much of a current the protection sees: below
``CANCELS`` it is flagged, below ``OPPOSED`` it is told, and module currents in parallel stay above one.  What
this cannot read (a netlist it cannot solve, a part it does not know) is said, never passed as fine.

This is a screening of CHANGES at a few frequencies.  The DC part, the initial values and the transients are not in
it, so it never says whether the protection trips: the voltages of the two halves above change against each other too,
and their sum is the bus voltage, which passes an over-voltage level very well (review, 12-29: 420 V over a
trip of 400 V in 1.65 us, with a ratio of 1e-17).
"""
from __future__ import annotations

import math
import re

import numpy as np

CANCELS = 0.25            # sum over the largest channel: below this a change of one of them hardly shows in the sum
OPPOSED = 0.75            # below this the channels work against each other
CARRIES = 0.05            # a frequency counts when the channels carry this much of their largest current there
SPAN = (1e-3, 0.03, 0.3, 1.0, 3.0, 30.0)     # of the switching frequency
DRAWS, STATES = 4, 3      # random currents per set of conductances, sets of conductances
FALLBACK_HZ = 1e5         # a circuit that names no switching frequency
_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_TERM = re.compile(rf"([+-]?)\s*(?:({_NUMBER})\s*\*\s*)?(?:(i)\((\w+)\)|v\((\w+)(?:\s*,\s*(\w+))?\))", re.I)

_GROUND = re.compile(r"[+-]?\s*0(?![\w.])\s*")


class Unreadable(ValueError):
    """The netlist has something this check does not know."""


def _lines(text: str) -> list[list[str]]:
    joined = re.sub(r"\n[ \t]*\+", " ", text)
    out = []
    for line in joined.splitlines():
        if line.strip().lower().startswith((".control", ".end")):
            break
        if line.strip() and line[0].isalpha():
            out.append(line.split())
    return out


def _power_part(rows: list[list[str]], nodes: set[str]) -> list[list[str]]:
    """The elements wired to the drawn pins, through any node but ground; the controller hangs on ground alone."""
    ends = {"M": (1, 3), "Q": (1, 3), "J": (1, 3), "T": (1, 2, 3, 4)}
    seen, kept = {n.lower() for n in nodes} - {"0"}, {}
    grown = True
    while grown:
        grown = False
        for k, row in enumerate(rows):
            if k in kept or row[0][0].upper() == "K":
                continue
            letter = row[0][0].upper()
            pins = [row[i].lower() for i in ends.get(letter, (1, 2)) if i < len(row)]
            if letter == "X":
                pins = [x.lower() for x in row[1:-1]]
            if any(p in seen for p in pins):
                kept[k] = row
                grown = True
                seen |= set(pins) - {"0"}
    return [kept[k] for k in sorted(kept)] + [row for row in rows if row[0][0].upper() == "K"]


class _Network:
    """The power stage as small-signal equations: node voltages, then the currents of the branches that need one."""

    def __init__(self, rows, rng):
        self.rng = rng
        self.nodes: dict[str, int] = {}
        self.branch: dict[str, int] = {}
        self.rows = rows
        named = [r for r in rows if r[0][0].upper() in "VELHB" and not self._current_source(r)]
        for r in rows:
            letter = r[0][0].upper()
            for x in ([r[1], r[2]] + (r[3:5] if letter in "EG" else []) + ([r[3]] if letter in "MJQ" else [])
                      + (r[3:-1] if letter == "X" else [])) if letter != "K" else []:
                if x != "0":
                    self.nodes.setdefault(x.lower(), len(self.nodes))
        for r in named:
            self.branch[r[0].lower()] = len(self.nodes) + len(self.branch)
        self.size = len(self.nodes) + len(self.branch)
        self.draw()

    @staticmethod
    def _current_source(r) -> bool:
        return r[0][0].upper() == "B" and re.match(r"I\s*=", " ".join(r[3:]), re.I) is not None

    def draw(self) -> None:
        """New conductances for everything that switches: 1 mOhm to 1 MOhm."""
        self.g = {}
        for r in self.rows:
            if r[0][0].upper() in "BDSWMJQX":
                self.g[r[0]] = 10 ** self.rng.uniform(-6, 3)

    def solve(self, w: float):
        s, n = 1j * w, self.size
        a = np.zeros((n, n), complex)
        rhs = np.zeros((n, DRAWS), complex)
        at = lambda x: self.nodes.get(x.lower(), -1)

        def admit(p, q, y):
            for i, j, v in ((p, p, y), (q, q, y), (p, q, -y), (q, p, -y)):
                if i >= 0 and j >= 0:
                    a[i, j] += v

        def push(p, q):
            now = self.rng.normal(size=DRAWS) + 1j * self.rng.normal(size=DRAWS)
            if p >= 0:
                rhs[p] -= now
            if q >= 0:
                rhs[q] += now

        def carry(p, q, k):       # branch current k leaves node p and enters node q; its row reads v(p) - v(q)
            for i, v in ((p, 1), (q, -1)):
                if i >= 0:
                    a[i, k] += v
                    a[k, i] += v

        for i in range(len(self.nodes)):
            a[i, i] += 1e-12
        values = {}
        for r in self.rows:
            name, letter = r[0], r[0][0].upper()
            if letter == "K":
                continue
            p, q = at(r[1]), at(r[2])
            k = self.branch.get(name.lower())
            if letter in "RCL":
                value = _value(r)
                if letter == "R":
                    admit(p, q, 1 / value if value else 1e9)
                elif letter == "C":
                    admit(p, q, s * value)
                else:
                    values[name.lower()] = value
                    carry(p, q, k)
                    a[k, k] -= s * value
            elif letter == "V":
                carry(p, q, k)
                if not _steady(r):      # a grid, a pulse: any voltage
                    rhs[k] += self.rng.normal(size=DRAWS)
            elif letter == "E":
                carry(p, q, k)
                gain = _value(r, 5)
                for x, v in ((at(r[3]), -gain), (at(r[4]), gain)):
                    if x >= 0:
                        a[k, x] += v
            elif letter == "H":
                carry(p, q, k)
                a[k, self._sensed(r[3])] -= _value(r, 4)
            elif letter == "F":
                for x, v in ((p, 1), (q, -1)):
                    if x >= 0:
                        a[x, self._sensed(r[3])] += v * _value(r, 4)
            elif letter == "G":
                gain = _value(r, 5)
                for x, v in ((p, 1), (q, -1)):
                    for y, u in ((at(r[3]), 1), (at(r[4]), -1)):
                        if x >= 0 and y >= 0:
                            a[x, y] += u * v * gain
            elif letter == "I":
                push(p, q)
            elif letter == "B" and k is not None:      # an averaged leg's voltage: any voltage
                carry(p, q, k)
                rhs[k] += self.rng.normal(size=DRAWS)
            elif letter == "X":
                pins = [at(x) for x in r[1:-1]]
                for x in pins[1:]:
                    admit(pins[0], x, self.g[name])
                    push(pins[0], x)
            elif letter in "BDSWMJQ":
                if letter in "MJQ":
                    q = at(r[3])
                admit(p, q, self.g[name])
                push(p, q)
            else:
                raise Unreadable(f"不认识元件 {name}")
        for r in self.rows:
            if r[0][0].upper() == "K":
                one, two = r[1].lower(), r[2].lower()
                if one in values and two in values:
                    m = _value(r) * math.sqrt(values[one] * values[two])
                    a[self.branch[one], self.branch[two]] -= s * m
                    a[self.branch[two], self.branch[one]] -= s * m
        # rows of very different size (a farad beside a nanohenry): scale before solving
        scale = np.abs(a).max(axis=1)
        if not scale.all():
            raise Unreadable("有节点没有接任何元件")
        return np.linalg.solve(a / scale[:, None], rhs / scale[:, None])

    def _sensed(self, source: str) -> int:
        try:
            return self.branch[source.lower()]
        except KeyError:
            raise Unreadable(f"找不到检测源 {source}") from None

    def channel(self, terms, x):
        out = 0
        for sign, kind, one, two in terms:
            if kind == "i":
                out = out + sign * x[self._sensed(one)]
            else:
                for name, v in ((one, 1), (two, -1)):
                    if name and name != "0":
                        if name.lower() not in self.nodes:
                            raise Unreadable(f"找不到节点 {name}")
                        out = out + sign * v * x[self.nodes[name.lower()]]
        return out


def _value(row: list[str], at: int = 3) -> float:
    try:
        return float(row[at])
    except (IndexError, ValueError):
        raise Unreadable(f"{row[0]} 的数值不是常数") from None


def _steady(row: list[str]) -> bool:
    rest = " ".join(row[3:]).strip()
    return re.fullmatch(rf"(?:DC\s+)?{_NUMBER}", rest, re.I) is not None


def _terms(text: str) -> list[tuple]:
    """A channel as [(factor, "i" or "v", name, other node)]; anything but a sum of readings is refused."""
    out, at = [], 0
    body = text.strip()
    while at < len(body):
        if m := _GROUND.match(body, at):        # a pin at the reference ("v(n3) - 0") reads nothing
            at = m.end()
            continue
        m = _TERM.match(body, at)
        if not m:
            raise Unreadable(f"测量式 {text} 不是几个读数的和")
        factor = float(m[2] or 1) * (-1 if m[1] == "-" else 1)
        out.append((factor, "i", m[4], None) if m[3] else (factor, "v", m[5], m[6]))
        at = m.end()
        while at < len(body) and body[at] == " ":
            at += 1
    if not out:
        raise Unreadable("测量式是空的")
    return out


def _channels(deck_text: str, signal: str) -> list[str] | None:
    """The bracketed channels of the sum the netlist compares, one text each."""
    from .closed_loop import node
    m = re.search(rf"(?m)^B{re.escape(node(signal))}(?:__m)? \S+ 0 V = (.*)$", deck_text)
    if not m:
        return None
    parts, depth, start = [], 0, 0
    for k, ch in enumerate(m[1]):
        if ch == "(":
            depth += 1
            start = k + 1 if depth == 1 else start
        elif ch == ")":
            depth -= 1
            if depth == 0:
                parts.append(m[1][start:k])
    return parts


def summed(loop) -> list[dict]:
    """Every place of the controller that compares a sum of channels: {what, signal, sense, trip}."""
    out = []
    for item in (loop.protection or {}).get("items", []):
        if len(item["sense"]) > 1 and item["combine"] == "sum":
            out.append({"what": item["signal"], "signal": f"{item['signal']}.sense", "sense": item["sense"],
                        "trip": item["trip"]})
    for bid, cfg in loop.outputs.items():
        part = {"peak_current": "peak", "hysteresis": "hyst"}.get(cfg.get("modulation"))
        if part and len(cfg["sense"]) > 1:
            out.append({"what": f"输出 {bid}", "signal": f"{bid}.{part}.sense", "sense": cfg["sense"], "trip": None})
    return out


def ratio(deck_text: str, nodes: set[str], signal: str, *, frequency: float | None = None, seed: int = 1) -> float:
    """|sum| / |largest channel|, the worst of the frequencies that count: 0 when the channels cancel."""
    channels = _channels(deck_text, signal)
    if not channels or len(channels) < 2:
        raise Unreadable("网表里没有找到这个和")
    terms = [_terms(c) for c in channels]
    network = _Network(_power_part(_lines(deck_text), nodes), np.random.default_rng(seed))
    worst = 0.0
    for _ in range(STATES):
        network.draw()
        sizes = []
        for part in SPAN:
            try:
                x = network.solve(2 * math.pi * part * (frequency or FALLBACK_HZ))
            except np.linalg.LinAlgError:
                raise Unreadable("线性方程无解（理想源并联或节点悬空）") from None
            each = [np.atleast_1d(network.channel(t, x)) for t in terms]
            size = max(float(np.sqrt(np.mean(np.abs(e) ** 2))) for e in each)
            if not math.isfinite(size):
                raise Unreadable("线性方程无解")
            sizes.append((size, float(np.sqrt(np.mean(np.abs(sum(each)) ** 2)))))
        largest = max(size for size, _ in sizes)
        if largest <= 1e-15:
            raise Unreadable("这几个量在本电路里读不到电流")
        worst = max(worst, *(total / size for size, total in sizes if size > CARRIES * largest))
    return worst


def check(table: dict, profile: str = "ieee-single", base_dir=None) -> list[dict]:
    """[{what, sense, trip, cancels: True / False / None, ratio, text}] of every sum the controller compares."""
    loop_cfg = table.get("closed_loop")
    if not isinstance(loop_cfg, dict) or not _several(loop_cfg):
        return []
    from . import spice, start_chain
    from .layout import Layout
    loop = start_chain.load(table, base_dir)
    if loop is None:
        return []
    found = summed(loop)
    if not found:
        return []
    deck, why = None, ""
    try:
        deck = spice.make_deck(Layout.from_dict(table), profile, base_dir)
    except (ValueError, KeyError, TypeError) as exc:
        why = str(exc).splitlines()[0]
    speeds = [f for cfg in ((table.get("simulation") or {}).get("components") or {}).values() if isinstance(cfg, dict)
              for f in [_frequency(cfg.get("frequency"))] if f]
    for row in found:
        names, row["ratio"], row["cancels"] = " + ".join(row["sense"]), None, None
        if deck is not None:
            try:
                row["ratio"] = ratio(deck.text, set(deck.pin_nodes.values()), row["signal"],
                                     frequency=max(speeds, default=None))
                row["cancels"] = row["ratio"] < CANCELS
            except Unreadable as exc:
                why = str(exc)
        row["text"] = f"{row['what']}：几个检测量先相加再比较，" + (
            f"{names} 超过 {row['trip']:g} 才动作" if row["trip"] is not None else f"和电流指令比较的是 {names}")
        if row["ratio"] is not None and row["ratio"] < OPPOSED:
            row["text"] += _opposed(row)
        elif row["cancels"] is None:
            row["text"] += f"。会不会互相抵消没有核对成（{why}），请自己看一下这几个量的正方向"
    return found


def _opposed(row: dict) -> str:
    """What the sampled frequencies show, and what they leave open; never whether the comparator acts."""
    left = ("相加后接近 0" if row["ratio"] < 0.01 else
            f"相加后有明显抵消：计入的抽查点里，变化量之和相对最大一路的比值最高约为 {row['ratio']:.0%}")
    return (f"。按本电路的接线，在抽查的几个频率（开关频率的 {SPAN[0]:g} 到 {SPAN[-1]:g} 倍）上，这几个量的变化{left}"
            + ("，其中一路变大时，和里可能看不出来" if row["cancels"] else "")
            + "。直流分量、初值和瞬态没有算进去，这里判断不了"
            + ("保护会不会动作" if row["trip"] is not None else "比较器什么时候翻转"))


def advice(row: dict) -> str:
    what = row["what"]
    if row["trip"] is None:
        return f"先确认{what} 要比较的是几个电流的和还是其中一路：只管一路就留一个通道，要的是和就核对各测点的正方向"
    return (f"先确认 {what} 要管的是总和还是每一路：管总和（例如两只串联电容的总电压）就保留相加；管每一路就拆成几条保护，"
            "或写 \"combine\": \"any\"（任一路超过就动作），动作值按单路重新定。"
            f"定下来以后仿真一次故障，用 {what}.sense 和 {what}.state 两个控制探针核对它按预期动作")


def _frequency(raw) -> float | None:
    from . import spice
    try:
        value = float(spice.number(raw, "frequency"))
    except (ValueError, TypeError):
        return None
    return value if value > 0 else None


def _several(loop_cfg: dict) -> bool:
    prot = loop_cfg.get("protection")
    entries = [*(prot if isinstance(prot, list) else [prot]), *(loop_cfg.get("outputs") or {}).values()]
    return any(isinstance(e, dict) and isinstance(e.get("sense"), list) and len(e["sense"]) > 1 for e in entries)
