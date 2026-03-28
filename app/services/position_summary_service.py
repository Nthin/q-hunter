"""Position Summary Service — aggregates active positions from PaperTrade + BrokerSimulatorOrder."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import BrokerSimulatorOrder, PaperTrade


@dataclass
class PositionSummary:
    symbol: str
    strategy_name: str
    strategy_key: str
    quantity: int
    avg_cost: float
    current_price: float | None
    unrealized_pnl: float | None
    holding_since: str | None
    data_source: str


class PositionSummaryService:
    def get_active_positions(self) -> list[PositionSummary]:
        positions: list[PositionSummary] = []
        positions.extend(self._from_paper_trades())
        positions.extend(self._from_simulator_orders())
        return self._aggregate(positions)

    def _from_paper_trades(self) -> list[PositionSummary]:
        results: list[PositionSummary] = []
        with SessionLocal() as session:
            trades = (
                session.execute(
                    select(PaperTrade).where(PaperTrade.trade_status == "entered")
                )
                .scalars()
                .all()
            )
            for t in trades:
                data_source = "paper"
                if hasattr(t, "data_source") and t.data_source:
                    data_source = t.data_source
                results.append(
                    PositionSummary(
                        symbol=t.symbol,
                        strategy_name=t.strategy_name,
                        strategy_key=t.strategy_template or "",
                        quantity=t.quantity,
                        avg_cost=t.entry_price or 0.0,
                        current_price=None,
                        unrealized_pnl=None,
                        holding_since=t.entry_ts.isoformat() if t.entry_ts else None,
                        data_source=data_source,
                    )
                )
        return results

    def _from_simulator_orders(self) -> list[PositionSummary]:
        results: list[PositionSummary] = []
        with SessionLocal() as session:
            orders = (
                session.execute(
                    select(BrokerSimulatorOrder).where(
                        BrokerSimulatorOrder.order_status.in_(["filled", "FILLED"]),
                        BrokerSimulatorOrder.order_side.in_(["BUY", "buy"]),
                    )
                )
                .scalars()
                .all()
            )
            for o in orders:
                data_source = "simulator"
                if hasattr(o, "data_source") and o.data_source:
                    data_source = o.data_source
                results.append(
                    PositionSummary(
                        symbol=o.symbol,
                        strategy_name=o.strategy_template or o.operation_profile or "",
                        strategy_key=o.strategy_template or "",
                        quantity=o.filled_quantity,
                        avg_cost=o.avg_fill_price or 0.0,
                        current_price=None,
                        unrealized_pnl=None,
                        holding_since=o.submitted_at.isoformat() if o.submitted_at else None,
                        data_source=data_source,
                    )
                )
        return results

    def _aggregate(self, positions: list[PositionSummary]) -> list[PositionSummary]:
        key_map: dict[str, list[PositionSummary]] = defaultdict(list)
        for p in positions:
            key = f"{p.symbol}|{p.strategy_key}|{p.data_source}"
            key_map[key].append(p)

        aggregated: list[PositionSummary] = []
        for group in key_map.values():
            if len(group) == 1:
                aggregated.append(group[0])
                continue
            total_qty = sum(p.quantity for p in group)
            total_cost = sum(p.quantity * p.avg_cost for p in group)
            avg_cost = total_cost / total_qty if total_qty > 0 else 0.0
            earliest = min(
                (p.holding_since for p in group if p.holding_since),
                default=None,
            )
            aggregated.append(
                PositionSummary(
                    symbol=group[0].symbol,
                    strategy_name=group[0].strategy_name,
                    strategy_key=group[0].strategy_key,
                    quantity=total_qty,
                    avg_cost=round(avg_cost, 4),
                    current_price=None,
                    unrealized_pnl=None,
                    holding_since=earliest,
                    data_source=group[0].data_source,
                )
            )
        return aggregated
