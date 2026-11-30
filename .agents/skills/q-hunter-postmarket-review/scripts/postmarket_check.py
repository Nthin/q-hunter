#!/usr/bin/env python3
"""q-hunter 模拟盘盘后验证脚本（P0 结构修正上线后）。

对指定交易日执行遗留点 A 的自动化检查（A1~A6 + 归因守恒），输出 PASS/FAIL/WARN/SKIP。
传入完整 DecisionSnapshot 导出文件时，可覆盖未生成 trade 的 blocked/静默失败决策。
只读：不修改任何服务端状态。Python stdlib-only。

用法：
    python postmarket_check.py --date 2026-09-02
    python postmarket_check.py --date 2026-09-02 --base-url http://127.0.0.1:44000 \
        --session-id 5 --decisions-json decisions.json

退出码：0=无 FAIL（仍可能有 WARN/未知项，不等于全项验收）；1=存在结构契约失败，需核对实体证据后定级；2=环境/网络错误。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import UTC, datetime, timezone
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from daily_bar_audit import assess_daily_bars
from frozen_evidence import (
    check_freeze,
    cumulative_rows,
    decision_rows,
    instant,
    local_day,
    read_object,
    same_scope,
    session_row,
    target_manifest,
)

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
    "no_sellable_qty",
    "uncertain_sell_blocked",
    "limit_up_hold_expired",
}
# pending_dispatch 不在上列中。EXIT/REDUCE 结束后仍为该值或缺失，即未收口。

results: list[tuple[str, str, str]] = []  # (status, item, evidence)


def record(status: str, item: str, evidence: str = "") -> None:
    results.append((status, item, evidence))
    mark = {"PASS": "[PASS]", "FAIL": "[FAIL]", "WARN": "[WARN]", "SKIP": "[SKIP]"}.get(
        status, "[????]"
    )
    print(f"{mark} {item}" + (f" — {evidence}" if evidence else ""))


# 默认超时 90s：bridge 不可达时 /positions、/sweep/status 等端点会各自等待
# bridge connect timeout（30s / 60s / 180s）后才返回，15s 会让脚本中途崩溃。
def get_json(base: str, path: str, timeout: int = 90) -> dict | list:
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
    return decision_rows(read_object(Path(path)), date_str, session_id)


def manifest_value(manifest: dict, dotted_key: str):
    if dotted_key in manifest:
        return manifest[dotted_key]
    root, _, leaf = dotted_key.partition(".")
    nested = manifest.get(root)
    return nested.get(leaf) if isinstance(nested, dict) else None


def as_finite_number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if isfinite(result) else None


def decision_generation(snapshot: dict) -> dict:
    detail = snapshot.get("detail") or {}
    generation = detail.get("config_generation") if isinstance(detail, dict) else None
    return generation if isinstance(generation, dict) else {}


def implementation_known(generation: dict) -> bool:
    impl = generation.get("implementation") or {}
    hashes = [
        (impl.get(k) or {}).get("sha256") for k in ("behavior_source", "data_source")
    ]
    return impl.get("status") == "known" and all(
        isinstance(h, str) and len(h) == 64 and set(h) <= set("0123456789abcdef")
        for h in hashes
    )


def decision_audit_summary(rows: list[dict]) -> dict:
    """按决策实体/唯一时点分别统计；字段缺失不转为空，结果与调度 partial 不混同。"""
    unique = {r.get("id"): r for r in rows if r.get("id") is not None}
    field_states = Counter()
    strategy_states = defaultdict(Counter)
    ticks, unevaluated_ticks, field_unknown_ticks = set(), set(), set()
    unevaluated_rows = 0
    intraday_rows = 0
    incomplete_weak_exits = []
    for row in unique.values():
        detail = row.get("detail") or {}
        un = detail.get("unevaluated_hunt_codes")
        state = (
            "missing"
            if "unevaluated_hunt_codes" not in detail
            else "invalid"
            if not isinstance(un, list)
            else "nonempty"
            if un
            else "empty"
        )
        field_states[state] += 1
        for h in row.get("hunt_signals") or detail.get("hunt_signals") or []:
            strategy_states[h.get("strategy_code", "unknown")][
                h.get("status", "unknown")
            ] += 1
        try:
            dt = datetime.fromisoformat(str(row["decision_time"]))
            if dt.tzinfo is None:
                continue
            local = dt.astimezone(ZoneInfo("Asia/Shanghai"))
        except (KeyError, ValueError):
            continue
        hm = local.hour * 60 + local.minute
        if not (570 <= hm < 690 or 780 <= hm < 900):
            continue
        tick = dt.astimezone(UTC).isoformat()
        ticks.add(tick)
        intraday_rows += 1
        if state in {"missing", "invalid"}:
            field_unknown_ticks.add(tick)
        elif un:
            unevaluated_rows += 1
            unevaluated_ticks.add(tick)
        dispatch = detail.get("dispatch") or {}
        aggregate_action = (
            detail.get("aggregate_action")
            or dispatch.get("original_final_action")
            or row.get("final_action")
        )
        no_signal = detail.get("decision_branch") == "no_effective_hunt" or str(
            row.get("reason_summary") or ""
        ).startswith("无有效 hunt 触发")
        if un and no_signal and aggregate_action in {"exit", "reduce"}:
            incomplete_weak_exits.append(row.get("id"))
    return {
        "rows": len(rows),
        "unique_decisions": len(unique),
        "duplicate_or_unidentified_rows": len(rows) - len(unique),
        "unevaluated_field_states": dict(field_states),
        "intraday_decision_rows": intraday_rows,
        "intraday_rows_with_unevaluated": unevaluated_rows,
        "unique_intraday_ticks": len(ticks),
        "ticks_with_any_unevaluated": len(unevaluated_ticks),
        "ticks_with_unknown_audit": len(field_unknown_ticks),
        "ticks_with_any_unevaluated_ratio": len(unevaluated_ticks) / len(ticks)
        if ticks
        else None,
        "scheduling_partial": "unknown_from_decisions; use cycle manifest/logs",
        "strategy_status_counts": {
            k: dict(v) for k, v in sorted(strategy_states.items())
        },
        "incomplete_weak_exit_candidates": incomplete_weak_exits,
        "policy": "全部已评估但无触发仍允许既定弱信号退出；horizon不是最低持有期；最终EXIT须核对原动作和真实卖单",
    }


def verify_raw_hashes(index: dict, raw_root: Path) -> dict:
    """读回实际字节再比较，哈希字段存在不等于证据匹配。"""
    recorded = (index.get("evidence") or {}).get("raw_sha256")
    checked, errors = 0, []
    if not isinstance(recorded, dict) or not recorded:
        return {"ok": False, "checked": 0, "errors": ["raw_sha256 missing or empty"]}
    for key, files in recorded.items():
        try:
            day, session = key.split("/")
            directory = raw_root / (day.replace("-", "") + "-" + session)
            if not isinstance(files, dict) or not files:
                errors.append(f"{key}: no recorded hashes")
                continue
            for name, expected in files.items():
                path = directory / name
                try:
                    with path.open("rb") as f:
                        digest = hashlib.file_digest(f, "sha256").hexdigest()
                    checked += 1
                    if digest != expected:
                        errors.append(f"{key}/{name}: sha256 mismatch")
                except OSError as exc:
                    errors.append(f"{key}/{name}: {type(exc).__name__}")
        except (ValueError, TypeError):
            errors.append(f"{key}: invalid source mapping")
    return {"ok": checked > 0 and not errors, "checked": checked, "errors": errors}


def fee_status(trade: dict) -> str:
    fees = trade.get("execution_fees")
    return str(fees.get("status") or "missing") if isinstance(fees, dict) else "missing"


def load_index(path: str) -> dict:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("index 必须是 JSON object")
    return payload


def audit_actionable_closure(
    decisions: list[dict],
    trades: list[dict],
    session_id: int,
    *,
    trade_source_known: bool = True,
):
    """有效买单链接或合法 outcome 可收口；错误链接另行报错，不能掩盖静默失败。"""
    trade_map = {trade["id"]: trade for trade in trades}
    outcomes = Counter()
    silent_failures = []
    invalid_links = []
    for snapshot in decisions:
        dispatch = (snapshot.get("detail") or {}).get("dispatch")
        outcome = dispatch.get("outcome") if isinstance(dispatch, dict) else None
        linked_id = snapshot.get("linked_trade_id") or snapshot.get("trade_id")
        linked = trade_map.get(linked_id)
        valid_link = bool(
            linked
            and linked.get("direction") == "buy"
            and linked.get("symbol") == snapshot.get("symbol")
            and linked.get("session_id") == session_id
        )
        evidence = f"decision={snapshot.get('id')} symbol={snapshot.get('symbol')} time={snapshot.get('decision_time')}"
        if outcome:
            outcomes[outcome] += 1
        if linked_id is not None and not valid_link and trade_source_known:
            invalid_links.append(f"{evidence} linked_trade_id={linked_id}")
        if (
            not valid_link
            and (linked_id is None or trade_source_known)
            and outcome not in DISPATCH_OUTCOMES
        ):
            silent_failures.append(evidence)
    return outcomes, silent_failures, invalid_links


def audit_queue_cancellations(
    decisions,
    trades,
    day,
    sid,
    max_age,
    *,
    orders_complete,
    slot,
    cycle_at=None,
    capital=None,
):
    """对每张已受理撤单反向校验，不能只验证碰巧有 expired 枚举的决策。"""
    failures, gaps, actual = [], [], []
    later_outcomes = Counter()
    accepted = defaultdict(list)
    buys = [
        r
        for r in trades
        if r.get("session_id") == sid
        and r.get("direction") == "buy"
        and local_day(r.get("created_at")) == day
    ]
    for r in buys:
        extra = r.get("extra") or {}
        start = instant(r.get("submitted_at") or r.get("created_at"))
        if extra.get("open_buy_cancel_reason") != "limit_up_hold_timeout":
            if (
                extra.get("limit_up_buy_hold") is True
                and r.get("order_status")
                in (
                    "submitted",
                    "pending",
                    "pending_new",
                    "partially_filled",
                    "pending_cancel",
                )
                and max_age is not None
                and start
                and local_day(cycle_at) == day
                and (instant(cycle_at) - start).total_seconds() >= max_age
            ):
                gaps.append(
                    f"trade={r['id']} 上一完成周期已达时限且仍在途，缺超时撤单受理凭据"
                )
            continue
        at = instant(extra.get("open_buy_cancel_requested_at"))
        rid, symbol = r["id"], r["symbol"]
        if not at and extra.get("open_buy_cancel_submission_status") != "accepted":
            gaps.append(f"trade={rid} 已尝试撤单但未见受理，不能证明该证券禁买")
            continue
        if not (
            extra.get("limit_up_buy_hold") is True
            and at
            and start
            and local_day(extra.get("open_buy_cancel_requested_at")) == day
            and extra.get("open_buy_cancel_submission_status") == "accepted"
        ):
            failures.append(f"trade={rid} 无同日涨停撤单受理证据")
            continue
        age = (at - start).total_seconds()
        if max_age is None:
            gaps.append(f"trade={rid} 缺当日撤单时限")
        elif age < max_age:
            failures.append(f"trade={rid} 提前撤单 {age:.0f}/{max_age}s")
        accepted[symbol].append(at)
        later = [
            b["id"]
            for b in buys
            if b["symbol"] == symbol
            and b["id"] != rid
            and instant(b.get("submitted_at") or b.get("created_at")) >= at
        ]
        if later:
            failures.append(f"trade={rid} 受理后有新买单 {later}")
        terminal = r.get("order_status")
        if terminal not in ("cancelled", "partially_cancelled"):
            gaps.append(f"trade={rid} 实际终态待核 {terminal}")
        owned, working = (
            slot.get("positions"),
            slot.get("open_or_uncertain_buy_symbols"),
        )
        occupied = (
            (symbol in set(owned) | set(working))
            if slot.get("query_ok") is True
            and isinstance(owned, list)
            and isinstance(working, list)
            else None
        )
        if occupied is None:
            gaps.append(f"trade={rid} 缺可验证的槽位快照")
        elif (
            not instant(cycle_at)
            or local_day(cycle_at) != day
            or instant(cycle_at) < at
        ):
            gaps.append(f"trade={rid} 槽位观察早于受理或缺有效时点")
        elif symbol in working and not any(
            b["id"] != rid
            and b["symbol"] == symbol
            and b.get("order_status")
            not in {
                "filled",
                "cancelled",
                "partially_cancelled",
                "rejected",
                "price_rejected",
                "expired",
            }
            for b in buys
        ):
            gaps.append(
                f"trade={rid} 槽位快照仍列在途，未找到可解释它的另一笔在途单，需核对终态时点"
            )
        cap = capital or {}
        positions = cap.get("position_snapshot")
        eod_qty = None
        if (
            cap.get("session_id") == sid
            and cap.get("trade_date") == day
            and isinstance(positions, dict)
        ):
            eod_qty = (
                as_finite_number((positions.get(symbol) or {}).get("qty"))
                if symbol in positions
                else 0
            )
        if occupied is False and eod_qty is not None and eod_qty > 0:
            gaps.append(
                f"trade={rid} 日末仍持有 {eod_qty:g} 股但槽位快照无该票，需核对快照时点"
            )
        actual.append(
            {
                "trade": rid,
                "symbol": symbol,
                "age_seconds": round(age),
                "accepted_at": at.isoformat(),
                "terminal": terminal,
                "later_buys": later,
                "occupied_at_snapshot": occupied,
                "held_at_slot_snapshot": symbol in owned
                if isinstance(owned, list)
                else None,
                "working_at_slot_snapshot": symbol in working
                if isinstance(working, list)
                else None,
                "end_of_day_quantity": eod_qty,
            }
        )
    expired = 0
    for r in decisions:
        d = (r.get("detail") or {}).get("dispatch") or {}
        # decision_time 是评估分钟；记录可能先创建、后受理撤单，最后才写 dispatch。
        # resolved_at 才是派单收口时间（现网精确到秒）。缺失或精度重叠不推定先后。
        resolved = instant(d.get("resolved_at"))
        clock = (
            resolved or instant(r.get("created_at")) or instant(r.get("decision_time"))
        )
        times = accepted.get(r["symbol"], [])
        after = bool(clock and any(t <= clock for t in times))
        outcome = d.get("outcome")
        if after:
            later_outcomes[outcome or "missing"] += 1
            if outcome in {"ordered", "submission_unknown"}:
                failures.append(
                    f"decision={r['id']} {r['symbol']} 撤单受理后仍派买单: {outcome}"
                )
        if outcome != "limit_up_hold_expired":
            continue
        expired += 1
        if not after:
            msg = f"decision={r['id']} {r['symbol']} 无先于派单的受理记录"
            if not orders_complete or (
                times
                and (
                    not clock
                    or not resolved
                    or any(t.replace(microsecond=0) == resolved for t in times)
                )
            ):
                gaps.append(msg)
            else:
                failures.append(msg)
    return {
        "status": "FAIL"
        if failures
        else "WARN"
        if gaps or (not orders_complete and expired)
        else "PASS"
        if actual
        else "SKIP",
        "expired_decisions": expired,
        "post_accept_outcomes": dict(later_outcomes),
        "accepted_orders": actual,
        "failures": failures[:5],
        "unknown": gaps[:5],
    }


def valid_time_stop_snapshot(trade: dict, trades: list[dict]) -> bool:
    """核验 time-stop 卖单所展示的快照确属该笔入场买单。"""
    snapshot = trade.get("decision_snapshot") or {}
    detail = (snapshot.get("detail") or {}).get("time_stop")
    if not isinstance(detail, dict) or not {
        "holding_trading_days",
        "calendar_source",
    }.issubset(detail):
        return False
    buy = next(
        (row for row in trades if row.get("id") == detail.get("entry_buy_trade_id")),
        None,
    )
    if (
        not buy
        or buy.get("direction") != "buy"
        or (buy.get("symbol"), buy.get("session_id"))
        != (trade.get("symbol"), trade.get("session_id"))
    ):
        return False
    entry_snapshot = buy.get("decision_snapshot") or {}
    return bool(
        snapshot.get("decision_time")
        and snapshot.get("decision_time") == entry_snapshot.get("decision_time")
        and snapshot.get("final_action") in {"open", "add"}
        and (
            "exit_trade_id" not in detail or detail["exit_trade_id"] == trade.get("id")
        )
    )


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
    parser.add_argument(
        "--index-json",
        default=None,
        help="由 rebuild_postmarket_index.py 重建的累计索引；缺失时 A11 不得 PASS",
    )
    parser.add_argument(
        "--raw-root",
        type=Path,
        default=Path("docs/harness/postmarket-evidence/raw"),
        help="A11逐文件读回原始证据的目录",
    )
    args = parser.parse_args()
    results.clear()

    # 往日可完全离线复跑。只有采集当日且没有本地目录时才允许从 API 看当前态。
    historical = args.date != datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    prefix = args.date.replace("-", "") + "-session-"
    dirs = sorted(
        p
        for p in args.raw_root.glob(prefix + "*")
        if p.is_dir() and p.name[len(prefix) :].isdigit()
    )
    session_id = args.session_id
    if session_id is None and len(dirs) == 1:
        session_id = int(dirs[0].name[len(prefix) :])
    if session_id is None and (historical or dirs):
        record("WARN", "A0 目标日会话", "没有唯一冻结会话；不拿当前 active 会话补证")
        return 2
    if session_id is None:
        session = discover_active_session(args.base_url)
        if session is None:
            record("FAIL", "A0 活跃会话", "无 active 会话")
            return 2
        session_id = session["id"]
    directory = args.raw_root / (prefix + str(session_id))
    offline = directory.is_dir() or historical
    freeze, detail, manifest, trades = {}, {}, {}, []
    orders_known = False
    try:
        if offline:
            record(
                "SKIP", "A0 实时服务健康", "按目标日冻结证据离线复跑，不访问当前服务"
            )
            sp, tp, fp = (
                directory / n
                for n in ("session.json", "trades.json", "daily-freeze.json")
            )
            detail = session_row(read_object(sp), session_id) if sp.exists() else {}
            trades = cumulative_rows(read_object(tp), session_id) if tp.exists() else []
            freeze = read_object(fp) if fp.exists() else {}
            if fp.exists():
                same_scope(freeze, args.date, session_id, "daily-freeze")
            if fp.exists() and tp.exists():
                today_frozen = check_freeze(freeze, args.date, session_id, trades, None)
                orders_known = True
            manifest = target_manifest(freeze, detail, args.date)
            if not orders_known:
                record(
                    "WARN",
                    "A0 按日冻结未知",
                    "缺当日冻结或累计订单，不能确认当日无委托",
                )
            canonical = directory / "decisions.json"
            if canonical.is_file():
                if args.decisions_json and not canonical.samefile(args.decisions_json):
                    with (
                        canonical.open("rb") as f,
                        Path(args.decisions_json).open("rb") as other,
                    ):
                        if (
                            hashlib.file_digest(f, "sha256").digest()
                            != hashlib.file_digest(other, "sha256").digest()
                        ):
                            raise ValueError("指定的决策与目标日冻结原件 SHA-256 不同")
                args.decisions_json = str(canonical)
        else:
            health = get_json(args.base_url, "/health")
            record(
                "PASS" if health.get("status") == "ok" else "FAIL",
                "A0 服务健康",
                json.dumps(health),
            )
            detail = get_json(
                args.base_url, f"/api/paper-trading/sessions/{session_id}"
            )
            manifest = detail.get("input_manifest") or {}
            trades = cumulative_rows(
                get_json(
                    args.base_url, f"/api/paper-trading/sessions/{session_id}/trades"
                ),
                session_id,
            )
            record(
                "WARN",
                "A0 当日尚无冻结",
                "实时订单 DTO 不含撤单受理凭据；不得作历史验收",
            )
    except (OSError, ValueError) as exc:
        record("FAIL", "A0 证据读取", str(exc))
        return 2
    record(
        "PASS",
        "A0 session 指定",
        f"id={session_id} source={'local' if offline else 'live'}",
    )
    today_trades = (
        today_frozen
        if orders_known
        else [r for r in trades if local_day(r["created_at"]) == args.date]
    )
    today_buys = [r for r in today_trades if r.get("direction") == "buy"]
    today_sells = [r for r in today_trades if r.get("direction") == "sell"]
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
        if orders_known:
            try:
                today_trades = check_freeze(
                    freeze, args.date, session_id, trades, decision_snapshots
                )
            except ValueError as exc:
                record("FAIL", "A0 当日冻结与原件冲突", str(exc))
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
        record(
            "SKIP" if orders_known and full_decision_source else "WARN",
            "目标日交易/决策分母",
            "已证均为空"
            if orders_known and full_decision_source
            else "来源不足，不能断言无交易或无决策",
        )
    if "2026-11-30" <= args.date <= "2026-12-25":
        capital = freeze.get("daily_capital") or {}
        cap_ok = (
            capital.get("session_id") == session_id
            and capital.get("trade_date") == args.date
            and all(
                as_finite_number(capital.get(k)) is not None
                for k in ("cash", "portfolio_value")
            )
            and isinstance(capital.get("position_snapshot"), (dict, list))
        )
        record(
            "PASS" if orders_known and full_decision_source and cap_ok else "WARN",
            "独立窗口 · 仅登记原始材料",
            f"完整决策={full_decision_source} 按日订单={orders_known} 当日现金/库存={cap_ok}；缺决策时盘口/资金再分配不可判定，不按日试参",
        )
    print(
        f"\n当日交易：buy={len(today_buys)} sell={len(today_sells)}；"
        f"决策快照={len(decision_snapshots)} source={'full' if full_decision_source else 'trades-only'}"
    )

    # 日级信号时点固定为 CST 15:00，不拿盘中帧、当前数据库或委托结果替代。
    if full_decision_source:
        close_stamp = datetime.fromisoformat(args.date + "T15:00:00+08:00")
        rows = (
            {
                "symbol": r["symbol"],
                "bar": detail.get("daily_bar_input"),
                "factors": detail.get("factor_snapshot"),
                "hunts": r.get("hunt_signals"),
            }
            for r in decision_snapshots
            if instant(r.get("decision_time")) == close_stamp
            for detail in [r.get("detail") or {}]
            if "market_data_quality" not in detail
        )
        checked = assess_daily_bars(
            args.date,
            session_id,
            manifest.get("daily_perf") or {},
            manifest.get("daily_bars_runtime") or {},
            rows,
        )
        record(
            {"PARTIAL": "WARN", "UNKNOWN": "WARN"}.get(
                checked["status"], checked["status"]
            ),
            "A1d 盘后策略实际行情日期",
            json.dumps(checked, ensure_ascii=False),
        )
    else:
        record("WARN", "A1d 盘后策略实际行情日期", "无完整目标日决策，不能验收")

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
        outcomes, silent_failures, invalid_links = audit_actionable_closure(
            actionable_decisions,
            trades,
            session_id,
            trade_source_known=not offline or tp.is_file(),
        )
        queue = audit_queue_cancellations(
            actionable_decisions,
            today_trades,
            args.date,
            session_id,
            as_finite_number(
                (manifest.get("limit_up_hold_cancel") or {}).get("max_age_seconds")
            ),
            orders_complete=orders_known,
            slot=manifest.get("entry_slot") or {},
            cycle_at=manifest.get("last_intraday_tick_completed_at"),
            capital=freeze.get("daily_capital"),
        )
        record(
            queue["status"], "O5 涨停排队撤单", json.dumps(queue, ensure_ascii=False)
        )
        record(
            "FAIL"
            if silent_failures or invalid_links or queue["status"] == "FAIL"
            else "WARN"
            if queue["status"] == "WARN" or not orders_known
            else "PASS",
            "A2 OPEN/ADD 全量收口",
            f"actionable={len(actionable_decisions)} outcomes={dict(outcomes)}；"
            f"静默失败={silent_failures or '无'}；错误链接={invalid_links or '无'}",
        )
        exit_rows = [
            snapshot
            for snapshot in decision_snapshots
            if snapshot.get("final_action") in {"exit", "reduce"}
        ]
        exit_missing = []
        exit_outcomes = Counter()
        for snapshot in exit_rows:
            dispatch = (snapshot.get("detail") or {}).get("dispatch")
            outcome = dispatch.get("outcome") if isinstance(dispatch, dict) else None
            if outcome:
                exit_outcomes[outcome] += 1
            if outcome not in DISPATCH_OUTCOMES or outcome == "pending_dispatch":
                exit_missing.append(
                    f"decision={snapshot.get('id')} symbol={snapshot.get('symbol')} outcome={outcome or 'missing'}"
                )
        # X1 防空集（2026-10-20 实测反例）：当日 10 笔卖单成交但 exit/reduce=0，
        # A2x 空集 PASS。X3 修复后 time-stop/avoid 退出派单被合并进
        # hold/block_new_entry 行（写往 detail.dispatch.action="exit"），
        # final_action 不再标识退出。因此必须反向核对：当日每笔卖单要么被
        # exit/reduce 行覆盖，要么能在全部决策的 detail.dispatch 里追溯到
        # 自己的 trade_id；否则判 FAIL（空集不得作为退出侧收口的证据）。
        # 注意范围限定 today_sells（当日提交的卖单），不是累计 trades（其中
        # 含历史日期成交，不可能出现在当日决策里）。
        unlinked_sells = []
        if today_sells:
            dispatch_trade_ids = set()
            for snapshot in decision_snapshots:
                dispatch = (snapshot.get("detail") or {}).get("dispatch")
                if isinstance(dispatch, dict) and dispatch.get("trade_id") is not None:
                    dispatch_trade_ids.add(int(dispatch["trade_id"]))
            exit_row_linked = {
                int(s.get("linked_trade_id"))
                for s in exit_rows
                if s.get("linked_trade_id") is not None
            }
            for trade in today_sells:
                tid = int(trade.get("id"))
                if tid not in dispatch_trade_ids and tid not in exit_row_linked:
                    unlinked_sells.append(f"trade={tid} symbol={trade.get('symbol')}")
        record(
            "FAIL"
            if exit_missing or unlinked_sells
            else "PASS"
            if orders_known
            else "WARN",
            "A2x EXIT/REDUCE 派单收口",
            f"exit/reduce={len(exit_rows)} outcomes={dict(exit_outcomes)}；"
            f"未收口={len(exit_missing)}；当日卖单={len(today_sells)}，"
            f"无可追溯派单的卖单={len(unlinked_sells)}"
            f"（样例={unlinked_sells[:5] or '无'}；追踪口径=exit行linked_trade_id"
            f"∪任意行detail.dispatch.trade_id，X1 防空集）",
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
        if not isinstance(actionable, int):
            record(
                "WARN",
                "A2 manifest 守恒 actionable=ordered+submission_unknown+Σblocked",
                f"actionable={actionable} 计算值={calc}；缺失/非整数不得按守恒 PASS",
            )
        else:
            record(
                "PASS" if actionable == calc else "FAIL",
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
    positions = (
        _as_items(
            read_object(directory / "positions.json")
            if (directory / "positions.json").is_file()
            else {}
        )
        if offline
        else _as_items(
            get_json(
                args.base_url, f"/api/paper-trading/sessions/{session_id}/positions"
            )
        )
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
            occupied_valid = isinstance(occupied, int) and occupied >= 0
            max_valid = isinstance(max_pos, int) and max_pos > 0
            over = occupied_valid and max_valid and occupied > max_pos
            if not occupied_valid or not max_valid:
                record(
                    "FAIL",
                    "A3 槽位 occupied ≤ max_positions",
                    f"query_ok=true 但 occupied={occupied} max={max_pos} 不可验证",
                )
            else:
                record(
                    "PASS" if not over else "FAIL",
                    "A3 槽位 occupied ≤ max_positions",
                    f"occupied={occupied} max={max_pos} positions={len(pos_syms)} query_ok={query_ok}",
                )
    else:
        record(
            "WARN",
            "A3 槽位 manifest",
            "input_manifest 无 entry_slot（当日 daily/intraday 尚未运行？）",
        )

    if slot and slot.get("query_ok") is True:
        raw_positions = slot.get("positions")
        raw_open_buys = slot.get("open_or_uncertain_buy_symbols")
        if not isinstance(raw_positions, list) or not isinstance(raw_open_buys, list):
            record(
                "FAIL",
                "A4 entry_slot occupied 集合守恒",
                f"query_ok=true 但 positions={type(raw_positions).__name__} "
                f"open_or_uncertain_buy_symbols={type(raw_open_buys).__name__} 不可读回",
            )
        else:
            slot_positions = set(raw_positions)
            open_buy_symbols = set(raw_open_buys)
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
            if not valid_time_stop_snapshot(trade, trades):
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

    # ---- A7: 风险执行状态（观察，不触发任何交易动作）----
    risk_state = manifest.get("risk_state")
    if not isinstance(risk_state, dict):
        record(
            "WARN",
            "A7 风险执行状态",
            "input_manifest 无 risk_state；无法证明预算/风险声明的实际接线与账户口径",
        )
    else:
        risk_status = str(risk_state.get("status") or "unknown")
        current_equity = as_finite_number(risk_state.get("current_equity"))
        baseline_equity = as_finite_number(risk_state.get("baseline_equity"))
        budget = as_finite_number(risk_state.get("max_loss_budget"))
        source = risk_state.get("account_source")
        triggered = risk_state.get("triggered")
        enforcement = risk_state.get("risk_budget_enforcement")
        risk_ok = (
            risk_status in {"disabled", "active", "triggered"}
            and source not in {None, "unavailable"}
            and current_equity is not None
            and baseline_equity is not None
            and budget is not None
        )
        record(
            "PASS" if risk_ok else "WARN",
            "A7 风险执行状态",
            f"status={risk_status} source={source} baseline={baseline_equity} "
            f"equity={current_equity} budget={budget} triggered={triggered} "
            f"declared_enforcement={enforcement}",
        )
        if enforcement == "not_verified":
            record(
                "WARN",
                "A7 risk_budget 声明接线",
                "检测到声明字段但未验证执行读取；不得把非空配置当作风控已生效",
            )
        if triggered is True:
            record(
                "WARN",
                "A7 预算触发后的持仓保护",
                f"trigger_action={risk_state.get('trigger_action')} "
                f"open_position_protection={risk_state.get('open_position_protection_after_trigger')}",
            )

    # ---- A8: 费用与真实净收益 ----
    filled_trades = [
        trade
        for trade in trades
        if int(as_finite_number(trade.get("filled_quantity")) or 0) > 0
        and in_cst_date(
            trade.get("filled_at")
            or trade.get("updated_at")
            or trade.get("submitted_at"),
            args.date,
        )
    ]
    if not filled_trades:
        record("SKIP", "A8 费用完整性", "当日无可确认成交，费用分母不适用")
    else:
        fee_counts = Counter(fee_status(trade) for trade in filled_trades)
        actual_count = sum(fee_counts[key] for key in ("actual", "confirmed_zero"))
        record(
            "PASS" if actual_count == len(filled_trades) else "WARN",
            "A8 成交费用来源",
            f"filled={len(filled_trades)} fee_status={dict(fee_counts)}；"
            "缺失/估算费用阻断真实净收益调参裁决，不阻断结构检查",
        )
        closed_sells = [
            trade
            for trade in filled_trades
            if trade.get("direction") == "sell" and trade.get("gross_pnl") is not None
        ]
        lifecycle_complete = [
            trade
            for trade in closed_sells
            if fee_status(trade) in {"actual", "confirmed_zero"}
            and trade.get("realized_fee_coverage") == "full_lifecycle"
            and as_finite_number(trade.get("net_pnl")) is not None
        ]
        record(
            "PASS" if len(lifecycle_complete) == len(closed_sells) else "WARN",
            "A8 CLOSED 双边费用与净收益",
            f"closed_sell={len(closed_sells)} full_lifecycle_fee_and_net={len(lifecycle_complete)}；"
            "单边卖出佣金不能证明 net PnL",
        )

    # ---- A9: 当日全局 entry funnel ----
    funnel = manifest.get("entry_funnel")
    latest_funnel = funnel.get("latest") if isinstance(funnel, dict) else None
    if (
        not isinstance(latest_funnel, dict)
        or latest_funnel.get("trade_date") != args.date
    ):
        record(
            "WARN",
            "A9 全局 entry funnel",
            "manifest 缺少目标交易日的持久化 funnel；不得仅用最近一次 entry_dispatch 代表全天",
        )
    elif not full_decision_source:
        record(
            "WARN",
            "A9 全局 entry funnel",
            "缺少完整 DecisionSnapshot，无法独立重算并读回目标日 funnel",
        )
    else:
        expected: dict[str, Counter] = defaultdict(Counter)
        unique_opportunities = set()
        for snapshot in actionable_decisions:
            action = str(snapshot.get("final_action"))
            detail_snapshot = snapshot.get("detail") or {}
            dispatch = (
                detail_snapshot.get("dispatch")
                if isinstance(detail_snapshot, dict)
                else {}
            )
            outcome = (
                dispatch.get("outcome") if isinstance(dispatch, dict) else "missing"
            )
            expected[action][outcome] += 1
            thesis = (
                detail_snapshot.get("entry_thesis")
                if isinstance(detail_snapshot, dict)
                else {}
            )
            primary = (
                (thesis.get("primary_trigger") if isinstance(thesis, dict) else None)
                or detail_snapshot.get("top_hunt_code")
                or "unknown"
            )
            unique_opportunities.add((snapshot.get("symbol"), action, primary))
        persisted = latest_funnel.get("by_action_outcome")
        expected_plain = {key: dict(value) for key, value in expected.items()}
        funnel_ok = (
            isinstance(persisted, dict)
            and persisted == expected_plain
            and latest_funnel.get("actionable_count") == len(actionable_decisions)
            and latest_funnel.get("unique_opportunity_count")
            == len(unique_opportunities)
        )
        record(
            "PASS" if funnel_ok else "FAIL",
            "A9 全局 entry funnel 读回守恒",
            f"persisted={persisted} expected={expected_plain} "
            f"actionable={latest_funnel.get('actionable_count')}/{len(actionable_decisions)} "
            f"unique_opportunity={latest_funnel.get('unique_opportunity_count')}/{len(unique_opportunities)}",
        )

    if full_decision_source:
        audit = decision_audit_summary(decision_snapshots)
        if args.decisions_json:
            with Path(args.decisions_json).open("rb") as source:
                audit["source_sha256"] = hashlib.file_digest(
                    source, "sha256"
                ).hexdigest()
        record(
            "WARN"
            if audit["duplicate_or_unidentified_rows"]
            or audit["incomplete_weak_exit_candidates"]
            else "PASS",
            "A9x 决策行/唯一周期/评估覆盖分开统计",
            json.dumps(audit, ensure_ascii=False),
        )

    # ---- A10: 行为配置代际 ----
    manifest_generation = manifest.get("config_generation")
    manifest_generation_ok = (
        isinstance(manifest_generation, dict)
        and isinstance(manifest_generation.get("generation_id"), str)
        and len(str(manifest_generation.get("fingerprint") or "")) == 64
        and isinstance(manifest_generation.get("config"), dict)
    )
    record(
        "PASS"
        if manifest_generation_ok
        else "WARN"
        if not manifest_generation and offline
        else "FAIL",
        "A10 session 行为配置代际",
        f"generation_id={(manifest_generation or {}).get('generation_id') if isinstance(manifest_generation, dict) else None} "
        f"fingerprint={(manifest_generation or {}).get('fingerprint') if isinstance(manifest_generation, dict) else None}",
    )
    if isinstance(manifest_generation, dict):
        known = implementation_known(manifest_generation)
        record(
            "PASS"
            if known
            else "FAIL"
            if int(manifest_generation.get("schema_version") or 0) >= 2
            else "WARN",
            "A10 行为与数据源码可追溯",
            f"implementation_known={known} deployment={manifest_generation.get('deployment')}；旧代际只能证明配置标签相同，禁止反填当前版本",
        )
    if full_decision_source:
        generations = Counter()
        unknown = []
        implementation_unknown = 0
        for snapshot in actionable_decisions:
            generation = decision_generation(snapshot)
            generation_id = generation.get("generation_id")
            implementation_unknown += not implementation_known(generation)
            if not generation_id:
                unknown.append(snapshot.get("id"))
            else:
                generations[str(generation_id)] += 1
        record(
            "FAIL" if unknown else "PASS",
            "A10 actionable 决策代际可追溯",
            f"generations={dict(generations)} unknown_decision_ids={unknown or '无'}",
        )
        record(
            "WARN" if implementation_unknown else "PASS",
            "A10 actionable 实现版本冻结",
            f"implementation_unknown={implementation_unknown}；未知样本保留费用/历史收益，不归入实现同质样本",
        )
        if len(generations) > 1:
            record(
                "WARN",
                "A10 同日多代际",
                "同日存在多个实际 generation；同质样本裁决必须按 generation 分组，跨代持仓另列",
            )
    else:
        record("WARN", "A10 actionable 决策代际可追溯", "缺少完整决策源")

    # ---- A11: 累计索引一致性 ----
    if not args.index_json:
        record(
            "WARN",
            "A11 累计索引一致性",
            "未传 --index-json，无法验证 lot/分桶/哈希读回",
        )
    else:
        try:
            index = load_index(args.index_json)
            consistency = index.get("index_consistency") or {}
            round_trips = index.get("round_trips") or {}
            lots = index.get("closed_lot_evidence")
            schema_ok = int(index.get("schema_version") or 0) >= 6
            key = f"{args.date}/session-{session_id}"
            day_info = (index.get("evidence", {}).get("days") or {}).get(key) or {}
            target_complete = day_info.get("complete") is True and all(
                (day_info.get("sha256") or {}).get(n)
                == (
                    ((index.get("evidence") or {}).get("raw_sha256") or {}).get(key)
                    or {}
                ).get(n)
                and (day_info.get("sha256") or {}).get(n)
                for n in (
                    "daily-freeze.json",
                    "session.json",
                    "trades.json",
                    "decisions.json",
                )
            )
            counts_ok = (
                isinstance(lots, list)
                and len(lots) == round_trips.get("closed_lots")
                and consistency.get(
                    "ledger_and_fee_audit_ok"
                    if schema_ok
                    else "lot_accounting_matches_persisted_sells"
                )
                is True
                and (index.get("lot_accounting_audit") or {}).get("ok") is True
                and consistency.get("score_bucket_matches_eligible_closed") is True
                and consistency.get("score_bucket_eligible_sum")
                == round_trips.get("eligible_closed_lots")
                and consistency.get("score_quartile_matches_eligible_closed") is True
                and consistency.get("score_quartile_eligible_sum")
                == round_trips.get("eligible_closed_lots")
            )
            hash_audit = verify_raw_hashes(index, args.raw_root)
            hashes_ok = hash_audit["ok"]
            record(
                (
                    "PASS"
                    if schema_ok
                    and target_complete
                    and orders_known
                    and full_decision_source
                    else "WARN"
                )
                if counts_ok and hashes_ok
                else "FAIL",
                "A11 累计索引一致性",
                f"schema={index.get('schema_version')} closed={round_trips.get('closed_lots')} "
                f"eligible={round_trips.get('eligible_closed_lots')} bucket_sum={consistency.get('score_bucket_eligible_sum')} "
                f"bucket_match={consistency.get('score_bucket_matches_eligible_closed')} "
                f"quartile_sum={consistency.get('score_quartile_eligible_sum')} "
                f"quartile_match={consistency.get('score_quartile_matches_eligible_closed')} "
                f"target_freeze_verified={target_complete} fifo_equals_book={consistency.get('lot_accounting_matches_persisted_sells')} basis_difference_sells={(index.get('lot_accounting_audit') or {}).get('basis_difference_sell_ids')} frozen_book_unavailable={(index.get('lot_accounting_audit') or {}).get('book_snapshot_unavailable')} hash_audit={hash_audit}",
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            record("FAIL", "A11 累计索引一致性", f"读取失败: {exc}")

    # ---- E1: 经济结果（不设置未经批准的止损阈值）----
    current_equity = as_finite_number(detail.get("current_equity"))
    baseline_equity = as_finite_number(detail.get("baseline_equity"))
    total_return = as_finite_number(detail.get("total_return"))
    max_drawdown = as_finite_number(detail.get("max_drawdown"))
    equity_metrics = (
        detail.get("equity_metrics")
        if isinstance(detail.get("equity_metrics"), dict)
        else {}
    )
    unadjusted_return = as_finite_number(
        equity_metrics.get("unadjusted_total_return")
        if isinstance(equity_metrics, dict)
        else None
    )
    unadjusted_drawdown = as_finite_number(
        equity_metrics.get("unadjusted_max_drawdown")
        if isinstance(equity_metrics, dict)
        else None
    )
    cash_flow_adjustment = (
        equity_metrics.get("cash_flow_adjustment")
        if isinstance(equity_metrics, dict)
        else None
    )
    component, ledger, error = {}, {}, None
    try:
        sweep_status = (
            read_object(directory / "sweep-status.json")
            if offline
            else get_json(args.base_url, "/api/paper-trading/sweep/status")
        )
        component = (sweep_status.get("components") or {}).get("ledger") or {}
        ledger = component.get("data") or {}
    except (OSError, ValueError) as exc:
        error = str(exc)
    withdrawn = as_finite_number(ledger.get("withdrawn_total"))
    gross_withdrawn, reinvested, net_withdrawn, pnl, principal = (
        as_finite_number(equity_metrics.get(k))
        for k in (
            "gross_withdrawn_total",
            "reinvested_withdrawn_total",
            "net_withdrawn_total",
            "cash_flow_adjusted_pnl",
            "principal",
        )
    )
    ledger_principal, ledger_reinvested, ledger_net = (
        as_finite_number(ledger.get(k))
        for k in ("principal", "reinvested_withdrawn_total", "net_withdrawn_total")
    )
    same_date = (
        local_day(component.get("observed_at")) == args.date
        and local_day(detail.get("updated_at")) == args.date
    )
    # 逐项比较：缺另一个字段不能掩盖已经查明的同日金额矛盾。
    ledger_ok = (
        same_date
        and error is None
        and component.get("status") == "ok"
        and ledger.get("exists") is True
    )
    cash_checks = {
        "累计提现": (withdrawn, gross_withdrawn),
        "本金": (ledger_principal, principal),
        "返投": (ledger_reinvested, reinvested),
        "净提现": (ledger_net, net_withdrawn),
        "净提现算式": (
            gross_withdrawn - reinvested
            if None not in (gross_withdrawn, reinvested)
            else None,
            net_withdrawn,
        ),
        "调整损益": (
            current_equity + net_withdrawn - principal
            if None not in (current_equity, net_withdrawn, principal)
            else None,
            pnl,
        ),
    }
    from decimal import Decimal

    mismatches = (
        [
            label
            for label, (a, b) in cash_checks.items()
            if a is not None
            and b is not None
            and round(Decimal(str(a)), 2) != round(Decimal(str(b)), 2)
        ]
        if ledger_ok
        else []
    )
    economic_status = (
        "FAIL"
        if mismatches
        else "PASS"
        if ledger_ok
        and baseline_equity is not None
        and all(None not in pair for pair in cash_checks.values())
        else "WARN"
    )
    sweep_note = f"withdrawn_total={withdrawn} reinvested={reinvested} net_withdrawn={net_withdrawn} principal={principal} cash_flow_adjusted_pnl={pnl} ledger_status={component.get('status')} same_day={same_date} mismatches={mismatches} error={error}"
    record(
        economic_status,
        "E1 经济结果可观测性",
        f"baseline_equity={baseline_equity} current_equity={current_equity} "
        f"total_return={total_return} max_drawdown={max_drawdown} "
        f"unadjusted_return={unadjusted_return} unadjusted_drawdown={unadjusted_drawdown} "
        f"cash_flow_adjustment={cash_flow_adjustment} {sweep_note}；"
        "未配置经济告警阈值，不以结构 PASS 代替经济健康裁决",
    )

    # ---- 归因守恒 ----
    try:
        attr = (
            read_object(directory / "attribution-strategy_contribution.json")
            if offline
            else get_json(
                args.base_url,
                f"/api/paper-trading/sessions/{session_id}/strategy-attribution",
            )
        )
        if (
            offline
            and local_day((freeze.get("manifest_asof_run") or {}).get("read_at"))
            != args.date
        ):
            raise ValueError("缺目标日采集时点，不能以累计归因替代当日观察")
        cov = attr.get("coverage") or {}
        gd = as_finite_number(cov.get("gross_pnl_delta"))
        nd = as_finite_number(cov.get("net_pnl_delta"))
        if gd is None or nd is None:
            record(
                "WARN",
                "归因守恒 delta=0",
                f"gross_delta={gd} net_delta={nd}；缺失/非有限值不得按零放行",
            )
        else:
            ok = abs(gd) < 1e-6 and abs(nd) < 1e-6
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
            "\n存在结构契约 FAIL：核对版本、实体和批准政策后定级；不要把未知、收益亏损或未到 horizon 自动升级为生产阻塞。"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
