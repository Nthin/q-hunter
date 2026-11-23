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
    CheckConstraint,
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
    # None 表示取消全天单票比例上限；不可设列级 default=0.2，否则 SQLAlchemy INSERT 会把显式 None 静默改写为 0.2。
    max_position_pct: Mapped[float | None] = mapped_column(
        Float, nullable=True
    )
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
        String(256), nullable=True, index=True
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
    - buy：只消费 hunt_signals 中 status='triggered' 的**独立信号族入选策略**，
      按 score × member weight 归一，权重之和 = 1。
    - sell：按实际成交数量 FIFO 消费 buy lots，再按消费数量混合各 lot 贡献。
    - 否则单行 strategy_code='unattributed' weight=1.0，并在 trade.extra.attribution_v2
      持久化原因。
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
    __table_args__ = (
        CheckConstraint("principal >= 0", name="chk_asl_principal_nonneg"),
        CheckConstraint("profit_high_water >= 0", name="chk_asl_hw_nonneg"),
        CheckConstraint("swept_total >= 0", name="chk_asl_swept_nonneg"),
        CheckConstraint("withdrawn_total >= 0", name="chk_asl_withdrawn_nonneg"),
        CheckConstraint(
            "reinvested_withdrawn_total >= 0", name="chk_asl_reinvested_nonneg"
        ),
        CheckConstraint(
            "withdrawn_total <= swept_total", name="chk_asl_withdrawn_le_swept"
        ),
        CheckConstraint(
            "reinvested_withdrawn_total <= withdrawn_total",
            name="chk_asl_reinvested_le_withdrawn",
        ),
        CheckConstraint(
            "pending_withdrawal <= swept_total - withdrawn_total",
            name="chk_asl_pending_wd_le_locked",
        ),
        CheckConstraint(
            "swept_total <= target_swept_high_water",
            name="chk_asl_swept_le_target_hw",
        ),
    )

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
    # 历史已提现利润返投累计；净留在场外的提现 = withdrawn_total - reinvested_withdrawn_total
    reinvested_withdrawn_total: Mapped[Decimal] = mapped_column(
        Numeric(18, 2),
        nullable=False,
        default=Decimal("0"),
        server_default="0",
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
    """账户级利润锁定/提现/配置/外部资金流事件流。"""

    __tablename__ = "account_sweep_events"
    __table_args__ = (
        Index("ix_ase_account_created", "account_id", "created_at"),
        UniqueConstraint("event_uid", name="uq_ase_event_uid"),
        Index(
            "uq_ase_account_idempotency_key",
            "account_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_uid: Mapped[str] = mapped_column(String(36), nullable=False)
    account_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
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
# StockDB 镜像历史表（MCP 已于 2026-08-20 退役，retirement-plan-20260820）
# 在线 MCP 写入方已下线，表与数据保留：billboard_daily 另有东财席位镜像写入；
# 其余表自此冻结，读取方按 lag 阈值 fail-closed（MISSING_DATA）。
# ---------------------------------------------------------------------------


class MoneyFlowDaily(Base):
    """个股资金流镜像（原 MCP get_money_flow；写入方已退役，表冻结，读取按 lag fail-closed）。"""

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


# ============================================================
# 利弗莫尔独立选股模块（livermore_*）
# 业务隔离：不修改既有交易表；新表由 create_all 注册（plan §6.2）。
# ============================================================

from sqlalchemy import LargeBinary, event  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402

_JSONB = JSON().with_variant(JSONB(), "postgresql")


class LivermoreInstrument(Base):
    """证券目录成员：(exchange,code) 唯一身份，名称/类型/上市状态随目录版本冻结。"""

    __tablename__ = "livermore_instruments"
    __table_args__ = (
        UniqueConstraint("exchange", "code", name="uq_livermore_instr_exchange_code"),
        Index("ix_livermore_instr_type", "asset_type"),
        Index("ix_livermore_instr_code", "code"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    exchange: Mapped[str] = mapped_column(String(8), nullable=False)  # SHSE / SZSE
    code: Mapped[str] = mapped_column(String(6), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # 归一名称（NFKC、去空白、大写），仅用于目录搜索；显示名仍用 name
    name_key: Mapped[str | None] = mapped_column(String(160))
    asset_type: Mapped[str] = mapped_column(String(8), nullable=False)  # stock / etf / lof
    board: Mapped[str | None] = mapped_column(String(32))
    listed_date: Mapped[date | None] = mapped_column(Date)
    delisted_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="listed")
    source_evidence: Mapped[dict] = mapped_column(_JSONB, nullable=False, default=dict)
    catalog_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )


class LivermoreCatalogVersion(Base):
    """目录版本：原子发布、覆盖核对摘要、失败保留旧版。"""

    __tablename__ = "livermore_catalog_versions"
    __table_args__ = (
        UniqueConstraint("kind", "version", name="uq_livermore_catalog_kind_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)  # stock / etf
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_stats: Mapped[dict] = mapped_column(_JSONB, nullable=False, default=dict)
    coverage_summary: Mapped[dict] = mapped_column(_JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="published")
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class LivermoreInviteCode(Base):
    """邀请码表：仅管理员可生成；max_uses 为可注册账号数，max_runs 为每个注册账号的运行额度。"""

    __tablename__ = "livermore_invite_codes"
    __table_args__ = (
        UniqueConstraint("code", name="uq_livermore_invite_code"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    max_uses: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    used_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_runs: Mapped[int | None] = mapped_column(Integer)  # 每账号运行额度，空=不限
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String(128))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class LivermoreUser(Base):
    """利弗莫尔选股独立用户表：保留默认 livermore 账号，新注册账号经邀请码门禁创建。"""

    __tablename__ = "livermore_users"
    __table_args__ = (
        UniqueConstraint("username", name="uq_livermore_user_username"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    invite_code_id: Mapped[int | None] = mapped_column(
        ForeignKey("livermore_invite_codes.id")
    )
    # admin 管理员 / trial 试用（不限额）/ invited 邀请码注册
    account_type: Mapped[str] = mapped_column(
        String(8), nullable=False, default="invited", server_default="invited"
    )
    run_quota: Mapped[int | None] = mapped_column(Integer)  # 空=不限
    runs_used: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    run_blocked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    blocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    blocked_reason: Mapped[str | None] = mapped_column(String(16))  # admin / invite_revoked
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )


class LivermorePool(Base):
    """工作池/任务池：mode=work 每 (user_id, kind) 仅一条未归档；task 为命名快照副本。"""

    __tablename__ = "livermore_pools"
    __table_args__ = (
        Index(
            "uq_livermore_user_work_pool",
            "user_id",
            "kind",
            unique=True,
            postgresql_where=text("mode = 'work' AND archived_at IS NULL"),
            sqlite_where=text("mode = 'work' AND archived_at IS NULL"),
        ),
        Index("ix_livermore_pool_user_mode", "user_id", "mode"),
        Index("ix_livermore_pool_task_due", "mode", "enabled", "next_due_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("livermore_users.id"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(8), nullable=False)  # stock / etf
    mode: Mapped[str] = mapped_column(String(8), nullable=False)  # work / task
    name: Mapped[str | None] = mapped_column(String(40))
    members: Mapped[list] = mapped_column(_JSONB, nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    cycle: Mapped[str | None] = mapped_column(String(16))  # daily / weekly / monthly
    run_time: Mapped[str | None] = mapped_column(String(5))  # 18:05
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    next_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )


class LivermoreRun(Base):
    """一次筛选运行：冻结快照 + 幂等键 + slot 唯一 + owner_token 防旧写回。"""

    __tablename__ = "livermore_runs"
    __table_args__ = (
        UniqueConstraint("request_key", name="uq_livermore_run_request_key"),
        UniqueConstraint("pool_id", "slot_key", "attempt_no", name="uq_livermore_run_slot"),
        Index("ix_livermore_run_status", "status"),
        Index("ix_livermore_run_user_created", "user_id", "created_at"),
        Index("ix_livermore_run_pool_created", "pool_id", "created_at"),
        Index("ix_livermore_run_retry", "retry_not_before"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("livermore_users.id"), nullable=False, index=True
    )
    pool_id: Mapped[int | None] = mapped_column(ForeignKey("livermore_pools.id"))
    origin: Mapped[str] = mapped_column(String(16), nullable=False)  # manual/scheduled/retry
    pool_version: Mapped[int] = mapped_column(Integer, nullable=False)
    members_snapshot: Mapped[list] = mapped_column(_JSONB, nullable=False, default=list)
    params_snapshot: Mapped[dict] = mapped_column(_JSONB, nullable=False, default=dict)
    catalog_version: Mapped[int | None] = mapped_column(Integer)
    rule_version: Mapped[str] = mapped_column(String(32), nullable=False)
    r_date: Mapped[date] = mapped_column(Date, nullable=False)
    d_date: Mapped[date] = mapped_column(Date, nullable=False)
    slot_key: Mapped[str | None] = mapped_column(String(64))
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    slot_first_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    request_key: Mapped[str] = mapped_column(String(96), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    progress_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    matched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unmatched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unavailable_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    business_reason: Mapped[str | None] = mapped_column(String(128))
    owner_token: Mapped[str | None] = mapped_column(String(36))
    execution_manifest: Mapped[dict] = mapped_column(_JSONB, nullable=False, default=dict)
    error_category: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LivermoreMarketSnapshot(Base):
    """归一化输入快照：按内容去重，多结果共享；正文 gzip，摘要永留。"""

    __tablename__ = "livermore_market_snapshots"
    __table_args__ = (
        UniqueConstraint("content_hash", name="uq_livermore_snapshot_hash"),
        Index("ix_livermore_snapshot_identity", "exchange", "code", "provider", "d_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    exchange: Mapped[str] = mapped_column(String(8), nullable=False)
    code: Mapped[str] = mapped_column(String(6), nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)  # gm / sina
    adjust: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    window_start: Mapped[date] = mapped_column(Date, nullable=False)
    window_end: Mapped[date] = mapped_column(Date, nullable=False)
    r_date: Mapped[date] = mapped_column(Date, nullable=False)
    d_date: Mapped[date] = mapped_column(Date, nullable=False)
    field_contract_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    bars_body: Mapped[bytes | None] = mapped_column(LargeBinary)
    bar_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class LivermoreResult(Base):
    """逐证券结果：(run_id,exchange,code) 唯一；身份集合严格等于快照。"""

    __tablename__ = "livermore_results"
    __table_args__ = (
        UniqueConstraint("run_id", "exchange", "code", name="uq_livermore_result_run_instr"),
        Index("ix_livermore_result_run_outcome", "run_id", "outcome"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("livermore_runs.id"), nullable=False)
    exchange: Mapped[str] = mapped_column(String(8), nullable=False)
    code: Mapped[str] = mapped_column(String(6), nullable=False)
    pool_order: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    asset_type: Mapped[str] = mapped_column(String(8), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    primary_reason: Mapped[str | None] = mapped_column(String(256))
    primary_rule_id: Mapped[str | None] = mapped_column(String(32))
    conditions: Mapped[list] = mapped_column(_JSONB, nullable=False, default=list)
    metrics: Mapped[dict] = mapped_column(_JSONB, nullable=False, default=dict)
    reference_plan: Mapped[dict | None] = mapped_column(_JSONB)
    score: Mapped[float | None] = mapped_column(Float)
    data_asof: Mapped[date | None] = mapped_column(Date)
    weekly_asof: Mapped[date | None] = mapped_column(Date)
    weekly_partial: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source: Mapped[str | None] = mapped_column(String(32))
    input_hash: Mapped[str | None] = mapped_column(String(64))
    input_snapshot_id: Mapped[int | None] = mapped_column(
        ForeignKey("livermore_market_snapshots.id")
    )
    # 未通过的不同规则数（unavailable 为 NULL）；供排序与“接近命中”筛选
    fail_count: Mapped[int | None] = mapped_column(Integer)
    # gzip JSON 走势（最近 N 根日线 + EMA20/60），仅命中与“仅差 1–2 项”证券保存；列表查询不加载
    chart_body: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


def _livermore_sync_name_key(mapper, connection, target) -> None:
    """name_key 随 name 统一维护：任何写入路径（目录刷新、定点核验、迁移）都不会漏。"""
    from app.domain.livermore.names import name_key

    target.name_key = name_key(target.name)


event.listen(LivermoreInstrument, "before_insert", _livermore_sync_name_key)
event.listen(LivermoreInstrument, "before_update", _livermore_sync_name_key)
