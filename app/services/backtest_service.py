"""回测引擎核心服务。

T8-B 阶段实现：完整的回测闭环执行逻辑。
遵循架构文档 §9.0 和 §9.1 的流程约定。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import (
    BacktestDailySnapshot,
    BacktestRun,
    BacktestTrade,
    DecisionSnapshot,
    StrategyGroup,
    StrategyGroupMember,
)
from app.domain.factors.base import FactorCache, FactorContext
from app.domain.strategies.base import StrategyCategory, StrategyContext, StrategyStatus
from app.domain.strategies.registry import get_registry
from app.domain.strategies.signal_aggregator import ActionVerdict, aggregate_signals
from app.services.data.akshare_provider import AkshareProvider


# ---------------------------------------------------------------------------
# 交易约束常量
# ---------------------------------------------------------------------------

_COMMISSION_RATE = 0.00025   # 万2.5，双向
_STAMP_TAX_RATE = 0.001      # 印花税 千1，仅卖出
_SLIPPAGE_BPS = 0.0005       # 滑点 5bps
_MIN_COMMISSION = 5.0        # 最低佣金 5 元
_LOT_SIZE = 100              # A股最小买入单位 100 股


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class BacktestEngine:
    """回测引擎核心。

    负责一次完整回测的全生命周期管理：
    粗筛候选池 → 策略评估 → 信号聚合 → 模拟交易 → 汇总指标。
    """

    def __init__(self, db: Session) -> None:
        self.db = db
        self.provider = AkshareProvider()
        self.registry = get_registry()

    # ------------------------------------------------------------------
    # 主入口
    # ------------------------------------------------------------------

    def run_backtest(
        self,
        group_id: int,
        start_date: str,
        end_date: str,
        initial_cash: float = 1_000_000.0,
    ) -> BacktestRun:
        """执行一次完整回测。

        同步执行，返回更新后的 BacktestRun 记录。
        """
        # 1. 加载策略组 + 成员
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

        # 2. 创建 BacktestRun（状态 running，保存运行快照）
        snapshots = self._build_run_snapshots(group, members, start_date, end_date, initial_cash)
        run = BacktestRun(
            group_id=group_id,
            status="running",
            start_date=start_date,
            end_date=end_date,
            group_snapshot=snapshots["group_snapshot"],
            strategy_fingerprints=snapshots["strategy_fingerprints"],
            provider_manifest=snapshots["provider_manifest"],
            action_policy_snapshot=snapshots["action_policy_snapshot"],
            input_manifest=snapshots["input_manifest"],
            started_at=_utc_now(),
        )
        self.db.add(run)
        self.db.commit()
        self.db.refresh(run)

        try:
            # 3. 获取交易日历
            cal_result = self.provider.get_trade_calendar(start_date, end_date)
            if not cal_result.ok:
                raise RuntimeError(
                    f"获取交易日历失败: {cal_result.error_message or cal_result.degrade_reason}"
                )
            trade_dates: list[str] = cal_result.data

            # 4. 初始化虚拟账户
            cash = initial_cash
            positions: dict[str, dict[str, Any]] = {}
            # {symbol: {"qty": int, "avg_cost": float, "buy_date": str}}

            # 加载策略实例（仅使用 enabled 成员对应的已启用策略）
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

            # 5. 遍历每个交易日
            prev_portfolio_value = initial_cash
            # 粗筛候选池仅在本次回测开始时获取一次，避免逐日重复拉取全量股票列表
            coarse_candidates = self._get_coarse_candidates(group, members)
            for trade_date in trade_dates:
                cash, positions, day_trades, close_price_map = self._process_trading_day(
                    trade_date=trade_date,
                    run=run,
                    group=group,
                    members=members,
                    coarse_candidates=coarse_candidates,
                    cash=cash,
                    positions=positions,
                    strategies=strategies,
                    prev_portfolio_value=prev_portfolio_value,
                )
                # 计算当日持仓市值
                positions_value = self._calc_positions_value(
                    trade_date, positions, close_price_map
                )
                portfolio_value = cash + positions_value

                # 计算日收益率
                daily_return = (
                    (portfolio_value - prev_portfolio_value) / prev_portfolio_value
                    if prev_portfolio_value > 0
                    else 0.0
                )

                # 保存日快照
                snap = BacktestDailySnapshot(
                    run_id=run.id,
                    trade_date=trade_date,
                    portfolio_value=portfolio_value,
                    cash=cash,
                    daily_return=daily_return,
                    drawdown=None,  # 后续在汇总阶段统一计算
                    position_snapshot={
                        sym: {
                            "qty": pos["qty"],
                            "avg_cost": pos["avg_cost"],
                            "buy_date": pos["buy_date"],
                        }
                        for sym, pos in positions.items()
                    },
                )
                self.db.add(snap)
                self.db.commit()

                prev_portfolio_value = portfolio_value

            # 6. 计算汇总指标
            summary = self._calculate_summary(run.id, initial_cash)

            # 7. 更新 BacktestRun
            run.status = "completed"
            run.finished_at = _utc_now()
            run.total_return = summary.get("total_return")
            run.annualized_return = summary.get("annualized_return")
            run.max_drawdown = summary.get("max_drawdown")
            run.sharpe_ratio = summary.get("sharpe_ratio")
            run.win_rate = summary.get("win_rate")
            run.trade_count = summary.get("trade_count")
            self.db.commit()
            self.db.refresh(run)

        except Exception as exc:
            # 回测失败：更新状态
            run.status = "failed"
            run.error_message = str(exc)
            run.finished_at = _utc_now()
            self.db.commit()
            self.db.refresh(run)
            raise

        return run

    # ------------------------------------------------------------------
    # 快照构建
    # ------------------------------------------------------------------

    def _build_run_snapshots(
        self,
        group: StrategyGroup,
        members: list[StrategyGroupMember],
        start_date: str,
        end_date: str,
        initial_cash: float,
    ) -> dict[str, Any]:
        """构建运行快照字段，用于回测可重现性追溯。"""
        # 策略组基本配置快照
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

        # 策略指纹：基于元数据 + 默认参数的 hash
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

        # provider 状态清单
        provider_manifest = {
            "akshare": "active",
            "itick": "unavailable",
        }

        # 动作策略快照
        action_policy_snapshot = group.action_policy or {}

        # 输入参数清单
        input_manifest = {
            "start_date": start_date,
            "end_date": end_date,
            "initial_cash": initial_cash,
            "group_id": group.id,
        }

        return {
            "group_snapshot": group_snapshot,
            "strategy_fingerprints": strategy_fingerprints,
            "provider_manifest": provider_manifest,
            "action_policy_snapshot": action_policy_snapshot,
            "input_manifest": input_manifest,
        }

    # ------------------------------------------------------------------
    # 粗筛候选池
    # ------------------------------------------------------------------

    def _get_coarse_candidates(
        self,
        group: StrategyGroup,
        members: list[StrategyGroupMember],
    ) -> list[str]:
        """粗筛候选池（Phase 1 冻结规则）。

        1. 获取 A 股列表 → 基础过滤（排除 ST/创业板/科创板/北交所）
        2. 截断到 300 只
        返回代码列表（6 位数字格式）。
        """
        result = self.provider.get_stock_list()
        if not result.available or result.data is None:
            return []

        df = result.data
        # 提取代码列（列名可能是 "code"/"股票代码"/"代码" 等）
        code_col = None
        name_col = None
        for col in df.columns:
            col_lower = str(col).lower()
            if col_lower in ("code", "股票代码", "代码"):
                code_col = col
            if col_lower in ("name", "股票名称", "名称"):
                name_col = col

        # 若未找到标准列，尝试第一列为 code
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

            # 排除创业板（3xxxxx）、科创板（688xxx）、北交所（8xxxxx/4xxxxx）
            if code.startswith("3") or code.startswith("688") or code.startswith("8") or code.startswith("4"):
                continue

            # 排除 ST 及 *ST
            if "ST" in name.upper():
                continue

            candidates.append(code)

        # Phase 1 简化：按代码排序后截断到 300
        candidates = sorted(set(candidates))[:300]
        return candidates

    # ------------------------------------------------------------------
    # 单日处理
    # ------------------------------------------------------------------

    def _process_trading_day(
        self,
        trade_date: str,
        run: BacktestRun,
        group: StrategyGroup,
        members: list[StrategyGroupMember],
        coarse_candidates: list[str],
        cash: float,
        positions: dict[str, dict[str, Any]],
        strategies: dict[str, Any],
        prev_portfolio_value: float,
    ) -> tuple[float, dict[str, Any], list[BacktestTrade], dict[str, float]]:
        """处理单个交易日。返回 (new_cash, new_positions, trades, close_price_map)。"""
        all_trades: list[BacktestTrade] = []
        # 当日价格缓存：避免同一交易日重复查询同一股票收盘价
        close_price_map: dict[str, float] = {}

        # 构建权重字典（strategy_code → weight）
        weights = {m.strategy_code: m.weight for m in members}

        # 1. 使用预先获取的粗筛候选池
        candidates = coarse_candidates

        # 2. 对每只候选股票评估
        # 计算回溯开始日期（近 30 个交易日约 45 个自然日）
        from datetime import timedelta, date as date_type
        td = date_type.fromisoformat(trade_date)
        lookback_start = (td - timedelta(days=60)).isoformat()

        # 收集聚合信号
        open_signals: list[tuple[str, float, str]] = []
        # (symbol, hunt_score, trigger_code)

        exit_signals: set[str] = set()   # 需要卖出的持仓 symbol

        for symbol in candidates:
            # 获取日线数据
            daily_result = self.provider.get_daily_bars(
                symbol, lookback_start, trade_date
            )
            if not daily_result.available or daily_result.data is None:
                continue
            daily_bars = daily_result.data
            if daily_bars.empty:
                continue
            if "close" in daily_bars.columns:
                try:
                    close_price_map[symbol] = float(daily_bars["close"].iloc[-1])
                except (IndexError, ValueError, TypeError):
                    pass

            # 构建 FactorContext（Phase 1 不使用分钟线）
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

            # 按策略类别分组评估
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
                    # 单个策略评估失败不影响其他策略
                    continue

                if meta.category == StrategyCategory.HUNT:
                    hunt_results.append(result)
                else:
                    avoid_results.append(result)

            # 信号聚合
            aggregated = aggregate_signals(
                symbol=symbol,
                trade_date=trade_date,
                hunt_results=hunt_results,
                avoid_results=avoid_results,
                weights={code: weights.get(code, 1.0) for code in weights},
                threshold=group.signal_threshold,
                avoid_policy=group.avoid_policy,
            )

            # 保存 DecisionSnapshot
            decision_time = datetime.fromisoformat(f"{trade_date}T15:00:00+00:00")
            snap = DecisionSnapshot(
                context_type="backtest",
                context_id=run.id,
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

            # 收集开仓信号
            if aggregated.verdict == ActionVerdict.OPEN:
                trigger_code = (
                    aggregated.hunt_signals[0].strategy_code
                    if aggregated.hunt_signals
                    else ""
                )
                open_signals.append(
                    (symbol, aggregated.hunt_score or 0.0, trigger_code)
                )

            # 收集平仓信号（针对持仓中的股票）
            if symbol in positions and aggregated.verdict in (
                ActionVerdict.EXIT,
                ActionVerdict.REDUCE,
            ):
                exit_signals.add(symbol)

        self.db.commit()

        # 3. 执行卖出（先卖再买，T+1 约束）
        for symbol in list(exit_signals):
            if symbol not in positions:
                continue
            pos = positions[symbol]
            # T+1 约束：当日买入不可卖出
            if pos.get("buy_date") == trade_date:
                continue

            # 获取当日收盘价
            price = self._get_close_price(symbol, trade_date, close_price_map)
            if price is None:
                continue

            cash, positions, trade = self._execute_sell(
                symbol=symbol,
                price=price,
                cash=cash,
                positions=positions,
                run_id=run.id,
                trade_date=trade_date,
                trigger_code="exit_signal",
            )
            if trade is not None:
                self.db.add(trade)
                all_trades.append(trade)

        # 4. 执行买入（按 hunt_score 排序，资金和持仓数量限制）
        open_signals.sort(key=lambda x: x[1], reverse=True)

        current_positions_value = self._calc_positions_value(
            trade_date,
            positions,
            close_price_map,
        )
        portfolio_value = cash + current_positions_value

        for symbol, hunt_score, trigger_code in open_signals:
            # 已有持仓则跳过（避免重复买入）
            if symbol in positions:
                continue

            # 持仓数量上限
            if len(positions) >= group.max_positions:
                break

            # 获取当日收盘价
            price = self._get_close_price(symbol, trade_date, close_price_map)
            if price is None:
                continue

            cash, positions, trade = self._execute_buy(
                symbol=symbol,
                price=price,
                cash=cash,
                positions=positions,
                group=group,
                run_id=run.id,
                trade_date=trade_date,
                trigger_code=trigger_code,
                portfolio_value=portfolio_value,
            )
            if trade is not None:
                self.db.add(trade)
                all_trades.append(trade)

        self.db.commit()
        return cash, positions, all_trades, close_price_map

    # ------------------------------------------------------------------
    # 买入执行
    # ------------------------------------------------------------------

    def _execute_buy(
        self,
        symbol: str,
        price: float,
        cash: float,
        positions: dict[str, dict[str, Any]],
        group: StrategyGroup,
        run_id: int,
        trade_date: str,
        trigger_code: str,
        portfolio_value: float,
    ) -> tuple[float, dict[str, Any], BacktestTrade | None]:
        """模拟买入（含佣金、滑点，100 股整数倍）。"""
        if price <= 0:
            return cash, positions, None

        # 滑点：买入按略高价成交
        exec_price = price * (1 + _SLIPPAGE_BPS)

        # 单票最大可投金额 = max_position_pct * portfolio_value
        max_invest = group.max_position_pct * portfolio_value

        # 可买股数（不超过 max_invest 且不超过可用现金）
        max_by_pct = int(max_invest / exec_price / _LOT_SIZE) * _LOT_SIZE
        max_by_cash = int(cash / exec_price / _LOT_SIZE) * _LOT_SIZE
        qty = min(max_by_pct, max_by_cash)

        if qty <= 0:
            return cash, positions, None

        gross_amount = qty * exec_price
        commission = max(gross_amount * _COMMISSION_RATE, _MIN_COMMISSION)
        total_cost = gross_amount + commission

        if total_cost > cash:
            # 资金不足，尝试减少至可负担的最大数量
            qty = int((cash - _MIN_COMMISSION) / exec_price / _LOT_SIZE) * _LOT_SIZE
            if qty <= 0:
                return cash, positions, None
            gross_amount = qty * exec_price
            commission = max(gross_amount * _COMMISSION_RATE, _MIN_COMMISSION)
            total_cost = gross_amount + commission

        cash -= total_cost

        # 更新持仓
        positions[symbol] = {
            "qty": qty,
            "avg_cost": exec_price,
            "buy_date": trade_date,
        }

        trade = BacktestTrade(
            run_id=run_id,
            symbol=symbol,
            direction="buy",
            entry_time=datetime.fromisoformat(f"{trade_date}T09:30:00+00:00"),
            entry_price=exec_price,
            quantity=qty,
            commission=commission,
            slippage_bps=_SLIPPAGE_BPS * 10000,
            trigger_strategy_code=trigger_code,
            extra={"gross_amount": gross_amount},
        )
        return cash, positions, trade

    # ------------------------------------------------------------------
    # 卖出执行
    # ------------------------------------------------------------------

    def _execute_sell(
        self,
        symbol: str,
        price: float,
        cash: float,
        positions: dict[str, dict[str, Any]],
        run_id: int,
        trade_date: str,
        trigger_code: str,
    ) -> tuple[float, dict[str, Any], BacktestTrade | None]:
        """模拟卖出（全量卖出持仓，含佣金、印花税、滑点）。"""
        if symbol not in positions or price <= 0:
            return cash, positions, None

        pos = positions[symbol]
        qty = pos["qty"]
        avg_cost = pos["avg_cost"]

        # 滑点：卖出按略低价成交
        exec_price = price * (1 - _SLIPPAGE_BPS)

        gross_amount = qty * exec_price
        commission = max(gross_amount * _COMMISSION_RATE, _MIN_COMMISSION)
        stamp_tax = gross_amount * _STAMP_TAX_RATE
        total_fee = commission + stamp_tax

        net_proceed = gross_amount - total_fee
        cash += net_proceed

        # 计算盈亏
        cost_basis = qty * avg_cost
        gross_pnl = gross_amount - cost_basis
        net_pnl = net_proceed - cost_basis

        # 移除持仓
        del positions[symbol]

        trade = BacktestTrade(
            run_id=run_id,
            symbol=symbol,
            direction="sell",
            exit_time=datetime.fromisoformat(f"{trade_date}T15:00:00+00:00"),
            exit_price=exec_price,
            quantity=qty,
            gross_pnl=gross_pnl,
            net_pnl=net_pnl,
            commission=commission,
            slippage_bps=_SLIPPAGE_BPS * 10000,
            trigger_strategy_code=trigger_code,
            extra={
                "stamp_tax": stamp_tax,
                "gross_amount": gross_amount,
                "avg_cost": avg_cost,
            },
        )
        return cash, positions, trade

    # ------------------------------------------------------------------
    # 辅助方法
    # ------------------------------------------------------------------

    def _get_close_price(
        self,
        symbol: str,
        trade_date: str,
        close_price_map: dict[str, float] | None = None,
    ) -> float | None:
        """获取指定日期的收盘价。"""
        if close_price_map is not None:
            cached_price = close_price_map.get(symbol)
            if cached_price is not None and cached_price > 0:
                return cached_price

        result = self.provider.get_daily_bars(symbol, trade_date, trade_date)
        if not result.available or result.data is None:
            return None
        df = result.data
        if df.empty or "close" not in df.columns:
            return None
        try:
            close_price = float(df["close"].iloc[-1])
            if close_price_map is not None and close_price > 0:
                close_price_map[symbol] = close_price
            return close_price
        except (IndexError, ValueError):
            return None

    def _calc_positions_value(
        self,
        trade_date: str,
        positions: dict[str, dict[str, Any]],
        close_price_map: dict[str, float] | None = None,
    ) -> float:
        """按当日收盘价估算持仓总市值。

        若无法获取价格则按持仓成本计算（保守估计）。
        """
        total = 0.0
        for symbol, pos in positions.items():
            price = self._get_close_price(symbol, trade_date, close_price_map)
            if price is not None and price > 0:
                total += pos["qty"] * price
            else:
                # 降级：按成本价估算
                total += pos["qty"] * pos["avg_cost"]
        return total

    # ------------------------------------------------------------------
    # 汇总指标计算
    # ------------------------------------------------------------------

    def _calculate_summary(self, run_id: int, initial_cash: float) -> dict[str, Any]:
        """从 BacktestDailySnapshot 计算汇总指标。

        计算指标：total_return, annualized_return, max_drawdown,
        sharpe_ratio, win_rate, trade_count。
        """
        snapshots = (
            self.db.query(BacktestDailySnapshot)
            .filter(BacktestDailySnapshot.run_id == run_id)
            .order_by(BacktestDailySnapshot.trade_date)
            .all()
        )
        trades = (
            self.db.query(BacktestTrade)
            .filter(BacktestTrade.run_id == run_id)
            .all()
        )

        if not snapshots:
            return {}

        # 计算回撤并回写
        peak = initial_cash
        for snap in snapshots:
            if snap.portfolio_value > peak:
                peak = snap.portfolio_value
            drawdown = (peak - snap.portfolio_value) / peak if peak > 0 else 0.0
            snap.drawdown = drawdown
        self.db.commit()

        final_value = snapshots[-1].portfolio_value
        total_return = (final_value - initial_cash) / initial_cash if initial_cash > 0 else 0.0

        # 年化收益率（按 250 个交易日）
        n_days = len(snapshots)
        if n_days > 0 and total_return > -1:
            annualized_return = (1 + total_return) ** (250 / n_days) - 1
        else:
            annualized_return = 0.0

        # 最大回撤
        max_drawdown = max((s.drawdown or 0.0) for s in snapshots)

        # Sharpe 比率（简化：用日收益率计算）
        daily_returns = [
            s.daily_return for s in snapshots if s.daily_return is not None
        ]
        sharpe_ratio = None
        if len(daily_returns) > 1:
            import statistics
            mean_r = statistics.mean(daily_returns)
            std_r = statistics.stdev(daily_returns)
            if std_r > 0:
                # 年化 Sharpe（250 个交易日）
                sharpe_ratio = (mean_r / std_r) * (250 ** 0.5)

        # 胜率（已完成卖出交易中盈利的占比）
        sell_trades = [t for t in trades if t.direction == "sell"]
        win_rate = None
        if sell_trades:
            wins = sum(1 for t in sell_trades if (t.net_pnl or 0.0) > 0)
            win_rate = wins / len(sell_trades)

        trade_count = len(trades)

        return {
            "total_return": total_return,
            "annualized_return": annualized_return,
            "max_drawdown": max_drawdown,
            "sharpe_ratio": sharpe_ratio,
            "win_rate": win_rate,
            "trade_count": trade_count,
        }
