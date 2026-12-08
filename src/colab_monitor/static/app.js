(() => {
  "use strict";

  const STATUS_META = {
    AVAILABLE: { label: "有空闲 (可用)", cls: "status-avail", cardCls: "card-avail" },
    AVAILABLE_AFTER_TIMEOUT: { label: "延迟分配成功", cls: "status-avail", cardCls: "card-avail" },
    PROBING: { label: "正在探测...", cls: "status-probing", cardCls: "card-probing" },
    UNAVAILABLE_503: { label: "暂无余量 (503)", cls: "status-503", cardCls: "" },
    TIMEOUT: { label: "排队超时", cls: "status-timeout", cardCls: "" },
    LIMIT_412: { label: "并发受限 (412)", cls: "status-412", cardCls: "" },
    REJECTED_400: { label: "账号未授权 (400)", cls: "status-503", cardCls: "" },
    AUTH_ERROR: { label: "需重新登录", cls: "status-503", cardCls: "" },
    ERROR: { label: "请求异常", cls: "status-timeout", cardCls: "" },
    UNKNOWN: { label: "尚未探测", cls: "status-idle", cardCls: "" },
  };

  let latestState = null;
  let pollTimer = null;
  let selectedTargets = new Set(["H100", "A100", "G4"]);
  let lastAcquiredAt = "";
  let confirmResolver = null;

  const els = {
    liveClock: document.getElementById("live-clock"),
    lastSync: document.getElementById("last-sync"),
    platformBadge: document.getElementById("platform-badge"),
    accountChip: document.getElementById("account-chip"),
    accountEmail: document.getElementById("account-email"),
    btnAuthLogin: document.getElementById("btn-auth-login"),
    btnAuthLogout: document.getElementById("btn-auth-logout"),
    authPromptBanner: document.getElementById("auth-prompt-banner"),
    btnBannerLogin: document.getElementById("btn-banner-login"),
    globalStatusPill: document.getElementById("global-status-pill"),
    globalStatusText: document.getElementById("global-status-text"),
    btnRefresh: document.getElementById("btn-refresh"),
    btnProbeRound: document.getElementById("btn-probe-round"),
    btnToggleMonitor: document.getElementById("btn-toggle-monitor"),
    errorBanner: document.getElementById("error-banner"),
    acquiredBanner: document.getElementById("acquired-banner"),
    acqTarget: document.getElementById("acq-target"),
    acqId: document.getElementById("acq-id"),
    acqMeta: document.getElementById("acq-meta"),
    acqExecCmd: document.getElementById("acq-exec-cmd"),
    acqStopCmd: document.getElementById("acq-stop-cmd"),
    btnAcqOpenUrl: document.getElementById("btn-acq-open-url"),
    btnReleaseAcquired: document.getElementById("btn-release-acquired"),
    kpiBalance: document.getElementById("kpi-balance"),
    kpiRate: document.getElementById("kpi-rate"),
    kpiSessions: document.getElementById("kpi-sessions"),
    kpiMonitor: document.getElementById("kpi-monitor"),
    kpiCountdown: document.getElementById("kpi-countdown"),
    cardsGrid: document.getElementById("cards-grid"),
    btnSelectHigh: document.getElementById("btn-select-high"),
    btnSelectAll: document.getElementById("btn-select-all"),
    csvPathLabel: document.getElementById("csv-path-label"),
    heatmapEmptyNote: document.getElementById("heatmap-empty-note"),
    heatmapTable: document.getElementById("heatmap-table"),
    cfgMode: document.getElementById("cfg-mode"),
    cfgInterval: document.getElementById("cfg-interval"),
    cfgTimeout: document.getElementById("cfg-timeout"),
    cfgMinCu: document.getElementById("cfg-min-cu"),
    cfgHighMem: document.getElementById("cfg-high-mem"),
    cfgNotify: document.getElementById("cfg-notify"),
    sessionsList: document.getElementById("sessions-list"),
    historyFilter: document.getElementById("history-filter"),
    historyTbody: document.getElementById("history-tbody"),
    tooltip: document.getElementById("heatmap-tooltip"),
    authModal: document.getElementById("auth-modal"),
    btnAuthModalClose: document.getElementById("btn-auth-modal-close"),
    btnOauthOpen: document.getElementById("btn-oauth-open"),
    btnOauthCopy: document.getElementById("btn-oauth-copy"),
    oauthUrlInput: document.getElementById("oauth-url-input"),
    oauthCodeInput: document.getElementById("oauth-code-input"),
    oauthModalError: document.getElementById("oauth-modal-error"),
    btnOauthCancel: document.getElementById("btn-oauth-cancel"),
    btnOauthSubmit: document.getElementById("btn-oauth-submit"),
    confirmModal: document.getElementById("confirm-modal"),
    confirmModalTitle: document.getElementById("confirm-modal-title"),
    confirmModalMessage: document.getElementById("confirm-modal-message"),
    btnConfirmCancel: document.getElementById("btn-confirm-cancel"),
    btnConfirmOk: document.getElementById("btn-confirm-ok"),
  };

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatShortTime(isoStr) {
    if (!isoStr) return "--";
    const tIdx = isoStr.indexOf("T");
    return tIdx >= 0 ? isoStr.slice(tIdx + 1, tIdx + 9) : isoStr;
  }

  function showConfirm(title, message, okClass = "btn-primary") {
    els.confirmModalTitle.textContent = title;
    els.confirmModalMessage.textContent = message;
    els.btnConfirmOk.className = `btn ${okClass}`;
    els.confirmModal.classList.remove("hidden");
    return new Promise((resolve) => {
      confirmResolver = resolve;
    });
  }

  function closeConfirm(result) {
    els.confirmModal.classList.add("hidden");
    if (confirmResolver) {
      const fn = confirmResolver;
      confirmResolver = null;
      fn(result);
    }
  }

  els.btnConfirmCancel.addEventListener("click", () => closeConfirm(false));
  els.btnConfirmOk.addEventListener("click", () => closeConfirm(true));
  els.confirmModal.addEventListener("click", (ev) => {
    if (ev.target === els.confirmModal) closeConfirm(false);
  });

  function playHitTone() {
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(880, ctx.currentTime);
      osc.frequency.exponentialRampToValueAtTime(1320, ctx.currentTime + 0.16);
      gain.gain.setValueAtTime(0.08, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.4);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.4);
    } catch (_err) {
      // Ignore if audio is blocked prior to gesture.
    }
  }

  function maybeNotifyBrowser(acq) {
    if (!acq || !els.cfgNotify.checked) return;
    if (acq.acquired_at && acq.acquired_at === lastAcquiredAt) return;
    lastAcquiredAt = acq.acquired_at || "";
    playHitTone();
    if ("Notification" in window && Notification.permission === "granted") {
      new Notification(`Colab ${acq.target} 已抢占成功`, {
        body: `实例 ${acq.identifier} 已就绪并保留运行`,
      });
    }
  }

  async function apiRequest(url, method = "GET", body = null) {
    const opts = { method, headers: {} };
    if (body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(url, opts);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  async function openExternalUrl(url) {
    if (!url) return;
    try {
      const res = await apiRequest("/api/open-url", "POST", { url });
      if (!res.opened) {
        window.open(url, "_blank", "noopener,noreferrer");
      }
    } catch (err) {
      showError(err.message);
    }
  }

  function showError(msg) {
    if (!msg) {
      els.errorBanner.classList.add("hidden");
      els.errorBanner.textContent = "";
      return;
    }
    els.errorBanner.textContent = msg;
    els.errorBanner.classList.remove("hidden");
  }

  function openAuthModal() {
    els.oauthModalError.classList.add("hidden");
    els.oauthModalError.textContent = "";
    els.oauthCodeInput.value = "";
    els.authModal.classList.remove("hidden");
  }

  function closeAuthModal() {
    els.authModal.classList.add("hidden");
  }

  function updateClockAndCountdown() {
    const now = new Date();
    els.liveClock.textContent = now.toLocaleTimeString("zh-CN", { hour12: false });

    if (!latestState) return;
    const mon = latestState.monitor || {};
    if (mon.busy) {
      els.kpiCountdown.textContent = mon.current_target
        ? `正在尝试分配 ${mon.current_target}...`
        : "正在同步账户状态...";
    } else if (mon.running && mon.next_run_at) {
      const targetMs = Date.parse(mon.next_run_at);
      const diffSec = Math.max(0, Math.round((targetMs - Date.now()) / 1000));
      els.kpiCountdown.textContent = `第 ${mon.round || 1} 轮已完成 · 距下次探测还有 ${diffSec} 秒`;
    } else if (mon.running) {
      els.kpiCountdown.textContent = `第 ${mon.round || 1} 轮监控调度中...`;
    } else {
      els.kpiCountdown.textContent = "点击“开始自动监控”或单卡“测空闲”";
    }
  }

  function renderHeaderAndKpis(state) {
    const acc = state.account || {};
    const auth = state.auth || {};
    const mon = state.monitor || {};
    const plat = state.platform || {};

    if (plat.version) {
      els.platformBadge.textContent = `v${plat.version}${plat.os ? ` · ${plat.os}` : ""}`;
    }

    const isAuthed = Boolean(auth.authenticated);
    if (isAuthed) {
      els.accountEmail.textContent = auth.email || "Google 已授权";
      els.accountChip.classList.remove("hidden");
      els.btnAuthLogout.classList.remove("hidden");
      els.btnAuthLogin.classList.add("hidden");
      els.authPromptBanner.classList.add("hidden");
    } else {
      els.accountChip.classList.add("hidden");
      els.btnAuthLogout.classList.add("hidden");
      els.btnAuthLogin.classList.remove("hidden");
      els.authPromptBanner.classList.remove("hidden");
    }

    els.lastSync.textContent = acc.last_checked ? formatShortTime(acc.last_checked) : "尚未同步";
    els.kpiBalance.textContent =
      acc.balance_cu !== null && acc.balance_cu !== undefined
        ? Number(acc.balance_cu).toFixed(2)
        : "--";
    els.kpiRate.textContent =
      acc.usage_rate !== null && acc.usage_rate !== undefined
        ? Number(acc.usage_rate).toFixed(2)
        : "--";
    els.kpiSessions.textContent =
      acc.active_sessions !== null && acc.active_sessions !== undefined
        ? String(acc.active_sessions)
        : String((state.sessions || []).length);

    if (mon.busy) {
      els.globalStatusPill.className = "status-pill status-probing";
      els.globalStatusText.textContent = mon.current_target
        ? `正在探测 ${mon.current_target}`
        : "探测中";
      els.kpiMonitor.textContent = `探测中 (${mon.mode})`;
    } else if (mon.running) {
      els.globalStatusPill.className = "status-pill status-avail";
      els.globalStatusText.textContent = `自动监控中 (${mon.mode})`;
      els.kpiMonitor.textContent = `监控中 · 第 ${mon.round} 轮`;
    } else if (mon.acquired_runtime) {
      els.globalStatusPill.className = "status-pill status-avail";
      els.globalStatusText.textContent = `已抢到 ${mon.acquired_runtime.target}`;
      els.kpiMonitor.textContent = `已抢占 ${mon.acquired_runtime.target}`;
    } else {
      els.globalStatusPill.className = "status-pill status-idle";
      els.globalStatusText.textContent = "空闲待命";
      els.kpiMonitor.textContent = "空闲待命";
    }

    if (mon.running) {
      els.btnToggleMonitor.textContent = "停止监控";
      els.btnToggleMonitor.classList.add("is-running");
    } else {
      els.btnToggleMonitor.textContent = "开始自动监控";
      els.btnToggleMonitor.classList.remove("is-running");
    }

    els.btnProbeRound.disabled = Boolean(!isAuthed || mon.busy || mon.running);
    els.btnToggleMonitor.disabled = Boolean((!isAuthed && !mon.running) || (!mon.running && mon.busy));

    const errText = mon.last_error || acc.error || "";
    showError(errText);

    const acq = mon.acquired_runtime;
    if (acq) {
      els.acquiredBanner.classList.remove("hidden");
      els.acqTarget.textContent = acq.target;
      els.acqId.textContent = acq.identifier;
      els.acqMeta.textContent = `抢占时间：${acq.acquired_at || "--"} · 状态：运行中（已为你保留）`;
      els.acqExecCmd.textContent = `colab exec -s ${acq.identifier} -f your_script.py`;
      els.acqStopCmd.textContent = `colab stop -s ${acq.identifier}`;
      els.btnReleaseAcquired.dataset.identifier = acq.identifier;
      if (acq.url) {
        els.btnAcqOpenUrl.dataset.url = acq.url;
        els.btnAcqOpenUrl.classList.remove("hidden");
      } else {
        els.btnAcqOpenUrl.classList.add("hidden");
      }
      maybeNotifyBrowser(acq);
    } else {
      els.acquiredBanner.classList.add("hidden");
    }
    updateClockAndCountdown();
  }

  function renderCards(state) {
    const mon = state.monitor || {};
    const auth = state.auth || {};
    const disableActions = Boolean(!auth.authenticated || mon.busy || mon.running);
    const cards = state.cards || [];

    els.cardsGrid.innerHTML = cards
      .map((card) => {
        const effectiveStatus = card.probing ? "PROBING" : card.latest_status || "UNKNOWN";
        const meta = STATUS_META[effectiveStatus] || STATUS_META.ERROR;
        const checked = selectedTargets.has(card.id) ? "checked" : "";
        const hitText =
          card.attempts > 0
            ? `${card.available_hits}/${card.attempts} (${card.hit_rate}%)`
            : "0/0";
        const durText =
          card.latest_duration_sec !== null && card.latest_duration_sec !== undefined
            ? `${card.latest_duration_sec}s`
            : "--";
        const timeText = formatShortTime(card.latest_timestamp);
        const activeTag =
          card.active_on_account > 0
            ? `<span class="kind-badge">运行中 x${card.active_on_account}</span>`
            : "";
        const eligTag =
          card.eligible === false
            ? `<span class="kind-badge kind-warn">当前账号未授权</span>`
            : "";

        return `
          <article class="accel-card ${meta.cardCls}">
            <div class="card-top">
              <div class="card-title-wrap">
                <input type="checkbox" class="target-check" data-target="${escapeHtml(card.id)}" ${checked} title="加入自动轮询列表" />
                <span class="card-title">${escapeHtml(card.id)}</span>
                <span class="kind-badge ${card.kind === "TPU" ? "kind-tpu" : ""}">${escapeHtml(card.kind)}</span>
                ${activeTag}
                ${eligTag}
              </div>
              <span class="status-pill ${meta.cls}">
                <span class="dot"></span>
                <span>${escapeHtml(meta.label)}</span>
              </span>
            </div>
            <div class="card-specs">${escapeHtml(card.vram)} · ${escapeHtml(card.note)}</div>
            <div class="card-meta">
              <div>最近探测：<strong>${escapeHtml(timeText)}</strong></div>
              <div>最近耗时：<strong>${escapeHtml(durText)}</strong></div>
              <div>历史命中：<strong>${escapeHtml(hitText)}</strong></div>
              <div>规格策略：<strong>${card.multi_shape ? "支持 High-RAM" : "单规格"}</strong></div>
            </div>
            <div class="card-actions">
              <button class="btn btn-secondary btn-sm btn-card-probe" type="button" data-target="${escapeHtml(card.id)}" ${disableActions ? "disabled" : ""}>测空闲</button>
              <button class="btn btn-primary btn-sm btn-card-grab" type="button" data-target="${escapeHtml(card.id)}" ${disableActions ? "disabled" : ""}>抢一张</button>
            </div>
          </article>
        `;
      })
      .join("");
  }

  function heatmapClass(cell) {
    if (!cell || cell.attempts === 0) return "hm-empty";
    if (cell.available === 0) return "hm-zero";
    if (cell.rate < 25) return "hm-low";
    if (cell.rate <= 60) return "hm-mid";
    return "hm-high";
  }

  function renderHeatmap(state) {
    const heatmap = state.heatmap || {};
    const localHour = Number(state.local_hour);
    const cards = state.cards || [];
    const totalAttempts = cards.reduce((acc, c) => acc + (c.attempts || 0), 0);

    els.csvPathLabel.textContent = state.log_file || "colab_availability.csv";
    if (totalAttempts === 0) {
      els.heatmapEmptyNote.classList.remove("hidden");
    } else {
      els.heatmapEmptyNote.classList.add("hidden");
    }

    let thead = "<thead><tr><th>型号 \\ 时段</th>";
    for (let h = 0; h < 24; h += 1) {
      const hh = String(h).padStart(2, "0");
      const nowCls = h === localHour ? "col-now" : "";
      thead += `<th class="${nowCls}">${hh}</th>`;
    }
    thead += "</tr></thead>";

    let tbody = "<tbody>";
    for (const card of cards) {
      const cells = heatmap[card.id] || [];
      tbody += `<tr><td class="heatmap-row-label">${escapeHtml(card.id)}</td>`;
      for (let h = 0; h < 24; h += 1) {
        const cell = cells[h] || { hour: h, attempts: 0, available: 0, rate: null, avg_duration: null };
        const cls = heatmapClass(cell);
        const nowCls = h === localHour ? "col-now" : "";
        const text = cell.attempts > 0 ? `${Math.round(cell.rate || 0)}%` : "·";
        tbody += `<td class="hm-cell ${cls} ${nowCls}" data-target="${escapeHtml(card.id)}" data-hour="${h}" data-attempts="${cell.attempts}" data-available="${cell.available}" data-rate="${cell.rate ?? ""}" data-avg="${cell.avg_duration ?? ""}">${text}</td>`;
      }
      tbody += "</tr>";
    }
    tbody += "</tbody>";

    els.heatmapTable.innerHTML = thead + tbody;
  }

  function renderSessions(state) {
    const sessions = state.sessions || [];
    if (sessions.length === 0) {
      els.sessionsList.innerHTML = `<div class="empty-note">当前账号没有活跃的云端会话。</div>`;
      return;
    }

    els.sessionsList.innerHTML = sessions
      .map((s) => {
        const label = s.name && s.name !== "?" ? `[${s.name}]` : "[云端会话]";
        const regionBadge = s.region ? `<span class="kind-badge">${escapeHtml(s.region)}</span>` : "";
        const openBtn = s.browser_url
          ? `<button class="btn btn-secondary btn-sm btn-open-session" type="button" data-url="${escapeHtml(s.browser_url)}">打开</button>`
          : "";
        return `
          <div class="session-item">
            <div class="session-main">
              <div class="session-title">
                <span>${escapeHtml(label)}</span>
                <span class="kind-badge ${s.variant === "TPU" ? "kind-tpu" : ""}">${escapeHtml(s.hardware)}</span>
                <span>${escapeHtml(s.shape)}</span>
                ${regionBadge}
              </div>
              <div class="session-sub">${escapeHtml(s.endpoint)}</div>
            </div>
            <div class="session-actions">
              ${openBtn}
              <button class="btn btn-danger btn-sm btn-stop-session" type="button" data-id="${escapeHtml(s.endpoint)}">释放</button>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function renderHistory(state) {
    const filter = els.historyFilter.value || "ALL";
    const rows = (state.history || []).filter((r) => filter === "ALL" || r.target === filter);
    if (rows.length === 0) {
      els.historyTbody.innerHTML = `<tr><td colspan="6" style="color: var(--text-muted); text-align: center; padding: 20px;">暂无符合条件的探测记录</td></tr>`;
      return;
    }

    els.historyTbody.innerHTML = rows
      .map((r) => {
        const meta = STATUS_META[r.status] || STATUS_META.ERROR;
        const dur = r.duration_sec !== null && r.duration_sec !== undefined ? `${r.duration_sec}s` : "--";
        return `
          <tr>
            <td><code>${escapeHtml(formatShortTime(r.timestamp))}</code></td>
            <td><strong>${escapeHtml(r.target)}</strong></td>
            <td>${escapeHtml(r.mode || "--")}</td>
            <td><span class="status-pill ${meta.cls}"><span class="dot"></span><span>${escapeHtml(meta.label)}</span></span></td>
            <td>${escapeHtml(dur)}</td>
            <td class="detail-cell">${escapeHtml(r.detail || r.session_or_endpoint || "--")}</td>
          </tr>
        `;
      })
      .join("");
  }

  function renderAll(state) {
    latestState = state;
    renderHeaderAndKpis(state);
    renderCards(state);
    renderHeatmap(state);
    renderSessions(state);
    renderHistory(state);
    schedulePoll();
  }

  function schedulePoll() {
    if (pollTimer) clearTimeout(pollTimer);
    const mon = (latestState && latestState.monitor) || {};
    const delayMs = mon.busy || mon.running ? 2000 : 5000;
    pollTimer = setTimeout(fetchState, delayMs);
  }

  async function fetchState() {
    try {
      const state = await apiRequest("/api/state");
      renderAll(state);
    } catch (err) {
      showError(`无法连接本地监控服务: ${err.message}`);
      schedulePoll();
    }
  }

  function getSelectedTargetsList() {
    const order = (latestState && latestState.cards ? latestState.cards : []).map((c) => c.id);
    const ordered = order.filter((id) => selectedTargets.has(id));
    return ordered.length > 0 ? ordered : Array.from(selectedTargets);
  }

  function readConfigPayload() {
    const targets = getSelectedTargetsList();
    if (targets.length === 0) {
      throw new Error("请至少勾选 1 个需要监控的 GPU / TPU 型号。");
    }
    return {
      targets,
      mode: els.cfgMode.value,
      interval: Number(els.cfgInterval.value || 300),
      timeout: Number(els.cfgTimeout.value || 45),
      min_cu: Number(els.cfgMinCu.value || 10),
      high_mem: Boolean(els.cfgHighMem.checked),
      notify: Boolean(els.cfgNotify.checked),
    };
  }

  function requestBrowserNotificationPermission() {
    if (els.cfgNotify.checked && "Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().catch(() => {});
    }
  }

  els.btnAuthLogin.addEventListener("click", openAuthModal);
  els.btnBannerLogin.addEventListener("click", openAuthModal);
  els.btnAuthModalClose.addEventListener("click", closeAuthModal);
  els.btnOauthCancel.addEventListener("click", closeAuthModal);

  els.btnOauthOpen.addEventListener("click", async () => {
    els.oauthModalError.classList.add("hidden");
    els.btnOauthOpen.disabled = true;
    try {
      const res = await apiRequest("/api/auth/start", "POST", { open_browser: true });
      if (res.auth_url) {
        els.oauthUrlInput.value = res.auth_url;
        els.oauthUrlInput.classList.remove("hidden");
        els.btnOauthCopy.classList.remove("hidden");
      }
    } catch (err) {
      els.oauthModalError.textContent = err.message;
      els.oauthModalError.classList.remove("hidden");
    } finally {
      els.btnOauthOpen.disabled = false;
    }
  });

  els.btnOauthCopy.addEventListener("click", async () => {
    if (!els.oauthUrlInput.value) return;
    try {
      await navigator.clipboard.writeText(els.oauthUrlInput.value);
      els.btnOauthCopy.textContent = "已复制";
      setTimeout(() => {
        els.btnOauthCopy.textContent = "复制链接";
      }, 1500);
    } catch (_err) {
      els.oauthUrlInput.select();
    }
  });

  els.btnOauthSubmit.addEventListener("click", async () => {
    const code = els.oauthCodeInput.value.trim();
    if (!code) {
      els.oauthModalError.textContent = "请先粘贴 Google 授权页显示的授权码。";
      els.oauthModalError.classList.remove("hidden");
      return;
    }
    els.oauthModalError.classList.add("hidden");
    els.btnOauthSubmit.disabled = true;
    els.btnOauthSubmit.textContent = "验证中...";
    try {
      const res = await apiRequest("/api/auth/complete", "POST", { code });
      closeAuthModal();
      if (res.state) renderAll(res.state);
    } catch (err) {
      els.oauthModalError.textContent = err.message;
      els.oauthModalError.classList.remove("hidden");
    } finally {
      els.btnOauthSubmit.disabled = false;
      els.btnOauthSubmit.textContent = "确认登录";
    }
  });

  els.btnAuthLogout.addEventListener("click", async () => {
    const ok = await showConfirm("退出 Google 登录", "确认清除本地保存的 Google 登录凭证吗？", "btn-danger");
    if (!ok) return;
    try {
      const res = await apiRequest("/api/auth/logout", "POST", {});
      if (res.state) renderAll(res.state);
    } catch (err) {
      showError(err.message);
    }
  });

  els.btnRefresh.addEventListener("click", async () => {
    els.btnRefresh.disabled = true;
    try {
      const state = await apiRequest("/api/refresh", "POST", {});
      renderAll(state);
    } catch (err) {
      showError(err.message);
    } finally {
      els.btnRefresh.disabled = false;
    }
  });

  els.btnProbeRound.addEventListener("click", async () => {
    try {
      const cfg = readConfigPayload();
      requestBrowserNotificationPermission();
      const state = await apiRequest("/api/probe", "POST", {
        targets: cfg.targets,
        mode: cfg.mode,
        timeout: cfg.timeout,
        high_mem: cfg.high_mem,
        notify: cfg.notify,
      });
      renderAll(state);
    } catch (err) {
      showError(err.message);
    }
  });

  els.btnToggleMonitor.addEventListener("click", async () => {
    const mon = (latestState && latestState.monitor) || {};
    try {
      if (mon.running) {
        const state = await apiRequest("/api/monitor/stop", "POST", {});
        renderAll(state);
      } else {
        const cfg = readConfigPayload();
        requestBrowserNotificationPermission();
        const state = await apiRequest("/api/monitor/start", "POST", cfg);
        renderAll(state);
      }
    } catch (err) {
      showError(err.message);
    }
  });

  els.btnSelectHigh.addEventListener("click", () => {
    selectedTargets = new Set(["H100", "A100", "G4"]);
    if (latestState) renderCards(latestState);
  });

  els.btnSelectAll.addEventListener("click", () => {
    const all = (latestState && latestState.cards ? latestState.cards : []).map((c) => c.id);
    selectedTargets = new Set(all.length > 0 ? all : ["H100", "A100", "G4", "L4", "T4", "V6E1", "V5E1"]);
    if (latestState) renderCards(latestState);
  });

  els.cardsGrid.addEventListener("change", (ev) => {
    const chk = ev.target.closest(".target-check");
    if (!chk) return;
    const tid = chk.dataset.target;
    if (chk.checked) selectedTargets.add(tid);
    else selectedTargets.delete(tid);
  });

  els.cardsGrid.addEventListener("click", async (ev) => {
    const probeBtn = ev.target.closest(".btn-card-probe");
    const grabBtn = ev.target.closest(".btn-card-grab");
    if (!probeBtn && !grabBtn) return;

    const btn = probeBtn || grabBtn;
    const target = btn.dataset.target;
    const mode = grabBtn ? "grab" : "probe";
    if (mode === "grab") {
      const ok = await showConfirm(
        `抢占 ${target}`,
        `确认要尝试抢占 1 台 ${target} 并保留运行吗？分配成功后会开始消耗算力点。`
      );
      if (!ok) return;
    }

    try {
      requestBrowserNotificationPermission();
      const state = await apiRequest("/api/probe", "POST", {
        targets: [target],
        mode,
        timeout: Number(els.cfgTimeout.value || 45),
        high_mem: Boolean(els.cfgHighMem.checked),
        notify: Boolean(els.cfgNotify.checked),
      });
      renderAll(state);
    } catch (err) {
      showError(err.message);
    }
  });

  async function handleStopSession(identifier) {
    if (!identifier) return;
    const ok = await showConfirm("释放云端实例", `确认停止并释放实例 ${identifier} 吗？`, "btn-danger");
    if (!ok) return;
    try {
      const res = await apiRequest("/api/session/stop", "POST", { identifier });
      if (!res.ok) {
        showError(`释放失败: ${res.output || "未知错误"}`);
      }
      if (res.state) renderAll(res.state);
    } catch (err) {
      showError(err.message);
    }
  }

  els.sessionsList.addEventListener("click", (ev) => {
    const openBtn = ev.target.closest(".btn-open-session");
    if (openBtn) {
      openExternalUrl(openBtn.dataset.url);
      return;
    }
    const stopBtn = ev.target.closest(".btn-stop-session");
    if (stopBtn) {
      handleStopSession(stopBtn.dataset.id);
    }
  });

  els.btnAcqOpenUrl.addEventListener("click", () => {
    openExternalUrl(els.btnAcqOpenUrl.dataset.url);
  });

  els.btnReleaseAcquired.addEventListener("click", () => {
    handleStopSession(els.btnReleaseAcquired.dataset.identifier);
  });

  els.historyFilter.addEventListener("change", () => {
    if (latestState) renderHistory(latestState);
  });

  els.heatmapTable.addEventListener("mousemove", (ev) => {
    const cell = ev.target.closest(".hm-cell");
    if (!cell) {
      els.tooltip.classList.add("hidden");
      return;
    }
    const hh = String(cell.dataset.hour).padStart(2, "0");
    const target = cell.dataset.target;
    const attempts = Number(cell.dataset.attempts || 0);
    const avail = Number(cell.dataset.available || 0);
    const rate = cell.dataset.rate;
    const avg = cell.dataset.avg;

    els.tooltip.innerHTML =
      attempts > 0
        ? `<strong>${escapeHtml(target)} · ${hh}:00-${hh}:59</strong><br/>命中：${avail}/${attempts} (${escapeHtml(rate)}%)<br/>平均耗时：${escapeHtml(avg || "--")}s`
        : `<strong>${escapeHtml(target)} · ${hh}:00-${hh}:59</strong><br/>暂无探测数据`;
    els.tooltip.style.left = `${Math.min(window.innerWidth - 270, ev.clientX + 14)}px`;
    els.tooltip.style.top = `${Math.min(window.innerHeight - 90, ev.clientY + 14)}px`;
    els.tooltip.classList.remove("hidden");
  });

  els.heatmapTable.addEventListener("mouseleave", () => {
    els.tooltip.classList.add("hidden");
  });

  setInterval(updateClockAndCountdown, 1000);
  updateClockAndCountdown();
  fetchState();
})();
