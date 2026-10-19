"""模拟交易策略级收益归因 sub-service（任务 #6 - A）。

负责：
- `upsert_trade_attribution(trade_id)`：成交 trade 落库后计算/更新 score-weighted
  归因明细（一条 trade × N 条策略行）。
- `apply_trade_pnl_attribution(trade)`：PnL 已知后回填 `gross_pnl_share` /
  `net_pnl_share`（idempotent）。
- `compute_session_attribution(session_id)`：聚合 session 维度策略 KPI。
- `compute_session_daily_attribution(session_id)`：返回 session × 日 × 策略
  矩阵（用于堆叠柱图）。

设计要点：
- 归因方法学：score_weighted。从 `DecisionSnapshot.hunt_signals` 取 status='triggered'
  且 score>0 的策略，按 score 占比加权 → 每个策略一行；权重之和 = 1。
  （status 取值与 `StrategyResultStatus.TRIGGERED.value` 对齐；历史文档曾写 'ok'，
  实现自 T2 起只认 'triggered'，2026-10-19 同步文档与测试夹具。）
- buy 路径：直接读 hunt_signals 计算权重。
- sell 路径：FIFO 沿用同 session 同 symbol 上一笔 buy 的权重（不引入 lot tracking）。
- 缺失数据：找不到 hunt_signals / 全 status≠'triggered' / score 全 0 → 落单条
  `strategy_code='unattributed'` weight=1.0。
- 幂等：`paper_trade_attribution(trade_id, strategy_code)` UniqueConstraint，
  重复 upsert 不会产生重复行。
- 写入容错：所有公共入口包 try/except，logger.warning，**不**抛出，避免
  污染主交易链路。
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from typing import Any

from types import SimpleNamespace

from sqlalchemy.orm.attributes import flag_modified

from app.db.models import (
    DecisionSnapshot,
    PaperTrade,
    PaperTradeAttribution,
    PaperTradingSession,
)
from app.domain.strategies.signal_aggregator import mutex_winner_sort_key
from app.services import daily_perf_probe as perf
from app.services.paper_trading_helpers import (
    _filled_trade_quantity,
    _filled_trade_time,
    _to_normalized_text,
    build_entry_thesis,
    build_mutex_group_mapping,
)
from app.services.decision_snapshot_helper import find_trade_decision_snapshot
from app.services.paper_trading_base import (
    SERVICE_LAYER_L1_ATOMIC,
    BasePaperSubService,
)

logger = logging.getLogger(__name__)

ATTRIBUTION_METHOD_SCORE_WEIGHTED = "score_weighted"
UNATTRIBUTED_STRATEGY_CODE = "unattributed"


class AttributionService(BasePaperSubService):
    """模拟交易策略归因 sub-service。

    Phase B-16 layering（差距报告 3.4）：L1 atomic。虽然有 DB 写入，但语义上
    是"落单后补写归因行"的原子操作，不编排其它 sub-service；对外**不**发起任何
    跨域调用（``ALLOWED_CROSS_CALLS`` 为空）。被 ``orders`` / ``reconciler`` 在
    落库 / PnL 回填时反向调用。
    """

    SERVICE_LAYER = SERVICE_LAYER_L1_ATOMIC
    ALLOWED_CROSS_CALLS = frozenset()

    # ------------------------------------------------------------------
    # 写入入口
    # ------------------------------------------------------------------

    def upsert_trade_attribution(
        self, trade_id: int, *, commit: bool = True
    ) -> list[PaperTradeAttribution]:
        """成交 trade 落库后写/更新归因明细。

        - buy: 读 DecisionSnapshot.hunt_signals 计算权重。
        - sell: 沿用同 symbol 上一笔 buy 的归因权重（FIFO 简化）。
        """
        try:
            trade = self.db.get(PaperTrade, trade_id)
            if trade is None:
                logger.warning("attribution: trade %s not found, skip", trade_id)
                return []
            weights, reason, allocations = self._compute_weights_with_meta(trade)
            rows = self._upsert_rows(trade, weights, commit=commit)
            self._persist_attribution_v2(trade, weights, reason, allocations)
            if UNATTRIBUTED_STRATEGY_CODE in weights:
                perf.incr("attribution_v2.unattributed")
            else:
                perf.incr("attribution_v2.attributed")
            return rows
        except Exception as exc:  # noqa: BLE001 - 主链路必须不被污染
            logger.warning(
                "attribution upsert failed: trade_id=%s err=%s",
                trade_id,
                exc,
            )
            return []

    def apply_trade_pnl_attribution(self, trade: PaperTrade) -> None:
        """成交 PnL 已知后，按已存权重回填 gross/net pnl share（幂等）。"""
        if trade is None or trade.id is None:
            return
        try:
            rows = (
                self.db.query(PaperTradeAttribution)
                .filter(PaperTradeAttribution.trade_id == trade.id)
                .all()
            )
            # sell PnL 已知后必须按 FIFO 重新计算权重，不能沿用下单时零成交临时权重。
            if (trade.direction or "").lower() == "sell":
                rows = self.upsert_trade_attribution(trade.id)
                if not rows:
                    return
            elif not rows:
                rows = self.upsert_trade_attribution(trade.id)
                if not rows:
                    return
            gross = float(trade.gross_pnl) if trade.gross_pnl is not None else None
            net = float(trade.net_pnl) if trade.net_pnl is not None else None
            changed = False
            for row in rows:
                w = float(row.weight or 0.0)
                new_gross = gross * w if gross is not None else None
                new_net = net * w if net is not None else None
                if row.gross_pnl_share != new_gross:
                    row.gross_pnl_share = new_gross
                    changed = True
                if row.net_pnl_share != new_net:
                    row.net_pnl_share = new_net
                    changed = True
            if changed:
                self.db.commit()
            if (trade.direction or "").lower() == "sell" and gross is not None:
                attributed_gross = sum(
                    float(row.gross_pnl_share or 0.0) for row in rows
                )
                if abs(attributed_gross - gross) > 0.05:
                    perf.incr("attribution_v2.pnl_reconciliation_error")
            if (trade.direction or "").lower() == "sell" and net is not None:
                attributed_net = sum(float(row.net_pnl_share or 0.0) for row in rows)
                if abs(attributed_net - net) > 0.05:
                    perf.incr("attribution_v2.pnl_reconciliation_error")
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "attribution pnl apply failed: trade_id=%s err=%s",
                getattr(trade, "id", None),
                exc,
            )

    # ------------------------------------------------------------------
    # 聚合查询入口（被 API 端点调用）
    # ------------------------------------------------------------------

    def compute_session_attribution(
        self, session_id: int, dimension: str = "strategy_contribution"
    ) -> list[dict[str, Any]]:
        """按 strategy_code 聚合 session 内所有归因行的 KPI 字典。

        返回字段（仅原始数据，DTO 由 API 层包装）：
        - strategy_code / strategy_name
        - cumulative_gross_pnl / cumulative_net_pnl
        - trade_count（distinct trade_id）
        - win_rate（net_pnl_share > 0 的 trade 比例）
        - avg_profit / avg_loss / max_single_gain / max_single_loss
        - sharpe（基于日级 net_pnl_share 序列）
        """
        rows = (
            self.db.query(PaperTradeAttribution, PaperTrade)
            .join(PaperTrade, PaperTrade.id == PaperTradeAttribution.trade_id)
            .filter(PaperTradeAttribution.session_id == session_id)
            .order_by(PaperTrade.filled_at.asc())
            .all()
        )
        if not rows:
            return []

        if dimension == "entry_route":
            return self._kpi_rows_from_buckets(
                self._entry_route_buckets(session_id), session_id=session_id
            )

        mutex, _weights = self._session_mutex_and_weights(session_id)
        by_code: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "trade_ids": set(),
                "gross_shares": [],
                "net_shares": [],
                "daily_net": defaultdict(float),  # date_str → net_pnl_share
            }
        )
        for attr, trade in rows:
            code = attr.strategy_code
            if dimension == "signal_family":
                code = mutex.get(str(code), str(code)) or str(code)
            bucket = by_code[code]
            bucket["trade_ids"].add(trade.id)
            if attr.gross_pnl_share is not None:
                bucket["gross_shares"].append(float(attr.gross_pnl_share))
            if attr.net_pnl_share is not None:
                bucket["net_shares"].append(float(attr.net_pnl_share))
                date_key = (
                    trade.filled_at.date().isoformat()
                    if trade.filled_at
                    else trade.created_at.date().isoformat()
                )
                bucket["daily_net"][date_key] += float(attr.net_pnl_share)
        return self._kpi_rows_from_buckets(by_code, session_id=session_id)

    def _kpi_rows_from_buckets(
        self, by_code: dict[str, dict[str, Any]], *, session_id: int
    ) -> list[dict[str, Any]]:
        registry = self._service.registry
        out: list[dict[str, Any]] = []
        for code, bucket in by_code.items():
            net_shares: list[float] = bucket["net_shares"]
            gross_shares: list[float] = bucket["gross_shares"]
            profits = [v for v in net_shares if v > 0]
            losses = [v for v in net_shares if v < 0]
            cumulative_gross = sum(gross_shares) if gross_shares else 0.0
            cumulative_net = sum(net_shares) if net_shares else 0.0
            trade_count = len(bucket["trade_ids"])
            win_rate = len(profits) / len(net_shares) if net_shares else 0.0

            daily_series = sorted(bucket["daily_net"].items())
            sharpe = _sharpe_from_daily_pnl([pnl for _, pnl in daily_series])

            try:
                meta = (
                    registry.get_meta(code)
                    if code != UNATTRIBUTED_STRATEGY_CODE
                    else None
                )
            except Exception:
                meta = None
            strategy_name = meta.name if meta is not None else None

            out.append(
                {
                    "strategy_code": code,
                    "strategy_name": strategy_name,
                    "cumulative_gross_pnl": cumulative_gross,
                    "cumulative_net_pnl": cumulative_net,
                    "trade_count": trade_count,
                    "win_rate": win_rate,
                    "avg_profit": (sum(profits) / len(profits) if profits else None),
                    "avg_loss": (sum(losses) / len(losses) if losses else None),
                    "max_single_gain": max(net_shares) if net_shares else None,
                    "max_single_loss": min(net_shares) if net_shares else None,
                    "sharpe": sharpe,
                }
            )

        out.sort(key=lambda x: x["cumulative_net_pnl"], reverse=True)
        return out

    def compute_session_daily_attribution(
        self, session_id: int
    ) -> list[dict[str, Any]]:
        """返回 [{trade_date, strategy_code, gross_pnl, net_pnl, trade_count}, ...]。"""
        rows = (
            self.db.query(PaperTradeAttribution, PaperTrade)
            .join(PaperTrade, PaperTrade.id == PaperTradeAttribution.trade_id)
            .filter(PaperTradeAttribution.session_id == session_id)
            .order_by(PaperTrade.filled_at.asc())
            .all()
        )
        bucket: dict[tuple[str, str], dict[str, Any]] = {}
        for attr, trade in rows:
            date_key = (
                trade.filled_at.date().isoformat()
                if trade.filled_at
                else trade.created_at.date().isoformat()
            )
            key = (date_key, attr.strategy_code)
            entry = bucket.setdefault(
                key,
                {
                    "trade_date": date_key,
                    "strategy_code": attr.strategy_code,
                    "gross_pnl": 0.0,
                    "net_pnl": 0.0,
                    "trade_ids": set(),
                },
            )
            entry["gross_pnl"] += float(attr.gross_pnl_share or 0.0)
            entry["net_pnl"] += float(attr.net_pnl_share or 0.0)
            entry["trade_ids"].add(trade.id)
        out = []
        for entry in bucket.values():
            entry["trade_count"] = len(entry["trade_ids"])
            del entry["trade_ids"]
            out.append(entry)
        out.sort(key=lambda x: (x["trade_date"], x["strategy_code"]))
        return out

    def summarize_attribution_coverage(self, session_id: int) -> dict[str, Any]:
        rows = (
            self.db.query(PaperTradeAttribution, PaperTrade)
            .join(PaperTrade, PaperTrade.id == PaperTradeAttribution.trade_id)
            .filter(PaperTradeAttribution.session_id == session_id)
            .all()
        )
        attributed_ids: set[int] = set()
        unattributed_ids: set[int] = set()
        reasons: dict[str, int] = defaultdict(int)
        source_gross = 0.0
        source_net = 0.0
        attr_gross = 0.0
        attr_net = 0.0
        seen_trades: set[int] = set()
        for attr, trade in rows:
            if attr.strategy_code == UNATTRIBUTED_STRATEGY_CODE:
                unattributed_ids.add(trade.id)
                extra = trade.extra if isinstance(trade.extra, dict) else {}
                v2 = extra.get("attribution_v2") if isinstance(extra, dict) else {}
                reason = (
                    (v2 or {}).get("unattributed_reason")
                    if isinstance(v2, dict)
                    else None
                ) or "unknown"
                reasons[str(reason)] += 1
            else:
                attributed_ids.add(trade.id)
            attr_gross += float(attr.gross_pnl_share or 0.0)
            attr_net += float(attr.net_pnl_share or 0.0)
            if trade.id not in seen_trades:
                seen_trades.add(trade.id)
                source_gross += float(trade.gross_pnl or 0.0)
                source_net += float(trade.net_pnl or 0.0)
        unattributed_ids -= attributed_ids
        return {
            "attributed_trade_count": len(attributed_ids),
            "unattributed_trade_count": len(unattributed_ids),
            "unattributed_reasons": dict(reasons),
            "gross_pnl_source_total": source_gross,
            "gross_pnl_attributed_total": attr_gross,
            "gross_pnl_delta": attr_gross - source_gross,
            "net_pnl_source_total": source_net,
            "net_pnl_attributed_total": attr_net,
            "net_pnl_delta": attr_net - source_net,
        }

    def rebuild_session_attribution(
        self, session_id: int, *, dry_run: bool = True
    ) -> dict[str, Any]:
        trades = (
            self.db.query(PaperTrade)
            .filter(PaperTrade.session_id == session_id)
            .order_by(PaperTrade.submitted_at.asc(), PaperTrade.id.asc())
            .all()
        )
        errors: list[str] = []
        computed: list[tuple[PaperTrade, dict[str, float], str | None, list]] = []
        for trade in trades:
            weights, reason, allocations = self._compute_weights_with_meta(
                trade, persist_thesis=False
            )
            weight_sum = sum(weights.values())
            if abs(weight_sum - 1.0) > 1e-6:
                errors.append(f"trade {trade.id} weight_sum={weight_sum}")
            gross = (
                float(trade.gross_pnl or 0.0) if trade.gross_pnl is not None else None
            )
            net = float(trade.net_pnl or 0.0) if trade.net_pnl is not None else None
            if (trade.direction or "").lower() == "sell" and gross is not None:
                attributed_gross = sum(gross * w for w in weights.values())
                if abs(attributed_gross - gross) > 0.05:
                    errors.append(
                        f"trade {trade.id} gross delta={attributed_gross - gross}"
                    )
            if (trade.direction or "").lower() == "sell" and net is not None:
                attributed_net = sum(net * w for w in weights.values())
                if abs(attributed_net - net) > 0.05:
                    errors.append(f"trade {trade.id} net delta={attributed_net - net}")
            computed.append((trade, weights, reason, allocations))
        coverage_preview = {
            "trade_count": len(trades),
            "error_count": len(errors),
            "errors": errors[:20],
        }
        if dry_run or errors:
            return {
                "dry_run": True,
                "applied": False,
                "ok": not errors,
                **coverage_preview,
            }
        try:
            for trade, weights, reason, allocations in computed:
                if (trade.direction or "").lower() == "buy":
                    decision = self._find_decision_snapshot(trade)
                    extra = trade.extra if isinstance(trade.extra, dict) else {}
                    if decision is not None and not extra.get("entry_thesis"):
                        mutex_groups, member_weights = self._session_mutex_and_weights(
                            trade.session_id
                        )
                        contrib = self._recompute_independent_contributions(
                            decision.hunt_signals or [],
                            mutex_groups,
                            member_weights,
                        )
                        if contrib:
                            self._maybe_backfill_entry_thesis(
                                trade, decision, contrib, mutex_groups
                            )
                self._upsert_rows(trade, weights, commit=False)
                self._persist_attribution_v2(trade, weights, reason, allocations)
            self.db.flush()
            coverage = self.summarize_attribution_coverage(session_id)
            session = self.db.get(PaperTradingSession, session_id)
            if session is not None:
                manifest = dict(session.input_manifest or {})
                migrations = dict(manifest.get("migrations") or {})
                migrations["attribution_v2"] = {
                    "version": "attribution_v2",
                    "applied_at": __import__("datetime")
                    .datetime.now(__import__("zoneinfo").ZoneInfo("Asia/Shanghai"))
                    .isoformat(timespec="seconds"),
                    "row_count": len(computed),
                    "coverage": coverage,
                }
                manifest["migrations"] = migrations
                session.input_manifest = manifest
            self.db.commit()
            return {
                "dry_run": False,
                "applied": True,
                "ok": True,
                "row_count": len(computed),
                "coverage": coverage,
            }
        except Exception as exc:  # noqa: BLE001
            self.db.rollback()
            logger.warning("attribution rebuild failed: %s", exc, exc_info=True)
            return {
                "dry_run": False,
                "applied": False,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }

    def _entry_route_buckets(self, session_id: int) -> dict[str, dict[str, Any]]:
        trades = (
            self.db.query(PaperTrade).filter(PaperTrade.session_id == session_id).all()
        )
        by_code: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "trade_ids": set(),
                "gross_shares": [],
                "net_shares": [],
                "daily_net": defaultdict(float),
            }
        )
        for trade in trades:
            route_weights = self._entry_route_weights(trade)
            gross = float(trade.gross_pnl) if trade.gross_pnl is not None else None
            net = float(trade.net_pnl) if trade.net_pnl is not None else None
            date_key = (
                trade.filled_at.date().isoformat()
                if trade.filled_at
                else trade.created_at.date().isoformat()
            )
            for route, weight in route_weights.items():
                bucket = by_code[str(route)]
                bucket["trade_ids"].add(trade.id)
                if gross is not None:
                    bucket["gross_shares"].append(gross * weight)
                if net is not None:
                    bucket["net_shares"].append(net * weight)
                    bucket["daily_net"][date_key] += net * weight
        return by_code

    def _entry_route_from_buy(self, trade: PaperTrade) -> str:
        extra = trade.extra if isinstance(trade.extra, dict) else {}
        thesis = extra.get("entry_thesis") if isinstance(extra, dict) else {}
        if isinstance(thesis, dict) and thesis.get("primary_trigger"):
            return str(thesis["primary_trigger"])
        return str(trade.trigger_strategy_code or UNATTRIBUTED_STRATEGY_CODE)

    def _entry_route_weights(self, trade: PaperTrade) -> dict[str, float]:
        if (trade.direction or "").lower() != "sell":
            return {self._entry_route_from_buy(trade): 1.0}
        _mixed, allocations = self._fifo_sell_weights(trade)
        if not allocations:
            return {UNATTRIBUTED_STRATEGY_CODE: 1.0}
        total_qty = sum(int(item["quantity"]) for item in allocations)
        if total_qty <= 0:
            return {UNATTRIBUTED_STRATEGY_CODE: 1.0}
        weights: dict[str, float] = defaultdict(float)
        for item in allocations:
            buy = self.db.get(PaperTrade, item["buy_trade_id"])
            route = (
                self._entry_route_from_buy(buy)
                if buy is not None
                else UNATTRIBUTED_STRATEGY_CODE
            )
            weights[route] += int(item["quantity"]) / total_qty
        return dict(weights)

    # ------------------------------------------------------------------
    # 内部 helper
    # ------------------------------------------------------------------

    def _compute_weights(self, trade: PaperTrade) -> dict[str, float]:
        weights, _reason, _allocations = self._compute_weights_with_meta(trade)
        return weights

    def _compute_weights_with_meta(
        self, trade: PaperTrade, *, persist_thesis: bool = True
    ) -> tuple[dict[str, float], str | None, list[dict[str, Any]]]:
        direction = (trade.direction or "").lower()
        if direction == "sell":
            mixed, allocations = self._fifo_sell_weights(trade)
            if mixed:
                reason = None
                if list(mixed.keys()) == [UNATTRIBUTED_STRATEGY_CODE]:
                    reason = "fifo_unattributed"
                return mixed, reason, allocations
            return {UNATTRIBUTED_STRATEGY_CODE: 1.0}, "no_fifo_buy_lots", []
        weights, reason = self._compute_buy_weights(
            trade, persist_thesis=persist_thesis
        )
        return weights, reason, []

    def _persist_attribution_v2(
        self,
        trade: PaperTrade,
        weights: dict[str, float],
        reason: str | None,
        allocations: list[dict[str, Any]],
    ) -> None:
        extra = trade.extra if isinstance(trade.extra, dict) else {}
        attributed = UNATTRIBUTED_STRATEGY_CODE not in weights
        trade.extra = {
            **extra,
            "attribution_v2": {
                "status": "attributed" if attributed else "unattributed",
                "unattributed_reason": None if attributed else (reason or "unknown"),
                "fifo_entry_allocations": allocations,
                "weight_sum": round(sum(weights.values()), 6),
            },
        }
        flag_modified(trade, "extra")

    def _session_mutex_and_weights(
        self, session_id: int
    ) -> tuple[dict[str, str], dict[str, float]]:
        session = self.db.get(PaperTradingSession, session_id)
        members = []
        if session is not None:
            members = list((session.group_snapshot or {}).get("members") or [])
        ns_members = []
        member_weights: dict[str, float] = {}
        for item in members:
            if isinstance(item, dict):
                ns_members.append(SimpleNamespace(**item))
                code = str(item.get("strategy_code") or "")
                try:
                    member_weights[code] = float(item.get("weight") or 1.0)
                except (TypeError, ValueError):
                    member_weights[code] = 1.0
            else:
                ns_members.append(item)
                code = str(getattr(item, "strategy_code", "") or "")
                try:
                    member_weights[code] = float(getattr(item, "weight", 1.0) or 1.0)
                except (TypeError, ValueError):
                    member_weights[code] = 1.0
        return build_mutex_group_mapping(ns_members), member_weights

    def _compute_buy_weights(
        self, trade: PaperTrade, *, persist_thesis: bool = True
    ) -> tuple[dict[str, float], str | None]:
        """独立族入选策略按 score × member weight 归一。"""
        extra = trade.extra if isinstance(trade.extra, dict) else {}
        thesis = (
            extra.get("entry_thesis")
            if isinstance(extra.get("entry_thesis"), dict)
            else {}
        )
        decision = self._find_decision_snapshot(trade)
        if decision is not None and not thesis:
            dec_extra = decision.extra if isinstance(decision.extra, dict) else {}
            if isinstance(dec_extra.get("entry_thesis"), dict):
                thesis = dec_extra["entry_thesis"]
        mutex_groups, member_weights = self._session_mutex_and_weights(trade.session_id)
        selected = thesis.get("selected_trigger_by_family") if thesis else None
        weighted = thesis.get("weighted_contributions") if thesis else None
        contrib: dict[str, float] = {}
        if isinstance(selected, dict) and selected:
            weighted = weighted if isinstance(weighted, dict) else {}
            for code in selected.values():
                key = str(code)
                try:
                    contrib[key] = float(weighted.get(key, 0.0) or 0.0)
                except (TypeError, ValueError):
                    contrib[key] = 0.0
        elif decision is not None:
            contrib = self._recompute_independent_contributions(
                decision.hunt_signals or [],
                mutex_groups,
                member_weights,
            )
            if contrib and not thesis and persist_thesis:
                self._maybe_backfill_entry_thesis(
                    trade, decision, contrib, mutex_groups
                )
        elif thesis:
            return {UNATTRIBUTED_STRATEGY_CODE: 1.0}, "no_triggered_hunt"
        else:
            return {UNATTRIBUTED_STRATEGY_CODE: 1.0}, "no_linked_decision"
        contrib = {k: v for k, v in contrib.items() if v > 0 and k}
        total = sum(contrib.values())
        if total <= 0:
            reason = (
                "no_triggered_hunt" if decision is not None else "no_linked_decision"
            )
            return {UNATTRIBUTED_STRATEGY_CODE: 1.0}, reason
        return {k: v / total for k, v in contrib.items()}, None

    def _recompute_independent_contributions(
        self,
        signals: list[Any],
        mutex_groups: dict[str, str],
        member_weights: dict[str, float],
    ) -> dict[str, float]:
        triggered: list[tuple[str, float, float]] = []
        for item in signals or []:
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "").lower()
            code = str(item.get("strategy_code") or "")
            if status != "triggered" or not code:
                continue
            try:
                score = float(item.get("score") or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            weight = float(member_weights.get(code, 1.0))
            triggered.append((code, score, weight))
        by_family: dict[str, list[tuple[str, float, float]]] = {}
        standalone: list[tuple[str, float, float]] = []
        for code, score, weight in triggered:
            family = mutex_groups.get(code) or ""
            if not family:
                standalone.append((code, score, weight))
                continue
            by_family.setdefault(family, []).append((code, score, weight))
        selected: dict[str, float] = {}
        for items in by_family.values():
            winner = max(
                items,
                key=lambda item: mutex_winner_sort_key(item[0], item[1], item[2]),
            )
            selected[winner[0]] = winner[1] * winner[2]
        for code, score, weight in standalone:
            selected[code] = score * weight
        return {code: contrib for code, contrib in selected.items() if contrib > 0}

    def _maybe_backfill_entry_thesis(
        self,
        trade: PaperTrade,
        decision: DecisionSnapshot,
        contrib: dict[str, float],
        mutex_groups: dict[str, str],
    ) -> None:
        extra = trade.extra if isinstance(trade.extra, dict) else {}
        if extra.get("entry_thesis"):
            return
        session = self.db.get(PaperTradingSession, trade.session_id)
        policy = (session.action_policy_snapshot or {}) if session is not None else {}
        try:
            fallback = int(policy.get("time_stop_days") or 0)
        except (TypeError, ValueError):
            fallback = 0
        hunt_results = []
        for item in decision.hunt_signals or []:
            if not isinstance(item, dict):
                continue
            hunt_results.append(
                SimpleNamespace(
                    strategy_code=item.get("strategy_code"),
                    status=item.get("status"),
                    score=item.get("score"),
                )
            )
        _mutex, member_weights = self._session_mutex_and_weights(trade.session_id)
        all_weighted: dict[str, float] = {}
        for item in hunt_results:
            code = str(getattr(item, "strategy_code", "") or "")
            status = str(getattr(item, "status", "") or "").lower()
            if not code or status != "triggered":
                continue
            try:
                score = float(getattr(item, "score", 0.0) or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            all_weighted[code] = score * float(member_weights.get(code, 1.0))
        families = sorted({mutex_groups.get(code, code) for code in contrib})
        selected = {mutex_groups.get(code, code): code for code in contrib}
        thesis = build_entry_thesis(
            aggregated_detail={
                "top_hunt_code": max(contrib, key=contrib.get) if contrib else None,
                "triggered_signal_families": families,
                "selected_trigger_by_family": selected,
                "weighted_contributions": {
                    k: round(v, 6) for k, v in all_weighted.items()
                },
            },
            hunt_results=hunt_results,
            frozen_mutex_groups=mutex_groups,
            strategy_horizon_provider=(
                self._service.registry.get_meta
                if self._service.registry is not None
                else None
            ),
            fallback_time_stop_days=fallback,
        )
        trade.extra = {**extra, "entry_thesis": thesis}
        flag_modified(trade, "extra")
        if decision is not None:
            dec_extra = decision.extra if isinstance(decision.extra, dict) else {}
            if not dec_extra.get("entry_thesis"):
                decision.extra = {**dec_extra, "entry_thesis": dict(thesis)}
                flag_modified(decision, "extra")

    def fifo_sell_allocations(self, trade: PaperTrade) -> list[dict[str, Any]]:
        """按归因链同一 FIFO 口径返回本次卖单实际消费的买入 lot。"""
        sell_qty = _filled_trade_quantity(trade)
        if sell_qty <= 0:
            sell_qty = int(getattr(trade, "quantity", 0) or 0)
        if sell_qty <= 0:
            return []
        rows = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == trade.session_id,
                PaperTrade.symbol == trade.symbol,
                PaperTrade.order_status.in_(["filled", "partially_filled"]),
            )
            .all()
        )

        def _sort_key(item: PaperTrade) -> tuple:
            t = _filled_trade_time(item) or item.created_at
            return (t, int(item.id or 0))

        lots: list[list[Any]] = []
        allocations: list[dict[str, Any]] = []
        for item in sorted(rows, key=_sort_key):
            qty = _filled_trade_quantity(item)
            if qty <= 0:
                continue
            direction = _to_normalized_text(item.direction)
            if item.id == trade.id:
                remaining = sell_qty
                while remaining > 0 and lots:
                    lot_qty, lot_trade = lots[0][0], lots[0][1]
                    consume = min(int(lot_qty), remaining)
                    allocations.append(
                        {
                            "buy_trade_id": lot_trade.id,
                            "quantity": consume,
                        }
                    )
                    lot_qty -= consume
                    remaining -= consume
                    if lot_qty <= 0:
                        lots.pop(0)
                    else:
                        lots[0][0] = lot_qty
                break
            if direction == "buy":
                lots.append([qty, item])
                continue
            if direction != "sell":
                continue
            remaining = qty
            while remaining > 0 and lots:
                lot_qty = int(lots[0][0])
                consume = min(lot_qty, remaining)
                lot_qty -= consume
                remaining -= consume
                if lot_qty <= 0:
                    lots.pop(0)
                else:
                    lots[0][0] = lot_qty
        return allocations

    def _fifo_sell_weights(
        self, trade: PaperTrade
    ) -> tuple[dict[str, float], list[dict[str, Any]]]:
        """按实际成交数量 FIFO 消费 buy lots，混合 lot 贡献权重。"""
        allocations = self.fifo_sell_allocations(trade)
        if not allocations:
            return {}, []
        mixed: dict[str, float] = defaultdict(float)
        total_qty = sum(int(item["quantity"]) for item in allocations)
        if total_qty <= 0:
            return {}, allocations
        for item in allocations:
            buy = self.db.get(PaperTrade, item["buy_trade_id"])
            if buy is None:
                continue
            buy_rows = (
                self.db.query(PaperTradeAttribution)
                .filter(PaperTradeAttribution.trade_id == buy.id)
                .all()
            )
            if buy_rows:
                weights = {r.strategy_code: float(r.weight or 0.0) for r in buy_rows}
            else:
                weights, _reason = self._compute_buy_weights(buy, persist_thesis=False)
            share = int(item["quantity"]) / total_qty
            for code, weight in weights.items():
                mixed[code] += weight * share
        total = sum(mixed.values())
        if total <= 0:
            return {UNATTRIBUTED_STRATEGY_CODE: 1.0}, allocations
        return {k: v / total for k, v in mixed.items()}, allocations

    def _find_decision_snapshot(self, trade: PaperTrade) -> DecisionSnapshot | None:
        """复用 `find_trade_decision_snapshot` helper。"""
        try:
            return find_trade_decision_snapshot(
                self.db,
                context_type="paper_trading",
                context_id=trade.session_id,
                trade_id=trade.id,
                symbol=trade.symbol,
                trade_time_candidates=[
                    trade.filled_at,
                    trade.submitted_at,
                    trade.created_at,
                ],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "find_trade_decision_snapshot failed: trade_id=%s err=%s",
                trade.id,
                exc,
            )
            return None

    def _upsert_rows(
        self,
        trade: PaperTrade,
        weights: dict[str, float],
        *,
        commit: bool = True,
    ) -> list[PaperTradeAttribution]:
        """根据 weights 字典 upsert 到 paper_trade_attribution。

        - 已存在 (trade_id, strategy_code) → 更新 weight + pnl share。
        - 新策略 → 插入。
        - 已存在但本次 weights 中无 → 删除（确保权重口径一致）。
        """
        if not weights:
            return []
        existing = (
            self.db.query(PaperTradeAttribution)
            .filter(PaperTradeAttribution.trade_id == trade.id)
            .all()
        )
        existing_map: dict[str, PaperTradeAttribution] = {
            r.strategy_code: r for r in existing
        }
        gross = trade.gross_pnl
        net = trade.net_pnl
        out: list[PaperTradeAttribution] = []
        kept_codes: set[str] = set()
        for code, weight in weights.items():
            kept_codes.add(code)
            row = existing_map.get(code)
            new_gross_share = (
                float(gross) * float(weight) if gross is not None else None
            )
            new_net_share = float(net) * float(weight) if net is not None else None
            if row is None:
                row = PaperTradeAttribution(
                    trade_id=trade.id,
                    session_id=trade.session_id,
                    strategy_code=code,
                    weight=float(weight),
                    gross_pnl_share=new_gross_share,
                    net_pnl_share=new_net_share,
                    attribution_method=ATTRIBUTION_METHOD_SCORE_WEIGHTED,
                )
                self.db.add(row)
            else:
                row.weight = float(weight)
                row.gross_pnl_share = new_gross_share
                row.net_pnl_share = new_net_share
                row.attribution_method = ATTRIBUTION_METHOD_SCORE_WEIGHTED
            out.append(row)
        # 删除已不在本次权重中的旧 strategy 行
        for code, row in existing_map.items():
            if code not in kept_codes:
                self.db.delete(row)
        if commit:
            self.db.commit()
        return out


# ---------------------------------------------------------------------------
# 纯函数 helper（无 DB 依赖，便于测试）
# ---------------------------------------------------------------------------


def _sharpe_from_daily_pnl(daily_pnls: list[float]) -> float | None:
    """基于日级 PnL 序列计算简化 Sharpe（年化 252）。

    与 ComparisonService 中的 sharpe 不同：这里 daily_pnls 是绝对 PnL 数值
    （不是收益率），用于策略级别的 PnL 序列离散度衡量；当样本不足或
    标准差为 0 返回 None。
    """
    if len(daily_pnls) < 2:
        return None
    mean = sum(daily_pnls) / len(daily_pnls)
    variance = sum((p - mean) ** 2 for p in daily_pnls) / (len(daily_pnls) - 1)
    if variance <= 0:
        return None
    std = math.sqrt(variance)
    return mean / std * math.sqrt(252)
