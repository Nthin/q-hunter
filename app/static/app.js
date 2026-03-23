const state = {
  currentPage: "workbench",
  selectedEventId: null,
  events: [],
  eventsRequestToken: 0,
  detailRequestToken: 0,
  simulatorState: null,
  selectedSimulatorOrder: null,
  simulatorConnectionLogs: [],
  simulatorOrderHistory: [],
  simulatorBaseUrlTouched: false,
  simulatorConfigDirty: false,
  systemHealthy: null,
  lastRefreshAt: null,
};

const DEFAULT_SIMULATOR_BASE_URL = "http://47.103.113.160:44000";
const DEFAULT_PROVIDER_LABEL = "仿真交易接入";
const DEFAULT_FALLBACK_NOTE =
  "仿真交易接入默认关闭；开启前必须填写服务器地址、账户 ID 与 API Token。";

const elements = {
  pageTabs: Array.from(document.querySelectorAll("[data-page-target]")),
  pageWorkbench: document.getElementById("page-workbench"),
  pageSettings: document.getElementById("page-settings"),
  simulatorOpenSettings: document.getElementById("simulator-open-settings"),
  eventsPanel: document.querySelector(".events-panel"),
  detailPanel: document.querySelector(".detail-panel"),
  healthDot: document.getElementById("health-dot"),
  healthText: document.getElementById("health-text"),
  totalEvents: document.getElementById("total-events"),
  highSeverityEvents: document.getElementById("high-severity-events"),
  coveredSymbols: document.getElementById("covered-symbols"),
  avgHoldingMinutes: document.getElementById("avg-holding-minutes"),
  endingTotalEquity: document.getElementById("ending-total-equity"),
  endingSnapshotAsof: document.getElementById("ending-snapshot-asof"),
  portfolioReturnRate: document.getElementById("portfolio-return-rate"),
  dominantStrategyTemplate: document.getElementById("dominant-strategy-template"),
  dominantTemplateMeta: document.getElementById("dominant-template-meta"),
  strategyHintTitle: document.getElementById("strategy-hint-title"),
  strategyHintBody: document.getElementById("strategy-hint-body"),
  workbenchSimulatorKpiStatus: document.getElementById("workbench-simulator-kpi-status"),
  workbenchSimulatorKpiEquity: document.getElementById("workbench-simulator-kpi-equity"),
  workbenchSimulatorKpiMeta: document.getElementById("workbench-simulator-kpi-meta"),
  workbenchSimulatorRouteLine: document.getElementById("workbench-simulator-route-line"),
  eventsTableBody: document.getElementById("events-table-body"),
  bootstrapButton: document.getElementById("bootstrap-button"),
  backfillButton: document.getElementById("backfill-button"),
  refreshButton: document.getElementById("refresh-button"),
  actionStatus: document.getElementById("action-status"),
  filterForm: document.getElementById("filter-form"),
  simulatorConfigForm: document.getElementById("simulator-config-form"),
  simulatorEnabled: document.getElementById("simulator-enabled"),
  simulatorBaseUrl: document.getElementById("simulator-base-url"),
  simulatorAccountId: document.getElementById("simulator-account-id"),
  simulatorApiToken: document.getElementById("simulator-api-token"),
  simulatorSaveButton: document.getElementById("simulator-save-button"),
  simulatorSyncButton: document.getElementById("simulator-sync-button"),
  simulatorSubmitButton: document.getElementById("simulator-submit-button"),
  simulatorConnectionStatus: document.getElementById("simulator-connection-status"),
  simulatorConnectionDetail: document.getElementById("simulator-connection-detail"),
  simulatorTotalEquity: document.getElementById("simulator-total-equity"),
  simulatorAvailableCash: document.getElementById("simulator-available-cash"),
  simulatorOrderStatus: document.getElementById("simulator-order-status"),
  simulatorOrderDetail: document.getElementById("simulator-order-detail"),
  simulatorStatusMessage: document.getElementById("simulator-status-message"),
  settingsConnectionStatus: document.getElementById("settings-connection-status"),
  settingsConnectionDetail: document.getElementById("settings-connection-detail"),
  settingsProviderLabel: document.getElementById("settings-provider-label"),
  settingsActiveRoute: document.getElementById("settings-active-route"),
  settingsAccountIdText: document.getElementById("settings-account-id-text"),
  settingsLastChecked: document.getElementById("settings-last-checked"),
  settingsBridgeSessionState: document.getElementById("settings-bridge-session-state"),
  settingsBridgeSessionSnapshot: document.getElementById("settings-bridge-session-snapshot"),
  settingsBridgeSessionLastSynced: document.getElementById("settings-bridge-session-last-synced"),
  settingsConnectionError: document.getElementById("settings-connection-error"),
  settingsFallbackNote: document.getElementById("settings-fallback-note"),
  settingsConnectionLogsBody: document.getElementById("settings-connection-logs-body"),
  settingsTotalEquity: document.getElementById("settings-total-equity"),
  settingsAvailableCash: document.getElementById("settings-available-cash"),
  settingsMarketValue: document.getElementById("settings-market-value"),
  settingsPositionCount: document.getElementById("settings-position-count"),
  settingsLastSync: document.getElementById("settings-last-sync"),
  settingsAccountNote: document.getElementById("settings-account-note"),
  settingsOrderStatus: document.getElementById("settings-order-status"),
  settingsOrderDetail: document.getElementById("settings-order-detail"),
  settingsOrderFill: document.getElementById("settings-order-fill"),
  settingsOrderSubmitted: document.getElementById("settings-order-submitted"),
  settingsOrderNote: document.getElementById("settings-order-note"),
  settingsOrderHistoryBody: document.getElementById("settings-order-history-body"),
  detailEmpty: document.getElementById("detail-empty"),
  detailContent: document.getElementById("detail-content"),
  detailEventType: document.getElementById("detail-event-type"),
  detailSymbol: document.getElementById("detail-symbol"),
  detailReasoning: document.getElementById("detail-reasoning"),
  detailStartTime: document.getElementById("detail-start-time"),
  detailSector: document.getElementById("detail-sector"),
  detailSeverityLabel: document.getElementById("detail-severity-label"),
  detailPolicy: document.getElementById("detail-policy"),
  detailBaselineScore: document.getElementById("detail-baseline-score"),
  detailBaselineStatus: document.getElementById("detail-baseline-status"),
  detailLobScore: document.getElementById("detail-lob-score"),
  detailLobStatus: document.getElementById("detail-lob-status"),
  detailRiskScore: document.getElementById("detail-risk-score"),
  detailWeakLabel: document.getElementById("detail-weak-label"),
  detailDataQuality: document.getElementById("detail-data-quality"),
  detailOperationProfile: document.getElementById("detail-operation-profile"),
  detailStrategyFamily: document.getElementById("detail-strategy-family"),
  detailStrategyTemplate: document.getElementById("detail-strategy-template"),
  detailPolicyContext: document.getElementById("detail-policy-context"),
  detailStrategyAction: document.getElementById("detail-strategy-action"),
  detailStrategyName: document.getElementById("detail-strategy-name"),
  detailTargetPosition: document.getElementById("detail-target-position"),
  detailStrategyWindow: document.getElementById("detail-strategy-window"),
  detailExpectedEdge: document.getElementById("detail-expected-edge"),
  detailStrategyConfidence: document.getElementById("detail-strategy-confidence"),
  detailStrategyRationale: document.getElementById("detail-strategy-rationale"),
  detailTradeStatus: document.getElementById("detail-trade-status"),
  detailTradeWindow: document.getElementById("detail-trade-window"),
  detailNetPnl: document.getElementById("detail-net-pnl"),
  detailReturnBps: document.getElementById("detail-return-bps"),
  detailDrawdownBps: document.getElementById("detail-drawdown-bps"),
  detailTradeNote: document.getElementById("detail-trade-note"),
  detailReplaySummary: document.getElementById("detail-replay-summary"),
  detailReplayPath: document.getElementById("detail-replay-path"),
  detailAccountAction: document.getElementById("detail-account-action"),
  detailExecutedQuantity: document.getElementById("detail-executed-quantity"),
  detailPositionQty: document.getElementById("detail-position-qty"),
  detailOpenPositions: document.getElementById("detail-open-positions"),
  detailTotalEquity: document.getElementById("detail-total-equity"),
  detailCashAfter: document.getElementById("detail-cash-after"),
  detailAccountAsof: document.getElementById("detail-account-asof"),
  detailAccountNote: document.getElementById("detail-account-note"),
  detailTopFeatures: document.getElementById("detail-top-features"),
};

function setTone(element, tone) {
  if (!element) {
    return;
  }
  if (!tone) {
    delete element.dataset.tone;
    return;
  }
  element.dataset.tone = tone;
}

function setPanelLoading(element, isLoading) {
  if (!element) {
    return;
  }
  element.classList.toggle("is-loading", Boolean(isLoading));
}

function hasAnyKeyword(value, keywords) {
  const text = String(value ?? "").trim().toLowerCase();
  if (!text) {
    return false;
  }
  return keywords.some((keyword) => text.includes(keyword));
}

function getSignedTone(value) {
  if (value == null || Number.isNaN(Number(value))) {
    return "muted";
  }
  const number = Number(value);
  if (number > 0) {
    return "positive";
  }
  if (number < 0) {
    return "negative";
  }
  return "neutral";
}

function getDrawdownTone(value) {
  if (value == null || Number.isNaN(Number(value))) {
    return "muted";
  }
  return Number(value) > 0 ? "negative" : "neutral";
}

function getRiskTone(value) {
  if (value == null || Number.isNaN(Number(value))) {
    return "muted";
  }
  const number = Number(value);
  if (number >= 0.8) {
    return "negative";
  }
  if (number >= 0.6) {
    return "warning";
  }
  return "positive";
}

function getScoreTone(value) {
  if (value == null || Number.isNaN(Number(value))) {
    return "muted";
  }
  const number = Number(value);
  if (number >= 0.75) {
    return "accent";
  }
  if (number >= 0.5) {
    return "warning";
  }
  return "neutral";
}

function getSeverityTone(value) {
  if (value == null || Number.isNaN(Number(value))) {
    return "muted";
  }
  const number = Number(value);
  if (number >= 0.8) {
    return "negative";
  }
  if (number >= 0.6) {
    return "warning";
  }
  return "positive";
}

function getLifecycleTone(value) {
  if (hasAnyKeyword(value, ["失败", "异常", "error", "rejected", "blocked", "cancel", "停用"])) {
    return "negative";
  }
  if (hasAnyKeyword(value, ["待", "未", "pending", "testing", "queued", "new", "submitted", "retry"])) {
    return "warning";
  }
  if (hasAnyKeyword(value, ["成功", "完成", "success", "ok", "filled", "synced", "connected", "closed", "done", "运行"])) {
    return "positive";
  }
  return value ? "accent" : "muted";
}

function getAccountActionTone(value) {
  switch (value) {
    case "round_trip":
      return "positive";
    case "round_trip_partial":
    case "skipped":
      return "warning";
    case "cash_blocked":
    case "blocked":
      return "negative";
    case null:
    case undefined:
      return "muted";
    default:
      return "accent";
  }
}

function normalizePolicyState(value) {
  const text = String(value ?? "").trim().toLowerCase();
  if (!text) {
    return "neutral";
  }
  if (text.includes("block")) {
    return "block";
  }
  if (text.includes("throttle")) {
    return "throttle";
  }
  if (text.includes("defer")) {
    return "defer";
  }
  if (text.includes("allow")) {
    return "allow";
  }
  return "neutral";
}

function pad2(value) {
  return String(value).padStart(2, "0");
}

function parseDate(value) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

function formatDateTime(value, options = {}) {
  const { includeYear = true, withSeconds = false } = options;
  const date = parseDate(value);
  if (!date) {
    return value || "-";
  }
  const year = date.getFullYear();
  const month = pad2(date.getMonth() + 1);
  const day = pad2(date.getDate());
  const hour = pad2(date.getHours());
  const minute = pad2(date.getMinutes());
  const second = pad2(date.getSeconds());
  const prefix = includeYear ? `${year}-${month}-${day}` : `${month}-${day}`;
  return withSeconds ? `${prefix} ${hour}:${minute}:${second}` : `${prefix} ${hour}:${minute}`;
}

function formatShortTime(value) {
  return formatDateTime(value, { includeYear: false });
}

function formatScore(value) {
  return value == null ? "-" : Number(value).toFixed(2);
}

function formatPercent(value) {
  return value == null ? "-" : `${(Number(value) * 100).toFixed(1)}%`;
}

function formatCurrency(value) {
  if (value == null || Number.isNaN(Number(value))) {
    return "-";
  }
  return new Intl.NumberFormat("zh-CN", {
    style: "currency",
    currency: "CNY",
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(Number(value));
}

function formatNumber(value, digits = 2) {
  return value == null ? "-" : Number(value).toFixed(digits);
}

function formatBps(value) {
  return value == null ? "-" : `${Number(value).toFixed(2)}bp`;
}

function formatPositionPct(value) {
  return value == null ? "-" : `${(Number(value) * 100).toFixed(0)}%`;
}

function formatEventTypeLabel(value) {
  switch (value) {
    case "book_flicker":
      return "盘口闪断";
    case "imbalance_spike":
      return "委托失衡放大";
    case "trade_intensity_spike":
      return "成交强度异动";
    default:
      return value || "-";
  }
}

function formatSeverityLabel(value) {
  if (value == null || Number.isNaN(Number(value))) {
    return "-";
  }
  const number = Number(value);
  if (number >= 0.8) {
    return "高";
  }
  if (number >= 0.6) {
    return "中";
  }
  return "低";
}

function formatExecutionStatusLabel(value, fallback = "-") {
  const text = String(value ?? "").trim();
  if (!text) {
    return fallback;
  }
  if (hasAnyKeyword(text, ["filled", "fill", "成交"])) {
    return "已成交";
  }
  if (hasAnyKeyword(text, ["submitted", "submit"])) {
    return "已提交";
  }
  if (hasAnyKeyword(text, ["pending", "testing", "retry", "queue", "new"])) {
    return "处理中";
  }
  if (hasAnyKeyword(text, ["cancel", "撤单"])) {
    return "已撤销";
  }
  if (hasAnyKeyword(text, ["closed", "done", "complete"])) {
    return "已完成";
  }
  if (hasAnyKeyword(text, ["error", "failed", "rejected", "block"])) {
    return "异常";
  }
  return text;
}

function formatSimulatorProviderLabel(provider) {
  if (!provider) {
    return DEFAULT_PROVIDER_LABEL;
  }
  if (provider === "gmtrade_simulator") {
    return "仿真交易接入（gmtrade_simulator）";
  }
  return `仿真交易接入（${provider}）`;
}

function buildActiveRouteLabel(config) {
  if (!config?.enabled) {
    return "未开启";
  }
  const baseUrl = String(config?.base_url || "").toLowerCase();
  if (!baseUrl) {
    return "未配置";
  }
  if (baseUrl.includes("47.103.113.160:44000")) {
    return "远程 gmtrade bridge";
  }
  if (baseUrl.startsWith("http://") || baseUrl.startsWith("https://")) {
    return `HTTP bridge：${config?.base_url || "-"}`;
  }
  return "gmtrade 原生链路";
}

function buildRouteLineText(config) {
  return `${DEFAULT_PROVIDER_LABEL} | ${buildActiveRouteLabel(config)}`;
}

function buildFallbackNarrative() {
  return DEFAULT_FALLBACK_NOTE;
}

function formatConnectionLogActionLabel(value) {
  switch (value) {
    case "configure":
      return "保存配置";
    case "test_connection":
      return "同步账户";
    case "sync_account":
      return "同步账户";
    case "submit_event":
      return "提交委托";
    default:
      return value || "-";
  }
}

function formatConnectionLogStatusLabel(value) {
  const text = String(value ?? "").trim();
  if (!text) {
    return "-";
  }
  if (hasAnyKeyword(text, ["success", "ok", "connected", "synced", "已连接", "已完成"])) {
    return "成功";
  }
  if (hasAnyKeyword(text, ["pending", "testing", "queued", "processing"])) {
    return "处理中";
  }
  if (hasAnyKeyword(text, ["error", "failed", "rejected", "异常", "失败"])) {
    return "失败";
  }
  return text;
}

function formatBridgeSessionStateLabel(value) {
  const text = String(value ?? "").trim().toLowerCase();
  if (!text) {
    return "未建立";
  }
  if (text === "ready") {
    return "已就绪";
  }
  if (text === "error") {
    return "异常";
  }
  if (text === "refreshing") {
    return "重连中";
  }
  if (text === "initializing" || text === "init") {
    return "初始化中";
  }
  return value;
}

function formatBridgeSessionSnapshotLabel(value) {
  if (value === true) {
    return "已有缓存";
  }
  if (value === false) {
    return "暂无快照";
  }
  return "-";
}

function getBridgeSessionTone(value) {
  const text = String(value ?? "").trim().toLowerCase();
  if (!text) {
    return "muted";
  }
  if (text === "ready") {
    return "positive";
  }
  if (text === "error") {
    return "negative";
  }
  return "warning";
}

function formatOrderSideLabel(value) {
  const text = String(value ?? "").trim().toUpperCase();
  if (!text) {
    return "-";
  }
  if (text === "BUY") {
    return "买入";
  }
  if (text === "SELL") {
    return "卖出";
  }
  return value;
}

function renderConnectionLogsTable(logs, emptyMessage = "暂无连接日志。") {
  if (!elements.settingsConnectionLogsBody) {
    return;
  }
  if (!Array.isArray(logs) || !logs.length) {
    elements.settingsConnectionLogsBody.innerHTML = `<tr><td colspan="4" class="empty-row">${escapeHtml(emptyMessage)}</td></tr>`;
    return;
  }

  elements.settingsConnectionLogsBody.innerHTML = logs
    .map((item) => {
      const createdAt = escapeHtml(formatDateTime(item.created_at, { withSeconds: true }));
      const action = escapeHtml(formatConnectionLogActionLabel(item.action));
      const status = escapeHtml(formatConnectionLogStatusLabel(item.status));
      const message = escapeHtml(item.message || "-");
      const tone = escapeHtml(getLifecycleTone(item.status));
      return `
        <tr>
          <td>${createdAt}</td>
          <td>${action}</td>
          <td><span class="table-badge" data-tone="${tone}">${status}</span></td>
          <td>${message}</td>
        </tr>
      `;
    })
    .join("");
}

function renderOrderHistoryTable(orders, emptyMessage = "暂无委托历史。") {
  if (!elements.settingsOrderHistoryBody) {
    return;
  }
  if (!Array.isArray(orders) || !orders.length) {
    elements.settingsOrderHistoryBody.innerHTML = `<tr><td colspan="7" class="empty-row">${escapeHtml(emptyMessage)}</td></tr>`;
    return;
  }

  elements.settingsOrderHistoryBody.innerHTML = orders
    .map((item) => {
      const submittedAt = escapeHtml(formatDateTime(item.submitted_at, { withSeconds: true }));
      const eventId = item.event_id == null ? "-" : `事件 #${escapeHtml(item.event_id)}`;
      const symbol = escapeHtml(item.symbol || "-");
      const side = escapeHtml(formatOrderSideLabel(item.order_side));
      const quantity =
        item.requested_quantity == null ? "-" : `${escapeHtml(item.requested_quantity)} 股`;
      const status = escapeHtml(formatExecutionStatusLabel(item.order_status, "处理中"));
      const providerOrderId = escapeHtml(item.provider_order_id || "-");
      const tone = escapeHtml(getLifecycleTone(item.order_status));
      return `
        <tr>
          <td>${submittedAt}</td>
          <td>${eventId}</td>
          <td>${symbol}</td>
          <td>${side}</td>
          <td>${quantity}</td>
          <td><span class="table-badge" data-tone="${tone}">${status}</span></td>
          <td>${providerOrderId}</td>
        </tr>
      `;
    })
    .join("");
}

function renderSimulatorHistoryTables() {
  renderConnectionLogsTable(state.simulatorConnectionLogs);
  renderOrderHistoryTable(state.simulatorOrderHistory);
}

function setActionStatus(message, isError) {
  if (!elements.actionStatus) {
    return;
  }
  elements.actionStatus.textContent = message || "";
  setTone(elements.actionStatus, isError ? "negative" : "muted");
}

function clearWorkbenchLoadingState() {
  setPanelLoading(elements.eventsPanel, false);
  setPanelLoading(elements.detailPanel, false);
}

function showPage(pageName) {
  state.currentPage = pageName;
  const isWorkbench = pageName === "workbench";
  elements.pageWorkbench.classList.toggle("hidden", !isWorkbench);
  elements.pageWorkbench.classList.toggle("page-view--active", isWorkbench);
  elements.pageSettings.classList.toggle("hidden", isWorkbench);
  elements.pageSettings.classList.toggle("page-view--active", !isWorkbench);
  for (const button of elements.pageTabs) {
    button.classList.toggle("is-active", button.dataset.pageTarget === pageName);
  }
}

function renderSystemStatus() {
  const healthy = state.systemHealthy !== false;
  elements.healthDot.classList.toggle("ok", healthy);
  const statusText = healthy ? "系统状态：正常" : "系统状态：异常";
  const refreshText = state.lastRefreshAt
    ? formatDateTime(state.lastRefreshAt, { includeYear: false, withSeconds: true })
    : "-";
  elements.healthText.textContent = `${statusText}｜最近刷新：${refreshText}`;
  setTone(elements.healthText, healthy ? "positive" : "negative");
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw new Error(extractErrorMessage(payload, response.status));
  }
  return response.json();
}

async function loadHealth() {
  try {
    const payload = await requestJson("/health");
    state.systemHealthy = payload.status === "ok";
  } catch {
    state.systemHealthy = false;
  }
  renderSystemStatus();
}

async function loadSummary() {
  const payload = await requestJson("/api/dashboard/summary");
  elements.totalEvents.textContent = payload.total_events ?? 0;
  elements.highSeverityEvents.textContent = payload.high_severity_events ?? 0;
  elements.coveredSymbols.textContent = payload.covered_symbols ?? 0;
  elements.avgHoldingMinutes.textContent = formatNumber(payload.avg_holding_minutes, 1);
  elements.endingTotalEquity.textContent = formatCurrency(payload.ending_total_equity);
  elements.endingSnapshotAsof.textContent = buildEndingSnapshotText(
    payload.ending_snapshot_asof_ts,
    payload.ending_snapshot_timeline_seq,
  );
  elements.portfolioReturnRate.textContent = formatPercent(payload.portfolio_return_rate);
  elements.dominantStrategyTemplate.textContent =
    payload.dominant_strategy_template || "当前主导画像内暂无模板匹配结果";
  elements.dominantTemplateMeta.textContent = buildDominantTemplateMeta(payload);
  elements.strategyHintTitle.textContent =
    payload.dominant_operation_profile || payload.top_event_type || "等待数据";
  elements.strategyHintBody.textContent = payload.strategy_hint || "等待总览数据返回。";
}

async function loadSimulatorState(options = {}) {
  const { preserveInputs = state.simulatorConfigDirty } = options;
  const payload = await requestJson("/api/simulator/state");
  state.simulatorState = payload;
  renderSimulatorState(payload, state.selectedSimulatorOrder, { preserveInputs });
}

function buildHistoryRefreshStatusText(message, historyReady) {
  return historyReady ? message : `${message} 历史列表暂未刷新。`;
}

async function loadSimulatorHistory(options = {}) {
  const {
    swallowError = false,
    connectionEmptyMessage = "暂无连接日志。",
    orderEmptyMessage = "暂无委托历史。",
  } = options;

  try {
    const [connectionLogsPayload, orderHistoryPayload] = await Promise.all([
      requestJson("/api/simulator/connection-logs?limit=10"),
      requestJson("/api/simulator/orders?limit=10"),
    ]);
    state.simulatorConnectionLogs = connectionLogsPayload?.items || [];
    state.simulatorOrderHistory = orderHistoryPayload?.items || [];
    renderSimulatorHistoryTables();
    return true;
  } catch (error) {
    state.simulatorConnectionLogs = [];
    state.simulatorOrderHistory = [];
    renderConnectionLogsTable([], connectionEmptyMessage);
    renderOrderHistoryTable([], orderEmptyMessage);
    if (swallowError) {
      return false;
    }
    throw error;
  }
}

function renderSimulatorUnavailable(message) {
  const fallbackMessage = message || "外部模拟盘模块暂不可用。";
  state.simulatorState = null;
  state.simulatorConnectionLogs = [];
  state.simulatorOrderHistory = [];
  elements.workbenchSimulatorKpiStatus.textContent = "接口异常";
  elements.workbenchSimulatorKpiEquity.textContent = "-";
  elements.workbenchSimulatorKpiMeta.textContent = buildFallbackNarrative();
  elements.workbenchSimulatorRouteLine.textContent = buildRouteLineText(null);

  elements.simulatorConnectionStatus.textContent = "接口异常";
  elements.simulatorConnectionDetail.textContent = fallbackMessage;
  elements.simulatorTotalEquity.textContent = "-";
  elements.simulatorAvailableCash.textContent = "可用资金 -";
  elements.simulatorOrderStatus.textContent = state.selectedSimulatorOrder
    ? formatExecutionStatusLabel(state.selectedSimulatorOrder.order_status, "处理中")
    : "未提交";
  elements.simulatorOrderDetail.textContent = state.selectedSimulatorOrder
    ? buildSimulatorOrderDetail(state.selectedSimulatorOrder)
    : "当前未选择事件或尚未提交外部委托。";
  elements.simulatorStatusMessage.textContent =
    "外部模拟盘模块暂不可用，不影响事件识别、策略评估与模拟结果浏览。";

  elements.settingsConnectionStatus.textContent = "接口异常";
  elements.settingsConnectionDetail.textContent = fallbackMessage;
  elements.settingsProviderLabel.textContent = DEFAULT_PROVIDER_LABEL;
  elements.settingsActiveRoute.textContent = "暂不可判定";
  elements.settingsAccountIdText.textContent = "-";
  elements.settingsLastChecked.textContent = "未同步";
  elements.settingsConnectionError.textContent = fallbackMessage;
  elements.settingsFallbackNote.textContent = buildFallbackNarrative();
  elements.settingsTotalEquity.textContent = "-";
  elements.settingsAvailableCash.textContent = "-";
  elements.settingsMarketValue.textContent = "-";
  elements.settingsPositionCount.textContent = "-";
  elements.settingsLastSync.textContent = "最近同步：-";
  elements.settingsAccountNote.textContent = "暂无账户附注。";
  elements.settingsOrderStatus.textContent = state.selectedSimulatorOrder
    ? formatExecutionStatusLabel(state.selectedSimulatorOrder.order_status, "处理中")
    : "未提交";
  elements.settingsOrderDetail.textContent = state.selectedSimulatorOrder
    ? buildSimulatorOrderDetail(state.selectedSimulatorOrder)
    : "当前未选择事件，暂无最新委托摘要。";
  elements.settingsOrderFill.textContent = "成交明细：-";
  elements.settingsOrderSubmitted.textContent = "提交时间：-";
  elements.settingsOrderNote.textContent = fallbackMessage;
  renderConnectionLogsTable([], "接口异常，暂无法读取连接日志。");
  renderOrderHistoryTable([], "接口异常，暂无法读取委托历史。");

  setTone(elements.simulatorConnectionStatus, "negative");
  setTone(elements.simulatorTotalEquity, "muted");
  setTone(elements.simulatorOrderStatus, getLifecycleTone(state.selectedSimulatorOrder?.order_status));
  setTone(elements.settingsConnectionStatus, "negative");
}

async function refreshSimulatorModule(options = {}) {
  const {
    preserveInputs = state.simulatorConfigDirty,
    degradedMessage = "外部模拟盘状态暂不可用，不影响主工作台浏览。",
    surfaceStatus = true,
  } = options;
  try {
    await loadSimulatorState({ preserveInputs });
    await loadSimulatorHistory({
      swallowError: true,
      connectionEmptyMessage: "历史接口异常，暂无法读取连接日志。",
      orderEmptyMessage: "历史接口异常，暂无法读取委托历史。",
    });
    return true;
  } catch (error) {
    renderSimulatorUnavailable(error instanceof Error ? error.message : "外部模拟盘模块暂不可用。");
    if (surfaceStatus) {
      setActionStatus(degradedMessage, false);
    }
    return false;
  }
}

function markSimulatorConfigDirty() {
  state.simulatorConfigDirty = true;
}

function buildEventQuery() {
  const params = new URLSearchParams();
  const formData = new FormData(elements.filterForm);
  for (const [key, rawValue] of formData.entries()) {
    const value = String(rawValue).trim();
    if (value) {
      params.set(key, value);
    }
  }
  params.set("limit", "50");
  return params.toString();
}

async function loadEvents() {
  const requestToken = ++state.eventsRequestToken;
  const query = buildEventQuery();
  setPanelLoading(elements.eventsPanel, true);
  const payload = await requestJson(`/api/events?${query}`);
  if (requestToken !== state.eventsRequestToken) {
    return;
  }
  state.events = payload.items || [];
  renderEventsTable(state.events);
  setPanelLoading(elements.eventsPanel, false);
  if (!state.events.length) {
    clearDetail();
    return;
  }
  const preferredId = state.events.some((item) => item.id === state.selectedEventId)
    ? state.selectedEventId
    : state.events[0].id;
  await selectEvent(preferredId);
}

function handleEventSelectionRequest(eventId) {
  if (!Number.isFinite(eventId) || eventId === state.selectedEventId) {
    return;
  }
  selectEvent(eventId).catch((error) => {
    showError(error.message);
  });
}

function handlePageSwitchRequest(pageName) {
  if (!pageName || pageName === state.currentPage) {
    return;
  }
  showPage(pageName);
}

function renderEventsTable(events) {
  if (!events.length) {
    elements.eventsTableBody.innerHTML =
      '<tr><td colspan="4" class="empty-row">当前筛选范围内暂无事件，请调整条件或先初始化演示数据。</td></tr>';
    return;
  }

  elements.eventsTableBody.innerHTML = events
    .map((event) => {
      const activeClass = event.id === state.selectedEventId ? "active" : "";
      const severityTone = getSeverityTone(event.severity);
      const eventType = escapeHtml(formatEventTypeLabel(event.event_type));
      const symbol = escapeHtml(event.symbol || "-");
      const sector = escapeHtml(event.sector || "未分类行业");
      const startTs = escapeHtml(formatDateTime(event.start_ts));
      const severity = escapeHtml(formatSeverityLabel(event.severity));
      const selectLabel = escapeHtml(`选择事件 ${formatEventTypeLabel(event.event_type)} ${event.symbol || "-"} ${formatDateTime(event.start_ts)}`);
      return `
        <tr class="${activeClass}" data-event-id="${event.id}">
          <td>
            <button type="button" class="event-cell-button" data-event-id="${event.id}" aria-label="${selectLabel}" aria-pressed="${event.id === state.selectedEventId}">${eventType}</button>
          </td>
          <td>
            <button type="button" class="event-cell-button" data-event-id="${event.id}" aria-label="${selectLabel}" aria-pressed="${event.id === state.selectedEventId}">
              <div class="identity-cell">
                <strong>${symbol}</strong>
                <small>${sector}</small>
              </div>
            </button>
          </td>
          <td>
            <button type="button" class="event-cell-button" data-event-id="${event.id}" aria-label="${selectLabel}" aria-pressed="${event.id === state.selectedEventId}">${startTs}</button>
          </td>
          <td>
            <button type="button" class="event-cell-button" data-event-id="${event.id}" aria-label="${selectLabel}" aria-pressed="${event.id === state.selectedEventId}"><span class="table-badge" data-tone="${severityTone}">${severity}</span></button>
          </td>
        </tr>
      `;
    })
    .join("");
}

async function selectEvent(eventId) {
  state.selectedEventId = eventId;
  const requestToken = ++state.detailRequestToken;
  renderEventsTable(state.events);
  setPanelLoading(elements.detailPanel, true);

  const [eventDetail, signal, decisionResult] = await Promise.allSettled([
    requestJson(`/api/events/${eventId}`),
    requestJson(`/api/signals/from-event/${eventId}`),
    requestJson(`/api/paper-trading/events/${eventId}`),
  ]);

  if (requestToken !== state.detailRequestToken || state.selectedEventId !== eventId) {
    return;
  }

  if (eventDetail.status !== "fulfilled" || signal.status !== "fulfilled") {
    const error = eventDetail.status === "rejected" ? eventDetail.reason : signal.reason;
    throw error instanceof Error ? error : new Error("事件详情加载失败");
  }

  const eventPayload = eventDetail.value;
  const signalPayload = signal.value;
  const decision = decisionResult.status === "fulfilled" ? decisionResult.value : null;
  state.selectedSimulatorOrder = null;

  elements.detailEmpty.classList.add("hidden");
  elements.detailContent.classList.remove("hidden");
  elements.detailEventType.textContent = formatEventTypeLabel(eventPayload.event_type);
  elements.detailSymbol.textContent = eventPayload.symbol || "-";
  elements.detailReasoning.textContent = signalPayload.reasoning || "当前暂无识别说明。";
  elements.detailStartTime.textContent = formatDateTime(eventPayload.start_ts);
  elements.detailSector.textContent = eventPayload.sector || "未分类行业";
  elements.detailSeverityLabel.textContent = formatSeverityLabel(eventPayload.severity);
  elements.detailBaselineScore.textContent = formatScore(eventPayload.baseline_score);
  elements.detailBaselineStatus.textContent = eventPayload.baseline_status || "-";
  elements.detailLobScore.textContent = formatScore(eventPayload.lob_score);
  elements.detailLobStatus.textContent = eventPayload.lob_status || "-";
  elements.detailRiskScore.textContent = formatScore(signalPayload.risk_score);
  elements.detailWeakLabel.textContent = eventPayload.weak_label_hit ? "命中弱标签监控" : "未命中弱标签监控";
  elements.detailDataQuality.textContent = eventPayload.data_quality_status || "待校验";
  setTone(elements.detailBaselineScore, getScoreTone(eventPayload.baseline_score));
  setTone(elements.detailBaselineStatus, getLifecycleTone(eventPayload.baseline_status));
  setTone(elements.detailLobScore, getScoreTone(eventPayload.lob_score));
  setTone(elements.detailLobStatus, getLifecycleTone(eventPayload.lob_status));
  setTone(elements.detailRiskScore, getRiskTone(signalPayload.risk_score));
  setTone(elements.detailWeakLabel, eventPayload.weak_label_hit ? "warning" : "muted");
  setTone(elements.detailDataQuality, getLifecycleTone(eventPayload.data_quality_status));
  setTone(elements.detailSeverityLabel, getSeverityTone(eventPayload.severity));

  const strategyPlan = decision?.strategy_plan;
  const strategySnapshot = buildStrategySnapshot(strategyPlan, eventPayload);
  elements.detailOperationProfile.textContent = strategySnapshot.operationProfile;
  elements.detailStrategyFamily.textContent = strategySnapshot.strategyFamily;
  elements.detailStrategyTemplate.textContent = strategySnapshot.strategyTemplate;
  elements.detailPolicyContext.textContent = strategySnapshot.policyContext;
  elements.detailStrategyAction.textContent = strategySnapshot.strategyAction;
  elements.detailStrategyName.textContent = strategySnapshot.strategyName;
  elements.detailTargetPosition.textContent = strategySnapshot.targetPosition;
  elements.detailStrategyWindow.textContent = strategySnapshot.strategyWindow;
  elements.detailExpectedEdge.textContent = strategySnapshot.expectedEdge;
  elements.detailStrategyConfidence.textContent = strategySnapshot.strategyConfidence;
  elements.detailStrategyRationale.textContent = strategySnapshot.strategyRationale;
  setTone(elements.detailOperationProfile, getLifecycleTone(strategySnapshot.operationProfile));
  setTone(elements.detailStrategyTemplate, getLifecycleTone(strategySnapshot.strategyTemplate));
  setTone(elements.detailStrategyAction, getLifecycleTone(strategySnapshot.strategyAction));
  setTone(elements.detailTargetPosition, getLifecycleTone(strategySnapshot.targetPosition));
  setTone(
    elements.detailExpectedEdge,
    getSignedTone(strategyPlan?.expected_edge_bps ?? eventPayload.expected_edge_bps),
  );
  setTone(
    elements.detailStrategyConfidence,
    getScoreTone(strategyPlan?.confidence ?? eventPayload.strategy_confidence),
  );

  elements.detailPolicy.textContent = signalPayload.policy_hint || "-";
  elements.detailPolicy.className = `policy-pill ${normalizePolicyState(signalPayload.policy_hint)}`;

  const paperTrade = decision?.paper_trade;
  const replayPath = decision?.replay_path || [];
  const portfolioSnapshot = decision?.portfolio_snapshot;
  elements.detailTradeStatus.textContent = formatExecutionStatusLabel(
    paperTrade?.trade_status || eventPayload.paper_trade_status,
    "未生成模拟交易",
  );
  elements.detailTradeWindow.textContent = buildTradeWindowText(paperTrade, decisionResult);
  elements.detailNetPnl.textContent = formatCurrency(
    paperTrade?.net_pnl ?? eventPayload.paper_trade_net_pnl,
  );
  elements.detailReturnBps.textContent = formatBps(
    paperTrade?.net_return_bps ?? eventPayload.paper_trade_return_bps,
  );
  elements.detailDrawdownBps.textContent = formatBps(
    paperTrade?.max_drawdown_bps ?? eventPayload.paper_trade_drawdown_bps,
  );
  elements.detailTradeNote.textContent = paperTrade?.note || buildTradeFallbackNote(decisionResult);
  elements.detailReplaySummary.textContent = buildReplaySummary(eventPayload, replayPath, decisionResult);
  elements.detailReplayPath.innerHTML = buildReplayPathItems(replayPath, eventPayload);
  elements.detailAccountAction.textContent = formatAccountAction(
    portfolioSnapshot?.account_action || eventPayload.account_action,
  );
  elements.detailExecutedQuantity.textContent = buildExecutedQuantityText(
    portfolioSnapshot?.executed_quantity ?? eventPayload.executed_quantity,
  );
  elements.detailPositionQty.textContent = buildPositionQtyText(
    portfolioSnapshot?.position_qty_after ?? eventPayload.position_qty_after,
  );
  elements.detailOpenPositions.textContent = buildOpenPositionText(
    portfolioSnapshot?.open_position_count_after ?? eventPayload.open_position_count_after,
  );
  elements.detailTotalEquity.textContent = formatCurrency(
    portfolioSnapshot?.total_equity_after ?? eventPayload.total_equity_after,
  );
  elements.detailCashAfter.textContent = buildCashAfterText(
    portfolioSnapshot?.cash_after ?? eventPayload.cash_after,
    portfolioSnapshot?.asof_ts ?? eventPayload.account_asof_ts,
  );
  elements.detailAccountAsof.textContent = buildAccountAsofText(
    portfolioSnapshot?.asof_ts ?? eventPayload.account_asof_ts,
    portfolioSnapshot?.timeline_seq ?? eventPayload.account_timeline_seq,
  );
  elements.detailAccountNote.textContent =
    portfolioSnapshot?.note || buildAccountFallbackNote(eventPayload, decisionResult);
  setTone(elements.detailTradeStatus, getLifecycleTone(paperTrade?.trade_status || eventPayload.paper_trade_status));
  setTone(elements.detailNetPnl, getSignedTone(paperTrade?.net_pnl ?? eventPayload.paper_trade_net_pnl));
  setTone(
    elements.detailReturnBps,
    getSignedTone(paperTrade?.net_return_bps ?? eventPayload.paper_trade_return_bps),
  );
  setTone(
    elements.detailDrawdownBps,
    getDrawdownTone(paperTrade?.max_drawdown_bps ?? eventPayload.paper_trade_drawdown_bps),
  );
  setTone(
    elements.detailAccountAction,
    getAccountActionTone(portfolioSnapshot?.account_action || eventPayload.account_action),
  );
  setTone(
    elements.detailTotalEquity,
    getSignedTone(portfolioSnapshot?.total_equity_after ?? eventPayload.total_equity_after),
  );

  const features = eventPayload.top_features?.length ? eventPayload.top_features : signalPayload.explain_topk;
  elements.detailTopFeatures.innerHTML = Array.isArray(features) && features.length
    ? features
        .map((item) => {
          const name = escapeHtml(item.name || item.feature || "-");
          const value = item.value ?? item.contribution;
          return `<li><span>${name}</span><strong>${Number(value).toFixed(4)}</strong></li>`;
        })
        .join("")
    : "<li><span>暂无解释特征</span><strong>-</strong></li>";

  setPanelLoading(elements.detailPanel, false);
  renderSimulatorState(state.simulatorState, state.selectedSimulatorOrder, { preserveInputs: true });

  requestJson(`/api/simulator/events/${eventId}`)
    .then((payload) => {
      if (requestToken !== state.detailRequestToken || state.selectedEventId !== eventId) {
        return;
      }
      state.selectedSimulatorOrder = payload?.order || null;
      renderSimulatorState(state.simulatorState, state.selectedSimulatorOrder, {
        preserveInputs: true,
      });
    })
    .catch(() => {});
}

function clearDetail() {
  state.selectedEventId = null;
  state.selectedSimulatorOrder = null;
  elements.detailEmpty.classList.remove("hidden");
  elements.detailContent.classList.add("hidden");
  elements.detailEmpty.textContent = "请选择左侧事件，进入正式工作台联动视图。";
  setPanelLoading(elements.detailPanel, false);
  renderSimulatorState(state.simulatorState, null, { preserveInputs: true });
}

function buildTradeWindowText(paperTrade, decisionResult) {
  if (!paperTrade) {
    if (decisionResult?.status === "fulfilled") {
      return "未生成模拟交易";
    }
    return "模拟结果接口不可用";
  }
  const entry = paperTrade.entry_ts ? formatShortTime(paperTrade.entry_ts) : "未入场";
  const exit = paperTrade.exit_ts ? formatShortTime(paperTrade.exit_ts) : "未离场";
  return `${entry} → ${exit} · ${paperTrade.quantity || 0} 股`;
}

function buildStrategyWindowText(entryDelayMinutes, plannedHoldingMinutes) {
  if (entryDelayMinutes == null && plannedHoldingMinutes == null) {
    return "-";
  }
  return `延后 ${entryDelayMinutes ?? 0} 分钟 · 持有 ${plannedHoldingMinutes ?? 0} 分钟`;
}

function buildStrategyConfidenceText(value) {
  return value == null ? "-" : `置信度 ${formatScore(value)}`;
}

function buildExecutedQuantityText(value) {
  if (value == null) {
    return "-";
  }
  const quantity = Number(value);
  if (quantity === 0) {
    return "未进入资金占用阶段";
  }
  return `本轮成交样本 ${quantity} 股`;
}

function buildPositionQtyText(value) {
  return value == null ? "-" : `该标的时点 ${Number(value)} 股`;
}

function buildOpenPositionText(value) {
  return value == null ? "-" : `资金池内仍有 ${Number(value)} 笔未结仓`;
}

function buildCashAfterText(value, asofTs) {
  if (value == null) {
    return "-";
  }
  const suffix = asofTs ? ` · ${formatShortTime(asofTs)}` : "";
  return `时点现金 ${formatCurrency(value)}${suffix}`;
}

function buildEndingSnapshotText(value, timelineSeq) {
  if (!value) {
    return "末次快照时间待生成";
  }
  const seqSuffix = timelineSeq == null ? "" : ` · 序号 #${timelineSeq}`;
  return `末次快照 ${formatShortTime(value)}${seqSuffix}`;
}

function buildDominantTemplateMeta(payload) {
  if (!payload.dominant_strategy_template) {
    return "当前主导画像内暂无模板匹配结果";
  }
  const matchCount = payload.dominant_template_match_count ?? 0;
  const executedCount = payload.dominant_template_executed_count ?? 0;
  const netPnl = formatCurrency(payload.dominant_template_net_pnl);
  return `当前主导画像内：匹配 ${matchCount} 次 · 成交 ${executedCount} 次 · 净收益 ${netPnl}`;
}

function buildBackfillStatusText(payload) {
  const updatedTrades = payload?.updated_trades ?? 0;
  if (updatedTrades > 0) {
    return `已回填 ${updatedTrades} 条历史策略快照。`;
  }
  return "当前历史策略快照已完整，无需回填。";
}

function buildStrategySnapshot(strategyPlan, eventPayload) {
  const hasSnapshot = Boolean(
    strategyPlan ||
      eventPayload.strategy_name ||
      eventPayload.strategy_template ||
      eventPayload.operation_profile,
  );
  if (!hasSnapshot) {
    return {
      operationProfile: "历史策略快照缺失",
      strategyFamily: "请先回填元数据",
      strategyTemplate: "未生成模板",
      policyContext: "可点击“回填历史策略元数据”",
      strategyAction: "待回填",
      strategyName: "-",
      targetPosition: "-",
      strategyWindow: "请先回填或重新初始化演示数据",
      expectedEdge: "-",
      strategyConfidence: "-",
      strategyRationale:
        "当前仅能展示风险信号与交易结果，历史策略快照缺失。请先执行“回填历史策略元数据”；若仍为空，再执行“初始化演示数据”。",
    };
  }
  return {
    operationProfile: strategyPlan?.operation_profile || eventPayload.operation_profile || "-",
    strategyFamily: strategyPlan?.strategy_family || eventPayload.strategy_family || "-",
    strategyTemplate: strategyPlan?.strategy_template || eventPayload.strategy_template || "-",
    policyContext: strategyPlan?.policy_hint || eventPayload.policy_hint || "-",
    strategyAction: strategyPlan?.action || eventPayload.strategy_action || "-",
    strategyName: strategyPlan?.strategy_name || eventPayload.strategy_name || "-",
    targetPosition: formatPositionPct(
      strategyPlan?.target_position_pct ?? eventPayload.target_position_pct,
    ),
    strategyWindow: buildStrategyWindowText(
      strategyPlan?.entry_delay_minutes ?? eventPayload.entry_delay_minutes,
      strategyPlan?.planned_holding_minutes ?? eventPayload.planned_holding_minutes,
    ),
    expectedEdge: formatBps(strategyPlan?.expected_edge_bps ?? eventPayload.expected_edge_bps),
    strategyConfidence: buildStrategyConfidenceText(
      strategyPlan?.confidence ?? eventPayload.strategy_confidence,
    ),
    strategyRationale: strategyPlan?.rationale || eventPayload.strategy_rationale || "-",
  };
}

function formatAccountAction(value) {
  switch (value) {
    case "round_trip":
      return "时间线结算完成";
    case "round_trip_partial":
      return "部分时间线结算";
    case "cash_blocked":
      return "未能入场";
    case "blocked":
      return "阻断";
    case "skipped":
      return "跳过";
    case null:
    case undefined:
      return "-";
    default:
      return value;
  }
}

function buildTradeFallbackNote(decisionResult) {
  if (decisionResult.status === "rejected") {
    return "模拟结果接口暂不可用，已降级展示识别与策略摘要。";
  }
  return "-";
}

function buildAccountFallbackNote(eventPayload, decisionResult) {
  if (decisionResult.status === "rejected" && eventPayload.account_action) {
    return "资金池接口暂不可用，已降级展示事件详情中的时间线摘要。";
  }
  if (decisionResult.status === "rejected") {
    return "资金池接口暂不可用。";
  }
  return "-";
}

function buildReplaySummary(eventPayload, replayPath, decisionResult) {
  if (replayPath.length) {
    return `共 ${replayPath.length} 个阶段：${replayPath.map((item) => item.phase).join(" → ")}`;
  }
  if (Array.isArray(eventPayload.replay_path_preview) && eventPayload.replay_path_preview.length) {
    return `共 ${eventPayload.replay_phase_count || eventPayload.replay_path_preview.length} 个阶段：${eventPayload.replay_path_preview.join(" → ")}`;
  }
  if (decisionResult?.status === "rejected") {
    return "回放接口暂不可用，已降级展示摘要。";
  }
  return "未生成回放路径";
}

function buildReplayPathItems(replayPath, eventPayload) {
  if (replayPath.length) {
    return replayPath
      .map((item) => {
        const label = escapeHtml(item.phase || "-");
        const ts = escapeHtml(formatShortTime(item.ts));
        const price = escapeHtml(formatCurrency(item.reference_price));
        const liquidity = escapeHtml(
          item.liquidity_score == null ? "-" : formatNumber(item.liquidity_score, 2),
        );
        const note = escapeHtml(item.note || "-");
        return `<li><div><strong>${label}</strong><small>${ts}</small></div><div><span>${price}</span><small>流动性 ${liquidity}</small></div><p>${note}</p></li>`;
      })
      .join("");
  }

  if (Array.isArray(eventPayload.replay_path_preview) && eventPayload.replay_path_preview.length) {
    return eventPayload.replay_path_preview
      .map(
        (phase, index) =>
          `<li><div><strong>${escapeHtml(phase)}</strong><small>阶段 ${index + 1}</small></div><div><span>-</span><small>等待完整回放</small></div><p>当前仅有摘要阶段信息。</p></li>`,
      )
      .join("");
  }

  return '<li><div><strong>暂无回放阶段</strong><small>-</small></div><div><span>-</span><small>-</small></div><p>请先初始化演示数据。</p></li>';
}

function buildAccountAsofText(value, timelineSeq) {
  if (!value) {
    return "账户快照时点待生成";
  }
  const seqSuffix = timelineSeq == null ? "" : ` · 序号 #${timelineSeq}`;
  return `账户快照时点 ${formatShortTime(value)}${seqSuffix}`;
}

function formatSimulatorConnectionStatus(config) {
  if (!config.enabled) {
    return "未开启";
  }
  if (!config?.base_url) {
    return "未配置";
  }
  if (config.connection_status === "ok") {
    return "已连接";
  }
  if (config.connection_status === "error") {
    return "连接异常";
  }
  return "待同步";
}

function buildSimulatorConnectionDetail(config) {
  if (!config?.enabled) {
    return "请先开启仿真交易接入并保存配置。";
  }
  if (!config?.base_url) {
    return "请先填写服务器地址并保存配置。";
  }
  const lastChecked = config.last_checked_at
    ? `最近同步 ${formatDateTime(config.last_checked_at, { includeYear: false, withSeconds: true })}`
    : "尚未执行账户同步";
  const sessionState = config?.bridge_session_state
    ? ` · 会话 ${formatBridgeSessionStateLabel(config.bridge_session_state)}`
    : "";
  if (config.connection_error) {
    return `${lastChecked}${sessionState} · ${config.connection_error}`;
  }
  if (config.bridge_session_error) {
    return `${lastChecked}${sessionState} · ${config.bridge_session_error}`;
  }
  return `${lastChecked}${sessionState} · 账户 ${config.account_id || "-"}`;
}

function buildSimulatorAccountDetail(account) {
  if (!account) {
    return "可用资金 -";
  }
  return `可用资金 ${formatCurrency(account.available_cash)} · 持仓 ${account.position_count} 只`;
}

function buildSimulatorOrderDetail(order) {
  if (!order) {
    return "当前未选择事件，或仿真交易接入尚未产生委托。";
  }
  const providerOrderId = order.provider_order_id ? `#${order.provider_order_id}` : "无外部单号";
  const qty = order.requested_quantity == null ? "-" : `${order.requested_quantity} 股`;
  const price = order.limit_price == null ? "市价/未返回" : formatCurrency(order.limit_price);
  return `${providerOrderId} · ${qty} · ${price}`;
}

function buildSimulatorFillDetail(order) {
  if (!order) {
    return "成交明细：-";
  }
  const filled = order.filled_quantity == null ? 0 : order.filled_quantity;
  const avgFillPrice = order.avg_fill_price == null ? "-" : formatCurrency(order.avg_fill_price);
  return `成交明细：已成交 ${filled} 股 · 成交均价 ${avgFillPrice}`;
}

function buildSimulatorStatusMessage(config, account, order) {
  if (!config?.enabled) {
    return DEFAULT_FALLBACK_NOTE;
  }
  if (order) {
    if (order.quote_validation_status === "warning_only") {
      const warning = order.quote_warning || "当前委托提交时未完成合法价校验。";
      if (order.note) {
        return `${order.note}（${warning}）`;
      }
      return `当前委托提交时采用 warning-only 放行。${warning}`;
    }
    return order.note || "当前选中事件的外部模拟盘委托已返回最新状态。";
  }
  if (account) {
    const syncedAt = account.synced_at ? formatDateTime(account.synced_at, { withSeconds: true }) : "-";
    return `外部账户最近同步于 ${syncedAt}，可继续提交当前选中事件。`;
  }
  if (config?.connection_status === "ok") {
    return "接入已保存，可继续同步账户或提交当前事件。";
  }
  return buildFallbackNarrative();
}

function renderSimulatorState(simulatorState, order, options = {}) {
  const { preserveInputs = false } = options;
  const shouldPreserveInputs = preserveInputs && state.simulatorConfigDirty;
  const config = simulatorState?.config || null;
  const account = simulatorState?.account || null;
  const connectionStatus = formatSimulatorConnectionStatus(config);
  const connectionTone = config?.enabled
    ? getLifecycleTone(config?.connection_status || "pending")
    : "muted";
  const routeLine = buildRouteLineText(config);
  const fallbackNarrative = buildFallbackNarrative();
  const providerLabel = formatSimulatorProviderLabel(config?.provider);
  const activeRoute = buildActiveRouteLabel(config);
  const orderStatus = order ? formatExecutionStatusLabel(order.order_status, "处理中") : "未提交";

  if (!shouldPreserveInputs) {
    elements.simulatorEnabled.checked = Boolean(config?.enabled);
    elements.simulatorBaseUrl.value = config?.base_url || DEFAULT_SIMULATOR_BASE_URL;
    elements.simulatorAccountId.value = config?.account_id || "";
    elements.simulatorApiToken.value = "";
    state.simulatorBaseUrlTouched = false;
    state.simulatorConfigDirty = false;
  }

  elements.workbenchSimulatorKpiStatus.textContent = connectionStatus;
  elements.workbenchSimulatorKpiEquity.textContent = formatCurrency(account?.total_equity);
  elements.workbenchSimulatorKpiMeta.textContent = routeLine;
  elements.workbenchSimulatorRouteLine.textContent = routeLine;

  elements.simulatorConnectionStatus.textContent = connectionStatus;
  elements.simulatorConnectionDetail.textContent = buildSimulatorConnectionDetail(config);
  elements.simulatorTotalEquity.textContent = formatCurrency(account?.total_equity);
  elements.simulatorAvailableCash.textContent = buildSimulatorAccountDetail(account);
  elements.simulatorOrderStatus.textContent = orderStatus;
  elements.simulatorOrderDetail.textContent = buildSimulatorOrderDetail(order);
  elements.simulatorStatusMessage.textContent = buildSimulatorStatusMessage(config, account, order);

  elements.settingsConnectionStatus.textContent = connectionStatus;
  elements.settingsConnectionDetail.textContent = buildSimulatorConnectionDetail(config);
  elements.settingsProviderLabel.textContent = providerLabel;
  elements.settingsActiveRoute.textContent = activeRoute;
  elements.settingsAccountIdText.textContent = config?.account_id || account?.account_id || "-";
  elements.settingsLastChecked.textContent = config?.last_checked_at
    ? formatDateTime(config.last_checked_at, { withSeconds: true })
    : "未同步";
  elements.settingsBridgeSessionState.textContent = formatBridgeSessionStateLabel(
    config?.bridge_session_state,
  );
  elements.settingsBridgeSessionSnapshot.textContent = formatBridgeSessionSnapshotLabel(
    config?.bridge_session_has_snapshot,
  );
  elements.settingsBridgeSessionLastSynced.textContent = config?.bridge_session_last_synced_at
    ? formatDateTime(config.bridge_session_last_synced_at, { withSeconds: true })
    : "-";
  elements.settingsConnectionError.textContent =
    config?.connection_error || config?.bridge_session_error || "无";
  elements.settingsFallbackNote.textContent = fallbackNarrative;

  elements.settingsTotalEquity.textContent = formatCurrency(account?.total_equity);
  elements.settingsAvailableCash.textContent = formatCurrency(account?.available_cash);
  elements.settingsMarketValue.textContent = formatCurrency(account?.market_value);
  elements.settingsPositionCount.textContent =
    account?.position_count == null ? "-" : `${account.position_count} 只`;
  elements.settingsLastSync.textContent = account?.synced_at
    ? `最近同步：${formatDateTime(account.synced_at, { withSeconds: true })}`
    : "最近同步：-";
  elements.settingsAccountNote.textContent = account?.note || "暂无账户附注。";

  elements.settingsOrderStatus.textContent = orderStatus;
  elements.settingsOrderDetail.textContent = buildSimulatorOrderDetail(order);
  elements.settingsOrderFill.textContent = buildSimulatorFillDetail(order);
  elements.settingsOrderSubmitted.textContent = order?.submitted_at
    ? `提交时间：${formatDateTime(order.submitted_at, { withSeconds: true })}`
    : "提交时间：-";
  elements.settingsOrderNote.textContent = order?.note
    ? order.note
    : state.selectedEventId
      ? "当前展示的是所选事件的最新外部委托。"
      : "当前未选择事件，暂无最新委托摘要。";
  if (order?.quote_validation_status === "warning_only" && order?.quote_warning) {
    elements.settingsOrderNote.textContent = `${elements.settingsOrderNote.textContent}（${order.quote_warning}）`;
  }

  setTone(elements.workbenchSimulatorKpiStatus, connectionTone);
  setTone(elements.workbenchSimulatorKpiEquity, getSignedTone(account?.total_equity));
  setTone(elements.simulatorConnectionStatus, connectionTone);
  setTone(elements.simulatorTotalEquity, getSignedTone(account?.total_equity));
  setTone(elements.simulatorOrderStatus, getLifecycleTone(order?.order_status));
  setTone(elements.settingsConnectionStatus, connectionTone);
  setTone(
    elements.settingsBridgeSessionState,
    getBridgeSessionTone(config?.bridge_session_state),
  );
  setTone(elements.settingsTotalEquity, getSignedTone(account?.total_equity));
  setTone(elements.settingsAvailableCash, getSignedTone(account?.available_cash));
  setTone(elements.settingsMarketValue, getSignedTone(account?.market_value));
  setTone(elements.settingsOrderStatus, getLifecycleTone(order?.order_status));
  toggleSimulatorButtons(false);
}

function toggleSimulatorButtons(disabled) {
  elements.simulatorSaveButton.disabled = disabled;
  const simulatorEnabled = Boolean(elements.simulatorEnabled?.checked);
  elements.simulatorSyncButton.disabled = disabled || !simulatorEnabled;
  elements.simulatorSubmitButton.disabled = disabled || !simulatorEnabled;
}

async function bootstrap() {
  elements.bootstrapButton.disabled = true;
  elements.bootstrapButton.textContent = "初始化中…";
  try {
    await requestJson("/api/mvp/bootstrap", { method: "POST" });
    await Promise.all([loadSummary(), loadEvents()]);
    const simulatorReady = await refreshSimulatorModule({
      preserveInputs: false,
      degradedMessage: "演示数据已重新初始化，外部模拟盘状态暂未刷新。",
    });
    if (simulatorReady) {
      setActionStatus("演示数据已重新初始化。", false);
    }
  } catch (error) {
    clearWorkbenchLoadingState();
    setActionStatus(error.message || "演示数据初始化失败。", true);
  } finally {
    elements.bootstrapButton.disabled = false;
    elements.bootstrapButton.textContent = "初始化演示数据";
  }
}

async function backfillStrategyMetadata() {
  elements.backfillButton.disabled = true;
  elements.backfillButton.textContent = "回填中…";
  setActionStatus("正在补齐历史策略快照…", false);
  try {
    const payload = await requestJson("/api/mvp/backfill-strategy-metadata", { method: "POST" });
    await Promise.all([loadSummary(), loadEvents()]);
    const simulatorReady = await refreshSimulatorModule({
      preserveInputs: true,
      degradedMessage: `${buildBackfillStatusText(payload)} 外部模拟盘状态暂未刷新。`,
    });
    if (simulatorReady) {
      setActionStatus(buildBackfillStatusText(payload), false);
    }
  } catch (error) {
    clearWorkbenchLoadingState();
    setActionStatus(error.message || "历史策略元数据回填失败。", true);
  } finally {
    elements.backfillButton.disabled = false;
    elements.backfillButton.textContent = "回填历史策略元数据";
  }
}

async function saveSimulatorConfig() {
  const enabled = Boolean(elements.simulatorEnabled.checked);
  const payload = {
    provider: "gmtrade_simulator",
    base_url: elements.simulatorBaseUrl.value.trim(),
    account_id: elements.simulatorAccountId.value.trim(),
    api_token: elements.simulatorApiToken.value.trim() || null,
    enabled,
  };

  if (enabled) {
    if (!payload.base_url) {
      setActionStatus("开启前请先填写服务器地址。", true);
      return;
    }
    if (!payload.account_id) {
      setActionStatus("开启前请先填写账户 ID。", true);
      return;
    }
    if (!payload.api_token) {
      setActionStatus("开启前请先填写 API Token。", true);
      return;
    }
  }

  toggleSimulatorButtons(true);
  try {
    const result = await requestJson("/api/simulator/configure", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    state.simulatorState = result.state;
    state.selectedSimulatorOrder = null;
    const historyReady = await loadSimulatorHistory({
      swallowError: true,
      connectionEmptyMessage: "配置已保存，但连接日志暂未刷新。",
      orderEmptyMessage: "配置已保存，但委托历史暂未刷新。",
    });
    renderSimulatorState(result.state, state.selectedSimulatorOrder);
    setActionStatus(buildHistoryRefreshStatusText(result.message, historyReady), false);
  } catch (error) {
    setActionStatus(error.message || "模拟盘配置保存失败。", true);
    renderSimulatorUnavailable(error.message || "模拟盘配置保存失败。");
  } finally {
    toggleSimulatorButtons(false);
  }
}

async function syncSimulatorAccount() {
  toggleSimulatorButtons(true);
  setActionStatus("正在同步外部模拟盘账户…", false);
  try {
    const result = await requestJson("/api/simulator/sync-account", { method: "POST" });
    state.simulatorState = result.state;
    const historyReady = await loadSimulatorHistory({
      swallowError: true,
      connectionEmptyMessage: "账户同步成功，但连接日志暂未刷新。",
      orderEmptyMessage: "账户同步成功，但委托历史暂未刷新。",
    });
    renderSimulatorState(result.state, state.selectedSimulatorOrder, { preserveInputs: true });
    setActionStatus(buildHistoryRefreshStatusText(result.message, historyReady), false);
  } catch (error) {
    setActionStatus(error.message || "模拟盘账户同步失败。", true);
    await refreshSimulatorModule({ preserveInputs: true, surfaceStatus: false });
  } finally {
    toggleSimulatorButtons(false);
  }
}

async function submitSelectedEventToSimulator() {
  if (!state.selectedEventId) {
    setActionStatus("请先选择一个事件，再提交到外部模拟盘。", true);
    return;
  }
  toggleSimulatorButtons(true);
  setActionStatus("正在把当前事件提交到外部模拟盘…", false);
  try {
    const result = await requestJson(`/api/simulator/events/${state.selectedEventId}/submit`, {
      method: "POST",
    });
    state.simulatorState = result.state;
    state.selectedSimulatorOrder = result.order || null;
    const historyReady = await loadSimulatorHistory({
      swallowError: true,
      connectionEmptyMessage: "委托提交成功，但连接日志暂未刷新。",
      orderEmptyMessage: "委托提交成功，但委托历史暂未刷新。",
    });
    renderSimulatorState(result.state, state.selectedSimulatorOrder, { preserveInputs: true });
    setActionStatus(buildHistoryRefreshStatusText(result.message, historyReady), false);
  } catch (error) {
    setActionStatus(error.message || "提交到外部模拟盘失败。", true);
    await refreshSimulatorModule({ preserveInputs: true, surfaceStatus: false });
  } finally {
    toggleSimulatorButtons(false);
  }
}

async function refreshAll() {
  try {
    await Promise.all([loadHealth(), loadSummary(), loadEvents()]);
    await refreshSimulatorModule({ preserveInputs: true });
    state.lastRefreshAt = new Date();
    renderSystemStatus();
  } catch (error) {
    showError(error.message);
    throw error;
  }
}

function showError(message) {
  const safeMessage = escapeHtml(message || "发生未知错误");
  elements.eventsTableBody.innerHTML = `<tr><td colspan="4" class="empty-row">${safeMessage}</td></tr>`;
  elements.detailEmpty.classList.remove("hidden");
  elements.detailContent.classList.add("hidden");
  elements.detailEmpty.textContent = message || "工作台数据载入异常";
  state.systemHealthy = false;
  renderSystemStatus();
  setPanelLoading(elements.eventsPanel, false);
  setPanelLoading(elements.detailPanel, false);
}

function extractErrorMessage(payload, status) {
  const detail = payload?.detail;
  if (typeof detail === "string" && detail.trim()) {
    return detail;
  }
  if (Array.isArray(detail) && detail.length) {
    const parts = detail
      .map((item) => {
        if (typeof item === "string") {
          return item;
        }
        if (item && typeof item === "object" && typeof item.msg === "string") {
          return item.msg;
        }
        return null;
      })
      .filter(Boolean);
    if (parts.length) {
      return parts.join("；");
    }
  }
  if (detail && typeof detail === "object") {
    if (typeof detail.msg === "string" && detail.msg.trim()) {
      return detail.msg;
    }
    try {
      return JSON.stringify(detail);
    } catch {
      return `请求失败: ${status}`;
    }
  }
  return `请求失败: ${status}`;
}

elements.bootstrapButton.addEventListener("click", bootstrap);
elements.backfillButton.addEventListener("click", backfillStrategyMetadata);
elements.simulatorSaveButton.addEventListener("click", saveSimulatorConfig);
elements.simulatorSyncButton.addEventListener("click", syncSimulatorAccount);
elements.simulatorSubmitButton.addEventListener("click", submitSelectedEventToSimulator);
elements.refreshButton.addEventListener("click", () => {
  refreshAll().catch(() => {});
});
function handleEventsTableInteraction(event) {
  const target = event.target instanceof Element ? event.target.closest("[data-event-id]") : null;
  if (!target) {
    return;
  }
  handleEventSelectionRequest(Number(target.dataset.eventId));
}

elements.eventsTableBody.addEventListener("click", handleEventsTableInteraction);
elements.eventsTableBody.addEventListener("pointerup", handleEventsTableInteraction);
elements.filterForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await loadEvents();
  } catch (error) {
    showError(error.message);
  }
});
elements.simulatorConfigForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  await saveSimulatorConfig();
});

for (const button of elements.pageTabs) {
  button.addEventListener("click", () => {
    handlePageSwitchRequest(button.dataset.pageTarget);
  });
  button.addEventListener("pointerup", () => {
    handlePageSwitchRequest(button.dataset.pageTarget);
  });
  button.addEventListener("mousedown", () => {
    handlePageSwitchRequest(button.dataset.pageTarget);
  });
}

elements.simulatorOpenSettings.addEventListener("click", () => {
  handlePageSwitchRequest("settings");
});
elements.simulatorOpenSettings.addEventListener("pointerup", () => {
  handlePageSwitchRequest("settings");
});
elements.simulatorOpenSettings.addEventListener("mousedown", () => {
  handlePageSwitchRequest("settings");
});

elements.simulatorBaseUrl.addEventListener("input", () => {
  state.simulatorBaseUrlTouched = true;
  markSimulatorConfigDirty();
  toggleSimulatorButtons(false);
});

elements.simulatorEnabled.addEventListener("change", () => {
  markSimulatorConfigDirty();
  if (!elements.simulatorBaseUrl.value.trim()) {
    elements.simulatorBaseUrl.value = DEFAULT_SIMULATOR_BASE_URL;
  }
  toggleSimulatorButtons(false);
});

elements.simulatorAccountId.addEventListener("input", () => {
  markSimulatorConfigDirty();
  toggleSimulatorButtons(false);
});

elements.simulatorApiToken.addEventListener("input", () => {
  markSimulatorConfigDirty();
  toggleSimulatorButtons(false);
});

refreshAll().catch((error) => {
  showError(error.message);
});

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}
