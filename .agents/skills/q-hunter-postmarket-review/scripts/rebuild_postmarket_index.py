#!/usr/bin/env python3
"""由盘后原始证据重建可审计的模拟盘样本索引。

只读 ``raw/YYYYMMDD-session-N``，每次完整重算并原子替换 index；绝不修改原始
证据、服务端状态或历史订单。该索引是派生物，所有计数都保留 lot 明细和源文件哈希。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 3
ANALYSIS_VERSION = "postmarket_lot_fifo_v3_fee_recovery_overlay"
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
    return result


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
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    overrides: dict[str, dict[str, Any]] = {}
    sources: list[dict[str, Any]] = []
    for path in paths:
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
                    raise ValueError(f"费用恢复源文件不存在: {source_path}")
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
                "declared_source_hashes_verified": isinstance(source_files, dict),
            }
        )
    return overrides, sources


def _load_evidence(
    root: Path,
) -> tuple[
    dict[int, dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, Any],
]:
    sessions: dict[int, dict[str, Any]] = {}
    decisions: list[dict[str, Any]] = []
    trades_by_id: dict[int, dict[str, Any]] = {}
    evidence: dict[str, Any] = {"days": {}, "raw_sha256": {}}

    for child in sorted(root.iterdir() if root.exists() else []):
        match = _DIR_PATTERN.match(child.name)
        if not child.is_dir() or match is None:
            continue
        date = f"{match.group('date')[:4]}-{match.group('date')[4:6]}-{match.group('date')[6:]}"
        session_id = int(match.group("session"))
        key = f"{date}/session-{session_id}"
        files = {
            name: child / name
            for name in ("session.json", "trades.json", "decisions.json")
        }
        availability = {name: path.exists() for name, path in files.items()}
        hashes = {name: _sha256(path) for name, path in files.items() if path.exists()}
        evidence["days"][key] = {
            "date": date,
            "session_id": session_id,
            "complete": all(availability.values()),
            "files": availability,
            "sha256": hashes,
        }
        evidence["raw_sha256"][key] = hashes
        if files["session.json"].exists():
            session = _read_json(files["session.json"])
            if session:
                sessions[session_id] = session
        if files["decisions.json"].exists():
            payload = _read_json(files["decisions.json"])
            for row in _items(payload):
                row = dict(row)
                row["_evidence_date"] = date
                row["_evidence_session_id"] = session_id
                decisions.append(row)
        if files["trades.json"].exists():
            for row in _items(_read_json(files["trades.json"])):
                trade_id = row.get("id")
                if trade_id is None:
                    continue
                try:
                    trade_id = int(trade_id)
                except (TypeError, ValueError):
                    continue
                old = trades_by_id.get(trade_id)
                if old is None or _time_key(row) >= _time_key(old):
                    trades_by_id[trade_id] = dict(row)

    return sessions, decisions, list(trades_by_id.values()), evidence


def _entry_metadata(decisions: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    entries: dict[int, dict[str, Any]] = {}
    for row in decisions:
        if row.get("final_action") not in {"open", "add"}:
            continue
        linked_id = row.get("linked_trade_id") or row.get("trade_id")
        try:
            trade_id = int(linked_id)
        except (TypeError, ValueError):
            continue
        entries[trade_id] = {
            "score": _number(row.get("final_score")),
            "primary": _primary(row),
            "generation": _generation(row),
            "decision_id": row.get("id"),
            "decision_time": row.get("decision_time"),
        }
    return entries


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
        # 整笔卖单可能被 FIFO 拆分成多个 buy lot（如 20260922 sell 601218 1500 股
        # 拆为 1400+100 两个持仓），gross/net/fee 必须按数量比例分摊到每个 lot，
        # 否则每个 lot 都会重复记整笔净收益（双倍扣除）。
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
            lot_key = f"{buy.get('id')}:{trade.get('id')}:{consumed}"
            fee_status = _fee_state(trade)
            trade_net = _number(trade.get("net_pnl"))
            # 分摊前按整笔口径判断 fee_complete（覆盖完整性与 trade 级别费率一致）
            fee_complete = (
                fee_status in {"actual", "confirmed_zero"}
                and str(trade.get("realized_fee_coverage") or "") == "full_lifecycle"
                and trade_net is not None
            )
            fee_source = "production_full_lifecycle" if fee_complete else "missing"
            trade_fee_total = _number(trade.get("realized_pnl_fee_total"))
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
                fee_complete = net_pnl is not None and realized_fee_total is not None
                if fee_complete:
                    fee_status = "actual"
                    fee_source = "historical_fee_recovery"
                gross_pnl = round(_number(trade.get("gross_pnl")) * ratio, 2)
            else:
                # 生产路径：整笔卖单金额按 lot 数量比例分摊
                net_pnl = (
                    (round(trade_net * ratio, 2) if trade_net is not None else None)
                    if fee_complete
                    else None
                )
                realized_fee_total = (
                    round(trade_fee_total * ratio, 2)
                    if trade_fee_total is not None
                    else None
                )
                gross_pnl = (
                    round(_number(trade.get("gross_pnl")) * ratio, 2)
                    if _number(trade.get("gross_pnl")) is not None
                    else None
                )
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
                    "entry_generation": entry_generation,
                    "exit_generation": exit_generation,
                    "generation_relation": (
                        "same"
                        if entry_generation != "generation_unknown"
                        and entry_generation == exit_generation
                        else (
                            "cross"
                            if entry_generation != "generation_unknown"
                            and exit_generation != "generation_unknown"
                            else "unknown"
                        )
                    ),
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


def _build_index(
    root: Path, fee_recovery_paths: list[Path] | None = None
) -> dict[str, Any]:
    sessions, decisions, trades, evidence = _load_evidence(root)
    fee_overrides, fee_sources = _load_fee_recovery_overrides(fee_recovery_paths or [])
    entries = _entry_metadata(decisions)
    closed_lots, open_lots = _fifo_lots(trades, entries, fee_overrides)
    usable = [
        lot
        for lot in closed_lots
        if lot["fee_complete"] and lot["entry_score"] is not None
    ]
    same_generation_usable = [
        lot for lot in usable if lot["generation_relation"] == "same"
    ]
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
    all_generations = Counter()
    actionable = Counter()
    funnel = Counter()
    for row in decisions:
        action = str(row.get("final_action") or "")
        if action not in {"open", "add"}:
            continue
        generation = _generation(row)
        all_generations[generation] += 1
        detail = _detail(row)
        dispatch = (
            detail.get("dispatch") if isinstance(detail.get("dispatch"), dict) else {}
        )
        outcome = str(dispatch.get("outcome") or "missing")
        actionable[f"{action}:{outcome}"] += 1
        funnel[f"{generation}:{action}:{outcome}"] += 1
    closed_by_bucket = sum(int(bucket["n"]) for bucket in buckets.values())
    result = {
        "schema_version": SCHEMA_VERSION,
        "analysis_version": ANALYSIS_VERSION,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "evidence": evidence,
        "fee_recovery_overlays": fee_sources,
        "source_counts": {
            "sessions": len(sessions),
            "decisions": len(decisions),
            "unique_trades": len(trades),
            "entry_decisions_linked": len(entries),
        },
        "generation": {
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
        "index_consistency": {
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
    args = parser.parse_args()
    evidence_root = Path(args.evidence_root)
    if not evidence_root.is_dir():
        parser.error(f"evidence root 不存在或不是目录: {evidence_root}")
    fee_recovery_paths = [Path(item) for item in args.fee_recovery_json]
    for path in fee_recovery_paths:
        if not path.is_file():
            parser.error(f"费用恢复证据不存在: {path}")
    result = _build_index(evidence_root, fee_recovery_paths)
    if not result["evidence"]["days"]:
        parser.error(f"未发现 YYYYMMDD-session-N 原始证据目录: {evidence_root}")
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=output.parent, delete=False
    ) as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        temp_path = Path(handle.name)
    os.replace(temp_path, output)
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
