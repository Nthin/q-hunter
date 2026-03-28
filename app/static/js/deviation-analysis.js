/* ═══════════════════════════════════════════════════════
   Deviation Analysis Module (Task 16 — Phase 3A)
   预期 vs 实际偏差分析面板
   Depends on: app.js globals, Chart.js (window.Chart)
   ═══════════════════════════════════════════════════════ */

(function DeviationAnalysisModule() {
  "use strict";

  const dom = {
    scatterCanvas: document.getElementById("deviation-scatter-canvas"),
    summaryCards: document.getElementById("deviation-summary-cards"),
    detailPanel: document.getElementById("deviation-detail-panel"),
    detailTitle: document.getElementById("deviation-detail-title"),
    detailClose: document.getElementById("deviation-detail-close"),
    detailContent: document.getElementById("deviation-detail-content"),
  };

  let scatterChart = null;
  let scatterData = [];

  function esc(v) { return typeof escapeHtml === "function" ? escapeHtml(v) : String(v ?? ""); }
  function fmtBps(v) { return v == null ? "-" : `${Number(v).toFixed(2)} bp`; }
  function fmtPct(v) { return v == null ? "-" : `${Number(v).toFixed(1)}%`; }

  const CAT_COLORS = {
    avoid: "rgba(186, 26, 26, 0.75)",
    income: "rgba(120, 86, 0, 0.85)",
    default: "rgba(94, 94, 94, 0.7)",
  };

  async function loadScatterData() {
    if (!dom.scatterCanvas) return;
    try {
      const res = await requestJson("/api/strategy/deviation/scatter");
      scatterData = res.scatter_points || [];
      renderScatterChart(scatterData);
      renderSummary(res.summary);
    } catch (err) {
      console.warn("[DeviationAnalysis] load error:", err);
    }
  }

  function renderScatterChart(points) {
    if (!dom.scatterCanvas || typeof Chart === "undefined") return;
    if (scatterChart) scatterChart.destroy();

    const withExpected = points.filter((p) => p.expected_bps != null);
    const datasets = [];

    // Group by category
    const groups = {};
    withExpected.forEach((p) => {
      const cat = p.category || "default";
      if (!groups[cat]) groups[cat] = [];
      groups[cat].push(p);
    });

    Object.entries(groups).forEach(([cat, pts]) => {
      datasets.push({
        label: cat === "avoid" ? "Avoid" : cat === "income" ? "Income" : cat,
        data: pts.map((p) => ({ x: p.expected_bps, y: p.actual_bps, key: p.strategy_key, name: p.strategy_name })),
        backgroundColor: CAT_COLORS[cat] || CAT_COLORS.default,
        pointRadius: 6,
        pointHoverRadius: 9,
      });
    });

    // Compute diagonal line range
    const allVals = withExpected.flatMap((p) => [p.expected_bps, p.actual_bps]);
    const minVal = Math.min(...allVals, 0);
    const maxVal = Math.max(...allVals, 10);
    const pad = (maxVal - minVal) * 0.1 || 5;

    scatterChart = new Chart(dom.scatterCanvas, {
      type: "scatter",
      data: { datasets },
      options: {
        responsive: true,
        maintainAspectRatio: true,
        plugins: {
          legend: { position: "bottom", labels: { font: { family: "'Work Sans', sans-serif", size: 11 } } },
          tooltip: {
            callbacks: {
              label: (ctx) => {
                const pt = ctx.raw;
                return `${pt.name}: 预期 ${pt.x} bp → 实际 ${pt.y} bp`;
              },
            },
          },
          annotation: {
            annotations: {
              diagonalLine: {
                type: "line",
                xMin: minVal - pad,
                xMax: maxVal + pad,
                yMin: minVal - pad,
                yMax: maxVal + pad,
                borderColor: "rgba(211,196,175,0.5)",
                borderWidth: 1,
                borderDash: [6, 4],
                label: { display: false },
              },
            },
          },
        },
        scales: {
          x: {
            title: { display: true, text: "预期收益 (bp)", font: { family: "'Work Sans', sans-serif", size: 12 } },
            grid: { color: "rgba(211,196,175,0.15)" },
          },
          y: {
            title: { display: true, text: "实际收益 (bp)", font: { family: "'Work Sans', sans-serif", size: 12 } },
            grid: { color: "rgba(211,196,175,0.15)" },
          },
        },
        onClick: (_evt, elements) => {
          if (elements.length > 0) {
            const idx = elements[0].index;
            const dsIdx = elements[0].datasetIndex;
            const pt = scatterChart.data.datasets[dsIdx].data[idx];
            if (pt && pt.key) openDetail(pt.key);
          }
        },
      },
    });
  }

  function renderSummary(summary) {
    if (!dom.summaryCards) return;
    const items = [
      { label: "平均偏差", value: fmtBps(summary.avg_deviation_bps) },
      { label: "最大正偏差", value: summary.max_positive_deviation_key ? `${esc(summary.max_positive_deviation_key)} (${fmtBps(summary.max_positive_deviation_bps)})` : "-" },
      { label: "最大负偏差", value: summary.max_negative_deviation_key ? `${esc(summary.max_negative_deviation_key)} (${fmtBps(summary.max_negative_deviation_bps)})` : "-" },
      { label: "已设预期", value: `${summary.strategies_with_expected} / ${summary.strategies_total}` },
    ];
    dom.summaryCards.innerHTML = items.map((i) =>
      `<div class="metric-box"><span>${esc(i.label)}</span><strong>${i.value}</strong></div>`
    ).join("");
  }

  async function openDetail(strategyKey) {
    if (!dom.detailPanel) return;
    dom.detailPanel.style.display = "";
    try {
      const res = await requestJson(`/api/strategy/deviation/${encodeURIComponent(strategyKey)}`);
      if (dom.detailTitle) dom.detailTitle.textContent = res.strategy_name;
      renderDetailContent(res);
    } catch (err) {
      if (dom.detailContent) dom.detailContent.innerHTML = `<div class="empty-state" style="color:var(--md-error)">加载失败</div>`;
    }
  }

  function renderDetailContent(detail) {
    if (!dom.detailContent) return;
    const trendIcon = detail.trend === "improving" ? "📈" : detail.trend === "deteriorating" ? "📉" : "➡️";
    let html = `
      <div class="deviation-detail-kpis">
        <div class="metric-box"><span>预期收益</span><strong>${fmtBps(detail.expected_bps)}</strong></div>
        <div class="metric-box"><span>实际收益</span><strong>${fmtBps(detail.actual_bps)}</strong></div>
        <div class="metric-box"><span>偏差</span><strong>${fmtBps(detail.deviation_bps)}</strong></div>
        <div class="metric-box"><span>趋势</span><strong>${trendIcon} ${esc(detail.trend)}</strong></div>
      </div>`;

    if (detail.attributions && detail.attributions.length) {
      html += `<h4 style="margin:16px 0 8px">偏差归因</h4><div class="attribution-list">`;
      detail.attributions.forEach((a) => {
        html += `<div class="attribution-item">
          <strong>${esc(a.factor_name)}</strong>
          <span>${esc(a.description)}</span>
        </div>`;
      });
      html += `</div>`;
    }

    dom.detailContent.innerHTML = html;
  }

  function closeDetail() {
    if (dom.detailPanel) dom.detailPanel.style.display = "none";
  }

  function bindEvents() {
    if (dom.detailClose) dom.detailClose.addEventListener("click", closeDetail);
  }

  window._deviationAnalysisModule = {
    load: loadScatterData,
    init: bindEvents,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindEvents);
  } else {
    bindEvents();
  }
})();
