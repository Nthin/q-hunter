/* ═══════════════════════════════════════════════════════
   Simulator Console Module (Task 10)
   Depends on: app.js globals (state, elements, requestJson, escapeHtml,
               formatCurrency, formatDateTime, activatePage, showPage)
   ═══════════════════════════════════════════════════════ */

(function SimulatorConsoleModule() {
  "use strict";

  /* ── DOM refs ── */
  const dom = {
    page: document.getElementById("page-simulator-console"),
    modeBtns: null, // populated after DOM ready
    modeStatus: document.getElementById("sc-mode-status"),
    accountGrid: document.getElementById("sc-account-grid"),
    connectionIndicator: document.getElementById("sc-connection-indicator"),
    connectionText: document.getElementById("sc-connection-text"),
    tradeTabs: document.getElementById("sc-trade-tabs"),
    pendingPanel: document.getElementById("sc-tab-pending"),
    filledPanel: document.getElementById("sc-tab-filled"),
    failedPanel: document.getElementById("sc-tab-failed"),
    pendingBody: document.getElementById("sc-pending-body"),
    filledBody: document.getElementById("sc-filled-body"),
    failedBody: document.getElementById("sc-failed-body"),
    positionsBody: document.getElementById("sc-positions-body"),
    positionsFooter: document.getElementById("sc-positions-footer"),
    positionsTotalPnl: document.getElementById("sc-positions-total-pnl"),
    syncStatusBtn: document.getElementById("sc-sync-status-btn"),
    lastSyncTime: document.getElementById("sc-last-sync-time"),
    thresholdsForm: document.getElementById("sc-thresholds-form"),
    confirmDialog: document.getElementById("sc-mode-confirm-dialog"),
    confirmDialogTitle: document.getElementById("sc-confirm-title"),
    confirmDialogDesc: document.getElementById("sc-confirm-desc"),
    confirmOk: document.getElementById("sc-confirm-ok"),
    confirmCancel: document.getElementById("sc-confirm-cancel"),
    // KPI elements
    kpiTotalEquity: document.getElementById("sc-kpi-total-equity"),
    kpiAvailableCash: document.getElementById("sc-kpi-available-cash"),
    kpiMarketValue: document.getElementById("sc-kpi-market-value"),
    kpiTodayPnl: document.getElementById("sc-kpi-today-pnl"),
  };

  let currentMode = "manual";
  let pendingSwitchMode = null;
  let positionsRefreshTimer = null;

  const DATA_SOURCE_LABELS = { paper: "纸面", backtest: "回测", simulator: "模拟器" };
  const DATA_SOURCE_TONES = { paper: "neutral", backtest: "info", simulator: "positive" };

  /* ── Helpers (use globals from app.js) ── */
  function fmtCurrency(v) {
    if (typeof formatCurrency === "function") return formatCurrency(v);
    return v == null ? "-" : Number(v).toFixed(2);
  }
  function fmtDateTime(v) {
    if (typeof formatDateTime === "function") return formatDateTime(v, { withSeconds: true });
    return v || "-";
  }
  function esc(v) {
    if (typeof escapeHtml === "function") return escapeHtml(v);
    return String(v ?? "");
  }

  /* ── Mode switching ── */
  function renderModeButtons() {
    dom.modeBtns = dom.page ? dom.page.querySelectorAll(".trading-mode-btn") : [];
    for (const btn of dom.modeBtns) {
      btn.classList.toggle("is-active", btn.dataset.mode === currentMode);
    }
    if (dom.modeStatus) {
      const labels = { manual: "手动模式 — 策略触发后需人工确认", auto: "自动模式 — 策略触发后自动提交", paper: "纸面模式 — 仅本地模拟，不连接外部" };
      dom.modeStatus.textContent = labels[currentMode] || currentMode;
    }
    // Show/hide pending tab
    const pendingTabBtn = dom.page?.querySelector('[data-trade-tab="pending"]');
    if (pendingTabBtn) pendingTabBtn.style.display = currentMode === "manual" ? "" : "none";
    // If on pending tab in non-manual mode, switch to filled
    if (currentMode !== "manual" && dom.pendingPanel?.classList.contains("is-active")) {
      switchTradeTab("filled");
    }
  }

  async function requestModeSwitch(mode) {
    if (mode === currentMode) return;
    if (mode === "auto") {
      pendingSwitchMode = mode;
      if (dom.confirmDialog) {
        dom.confirmDialogTitle.textContent = "切换到自动模式";
        dom.confirmDialogDesc.textContent = "自动模式将跳过人工确认，策略触发后自动提交订单到 MyQuant。请确认已配置好安全阈值。";
        dom.confirmDialog.showModal();
        return;
      }
    }
    await doModeSwitch(mode);
  }

  async function doModeSwitch(mode) {
    try {
      const payload = { trading_mode: mode };
      // If auto mode, include thresholds
      if (mode === "auto" && dom.thresholdsForm) {
        const maxAmt = dom.thresholdsForm.querySelector('[name="auto_max_amount"]');
        const maxDaily = dom.thresholdsForm.querySelector('[name="auto_max_daily_trades"]');
        const maxPos = dom.thresholdsForm.querySelector('[name="auto_max_position_pct"]');
        if (maxAmt?.value) payload.auto_max_amount = parseFloat(maxAmt.value);
        if (maxDaily?.value) payload.auto_max_daily_trades = parseInt(maxDaily.value, 10);
        if (maxPos?.value) payload.auto_max_position_pct = parseFloat(maxPos.value);
      }
      await requestJson("/api/simulator/trading-mode", {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      currentMode = mode;
      renderModeButtons();
      await loadConsoleData();
    } catch (err) {
      if (window._toast) window._toast.error("模式切换失败：" + (err.message || err));
    }
  }

  /* ── Trade Tabs ── */
  function switchTradeTab(tabName) {
    if (!dom.tradeTabs) return;
    dom.tradeTabs.querySelectorAll(".trade-tab-btn").forEach((b) => {
      b.classList.toggle("is-active", b.dataset.tradeTab === tabName);
    });
    [dom.pendingPanel, dom.filledPanel, dom.failedPanel].forEach((p) => {
      if (p) p.classList.remove("is-active");
    });
    const panelMap = { pending: dom.pendingPanel, filled: dom.filledPanel, failed: dom.failedPanel };
    if (panelMap[tabName]) panelMap[tabName].classList.add("is-active");
  }

  /* ── Render helpers ── */
  function renderAccountKpis(account) {
    if (dom.kpiTotalEquity) dom.kpiTotalEquity.textContent = fmtCurrency(account?.total_equity);
    if (dom.kpiAvailableCash) dom.kpiAvailableCash.textContent = fmtCurrency(account?.available_cash);
    if (dom.kpiMarketValue) dom.kpiMarketValue.textContent = fmtCurrency(account?.market_value);
    // Today P&L is not directly available; show positions
    if (dom.kpiTodayPnl) dom.kpiTodayPnl.textContent = account ? `${account.position_count} 持仓` : "-";
  }

  function renderConnectionStatus(config) {
    if (!dom.connectionIndicator) return;
    let status = "unknown", text = "未配置";
    if (config?.enabled) {
      const cs = config.connection_status || "";
      if (cs.includes("connected") || cs.includes("success") || cs.includes("ok")) {
        status = "connected"; text = "已连接";
      } else if (cs.includes("error") || cs.includes("fail")) {
        status = "disconnected"; text = "连接异常";
      } else {
        status = "unknown"; text = config.connection_status || "状态未知";
      }
    } else {
      status = "disconnected"; text = "未启用";
    }
    dom.connectionIndicator.dataset.status = status;
    if (dom.connectionText) dom.connectionText.textContent = `MyQuant: ${text}`;
  }

  function dataSourceBadge(ds) {
    const label = DATA_SOURCE_LABELS[ds] || ds || "-";
    const tone = DATA_SOURCE_TONES[ds] || "neutral";
    return `<span class="table-badge" data-tone="${tone}">${esc(label)}</span>`;
  }

  function renderOrderTable(tbody, orders, emptyMsg) {
    if (!tbody) return;
    if (!orders || !orders.length) {
      tbody.innerHTML = `<tr><td colspan="8" class="empty-row">${esc(emptyMsg)}</td></tr>`;
      return;
    }
    tbody.innerHTML = orders.map((o) => {
      const side = o.order_side === "BUY" ? "买入" : o.order_side === "SELL" ? "卖出" : o.order_side;
      const statusTone = o.order_status?.includes("filled") ? "positive" : o.order_status?.includes("fail") || o.order_status?.includes("cancel") ? "negative" : "warning";
      return `<tr>
        <td>${esc(fmtDateTime(o.submitted_at))}</td>
        <td>${esc(o.symbol)}</td>
        <td>${esc(o.strategy_template || "-")}</td>
        <td>${side}</td>
        <td>${o.requested_quantity}</td>
        <td><span class="table-badge" data-tone="${statusTone}">${esc(o.order_status)}</span></td>
        <td>${dataSourceBadge(o.data_source)}</td>
        <td>${esc(o.provider_order_id || "-")}</td>
      </tr>`;
    }).join("");
  }

  function renderPositions(items) {
    if (!dom.positionsBody) return;
    if (!items || !items.length) {
      dom.positionsBody.innerHTML = `<tr><td colspan="7" class="empty-row">暂无活跃持仓</td></tr>`;
      if (dom.positionsFooter) dom.positionsFooter.style.display = "none";
      return;
    }
    let totalPnl = 0;
    dom.positionsBody.innerHTML = items.map((p) => {
      const pnl = p.unrealized_pnl;
      if (pnl != null) totalPnl += pnl;
      const pnlTone = pnl > 0 ? "positive" : pnl < 0 ? "negative" : "neutral";
      return `<tr>
        <td>${esc(p.symbol)}</td>
        <td>${esc(p.strategy_name || "-")}</td>
        <td>${p.quantity}</td>
        <td>${p.avg_cost != null ? Number(p.avg_cost).toFixed(2) : "-"}</td>
        <td>${p.current_price != null ? Number(p.current_price).toFixed(2) : "-"}</td>
        <td><span data-tone="${pnlTone}">${pnl != null ? fmtCurrency(pnl) : "-"}</span></td>
        <td>${dataSourceBadge(p.data_source)}</td>
      </tr>`;
    }).join("");
    if (dom.positionsFooter && dom.positionsTotalPnl) {
      dom.positionsFooter.style.display = "";
      const tone = totalPnl > 0 ? "positive" : totalPnl < 0 ? "negative" : "neutral";
      dom.positionsTotalPnl.innerHTML = `<strong data-tone="${tone}">${fmtCurrency(totalPnl)}</strong>`;
    }
  }

  async function loadPositions() {
    try {
      const res = await requestJson("/api/strategy/positions");
      renderPositions(res.items || []);
    } catch {
      renderPositions([]);
    }
  }

  async function handleSyncStatus() {
    if (dom.syncStatusBtn) dom.syncStatusBtn.disabled = true;
    try {
      const res = await requestJson("/api/simulator/sync-status", { method: "POST" });
      const msg = `同步完成：检查 ${res.checked || 0} 条，更新 ${res.updated || 0} 条`;
      if (window._toast) window._toast.success(msg);
      if (dom.lastSyncTime) dom.lastSyncTime.textContent = `上次同步：${new Date().toLocaleTimeString()}`;
      await loadConsoleData();
      await loadPositions();
    } catch (err) {
      if (window._toast) window._toast.error("同步失败：" + (err.message || err));
    } finally {
      if (dom.syncStatusBtn) dom.syncStatusBtn.disabled = false;
    }
  }

  function renderPendingOrders(orders) {
    if (!dom.pendingBody) return;
    if (!orders || !orders.length) {
      dom.pendingBody.innerHTML = `<div class="empty-state">暂无待确认订单</div>`;
      return;
    }
    dom.pendingBody.innerHTML = orders.map((o) => `
      <div class="pending-order-card">
        <div class="pending-order-info">
          <h5>${esc(o.symbol)} · ${esc(o.strategy_name || "未知策略")}</h5>
          <p>${o.order_side === "BUY" ? "买入" : "卖出"} ${o.requested_quantity} 股 · 限价 ${o.limit_price != null ? o.limit_price : "市价"}</p>
          <p>触发事件: ${esc(o.trigger_event_type || "-")} · ${esc(fmtDateTime(o.created_at))}</p>
        </div>
        <div class="pending-order-actions">
          <button type="button" class="primary-button" data-confirm-event="${o.event_id}">确认提交</button>
          <button type="button" class="secondary-button" data-reject-event="${o.event_id}">拒绝</button>
        </div>
      </div>
    `).join("");
  }

  /* ── Data loading ── */
  async function loadConsoleData() {
    try {
      const [stateRes, ordersRes] = await Promise.all([
        requestJson("/api/simulator/state"),
        requestJson("/api/simulator/orders?limit=50"),
      ]);

      currentMode = stateRes.trading_mode || "manual";
      renderModeButtons();
      renderAccountKpis(stateRes.account);
      renderConnectionStatus(stateRes.config);

      // Split orders by status
      const allOrders = ordersRes.items || [];
      const filled = allOrders.filter((o) => o.order_status?.includes("filled") || o.order_status?.includes("closed") || o.order_status === "completed");
      const failed = allOrders.filter((o) => o.order_status?.includes("fail") || o.order_status?.includes("cancel") || o.order_status?.includes("reject") || o.order_status?.includes("error"));
      const other = allOrders.filter((o) => !filled.includes(o) && !failed.includes(o));

      renderOrderTable(dom.filledBody, filled, "暂无已成交订单");
      renderOrderTable(dom.failedBody, failed, "暂无取消/失败订单");

      // Load positions
      await loadPositions();

      // Load pending orders (manual mode only)
      if (currentMode === "manual") {
        try {
          const pendingRes = await requestJson("/api/simulator/pending-orders");
          renderPendingOrders(pendingRes.items || []);
        } catch {
          renderPendingOrders([]);
        }
      }

    } catch (err) {
      console.warn("[SimulatorConsole] loadConsoleData error:", err);
    }
  }

  /* ── Event handlers ── */
  async function handleConfirmOrder(eventId) {
    try {
      await requestJson(`/api/simulator/events/${eventId}/submit`, { method: "POST" });
      await loadConsoleData();
    } catch (err) {
      if (window._toast) window._toast.error("提交失败：" + (err.message || err));
    }
  }

  function bindEvents() {
    if (!dom.page) return;

    // Mode buttons
    dom.page.addEventListener("click", (e) => {
      const modeBtn = e.target.closest(".trading-mode-btn");
      if (modeBtn) {
        e.preventDefault();
        requestModeSwitch(modeBtn.dataset.mode);
        return;
      }

      // Confirm/reject pending order
      const confirmBtn = e.target.closest("[data-confirm-event]");
      if (confirmBtn) {
        e.preventDefault();
        handleConfirmOrder(Number(confirmBtn.dataset.confirmEvent));
        return;
      }
      const rejectBtn = e.target.closest("[data-reject-event]");
      if (rejectBtn) {
        e.preventDefault();
        // Remove from UI (no backend reject API yet)
        rejectBtn.closest(".pending-order-card")?.remove();
        return;
      }

      // Trade tab switching
      const tradeTab = e.target.closest(".trade-tab-btn");
      if (tradeTab) {
        e.preventDefault();
        switchTradeTab(tradeTab.dataset.tradeTab);
        return;
      }

      // Sync status button
      if (e.target.closest("#sc-sync-status-btn")) {
        e.preventDefault();
        handleSyncStatus();
        return;
      }

      // Page navigation
      const pageTarget = e.target.closest("[data-page-target]");
      if (pageTarget) {
        e.preventDefault();
        if (typeof handlePageSwitchRequest === "function") {
          handlePageSwitchRequest(pageTarget.dataset.pageTarget);
        }
      }
    });

    // Confirm dialog
    if (dom.confirmOk) {
      dom.confirmOk.addEventListener("click", () => {
        dom.confirmDialog?.close();
        if (pendingSwitchMode) doModeSwitch(pendingSwitchMode);
        pendingSwitchMode = null;
      });
    }
    if (dom.confirmCancel) {
      dom.confirmCancel.addEventListener("click", () => {
        dom.confirmDialog?.close();
        pendingSwitchMode = null;
      });
    }
    if (dom.confirmDialog) {
      dom.confirmDialog.addEventListener("click", (e) => {
        if (e.target === dom.confirmDialog) {
          dom.confirmDialog.close();
          pendingSwitchMode = null;
        }
      });
    }
  }

  function startPositionsAutoRefresh() {
    if (positionsRefreshTimer) clearInterval(positionsRefreshTimer);
    positionsRefreshTimer = setInterval(() => { loadPositions(); }, 60000);
  }
  function stopPositionsAutoRefresh() {
    if (positionsRefreshTimer) { clearInterval(positionsRefreshTimer); positionsRefreshTimer = null; }
  }

  /* ── Public API (exposed on window for app.js integration) ── */
  window._simulatorConsoleModule = {
    load: function() { loadConsoleData(); startPositionsAutoRefresh(); },
    unload: stopPositionsAutoRefresh,
    init: function() {
      bindEvents();
      switchTradeTab("filled");
    },
  };

  // Auto-init
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => window._simulatorConsoleModule.init());
  } else {
    window._simulatorConsoleModule.init();
  }
})();
