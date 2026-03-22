from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class EventType(Base):
    __tablename__ = "event_types"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    label: Mapped[str] = mapped_column(String(128), nullable=False)


class EventInstance(Base):
    __tablename__ = "event_instances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("event_types.code"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    sector: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    start_ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    end_ts: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    severity: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    baseline_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    lob_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lob_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    top_features: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True
    )
    weak_label_hit: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    data_quality_status: Mapped[str | None] = mapped_column(String(64), nullable=True)


class PaperTrade(Base):
    __tablename__ = "paper_trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("event_instances.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    operation_profile: Mapped[str | None] = mapped_column(
        String(128), nullable=True, index=True
    )
    strategy_family: Mapped[str | None] = mapped_column(String(128), nullable=True)
    strategy_template: Mapped[str | None] = mapped_column(String(128), nullable=True)
    strategy_name: Mapped[str] = mapped_column(String(128), nullable=False)
    strategy_action: Mapped[str] = mapped_column(String(128), nullable=False)
    policy_hint: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    trade_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    target_position_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_delay_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    planned_holding_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expected_edge_bps: Mapped[float | None] = mapped_column(Float, nullable=True)
    strategy_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    strategy_rationale: Mapped[str | None] = mapped_column(String(512), nullable=True)
    entry_ts: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    exit_ts: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    entry_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gross_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    gross_return_bps: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_return_bps: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_drawdown_bps: Mapped[float | None] = mapped_column(Float, nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PaperTradeReplayPoint(Base):
    __tablename__ = "paper_trade_replay_points"
    __table_args__ = (UniqueConstraint("event_id", "seq_no"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("event_instances.id"),
        nullable=False,
        index=True,
    )
    seq_no: Mapped[int] = mapped_column(Integer, nullable=False)
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reference_price: Mapped[float] = mapped_column(Float, nullable=False)
    low_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    high_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    liquidity_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PaperPortfolioSnapshot(Base):
    __tablename__ = "paper_portfolio_snapshots"
    __table_args__ = (
        UniqueConstraint("timeline_seq"),
        Index(
            "ix_paper_portfolio_snapshots_asof_timeline_seq",
            "asof_ts",
            "timeline_seq",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("event_instances.id"),
        nullable=False,
        unique=True,
        index=True,
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    account_action: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    asof_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    timeline_seq: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    executed_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cash_before: Mapped[float] = mapped_column(Float, nullable=False)
    cash_after: Mapped[float] = mapped_column(Float, nullable=False)
    position_qty_before: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    position_qty_after: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sellable_qty_after: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    avg_cost_after: Mapped[float | None] = mapped_column(Float, nullable=True)
    mark_price_after: Mapped[float | None] = mapped_column(Float, nullable=True)
    position_market_value_after: Mapped[float] = mapped_column(Float, nullable=False)
    total_equity_after: Mapped[float] = mapped_column(Float, nullable=False)
    realized_pnl_delta: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    realized_pnl_after: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    unrealized_pnl_after: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    position_weight_after: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    open_position_count_after: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)


class BrokerSimulatorConfig(Base):
    __tablename__ = "broker_simulator_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    base_url: Mapped[str] = mapped_column(String(255), nullable=False)
    account_id: Mapped[str] = mapped_column(String(128), nullable=False)
    api_token: Mapped[str | None] = mapped_column(String(255), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    connection_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    connection_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class BrokerSimulatorConnectionLog(Base):
    __tablename__ = "broker_simulator_connection_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    account_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    message: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class BrokerSimulatorAccountSnapshot(Base):
    __tablename__ = "broker_simulator_account_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    cash: Mapped[float] = mapped_column(Float, nullable=False)
    available_cash: Mapped[float] = mapped_column(Float, nullable=False)
    market_value: Mapped[float] = mapped_column(Float, nullable=False)
    total_equity: Mapped[float] = mapped_column(Float, nullable=False)
    position_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    positions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)


class BrokerSimulatorOrder(Base):
    __tablename__ = "broker_simulator_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("event_instances.id"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    provider_order_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    strategy_template: Mapped[str | None] = mapped_column(String(128), nullable=True)
    operation_profile: Mapped[str | None] = mapped_column(String(128), nullable=True)
    order_side: Mapped[str] = mapped_column(String(16), nullable=False)
    order_type: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    limit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    order_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    filled_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    avg_fill_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    raw_request: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    raw_response: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
