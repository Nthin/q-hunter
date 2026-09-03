#!/usr/bin/env python3
"""q-hunter 模拟盘盘后验证脚本（P0 结构修正上线后）。

对指定交易日执行遗留点 A 的自动化检查（A1~A6 + 归因守恒），输出 PASS/FAIL/WARN/SKIP。
传入完整 DecisionSnapshot 导出文件时，可覆盖未生成 trade 的 blocked/静默失败决策。
只读：不修改任何服务端状态。Python stdlib-only。

用法：
    python postmarket_check.py --date 2026-09-02
    python postmarket_check.py --date 2026-09-02 --base-url http://127.0.0.1:44000 \
        --session-id 5 --decisions-json decisions.json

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
    "ordered",
    "submission_unknown",
    "order_rejected",
    "already_position",
    "capacity_blocked",
    "position_sync_failed",
    "cooldown",
    "open_order_exists",
    "window_blocked",
    "load_guard_blocked",
    "price_invalid",
    "cash_blocked",
    "position_limit_blocked",
    "order_service_no_result",
    "order_gate_blocked",
    "time_stop_exit",
    "idempotent_replay",
}

results: list[tuple[str, str, str]] = []  # (status, item, evidence)


def record(status: str, item: str, evidence: str = "") -> None:
    results.append((status, item, evidence))
    mark = {"PASS": "[PASS]", "FAIL": "[FAIL]", "WARN": "[WARN]", "SKIP": "[SKIP]"}.get(
        status, "[????]"
    )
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


def load_decisions(path: str, *, date_str: str, session_id: int) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    if not isinstance(payload, dict):
        raise ValueError("决策快照文件必须是 JSON object")
    if payload.get("date") != date_str or payload.get("session_id") != session_id:
        raise ValueError(
            "决策快照文件的 date/session_id 与本次检查不一致："
            f"file={payload.get('date')}/{payload.get('session_id')} "
            f"expected={date_str}/{session_id}"
        )
    return [
        row
        for row in _as_items(payload)
        if in_cst_date(row.get("decision_time"), date_str)
    ]


def manifest_value(manifest: dict, dotted_key: str):
    if dotted_key in manifest:
        return manifest[dotted_key]
    root, _, leaf = dotted_key.partition(".")
    nested = manifest.get(root)
    return nested.get(leaf) if isinstance(nested, dict) else None


def main() -> int:
    parser = argparse.ArgumentParser(description="q-hunter 盘后验证")
    parser.add_argument("--date", required=True, help="目标交易日 YYYY-MM-DD（CST）")
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument(
        "--session-id", type=int, default=None, help="默认自动发现活跃 session"
    )
    parser.add_argument(
        "--decisions-json",
        default=None,
        help="完整 DecisionSnapshot 只读导出文件；缺失时 A2 不得给出全量 PASS",
    )
    args = parser.parse_args()

    # ---- Phase 0: 前置 ----
    try:
        health = get_json(args.base_url, "/health")
    except (urllib.error.URLError, OSError) as exc:
        print(f"[FAIL] 服务不可达 {args.base_url} — {exc}")
        return 2
    record(
        "PASS" if health.get("status") == "ok" else "FAIL",
        "A0 服务健康",
        json.dumps(health),
    )

    if args.session_id is not None:
        session_id = args.session_id
        record("PASS", "A0 session 指定", f"id={session_id}")
    else:
        session = discover_active_session(args.base_url)
        if session is None:
            record("FAIL", "A0 活跃 session 发现", "无 status=active 的 session")
            return 1
        session_id = session["id"]
        record(
            "PASS",
            "A0 活跃 session 发现",
            f"id={session_id} status={session.get('status')}",
        )

    detail = get_json(args.base_url, f"/api/paper-trading/sessions/{session_id}")
    manifest = detail.get("input_manifest") or {}

    # ---- 当日交易与完整决策快照 ----
    trades = _as_items(
        get_json(args.base_url, f"/api/paper-trading/sessions/{session_id}/trades")
    )
    today_trades = [
        trade
        for trade in trades
        if in_cst_date(trade.get("submitted_at") or trade.get("created_at"), args.date)
    ]
    today_buys = [trade for trade in today_trades if trade.get("direction") == "buy"]
    today_sells = [trade for trade in today_trades if trade.get("direction") == "sell"]

    full_decision_source = args.decisions_json is not None
    if full_decision_source:
        try:
            decision_snapshots = load_decisions(
                args.decisions_json,
                date_str=args.date,
                session_id=session_id,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            record("FAIL", "A0 完整决策快照读取", str(exc))
            return 2
        record(
            "PASS",
            "A0 完整决策快照读取",
            f"DecisionSnapshot={len(decision_snapshots)}",
        )
    else:
        decision_snapshots = [
            trade["decision_snapshot"]
            for trade in today_buys
            if isinstance(trade.get("decision_snapshot"), dict)
        ]
        record(
            "WARN",
            "A0 完整决策快照缺失",
            "仅能看到 linked trade；无 trade 的 blocked/静默失败决策不可见，A2 不得全量 PASS",
        )

    if not today_trades and not decision_snapshots:
        record("SKIP", "当日无交易/决策（非交易日或无信号）", f"date={args.date}")
    print(
        f"\n当日交易：buy={len(today_buys)} sell={len(today_sells)}；"
        f"决策快照={len(decision_snapshots)} source={'full' if full_decision_source else 'trades-only'}"
    )

    # ---- A1: score 审计活体（当日新快照）----
    if decision_snapshots:
        abr_bad, unknown_cnt, audit_bad = [], 0, []
        checked = 0
        for snapshot in decision_snapshots:
            detail_snapshot = snapshot.get("detail") or {}
            if (
                "independent_triggered_hunt_count" not in detail_snapshot
                and "score_method_audit_ok" not in detail_snapshot
            ):
                continue
            checked += 1
            symbol = snapshot.get("symbol") or "?"
            classes = detail_snapshot.get("score_method_classes") or {}
            for code in ABR_CODES:
                if code in classes and classes[code] != "rule_based":
                    abr_bad.append(f"{symbol}:{code}={classes[code]}")
            unknown_cnt += int(detail_snapshot.get("score_method_unknown_count") or 0)
            if detail_snapshot.get("score_method_audit_ok") is not True:
                audit_bad.append(symbol)
        if checked == 0:
            record("WARN", "A1 score 审计活体", "当日决策均无新审计字段")
        else:
            ok = not abr_bad and unknown_cnt == 0 and not audit_bad
            record(
                "PASS" if ok else "FAIL",
                "A1 score 审计活体",
                f"新快照 {checked} 笔；ABR 非 rule_based: {abr_bad or '无'}；"
                f"unknown 计数合计={unknown_cnt}；audit_ok 异常: {audit_bad or '无'}",
            )

    unknown_triggered = manifest_value(manifest, "score_audit.unknown_triggered")
    if unknown_triggered is not None:
        record(
            "PASS" if unknown_triggered == 0 else "WARN",
            "A1 manifest score_audit.unknown_triggered",
            f"值={unknown_triggered}（最近一次运行）",
        )

    # ---- A2: OPEN/ADD 收口 ----
    actionable_decisions = [
        snapshot
        for snapshot in decision_snapshots
        if snapshot.get("final_action") in ("open", "add")
    ]
    if full_decision_source:
        silent_failures = []
        outcomes = Counter()
        for snapshot in actionable_decisions:
            dispatch = (snapshot.get("detail") or {}).get("dispatch")
            outcome = dispatch.get("outcome") if isinstance(dispatch, dict) else None
            linked_trade_id = snapshot.get("linked_trade_id") or snapshot.get(
                "trade_id"
            )
            if outcome:
                outcomes[outcome] += 1
            if linked_trade_id is None and outcome not in DISPATCH_OUTCOMES:
                silent_failures.append(
                    f"decision={snapshot.get('id')} symbol={snapshot.get('symbol')} "
                    f"time={snapshot.get('decision_time')}"
                )
        record(
            "PASS" if not silent_failures else "FAIL",
            "A2 OPEN/ADD 全量收口",
            f"actionable={len(actionable_decisions)} outcomes={dict(outcomes)}；"
            f"静默失败={silent_failures or '无'}",
        )
    elif today_buys:
        record(
            "WARN",
            "A2 OPEN/ADD 全量收口",
            f"仅核到 linked buy trade={len(today_buys)}；缺少未关联 DecisionSnapshot，不能排除静默失败",
        )
    else:
        record(
            "WARN",
            "A2 OPEN/ADD 全量收口",
            "无完整决策快照且无买单，不能区分无信号与静默失败",
        )

    ed = manifest.get("entry_dispatch") or {}
    if ed:
        blocked = ed.get("blocked") if isinstance(ed.get("blocked"), dict) else {}
        blocked_sum = sum(blocked.values()) + sum(
            value for key, value in ed.items() if key.startswith("blocked.")
        )
        calc = (
            (ed.get("ordered") or 0) + (ed.get("submission_unknown") or 0) + blocked_sum
        )
        actionable = ed.get("actionable")
        cons = actionable is None or actionable == calc
        record(
            "PASS" if cons else "WARN",
            "A2 manifest 守恒 actionable=ordered+submission_unknown+Σblocked",
            f"actionable={actionable} 计算值={calc}（最近一次运行）",
        )
        paf = ed.get("pending_after_finalize")
        record(
            "PASS" if paf == 0 else "FAIL",
            "A2 pending_after_finalize=0",
            f"值={paf}（最近一次运行）",
        )
    else:
        record("SKIP", "A2 manifest entry_dispatch", "input_manifest 无该键")

    # ---- A3: 槽位 ----
    positions = _as_items(
        get_json(args.base_url, f"/api/paper-trading/sessions/{session_id}/positions")
    )
    pos_syms = {p.get("symbol") for p in positions if p.get("symbol")}
    slot = manifest.get("entry_slot") or {}
    if slot:
        max_pos = slot.get("max_positions")
        occupied = slot.get("occupied")
        query_ok = slot.get("query_ok")
        if query_ok is not True:
            record(
                "FAIL" if query_ok is False else "WARN",
                "A3 槽位 query_ok",
                f"query_ok={query_ok} failed_stage={slot.get('failed_stage')}（必须明确读回 true）",
            )
        else:
            over = occupied is not None and max_pos is not None and occupied > max_pos
            record(
                "PASS" if not over else "WARN",
                "A3 槽位 occupied ≤ max_positions",
                f"occupied={occupied} max={max_pos} positions={len(pos_syms)} query_ok={query_ok}"
                + ("（历史超限未消化：卖出成交后应降回）" if over else ""),
            )
    else:
        record(
            "WARN",
            "A3 槽位 manifest",
            "input_manifest 无 entry_slot（当日 daily/intraday 尚未运行？）",
        )

    if slot and slot.get("query_ok") is True:
        slot_positions = set(slot.get("positions") or [])
        open_buy_symbols = set(slot.get("open_or_uncertain_buy_symbols") or [])
        expected_occupied = len(slot_positions | open_buy_symbols)
        record(
            "PASS" if slot.get("occupied") == expected_occupied else "FAIL",
            "A4 entry_slot occupied 集合守恒",
            f"occupied={slot.get('occupied')} union={expected_occupied} "
            f"positions={len(slot_positions)} open_or_uncertain={len(open_buy_symbols)}",
        )

    # ---- A4: §6 守恒 ----
    raw = manifest_value(manifest, "signal_ensemble.raw_triggered")
    independent = manifest_value(manifest, "signal_ensemble.independent_triggered")
    suppressed = manifest_value(manifest, "signal_ensemble.mutex_suppressed")
    if None not in (raw, independent, suppressed):
        record(
            "PASS" if raw == independent + suppressed else "WARN",
            "A4 raw=independent+mutex_suppressed",
            f"raw={raw} independent={independent} suppressed={suppressed}（最近一次运行）",
        )
    else:
        record("SKIP", "A4 manifest signal_ensemble", "无完整计数键")

    # ---- A5: mutex 族语义（仅新代码快照）----
    if decision_snapshots:
        abr_multi, abr_family_bad, single_family_open = [], [], []
        new_snapshot_count = 0
        for snapshot in decision_snapshots:
            snapshot_detail = snapshot.get("detail") or {}
            raw_count = snapshot_detail.get("raw_triggered_hunt_count")
            independent_count = snapshot_detail.get("independent_triggered_hunt_count")
            if raw_count is None or independent_count is None:
                continue
            new_snapshot_count += 1
            entry_thesis = snapshot_detail.get("entry_thesis") or {}
            raw_codes = (
                snapshot_detail.get("raw_trigger_codes")
                or entry_thesis.get("raw_trigger_codes")
                or []
            )
            abr_triggered = [code for code in raw_codes if code in ABR_CODES]
            suppressed_codes = (
                snapshot_detail.get("mutex_suppressed_trigger_codes") or []
            )
            symbol = snapshot.get("symbol") or "?"
            if len(abr_triggered) >= 2 and not (
                raw_count > independent_count and suppressed_codes
            ):
                abr_multi.append(symbol)

            families = (
                snapshot_detail.get("triggered_signal_families")
                or entry_thesis.get("independent_signal_families")
                or []
            )
            if abr_triggered and families.count(ABR_FAMILY) != 1:
                abr_family_bad.append(f"{symbol}:{families}")
            # 单族 OPEN/ADD 门槛按各自配置门槛判定（计划 §3.2：open/add 分别用
            # min_triggered_hunts_for_open / min_triggered_hunts_for_add，均按独立族数）。
            # group 4 只配 open=2，add 缺省=1（signal_aggregator._coerce_min_triggered）；
            # 快照无门槛键时回退 open=2 / add=1，避免把合法单族 ADD 误报为违规。
            action = snapshot.get("final_action")
            if action == "open":
                min_independent = snapshot_detail.get("min_triggered_hunts_for_open", 2)
            elif action == "add":
                min_independent = snapshot_detail.get("min_triggered_hunts_for_add", 1)
            else:
                min_independent = None
            if min_independent is not None and independent_count < min_independent:
                single_family_open.append(symbol)
        if new_snapshot_count == 0:
            record("SKIP", "A5 mutex 族语义", "当日无新代码快照（含独立族字段）")
        else:
            record(
                "PASS" if not abr_multi and not abr_family_bad else "FAIL",
                "A5 ABR 同族去重",
                f"新快照={new_snapshot_count}；未压制={abr_multi or '无'}；族计数异常={abr_family_bad or '无'}",
            )
            record(
                "PASS" if not single_family_open else "FAIL",
                "A5 单族不满足 open/add 各自 min 门槛",
                f"独立族数低于对应触发门槛仍 OPEN/ADD 的: {single_family_open or '无'}",
            )

    # ---- A6: time stop ----
    time_stop_sells = []
    time_stop_bad = []
    for trade in today_sells:
        snapshot = trade.get("decision_snapshot") or {}
        snapshot_detail = snapshot.get("detail") or {}
        time_stop = snapshot_detail.get("time_stop")
        if trade.get("trigger_strategy_code") == "intraday_time_stop" or time_stop:
            time_stop_sells.append(trade)
            if not isinstance(time_stop, dict) or not {
                "holding_trading_days",
                "calendar_source",
            }.issubset(time_stop):
                time_stop_bad.append(
                    f"trade={trade.get('id')} symbol={trade.get('symbol')}"
                )

    calendar_status = manifest.get("time_stop_calendar_status")
    calendar_coverage = manifest.get("time_stop_calendar_coverage_complete")
    calendar_skipped = manifest.get("time_stop_skipped_calendar_unavailable")
    if calendar_status in ("ok", "available"):
        calendar_ok = calendar_coverage is True and calendar_skipped is False
        record(
            "PASS" if calendar_ok else "FAIL",
            "A6 time_stop 日历状态",
            f"status={calendar_status} source={manifest.get('time_stop_calendar_source')} "
            f"coverage={calendar_coverage} skipped={calendar_skipped}",
        )
    elif calendar_status is not None:
        fail_closed = calendar_skipped is True and not time_stop_sells
        record(
            "PASS" if fail_closed else "FAIL",
            "A6 time_stop 日历不可用 fail-closed",
            f"status={calendar_status} skipped={calendar_skipped} time_stop_sells={len(time_stop_sells)}",
        )
    else:
        record(
            "SKIP", "A6 time_stop 日历状态", "input_manifest 无 time_stop_calendar_* 键"
        )

    if time_stop_sells:
        record(
            "PASS" if not time_stop_bad else "FAIL",
            "A6 time-stop 卖单 detail 可读回",
            f"time_stop_sells={len(time_stop_sells)} 字段异常={time_stop_bad or '无'}",
        )

    # ---- 归因守恒 ----
    try:
        attr = get_json(
            args.base_url,
            f"/api/paper-trading/sessions/{session_id}/strategy-attribution",
        )
        cov = attr.get("coverage") or {}
        gd = cov.get("gross_pnl_delta")
        nd = cov.get("net_pnl_delta")
        ok = abs(gd or 0) < 1e-6 and abs(nd or 0) < 1e-6
        record(
            "PASS" if ok else "FAIL",
            "归因守恒 delta=0",
            f"gross_delta={gd} net_delta={nd} attributed={cov.get('attributed_trade_count')} "
            f"unattributed={cov.get('unattributed_trade_count')} reasons={cov.get('unattributed_reasons')}",
        )
    except Exception as exc:  # noqa: BLE001 — 归因端点异常不应中断其余报告
        record("WARN", "归因守恒", f"查询失败: {exc}")

    # ---- 汇总 ----
    summary = Counter(status for status, _, _ in results)
    print("\n===== 汇总 =====")
    print(
        f"PASS={summary['PASS']} FAIL={summary['FAIL']} WARN={summary['WARN']} SKIP={summary['SKIP']}"
    )
    if summary["FAIL"]:
        print(
            "\n存在 FAIL 项：按计划 §5.3 失败即阻断处理，收集证据（trade id / manifest 计数）后上报。"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
