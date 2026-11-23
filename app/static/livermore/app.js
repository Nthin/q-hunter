/* 利弗莫尔选股独立页面：不加载主站业务脚本，不暴露交易操作。 */
(function () {
	"use strict";
	var API = "/livermore/api";
	var state = {
		session: null,
		tab: "stock",
		screener: { stock: newScreener("stock"), etf: newScreener("etf") },
		tasks: [],
		tasksLoaded: false,
		history: {
			kind: "",
			poolId: "",
			status: "",
			dFrom: "",
			dTo: "",
			page: 1,
			items: [],
			total: 0,
			loaded: false,
		},
		pollTimer: null,
		rv: null,
		dataDay: null,
		dataDayAt: 0,
	};
	// 业务限额以后端 /auth/session 回显为准，页面不再写死（A2）
	function lim(key, dflt) {
		var l = state.session && state.session.limits;
		return l && l[key] != null ? l[key] : dflt;
	}
	function newScreener(kind) {
		return {
			kind: kind,
			query: "",
			exchange: "",
			board: "",
			includeLof: false,
			hideRisk: false,
			indexCode: "",
			poolPage: 1,
			poolQuery: "",
			page: 1,
			loadedPage: 1,
			items: [],
			total: 0,
			catalog: null,
			catSeq: 0,
			selected: {},
			pool: null,
			run: null,
			loadingCatalog: false,
			built: false,
			resetCatScroll: false,
		};
	}
	function esc(s) {
		return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
			return {
				"&": "&amp;",
				"<": "&lt;",
				">": "&gt;",
				'"': "&quot;",
				"'": "&#39;",
			}[c];
		});
	}
	function $(id) {
		return document.getElementById(id);
	}
	function each(sel, fn, root) {
		Array.prototype.forEach.call((root || document).querySelectorAll(sel), fn);
	}
	function toast(msg, isErr) {
		var root = $("toast-root");
		var el = document.createElement("div");
		el.className = "toast" + (isErr ? " err" : "");
		el.textContent = msg;
		root.appendChild(el);
		while (root.children.length > 3) root.removeChild(root.firstChild);
		setTimeout(function () {
			el.classList.add("out");
		}, 4000);
		setTimeout(function () {
			el.remove();
		}, 4250);
	}
	function api(path, opts) {
		opts = opts || {};
		opts.credentials = "same-origin";
		opts.headers = opts.headers || {};
		if (
			opts.method &&
			opts.method !== "GET" &&
			state.session &&
			state.session.csrf
		) {
			opts.headers["X-CSRF-Token"] = state.session.csrf;
		}
		if (opts.json !== undefined) {
			opts.headers["Content-Type"] = "application/json";
			opts.body = JSON.stringify(opts.json);
			delete opts.json;
		}
		return fetch(API + path, opts).then(function (resp) {
			if (
				resp.status === 401 &&
				path !== "/auth/login" &&
				path !== "/auth/register"
			) {
				resetUserState();
				state.session = null;
				showLogin(true);
				throw { detail: "登录已失效，请重新登录", status: 401 };
			}
			var ct = resp.headers.get("content-type") || "";
			var p = ct.indexOf("json") >= 0 ? resp.json() : resp.text();
			return p.then(function (body) {
				if (!resp.ok) {
					var detail =
						(body && body.detail) ||
						(typeof body === "string" ? body : "请求失败");
					if (typeof detail !== "string") detail = JSON.stringify(detail);
					throw { detail: detail, status: resp.status };
				}
				return body;
			});
		});
	}
	function fmt(v, dec) {
		if (v === null || v === undefined || v === "") return "—";
		var n = Number(v);
		if (isNaN(n)) return "—";
		return n.toFixed(dec === undefined ? 2 : dec);
	}
	function fmtNear(v, threshold, dec) {
		if (v === null || v === undefined) return "—";
		var n = Number(v);
		if (isNaN(n)) return "—";
		if (threshold !== undefined && Math.abs(n - threshold) < 0.005)
			return n.toFixed(4);
		return n.toFixed(dec === undefined ? 2 : dec);
	}
	function priceDec(kind, assetType) {
		return kind === "stock" && assetType !== "etf" && assetType !== "lof"
			? 2
			: 3;
	}
	function kindCn(k) {
		return k === "stock" ? "股票" : "ETF";
	}
	function typeBadge(t) {
		if (t === "lof") return '<span class="kind-badge lof">LOF</span>';
		if (t === "etf") return '<span class="kind-badge etf">ETF</span>';
		return '<span class="kind-badge stock">股票</span>';
	}
	function statusCls(st) {
		return (
			{
				completed: "ok",
				failed: "fail",
				partial: "warn",
				interrupted: "warn",
				queued: "info",
				running: "info",
				cancelled: "na",
			}[st] || "na"
		);
	}
	function statusTag(st) {
		return (
			'<span class="tag ' +
			statusCls(st) +
			'">' +
			esc(STATUS_CN[st] || st) +
			"</span>"
		);
	}
	var WEEK_CN = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
	function weekdayOf(dateStr) {
		var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(dateStr || "");
		if (!m) return "";
		return WEEK_CN[
			new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])).getDay()
		];
	}
	function dt16(s) {
		return s ? String(s).replace("T", " ").slice(0, 16) : "—";
	}
	var OUTCOME_CN = {
		matched: "命中",
		unmatched: "未命中",
		unavailable: "暂无法判断",
	};
	var STATUS_CN = {
		queued: "排队中",
		running: "正在分析",
		completed: "已完成",
		partial: "部分完成",
		failed: "失败",
		cancelled: "已取消",
		interrupted: "已中断",
	};
	var COND_CN = {
		pass: "通过",
		fail: "不通过",
		unavailable: "暂无法判断",
		not_applicable: "不适用",
		legacy_skip: "原脚本跳过",
	};
	var CYCLE_CN = {
		daily: "每交易日",
		weekly: "每周最后交易日",
		monthly: "每月最后交易日",
	};
	var BOARD_CN = {
		sh_main: "沪主板",
		sz_main: "深主板",
		chinext: "创业板",
		star: "科创板",
	};

	/* 局部重绘：保留滚动位置与输入焦点，避免轮询或保存后列表跳回顶部 */
	function patch(el, html) {
		if (!el) return;
		var scrolls = Array.prototype.map.call(
			el.querySelectorAll(".scroll"),
			function (x) {
				return x.scrollTop;
			},
		);
		var ae = document.activeElement;
		var aid = ae && ae.id && el.contains(ae) ? ae.id : null;
		var sel = null;
		if (aid) {
			try {
				if (typeof ae.selectionStart === "number")
					sel = [ae.selectionStart, ae.selectionEnd];
			} catch (e) {
				sel = null;
			}
		}
		el.innerHTML = html;
		each(
			".scroll",
			function (x, i) {
				if (scrolls[i] != null) x.scrollTop = scrolls[i];
			},
			el,
		);
		if (aid) {
			var n = $(aid);
			if (n) {
				try {
					n.focus({ preventScroll: true });
				} catch (e) {
					n.focus();
				}
				if (sel && n.setSelectionRange) {
					try {
						n.setSelectionRange(sel[0], sel[1]);
					} catch (e2) {
						/* 非文本输入 */
					}
				}
			}
		}
	}

	// ---------------- 会话与邀请码注册 ----------------
	var authMode = "login";
	var accountConfigured = true;
	function resetUserState() {
		stopPoll();
		closeModal(true);
		closeDrawer(true);
		state.tab = "stock";
		state.screener = { stock: newScreener("stock"), etf: newScreener("etf") };
		state.tasks = [];
		state.tasksLoaded = false;
		state.history = {
			kind: "",
			poolId: "",
			status: "",
			dFrom: "",
			dTo: "",
			page: 1,
			items: [],
			total: 0,
			loaded: false,
		};
		state.rv = newRunView();
		["stock", "etf", "tasks", "history"].forEach(function (t) {
			var sec = $("tab-" + t);
			if (sec) sec.innerHTML = "";
		});
		if (location.hash) {
			history.replaceState(null, "", location.pathname + location.search);
		}
	}
	function setAuthMode(mode) {
		authMode = mode === "register" ? "register" : "login";
		each("#auth-tabs button[data-auth-mode]", function (b) {
			var on = b.dataset.authMode === authMode;
			b.classList.toggle("active", on);
			b.setAttribute("aria-selected", on ? "true" : "false");
		});
		$("login-form").classList.toggle("hidden", authMode !== "login");
		$("register-form").classList.toggle("hidden", authMode !== "register");
		$("login-error").classList.add("hidden");
		$("login-config-note").classList.toggle(
			"hidden",
			authMode !== "login" || accountConfigured !== false,
		);
		var desc = $("auth-desc");
		if (desc) {
			desc.textContent =
				authMode === "register"
					? "凭有效邀请码注册独立账号，工作池与任务结果按账号隔离。"
					: "登录后管理股票池、ETF 池与定时筛选任务。";
		}
	}
	$("auth-tabs").addEventListener("click", function (ev) {
		var b = ev.target.closest("button[data-auth-mode]");
		if (!b) return;
		setAuthMode(b.dataset.authMode);
	});
	function bootstrap() {
		api("/auth/session")
			.then(function (s) {
				if (s.authenticated) {
					if (s.role === "admin") return goAdmin();
					state.session = s;
					showApp();
				} else {
					showLogin(s.account_configured);
				}
			})
			.catch(function () {
				showLogin(false);
			});
	}
	function showLogin(configured) {
		accountConfigured = configured;
		$("app-view").classList.add("hidden");
		$("login-view").classList.remove("hidden");
		setAuthMode(authMode);
		closeModal(true);
		closeDrawer(true);
		stopPoll();
	}
	// 管理员账号（admin-lm）登录后直接进入独立管理页，不渲染业务界面
	function goAdmin() {
		location.replace("/livermore/admin");
	}
	// 额度与暂停提示：仅受限账号显示；暂停时历史结果仍可查看
	function renderUsage() {
		var u = (state.session && state.session.usage) || null;
		var el = $("usage-chip");
		var bar = $("usage-banner");
		if (!el || !bar) return;
		if (!u || u.account_type !== "invited") {
			el.classList.add("hidden");
			bar.classList.add("hidden");
			return;
		}
		var text =
			u.run_quota == null
				? "已运行 " + u.runs_used + " 次"
				: "运行 " + u.runs_used + " / " + u.run_quota;
		el.textContent = text;
		el.classList.remove("hidden");
		var msg = "";
		if (u.run_blocked) msg = "账号已被暂停运行，历史任务与结果仍可查看。如有疑问请联系管理员。";
		else if (u.run_quota != null && u.runs_used >= u.run_quota)
			msg = "运行次数已用尽（手动与定时运行合计 " + u.run_quota + " 次），历史任务与结果仍可查看。";
		bar.textContent = msg;
		bar.classList.toggle("hidden", !msg);
	}
	function refreshUsage() {
		return api("/auth/session")
			.then(function (s) {
				if (s.authenticated && state.session) {
					state.session.usage = s.usage;
					renderUsage();
				}
			})
			.catch(function () {});
	}
	function showApp() {
		$("login-view").classList.add("hidden");
		$("app-view").classList.remove("hidden");
		var u = state.session.username || "";
		renderUsage();
		$("user-label").textContent = u;
		$("user-label").setAttribute("data-initial", u.slice(0, 1));
		switchTab(state.tab);
	}
	$("login-form").addEventListener("submit", function (ev) {
		ev.preventDefault();
		var err = $("login-error");
		var btn = $("login-form").querySelector("button[type=submit]");
		err.classList.add("hidden");
		btn.disabled = true;
		btn.textContent = "正在登录…";
		api("/auth/login", {
			method: "POST",
			json: {
				username: $("login-user").value,
				password: $("login-pass").value,
			},
		})
			.then(function (s) {
				if (s.role === "admin") return goAdmin();
				resetUserState();
				state.session = s;
				$("login-pass").value = "";
				showApp();
			})
			.catch(function (e) {
				err.textContent = e.detail;
				err.classList.remove("hidden");
			})
			.finally(function () {
				btn.disabled = false;
				btn.textContent = "登录";
			});
	});
	$("register-form").addEventListener("submit", function (ev) {
		ev.preventDefault();
		var err = $("login-error");
		var btn = $("register-form").querySelector("button[type=submit]");
		err.classList.add("hidden");
		var username = $("reg-user").value.trim();
		var password = $("reg-pass").value;
		var password2 = $("reg-pass2").value;
		var inviteCode = $("reg-invite").value.trim();
		if (!inviteCode) {
			err.textContent = "请输入邀请码";
			err.classList.remove("hidden");
			return;
		}
		if (password.length < 6) {
			err.textContent = "密码长度至少 6 位";
			err.classList.remove("hidden");
			return;
		}
		if (password !== password2) {
			err.textContent = "两次输入的密码不一致";
			err.classList.remove("hidden");
			return;
		}
		btn.disabled = true;
		btn.textContent = "正在注册…";
		api("/auth/register", {
			method: "POST",
			json: {
				username: username,
				password: password,
				invite_code: inviteCode,
			},
		})
			.then(function (s) {
				resetUserState();
				state.session = s;
				$("reg-user").value = "";
				$("reg-pass").value = "";
				$("reg-pass2").value = "";
				$("reg-invite").value = "";
				setAuthMode("login");
				showApp();
				toast("注册成功，已自动登录");
			})
			.catch(function (e) {
				err.textContent = e.detail;
				err.classList.remove("hidden");
			})
			.finally(function () {
				btn.disabled = false;
				btn.textContent = "注册并登录";
			});
	});
	$("logout-btn").addEventListener("click", function () {
		api("/auth/logout", { method: "POST" })
			.catch(function () {})
			.then(function () {
				resetUserState();
				state.session = null;
				showLogin(true);
			});
	});

	// ---------------- 导航 ----------------
	$("nav").addEventListener("click", function (ev) {
		var b = ev.target.closest("button[data-tab]");
		if (!b) return;
		if (b.dataset.tab === "history" && state.rv.runId) closeRun();
		else switchTab(b.dataset.tab);
	});
	function moveInk() {
		var nav = $("nav");
		var b = nav.querySelector("button.active");
		var ink = nav.querySelector(".tab-ink");
		if (!b || !ink) return;
		ink.style.setProperty("--ink-x", b.offsetLeft + "px");
		ink.style.setProperty("--ink-w", b.offsetWidth + "px");
	}
	window.addEventListener("resize", moveInk);
	function switchTab(tab) {
		var changed = state.tab !== tab;
		state.tab = tab;
		each("#nav button", function (b) {
			var on = b.dataset.tab === tab;
			b.classList.toggle("active", on);
			if (on) b.setAttribute("aria-current", "page");
			else b.removeAttribute("aria-current");
		});
		requestAnimationFrame(moveInk);
		["stock", "etf", "tasks", "history"].forEach(function (t) {
			var sec = $("tab-" + t);
			sec.classList.toggle("hidden", t !== tab);
			if (t === tab) {
				sec.classList.remove("enter");
				void sec.offsetWidth;
				sec.classList.add("enter");
			}
		});
		if (changed) {
			window.scrollTo(0, 0);
			refreshUsage();
		}
		if (tab !== "history" && state.rv.runId) {
			state.rv = newRunView();
			if (location.hash)
				history.replaceState(null, "", location.pathname + location.search);
		}
		if (tab === "stock" || tab === "etf") loadScreener(tab);
		else if (tab === "tasks") loadTasks();
		else if (state.rv.runId) loadRunView();
		else loadHistory();
	}
	document.addEventListener("click", function (ev) {
		each("details.rules[open]", function (d) {
			if (!d.contains(ev.target)) d.removeAttribute("open");
		});
	});
	document.addEventListener("keydown", function (ev) {
		if (ev.key === "Escape") {
			if ($("drawer-root").innerHTML) closeDrawer();
			else if ($("modal-root").innerHTML) closeModal();
			else
				each("details.rules[open]", function (d) {
					d.removeAttribute("open");
				});
			return;
		}
		if (
			ev.key === "/" &&
			!ev.metaKey &&
			!ev.ctrlKey &&
			!ev.altKey &&
			!$("modal-root").innerHTML &&
			!$("drawer-root").innerHTML
		) {
			var tag = (document.activeElement && document.activeElement.tagName) || "";
			if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
			var targetInput =
				state.tab === "stock"
					? $("q-stock")
					: state.tab === "etf"
						? $("q-etf")
						: $("rv-q");
			if (targetInput) {
				ev.preventDefault();
				targetInput.focus();
				if (targetInput.select) targetInput.select();
			}
		}
	});

	// ---------------- 筛选页 ----------------
	function loadScreener(kind) {
		var s = state.screener[kind];
		renderScreener(s);
		if (!s.pool) {
			api("/pools/" + kind)
				.then(function (p) {
					s.pool = p;
					renderScreener(s);
					if (!s.run && p && p.id) {
						api("/runs?pool_id=" + p.id + "&page=1")
							.then(function (rr) {
								if (!s.run && rr.items && rr.items.length) {
									s.run = rr.items[0];
									renderRunbar(s);
									if (isActive(s.run)) startPoll();
								}
							})
							.catch(function () {});
					}
				})
				.catch(showErr);
		}
		if (!s.catalog) {
			api("/catalog/info?kind=" + kind)
				.then(function (c) {
					s.catalog = c;
					renderCatalogMeta(s);
				})
				.catch(function () {});
		}
		loadCatalog(s);
		loadDataDay();
		if (s.run && isActive(s.run)) startPoll();
	}
	function showErr(e) {
		toast((e && e.detail) || "操作失败", true);
	}
	function isActive(run) {
		return run && (run.status === "queued" || run.status === "running");
	}

	function loadCatalog(s) {
		s.loadingCatalog = true;
		var seq = ++s.catSeq;
		renderCatalog(s);
		var q =
			"?kind=" +
			s.kind +
			"&page=" +
			s.page +
			"&query=" +
			encodeURIComponent(s.query) +
			"&exchange=" +
			encodeURIComponent(s.exchange) +
			"&board=" +
			encodeURIComponent(s.board) +
			"&include_lof=" +
			(s.includeLof ? "true" : "false") +
			"&hide_risk=" +
			(s.hideRisk ? "true" : "false") +
			"&index_code=" +
			encodeURIComponent(s.indexCode);
		api("/instruments" + q)
			.then(function (r) {
				if (seq !== s.catSeq) return;
				s.items = r.items;
				s.total = r.total;
				s.loadingCatalog = false;
				s.loadedPage = s.page;
				var prevStale = s.catalog && s.catalog.stale;
				s.catalog = {
					version: r.catalog_version,
					published_at: r.catalog_date,
					stale:
						r.catalog_stale !== undefined
							? r.catalog_stale
							: Boolean(prevStale),
				};
				renderCatalogMeta(s);
				renderCatalog(s);
			})
			.catch(function (e) {
				if (seq !== s.catSeq) return;
				s.loadingCatalog = false;
				s.page = s.loadedPage;
				renderCatalog(s);
				showErr(e);
			});
	}

	function renderScreener(s) {
		buildScreener(s);
		renderCatalogMeta(s);
		renderCatalog(s);
		renderPool(s);
		renderRunbar(s);
	}

	function gateRibbonHtml(kind) {
		if (kind === "stock") {
			return (
				'<div class="gate-ribbon" aria-label="四道筛选门禁概览">' +
				'<div class="gr-item"><span class="gr-step">01</span><div class="gr-body"><strong>基础与流动性</strong><span>非 ST/退 · 2~50 元 · 估算成交额 ≥5000 万</span></div></div>' +
				'<div class="gr-item"><span class="gr-step">02</span><div class="gr-body"><strong>最小阻力线趋势</strong><span>周 EMA12&gt;26 · 日 EMA20&gt;60 · 双周期加速</span></div></div>' +
				'<div class="gr-item"><span class="gr-step">03</span><div class="gr-body"><strong>均线回踩与缩量</strong><span>EMA20 ±3% · 3/20日量 &lt;0.80 · 关键点 ≤5%</span></div></div>' +
				'<div class="gr-item"><span class="gr-step">04</span><div class="gr-body"><strong>结构止损与盈亏比</strong><span>20日低点×0.99 · 止损 2%~6% · 盈亏比 ≥1.33</span></div></div>' +
				"</div>"
			);
		}
		return (
			'<div class="gate-ribbon" aria-label="四道筛选门禁概览">' +
			'<div class="gr-item"><span class="gr-step">01</span><div class="gr-body"><strong>基础与波动门槛</strong><span>0.20~160 元 · 成交额 ≥3000 万 · 波动率 ≥0.4%</span></div></div>' +
			'<div class="gr-item"><span class="gr-step">02</span><div class="gr-body"><strong>双周期顺势加速</strong><span>周 EMA12&gt;26（含部分周）· 日 EMA20&gt;60 · 加速</span></div></div>' +
			'<div class="gr-item"><span class="gr-step">03</span><div class="gr-body"><strong>回踩与量能衰竭</strong><span>EMA20 ±3% · 3/20日量 &lt;0.80 · 脚本关键点 ≤5%</span></div></div>' +
			'<div class="gr-item"><span class="gr-step">04</span><div class="gr-body"><strong>风险钳制与盈亏比</strong><span>脚本止损比率钳制 2%~6% · 盈亏比 ≥1.33</span></div></div>' +
			"</div>"
		);
	}

	function buildScreener(s) {
		if (s.built) return;
		s.built = true;
		var k = s.kind,
			cn = kindCn(k);
		var eyebrow =
			k === "stock"
				? "01 / A-SHARE TREND PULLBACK SCREENER"
				: "02 / ETF & LOF TREND PULLBACK SCREENER";
		var html =
			'<div class="page-head"><div><div class="page-eyebrow">' +
			eyebrow +
			"</div><h2>" +
			cn +
			"筛选</h2>" +
			'<div class="sub">从证券目录挑选成员组成' +
			cn +
			"工作池，按规则一次性筛选或复制为定时任务；结果在“筛选结果”页查看。</div></div>" +
			'<div class="spacer"></div>' +
			'<details class="rules"><summary>规则说明</summary><div class="rules-body"><h4>' +
			cn +
			"筛选规则（只读，参数为参考脚本默认值）</h4>" +
			ruleNote(k) +
			"</div></details></div>";
		html += gateRibbonHtml(k);
		html += '<div id="rb-' + k + '"></div>';
		html += '<div class="cols">';
		html +=
			'<div class="panel panel-catalog" id="catp-' +
			k +
			'"><div class="panel-head"><h3><span class="ph-badge">源目录</span>证券目录<span class="meta" id="catmeta-' +
			k +
			'"></span></h3></div>';
		html += '<div class="panel-tools">';
		html +=
			'<label class="search"><input id="q-' +
			k +
			'" placeholder="代码或名称" value="' +
			esc(s.query) +
			'" style="width:170px" autocomplete="off" aria-label="代码或名称"></label>';
		html +=
			'<select id="ex-' +
			k +
			'" aria-label="市场"><option value="">全部市场</option><option value="SHSE">上海</option><option value="SZSE">深圳</option></select>';
		if (k === "stock") {
			html +=
				'<select id="board-' +
				k +
				'" aria-label="板块"><option value="">全部板块</option>' +
				Object.keys(BOARD_CN)
					.map(function (b) {
						return '<option value="' + b + '">' + BOARD_CN[b] + "</option>";
					})
					.join("") +
				"</select>";
			html +=
				'<select id="idx-' +
				k +
				'" aria-label="指数成分"><option value="">全部指数</option></select>' +
				'<label class="check-label"><input type="checkbox" id="risk-' +
				k +
				'"' +
				(s.hideRisk ? " checked" : "") +
				"> 隐藏 ST/退</label>";
		} else {
			html +=
				'<label class="check-label"><input type="checkbox" id="lof-' +
				k +
				'"' +
				(s.includeLof ? " checked" : "") +
				"> 含 LOF</label>";
		}
		html += '<button id="search-' + k + '">搜索</button></div>';
		html += '<div id="catbody-' + k + '"></div></div>';
		html += '<div class="panel panel-pool" id="poolp-' + k + '"></div>';
		html += "</div>";
		$("tab-" + k).innerHTML = html;
		$("ex-" + k).value = s.exchange;
		if (k === "stock") {
			$("board-" + k).value = s.board;
			loadIndexOptions(s);
		}

		var timer = null;
		function applySearch() {
			clearTimeout(timer);
			s.query = $("q-" + k).value.trim();
			s.exchange = $("ex-" + k).value;
			if (k === "stock") {
				s.board = $("board-" + k).value;
				s.indexCode = $("idx-" + k).value;
				s.hideRisk = $("risk-" + k).checked;
			} else s.includeLof = $("lof-" + k).checked;
			s.page = 1;
			s.resetCatScroll = true;
			loadCatalog(s);
		}
		$("search-" + k).onclick = applySearch;
		$("q-" + k).addEventListener("keydown", function (e) {
			if (e.key === "Enter") applySearch();
		});
		$("q-" + k).addEventListener("input", function () {
			clearTimeout(timer);
			timer = setTimeout(function () {
				if ($("q-" + k).value.trim() !== s.query) applySearch();
			}, 350);
		});
		$("ex-" + k).onchange = applySearch;
		if (k === "stock") {
			$("board-" + k).onchange = applySearch;
			$("idx-" + k).onchange = applySearch;
			$("risk-" + k).onchange = applySearch;
		} else $("lof-" + k).onchange = applySearch;
	}
	function loadIndexOptions(s) {
		api("/catalog/indexes")
			.then(function (r) {
				var sel = $("idx-" + s.kind);
				if (!sel) return;
				sel.innerHTML =
					'<option value="">全部指数</option>' +
					r.items
						.map(function (x) {
							return (
								'<option value="' + esc(x.code) + '">' + esc(x.name) + "成分</option>"
							);
						})
						.join("");
				sel.value = s.indexCode;
			})
			.catch(function () {});
	}

	function renderCatalogMeta(s) {
		var el = $("catmeta-" + s.kind);
		if (!el) return;
		var d =
			s.catalog && s.catalog.published_at
				? s.catalog.published_at.slice(0, 10)
				: "暂不可用";
		el.innerHTML =
			"目录日期 " +
			esc(d) +
			(s.catalog && s.catalog.stale
				? ' · <span style="color:var(--warn)">超过7天未更新，新增时将定点核验</span>'
				: "") +
			" · 共 " +
			s.total +
			" 只";
	}

	function poolKeys(s) {
		var have = {};
		if (s.pool)
			s.pool.members.forEach(function (m) {
				have[m.exchange + "." + m.code] = true;
			});
		return have;
	}

	function renderCatalog(s) {
		var k = s.kind;
		var el = $("catbody-" + k);
		if (!el) return;
		var have = poolKeys(s);
		var selCount = Object.keys(s.selected).length;
		var html = "";
		if (!s.loadingCatalog && (!s.catalog || !s.catalog.version)) {
			html +=
				'<div class="banner-row"><div class="banner warn">证券清单正在准备或暂不可用，可稍后刷新；已有池与历史不受影响。</div></div>';
		}
		html +=
			'<div class="panel-body scroll table-wrap' +
			(s.loadingCatalog && s.items.length ? " loading" : "") +
			'"><table><thead><tr>' +
			'<th class="chk"><input type="checkbox" id="selall-' +
			k +
			'" title="全选当前页" aria-label="全选当前页"></th>' +
			"<th>代码</th><th>名称</th><th>市场</th><th>" +
			(k === "stock" ? "板块" : "类型") +
			'</th><th class="act"></th></tr></thead><tbody>';
		if (s.loadingCatalog && !s.items.length)
			html += '<tr><td colspan="6" class="empty">正在加载证券目录…</td></tr>';
		else if (!s.items.length)
			html +=
				'<tr><td colspan="6" class="empty">没有匹配的证券，换个代码或名称试试。</td></tr>';
		s.items.forEach(function (it) {
			var key = it.exchange + "." + it.code;
			var inPool = have[key];
			var typeCell =
				k === "stock"
					? '<span class="board-pill">' +
						esc(BOARD_CN[it.board] || it.board || "") +
						"</span>"
					: typeBadge(it.asset_type);
			html +=
				'<tr class="clickable' +
				(s.selected[key] ? " sel" : "") +
				(inPool ? " in-pool-row" : "") +
				'" data-key="' +
				esc(key) +
				'">' +
				'<td class="chk"><input type="checkbox" class="cat-check" data-key="' +
				esc(key) +
				'" data-ex="' +
				esc(it.exchange) +
				'" data-code="' +
				esc(it.code) +
				'"' +
				(s.selected[key] ? " checked" : "") +
				(inPool ? ' disabled title="已在池中"' : "") +
				' aria-label="选择 ' +
				esc(it.code) +
				'"></td>' +
				'<td class="code">' +
				esc(it.code) +
				"</td><td>" +
				esc(it.name) +
				(it.status === "delisted"
					? ' <span class="tag na plain">已退市</span>'
					: "") +
				"</td>" +
				'<td><span class="ex-label">' +
				(it.exchange === "SHSE" ? "上海" : "深圳") +
				"</span></td><td>" +
				typeCell +
				"</td>" +
				'<td class="act">' +
				(inPool ? '<span class="tag ok plain">已在池</span>' : "") +
				"</td></tr>";
		});
		html += "</tbody></table></div>";
		html +=
			'<div class="panel-foot">' +
			pagerHtml(k, s.loadedPage, s.total, 50, "cat", s.loadingCatalog) +
			'<span class="small muted" id="selinfo-' +
			k +
			'"></span><div class="spacer"></div>' +
			'<button id="addall-' +
			k +
			'"' +
			(s.total === 0 || s.loadingCatalog ? " disabled" : "") +
			' title="按当前搜索与筛选条件，把全部在市证券一次加入工作池">添加筛选结果全部（' +
			s.total +
			"）</button>" +
			'<button id="addsel-' +
			k +
			'" class="primary"' +
			(selCount === 0 ? " disabled" : "") +
			">添加已选（" +
			selCount +
			"）</button></div>";
		patch(el, html);
		if (s.resetCatScroll) {
			var sc = el.querySelector(".scroll");
			if (sc) sc.scrollTop = 0;
			s.resetCatScroll = false;
		}
		updateSelUi(s);
		bindCatalog(s);
	}

	function updateSelUi(s) {
		var k = s.kind,
			n = Object.keys(s.selected).length;
		var btn = $("addsel-" + k);
		if (btn) {
			btn.disabled = n === 0;
			btn.textContent = "添加已选（" + n + "）";
		}
		var info = $("selinfo-" + k);
		if (info)
			info.innerHTML = n
				? "已选 " +
					n +
					' 只，跨页保留 <button class="link" id="selclear-' +
					k +
					'">清除</button>'
				: "";
		var clr = $("selclear-" + k);
		if (clr)
			clr.onclick = function () {
				s.selected = {};
				renderCatalog(s);
			};
		var all = $("selall-" + k);
		if (all) {
			var boxes = Array.prototype.filter.call(
				document.querySelectorAll("#tab-" + k + " .cat-check"),
				function (c) {
					return !c.disabled;
				},
			);
			var on = boxes.filter(function (c) {
				return c.checked;
			}).length;
			all.checked = boxes.length > 0 && on === boxes.length;
			all.indeterminate = on > 0 && on < boxes.length;
			all.disabled = boxes.length === 0;
		}
	}

	function bindCatalog(s) {
		var k = s.kind;
		function setSel(c, on) {
			if (on)
				s.selected[c.dataset.key] = {
					exchange: c.dataset.ex,
					code: c.dataset.code,
				};
			else delete s.selected[c.dataset.key];
			var tr = c.closest("tr");
			if (tr) tr.classList.toggle("sel", on);
		}
		var selall = $("selall-" + k);
		if (selall)
			selall.onchange = function () {
				each("#tab-" + k + " .cat-check", function (c) {
					if (c.disabled) return;
					c.checked = selall.checked;
					setSel(c, selall.checked);
				});
				updateSelUi(s);
			};
		each("#tab-" + k + " .cat-check", function (c) {
			c.onchange = function () {
				setSel(c, c.checked);
				updateSelUi(s);
			};
		});
		each("#catbody-" + k + " tbody tr.clickable", function (tr) {
			tr.onclick = function (ev) {
				if (ev.target.closest("input,button,a")) return;
				var c = tr.querySelector(".cat-check");
				if (c && !c.disabled) c.click();
			};
		});
		$("addsel-" + k).onclick = function () {
			addSelected(s);
		};
		$("addall-" + k).onclick = function () {
			addAllFiltered(s);
		};
		var prev = $("cat-prev-" + k),
			next = $("cat-next-" + k);
		if (prev)
			prev.onclick = function () {
				s.page = s.loadedPage - 1;
				s.resetCatScroll = true;
				loadCatalog(s);
			};
		if (next)
			next.onclick = function () {
				s.page = s.loadedPage + 1;
				s.resetCatScroll = true;
				loadCatalog(s);
			};
	}

	function renderPool(s) {
		var k = s.kind;
		var el = $("poolp-" + k);
		if (!el) return;
		var cn = kindCn(k);
		var all = s.pool ? s.pool.members : [];
		var q = (s.poolQuery || "").trim().toUpperCase();
		var members = q
			? all.filter(function (m) {
					return (
						m.code.indexOf(q) === 0 ||
						String(m.name || "")
							.replace(/\s+/g, "")
							.toUpperCase()
							.indexOf(q.replace(/\s+/g, "")) >= 0
					);
				})
			: all;
		var psz = lim("pool_page_size", 100);
		var pages = Math.max(1, Math.ceil(members.length / psz));
		if (s.poolPage > pages) s.poolPage = pages;
		if (s.poolPage < 1) s.poolPage = 1;
		var pageRows = members.slice((s.poolPage - 1) * psz, s.poolPage * psz);
		var html =
			'<div class="panel-head"><h3><span class="ph-badge active">工作池</span>我的' +
			cn +
			'池<span class="meta">' +
			all.length +
			"/" +
			lim("max_pool_members", 6000) +
			'</span></h3><div class="spacer"></div>' +
			'<button id="import-' +
			k +
			'">导入名单</button><button id="tpl-' +
			k +
			'" class="ghost">下载模板</button></div>';
		html +=
			'<input type="file" id="file-' +
			k +
			'" accept=".txt,text/plain" class="hidden">';
		if (all.length > psz || s.poolQuery) {
			html +=
				'<div class="panel-tools"><label class="search"><input id="poolq-' +
				k +
				'" placeholder="在池中查找代码或名称" value="' +
				esc(s.poolQuery) +
				'" style="width:200px" autocomplete="off" aria-label="在池中查找"></label>' +
				'<span class="small muted">' +
				(q ? "匹配 " + members.length + " 只" : "共 " + all.length + " 只") +
				"</span></div>";
		}
		if (!s.pool) {
			html +=
				'<div class="panel-body scroll"><div class="empty-state">正在读取工作池…</div></div>';
		} else if (pageRows.length) {
			html +=
				'<div class="panel-body scroll table-wrap"><table><thead><tr><th class="chk"><input type="checkbox" id="poolselall-' +
				k +
				'" aria-label="全选本页成员"></th><th>代码</th><th>名称</th><th>类型</th><th class="act"></th></tr></thead><tbody>';
			pageRows.forEach(function (m) {
				var key = m.exchange + "." + m.code;
				var meta = findCatalogMeta(s, m);
				var mName = m.name || (meta ? meta.name : m.code);
				html +=
					'<tr class="clickable"><td class="chk"><input type="checkbox" class="pool-check" data-key="' +
					esc(key) +
					'" aria-label="选择 ' +
					esc(m.code) +
					'"></td><td class="code">' +
					esc(m.code) +
					"</td><td>" +
					esc(mName) +
					(m.status === "delisted"
						? ' <span class="tag na plain">已退市</span>'
						: "") +
					"</td><td>" +
					typeBadge(m.asset_type) +
					"</td>" +
					'<td class="act"><button class="link danger-link pool-rm" data-key="' +
					esc(key) +
					'">移除</button></td></tr>';
			});
			html += "</tbody></table></div>";
		} else if (all.length) {
			html +=
				'<div class="panel-body scroll"><div class="empty-state"><strong>没有匹配的成员</strong>换个代码或名称试试。</div></div>';
		} else {
			html +=
				'<div class="panel-body scroll"><div class="empty-state"><div class="ill"></div><strong>工作池为空</strong>从左侧目录勾选后点“添加已选”，或点“添加筛选结果全部”，或导入 TXT 名单（可先下载模板）。</div></div>';
		}
		html +=
			'<div class="panel-foot">' +
			(members.length > psz
				? pagerHtml(k, s.poolPage, members.length, psz, "pool", false)
				: '<span class="small muted" id="poolselinfo-' +
					k +
					'">' +
					(all.length ? "勾选后可批量移除" : "更改立即保存") +
					"</span>") +
			'<div class="spacer"></div>' +
			(all.length
				? '<button id="rinsel-' +
					k +
					'" disabled>移除已选</button><button id="clear-' +
					k +
					'" class="danger">清空</button>'
				: "") +
			"</div>";
		patch(el, html);
		bindPool(s);
	}

	function bindPool(s) {
		var k = s.kind;
		$("tpl-" + k).onclick = function () {
			downloadAuthed("/templates/" + k, k + "_pool.txt");
		};
		var pq = $("poolq-" + k);
		if (pq) {
			var pqTimer = null;
			pq.addEventListener("input", function () {
				clearTimeout(pqTimer);
				pqTimer = setTimeout(function () {
					s.poolQuery = pq.value;
					s.poolPage = 1;
					renderPool(s);
				}, 250);
			});
		}
		var pprev = $("pool-prev-" + k),
			pnext = $("pool-next-" + k);
		if (pprev)
			pprev.onclick = function () {
				s.poolPage--;
				renderPool(s);
			};
		if (pnext)
			pnext.onclick = function () {
				s.poolPage++;
				renderPool(s);
			};
		$("import-" + k).onclick = function () {
			$("file-" + k).click();
		};
		$("file-" + k).onchange = function () {
			var f = $("file-" + k).files[0];
			if (!f) return;
			f.arrayBuffer()
				.then(function (buf) {
					return api("/imports/preview?kind=" + k, {
						method: "POST",
						headers: { "Content-Type": "text/plain" },
						body: buf,
					});
				})
				.then(function (pv) {
					openImportModal(s, pv);
				})
				.catch(showErr)
				.finally(function () {
					$("file-" + k).value = "";
				});
		};
		function syncPoolSel() {
			var boxes = document.querySelectorAll("#tab-" + k + " .pool-check");
			var on = document.querySelectorAll(
				"#tab-" + k + " .pool-check:checked",
			).length;
			var rb = $("rinsel-" + k);
			if (rb) {
				rb.disabled = on === 0;
				rb.textContent = on ? "移除已选（" + on + "）" : "移除已选";
			}
			var psa = $("poolselall-" + k);
			if (psa) {
				psa.checked = boxes.length > 0 && on === boxes.length;
				psa.indeterminate = on > 0 && on < boxes.length;
			}
			each("#tab-" + k + " .pool-check", function (c) {
				var tr = c.closest("tr");
				if (tr) tr.classList.toggle("sel", c.checked);
			});
		}
		var clearBtn = $("clear-" + k);
		if (clearBtn)
			clearBtn.onclick = function () {
				if (!confirm("确认清空工作池？此操作立即保存。")) return;
				putMembers(s, []);
			};
		var rinsel = $("rinsel-" + k);
		if (rinsel)
			rinsel.onclick = function () {
				var rm = {};
				each("#tab-" + k + " .pool-check:checked", function (c) {
					rm[c.dataset.key] = true;
				});
				if (!Object.keys(rm).length) {
					toast("请先勾选要移除的成员", true);
					return;
				}
				putMembers(
					s,
					s.pool.members.filter(function (m) {
						return !rm[m.exchange + "." + m.code];
					}),
				);
			};
		var psa = $("poolselall-" + k);
		if (psa)
			psa.onchange = function () {
				each("#tab-" + k + " .pool-check", function (c) {
					c.checked = psa.checked;
				});
				syncPoolSel();
			};
		each("#tab-" + k + " .pool-check", function (c) {
			c.onchange = syncPoolSel;
		});
		each("#poolp-" + k + " tbody tr.clickable", function (tr) {
			tr.onclick = function (ev) {
				if (ev.target.closest("input,button,a")) return;
				var c = tr.querySelector(".pool-check");
				if (c) {
					c.checked = !c.checked;
					syncPoolSel();
				}
			};
		});
		each("#tab-" + k + " .pool-rm", function (b) {
			b.onclick = function () {
				putMembers(
					s,
					s.pool.members.filter(function (m) {
						return m.exchange + "." + m.code !== b.dataset.key;
					}),
				);
			};
		});
	}

	function findCatalogMeta(s, m) {
		for (var i = 0; i < s.items.length; i++) {
			if (s.items[i].exchange === m.exchange && s.items[i].code === m.code)
				return s.items[i];
		}
		return null;
	}
	function ruleNote(kind) {
		if (kind === "stock") {
			return (
				"<ol>" +
				"<li><b>基础</b>名称含 ST/退/* 不通过；价格 2–50 元；估算成交额（收盘价×成交量）≥5000 万元。</li>" +
				"<li><b>趋势</b>周线 EMA12&gt;EMA26（完整周，不含本周）；日线 EMA20&gt;EMA60；周/日趋势须加速。</li>" +
				"<li><b>回踩</b>现价距 EMA20 ±3% 内；近3日均量/前20日均量 &lt;0.80；距关键点 ≤5%。</li>" +
				"<li><b>风险</b>结构止损（近20日低点下方1%）距入场 2%–6%；盈亏比 ≥1.33。</li>" +
				"<li><b>说明</b>评分为脚本原始加权值，仅用于排序，不是成功概率。参考买入/止损/止盈仅为参考计划，不执行交易。</li></ol>"
			);
		}
		return (
			"<ol>" +
			"<li><b>基础</b>价格 0.20–160 元；目标日真实成交额 ≥3000 万元；20日日波动率 ≥0.4%（债券/货币类通常因此未命中）。</li>" +
			"<li><b>趋势</b>周线 EMA12&gt;EMA26 且加速（含截至目标日的本周部分周）；日线 EMA20&gt;EMA60 且加速。</li>" +
			"<li><b>回踩</b>回踩 EMA20 ±3%；近3日均量/前20日均量 &lt;0.80；脚本关键点距离 P/key-1 ≤5%（负值也通过）。</li>" +
			"<li><b>风险</b>脚本止损比率越界时钳制到 2%–6%（不因此淘汰）；盈亏比 ≥1.33。</li>" +
			"<li><b>说明</b>LOF 为兼容成员，沿用 ETF 算法，明确标记 LOF。参考计划不执行交易。</li></ol>"
		);
	}
	function pagerHtml(kind, page, total, size, prefix, busy) {
		var pages = Math.max(1, Math.ceil(total / size));
		return (
			'<div class="pager"><button id="' +
			prefix +
			"-prev-" +
			kind +
			'"' +
			(page <= 1 || busy ? " disabled" : "") +
			' aria-label="上一页">上一页</button>' +
			'<span class="pg">第 ' +
			page +
			" / " +
			pages +
			" 页</span>" +
			'<button id="' +
			prefix +
			"-next-" +
			kind +
			'"' +
			(page >= pages || busy ? " disabled" : "") +
			' aria-label="下一页">下一页</button></div>'
		);
	}

	function putMembers(s, members, onSuccess) {
		var body = {
			members: members.map(function (m) {
				return { exchange: m.exchange, code: m.code };
			}),
			expected_version: s.pool.version,
		};
		api("/pools/" + s.kind + "/members", { method: "PUT", json: body })
			.then(function (p) {
				s.pool = p;
				if (typeof onSuccess === "function") onSuccess();
				toast("已保存");
				renderScreener(s);
			})
			.catch(function (e) {
				if (e.status === 409) {
					toast(
						"池版本冲突：另一窗口已修改。你的选择已保留，请刷新后合并。",
						true,
					);
					api("/pools/" + s.kind)
						.then(function (p) {
							s.pool = p;
							renderScreener(s);
						})
						.catch(function () {});
				} else showErr(e);
			});
	}
	function addSelected(s) {
		var keys = Object.keys(s.selected);
		if (!keys.length) return;
		var have = poolKeys(s);
		var add = keys
			.filter(function (key) {
				return !have[key];
			})
			.map(function (key) {
				return s.selected[key];
			});
		if (!add.length) {
			s.selected = {};
			toast("所选证券均已在池中，无需重复添加");
			renderScreener(s);
			return;
		}
		var cap = lim("max_pool_members", 6000);
		if (s.pool.member_count + add.length > cap) {
			toast(
				"超过" +
					cap +
					"上限：还可添加 " +
					Math.max(0, cap - s.pool.member_count) +
					" 只，请减少选择",
				true,
			);
			return;
		}
		putMembers(s, s.pool.members.concat(add), function () {
			s.selected = {};
		});
	}
	function addAllFiltered(s) {
		var n = s.total;
		if (!n) return;
		var scope =
			(s.query ? "“" + s.query + "”" : "全部") +
			(s.exchange ? " · " + (s.exchange === "SHSE" ? "上海" : "深圳") : "") +
			(s.board ? " · " + (BOARD_CN[s.board] || s.board) : "") +
			(s.indexCode ? " · 指数成分" : "") +
			(s.hideRisk ? " · 不含 ST/退" : "");
		if (
			!confirm(
				"将当前筛选（" +
					scope +
					"）下约 " +
					n +
					" 只在市证券加入" +
					kindCn(s.kind) +
					"工作池，已在池中的自动跳过。确认？",
			)
		)
			return;
		var btn = $("addall-" + s.kind);
		if (btn) btn.disabled = true;
		api("/pools/" + s.kind + "/add-filtered", {
			method: "POST",
			json: {
				expected_version: s.pool.version,
				query: s.query,
				exchange: s.exchange,
				board: s.board,
				include_lof: s.includeLof,
				hide_risk: s.hideRisk,
				index_code: s.indexCode,
			},
		})
			.then(function (p) {
				s.pool = p;
				s.poolPage = 1;
				toast("已加入 " + p.added + " 只");
				renderScreener(s);
			})
			.catch(function (e) {
				if (btn) btn.disabled = false;
				showErr(e);
				if (e.status === 409)
					api("/pools/" + s.kind)
						.then(function (p) {
							s.pool = p;
							renderScreener(s);
						})
						.catch(function () {});
			});
	}
	function downloadAuthed(path, filename) {
		fetch(API + path, { credentials: "same-origin" })
			.then(function (r) {
				if (!r.ok) throw { detail: "下载失败（" + r.status + "）" };
				return r.blob();
			})
			.then(function (blob) {
				var a = document.createElement("a");
				a.href = URL.createObjectURL(blob);
				a.download = filename;
				a.click();
				setTimeout(function () {
					URL.revokeObjectURL(a.href);
				}, 5000);
			})
			.catch(showErr);
	}

	// ---------------- 弹窗 / 抽屉 ----------------
	var modalTimer = null,
		drawerTimer = null;
	function setModal(html) {
		clearTimeout(modalTimer);
		$("modal-root").innerHTML = html;
		var first = $("modal-root").querySelector(
			"input:not([type=checkbox]):not([type=file]),select",
		);
		if (first)
			setTimeout(function () {
				try {
					first.focus({ preventScroll: true });
				} catch (e) {
					first.focus();
				}
			}, 30);
		var mask = $("modal-root").querySelector(".modal-mask");
		if (mask)
			mask.addEventListener("mousedown", function (ev) {
				if (ev.target === mask) closeModal();
			});
	}
	function closeModal(now) {
		var root = $("modal-root");
		clearTimeout(modalTimer);
		if (now === true || !root.innerHTML) {
			root.innerHTML = "";
			return;
		}
		each(
			".modal-mask, .modal",
			function (x) {
				x.classList.add("closing");
			},
			root,
		);
		modalTimer = setTimeout(function () {
			root.innerHTML = "";
		}, 140);
	}
	function setDrawer(html) {
		clearTimeout(drawerTimer);
		$("drawer-root").innerHTML = html;
	}
	function closeDrawer(now) {
		var root = $("drawer-root");
		clearTimeout(drawerTimer);
		if (now === true || !root.innerHTML) {
			root.innerHTML = "";
			return;
		}
		var d = root.querySelector(".drawer"),
			m = root.querySelector(".drawer-mask");
		if (d) d.classList.add("closing");
		if (m) m.classList.add("closing");
		drawerTimer = setTimeout(function () {
			root.innerHTML = "";
		}, 180);
	}

	// ---------------- 导入预览 ----------------
	function openImportModal(s, pv) {
		var groupCn = {
			addable: "可添加",
			in_pool: "池中已有",
			dup_in_file: "文件内重复",
			format_error: "格式错误",
			unverified: "暂无法核验（核验服务不可用）",
			not_found: "未找到",
			type_mismatch: "类型/交易所不符",
			delisted: "已退市",
		};
		var chipCls = {
			addable: "ok",
			unverified: "warn",
			format_error: "fail",
			not_found: "fail",
			type_mismatch: "fail",
			delisted: "fail",
		};
		var chipCn = { unverified: "暂无法核验" };
		var addableList = pv.groups.addable || [];
		var selectAllOnly = Boolean(pv.select_all_only);
		var addableTotal = (pv.counts && pv.counts.addable) || addableList.length;
		var html =
			'<div class="modal-mask"><div class="modal" role="dialog" aria-modal="true" aria-labelledby="pv-title">';
		html +=
			'<div class="modal-head"><h2 id="pv-title">导入预览 · ' +
			kindCn(s.kind) +
			"</h2>" +
			'<p>文件摘要 <span class="code">' +
			esc(pv.file_hash.slice(0, 12)) +
			"…</span> · 目录版本 " +
			esc(pv.catalog_version) +
			" · 预览 15 分钟内有效。确认前不改变任何池成员。</p></div>";
		html += '<div class="modal-body"><div class="summary-strip">';
		Object.keys(groupCn).forEach(function (g) {
			var n = (pv.counts && pv.counts[g]) || (pv.groups[g] || []).length;
			if (n)
				html +=
					'<span class="chip ' +
					(chipCls[g] || "") +
					'">' +
					(chipCn[g] || groupCn[g]) +
					" <b>" +
					n +
					"</b></span>";
		});
		html += "</div>";
		if ((pv.groups.unverified || []).length) {
			html +=
				'<div class="banner warn" style="margin-bottom:12px">有 ' +
				pv.groups.unverified.length +
				" 项因证券核验服务暂不可用未能确认身份（非未找到），请稍后重试。</div>";
		}
		Object.keys(groupCn).forEach(function (g) {
			var items = pv.groups[g] || [];
			if (!items.length) return;
			html +=
				'<details class="group-block"' +
				(g === "addable" || g === "unverified" ? " open" : "") +
				"><summary>" +
				groupCn[g] +
				"（" +
				((pv.counts && pv.counts[g]) || items.length) +
				"）" +
				(pv.truncated && pv.truncated[g]
					? "· 仅显示前 " + items.length + " 行"
					: "") +
				'</summary><div class="items"><table><thead><tr>' +
				(g === "addable" && !selectAllOnly
					? '<th class="chk"><input type="checkbox" id="pv-all" checked aria-label="全选可添加项"></th>'
					: "") +
				'<th class="num">行号</th><th>原文</th><th>代码</th><th>名称</th><th>说明</th></tr></thead><tbody>';
			items.forEach(function (it, i) {
				html +=
					"<tr>" +
					(g === "addable" && !selectAllOnly
						? '<td class="chk"><input type="checkbox" class="pv-check" data-i="' +
							i +
							'" checked></td>'
						: "") +
					'<td class="num">' +
					it.line +
					"</td><td>" +
					esc(it.raw) +
					'</td><td class="code">' +
					esc(it.code || "") +
					"</td><td>" +
					esc(it.name || "") +
					'</td><td class="muted">' +
					esc(it.reason || "") +
					"</td></tr>";
			});
			html += "</tbody></table></div></details>";
		});
		html +=
			'</div><div class="foot"><span class="small muted" id="pv-count"></span><div class="spacer"></div><button id="pv-cancel">取消</button><button id="pv-confirm" class="primary"' +
			(addableTotal === 0 ? " disabled" : "") +
			">" +
			(selectAllOnly ? "确认添加全部 " + addableTotal + " 项" : "确认添加") +
			"</button></div></div></div>";
		setModal(html);
		function syncCount() {
			if (selectAllOnly) {
				$("pv-count").textContent =
					"可添加项共 " + addableTotal + " 项，将全部加入（数量较多，不逐行勾选）";
				return;
			}
			var n = document.querySelectorAll(".pv-check:checked").length;
			$("pv-count").textContent = addableList.length
				? "已勾选 " + n + " / " + addableList.length + " 项"
				: "没有可添加的项目";
			var all = $("pv-all");
			if (all) {
				all.checked = n === addableList.length;
				all.indeterminate = n > 0 && n < addableList.length;
			}
		}
		syncCount();
		var all = $("pv-all");
		if (all)
			all.onchange = function () {
				each(".pv-check", function (c) {
					c.checked = all.checked;
				});
				syncCount();
			};
		each(".pv-check", function (c) {
			c.onchange = syncCount;
		});
		$("pv-cancel").onclick = closeModal;
		$("pv-confirm").onclick = function () {
			var selected = [];
			each(".pv-check:checked", function (c) {
				var it = addableList[Number(c.dataset.i)];
				selected.push({ exchange: it.exchange, code: it.code });
			});
			if (!selected.length && !selectAllOnly) {
				toast("请至少勾选一个可添加项", true);
				return;
			}
			var btn = $("pv-confirm");
			btn.disabled = true;
			api("/imports/" + pv.preview_id + "/confirm", {
				method: "POST",
				json: {
					selected: selectAllOnly ? [] : selected,
					select_all: selectAllOnly,
					target: "work",
					expected_version: s.pool.version,
				},
			})
				.then(function (p) {
					s.pool = p;
					closeModal();
					toast("已保存");
					renderScreener(s);
				})
				.catch(function (e) {
					btn.disabled = false;
					showErr(e);
					if (e.status === 409) {
						closeModal();
						api("/pools/" + s.kind).then(function (p) {
							s.pool = p;
							renderScreener(s);
						});
					}
				});
		};
	}

	// ---------------- 发起运行（筛选页只负责组池与发起） ----------------
	function newRequestKey() {
		return crypto.randomUUID
			? crypto.randomUUID()
			: String(Date.now()) + Math.random();
	}
	function startRun(kind, poolRef) {
		var s = state.screener[kind];
		var btn = $("run-" + kind);
		if (btn) btn.disabled = true;
		api("/runs", {
			method: "POST",
			json: { pool: poolRef, request_key: newRequestKey() },
		})
			.then(function (r) {
				if (poolRef.indexOf("work:") === 0) s.run = r.run;
				toast(
					r.reused
						? "已有相同运行，复用运行 #" + r.run.id
						: "已入队，运行 #" + r.run.id,
				);
				openRun(r.run.id, r.run);
				startPoll();
				refreshUsage();
			})
			.catch(function (e) {
				showErr(e);
				if (e && e.status === 403) refreshUsage();
				if (btn) btn.disabled = false;
				if (state.tab === kind) renderRunbar(s);
			});
	}
	function startPoll() {
		stopPoll();
		state.pollTimer = setInterval(pollTick, 3000);
	}
	function stopPoll() {
		if (state.pollTimer) {
			clearInterval(state.pollTimer);
			state.pollTimer = null;
		}
	}
	function pollTick() {
		if (document.hidden) return;
		var any = false;
		var v = state.rv;
		["stock", "etf"].forEach(function (k) {
			var s = state.screener[k];
			if (s.run && isActive(s.run)) {
				any = true;
				if (v.run && v.run.id === s.run.id) return;
				api("/runs/" + s.run.id)
					.then(function (run) {
						s.run = run;
						if (state.tab === k) renderRunbar(s);
					})
					.catch(function () {});
			}
		});
		if (v.runId && v.run && isActive(v.run)) {
			any = true;
			var id = v.runId;
			api("/runs/" + id)
				.then(function (run) {
					if (v.runId !== id) return;
					v.run = run;
					["stock", "etf"].forEach(function (k) {
						var s = state.screener[k];
						if (s.run && s.run.id === run.id) {
							s.run = run;
							if (state.tab === k) renderRunbar(s);
						}
					});
					if (!isActive(run)) autoTab();
					if (state.tab === "history") {
						renderRvHead();
						var nowMs = Date.now();
						if (
							!isActive(run) ||
							!v.diagAt ||
							nowMs - v.diagAt >= lim("diag_poll_seconds", 15) * 1000
						) {
							v.diagAt = nowMs;
							loadDiag();
							loadRunResults();
							if (!isActive(run)) loadCompare();
						}
					}
				})
				.catch(function () {});
		}
		var h = state.history;
		if (
			state.tab === "history" &&
			!v.runId &&
			h.items.some(function (r) {
				return isActive(r);
			})
		) {
			any = true;
			loadHistory();
		}
		if (!any) stopPoll();
	}

	function loadDataDay(force) {
		var now = Date.now();
		if (!force && state.dataDayAt && now - state.dataDayAt < 60000) return;
		state.dataDayAt = now;
		api("/data-day")
			.then(function (dd) {
				state.dataDay = dd;
				["stock", "etf"].forEach(function (k) {
					if (state.tab === k) renderRunbar(state.screener[k]);
				});
			})
			.catch(function () {
				state.dataDayAt = 0;
			});
	}
	function dataDayHtml() {
		var dd = state.dataDay;
		var rule =
			'<span class="dd-rule">交易日 18:00 前使用上一交易日数据，18:00 起使用当日数据</span>';
		if (!dd) return '<span class="muted">正在确认本次使用的数据日…</span>' + rule;
		if (!dd.d_date)
			return '<span class="warn-text">交易日历暂不可用，暂无法确定数据日</span>' + rule;
		return (
			'<span class="dd-main">立即筛选将使用 <b>' +
			esc(dd.d_date) +
			"</b>（" +
			weekdayOf(dd.d_date) +
			"）收盘数据</span>" +
			rule
		);
	}

	function renderRunbar(s) {
		var k = s.kind;
		var el = $("rb-" + k);
		if (!el) return;
		var n = s.pool ? s.pool.member_count : 0;
		var run = s.run;
		var html = '<div class="runbar" role="region" aria-label="筛选运行">';
		html +=
			'<div class="rb-pool"><div class="rb-label">' +
			kindCn(k) +
			'工作池</div><div class="rb-big">' +
			n +
			"<small>/" +
			lim("max_pool_members", 6000) +
			"</small></div>" +
			'<div class="cap' +
			(n >= lim("max_pool_members", 6000) ? " full" : "") +
			'"><i style="width:' +
			(n > 0
				? Math.max(2, Math.min(100, (n * 100) / lim("max_pool_members", 6000)))
				: 0) +
			'%"></i></div></div>';
		html += '<div class="rb-status">';
		if (!run) {
			html +=
				'<div class="line1"><span class="run-id">尚未发起筛选</span></div>' +
				'<div class="line2 muted">' +
				(n
					? "点击“立即筛选”计算当前 " + n + " 只成员，结果在“筛选结果”页查看。"
					: "先在下方把证券加入工作池，再发起筛选。") +
				"</div>";
		} else {
			var active = isActive(run);
			html +=
				'<div class="line1"><span class="rb-label">最近一次</span><span class="run-id">运行 #' +
				run.id +
				"</span>" +
				'<span class="rb-state"><span class="sr-label">状态：</span>' +
				statusTag(run.status) +
				"</span>" +
				(run.status === "running"
					? '<span class="small code">' +
						run.progress_done +
						"/" +
						run.total_count +
						"</span>"
					: "") +
				(!active && run.finished_at
					? '<span class="small muted">完成于 ' +
						esc(dt16(run.finished_at)) +
						"</span>"
					: "") +
				"</div>";
			html +=
				'<div class="line2">数据截至 <b>' +
				esc(run.d_date) +
				"</b> 收盘" +
				(!active
					? ' · <span class="rb-metric ok">命中 <b>' +
						run.matched_count +
						'</b></span> · <span class="rb-metric fail">未命中 <b>' +
						run.unmatched_count +
						'</b></span> · <span class="rb-metric warn">暂无法判断 <b>' +
						run.unavailable_count +
						"</b></span>"
					: "") +
				' <button class="link" id="goto-res-' +
				k +
				'">' +
				(active ? "查看进度" : "查看结果") +
				"</button></div>";
			if (active) {
				var pct = run.total_count
					? Math.round((run.progress_done * 100) / run.total_count)
					: 0;
				html +=
					'<div class="progress ' +
					(run.status === "queued" ? "indeterminate" : "running") +
					'" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' +
					pct +
					'"><i style="width:' +
					pct +
					'%"></i></div>';
			}
		}
		html += '<div class="dd-line" id="dd-' + k + '">' + dataDayHtml() + "</div>";
		html += "</div>";
		html += '<div class="rb-actions">';
		html +=
			'<button id="savetask-' +
			k +
			'"' +
			(n === 0 ? " disabled" : "") +
			">保存为定时任务</button>";
		html +=
			'<button id="run-' +
			k +
			'" class="primary"' +
			(n === 0 ? " disabled" : "") +
			">立即筛选</button>";
		html += "</div></div>";
		patch(el, html);
		$("run-" + k).onclick = function () {
			startRun(k, "work:" + k);
		};
		$("savetask-" + k).onclick = function () {
			openTaskCreateModal(s);
		};
		var go = $("goto-res-" + k);
		if (go)
			go.onclick = function () {
				openRun(s.run.id, s.run);
			};
	}

	// ---------------- 单次运行结果页 ----------------
	function newRunView() {
		return {
			runId: null,
			run: null,
			diag: null,
			tab: "matched",
			tabTouched: false,
			ruleId: "",
			failedRule: "",
			reason: "",
			filterLabel: "",
			maxFail: "",
			sort: "",
			order: "desc",
			cmp: null,
			cmpTab: "new_matched",
			page: 1,
			data: null,
			loading: false,
			seq: 0,
			dseq: 0,
			builtFor: null,
		};
	}
	function openRun(id, run, noPush) {
		id = Number(id);
		var v = state.rv;
		if (v.runId !== id) {
			state.rv = v = newRunView();
			v.runId = id;
			v.run = run && run.id === id ? run : null;
		}
		if (!noPush && location.hash !== "#run-" + id)
			history.pushState(null, "", "#run-" + id);
		switchTab("history");
	}
	function closeRun(noPush) {
		state.rv = newRunView();
		if (!noPush && location.hash)
			history.pushState(null, "", location.pathname + location.search);
		switchTab("history");
	}
	window.addEventListener("popstate", function () {
		if (!state.session) return;
		var m = /^#run-(\d+)$/.exec(location.hash);
		if (m) openRun(Number(m[1]), null, true);
		else if (state.rv.runId) closeRun(true);
	});
	function autoTab() {
		var v = state.rv,
			run = v.run;
		if (!run || v.tabTouched || isActive(run) || v.tab !== "matched") return;
		if (run.matched_count === 0) {
			if (run.unmatched_count > 0) v.tab = "unmatched";
			else if (run.unavailable_count > 0) v.tab = "unavailable";
		}
	}

	function loadRunView() {
		var v = state.rv,
			id = v.runId;
		renderRunView();
		api("/runs/" + id)
			.then(function (run) {
				if (v !== state.rv) return;
				v.run = run;
				autoTab();
				renderRunView();
				loadDiag();
				loadCompare();
				loadRunResults();
				if (isActive(run)) startPoll();
			})
			.catch(function (e) {
				if (v !== state.rv) return;
				showErr(e);
				if (e.status === 404) closeRun();
			});
	}
	function loadDiag() {
		var v = state.rv,
			seq = ++v.dseq;
		api("/runs/" + v.runId + "/diagnosis")
			.then(function (d) {
				if (v !== state.rv || seq !== v.dseq) return;
				v.diag = d;
				renderRvHead();
				renderRvDiag();
			})
			.catch(function () {});
	}
	function loadCompare() {
		var v = state.rv,
			id = v.runId;
		api("/runs/" + id + "/compare")
			.then(function (c) {
				if (v !== state.rv) return;
				v.cmp = c;
				renderRvCompare();
			})
			.catch(function () {});
	}
	function loadRunResults() {
		var v = state.rv,
			seq = ++v.seq;
		v.loading = true;
		var body = document.querySelector("#rv-table .panel-body");
		if (body) body.classList.add("loading");
		var q =
			"/runs/" +
			v.runId +
			"/results?outcome=" +
			encodeURIComponent(v.tab) +
			"&rule_id=" +
			encodeURIComponent(v.ruleId) +
			"&failed_rule=" +
			encodeURIComponent(v.failedRule) +
			"&reason=" +
			encodeURIComponent(v.reason) +
			(v.maxFail !== "" ? "&max_fail=" + v.maxFail : "") +
			(v.sort ? "&sort=" + v.sort + "&order=" + v.order : "") +
			"&page=" +
			v.page +
			"&page_size=50";
		api(q)
			.then(function (r) {
				if (v !== state.rv || seq !== v.seq) return;
				v.data = r;
				v.loading = false;
				renderRvTable();
			})
			.catch(function () {
				if (v !== state.rv || seq !== v.seq) return;
				v.loading = false;
				renderRvTable();
			});
	}
	function setResultFilter(tab, f) {
		var v = state.rv;
		if (v.tab !== tab) {
			v.sort = "";
			v.maxFail = "";
		}
		v.tab = tab;
		v.tabTouched = true;
		v.ruleId = (f && f.rule_id) || "";
		v.failedRule = (f && f.failed_rule) || "";
		v.reason = (f && f.reason) || "";
		v.maxFail = f && f.max_fail != null ? String(f.max_fail) : "";
		v.filterLabel = (f && f.label) || "";
		v.page = 1;
		v.data = null;
		renderRvHead();
		renderRvDiag();
		renderRvTable();
		loadRunResults();
		var t = $("rv-table");
		if (t && f) t.scrollIntoView({ behavior: "smooth", block: "start" });
	}

	function renderRunView() {
		var v = state.rv;
		var sec = $("tab-history");
		if (v.builtFor !== v.runId) {
			v.builtFor = v.runId;
			sec.innerHTML =
				'<div class="crumbs"><button class="link" id="rv-back">‹ 全部筛选结果</button><span class="faint">/</span><span>运行 #' +
				v.runId +
				"</span></div>" +
				'<div id="rv-head"></div><div id="rv-cmp"></div><div id="rv-diag"></div><div id="rv-table"></div>';
			$("rv-back").onclick = function () {
				closeRun();
			};
		}
		renderRvHead();
		renderRvCompare();
		renderRvDiag();
		renderRvTable();
	}
	var ORIGIN_CN = { manual: "手动", scheduled: "定时", retry: "补跑" };
	function renderRvHead() {
		var v = state.rv,
			run = v.run,
			el = $("rv-head");
		if (!el) return;
		if (!run) {
			patch(
				el,
				'<div class="page-head"><div><h2>运行 #' +
					v.runId +
					'</h2><div class="sub">正在读取…</div></div></div>',
			);
			return;
		}
		var active = isActive(run);
		var total = run.total_count || 0;
		var html =
			'<div class="page-head"><div><div class="page-eyebrow">04 / SCREENING RUN TEAR-SHEET</div><h2>运行 #' +
			run.id +
			(run.attempt_no > 1 ? "<small>补跑第" + run.attempt_no + "轮</small>" : "") +
			" " +
			statusTag(run.status) +
			"</h2>" +
			'<div class="sub">' +
			(run.kind === "etf" ? "ETF" : "股票") +
			" · " +
			(run.rerun_of
				? "补取 · 源运行 #" + run.rerun_of
				: esc(ORIGIN_CN[run.origin] || run.origin)) +
			(run.pool_name ? " · " + esc(run.pool_name) : " · 工作池") +
			" · 数据截至 <b>" +
			esc(run.d_date) +
			"</b> 收盘 · 发起 " +
			esc(dt16(run.created_at)) +
			(run.finished_at ? " · 完成 " + esc(dt16(run.finished_at)) : "") +
			"</div></div>" +
			'<div class="spacer"></div>' +
			(active
				? '<button id="rv-cancel" class="danger">取消运行</button>'
				: v.diag && v.diag.recoverable_count > 0
					? '<button id="rv-rerun" title="用本次运行冻结的成员重新取数，仅含可恢复的暂无法判断项，生成新的运行，不覆盖本报告">补取暂无法判断项（' +
						v.diag.recoverable_count +
						"）</button>"
					: "") +
			'<button id="export-run"' +
			(active ? " disabled" : "") +
			">导出结果 CSV</button></div>";
		html += '<div class="panel rv-summary">';
		if (active) {
			var pct = total ? Math.round((run.progress_done * 100) / total) : 0;
			html +=
				'<div class="rv-progress"><div class="small">' +
				(run.status === "queued"
					? "排队中，等待前序运行完成"
					: "正在分析 " + run.progress_done + " / " + total) +
				'</div><div class="progress ' +
				(run.status === "queued" ? "indeterminate" : "running") +
				'"><i style="width:' +
				pct +
				'%"></i></div></div>';
		}
		var seg = [
			["matched", "命中", run.matched_count, "ok", "通过全部四道门禁"],
			["unmatched", "未命中", run.unmatched_count, "fail", "被至少一项规则拦截"],
			["unavailable", "暂无法判断", run.unavailable_count, "warn", "数据未到或历史不足"],
		];
		html += '<div class="rv-kpis">';
		seg.forEach(function (t) {
			var pctVal = total ? Math.round((t[2] * 100) / total) + "%" : "0%";
			var isCur = v.tab === t[0];
			html +=
				'<button type="button" class="kpi-card ' +
				t[3] +
				(isCur ? " active" : "") +
				'" data-kpi-tab="' +
				t[0] +
				'">' +
				'<div class="kpi-top"><span class="kpi-label">' +
				t[1] +
				'</span><span class="kpi-pct">' +
				pctVal +
				"</span></div>" +
				'<div class="kpi-num">' +
				t[2] +
				"</div>" +
				'<div class="kpi-desc">' +
				t[4] +
				"</div></button>";
		});
		html +=
			'<div class="kpi-card total">' +
			'<div class="kpi-top"><span class="kpi-label">池快照总计</span><span class="kpi-pct">' +
			(run.kind === "etf" ? "ETF/LOF" : "A股") +
			"</span></div>" +
			'<div class="kpi-num">' +
			total +
			"</div>" +
			'<div class="kpi-desc">截至 ' +
			esc(run.d_date || "—") +
			" 收盘</div></div>";
		html += "</div>";

		html += '<div class="comp-bar" aria-hidden="true">';
		seg.forEach(function (t) {
			if (t[2] > 0 && total)
				html +=
					'<i class="' + t[3] + '" style="flex:' + t[2] + '"></i>';
		});
		if (active && total > run.progress_done)
			html +=
				'<i class="na" style="flex:' + (total - run.progress_done) + '"></i>';
		html += '</div><div class="comp-legend">';
		seg.forEach(function (t) {
			html +=
				'<span class="lg ' +
				t[3] +
				'"><i></i>' +
				t[1] +
				" <b>" +
				t[2] +
				"</b>" +
				(total
					? '<span class="faint">' +
						Math.round((t[2] * 100) / total) +
						"%</span>"
					: "") +
				"</span>";
		});
		html += '<span class="lg-total">共 <b>' + total + "</b> 只</span></div>";
		if (run.business_reason)
			html += '<div class="reason-line">' + esc(run.business_reason) + "</div>";
		if (
			run.status === "completed" &&
			run.matched_count === 0 &&
			run.unavailable_count === 0
		)
			html +=
				'<div class="banner" style="margin-top:12px">本次无符合条件的标的。</div>';
		else if (
			!active &&
			run.matched_count === 0 &&
			run.unavailable_count > 0 &&
			run.unmatched_count + run.unavailable_count === total
		)
			html +=
				'<div class="banner warn" style="margin-top:12px">已完成部分未发现命中，另有 ' +
				run.unavailable_count +
				" 只暂无法判断。</div>";
		html += "</div>";
		patch(el, html);
		each("#rv-head .kpi-card[data-kpi-tab]", function (btn) {
			btn.onclick = function () {
				var targetTab = btn.dataset.kpiTab;
				if (v.tab === targetTab && !v.filterLabel && !v.reason) return;
				setResultFilter(targetTab, null);
			};
		});
		var exp = $("export-run");
		if (exp)
			exp.onclick = function () {
				downloadAuthed(
					"/runs/" + run.id + "/export",
					"livermore_run_" + run.id + ".csv",
				);
			};
		var rerun = $("rv-rerun");
		if (rerun)
			rerun.onclick = function () {
				rerun.disabled = true;
				api("/runs/" + run.id + "/rerun", {
					method: "POST",
					json: { request_key: newRequestKey() },
				})
					.then(function (r) {
						toast(
							r.reused
								? "已有进行中的补取，运行 #" + r.run.id
								: "已入队补取，运行 #" + r.run.id,
						);
						openRun(r.run.id, r.run);
						startPoll();
						refreshUsage();
					})
					.catch(function (e) {
						rerun.disabled = false;
						showErr(e);
						if (e && e.status === 403) refreshUsage();
					});
			};
		var cancel = $("rv-cancel");
		if (cancel)
			cancel.onclick = function () {
				cancel.disabled = true;
				api("/runs/" + run.id + "/cancel", { method: "POST" })
					.then(function (run2) {
						v.run = run2;
						renderRvHead();
						loadDiag();
						loadRunResults();
					})
					.catch(function (e) {
						cancel.disabled = false;
						showErr(e);
					});
			};
	}

	function renderRvCompare() {
		var v = state.rv,
			c = v.cmp,
			el = $("rv-cmp");
		if (!el) return;
		if (!c) {
			patch(el, "");
			return;
		}
		if (!c.baseline) {
			patch(
				el,
				c.reason
					? '<div class="cmp-note small muted">与上一次对比：' + esc(c.reason) + "</div>"
					: "",
			);
			return;
		}
		var n = c.counts,
			dec = priceDec(v.run && v.run.kind, "stock");
		var tabs = [
			["new_matched", "新增命中", n.new_matched, "hit"],
			["dropped", "掉出命中", n.dropped, "miss"],
			["kept", "持续命中", n.kept, "keep"],
		];
		var html =
			'<div class="panel cmp-panel"><div class="panel-head"><h3><span class="ph-badge">与上次对比</span>基线运行 #' +
			c.baseline.run_id +
			"（数据日 " +
			esc(c.baseline.d_date) +
			"，命中 " +
			c.baseline.matched_count +
			'）</h3></div><div class="cmp-tabs" role="tablist">';
		tabs.forEach(function (t) {
			html +=
				'<button class="cmp-tab ' +
				t[3] +
				(v.cmpTab === t[0] ? " active" : "") +
				'" role="tab" aria-selected="' +
				(v.cmpTab === t[0]) +
				'" data-cmp="' +
				t[0] +
				'">' +
				t[1] +
				" <b>" +
				t[2] +
				"</b></button>";
		});
		html += "</div>";
		var items = c.items[v.cmpTab] || [];
		html += '<div class="cmp-list">';
		if (!items.length) html += '<span class="faint small">无</span>';
		items.forEach(function (it) {
			html +=
				'<span class="cmp-chip"><span class="code">' +
				esc(it.code) +
				"</span> " +
				esc(it.name) +
				"</span>";
		});
		if (n[v.cmpTab] > items.length)
			html += '<span class="faint small">… 另 ' + (n[v.cmpTab] - items.length) + " 只</span>";
		html += "</div>";
		var extra = [];
		if (n.new_member_matched)
			extra.push("新加入成员中命中 " + n.new_member_matched + " 只（不计入新增命中）");
		if (n.baseline_unavailable_matched)
			extra.push("上次暂无法判断、本次命中 " + n.baseline_unavailable_matched + " 只");
		if (n.dropped_now_unavailable)
			extra.push("上次命中、本次暂无法判断 " + n.dropped_now_unavailable + " 只");
		if (n.removed_members) extra.push("已移出池 " + n.removed_members + " 只");
		if (extra.length) html += '<div class="cmp-extra small muted">' + extra.join("；") + "</div>";
		html += "</div>";
		patch(el, html);
		each("#rv-cmp .cmp-tab", function (b) {
			b.onclick = function () {
				v.cmpTab = b.dataset.cmp;
				renderRvCompare();
			};
		});
	}

	function renderRvDiag() {
		var v = state.rv,
			d = v.diag,
			el = $("rv-diag");
		if (!el) return;
		if (!d || (!d.unmatched && !(d.unavailable || []).length)) {
			patch(el, "");
			return;
		}
		var maxFF = 1;
		d.funnel.forEach(function (f) {
			if (f.first_fail > maxFF) maxFF = f.first_fail;
		});
		var evalTotal = Math.max(1, d.evaluated || 1);
		var html =
			'<div class="panel"><div class="panel-head"><h3><span class="ph-badge">漏斗诊断</span>未通过根因<span class="meta">按原脚本判定顺序逐条核对。“首个卡住”只计每只证券第一个没通过的规则，合计等于未命中数；“该项不通过”不论顺序。</span></h3></div>';
		if (d.evaluated) {
			html +=
				'<div class="funnel" role="table"><div class="f-row f-headrow" role="row"><span>规则</span><span>首个卡住</span><span class="num">该项不通过</span><span class="num">依次通过后剩余</span></div>';
			html +=
				'<div class="f-row f-start" role="row"><span class="f-label">参与判定</span><span class="f-bar"></span><span></span><span class="num f-rem"><span class="rem-track" aria-hidden="true"><i style="width:100%"></i></span><b>' +
				d.evaluated +
				"</b></span></div>";
			var zeroRows = d.funnel.filter(function (f) {
				return !f.first_fail && !f.any_fail;
			}).length;
			var showZero = Boolean(v.showZeroRules);
			if (zeroRows > 0)
				html +=
					'<div class="f-zero-toggle"><button class="link" id="f-zero-btn">' +
					(showZero ? "收起无淘汰规则" : "另有 " + zeroRows + " 项规则无淘汰，点击展开") +
					"</button></div>";
			d.funnel.forEach(function (f, idx) {
				if (!showZero && !f.first_fail && !f.any_fail) return;
				var onFirst = v.tab === "unmatched" && v.ruleId === f.rule_id;
				var onAny = v.tab === "unmatched" && v.failedRule === f.rule_id;
				var stepNo = (idx + 1 < 10 ? "0" : "") + (idx + 1);
				var remPct = Math.max(0, Math.min(100, Math.round((f.remaining * 100) / evalTotal)));
				html +=
					'<div class="f-row' +
					(f.first_fail ? "" : " quiet") +
					(onFirst || onAny ? " on" : "") +
					'" role="row"><span class="f-label"><i class="f-step" aria-hidden="true">' +
					stepNo +
					"</i>" +
					esc(f.label) +
					"</span>" +
					'<span class="f-bar">' +
					(f.first_fail
						? '<button class="f-hit" data-first="' +
							esc(f.rule_id) +
							'" data-label="' +
							esc(f.label) +
							'" title="查看首个卡在此项的证券"><span class="f-track"><i style="width:' +
							Math.max(6, (f.first_fail * 100) / maxFF) +
							'%"></i></span><b>' +
							f.first_fail +
							"</b></button>"
						: '<span class="f-zero"><span class="f-track empty" aria-hidden="true"></span><span class="faint small">0</span></span>') +
					"</span>" +
					'<span class="num">' +
					(f.any_fail
						? '<button class="link f-any" data-any="' +
							esc(f.rule_id) +
							'" data-label="' +
							esc(f.label) +
							'" title="查看此项不通过的全部证券">' +
							f.any_fail +
							"</button>"
						: '<span class="faint">0</span>') +
					"</span>" +
					'<span class="num f-rem"><span class="rem-track" aria-hidden="true"><i style="width:' +
					remPct +
					'%"></i></span>' +
					f.remaining +
					"</span></div>";
			});
			var matchedPct = Math.max(0, Math.min(100, Math.round(((d.matched || 0) * 100) / evalTotal)));
			html +=
				'<div class="f-row f-end" role="row"><span class="f-label">全部通过（命中）</span><span class="f-bar"></span><span></span><span class="num f-rem"><span class="rem-track" aria-hidden="true"><i style="width:' +
				matchedPct +
				'%"></i></span><b>' +
				d.matched +
				"</b></span></div></div>";
		}
		if ((d.unavailable || []).length) {
			html +=
				'<div class="ua-strip"><span class="ua-k">暂无法判断</span>' +
				d.unavailable
					.map(function (u) {
						return (
							'<button class="ua-chip" data-ua-rule="' +
							esc(u.rule_id) +
							'" data-ua-reason="' +
							esc(u.reason || "") +
							'" data-label="' +
							esc(u.label) +
							'">' +
							esc(u.label) +
							" <b>" +
							u.count +
							"</b></button>"
						);
					})
					.join("") +
				"</div>";
		}
		html += "</div>";
		patch(el, html);
		var zb = $("f-zero-btn");
		if (zb)
			zb.onclick = function () {
				v.showZeroRules = !v.showZeroRules;
				renderRvDiag();
			};
		each("#rv-diag .f-hit", function (b) {
			b.onclick = function () {
				setResultFilter("unmatched", {
					rule_id: b.dataset.first,
					label: "首个未通过：" + b.dataset.label,
				});
			};
		});
		each("#rv-diag .f-any", function (b) {
			b.onclick = function () {
				setResultFilter("unmatched", {
					failed_rule: b.dataset.any,
					label: "该项不通过：" + b.dataset.label,
				});
			};
		});
		each("#rv-diag .ua-chip", function (b) {
			b.onclick = function () {
				setResultFilter(
					"unavailable",
					b.dataset.uaReason
						? { reason: b.dataset.uaReason, label: b.dataset.label }
						: { rule_id: b.dataset.uaRule, label: b.dataset.label },
				);
			};
		});
	}

	function shortLabel(l) {
		return String(l || "").split("（")[0];
	}
	function condVal(c, x) {
		if (x === null || x === undefined) return "—";
		if (typeof x !== "number") return String(x);
		if (c.unit === "比例") return fmt(x * 100, 2) + "%";
		if (c.unit === "%") return fmt(x, 2) + "%";
		if (c.unit === "%/期") return fmt(x, 3) + "%/期";
		if (c.unit === "元" && Math.abs(x) >= 1e6) return fmt(x / 1e8, 2) + " 亿";
		if (c.unit === "元") return fmt(x, Math.abs(x) < 10 ? 3 : 2);
		return (
			fmt(x, Math.abs(x) < 10 ? 3 : 2) +
			(c.unit && c.unit !== "根" ? " " + c.unit : "")
		);
	}
	var NEG_OP = { ">": "≤", ">=": "<", "<": "≥", "<=": ">" };
	function condFailExpr(c) {
		var a = condVal(c, c.actual);
		var op = c.operator;
		if (!op) return esc(c.reason && typeof c.actual !== "string" ? c.reason : a);
		var th = c.threshold;
		if (op === "between" || op === "clamp") {
			if (!Array.isArray(th)) return esc(a);
			return (
				"<b>" +
				esc(a) +
				"</b> 不在 " +
				esc(condVal(c, th[0])) +
				" ~ " +
				esc(condVal(c, th[1]))
			);
		}
		if (op === "abs<=")
			return "<b>" + esc(a) + "</b> 超出 ±" + esc(condVal(c, th));
		return (
			"<b>" +
			esc(a) +
			"</b> " +
			esc(NEG_OP[op] || "≠") +
			" " +
			esc(condVal(c, th))
		);
	}

	function sortTh(label, key, cls) {
		var v = state.rv;
		var on = v.sort === key;
		return (
			'<th class="' +
			(cls || "") +
			' sortable' +
			(on ? " sorted" : "") +
			'" data-sort="' +
			key +
			'" aria-sort="' +
			(on ? (v.order === "desc" ? "descending" : "ascending") : "none") +
			'"><button type="button" class="th-sort">' +
			label +
			'<span class="sort-ind">' +
			(on ? (v.order === "desc" ? "▼" : "▲") : "") +
			"</span></button></th>"
		);
	}
	function renderRvTable() {
		var v = state.rv,
			run = v.run,
			r = v.data,
			el = $("rv-table");
		if (!el) return;
		if (!run) {
			patch(el, "");
			return;
		}
		var k = run.kind === "etf" ? "etf" : "stock";
		var html =
			'<div class="panel"><div class="panel-tools" style="padding-top:14px"><div class="seg" role="tablist">';
		[
			["matched", "命中", run.matched_count],
			["unmatched", "未命中", run.unmatched_count],
			["unavailable", "暂无法判断", run.unavailable_count],
		].forEach(function (t) {
			var on = v.tab === t[0];
			html +=
				'<button class="res-tab' +
				(on ? " active" : "") +
				'" role="tab" aria-selected="' +
				on +
				'" data-outcome="' +
				t[0] +
				'">' +
				t[1] +
				' <span class="cnt">' +
				t[2] +
				"</span></button>";
		});
		html += "</div>";
		if (v.filterLabel)
			html +=
				'<span class="filter-chip">' +
				esc(v.filterLabel) +
				'<button id="rv-clear" aria-label="清除筛选">×</button></span>';
		if (v.tab === "unmatched") {
			html +=
				'<span class="near-group" role="group" aria-label="接近命中"><span class="small muted">接近命中</span>' +
				[
					["", "全部"],
					["1", "仅差 1 项"],
					["2", "差 ≤2 项"],
				]
					.map(function (o) {
						return (
							'<button class="near-btn' +
							(v.maxFail === o[0] ? " active" : "") +
							'" data-near="' +
							o[0] +
							'">' +
							o[1] +
							"</button>"
						);
					})
					.join("") +
				'<span class="small faint" title="关键点距离、结构止损范围、盈亏比由同一结构止损连带，各自计数">连带规则分别计数</span></span>';
		}
		html += '<div class="spacer"></div>';
		if (v.tab !== "matched")
			html +=
				'<label class="search"><input id="rv-q" placeholder="原因关键词" value="' +
				esc(v.filterLabel ? "" : v.reason) +
				'" style="width:150px" aria-label="原因关键词"></label>';
		html += "</div>";
		var cols;
		if (v.tab === "matched")
			cols =
				"<th>排名</th>" +
				sortTh("代码", "code", "") +
				'<th>名称</th><th>类型</th><th class="num">参考收盘</th>' +
				sortTh("评分", "score", "num") +
				sortTh("EMA20偏离%", "ema20_dev", "num") +
				'<th class="num">缩量比</th>' +
				sortTh(k === "etf" ? "脚本关键点距离%" : "关键点距离%", "key_dist", "num") +
				'<th class="num">' +
				(k === "etf" ? "脚本止损比率%" : "止损比率%") +
				"</th>" +
				sortTh("盈亏比", "rr", "num");
		else if (v.tab === "unmatched")
			cols =
				sortTh("代码", "code", "") +
				'<th>名称</th><th>类型</th><th class="num">参考收盘</th><th>首个未通过</th><th>实际值 / 阈值</th><th>其他未通过</th>' +
				sortTh("未通过项", "fail_count", "num");
		else
			cols =
				'<th>代码</th><th>名称</th><th>类型</th><th>原因</th><th>行情截至</th>';
		var ncol = (cols.match(/<th/g) || []).length + 1;
		html +=
			'<div class="panel-body table-wrap' +
			(v.loading && r ? " loading" : "") +
			'"><table class="res-table"><thead><tr>' +
			cols +
			'<th class="act"></th></tr></thead><tbody>';
		if (!r)
			html +=
				'<tr><td colspan="' +
				ncol +
				'" class="empty">' +
				(isActive(run)
					? "正在分析，已完成的结果会陆续出现…"
					: "正在加载结果…") +
				"</td></tr>";
		else if (!r.items.length)
			html +=
				'<tr><td colspan="' +
				ncol +
				'" class="empty">' +
				(isActive(run) ? "正在分析，该分类暂无记录" : "该分类暂无记录") +
				"</td></tr>";
		else
			r.items.forEach(function (it, idx) {
				var m = it.metrics || {};
				var dec = priceDec(k, it.asset_type);
				var rankNo = (v.page - 1) * 50 + idx + 1;
				var head =
					'<td class="code">' +
					esc(it.code) +
					"</td><td>" +
					esc(it.name) +
					"</td><td>" +
					typeBadge(it.asset_type) +
					"</td>";
				var row = "";
				if (v.tab === "matched") {
					row =
						'<td><span class="rank' +
						(rankNo <= 3 ? " top" : "") +
						'">' +
						rankNo +
						"</span></td>" +
						head +
						'<td class="num">' +
						fmt(m.close, dec) +
						'</td><td class="num score-cell">' +
						fmt(it.score, 3) +
						'</td><td class="num">' +
						fmtNear(m.ema20_dev_pct, 3) +
						'</td><td class="num">' +
						fmtNear(m.vol_ratio, 0.8) +
						'</td><td class="num">' +
						fmt(m.key_dist_pct) +
						(k === "etf" && m.key_dist_pct != null && m.key_dist_pct < 0
							? ' <span class="below-key" title="现价低于脚本关键点；脚本判定不取绝对值，负值也通过">低于关键点</span>'
							: "") +
						'</td><td class="num">' +
						fmt(m.stop_pct) +
						'</td><td class="num rr-cell">' +
						fmt(m.rr) +
						"</td>";
				} else if (v.tab === "unmatched") {
					var conds = it.conditions || [];
					var first = null;
					conds.forEach(function (c) {
						if (
							!first &&
							c.rule_id === it.primary_rule_id &&
							c.status === "fail"
						)
							first = c;
					});
					var others = conds.filter(function (c) {
						return c.status === "fail" && c.rule_id !== it.primary_rule_id;
					});
					var otherHtml = others.length
						? others
								.slice(0, 3)
								.map(function (c) {
									return (
										'<span class="mini-tag">' +
										esc(shortLabel(c.label)) +
										"</span>"
									);
								})
								.join("") +
							(others.length > 3
								? '<span class="faint small">+' + (others.length - 3) + "</span>"
								: "")
						: '<span class="faint small">无</span>';
					row =
						head +
						'<td class="num">' +
						fmt(m.close, dec) +
						'</td><td><span class="fail-rule">' +
						esc(first ? shortLabel(first.label) : it.primary_reason || "—") +
						'</span></td><td class="expr">' +
						(first ? condFailExpr(first) : esc(it.primary_reason || "—")) +
						'</td><td class="others">' +
						otherHtml +
						'</td><td class="num">' +
						(it.fail_count != null ? it.fail_count : "—") +
						"</td>";
				} else {
					row =
						head +
						'<td class="reason">' +
						esc(it.primary_reason || "—") +
						'</td><td class="code small">' +
						esc(it.data_asof || "—") +
						"</td>";
				}
				html +=
					'<tr class="clickable" data-idx="' +
					idx +
					'">' +
					row +
					'<td class="act"><button class="link detail-btn" data-idx="' +
					idx +
					'">详情</button></td></tr>';
			});
		html += "</tbody></table></div>";
		if (r && r.total > 50)
			html +=
				'<div class="panel-foot">' +
				pagerHtml("run", v.page, r.total, 50, "res", v.loading) +
				'<span class="small muted">共 ' +
				r.total +
				" 条</span></div>";
		html +=
			'<div class="disclaimer">仅为技术筛选与参考计划，不构成投资建议，不执行任何交易。' +
			(k === "etf" ? "ETF/LOF 价格" : "股票价格") +
			"为前复权参考收盘价，非实时成交价。</div></div>";
		patch(el, html);
		each("#rv-table .res-tab", function (b) {
			b.onclick = function () {
				if (v.tab === b.dataset.outcome && !v.filterLabel && !v.reason) return;
				setResultFilter(b.dataset.outcome, null);
			};
		});
		each("#rv-table th.sortable", function (th) {
			th.onclick = function () {
				var key = th.dataset.sort;
				if (v.sort === key) v.order = v.order === "desc" ? "asc" : "desc";
				else {
					v.sort = key;
					v.order = key === "score" || key === "rr" ? "desc" : "asc";
				}
				v.page = 1;
				v.data = null;
				renderRvTable();
				loadRunResults();
			};
		});
		each("#rv-table .near-btn", function (b) {
			b.onclick = function () {
				v.maxFail = b.dataset.near;
				v.filterLabel = "";
				v.page = 1;
				v.data = null;
				renderRvTable();
				loadRunResults();
			};
		});
		var clr = $("rv-clear");
		if (clr)
			clr.onclick = function () {
				setResultFilter(v.tab, null);
			};
		var q = $("rv-q");
		if (q)
			q.addEventListener("keydown", function (e) {
				if (e.key !== "Enter") return;
				var val = q.value.trim();
				setResultFilter(v.tab, val ? { reason: val } : null);
			});
		var prev = $("res-prev-run"),
			next = $("res-next-run");
		if (prev)
			prev.onclick = function () {
				v.page--;
				loadRunResults();
			};
		if (next)
			next.onclick = function () {
				v.page++;
				loadRunResults();
			};
		each("#rv-table tbody tr.clickable", function (tr) {
			tr.onclick = function () {
				openDetail({ kind: k }, v.data.items[Number(tr.dataset.idx)]);
			};
		});
	}

	function priceRulerHtml(rp, closePrice, dec) {
		if (!rp || !rp.stop || !rp.entry || !rp.first_tp || !rp.second_tp)
			return "";
		return (
			'<div class="price-ruler" aria-hidden="true">' +
			'<div class="pr-track">' +
			'<div class="pr-zone loss"></div>' +
			'<div class="pr-zone gain1"></div>' +
			'<div class="pr-zone gain2"></div>' +
			"</div>" +
			'<div class="pr-stops">' +
			'<div class="pr-node down"><span class="pr-k">参考止损</span><span class="pr-v">' +
			fmt(rp.stop, dec) +
			"</span></div>" +
			'<div class="pr-node entry"><span class="pr-k">参考买入</span><span class="pr-v">' +
			fmt(rp.entry, dec) +
			"</span></div>" +
			(closePrice
				? '<div class="pr-node close"><span class="pr-k">参考收盘</span><span class="pr-v">' +
					fmt(closePrice, dec) +
					"</span></div>"
				: "") +
			'<div class="pr-node up"><span class="pr-k">第一止盈 +8%</span><span class="pr-v">' +
			fmt(rp.first_tp, dec) +
			"</span></div>" +
			'<div class="pr-node up"><span class="pr-k">第二止盈 +15%</span><span class="pr-v">' +
			fmt(rp.second_tp, dec) +
			"</span></div>" +
			"</div></div>"
		);
	}

	function chartSvg(ch, rp, keyPrice, dec) {
		var n = ch.c.length;
		if (!n) return '<span class="faint small">无走势</span>';
		var W = 520,
			H = 210,
			padL = 8,
			padR = 52,
			padT = 8,
			volH = 38,
			gap = 6,
			plotH = H - padT - volH - gap - 4;
		var lo = Infinity,
			hi = -Infinity;
		var lines = [];
		if (rp) {
			[
				["参考止损", rp.stop, "stop"],
				["参考买入", rp.entry, "entry"],
				["第一止盈", rp.first_tp, "tp"],
			].forEach(function (x) {
				if (x[1]) lines.push(x);
			});
		}
		if (keyPrice) lines.push(["关键点", keyPrice, "key"]);
		for (var i = 0; i < n; i++) {
			[ch.l[i], ch.h[i], ch.e20[i], ch.e60[i]].forEach(function (v) {
				if (v != null) {
					lo = Math.min(lo, v);
					hi = Math.max(hi, v);
				}
			});
		}
		lines.forEach(function (x) {
			lo = Math.min(lo, x[1]);
			hi = Math.max(hi, x[1]);
		});
		var span = hi - lo || 1;
		lo -= span * 0.04;
		hi += span * 0.04;
		function X(i) {
			return padL + ((W - padL - padR) * (i + 0.5)) / n;
		}
		function Y(v) {
			return padT + plotH * (1 - (v - lo) / (hi - lo));
		}
		var bw = Math.max(1.2, ((W - padL - padR) / n) * 0.62);
		var vmax = 0;
		ch.v.forEach(function (v) {
			if (v != null && v > vmax) vmax = v;
		});
		var svg =
			'<svg class="chart-svg" viewBox="0 0 ' +
			W +
			" " +
			H +
			'" role="img" aria-label="近' +
			n +
			'日走势：收盘、EMA20、EMA60、成交量">';
		for (var g = 0; g <= 3; g++) {
			var gv = lo + ((hi - lo) * g) / 3;
			svg +=
				'<line class="c-grid" x1="' +
				padL +
				'" x2="' +
				(W - padR) +
				'" y1="' +
				Y(gv).toFixed(1) +
				'" y2="' +
				Y(gv).toFixed(1) +
				'"/><text class="c-axis" x="' +
				(W - padR + 4) +
				'" y="' +
				(Y(gv) + 3).toFixed(1) +
				'">' +
				gv.toFixed(dec) +
				"</text>";
		}
		// 成交量
		var vy0 = padT + plotH + gap;
		for (var j = 0; j < n; j++) {
			if (ch.v[j] == null || !vmax) continue;
			var vh = (volH * ch.v[j]) / vmax;
			var up = j === 0 ? true : ch.c[j] >= ch.c[j - 1];
			svg +=
				'<rect class="c-vol ' +
				(up ? "u" : "d") +
				'" x="' +
				(X(j) - bw / 2).toFixed(1) +
				'" y="' +
				(vy0 + volH - vh).toFixed(1) +
				'" width="' +
				bw.toFixed(1) +
				'" height="' +
				Math.max(0.5, vh).toFixed(1) +
				'"/>';
		}
		// 水平参考线
		lines.forEach(function (x) {
			svg +=
				'<line class="c-ref ' +
				x[2] +
				'" x1="' +
				padL +
				'" x2="' +
				(W - padR) +
				'" y1="' +
				Y(x[1]).toFixed(1) +
				'" y2="' +
				Y(x[1]).toFixed(1) +
				'"/><text class="c-ref-t ' +
				x[2] +
				'" x="' +
				(W - padR - 2) +
				'" y="' +
				(Y(x[1]) - 2).toFixed(1) +
				'" text-anchor="end">' +
				x[0] +
				" " +
				Number(x[1]).toFixed(dec) +
				"</text>";
		});
		function path(arr, cls) {
			var d = "",
				started = false;
			for (var q = 0; q < n; q++) {
				if (arr[q] == null) continue;
				d += (started ? "L" : "M") + X(q).toFixed(1) + " " + Y(arr[q]).toFixed(1);
				started = true;
			}
			return '<path class="' + cls + '" d="' + d + '"/>';
		}
		svg += path(ch.e60, "c-e60") + path(ch.e20, "c-e20") + path(ch.c, "c-close");
		var lastC = ch.c[n - 1];
		svg +=
			'<circle class="c-last" cx="' +
			X(n - 1).toFixed(1) +
			'" cy="' +
			Y(lastC).toFixed(1) +
			'" r="3"/>';
		svg += "</svg>";
		svg +=
			'<div class="chart-legend small"><span class="lg-close">收盘</span><span class="lg-e20">EMA20</span><span class="lg-e60">EMA60</span><span class="muted">' +
			esc(ch.d[0]) +
			" ~ " +
			esc(ch.d[n - 1]) +
			"（图中数值为前复权）</span></div>";
		return svg;
	}
	function openDetail(s, it) {
		var m = it.metrics || {},
			rp = it.reference_plan,
			dec = priceDec(s.kind, it.asset_type);
		var typeCn =
			it.asset_type === "lof"
				? "LOF（兼容成员）"
				: it.asset_type === "etf"
					? "ETF"
					: "股票";
		var oc =
			it.outcome === "matched"
				? "hit"
				: it.outcome === "unmatched"
					? "miss"
					: "warn";
		var html =
			'<div class="drawer-mask" id="drawer-mask"></div><aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="drawer-title">';
		html +=
			'<div class="drawer-head"><div class="eyebrow">' +
			esc(typeCn) +
			" · " +
			esc(it.exchange) +
			' <span class="tag ' +
			oc +
			'">' +
			OUTCOME_CN[it.outcome] +
			"</span></div>" +
			'<div class="drawer-title-row"><h2 id="drawer-title">' +
			esc(it.name) +
			' <span class="code">' +
			esc(it.code) +
			"</span></h2>" +
			(m.close != null
				? '<div class="drawer-price"><span class="dp-k">参考收盘</span><span class="dp-v">' +
					fmt(m.close, dec) +
					"</span></div>"
				: "") +
			"</div></div>";
		html += '<div class="drawer-body">';
		if (it.primary_reason)
			html +=
				'<div class="banner ' +
				(it.outcome === "matched" ? "ok" : "warn") +
				'" style="margin-bottom:18px">' +
				esc(it.primary_reason) +
				"</div>";
		if (rp) {
			var isEtfKind = s.kind === "etf" || it.asset_type !== "stock";
			html += "<h3>参考计划（不执行交易）</h3>";
			html += priceRulerHtml(rp, m.close, dec);
			html += '<div class="plan-grid">';
			html += planCell("参考买入", fmt(rp.entry, dec), "");
			html += planCell(
				"参考止损",
				fmt(rp.stop, dec),
				"down",
				(isEtfKind ? "脚本止损比率 " : "止损比率 ") +
					fmt(rp.stop_pct) +
					"%" +
					(rp.stop_source ? " · " + esc(rp.stop_source) : ""),
			);
			html += planCell("盈亏比", fmt(rp.rr), "");
			html += planCell("第一止盈 +8%", fmt(rp.first_tp, dec), "up");
			html += planCell("第二止盈 +15%", fmt(rp.second_tp, dec), "up");
			html += planCell(
				"移动止盈 / 时间止损",
				'<span style="font-size:14px">' +
					fmt(rp.move_tp_trailing_pct, 0) +
					"% / " +
					esc(rp.time_stop_days) +
					"日</span>",
				"",
				"尾仓回撤 / 交易日（说明）",
			);
			html += "</div>";
			if (isEtfKind && rp.entry > 0 && rp.stop > 0) {
				var entryDrawdown = ((rp.entry - rp.stop) / rp.entry) * 100;
				html +=
					'<div class="kv" style="margin-top:8px"><div class="k">按入场金额计算回撤</div><div class="v num">' +
					fmt(entryDrawdown, 2) +
					"%（独立参考值，不替代脚本止损比率）</div></div>";
			}
		}
		var OP_CN = {
			">=": "≥",
			"<=": "≤",
			">": ">",
			"<": "<",
			"==": "=",
			"!=": "≠",
			between: "介于",
		};
		html += '<h3>规则明细</h3><ol class="cond-list">';
		(it.conditions || []).forEach(function (c) {
			var isBarUnit = c.unit && c.unit.indexOf("根") === 0;
			var actual = c.actual;
			if (typeof actual === "number")
				actual = isBarUnit && Number.isInteger(actual) ? String(actual) : fmt(actual, 4);
			else if (actual === null || actual === undefined) actual = "—";
			var th = c.threshold;
			if (Array.isArray(th))
				th = th
					.map(function (x) {
						return typeof x === "number" ? fmt(x, 4) : x;
					})
					.join(" ~ ");
			else if (typeof th === "number")
				th = isBarUnit && Number.isInteger(th) ? String(th) : fmt(th, 4);
			else if (th === null || th === undefined) th = "—";
			var cls =
				c.status === "pass"
					? "ok"
					: c.status === "fail"
						? "fail"
						: c.status === "legacy_skip"
							? "na"
							: "warn";
			var op = c.operator ? OP_CN[c.operator] || c.operator : "";
			html +=
				'<li class="cond ' +
				cls +
				'"><div class="c-top"><span class="c-label">' +
				esc(c.label) +
				"</span>" +
				'<span class="tag ' +
				cls +
				'">' +
				esc(COND_CN[c.status] || c.status) +
				"</span></div>" +
				'<div class="c-expr"><span class="c-k">实际值</span> <b>' +
				esc(actual) +
				(c.unit ? " " + esc(c.unit) : "") +
				"</b>" +
				(op || th !== "—"
					? ' <span class="c-op">' +
						esc(op) +
						'</span> <span class="c-k">阈值</span> <b>' +
						esc(th) +
						"</b>"
					: "") +
				"</div>" +
				(c.reason ? '<div class="c-rsn">' + esc(c.reason) + "</div>" : "") +
				"</li>";
		});
		html += "</ol>";
		if (s.kind === "etf" && m.key_dist_pct != null && m.key_dist_pct < 0)
			html +=
				'<div class="banner" style="margin-bottom:14px">现价低于脚本关键点 ' +
				fmt(Math.abs(m.key_dist_pct), 2) +
				"%。脚本按 P/关键点−1 判定且不取绝对值，负值同样通过；这表示价格已在关键点下方，未必是“在支撑上方回踩”。</div>";
		html +=
			'<h3>近 120 日走势</h3><div id="dr-chart" class="dr-chart"><span class="faint small">正在读取走势…</span></div>';
		html += '<h3>数据说明</h3><div class="kv">';
		html +=
			'<div class="k">数据来源</div><div class="v">' +
			esc(it.source || "未知") +
			"（前复权）</div>";
		html +=
			'<div class="k">日线截至</div><div class="v num">' +
			esc(it.data_asof || "—") +
			"</div>";
		html +=
			'<div class="k">周线截至</div><div class="v"><span class="code">' +
			esc(it.weekly_asof || "—") +
			"</span>" +
			(s.kind === "stock"
				? "（完整周，可早于日线截至日）"
				: it.weekly_partial
					? "（含本周部分周，仅已收盘日线）"
					: "（本周已完成）") +
			"</div>";
		html +=
			'<div class="k">输入摘要</div><div class="v num small">' +
			esc((it.input_hash || "").slice(0, 16)) +
			"…</div>";
		html += "</div></div>";
		html +=
			'<div class="foot"><button id="drawer-close">关闭</button></div></aside>';
		setDrawer(html);
		if (state.rv && state.rv.runId) {
			var rid = state.rv.runId;
			api(
				"/runs/" +
					rid +
					"/chart?exchange=" +
					encodeURIComponent(it.exchange) +
					"&code=" +
					encodeURIComponent(it.code),
			)
				.then(function (r) {
					var host = $("dr-chart");
					if (!host) return;
					host.innerHTML = r.available
						? chartSvg(r.chart, rp, m.key_price, dec)
						: '<span class="faint small">' + esc(r.reason || "无走势") + "</span>";
				})
				.catch(function () {
					var host = $("dr-chart");
					if (host) host.innerHTML = '<span class="faint small">走势读取失败</span>';
				});
		}
		$("drawer-close").onclick = closeDrawer;
		$("drawer-mask").onclick = closeDrawer;
		try {
			$("drawer-close").focus({ preventScroll: true });
		} catch (e) {
			/* 忽略 */
		}
	}
	function planCell(k, v, cls, note) {
		return (
			'<div class="plan-cell"><div class="k">' +
			k +
			'</div><div class="v ' +
			(cls || "") +
			'">' +
			v +
			"</div>" +
			(note ? '<div class="note">' + note + "</div>" : "") +
			"</div>"
		);
	}

	// ---------------- 任务 ----------------
	function loadTasks() {
		if (!state.tasksLoaded) renderTasks();
		api("/tasks")
			.then(function (r) {
				state.tasks = r.items;
				state.tasksLoaded = true;
				renderTasks();
			})
			.catch(showErr);
	}
	function renderTasks() {
		var enabled = state.tasks.filter(function (t) {
			return t.enabled;
		}).length;
		var html =
			'<div class="page-head"><div><div class="page-eyebrow">03 / AUTOMATED POST-MARKET SCHEDULES</div><h2>定时任务</h2><div class="sub">每个任务保存一份独立的成员快照，不跟随工作池变动；在目标交易日 <b>18:05</b>（北京时间）自动筛选，使用当日收盘数据。</div></div>' +
			'<div class="spacer"></div><div class="quota"><div class="quota-item"><span>未归档</span><b>' +
			state.tasks.length +
			"</b><small>/ " +
			lim("max_tasks_total", 20) +
			'</small></div><div class="quota-item"><span>自动运行</span><b>' +
			enabled +
			"</b><small>/ " +
			lim("max_tasks_enabled", 5) +
			"</small></div></div></div>";
		html +=
			'<div class="panel"><div class="panel-body table-wrap" style="border-top:none"><table><thead><tr><th>任务</th><th class="num">成员</th><th>周期与时刻</th><th>下次运行</th><th>最近结果</th><th>状态</th><th class="act">操作</th></tr></thead><tbody>';
		if (!state.tasksLoaded)
			html += '<tr><td colspan="7" class="empty">正在读取定时任务…</td></tr>';
		else if (!state.tasks.length)
			html +=
				'<tr><td colspan="7" class="empty"><div class="empty-state" style="padding:20px"><div class="ill"></div><strong>暂无定时任务</strong>在股票或 ETF 筛选页整理好工作池后，点击“保存为定时任务”。<div class="actions"><button class="goto-kind" data-kind="stock">去股票筛选</button><button class="goto-kind" data-kind="etf">去 ETF 筛选</button></div></div></td></tr>';
		state.tasks.forEach(function (t) {
			var last = t.last_run;
			var lastHtml = last
				? statusTag(last.status) +
					' <span class="small muted">' +
					esc(last.d_date) +
					" · 命中 " +
					last.matched_count +
					"</span>"
				: '<span class="faint">尚未运行</span>';
			var due = t.next_due_at ? String(t.next_due_at) : "";
			var dueHtml =
				due && t.enabled
					? '<div class="next-due"><span class="d">' +
						esc(due.slice(0, 10)) +
						" " +
						esc(due.replace("T", " ").slice(11, 16)) +
						'</span><span class="t">' +
						weekdayOf(due) +
						"</span></div>"
					: '<span class="faint">' + (t.enabled ? "—" : "暂停中") + "</span>";
			html +=
				'<tr><td><div class="task-name">' +
				esc(t.name) +
				'</div><div class="small muted">' +
				kindCn(t.kind) +
				"池快照</div></td>" +
				'<td class="num">' +
				t.member_count +
				"</td>" +
				"<td>" +
				CYCLE_CN[t.cycle] +
				' <span class="code">18:05</span></td><td>' +
				dueHtml +
				"</td>" +
				"<td>" +
				lastHtml +
				"</td>" +
				'<td><button class="switch task-toggle' +
				(t.enabled ? " on" : "") +
				'" data-id="' +
				t.id +
				'" role="switch" aria-checked="' +
				Boolean(t.enabled) +
				'" title="' +
				(t.enabled ? "点击暂停" : "点击恢复") +
				'"><span class="knob"></span>' +
				(t.enabled ? "启用" : "已暂停") +
				"</button></td>" +
				'<td class="act"><span class="row-actions"><button class="link task-run" data-id="' +
				t.id +
				'">立即运行</button>' +
				'<button class="link task-view" data-id="' +
				t.id +
				'">查看历史</button>' +
				'<button class="link task-edit" data-id="' +
				t.id +
				'">编辑</button>' +
				'<button class="link danger-link task-del" data-id="' +
				t.id +
				'">删除</button></span></td></tr>';
		});
		html += "</tbody></table></div></div>";
		patch($("tab-tasks"), html);
		each(".goto-kind", function (b) {
			b.onclick = function () {
				switchTab(b.dataset.kind);
			};
		});
		each(".task-view", function (b) {
			b.onclick = function () {
				var t = findTask(b.dataset.id);
				state.history.poolId = String(t.id);
				state.history.page = 1;
				closeRun();
			};
		});
		each(".task-run", function (b) {
			b.onclick = function () {
				var t = findTask(b.dataset.id);
				startRun(t.kind, "task:" + t.id);
			};
		});
		each(".task-edit", function (b) {
			b.onclick = function () {
				api("/tasks/" + b.dataset.id)
					.then(function (fresh) {
						state.tasks = state.tasks.map(function (x) {
							return String(x.id) === String(fresh.id) ? fresh : x;
						});
						openTaskEditModal(fresh);
					})
					.catch(showErr);
			};
		});
		each(".task-toggle", function (b) {
			b.onclick = function () {
				var t = findTask(b.dataset.id);
				b.disabled = true;
				api("/tasks/" + t.id, {
					method: "PATCH",
					json: { enabled: !t.enabled },
				})
					.then(function () {
						loadTasks();
						toast(t.enabled ? "已暂停" : "已恢复");
					})
					.catch(function (e) {
						b.disabled = false;
						showErr(e);
					});
			};
		});
		each(".task-del", function (b) {
			b.onclick = function () {
				if (!confirm("删除为归档：任务不再运行，历史结果保留。确认删除？"))
					return;
				api("/tasks/" + b.dataset.id, { method: "DELETE" })
					.then(function () {
						loadTasks();
						toast("已归档，历史保留");
					})
					.catch(showErr);
			};
		});
	}
	function findTask(id) {
		return state.tasks.filter(function (t) {
			return String(t.id) === String(id);
		})[0];
	}

	function cycleOptions(cur) {
		return ["daily", "weekly", "monthly"]
			.map(function (c) {
				return (
					'<option value="' +
					c +
					'"' +
					(cur === c ? " selected" : "") +
					">" +
					CYCLE_CN[c] +
					"</option>"
				);
			})
			.join("");
	}
	function scheduleNote() {
		return (
			'<div class="schedule-note"><b>执行时刻固定为目标交易日 18:05（北京时间）</b>' +
			"日线只有收盘后才能取到，到数后任何时刻执行结果都相同，因此不需要选择时刻；个别证券届时仍未更新时，会在 +30 / +60 分钟自动补跑。" +
			"<br>手动“立即筛选”：交易日 18:00 前使用上一交易日数据，18:00 起使用当日数据。</div>"
		);
	}

	function openTaskCreateModal(s) {
		var html =
			'<div class="modal-mask"><div class="modal narrow" role="dialog" aria-modal="true" aria-labelledby="tc-title">';
		html +=
			'<div class="modal-head"><h2 id="tc-title">保存为定时任务</h2><p>复制当前' +
			kindCn(s.kind) +
			"工作池（" +
			s.pool.member_count +
			" 只）为任务快照；之后两边独立编辑。首次从创建后的下一个有效周期开始。</p></div>";
		html += '<div class="modal-body"><div class="form-grid">';
		html +=
			'<label class="field wide"><span>任务名称（1–40 字）</span><input id="tc-name" maxlength="40" placeholder="例如：晚盘' +
			kindCn(s.kind) +
			'观察池"></label>';
		html +=
			'<label class="field wide"><span>周期</span><select id="tc-cycle">' +
			cycleOptions("daily") +
			"</select></label>";
		html += "</div>" + scheduleNote() + "</div>";
		html +=
			'<div class="foot"><button id="tc-cancel">取消</button><button id="tc-ok" class="primary">创建任务</button></div></div></div>';
		setModal(html);
		$("tc-cancel").onclick = closeModal;
		$("tc-name").addEventListener("keydown", function (e) {
			if (e.key === "Enter") $("tc-ok").click();
		});
		$("tc-ok").onclick = function () {
			var btn = $("tc-ok");
			btn.disabled = true;
			api("/tasks", {
				method: "POST",
				json: {
					kind: s.kind,
					name: $("tc-name").value,
					cycle: $("tc-cycle").value,
				},
			})
				.then(function () {
					closeModal();
					toast("任务已创建");
					switchTab("tasks");
				})
				.catch(function (e) {
					btn.disabled = false;
					showErr(e);
				});
		};
	}

	function memberKey(m) {
		return m.exchange + "." + m.code;
	}

	function openTaskEditModal(t) {
		var html =
			'<div class="modal-mask"><div class="modal" role="dialog" aria-modal="true" aria-labelledby="te-title">';
		html +=
			'<div class="modal-head"><h2 id="te-title">编辑任务 — ' +
			esc(t.name) +
			"</h2><p>" +
			kindCn(t.kind) +
			"任务，成员独立于工作池；运行中编辑只作用于后续周期。</p></div>";
		html +=
			'<div class="modal-body"><div id="te-conflict-banner" class="banner warn hidden" style="margin-bottom:12px"></div>';
		html += '<div class="form-grid">';
		html +=
			'<label class="field"><span>名称</span><input id="te-name" maxlength="40" value="' +
			esc(t.name) +
			'"></label>';
		html +=
			'<label class="field"><span>周期</span><select id="te-cycle">' +
			cycleOptions(t.cycle) +
			"</select></label>";
		html += "</div>" + scheduleNote();
		html +=
			'<div class="section-label" style="margin-top:18px">任务成员（<span id="te-member-count">' +
			t.members.length +
			"</span>/" +
			lim("max_pool_members", 6000) +
			"）</div>";
		html += '<div id="te-members" class="member-box"></div>';
		html +=
			'<div class="adder"><label class="search"><input id="te-q" placeholder="代码或名称搜索目录" style="width:100%"></label><button id="te-search">搜索</button><select id="te-pick" aria-label="搜索结果"><option value="">先搜索</option></select><button id="te-add">添加</button>';
		html +=
			'<button id="te-import">导入名单</button><input type="file" id="te-file" accept=".txt,text/plain" class="hidden"></div>';
		html +=
			'<div id="te-search-result" class="muted small" style="margin-top:6px"></div></div>';
		html +=
			'<div class="foot"><button id="te-cancel">取消</button><button id="te-ok" class="primary">保存</button></div></div></div>';
		setModal(html);
		var baseMembers = t.members.slice();
		var baseName = t.name;
		var baseCycle = t.cycle;
		var members = t.members.slice();
		var version = t.version;
		function renderMembers() {
			var cntEl = $("te-member-count");
			if (cntEl) cntEl.textContent = String(members.length);
			$("te-members").innerHTML = members.length
				? members
						.map(function (m, i) {
							var labelName =
								m.name && m.name !== m.code ? " " + esc(m.name) : "";
							return (
								'<span class="member-chip"><span class="code">' +
								esc(m.code) +
								"</span>" +
								labelName +
								" · " +
								(m.asset_type === "lof"
									? "LOF"
									: m.asset_type === "etf"
										? "ETF"
										: "股票") +
								'<button data-i="' +
								i +
								'" title="移除" aria-label="移除 ' +
								esc(m.code) +
								'">×</button></span>'
							);
						})
						.join("")
				: '<span class="muted small" style="padding:6px">暂无成员。启用任务至少需要 1 只成员。</span>';
			$("te-members")
				.querySelectorAll("button")
				.forEach(function (b) {
					b.onclick = function () {
						members.splice(Number(b.dataset.i), 1);
						renderMembers();
					};
				});
		}
		renderMembers();
		var searchItems = [];
		$("te-search").onclick = function () {
			api(
				"/instruments?kind=" +
					t.kind +
					"&query=" +
					encodeURIComponent($("te-q").value) +
					"&page=1&include_lof=true",
			)
				.then(function (r) {
					searchItems = r.items;
					$("te-pick").innerHTML = r.items.length
						? r.items
								.map(function (it, i) {
									return (
										'<option value="' +
										i +
										'">' +
										esc(it.code) +
										" " +
										esc(it.name) +
										"</option>"
									);
								})
								.join("")
						: '<option value="">无匹配</option>';
					$("te-search-result").textContent =
						"匹配 " + r.total + " 只（下拉选择后添加）";
				})
				.catch(showErr);
		};
		$("te-q").addEventListener("keydown", function (e) {
			if (e.key === "Enter") $("te-search").click();
		});
		$("te-add").onclick = function () {
			var it = searchItems[Number($("te-pick").value)];
			if (!it || $("te-pick").value === "") return;
			if (
				members.some(function (m) {
					return m.exchange === it.exchange && m.code === it.code;
				})
			) {
				toast("已在任务中", true);
				return;
			}
			if (members.length >= lim("max_pool_members", 6000)) {
				toast("已达" + lim("max_pool_members", 6000) + "上限", true);
				return;
			}
			members.push({
				exchange: it.exchange,
				code: it.code,
				name: it.name,
				asset_type: it.asset_type,
			});
			renderMembers();
		};
		$("te-import").onclick = function () {
			$("te-file").click();
		};
		$("te-file").onchange = function () {
			var f = $("te-file").files[0];
			if (!f) return;
			f.arrayBuffer()
				.then(function (buf) {
					return api(
						"/imports/preview?kind=" +
							t.kind +
							"&target=task:" +
							t.id +
							"&full=true",
						{
							method: "POST",
							headers: { "Content-Type": "text/plain" },
							body: buf,
						},
					);
				})
				.then(function (pv) {
					var candidates = (pv.groups.addable || []).concat(
						pv.groups.in_pool || [],
					);
					var eligible = candidates.filter(function (it) {
						return !members.some(function (m) {
							return m.exchange === it.exchange && m.code === it.code;
						});
					});
					var room = lim("max_pool_members", 6000) - members.length;
					var added = 0;
					eligible.forEach(function (it) {
						if (added >= room) return;
						if (
							members.some(function (m) {
								return m.exchange === it.exchange && m.code === it.code;
							})
						)
							return;
						members.push({
							exchange: it.exchange,
							code: it.code,
							name: it.name,
							asset_type: it.asset_type,
						});
						added++;
					});
					renderMembers();
					var unv = (pv.groups.unverified || []).length;
					var note =
						"预览可加入该任务 " +
						eligible.length +
						" 项，已加入 " +
						added +
						" 项" +
						(eligible.length > room
							? "（受" + lim("max_pool_members", 6000) + "上限限制，其余未加入）"
							: "") +
						(unv ? "；另有 " + unv + " 项因核验服务暂不可用未能确认" : "") +
						"，保存后生效";
					toast(note, unv > 0 && added === 0);
				})
				.catch(showErr)
				.finally(function () {
					$("te-file").value = "";
				});
		};
		$("te-cancel").onclick = closeModal;
		$("te-ok").onclick = function () {
			var curName = $("te-name").value;
			var curCycle = $("te-cycle").value;
			api("/tasks/" + t.id, {
				method: "PATCH",
				json: {
					name: curName,
					cycle: curCycle,
					members: members,
					expected_version: version,
				},
			})
				.then(function () {
					closeModal();
					toast("已保存");
					loadTasks();
				})
				.catch(function (e) {
					if (e.status === 409) {
						api("/tasks/" + t.id)
							.then(function (nt) {
								var baseMap = {};
								baseMembers.forEach(function (m) {
									baseMap[memberKey(m)] = true;
								});
								var curMap = {};
								members.forEach(function (m) {
									curMap[memberKey(m)] = m;
								});
								var localRemoved = {};
								Object.keys(baseMap).forEach(function (k) {
									if (!curMap[k]) localRemoved[k] = true;
								});
								var localAdded = members.filter(function (m) {
									return !baseMap[memberKey(m)];
								});

								var merged = [];
								var mergedMap = {};
								nt.members.forEach(function (m) {
									var k = memberKey(m);
									if (localRemoved[k] || mergedMap[k]) return;
									merged.push(m);
									mergedMap[k] = true;
								});
								var droppedOverflow = 0;
								localAdded.forEach(function (m) {
									var k = memberKey(m);
									if (mergedMap[k]) return;
									if (merged.length >= lim("max_pool_members", 6000)) {
										droppedOverflow++;
										return;
									}
									merged.push(m);
									mergedMap[k] = true;
								});

								var notes = [];
								if (curName === baseName) {
									$("te-name").value = nt.name;
								} else if (nt.name !== baseName && nt.name !== curName) {
									notes.push(
										"另一窗口将名称改为“" +
											nt.name +
											"”，当前保留你的名称“" +
											curName +
											"”",
									);
								}
								if (curCycle === baseCycle) {
									$("te-cycle").value = nt.cycle;
								} else if (nt.cycle !== baseCycle && nt.cycle !== curCycle) {
									notes.push(
										"另一窗口将周期改为“" +
											CYCLE_CN[nt.cycle] +
											"”，当前保留你的选择",
									);
								}
								if (droppedOverflow > 0) {
									notes.push(
										"合并后超过 " +
											lim("max_pool_members", 6000) +
											" 上限，最后 " +
											droppedOverflow +
											" 项未加入",
									);
								}

								version = nt.version;
								baseMembers = nt.members.slice();
								baseName = nt.name;
								baseCycle = nt.cycle;
								members = merged;
								state.tasks = state.tasks.map(function (x) {
									return String(x.id) === String(nt.id) ? nt : x;
								});
								renderMembers();

								var banner = $("te-conflict-banner");
								if (banner) {
									banner.textContent =
										"另一窗口刚刚保存了新版本（v" +
										nt.version +
										"）。已自动合并对方修改与你的未保存增删（当前共 " +
										members.length +
										" 只）" +
										(notes.length ? "；" + notes.join("；") : "") +
										"。请核对后再次点击“保存”提交。";
									banner.classList.remove("hidden");
								}
								toast(
									"检测到并发修改，已自动合并双方改动，请核对后再次点击保存",
									true,
								);
							})
							.catch(showErr);
					} else {
						showErr(e);
					}
				});
		};
	}

	// ---------------- 筛选结果：全部运行列表 ----------------
	function loadHistory() {
		var h = state.history;
		if (!h.loaded || !$("h-filter")) renderHistory();
		if (!state.tasksLoaded) {
			api("/tasks")
				.then(function (r) {
					state.tasks = r.items;
					state.tasksLoaded = true;
					if (state.tab === "history" && !state.rv.runId) renderHistory();
				})
				.catch(function () {});
		}
		var q =
			"?page=" +
			h.page +
			"&kind=" +
			h.kind +
			"&status=" +
			h.status +
			"&d_from=" +
			h.dFrom +
			"&d_to=" +
			h.dTo +
			(h.poolId ? "&pool_id=" + h.poolId : "");
		api("/runs" + q)
			.then(function (r) {
				h.items = r.items;
				h.total = r.total;
				h.loaded = true;
				if (state.tab === "history" && !state.rv.runId) renderHistory();
				if (
					r.items.some(function (x) {
						return isActive(x);
					})
				)
					startPoll();
			})
			.catch(showErr);
	}
	function miniBar(r) {
		var t = r.total_count || 0;
		if (!t) return "";
		var parts = [
			[r.matched_count, "ok"],
			[r.unmatched_count, "fail"],
			[r.unavailable_count, "warn"],
		];
		var done = r.matched_count + r.unmatched_count + r.unavailable_count;
		var html = '<span class="mini-bar" title="命中 / 未命中 / 暂无法判断">';
		parts.forEach(function (p) {
			if (p[0] > 0) html += '<i class="' + p[1] + '" style="flex:' + p[0] + '"></i>';
		});
		if (t > done) html += '<i class="na" style="flex:' + (t - done) + '"></i>';
		return html + "</span>";
	}
	function renderHistory() {
		var h = state.history;
		var taskOpts = state.tasks
			.map(function (t) {
				return (
					'<option value="' +
					t.id +
					'"' +
					(h.poolId === String(t.id) ? " selected" : "") +
					">" +
					esc(t.name) +
					"</option>"
				);
			})
			.join("");
		if (h.poolId && !findTask(h.poolId))
			taskOpts +=
				'<option value="' +
				esc(h.poolId) +
				'" selected>指定任务/池 #' +
				esc(h.poolId) +
				"</option>";
		var html =
			'<div class="page-head"><div><div class="page-eyebrow">04 / SCREENING RUN ARCHIVE</div><h2>筛选结果</h2><div class="sub">手动、定时与补跑的每次运行都独立保存，不被后续编辑覆盖；点开查看命中、未通过根因与逐只明细。</div></div></div>';
		html += '<div class="panel"><div class="panel-tools" style="padding-top:14px">';
		html +=
			'<select id="h-kind" aria-label="类型"><option value="">全部类型</option><option value="stock"' +
			(h.kind === "stock" ? " selected" : "") +
			'>股票</option><option value="etf"' +
			(h.kind === "etf" ? " selected" : "") +
			">ETF</option></select>";
		html +=
			'<select id="h-task" aria-label="任务"><option value="">全部任务/工作池</option>' +
			taskOpts +
			"</select>";
		html +=
			'<select id="h-status" aria-label="状态"><option value="">全部状态</option>' +
			Object.keys(STATUS_CN)
				.map(function (s) {
					return (
						'<option value="' +
						s +
						'"' +
						(h.status === s ? " selected" : "") +
						">" +
						STATUS_CN[s] +
						"</option>"
					);
				})
				.join("") +
			"</select>";
		html +=
			'<input type="date" id="h-from" value="' +
			h.dFrom +
			'" aria-label="数据日起"><span class="faint">—</span><input type="date" id="h-to" value="' +
			h.dTo +
			'" aria-label="数据日止">';
		html += '<button id="h-filter" class="primary">筛选</button>';
		if (h.kind || h.poolId || h.status || h.dFrom || h.dTo)
			html += '<button id="h-reset" class="link">重置</button>';
		html +=
			'<div class="spacer"></div><span class="small muted">共 ' +
			h.total +
			" 次运行</span></div>";
		html +=
			'<div class="panel-body table-wrap"><table><thead><tr><th>运行</th><th>类型</th><th>来源</th><th>数据日</th><th>状态</th><th>结果构成</th><th>命中前 3</th><th class="num">命中</th><th class="num">未命中</th><th class="num">暂无法判断</th><th>完成时间</th><th class="act"></th></tr></thead><tbody>';
		if (!h.loaded)
			html += '<tr><td colspan="12" class="empty">正在读取运行记录…</td></tr>';
		else if (!h.items.length)
			html +=
				'<tr><td colspan="12" class="empty">没有符合条件的运行记录</td></tr>';
		h.items.forEach(function (r) {
			html +=
				'<tr class="clickable h-row" data-id="' +
				r.id +
				'"><td class="code">#' +
				r.id +
				(r.attempt_no > 1 ? "（第" + r.attempt_no + "轮）" : "") +
				"</td><td>" +
				(r.kind === "stock" ? "股票" : r.kind === "etf" ? "ETF" : "—") +
				"</td><td>" +
				esc(ORIGIN_CN[r.origin] || r.origin) +
				(r.pool_name
					? ' <span class="muted">· ' + esc(r.pool_name) + "</span>"
					: "") +
				'</td><td class="code">' +
				esc(r.d_date) +
				"</td><td>" +
				statusTag(r.status) +
				(r.status === "running"
					? ' <span class="small code">' +
						r.progress_done +
						"/" +
						r.total_count +
						"</span>"
					: "") +
				"</td><td>" +
				miniBar(r) +
				'</td><td class="top3">' +
				(r.top_matched && r.top_matched.length
					? r.top_matched
							.map(function (t) {
								return (
									'<span class="top3-chip"><span class="code">' +
									esc(t.code) +
									"</span> " +
									esc(t.name) +
									"</span>"
								);
							})
							.join("")
					: '<span class="faint small">—</span>') +
				'</td><td class="num" style="color:var(--oc-hit);font-weight:600">' +
				r.matched_count +
				'</td><td class="num">' +
				r.unmatched_count +
				'</td><td class="num">' +
				r.unavailable_count +
				'</td><td class="small code">' +
				(r.finished_at ? esc(dt16(r.finished_at)) : "—") +
				'</td><td class="act"><span class="row-actions"><button class="link h-view" data-id="' +
				r.id +
				'">查看</button><button class="link h-export" data-id="' +
				r.id +
				'">导出</button></span></td></tr>';
		});
		html += "</tbody></table></div>";
		var pages = Math.max(1, Math.ceil(h.total / 20));
		html +=
			'<div class="panel-foot"><div class="pager"><button id="h-prev"' +
			(h.page <= 1 ? " disabled" : "") +
			'>上一页</button><span class="pg">第 ' +
			h.page +
			" / " +
			pages +
			' 页</span><button id="h-next"' +
			(h.page >= pages ? " disabled" : "") +
			">下一页</button></div></div></div>";
		patch($("tab-history"), html);
		$("h-filter").onclick = function () {
			h.kind = $("h-kind").value;
			h.poolId = $("h-task").value;
			h.status = $("h-status").value;
			h.dFrom = $("h-from").value;
			h.dTo = $("h-to").value;
			h.page = 1;
			loadHistory();
		};
		["h-kind", "h-task", "h-status"].forEach(function (id) {
			$(id).onchange = function () {
				$("h-filter").click();
			};
		});
		var reset = $("h-reset");
		if (reset)
			reset.onclick = function () {
				h.kind = "";
				h.poolId = "";
				h.status = "";
				h.dFrom = "";
				h.dTo = "";
				h.page = 1;
				loadHistory();
			};
		$("h-prev").onclick = function () {
			h.page--;
			loadHistory();
		};
		$("h-next").onclick = function () {
			h.page++;
			loadHistory();
		};
		each("#tab-history .h-row", function (tr) {
			tr.onclick = function (ev) {
				if (ev.target.closest(".h-export")) return;
				openRun(Number(tr.dataset.id));
			};
		});
		each(".h-export", function (b) {
			b.onclick = function (ev) {
				ev.stopPropagation();
				downloadAuthed(
					"/runs/" + b.dataset.id + "/export",
					"livermore_run_" + b.dataset.id + ".csv",
				);
			};
		});
	}

	state.rv = newRunView();
	var m0 = /^#run-(\d+)$/.exec(location.hash);
	if (m0) {
		state.rv = newRunView();
		state.rv.runId = Number(m0[1]);
		state.tab = "history";
	}

	bootstrap();
})();
