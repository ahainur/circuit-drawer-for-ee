/* Update notice and the 帮助 → 检查更新… dialog, shared by both editors.
   The page only shows what the local server found; downloads and the installer
   run on the server after a click, never on page load. */
(() => {
  const about = document.getElementById("menuAboutOpen");
  if (!about) return;
  const KIND = {installer:"安装包版", pip:"pip 安装", source:"源码运行"};
  const INTERVAL = [["launch","每次启动"],["day","每天"],["week","每周"]];
  const DISMISSED = "circuit-drawer-update-dismissed";
  let status = null, poll = null;

  const item = document.createElement("button");
  item.id = "menuUpdateOpen"; item.setAttribute("role","menuitem"); item.tabIndex = -1;
  item.innerHTML = '检查更新…<span id="menuUpdateBadge" style="margin-left:14px;color:#c2410c" hidden></span>';
  about.before(item);

  const notice = document.createElement("div");
  notice.id = "updateNotice"; notice.hidden = true; notice.setAttribute("role","status");
  notice.style.cssText = "padding:6px 12px;background:#fff4d6;border-top:1px solid var(--edge, #cbd5e1)";
  notice.innerHTML = '<span id="updateNoticeText"></span> <button type="button" id="updateNoticeOpen">查看并更新…</button> '
    + '<button type="button" id="updateNoticeLater">稍后</button> <button type="button" id="updateNoticeSkip">跳过此版本</button>';
  (document.getElementById("simulationSourceNotice") || document.querySelector("header > .menu-row"))?.after(notice);

  const chip = document.createElement("button");
  chip.id = "updateStatus"; chip.type = "button"; chip.hidden = true; chip.title = "查看更新";
  chip.style.cssText = "border:0;background:none;font:inherit;font-weight:600;color:#c2410c;padding:0 4px;cursor:pointer";
  document.getElementById("validationDetail")?.prepend(chip);

  async function request(body) {
    const response = await fetch("/api/update", body ? {
      method:"POST", headers:{"Content-Type":"application/json", "X-CircuitDrawer-Settings":status?.token || ""},
      body:JSON.stringify(body)} : {cache:"no-store"});
    const result = await response.json();
    if (!response.ok || result.error) throw new Error(result.error || "无法读取更新状态");
    return result;
  }
  const dismissed = version => { try { return sessionStorage.getItem(DISMISSED) === version; } catch { return false; } };
  const unsaved = () => {
    const mark = document.getElementById("fileDirty");
    if (mark) return !mark.hidden;
    try { return typeof dirty !== "undefined" && !!dirty; } catch { return false; }  // control editor
  };
  const mb = bytes => Math.max(bytes ? 1 : 0, Math.round(bytes / 1048576));

  function showNotice() {
    const fresh = status?.newer && !status.skipped ? status.latest : null;
    const badge = document.getElementById("menuUpdateBadge");
    badge.hidden = chip.hidden = !fresh;
    if (fresh) { badge.textContent = `有新版 ${fresh.version}`; chip.textContent = `↑ 新版本 ${fresh.version}`; }
    notice.hidden = !fresh || dismissed(fresh.version);
    if (fresh) {
      const first = fresh.notes[0] ? `：${fresh.notes[0]}${fresh.notes.length > 1 ? ` 等 ${fresh.notes.length} 项` : ""}` : "";
      document.getElementById("updateNoticeText").textContent = `有新版本 ${fresh.version}（当前 ${status.current}）${first}。`;
    }
  }

  async function refresh(body) {
    status = await request(body);
    showNotice();
    render();
    clearTimeout(poll);
    if (status.checking || status.download.state === "downloading") poll = setTimeout(() => refresh().catch(()=>{}), status.checking ? 2000 : 700);
    return status;
  }

  // ---- dialog -----------------------------------------------------------------------
  let dialog = null;
  function versionBlock() {
    const box = document.createElement("div");
    box.style.cssText = "display:grid;gap:10px";
    const line = document.createElement("p"); line.style.margin = "0";
    const latest = status.latest;
    line.append(`当前版本 `, Object.assign(document.createElement("b"), {textContent:status.current}), `（${KIND[status.kind] || status.kind}）`);
    if (latest && status.newer) line.append(`　最新版本 `, Object.assign(document.createElement("b"), {textContent:latest.version}), `（${latest.date} 发布）`);
    else if (latest) line.append("，已是最新。");
    box.append(line);
    if (latest && status.newer) {
      const notes = document.createElement("div");
      notes.innerHTML = "<b>本版更新</b>";
      const list = document.createElement("ol"); list.style.cssText = "margin:4px 0 0;padding-left:1.4em";
      for (const note of latest.notes) list.append(Object.assign(document.createElement("li"), {textContent:note}));
      const link = Object.assign(document.createElement("a"), {href:latest.release_url, target:"_blank", rel:"noopener", textContent:"完整更新说明"});
      notes.append(list, link);
      box.append(notes, actions());
    } else {
      const row = document.createElement("div");
      row.append(button("立即检查", () => run({action:"check"}, "正在检查…")));
      box.append(row);
    }
    return box;
  }
  function button(text, onclick, id) {
    const b = Object.assign(document.createElement("button"), {type:"button", textContent:text});
    if (id) b.id = id;
    b.onclick = onclick; return b;
  }
  function actions() {
    const row = document.createElement("div"), d = status.download, latest = status.latest;
    row.style.cssText = "display:grid;gap:8px";
    const buttons = document.createElement("div");
    const page = button("打开下载页", () => window.open(status.release_page, "_blank", "noopener"));
    if (status.can_install && d.state === "downloading") {
      const bar = document.createElement("div"); bar.style.cssText = "display:flex;gap:8px;align-items:center";
      const progress = Object.assign(document.createElement("progress"), {max:d.total || 1, value:d.received || 0});
      progress.style.flex = "1";
      bar.append(progress, button("取消", () => run({action:"cancel"})));
      const text = Object.assign(document.createElement("p"), {className:"hint", textContent:`正在下载 ${latest.version}　${mb(d.received||0)} / ${mb(d.total||0)} MB（${d.source || "GitHub"}）。下载时可以继续画图。`});
      text.style.margin = "0";
      row.append(bar, text);
      return row;
    }
    if (status.can_install && d.state === "ready") {
      const text = Object.assign(document.createElement("p"), {textContent:`${d.version} 已下载，文件指纹核对通过。安装时会关闭 Circuit Drawer 和所有编辑器页面，完成后自动重新打开；设置和 API Key 会保留。`});
      text.style.margin = "0";
      buttons.append(button("现在安装", install, "updateInstall"), " ", page);
      row.append(text, buttons);
      return row;
    }
    if (status.can_install && d.state === "installing") {
      row.append(Object.assign(document.createElement("p"), {textContent:"正在启动安装程序，Circuit Drawer 即将关闭，安装完成后会自动重新打开。"}));
      return row;
    }
    if (status.can_install) {
      const size = status.installer_size ? `（约 ${mb(status.installer_size)} MB）` : "";
      buttons.append(button("下载并安装" + size, () => run({action:"download"}), "updateDownload"), " ", page);
      if (d.state === "failed") row.append(Object.assign(document.createElement("p"), {textContent:d.error, style:"margin:0;color:#b91c1c"}));
      row.append(buttons);
      return row;
    }
    if (status.command) {
      const label = document.createElement("label");
      label.textContent = status.kind === "source" ? "这是源码目录中的程序，在命令提示符中运行以下命令更新" : "在命令提示符中运行以下命令，然后重新打开编辑器";
      const field = Object.assign(document.createElement("input"), {readOnly:true, value:status.command, id:"updateCommand"});
      field.style.cssText = "display:block;width:100%;box-sizing:border-box;font-family:monospace";
      label.append(field);
      buttons.append(button("复制命令", async () => {
        try { await navigator.clipboard.writeText(status.command); say("命令已复制。"); }
        catch { field.select(); say("请按 Ctrl+C 复制已选中的命令。"); }
      }), " ", page);
      row.append(label, buttons);
      return row;
    }
    buttons.append(page); row.append(buttons); return row;
  }
  function settingsBlock() {
    const s = status.settings;
    const box = document.createElement("form");
    box.innerHTML = `<fieldset style="border:0;padding:0;display:grid;gap:12px">
      <label><input name="auto" type="checkbox"> 自动检查更新</label>
      <label>检查频率<select name="interval" style="display:block;width:100%">${INTERVAL.map(([v,t])=>`<option value="${v}">${t}</option>`).join("")}</select></label>
      <details><summary>下载来源</summary>
        <p class="hint" style="margin:8px 0">先从 GitHub 下载，失败时依次尝试发布方提供的备用地址和下面的镜像。任何来源下载的文件都要和发布时公布的指纹一致才会安装。</p>
        <label>镜像地址（可留空）<input name="mirror" autocomplete="off" placeholder="https://… ，会加在 GitHub 下载地址前面" style="display:block;width:100%;box-sizing:border-box"></label>
      </details>
      <div style="display:flex;gap:6px;flex-wrap:wrap"><button type="submit">应用设置</button><button type="button" id="updateClose">关闭</button>
        <span style="flex:1"></span><button type="button" id="updateFolder">打开设置与日志目录</button></div>
    </fieldset>`;
    box.elements.auto.checked = s.auto; box.elements.interval.value = s.interval; box.elements.mirror.value = s.mirror;
    box.querySelector("details").open = !!s.mirror;
    box.querySelector("#updateClose").onclick = () => dialog.close();
    box.querySelector("#updateFolder").onclick = async () => {
      try { const r = await request({action:"open-folder"}); say(`设置与日志目录：${r.folder}`); } catch(e) { say(e.message); }
    };
    box.onsubmit = event => { event.preventDefault();
      run({action:"settings", settings:{auto:box.elements.auto.checked, interval:box.elements.interval.value, mirror:box.elements.mirror.value}}, "正在应用…", "更新设置已保存。"); };
    return box;
  }
  function say(text) { dialog?.querySelector("#updateState") && (dialog.querySelector("#updateState").textContent = text); }
  function lastCheck() {
    if (status.checking) return "正在检查…";
    if (status.error) return status.error;
    if (!status.last_check) return "还没有检查过。";
    const time = new Date(status.last_check);
    return `上次检查：${time.toLocaleDateString()} ${time.toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"})}`;
  }
  function render() {
    if (!dialog?.isConnected || !status) return;
    const keep = dialog.querySelector("#updateState")?.dataset.message;
    const body = dialog.querySelector("#updateBody");
    const hr = document.createElement("hr"); hr.style.cssText = "width:100%;border:0;border-top:1px solid #cbd5e1;margin:2px 0";
    body.replaceChildren(versionBlock(), hr, settingsBlock());
    const state = dialog.querySelector("#updateState");
    state.textContent = keep || lastCheck(); delete state.dataset.message;
  }
  async function run(body, busy, done) {
    say(busy || "");
    try { await refresh(body); if (done) { const s = dialog.querySelector("#updateState"); s.dataset.message = done; render(); } }
    catch(e) { say(e.message); }
  }
  async function install() {
    if (unsaved()) { say("当前图纸还没有保存，请先保存再安装。"); return; }
    if (!confirm("安装时会关闭 Circuit Drawer 和所有编辑器页面。其他图纸也已保存，现在安装？")) return;
    await run({action:"install"}, "正在启动安装程序…");
  }
  async function open() {
    if (dialog?.isConnected) return;
    dialog = document.createElement("dialog");
    dialog.id = "updateDialog"; dialog.setAttribute("aria-label", "软件更新");
    dialog.style.cssText = "width:620px;max-width:90vw;max-height:85vh;overflow:auto;padding:22px;border:1px solid #cbd5e1;border-radius:12px";
    dialog.innerHTML = `<div class="help-row"><h3>软件更新</h3><details class="help-tip"><summary aria-label="更新说明" title="更新说明">?</summary><div class="help-body"><ol>
      <li>自动检查只读取一个几百字节的版本文件，不发送图纸、API Key 或账号信息；没有网络时不提示。</li>
      <li>安装包版可以在这里下载并安装，下载后先核对文件指纹。pip 安装和源码运行请按提示的命令更新。</li></ol></div></details></div>
      <div id="updateBody" style="display:grid;gap:12px"><p>正在读取…</p></div><p id="updateState" role="status" aria-live="polite"></p>`;
    dialog.addEventListener("close", () => { dialog.remove(); item.focus?.(); }, {once:true});
    document.body.append(dialog); dialog.showModal();
    try { await refresh(); if (!status.newer && !status.checking && !status.last_check) await run({action:"check"}, "正在检查…"); }
    catch(e) { say(e.message); }
  }

  item.addEventListener("click", open);
  chip.addEventListener("click", open);
  document.getElementById("updateNoticeOpen").onclick = open;
  document.getElementById("updateNoticeLater").onclick = () => {
    try { sessionStorage.setItem(DISMISSED, status.latest.version); } catch {}
    notice.hidden = true;
  };
  document.getElementById("updateNoticeSkip").onclick = async () => {
    try { await refresh({action:"skip", version:status.latest.version}); } catch { notice.hidden = true; }
  };
  // Let the drawing load first; the server decides whether a check is due.
  setTimeout(() => refresh().catch(() => {}), 1500);
})();
