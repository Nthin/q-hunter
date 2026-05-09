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
- 归因方法学：score_weighted。从 `DecisionSnapshot.hunt_signals` 取 status='ok'
  且 score>0 的策略，按 score 占比加权 → 每个策略一行；权重之和 = 1。
- buy 路径：直接读 hunt_signals 计算权重。
- sell 路径：FIFO 沿用同 session 同 symbol 上一笔 buy 的权重（不引入 lot tracking）。
- 缺失数据：找不到 hunt_signals / 全 status≠ok / score 全 0 → 落单条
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

from app.db.models import (
    DecisionSnapshot,
    PaperTrade,
    PaperTradeAttribution,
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
        self, trade_id: int
    ) -> list[PaperTradeAttribution]:
        """成交 trade 落库后写/更新归因明细。

        - buy: 读 DecisionSnapshot.hunt_signals 计算权重。
        - sell: 沿用同 symbol 上一笔 buy 的归因权重（FIFO 简化）。
        """
        try:
            trade = self.db.get(PaperTrade, trade_id)
            if trade is None:
                logger.warning(
                    "attribution: trade %s not found, skip", trade_id
                )
                return []
            weights = self._compute_weights(trade)
            return self._upsert_rows(trade, weights)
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
            if not rows:
                # 还没有归因行（例如 hook 没跑过），尝试创建一遍
                rows = self.upsert_trade_attribution(trade.id)
                if not rows:
                    return
            gross = (
                float(trade.gross_pnl)
                if trade.gross_pnl is not None
                else None
            )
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
        self, session_id: int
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

        # 按 strategy_code 聚合
        by_code: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "trade_ids": set(),
                "gross_shares": [],
                "net_shares": [],
                "daily_net": defaultdict(float),  # date_str → net_pnl_share
            }
        )
        for attr, trade in rows:
            bucket = by_code[attr.strategy_code]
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
            win_rate = (
                len(profits) / len(net_shares) if net_shares else 0.0
            )

            daily_series = sorted(bucket["daily_net"].items())
            sharpe = _sharpe_from_daily_pnl(
                [pnl for _, pnl in daily_series]
            )

            try:
                meta = registry.get_meta(code) if code != UNATTRIBUTED_STRATEGY_CODE else None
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
                    "avg_profit": (
                        sum(profits) / len(profits) if profits else None
                    ),
                    "avg_loss": (
                        sum(losses) / len(losses) if losses else None
                    ),
                    "max_single_gain": max(net_shares) if net_shares else None,
                    "max_single_loss": min(net_shares) if net_shares else None,
                    "sharpe": sharpe,
                }
            )

        # 按累计净 PnL 倒序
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

    # ------------------------------------------------------------------
    # 内部 helper
    # ------------------------------------------------------------------

    def _compute_weights(self, trade: PaperTrade) -> dict[str, float]:
        """根据 trade.direction 选择权重计算路径。"""
        direction = (trade.direction or "").lower()
        if direction == "sell":
            inherited = self._inherit_sell_weights(trade)
            if inherited:
                return inherited
            # FIFO 没找到 → 退回到自身 hunt_signals
        return self._compute_buy_weights(trade)

    def _compute_buy_weights(self, trade: PaperTrade) -> dict[str, float]:
        """读 DecisionSnapshot.hunt_signals → score 占比加权。"""
        decision = self._find_decision_snapshot(trade)
        if decision is None:
            return {UNATTRIBUTED_STRATEGY_CODE: 1.0}
        signals = decision.hunt_signals or []
        if not isinstance(signals, list) or not signals:
            return {UNATTRIBUTED_STRATEGY_CODE: 1.0}
        ok_signals: list[tuple[str, float]] = []
        for s in signals:
            if not isinstance(s, dict):
                continue
            status = str(s.get("status") or "").lower()
            code = str(s.get("strategy_code") or "")
            score_raw = s.get("score")
            try:
                score = float(score_raw) if score_raw is not None else 0.0
            except (TypeError, ValueError):
                score = 0.0
            if status != "ok" or not code or score <= 0:
                continue
            ok_signals.append((code, score))
        if not ok_signals:
            return {UNATTRIBUTED_STRATEGY_CODE: 1.0}
        total = sum(score for _, score in ok_signals)
        if total <= 0:
            return {UNATTRIBUTED_STRATEGY_CODE: 1.0}
        out: dict[str, float] = defaultdict(float)
        for code, score in ok_signals:
            out[code] += score / total
        return dict(out)

    def _inherit_sell_weights(self, trade: PaperTrade) -> dict[str, float]:
        """FIFO 沿用同 session 同 symbol 上一笔 buy 的归因权重。"""
        prior_buy = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == trade.session_id,
                PaperTrade.symbol == trade.symbol,
                PaperTrade.direction == "buy",
                PaperTrade.id != trade.id,
                PaperTrade.created_at <= trade.created_at,
            )
            .order_by(PaperTrade.created_at.desc(), PaperTrade.id.desc())
            .first()
        )
        if prior_buy is None:
            return {}
        prior_attrs = (
            self.db.query(PaperTradeAttribution)
            .filter(PaperTradeAttribution.trade_id == prior_buy.id)
            .all()
        )
        if not prior_attrs:
            return {}
        out: dict[str, float] = {}
        for r in prior_attrs:
            out[r.strategy_code] = float(r.weight or 0.0)
        # normalize（若历史权重之和有微小漂移，强制归一化）
        total = sum(out.values())
        if total > 0 and abs(total - 1.0) > 1e-9:
            out = {k: v / total for k, v in out.items()}
        return out

    def _find_decision_snapshot(
        self, trade: PaperTrade
    ) -> DecisionSnapshot | None:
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
            new_net_share = (
                float(net) * float(weight) if net is not None else None
            )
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
