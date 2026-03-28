/* ═══════════════════════════════════════════════════════
   Strategy Optimizer Module (Task 17 — Phase 3B)
   策略优化建议引擎面板
   Depends on: app.js globals
   ═══════════════════════════════════════════════════════ */

(function StrategyOptimizerModule() {
  "use strict";

  const dom = {
    dashboardGrid: document.getElementById("optimizer-dashboard-grid"),
    alertsBadge: document.getElementById("optimizer-alerts-badge"),
    topIssues: document.getElementById("optimizer-top-issues"),
    detailPanel: document.getElementById("optimizer-detail-panel"),
    detailTitle: document.getElementById("optimizer-detail-title"),
    detailClose: document.getElementById("optimizer-detail-close"),
    detailContent: document.getElementById("optimizer-detail-content"),
  };

  let dashboardData = null;

  function esc(v) { return typeof escapeHtml === "function" ? escapeHtml(v) : String(v ?? ""); }
  function fmtPct(v) { return v == null ? "-" : `${(Number(v) * 100).toFixed(1)}%`; }

  function healthColor(score) {
    if (score >= 70) return "var(--md-tertiary, #085ea2)";
    if (score >= 40) return "var(--md-primary, #986d00)";
    return "var(--md-error, #ba1a1a)";
  }

  function healthLabel(score) {
    if (score >= 70) return "健康";
    if (score >= 40) return "注意";
    return "警告";
  }

  function trendIcon(trend) {
    if (trend === "improving") return "📈";
    if (trend === "deteriorating") return "📉";
    return "➡️";
  }

  function severityClass(severity) {
    if (severity === "critical") return "suggestion-critical";
    if (severity === "warning") return "suggestion-warning";
    return "suggestion-info";
  }

  async function loadDashboard() {
    if (!dom.dashboardGrid) return;
    dom.dashboardGrid.innerHTML = `<div class="empty-state">加载优化建议…</div>`;
    try {
      const res = await requestJson("/api/strategy/optimizer/dashboard");
      dashboardData = res;
      renderDashboard(res);
    } catch (err) {
      dom.dashboardGrid.innerHTML = `<div class="empty-state" style="color:var(--md-error)">加载失败：${esc(err.message)}</div>`;
    }
  }

  function renderDashboard(data) {
    if (!dom.dashboardGrid) return;

    if (dom.alertsBadge) {
      dom.alertsBadge.textContent = data.alerts_count > 0 ? data.alerts_count : "";
      dom.alertsBadge.style.display = data.alerts_count > 0 ? "" : "none";
    }

    if (dom.topIssues && data.top_issues.length) {
      dom.topIssues.innerHTML = data.top_issues.map((issue) =>
        `<div class="top-issue-item">⚠️ ${esc(issue)}</div>`
      ).join("");
      dom.topIssues.style.display = "";
    } else if (dom.topIssues) {
      dom.topIssues.style.display = "none";
    }

    if (!data.reports.length) {
      dom.dashboardGrid.innerHTML = `<div class="empty-state">暂无策略数据</div>`;
      return;
    }

    dom.dashboardGrid.innerHTML = data.reports.map((r) => {
      const color = healthColor(r.health_score);
      const label = healthLabel(r.health_score);
      return `
        <article class="optimizer-card" data-optimizer-key="${esc(r.strategy_key)}" style="border-left: 4px solid ${color}">
          <div class="optimizer-card-header">
            <h4>${esc(r.strategy_name)}</h4>
            <span class="optimizer-health-badge" style="background:${color};color:#fff">${r.health_score} — ${label}</span>
          </div>
          <div class="optimizer-card-metrics">
            <span>胜率 ${fmtPct(r.win_rate)}</span>
            <span>交易 ${r.trade_count} 笔</span>
            <span>${trendIcon(r.trend)} ${esc(r.trend)}</span>
            ${r.alerts_count > 0 ? `<span class="optimizer-alert-count">⚠️ ${r.alerts_count}</span>` : ""}
          </div>
        </article>`;
    }).join("");
  }

  async function openDetail(strategyKey) {
    if (!dom.detailPanel) return;
    dom.detailPanel.style.display = "";
    try {
      const res = await requestJson(`/api/strategy/optimizer/${encodeURIComponent(strategyKey)}`);
      if (dom.detailTitle) dom.detailTitle.textContent = res.strategy_name;
      renderDetailContent(res, strategyKey);
    } catch (err) {
      if (dom.detailContent) dom.detailContent.innerHTML = `<div class="empty-state" style="color:var(--md-error)">加载失败</div>`;
    }
  }

  function renderDetailContent(report, strategyKey) {
    if (!dom.detailContent) return;
    let html = `
      <div class="optimizer-detail-kpis">
        <div class="metric-box"><span>健康评分</span><strong style="color:${healthColor(report.health_score)}">${report.health_score}</strong></div>
        <div class="metric-box"><span>胜率</span><strong>${fmtPct(report.win_rate)}</strong></div>
        <div class="metric-box"><span>夏普比率</span><strong>${report.sharpe_ratio != null ? report.sharpe_ratio.toFixed(2) : "-"}</strong></div>
        <div class="metric-box"><span>趋势</span><strong>${trendIcon(report.trend)} ${esc(report.trend)}</strong></div>
      </div>`;

    if (report.suggestions && report.suggestions.length) {
      html += `<h4 style="margin:16px 0 8px">优化建议</h4><div class="suggestions-list">`;
      report.suggestions.forEach((s, idx) => {
        html += `
          <div class="suggestion-item ${severityClass(s.severity)}">
            <div class="suggestion-header">
              <strong>${esc(s.title)}</strong>
              <span class="suggestion-severity">${esc(s.severity)}</span>
            </div>
            <p>${esc(s.description)}</p>
            ${s.current_value ? `<div class="suggestion-values">当前: ${esc(s.current_value)} ${s.suggested_value ? `→ 建议: ${esc(s.suggested_value)}` : ""}</div>` : ""}
            <div class="suggestion-actions">
              <button type="button" class="btn-suggestion-apply" data-skey="${esc(strategyKey)}" data-sidx="${idx}">应用</button>
              <button type="button" class="btn-suggestion-dismiss" data-skey="${esc(strategyKey)}" data-sidx="${idx}">忽略</button>
            </div>
          </div>`;
      });
      html += `</div>`;
    } else {
      html += `<div class="empty-state" style="margin-top:16px">🎉 该策略暂无优化建议</div>`;
    }

    dom.detailContent.innerHTML = html;
  }

  function closeDetail() {
    if (dom.detailPanel) dom.detailPanel.style.display = "none";
  }

  async function applySuggestion(strategyKey, idx) {
    try {
      await requestJson(`/api/strategy/optimizer/${encodeURIComponent(strategyKey)}/apply`, {
        method: "POST",
        body: JSON.stringify({ suggestion_index: idx }),
      });
      if (window._toast) window._toast.success("建议已应用");
      loadDashboard();
    } catch (err) {
      if (window._toast) window._toast.error("应用失败：" + err.message);
    }
  }

  async function dismissSuggestion(strategyKey, idx) {
    try {
      await requestJson(`/api/strategy/optimizer/${encodeURIComponent(strategyKey)}/dismiss`, {
        method: "POST",
        body: JSON.stringify({ suggestion_index: idx }),
      });
      if (window._toast) window._toast.info("建议已忽略");
      openDetail(strategyKey);
    } catch (err) {
      console.warn("[Optimizer] dismiss error:", err);
    }
  }

  function bindEvents() {
    if (dom.dashboardGrid) {
      dom.dashboardGrid.addEventListener("click", (e) => {
        const card = e.target.closest(".optimizer-card");
        if (card) openDetail(card.dataset.optimizerKey);
      });
    }

    if (dom.detailClose) {
      dom.detailClose.addEventListener("click", closeDetail);
    }

    document.addEventListener("click", (e) => {
      const applyBtn = e.target.closest(".btn-suggestion-apply");
      if (applyBtn) {
        applySuggestion(applyBtn.dataset.skey, parseInt(applyBtn.dataset.sidx, 10));
        return;
      }
      const dismissBtn = e.target.closest(".btn-suggestion-dismiss");
      if (dismissBtn) {
        dismissSuggestion(dismissBtn.dataset.skey, parseInt(dismissBtn.dataset.sidx, 10));
      }
    });
  }

  window._strategyOptimizerModule = {
    load: loadDashboard,
    init: bindEvents,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bindEvents);
  } else {
    bindEvents();
  }
})();
