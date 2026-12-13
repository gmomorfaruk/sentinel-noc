(() => {
  const state = {
    panels: [],
    alerts: [],
    settings: null,
    activeTab: "active",
    audioArmed: false,
    muted: localStorage.getItem("noc_muted") === "true",
    volume: Number(localStorage.getItem("noc_volume") || 75),
    audioCtx: null,
    sirenInterval: null,
    swReg: null,
    deferredInstallPrompt: null,
    pushSubscribed: false,
  };

  // --- DOM Refs ---
  const $ = (id) => document.getElementById(id);

  // --- Sound Engine (Web Audio API) ---
  function ensureAudioContext() {
    if (!state.audioCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (Ctx) state.audioCtx = new Ctx();
    }
    if (state.audioCtx && state.audioCtx.state === "suspended") {
      state.audioCtx.resume().catch(() => {});
    }
    if (state.audioCtx && state.audioCtx.state === "running") {
      state.audioArmed = true;
    }
    updateSoundUI();
    return state.audioCtx;
  }

  function armAudioAndNotifications() {
    ensureAudioContext();
    state.audioArmed = true;
    updateSoundUI();
    if ("Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().catch(() => {});
    }
    playChime("info");
    showToast("Alert sounds armed and ready.", "success");
  }

  function updateSoundUI() {
    const armBtn = $("armAudioBtn");
    if (state.audioArmed) {
      armBtn.textContent = "Sound Armed";
      armBtn.className = "btn btn-success btn-sm";
    } else {
      armBtn.textContent = "Enable Sound";
      armBtn.className = "btn btn-warning btn-sm";
    }

    const muteBtn = $("muteBtn");
    muteBtn.textContent = state.muted ? "Unmute" : "Mute";
    muteBtn.className = state.muted ? "btn btn-danger btn-sm" : "btn btn-ghost btn-sm";
    $("volumeSlider").value = String(state.volume);
  }

  function playTone(freq, startOffset, duration, type = "sawtooth", gainPeak = 0.25) {
    if (state.muted || state.volume <= 0) return;
    const ctx = ensureAudioContext();
    if (!ctx) return;

    const now = ctx.currentTime + startOffset;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    const scaledGain = gainPeak * (state.volume / 100);

    osc.type = type;
    osc.frequency.setValueAtTime(freq, now);

    gain.gain.setValueAtTime(0.0001, now);
    gain.gain.exponentialRampToValueAtTime(Math.max(0.001, scaledGain), now + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + duration);

    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(now);
    osc.stop(now + duration + 0.03);
  }

  function playCriticalSiren() {
    if (state.muted) return;
    // Urgent 3-pulse dual-tone NOC siren
    playTone(880, 0.0, 0.2, "sawtooth", 0.32);
    playTone(660, 0.22, 0.2, "sawtooth", 0.32);
    playTone(880, 0.44, 0.22, "sawtooth", 0.34);
    playTone(987, 0.7, 0.28, "triangle", 0.3);
  }

  function playChime(kind) {
    if (state.muted) return;
    if (kind === "warning") {
      playTone(587.33, 0.0, 0.16, "triangle", 0.24);
      playTone(440.0, 0.18, 0.24, "triangle", 0.24);
    } else if (kind === "resolved") {
      playTone(440.0, 0.0, 0.12, "sine", 0.18);
      playTone(554.37, 0.12, 0.12, "sine", 0.18);
      playTone(659.25, 0.24, 0.2, "sine", 0.2);
    } else {
      playTone(660, 0.0, 0.12, "sine", 0.18);
    }
  }

  function syncCriticalSirenLoop() {
    const openCriticals = state.alerts.filter(
      (a) => a.state === "open" && a.severity === "critical"
    );
    const banner = $("criticalBanner");

    if (openCriticals.length > 0) {
      banner.classList.remove("hidden");
      $("criticalBannerTitle").textContent = `${openCriticals.length} CRITICAL ALERT${
        openCriticals.length > 1 ? "S" : ""
      } ACTIVE`;
      $("criticalBannerDetail").textContent = openCriticals
        .slice(0, 2)
        .map((a) => a.title)
        .join(" | ");
      $("sirenStatusLabel").textContent = state.muted ? "MUTED" : "SIREN LOOPING";

      if (!state.sirenInterval && !state.muted) {
        state.sirenInterval = setInterval(() => {
          const stillOpen = state.alerts.some(
            (a) => a.state === "open" && a.severity === "critical"
          );
          if (!stillOpen || state.muted) {
            clearInterval(state.sirenInterval);
            state.sirenInterval = null;
            return;
          }
          playCriticalSiren();
        }, 4500);
      }
    } else {
      banner.classList.add("hidden");
      if (state.sirenInterval) {
        clearInterval(state.sirenInterval);
        state.sirenInterval = null;
      }
    }
  }

  function sendDesktopNotification(alert) {
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    try {
      new Notification(`[${alert.severity.toUpperCase()}] ${alert.title}`, {
        body: alert.message || alert.panel_name,
        tag: alert.dedup_key,
      });
    } catch (_) {}
  }

  // --- PWA & Background Web Push ---
  function urlBase64ToUint8Array(base64String) {
    const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
    const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
    const rawData = atob(base64);
    const outputArray = new Uint8Array(rawData.length);
    for (let i = 0; i < rawData.length; ++i) {
      outputArray[i] = rawData.charCodeAt(i);
    }
    return outputArray;
  }

  function updatePushButtonUI() {
    const btn = $("mobilePushBtn");
    if (!btn) return;
    if (state.pushSubscribed) {
      btn.textContent = "Mobile Push On";
      btn.className = "btn btn-success btn-sm";
    } else {
      btn.textContent = "Mobile Push";
      btn.className = "btn btn-secondary btn-sm";
    }
  }

  async function initPWA() {
    window.addEventListener("beforeinstallprompt", (e) => {
      e.preventDefault();
      state.deferredInstallPrompt = e;
      $("installAppBtn").classList.remove("hidden");
    });
    window.addEventListener("appinstalled", () => {
      state.deferredInstallPrompt = null;
      $("installAppBtn").classList.add("hidden");
      showToast("SentinelNOC installed on this device.", "success");
    });

    if ("serviceWorker" in navigator) {
      try {
        state.swReg = await navigator.serviceWorker.register("/sw.js");
        if (state.swReg.pushManager) {
          const existing = await state.swReg.pushManager.getSubscription();
          state.pushSubscribed = Boolean(existing);
          updatePushButtonUI();
        }
      } catch (_) {}
    }
  }

  async function toggleMobilePush() {
    if (!window.isSecureContext) {
      showToast(
        "Web Push requires HTTPS (or localhost). For remote phones over HTTP, use Telegram or ntfy in Settings.",
        "warning"
      );
      return;
    }
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      showToast("This browser does not support Web Push. Use Telegram or ntfy in Settings.", "warning");
      return;
    }
    try {
      const reg = state.swReg || (await navigator.serviceWorker.register("/sw.js"));
      state.swReg = reg;
      const existing = await reg.pushManager.getSubscription();
      if (existing) {
        await api(`/api/push/subscribe?endpoint=${encodeURIComponent(existing.endpoint)}`, {
          method: "DELETE",
        });
        await existing.unsubscribe();
        state.pushSubscribed = false;
        updatePushButtonUI();
        showToast("Mobile Push disabled for this device.", "info");
        return;
      }

      const perm = await Notification.requestPermission();
      if (perm !== "granted") {
        showToast("Notification permission denied by browser.", "warning");
        return;
      }

      const { public_key } = await api("/api/push/public-key");
      const sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(public_key),
      });
      await api("/api/push/subscribe", {
        method: "POST",
        body: JSON.stringify(sub.toJSON()),
      });
      state.pushSubscribed = true;
      updatePushButtonUI();
      showToast("Device subscribed to background push notifications!", "success");
    } catch (err) {
      showToast(`Push setup failed: ${err.message}`, "critical");
    }
  }

  // --- Utilities ---
  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function timeAgo(iso) {
    if (!iso) return "Never";
    const diff = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
    if (diff < 60) return `${diff}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
  }

  function showToast(message, kind = "info") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = message;
    $("toastContainer").appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        detail = body.detail || detail;
      } catch (_) {}
      throw new Error(detail);
    }
    return res.json();
  }

  // --- Data Loading & Rendering ---
  async function loadOverview() {
    const data = await api("/api/overview");
    state.panels = data.panels || [];
    state.alerts = data.alerts || [];
    state.settings = data.settings || {};
    renderAll();
  }

  function renderAll() {
    renderKpis();
    renderPanels();
    renderAlerts();
    syncCriticalSirenLoop();
  }

  function renderKpis() {
    const panels = state.panels;
    const openAlerts = state.alerts.filter((a) => a.state === "open");
    $("kpiTotal").textContent = panels.length;
    $("kpiUp").textContent = panels.filter((p) => p.status === "up").length;
    $("kpiWarn").textContent = panels.filter((p) => p.status === "warning").length;
    $("kpiDown").textContent = panels.filter((p) => p.status === "down").length;
    $("kpiOpenAlerts").textContent = openAlerts.length;
  }

  function buildPanelMetricChips(p) {
    const m = p.last_metrics || {};
    const chips = [];
    if (p.last_latency_ms != null) {
      chips.push(`<span class="metric-chip">Latency: <strong>${p.last_latency_ms}ms</strong></span>`);
    }
    if (p.panel_type === "website") {
      if (m.http_status) {
        const bad = m.http_status >= 400 ? "bad" : "";
        chips.push(`<span class="metric-chip ${bad}">HTTP <strong>${m.http_status}</strong></span>`);
      }
      if (p.ssl_days_remaining != null) {
        const cls = p.ssl_days_remaining <= 5 ? "bad" : p.ssl_days_remaining <= 14 ? "warn" : "";
        chips.push(`<span class="metric-chip ${cls}">SSL: <strong>${p.ssl_days_remaining}d</strong></span>`);
      }
    } else if (p.panel_type === "virtualizor") {
      if (m.total_vps != null) {
        const warn = m.stopped_vps_count > 0 ? "warn" : "";
        chips.push(
          `<span class="metric-chip ${warn}">VPS: <strong>${m.running_vps}/${m.total_vps}</strong> up</span>`
        );
      }
      if (m.ram_pct != null) chips.push(`<span class="metric-chip">RAM: <strong>${m.ram_pct}%</strong></span>`);
      if (m.disk_pct != null) chips.push(`<span class="metric-chip">Disk: <strong>${m.disk_pct}%</strong></span>`);
      if (m.cpu_pct != null) chips.push(`<span class="metric-chip">CPU: <strong>${m.cpu_pct}%</strong></span>`);
    } else if (p.panel_type === "cpanel_whm") {
      if (m.load && m.load["1m"] != null) {
        chips.push(`<span class="metric-chip">Load: <strong>${m.load["1m"]}</strong></span>`);
      }
      if (m.services_up_count != null) {
        const downCnt = (m.services_down || []).length;
        chips.push(
          `<span class="metric-chip ${downCnt ? "bad" : ""}">Services: <strong>${
            m.services_up_count
          } up / ${downCnt} down</strong></span>`
        );
      }
      if (m.max_disk_pct != null) {
        chips.push(`<span class="metric-chip">Max Disk: <strong>${m.max_disk_pct}%</strong></span>`);
      }
    } else if (p.panel_type === "proxmox") {
      if (m.nodes_total != null) {
        const badNodes = (m.offline_nodes || []).length > 0 ? "bad" : "";
        chips.push(
          `<span class="metric-chip ${badNodes}">Nodes: <strong>${m.nodes_online}/${m.nodes_total}</strong></span>`
        );
      }
      if (m.vms_total != null) {
        const warnVms = m.stopped_vms_count > 0 ? "warn" : "";
        chips.push(
          `<span class="metric-chip ${warnVms}">VMs/CTs: <strong>${m.vms_running}/${m.vms_total}</strong></span>`
        );
      }
      if (m.ram_pct != null) chips.push(`<span class="metric-chip">RAM: <strong>${m.ram_pct}%</strong></span>`);
      if (m.disk_pct != null) chips.push(`<span class="metric-chip">Disk: <strong>${m.disk_pct}%</strong></span>`);
      if (m.cpu_pct != null) chips.push(`<span class="metric-chip">CPU: <strong>${m.cpu_pct}%</strong></span>`);
    } else if (p.panel_type === "tcp_port") {
      if (m.port) {
        chips.push(
          `<span class="metric-chip ${m.reachable === false ? "bad" : ""}">Port <strong>${
            m.port
          }</strong></span>`
        );
      }
    } else if (p.panel_type === "webhook") {
      const slug = (p.config && p.config.slug) || "ingest";
      chips.push(`<span class="metric-chip">Slug: <strong>${escapeHtml(slug)}</strong></span>`);
    }
    return chips.join("");
  }

  function renderPanels() {
    const q = $("searchInput").value.trim().toLowerCase();
    const typeF = $("typeFilter").value;
    const statusF = $("statusFilter").value;

    const filtered = state.panels.filter((p) => {
      if (typeF !== "all" && p.panel_type !== typeF) return false;
      if (statusF !== "all" && p.status !== statusF) return false;
      if (q) {
        const hay = `${p.name} ${p.url} ${p.group_name}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    $("panelsEmpty").classList.toggle("hidden", state.panels.length > 0);
    const grid = $("panelsGrid");
    if (!filtered.length) {
      grid.innerHTML =
        state.panels.length > 0
          ? `<div class="subtitle">No panels match the current filter.</div>`
          : "";
      return;
    }

    const typeLabels = {
      virtualizor: "Virtualizor",
      cpanel_whm: "WHM / cPanel",
      proxmox: "Proxmox VE",
      website: "Website",
      tcp_port: "TCP Port",
      custom_json: "JSON API",
      webhook: "Webhook",
    };

    grid.innerHTML = filtered
      .map((p) => {
        const openUrl = p.url && /^https?:\/\//i.test(p.url)
          ? `<a class="open-link" href="${escapeHtml(p.url)}" target="_blank" rel="noopener">Open Panel &#8599;</a>`
          : "";
        const errBox = p.last_error
          ? `<div class="panel-error">${escapeHtml(p.last_error)}</div>`
          : "";
        return `
          <article class="panel-card status-${escapeHtml(p.status)}">
            <div class="panel-card-top">
              <div class="panel-title-wrap">
                <span class="pulse-dot ${escapeHtml(p.status)}"></span>
                <span class="panel-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</span>
              </div>
              <div class="panel-badges">
                <span class="badge">${escapeHtml(p.group_name)}</span>
                <span class="badge badge-type-${escapeHtml(p.panel_type)}">${
          typeLabels[p.panel_type] || p.panel_type
        }</span>
              </div>
            </div>

            <div class="panel-url-row">
              <span class="panel-url" title="${escapeHtml(p.url)}">${escapeHtml(
          p.url || (p.panel_type === "webhook" ? `Webhook: /api/webhooks/${p.config?.slug || ""}` : "No URL")
        )}</span>
              ${openUrl}
            </div>

            <div class="metrics-grid">${buildPanelMetricChips(p)}</div>
            ${errBox}

            <div class="panel-footer">
              <span>Checked: ${timeAgo(p.last_checked_at)}</span>
              <div class="panel-actions">
                <button class="btn btn-ghost btn-xs" onclick="window.__noc.checkPanel(${p.id})">Check</button>
                <button class="btn btn-ghost btn-xs" onclick="window.__noc.openDetails(${p.id})">Details</button>
                <button class="btn btn-ghost btn-xs" onclick="window.__noc.editPanel(${p.id})">Edit</button>
                <button class="btn btn-ghost btn-xs" onclick="window.__noc.togglePause(${p.id}, ${!p.enabled})">${
          p.enabled ? "Pause" : "Resume"
        }</button>
                <button class="btn btn-ghost btn-xs" onclick="window.__noc.deletePanel(${p.id})">Del</button>
              </div>
            </div>
          </article>
        `;
      })
      .join("");
  }

  function renderAlerts() {
    const active = state.alerts.filter((a) => a.state !== "resolved");
    const resolved = state.alerts.filter((a) => a.state === "resolved");

    $("activeTabCount").textContent = active.length;
    $("resolvedTabCount").textContent = resolved.length;

    const list = state.activeTab === "active" ? active : resolved;
    const container = $("alertsList");
    if (!list.length) {
      container.innerHTML = `<div class="subtitle" style="padding:14px 4px;">${
        state.activeTab === "active"
          ? "All systems nominal. No active incidents."
          : "No resolved alerts in history."
      }</div>`;
      return;
    }

    container.innerHTML = list
      .map((a) => {
        const ackBtn =
          a.state === "open"
            ? `<button class="btn btn-secondary btn-xs" onclick="window.__noc.ackAlert(${a.id})">Acknowledge</button>`
            : "";
        const resBtn =
          a.state !== "resolved"
            ? `<button class="btn btn-ghost btn-xs" onclick="window.__noc.resolveAlert(${a.id})">Resolve</button>`
            : "";
        return `
          <div class="alert-item sev-${escapeHtml(a.severity)} state-${escapeHtml(a.state)}">
            <div class="alert-top">
              <span class="sev-tag ${escapeHtml(a.severity)}">${escapeHtml(a.severity)}</span>
              <span class="state-tag">${escapeHtml(a.state)}${
          a.occurrence_count > 1 ? ` &middot; x${a.occurrence_count}` : ""
        }</span>
            </div>
            <div class="alert-title">${escapeHtml(a.title)}</div>
            <div class="alert-msg">${escapeHtml(a.message)}</div>
            <div class="alert-meta">
              <span>${escapeHtml(a.panel_name)} (${escapeHtml(a.source_type)})</span>
              <span>${timeAgo(a.updated_at)}</span>
            </div>
            ${ackBtn || resBtn ? `<div class="alert-actions">${ackBtn}${resBtn}</div>` : ""}
          </div>
        `;
      })
      .join("");
  }

  // --- Dynamic Panel Form ---
  function renderDynamicPanelFields(type, existingCfg = {}) {
    const box = $("dynamicFields");
    const urlGroup = $("urlFieldGroup");
    const urlLabel = $("panelUrlLabel");
    const urlInput = $("panelUrl");
    const intervalGroup = $("intervalGroup");
    const timeoutGroup = $("timeoutGroup");

    urlGroup.classList.remove("hidden");
    intervalGroup.classList.remove("hidden");
    timeoutGroup.classList.remove("hidden");

    if (type === "website") {
      urlLabel.textContent = "Website URL *";
      urlInput.placeholder = "https://clientdomain.com";
      box.innerHTML = `
        <div class="form-row">
          <div class="form-group">
            <label for="cfgExpectedStatus">Expected HTTP Status (optional)</label>
            <input id="cfgExpectedStatus" type="number" placeholder="Blank = any 200-399" value="${escapeHtml(
              existingCfg.expected_status ?? ""
            )}" />
          </div>
          <div class="form-group">
            <label for="cfgExpectedKeyword">Required Page Keyword (optional)</label>
            <input id="cfgExpectedKeyword" type="text" placeholder="e.g. Welcome (catches error pages)" value="${escapeHtml(
              existingCfg.expected_keyword ?? ""
            )}" />
          </div>
        </div>
        <div class="form-group">
          <label for="cfgForbiddenKeywords">Error / Forbidden Keywords (comma-separated, optional)</label>
          <input id="cfgForbiddenKeywords" type="text" placeholder="e.g. Fatal error, Error establishing a database connection, SQLSTATE" value="${escapeHtml(
            existingCfg.forbidden_keywords ?? ""
          )}" />
        </div>
        <label class="checkbox-label">
          <input id="cfgCheckSsl" type="checkbox" ${existingCfg.check_ssl !== false ? "checked" : ""} />
          <span>Check TLS/SSL Certificate Expiry</span>
        </label>
      `;
    } else if (type === "virtualizor") {
      urlLabel.textContent = "Virtualizor Panel URL *";
      urlInput.placeholder = "https://node1.yourhost.com:4085";
      box.innerHTML = `
        <div class="form-row">
          <div class="form-group">
            <label for="cfgApiMode">API Mode</label>
            <select id="cfgApiMode">
              <option value="admin" ${existingCfg.api_mode !== "enduser" ? "selected" : ""}>Admin API (:4085)</option>
              <option value="enduser" ${existingCfg.api_mode === "enduser" ? "selected" : ""}>Enduser API (:4083)</option>
            </select>
          </div>
          <div class="form-group">
            <label for="cfgApiKey">Virtualizor API Key</label>
            <input id="cfgApiKey" type="text" placeholder="API Key (optional for HTTP-only check)" value="${escapeHtml(
              existingCfg.api_key ?? ""
            )}" />
          </div>
        </div>
        <div class="form-group">
          <label for="cfgApiPass">Virtualizor API Pass</label>
          <input id="cfgApiPass" type="password" placeholder="API Pass" value="${escapeHtml(
            existingCfg.api_pass ?? ""
          )}" />
        </div>
        <label class="checkbox-label">
          <input id="cfgWatchStoppedVps" type="checkbox" ${
            existingCfg.watch_stopped_vps !== false ? "checked" : ""
          } />
          <span>Alert (Critical Siren) when any non-suspended VPS is stopped/offline</span>
        </label>
      `;
    } else if (type === "cpanel_whm") {
      urlLabel.textContent = "WHM / cPanel URL *";
      urlInput.placeholder = "https://server1.yourhost.com:2087";
      box.innerHTML = `
        <div class="form-row">
          <div class="form-group">
            <label for="cfgApiMode">Panel Mode</label>
            <select id="cfgApiMode">
              <option value="whm" ${existingCfg.api_mode !== "cpanel" ? "selected" : ""}>WHM Root/Reseller (:2087)</option>
              <option value="cpanel" ${existingCfg.api_mode === "cpanel" ? "selected" : ""}>cPanel Account (:2083)</option>
            </select>
          </div>
          <div class="form-group">
            <label for="cfgUsername">Username</label>
            <input id="cfgUsername" type="text" value="${escapeHtml(
              existingCfg.username ?? "root"
            )}" placeholder="root or cpanel_user" />
          </div>
        </div>
        <div class="form-group">
          <label for="cfgApiToken">WHM / cPanel API Token</label>
          <input id="cfgApiToken" type="password" placeholder="API Token from WHM -> Manage API Tokens" value="${escapeHtml(
            existingCfg.api_token ?? ""
          )}" />
        </div>
      `;
    } else if (type === "proxmox") {
      urlLabel.textContent = "Proxmox VE URL *";
      urlInput.placeholder = "https://pve1.yourdomain.com:8006";
      box.innerHTML = `
        <div class="form-row">
          <div class="form-group">
            <label for="cfgTokenId">Proxmox API Token ID</label>
            <input id="cfgTokenId" type="text" placeholder="e.g. root@pam!noc" value="${escapeHtml(
              existingCfg.token_id ?? ""
            )}" />
          </div>
          <div class="form-group">
            <label for="cfgApiToken">Proxmox Token Secret</label>
            <input id="cfgApiToken" type="password" placeholder="UUID secret from Datacenter -> Permissions -> API Tokens" value="${escapeHtml(
              existingCfg.api_token ?? ""
            )}" />
          </div>
        </div>
        <label class="checkbox-label">
          <input id="cfgWatchStoppedVms" type="checkbox" ${
            existingCfg.watch_stopped_vms ? "checked" : ""
          } />
          <span>Alert when any QEMU VM or LXC Container is stopped</span>
        </label>
      `;
    } else if (type === "tcp_port") {
      urlGroup.classList.add("hidden");
      box.innerHTML = `
        <div class="form-row">
          <div class="form-group">
            <label for="cfgHost">Hostname / IP *</label>
            <input id="cfgHost" type="text" required placeholder="e.g. 192.168.1.50 or db.yourdomain.com" value="${escapeHtml(
              existingCfg.host ?? ""
            )}" />
          </div>
          <div class="form-group">
            <label for="cfgPort">TCP Port *</label>
            <input id="cfgPort" type="number" required min="1" max="65535" placeholder="3306" value="${escapeHtml(
              existingCfg.port ?? "3306"
            )}" />
          </div>
        </div>
      `;
    } else if (type === "custom_json") {
      urlLabel.textContent = "JSON Health Endpoint URL *";
      urlInput.placeholder = "https://panel.example.com/api/health";
      box.innerHTML = `
        <div class="form-row">
          <div class="form-group">
            <label for="cfgStatusField">Status Field Key</label>
            <input id="cfgStatusField" type="text" value="${escapeHtml(
              existingCfg.status_field ?? "status"
            )}" placeholder="status" />
          </div>
          <div class="form-group">
            <label for="cfgAuthHeader">Authorization Header (optional)</label>
            <input id="cfgAuthHeader" type="password" value="${escapeHtml(
              existingCfg.auth_header ?? ""
            )}" placeholder="Bearer your_token" />
          </div>
        </div>
      `;
    } else if (type === "webhook") {
      urlGroup.classList.add("hidden");
      intervalGroup.classList.add("hidden");
      timeoutGroup.classList.add("hidden");
      const slugVal = existingCfg.slug || "server-hook-1";
      box.innerHTML = `
        <div class="form-group">
          <label for="cfgWebhookSlug">Webhook Slug *</label>
          <input id="cfgWebhookSlug" type="text" required value="${escapeHtml(
            slugVal
          )}" placeholder="e.g. billing-panel" />
        </div>
        <div class="subtitle">
          External servers/panels can POST JSON to <code>${location.origin}/api/webhooks/${escapeHtml(
        slugVal
      )}</code> to trigger or resolve alerts instantly.
        </div>
      `;
    }
  }

  function collectDynamicConfig(type) {
    if (type === "website") {
      const statusVal = $("cfgExpectedStatus").value.trim();
      return {
        expected_status: statusVal ? Number(statusVal) : null,
        expected_keyword: $("cfgExpectedKeyword").value.trim(),
        forbidden_keywords: $("cfgForbiddenKeywords").value.trim(),
        check_ssl: $("cfgCheckSsl").checked,
      };
    }
    if (type === "virtualizor") {
      return {
        api_mode: $("cfgApiMode").value,
        api_key: $("cfgApiKey").value.trim(),
        api_pass: $("cfgApiPass").value.trim(),
        watch_stopped_vps: $("cfgWatchStoppedVps").checked,
      };
    }
    if (type === "cpanel_whm") {
      return {
        api_mode: $("cfgApiMode").value,
        username: $("cfgUsername").value.trim() || "root",
        api_token: $("cfgApiToken").value.trim(),
      };
    }
    if (type === "proxmox") {
      return {
        token_id: $("cfgTokenId").value.trim(),
        api_token: $("cfgApiToken").value.trim(),
        watch_stopped_vms: $("cfgWatchStoppedVms").checked,
      };
    }
    if (type === "tcp_port") {
      return {
        host: $("cfgHost").value.trim(),
        port: Number($("cfgPort").value || 80),
      };
    }
    if (type === "custom_json") {
      return {
        status_field: $("cfgStatusField").value.trim() || "status",
        auth_header: $("cfgAuthHeader").value.trim(),
      };
    }
    if (type === "webhook") {
      return {
        slug: ($("cfgWebhookSlug").value.trim() || "default").replace(/[^a-zA-Z0-9_-]/g, "-"),
      };
    }
    return {};
  }

  function openPanelModal(panel = null) {
    $("panelModalTitle").textContent = panel ? `Edit: ${panel.name}` : "Add Panel / Monitor";
    $("panelIdField").value = panel ? String(panel.id) : "";
    $("panelName").value = panel ? panel.name : "";
    $("panelGroup").value = panel ? panel.group_name : "Production";
    $("panelType").value = panel ? panel.panel_type : "website";
    $("panelUrl").value = panel ? panel.url : "";
    $("panelInterval").value = panel ? panel.interval_seconds : 30;
    $("panelTimeout").value = panel ? panel.timeout_seconds : 10;
    $("panelVerifySsl").checked = panel ? Boolean(panel.verify_ssl) : false;
    $("panelEnabled").checked = panel ? Boolean(panel.enabled) : true;
    renderDynamicPanelFields($("panelType").value, panel ? panel.config : {});
    $("panelModal").classList.remove("hidden");
  }

  // --- SSE Real-time Event Stream ---
  let evtSource = null;
  function connectSSE() {
    if (evtSource) evtSource.close();
    evtSource = new EventSource("/api/events");

    evtSource.onopen = () => {
      $("sseStatus").className = "conn-pill connected";
      $("sseStatusText").textContent = "Live Stream";
    };

    evtSource.onerror = () => {
      $("sseStatus").className = "conn-pill disconnected";
      $("sseStatusText").textContent = "Reconnecting...";
    };

    evtSource.onmessage = (e) => {
      try {
        const msg = JSON.parse(e.data);
        handleServerEvent(msg.event, msg.data);
      } catch (_) {}
    };
  }

  function upsertInList(list, item) {
    const idx = list.findIndex((x) => x.id === item.id);
    if (idx >= 0) list[idx] = item;
    else list.unshift(item);
  }

  function handleServerEvent(event, data) {
    if (event === "panel_created" || event === "panel_updated" || event === "panel_checked") {
      upsertInList(state.panels, data);
      renderKpis();
      renderPanels();
    } else if (event === "panel_deleted") {
      state.panels = state.panels.filter((p) => p.id !== data.id);
      renderKpis();
      renderPanels();
    } else if (event === "alert_triggered") {
      upsertInList(state.alerts, data);
      renderKpis();
      renderAlerts();
      syncCriticalSirenLoop();
      if (data.severity === "critical") {
        playCriticalSiren();
        showToast(`CRITICAL: ${data.title}`, "critical");
      } else if (data.severity === "warning") {
        playChime("warning");
        showToast(`WARNING: ${data.title}`, "warning");
      } else {
        playChime("info");
      }
      sendDesktopNotification(data);
    } else if (event === "alert_updated" || event === "alert_acknowledged") {
      upsertInList(state.alerts, data);
      renderKpis();
      renderAlerts();
      syncCriticalSirenLoop();
    } else if (event === "alert_resolved") {
      upsertInList(state.alerts, data);
      renderKpis();
      renderAlerts();
      syncCriticalSirenLoop();
      playChime("resolved");
      showToast(`Resolved: ${data.title}`, "success");
    } else if (event === "alerts_bulk_acknowledged" || event === "alerts_cleared") {
      loadOverview();
    }
  }

  // --- Exposed Actions for Card Buttons ---
  window.__noc = {
    async checkPanel(id) {
      try {
        showToast("Running check...", "info");
        await api(`/api/panels/${id}/check`, { method: "POST" });
      } catch (err) {
        showToast(err.message, "critical");
      }
    },
    editPanel(id) {
      const p = state.panels.find((x) => x.id === id);
      if (p) openPanelModal(p);
    },
    async togglePause(id, enable) {
      try {
        await api(`/api/panels/${id}`, {
          method: "PUT",
          body: JSON.stringify({ enabled: enable }),
        });
      } catch (err) {
        showToast(err.message, "critical");
      }
    },
    async deletePanel(id) {
      if (!confirm("Remove this panel from monitoring?")) return;
      try {
        await api(`/api/panels/${id}`, { method: "DELETE" });
        showToast("Panel deleted.", "info");
      } catch (err) {
        showToast(err.message, "critical");
      }
    },
    async ackAlert(id) {
      try {
        await api(`/api/alerts/${id}/acknowledge`, { method: "POST" });
      } catch (err) {
        showToast(err.message, "critical");
      }
    },
    async resolveAlert(id) {
      try {
        await api(`/api/alerts/${id}/resolve`, { method: "POST" });
      } catch (err) {
        showToast(err.message, "critical");
      }
    },
    async openDetails(id) {
      const p = state.panels.find((x) => x.id === id);
      if (!p) return;
      $("detailTitle").textContent = p.name;
      $("detailSubtitle").textContent = `${p.panel_type} • ${p.url || "Webhook / Host"}`;
      $("detailBody").innerHTML = `<div class="subtitle">Loading telemetry &amp; history...</div>`;
      $("detailModal").classList.remove("hidden");
      try {
        const history = await api(`/api/panels/${id}/history?limit=20`);
        const webhookSnippet =
          p.panel_type === "webhook"
            ? `<div class="webhook-guide">
                <strong>Send alerts to this panel:</strong>
                <pre>curl -X POST ${location.origin}/api/webhooks/${escapeHtml(
                p.config?.slug || "default"
              )} \\
  -H "Content-Type: application/json" \\
  -d '{"status":"down","severity":"critical","title":"Service Down","message":"Nginx stopped"}'</pre>
               </div>`
            : "";

        const rows = history
          .slice()
          .reverse()
          .map(
            (h) => `
            <tr>
              <td>${new Date(h.checked_at).toLocaleString()}</td>
              <td><span class="sev-tag ${
                h.status === "down" ? "critical" : h.status === "warning" ? "warning" : "info"
              }">${escapeHtml(h.status)}</span></td>
              <td>${h.latency_ms != null ? `${h.latency_ms} ms` : "-"}</td>
              <td>${escapeHtml(h.error || "OK")}</td>
            </tr>
          `
          )
          .join("");

        $("detailBody").innerHTML = `
          ${webhookSnippet}
          <div>
            <strong>Latest Telemetry JSON</strong>
            <pre class="json-box">${escapeHtml(JSON.stringify(p.last_metrics || {}, null, 2))}</pre>
          </div>
          <div>
            <strong>Recent Checks (${history.length})</strong>
            <table class="history-table">
              <thead><tr><th>Time</th><th>Status</th><th>Latency</th><th>Result</th></tr></thead>
              <tbody>${rows || '<tr><td colspan="4">No checks recorded yet.</td></tr>'}</tbody>
            </table>
          </div>
        `;
      } catch (err) {
        $("detailBody").innerHTML = `<div class="panel-error">${escapeHtml(err.message)}</div>`;
      }
    },
  };

  // --- Wire UI Events ---
  function bindEvents() {
    // Auto-unlock audio context on first user click anywhere
    document.addEventListener(
      "pointerdown",
      () => {
        if (!state.audioArmed) ensureAudioContext();
      },
      { once: true }
    );

    $("armAudioBtn").addEventListener("click", armAudioAndNotifications);
    $("installAppBtn").addEventListener("click", async () => {
      if (!state.deferredInstallPrompt) return;
      state.deferredInstallPrompt.prompt();
      await state.deferredInstallPrompt.userChoice;
      state.deferredInstallPrompt = null;
      $("installAppBtn").classList.add("hidden");
    });
    $("mobilePushBtn").addEventListener("click", toggleMobilePush);
    $("muteBtn").addEventListener("click", () => {
      state.muted = !state.muted;
      localStorage.setItem("noc_muted", String(state.muted));
      updateSoundUI();
      syncCriticalSirenLoop();
    });
    $("volumeSlider").addEventListener("input", (e) => {
      state.volume = Number(e.target.value);
      localStorage.setItem("noc_volume", String(state.volume));
    });
    $("testCritBtn").addEventListener("click", () => {
      ensureAudioContext();
      playCriticalSiren();
    });
    $("testWarnBtn").addEventListener("click", () => {
      ensureAudioContext();
      playChime("warning");
    });

    $("checkAllBtn").addEventListener("click", async () => {
      try {
        const res = await api("/api/panels/check-all", { method: "POST" });
        showToast(`Triggered checks for ${res.checked} panel(s).`, "info");
      } catch (err) {
        showToast(err.message, "critical");
      }
    });

    $("addPanelBtn").addEventListener("click", () => openPanelModal(null));
    $("emptyAddBtn").addEventListener("click", () => openPanelModal(null));

    const triggerSim = async () => {
      ensureAudioContext();
      try {
        await api("/api/alerts/simulate?severity=critical", { method: "POST" });
      } catch (err) {
        showToast(err.message, "critical");
      }
    };
    $("simCritBtn").addEventListener("click", triggerSim);
    $("emptySimBtn").addEventListener("click", triggerSim);

    const ackAll = async () => {
      await api("/api/alerts/acknowledge-all", { method: "POST" });
      await loadOverview();
    };
    $("ackAllBtn").addEventListener("click", ackAll);
    $("bannerAckAllBtn").addEventListener("click", ackAll);

    $("clearResolvedBtn").addEventListener("click", async () => {
      await api("/api/alerts/resolved", { method: "DELETE" });
      await loadOverview();
    });

    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.activeTab = btn.dataset.tab;
        renderAlerts();
      });
    });

    $("searchInput").addEventListener("input", renderPanels);
    $("typeFilter").addEventListener("change", renderPanels);
    $("statusFilter").addEventListener("change", renderPanels);

    $("panelType").addEventListener("change", (e) => {
      renderDynamicPanelFields(e.target.value, {});
    });

    $("panelForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const id = $("panelIdField").value;
      const type = $("panelType").value;
      const payload = {
        name: $("panelName").value.trim(),
        group_name: $("panelGroup").value.trim() || "Production",
        panel_type: type,
        url: type === "tcp_port" || type === "webhook" ? "" : $("panelUrl").value.trim(),
        interval_seconds: Number($("panelInterval").value || 30),
        timeout_seconds: Number($("panelTimeout").value || 10),
        verify_ssl: $("panelVerifySsl").checked,
        enabled: $("panelEnabled").checked,
        config: collectDynamicConfig(type),
      };

      try {
        if (id) {
          await api(`/api/panels/${id}`, { method: "PUT", body: JSON.stringify(payload) });
          showToast("Panel updated.", "success");
        } else {
          await api("/api/panels", { method: "POST", body: JSON.stringify(payload) });
          showToast("Panel connected! Running initial check...", "success");
        }
        $("panelModal").classList.add("hidden");
        await loadOverview();
      } catch (err) {
        showToast(err.message, "critical");
      }
    });

    $("settingsBtn").addEventListener("click", () => {
      const s = state.settings || {};
      $("setDiskWarn").value = s.disk_warning_pct ?? 80;
      $("setDiskCrit").value = s.disk_critical_pct ?? 92;
      $("setRamWarn").value = s.ram_warning_pct ?? 85;
      $("setRamCrit").value = s.ram_critical_pct ?? 95;
      $("setLoadWarn").value = s.load_warning ?? 4.0;
      $("setLoadCrit").value = s.load_critical ?? 10.0;
      $("setSslWarn").value = s.ssl_warning_days ?? 14;
      $("setSslCrit").value = s.ssl_critical_days ?? 5;
      $("setWebhookSecret").value = s.webhook_secret ?? "";
      $("setTgToken").value = s.telegram_bot_token ?? "";
      $("setTgChatId").value = s.telegram_chat_id ?? "";
      $("setNtfyUrl").value = s.ntfy_topic_url ?? "";
      $("setDiscordUrl").value = s.discord_webhook_url ?? "";
      $("setNotifyResolve").checked = s.notify_on_resolve !== false;
      $("genericWebhookUrl").textContent = `POST ${location.origin}/api/webhooks/ingest`;
      $("genericWebhookCurl").textContent = `curl -X POST ${location.origin}/api/webhooks/ingest \\\n  -H "Content-Type: application/json" \\\n  -d '{"panel_name":"My-Server","status":"down","severity":"critical","title":"Web Server Down","message":"Apache stopped responding"}'`;
      $("settingsModal").classList.remove("hidden");
    });

    $("testMobileNotifyBtn").addEventListener("click", async () => {
      try {
        const res = await api("/api/notifications/test", { method: "POST" });
        const sentChannels = [];
        if (res.web_push && res.web_push.sent > 0) sentChannels.push(`WebPush(${res.web_push.sent})`);
        if (res.telegram && res.telegram.ok) sentChannels.push("Telegram");
        if (res.ntfy && res.ntfy.ok) sentChannels.push("ntfy");
        if (res.discord && res.discord.ok) sentChannels.push("Discord");
        if (sentChannels.length) {
          showToast(`Test notification sent to: ${sentChannels.join(", ")}`, "success");
        } else {
          showToast("No mobile push channels configured/subscribed yet (save settings first).", "warning");
        }
      } catch (err) {
        showToast(err.message, "critical");
      }
    });

    $("settingsForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const payload = {
        disk_warning_pct: Number($("setDiskWarn").value),
        disk_critical_pct: Number($("setDiskCrit").value),
        ram_warning_pct: Number($("setRamWarn").value),
        ram_critical_pct: Number($("setRamCrit").value),
        load_warning: Number($("setLoadWarn").value),
        load_critical: Number($("setLoadCrit").value),
        ssl_warning_days: Number($("setSslWarn").value),
        ssl_critical_days: Number($("setSslCrit").value),
        webhook_secret: $("setWebhookSecret").value.trim(),
        telegram_bot_token: $("setTgToken").value.trim(),
        telegram_chat_id: $("setTgChatId").value.trim(),
        ntfy_topic_url: $("setNtfyUrl").value.trim(),
        discord_webhook_url: $("setDiscordUrl").value.trim(),
        notify_on_resolve: $("setNotifyResolve").checked,
      };
      try {
        state.settings = await api("/api/settings", {
          method: "PUT",
          body: JSON.stringify(payload),
        });
        $("settingsModal").classList.add("hidden");
        showToast("Settings saved.", "success");
      } catch (err) {
        showToast(err.message, "critical");
      }
    });

    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $(btn.dataset.close).classList.add("hidden");
      });
    });

    // Periodically refresh relative "Checked: Xs ago" labels
    setInterval(() => {
      renderPanels();
      renderAlerts();
    }, 10000);
  }

  // --- Init ---
  updateSoundUI();
  bindEvents();
  initPWA();
  loadOverview().catch((err) => showToast(`Failed to load dashboard: ${err.message}`, "critical"));
  connectSSE();
})();
