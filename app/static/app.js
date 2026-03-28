const MAIN_PAGES = ["overview", "strategies", "simulator-console", "orchestration", "historical-eval", "manual-review", "execution-monitor", "settings"];
const SECONDARY_PAGES = [];
const DEFAULT_HISTORICAL_EVAL_LOOKBACK_DAYS = 90;
const MAX_HISTORICAL_EVAL_SPAN_DAYS = 120;

const state = {
  route: {
    mainPage: "overview",
    secondaryPage: null,
    lastMainPage: "overview",
  },
  currentPage: "overview",
  drawer: {
    active: null,
    context: null,
  },
  selectedEventId: null,
  selectedEventContext: null,
  selectedOrchestrationRunDetail: null,
  selectedManualReviewTask: null,
  events: [],
  manualReviewTasks: [],
  manualReviewDrawerTaskId: null,
  manualReviewActionSubmitting: false,
  manualReviewDetailRequestToken: 0,
  executionMonitorRecords: [],
  selectedExecutionMonitorRecordKey: null,
  historicalEvalSummary: null,
  historicalEvalEvents: [],
  selectedHistoricalEvalEventKey: null,
  selectedHistoricalEvalDetail: null,
  selectedHistoricalEvalDecision: null,
  executionMonitorRequestToken: 0,
  executionMonitorDetailRequestToken: 0,
  historicalEvalSummaryRequestToken: 0,
  historicalEvalEventsRequestToken: 0,
  historicalEvalDetailRequestToken: 0,
  eventsRequestToken: 0,
  detailRequestToken: 0,
  simulatorState: null,
  selectedSimulatorOrder: null,
  simulatorConnectionLogs: [],
  selectedSimulatorConnectionLogIndex: null,
  selectedSimulatorConnectionLogKey: null,
  simulatorOrderHistory: [],
  simulatorBaseUrlTouched: false,
  simulatorConfigDirty: false,
  systemHealthy: null,
  lastRefreshAt: null,
  pageLoadToken: 0,
};

const DEFAULT_SIMULATOR_BASE_URL = "http://47.103.113.160:44000";
const DEFAULT_PROVIDER_LABEL = "仿真交易接入";
const DEFAULT_FALLBACK_NOTE =
  "仿真交易接入默认关闭；开启前必须填写服务器地址、账户 ID 与 API Token。";

const elementGroups = {
  navigation: {
    pageTabs: Array.from(document.querySelectorAll(".sidebar-item[data-page-target]")),
    pageViews: Array.from(document.querySelectorAll("[data-page-name]")),
  },
  pages: {
    pageOverview: document.getElementById("page-overview"),
    pageStrategies: document.getElementById("page-strategies"),
    pageOrchestration: document.getElementById("page-orchestration"),
    pageHistoricalEval: document.getElementById("page-historical-eval"),
    pageSettings: document.getElementById("page-settings"),
    pageManualReview: document.getElementById("page-manual-review"),
    pageExecutionMonitor: document.getElementById("page-execution-monitor"),
  },
  drawers: {
    manualReviewDrawer: document.getElementById("manual-review-drawer"),
    executionMonitorDrawer: document.getElementById("execution-monitor-drawer"),
    settingsLogDrawer: document.getElementById("settings-log-drawer"),
  },
  sharedStatus: {
    healthDot: document.getElementById("health-dot"),
    healthText: document.getElementById("health-text"),
    simulatorOpenSettings: document.getElementById("simulator-open-settings"),
  },
  overview: {
    totalEvents: document.getElementById("total-events"),
    highSeverityEvents: document.getElementById("high-severity-events"),
    coveredSymbols: document.getElementById("covered-symbols"),
    avgHoldingMinutes: document.getElementById("avg-holding-minutes"),
    endingTotalEquity: document.getElementById("ending-total-equity"),
    endingSnapshotAsof: document.getElementById("ending-snapshot-asof"),
    portfolioReturnRate: document.getElementById("portfolio-return-rate"),
    overviewSimulatorKpiStatus: document.getElementById("overview-simulator-kpi-status"),
    overviewSimulatorKpiEquity: document.getElementById("overview-simulator-kpi-equity"),
    overviewSimulatorKpiMeta: document.getElementById("overview-simulator-kpi-meta"),
    overviewRecentRunsList: document.getElementById("overview-recent-runs-list"),
    overviewRecentEventsList: document.getElementById("overview-recent-events-list"),
    overviewRiskQueueList: document.getElementById("overview-risk-queue-list"),
    overviewReviewPendingCount: document.getElementById("overview-review-pending-count"),
    overviewReviewPriority: document.getElementById("overview-review-priority"),
    overviewReviewStatus: document.getElementById("overview-review-status"),
  },
  orchestrationContext: {
    orchestrationContextCard: document.getElementById("orchestration-context-card"),
    orchestrationDetailContent: document.getElementById("detail-content"),
    orchestrationSimulatorRouteLine: document.getElementById("orchestration-simulator-route-line"),
    orchestrationBasicList: document.getElementById("orchestration-basic-list"),
    orchestrationParamsList: document.getElementById("orchestration-params-list"),
    orchestrationRangeList: document.getElementById("orchestration-range-list"),
    orchestrationWorkflowList: document.getElementById("orchestration-workflow-list"),
    orchestrationValidationList: document.getElementById("orchestration-validation-list"),
    orchestrationHistoryList: document.getElementById("orchestration-history-list"),
    orchestrationReviewStatusBadge: document.getElementById("orchestration-review-status-badge"),
    orchestrationReviewStatusText: document.getElementById("orchestration-review-status-text"),
    orchestrationContextSummary: document.getElementById("orchestration-context-summary"),
    orchestrationContextMeta: document.getElementById("orchestration-context-meta"),
    orchestrationSaveButton: document.getElementById("orchestration-save-button"),
    orchestrationSaveRunButton: document.getElementById("orchestration-save-run-button"),
    eventsTableBody: document.getElementById("events-table-body"),
    filterForm: document.getElementById("filter-form"),
    refreshButton: document.getElementById("refresh-button"),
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
  },
  historicalEval: {
    historicalEvalSummaryCard: document.getElementById("historical-eval-summary-card"),
    historicalEvalSummaryMeta: document.getElementById("historical-eval-summary-meta"),
    historicalEvalSummaryScope: document.getElementById("historical-eval-summary-scope"),
    historicalEvalTotalEvents: document.getElementById("historical-eval-total-events"),
    historicalEvalCoveredSymbols: document.getElementById("historical-eval-covered-symbols"),
    historicalEvalPaperTradeCount: document.getElementById("historical-eval-paper-trade-count"),
    historicalEvalWinRate: document.getElementById("historical-eval-win-rate"),
    historicalEvalWinningTradeMeta: document.getElementById("historical-eval-winning-trade-meta"),
    historicalEvalTotalNetPnl: document.getElementById("historical-eval-total-net-pnl"),
    historicalEvalAvgReturnMeta: document.getElementById("historical-eval-avg-return-meta"),
    historicalEvalMaxDrawdown: document.getElementById("historical-eval-max-drawdown"),
    historicalEvalContextCard: document.getElementById("historical-eval-context-card"),
    historicalEvalFilterForm: document.getElementById("historical-eval-filter-form"),
    historicalEvalStartDate: document.getElementById("historical-eval-start-date"),
    historicalEvalEndDate: document.getElementById("historical-eval-end-date"),
    historicalEvalAsOfDate: document.getElementById("historical-eval-as-of-date"),
    historicalEvalSymbolsInput: document.getElementById("historical-eval-symbols-input"),
    historicalEvalEventTypeSelect: document.getElementById("historical-eval-event-type-select"),
    historicalEvalBoardSelect: document.getElementById("historical-eval-board-select"),
    historicalEvalRefreshButton: document.getElementById("historical-eval-refresh-button"),
    historicalEvalTableBody: document.getElementById("historical-eval-table-body"),
    historicalEvalDetailEmpty: document.getElementById("historical-eval-detail-empty"),
    historicalEvalDetailContent: document.getElementById("historical-eval-detail-content"),
    historicalEvalDetailEventType: document.getElementById("historical-eval-detail-event-type"),
    historicalEvalDetailSymbol: document.getElementById("historical-eval-detail-symbol"),
    historicalEvalDetailSummary: document.getElementById("historical-eval-detail-summary"),
    historicalEvalDetailTradeDate: document.getElementById("historical-eval-detail-trade-date"),
    historicalEvalDetailAsOfDate: document.getElementById("historical-eval-detail-as-of-date"),
    historicalEvalDetailStrategyAction: document.getElementById("historical-eval-detail-strategy-action"),
    historicalEvalDetailTradeStatus: document.getElementById("historical-eval-detail-trade-status"),
    historicalEvalDetailNetPnl: document.getElementById("historical-eval-detail-net-pnl"),
    historicalEvalDetailGrossPnl: document.getElementById("historical-eval-detail-gross-pnl"),
    historicalEvalDetailNetReturnBps: document.getElementById("historical-eval-detail-net-return-bps"),
    historicalEvalDetailGrossReturnBps: document.getElementById("historical-eval-detail-gross-return-bps"),
    historicalEvalDetailMaxDrawdown: document.getElementById("historical-eval-detail-max-drawdown"),
    historicalEvalDetailHoldingDays: document.getElementById("historical-eval-detail-holding-days"),
    historicalEvalDetailTargetPosition: document.getElementById("historical-eval-detail-target-position"),
    historicalEvalDetailOperationProfile: document.getElementById("historical-eval-detail-operation-profile"),
    historicalEvalDetailExpectedEdge: document.getElementById("historical-eval-detail-expected-edge"),
    historicalEvalDetailConfidence: document.getElementById("historical-eval-detail-confidence"),
    historicalEvalDetailDataAnchor: document.getElementById("historical-eval-detail-data-anchor"),
    historicalEvalDetailDataQuality: document.getElementById("historical-eval-detail-data-quality"),
    historicalEvalDetailBasicList: document.getElementById("historical-eval-detail-basic-list"),
    historicalEvalDetailStrategyList: document.getElementById("historical-eval-detail-strategy-list"),
    historicalEvalDetailRationale: document.getElementById("historical-eval-detail-rationale"),
    historicalEvalDetailTopFeatures: document.getElementById("historical-eval-detail-top-features"),
    historicalEvalDetailReplayPath: document.getElementById("historical-eval-detail-replay-path"),
    historicalEvalDetailPortfolioList: document.getElementById("historical-eval-detail-portfolio-list"),
    historicalEvalDetailPaperTradeList: document.getElementById("historical-eval-detail-paper-trade-list"),
  },
  settingsAndSimulator: {
    simulatorConfigForm:
      document.getElementById("settings-simulator-config-form") ||
      document.getElementById("simulator-config-form"),
    simulatorEnabled:
      document.getElementById("settings-simulator-enabled") ||
      document.getElementById("simulator-enabled"),
    simulatorBaseUrl:
      document.getElementById("settings-simulator-base-url") ||
      document.getElementById("simulator-base-url"),
    simulatorAccountId:
      document.getElementById("settings-simulator-account-id") ||
      document.getElementById("simulator-account-id"),
    simulatorApiToken:
      document.getElementById("settings-simulator-api-token") ||
      document.getElementById("simulator-api-token"),
    simulatorSaveButton:
      document.getElementById("settings-simulator-save-button") ||
      document.getElementById("simulator-save-button"),
    simulatorSyncButton:
      document.getElementById("settings-simulator-sync-button") ||
      document.getElementById("simulator-sync-button"),
    simulatorSubmitButton: document.getElementById("simulator-submit-button"),
    simulatorConnectionStatus: document.getElementById("simulator-connection-status"),
    simulatorConnectionDetail: document.getElementById("simulator-connection-detail"),
    simulatorTotalEquity: document.getElementById("simulator-total-equity"),
    simulatorAvailableCash: document.getElementById("simulator-available-cash"),
    simulatorOrderStatus: document.getElementById("simulator-order-status"),
    simulatorOrderDetail: document.getElementById("simulator-order-detail"),
    simulatorStatusMessage: document.getElementById("simulator-status-message"),
    settingsConnectionStatus:
      document.getElementById("settings-v2-connection-status") ||
      document.getElementById("settings-connection-status"),
    settingsConnectionDetail:
      document.getElementById("settings-v2-connection-detail") ||
      document.getElementById("settings-connection-detail"),
    settingsProviderLabel:
      document.getElementById("settings-v2-provider-label") ||
      document.getElementById("settings-provider-label"),
    settingsActiveRoute:
      document.getElementById("settings-v2-active-route") ||
      document.getElementById("settings-active-route"),
    settingsAccountIdText:
      document.getElementById("settings-v2-account-id-text") ||
      document.getElementById("settings-account-id-text"),
    settingsLastChecked:
      document.getElementById("settings-v2-last-checked") ||
      document.getElementById("settings-last-checked"),
    settingsBridgeSessionState:
      document.getElementById("settings-v2-bridge-session-state") ||
      document.getElementById("settings-bridge-session-state"),
    settingsBridgeSessionSnapshot:
      document.getElementById("settings-v2-bridge-session-snapshot") ||
      document.getElementById("settings-bridge-session-snapshot"),
    settingsBridgeSessionLastSynced:
      document.getElementById("settings-v2-bridge-session-last-synced") ||
      document.getElementById("settings-bridge-session-last-synced"),
    settingsConnectionError:
      document.getElementById("settings-v2-connection-error") ||
      document.getElementById("settings-connection-error"),
    settingsFallbackNote:
      document.getElementById("settings-v2-fallback-note") ||
      document.getElementById("settings-fallback-note"),
    settingsConnectionLogsBody:
      document.getElementById("settings-v2-connection-logs-body") ||
      document.getElementById("settings-connection-logs-body"),
    settingsTotalEquity:
      document.getElementById("settings-v2-total-equity") ||
      document.getElementById("settings-total-equity"),
    settingsAvailableCash:
      document.getElementById("settings-v2-available-cash") ||
      document.getElementById("settings-available-cash"),
    settingsMarketValue:
      document.getElementById("settings-v2-market-value") ||
      document.getElementById("settings-market-value"),
    settingsPositionCount:
      document.getElementById("settings-v2-position-count") ||
      document.getElementById("settings-position-count"),
    settingsLastSync:
      document.getElementById("settings-v2-last-sync") ||
      document.getElementById("settings-last-sync"),
    settingsAccountNote:
      document.getElementById("settings-v2-account-note") ||
      document.getElementById("settings-account-note"),
    settingsEnabledStatus: document.getElementById("settings-v2-enabled-status"),
    settingsAccessScope: document.getElementById("settings-v2-access-scope"),
    settingsLogDetailButton: document.getElementById("settings-log-detail-button"),
    settingsOrderStatus: document.getElementById("settings-order-status"),
    settingsOrderDetail: document.getElementById("settings-order-detail"),
    settingsOrderFill: document.getElementById("settings-order-fill"),
    settingsOrderSubmitted: document.getElementById("settings-order-submitted"),
    settingsOrderNote: document.getElementById("settings-order-note"),
    settingsOrderHistoryBody: document.getElementById("settings-order-history-body"),
  },
  settingsLogDrawer: {
    settingsLogDrawerClose: document.getElementById("settings-log-drawer-close"),
    settingsLogDrawerTitle: document.getElementById("settings-log-drawer-title"),
    settingsLogDrawerStatus: document.getElementById("settings-log-drawer-status"),
    settingsLogDrawerCreatedAt: document.getElementById("settings-log-drawer-created-at"),
    settingsLogDrawerProvider: document.getElementById("settings-log-drawer-provider"),
    settingsLogDrawerAccountId: document.getElementById("settings-log-drawer-account-id"),
    settingsLogDrawerAction: document.getElementById("settings-log-drawer-action"),
    settingsLogDrawerMessage: document.getElementById("settings-log-drawer-message"),
  },
  secondaryViews: {
    manualReviewQueueBody: document.getElementById("manual-review-queue-body"),
    manualReviewListSummary: document.getElementById("manual-review-list-summary"),
    manualReviewRefreshButton: document.getElementById("manual-review-refresh-button"),
    executionMonitorPageCard: document.querySelector("#page-execution-monitor .secondary-page-card"),
    executionMonitorSummary: document.getElementById("execution-monitor-summary"),
    executionMonitorOrderFlow: document.getElementById("execution-monitor-order-flow"),
    executionMonitorOrderFlowMeta: document.getElementById("execution-monitor-order-flow-meta"),
    executionMonitorRouteStatus: document.getElementById("execution-monitor-route-status"),
    executionMonitorRouteStatusMeta: document.getElementById("execution-monitor-route-status-meta"),
    executionMonitorFailureSummary: document.getElementById("execution-monitor-failure-summary"),
    executionMonitorFailureSummaryMeta: document.getElementById("execution-monitor-failure-summary-meta"),
    executionMonitorRecordsBody: document.getElementById("execution-monitor-records-body"),
  },
  executionMonitorDrawer: {
    executionMonitorDrawerClose: document.getElementById("execution-monitor-drawer-close"),
    executionMonitorDrawerTitle: document.getElementById("execution-monitor-drawer-title"),
    executionMonitorDrawerStatus: document.getElementById("execution-monitor-drawer-status"),
    executionMonitorDrawerEventId: document.getElementById("execution-monitor-drawer-event-id"),
    executionMonitorDrawerSymbol: document.getElementById("execution-monitor-drawer-symbol"),
    executionMonitorDrawerRunId: document.getElementById("execution-monitor-drawer-run-id"),
    executionMonitorDrawerIntentId: document.getElementById("execution-monitor-drawer-intent-id"),
    executionMonitorDrawerRoute: document.getElementById("execution-monitor-drawer-route"),
    executionMonitorDrawerUpdatedAt: document.getElementById("execution-monitor-drawer-updated-at"),
    executionMonitorDrawerDecision: document.getElementById("execution-monitor-drawer-decision"),
    executionMonitorDrawerSimulatorOrder: document.getElementById(
      "execution-monitor-drawer-simulator-order",
    ),
    executionMonitorDrawerOrders: document.getElementById("execution-monitor-drawer-orders"),
    executionMonitorDrawerFills: document.getElementById("execution-monitor-drawer-fills"),
    executionMonitorDrawerLogs: document.getElementById("execution-monitor-drawer-logs"),
  },
  manualReviewDrawer: {
    manualReviewDrawerClose: document.getElementById("manual-review-drawer-close"),
    manualReviewDrawerTitle: document.getElementById("manual-review-drawer-title"),
    manualReviewDrawerTaskStatus: document.getElementById("manual-review-drawer-task-status"),
    manualReviewDrawerTaskId: document.getElementById("manual-review-drawer-task-id"),
    manualReviewDrawerScope: document.getElementById("manual-review-drawer-scope"),
    manualReviewDrawerRunId: document.getElementById("manual-review-drawer-run-id"),
    manualReviewDrawerRequired: document.getElementById("manual-review-drawer-required"),
    manualReviewDrawerDeadline: document.getElementById("manual-review-drawer-deadline"),
    manualReviewDrawerUpdatedAt: document.getElementById("manual-review-drawer-updated-at"),
    manualReviewDrawerSummary: document.getElementById("manual-review-drawer-summary"),
    manualReviewDrawerReason: document.getElementById("manual-review-drawer-reason"),
    manualReviewDrawerTimeline: document.getElementById("manual-review-drawer-timeline"),
    manualReviewDrawerComment: document.getElementById("manual-review-drawer-comment"),
    manualReviewDrawerActionStatus: document.getElementById("manual-review-drawer-action-status"),
    manualReviewDrawerActionButtons: Array.from(
      document.querySelectorAll("#manual-review-drawer [data-manual-review-action]"),
    ),
  },
  actions: {
    bootstrapButton: document.getElementById("bootstrap-button"),
    backfillButton: document.getElementById("backfill-button"),
    actionStatus: document.getElementById("action-status"),
  },
};

const elements = Object.freeze(
  Object.values(elementGroups).reduce((acc, group) => {
    Object.assign(acc, group);
    return acc;
  }, {}),
);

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
    .map((item, index) => {
      const stableKey = buildConnectionLogStableKey(item);
      const createdAt = escapeHtml(formatDateTime(item.created_at, { withSeconds: true }));
      const action = escapeHtml(formatConnectionLogActionLabel(item.action));
      const status = escapeHtml(formatConnectionLogStatusLabel(item.status));
      const message = escapeHtml(item.message || "-");
      const tone = escapeHtml(getLifecycleTone(item.status));
      const isActive = state.selectedSimulatorConnectionLogKey
        ? state.selectedSimulatorConnectionLogKey === stableKey
        : state.selectedSimulatorConnectionLogIndex === index;
      const rowClass = isActive
        ? "settings-log-row is-active"
        : "settings-log-row";
      const ariaLabel = escapeHtml(
        `查看连接日志详情：${formatConnectionLogActionLabel(item.action)} ${formatConnectionLogStatusLabel(item.status)} ${formatDateTime(item.created_at, { withSeconds: true })}`,
      );
      return `
        <tr class="${rowClass}" data-connection-log-index="${index}" tabindex="0" role="button" aria-label="${ariaLabel}">
          <td>${createdAt}</td>
          <td>${action}</td>
          <td><span class="table-badge" data-tone="${tone}">${status}</span></td>
          <td>${message}</td>
        </tr>
      `;
    })
    .join("");
}

function getConnectionLogTimestamp(log) {
  const ts = parseDate(log?.created_at)?.getTime();
  return Number.isFinite(ts) ? ts : -Infinity;
}

function buildConnectionLogStableKey(log) {
  return [
    log?.created_at || "",
    log?.action || "",
    log?.status || "",
    log?.message || "",
    log?.provider || "",
    log?.account_id || "",
  ]
    .map((item) => String(item))
    .join("|");
}

function findConnectionLogIndexByKey(logs, key) {
  if (!Array.isArray(logs) || !logs.length || !key) {
    return -1;
  }
  return logs.findIndex((item) => buildConnectionLogStableKey(item) === key);
}

function pickLatestConnectionLogIndex(logs, predicate = null) {
  if (!Array.isArray(logs) || !logs.length) {
    return -1;
  }
  let latestIndex = -1;
  let latestTs = -Infinity;
  for (let index = 0; index < logs.length; index += 1) {
    const item = logs[index];
    if (typeof predicate === "function" && !predicate(item)) {
      continue;
    }
    const ts = getConnectionLogTimestamp(item);
    if (ts >= latestTs) {
      latestTs = ts;
      latestIndex = index;
    }
  }
  return latestIndex;
}

function findPreferredConnectionLogIndex(logs) {
  const errorIndex = pickLatestConnectionLogIndex(logs, (item) =>
    hasAnyKeyword(`${item?.status || ""} ${item?.message || ""}`, [
      "error",
      "failed",
      "reject",
      "异常",
      "失败",
    ]),
  );
  if (errorIndex >= 0) {
    return errorIndex;
  }
  return pickLatestConnectionLogIndex(logs);
}

function getSelectedConnectionLogItem() {
  const index = state.selectedSimulatorConnectionLogIndex;
  if (!Number.isInteger(index) || index < 0) {
    return null;
  }
  return state.simulatorConnectionLogs[index] || null;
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

function isExecutionAbnormalStatus(status) {
  return hasAnyKeyword(status, [
    "error",
    "fail",
    "reject",
    "cancel",
    "blocked",
    "异常",
    "失败",
    "阻断",
    "驳回",
  ]);
}

function formatExecutionRouteLabel(routeTarget) {
  const route = String(routeTarget ?? "").trim().toLowerCase();
  if (!route) {
    return "-";
  }
  if (route === "paper") {
    return "Paper";
  }
  if (route === "simulator") {
    return "Simulator";
  }
  if (route === "future_live") {
    return "Future Live";
  }
  return routeTarget;
}

function buildExecutionMonitorRecordKey(orchestrationRunId) {
  return `run:${orchestrationRunId}`;
}

function getExecutionMonitorRecordByKey(recordKey) {
  if (!recordKey) {
    return null;
  }
  return state.executionMonitorRecords.find((item) => item.key === recordKey) || null;
}

function updateExecutionMonitorRecordTime(record, rawValue) {
  if (!record || !rawValue) {
    return;
  }
  const ts = parseDate(rawValue)?.getTime();
  if (!Number.isFinite(ts)) {
    return;
  }
  if (!Number.isFinite(record.updatedAtTs) || ts >= record.updatedAtTs) {
    record.updatedAtTs = ts;
    record.updatedAtRaw = rawValue;
  }
}

function ensureExecutionMonitorRecord(recordMap, orchestrationRunId) {
  const runId = Number(orchestrationRunId);
  if (!Number.isFinite(runId)) {
    return null;
  }
  if (!recordMap.has(runId)) {
    recordMap.set(runId, {
      key: buildExecutionMonitorRecordKey(runId),
      orchestrationRunId: runId,
      intentId: null,
      symbol: "-",
      scopeLabel: "-",
      routeTarget: "",
      intentStatus: "",
      latestOrderStatus: "",
      orderTotal: 0,
      filledOrderCount: 0,
      abnormalOrderCount: 0,
      requiredManualReview: false,
      failureReason: "",
      updatedAtRaw: null,
      updatedAtTs: -Infinity,
    });
  }
  return recordMap.get(runId);
}

function buildExecutionMonitorRecords(intents, orders) {
  const recordMap = new Map();
  const latestIntentByRunId = new Map();
  const ordersByIntentId = new Map();

  const intentList = Array.isArray(intents) ? intents : [];
  for (const intent of intentList) {
    const runId = Number(intent?.orchestration_run_id);
    if (!Number.isFinite(runId)) {
      continue;
    }
    const latest = latestIntentByRunId.get(runId);
    if (!latest) {
      latestIntentByRunId.set(runId, intent);
      continue;
    }
    const latestIntentId = Number(latest?.id);
    const intentId = Number(intent?.id);
    if (!Number.isFinite(latestIntentId) || (Number.isFinite(intentId) && intentId >= latestIntentId)) {
      latestIntentByRunId.set(runId, intent);
    }
  }

  const orderList = Array.isArray(orders) ? orders : [];
  for (const order of orderList) {
    const intentId = Number(order?.execution_intent_id);
    if (!Number.isFinite(intentId)) {
      continue;
    }
    if (!ordersByIntentId.has(intentId)) {
      ordersByIntentId.set(intentId, []);
    }
    ordersByIntentId.get(intentId).push(order);
  }

  for (const [runId, latestIntent] of latestIntentByRunId.entries()) {
    const record = ensureExecutionMonitorRecord(recordMap, runId);
    if (!record || !latestIntent) {
      continue;
    }
    record.intentId = latestIntent?.id ?? null;
    record.symbol = latestIntent?.symbol || "-";
    record.scopeLabel = `${latestIntent?.scope_level || "-"} / ${latestIntent?.scope_key || "-"}`;
    record.routeTarget = latestIntent?.route_target || "";
    record.intentStatus = latestIntent?.intent_status || "";
    record.requiredManualReview = Boolean(latestIntent?.required_manual_review);
    updateExecutionMonitorRecordTime(
      record,
      latestIntent?.updated_at || latestIntent?.submitted_at || latestIntent?.created_at,
    );

    if (isExecutionAbnormalStatus(latestIntent?.intent_status)) {
      record.failureReason = latestIntent?.rationale || `执行意图状态：${latestIntent?.intent_status || "异常"}`;
    }

    const intentOrders = Array.isArray(ordersByIntentId.get(Number(latestIntent?.id)))
      ? ordersByIntentId.get(Number(latestIntent?.id))
      : [];
    record.orderTotal = intentOrders.length;
    let latestOrder = null;
    let latestOrderTs = -Infinity;
    let latestOrderId = -Infinity;
    for (const order of intentOrders) {
      const orderTs = parseDate(order?.updated_at || order?.created_at)?.getTime() ?? -Infinity;
      const orderId = Number(order?.id);
      if (
        !latestOrder
        || orderTs > latestOrderTs
        || (orderTs === latestOrderTs && Number.isFinite(orderId) && orderId >= latestOrderId)
      ) {
        latestOrder = order;
        latestOrderTs = orderTs;
        latestOrderId = Number.isFinite(orderId) ? orderId : latestOrderId;
      }

      if (!record.symbol || record.symbol === "-") {
        record.symbol = order?.symbol || record.symbol;
      }
      if (hasAnyKeyword(order?.order_status, ["filled", "成交"])) {
        record.filledOrderCount += 1;
      }
      if (isExecutionAbnormalStatus(order?.order_status)) {
        record.abnormalOrderCount += 1;
        if (!record.failureReason) {
          record.failureReason = order?.note || `委托状态：${order?.order_status || "异常"}`;
        }
      }
      updateExecutionMonitorRecordTime(record, order?.updated_at || order?.created_at);
    }
    record.latestOrderStatus = latestOrder?.order_status || "";
  }

  const fallbackOrdersByRunId = new Map();
  for (const order of orderList) {
    const runId = Number(order?.orchestration_run_id);
    if (!Number.isFinite(runId) || latestIntentByRunId.has(runId)) {
      continue;
    }
    if (!fallbackOrdersByRunId.has(runId)) {
      fallbackOrdersByRunId.set(runId, []);
    }
    fallbackOrdersByRunId.get(runId).push(order);
  }

  for (const [runId, runOrders] of fallbackOrdersByRunId.entries()) {
    const fallbackIntentId = runOrders.reduce((maxIntentId, item) => {
      const intentId = Number(item?.execution_intent_id);
      if (!Number.isFinite(intentId)) {
        return maxIntentId;
      }
      return Number.isFinite(maxIntentId) ? Math.max(maxIntentId, intentId) : intentId;
    }, -Infinity);
    const alignedOrders = Number.isFinite(fallbackIntentId)
      ? runOrders.filter((item) => Number(item?.execution_intent_id) === fallbackIntentId)
      : runOrders;

    const record = ensureExecutionMonitorRecord(recordMap, runId);
    if (!record) {
      continue;
    }
    record.intentId = Number.isFinite(fallbackIntentId) ? fallbackIntentId : record.intentId;
    record.orderTotal = alignedOrders.length;

    let latestOrder = null;
    let latestOrderTs = -Infinity;
    let latestOrderId = -Infinity;

    for (const order of alignedOrders) {
      const orderTs = parseDate(order?.updated_at || order?.created_at)?.getTime() ?? -Infinity;
      const orderId = Number(order?.id);
      if (
        !latestOrder
        || orderTs > latestOrderTs
        || (orderTs === latestOrderTs && Number.isFinite(orderId) && orderId >= latestOrderId)
      ) {
        latestOrder = order;
        latestOrderTs = orderTs;
        latestOrderId = Number.isFinite(orderId) ? orderId : latestOrderId;
      }

      if (!record.symbol || record.symbol === "-") {
        record.symbol = order?.symbol || record.symbol;
      }
      const orderStatus = order?.order_status || "";
      if (hasAnyKeyword(orderStatus, ["filled", "成交"])) {
        record.filledOrderCount += 1;
      }
      if (isExecutionAbnormalStatus(orderStatus)) {
        record.abnormalOrderCount += 1;
        if (!record.failureReason) {
          record.failureReason = order?.note || `委托状态：${orderStatus || "异常"}`;
        }
      }
      updateExecutionMonitorRecordTime(record, order?.updated_at || order?.created_at);
    }

    if (!record.routeTarget) {
      record.routeTarget = latestOrder?.route_target || "";
    }
    record.latestOrderStatus = latestOrder?.order_status || "";
  }

  return Array.from(recordMap.values()).sort((left, right) => {
    return (right.updatedAtTs || -Infinity) - (left.updatedAtTs || -Infinity);
  });
}

function summarizeExecutionMonitorMetrics(records, rules) {
  const recordList = Array.isArray(records) ? records : [];
  const totalChains = recordList.length;
  let totalOrders = 0;
  let totalFilledOrders = 0;
  let totalAbnormalOrders = 0;
  let warningChains = 0;
  const routeCounter = new Map();

  for (const item of recordList) {
    totalOrders += Number(item?.orderTotal || 0);
    totalFilledOrders += Number(item?.filledOrderCount || 0);
    totalAbnormalOrders += Number(item?.abnormalOrderCount || 0);
    if (Number(item?.abnormalOrderCount || 0) > 0 || isExecutionAbnormalStatus(item?.intentStatus)) {
      warningChains += 1;
    }
    const routeKey = String(item?.routeTarget || "").trim().toLowerCase();
    if (routeKey) {
      routeCounter.set(routeKey, Number(routeCounter.get(routeKey) || 0) + 1);
    }
  }

  const routeStats = Array.from(routeCounter.entries()).sort((left, right) => right[1] - left[1]);
  const topRoute = routeStats.length ? routeStats[0] : null;

  const ruleList = Array.isArray(rules) ? rules : [];
  const activeRuleCount = ruleList.filter((rule) => {
    const normalizedStatus = String(rule?.status ?? "").trim().toLowerCase();
    return ["active", "enabled", "生效", "启用"].includes(normalizedStatus);
  }).length;

  return {
    totalChains,
    totalOrders,
    totalFilledOrders,
    totalAbnormalOrders,
    warningChains,
    routeKinds: routeStats.length,
    topRouteKey: topRoute ? topRoute[0] : "",
    topRouteCount: topRoute ? Number(topRoute[1]) : 0,
    activeRuleCount,
  };
}

function renderExecutionMonitorSummary(metrics, { loading = false, errorMessage = "" } = {}) {
  if (!elements.executionMonitorSummary) {
    return;
  }

  if (loading) {
    elements.executionMonitorSummary.textContent = "正在加载执行监控摘要…";
    setTone(elements.executionMonitorSummary, "muted");
    if (elements.executionMonitorOrderFlow) {
      elements.executionMonitorOrderFlow.textContent = "-";
      setTone(elements.executionMonitorOrderFlow, "muted");
    }
    if (elements.executionMonitorRouteStatus) {
      elements.executionMonitorRouteStatus.textContent = "-";
      setTone(elements.executionMonitorRouteStatus, "muted");
    }
    if (elements.executionMonitorFailureSummary) {
      elements.executionMonitorFailureSummary.textContent = "-";
      setTone(elements.executionMonitorFailureSummary, "muted");
    }
    if (elements.executionMonitorOrderFlowMeta) {
      elements.executionMonitorOrderFlowMeta.textContent = "统计执行委托与成交状态";
    }
    if (elements.executionMonitorRouteStatusMeta) {
      elements.executionMonitorRouteStatusMeta.textContent = "统计各路由执行意图分布";
    }
    if (elements.executionMonitorFailureSummaryMeta) {
      elements.executionMonitorFailureSummaryMeta.textContent = "统计异常委托与生效规则";
    }
    return;
  }

  if (errorMessage) {
    elements.executionMonitorSummary.textContent = errorMessage;
    setTone(elements.executionMonitorSummary, "negative");
    if (elements.executionMonitorOrderFlow) {
      elements.executionMonitorOrderFlow.textContent = "异常";
      setTone(elements.executionMonitorOrderFlow, "negative");
    }
    if (elements.executionMonitorRouteStatus) {
      elements.executionMonitorRouteStatus.textContent = "异常";
      setTone(elements.executionMonitorRouteStatus, "negative");
    }
    if (elements.executionMonitorFailureSummary) {
      elements.executionMonitorFailureSummary.textContent = "异常";
      setTone(elements.executionMonitorFailureSummary, "negative");
    }
    if (elements.executionMonitorOrderFlowMeta) {
      elements.executionMonitorOrderFlowMeta.textContent = "执行委托汇总加载失败";
    }
    if (elements.executionMonitorRouteStatusMeta) {
      elements.executionMonitorRouteStatusMeta.textContent = "路由状态摘要加载失败";
    }
    if (elements.executionMonitorFailureSummaryMeta) {
      elements.executionMonitorFailureSummaryMeta.textContent = "失败原因 / 控制规则摘要加载失败";
    }
    return;
  }

  const resolved = metrics || {
    totalChains: 0,
    totalOrders: 0,
    totalFilledOrders: 0,
    totalAbnormalOrders: 0,
    warningChains: 0,
    routeKinds: 0,
    topRouteKey: "",
    topRouteCount: 0,
    activeRuleCount: 0,
  };

  elements.executionMonitorSummary.textContent =
    `当前共 ${resolved.totalChains} 条执行链，摘要保持对象级展示；细明细请在下方列表进入单条详情抽屉。`;
  setTone(elements.executionMonitorSummary, resolved.warningChains > 0 ? "warning" : "muted");

  if (elements.executionMonitorOrderFlow) {
    elements.executionMonitorOrderFlow.textContent = `${resolved.totalOrders} 单 / ${resolved.totalFilledOrders} 成交`;
    setTone(elements.executionMonitorOrderFlow, resolved.totalAbnormalOrders > 0 ? "warning" : "positive");
  }
  if (elements.executionMonitorOrderFlowMeta) {
    elements.executionMonitorOrderFlowMeta.textContent =
      `${resolved.totalAbnormalOrders} 条异常委托 · ${resolved.totalChains} 条执行链`;
  }

  if (elements.executionMonitorRouteStatus) {
    elements.executionMonitorRouteStatus.textContent =
      resolved.topRouteCount > 0
        ? `${formatExecutionRouteLabel(resolved.topRouteKey)} ${resolved.topRouteCount} 条`
        : "暂无执行路由";
    setTone(elements.executionMonitorRouteStatus, resolved.topRouteCount > 0 ? "accent" : "muted");
  }
  if (elements.executionMonitorRouteStatusMeta) {
    elements.executionMonitorRouteStatusMeta.textContent =
      resolved.routeKinds > 0
        ? `共 ${resolved.routeKinds} 类路由状态`
        : "尚未返回可统计的路由记录";
  }

  if (elements.executionMonitorFailureSummary) {
    elements.executionMonitorFailureSummary.textContent = `${resolved.warningChains} 条需关注`;
    setTone(elements.executionMonitorFailureSummary, resolved.warningChains > 0 ? "negative" : "positive");
  }
  if (elements.executionMonitorFailureSummaryMeta) {
    elements.executionMonitorFailureSummaryMeta.textContent =
      `异常委托 ${resolved.totalAbnormalOrders} 条 · 生效控制规则 ${resolved.activeRuleCount} 条`;
  }
}

function renderExecutionMonitorRecordsTable(records, { errorMessage = "", loadingMessage = "" } = {}) {
  if (!elements.executionMonitorRecordsBody) {
    return;
  }
  if (errorMessage) {
    elements.executionMonitorRecordsBody.innerHTML =
      `<tr><td colspan="6" class="empty-row">${escapeHtml(errorMessage)}</td></tr>`;
    return;
  }
  if (loadingMessage) {
    elements.executionMonitorRecordsBody.innerHTML =
      `<tr><td colspan="6" class="empty-row">${escapeHtml(loadingMessage)}</td></tr>`;
    return;
  }

  const recordList = Array.isArray(records) ? records : [];
  if (!recordList.length) {
    elements.executionMonitorRecordsBody.innerHTML =
      '<tr><td colspan="6" class="empty-row">当前暂无执行记录。</td></tr>';
    return;
  }

  elements.executionMonitorRecordsBody.innerHTML = recordList
    .map((record) => {
      const updatedAt = formatDateTime(record.updatedAtRaw, {
        includeYear: false,
        withSeconds: true,
      });
      const routeLabel = formatExecutionRouteLabel(record.routeTarget);
      const statusRaw = record.latestOrderStatus || record.intentStatus || "pending";
      const statusLabel = formatExecutionStatusLabel(statusRaw, statusRaw || "处理中");
      const failureSummary = record.failureReason
        || (record.abnormalOrderCount > 0
          ? `异常委托 ${record.abnormalOrderCount} 条`
          : record.requiredManualReview
            ? "待人工审核"
            : "-"
        );
      const isActive = state.selectedExecutionMonitorRecordKey === record.key;
      const rowClass = isActive
        ? "execution-monitor-record-row is-active"
        : "execution-monitor-record-row";
      const scopeLabel = record.scopeLabel || "-";
      const objectLabel = `${record.symbol || "-"} · 运行 #${record.orchestrationRunId}`;
      const subLabel =
        `Intent #${record.intentId || "-"} · ${scopeLabel} · 订单 ${record.orderTotal} 单`;

      return `
        <tr class="${rowClass}" data-execution-monitor-open="${escapeHtml(record.key)}">
          <td>${escapeHtml(updatedAt)}</td>
          <td>
            <strong>${escapeHtml(objectLabel)}</strong>
            <small>${escapeHtml(subLabel)}</small>
          </td>
          <td>${escapeHtml(routeLabel)}</td>
          <td><span class="table-badge" data-tone="${escapeHtml(getLifecycleTone(statusRaw))}">${escapeHtml(statusLabel)}</span></td>
          <td>${escapeHtml(failureSummary)}</td>
          <td>
            <button type="button" class="secondary-button" data-execution-monitor-open="${escapeHtml(record.key)}">
              查看详情
            </button>
          </td>
        </tr>
      `;
    })
    .join("");
}

function renderExecutionMonitorDrawerList(element, htmlItems, emptyMessage) {
  if (!element) {
    return;
  }
  const items = Array.isArray(htmlItems) ? htmlItems : [];
  if (!items.length) {
    element.innerHTML =
      `<li><div><strong>暂无记录</strong><small>-</small></div><p>${escapeHtml(emptyMessage)}</p></li>`;
    return;
  }
  element.innerHTML = items.join("");
}

function renderExecutionMonitorDrawerLoading(record) {
  if (elements.executionMonitorDrawerTitle) {
    elements.executionMonitorDrawerTitle.textContent = record
      ? `执行链 #${record.orchestrationRunId}`
      : "单条执行链详情";
  }
  if (elements.executionMonitorDrawerStatus) {
    elements.executionMonitorDrawerStatus.textContent = "加载中";
    setTone(elements.executionMonitorDrawerStatus, "muted");
  }
  if (elements.executionMonitorDrawerEventId) {
    elements.executionMonitorDrawerEventId.textContent = "事件：-";
  }
  if (elements.executionMonitorDrawerSymbol) {
    elements.executionMonitorDrawerSymbol.textContent = record?.symbol || "-";
  }
  if (elements.executionMonitorDrawerRunId) {
    elements.executionMonitorDrawerRunId.textContent = record ? `#${record.orchestrationRunId}` : "-";
  }
  if (elements.executionMonitorDrawerIntentId) {
    elements.executionMonitorDrawerIntentId.textContent = record?.intentId ? `#${record.intentId}` : "-";
  }
  if (elements.executionMonitorDrawerRoute) {
    elements.executionMonitorDrawerRoute.textContent = formatExecutionRouteLabel(record?.routeTarget);
  }
  if (elements.executionMonitorDrawerUpdatedAt) {
    elements.executionMonitorDrawerUpdatedAt.textContent = "-";
  }
  if (elements.executionMonitorDrawerDecision) {
    elements.executionMonitorDrawerDecision.textContent = "正在拉取执行链摘要…";
  }
  if (elements.executionMonitorDrawerSimulatorOrder) {
    elements.executionMonitorDrawerSimulatorOrder.textContent = "正在拉取模拟盘订单快照…";
  }
  renderExecutionMonitorDrawerList(
    elements.executionMonitorDrawerOrders,
    [],
    "正在加载订单步骤…",
  );
  renderExecutionMonitorDrawerList(
    elements.executionMonitorDrawerFills,
    [],
    "正在加载成交记录…",
  );
  renderExecutionMonitorDrawerList(
    elements.executionMonitorDrawerLogs,
    [],
    "正在加载控制动作日志…",
  );
}

function renderExecutionMonitorDrawerError(record, message) {
  const errorText = message || "执行详情加载失败";
  if (elements.executionMonitorDrawerTitle) {
    elements.executionMonitorDrawerTitle.textContent = record
      ? `执行链 #${record.orchestrationRunId}`
      : "单条执行链详情";
  }
  if (elements.executionMonitorDrawerStatus) {
    elements.executionMonitorDrawerStatus.textContent = "加载失败";
    setTone(elements.executionMonitorDrawerStatus, "negative");
  }
  if (elements.executionMonitorDrawerDecision) {
    elements.executionMonitorDrawerDecision.textContent = errorText;
  }
  if (elements.executionMonitorDrawerSimulatorOrder) {
    elements.executionMonitorDrawerSimulatorOrder.textContent = "模拟盘快照暂不可用。";
  }
  renderExecutionMonitorDrawerList(
    elements.executionMonitorDrawerOrders,
    [],
    "订单详情加载失败，请重试。",
  );
  renderExecutionMonitorDrawerList(
    elements.executionMonitorDrawerFills,
    [],
    "成交详情加载失败，请重试。",
  );
  renderExecutionMonitorDrawerList(
    elements.executionMonitorDrawerLogs,
    [],
    "控制动作日志加载失败，请重试。",
  );
}

function renderExecutionMonitorDrawerBundle(bundle, simulatorOrder, record) {
  const orchestrationRun = bundle?.orchestration_run || null;
  const finalDecision = bundle?.final_decision || null;
  const intent = bundle?.intent || null;
  const orders = Array.isArray(bundle?.orders) ? bundle.orders : [];
  const fills = Array.isArray(bundle?.fills) ? bundle.fills : [];
  const logs = Array.isArray(bundle?.logs) ? bundle.logs : [];

  const latestOrder = orders.length ? orders[orders.length - 1] : null;
  const statusRaw =
    intent?.intent_status
    || latestOrder?.order_status
    || finalDecision?.decision_status
    || orchestrationRun?.run_status
    || "pending";
  const statusLabel = formatExecutionStatusLabel(statusRaw, statusRaw || "处理中");
  const routeLabel = formatExecutionRouteLabel(
    intent?.route_target || finalDecision?.route_candidate || record?.routeTarget,
  );

  if (elements.executionMonitorDrawerTitle) {
    elements.executionMonitorDrawerTitle.textContent =
      orchestrationRun?.id != null
        ? `执行链 #${orchestrationRun.id}`
        : record
          ? `执行链 #${record.orchestrationRunId}`
          : "单条执行链详情";
  }
  if (elements.executionMonitorDrawerStatus) {
    elements.executionMonitorDrawerStatus.textContent = statusLabel;
    setTone(elements.executionMonitorDrawerStatus, getLifecycleTone(statusRaw));
  }
  if (elements.executionMonitorDrawerEventId) {
    elements.executionMonitorDrawerEventId.textContent =
      orchestrationRun?.event_id != null ? `事件：#${orchestrationRun.event_id}` : "事件：-";
  }
  if (elements.executionMonitorDrawerSymbol) {
    elements.executionMonitorDrawerSymbol.textContent =
      orchestrationRun?.symbol || intent?.symbol || record?.symbol || "-";
  }
  if (elements.executionMonitorDrawerRunId) {
    elements.executionMonitorDrawerRunId.textContent =
      orchestrationRun?.id != null ? `#${orchestrationRun.id}` : record ? `#${record.orchestrationRunId}` : "-";
  }
  if (elements.executionMonitorDrawerIntentId) {
    elements.executionMonitorDrawerIntentId.textContent = intent?.id != null ? `#${intent.id}` : "-";
  }
  if (elements.executionMonitorDrawerRoute) {
    elements.executionMonitorDrawerRoute.textContent = routeLabel;
  }
  if (elements.executionMonitorDrawerUpdatedAt) {
    elements.executionMonitorDrawerUpdatedAt.textContent = formatDateTime(
      latestOrder?.updated_at
        || intent?.updated_at
        || orchestrationRun?.updated_at
        || orchestrationRun?.started_at,
      {
        includeYear: false,
        withSeconds: true,
      },
    );
  }

  if (elements.executionMonitorDrawerDecision) {
    const decisionStatus = finalDecision
      ? `${formatExecutionStatusLabel(finalDecision.decision_status, finalDecision.decision_status || "-")} · ${finalDecision.decision_action || "-"}`
      : "未返回 final decision";
    const reviewGate = finalDecision?.required_manual_review
      ? finalDecision?.review_before_submit
        ? "必审（提交前）"
        : "必审（可延后）"
      : "未开启人工审核门";
    const reason = finalDecision?.reason || finalDecision?.summary || "无补充说明";
    elements.executionMonitorDrawerDecision.textContent =
      `Final Decision：${decisionStatus} · ${reviewGate} · ${reason}`;
  }

  if (elements.executionMonitorDrawerSimulatorOrder) {
    if (simulatorOrder) {
      const simulatorStatus = formatExecutionStatusLabel(
        simulatorOrder.order_status,
        simulatorOrder.order_status || "处理中",
      );
      const qty = simulatorOrder.requested_quantity == null ? 0 : Number(simulatorOrder.requested_quantity);
      const providerOrderId = simulatorOrder.provider_order_id || "无外部单号";
      elements.executionMonitorDrawerSimulatorOrder.textContent =
        `模拟盘：${simulatorStatus} · ${formatOrderSideLabel(simulatorOrder.order_side)} ${qty} 股 · ${providerOrderId}`;
    } else {
      elements.executionMonitorDrawerSimulatorOrder.textContent =
        "模拟盘：当前未返回对应订单快照（非 simulator 路由或尚未提交）。";
    }
  }

  const orderItems = orders.map((item) => {
    const statusText = formatExecutionStatusLabel(item.order_status, item.order_status || "-");
    const qtyText = `委托 ${item.requested_quantity ?? 0} 股 · 成交 ${item.filled_quantity ?? 0} 股`;
    const note = item.note || `step_kind=${item.step_kind || "-"}`;
    return `
      <li>
        <div><strong>步骤 ${escapeHtml(item.step_index ?? "-")} · ${escapeHtml(formatOrderSideLabel(item.order_side))} ${escapeHtml(item.symbol || "-")}</strong><small>${escapeHtml(formatDateTime(item.updated_at || item.created_at, { includeYear: false, withSeconds: true }))}</small></div>
        <p><span class="table-badge" data-tone="${escapeHtml(getLifecycleTone(item.order_status))}">${escapeHtml(statusText)}</span> · ${escapeHtml(qtyText)} · ${escapeHtml(note)}</p>
      </li>
    `;
  });
  renderExecutionMonitorDrawerList(
    elements.executionMonitorDrawerOrders,
    orderItems,
    "当前执行链暂无订单步骤。",
  );

  const fillItems = fills.map((item) => {
    const sideLabel = formatOrderSideLabel(item.fill_side);
    const detail = `成交 ${item.fill_quantity ?? 0} 股 · ${formatCurrency(item.fill_price)}`;
    return `
      <li>
        <div><strong>${escapeHtml(sideLabel)} ${escapeHtml(item.symbol || "-")}</strong><small>${escapeHtml(formatDateTime(item.fill_ts, { includeYear: false, withSeconds: true }))}</small></div>
        <p>${escapeHtml(detail)}</p>
      </li>
    `;
  });
  renderExecutionMonitorDrawerList(
    elements.executionMonitorDrawerFills,
    fillItems,
    "当前执行链暂无成交记录。",
  );

  const logItems = logs.map((item) => {
    const actionStatus = formatExecutionStatusLabel(item.action_status, item.action_status || "-");
    const reason = item.reason || "无补充原因";
    return `
      <li>
        <div><strong>${escapeHtml(item.action || "-")}</strong><small>${escapeHtml(formatDateTime(item.created_at, { includeYear: false, withSeconds: true }))}</small></div>
        <p><span class="table-badge" data-tone="${escapeHtml(getLifecycleTone(item.action_status))}">${escapeHtml(actionStatus)}</span> · ${escapeHtml(reason)}</p>
      </li>
    `;
  });
  renderExecutionMonitorDrawerList(
    elements.executionMonitorDrawerLogs,
    logItems,
    "当前执行链暂无控制动作日志。",
  );
}

async function openExecutionMonitorRecordDrawer(recordKey) {
  const record = getExecutionMonitorRecordByKey(recordKey);
  if (!record) {
    return;
  }
  state.selectedExecutionMonitorRecordKey = record.key;
  renderExecutionMonitorRecordsTable(state.executionMonitorRecords);
  openDrawer("executionMonitor", {
    source: "execution-monitor-page",
    recordKey: record.key,
  });
  renderExecutionMonitorDrawerLoading(record);

  const requestToken = ++state.executionMonitorDetailRequestToken;
  try {
    const bundleResult = await Promise.allSettled([
      requestJson(`/api/execution/runs/${record.orchestrationRunId}/bundle`),
    ]);
    if (requestToken !== state.executionMonitorDetailRequestToken) {
      return;
    }

    if (bundleResult[0]?.status !== "fulfilled") {
      throw bundleResult[0]?.reason instanceof Error
        ? bundleResult[0].reason
        : new Error("执行详情加载失败");
    }

    const bundlePayload = bundleResult[0].value;
    const rawEventId = bundlePayload?.orchestration_run?.event_id;
    let simulatorOrder = null;
    if (rawEventId != null) {
      const eventId = Number(rawEventId);
      if (Number.isFinite(eventId)) {
        const simulatorResult = await Promise.allSettled([
          requestJson(`/api/simulator/events/${eventId}`),
        ]);
        if (requestToken !== state.executionMonitorDetailRequestToken) {
          return;
        }
        simulatorOrder =
          simulatorResult[0]?.status === "fulfilled"
            ? simulatorResult[0].value?.order || null
            : null;
      }
    }

    renderExecutionMonitorDrawerBundle(bundlePayload, simulatorOrder, record);
  } catch (error) {
    if (requestToken !== state.executionMonitorDetailRequestToken) {
      return;
    }
    renderExecutionMonitorDrawerError(record, error?.message || "执行详情加载失败");
  }
}

function renderSimulatorHistoryTables() {
  updateSettingsPageConnectionLogSelection();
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

function clearDetailLoadingState() {
  setPanelLoading(elements.orchestrationContextCard, false);
  setPanelLoading(elements.orchestrationDetailContent, false);
}

function syncRouteStateForPage(pageName) {
  if (MAIN_PAGES.includes(pageName)) {
    state.route.mainPage = pageName;
    state.route.lastMainPage = pageName;
    state.route.secondaryPage = null;
  } else if (SECONDARY_PAGES.includes(pageName)) {
    state.route.secondaryPage = pageName;
  }
  state.currentPage = pageName;
}

function getCurrentMainPage() {
  if (MAIN_PAGES.includes(state.route.mainPage)) {
    return state.route.mainPage;
  }
  return "overview";
}

function openDrawer(drawerName, context = null) {
  closeDrawers();
  if (drawerName === "manualReview") {
    elements.manualReviewDrawer?.classList.remove("hidden");
  }
  if (drawerName === "executionMonitor") {
    elements.executionMonitorDrawer?.classList.remove("hidden");
  }
  if (drawerName === "settingsLog") {
    elements.settingsLogDrawer?.classList.remove("hidden");
  }
  state.drawer.active = drawerName;
  state.drawer.context = context;
}

function closeDrawers() {
  elements.manualReviewDrawer?.classList.add("hidden");
  elements.executionMonitorDrawer?.classList.add("hidden");
  elements.settingsLogDrawer?.classList.add("hidden");
  state.executionMonitorDetailRequestToken += 1;
  state.drawer.active = null;
  state.drawer.context = null;
}

function ensureRouteVisibility() {
  if (!elements.pageViews.some((view) => !view.classList.contains("hidden"))) {
    showPage(getCurrentMainPage());
  }
}

async function loadOverviewPage() {
  await Promise.all([
    loadHealth(),
    loadSummary(),
    loadOverviewRecentRunsSummary(),
    loadOverviewRecentEventsAndRiskSummary(),
    loadOverviewManualReviewSummary(),
  ]);
  await refreshSimulatorModule({ preserveInputs: true, surfaceStatus: false });
}

async function loadOrchestrationPage() {
  renderOrchestrationDetailSkeleton();
  try {
    await loadEvents();
  } catch (error) {
    degradeContextChain(error?.message);
  }
  await refreshSimulatorModule({ preserveInputs: true, surfaceStatus: false });
}

async function loadHistoricalEvalPageSafe() {
  try {
    await loadHistoricalEvalPage();
  } catch (error) {
    renderHistoricalEvalSummary(null, {
      errorMessage: error?.message || "历史回溯分析页面加载失败。",
    });
    renderHistoricalEvalEventsTable([], {
      errorMessage: error?.message || "历史回溯分析页面加载失败。",
    });
    clearHistoricalEvalDetail();
  }
}

async function loadSettingsPage() {
  await refreshSimulatorModule({ preserveInputs: true, surfaceStatus: false });
  updateSettingsPageConnectionLogSelection();
  loadEventSourcesList();
  loadSystemConfig();
}

async function loadSystemConfig() {
  try {
    const cfg = await requestJson("/api/system/config");
    const srcEl = document.getElementById("settings-market-data-source");
    const cacheEl = document.getElementById("settings-akshare-cache");
    if (srcEl) srcEl.textContent = cfg.market_data_source === "akshare" ? "AkShare（实时查询）" : "本地 SQLite";
    if (cacheEl) cacheEl.textContent = cfg.akshare_cache_to_local ? "已启用" : "未启用";
  } catch (_) {
    /* ignore */
  }
}

async function loadEventSourcesList() {
  const container = document.getElementById("event-sources-list");
  if (!container) return;
  try {
    const res = await requestJson("/api/event-sources");
    const items = res.items || [];
    if (!items.length) {
      container.innerHTML = '<div class="empty-state">暂无已注册的事件源</div>';
      return;
    }
    container.innerHTML = items.map(function(s) {
      const rtBadge = s.supports_realtime
        ? '<span class="status-badge" data-tone="positive">实时</span>'
        : '<span class="status-badge">离线</span>';
      return '<div class="event-source-row" style="display:flex;align-items:center;justify-content:space-between;padding:8px 0;border-bottom:1px solid var(--md-outline-variant,#e0e0e0)">'
        + '<div><strong>' + escapeHtml(s.source_name) + '</strong>'
        + ' <small style="color:var(--md-on-surface-variant,#666)">' + escapeHtml(s.source_type) + '</small></div>'
        + '<div style="display:flex;gap:8px;align-items:center">' + rtBadge
        + ' <button type="button" class="secondary-button" style="font-size:12px;padding:4px 10px" onclick="testEventSource(\'' + escapeHtml(s.source_type) + '\',this)">测试连接</button>'
        + '</div></div>';
    }).join("");
  } catch (err) {
    container.innerHTML = '<div class="empty-state" style="color:var(--md-error)">加载失败</div>';
  }
}

async function testEventSource(sourceType, btn) {
  if (btn) btn.textContent = "测试中…";
  try {
    const res = await requestJson("/api/event-sources/" + encodeURIComponent(sourceType) + "/test", { method: "POST" });
    if (window._toast) {
      if (res.test_result === "ok") {
        window._toast.success(res.source_type + " 连接成功，获取 " + res.rows_fetched + " 行数据");
      } else {
        window._toast.error(res.source_type + " 连接失败：" + (res.error || "未知错误"));
      }
    }
  } catch (err) {
    if (window._toast) window._toast.error("测试失败：" + err.message);
  }
  if (btn) btn.textContent = "测试连接";
}

async function loadManualReviewPage() {
  if (!elements.manualReviewQueueBody) {
    return;
  }
  try {
    const tasks = await loadManualReviewTasks();
    renderManualReviewQueue(tasks);
  } catch (error) {
    renderManualReviewQueue([], {
      errorMessage: `人工审核任务加载失败：${error?.message || "接口异常"}`,
    });
  }
}

async function loadExecutionMonitorPage() {
  if (!elements.executionMonitorPageCard) {
    return;
  }
  elements.executionMonitorPageCard.dataset.loadState = "loading";
  renderExecutionMonitorSummary(null, { loading: true });
  renderExecutionMonitorRecordsTable([], {
    loadingMessage: "正在加载执行记录…",
  });

  const requestToken = ++state.executionMonitorRequestToken;
  try {
    const [intentsPayload, ordersPayload, rulesPayload] = await Promise.all([
      requestJson("/api/execution/intents?limit=200&offset=0"),
      requestJson("/api/execution/orders?limit=500&offset=0"),
      requestJson("/api/execution/control-rules"),
    ]);
    if (requestToken !== state.executionMonitorRequestToken) {
      return;
    }

    const intents = Array.isArray(intentsPayload?.items) ? intentsPayload.items : [];
    const orders = Array.isArray(ordersPayload?.items) ? ordersPayload.items : [];
    const rules = Array.isArray(rulesPayload?.items) ? rulesPayload.items : [];
    const records = buildExecutionMonitorRecords(intents, orders);
    state.executionMonitorRecords = records;

    if (!records.length) {
      state.selectedExecutionMonitorRecordKey = null;
    } else if (!getExecutionMonitorRecordByKey(state.selectedExecutionMonitorRecordKey)) {
      state.selectedExecutionMonitorRecordKey = null;
    }

    const metrics = summarizeExecutionMonitorMetrics(records, rules);
    renderExecutionMonitorSummary(metrics);
    renderExecutionMonitorRecordsTable(records);
    elements.executionMonitorPageCard.dataset.loadState = "ready";
  } catch (error) {
    if (requestToken !== state.executionMonitorRequestToken) {
      return;
    }
    state.executionMonitorRecords = [];
    state.selectedExecutionMonitorRecordKey = null;
    renderExecutionMonitorSummary(null, {
      errorMessage: `执行监控摘要加载失败：${error?.message || "接口异常"}`,
    });
    renderExecutionMonitorRecordsTable([], {
      errorMessage: `执行记录加载失败：${error?.message || "接口异常"}`,
    });
    elements.executionMonitorPageCard.dataset.loadState = "error";
  }
}

async function loadPageData(pageName) {
  switch (pageName) {
    case "overview":
      await loadOverviewPage();
      return;
    case "orchestration":
      await loadOrchestrationPage();
      return;
    case "historical-eval":
      await populateHistoricalEvalStrategySelect();
      await loadHistoricalEvalPageSafe();
      return;
    case "settings":
      await loadSettingsPage();
      return;
    case "manual-review":
      await loadManualReviewPage();
      return;
    case "execution-monitor":
      await loadExecutionMonitorPage();
      return;
    case "strategies":
      await loadStrategiesPage();
      return;
    case "simulator-console":
      if (window._simulatorConsoleModule) await window._simulatorConsoleModule.load();
      return;
    default:
      return;
  }
}

async function activatePage(pageName) {
  const pageLoadToken = ++state.pageLoadToken;
  showPage(pageName);
  try {
    await loadPageData(pageName);
    if (pageLoadToken !== state.pageLoadToken) {
      return;
    }
    state.lastRefreshAt = new Date();
    renderSystemStatus();
  } catch (error) {
    if (pageLoadToken !== state.pageLoadToken) {
      return;
    }
    setActionStatus(error?.message || "页面数据加载失败。", true);
  }
}

function showPage(pageName) {
  const availablePages = elements.pageViews
    .map((view) => view.dataset.pageName)
    .filter((name) => typeof name === "string" && name.length > 0);
  const resolvedPage = availablePages.includes(pageName) ? pageName : "overview";
  syncRouteStateForPage(resolvedPage);
  closeDrawers();

  for (const view of elements.pageViews) {
    const active = view.dataset.pageName === resolvedPage;
    view.classList.toggle("hidden", !active);
    view.classList.toggle("page-view--active", active);
  }

  const activeMainPage = MAIN_PAGES.includes(resolvedPage)
    ? resolvedPage
    : null;
  for (const button of elements.pageTabs) {
    if (!button.classList.contains("sidebar-item")) {
      continue;
    }
    button.classList.toggle("is-active", button.dataset.pageTarget === activeMainPage);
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

  const overviewHealthSummary = document.getElementById("overview-health-summary");
  const overviewHealthMeta = document.getElementById("overview-health-meta");
  const overviewLastUpdated = document.getElementById("overview-last-updated");
  if (overviewHealthSummary) {
    overviewHealthSummary.textContent = healthy ? "系统状态正常" : "系统状态异常";
    setTone(overviewHealthSummary, healthy ? "positive" : "negative");
  }
  if (overviewHealthMeta) {
    overviewHealthMeta.textContent = healthy
      ? "核心链路可用，支持继续巡检"
      : "请优先排查异常后再执行关键操作";
  }
  if (overviewLastUpdated) {
    overviewLastUpdated.textContent = refreshText;
  }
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
}

function buildOverviewSummaryItem({ title, meta, detail, tone }) {
  const metaHtml = meta
    ? `<span class="overview-summary-meta"${tone ? ` data-tone="${escapeHtml(tone)}"` : ""}>${escapeHtml(meta)}</span>`
    : "";
  const detailHtml = detail ? `<p class="detail-copy compact">${escapeHtml(detail)}</p>` : "";
  return `<li class="overview-summary-item"><div class="overview-summary-heading"><strong>${escapeHtml(title || "-")}</strong>${metaHtml}</div>${detailHtml}</li>`;
}

function renderOverviewSummaryList(element, items, { emptyText = "暂无数据。", isError = false } = {}) {
  if (!element) {
    return;
  }
  if (!Array.isArray(items) || !items.length) {
    const toneAttr = isError ? ' data-tone="negative"' : "";
    element.innerHTML = `<li class="overview-summary-empty"${toneAttr}>${escapeHtml(emptyText)}</li>`;
    return;
  }
  element.innerHTML = items.map(buildOverviewSummaryItem).join("");
}

function getLatestItemByFields(items, fields) {
  if (!Array.isArray(items) || !items.length) {
    return null;
  }
  return items.reduce((latest, current) => {
    if (!latest) {
      return current;
    }
    const latestRaw = fields.map((field) => latest?.[field]).find(Boolean);
    const currentRaw = fields.map((field) => current?.[field]).find(Boolean);
    const latestTs = parseDate(latestRaw)?.getTime() ?? -Infinity;
    const currentTs = parseDate(currentRaw)?.getTime() ?? -Infinity;
    return currentTs > latestTs ? current : latest;
  }, null);
}

function isManualReviewPendingStatus(status) {
  return !hasAnyKeyword(status, [
    "approved",
    "reject",
    "cancel",
    "closed",
    "done",
    "complete",
    "resolved",
    "已完成",
    "已拒绝",
    "已取消",
  ]);
}

function getReviewPriorityMeta(tasks) {
  if (!Array.isArray(tasks) || !tasks.length) {
    return { label: "正常", tone: "positive", statusText: "当前无待审核任务，可继续主流程。" };
  }

  const now = Date.now();
  const hasOverdue = tasks.some((task) => {
    const deadline = parseDate(task?.deadline_at);
    return Boolean(deadline && deadline.getTime() < now);
  });
  const hasHighSignal = tasks.some((task) =>
    hasAnyKeyword(`${task?.task_status || ""} ${task?.summary || ""} ${task?.reason || ""}`, [
      "high",
      "critical",
      "urgent",
      "高",
      "紧急",
    ]),
  );

  if (hasOverdue || hasHighSignal) {
    return {
      label: "高",
      tone: "negative",
      statusText: `当前有 ${tasks.length} 条待审核任务，存在高优先级项，建议优先处理。`,
    };
  }
  return {
    label: "中",
    tone: "warning",
    statusText: `当前有 ${tasks.length} 条待审核任务，请进入人工审核列表页处理。`,
  };
}

function getManualReviewPriorityLabel(task) {
  if (!task) {
    return { label: "正常", tone: "positive" };
  }
  const statusText = `${task.task_status || ""} ${task.summary || ""} ${task.reason || ""}`;
  const deadline = parseDate(task.deadline_at);
  const now = Date.now();
  if (deadline && deadline.getTime() < now) {
    return { label: "逾期", tone: "negative" };
  }
  if (hasAnyKeyword(statusText, ["critical", "urgent", "high", "紧急", "高"])) {
    return { label: "高", tone: "negative" };
  }
  if (hasAnyKeyword(statusText, ["pending", "await", "待", "review", "审核"])) {
    return { label: "中", tone: "warning" };
  }
  return { label: "正常", tone: "positive" };
}

function renderOrchestrationKvList(element, items) {
  if (!element) {
    return;
  }
  const safeItems = Array.isArray(items) ? items : [];
  if (!safeItems.length) {
    element.innerHTML = '<div class="orchestration-kv-item"><span>状态</span><strong data-tone="muted">暂无可用数据</strong></div>';
    return;
  }
  element.innerHTML = safeItems
    .map((item) => {
      const toneAttr = item?.tone ? ` data-tone="${escapeHtml(item.tone)}"` : "";
      const label = escapeHtml(item?.label || "-");
      const value = escapeHtml(item?.value ?? "-");
      return `<div class="orchestration-kv-item"><span>${label}</span><strong${toneAttr}>${value}</strong></div>`;
    })
    .join("");
}

function formatDateInputValue(date) {
  const resolved = date instanceof Date ? date : parseDate(date);
  if (!resolved) {
    return "";
  }
  const year = resolved.getFullYear();
  const month = pad2(resolved.getMonth() + 1);
  const day = pad2(resolved.getDate());
  return `${year}-${month}-${day}`;
}

function getHistoricalEvalDefaultRange() {
  const endDate = new Date();
  endDate.setHours(0, 0, 0, 0);
  const startDate = new Date(endDate);
  startDate.setDate(startDate.getDate() - (DEFAULT_HISTORICAL_EVAL_LOOKBACK_DAYS - 1));
  return {
    startDate,
    endDate,
  };
}

function ensureHistoricalEvalDefaultFilters() {
  if (!elements.historicalEvalFilterForm) {
    return;
  }
  const { startDate, endDate } = getHistoricalEvalDefaultRange();
  if (elements.historicalEvalStartDate && !elements.historicalEvalStartDate.value) {
    elements.historicalEvalStartDate.value = formatDateInputValue(startDate);
  }
  if (elements.historicalEvalEndDate && !elements.historicalEvalEndDate.value) {
    elements.historicalEvalEndDate.value = formatDateInputValue(endDate);
  }
}

function buildHistoricalEvalQuery({ includeLimit = true } = {}) {
  const params = new URLSearchParams();
  const formData = new FormData(elements.historicalEvalFilterForm);
  for (const [key, rawValue] of formData.entries()) {
    const value = String(rawValue).trim();
    if (value) {
      params.set(key, value);
    }
  }
  if (includeLimit) {
    params.set("limit", "50");
  }
  return params.toString();
}

function validateHistoricalEvalRange() {
  const startValue = elements.historicalEvalStartDate?.value || "";
  const endValue = elements.historicalEvalEndDate?.value || "";
  if (!startValue || !endValue) {
    throw new Error("历史回溯分析必须填写开始日期和结束日期。");
  }
  const startDate = parseDate(startValue);
  const endDate = parseDate(endValue);
  if (!startDate || !endDate) {
    throw new Error("历史回溯分析日期格式无效，请重新选择。");
  }
  if (startDate.getTime() > endDate.getTime()) {
    throw new Error("开始日期不能晚于结束日期。");
  }
  const spanDays = Math.floor((endDate.getTime() - startDate.getTime()) / 86400000) + 1;
  if (spanDays > MAX_HISTORICAL_EVAL_SPAN_DAYS) {
    throw new Error(`历史回溯分析时间跨度不能超过 ${MAX_HISTORICAL_EVAL_SPAN_DAYS} 个自然日。`);
  }
}

function renderHistoricalEvalSummary(summary, { loading = false, errorMessage = "" } = {}) {
  if (!elements.historicalEvalSummaryCard) {
    return;
  }
  if (loading) {
    if (elements.historicalEvalSummaryMeta) {
      elements.historicalEvalSummaryMeta.textContent = "正在加载历史回溯摘要…";
      setTone(elements.historicalEvalSummaryMeta, "muted");
    }
    return;
  }
  if (errorMessage) {
    if (elements.historicalEvalSummaryMeta) {
      elements.historicalEvalSummaryMeta.textContent = errorMessage;
      setTone(elements.historicalEvalSummaryMeta, "negative");
    }
    if (elements.historicalEvalSummaryScope) {
      elements.historicalEvalSummaryScope.textContent = "摘要范围暂不可用。";
    }
    if (elements.historicalEvalTotalEvents) {
      elements.historicalEvalTotalEvents.textContent = "-";
    }
    if (elements.historicalEvalCoveredSymbols) {
      elements.historicalEvalCoveredSymbols.textContent = "-";
    }
    if (elements.historicalEvalPaperTradeCount) {
      elements.historicalEvalPaperTradeCount.textContent = "-";
    }
    if (elements.historicalEvalWinRate) {
      elements.historicalEvalWinRate.textContent = "-";
    }
    if (elements.historicalEvalWinningTradeMeta) {
      elements.historicalEvalWinningTradeMeta.textContent = "盈利样本 -";
    }
    if (elements.historicalEvalTotalNetPnl) {
      elements.historicalEvalTotalNetPnl.textContent = "-";
      setTone(elements.historicalEvalTotalNetPnl, "muted");
    }
    if (elements.historicalEvalAvgReturnMeta) {
      elements.historicalEvalAvgReturnMeta.textContent = "平均净收益率 -";
    }
    if (elements.historicalEvalMaxDrawdown) {
      elements.historicalEvalMaxDrawdown.textContent = "-";
      setTone(elements.historicalEvalMaxDrawdown, "muted");
    }
    return;
  }

  const resolved = summary || {};
  if (elements.historicalEvalSummaryMeta) {
    const totalEvents = Number(resolved.total_events || 0);
    const coveredSymbols = Number(resolved.covered_symbols || 0);
    elements.historicalEvalSummaryMeta.textContent =
      `当前范围命中 ${totalEvents} 个历史样本，覆盖 ${coveredSymbols} 个标的。`;
    setTone(elements.historicalEvalSummaryMeta, totalEvents > 0 ? "muted" : "warning");
  }
  if (elements.historicalEvalSummaryScope) {
    const startDate = resolved.query_start_date || elements.historicalEvalStartDate?.value || "-";
    const endDate = resolved.query_end_date || elements.historicalEvalEndDate?.value || "-";
    const summaryScope = resolved.summary_scope || "最近 90 天";
    elements.historicalEvalSummaryScope.textContent = `范围 ${startDate} 至 ${endDate} ｜ ${summaryScope}`;
  }
  if (elements.historicalEvalTotalEvents) {
    elements.historicalEvalTotalEvents.textContent = String(resolved.total_events ?? 0);
  }
  if (elements.historicalEvalCoveredSymbols) {
    elements.historicalEvalCoveredSymbols.textContent = String(resolved.covered_symbols ?? 0);
  }
  if (elements.historicalEvalPaperTradeCount) {
    elements.historicalEvalPaperTradeCount.textContent = String(resolved.paper_trade_count ?? 0);
  }
  if (elements.historicalEvalWinRate) {
    elements.historicalEvalWinRate.textContent = formatPercent(resolved.win_rate);
    setTone(elements.historicalEvalWinRate, getScoreTone(resolved.win_rate));
  }
  if (elements.historicalEvalWinningTradeMeta) {
    elements.historicalEvalWinningTradeMeta.textContent = `盈利样本 ${resolved.winning_trade_count ?? 0} 笔`;
  }
  if (elements.historicalEvalTotalNetPnl) {
    elements.historicalEvalTotalNetPnl.textContent = formatCurrency(resolved.total_net_pnl);
    setTone(elements.historicalEvalTotalNetPnl, getSignedTone(resolved.total_net_pnl));
  }
  if (elements.historicalEvalAvgReturnMeta) {
    elements.historicalEvalAvgReturnMeta.textContent =
      `平均净收益率 ${formatBps(resolved.avg_net_return_bps)}`;
  }
  if (elements.historicalEvalMaxDrawdown) {
    elements.historicalEvalMaxDrawdown.textContent = formatBps(resolved.max_drawdown_bps);
    setTone(elements.historicalEvalMaxDrawdown, getDrawdownTone(resolved.max_drawdown_bps));
  }
}

function renderHistoricalEvalEventsTable(items, { errorMessage = "", loadingMessage = "" } = {}) {
  if (!elements.historicalEvalTableBody) {
    return;
  }
  if (errorMessage) {
    elements.historicalEvalTableBody.innerHTML =
      `<tr><td colspan="5" class="empty-row">${escapeHtml(errorMessage)}</td></tr>`;
    return;
  }
  if (loadingMessage) {
    elements.historicalEvalTableBody.innerHTML =
      `<tr><td colspan="5" class="empty-row">${escapeHtml(loadingMessage)}</td></tr>`;
    return;
  }

  const events = Array.isArray(items) ? items : [];
  if (!events.length) {
    elements.historicalEvalTableBody.innerHTML =
      '<tr><td colspan="5" class="empty-row">当前筛选范围内暂无历史事件。</td></tr>';
    return;
  }

  elements.historicalEvalTableBody.innerHTML = events
    .map((item) => {
      const eventKey = String(item?.event_key || "");
      const isActive = eventKey && eventKey === state.selectedHistoricalEvalEventKey;
      const activeClass = isActive ? "active" : "";
      const selectLabel = escapeHtml(
        `选择历史事件 ${formatEventTypeLabel(item?.event_type)} ${item?.symbol || "-"} ${formatDateTime(item?.start_ts)}`,
      );
      return `
        <tr class="${activeClass}" data-historical-eval-event-key="${escapeHtml(eventKey)}">
          <td>
            <button type="button" class="event-cell-button" data-historical-eval-event-key="${escapeHtml(eventKey)}" aria-label="${selectLabel}" aria-pressed="${isActive}">${escapeHtml(formatEventTypeLabel(item?.event_type))}</button>
          </td>
          <td>
            <button type="button" class="event-cell-button" data-historical-eval-event-key="${escapeHtml(eventKey)}" aria-label="${selectLabel}" aria-pressed="${isActive}">
              <div class="identity-cell">
                <strong>${escapeHtml(item?.symbol || "-")}</strong>
                <small>${escapeHtml(item?.sector || "未分类行业")}</small>
              </div>
            </button>
          </td>
          <td>
            <button type="button" class="event-cell-button" data-historical-eval-event-key="${escapeHtml(eventKey)}" aria-label="${selectLabel}" aria-pressed="${isActive}">${escapeHtml(formatDateTime(item?.start_ts))}</button>
          </td>
          <td>
            <button type="button" class="event-cell-button" data-historical-eval-event-key="${escapeHtml(eventKey)}" aria-label="${selectLabel}" aria-pressed="${isActive}"><span class="table-badge" data-tone="${escapeHtml(getSeverityTone(item?.severity))}">${escapeHtml(formatSeverityLabel(item?.severity))}</span></button>
          </td>
          <td>
            <button type="button" class="event-cell-button" data-historical-eval-event-key="${escapeHtml(eventKey)}" aria-label="${selectLabel}" aria-pressed="${isActive}">${escapeHtml(item?.as_of_date || "-")}</button>
          </td>
        </tr>
      `;
    })
    .join("");
}

function renderHistoricalEvalDetailSkeleton() {
  renderOrchestrationKvList(elements.historicalEvalDetailBasicList, [
    { label: "事件键", value: "-" },
    { label: "策略名称", value: "-" },
    { label: "回放版本", value: "待选择样本", tone: "warning" },
    { label: "数据指纹", value: "-" },
  ]);
  renderOrchestrationKvList(elements.historicalEvalDetailStrategyList, [
    { label: "策略家族", value: "-" },
    { label: "策略模板", value: "-" },
    { label: "策略窗口", value: "-" },
    { label: "策略提示", value: "-" },
  ]);
  renderOrchestrationKvList(elements.historicalEvalDetailPortfolioList, [
    { label: "初始资金", value: "-" },
    { label: "分配资金", value: "-" },
    { label: "剩余现金", value: "-" },
    { label: "结束权益", value: "-" },
  ]);
  renderOrchestrationKvList(elements.historicalEvalDetailPaperTradeList, [
    { label: "入场价格", value: "-" },
    { label: "离场价格", value: "-" },
    { label: "交易数量", value: "-" },
    { label: "持有天数", value: "-" },
  ]);
  if (elements.historicalEvalDetailEventType) {
    elements.historicalEvalDetailEventType.textContent = "-";
  }
  if (elements.historicalEvalDetailSymbol) {
    elements.historicalEvalDetailSymbol.textContent = "-";
  }
  if (elements.historicalEvalDetailSummary) {
    elements.historicalEvalDetailSummary.textContent = "请选择历史事件后查看详情。";
  }
  if (elements.historicalEvalDetailTradeDate) {
    elements.historicalEvalDetailTradeDate.textContent = "-";
  }
  if (elements.historicalEvalDetailAsOfDate) {
    elements.historicalEvalDetailAsOfDate.textContent = "-";
  }
  if (elements.historicalEvalDetailStrategyAction) {
    elements.historicalEvalDetailStrategyAction.textContent = "-";
  }
  if (elements.historicalEvalDetailTradeStatus) {
    elements.historicalEvalDetailTradeStatus.textContent = "-";
    setTone(elements.historicalEvalDetailTradeStatus, "muted");
  }
  if (elements.historicalEvalDetailNetPnl) {
    elements.historicalEvalDetailNetPnl.textContent = "-";
    setTone(elements.historicalEvalDetailNetPnl, "muted");
  }
  if (elements.historicalEvalDetailGrossPnl) {
    elements.historicalEvalDetailGrossPnl.textContent = "毛收益 -";
  }
  if (elements.historicalEvalDetailNetReturnBps) {
    elements.historicalEvalDetailNetReturnBps.textContent = "-";
    setTone(elements.historicalEvalDetailNetReturnBps, "muted");
  }
  if (elements.historicalEvalDetailGrossReturnBps) {
    elements.historicalEvalDetailGrossReturnBps.textContent = "毛收益率 -";
  }
  if (elements.historicalEvalDetailMaxDrawdown) {
    elements.historicalEvalDetailMaxDrawdown.textContent = "-";
    setTone(elements.historicalEvalDetailMaxDrawdown, "muted");
  }
  if (elements.historicalEvalDetailHoldingDays) {
    elements.historicalEvalDetailHoldingDays.textContent = "持有天数 -";
  }
  if (elements.historicalEvalDetailTargetPosition) {
    elements.historicalEvalDetailTargetPosition.textContent = "-";
  }
  if (elements.historicalEvalDetailOperationProfile) {
    elements.historicalEvalDetailOperationProfile.textContent = "操作画像 -";
  }
  if (elements.historicalEvalDetailExpectedEdge) {
    elements.historicalEvalDetailExpectedEdge.textContent = "-";
    setTone(elements.historicalEvalDetailExpectedEdge, "muted");
  }
  if (elements.historicalEvalDetailConfidence) {
    elements.historicalEvalDetailConfidence.textContent = "置信度 -";
  }
  if (elements.historicalEvalDetailDataAnchor) {
    elements.historicalEvalDetailDataAnchor.textContent = "-";
  }
  if (elements.historicalEvalDetailDataQuality) {
    elements.historicalEvalDetailDataQuality.textContent = "数据质量 -";
    setTone(elements.historicalEvalDetailDataQuality, "muted");
  }
  if (elements.historicalEvalDetailRationale) {
    elements.historicalEvalDetailRationale.textContent = "-";
  }
  if (elements.historicalEvalDetailTopFeatures) {
    elements.historicalEvalDetailTopFeatures.innerHTML = "<li><span>暂无解释特征</span><strong>-</strong></li>";
  }
  if (elements.historicalEvalDetailReplayPath) {
    elements.historicalEvalDetailReplayPath.innerHTML =
      "<li><div><strong>暂无回放阶段</strong><small>-</small></div><div><span>-</span><small>-</small></div><p>等待加载历史回放路径。</p></li>";
  }
}

function clearHistoricalEvalDetail() {
  state.selectedHistoricalEvalEventKey = null;
  state.selectedHistoricalEvalDetail = null;
  state.selectedHistoricalEvalDecision = null;
  if (elements.historicalEvalDetailEmpty) {
    elements.historicalEvalDetailEmpty.classList.remove("hidden");
    elements.historicalEvalDetailEmpty.textContent = "请选择历史事件，查看逐条回放、策略决策与组合快照。";
  }
  if (elements.historicalEvalDetailContent) {
    elements.historicalEvalDetailContent.classList.add("hidden");
    setPanelLoading(elements.historicalEvalDetailContent, false);
  }
  renderHistoricalEvalDetailSkeleton();
}

function buildHistoricalEvalReplayPathItems(replayPath) {
  const items = Array.isArray(replayPath) ? replayPath : [];
  if (!items.length) {
    return "<li><div><strong>暂无回放阶段</strong><small>-</small></div><div><span>-</span><small>-</small></div><p>当前样本未返回 replay_path。</p></li>";
  }
  return items
    .map((item) => {
      const phase = escapeHtml(item?.phase || `阶段 #${item?.seq_no ?? "-"}`);
      const timeText = escapeHtml(formatDateTime(item?.ts, { withSeconds: true }));
      const priceSummary = [
        item?.reference_price != null ? `基准 ${formatNumber(item.reference_price)}` : null,
        item?.low_price != null ? `低 ${formatNumber(item.low_price)}` : null,
        item?.high_price != null ? `高 ${formatNumber(item.high_price)}` : null,
      ]
        .filter(Boolean)
        .join(" · ") || "价格锚点 -";
      return `
        <li>
          <div>
            <strong>${phase}</strong>
            <small>${timeText}</small>
          </div>
          <div>
            <span>${escapeHtml(priceSummary)}</span>
            <small>序号 ${escapeHtml(item?.seq_no ?? "-")}</small>
          </div>
          <p>${escapeHtml(item?.note || "未提供阶段附注。")}</p>
        </li>
      `;
    })
    .join("");
}

function populateHistoricalEvalDetail(detail, decision) {
  const eventDetail = detail || {};
  const eventDecision = decision || {};
  const strategyPlan = eventDecision.strategy_plan || {};
  const replayPath = Array.isArray(eventDecision.replay_path) ? eventDecision.replay_path : [];
  const portfolioSnapshot = eventDecision.portfolio_snapshot || {};
  const paperTrade = eventDecision.paper_trade || {};

  if (elements.historicalEvalDetailEmpty) {
    elements.historicalEvalDetailEmpty.classList.add("hidden");
  }
  if (elements.historicalEvalDetailContent) {
    elements.historicalEvalDetailContent.classList.remove("hidden");
  }
  if (elements.historicalEvalDetailEventType) {
    elements.historicalEvalDetailEventType.textContent = formatEventTypeLabel(eventDetail.event_type);
  }
  if (elements.historicalEvalDetailSymbol) {
    elements.historicalEvalDetailSymbol.textContent = eventDetail.symbol || "-";
  }
  if (elements.historicalEvalDetailSummary) {
    elements.historicalEvalDetailSummary.textContent =
      `${eventDetail.strategy_name || strategyPlan.strategy_name || "未命名策略"}｜${eventDetail.sector || "未分类行业"}｜${eventDetail.detector_version || "detector -"}`;
  }
  if (elements.historicalEvalDetailTradeDate) {
    elements.historicalEvalDetailTradeDate.textContent = eventDetail.trade_date || "-";
  }
  if (elements.historicalEvalDetailAsOfDate) {
    elements.historicalEvalDetailAsOfDate.textContent = eventDetail.as_of_date || "-";
  }
  if (elements.historicalEvalDetailStrategyAction) {
    elements.historicalEvalDetailStrategyAction.textContent =
      strategyPlan.action || eventDetail.strategy_action || "-";
  }
  if (elements.historicalEvalDetailTradeStatus) {
    const tradeStatus = formatExecutionStatusLabel(eventDetail.paper_trade_status, eventDetail.paper_trade_status || "未回放");
    elements.historicalEvalDetailTradeStatus.textContent = tradeStatus;
    setTone(elements.historicalEvalDetailTradeStatus, getLifecycleTone(eventDetail.paper_trade_status));
  }

  if (elements.historicalEvalDetailNetPnl) {
    elements.historicalEvalDetailNetPnl.textContent = formatCurrency(eventDetail.net_pnl);
    setTone(elements.historicalEvalDetailNetPnl, getSignedTone(eventDetail.net_pnl));
  }
  if (elements.historicalEvalDetailGrossPnl) {
    elements.historicalEvalDetailGrossPnl.textContent = `毛收益 ${formatCurrency(eventDetail.gross_pnl)}`;
  }
  if (elements.historicalEvalDetailNetReturnBps) {
    elements.historicalEvalDetailNetReturnBps.textContent = formatBps(eventDetail.net_return_bps);
    setTone(elements.historicalEvalDetailNetReturnBps, getSignedTone(eventDetail.net_return_bps));
  }
  if (elements.historicalEvalDetailGrossReturnBps) {
    elements.historicalEvalDetailGrossReturnBps.textContent = `毛收益率 ${formatBps(eventDetail.gross_return_bps)}`;
  }
  if (elements.historicalEvalDetailMaxDrawdown) {
    elements.historicalEvalDetailMaxDrawdown.textContent = formatBps(eventDetail.max_drawdown_bps);
    setTone(elements.historicalEvalDetailMaxDrawdown, getDrawdownTone(eventDetail.max_drawdown_bps));
  }
  if (elements.historicalEvalDetailHoldingDays) {
    elements.historicalEvalDetailHoldingDays.textContent = `持有天数 ${eventDetail.holding_days ?? "-"}`;
  }
  if (elements.historicalEvalDetailTargetPosition) {
    elements.historicalEvalDetailTargetPosition.textContent = formatPositionPct(strategyPlan.target_position_pct);
  }
  if (elements.historicalEvalDetailOperationProfile) {
    elements.historicalEvalDetailOperationProfile.textContent =
      `操作画像 ${strategyPlan.operation_profile || "-"}`;
    setTone(elements.historicalEvalDetailOperationProfile, getLifecycleTone(strategyPlan.operation_profile));
  }
  if (elements.historicalEvalDetailExpectedEdge) {
    elements.historicalEvalDetailExpectedEdge.textContent = formatBps(strategyPlan.expected_edge_bps);
    setTone(elements.historicalEvalDetailExpectedEdge, getSignedTone(strategyPlan.expected_edge_bps));
  }
  if (elements.historicalEvalDetailConfidence) {
    elements.historicalEvalDetailConfidence.textContent = `置信度 ${formatPercent(strategyPlan.confidence)}`;
  }
  if (elements.historicalEvalDetailDataAnchor) {
    const anchor = [eventDetail.replay_version, eventDetail.source_fingerprint]
      .filter(Boolean)
      .join(" ｜ ");
    elements.historicalEvalDetailDataAnchor.textContent = anchor || "-";
  }
  if (elements.historicalEvalDetailDataQuality) {
    elements.historicalEvalDetailDataQuality.textContent =
      `数据质量 ${eventDetail.data_quality_status || "-"}`;
    setTone(elements.historicalEvalDetailDataQuality, getLifecycleTone(eventDetail.data_quality_status));
  }

  renderOrchestrationKvList(elements.historicalEvalDetailBasicList, [
    { label: "事件键", value: eventDetail.event_key || "-" },
    { label: "事件区间", value: `${formatDateTime(eventDetail.start_ts)} → ${formatDateTime(eventDetail.end_ts)}` },
    { label: "策略名称", value: eventDetail.strategy_name || "-" },
    { label: "回放版本", value: eventDetail.replay_version || "-" },
    { label: "识别模式", value: eventDetail.evaluation_mode || "-" },
    { label: "参数哈希", value: eventDetail.parameter_hash || "-" },
    { label: "数据源", value: eventDetail.data_source || "-" },
    { label: "数据指纹", value: eventDetail.source_fingerprint || "-" },
  ]);
  renderOrchestrationKvList(elements.historicalEvalDetailStrategyList, [
    { label: "操作画像", value: strategyPlan.operation_profile || "-" },
    { label: "策略家族", value: strategyPlan.strategy_family || "-" },
    { label: "策略模板", value: strategyPlan.strategy_template || "-" },
    { label: "策略名称", value: strategyPlan.strategy_name || eventDetail.strategy_name || "-" },
    { label: "策略动作", value: strategyPlan.action || eventDetail.strategy_action || "-" },
    { label: "策略提示", value: strategyPlan.policy_hint || "-" },
    { label: "延迟入场", value: strategyPlan.entry_delay_minutes == null ? "-" : `${strategyPlan.entry_delay_minutes} 分钟` },
    { label: "持有窗口", value: strategyPlan.planned_holding_trading_days == null ? (strategyPlan.planned_holding_minutes == null ? "-" : `${strategyPlan.planned_holding_minutes} 分钟`) : `${strategyPlan.planned_holding_trading_days} 个交易日` },
  ]);
  renderOrchestrationKvList(elements.historicalEvalDetailPortfolioList, [
    { label: "初始资金", value: formatCurrency(portfolioSnapshot.initial_cash) },
    { label: "分配资金", value: formatCurrency(portfolioSnapshot.allocated_cash) },
    { label: "剩余现金", value: formatCurrency(portfolioSnapshot.remaining_cash) },
    { label: "持仓市值", value: formatCurrency(portfolioSnapshot.position_market_value) },
    { label: "结束权益", value: formatCurrency(portfolioSnapshot.ending_equity), tone: getSignedTone(portfolioSnapshot.ending_equity) },
    { label: "组合净收益", value: formatCurrency(portfolioSnapshot.net_pnl), tone: getSignedTone(portfolioSnapshot.net_pnl) },
    { label: "组合收益率", value: formatBps(portfolioSnapshot.net_return_bps), tone: getSignedTone(portfolioSnapshot.net_return_bps) },
    { label: "组合回撤", value: formatBps(portfolioSnapshot.max_drawdown_bps), tone: getDrawdownTone(portfolioSnapshot.max_drawdown_bps) },
  ]);
  renderOrchestrationKvList(elements.historicalEvalDetailPaperTradeList, [
    { label: "入场日期", value: eventDetail.entry_date || "-" },
    { label: "离场日期", value: eventDetail.exit_date || "-" },
    { label: "入场价格", value: formatNumber(eventDetail.entry_price) },
    { label: "离场价格", value: formatNumber(eventDetail.exit_price) },
    { label: "交易数量", value: eventDetail.quantity == null ? "-" : String(eventDetail.quantity) },
    { label: "成交状态", value: formatExecutionStatusLabel(eventDetail.paper_trade_status, eventDetail.paper_trade_status || "-") },
    { label: "交易附注", value: paperTrade.note || "-" },
    { label: "持有天数", value: eventDetail.holding_days == null ? "-" : `${eventDetail.holding_days} 天` },
  ]);
  if (elements.historicalEvalDetailRationale) {
    elements.historicalEvalDetailRationale.textContent = strategyPlan.rationale || "未提供策略 rationale。";
  }
  if (elements.historicalEvalDetailTopFeatures) {
    const features = Array.isArray(eventDetail.top_features) ? eventDetail.top_features : [];
    elements.historicalEvalDetailTopFeatures.innerHTML = features.length
      ? features
          .map((item) => {
            const name = escapeHtml(item?.name || item?.feature || "-");
            const value = item?.value ?? item?.contribution;
            const numberValue = value == null || Number.isNaN(Number(value)) ? "-" : Number(value).toFixed(4);
            return `<li><span>${name}</span><strong>${escapeHtml(numberValue)}</strong></li>`;
          })
          .join("")
      : "<li><span>暂无解释特征</span><strong>-</strong></li>";
  }
  if (elements.historicalEvalDetailReplayPath) {
    elements.historicalEvalDetailReplayPath.innerHTML = buildHistoricalEvalReplayPathItems(replayPath);
  }
}

async function selectHistoricalEvalEvent(eventKey) {
  const normalizedKey = String(eventKey || "").trim();
  if (!normalizedKey) {
    return;
  }
  state.selectedHistoricalEvalEventKey = normalizedKey;
  renderHistoricalEvalEventsTable(state.historicalEvalEvents);
  if (elements.historicalEvalDetailContent) {
    setPanelLoading(elements.historicalEvalDetailContent, true);
  }
  const requestToken = ++state.historicalEvalDetailRequestToken;
  try {
    const [detailPayload, decisionPayload] = await Promise.all([
      requestJson(`/api/historical-eval/events/${encodeURIComponent(normalizedKey)}`),
      requestJson(`/api/historical-eval/events/${encodeURIComponent(normalizedKey)}/decision`),
    ]);
    if (
      requestToken !== state.historicalEvalDetailRequestToken
      || state.selectedHistoricalEvalEventKey !== normalizedKey
    ) {
      return;
    }
    state.selectedHistoricalEvalDetail = detailPayload;
    state.selectedHistoricalEvalDecision = decisionPayload;
    populateHistoricalEvalDetail(detailPayload, decisionPayload);
  } catch (error) {
    if (
      requestToken !== state.historicalEvalDetailRequestToken
      || state.selectedHistoricalEvalEventKey !== normalizedKey
    ) {
      return;
    }
    clearHistoricalEvalDetail();
    if (elements.historicalEvalDetailEmpty) {
      elements.historicalEvalDetailEmpty.textContent = `历史事件详情加载失败：${error?.message || "接口异常"}`;
    }
    renderHistoricalEvalEventsTable(state.historicalEvalEvents);
  } finally {
    if (
      requestToken === state.historicalEvalDetailRequestToken
      && state.selectedHistoricalEvalEventKey === normalizedKey
      && elements.historicalEvalDetailContent
    ) {
      setPanelLoading(elements.historicalEvalDetailContent, false);
    }
  }
}

function handleHistoricalEvalSelectionRequest(eventKey) {
  const normalizedKey = String(eventKey || "").trim();
  if (!normalizedKey || normalizedKey === state.selectedHistoricalEvalEventKey) {
    return;
  }
  selectHistoricalEvalEvent(normalizedKey).catch(() => {});
}

async function loadHistoricalEvalSummary() {
  const requestToken = ++state.historicalEvalSummaryRequestToken;
  renderHistoricalEvalSummary(null, { loading: true });
  try {
    const query = buildHistoricalEvalQuery({ includeLimit: false });
    const payload = await requestJson(`/api/historical-eval/dashboard/summary?${query}`);
    if (requestToken !== state.historicalEvalSummaryRequestToken) {
      return;
    }
    state.historicalEvalSummary = payload;
    renderHistoricalEvalSummary(payload);
  } catch (error) {
    if (requestToken !== state.historicalEvalSummaryRequestToken) {
      return;
    }
    state.historicalEvalSummary = null;
    renderHistoricalEvalSummary(null, {
      errorMessage: `历史回溯摘要加载失败：${error?.message || "接口异常"}`,
    });
  }
}

async function loadHistoricalEvalEvents() {
  const requestToken = ++state.historicalEvalEventsRequestToken;
  setPanelLoading(elements.historicalEvalContextCard, true);
  renderHistoricalEvalEventsTable([], { loadingMessage: "正在加载历史事件…" });
  try {
    const query = buildHistoricalEvalQuery();
    const payload = await requestJson(`/api/historical-eval/events?${query}`);
    if (requestToken !== state.historicalEvalEventsRequestToken) {
      return;
    }
    state.historicalEvalEvents = Array.isArray(payload?.items) ? payload.items : [];
    renderHistoricalEvalEventsTable(state.historicalEvalEvents);
    if (!state.historicalEvalEvents.length) {
      clearHistoricalEvalDetail();
      return;
    }
    const preferredKey = state.historicalEvalEvents.some(
      (item) => String(item?.event_key || "") === state.selectedHistoricalEvalEventKey,
    )
      ? state.selectedHistoricalEvalEventKey
      : String(state.historicalEvalEvents[0]?.event_key || "");
    await selectHistoricalEvalEvent(preferredKey);
  } catch (error) {
    if (requestToken !== state.historicalEvalEventsRequestToken) {
      return;
    }
    state.historicalEvalEvents = [];
    renderHistoricalEvalEventsTable([], {
      errorMessage: `历史事件列表加载失败：${error?.message || "接口异常"}`,
    });
    clearHistoricalEvalDetail();
  } finally {
    if (requestToken === state.historicalEvalEventsRequestToken) {
      setPanelLoading(elements.historicalEvalContextCard, false);
    }
  }
}

async function loadHistoricalEvalPage() {
  ensureHistoricalEvalDefaultFilters();
  validateHistoricalEvalRange();
  renderHistoricalEvalDetailSkeleton();
  await Promise.all([loadHistoricalEvalSummary(), loadHistoricalEvalEvents()]);
}

function buildManualReviewTaskMap(tasks) {
  const map = new Map();
  if (!Array.isArray(tasks)) {
    return map;
  }
  for (const task of tasks) {
    if (!task || task.orchestration_run_id == null) {
      continue;
    }
    const key = Number(task.orchestration_run_id);
    if (!map.has(key)) {
      map.set(key, []);
    }
    map.get(key).push(task);
  }
  return map;
}

function pickBestTaskForRun(tasks) {
  if (!Array.isArray(tasks) || !tasks.length) {
    return null;
  }
  const pending = tasks.filter((item) => isManualReviewPendingStatus(item?.task_status));
  if (pending.length) {
    return pending[0];
  }
  return tasks[0];
}

function summarizeRunStatus(runDetail) {
  const runStatus = runDetail?.run?.run_status;
  return formatExecutionStatusLabel(runStatus, runStatus || "-");
}

function summarizeValidationStatus(runDetail) {
  const finalDecision = runDetail?.final_decision;
  if (!finalDecision) {
    return { label: "待生成", tone: "warning", reason: "尚未生成 final decision。" };
  }
  const runStatus = runDetail?.run?.run_status || "";
  const reason = finalDecision.reason || finalDecision.summary || "未提供校验说明。";
  if (hasAnyKeyword(runStatus, ["failed", "error", "blocked", "rejected", "异常", "阻断"])) {
    return { label: "阻断", tone: "negative", reason };
  }
  if (finalDecision.required_manual_review || hasAnyKeyword(runStatus, ["manual", "review", "await"])) {
    return { label: "待人工审核", tone: "warning", reason };
  }
  if (hasAnyKeyword(runStatus, ["decided", "done", "complete", "approved", "success", "完成"])) {
    return { label: "通过", tone: "positive", reason };
  }
  return { label: "处理中", tone: "warning", reason };
}

function summarizeReviewGateStatus(task) {
  if (!task) {
    return {
      label: "未关联审核任务",
      tone: "muted",
      text: "当前对象暂无人工审核任务，可通过人工审核列表页查看全量任务。",
    };
  }
  const statusLabel = formatExecutionStatusLabel(task.task_status, task.task_status || "-");
  if (isManualReviewPendingStatus(task.task_status)) {
    return {
      label: `审核中 · ${statusLabel}`,
      tone: "warning",
      text: `任务 #${task.id} 待处理：${task.summary || task.reason || "请前往人工审核列表页处理。"}`,
    };
  }
  const terminalTone = hasAnyKeyword(task.task_status, ["reject", "cancel", "failed", "异常", "拒绝", "取消"])
    ? "negative"
    : "positive";
  return {
    label: `已完成 · ${statusLabel}`,
    tone: terminalTone,
    text: `最近审核任务 #${task.id}：${task.approval_comment || task.summary || "已完成审核。"}`,
  };
}

function setOrchestrationReviewSummary(task) {
  const summary = summarizeReviewGateStatus(task);
  if (elements.orchestrationReviewStatusBadge) {
    elements.orchestrationReviewStatusBadge.textContent = summary.label;
    setTone(elements.orchestrationReviewStatusBadge, summary.tone);
  }
  if (elements.orchestrationReviewStatusText) {
    elements.orchestrationReviewStatusText.textContent = summary.text;
    setTone(elements.orchestrationReviewStatusText, summary.tone === "muted" ? "muted" : null);
  }
}

function renderOrchestrationDetailSkeleton() {
  renderOrchestrationKvList(elements.orchestrationBasicList, [
    { label: "对象标识", value: "-" },
    { label: "对象类型", value: "-" },
    { label: "当前状态", value: "待选择对象", tone: "warning" },
    { label: "最近更新时间", value: "-" },
  ]);
  renderOrchestrationKvList(elements.orchestrationParamsList, [
    { label: "风险评分", value: "-" },
    { label: "对象执行结果", value: "-" },
    { label: "目标仓位", value: "-" },
    { label: "执行模式", value: "-" },
  ]);
  renderOrchestrationKvList(elements.orchestrationRangeList, [
    { label: "作用域级别", value: "-" },
    { label: "作用域标识", value: "-" },
    { label: "事件来源", value: "-" },
    { label: "数据窗口", value: "-" },
  ]);
  renderOrchestrationKvList(elements.orchestrationWorkflowList, [
    { label: "运行链路", value: "等待对象选择" },
    { label: "Guard 汇总", value: "-" },
    { label: "Income 汇总", value: "-" },
    { label: "Final Decision", value: "-" },
  ]);
  renderOrchestrationKvList(elements.orchestrationValidationList, [
    { label: "校验结果", value: "待检查", tone: "warning" },
    { label: "阻断原因", value: "-" },
    { label: "人工审核门", value: "-" },
    { label: "可执行判断", value: "待检查" },
  ]);
  renderOrchestrationKvList(elements.orchestrationHistoryList, [
    { label: "最近运行", value: "-" },
    { label: "最近变更", value: "-" },
    { label: "最近审核动作", value: "-" },
    { label: "最近更新时间", value: "-" },
  ]);
  setOrchestrationReviewSummary(null);
  if (elements.orchestrationContextSummary) {
    elements.orchestrationContextSummary.textContent =
      "请先从对象链路中选择目标对象，页面将展示对应对象的详情信息。";
  }
  if (elements.orchestrationContextMeta) {
    elements.orchestrationContextMeta.textContent =
      "当前可见层仅保留对象相关的必要信息，聚焦稳定的详情阅读体验。";
  }
  state.selectedManualReviewTask = null;
}

async function loadManualReviewTasks({ keepSummaryMessage = false } = {}) {
  if (!keepSummaryMessage && elements.manualReviewListSummary) {
    elements.manualReviewListSummary.textContent = "正在加载审核任务列表…";
    setTone(elements.manualReviewListSummary, "muted");
  }
  const payload = await requestJson("/api/orchestration/manual-review-tasks");
  const tasks = Array.isArray(payload?.items) ? payload.items : [];
  state.manualReviewTasks = tasks;
  return tasks;
}

function renderManualReviewQueue(tasks, { errorMessage = "" } = {}) {
  if (!elements.manualReviewQueueBody) {
    return;
  }
  if (errorMessage) {
    elements.manualReviewQueueBody.innerHTML = `<tr><td colspan="6" class="empty-row">${escapeHtml(errorMessage)}</td></tr>`;
    if (elements.manualReviewListSummary) {
      elements.manualReviewListSummary.textContent = errorMessage;
      setTone(elements.manualReviewListSummary, "negative");
    }
    return;
  }

  const taskList = Array.isArray(tasks) ? tasks : [];
  const pendingCount = taskList.filter((task) => isManualReviewPendingStatus(task?.task_status)).length;
  if (elements.manualReviewListSummary) {
    elements.manualReviewListSummary.textContent = `共 ${taskList.length} 条任务，待处理 ${pendingCount} 条。`;
    setTone(elements.manualReviewListSummary, taskList.length ? (pendingCount > 0 ? "warning" : "muted") : "muted");
  }

  if (!taskList.length) {
    elements.manualReviewQueueBody.innerHTML =
      '<tr><td colspan="6" class="empty-row">当前没有人工审核任务。</td></tr>';
    return;
  }

  elements.manualReviewQueueBody.innerHTML = taskList
    .map((task) => {
      const taskIdText = `#${task.id}`;
      const scopeLabel = `${task.review_scope_level || "-"} / ${task.review_scope_key || "-"}`;
      const priority = getManualReviewPriorityLabel(task);
      const statusLabel = formatExecutionStatusLabel(task.task_status, task.task_status || "-");
      const updatedAt = formatDateTime(task.updated_at || task.created_at, {
        includeYear: false,
        withSeconds: true,
      });
      return `
        <tr>
          <td><strong>${escapeHtml(taskIdText)}</strong></td>
          <td>
            <strong>${escapeHtml(scopeLabel)}</strong>
            <small>${escapeHtml(task.summary || task.reason || "无补充摘要")}</small>
          </td>
          <td><span class="table-badge" data-tone="${escapeHtml(priority.tone)}">${escapeHtml(priority.label)}</span></td>
          <td><span class="table-badge" data-tone="${escapeHtml(getLifecycleTone(task.task_status))}">${escapeHtml(statusLabel)}</span></td>
          <td>${escapeHtml(updatedAt)}</td>
          <td>
            <button type="button" class="secondary-button" data-manual-review-open="${escapeHtml(task.id)}">查看/处理</button>
          </td>
        </tr>
      `;
    })
    .join("");
}

function renderManualReviewDrawerLoading(taskId) {
  if (elements.manualReviewDrawerTitle) {
    elements.manualReviewDrawerTitle.textContent = `审核任务 #${taskId || "-"}`;
  }
  if (elements.manualReviewDrawerTaskStatus) {
    elements.manualReviewDrawerTaskStatus.textContent = "加载中";
    setTone(elements.manualReviewDrawerTaskStatus, "muted");
  }
  if (elements.manualReviewDrawerTaskId) {
    elements.manualReviewDrawerTaskId.textContent = `任务 ID：${taskId || "-"}`;
  }
  if (elements.manualReviewDrawerActionStatus) {
    elements.manualReviewDrawerActionStatus.textContent = "正在加载审核详情…";
    setTone(elements.manualReviewDrawerActionStatus, "muted");
  }
  for (const item of [
    elements.manualReviewDrawerScope,
    elements.manualReviewDrawerRunId,
    elements.manualReviewDrawerRequired,
    elements.manualReviewDrawerDeadline,
    elements.manualReviewDrawerUpdatedAt,
    elements.manualReviewDrawerSummary,
    elements.manualReviewDrawerReason,
  ]) {
    if (item) {
      item.textContent = "-";
    }
  }
  if (elements.manualReviewDrawerTimeline) {
    elements.manualReviewDrawerTimeline.innerHTML =
      '<li><div><strong>加载中</strong><small>-</small></div><p>正在获取时间线与动作记录…</p></li>';
  }
}

function normalizeAuditTimelineItem(item) {
  const rawTs = item?.ts || item?.created_at || null;
  const ts = formatDateTime(rawTs, {
    includeYear: false,
    withSeconds: true,
  });
  const event = item?.event || item?.action || "timeline";
  const status = item?.status || item?.action_status || "-";
  const note = item?.comment || item?.reason || item?.actor || item?.actor_ref || "";
  return {
    rawTs,
    ts,
    event,
    status,
    note,
  };
}

function renderManualReviewDrawerTimeline(task) {
  if (!elements.manualReviewDrawerTimeline) {
    return;
  }
  const actionTimeline = Array.isArray(task?.actions)
    ? task.actions.map((item) => ({
        ts: item?.created_at,
        event: item?.action || "action",
        status: item?.action_status || "-",
        comment: item?.comment,
        actor_ref: item?.actor_ref,
      }))
    : [];
  const auditTimeline = Array.isArray(task?.audit_timeline) ? task.audit_timeline : [];
  const merged = [...auditTimeline, ...actionTimeline]
    .map((item) => normalizeAuditTimelineItem(item))
    .sort((a, b) => {
      const aTs = parseDate(a.rawTs)?.getTime() ?? 0;
      const bTs = parseDate(b.rawTs)?.getTime() ?? 0;
      return bTs - aTs;
    })
    .slice(0, 8);

  if (!merged.length) {
    elements.manualReviewDrawerTimeline.innerHTML =
      '<li><div><strong>暂无记录</strong><small>-</small></div><p>当前任务尚无可展示的时间线。</p></li>';
    return;
  }

  elements.manualReviewDrawerTimeline.innerHTML = merged
    .map((item) => {
      const eventLabel = formatExecutionStatusLabel(item.event, item.event || "-");
      const statusLabel = formatExecutionStatusLabel(item.status, item.status || "-");
      const note = item.note || "无补充说明";
      return `
        <li>
          <div><strong>${escapeHtml(eventLabel)}</strong><small>${escapeHtml(item.ts)}</small></div>
          <p><span class="table-badge" data-tone="${escapeHtml(getLifecycleTone(item.status))}">${escapeHtml(statusLabel)}</span> · ${escapeHtml(note)}</p>
        </li>
      `;
    })
    .join("");
}

function renderManualReviewDrawerTask(task) {
  state.selectedManualReviewTask = task || null;
  if (!task) {
    renderManualReviewDrawerLoading(state.manualReviewDrawerTaskId);
    return;
  }
  if (elements.manualReviewDrawerTitle) {
    elements.manualReviewDrawerTitle.textContent = `审核任务 #${task.id}`;
  }
  if (elements.manualReviewDrawerTaskStatus) {
    elements.manualReviewDrawerTaskStatus.textContent = formatExecutionStatusLabel(
      task.task_status,
      task.task_status || "-",
    );
    setTone(elements.manualReviewDrawerTaskStatus, getLifecycleTone(task.task_status));
  }
  if (elements.manualReviewDrawerTaskId) {
    elements.manualReviewDrawerTaskId.textContent = `任务 ID：${task.id}`;
  }
  if (elements.manualReviewDrawerScope) {
    elements.manualReviewDrawerScope.textContent = `${task.review_scope_level || "-"} / ${task.review_scope_key || "-"}`;
  }
  if (elements.manualReviewDrawerRunId) {
    elements.manualReviewDrawerRunId.textContent = task.orchestration_run_id == null
      ? "-"
      : `#${task.orchestration_run_id}`;
  }
  if (elements.manualReviewDrawerRequired) {
    elements.manualReviewDrawerRequired.textContent = task.required_manual_review
      ? task.review_before_submit
        ? "必审（提交前）"
        : "必审（可延后）"
      : "可选审核";
  }
  if (elements.manualReviewDrawerDeadline) {
    elements.manualReviewDrawerDeadline.textContent = formatDateTime(task.deadline_at);
  }
  if (elements.manualReviewDrawerUpdatedAt) {
    elements.manualReviewDrawerUpdatedAt.textContent = formatDateTime(task.updated_at || task.created_at, {
      withSeconds: true,
    });
  }
  if (elements.manualReviewDrawerSummary) {
    elements.manualReviewDrawerSummary.textContent = task.summary || "无摘要";
  }
  if (elements.manualReviewDrawerReason) {
    const reviewer = task.reviewed_by ? ` · 审核人 ${task.reviewed_by}` : "";
    const reviewedAt = task.reviewed_at ? ` · 审核时间 ${formatDateTime(task.reviewed_at, { withSeconds: true })}` : "";
    elements.manualReviewDrawerReason.textContent = `${task.reason || "无补充原因"}${reviewer}${reviewedAt}`;
  }
  renderManualReviewDrawerTimeline(task);
  if (elements.manualReviewDrawerActionStatus) {
    elements.manualReviewDrawerActionStatus.textContent = "可在抽屉内执行 approve/reject/comment/cancel。";
    setTone(elements.manualReviewDrawerActionStatus, "muted");
  }
}

function toggleManualReviewDrawerActions(disabled) {
  const actionButtons = Array.isArray(elements.manualReviewDrawerActionButtons)
    ? elements.manualReviewDrawerActionButtons
    : [];
  for (const button of actionButtons) {
    button.disabled = disabled;
  }
  if (elements.manualReviewDrawerComment) {
    elements.manualReviewDrawerComment.disabled = disabled;
  }
}

async function openManualReviewTaskDrawer(taskId) {
  if (!Number.isFinite(Number(taskId))) {
    return;
  }
  const normalizedTaskId = Number(taskId);
  state.manualReviewDrawerTaskId = normalizedTaskId;
  openDrawer("manualReview", { source: "manual-review-page", taskId: normalizedTaskId });
  renderManualReviewDrawerLoading(normalizedTaskId);
  const requestToken = ++state.manualReviewDetailRequestToken;
  try {
    const task = await requestJson(`/api/orchestration/manual-review-tasks/${normalizedTaskId}`);
    if (requestToken !== state.manualReviewDetailRequestToken) {
      return;
    }
    renderManualReviewDrawerTask(task);
  } catch (error) {
    if (requestToken !== state.manualReviewDetailRequestToken) {
      return;
    }
    if (elements.manualReviewDrawerActionStatus) {
      elements.manualReviewDrawerActionStatus.textContent = `审核详情加载失败：${error?.message || "接口异常"}`;
      setTone(elements.manualReviewDrawerActionStatus, "negative");
    }
    if (elements.manualReviewDrawerTimeline) {
      elements.manualReviewDrawerTimeline.innerHTML =
        '<li><div><strong>加载失败</strong><small>-</small></div><p>请重试或返回人工审核列表页刷新。</p></li>';
    }
  }
}

async function submitManualReviewAction(action) {
  if (state.manualReviewActionSubmitting) {
    return;
  }
  const taskId = state.manualReviewDrawerTaskId;
  if (!Number.isFinite(Number(taskId))) {
    return;
  }
  const comment = elements.manualReviewDrawerComment?.value?.trim() || null;
  state.manualReviewActionSubmitting = true;
  toggleManualReviewDrawerActions(true);
  if (elements.manualReviewDrawerActionStatus) {
    elements.manualReviewDrawerActionStatus.textContent = `正在提交 ${action} 动作…`;
    setTone(elements.manualReviewDrawerActionStatus, "muted");
  }
  try {
    const payload = {
      action,
      comment,
      actor_type: "user",
      actor_ref: "frontend",
      metadata: {
        source: "manual-review-drawer",
      },
    };
    await requestJson(`/api/orchestration/manual-review-tasks/${Number(taskId)}/actions`, {
      method: "POST",
      body: JSON.stringify(payload),
    });

    if (elements.manualReviewDrawerComment) {
      elements.manualReviewDrawerComment.value = "";
    }
    if (elements.manualReviewDrawerActionStatus) {
      elements.manualReviewDrawerActionStatus.textContent = `${action} 动作已提交。`;
      setTone(elements.manualReviewDrawerActionStatus, "positive");
    }

    await loadManualReviewPage();
    await openManualReviewTaskDrawer(Number(taskId));
    await loadOverviewManualReviewSummary();
    await refreshOrchestrationReviewStatusFromTasks();
  } catch (error) {
    if (elements.manualReviewDrawerActionStatus) {
      elements.manualReviewDrawerActionStatus.textContent = `动作提交失败：${error?.message || "接口异常"}`;
      setTone(elements.manualReviewDrawerActionStatus, "negative");
    }
  } finally {
    state.manualReviewActionSubmitting = false;
    toggleManualReviewDrawerActions(false);
  }
}

async function refreshOrchestrationReviewStatusFromTasks() {
  try {
    const tasks = await loadManualReviewTasks({ keepSummaryMessage: true });
    const runId = Number(state.selectedOrchestrationRunDetail?.run?.id);
    if (!Number.isFinite(runId)) {
      setOrchestrationReviewSummary(null);
      return;
    }
    const taskMap = buildManualReviewTaskMap(tasks);
    const selectedTask = pickBestTaskForRun(taskMap.get(runId) || []);
    setOrchestrationReviewSummary(selectedTask);
  } catch {
    setOrchestrationReviewSummary(null);
  }
}

async function loadOrchestrationRunDetailForEvent(eventPayload) {
  if (!eventPayload || eventPayload.id == null) {
    return null;
  }
  const targetEventId = Number(eventPayload.id);
  if (!Number.isFinite(targetEventId)) {
    return null;
  }
  const pageLimit = 100;
  let offset = 0;
  let total = null;
  try {
    while (true) {
      const query = new URLSearchParams();
      query.set("limit", String(pageLimit));
      query.set("offset", String(offset));
      const listPayload = await requestJson(`/api/orchestration/runs?${query.toString()}`);
      const runs = Array.isArray(listPayload?.items) ? listPayload.items : [];
      const matchedRun = runs.find((item) => {
        if (!item) {
          return false;
        }
        return item.event_id != null && Number(item.event_id) === targetEventId;
      });
      if (matchedRun?.id) {
        const runDetail = await requestJson(`/api/orchestration/runs/${matchedRun.id}`);
        return runDetail;
      }

      const fetchedCount = runs.length;
      if (fetchedCount === 0) {
        return null;
      }
      offset += fetchedCount;
      if (Number.isFinite(Number(listPayload?.total))) {
        total = Number(listPayload.total);
      }
      if (total != null && offset >= total) {
        return null;
      }
      if (fetchedCount < pageLimit) {
        return null;
      }
    }
  } catch {
    return null;
  }
}

async function renderOrchestrationObjectSummary(
  eventPayload,
  signalPayload,
  strategySnapshot,
  paperTrade,
  replayPath,
  eventId,
  requestToken,
) {
  const isRequestActive = () =>
    requestToken === state.detailRequestToken && Number(state.selectedEventId) === Number(eventId);

  const [runDetail, tasks, executionBundle] = await Promise.all([
    loadOrchestrationRunDetailForEvent(eventPayload),
    loadManualReviewTasks({ keepSummaryMessage: true }).catch(() => []),
    requestJson(`/api/execution/events/${Number(eventId)}/bundle`).catch(() => null),
  ]);
  if (!isRequestActive()) {
    return;
  }

  state.selectedOrchestrationRunDetail = runDetail;

  const runId = Number(runDetail?.run?.id);
  const taskMap = buildManualReviewTaskMap(tasks);
  const selectedTask = Number.isFinite(runId) ? pickBestTaskForRun(taskMap.get(runId) || []) : null;

  const basicRows = [
    {
      label: "对象标识",
      value: `${eventPayload.symbol || "-"} · 事件 #${eventPayload.id || "-"}`,
    },
    { label: "对象类型", value: formatEventTypeLabel(eventPayload.event_type) },
    {
      label: "当前状态",
      value: runDetail ? summarizeRunStatus(runDetail) : formatExecutionStatusLabel(eventPayload.paper_trade_status, "待编排"),
      tone: runDetail ? getLifecycleTone(runDetail?.run?.run_status) : getLifecycleTone(eventPayload.paper_trade_status),
    },
    { label: "最近更新时间", value: formatDateTime(runDetail?.run?.updated_at || eventPayload.updated_at || eventPayload.start_ts) },
  ];
  renderOrchestrationKvList(elements.orchestrationBasicList, basicRows);

  const paramsRows = [
    { label: "风险评分", value: formatScore(signalPayload?.risk_score), tone: getRiskTone(signalPayload?.risk_score) },
    {
      label: "对象执行结果",
      value: executionBundle?.intent
        ? `${formatExecutionStatusLabel(executionBundle.intent.intent_status, executionBundle.intent.intent_status || "-")} · ${formatExecutionRouteLabel(executionBundle.intent.route_target)}`
        : runDetail?.final_decision
          ? formatExecutionStatusLabel(
            runDetail.final_decision.decision_status,
            runDetail.final_decision.decision_status || "-",
          )
          : "暂无执行结果",
      tone: getLifecycleTone(executionBundle?.intent?.intent_status || runDetail?.final_decision?.decision_status),
    },
    { label: "目标仓位", value: strategySnapshot?.targetPosition || "-" },
    {
      label: "执行模式",
      value:
        executionBundle?.final_decision?.execution_mode
        || runDetail?.final_decision?.execution_mode
        || runDetail?.run?.run_mode
        || "paper",
      tone: "accent",
    },
  ];
  renderOrchestrationKvList(elements.orchestrationParamsList, paramsRows);

  const rangeRows = [
    { label: "作用域级别", value: runDetail?.run?.scope_level || "event" },
    { label: "作用域标识", value: runDetail?.run?.scope_key || eventPayload.symbol || "-" },
    { label: "事件来源", value: runDetail?.run?.trigger_source_type || "event" },
    {
      label: "数据窗口",
      value: paperTrade ? buildTradeWindowText(paperTrade, { status: "fulfilled" }) : buildTradeWindowText(null, { status: "rejected" }),
    },
  ];
  renderOrchestrationKvList(elements.orchestrationRangeList, rangeRows);

  const workflowRows = [
    {
      label: "运行链路",
      value: runDetail
        ? `${runDetail?.run?.trigger_source_type || "event"} → runtime_context → final_decision`
        : "event → signal → decision",
    },
    {
      label: "Guard 汇总",
      value: runDetail?.guard_decisions?.length ? `${runDetail.guard_decisions.length} 条决策` : "未返回 guard 决策",
    },
    {
      label: "Income 汇总",
      value: runDetail?.income_decisions?.length ? `${runDetail.income_decisions.length} 条决策` : "未返回 income 决策",
    },
    {
      label: "Final Decision",
      value: runDetail?.final_decision?.decision_action || strategySnapshot?.strategyAction || "未生成",
      tone: getLifecycleTone(runDetail?.final_decision?.decision_status || strategySnapshot?.strategyAction),
    },
  ];
  renderOrchestrationKvList(elements.orchestrationWorkflowList, workflowRows);

  const validation = summarizeValidationStatus(runDetail);
  const validationRows = [
    { label: "校验结果", value: validation.label, tone: validation.tone },
    { label: "阻断原因", value: validation.reason || "-" },
    {
      label: "人工审核门",
      value: runDetail?.final_decision?.required_manual_review ? "已开启" : selectedTask ? "任务存在" : "未开启",
      tone: runDetail?.final_decision?.required_manual_review || selectedTask ? "warning" : "muted",
    },
    {
      label: "可执行判断",
      value: validation.tone === "negative" ? "不可直接执行" : validation.tone === "warning" ? "需人工审核" : "可执行",
      tone: validation.tone === "negative" ? "negative" : validation.tone === "warning" ? "warning" : "positive",
    },
  ];
  renderOrchestrationKvList(elements.orchestrationValidationList, validationRows);

  const latestAction = Array.isArray(selectedTask?.actions) && selectedTask.actions.length
    ? selectedTask.actions[selectedTask.actions.length - 1]
    : null;
  const historyRows = [
    {
      label: "最近运行",
      value: runDetail?.run ? `#${runDetail.run.id} · ${formatDateTime(runDetail.run.started_at, { includeYear: false })}` : "未命中运行记录",
    },
    {
      label: "最近变更",
      value: runDetail?.run?.updated_at
        ? `运行状态更新于 ${formatDateTime(runDetail.run.updated_at, { includeYear: false, withSeconds: true })}`
        : `事件触发于 ${formatDateTime(eventPayload.start_ts, { includeYear: false })}`,
    },
    {
      label: "最近审核动作",
      value: latestAction
        ? `${latestAction.action || "-"} · ${formatDateTime(latestAction.created_at, { includeYear: false, withSeconds: true })}`
        : selectedTask
          ? `任务 #${selectedTask.id} 暂无动作`
          : "暂无审核动作",
    },
    {
      label: "历史摘要",
      value: replayPath?.length ? `回放阶段 ${replayPath.length} 个` : "暂无回放阶段摘要",
    },
  ];
  renderOrchestrationKvList(elements.orchestrationHistoryList, historyRows);

  setOrchestrationReviewSummary(selectedTask);
  if (elements.orchestrationContextSummary) {
    const executionSummary = executionBundle?.intent
      ? `${formatExecutionStatusLabel(executionBundle.intent.intent_status, executionBundle.intent.intent_status || "-")} · ${formatExecutionRouteLabel(executionBundle.intent.route_target)}`
      : "暂无执行结果";
    elements.orchestrationContextSummary.textContent =
      `${eventPayload.symbol || "-"} · ${formatEventTypeLabel(eventPayload.event_type)}：对象执行结果 ${executionSummary}。`;
  }
  if (elements.orchestrationContextMeta) {
    const runMeta = runDetail?.run?.id ? `关联运行 #${runDetail.run.id}` : "未命中运行记录";
    const reviewMeta = selectedTask ? `审核任务 #${selectedTask.id}` : "无审核任务";
    elements.orchestrationContextMeta.textContent = `${runMeta} · ${reviewMeta} · 细明细请前往执行监控页。`;
  }
}

async function loadOverviewRecentRunsSummary() {
  renderOverviewSummaryList(elements.overviewRecentRunsList, [], {
    emptyText: "正在加载最近运行摘要…",
  });
  try {
    const payload = await requestJson("/api/orchestration/runs?limit=3&offset=0");
    const runs = Array.isArray(payload?.items) ? payload.items : [];
    if (!runs.length) {
      renderOverviewSummaryList(elements.overviewRecentRunsList, [], {
        emptyText: "暂无最近运行记录。",
      });
      return;
    }
    const items = runs.map((run) => {
      const statusLabel = formatExecutionStatusLabel(run?.run_status, run?.run_status || "-");
      return {
        title: `${run?.symbol || run?.scope_key || "-"} · #${run?.id ?? "-"}`,
        meta: statusLabel,
        detail: `触发 ${run?.trigger_source_type || "-"} · ${formatDateTime(run?.started_at, { includeYear: false })}`,
        tone: getLifecycleTone(run?.run_status),
      };
    });
    renderOverviewSummaryList(elements.overviewRecentRunsList, items);
  } catch (error) {
    renderOverviewSummaryList(elements.overviewRecentRunsList, [], {
      emptyText: `最近运行加载失败：${error?.message || "接口异常"}`,
      isError: true,
    });
  }
}

async function loadOverviewManualReviewSummary() {
  if (!elements.overviewReviewPendingCount || !elements.overviewReviewPriority) {
    return;
  }

  elements.overviewReviewPendingCount.textContent = "-";
  elements.overviewReviewPriority.textContent = "加载中";
  if (elements.overviewReviewStatus) {
    elements.overviewReviewStatus.textContent = "正在加载待审核摘要…";
    setTone(elements.overviewReviewStatus, "muted");
  }

  try {
    const payload = await requestJson("/api/orchestration/manual-review-tasks");
    const tasks = Array.isArray(payload?.items) ? payload.items : [];
    const pendingTasks = tasks.filter((task) => isManualReviewPendingStatus(task?.task_status));
    const priority = getReviewPriorityMeta(pendingTasks);

    elements.overviewReviewPendingCount.textContent = String(pendingTasks.length);
    elements.overviewReviewPriority.textContent = priority.label;
    setTone(elements.overviewReviewPendingCount, pendingTasks.length > 0 ? "warning" : "positive");
    setTone(elements.overviewReviewPriority, priority.tone);
    if (elements.overviewReviewStatus) {
      elements.overviewReviewStatus.textContent = priority.statusText;
      setTone(elements.overviewReviewStatus, pendingTasks.length > 0 ? "warning" : "muted");
    }
  } catch (error) {
    elements.overviewReviewPendingCount.textContent = "-";
    elements.overviewReviewPriority.textContent = "异常";
    setTone(elements.overviewReviewPendingCount, "muted");
    setTone(elements.overviewReviewPriority, "negative");
    if (elements.overviewReviewStatus) {
      elements.overviewReviewStatus.textContent = `待审核摘要加载失败：${error?.message || "接口异常"}`;
      setTone(elements.overviewReviewStatus, "negative");
    }
  }
}

async function loadOverviewRecentEventsAndRiskSummary() {
  renderOverviewSummaryList(elements.overviewRecentEventsList, [], {
    emptyText: "正在加载最近事件摘要…",
  });
  renderOverviewSummaryList(elements.overviewRiskQueueList, [], {
    emptyText: "正在加载风险队列摘要…",
  });

  const [summaryResult, intentsResult, ordersResult, rulesResult, manualReviewTasksResult] = await Promise.allSettled([
    requestJson("/api/dashboard/summary"),
    requestJson("/api/execution/intents?limit=50&offset=0"),
    requestJson("/api/execution/orders?limit=50&offset=0"),
    requestJson("/api/execution/control-rules"),
    requestJson("/api/orchestration/manual-review-tasks"),
  ]);

  const summary = summaryResult.status === "fulfilled" ? summaryResult.value : null;
  const intents = intentsResult.status === "fulfilled" ? intentsResult.value?.items || [] : [];
  const orders = ordersResult.status === "fulfilled" ? ordersResult.value?.items || [] : [];
  const rules = rulesResult.status === "fulfilled" ? rulesResult.value?.items || [] : [];
  const reviewTasks = manualReviewTasksResult.status === "fulfilled"
    ? manualReviewTasksResult.value?.items || []
    : [];

  const totalIntents = intents.length;
  const pendingIntentCount = intents.filter((item) =>
    hasAnyKeyword(item?.intent_status, ["pending", "queue", "new", "submitted", "route_pending", "待", "处理"]),
  ).length;
  const abnormalIntentCount = intents.filter((item) => isExecutionAbnormalStatus(item?.intent_status)).length;
  const totalOrders = orders.length;
  const abnormalOrders = orders.filter((item) => isExecutionAbnormalStatus(item?.order_status));
  const filledOrderCount = orders.filter((item) => hasAnyKeyword(item?.order_status, ["filled", "成交"]))
    .length;

  const eventItems = [];
  if (summary) {
    const totalEvents = Number(summary?.total_events ?? 0);
    const highSeverityEvents = Number(summary?.high_severity_events ?? 0);
    eventItems.push({
      title: `今日监控事件 ${totalEvents} 条`,
      meta: `高严重度 ${highSeverityEvents}`,
      detail: "来源：平台总览摘要",
      tone: highSeverityEvents > 0 ? "warning" : "positive",
    });
  }

  if (intentsResult.status === "fulfilled") {
    eventItems.push({
      title: `平台执行意图 ${totalIntents} 条`,
      meta: abnormalIntentCount > 0 ? `异常 ${abnormalIntentCount}` : `处理中 ${pendingIntentCount}`,
      detail: "首页仅展示平台级执行汇总，不展开单条执行明细。",
      tone: abnormalIntentCount > 0 ? "negative" : pendingIntentCount > 0 ? "warning" : "positive",
    });
  }

  if (ordersResult.status === "fulfilled") {
    eventItems.push({
      title: `平台执行订单 ${totalOrders} 单`,
      meta: `成交 ${filledOrderCount} · 异常 ${abnormalOrders.length}`,
      detail: "订单细明细统一下沉至执行监控次级页与单条详情抽屉。",
      tone: abnormalOrders.length > 0 ? "warning" : "positive",
    });
  }

  if (!eventItems.length && summaryResult.status !== "fulfilled" && intentsResult.status !== "fulfilled" && ordersResult.status !== "fulfilled") {
    renderOverviewSummaryList(elements.overviewRecentEventsList, [], {
      emptyText: "最近事件摘要加载失败。",
      isError: true,
    });
  } else {
    renderOverviewSummaryList(elements.overviewRecentEventsList, eventItems, {
      emptyText: "暂无事件与执行动态。",
    });
  }

  const pendingManualGateCount = reviewTasks.filter((task) => isManualReviewPendingStatus(task?.task_status)).length;
  const abnormalOrderCount = abnormalOrders.length;
  const activeRuleCount = rules.filter((item) => {
    const normalizedStatus = String(item?.status ?? "").trim().toLowerCase();
    return ["active", "enabled", "生效", "启用"].includes(normalizedStatus);
  }).length;

  const riskItems = [];
  if (pendingManualGateCount > 0) {
    riskItems.push({
        title: `人工闸门待放行 ${pendingManualGateCount} 条`,
        meta: "待审核",
        detail: "存在待处理人工审核任务。",
        tone: "warning",
      });
  }
  if (abnormalOrderCount > 0) {
    riskItems.push({
      title: `异常委托 ${abnormalOrderCount} 条`,
      meta: "需跟进",
      detail: "建议前往执行监控页查看失败原因。",
      tone: "negative",
    });
  }
  if (activeRuleCount > 0) {
    riskItems.push({
      title: `生效控制规则 ${activeRuleCount} 条`,
      meta: "策略约束中",
      detail: "当前存在执行控制规则影响提交流程。",
      tone: "accent",
    });
  }

  if (
    !riskItems.length
    && intentsResult.status !== "fulfilled"
    && ordersResult.status !== "fulfilled"
    && rulesResult.status !== "fulfilled"
    && manualReviewTasksResult.status !== "fulfilled"
  ) {
    renderOverviewSummaryList(elements.overviewRiskQueueList, [], {
      emptyText: "风险队列摘要加载失败。",
      isError: true,
    });
    return;
  }

  renderOverviewSummaryList(elements.overviewRiskQueueList, riskItems, {
    emptyText: "当前风险队列为空。",
  });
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
    updateSettingsPageConnectionLogSelection();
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
  updateSettingsPageConnectionLogSelection();
  elements.overviewSimulatorKpiStatus.textContent = "接口异常";
  elements.overviewSimulatorKpiEquity.textContent = "-";
  elements.overviewSimulatorKpiMeta.textContent = buildFallbackNarrative();
  elements.orchestrationSimulatorRouteLine.textContent = buildRouteLineText(null);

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
  updateSettingsPermissionSummary(null);
  elements.settingsTotalEquity.textContent = "-";
  elements.settingsAvailableCash.textContent = "-";
  elements.settingsMarketValue.textContent = "-";
  elements.settingsPositionCount.textContent = "-";
  elements.settingsLastSync.textContent = "最近同步：-";
  elements.settingsAccountNote.textContent = "暂无账户附注。";
  renderLegacySettingsOrderSummary(state.selectedSimulatorOrder, {
    forceNote: fallbackMessage,
  });
  renderConnectionLogsTable([], "接口异常，暂无法读取连接日志。");
  renderOrderHistoryTable([], "接口异常，暂无法读取委托历史。");

  setTone(elements.simulatorConnectionStatus, "negative");
  setTone(elements.simulatorTotalEquity, "muted");
  setTone(elements.simulatorOrderStatus, getLifecycleTone(state.selectedSimulatorOrder?.order_status));
  setTone(elements.settingsConnectionStatus, "negative");
  if (state.drawer.active === "settingsLog") {
    renderSettingsLogDrawerContent(null);
  }
}

async function refreshSimulatorModule(options = {}) {
  const {
    preserveInputs = state.simulatorConfigDirty,
    degradedMessage = "外部模拟盘状态暂不可用，不影响控制台浏览。",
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
  setPanelLoading(elements.orchestrationContextCard, true);
  try {
    const payload = await requestJson(`/api/events?${query}`);
    if (requestToken !== state.eventsRequestToken) {
      return;
    }
    state.events = payload.items || [];
    renderEventsTable(state.events);
    if (!state.events.length) {
      clearDetail();
      return;
    }
    const preferredId = state.events.some((item) => item.id === state.selectedEventId)
      ? state.selectedEventId
      : state.events[0].id;
    await selectEvent(preferredId);
  } finally {
    if (requestToken === state.eventsRequestToken) {
      setPanelLoading(elements.orchestrationContextCard, false);
    }
  }
}

function handleEventSelectionRequest(eventId) {
  if (!Number.isFinite(eventId) || eventId === state.selectedEventId) {
    return;
  }
  selectEvent(eventId).catch((error) => {
    degradeContextChain(error.message);
  });
}

function handlePageSwitchRequest(pageName) {
  if (!pageName) {
    return;
  }
  if (SECONDARY_PAGES.includes(pageName)) {
    const intendedMain = getCurrentMainPage();
    state.route.lastMainPage = intendedMain;
  }
  if (pageName === state.currentPage && !SECONDARY_PAGES.includes(pageName)) {
    return;
  }
  activatePage(pageName).catch(() => {});
}

function renderEventsTable(events) {
  if (!events.length) {
    elements.eventsTableBody.innerHTML =
      '<tr><td colspan="4" class="empty-row">当前筛选范围内暂无对象，请调整条件或先初始化演示数据。</td></tr>';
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
      const selectLabel = escapeHtml(`选择对象 ${formatEventTypeLabel(event.event_type)} ${event.symbol || "-"} ${formatDateTime(event.start_ts)}`);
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
  setPanelLoading(elements.orchestrationDetailContent, true);
  try {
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
    state.selectedEventContext = {
      event: eventPayload,
      signal: signalPayload,
      decision,
    };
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

    renderSimulatorState(state.simulatorState, state.selectedSimulatorOrder, { preserveInputs: true });

    await renderOrchestrationObjectSummary(
      eventPayload,
      signalPayload,
      strategySnapshot,
      paperTrade,
      replayPath,
      eventId,
      requestToken,
    );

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
  } finally {
    if (requestToken === state.detailRequestToken && state.selectedEventId === eventId) {
      setPanelLoading(elements.orchestrationDetailContent, false);
    }
  }
}

function degradeContextChain(message) {
  const safeMessage = escapeHtml(message || "对象上下文链路暂不可用");
  elements.eventsTableBody.innerHTML = `<tr><td colspan="4" class="empty-row">${safeMessage}</td></tr>`;
  clearDetail();
  elements.detailEmpty.textContent = "对象上下文链路暂不可用，当前仅展示编排骨架。";
  setActionStatus("对象上下文链路暂不可用，已降级为骨架视图。", true);
}

async function refreshCurrentPageData() {
  const targetPage = state.route.secondaryPage || getCurrentMainPage();
  await activatePage(targetPage);
}

function handleHistoricalEvalTableInteraction(event) {
  const target =
    event.target instanceof Element
      ? event.target.closest("[data-historical-eval-event-key]")
      : null;
  if (!target) {
    return;
  }
  handleHistoricalEvalSelectionRequest(target.dataset.historicalEvalEventKey);
}

function clearDetail() {
  state.selectedEventId = null;
  state.selectedEventContext = null;
  state.selectedOrchestrationRunDetail = null;
  state.selectedSimulatorOrder = null;
  elements.detailEmpty.classList.remove("hidden");
  elements.detailContent.classList.add("hidden");
  elements.detailEmpty.textContent = "请选择对象，进入编排详情联动视图。";
  renderOrchestrationDetailSkeleton();
  setPanelLoading(elements.orchestrationDetailContent, false);
  renderSimulatorState(state.simulatorState, null, { preserveInputs: true });
}

function returnFromSecondaryPage() {
  const targetMainPage = state.route.lastMainPage || state.route.mainPage || "overview";
  closeDrawers();
  activatePage(targetMainPage).catch(() => {});
}

function bindManualReviewListEvents() {
  if (!elements.pageManualReview) {
    return;
  }
  elements.pageManualReview.addEventListener("click", (event) => {
    const actionTarget =
      event.target instanceof Element ? event.target.closest("[data-manual-review-open]") : null;
    if (actionTarget) {
      const taskId = Number(actionTarget.dataset.manualReviewOpen);
      if (Number.isFinite(taskId)) {
        event.preventDefault();
        event.stopPropagation();
        openManualReviewTaskDrawer(taskId).catch(() => {});
      }
      return;
    }
    const target = event.target instanceof Element ? event.target.closest("[data-page-target]") : null;
    if (!target) {
      return;
    }
    const pageTarget = target.dataset.pageTarget;
    if (pageTarget === "overview" || pageTarget === "orchestration") {
      event.preventDefault();
      event.stopPropagation();
      activatePage(pageTarget).catch(() => {});
    }
  });
}

function bindExecutionMonitorPageEvents() {
  if (!elements.pageExecutionMonitor) {
    return;
  }
  elements.pageExecutionMonitor.addEventListener("click", (event) => {
    const recordTarget =
      event.target instanceof Element
        ? event.target.closest("[data-execution-monitor-open]")
        : null;
    if (recordTarget) {
      const recordKey = String(recordTarget.dataset.executionMonitorOpen || "").trim();
      if (recordKey) {
        event.preventDefault();
        event.stopPropagation();
        openExecutionMonitorRecordDrawer(recordKey).catch(() => {});
      }
      return;
    }

    const target = event.target instanceof Element ? event.target.closest("[data-page-target]") : null;
    if (!target) {
      return;
    }
    const pageTarget = target.dataset.pageTarget;
    if (pageTarget === "overview" || pageTarget === "orchestration") {
      event.preventDefault();
      event.stopPropagation();
      activatePage(pageTarget).catch(() => {});
    }
  });
}

function bindExecutionMonitorDrawerEvents() {
  if (elements.executionMonitorDrawerClose) {
    elements.executionMonitorDrawerClose.addEventListener("click", () => {
      closeDrawers();
    });
  }
}

function bindManualReviewDrawerEvents() {
  if (elements.manualReviewDrawerClose) {
    elements.manualReviewDrawerClose.addEventListener("click", () => {
      closeDrawers();
    });
  }
  const actionButtons = Array.isArray(elements.manualReviewDrawerActionButtons)
    ? elements.manualReviewDrawerActionButtons
    : [];
  for (const button of actionButtons) {
    button.addEventListener("click", () => {
      const action = button.dataset.manualReviewAction;
      if (!action) {
        return;
      }
      submitManualReviewAction(action).catch(() => {});
    });
  }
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
  if (!config?.enabled) {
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

function updateSettingsPermissionSummary(config) {
  if (elements.settingsEnabledStatus) {
    const enabledText = config?.enabled ? "已启用" : "未启用";
    elements.settingsEnabledStatus.textContent = enabledText;
    setTone(elements.settingsEnabledStatus, config?.enabled ? "positive" : "muted");
  }
  if (elements.settingsAccessScope) {
    const accessScope = config?.enabled
      ? (config?.connection_status === "ok" ? "读写（可同步）" : "读写（待校验）")
      : "只读（未启用）";
    elements.settingsAccessScope.textContent = accessScope;
    setTone(
      elements.settingsAccessScope,
      config?.enabled ? (config?.connection_status === "ok" ? "positive" : "warning") : "muted",
    );
  }
}

function renderLegacySettingsOrderSummary(order, options = {}) {
  const {
    fallbackNote = "-",
    forceNote = null,
  } = options;
  if (elements.settingsOrderStatus) {
    const orderStatus = order ? formatExecutionStatusLabel(order.order_status, "处理中") : "未提交";
    elements.settingsOrderStatus.textContent = orderStatus;
    setTone(elements.settingsOrderStatus, getLifecycleTone(order?.order_status));
  }
  if (elements.settingsOrderDetail) {
    elements.settingsOrderDetail.textContent = buildSimulatorOrderDetail(order);
  }
  if (elements.settingsOrderFill) {
    elements.settingsOrderFill.textContent = buildSimulatorFillDetail(order);
  }
  if (elements.settingsOrderSubmitted) {
    elements.settingsOrderSubmitted.textContent = order?.submitted_at
      ? `提交时间：${formatDateTime(order.submitted_at, { withSeconds: true })}`
      : "提交时间：-";
  }
  if (elements.settingsOrderNote) {
    const defaultNote = order?.note
      ? order.note
      : state.selectedEventId
        ? "当前展示的是所选事件的最新外部委托。"
        : "当前未选择事件，暂无最新委托摘要。";
    elements.settingsOrderNote.textContent = order?.quote_validation_status === "warning_only" && order?.quote_warning
      ? `${defaultNote}（${order.quote_warning}）`
      : defaultNote;
    if (typeof forceNote === "string") {
      elements.settingsOrderNote.textContent = forceNote;
      return;
    }
    if (!order && fallbackNote && fallbackNote !== "-") {
      elements.settingsOrderNote.textContent = fallbackNote;
    }
  }
}

function resolveConnectionLogByIndex(index) {
  if (!Number.isInteger(index) || index < 0) {
    return null;
  }
  return state.simulatorConnectionLogs[index] || null;
}

function ensureSettingsConnectionLogSelection() {
  if (!Array.isArray(state.simulatorConnectionLogs) || !state.simulatorConnectionLogs.length) {
    state.selectedSimulatorConnectionLogIndex = null;
    state.selectedSimulatorConnectionLogKey = null;
    return;
  }

  let resolvedIndex = -1;
  const selectedKey = state.selectedSimulatorConnectionLogKey;
  if (selectedKey) {
    resolvedIndex = findConnectionLogIndexByKey(
      state.simulatorConnectionLogs,
      selectedKey,
    );
  }

  if (resolvedIndex < 0 && !selectedKey && Number.isInteger(state.selectedSimulatorConnectionLogIndex)) {
    const fallbackByIndex = resolveConnectionLogByIndex(state.selectedSimulatorConnectionLogIndex);
    const fallbackKey = fallbackByIndex ? buildConnectionLogStableKey(fallbackByIndex) : null;
    if (fallbackKey) {
      resolvedIndex = findConnectionLogIndexByKey(state.simulatorConnectionLogs, fallbackKey);
    }
  }

  if (resolvedIndex < 0) {
    resolvedIndex = findPreferredConnectionLogIndex(state.simulatorConnectionLogs);
  }

  if (resolvedIndex >= 0) {
    state.selectedSimulatorConnectionLogIndex = resolvedIndex;
    state.selectedSimulatorConnectionLogKey = buildConnectionLogStableKey(
      state.simulatorConnectionLogs[resolvedIndex],
    );
    return;
  }

  state.selectedSimulatorConnectionLogIndex = null;
  state.selectedSimulatorConnectionLogKey = null;
}

function renderSettingsLogDrawerContent(log) {
  if (elements.settingsLogDrawerTitle) {
    elements.settingsLogDrawerTitle.textContent = "连接日志详情";
  }
  if (elements.settingsLogDrawerStatus) {
    const statusLabel = log ? formatConnectionLogStatusLabel(log.status) : "无可用日志";
    elements.settingsLogDrawerStatus.textContent = statusLabel;
    setTone(elements.settingsLogDrawerStatus, log ? getLifecycleTone(log.status) : "muted");
  }
  if (elements.settingsLogDrawerCreatedAt) {
    elements.settingsLogDrawerCreatedAt.textContent = log?.created_at
      ? `时间：${formatDateTime(log.created_at, { withSeconds: true })}`
      : "时间：-";
  }
  if (elements.settingsLogDrawerProvider) {
    elements.settingsLogDrawerProvider.textContent = log?.provider || "-";
  }
  if (elements.settingsLogDrawerAccountId) {
    elements.settingsLogDrawerAccountId.textContent = log?.account_id || "-";
  }
  if (elements.settingsLogDrawerAction) {
    elements.settingsLogDrawerAction.textContent = formatConnectionLogActionLabel(log?.action);
  }
  if (elements.settingsLogDrawerMessage) {
    elements.settingsLogDrawerMessage.textContent = log?.message || "暂无消息。";
  }
}

function setSelectedConnectionLogIndex(index) {
  ensureSettingsConnectionLogSelection();
  const log = resolveConnectionLogByIndex(index);
  if (!log) {
    state.selectedSimulatorConnectionLogIndex = null;
    state.selectedSimulatorConnectionLogKey = null;
    renderConnectionLogsTable(state.simulatorConnectionLogs);
    return null;
  }
  state.selectedSimulatorConnectionLogIndex = index;
  state.selectedSimulatorConnectionLogKey = buildConnectionLogStableKey(log);
  renderConnectionLogsTable(state.simulatorConnectionLogs);
  return log;
}

function openSettingsLogDrawerByIndex(index) {
  const log = setSelectedConnectionLogIndex(index);
  renderSettingsLogDrawerContent(log);
  openDrawer("settingsLog", {
    source: "settings-page",
    connectionLogIndex: log ? state.selectedSimulatorConnectionLogIndex : null,
  });
}

function openPreferredSettingsLogDrawer() {
  const logs = state.simulatorConnectionLogs;
  const preferredIndex = findPreferredConnectionLogIndex(logs);
  if (preferredIndex >= 0) {
    openSettingsLogDrawerByIndex(preferredIndex);
    return;
  }
  state.selectedSimulatorConnectionLogIndex = null;
  state.selectedSimulatorConnectionLogKey = null;
  renderConnectionLogsTable(logs);
  renderSettingsLogDrawerContent(null);
  openDrawer("settingsLog", {
    source: "settings-page",
    connectionLogIndex: null,
  });
}

function updateSettingsPageConnectionLogSelection() {
  ensureSettingsConnectionLogSelection();

  if (state.drawer.active === "settingsLog") {
    renderSettingsLogDrawerContent(getSelectedConnectionLogItem());
  }
}

function bindSettingsPageEvents() {
  if (elements.pageSettings) {
    elements.pageSettings.addEventListener("click", (event) => {
      const row =
        event.target instanceof Element
          ? event.target.closest("[data-connection-log-index]")
          : null;
      if (row) {
        event.preventDefault();
        event.stopPropagation();
        openSettingsLogDrawerByIndex(Number(row.dataset.connectionLogIndex));
        return;
      }

      const detailButton =
        event.target instanceof Element
          ? event.target.closest("#settings-log-detail-button")
          : null;
      if (detailButton) {
        event.preventDefault();
        event.stopPropagation();
        openPreferredSettingsLogDrawer();
      }
    });

    elements.pageSettings.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") {
        return;
      }
      const row =
        event.target instanceof Element
          ? event.target.closest("[data-connection-log-index]")
          : null;
      if (!row) {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      openSettingsLogDrawerByIndex(Number(row.dataset.connectionLogIndex));
    });
  }

  if (elements.settingsLogDrawerClose) {
    elements.settingsLogDrawerClose.addEventListener("click", () => {
      closeDrawers();
    });
  }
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

  elements.overviewSimulatorKpiStatus.textContent = connectionStatus;
  elements.overviewSimulatorKpiEquity.textContent = formatCurrency(account?.total_equity);
  elements.overviewSimulatorKpiMeta.textContent = routeLine;
  elements.orchestrationSimulatorRouteLine.textContent = routeLine;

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
  updateSettingsPermissionSummary(config);

  elements.settingsTotalEquity.textContent = formatCurrency(account?.total_equity);
  elements.settingsAvailableCash.textContent = formatCurrency(account?.available_cash);
  elements.settingsMarketValue.textContent = formatCurrency(account?.market_value);
  elements.settingsPositionCount.textContent =
    account?.position_count == null ? "-" : `${account.position_count} 只`;
  elements.settingsLastSync.textContent = account?.synced_at
    ? `最近同步：${formatDateTime(account.synced_at, { withSeconds: true })}`
    : "最近同步：-";
  elements.settingsAccountNote.textContent = account?.note || "暂无账户附注。";

  renderLegacySettingsOrderSummary(order);

  setTone(elements.overviewSimulatorKpiStatus, connectionTone);
  setTone(elements.overviewSimulatorKpiEquity, getSignedTone(account?.total_equity));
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
    clearDetailLoadingState();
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
    clearDetailLoadingState();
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
  await refreshCurrentPageData();
}

function showError(message) {
  const safeMessage = escapeHtml(message || "发生未知错误");
  elements.eventsTableBody.innerHTML = `<tr><td colspan="4" class="empty-row">${safeMessage}</td></tr>`;
  elements.detailEmpty.classList.remove("hidden");
  elements.detailContent.classList.add("hidden");
  elements.detailEmpty.textContent = message || "编排详情数据载入异常";
  state.systemHealthy = false;
  renderSystemStatus();
  setPanelLoading(elements.orchestrationContextCard, false);
  setPanelLoading(elements.orchestrationDetailContent, false);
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
  refreshCurrentPageData().catch(() => {});
});
function handleEventsTableInteraction(event) {
  const target = event.target instanceof Element ? event.target.closest("[data-event-id]") : null;
  if (!target) {
    return;
  }
  handleEventSelectionRequest(Number(target.dataset.eventId));
}

function handleMainPageEntryNavigation(event) {
  const target = event.target instanceof Element ? event.target.closest("[data-page-target]") : null;
  if (!target) {
    return;
  }
  handlePageSwitchRequest(target.dataset.pageTarget);
}

if (elements.eventsTableBody) {
  elements.eventsTableBody.addEventListener("click", handleEventsTableInteraction);
  elements.eventsTableBody.addEventListener("pointerup", handleEventsTableInteraction);
}
if (elements.historicalEvalTableBody) {
  elements.historicalEvalTableBody.addEventListener("click", handleHistoricalEvalTableInteraction);
  elements.historicalEvalTableBody.addEventListener("pointerup", handleHistoricalEvalTableInteraction);
}
if (elements.filterForm) {
  elements.filterForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await loadOrchestrationPage();
      if (state.currentPage !== "orchestration") {
        showPage("orchestration");
      }
      state.lastRefreshAt = new Date();
      renderSystemStatus();
    } catch (error) {
      degradeContextChain(error.message);
    }
  });
}
if (elements.historicalEvalFilterForm) {
  elements.historicalEvalFilterForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      validateHistoricalEvalRange();
      await loadHistoricalEvalPage();
      if (state.currentPage !== "historical-eval") {
        showPage("historical-eval");
      }
      state.lastRefreshAt = new Date();
      renderSystemStatus();
    } catch (error) {
      renderHistoricalEvalSummary(null, {
        errorMessage: error?.message || "历史回溯筛选失败。",
      });
      renderHistoricalEvalEventsTable([], {
        errorMessage: error?.message || "历史回溯筛选失败。",
      });
      clearHistoricalEvalDetail();
    }
  });
}
if (elements.simulatorConfigForm) {
  elements.simulatorConfigForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    await saveSimulatorConfig();
  });
}
if (elements.historicalEvalRefreshButton) {
  elements.historicalEvalRefreshButton.addEventListener("click", () => {
    loadHistoricalEvalPageSafe().catch(() => {});
  });
}

for (const button of elements.pageTabs) {
  button.addEventListener("click", () => {
    handlePageSwitchRequest(button.dataset.pageTarget);
  });
}

for (const pageEntryContainer of [
  elements.pageOverview,
  elements.pageStrategies,
  elements.pageOrchestration,
  elements.pageHistoricalEval,
  elements.pageSettings,
  document.getElementById("page-simulator-console"),
]) {
  if (!pageEntryContainer) {
    continue;
  }
  pageEntryContainer.addEventListener("click", handleMainPageEntryNavigation);
}

/* Sidebar navigation click delegation */
const sidebarEl = document.getElementById("app-sidebar");
if (sidebarEl) {
  sidebarEl.addEventListener("click", handleMainPageEntryNavigation);
}

if (elements.simulatorOpenSettings) {
  elements.simulatorOpenSettings.addEventListener("click", () => {
    handlePageSwitchRequest("settings");
  });
}

if (elements.simulatorBaseUrl) {
  elements.simulatorBaseUrl.addEventListener("input", () => {
    state.simulatorBaseUrlTouched = true;
    markSimulatorConfigDirty();
    toggleSimulatorButtons(false);
  });
}

if (elements.simulatorEnabled) {
  elements.simulatorEnabled.addEventListener("change", () => {
    markSimulatorConfigDirty();
    if (!elements.simulatorBaseUrl.value.trim()) {
      elements.simulatorBaseUrl.value = DEFAULT_SIMULATOR_BASE_URL;
    }
    toggleSimulatorButtons(false);
  });
}

if (elements.simulatorAccountId) {
  elements.simulatorAccountId.addEventListener("input", () => {
    markSimulatorConfigDirty();
    toggleSimulatorButtons(false);
  });
}

if (elements.simulatorApiToken) {
  elements.simulatorApiToken.addEventListener("input", () => {
    markSimulatorConfigDirty();
    toggleSimulatorButtons(false);
  });
}

if (elements.manualReviewDrawer) {
  elements.manualReviewDrawer.addEventListener("click", (event) => {
    if (event.target === elements.manualReviewDrawer) {
      closeDrawers();
    }
  });
}
if (elements.executionMonitorDrawer) {
  elements.executionMonitorDrawer.addEventListener("click", (event) => {
    if (event.target === elements.executionMonitorDrawer) {
      closeDrawers();
    }
  });
}
if (elements.settingsLogDrawer) {
  elements.settingsLogDrawer.addEventListener("click", (event) => {
    if (event.target === elements.settingsLogDrawer) {
      closeDrawers();
    }
  });
}

bindManualReviewListEvents();
bindManualReviewDrawerEvents();
bindSettingsPageEvents();
bindExecutionMonitorPageEvents();
bindExecutionMonitorDrawerEvents();
if (elements.manualReviewRefreshButton) {
  elements.manualReviewRefreshButton.addEventListener("click", () => {
    loadManualReviewPage().catch(() => {});
  });
}

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && state.drawer.active) {
    closeDrawers();
  }
});

/* ═══ Strategy Management: data loading + rendering ═══ */

const EVENT_TYPE_LABELS = {
  book_flicker: "盘口闪断",
  imbalance_spike: "委托失衡放大",
  trade_intensity_spike: "成交强度异动",
  northbound_flow: "北向资金异动",
  announcement_event: "公告事件驱动",
  dragon_tiger: "龙虎榜异动",
};

const POLICY_LABELS = {
  ALLOW: "放行跟随",
  DEFER: "延迟观察",
  THROTTLE: "限流执行",
  BLOCK: "禁入锁定",
};

function getStrategyEventSourceLabel(eventType) {
  if (eventType?.startsWith("book_flicker") || eventType?.startsWith("imbalance_spike")) return "盘口微观";
  if (eventType?.startsWith("trade_intensity")) return "日内成交";
  if (eventType?.includes("northbound")) return "北向资金";
  if (eventType?.includes("announcement")) return "公告事件";
  if (eventType?.includes("dragon")) return "龙虎榜";
  return "多源综合";
}

function renderStrategyCards(specs) {
  const grid = document.getElementById("strategy-cards-grid");
  if (!grid) return;

  if (!specs || specs.length === 0) {
    grid.innerHTML = `<div class="empty-state">暂无已注册策略。请先执行种子初始化（POST /api/strategy/seed-builtin）。</div>`;
    return;
  }

  grid.innerHTML = specs.map((spec) => {
    const category = spec.category || "income";
    const isAvoid = category === "avoid";
    const typeBadgeClass = isAvoid ? "strategy-type-badge--avoid" : "strategy-type-badge--income";
    const typeLabel = isAvoid ? "Avoid" : "Income";
    const statusClass = spec.enabled ? "strategy-status--active" : "strategy-status--inactive";
    const statusLabel = spec.enabled ? "启用中" : "已停用";
    const readiness = spec.environment?.runtime_readiness || "unknown";
    const readinessLabel = readiness === "ready" ? "就绪" : readiness === "stub" ? "接口预留" : readiness;

    const eventTypeLabel = EVENT_TYPE_LABELS[spec.event_type_code] || spec.event_type_code || "-";
    const policyLabel = POLICY_LABELS[spec.policy_hint] || spec.policy_hint || "-";
    const eventSource = getStrategyEventSourceLabel(spec.event_type_code);
    const family = escapeHtml(spec.strategy_family || "-");
    const template = escapeHtml(spec.strategy_template || "-");

    const maxPos = spec.capabilities?.trading_constraints?.max_target_position_pct;
    const maxPosLabel = maxPos != null ? `${(maxPos * 100).toFixed(0)}%` : "-";
    const orderTypes = spec.capabilities?.allowed_order_types?.join(", ") || "-";
    const delayMin = spec.capabilities?.entry_style_constraints?.delay_minutes;
    const delayLabel = delayMin != null ? `${delayMin} 分钟` : "-";
    const priority = spec.governance?.strategy_priority ?? "-";

    return `
      <article class="panel strategy-card" data-strategy-type="${escapeHtml(category)}" data-strategy-code="${escapeHtml(spec.code)}">
        <div class="strategy-card-header">
          <span class="strategy-type-badge ${typeBadgeClass}">${typeLabel}</span>
          <div class="strategy-card-badges">
            <span class="strategy-status-badge ${statusClass}">${statusLabel}</span>
            ${readiness === "stub" ? '<span class="strategy-status-badge strategy-status--stub">接口预留</span>' : ""}
          </div>
        </div>
        <h4 class="strategy-card-title">${escapeHtml(spec.name)}</h4>
        ${spec.core_factor ? `<div class="strategy-core-factor-badges">${spec.core_factor.split(",").map(f => `<span class="strategy-core-factor-pill">${escapeHtml(f.trim())}</span>`).join("")}</div>` : ""}
        <p class="strategy-card-desc">${escapeHtml(spec.description || "")}</p>
        <div class="strategy-card-meta">
          <span>事件类型：<strong>${escapeHtml(eventTypeLabel)}</strong></span>
          <span>策略族：<strong>${family}</strong></span>
          <span>事件源：${escapeHtml(eventSource)}</span>
        </div>
        <details class="strategy-card-details">
          <summary>查看详情 ▸</summary>
          <div class="strategy-detail-body">
            <div class="strategy-kv"><span>策略编码</span><code>${escapeHtml(spec.code)}</code></div>
            <div class="strategy-kv"><span>策略模板</span><span>${template}</span></div>
            <div class="strategy-kv"><span>策略动作</span><span>${escapeHtml(policyLabel)}</span></div>
            <div class="strategy-kv"><span>最大仓位</span><span>${maxPosLabel}</span></div>
            <div class="strategy-kv"><span>入场延迟</span><span>${delayLabel}</span></div>
            <div class="strategy-kv"><span>委托类型</span><span>${orderTypes}</span></div>
            <div class="strategy-kv"><span>策略优先级</span><span>${priority}</span></div>
            <div class="strategy-kv"><span>运行就绪</span><span>${escapeHtml(readinessLabel)}</span></div>
            <div class="strategy-kv"><span>创建时间</span><span>${spec.created_at ? formatDateTime(spec.created_at) : "-"}</span></div>
            <div class="strategy-card-actions">
              <button type="button" class="secondary-button" data-strategy-detail="${escapeHtml(spec.code)}">查看详情</button>
              ${!spec.is_builtin ? `<button type="button" class="secondary-button strategy-edit-btn" data-strategy-edit="${escapeHtml(spec.code)}">编辑</button>` : ""}
              ${!spec.is_builtin ? `<button type="button" class="secondary-button strategy-delete-btn" data-strategy-delete="${escapeHtml(spec.code)}">删除</button>` : ""}
            </div>
          </div>
        </details>
        <button type="button" class="primary-button strategy-trigger-trade-btn" data-strategy-trigger-trade="${escapeHtml(spec.code)}">触发模拟交易</button>
      </article>
    `;
  }).join("");
}

async function loadStrategiesPage() {
  const grid = document.getElementById("strategy-cards-grid");
  if (!grid) return;

  grid.innerHTML = `<div class="empty-state">加载策略列表中…</div>`;

  try {
    const response = await fetch("/api/strategy/specs");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    renderStrategyCards(data.items || []);
  } catch (error) {
    grid.innerHTML = `<div class="empty-state" style="color:var(--md-error)">策略列表加载失败：${escapeHtml(error.message)}</div>`;
  }
}

/* ═══ Strategy Management: filter tabs + create button ═══ */
(function bindStrategyPageEvents() {
  const filterBar = document.querySelector(".strategy-filter-tabs");
  if (filterBar) {
    filterBar.addEventListener("click", (e) => {
      const tab = e.target.closest(".strategy-tab");
      if (!tab) return;
      filterBar.querySelectorAll(".strategy-tab").forEach((t) => t.classList.remove("is-active"));
      tab.classList.add("is-active");
      const filter = tab.dataset.strategyFilter;
      document.querySelectorAll(".strategy-card").forEach((card) => {
        if (filter === "all") {
          card.style.display = "";
        } else {
          card.style.display = card.dataset.strategyType === filter ? "" : "none";
        }
      });
    });
  }
  const createBtn = document.getElementById("btn-create-strategy");
  if (createBtn) {
    createBtn.addEventListener("click", () => openStrategyDialog());
  }
})();

/* ═══ Strategy Dialog: create / edit ═══ */
const strategyDialog = {
  el: document.getElementById("strategy-dialog"),
  form: document.getElementById("strategy-dialog-form"),
  title: document.getElementById("strategy-dialog-title"),
  closeBtn: document.getElementById("strategy-dialog-close"),
  prevBtn: document.getElementById("strategy-dialog-prev"),
  nextBtn: document.getElementById("strategy-dialog-next"),
  submitBtn: document.getElementById("strategy-dialog-submit"),
  errorEl: document.getElementById("strategy-dialog-error"),
  confirmDetails: document.getElementById("strategy-confirm-details"),
  stepsIndicator: document.getElementById("strategy-steps-indicator"),
  currentStep: 1,
  totalSteps: 4,
  editMode: false,
  editKey: null,
};

function openStrategyDialog(editSpec) {
  if (!strategyDialog.el) return;
  strategyDialog.editMode = Boolean(editSpec);
  strategyDialog.editKey = editSpec?.code || null;
  strategyDialog.title.textContent = editSpec ? `编辑策略：${editSpec.name}` : "创建新策略";
  strategyDialog.form.reset();
  if (editSpec) {
    document.getElementById("strategy-field-name").value = editSpec.name || "";
    document.getElementById("strategy-field-code").value = editSpec.code || "";
    document.getElementById("strategy-field-code").readOnly = true;
    document.getElementById("strategy-field-category").value = editSpec.category || "";
    document.getElementById("strategy-field-description").value = editSpec.description || "";
    document.getElementById("strategy-field-event-type").value = editSpec.event_type_code || "";
    document.getElementById("strategy-field-policy").value = editSpec.policy_hint || "";
    document.getElementById("strategy-field-family").value = editSpec.strategy_family || "";
    document.getElementById("strategy-field-template").value = editSpec.strategy_template || "";
    document.getElementById("strategy-field-core-factor").value = editSpec.core_factor || "";
    const maxPos = editSpec.capabilities?.trading_constraints?.max_target_position_pct;
    if (maxPos != null) document.getElementById("strategy-field-max-position").value = maxPos;
    const delay = editSpec.capabilities?.entry_style_constraints?.delay_minutes;
    if (delay != null) document.getElementById("strategy-field-delay").value = delay;
    const orderTypes = editSpec.capabilities?.allowed_order_types;
    if (orderTypes?.length) document.getElementById("strategy-field-order-types").value = orderTypes.join(",");
    const priority = editSpec.governance?.strategy_priority;
    if (priority != null) document.getElementById("strategy-field-priority").value = priority;
  } else {
    document.getElementById("strategy-field-code").readOnly = false;
  }
  setDialogStep(1);
  strategyDialog.errorEl.style.display = "none";
  strategyDialog.el.showModal();
}

function setDialogStep(step) {
  strategyDialog.currentStep = step;
  document.querySelectorAll(".strategy-dialog-step").forEach((fs) => {
    fs.classList.toggle("hidden", Number(fs.dataset.step) !== step);
  });
  strategyDialog.stepsIndicator.querySelectorAll(".step-dot").forEach((dot) => {
    dot.classList.toggle("is-active", Number(dot.dataset.step) === step);
    dot.classList.toggle("is-done", Number(dot.dataset.step) < step);
  });
  strategyDialog.prevBtn.disabled = step === 1;
  strategyDialog.nextBtn.classList.toggle("hidden", step === strategyDialog.totalSteps);
  strategyDialog.submitBtn.classList.toggle("hidden", step !== strategyDialog.totalSteps);
  if (step === strategyDialog.totalSteps) renderStrategyConfirmation();
}

function renderStrategyConfirmation() {
  const f = strategyDialog.form;
  const categoryLabel = f.category.value === "avoid" ? "Avoid（规避型）" : "Income（获利型）";
  const eventLabel = f.event_type_code.selectedOptions?.[0]?.textContent || f.event_type_code.value;
  const policyLabel = f.policy_hint.selectedOptions?.[0]?.textContent || f.policy_hint.value;
  const items = [
    { label: "策略名称", value: f.name.value },
    { label: "策略编码", value: f.code.value },
    { label: "策略类型", value: categoryLabel },
    { label: "事件类型", value: eventLabel },
    { label: "策略动作", value: policyLabel },
    { label: "策略族", value: f.strategy_family.value },
    { label: "策略模板", value: f.strategy_template.value },
    { label: "核心因子", value: f.core_factor.value || "-" },
    { label: "最大仓位", value: f.max_target_position_pct.value || "-" },
    { label: "入场延迟", value: f.delay_minutes.value ? `${f.delay_minutes.value} 分钟` : "-" },
    { label: "策略优先级", value: f.strategy_priority.value },
  ];
  strategyDialog.confirmDetails.innerHTML = items
    .map((i) => `<div class="orchestration-kv-row"><span>${escapeHtml(i.label)}</span><strong>${escapeHtml(i.value)}</strong></div>`)
    .join("");
}

function validateDialogStep(step) {
  const fieldset = document.querySelector(`.strategy-dialog-step[data-step="${step}"]`);
  if (!fieldset) return true;
  const inputs = fieldset.querySelectorAll("input[required], select[required], textarea[required]");
  for (const input of inputs) {
    if (!input.value.trim()) {
      input.focus();
      return false;
    }
  }
  return true;
}

function buildStrategyPayload() {
  const f = strategyDialog.form;
  const orderTypesRaw = f.allowed_order_types.value.trim();
  const orderTypes = orderTypesRaw ? orderTypesRaw.split(",").map((s) => s.trim()).filter(Boolean) : ["limit"];
  const maxPos = f.max_target_position_pct.value ? parseFloat(f.max_target_position_pct.value) : 0.1;
  const delay = f.delay_minutes.value ? parseInt(f.delay_minutes.value, 10) : 0;
  const priority = f.strategy_priority.value ? parseInt(f.strategy_priority.value, 10) : 100;
  return {
    code: f.code.value.trim(),
    name: f.name.value.trim(),
    category: f.category.value,
    event_type_code: f.event_type_code.value,
    policy_hint: f.policy_hint.value,
    strategy_family: f.strategy_family.value.trim(),
    strategy_template: f.strategy_template.value.trim(),
    description: f.description.value.trim() || null,
    core_factor: f.core_factor.value.trim() || null,
    enabled: true,
    is_builtin: false,
    capabilities: {
      trading_constraints: { max_target_position_pct: maxPos },
      allowed_order_types: orderTypes,
      entry_style_constraints: { delay_minutes: delay },
      symbol_trading_restrictions: {},
      execution_mode_override: {},
    },
    governance: {
      strategy_priority: priority,
      guard_priority: 100,
      conflict_resolution_policy: "highest_priority_wins",
    },
    environment: {
      runtime_readiness: "ready",
      market_regime_tags: [],
      preferred_environment: [],
      forbidden_environment: [],
    },
  };
}

async function submitStrategyDialog() {
  strategyDialog.submitBtn.disabled = true;
  strategyDialog.submitBtn.textContent = "提交中…";
  strategyDialog.errorEl.style.display = "none";
  try {
    if (strategyDialog.editMode && strategyDialog.editKey) {
      const payload = buildStrategyUpdatePayload();
      const response = await fetch(`/api/strategy/specs/${encodeURIComponent(strategyDialog.editKey)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${response.status}`);
      }
    } else {
      const payload = buildStrategyPayload();
      const response = await fetch("/api/strategy/specs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        throw new Error(err.detail || `HTTP ${response.status}`);
      }
    }
    strategyDialog.el.close();
    await loadStrategiesPage();
  } catch (error) {
    strategyDialog.errorEl.textContent = `提交失败：${error.message}`;
    strategyDialog.errorEl.style.display = "";
  } finally {
    strategyDialog.submitBtn.disabled = false;
    strategyDialog.submitBtn.textContent = "提交策略";
  }
}

function buildStrategyUpdatePayload() {
  const f = strategyDialog.form;
  const maxPos = f.max_target_position_pct.value ? parseFloat(f.max_target_position_pct.value) : undefined;
  return {
    name: f.name.value.trim() || undefined,
    description: f.description.value.trim() || undefined,
    category: f.category.value || undefined,
    event_type_code: f.event_type_code.value || undefined,
    policy_hint: f.policy_hint.value || undefined,
    strategy_family: f.strategy_family.value.trim() || undefined,
    strategy_template: f.strategy_template.value.trim() || undefined,
    enabled: true,
    trading_constraints: maxPos != null ? { max_target_position_pct: maxPos } : undefined,
  };
}

async function deleteStrategy(code) {
  if (!confirm(`确定要删除策略「${code}」吗？此操作不可撤销。`)) return;
  try {
    const resp = await fetch(`/api/strategy/specs/${encodeURIComponent(code)}`, { method: "DELETE" });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${resp.status}`);
    }
    if (window._toast) window._toast.show("策略已删除", "success");
    await loadStrategiesPage();
  } catch (error) {
    if (window._toast) window._toast.show(`删除失败：${error.message}`, "error");
  }
}

if (strategyDialog.el) {
  strategyDialog.closeBtn?.addEventListener("click", () => strategyDialog.el.close());
  strategyDialog.prevBtn?.addEventListener("click", () => {
    if (strategyDialog.currentStep > 1) setDialogStep(strategyDialog.currentStep - 1);
  });
  strategyDialog.nextBtn?.addEventListener("click", () => {
    if (validateDialogStep(strategyDialog.currentStep) && strategyDialog.currentStep < strategyDialog.totalSteps) {
      setDialogStep(strategyDialog.currentStep + 1);
    }
  });
  strategyDialog.form?.addEventListener("submit", (e) => {
    e.preventDefault();
    submitStrategyDialog();
  });
  strategyDialog.el.addEventListener("click", (e) => {
    if (e.target === strategyDialog.el) strategyDialog.el.close();
  });
}

/* ═══ Strategy card edit / delete / detail button binding ═══ */
document.addEventListener("click", async (e) => {
  const editBtn = e.target.closest("[data-strategy-edit]");
  if (editBtn) {
    const code = editBtn.dataset.strategyEdit;
    if (!code) return;
    try {
      const resp = await fetch(`/api/strategy/specs/${encodeURIComponent(code)}`);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const detail = await resp.json();
      openStrategyDialog(detail.spec);
    } catch (err) {
      if (window._toast) window._toast.show(`加载策略详情失败：${err.message}`, "error");
    }
    return;
  }

  const deleteBtn = e.target.closest("[data-strategy-delete]");
  if (deleteBtn) {
    const code = deleteBtn.dataset.strategyDelete;
    if (code) deleteStrategy(code);
    return;
  }

  const detailBtn = e.target.closest("[data-strategy-detail]");
  if (detailBtn) {
    const code = detailBtn.dataset.strategyDetail;
    if (code) openStrategyDetailDrawer(code);
    return;
  }
});

/* ═══ Strategy Detail Drawer ═══ */
async function openStrategyDetailDrawer(code) {
  let drawer = document.getElementById("strategy-detail-drawer");
  if (!drawer) {
    drawer = document.createElement("aside");
    drawer.id = "strategy-detail-drawer";
    drawer.className = "drawer";
    drawer.innerHTML = `
      <div class="drawer-header">
        <h3 class="drawer-title">策略详情</h3>
        <button type="button" class="drawer-close-btn" id="strategy-detail-drawer-close">&times;</button>
      </div>
      <div class="drawer-body" id="strategy-detail-drawer-body">
        <div class="empty-state">加载中…</div>
      </div>`;
    document.body.appendChild(drawer);
    drawer.querySelector("#strategy-detail-drawer-close").addEventListener("click", () => {
      drawer.classList.remove("is-open");
    });
  }
  const body = drawer.querySelector("#strategy-detail-drawer-body");
  body.innerHTML = `<div class="empty-state">加载中…</div>`;
  drawer.classList.add("is-open");

  try {
    const resp = await fetch(`/api/strategy/specs/${encodeURIComponent(code)}`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const detail = await resp.json();
    const spec = detail.spec;
    const versions = detail.versions || [];

    const coreFactor = spec.core_factor
      ? spec.core_factor.split(",").map(f => `<span class="strategy-core-factor-pill">${escapeHtml(f.trim())}</span>`).join("")
      : "<span class='text-secondary'>—</span>";

    const versionRows = versions.length
      ? versions.map(v => `
          <div class="strategy-kv">
            <span>v${v.version_no} (${escapeHtml(v.version_code)})</span>
            <span>${v.is_active ? "✅ 活跃" : v.enabled ? "启用" : "停用"} · ${v.created_at ? formatDateTime(v.created_at) : "-"}</span>
          </div>`).join("")
      : "<div class='text-secondary'>暂无版本</div>";

    const activeVersion = versions.find(v => v.is_active);
    const compilerPayload = activeVersion?.compiler_payload;
    const paramSection = compilerPayload && Object.keys(compilerPayload).length
      ? Object.entries(compilerPayload).map(([k, v]) => `
          <div class="strategy-kv"><span>${escapeHtml(k)}</span><code>${escapeHtml(JSON.stringify(v))}</code></div>`).join("")
      : "<div class='text-secondary'>暂无参数配置</div>";

    const dataReqs = detail.data_requirements || [];
    const dataReqSection = dataReqs.length
      ? dataReqs.map(r => `<div class="strategy-kv"><span>${escapeHtml(r.requirement_key)}</span><span>${escapeHtml(r.scope_level || "-")}</span></div>`).join("")
      : "<div class='text-secondary'>暂无数据需求</div>";

    body.innerHTML = `
      <section class="drawer-section">
        <h4>基本信息</h4>
        <div class="strategy-kv"><span>策略编码</span><code>${escapeHtml(spec.code)}</code></div>
        <div class="strategy-kv"><span>策略名称</span><span>${escapeHtml(spec.name)}</span></div>
        <div class="strategy-kv"><span>类型</span><span>${spec.category === "avoid" ? "Avoid（规避型）" : "Income（获利型）"}</span></div>
        <div class="strategy-kv"><span>核心因子</span><div class="strategy-core-factor-badges">${coreFactor}</div></div>
        <div class="strategy-kv"><span>状态</span><span>${spec.enabled ? "启用中" : "已停用"}</span></div>
        <div class="strategy-kv"><span>内置</span><span>${spec.is_builtin ? "是" : "否"}</span></div>
        <div class="strategy-kv"><span>创建时间</span><span>${spec.created_at ? formatDateTime(spec.created_at) : "-"}</span></div>
        <div class="strategy-kv"><span>更新时间</span><span>${spec.updated_at ? formatDateTime(spec.updated_at) : "-"}</span></div>
      </section>
      <section class="drawer-section">
        <h4>参数配置</h4>
        ${paramSection}
      </section>
      <section class="drawer-section">
        <h4>版本历史</h4>
        ${versionRows}
      </section>
      <section class="drawer-section">
        <h4>数据需求</h4>
        ${dataReqSection}
      </section>`;
  } catch (err) {
    body.innerHTML = `<div class="empty-state" style="color:var(--md-error)">加载失败：${escapeHtml(err.message)}</div>`;
  }
}

/* ═══ Strategy card trigger-trade button binding ═══ */
document.addEventListener("click", async (e) => {
  const triggerBtn = e.target.closest("[data-strategy-trigger-trade]");
  if (!triggerBtn) return;
  const code = triggerBtn.dataset.strategyTriggerTrade;
  if (!code) return;
  triggerBtn.disabled = true;
  triggerBtn.textContent = "提交中…";
  try {
    const resp = await fetch(`/api/strategy/specs/${encodeURIComponent(code)}/trigger-trade`, { method: "POST" });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const detail = data.detail || data;
      const msg = typeof detail === "object" ? (detail.message || JSON.stringify(detail)) : String(detail);
      throw new Error(msg);
    }
    if (window._toast) window._toast.show(data.message || "模拟交易已触发", "success");
    if (data.route === "manual") {
      // 跳转到模拟交易控制台
      if (typeof activatePage === "function") activatePage("simulator-console");
    }
  } catch (err) {
    if (window._toast) window._toast.show(`触发模拟交易失败：${err.message}`, "error");
  } finally {
    triggerBtn.disabled = false;
    triggerBtn.textContent = "触发模拟交易";
  }
});

/* ═══ Historical Eval: populate strategy selector ═══ */
async function populateHistoricalEvalStrategySelect() {
  const select = document.getElementById("historical-eval-strategy-select");
  if (!select) return;
  try {
    const resp = await fetch("/api/strategy/specs");
    if (!resp.ok) return;
    const data = await resp.json();
    const items = data.items || [];
    items.forEach((spec) => {
      const opt = document.createElement("option");
      opt.value = spec.code;
      opt.textContent = `${spec.name}（${spec.category === "avoid" ? "Avoid" : "Income"}）`;
      select.appendChild(opt);
    });
  } catch (_) { /* silent */ }
}

/* ═══ Hash-based routing for browser refresh state restore ═══ */
function syncHashToPage() {
  const hash = window.location.hash.replace(/^#\/?/, "");
  if (hash && hash !== state.currentPage) {
    activatePage(hash).catch(() => {});
  }
}
function updateHash(pageName) {
  if (pageName && window.location.hash !== `#${pageName}`) {
    history.replaceState(null, "", `#${pageName}`);
  }
}
const _origActivatePage = activatePage;
activatePage = async function(pageName) {
  updateHash(pageName);
  return _origActivatePage(pageName);
};
window.addEventListener("hashchange", syncHashToPage);

ensureRouteVisibility();
const _initialHash = window.location.hash.replace(/^#\/?/, "");
activatePage(_initialHash || state.currentPage).catch(() => {});

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}
