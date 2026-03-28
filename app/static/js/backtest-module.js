/* ═══════════════════════════════════════════════════════
   Backtest Module (Task 14)
   Depends on: app.js globals, Chart.js (window.Chart)
   ═══════════════════════════════════════════════════════ */

(function BacktestModule() {
  "use strict";

  const dom = {
    topTabs: document.getElementById("he-top-tabs"),
    tabContentEvent: document.getElementById("he-tab-event"),
    tabContentBacktest: document.getElementById("he-tab-backtest"),
    // Backtest config
    strategySelect: document.getElementById("bt-strategy-select"),
    versionSelect: document.getElementById("bt-version-select"),
    startDate: document.getElementById("bt-start-date"),
    endDate: document.getElementById("bt-end-date"),
    symbolsInput: document.getElementById("bt-symbols-input"),
    runBtn: document.getElementById("bt-run-btn"),
    // Result area
    resultSection: document.getElementById("bt-result-section"),
    loadingArea: document.getElementById("bt-loading"),
    resultContent: document.getElementById("bt-result-content"),
    resultTitle: document.getElementById("bt-result-title"),
    resultVersion: document.getElementById("bt-result-version"),
    kpiGrid: document.getElementById("bt-kpi-grid"),
    curveCanvas: document.getElementById("bt-curve-canvas"),
    tradesBody: document.getElementById("bt-trades-body"),
    // History
    historySection: document.getElementById("bt-history-section"),
    historyBody: document.getElementById("bt-history-body"),
  };

  let curveChart = null;
  let lastResults = []; // for comparison (S4-F3)

  /* ── Helpers ── */
  function esc(v) { return typeof escapeHtml === "function" ? escapeHtml(v) : String(v ?? ""); }
  function fmtCurrency(v) { return typeof formatCurrency === "function" ? formatCurrency(v) : (v == null ? "-" : Number(v).toFixed(2)); }
  function fmtPercent(v) { return v == null ? "-" : `${(Number(v) * 100).toFixed(1)}%`; }
  function fmtBps(v) { return v == null ? "-" : `${Number(v).toFixed(2)}bp`; }
  function fmtNum(v, d) { return v == null ? "-" : Number(v).toFixed(d ?? 2); }
  function fmtDt(v) { return typeof formatDateTime === "function" ? formatDateTime(v) : (v || "-"); }

  /* ── Tab switching ── */
  function switchTab(tabName) {
    if (!dom.topTabs) return;
    dom.topTabs.querySelectorAll(".strategy-top-tab").forEach((t) => {
      t.classList.toggle("is-active", t.dataset.heTab === tabName);
    });
    if (dom.tabContentEvent) dom.tabContentEvent.classList.toggle("is-active", tabName === "event");
    if (dom.tabContentBacktest) dom.tabContentBacktest.classList.toggle("is-active", tabName === "backtest");
    if (tabName === "backtest") initBacktestTab();
  }

  /* ── Initialize backtest tab ── */
  async function initBacktestTab() {
    await loadStrategyOptions();
    setDefaultDates();
    await loadHistory();
  }

  async function loadStrategyOptions() {
    if (!dom.strategySelect) return;
    if (dom.strategySelect.options.length > 1) return; // already loaded
    try {
      const res = await requestJson("/api/strategy/specs");
      const items = res.items || [];
      items.forEach((spec) => {
        const opt = document.createElement("option");
        opt.value = spec.code;
        opt.textContent = `${spec.name}（${spec.category === "avoid" ? "Avoid" : "Income"}）`;
        dom.strategySelect.appendChild(opt);
      });
    } catch { /* silent */ }
  }

  async function loadVersionOptions(strategyKey) {
    if (!dom.versionSelect) return;
    dom.versionSelect.innerHTML = '<option value="">最新活跃版本</option>';
    dom.versionSelect.disabled = true;
    if (!strategyKey) return;
    try {
      const detail = await requestJson(`/api/strategy/specs/${encodeURIComponent(strategyKey)}`);
      const versions = detail.versions || [];
      if (versions.length > 0) {
        versions.forEach((v) => {
          const opt = document.createElement("option");
          opt.value = v.id;
          opt.textContent = `v${v.version_no}${v.is_active ? " (活跃)" : ""}`;
          dom.versionSelect.appendChild(opt);
        });
        dom.versionSelect.disabled = false;
      }
    } catch { /* silent */ }
  }

  function setDefaultDates() {
    if (!dom.startDate || !dom.endDate) return;
    if (dom.endDate.value) return; // already set
    const now = new Date();
    const end = now.toISOString().slice(0, 10);
    const start90 = new Date(now.getTime() - 90 * 86400000).toISOString().slice(0, 10);
    dom.startDate.value = start90;
    dom.endDate.value = end;
  }

  /* ── Run backtest ── */
  async function runBacktest() {
    if (!dom.strategySelect?.value) {
      if (window._toast) window._toast.warning("请先选择策略");
      return;
    }
    const payload = {
      strategy_key: dom.strategySelect.value,
      start_date: dom.startDate?.value || "",
      end_date: dom.endDate?.value || "",
    };
    const versionId = dom.versionSelect?.value;
    if (versionId) payload.version_id = parseInt(versionId, 10);
    const symbolsRaw = dom.symbolsInput?.value?.trim();
    if (symbolsRaw) {
      payload.symbols = symbolsRaw.split(",").map((s) => s.trim()).filter(Boolean);
    }

    showLoading(true);
    try {
      const result = await requestJson("/api/backtest/run", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      showLoading(false);
      renderResult(result, versionId);
      lastResults.push(result);
      if (lastResults.length > 2) lastResults.shift();
      if (lastResults.length >= 2) renderComparison();
      renderBacktestJumpLink(result.strategy_key);
      if (window._toast) window._toast.success(`回测完成 — ${result.completed_trades} 笔交易`);
    } catch (err) {
      showLoading(false);
      if (dom.resultContent) {
        dom.resultContent.style.display = "";
        dom.resultContent.innerHTML = `<div class="empty-state" style="color:var(--md-error)">回测失败：${esc(err.message)}</div>`;
      }
      if (window._toast) window._toast.error("回测执行失败：" + (err.message || err));
    }
    // Refresh history
    await loadHistory();
  }

  function showLoading(show) {
    if (dom.loadingArea) dom.loadingArea.style.display = show ? "" : "none";
    if (dom.resultContent) dom.resultContent.style.display = show ? "none" : "";
    if (dom.resultSection) dom.resultSection.style.display = "";
    if (dom.runBtn) dom.runBtn.disabled = show;
  }

  /* ── Render result ── */
  function renderResult(result, versionId) {
    if (dom.resultTitle) {
      dom.resultTitle.textContent = `${result.strategy_name} · ${result.start_date} → ${result.end_date}`;
    }
    if (dom.resultVersion) {
      dom.resultVersion.textContent = versionId ? `策略版本 ID: ${versionId}` : "使用最新活跃版本";
    }

    // KPIs
    if (dom.kpiGrid) {
      const pnlTone = result.total_net_pnl > 0 ? "positive" : result.total_net_pnl < 0 ? "negative" : "neutral";
      const kpis = [
        { label: "总净收益", value: fmtCurrency(result.total_net_pnl), tone: pnlTone },
        { label: "胜率", value: fmtPercent(result.win_rate) },
        { label: "最大回撤", value: fmtBps(result.max_drawdown_bps) },
        { label: "夏普比率", value: result.sharpe_ratio != null ? fmtNum(result.sharpe_ratio) : "-" },
        { label: "总事件数", value: result.total_events },
        { label: "成交交易", value: `${result.winning_trades}/${result.completed_trades}` },
        { label: "平均收益率", value: fmtBps(result.avg_net_return_bps) },
        { label: "评估标的", value: result.symbols_evaluated?.length || 0 },
      ];
      dom.kpiGrid.innerHTML = kpis.map((k) =>
        `<div class="metric-box"><span>${esc(k.label)}</span><strong ${k.tone ? `data-tone="${k.tone}"` : ""}>${esc(String(k.value))}</strong></div>`
      ).join("");
    }

    // Equity curve
    renderEquityCurve(result.equity_curve || []);

    // Trades table
    renderTradesTable(result.trades || []);
  }

  function renderEquityCurve(curveData) {
    if (!dom.curveCanvas || typeof Chart === "undefined") return;
    if (curveChart) curveChart.destroy();
    if (!curveData.length) return;

    curveChart = new Chart(dom.curveCanvas, {
      type: "line",
      data: {
        labels: curveData.map((p) => p.date),
        datasets: [{
          label: "累计净收益",
          data: curveData.map((p) => p.cumulative_pnl),
          borderColor: "rgba(120, 86, 0, 0.9)",
          backgroundColor: "rgba(120, 86, 0, 0.08)",
          fill: true,
          tension: 0.3,
          pointRadius: 2,
          borderWidth: 2,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: { legend: { display: false } },
        scales: {
          x: { grid: { display: false }, ticks: { font: { size: 10 }, maxTicksLimit: 12 } },
          y: { grid: { color: "rgba(211,196,175,0.15)" }, ticks: { font: { size: 10 } } },
        },
      },
    });
  }

  function renderTradesTable(trades) {
    if (!dom.tradesBody) return;
    if (!trades.length) {
      dom.tradesBody.innerHTML = `<tr><td colspan="8" class="empty-row">本次回测未产生交易记录</td></tr>`;
      return;
    }
    dom.tradesBody.innerHTML = trades.map((t) => {
      const pnlTone = (t.net_pnl ?? 0) > 0 ? "positive" : (t.net_pnl ?? 0) < 0 ? "negative" : "neutral";
      return `<tr>
        <td>${esc(t.symbol)}</td>
        <td>${esc(t.event_type)}</td>
        <td>${esc(t.trade_date)}</td>
        <td>${t.entry_price != null ? fmtNum(t.entry_price) : "-"}</td>
        <td>${t.exit_price != null ? fmtNum(t.exit_price) : "-"}</td>
        <td>${t.quantity}</td>
        <td><span data-tone="${pnlTone}">${fmtCurrency(t.net_pnl)}</span></td>
        <td>${t.holding_days != null ? t.holding_days + "天" : "-"}</td>
      </tr>`;
    }).join("");
  }

  /* ── History ── */
  async function loadHistory() {
    if (!dom.historyBody) return;
    try {
      const res = await requestJson("/api/backtest/history?limit=10");
      const items = res.items || [];
      if (!items.length) {
        dom.historyBody.innerHTML = `<tr><td colspan="7" class="empty-row">暂无回测历史</td></tr>`;
        return;
      }
      dom.historyBody.innerHTML = items.map((h) => {
        const pnlTone = h.total_net_pnl > 0 ? "positive" : h.total_net_pnl < 0 ? "negative" : "neutral";
        return `<tr>
          <td>${esc(h.strategy_name)}</td>
          <td>${esc(h.start_date)} → ${esc(h.end_date)}</td>
          <td>${h.total_events}</td>
          <td>${h.completed_trades}</td>
          <td>${fmtPercent(h.win_rate)}</td>
          <td><span data-tone="${pnlTone}">${fmtCurrency(h.total_net_pnl)}</span></td>
          <td>${esc(fmtDt(h.run_at))}</td>
        </tr>`;
      }).join("");
    } catch {
      dom.historyBody.innerHTML = `<tr><td colspan="7" class="empty-row">加载失败</td></tr>`;
    }
  }

  /* ── Jump link after backtest completion ── */
  function renderBacktestJumpLink(strategyKey) {
    if (!dom.resultContent) return;
    const existing = dom.resultContent.querySelector(".backtest-jump-link");
    if (existing) existing.remove();
    if (!strategyKey) return;
    const link = document.createElement("div");
    link.className = "backtest-jump-link";
    link.style.cssText = "margin-top:12px;text-align:right;";
    link.innerHTML = `<button type="button" class="secondary-button" data-jump-strategy="${esc(strategyKey)}">查看该策略表现 →</button>`;
    link.querySelector("button").addEventListener("click", () => {
      if (typeof activatePage === "function") activatePage("strategies");
    });
    dom.resultContent.appendChild(link);
  }

  /* ── Comparison (S4-F3) ── */
  function renderComparison() {
    const existing = dom.resultContent?.querySelector(".backtest-compare-section");
    if (existing) existing.remove();
    if (lastResults.length < 2 || !dom.resultContent) return;
    const a = lastResults[0];
    const b = lastResults[1];
    const rows = [
      ["总净收益", fmtCurrency(a.total_net_pnl), fmtCurrency(b.total_net_pnl)],
      ["胜率", fmtPercent(a.win_rate), fmtPercent(b.win_rate)],
      ["最大回撤", fmtBps(a.max_drawdown_bps), fmtBps(b.max_drawdown_bps)],
      ["夏普比率", fmtNum(a.sharpe_ratio), fmtNum(b.sharpe_ratio)],
      ["成交交易", `${a.completed_trades}`, `${b.completed_trades}`],
    ];
    const section = document.createElement("section");
    section.className = "panel backtest-compare-section";
    section.innerHTML = `
      <div class="detail-section-header"><div><p class="section-kicker">回测对比</p><h4>最近两次回测结果对比</h4></div></div>
      <div class="table-wrap"><table class="events-table"><thead><tr>
        <th>指标</th><th>${esc(a.strategy_name)}<br><small>${a.start_date}→${a.end_date}</small></th><th>${esc(b.strategy_name)}<br><small>${b.start_date}→${b.end_date}</small></th>
      </tr></thead><tbody>
        ${rows.map(r => `<tr><td>${r[0]}</td><td>${r[1]}</td><td>${r[2]}</td></tr>`).join("")}
      </tbody></table></div>`;
    dom.resultContent.appendChild(section);
  }

  /* ── Event binding ── */
  function bindEvents() {
    if (dom.topTabs) {
      dom.topTabs.addEventListener("click", (e) => {
        const tab = e.target.closest(".strategy-top-tab");
        if (tab) switchTab(tab.dataset.heTab);
      });
    }
    if (dom.runBtn) {
      dom.runBtn.addEventListener("click", (e) => {
        e.preventDefault();
        runBacktest();
      });
    }
    if (dom.strategySelect) {
      dom.strategySelect.addEventListener("change", () => {
        loadVersionOptions(dom.strategySelect.value);
      });
    }
  }

  /* ── Public API ── */
  window._backtestModule = {
    load: initBacktestTab,
    switchTab: switchTab,
    init: bindEvents,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindEvents);
  } else {
    bindEvents();
  }
})();
