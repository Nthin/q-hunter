"""模拟交易服务（T9）。

负责模拟交易会话的完整生命周期：
创建 → 每日执行 → 持仓同步 → 订单对账 → 暂停/恢复 → 关闭。

gmtrade_bridge 是执行与账户状态唯一事实源，本服务只做 tracking projection。
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import (
    DecisionSnapshot,
    PaperDailySnapshot,
    PaperPosition,
    PaperTrade,
    PaperTradingSession,
    StrategyGroup,
    StrategyGroupMember,
)
from app.domain.factors.base import FactorCache, FactorContext
from app.domain.strategies.base import StrategyCategory, StrategyContext, StrategyStatus
from app.domain.strategies.registry import get_registry
from app.domain.strategies.signal_aggregator import ActionVerdict, aggregate_signals
from app.services.bridge_adapter import BridgeAdapter
from app.services.data.akshare_provider import AkshareProvider

logger = logging.getLogger(__name__)

_LOT_SIZE = 100


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class PaperTradingService:
    """模拟交易服务。"""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.provider = AkshareProvider()
        self.registry = get_registry()
        self.bridge = BridgeAdapter(
            base_url=settings.gmtrade_bridge_base_url,
            bearer_token=settings.gmtrade_bridge_bearer_token,
            account_id=settings.gmtrade_bridge_account_id,
        )

    # ------------------------------------------------------------------
    # 会话生命周期
    # ------------------------------------------------------------------

    def create_session(
        self, group_id: int, initial_cash: float = 1_000_000.0
    ) -> PaperTradingSession:
        """创建模拟交易会话。"""
        group = self.db.get(StrategyGroup, group_id)
        if group is None:
            raise ValueError(f"策略组 {group_id} 不存在")

        members = (
            self.db.query(StrategyGroupMember)
            .filter(
                StrategyGroupMember.group_id == group_id,
                StrategyGroupMember.enabled.is_(True),
            )
            .all()
        )
        if not members:
            raise ValueError(f"策略组 {group_id} 没有已启用的成员")
        executable_members = [
            member
            for member in members
            if (
                (meta := self.registry.get_meta(member.strategy_code)) is not None
                and meta.status == StrategyStatus.ENABLED
                and self.registry.get_instance(member.strategy_code) is not None
            )
        ]
        if not executable_members:
            raise ValueError(f"策略组 {group_id} 当前没有可执行的正式模拟盘策略")

        snapshots = self._build_run_snapshots(group, members, initial_cash)

        session = PaperTradingSession(
            group_id=group_id,
            status="active",
            group_snapshot=snapshots["group_snapshot"],
            strategy_fingerprints=snapshots["strategy_fingerprints"],
            provider_manifest=snapshots["provider_manifest"],
            action_policy_snapshot=snapshots["action_policy_snapshot"],
            input_manifest=snapshots["input_manifest"],
            initial_cash=initial_cash,
            current_cash=initial_cash,
            started_at=_utc_now(),
        )
        self.db.add(session)
        self.db.commit()
        self.db.refresh(session)
        return session

    def pause_session(self, session_id: int) -> PaperTradingSession:
        """暂停会话。只有 active 可暂停。"""
        session = self._get_session(session_id)
        if session.status != "active":
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法暂停")
        session.status = "paused"
        self.db.commit()
        self.db.refresh(session)
        return session

    def resume_session(self, session_id: int) -> PaperTradingSession:
        """恢复会话。只有 paused 可恢复。"""
        session = self._get_session(session_id)
        if session.status != "paused":
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法恢复")
        session.status = "active"
        self.db.commit()
        self.db.refresh(session)
        return session

    def close_session(self, session_id: int) -> PaperTradingSession:
        """关闭会话。active/paused 可关闭。计算 total_return 和 max_drawdown。"""
        session = self._get_session(session_id)
        if session.status not in ("active", "paused"):
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法关闭")

        session.status = "closed"
        session.closed_at = _utc_now()

        # 计算 total_return
        if session.initial_cash > 0:
            # 尝试从最新快照获取总资产
            latest_snap = (
                self.db.query(PaperDailySnapshot)
                .filter(PaperDailySnapshot.session_id == session_id)
                .order_by(PaperDailySnapshot.trade_date.desc())
                .first()
            )
            if latest_snap is not None:
                session.total_return = (
                    (latest_snap.portfolio_value - session.initial_cash)
                    / session.initial_cash
                )

        # 计算 max_drawdown
        snapshots = (
            self.db.query(PaperDailySnapshot)
            .filter(PaperDailySnapshot.session_id == session_id)
            .order_by(PaperDailySnapshot.trade_date)
            .all()
        )
        if snapshots:
            peak = session.initial_cash
            max_dd = 0.0
            for s in snapshots:
                if s.portfolio_value > peak:
                    peak = s.portfolio_value
                dd = (peak - s.portfolio_value) / peak if peak > 0 else 0.0
                if dd > max_dd:
                    max_dd = dd
            session.max_drawdown = max_dd

        self.db.commit()
        self.db.refresh(session)
        return session

    # ------------------------------------------------------------------
    # 每日执行
    # ------------------------------------------------------------------

    def execute_daily(self, session_id: int, trade_date: str) -> dict[str, Any]:
        """执行单日模拟交易。

        流程：
        1. 粗筛候选池
        2. 构建 FactorContext → 策略 evaluate → 聚合信号
        3. 保存 DecisionSnapshot
        4. EXIT 信号 → bridge 卖出
        5. OPEN 信号 → bridge 买入
        6. 同步 bridge 账户状态
        7. 保存 PaperDailySnapshot
        """
        session = self._get_session(session_id)
        if session.status != "active":
            raise ValueError(f"会话 {session_id} 当前状态为 {session.status}，无法执行")

        group = self.db.get(StrategyGroup, session.group_id)
        if group is None:
            raise ValueError(f"策略组 {session.group_id} 不存在")

        members = (
            self.db.query(StrategyGroupMember)
            .filter(
                StrategyGroupMember.group_id == session.group_id,
                StrategyGroupMember.enabled.is_(True),
            )
            .all()
        )

        # 加载策略实例
        strategies: dict[str, Any] = {}
        for member in members:
            instance = self.registry.get_instance(member.strategy_code)
            meta = self.registry.get_meta(member.strategy_code)
            if (
                instance is not None
                and meta is not None
                and meta.status == StrategyStatus.ENABLED
            ):
                strategies[member.strategy_code] = instance
        if not strategies:
            raise RuntimeError(f"策略组 {session.group_id} 当前没有可执行的正式模拟盘策略")

        weights = {m.strategy_code: m.weight for m in members}

        # 1. 粗筛候选池
        candidates = self._get_coarse_candidates()

        # 2. 加载本地持仓（用于判断 T+1 和 EXIT）
        local_positions = self._load_local_positions(session_id)

        # 准备数据
        from datetime import date as date_type

        td = date_type.fromisoformat(trade_date)
        lookback_start = (td - timedelta(days=60)).isoformat()

        open_signals: list[tuple[str, float, str]] = []
        exit_signals: set[str] = set()

        # 3. 逐候选股评估
        for symbol in candidates:
            daily_result = self.provider.get_daily_bars(
                symbol, lookback_start, trade_date
            )
            if not daily_result.available or daily_result.data is None:
                continue
            daily_bars = daily_result.data
            if daily_bars.empty:
                continue

            factor_ctx = FactorContext(
                symbol=symbol,
                trade_date=trade_date,
                daily_bars=daily_bars,
                minute_bars=None,
                northbound=None,
                dragon_tiger=None,
                events=[],
                event_scores={},
                extra={},
            )

            factor_cache = FactorCache()
            hunt_results = []
            avoid_results = []

            for code, strategy_instance in strategies.items():
                meta = self.registry.get_meta(code)
                if meta is None:
                    continue
                ctx = StrategyContext(
                    factor_ctx=factor_ctx,
                    factor_cache=factor_cache,
                    params=meta.default_params,
                )
                try:
                    result = strategy_instance.evaluate(ctx, symbol)
                except Exception:
                    continue

                if meta.category == StrategyCategory.HUNT:
                    hunt_results.append(result)
                else:
                    avoid_results.append(result)

            aggregated = aggregate_signals(
                symbol=symbol,
                trade_date=trade_date,
                hunt_results=hunt_results,
                avoid_results=avoid_results,
                weights={code: weights.get(code, 1.0) for code in weights},
                threshold=group.signal_threshold,
                avoid_policy=group.avoid_policy,
            )

            # DecisionSnapshot
            decision_time = datetime.fromisoformat(f"{trade_date}T15:00:00+00:00")
            snap = DecisionSnapshot(
                context_type="paper_trading",
                context_id=session.id,
                symbol=symbol,
                decision_time=decision_time,
                hunt_signals=[
                    {
                        "strategy_code": r.strategy_code,
                        "status": r.status.value,
                        "score": r.score,
                        "reason": r.reason,
                    }
                    for r in hunt_results
                ],
                avoid_hits=[
                    {
                        "strategy_code": r.strategy_code,
                        "status": r.status.value,
                        "score": r.score,
                        "reason": r.reason,
                    }
                    for r in aggregated.avoid_hits
                ],
                final_action=aggregated.verdict.value,
                final_score=aggregated.hunt_score,
                reason_summary=aggregated.reason_summary,
                extra=aggregated.detail,
            )
            self.db.add(snap)

            if aggregated.verdict == ActionVerdict.OPEN:
                trigger_code = (
                    aggregated.hunt_signals[0].strategy_code
                    if aggregated.hunt_signals
                    else ""
                )
                open_signals.append(
                    (symbol, aggregated.hunt_score or 0.0, trigger_code)
                )

            if symbol in local_positions and aggregated.verdict in (
                ActionVerdict.EXIT,
                ActionVerdict.REDUCE,
            ):
                exit_signals.add(symbol)

        self.db.commit()

        # 4. 执行卖出
        exit_count = 0
        for symbol in list(exit_signals):
            pos = local_positions.get(symbol)
            if pos is None or pos.quantity <= 0:
                continue
            # T+1 简化：如果有 buy_date 信息则检查
            trade = self._place_sell_order(
                session=session,
                symbol=symbol,
                quantity=pos.quantity,
                trade_date=trade_date,
                trigger_code="exit_signal",
            )
            if trade is not None:
                exit_count += 1

        # 5. 执行买入（按分数排序）
        open_signals.sort(key=lambda x: x[1], reverse=True)
        open_count = 0

        # 获取可用资金（从 bridge 或本地）
        bridge_snap = self.bridge.get_account_snapshot()
        available_cash = session.current_cash
        if bridge_snap is not None:
            available_cash = float(bridge_snap.get("available_cash", available_cash))

        for symbol, hunt_score, trigger_code in open_signals:
            if symbol in local_positions and local_positions[symbol].quantity > 0:
                continue

            # 持仓数上限
            active_positions = sum(
                1 for p in local_positions.values() if p.quantity > 0
            )
            if active_positions >= group.max_positions:
                break

            # 获取当日收盘价
            price = self._get_close_price(symbol, trade_date)
            if price is None or price <= 0:
                continue

            # 计算买入股数
            max_invest = group.max_position_pct * (
                available_cash
                + sum(
                    (p.market_value or p.quantity * (p.avg_cost or 0))
                    for p in local_positions.values()
                    if p.quantity > 0
                )
            )
            max_by_pct = int(max_invest / price / _LOT_SIZE) * _LOT_SIZE
            max_by_cash = int(available_cash / price / _LOT_SIZE) * _LOT_SIZE
            qty = min(max_by_pct, max_by_cash)
            if qty <= 0:
                continue

            trade = self._place_buy_order(
                session=session,
                symbol=symbol,
                quantity=qty,
                price=price,
                trade_date=trade_date,
                trigger_code=trigger_code,
            )
            if trade is not None:
                open_count += 1
                available_cash -= qty * price  # 粗估扣减

        # 6. 同步 bridge 账户状态
        self.sync_positions(session_id)

        # 7. 保存 PaperDailySnapshot
        snapshot_data = self._create_daily_snapshot(session, trade_date)

        session.last_executed_at = _utc_now()
        self.db.commit()

        return {
            "trades_count": exit_count + open_count,
            "open_count": open_count,
            "exit_count": exit_count,
            "snapshot": snapshot_data,
        }

    # ------------------------------------------------------------------
    # 持仓同步
    # ------------------------------------------------------------------

    def sync_positions(self, session_id: int) -> list[dict[str, Any]]:
        """从 bridge 同步持仓状态到本地 PaperPosition。"""
        session = self._get_session(session_id)
        bridge_snap = self.bridge.get_account_snapshot()

        result = []

        if bridge_snap is not None:
            # 更新现金
            session.current_cash = float(
                bridge_snap.get("available_cash", session.current_cash)
            )

            bridge_positions = bridge_snap.get("positions", [])
            seen_symbols: set[str] = set()

            for bp in bridge_positions:
                raw_symbol = str(bp.get("symbol", ""))
                # 从 GM 格式转回 6 位
                symbol = self._from_gm_symbol(raw_symbol)
                if not symbol:
                    continue
                seen_symbols.add(symbol)

                qty = int(float(bp.get("volume", bp.get("quantity", 0))))
                avg_cost = float(bp.get("vwap", bp.get("cost", 0.0)))
                market_value = float(
                    bp.get("market_value", bp.get("amount", qty * avg_cost))
                )
                unrealized_pnl = float(
                    bp.get(
                        "fpnl",
                        bp.get("unrealized_pnl", market_value - qty * avg_cost),
                    )
                )

                pos = (
                    self.db.query(PaperPosition)
                    .filter(
                        PaperPosition.session_id == session_id,
                        PaperPosition.symbol == symbol,
                    )
                    .first()
                )
                if pos is None:
                    pos = PaperPosition(
                        session_id=session_id,
                        symbol=symbol,
                        quantity=qty,
                        avg_cost=avg_cost,
                        market_value=market_value,
                        unrealized_pnl=unrealized_pnl,
                    )
                    self.db.add(pos)
                else:
                    pos.quantity = qty
                    pos.avg_cost = avg_cost
                    pos.market_value = market_value
                    pos.unrealized_pnl = unrealized_pnl

                result.append(
                    {
                        "symbol": symbol,
                        "quantity": qty,
                        "avg_cost": avg_cost,
                        "market_value": market_value,
                    }
                )

            # 清零 bridge 不再持有的本地持仓
            local_all = (
                self.db.query(PaperPosition)
                .filter(PaperPosition.session_id == session_id)
                .all()
            )
            for lp in local_all:
                if lp.symbol not in seen_symbols and lp.quantity > 0:
                    lp.quantity = 0
                    lp.market_value = 0.0
                    lp.unrealized_pnl = 0.0

        self.db.commit()
        self.db.refresh(session)
        return result

    # ------------------------------------------------------------------
    # 订单对账
    # ------------------------------------------------------------------

    def reconcile_orders(self, session_id: int) -> list[dict[str, Any]]:
        """检查未终态订单，从 bridge 查询最新状态并更新。"""
        self._get_session(session_id)  # 校验存在

        pending_trades = (
            self.db.query(PaperTrade)
            .filter(
                PaperTrade.session_id == session_id,
                PaperTrade.order_status.in_(["pending", "partially_filled"]),
            )
            .all()
        )

        updated = []
        for trade in pending_trades:
            if not trade.bridge_order_id:
                continue

            order_info = self.bridge.get_order(trade.bridge_order_id)
            if order_info is None:
                continue

            new_status = str(order_info.get("order_status", trade.order_status))
            filled_qty = int(order_info.get("filled_quantity", trade.filled_quantity))
            avg_price = order_info.get("avg_fill_price")

            changed = False
            if new_status != trade.order_status:
                trade.order_status = new_status
                changed = True
            if filled_qty != trade.filled_quantity:
                trade.filled_quantity = filled_qty
                changed = True
            if avg_price is not None and avg_price != trade.filled_price:
                trade.filled_price = float(avg_price)
                changed = True
            if new_status in ("filled", "cancelled", "rejected", "expired"):
                if trade.filled_at is None:
                    trade.filled_at = _utc_now()
                    changed = True

            if changed:
                updated.append(
                    {
                        "trade_id": trade.id,
                        "bridge_order_id": trade.bridge_order_id,
                        "old_status": trade.order_status,
                        "new_status": new_status,
                        "filled_quantity": filled_qty,
                    }
                )

        self.db.commit()
        return updated

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    def _get_session(self, session_id: int) -> PaperTradingSession:
        session = self.db.get(PaperTradingSession, session_id)
        if session is None:
            raise ValueError(f"模拟交易会话 {session_id} 不存在")
        return session

    def _build_run_snapshots(
        self,
        group: StrategyGroup,
        members: list[StrategyGroupMember],
        initial_cash: float,
    ) -> dict[str, Any]:
        """构建五类运行快照。"""
        group_snapshot = {
            "id": group.id,
            "name": group.name,
            "universe_scope": group.universe_scope,
            "signal_threshold": group.signal_threshold,
            "max_positions": group.max_positions,
            "max_position_pct": group.max_position_pct,
            "avoid_policy": group.avoid_policy,
            "rebalance_schedule": group.rebalance_schedule,
            "members": [
                {
                    "strategy_code": m.strategy_code,
                    "weight": m.weight,
                    "role": m.role,
                }
                for m in members
            ],
        }

        strategy_fingerprints: dict[str, str] = {}
        for member in members:
            meta = self.registry.get_meta(member.strategy_code)
            if meta is not None:
                raw = json.dumps(
                    {
                        "code": meta.code,
                        "name": meta.name,
                        "status": meta.status,
                        "default_params": meta.default_params,
                        "factor_dependencies": meta.factor_dependencies,
                    },
                    sort_keys=True,
                )
                strategy_fingerprints[member.strategy_code] = hashlib.md5(
                    raw.encode()
                ).hexdigest()

        provider_manifest = {"akshare": "active", "itick": "unavailable"}
        action_policy_snapshot = group.action_policy or {}
        input_manifest = {
            "initial_cash": initial_cash,
            "group_id": group.id,
            "mode": "paper_trading",
        }

        return {
            "group_snapshot": group_snapshot,
            "strategy_fingerprints": strategy_fingerprints,
            "provider_manifest": provider_manifest,
            "action_policy_snapshot": action_policy_snapshot,
            "input_manifest": input_manifest,
        }

    def _get_coarse_candidates(self) -> list[str]:
        """粗筛候选池（与 BacktestEngine 相同逻辑）。"""
        result = self.provider.get_stock_list()
        if not result.available or result.data is None:
            detail = result.error_message or result.degrade_reason or "A 股列表 provider 不可用"
            raise RuntimeError(f"模拟盘候选池加载失败 | provider_status={result.status.value} | detail={detail}")

        df = result.data
        code_col = None
        name_col = None
        for col in df.columns:
            col_lower = str(col).lower()
            if col_lower in ("code", "股票代码", "代码"):
                code_col = col
            if col_lower in ("name", "股票名称", "名称"):
                name_col = col
        if code_col is None and len(df.columns) >= 1:
            code_col = df.columns[0]
        if name_col is None and len(df.columns) >= 2:
            name_col = df.columns[1]

        candidates = []
        for _, row in df.iterrows():
            code = str(row[code_col]).strip().zfill(6) if code_col else ""
            name = str(row[name_col]).strip() if name_col else ""
            if not code or len(code) < 6:
                continue
            if (
                code.startswith("3")
                or code.startswith("688")
                or code.startswith("8")
                or code.startswith("4")
                or code.startswith("92")
            ):
                continue
            if "ST" in name.upper():
                continue
            candidates.append(code)

        return sorted(set(candidates))[:300]

    def _load_local_positions(
        self, session_id: int
    ) -> dict[str, PaperPosition]:
        """加载本地持仓。"""
        rows = (
            self.db.query(PaperPosition)
            .filter(
                PaperPosition.session_id == session_id,
                PaperPosition.quantity > 0,
            )
            .all()
        )
        return {r.symbol: r for r in rows}

    def _get_close_price(self, symbol: str, trade_date: str) -> float | None:
        result = self.provider.get_daily_bars(symbol, trade_date, trade_date)
        if not result.available or result.data is None:
            return None
        df = result.data
        if df.empty or "close" not in df.columns:
            return None
        try:
            return float(df["close"].iloc[-1])
        except (IndexError, ValueError):
            return None

    def _place_buy_order(
        self,
        session: PaperTradingSession,
        symbol: str,
        quantity: int,
        price: float,
        trade_date: str,
        trigger_code: str,
    ) -> PaperTrade | None:
        """通过 bridge 下买单并记录本地 PaperTrade。"""
        idempotency_key = f"pt_{session.id}_{trade_date}_{symbol}_buy"

        resp = self.bridge.place_order(
            idempotency_key=idempotency_key,
            symbol=symbol,
            side="BUY",
            quantity=quantity,
            price_mode="LIMIT",
            limit_price=price,
        )

        trade = PaperTrade(
            session_id=session.id,
            symbol=symbol,
            direction="buy",
            idempotency_key=idempotency_key,
            quantity=quantity,
            submitted_price=price,
            trigger_strategy_code=trigger_code,
            submitted_at=_utc_now(),
        )

        if resp.get("submission_status") == "accepted":
            trade.order_status = str(resp.get("order_status", "pending"))
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.filled_quantity = int(resp.get("filled_quantity", 0))
            if resp.get("avg_fill_price"):
                trade.filled_price = float(resp["avg_fill_price"])
        else:
            trade.order_status = str(resp.get("order_status", "bridge_error"))
            trade.extra = {
                "submission_error": resp.get("error", "unknown"),
                "submission_status": resp.get("submission_status", "rejected"),
            }

        self.db.add(trade)
        self.db.commit()
        return trade

    def _place_sell_order(
        self,
        session: PaperTradingSession,
        symbol: str,
        quantity: int,
        trade_date: str,
        trigger_code: str,
    ) -> PaperTrade | None:
        """通过 bridge 下卖单并记录本地 PaperTrade。"""
        price = self._get_close_price(symbol, trade_date)
        if price is None or price <= 0:
            return None

        idempotency_key = f"pt_{session.id}_{trade_date}_{symbol}_sell"

        resp = self.bridge.place_order(
            idempotency_key=idempotency_key,
            symbol=symbol,
            side="SELL",
            quantity=quantity,
            price_mode="LIMIT",
            limit_price=price,
        )

        trade = PaperTrade(
            session_id=session.id,
            symbol=symbol,
            direction="sell",
            idempotency_key=idempotency_key,
            quantity=quantity,
            submitted_price=price,
            trigger_strategy_code=trigger_code,
            submitted_at=_utc_now(),
        )

        if resp.get("submission_status") == "accepted":
            trade.order_status = str(resp.get("order_status", "pending"))
            trade.bridge_order_id = str(resp.get("provider_order_id", ""))
            trade.filled_quantity = int(resp.get("filled_quantity", 0))
            if resp.get("avg_fill_price"):
                trade.filled_price = float(resp["avg_fill_price"])
        else:
            trade.order_status = str(resp.get("order_status", "bridge_error"))
            trade.extra = {
                "submission_error": resp.get("error", "unknown"),
                "submission_status": resp.get("submission_status", "rejected"),
            }

        self.db.add(trade)
        self.db.commit()
        return trade

    def _create_daily_snapshot(
        self,
        session: PaperTradingSession,
        trade_date: str,
    ) -> dict[str, Any]:
        """创建日快照。"""
        # 从 bridge 获取最新状态
        bridge_snap = self.bridge.get_account_snapshot()

        cash = session.current_cash
        positions_value = 0.0
        pos_snapshot: dict[str, Any] = {}

        if bridge_snap is not None:
            cash = float(bridge_snap.get("available_cash", cash))
            positions_value = float(bridge_snap.get("market_value", 0.0))
            for bp in bridge_snap.get("positions", []):
                raw_sym = str(bp.get("symbol", ""))
                sym = self._from_gm_symbol(raw_sym)
                if sym:
                    pos_snapshot[sym] = {
                        "qty": int(float(bp.get("volume", bp.get("quantity", 0)))),
                        "avg_cost": float(bp.get("vwap", bp.get("cost", 0.0))),
                    }
        else:
            # bridge 不可用，从本地持仓估算
            local_pos = self._load_local_positions(session.id)
            for sym, p in local_pos.items():
                close_px = self._get_close_price(sym, trade_date)
                mv = p.quantity * (close_px or p.avg_cost or 0)
                positions_value += mv
                pos_snapshot[sym] = {
                    "qty": p.quantity,
                    "avg_cost": p.avg_cost,
                }

        portfolio_value = cash + positions_value

        # 计算日收益率
        prev_snap = (
            self.db.query(PaperDailySnapshot)
            .filter(PaperDailySnapshot.session_id == session.id)
            .order_by(PaperDailySnapshot.trade_date.desc())
            .first()
        )
        prev_value = prev_snap.portfolio_value if prev_snap else session.initial_cash
        daily_return = (
            (portfolio_value - prev_value) / prev_value if prev_value > 0 else 0.0
        )

        snap = PaperDailySnapshot(
            session_id=session.id,
            trade_date=trade_date,
            portfolio_value=portfolio_value,
            cash=cash,
            daily_return=daily_return,
            drawdown=None,
            position_snapshot=pos_snapshot,
        )
        self.db.add(snap)
        self.db.commit()

        return {
            "trade_date": trade_date,
            "portfolio_value": portfolio_value,
            "cash": cash,
            "daily_return": daily_return,
        }

    @staticmethod
    def _from_gm_symbol(gm_symbol: str) -> str:
        """GM 格式 (SHSE.600000) → 6 位数字。"""
        if gm_symbol.startswith("SHSE."):
            return gm_symbol[5:]
        if gm_symbol.startswith("SZSE."):
            return gm_symbol[5:]
        # 尝试提取数字部分
        digits = "".join(c for c in gm_symbol if c.isdigit())
        return digits.zfill(6) if len(digits) >= 6 else ""
