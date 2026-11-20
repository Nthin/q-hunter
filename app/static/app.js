/**
 * Q Hunter — Frontend Application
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
	sessions: [],
	systemConfig: null,
	dashboardStatus: null,
	runtimeOverview: null,
	sweepPage: null,
	resourceStates: {},
	requestControllers: new Map(),
	pageRefreshTimer: null,
	healthRefreshTimer: null,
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
	// 会话列表排序（UX P0-3）
	sessionSortKey: null,
	sessionSortAsc: false,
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
function _extractApiErrorDetail(text, status) {
	if (!text) return `HTTP ${status}`;
	try {
		const payload = JSON.parse(text);
		if (typeof payload?.detail === "string") return payload.detail;
		if (Array.isArray(payload?.detail)) {
			return payload.detail
				.map((item) => item?.msg || item?.message || JSON.stringify(item))
				.join("; ");
		}
		if (payload?.message) return String(payload.message);
	} catch {
		/* plain text body */
	}
	return text;
}

const API = {
	async get(path, options = {}) {
		const res = await fetch(`/api${path}`, { signal: options.signal });
		if (!res.ok) {
			const text = await res.text();
			throw new Error(_extractApiErrorDetail(text, res.status));
		}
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
			throw new Error(_extractApiErrorDetail(text, res.status));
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

function isAbortError(error) {
	return error?.name === "AbortError";
}

async function runLatestRequest(key, callback) {
	state.requestControllers.get(key)?.abort();
	const controller = new AbortController();
	state.requestControllers.set(key, controller);
	try {
		return await callback(controller.signal);
	} finally {
		if (state.requestControllers.get(key) === controller) {
			state.requestControllers.delete(key);
		}
	}
}

function abortRequest(key) {
	state.requestControllers.get(key)?.abort();
	state.requestControllers.delete(key);
}

function setResourceState(key, status, error = null) {
	state.resourceStates[key] = {
		status,
		error: error ? String(error.message || error) : null,
		observedAt: new Date().toISOString(),
	};
}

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

function getStatusMeta(status) {
	const meta = {
		ok: { label: "正常", tone: "ok" },
		degraded: { label: "降级", tone: "warning" },
		blocked: { label: "阻断", tone: "error" },
		unknown: { label: "未知", tone: "neutral" },
		loading: { label: "加载中", tone: "neutral" },
		error: { label: "请求失败", tone: "error" },
		stale: { label: "已陈旧", tone: "warning" },
	};
	return meta[status] || { label: fmt(status, "未知"), tone: "neutral" };
}

function formatEvidenceTime(item) {
	if (!item) return "来源时间未知";
	const source = item.source_at ? fmtDateTime(item.source_at) : "无正向证据";
	const age =
		item.age_seconds == null
			? "时效未知"
			: `距今 ${formatSecondsToChinese(item.age_seconds)}`;
	return `来源 ${source} · ${age}`;
}

const REASON_CODE_LABELS = {
	bridge_account_snapshot_ok: "交易账户快照可读",
	bridge_account_snapshot_unavailable: "交易账户快照不可用",
	bridge_unreachable: "交易通道不可达",
	account_snapshot_unavailable: "账户快照不可用",
	withdraw_window_open: "已进入提现申请时间窗",
	withdraw_window_not_open: "尚未进入提现申请时间窗",
	withdraw_request_allowed: "允许申请提现",
	scheduler_unavailable: "调度器不可用",
	scheduler_running: "调度器运行中",
	scheduler_not_running: "调度器未运行",
	daily_worker_not_finished: "日终任务尚未结束",
	daily_worker_completed_today: "日终任务今日已完成",
	daily_worker_completion_unknown: "日终任务完成状态未知",
	daily_worker_status_failed: "日终任务状态读取失败",
	ledger_enabled: "台账已启用",
	ledger_not_enabled: "台账未启用",
	ledger_not_found: "台账不存在",
	settled_today: "今日已结算",
	settlement_not_completed_today: "今日尚未结算",
	order_silence_confirmed: "账户订单已静默",
	no_active_withdrawal: "无活跃提现申请",
	active_withdrawal_exists: "存在活跃提现申请",
	no_realization_inflight: "无在途变现占用",
	realization_inflight_exists: "存在在途变现占用",
	withdrawable_amount_available: "可提现金额大于零",
	withdrawable_amount_empty: "可提现金额为零",
	terminal_quote_ok: "终端行情正常",
	terminal_quote_fallback: "终端行情降级",
	terminal_quote_unavailable: "终端行情不可用",
	application_online: "应用在线",
	database_query_ok: "数据库查询正常",
	database_query_failed: "数据库查询失败",
	no_positive_evidence: "缺少当前正向证据",
	token_missing: "鉴权令牌缺失",
	sweep_status_request_failed: "浮盈落袋状态请求失败",
};

function getReasonCodeLabel(code) {
	if (!code) return "-";
	return REASON_CODE_LABELS[code] || String(code);
}

function statusDetailText(item, fallback = "暂无详情") {
	if (!item) return fallback;
	const reason = item.reason_code
		? getReasonCodeLabel(item.reason_code)
		: "状态说明缺失";
	const error = item.error ? ` · ${item.error}` : "";
	return `${formatEvidenceTime(item)} · ${reason}${error}`;
}

function getUniverseScopeLabel(scope) {
	const labels = {
		main_board_a_share: "沪深主板",
	};
	return labels[scope] || scope || "-";
}

function formatSelectionFiltersSummary(filters = {}) {
	const parts = [];
	if (Array.isArray(filters.boards) && filters.boards.length) {
		parts.push(`板块 ${filters.boards.join("/")}`);
	} else {
		parts.push("默认主板范围");
	}
	if (filters.exclude_st) parts.push("排除ST");
	if (filters.min_market_cap != null) {
		parts.push(`最低市值 ${fmt(filters.min_market_cap)} 亿`);
	}
	if (filters.min_turnover_rate != null) {
		const rate = Number(filters.min_turnover_rate);
		parts.push(
			`最低换手率 ${Number.isFinite(rate) ? `${(rate * 100).toFixed((rate * 100) % 1 === 0 ? 0 : 2)}%` : fmt(filters.min_turnover_rate)}`,
		);
	}
	if (filters.exclude_new_listing_days_lt != null) {
		parts.push(
			`排除上市不足 ${fmt(filters.exclude_new_listing_days_lt)} 个交易日`,
		);
	}
	if (filters.limit != null) parts.push(`数量上限 ${fmt(filters.limit)}`);
	return parts.join(" · ") || "无额外筛选";
}

function formatExecutionConstraintsSummary(constraints = {}) {
	const parts = [];
	if (constraints.entry_time_window) {
		parts.push(`开仓时段 ${constraints.entry_time_window}`);
	}
	if (constraints.exit_time_window) {
		parts.push(`平仓时段 ${constraints.exit_time_window}`);
	}
	if (constraints.prefer_liquid_names) parts.push("优先流动性较好标的");
	return parts.join(" · ") || "无额外执行约束";
}

function formatGroupPolicySummary(group) {
	if (!group) return "组配置未知";
	const status = group.enabled ? "已启用" : "已停用";
	return [
		`组状态 ${status}`,
		`股票范围 ${getUniverseScopeLabel(group.universe_scope)}`,
		`筛选 ${formatSelectionFiltersSummary(group.selection_filters || {})}`,
		`执行 ${formatExecutionConstraintsSummary(group.execution_constraints || {})}`,
	].join(" · ");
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
		main_board_non_st_snapshot: "主板非 ST 范围快照",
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
	const resource = state.resourceStates.candidateSummary || {
		status: "unknown",
	};
	if (resource.status === "loading") {
		panel.innerHTML = '<div class="empty-state">候选快照加载中…</div>';
		return;
	}
	if (resource.status === "error") {
		panel.innerHTML = `<div class="empty-state">候选快照请求失败：${escapeSweepHtml(resource.error || "未知错误")}</div>`;
		return;
	}
	const activeSessions = getActiveGroupSessions();
	const summaryCards = activeSessions.length
		? `<div class="pt-candidate-grid">${activeSessions
				.map((session) => {
					const summary = getGroupCandidateSummary(session.group_id);
					const group = state.strategyGroups.find(
						(item) => item.id === session.group_id,
					);
					const baseCount = summary?.base_coarse_count;
					const executionCount = summary?.execution_candidate_count;
					const runtimeCount = summary?.runtime_candidate_count;
					const heldCount = summary?.held_symbol_count;
					const fieldContract = summary?.field_contract_summary || {};
					const marketCoverage = summary?.market_cap_coverage_summary || {};
					const noteTitle = [
						`${getCandidateMetricLabel("base_coarse_count")}：${fmt(baseCount)}`,
						`${getCandidateMetricLabel("execution_candidate_count")}：${fmt(executionCount)}`,
						`当前持仓：${fmt(heldCount)}`,
					]
						.filter(Boolean)
						.join("｜");
					const policySummary = formatGroupPolicySummary(group);
					return `
						<article class="pt-candidate-card">
							<div class="pt-candidate-card-head">
								<div>
									<h4>${fmt(session.group_name || `策略组 #${session.group_id}`)}</h4>
									<p class="pt-candidate-card-meta">${summary ? `候选交易日 ${fmt(summary.used_snapshot_trade_date || summary.trade_date)}${summary.stale_snapshot ? " · 已陈旧" : " · 当日快照"}` : "候选摘要缺失，状态未知"}</p>
								</div>
								<span class="badge ${summary?.stale_snapshot ? "badge--experimental" : summary ? "badge--active" : "badge--disabled"}">${summary?.stale_snapshot ? "陈旧" : summary ? "进行中" : "未知"}</span>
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
							<p class="pt-candidate-card-note" title="${noteTitle}">运行池 ${fmt(runtimeCount)} 只 · 持仓 ${fmt(heldCount)} 只 · 字段就绪 ${fmt(fieldContract.ready_count)}/${fmt(fieldContract.total_count)} · 市值覆盖 ${fmtPct(marketCoverage.coverage_ratio)}</p>
							<p class="pt-candidate-card-note" title="${escapeSweepHtml(policySummary)}">${escapeSweepHtml(policySummary)}</p>
							<div class="button-row">
								<button class="secondary-button" onclick="showSessionDetail(${session.id})">查看会话详情<i data-lucide="arrow-up-right"></i></button>
							</div>
						</article>`;
				})
				.join("")}</div>`
		: '<div class="empty-state">当前没有进行中的模拟会话</div>';
	const summaryDates = (state.strategyGroupCandidateSummary || [])
		.map((item) => item.used_snapshot_trade_date || item.trade_date)
		.filter(Boolean)
		.sort();
	const latestSummaryDate = summaryDates.at(-1);
	const staleCount = (state.strategyGroupCandidateSummary || []).filter(
		(item) => item.stale_snapshot,
	).length;
	panel.innerHTML = `
		<div class="candidate-summary-head">
			<div>
				<p class="section-kicker">运行池概览</p>
				<h4>当前模拟交易监控范围</h4>
				<p class="detail-copy compact">执行候选仅使用 /strategy-groups/candidate-summary；基础市场快照不参与候选裁决。</p>
			</div>
			<div class="candidate-summary-stats">
				<span>截至交易日 ${fmt(latestSummaryDate)}</span>
				<span>陈旧快照 ${fmt(staleCount)}</span>
				<span>权威来源 candidate-summary</span>
			<span title="当前处于进行中状态的策略组数量。">运行中策略组 ${fmt(activeSessions.length)}</span>
			</div>
		</div>
		${summaryCards}
	`;
	refreshIcons();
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

// ═══ Lucide 动态图标刷新 ═══
function refreshIcons() {
	if (window.lucide) window.lucide.createIcons();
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
	const iconName =
		type === "success"
			? "circle-check-big"
			: type === "error"
				? "triangle-alert"
				: "info";
	const icon = document.createElement("i");
	icon.setAttribute("data-lucide", iconName);
	t.appendChild(icon);
	t.appendChild(document.createTextNode(msg));
	if (type === "error") {
		// 关键失败（如提现/确认失败）不自动消失，需手动关闭，避免信息被错过
		const close = document.createElement("button");
		close.className = "toast-close";
		close.type = "button";
		close.title = "关闭";
		close.innerHTML = '<i data-lucide="x"></i>';
		close.addEventListener("click", () => t.remove());
		t.appendChild(close);
	} else {
		setTimeout(() => t.remove(), 4000);
	}
	c.appendChild(t);
	refreshIcons();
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
		if (document.hidden) return;
		await loadStrategyGroups({ silent: true });
	}, 60000);
}

// ═══════════════════════════════════════════════════════════
// Unified Refresh Framework（页面可见性停止轮询 + loader 内取消旧请求）
// ═══════════════════════════════════════════════════════════
function _evidenceNow() {
	// 轮询节奏只信最近一次后台响应的服务器观测时间；无证据时退回浏览器时钟
	const observed =
		state.runtimeOverview?.observed_at ||
		state.sweepPage?.observed_at ||
		state.dashboardStatus?.observed_at;
	const parsed = observed ? new Date(observed) : null;
	return parsed && !Number.isNaN(parsed.getTime()) ? parsed : new Date();
}

function isMarketSessionNow() {
	// 宽松盘中窗口 09:15-11:35 / 12:55-15:05，仅决定轮询节奏，不做业务裁决
	const now = _evidenceNow();
	const day = now.getDay();
	if (day === 0 || day === 6) return false;
	const minutes = now.getHours() * 60 + now.getMinutes();
	return (
		(minutes >= 555 && minutes <= 695) || (minutes >= 775 && minutes <= 905)
	);
}

function _sweepNeedsFastPoll() {
	const now = _evidenceNow();
	const minutes = now.getHours() * 60 + now.getMinutes();
	if (minutes >= 925 && minutes <= 960) return true; // 15:25-16:00 提现确认窗口
	const withdrawals = state.sweepPage?.components?.withdrawals?.data?.items;
	if ((withdrawals || []).some((item) => item.status === "requested")) {
		return true;
	}
	const ledger = state.sweepPage?.components?.ledger?.data;
	return Boolean(
		ledger &&
			(Number(ledger.pending_realization || 0) > 0 ||
				Number(ledger.realization_inflight || 0) > 0),
	);
}

const PAGE_REFRESH_RULES = {
	overview: { interval: () => 15000, loader: () => loadOverview() },
	"paper-trading": {
		interval: () => (isMarketSessionNow() ? 5000 : 30000),
		loader: () => loadSessions(),
	},
	"profit-sweep": {
		interval: () => (_sweepNeedsFastPoll() ? 15000 : 60000),
		loader: () => loadProfitSweepPage(),
	},
	settings: { interval: () => 30000, loader: () => loadSettings() },
	// comparison 保持日级手动刷新；strategy-groups 沿用既有 60s 轮询
};

function stopPageRefresh() {
	if (state.pageRefreshTimer) {
		clearTimeout(state.pageRefreshTimer);
		state.pageRefreshTimer = null;
	}
}

function schedulePageRefresh() {
	stopPageRefresh();
	const page = state.currentPage;
	const rule = PAGE_REFRESH_RULES[page];
	if (!rule || document.hidden) return;
	state.pageRefreshTimer = setTimeout(() => {
		state.pageRefreshTimer = null;
		if (document.hidden || state.currentPage !== page) return;
		Promise.resolve(rule.loader())
			.catch(() => {})
			.finally(() => {
				if (state.currentPage === page) schedulePageRefresh();
			});
	}, rule.interval());
}

function stopHealthRefresh() {
	if (state.healthRefreshTimer) {
		clearTimeout(state.healthRefreshTimer);
		state.healthRefreshTimer = null;
	}
}

function scheduleHealthRefresh() {
	stopHealthRefresh();
	if (document.hidden) return;
	state.healthRefreshTimer = setTimeout(() => {
		state.healthRefreshTimer = null;
		checkHealth().finally(scheduleHealthRefresh);
	}, 15000);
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
const PAGE_META = {
	overview: "总览",
	strategies: "策略库",
	"strategy-groups": "策略组",
	"paper-trading": "模拟交易",
	comparison: "多组对比",
	"profit-sweep": "浮盈落袋",
	settings: "系统接入",
};

function navigateTo(page) {
	if (page !== "paper-trading") {
		clearSessionPollTimer();
	}
	if (page !== "strategy-groups") {
		clearStrategyGroupPollTimer();
	}
	stopPageRefresh();

	state.currentPage = page;
	saveUIState({ page });
	const pageLabel = document.getElementById("topbar-page-label");
	if (pageLabel && PAGE_META[page]) pageLabel.textContent = PAGE_META[page];
	document.querySelectorAll(".page-view").forEach((el) => {
		el.classList.toggle("hidden", el.dataset.pageName !== page);
		el.classList.toggle("page-view--active", el.dataset.pageName === page);
	});
	document
		.querySelectorAll(".sidebar-item, .mobile-dock-item")
		.forEach((el) => {
			el.classList.toggle("is-active", el.dataset.pageTarget === page);
		});
	closeMobileSidebar();
	syncMarketSessionPill();
	// Load page data on first visit
	let pending;
	switch (page) {
		case "overview":
			pending = loadOverview();
			break;
		case "strategies":
			pending = loadStrategies();
			break;
		case "strategy-groups":
			pending = loadStrategyGroups();
			break;
		case "paper-trading":
			// loadSessions 内部已消费 runtime-overview 并渲染 Bridge 账户面板
			pending = loadSessions();
			break;
		case "comparison":
			pending = loadComparisonPage();
			break;
		case "profit-sweep":
			pending = loadProfitSweepPage();
			break;
		case "settings":
			pending = loadSettings();
			break;
		default:
			pending = Promise.resolve();
	}
	return Promise.resolve(pending)
		.catch(() => {})
		.finally(() => schedulePageRefresh());
}

// ═══════════════════════════════════════════════════════════
// Page Loaders
// ═══════════════════════════════════════════════════════════

// 晨检行动区：聚合主链风险 / 调度异常 / 暂停会话 / 陈旧候选快照
// 全部数据来自总览已有接口，不做跨组件推断，不新增业务裁决
function renderOverviewActions() {
	const list = document.getElementById("ov-action-list");
	const count = document.getElementById("ov-action-count");
	if (!list) return;
	const items = [];
	(state.dashboardStatus?.risks || []).forEach((r) => {
		items.push({
			icon: "triangle-alert",
			tone: "danger",
			title: `主链风险：${r.component}`,
			detail: `${r.reason_code || "unknown"}${r.error ? ` · ${r.error}` : ""}`,
			target: "settings",
			action: "去系统接入",
		});
	});
	(state.dashboardStatus?.observations || []).forEach((r) => {
		items.push({
			icon: "info",
			tone: "warning",
			title: `上游降级：${r.component}`,
			detail: `${r.reason_code || "unknown"}${r.error ? ` · ${r.error}` : ""}`,
			target: "settings",
			action: "查看接入",
		});
	});
	const sched = state.dashboardStatus?.components?.scheduler;
	if (sched && sched.status && sched.status !== "ok") {
		items.push({
			icon: "timer",
			tone: "warning",
			title: "调度执行需要关注",
			detail: `${getStatusMeta(sched.status).label} · ${sched.reason_code || "-"}${sched.error ? ` · ${sched.error}` : ""}`,
			target: "settings",
			action: "查看链路",
		});
	}
	const paused = (state.sessions || []).filter((s) => s.status === "paused");
	if (paused.length) {
		items.push({
			icon: "pause",
			tone: "warning",
			title: `${paused.length} 个会话已暂停`,
			detail: paused
				.map((s) => s.group_name || `Group #${s.group_id}`)
				.join("、"),
			target: "paper-trading",
			action: "去模拟交易",
		});
	}
	const stale = (state.strategyGroupCandidateSummary || []).filter(
		(item) => item.stale_snapshot,
	);
	if (stale.length) {
		items.push({
			icon: "history",
			tone: "warning",
			title: `${stale.length} 个候选快照已陈旧`,
			detail:
				"执行候选基于历史快照，仅用于展示判断，以 candidate-summary 为权威",
			target: "paper-trading",
			action: "查看运行池",
		});
	}
	if (count) {
		count.textContent = items.length ? `${items.length} 项待处理` : "无待办";
	}
	if (!items.length) {
		list.innerHTML = `<div class="action-all-ok"><i data-lucide="circle-check-big"></i><span>主链、会话与候选快照均无待办事项</span></div>`;
	} else {
		list.innerHTML = items
			.map(
				(it) => `<div class="action-item action-item--${it.tone}">
					<i data-lucide="${it.icon}"></i>
					<div class="action-item-body">
						<strong>${escapeSweepHtml(it.title)}</strong>
						<span>${escapeSweepHtml(it.detail)}</span>
					</div>
					<button class="secondary-button comparison-jump-btn" type="button" onclick="navigateTo('${it.target}')">${it.action}<i data-lucide="arrow-up-right"></i></button>
				</div>`,
			)
			.join("");
	}
	refreshIcons();
}

async function loadOverview() {
	try {
		await runLatestRequest("overview-page", async (signal) => {
			const [groupsResult, runtimeResult, dashboardResult, candidateResult] =
				await Promise.allSettled([
					API.get("/strategy-groups", { signal }),
					API.get("/paper-trading/runtime-overview", { signal }),
					API.get("/system/dashboard-status", { signal }),
					API.get("/strategy-groups/candidate-summary", { signal }),
				]);

			if (candidateResult.status === "fulfilled") {
				state.strategyGroupCandidateSummary = candidateResult.value.items || [];
			}

			if (groupsResult.status === "fulfilled") {
				state.strategyGroups = groupsResult.value.items || [];
				_setText("ov-group-total", state.strategyGroups.length);
				setResourceState("overviewGroups", "ok");
			} else if (!isAbortError(groupsResult.reason)) {
				_setText("ov-group-total", "未知");
				setResourceState("overviewGroups", "error", groupsResult.reason);
			}

			let activeSessions = null;
			if (runtimeResult.status === "fulfilled") {
				const sessionStatus = runtimeResult.value.components?.sessions || {};
				const items = sessionStatus.data?.items;
				if (Array.isArray(items)) {
					state.sessions = items;
					activeSessions = items.filter((item) => item.status === "active");
					_setText("ov-group-active", activeSessions.length);
					_setText("ov-paper-active", activeSessions.length);
					_setText(
						"ov-paper-equity",
						activeSessions.length
							? fmtCurrency(activeSessions[0].current_equity)
							: "-",
					);
					setResourceState(
						"overviewSessions",
						sessionStatus.status || "unknown",
						sessionStatus.error,
					);
				} else {
					_setText("ov-group-active", "未知");
					_setText("ov-paper-active", "未知");
					_setText("ov-paper-equity", "未知");
					setResourceState(
						"overviewSessions",
						"error",
						sessionStatus.error || "会话证据不可用",
					);
				}
			} else if (!isAbortError(runtimeResult.reason)) {
				_setText("ov-group-active", "未知");
				_setText("ov-paper-active", "未知");
				_setText("ov-paper-equity", "未知");
				setResourceState("overviewSessions", "error", runtimeResult.reason);
			}

			if (dashboardResult.status === "fulfilled") {
				state.dashboardStatus = dashboardResult.value;
				const meta = getStatusMeta(dashboardResult.value.status);
				_setText(
					"ov-health-status",
					`${meta.label} (${dashboardResult.value.status})`,
				);
				_setText(
					"ov-last-sync",
					fmtDateTime(dashboardResult.value.observed_at),
				);
				const risk = dashboardResult.value.risks?.[0];
				const observation = dashboardResult.value.observations?.[0];
				const riskBanner = document.getElementById("ov-risk-banner");
				if (riskBanner) {
					riskBanner.classList.toggle("is-danger", Boolean(risk));
					riskBanner.classList.toggle(
						"is-ok",
						!risk && !observation && dashboardResult.value.status === "ok",
					);
				}
				_setText(
					"ov-primary-risk",
					risk
						? `最重要风险：${risk.component} · ${risk.reason_code}${risk.error ? ` · ${risk.error}` : ""}`
						: observation
							? `当前无主链风险；上游降级：${observation.component} · ${observation.reason_code}`
							: "最重要风险：当前无阻断或降级项",
				);
			} else if (!isAbortError(dashboardResult.reason)) {
				_setText("ov-health-status", "未知 (unknown)");
				_setText("ov-last-sync", "请求失败");
				_setText(
					"ov-primary-risk",
					`最重要风险：主链状态请求失败 · ${dashboardResult.reason?.message || dashboardResult.reason}`,
				);
			}

			const sessBody = document.getElementById("ov-active-sessions-body");
			if (!Array.isArray(activeSessions)) {
				sessBody.innerHTML =
					'<tr><td colspan="6" class="empty-row">会话请求失败，数量与资产均为未知</td></tr>';
			} else if (activeSessions.length === 0) {
				sessBody.innerHTML =
					'<tr><td colspan="6" class="empty-row">暂无活跃会话 · <button class="secondary-button comparison-jump-btn" type="button" onclick="navigateTo(\'paper-trading\')">去开启模拟会话</button></td></tr>';
			} else {
				sessBody.innerHTML = activeSessions
					.map((s) => {
						const retComparable = s.equity_metrics?.return_comparable !== false;
						const ret =
							retComparable && s.baseline_equity != null && s.baseline_equity > 0
								? (s.current_equity - s.baseline_equity) / s.baseline_equity
								: null;
						const retTone = ret == null ? "" : ret >= 0 ? "positive" : "negative";
						const retText =
							ret != null
								? fmtPct(ret)
								: !retComparable
									? "— (含外部现金流)"
									: fmtPct(null);
						return `
          <tr class="is-clickable-row" title="点击打开该会话详情" onclick="navigateTo('paper-trading').then(() => showSessionDetail(${s.id}))">
            <td><strong>${fmt(s.group_name || `Group #${s.group_id}`)}</strong></td>
            <td class="mono">${fmtCurrency(s.baseline_equity)}</td>
            <td class="mono">${fmtCurrency(s.current_equity)}</td>
            <td class="mono" data-tone="${retTone}">${retText}</td>
            <td><span class="badge badge--active">运行中</span></td>
            <td>${fmtDateTime(s.last_intraday_tick_at)}<br><small>会话 tick 来源时间</small></td>
          </tr>
        `;
					})
					.join("");
			}
		});
		renderOverviewActions();
	} catch (err) {
		if (isAbortError(err)) return;
		_setText("ov-group-total", "未知");
		_setText("ov-group-active", "未知");
		_setText("ov-paper-active", "未知");
		_setText("ov-paper-equity", "未知");
		_setText("ov-health-status", "未知 (unknown)");
		_setText("ov-last-sync", "请求失败");
		_setText(
			"ov-primary-risk",
			`最重要风险：总览加载失败 · ${err.message || err}`,
		);
		renderOverviewActions();
	}
}

// ═══════════════════════════════════════════════════════════
// Comparison Page (任务 #6 - B 多策略组对比)
// ═══════════════════════════════════════════════════════════
// ═══ ECharts 明亮主题契约（宣纸白 × 墨金） ═══
const QH_CHART_TEXT = "#7A7568";
const QH_CHART_AXIS = "rgba(110,100,78,0.3)";
const QH_CHART_SPLIT = "rgba(110,100,78,0.1)";
const QH_CHART_TOOLTIP = {
	backgroundColor: "rgba(255,255,255,0.96)",
	borderColor: "rgba(166,124,26,0.4)",
	borderWidth: 1,
	textStyle: { color: "#1E2128", fontSize: 12 },
	extraCssText:
		"backdrop-filter: blur(10px); border-radius: 10px; box-shadow: 0 12px 32px rgba(70,58,34,0.16); padding: 10px 14px;",
};
const QH_CHART_LEGEND = { textStyle: { color: QH_CHART_TEXT, fontSize: 11 } };
function qhChartAxis(extra = {}) {
	return {
		axisLabel: {
			color: QH_CHART_TEXT,
			fontSize: 11,
			...(extra.axisLabel || {}),
		},
		axisLine: { lineStyle: { color: QH_CHART_AXIS } },
		axisTick: { show: false },
		...extra,
	};
}
function qhChartValueAxis(extra = {}) {
	const axis = qhChartAxis(extra);
	axis.splitLine = { lineStyle: { color: QH_CHART_SPLIT } };
	return axis;
}

const COMPARISON_CHART_PALETTE = [
	"#A67C1A",
	"#E5484D",
	"#0C9B72",
	"#2F6FED",
	"#8B5CF6",
	"#D97706",
	"#0E9BB8",
	"#D4537E",
	"#7C9A3D",
	"#8B8E9B",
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

		// 全选 / 清空（尊重「包含已关闭」过滤口径）
		document
			.getElementById("comparison-select-all")
			?.addEventListener("click", () => {
				const filtered = state.comparisonIncludeClosed
					? state.sessions
					: state.sessions.filter((s) => s.status !== "closed");
				state.comparisonSelectedSessionIds = filtered.map((s) => s.id);
				persistComparisonState();
				renderComparisonChecklist(state.sessions);
				scheduleComparisonFetch();
			});
		document
			.getElementById("comparison-clear")
			?.addEventListener("click", () => {
				state.comparisonSelectedSessionIds = [];
				persistComparisonState();
				renderComparisonChecklist(state.sessions);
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
				const statusLabel =
					s.status === "active"
						? "进行中"
						: s.status === "paused"
							? "已暂停"
							: s.status === "closed"
								? "已关闭"
								: fmt(s.status);
				const statusBadge = `<span class="badge badge--${s.status}">${statusLabel}</span>`;
				const retComparable = s.equity_metrics?.return_comparable !== false;
				const ret =
					retComparable && s.baseline_equity > 0 && s.current_equity != null
						? (s.current_equity - s.baseline_equity) / s.baseline_equity
						: null;
				const retLabel =
					ret == null
						? !retComparable
							? '<span class="comparison-checklist-pnl">含外部现金流</span>'
							: ""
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
		.map(
			(w) =>
				`<div class="comparison-warning-item"><i data-lucide="triangle-alert"></i><span>${fmt(w)}</span></div>`,
		)
		.join("");
	refreshIcons();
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
				...QH_CHART_TOOLTIP,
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
			legend: { top: 0, ...QH_CHART_LEGEND },
			grid: { left: 78, right: 82, top: 40, bottom: 30 },
			xAxis: qhChartAxis({ type: "category", data: dates }),
			yAxis: [
				qhChartValueAxis({
					type: "value",
					scale: true,
					name: "可交易权益",
					nameTextStyle: { color: QH_CHART_TEXT },
					axisLabel: {
						color: QH_CHART_TEXT,
						fontSize: 11,
						formatter: (value) => Number(value).toLocaleString("zh-CN"),
					},
				}),
				qhChartValueAxis({
					type: "value",
					scale: true,
					name: "锁定额 / 风险缺口",
					nameTextStyle: { color: QH_CHART_TEXT },
					axisLabel: {
						color: QH_CHART_TEXT,
						fontSize: 11,
						formatter: (value) => Number(value).toLocaleString("zh-CN"),
					},
				}),
			],
			series: [
				{ ...line("可交易权益", "trading_equity", "#A67C1A"), yAxisIndex: 0 },
				{ ...line("在账锁定额", "swept_profit", "#2F6FED"), yAxisIndex: 1 },
				{
					...line("背书缺口", "sweep_backing_gap", "#E5484D"),
					yAxisIndex: 1,
					lineStyle: { color: "#E5484D", width: 2, type: "dashed" },
				},
				{
					...line("变现缺口", "sweep_realization_gap", "#8B5CF6"),
					yAxisIndex: 1,
					lineStyle: { color: "#8B5CF6", width: 2, type: "dashed" },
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

// ═══════════════════════════════════════════════════════════
// Profit Sweep page (浮盈落袋)
// ═══════════════════════════════════════════════════════════
function _sweepMoney(value) {
	const n = Number(value);
	return Number.isFinite(n) ? n : 0;
}

function _setText(id, value) {
	const el = document.getElementById(id);
	if (el) el.textContent = value;
}

function _renderSweepLedger(
	ledgerComponent,
	accountComponent,
	settlement,
	withdrawalsComponent,
	observedAt = null,
) {
	const ledger = ledgerComponent?.data;
	const account = accountComponent?.data;
	const badge = document.getElementById("sweep-status-badge");
	if (!ledger || ledger.exists === false) {
		if (badge) {
			badge.className = "badge badge--disabled";
			badge.textContent =
				ledgerComponent?.status === "unknown" ? "未知" : "未建账";
		}
		_setText("sweep-account-id", fmt(ledger?.account_id));
		[
			"sweep-account-assets",
			"sweep-account-cash",
			"sweep-principal",
			"sweep-high-water",
			"sweep-last-settled",
			"sweep-locked",
			"sweep-capital-hold",
			"sweep-pending-withdrawal",
			"sweep-withdrawn-total",
			"sweep-pending-realization",
			"sweep-realization-inflight",
			"sweep-config",
			"sweep-withdrawable",
			"sweep-backing-required",
			"sweep-free-cash",
			"sweep-confirm-deadline",
			"sweep-ledger-updated",
		].forEach((id) => _setText(id, "-"));
		[
			"sweep-hero-withdrawable",
			"sweep-hero-locked",
			"sweep-hero-withdrawn",
			"sweep-hero-deadline",
		].forEach((id) => _setText(id, "-"));
		_setText("sweep-settle-status", getStatusMeta(settlement?.status).label);
		_setText("sweep-settle-source", statusDetailText(settlement));
		_setText("sweep-account-source", statusDetailText(accountComponent));
		return;
	}
	const status = String(ledger.status || "-");
	if (badge) {
		badge.className =
			status === "enabled"
				? "badge badge--enabled"
				: status === "alarm_readonly"
					? "badge badge--experimental"
					: "badge badge--disabled";
		badge.textContent = status;
	}
	const locked = _sweepMoney(ledger.locked_in_account);
	const pendingWd = _sweepMoney(ledger.pending_withdrawal);
	const withdrawable = Math.max(0, locked - pendingWd);
	_setText("sweep-account-id", fmt(ledger.account_id));
	_setText(
		"sweep-account-assets",
		accountComponent?.status === "ok"
			? fmtCurrency(account?.total_assets)
			: "未知",
	);
	_setText(
		"sweep-account-cash",
		accountComponent?.status === "ok"
			? fmtCurrency(account?.available_cash)
			: "未知",
	);
	_setText("sweep-account-source", statusDetailText(accountComponent));
	_setText("sweep-principal", fmtCurrency(ledger.principal));
	_setText("sweep-high-water", fmtCurrency(ledger.profit_high_water));
	_setText("sweep-last-settled", fmt(ledger.last_settled_trade_date));
	_setText("sweep-locked", fmtCurrency(ledger.locked_in_account));
	_setText("sweep-capital-hold", fmtCurrency(ledger.capital_hold));
	_setText("sweep-backing-required", fmtCurrency(ledger.backing_required));
	const freeCash =
		accountComponent?.status === "ok" && account?.available_cash != null
			? Number(account.available_cash) - Number(ledger.backing_required || 0)
			: null;
	_setText(
		"sweep-free-cash",
		freeCash == null ? "未知" : fmtCurrency(freeCash),
	);
	_setText("sweep-pending-withdrawal", fmtCurrency(ledger.pending_withdrawal));
	const reinvestedWithdrawn = Number(ledger.reinvested_withdrawn_total || 0);
	const withdrawnSummary =
		reinvestedWithdrawn > 0
			? `${fmtCurrency(ledger.withdrawn_total)}（已返投 ${fmtCurrency(reinvestedWithdrawn)} / 净外提 ${fmtCurrency(ledger.net_withdrawn_total ?? 0)}）`
			: fmtCurrency(ledger.withdrawn_total);
	_setText("sweep-withdrawn-total", withdrawnSummary);
	_setText(
		"sweep-pending-realization",
		fmtCurrency(ledger.pending_realization),
	);
	_setText(
		"sweep-realization-inflight",
		fmtCurrency(ledger.realization_inflight),
	);
	_setText(
		"sweep-config",
		`全额 / 无触发线 / ${fmtCurrency(ledger.sweep_step)}`,
	);
	_setText("sweep-withdrawable", fmtCurrency(withdrawable));
	_setText(
		"sweep-settle-status",
		`${getStatusMeta(settlement?.status).label} (${fmt(settlement?.status, "unknown")})`,
	);
	_setText("sweep-settle-source", statusDetailText(settlement));
	const activeWithdrawal = (withdrawalsComponent?.data?.items || []).find(
		(item) => item.status === "requested",
	);
	_setText(
		"sweep-confirm-deadline",
		activeWithdrawal
			? fmtDateTime(activeWithdrawal.confirmation_deadline)
			: "无活跃申请",
	);
	_setText("sweep-ledger-updated", fmtDateTime(ledger.updated_at));

	// ── 提现 Hero：可提现额 + 确认截止倒计时（以服务器观测时间为准） ──
	_setText("sweep-hero-withdrawable", fmtCurrency(withdrawable));
	_setText("sweep-hero-locked", fmtCurrency(ledger.locked_in_account));
	_setText("sweep-hero-withdrawn", withdrawnSummary);
	const heroDeadline = document.getElementById("sweep-hero-deadline");
	if (heroDeadline) {
		if (!activeWithdrawal) {
			heroDeadline.textContent = "无活跃申请";
			heroDeadline.classList.remove("is-urgent");
		} else {
			const observed = observedAt ? new Date(observedAt) : null;
			const deadline = new Date(activeWithdrawal.confirmation_deadline);
			const remainMs =
				observed &&
				!Number.isNaN(observed.getTime()) &&
				!Number.isNaN(deadline.getTime())
					? deadline.getTime() - observed.getTime()
					: null;
			if (remainMs == null) {
				heroDeadline.textContent = fmtDateTime(
					activeWithdrawal.confirmation_deadline,
				);
				heroDeadline.classList.remove("is-urgent");
			} else if (remainMs <= 0) {
				heroDeadline.textContent = "已过截止，等待系统过期处理";
				heroDeadline.classList.add("is-urgent");
			} else {
				heroDeadline.textContent = `剩余 ${formatSecondsToChinese(Math.round(remainMs / 1000))}`;
				heroDeadline.classList.toggle("is-urgent", remainMs < 3600000);
			}
		}
	}
}

function _renderSweepGuards(guardResult) {
	const list = document.getElementById("sweep-guard-list");
	const summary = document.getElementById("sweep-guard-summary");
	const btn = document.getElementById("btn-sweep-withdraw-request");
	const canRequest = Boolean(guardResult.can_request);
	if (!list) return;
	list.innerHTML = (guardResult.checks || [])
		.map(
			(
				c,
			) => `<li class="sweep-guard-item ${c.status === "ok" ? "is-ok" : "is-blocked"}">
				<span class="sweep-guard-flag">${getStatusMeta(c.status).label}</span>
				<strong>${escapeSweepHtml(c.label)}</strong>
				<span class="sweep-guard-detail">${escapeSweepHtml(c.detail)}${c.error ? ` · ${escapeSweepHtml(c.error)}` : ""}</span>
			</li>`,
		)
		.join("");
	if (summary) {
		summary.textContent = canRequest
			? "后台裁决通过，可申请"
			: `后台裁决阻断（${getReasonCodeLabel(guardResult.reason_code)}）`;
	}
	if (btn) {
		btn.disabled = !canRequest;
		btn.title = canRequest
			? "当前后台 request_gate 允许申请，提交时仍会原子重检"
			: "后台 request_gate 当前不允许申请";
	}
}

function _renderSweepPhase2(component) {
	const list = document.getElementById("sweep-phase2-list");
	const summary = document.getElementById("sweep-phase2-summary");
	if (!list || !summary) return;
	const checks = component?.data?.checks;
	if (!Array.isArray(checks)) {
		list.innerHTML =
			'<li class="empty-row">Phase 2 稳定性证据读取失败，当前状态未知</li>';
		summary.textContent = "未知 (unknown)";
		return;
	}
	list.innerHTML = checks
		.map(
			(
				item,
			) => `<li class="sweep-guard-item ${item.status === "ok" ? "is-ok" : "is-blocked"}">
				<span class="sweep-guard-flag">${getStatusMeta(item.status).label}</span>
				<strong>${escapeSweepHtml(item.label)}</strong>
				<span class="sweep-guard-detail">${escapeSweepHtml(getReasonCodeLabel(item.reason_code))}</span>
			</li>`,
		)
		.join("");
	summary.textContent = component.data.ready_for_review
		? "可评估开启（需人工确认）"
		: `${getStatusMeta(component.status).label}（${getReasonCodeLabel(component.reason_code)}）`;
}

function getSweepBusinessStatusLabel(status) {
	const labels = {
		requested: "待确认",
		confirmed: "已确认",
		cancelled: "已取消",
		expired: "已过期",
		pending: "待提交",
		submitted: "已提交",
		filled: "已成交",
		rejected: "已拒绝",
	};
	return labels[status] || "未知";
}

function _renderSweepWithdrawals(items) {
	const tbody = document.getElementById("sweep-withdrawals-body");
	if (!tbody) return;
	if (!items?.length) {
		tbody.innerHTML =
			'<tr><td class="empty-row" colspan="5">暂无提现申请</td></tr>';
		return;
	}
	tbody.innerHTML = items
		.map((row) => {
			const isRequested = row.status === "requested";
			const actions = isRequested
				? `<div class="button-row">
						<button class="primary-button" type="button" data-sweep-confirm="${escapeSweepHtml(row.request_id)}">确认</button>
						<button class="secondary-button" type="button" data-sweep-cancel="${escapeSweepHtml(row.request_id)}">取消</button>
					</div>`
				: "-";
			return `<tr>
				<td>${escapeSweepHtml(fmtDateTime(row.requested_at))}</td>
				<td class="numeric">${escapeSweepHtml(fmtCurrency(row.amount))}</td>
				<td>${escapeSweepHtml(getSweepBusinessStatusLabel(row.status))}<br><code>${escapeSweepHtml(row.status)}</code></td>
				<td>${escapeSweepHtml(fmt(row.note))}${isRequested ? `<br><small>截止 ${escapeSweepHtml(fmtDateTime(row.confirmation_deadline))}</small>` : ""}</td>
				<td>${actions}</td>
			</tr>`;
		})
		.join("");
}

function _renderSweepEvents(items) {
	const tbody = document.getElementById("sweep-events-body");
	if (!tbody) return;
	if (!items?.length) {
		tbody.innerHTML =
			'<tr><td class="empty-row" colspan="4">暂无事件</td></tr>';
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
}

function _renderSweepRealization(component) {
	const badge = document.getElementById("sweep-realization-badge");
	const tbody = document.getElementById("sweep-realization-body");
	if (!component || component.status !== "ok") {
		if (badge) {
			badge.className = "badge badge--health-error";
			badge.textContent = `${getStatusMeta(component?.status || "unknown").label} (${component?.status || "unknown"})`;
		}
		if (tbody) {
			tbody.innerHTML = `<tr><td class="empty-row" colspan="6">变现订单请求失败，启用状态与订单列表均为未知${component?.error ? `：${escapeSweepHtml(component.error)}` : ""}</td></tr>`;
		}
		return;
	}
	const payload = component.data || {};
	const enabled = Boolean(payload?.enabled);
	if (badge) {
		badge.className = enabled
			? "badge badge--enabled"
			: "badge badge--disabled";
		badge.textContent = enabled ? "Phase2 已启用" : "Phase2 关闭";
	}
	if (!tbody) return;
	const items = payload?.items || [];
	if (!items.length) {
		tbody.innerHTML =
			'<tr><td class="empty-row" colspan="6">暂无变现订单</td></tr>';
		return;
	}
	tbody.innerHTML = items
		.map(
			(row) => `<tr>
				<td>${escapeSweepHtml(fmt(row.trade_date))}</td>
				<td>${escapeSweepHtml(fmt(row.symbol))}</td>
				<td>${escapeSweepHtml(getSweepBusinessStatusLabel(row.status))}<br><code>${escapeSweepHtml(row.status)}</code></td>
				<td class="numeric">${escapeSweepHtml(fmt(row.filled_quantity ?? row.quantity))}</td>
				<td class="numeric">${escapeSweepHtml(fmtCurrency(row.occupied_amount))}</td>
				<td class="mono">${escapeSweepHtml(fmt(row.client_order_id))}</td>
			</tr>`,
		)
		.join("");
}

async function loadProfitSweepPage() {
	_setText("sweep-refresh-at", "加载中…");
	try {
		const payload = await runLatestRequest("profit-sweep-page", (signal) =>
			API.get("/paper-trading/sweep/status", { signal }),
		);
		state.sweepPage = payload;
		const components = payload.components || {};
		_renderSweepLedger(
			components.ledger,
			components.account,
			payload.settlement,
			components.withdrawals,
			payload.observed_at,
		);
		_renderSweepGuards(
			payload.request_gate || { checks: [], can_request: false },
		);
		_renderSweepPhase2(payload.phase2_stability);
		if (components.withdrawals?.status === "ok") {
			_renderSweepWithdrawals(components.withdrawals.data?.items || []);
		} else {
			document.getElementById("sweep-withdrawals-body").innerHTML =
				'<tr><td class="empty-row" colspan="5">提现记录请求失败，当前列表未知</td></tr>';
		}
		if (components.events?.status === "ok") {
			_renderSweepEvents(components.events.data?.items || []);
		} else {
			document.getElementById("sweep-events-body").innerHTML =
				'<tr><td class="empty-row" colspan="4">事件流请求失败，当前列表未知</td></tr>';
		}
		_renderSweepRealization(components.realization);
		_setText(
			"sweep-refresh-at",
			`${getStatusMeta(payload.status).label} (${payload.status}) · 观测 ${fmtDateTime(payload.observed_at)}`,
		);
	} catch (err) {
		if (isAbortError(err)) return;
		showToast(`浮盈落袋加载失败：${err.message || err}`, "error");
		_setText("sweep-refresh-at", "请求失败，所有动态状态均为未知");
		_renderSweepGuards({
			checks: [
				{
					status: "unknown",
					label: "后台 request_gate",
					detail: "状态接口请求失败",
					reason_code: "sweep_status_request_failed",
					error: err.message || String(err),
				},
			],
			can_request: false,
			reason_code: "sweep_status_request_failed",
		});
		_renderSweepPhase2(null);
		_renderSweepRealization(null);
		document.getElementById("sweep-withdrawals-body").innerHTML =
			'<tr><td class="empty-row" colspan="5">请求失败，提现记录未知</td></tr>';
		document.getElementById("sweep-events-body").innerHTML =
			'<tr><td class="empty-row" colspan="4">请求失败，事件流未知</td></tr>';
	}
}

async function submitSweepWithdrawRequest() {
	const amountEl = document.getElementById("sweep-withdraw-amount");
	const noteEl = document.getElementById("sweep-withdraw-note");
	const amount = Number(amountEl?.value);
	if (!Number.isFinite(amount) || amount <= 0) {
		showToast("请输入大于 0 的提现金额", "error");
		return;
	}
	const withdrawable = Number(
		state.sweepPage?.request_gate?.withdrawable_amount || 0,
	);
	if (amount > withdrawable) {
		showToast(`金额超过可提现锁定利润 ${fmtCurrency(withdrawable)}`, "error");
		return;
	}
	if (
		!(await askConfirm({
			title: "提交提现申请",
			message:
				`确认提交提现申请 ${fmtCurrency(amount)}？\n` +
				"申请成功后，请到掘金仿真/终端「出入金」减同等现金，再在次日 09:30 前点确认。",
			confirmText: "确认提交",
		}))
	) {
		return;
	}
	const btn = document.getElementById("btn-sweep-withdraw-request");
	if (btn) btn.classList.add("is-loading");
	try {
		await API.post("/paper-trading/sweep/withdraw/request", {
			amount,
			note: noteEl?.value?.trim() || null,
		});
		showToast("提现申请已提交", "success");
		if (amountEl) amountEl.value = "";
		await loadProfitSweepPage();
	} catch (err) {
		showToast(`提现申请失败：${err.message || err}`, "error");
	} finally {
		if (btn) btn.classList.remove("is-loading");
	}
}

async function confirmSweepWithdrawal(requestId) {
	if (
		!(await askConfirm({
			title: "确认提现核销",
			message:
				"确认前请确保已在掘金侧完成真实出金，且申请后无新增订单。\n" +
				"系统将校验现金差 ≈ 申请金额。是否继续？",
			confirmText: "确认核销",
		}))
	) {
		return;
	}
	try {
		await API.post("/paper-trading/sweep/withdraw/confirm", {
			request_id: requestId,
			note: "ui_confirm",
		});
		showToast("提现已确认核销", "success");
		await loadProfitSweepPage();
	} catch (err) {
		showToast(`确认失败：${err.message || err}`, "error");
	}
}

async function cancelSweepWithdrawal(requestId) {
	if (
		!(await askConfirm({
			title: "取消提现申请",
			message: "确认取消该提现申请？锁定额将回到可提现池。",
			confirmText: "确认取消",
			danger: true,
		}))
	)
		return;
	try {
		await API.post("/paper-trading/sweep/withdraw/cancel", {
			request_id: requestId,
			note: "ui_cancel",
		});
		showToast("提现申请已取消", "success");
		await loadProfitSweepPage();
	} catch (err) {
		showToast(`取消失败：${err.message || err}`, "error");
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
				...QH_CHART_TOOLTIP,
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
				...QH_CHART_LEGEND,
			},
			grid: { left: 60, right: 30, top: 40, bottom: 30 },
			xAxis: qhChartAxis({
				type: "category",
				data: allDates,
			}),
			yAxis: qhChartValueAxis({
				type: "value",
				scale: true,
				axisLabel: {
					color: QH_CHART_TEXT,
					fontSize: 11,
					formatter(value) {
						return isRelative
							? Number(value).toFixed(3)
							: Number(value).toLocaleString("zh-CN");
					},
				},
			}),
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
	document
		.querySelectorAll(".comparison-kpi-table thead th[data-sort-key]")
		.forEach((th) => {
			const active = th.dataset.sortKey === sortKey;
			th.classList.toggle("is-sorted", active);
			th.classList.toggle("is-sorted-asc", active && ascending);
		});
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
		updateFilterTabCounts();
		applyStrategyFilterAndSearch();
	} catch (err) {
		console.error("Strategies load error:", err);
		document.getElementById("strategy-cards-grid").innerHTML =
			'<div class="empty-state">加载失败</div>';
	}
}

function renderStrategyCards(strategies) {
	const grid = document.getElementById("strategy-cards-grid");
	if (strategies.length === 0) {
		grid.innerHTML = '<div class="empty-state">暂无匹配策略</div>';
		return;
	}
	grid.innerHTML = strategies
		.map((s) => {
			const holdText =
				(typeof HOLDING_PERIOD_LABELS !== "undefined" &&
					HOLDING_PERIOD_LABELS[s.holding_period]) ||
				s.holding_period ||
				"-";
			return `
    <div class="strategy-card" data-category="${escapeHtml(s.category || "")}" onclick="showStrategyDetail('${s.code}')">
      <div class="strategy-card-header">
        <div>
          <h4>${fmt(s.name)}</h4>
          <span class="strategy-card-code">${escapeHtml(s.code || "")}</span>
        </div>
        <div class="strategy-card-meta">
          <span class="badge badge--${s.category}"><i data-lucide="${s.category === "hunt" ? "crosshair" : "shield-alert"}"></i>${s.category === "hunt" ? "Hunt" : "Avoid"}</span>
          <span class="badge badge--${s.status === "enabled" ? "enabled" : "experimental"}">${s.status === "enabled" ? "可用" : "暂不可用"}</span>
        </div>
      </div>
      <p class="strategy-card-desc">${fmt(s.description)}</p>
      <div class="strategy-card-foot">
        <span><i data-lucide="timer"></i>周期 ${fmt(holdText)}</span>
        <span><i data-lucide="sigma"></i>因子 ${(s.factor_dependencies || []).length}</span>
      </div>
    </div>
  `;
		})
		.join("");
	refreshIcons();
}

async function loadStrategyGroups(options = {}) {
	const { silent = false } = options;
	try {
		const [groupResult, sessionResult, candidateResult] =
			await Promise.allSettled([
				API.get("/strategy-groups"),
				API.get("/paper-trading/sessions"),
				API.get("/strategy-groups/candidate-summary"),
			]);
		if (groupResult.status === "rejected") throw groupResult.reason;
		state.strategyGroups = groupResult.value.items || [];
		if (candidateResult.status === "fulfilled") {
			state.strategyGroupCandidateSummary = candidateResult.value.items || [];
		}
		if (sessionResult.status === "fulfilled") {
			state.sessions = sessionResult.value.items || [];
			setResourceState("groupSessions", "ok");
		} else {
			// 保留上一次会话证据并显式标注未知，不伪装成「0 个会话」
			setResourceState("groupSessions", "error", sessionResult.reason);
		}
		setResourceState("strategyGroups", "ok");
		ensureStrategyGroupPollTimer();
		updateFilterTabCounts();
		renderGroupCards(state.strategyGroups);
	} catch (err) {
		console.error("Groups load error:", err);
		setResourceState("strategyGroups", "error", err);
		if (!silent) {
			document.getElementById("group-cards-grid").innerHTML =
				'<div class="empty-state">策略组加载失败，数量与列表均为未知</div>';
		}
	}
}

function renderGroupCards(groups) {
	const grid = document.getElementById("group-cards-grid");
	if (groups.length === 0) {
		grid.innerHTML = `<div class="empty-state empty-state--action">
			<i data-lucide="inbox"></i>
			<p>暂无策略组</p>
			<button class="primary-button" type="button" onclick="openWizard()"><i data-lucide="plus"></i>创建第一个策略组</button>
		</div>`;
		refreshIcons();
		return;
	}
	// 策略组卡片只展示配置与是否模拟中；金额/收益归属会话，见模拟交易页
	const sessionsEvidenceUnknown =
		(state.resourceStates.groupSessions?.status || "unknown") !== "ok";
	grid.innerHTML = groups
		.map((g) => {
			const hasActiveSession = state.sessions.some(
				(s) => s.group_id === g.id && s.status === "active",
			);
			const badgeHtml = sessionsEvidenceUnknown
				? '<span class="badge badge--disabled">会话状态未知</span>'
				: hasActiveSession
					? '<span class="badge badge--active">模拟中</span>'
					: "";
			const summary = getGroupCandidateSummary(g.id);
			const candidateChip = summary
				? `<span><i data-lucide="scan-search"></i>当日候选 ${fmt(summary.runtime_candidate_count)}${summary.stale_snapshot ? " · 陈旧" : ""}</span>`
				: `<span><i data-lucide="scan-search"></i>当日候选 未知</span>`;
			return `
    <div class="strategy-card" data-group-id="${g.id}" onclick="showGroupDetail(${g.id})">
      <div class="strategy-card-header">
        <h4>${fmt(g.name)}</h4>
        ${badgeHtml}
      </div>
      <p class="strategy-card-desc">${fmt(g.description)}</p>
      <div class="strategy-card-foot">
        <span><i data-lucide="layers"></i>成员 ${fmt(g.member_count || g.member_codes?.length || 0)}</span>
        ${candidateChip}
        <span><i data-lucide="calendar-days"></i>创建 ${fmtDate(g.created_at)}</span>
      </div>
      <div class="button-row" onclick="event.stopPropagation()">
        <button class="secondary-button" onclick="openSessionDialog(${g.id})"><i data-lucide="play"></i>模拟</button>
        <button class="secondary-button secondary-button--danger" onclick="deleteGroup(${g.id})"><i data-lucide="trash-2"></i>删除</button>
      </div>
    </div>
  `;
		})
		.join("");
	refreshIcons();
}

async function loadSessions() {
	setResourceState("paperRuntime", "loading");
	setResourceState("candidateSummary", "loading");
	renderPaperTradingCandidatePanel();
	try {
		await runLatestRequest("paper-trading-page", async (signal) => {
			const [runtimeResult, candidateResult, groupResult] =
				await Promise.allSettled([
					API.get("/paper-trading/runtime-overview", { signal }),
					API.get("/strategy-groups/candidate-summary", { signal }),
					API.get("/strategy-groups", { signal }),
				]);

			if (runtimeResult.status === "fulfilled") {
				state.runtimeOverview = runtimeResult.value;
				const sessionsComponent =
					runtimeResult.value.components?.sessions || {};
				const items = sessionsComponent.data?.items;
				if (Array.isArray(items)) {
					state.sessions = items;
					setResourceState(
						"paperRuntime",
						sessionsComponent.status || "unknown",
						sessionsComponent.error,
					);
					updateFilterTabCounts();
					renderSessionList(state.sessions);
				} else {
					setResourceState(
						"paperRuntime",
						"error",
						sessionsComponent.error || "会话状态不可用",
					);
					renderSessionList(null);
				}
				loadBridgeStatus(runtimeResult.value.components?.trading_account);
			} else if (!isAbortError(runtimeResult.reason)) {
				setResourceState("paperRuntime", "error", runtimeResult.reason);
				renderSessionList(null);
				loadBridgeStatus(null, runtimeResult.reason);
			}

			if (candidateResult.status === "fulfilled") {
				state.strategyGroupCandidateSummary = candidateResult.value.items || [];
				setResourceState("candidateSummary", "ok");
			} else if (!isAbortError(candidateResult.reason)) {
				setResourceState("candidateSummary", "error", candidateResult.reason);
			}

			if (groupResult.status === "fulfilled") {
				state.strategyGroups = groupResult.value.items || [];
				setResourceState("strategyGroups", "ok");
			} else if (!isAbortError(groupResult.reason)) {
				setResourceState("strategyGroups", "error", groupResult.reason);
			}
			renderPaperTradingCandidatePanel();
		});
	} catch (err) {
		if (isAbortError(err)) return;
		setResourceState("paperRuntime", "error", err);
		setResourceState("candidateSummary", "error", err);
		renderPaperTradingCandidatePanel();
		renderSessionList(null);
	}
}

function loadBridgeStatus(statusItem = null, requestError = null) {
	const panel = document.getElementById("pt-system-status");
	const badge = document.getElementById("bridge-badge");
	if (!panel || !badge) return;

	const setField = (id, value) => {
		const el = document.getElementById(id);
		if (el) el.textContent = value;
	};
	const setUnavailable = (msg, status = "unknown") => {
		panel.style.display = "";
		panel.classList.remove("is-online");
		panel.classList.add("is-offline");
		badge.classList.remove("online");
		badge.classList.add("offline");
		setField("bridge-text", msg);
		setField("bridge-conn", `${getStatusMeta(status).label} (${status})`);
		setField("bridge-latency", "—");
		setField("bridge-source", "未连接");
		setField("bridge-sync", "—");
		setField("bridge-total", "—");
		setField("bridge-cash", "—");
		setField("bridge-mktval", "—");
		setField("bridge-frozen", "—");
	};

	panel.style.display = "";
	if (!statusItem) {
		setUnavailable(
			`账户状态请求失败：${requestError?.message || requestError || "未知错误"}`,
			"unknown",
		);
		return;
	}
	if (statusItem.status !== "ok") {
		setUnavailable(
			`${getStatusMeta(statusItem.status).label}：${statusItem.reason_code || statusItem.error || "无可靠证据"}`,
			statusItem.status,
		);
		setField("bridge-sync", formatEvidenceTime(statusItem));
		return;
	}

	const data = statusItem.data || {};
	panel.classList.remove("is-offline");
	panel.classList.add("is-online");
	badge.classList.remove("offline");
	badge.classList.add("online");

	setField("bridge-text", "交易账户在线");
	setField("bridge-conn", `正常 (${statusItem.status})`);
	setField(
		"bridge-latency",
		statusItem.age_seconds == null
			? "—"
			: `${Math.round(statusItem.age_seconds)}s`,
	);
	setField("bridge-source", data.provider || "gmtrade_bridge.account_snapshot");
	setField("bridge-sync", formatEvidenceTime(statusItem));

	setField(
		"bridge-total",
		data.total_assets != null ? fmtCurrency(data.total_assets) : "—",
	);
	setField(
		"bridge-cash",
		data.available_cash != null ? fmtCurrency(data.available_cash) : "—",
	);
	setField(
		"bridge-mktval",
		data.market_value != null ? fmtCurrency(data.market_value) : "—",
	);
	setField(
		"bridge-frozen",
		data.frozen_cash != null ? fmtCurrency(data.frozen_cash) : "—",
	);
}

function _sessionSortValue(session, key) {
	if (key === "return") {
		if (session.equity_metrics?.return_comparable === false) return null;
		return session.baseline_equity != null && session.baseline_equity > 0
			? (session.current_equity - session.baseline_equity) /
					session.baseline_equity
			: null;
	}
	if (key === "floating_pnl") return session.floating_pnl ?? null;
	return null;
}

function sortSessionsForDisplay(sessions) {
	if (!state.sessionSortKey) return sessions;
	const key = state.sessionSortKey;
	return [...sessions].sort((a, b) => {
		const va = _sessionSortValue(a, key);
		const vb = _sessionSortValue(b, key);
		if (va == null && vb == null) return 0;
		if (va == null) return 1;
		if (vb == null) return -1;
		return state.sessionSortAsc ? va - vb : vb - va;
	});
}

function updateSessionSortIndicators() {
	document.querySelectorAll("th[data-session-sort]").forEach((th) => {
		const active = th.dataset.sessionSort === state.sessionSortKey;
		th.classList.toggle("is-sorted", active);
		th.classList.toggle("is-sorted-asc", active && state.sessionSortAsc);
	});
}

function renderSessionList(sessions) {
	const body = document.getElementById("session-list-body");
	if (!Array.isArray(sessions)) {
		body.innerHTML =
			'<tr><td colspan="7" class="empty-row">会话请求失败，当前数量与列表均为未知</td></tr>';
		return;
	}
	if (sessions.length === 0) {
		body.innerHTML =
			'<tr><td colspan="7" class="empty-row">暂无模拟交易会话 · <button class="secondary-button comparison-jump-btn" type="button" onclick="openSessionDialog()">新建会话</button></td></tr>';
		refreshIcons();
		return;
	}
	body.innerHTML = sortSessionsForDisplay(sessions)
		.map((s) => {
			const retComparable = s.equity_metrics?.return_comparable !== false;
			const ret =
				retComparable && s.baseline_equity != null && s.baseline_equity > 0
					? (s.current_equity - s.baseline_equity) / s.baseline_equity
					: null;
			const retTone = ret == null ? "" : ret >= 0 ? "positive" : "negative";
			const retDisplay =
				ret != null
					? fmtPct(ret)
					: !retComparable
						? "— (含外部现金流)"
						: fmtPct(null);
			const statusClass =
				s.status === "active"
					? "active"
					: s.status === "paused"
						? "paused"
						: "closed";
			const statusLabel =
				s.status === "active"
					? "进行中"
					: s.status === "paused"
						? "已暂停"
						: s.status === "closed"
							? "已关闭"
							: fmt(s.status);
			return `
      <tr class="is-clickable-row" onclick="showSessionDetail(${s.id})">
        <td><strong>${fmt(s.group_name || `Group #${s.group_id}`)}</strong></td>
        <td class="mono">${fmtCurrency(s.baseline_equity)}</td>
        <td class="mono">${fmtCurrency(s.current_equity)}</td>
        <td class="mono" data-tone="${(s.floating_pnl || 0) >= 0 ? "positive" : "negative"}">${fmtCurrency(s.floating_pnl)}</td>
        <td class="mono" data-tone="${retTone}">${retDisplay}</td>
        <td><span class="badge badge--${statusClass}">${statusLabel}</span></td>
        <td onclick="event.stopPropagation()">
          <button class="secondary-button comparison-jump-btn" onclick="showSessionDetail(${s.id})">详情<i data-lucide="arrow-up-right"></i></button>
        </td>
      </tr>
    `;
		})
		.join("");
	updateSessionSortIndicators();
	refreshIcons();
}

// 链路卡处置指引：按后台返回的 reason_code 给出的静态建议文案，不做状态推断
function getHealthGuidance(item) {
	const byReason = {
		no_positive_evidence: "检查对应进程是否已启动并产生首次心跳",
		scheduler_not_running: "确认调度器进程与启动日志",
		bridge_unreachable: "检查 gmtrade_bridge 服务与网络连通性",
		token_missing: "检查 bridge token 配置是否已注入",
	};
	if (item?.reason_code && byReason[item.reason_code]) {
		return byReason[item.reason_code];
	}
	if (item?.status === "blocked") return "优先检查该组件进程与运行日志";
	if (item?.status === "degraded") return "可继续观察；若持续降级再排查组件";
	return "检查对应组件进程与日志";
}

async function loadSettings() {
	const [dashboardRes, configRes] = await Promise.allSettled([
		runLatestRequest("settings-dashboard", (signal) =>
			API.get("/system/dashboard-status", { signal }),
		),
		API.get("/system/config"),
	]);

	const dashboard =
		dashboardRes.status === "fulfilled" ? dashboardRes.value : null;
	const config = configRes.status === "fulfilled" ? configRes.value : null;
	if (config) state.systemConfig = config;

	const components = dashboard?.components || {};
	const toneOf = (status) =>
		status === "ok"
			? "ok"
			: status === "degraded"
				? "warning"
				: status === "blocked"
					? "error"
					: "neutral";
	const renderComponentCard = (badgeId, descId, item, extraLine = null) => {
		const badge = document.getElementById(badgeId);
		const desc = document.getElementById(descId);
		const card = badge?.closest(".health-card");
		if (!item) {
			if (card) card.dataset.healthTone = "neutral";
			applyBadgeState(badge, "未知 (unknown)", "neutral");
			if (desc) {
				desc.textContent = dashboard
					? `后台未返回该组件证据，状态未知。建议：${getHealthGuidance(null)}`
					: `主链状态请求失败，无当前正向证据。建议：${getHealthGuidance(null)}`;
			}
			return;
		}
		const meta = getStatusMeta(item.status);
		const tone = toneOf(item.status);
		if (card) card.dataset.healthTone = tone;
		applyBadgeState(badge, `${meta.label} (${item.status})`, tone);
		if (desc) {
			const base = extraLine
				? `${extraLine}；${statusDetailText(item)}`
				: statusDetailText(item);
			desc.textContent =
				item.status === "ok"
					? base
					: `${base}。建议：${getHealthGuidance(item)}`;
		}
	};

	// --- Banner：以后台聚合裁决为准，不再由 /health 推断 ---
	const overviewIcon = document.getElementById("health-overview-icon");
	const overviewText = document.getElementById("health-overview-text");
	const overviewTime = document.getElementById("health-overview-time");
	if (dashboard) {
		const meta = getStatusMeta(dashboard.status);
		if (overviewIcon) {
			overviewIcon.className =
				dashboard.status === "ok"
					? "health-overview-icon is-ok"
					: dashboard.status === "blocked"
						? "health-overview-icon is-error"
						: "health-overview-icon is-warning";
		}
		const firstRisk = (dashboard.risks || [])[0];
		if (overviewText) {
			overviewText.textContent = firstRisk
				? `主链${meta.label}：${firstRisk.component} · ${firstRisk.reason_code || "unknown"}${firstRisk.error ? ` · ${firstRisk.error}` : ""}`
				: "交易、行情、调度与数据链路均有正向证据。";
		}
		if (overviewTime) {
			overviewTime.textContent = `观测时间: ${fmtDateTime(dashboard.observed_at)}（服务器）`;
		}
	} else {
		if (overviewIcon)
			overviewIcon.className = "health-overview-icon is-warning";
		if (overviewText) {
			overviewText.textContent = `主链状态请求失败，全部组件状态未知：${dashboardRes.reason?.message || "未知错误"}`;
		}
		if (overviewTime) overviewTime.textContent = "观测时间: 请求失败";
	}

	// --- 分层状态卡：各链路独立展示后台取证，禁止互相推断 ---
	const trading = components.trading_account;
	renderComponentCard(
		"hc-trading-badge",
		"hc-trading-desc",
		trading,
		trading?.status === "ok" && trading.data
			? `总资产 ${fmtCurrency(trading.data.total_assets)} · 可用 ${fmtCurrency(trading.data.available_cash)}`
			: null,
	);
	renderComponentCard(
		"hc-market-badge",
		"hc-market-desc",
		components.terminal_quote,
		components.terminal_quote?.data?.message || null,
	);
	const schedulerItem = components.scheduler;
	const schedulerTechnical = config
		? summarizeSchedulerState(config).technical
		: null;
	renderComponentCard(
		"hc-scheduling-badge",
		"hc-scheduling-desc",
		schedulerItem,
		schedulerTechnical,
	);
	const appItem = components.application;
	const dbItem = components.database;
	const systemItem =
		appItem || dbItem
			? {
					status:
						appItem?.status === "ok" && dbItem?.status === "ok"
							? "ok"
							: [dbItem, appItem].some((i) => i?.status === "blocked")
								? "blocked"
								: [dbItem, appItem].some((i) => i?.status === "degraded")
									? "degraded"
									: "unknown",
					observed_at: (dbItem || appItem)?.observed_at,
					source_at: (dbItem || appItem)?.source_at,
					age_seconds: (dbItem || appItem)?.age_seconds,
					reason_code:
						dbItem?.status !== "ok"
							? dbItem?.reason_code
							: appItem?.reason_code,
					error: dbItem?.error || appItem?.error,
				}
			: null;
	renderComponentCard(
		"hc-system-badge",
		"hc-system-desc",
		systemItem,
		config
			? `应用 v${fmt(config.app_version)} · ${fmt(config.app_name)}`
			: null,
	);
	renderComponentCard(
		"hc-stockdb-local-badge",
		"hc-stockdb-local-desc",
		components.local_stockdb,
	);
	renderComponentCard(
		"hc-tick-badge",
		"hc-tick-desc",
		components.tick_coordinator,
	);

	// --- 配置摘要（仅 /system/config 为来源；失败时显示未知而非旧值） ---
	_setText("hc-cfg-version", config ? fmt(config.app_version) : "未知");
	_setText("hc-cfg-appname", config ? fmt(config.app_name) : "未知");
	_setText(
		"hc-cfg-market",
		config
			? config.akshare_cache_to_local
				? "历史数据 AkShare 本地缓存加速"
				: "历史数据在线直连"
			: "未知",
	);
	_setText(
		"hc-cfg-ai",
		config ? (config.llm_enabled ? "已启用" : "未启用") : "未知",
	);
	_setText(
		"hc-cfg-window",
		config
			? `${config.paper_trading_intraday_entry_window || "-"} / ${config.paper_trading_intraday_exit_window || "-"}`
			: "未知",
	);

	// --- 技术详情折叠区 ---
	_setText(
		"hc-tech-bridge-url",
		config?.gmtrade_bridge_has_token
			? fmt(config.gmtrade_bridge_base_url)
			: "未配置",
	);
	const providerChain = components.terminal_quote?.data?.provider_chain;
	_setText(
		"hc-tech-market-provider",
		Array.isArray(providerChain) && providerChain.length
			? providerChain.join(" → ")
			: "bridge snapshot → PyTDX → 新浪 → 腾讯",
	);
	_setText(
		"hc-tech-scheduler",
		schedulerItem
			? `${schedulerItem.reason_code || schedulerItem.status}${schedulerTechnical ? ` · ${schedulerTechnical}` : ""}`
			: "未知",
	);
	_setText(
		"hc-tech-pytdx",
		config
			? config.pytdx_enabled
				? config.pytdx_hosts_configured
					? "已启用，已配置主站"
					: "已启用，未配置主站"
				: "未启用"
			: "未知",
	);
	_setText(
		"hc-tech-terminal",
		components.terminal_quote?.data?.message ||
			components.terminal_quote?.reason_code ||
			"-",
	);
	const rawError =
		dashboard?.error ||
		(dashboard?.risks || []).map((r) => r.error).find(Boolean) ||
		(dashboardRes.status === "rejected"
			? String(dashboardRes.reason?.message || dashboardRes.reason)
			: "-");
	_setText("hc-tech-error", rawError || "-");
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
		// loadSessions 内部已刷新 Bridge 账户面板，无需单独调用
		await Promise.all([loadSettings(), loadSessions()]);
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
	let chart = echarts.getInstanceByDom(container);
	if (!chart) {
		// 清除可能的失败占位内容后再初始化
		container.innerHTML = "";
		chart = echarts.init(container);
	}
	const points = buildEquityChartPoints(session, snapshots);
	const dates = points.map((point) => point.trade_date);
	const values = points.map((point) => point.portfolio_value || 0);
	const axisBounds = getEquityAxisBounds(values);
	chart.setOption(
		{
			tooltip: {
				trigger: "axis",
				...QH_CHART_TOOLTIP,
				formatter(params) {
					const first = Array.isArray(params) ? params[0] : params;
					if (!first) return "-";
					const point = first.data || {};
					const suffix = point.isLive ? "（当前总资产）" : "";
					return `${first.axisValue}${suffix}<br/>${first.marker}总资产：${fmtCurrency(point.value ?? first.value)}`;
				},
			},
			grid: { left: 74, right: 20, top: 20, bottom: 30 },
			xAxis: qhChartAxis({ type: "category", data: dates }),
			yAxis: qhChartValueAxis({
				type: "value",
				scale: true,
				min: axisBounds.min,
				max: axisBounds.max,
				axisLabel: {
					color: QH_CHART_TEXT,
					fontSize: 11,
					formatter(value) {
						return Number(value).toLocaleString("zh-CN");
					},
				},
			}),
			series: [
				{
					type: "line",
					data: points.map((point) => ({
						value: point.portfolio_value,
						isLive: point.isLive,
					})),
					smooth: true,
					lineStyle: { color: "#A67C1A", width: 2 },
					itemStyle: { color: "#A67C1A" },
					areaStyle: {
						color: {
							type: "linear",
							x: 0,
							y: 0,
							x2: 0,
							y2: 1,
							colorStops: [
								{ offset: 0, color: "rgba(166,124,26,0.16)" },
								{ offset: 1, color: "rgba(166,124,26,0)" },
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

// 买卖方向徽标（A 股惯例：买入红、卖出绿）
function renderDirectionBadge(direction) {
	if (direction === "buy") {
		return '<span class="dir-badge dir-badge--buy">买入</span>';
	}
	if (direction === "sell") {
		return '<span class="dir-badge dir-badge--sell">卖出</span>';
	}
	return escapeHtml(fmt(direction));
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
	const icon = disabled ? "" : '<i data-lucide="file-search"></i>';
	return `<button type="button" class="decision-detail-btn${disabled ? " is-disabled" : ""}" data-decision-trade-id="${escapeHtml(String(trade.id))}" ${disabled ? 'disabled aria-disabled="true"' : `title="${escapeHtml(title)}"`}>
		${icon}${escapeHtml(label)}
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
	"#2F6FED",
	"#0C9B72",
	"#A67C1A",
	"#8B5CF6",
	"#E5484D",
	"#0E9BB8",
	"#D4537E",
	"#7C9A3D",
	"#D97706",
	"#8B8E9B",
	"#B4AE9F", // unattributed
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
					? "#B4AE9F"
					: ATTRIBUTION_CHART_PALETTE[idx % ATTRIBUTION_CHART_PALETTE.length],
		},
	}));

	chart.setOption(
		{
			tooltip: {
				trigger: "axis",
				axisPointer: { type: "shadow" },
				...QH_CHART_TOOLTIP,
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
			legend: { type: "scroll", top: 0, ...QH_CHART_LEGEND },
			grid: { left: 60, right: 30, top: 40, bottom: 30 },
			xAxis: qhChartAxis({ type: "category", data: dates }),
			yAxis: qhChartValueAxis({
				type: "value",
				axisLabel: {
					color: QH_CHART_TEXT,
					fontSize: 11,
					formatter(value) {
						return Number(value).toLocaleString("zh-CN");
					},
				},
			}),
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
				return `
				<tr>
					<td>${fmtDateTime(trade.filled_at || trade.created_at)}</td>
					<td>${renderDirectionBadge(trade.direction)}</td>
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

	const requestFailed = trades === null;
	const rows = requestFailed
		? []
		: [...(trades || [])].sort(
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
	        <td>${renderDirectionBadge(trade.direction)}</td>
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
	        <td>${renderDirectionBadge(trade.direction)}</td>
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
	        <td>${renderDirectionBadge(trade.direction)}</td>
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
	        <td>${renderDirectionBadge(trade.direction)}</td>
	        <td>${getOrderStatusDisplay(trade.order_status)}</td>
	        <td>${escapeHtml(getTradeRejectReason(trade) || getTradeRejectDetail(trade) || "-")}</td>
	        <td>${fmtNumber(trade.submitted_price ?? trade.filled_price, 2)}</td>
	        <td>${fmt(trade.quantity)}</td>
	        <td>${renderDecisionDetailButton(trade)}</td>
	      </tr>`;
	}

	head.innerHTML = `<tr>${columns.map((label) => `<th>${label}</th>`).join("")}</tr>`;
	body.innerHTML = requestFailed
		? `<tr><td colspan="${columns.length}" class="empty-row">订单请求失败，当前记录均为未知</td></tr>`
		: activeRows.length
			? activeRows.map((trade) => renderRow(trade)).join("")
			: `<tr><td colspan="${columns.length}" class="empty-row">${emptyText}</td></tr>`;
	refreshIcons();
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

function updateSessionRefreshInfo(session, failures = {}) {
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
			'<span class="pt-refresh-dot"></span><span id="pt-refresh-text"></span>';
		header.appendChild(info);
	}
	const text = document.getElementById("pt-refresh-text");
	if (!text) return;
	const observed = `观测 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
	const tickAt = session?.last_intraday_tick_at;
	const source = tickAt
		? `tick 来源 ${fmtDateTime(tickAt)}`
		: "无 tick 正向证据，KPI 为最近已知值";
	const failedParts = [
		failures.positionsFailed ? "持仓" : null,
		failures.tradesFailed ? "订单" : null,
		failures.snapshotsFailed ? "快照" : null,
	].filter(Boolean);
	text.textContent = failedParts.length
		? `${observed} · ${source} · ${failedParts.join("/")}请求失败（对应区块显示未知，非空数据）`
		: `${observed} · ${source}`;
}

function markSessionRefreshFailure(err) {
	const text = document.getElementById("pt-refresh-text");
	if (text) {
		text.textContent = `本轮刷新失败：${err?.message || err}；下个周期自动重试，页面数值保持上一次证据。`;
	}
}

function renderSessionDetailTables(positions, trades, failures = {}) {
	// 轮询重绘前记住表格容器滚动位置，渲染后恢复，避免 5s 刷新打断阅读
	const scrollMem = [
		document.querySelector(
			"#session-detail-panel .session-table-wrap--positions",
		),
		document.getElementById("pt-trades-pane"),
	]
		.filter(Boolean)
		.map((el) => ({ el, top: el.scrollTop, left: el.scrollLeft }));
	const posBody = document.getElementById("pt-positions-body");
	if (failures.positionsFailed || positions === null) {
		posBody.innerHTML =
			'<tr><td colspan="9" class="empty-row">持仓请求失败，当前持仓数量与明细均为未知</td></tr>';
	} else {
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
	}

	renderSessionTradeRecords(failures.tradesFailed ? null : trades);
	scrollMem.forEach((m) => {
		m.el.scrollTop = m.top;
		m.el.scrollLeft = m.left;
	});
}

function renderEquityChartFailure(containerId, message) {
	const container = document.getElementById(containerId);
	if (!container) return;
	if (window.echarts) {
		const existing = echarts.getInstanceByDom(container);
		if (existing) existing.clear();
	}
	container.innerHTML = `<div class="empty-state">${fmt(message)}</div>`;
}

async function refreshSessionDetail(sessionId) {
	const [sessionRes, positionsRes, tradesRes, snapshotsRes] =
		await Promise.allSettled([
			API.get(`/paper-trading/sessions/${sessionId}`),
			API.get(`/paper-trading/sessions/${sessionId}/positions`),
			API.get(`/paper-trading/sessions/${sessionId}/trades`),
			API.get(`/paper-trading/sessions/${sessionId}/snapshots`),
		]);
	if (sessionRes.status === "rejected") throw sessionRes.reason;
	const session = sessionRes.value;
	const failures = {
		positionsFailed: positionsRes.status === "rejected",
		tradesFailed: tradesRes.status === "rejected",
		snapshotsFailed: snapshotsRes.status === "rejected",
	};
	const positions = failures.positionsFailed
		? null
		: positionsRes.value.items || [];
	const trades = failures.tradesFailed ? null : tradesRes.value.items || [];
	const snapshots = failures.snapshotsFailed
		? null
		: snapshotsRes.value.items || [];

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

	// KPI 一律标注会话 tick 来源时间，避免被误认为 Bridge 实时资产
	const tickSource = session.last_intraday_tick_at
		? `会话 tick ${fmtDateTime(session.last_intraday_tick_at)}`
		: "无 tick 正向证据";
	_setText("pt-equity-source", tickSource);
	_setText("pt-pnl-source", tickSource);
	_setText("pt-market-value-source", tickSource);
	_setText("pt-cash-source", tickSource);

	renderSessionRuntimeSummary(session);
	state.activeSessionDetail = session;
	state.activeSessionPositions = positions || [];
	state.activeSessionTrades = trades || [];
	state.activeSessionTradesById = Object.fromEntries(
		(state.activeSessionTrades || []).map((trade) => [trade.id, trade]),
	);
	updateSessionRecordTabButtons();

	renderSessionDetailTables(positions, trades, failures);
	if (failures.snapshotsFailed) {
		renderEquityChartFailure(
			"pt-equity-chart",
			`快照请求失败，权益曲线未知：${snapshotsRes.reason?.message || "未知错误"}`,
		);
	} else {
		renderEquityChart("pt-equity-chart", snapshots, session);
	}
	updateSessionRefreshInfo(session, failures);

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
				if (document.hidden) return;
				try {
					const latest = await refreshSessionDetail(sessionId);
					if (latest.status !== "active") {
						clearSessionPollTimer();
					}
					await loadSessions();
					await loadOverview();
				} catch (err) {
					// 瞬时失败不停止轮询：标注失败并保留上一次证据
					markSessionRefreshFailure(err);
				}
			}, 5000);
		}
	} catch (err) {
		clearSessionPollTimer();
		console.error("Session detail error:", err);
		markSessionRefreshFailure(err);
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
	document.getElementById("snapshot-conclusion-icon").innerHTML = "";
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
		document.getElementById("snapshot-conclusion-icon").innerHTML =
			'<i data-lucide="triangle-alert"></i>';
		document.getElementById("snapshot-conclusion-text").textContent =
			"未找到决策快照";
		document.getElementById("snapshot-conclusion-meta").textContent =
			err.message || "该交易无关联的决策记录";
		refreshIcons();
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
	conclusionIcon.innerHTML = `<i data-lucide="${isBlock ? "octagon-x" : "circle-check-big"}"></i>`;
	refreshIcons();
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
			showToast("请输入策略组名称", "error");
			document.getElementById("wiz-name")?.focus();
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
			showToast(memberParams.__error, "error");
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
		showToast(
			`以下策略当前未启用，不能加入策略组: ${invalidSelections.join(", ")}`,
			"error",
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
		const created = await API.post("/strategy-groups", {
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
		await loadStrategyGroups();
		loadOverview();
		showToast("策略组创建成功", "success");
		// 闭环引导：创建成功后直接打开模拟会话对话框并选中新组
		let newId = created?.id ?? created?.item?.id ?? null;
		if (newId == null) {
			const matched = state.strategyGroups.filter((g) => g.name === d.name);
			if (matched.length) {
				newId = Math.max(...matched.map((g) => Number(g.id) || 0));
			}
		}
		setTimeout(() => openSessionDialog(newId ?? undefined), 300);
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
		showToast("请选择策略组", "error");
		return;
	}

	try {
		await API.post("/paper-trading/sessions", {
			group_id: groupId,
			max_loss_budget: maxLossBudget,
		});
		closeSessionDialog();
		showToast("模拟交易会话已创建", "success");
		loadSessions();
		loadOverview();
	} catch (err) {
		showToast("会话创建失败: " + err.message, "error");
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
		formula: "涨幅×5+龙虎榜×3",
		source: "sector_data",
	},
	sector_breadth: {
		label: "板块扩散度",
		desc: "板块内上涨股票占比",
		formula: "rising_count/total",
		source: "sector_data",
	},
	money_flow_main: {
		label: "主力资金净流入",
		desc: "个股主力资金净流入（万元）",
		formula: "主力净流入",
		source: "money_flow",
	},
};
const DATA_DEP_META = {
	daily_bars: { label: "日线行情", desc: "OHLCV + 换手率" },
	minute_bars: { label: "分钟线", desc: "5分钟K线" },
	northbound: { label: "北向资金", desc: "标的级持股变动" },
	dragon_tiger: { label: "龙虎榜", desc: "机构/营业部净买入" },
	events: { label: "事件公告", desc: "公告抓取 + LLM评分" },
	tick_data: {
		label: "逐笔数据",
		desc: "Level-2 逐笔成交",
	},
	money_flow: { label: "资金流向", desc: "个股主力资金流" },
	sector_data: { label: "板块数据", desc: "板块成分与强度" },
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
	// 主力资金趋势跟随
	main_net_inflow_min: {
		label: "主力净流入噪声地板（万）",
		desc: "过滤过小净流入噪声单",
	},
	cross_section_pct_min: {
		label: "横截面分位下限",
		desc: "当日候选池主力净流入分位门槛",
	},
	ma20_floor_ratio: {
		label: "MA20 支撑比",
		desc: "最新价相对 MA20 的最低比值",
	},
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
		const maxPosPctLabel =
			detail.max_position_pct == null
				? "无上限"
				: fmtPct(detail.max_position_pct, 0);
		const owBudget = actionPolicy.open_window_buy_budget;
		const owBudgetBox =
			owBudget && owBudget.enabled
				? `<div class="metric-box"><span>早段分笔预算</span><strong>${fmt(owBudget.end_time, "10:00")} 前 1/${owBudget.divisor || detail.max_positions}</strong></div>`
				: "";
		document.getElementById("group-detail-params").innerHTML = `
			<div class="metric-box"><span>信号阈值</span><strong>${fmtNumber(detail.signal_threshold, 2)}</strong></div>
			<div class="metric-box"><span>加权模式</span><strong>${fmt(detail.weight_mode, "triggered_relative")}</strong></div>
			<div class="metric-box"><span>加仓 / 减仓 / 退出</span><strong>${actionThresholdLabel}</strong></div>
			<div class="metric-box"><span>最大持仓数</span><strong>${detail.max_positions}</strong></div>
			<div class="metric-box"><span>单股最大仓位</span><strong>${maxPosPctLabel}</strong></div>
			${owBudgetBox}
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
	if (
		!(await askConfirm({
			title: "删除策略组",
			message: "确定删除此策略组？此操作不可撤销。",
			confirmText: "确认删除",
			danger: true,
		}))
	)
		return;
	try {
		await API.delete(`/strategy-groups/${groupId}`);
		showToast("策略组已删除", "success");
		loadStrategyGroups();
		loadOverview();
	} catch (err) {
		showToast("删除失败: " + err.message, "error");
	}
}

// ═══════════════════════════════════════════════════════════
// Session Controls
// ═══════════════════════════════════════════════════════════
async function pauseSession(sessionId) {
	try {
		await API.post(`/paper-trading/sessions/${sessionId}/pause`);
		showToast("会话已暂停", "info");
		showSessionDetail(sessionId);
		loadSessions();
	} catch (err) {
		showToast("暂停失败: " + err.message, "error");
	}
}
async function resumeSession(sessionId) {
	try {
		await API.post(`/paper-trading/sessions/${sessionId}/resume`);
		showToast("会话已恢复运行", "success");
		showSessionDetail(sessionId);
		loadSessions();
	} catch (err) {
		showToast("恢复失败: " + err.message, "error");
	}
}
async function closeSession(sessionId) {
	if (
		!(await askConfirm({
			title: "关闭模拟会话",
			message: "确定关闭此模拟交易会话？关闭后将停止盘中与日终自动信号调度。",
			confirmText: "确认关闭",
			danger: true,
		}))
	)
		return;
	try {
		await API.post(`/paper-trading/sessions/${sessionId}/close`);
		clearSessionPollTimer();
		closeSlideout("session-detail-panel", "pt-slideout-backdrop");
		showToast("模拟交易会话已关闭", "info");
		loadSessions();
	} catch (err) {
		showToast("关闭失败: " + err.message, "error");
	}
}

// ═══════════════════════════════════════════════════════════
// Health Check（顶栏：应用在线 ≠ 主链正常，统一消费 dashboard-status）
// ═══════════════════════════════════════════════════════════
function _applyTopbarDot(status) {
	const dot = document.getElementById("health-dot");
	if (!dot) return;
	dot.classList.remove("ok", "error", "inactive");
	if (status === "ok") dot.classList.add("ok");
	else if (status === "blocked" || status === "error")
		dot.classList.add("error");
	else if (status === "unknown") dot.classList.add("inactive");
	// degraded 保持默认 warning 色
}

async function checkHealth() {
	const text = document.getElementById("health-text");
	const observedEl = document.getElementById("health-observed");
	try {
		const payload = await runLatestRequest("topbar-health", (signal) =>
			API.get("/system/dashboard-status", { signal }),
		);
		state.dashboardStatus = payload;
		_applyTopbarDot(payload.status);
		const chainLabel =
			payload.status === "ok"
				? "主链正常"
				: payload.status === "degraded"
					? "主链降级"
					: payload.status === "blocked"
						? "主链阻断"
						: "主链未知";
		if (text) {
			text.textContent = `应用在线 · ${chainLabel}`;
			const risks = payload.risks || [];
			text.title = risks.length
				? risks
						.map(
							(r) =>
								`${r.component}: ${r.reason_code || "unknown"}${r.error ? ` · ${r.error}` : ""}`,
						)
						.join("\n")
				: `全部组件有正向证据 · 观测 ${fmtDateTime(payload.observed_at)}`;
		}
		if (observedEl) {
			observedEl.textContent = `观测 ${fmtDateTime(payload.observed_at)}`;
		}
	} catch (err) {
		if (isAbortError(err)) return;
		_applyTopbarDot("unknown");
		if (text) {
			text.textContent = "主链状态未知（请求失败）";
			text.title = `dashboard-status 请求失败：${err.message || err}`;
		}
		if (observedEl) observedEl.textContent = "观测时间 请求失败";
	}
}

// ═══════════════════════════════════════════════════════════
// Filter & Search Helpers + Interactive UI Enhancements
// ═══════════════════════════════════════════════════════════
function setTabButtonCount(btn, baseLabel, count) {
	if (!btn) return;
	if (!btn.dataset.baseLabel) {
		btn.dataset.baseLabel = baseLabel || btn.textContent.trim();
	}
	const label = btn.dataset.baseLabel;
	if (count == null || Number.isNaN(Number(count))) {
		btn.textContent = label;
		return;
	}
	btn.innerHTML = `${escapeHtml(label)}<span class="strategy-tab-count">${Number(count)}</span>`;
}

function updateFilterTabCounts() {
	if (Array.isArray(state.strategies) && state.strategies.length > 0) {
		const counts = {
			all: state.strategies.length,
			hunt: state.strategies.filter((s) => s.category === "hunt").length,
			avoid: state.strategies.filter((s) => s.category === "avoid").length,
			enabled: state.strategies.filter((s) => s.status === "enabled").length,
			experimental: state.strategies.filter((s) => s.status === "experimental")
				.length,
		};
		document.querySelectorAll("[data-filter]").forEach((btn) => {
			const key = btn.dataset.filter;
			if (key in counts) setTabButtonCount(btn, null, counts[key]);
		});
	}
	if (Array.isArray(state.strategyGroups)) {
		const tradingCount = state.strategyGroups.filter((g) =>
			(state.sessions || []).some(
				(s) => s.group_id === g.id && s.status === "active",
			),
		).length;
		document.querySelectorAll("[data-group-filter]").forEach((btn) => {
			const key = btn.dataset.groupFilter;
			if (key === "all")
				setTabButtonCount(btn, null, state.strategyGroups.length);
			else if (key === "trading") setTabButtonCount(btn, null, tradingCount);
		});
	}
	if (Array.isArray(state.sessions)) {
		const sCounts = {
			all: state.sessions.length,
			active: state.sessions.filter((s) => s.status === "active").length,
			paused: state.sessions.filter((s) => s.status === "paused").length,
			closed: state.sessions.filter((s) => s.status === "closed").length,
		};
		document.querySelectorAll("[data-session-filter]").forEach((btn) => {
			const key = btn.dataset.sessionFilter;
			if (key in sCounts) setTabButtonCount(btn, null, sCounts[key]);
		});
	}
}

function applyStrategyFilterAndSearch() {
	const activeBtn = document.querySelector("[data-filter].is-active");
	const filter = activeBtn?.dataset.filter || "all";
	const q = (document.getElementById("strategy-search-input")?.value || "")
		.trim()
		.toLowerCase();
	let filtered = state.strategies || [];
	if (filter === "hunt")
		filtered = filtered.filter((s) => s.category === "hunt");
	else if (filter === "avoid")
		filtered = filtered.filter((s) => s.category === "avoid");
	else if (filter === "enabled")
		filtered = filtered.filter((s) => s.status === "enabled");
	else if (filter === "experimental")
		filtered = filtered.filter((s) => s.status === "experimental");

	if (q) {
		filtered = filtered.filter((s) => {
			const hay = [
				s.name,
				s.code,
				s.description,
				...(s.factor_dependencies || []),
			]
				.filter(Boolean)
				.join(" ")
				.toLowerCase();
			return hay.includes(q);
		});
	}
	renderStrategyCards(filtered);
}

function syncMarketSessionPill() {
	const live = isMarketSessionNow();
	const pill = document.getElementById("sidebar-market-pill");
	if (pill) {
		pill.textContent = live ? "盘中交易窗" : "待机观测";
		pill.classList.toggle("is-live", live);
	}
	const hudPhase = document.getElementById("hero-hud-phase");
	if (hudPhase) {
		hudPhase.textContent = live ? "INTRADAY · 5S" : "STANDBY · 30S";
	}
}

function openMobileSidebar() {
	document.getElementById("app-sidebar")?.classList.add("is-mobile-open");
	document.getElementById("mobile-sidebar-backdrop")?.classList.add("is-open");
}

function closeMobileSidebar() {
	document.getElementById("app-sidebar")?.classList.remove("is-mobile-open");
	document
		.getElementById("mobile-sidebar-backdrop")
		?.classList.remove("is-open");
}

// 工业级非阻塞确认对话框（替代 window.confirm）
let _confirmResolver = null;
function askConfirm({
	title = "操作确认",
	message = "是否确认继续？",
	confirmText = "确认执行",
	danger = false,
} = {}) {
	const dialog = document.getElementById("confirm-dialog");
	const backdrop = document.getElementById("confirm-dialog-backdrop");
	const titleEl = document.getElementById("confirm-dialog-title");
	const msgEl = document.getElementById("confirm-dialog-message");
	const okBtn = document.getElementById("confirm-dialog-ok");
	if (!dialog || !backdrop || !okBtn) {
		return Promise.resolve(window.confirm(message));
	}
	if (titleEl) {
		titleEl.innerHTML = `<i data-lucide="${danger ? "triangle-alert" : "shield-alert"}"></i>${escapeHtml(title)}`;
	}
	if (msgEl) msgEl.textContent = message;
	okBtn.textContent = confirmText;
	okBtn.classList.toggle("primary-button--danger", Boolean(danger));
	dialog.style.display = "";
	backdrop.style.display = "";
	refreshIcons();
	requestAnimationFrame(() => okBtn.focus());
	return new Promise((resolve) => {
		_confirmResolver = resolve;
	});
}

function resolveConfirmDialog(result) {
	const dialog = document.getElementById("confirm-dialog");
	const backdrop = document.getElementById("confirm-dialog-backdrop");
	if (dialog) dialog.style.display = "none";
	if (backdrop) backdrop.style.display = "none";
	if (_confirmResolver) {
		const fn = _confirmResolver;
		_confirmResolver = null;
		fn(Boolean(result));
	}
}

// 全局指令面板 (Command Palette · ⌘K / /)
let _cmdItems = [];
let _cmdActiveIdx = 0;

function isCommandPaletteOpen() {
	const el = document.getElementById("command-palette");
	return Boolean(el && el.style.display !== "none");
}

function buildCommandPaletteItems(query = "") {
	const q = query.trim().toLowerCase();
	const items = [];
	const pages = [
		{
			id: "overview",
			label: "01 · 总览",
			sub: "Page · 快捷键 1",
			icon: "gauge",
		},
		{
			id: "strategies",
			label: "02 · 策略库",
			sub: "Page · 快捷键 2",
			icon: "crosshair",
		},
		{
			id: "strategy-groups",
			label: "03 · 策略组管理",
			sub: "Page · 快捷键 3",
			icon: "layers",
		},
		{
			id: "paper-trading",
			label: "04 · 模拟实盘监控",
			sub: "Page · 快捷键 4",
			icon: "arrow-right-left",
		},
		{
			id: "comparison",
			label: "05 · 多策略组对比",
			sub: "Page · 快捷键 5",
			icon: "git-compare",
		},
		{
			id: "profit-sweep",
			label: "06 · 浮盈落袋",
			sub: "Page · 快捷键 6",
			icon: "banknote",
		},
		{
			id: "settings",
			label: "07 · 系统接入与健康总览",
			sub: "Page · 快捷键 7",
			icon: "server",
		},
	];
	pages.forEach((p) => {
		if (!q || `${p.label} ${p.id}`.toLowerCase().includes(q)) {
			items.push({
				group: "导航页面",
				label: p.label,
				sub: p.sub,
				icon: p.icon,
				run: () => navigateTo(p.id),
			});
		}
	});
	(state.strategyGroups || []).forEach((g) => {
		const text = `${g.name || ""} #${g.id} ${g.description || ""}`;
		if (!q || text.toLowerCase().includes(q)) {
			items.push({
				group: "策略组",
				label: g.name || `Group #${g.id}`,
				sub: `策略组 #${g.id}`,
				icon: "layers",
				run: () =>
					navigateTo("strategy-groups").then(() => showGroupDetail(g.id)),
			});
		}
	});
	(state.sessions || []).forEach((s) => {
		const text = `${s.group_name || ""} session #${s.id} ${s.status || ""}`;
		if (!q || text.toLowerCase().includes(q)) {
			items.push({
				group: "模拟交易会话",
				label: `${s.group_name || `Group #${s.group_id}`} · 会话 #${s.id}`,
				sub: `${s.status || "-"} · ${fmtCurrency(s.current_equity)}`,
				icon: "arrow-right-left",
				run: () =>
					navigateTo("paper-trading").then(() => showSessionDetail(s.id)),
			});
		}
	});
	(state.strategies || []).forEach((s) => {
		const text = `${s.name || ""} ${s.code || ""} ${s.category || ""}`;
		if (!q || text.toLowerCase().includes(q)) {
			items.push({
				group: "内置量化策略",
				label: s.name || s.code,
				sub: `${s.category === "hunt" ? "Hunt" : "Avoid"} · ${s.code}`,
				icon: s.category === "hunt" ? "crosshair" : "shield-alert",
				run: () =>
					navigateTo("strategies").then(() => showStrategyDetail(s.code)),
			});
		}
	});
	return items.slice(0, 24);
}

function renderCommandPaletteList() {
	const listEl = document.getElementById("command-palette-list");
	const inputEl = document.getElementById("command-palette-input");
	if (!listEl) return;
	_cmdItems = buildCommandPaletteItems(inputEl?.value || "");
	if (_cmdActiveIdx >= _cmdItems.length) _cmdActiveIdx = 0;
	if (_cmdItems.length === 0) {
		listEl.innerHTML = '<div class="empty-state">无匹配页面、策略或会话</div>';
		return;
	}
	let currentGroup = "";
	const html = [];
	_cmdItems.forEach((it, idx) => {
		if (it.group !== currentGroup) {
			currentGroup = it.group;
			html.push(
				`<div class="command-palette-group-label">${escapeHtml(currentGroup)}</div>`,
			);
		}
		html.push(`
			<button type="button" class="command-palette-item${idx === _cmdActiveIdx ? " is-selected" : ""}" data-cmd-idx="${idx}">
				<span class="command-palette-item-main">
					<i data-lucide="${escapeHtml(it.icon)}"></i>
					<span>${escapeHtml(it.label)}</span>
				</span>
				<span class="command-palette-item-sub">${escapeHtml(it.sub)}</span>
			</button>
		`);
	});
	listEl.innerHTML = html.join("");
	refreshIcons();
}

async function openCommandPalette() {
	const el = document.getElementById("command-palette");
	const backdrop = document.getElementById("command-palette-backdrop");
	const input = document.getElementById("command-palette-input");
	if (!el || !backdrop) return;
	if (!state.strategies.length) {
		ensureStrategiesLoaded().then(() => {
			if (isCommandPaletteOpen()) renderCommandPaletteList();
		});
	}
	_cmdActiveIdx = 0;
	if (input) input.value = "";
	renderCommandPaletteList();
	el.style.display = "";
	backdrop.style.display = "";
	requestAnimationFrame(() => input?.focus());
}

function closeCommandPalette() {
	const el = document.getElementById("command-palette");
	const backdrop = document.getElementById("command-palette-backdrop");
	if (el) el.style.display = "none";
	if (backdrop) backdrop.style.display = "none";
}

function setupFilters() {
	// Strategy filters + live search
	document.querySelectorAll("[data-filter]").forEach((btn) => {
		btn.addEventListener("click", () => {
			document.querySelectorAll("[data-filter]").forEach((b) => {
				b.classList.remove("is-active");
			});
			btn.classList.add("is-active");
			const filter = btn.dataset.filter;
			persistFilter("data-filter", filter);
			applyStrategyFilterAndSearch();
		});
	});
	document
		.getElementById("strategy-search-input")
		?.addEventListener("input", () => {
			applyStrategyFilterAndSearch();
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
// Hero 生成式画布（总览页）：行情波谱 × 雷达扫描 × 漂浮粒子
// 纯装饰性渲染，不映射任何真实行情数据
// ═══════════════════════════════════════════════════════════
function initHeroCanvas() {
	const canvas = document.getElementById("hero-canvas");
	const hero = document.getElementById("ov-hero");
	if (!canvas || !hero) return;
	const ctx = canvas.getContext("2d");
	const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
	let w = 0;
	let h = 0;
	let t = Math.random() * 100;
	const pointer = { x: 0.5, y: 0.5, tx: 0.5, ty: 0.5 };
	const heroInner = hero.querySelector(".hero-inner");

	const particles = Array.from({ length: 42 }, () => ({
		x: Math.random(),
		y: Math.random(),
		r: 0.6 + Math.random() * 1.4,
		v: 0.008 + Math.random() * 0.02,
		p: Math.random() * Math.PI * 2,
	}));
	const blips = Array.from({ length: 5 }, () => ({
		a: Math.random() * Math.PI * 2,
		r: 0.28 + Math.random() * 0.62,
		p: Math.random() * Math.PI * 2,
	}));

	function resize() {
		const rect = hero.getBoundingClientRect();
		if (rect.width === 0 || rect.height === 0) {
			w = 0;
			return;
		}
		const dpr = Math.min(window.devicePixelRatio || 1, 2);
		w = rect.width;
		h = rect.height;
		canvas.width = Math.round(w * dpr);
		canvas.height = Math.round(h * dpr);
		ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
		if (reduced) draw(12);
	}

	function drawWave(
		time,
		baseY,
		ampA,
		ampB,
		freqA,
		freqB,
		speed,
		color,
		alpha,
	) {
		ctx.beginPath();
		for (let x = -4; x <= w + 4; x += 5) {
			const y =
				baseY +
				Math.sin(x * freqA + time * speed) * ampA +
				Math.sin(x * freqB - time * speed * 0.62) * ampB;
			if (x === -4) ctx.moveTo(x, y);
			else ctx.lineTo(x, y);
		}
		ctx.strokeStyle = color;
		ctx.globalAlpha = alpha;
		ctx.lineWidth = 1.4;
		ctx.stroke();
		ctx.globalAlpha = 1;
	}

	function drawRadar(cx, cy, R, time) {
		// 同心环 + 十字线
		ctx.save();
		ctx.strokeStyle = "rgba(166,124,26,0.6)";
		for (let i = 1; i <= 3; i++) {
			ctx.globalAlpha = 0.2 - i * 0.04;
			ctx.beginPath();
			ctx.arc(cx, cy, (R * i) / 3, 0, Math.PI * 2);
			ctx.lineWidth = 1;
			ctx.stroke();
		}
		ctx.globalAlpha = 0.14;
		ctx.beginPath();
		ctx.moveTo(cx - R, cy);
		ctx.lineTo(cx + R, cy);
		ctx.moveTo(cx, cy - R);
		ctx.lineTo(cx, cy + R);
		ctx.stroke();
		// 扫描拖尾
		const sweep = time * 0.55;
		for (let i = 0; i < 26; i++) {
			const a0 = sweep - i * 0.035;
			ctx.globalAlpha = 0.3 * (1 - i / 26);
			ctx.strokeStyle = "rgba(166,124,26,1)";
			ctx.lineWidth = 2.2;
			ctx.beginPath();
			ctx.moveTo(cx, cy);
			ctx.lineTo(cx + Math.cos(a0) * R, cy + Math.sin(a0) * R);
			ctx.stroke();
		}
		// 目标光点：扫描经过时增亮 + 精确锁定准星框
		for (const b of blips) {
			const ang = b.a + Math.sin(time * 0.1 + b.p) * 0.15;
			const bx = cx + Math.cos(ang) * R * b.r;
			const by = cy + Math.sin(ang) * R * b.r;
			let diff = (sweep - ang) % (Math.PI * 2);
			if (diff < 0) diff += Math.PI * 2;
			const flash = Math.max(0, 1 - diff * 1.6);
			const glow = 0.22 + flash * 0.7;
			ctx.globalAlpha = glow;
			ctx.fillStyle = flash > 0.4 ? "#C19226" : "#9E7313";
			ctx.beginPath();
			ctx.arc(bx, by, 2 + flash * 2.2, 0, Math.PI * 2);
			ctx.fill();
			if (flash > 0.25) {
				const s = 6 + (1 - flash) * 4;
				ctx.strokeStyle = "rgba(158,115,19,0.75)";
				ctx.lineWidth = 1;
				ctx.beginPath();
				ctx.moveTo(bx - s, by - s + 3);
				ctx.lineTo(bx - s, by - s);
				ctx.lineTo(bx - s + 3, by - s);
				ctx.moveTo(bx + s - 3, by - s);
				ctx.lineTo(bx + s, by - s);
				ctx.lineTo(bx + s, by - s + 3);
				ctx.moveTo(bx - s, by + s - 3);
				ctx.lineTo(bx - s, by + s);
				ctx.lineTo(bx - s + 3, by + s);
				ctx.moveTo(bx + s - 3, by + s);
				ctx.lineTo(bx + s, by + s);
				ctx.lineTo(bx + s, by + s - 3);
				ctx.stroke();
			}
		}
		ctx.restore();
	}

	function draw(time) {
		if (!w || !h) return;
		ctx.clearRect(0, 0, w, h);
		const px = (pointer.x - 0.5) * 10;
		const py = (pointer.y - 0.5) * 7;
		ctx.save();
		ctx.translate(px, py);
		// 三层波谱
		drawWave(time, h * 0.66, 26, 12, 0.0075, 0.021, 0.7, "#9E7313", 0.52);
		drawWave(time, h * 0.74, 20, 9, 0.006, 0.017, 0.5, "#D9383E", 0.28);
		drawWave(time, h * 0.58, 30, 14, 0.005, 0.013, 0.42, "#0A8A62", 0.25);
		// 金色主波下面积分渐变
		ctx.beginPath();
		for (let x = -4; x <= w + 4; x += 5) {
			const y =
				h * 0.66 +
				Math.sin(x * 0.0075 + time * 0.7) * 26 +
				Math.sin(x * 0.021 - time * 0.44) * 12;
			if (x === -4) ctx.moveTo(x, y);
			else ctx.lineTo(x, y);
		}
		ctx.lineTo(w + 4, h + 4);
		ctx.lineTo(-4, h + 4);
		ctx.closePath();
		const grad = ctx.createLinearGradient(0, h * 0.5, 0, h);
		grad.addColorStop(0, "rgba(158,115,19,0.14)");
		grad.addColorStop(1, "rgba(158,115,19,0)");
		ctx.fillStyle = grad;
		ctx.fill();
		// 漂浮粒子
		for (const p of particles) {
			const driftY = (p.y - time * p.v) % 1;
			const yy = (driftY < 0 ? driftY + 1 : driftY) * h;
			const tw = 0.25 + 0.55 * (0.5 + 0.5 * Math.sin(time * 1.4 + p.p));
			ctx.globalAlpha = tw * 0.5;
			ctx.fillStyle = "#9E7313";
			ctx.beginPath();
			ctx.arc(p.x * w, yy, p.r, 0, Math.PI * 2);
			ctx.fill();
		}
		ctx.globalAlpha = 1;
		ctx.restore();
		// 雷达（位于标题与右侧 HUD 之间的视觉走廊）
		const radarX = w > 960 ? w * 0.61 : w * 0.82;
		drawRadar(
			radarX + px * 0.5,
			h * 0.44 + py * 0.5,
			Math.min(w, h) * 0.34,
			time,
		);
	}

	function frame() {
		if (state.currentPage === "overview" && !document.hidden) {
			if (!w) resize();
			t += 0.016;
			pointer.x += (pointer.tx - pointer.x) * 0.05;
			pointer.y += (pointer.ty - pointer.y) * 0.05;
			if (heroInner) {
				heroInner.style.transform = `translate(${(pointer.x - 0.5) * 8}px, ${(pointer.y - 0.5) * 6}px)`;
			}
			draw(t);
		}
		requestAnimationFrame(frame);
	}

	hero.addEventListener("mousemove", (ev) => {
		const rect = hero.getBoundingClientRect();
		pointer.tx = (ev.clientX - rect.left) / rect.width;
		pointer.ty = (ev.clientY - rect.top) / rect.height;
	});
	hero.addEventListener("mouseleave", () => {
		pointer.tx = 0.5;
		pointer.ty = 0.5;
	});
	window.addEventListener("resize", resize);
	resize();
	if (!reduced) {
		requestAnimationFrame(frame);
	}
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
		// Cmd/Ctrl + K 打开或关闭全局指令面板
		if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
			event.preventDefault();
			if (isCommandPaletteOpen()) closeCommandPalette();
			else openCommandPalette();
			return;
		}
		if (isCommandPaletteOpen()) {
			if (event.key === "Escape") {
				event.preventDefault();
				closeCommandPalette();
				return;
			}
			if (event.key === "ArrowDown") {
				event.preventDefault();
				if (_cmdItems.length) {
					_cmdActiveIdx = (_cmdActiveIdx + 1) % _cmdItems.length;
					renderCommandPaletteList();
				}
				return;
			}
			if (event.key === "ArrowUp") {
				event.preventDefault();
				if (_cmdItems.length) {
					_cmdActiveIdx =
						(_cmdActiveIdx - 1 + _cmdItems.length) % _cmdItems.length;
					renderCommandPaletteList();
				}
				return;
			}
			if (event.key === "Enter" && _cmdItems[_cmdActiveIdx]) {
				event.preventDefault();
				const item = _cmdItems[_cmdActiveIdx];
				closeCommandPalette();
				item.run();
				return;
			}
		}
		if (event.key === "Escape") {
			if (_confirmResolver) {
				resolveConfirmDialog(false);
				return;
			}
			if (state.decisionDrawerOpen || state.snapshotOpen) {
				closeSnapshotDrawer();
				return;
			}
			const wiz = document.getElementById("wizard-dialog");
			if (wiz && wiz.style.display !== "none") {
				closeWizard();
				return;
			}
			const sessDlg = document.getElementById("session-dialog");
			if (sessDlg && sessDlg.style.display !== "none") {
				closeSessionDialog();
				return;
			}
			for (const [panelId, backdropId] of [
				["strategy-detail-panel", "strategy-slideout-backdrop"],
				["group-detail-panel", "group-slideout-backdrop"],
				["session-detail-panel", "pt-slideout-backdrop"],
			]) {
				const p = document.getElementById(panelId);
				if (p?.classList.contains("is-open")) {
					if (panelId === "session-detail-panel") {
						clearSessionPollTimer();
						state.activeSessionId = null;
					}
					closeSlideout(panelId, backdropId);
					return;
				}
			}
			if (
				document
					.getElementById("app-sidebar")
					?.classList.contains("is-mobile-open")
			) {
				closeMobileSidebar();
				return;
			}
		}
		// 快捷键 1-7 切页 & / 唤起全局指令面板（输入控件聚焦或修饰键按下时豁免）
		const tag = (event.target?.tagName || "").toLowerCase();
		if (
			tag === "input" ||
			tag === "textarea" ||
			tag === "select" ||
			event.target?.isContentEditable
		) {
			return;
		}
		if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey)
			return;
		if (event.key === "/") {
			event.preventDefault();
			openCommandPalette();
			return;
		}
		const pageKeys = [
			"overview",
			"strategies",
			"strategy-groups",
			"paper-trading",
			"comparison",
			"profit-sweep",
			"settings",
		];
		const idx = ["1", "2", "3", "4", "5", "6", "7"].indexOf(event.key);
		if (idx >= 0 && pageKeys[idx] !== state.currentPage) {
			navigateTo(pageKeys[idx]);
		}
	});

	// Settings
	document.getElementById("btn-check-health")?.addEventListener("click", () => {
		checkHealth();
		const rule = PAGE_REFRESH_RULES[state.currentPage];
		if (rule) Promise.resolve(rule.loader()).catch(() => {});
	});
	document
		.getElementById("btn-trigger-intraday")
		?.addEventListener("click", triggerIntradayExecution);

	// Profit Sweep page
	document
		.getElementById("btn-sweep-refresh")
		?.addEventListener("click", () => loadProfitSweepPage());
	document
		.getElementById("btn-sweep-withdraw-request")
		?.addEventListener("click", () => submitSweepWithdrawRequest());
	document
		.getElementById("sweep-withdrawals-body")
		?.addEventListener("click", (event) => {
			const target = event.target;
			if (!(target instanceof HTMLElement)) return;
			const confirmId = target.getAttribute("data-sweep-confirm");
			if (confirmId) {
				confirmSweepWithdrawal(confirmId);
				return;
			}
			const cancelId = target.getAttribute("data-sweep-cancel");
			if (cancelId) cancelSweepWithdrawal(cancelId);
		});

	// Filters
	setupFilters();

	// 移动端导航抽屉
	document
		.getElementById("mobile-nav-toggle")
		?.addEventListener("click", openMobileSidebar);
	document
		.getElementById("mobile-sidebar-close")
		?.addEventListener("click", closeMobileSidebar);
	document
		.getElementById("mobile-sidebar-backdrop")
		?.addEventListener("click", closeMobileSidebar);

	// 全局指令面板 (⌘K)
	document
		.getElementById("btn-command-palette")
		?.addEventListener("click", openCommandPalette);
	document
		.getElementById("command-palette-close")
		?.addEventListener("click", closeCommandPalette);
	document
		.getElementById("command-palette-backdrop")
		?.addEventListener("click", closeCommandPalette);
	document
		.getElementById("command-palette-input")
		?.addEventListener("input", () => {
			_cmdActiveIdx = 0;
			renderCommandPaletteList();
		});
	document
		.getElementById("command-palette-list")
		?.addEventListener("click", (ev) => {
			const btn = ev.target.closest("[data-cmd-idx]");
			if (!btn) return;
			const item = _cmdItems[Number(btn.dataset.cmdIdx)];
			if (item) {
				closeCommandPalette();
				item.run();
			}
		});

	// 工业级确认弹窗按钮
	document
		.getElementById("confirm-dialog-ok")
		?.addEventListener("click", () => resolveConfirmDialog(true));
	document
		.getElementById("confirm-dialog-cancel")
		?.addEventListener("click", () => resolveConfirmDialog(false));
	document
		.getElementById("confirm-dialog-close")
		?.addEventListener("click", () => resolveConfirmDialog(false));
	document
		.getElementById("confirm-dialog-backdrop")
		?.addEventListener("click", () => resolveConfirmDialog(false));

	// 浮盈落袋：快捷填入可提现比例按钮 (25% / 50% / 100%)
	document.querySelectorAll("[data-sweep-fill-pct]").forEach((btn) => {
		btn.addEventListener("click", (ev) => {
			ev.preventDefault();
			const pct = Number(btn.dataset.sweepFillPct || 0);
			const withdrawable = Number(
				state.sweepPage?.request_gate?.withdrawable_amount ??
					Math.max(
						0,
						_sweepMoney(
							state.sweepPage?.components?.ledger?.data?.locked_in_account,
						) -
							_sweepMoney(
								state.sweepPage?.components?.ledger?.data?.pending_withdrawal,
							),
					),
			);
			const input = document.getElementById("sweep-withdraw-amount");
			if (!input) return;
			if (!Number.isFinite(withdrawable) || withdrawable <= 0) {
				showToast("当前无可用可提现锁定利润", "info");
				return;
			}
			const raw =
				pct >= 1
					? Math.floor(withdrawable)
					: Math.floor((withdrawable * pct) / 100) * 100;
			input.value = String(Math.max(0, raw || Math.floor(withdrawable * pct)));
			input.focus();
		});
	});

	// KPI 卡片回车/空格无障碍跳转 + 卡片聚光灯跟随
	document
		.querySelectorAll(".kpi-card--link[data-page-target]")
		.forEach((card) => {
			card.addEventListener("keydown", (ev) => {
				if (ev.key === "Enter" || ev.key === " ") {
					ev.preventDefault();
					navigateTo(card.dataset.pageTarget);
				}
			});
		});
	document.addEventListener(
		"pointermove",
		(ev) => {
			const card = ev.target.closest?.(
				".kpi-card, .strategy-card, .health-card, .pt-candidate-card",
			);
			if (!card) return;
			const rect = card.getBoundingClientRect();
			card.style.setProperty(
				"--spot-x",
				`${Math.round(ev.clientX - rect.left)}px`,
			);
			card.style.setProperty(
				"--spot-y",
				`${Math.round(ev.clientY - rect.top)}px`,
			);
		},
		{ passive: true },
	);

	// 会话列表表头排序（浮动盈亏 / 收益率）
	document.querySelectorAll("th[data-session-sort]").forEach((th) => {
		th.addEventListener("click", () => {
			const key = th.dataset.sessionSort;
			if (state.sessionSortKey === key) {
				state.sessionSortAsc = !state.sessionSortAsc;
			} else {
				state.sessionSortKey = key;
				state.sessionSortAsc = false;
			}
			renderSessionList(state.sessions);
		});
	});

	// 侧栏版本以 /system/config 为唯一事实来源
	API.get("/system/config")
		.then((config) => {
			state.systemConfig = config;
			_setText("sidebar-version", `Q Hunter v${config.app_version || "未知"}`);
		})
		.catch(() => {
			_setText("sidebar-version", "Q Hunter v未知");
		});

	// 页面不可见时停止全部轮询；恢复可见时立即补一次观测
	document.addEventListener("visibilitychange", () => {
		if (document.hidden) {
			stopPageRefresh();
			stopHealthRefresh();
		} else {
			checkHealth();
			scheduleHealthRefresh();
			schedulePageRefresh();
		}
	});

	// Initial load
	checkHealth();
	scheduleHealthRefresh();
	initHeroCanvas();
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
