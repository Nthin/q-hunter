"""
新系统核心数据库模型。
对应 T2 阶段约定的表结构。
旧系统表（EventType/EventInstance/StrategySpec/OrchestrationRun 等）
已不再引用，后续 T10 阶段统一清理。
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.engine import Base
from app.domain.enums import (  # noqa: F401
    BacktestRunStatus,
    SessionStatus,
    TradeDirection,
    TradeOrderStatus,
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# 策略组
# ---------------------------------------------------------------------------


class StrategyGroup(Base):
    """用户定义的策略组，包含若干内置策略成员。"""

    __tablename__ = "strategy_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(
        String(128), nullable=False, unique=True, index=True
    )
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, index=True
    )
    universe_scope: Mapped[str] = mapped_column(
        String(64), nullable=False, default="main_board_a_share"
    )
    selection_filters: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    rebalance_schedule: Mapped[str] = mapped_column(
        String(32), nullable=False, default="daily_close"
    )
    signal_threshold: Mapped[float] = mapped_column(Float, nullable=False, default=0.5)
    weight_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default="triggered_relative"
    )
    risk_budget: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    max_positions: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    max_position_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.2)
    cooldown_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    avoid_policy: Mapped[str] = mapped_column(
        String(32), nullable=False, default="block_only"
    )
    execution_constraints: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )

    # 动作策略快照字段（T7/T8/T9 会使用）
    action_policy: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    member_signature: Mapped[str | None] = mapped_column(
        String(128), nullable=True, index=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class StrategyGroupMember(Base):
    """策略组成员，关联到注册表中的内置策略 code。"""

    __tablename__ = "strategy_group_members"
    __table_args__ = (
        UniqueConstraint("group_id", "strategy_code"),
        Index("ix_sgm_group_enabled", "group_id", "enabled"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("strategy_groups.id"), nullable=False, index=True
    )
    strategy_code: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    weight: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    params_override: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    notes: Mapped[str | None] = mapped_column(String(512), nullable=True)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 同一 mutex_group 内的策略取最高置信度信号
    mutex_group: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class StrategyGroupAuditLog(Base):
    __tablename__ = "strategy_group_audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("strategy_groups.id", ondelete="CASCADE"), nullable=False
    )
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    snapshot_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    changed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())


# ---------------------------------------------------------------------------
# 回测
# ---------------------------------------------------------------------------


class BacktestRun(Base):
    """一次完整的回测运行记录。"""

    __tablename__ = "backtest_runs"
    __table_args__ = (
        Index("ix_backtest_runs_group_status", "group_id", "status"),
        Index("ix_backtest_runs_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("strategy_groups.id"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", index=True
    )
    stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    progress_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 运行快照字段（冻结契约）
    group_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    strategy_fingerprints: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    provider_manifest: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    action_policy_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    input_manifest: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )

    # 时间范围
    start_date: Mapped[str | None] = mapped_column(String(16), nullable=True)
    end_date: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # 汇总指标（T8 填充）
    total_return: Mapped[float | None] = mapped_column(Float, nullable=True)
    unrealized_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    annualized_return: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_drawdown: Mapped[float | None] = mapped_column(Float, nullable=True)
    sharpe_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    win_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    trade_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    benchmark_code: Mapped[str | None] = mapped_column(
        String(20), nullable=True, default="000300"
    )
    benchmark_metrics: Mapped[dict[str, Any] | None] = mapped_column(
        JSON, nullable=True
    )

    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class BacktestTrade(Base):
    """回测中产生的单笔交易记录。"""

    __tablename__ = "backtest_trades"
    __table_args__ = (Index("ix_bt_trade_run_symbol", "run_id", "symbol"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("backtest_runs.id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    pair_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)  # buy | sell
    entry_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    exit_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    entry_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gross_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    commission: Mapped[float | None] = mapped_column(Float, nullable=True)
    slippage_bps: Mapped[float | None] = mapped_column(Float, nullable=True)
    trigger_strategy_code: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    extra: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class BacktestDailySnapshot(Base):
    """回测每日净值快照。"""

    __tablename__ = "backtest_daily_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint("id", "time"),  # TimescaleDB hypertable 要求主键包含分区列
        UniqueConstraint("run_id", "trade_date", "time"),
        Index("ix_bds_run_date", "run_id", "trade_date"),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("backtest_runs.id"), nullable=False, index=True
    )
    trade_date: Mapped[str] = mapped_column(String(16), nullable=False)
    # TimescaleDB hypertable 分区键（兼容原有 trade_date 字符串）
    time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    portfolio_value: Mapped[float] = mapped_column(Float, nullable=False)
    cash: Mapped[float] = mapped_column(Float, nullable=False)
    daily_return: Mapped[float | None] = mapped_column(Float, nullable=True)
    drawdown: Mapped[float | None] = mapped_column(Float, nullable=True)
    position_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


# ---------------------------------------------------------------------------
# 模拟交易
# ---------------------------------------------------------------------------


class PaperTradingSession(Base):
    """一个模拟交易会话（对应策略组的一次运行周期）。"""

    __tablename__ = "paper_trading_sessions"
    __table_args__ = (Index("ix_pts_group_status", "group_id", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("strategy_groups.id"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="active", index=True
    )  # active | paused | closed

    # 运行快照字段（冻结契约）
    group_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    strategy_fingerprints: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    provider_manifest: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    action_policy_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    input_manifest: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )

    initial_cash: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    max_loss_budget: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    baseline_equity: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    current_cash: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    total_return: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_drawdown: Mapped[float | None] = mapped_column(Float, nullable=True)
    metrics_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_daily_executed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_intraday_tick_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class StrategyGroupCandidateSnapshot(Base):
    """策略组日级候选池快照。"""

    __tablename__ = "strategy_group_candidate_snapshot"
    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "trade_date",
            name="uq_strategy_group_candidate_snapshot_group_date",
        ),
        Index("ix_sgcs_group_trade_date", "group_id", "trade_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("strategy_groups.id"), nullable=False, index=True
    )
    trade_date: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    selection_filter_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    base_coarse_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    execution_candidate_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    runtime_candidate_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    held_symbol_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    execution_prefilter_status: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    selection_filter_status: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    market_cap_coverage_summary: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    selection_filter_notes: Mapped[list[Any]] = mapped_column(
        JSON, nullable=False, default=list
    )
    field_contract_summary: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    contract_violation_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    contract_violation_audit_summary: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    contract_violation_audit_matrix: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    field_contracts: Mapped[list[Any]] = mapped_column(
        JSON, nullable=False, default=list
    )
    candidate_symbols: Mapped[list[Any]] = mapped_column(
        JSON, nullable=False, default=list
    )
    held_symbols: Mapped[list[Any]] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class PaperTrade(Base):
    """模拟交易会话中产生的单笔订单/成交。"""

    __tablename__ = "paper_trades_v2"
    __table_args__ = (Index("ix_ptv2_session_symbol", "session_id", "symbol"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("paper_trading_sessions.id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)  # buy | sell
    order_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", index=True
    )
    idempotency_key: Mapped[str | None] = mapped_column(
        String(128), nullable=True, unique=True, index=True
    )
    bridge_order_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True, index=True
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    submitted_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    filled_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    filled_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    commission: Mapped[float | None] = mapped_column(Float, nullable=True)
    gross_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    trigger_strategy_code: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    submitted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    filled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    extra: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class PaperPosition(Base):
    """模拟交易持仓（按 session + symbol 唯一）。"""

    __tablename__ = "paper_positions"
    __table_args__ = (UniqueConstraint("session_id", "symbol"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("paper_trading_sessions.id"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    avg_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    market_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    unrealized_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class PaperDailySnapshot(Base):
    """模拟交易每日净值快照。"""

    __tablename__ = "paper_daily_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint("id", "time"),  # TimescaleDB hypertable 要求主键包含分区列
        UniqueConstraint("session_id", "trade_date", "time"),
        Index("ix_pds_session_date", "session_id", "trade_date"),
    )

    id: Mapped[int] = mapped_column(Integer, autoincrement=True)
    session_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("paper_trading_sessions.id"), nullable=False, index=True
    )
    trade_date: Mapped[str] = mapped_column(String(16), nullable=False)
    # TimescaleDB hypertable 分区键（兼容原有 trade_date 字符串）
    time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    portfolio_value: Mapped[float] = mapped_column(Float, nullable=False)
    cash: Mapped[float] = mapped_column(Float, nullable=False)
    daily_return: Mapped[float | None] = mapped_column(Float, nullable=True)
    drawdown: Mapped[float | None] = mapped_column(Float, nullable=True)
    position_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


# ---------------------------------------------------------------------------
# 审计 / 决策追溯表
# ---------------------------------------------------------------------------


class DecisionSnapshot(Base):
    """
    单次策略组评估结果快照（hunt + avoid 综合后的最终决策）。
    context_type: backtest | paper_trading
    context_id: BacktestRun.id 或 PaperTradingSession.id
    """

    __tablename__ = "decision_snapshots"
    __table_args__ = (
        UniqueConstraint("context_type", "context_id", "symbol", "decision_time"),
        Index("ix_ds_context", "context_type", "context_id"),
        Index("ix_ds_symbol_time", "symbol", "decision_time"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    context_type: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True
    )  # backtest | paper_trading
    context_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    decision_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    hunt_signals: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    avoid_hits: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, nullable=False, default=list
    )
    final_action: Mapped[str] = mapped_column(String(64), nullable=False)
    final_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason_summary: Mapped[str | None] = mapped_column(String(512), nullable=True)
    linked_trade_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, index=True
    )
    extra: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class RunQueryRecord(Base):
    """记录一次运行中所有对 provider 的查询调用（数据追溯）。"""

    __tablename__ = "run_query_records"
    __table_args__ = (Index("ix_rqr_context", "context_type", "context_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    context_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    context_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    query_key: Mapped[str] = mapped_column(String(256), nullable=False)
    query_params: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="success"
    )  # success | failed | degraded
    row_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    queried_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class EventScoreSnapshot(Base):
    """事件 LLM 评分快照（provider 对某事件的评分缓存）。"""

    __tablename__ = "event_score_snapshots"
    __table_args__ = (
        Index("ix_ess_context", "context_type", "context_id"),
        Index("ix_ess_symbol_time", "symbol", "scored_at"),
        UniqueConstraint("event_fingerprint"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    context_type: Mapped[str | None] = mapped_column(
        String(32), nullable=True, index=True
    )
    context_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    event_fingerprint: Mapped[str] = mapped_column(
        String(256), nullable=False, unique=True, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    llm_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    llm_response: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    scored_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, index=True
    )
    frozen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class DailyBasicSnapshot(Base):
    """daily_basic 估值快照（PE/PB/PS/股本）缓存表。

    P1-1 补源：雪球 Screener。历史 eastmoney_ulist 缓存不再作为有效来源。
    所有字段 hard_filter_ready=False，仅作辅助信号。
    """

    __tablename__ = "daily_basic_snapshots"
    __table_args__ = (
        UniqueConstraint("symbol", "trade_date", name="uq_daily_basic_symbol_date"),
        Index("ix_daily_basic_symbol", "symbol"),
        Index("ix_daily_basic_trade_date", "trade_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    pe_ttm: Mapped[float | None] = mapped_column(Float, nullable=True)
    pb: Mapped[float | None] = mapped_column(Float, nullable=True)
    ps_ttm: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_shares: Mapped[float | None] = mapped_column(Float, nullable=True)
    float_shares: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class MinuteBar(Base):
    """分钟线按行存储表（TimescaleDB hypertable）。"""

    __tablename__ = "minute_bars"
    __table_args__ = (
        PrimaryKeyConstraint("symbol", "bar_time", "freq"),
        Index("ix_minute_bars_symbol_trade_date", "symbol", "trade_date", "freq"),
        Index("ix_minute_bars_symbol_bar_time", "symbol", "bar_time"),
    )

    symbol: Mapped[str] = mapped_column(String(16), nullable=False)
    trade_date: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    bar_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    freq: Mapped[str] = mapped_column(String(8), nullable=False, default="5")
    open: Mapped[float | None] = mapped_column(Float, nullable=True)
    high: Mapped[float | None] = mapped_column(Float, nullable=True)
    low: Mapped[float | None] = mapped_column(Float, nullable=True)
    close: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    cached_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
