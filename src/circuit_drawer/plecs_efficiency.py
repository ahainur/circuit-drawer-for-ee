"""Window energy balance for PLECS. Keep electrical and thermal losses on the same boundary."""
import math
from bisect import bisect_left, bisect_right
from pathlib import Path

from . import efficiency, step_check
from .spec_run import Wave
from .waveform_readout import port_power


def _core_cycles(manifest, wave, ref, window, gate_edges):
    from .stress_table import rising_edges

    a, b = window
    parts, nodes = manifest['parts'], manifest.get('pin_nodes', {})
    # Use drawing pins: a current probe can split the source's native node in two.
    rails = {nodes.get(f"{p['source']}.{pin}") for p in parts if p['kind'] == 'V' for pin in ('a', 'b')}
    winding_nodes = {nodes.get(f'{ref}.a'), nodes.get(f'{ref}.b')} - {None, '0'} - rails
    switches = [p for p in parts if 'gate_column' in p['params']]
    adjacent = [p for p in switches if winding_nodes.intersection(
        nodes.get(f"{p['source']}.{pin}") for pin in ('d', 's', 'c', 'e'))]
    cycles = {}
    for switch in adjacent or switches:
        gate = switch['params']['gate_column']
        if gate not in gate_edges:
            gate_edges[gate] = rising_edges(wave.t, wave.column(gate))
        ticks = gate_edges[gate]
        first, last = bisect_right(ticks, a) - 1, bisect_left(ticks, b)
        if first >= 0 and last < len(ticks):
            cycles[gate] = ticks[first:last + 1]
    if not cycles:
        raise ValueError('记录未覆盖首尾磁通周期，请在 record_window 两端各多留至少一个实测开关周期')
    counts = [len(ticks) for ticks in cycles.values()]
    if not adjacent and max(counts) - min(counts) > 1:
        raise ValueError('电感未直接连接可辨识的开关节点，多个载波的周期数不同')
    gate = max(cycles, key=lambda g: len(cycles[g]))
    return gate, cycles[gate]


def _winding_loss(manifest, wave, item, window, gate_edges):
    from .parts import core_loss

    ref, design = item['ref'], item['design']
    winding, = [p for p in manifest['parts'] if p['source'] == ref and p['kind'] == 'L']
    params = winding['params']
    if not math.isclose(params['value'], design['inductance_h'], rel_tol=1e-6):
        raise ValueError('电感值已改变，须重新选磁件')
    if design['turns'] <= 0 or design['inductance_h'] <= 0:
        raise ValueError('磁件匝数和电感量须为正')
    column = params['core_current_column']
    gate, bounds = _core_cycles(manifest, wave, ref, window, gate_edges)
    watts, hz, extrapolated = core_loss(design, wave.t, wave.column(column), bounds, window=window)
    return dict(watts=watts, current_column=column, gate_column=gate, cycle_support_s=[bounds[0], bounds[-1]],
                cycles=len(bounds) - 1, frequency_hz=hz, material_extrapolated=extrapolated,
                basis=f"iGSE，{design['core']} / {design['material']}，{design['turns']} 匝，{design['temperature_c']:g} °C")


def _shunt_loss(wave, item, window):
    from .parameter_search import interval, mean

    probe, ohm = item['probe'], item['ohm']
    column = wave.resolve(wave.columns, probe)
    if not column.endswith('_A') or type(ohm) not in (int, float) or not math.isfinite(ohm) or ohm < 0:
        raise ValueError(f'{probe} 须为实测电流通道，采样电阻须为有限的非负数')
    t, current = interval(wave.t, wave.column(column), *window)
    rms2 = mean(t, current, square=True)
    return dict(watts=ohm * rms2, current_column=column, ohm=ohm, rms_a=math.sqrt(rms2), basis=item['basis'])


def window_losses(manifest, wave, window):
    """Measure the selected parts on this run, including the partial cycles at both endpoints."""
    measured, pending, gate_edges = [], [], {}
    for item in manifest.get('target_options', {}).get('window_losses', []):
        try:
            if 'probe' in item:
                reading = _shunt_loss(wave, item, window)
            else:
                reading = _winding_loss(manifest, wave, item, window, gate_edges)
            watts = reading['watts']
            if not math.isfinite(watts) or watts < 0:
                raise ValueError('损耗读数无效')
            measured.append(dict(name=item['name'], category=item['category'], ref=item.get('ref'),
                                 energy_j=watts * (window[1] - window[0]), window_s=window, **reading))
        except (KeyError, TypeError, ValueError, ArithmeticError, StopIteration) as exc:
            detail = str(exc) or '无法匹配所选磁芯或原生绕组'
            pending.append({**item, 'reason': f"{item['name']}（{item.get('ref') or item.get('probe')}）缺同窗损耗：{detail}"})
    return measured, pending


def validate(request):
    keys = {'window', 'minimum_pct', 'input', 'output', 'losses', 'auxiliary_none', 'storage',
            'window_basis', 'parameter_basis'}
    if not isinstance(request, dict) or request.keys() - keys or 'window' not in request:
        raise ValueError(f'plecs_run.efficiency 可用字段为 {sorted(keys)}，须给出 window')
    limit = request.get('minimum_pct')
    if type(limit) not in (int, float) or not 0 < limit <= 100:
        raise ValueError('efficiency.minimum_pct 用百分数，如 90 或 95')
    for name in ('input', 'output'):
        ports = efficiency._ports(request.get(name), name)
        pairs = [(p['voltage'], p['current']) for p in ports]
        if len(set(pairs)) != len(pairs) or any(isinstance(p['current_sign'], bool) for p in ports):
            raise ValueError(f'{name} 的测点对须独立，current_sign 为 1 或 -1')
    losses = efficiency._extras(request.get('losses'), request.get('auxiliary_none'))
    if any(x['category'] == 'device' for x in losses):
        raise ValueError('原生效率用每个半导体的 PLECS 热模型，不能用手填 device 项重复计数')
    refs = request.get('storage', [])
    if not isinstance(refs, list) or any(not isinstance(ref, str) or not ref for ref in refs) or len(set(refs)) != len(refs):
        raise ValueError('storage 填内部电容 ID 列表，每个电容只计一次')
    for k in ('window_basis', 'parameter_basis'):
        if k in request and not isinstance(request[k], str):
            raise ValueError(f'{k} 须写明依据')


def balance(manifest, req, path, loss_read_at):
    wave = Wave(Path(path), {})
    a, b = req['window']
    dt = b - a
    # capture explicitly includes both loss-window boundaries in the output schedule.
    def sample(name, t):
        i = bisect_left(wave.t, t)
        i = min((max(0, i-1), min(i, len(wave.t)-1)), key=lambda k: abs(wave.t[k]-t))
        if not math.isclose(wave.t[i], t, rel_tol=0., abs_tol=8 * math.ulp(t)):
            raise ValueError('原生记录缺少效率窗口端点')
        return wave.column(name)[i]

    totals, ports, devices, stored, missing = {}, {}, [], [], []
    for side in ('input', 'output'):
        ports[side] = []
        measured = set()
        for p in efficiency._ports(req[side], side):
            v, i = (wave.resolve(wave.columns, p[k]) for k in ('voltage', 'current'))
            if not v.endswith('_V') or not i.endswith('_A') or any(p[k].startswith('-') for k in ('voltage', 'current')):
                raise ValueError('功率使用 V、A 原始通道，电流方向用 current_sign 指明')
            if (v, i) in measured:
                raise ValueError(f'{side} 中同一对实测通道重复计入')
            measured.add((v, i))
            watts, vrms, irms = port_power(wave.t, wave.column(v), wave.column(i), [a, b])
            ports[side].append({**p, 'watts': watts * p['current_sign'], 'v_rms': vrms, 'i_rms': irms})
        totals[side] = math.fsum(p['watts'] for p in ports[side])
    parts = manifest['parts']
    for p in parts:
        params = p['params']
        if col := params.get('state_voltage_column'):
            start, end = sample(col, a), sample(col, b)
            stored.append({'ref': p['source'], 'start_v': start, 'end_v': end,
                           'delta_j': .5 * params['value'] * (end**2 - start**2)})
        if p['kind'] not in ('S', 'Q', 'D', 'SCR'):
            continue
        thermal = params.get('thermal', {})
        if not thermal.get('window_w'):
            missing.append(f"{p['source']} ({p['name']}, {p['kind']}) 缺原生热模型")
            continue
        terms = set(thermal['loss_terms'])
        required = {'ConductionLoss', 'TurnOffLoss'}
        if p['kind'] != 'D':
            required.add('TurnOnLoss')
        if required - terms:
            missing.append(f"{p['name']} 的器件表缺 {', '.join(sorted(required - terms))}")
        watts = {k: sample(col, loss_read_at) for k, col in thermal['window_w'].items()}
        if any(x < -1e-12 for x in watts.values()):
            missing.append(f"{p['name']} 的损耗读数为负，须核对器件范围和功率方向")
        devices.append({'ref': p['source'], 'component': thermal['component'], 'xml_sha256': thermal['sha256'],
                        'case_temperature_c': thermal['case_temperature_c'], **watts,
                        'switching_energy_j': watts['switching'] * dt})
    if not any(p['kind'] in ('S', 'Q', 'SCR') for p in parts):
        missing.append('模型缺少实际开关器件')
    extras = efficiency._extras(req.get('losses'), req.get('auxiliary_none'))
    selected, pending = window_losses(manifest, wave, [a, b])
    extras.extend(selected)
    missing.extend(item['reason'] for item in pending)
    by_category = {(r['category'], r['ref']) for r in extras}
    drawings = [manifest['drawing'], *(s['drawing'] for s in manifest.get('subsystems', []))]
    kinds = {ref: element[0] for d in drawings for ref, element in d['elements'].items()}
    series_r = {p['source'] for p in parts if p['kind'] == 'R' and p['params'].get('value', 0) > 0}
    for ref, kind in kinds.items():
        if kind not in ('L', 'T') and not kind.startswith('transformer'):
            continue
        if ('core', ref) not in by_category:
            missing.append(f'{ref} 缺磁芯损耗或已计入的依据')
        if ref not in series_r and ('copper', ref) not in by_category:
            missing.append(f'{ref} 缺铜损')
        if ref in series_r and any(x['category'] == 'copper' and x['ref'] == ref and x['watts'] for x in extras):
            missing.append(f'{ref} 已有串联铜阻，须核对外加铜损是否重复')
    if not any(x['category'] == 'auxiliary' for x in extras) and not req.get('auxiliary_none'):
        missing.append('缺控制、驱动等辅助用电或已经由输入端承担的依据')
    if not req.get('window_basis', '').strip():
        missing.append('缺冻结工况、取样窗和内部储能边界的依据')
    if not req.get('parameter_basis', '').strip():
        missing.append('缺器件工作温度、磁件和电容寄生、效率下界取值的依据')
    pin = totals['input'] + sum(d['conduction'] + d['switching'] - d['electrical'] for d in devices) + sum(x['watts'] for x in extras)
    eout = totals['output'] * dt + sum(x['delta_j'] for x in stored)
    ein = pin * dt
    pct = 100 * eout / ein if ein > 0 else None
    if pct is None or totals['input'] <= 0 or totals['output'] <= 0 or not 0 < pct <= 100:
        missing.append('端口方向、储能或损耗边界无法支持该能量比')
    return {'ports': ports, 'port_input_w': totals['input'], 'port_output_w': totals['output'],
            'devices_w': devices, 'extra_losses': extras, 'storage': stored, 'pending_losses': pending,
            'input_j': ein, 'useful_j': eout, 'efficiency_pct': pct, 'missing': missing}


def compare_runs(manifest, req, native):
    limit = req['minimum_pct']
    report = {'status': 'open', 'scope': 'specified_window', 'request': req, 'missing': []}
    for label in ('base', 'half'):
        if label not in native:
            report['missing'].append(native.get('error', f'缺 {label} 原生波形'))
            break
        try:
            row = balance(manifest, req, native[label]['path'], native['loss_read_at_s'])
        except (ValueError, OSError) as exc:
            report['missing'].append(str(exc))
            break
        report[label] = row
        report['missing'].extend(row['missing'])
    report['missing'] = list(dict.fromkeys(report['missing']))
    if 'half' in report:
        x, y = (report[k]['efficiency_pct'] for k in ('base', 'half'))
        check = step_check.compare(x, y, step_check.DEFAULT_TOLERANCE)
        report['step_check'] = check
        if not check['converged'] or (x >= limit) != (y >= limit):
            report['missing'].append('原步长与减半读数未收敛或跨越限值')
        elif not report['missing']:
            report['status'] = 'pass' if min(x, y) >= limit else 'fail'
    return report
