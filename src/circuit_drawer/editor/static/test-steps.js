document.getElementById('testSteps').onclick = () => {
  showDialog('样机测试步骤', `<form id="stepsInputs">
    <label class="export-row">指标表文件 <input name="spec" type="text" placeholder="例如 supercap_ups.spec.json" required></label>
    <label class="export-row">仿真判定报告（可选） <input name="specRun" type="text" placeholder="spec_run 文件夹或 report.json"></label>
    <label class="export-row">应力表报告（可选） <input name="stress" type="text" placeholder="out/stress 文件夹或 stress.json"></label>
    <label class="export-row">磁件设计报告（可选） <input name="magnetics" type="text" placeholder="out/magnetics 文件夹或 magnetics.json"></label>
    <button type="submit">生成步骤</button></form>
    <p class="hint">路径相对于当前电路图所在文件夹。填上报告后，每项指标会附仿真预期值，并多出一项实测峰值与器件额定值的核对。</p>
    <p id="stepsStatus" role="status"></p><div id="stepsResult"></div>`);
  const form = document.getElementById('stepsInputs');
  const status = document.getElementById('stepsStatus');
  const result = document.getElementById('stepsResult');
  function paragraph(text, host = result) {
    const p = document.createElement('p');
    p.textContent = text;
    host.append(p);
    return p;
  }
  function list(items, host, ordered = true) {
    const el = document.createElement(ordered ? 'ol' : 'ul');
    for (const item of items) el.append(Object.assign(document.createElement('li'), {textContent: item}));
    host.append(el);
    return el;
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
      for (const value of fields) row.insertCell().textContent = value;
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
    const plan = response.report;
    download('test_record.csv', '导出记录表 (CSV)', 'text/csv', response.csv);
    download('test_steps.md', '导出测试步骤 (Markdown)', 'text/markdown', response.markdown);
    if (!plan.confirmed) paragraph('指标表尚未确认（confirmed 为 false），确认后请重新生成。');
    table('仪器', ['仪器', '要求', '用于'],
      plan.instruments.map(i => [i.name, i.requirement, i.sessions.join('、')]));
    const safety = document.createElement('details');
    safety.open = true;
    safety.append(Object.assign(document.createElement('summary'), {textContent: '安全'}));
    list(plan.safety, safety);
    result.append(safety);
    for (const session of plan.sessions) {
      const heading = document.createElement('h4');
      heading.textContent = `${session.number}、${session.title}`;
      result.append(heading);
      for (const warning of session.warnings) paragraph(warning).className = 'magnetics-recommended';
      if (session.setup.length) { paragraph('接线与设置'); list(session.setup, result); }
      if (session.channels.length) {
        paragraph('测量通道');
        list(session.channels.map(c => c.where), result);
      }
      if (session.steps.length) { paragraph('操作步骤'); list(session.steps, result); }
      if (session.readings.length) {
        table('读数与判据', ['指标', '名称', '怎么读', '合格判据', '仿真预期'],
          session.readings.map(r => [r.id, r.label, r.how, r.rule,
            r.sim ? `${r.sim.value_text}（${r.sim.status_text}）` : '—']));
      }
    }
    if (plan.notes.length) {
      const notes = document.createElement('details');
      notes.append(Object.assign(document.createElement('summary'), {textContent: '说明'}));
      list(plan.notes, notes);
      result.append(notes);
    }
  }
  form.oninput = () => { result.replaceChildren(); status.textContent = ''; };
  form.onsubmit = async event => {
    event.preventDefault();
    const reports = ['specRun', 'stress', 'magnetics'].map(name => form.elements[name].value.trim()).filter(Boolean);
    for (const field of form.elements) field.disabled = true;
    result.replaceChildren();
    status.textContent = '正在生成…';
    try {
      show(await api('/api/test-steps', {layout, profile, spec: form.elements.spec.value, reports}));
      status.textContent = '';
    } catch (error) {
      status.textContent = error.message;
    } finally {
      for (const field of form.elements) field.disabled = false;
    }
  };
};
