/**
 * Q Hunter v3.0 — Frontend Application
 * Modern Fin-SaaS SPA: Strategy Groups, Paper Trading
 */

// ═══════════════════════════════════════════════════════════
// State
// ═══════════════════════════════════════════════════════════
const state = {
	currentPage: "overview",
	strategies: [],
	strategyGroups: [],
	strategyGroupCandidateSummary: [],
	marketUniverseBaseSnapshot: null,
	sessions: [],
	systemConfig: null,
	// Wizard state
	wizardStep: 1,
	wizardDraft: null,
	wizardData: {
		name: "",
		description: "",
		selectedStrategies: [],
		memberWeights: {},
		memberParams: {},
		groupParams: {},
	},
	// Detail panels
	activeSessionId: null,
	sessionPollTimer: null,
	strategyGroupPollTimer: null,
	sessionMetricSnapshot: {},
	sessionRecordTab: "fills",
	activeSessionDetail: null,
	activeSessionPositions: [],
	activeSessionTrades: [],
	activeSessionTradesById: {},
	activeDecisionTradeId: null,
	// Snapshot drawer
	snapshotOpen: false,
	decisionDrawerOpen: false,
	decisionDrawerLastFocus: null,
	snapshotDrawerTemplate: "",
	// Comparison page (任务 #6 - B)
	comparisonSelectedSessionIds: [],
	comparisonIncludeClosed: false,
	comparisonNormalize: "relative",
	comparisonLastResponse: null,
	comparisonFetchTimer: null,
	comparisonSortKey: "cumulative_return",
	comparisonSortAsc: false,
};

// ═══════════════════════════════════════════════════════════
// UI State Persistence (per-tab; survives refresh)
// ═══════════════════════════════════════════════════════════
const UI_STATE_KEY = "qh_ui_state_v1";
const FILTER_ATTRS = [
	"data-filter",
	"data-group-filter",
	"data-session-filter",
];
const DETAIL_PANEL_IDS = new Set([
	"strategy-detail-panel",
	"group-detail-panel",
	"session-detail-panel",
]);

function loadUIState() {
	try {
		return JSON.parse(sessionStorage.getItem(UI_STATE_KEY) || "{}") || {};
	} catch {
		return {};
	}
}

function saveUIState(patch) {
	try {
		const cur = loadUIState();
		Object.assign(cur, patch);
		sessionStorage.setItem(UI_STATE_KEY, JSON.stringify(cur));
	} catch {}
}

function persistFilter(attr, value) {
	const cur = loadUIState();
	const filters = { ...(cur.filters || {}) };
	filters[attr] = value;
	saveUIState({ filters });
}

// ═══════════════════════════════════════════════════════════
// API Helpers
// ═══════════════════════════════════════════════════════════
const API = {
	async get(path) {
		const res = await fetch(`/api${path}`);
		if (!res.ok) throw new Error(`API ${path}: ${res.status}`);
		return res.json();
	},
	async post(path, body) {
		const res = await fetch(`/api${path}`, {
			method: "POST",
			headers: { "Content-Type": "application/json" },
			body: JSON.stringify(body),
		});
		if (!res.ok) {
			const text = await res.text();
			throw new Error(`API ${path}: ${res.status} ${text}`);
		}
		if (res.status === 204) return null;
		return res.json();
	},
	async put(path, body) {
		const res = await fetch(`/api${path}`, {
			method: "PUT",
			headers: { "Content-Type": "application/json" },
			body: JSON.stringify(body),
		});
		if (!res.ok) throw new Error(`API ${path}: ${res.status}`);
		if (res.status === 204) return null;
		return res.json();
	},
	async delete(path) {
		const res = await fetch(`/api${path}`, { method: "DELETE" });
		if (!res.ok && res.status !== 204)
			throw new Error(`API ${path}: ${res.status}`);
	},
};

// ═══════════════════════════════════════════════════════════
// Formatting Utilities
// ═══════════════════════════════════════════════════════════
function fmt(value, fallback = "-") {
	if (value == null || value === "") return fallback;
	return String(value);
}
function fmtPct(value, digits = 1) {
	if (value == null) return "-";
	return `${(Number(value) * 100).toFixed(digits)}%`;
}
function fmtCurrency(value) {
	if (value == null) return "-";
	return new Intl.NumberFormat("zh-CN", {
		style: "currency",
		currency: "CNY",
		minimumFractionDigits: 2,
		maximumFractionDigits: 2,
	}).format(Number(value));
}

function fmtDate(value) {
	if (!value) return "-";
	const d = new Date(value);
	if (isNaN(d.getTime())) return value;
	return d.toLocaleDateString("zh-CN");
}
function fmtDateTime(value) {
	if (!value) return "-";
	const d = new Date(value);
	if (isNaN(d.getTime())) return value;
	return d.toLocaleString("zh-CN");
}

function fmtNumber(value, digits = 2) {
	if (value == null) return "-";
	return Number(value).toFixed(digits);
}

function getGroupCandidateSummary(groupId) {
	return (
		state.strategyGroupCandidateSummary.find(
			(item) => item.group_id === groupId,
		) || null
	);
}

function getCandidateMetricLabel(key) {
	const labels = {
		base_coarse_count: "主板基础池",
		execution_candidate_count: "执行候选数",
		runtime_candidate_count: "运行池数量",
		held_symbol_count: "当前持仓数",
	};
	return labels[key] || key || "-";
}

function getCandidateMetricTitle(key) {
	const titles = {
		base_coarse_count:
			"通用硬过滤后的基础池数量，当前口径已收口到沪深主板并排除 ST。",
		execution_candidate_count:
			"叠加策略组执行预筛后的候选数量，用于说明该策略组当日的初筛规模。",
		runtime_candidate_count:
			"盘中实际监控的标的数量，等于策略初筛池与当前持仓合并后再按候选预算裁剪的结果。",
	};
	return titles[key] || "";
}

function getExecutionPrefilterStatusLabel(status) {
	const labels = {
		phase_a_liquidity_prefilter: "10日流动性预筛",
		selection_filters_only: "基础过滤降级",
		snapshot_missing: "快照缺失",
		hs300_index_pool: "沪深300候选池",
	};
	return labels[status] || status || "-";
}

function getSelectionFilterStatusLabel(status) {
	const labels = {
		selection_filters_ready: "筛选已生效",
		selection_filters_applied: "筛选已生效",
		selection_filters_contract_degraded: "字段契约降级",
		selection_filters_only: "基础筛选",
		snapshot_readonly: "快照只读",
		snapshot_readonly_stale: "历史快照只读",
		snapshot_missing_readonly: "快照缺失",
		snapshot_missing: "快照缺失",
		hs300_index_pool: "沪深300候选池",
	};
	return labels[status] || status || "-";
}

function getRuntimeModeLabel(mode) {
	const labels = {
		positions_plus_selection_filters: "当前持仓并入策略初筛池后去重",
	};
	return labels[mode] || mode || "-";
}

function getIntradayLoadStateLabel(state) {
	const labels = {
		closed: "正常",
		half_open: "探测恢复",
		open: "保护模式",
	};
	return labels[state] || state || "-";
}

function getIntradayDataLaneLabel(lane) {
	const labels = {
		minute_bars: "分钟线",
		sector_data: "板块数据",
		dragon_tiger: "龙虎榜",
		northbound: "北向资金",
		events: "公告事件",
		xueqiu_hot_stock: "雪球热股",
		new_entries: "新开仓",
	};
	return labels[lane] || lane || "-";
}

function getLatestSessionSortValue(session) {
	return new Date(
		session?.last_intraday_tick_at ||
			session?.updated_at ||
			session?.created_at ||
			0,
	).getTime();
}

function getActiveGroupSessions() {
	const latestByGroup = new Map();
	(state.sessions || []).forEach((session) => {
		if (session?.status !== "active" || session?.group_id == null) return;
		const existing = latestByGroup.get(session.group_id);
		if (
			!existing ||
			getLatestSessionSortValue(session) >= getLatestSessionSortValue(existing)
		) {
			latestByGroup.set(session.group_id, session);
		}
	});
	return Array.from(latestByGroup.values()).sort((a, b) =>
		String(a.group_name || a.group_id || "").localeCompare(
			String(b.group_name || b.group_id || ""),
			"zh-CN",
		),
	);
}

function renderPaperTradingCandidatePanel() {
	const panel = document.getElementById("pt-candidate-overview-panel");
	if (!panel) return;
	const base = state.marketUniverseBaseSnapshot;
	const activeSessions = getActiveGroupSessions();
	if (
		!base &&
		!activeSessions.length &&
		!(state.strategyGroupCandidateSummary || []).length
	) {
		panel.innerHTML = '<div class="empty-state">暂无运行池数据</div>';
		return;
	}
	const summaryCards = activeSessions.length
		? `<div class="pt-candidate-grid">${activeSessions
				.map((session) => {
					const summary = getGroupCandidateSummary(session.group_id) || {};
					const manifest = session.input_manifest || {};
					const baseCount =
						summary.base_coarse_count ??
						manifest.base_coarse_count ??
						base?.non_st_total;
					const executionCount =
						summary.execution_candidate_count ??
						manifest.execution_candidate_count;
					const runtimeCount =
						summary.runtime_candidate_count ?? manifest.runtime_candidate_count;
					const heldCount =
						summary.held_symbol_count ??
						manifest.held_symbol_count ??
						session.position_count;
					const noteTitle = [
						`${getCandidateMetricLabel("base_coarse_count")}：${fmt(baseCount)}`,
						`${getCandidateMetricLabel("execution_candidate_count")}：${fmt(executionCount)}`,
						`当前持仓：${fmt(heldCount)}`,
					]
						.filter(Boolean)
						.join("｜");
					return `
						<article class="pt-candidate-card">
							<div class="pt-candidate-card-head">
								<div>
									<h4>${fmt(session.group_name || `策略组 #${session.group_id}`)}</h4>
									<p class="pt-candidate-card-meta">只展示当前进行中的策略组</p>
								</div>
								<span class="badge badge--active">进行中</span>
							</div>
							<div class="pt-candidate-primary" title="${getCandidateMetricTitle("runtime_candidate_count")}">
								<span>${getCandidateMetricLabel("runtime_candidate_count")}</span>
								<strong>${fmt(runtimeCount)}</strong>
							</div>
							<div class="pt-candidate-metrics">
								<div class="pt-candidate-metric" title="${getCandidateMetricTitle("execution_candidate_count")}">
									<span>${getCandidateMetricLabel("execution_candidate_count")}</span>
									<strong>${fmt(executionCount)}</strong>
								</div>
								<div class="pt-candidate-metric" title="已纳入当前会话监控的持仓标的数量。">
									<span>当前持仓</span>
									<strong>${fmt(heldCount)}</strong>
								</div>
							</div>
							<p class="pt-candidate-card-note" title="${noteTitle}">系统当前监控 ${fmt(runtimeCount)} 只标的，已持仓 ${fmt(heldCount)} 只。</p>
							<div class="button-row">
								<button class="secondary-button" onclick="showSessionDetail(${session.id})">查看会话详情</button>
							</div>
						</article>`;
				})
				.join("")}</div>`
		: '<div class="empty-state">当前没有进行中的模拟会话</div>';
	const statsTitle = (base?.notes || []).filter(Boolean).join("；");
	panel.innerHTML = `
		<div class="candidate-summary-head">
			<div>
				<p class="section-kicker">运行池概览</p>
				<h4>当前模拟交易监控范围</h4>
				<p class="detail-copy compact">默认只展示进行中的策略组，未启用或未运行的策略组不在此处出现。</p>
			</div>
			<div class="candidate-summary-stats">
				<span title="已收口到沪深主板后的样本总数。">主板样本 ${fmt(base?.main_board_total)}</span>
				<span title="排除 ST 后可进入基础池的标的数量。">有效基础标的 ${fmt(base?.non_st_total)}</span>
				<span title="${fmt(statsTitle, "当前仅应用基础过滤口径。")}">当前口径 ${getExecutionPrefilterStatusLabel(base?.execution_prefilter_status)}</span>
				<span title="当前处于进行中状态的策略组数量。">运行中策略组 ${fmt(activeSessions.length)}</span>
			</div>
		</div>
		${summaryCards}
	`;
}

function renderSessionRuntimeSummary(session) {
	const container = document.getElementById("pt-runtime-summary");
	if (!container) return;
	const manifest = session?.input_manifest || {};
	container.innerHTML = `
		<div class="runtime-summary-card">
			<span>${getCandidateMetricLabel("base_coarse_count")}</span>
			<strong>${fmt(manifest.base_coarse_count)}</strong>
		</div>
		<div class="runtime-summary-card">
			<span>${getCandidateMetricLabel("execution_candidate_count")}</span>
			<strong>${fmt(manifest.execution_candidate_count)}</strong>
		</div>
		<div class="runtime-summary-card">
			<span>${getCandidateMetricLabel("runtime_candidate_count")}</span>
			<strong>${fmt(manifest.runtime_candidate_count)}</strong>
		</div>
		<div class="runtime-summary-card">
			<span>运行口径</span>
			<strong>${getRuntimeModeLabel(manifest.candidate_runtime_mode)}</strong>
		</div>
	`;
}

function renderSymbolChipList(elementId, symbols, emptyText) {
	const container = document.getElementById(elementId);
	if (!container) return;
	if (!symbols || !symbols.length) {
		container.innerHTML = `<span class="empty-row">${emptyText}</span>`;
		return;
	}
	container.innerHTML = symbols
		.map((symbol) => `<span class="symbol-chip">${fmt(symbol)}</span>`)
		.join("");
}

// 股票名称缓存
const _stockNameCache = {};
let _stockNameLoaded = false;

async function ensureStockNameCache() {
	if (_stockNameLoaded) return;
	try {
		const data = await API.get("/universe/stock-names");
		const items = data.items || [];
		items.forEach((item) => {
			_stockNameCache[item.code] = item.name || "";
		});
		_stockNameLoaded = true;
	} catch {
		// ignore
	}
}

async function ensureStrategiesLoaded() {
	if (state.strategies.length > 0) return;
	try {
		const data = await API.get("/strategies");
		state.strategies = data.items || [];
	} catch {
		// ignore
	}
}

function fmtStockName(symbol) {
	return _stockNameCache[symbol] || "-";
}

function statusInline(text, tone = "inactive") {
	return `<span class="status-inline"><span class="status-dot ${tone}"></span>${text}</span>`;
}

function applyBadgeState(element, text, tone = "neutral") {
	if (!element) return;
	const toneClassMap = {
		ok: "badge--health-ok",
		warning: "badge--health-warning",
		error: "badge--health-error",
		neutral: "badge--health-neutral",
	};
	element.className = `badge ${toneClassMap[tone] || toneClassMap.neutral}`;
	element.textContent = text;
}

function summarizeBridgeIssue(config, bridge) {
	if (!config?.gmtrade_bridge_has_token) {
		return "交易通道未配置登录凭证。";
	}
	const raw = String(bridge?.error || bridge?.message || "");
	if (/401|403|token|令牌|授权|auth/i.test(raw)) {
		return "交易终端授权失效，请更新登录凭证。";
	}
	return "交易通道不可用，请检查桥接服务连接。";
}

function summarizeMarketIssue(config, bridge) {
	if (!bridge && !config?.gmtrade_bridge_has_token) {
		return {
			label: "受限",
			tone: "warning",
			description: "交易桥接未配置，实时报价不可用，历史行情不受影响。",
		};
	}
	if (!bridge) {
		return {
			label: "待检查",
			tone: "warning",
			description: "行情状态暂时无法获取，请刷新后重试。",
		};
	}
	const terminalStatus = bridge?.terminal?.status || "unknown";
	const terminalMessage = String(
		bridge?.terminal?.message ||
			bridge?.terminal?.terminal?.message ||
			bridge?.error ||
			"",
	);
	if (terminalStatus === "ok") {
		return {
			label: "正常",
			tone: "ok",
			description: "行情服务正常。",
		};
	}
	if (terminalStatus === "degraded") {
		return {
			label: "降级",
			tone: "warning",
			description: "实时行情已切换为降级模式，不影响主流程。",
		};
	}
	if (/1026|更新令牌错误|token|令牌|授权/i.test(terminalMessage)) {
		return {
			label: "异常",
			tone: "error",
			description: "交易终端授权失效，请更新登录凭证。",
		};
	}
	if (config?.pytdx_enabled) {
		return {
			label: "降级",
			tone: "warning",
			description: "主行情链路异常，当前由备援行情维持服务。",
		};
	}
	return {
		label: "异常",
		tone: "error",
		description: "行情服务异常，可能影响盘中判断。",
	};
}

function getSettingsOverviewConclusion({
	systemTone,
	tradingTone,
	marketTone,
	schedulerOverview,
}) {
	if (systemTone === "error") {
		return "系统基础异常，请先处理后再继续使用。";
	}
	const parts = [];
	parts.push(
		tradingTone === "ok"
			? "交易正常"
			: tradingTone === "warning"
				? "交易受限"
				: "交易异常",
	);
	parts.push(
		marketTone === "ok"
			? "行情正常"
			: marketTone === "warning"
				? "行情降级"
				: "行情异常",
	);
	parts.push(schedulerOverview || "调度待机");
	return `${parts.join("，")}。`;
}

function formatSecondsToChinese(seconds) {
	if (seconds == null || Number.isNaN(Number(seconds))) return "";
	const total = Math.max(0, Math.round(Number(seconds)));
	if (total < 60) return `${total} 秒`;
	const hours = Math.floor(total / 3600);
	const minutes = Math.floor((total % 3600) / 60);
	if (hours > 0 && minutes > 0) return `${hours} 小时 ${minutes} 分钟`;
	if (hours > 0) return `${hours} 小时`;
	return `${minutes} 分钟`;
}

function summarizeSchedulerState(config) {
	const timezone = config.paper_trading_runtime_timezone || "GMT+8";
	const interval = config.paper_trading_intraday_interval_seconds || "-";
	const phase = config.paper_trading_runtime_phase || "stopped";
	const schedulerRunning = Boolean(config.paper_trading_scheduler_running);
	const nextWakeText = formatSecondsToChinese(
		config.paper_trading_next_wake_in_seconds,
	);

	if (!schedulerRunning) {
		return {
			badge: "未启动",
			tone: "error",
			description: "当前执行状态：调度器未启动。",
			overview: "调度未启动",
			technical: "未运行",
		};
	}

	if (phase === "intraday_active") {
		return {
			badge: "已启动",
			tone: "ok",
			description: `当前执行状态：交易时段轮询中（${timezone}），按 ${interval} 秒执行。`,
			overview: "调度运行中",
			technical: `交易时段轮询中（${timezone}，${interval} 秒）`,
		};
	}

	if (phase === "daily_execute_window") {
		return {
			badge: "已启动",
			tone: "warning",
			description: `当前执行状态：日终执行窗口处理中（${timezone}），不进行盘中轮询。`,
			overview: "调度日终处理中",
			technical: `日终执行窗口（${config.paper_trading_execute_time || timezone}）`,
		};
	}

	if (phase === "standby_non_trading_day") {
		return {
			badge: "已启动",
			tone: "warning",
			description: `当前执行状态：非交易日待机（${timezone}），不进行盘中轮询。`,
			overview: "调度待机",
			technical: `非交易日待机（${timezone}）`,
		};
	}

	if (phase !== "standby_market_closed") {
		return {
			badge: "已启动",
			tone: "warning",
			description: `当前执行状态：运行态识别中（${timezone}），暂按待机处理。`,
			overview: "调度待机",
			technical: `运行态识别中：${phase}`,
		};
	}

	return {
		badge: "已启动",
		tone: "warning",
		description: `当前执行状态：非交易时段待机（${timezone}），仅在交易时段按 ${interval} 秒轮询${
			nextWakeText ? `，下次唤醒约 ${nextWakeText} 后` : ""
		}。`,
		overview: "调度待机",
		technical: `非交易时段待机（${timezone}）`,
	};
}

function renderSettingsLoadFailure(message, now, details = "-") {
	const overviewIcon = document.getElementById("health-overview-icon");
	const overviewText = document.getElementById("health-overview-text");
	const overviewTime = document.getElementById("health-overview-time");
	if (overviewIcon) overviewIcon.className = "health-overview-icon is-warning";
	if (overviewText) overviewText.textContent = message;
	if (overviewTime) overviewTime.textContent = `最后同步: ${now}`;

	[
		["hc-trading-badge", "hc-trading-desc"],
		["hc-market-badge", "hc-market-desc"],
		["hc-scheduling-badge", "hc-scheduling-desc"],
		["hc-system-badge", "hc-system-desc"],
	].forEach(([badgeId, descId]) => {
		applyBadgeState(document.getElementById(badgeId), "待检查", "neutral");
		const descEl = document.getElementById(descId);
		if (descEl) descEl.textContent = "当前无法生成可靠判断，请刷新后重试。";
	});

	[
		"hc-cfg-version",
		"hc-cfg-appname",
		"hc-cfg-market",
		"hc-cfg-ai",
		"hc-cfg-window",
	].forEach((id) => {
		const el = document.getElementById(id);
		if (el) el.textContent = "-";
	});

	const rawErrorEl = document.getElementById("hc-tech-error");
	if (rawErrorEl) rawErrorEl.textContent = details;
	const terminalEl = document.getElementById("hc-tech-terminal");
	if (terminalEl) terminalEl.textContent = "-";
	const bridgeUrlEl = document.getElementById("hc-tech-bridge-url");
	if (bridgeUrlEl) bridgeUrlEl.textContent = "-";
	const providerEl = document.getElementById("hc-tech-market-provider");
	if (providerEl) providerEl.textContent = "-";
	const schedulerEl = document.getElementById("hc-tech-scheduler");
	if (schedulerEl) schedulerEl.textContent = "-";
	const pytdxEl = document.getElementById("hc-tech-pytdx");
	if (pytdxEl) pytdxEl.textContent = "-";
}

function showToast(msg, type = "info") {
	let c = document.querySelector(".toast-container");
	if (!c) {
		c = document.createElement("div");
		c.className = "toast-container";
		document.body.appendChild(c);
	}
	const t = document.createElement("div");
	t.className = `toast toast--${type}`;
	t.textContent = msg;
	c.appendChild(t);
	setTimeout(() => t.remove(), 4000);
}

function clearSessionPollTimer() {
	if (state.sessionPollTimer) {
		clearInterval(state.sessionPollTimer);
		state.sessionPollTimer = null;
	}
}

function clearStrategyGroupPollTimer() {
	if (state.strategyGroupPollTimer) {
		clearInterval(state.strategyGroupPollTimer);
		state.strategyGroupPollTimer = null;
	}
}

function ensureStrategyGroupPollTimer() {
	if (state.strategyGroupPollTimer) return;
	state.strategyGroupPollTimer = setInterval(async () => {
		if (state.currentPage !== "strategy-groups") {
			clearStrategyGroupPollTimer();
			return;
		}
		await loadStrategyGroups({ silent: true });
	}, 60000);
}

function fmtDuration(seconds) {
	const sec = Math.max(0, Math.floor(Number(seconds) || 0));
	const h = Math.floor(sec / 3600);
	const m = Math.floor((sec % 3600) / 60);
	const s = sec % 60;
	if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
	return `${m}m ${String(s).padStart(2, "0")}s`;
}

// ═══════════════════════════════════════════════════════════
// Slide-Over Panel Helpers
// ═══════════════════════════════════════════════════════════
function openSlideout(panelId, backdropId) {
	const panel = document.getElementById(panelId);
	const backdrop = document.getElementById(backdropId);
	if (panel) panel.classList.add("is-open");
	if (backdrop) backdrop.classList.add("is-open");
}
function closeSlideout(panelId, backdropId) {
	const panel = document.getElementById(panelId);
	const backdrop = document.getElementById(backdropId);
	if (panel) panel.classList.remove("is-open");
	if (backdrop) backdrop.classList.remove("is-open");
	if (DETAIL_PANEL_IDS.has(panelId)) {
		saveUIState({ slideout: null });
	}
}

// ═══════════════════════════════════════════════════════════
// Collapsible Panel Toggle
// ═══════════════════════════════════════════════════════════
function togglePanel(headerEl) {
	const panel = headerEl.closest(".panel-collapsible");
	if (panel) panel.classList.toggle("is-collapsed");
}

// ═══════════════════════════════════════════════════════════
// Navigation
// ═══════════════════════════════════════════════════════════
function navigateTo(page) {
	if (page !== "paper-trading") {
		clearSessionPollTimer();
	}
	if (page !== "strategy-groups") {
		clearStrategyGroupPollTimer();
	}

	state.currentPage = page;
	saveUIState({ page });
	document.querySelectorAll(".page-view").forEach((el) => {
		el.classList.toggle("hidden", el.dataset.pageName !== page);
		el.classList.toggle("page-view--active", el.dataset.pageName === page);
	});
	document.querySelectorAll(".sidebar-item").forEach((el) => {
		el.classList.toggle("is-active", el.dataset.pageTarget === page);
	});
	// Load page data on first visit
	switch (page) {
		case "overview":
			return loadOverview();
		case "strategies":
			return loadStrategies();
		case "strategy-groups":
			return loadStrategyGroups();
		case "paper-trading":
			return Promise.all([loadSessions(), loadBridgeStatus()]);
		case "comparison":
			return loadComparisonPage();
		case "settings":
			return loadSettings();
	}
	return Promise.resolve();
}

// ═══════════════════════════════════════════════════════════
// Page Loaders
// ═══════════════════════════════════════════════════════════
async function loadOverview() {
	try {
		const [groups, sessions] = await Promise.all([
			API.get("/strategy-groups").catch(() => ({ items: [], total: 0 })),
			API.get("/paper-trading/sessions").catch(() => ({ items: [], total: 0 })),
		]);
		state.strategyGroups = groups.items || [];
		state.sessions = sessions.items || [];
		// overview 不加载 candidateSummary/baseSnapshot；切到 paper-trading 页时由
		// loadSessions() 完整刷新模拟交易页所需的数据。

		document.getElementById("ov-group-total").textContent =
			state.strategyGroups.length;
		document.getElementById("ov-group-active").textContent =
			state.sessions.filter((s) => s.status === "active").length;

		const activeSessions = state.sessions.filter((s) => s.status === "active");
		document.getElementById("ov-paper-active").textContent =
			activeSessions.length;
		if (activeSessions.length > 0) {
			const latest = activeSessions[0];
			document.getElementById("ov-paper-equity").textContent = fmtCurrency(
				latest.current_equity,
			);
		} else {
			document.getElementById("ov-paper-equity").textContent = "-";
		}

		// Health
		try {
			await API.get("/system/config");
			document.getElementById("ov-health-status").textContent = "正常";
			document.getElementById("ov-last-sync").textContent =
				new Date().toLocaleTimeString("zh-CN");
		} catch {
			document.getElementById("ov-health-status").textContent = "异常";
		}

		// Active sessions table
		const sessBody = document.getElementById("ov-active-sessions-body");
		if (activeSessions.length === 0) {
			sessBody.innerHTML =
				'<tr><td colspan="6" class="empty-row">暂无活跃会话</td></tr>';
		} else {
			sessBody.innerHTML = activeSessions
				.map((s) => {
					const ret =
						s.baseline_equity != null && s.baseline_equity > 0
							? (s.current_equity - s.baseline_equity) / s.baseline_equity
							: null;
					return `
          <tr>
            <td>${fmt(s.group_name || `Group #${s.group_id}`)}</td>
            <td>${fmtCurrency(s.baseline_equity)}</td>
            <td>${fmtCurrency(s.current_equity)}</td>
            <td data-tone="${ret >= 0 ? "positive" : "negative"}">${fmtPct(ret)}</td>
            <td><span class="badge badge--active">运行中</span></td>
            <td>${fmtDate(s.created_at)}</td>
          </tr>
        `;
				})
				.join("");
		}
	} catch (err) {
		console.error("Overview load error:", err);
	}
}

// ═══════════════════════════════════════════════════════════
// Comparison Page (任务 #6 - B 多策略组对比)
// ═══════════════════════════════════════════════════════════
const COMPARISON_CHART_PALETTE = [
	"#3b82f6",
	"#ef4444",
	"#10b981",
	"#f59e0b",
	"#8b5cf6",
	"#06b6d4",
	"#ec4899",
	"#84cc16",
	"#f97316",
	"#6366f1",
];
const COMPARISON_FETCH_DEBOUNCE_MS = 200;
let _comparisonInitialized = false;

async function loadComparisonPage() {
	// 事件流独立于勾选会话，进入 comparison 视图即加载。
	loadSweepEventStream();
	// 一次性初始化（保持监听器只注册一次）
	if (!_comparisonInitialized) {
		const includeClosedEl = document.getElementById(
			"comparison-include-closed",
		);
		const normalizeEl = document.getElementById("comparison-normalize");
		// 恢复已持久化的勾选 / toggle 状态
		const ui = loadUIState();
		const persisted = ui.comparison || {};
		state.comparisonSelectedSessionIds = Array.isArray(persisted.session_ids)
			? persisted.session_ids
			: [];
		state.comparisonIncludeClosed = !!persisted.include_closed;
		state.comparisonNormalize = persisted.normalize || "relative";
		if (includeClosedEl)
			includeClosedEl.checked = state.comparisonIncludeClosed;
		if (normalizeEl) normalizeEl.value = state.comparisonNormalize;

		includeClosedEl?.addEventListener("change", (ev) => {
			state.comparisonIncludeClosed = ev.target.checked;
			persistComparisonState();
			// closed flag 变更需要重新渲染 checklist 才能放出 closed 项
			renderComparisonChecklist(state.sessions);
			scheduleComparisonFetch();
		});
		normalizeEl?.addEventListener("change", (ev) => {
			state.comparisonNormalize = ev.target.value || "relative";
			persistComparisonState();
			scheduleComparisonFetch();
		});

		// KPI 表头排序
		document
			.querySelectorAll(".comparison-kpi-table thead th[data-sort-key]")
			.forEach((th) => {
				th.addEventListener("click", () => {
					const key = th.dataset.sortKey;
					if (state.comparisonSortKey === key) {
						state.comparisonSortAsc = !state.comparisonSortAsc;
					} else {
						state.comparisonSortKey = key;
						state.comparisonSortAsc = key === "group_name";
					}
					if (state.comparisonLastResponse) {
						renderComparisonKpiTable(state.comparisonLastResponse);
					}
				});
			});

		_comparisonInitialized = true;
	}

	try {
		const data = await API.get("/paper-trading/sessions");
		state.sessions = data.items || [];
		renderComparisonChecklist(state.sessions);
		scheduleComparisonFetch();
	} catch (err) {
		console.error("Comparison load error:", err);
		document.getElementById("comparison-checklist").innerHTML =
			'<p class="empty-row">会话列表加载失败</p>';
	}
}

function persistComparisonState() {
	saveUIState({
		comparison: {
			session_ids: state.comparisonSelectedSessionIds,
			include_closed: state.comparisonIncludeClosed,
			normalize: state.comparisonNormalize,
		},
	});
}

function renderComparisonChecklist(sessions) {
	const container = document.getElementById("comparison-checklist");
	if (!container) return;
	const filtered = state.comparisonIncludeClosed
		? sessions
		: sessions.filter((s) => s.status !== "closed");
	if (filtered.length === 0) {
		container.innerHTML = '<p class="empty-row">暂无可对比的会话</p>';
		state.comparisonSelectedSessionIds = [];
		persistComparisonState();
		return;
	}

	// 清理已不存在的 session_id
	const validIds = new Set(filtered.map((s) => s.id));
	state.comparisonSelectedSessionIds =
		state.comparisonSelectedSessionIds.filter((sid) => validIds.has(sid));

	// 按 group_name 分组
	const groups = new Map();
	for (const s of filtered) {
		const key = s.group_name || `Group #${s.group_id}`;
		if (!groups.has(key)) groups.set(key, []);
		groups.get(key).push(s);
	}
	const groupKeys = Array.from(groups.keys()).sort((a, b) =>
		a.localeCompare(b, "zh-CN"),
	);

	const blocks = groupKeys.map((gk) => {
		const items = groups.get(gk);
		const lis = items
			.map((s) => {
				const checked = state.comparisonSelectedSessionIds.includes(s.id)
					? "checked"
					: "";
				const statusBadge = `<span class="badge badge--${s.status}">${s.status}</span>`;
				const ret =
					s.baseline_equity > 0 && s.current_equity != null
						? (s.current_equity - s.baseline_equity) / s.baseline_equity
						: null;
				const retLabel =
					ret == null
						? ""
						: `<span class="comparison-checklist-pnl ${ret >= 0 ? "tone-positive" : "tone-negative"}">${fmtPct(ret)}</span>`;
				return `
					<li class="comparison-checklist-item">
						<label>
							<input type="checkbox" data-session-id="${s.id}" ${checked}/>
							<span class="comparison-checklist-id">#${s.id}</span>
							${statusBadge}
							${retLabel}
							<span class="comparison-checklist-date">${fmtDate(s.started_at) || fmtDate(s.created_at)}</span>
						</label>
					</li>`;
			})
			.join("");
		return `
			<div class="comparison-checklist-group">
				<h5 class="comparison-checklist-group-title">${fmt(gk)}</h5>
				<ul class="comparison-checklist-list">${lis}</ul>
			</div>`;
	});

	container.innerHTML = blocks.join("");
	container
		.querySelectorAll('input[type="checkbox"][data-session-id]')
		.forEach((cb) => {
			cb.addEventListener("change", () => {
				const sid = parseInt(cb.dataset.sessionId, 10);
				if (cb.checked) {
					if (!state.comparisonSelectedSessionIds.includes(sid)) {
						state.comparisonSelectedSessionIds.push(sid);
					}
				} else {
					state.comparisonSelectedSessionIds =
						state.comparisonSelectedSessionIds.filter((x) => x !== sid);
				}
				persistComparisonState();
				updateComparisonStatus();
				scheduleComparisonFetch();
			});
		});
	updateComparisonStatus();
}

function updateComparisonStatus() {
	const el = document.getElementById("comparison-status");
	if (!el) return;
	const n = state.comparisonSelectedSessionIds.length;
	el.textContent = n === 0 ? "未选择会话" : `已选择 ${n} 个会话`;
}

function scheduleComparisonFetch() {
	if (state.comparisonFetchTimer) {
		clearTimeout(state.comparisonFetchTimer);
	}
	state.comparisonFetchTimer = setTimeout(
		() => fetchComparison(),
		COMPARISON_FETCH_DEBOUNCE_MS,
	);
}

async function fetchComparison() {
	state.comparisonFetchTimer = null;
	const ids = state.comparisonSelectedSessionIds;
	const warningsEl = document.getElementById("comparison-warnings");
	if (warningsEl) warningsEl.innerHTML = "";
	if (ids.length === 0) {
		state.comparisonLastResponse = null;
		clearComparisonChart();
		clearSweepProjectionChart();
		loadSweepEventStream();
		document.getElementById("comparison-kpi-body").innerHTML =
			'<tr><td class="empty-row" colspan="10">勾选左侧会话以查看对比</td></tr>';
		document.getElementById("comparison-align-window").textContent = "-";
		return;
	}
	try {
		const params = new URLSearchParams({
			session_ids: ids.join(","),
			include_closed: state.comparisonIncludeClosed ? "true" : "false",
			normalize: state.comparisonNormalize,
		});
		const resp = await API.get(`/paper-trading/comparison/sessions?${params}`);
		state.comparisonLastResponse = resp;
		renderComparisonWarnings(resp.warnings || []);
		renderComparisonChart(resp);
		renderSweepProjectionChart(resp.sweep_projection);
		renderComparisonKpiTable(resp);
		loadSweepEventStream();
		const alignWindow =
			resp.align_start && resp.align_end
				? `${resp.align_start} → ${resp.align_end}`
				: "对齐窗口为空";
		document.getElementById("comparison-align-window").textContent =
			alignWindow;
	} catch (err) {
		console.error("Comparison fetch error:", err);
		if (warningsEl) {
			warningsEl.innerHTML = `<div class="comparison-warning-item">对比请求失败：${fmt(String(err.message || err))}</div>`;
		}
	}
}

function renderComparisonWarnings(warnings) {
	const el = document.getElementById("comparison-warnings");
	if (!el) return;
	if (!warnings.length) {
		el.innerHTML = "";
		return;
	}
	el.innerHTML = warnings
		.map((w) => `<div class="comparison-warning-item">⚠ ${fmt(w)}</div>`)
		.join("");
}

function clearComparisonChart() {
	const container = document.getElementById("comparison-chart");
	if (!container || !window.echarts) return;
	const chart = echarts.getInstanceByDom(container);
	if (chart) chart.clear();
}

function clearSweepProjectionChart() {
	const container = document.getElementById("comparison-sweep-chart");
	if (!container || !window.echarts) return;
	const chart = echarts.getInstanceByDom(container);
	if (chart) chart.clear();
}

function renderSweepProjectionChart(projection) {
	const container = document.getElementById("comparison-sweep-chart");
	const scopeEl = document.getElementById("comparison-sweep-scope");
	if (scopeEl) {
		scopeEl.textContent = "账户级，禁止跨会话加总";
	}
	if (!container || !window.echarts) return;
	const points = projection?.points || [];
	const chart = echarts.getInstanceByDom(container) || echarts.init(container);
	if (!points.length) {
		chart.clear();
		return;
	}
	const dates = points.map((point) => point.trade_date);
	const line = (name, key, color) => ({
		name,
		type: "line",
		data: points.map((point) => point[key] ?? null),
		smooth: true,
		connectNulls: false,
		showSymbol: false,
		lineStyle: { color, width: 2 },
		itemStyle: { color },
	});
	chart.setOption(
		{
			tooltip: {
				trigger: "axis",
				formatter(params) {
					if (!params?.length) return "-";
					return [params[0].axisValue]
						.concat(
							params.map(
								(p) =>
									`${p.marker}${p.seriesName}: ${p.value == null ? "-" : fmtCurrency(p.value)}`,
							),
						)
						.join("<br/>");
				},
			},
			legend: { top: 0, textStyle: { fontSize: 11 } },
			grid: { left: 78, right: 82, top: 40, bottom: 30 },
			xAxis: { type: "category", data: dates, axisLabel: { fontSize: 11 } },
			yAxis: [
				{
					type: "value",
					scale: true,
					name: "可交易权益",
					axisLabel: {
						fontSize: 11,
						formatter: (value) => Number(value).toLocaleString("zh-CN"),
					},
				},
				{
					type: "value",
					scale: true,
					name: "锁定额 / 风险缺口",
					axisLabel: {
						fontSize: 11,
						formatter: (value) => Number(value).toLocaleString("zh-CN"),
					},
				},
			],
			series: [
				{ ...line("可交易权益", "trading_equity", "#2563eb"), yAxisIndex: 0 },
				{ ...line("在账锁定额", "swept_profit", "#f59e0b"), yAxisIndex: 1 },
				{
					...line("背书缺口", "sweep_backing_gap", "#dc2626"),
					yAxisIndex: 1,
					lineStyle: { color: "#dc2626", width: 2, type: "dashed" },
				},
				{
					...line("变现缺口", "sweep_realization_gap", "#7c3aed"),
					yAxisIndex: 1,
					lineStyle: { color: "#7c3aed", width: 2, type: "dashed" },
				},
			],
		},
		true,
	);
	requestAnimationFrame(() => chart.resize());
}

function escapeSweepHtml(value) {
	return String(value ?? "")
		.replaceAll("&", "&amp;")
		.replaceAll("<", "&lt;")
		.replaceAll(">", "&gt;")
		.replaceAll('"', "&quot;")
		.replaceAll("'", "&#039;");
}

function summarizeSweepEvent(event) {
	const payload = event.payload || {};
	if (payload.lockable_total != null) {
		return `新增锁定 ${fmtCurrency(payload.lockable_total)}；待变现 ${fmtCurrency(payload.pending_realization)}`;
	}
	if (payload.amount != null) return `金额 ${fmtCurrency(payload.amount)}`;
	if (payload.released_occupied_amount != null) {
		return `释放占用 ${fmtCurrency(payload.released_occupied_amount)}；${fmt(payload.reason)}`;
	}
	if (payload.note) return `备注：${payload.note}`;
	return "-";
}

async function loadSweepEventStream() {
	const tbody = document.getElementById("comparison-sweep-events-body");
	if (!tbody) return;
	try {
		const response = await API.get("/paper-trading/sweep/events?limit=30");
		const items = response.items || [];
		if (!items.length) {
			tbody.innerHTML =
				'<tr><td class="empty-row" colspan="4">暂无账户利润锁定事件</td></tr>';
			return;
		}
		tbody.innerHTML = items
			.map(
				(event) => `<tr>
					<td>${escapeSweepHtml(fmtDateTime(event.created_at))}</td>
					<td>${escapeSweepHtml(fmt(event.trade_date))}</td>
					<td><code>${escapeSweepHtml(event.event_type)}</code></td>
					<td>${escapeSweepHtml(summarizeSweepEvent(event))}</td>
				</tr>`,
			)
			.join("");
	} catch (err) {
		console.error("Sweep event stream fetch error:", err);
		tbody.innerHTML =
			'<tr><td class="empty-row" colspan="4">事件流加载失败</td></tr>';
	}
}

function renderComparisonChart(resp) {
	const container = document.getElementById("comparison-chart");
	if (!container || !window.echarts) return;
	const chart = echarts.getInstanceByDom(container) || echarts.init(container);

	// 收集 X 轴所有唯一日期
	const allDateSet = new Set();
	for (const s of resp.series || []) {
		for (const p of s.points || []) allDateSet.add(p.trade_date);
	}
	const allDates = Array.from(allDateSet).sort();

	const series = (resp.series || []).map((s, idx) => {
		const valueByDate = new Map();
		for (const p of s.points) valueByDate.set(p.trade_date, p.normalized_value);
		const data = allDates.map((d) =>
			valueByDate.has(d) ? valueByDate.get(d) : null,
		);
		const label = `${s.group_name || "Group #" + s.group_id} · #${s.session_id}`;
		return {
			name: label,
			type: "line",
			data,
			smooth: true,
			connectNulls: false,
			lineStyle: {
				color: COMPARISON_CHART_PALETTE[idx % COMPARISON_CHART_PALETTE.length],
				width: 2,
			},
			itemStyle: {
				color: COMPARISON_CHART_PALETTE[idx % COMPARISON_CHART_PALETTE.length],
			},
			showSymbol: false,
		};
	});

	const isRelative = resp.normalize !== "absolute";
	chart.setOption(
		{
			tooltip: {
				trigger: "axis",
				formatter(params) {
					if (!params || !params.length) return "-";
					const lines = [params[0].axisValue];
					for (const p of params) {
						const v =
							p.value == null
								? "-"
								: isRelative
									? `${(p.value * 100).toFixed(2)}%`
									: Number(p.value).toLocaleString("zh-CN", {
											maximumFractionDigits: 2,
										});
						lines.push(`${p.marker}${p.seriesName}: ${v}`);
					}
					return lines.join("<br/>");
				},
			},
			legend: {
				type: "scroll",
				top: 0,
				textStyle: { fontSize: 11 },
			},
			grid: { left: 60, right: 30, top: 40, bottom: 30 },
			xAxis: {
				type: "category",
				data: allDates,
				axisLabel: { fontSize: 11 },
			},
			yAxis: {
				type: "value",
				scale: true,
				axisLabel: {
					fontSize: 11,
					formatter(value) {
						return isRelative
							? Number(value).toFixed(3)
							: Number(value).toLocaleString("zh-CN");
					},
				},
			},
			series,
		},
		true,
	);
	requestAnimationFrame(() => chart.resize());
}

function renderComparisonKpiTable(resp) {
	const tbody = document.getElementById("comparison-kpi-body");
	if (!tbody) return;
	const rows = (resp.kpis || []).slice();
	if (rows.length === 0) {
		tbody.innerHTML =
			'<tr><td class="empty-row" colspan="10">暂无 KPI 数据</td></tr>';
		return;
	}
	const sortKey = state.comparisonSortKey;
	const ascending = state.comparisonSortAsc;
	rows.sort((a, b) => {
		const va = a[sortKey];
		const vb = b[sortKey];
		if (va == null && vb == null) return 0;
		if (va == null) return 1;
		if (vb == null) return -1;
		if (typeof va === "string") {
			return ascending ? va.localeCompare(vb) : vb.localeCompare(va);
		}
		return ascending ? va - vb : vb - va;
	});
	tbody.innerHTML = rows
		.map((kpi) => {
			const groupLabel = fmt(kpi.group_name || `Group #${kpi.group_id}`);
			return `
			<tr>
				<td>
					<div class="comparison-kpi-group">${groupLabel}</div>
					<div class="comparison-kpi-sub">Session #${kpi.session_id}</div>
				</td>
				<td class="numeric ${toneClass(kpi.cumulative_return)}">${fmtPctOrDash(kpi.cumulative_return)}</td>
				<td class="numeric ${toneClass(kpi.annualized_return)}">${fmtPctOrDash(kpi.annualized_return)}</td>
				<td class="numeric tone-negative">${fmtPctOrDash(kpi.max_drawdown, true)}</td>
				<td class="numeric tone-negative">${fmtPctOrDash(kpi.current_drawdown, true)}</td>
				<td class="numeric">${fmtNumberOrDash(kpi.sharpe, 2)}</td>
				<td class="numeric">${fmtPctOrDash(kpi.win_day_rate)}</td>
				<td class="numeric">${fmtNumberOrDash(kpi.calmar, 2)}</td>
				<td class="numeric">${kpi.point_count}</td>
				<td><button class="secondary-button comparison-jump-btn" data-session-id="${kpi.session_id}" type="button">跳详情</button></td>
			</tr>`;
		})
		.join("");
	tbody.querySelectorAll(".comparison-jump-btn").forEach((btn) => {
		btn.addEventListener("click", () => {
			const sid = parseInt(btn.dataset.sessionId, 10);
			navigateTo("paper-trading").then(() => {
				if (typeof showSessionDetail === "function") {
					// 等待 detail 加载完成后切换到 attribution tab，闭环 B → A 下钻流程。
					Promise.resolve(showSessionDetail(sid)).then(() => {
						if (typeof switchSessionRecordTab === "function") {
							switchSessionRecordTab("attribution");
						}
					});
				}
			});
		});
	});
}

function fmtPctOrDash(value, asNegative = false) {
	if (value == null || Number.isNaN(value)) return "-";
	// asNegative: 用于已经表达「损失幅度（正数）」的字段（如 max_drawdown），
	// 在表格中显示时附带负号语义（数值仍按原样格式化为百分比）。
	const formatted = `${(value * 100).toFixed(2)}%`;
	return asNegative && value > 0 ? `-${formatted}` : formatted;
}

function fmtNumberOrDash(value, digits = 2) {
	if (value == null || Number.isNaN(value)) return "-";
	return Number(value).toFixed(digits);
}

function toneClass(value) {
	if (value == null || Number.isNaN(value)) return "";
	if (value > 0) return "tone-positive";
	if (value < 0) return "tone-negative";
	return "";
}

async function loadStrategies() {
	try {
		const data = await API.get("/strategies");
		state.strategies = data.items || [];
		renderStrategyCards(state.strategies);
	} catch (err) {
		console.error("Strategies load error:", err);
		document.getElementById("strategy-cards-grid").innerHTML =
			'<div class="empty-state">加载失败</div>';
	}
}

function renderStrategyCards(strategies) {
	const grid = document.getElementById("strategy-cards-grid");
	if (strategies.length === 0) {
		grid.innerHTML = '<div class="empty-state">暂无策略</div>';
		return;
	}
	grid.innerHTML = strategies
		.map(
			(s) => `
    <div class="strategy-card" onclick="showStrategyDetail('${s.code}')">
      <div class="strategy-card-header">
        <h4>${fmt(s.name)}</h4>
        <div class="strategy-card-meta">
          <span class="badge badge--${s.category}">${s.category === "hunt" ? "Hunt" : "Avoid"}</span>
          <span class="badge badge--${s.status === "enabled" ? "enabled" : "experimental"}">${s.status === "enabled" ? "可用" : "暂不可用"}</span>
        </div>
      </div>
      <p class="strategy-card-desc">${fmt(s.description)}</p>
      <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--text-muted);margin-top:4px">
        <span>周期: ${fmt(s.holding_period)}</span>
        <span>因子: ${(s.factor_dependencies || []).length}</span>
      </div>
    </div>
  `,
		)
		.join("");
}

async function loadStrategyGroups(options = {}) {
	const { silent = false } = options;
	try {
		const [groupData, sessionData] = await Promise.all([
			API.get("/strategy-groups"),
			API.get("/paper-trading/sessions").catch(() => ({ items: [] })),
		]);
		state.strategyGroups = groupData.items || [];
		state.sessions = sessionData.items || [];
		ensureStrategyGroupPollTimer();
		renderGroupCards(state.strategyGroups);
	} catch (err) {
		console.error("Groups load error:", err);
		if (!silent) {
			document.getElementById("group-cards-grid").innerHTML =
				'<div class="empty-state">加载失败</div>';
		}
	}
}

function _getGroupPnl(groupId) {
	// 找该策略组最新的会话，计算收益率
	const sess = state.sessions
		.filter((s) => s.group_id === groupId)
		.sort((a, b) => new Date(b.created_at) - new Date(a.created_at));
	if (sess.length === 0) return null;
	const latest = sess[0];
	const base =
		latest.baseline_equity != null && latest.baseline_equity > 0
			? latest.baseline_equity
			: latest.initial_cash;
	const cur = latest.current_equity;
	if (!base || cur == null) return null;
	return { ret: (cur - base) / base, equity: cur, status: latest.status };
}

function renderGroupCards(groups) {
	const grid = document.getElementById("group-cards-grid");
	if (groups.length === 0) {
		grid.innerHTML =
			'<div class="empty-state">暂无策略组，点击上方按钮创建</div>';
		return;
	}
	grid.innerHTML = groups
		.map((g) => {
			const pnl = _getGroupPnl(g.id);
			let pnlHtml = "";
			let borderClass = "";
			if (pnl !== null) {
				const isUp = pnl.ret >= 0;
				const tone = isUp ? "profit" : "loss";
				borderClass = ` group-card--${tone}`;
				pnlHtml = `
					<div class="group-pnl-strip group-pnl-strip--${tone}">
						<span class="group-pnl-value">${isUp ? "+" : ""}${(pnl.ret * 100).toFixed(2)}%</span>
						<span class="group-pnl-label">${fmtCurrency(pnl.equity)}</span>
					</div>`;
			}
			const hasActiveSession = state.sessions.some(
				(s) => s.group_id === g.id && s.status === "active",
			);
			const badgeHtml = hasActiveSession
				? '<span class="badge badge--active">模拟中</span>'
				: "";
			return `
    <div class="strategy-card${borderClass}" data-group-id="${g.id}" onclick="showGroupDetail(${g.id})">
      <div class="strategy-card-header">
        <h4>${fmt(g.name)}</h4>
        ${badgeHtml}
      </div>
      ${pnlHtml}
      <p class="strategy-card-desc">${fmt(g.description)}</p>
      <div style="display:flex;justify-content:space-between;font-size:12px;color:var(--text-muted)">
        <span>成员: ${fmt(g.member_count || g.member_codes?.length || 0)}</span>
        <span>创建: ${fmtDate(g.created_at)}</span>
      </div>
      <div class="button-row" onclick="event.stopPropagation()">
        <button class="secondary-button" onclick="openSessionDialog(${g.id})">模拟</button>
        <button class="secondary-button" onclick="deleteGroup(${g.id})" style="color:var(--error)">删除</button>
      </div>
    </div>
  `;
		})
		.join("");
}

async function loadSessions() {
	try {
		const [data, marketBaseSnapshot] = await Promise.all([
			API.get("/paper-trading/sessions"),
			API.get("/market-universe/base-snapshot").catch(() => null),
		]);
		state.sessions = data.items || [];
		state.strategyGroupCandidateSummary = [];
		state.marketUniverseBaseSnapshot = marketBaseSnapshot;
		renderPaperTradingCandidatePanel();
		renderSessionList(state.sessions);
	} catch (err) {
		console.error("Sessions load error:", err);
		state.sessions = [];
		state.strategyGroupCandidateSummary = [];
		state.marketUniverseBaseSnapshot = null;
		renderPaperTradingCandidatePanel();
		document.getElementById("session-list-body").innerHTML =
			'<tr><td colspan="6" class="empty-row">加载失败</td></tr>';
	}
}

async function loadBridgeStatus() {
	const panel = document.getElementById("pt-system-status");
	const badge = document.getElementById("bridge-badge");
	if (!panel || !badge) return;

	const setField = (id, value) => {
		const el = document.getElementById(id);
		if (el) el.textContent = value;
	};
	const setOffline = (msg) => {
		panel.style.display = "";
		panel.classList.remove("is-online");
		panel.classList.add("is-offline");
		badge.classList.remove("online");
		badge.classList.add("offline");
		setField("bridge-text", msg);
		setField("bridge-conn", "离线");
		setField("bridge-latency", "—");
		setField("bridge-source", "未连接");
		setField("bridge-sync", "—");
		setField("bridge-total", "—");
		setField("bridge-cash", "—");
		setField("bridge-mktval", "—");
		setField("bridge-frozen", "—");
	};

	try {
		panel.style.display = "";

		let data;
		try {
			data = await API.get("/bridge/health");
		} catch {
			setOffline("后端代理不可用");
			return;
		}

		if (data.status === "error") {
			setOffline(`不可达: ${data.error || "未知错误"}`);
			return;
		}

		const latency = data.latency_ms || 0;
		panel.classList.remove("is-offline");
		panel.classList.add("is-online");
		badge.classList.remove("offline");
		badge.classList.add("online");

		setField("bridge-text", "在线");
		setField("bridge-conn", data.status || "在线");
		setField("bridge-latency", `${latency}ms`);
		setField(
			"bridge-source",
			data.source || data.provider || data.bridge_url || "gmtrade_bridge",
		);
		setField(
			"bridge-sync",
			new Date().toLocaleTimeString("zh-CN", { hour12: false }),
		);

		const acct = data.account || data.metrics || {};
		setField(
			"bridge-total",
			acct.total_assets != null ? fmtCurrency(acct.total_assets) : "—",
		);
		setField(
			"bridge-cash",
			acct.available_cash != null ? fmtCurrency(acct.available_cash) : "—",
		);
		setField(
			"bridge-mktval",
			acct.market_value != null ? fmtCurrency(acct.market_value) : "—",
		);
		setField(
			"bridge-frozen",
			acct.frozen_cash != null ? fmtCurrency(acct.frozen_cash) : "—",
		);
	} catch {
		setOffline("状态未知");
	}
}

function renderSessionList(sessions) {
	const body = document.getElementById("session-list-body");
	if (sessions.length === 0) {
		body.innerHTML =
			'<tr><td colspan="6" class="empty-row">暂无模拟交易会话</td></tr>';
		return;
	}
	body.innerHTML = sessions
		.map((s) => {
			const ret =
				s.baseline_equity != null && s.baseline_equity > 0
					? (s.current_equity - s.baseline_equity) / s.baseline_equity
					: null;
			const statusClass =
				s.status === "active"
					? "active"
					: s.status === "paused"
						? "paused"
						: "closed";
			return `
      <tr>
        <td>${fmt(s.group_name || `Group #${s.group_id}`)}</td>
        <td>${fmtCurrency(s.baseline_equity)}</td>
        <td>${fmtCurrency(s.current_equity)}</td>
        <td data-tone="${ret >= 0 ? "positive" : "negative"}">${fmtPct(ret)}</td>
        <td><span class="badge badge--${statusClass}">${fmt(s.status)}</span></td>
        <td>
          <button class="secondary-button" onclick="showSessionDetail(${s.id})">详情</button>
        </td>
      </tr>
    `;
		})
		.join("");
}

async function loadSettings() {
	try {
		const [healthRes, configRes, bridgeRes] = await Promise.allSettled([
			fetch("/health").then((res) => {
				if (!res.ok) throw new Error(`/health ${res.status}`);
				return res.json();
			}),
			API.get("/system/config"),
			API.get("/bridge/health"),
		]);

		const health =
			healthRes.status === "fulfilled" ? healthRes.value : { status: "error" };
		const config = configRes.status === "fulfilled" ? configRes.value : {};
		const bridge = bridgeRes.status === "fulfilled" ? bridgeRes.value : null;

		state.systemConfig = config;

		const now = new Date().toLocaleTimeString("zh-CN", { hour12: false });
		if (configRes.status !== "fulfilled") {
			renderSettingsLoadFailure(
				"配置信息加载失败，请点击刷新重试。",
				now,
				String(configRes.reason?.message || configRes.reason || "-"),
			);
			return;
		}
		const bridgeStatus = bridge?.status || "unknown";
		const isSystemOk = health.status === "ok";
		const tradingTone =
			bridgeStatus === "ok"
				? "ok"
				: config.gmtrade_bridge_has_token
					? "error"
					: "warning";
		const marketState = summarizeMarketIssue(config, bridge);
		const marketTone = marketState.tone;
		const schedulerState = summarizeSchedulerState(config);
		const systemTone = isSystemOk ? "ok" : "error";

		// --- Banner ---
		const overviewIcon = document.getElementById("health-overview-icon");
		const overviewText = document.getElementById("health-overview-text");
		document.getElementById("health-overview-time").textContent =
			`最后同步: ${now}`;

		if (systemTone === "error") {
			overviewIcon.className = "health-overview-icon is-error";
			overviewText.textContent = getSettingsOverviewConclusion({
				systemTone,
				tradingTone,
				marketTone,
				schedulerOverview: schedulerState.overview,
			});
		} else if (
			tradingTone === "ok" &&
			marketTone === "ok" &&
			schedulerState.overview === "调度运行中"
		) {
			overviewIcon.className = "health-overview-icon is-ok";
			overviewText.textContent = "交易正常，行情正常，调度运行中。";
		} else {
			overviewIcon.className = "health-overview-icon is-warning";
			overviewText.textContent = getSettingsOverviewConclusion({
				systemTone,
				tradingTone,
				marketTone,
				schedulerOverview: schedulerState.overview,
			});
		}

		// --- 1. 交易链路 ---
		const hcTradingBadge = document.getElementById("hc-trading-badge");
		const hcTradingDesc = document.getElementById("hc-trading-desc");
		const bridgeUrl = config.gmtrade_bridge_has_token
			? fmt(config.gmtrade_bridge_base_url)
			: "未配置";

		if (tradingTone === "ok") {
			applyBadgeState(hcTradingBadge, "正常", "ok");
			hcTradingDesc.textContent = "交易通道已连接，可正常接收和执行委托指令。";
		} else if (tradingTone === "warning") {
			applyBadgeState(hcTradingBadge, "待配置", "warning");
			hcTradingDesc.textContent =
				"交易通道尚未配置登录凭证，当前无法发起委托。";
		} else {
			applyBadgeState(hcTradingBadge, "异常", "error");
			hcTradingDesc.textContent = summarizeBridgeIssue(config, bridge);
		}

		// --- 2. 行情链路 ---
		const hcMarketBadge = document.getElementById("hc-market-badge");
		const hcMarketDesc = document.getElementById("hc-market-desc");
		applyBadgeState(hcMarketBadge, marketState.label, marketState.tone);
		hcMarketDesc.textContent = marketState.description;

		// --- 3. 调度执行 ---
		const hcSchedBadge = document.getElementById("hc-scheduling-badge");
		const hcSchedDesc = document.getElementById("hc-scheduling-desc");
		applyBadgeState(hcSchedBadge, schedulerState.badge, schedulerState.tone);
		hcSchedDesc.textContent = schedulerState.description;

		// --- 4. 系统基础 ---
		const hcSysBadge = document.getElementById("hc-system-badge");
		const hcSysDesc = document.getElementById("hc-system-desc");
		if (isSystemOk) {
			applyBadgeState(hcSysBadge, "正常", "ok");
			hcSysDesc.textContent = "基础 API 与核心服务连接正常。";
		} else {
			applyBadgeState(hcSysBadge, "异常", "error");
			hcSysDesc.textContent = "基础 API 或核心服务出现连接问题。";
		}

		// --- 配置摘要 ---
		document.getElementById("hc-cfg-version").textContent = fmt(
			config.app_version,
		);
		document.getElementById("hc-cfg-appname").textContent = fmt(
			config.app_name,
		);
		document.getElementById("hc-cfg-market").textContent =
			config.akshare_cache_to_local ? "本地缓存加速" : "在线直连模式";
		document.getElementById("hc-cfg-ai").textContent = config.llm_enabled
			? "已启用"
			: "未启用";
		document.getElementById("hc-cfg-window").textContent = `${
			config.paper_trading_intraday_entry_window || "-"
		} / ${config.paper_trading_intraday_exit_window || "-"}`;

		// --- 技术详情折叠区 ---
		document.getElementById("hc-tech-bridge-url").textContent = bridgeUrl;
		document.getElementById("hc-tech-market-provider").textContent =
			config.akshare_cache_to_local ? "AkShare（本地缓存）" : "AkShare";
		document.getElementById("hc-tech-scheduler").textContent =
			schedulerState.technical;
		document.getElementById("hc-tech-pytdx").textContent = config.pytdx_enabled
			? config.pytdx_hosts_configured
				? "已启用，已配置主站"
				: "已启用，未配置主站"
			: "未启用";
		document.getElementById("hc-tech-terminal").textContent = bridge?.terminal
			?.message
			? `原始返回：${bridge.terminal.message}`
			: bridge?.terminal?.terminal?.message
				? `原始返回：${bridge.terminal.terminal.message}`
				: bridge?.terminal?.quote_context?.symbol
					? `原始返回：${bridge.terminal.quote_context.symbol}`
					: bridge?.terminal?.status || "-";

		let rawError = "-";
		if (bridgeStatus === "error" && bridge?.error) {
			rawError = bridge.error;
		} else if (!isSystemOk) {
			rawError = "后端健康检查失败";
		}
		document.getElementById("hc-tech-error").textContent = rawError;
	} catch (err) {
		console.error("Settings load error:", err);
	}
}

async function triggerIntradayExecution() {
	try {
		const result = await API.post("/paper-trading/intraday/execute", {
			force: false,
		});
		showToast(
			`盘中评估完成：开仓 ${result.open_count || 0}，平仓 ${result.exit_count || 0}`,
			"success",
		);
		await Promise.all([loadSettings(), loadSessions(), loadBridgeStatus()]);
	} catch (err) {
		showToast(`执行失败: ${err.message}`, "error");
	}
}

function extractTradeDateLabel(value) {
	if (!value) return null;
	if (typeof value === "string") return value.slice(0, 10);
	const d = new Date(value);
	return isNaN(d.getTime()) ? null : d.toISOString().slice(0, 10);
}

function buildEquityChartPoints(session, snapshots) {
	const points = (snapshots || [])
		.filter((item) => item.trade_date && item.portfolio_value != null)
		.map((item) => ({
			trade_date: item.trade_date,
			portfolio_value: Number(item.portfolio_value),
			isLive: false,
		}));
	if (!session || session.current_equity == null) return points;
	const liveDate =
		extractTradeDateLabel(session.last_intraday_tick_at) ||
		extractTradeDateLabel(session.updated_at) ||
		extractTradeDateLabel(session.last_daily_executed_at);
	if (!liveDate) return points;
	const liveValue = Number(session.current_equity);
	const lastPoint = points[points.length - 1];
	if (!lastPoint || lastPoint.trade_date !== liveDate) {
		points.push({
			trade_date: liveDate,
			portfolio_value: liveValue,
			isLive: true,
		});
		return points;
	}
	if (Math.abs(Number(lastPoint.portfolio_value) - liveValue) > 0.005) {
		lastPoint.portfolio_value = liveValue;
		lastPoint.isLive = true;
	}
	return points;
}

function getEquityAxisBounds(values) {
	const numericValues = values.filter((value) => Number.isFinite(value));
	if (numericValues.length === 0) return {};
	if (numericValues.length === 1) {
		const singleValue = numericValues[0];
		const padding = Math.max(Math.abs(singleValue) * 0.02, 500);
		return {
			min: Math.max(0, singleValue - padding),
			max: singleValue + padding,
		};
	}
	const minValue = Math.min(...numericValues);
	const maxValue = Math.max(...numericValues);
	const spread = Math.max(maxValue - minValue, Math.abs(maxValue) * 0.002, 1);
	const padding = spread * 0.2;
	return {
		min: Math.max(0, minValue - padding),
		max: maxValue + padding,
	};
}

function renderEquityChart(containerId, snapshots, session = null) {
	const container = document.getElementById(containerId);
	if (!container || !window.echarts) return;
	const chart = echarts.getInstanceByDom(container) || echarts.init(container);
	const points = buildEquityChartPoints(session, snapshots);
	const dates = points.map((point) => point.trade_date);
	const values = points.map((point) => point.portfolio_value || 0);
	const axisBounds = getEquityAxisBounds(values);
	chart.setOption(
		{
			tooltip: {
				trigger: "axis",
				formatter(params) {
					const first = Array.isArray(params) ? params[0] : params;
					if (!first) return "-";
					const point = first.data || {};
					const suffix = point.isLive ? "（当前总资产）" : "";
					return `${first.axisValue}${suffix}<br/>${first.marker}总资产：${fmtCurrency(point.value ?? first.value)}`;
				},
			},
			grid: { left: 60, right: 20, top: 20, bottom: 30 },
			xAxis: { type: "category", data: dates, axisLabel: { fontSize: 11 } },
			yAxis: {
				type: "value",
				scale: true,
				min: axisBounds.min,
				max: axisBounds.max,
				axisLabel: {
					fontSize: 11,
					formatter(value) {
						return Number(value).toLocaleString("zh-CN");
					},
				},
			},
			series: [
				{
					type: "line",
					data: points.map((point) => ({
						value: point.portfolio_value,
						isLive: point.isLive,
					})),
					smooth: true,
					lineStyle: { color: "#3b82f6", width: 2 },
					areaStyle: {
						color: {
							type: "linear",
							x: 0,
							y: 0,
							x2: 0,
							y2: 1,
							colorStops: [
								{ offset: 0, color: "rgba(59,130,246,0.2)" },
								{ offset: 1, color: "rgba(59,130,246,0)" },
							],
						},
					},
				},
			],
		},
		true,
	);
	requestAnimationFrame(() => chart.resize());
	setTimeout(() => {
		if (container.isConnected) chart.resize();
	}, 320);
}

function getOrderStatusDisplay(status) {
	const statusMap = {
		filled: "已成交",
		partially_cancelled: "部成已撤",
		rejected: "已拒绝",
		price_rejected: "价格拒单",
		submitted: "已提交",
		pending: "待成交",
		pending_new: "待受理",
		pending_cancel: "待撤单",
		partially_filled: "部分成交",
		cancelled: "已撤单",
		bridge_error: "桥接异常",
	};
	if (statusMap[status]) return statusMap[status];
	if (status && status.startsWith("unknown_")) {
		return `未知状态(${status.slice("unknown_".length)})`;
	}
	return fmt(status);
}

function getTradeRejectionCategoryLabel(category) {
	const categoryMap = {
		position_insufficient: "持仓不足",
		funds_insufficient: "资金不足",
		price_invalid: "价格不合法",
		network_error: "网络异常",
		rate_limited: "请求限频",
		unknown_broker_reject: "券商拒单",
	};
	return categoryMap[category] || "";
}

function getTradeTriggerDisplay(code, name) {
	if (!code) return "—";
	if (name) return `${name}（${code}）`;
	const displayName = getStrategyDisplayName(code);
	return displayName === code ? code : `${displayName}（${code}）`;
}

function getTradeDecisionThreshold(snapshot) {
	const detail = snapshot?.detail || {};
	const action = String(snapshot?.final_action || "").toLowerCase();
	const policy = detail.action_policy || {};
	const candidates = [];
	if (["open", "buy", "pass", "block_new_entry"].includes(action)) {
		candidates.push(detail.open_threshold, policy.open_threshold);
	}
	if (action === "add")
		candidates.push(detail.add_threshold, policy.add_threshold);
	if (action === "reduce") {
		candidates.push(detail.reduce_threshold, policy.reduce_threshold);
	}
	if (["exit", "sell"].includes(action)) {
		candidates.push(detail.exit_threshold, policy.exit_threshold);
	}
	candidates.push(detail.threshold, policy.threshold);
	return candidates.find((value) => value != null && value !== "") ?? null;
}

function renderTradeDecisionFactorText(signal) {
	const detail = signal?.detail || {};
	const factorEntries = Object.entries(detail)
		.filter(([, value]) => value != null && value !== "")
		.slice(0, 2);
	if (factorEntries.length === 0) return "";
	return factorEntries
		.map(([key, value]) => {
			const meta = typeof FACTOR_META !== "undefined" ? FACTOR_META[key] : null;
			const label = getSnapshotFieldLabel(key, meta || {});
			const displayValue =
				typeof value === "number" ? fmtNumber(value, 3) : String(value);
			return `${label} ${displayValue}`;
		})
		.join("｜");
}

function getTradeAvailabilityBadges(manifest) {
	const badges = [];
	const violationCount = Number(manifest.contract_violation_count || 0);
	const executionStatus = String(manifest.execution_prefilter_status || "");
	const selectionStatus = String(manifest.selection_filter_status || "");
	const statusText = `${executionStatus} ${selectionStatus}`;
	const hasMissingStatus = statusText.includes("missing");
	const hasDegradedStatus = statusText.includes("degraded");
	if (violationCount > 0) {
		badges.push({
			text: `字段降级 ${violationCount}`,
			className: "badge--experimental",
			title: "存在数据契约降级，部分因子或筛选口径可能未完全生效。",
		});
	} else if (hasMissingStatus) {
		badges.push({
			text: "快照缺失",
			className: "badge--disabled",
			title: "当前会话缺少候选或筛选快照，策略组可用性信息不完整。",
		});
	} else if (hasDegradedStatus) {
		badges.push({
			text: "口径降级",
			className: "badge--experimental",
			title: "部分筛选或数据契约已降级。",
		});
	} else if (
		manifest.execution_prefilter_status ||
		manifest.selection_filter_status
	) {
		badges.push({
			text: "数据可用",
			className: "badge--enabled",
			title: "当前会话未记录字段降级。",
		});
	}
	if (manifest.load_shed_applied) {
		badges.push({
			text: "盘中降载",
			className: "badge--experimental",
			title: `盘中负载状态：${getIntradayLoadStateLabel(manifest.intraday_load_state)}；候选预算 ${fmt(manifest.candidate_budget)}。`,
		});
	} else if (
		manifest.candidate_count_after_budget != null &&
		manifest.candidate_count_before_budget != null &&
		Number(manifest.candidate_count_after_budget) <
			Number(manifest.candidate_count_before_budget)
	) {
		badges.push({
			text: "预算裁剪",
			className: "badge--experimental",
			title: `本轮按候选预算裁剪到 ${fmt(manifest.candidate_count_after_budget)}，不是过载。`,
		});
	} else if (manifest.runtime_overload_pruned) {
		badges.push({
			text: "旧版裁剪",
			className: "badge--experimental",
			title: `兼容旧字段展示，上限 ${fmt(manifest.runtime_candidate_limit)}。`,
		});
	}
	if (manifest.stale_snapshot) {
		badges.push({
			text: "展示快照滞后",
			className: "badge--experimental",
			title: "候选摘要使用了历史快照，仅用于展示判断。",
		});
	}
	const status = manifest.execution_prefilter_status;
	if (status && status !== "phase_a_liquidity_prefilter") {
		badges.push({
			text: getExecutionPrefilterStatusLabel(status),
			className: "badge--disabled",
			title: "执行预筛当前状态。",
		});
	}
	return badges.slice(0, 2);
}

function getDecisionDrawerAvailabilityItems(manifest = {}) {
	const items = [];
	const pushItem = (label, value, tone = "neutral") => {
		if (value == null || value === "") return;
		items.push({ label, value, tone });
	};
	pushItem("运行池数量", fmt(manifest.runtime_candidate_count));
	pushItem(
		"当前持仓数",
		fmt(manifest.held_symbol_count ?? state.activeSessionPositions?.length),
	);
	pushItem(
		"执行预筛",
		getExecutionPrefilterStatusLabel(manifest.execution_prefilter_status),
		manifest.execution_prefilter_status ? "info" : "neutral",
	);
	pushItem(
		"筛选状态",
		getSelectionFilterStatusLabel(manifest.selection_filter_status),
		manifest.selection_filter_status ? "info" : "neutral",
	);
	const statusText = `${manifest.execution_prefilter_status || ""} ${manifest.selection_filter_status || ""}`;
	if (String(statusText).includes("missing")) {
		pushItem("快照缺失", "是", "danger");
	}
	if (
		String(statusText).includes("degraded") ||
		Number(manifest.contract_violation_count || 0) > 0
	) {
		pushItem(
			"字段降级",
			fmt(manifest.contract_violation_count || 0),
			"warning",
		);
	}
	if (manifest.intraday_load_state) {
		pushItem(
			"盘中负载状态",
			getIntradayLoadStateLabel(manifest.intraday_load_state),
			manifest.intraday_load_state === "open" ? "danger" : "info",
		);
	}
	if (manifest.candidate_budget != null) {
		pushItem("本轮候选预算", fmt(manifest.candidate_budget), "info");
	}
	if (manifest.load_shed_applied) {
		const lanes = Array.isArray(manifest.disabled_data_lanes)
			? manifest.disabled_data_lanes.map(getIntradayDataLaneLabel).join("、")
			: "是";
		pushItem("已触发降载", lanes || "是", "warning");
	} else if (
		manifest.candidate_count_after_budget != null &&
		manifest.candidate_count_before_budget != null &&
		Number(manifest.candidate_count_after_budget) <
			Number(manifest.candidate_count_before_budget)
	) {
		pushItem(
			"预算裁剪",
			`${fmt(manifest.candidate_count_before_budget)} → ${fmt(manifest.candidate_count_after_budget)}`,
			"info",
		);
	} else if (manifest.runtime_overload_pruned) {
		pushItem(
			"旧版裁剪",
			`上限 ${fmt(manifest.runtime_candidate_limit)}`,
			"warning",
		);
	}
	if (manifest.stale_snapshot) {
		pushItem("展示快照滞后", "是", "warning");
	}
	return items;
}

function renderDecisionSignalCards(signals, type = "hunt") {
	const list = Array.isArray(signals) ? signals : [];
	if (list.length === 0) {
		return `<div class="decision-empty">暂无${type === "avoid" ? "阻断" : "寻机"}信号</div>`;
	}
	return `<div class="decision-signal-grid">${list
		.map((signal) => {
			const code = signal.strategy_code || "";
			const name = signal.strategy_name || getStrategyDisplayName(code);
			const desc = getStrategyDescription(code);
			const statusMeta =
				type === "avoid"
					? {
							label: "已命中",
							badgeClass: "badge--avoid",
							hint: "阻断或退出依据",
						}
					: getHuntSignalStatusMeta(signal.status);
			const detail = signal.detail || {};
			const detailEntries = Object.entries(detail).filter(
				([, value]) => value != null && value !== "",
			);
			const scoreText = signal.score != null ? fmtNumber(signal.score, 3) : "—";
			const reasonText =
				signal.reason ||
				(type === "avoid" ? "已触发规避条件" : statusMeta.hint);
			return `<article class="decision-signal-card">
				<div class="decision-signal-card__head">
					<div class="decision-signal-card__title">
						<strong>${escapeHtml(name)}</strong>
						${code ? `<span class="decision-signal-card__code">${escapeHtml(code)}</span>` : ""}
					</div>
					<div class="decision-signal-card__meta">
						<span class="badge ${statusMeta.badgeClass}">${escapeHtml(statusMeta.label)}</span>
						<span class="decision-score">评分 ${escapeHtml(scoreText)}</span>
					</div>
				</div>
				${desc ? `<div class="decision-signal-card__desc">${escapeHtml(desc)}</div>` : ""}
				<div class="decision-signal-card__reason">
					<span class="decision-inline-label">原因</span>
					<span>${escapeHtml(reasonText)}</span>
				</div>
				${
					detailEntries.length > 0
						? `<div class="decision-signal-detail-list">${detailEntries
								.map(([key, value]) => {
									const meta =
										typeof FACTOR_META !== "undefined"
											? FACTOR_META[key]
											: null;
									const label = getSnapshotFieldLabel(key, meta || {});
									return `<div class="decision-signal-detail-item">
							<span class="decision-signal-detail-key">${escapeHtml(label)}</span>
							<span class="decision-signal-detail-value">${escapeHtml(formatSnapshotValue(key, value, meta || {}))}</span>
						</div>`;
								})
								.join("")}</div>`
						: ""
				}
			</article>`;
		})
		.join("")}</div>`;
}

function renderDecisionManifestSummary(manifest = {}) {
	const items = getDecisionDrawerAvailabilityItems(manifest);
	if (items.length === 0) {
		return `<div class="decision-empty">暂无可用于判断策略组可用性的口径信息</div>`;
	}
	return `<div class="decision-manifest-grid">${items
		.map(
			(
				item,
			) => `<div class="decision-manifest-card decision-manifest-card--${escapeHtml(item.tone)}">
				<span>${escapeHtml(item.label)}</span>
				<strong>${escapeHtml(item.value)}</strong>
			</div>`,
		)
		.join("")}</div>`;
}

function getDecisionDrawerTradeTitle(trade) {
	if (!trade) return "决策详情";
	const symbol = formatSnapshotSymbol(trade.symbol || "");
	const direction =
		trade.direction === "buy"
			? "买入"
			: trade.direction === "sell"
				? "卖出"
				: fmt(trade.direction);
	return `${symbol} · ${direction}`;
}

function getDecisionDrawerTradeHeader(trade) {
	const direction =
		trade.direction === "buy"
			? "买入"
			: trade.direction === "sell"
				? "卖出"
				: fmt(trade.direction);
	const status = getOrderStatusDisplay(trade.order_status);
	return {
		title: getDecisionDrawerTradeTitle(trade),
		meta: [trade.symbol, direction, status].filter(Boolean).join("｜"),
	};
}

function renderDecisionDetailButton(trade) {
	const disabled = !trade?.decision_snapshot;
	const label = disabled ? "无决策详情" : "决策详情";
	const title = disabled ? "该记录暂无决策快照" : "打开右侧决策详情抽屉";
	return `<button type="button" class="decision-detail-btn${disabled ? " is-disabled" : ""}" data-decision-trade-id="${escapeHtml(String(trade.id))}" ${disabled ? 'disabled aria-disabled="true"' : `title="${escapeHtml(title)}"`}>
		${escapeHtml(label)}
	</button>`;
}

function syncBodyScrollLock() {
	const shouldLock = state.decisionDrawerOpen;
	document.body.classList.toggle("is-drawer-open", shouldLock);
}

function renderDecisionDrawerContent(trade) {
	const drawer = document.getElementById("snapshot-drawer-body");
	if (!drawer) return;
	drawer.className = "drawer-body decision-drawer__body";
	const snapshot = trade?.decision_snapshot || null;
	const manifest = state.activeSessionDetail?.input_manifest || {};
	const header = getDecisionDrawerTradeHeader(trade);
	const action = String(snapshot?.final_action || "").toUpperCase();
	const actionLabel = action ? getSnapshotActionLabel(action) : "未知动作";
	const threshold = getTradeDecisionThreshold(snapshot);
	const score = snapshot?.final_score;
	const summary = buildSnapshotConclusionText(snapshot || {}, action);
	const huntSignals = snapshot?.hunt_signals || [];
	const avoidHits = snapshot?.avoid_hits || [];
	const triggerName = getTradeTriggerDisplay(
		trade?.trigger_strategy_code,
		trade?.trigger_strategy_name,
	);
	const triggerDesc = trade?.trigger_strategy_code
		? getStrategyDescription(trade.trigger_strategy_code)
		: "";
	if (!state.snapshotDrawerTemplate) {
		state.snapshotDrawerTemplate = drawer.innerHTML;
	}
	drawer.innerHTML = `
		<section class="decision-summary-card decision-summary-card--compact">
			<div class="decision-summary-card__top">
				<div>
					<div class="decision-summary-card__label">标的与方向</div>
					<div class="decision-summary-card__title">${escapeHtml(header.title)}</div>
				</div>
				<span class="badge ${action.includes("BLOCK") || action.includes("REJECT") ? "badge--avoid" : "badge--hunt"}">${escapeHtml(actionLabel)}</span>
			</div>
			<div class="decision-summary-card__desc">${escapeHtml(header.meta)}</div>
		</section>
		<section class="decision-summary-card">
			<div class="decision-summary-card__top">
				<div>
					<div class="decision-summary-card__label">触发策略</div>
					<div class="decision-summary-card__title">${escapeHtml(triggerName)}</div>
				</div>
				<span class="badge ${action.includes("BLOCK") || action.includes("REJECT") ? "badge--avoid" : "badge--hunt"}">${escapeHtml(actionLabel)}</span>
			</div>
			${triggerDesc ? `<div class="decision-summary-card__desc">${escapeHtml(triggerDesc)}</div>` : ""}
			<div class="decision-summary-card__metrics">
				<div><span>最终动作</span><strong>${escapeHtml(actionLabel)}</strong></div>
				<div><span>综合分</span><strong>${score != null ? escapeHtml(fmtNumber(score, 3)) : "—"}</strong></div>
				<div><span>阈值</span><strong>${threshold != null ? escapeHtml(fmtNumber(threshold, 3)) : "—"}</strong></div>
			</div>
			<div class="decision-summary-card__conclusion">${escapeHtml(summary || "—")}</div>
		</section>
		<section class="decision-section">
			<div class="decision-section__header"><h5>策略可用性口径</h5></div>
			${renderDecisionManifestSummary(manifest)}
		</section>
		<section class="decision-section">
			<div class="decision-section__header"><h5>Hunt 信号</h5><span class="decision-section__count">${escapeHtml(String(huntSignals.length))}</span></div>
			${renderDecisionSignalCards(huntSignals, "hunt")}
		</section>
		<section class="decision-section">
			<div class="decision-section__header"><h5>Avoid 命中</h5><span class="decision-section__count">${escapeHtml(String(avoidHits.length))}</span></div>
			${renderDecisionSignalCards(avoidHits, "avoid")}
		</section>`;
	document.getElementById("snapshot-drawer-title").textContent = header.title;
}

function openDecisionDrawer(tradeId) {
	const trade = state.activeSessionTradesById?.[tradeId];
	if (!trade) return;
	const drawer = document.getElementById("snapshot-drawer");
	const backdrop = document.getElementById("snapshot-drawer-backdrop");
	if (!drawer || !backdrop) return;
	state.decisionDrawerLastFocus = document.activeElement;
	state.activeDecisionTradeId = tradeId;
	renderDecisionDrawerContent(trade);
	drawer.style.display = "";
	backdrop.style.display = "";
	drawer.classList.add("is-open");
	backdrop.classList.add("is-open");
	state.decisionDrawerOpen = true;
	syncBodyScrollLock();
	requestAnimationFrame(() => {
		document.getElementById("snapshot-drawer-close")?.focus();
	});
}

function closeDecisionDrawer() {
	closeSnapshotDrawer();
}

function renderTradeDecisionSnapshot(trade) {
	return renderDecisionDetailButton(trade);
}

function getTradeRejectReason(trade) {
	if (!trade || typeof trade !== "object") return "";
	if (trade.rejection_reason) return String(trade.rejection_reason);
	return "";
}

function getTradeRejectDetail(trade) {
	if (!trade || typeof trade !== "object") return "";
	if (trade.ord_rej_reason_detail) return String(trade.ord_rej_reason_detail);
	return "";
}

function summarizeSessionTrades(trades) {
	const groupedRejected = new Map();
	const rows = [];
	(trades || []).forEach((trade) => {
		const isRejected = trade.order_status === "rejected";
		if (!isRejected) {
			rows.push({ kind: "single", trade });
			return;
		}
		const key = [
			trade.symbol,
			trade.direction,
			trade.order_status,
			trade.trigger_strategy_code || "",
			trade.quantity || 0,
			getTradeRejectReason(trade),
		].join("|");
		const existing = groupedRejected.get(key);
		const submittedPrice =
			trade.submitted_price != null ? Number(trade.submitted_price) : null;
		const rejectReason = getTradeRejectReason(trade);
		if (!existing) {
			const summary = {
				kind: "rejected_group",
				latestTradeId: trade.id,
				symbol: trade.symbol,
				direction: trade.direction,
				triggerStrategyCode: trade.trigger_strategy_code,
				triggerStrategyName: trade.trigger_strategy_name,
				quantity: trade.quantity,
				count: 1,
				latestAt: trade.created_at,
				earliestAt: trade.created_at,
				minPrice: submittedPrice,
				maxPrice: submittedPrice,
				rejectReason,
			};
			groupedRejected.set(key, summary);
			rows.push(summary);
			return;
		}
		existing.count += 1;
		existing.earliestAt = trade.created_at;
		if (submittedPrice != null) {
			existing.minPrice =
				existing.minPrice == null
					? submittedPrice
					: Math.min(existing.minPrice, submittedPrice);
			existing.maxPrice =
				existing.maxPrice == null
					? submittedPrice
					: Math.max(existing.maxPrice, submittedPrice);
		}
	});
	return rows;
}

function formatTradePriceDisplay(item) {
	if (item.kind === "rejected_group") {
		if (item.minPrice == null && item.maxPrice == null) return "-";
		if (item.minPrice === item.maxPrice) return fmtNumber(item.maxPrice, 2);
		return `${fmtNumber(item.minPrice, 2)} ~ ${fmtNumber(item.maxPrice, 2)}`;
	}
	const trade = item.trade;
	return fmtNumber(trade.filled_price ?? trade.submitted_price, 2);
}

function formatTradeQuantityDisplay(item) {
	if (item.kind === "rejected_group") {
		return item.count > 1
			? `${fmt(item.quantity)} × ${item.count} 次`
			: fmt(item.quantity);
	}
	const trade = item.trade;
	const displayQty =
		trade.order_status === "filled"
			? (trade.filled_quantity ?? trade.quantity)
			: trade.quantity;
	return fmt(displayQty);
}

function updateSessionRecordTabButtons() {
	["fills", "orders", "open_orders", "rejected", "attribution"].forEach(
		(tab) => {
			const button = document.getElementById(
				`pt-record-tab-${tab.replaceAll("_", "-")}`,
			);
			if (button) {
				button.classList.toggle("is-active", state.sessionRecordTab === tab);
			}
		},
	);
}

function _toggleAttributionPaneVisibility() {
	const tradesPane = document.getElementById("pt-trades-pane");
	const attributionPane = document.getElementById("pt-attribution-pane");
	const isAttribution = state.sessionRecordTab === "attribution";
	if (tradesPane) tradesPane.style.display = isAttribution ? "none" : "";
	if (attributionPane)
		attributionPane.style.display = isAttribution ? "" : "none";
}

function switchSessionRecordTab(tab) {
	state.sessionRecordTab = tab;
	updateSessionRecordTabButtons();
	_toggleAttributionPaneVisibility();
	if (tab === "attribution") {
		if (state.activeSessionId != null) {
			loadSessionAttribution(state.activeSessionId);
		}
	} else {
		renderSessionTradeRecords(state.activeSessionTrades || []);
	}
}

// ═══════════════════════════════════════════════════════════
// Session 详情 - 策略归因 Tab（任务 #6 - A）
// ═══════════════════════════════════════════════════════════

const ATTRIBUTION_CHART_PALETTE = [
	"#3b82f6",
	"#10b981",
	"#f59e0b",
	"#8b5cf6",
	"#ef4444",
	"#06b6d4",
	"#ec4899",
	"#84cc16",
	"#f97316",
	"#6366f1",
	"#94a3b8", // unattributed
];

async function loadSessionAttribution(sessionId) {
	const statusEl = document.getElementById("pt-attribution-status");
	const warningsEl = document.getElementById("pt-attribution-warnings");
	if (statusEl) statusEl.textContent = "加载中…";
	if (warningsEl) warningsEl.innerHTML = "";
	try {
		const [kpi, daily] = await Promise.all([
			API.get(`/paper-trading/sessions/${sessionId}/strategy-attribution`),
			API.get(
				`/paper-trading/sessions/${sessionId}/strategy-attribution/daily`,
			),
		]);
		renderAttributionKpiTable(sessionId, kpi.rows || []);
		renderAttributionStackedBar(daily.rows || []);
		if (statusEl) {
			const n = (kpi.rows || []).length;
			statusEl.textContent =
				n === 0
					? "暂无归因数据"
					: `${n} 个策略 · 方法 ${kpi.attribution_method}`;
		}
	} catch (err) {
		console.error("Attribution load error:", err);
		if (warningsEl) {
			warningsEl.innerHTML = `<div class="comparison-warning-item">归因数据加载失败：${fmt(String(err.message || err))}</div>`;
		}
		if (statusEl) statusEl.textContent = "加载失败";
	}
	// 关闭按钮
	const closeBtn = document.getElementById("pt-attribution-drilldown-close");
	if (closeBtn && !closeBtn._bound) {
		closeBtn._bound = true;
		closeBtn.addEventListener("click", () => {
			document.getElementById("pt-attribution-drilldown").style.display =
				"none";
		});
	}
}

function renderAttributionKpiTable(sessionId, rows) {
	const tbody = document.getElementById("pt-attribution-kpi-body");
	if (!tbody) return;
	if (!rows || rows.length === 0) {
		tbody.innerHTML =
			'<tr><td class="empty-row" colspan="10">暂无归因数据</td></tr>';
		return;
	}
	tbody.innerHTML = rows
		.map((r) => {
			const codeLabel = r.strategy_name
				? `<div class="comparison-kpi-group">${fmt(r.strategy_name)}</div>
				   <div class="comparison-kpi-sub">${fmt(r.strategy_code)}</div>`
				: `<div class="comparison-kpi-group">${fmt(r.strategy_code)}</div>`;
			return `
			<tr class="attribution-kpi-row" data-strategy-code="${fmt(r.strategy_code)}">
				<td>${codeLabel}</td>
				<td class="numeric ${toneClass(r.cumulative_net_pnl)}">${fmtCurrency(r.cumulative_net_pnl)}</td>
				<td class="numeric ${toneClass(r.cumulative_gross_pnl)}">${fmtCurrency(r.cumulative_gross_pnl)}</td>
				<td class="numeric">${fmt(r.trade_count)}</td>
				<td class="numeric">${fmtPctOrDash(r.win_rate)}</td>
				<td class="numeric tone-positive">${fmtCurrency(r.avg_profit)}</td>
				<td class="numeric tone-negative">${fmtCurrency(r.avg_loss)}</td>
				<td class="numeric tone-positive">${fmtCurrency(r.max_single_gain)}</td>
				<td class="numeric tone-negative">${fmtCurrency(r.max_single_loss)}</td>
				<td class="numeric">${fmtNumberOrDash(r.sharpe, 2)}</td>
			</tr>`;
		})
		.join("");
	tbody.querySelectorAll(".attribution-kpi-row").forEach((tr) => {
		tr.addEventListener("click", () => {
			const code = tr.dataset.strategyCode;
			loadAttributionDrilldown(sessionId, code);
		});
	});
}

function renderAttributionStackedBar(daily) {
	const container = document.getElementById("pt-attribution-chart");
	if (!container || !window.echarts) return;
	if (!daily || daily.length === 0) {
		const chart = echarts.getInstanceByDom(container);
		if (chart) chart.clear();
		return;
	}
	const chart = echarts.getInstanceByDom(container) || echarts.init(container);

	// 收集所有日期 + 策略
	const dates = Array.from(new Set(daily.map((d) => d.trade_date))).sort();
	const codes = Array.from(new Set(daily.map((d) => d.strategy_code))).sort();
	const map = new Map();
	for (const r of daily)
		map.set(`${r.trade_date}::${r.strategy_code}`, r.net_pnl);

	const series = codes.map((code, idx) => ({
		name: code,
		type: "bar",
		stack: "pnl",
		data: dates.map((d) => map.get(`${d}::${code}`) ?? 0),
		itemStyle: {
			color:
				code === "unattributed"
					? "#94a3b8"
					: ATTRIBUTION_CHART_PALETTE[idx % ATTRIBUTION_CHART_PALETTE.length],
		},
	}));

	chart.setOption(
		{
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow" },
				formatter(params) {
					if (!params || !params.length) return "-";
					const lines = [params[0].axisValue];
					let total = 0;
					for (const p of params) {
						if (p.value === 0) continue;
						lines.push(`${p.marker}${p.seriesName}: ${fmtCurrency(p.value)}`);
						total += Number(p.value || 0);
					}
					lines.push(`<b>合计</b>: ${fmtCurrency(total)}`);
					return lines.join("<br/>");
				},
			},
			legend: { type: "scroll", top: 0, textStyle: { fontSize: 11 } },
			grid: { left: 60, right: 30, top: 40, bottom: 30 },
			xAxis: { type: "category", data: dates, axisLabel: { fontSize: 11 } },
			yAxis: {
				type: "value",
				axisLabel: {
					fontSize: 11,
					formatter(value) {
						return Number(value).toLocaleString("zh-CN");
					},
				},
			},
			series,
		},
		true,
	);
	requestAnimationFrame(() => chart.resize());
}

async function loadAttributionDrilldown(sessionId, strategyCode) {
	const panel = document.getElementById("pt-attribution-drilldown");
	const titleEl = document.getElementById("pt-attribution-drilldown-title");
	const tbody = document.getElementById("pt-attribution-drilldown-body");
	if (!panel || !tbody) return;
	panel.style.display = "";
	titleEl.textContent = `策略 ${strategyCode} 的 trade 列表`;
	tbody.innerHTML = '<tr><td class="empty-row" colspan="8">加载中…</td></tr>';
	try {
		const params = new URLSearchParams({ strategy_code: strategyCode });
		const data = await API.get(
			`/paper-trading/sessions/${sessionId}/trades?${params}`,
		);
		const rows = data.items || [];
		if (rows.length === 0) {
			tbody.innerHTML =
				'<tr><td class="empty-row" colspan="8">该策略下暂无 trade</td></tr>';
			return;
		}
		tbody.innerHTML = rows
			.map((trade) => {
				const dirLabel =
					trade.direction === "buy"
						? "买入"
						: trade.direction === "sell"
							? "卖出"
							: fmt(trade.direction);
				return `
				<tr>
					<td>${fmtDateTime(trade.filled_at || trade.created_at)}</td>
					<td>${dirLabel}</td>
					<td>${fmt(trade.symbol)}</td>
					<td class="numeric">${fmt(trade.filled_quantity || trade.quantity)}</td>
					<td class="numeric">${fmtNumber(trade.filled_price ?? trade.submitted_price, 2)}</td>
					<td class="numeric ${toneClass(trade.gross_pnl)}">${fmtCurrency(trade.gross_pnl)}</td>
					<td class="numeric ${toneClass(trade.net_pnl)}">${fmtCurrency(trade.net_pnl)}</td>
					<td>${getOrderStatusDisplay(trade.order_status)}</td>
				</tr>`;
			})
			.join("");
	} catch (err) {
		console.error("Drilldown error:", err);
		tbody.innerHTML = `<tr><td class="empty-row" colspan="8">加载失败：${fmt(String(err.message || err))}</td></tr>`;
	}
}

function renderSessionTradeRecords(trades) {
	const head = document.getElementById("pt-records-head");
	const body = document.getElementById("pt-trades-body");
	if (!head || !body) return;

	const rows = [...(trades || [])].sort(
		(a, b) =>
			new Date(b.filled_at || b.created_at || 0).getTime() -
			new Date(a.filled_at || a.created_at || 0).getTime(),
	);
	const openStatuses = new Set([
		"pending",
		"submitted",
		"pending_new",
		"partially_filled",
		"pending_cancel",
	]);
	let columns = [];
	let activeRows = [];
	let renderRow = () => "";
	let emptyText = "暂无记录";

	if (state.sessionRecordTab === "fills") {
		columns = [
			"成交时间",
			"代码",
			"名称",
			"方向",
			"数量",
			"成交价",
			"成交金额",
			"决策详情",
		];
		activeRows = rows.filter((trade) => Number(trade.filled_quantity || 0) > 0);
		emptyText = "暂无成交记录";
		renderRow = (trade) => {
			const filledQuantity = Number(
				trade.filled_quantity || trade.quantity || 0,
			);
			const filledPrice = Number(
				trade.filled_price || trade.submitted_price || 0,
			);
			const amount =
				filledQuantity > 0 && filledPrice > 0
					? filledQuantity * filledPrice
					: null;
			return `
	      <tr>
	        <td>${fmtDateTime(trade.filled_at || trade.created_at)}</td>
	        <td>${fmt(trade.symbol)}</td>
	        <td>${fmtStockName(trade.symbol)}</td>
	        <td>${trade.direction === "buy" ? "买入" : trade.direction === "sell" ? "卖出" : fmt(trade.direction)}</td>
	        <td>${fmt(filledQuantity)}</td>
	        <td>${fmtNumber(trade.filled_price ?? trade.submitted_price, 2)}</td>
	        <td>${fmtCurrency(amount)}</td>
	        <td>${renderDecisionDetailButton(trade)}</td>
	      </tr>`;
		};
	} else if (state.sessionRecordTab === "orders") {
		columns = [
			"委托时间",
			"代码",
			"名称",
			"方向",
			"状态",
			"委托价",
			"委托量",
			"已成",
			"决策详情",
		];
		activeRows = rows.filter(
			(trade) =>
				!["rejected", "price_rejected", "bridge_error"].includes(
					trade.order_status,
				),
		);
		emptyText = "暂无委托记录";
		renderRow = (trade) => `
	      <tr>
	        <td>${fmtDateTime(trade.created_at)}</td>
	        <td>${fmt(trade.symbol)}</td>
	        <td>${fmtStockName(trade.symbol)}</td>
	        <td>${trade.direction === "buy" ? "买入" : trade.direction === "sell" ? "卖出" : fmt(trade.direction)}</td>
	        <td>${getOrderStatusDisplay(trade.order_status)}</td>
	        <td>${fmtNumber(trade.submitted_price ?? trade.filled_price, 2)}</td>
	        <td>${fmt(trade.quantity)}</td>
	        <td>${fmt(trade.filled_quantity)}</td>
	        <td>${renderDecisionDetailButton(trade)}</td>
	      </tr>`;
	} else if (state.sessionRecordTab === "open_orders") {
		columns = [
			"委托时间",
			"代码",
			"名称",
			"方向",
			"状态",
			"委托价",
			"委托量",
			"已成",
			"决策详情",
		];
		activeRows = rows.filter((trade) => openStatuses.has(trade.order_status));
		emptyText = "暂无未结委托";
		renderRow = (trade) => `
	      <tr>
	        <td>${fmtDateTime(trade.created_at)}</td>
	        <td>${fmt(trade.symbol)}</td>
	        <td>${fmtStockName(trade.symbol)}</td>
	        <td>${trade.direction === "buy" ? "买入" : trade.direction === "sell" ? "卖出" : fmt(trade.direction)}</td>
	        <td>${getOrderStatusDisplay(trade.order_status)}</td>
	        <td>${fmtNumber(trade.submitted_price ?? trade.filled_price, 2)}</td>
	        <td>${fmt(trade.quantity)}</td>
	        <td>${fmt(trade.filled_quantity)}</td>
	        <td>${renderDecisionDetailButton(trade)}</td>
	      </tr>`;
	} else {
		columns = [
			"时间",
			"代码",
			"名称",
			"方向",
			"状态",
			"原因",
			"委托价",
			"委托量",
			"决策详情",
		];
		activeRows = rows.filter((trade) =>
			["rejected", "price_rejected", "bridge_error"].includes(
				trade.order_status,
			),
		);
		emptyText = "暂无拒绝记录";
		renderRow = (trade) => `
	      <tr>
	        <td>${fmtDateTime(trade.created_at)}</td>
	        <td>${fmt(trade.symbol)}</td>
	        <td>${fmtStockName(trade.symbol)}</td>
	        <td>${trade.direction === "buy" ? "买入" : trade.direction === "sell" ? "卖出" : fmt(trade.direction)}</td>
	        <td>${getOrderStatusDisplay(trade.order_status)}</td>
	        <td>${escapeHtml(getTradeRejectReason(trade) || getTradeRejectDetail(trade) || "-")}</td>
	        <td>${fmtNumber(trade.submitted_price ?? trade.filled_price, 2)}</td>
	        <td>${fmt(trade.quantity)}</td>
	        <td>${renderDecisionDetailButton(trade)}</td>
	      </tr>`;
	}

	head.innerHTML = `<tr>${columns.map((label) => `<th>${label}</th>`).join("")}</tr>`;
	body.innerHTML = activeRows.length
		? activeRows.map((trade) => renderRow(trade)).join("")
		: `<tr><td colspan="${columns.length}" class="empty-row">${emptyText}</td></tr>`;
}

// ═══════════════════════════════════════════════════════════
// Session Detail
// ═══════════════════════════════════════════════════════════
function markMetricChanging(metricId, changed) {
	const strong = document.getElementById(metricId);
	const box = strong?.closest(".metric-box");
	if (!strong || !box) return;
	if (changed) {
		box.classList.add("is-changing");
		setTimeout(() => box.classList.remove("is-changing"), 420);
	}
}

function updateSessionRefreshInfo() {
	const header = document.querySelector(
		"#session-detail-panel .detail-section-header",
	);
	if (!header) return;
	let info = document.getElementById("pt-refresh-info");
	if (!info) {
		info = document.createElement("div");
		info.id = "pt-refresh-info";
		info.className = "pt-refresh-info";
		info.innerHTML =
			'<span class="pt-refresh-dot"></span><span id="pt-refresh-text">最后更新: --:--:--</span>';
		header.appendChild(info);
	}
	const text = document.getElementById("pt-refresh-text");
	if (text) {
		text.textContent = `最后更新: ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
	}
}

function renderSessionDetailTables(positions, trades) {
	const posBody = document.getElementById("pt-positions-body");
	const activePositions = (positions || []).filter(
		(p) => Number(p.quantity || 0) > 0,
	);
	if (!activePositions.length) {
		posBody.innerHTML =
			'<tr><td colspan="9" class="empty-row">暂无持仓</td></tr>';
	} else {
		posBody.innerHTML = activePositions
			.map((p) => {
				return `
      <tr>
        <td>${fmt(p.symbol)}</td>
        <td>${fmtStockName(p.symbol)}</td>
        <td>${fmt(p.quantity)}</td>
        <td>${fmt(p.sellable_quantity)}</td>
        <td>${fmtNumber(p.latest_price, 2)}</td>
        <td>${fmtNumber(p.avg_cost, 2)}</td>
        <td>${fmtCurrency(p.market_value)}</td>
        <td data-tone="${(p.unrealized_pnl || 0) >= 0 ? "positive" : "negative"}">${fmtCurrency(p.unrealized_pnl)}</td>
        <td data-tone="${(p.unrealized_pnl || 0) >= 0 ? "positive" : "negative"}">${fmtPct(p.pnl_ratio, 2)}</td>
      </tr>
    `;
			})
			.join("");
	}

	renderSessionTradeRecords(trades || []);
}

async function refreshSessionDetail(sessionId) {
	const [session, positions, trades, snapshots] = await Promise.all([
		API.get(`/paper-trading/sessions/${sessionId}`),
		API.get(`/paper-trading/sessions/${sessionId}/positions`).catch(() => ({
			items: [],
		})),
		API.get(`/paper-trading/sessions/${sessionId}/trades`).catch(() => ({
			items: [],
		})),
		API.get(`/paper-trading/sessions/${sessionId}/snapshots`).catch(() => ({
			items: [],
		})),
	]);

	document.getElementById("pt-detail-title").textContent =
		`${session.group_name || `Group #${session.group_id}`} 模拟会话`;

	const metricValues = {
		"pt-kpi-equity": fmtCurrency(session.current_equity),
		"pt-kpi-floating-pnl": fmtCurrency(session.floating_pnl),
		"pt-kpi-market-value": fmtCurrency(session.market_value),
		"pt-kpi-cash": fmtCurrency(session.available_cash),
	};

	Object.entries(metricValues).forEach(([id, value]) => {
		const el = document.getElementById(id);
		const changed =
			state.sessionMetricSnapshot[id] != null &&
			state.sessionMetricSnapshot[id] !== value;
		if (el) {
			el.textContent = value;
			markMetricChanging(id, changed);
		}
		state.sessionMetricSnapshot[id] = value;
	});
	const floatingPnlEl = document.getElementById("pt-kpi-floating-pnl");
	if (floatingPnlEl) {
		floatingPnlEl.dataset.tone =
			(session.floating_pnl || 0) >= 0 ? "positive" : "negative";
	}

	renderSessionRuntimeSummary(session);
	state.activeSessionDetail = session;
	state.activeSessionPositions = positions.items || [];
	state.activeSessionTrades = trades.items || [];
	state.activeSessionTradesById = Object.fromEntries(
		(state.activeSessionTrades || []).map((trade) => [trade.id, trade]),
	);
	updateSessionRecordTabButtons();

	renderSessionDetailTables(positions.items || [], trades.items || []);
	renderEquityChart("pt-equity-chart", snapshots.items || [], session);
	updateSessionRefreshInfo();

	return session;
}

async function showSessionDetail(sessionId) {
	state.activeSessionId = sessionId;
	state.sessionMetricSnapshot = {};
	clearSessionPollTimer();
	openSlideout("session-detail-panel", "pt-slideout-backdrop");
	saveUIState({ slideout: { type: "session", id: sessionId } });

	await ensureStrategiesLoaded();
	await ensureStockNameCache();

	try {
		const session = await refreshSessionDetail(sessionId);
		if (session.status === "active") {
			state.sessionPollTimer = setInterval(async () => {
				if (
					state.currentPage !== "paper-trading" ||
					state.activeSessionId !== sessionId
				) {
					clearSessionPollTimer();
					return;
				}
				try {
					const latest = await refreshSessionDetail(sessionId);
					if (latest.status !== "active") {
						clearSessionPollTimer();
					}
					await loadSessions();
					await loadOverview();
				} catch {
					clearSessionPollTimer();
				}
			}, 5000);
		}
	} catch (err) {
		clearSessionPollTimer();
		console.error("Session detail error:", err);
	}
}

// ═══════════════════════════════════════════════════════════
// Snapshot Drawer
// ═══════════════════════════════════════════════════════════
// 策略 code → 中文名 + 描述 映射（从 state.strategies 构建）
function getStrategyDisplayName(code) {
	const s = state.strategies.find((x) => x.code === code);
	return s ? s.name : code;
}

function getStrategyDescription(code) {
	const s = state.strategies.find((x) => x.code === code);
	return s ? s.description : "";
}

const SNAPSHOT_DETAIL_META = {
	avoid_missing_data: {
		label: "Avoid 缺失数据",
		desc: "仅记录未阻断的缺失项",
		formatter: formatStrategyCodeList,
	},
	hunt_missing_data: {
		label: "Hunt 缺失数据",
		desc: "因缺失数据未参与计分",
		formatter: formatStrategyCodeList,
	},
	avoid_policy: {
		label: "Avoid 处理策略",
		desc: "Avoid 命中后的执行动作",
		values: {
			block_only: "仅阻断开仓",
			force_exit: "触发后强制退出",
		},
	},
	weight_mode: {
		label: "权重模式",
		desc: "Hunt 得分归一化方式",
		values: {
			triggered_relative: "按已触发策略归一化",
			absolute_contribution: "按全部可评估策略归一化",
		},
	},
	has_position: {
		label: "当前持仓",
		desc: "生成快照时是否已有仓位",
	},
	action_policy: {
		label: "动作阈值配置",
		desc: "开仓/加仓/减仓/退出阈值",
	},
	weighted_sum: {
		label: "加权得分和",
		desc: "触发 Hunt 策略的加权求和",
		digits: 4,
	},
	total_weight: {
		label: "参与权重合计",
		desc: "归一化时使用的总权重",
		digits: 4,
	},
	norm_score: {
		label: "归一化得分",
		desc: "最终用于决策的 Hunt 综合评分",
		digits: 4,
	},
	threshold: {
		label: "基础阈值",
		desc: "策略组默认阈值",
		digits: 4,
	},
	open_threshold: {
		label: "开仓阈值",
		desc: "无持仓时达到后开仓",
		digits: 4,
	},
	add_threshold: {
		label: "加仓阈值",
		desc: "有持仓时达到后加仓",
		digits: 4,
	},
	reduce_threshold: {
		label: "减仓阈值",
		desc: "有持仓时低于后减仓",
		digits: 4,
	},
	exit_threshold: {
		label: "退出阈值",
		desc: "有持仓时低于后退出",
		digits: 4,
	},
	top_hunt_code: {
		label: "主导 Hunt 策略",
		desc: "本次贡献最高的 Hunt 策略",
		formatter(value) {
			if (!value) return "—";
			return `${getStrategyDisplayName(value)}（${value}）`;
		},
	},
};

function escapeHtml(value) {
	return String(value)
		.replaceAll("&", "&amp;")
		.replaceAll("<", "&lt;")
		.replaceAll(">", "&gt;")
		.replaceAll('"', "&quot;")
		.replaceAll("'", "&#39;");
}

function isPlainObject(value) {
	return Object.prototype.toString.call(value) === "[object Object]";
}

function formatStrategyCodeList(value) {
	const items = Array.isArray(value) ? value : [value];
	const formatted = items
		.filter(Boolean)
		.map((code) => `${getStrategyDisplayName(code)}（${code}）`);
	return formatted.length > 0 ? formatted.join("、") : "—";
}

function getSnapshotFieldLabel(key, meta = {}) {
	if (meta.label) return meta.label;
	if (!key) return "明细";
	const normalized = String(key).replace(/[_-]+/g, " ").trim();
	return normalized ? `明细：${normalized}` : "明细";
}

function formatSnapshotSymbol(symbol) {
	const name = fmtStockName(symbol);
	return name && name !== "-" ? `${name}（${symbol}）` : symbol;
}

function getSnapshotActionLabel(action) {
	const actionLabels = {
		PASS: "触发买入",
		BUY: "买入",
		OPEN: "开仓",
		SELL: "卖出",
		EXIT: "平仓",
		ADD: "加仓",
		REDUCE: "减仓",
		BLOCK: "阻断",
		BLOCK_NEW_ENTRY: "阻断开仓",
		HOLD: "持有",
	};
	return actionLabels[action] || action || "未知动作";
}

function buildSnapshotConclusionText(snapshot, action) {
	const label = getSnapshotActionLabel(action);
	const avoidNames = (snapshot.avoid_hits || [])
		.map(
			(item) =>
				item.strategy_name || getStrategyDisplayName(item.strategy_code),
		)
		.filter(Boolean);
	if (action === "BLOCK_NEW_ENTRY" && avoidNames.length > 0) {
		return `${label}：${avoidNames.join("、")}`;
	}
	if (snapshot.reason_summary) {
		return `${label}：${snapshot.reason_summary}`;
	}
	return label;
}

function getHuntSignalStatusMeta(status) {
	const normalized = (status || "").toLowerCase();
	if (normalized === "triggered") {
		return {
			label: "已触发",
			badgeClass: "badge--hunt",
			hint: "已参与综合评分",
		};
	}
	if (normalized === "missing_data") {
		return {
			label: "数据缺失",
			badgeClass: "badge--experimental",
			hint: "因缺失数据未计分",
		};
	}
	if (normalized === "not_triggered") {
		return {
			label: "未触发",
			badgeClass: "badge--disabled",
			hint: "已评估，未参与综合评分",
		};
	}
	return {
		label: "状态未知",
		badgeClass: "badge--disabled",
		hint: "未提供状态信息",
	};
}

function formatSnapshotValue(key, value, meta = {}) {
	if (meta.formatter) return meta.formatter(value);
	if (value == null || value === "") return "—";
	if (typeof value === "boolean") return value ? "是" : "否";
	if (typeof value === "number") {
		const digits = meta.digits ?? 4;
		return Number(value).toFixed(digits);
	}
	if (Array.isArray(value)) {
		if (value.length === 0) return "—";
		return value.map((item) => formatSnapshotValue(key, item)).join("、");
	}
	if (isPlainObject(value)) {
		const nested = Object.entries(value)
			.filter(([, nestedValue]) => nestedValue != null && nestedValue !== "")
			.map(([nestedKey, nestedValue]) => {
				const nestedMeta = SNAPSHOT_DETAIL_META[nestedKey] || {};
				const nestedLabel = getSnapshotFieldLabel(nestedKey, nestedMeta);
				return `${nestedLabel}：${formatSnapshotValue(nestedKey, nestedValue, nestedMeta)}`;
			});
		return nested.length > 0 ? nested.join("；") : "—";
	}
	if (meta.values && meta.values[value] != null) return meta.values[value];
	return String(value);
}

function createSnapshotRows(data, metaMap) {
	return Object.entries(data).map(([key, value]) => {
		const meta = metaMap[key] || {};
		const displayValue = formatSnapshotValue(key, value, meta);
		const isNumericValue = typeof value === "number";
		return {
			label: getSnapshotFieldLabel(key, meta),
			desc: meta.desc || "—",
			value: displayValue,
			valueType: isNumericValue ? "number" : "text",
		};
	});
}

function renderSnapshotDetailGroup(title, leadingLabel, items) {
	if (items.length === 0) return "";
	return `<section class="snapshot-subsection">
		<h6 class="snapshot-subsection-title">${escapeHtml(title)}</h6>
		<div class="snapshot-factor-table">
			<div class="snapshot-factor-row snapshot-factor-row--head">
				<span class="factor-strategy">${escapeHtml(leadingLabel)}</span>
				<span class="factor-name">说明</span>
				<span class="factor-value factor-value--text">取值</span>
			</div>
			${items
				.map(
					(item) => `<div class="snapshot-factor-row">
					<span class="factor-strategy">${escapeHtml(item.label)}</span>
					<span class="factor-name">${escapeHtml(item.desc)}</span>
					<span class="factor-value${item.valueType === "text" ? " factor-value--text" : ""}">${escapeHtml(item.value)}</span>
				</div>`,
				)
				.join("")}
		</div>
	</section>`;
}

async function openSnapshotDrawer(tradeId, sourceType, sourceId) {
	const drawer = document.getElementById("snapshot-drawer");
	const backdrop = document.getElementById("snapshot-drawer-backdrop");
	drawer.style.display = "";
	backdrop.style.display = "";
	drawer.classList.add("is-open");
	backdrop.classList.add("is-open");
	state.snapshotOpen = true;
	state.decisionDrawerOpen = false;
	document.body.classList.add("is-drawer-open");
	document.getElementById("snapshot-drawer-body").className = "drawer-body";

	document.getElementById("snapshot-drawer-title").textContent =
		`交易 #${tradeId} 决策快照`;
	document.getElementById("snapshot-conclusion-text").textContent = "加载中…";
	document.getElementById("snapshot-conclusion-meta").textContent = "";
	document.getElementById("snapshot-conclusion").className =
		"snapshot-conclusion";
	document.getElementById("snapshot-conclusion-icon").textContent = "";
	document.getElementById("snapshot-avoid-section").style.display = "none";
	document.getElementById("snapshot-hunt-list").innerHTML = "";
	document.getElementById("snapshot-factors-body").innerHTML = "";

	// 确保策略列表已加载（用于名称映射）
	await ensureStrategiesLoaded();
	await ensureStockNameCache();

	// 调用真实决策快照 API
	const apiPath = `/paper-trading/sessions/${sourceId}/trades/${tradeId}/decision-snapshot`;

	try {
		const snapshot = await API.get(apiPath);
		renderSnapshotData(snapshot, sourceType, tradeId);
	} catch (err) {
		document.getElementById("snapshot-conclusion").className =
			"snapshot-conclusion";
		document.getElementById("snapshot-conclusion-icon").textContent = "⚠️";
		document.getElementById("snapshot-conclusion-text").textContent =
			"未找到决策快照";
		document.getElementById("snapshot-conclusion-meta").textContent =
			err.message || "该交易无关联的决策记录";
	}
}

function renderSnapshotData(snapshot, sourceType, tradeId) {
	const conclusion = document.getElementById("snapshot-conclusion");
	const conclusionIcon = document.getElementById("snapshot-conclusion-icon");
	const conclusionText = document.getElementById("snapshot-conclusion-text");
	const conclusionMeta = document.getElementById("snapshot-conclusion-meta");

	// 结论层
	const action = (snapshot.final_action || "").toUpperCase();
	const isBuy =
		action.includes("BUY") || action.includes("OPEN") || action === "PASS";
	const isBlock =
		action.includes("BLOCK") ||
		action.includes("AVOID") ||
		action.includes("REJECT");
	conclusion.className = `snapshot-conclusion ${isBlock ? "is-block" : "is-pass"}`;
	conclusionIcon.textContent = isBlock ? "⛔" : "✅";
	conclusionText.textContent = buildSnapshotConclusionText(snapshot, action);
	const scoreText =
		snapshot.final_score != null
			? `综合评分: ${Number(snapshot.final_score).toFixed(3)}`
			: "";
	const metaParts = [formatSnapshotSymbol(snapshot.symbol)];
	if (scoreText) metaParts.push(scoreText);
	metaParts.push(fmtDateTime(snapshot.decision_time));
	conclusionMeta.textContent = metaParts.join(" | ");

	// Avoid 阻断区
	const avoidSection = document.getElementById("snapshot-avoid-section");
	const avoidList = document.getElementById("snapshot-avoid-list");
	const avoidHits = snapshot.avoid_hits || [];
	if (avoidHits.length > 0) {
		avoidSection.style.display = "";
		avoidList.innerHTML = avoidHits
			.map((a) => {
				const name = a.strategy_name || getStrategyDisplayName(a.strategy_code);
				const desc = getStrategyDescription(a.strategy_code);
				return `<div class="snapshot-avoid-item">
					<div class="avoid-header"><strong>${escapeHtml(name)}</strong><span class="badge badge--avoid">触发</span></div>
					${desc ? `<div class="avoid-desc">${escapeHtml(desc)}</div>` : ""}
					${a.reason ? `<div class="avoid-reason"><span class="snapshot-inline-label">命中依据</span><span>${escapeHtml(a.reason)}</span></div>` : ""}
				</div>`;
			})
			.join("");
	} else {
		avoidSection.style.display = "none";
	}

	// Hunt 评分区
	const huntList = document.getElementById("snapshot-hunt-list");
	const huntSignals = snapshot.hunt_signals || [];
	if (huntSignals.length > 0) {
		huntList.innerHTML = `<div class="snapshot-hunt-table">
			<div class="snapshot-hunt-head">
				<span>策略</span>
				<span>状态 / 评分（0~1）</span>
				<span>信号说明</span>
			</div>
			${huntSignals
				.map((h) => {
					const name =
						h.strategy_name || getStrategyDisplayName(h.strategy_code);
					const desc = getStrategyDescription(h.strategy_code);
					const statusMeta = getHuntSignalStatusMeta(h.status);
					const score = h.score != null ? Number(h.score) : null;
					const pct =
						score != null ? Math.min(100, Math.max(0, score * 100)) : 0;
					return `<div class="snapshot-hunt-row">
					<div class="hunt-col">
						<span class="hunt-name">${escapeHtml(name)}</span>
						${desc ? `<div class="hunt-desc">${escapeHtml(desc)}</div>` : ""}
					</div>
					<div class="hunt-col hunt-col--score">
						<div class="hunt-score-line">
							<span class="badge ${statusMeta.badgeClass}">${statusMeta.label}</span>
							<span class="hunt-score${score == null ? " hunt-score--muted" : ""}">${score == null ? "—" : score.toFixed(3)}</span>
						</div>
						${score != null ? `<div class="snapshot-hunt-bar"><div class="snapshot-hunt-bar-fill" style="width:${pct}%"></div></div>` : ""}
						<div class="hunt-score-hint">${score != null ? "数值越高，贡献越强" : statusMeta.hint}</div>
					</div>
					<div class="hunt-col">
						<div class="hunt-reason${h.reason ? "" : " hunt-reason--muted"}">${escapeHtml(h.reason || "未提供触发说明")}</div>
					</div>
				</div>`;
				})
				.join("")}
		</div>`;
	} else {
		huntList.innerHTML =
			'<div style="font-size:13px;color:var(--text-muted)">无 Hunt 信号</div>';
	}

	// 补充明细（底层因子 + 决策上下文）
	const factorsBody = document.getElementById("snapshot-factors-body");
	const detail = snapshot.detail || {};
	const factorData = detail.factor_snapshot || detail.factors || {};
	const contextData = Object.fromEntries(
		Object.entries(detail).filter(
			([key]) =>
				!["factor_snapshot", "factors", "hunt_signals", "avoid_hits"].includes(
					key,
				),
		),
	);
	const factorRows = createSnapshotRows(factorData, FACTOR_META);
	const contextRows = createSnapshotRows(contextData, SNAPSHOT_DETAIL_META);
	if (factorRows.length > 0 || contextRows.length > 0) {
		factorsBody.innerHTML = `${renderSnapshotDetailGroup("底层因子", "因子", factorRows)}${renderSnapshotDetailGroup("决策上下文", "字段", contextRows)}`;
	} else {
		factorsBody.innerHTML =
			'<div style="font-size:13px;color:var(--text-muted);padding:8px 0">暂无补充明细</div>';
	}
}

function closeSnapshotDrawer() {
	const drawer = document.getElementById("snapshot-drawer");
	const backdrop = document.getElementById("snapshot-drawer-backdrop");
	if (drawer) {
		drawer.style.display = "none";
		drawer.classList.remove("is-open");
	}
	if (backdrop) {
		backdrop.style.display = "none";
		backdrop.classList.remove("is-open");
	}
	const body = document.getElementById("snapshot-drawer-body");
	if (body && state.snapshotDrawerTemplate) {
		body.innerHTML = state.snapshotDrawerTemplate;
	}
	state.snapshotOpen = false;
	state.decisionDrawerOpen = false;
	state.activeDecisionTradeId = null;
	document.body.classList.remove("is-drawer-open");
	document.getElementById("snapshot-drawer-title").textContent = "-";
	const lastFocus = state.decisionDrawerLastFocus;
	state.decisionDrawerLastFocus = null;
	if (lastFocus && typeof lastFocus.focus === "function") {
		lastFocus.focus();
	}
}

// ═══════════════════════════════════════════════════════════
// Wizard (Strategy Group Creation)
// ═══════════════════════════════════════════════════════════
function openWizard() {
	state.wizardStep = 1;
	state.wizardData = {
		name: "",
		description: "",
		selectedStrategies: [],
		memberWeights: {},
		memberParams: {},
		groupParams: {},
	};
	renderWizardStep();
	document.getElementById("wizard-dialog").style.display = "";
	document.getElementById("wizard-backdrop").style.display = "";
	loadWizardPools();
}

function closeWizard() {
	document.getElementById("wizard-dialog").style.display = "none";
	document.getElementById("wizard-backdrop").style.display = "none";
}

async function loadWizardPools() {
	if (state.strategies.length === 0) {
		try {
			const data = await API.get("/strategies");
			state.strategies = data.items || [];
		} catch {
			/* use cached */
		}
	}
	const huntPool = document.getElementById("wiz-hunt-pool");
	const avoidPool = document.getElementById("wiz-avoid-pool");
	const hunts = state.strategies.filter(
		(s) => s.category === "hunt" && s.status === "enabled",
	);
	const avoids = state.strategies.filter(
		(s) => s.category === "avoid" && s.status === "enabled",
	);

	huntPool.innerHTML = hunts
		.map(
			(s) => `
    <label class="wizard-pool-item" data-strategy="${s.code}">
      <input type="checkbox" value="${s.code}" onchange="toggleWizardStrategy('${s.code}', this.checked)">
      <span>${s.name}</span>
    </label>
  `,
		)
		.join("");

	avoidPool.innerHTML = avoids
		.map(
			(s) => `
    <label class="wizard-pool-item" data-strategy="${s.code}">
      <input type="checkbox" value="${s.code}" onchange="toggleWizardStrategy('${s.code}', this.checked)">
      <span>${s.name}</span>
    </label>
  `,
		)
		.join("");
}

function toggleWizardStrategy(code, checked) {
	if (checked) {
		if (!state.wizardData.selectedStrategies.includes(code)) {
			state.wizardData.selectedStrategies.push(code);
		}
	} else {
		state.wizardData.selectedStrategies =
			state.wizardData.selectedStrategies.filter((c) => c !== code);
	}
	document.querySelectorAll(".wizard-pool-item").forEach((el) => {
		el.classList.toggle(
			"is-selected",
			state.wizardData.selectedStrategies.includes(el.dataset.strategy),
		);
	});
	renderWizardSelected();
}

function renderWizardSelected() {
	const list = document.getElementById("wiz-selected-list");
	// 先从 DOM 中读取当前已调整的权重，保存到 state
	if (!state.wizardData.memberWeights) state.wizardData.memberWeights = {};
	document.querySelectorAll(".weight-input").forEach((el) => {
		state.wizardData.memberWeights[el.dataset.code] = parseFloat(
			el.value || 1.0,
		);
	});
	if (state.wizardData.selectedStrategies.length === 0) {
		list.innerHTML =
			'<div class="empty-state" style="padding:12px">尚未选择策略</div>';
		return;
	}
	const weights = state.wizardData.memberWeights;
	list.innerHTML = state.wizardData.selectedStrategies
		.map((code) => {
			const s = state.strategies.find((x) => x.code === code);
			const w = weights[code] ?? 1.0;
			return `
      <div class="wizard-selected-item">
        <span class="badge badge--${s?.category || "hunt"}">${s?.name || code}</span>
        <input type="number" class="weight-input" value="${w}" min="0.1" max="10" step="0.1" data-code="${code}">
      </div>
    `;
		})
		.join("");
}

function renderWizardStep() {
	const step = state.wizardStep;
	document.querySelectorAll(".wizard-step").forEach((el) => {
		el.classList.toggle("is-active", parseInt(el.dataset.step) === step);
	});
	document.querySelectorAll(".wizard-progress-step").forEach((el) => {
		const s = parseInt(el.dataset.step);
		el.classList.toggle("is-active", s === step);
		el.classList.toggle("is-done", s < step);
	});

	document.getElementById("wizard-prev").disabled = step === 1;
	document.getElementById("wizard-next").style.display =
		step === 4 ? "none" : "";
	document.getElementById("wizard-submit").style.display =
		step === 4 ? "" : "none";

	// Populate step-specific content
	if (step === 1) {
		document.getElementById("wiz-name").value = state.wizardData.name;
		document.getElementById("wiz-desc").value = state.wizardData.description;
	} else if (step === 3) {
		renderWizardParams();
	} else if (step === 4) {
		renderWizardConfirm();
	}
}

function renderWizardParams() {
	const container = document.getElementById("wiz-params-list");
	const gp = state.wizardData.groupParams || {};
	const memberParams = state.wizardData.memberParams || {};
	const selectedStrategies = state.wizardData.selectedStrategies || [];
	const memberParamHtml = selectedStrategies
		.map((code) => {
			const strategy = state.strategies.find((s) => s.code === code);
			const defaults = strategy?.default_params || {};
			const current = memberParams[code] || {};
			const keys = Object.keys(defaults);
			if (keys.length === 0) {
				return `
					<div class="wizard-selected-item" style="display:block">
						<div style="margin-bottom:8px"><strong>${strategy?.name || code}</strong><br><small style="color:var(--text-muted);font-family:var(--font-mono)">${code}</small></div>
						<div style="font-size:12px;color:var(--text-muted)">该策略无可覆盖默认参数</div>
					</div>
				`;
			}
			const fields = keys
				.map((key) => {
					const meta = PARAM_META[key] || {};
					const defaultValue = defaults[key];
					const currentValue = current[key] ?? defaultValue;
					if (typeof defaultValue === "boolean") {
						return `
							<label class="wizard-param-row" style="margin-bottom:8px">
								<span>${meta.label || key} <small style="color:var(--text-muted)">${meta.desc || key}</small></span>
								<input type="checkbox" class="member-param-input" data-code="${code}" data-param="${key}" data-type="boolean" ${currentValue ? "checked" : ""}>
							</label>
						`;
					}
					const inputType =
						typeof defaultValue === "number" ? "number" : "text";
					const step = typeof defaultValue === "number" ? "any" : undefined;
					return `
						<div class="wizard-param-row" style="margin-bottom:8px">
							<label>${meta.label || key} <small style="color:var(--text-muted)">${meta.desc || key}</small></label>
							<input type="${inputType}" class="member-param-input" data-code="${code}" data-param="${key}" data-type="${typeof defaultValue}" value="${currentValue}" ${step ? `step="${step}"` : ""}>
						</div>
					`;
				})
				.join("");
			return `
				<div class="wizard-selected-item" style="display:block">
					<div style="margin-bottom:8px"><strong>${strategy?.name || code}</strong><br><small style="color:var(--text-muted);font-family:var(--font-mono)">${code}</small></div>
					${fields}
				</div>
			`;
		})
		.join("");
	container.innerHTML = `
		  <div class="wizard-selected-item" style="display:block;margin-bottom:16px">
			<div style="margin-bottom:8px"><strong>组合级参数</strong></div>
      <div class="wizard-param-row">
	        <label>开仓阈值 <small style="color:var(--text-muted)">无持仓时综合得分 ≥ 此值时开仓</small></label>
	        <input type="number" id="wiz-gp-threshold" value="${gp.signal_threshold ?? 0.5}" min="0.1" max="1.0" step="0.05">
      </div>
	      <div class="wizard-param-row">
	        <label>加权模式</label>
	        <select id="wiz-gp-weight-mode">
	          <option value="triggered_relative" ${(gp.weight_mode || "triggered_relative") === "triggered_relative" ? "selected" : ""}>仅触发策略相对加权</option>
	          <option value="absolute_contribution" ${gp.weight_mode === "absolute_contribution" ? "selected" : ""}>全策略绝对贡献</option>
	        </select>
	      </div>
	      <div class="wizard-param-row">
	        <label>加仓阈值 <small style="color:var(--text-muted)">已有持仓时综合得分 ≥ 此值时加仓</small></label>
	        <input type="number" id="wiz-gp-add-threshold" value="${gp.add_threshold ?? 0.72}" min="0.1" max="1.0" step="0.05">
	      </div>
	      <div class="wizard-param-row">
	        <label>减仓阈值 <small style="color:var(--text-muted)">已有持仓时综合得分 ≤ 此值时减仓</small></label>
	        <input type="number" id="wiz-gp-reduce-threshold" value="${gp.reduce_threshold ?? 0.35}" min="0.0" max="1.0" step="0.05">
	      </div>
	      <div class="wizard-param-row">
	        <label>退出阈值 <small style="color:var(--text-muted)">已有持仓时综合得分 ≤ 此值时退出</small></label>
	        <input type="number" id="wiz-gp-exit-threshold" value="${gp.exit_threshold ?? 0.2}" min="0.0" max="1.0" step="0.05">
	      </div>
	      <div class="wizard-param-row">
	        <label>减仓比例 <small style="color:var(--text-muted)">REDUCE 时卖出持仓比例</small></label>
	        <input type="number" id="wiz-gp-reduce-fraction" value="${gp.reduce_fraction ?? 0.5}" min="0.1" max="0.9" step="0.1">
	      </div>
      <div class="wizard-param-row">
	        <label>最大持仓数</label>
	        <input type="number" id="wiz-gp-max-pos" value="${gp.max_positions ?? 10}" min="1" max="100" step="1">
      </div>
      <div class="wizard-param-row">
        <label>单股最大仓位 <small style="color:var(--text-muted)">占总资金比例，如 0.2 = 20%</small></label>
        <input type="number" id="wiz-gp-max-pct" value="${gp.max_position_pct ?? 0.2}" min="0.01" max="1.0" step="0.05">
      </div>
      <div class="wizard-param-row">
        <label>冷却天数 <small style="color:var(--text-muted)">卖出后 N 天内不再买入同一标的</small></label>
        <input type="number" id="wiz-gp-cooldown" value="${gp.cooldown_days ?? 0}" min="0" max="30" step="1">
      </div>
      <div class="wizard-param-row">
        <label>规避策略</label>
	        <select id="wiz-gp-avoid-policy">
	          <option value="block_only" ${(gp.avoid_policy || "block_only") === "block_only" ? "selected" : ""}>仅阻止新开仓</option>
	          <option value="force_exit" ${gp.avoid_policy === "force_exit" ? "selected" : ""}>强制平仓</option>
	        </select>
      </div>
		  </div>
		  <div class="wizard-selected-item" style="display:block">
			<div style="margin-bottom:8px"><strong>成员参数覆盖</strong><br><small style="color:var(--text-muted)">不填写时使用策略默认参数</small></div>
			${memberParamHtml || '<div class="empty-state" style="padding:12px">请先在上一步选择策略</div>'}
		  </div>
    `;
}

function renderWizardConfirm() {
	const container = document.getElementById("wiz-confirm");
	const d = state.wizardData;
	const gp = d.groupParams || {};
	const avoidLabel =
		gp.avoid_policy === "force_exit" ? "强制平仓" : "仅阻止新开仓";
	container.innerHTML = `
    <div class="wizard-confirm-item"><span>名称</span><strong>${d.name || "-"}</strong></div>
    <div class="wizard-confirm-item"><span>描述</span><strong>${d.description || "-"}</strong></div>
    <div class="wizard-confirm-item"><span>策略数量</span><strong>${d.selectedStrategies.length}</strong></div>
    <div class="wizard-confirm-item"><span>策略列表</span><strong>${d.selectedStrategies.join(", ") || "-"}</strong></div>
	    <div class="wizard-confirm-item"><span>开仓阈值</span><strong>${gp.signal_threshold ?? 0.5}</strong></div>
	    <div class="wizard-confirm-item"><span>加权模式</span><strong>${gp.weight_mode || "triggered_relative"}</strong></div>
	    <div class="wizard-confirm-item"><span>加仓 / 减仓 / 退出</span><strong>${gp.add_threshold ?? 0.72} / ${gp.reduce_threshold ?? 0.35} / ${gp.exit_threshold ?? 0.2}</strong></div>
    <div class="wizard-confirm-item"><span>最大持仓数</span><strong>${gp.max_positions ?? 10}</strong></div>
    <div class="wizard-confirm-item"><span>单股最大仓位</span><strong>${((gp.max_position_pct ?? 0.2) * 100).toFixed(0)}%</strong></div>
    <div class="wizard-confirm-item"><span>冷却天数</span><strong>${gp.cooldown_days ?? 0} 天</strong></div>
    <div class="wizard-confirm-item"><span>规避策略</span><strong>${avoidLabel}</strong></div>
	`;
}

function parseMemberParamInput(el) {
	const code = el.dataset.code;
	const key = el.dataset.param;
	const type = el.dataset.type;
	if (type === "boolean") {
		return { ok: true, code, key, value: el.checked };
	}
	const raw = (el.value || "").trim();
	if (!raw) {
		return { ok: false, message: `策略 ${code} 的参数 ${key} 不能为空` };
	}
	if (type === "number") {
		const parsed = Number(raw);
		if (!Number.isFinite(parsed)) {
			return {
				ok: false,
				message: `策略 ${code} 的参数 ${key} 必须为有效数字`,
			};
		}
		return { ok: true, code, key, value: parsed };
	}
	return { ok: true, code, key, value: raw };
}

function wizardNext() {
	if (state.wizardStep === 1) {
		state.wizardData.name = document.getElementById("wiz-name").value.trim();
		state.wizardData.description = document
			.getElementById("wiz-desc")
			.value.trim();
		if (!state.wizardData.name) {
			alert("请输入策略组名称");
			return;
		}
	}
	if (state.wizardStep === 2) {
		// 保存 step 2 中的策略权重
		const weights = {};
		document.querySelectorAll(".weight-input").forEach((el) => {
			weights[el.dataset.code] = parseFloat(el.value || 1.0);
		});
		state.wizardData.memberWeights = weights;
	}
	if (state.wizardStep === 3) {
		const memberParams = {};
		document.querySelectorAll(".member-param-input").forEach((el) => {
			const parsed = parseMemberParamInput(el);
			if (!parsed.ok) {
				memberParams.__error = parsed.message;
				return;
			}
			if (!memberParams[parsed.code]) memberParams[parsed.code] = {};
			memberParams[parsed.code][parsed.key] = parsed.value;
		});
		if (memberParams.__error) {
			alert(memberParams.__error);
			return;
		}
		state.wizardData.memberParams = memberParams;
		// 保存 step 3 中的组合参数
		state.wizardData.groupParams = {
			signal_threshold: parseFloat(
				document.getElementById("wiz-gp-threshold").value || 0.5,
			),
			weight_mode:
				document.getElementById("wiz-gp-weight-mode").value ||
				"triggered_relative",
			add_threshold: parseFloat(
				document.getElementById("wiz-gp-add-threshold").value || 0.72,
			),
			reduce_threshold: parseFloat(
				document.getElementById("wiz-gp-reduce-threshold").value || 0.35,
			),
			exit_threshold: parseFloat(
				document.getElementById("wiz-gp-exit-threshold").value || 0.2,
			),
			reduce_fraction: parseFloat(
				document.getElementById("wiz-gp-reduce-fraction").value || 0.5,
			),
			max_positions: parseInt(
				document.getElementById("wiz-gp-max-pos").value || 10,
			),
			max_position_pct: parseFloat(
				document.getElementById("wiz-gp-max-pct").value || 0.2,
			),
			cooldown_days: parseInt(
				document.getElementById("wiz-gp-cooldown").value || 0,
			),
			avoid_policy:
				document.getElementById("wiz-gp-avoid-policy").value || "block_only",
		};
	}
	if (state.wizardStep < 4) {
		state.wizardStep++;
		renderWizardStep();
	}
}

function wizardPrev() {
	if (state.wizardStep > 1) {
		state.wizardStep--;
		renderWizardStep();
	}
}

async function wizardSubmit() {
	const d = state.wizardData;
	const invalidSelections = d.selectedStrategies.filter(
		(code) =>
			state.strategies.find((s) => s.code === code)?.status !== "enabled",
	);
	if (invalidSelections.length > 0) {
		alert(
			`以下策略当前未启用，不能加入策略组: ${invalidSelections.join(", ")}`,
		);
		return;
	}
	const savedWeights = d.memberWeights || {};
	const savedMemberParams = d.memberParams || {};
	const members = d.selectedStrategies.map((code) => ({
		strategy_code: code,
		weight: savedWeights[code] ?? 1.0,
		params_override: savedMemberParams[code] || {},
		role: state.strategies.find((s) => s.code === code)?.category || "hunt",
	}));
	const gp = d.groupParams || {};

	try {
		await API.post("/strategy-groups", {
			name: d.name,
			description: d.description,
			signal_threshold: gp.signal_threshold ?? 0.5,
			weight_mode: gp.weight_mode || "triggered_relative",
			max_positions: gp.max_positions ?? 10,
			max_position_pct: gp.max_position_pct ?? 0.2,
			cooldown_days: gp.cooldown_days ?? 0,
			avoid_policy: gp.avoid_policy || "block_only",
			action_policy: {
				open_threshold: gp.signal_threshold ?? 0.5,
				add_threshold: gp.add_threshold ?? 0.72,
				reduce_threshold: gp.reduce_threshold ?? 0.35,
				exit_threshold: gp.exit_threshold ?? 0.2,
				reduce_fraction: gp.reduce_fraction ?? 0.5,
			},
			members: members,
		});
		closeWizard();
		loadStrategyGroups();
		loadOverview();
		showToast("策略组创建成功", "success");
	} catch (err) {
		showToast("创建失败: " + err.message, "error");
	}
}

// ═══════════════════════════════════════════════════════════
// Session Dialog
// ═══════════════════════════════════════════════════════════
function openSessionDialog(groupId) {
	const select = document.getElementById("pt-group-select");
	select.innerHTML = state.strategyGroups
		.map(
			(g) =>
				`<option value="${g.id}" ${g.id === groupId ? "selected" : ""}>${g.name}</option>`,
		)
		.join("");
	document.getElementById("session-dialog").style.display = "";
	document.getElementById("session-dialog-backdrop").style.display = "";
}

function closeSessionDialog() {
	document.getElementById("session-dialog").style.display = "none";
	document.getElementById("session-dialog-backdrop").style.display = "none";
}

async function submitSession() {
	const groupId = parseInt(document.getElementById("pt-group-select").value);
	const maxLossBudget =
		parseFloat(document.getElementById("pt-max-loss-budget").value) || 0;

	if (!groupId) {
		alert("请选择策略组");
		return;
	}

	try {
		await API.post("/paper-trading/sessions", {
			group_id: groupId,
			max_loss_budget: maxLossBudget,
		});
		closeSessionDialog();
		loadSessions();
		loadOverview();
	} catch (err) {
		alert("会话创建失败: " + err.message);
	}
}

// ═══════════════════════════════════════════════════════════
// Factor & Data Dependency Metadata
// ═══════════════════════════════════════════════════════════
const FACTOR_META = {
	ret_20: {
		label: "20日动量",
		desc: "过去20日收益率",
		formula: "(C₀-C₋₂₀)/C₋₂₀",
		source: "daily_bars",
	},
	turnover_rate: {
		label: "换手率",
		desc: "当日换手率（小数比例）",
		formula: "成交量/流通股本",
		source: "daily_bars",
	},
	crowding_score: {
		label: "拥挤度",
		desc: "换手率+动量+RSI加权归一化",
		formula: "avg(TV_norm, Ret_norm, RSI_norm)",
		source: "daily_bars",
	},
	gap: {
		label: "跳空幅度",
		desc: "当日开盘相对前日收盘涨跌幅",
		formula: "(Open-PrevClose)/PrevClose",
		source: "daily_bars",
	},
	vwap: {
		label: "VWAP",
		desc: "成交量加权平均价",
		formula: "ΣAmt/ΣVol",
		source: "minute_bars",
	},
	dev_vwap: {
		label: "偏离VWAP",
		desc: "最新价偏离VWAP幅度",
		formula: "(LastPrice-VWAP)/VWAP",
		source: "minute_bars",
	},
	tail_volume_ratio: {
		label: "尾盘量比",
		desc: "尾盘30分钟成交占全天比",
		formula: "TailVol/TotalVol",
		source: "minute_bars",
	},
	ma_5: {
		label: "MA5",
		desc: "5日均线",
		formula: "SMA(Close,5)",
		source: "daily_bars",
	},
	ma_10: {
		label: "MA10",
		desc: "10日均线",
		formula: "SMA(Close,10)",
		source: "daily_bars",
	},
	ma_20: {
		label: "MA20",
		desc: "20日均线",
		formula: "SMA(Close,20)",
		source: "daily_bars",
	},
	rsi_14: {
		label: "RSI(14)",
		desc: "14日相对强弱指标",
		formula: "100-100/(1+RS)",
		source: "daily_bars",
	},
	amp_5: {
		label: "5日振幅",
		desc: "近5日振幅均值",
		formula: "avg((H-L)/PrevC)",
		source: "daily_bars",
	},
	hhv_20_prev: {
		label: "20日前高",
		desc: "过去20日最高收盘价",
		formula: "max(Close[-21:-1])",
		source: "daily_bars",
	},
	abr: {
		label: "主动买入比",
		desc: "主动买入量/总成交量（需逐笔）",
		formula: "ActiveBuy/TotalVol",
		source: "tick_data",
	},
	northbound_flow: {
		label: "北向资金",
		desc: "北向资金标的级净买入（万元）",
		formula: "沪/深股通净买入",
		source: "northbound",
	},
	event_score: {
		label: "事件评分",
		desc: "公告情感评分加权聚合",
		formula: "avg(LLM/关键词评分)",
		source: "events",
	},
	risk_flag: {
		label: "风险标记",
		desc: "是否涉及监管/处罚/立案",
		formula: "any(event.risk_flag)",
		source: "events",
	},
	dragon_tiger_strength: {
		label: "龙虎榜强度",
		desc: "龙虎榜净买入归一化（0~1）",
		formula: "net_buy/50000万",
		source: "dragon_tiger",
	},
	index_rebalance_score: {
		label: "指数调仓评分",
		desc: "指数成分调整事件评分",
		formula: "presence+event_score",
		source: "events",
	},
	leader_strength: {
		label: "龙头强度",
		desc: "板块龙头综合强度（0~1）",
		formula: "涨幅×5+龙虎榜×3+北向",
		source: "sector_data",
	},
	sector_breadth: {
		label: "板块扩散度",
		desc: "板块内上涨股票占比",
		formula: "rising_count/total",
		source: "sector_data",
	},
};
const DATA_DEP_META = {
	daily_bars: { label: "日线行情", desc: "OHLCV + 换手率" },
	minute_bars: { label: "分钟线", desc: "5分钟K线" },
	northbound: { label: "北向资金", desc: "标的级持股变动" },
	dragon_tiger: { label: "龙虎榜", desc: "机构/营业部净买入" },
	events: { label: "事件公告", desc: "公告抓取 + LLM评分" },
	tick_data: { label: "逐笔数据", desc: "Level-2逐笔成交（Phase 3）" },
};
const HOLDING_PERIOD_LABELS = {
	intraday: "日内（T+0~T+1）",
	"1d": "超短（T+1）",
	"2-3d": "短线（T+2~T+3）",
	"5-10d": "波段（T+5~T+10）",
};
const PARAM_META = {
	// 板块龙头扩散
	min_breadth: { label: "最低扩散度", desc: "板块内上涨股票占比下限" },
	min_leader_strength: { label: "最低龙头强度", desc: "龙头综合评分下限" },
	max_follower_ret: { label: "补涨涨幅上限", desc: "跟随股近期涨幅不超过此值" },
	// 龙虎榜
	min_net_buy_m: { label: "最低净买入（万）", desc: "龙虎榜净买入金额门槛" },
	// 北向资金
	flow_threshold_m: {
		label: "北向流入门槛（万）",
		desc: "北向资金净买入触发阈值",
	},
	// 尾盘执行残留
	tail_vol_threshold: { label: "尾盘量比阈值", desc: "尾盘成交量占比触发下限" },
	dev_vwap_min: { label: "VWAP偏离下限", desc: "收盘价偏离VWAP最低幅度" },
	// 开盘竞价承接
	gap_min: { label: "最低跳空幅度", desc: "开盘跳空涨幅下限" },
	gap_max: { label: "最高跳空幅度", desc: "开盘跳空涨幅上限（过大不追）" },
	// 多日吸筹
	amp_max: { label: "最大振幅", desc: "日振幅上限（低波动才算吸筹）" },
	turnover_min: { label: "最低换手率", desc: "换手率下限（量能不可过低）" },
	// 指数调仓
	rebalance_score_min: {
		label: "调仓评分下限",
		desc: "指数成分调整事件评分阈值",
	},
	// 公告事件
	event_score_min: { label: "事件评分下限", desc: "正面公告情感评分触发阈值" },
	event_score_max: { label: "事件评分上限", desc: "负面公告情感评分阻断阈值" },
	risk_flag_block: {
		label: "风险标记阻断",
		desc: "命中监管/处罚标记时阻止开仓",
	},
	// 假突破陷阱
	hhv_break_ratio: { label: "前高突破比", desc: "价格突破前高的比例阈值" },
	rsi_overbought: { label: "RSI超买阈值", desc: "RSI达到此值视为超买" },
	// 高位派发
	ret_20_min: { label: "20日涨幅下限", desc: "近20日累计涨幅触发阈值" },
	// 拥挤动量
	crowding_score_max: { label: "拥挤度上限", desc: "拥挤度超过此值触发规避" },
	// 机器震荡
	high_turnover_min: { label: "高换手率阈值", desc: "异常高换手率触发下限" },
};

// ═══════════════════════════════════════════════════════════
// Strategy Detail Slideout
// ═══════════════════════════════════════════════════════════
function showStrategyDetail(code) {
	const s = state.strategies.find((x) => x.code === code);
	if (!s) return;

	openSlideout("strategy-detail-panel", "strategy-slideout-backdrop");
	saveUIState({ slideout: { type: "strategy", id: code } });

	document.getElementById("strategy-detail-title").textContent = s.name;
	document.getElementById("strategy-detail-badges").innerHTML = `
		<span class="badge badge--${s.category}">${s.category === "hunt" ? "Hunt 获利" : "Avoid 规避"}</span>
		<span class="badge badge--${s.status === "enabled" ? "enabled" : "experimental"}">${s.status === "enabled" ? "可用" : "暂不可用"}</span>
	`;
	document.getElementById("strategy-detail-desc").textContent = fmt(
		s.description,
	);

	// 属性
	const holdLabel =
		HOLDING_PERIOD_LABELS[s.holding_period] || s.holding_period || "-";
	document.getElementById("strategy-detail-attrs").innerHTML = `
		<div class="metric-box"><span>策略代码</span><strong style="font-size:13px">${s.code}</strong></div>
		<div class="metric-box"><span>持仓周期</span><strong style="font-size:14px">${holdLabel}</strong></div>
		<div class="metric-box"><span>类别</span><strong style="font-size:14px">${s.category === "hunt" ? "Hunt 主动寻机" : "Avoid 风险规避"}</strong></div>
	`;

	// 因子依赖（卡片形式）
	const factors = s.factor_dependencies || [];
	const factorsEl = document.getElementById("strategy-detail-factors");
	if (factors.length === 0) {
		factorsEl.innerHTML =
			'<div style="font-size:13px;color:var(--text-muted)">无因子依赖</div>';
	} else {
		factorsEl.innerHTML = factors
			.map((f) => {
				const meta = FACTOR_META[f] || {};
				return `<div class="metric-box" style="flex:1;min-width:200px">
					<span>${meta.label || f}</span>
					<strong style="font-size:13px">${meta.desc || "-"}</strong>
					<small style="font-family:var(--font-mono)">${meta.formula || ""}</small>
				</div>`;
			})
			.join("");
	}

	// 数据依赖
	const dataDeps = s.data_dependencies || [];
	const dataDepsEl = document.getElementById("strategy-detail-data-deps");
	if (dataDeps.length === 0) {
		dataDepsEl.innerHTML =
			'<span style="font-size:13px;color:var(--text-muted)">无数据依赖</span>';
	} else {
		dataDepsEl.innerHTML = dataDeps
			.map((d) => {
				const meta = DATA_DEP_META[d] || {};
				return `<div class="metric-box" style="flex:1;min-width:160px"><span>${meta.label || d}</span><strong style="font-size:12px">${meta.desc || d}</strong></div>`;
			})
			.join("");
	}

	// 默认参数
	const params = s.default_params || {};
	const paramsEl = document.getElementById("strategy-detail-params");
	const paramKeys = Object.keys(params);
	if (paramKeys.length === 0) {
		paramsEl.innerHTML =
			'<div style="font-size:13px;color:var(--text-muted)">无自定义参数（使用系统默认）</div>';
	} else {
		paramsEl.innerHTML =
			'<div style="display:flex;flex-wrap:wrap;gap:12px">' +
			paramKeys
				.map((k) => {
					const pm = PARAM_META[k] || {};
					return `<div class="metric-box" style="flex:1;min-width:200px">
					<span>${pm.label || k}</span>
					<strong style="font-size:14px">${params[k]}</strong>
					<small>${pm.desc || k}</small>
				</div>`;
				})
				.join("") +
			"</div>";
	}

	// 所属策略组
	const groupsEl = document.getElementById("strategy-detail-groups");
	const belongGroups = state.strategyGroups.filter((g) => {
		const codes = g.member_codes || [];
		return codes.includes(code);
	});
	if (belongGroups.length === 0) {
		groupsEl.innerHTML =
			'<div style="font-size:13px;color:var(--text-muted)">尚未加入任何策略组</div>';
	} else {
		groupsEl.innerHTML = belongGroups
			.map(
				(g) =>
					`<div class="metric-box" style="cursor:pointer" onclick="closeSlideout('strategy-detail-panel','strategy-slideout-backdrop');showGroupDetail(${g.id})"><span>策略组</span><strong style="font-size:14px">${g.name}</strong><small>点击查看</small></div>`,
			)
			.join("");
	}
}

// ═══════════════════════════════════════════════════════════
// Strategy Group Detail
// ═══════════════════════════════════════════════════════════
async function showGroupDetail(groupId) {
	openSlideout("group-detail-panel", "group-slideout-backdrop");
	saveUIState({ slideout: { type: "group", id: groupId } });
	try {
		const detail = await API.get(`/strategy-groups/${groupId}`);
		document.getElementById("group-detail-title").textContent = fmt(
			detail.name,
		);
		document.getElementById("group-detail-desc").textContent = fmt(
			detail.description,
			"无描述",
		);

		const avoidLabel =
			detail.avoid_policy === "force_exit" ? "强制平仓" : "仅阻止新开仓";
		const actionPolicy = detail.action_policy || {};
		const actionThresholdLabel = `${actionPolicy.add_threshold != null ? fmtNumber(actionPolicy.add_threshold, 2) : "-"} / ${actionPolicy.reduce_threshold != null ? fmtNumber(actionPolicy.reduce_threshold, 2) : "-"} / ${actionPolicy.exit_threshold != null ? fmtNumber(actionPolicy.exit_threshold, 2) : "-"}`;
		document.getElementById("group-detail-params").innerHTML = `
			<div class="metric-box"><span>信号阈值</span><strong>${fmtNumber(detail.signal_threshold, 2)}</strong></div>
			<div class="metric-box"><span>加权模式</span><strong>${fmt(detail.weight_mode, "triggered_relative")}</strong></div>
			<div class="metric-box"><span>加仓 / 减仓 / 退出</span><strong>${actionThresholdLabel}</strong></div>
			<div class="metric-box"><span>最大持仓数</span><strong>${detail.max_positions}</strong></div>
			<div class="metric-box"><span>单股最大仓位</span><strong>${fmtPct(detail.max_position_pct, 0)}</strong></div>
			<div class="metric-box"><span>冷却天数</span><strong>${detail.cooldown_days} 天</strong></div>
			<div class="metric-box"><span>规避策略</span><strong>${avoidLabel}</strong></div>
			<div class="metric-box"><span>调仓频率</span><strong>${fmt(detail.rebalance_schedule)}</strong></div>
		`;

		const members = detail.members || [];
		const membersBody = document.getElementById("group-detail-members");
		if (members.length === 0) {
			membersBody.innerHTML =
				'<tr><td colspan="4" class="empty-row">无策略成员</td></tr>';
		} else {
			membersBody.innerHTML = members
				.map((m) => {
					const name = m.strategy_name || m.strategy_code;
					const category = m.strategy_category || m.role || "-";
					const paramOverrides = Object.entries(m.params_override || {})
						.map(
							([k, v]) =>
								`${k}=${typeof v === "boolean" ? (v ? "true" : "false") : v}`,
						)
						.join("，");
					return `
					<tr>
						<td><strong>${name}</strong><br><span style="font-size:11px;color:var(--text-muted);font-family:var(--font-mono)">${m.strategy_code}</span>${paramOverrides ? `<br><small style="color:var(--text-muted)">override: ${paramOverrides}</small>` : ""}</td>
						<td><span class="badge badge--${category}">${category === "hunt" ? "Hunt" : category === "avoid" ? "Avoid" : category}</span></td>
						<td class="mono">${fmtNumber(m.weight, 1)}</td>
						<td>${m.enabled ? '<span class="badge badge--enabled">启用</span>' : '<span class="badge badge--disabled">停用</span>'}</td>
					</tr>
				`;
				})
				.join("");
		}
	} catch (err) {
		console.error("Group detail error:", err);
		showToast("加载策略组详情失败", "error");
	}
}

// ═══════════════════════════════════════════════════════════
// Group Delete
// ═══════════════════════════════════════════════════════════
async function deleteGroup(groupId) {
	if (!confirm("确定删除此策略组？此操作不可撤销。")) return;
	try {
		await API.delete(`/strategy-groups/${groupId}`);
		loadStrategyGroups();
		loadOverview();
	} catch (err) {
		alert("删除失败: " + err.message);
	}
}

// ═══════════════════════════════════════════════════════════
// Session Controls
// ═══════════════════════════════════════════════════════════
async function pauseSession(sessionId) {
	try {
		await API.post(`/paper-trading/sessions/${sessionId}/pause`);
		showSessionDetail(sessionId);
		loadSessions();
	} catch (err) {
		alert("暂停失败: " + err.message);
	}
}
async function resumeSession(sessionId) {
	try {
		await API.post(`/paper-trading/sessions/${sessionId}/resume`);
		showSessionDetail(sessionId);
		loadSessions();
	} catch (err) {
		alert("恢复失败: " + err.message);
	}
}
async function closeSession(sessionId) {
	if (!confirm("确定关闭此会话？")) return;
	try {
		await API.post(`/paper-trading/sessions/${sessionId}/close`);
		clearSessionPollTimer();
		closeSlideout("session-detail-panel", "pt-slideout-backdrop");
		loadSessions();
	} catch (err) {
		alert("关闭失败: " + err.message);
	}
}

// ═══════════════════════════════════════════════════════════
// Health Check
// ═══════════════════════════════════════════════════════════
async function checkHealth() {
	try {
		const res = await fetch("/health");
		const data = await res.json();
		document
			.getElementById("health-dot")
			.classList.toggle("ok", data.status === "ok");
		document.getElementById("health-text").textContent =
			`系统状态：${data.status === "ok" ? "正常" : "异常"}`;

		if (state.currentPage === "settings") {
			await loadSettings();
		}
	} catch {
		document.getElementById("health-dot").classList.remove("ok");
		document.getElementById("health-text").textContent = "系统状态：异常";
	}
}

// ═══════════════════════════════════════════════════════════
// Filter Handlers
// ═══════════════════════════════════════════════════════════
function setupFilters() {
	// Strategy filters
	document.querySelectorAll("[data-filter]").forEach((btn) => {
		btn.addEventListener("click", () => {
			document.querySelectorAll("[data-filter]").forEach((b) => {
				b.classList.remove("is-active");
			});
			btn.classList.add("is-active");
			const filter = btn.dataset.filter;
			persistFilter("data-filter", filter);
			let filtered = state.strategies;
			if (filter === "hunt")
				filtered = state.strategies.filter((s) => s.category === "hunt");
			else if (filter === "avoid")
				filtered = state.strategies.filter((s) => s.category === "avoid");
			else if (filter === "enabled")
				filtered = state.strategies.filter((s) => s.status === "enabled");
			else if (filter === "experimental")
				filtered = state.strategies.filter((s) => s.status === "experimental");
			renderStrategyCards(filtered);
		});
	});

	// Group filters
	document.querySelectorAll("[data-group-filter]").forEach((btn) => {
		btn.addEventListener("click", () => {
			document.querySelectorAll("[data-group-filter]").forEach((b) => {
				b.classList.remove("is-active");
			});
			btn.classList.add("is-active");
			const filter = btn.dataset.groupFilter;
			persistFilter("data-group-filter", filter);
			let filtered = state.strategyGroups;
			if (filter === "trading")
				filtered = state.strategyGroups.filter((g) =>
					state.sessions.some(
						(s) => s.group_id === g.id && s.status === "active",
					),
				);
			renderGroupCards(filtered);
		});
	});

	// Session filters
	document.querySelectorAll("[data-session-filter]").forEach((btn) => {
		btn.addEventListener("click", () => {
			document.querySelectorAll("[data-session-filter]").forEach((b) => {
				b.classList.remove("is-active");
			});
			btn.classList.add("is-active");
			const filter = btn.dataset.sessionFilter;
			persistFilter("data-session-filter", filter);
			let filtered = state.sessions;
			if (filter === "active")
				filtered = state.sessions.filter((s) => s.status === "active");
			else if (filter === "paused")
				filtered = state.sessions.filter((s) => s.status === "paused");
			else if (filter === "closed")
				filtered = state.sessions.filter((s) => s.status === "closed");
			renderSessionList(filtered);
		});
	});
}

// ═══════════════════════════════════════════════════════════
// Init
// ═══════════════════════════════════════════════════════════
document.addEventListener("DOMContentLoaded", async () => {
	// Sidebar navigation
	document.querySelectorAll(".sidebar-item").forEach((btn) => {
		btn.addEventListener("click", () => navigateTo(btn.dataset.pageTarget));
	});

	// Secondary page-target buttons
	document.querySelectorAll("[data-page-target]").forEach((btn) => {
		if (!btn.classList.contains("sidebar-item")) {
			btn.addEventListener("click", () => navigateTo(btn.dataset.pageTarget));
		}
	});

	// Wizard buttons
	document
		.getElementById("btn-start-wizard")
		?.addEventListener("click", openWizard);
	document
		.getElementById("wizard-close")
		?.addEventListener("click", closeWizard);
	document
		.getElementById("wizard-backdrop")
		?.addEventListener("click", closeWizard);
	document.getElementById("wizard-prev")?.addEventListener("click", wizardPrev);
	document.getElementById("wizard-next")?.addEventListener("click", wizardNext);
	document
		.getElementById("wizard-submit")
		?.addEventListener("click", wizardSubmit);

	// Create group button
	document
		.getElementById("btn-create-group")
		?.addEventListener("click", openWizard);

	// Group detail slideout
	document
		.getElementById("group-detail-close")
		?.addEventListener("click", () => {
			closeSlideout("group-detail-panel", "group-slideout-backdrop");
		});
	document
		.getElementById("group-slideout-backdrop")
		?.addEventListener("click", () => {
			closeSlideout("group-detail-panel", "group-slideout-backdrop");
		});

	// Strategy detail slideout
	document
		.getElementById("strategy-detail-close")
		?.addEventListener("click", () => {
			closeSlideout("strategy-detail-panel", "strategy-slideout-backdrop");
		});
	document
		.getElementById("strategy-slideout-backdrop")
		?.addEventListener("click", () => {
			closeSlideout("strategy-detail-panel", "strategy-slideout-backdrop");
		});

	// Session buttons
	document
		.getElementById("btn-new-session")
		?.addEventListener("click", () => openSessionDialog());
	document
		.getElementById("session-dialog-close")
		?.addEventListener("click", closeSessionDialog);
	document
		.getElementById("session-dialog-backdrop")
		?.addEventListener("click", closeSessionDialog);
	document
		.getElementById("pt-dialog-cancel")
		?.addEventListener("click", closeSessionDialog);
	document
		.getElementById("pt-dialog-submit")
		?.addEventListener("click", submitSession);
	document.getElementById("pt-detail-close")?.addEventListener("click", () => {
		clearSessionPollTimer();
		state.activeSessionId = null;
		closeSlideout("session-detail-panel", "pt-slideout-backdrop");
	});
	document
		.getElementById("pt-slideout-backdrop")
		?.addEventListener("click", () => {
			clearSessionPollTimer();
			state.activeSessionId = null;
			closeSlideout("session-detail-panel", "pt-slideout-backdrop");
		});
	document
		.getElementById("pt-pause-btn")
		?.addEventListener("click", () => pauseSession(state.activeSessionId));
	document
		.getElementById("pt-resume-btn")
		?.addEventListener("click", () => resumeSession(state.activeSessionId));
	document
		.getElementById("pt-close-btn")
		?.addEventListener("click", () => closeSession(state.activeSessionId));

	// Snapshot drawer
	document
		.getElementById("pt-trades-body")
		?.addEventListener("click", (event) => {
			const button = event.target.closest("[data-decision-trade-id]");
			if (!button || button.disabled) return;
			openDecisionDrawer(Number(button.dataset.decisionTradeId));
		});
	document
		.getElementById("snapshot-drawer-close")
		?.addEventListener("click", closeSnapshotDrawer);
	document
		.getElementById("snapshot-drawer-backdrop")
		?.addEventListener("click", closeSnapshotDrawer);
	document.addEventListener("keydown", (event) => {
		if (event.key === "Escape" && state.decisionDrawerOpen) {
			closeSnapshotDrawer();
		}
	});

	// Settings
	document
		.getElementById("btn-check-health")
		?.addEventListener("click", checkHealth);
	document
		.getElementById("btn-trigger-intraday")
		?.addEventListener("click", triggerIntradayExecution);

	// Filters
	setupFilters();

	// Initial load
	checkHealth();
	const savedUI = loadUIState();
	const targetPage = savedUI.page || "overview";
	await Promise.resolve(navigateTo(targetPage)).catch(() => {});

	// Replay persisted filter selections (rerun click → re-render with filter)
	const savedFilters = savedUI.filters || {};
	for (const attr of FILTER_ATTRS) {
		const value = savedFilters[attr];
		if (!value || value === "all") continue;
		const btn = document.querySelector(`[${attr}="${value}"]`);
		if (btn && !btn.classList.contains("is-active")) btn.click();
	}

	// Replay persisted slideout
	const slideout = savedUI.slideout;
	if (slideout && slideout.type && slideout.id != null) {
		try {
			switch (slideout.type) {
				case "strategy":
					showStrategyDetail(slideout.id);
					break;
				case "group":
					await showGroupDetail(slideout.id);
					break;
				case "session":
					await showSessionDetail(slideout.id);
					break;
			}
		} catch {
			saveUIState({ slideout: null });
		}
	}
});
