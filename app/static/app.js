/**
 * Quan Omission Seeker v3.0 — Frontend Application
 * Modern Fin-SaaS SPA: Strategy Groups, Backtests, Paper Trading
 */

// ═══════════════════════════════════════════════════════════
// State
// ═══════════════════════════════════════════════════════════
const state = {
	currentPage: "overview",
	strategies: [],
	strategyGroups: [],
	backtests: [],
	sessions: [],
	systemConfig: null,
	// Wizard state
	wizardStep: 1,
	wizardDraft: null,
	wizardData: { name: "", description: "", selectedStrategies: [] },
	// Detail panels
	activeBacktestId: null,
	activeSessionId: null,
	backtestPollTimer: null,
	backtestRunStartedAt: null,
	sessionPollTimer: null,
	sessionMetricSnapshot: {},
	// Snapshot drawer
	snapshotOpen: false,
	// Backtest universe
	backtestUniverseCatalog: [],
	backtestUniverseLoaded: false,
	backtestSelectedStocks: [],
};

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
		minimumFractionDigits: 0,
		maximumFractionDigits: 0,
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

function getLocalDateInputValue(value = new Date()) {
	const d = new Date(value.getTime() - value.getTimezoneOffset() * 60000);
	return d.toISOString().split("T")[0];
}

function fmtNumber(value, digits = 2) {
	if (value == null) return "-";
	return Number(value).toFixed(digits);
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

function clearBacktestPollTimer() {
	if (state.backtestPollTimer) {
		clearInterval(state.backtestPollTimer);
		state.backtestPollTimer = null;
	}
}

function clearSessionPollTimer() {
	if (state.sessionPollTimer) {
		clearInterval(state.sessionPollTimer);
		state.sessionPollTimer = null;
	}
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
// Navigation
// ═══════════════════════════════════════════════════════════
function navigateTo(page) {
	if (page !== "backtest") {
		clearBacktestPollTimer();
	}
	if (page !== "paper-trading") {
		clearSessionPollTimer();
	}

	state.currentPage = page;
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
			loadOverview();
			break;
		case "strategies":
			loadStrategies();
			break;
		case "strategy-groups":
			loadStrategyGroups();
			break;
		case "backtest":
			loadBacktests();
			break;
		case "paper-trading":
			loadSessions();
			loadBridgeStatus();
			break;
		case "settings":
			loadSettings();
			break;
	}
}

// ═══════════════════════════════════════════════════════════
// Page Loaders
// ═══════════════════════════════════════════════════════════
async function loadOverview() {
	try {
		const [groups, backtests, sessions] = await Promise.all([
			API.get("/strategy-groups").catch(() => ({ items: [], total: 0 })),
			API.get("/backtests").catch(() => ({ items: [], total: 0 })),
			API.get("/paper-trading/sessions").catch(() => ({ items: [], total: 0 })),
		]);
		state.strategyGroups = groups.items || [];
		state.backtests = backtests.items || [];
		state.sessions = sessions.items || [];

		document.getElementById("ov-group-total").textContent =
			state.strategyGroups.length;
		document.getElementById("ov-group-active").textContent =
			state.strategyGroups.filter((g) => g.status === "active").length;
		document.getElementById("ov-backtest-total").textContent =
			state.backtests.filter((b) => b.status === "completed").length;

		const completed = state.backtests.filter((b) => b.status === "completed");
		const best = completed.reduce(
			(max, b) => Math.max(max, b.annualized_return || 0),
			-Infinity,
		);
		document.getElementById("ov-backtest-best").textContent =
			best > -Infinity ? fmtPct(best) : "-";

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
			const health = await API.get("/system/config");
			document.getElementById("ov-health-status").textContent = "正常";
			document.getElementById("ov-last-sync").textContent =
				new Date().toLocaleTimeString("zh-CN");
		} catch {
			document.getElementById("ov-health-status").textContent = "异常";
		}

		// Recent backtests table
		const recentBody = document.getElementById("ov-recent-backtests-body");
		const recent = state.backtests.slice(0, 5);
		if (recent.length === 0) {
			recentBody.innerHTML =
				'<tr><td colspan="6" class="empty-row">暂无回测记录</td></tr>';
		} else {
			recentBody.innerHTML = recent
				.map(
					(b) => `
        <tr>
          <td>${fmt(b.group_name || `Group #${b.group_id}`)}</td>
          <td>${fmtDate(b.start_date)} ~ ${fmtDate(b.end_date)}</td>
	          <td data-tone="${(b.annualized_return || 0) >= 0 ? "positive" : "negative"}">${fmtPct(b.annualized_return)}</td>
          <td>${fmtNumber(b.sharpe_ratio)}</td>
          <td data-tone="negative">${fmtPct(b.max_drawdown)}</td>
          <td><span class="badge badge--${b.status === "completed" ? "completed" : b.status === "failed" ? "failed" : "running"}">${fmt(b.status)}</span></td>
        </tr>
      `,
				)
				.join("");
		}

		// Active sessions table
		const sessBody = document.getElementById("ov-active-sessions-body");
		if (activeSessions.length === 0) {
			sessBody.innerHTML =
				'<tr><td colspan="6" class="empty-row">暂无活跃会话</td></tr>';
		} else {
			sessBody.innerHTML = activeSessions
				.map((s) => {
					const ret = s.initial_cash
						? (s.current_equity - s.initial_cash) / s.initial_cash
						: null;
					return `
          <tr>
            <td>${fmt(s.group_name || `Group #${s.group_id}`)}</td>
            <td>${fmtCurrency(s.initial_cash)}</td>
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
    <div class="strategy-card">
      <div class="strategy-card-header">
        <h4>${fmt(s.name)}</h4>
        <div class="strategy-card-meta">
          <span class="badge badge--${s.category}">${s.category === "hunt" ? "Hunt" : "Avoid"}</span>
          <span class="badge badge--${s.status === "enabled" ? "enabled" : "experimental"}">${s.status === "enabled" ? "已启用" : "实验性"}</span>
        </div>
      </div>
      <p class="strategy-card-desc">${fmt(s.description)}</p>
      <div style="font-size:11px;color:var(--text-muted);font-family:var(--font-mono)">
        因子: ${(s.factor_deps || []).join(", ") || "-"}
      </div>
    </div>
  `,
		)
		.join("");
}

async function loadStrategyGroups() {
	try {
		const data = await API.get("/strategy-groups");
		state.strategyGroups = data.items || [];
		renderGroupCards(state.strategyGroups);
	} catch (err) {
		console.error("Groups load error:", err);
		document.getElementById("group-cards-grid").innerHTML =
			'<div class="empty-state">加载失败</div>';
	}
}

function renderGroupCards(groups) {
	const grid = document.getElementById("group-cards-grid");
	if (groups.length === 0) {
		grid.innerHTML =
			'<div class="empty-state">暂无策略组，点击上方按钮创建</div>';
		return;
	}
	grid.innerHTML = groups
		.map(
			(g) => `
    <div class="strategy-card" data-group-id="${g.id}">
      <div class="strategy-card-header">
        <h4>${fmt(g.name)}</h4>
        <span class="badge badge--${g.status === "active" ? "active" : "disabled"}">${fmt(g.status)}</span>
      </div>
      <p class="strategy-card-desc">${fmt(g.description)}</p>
      <div style="display:flex;justify-content:space-between;font-size:12px;color:var(--text-muted)">
        <span>成员: ${fmt(g.member_count || g.members?.length || 0)}</span>
        <span>创建: ${fmtDate(g.created_at)}</span>
      </div>
      <div class="button-row">
        <button class="secondary-button" onclick="openBacktestDialog(${g.id})">回测</button>
        <button class="secondary-button" onclick="openSessionDialog(${g.id})">模拟</button>
        <button class="secondary-button" onclick="deleteGroup(${g.id})" style="color:var(--error)">删除</button>
      </div>
    </div>
  `,
		)
		.join("");
}

async function loadBacktests() {
	try {
		const data = await API.get("/backtests");
		state.backtests = data.items || [];
		renderBacktestList(state.backtests);
	} catch (err) {
		console.error("Backtests load error:", err);
		document.getElementById("backtest-list-body").innerHTML =
			'<tr><td colspan="8" class="empty-row">加载失败</td></tr>';
	}
}

function renderBacktestList(backtests) {
	const body = document.getElementById("backtest-list-body");
	if (backtests.length === 0) {
		body.innerHTML =
			'<tr><td colspan="8" class="empty-row">暂无回测记录</td></tr>';
		return;
	}
	body.innerHTML = backtests
		.map(
			(b) => `
    <tr data-status="${fmt(b.status, "unknown")}">
      <td>${fmt(b.group_name || `Group #${b.group_id}`)}</td>
      <td>${fmtDate(b.start_date)} ~ ${fmtDate(b.end_date)}</td>
	      <td>${b.initial_cash != null ? fmtCurrency(b.initial_cash) : "-"}</td>
	      <td data-tone="${(b.annualized_return || 0) >= 0 ? "positive" : "negative"}">${fmtPct(b.annualized_return)}</td>
      <td>${fmtNumber(b.sharpe_ratio)}</td>
      <td data-tone="negative">${fmtPct(b.max_drawdown)}</td>
      <td><span class="badge badge--${b.status === "completed" ? "completed" : b.status === "failed" ? "failed" : "running"}">${fmt(b.status)}</span></td>
      <td>
        <button class="secondary-button" onclick="showBacktestDetail(${b.id})">${b.status === "running" ? "查看进度" : "详情"}</button>
      </td>
    </tr>
  `,
		)
		.join("");
}

async function loadSessions() {
	try {
		const data = await API.get("/paper-trading/sessions");
		state.sessions = data.items || [];
		renderSessionList(state.sessions);
	} catch (err) {
		console.error("Sessions load error:", err);
		document.getElementById("session-list-body").innerHTML =
			'<tr><td colspan="7" class="empty-row">加载失败</td></tr>';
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
		let bridgeUrl = "http://localhost:44000";
		let isConfigured = false;
		try {
			const cfg = state.systemConfig || (await API.get("/system/config"));
			state.systemConfig = cfg;
			if (cfg?.gmtrade_bridge_base_url) {
				bridgeUrl = cfg.gmtrade_bridge_base_url;
				isConfigured = true;
			}
		} catch {
			// /api/system/config 不可用时，降级到默认地址
		}

		panel.style.display = "";
		const startedAt = performance.now();

		let data;
		try {
			const signal = AbortSignal.timeout(3000);
			const res = await fetch(`${bridgeUrl.replace(/\/$/, "")}/health`, {
				signal,
			});
			if (!res.ok) {
				setOffline(
					isConfigured
						? `连接失败 (${res.status})`
						: `默认地址不可达 (${res.status})`,
				);
				return;
			}
			data = await res.json();
		} catch {
			setOffline(isConfigured ? "不可达" : "未配置/默认地址不可达");
			return;
		}

		const latency = Math.max(1, Math.round(performance.now() - startedAt));
		panel.classList.remove("is-offline");
		panel.classList.add("is-online");
		badge.classList.remove("offline");
		badge.classList.add("online");

		setField("bridge-text", "在线");
		setField("bridge-conn", data.status || "在线");
		setField("bridge-latency", `${latency}ms`);
		setField(
			"bridge-source",
			data.source ||
				data.provider ||
				(isConfigured ? "gmtrade_bridge" : "gmtrade_bridge(default)"),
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
			'<tr><td colspan="7" class="empty-row">暂无模拟交易会话</td></tr>';
		return;
	}
	body.innerHTML = sessions
		.map((s) => {
			const ret = s.initial_cash
				? (s.current_equity - s.initial_cash) / s.initial_cash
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
        <td>${fmtCurrency(s.initial_cash)}</td>
        <td>${fmtCurrency(s.current_equity)}</td>
        <td data-tone="${ret >= 0 ? "positive" : "negative"}">${fmtPct(ret)}</td>
        <td>${fmt(s.position_count)}</td>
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
		const config = await API.get("/system/config");
		state.systemConfig = config;
		document.getElementById("cfg-app-name").textContent = fmt(config.app_name);
		document.getElementById("cfg-app-version").textContent = fmt(
			config.app_version,
		);
		document.getElementById("cfg-event-provider").textContent = fmt(
			config.event_provider_type,
		);
		document.getElementById("cfg-llm-provider").textContent = fmt(
			config.llm_provider_type,
		);
		document.getElementById("cfg-bridge-url").textContent = fmt(
			config.gmtrade_bridge_base_url,
		);
		document.getElementById("cfg-scheduler").textContent =
			config.scheduler_enabled ? "已启用" : "未启用";
	} catch (err) {
		console.error("Settings load error:", err);
	}
}

// ═══════════════════════════════════════════════════════════
// Backtest Detail
// ═══════════════════════════════════════════════════════════
function estimateTotalDays(startDate, endDate, fallback = 0) {
	const s = startDate ? new Date(startDate) : null;
	const e = endDate ? new Date(endDate) : null;
	if (!s || !e || isNaN(s.getTime()) || isNaN(e.getTime()) || e < s)
		return Math.max(1, fallback || 0);
	const days = Math.floor((e - s) / (24 * 60 * 60 * 1000)) + 1;
	return Math.max(1, Math.max(days, fallback || 0));
}

function renderBacktestTrades(trades, runId) {
	const tradesBody = document.getElementById("bt-trades-body");
	if (trades.length === 0) {
		tradesBody.innerHTML =
			'<tr><td colspan="7" class="empty-row">暂无交易记录</td></tr>';
		return;
	}
	tradesBody.innerHTML = trades
		.map(
			(t) => `
    <tr>
	      <td>${fmtDateTime(t.exit_time || t.entry_time || t.created_at)}</td>
      <td>${fmt(t.symbol)}</td>
	      <td>${fmt(t.direction)}</td>
	      <td>${fmtNumber(t.exit_price ?? t.entry_price, 2)}</td>
      <td>${fmt(t.quantity)}</td>
	      <td data-tone="${(t.net_pnl || 0) >= 0 ? "positive" : "negative"}">${fmtCurrency(t.net_pnl)}</td>
      <td><button class="secondary-button" onclick="openSnapshotDrawer(${t.id}, 'backtest', ${runId})">决策</button></td>
    </tr>
  `,
		)
		.join("");
}

function updateBacktestStatusPanel(detail, snapshotsCount) {
	const runningPanel = document.getElementById("bt-running-status");
	const errorPanel = document.getElementById("bt-error-status");
	const kpiGrid = document.getElementById("bt-detail-kpis");
	const chart = document.getElementById("bt-equity-chart");
	const tradesBody = document.getElementById("bt-trades-body");

	const status = detail.status;
	if (status === "running") {
		runningPanel.style.display = "";
		errorPanel.style.display = "none";
		kpiGrid.style.display = "none";
		chart.style.display = "none";
		tradesBody.innerHTML =
			'<tr><td colspan="7" class="empty-row">回测运行中，完成后可查看交易明细</td></tr>';

		const startAt =
			detail.started_at ||
			detail.created_at ||
			state.backtestRunStartedAt ||
			new Date().toISOString();
		if (!state.backtestRunStartedAt) {
			state.backtestRunStartedAt = startAt;
		}
		const startedAtRaw = state.backtestRunStartedAt;
		let startedAtForDate = startedAtRaw;
		if (typeof startedAtRaw === "string") {
			const startedAtNormalized = startedAtRaw.trim().replace(" ", "T");
			const startedAtHasTimezone = /([zZ]|[+-]\d{2}:?\d{2})$/.test(
				startedAtNormalized,
			);
			startedAtForDate = startedAtHasTimezone
				? startedAtNormalized
				: `${startedAtNormalized}Z`;
		}
		const startedAtMs = new Date(startedAtForDate).getTime();
		const elapsedSec = Number.isFinite(startedAtMs)
			? Math.max(0, (new Date().getTime() - startedAtMs) / 1000)
			: 0;
		const totalDays = estimateTotalDays(
			detail.start_date,
			detail.end_date,
			snapshotsCount,
		);
		const processed = Math.max(0, snapshotsCount || 0);
		const progress = Math.min(
			100,
			totalDays > 0 ? (processed / totalDays) * 100 : 0,
		);
		const etaSec =
			progress > 0
				? Math.max(0, elapsedSec / (progress / 100) - elapsedSec)
				: null;

		document.getElementById("bt-running-elapsed").textContent =
			`已运行 ${fmtDuration(elapsedSec)}`;
		document.getElementById("bt-progress-fill").style.width =
			`${progress.toFixed(1)}%`;
		document.getElementById("bt-progress-bars").textContent = String(processed);
		document.getElementById("bt-progress-total").textContent =
			String(totalDays);
		document.getElementById("bt-progress-eta").textContent =
			etaSec == null ? "计算中…" : fmtDuration(etaSec);
		return;
	}

	state.backtestRunStartedAt = null;
	runningPanel.style.display = "none";

	if (status === "failed") {
		errorPanel.style.display = "";
		kpiGrid.style.display = "none";
		chart.style.display = "none";
		document.getElementById("bt-error-message").textContent = fmt(
			detail.error_message || detail.message || "未返回错误详情",
		);
		tradesBody.innerHTML =
			'<tr><td colspan="7" class="empty-row">回测失败，暂无交易明细</td></tr>';
		return;
	}

	errorPanel.style.display = "none";
	kpiGrid.style.display = "";
	chart.style.display = "";
}

async function showBacktestDetail(runId) {
	if (state.activeBacktestId !== runId) {
		clearBacktestPollTimer();
	}
	state.activeBacktestId = runId;
	const panel = document.getElementById("backtest-detail-panel");
	panel.style.display = "";

	try {
		const [detail, tradesRes, snapshotsRes] = await Promise.all([
			API.get(`/backtests/${runId}`),
			API.get(`/backtests/${runId}/trades`).catch(() => ({ items: [] })),
			API.get(`/backtests/${runId}/snapshots`).catch(() => ({ items: [] })),
		]);
		const trades = Array.isArray(tradesRes) ? tradesRes : tradesRes.items || [];
		const snapshots = snapshotsRes.items || [];

		document.getElementById("bt-detail-title").textContent =
			`${detail.group_name || `Group #${detail.group_id}`} 回测报告`;
		updateBacktestStatusPanel(detail, snapshots.length);

		if (detail.status === "completed") {
			document.getElementById("bt-kpi-annual-return").textContent = fmtPct(
				detail.annualized_return,
			);
			document.getElementById("bt-kpi-annual-return").dataset.tone =
				(detail.annualized_return || 0) >= 0 ? "positive" : "negative";
			document.getElementById("bt-kpi-sharpe").textContent = fmtNumber(
				detail.sharpe_ratio,
			);
			document.getElementById("bt-kpi-max-drawdown").textContent = fmtPct(
				detail.max_drawdown,
			);
			document.getElementById("bt-kpi-win-rate").textContent =
				detail.win_rate != null ? fmtPct(detail.win_rate) : "-";
			renderEquityChart("bt-equity-chart", snapshots);
			renderBacktestTrades(trades, runId);
		}

		if (detail.status === "running" && !state.backtestPollTimer) {
			state.backtestPollTimer = setInterval(async () => {
				if (
					state.currentPage !== "backtest" ||
					state.activeBacktestId !== runId
				) {
					clearBacktestPollTimer();
					return;
				}
				await showBacktestDetail(runId);
				await loadBacktests();
			}, 2000);
		} else if (detail.status !== "running") {
			clearBacktestPollTimer();
			await loadBacktests();
			await loadOverview();
		}
	} catch (err) {
		clearBacktestPollTimer();
		console.error("Backtest detail error:", err);
	}
}

function renderEquityChart(containerId, snapshots) {
	const container = document.getElementById(containerId);
	if (!container || !window.echarts) return;
	const chart = echarts.init(container);
	const dates = snapshots.map((s) => s.trade_date);
	const values = snapshots.map((s) => s.portfolio_value || 0);
	chart.setOption({
		tooltip: { trigger: "axis" },
		grid: { left: 60, right: 20, top: 20, bottom: 30 },
		xAxis: { type: "category", data: dates, axisLabel: { fontSize: 11 } },
		yAxis: { type: "value", axisLabel: { fontSize: 11 } },
		series: [
			{
				type: "line",
				data: values,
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
	});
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

function renderSessionDetailTables(sessionId, positions, trades) {
	const posBody = document.getElementById("pt-positions-body");
	if (!positions?.length) {
		posBody.innerHTML =
			'<tr><td colspan="5" class="empty-row">暂无持仓</td></tr>';
	} else {
		posBody.innerHTML = positions
			.map(
				(p) => `
      <tr>
        <td>${fmt(p.symbol)}</td>
        <td>${fmt(p.quantity)}</td>
        <td>${fmtNumber(p.cost_price, 2)}</td>
        <td>${fmtNumber(p.current_price, 2)}</td>
        <td data-tone="${(p.unrealized_pnl || 0) >= 0 ? "positive" : "negative"}">${fmtCurrency(p.unrealized_pnl)}</td>
      </tr>
    `,
			)
			.join("");
	}

	const tradesBody = document.getElementById("pt-trades-body");
	if (!trades?.length) {
		tradesBody.innerHTML =
			'<tr><td colspan="7" class="empty-row">暂无交易记录</td></tr>';
	} else {
		tradesBody.innerHTML = trades
			.map(
				(t) => `
      <tr>
        <td>${fmtDateTime(t.created_at)}</td>
        <td>${fmt(t.symbol)}</td>
        <td>${fmt(t.side)}</td>
        <td>${fmtNumber(t.price, 2)}</td>
        <td>${fmt(t.quantity)}</td>
        <td data-tone="${(t.pnl || 0) >= 0 ? "positive" : "negative"}">${fmtCurrency(t.pnl)}</td>
        <td><button class="secondary-button" onclick="openSnapshotDrawer(${t.id}, 'paper', ${sessionId})">决策</button></td>
      </tr>
    `,
			)
			.join("");
	}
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

	const ret = session.initial_cash
		? (session.current_equity - session.initial_cash) / session.initial_cash
		: null;
	const metricValues = {
		"pt-kpi-equity": fmtCurrency(session.current_equity),
		"pt-kpi-cash": fmtCurrency(session.available_cash),
		"pt-kpi-market-value": fmtCurrency(session.market_value),
		"pt-kpi-total-return": fmtPct(ret),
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

	renderSessionDetailTables(
		sessionId,
		positions.items || [],
		trades.items || [],
	);
	renderEquityChart("pt-equity-chart", snapshots.items || []);
	updateSessionRefreshInfo();

	return session;
}

async function showSessionDetail(sessionId) {
	state.activeSessionId = sessionId;
	state.sessionMetricSnapshot = {};
	clearSessionPollTimer();
	const panel = document.getElementById("session-detail-panel");
	panel.style.display = "";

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
function openSnapshotDrawer(tradeId, sourceType, sourceId) {
	const drawer = document.getElementById("snapshot-drawer");
	const backdrop = document.getElementById("snapshot-drawer-backdrop");
	drawer.style.display = "";
	backdrop.style.display = "";
	state.snapshotOpen = true;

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

	// TODO: Replace with actual API endpoint when available
	// For now, show placeholder
	document.getElementById("snapshot-conclusion").classList.add("is-pass");
	document.getElementById("snapshot-conclusion-icon").textContent = "✅";
	document.getElementById("snapshot-conclusion-text").textContent =
		"PASS — 触发买入";
	document.getElementById("snapshot-conclusion-meta").textContent =
		`来源: ${sourceType} | 交易 #${tradeId}`;

	// Placeholder Hunt scores
	document.getElementById("snapshot-hunt-list").innerHTML = `
    <div class="snapshot-hunt-item"><span class="hunt-name">Hidden Accumulation</span><div class="snapshot-hunt-bar"><div class="snapshot-hunt-bar-fill" style="width:72%"></div></div><span class="snapshot-hunt-score">0.72</span></div>
    <div class="snapshot-hunt-item"><span class="hunt-name">Tail Execution</span><div class="snapshot-hunt-bar"><div class="snapshot-hunt-bar-fill" style="width:45%"></div></div><span class="snapshot-hunt-score">0.45</span></div>
    <div class="snapshot-hunt-item"><span class="hunt-name">Northbound Flow</span><div class="snapshot-hunt-bar"><div class="snapshot-hunt-bar-fill" style="width:88%"></div></div><span class="snapshot-hunt-score">0.88</span></div>
  `;
}

function closeSnapshotDrawer() {
	document.getElementById("snapshot-drawer").style.display = "none";
	document.getElementById("snapshot-drawer-backdrop").style.display = "none";
	state.snapshotOpen = false;
}

// ═══════════════════════════════════════════════════════════
// Wizard (Strategy Group Creation)
// ═══════════════════════════════════════════════════════════
function openWizard() {
	state.wizardStep = 1;
	state.wizardData = { name: "", description: "", selectedStrategies: [] };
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
	const hunts = state.strategies.filter((s) => s.category === "hunt");
	const avoids = state.strategies.filter((s) => s.category === "avoid");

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
	if (state.wizardData.selectedStrategies.length === 0) {
		list.innerHTML =
			'<div class="empty-state" style="padding:12px">尚未选择策略</div>';
		return;
	}
	list.innerHTML = state.wizardData.selectedStrategies
		.map((code) => {
			const s = state.strategies.find((x) => x.code === code);
			return `
      <div class="wizard-selected-item">
        <span class="badge badge--${s?.category || "hunt"}">${s?.name || code}</span>
        <input type="number" class="weight-input" value="1.0" min="0.1" max="10" step="0.1" data-code="${code}">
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
	const selected = state.wizardData.selectedStrategies;
	if (selected.length === 0) {
		container.innerHTML =
			'<div class="empty-state">请先在步骤 2 选择策略</div>';
		return;
	}
	container.innerHTML = selected
		.map((code) => {
			const s = state.strategies.find((x) => x.code === code);
			return `
      <div class="wizard-param-row">
        <label>${s?.name || code}</label>
        <input type="number" value="1.0" min="0.1" max="10" step="0.1" data-param-weight="${code}">
      </div>
    `;
		})
		.join("");
}

function renderWizardConfirm() {
	const container = document.getElementById("wiz-confirm");
	const d = state.wizardData;
	container.innerHTML = `
    <div class="wizard-confirm-item"><span>名称</span><strong>${d.name || "-"}</strong></div>
    <div class="wizard-confirm-item"><span>描述</span><strong>${d.description || "-"}</strong></div>
    <div class="wizard-confirm-item"><span>策略数量</span><strong>${d.selectedStrategies.length}</strong></div>
    <div class="wizard-confirm-item"><span>策略列表</span><strong>${d.selectedStrategies.join(", ") || "-"}</strong></div>
  `;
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
	const members = d.selectedStrategies.map((code) => {
		const weightInput = document.querySelector(`[data-param-weight="${code}"]`);
		return {
			strategy_code: code,
			weight: parseFloat(weightInput?.value || 1.0),
			role: state.strategies.find((s) => s.code === code)?.category || "hunt",
		};
	});

	try {
		await API.post("/strategy-groups", {
			name: d.name,
			description: d.description,
			members: members,
		});
		closeWizard();
		loadStrategyGroups();
		loadOverview();
	} catch (err) {
		alert("创建失败: " + err.message);
	}
}

// ═══════════════════════════════════════════════════════════
// Backtest Dialog
// ═══════════════════════════════════════════════════════════
const BOARD_LABELS = {
	sh_main: "沪主板",
	sz_main: "深主板",
	chinext: "创业板",
	star: "科创板",
	bse: "北交所",
};

function getBacktestUniverseMode() {
	return (
		document.querySelector('input[name="bt-universe-mode"]:checked')?.value ||
		"none"
	);
}

function getSelectedBoardValues() {
	return Array.from(document.querySelectorAll("[data-bt-board]:checked")).map(
		(el) => el.value,
	);
}

function renderBacktestSelectedStocks() {
	const container = document.getElementById("bt-selected-stocks");
	if (!container) return;
	if (!state.backtestSelectedStocks.length) {
		container.innerHTML =
			'<span style="font-size:12px;color:var(--text-muted)">未选择个股</span>';
		return;
	}
	container.innerHTML = state.backtestSelectedStocks
		.map(
			(item) => `
    <span class="bt-stock-chip">${item.code} ${item.name || ""}
      <button type="button" data-remove-stock="${item.code}">×</button>
    </span>
  `,
		)
		.join("");
}

function renderBacktestStockSearchResults() {
	const resultBox = document.getElementById("bt-stock-search-results");
	const searchInput = document.getElementById("bt-stock-search");
	if (!resultBox || !searchInput) return;

	const keyword = (searchInput.value || "").trim().toLowerCase();
	if (!keyword) {
		resultBox.innerHTML = "";
		return;
	}

	const selectedCodeSet = new Set(
		state.backtestSelectedStocks.map((item) => item.code),
	);
	const rows = state.backtestUniverseCatalog
		.filter(
			(item) =>
				item.code.includes(keyword) ||
				String(item.name || "")
					.toLowerCase()
					.includes(keyword),
		)
		.slice(0, 30)
		.map((item) => {
			const disabled = selectedCodeSet.has(item.code);
			return `
        <button type="button" class="bt-stock-row" data-add-stock="${item.code}" ${disabled ? "disabled" : ""}>
          <strong>${item.name || "-"}</strong>
          <span class="mono">${item.code} · ${BOARD_LABELS[item.board] || item.board}</span>
        </button>
      `;
		});

	resultBox.innerHTML = rows.length
		? rows.join("")
		: '<div class="bt-stock-row">未找到匹配个股</div>';
}

function syncBacktestUniverseModeUI() {
	const customPanel = document.getElementById("bt-universe-custom");
	if (!customPanel) return;
	customPanel.style.display =
		getBacktestUniverseMode() === "custom" ? "" : "none";
}

async function ensureBacktestUniverseCatalog() {
	if (state.backtestUniverseLoaded) return;
	try {
		const data = await API.get("/backtests/universe/options");
		state.backtestUniverseCatalog = data.items || [];
		state.backtestUniverseLoaded = true;
	} catch (err) {
		state.backtestUniverseCatalog = [];
		showToast("标的范围目录加载失败，将仅保留默认范围", "error");
	}
}

function resetBacktestUniverseUI() {
	const noneRadio = document.querySelector(
		'input[name="bt-universe-mode"][value="none"]',
	);
	if (noneRadio) noneRadio.checked = true;
	document.querySelectorAll("[data-bt-board]").forEach((el) => {
		el.checked = false;
	});
	const searchInput = document.getElementById("bt-stock-search");
	const searchResults = document.getElementById("bt-stock-search-results");
	if (searchInput) searchInput.value = "";
	if (searchResults) searchResults.innerHTML = "";
	state.backtestSelectedStocks = [];
	renderBacktestSelectedStocks();
	syncBacktestUniverseModeUI();
}

function buildBacktestUniversePayload() {
	const mode = getBacktestUniverseMode();
	if (mode === "none") return null;
	if (mode === "all") {
		return { scope: "all", boards: [], stocks: [] };
	}

	const boards = getSelectedBoardValues();
	const stocks = state.backtestSelectedStocks.map((item) => item.code);
	if (!boards.length && !stocks.length) {
		alert("自定义范围请至少选择一个板块或个股");
		return null;
	}
	return { scope: "custom", boards, stocks };
}

async function openBacktestDialog(groupId) {
	const select = document.getElementById("bt-group-select");
	select.innerHTML = state.strategyGroups
		.map(
			(g) =>
				`<option value="${g.id}" ${g.id === groupId ? "selected" : ""}>${g.name}</option>`,
		)
		.join("");
	// Set default dates
	const today = new Date();
	const defaultStart = new Date("2026-01-01T00:00:00");
	document.getElementById("bt-start-date").value =
		getLocalDateInputValue(defaultStart);
	document.getElementById("bt-end-date").value = getLocalDateInputValue(today);
	resetBacktestUniverseUI();
	await ensureBacktestUniverseCatalog();
	document.getElementById("backtest-dialog").style.display = "";
	document.getElementById("backtest-dialog-backdrop").style.display = "";
}

function closeBacktestDialog() {
	document.getElementById("backtest-dialog").style.display = "none";
	document.getElementById("backtest-dialog-backdrop").style.display = "none";
}

async function submitBacktest() {
	const submitBtn = document.getElementById("bt-dialog-submit");
	const groupId = document.getElementById("bt-group-select").value;
	const startDate = document.getElementById("bt-start-date").value;
	const endDate = document.getElementById("bt-end-date").value;
	const initialCash =
		parseFloat(document.getElementById("bt-initial-cash").value) || 1000000;
	const mode = getBacktestUniverseMode();
	const universe = buildBacktestUniversePayload();

	if (!groupId || !startDate || !endDate) {
		alert("请填写完整信息");
		return;
	}

	if (mode === "custom" && !universe) {
		return;
	}

	if (submitBtn) {
		submitBtn.classList.add("is-loading");
		submitBtn.disabled = true;
	}

	try {
		const payload = {
			group_id: Number(groupId),
			start_date: startDate,
			end_date: endDate,
			initial_cash: Number(initialCash),
		};
		if (universe) {
			payload.universe = universe;
		}
		await API.post("/backtests", payload);
		showToast("回测任务已提交", "success");
		closeBacktestDialog();
		navigateTo("backtest");
		loadBacktests();
		loadOverview();
	} catch (err) {
		showToast("回测创建失败: " + err.message, "error");
	} finally {
		if (submitBtn) {
			submitBtn.classList.remove("is-loading");
			submitBtn.disabled = false;
		}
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
	const initialCash =
		parseFloat(document.getElementById("pt-initial-cash").value) || 1000000;

	if (!groupId) {
		alert("请选择策略组");
		return;
	}

	try {
		await API.post("/paper-trading/sessions", {
			group_id: groupId,
			initial_cash: initialCash,
		});
		closeSessionDialog();
		loadSessions();
		loadOverview();
	} catch (err) {
		alert("会话创建失败: " + err.message);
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
		document.getElementById("session-detail-panel").style.display = "none";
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
		document.getElementById("health-api-status").textContent =
			data.status === "ok" ? "正常" : "异常";
		document.getElementById("health-db-status").textContent = "正常";
		document.getElementById("health-bridge-status").textContent = "待配置";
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
			let filtered = state.strategyGroups;
			if (filter === "active")
				filtered = state.strategyGroups.filter((g) => g.status === "active");
			else if (filter === "draft")
				filtered = state.strategyGroups.filter((g) => g.status === "draft");
			renderGroupCards(filtered);
		});
	});

	// Backtest filters
	document.querySelectorAll("[data-backtest-filter]").forEach((btn) => {
		btn.addEventListener("click", () => {
			document.querySelectorAll("[data-backtest-filter]").forEach((b) => {
				b.classList.remove("is-active");
			});
			btn.classList.add("is-active");
			const filter = btn.dataset.backtestFilter;
			let filtered = state.backtests;
			if (filter === "completed")
				filtered = state.backtests.filter((b) => b.status === "completed");
			else if (filter === "failed")
				filtered = state.backtests.filter((b) => b.status === "failed");
			renderBacktestList(filtered);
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
document.addEventListener("DOMContentLoaded", () => {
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

	// Backtest buttons
	document
		.getElementById("btn-new-backtest")
		?.addEventListener("click", () => openBacktestDialog());
	document
		.getElementById("backtest-dialog-close")
		?.addEventListener("click", closeBacktestDialog);
	document
		.getElementById("backtest-dialog-backdrop")
		?.addEventListener("click", closeBacktestDialog);
	document
		.getElementById("bt-dialog-cancel")
		?.addEventListener("click", closeBacktestDialog);
	document
		.getElementById("bt-dialog-submit")
		?.addEventListener("click", submitBacktest);
	document.querySelectorAll('input[name="bt-universe-mode"]').forEach((el) => {
		el.addEventListener("change", syncBacktestUniverseModeUI);
	});
	document
		.getElementById("bt-stock-search")
		?.addEventListener("input", renderBacktestStockSearchResults);
	document
		.getElementById("bt-stock-search-results")
		?.addEventListener("click", (event) => {
			const target = event.target.closest("[data-add-stock]");
			if (!target) return;
			const code = target.dataset.addStock;
			if (!code) return;
			const found = state.backtestUniverseCatalog.find(
				(item) => item.code === code,
			);
			if (
				!found ||
				state.backtestSelectedStocks.some((item) => item.code === code)
			)
				return;
			state.backtestSelectedStocks.push({
				code: found.code,
				name: found.name || "",
			});
			renderBacktestSelectedStocks();
			renderBacktestStockSearchResults();
		});
	document
		.getElementById("bt-selected-stocks")
		?.addEventListener("click", (event) => {
			const target = event.target.closest("[data-remove-stock]");
			if (!target) return;
			const code = target.dataset.removeStock;
			state.backtestSelectedStocks = state.backtestSelectedStocks.filter(
				(item) => item.code !== code,
			);
			renderBacktestSelectedStocks();
			renderBacktestStockSearchResults();
		});
	document.getElementById("bt-detail-close")?.addEventListener("click", () => {
		clearBacktestPollTimer();
		state.activeBacktestId = null;
		document.getElementById("backtest-detail-panel").style.display = "none";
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
		document.getElementById("session-detail-panel").style.display = "none";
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
		.getElementById("snapshot-drawer-close")
		?.addEventListener("click", closeSnapshotDrawer);
	document
		.getElementById("snapshot-drawer-backdrop")
		?.addEventListener("click", closeSnapshotDrawer);

	// Settings
	document
		.getElementById("btn-check-health")
		?.addEventListener("click", checkHealth);

	// Filters
	setupFilters();

	// Initial load
	checkHealth();
	loadOverview();
});
