from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select

from app.db.base import Base, SessionLocal, engine, ensure_runtime_schema
from app.db.models import (
    BrokerSimulatorAccountSnapshot,
    BrokerSimulatorOrder,
    EventInstance,
    EventType,
    PaperPortfolioSnapshot,
    PaperTrade,
    PaperTradeReplayPoint,
)
from app.schemas.mvp import BootstrapResponse, StrategyMetadataBackfillResponse
from app.services.paper_trading_service import PaperTradingService
from app.services.feature_pipeline import (
    EVENT_TYPE_LABELS,
    EventCandidate,
    generate_event_candidates,
)
from app.services.data_ingest import NormalizedTick, NormalizedWindow

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

_SYMBOL_SECTORS: dict[str, str] = {
    "600000.SH": "银行",
    "300750.SZ": "新能源",
    "688041.SH": "半导体",
    "000333.SZ": "消费",
}


@dataclass(frozen=True)
class _WindowBlueprint:
    symbol: str
    start_ts_ms: int
    base_price: float
    spread_start: float
    spread_end: float
    bid_vol: float
    ask_vol: float
    last_vol: float
    tick_count: int = 12


class MvpBootstrapService:
    def bootstrap(self) -> BootstrapResponse:
        Base.metadata.create_all(bind=engine)
        ensure_runtime_schema()
        windows = _build_bootstrap_windows()
        candidates = generate_event_candidates(windows)
        _mark_weak_label_hits(candidates)
        paper_trading_service = PaperTradingService()

        with SessionLocal() as session:
            _upsert_event_types(session)
            session.execute(delete(BrokerSimulatorOrder))
            session.execute(delete(BrokerSimulatorAccountSnapshot))
            session.execute(delete(PaperTradeReplayPoint))
            session.execute(delete(PaperPortfolioSnapshot))
            session.execute(delete(PaperTrade))
            session.execute(delete(EventInstance))
            inserted_events = _insert_event_instances(
                session=session, candidates=candidates
            )
            simulated_trades = paper_trading_service.rebuild_from_events(session)
            session.commit()

        return BootstrapResponse(
            windows=len(windows),
            generated_candidates=len(candidates),
            inserted_events=inserted_events,
            simulated_trades=simulated_trades,
            symbols=len({window.symbol for window in windows}),
            message="MVP 演示数据已初始化，可直接验证识别、策略制定与纸面交易效果。",
        )

    def backfill_strategy_metadata(self) -> StrategyMetadataBackfillResponse:
        Base.metadata.create_all(bind=engine)
        ensure_runtime_schema()
        updated_trades = PaperTradingService().backfill_strategy_metadata()
        return StrategyMetadataBackfillResponse(
            updated_trades=updated_trades,
            message="历史策略元数据回填已完成，可重新查看 summary/detail/decision。",
        )


def _build_bootstrap_windows() -> list[NormalizedWindow]:
    start_dt = datetime(2026, 3, 20, 9, 30, tzinfo=_SHANGHAI_TZ)
    start_ts_ms = int(start_dt.astimezone(timezone.utc).timestamp() * 1000)
    window_ms = 120_000

    blueprints = [
        _WindowBlueprint(
            symbol="600000.SH",
            start_ts_ms=start_ts_ms,
            base_price=10.12,
            spread_start=0.01,
            spread_end=0.012,
            bid_vol=1600,
            ask_vol=1500,
            last_vol=15,
        ),
        _WindowBlueprint(
            symbol="600000.SH",
            start_ts_ms=start_ts_ms + window_ms,
            base_price=10.15,
            spread_start=0.012,
            spread_end=0.013,
            bid_vol=1700,
            ask_vol=1550,
            last_vol=18,
        ),
        _WindowBlueprint(
            symbol="600000.SH",
            start_ts_ms=start_ts_ms + window_ms * 2,
            base_price=10.24,
            spread_start=0.015,
            spread_end=0.06,
            bid_vol=2600,
            ask_vol=220,
            last_vol=320,
        ),
        _WindowBlueprint(
            symbol="300750.SZ",
            start_ts_ms=start_ts_ms + timedelta(minutes=1).seconds * 1000,
            base_price=182.6,
            spread_start=0.03,
            spread_end=0.12,
            bid_vol=2800,
            ask_vol=180,
            last_vol=240,
        ),
        _WindowBlueprint(
            symbol="688041.SH",
            start_ts_ms=start_ts_ms + timedelta(minutes=2).seconds * 1000,
            base_price=56.3,
            spread_start=0.02,
            spread_end=0.028,
            bid_vol=3400,
            ask_vol=220,
            last_vol=140,
        ),
        _WindowBlueprint(
            symbol="000333.SZ",
            start_ts_ms=start_ts_ms + timedelta(minutes=3).seconds * 1000,
            base_price=49.8,
            spread_start=0.015,
            spread_end=0.05,
            bid_vol=2200,
            ask_vol=400,
            last_vol=210,
        ),
    ]

    windows = [_build_window(blueprint) for blueprint in blueprints]
    windows.sort(key=lambda item: (item.start_ts, item.symbol))
    return windows


def _build_window(blueprint: _WindowBlueprint) -> NormalizedWindow:
    tick_step_ms = 10_000
    spread_delta = (blueprint.spread_end - blueprint.spread_start) / max(
        blueprint.tick_count - 1,
        1,
    )
    ticks: list[NormalizedTick] = []

    for index in range(blueprint.tick_count):
        spread = blueprint.spread_start + spread_delta * index
        bid_price = round(blueprint.base_price - spread / 2, 4)
        ask_price = round(blueprint.base_price + spread / 2, 4)
        last_price = round(blueprint.base_price + (index % 3) * 0.002, 4)
        ticks.append(
            NormalizedTick(
                ts=blueprint.start_ts_ms + index * tick_step_ms,
                symbol=blueprint.symbol,
                bid_px_1=bid_price,
                bid_vol_1=blueprint.bid_vol,
                ask_px_1=ask_price,
                ask_vol_1=blueprint.ask_vol,
                last_px=last_price,
                last_vol=blueprint.last_vol,
            )
        )

    return NormalizedWindow(
        symbol=blueprint.symbol,
        start_ts=blueprint.start_ts_ms,
        end_ts=blueprint.start_ts_ms + 120_000,
        ticks=ticks,
        data_quality_status="ok",
    )


def _mark_weak_label_hits(candidates: list[EventCandidate]) -> None:
    for candidate in candidates:
        signal_strength = candidate.baseline_score
        if signal_strength is None:
            signal_strength = candidate.score
        candidate.weak_label_hit = signal_strength >= 0.68


def _upsert_event_types(session) -> None:
    for code, label in EVENT_TYPE_LABELS.items():
        existing = session.execute(
            select(EventType).where(EventType.code == code)
        ).scalar_one_or_none()
        if existing is None:
            session.add(EventType(code=code, label=label))
        elif existing.label != label:
            existing.label = label


def _insert_event_instances(session, candidates: list[EventCandidate]) -> int:
    count = 0
    for candidate in candidates:
        session.add(
            EventInstance(
                event_type_code=candidate.event_type_code,
                symbol=candidate.symbol,
                sector=_SYMBOL_SECTORS.get(candidate.symbol),
                start_ts=_ms_to_dt(candidate.start_ts),
                end_ts=_ms_to_dt(candidate.end_ts),
                severity=candidate.severity,
                baseline_score=candidate.baseline_score,
                lob_score=candidate.lob_score,
                baseline_status=candidate.baseline_status,
                lob_status=candidate.lob_status,
                top_features=candidate.top_features,
                weak_label_hit=candidate.weak_label_hit,
                data_quality_status=candidate.data_quality_status,
            )
        )
        count += 1
    return count


def _ms_to_dt(ts_ms: int) -> datetime:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
