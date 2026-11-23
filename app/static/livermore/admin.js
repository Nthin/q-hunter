/* 利弗莫尔管理后台：仅 admin-lm 可用，非管理员或未登录一律送回 /livermore。 */
(function () {
	"use strict";
	var API = "/livermore/api";
	var HOME = "/livermore";
	var session = null;
	var st = {
		tab: "overview",
		inv: { status: "", query: "", page: 1, data: null },
		usr: { status: "", type: "", query: "", inviteId: "", page: 1, data: null },
	};
	function $(id) {
		return document.getElementById(id);
	}
	function esc(s) {
		return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
			return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
		});
	}
	function dt16(s) {
		return s ? String(s).replace("T", " ").slice(0, 16) : "—";
	}
	function toast(msg, isErr) {
		var root = $("toast-root");
		var el = document.createElement("div");
		el.className = "toast" + (isErr ? " err" : "");
		el.textContent = msg;
		root.appendChild(el);
		while (root.children.length > 3) root.removeChild(root.firstChild);
		setTimeout(function () { el.classList.add("out"); }, 4000);
		setTimeout(function () { el.remove(); }, 4250);
	}
	function showErr(e) {
		toast((e && e.detail) || "操作失败", true);
	}
	function api(path, opts) {
		opts = opts || {};
		opts.credentials = "same-origin";
		opts.headers = opts.headers || {};
		if (opts.method && opts.method !== "GET" && session && session.csrf) {
			opts.headers["X-CSRF-Token"] = session.csrf;
		}
		if (opts.json !== undefined) {
			opts.headers["Content-Type"] = "application/json";
			opts.body = JSON.stringify(opts.json);
			delete opts.json;
		}
		return fetch(API + path, opts).then(function (resp) {
			if (resp.status === 401 || resp.status === 403 && path.indexOf("/admin/") !== 0) {
				location.replace(HOME);
				throw { detail: "登录已失效", status: resp.status };
			}
			return resp.json().then(function (body) {
				if (!resp.ok) {
					var d = (body && body.detail) || "请求失败";
					if (resp.status === 403 && /管理员/.test(String(d))) {
						location.replace(HOME);
					}
					throw { detail: typeof d === "string" ? d : JSON.stringify(d), status: resp.status };
				}
				return body;
			});
		});
	}
	function qs(o) {
		var a = [];
		Object.keys(o).forEach(function (k) {
			if (o[k] !== "" && o[k] != null) a.push(k + "=" + encodeURIComponent(o[k]));
		});
		return a.length ? "?" + a.join("&") : "";
	}

	// ---------------- 弹窗 ----------------
	function setModal(html) {
		$("modal-root").innerHTML = html;
		var mask = $("modal-root").querySelector(".modal-mask");
		if (mask)
			mask.addEventListener("mousedown", function (ev) {
				if (ev.target === mask) closeModal();
			});
		var first = $("modal-root").querySelector("input,select");
		if (first) setTimeout(function () { first.focus({ preventScroll: true }); }, 30);
	}
	function closeModal() {
		$("modal-root").innerHTML = "";
	}
	document.addEventListener("keydown", function (ev) {
		if (ev.key === "Escape") closeModal();
	});
	function confirmModal(title, text, okLabel, danger, onOk, extraHtml) {
		setModal(
			'<div class="modal-mask"><div class="modal narrow" role="dialog" aria-modal="true"><div class="modal-head"><h2>' +
				esc(title) + "</h2><p>" + esc(text) + "</p></div>" +
				'<div class="modal-body">' + (extraHtml || "") + "</div>" +
				'<div class="foot"><span class="spacer"></span><button id="cm-cancel">取消</button><button id="cm-ok" class="' +
				(danger ? "danger" : "primary") + '">' + esc(okLabel) + "</button></div></div></div>",
		);
		$("cm-cancel").onclick = closeModal;
		$("cm-ok").onclick = function () {
			var b = $("cm-ok");
			b.disabled = true;
			onOk(b);
		};
	}

	// ---------------- 通用渲染 ----------------
	var INV_ST = { active: ["ok", "可用"], exhausted: ["warn", "已用尽"], expired: ["na", "已过期"], revoked: ["fail", "已作废"] };
	var RUN_ST = { queued: "排队中", running: "正在分析", completed: "已完成", partial: "部分完成", failed: "失败", cancelled: "已取消", interrupted: "已中断" };
	var ORIGIN = { manual: "手动", scheduled: "定时", retry: "补跑" };
	function tag(cls, text) {
		return '<span class="tag ' + cls + '">' + esc(text) + "</span>";
	}
	function usageCell(quota, used) {
		if (quota == null) return '<span class="muted">' + used + " / 不限</span>";
		var pct = quota > 0 ? Math.min(100, Math.round((used * 100) / quota)) : 100;
		var cls = used >= quota ? " full" : pct >= 80 ? " warn" : "";
		return '<span class="usage-bar' + cls + '"><span style="width:' + pct + '%"></span></span><b class="num">' + used + " / " + quota + "</b>";
	}
	function pct(r) {
		return r == null ? "—" : (r * 100).toFixed(r === 1 || r === 0 ? 0 : 1) + "%";
	}
	function rateCls(r) {
		return r == null ? "" : r >= 0.9 ? " ok" : r >= 0.7 ? " warn" : " full";
	}
	function rateCell(sc) {
		if (!sc || sc.success_rate == null)
			return '<span class="faint" title="暂无已结束的运行">—</span>';
		return (
			'<span class="usage-bar rate' + rateCls(sc.success_rate) + '"><span style="width:' + Math.round(sc.success_rate * 100) + '%"></span></span><b class="num" title="完成 ' + sc.completed + " / 已结束 " + sc.finished + '">' + pct(sc.success_rate) + "</b>"
		);
	}
	function pager(id, p) {
		var pages = Math.max(1, Math.ceil(p.total / p.page_size));
		return (
			'<div class="panel-foot"><span class="muted small">共 ' + p.total + ' 条</span><span class="spacer"></span><div class="pager"><button id="' + id +
			'-prev"' + (p.page <= 1 ? " disabled" : "") + '>上一页</button><span class="pg">第 ' + p.page + " / " + pages +
			' 页</span><button id="' + id + '-next"' + (p.page >= pages ? " disabled" : "") + ">下一页</button></div></div>"
		);
	}
	function bindPager(id, st0, reload) {
		var pv = $(id + "-prev"), nx = $(id + "-next");
		if (pv) pv.onclick = function () { st0.page = Math.max(1, st0.page - 1); reload(); };
		if (nx) nx.onclick = function () { st0.page += 1; reload(); };
	}
	function copyText(text) {
		if (navigator.clipboard && navigator.clipboard.writeText) {
			return navigator.clipboard.writeText(text).then(function () { toast("已复制"); }, function () { toast("复制失败，请手动选择复制", true); });
		}
		toast("当前环境不支持一键复制，请手动选择复制", true);
	}

	// ---------------- 概览 ----------------
	function loadOverview() {
		api("/admin/overview").then(renderOverview).catch(showErr);
	}
	function kpi(label, num, desc) {
		return '<div class="kpi-card"><span class="kpi-label">' + esc(label) + '</span><span class="kpi-num">' + esc(num) + '</span><span class="kpi-desc">' + esc(desc || "") + "</span></div>";
	}
	function renderOverview(o) {
		var html =
			'<div class="page-head"><div><div class="page-eyebrow">01 / OVERVIEW</div><h2>运行与额度概览</h2><div class="sub">邀请码注册账号的运行额度消耗、邀请码状态与队列压力。数据生成于 ' + esc(dt16(o.generated_at)) + '（北京时间）。</div></div><div class="spacer"></div><button id="ov-refresh">刷新</button></div>';
		html +=
			'<div class="adm-kpis">' +
			kpi("注册账号", o.users.invited, "试用账号 " + o.users.trial + " · 已暂停 " + o.users.blocked) +
			kpi("邀请码", o.invites.total, "可用 " + o.invites.active + " · 已用尽 " + o.invites.exhausted + " · 过期 " + o.invites.expired + " · 作废 " + o.invites.revoked) +
			kpi("邀请账号已用次数", o.runs.invited_charged, "额度合计 " + o.runs.quota_total + " · 额度用尽账号 " + o.users.exhausted) +
			kpi("当前队列", o.runs.queued + " / " + o.runs.running, "排队中 / 正在分析") +
			kpi(
				"总体成功率",
				pct(o.success.overall.success_rate),
				o.success.overall.finished
					? "完成 " + o.success.overall.completed + " / 已结束 " + o.success.overall.finished + " · 邀请账号 " + pct(o.success.invited.success_rate)
					: "暂无已结束的运行",
			) +
			"</div>";
		var max = 1;
		o.daily.forEach(function (d) { max = Math.max(max, d.manual + d.scheduled + d.retry); });
		var bars = "";
		o.daily.forEach(function (d) {
			var tot = d.manual + d.scheduled + d.retry;
			function h(n) { return Math.round((n * 130) / max); }
			bars += '<div class="adm-bar" title="' + esc(d.date) + "：手动 " + d.manual + " / 定时 " + d.scheduled + " / 补跑 " + d.retry + " / 失败 " + d.failed + '"><div class="val">' + (tot || "") + '</div><div class="stack"><div class="seg-m" style="height:' + h(d.manual) + 'px"></div><div class="seg-s" style="height:' + h(d.scheduled) + 'px"></div><div class="seg-r" style="height:' + h(d.retry) + 'px"></div></div><div class="lbl">' + esc(d.date.slice(5)) + "</div></div>";
		});
		html += '<div class="adm-grid"><div class="panel"><div class="panel-head"><h3>近 14 天运行量</h3></div><div class="adm-bars">' + bars + '</div><div class="adm-legend"><span><i style="background:var(--accent)"></i>手动</span><span><i style="background:#5e8bff;opacity:.55"></i>定时</span><span><i style="background:var(--line-strong)"></i>补跑（不计额度）</span></div></div>';
		html += '<div class="panel"><div class="panel-head"><h3>已用次数排行</h3></div><div class="table-wrap"><table><thead><tr><th>账号</th><th>用量</th><th>状态</th></tr></thead><tbody>';
		if (!o.top_users.length) html += '<tr><td colspan="3" class="empty">暂无运行记录</td></tr>';
		o.top_users.forEach(function (u) {
			html += "<tr><td>" + esc(u.username) + (u.account_type === "trial" ? " " + tag("plain", "试用") : "") + "</td><td>" + usageCell(u.run_quota, u.runs_used) + "</td><td>" + (u.run_blocked ? tag("fail", "已暂停") : tag("ok", "正常")) + "</td></tr>";
		});
		html += "</tbody></table></div></div></div>";
		var ov = o.success.overall;
		html += '<div class="panel" style="margin-top:16px"><div class="panel-head"><h3>各账号成功率</h3><span class="meta">成功率 = 完成 ÷（完成 + 部分完成 + 失败 + 中断）；取消的运行与补跑不计入。总体：完成 ' + ov.completed + "，部分完成 " + ov.partial + "，失败 " + ov.failed + "，中断 " + ov.interrupted + "，取消 " + ov.cancelled + '</span></div><div class="table-wrap"><table><thead><tr><th>账号</th><th class="num">已结束</th><th class="num">完成</th><th class="num">部分完成</th><th class="num">失败</th><th class="num">中断</th><th class="num">取消</th><th>成功率</th></tr></thead><tbody>';
		if (!o.success.users.length) html += '<tr><td colspan="8" class="empty">暂无运行记录</td></tr>';
		o.success.users.forEach(function (u) {
			html += "<tr><td>" + esc(u.username) + (u.account_type === "trial" ? " " + tag("plain", "试用") : "") + '</td><td class="num">' + u.finished + '</td><td class="num">' + u.completed + '</td><td class="num">' + u.partial + '</td><td class="num">' + u.failed + '</td><td class="num">' + u.interrupted + '</td><td class="num">' + u.cancelled + "</td><td>" + rateCell(u) + "</td></tr>";
		});
		html += '<tr class="sum-row"><td><b>总体</b></td><td class="num">' + ov.finished + '</td><td class="num">' + ov.completed + '</td><td class="num">' + ov.partial + '</td><td class="num">' + ov.failed + '</td><td class="num">' + ov.interrupted + '</td><td class="num">' + ov.cancelled + "</td><td>" + rateCell(ov) + "</td></tr>";
		html += "</tbody></table></div></div>";
		$("tab-overview").innerHTML = html;
		$("ov-refresh").onclick = loadOverview;
	}

	// ---------------- 邀请码 ----------------
	function loadInvites() {
		var s = st.inv;
		api("/admin/invites" + qs({ status: s.status, query: s.query, page: s.page })).then(function (d) {
			s.data = d;
			renderInvites();
		}).catch(showErr);
	}
	function renderInvites() {
		var s = st.inv, d = s.data;
		var html = '<div class="page-head"><div><div class="page-eyebrow">02 / INVITE CODES</div><h2>邀请码</h2><div class="sub">每个邀请码可注册指定数量的账号，并限定每个注册账号可运行的次数（手动与定时运行各计 1 次，补跑不计）。</div></div><div class="spacer"></div><button id="inv-new" class="primary">生成邀请码</button></div>';
		html += '<div class="panel"><div class="adm-filters"><input id="inv-q" placeholder="搜索邀请码或备注" value="' + esc(s.query) + '"><select id="inv-st"><option value="">全部状态</option>';
		Object.keys(INV_ST).forEach(function (k) { html += '<option value="' + k + '"' + (s.status === k ? " selected" : "") + ">" + INV_ST[k][1] + "</option>"; });
		html += '</select><button id="inv-go">查询</button></div><div class="table-wrap"><table><thead><tr><th>邀请码</th><th>状态</th><th>注册账号</th><th class="num">每账号额度</th><th class="num">账号已用合计</th><th>有效期至</th><th>备注</th><th>创建时间</th><th class="act">操作</th></tr></thead><tbody>';
		if (!d.items.length) html += '<tr><td colspan="9" class="empty">暂无邀请码，点击右上角“生成邀请码”</td></tr>';
		d.items.forEach(function (r) {
			var sc = INV_ST[r.status] || ["na", r.status];
			html += "<tr><td><span class=\"code-chip\">" + esc(r.code) + '</span> <button class="link inv-copy" data-code="' + esc(r.code) + '">复制</button></td><td>' + tag(sc[0], sc[1]) + (r.blocked_users ? ' <span class="small muted">暂停 ' + r.blocked_users + "</span>" : "") + '</td><td class="num">' + r.used_count + " / " + r.max_uses + '</td><td class="num">' + (r.max_runs == null ? "不限" : r.max_runs) + '</td><td class="num">' + r.runs_used_total + "</td><td>" + (r.expires_at ? esc(dt16(r.expires_at)) : '<span class="faint">永久</span>') + "</td><td>" + esc(r.note || "—") + "</td><td>" + esc(dt16(r.created_at)) + '</td><td class="act"><span class="row-actions">';
			if (r.used_count > 0) html += '<button class="link inv-users" data-id="' + r.id + '">查看账号</button>';
			if (r.status === "revoked") html += '<button class="link inv-restore" data-id="' + r.id + '">恢复</button>';
			else html += '<button class="link danger-link inv-revoke" data-id="' + r.id + '" data-used="' + r.used_count + '">作废</button>';
			html += "</span></td></tr>";
		});
		html += "</tbody></table></div>" + pager("inv", d) + "</div>";
		$("tab-invites").innerHTML = html;
		$("inv-new").onclick = openCreateInvite;
		function go() { s.query = $("inv-q").value.trim(); s.status = $("inv-st").value; s.page = 1; loadInvites(); }
		$("inv-go").onclick = go;
		$("inv-q").onkeydown = function (e) { if (e.key === "Enter") go(); };
		$("inv-st").onchange = go;
		bindPager("inv", s, loadInvites);
		Array.prototype.forEach.call(document.querySelectorAll(".inv-copy"), function (b) { b.onclick = function () { copyText(b.dataset.code); }; });
		Array.prototype.forEach.call(document.querySelectorAll(".inv-users"), function (b) {
			b.onclick = function () { st.usr.inviteId = b.dataset.id; st.usr.page = 1; st.usr.query = ""; st.usr.status = ""; st.usr.type = ""; switchTab("users"); };
		});
		Array.prototype.forEach.call(document.querySelectorAll(".inv-restore"), function (b) {
			b.onclick = function () {
				api("/admin/invites/" + b.dataset.id + "/restore", { method: "POST", json: {} }).then(function (r) {
					toast("邀请码已恢复" + (r.unblocked_users ? "，解除 " + r.unblocked_users + " 个账号的暂停" : ""));
					loadInvites();
				}).catch(showErr);
			};
		});
		Array.prototype.forEach.call(document.querySelectorAll(".inv-revoke"), function (b) {
			b.onclick = function () {
				var used = Number(b.dataset.used);
				confirmModal("作废邀请码", "作废后该码不能再用于注册。", "确认作废", true, function (btn) {
					var chk = $("rv-block");
					api("/admin/invites/" + b.dataset.id + "/revoke", { method: "POST", json: { block_users: !!(chk && chk.checked) } }).then(function (r) {
						closeModal();
						toast("已作废" + (r.blocked_users ? "，暂停 " + r.blocked_users + " 个账号的运行" : ""));
						loadInvites();
					}).catch(function (e) { btn.disabled = false; showErr(e); });
				}, used > 0 ? '<label class="check-label"><input type="checkbox" id="rv-block"> 同时暂停该码已注册的 ' + used + " 个账号的运行（可在恢复邀请码时一并解除；历史结果仍可查看）</label>" : "");
			};
		});
	}
	function openCreateInvite() {
		setModal(
			'<div class="modal-mask"><div class="modal narrow" role="dialog" aria-modal="true"><div class="modal-head"><h2>生成邀请码</h2><p>留空“有效天数”表示永久有效，留空“每账号运行次数”表示不限次数。</p></div><div class="modal-body"><div class="form-grid">' +
				'<label class="field"><span>生成数量（1–100）</span><input id="ic-count" type="number" min="1" max="100" value="1"></label>' +
				'<label class="field"><span>每码可注册账号数</span><input id="ic-uses" type="number" min="1" max="1000" value="1"></label>' +
				'<label class="field"><span>有效天数（注册截止）</span><input id="ic-days" type="number" min="1" max="3650" placeholder="如 30，留空永久"></label>' +
				'<label class="field"><span>每账号运行次数（含定时）</span><input id="ic-runs" type="number" min="1" max="100000" placeholder="如 50，留空不限"></label>' +
				'<label class="field wide"><span>备注（可选，≤128 字）</span><input id="ic-note" maxlength="128" placeholder="例如：渠道A 11月批次"></label>' +
				'</div><div id="ic-result"></div></div><div class="foot"><span class="spacer"></span><button id="ic-cancel">关闭</button><button id="ic-ok" class="primary">生成</button></div></div></div>',
		);
		$("ic-cancel").onclick = closeModal;
		$("ic-ok").onclick = function () {
			var b = $("ic-ok");
			function num(id) { var v = $(id).value.trim(); return v === "" ? null : Number(v); }
			b.disabled = true;
			api("/admin/invites", { method: "POST", json: { count: num("ic-count"), max_uses: num("ic-uses"), valid_days: num("ic-days"), max_runs: num("ic-runs"), note: $("ic-note").value.trim() } }).then(function (r) {
				var codes = r.items.map(function (i) { return i.code; });
				$("ic-result").innerHTML = '<div class="banner ok" style="margin-top:12px">已生成 ' + codes.length + ' 个邀请码</div><div class="gen-list">' + codes.map(esc).join("<br>") + '</div><div style="margin-top:10px"><button id="ic-copy" class="sm">复制全部</button></div>';
				$("ic-copy").onclick = function () { copyText(codes.join("\n")); };
				b.textContent = "继续生成";
				b.disabled = false;
				loadInvites();
			}).catch(function (e) { b.disabled = false; showErr(e); });
		};
	}

	// ---------------- 注册账号 ----------------
	function loadUsers() {
		var s = st.usr;
		api("/admin/users" + qs({ query: s.query, status: s.status, account_type: s.type, invite_id: s.inviteId, page: s.page })).then(function (d) {
			s.data = d;
			renderUsers();
		}).catch(showErr);
	}
	function renderUsers() {
		var s = st.usr, d = s.data;
		var html = '<div class="page-head"><div><div class="page-eyebrow">03 / REGISTERED ACCOUNTS</div><h2>注册账号</h2><div class="sub">暂停运行只阻止发起与执行筛选，账号仍可登录并查看历史任务与结果。试用账号 <b>livermore</b> 不限次数、不可暂停。</div></div></div>';
		html += '<div class="panel"><div class="adm-filters"><input id="u-q" placeholder="搜索用户名或邀请码" value="' + esc(s.query) + '"><select id="u-st"><option value="">全部状态</option><option value="active"' + (s.status === "active" ? " selected" : "") + '>运行正常</option><option value="blocked"' + (s.status === "blocked" ? " selected" : "") + '>已暂停</option><option value="exhausted"' + (s.status === "exhausted" ? " selected" : "") + '>额度用尽</option></select><select id="u-type"><option value="">全部类型</option><option value="invited"' + (s.type === "invited" ? " selected" : "") + '>邀请注册</option><option value="trial"' + (s.type === "trial" ? " selected" : "") + ">试用账号</option></select>";
		if (s.inviteId) html += '<span class="tag info plain">仅看邀请码 #' + esc(s.inviteId) + ' <button class="link" id="u-clear-inv">清除</button></span>';
		html += '<button id="u-go">查询</button></div><div class="table-wrap"><table><thead><tr><th>账号</th><th>类型</th><th>邀请码</th><th>运行次数（已用 / 额度）</th><th class="num">排队/运行</th><th>成功率</th><th>最近运行</th><th>注册时间</th><th>状态</th><th class="act">操作</th></tr></thead><tbody>';
		if (!d.items.length) html += '<tr><td colspan="10" class="empty">没有符合条件的账号</td></tr>';
		d.items.forEach(function (u) {
			var trial = u.account_type === "trial";
			html += "<tr><td><b>" + esc(u.username) + "</b></td><td>" + (trial ? tag("plain", "试用") : tag("info plain", "邀请")) + "</td><td>" + (u.invite_code ? '<span class="code-chip">' + esc(u.invite_code) + "</span>" : '<span class="faint">—</span>') + "</td><td>" + usageCell(u.run_quota, u.runs_used) + '</td><td class="num">' + u.runs_queued + " / " + u.runs_running + "</td><td>" + rateCell(u.success) + "</td><td>" + esc(dt16(u.last_run_at)) + "</td><td>" + esc(dt16(u.created_at)) + "</td><td>" + (u.run_blocked ? tag("fail", u.blocked_reason === "invite_revoked" ? "暂停（邀请码作废）" : "已暂停") : u.run_quota != null && u.runs_used >= u.run_quota ? tag("warn", "额度用尽") : tag("ok", "正常")) + '</td><td class="act"><span class="row-actions"><button class="link u-runs" data-id="' + u.id + '" data-name="' + esc(u.username) + '">运行记录</button>';
			if (!trial) {
				html += '<button class="link u-quota" data-id="' + u.id + '" data-name="' + esc(u.username) + '" data-quota="' + (u.run_quota == null ? "" : u.run_quota) + '">调整额度</button>';
				html += u.run_blocked ? '<button class="link u-unblock" data-id="' + u.id + '">恢复运行</button>' : '<button class="link danger-link u-block" data-id="' + u.id + '" data-name="' + esc(u.username) + '">暂停运行</button>';
			}
			html += "</span></td></tr>";
		});
		html += "</tbody></table></div>" + pager("usr", d) + "</div>";
		$("tab-users").innerHTML = html;
		function go() { s.query = $("u-q").value.trim(); s.status = $("u-st").value; s.type = $("u-type").value; s.page = 1; loadUsers(); }
		$("u-go").onclick = go;
		$("u-q").onkeydown = function (e) { if (e.key === "Enter") go(); };
		$("u-st").onchange = go;
		$("u-type").onchange = go;
		if ($("u-clear-inv")) $("u-clear-inv").onclick = function () { s.inviteId = ""; s.page = 1; loadUsers(); };
		bindPager("usr", s, loadUsers);
		each(".u-runs", function (b) { b.onclick = function () { openUserRuns(b.dataset.id, b.dataset.name, 1); }; });
		each(".u-block", function (b) {
			b.onclick = function () {
				confirmModal("暂停运行：" + b.dataset.name, "暂停后：不能发起新的筛选，定时任务到点不执行，排队中的运行立即取消，运行中的请求取消。账号仍可登录并查看历史结果。", "确认暂停", true, function (btn) {
					api("/admin/users/" + b.dataset.id + "/block", { method: "POST", json: {} }).then(function () { closeModal(); toast("已暂停运行"); loadUsers(); }).catch(function (e) { btn.disabled = false; showErr(e); });
				});
			};
		});
		each(".u-unblock", function (b) {
			b.onclick = function () {
				api("/admin/users/" + b.dataset.id + "/unblock", { method: "POST", json: {} }).then(function () { toast("已恢复运行"); loadUsers(); }).catch(showErr);
			};
		});
		each(".u-quota", function (b) {
			b.onclick = function () {
				confirmModal("调整额度：" + b.dataset.name, "总额度含已用次数；设为低于已用次数会立即不能再运行。留空表示不限次数。", "保存", false, function (btn) {
					var v = $("q-val").value.trim();
					api("/admin/users/" + b.dataset.id + "/quota", { method: "PATCH", json: { run_quota: v === "" ? null : Number(v) } }).then(function () { closeModal(); toast("额度已更新"); loadUsers(); }).catch(function (e) { btn.disabled = false; showErr(e); });
				}, '<label class="field" style="display:flex;flex-direction:column;gap:5px"><span class="small muted">运行额度（次）</span><input id="q-val" type="number" min="0" max="100000" value="' + esc(b.dataset.quota) + '" placeholder="留空 = 不限"></label>');
			};
		});
	}
	function each(sel, fn) {
		Array.prototype.forEach.call(document.querySelectorAll(sel), fn);
	}
	function openUserRuns(uid, name, page) {
		api("/admin/users/" + uid + "/runs" + qs({ page: page })).then(function (d) {
			var html = '<div class="modal-mask"><div class="modal" role="dialog" aria-modal="true"><div class="modal-head"><h2>运行记录：' + esc(name) + '</h2><p>“计次”表示该运行已被领取执行并占用额度；取消的排队运行与补跑不计次。</p></div><div class="modal-body"><div class="table-wrap"><table><thead><tr><th>#</th><th>来源</th><th>类型</th><th>池/任务</th><th>数据日</th><th>状态</th><th class="num">命中/总数</th><th>计次</th><th>创建时间</th></tr></thead><tbody>';
			if (!d.items.length) html += '<tr><td colspan="9" class="empty">暂无运行</td></tr>';
			d.items.forEach(function (r) {
				html += "<tr><td>" + r.id + "</td><td>" + esc(ORIGIN[r.origin] || r.origin) + "</td><td>" + (r.kind === "etf" ? "ETF" : "股票") + "</td><td>" + esc(r.pool_name || "工作池") + "</td><td>" + esc(r.d_date) + "</td><td>" + esc(RUN_ST[r.status] || r.status) + (r.business_reason && r.status === "cancelled" ? ' <span class="small muted" title="' + esc(r.business_reason) + '">原因</span>' : "") + '</td><td class="num">' + r.matched_count + " / " + r.total_count + "</td><td>" + (r.charged ? "是" : '<span class="faint">否</span>') + "</td><td>" + esc(dt16(r.created_at)) + "</td></tr>";
			});
			var pages = Math.max(1, Math.ceil(d.total / d.page_size));
			html += '</tbody></table></div></div><div class="foot"><span class="muted small">共 ' + d.total + ' 条 · 第 ' + d.page + " / " + pages + ' 页</span><span class="spacer"></span><button id="ur-prev"' + (d.page <= 1 ? " disabled" : "") + '>上一页</button><button id="ur-next"' + (d.page >= pages ? " disabled" : "") + '>下一页</button><button id="ur-close" class="primary">关闭</button></div></div></div>';
			setModal(html);
			$("ur-close").onclick = closeModal;
			$("ur-prev").onclick = function () { openUserRuns(uid, name, d.page - 1); };
			$("ur-next").onclick = function () { openUserRuns(uid, name, d.page + 1); };
		}).catch(showErr);
	}

	// ---------------- 导航与会话 ----------------
	function moveInk() {
		var nav = $("nav"), b = nav.querySelector("button.active"), ink = nav.querySelector(".tab-ink");
		if (!b || !ink) return;
		ink.style.setProperty("--ink-x", b.offsetLeft + "px");
		ink.style.setProperty("--ink-w", b.offsetWidth + "px");
	}
	window.addEventListener("resize", moveInk);
	function switchTab(tab) {
		st.tab = tab;
		each("#nav button", function (b) {
			var on = b.dataset.tab === tab;
			b.classList.toggle("active", on);
			if (on) b.setAttribute("aria-current", "page");
			else b.removeAttribute("aria-current");
		});
		requestAnimationFrame(moveInk);
		["overview", "invites", "users"].forEach(function (t) { $("tab-" + t).classList.toggle("hidden", t !== tab); });
		if (tab === "overview") loadOverview();
		else if (tab === "invites") loadInvites();
		else loadUsers();
	}
	$("nav").addEventListener("click", function (ev) {
		var b = ev.target.closest("button[data-tab]");
		if (b) switchTab(b.dataset.tab);
	});
	$("logout-btn").onclick = function () {
		api("/auth/logout", { method: "POST", json: {} }).catch(function () {}).then(function () { location.replace(HOME); });
	};
	fetch(API + "/auth/session", { credentials: "same-origin" })
		.then(function (r) { return r.json(); })
		.then(function (s) {
			if (!s.authenticated || s.role !== "admin") {
				location.replace(HOME);
				return;
			}
			session = s;
			$("user-label").textContent = s.username;
			$("user-label").setAttribute("data-initial", s.username.slice(0, 1));
			$("admin-view").classList.remove("hidden");
			switchTab("overview");
		})
		.catch(function () { location.replace(HOME); });
})();
