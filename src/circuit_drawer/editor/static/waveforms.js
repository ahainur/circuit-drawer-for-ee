/* CSV samples are read-only; display and interval settings live in layout.waveform. */
(() => {
  "use strict";
  // The startup dialog reports a missing script and offers a reload.
  if (!window.editorHint || !window.createWaveformInsets) return;
  const panel = document.getElementById("wavePanel");
  const $ = id => document.getElementById(id);
  const units = {s:1, ms:1e-3, us:1e-6};
  const colors = ["#c8102e","#2457d6","#17845a","#8753a0","#b66b0a","#237c89"];
  let info = null, active = 0, revision = 0, gesture = null, box = null, tool = null, selNote = null;
  let selLabel=null, selectedPart="body", previewTarget="overview", viewZoom="fit", nudges=Promise.resolve();
  let updateComposition=null;
  const CM=40; // SVG user units per paper cm; the viewport scales uniformly.
  panel.innerHTML = `<div class="wave-toolbar"><strong>波形与模态</strong>
    <div class="wave-command-groups" role="toolbar" aria-label="波形与模态"><span class="wave-tool-group"><button id="waveImport">导入 CSV…</button><button aria-describedby="hint-waveInsert" id="waveInsert" aria-expanded="false" aria-controls="waveInsertMenu" disabled>插入 ▾</button>${editorHint("waveInsert")}</span>
    <span class="wave-tools" title="在波形上加文字、箭头、关键点圆圈和区间尺寸线；导出时一起出图">标注
    <button id="waveNote_text">文字</button><button id="waveNote_arrow">箭头</button><button id="waveNote_dot">关键点</button><button id="waveNote_dimension">区间尺寸线</button>
    <button id="waveNoteDelete" disabled>删除所选</button><button id="waveAI" disabled>AI 标注…</button></span><span class="wave-tool-group"><button id="waveSave">保存对应关系</button>
    <button id="waveUndo">撤销</button></span><span class="wave-tool-group"><button id="waveTruePreview">真实出图预览</button><button id="waveXY" disabled>XY / 状态平面…</button>
    <button id="waveExport" class="primary">导出波形与模态…</button><button id="waveCompose">加入组合图</button></span></div><button id="waveClose">收起</button></div>
    <div id="waveInsertMenu" class="wave-row" hidden><button data-wave-insert="legend" draggable="true">当前曲线图例</button><button data-wave-insert="topology">拓扑示意…</button><button data-wave-insert="icon">系统图标…</button><button data-wave-insert="image">图片与个人图标…</button></div>
    <div class="wave-paper-toolbar"><label>纸面尺寸 <select id="wavePaperTarget" aria-describedby="hint-wavePaper"><option value="overview">总览中的波形</option><option value="standalone">独立波形图</option></select></label>
    <label>查看比例 <select id="waveViewZoom" aria-describedby="hint-wavePaper"><option value="fit">适合画布</option><option value="1">100%</option><option value="1.5">150%</option><option value="2">200%</option></select></label>
    ${editorHint("wavePaper")}<span id="wavePaperSize"></span><span class="hint">屏幕上的公式字体仅作示意，以“真实出图预览”为准。</span></div>
    <div class="wave-body"><div class="wave-chart-wrap"><svg id="waveChart" tabindex="0" role="img" aria-label="电压、电流波形及时间分界线"></svg></div>
    <div class="wave-sidebar"><div id="waveProperties"></div><div class="wave-settings" id="waveSettings"></div></div></div><div id="waveNotice" role="status" aria-live="polite"></div>`;

  const artwork=window.createWaveformInsets({state:()=>({info,box,cfg:layout?.waveform}),cm:CM,
    stamp:()=>JSON.stringify([editorFilePath,profile,revision,layout]), request,change,draw,properties,note,svgPoint,dataAt,
    clearNotes:()=>{selNote=null;selLabel=null;if(tool) setTool(null);}});
  // Several remarks go in as one text node each: the interface translation looks sentences up node by node.
  function note(text, bad=false) {
    $("waveNotice").replaceChildren(...[].concat(text).flatMap((part,i)=>i?[" ",part]:[part]));
    $("waveNotice").className=bad?"bad":"ok";
  }
  function request(path, cfg, extra={}) {
    return api(path, {layout:{...layout,waveform:cfg},profile,preview_target:previewTarget,...extra});
  }
  function installed(result, remember=true) {
    if (remember) pushHistory();
    layout.waveform=clone(result.config); info=result;
    artwork.sync(result.paper.insets);
    if(selNote!==null && !layout.waveform.notes?.[selNote]) selNote=null;
    active=Math.min(active,layout.waveform.intervals.length-1);
    controls(); draw(); properties();
    const warnings=[];
    if (info.stale) warnings.push(info.source_note);
    if (info.binding_errors.length) warnings.push("有绑定的模态已删除、改名或重名，请重新选择。");
    const lines=warnings.length ? [...warnings] : [info.source_note || `${info.rows.toLocaleString()} 行原始数据。拖动分界线调整区间，框选曲线可放大。`];
    // Edges too dense for the chart's points (waveforms.py drawn): say so, with a window that shows them upright.
    // A remark about the picture, not a fault: it stands beside the line above and does not turn it red.
    const steep=(info.channels||[]).filter(c=>c.slanted);
    if(steep.length) lines.push(`${steep.map(c=>c.label||c.column).join("、")} 跳变太密，部分跳变画成斜线；时间范围缩到 ${
      +(Math.min(...steep.map(c=>c.slanted.window[1]-c.slanted.window[0]))*1e3).toPrecision(3)} ms 以内可看清动作时刻。`);
    note(lines, !!warnings.length);
  }
  async function change(cfg) {
    const id=++revision;
    try {
      const result=await request("/api/waveform-view",cfg);
      if (id===revision) installed(result);
    } catch (e) { if(id===revision) { note(e.message,true); controls(); draw(); } }
  }
  async function importCsv(args, isCurrent = () => true, id=++revision) {
    note("正在读取 CSV…");
    const result=await api("/api/waveform-import",{layout,profile,preview_target:previewTarget,...args});
    if (!isCurrent()) throw new Error("图纸已改变，请重新选择对应版本的波形。");
    if (id===revision) installed(result);
  }
  window.openWaveforms=async (options={}) => {
    if (!layout) return;
    const id=++revision;
    artwork.reset();
    panel.hidden=false;
    updateComposition=options.onCompose || null;
    $('waveCompose').textContent=updateComposition ? '更新组合子图' : '加入组合图';
    panel.classList.toggle('wave-publication', !!options.publication);
    if (options.publication) {
      previewTarget='standalone';
      $('wavePaperTarget').value=previewTarget;
    }
    try {
      if (options.source) await importCsv({source:options.source}, options.isCurrent, id);
      else if (options.config || layout.waveform?.source) {
        const result=await request("/api/waveform-view",options.config || layout.waveform);
        if (id===revision) installed(result,!!options.config);
      } else { info=null; controls(); draw(); note("先导入仿真或测量 CSV。第一行是列名，随后是数值数据。"); }
    } catch (e) { if (id===revision) { info=null; controls(); draw(); note(e.message,true); } }
  };
  $("waveforms").onclick=()=>window.openWaveforms();
  $("waveClose").onclick=()=>{panel.hidden=true;artwork.reset();};
  $('waveCompose').onclick=()=> {
    if(updateComposition) updateComposition(clone(layout.waveform));
    else window.CircuitFigureOutput?.addWaveform(layout.waveform);
  };
  $("waveUndo").onclick=()=>undo();
  $("wavePaperTarget").onchange=async()=> {
    previewTarget=$("wavePaperTarget").value;
    const id=++revision;
    if(info) {try {const r=await request("/api/waveform-view",layout.waveform);if(id===revision) installed(r,false);} catch(e) {if(id===revision) note(e.message,true);}}
  };
  $("waveViewZoom").onchange=()=>{viewZoom=$("waveViewZoom").value;draw();};
  $("waveAI").onclick=()=> {
    if(!info) return;
    showDialog("波形 AI 标注", `<div id="waveAIForm">
      <label class="wave-note-text">标注需求<textarea id="waveAIDescription" rows="3" placeholder="例如，在 i_L 峰值标 $I_{L,max}$，在上升段画箭头标 $V_{in}/L$。"></textarea></label>
      <p class="hint">会把所选通道的关键点摘要发给 AI 接口。生成后先预览，再决定是否采用。</p>
      <div class="wave-row"><button id="waveAIGenerate" class="primary">生成标注</button><button id="waveAICancel" disabled>取消生成</button><button id="waveAIApply" disabled>采用标注</button></div>
      <p id="waveAIState" role="status" aria-live="polite"></p>
      <div id="waveAIResult" hidden><svg id="waveAIChart" role="img" aria-label="AI 标注预览"></svg></div></div>`);
    const host=$("waveAIForm"), dialog=$("dlg"), state=$("waveAIState"), description=$("waveAIDescription");
    let jobId=null, serial=0, snapshot=null, proposal=null;
    const current=()=>JSON.stringify({waveform:layout?.waveform,modes:layout?.modes?.map(m=>m.name),profile,target:previewTarget});
    const present=ticket=>ticket===serial && host.isConnected && dialog.open;
    const cancelRequest=id=>api("/api/cancel",{id}).catch(()=>{});
    function busy(value) {
      description.disabled=$("waveAIGenerate").disabled=value;
      $("waveAICancel").disabled=!value;
    }
    function discard() {
      proposal=null;$("waveAIApply").disabled=true;$("waveAIResult").hidden=true;
    }
    function showError(error) {
      discard();state.className="bad";state.replaceChildren();
      for(const message of new Set(error.message.split("\n"))) {
        const line=document.createElement("span");
        line.textContent=message.replace(/^bad-json: /,"");state.append(line);
      }
    }
    function cancel() {
      serial++;
      if(jobId) cancelRequest(jobId);
      jobId=null;
    }
    dialog.addEventListener("close",cancel,{once:true});
    $("waveAICancel").onclick=()=> {cancel();discard();busy(false);state.textContent="已取消。";};
    description.oninput=()=> {discard();state.textContent="";};
    $("waveAIGenerate").onclick=async()=> {
      const text=description.value.trim();
      if(!text) {state.className="bad";state.textContent="请填写波形标注需求。";return;}
      const ticket=++serial;
      jobId=null;snapshot=current();discard();busy(true);
      state.className="hint";state.textContent="正在生成波形标注…";
      try {
        let job=await request("/api/waveform-ai",layout.waveform,{description:text});
        if(!present(ticket)) {await cancelRequest(job.id);return;}
        jobId=job.id;
        while(job.state==="running") {
          await new Promise(resolve=>setTimeout(resolve,350));
          if(!present(ticket)) return;
          job=await api("/api/job/"+jobId);
        }
        if(!present(ticket)) return;
        if(job.state==="cancelled") {state.textContent="已取消。";return;}
        if(job.state==="error") throw new Error(job.error);
        if(!job.result?.ok) throw new Error("未能生成有效标注，请调整描述后重试。\n"+(job.result?.rounds || []).flatMap(r=>r.errors || []).join("\n"));
        if(current()!==snapshot) throw new Error("波形设置或标注已改变，请重新生成 AI 标注。");
        if(!job.result.proposal.notes.length) {state.textContent="没有找到符合要求的标注，请调整描述。";return;}
        const result=await request("/api/waveform-ai-preview",layout.waveform,{id:jobId});
        if(!present(ticket)) return;
        if(current()!==snapshot) throw new Error("波形设置或标注已改变，请重新生成 AI 标注。");
        proposal=result;$("waveAIResult").hidden=false;
        draw(result.config,$("waveAIChart"));
        $("waveAIApply").disabled=false;
        state.textContent="请核对预览，点击“采用标注”后追加，可撤销。";
      } catch(e) {
        if(present(ticket)) showError(e);
      } finally {if(present(ticket)) busy(false);}
    };
    $("waveAIApply").onclick=async()=> {
      if(!proposal || $("waveAIApply").disabled) return;
      const ticket=serial;
      $("waveAIApply").disabled=true;busy(true);
      try {
        if(current()!==snapshot) throw new Error("波形设置或标注已改变，请重新生成 AI 标注。");
        const result=await request("/api/waveform-ai-preview",layout.waveform,{id:jobId});
        if(!present(ticket)) return;
        if(current()!==snapshot) throw new Error("波形设置或标注已改变，请重新生成 AI 标注。");
        proposal=null;++revision;setTool(null);installed(result);dialog.close();
      } catch(e) {
        if(present(ticket)) showError(e);
      } finally {if(present(ticket)) busy(false);}
    };
  };
  $("waveTruePreview").onclick=async()=> {
    const button=$("waveTruePreview");button.disabled=true;note("正在按导出设置编译波形…");
    const snapshot=JSON.stringify(layout.waveform), target=previewTarget, savedProfile=profile;
    try {
      const r=await request("/api/waveform-preview",layout.waveform);
      if(snapshot!==JSON.stringify(layout.waveform) || target!==previewTarget || savedProfile!==profile) {
        note("编译期间设置已改变，请重新预览。",true);return;
      }
      showDialog("波形真实出图预览",`<p>${target==='overview'?'总览中的波形':'独立波形图'} · ${r.profile==='ieee-single'?'单栏':'双栏'}。与导出共用出图器，查看数学字体和标注间距。</p>${r.source_note ? '<p>'+esc(r.source_note)+'</p>' : ''}<img style="display:block;width:100%;height:auto" alt="波形真实出图预览" src="data:image/svg+xml;base64,${r.svg}">`);
      note(r.source_note || "真实出图预览完成。", !!r.stale);
    } catch(e) {note(e.message,true);} finally {button.disabled=false;}
  };
  window.addEventListener("circuit-drawer:simulation-complete",ev=> {
    // Leave post-run rating results visible; the imported waveform waits behind.
    if(!ev.detail.rating_checks?.length) document.getElementById("dlg").close();
    window.openWaveforms({source:ev.detail.csv});
  });
  window.addEventListener("circuit-drawer:layout-changed",async()=> {
    const id=++revision;
    if(panel.hidden) return;
    artwork.reset();
    gesture=null;selNote=null;selLabel=null;
    // Clear the previous drawing's click targets while the restored view loads.
    info=null; controls(); properties(); draw();
    if(!layout.waveform?.source) return;
    note("正在读取 CSV…");
    try {
      const result=await request("/api/waveform-view",layout.waveform);
      if(id===revision) installed(result,false);
    } catch(e) {if(id===revision) {info=null;controls();draw();note(e.message,true);}}
  });

  $("waveImport").onclick=()=> {
    showDialog("导入波形 CSV", `<div class="help-row"><span>选择 CSV 文件，或填写本机路径。</span>${helpTip("CSV 格式", [
        "第一行为列名，用逗号、分号或制表符分隔。",
        "UTF-8 编码，最多 64 MiB、100 万行。",
        "Simulink / PLECS 导出包里的波形脚本可生成这种 CSV。",
        "导入时在电路旁存一份数据副本，同名同内容不重复保存。"])}</div>
      <p><input id="waveCsvFile" type="file" accept=".csv,.tsv,.txt,.json" multiple></p>
      ${layout.closed_loop ? '<label><input type="checkbox" id="waveExternal"> 实测或其他工具的外部数据</label><p class="hint">本机仿真结果：同时选择 CSV 和同名的 .source.json。</p>' : ''}
      <div class="export-row"><input id="waveCsvPath" type="text" placeholder="CSV 路径（相对电路 JSON 所在目录）" value="${esc(layout.waveform?.source || '')}"></div>
      <div class="export-row"><label>时间列 <input id="waveTimeColumn" aria-describedby="hint-waveInput" placeholder="留空使用第一列"></label>
      <label>CSV 时间单位 <select id="waveTimeUnit" aria-describedby="hint-waveInput"><option>s</option><option>ms</option><option>us</option></select></label>${editorHint("waveInput")}</div>
      <button id="waveCsvLoad" class="primary">载入 CSV</button><p id="waveImportState" role="status"></p>`);
    $("waveCsvLoad").onclick=async()=> {
      const button=$("waveCsvLoad"), state=$("waveImportState"); button.disabled=true;
      try {
        const files=Array.from($("waveCsvFile").files);
        const file=files.find(f=>!/\.source\.json$/i.test(f.name));
        const record=file && files.find(f=>f.name===file.name+'.source.json');
        if(files.length !== Number(!!file)+Number(!!record)) throw new Error("请选择一个 CSV，可同时选择它的 .source.json。");
        if(file && file.size>64*1024*1024) throw new Error("CSV 最大支持 64 MiB");
        const args={time_column:$("waveTimeColumn").value.trim() || undefined,time_unit:$("waveTimeUnit").value,
          external:$("waveExternal")?.checked === true};
        if(file) Object.assign(args,{text:await file.text(),filename:file.name});
        else args.source=$("waveCsvPath").value.trim();
        if(record) args.run_source=JSON.parse(await record.text());
        state.textContent="正在读取…";
        await importCsv(args); $("dlg").close();
      } catch(e) {state.textContent=e.message;state.className="bad";}
      finally {button.disabled=false;}
    };
  };

  function controls() {
    const cfg=layout.waveform;
    const lineNames={solid:'实线',dashed:'虚线',dashdot:'点划线',dotted:'点线'};
    $("waveInsert").disabled=$("waveSave").disabled=$("waveExport").disabled=$("waveTruePreview").disabled=$("waveAI").disabled=$("waveXY").disabled=$('waveCompose').disabled=!info;
    if(!info) {$("waveSettings").textContent="导入 CSV 后，可选通道、时间范围和对应模态。";return;}
    const factor=units[cfg.display_unit];
    const number=t=>Number((t/factor).toPrecision(12));
    const names=(layout.modes || []).map(m=>m.name);
    $("waveSettings").innerHTML=`<div class="hint" id="waveFileSummary">${esc(cfg.source)}</div>
      <fieldset class="wave-group"><legend><span>时间范围</span> ${editorHint("waveTime")}</legend><div class="wave-row"><label>显示单位 <select id="waveUnit" aria-describedby="hint-waveTime">${Object.keys(units).map(u=>`<option ${u===cfg.display_unit?'selected':''}>${u}</option>`).join('')}</select></label>
      <button id="waveZoomIn" title="缩小时间范围">放大</button><button id="waveZoomOut">缩小</button><button id="waveFull">全范围</button></div>
      <label><input id="waveRelative" aria-describedby="hint-waveTime" type="checkbox" ${cfg.relative_time?'checked':''}> 横轴以 t₀ 为零点</label>
      <div class="hint">下面的范围和分界输入使用 CSV 的绝对时间。</div>
      <div class="wave-row"><label>起点 <input id="waveStart" aria-describedby="hint-waveTime" type="number" step="any" value="${number(cfg.window[0])}"></label>
      <label>终点 <input id="waveEnd" aria-describedby="hint-waveTime" type="number" step="any" value="${number(cfg.window[1])}"></label><button id="waveRange">应用范围</button></div></fieldset>
      <fieldset class="wave-group"><legend><span>区间与模态</span> ${editorHint("waveBindings")}</legend>
      <div class="wave-row"><select id="wavePwm" aria-describedby="hint-wavePeriod" aria-label="周期参考通道">${info.columns.filter(c=>c!==cfg.time_column).map(c=>`<option ${c===(cfg.period_column || info.columns.find(n=>/pwm|gate|drive/i.test(n)))?'selected':''}>${esc(c)}</option>`).join('')}</select>
      <button id="wavePeriod" aria-describedby="hint-wavePeriod">末尾一个 PWM 周期</button>${editorHint("wavePeriod")}</div>
      <p class="hint">按 PWM 建议分界后，逐个区间选择对应模态。</p>
      <div id="waveIntervals">${cfg.intervals.map((name,i)=>`<div class="wave-binding">
        <button data-interval="${i}" class="${i===active?'active':''}" title="显示这个区间的电路模态">t${i}→t${i+1}</button>
        <select aria-describedby="hint-waveBindings" data-binding="${i}" aria-label="区间 ${i+1} 对应模态"><option value="">请选择模态</option>
        ${name && !names.includes(name)?`<option selected value="${esc(name)}">已失效：${esc(name)}</option>`:''}
        ${names.map(n=>`<option ${name===n?'selected':''} value="${esc(n)}">${esc(n)}</option>`).join('')}</select></div>`).join('')}</div>
      <div class="wave-row"><button id="waveSplit" aria-describedby="hint-waveBindings">拆分所选区间</button></div>
      <details><summary aria-describedby="hint-waveBindings">精确设置分界时间（${cfg.display_unit}）</summary>
      ${cfg.boundaries.map((t,i)=>`<div class="wave-row"><label>t${i} <input type="number" step="any" data-mark="${i}" value="${number(t)}" aria-label="t${i}"></label>
      ${i>0 && i<cfg.boundaries.length-1?`<button data-remove="${i}" title="合并相邻区间，并清除其模态选择">删除分界</button>`:''}</div>`).join('')}</details></fieldset>
      <div class="wave-disclosure"><details><summary aria-describedby="hint-waveChannels">通道、标签和单位</summary><div id="waveChannels">
      ${info.columns.filter(c=>c!==cfg.time_column).map((column,i)=> {
        const c=cfg.channels.find(c=>c.column===column) || {
          ...(info.column_defaults?.[column] || {label:column,unit:''}),color:colors[i%colors.length]};
        return `<div class="wave-channel" data-column="${esc(column)}"><input type="checkbox" ${cfg.channels.some(c=>c.column===column)?'checked':''} aria-label="显示 ${esc(column)}">
        <input type="text" data-field="label" value="${esc(c.label)}" aria-label="${esc(column)} 标签">
        <input type="text" data-field="unit" value="${esc(c.unit)}" aria-label="${esc(column)} 单位">
        <input type="color" value="${esc(c.color)}" aria-label="${esc(column)} 颜色"><small>${esc(column)}</small>
        <label>线型 <button type="button" data-field="line" aria-label="${esc(column)} 线型" value="${c.line || 'solid'}">${lineNames[c.line || 'solid']}</button></label>
        <label style="grid-column:2/-1">纵轴分组 <select data-field="axis_group" aria-label="${esc(column)} 纵轴分组"><option value="">独立纵轴</option>
        ${[...new Set([...Array.from({length:6},(_,k)=>'axis'+(k+1)),...cfg.channels.map(c=>c.axis_group).filter(Boolean)])].map(group=>`<option value="${esc(group)}" ${group===c.axis_group?'selected':''}>${esc(/^axis[1-6]$/.test(group)?'同轴组 '+group.slice(4):group)}</option>`).join('')}</select></label></div>`;
      }).join('')}</div><p class="hint">单位相同的通道选择相同组号，即可共用纵轴叠加显示。</p><button id="waveApplyChannels">应用通道设置</button></details>${editorHint("waveChannels")}</div>`;
    for (const button of $("waveChannels").querySelectorAll('[data-field=line]')) button.onclick=()=>{
      const keys=Object.keys(lineNames);
      button.value=keys[(keys.indexOf(button.value)+1)%keys.length];
      button.textContent=cdI18n.translate(lineNames[button.value]);
    };
    $("waveUnit").onchange=()=>change({...clone(cfg),display_unit:$("waveUnit").value});
    $("waveRelative").onchange=()=>change({...clone(cfg),relative_time:$("waveRelative").checked});
    $("waveRange").onclick=()=>range(Number($("waveStart").value)*factor,Number($("waveEnd").value)*factor);
    $("waveFull").onclick=()=>range(...info.extent);
    $("waveZoomIn").onclick=()=>zoom(.5); $("waveZoomOut").onclick=()=>zoom(2);
    $("wavePeriod").onclick=async()=> {
      const column=$("wavePwm").value;
      try {
        const r=await request("/api/waveform-period",cfg,{column});
        await change({...clone(cfg),window:[r.boundaries[0],r.boundaries.at(-1)],boundaries:r.boundaries,
          intervals:cfg.intervals.length===2?[...cfg.intervals]:[null,null],display_unit:"us",period_column:column});
      } catch(e) {note(e.message,true);}
    };
    panel.querySelectorAll("[data-binding]").forEach(select=>select.onchange=async()=> {
      const candidate=clone(cfg); active=Number(select.dataset.binding);
      candidate.intervals[active]=select.value || null;
      await change(candidate); selectInterval(active);
    });
    panel.querySelectorAll("[data-interval]").forEach(button=>button.onclick=()=>selectInterval(Number(button.dataset.interval)));
    panel.querySelectorAll("[data-mark]").forEach(input=>input.onchange=()=> {
      const candidate=clone(cfg), i=Number(input.dataset.mark), value=Number(input.value)*factor;
      candidate.boundaries[i]=value; delete candidate.period_column;
      if(i===0) candidate.window[0]=value;
      if(i===candidate.boundaries.length-1) candidate.window[1]=value;
      change(candidate);
    });
    panel.querySelectorAll("[data-remove]").forEach(button=>button.onclick=()=> {
      const candidate=clone(cfg), i=Number(button.dataset.remove);
      candidate.boundaries.splice(i,1);candidate.intervals.splice(i-1,2,null);delete candidate.period_column;
      change(candidate);
    });
    $("waveSplit").onclick=()=> {
      const candidate=clone(cfg);
      candidate.boundaries.splice(active+1,0,(cfg.boundaries[active]+cfg.boundaries[active+1])/2);
      candidate.intervals.splice(active,1,null,null); delete candidate.period_column;
      change(candidate);
    };
    $("waveApplyChannels").onclick=()=> {
      const channels=[...$("waveChannels").children].filter(row=>row.querySelector('[type=checkbox]').checked).map(row=>({
        column:row.dataset.column,label:row.querySelector('[data-field=label]').value,
        unit:row.querySelector('[data-field=unit]').value,color:row.querySelector('[type=color]').value,
        ...(row.querySelector('[data-field=line]').value!=='solid'?{line:row.querySelector('[data-field=line]').value}:{}),
        ...(row.querySelector('[data-field=axis_group]').value?{axis_group:row.querySelector('[data-field=axis_group]').value}:{})}));
      // Notes on a hidden channel stay in the table and come back with it.
      change({...clone(cfg),channels});
    };
  }
  function properties() {
    const host=$("waveProperties"), cfg=layout?.waveform, n=cfg?.notes?.[selNote], p=info?.paper;
    if(p && !n && !selLabel) {artwork.properties(host);return;}
    if(!p || (!n && !selLabel)) {host.innerHTML='<strong>标注属性</strong><p class="hint">点击文字、箭头、圆圈或 t / Mode 标签进行微调。</p>';return;}
    const offset=n?(n.offset || noteOffset(n)):(cfg.label_offsets?.[selLabel] || [0,0]);
    const field=(id,title,value,lo,hi)=>`<label>${title}<input id="${id}" aria-describedby="hint-waveOffsets" type="number" step="any" min="${lo}" max="${hi}" value="${value}"></label>`;
    host.innerHTML=`<div class="help-row"><strong>${n?{text:'文字',arrow:'箭头',dot:'关键点',dimension:'区间尺寸线'}[n.kind]:esc(selLabel)}属性</strong>${editorHint("waveOffsets")}</div>
      ${n?`<label class="wave-note-text">文字（中英文或 $数学$）<textarea id="wavePropText" rows="2" maxlength="120">${esc(n.text || '')}</textarea></label>
      <div class="wave-prop-grid"><label>颜色<input id="wavePropColor" type="color" value="${ink_css(n.color)}"></label>
      ${field('wavePropFont','字号 / pt',n.font_pt || p.font_pt,...p.note_limits.font_pt)}
      ${n.kind!=='text'?field('wavePropLine','线宽 / pt',n.line_pt || p.line_pt*(['arrow','dimension'].includes(n.kind)?p.arrow_weight:1),...p.note_limits.line_pt):''}
      ${n.kind==='dot'?field('wavePropRadius','圆圈半径 / cm',n.radius_cm || p.radius_cm,...p.note_limits.radius_cm):''}</div>`:''}
      <div class="wave-prop-grid">${field('wavePropDx','文字右移 / cm',offset[0],-p.max_offset_cm,p.max_offset_cm)}
      ${field('wavePropDy','文字上移 / cm',offset[1],-p.max_offset_cm,p.max_offset_cm)}</div>
      <div class="wave-row"><button id="wavePropApply" class="primary">应用属性</button><button id="wavePropReset">恢复默认样式</button></div>
      <p class="hint">方向键每次移动 ${p.nudge_cm} cm；Shift 加速 10 倍。${n&&selectedPart==='body'?'当前移动整个标注':'当前只移动文字'}。Ctrl+Z 撤销。</p>`;
    $("wavePropApply").onclick=async()=> {
      const candidate=clone(layout.waveform), dx=Number($("wavePropDx").value), dy=Number($("wavePropDy").value);
      if(![...host.querySelectorAll('input[type=number]')].every(e=>e.value!=='' && e.reportValidity())) return;
      if(n) {
        const item=candidate.notes[selNote]; item.text=$("wavePropText").value.trim();item.color=$("wavePropColor").value;
        item.font_pt=Number($("wavePropFont").value); item.offset=[dx,dy];
        if($("wavePropLine")) item.line_pt=Number($("wavePropLine").value);
        if($("wavePropRadius")) item.radius_cm=Number($("wavePropRadius").value);
      } else candidate.label_offsets={...(candidate.label_offsets || {}),[selLabel]:[dx,dy]};
      await change(candidate);$("waveChart").focus({preventScroll:true});
    };
    $("wavePropReset").onclick=()=> {
      const candidate=clone(layout.waveform);
      if(n) for(const k of ['color','font_pt','line_pt','radius_cm','offset']) delete candidate.notes[selNote][k];
      else if(candidate.label_offsets) delete candidate.label_offsets[selLabel];
      change(candidate);
    };
  }
  async function nudge(key, fast) {
    if(!info || (selNote===null && !selLabel)) return;
    const step=info.paper.nudge_cm*(fast?10:1), dx=key==='ArrowLeft'?-step:key==='ArrowRight'?step:0,
      dy=key==='ArrowDown'?-step:key==='ArrowUp'?step:0, candidate=clone(layout.waveform);
    const add=([x,y])=>[Number((x+dx).toFixed(3)),Number((y+dy).toFixed(3))];
    if(selLabel) candidate.label_offsets={...(candidate.label_offsets || {}),[selLabel]:add(candidate.label_offsets?.[selLabel] || [0,0])};
    else {
      const n=candidate.notes[selNote]; if(!n) return;
      if(selectedPart==='label') n.offset=add(n.offset || noteOffset(n));
      else {
        const row=box.rows[n.channel];if(!row) return;
        const dt=dx/info.paper.width_cm*(box.end-box.start), dv=dy/info.paper.row_cm*(row.hi-row.lo);
        const keys=['at','from','to'].filter(k=>n[k]);
        if(keys.some(k=>n[k][0]+dt<box.start || n[k][0]+dt>box.end)) {note('已到时间范围边缘。');return;}
        for(const k of keys) n[k]=[Number((n[k][0]+dt).toPrecision(15)),Number((n[k][1]+dv).toPrecision(15))];
      }
    }
    await change(candidate);
  }
  function range(start,end) {
    if(!Number.isFinite(start)||!Number.isFinite(end)||!(start<end)||start<info.extent[0]||end>info.extent[1]) {
      note("时间范围必须位于 CSV 内，且起点小于终点。",true);return;
    }
    const cfg=layout.waveform, candidate=clone(cfg);
    candidate.window=[start,end]; candidate.boundaries=[start,...cfg.boundaries.filter(t=>t>start && t<end),end];
    candidate.intervals=candidate.boundaries.slice(1).map((t,i)=> {
      const middle=(t+candidate.boundaries[i])/2;
      const old=cfg.boundaries.findIndex((a,j)=>a<=middle && middle<cfg.boundaries[j+1]);
      return cfg.intervals[old] || null;
    });
    delete candidate.period_column;change(candidate);
  }
  function zoom(factor) {
    const [a,b]=layout.waveform.window, mid=(a+b)/2, half=(b-a)*factor/2;
    range(Math.max(info.extent[0],mid-half),Math.min(info.extent[1],mid+half));
  }
  function selectInterval(index) {
    active=index;controls();draw();
    const name=layout.waveform.intervals[index];
    modeIdx=(layout.modes || []).findIndex(m=>m.name===name);
    selected=null; modePick=false;
    $("modePick").classList.remove("on"); $("modePickHint").style.display="none";
    loadMode();
    if(!name) note(`请为 t${index}→t${index+1} 选择对应模态。`);
  }
  // Paper cm <-> chart px. Offsets in the JSON are printed cm (y up), so a
  // dragged label lands at the same place in the exported figure.
  function scales() {
    const p=info.paper;
    return {sx:(box.right-box.left)/p.width_cm, sy:box.rowHeight/p.row_cm};
  }
  function toPx([dx,dy]) { const {sx,sy}=scales(); return [dx*sx,-dy*sy]; }
  function toCm(dx,dy) {
    const {sx,sy}=scales(), lim=info.paper.max_offset_cm, r=v=>Math.round(Math.max(-lim,Math.min(lim,v))*1000)/1000;
    return [r(dx/sx),r(-dy/sy)];
  }
  // Rough display of the TeX in a note: $, \mathrm{} and braces dropped; symbols as on the canvas.
  const plain=s=>texSymbols((s||"").replace(/\$/g,"").replace(/\\(mathrm|mathit|text)\{([^}]*)\}/g,"$2")).replace(/[{}\\]/g,"");
  // Same rule as note_anchor() in waveforms.py: the label sits behind the arrow's tail.
  function tailAnchor(dx,dy) { return Math.abs(dx)>=Math.abs(dy)?(dx>0?"east":"west"):(dy>0?"north":"south"); }
  function textAt(parent,x,y,anchor,text,attrs={}) {
    const h={east:"end",west:"start",north:"middle",south:"middle",center:"middle","south west":"start"}[anchor];
    const v={north:"hanging",south:"auto","south west":"auto"}[anchor] || "central";
    const pad=info.paper.pt_cm*CM; // TeX node inner sep = 1 pt
    if(anchor.includes("east")) x-=pad; if(anchor.includes("west")) x+=pad;
    if(anchor.includes("north")) y+=pad; if(anchor.includes("south")) y-=pad;
    const t=el("text",{x,y,"text-anchor":h,"dominant-baseline":v,"font-size":info.paper.font_pt*info.paper.pt_cm*CM,...attrs},parent);
    t.textContent=plain(text); return t;
  }
  function draw(candidate=layout?.waveform, svg=$("waveChart")) {
    svg.replaceChildren();
    $("waveNoteDelete").disabled=selNote===null && !artwork.current();
    if(!info || !candidate) {
      if(!candidate?.source) {
        svg.setAttribute("viewBox","0 0 800 200");
        el("text",{x:30,y:80,fill:"#6b6b70"},svg).textContent="导入 CSV，查看波形并标注模态区间";
      }
      return;
    }
    const p=info.paper, width=p.total_width_cm*CM, height=p.total_height_cm*CM;
    const left=p.left_cm*CM, right=left+p.width_cm*CM, top=p.top_cm*CM;
    const rowHeight=p.row_cm*CM, font=p.font_pt*p.pt_cm*CM;
    svg.setAttribute("viewBox",`0 0 ${width} ${height}`);
    $("wavePaperSize").textContent=`${p.profile==='ieee-single'?'单栏':'双栏'} · ${p.total_width_cm.toFixed(2)} × ${p.total_height_cm.toFixed(2)} cm`;
    const [start,end]=candidate.window, factor=units[candidate.display_unit];
    const x=t=>left+(t-start)/(end-start)*(right-left), rows={};
    box={left,right,top,bottom:height-p.bottom_cm*CM,start,end,width,height,rowHeight,rows};
    el("rect",{x:0,y:0,width,height,fill:"white","pointer-events":"none"},svg);
    const ticks=(a,b,n)=>{
      const raw=(b-a)/Math.max(1,n-1), mag=10**Math.floor(Math.log10(raw));
      const steps=[.1,.2,.5,1,2,5,10].map(m=>m*mag); let k=steps.findIndex(s=>s>=raw*(1-1e-9));
      for(;;) { const s=steps[k], out=[];
        for(let j=Math.ceil(a/s-1e-6);j<=Math.floor(b/s+1e-6);j++) out.push(Number((j*s).toPrecision(12)));
        if(out.length>=2 || k===0) return out; k--; }
    };
    const origin=candidate.relative_time?start:0, times=ticks((start-origin)/factor,(end-origin)/factor,5);
    p.rows.forEach((row,i)=> {
      const channels=row.columns.map(column=>info.channels.find(c=>c.column===column)), channel=channels[0];
      const y0=top+row.offset_cm*CM, [lo,hi]=channel.axis.range;
      const y=v=>y0+rowHeight-(v-lo)/(hi-lo)*rowHeight;
      const axisRow={y0,lo,hi,y};channels.forEach(c=>rows[c.column]=axisRow);
      if(p.plot_style?.font || p.closed) el('rect',{x:left,y:y0,width:right-left,height:rowHeight,fill:p.background,'pointer-events':'none','data-plot-tint':i},svg);
      row.legend.forEach(key=> {
        const lx=left+key.at[0]*CM, ly=y0+rowHeight-key.at[1]*CM;
        el('line',{x1:lx,y1:ly,x2:lx+p.legend_line_cm*CM,y2:ly,stroke:key.color,'stroke-width':p.line_pt*p.pt_cm*CM,...artwork.dash(key.line,p)},svg);
        textAt(svg,lx+(p.legend_line_cm+p.legend_gap_cm)*CM,ly,'west',key.text,{'data-legend':true,'pointer-events':'none'});
      });
      if((candidate.slice_style || 'shade')==='shade') candidate.intervals.forEach((name,j)=> {
        if(j%2===0 && (!p.plot_style?.font || name!==null)) el("rect",{x:x(candidate.boundaries[j]),y:y0,width:x(candidate.boundaries[j+1])-x(candidate.boundaries[j]),height:rowHeight,
          fill:p.plot_style?.font?"black":"#ededed","fill-opacity":p.plot_style?.font ? 0.07 : 1,"pointer-events":"none"},svg);
      });
      artwork.drawGrid(svg,p,left,y0,right-left,rowHeight,times.map(t=>x(t*factor+origin)),channel.axis.ticks.map(y));
      channel.axis.ticks.forEach((value,k)=> {
        textAt(svg,left-.1*CM,y(value),'east',channel.axis.labels[k],{"pointer-events":"none"});
      });
      // A long title is two lines (paper.rows[].title_lines); all titles share paper.title_x_cm.
      const lines=row.title_lines||[row.title], labelX=left+p.title_x_cm*CM, labelY=y0+rowHeight/2;
      const title=el("text",{x:labelX,y:labelY,transform:`rotate(-90 ${labelX} ${labelY})`,"text-anchor":"middle","dominant-baseline":"central","font-size":font,'data-axis':i},svg);
      if(lines.length===1) title.textContent=plain(lines[0]);
      else lines.forEach((line,k)=>el("tspan",{x:labelX,y:labelY+(k-(lines.length-1)/2)*p.title_pitch_cm*CM,"dominant-baseline":"central"},title).textContent=plain(line));
      const clipId=`${svg.id}Clip${i}`;
      const clip=el("clipPath",{id:clipId},el("defs",{},svg));
      el("rect",{x:left,y:y0,width:right-left,height:rowHeight},clip);
      channels.forEach(c=> {
        const line=points=>points.map(([t,v],j)=>`${j?'L':'M'}${x(t).toFixed(5)},${y(v).toFixed(5)}`).join(' ');
        // Slices holding several switching periods are filled from lowest to highest (waveforms.py trace).
        if(c.bands) el("path",{d:c.bands.map(b=>line(b)+'Z').join(' '),fill:c.color,"clip-path":`url(#${clipId})`,"pointer-events":"none",'data-band':c.column},svg);
        const d=line(c.points);
        el("path",{d,fill:"none",stroke:c.color,"stroke-width":p.line_pt*p.pt_cm*CM,...artwork.dash(c.line,p),"stroke-linejoin":"round","clip-path":`url(#${clipId})`,"pointer-events":"none",'data-channel':c.column},svg);
      });
      el("path",{d:`M${left},${y0} V${y0+rowHeight} H${right}`+(p.closed?` V${y0} Z`:""),fill:"none",stroke:"#111","stroke-width":.35*p.pt_cm*CM,"pointer-events":"none"},svg);
      times.forEach(t=> {
        const tx=x(t*factor+origin);
        el("line",{x1:tx,y1:y0+rowHeight,x2:tx,y2:y0+rowHeight-.06*CM,stroke:"#111","stroke-width":.35*p.pt_cm*CM,"pointer-events":"none"},svg);
        if(i===p.rows.length-1) textAt(svg,tx,y0+rowHeight+.04*CM,'north',String(t),{"pointer-events":"none"});
      });
    });
    candidate.boundaries.forEach((t,i)=> {
      const group=el("g",{"data-marker":i,class:"wave-marker"},svg);
      if(p.labels.length) [...new Set(Object.values(rows))].forEach(row=>el("line",{x1:x(t),y1:row.y0,x2:x(t),y2:row.y0+rowHeight,stroke:"gray","stroke-width":.3*p.pt_cm*CM,"stroke-dasharray":`${3*p.pt_cm*CM} ${3*p.pt_cm*CM}`},group));
      el("line",{x1:x(t),y1:top,x2:x(t),y2:box.bottom,stroke:"transparent","stroke-width":.18*CM},group);
      el("title",{},group).textContent=`t${i} = ${Number((t/factor).toPrecision(12))} ${candidate.display_unit}，拖动调整`;
    });
    for(const label of p.labels) {
      const [dx,dy]=toPx(candidate.label_offsets?.[label.key] || [0,0]);
      const t=textAt(svg,left+label.at[0]*CM+dx,top+rowHeight-label.at[1]*CM+dy,'south',label.text,
        {"data-label":label.key,class:"wave-label",fill:selLabel===label.key?'#2457d6':'#111'});
      if(label.key.startsWith('t')) {t.textContent='t';el('tspan',{'baseline-shift':'sub','font-size':font*.7},t).textContent=label.key.slice(1);}
      el("title",{},t).textContent="拖动或方向键移开标签（分界线不动）";
    }
    drawNotes(svg,candidate,x);
    artwork.draw(svg,candidate,box);
    if(gesture?.draft) el("line",{x1:gesture.px[0],y1:gesture.px[1],x2:gesture.now[0],y2:gesture.draft==='dimension'?gesture.px[1]:gesture.now[1],stroke:"#2457d6","stroke-dasharray":"3 3","pointer-events":"none"},svg);
    textAt(svg,(left+right)/2,box.bottom+.42*CM,'north',`Time ${candidate.relative_time && p.labels.length?'t − t₀ ':''}[${candidate.display_unit==='us'?'μs':candidate.display_unit}]`);
    // Data no acceptance run made (a quick screening's): the same words the export prints.
    if(p.mark) el('text',{x:right,y:height-.04*CM,'text-anchor':'end','font-size':font,fill:'#bf0000','data-wave-mark':true,'pointer-events':'none'},svg).textContent=p.mark;
    // Like TeX's minimum bounding box, include notes dragged into a margin.
    // Only annotations expand it; off-window trace samples are clipped.
    let x0=0,y0=0,x1=width,y1=height;
    svg.querySelectorAll('.wave-note,.wave-label').forEach(item=> {
      const b=item.getBBox(), pad=p.pt_cm*CM;
      x0=Math.min(x0,b.x-pad);y0=Math.min(y0,b.y-pad);
      x1=Math.max(x1,b.x+b.width+pad);y1=Math.max(y1,b.y+b.height+pad);
    });
    const vw=x1-x0,vh=y1-y0, wrap=svg.parentElement;
    svg.setAttribute('viewBox',`${x0} ${y0} ${vw} ${vh}`);
    svg.style.width=`${viewZoom==='fit'?Math.max(100,Math.min(wrap.clientWidth-24,(wrap.clientHeight-24)*vw/vh)):vw/CM/2.54*96*Number(viewZoom)}px`;
    svg.style.height='auto';svg.style.aspectRatio=`${vw} / ${vh}`;
    if(gesture?.viewport) {
      svg.setAttribute('viewBox',gesture.viewport.box);
      svg.style.width=gesture.viewport.width;svg.style.aspectRatio=gesture.viewport.ratio;
    }
  }
  function noteOffset(note) {
    return note.kind==='dot'?info.paper.dot_label_offset:note.kind==='dimension'?info.paper.dimension_label_offset:[0,0];
  }
  function drawNotes(svg,candidate,x) {
    const [start,end]=candidate.window;
    (candidate.notes || []).forEach((note,i)=> {
      const row=box.rows[note.channel], pts=[note.at,note.from,note.to].filter(Boolean);
      if(!row || pts.some(p=>p[0]<start || p[0]>end)) return;
      const sel=svg.id==="waveChart" && i===selNote, ink=ink_css(note.color), g=el("g",{"data-note":i,class:"wave-note"},svg);
      const p=info.paper, font=(note.font_pt || p.font_pt)*p.pt_cm*CM;
      const line=(note.line_pt || p.line_pt*(['arrow','dimension'].includes(note.kind)?p.arrow_weight:1))*p.pt_cm*CM;
      const px=p=>[x(p[0]),row.y(p[1])];
      let at, anchor="center", [dx,dy]=toPx(note.offset || noteOffset(note));
      if(note.kind==="arrow" || note.kind==="dimension") {
        const a=px(note.from), b=px(note.to), middle=[(a[0]+b[0])/2,a[1]];
        let segments=note.kind==='dimension'?[[middle,a],[middle,b]]:[[a,b]];
        if(note.kind==='dimension' && Math.abs(a[0]-b[0])<p.dimension_tail_cm*CM) {
          const [low,high]=[a,b].sort((a,b)=>a[0]-b[0]), tail=p.dimension_tail_cm*CM;
          segments=[[[low[0]-tail,low[1]],low],[[high[0]+tail,high[1]],high]];
          el('line',{x1:low[0],y1:low[1],x2:high[0],y2:high[1],stroke:ink,'stroke-width':line},g);
        }
        for(const [tail,tip] of segments) {
          const L=Math.hypot(tip[0]-tail[0],tip[1]-tail[1]) || 1, head=p.arrow_head_cm*CM, half=head*.45;
          const u=[(tip[0]-tail[0])/L,(tip[1]-tail[1])/L], base=[tip[0]-u[0]*head,tip[1]-u[1]*head];
          el("line",{x1:tail[0],y1:tail[1],x2:base[0],y2:base[1],stroke:ink,"stroke-width":line,"stroke-linecap":"round"},g);
          el("line",{x1:tail[0],y1:tail[1],x2:tip[0],y2:tip[1],stroke:"transparent","stroke-width":12},g);
          el("polygon",{points:[tip,[base[0]-u[1]*half,base[1]+u[0]*half],[base[0]+u[1]*half,base[1]-u[0]*half]].map(p=>p.join(",")).join(" "),fill:ink},g);
        }
        // Decide in printed cm like the exporter; screen px are scaled differently per axis.
        const {sx,sy}=scales(); at=a; anchor=tailAnchor((b[0]-a[0])/sx,(a[1]-b[1])/sy);
        if(note.kind==='dimension') {
          at=middle;anchor='south';
          for(const q of [a,b]) el('line',{x1:q[0],x2:q[0],y1:q[1]-p.dimension_cap_cm*CM,y2:q[1]+p.dimension_cap_cm*CM,stroke:ink,'stroke-width':line},g);
        }
        if(sel) [["from",a],["to",b]].forEach(([end,p])=>el("circle",{cx:p[0],cy:p[1],r:5,class:"wave-handle","data-note-end":end},g));
      } else {
        at=px(note.at);
        if(note.kind==="dot") {
          el("circle",{cx:at[0],cy:at[1],r:(note.radius_cm || p.radius_cm)*CM,fill:"#fff",stroke:ink,"stroke-width":line},g);
          anchor="south west"; if(!note.offset) [dx,dy]=toPx(info.paper.dot_label_offset);
        }
      }
      if(note.text) {
        const t=textAt(g,at[0]+dx,at[1]+dy,anchor,note.text,{fill:ink,"font-size":font,"data-note-label":i,class:"wave-label"});
        el("title",{},t).textContent=`${note.text}（拖动移动文字，双击修改）`;
      }
      if(sel) {const bounds=g.getBBox();el('rect',{x:bounds.x-2,y:bounds.y-2,width:bounds.width+4,height:bounds.height+4,fill:'none',stroke:'#2457d6','stroke-width':.6,'stroke-dasharray':'2 2','pointer-events':'none'},g);}
    });
  }
  function ink_css(c) { return (info.paper.inks || {})[c || "black"] || c || "#000"; }
  function svgPoint(ev) {
    const p=new DOMPoint(ev.clientX,ev.clientY).matrixTransform($("waveChart").getScreenCTM().inverse());
    return [p.x,p.y];
  }
  function timeAt(ev) {
    const x=svgPoint(ev)[0];
    return box.start+Math.max(0,Math.min(1,(x-box.left)/(box.right-box.left)))*(box.end-box.start);
  }
  // The channel row under a point and the [time, value] there (notes are stored in data units).
  function dataAt([px,py],column) {
    const entries=Object.entries(box.rows);
    const [name,row]=column?[column,box.rows[column]]:entries.reduce((best,e)=>
      Math.abs(py-(e[1].y0+box.rowHeight/2))<Math.abs(py-(best[1].y0+box.rowHeight/2))?e:best);
    const t=box.start+Math.max(0,Math.min(1,(px-box.left)/(box.right-box.left)))*(box.end-box.start);
    const v=row.lo+(row.y0+box.rowHeight-py)/box.rowHeight*(row.hi-row.lo);
    return {channel:name,point:[Number(t.toPrecision(12)),Number(v.toPrecision(6))]};
  }
  function setTool(kind) {
    artwork.reset();
    selNote=null;selLabel=null;properties();
    tool=tool===kind?null:kind;
    ["text","arrow","dot","dimension"].forEach(k=>$(`waveNote_${k}`).classList.toggle("on",tool===k));
    $("waveChart").style.cursor=tool?"crosshair":"";
    if(tool) note({text:"点击放文字",arrow:"从箭尾拖到箭头尖",dot:"点击关键点放小圆圈",dimension:"按住区间起点，拖到终点；尺寸线保持水平"}[tool]+"；再点一次按钮退出。");
  }
  function addNote(item) {
    const candidate=clone(layout.waveform);
    candidate.notes=[...(candidate.notes || []),item];
    setTool(null);selNote=candidate.notes.length-1;selectedPart='body';change(candidate);
  }
  function editNote(i) {
    const candidate=clone(layout.waveform), n=candidate.notes[i];
    const text=cdI18n.prompt("标注文字（中英文或 $数学$，如 $i_L$ peak；留空删除文字）",n.text || "");
    if(text===null) return;
    if(text.trim()) n.text=text.trim(); else if(n.kind==="text") return removeNote(i); else delete n.text;
    change(candidate);
  }
  function removeNote(i) {
    const candidate=clone(layout.waveform);
    candidate.notes.splice(i,1); if(!candidate.notes.length) delete candidate.notes;
    selNote=null; change(candidate);
  }
  $("waveNote_text").onclick=()=>setTool("text");
  $("waveNote_arrow").onclick=()=>setTool("arrow");
  $("waveNote_dot").onclick=()=>setTool("dot");
  $("waveNote_dimension").onclick=()=>setTool("dimension");
  $("waveNoteDelete").onclick=()=>{if(selNote!==null) removeNote(selNote); else artwork.remove();};
  $("waveChart").ondblclick=ev=> {
    const g=ev.target.closest("[data-note]");
    if(g) editNote(Number(g.dataset.note));
  };
  panel.addEventListener("keydown",ev=> {
    if(/INPUT|SELECT|TEXTAREA/.test(ev.target.tagName) || ev.target.isContentEditable) return;
    if((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase()==='z') {ev.preventDefault();undo();return;}
    if(artwork.key(ev)) return;
    if(['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(ev.key) && (selNote!==null || selLabel)) {
      ev.preventDefault();const key=ev.key, fast=ev.shiftKey;
      nudges=nudges.then(()=>nudge(key,fast)).catch(e=>note(e.message,true));return;
    }
    if((ev.key==="Delete" || ev.key==="Backspace") && selNote!==null) {ev.preventDefault();removeNote(selNote);}
    else if(ev.key==="Escape" && (selNote!==null || selLabel || tool)) {selNote=null;selLabel=null;$("waveNoteDelete").disabled=true;if(tool) setTool(tool); else draw();properties();}
  });
  $("waveChart").onpointerdown=ev=> {
    if(!info || ev.button!==0) return;
    if(!tool && artwork.down(ev)) return;
    artwork.deselect();
    const svg=$("waveChart"), p=svgPoint(ev), cfg=clone(layout.waveform);
    const base={px:p,now:p,x:ev.clientX,cfg,viewport:{box:svg.getAttribute('viewBox'),width:svg.style.width,ratio:svg.style.aspectRatio}};
    ev.currentTarget.setPointerCapture(ev.pointerId);
    // Keyboard focus on the chart, so Delete reaches the panel and not the circuit.
    ev.currentTarget.focus({preventScroll:true});
    if(tool) { gesture={...base,draft:tool}; return; }
    const label=ev.target.closest("[data-label]"), end=ev.target.closest("[data-note-end]");
    const text=ev.target.closest("[data-note-label]"), item=ev.target.closest("[data-note]");
    if(label) {selLabel=label.dataset.label;selNote=null;gesture={...base,label:selLabel};}
    else if(item) {
      const i=Number(item.dataset.note), n=cfg.notes[i];
      selLabel=null;selNote=i; selectedPart=text && n.kind!=="text"?'label':'body';$("waveNoteDelete").disabled=false;
      gesture={...base,note:i,part:end?end.dataset.noteEnd:text && n.kind!=="text"?"label":"body"};
    } else {
      selLabel=null;
      if(selNote!==null) {selNote=null;$("waveNoteDelete").disabled=true;}
      const marker=ev.target.closest("[data-marker]"), t=timeAt(ev);
      gesture={...base,marker:marker?Number(marker.dataset.marker):null,start:t,current:t};
    }
    draw();properties();
  };
  $("waveChart").onpointermove=ev=> {
    if(artwork.move(ev)) return;
    if(!gesture) return;
    const g=gesture, p=svgPoint(ev); g.now=p;
    const dx=p[0]-g.px[0], dy=p[1]-g.px[1];
    if(g.draft) { if(g.draft==="arrow" || g.draft==="dimension") draw(); return; }
    if(g.label) {
      const candidate=clone(g.cfg), [ox,oy]=toPx(candidate.label_offsets?.[g.label] || [0,0]);
      candidate.label_offsets={...(candidate.label_offsets || {}),[g.label]:toCm(ox+dx,oy+dy)};
      g.candidate=candidate; draw(candidate); return;
    }
    if(g.note!==undefined) {
      const candidate=clone(g.cfg), n=candidate.notes[g.note], row=box.rows[n.channel];
      if(g.part==="label") {
        const [ox,oy]=toPx(n.offset || noteOffset(n));
        n.offset=toCm(ox+dx,oy+dy);
      } else {
        let moveDx=dx;
        if(n.kind==='dimension' && g.part==='body') {
          const sx=(box.right-box.left)/(box.end-box.start), times=[n.from[0],n.to[0]];
          moveDx=Math.max((box.start-Math.min(...times))*sx,Math.min((box.end-Math.max(...times))*sx,dx));
        }
        const move=q=>{const at=[box.left+(q[0]-box.start)/(box.end-box.start)*(box.right-box.left),row.y(q[1])];
          return dataAt([at[0]+moveDx,at[1]+dy],n.channel).point;};
        if(g.part==="from" || g.part==="to") {
          n[g.part]=move(g.cfg.notes[g.note][g.part]);
          if(n.kind==='dimension') n[g.part==='from'?'to':'from'][1]=n[g.part][1];
        }
        else for(const key of ["at","from","to"]) if(n[key]) n[key]=move(g.cfg.notes[g.note][key]);
      }
      g.candidate=candidate; draw(candidate); return;
    }
    const t=timeAt(ev);g.current=t;
    if(g.marker!==null) {
      const candidate=clone(g.cfg), i=g.marker, marks=candidate.boundaries;
      const eps=(candidate.window[1]-candidate.window[0])*1e-7;
      marks[i]=Math.max(i?marks[i-1]+eps:info.extent[0],Math.min(i<marks.length-1?marks[i+1]-eps:info.extent[1],t));
      // Keep the axes still during dragging; the new extent is applied on release.
      g.candidate=candidate; draw(candidate);
    } else {
      $("waveZoomBand")?.remove();
      const x=t=>box.left+(t-box.start)/(box.end-box.start)*(box.right-box.left);
      el("rect",{id:"waveZoomBand",x:Math.min(x(t),x(g.start)),y:box.top,width:Math.abs(x(t)-x(g.start)),height:box.bottom-box.top,
        fill:"#2457d6","fill-opacity":.12,"pointer-events":"none"},$("waveChart"));
    }
  };
  $("waveChart").onpointerup=ev=> {
    if(artwork.up(ev)) return;
    if(!gesture) return;
    const g=gesture;gesture=null;
    const moved=Math.hypot(g.now[0]-g.px[0],g.now[1]-g.px[1])>1e-6;
    if(g.draft) {
      const a=dataAt(g.px);
      if(g.draft==="dimension") {
        const b=dataAt(g.now,a.channel).point;
        if(a.point[0]===b[0]) {note("区间尺寸线需要不同的起止时间。",true);draw();return;}
        const text=cdI18n.prompt("区间文字（中英文或 $数学$，如 $D T_s$）","$\\Delta t$");
        if(text===null) {draw();return;}
        addNote({kind:'dimension',channel:a.channel,from:a.point,to:[b[0],a.point[1]],...(text.trim()?{text:text.trim()}:{})});
      } else if(g.draft==="arrow") {
        if(!moved) {note("箭头需要拖出一段：按住箭尾，拖到要指的点再松开。",true);draw();return;}
        const text=cdI18n.prompt("箭尾文字（可留空；中英文或 $数学$）","");
        addNote({kind:"arrow",channel:a.channel,from:a.point,to:dataAt(g.now,a.channel).point,...(text?.trim()?{text:text.trim()}:{})});
      } else {
        const text=cdI18n.prompt(g.draft==="text"?"标注文字（中英文或 $数学$，如 $i_L$ peak）":"关键点文字（可留空，如 $I_{L,\\max}$）","");
        if(text===null || (g.draft==="text" && !text.trim())) {draw();return;}
        addNote({kind:g.draft,channel:a.channel,at:a.point,...(text.trim()?{text:text.trim()}:{})});
      }
      return;
    }
    if((g.label || g.note!==undefined) && g.candidate && moved) {change(g.candidate);return;}
    if(g.label || g.note!==undefined) {draw();return;}
    if(g.marker!==null && g.candidate) {
      g.candidate.window=[g.candidate.boundaries[0],g.candidate.boundaries.at(-1)];delete g.candidate.period_column;
      change(g.candidate);
    } else if(g.marker===null && Math.abs(ev.clientX-g.x)>6) range(Math.min(g.start,g.current),Math.max(g.start,g.current));
    else if(g.marker===null) {
      const i=g.cfg.boundaries.findIndex((a,j)=>a<=g.start && g.start<=g.cfg.boundaries[j+1]);
      if(i>=0) selectInterval(i);
    }
    draw();
  };
  $("waveChart").onpointercancel=()=>{gesture=null;draw();};
  new ResizeObserver(()=>{if(!panel.hidden && !gesture) draw();}).observe(panel);
  $("waveSave").onclick=async()=> {
    try {const r=await request("/api/waveform-save",layout.waveform);note(`已保存到 ${r.saved}`);}
    catch(e) {note(e.message,true);}
  };
  function drawXY(view,host) {
    const p=view.paper, w=p.width_cm, h=p.height_cm, at=([x,y])=>[(p.left_cm+x)*CM,(p.top_cm+h-y)*CM];
    host.replaceChildren();
    const svg=el('svg',{id:'waveXYChart',viewBox:`0 0 ${(w+p.left_cm+p.right_cm)*CM} ${(h+p.top_cm+p.bottom_cm)*CM}`,
      role:'img','aria-label':'XY trajectory',style:'display:block;width:100%;height:42vh;background:white;font-family:Times New Roman,serif'},host);
    const line=(a,b,color,width=p.line_pt)=>{const [x1,y1]=at(a),[x2,y2]=at(b);return el('line',{x1,y1,x2,y2,stroke:color,'stroke-width':width*p.pt_cm*CM},svg);};
    const label=(q,anchor,text,attrs={})=>textAt(svg,...at(q),anchor,text,{'font-size':p.font_pt*p.pt_cm*CM,...attrs});
    const positions=view.axes.map((axis,i)=>axis.ticks.map(v=>(v-axis.range[0])/(axis.range[1]-axis.range[0])*(i?h:w)));
    artwork.drawGrid(svg,p,p.left_cm*CM,p.top_cm*CM,w*CM,h*CM,
      positions[0].map(x=>at([x,0])[0]),positions[1].map(y=>at([0,y])[1]));
    view.axes.forEach((axis,i)=> {
      positions[i].forEach((pos,j)=> {
        label(i?[-.1,pos]:[pos,-.04],i?'east':'north',axis.labels[j]);
      });
      if(i) {
        const lines=view.y_title_lines||[view.titles[i]], [x,y]=at([p.title_x_cm,h/2]);
        const title=el('text',{x,y,transform:`rotate(-90 ${x} ${y})`,'text-anchor':'middle','dominant-baseline':'central','font-size':p.font_pt*p.pt_cm*CM},svg);
        if(lines.length===1) title.textContent=plain(lines[0]);
        else lines.forEach((line,k)=>el('tspan',{x,y:y+(k-(lines.length-1)/2)*p.title_pitch_cm*CM,'dominant-baseline':'central'},title).textContent=plain(line));
      }
      else label([w/2,-.48],'north',view.titles[i]);
    });
    line([0,h],[0,0],'#111',.35);line([0,0],[w,0],'#111',.35);
    view.legend.forEach(key=> {
      const [x,y]=key.at;
      line([x,y],[x+p.legend_line_cm,y],key.color);
      label([x+p.legend_line_cm+p.legend_gap_cm,y],'west',key.text);
    });
    view.segments.forEach(s=> {
      el('polyline',{points:s.points.map(p=>at(p).join(',')).join(' '),fill:'none',stroke:s.color,
        'stroke-width':p.line_pt*p.pt_cm*CM,'stroke-linejoin':'round','data-xy-interval':s.interval},svg);
      if(s.arrow) {
        const [a,b]=s.arrow.map(at),length=Math.hypot(b[0]-a[0],b[1]-a[1]),head=p.arrow_head_cm*CM;
        const u=[(b[0]-a[0])/length,(b[1]-a[1])/length],base=[b[0]-u[0]*head,b[1]-u[1]*head],half=head*.45;
        el('line',{x1:a[0],y1:a[1],x2:base[0],y2:base[1],stroke:s.color,'stroke-width':p.line_pt*p.pt_cm*CM},svg);
        el('polygon',{points:[b,[base[0]-u[1]*half,base[1]+u[0]*half],[base[0]+u[1]*half,base[1]-u[0]*half]].map(p=>p.join(',')).join(' '),fill:s.color,'data-xy-arrow':s.interval},svg);
      }
    });
    const [start,end]=view.ends.map(at);
    el('circle',{cx:end[0],cy:end[1],r:p.end_radius_cm*CM,fill:'white',stroke:'black','stroke-width':p.line_pt*p.pt_cm*CM,'data-xy-end':'end'},svg);
    el('circle',{cx:start[0],cy:start[1],r:p.start_radius_cm*CM,fill:'black','data-xy-end':'start'},svg);
    label([w/2,-.86],'north','Start: filled; End: open');
    if(p.mark) el('text',{x:(p.left_cm+w)*CM,y:(p.top_cm+h+p.bottom_cm-.04)*CM,'text-anchor':'end','font-size':p.font_pt*p.pt_cm*CM,fill:'#bf0000','data-wave-mark':true},svg).textContent=p.mark;
  }
  $("waveXY").onclick=()=> {
    if(!info) return;
    const original=JSON.stringify(layout), originalProfile=profile, originalTarget=previewTarget;
    const base=clone(layout.waveform), columns=info.columns.filter(c=>c!==base.time_column);
    const grid=info.xy?.paper.grid || {horizontal:"solid",vertical:"solid",...base.grid};
    const xy=base.xy || {x:columns[0],y:columns[1] || columns[0]}, options=value=>columns.map(c=>`<option value="${esc(c)}" ${c===value?'selected':''}>${esc(c)}</option>`).join('');
    showDialog('XY / 状态平面',`<p>两个通道按同一时刻配成一点。时间范围和模态分界沿用波形面板。</p>
      <div class="wave-row"><label>横轴通道 <select id="waveXYX" aria-describedby="hint-waveXY">${options(xy.x)}</select></label><label>纵轴通道 <select id="waveXYY" aria-describedby="hint-waveXY">${options(xy.y)}</select></label></div>
      <div class="wave-row"><label><input id="waveXYArrows" aria-describedby="hint-waveXY" type="checkbox" ${xy.arrows!==false?'checked':''}> 显示轨迹方向</label>
      <label><input id="waveXYModes" aria-describedby="hint-waveXY" type="checkbox" ${xy.color_by_mode!==false?'checked':''}> 按已绑定模态着色</label>${editorHint("waveXY")}</div>
      <div class="wave-row">${artwork.gridFields(grid,"hint-xyGrid")}${editorHint("waveGrid","hint-xyGrid")}</div>
      <p class="hint">起点实心圆、终点空心圆，灰色段尚未绑定模态。</p>
      <div id="waveXYPreview" style="max-height:48vh;overflow:auto;background:#eee;padding:10px"></div>
      <p id="waveXYState" role="status"></p><div class="wave-row"><button id="waveXYApply" class="primary">应用到当前图</button>
      <button id="waveXYTrue">真实出图预览</button><button id="waveXYExport">应用并导出…</button>
      <button id="waveXYRemove" ${base.xy?'':'disabled'}>移除 XY 图</button></div>`);
    const dialog=$('dlg'),host=$('waveXYPreview'),state=$('waveXYState');let serial=0;
    const current=()=>JSON.stringify(layout)===original && profile===originalProfile && previewTarget===originalTarget;
    const present=ticket=>dialog.open && host.isConnected && ticket===serial;
    const candidate=()=>{
      const changed=artwork.gridChange(dialog,grid);
      return {...clone(base),...(changed?{grid:changed}:{}),xy:{x:$('waveXYX').value,y:$('waveXYY').value,
        arrows:$('waveXYArrows').checked,color_by_mode:$('waveXYModes').checked}};
    };
    const fail=e=>{state.className='bad';state.textContent=e.message;};
    async function preview(cfg=candidate(),real=false) {
      const ticket=++serial;$('waveXYApply').disabled=true;$('waveXYExport').disabled=true;
      try {
        if(!current()) throw new Error('图纸或波形设置已改变，请关闭后重新打开 XY 图。');
        const r=await request(real?'/api/waveform-preview':'/api/waveform-view',cfg,real?{plot:'xy'}:{});
        if(!present(ticket)) return null;
        if(!current()) throw new Error('图纸或波形设置已改变，请关闭后重新打开 XY 图。');
        if(real) host.innerHTML=`<img style="display:block;width:100%;height:42vh;object-fit:contain" alt="XY trajectory" src="data:image/svg+xml;base64,${r.svg}">`;
        else drawXY(r.xy,host);
        state.className='hint';state.textContent='核对后应用；保存对应关系后写入文件。';
        $('waveXYApply').disabled=false;$('waveXYExport').disabled=false;
        return r;
      } catch(e) {if(present(ticket)) fail(e);return null;}
    }
    for(const id of ['waveXYX','waveXYY','waveXYArrows','waveXYModes']) $(id).onchange=()=>preview();
    for(const select of dialog.querySelectorAll('[data-wave-grid-style]')) select.onchange=()=>preview();
    const apply=async(exportIt=false)=> {
      const r=await preview();if(!r) return;
      ++revision;installed(r);dialog.close();if(exportIt) $('waveExport').click();
    };
    $('waveXYApply').onclick=()=>apply();$('waveXYExport').onclick=()=>apply(true);
    $('waveXYTrue').onclick=()=>preview(candidate(),true);
    $('waveXYRemove').onclick=async()=> {
      const cfg=clone(base);delete cfg.xy;
      const ticket=++serial;
      try {
        if(!current()) throw new Error('图纸或波形设置已改变，请关闭后重新打开 XY 图。');
        const r=await request('/api/waveform-view',cfg);
        if(!present(ticket)) return;
        if(!current()) throw new Error('图纸或波形设置已改变，请关闭后重新打开 XY 图。');
        ++revision;installed(r);dialog.close();
      } catch(e) {if(present(ticket)) fail(e);}
    };
    preview();
  };
  $("waveExport").onclick=()=> {
    showDialog("导出波形与模态",`<p>导出波形图和用到的模态图。包含模态时另出一张总览图。</p>
      <div class="export-row"><label><input id="waveIncludeModes" aria-describedby="hint-waveExport" type="checkbox" checked> 包含对应模态与总览</label>${editorHint("waveExport")}</div>
      ${layout.waveform.xy?'<div class="export-row"><label title="不勾选时，XY 图随波形一起另存一份。"><input id="waveXYOnly" type="checkbox"> 仅导出 XY 图</label></div>':''}
      ${layout.waveform.spectrum?'<div class="export-row"><label title="谐波数据来自原始仿真记录，按判定 THD 的同一整周期窗算出；不勾选时随波形一起另存一份。"><input id="waveSpectrumOnly" type="checkbox"> 仅导出谐波柱状图</label></div>':''}
      <div class="export-row"><label><input id="waveShade" type="checkbox" ${(layout.waveform.slice_style || 'shade')==='shade'?'checked':''}> 波形按模态切片：区间交替灰底，上方标 Mode k</label></div>
      <div class="export-row"><label>总览排版 <select id="waveArrange" aria-describedby="hint-waveExport">${[["stack","竖排：波形下依次放各区间模态"],["side","并排：左波形、右模态（需双栏）"],["grid","上波形、下模态两列（双栏）"]].map(([v,t])=>`<option value="${v}" ${(layout.waveform.arrange || 'stack')===v?'selected':''}>${t}</option>`).join('')}</select></label></div>
      <p class="hint">${/double|双栏/.test(profile)?'并排和两列排版中，同一模态只画一次。当前为双栏。':'并排和两列排版需要双栏，当前为单栏。'}</p>
      <div class="export-row">${['svg','png','pdf','tex'].map(f=>`<label><input type="checkbox" name="waveFormat" value="${f}" ${f==='svg'?'checked':''}> ${f==='tex'?'TeX 源码（可选）':f.toUpperCase()}</label>`).join('')}</div>
      <p class="hint">Word 用 SVG / PNG，LaTeX 用 PDF。</p>
      <div class="export-row"><input id="waveOutDir" type="text" value="${esc(defaultExportDir+'/waveforms')}"><button id="waveBrowse">浏览文件夹…</button></div>
      <div id="waveFolders" hidden></div><button id="waveExportRun" class="primary">导出</button><p id="waveExportState" role="status"></p><div id="waveExportResult"></div>`);
    async function browse(path) {
      try {
        const r=await api("/api/directories",{path}), box=$("waveFolders");box.hidden=false;box.replaceChildren();
        const title=document.createElement("p");title.textContent=r.path;box.appendChild(title);
        const button=(text,fn)=>{const b=document.createElement("button");b.textContent=text;b.onclick=fn;box.appendChild(b);};
        button("使用此文件夹",()=>{$("waveOutDir").value=r.path;box.hidden=true;});
        button("上一级",()=>browse(r.parent));
        r.roots.forEach(root=>button(root,()=>browse(root)));
        r.directories.forEach(dir=>button(dir.name,()=>browse(dir.path)));
      } catch(e) {$("waveExportState").textContent=e.message;}
    }
    $("waveBrowse").onclick=()=>browse($("waveOutDir").value);
    $("waveExportRun").onclick=async()=> {
      const button=$("waveExportRun"), state=$("waveExportState");button.disabled=true;
      state.className="hint";state.textContent="正在校验并出图…";
      try {
        const cfg={...clone(layout.waveform),slice_style:$("waveShade").checked?"shade":"lines",arrange:$("waveArrange").value};
        const r=await request("/api/waveform-export",cfg,{out_dir:$("waveOutDir").value,
          formats:[...document.querySelectorAll('[name=waveFormat]:checked')].map(c=>c.value),include_modes:$("waveIncludeModes").checked,xy_only:$('waveXYOnly')?.checked || false,
          spectrum_only:$('waveSpectrumOnly')?.checked || false});
        installed(await request('/api/waveform-view',cfg),false);
        state.className="ok";state.textContent="导出完成。排版设置已记在当前图里，保存文件即可保留。";
        $("waveExportResult").replaceChildren();
        r.files.forEach(file=>{const p=document.createElement("p");p.textContent=file;$("waveExportResult").appendChild(p);});
      } catch(e) {state.className="bad";state.textContent=e.message;}
      finally {button.disabled=false;}
    };
  };
})();
