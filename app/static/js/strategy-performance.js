/* ═══════════════════════════════════════════════════════
   Strategy Performance Module (Task 12)
   Depends on: app.js globals, Chart.js (window.Chart)
   ═══════════════════════════════════════════════════════ */

(function StrategyPerformanceModule() {
  "use strict";

  const dom = {
    topTabList: document.getElementById("strategy-top-tabs"),
    tabContentList: document.getElementById("strategy-tab-content-list"),
    tabContentPerformance: document.getElementById("strategy-tab-performance"),
    rankingGrid: document.getElementById("perf-ranking-grid"),
    compareSelector: document.getElementById("perf-compare-selector"),
    compareBtn: document.getElementById("perf-compare-btn"),
    radarCanvas: document.getElementById("perf-radar-canvas"),
    barCanvas: document.getElementById("perf-bar-canvas"),
    drillPanel: document.getElementById("perf-drill-panel"),
    drillTitle: document.getElementById("perf-drill-title"),
    drillClose: document.getElementById("perf-drill-close"),
    drillKpis: document.getElementById("perf-drill-kpis"),
    drillCurveCanvas: document.getElementById("perf-drill-curve-canvas"),
    drillTradesBody: document.getElementById("perf-drill-trades-body"),
    compareChartsRow: document.getElementById("perf-compare-charts-row"),
  };

  let performanceData = [];
  let selectedCompareKeys = new Set();
  let radarChart = null;
  let barChart = null;
  let drillCurveChart = null;
  let selectedDrillKey = null;

  /* ── Helpers ── */
  function esc(v) { return typeof escapeHtml === "function" ? escapeHtml(v) : String(v ?? ""); }
  function fmtCurrency(v) { return typeof formatCurrency === "function" ? formatCurrency(v) : (v == null ? "-" : Number(v).toFixed(2)); }
  function fmtPercent(v) { return v == null ? "-" : `${(Number(v) * 100).toFixed(1)}%`; }
  function fmtBps(v) { return v == null ? "-" : `${Number(v).toFixed(2)}bp`; }
  function fmtNum(v, d) { return v == null ? "-" : Number(v).toFixed(d ?? 2); }
  function fmtDt(v) { return typeof formatDateTime === "function" ? formatDateTime(v) : (v || "-"); }

  const CHART_COLORS = [
    "rgba(120, 86, 0, 0.85)",
    "rgba(8, 94, 162, 0.85)",
    "rgba(16, 185, 129, 0.85)",
    "rgba(239, 68, 68, 0.85)",
    "rgba(124, 58, 237, 0.85)",
    "rgba(245, 158, 11, 0.85)",
  ];

  function getColor(i) { return CHART_COLORS[i % CHART_COLORS.length]; }

  /* ── Tab switching (list vs performance) ── */
  function switchTopTab(tabName) {
    if (!dom.topTabList) return;
    dom.topTabList.querySelectorAll(".strategy-top-tab").forEach((t) => {
      t.classList.toggle("is-active", t.dataset.strategyTopTab === tabName);
    });
    document.querySelectorAll(".strategy-tab-content").forEach((c) => {
      c.classList.toggle("is-active", c.dataset.strategyTabContent === tabName);
    });
    if (tabName === "performance") loadPerformanceData();
    if (tabName === "deviation" && window._deviationAnalysisModule) window._deviationAnalysisModule.load();
    if (tabName === "optimizer" && window._strategyOptimizerModule) window._strategyOptimizerModule.load();
  }

  /* ── Load ranking data ── */
  async function loadPerformanceData() {
    if (!dom.rankingGrid) return;
    dom.rankingGrid.innerHTML = `<div class="empty-state">加载策略表现数据…</div>`;
    try {
      const res = await requestJson("/api/strategy/performance");
      performanceData = res.items || [];
      renderRankingCards();
      renderCompareSelector();
    } catch (err) {
      dom.rankingGrid.innerHTML = `<div class="empty-state" style="color:var(--md-error)">加载失败：${esc(err.message)}</div>`;
    }
  }

  /* ── Ranking cards ── */
  function renderRankingCards() {
    if (!dom.rankingGrid) return;
    if (!performanceData.length) {
      dom.rankingGrid.innerHTML = `<div class="empty-state">暂无策略表现数据。请先运行历史评估或回测以生成交易记录。</div>`;
      return;
    }
    dom.rankingGrid.innerHTML = performanceData.map((s, idx) => {
      const pnlTone = s.total_pnl > 0 ? "positive" : s.total_pnl < 0 ? "negative" : "neutral";
      const catLabel = s.category === "avoid" ? "Avoid" : s.category === "income" ? "Income" : (s.category || "-");
      const catClass = s.category === "avoid" ? "strategy-type-badge--avoid" : "strategy-type-badge--income";
      return `
        <article class="performance-card ${selectedDrillKey === s.strategy_key ? 'is-selected' : ''}" data-perf-key="${esc(s.strategy_key)}">
          <div class="performance-card-header">
            <h4>${esc(s.strategy_name)}</h4>
            <span class="strategy-type-badge ${catClass}">${catLabel}</span>
          </div>
          <div class="performance-card-metrics">
            <div class="perf-metric">
              <span class="perf-value" data-tone="${pnlTone}">${fmtCurrency(s.total_pnl)}</span>
              <span class="perf-label">总收益</span>
            </div>
            <div class="perf-metric">
              <span class="perf-value">${fmtPercent(s.win_rate)}</span>
              <span class="perf-label">胜率</span>
            </div>
            <div class="perf-metric">
              <span class="perf-value">${s.trade_count}</span>
              <span class="perf-label">交易次数</span>
            </div>
          </div>
          <div class="performance-card-metrics">
            <div class="perf-metric">
              <span class="perf-value">${fmtBps(s.max_drawdown_bps)}</span>
              <span class="perf-label">最大回撤</span>
            </div>
            <div class="perf-metric">
              <span class="perf-value">${s.sharpe_ratio != null ? fmtNum(s.sharpe_ratio) : '-'}</span>
              <span class="perf-label">夏普比率</span>
            </div>
            <div class="perf-metric">
              <span class="perf-value">${s.avg_holding_minutes != null ? fmtNum(s.avg_holding_minutes, 0) + '分' : '-'}</span>
              <span class="perf-label">平均持仓</span>
            </div>
          </div>
        </article>`;
    }).join("");
  }

  /* ── Compare selector ── */
  function renderCompareSelector() {
    if (!dom.compareSelector) return;
    dom.compareSelector.innerHTML = performanceData.map((s) => {
      const sel = selectedCompareKeys.has(s.strategy_key) ? "is-selected" : "";
      return `<button type="button" class="compare-chip ${sel}" data-compare-key="${esc(s.strategy_key)}">${esc(s.strategy_name)}</button>`;
    }).join("");
  }

  async function runCompare() {
    const keys = Array.from(selectedCompareKeys);
    if (keys.length < 2) {
      if (window._toast) window._toast.warning("请至少选择 2 个策略进行对比");
      return;
    }
    if (!dom.compareChartsRow) return;
    dom.compareChartsRow.style.display = "";
    try {
      const res = await requestJson("/api/strategy/compare", {
        method: "POST",
        body: JSON.stringify({ strategy_keys: keys }),
      });
      renderRadarChart(res.items || []);
      renderBarChart(res.items || []);
    } catch (err) {
      console.warn("[StrategyPerformance] compare error:", err);
    }
  }

  /* ── Chart.js: Radar ── */
  function renderRadarChart(items) {
    if (!dom.radarCanvas || typeof Chart === "undefined") return;
    if (radarChart) radarChart.destroy();
    const labels = items[0]?.radar?.map((d) => d.label) || ["收益", "胜率", "回撤", "夏普", "频率"];
    const datasets = items.map((item, i) => ({
      label: item.strategy_name,
      data: item.radar?.map((d) => d.value) || [],
      borderColor: getColor(i),
      backgroundColor: getColor(i).replace("0.85", "0.12"),
      pointBackgroundColor: getColor(i),
      borderWidth: 2,
      pointRadius: 3,
    }));
    radarChart = new Chart(dom.radarCanvas, {
      type: "radar",
      data: { labels, datasets },
      options: {
        responsive: true,
        maintainAspectRatio: true,
        plugins: { legend: { position: "bottom", labels: { font: { family: "'Work Sans', sans-serif", size: 11 } } } },
        scales: { r: { beginAtZero: true, max: 1, ticks: { display: false }, grid: { color: "rgba(211,196,175,0.2)" }, pointLabels: { font: { family: "'Work Sans', sans-serif", size: 12 } } } },
      },
    });
  }

  /* ── Chart.js: Bar ── */
  function renderBarChart(items) {
    if (!dom.barCanvas || typeof Chart === "undefined") return;
    if (barChart) barChart.destroy();
    const metrics = ["total_pnl", "win_rate", "trade_count"];
    const metricLabels = ["总收益", "胜率", "交易次数"];
    const datasets = items.map((item, i) => ({
      label: item.strategy_name,
      data: metrics.map((m) => item[m] ?? 0),
      backgroundColor: getColor(i),
      borderRadius: 4,
    }));
    barChart = new Chart(dom.barCanvas, {
      type: "bar",
      data: { labels: metricLabels, datasets },
      options: {
        responsive: true,
        maintainAspectRatio: true,
        plugins: { legend: { position: "bottom", labels: { font: { family: "'Work Sans', sans-serif", size: 11 } } } },
        scales: { y: { beginAtZero: true, grid: { color: "rgba(211,196,175,0.15)" } } },
      },
    });
  }

  /* ── Drill-down detail ── */
  async function openDrill(strategyKey) {
    selectedDrillKey = strategyKey;
    renderRankingCards(); // highlight
    if (!dom.drillPanel) return;
    dom.drillPanel.style.display = "";
    dom.drillPanel.scrollIntoView({ behavior: "smooth", block: "start" });

    try {
      const [perfRes, tradesRes] = await Promise.all([
        requestJson(`/api/strategy/performance/${encodeURIComponent(strategyKey)}`),
        requestJson(`/api/strategy/performance/${encodeURIComponent(strategyKey)}/trades?limit=30`),
      ]);
      renderDrillKpis(perfRes.summary);
      renderDrillCurve(perfRes.equity_curve || []);
      renderDrillTrades(tradesRes.items || []);
      if (dom.drillTitle) dom.drillTitle.textContent = perfRes.summary.strategy_name;
    } catch (err) {
      if (dom.drillKpis) dom.drillKpis.innerHTML = `<div class="empty-state" style="color:var(--md-error)">加载失败：${esc(err.message)}</div>`;
    }
  }

  function closeDrill() {
    selectedDrillKey = null;
    renderRankingCards();
    if (dom.drillPanel) dom.drillPanel.style.display = "none";
  }

  function renderDrillKpis(summary) {
    if (!dom.drillKpis) return;
    const items = [
      { label: "总收益", value: fmtCurrency(summary.total_pnl), tone: summary.total_pnl > 0 ? "positive" : summary.total_pnl < 0 ? "negative" : "neutral" },
      { label: "胜率", value: fmtPercent(summary.win_rate) },
      { label: "最大回撤", value: fmtBps(summary.max_drawdown_bps) },
      { label: "夏普比率", value: summary.sharpe_ratio != null ? fmtNum(summary.sharpe_ratio) : "-" },
      { label: "交易次数", value: summary.trade_count },
      { label: "平均持仓", value: summary.avg_holding_minutes != null ? `${fmtNum(summary.avg_holding_minutes, 0)} 分钟` : "-" },
    ];
    dom.drillKpis.innerHTML = items.map((i) =>
      `<div class="metric-box"><span>${esc(i.label)}</span><strong ${i.tone ? `data-tone="${i.tone}"` : ""}>${esc(String(i.value))}</strong></div>`
    ).join("");
  }

  function renderDrillCurve(equityCurve) {
    if (!dom.drillCurveCanvas || typeof Chart === "undefined") return;
    if (drillCurveChart) drillCurveChart.destroy();
    if (!equityCurve.length) { return; }
    drillCurveChart = new Chart(dom.drillCurveCanvas, {
      type: "line",
      data: {
        labels: equityCurve.map((p) => p.date),
        datasets: [{
          label: "累计收益",
          data: equityCurve.map((p) => p.cumulative_pnl),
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
          x: { grid: { display: false }, ticks: { font: { size: 10 }, maxTicksLimit: 10 } },
          y: { grid: { color: "rgba(211,196,175,0.15)" }, ticks: { font: { size: 10 } } },
        },
      },
    });
  }

  function renderDrillTrades(trades) {
    if (!dom.drillTradesBody) return;
    if (!trades.length) {
      dom.drillTradesBody.innerHTML = `<tr><td colspan="8" class="empty-row">暂无交易明细</td></tr>`;
      return;
    }
    dom.drillTradesBody.innerHTML = trades.map((t) => {
      const pnlTone = (t.net_pnl ?? 0) > 0 ? "positive" : (t.net_pnl ?? 0) < 0 ? "negative" : "neutral";
      const eventLink = t.event_id && t.event_id > 0
        ? `<a href="#orchestration" class="drill-event-link" data-drill-event-id="${t.event_id}" title="查看事件详情">${esc(t.symbol)}</a>`
        : esc(t.symbol);
      return `<tr>
        <td>${eventLink}</td>
        <td>${esc(t.strategy_name)}</td>
        <td>${esc(t.trade_status)}</td>
        <td>${t.entry_price != null ? fmtNum(t.entry_price) : "-"}</td>
        <td>${t.exit_price != null ? fmtNum(t.exit_price) : "-"}</td>
        <td>${t.quantity}</td>
        <td><span data-tone="${pnlTone}">${fmtCurrency(t.net_pnl)}</span></td>
        <td>${t.holding_minutes != null ? fmtNum(t.holding_minutes, 0) + "分" : "-"}</td>
      </tr>`;
    }).join("");
  }

  /* ── Event binding ── */
  function bindEvents() {
    // Top tabs
    if (dom.topTabList) {
      dom.topTabList.addEventListener("click", (e) => {
        const tab = e.target.closest(".strategy-top-tab");
        if (tab) switchTopTab(tab.dataset.strategyTopTab);
      });
    }

    // Ranking card click => drill
    if (dom.rankingGrid) {
      dom.rankingGrid.addEventListener("click", (e) => {
        const card = e.target.closest(".performance-card");
        if (card) openDrill(card.dataset.perfKey);
      });
    }

    // Drill trade row event link => jump to orchestration
    document.addEventListener("click", (e) => {
      const link = e.target.closest(".drill-event-link");
      if (!link) return;
      e.preventDefault();
      if (typeof activatePage === "function") activatePage("orchestration");
    });

    // Compare chip toggle
    if (dom.compareSelector) {
      dom.compareSelector.addEventListener("click", (e) => {
        const chip = e.target.closest(".compare-chip");
        if (!chip) return;
        const key = chip.dataset.compareKey;
        if (selectedCompareKeys.has(key)) {
          selectedCompareKeys.delete(key);
        } else if (selectedCompareKeys.size < 4) {
          selectedCompareKeys.add(key);
        }
        renderCompareSelector();
      });
    }

    // Compare button
    if (dom.compareBtn) {
      dom.compareBtn.addEventListener("click", () => runCompare());
    }

    // Drill close
    if (dom.drillClose) {
      dom.drillClose.addEventListener("click", () => closeDrill());
    }
  }

  /* ── Public API ── */
  window._strategyPerformanceModule = {
    load: loadPerformanceData,
    switchTab: switchTopTab,
    init: bindEvents,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindEvents);
  } else {
    bindEvents();
  }
})();
