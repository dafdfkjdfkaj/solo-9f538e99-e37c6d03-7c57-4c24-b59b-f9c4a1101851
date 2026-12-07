/* 数据库升级回归 CI 控制台 —— 原生 JS，无构建步骤 */
(function () {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const els = {
    healthBadge: $("#healthBadge"),
    healthText: $("#healthText"),
    dbCards: $("#dbCards"),
    caseTbody: $("#caseTbody"),
    selectedCount: $("#selectedCount"),
    selectAllBtn: $("#selectAllBtn"),
    selectNoneBtn: $("#selectNoneBtn"),
    caseFaultEnable: $("#caseFaultEnable"),
    caseFaultSelect: $("#caseFaultSelect"),
    restoreFaultRows: $("#restoreFaultRows"),
    startBtn: $("#startBtn"),
    cancelBtn: $("#cancelBtn"),
    batchMeta: $("#batchMeta"),
    progressBar: $("#progressBar"),
    slots: $("#slots"),
    runTbody: $("#runTbody"),
    batchStatusText: $("#batchStatusText"),
    eventLog: $("#eventLog"),
    clearLogBtn: $("#clearLogBtn"),
  };

  const STATUS_META = {
    queued: { label: "排队中", cls: "st-queued" },
    running: { label: "实跑中", cls: "st-running pulse" },
    passed: { label: "通过", cls: "st-passed" },
    failed: { label: "失败", cls: "st-failed" },
    timeout: { label: "超时", cls: "st-timeout" },
    blocked: { label: "停跑", cls: "st-blocked" },
    cancelled: { label: "已取消", cls: "st-cancelled" },
  };
  const DB_STATE_META = {
    ready: { label: "就绪 · 初态", cls: "st-ready" },
    busy: { label: "占用中", cls: "st-busy pulse" },
    restoring: { label: "恢复中", cls: "st-restoring pulse" },
    disabled: { label: "本批停用", cls: "st-disabled" },
  };
  const DB_CHIP_CLS = { main: "chip-main", report: "chip-report", audit: "chip-audit" };
  const DB_SOURCE_META = {
    live: { label: "实时读取", cls: "" },
    concluded: { label: "结案快照", cls: "" },
    last_verified: { label: "取自上次核验", cls: "src-stale" },
    unknown: { label: "未知", cls: "src-unknown" },
    none: { label: "未知", cls: "src-unknown" },
  };
  const DB_CARD_CLS = { main: "db-badge-main", report: "db-badge-report", audit: "db-badge-audit" };

  let catalog = [];
  let dbMeta = [];
  let pollTimer = null;
  let currentBatchId = null;
  const expanded = new Set();
  let hiddenBeforeTs = 0;

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function fmtMs(ms) {
    if (ms == null) return "—";
    if (ms < 1000) return ms + "ms";
    return (ms / 1000).toFixed(2) + "s";
  }
  function statusBadge(status) {
    const m = STATUS_META[status] || { label: status, cls: "st-queued" };
    return `<span class="badge ${m.cls}"><span class="b-dot"></span>${m.label}</span>`;
  }
  function dbChips(dbs) {
    return (dbs || []).map((d) =>
      `<span class="db-chip ${DB_CHIP_CLS[d] || ""}">${escapeHtml(dbLabel(d))}</span>`).join("");
  }
  function dbLabel(name) {
    const m = dbMeta.find((d) => d.name === name) || catalogFlatDb(name);
    return m ? m.label : name;
  }
  function catalogFlatDb(name) {
    return { main: { label: "主库" }, report: { label: "报表库" }, audit: { label: "审计库" } }[name] || { label: name };
  }

  async function api(url, options) {
    const resp = await fetch(url, options);
    let data = null;
    try { data = await resp.json(); } catch (e) { /* ignore */ }
    if (!resp.ok) {
      throw new Error((data && data.error) || ("HTTP " + resp.status));
    }
    return data;
  }

  // ------------------------------------------------------------- 初始化
  async function init() {
    try {
      const h = await api("/api/health");
      els.healthBadge.querySelector(".dot").className = "dot dot-ok";
      els.healthText.textContent = `服务正常 · ${h.slot_count} 执行位`;
    } catch (e) {
      els.healthBadge.querySelector(".dot").className = "dot dot-bad";
      els.healthText.textContent = "服务不可达";
    }

    const cat = await api("/api/catalog");
    catalog = cat.cases;
    dbMeta = cat.dbs;
    renderCasePicker(cat.default_selected);
    renderFaultControls();
    renderDbCards(null);

    els.selectAllBtn.addEventListener("click", () => setAllChecks(true));
    els.selectNoneBtn.addEventListener("click", () => setAllChecks(false));
    els.startBtn.addEventListener("click", startBatch);
    els.cancelBtn.addEventListener("click", cancelBatch);
    els.clearLogBtn.addEventListener("click", () => {
      const lines = els.eventLog.querySelectorAll(".log-line");
      if (lines.length) {
        const lastClock = lines[lines.length - 1].dataset.ts;
        hiddenBeforeTs = parseFloat(lastClock || "0");
      }
      renderEvents(lastBatch);
    });
    els.runTbody.addEventListener("click", onRunRowClick);

    // 页面刷新后若已有在跑批次，自动接上轮询
    try {
      const state = await api("/api/state");
      if (state.active && state.batch) {
        currentBatchId = state.batch.id;
        renderBatch(state.batch);
        startPolling();
      }
    } catch (e) { /* 首次加载无批次 */ }
  }

  function renderCasePicker(defaultSelected) {
    els.caseTbody.innerHTML = catalog.map((c) => `
      <tr>
        <td class="col-check"><input type="checkbox" class="case-check" value="${c.id}"
          ${defaultSelected.includes(c.id) ? "checked" : ""} aria-label="选择 ${escapeHtml(c.title)}" /></td>
        <td>
          <div class="case-title">${escapeHtml(c.title)}</div>
          <div class="case-node">${escapeHtml(c.node)}</div>
          <div class="case-summary">${escapeHtml(c.summary)}</div>
        </td>
        <td>${dbChips(c.dbs)}</td>
        <td><span class="hint" style="margin:0">${escapeHtml(c.group)}</span></td>
      </tr>`).join("");
    els.caseTbody.addEventListener("change", updateSelectedCount, { once: false });
    updateSelectedCount();
  }

  function updateSelectedCount() {
    const n = checkedCaseIds().length;
    els.selectedCount.textContent = `已选 ${n} / ${catalog.length} 例`;
  }
  function setAllChecks(flag) {
    document.querySelectorAll(".case-check").forEach((cb) => { cb.checked = flag; });
    updateSelectedCount();
  }
  function checkedCaseIds() {
    return Array.from(document.querySelectorAll(".case-check:checked")).map((cb) => cb.value);
  }

  function renderFaultControls() {
    els.caseFaultSelect.innerHTML = catalog.map((c) =>
      `<option value="${c.id}">${escapeHtml(c.title)}（${c.id}）</option>`).join("");

    els.restoreFaultRows.innerHTML = dbMeta.map((d) => `
      <div class="restore-fault-row" data-db="${d.name}">
        <span class="rf-db"><span class="db-chip ${DB_CHIP_CLS[d.name]}">${escapeHtml(d.label)}</span></span>
        <select class="input rf-mode" aria-label="${escapeHtml(d.label)}恢复故障">
          <option value="normal">恢复正常</option>
          <option value="slow">恢复变慢</option>
          <option value="error">恢复报错</option>
        </select>
        <span class="rf-delay">延迟 <input type="number" class="rf-delay-input" min="0" max="60" step="0.5" value="2" disabled />s</span>
        <span></span>
      </div>`).join("");

    els.restoreFaultRows.addEventListener("change", (e) => {
      const row = e.target.closest(".restore-fault-row");
      if (!row) return;
      const mode = row.querySelector(".rf-mode").value;
      row.querySelector(".rf-delay-input").disabled = mode !== "slow";
    });
  }

  function collectFaults() {
    const caseFaults = {};
    if (els.caseFaultEnable.checked) {
      caseFaults[els.caseFaultSelect.value] = "commit_then_fail";
    }
    const restoreFaults = {};
    document.querySelectorAll(".restore-fault-row").forEach((row) => {
      const name = row.dataset.db;
      const mode = row.querySelector(".rf-mode").value;
      const delay = parseFloat(row.querySelector(".rf-delay-input").value) || 0;
      restoreFaults[name] = { mode, delay };
    });
    return { case_faults: caseFaults, restore_faults: restoreFaults };
  }

  // ------------------------------------------------------------- 启动/取消
  async function startBatch() {
    const ids = checkedCaseIds();
    if (!ids.length) {
      els.batchMeta.textContent = "⚠ 请至少勾选一个用例";
      return;
    }
    els.startBtn.disabled = true;
    els.batchMeta.textContent = "正在提交批次…";
    try {
      const data = await api("/api/batches", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ case_ids: ids, faults: collectFaults() }),
      });
      currentBatchId = data.batch_id;
      expanded.clear();
      hiddenBeforeTs = 0;
      renderBatch(data.batch);
      startPolling();
    } catch (e) {
      els.batchMeta.textContent = "❌ 启动失败：" + e.message;
      els.startBtn.disabled = false;
    }
  }

  async function cancelBatch() {
    if (!currentBatchId) return;
    els.cancelBtn.disabled = true;
    try {
      const data = await api(`/api/batches/${currentBatchId}/cancel`, { method: "POST" });
      renderBatch(data.batch);
    } catch (e) {
      els.batchMeta.textContent = "取消失败：" + e.message;
      els.cancelBtn.disabled = false;
    }
  }

  function startPolling() {
    stopPolling();
    pollTimer = setInterval(pollOnce, 900);
    pollOnce();
  }
  function stopPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  let lastBatch = null;
  async function pollOnce() {    if (!currentBatchId) return;
    try {
      const data = await api(`/api/batches/${currentBatchId}`);
      lastBatch = data.batch;
      renderBatch(lastBatch);
      if (lastBatch.status !== "running") {
        stopPolling();
        els.startBtn.disabled = false;
        els.cancelBtn.disabled = true;
      }
    } catch (e) {
      // 轮询偶发失败不打断，下一拍重试
    }
  }

  // ------------------------------------------------------------- 渲染
  function renderDbCards(batch) {
    const dbs = batch ? batch.dbs : dbMeta.map((d) => ({
      ...d, state: "ready", holder_case: null, disabled_reason: null,
      last_restore: null, checksum: null, version: null, source: "none", note: null,
      restore_count: 0,
    }));
    const concluded = !!(batch && batch.status !== "running");
    els.dbCards.innerHTML = dbs.map((d) => {
      const st = DB_STATE_META[d.state] || DB_STATE_META.ready;
      let extra = "";
      if (d.state === "disabled") {
        extra = `<div class="db-fault-line">⛔ ${escapeHtml(d.disabled_reason || "恢复失败，本批停用")}</div>`;
      } else if (d.last_restore && !concluded) {
        const lr = d.last_restore;
        extra = `<div class="db-meta-row" style="margin-top:8px">
          <span class="${lr.ok ? "restore-ok" : "restore-bad"}">${lr.ok ? "✓ 上次恢复成功" : "✗ 恢复失败"} · ${lr.duration_ms}ms${lr.injected ? "（注入:" + lr.injected + "）" : ""}</span>
          <span class="db-checksum">${lr.checksum ? "sha " + escapeHtml(lr.checksum) : ""}</span>
        </div>`;
      }
      const src = DB_SOURCE_META[d.source] || DB_SOURCE_META.unknown;
      const ver = d.version == null
        ? `<span class="src-unknown">版本未知</span>`
        : `schema_version=${escapeHtml(d.version)}`;
      const chk = d.checksum
        ? `sha256 ${escapeHtml(d.checksum)}`
        : `<span class="src-unknown">校验和未知</span>`;
      const srcBadge = `<span class="src-tag ${src.cls}" title="${escapeHtml(d.note || "")}">${src.label}</span>`;
      const noteLine = d.note ? `<div class="db-note">${escapeHtml(d.note)}</div>` : "";
      const clock = d.observed_clock ? ` · ${escapeHtml(d.observed_clock)}` : "";
      const concludedLine = (concluded && d.concluded)
        ? `<div class="db-note">结案于 ${escapeHtml(d.concluded.concluded_clock || "")} · 持有/停用状态已冻结</div>`
        : "";
      const holder = d.holder_case ? ` · 占用用例 ${escapeHtml(d.holder_case)}` : "";
      return `
      <div class="db-card ${DB_CARD_CLS[d.name] || ""}">
        <div class="db-top">
          <span class="db-emoji">${d.emoji || "🗄️"}</span>
          <div>
            <div class="db-name">${escapeHtml(d.label)} <span class="db-file">${escapeHtml(d.file)}</span></div>
          </div>
        </div>
        <div class="db-desc">${escapeHtml(d.desc || "")}</div>
        <div class="db-meta-row">
          <span class="badge ${st.cls}"><span class="b-dot"></span>${st.label}${holder}</span>
          ${srcBadge}
        </div>
        <div class="db-meta-row" style="margin-top:8px">
          <span>${ver}</span>
          <span class="db-checksum">${chk}${clock}</span>
        </div>
        ${extra}
        ${concludedLine}
        ${noteLine}
      </div>`;
    }).join("");
  }

  function renderSlots(batch) {
    els.slots.innerHTML = batch.slots.map((s) => {
      const busy = !!s.case_id;
      return `<div class="slot ${busy ? "busy" : ""}" data-slot="${s.id}">
        <span class="slot-tag">执行位 ${s.id}</span>
        <span class="slot-body">
          ${busy
            ? `<span class="slot-case">${escapeHtml(s.case_title || s.case_id)}</span>
               <span class="slot-sub">${escapeHtml((STATUS_META[s.status] || {}).label || s.status)} · 起始 ${escapeHtml(s.started_clock || "")}</span>`
            : `<span class="slot-case" style="font-weight:400;color:var(--ink-3)">空闲</span>`}
        </span>
      </div>`;
    }).join("");
  }

  function renderBatch(batch) {
    lastBatch = batch;
    renderDbCards(batch);
    renderSlots(batch);

    const p = batch.progress;
    const pct = p.total ? Math.round((p.terminal / p.total) * 100) : 0;
    els.progressBar.style.width = pct + "%";
    const statusText = batch.status === "running"
      ? `批次运行中 ${p.terminal}/${p.total}`
      : (batch.status === "cancelled" ? "批次已取消（排队用例未派发）" : "批次已结束");
    els.batchStatusText.textContent = statusText;
    const counts = Object.entries(p.counts)
      .map(([k, v]) => `${(STATUS_META[k] || { label: k }).label} ${v}`).join(" · ");
    els.batchMeta.innerHTML =
      `批次 <code>${escapeHtml(batch.id)}</code> · ${statusText} · 创建 ${escapeHtml(batch.created_clock)}` +
      (counts ? ` · <span>${escapeHtml(counts)}</span>` : "");

    const running = batch.status === "running";
    els.startBtn.disabled = running;
    els.cancelBtn.disabled = !running;

    renderRunTable(batch);
    renderEvents(batch);
  }

  function renderRunTable(batch) {
    if (!batch.cases.length) {
      els.runTbody.innerHTML = `<tr class="placeholder-row"><td colspan="9">尚未启动批次</td></tr>`;
      return;
    }
    const rows = [];
    for (const c of batch.cases) {
      const isOpen = expanded.has(c.id);
      const restoreHtml = (c.restores && c.restores.length)
        ? c.restores.map((r) => `
            <div class="restore-item ${r.ok ? "restore-ok" : "restore-bad"}" title="${escapeHtml(r.error || "")}">
              ${r.ok ? "✓" : "✗"} ${escapeHtml(dbLabel(r.db))}
              <span style="color:var(--ink-3)">${r.duration_ms}ms${r.injected && r.injected !== "normal" ? "·注入" + escapeHtml(r.injected) : ""}</span>
            </div>`).join("")
        : (c.status === "queued" ? `<span class="hint" style="margin:0">等待中</span>`
            : c.status === "blocked" || c.status === "cancelled" ? `<span class="hint" style="margin:0">未恢复</span>`
            : `<span class="hint" style="margin:0">待恢复</span>`);

      let resultCell = statusBadge(c.status);
      if (c.stop_reason) {
        resultCell += `<div class="stop-reason">⛔ ${escapeHtml(c.stop_reason)}</div>`;
      }
      if (c.summary && (c.status === "passed" || c.status === "failed" || c.status === "timeout")) {
        resultCell += `<div class="result-summary">${escapeHtml(c.summary)}</div>`;
      }
      if (c.case_fault) {
        resultCell += `<div class="result-summary" style="color:var(--amber)">⚠ 用例故障：${escapeHtml(c.case_fault)}</div>`;
      }

      rows.push(`
        <tr class="run-row ${isOpen ? "expanded" : ""}" data-case="${c.id}">
          <td class="col-seq">${c.seq}</td>
          <td>
            <div class="case-title">${escapeHtml(c.title)}</div>
            <div class="case-node">${escapeHtml(c.node)}</div>
          </td>
          <td>${dbChips(c.dbs)}</td>
          <td>${c.slot ? `<span class="badge st-queued" style="background:#f1f5f9;color:#334155">执行位 ${c.slot}</span>` : `<span class="hint" style="margin:0">—</span>`}</td>
          <td class="wait-cell">${fmtMs(c.wait_ms)}</td>
          <td class="dur-cell">${c.pytest_duration_ms == null ? "—" : fmtMs(c.pytest_duration_ms)}</td>
          <td>${resultCell}</td>
          <td class="restore-cell">${restoreHtml}</td>
          <td class="col-expand"><span class="expand-icon">▶</span></td>
        </tr>`);

      if (isOpen) {
        const out = c.output || (c.status === "queued" ? "用例尚未开跑。" : "暂无输出。");
        rows.push(`
          <tr class="detail-row">
            <td colspan="9">
              <pre class="output-pre ${c.status === "failed" || c.status === "timeout" ? "is-fail" : ""}">${escapeHtml(out)}</pre>
            </td>
          </tr>`);
      }
    }
    els.runTbody.innerHTML = rows.join("");
  }

  function onRunRowClick(e) {
    const row = e.target.closest(".run-row");
    if (!row) return;
    const id = row.dataset.case;
    if (expanded.has(id)) expanded.delete(id); else expanded.add(id);
    if (lastBatch) renderRunTable(lastBatch);
  }

  function renderEvents(batch) {
    const events = (batch && batch.events) ? batch.events.filter((ev) => ev.ts > hiddenBeforeTs) : [];
    if (!events.length) {
      els.eventLog.innerHTML = `<div class="log-placeholder">${hiddenBeforeTs ? "（事件已清空，新事件继续在此输出）" : "批次事件将在此实时输出…"}</div>`;
      return;
    }
    const nearBottom = els.eventLog.scrollHeight - els.eventLog.scrollTop - els.eventLog.clientHeight < 80;
    els.eventLog.innerHTML = events.map((ev) => `
      <div class="log-line level-${ev.level}" data-ts="${ev.ts}">
        <span class="log-clock">${escapeHtml(ev.clock || "")}</span>
        <span class="log-msg">${escapeHtml(ev.message)}</span>
      </div>`).join("");
    if (nearBottom) els.eventLog.scrollTop = els.eventLog.scrollHeight;
  }

  // 供清空按钮在无批次时调用
  init().catch((err) => {
    els.healthText.textContent = "初始化失败：" + err.message;
  });
})();
