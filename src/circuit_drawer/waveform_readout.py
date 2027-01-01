"""Full-resolution scope readings shared by saved CSVs and the design-case runner."""
from __future__ import annotations

from array import array
from bisect import bisect_left, bisect_right
from decimal import Decimal
import math
from typing import NamedTuple

from .spec_evidence import clock_tol, number

# Frozen scope and AC meter settings, docs/acceptance/{parallel_3module,ac_1ph_3ph}.md.
HIGH_PASS_HZ, LOW_PASS_HZ = 10., 20e6
RIPPLE_DURATION, RIPPLE_WAIT, RIPPLE_MAX_GAP = .010, 5., 10e-9
AC_MIN_WINDOW = .100
# frequency_hz is a search hint: it only sets the half-cycle averaging width that removes the carrier.
# A wave at twice (or four times) the hint averages to nothing over that width, and what is left
# crosses zero at random.  Below this share of the raw amplitude the hint is taken as wrong and
# the search is repeated with these multiples of it.
MIN_FUNDAMENTAL_SHARE = 0.1
HINT_MULTIPLES = (2., 4., 3., .5)
# a measured fundamental further than this from the hint is another operating point, not a rough hint
HINT_BAND = 0.25
STATISTICS = ("min", "max", "abs_peak", "samples", "mean", "rms", "ripple_vpp", "peak_to_peak", "frequency", "thd",
              "power_factor")
# readings taken over whole measured fundamental cycles; frequency_hz is their search hint
CYCLE_STATISTICS = ("rms", "frequency", "thd", "power_factor")
POINT_STATISTICS = ("min", "max", "abs_peak", "samples")
# docs/acceptance/README.md 第四节 2c: a DC bus or output voltage is judged point by point on its mean over
# one switching period, as a meter or a band-limited scope reads it.  A channel named with this prefix is
# that mean; the record's instantaneous extremes are reported beside it for the voltage rating of the parts.
PERIOD_AVG = "period_avg:"
RATIO_STATISTICS = ("thd", "power_factor")
# THD = sqrt(sum of harmonics 2..H squared) / fundamental.  H is the reading's ``harmonics``; when it
# is not given the value to 40 (the usual instrument setting) is shown, and the reading is decided
# only if the widest count reported, everything up to 20 kHz, gives the same verdict.
DEFAULT_HARMONICS = 40
MAX_HARMONICS = 1000
REPORT_HARMONICS = (40, 100)
REPORT_BAND_HZ = 20e3
FFT_POINTS_PER_BIN = 16      # resampled points per period of the highest component kept
FFT_MIN, FFT_MAX = 1 << 12, 1 << 19


def at(t, y, x):
    j = bisect_left(t, x)
    if j == 0 or t[j] == x:
        return y[j]
    return y[j-1] + (y[j] - y[j-1]) * ((x - t[j-1]) / (t[j] - t[j-1]))


def _knots(t, y, a, b):
    yield a, at(t, y, a)
    for j in range(bisect_right(t, a), bisect_left(t, b)):
        yield t[j], y[j]
    yield b, at(t, y, b)


def scope_trace(t, y, stop, state=None):
    """Analog RC cascade driven by the piecewise-linear recorded waveform.

    s*b/((s+a)*(s+b)) is b/(b-a) times the difference of the two low passes.
    Both states start at the first recorded DC level and run through all prehistory.
    """
    slow = state["lowpass_10hz_v"] if state else y[0]
    fast = state["lowpass_20mhz_v"] if state else y[0]
    scale = LOW_PASS_HZ / (LOW_PASS_HZ - HIGH_PASS_HZ)
    result = array("d", [scale*(fast-slow)])
    for j in range(1, min(len(t), bisect_left(t, stop) + 1)):
        dt = (t[j] - t[j-1]) * math.tau
        delta = y[j] - y[j-1]
        zs, zf = dt * HIGH_PASS_HZ, dt * LOW_PASS_HZ
        cs, cf = -math.expm1(-zs), -math.expm1(-zf)
        slow += cs * (y[j-1] - slow) + (1 - cs / zs) * delta
        fast += cf * (y[j-1] - fast) + (1 - cf / zf) * delta
        result.append(scale * (fast - slow))
    return result


# A reading taken through a measuring bandwidth (bandwidth_hz): the statistics it is defined for.  ripple_vpp has its
# own 10 Hz to 20 MHz scope, and harmonics and phase angles would be changed by a filter.
BANDWIDTH_STATISTICS = ("min", "max", "abs_peak", "samples", "mean", "rms", "peak_to_peak")
# The rows a bandwidth can be read from: at most this over the bandwidth apart, which is the 10 ns that ripple_vpp asks
# for at 20 MHz.  Between rows further apart the fast part was never recorded: a ripple read from rows 100 ns apart can
# be half of what rows 2 ns apart give, and it said 余量够 (2026-12-30).
BANDWIDTH_GAP = 0.2
BANDWIDTH_PEAKS = ("min", "max", "abs_peak", "samples", "peak_to_peak")     # a mean and an RMS value hardly see it
BANDWIDTH_HISTORY_TAUS = 10.0       # record before the window: what is left of the filter's unknown start is e^-10


def low_pass(t, y, bandwidth_hz: float):
    """The recorded polyline through a first-order low pass of this -3 dB frequency, solved exactly between rows.

    The filter starts at the first row's value, as an instrument that was on the signal before it."""
    import numpy as np
    x = np.asarray(y if isinstance(y, (list, array)) else y[:], dtype=float)
    z = np.diff(np.asarray(t if isinstance(t, (list, array)) else t[:], dtype=float)) * (math.tau * bandwidth_hz)
    move = -np.expm1(-z)                                    # share of the way to a held level
    ramp = np.where(z < 1e-6, z / 2, 1 - move / np.where(z == 0, 1, z))     # and of a ramp of unit rise
    drive = move * x[:-1] + ramp * np.diff(x)
    out, value = array("d", [float(x[0])]), float(x[0])
    for keep, add in zip((1 - move).tolist(), drive.tolist()):
        value = keep * value + add
        out.append(value)
    return out


def settling_s(bandwidth_hz) -> float:
    """The record a measuring bandwidth needs before its window."""
    return BANDWIDTH_HISTORY_TAUS / (math.tau * bandwidth_hz) if bandwidth_hz else 0.0


def _round_down(x: float) -> float:
    """The 1-2-5 number at or just below ``x``."""
    unit = 10.0 ** math.floor(math.log10(x))
    return max(k for k in (1, 2, 5) if k * unit <= x * (1 + 1e-9)) * unit


def bandwidth_issue(statistic: str, signals, bandwidth_hz) -> str | None:
    """Why this reading cannot be taken through a measuring bandwidth."""
    if not number(bandwidth_hz) or bandwidth_hz <= 0:
        return "bandwidth_hz 写测量带宽（Hz，正数），例如 20e6"
    if statistic == "ripple_vpp":
        return "ripple_vpp 本身就是 10 Hz～20 MHz 的示波器口径，不再加 bandwidth_hz；要按别的带宽、直流耦合读峰峰值，用 peak_to_peak"
    if statistic not in BANDWIDTH_STATISTICS:
        return f"{statistic} 不加测量带宽：低通会改变谐波和相位。bandwidth_hz 可用于 {'、'.join(BANDWIDTH_STATISTICS)}"
    if any(s.lstrip("-").startswith(PERIOD_AVG) for s in signals):
        return f"{PERIOD_AVG} 和 bandwidth_hz 是两种口径，选一种：题目写明了测量带宽就用 bandwidth_hz"
    return None


# A ripple read with less steady history than the problem's wait (RIPPLE_WAIT) sees the 10 Hz AC coupling still
# settling from where the record began: the 2026-12-11 dry run of 三模块并联 read 0.621 V of a 22.8 mV ripple 50 ms
# after a start from 0 V (the coupling's time constant is 16 ms).  The scope the problem describes has sat on the
# steady output first.  What that scope would read is only known from the steady record before the window:
#   - scope_settled.value starts the coupling at the window's mean.  It is a diagnostic only: a ripple slower than
#     10 Hz moves the coupling's state away from that mean, and the reset wipes it out (review of #469: 15 V
#     with 0.32 V at 10 Hz reads 104 mV on a settled scope, 20 mV after the reset);
#   - scope_settled.bound runs the coupling over at least SCOPE_HISTORY_TAUS time constants of the record from
#     steady_since_s on, its starting state anywhere from the lowest to the highest value of that record, and keeps
#     the largest reading: what is left of the unknown start is under e^-5 of the record's range.
# When the start tail is more than START_TAIL_SHARE of the reading (above the settled estimate) and the bound is
# under the reading, the design margin is graded on the bound (design_margin.annotate_reading); the reading itself
# and its verdict are unchanged.
START_TAIL_SHARE = 0.1
SCOPE_HISTORY_TAUS = 5.0
SCOPE_HISTORY_S = SCOPE_HISTORY_TAUS / (math.tau * HIGH_PASS_HZ)
# Same relative tolerance for the measured history and the first usable timestamp suggested to the caller.
MIN_SCOPE_HISTORY_S = SCOPE_HISTORY_S * (1 - 1e-9)

# Where a record's start-up ends, for the readings that are only estimates (the batch's ripple margin and its
# conduction-only efficiency: 12-23 rehearsal of a SEPIC, 5.97 V read of a 68 mV ripple and 83.8 % of a 95.7 %
# efficiency, both from the soft start inside the window).  The record is cut in up to SETTLED_BINS bins of whole
# cycles; it is settled from the end of the last bin whose mean lies more than SETTLED_BAND off the mean of the
# last SETTLED_REST of the record.  2 % is the band an engineer reads a settling time in.  A bin of a long record can
# average a short overshoot away (a flyback of the unfamiliar set: 7.4 V to 11.9 V and back within 1 ms of 96), so the
# rest is looked at again in SETTLED_FINE bins, which may swing as far as those of the last SETTLED_REST do.
SETTLED_BINS = 200
SETTLED_FINE = 2000
SETTLED_MIN_BINS = 10
SETTLED_BAND = 0.02
SETTLED_REST = 0.1
SETTLED_MIN_REST = 3        # bins of that rest at least: three windows in a row, as README 第四节 1b judges a rest
# start_up: a signal that stood still for this share of the record at its working level has started, and so has one that
# came within START_LEVEL of its final value (the 90 % a rise time is read to) and fell back
START_REST = 0.05
START_LEVEL = 0.1
# still_closing_in: the step from one third to the next is taken to shrink at least to this share of the one before
# (two equal steps would add up to an endless tail): nine more such steps at most are counted as still to come
SLOWEST_TAIL = 0.9
# and a tail moves in every sixth of it, in none by less than this share of the largest: one that shrinks faster has
# less than SETTLED_BAND to go once it is within that band
DRIFT_EVENNESS = 0.1


def _scope_pp(t, y, h: float, a: float, b: float, lowpass_10hz: float) -> dict:
    """Peak to peak over [a, b] of the scope started at ``h`` (<= a): its 10 Hz low pass at ``lowpass_10hz``,
    its 20 MHz low pass at the signal.  {value, points}."""
    i0, ia, i1 = bisect_right(t, h), bisect_left(t, a), bisect_left(t, b)
    ts = [h, *t[i0:ia], *([a] if a > h else []), *t[bisect_right(t, a):i1], b]
    ys = [at(t, y, h), *y[i0:ia], *([at(t, y, a)] if a > h else []), *y[bisect_right(t, a):i1], at(t, y, b)]
    trace = scope_trace(ts, ys, b, {"lowpass_10hz_v": lowpass_10hz, "lowpass_20mhz_v": ys[0]})
    k = bisect_left(ts, a)
    lo = min(range(k, len(trace)), key=trace.__getitem__)
    hi = max(range(k, len(trace)), key=trace.__getitem__)
    return {"value": trace[hi] - trace[lo], "points": [[ts[lo], trace[lo]], [ts[hi], trace[hi]]]}


def settled_ripple(t, y, a: float, b: float, steady_since_s: float | None = None) -> dict:
    """What a scope that sat on the steady signal might read over [a, b] (see above): {value, points, mean_v} with
    the coupling started at the window's mean (diagnostic), and ``bound`` (None without SCOPE_HISTORY_TAUS time
    constants of steady record before ``a``)."""
    i0, i1 = bisect_right(t, a), bisect_left(t, b)
    ts = [a, *t[i0:i1], b]
    ys = [at(t, y, a), *y[i0:i1], at(t, y, b)]
    area = sum((ts[j + 1] - ts[j]) * (ys[j] + ys[j + 1]) / 2 for j in range(len(ts) - 1))
    mean = area / (b - a) if b > a else ys[0]
    out = {**_scope_pp(t, y, a, a, b, mean), "mean_v": mean, "bound": None}
    if steady_since_s is not None and a - max(steady_since_s, t[0]) >= MIN_SCOPE_HISTORY_S:
        h = max(steady_since_s, t[0])
        j0, j1 = bisect_right(t, h), bisect_left(t, b)
        span = [at(t, y, h), *y[j0:j1], at(t, y, b)]
        low, high = min(span), max(span)
        worst = max((_scope_pp(t, y, h, a, b, v) for v in (low, high)), key=lambda r: r["value"])
        out["bound"] = {**worst, "history_from_s": h, "lowpass_10hz_range_v": [low, high]}
    return out


def cycle_window(t, reference, window, nominal_hz):
    """Measure same-direction crossings on a centred half-cycle average, then align the interval.

    Average the original segments before finding crossings so carrier edges do not alias
    into the fundamental. Nominal frequency sets the smoothing width only.
    """
    a, b = window
    half_width = .25 / nominal_hz
    first = max(0, bisect_right(t, a - half_width) - 1)
    last = min(len(t)-1, bisect_left(t, b + half_width))
    area = array("d", [0.])
    energy = 0.
    for j in range(first, last):
        y0, y1 = reference[j], reference[j+1]
        area.append(area[-1] + (t[j+1] - t[j]) * (y0 + y1) / 2)
        energy += (t[j+1] - t[j]) * (y0*y0 + y0*y1 + y1*y1) / 3

    def integral(x):
        j = max(first, min(last-1, bisect_right(t, x, first, last+1) - 1))
        dx = x - t[j]
        return area[j-first] + dx * (reference[j] + .5 * dx * (reference[j+1]-reference[j])/(t[j+1]-t[j]))

    left, right = max(a, t[0] + half_width), min(b, t[-1] - half_width)
    if left >= right:
        return None
    # Resolve the smoothed fundamental with up to 64 positions per nominal cycle.
    n = max(1, math.ceil(min(last-first, (right-left) * nominal_hz * 64)))
    crossings = []
    previous = None
    low = high = None
    for i in range(n+1):
        x = left + (right-left)*i/n
        v = integral(x+half_width) - integral(x-half_width)
        low, high = (v, v) if low is None else (min(low, v), max(high, v))
        if previous and previous[1] < 0 <= v:
            px, pv = previous
            crossings.append(px - pv * (x-px)/(v-pv))
        previous = x, v
    if len(crossings) < 2:
        return None
    # the alternating part left after averaging, against the raw rms: almost nothing left means the
    # wave is near an even multiple of the hint, and these crossings are not the fundamental's
    swing = (high - low) / 2 / (2 * half_width)
    raw = math.sqrt(energy / (t[last] - t[first])) if t[last] > t[first] else 0.
    if raw > 0 and swing < MIN_FUNDAMENTAL_SHARE * math.sqrt(2) * raw:
        return None
    period = (crossings[-1] - crossings[0]) / (len(crossings)-1)
    # Insufficient original samples cannot resolve the measured fundamental.
    if any(t[j+1] - t[j] >= period/2 for j in range(first, last)):
        return None
    # Linear crossing interpolation on a sine at 64 points/cycle is accurate to
    # a few millionths of a period. Snap an indistinguishable endpoint to the record.
    cycles = math.floor((b-a) / period + 1e-5)
    if cycles < 1:
        return None
    start = max(a, b - cycles * period)
    if start-a < period*1e-5:
        start = a
    return {"window_s": [start, b], "cycles": cycles, "measured_hz": 1 / period,
            "crossings_s": [crossings[0], crossings[-1]], "crossing_cycles": len(crossings)-1}


def settled_from(t, y, a: float, b: float, cycle_s: float | None = None) -> dict:
    """From when on the mean of ``y`` stays at its final value over [a, b]: {"from_s": that instant (``a`` when it
    was there all along; None when it never stayed), "rising": whether it was still growing at the end, by more than
    the band over the last three such rests}.
    ``cycle_s``: the longest period the signal swings with (a line or a switching cycle); a bin holds whole ones."""
    a, b = max(a, t[0]), min(b, t[-1])
    n, width = _whole_bins(b - a, SETTLED_BINS, cycle_s)
    if n < SETTLED_MIN_BINS:
        return {"from_s": None, "rising": False}
    means = _bin_means(t, y, b - n * width, b, n)
    rest = _rest_bins(n)
    final, before, earlier = (abs(math.fsum(means[n - (k + 1) * rest:n - k * rest]) / rest) for k in range(3))
    band = SETTLED_BAND * final
    sign = -1 if math.fsum(means[-rest:]) < 0 else 1
    last = next((j for j in range(n - 1, -1, -1) if abs(sign * means[j] - final) > band), None)
    if last is not None and last >= n - rest:
        return {"from_s": None, "rising": final > before > earlier and final - earlier > band}
    since = a if last is None else b - (n - 1 - last) * width
    n, width = _whole_bins(b - since, SETTLED_FINE, cycle_s)
    if n < SETTLED_MIN_REST:
        return {"from_s": None, "rising": False}
    means = _bin_means(t, y, b - n * width, b, n)
    rest = _rest_bins(n)
    low, high = min(means[-rest:]) - band, max(means[-rest:]) + band
    last = next((j for j in range(n - 1, -1, -1) if not low <= means[j] <= high), None)
    return {"from_s": since if last is None else b - (n - 1 - last) * width, "rising": False}


class StartUp(NamedTuple):
    """When a signal's start-up was over (the record's first row when it was at work there; None when the record does
    not end at rest, so nothing shows its working level), and when it first left that level again while running."""
    end_s: float | None
    left_s: float | None = None


def start_up(t, y, b: float, cycle_s: float | None = None, *, a: float | None = None, band: float = SETTLED_BAND,
             square: bool = False, limits: tuple[float | None, float | None] | None = None) -> StartUp:
    """Where the start-up of ``y`` ended in [a, b] (``a``: the record's start), looking forward from it.

    settled_from looks back from the end, so a sag in the middle of a run moves it past the sag.  Here the start-up is
    the way to the final value and the ring about it, nothing else (owner 2026-12-24: a real sag while running stays a
    failure).  The final value is the mean of the last SETTLED_REST, which has to be at rest itself.  Having come
    within START_LEVEL of it (twice that for a ``square``: a power or a mean square), or inside the ``limits`` of the
    reading, the signal is at work.  From then on it may still
      - go past the final value, by any amount when it came from below, unless it stands still out there for
        START_REST of the record: that is a level it ran at;
      - swing back by no more than it had swung to the other side, as a ring does.
    Whatever else takes it out of the limits (without limits: away by twice ``band``) is the running circuit, and so is
    everything once the signal has stood still for START_REST of the record (or for as long as it took to arrive).
    How long it stood before a fall does not matter: a converter that trips 0.9 ms after it came up has tripped (review
    of a9bd4ed5), and one that ran at 14.6 V for 12 ms before it sagged and came back at 15 V has sagged.

    The end is the first instant after that ring within ``band`` of the final value, with ``limits`` no further from it
    than half of what separates it from the nearer one, so that what is left of the start cannot decide the reading."""
    a, b = t[0] if a is None else max(a, t[0]), min(b, t[-1])
    n, width = _whole_bins(b - a, SETTLED_BINS, cycle_s)
    if n < SETTLED_MIN_BINS:
        return StartUp(None)
    # at rest on the wider bins, as settled_from: a short one can swing with where the record's rows fall on the
    # switching edges (input power of the unfamiliar set's DAB, five cycles a bin: 105 W to 111 W at rest)
    rest = _bin_means(t, y, b - n * width, b, n)[-_rest_bins(n):]
    final = math.fsum(rest) / len(rest)
    step = spare = band * abs(final)
    if not spare or max(rest) - final > spare or final - min(rest) > spare:
        return StartUp(None)
    n, width = _whole_bins(b - a, SETTLED_FINE, cycle_s)
    begin = b - n * width
    # as distances from the final value, below zero for less than it (a negative output is turned over)
    sign = math.copysign(1, final)
    away = [sign * (v - final) for v in _bin_means(t, y, begin, b, n)]
    tail = away[-_rest_bins(n):]
    judged = limits is not None and any(v is not None for v in limits) and _margin(final, *limits) > 0
    if judged:
        least, most = (-math.inf if limits[0] is None else limits[0]), (math.inf if limits[1] is None else limits[1])
        least, most = sorted((sign * (least - final), sign * (most - final)))
        spare = min(spare, -least / 2, most / 2)
    near = (min(tail) - spare, max(tail) + spare)
    if not judged:
        least, most = near[0] - step, near[1] + step
    reach = START_LEVEL * (2 if square else 1) * abs(final)

    entry = next((j for j, x in enumerate(away) if abs(x) <= reach or least <= x <= most), None)
    if entry is None:  # Wide bins can average out a ripple that never enters the working band in the fine bins.
        return StartUp(None)
    stand = round(n * START_REST)
    since, left = _first_leaving(away, entry, least, most, near, step, stand)
    # A high plateau may start at entry itself. There is then no earlier ring to trace within the limits.
    if left != entry:
        since = max(since, _first_leaving(away[:left], entry, *near, near, step, stand)[0])
    end = next((j for j in range(since, n if left is None else left) if near[0] <= away[j] <= near[1]), since)
    # from the end of the first bin at rest: its own beginning can still be on the ramp
    if left is None:
        return StartUp(begin + (end + 1) * width if end else a)
    return StartUp(begin + min(end + 1, left) * width if end else a, begin + left * width)


def _first_leaving(away, entry: int, least: float, most: float, near, step: float, rest: int) -> tuple[int, int | None]:
    """start_up's walk over the bins ``away`` from the final value, from the first at work on: (the bin its last ring
    swing was over, the bin it left [least, most] in as a running circuit does, or None)."""
    side_from = -1 if away[0] < 0 else 1
    # the largest swing to each side that none to the other side has followed yet; what came from below may overshoot
    # as far as it likes, what came down to its level may not go below it by more than it came down
    swung = {side_from: math.inf if side_from < 0 else away[0], -side_from: 0.0}
    stay, since, j = max(1, min(entry, rest)), entry, entry
    arrived = inside = started = False
    gap, level, still = math.inf, away[entry], 0            # the closest it came; the level it stands at, for how long
    while j < len(away):
        x = away[j]
        still = still + 1 if abs(x - level) <= step else 1
        level = level if still > 1 else x
        started = started or still >= stay
        side = -1 if x < least else 1 if x > most else 0
        if not side:
            inside = True
            arrived = arrived or near[0] <= x <= near[1] or x * side_from <= 0
            swung[-1 if x < 0 else 1] = max(swung[-1 if x < 0 else 1], abs(x))
        # still on its way, or back over the edge it just came across by no more than a ripple on a ramp
        if not side or side == side_from and abs(x) - gap <= (0 if arrived else step if inside else 2 * step):
            gap = 0.0 if arrived else min(gap, abs(x))
            j += 1
            continue
        end = next((k for k in range(j, len(away)) if not (away[k] * side > 0 and not least <= away[k] <= most)), len(away))
        if started or max(map(abs, away[j:end])) > swung[-side] or _longest_still(away[j:end], step) > max(1, rest):
            return since, j
        swung = {side: max(map(abs, away[j:end])), -side: 0.0}
        arrived, gap, since, j, still = True, 0.0, end, end, 0
    return since, None


def _longest_still(values, step: float) -> int:
    """How many values in a row stay within ``step`` of the first of them, at most."""
    longest = still = 0
    for v in values:
        still = still + 1 if still and abs(v - level) <= step else 1
        level = level if still > 1 else v
        longest = max(longest, still)
    return longest


def still_closing_in(t, y, a: float, b: float, cycle_s: float | None = None) -> bool:
    """Whether the mean of ``y`` over [a, b], though within SETTLED_BAND of where it ends, is still on an exponential
    tail with more than that band to go: its steps from third to third shrink, and going on so they add up to it.
    A power that steps from one level to another and stands there in between is on no such tail.

    The last tenth of a record holds little of a slow tail (an input branch of 12 ms in a 40 ms record moved 3.5 %
    there with 9 % to go, and the converter behind it read 87.7 % for 97.5 %)."""
    n, width = _whole_bins(b - a, SETTLED_FINE, cycle_s)
    sixth = n // 6
    if not sixth:
        return False
    means = _bin_means(t, y, b - 6 * sixth * width, b, 6 * sixth)
    parts = [math.fsum(means[k * sixth:(k + 1) * sixth]) / sixth for k in range(6)]
    steps = [v - u for u, v in zip(parts, parts[1:])]
    if min(steps) * max(steps) <= 0 or min(map(abs, steps)) < DRIFT_EVENNESS * max(map(abs, steps)):
        return False
    before, step = (parts[k + 2] + parts[k + 3] - parts[k] - parts[k + 1] for k in (0, 2))
    if abs(step) >= abs(before):
        return False
    shrink = min(step / before, SLOWEST_TAIL)
    return abs(step) / 2 * shrink / (1 - shrink) > SETTLED_BAND * abs(parts[-1])


def last_start(found) -> float | None:
    """When all the signals of one reading (StartUp of each) had started; None when one shows no working level.
    A start-up that ended after another signal had already left its working level hides that from the reading: then
    the latest one before it counts, and what left stays in what is read."""
    if any(one.end_s is None for one in found):
        return None
    left = min((one.left_s for one in found if one.left_s is not None), default=math.inf)
    return max(one.end_s for one in found if one.end_s <= left)


def _rest_bins(n: int) -> int:
    """How many of ``n`` bins the final rest is taken over: one alone agrees with itself, however fast it grows."""
    return max(SETTLED_MIN_REST, round(n * SETTLED_REST))


def _whole_bins(span: float, most: int, cycle_s: float | None) -> tuple[int, float]:
    """(how many bins, their width): up to ``most`` bins of whole cycles in ``span``; without a cycle, ``most``."""
    if span <= 0:
        return 0, 0.0
    if not cycle_s:
        return most, span / most
    width = max(1, math.ceil(span / cycle_s / most * (1 - 1e-9))) * cycle_s
    return math.floor(span / width * (1 + 1e-9)), width


def _bin_means(t, y, a, b, n):
    """Exact means of the straight-line recorded waveform over n equal bins of [a, b].

    Averaging over the bin (instead of picking one instant) keeps components above the new
    sampling rate from folding back; the known droop of that average is undone per component.
    """
    j = max(0, bisect_right(t, a) - 1)
    last = len(t) - 1
    means = array("d")
    width = (b - a) / n
    x0, area0 = a, 0.
    total = 0.     # integral from a up to the current position
    pos, value = a, at(t, y, a)
    for k in range(1, n + 1):
        edge = b if k == n else a + k * width
        while j < last and t[j+1] <= edge:
            nx, nv = t[j+1], y[j+1]
            if nx > pos:
                total += (nx - pos) * (value + nv) / 2
                pos, value = nx, nv
            j += 1
        if edge > pos:
            nv = at(t, y, edge) if j < last else y[last]
            total += (edge - pos) * (value + nv) / 2
            pos, value = edge, nv
        means.append((total - area0) / (edge - x0))
        x0, area0 = edge, total
    return means


def _fft(values):
    """In-place radix-2 transform of a list whose length is a power of two."""
    n = len(values)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            values[i], values[j] = values[j], values[i]
    size = 2
    while size <= n:
        half = size >> 1
        step = -math.tau / size
        roots = [complex(math.cos(step*k), math.sin(step*k)) for k in range(half)]
        for start in range(0, n, size):
            for k in range(half):
                u = values[start + k]
                v = values[start + k + half] * roots[k]
                values[start + k] = u + v
                values[start + k + half] = u - v
        size <<= 1
    return values


def spectrum(t, y, window, cycles, harmonics):
    """RMS of the fundamental and its harmonics over ``cycles`` whole periods in ``window``.

    Returns the THD to ``harmonics``, to the report counts and to 20 kHz, and what lies between
    the harmonics (not counted as distortion, listed).  ``resolved`` is the highest harmonic the
    recorded points can show; a count above it has no value.
    """
    a, b = window
    span = b - a
    first, last = max(0, bisect_right(t, a) - 1), min(len(t) - 1, bisect_left(t, b))
    widest = max((t[j+1] - t[j] for j in range(first, last)), default=span)
    f1 = cycles / span
    resolved = int(1 / (2 * widest) / f1) if widest > 0 else MAX_HARMONICS
    band = int(REPORT_BAND_HZ / f1)
    top = max(1, min(max(harmonics, *REPORT_HARMONICS, band), resolved))
    n = FFT_MIN
    while n < FFT_POINTS_PER_BIN * top * cycles and n < FFT_MAX:
        n <<= 1
    top = min(top, n // (2 * cycles) - 1)
    bins = _fft([complex(v) for v in _bin_means(t, y, a, b, n)])

    def rms(k):
        x = math.pi * k / n
        return math.sqrt(2) * abs(bins[k]) / n / (math.sin(x) / x)

    fundamental = rms(cycles)
    squares = [rms(h * cycles) ** 2 for h in range(2, top + 1)]
    total = math.sqrt(sum(abs(v) ** 2 for v in bins) / n) / n ** .5
    result = {"fundamental_rms": fundamental, "fundamental_hz": f1, "dc": bins[0].real / n,
              "resolved_harmonics": top, "points": n}
    if fundamental <= 1e-6 * max(total, 1e-300):
        return {**result, "value": None}

    def thd(h):
        return math.sqrt(math.fsum(squares[:h-1])) / fundamental if 2 <= h <= top else None

    result["value"] = thd(harmonics)
    result["to_order"] = {str(h): thd(h) for h in REPORT_HARMONICS if thd(h) is not None}
    if band >= 2 and thd(band) is not None:
        result["to_20khz"] = {"order": band, "value": thd(band)}
        between = [(rms(k), k) for k in range(1, band * cycles + 1) if k % cycles]
        if between:
            size, k = max(between)
            result["between_harmonics"] = {"value": math.sqrt(math.fsum(v*v for v, _ in between)) / fundamental,
                                           "largest_hz": k / span, "largest_rms": size}
    return result


def port_power(t, v, i, window):
    """Mean power and both RMS values of two straight-line recorded waveforms over the window."""
    a, b = window
    kv, ki = _knots(t, v, a, b), _knots(t, i, a, b)
    (x0, v0), (_, i0) = next(kv), next(ki)
    power = vv = ii = 0.
    for (x, v1), (_, i1) in zip(kv, ki):
        dt = x - x0
        dv, di = v1 - v0, i1 - i0
        power += dt * (v0*i0 + (v0*di + i0*dv) / 2 + dv*di / 3)
        vv += dt * (v0*v0 + v0*v1 + v1*v1) / 3
        ii += dt * (i0*i0 + i0*i1 + i1*i1) / 3
        x0, v0, i0 = x, v1, i1
    span = b - a
    return power / span, math.sqrt(vv / span), math.sqrt(ii / span)


def _fundamental_phase(t, y, window, cycles):
    a, b = window
    n = 256 * cycles
    means = _bin_means(t, y, a, b, n)
    re = math.fsum(v * math.cos(math.tau * cycles * j / n) for j, v in enumerate(means))
    im = math.fsum(v * math.sin(math.tau * cycles * j / n) for j, v in enumerate(means))
    return math.atan2(-im, re)


def whole_cycles(t, base, window, frequency_hz):
    """The whole measured cycles of ``base`` inside the window; other frequencies than the hint are tried too."""
    a, b = max(t[0], window[0]), min(t[-1], window[1])
    if a >= b:
        return None
    found = cycle_window(t, base, [a, b], frequency_hz)
    if not found:
        # the wave may be at another frequency than the hint says: look there before giving up
        found = next(filter(None, (cycle_window(t, base, [a, b], frequency_hz*m) for m in HINT_MULTIPLES)), None)
    return found


def period_mean(t, y, span):
    """The trace a meter or a band-limited scope shows of a DC voltage: at every recorded instant the
    mean of the piecewise-linear record over the ``span`` just before it (one switching period).

    Before one span of record exists the mean runs from the first row.  Between two rows the mean of a
    piecewise-linear trace is a parabola; with rows much closer than the span its turning point stays
    within a row-to-row change of the rows themselves, so the rows are what is judged."""
    if not span or span <= 0:
        return list(y)
    area = [0.]
    for i in range(1, len(t)):
        area.append(area[-1] + (y[i-1] + y[i]) * (t[i] - t[i-1]) / 2)
    out, j = [y[0]], 0
    for i in range(1, len(t)):
        x = t[i] - span
        if x <= t[0]:
            out.append(area[i] / (t[i] - t[0]))
            continue
        while t[j+1] <= x:
            j += 1
        dx = x - t[j]
        v = y[j] + dx * (y[j+1] - y[j]) / (t[j+1] - t[j])
        out.append((area[i] - area[j] - dx * (y[j] + v) / 2) / span)
    return out


def _margin(v, lower, upper):
    return min(v-lower if lower is not None else math.inf, upper-v if upper is not None else math.inf)


def _channel(t, y, window, statistic, lower, upper):
    a, b = window
    knots = _knots(t, y, a, b)
    x0, y0 = next(knots)
    low = high = [x0, y0]
    integral = 0.
    for x, v in knots:
        if v < low[1]:
            low = [x, v]
        if v > high[1]:
            high = [x, v]
        if statistic == "rms":
            integral += (x-x0) * (y0*y0 + y0*v + v*v) / 3
        elif statistic == "mean":
            integral += (x-x0) * (y0+v) / 2
        x0, y0 = x, v
    if statistic in ("mean", "rms"):
        value = integral/(b-a)
        return {"value": math.sqrt(value) if statistic == "rms" else value,
                "integral": integral, "duration_s": b-a, "points": []}
    if statistic in ("ripple_vpp", "peak_to_peak"):
        return {"value": high[1]-low[1], "points": [low, high]}
    if statistic == "samples":
        point = min((low, high), key=lambda p: _margin(p[1], lower, upper))
        # Preserve both extremes from this same exact window for range reports; the
        # selected point alone may be either the lower or the upper limiting value.
        return {"value": point[1], "points": [point], "extrema": {"min": low, "max": high}}
    elif statistic == "abs_peak":
        point = max((low, high), key=lambda p: abs(p[1]))
    else:
        point = low if statistic == "min" else high
    return {"value": abs(point[1]) if statistic == "abs_peak" else point[1], "points": [point]}


def _exact(x: float) -> str:
    """A time as the shortest text that reads back to the same float: a hint passed back must land on its row."""
    text = repr(float(x))
    return text[:-2] if text.endswith(".0") else text


def _scope_window_hint(t, since: float) -> tuple[float, float | None]:
    """First usable sample (next microsecond if not recorded yet), and the stop if an extension is needed."""
    # Test the same subtraction as settled_ripple, including on a clock with a large offset.
    k = bisect_left(t, MIN_SCOPE_HISTORY_S, key=lambda stamp: stamp - since)
    earliest = t[k] if k < len(t) else math.ceil((since + SCOPE_HISTORY_S) * 1e6) / 1e6
    if earliest + RIPPLE_DURATION <= t[-1] + clock_tol(t[-1]):
        return earliest, None
    # Round the displayed times up to ns. Float addition alone turns .139578 + .01 into .14957800000000002.
    stop = Decimal(str(earliest)) + Decimal(str(RIPPLE_DURATION))
    return earliest, math.ceil(stop * 1_000_000_000) / 1e9


def design_record_s(since: float) -> float:
    """How long a case that settles at ``since`` has to run for its last RIPPLE_DURATION to have a design reading.
    A longer record finds the settling instant with wider bins (settled_from): one twentieth is left for it."""
    return math.ceil((since + SCOPE_HISTORY_S + RIPPLE_DURATION) * 1.05 * 1e3) / 1e3


def ripple_history_hint(first: dict, second: dict) -> str | None:
    """Distinguish a missing filter history from a step difference. This affects advice only.

    A shorter capture can still have its own settled bound. If both sides have design readings,
    keep the normal convergence advice even when the first timestamps differ.
    """
    if not any(isinstance(side, dict) and not side["usable"]
               for side in (first.get("scope_settled"), second.get("scope_settled"))):
        return None
    if not (first.get("scope") and second.get("scope")):
        return None  # a window outside the record already has a more specific error
    a, b = first["scope"]["history_from_s"], second["scope"]["history_from_s"]
    if abs(a - b) <= clock_tol(max(abs(a), abs(b))):
        return None
    return (f"两份记录的示波器起步不同（原记录从 {_exact(a)} s 起，步长减半记录从 {_exact(b)} s 起）。"
            "先补齐两份记录在取样窗前的稳态历史，或给出两份记录共有时刻的 scope_state，再复核原窗口。"
            "减小步长无法补回缺失的历史。")


def scope_state_start(t, scope_state: dict, window) -> tuple[int, str | None]:
    """Where in the record ``t`` the scope state starts the filter: (row, None), or (0, why it cannot).

    time_s is the CSV's first row (simulate's records start at 0 s), or a recorded instant after it up to the
    window start, such as the start of a fine record window (dry run 2026-12-11, 问题清单 3c and 17); the same
    for every channel.  A half-step twin is read from the same instant when it has a row there (review of
    #469: the twin's reading dropped the state and read 365 mV of a 20 mV ripple)."""
    times = set()
    for state in scope_state.values():
        if (not isinstance(state, dict) or set(state) != {"time_s", "lowpass_10hz_v", "lowpass_20mhz_v"}
                or not all(number(v) for v in state.values())):
            return 0, "scope_state 需要 time_s 以及该时刻两个低通状态的伏数"
        times.add(state["time_s"])
    start = next(iter(times))
    j = bisect_left(t, start - clock_tol(start))
    if (len(times) != 1 or j >= len(t) or abs(t[j] - start) > clock_tol(start)
            or start > window[0] + clock_tol(window[0])):
        return 0, (f"scope_state 的 time_s 须是 CSV 首行时刻（这份记录是 {t[0]:.9g} s），或取样窗起点前的另一个"
                   "记录时刻（如细步长段的起点），各通道相同")
    return j, None


def measure(t, traces, statistic, window, *, minimum=None, maximum=None, unit="", frequency_hz=None,
            reference=None, expected_channels=None, steady_since_s=None, recorded_max_step_s=None,
            scope_state=None, figure=None, allow_point=False, harmonics=None, wait_shortened=None,
            settled_since_s=None, bandwidth_hz=None):
    """One reading of recorded channels against its limits.

    ``bandwidth_hz``: the traces handed in went through low_pass at this frequency; the record has to reach
    BANDWIDTH_HISTORY_TAUS time constants before the window, or start with the run itself.

    ``settled_since_s``: from when on the record itself shows the output settled (settled_from), for the design
    reading of a ripple whose condition states no ``steady_since_s``.  It starts the scope of scope_settled.bound
    only: the reading, what it is missing and its verdict do not change.

    ``frequency`` reads each channel's own fundamental (whole cycles between the first and the last
    same-direction crossing of the carrier-free wave); ``thd`` each channel's harmonics 2..``harmonics``
    over the fundamental; ``power_factor`` takes two channels, the voltage then the current, and
    reads mean(v*i) / (V_rms * I_rms) over whole cycles of the voltage.
    """
    if statistic not in STATISTICS or not traces:
        raise ValueError("请选择实际波形和支持的读数方式")
    if any(not number(v) for v in (minimum, maximum) if v is not None) or (
            minimum is not None and maximum is not None and minimum > maximum):
        raise ValueError("读数限值须为有限数，且下限不能大于上限")
    pair = statistic == "power_factor"
    if pair and len(traces) != 2:
        raise ValueError("功率因数需要两个通道：先电压，后电流")
    limited = minimum is not None or maximum is not None
    if any(s.lstrip("-").startswith(PERIOD_AVG) for s in traces) and (unit != "V" or statistic not in POINT_STATISTICS):
        raise ValueError(f"{PERIOD_AVG} 只用于直流母线电压和直流输出电压的逐点读数（min、max、abs_peak、samples，单位 V）："
                         "它们按一个开关周期的滑动平均判。电流、纹波、有效值照原样读")
    if not limited and statistic == "samples":
        raise ValueError("samples 是逐点对照限值的读数，需要 minimum 或 maximum；只想看极值请用 min / max")
    # Arguments that belong to another kind of reading are left out, not refused: a caller that
    # reads several quantities of one window tends to send the same set with every call.
    ignored = []
    if statistic not in CYCLE_STATISTICS and frequency_hz is not None:
        ignored.append("frequency_hz 和 cycle_signal（只用于有效值、频率、THD、功率因数）")
        frequency_hz = reference = None
    if statistic != "thd" and harmonics is not None:
        ignored.append("harmonics（只用于 THD）")
        harmonics = None
    if frequency_hz is not None and (not number(frequency_hz) or frequency_hz <= 0):
        raise ValueError("frequency_hz 须为正数")
    if frequency_hz is None and statistic in CYCLE_STATISTICS and statistic != "rms":
        raise ValueError("频率、THD 和功率因数读数需要 frequency_hz 作为实测基波的搜索提示")
    if harmonics is not None and (type(harmonics) is not int or not 2 <= harmonics <= MAX_HARMONICS):
        raise ValueError(f"harmonics 须为 2 到 {MAX_HARMONICS} 的整数")
    if expected_channels is not None and (type(expected_channels) is not int or expected_channels < 1):
        raise ValueError("expected_channels 须为正整数")
    if scope_state is not None:
        if statistic != "ripple_vpp" or not isinstance(scope_state, dict) or set(scope_state) != set(traces):
            raise ValueError("scope_state 需给每个纹波通道的滤波器状态")
        j, problem = scope_state_start(t, scope_state, window)
        if problem:
            raise ValueError(problem)
        if j:
            t = t[j:]
            traces = {s: y[j:] for s, y in traces.items()}
    if (steady_since_s is not None and (not number(steady_since_s) or steady_since_s < 0)
            or recorded_max_step_s is not None and (not number(recorded_max_step_s) or recorded_max_step_s <= 0)):
        raise ValueError("稳态时刻须非负，记录的仿真最大步长须为正数")
    point = allow_point and statistic in ("samples", "abs_peak", "min", "max")
    if (len(window) != 2 or not all(number(x) for x in window) or window[0] > window[1]
            or window[0] == window[1] and not point):
        raise ValueError("取样窗须给出递增的起止秒数")
    unit = {"frequency": "Hz", "thd": "", "power_factor": ""}.get(statistic, unit)
    missing = []
    result = {"statistic": statistic, "unit": unit, "limits": [minimum, maximum], "requested_window_s": list(window),
              "status": "open", "value": None, "channels": {}, "missing": missing}
    if ignored:
        result["ignored"] = ignored
    if not limited and len(traces) > 1 and not pair:
        result["note"] = "没有给限值：只读数，不判定；各通道读数在 channels 里，value 和图是第一个通道的，不比较最差通道"
    a, b = max(t[0], window[0]), min(t[-1], window[1])
    eps = clock_tol(max(abs(b), abs(window[1])))
    if a > b or a == b and not point:
        missing.append("记录未覆盖取样窗")
        return result
    if a-window[0] > eps or window[1]-b > eps:
        # the last row can stand less than one record step before the end of the run (34 ms at 150 ns ends at 33.9999 ms)
        short = len(t) > 1 and a - window[0] <= eps and window[1] - b < (t[-1] - t[-2]) * (1 + 1e-6)
        missing.append("取样窗在记录范围以外" + (f"：记录最后一点在 {t[-1]:.9g} s，离取样窗终点不到一个记录间隔（step 除不尽仿真时长）。"
                                       "把取样窗终点写成这一点，或把 step 改成能整除时长的值再跑" if short else ""))
    if bandwidth_hz is not None:
        if problem := bandwidth_issue(statistic, traces, bandwidth_hz):
            raise ValueError(problem)
        tau, least = 1 / (math.tau * bandwidth_hz), settling_s(bandwidth_hz)
        first, last = max(0, bisect_right(t, a) - 1), bisect_left(t, b)
        gap = max((t[j+1] - t[j] for j in range(first, last)), default=0.0)
        left = math.exp(-(a - t[0]) / tau)
        result["bandwidth"] = {"low_pass_hz": bandwidth_hz, "order": 1, "history_s": a - t[0], "max_record_gap_s": gap,
                               "start": (f"低通从记录第一点（{t[0]:.9g} s）的值起算"
                                         + ("，等于假定仿真开始前信号一直停在这个值" if t[0] <= eps else "")
                                         + f"；到取样窗起点，起始值的影响还剩 {left * 100:.2g}%")}
        if t[0] > eps and a - t[0] + eps < least:
            missing.append(f"取样窗前只有 {a - t[0]:.4g} s 记录，{bandwidth_hz:g} Hz 低通要先走 "
                           f"{least:.4g} s：窗的起点往后移，或换更早开始的记录")
        if gap > tau:
            result["bandwidth"]["note"] = (f"记录点最大间隔 {gap:.4g} s，大于这个带宽的时间常数 {tau:.4g} s："
                                           "两点之间的快变化没有记下来，读数受记录间隔限制，不是带宽限制")
        most = BANDWIDTH_GAP / bandwidth_hz
        if statistic in BANDWIDTH_PEAKS and gap > most * (1 + 1e-6) + max(1e-15, 4 * math.ulp(b)):
            finer = _round_down(most / 2)
            missing.append(f"这份记录读不出 {bandwidth_hz:g} Hz 带宽：取样窗里记录点最大间隔 {gap:.4g} s，要不超过 {most:.4g} s。"
                           "两点之间的快变化没有记下来，读数会偏低，也可能偏高，不能拿来判。"
                           f"把 fine_start 放到取样窗之前，fine_step 和 fine_max_step 取 {finer:.3g} s 或更小，重跑后再读；"
                           "尖峰窄的电路再减半跑一遍，两次读数相近才可用")
            result["not_judged"] = missing[-1]
    if expected_channels and len(traces) != expected_channels and not pair:
        missing.append(f"需要 {expected_channels} 个独立通道，实际 {len(traces)} 个")

    if statistic == "frequency":
        return _frequency(result, t, traces, [a, b], frequency_hz, minimum, maximum, eps, figure)
    cycles = None
    if frequency_hz is not None:
        base = reference if reference is not None else next(iter(traces.values()))
        cycles = whole_cycles(t, base, [a, b], frequency_hz)
        if cycles:
            result.update(cycles)
            a, b = cycles["window_s"]
            if abs(cycles["measured_hz"] - frequency_hz) > HINT_BAND * frequency_hz:
                result["frequency_mismatch"] = {"given_hz": frequency_hz, "measured_hz": cycles["measured_hz"]}
                missing.append(f"实测基波 {cycles['measured_hz']:.4g} Hz，与给定的 {frequency_hz:g} Hz 不符："
                               f"若这一项要求 {frequency_hz:g} Hz，说明电路没有运行在该工况（频率给定没有改过来），读数不能用来判定；"
                               f"若电路本来就该是 {cycles['measured_hz']:.4g} Hz，请把 frequency_hz 改成它再读")
        else:
            missing.append("缺少可解析的实测基波同向过零点")
        if b-a + eps < AC_MIN_WINDOW:
            missing.append(_short_window(cycles, b))
    if statistic == "ripple_vpp":
        first = max(0, bisect_right(t, a)-1)
        last = bisect_left(t, b)
        # A continuation may print its boundary a few femtoseconds before the
        # requested timestamp. Snap only that endpoint within the existing CSV
        # clock tolerance. A genuinely coarse bracketing interval counts in full.
        left = a if a-t[first] <= eps else t[first]
        right = b if t[last]-b <= eps else t[last]
        gap = max((right if j+1 == last else t[j+1]) - (left if j == first else t[j])
                  for j in range(first, last))
        result["scope"] = {"high_pass_hz": HIGH_PASS_HZ, "low_pass_hz": LOW_PASS_HZ, "order_each": 1,
                           "history_from_s": t[0], "max_record_gap_s": gap, "recorded_max_step_s": recorded_max_step_s,
                           "steady_since_s": steady_since_s}
        if scope_state is not None:
            result["scope"]["initial_state"] = scope_state
        elif a <= t[0] or t[0] > (steady_since_s or 0.) + eps:
            missing.append("窗前记录未覆盖稳态起点，缺少首行时刻的滤波器续接状态")
        if abs(b-a-RIPPLE_DURATION) > eps:
            missing.append("纹波须连续记录 10 ms")
        if gap > RIPPLE_MAX_GAP + max(1e-15, 4*math.ulp(b)):
            missing.append("原始记录点间隔超过 10 ns")
        if recorded_max_step_s is None or recorded_max_step_s > RIPPLE_MAX_GAP*(1+1e-10):
            missing.append("缺少仿真最大步长不超过 10 ns 的记录")
        early = (wait_shortened or {}).get("early_reading") or {} if isinstance(wait_shortened, dict) else {}
        # E must be the one of the problem's own 5 s wait, whatever wait the caller named (review of #330)
        skipped = a - steady_since_s if steady_since_s is not None else None
        shortened = (isinstance(wait_shortened, dict) and wait_shortened.get("status") == "steady"
                     and early.get("below_gate") and number(early.get("wait_s"))
                     and skipped is not None and early["wait_s"] + skipped >= RIPPLE_WAIT - eps
                     and steady_since_s is not None and abs(steady_since_s - wait_shortened.get("steady_since_s", -1)) <= eps
                     and a >= steady_since_s - eps)
        if shortened:
            # rule 1c: the 5 s wait is a pure wait; steady by its voltage's mean, E goes on the reading
            result["scope"]["wait_shortened"] = {"rule": "README 第四节 1c", "steady_since_s": steady_since_s,
                                                 "E": wait_shortened["early_reading"]["E"]}
        elif steady_since_s is None or a-steady_since_s+eps < RIPPLE_WAIT:
            missing.append("缺少稳态后等待 5 s 的依据（或在 plan_evidence 里给 steady：判纹波所在电压的均值稳定，"
                           "按第四节 1c 缩短等待，提前取样误差 E 加到纹波上）")
        # the steady history the record itself holds: a capture cut after the steady start begins its scope at its
        # first row, whatever wait the circuit had (review of #469: steady from 0 s, a CSV from 5 s read 57 mV
        # of a settled 113 mV and the margin said wide)
        covered = steady_since_s is not None and t[0] <= steady_since_s + eps
        history = None if steady_since_s is None else a - max(steady_since_s, t[0])
        if scope_state is None and (history is None or history + eps < RIPPLE_WAIT) and not (shortened and covered):
            # less steady history than the problem's wait: what the start of the record leaves in the coupling
            since = steady_since_s if steady_since_s is not None else settled_since_s
            settled = {s: settled_ripple(t, y, a, b, since) for s, y in traces.items()}
        else:
            settled = None
        traces = {s: scope_trace(t, y, b, (scope_state or {}).get(s)) for s, y in traces.items()}
    result["window_s"] = [a, b]
    result["samples"] = 1 if a == b else bisect_left(t, b) - bisect_right(t, a) + 2
    shown = None
    if statistic == "thd":
        if not cycles:
            return result
        count = harmonics or DEFAULT_HARMONICS
        result["harmonics"] = count
        channels = {s: {**spectrum(t, y, [a, b], cycles["cycles"], count), "points": [], "read_at_s": b}
                    for s, y in traces.items()}
        unread = [s for s, c in channels.items() if c["value"] is None]
        if unread:
            result["channels"] = channels
            limit = min(channels[s]["resolved_harmonics"] for s in unread)
            missing.append(f"记录点间隔只能分辨到 {limit} 次谐波，不足以计到 {count} 次：减小输出间隔后重跑"
                           if limit < count else "通道 " + "、".join(unread) + " 的基波接近零，无法算 THD")
            return result
    elif pair:
        if not cycles:
            return result
        (v_name, v), (i_name, i) = traces.items()
        power, v_rms, i_rms = port_power(t, v, i, [a, b])
        shown = f"{v_name}|{i_name}"
        if v_rms <= 0 or i_rms <= 0:
            missing.append("电压或电流的有效值为零，无法算功率因数")
            return result
        shift = _fundamental_phase(t, v, [a, b], cycles["cycles"]) - _fundamental_phase(t, i, [a, b], cycles["cycles"])
        channels = {shown: {"value": power / (v_rms * i_rms), "points": [], "read_at_s": b, "power_w": power,
                            "v_rms": v_rms, "i_rms": i_rms, "displacement_factor": math.cos(shift)}}
        if power < 0:
            missing.append("平均功率为负：电流通道的参考方向与电压相反（电压源的电流以流入正端为正，供电时读数为负）；"
                           "在电流通道名前加 - 取反后再读")
    else:
        channels = {s: _channel(t, y, [a,b], statistic, minimum, maximum) for s, y in traces.items()}
    worst = min(channels, key=lambda s: _margin(channels[s]["value"], minimum, maximum)) if limited else next(iter(channels))
    value = channels[worst]["value"]
    result.update(channels=channels, worst_signal=worst, value=value)
    if statistic == "ripple_vpp" and settled:
        best = max(settled, key=lambda s: settled[s]["value"])
        calm = settled[best]["value"]
        tail = value - calm
        dominant = tail > START_TAIL_SHARE * calm
        bounds = {s: v["bound"] for s, v in settled.items()}
        bound = None
        if all(bounds.values()):
            top = max(bounds, key=lambda s: bounds[s]["value"])
            bound = {"value": bounds[top]["value"], "worst_signal": top, "points": bounds[top]["points"],
                     "history_from_s": bounds[top]["history_from_s"],
                     "lowpass_10hz_range_v": bounds[top]["lowpass_10hz_range_v"]}
        # the bound is the design reading whenever it exists: it is at or above what the settled scope reads,
        # while the reading itself can be above (a start tail) or below it (a tail that cancels a ripple slower
        # than the coupling: review of #469, 113 mV read as 57 mV); without it there is no design reading
        usable = bound is not None
        earliest = until = None
        head = (f"窗前只有 {(a - t[0]) * 1e3:.4g} ms 记录，示波器 {HIGH_PASS_HZ:g} Hz 交流耦合（时间常数 "
                f"{1e3 / (math.tau * HIGH_PASS_HZ):.3g} ms）从记录首行起步，记录里没有题面先在稳态上等的 {RIPPLE_WAIT:g} s"
                f"：原样读 {value:.4g} V")
        if usable:
            # this record's bound only: with a half-step record design_margin grades both, and margin.text says which
            # number it took (review of #469: the note said 74 mV was graded while the margin took the twin's 86 mV)
            note = (f"{head}（窗均值起步估 {calm:.4g} V，两者都只作参考）。让示波器从 {_exact(bound['history_from_s'])} s "
                    f"起先走过窗前这段稳态记录（不少于 {SCOPE_HISTORY_TAUS:g} 个时间常数），耦合起始状态取这段记录的最低到最高"
                    f"都算一遍，最大读 {bound['value']:.4g} V：这是这份记录的设计读数；设计余量按哪个数评（附了步长减半记录时"
                    "两份一起评）、评不评，见 margin.text")
        else:
            if since is not None:
                earliest, until = _scope_window_hint(t, max(since, t[0]))
                # printed exactly (shortest round trip): at 15 s .9g printed 15.0795775 for the row 15.07957752, and
                # a window started at the printed time had no bound again (re-check of f1b2bf9d)
                where = (f"（稳态从 {_exact(since)} s 起"
                         + (f"，记录从 {_exact(t[0])} s 起" if t[0] > since + eps else "")
                         + f"，取样窗起点不早于 {_exact(earliest)} s（本记录的 earliest_window_start_s）"
                         + (f"，这份记录不够长，要把仿真延长到至少 {_exact(until)} s" if until is not None else "")
                         + "）")
            else:
                where = "（同时给 steady_since_s）"
            note = (f"{head}，窗均值起步估 {calm:.4g} V。窗前稳态记录不够，原样读数可能偏大（耦合的起始尾巴），"
                    f"也可能偏小（尾巴抵消比 {HIGH_PASS_HZ:g} Hz 慢的纹波），窗均值起步会抹掉慢纹波，都不能当设计读数，"
                    f"设计余量不评。要得到设计读数：给 scope_state（窗前示波器状态），或让取样窗前有至少 "
                    f"{SCOPE_HISTORY_S * 1e3:.3g} ms 的稳态记录{where}再读；拿到设计读数前先别为这项改设计")
        result["scope_settled"] = {
            "value": calm, "worst_signal": best, "channels": {s: v["value"] for s, v in settled.items()},
            "points": settled[best]["points"], "history_s": a - t[0], "start_tail_v": tail, "dominant": dominant,
            "bound": bound, "usable": usable, "note": note,
            # without a bound: where a window would have one, and how long the record must be, as numbers to pass back
            "earliest_window_start_s": earliest, "record_until_s": until}
    if statistic == "thd" and harmonics is None and limited:
        # the count is part of the definition: without it the reading stands only if the widest count agrees
        wide = max((c["to_20khz"]["value"] if "to_20khz" in c else max(c["to_order"].values(), default=c["value"])
                    for c in channels.values()))
        result["widest_value"] = wide
        if (_margin(value, minimum, maximum) >= -1e-12) != (_margin(wide, minimum, maximum) >= -1e-12):
            missing.append(f"谐波次数没有声明：计到 {DEFAULT_HARMONICS} 次为 {value*100:.4g}%，计到 20 kHz 为 {wide*100:.4g}%，"
                           "两种口径结论不同；请按题目写明 harmonics（计到第几次）")
    if not missing and limited:
        result["status"] = "pass" if _margin(value, minimum, maximum) >= -1e-12 else "fail"
    if figure is not None:
        _figure(figure, t, traces[i_name] if pair else traces[worst], result)
    return result


def _short_window(cycles, end: float) -> str:
    """Why a whole-cycle window is under 100 ms, and the window that would hold enough cycles.

    Six cycles of a wave measured at 60.003 Hz are 99.995 ms: a window asked for as "about 100 ms"
    falls short by a few microseconds on one record and not on the other (third trial run: all
    six rechecked AC readings ended undecided this way, with no reason given).
    """
    text = "实测整周期取样窗不足 100 ms"
    if not cycles:
        return text
    period, count = 1 / cycles["measured_hz"], cycles["cycles"]
    need = max(count + 1, math.ceil(AC_MIN_WINDOW / period - 1e-9))
    # a fiftieth of a cycle to spare: the measured period differs a little between records
    start = end - (need + .02) * period
    return (f"{text}：窗口内只有 {count} 个整周期（实测 {cycles['measured_hz']:.6g} Hz，合 {count * period * 1e3:.6g} ms）。"
            f"至少要 {need} 个整周期（{need * period * 1e3:.6g} ms）：终点不变时把窗口起点提前到 {start:.6g} s 或更早，"
            "或把终点相应延后，再读一次")


def _frequency(result, t, traces, window, frequency_hz, minimum, maximum, eps, figure):
    a, b = window
    missing = result["missing"]
    found = {s: whole_cycles(t, y, window, frequency_hz) for s, y in traces.items()}
    result["window_s"] = [a, b]
    result["samples"] = bisect_left(t, b) - bisect_right(t, a) + 2
    if not all(found.values()):
        missing.append("缺少可解析的实测基波同向过零点")
        return result
    short = [c for c in found.values() if c["window_s"][1] - c["window_s"][0] + eps < AC_MIN_WINDOW]
    if short:
        missing.append(_short_window(min(short, key=lambda c: c["window_s"][1] - c["window_s"][0]), b))
    channels = {s: {"value": c["measured_hz"], "points": [], "read_at_s": c["crossings_s"][1],
                    "crossings_s": c["crossings_s"], "cycles": c["crossing_cycles"]} for s, c in found.items()}
    limited = minimum is not None or maximum is not None
    worst = min(channels, key=lambda s: _margin(channels[s]["value"], minimum, maximum)) if limited else next(iter(channels))
    value = channels[worst]["value"]
    result.update(channels=channels, worst_signal=worst, value=value, measured_hz=value,
                  crossings_s=channels[worst]["crossings_s"], crossing_cycles=channels[worst]["cycles"])
    if not missing and limited:
        result["status"] = "pass" if _margin(value, minimum, maximum) >= -1e-12 else "fail"
    if figure is not None:
        _figure(figure, t, traces[worst], result)
    return result


def _figure(path, t, trace, result):
    from .readout_figure import write_figure
    shown = result
    if result["statistic"] == "thd":
        # a ratio reads better in percent on the figure; the result keeps the fraction
        data = result["channels"][result["worst_signal"]]
        shown = {**result, "unit": "%", "limits": [None if v is None else 100*v for v in result["limits"]],
                 "channels": {result["worst_signal"]: {**data, "value": 100*data["value"]}}}
    write_figure(path, t, trace, shown, trace_unit="" if result["statistic"] in CYCLE_STATISTICS[1:] else None)
    result["figure"] = shown["figure"]
