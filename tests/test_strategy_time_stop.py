"""单元测试：Phase B-15 策略级 time_stop_days 覆盖（差距报告 2.6 止血）。

覆盖 3 个层面：
1. StrategyMeta 层：``time_stop_days`` 字段默认值 + 各策略精确映射到 holding_period。
2. helper 层：``resolve_remaining_position_entry_info`` 返回 (entry_time, trigger_code) 二元组；
   FIFO 回放语义与 ``resolve_remaining_position_entry_time`` 完全一致。
3. detect_time_stop_exits：按触发策略 meta 分级 time_stop 的完整分支矩阵：
   - 策略级 >0 → 覆盖组级
   - 策略级 =0 / trigger 未知 → 沿用组级
   - 组级 0 + 策略级 >0 → 按策略级生效（不再提前 return）
   - 组级 0 + 策略级 0 → 跳过
   - 同一 session 多个持仓，不同策略触发 → 各按自己的阈值独立评估
"""

from __future__ import annotations

from datetime import date as date_type, datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

import pytest

from app.db.models import PaperTradingSession
from app.domain.strategies.base import (
    StrategyCategory,
    StrategyMeta,
    StrategyStatus,
)
from app.domain.strategies.registry import get_registry
from app.services.paper_trading_helpers import (
    broker_position_sell_inputs,
    resolve_remaining_position_entry_info,
    resolve_remaining_position_entry_time,
    summarize_sellable_quantity,
)
from app.services.paper_trading_service import PaperTradingService


_CST = ZoneInfo("Asia/Shanghai")


# ===========================================================================
# 1. StrategyMeta 层：time_stop_days 字段默认值与精确映射
# ===========================================================================


class TestStrategyMetaTimeStopDays:
    """每个 enabled hunt 策略按 PRD 语义标注个性化 time_stop_days。"""

    def test_default_field_is_zero(self):
        """StrategyMeta.time_stop_days 默认 0 = 不生效，沿用组级。"""
        meta = StrategyMeta(
            code="x",
            name="x",
            category=StrategyCategory.HUNT,
            status=StrategyStatus.DISABLED,
            description="",
        )
        assert meta.time_stop_days == 0

    @pytest.mark.parametrize(
        "code,expected",
        [
            # PRD T+1~T+5：尾盘延续
            ("tail_execution_continuation", 5),
            # 竞价延续：holding_period=intraday → T+1
            ("opening_auction_continuation", 1),
            # 隐性吸筹：PRD 5~20 日中线
            ("hidden_accumulation", 10),
            # 指数调仓：holding_period=5-10d
            ("index_rebalance", 10),
            # 公告事件：PRD "事件型 3~5 天时间止盈"
            ("announcement_event", 5),
            # 北向资金：holding_period=2-3d
            ("northbound_flow", 3),
            # 龙虎榜：PRD 3~10 日中位
            ("dragon_tiger", 5),
            # 板块扩散：holding_period=2-3d
            ("sector_leader_diffusion", 3),
        ],
    )
    def test_each_hunt_strategy_has_sensible_time_stop(self, code, expected):
        meta = get_registry().get_meta(code)
        assert meta is not None
        assert meta.time_stop_days == expected, (
            f"{code} time_stop_days 应为 {expected}，当前 {meta.time_stop_days}"
        )

    def test_avoid_strategies_keep_default_zero(self):
        """AVOID 策略不开仓，time_stop_days 字段无意义，保持默认 0。"""
        for meta in get_registry().list_all():
            if meta.category != StrategyCategory.AVOID:
                continue
            assert meta.time_stop_days == 0, (
                f"{meta.code} 是 avoid 策略，不应标注 time_stop_days"
            )

    def test_tick_strategies_keep_configured_time_stop(self):
        """4 个 tick 策略 2026-08-02 已由 EXPERIMENTAL 升为 ENABLED，不再保持默认 0：
        intraday 持仓 → T+1 必退（time_stop_days=1，与 opening_auction_continuation
        同语义）；alert 型（liquidity_toxicity_alert）不持仓保持 0。"""
        expected = {
            "impact_sweep_recovery": 1,
            "liquidity_crash_recovery": 1,
            "intraday_execution_follow": 1,
            "liquidity_toxicity_alert": 0,
        }
        for code, want in expected.items():
            meta = get_registry().get_meta(code)
            assert meta is not None
            assert meta.time_stop_days == want, (
                f"{code} time_stop_days 应为 {want}，当前 {meta.time_stop_days}"
            )


# ===========================================================================
# 2. resolve_remaining_position_entry_info FIFO helper
# ===========================================================================


class _FakeTrade:
    """最小化 trade stub，复制 PaperTrade 所需字段。"""

    def __init__(
        self,
        *,
        trade_id: int,
        direction: str,
        quantity: int,
        filled_quantity: int,
        filled_at: datetime,
        trigger_code: str | None = None,
        order_status: str = "filled",
    ):
        self.id = trade_id
        self.direction = direction
        self.quantity = quantity
        self.filled_quantity = filled_quantity
        self.filled_at = filled_at
        self.submitted_at = filled_at
        self.order_status = order_status
        self.trigger_strategy_code = trigger_code


def _buy(ts: datetime, qty: int, trigger: str, trade_id: int = 1):
    return _FakeTrade(
        trade_id=trade_id,
        direction="buy",
        quantity=qty,
        filled_quantity=qty,
        filled_at=ts,
        trigger_code=trigger,
    )


def _sell(ts: datetime, qty: int, trade_id: int = 10):
    return _FakeTrade(
        trade_id=trade_id,
        direction="sell",
        quantity=qty,
        filled_quantity=qty,
        filled_at=ts,
        trigger_code=None,
    )


class TestResolveEntryInfo:
    def test_returns_none_when_qty_non_positive(self):
        assert resolve_remaining_position_entry_info([], 0) is None
        assert resolve_remaining_position_entry_info([], -1) is None

    def test_single_buy_returns_time_and_trigger(self):
        ts = datetime(2026, 5, 1, 9, 30, tzinfo=timezone.utc)
        trades = [_buy(ts, 100, "announcement_event")]
        info = resolve_remaining_position_entry_info(trades, 100)
        assert info is not None
        entry_time, trigger = info
        assert entry_time == ts
        assert trigger == "announcement_event"

    def test_fifo_multiple_buys_returns_oldest(self):
        t1 = datetime(2026, 5, 1, 9, 30, tzinfo=timezone.utc)
        t2 = datetime(2026, 5, 3, 9, 30, tzinfo=timezone.utc)
        trades = [
            _buy(t1, 100, "announcement_event", trade_id=1),
            _buy(t2, 100, "hidden_accumulation", trade_id=2),
        ]
        info = resolve_remaining_position_entry_info(trades, 200)
        assert info is not None
        assert info[0] == t1
        assert info[1] == "announcement_event"

    def test_partial_sell_drains_oldest_first(self):
        t1 = datetime(2026, 5, 1, 9, 30, tzinfo=timezone.utc)
        t2 = datetime(2026, 5, 3, 9, 30, tzinfo=timezone.utc)
        t3 = datetime(2026, 5, 4, 9, 30, tzinfo=timezone.utc)
        trades = [
            _buy(t1, 100, "announcement_event", trade_id=1),
            _buy(t2, 100, "hidden_accumulation", trade_id=2),
            _sell(t3, 100, trade_id=3),  # 卖出 100 → 消耗 t1 批次
        ]
        info = resolve_remaining_position_entry_info(trades, 100)
        assert info is not None
        assert info[0] == t2
        assert info[1] == "hidden_accumulation"  # 剩下的是 t2 批次

    def test_trigger_code_none_for_historical_trade(self):
        ts = datetime(2026, 5, 1, tzinfo=timezone.utc)
        trades = [_buy(ts, 100, None)]
        info = resolve_remaining_position_entry_info(trades, 100)
        assert info is not None
        assert info[1] is None  # 未填写 trigger_strategy_code

    def test_trigger_code_empty_string_normalized_to_none(self):
        ts = datetime(2026, 5, 1, tzinfo=timezone.utc)
        trades = [_buy(ts, 100, "")]
        info = resolve_remaining_position_entry_info(trades, 100)
        assert info is not None
        assert info[1] is None

    def test_trigger_code_whitespace_stripped(self):
        ts = datetime(2026, 5, 1, tzinfo=timezone.utc)
        trades = [_buy(ts, 100, "  announcement_event  ")]
        info = resolve_remaining_position_entry_info(trades, 100)
        assert info is not None
        assert info[1] == "announcement_event"

    def test_legacy_helper_returns_same_entry_time(self):
        """新旧 helper FIFO 语义必须完全一致。"""
        t1 = datetime(2026, 5, 1, tzinfo=timezone.utc)
        t2 = datetime(2026, 5, 2, tzinfo=timezone.utc)
        t3 = datetime(2026, 5, 3, tzinfo=timezone.utc)
        trades = [
            _buy(t1, 200, "hunt_a", trade_id=1),
            _buy(t2, 100, "hunt_b", trade_id=2),
            _sell(t3, 200, trade_id=3),
        ]
        legacy = resolve_remaining_position_entry_time(trades, 100)
        new_info = resolve_remaining_position_entry_info(trades, 100)
        assert new_info is not None
        assert legacy == new_info[0] == t2


# ===========================================================================
# 3. detect_time_stop_exits 完整分支矩阵（端到端 DB 集成）
# ===========================================================================


class _TradeCalendarStub:
    """工作日即交易日的日历替身（覆盖 2026 全年，忽略节假日）。"""

    def __init__(self) -> None:
        start = date_type(2026, 1, 1)
        self.data = [
            (start + timedelta(days=i)).isoformat()
            for i in range(365)
            if (start + timedelta(days=i)).weekday() < 5
        ]
        self.available = True
        self.status = "ok"
        self.query_info = {
            "coverage_complete": True,
            "calendar_source": "test_stub_weekday",
            "actual_min_date": self.data[0],
            "actual_max_date": self.data[-1],
        }


class TestDetectTimeStopExits:
    """覆盖 detect_time_stop_exits 对策略级 time_stop_days 的完整判定。"""

    @pytest.fixture()
    def svc(self, in_memory_db):
        """构造服务并挂上**交易日历 stub**。

        2026-10-15 X2 之后 ``detect_time_stop_exits`` 改为按**交易日**计
        ``holding_trading_days``（``count_holding_trading_days``），并且日历
        不可用/覆盖不全时 fail-closed 直接返回 ``{}``（不退出任何持仓）。
        旧测试没有 stub 日历，因此一直落在 fail-closed 分支上——本 fixture
        显式提供一份「工作日即交易日」的日历，使这些用例真正走到阈值判定。

        注：stub 忽略节假日（如 2026-05-01 劳动节），所以用例日期均避开节
        假日区间；真实节假日在生产链路由 GM 日历提供。
        """
        service = PaperTradingService(in_memory_db)
        service.provider.bars.get_trade_calendar = lambda start, end: (
            _TradeCalendarStub()
        )
        return service

    @pytest.fixture()
    def _make_position(
        self,
        in_memory_db,
    ) -> Callable:
        """给 session 创建 PaperPosition + 对应 PaperTrade 记录。"""
        from app.db.models import PaperPosition, PaperTrade
        import itertools

        counter = itertools.count(1)

        def _make(
            *,
            session: PaperTradingSession,
            symbol: str,
            trigger_code: str,
            entry_date: str,
            qty: int = 100,
        ):
            # 构造单条 filled buy trade
            entry_dt = datetime.fromisoformat(entry_date).replace(
                hour=9, minute=30, tzinfo=_CST
            )
            idx = next(counter)
            trade = PaperTrade(
                session_id=session.id,
                symbol=symbol,
                direction="buy",
                order_status="filled",
                idempotency_key=f"ts-{session.id}-{idx}",
                quantity=qty,
                filled_price=10.0,
                filled_quantity=qty,
                trigger_strategy_code=trigger_code,
                submitted_at=entry_dt.astimezone(timezone.utc),
                filled_at=entry_dt.astimezone(timezone.utc),
            )
            in_memory_db.add(trade)
            pos = PaperPosition(
                session_id=session.id,
                symbol=symbol,
                quantity=qty,
                avg_cost=10.0,
                market_value=qty * 10.0,
            )
            in_memory_db.add(pos)
            in_memory_db.commit()
            return pos, trade

        return _make

    # ---- 分支 A：组级 > 0，策略级 = 0 → 沿用组级 ----

    def test_group_only_time_stop_triggers_when_holding_exceeds(
        self, svc, make_session, _make_position
    ):
        """组级 time_stop=3；策略 opening_auction_continuation 的 meta 已设 1 天。

        入场 05-06，检查 05-08 → 交易日 holding=2（05-07/05-08）。
        组级 3 天不会触发，策略级 meta=1 覆盖后才触发。
        """
        session = make_session()
        _make_position(
            session=session,
            symbol="SHSE.600001",
            trigger_code="opening_auction_continuation",  # meta.time_stop_days=1
            entry_date="2026-05-06",
            qty=100,
        )
        local_positions = {
            "SHSE.600001": svc.db.query(
                __import__("app.db.models", fromlist=["PaperPosition"]).PaperPosition
            )
            .filter_by(session_id=session.id, symbol="SHSE.600001")
            .first()
        }

        # 组级 3 天，但策略级 1 天会覆盖 → 2 个交易日 >= 1 → 触发
        result = svc.daily.detect_time_stop_exits(
            session.id, local_positions, "2026-05-08", time_stop_days=3
        )
        assert "SHSE.600001" in result
        assert result["SHSE.600001"] == 2
        detail = svc.daily._last_time_stop_report["details"]["SHSE.600001"]
        assert detail["effective_horizon_days"] == 1
        assert detail["effective_horizon_source"] == "primary_trigger"
        assert detail["holding_trading_days"] == 2
        assert svc.daily._last_time_stop_report["calendar"]["skipped"] is False

    def test_strategy_override_shorter_than_group_still_triggers(
        self, svc, make_session, _make_position
    ):
        """策略级 1 < 组级 10，且持仓 2 个交易日 → 触发（1 天阈值生效）。"""
        session = make_session()
        _make_position(
            session=session,
            symbol="SHSE.600001",
            trigger_code="opening_auction_continuation",  # meta=1
            entry_date="2026-05-06",
            qty=100,
        )
        from app.db.models import PaperPosition as _PP

        local_positions = {
            "SHSE.600001": svc.db.query(_PP)
            .filter_by(session_id=session.id, symbol="SHSE.600001")
            .first()
        }

        # 持仓 2 个交易日，组级 10（不会触发），策略级 1 → 触发
        result = svc.daily.detect_time_stop_exits(
            session.id, local_positions, "2026-05-08", time_stop_days=10
        )
        assert "SHSE.600001" in result

    def test_strategy_override_longer_than_group_defers_exit(
        self, svc, make_session, _make_position
    ):
        """策略级 10 > 组级 3，且持仓 5 个交易日 → 不触发（策略级 10 覆盖组级 3）。"""
        session = make_session()
        _make_position(
            session=session,
            symbol="SHSE.600001",
            trigger_code="hidden_accumulation",  # meta=10
            entry_date="2026-05-06",
            qty=100,
        )
        from app.db.models import PaperPosition as _PP

        local_positions = {
            "SHSE.600001": svc.db.query(_PP)
            .filter_by(session_id=session.id, symbol="SHSE.600001")
            .first()
        }

        # 持仓 5 个交易日，组级 3（按组级会触发），策略级 10 覆盖 → 不触发
        result = svc.daily.detect_time_stop_exits(
            session.id, local_positions, "2026-05-13", time_stop_days=3
        )
        assert "SHSE.600001" not in result
        assert (
            svc.daily._last_time_stop_report["details"]["SHSE.600001"][
                "holding_trading_days"
            ]
            == 5
        )

    def test_group_zero_still_triggers_with_strategy_override(
        self, svc, make_session, _make_position
    ):
        """Phase B-15 关键分支：组级 time_stop=0，但策略级 >0 也应生效。

        旧行为：组级 0 直接 return 空 dict，策略级覆盖无法生效。
        新行为：只要有任一策略 meta.time_stop_days>0，仍继续评估。
        """
        session = make_session()
        _make_position(
            session=session,
            symbol="SHSE.600001",
            trigger_code="opening_auction_continuation",  # meta=1
            entry_date="2026-05-06",
            qty=100,
        )
        from app.db.models import PaperPosition as _PP

        local_positions = {
            "SHSE.600001": svc.db.query(_PP)
            .filter_by(session_id=session.id, symbol="SHSE.600001")
            .first()
        }

        # 组级 0；持仓 3 个交易日（05-07/05-08/05-11）；策略级 1 → 触发
        result = svc.daily.detect_time_stop_exits(
            session.id, local_positions, "2026-05-11", time_stop_days=0
        )
        assert "SHSE.600001" in result
        assert result["SHSE.600001"] == 3

    def test_group_zero_and_strategy_zero_skips_symbol(
        self, svc, make_session, _make_position
    ):
        """组级 0 且触发策略未标注（strategy_x 不存在） → 沿用组级 0，跳过。"""
        session = make_session()
        _make_position(
            session=session,
            symbol="SHSE.600001",
            trigger_code="__no_such_strategy__",  # 未注册
            entry_date="2026-05-01",
            qty=100,
        )
        from app.db.models import PaperPosition as _PP

        local_positions = {
            "SHSE.600001": svc.db.query(_PP)
            .filter_by(session_id=session.id, symbol="SHSE.600001")
            .first()
        }

        result = svc.daily.detect_time_stop_exits(
            session.id, local_positions, "2026-05-30", time_stop_days=0
        )
        # 组级 0 且此 symbol 的 trigger 没 meta 覆盖 → 跳过
        # 但需注意：has_any_strategy_override 仍为 True（其它策略有 meta.time_stop_days>0），
        # 因此进入函数体后：strategy_stop_days=0、time_stop_days=0 → effective=0 → 跳过。
        assert "SHSE.600001" not in result

    def test_mixed_positions_each_use_own_threshold(
        self, svc, make_session, _make_position
    ):
        """多个持仓，不同 trigger_code → 各按自己的 meta.time_stop_days 独立判定。"""
        session = make_session()
        # A：opening_auction_continuation meta=1，持仓 2 个交易日 → 触发
        _make_position(
            session=session,
            symbol="SHSE.600001",
            trigger_code="opening_auction_continuation",
            entry_date="2026-05-06",
            qty=100,
        )
        # B：hidden_accumulation meta=10，持仓 4 个交易日 → 不触发
        _make_position(
            session=session,
            symbol="SHSE.600002",
            trigger_code="hidden_accumulation",
            entry_date="2026-05-04",
            qty=100,
        )
        # C：announcement_event meta=5，持仓 9 个交易日 → 触发
        _make_position(
            session=session,
            symbol="SHSE.600003",
            trigger_code="announcement_event",
            entry_date="2026-04-27",
            qty=100,
        )

        from app.db.models import PaperPosition as _PP

        positions = svc.db.query(_PP).filter_by(session_id=session.id).all()
        local_positions = {p.symbol: p for p in positions}

        result = svc.daily.detect_time_stop_exits(
            session.id, local_positions, "2026-05-08", time_stop_days=0
        )
        assert "SHSE.600001" in result  # 2 >= 1
        assert "SHSE.600002" not in result  # 4 < 10
        assert "SHSE.600003" in result  # 9 >= 5

    def test_trigger_code_none_falls_back_to_group(
        self, svc, make_session, _make_position
    ):
        """历史 trade 未填 trigger_code → 沿用组级 time_stop_days。"""
        session = make_session()
        _make_position(
            session=session,
            symbol="SHSE.600001",
            trigger_code="",  # 未填
            entry_date="2026-05-06",
            qty=100,
        )
        from app.db.models import PaperPosition as _PP

        local_positions = {
            "SHSE.600001": svc.db.query(_PP)
            .filter_by(session_id=session.id, symbol="SHSE.600001")
            .first()
        }

        # 组级 2；持仓 3 个交易日（05-07/05-08/05-11）→ 按组级触发
        result = svc.daily.detect_time_stop_exits(
            session.id, local_positions, "2026-05-11", time_stop_days=2
        )
        assert "SHSE.600001" in result
        assert result["SHSE.600001"] == 3

    def test_empty_positions_returns_empty(self, svc):
        """空持仓输入应立即返回空 dict，无异常。"""
        assert svc.daily.detect_time_stop_exits(1, {}, "2026-05-05", 5) == {}

    def test_no_override_all_zero_exits_early(
        self, svc, make_session, _make_position, monkeypatch
    ):
        """如果 registry 中所有策略 meta.time_stop_days 都 = 0，且组级 = 0 → 直接 return 空 dict（保留旧 early-return 优化）。"""
        session = make_session()
        _make_position(
            session=session,
            symbol="SHSE.600001",
            trigger_code="opening_auction_continuation",
            entry_date="2026-05-01",
            qty=100,
        )
        from app.db.models import PaperPosition as _PP

        local_positions = {
            "SHSE.600001": svc.db.query(_PP)
            .filter_by(session_id=session.id, symbol="SHSE.600001")
            .first()
        }

        # Monkey-patch registry 使所有 meta.time_stop_days=0
        for meta in svc.registry.list_all():
            monkeypatch.setattr(meta, "time_stop_days", 0, raising=True)

        result = svc.daily.detect_time_stop_exits(
            session.id, local_positions, "2026-05-30", time_stop_days=0
        )
        # 组级 0 + 全部策略 0 → 快速 return 空
        assert result == {}


def test_broker_query_failure_is_not_confirmed_zero_sellable():
    """查询失败不得被压成 broker 确认无可售，也不得按本地数量放行。"""
    failed = broker_position_sell_inputs(None, query_ok=False)
    assert failed["broker_query_ok"] is False
    assert failed["broker_sellable_qty"] is None

    confirmed_absent = broker_position_sell_inputs(None, query_ok=True)
    assert confirmed_absent == {
        "broker_sellable_qty": 0,
        "broker_volume_today": 0,
        "broker_query_ok": True,
    }

    summary = summarize_sellable_quantity(
        [],
        1000,
        broker_sellable_qty=0,
        broker_volume_today=0,
        broker_query_ok=False,
    )
    assert summary["sellable_qty"] == 0
    assert summary["broker_sellable_qty"] is None
    assert summary["reason"] == "broker_query_failed"

    confirmed = summarize_sellable_quantity(
        [],
        1000,
        broker_sellable_qty=0,
        broker_volume_today=0,
        broker_query_ok=True,
    )
    assert confirmed["sellable_qty"] == 0
    assert confirmed["reason"] == "broker_no_sellable_qty"

    # None 且查询成功仍表示「不套 broker 上限」，不能被新参数改掉。
    local_only = summarize_sellable_quantity([], 1000, broker_sellable_qty=None)
    assert local_only["sellable_qty"] == 1000
    assert local_only["reason"] is None
