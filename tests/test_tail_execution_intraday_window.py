"""Phase B-12 测试：尾盘量价延续策略 14:50~14:55 盘中专属窗口。

覆盖 4 个层面：
1. StrategyMeta 注解（intraday_executable=True + intraday_windows + execute_in_daily_flow=False）；
2. Strategy.evaluate 的窗口 self-gate（now 缺失 / 窗口外 / 窗口内）；
3. paper_trading_intraday._is_strategy_open_dispatch_allowed 派发时窗口覆盖语义；
4. paper_trading_daily._step_load_strategies 跳过 execute_in_daily_flow=False 的策略。
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.domain.factors.base import FactorCache, FactorContext
from app.domain.strategies.base import (
    StrategyContext,
    StrategyResultStatus,
    StrategyStatus,
)
from app.domain.strategies.registry import get_registry
from app.services.paper_trading_intraday import _is_strategy_open_dispatch_allowed


_CST = ZoneInfo("Asia/Shanghai")


# ---------------------------------------------------------------------------
# 1. StrategyMeta 注解
# ---------------------------------------------------------------------------


def test_tail_execution_meta_is_intraday_windowed():
    reg = get_registry()
    meta = reg.get_meta("tail_execution_continuation")
    assert meta is not None
    assert meta.status == StrategyStatus.ENABLED
    assert meta.intraday_executable is True
    assert "minute_bars" in meta.intraday_required_lanes
    assert meta.intraday_windows == (("14:50", "14:55"),)
    # 确保 daily 流程明确跳过本策略，避免重复下单。
    assert meta.execute_in_daily_flow is False
    # holding_period 与 PRD T+1~T+5 对齐
    assert meta.holding_period == "2-5d"


# ---------------------------------------------------------------------------
# 2. Strategy.evaluate 窗口 self-gate
# ---------------------------------------------------------------------------


def _build_minute_bars_with_strong_tail() -> pd.DataFrame:
    """构造一份 9:30~14:55 的 5 分钟线，尾盘 30min 明显放量 + 价格高于 VWAP。

    目标：tail_volume_ratio 约 0.5 (>= 0.35)，dev_vwap > 0.005。
    """
    rows: list[dict[str, Any]] = []
    minutes_ladder = []
    # 9:30 -> 11:30 共 24 根 5min；
    h, m = 9, 35
    while (h, m) <= (11, 30):
        minutes_ladder.append(f"{h:02d}:{m:02d}")
        m += 5
        if m >= 60:
            h += 1
            m -= 60
    # 13:00 -> 14:55 共 23 根
    h, m = 13, 5
    while (h, m) <= (14, 55):
        minutes_ladder.append(f"{h:02d}:{m:02d}")
        m += 5
        if m >= 60:
            h += 1
            m -= 60

    date = "2026-05-08"
    for idx, hhmm in enumerate(minutes_ladder):
        # 上午低量稳价 10.0；下午 14:30 起放量并拉到 10.12（最后一根）
        hh, mm = hhmm.split(":")
        hh_i, mm_i = int(hh), int(mm)
        is_tail = (hh_i, mm_i) >= (14, 30)
        price = 10.0 if not is_tail else 10.0 + 0.015 * ((idx - len(minutes_ladder) + 6) + 1)
        volume = 1_000 if not is_tail else 8_000
        rows.append(
            {
                "datetime": f"{date} {hhmm}:00",
                "open": price - 0.01,
                "high": price + 0.01,
                "low": price - 0.02,
                "close": price,
                "volume": volume,
                "amount": price * volume,
            }
        )
    df = pd.DataFrame(rows)
    return df


def _build_daily_bars_with_prev_close(prev_close: float, today_open: float) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "trade_date": "2026-05-07",
                "open": prev_close - 0.1,
                "high": prev_close + 0.1,
                "low": prev_close - 0.2,
                "close": prev_close,
                "volume": 1_000_000,
            },
            {
                "trade_date": "2026-05-08",
                "open": today_open,
                "high": today_open + 0.15,
                "low": today_open - 0.1,
                "close": today_open + 0.05,
                "volume": 1_500_000,
            },
        ]
    )


def _make_ctx(
    *, now: datetime | None, minute_bars: pd.DataFrame | None = None
) -> StrategyContext:
    minute_bars = minute_bars if minute_bars is not None else _build_minute_bars_with_strong_tail()
    factor_ctx = FactorContext(
        symbol="600000",
        trade_date="2026-05-08",
        daily_bars=_build_daily_bars_with_prev_close(prev_close=10.0, today_open=10.0),
        minute_bars=minute_bars,
        now=now,
    )
    return StrategyContext(factor_ctx=factor_ctx, factor_cache=FactorCache(), params={})


def _get_tail_strategy():
    return get_registry().get_instance("tail_execution_continuation")


def test_tail_execution_returns_not_triggered_when_now_missing():
    """daily 路径（ctx.factor_ctx.now=None）meta 已强制跳过；策略被单测直接调用时也应 NOT_TRIGGERED。"""
    strategy = _get_tail_strategy()
    ctx = _make_ctx(now=None)
    result = strategy.evaluate(ctx, "600000")
    assert result.status == StrategyResultStatus.NOT_TRIGGERED
    assert "未提供挂钟时间" in (result.reason or "")


def test_tail_execution_returns_not_triggered_before_window():
    strategy = _get_tail_strategy()
    ctx = _make_ctx(now=datetime(2026, 5, 8, 14, 30, tzinfo=_CST))
    result = strategy.evaluate(ctx, "600000")
    assert result.status == StrategyResultStatus.NOT_TRIGGERED
    assert "盘中非目标窗口" in (result.reason or "")
    assert "14:30" in (result.reason or "")


def test_tail_execution_returns_not_triggered_after_window():
    strategy = _get_tail_strategy()
    ctx = _make_ctx(now=datetime(2026, 5, 8, 15, 0, tzinfo=_CST))
    result = strategy.evaluate(ctx, "600000")
    assert result.status == StrategyResultStatus.NOT_TRIGGERED
    assert "盘中非目标窗口" in (result.reason or "")


def test_tail_execution_triggers_in_window_with_strong_tail():
    strategy = _get_tail_strategy()
    ctx = _make_ctx(now=datetime(2026, 5, 8, 14, 52, tzinfo=_CST))
    result = strategy.evaluate(ctx, "600000")
    # 窗口内 + 尾盘放量 + 价高于 VWAP → 应触发
    assert result.status == StrategyResultStatus.TRIGGERED, result.reason
    assert result.score is not None and 0 < result.score <= 1.0
    assert result.detail.get("score_method") == "legacy_no_history"


def test_tail_execution_does_not_trigger_when_tail_volume_weak():
    """14:50 时 tail_volume_ratio < 0.35 + dev_vwap < 0.005 → NOT_TRIGGERED（窗口内但因子不足）。"""
    strategy = _get_tail_strategy()
    # 构造尾盘量不放大的分钟线：全程恒定小量 + 平价
    rows: list[dict[str, Any]] = []
    for idx, hhmm in enumerate(
        ["09:35", "09:40", "13:05", "14:00", "14:30", "14:45", "14:50"]
    ):
        rows.append(
            {
                "datetime": f"2026-05-08 {hhmm}:00",
                "open": 10.0,
                "high": 10.01,
                "low": 9.99,
                "close": 10.0,
                "volume": 1_000,
                "amount": 10_000.0,
            }
        )
    df = pd.DataFrame(rows)
    ctx = _make_ctx(now=datetime(2026, 5, 8, 14, 52, tzinfo=_CST), minute_bars=df)
    result = strategy.evaluate(ctx, "600000")
    assert result.status == StrategyResultStatus.NOT_TRIGGERED
    assert "条件未满足" in (result.reason or "")


# ---------------------------------------------------------------------------
# 3. dispatcher gate: _is_strategy_open_dispatch_allowed
# ---------------------------------------------------------------------------


class _FakeService:
    def __init__(self):
        self.registry = get_registry()


def _dt(h: int, m: int) -> datetime:
    return datetime(2026, 5, 8, h, m, tzinfo=_CST)


def test_dispatcher_tail_execution_within_window_allows_open():
    service = _FakeService()
    # group entry window 09:35-14:50 已过期，但 meta 14:50~14:55 覆盖
    assert _is_strategy_open_dispatch_allowed(
        service=service,
        trigger_code="tail_execution_continuation",
        now_cst=_dt(14, 52),
        in_group_entry_window=False,
    ) is True


def test_dispatcher_tail_execution_outside_window_blocks_open():
    service = _FakeService()
    # group 窗口允许但策略专属窗口不允许 → 以策略窗口为准
    assert _is_strategy_open_dispatch_allowed(
        service=service,
        trigger_code="tail_execution_continuation",
        now_cst=_dt(10, 0),
        in_group_entry_window=True,
    ) is False


def test_dispatcher_generic_strategy_falls_back_to_group_window():
    service = _FakeService()
    # 非 intraday_windows 策略（opening_auction_continuation）回退到 group 级 in_entry_window
    assert _is_strategy_open_dispatch_allowed(
        service=service,
        trigger_code="opening_auction_continuation",
        now_cst=_dt(10, 0),
        in_group_entry_window=True,
    ) is True
    assert _is_strategy_open_dispatch_allowed(
        service=service,
        trigger_code="opening_auction_continuation",
        now_cst=_dt(10, 0),
        in_group_entry_window=False,
    ) is False


def test_dispatcher_empty_trigger_code_falls_back_to_group_window():
    service = _FakeService()
    # trigger_code="" / 未知 code 时按 group 级窗口
    assert _is_strategy_open_dispatch_allowed(
        service=service,
        trigger_code="",
        now_cst=_dt(14, 52),
        in_group_entry_window=True,
    ) is True
    assert _is_strategy_open_dispatch_allowed(
        service=service,
        trigger_code="__unknown__",
        now_cst=_dt(14, 52),
        in_group_entry_window=False,
    ) is False


# ---------------------------------------------------------------------------
# 4. daily _step_load_strategies 跳过 execute_in_daily_flow=False
# ---------------------------------------------------------------------------


def test_daily_step_load_strategies_skips_tail_execution(in_memory_db):
    """daily 流程 _step_load_strategies 必须跳过 execute_in_daily_flow=False 的策略。"""
    from app.services.paper_trading_service import PaperTradingService

    service = PaperTradingService(in_memory_db)
    daily = service.daily
    members = [
        SimpleNamespace(
            strategy_code="tail_execution_continuation",
            weight=1.0,
            params_override=None,
            enabled=True,
        ),
        SimpleNamespace(
            strategy_code="opening_auction_continuation",
            weight=1.0,
            params_override=None,
            enabled=True,
        ),
    ]
    strategies, weights, params = daily._step_load_strategies(members, group_id=1)
    assert "tail_execution_continuation" not in strategies
    assert "opening_auction_continuation" in strategies
    # weights/params 字典保留全部 member 键（与原实现一致，只是策略实例被剖除）。
    assert "tail_execution_continuation" in weights
    assert "tail_execution_continuation" in params
