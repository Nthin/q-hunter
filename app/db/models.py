"""
新系统核心数据库模型。
对应 T2 阶段约定的表结构。
旧系统表（EventType/EventInstance/StrategySpec/OrchestrationRun 等）
已不再引用，后续 T10 阶段统一清理。
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from decimal import Decimal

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
    Numeric,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.engine import Base
from app.domain.enums import (  # noqa: F401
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
        Index("ix_pds_trade_date", "trade_date"),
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
    # 账户级冗余投影（非加总；结算后回填，见 profit-sweep-design）
    swept_profit: Mapped[float | None] = mapped_column(Float, nullable=True)
    sweep_increment: Mapped[float | None] = mapped_column(Float, nullable=True)
    trading_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    sweep_backing_gap: Mapped[float | None] = mapped_column(Float, nullable=True)
    sweep_realization_gap: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class PaperTradeAttribution(Base):
    """模拟交易 trade 级策略归因明细（任务 #6 - A：score-weighted）。

    每条 trade 在落库后由 AttributionService 写入若干条本表记录：
    - 当 trade 关联的 DecisionSnapshot.hunt_signals 中有 ≥1 个 status='ok' 且
      score>0 的策略：按 score 占比加权，每个策略一行；权重之和 = 1。
    - 否则单行 strategy_code='unattributed' weight=1.0。
    成交 PnL 已知后，由 OrderReconcilerService 触发回填
    `gross_pnl_share` / `net_pnl_share = pnl * weight`。

    `attribution_method` 默认 'score_weighted'，保留字段以便将来切换其他方法
    （winner_take_all / equal_weight），与计算实现解耦。
    """

    __tablename__ = "paper_trade_attribution"
    __table_args__ = (
        UniqueConstraint("trade_id", "strategy_code", name="uq_pta_trade_strategy"),
        Index("ix_pta_session_strategy", "session_id", "strategy_code"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trade_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("paper_trades_v2.id"),
        nullable=False,
        index=True,
    )
    session_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("paper_trading_sessions.id"),
        nullable=False,
        index=True,
    )
    strategy_code: Mapped[str] = mapped_column(String(128), nullable=False)
    weight: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    gross_pnl_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pnl_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    attribution_method: Mapped[str] = mapped_column(
        String(32), nullable=False, default="score_weighted"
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


# ---------------------------------------------------------------------------
# 审计 / 决策追溯表
# ---------------------------------------------------------------------------


class DecisionSnapshot(Base):
    """
    单次策略组评估结果快照（hunt + avoid 综合后的最终决策）。
    context_type: paper_trading
    context_id: PaperTradingSession.id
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
    )  # paper_trading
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


# ---------------------------------------------------------------------------
# 账户级浮盈落袋（Profit Sweep）
# ---------------------------------------------------------------------------


class AccountSweepLedger(Base):
    """账户级利润锁定台账（非账本；bridge 仍为资金事实源）。"""

    __tablename__ = "account_sweep_ledger"

    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="disabled"
    )  # disabled | enabled | alarm_readonly
    principal: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    profit_high_water: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    target_swept_high_water: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, default=Decimal("0")
    )
    swept_total: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, default=Decimal("0")
    )
    withdrawn_total: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, default=Decimal("0")
    )
    pending_withdrawal: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, default=Decimal("0")
    )
    pending_realization: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, default=Decimal("0")
    )
    realization_inflight: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, default=Decimal("0")
    )
    realized_cash_reserved: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, default=Decimal("0")
    )
    sweep_ratio: Mapped[Decimal] = mapped_column(Numeric(6, 4), nullable=False)
    sweep_trigger: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    sweep_step: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    last_settled_trade_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )


class AccountSweepEvent(Base):
    """账户级利润锁定/提现/配置事件流。"""

    __tablename__ = "account_sweep_events"
    __table_args__ = (
        Index("ix_ase_account_created", "account_id", "created_at"),
        UniqueConstraint("event_uid", name="uq_ase_event_uid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_uid: Mapped[str] = mapped_column(String(36), nullable=False)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    trade_date: Mapped[str | None] = mapped_column(String(16), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class AccountWithdrawalRequest(Base):
    """提现申请实体（申请—真实出金—确认核销）。"""

    __tablename__ = "account_withdrawal_requests"
    __table_args__ = (
        Index("ix_awr_account_status", "account_id", "status"),
        Index("ix_awr_account_created", "account_id", "created_at"),
    )

    request_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="requested", index=True
    )  # requested | confirmed | cancelled | expired
    requested_cash: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    requested_total_assets: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False
    )
    position_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(String(512), nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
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


class AccountRealizationOrder(Base):
    """账户级浮盈主动变现订单（Phase 2；默认执行器关闭）。"""

    __tablename__ = "account_realization_orders"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "trade_date",
            "symbol",
            "sequence",
            name="uq_aro_account_date_symbol_seq",
        ),
        UniqueConstraint("client_order_id", name="uq_aro_client_order_id"),
        Index("ix_aro_account_status", "account_id", "status"),
        Index("ix_aro_account_trade_date", "account_id", "trade_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    trade_date: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    client_order_id: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", index=True
    )
    # pending / submitted / accepted / partially_filled / filled / cancelled /
    # partially_cancelled / rejected / submission_unknown / reconcile_pending_price
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    filled_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    limit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    estimated_amount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, default=Decimal("0")
    )
    estimated_net_proceeds: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, default=Decimal("0")
    )
    occupied_amount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, default=Decimal("0")
    )
    bridge_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    extra: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    submitted_at: Mapped[datetime | None] = mapped_column(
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


# ---------------------------------------------------------------------------
# StockDB MCP 镜像表（stockdb-mcp-integration-plan-20260730 §4）
# 镜像消费模式：仅盘后批任务写入；消费方只读镜像并按 data_asof_date 判新鲜度。
# ---------------------------------------------------------------------------


class MoneyFlowDaily(Base):
    """个股资金流镜像（MCP get_money_flow，T-1；money_flow_main 唯一源）。"""

    __tablename__ = "money_flow_daily"
    __table_args__ = (
        UniqueConstraint("symbol", "trade_date", name="uq_money_flow_symbol_date"),
        Index("ix_money_flow_trade_date", "trade_date"),
        Index("ix_money_flow_symbol_date_desc", "symbol", "trade_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    net_amount_main: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pct_main: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_amount_xl: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pct_xl: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_amount_l: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pct_l: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_amount_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pct_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_amount_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pct_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    data_asof_date: Mapped[date] = mapped_column(Date, nullable=False)
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="stockdb_mcp"
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class BillboardDaily(Base):
    """龙虎榜镜像（MCP get_billboard_list，含营业部明细；与 AkShare 影子比对）。"""

    __tablename__ = "billboard_daily"
    __table_args__ = (
        UniqueConstraint(
            "symbol",
            "trade_date",
            "abnormal_code",
            "direction",
            "rank",
            name="uq_billboard_row_v2",
        ),
        Index("ix_billboard_trade_date", "trade_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    # 异动类型代码/名称（聚宽 abnormal_code/abnormal_name 口径）
    abnormal_code: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    abnormal_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 营业部维度（汇总行为空串）
    sales_depart_name: Mapped[str] = mapped_column(
        String(256), nullable=False, default=""
    )
    # ALL / buy / sell（rank 行方向）
    direction: Mapped[str] = mapped_column(String(8), nullable=False, default="ALL")
    rank: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    buy_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    buy_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    sell_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    sell_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    data_asof_date: Mapped[date] = mapped_column(Date, nullable=False)
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="stockdb_mcp"
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class IndexWeightSnapshot(Base):
    """指数权重镜像（MCP get_index_weights，月度；唯一源=主源）。"""

    __tablename__ = "index_weight_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "index_code", "trade_date", "symbol", name="uq_index_weight_row"
        ),
        Index("ix_index_weight_index_date", "index_code", "trade_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    index_code: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    symbol: Mapped[str] = mapped_column(String(10), nullable=False)
    weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    data_asof_date: Mapped[date] = mapped_column(Date, nullable=False)
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="stockdb_mcp"
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class IndexConstituentEvent(Base):
    """指数成分调仓事件（get_index_stocks 跨期 diff 产出；index_rebalance 解冻评估）。"""

    __tablename__ = "index_constituent_events"
    __table_args__ = (
        UniqueConstraint(
            "index_code",
            "effective_date",
            "symbol",
            "action",
            name="uq_index_cons_event",
        ),
        Index("ix_index_cons_event_index_date", "index_code", "effective_date"),
        Index("ix_index_cons_event_symbol", "symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    index_code: Mapped[str] = mapped_column(String(16), nullable=False)
    # diff 区间：prev_date 成分 vs effective_date 成分
    prev_date: Mapped[date] = mapped_column(Date, nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    symbol: Mapped[str] = mapped_column(String(10), nullable=False)
    action: Mapped[str] = mapped_column(String(8), nullable=False)  # add / remove
    data_asof_date: Mapped[date] = mapped_column(Date, nullable=False)
    source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="stockdb_mcp"
    )
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class StockDBMcpTaskCheckpoint(Base):
    """StockDB MCP 非 tick 镜像任务持久化 checkpoint（plan §7.3）。

    唯一键 (dimension, scope_key, data_date)：调度器每轮只执行 pending /
    retryable_failed 且到达 next_retry_at 的任务；进程重启后不得重跑
    completed / empty_completed。empty_completed 仅用于请求成功且目标日期
    已确认发布、业务结果合法为空的情况。
    """

    __tablename__ = "stockdb_mcp_task_checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "dimension",
            "scope_key",
            "data_date",
            name="uq_stockdb_mcp_task_ckpt",
        ),
        Index("ix_smtc_dimension_status", "dimension", "status"),
        Index("ix_smtc_next_retry_at", "next_retry_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dimension: Mapped[str] = mapped_column(String(32), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False)
    data_date: Mapped[date] = mapped_column(Date, nullable=False)
    # pending | running | completed | empty_completed | retryable_failed | terminal_failed
    # server_default 与 engine.py 显式 DDL 对齐（八轮评审 P0：ORM 仅有 Python 侧
    # default 对 text() 原生 INSERT 无效；同表双 DDL 必须同口径，否则 create_all
    # 先跑、CREATE TABLE IF NOT EXISTS 永远被跳过时原生 INSERT 缺列必炸）
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
        index=True,
    )
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rows_written: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    payload_meta: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
        # 跨方言写法：PG 的 JSON/JSONB 列对 '{}' 隐式转型，等价 engine.py
        # 显式 DDL 的 '{}'::jsonb；不能用 :: 语法（sqlite 测试套件建表即炸）
        server_default=text("'{}'"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        # PG NOW() 与 CURRENT_TIMESTAMP 语义等价；跨方言选后者（sqlite 兼容）
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=text("CURRENT_TIMESTAMP"),
    )
