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
    slippageInput: document.getElementById("bt-slippage-input"),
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
  let compareBaseRunId = null;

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
    let slippage = 2.0;
    if (dom.slippageInput) {
      const val = dom.slippageInput.value.trim();
      if (val === "") {
        dom.slippageInput.value = "2.0";
      } else {
        slippage = parseFloat(val);
        if (isNaN(slippage) || slippage < 0) {
          if (window._toast) window._toast.warning("滑点必须是大于等于0的数字");
          return;
        }
      }
    }
    payload.slippage_bps = slippage;

    showLoading(true);
    try {
      const result = await requestJson("/api/backtest/run", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      showLoading(false);
      renderResult(result, versionId);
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
        { label: "滑点", value: fmtBps(result.slippage_bps) },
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
        dom.historyBody.innerHTML = `<tr><td colspan="8" class="empty-row">暂无回测历史</td></tr>`;
        return;
      }
      dom.historyBody.innerHTML = items.map((h) => {
        const pnlTone = h.total_net_pnl > 0 ? "positive" : h.total_net_pnl < 0 ? "negative" : "neutral";
        const runId = String(h.id);
        const btnText = compareBaseRunId === runId ? "取消基准" : (compareBaseRunId ? "与此对比" : "设为对比");
        return `<tr>
          <td>${esc(h.strategy_name)}</td>
          <td>${esc(h.start_date)} → ${esc(h.end_date)}</td>
          <td>${h.total_events}</td>
          <td>${h.completed_trades}</td>
          <td>${fmtPercent(h.win_rate)}</td>
          <td><span data-tone="${pnlTone}">${fmtCurrency(h.total_net_pnl)}</span></td>
          <td>${esc(fmtDt(h.run_at))}</td>
          <td>
            <button type="button" class="secondary-button bt-compare-btn" data-run-id="${esc(runId)}">
              ${btnText}
            </button>
          </td>
        </tr>`;
      }).join("");
      renderHistoryButtons();
    } catch {
      dom.historyBody.innerHTML = `<tr><td colspan="8" class="empty-row">加载失败</td></tr>`;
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

  /* ── Comparison (S11-F2, S11-F3) ── */
  function renderHistoryButtons() {
    if (!dom.historyBody) return;
    const btns = dom.historyBody.querySelectorAll(".bt-compare-btn");
    btns.forEach((btn) => {
      const runId = btn.dataset.runId;
      if (compareBaseRunId === runId) {
        btn.textContent = "取消基准";
      } else if (compareBaseRunId) {
        btn.textContent = "与此对比";
      } else {
        btn.textContent = "设为对比";
      }
    });
  }

  async function doCompare(runIdA, runIdB) {
    showLoading(true);
    try {
      const res = await requestJson("/api/backtest/compare", {
        method: "POST",
        body: JSON.stringify({ run_id_a: runIdA, run_id_b: runIdB })
      });
      showLoading(false);
      renderCompareResult(res);
      if (dom.resultSection) dom.resultSection.style.display = "";
      if (dom.resultContent) dom.resultContent.style.display = "";
    } catch (err) {
      showLoading(false);
      if (window._toast) window._toast.error("对比请求失败：" + (err.message || err));
    }
  }

  function renderCompareResult(res) {
    let container = dom.resultContent?.querySelector(".backtest-compare-section");
    if (!container) {
      container = document.createElement("section");
      container.className = "panel backtest-compare-section";
      container.style.marginBottom = "20px";
      if (dom.resultContent) dom.resultContent.insertBefore(container, dom.resultContent.firstChild);
    }
    const { run_a, run_b, diff } = res;

    function fmtDiff(val, isBps = false, isPercent = false, isCurrency = false, isInt = false) {
      if (val == null) return { text: "-", tone: "neutral" };
      let tone = val > 0 ? "positive" : val < 0 ? "negative" : "neutral";
      let text = val > 0 ? "+" : "";
      if (isBps) text += fmtBps(val);
      else if (isPercent) text += fmtPercent(val);
      else if (isCurrency) text += fmtCurrency(val);
      else if (isInt) text += val;
      else text += fmtNum(val, 2);
      return { text, tone };
    }

    const rows = [
      { label: "总净收益", a: fmtCurrency(run_a.total_net_pnl), b: fmtCurrency(run_b.total_net_pnl), d: fmtDiff(diff.total_net_pnl, false, false, true, false) },
      { label: "胜率", a: fmtPercent(run_a.win_rate), b: fmtPercent(run_b.win_rate), d: fmtDiff(diff.win_rate, false, true, false, false) },
      { label: "最大回撤", a: fmtBps(run_a.max_drawdown_bps), b: fmtBps(run_b.max_drawdown_bps), d: fmtDiff(diff.max_drawdown_bps, true, false, false, false) },
      { label: "夏普比率", a: fmtNum(run_a.sharpe_ratio), b: fmtNum(run_b.sharpe_ratio), d: fmtDiff(diff.sharpe_ratio) },
      { label: "成交交易数", a: run_a.completed_trades, b: run_b.completed_trades, d: fmtDiff(diff.completed_trades, false, false, false, true) },
      { label: "平均收益率", a: fmtBps(run_a.avg_net_return_bps), b: fmtBps(run_b.avg_net_return_bps), d: fmtDiff(diff.avg_net_return_bps, true, false, false, false) },
      { label: "滑点", a: fmtBps(run_a.slippage_bps), b: fmtBps(run_b.slippage_bps), d: fmtDiff(diff.slippage_bps, true, false, false, false) }
    ];

    container.innerHTML = `
      <div class="detail-section-header">
        <div>
          <p class="section-kicker">回测对比</p>
          <h4>正式比对结果</h4>
        </div>
        <button type="button" class="secondary-button" onclick="this.closest('.backtest-compare-section').remove()">关闭对比</button>
      </div>
      <div class="table-wrap">
        <table class="events-table">
          <thead>
            <tr>
              <th>指标</th>
              <th>基准 (A)<br><small>${esc(run_a.strategy_name)} | ${esc(run_a.start_date)}→${esc(run_a.end_date)}</small></th>
              <th>对比 (B)<br><small>${esc(run_b.strategy_name)} | ${esc(run_b.start_date)}→${esc(run_b.end_date)}</small></th>
              <th>差异 (B - A)</th>
            </tr>
          </thead>
          <tbody>
            ${rows.map(r => `
              <tr>
                <td>${r.label}</td>
                <td>${r.a}</td>
                <td>${r.b}</td>
                <td><span data-tone="${r.d.tone}">${r.d.text}</span></td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>
    `;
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
    if (dom.historyBody) {
      dom.historyBody.addEventListener("click", async (e) => {
        const btn = e.target.closest(".bt-compare-btn");
        if (!btn) return;
        const runId = btn.dataset.runId;
        if (compareBaseRunId === runId) {
          compareBaseRunId = null;
          renderHistoryButtons();
          return;
        }
        if (!compareBaseRunId) {
          compareBaseRunId = runId;
          renderHistoryButtons();
          return;
        }
        await doCompare(compareBaseRunId, runId);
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
