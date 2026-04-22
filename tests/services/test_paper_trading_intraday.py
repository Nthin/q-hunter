from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import app.services.paper_trading_intraday as intraday


@dataclass
class _DummyResult:
    available: bool = False
    data: object | None = None
    status: object | None = None


class _FakeQuery:
    def filter(self, *args, **kwargs):
        return self

    def all(self):
        return []

    def first(self):
        return None


class _PrefetchProbe(RuntimeError):
    pass


class _FakeDB:
    def __init__(self, session, group):
        self._session = session
        self._group = group
        self.commit_count = 0

    def get(self, model, key):
        if key == self._session.group_id:
            return self._group
        return None

    def query(self, *args, **kwargs):
        return _FakeQuery()

    def commit(self):
        self.commit_count += 1

    def rollback(self):
        pass


class _FakeGateway:
    def __init__(self, service):
        self._service = service
        self.prefetch_calls: list[list[str]] = []

    def prefetch_snapshots(self, symbols: list[str]) -> None:
        self.prefetch_calls.append(list(symbols))
        assert self._service._session.input_manifest.get(
            "last_intraday_tick_started_at"
        )
        assert self._service._session.last_intraday_tick_at is None
        raise _PrefetchProbe("prefetch reached")

    def clear_prefetch_cache(self) -> None:
        pass

    def get_snapshot(self, *args, **kwargs):
        return None

    def get_minute_bars(self, *args, **kwargs):
        return _DummyResult()


class _FakeEventProvider:
    def fetch_market_events(self, *args, **kwargs):
        return _DummyResult()

    def score_events(self, *args, **kwargs):
        return {}

    def build_symbol_event_view(self, *args, **kwargs):
        return [], {}


class _FakeService:
    def __init__(self):
        self._session = SimpleNamespace(
            id=1,
            status="active",
            group_id=11,
            input_manifest={},
            last_intraday_tick_at=None,
            current_cash=0.0,
        )
        self._group = SimpleNamespace(
            execution_constraints={},
            selection_filters={},
            signal_threshold=0.0,
            avoid_policy={},
            weight_mode="",
            action_policy={},
            max_position_pct=1.0,
            risk_budget=0.0,
            max_positions=1,
        )
        self.db = _FakeDB(self._session, self._group)
        self.bridge = SimpleNamespace(get_account_snapshot=lambda: None)
        self.provider = SimpleNamespace()
        self.registry = SimpleNamespace(
            get_meta=lambda code: None, get_instance=lambda code: None
        )
        self._gateway = _FakeGateway(self)
        self._event_provider = _FakeEventProvider()

    def _get_session(self, session_id):
        return self._session

    def _strategy_group_model(self):
        return object()

    def _strategy_group_member_model(self):
        return SimpleNamespace(
            group_id=self._session.group_id,
            enabled=SimpleNamespace(is_=lambda value: True),
        )

    def _get_realtime_market_provider(self):
        return self._gateway

    def _load_local_positions(self, session_id):
        return {}

    def _get_execution_candidates(self, *args, **kwargs):
        return [], [], {}, {}, {}, [], {}

    def _update_runtime_candidate_manifest(self, session, **kwargs):
        session.input_manifest = dict(session.input_manifest or {})

    def _upsert_group_candidate_snapshot(self, **kwargs):
        return None

    def _get_event_provider(self):
        return self._event_provider

    def _utc_now(self):
        return datetime(2026, 4, 22, 9, 31, tzinfo=timezone.utc)

    def _load_xueqiu_hot_stock(self):
        return _DummyResult()

    def sync_positions(self, session_id):
        return []

    def reconcile_orders(self, session_id):
        return []

    def get_open_buy_trade_map(self, session_id):
        return {}

    def get_open_sell_trade_map(self, session_id):
        return {}


def test_execute_intraday_writes_heartbeat_before_prefetch(monkeypatch):
    service = _FakeService()

    monkeypatch.setattr(
        intraday,
        "_load_intraday_strategies",
        lambda service, members: ({"base": object()}, {"base": 1.0}, {"base": {}}),
    )
    monkeypatch.setattr(
        intraday,
        "resolve_strategy_data_requirements",
        lambda registry, codes: SimpleNamespace(
            need_minute_bars=False, need_sector_data=False
        ),
    )
    monkeypatch.setattr(intraday, "_apply_loss_budget", lambda *args, **kwargs: None)
    monkeypatch.setattr(intraday, "_is_now_in_market_session", lambda now: True)

    with pytest.raises(_PrefetchProbe):
        intraday.execute_intraday(
            service,
            service._session.id,
            now_cst=datetime(2026, 4, 22, 9, 31, tzinfo=timezone.utc),
        )

    assert service._gateway.prefetch_calls == [[]]
    assert service._session.last_intraday_tick_at is None
    assert (
        service._session.input_manifest.get("last_intraday_tick_started_at") is not None
    )
    assert "last_intraday_tick_at" not in service._session.input_manifest
    assert "last_intraday_tick_completed_at" not in service._session.input_manifest


def test_execute_intraday_writes_completion_tick_metadata(monkeypatch):
    service = _FakeService()
    service._gateway.prefetch_snapshots = lambda symbols: None

    monkeypatch.setattr(
        intraday,
        "_load_intraday_strategies",
        lambda service, members: ({"base": object()}, {"base": 1.0}, {"base": {}}),
    )
    monkeypatch.setattr(
        intraday,
        "resolve_strategy_data_requirements",
        lambda registry, codes: SimpleNamespace(
            need_minute_bars=False, need_sector_data=False
        ),
    )
    monkeypatch.setattr(intraday, "_apply_loss_budget", lambda *args, **kwargs: None)
    monkeypatch.setattr(intraday, "_is_now_in_market_session", lambda now: True)
    monkeypatch.setattr(
        service,
        "_get_execution_candidates",
        lambda *args, **kwargs: ([], [], {}, {}, {}, [], {}),
    )

    result = intraday.execute_intraday(
        service,
        service._session.id,
        now_cst=datetime(2026, 4, 22, 9, 31, tzinfo=timezone.utc),
    )

    assert result["trades_count"] == 0
    assert service._session.last_intraday_tick_at is not None
    assert service._session.input_manifest.get("last_intraday_tick_started_at")
    assert service._session.input_manifest.get("last_intraday_tick_completed_at")
    assert service._session.input_manifest.get("last_intraday_tick_at")
