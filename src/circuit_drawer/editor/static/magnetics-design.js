document.getElementById('magneticsDesign').onclick = () => {
  showDialog('磁件设计', `<form id="magneticsInputs">
    <label class="export-row">末段完整周期数 <input name="cycles" type="number" min="1" max="999999999" value="8" required></label>
    <label class="export-row">磁芯材料 <select name="material">
      <option value="N87">N87</option><option value="N97">N97</option><option value="PC40">PC40</option>
      <option value="3C90">3C90</option><option value="3C95">3C95</option></select></label>
    <label class="export-row">设计温度 (°C) <input name="temperature" type="number" min="25" max="120" step="any" value="100" required></label>
    <label class="export-row">温升上限 (K) <input name="rise" type="number" min="1" max="200" step="any" value="40" required></label>
    <label class="export-row">磁芯 <select name="family">
      <option value="etd">铁氧体 ETD</option><option value="pq">铁氧体 PQ</option><option value="e">铁氧体 E</option>
      <option value="ferrite">铁氧体 ETD、PQ、E 都试</option><option value="powder">粉芯磁环（只用于电感）</option>
      <option value="all">全部都试</option></select></label>
    <label class="export-row">粉芯材料 <select name="powder">
      <option value="auto">逐个试</option><option>Kool Mµ 26</option><option>Kool Mµ 40</option><option>Kool Mµ 60</option>
      <option>Kool Mµ 90</option><option>High Flux 26</option><option>High Flux 60</option><option>XFlux 26</option>
      <option>XFlux 60</option><option>MPP 60</option><option>MPP 125</option><option>Edge 60</option></select></label>
    <label class="export-row">饱和核对依据 <select name="saturation">
      <option value="full">全程峰值（含启动冲击）</option><option value="steady">稳态峰值（须有软启动）</option>
      <option value="limit">限流保护点</option></select></label>
    <label class="export-row">限流点 (A) <input name="limit" type="number" min="0" step="any" value="0"></label>
    <label class="export-row">导线 <select name="wire">
      <option value="round">漆包圆线多股并绕</option><option value="litz">利兹线</option><option value="auto">两种都试</option></select></label>
    <label class="export-row">变压器绕法 <select name="arrangement">
      <option value="sequential">原边、副边依次绕</option><option value="interleaved">交错（原边两半夹住副边）</option></select></label>
    <label class="export-row">安规爬电距离 (mm，0 为只做功能绝缘) <input name="creepage" type="number" min="0" step="any" value="0"></label>
    <button type="submit">运行设计</button></form>
    <p id="magneticsStatus" role="status"></p><div id="magneticsResult"></div>`);
  const form = document.getElementById('magneticsInputs');
  const status = document.getElementById('magneticsStatus');
  const result = document.getElementById('magneticsResult');
  function number(value, digits = 4) { return value == null ? '—' : Number(value.toPrecision(digits)).toString(); }
  function windings(list) {
    const host = document.createElement('div');
    for (const w of list) {
      const line = document.createElement('div');
      line.textContent = `${w.name} ${w.turns} 匝 ${w.conductor_label || `φ${number(w.wire_mm)} mm×${w.strands} 股`} ${w.layers} 层`;
      host.append(line);
    }
    return host;
  }
  function paragraph(text) {
    const p = document.createElement('p');
    p.textContent = text;
    result.append(p);
    return p;
  }
  function table(title, headings, rows) {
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
    result.append(el);
  }
  function download(name, label, type, text) {
    const link = document.createElement('a');
    link.download = name;
    link.textContent = label;
    link.href = `data:${type};charset=utf-8,` + encodeURIComponent((type === 'text/csv' ? '﻿' : '') + text);
    result.append(link, ' ');
  }
  function show(response) {
    const report = response.report;
    download('magnetics.csv', '导出 CSV', 'text/csv', response.csv);
    download('magnetics.md', '导出说明 (Markdown)', 'text/markdown', response.markdown);
    if (response.winding_sheet) download('winding_sheet.md', '导出绕制工艺单 (Markdown)', 'text/markdown', response.winding_sheet);
    for (const [name, svg] of Object.entries(response.sections || {})) download(name, `截面图 ${name}`, 'image/svg+xml', svg);
    const tail = report.window;
    paragraph(tail.reason || `${tail.line_hz ? tail.line_hz + ' Hz · ' : ''}${tail.reference} · ${tail.cycles} T · ${number(tail.start_s, 6)}–${number(tail.end_s, 6)} s`);
    for (const part of report.parts) {
      const heading = document.createElement('h4');
      heading.textContent = `${part.ref} · ${part.kind === 'L' ? '电感' : '变压器'}`;
      result.append(heading);
      if (part.reason) {
        paragraph(part.reason);
        continue;
      }
      const rec = part.recommended;
      if (rec) {
        paragraph(`推荐 ${rec.shape} ${rec.material}`).className = 'magnetics-recommended';
        result.append(windings(rec.windings));
        paragraph(rec.gap_mm == null ? '无气隙' : `中柱气隙 ${number(rec.gap_mm, 3)} mm，或三柱垫片各 ${number(rec.spacer_mm, 3)} mm`);
        paragraph(`峰值磁密 ${number(rec.b_peak_t * 1e3)} mT，温升 ${number(rec.temperature_rise_k, 3)} K`);
        if (rec.series_resistance_ohm != null) paragraph(`回填仿真：等效串联电阻 ${number(rec.series_resistance_ohm * 1e3)} mΩ`);
        if (rec.l_zero_bias_h != null) paragraph(`电感随电流下降：零偏置 ${number(rec.l_zero_bias_h * 1e6)} µH，稳态峰值下 ${number(rec.l_at_steady_h * 1e6)} µH，${number(rec.check_current_a)} A 下 ${number(rec.l_at_check_h * 1e6)} µH`);
        if (rec.leakage_h) paragraph('估算漏感：' + Object.entries(rec.leakage_h).map(([k, v]) => `${k} ${number(v * 1e6, 3)} µH`).join('，'));
        for (const warning of rec.warnings) paragraph(warning);
      } else {
        paragraph('内置磁芯里没有满足全部检查的方案');
        for (const warning of part.warnings || []) paragraph(warning);
      }
      table('各磁芯方案', ['磁芯', '结果', '匝数', '气隙 (mm)', '绕组', '峰值磁密 (mT)', '磁损 (W)', '铜损 (W)', '温升 (K)', '铜占比 (%)'],
        part.candidates.map(c => c.turns == null ? [c.shape, c.reason, '', '', '', '', '', '', '', ''] :
          [c.shape, c.ok ? '通过' : c.reason, c.turns, number(c.gap_mm, 3), windings(c.windings), number(c.b_peak_t * 1e3),
            number(c.core_w), number(c.copper_w), number(c.temperature_rise_k, 3), number(c.window_fill * 100, 3)]));
    }
    const details = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = '计算前提与数据来源';
    details.append(summary);
    const list = document.createElement('ol');
    for (const note of report.notes) list.append(Object.assign(document.createElement('li'), {textContent: note}));
    details.append(list);
    result.append(details);
  }
  form.oninput = () => { result.replaceChildren(); status.textContent = ''; };
  form.onsubmit = async event => {
    event.preventDefault();
    const options = {material: form.elements.material.value, temperature_c: Number(form.elements.temperature.value),
      dt_max: Number(form.elements.rise.value), saturation: form.elements.saturation.value,
      wire: form.elements.wire.value, arrangement: form.elements.arrangement.value,
      creepage_mm: Number(form.elements.creepage.value), core_family: form.elements.family.value,
      powder_material: form.elements.powder.value};
    if (options.saturation === 'limit') options.current_limit_a = Number(form.elements.limit.value);
    const span = 'last:' + form.elements.cycles.value;
    for (const field of form.elements) field.disabled = true;
    result.replaceChildren();
    status.textContent = '正在运行 ngspice…';
    try {
      show(await api('/api/magnetics-design', {layout, profile, window: span, options}));
      status.textContent = '';
    } catch (error) {
      status.textContent = error.message;
    } finally {
      for (const field of form.elements) field.disabled = false;
    }
  };
};
