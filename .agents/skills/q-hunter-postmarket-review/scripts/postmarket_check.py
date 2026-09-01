#!/usr/bin/env python3
"""q-hunter 模拟盘盘后验证脚本（P0 结构修正上线后）。

对指定交易日执行遗留点 A 的自动化检查（A1~A5 + 归因守恒），输出 PASS/FAIL/WARN/SKIP。
只读：不修改任何服务端状态。Python stdlib-only。

用法：
    python postmarket_check.py --date 2026-09-02
    python postmarket_check.py --date 2026-09-02 --base-url http://192.168.100.2:44000 --session-id 5

退出码：0=全部通过或正常跳过；1=存在 FAIL（P0 阻断项）；2=环境/网络错误。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone

DEFAULT_BASE = "http://192.168.100.2:44000"
ABR_CODES = (
    "impact_sweep_recovery",
    "liquidity_crash_recovery",
    "intraday_execution_follow",
)
ABR_FAMILY = "abr_tick"
DISPATCH_OUTCOMES = {
    "ordered", "submission_unknown", "order_rejected", "already_position",
    "capacity_blocked", "position_sync_failed", "cooldown", "open_order_exists",
    "window_blocked", "load_guard_blocked", "price_invalid", "cash_blocked",
    "position_limit_blocked", "order_service_no_result", "order_gate_blocked",
    "time_stop_exit", "idempotent_replay",
}

results: list[tuple[str, str, str]] = []  # (status, item, evidence)


def record(status: str, item: str, evidence: str = "") -> None:
    results.append((status, item, evidence))
    mark = {"PASS": "[PASS]", "FAIL": "[FAIL]", "WARN": "[WARN]", "SKIP": "[SKIP]"}.get(status, "[????]")
    print(f"{mark} {item}" + (f" — {evidence}" if evidence else ""))


def get_json(base: str, path: str, timeout: int = 15) -> dict | list:
    url = base.rstrip("/") + path
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _as_items(payload) -> list[dict]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "trades", "positions"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


def in_cst_date(iso_str: str | None, date_str: str) -> bool:
    """判断 UTC ISO 时间是否落在指定 CST 日期（CST=UTC+8）。"""
    if not iso_str:
        return False
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except ValueError:
        return False
    cst = dt.astimezone(timezone.utc).timestamp() + 8 * 3600
    cst_date = datetime.fromtimestamp(cst, tz=timezone.utc).strftime("%Y-%m-%d")
    return cst_date == date_str


def discover_active_session(base: str) -> dict | None:
    payload = get_json(base, "/api/paper-trading/sessions")
    for s in _as_items(payload):
        if s.get("status") == "active":
            return s
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="q-hunter 盘后验证")
    parser.add_argument("--date", required=True, help="目标交易日 YYYY-MM-DD（CST）")
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument("--session-id", type=int, default=None, help="默认自动发现活跃 session")
    args = parser.parse_args()

    # ---- Phase 0: 前置 ----
    try:
        health = get_json(args.base_url, "/health")
    except (urllib.error.URLError, OSError) as exc:
        print(f"[FAIL] 服务不可达 {args.base_url} — {exc}")
        return 2
    record("PASS" if health.get("status") == "ok" else "FAIL", "A0 服务健康", json.dumps(health))

    if args.session_id is not None:
        session_id = args.session_id
        record("PASS", "A0 session 指定", f"id={session_id}")
    else:
        session = discover_active_session(args.base_url)
        if session is None:
            record("FAIL", "A0 活跃 session 发现", "无 status=active 的 session")
            return 1
        session_id = session["id"]
        record("PASS", "A0 活跃 session 发现", f"id={session_id} status={session.get('status')}")

    detail = get_json(args.base_url, f"/api/paper-trading/sessions/{session_id}")
    manifest = detail.get("input_manifest") or {}

    # ---- 当日交易 ----
    trades = _as_items(get_json(args.base_url, f"/api/paper-trading/sessions/{session_id}/trades"))
    today_trades = [t for t in trades if in_cst_date(t.get("submitted_at") or t.get("created_at"), args.date)]
    today_buys = [t for t in today_trades if t.get("direction") == "buy"]
    today_sells = [t for t in today_trades if t.get("direction") == "sell"]
    if not today_trades:
        record("SKIP", "当日无交易（非交易日或未产生订单）", f"date={args.date}")
        for item in ("A1 score 审计活体", "A2 OPEN/ADD 收口", "A5 mutex 族语义", "A6 time stop"):
            record("SKIP", item, "当日无数据")
    print(f"\n当日交易：buy={len(today_buys)} sell={len(today_sells)}")

    # ---- A1: score 审计活体（当日新快照）----
    if today_buys:
        abr_bad, unknown_cnt, audit_bad = [], 0, []
        checked = 0
        for t in today_buys:
            snap = t.get("decision_snapshot") or {}
            det = snap.get("detail") or {}
            if not det.get("independent_triggered_hunt_count") and not det.get("score_method_audit_ok"):
                continue  # 非新代码快照（不应出现）
            checked += 1
            classes = det.get("score_method_classes") or {}
            for code in ABR_CODES:
                if code in classes and classes[code] != "rule_based":
                    abr_bad.append(f"{t['symbol']}:{code}={classes[code]}")
            unknown_cnt += int(det.get("score_method_unknown_count") or 0)
            if det.get("score_method_audit_ok") is not True:
                audit_bad.append(t["symbol"])
        if checked == 0:
            record("WARN", "A1 score 审计活体", "当日买单均无新审计字段（快照可能来自旧代码，需确认部署）")
        else:
            ok = not abr_bad and unknown_cnt == 0 and not audit_bad
            record("PASS" if ok else "FAIL", "A1 score 审计活体",
                   f"新快照 {checked} 笔；ABR 非 rule_based: {abr_bad or '无'}；unknown 计数合计={unknown_cnt}；audit_ok 异常: {audit_bad or '无'}")
        score_audit = manifest.get("score_audit") or {}
        if score_audit:
            u = score_audit.get("unknown_triggered")
            record("PASS" if u == 0 else "WARN", "A1 manifest score_audit.unknown_triggered", f"值={u}（最近一次运行）")

    # ---- A2: OPEN/ADD 收口 ----
    if today_buys:
        no_dispatch, old_code = [], []
        for t in today_buys:
            snap = t.get("decision_snapshot") or {}
            det = snap.get("detail") or {}
            # 新代码标记：评估期写入的独立族字段或 dispatch。
            # 注意 entry_thesis 不算——T6 rebuild 会给旧快照回填 entry_thesis。
            new_code = any(
                k in det for k in ("dispatch", "independent_triggered_hunt_count")
            )
            if not new_code:
                # 旧代码快照（部署前产生）：无 dispatch 属预期，不计失败
                old_code.append(t["symbol"])
                continue
            disp = det.get("dispatch")
            if not (isinstance(disp, dict) and disp.get("outcome") in DISPATCH_OUTCOMES):
                no_dispatch.append(f"{t['symbol']}(trade={t['id']})")
        # 新代码快照的买单必须有明确收口；旧代码快照单独提示
        record("PASS" if not no_dispatch else "FAIL", "A2 OPEN/ADD 收口（新代码快照）",
               f"当日买单 {len(today_buys)} 笔（新代码 {len(today_buys)-len(old_code)} / 旧代码 {len(old_code)}）；"
               f"无 dispatch outcome: {no_dispatch or '无'}"
               + ("；旧代码快照无 dispatch 属部署前预期" if old_code else ""))

    ed = manifest.get("entry_dispatch") or {}
    if ed:
        blocked_sum = sum(v for k, v in ed.items() if k.startswith("blocked."))
        calc = (ed.get("ordered") or 0) + (ed.get("submission_unknown") or 0) + blocked_sum
        actionable = ed.get("actionable")
        cons = actionable is None or actionable == calc
        record("PASS" if cons else "WARN", "A2 manifest 守恒 actionable=ordered+submission_unknown+Σblocked",
               f"actionable={actionable} 计算值={calc}（最近一次运行）")
        paf = ed.get("pending_after_finalize")
        record("PASS" if paf == 0 else "FAIL", "A2 pending_after_finalize=0", f"值={paf}（最近一次运行）")
    else:
        record("SKIP", "A2 manifest entry_dispatch", "input_manifest 无该键")

    # ---- A3: 槽位 ----
    positions = _as_items(get_json(args.base_url, f"/api/paper-trading/sessions/{session_id}/positions"))
    pos_syms = {p.get("symbol") for p in positions if p.get("symbol")}
    slot = manifest.get("entry_slot") or {}
    if slot:
        max_pos = slot.get("max_positions")
        occupied = slot.get("occupied")
        query_ok = slot.get("query_ok")
        if query_ok is False:
            record("FAIL", "A3 槽位 query_ok", f"query_ok=false failed_stage={slot.get('failed_stage')}（broker 查询失败不得静默）")
        else:
            over = occupied is not None and max_pos is not None and occupied > max_pos
            record("PASS" if not over else "WARN", "A3 槽位 occupied ≤ max_positions",
                   f"occupied={occupied} max={max_pos} positions={len(pos_syms)} query_ok={query_ok}"
                   + ("（历史超限未消化：卖出成交后应降回）" if over else ""))
    else:
        record("WARN", "A3 槽位 manifest", "input_manifest 无 entry_slot（当日 daily/intraday 尚未运行？）")

    # ---- A4: §6 守恒 ----
    se = manifest.get("signal_ensemble") or {}
    if se:
        raw = se.get("raw_triggered") or 0
        ind = se.get("independent_triggered") or 0
        sup = se.get("mutex_suppressed") or 0
        record("PASS" if raw == ind + sup else "WARN", "A4 raw=independent+mutex_suppressed",
               f"raw={raw} independent={ind} suppressed={sup}（最近一次运行）")
    else:
        record("SKIP", "A4 manifest signal_ensemble", "无该键")

    # ---- A5: mutex 族语义（仅新代码快照）----
    if today_buys:
        abr_multi, single_family_open, new_snap = [], [], 0
        for t in today_buys:
            det = (t.get("decision_snapshot") or {}).get("detail") or {}
            raw_n = det.get("raw_triggered_hunt_count")
            ind_n = det.get("independent_triggered_hunt_count")
            if raw_n is None or ind_n is None:
                continue
            new_snap += 1
            abr_triggered = [c for c in (det.get("raw_trigger_codes") or det.get("entry_thesis", {}).get("raw_trigger_codes") or []) if c in ABR_CODES]
            if len(abr_triggered) >= 2:
                if not (raw_n > ind_n and (det.get("mutex_suppressed_trigger_codes") or det.get("entry_thesis", {}).get("raw_trigger_codes"))):
                    abr_multi.append(t["symbol"])
            fams = det.get("triggered_signal_families") or det.get("entry_thesis", {}).get("independent_signal_families") or []
            if ind_n is not None and ind_n < 2 and t.get("decision_snapshot", {}).get("final_action") in ("open", "add"):
                single_family_open.append(t["symbol"])
        if new_snap == 0:
            record("SKIP", "A5 mutex 族语义", "当日无新代码快照（含独立族字段）")
        else:
            record("PASS" if not abr_multi else "FAIL", "A5 ABR 同族去重",
                   f"新代码快照 {new_snap} 笔；多 ABR 触发但未去重的快照: {abr_multi or '无'}")
            record("PASS" if not single_family_open else "FAIL", "A5 单族不得 OPEN（min=2 按独立族）",
                   f"independent<2 却 OPEN 的: {single_family_open or '无'}")

    # ---- A6: time stop ----
    if today_sells:
        ts_ok, ts_bad = 0, []
        for t in today_sells:
            det = (t.get("decision_snapshot") or {}).get("detail") or {}
            ts = det.get("time_stop") or det.get("entry_thesis") or {}
            # time-stop 卖单决策 detail 里的字段（详见计划 T5）；无字段则跳过该笔
            if "holding_trading_days" in json.dumps(det):
                ts_ok += 1
        cal = manifest.get("time_stop_calendar_status")
        if cal is not None:
            record("PASS" if cal == "available" else "WARN", "A6 time_stop 日历状态",
                   f"status={cal} source={manifest.get('time_stop_calendar_source')} "
                   f"coverage={manifest.get('time_stop_calendar_coverage_complete')} skipped={manifest.get('time_stop_skipped_calendar_unavailable')}")
        else:
            record("SKIP", "A6 time_stop 日历状态", "input_manifest 无 time_stop_calendar_* 键")
        record("PASS" if ts_ok or not today_sells else "WARN", "A6 time-stop 卖单 detail 可读回",
               f"当日卖单 {len(today_sells)} 笔，含 holding_trading_days 字段 {ts_ok} 笔（人工抽查入口）")

    # ---- 归因守恒 ----
    try:
        attr = get_json(args.base_url, f"/api/paper-trading/sessions/{session_id}/strategy-attribution")
        cov = attr.get("coverage") or {}
        gd = cov.get("gross_pnl_delta")
        nd = cov.get("net_pnl_delta")
        ok = gd == 0 and nd == 0
        record("PASS" if ok else "FAIL", "归因守恒 delta=0",
               f"gross_delta={gd} net_delta={nd} attributed={cov.get('attributed_trade_count')} "
               f"unattributed={cov.get('unattributed_trade_count')} reasons={cov.get('unattributed_reasons')}")
    except Exception as exc:  # noqa: BLE001 — 归因端点异常不应中断其余报告
        record("WARN", "归因守恒", f"查询失败: {exc}")

    # ---- 汇总 ----
    summary = Counter(status for status, _, _ in results)
    print("\n===== 汇总 =====")
    print(f"PASS={summary['PASS']} FAIL={summary['FAIL']} WARN={summary['WARN']} SKIP={summary['SKIP']}")
    if summary["FAIL"]:
        print("\n存在 FAIL 项：按计划 §5.3 失败即阻断处理，收集证据（trade id / manifest 计数）后上报。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
