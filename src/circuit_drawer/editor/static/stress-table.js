document.getElementById('stressTable').onclick = () => {
  showDialog('器件应力与选型表', `<form id="stressInputs">
    <label class="export-row">末段完整周期数 <input name="cycles" type="number" min="1" max="999999999" value="8" required></label>
    <label class="export-row">器件数据配置（可选） <input name="powerFile" placeholder="power-data.json"></label>
    <button type="submit">运行分析</button></form>
    <p id="stressStatus" role="status"></p><div id="stressResult"></div>`);
  const form = document.getElementById('stressInputs');
  const status = document.getElementById('stressStatus');
  const result = document.getElementById('stressResult');
  function number(value) { return value == null ? '—' : Number(value.toPrecision(6)).toString(); }
  function table(title, headings, rows, host = result) {
    const el = document.createElement('table');
    el.createCaption().textContent = title;
    const header = el.createTHead().insertRow();
    for (const heading of headings) {
      const th = document.createElement('th');
      th.scope = 'col';
      th.textContent = heading;
      header.append(th);
    }
    const body = el.createTBody();
    for (const fields of rows) {
      const row = body.insertRow();
      for (const value of fields) {
        const cell = row.insertCell();
        if (value instanceof Node) cell.append(value);
        else cell.textContent = value;
      }
    }
    host.append(el);
  }
  function show(report, csv) {
    const link = document.createElement('a');
    link.download = 'stress.csv';
    link.textContent = '导出 CSV';
    link.href = 'data:text/csv;charset=utf-8,' + encodeURIComponent('\uFEFF' + csv);
    result.append(link);
    const tail = report.windows.steady;
    const range = document.createElement('p');
    range.textContent = tail.reason || `${tail.reference} · ${tail.cycles} T · ${number(tail.start_s)}–${number(tail.end_s)} s`;
    result.append(range);
    const rows = [];
    for (const part of report.rows) {
      const ref = part.winding ? part.ref + ':' + part.winding : part.ref;
      if (part.reason) rows.push([ref, part.reason, '', '', '', '', '']);
      for (const m of Object.values(part.metrics)) {
        let rating = m.rating_reason || '—';
        if (m.minimum != null) {
          rating = document.createElement('span');
          rating.append(m.rating, ' ≥ ' + number(m.minimum));
        }
        rows.push([ref, m.label, m.unit, m.steady_reason || number(m.steady), m.full_reason || number(m.full),
          number(m.full_at_s), rating]);
      }
    }
    table('器件应力', ['器件', '指标', '单位', '稳态窗口', '全程', '峰值时刻 (s)', '额定下限'], rows);
    const steps = report.source_steps.flatMap(event => event.inductors.map(peak => [
      event.source, number(event.start_s), peak.ref, peak.reason || number(peak.peak_a), number(peak.at_s),
      number(peak.difference_a), peak.comparison_reason || number(peak.difference_pct)]));
    if (steps.length) table('电源阶跃', ['电源', '阶跃时刻 (s)', '电感', '阶跃后峰值 (A)', '峰值时刻 (s)', '增量 (A)', '增幅 (%)'], steps);
    if (report.losses) {
      const losses = report.losses;
      const source = document.createElement('p');
      if (losses.demo) source.append('演示数据', ' · ');
      source.append(losses.reason || losses.source);
      result.append(source);
      if (losses.rows.length) table('末周期损耗与结温', ['器件', '型号', '导通 (W)', '开关 (W)', '器件内合计 (W)', '壳温 (°C)', '估算结温 (°C)', '说明'],
        losses.rows.map(r => [r.ref, r.model?.part || '—', number(r.conduction_w), number(r.switching_w),
          number(r.total_w), number(r.operating?.tc), number(r.tj_c), r.reason || r.temperature_reason || '']));
      const note = document.createElement('p');
      note.textContent = losses.note;
      result.append(note);
    }
    const details = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = '降额系数与出处';
    details.append(summary);
    table('本次选型系数', ['系数', '实际倍数', '出处'], Object.entries(report.factors).map(([name, f]) => {
      const a = document.createElement('a');
      a.href = f.url;
      a.textContent = f.source;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      return [name, number(f.value), a];
    }), details);
    result.append(details);
    const note = document.createElement('p');
    note.textContent = report.note;
    result.append(note);
  }
  form.oninput = () => { result.replaceChildren(); status.textContent = ''; };
  form.onsubmit = async event => {
    event.preventDefault();
    const cycles = form.elements.cycles.value;
    const powerFile = form.elements.powerFile.value.trim();
    for (const field of form.elements) field.disabled = true;
    result.replaceChildren();
    status.textContent = '正在运行 ngspice…';
    try {
      const response = await api('/api/stress-table', {layout, profile, window:'last:' + cycles, power_file:powerFile || null});
      show(response.report, response.csv);
      status.textContent = '';
    } catch (error) {
      status.textContent = error.message;
    } finally {
      for (const field of form.elements) field.disabled = false;
    }
  };
};
