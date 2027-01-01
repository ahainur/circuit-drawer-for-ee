/* Composition keeps references to source drawings and exports through the common renderer. */
(() => {
  const tr = (text) => window.cdI18n?.translate(text) || text;
  const esc = (value) =>
    String(value ?? '').replace(
      /[&<>"']/g,
      (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c],
    );
  const snapshot = () => window.CircuitAgentEditor.snapshot();
  const documentKey = () => JSON.stringify(snapshot());
  const button = (action, text) =>
    `<button type="button" data-action="${action}">${esc(tr(text))}</button>`;
  const dialog = document.createElement('dialog');
  dialog.id = 'figureOutput';
  document.body.append(dialog);
  let busy = false,
    composition = null,
    inspection = null,
    page = 'checks';
  let inspectKey = '';
  let paperDraft = null;
  let exportHandler = null;
  const element = (name) => dialog.querySelector(`[data-field="${name}"]`);
  const message = (text) => {
    dialog.querySelector('[role=status]').textContent = tr(text);
  };
  function shell(title, content) {
    dialog.innerHTML = `<header><h2>${esc(tr(title))}</h2>${button('close', '关闭')}</header>${content}<p role="status"></p>`;
    dialog.onclick = (event) => {
      const action = event.target.closest('[data-action]')?.dataset.action;
      if (action) handle(action, event.target.closest('[data-index]'));
    };
    window.cdI18n?.apply?.(dialog);
    if (!dialog.open) dialog.showModal();
  }
  dialog.addEventListener('cancel', (event) => {
    if (busy) event.preventDefault();
  });
  async function request(action, extra = {}) {
    const current = snapshot();
    const key = documentKey();
    let table = current.table;
    if (page === 'composition' && paperDraft && ['sources', 'preview', 'save-composition'].includes(action)) {
      if (key !== paperDraft.key) throw new Error(tr('图纸已改变，请重新生成论文图。'));
      table = paperDraft.table;
    }
    let advice;
    try { advice = JSON.parse(localStorage.getItem('circuitDrawer.beautify.advice')); } catch {}
    const result = await api('/api/figure-output', {
      advice,
      action,
      layout: table,
      table,
      profile: current.profile,
      ...extra,
    });
    if (documentKey() !== key) throw new Error(tr('等待操作时图纸已改变，请重试。'));
    return result;
  }
  async function run(action) {
    if (busy) return;
    busy = true;
    dialog.setAttribute('aria-busy', 'true');
    dialog.querySelectorAll('button').forEach((item) => (item.disabled = true));
    message('处理中…');
    try {
      await action();
      return true;
    } catch (error) {
      message(error.message);
      return false;
    } finally {
      busy = false;
      dialog.removeAttribute('aria-busy');
      dialog.querySelectorAll('button').forEach((item) => (item.disabled = false));
      updateExportButtons();
    }
  }
  function install(table, label) {
    window.CircuitFigure.install(table, tr(label));
  }
  function preferences() {
    try {
      return JSON.parse(localStorage.getItem('circuitDrawer.export:' + snapshot().file)) || {};
    } catch {
      return {};
    }
  }
  function openChecks(comp = null, options = {}) {
    if (busy) return;
    page = 'checks';
    composition = comp;
    exportHandler = options.onExport || null;
    inspection = null;
    inspectKey = '';
    const pref = preferences();
    const formats = options.formats || pref.formats || ['pdf', 'svg'];
    shell(
      '导出检查',
      `<div class="figure-export-checks"></div>
      <div class="figure-export-previews"><figure><figcaption>${tr('彩色')}</figcaption><img data-color alt="${tr('彩色预览')}"></figure>
        <figure><figcaption>${tr('黑白打印')}</figcaption><img data-mono alt="${tr('黑白打印预览')}"></figure></div>
      <fieldset><legend>${tr('导出设置')} ${editorHint("figureExport")}</legend><label>${tr('目标文件夹')} <input data-field="folder" value="${esc(pref.out_dir || 'figures')}"></label>
      <div>${['pdf', 'svg', 'svg-text', 'png', 'tex'].map((format) => `<label><input type="checkbox" data-format="${format}" ${formats.includes(format) ? 'checked' : ''}> ${format === 'svg-text' ? tr('SVG（可编辑文字）') : format.toUpperCase()}</label>`).join(' ')}</div>
      <label>PNG DPI <input data-field="dpi" aria-describedby="hint-figureExport" type="number" min="72" max="2400" step="1" value="${pref.png_dpi || 600}"></label>
      <label><input data-field="remember" type="checkbox" checked> ${tr('导出成功后记住')}</label></fieldset>
      <footer>${button('inspect', '重新检查')}${button('fix-export', '修正后导出')}${button('export', '导出')}${button('close', '取消')}</footer>`,
    );
    run(inspect);
  }
  function updateExportButtons() {
    const ready = !busy && inspection && inspectKey === documentKey();
    const exportButton = dialog.querySelector('[data-action=export]');
    if (exportButton) exportButton.disabled = !ready;
    const fixButton = dialog.querySelector('[data-action=fix-export]');
    if (fixButton) {
      fixButton.hidden = !inspection?.fixes.length;
      fixButton.disabled = !ready;
    }
  }
  async function inspect() {
    inspection = null;
    inspectKey = '';
    const result = await request('inspect', { composition });
    inspection = result;
    inspectKey = documentKey();
    const rows = [
      ...result.checks,
      {
        label: '字体嵌入',
        value: result.fonts.note,
        target: 'PDF 字体全部嵌入',
        status: result.fonts.status,
      },
    ];
    dialog.querySelector('.figure-export-checks').innerHTML =
      `<table><thead><tr>${['状态', '检查项', '这张图', '要求'].map((t) => `<th>${tr(t)}</th>`).join('')}</tr></thead><tbody>${rows
        .map(
          (row) =>
            `<tr data-status="${row.status}"><td>${row.status === 'pass' ? '✓' : row.status === 'warn' ? '!' : '?'}</td><th>${esc(tr(row.label === '缩放后最小字号' ? 'PDF 最小字号（正文 / 上下标）' : row.label))}</th><td>${esc(tr(row.value))}${row.glyph ? ' · ' + esc(row.glyph) : ''}</td><td>${esc(tr(row.target))}</td></tr>`,
        )
        .join('')}</tbody></table>`;
    dialog.querySelector('[data-color]').src = 'data:image/png;base64,' + result.png;
    dialog.querySelector('[data-mono]').src = 'data:image/png;base64,' + result.mono_png;
    dialog.querySelector('[data-action=export]').textContent = tr(
      rows.some((r) => r.status !== 'pass') ? '仍然导出' : '导出',
    );
    dialog.querySelector('[data-action=fix-export]').textContent =
      tr('修正后导出') + ` (${result.fixes.length})`;
    message('检查完成');
  }
  async function exportFiles(fix) {
    if (!inspection || inspectKey !== documentKey()) throw new Error(tr('图纸已改变，请重新检查'));
    const formats = [...dialog.querySelectorAll('[data-format]:checked')].map(
      (item) => item.dataset.format,
    );
    const out_dir = element('folder').value.trim(),
      png_dpi = Number(element('dpi').value);
    if (!formats.length || !out_dir) throw new Error(tr('请选择格式并填写目标文件夹'));
    if (fix) {
      for (const item of inspection.fixes) {
        const result = await request('fix', { fix: item });
        install(result.table, item.label);
      }
      await inspect();
    }
    const result = exportHandler
      ? await exportHandler({formats, out_dir, png_dpi, checked_current: true})
      : await request('export', { composition, formats, out_dir, png_dpi });
    if (element('remember').checked) {
      try {
        localStorage.setItem(
          'circuitDrawer.export:' + snapshot().file,
          JSON.stringify({ formats, out_dir: result?.out_dir || out_dir, png_dpi }),
        );
      } catch {
        /* Storage is optional. */
      }
    }
    if (exportHandler) dialog.close();
    else message(tr('导出完成') + '\n' + result.files.join('\n'));
  }
  function openComposition(comp = null, staged = null) {
    if (busy) return;
    paperDraft = staged;
    page = 'composition';
    inspection = null;
    const current = snapshot().table,
      saved = current.figure?.compositions || [];
    composition = JSON.parse(
      JSON.stringify(
        comp ||
          saved.at(-1) || {
            id: 'composition-' + (saved.length + 1),
            preset: 'main_plus_two',
            gap_mm: 2,
            align: 'width',
            caption_position: 'below',
            font_pt: 8,
            subfigures: [{ kind: current.kind === 'control' ? 'control' : 'circuit', caption: '' }],
          },
      ),
    );
    shell(
      '组合出图',
      `<div class="figure-compose-grid"><aside>
      ${current.kind !== 'control' ? button('plan-phase-power', '自动排布三相主电路') : ''}
      ${current.closed_loop ? `<label>${tr('闭环论文图')} <select data-field="loop-purpose"><option value="control">${tr('控制原理')}</option><option value="input-disturbance">${tr('输入电压扰动')}</option></select></label>
      <label>${tr('采样点画法')} <select data-field="signal-style"><option value="arrow">${tr('电流箭头和符号')}</option><option value="sensor">${tr('传感器圈和测量符号')}</option></select></label>
      ${button('plan-closed-loop', '按用途生成')}` : ''}
      ${current.kind === 'control' ? '' : button('plan-overview', '自动排总览图') + button('paper-draft', '生成论文初稿')}
      ${current.kind === 'control' ? '' : `<label>${tr('出图用途')} <select data-field="purpose">
        <option value="auto">${tr('自动')}</option><option value="principle">${tr('工作原理图')}</option>
        <option value="structure">${tr('系统结构框图')}</option>
        ${current.modules ? `<option value="layers">${tr('按接线展开或层叠')}</option>` : ''}</select></label>${button('auto-composition', '自动论文图')}`}
      <label>${tr('已有组合')} <select data-field="saved"><option value="">${tr('新建组合')}</option>${saved.map((c) => `<option value="${esc(c.id)}" ${c.id === composition.id ? 'selected' : ''}>${esc(c.id)}</option>`).join('')}</select></label>
      <label>${tr('名称')} <input data-field="id" value="${esc(composition.id)}" maxlength="80"></label>
      <label>${tr('版式')} <select data-field="preset" aria-describedby="hint-figureComposition"><option value="paper">${tr('按纸面宽度排列')}</option>${composition.preset === 'overview' ? `<option value="overview">${tr('整页总览图')}</option>` : ''}<option value="vertical">${tr('上下')}</option><option value="horizontal">${tr('左右')}</option><option value="main_plus_two">${tr('主图与两小图')}</option><option value="grid_two">${tr('两列网格')}</option><option value="grid_three">${tr('三列网格')}</option></select></label>
      <label>${tr('对齐')} <select data-field="align"><option value="width">${tr('同排等宽')}</option><option value="height">${tr('同排等高')}</option><option value="content">${tr('按内容收紧纸宽')}</option></select></label>
      <label>${tr('间距')} mm <input data-field="gap" type="number" min="0" max="30" step="0.5"></label>
      <label>${tr('图注位置')} <select data-field="caption"><option value="below">${tr('下方')}</option><option value="above">${tr('上方')}</option></select></label>
      <label>${tr('图注字号')} pt <input data-field="font" type="number" min="5" max="24" step="0.5"></label>
      <label>${tr('论文图配色')} <select data-field="surface">
        <option value="">${tr('沿用图纸')}</option>
        <option value="frosted-duo">${tr('蓝青分区')}</option>
        <option value="frosted-cream">${tr('奶黄、浅绿、浅蓝')}</option>
        <option value="frosted-coral">${tr('柔粉、奶黄、浅青')}</option>
        <option value="frosted">${tr('蓝色层次')}</option>
        <option value="frosted-teal">${tr('青色层次')}</option>
      </select></label>
      <div data-panels></div>${button('add', '添加子图')} ${editorHint("figureComposition")}</aside>
      <section class="figure-composition-paper"><img data-preview alt="${tr('组合图预览')}" hidden><p data-sources></p></section></div>
      <footer>${button('preview', '预览组合')}${button('save', '保存组合')}${button('compose-export', '导出检查')}${button('close', '返回图纸')}</footer>`,
    );
    element('surface').value = composition.surface || '';
    element('preset').value = composition.preset;
    element('align').value = composition.align || 'width';
    const updateAlignment = () => {
      const paper = ['paper', 'main_plus_two'].includes(element('preset').value);
      element('align').querySelector('[value="content"]').disabled = !paper;
      if (!paper && element('align').value === 'content') element('align').value = 'width';
    };
    element('preset').onchange = updateAlignment;
    updateAlignment();
    element('gap').value = composition.gap_mm ?? 2;
    element('caption').value = composition.caption_position || 'below';
    element('font').value = composition.font_pt ?? 8;
    element('saved').onchange = () => {
      const existing = saved.find((c) => c.id === element('saved').value);
      openComposition(
        existing || {
          id: 'composition-' + (saved.length + 1),
          preset: 'vertical',
          subfigures: [{ kind: current.kind === 'control' ? 'control' : 'circuit' }],
        },
      );
    };
    renderPanels();
    message('选择已有图纸、模态或波形作为子图来源');
  }
  const kinds = {
    circuit: '电路图',
    control: '控制图',
    detail: '局部放大',
    waveform: '波形',
    modes: '模态总览',
    branches: '分相支路',
    module_overview: '模块母线总览',
    module_layers: '模块层叠与公共接口',
    loop_paths: '采样与驱动',
    phase_system: '分相整机原理图',
    arm_overview: '六桥臂总览',
    arm_detail: '串联桥臂详图',
    chb_principle: '级联全桥原理图',
    chb_structure: '级联全桥接口图',
  };
  const derivedKinds = new Set(['branches', 'module_overview', 'module_layers', 'loop_paths', 'arm_overview', 'arm_detail', 'chb_principle', 'chb_structure', 'phase_system']);
  function renderPanels() {
    const hasController = Boolean(snapshot().table.closed_loop);
    const instances = snapshot().table.modules?.instances || [];
    const instancePicker = (panel) => {
      const options = instances.map(({ id, definition }) =>
        `<option value="${esc(id)}" ${panel.instance === id ? 'selected' : ''}>${esc(id)} · ${esc(definition)}</option>`);
      if (panel.instance && !instances.some(({id}) => id === panel.instance))
        options.push(`<option value="${esc(panel.instance)}" selected>${esc(panel.instance)} · ${tr('实例已移除')}</option>`);
      if (!options.length) return '';
      return `<label>${tr('模块实例')} <select data-panel-field="instance"><option value="">${tr('图纸或裁剪范围')}</option>${options.join('')}</select></label>`;
    };
    dialog.querySelector('[data-panels]').innerHTML = composition.subfigures
      .map(
        (panel, index) =>
          `<fieldset data-index="${index}" draggable="true"><legend>(${String.fromCharCode(97 + index)}) ${tr('子图')}</legend>
      <label>${tr('类型')} <select data-panel-field="kind">${Object.entries(kinds).filter(([k]) => !derivedKinds.has(k) || panel.kind === k)
        .map(
          ([k, v]) =>
            `<option value="${k}" ${k === panel.kind ? 'selected' : ''}>${tr(v)}</option>`,
        )
        .join('')}</select></label>
      ${panel.kind === 'detail' ? instancePicker(panel) : ''}
      ${panel.kind === 'module_layers' ? `<label><input type="checkbox" data-expand-front ${panel.expand_front ? 'checked' : ''}> ${tr('按接线展开器件')}</label>` : ''}
      ${panel.kind === 'phase_system' ? `<label><input type="checkbox" data-slanted-bus ${panel.slanted_bus ? 'checked' : ''}> ${tr('共用端口按 45° 斜接')}</label>` : ''}
      ${panel.kind === 'branches' ? `<p>${esc(panel.instances.join(', '))}</p>` : panel.kind === 'arm_detail' ? `<p>${tr('模块实例')} · ${esc(panel.instance)}</p>` : panel.instance || derivedKinds.has(panel.kind) ? '' : `<label>${tr('来源 JSON')} <input data-panel-field="source" value="${esc(panel.source)}" placeholder="${tr(panel.kind === 'control' && hasController ? '留空使用闭环关联的控制图' : '留空使用当前图纸')}"></label>`}
      <label>${tr('图注')} <input data-panel-field="caption" value="${esc(panel.caption)}"></label>
      ${panel.kind === 'circuit' ? `<label>${tr('子图正文字号（pt）')} <input type="number" min="5" max="24" step="any" data-panel-field="font_pt" value="${esc(panel.font_pt)}" placeholder="${tr('沿用图纸')}"></label>` : ''}
      ${panel.kind === 'detail' && !panel.instance ? `<label>${tr('范围 cm')} <input data-panel-field="crop_cm" value="${esc((panel.crop_cm || []).join(', '))}" placeholder="left, bottom, right, top"></label>` : ''}
      ${panel.kind === 'waveform' ? `<p>${esc(panel.waveform?.source || '')}</p><label>${tr('通道')} <input data-panel-field="channels" value="${esc((panel.channels || []).join(', '))}" placeholder="${tr('留空使用已选通道')}"></label><label>${tr('时间区间 s')} <input data-panel-field="window" value="${esc((panel.window || []).join(', '))}" placeholder="start, end"></label>${window.openWaveforms && !panel.source ? button('edit-waveform', '编辑波形与标注') : ''}` : ''}
      ${panel.kind === 'modes' ? `<label>${tr('模态名称')} <input data-panel-field="modes" value="${esc((panel.modes || []).join(', '))}" placeholder="${tr('留空使用全部模态')}"></label>` : ''}
      <div>${button('up', '上移')}${button('down', '下移')}${button('remove', '移除')}</div></fieldset>`,
      )
      .join('');
    for (const row of dialog.querySelectorAll('[data-index]')) {
      const refresh = () => {
        readComposition();
        renderPanels();
      };
      row.querySelector('[data-panel-field=kind]').onchange = refresh;
      const picker = row.querySelector('[data-panel-field=instance]');
      if (picker) picker.onchange = refresh;
      row.ondragstart = (event) => {
        if (event.target.closest('input,select')) {
          event.preventDefault();
          return;
        }
        event.dataTransfer.setData('text/plain', row.dataset.index);
      };
      row.ondragover = (event) => event.preventDefault();
      row.ondrop = (event) => {
        event.preventDefault();
        const from = Number(event.dataTransfer.getData('text/plain')),
          to = Number(row.dataset.index);
        if (!Number.isInteger(from) || from < 0 || from >= composition.subfigures.length) return;
        readComposition();
        composition.subfigures.splice(to, 0, composition.subfigures.splice(from, 1)[0]);
        renderPanels();
      };
    }
  }
  function readComposition() {
    if (element('surface').value) composition.surface = element('surface').value;
    else delete composition.surface;
    Object.assign(composition, {
      id: element('id').value,
      preset: element('preset').value,
      align: element('align').value,
      gap_mm: Number(element('gap').value),
      caption_position: element('caption').value,
      font_pt: Number(element('font').value),
    });
    if (composition.preset !== 'overview') delete composition.overview;
    for (const row of dialog.querySelectorAll('[data-index]')) {
      const old = composition.subfigures[Number(row.dataset.index)],
        panel = {};
      for (const input of row.querySelectorAll('[data-panel-field]')) {
        const key = input.dataset.panelField,
          value = input.value.trim();
        if (!value || (['instance', 'crop_cm'].includes(key) && panel.kind !== 'detail')) continue;
        if (key === 'font_pt') {
          if (panel.kind === 'circuit') panel.font_pt = Number(value);
          continue;
        }
        panel[key] = ['channels', 'modes'].includes(key)
          ? value
              .split(/[,，]/)
              .map((v) => v.trim())
              .filter(Boolean)
          : ['window', 'crop_cm'].includes(key)
            ? value.split(/[,，\s]+/).map(Number)
            : value;
      }
      if (panel.instance) {
        delete panel.source;
        delete panel.crop_cm;
        if ('paper_labels' in old) panel.paper_labels = old.paper_labels;
        if (old.fit_cm) panel.fit_cm = [...old.fit_cm];
        if (old.placement && old.kind === 'detail' && old.instance === panel.instance) panel.placement = old.placement;
      }
      if (old.kind === 'control' && panel.kind === 'control' && !panel.source && old.paper_labels)
        panel.paper_labels = true;
      // The same controller with its lines looked over (polish_control_figure).
      if (old.kind === 'control' && panel.kind === 'control' && old.source === panel.source && old.lines)
        panel.lines = old.lines;
      // Retain provenance only while referring to the same simulation source.
      if (old.source === panel.source && old.kind === panel.kind && old.circuit_signature)
        panel.circuit_signature = old.circuit_signature;
      if (old.source === panel.source && panel.kind === 'waveform' && old.waveform)
        panel.waveform = old.waveform;
      if (old.kind === panel.kind && derivedKinds.has(panel.kind)) {
        if (panel.kind === 'module_layers' && row.querySelector('[data-expand-front]').checked) {
          panel.expand_front = true;
          // Newly expanded views follow the stack. Leave saved legacy views unversioned.
          if (!old.expand_front) panel.layout_version = 2;
        }
        if (panel.kind === 'phase_system' && row.querySelector('[data-slanted-bus]').checked) panel.slanted_bus = true;
        for (const field of ['instance', 'instances', 'connection_signature']) {
          if (field in old) panel[field] = old[field];
        }
        // Hand placement belongs to the layout it was made on: keep it unless the reader switched layouts.
        if (old.placement && !!old.expand_front === !!panel.expand_front && !!old.slanted_bus === !!panel.slanted_bus)
          panel.placement = old.placement;
      }
      if (old.kind === panel.kind && old.layout_version &&
          (panel.kind !== 'detail' || panel.fit_cm) && (panel.kind !== 'module_layers' || panel.expand_front))
        panel.layout_version = old.layout_version;
      composition.subfigures[Number(row.dataset.index)] = panel;
    }
    return composition;
  }
  async function saveComposition() {
    const result = await request('save-composition', { composition: readComposition() });
    install(result.table, '保存组合');
    paperDraft = null;
    composition = JSON.parse(JSON.stringify(result.table.figure.compositions.find((c) => c.id === composition.id)));
    let tab = document.querySelector('[data-composition-tab]');
    if (!tab) {
      tab = document.createElement('button');
      tab.dataset.compositionTab = 'true';
      document.querySelector('.document-tabs').append(tab);
    }
    tab.textContent = tr('组合图');
    tab.onclick = () => openComposition();
    message('组合已保存');
  }
  async function previewComposition() {
    readComposition();
    const image = dialog.querySelector('[data-preview]');
    image.hidden = true;
    const source = await request('sources', { composition });
    dialog.querySelector('[data-sources]').textContent = source.sources
      .map((s) => `(${String.fromCharCode(97 + s.index)}) ${s.source} · ${tr(s.note)}`)
      .join('\n');
    const result = await request('preview', { composition });
    image.src = 'data:image/png;base64,' + result.png;
    image.hidden = false;
    message('预览已更新');
  }
  function handle(action, row) {
    if (busy) return;
    if (action === 'close') {
      dialog.close();
      return;
    }
    if (page === 'composition') {
      if (action === 'auto-composition') {
        const key = documentKey();
        let result;
        run(async () => { result = await request('auto-composition', {intent: element('purpose').value}); }).then((ok) => {
          if (ok) {
            if (key !== documentKey()) return;
            install(result.table, '自动论文图');
            openComposition(result.composition);
          }
        });
        return;
      }
      if (action === 'plan-overview') {
        const key = documentKey();
        let draft;
        run(async () => { draft = await request('plan-overview'); }).then((ok) => {
          if (!ok || key !== documentKey()) return;
          openComposition(draft.composition, {key, table: draft.table});
          run(async () => {
            await previewComposition();
            const left = draft.evidence.waveforms_left_out;
            if (left.length)
              message(tr('没有放进总览图的波形') + '\n' + left.map((item) => `${item.figure}：${item.why}`).join('\n'));
          });
        });
        return;
      }
      if (action === 'paper-draft') {
        run(async () => {
          const made = await request('paper-draft');
          message([
            tr('论文初稿已生成'), made.pdf || made.pdf_note, `${tr('Overleaf 压缩包')} ${made.zip}`,
            `${tr('红框留给作者填写')} ${made.author_to_complete.length}`,
            ...(made.left_out.length ? [tr('没有放进初稿的内容'), ...made.left_out.map((item) => `${item.what}：${item.why}`)] : []),
          ].join('\n'));
        });
        return;
      }
      if (action === 'plan-closed-loop' || action === 'plan-phase-power') {
        const purpose = action === 'plan-phase-power' ? 'power' : element('loop-purpose').value;
        const style = purpose === 'power' ? null : element('signal-style').value;
        const key = documentKey();
        let draft;
        run(async () => {
          draft = await request(action, style ? {purpose, signal_style: style} : {purpose});
        }).then((ok) => {
          if (ok) {
            if (key !== documentKey()) return;
            openComposition(draft.composition, draft.table ? {key, table: draft.table} : null);
            if (purpose !== 'power') {
              element('loop-purpose').value = purpose;
              if (element('signal-style')) element('signal-style').value = style;
            }
            run(async () => {
              await previewComposition();
              const phase = draft.evidence?.phase_layout;
              if (phase && phase.status !== 'arranged') message('当前连接或图面标注不适合自动排布，已沿用原图。');
              else if (draft.evidence?.printed_type?.status === 'warn') message('当前排布的最小字号低于目标，见导出检查。');
            });
          }
        });
        return;
      }
      readComposition();
      const index = Number(row?.dataset.index);
      if (action === 'edit-waveform') {
        const panel = composition.subfigures[index];
        run(async () => {
          const result = await request('waveform-view', {panel});
          dialog.close();
          window.openWaveforms({publication: true, config: result.config,
            onCompose: (config) => {
              panel.waveform = config;
              delete panel.window;
              delete panel.channels;
              openComposition(composition, paperDraft);
            }});
        });
        return;
      }
      if (['up', 'down', 'remove', 'add'].includes(action)) {
        if (action === 'add') composition.subfigures.push({ kind: 'detail' });
        else if (action === 'remove' && composition.subfigures.length > 1)
          composition.subfigures.splice(index, 1);
        else if (action === 'up' && index > 0)
          composition.subfigures.splice(index - 1, 0, composition.subfigures.splice(index, 1)[0]);
        else if (action === 'down' && index < composition.subfigures.length - 1)
          composition.subfigures.splice(index + 1, 0, composition.subfigures.splice(index, 1)[0]);
        renderPanels();
        return;
      }
      if (action === 'preview') run(previewComposition);
      if (action === 'save') run(saveComposition);
      if (action === 'compose-export')
        run(saveComposition).then((saved) => {
          if (saved) openChecks(composition);
        });
      return;
    }
    if (action === 'inspect') run(inspect);
    if (action === 'export' || action === 'fix-export')
      run(() => exportFiles(action === 'fix-export'));
  }
  window.addEventListener('circuit-drawer:layout-changed', updateExportButtons);
  function calibrate(onChange) {
    let density = 96 / 2.54;
    try {
      density = Number(localStorage.getItem('circuitDrawer.beautify.pixelsPerCm')) || density;
    } catch {
      /* Storage is optional. */
    }
    const calibration = document.createElement('dialog');
    calibration.className = 'figure-calibration';
    calibration.innerHTML = `<form><h3>${tr('屏幕尺寸校准')}</h3><p>${tr('用直尺测量下方横线，填写实际厘米数。')}</p>
      <div class="figure-calibration-line" style="width:${density * 10}px"></div>
      <label>${tr('实测长度')} <input type="number" min="1" max="50" step="0.1" value="10" required> cm</label>
      <button type="button">${tr('取消')}</button><button type="submit">${tr('应用校准')}</button></form>`;
    document.body.append(calibration);
    calibration.querySelector('button[type=button]').onclick = () => calibration.close();
    calibration.onclose = () => calibration.remove();
    calibration.querySelector('form').onsubmit = (event) => {
      event.preventDefault();
      density *= 10 / Number(calibration.querySelector('input').value);
      try {
        localStorage.setItem('circuitDrawer.beautify.pixelsPerCm', JSON.stringify(density));
      } catch {
        /* Calibration still applies for this session. */
      }
      calibration.close();
      onChange(density);
    };
    calibration.showModal();
  }
  function addWaveform(config) {
    if (!config || busy) return;
    const saved = snapshot().table.figure?.compositions || [];
    const existing = saved.findLast(item => item.subfigures.every(panel => panel.kind === 'waveform'));
    const next = JSON.parse(JSON.stringify(existing || {
      id: 'waveforms-' + (saved.length + 1), preset: 'grid_three', subfigures: []
    }));
    next.subfigures.push({kind: 'waveform', waveform: JSON.parse(JSON.stringify(config))});
    openComposition(next);
  }
  window.CircuitFigureOutput = { openChecks, openComposition, addWaveform, calibrate, busy: () => busy };
})();
