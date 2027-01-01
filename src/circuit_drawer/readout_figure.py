"""Portable SVG evidence from full-resolution meter readings and the original trace."""
from bisect import bisect_left
from html import escape
from pathlib import Path

from .waveforms import Data, samples
from .waveform_readout import at


def _filters(reading) -> str:
    if reading["statistic"] == "ripple_vpp":
        return " · 10 Hz HP / 20 MHz LP"
    band = (reading.get("bandwidth") or {}).get("low_pass_hz")
    return f" · {band / 1e6:.6g} MHz LP" if band and band >= 1e6 else f" · {band / 1e3:.6g} kHz LP" if band else ""


def write_figure(path, times, values, reading, *, trace_unit=None, title=None):
    signal, metric = reading["worst_signal"], reading["statistic"]
    a, b = reading["window_s"]
    unit = reading["unit"]
    data = reading["channels"][signal]
    points, value = data["points"], data["value"]
    limits = [v for v in reading["limits"] if v is not None]
    # RMS, Vpp and other window statistics have their own vertical scale.
    separate = metric not in ("max", "min", "samples", "abs_peak")
    pad = (b-a)*.06
    if a == b:
        j = bisect_left(times, a)
        pad = (times[min(j+1, len(times)-1)] - times[max(j-1, 0)]) / 2 or 1e-9
    left, right = a-pad, b+pad
    trace_t = times if len(values) == len(times) else times[:len(values)]
    preview = samples(Data({signal: values}, trace_t), signal, [left,right], budget=1400)
    start, end = max(left, trace_t[0]), min(right, trace_t[-1])
    trace = {x: y for x,y in preview if start < x < end}
    trace.update((x, at(trace_t, values, x)) for x in (start, a, b, end))
    trace.update(points)
    trace = sorted(trace.items())
    if metric == "abs_peak":
        trace = [(x,abs(y)) for x,y in trace]
        points = [(x,abs(y)) for x,y in points]
    x0, x1 = 90, 745
    def sx(x):
        return x0 + (x-left)/(right-left)*(x1-x0)

    height = 364 if separate else 253
    unit_text = escape(unit)
    label = escape(title or signal)
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="820" height="{height}" viewBox="0 0 820 {height}">',
           f'<title>{label} · {escape(metric)}</title><rect width="100%" height="100%" fill="white"/>',
           '<g font-family="Arial, sans-serif" font-size="13" fill="#172d39">',
           f'<text x="20" y="24" font-size="17">{label} · {escape(metric)}</text>',
           f'<text x="20" y="47">取样窗 {a:.12g} – {b:.12g} s　　读数 {value:.8g} {unit_text}</text>']
    if reading.get("missing"):
        out.append('<text x="794" y="25" text-anchor="end" fill="#8a4718">证据不足</text>')

    def panel(top, bottom, ys, bounds):
        lo, hi = min(ys), max(ys)
        margin = max((hi-lo)*.18, abs(hi)*1e-7, 1e-12)
        lo, hi = lo-margin, hi+margin
        def sy(y):
            return bottom - (y-lo)/(hi-lo)*(bottom-top)
        out.append(f'<rect x="{sx(a):.2f}" y="{top}" width="{sx(b)-sx(a):.2f}" height="{bottom-top}" fill="#eef6f7"/>')
        for y in (lo, (lo+hi)/2, hi):
            out.append(f'<path d="M{x0} {sy(y):.2f}H{x1}" stroke="#d9e2e5"/>')
            out.append(f'<text x="{x0-6}" y="{sy(y)+4:.2f}" text-anchor="end">{y:.5g}</text>')
        for x in (a,b):
            out.append(f'<path class="window-edge" data-time="{x:.12g}" d="M{sx(x):.2f} {top}V{bottom}" '
                       'stroke="#377776" stroke-dasharray="3 3"/>')
        for v in bounds:
            out.append(f'<path class="limit" data-value="{v:.12g}" d="M{x0} {sy(v):.2f}H{x1}" '
                       'stroke="#a23d2d" stroke-width="1.5" stroke-dasharray="7 4"/>')
            out.append(f'<text x="{x1+4}" y="{sy(v)+4:.2f}" fill="#8b301e">{v:.5g}</text>')
        return sy

    def dot(x, y, sy, caption):
        out.append(f'<circle class="worst-point" data-time="{x:.12g}" data-value="{y:.12g}" '
                   f'cx="{sx(x):.2f}" cy="{sy(y):.2f}" r="4.2" fill="#ce641c" stroke="white">'
                   f'<title>{escape(caption)} · {x:.12g} s · {y:.9g}</title></circle>')

    top_limits = [] if separate else limits
    yvals = [y for _, y in trace] + [y for _, y in points] + top_limits
    sy = panel(77, 185, yvals or [value], top_limits)
    out.append(f'<text x="{x0}" y="70">{escape(trace_unit if trace_unit is not None else unit)}'
               f'　{escape(signal)}{_filters(reading)}</text>')
    coords = " ".join(f"{sx(x):.2f},{sy(y):.2f}" for x,y in trace)
    out.append(f'<polyline points="{coords}" fill="none" stroke="#166687" stroke-width="1.4"/>')
    for x,y in points:
        dot(x,y,sy,signal)
    bottom = 185
    if separate:
        bottom = 290
        sy = panel(225, bottom, [value, *limits], limits)
        out.append(f'<text x="{x0}" y="216">{escape(metric)} / {unit_text}</text>')
        out.append(f'<path d="M{sx(a):.2f} {sy(value):.2f}H{sx(b):.2f}" stroke="#166687" stroke-width="2"/>')
        dot(data.get("read_at_s", b), value, sy, "窗口读数")
    for x in (a,b):
        out.append(f'<text x="{sx(x):.2f}" y="{bottom+19}" text-anchor="middle">{x:.8g} s</text>')
    marks = "　".join(f"{x:.12g} s / {y:.7g}" for x,y in points)
    out.append(f'<text x="20" y="{height-15}">红虚线为限值　绿竖线为窗界　橙点为'
               + (f'实测极值　{marks}' if points else '整窗读数　取样终点标记') + '</text></g></svg>')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out), encoding="utf-8")
    reading["figure"] = str(path)
