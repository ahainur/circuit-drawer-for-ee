"""Run an exported PLECS Standalone model on the workstation and retain its native outputs."""
import csv
import http.client
import json
import math
import os
import time
from bisect import bisect_right
from pathlib import Path
from urllib.parse import urlsplit

from .waveforms import column_defaults


def window_in(value, bounds, name, *, point=False):
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or not all(type(v) in (int, float) and math.isfinite(v) for v in value)
            or not bounds[0] <= value[0] <= value[1] <= bounds[1] + 8 * math.ulp(float(bounds[1]))
            or (value[0] >= min(value[1], bounds[1]) and not point)):
        raise ValueError(f'{name} 须是 {bounds} 内以秒为单位的起止时间')
    return [min(float(v), bounds[1]) for v in value]


def settings(options):
    allowed = {'record_window', 'timeout_s', 'readouts', 'efficiency'}
    if not isinstance(options, dict) or options.keys() - allowed:
        raise ValueError(f'plecs_run 可用字段为 {sorted(allowed)}')
    timeout = options.get('timeout_s', 300)
    if type(timeout) not in (int, float) or not 0 < timeout <= 86400:
        raise ValueError('plecs_run.timeout_s 须在 0 到 86400 秒之间')
    readouts = options.get('readouts', [])
    if not isinstance(readouts, list) or any(not isinstance(r, dict) or not {'signals', 'statistic', 'window'} <= r.keys()
            or r.keys() - {'signals', 'statistic', 'window', 'minimum', 'maximum', 'frequency_hz', 'cycle_signal',
                           'expected_channels', 'steady_since_s', 'unit', 'scope_state', 'harmonics'} for r in readouts):
        raise ValueError('plecs_run.readouts 每项采用 measure_waveform 的 signals、statistic、window 和测量选项')
    if 'efficiency' in options:
        from .plecs_efficiency import validate
        validate(options['efficiency'])
    return options


def rpc(method, args, timeout):
    endpoint = urlsplit(os.environ.get('CIRCUIT_DRAWER_PLECS_RPC', 'http://127.0.0.1:1080'))
    if endpoint.scheme != 'http' or endpoint.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('CIRCUIT_DRAWER_PLECS_RPC 须指向本机 PLECS Standalone 的 HTTP RPC 地址')
    conn = http.client.HTTPConnection(endpoint.hostname, endpoint.port or 80, timeout=timeout)
    try:
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'plecs.' + method, 'params': args}
        conn.request('POST', endpoint.path or '/', json.dumps(request, allow_nan=False), {'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f'PLECS {method} HTTP {response.status} {response.reason}')
        reply = json.load(response)
        if not isinstance(reply, dict) or 'result' not in reply:
            raise ValueError(f'PLECS {method}: {str(reply.get("error") if isinstance(reply, dict) else reply)[:2000]}')
        return reply['result']
    except (OSError, http.client.HTTPException) as exc:
        raise ValueError(f'PLECS {method} 未完成。核对本机 Standalone 已启动且 RPC 已开启（{endpoint.hostname}:{endpoint.port or 80}）：{exc}') from exc
    finally:
        conn.close()


def window_step(tr, bounds, field):
    split = tr.get('fine_start', 0)
    if not split or (bounds[1] <= split and bounds[0] < split):
        return tr[field]
    fine = tr['fine_' + field]
    return fine if bounds[0] >= split else max(tr[field], fine)


def recording(tr, options):
    bounds = window_in(options.get('record_window', [0, tr['stop']]), [0, tr['stop']], 'record_window')
    reads = [window_in(r['window'], bounds, '读数窗口', point=r['statistic'] == 'samples')
             for r in options.get('readouts', [])]
    marks = []
    if efficiency := options.get('efficiency'):
        a, b = window_in(efficiency['window'], bounds, 'efficiency.window')
        reads.append([a, b])
        # PLECS may return the left-hand value of a discrete update at b.
        after = b + max(64 * math.ulp(b), min((b-a) * 1e-5, window_step(tr, [b, b], 'max_step') / 4))
        if not b < after < b + (b-a):
            raise ValueError('效率窗口太窄，原生热损耗更新时刻无法分辨')
        marks = [a, b, after]
    return bounds, reads, marks


def grid_parts(bounds, transient, factor, marks):
    from .agent_results import OWN_RUN_LIMITS
    a, b = bounds
    fine = transient.get('fine_start') or math.inf
    edges = sorted({a, b, *(x for x in [fine, *marks] if a < x < b)})
    parts = []
    rows = 1
    for left, right in zip(edges, edges[1:]):
        step = transient['fine_step'] if left >= fine else transient['step']
        ratio = (right - left) / step
        if not math.isfinite(ratio) or ratio > OWN_RUN_LIMITS['max_rows']:
            raise ValueError('原生读数记录超过波形行数上限；用 record_window 只记录所需窗口及其前史，仿真仍从零运行')
        nearest = round(ratio)
        # Decimal absolute endpoints can subtract to a few ulps above a whole interval.
        on_grid = abs((right - left) - nearest * step) <= 4 * max(math.ulp(right), math.ulp(left))
        n = max(1, nearest if on_grid else math.ceil(ratio)) * (1 if factor == 1 else 2)
        parts.append((left, right, n))
        rows += n
    if marks and marks[-1] > b:
        parts.append((b, marks[-1], 1))  # one held-loss witness on either grid
        rows += 1
    if rows > OWN_RUN_LIMITS['max_rows']:
        raise ValueError(f'原生读数记录 {rows:,} 行，超过波形行数上限；缩小 record_window 并留足测量前史')
    return parts


def times_for(bounds, transient, factor, marks):
    times = [bounds[0]]
    for left, right, n in grid_parts(bounds, transient, factor, marks):
        times.extend(left + (right - left) * (i / n) for i in range(1, n))
        times.append(right)
    return times


def integration_segments(tr, end, factor):
    from .long_run import limits
    lim = limits(tr)
    split = tr.get('fine_start', 0)
    segments = [(0., end, tr['max_step'] * factor)]
    if 0 < split < end:
        segments = [(0., split, tr['max_step'] * factor), (split, end, tr['fine_max_step'] * factor)]
    steps = [(right-left)/h for left, right, h in segments]
    # The default allows a million steps in each phase. An explicit budget covers the entire run.
    total = sum(steps) if 'max_steps' in lim['set'] else max(steps)
    if total > lim['max_steps'] * (1 + 1e-9):
        raise ValueError(f'PLECS 从零到 {end:g} s 的积分步数约 {total:,.0f}，超过上限 {lim["max_steps"]:,}；'
                         '只在末段需要细积分时设置 fine_start、fine_step 和 fine_max_step')
    if len(segments) == 2 and segments[0][2] == segments[1][2]:
        return [(0., end, segments[0][2])]
    return segments


def preflight(tr, options):
    bounds, reads, marks = recording(tr, options)
    grid_parts(bounds, tr, 1, marks)
    end = max([bounds[1], *marks])
    segments = integration_segments(tr, end, 1)
    # The coarse prefix may be stored as filter history. An actual reading there must resolve the carrier.
    step = max(window_step(tr, w, 'step') for w in reads or [bounds])
    return {**tr, 'step': step, 'fine_step': step, 'max_step': max(h for _, _, h in segments)}


def native_rows(model, columns, times, start, stop, max_step, timeout, state):
    opts = {'TimeSpan': stop-start, 'MaxStep': max_step, 'Timeout': timeout,
            'OutputTimesOption': 'specified', 'OutputTimes': times}
    if state is not None:
        opts['InitialSystemState'] = state   # PLECS restores absolute time from this state
    options = {'SolverOpts': opts}
    data = rpc('simulate', [model, options], timeout + 30)
    stamps = data.get('Time', []) if isinstance(data, dict) else []
    values = data.get('Values', []) if isinstance(data, dict) else []
    if (not isinstance(stamps, list) or not isinstance(values, list)
            or len(stamps) != len(times) or len(values) != len(columns) - 1
            or any(not isinstance(ch, list) or len(ch) != len(stamps) for ch in values)
            or any(type(t) not in (int, float) or not math.isfinite(t) or abs(t - expected) > 8 * math.ulp(expected)
                   for t, expected in zip(stamps, times)) or any(b <= a for a, b in zip(stamps, stamps[1:]))):
        raise ValueError('PLECS 返回的实际时间、点数或原生输出通道与请求不一致')
    for row in zip(stamps, *values):
        if not all(type(v) in (int, float) and math.isfinite(v) for v in row):
            raise ValueError('PLECS 返回了非有限波形读数')
        yield row


def capture(model, columns, times, max_step, timeout, csv_path, *, segments=None):
    segments = segments or [(0., times[-1], max_step)]
    deadline = time.monotonic() + timeout
    state, first = None, 0
    first_time = previous = None
    gap = 0.
    tmp = csv_path.with_suffix('.pending')
    try:
        with tmp.open('w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow(columns)
            for start, stop, h in segments:
                last = bisect_right(times, stop)
                points = times[first:last]
                if not points or points[-1] != stop:
                    points.append(stop)  # verify the prefix endpoint even if the CSV starts later
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError('PLECS 分段运行超过本次求解的墙钟时间上限')
                for i, row in enumerate(native_rows(model, columns, points, start, stop, h, remaining, state)):
                    if first+i < last:
                        if previous is not None:
                            if row[0] <= previous:
                                raise ValueError('PLECS 接续处的实际时间没有递增')
                            gap = max(gap, row[0]-previous)
                        else:
                            first_time = row[0]
                        writer.writerow(row)
                        previous = row[0]
                first = last
                if stop < times[-1]:
                    state = rpc('get', [model, 'SystemState'], min(30., max(.001, deadline-time.monotonic())))
                    if (not isinstance(state, dict) or type(state.get('StopTime')) not in (int, float)
                            or not math.isclose(state['StopTime'], stop, rel_tol=0., abs_tol=8*math.ulp(stop))
                            or not isinstance(state.get('States'), list)):
                        raise ValueError('PLECS 未返回分段终点的完整 SystemState，无法从此前史续跑')
        tmp.replace(csv_path)
    finally:
        tmp.unlink(missing_ok=True)
    return {'path': str(csv_path), 'points': first, 'window_s': [first_time, previous],
            'record_max_gap_s': gap, 'max_step_s': max_step,
            'segments': [dict(start_s=a, stop_s=b, max_step_s=h) for a, b, h in segments]}


def run(exported, options, workspace, result):
    from .agent_results import file_record
    from .plecs_efficiency import compare_runs
    model, manifest_file = map(Path, exported['files'][:2])
    manifest = json.loads(manifest_file.read_text(encoding='utf-8'))
    # Automatic execution accepts the same scalar controller language as the local simulator.
    # Export-only still supports bodies that the owner builds separately in the native application.
    from .control import c_subset
    for block in (manifest.get('control') or {}).get('blocks', []):
        if block['kind'] == 'c':
            p = block['params']
            if '\\' in p['c']['body'] or '??/' in p['c']['body']:
                raise ValueError('自动运行的 C 控制程序不支持续行')
            c_subset.parse(p['c'], p['names'], [name.split('.', 1)[1] for name in p['outs']])
    tr, columns = manifest['transient'], manifest['columns']
    bounds, _, marks = recording(tr, options)
    readouts = options.get('readouts', [])
    efficiency = options.get('efficiency')
    timeout = options.get('timeout_s', 300)
    native = {'started_at_s': 0, 'record_window': bounds, 'channels': [{'column': c, 'unit': column_defaults(c)['unit']} for c in columns[1:]],
              'readouts': []}
    if efficiency:
        native['loss_read_at_s'] = marks[-1]
    result.update(plecs_run=native, engine={'name': 'PLECS Standalone', 'version': '', 'where': 'local', 'transport': 'RPC'})
    try:
        rpc('load', [str(model)], 30)
        try:
            for label, factor in [('base', 1.), ('half', .5)]:
                if label == 'half' and not (readouts or efficiency):
                    break
                times = times_for(bounds, tr, factor, marks)
                segments = integration_segments(tr, times[-1], factor)
                recorded_step = window_step(tr, [bounds[0], times[-1]], 'max_step') * factor
                native[label] = capture(model.stem, columns, times, recorded_step,
                                        timeout, model.parent / (label + '.csv'), segments=segments)
                result['files'].append(file_record(native[label]['path'], result['run_id']))
                result['ran'] = True
        finally:
            try:
                rpc('close', [model.stem], 30)
            except ValueError as exc:
                native['close_error'] = str(exc)
    except (ValueError, OSError) as exc:
        native['error'] = str(exc)
        result['engine_status'] = 'partial' if result['ran'] else 'error'
    for entry in readouts:
        if 'base' not in native:
            reading = {'status': 'open', 'missing': [native['error']]}
        else:
            try:
                reading = workspace.measure_waveform(native['base']['path'], **entry, auto_recheck=False,
                    recorded_max_step_s=window_step(tr, entry['window'], 'max_step'),
                    half_step_path=native.get('half', {}).get('path'))
                if 'half' not in native:
                    reading.pop('next_step', None)
                    reading.update(status='open', missing=[*reading.get('missing', []), native['error']])
                if reading.get('figure'):
                    result['files'].append(file_record(reading['figure'], result['run_id']))
            except (ValueError, OSError) as exc:
                reading = {'status': 'open', 'missing': [str(exc)]}
        native['readouts'].append({'request': entry, **reading})
    if efficiency:
        native['efficiency'] = compare_runs(manifest, efficiency, native)
