#!/usr/bin/env python3
"""由盘后原始证据重建可审计的模拟盘样本索引。

只读 ``raw/YYYYMMDD-session-N``，每次完整重算并原子替换 index；绝不修改原始
证据、服务端状态或历史订单。该索引是派生物，所有计数都保留 lot 明细和源文件哈希。

流式版（2026-10-28）：决策只聚合 entry/计数、交易只保留精简去重结构，不再把
全量决策装进内存；输出与全量版逐项等价。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from frozen_evidence import (
    check_freeze,
    cumulative_rows,
    decision_rows,
    frozen_sell_costs,
    read_object,
    same_scope,
    session_row,
)

SCHEMA_VERSION = 6
ANALYSIS_VERSION = "postmarket_lot_fifo_v6_verified_daily_freeze_and_cost_basis"
_DIR_PATTERN = re.compile(r"^(?P<date>\d{8})-session-(?P<session>\d+)$")


def _read_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    return payload if isinstance(payload, dict) else {}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("items", "trades", "positions"):
            rows = payload.get(key)
            if isinstance(rows, list):
                return [item for item in rows if isinstance(item, dict)]
    return []


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _quantity(row: dict[str, Any]) -> int:
    value = _number(row.get("filled_quantity"))
    if value is None:
        value = _number(row.get("quantity"))
    return max(0, int(value or 0))


def _time_key(row: dict[str, Any]) -> tuple[str, int]:
    return (
        str(
            row.get("filled_at")
            or row.get("submitted_at")
            or row.get("created_at")
            or ""
        ),
        int(row.get("id") or 0),
    )


def _detail(row: dict[str, Any]) -> dict[str, Any]:
    detail = row.get("detail")
    return detail if isinstance(detail, dict) else {}


def _generation(row: dict[str, Any]) -> str:
    """仅使用决策自身冻结的 generation，禁止以当前 session 反填历史。"""
    detail = _detail(row)
    generation = detail.get("config_generation")
    if isinstance(generation, dict) and generation.get("generation_id"):
        return str(generation["generation_id"])
    return "generation_unknown"


def _implementation_key(generation: dict[str, Any] | None) -> str | None:
    implementation = (
        generation.get("implementation") if isinstance(generation, dict) else None
    )
    if not isinstance(implementation, dict):
        return None
    hashes = [
        (implementation.get(k) or {}).get("sha256")
        for k in ("behavior_source", "data_source")
    ]
    if implementation.get("status") == "known" and all(
        isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h) for h in hashes
    ):
        return ":".join(hashes)
    return None


def _primary(row: dict[str, Any]) -> str:
    detail = _detail(row)
    thesis = detail.get("entry_thesis")
    thesis = thesis if isinstance(thesis, dict) else {}
    return str(
        thesis.get("primary_trigger")
        or detail.get("primary_trigger")
        or detail.get("top_hunt_code")
        or "unknown"
    )


def _fee_state(trade: dict[str, Any]) -> str:
    fees = trade.get("execution_fees")
    if not isinstance(fees, dict):
        return "missing"
    return str(fees.get("status") or "missing")


def _load_fee_recovery_overrides(
    paths: list[Path],
    baseline_index: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    overrides: dict[str, dict[str, Any]] = {}
    sources: list[dict[str, Any]] = []
    registered = (
        (_read_json(baseline_index).get("fee_recovery_overlays") or [])
        if baseline_index
        else []
    )
    for path in paths:
        overlay_hash = _sha256(path)
        prior = next(
            (
                row
                for row in registered
                if row.get("sha256") == overlay_hash
                and (
                    row.get("declared_source_hashes_verified") is True
                    or row.get("verification") == "previously_verified_overlay"
                )
            ),
            None,
        )
        missing_sources = []
        payload = _read_json(path)
        lots = payload.get("lots")
        if not isinstance(lots, list):
            raise ValueError(f"费用恢复证据缺少 lots: {path}")
        source_files = payload.get("source_files")
        if isinstance(source_files, dict):
            for key, expected_hash in source_files.items():
                if not key.endswith("_sha256"):
                    continue
                source_path = source_files.get(key.removesuffix("_sha256"))
                if not source_path or not Path(str(source_path)).is_file():
                    if prior is None:
                        raise ValueError(
                            f"费用恢复源文件不存在且无已核验哈希登记: {source_path}"
                        )
                    missing_sources.append(str(source_path))
                    continue
                actual_hash = _sha256(Path(str(source_path)))
                if actual_hash != str(expected_hash):
                    raise ValueError(f"费用恢复源文件哈希不一致: {source_path}")
        accepted = 0
        seen_in_file: set[str] = set()
        for raw in lots:
            if not isinstance(raw, dict) or not raw.get("fee_complete_combined"):
                continue
            lot_key = str(raw.get("lot_key") or "").strip()
            net_pnl = _number(raw.get("net_pnl_combined"))
            if not lot_key or net_pnl is None:
                raise ValueError(f"费用恢复 lot 不完整: {path} lot_key={lot_key!r}")
            if lot_key in seen_in_file:
                raise ValueError(f"费用恢复文件内 lot_key 重复: {lot_key}")
            seen_in_file.add(lot_key)
            if lot_key in overrides and overrides[lot_key] != raw:
                raise ValueError(f"费用恢复 lot_key 冲突: {lot_key}")
            overrides[lot_key] = raw
            accepted += 1
        summary = payload.get("summary")
        declared_complete = (
            int(summary.get("combined_complete_lots") or 0)
            if isinstance(summary, dict)
            else 0
        )
        if declared_complete and declared_complete != accepted:
            raise ValueError(
                f"费用恢复完整 lot 计数不一致: {path} "
                f"declared={declared_complete} accepted={accepted}"
            )
        sources.append(
            {
                "path": str(path),
                "sha256": _sha256(path),
                "complete_lots": accepted,
                "declared_source_hashes_verified": isinstance(source_files, dict)
                and not missing_sources,
                "verification": "previously_verified_overlay"
                if missing_sources
                else "source_hashes_rechecked",
                "missing_source_files": missing_sources,
                "registration_index_sha256": _sha256(baseline_index)
                if missing_sources
                else None,
            }
        )
    return overrides, sources


def _iter_evidence_days(root: Path):
    """按天目录名排序产出 (date, session_id, dir)，与原全量加载顺序一致。"""
    for child in sorted(root.iterdir() if root.exists() else []):
        match = _DIR_PATTERN.match(child.name)
        if not child.is_dir() or match is None:
            continue
        date = f"{match.group('date')[:4]}-{match.group('date')[4:6]}-{match.group('date')[6:]}"
        yield date, int(match.group("session")), child


def _counted_decision_rows(rows, stats: dict[str, Any]):
    """逐日聚合，不在内存同时保留多个大型决策文件。"""
    for row in rows:
        stats["decisions"] += 1
        action = str(row.get("final_action") or "")
        if action not in {"open", "add"}:
            continue
        generation = _generation(row)
        stats["all_generations"][generation] += 1
        detail = _detail(row)
        dispatch = (
            detail.get("dispatch") if isinstance(detail.get("dispatch"), dict) else {}
        )
        outcome = str(dispatch.get("outcome") or "missing")
        stats["actionable"][f"{action}:{outcome}"] += 1
        stats["funnel"][f"{generation}:{action}:{outcome}"] += 1
        if _implementation_key(detail.get("config_generation")) is None:
            stats["implementation_unknown"] += 1
        yield row


_TRADE_FIELDS = (
    "id",
    "session_id",
    "symbol",
    "direction",
    "filled_quantity",
    "quantity",
    "order_status",
    "filled_price",
    "filled_at",
    "submitted_at",
    "created_at",
    "config_generation",
    "realized_fee_coverage",
    "net_pnl",
    "gross_pnl",
    "realized_pnl_fee_total",
    "execution_fees",
    "cost_basis_at_fill",
)


def _compact_trade(row: dict[str, Any]) -> dict[str, Any]:
    """只保留 FIFO 与审计用到的字段：去重后交易仅 1,347 笔，精简后可忽略不计。"""
    return {key: row.get(key) for key in _TRADE_FIELDS}


def _load_evidence_streaming(
    root: Path,
) -> tuple[
    dict[int, dict[str, Any]],
    dict[str, Any],
    dict[int, dict[str, Any]],
    list[dict[str, Any]],
    dict[str, Any],
]:
    """流式加载：决策只聚合 entry/计数，交易只保留精简去重结构。

    与原版逐项等价：天目录排序、文件内顺序、trade_id 去重（time_key 最大者胜，
    相等时后者胜）、entry 后写覆盖，均与原版一致；唯一差别是不再驻留全量决策。
    （原版给决策行打的 _evidence_date/_evidence_session_id 标签无任何下游读取，
    故不再打。）
    """
    sessions: dict[int, dict[str, Any]] = {}
    evidence: dict[str, Any] = {"days": {}, "raw_sha256": {}}
    stats = {
        "decisions": 0,
        "all_generations": Counter(),
        "actionable": Counter(),
        "funnel": Counter(),
        "implementation_unknown": 0,
    }
    entries, trades_by_id, costs = {}, {}, {}
    for date, session_id, child in _iter_evidence_days(root):
        key = f"{date}/session-{session_id}"
        files = {
            n: child / n
            for n in (
                "session.json",
                "trades.json",
                "decisions.json",
                "daily-freeze.json",
            )
        }
        availability = {n: p.is_file() for n, p in files.items()}
        hashes = {n: _sha256(p) for n, p in files.items() if availability[n]}
        # 取证时也登记账户、持仓和归因的原始字节；旧日未采集不强造哈希。
        hashes.update(
            {
                p.name: _sha256(p)
                for p in sorted(child.glob("*.json"))
                if p.name.startswith(("positions.", "sweep-", "attribution-"))
            }
        )
        session = (
            read_object(files["session.json"]) if availability["session.json"] else None
        )
        if session is not None:
            sessions[session_id] = session_row(session, session_id)
        decisions = (
            decision_rows(read_object(files["decisions.json"]), date, session_id)
            if availability["decisions.json"]
            else None
        )
        trades = (
            cumulative_rows(read_object(files["trades.json"]), session_id)
            if availability["trades.json"]
            else None
        )
        freeze = (
            read_object(files["daily-freeze.json"])
            if availability["daily-freeze.json"]
            else None
        )
        complete = all(availability.values())
        if freeze is not None:
            same_scope(freeze, date, session_id, "daily-freeze")
        daily = None
        if freeze is not None and trades is not None:
            daily = check_freeze(freeze, date, session_id, trades, decisions)
            verified_costs = frozen_sell_costs(freeze, trades)
            daily_costs = {
                r["id"]: r["cost_basis_at_fill"]
                for r in daily
                if r["cost_basis_at_fill"] is not None
            }
            for evidence_costs in (daily_costs, verified_costs):
                for tid, cost in evidence_costs.items():
                    if tid in costs and costs[tid] != cost:
                        raise ValueError(
                            f"trade {tid}: 成交时冻结成本在不同凭据间不一致"
                        )
                    costs[tid] = cost
        evidence["days"][key] = {
            "date": date,
            "session_id": session_id,
            "complete": complete,
            "status": "verified" if complete else "unknown_missing_source",
            "daily_trade_ids": [r["id"] for r in daily] if daily is not None else None,
            "decisions": len(decisions) if decisions is not None else None,
            "files": availability,
            "sha256": hashes,
        }
        evidence["raw_sha256"][key] = hashes
        entries.update(_entry_metadata(_counted_decision_rows(decisions or [], stats)))
        del decisions
        for row in trades or []:
            trade_id = row["id"]
            old = trades_by_id.get(trade_id)
            if old is None or _time_key(row) >= _time_key(old):
                trades_by_id[trade_id] = _compact_trade(row)
    for tid, cost in costs.items():
        trades_by_id[tid]["cost_basis_at_fill"] = cost
    return sessions, stats, entries, list(trades_by_id.values()), evidence


def _entry_metadata(
    decisions: Iterable[dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    entries: dict[int, dict[str, Any]] = {}
    for row in decisions:
        if row.get("final_action") not in {"open", "add"}:
            continue
        linked_id = row.get("linked_trade_id") or row.get("trade_id")
        try:
            trade_id = int(linked_id)
        except (TypeError, ValueError):
            continue
        detail = _detail(row)
        primary = _primary(row)
        signals = {
            str(item.get("strategy_code")): item
            for item in row.get("hunt_signals") or []
            if item.get("status") == "triggered"
        }
        selected = detail.get("selected_trigger_by_family")
        if not isinstance(selected, dict):
            selected = (detail.get("entry_thesis") or {}).get(
                "selected_trigger_by_family", {}
            )
        methods = detail.get("score_methods") or {}
        entries[trade_id] = {
            "score": _number(row.get("final_score")),
            "primary": primary,
            "primary_score": _number(signals.get(primary, {}).get("score")),
            "primary_score_method": methods.get(primary, "unknown"),
            "selected_score_methods": {
                code: methods.get(code, "unknown")
                for code in sorted(set(selected.values()))
            },
            "hunt_missing_data": detail.get("hunt_missing_data") or [],
            "generation": _generation(row),
            "implementation_key": _implementation_key(
                _detail(row).get("config_generation")
            ),
            "decision_id": row.get("id"),
            "decision_time": row.get("decision_time"),
        }
    return entries


def _actual_fee(trade: dict[str, Any]) -> float | None:
    if _fee_state(trade) not in {"actual", "confirmed_zero"}:
        return None
    value = _number((trade.get("execution_fees") or {}).get("total_fee"))
    return value if value is not None and value >= 0 else None


def _fifo_lots(
    trades: list[dict[str, Any]],
    entries: dict[int, dict[str, Any]],
    fee_recovery_overrides: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    lots: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    closed: list[dict[str, Any]] = []
    open_count = 0
    for trade in sorted(trades, key=_time_key):
        quantity = _quantity(trade)
        if quantity <= 0 or str(trade.get("order_status") or "") not in {
            "filled",
            "partially_filled",
            "partially_cancelled",
        }:
            continue
        session_id = int(trade.get("session_id") or 0)
        symbol = str(trade.get("symbol") or "")
        if not session_id or not symbol:
            continue
        direction = str(trade.get("direction") or "").lower()
        if direction == "buy":
            lots[(session_id, symbol)].append(
                {
                    "trade": trade,
                    "remaining": quantity,
                    "entry": entries.get(int(trade.get("id") or 0), {}),
                }
            )
            continue
        if direction != "sell":
            continue
        remaining = quantity
        # 每个入场按自身成本计算毛利和买费；仅卖费按本次成交量分摊。
        # 不能把不同买入成本的整笔 net 按数量分摊（601218 的 1400+100 股）。
        trade_qty = int(quantity)
        queue = lots[(session_id, symbol)]
        while remaining > 0 and queue:
            lot = queue[0]
            consumed = min(remaining, int(lot["remaining"]))
            ratio = (consumed / trade_qty) if trade_qty > 0 else 0.0
            buy = lot["trade"]
            entry = lot["entry"]
            entry_generation = str(entry.get("generation") or "generation_unknown")
            trade_generation = trade.get("config_generation")
            exit_generation = (
                str(trade_generation.get("generation_id"))
                if isinstance(trade_generation, dict)
                and trade_generation.get("generation_id")
                else "generation_unknown"
            )
            entry_implementation = entry.get("implementation_key")
            exit_implementation = _implementation_key(trade_generation)
            config_relation = (
                "unknown"
                if "generation_unknown" in (entry_generation, exit_generation)
                else "same"
                if entry_generation == exit_generation
                else "cross"
            )
            relation = (
                "unknown"
                if config_relation == "unknown"
                or not entry_implementation
                or not exit_implementation
                else "same"
                if config_relation == "same"
                and entry_implementation == exit_implementation
                else "cross"
            )
            lot_key = f"{buy.get('id')}:{trade.get('id')}:{consumed}"
            fee_status = _fee_state(trade)
            trade_net = _number(trade.get("net_pnl"))
            buy_price = _number(buy.get("filled_price"))
            sell_price = _number(trade.get("filled_price"))
            price_complete = (
                buy_price is not None
                and buy_price > 0
                and sell_price is not None
                and sell_price > 0
            )
            entry_notional = buy_price * consumed if price_complete else None
            gross_pnl = (
                round((sell_price - buy_price) * consumed, 6)
                if price_complete
                else None
            )
            buy_order_fee = _actual_fee(buy)
            sell_order_fee = _actual_fee(trade)
            buy_fee = (
                buy_order_fee * consumed / _quantity(buy)
                if buy_order_fee is not None
                else None
            )
            sell_fee = sell_order_fee * ratio if sell_order_fee is not None else None
            realized_fee_total = (
                round(buy_fee + sell_fee, 6)
                if buy_fee is not None and sell_fee is not None
                else None
            )
            fee_complete = (
                price_complete
                and realized_fee_total is not None
                and str(trade.get("realized_fee_coverage") or "") == "full_lifecycle"
                and trade_net is not None
            )
            net_pnl = round(gross_pnl - realized_fee_total, 6) if fee_complete else None
            fee_source = "production_full_lifecycle" if fee_complete else "missing"
            override = (fee_recovery_overrides or {}).get(lot_key)
            if override is not None:
                if (
                    int(override.get("buy_trade_id") or 0) != int(buy.get("id") or 0)
                    or int(override.get("sell_trade_id") or 0)
                    != int(trade.get("id") or 0)
                    or int(override.get("quantity") or 0) != consumed
                    or str(override.get("symbol") or "") != symbol
                ):
                    raise ValueError(f"费用恢复 lot 与原始交易不一致: {lot_key}")
                net_pnl = _number(override.get("net_pnl_combined"))
                realized_fee_total = _number(override.get("total_fee_combined"))
                buy_fee = _number(override.get("buy_fee_combined"))
                sell_fee = _number(override.get("sell_fee_combined"))
                fee_complete = (
                    price_complete
                    and net_pnl is not None
                    and realized_fee_total is not None
                    and realized_fee_total >= 0
                    and buy_fee is not None
                    and buy_fee >= 0
                    and sell_fee is not None
                    and sell_fee >= 0
                )
                if (
                    not fee_complete
                    or abs(gross_pnl - realized_fee_total - net_pnl) >= 0.01
                    or abs(buy_fee + sell_fee - realized_fee_total) >= 0.01
                ):
                    raise ValueError(f"费用恢复 lot 成本/费用不守恒: {lot_key}")
                fee_status = "actual"
                fee_source = "historical_fee_recovery"
                # 已核验恢复层使用分位毛利，保留原净额，不制造精度升级。
                gross_pnl = round(net_pnl + realized_fee_total, 6)
            closed.append(
                {
                    "lot_key": lot_key,
                    "session_id": session_id,
                    "symbol": symbol,
                    "quantity": consumed,
                    "buy_trade_id": buy.get("id"),
                    "sell_trade_id": trade.get("id"),
                    "entry_decision_id": entry.get("decision_id"),
                    "entry_time": buy.get("filled_at") or buy.get("submitted_at"),
                    "exit_time": trade.get("filled_at") or trade.get("submitted_at"),
                    "entry_score": entry.get("score"),
                    "entry_primary": entry.get("primary") or "unknown",
                    "entry_primary_score": entry.get("primary_score"),
                    "entry_primary_score_method": entry.get(
                        "primary_score_method", "unknown"
                    ),
                    "entry_selected_score_methods": entry.get(
                        "selected_score_methods", {}
                    ),
                    "entry_hunt_missing_data": entry.get("hunt_missing_data", []),
                    "entry_notional": entry_notional,
                    "buy_fee_allocated": buy_fee,
                    "sell_fee_allocated": sell_fee,
                    "net_return": net_pnl / entry_notional if fee_complete else None,
                    "entry_generation": entry_generation,
                    "exit_generation": exit_generation,
                    "generation_relation": relation,
                    "config_generation_relation": config_relation,
                    "entry_implementation_key": entry_implementation,
                    "exit_implementation_key": exit_implementation,
                    "implementation_status": "known"
                    if entry_implementation and exit_implementation
                    else "unknown",
                    "gross_pnl": gross_pnl,
                    "net_pnl": net_pnl if fee_complete else None,
                    "fee_status": fee_status,
                    "fee_complete": fee_complete,
                    "fee_source": fee_source,
                    "realized_pnl_fee_total": realized_fee_total,
                }
            )
            lot["remaining"] -= consumed
            remaining -= consumed
            if lot["remaining"] <= 0:
                queue.pop(0)
    open_count = sum(
        int(lot["remaining"]) > 0 for queue in lots.values() for lot in queue
    )
    return closed, open_count


def _cost_basis_precision_tolerance(quantity: int) -> float:
    """FIFO 全精度重算与生产持久化 gross 之间的允许偏差上界。

    生产侧 `derive_trade_pnl_from_snapshot` 用成交时的成本基准快照
    （`extra.cost_basis_at_fill` = 券商 `/account` 的 `vwap`，已被
    `paper_trading_accounting` round 到 4 位小数）计算：

        gross = round((filled_price - round(avg_cost, 4)) * quantity, 2)

    本索引按买入单 `filled_price` 全精度重算，因此两项差异上界为
    `0.00005 * quantity`（成本基准舍入）加上 `0.005`（毛利 round 2）。
    仅在两种实际成本相同时，该值才是舍入上界。超界必须独立核冻结均价和双边实费；不可通过放宽容差消掉不同成本口径。
    """
    return round(0.00005 * max(int(quantity), 0) + 0.005, 6)


def _accounting_audit(
    lots: list[dict[str, Any]], trades: list[dict[str, Any]]
) -> dict[str, Any]:
    by_sell: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for lot in lots:
        by_sell[int(lot["sell_trade_id"])].append(lot)
    checks = []
    for trade in trades:
        if (
            trade.get("direction") != "sell"
            or trade.get("realized_fee_coverage") != "full_lifecycle"
        ):
            continue
        rows = by_sell.get(int(trade["id"]), [])
        quantity = _quantity(trade)
        gross_tolerance = _cost_basis_precision_tolerance(quantity)
        tolerances = {
            "gross_pnl": gross_tolerance,
            "net_pnl": round(gross_tolerance + 0.01, 6),
            "realized_pnl_fee_total": 0.01,
        }
        residuals = {}
        for lot_key, trade_key in (
            ("gross_pnl", "gross_pnl"),
            ("net_pnl", "net_pnl"),
            ("realized_pnl_fee_total", "realized_pnl_fee_total"),
        ):
            expected = _number(trade.get(trade_key))
            residuals[lot_key] = (
                round(sum(row[lot_key] for row in rows) - expected, 6)
                if rows
                and expected is not None
                and all(row[lot_key] is not None for row in rows)
                else None
            )
        fees_ok = (
            bool(rows)
            and quantity > 0
            and all(r["fee_complete"] for r in rows)
            and sum(r["quantity"] for r in rows) == quantity
            and residuals["realized_pnl_fee_total"] is not None
            and abs(residuals["realized_pnl_fee_total"])
            <= tolerances["realized_pnl_fee_total"]
        )
        gross, net, fee = (
            _number(trade.get(k))
            for k in ("gross_pnl", "net_pnl", "realized_pnl_fee_total")
        )
        price, cost = (
            _number(trade.get("filled_price")),
            _number(trade.get("cost_basis_at_fill")),
        )
        derived_gross = (
            round((price - cost) * quantity, 2)
            if cost is not None and cost > 0 and price is not None
            else None
        )
        derived_net = (
            round(derived_gross - sum(r["realized_pnl_fee_total"] for r in rows), 2)
            if derived_gross is not None and fees_ok
            else None
        )
        cash_ok = None not in (gross, net, fee) and round(gross - fee, 2) == round(
            net, 2
        )
        book_ok = (
            (gross == derived_gross and net == derived_net)
            if derived_net is not None
            else (False if trade.get("cost_basis_at_fill") is not None else None)
        )
        fifo_matches = all(
            residuals[k] is not None and abs(residuals[k]) <= tolerances[k]
            for k in ("gross_pnl", "net_pnl")
        )
        explained = not fifo_matches and fees_ok and cash_ok and book_ok is True
        ok = (
            fees_ok and cash_ok and book_ok is not False and (fifo_matches or explained)
        )
        checks.append(
            {
                "sell_trade_id": trade["id"],
                "symbol": trade["symbol"],
                "ok": ok,
                "quantity": quantity,
                "quantity_and_fees_ok": fees_ok,
                "ledger_net_fee_identity": cash_ok,
                "frozen_cost": cost,
                "book_gross": gross,
                "book_net": net,
                "recomputed_book_gross": derived_gross,
                "recomputed_book_net": derived_net,
                "frozen_book_matches": book_ok,
                "fifo_matches_book": fifo_matches,
                "classification": "verified_cost_basis_difference"
                if explained
                else "matched"
                if ok
                else "unexplained",
                "buy_trade_ids": [r["buy_trade_id"] for r in rows],
                "residuals": residuals,
                "tolerances": tolerances,
            }
        )
    differences = [
        r for r in checks if r["classification"] == "verified_cost_basis_difference"
    ]
    return {
        "basis_difference_sell_ids": [r["sell_trade_id"] for r in differences],
        "affected_buy_ids": sorted(
            {b for r in differences for b in r["buy_trade_ids"]}
        ),
        "book_snapshot_unavailable": sum(
            r["frozen_book_matches"] is None for r in checks
        ),
        "ok": all(row["ok"] for row in checks),
        "tolerance": (
            "gross/net 按成本基准精度上界 0.00005*qty+0.005（+0.01 费用分摊）；"
            "费用残差 0.01"
        ),
        "tolerance_model": {
            "gross_pnl": "0.00005 * quantity + 0.005",
            "net_pnl": "0.00005 * quantity + 0.015",
            "realized_pnl_fee_total": 0.01,
            "reason": (
                "生产 gross 使用 round(avg_cost, 4) 的成本基准快照，索引按 "
                "filled_price 全精度重算"
            ),
        },
        "scope": "production_full_lifecycle_sell_orders",
        "sell_orders": checks,
    }


def _score_analysis(index: dict[str, Any]) -> dict[str, Any]:
    """专项才运行；日期聚类区间是探索性误差，不是样本外验证。"""
    import numpy as np

    lots = [
        row
        for row in index["closed_lot_evidence"]
        if row["fee_complete"]
        and row["entry_score"] is not None
        and row["net_return"] is not None
        and row["generation_relation"] != "cross"
    ]
    rng = np.random.default_rng(20260923)

    def ranks(values: list[float]) -> Any:
        values = np.asarray(values, dtype=float)
        _, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
        return (np.cumsum(counts) - (counts + 1) / 2)[inverse]

    def rho(rows: list[dict[str, Any]], score: str, outcome: str) -> float | None:
        valid = [row for row in rows if row.get(score) is not None]
        if len(valid) < 3:
            return None
        x, y = ranks([r[score] for r in valid]), ranks([r[outcome] for r in valid])
        if np.std(x) == 0 or np.std(y) == 0:
            return None
        return round(float(np.corrcoef(x, y)[0, 1]), 6)

    def summary(
        rows: list[dict[str, Any]], *, bootstrap: bool = False
    ) -> dict[str, Any]:
        ordered = sorted(rows, key=lambda row: (str(row["entry_time"]), row["lot_key"]))
        days = sorted({str(row["entry_time"])[:10] for row in rows})
        # 整个入场日一起切分，不能把同日相关样本拆进两段。
        split = days[len(days) // 2] if len(days) > 1 else None
        early = [r for r in ordered if split and str(r["entry_time"])[:10] < split]
        late = [r for r in ordered if split and str(r["entry_time"])[:10] >= split]
        trimmed = sorted(rows, key=lambda row: row["net_return"])[1:-1]
        result = {
            "n": len(rows),
            "entry_days": len(days),
            "symbols": len({r["symbol"] for r in rows}),
            "unique_buy_orders": len({r["buy_trade_id"] for r in rows}),
            "unique_sell_orders": len({r["sell_trade_id"] for r in rows}),
            "net_pnl": round(sum(r["net_pnl"] for r in rows), 6),
            "mean_net_return": float(np.mean([r["net_return"] for r in rows]))
            if rows
            else None,
            "median_net_return": float(np.median([r["net_return"] for r in rows]))
            if rows
            else None,
            "net_win_rate": sum(r["net_pnl"] > 0 for r in rows) / len(rows)
            if rows
            else None,
            "generation_relations": dict(
                Counter(r["generation_relation"] for r in rows)
            ),
            "lot_keys": [r["lot_key"] for r in ordered],
            "scores": {},
        }
        for field in ("entry_score", "entry_primary_score"):
            valid = [r for r in rows if r.get(field) is not None]
            values = [r[field] for r in valid]
            stats = {
                "n": len(valid),
                "distinct_scores": len(set(values)),
                "score_min": min(values) if values else None,
                "score_max": max(values) if values else None,
                "largest_tie_count": max(Counter(values).values(), default=0),
                "score_levels": [
                    {
                        "score": value,
                        "n": values.count(value),
                        "mean_net_return": float(
                            np.mean(
                                [r["net_return"] for r in valid if r[field] == value]
                            )
                        ),
                    }
                    for value in sorted(set(values))
                ],
                "rho_net_return": rho(rows, field, "net_return"),
                "rho_net_pnl": rho(rows, field, "net_pnl"),
                "early_late_by_entry_date": [
                    {"n": len(part), "rho_net_return": rho(part, field, "net_return")}
                    for part in (early, late)
                ],
                "trim_return_extremes_rho": rho(trimmed, field, "net_return"),
            }
            if bootstrap:
                clusters = defaultdict(list)
                for row in valid:
                    clusters[str(row["entry_time"])[:10]].append(row)
                groups = list(clusters.values())
                samples = []
                if len(groups) > 1:
                    for _ in range(2000):
                        sample = [
                            row
                            for i in rng.integers(0, len(groups), len(groups))
                            for row in groups[i]
                        ]
                        value = rho(sample, field, "net_return")
                        if value is not None:
                            samples.append(value)
                stats["entry_day_cluster_ci95"] = (
                    np.quantile(samples, [0.025, 0.975]).tolist() if samples else None
                )
                stats["bootstrap_valid_replicates"] = len(samples)
            result["scores"][field] = stats
        return result

    dimensions = {
        "by_primary": lambda r: r["entry_primary"],
        "by_generation": lambda r: r["entry_generation"],
        "by_primary_generation": lambda r: (
            f"{r['entry_primary']}|{r['entry_generation']}"
        ),
        "by_primary_method": lambda r: (
            f"{r['entry_primary']}|{r['entry_primary_score_method']}"
        ),
        "by_selected_methods": lambda r: json.dumps(
            r["entry_selected_score_methods"], sort_keys=True
        ),
        "by_entry_date": lambda r: str(r["entry_time"])[:10],
    }
    output = {
        "analysis_version": ANALYSIS_VERSION,
        "decision": "EXPLORATORY_ONLY",
        "execution": "KEEP_CURRENT",
        "net_return_definition": "lot_net_pnl / (actual_buy_price * consumed_quantity)",
        "limitations": [
            "selected_filled_closed_lots_only",
            "not_causal_or_out_of_sample",
            "entry_date_clusters_do_not_remove_all_symbol_or_exit_date_dependence",
            "cross_generation_excluded_not_relabelled",
            "no_automatic_candidate_selection",
        ],
        "bootstrap": {"seed": 20260923, "replicates": 2000, "unit": "entry_date"},
        "source_raw_sha256": index["evidence"]["raw_sha256"],
        "excluded_cross_generation": sum(
            r["generation_relation"] == "cross" for r in index["closed_lot_evidence"]
        ),
        "overall": summary(lots, bootstrap=True),
    }
    for name, key in dimensions.items():
        groups = defaultdict(list)
        for row in lots:
            groups[key(row)].append(row)
        output[name] = {
            label: summary(rows, bootstrap=name == "by_primary")
            for label, rows in sorted(groups.items())
        }
    return output


def _build_index(
    root: Path,
    fee_recovery_paths: list[Path] | None = None,
    baseline_index: Path | None = None,
) -> dict[str, Any]:
    sessions, stats, entries, trades, evidence = _load_evidence_streaming(root)
    fee_overrides, fee_sources = _load_fee_recovery_overrides(
        fee_recovery_paths or [], baseline_index
    )
    closed_lots, open_lots = _fifo_lots(trades, entries, fee_overrides)
    unused_overrides = set(fee_overrides) - {row["lot_key"] for row in closed_lots}
    if unused_overrides:
        raise ValueError(
            f"已登记费用恢复 lot 未被原始交易匹配: {sorted(unused_overrides)}"
        )
    accounting = _accounting_audit(closed_lots, trades)
    if not accounting["ok"]:
        raise ValueError(
            f"卖单数量、双边实费或账面损益未能独立核对: {[r for r in accounting['sell_orders'] if not r['ok']]}"
        )
    usable = [
        lot
        for lot in closed_lots
        if lot["fee_complete"] and lot["entry_score"] is not None
    ]
    same_generation_usable = [
        lot for lot in usable if lot["generation_relation"] == "same"
    ]
    affected = set(accounting["affected_buy_ids"])
    unaffected = [lot for lot in usable if lot["buy_trade_id"] not in affected]
    accounting["eligible_fifo_excluding_affected_entries"] = {
        "lots": len(unaffected),
        "net_pnl": round(sum(lot["net_pnl"] for lot in unaffected), 2),
    }
    buckets: dict[str, dict[str, Any]] = {}
    for lot in usable:
        key = str(lot["entry_time"] or "unknown")[:10]
        bucket = buckets.setdefault(key, {"n": 0, "net_pnl": 0.0, "lot_keys": []})
        bucket["n"] += 1
        bucket["net_pnl"] += float(lot["net_pnl"] or 0.0)
        bucket["lot_keys"].append(lot["lot_key"])

    quartiles: dict[str, dict[str, Any]] = {
        key: {
            "n": 0,
            "score_min": None,
            "score_max": None,
            "net_pnl": 0.0,
            "lot_keys": [],
        }
        for key in ("Q1", "Q2", "Q3", "Q4")
    }
    ranked_lots = sorted(
        usable,
        key=lambda lot: (
            float(lot["entry_score"]),
            str(lot.get("entry_time") or ""),
            str(lot["lot_key"]),
        ),
    )
    for index, lot in enumerate(ranked_lots):
        quartile_number = min(3, index * 4 // len(ranked_lots)) + 1
        bucket = quartiles[f"Q{quartile_number}"]
        score = float(lot["entry_score"])
        bucket["n"] += 1
        bucket["score_min"] = (
            score if bucket["score_min"] is None else min(bucket["score_min"], score)
        )
        bucket["score_max"] = (
            score if bucket["score_max"] is None else max(bucket["score_max"], score)
        )
        bucket["net_pnl"] += float(lot["net_pnl"] or 0.0)
        bucket["lot_keys"].append(lot["lot_key"])
    for bucket in quartiles.values():
        bucket["net_pnl"] = round(float(bucket["net_pnl"]), 6)
        bucket["avg_net_pnl"] = (
            round(float(bucket["net_pnl"]) / int(bucket["n"]), 6)
            if bucket["n"]
            else None
        )
    all_generations = stats["all_generations"]
    actionable = stats["actionable"]
    funnel = stats["funnel"]
    closed_by_bucket = sum(int(bucket["n"]) for bucket in buckets.values())
    result = {
        "schema_version": SCHEMA_VERSION,
        "analysis_version": ANALYSIS_VERSION,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "evidence": evidence,
        "fee_recovery_overlays": fee_sources,
        "source_counts": {
            "sessions": len(sessions),
            "decisions": stats["decisions"],
            "unique_trades": len(trades),
            "entry_decisions_linked": len(entries),
        },
        "generation": {
            "scope_note": "配置标签相同不证明源码相同；旧决策未冻结行为/数据源码时 relation=unknown，保留费用和历史收益，不反填版本",
            "implementation_unknown_actionable": stats["implementation_unknown"],
            "actionable_by_generation": dict(sorted(all_generations.items())),
            "generation_unknown_actionable": all_generations.get(
                "generation_unknown", 0
            ),
        },
        "entry_funnel": {
            "by_action_outcome": dict(sorted(actionable.items())),
            "by_generation_action_outcome": dict(sorted(funnel.items())),
        },
        "round_trips": {
            "open_lots": open_lots,
            "closed_lots": len(closed_lots),
            "fee_complete_scored_closed_lots": sum(
                lot["fee_complete"] and lot["entry_score"] is not None
                for lot in closed_lots
            ),
            "eligible_closed_lots": len(usable),
            "same_generation_eligible_closed_lots": len(same_generation_usable),
            "generation_unknown_eligible_closed_lots": sum(
                lot["generation_relation"] == "unknown" for lot in usable
            ),
            "cross_generation_eligible_closed_lots": sum(
                lot["generation_relation"] == "cross" for lot in usable
            ),
            "fee_source_counts": dict(
                sorted(Counter(lot["fee_source"] for lot in closed_lots).items())
            ),
            "fee_incomplete_closed_lots": sum(
                not lot["fee_complete"] for lot in closed_lots
            ),
            "cross_or_unknown_generation_closed_lots": sum(
                lot["generation_relation"] != "same" for lot in closed_lots
            ),
            "total_eligible_net_pnl": round(
                sum(float(lot["net_pnl"] or 0.0) for lot in usable), 2
            ),
        },
        "score_buckets_by_entry_date": buckets,
        "score_quartiles": quartiles,
        "closed_lot_evidence": closed_lots,
        "lot_accounting_audit": accounting,
        "index_consistency": {
            "lot_accounting_matches_persisted_sells": all(
                r["fifo_matches_book"] for r in accounting["sell_orders"]
            )
            and accounting["ok"],
            "ledger_and_fee_audit_ok": accounting["ok"],
            "closed_lots_total": len(closed_lots),
            "eligible_closed_lots_total": len(usable),
            "score_bucket_eligible_sum": closed_by_bucket,
            "score_bucket_matches_eligible_closed": closed_by_bucket == len(usable),
            "score_quartile_eligible_sum": sum(
                int(bucket["n"]) for bucket in quartiles.values()
            ),
            "score_quartile_matches_eligible_closed": sum(
                int(bucket["n"]) for bucket in quartiles.values()
            )
            == len(usable),
            "raw_complete_days": sum(
                1 for day in evidence["days"].values() if day["complete"]
            ),
            "raw_incomplete_days": sum(
                1 for day in evidence["days"].values() if not day["complete"]
            ),
        },
    }
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="由盘后原始证据重建 index.json")
    parser.add_argument(
        "--evidence-root",
        default="docs/harness/postmarket-evidence/raw",
        help="盘后 raw 证据根目录",
    )
    parser.add_argument(
        "--output",
        default="docs/harness/postmarket-evidence/index.json",
        help="输出 index.json 路径（原子替换）",
    )
    parser.add_argument(
        "--fee-recovery-json",
        action="append",
        default=[],
        help="经逐笔核验的历史费用恢复 JSON；可重复传入",
    )
    parser.add_argument(
        "--score-analysis-output",
        help="显式专项复评：另存分层收益率/分数分析；日常不运行重抽样",
    )
    parser.add_argument(
        "--fee-recovery-baseline-index",
        type=Path,
        help="原始凭证归档不在场时，仅沿用该已验收索引登记且哈希完全相同的恢复层",
    )
    args = parser.parse_args()
    evidence_root = Path(args.evidence_root)
    if not evidence_root.is_dir():
        parser.error(f"evidence root 不存在或不是目录: {evidence_root}")
    fee_recovery_paths = [Path(item) for item in args.fee_recovery_json]
    for path in fee_recovery_paths:
        if not path.is_file():
            parser.error(f"费用恢复证据不存在: {path}")
    if (
        args.fee_recovery_baseline_index
        and not args.fee_recovery_baseline_index.is_file()
    ):
        parser.error("费用恢复登记索引不存在")
    result = _build_index(
        evidence_root, fee_recovery_paths, args.fee_recovery_baseline_index
    )
    if not result["evidence"]["days"]:
        parser.error(f"未发现 YYYYMMDD-session-N 原始证据目录: {evidence_root}")
    output = Path(args.output)
    analysis_path = (
        Path(args.score_analysis_output) if args.score_analysis_output else None
    )
    if analysis_path and analysis_path.resolve() == output.resolve():
        parser.error("专项分析不得覆盖索引")
    analysis = _score_analysis(result) if analysis_path else None
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=output.parent, delete=False
    ) as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        temp_path = Path(handle.name)
    os.replace(temp_path, output)
    if analysis is not None:
        analysis["source_index_sha256"] = _sha256(output)
        analysis_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=analysis_path.parent, delete=False
        ) as handle:
            json.dump(
                analysis,
                handle,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
                allow_nan=False,
            )
            handle.write("\n")
            analysis_temp = Path(handle.name)
        os.replace(analysis_temp, analysis_path)
    print(
        json.dumps(
            {
                "output": str(output),
                "schema_version": result["schema_version"],
                "closed_lots": result["round_trips"]["closed_lots"],
                "fee_complete_scored_closed_lots": result["round_trips"][
                    "fee_complete_scored_closed_lots"
                ],
                "eligible_closed_lots": result["round_trips"]["eligible_closed_lots"],
                "score_bucket_matches": result["index_consistency"][
                    "score_bucket_matches_eligible_closed"
                ],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
