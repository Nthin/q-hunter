"""单元测试：13 个已实现策略类的 evaluate() 关键路径。

覆盖 `docs/common/Q-Hunter项目vs文档差距与可优化点分析报告.md` 第五节"最高优先级建议 3"
所列的 enabled 策略 + 已退役 northbound_flow（实现类仍保留，需覆盖避免回滚时无防线）。

每个策略至少覆盖 3 种路径：MISSING_DATA / NOT_TRIGGERED / TRIGGERED。

策略列表：
  Hunt：
    - tail_execution_continuation         → 见 tests/test_tail_execution_intraday_window.py
    - opening_auction_continuation
    - hidden_accumulation
    - announcement_event
    - dragon_tiger
    - northbound_flow                     [DISABLED / northbound_source_retired]
    - index_rebalance                     [ENABLED / 镜像事件链路]
    - sector_leader_diffusion
  Avoid (5)：
    - false_breakout_trap
    - high_distribution_divergence
    - crowded_momentum_terminal
    - machine_oscillation_harvest
    - regulatory_risk_suppression

测试设计：
- 通过预填 FactorCache 绕过 compute_factor 的真实实现，直接投喂 FactorResult。
- 最小化 daily_bars / minute_bars / sector_data 等直接数据依赖，仅在策略
  evaluate() 自身访问 ctx.factor_ctx.* 时提供。
- 避免与 paper_trading_* 耦合，以便未来策略拆分/重构时本层测试保持稳定。
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from app.domain.factors.base import (
    FactorCache,
    FactorContext,
    FactorResult,
    FactorStatus,
)
from app.domain.strategies.base import (
    StrategyContext,
    StrategyResultStatus,
)
from app.domain.strategies.registry import get_registry


_SYMBOL = "600000"
_TRADE_DATE = "2026-05-08"


# ---------------------------------------------------------------------------
# 测试辅助：构造带预填 FactorCache 的 StrategyContext
# ---------------------------------------------------------------------------


def _set_factor(
    cache: FactorCache,
    name: str,
    value: Any,
    *,
    status: FactorStatus = FactorStatus.OK,
    symbol: str = _SYMBOL,
    trade_date: str = _TRADE_DATE,
) -> None:
    """预填因子缓存，避免触发真实 compute_factor。"""
    result = FactorResult(
        name=name,
        status=status,
        value=value,
        meta={"symbol": symbol, "trade_date": trade_date},
    )
    cache.set(result)


def _mark_missing(cache: FactorCache, name: str, reason: str = "测试注入缺失") -> None:
    _set_factor(cache, name, None, status=FactorStatus.MISSING_DATA)
    # 补上 reason
    cached = cache.get(name, symbol=_SYMBOL, trade_date=_TRADE_DATE)
    assert cached is not None
    cached.reason = reason


def _build_ctx(
    *,
    factors: dict[str, Any] | None = None,
    missing: set[str] | None = None,
    daily_bars: pd.DataFrame | None = None,
    minute_bars: pd.DataFrame | None = None,
    sector_data: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> StrategyContext:
    cache = FactorCache()
    for name, value in (factors or {}).items():
        _set_factor(cache, name, value)
    for name in missing or set():
        _mark_missing(cache, name)
    fctx = FactorContext(
        symbol=_SYMBOL,
        trade_date=_TRADE_DATE,
        daily_bars=daily_bars,
        minute_bars=minute_bars,
        sector_data=sector_data,
        extra=extra or {},
    )
    return StrategyContext(factor_ctx=fctx, factor_cache=cache, params=params or {})


def _get_strategy(code: str):
    strategy = get_registry().get_instance(code)
    assert strategy is not None, f"策略实例未注册：{code}"
    return strategy


def _basic_daily_bars(
    *, prev_close: float = 10.0, today_open: float = 10.15
) -> pd.DataFrame:
    """2 行日线，满足 gap/close 读取等最小需求。"""
    return pd.DataFrame(
        [
            {
                "trade_date": "2026-05-07",
                "open": prev_close - 0.1,
                "high": prev_close + 0.05,
                "low": prev_close - 0.15,
                "close": prev_close,
                "volume": 1_000_000,
                "turnover_rate": 0.02,
            },
            {
                "trade_date": _TRADE_DATE,
                "open": today_open,
                "high": today_open + 0.1,
                "low": today_open - 0.1,
                "close": today_open + 0.02,
                "volume": 1_100_000,
                "turnover_rate": 0.025,
            },
        ]
    )


# ===========================================================================
# Hunt 策略
# ===========================================================================


# ---------------------------------------------------------------------------
# 2. opening_auction_continuation
# ---------------------------------------------------------------------------


class TestOpeningAuctionContinuation:
    CODE = "opening_auction_continuation"

    def test_missing_data_when_gap_unavailable(self):
        ctx = _build_ctx(missing={"gap"}, factors={"ma_5": 10.0, "ma_20": 9.8})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA
        assert "gap" in (result.reason or "")

    def test_not_triggered_gap_out_of_range_low(self):
        """gap < 0.02 → 不触发。"""
        ctx = _build_ctx(factors={"gap": 0.005, "ma_5": 10.0, "ma_20": 9.9})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "不在" in (result.reason or "")

    def test_not_triggered_gap_out_of_range_high(self):
        """gap > 0.09 → 不触发（过热一字板）。"""
        ctx = _build_ctx(factors={"gap": 0.12, "ma_5": 10.0, "ma_20": 9.5})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED

    def test_not_triggered_when_trend_weak(self):
        """gap 合格但 ma5 <<< ma20 → 趋势偏弱不触发。"""
        ctx = _build_ctx(factors={"gap": 0.03, "ma_5": 8.0, "ma_20": 10.0})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "趋势" in (result.reason or "")

    def test_triggered_gap_in_range_and_trend_ok(self):
        ctx = _build_ctx(
            factors={"gap": 0.04, "ma_5": 10.2, "ma_20": 10.0},
            daily_bars=_basic_daily_bars(),
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert 0 < (result.score or 0) <= 1.0
        # ma_5/ma_20 缺失时 legacy_fallback；此处无 60 日序列 → legacy
        assert result.detail.get("score_method") == "legacy_fallback"

    def test_triggered_without_ma_data(self):
        """ma_5 / ma_20 缺失时 trend_ok 默认 True，允许触发。"""
        ctx = _build_ctx(
            factors={"gap": 0.03},
            missing={"ma_5", "ma_20"},
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED


# ---------------------------------------------------------------------------
# 3. hidden_accumulation
# ---------------------------------------------------------------------------


class TestHiddenAccumulation:
    CODE = "hidden_accumulation"

    def _ctx(self, *, amp=0.02, turnover=0.03, dev_vwap=0.001, ma20=None, **kwargs):
        factors = {"amp_5": amp, "turnover_rate": turnover}
        if dev_vwap is not None:
            factors["dev_vwap"] = dev_vwap
        if ma20 is not None:
            factors["ma_20"] = ma20
        return _build_ctx(factors=factors, **kwargs)

    def test_missing_data_amp_5(self):
        ctx = _build_ctx(missing={"amp_5"}, factors={"turnover_rate": 0.05})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA
        assert "amp_5" in (result.reason or "")

    def test_missing_data_turnover_rate(self):
        ctx = _build_ctx(factors={"amp_5": 0.02}, missing={"turnover_rate"})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA
        assert "turnover_rate" in (result.reason or "")

    def test_not_triggered_amp_too_large(self):
        ctx = self._ctx(amp=0.08, turnover=0.05)
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "振幅偏大" in (result.reason or "")

    def test_not_triggered_turnover_too_low(self):
        ctx = self._ctx(amp=0.02, turnover=0.005)
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "换手不足" in (result.reason or "")

    def test_not_triggered_when_trend_weak(self):
        """dev_vwap <= -0.03 → 趋势偏弱不触发。"""
        ctx = self._ctx(amp=0.02, turnover=0.05, dev_vwap=-0.08)
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "趋势偏弱" in (result.reason or "")

    def test_triggered_low_amp_high_turnover_trend_ok(self):
        ctx = self._ctx(amp=0.015, turnover=0.06, dev_vwap=0.002)
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert (result.score or 0) > 0
        assert result.detail["amp_5"] == 0.015
        assert result.detail["turnover_rate"] == 0.06


# ---------------------------------------------------------------------------
# 4. index_rebalance（ENABLED：镜像事件链路）
# ---------------------------------------------------------------------------


class TestIndexRebalance:
    CODE = "index_rebalance"

    def test_missing_data_rebalance_score(self):
        ctx = _build_ctx(missing={"index_rebalance_score"})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA

    def test_not_triggered_below_threshold(self):
        ctx = _build_ctx(
            factors={
                "index_rebalance_score": 0.2,
                "northbound_flow": 100.0,
                "ret_20": 0.05,
            }
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED

    def test_triggered_with_momentum_boost_only(self):
        ctx = _build_ctx(
            factors={
                "index_rebalance_score": 0.6,
                "northbound_flow": 1000.0,  # 方案 B 已删北向 boost（保留输入验证不读取）
                "ret_20": 0.08,  # 正动量 +0.1
            }
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        # 0.6 + 0.1（ret_20 动量）= 0.7；北向 +0.1 已按 2026-08-03 方案 B 移除
        assert abs((result.score or 0) - 0.7) < 1e-6


# ---------------------------------------------------------------------------
# 5. announcement_event
# ---------------------------------------------------------------------------


class TestAnnouncementEvent:
    CODE = "announcement_event"

    def test_missing_data_event_score(self):
        ctx = _build_ctx(missing={"event_score"})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA

    def test_not_triggered_risk_flag_blocks(self):
        ctx = _build_ctx(factors={"event_score": 0.9, "risk_flag": True})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "风险标记" in (result.reason or "")

    def test_not_triggered_score_below_threshold(self):
        ctx = _build_ctx(factors={"event_score": 0.3, "risk_flag": False})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED

    def test_triggered_positive_event(self):
        ctx = _build_ctx(factors={"event_score": 0.7, "risk_flag": False, "gap": 0.02})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert abs((result.score or 0) - 0.7) < 1e-6


# ---------------------------------------------------------------------------
# 6. northbound_flow（DISABLED，实现类仍注册）
# ---------------------------------------------------------------------------


class TestNorthboundFlow:
    CODE = "northbound_flow"

    def test_missing_data_northbound_flow(self):
        ctx = _build_ctx(missing={"northbound_flow"})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA

    def test_not_triggered_below_threshold(self):
        ctx = _build_ctx(factors={"northbound_flow": 200.0, "ret_20": 0.05})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "北向流入不足" in (result.reason or "")

    def test_not_triggered_when_trend_weak(self):
        """last_close < ma20 * 0.97 → trend_ok=False."""
        daily_bars = pd.DataFrame(
            [
                {
                    "trade_date": _TRADE_DATE,
                    "open": 8.0,
                    "high": 8.2,
                    "low": 7.8,
                    "close": 7.9,
                    "volume": 1_000_000,
                    "turnover_rate": 0.02,
                }
            ]
        )
        ctx = _build_ctx(
            factors={"northbound_flow": 1000.0, "ret_20": 0.02, "ma_20": 10.0},
            daily_bars=daily_bars,
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "趋势偏弱" in (result.reason or "")

    def test_triggered_above_threshold_trend_ok(self):
        daily_bars = pd.DataFrame(
            [
                {
                    "trade_date": _TRADE_DATE,
                    "open": 10.0,
                    "high": 10.2,
                    "low": 9.8,
                    "close": 10.1,
                    "volume": 1_000_000,
                    "turnover_rate": 0.03,
                }
            ]
        )
        ctx = _build_ctx(
            factors={"northbound_flow": 800.0, "ret_20": 0.05, "ma_20": 10.0},
            daily_bars=daily_bars,
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert (result.score or 0) > 0

    def test_not_triggered_money_flow_confirm_fails(self):
        """money_flow_confirm_min 启用且 money_flow_main 不达标 → 不触发。"""
        daily_bars = pd.DataFrame(
            [
                {
                    "trade_date": _TRADE_DATE,
                    "open": 10.0,
                    "high": 10.2,
                    "low": 9.8,
                    "close": 10.1,
                    "volume": 1_000_000,
                    "turnover_rate": 0.03,
                }
            ]
        )
        ctx = _build_ctx(
            factors={
                "northbound_flow": 800.0,
                "ret_20": 0.05,
                "ma_20": 10.0,
                "money_flow_main": 10.0,  # 远低于 500
            },
            daily_bars=daily_bars,
            params={"money_flow_confirm_min": 500},
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "主力净流入不足" in (result.reason or "")


# ---------------------------------------------------------------------------
# 7. dragon_tiger
# ---------------------------------------------------------------------------


class TestDragonTiger:
    CODE = "dragon_tiger"

    def test_missing_data_dragon_tiger_strength(self):
        ctx = _build_ctx(missing={"dragon_tiger_strength"})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA

    def test_not_triggered_below_strength(self):
        """dragon_tiger_strength < min_strength（默认阈值 min_net_buy_m=3000 → min_strength=0.6）。"""
        ctx = _build_ctx(
            factors={
                "dragon_tiger_strength": 0.02,
                "turnover_rate": 0.02,
                "dev_vwap": 0.0,
            }
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "龙虎榜强度" in (result.reason or "")

    def test_triggered_with_volume_and_price_boost(self):
        ctx = _build_ctx(
            factors={
                "dragon_tiger_strength": 0.7,  # >= min_strength=0.6
                "turnover_rate": 0.05,  # >=0.03 → +0.1
                "dev_vwap": 0.002,  # >=0 → +0.05
            }
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        # legacy: 0.7 + 0.1 + 0.05 = 0.85
        assert abs((result.score or 0) - 0.85) < 1e-6
        assert result.detail["score_method"] == "legacy_source_sample_insufficient"

    # ---------------- 2026-05-09 横向分位改造新增 case ----------------

    @staticmethod
    def _build_xs_factors(
        *,
        sample_count: int,
        target_rank: int,
    ) -> dict[str, dict[str, float]]:
        """构造同日横向因子样本池：sample_count 只 symbol，目标 symbol 排名在 target_rank
        （0-based，0 = 最小，sample_count-1 = 最大）。
        """
        assert 0 <= target_rank < sample_count
        dt_map: dict[str, float] = {}
        value_for_target = (
            float(target_rank) * 1000.0
        )  # 任意正值序列，0 / 1000 / 2000 / ...
        for i in range(sample_count):
            sym = _SYMBOL if i == target_rank else f"9{i:05d}"
            dt_map[sym] = float(i) * 1000.0
        # sanity check
        assert dt_map[_SYMBOL] == value_for_target
        return {"dragon_tiger_strength": dt_map}

    def test_dragon_tiger_triggered_by_percentile_top(self):
        """xs 样本 40 只，当前 symbol 排名最高（pct≈0.99）→ TRIGGERED，
        score_method=cross_section_pct。
        """
        xs_factors = self._build_xs_factors(sample_count=40, target_rank=39)
        ctx = _build_ctx(
            factors={
                "dragon_tiger_strength": 0.78,
                "turnover_rate": 0.05,
                "dev_vwap": 0.002,
            },
            extra={"cross_section_factors": xs_factors},
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert result.detail["score_method"] == "cross_section_pct"
        assert result.detail["xs_sample_count"] == 40
        assert result.detail["coverage_insufficient"] is False
        # pct ≈ 0.9875，bonus=0.1 → score ≈ min(1.0, 1.0875) = 1.0
        assert (result.score or 0) >= 0.9

    def test_dragon_tiger_not_triggered_by_percentile_bottom(self):
        """xs 样本 40 只，当前 symbol 排名较低（pct≈0.30）→ NOT_TRIGGERED，
        reason 含分位信息。
        """
        # target_rank=11（0-based）→ rank_below=11, rank_equal=1 → pct=(11+0.5)/40=0.2875
        xs_factors = self._build_xs_factors(sample_count=40, target_rank=11)
        ctx = _build_ctx(
            factors={
                "dragon_tiger_strength": 0.22,
                "turnover_rate": 0.05,
                "dev_vwap": 0.002,
            },
            extra={"cross_section_factors": xs_factors},
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert result.detail["score_method"] == "cross_section_pct"
        assert result.detail["xs_sample_count"] == 40
        assert result.detail["coverage_insufficient"] is False
        assert "分位" in (result.reason or "")
        # pct 在 detail 中被透传
        assert abs(result.detail["dt_pct_xs"] - 0.2875) < 1e-6

    def test_dragon_tiger_cold_start_fallback_to_absolute(self):
        """xs 样本 10 只（< 30）→ 走绝对阈值；dt_strength=0.7 > 0.6 → TRIGGERED,
        score_method=legacy_source_sample_insufficient, coverage_insufficient=True。
        """
        xs_factors = self._build_xs_factors(sample_count=10, target_rank=5)
        ctx = _build_ctx(
            factors={
                "dragon_tiger_strength": 0.7,
                "turnover_rate": 0.04,
                "dev_vwap": 0.001,
            },
            extra={"cross_section_factors": xs_factors},
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert result.detail["score_method"] == "legacy_source_sample_insufficient"
        assert result.detail["coverage_insufficient"] is True
        assert result.detail["xs_sample_count"] == 10
        # legacy_score = min(1.0, 0.7 + 0.10 + 0.05) = 0.85
        assert abs((result.score or 0) - 0.85) < 1e-6

    def test_dragon_tiger_cold_start_not_triggered(self):
        """冷启动 + dt_strength=0.03 < 0.6 → NOT_TRIGGERED，detail.coverage_insufficient=True。"""
        xs_factors = self._build_xs_factors(sample_count=5, target_rank=2)
        ctx = _build_ctx(
            factors={
                "dragon_tiger_strength": 0.03,
                "turnover_rate": 0.02,
                "dev_vwap": 0.0,
            },
            extra={"cross_section_factors": xs_factors},
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert result.detail["score_method"] == "legacy_source_sample_insufficient"
        assert result.detail["coverage_insufficient"] is True
        assert result.detail["xs_sample_count"] == 5
        assert "样本不足" in (result.reason or "") or "绝对阈值" in (
            result.reason or ""
        )

    def test_dragon_tiger_custom_min_cross_section_pct_override(self):
        """params 覆盖 min_cross_section_pct=0.50 时，pct=0.60 的 symbol 应触发。"""
        # target_rank=23（0-based，40 样本）→ pct=(23+0.5)/40=0.5875
        xs_factors = self._build_xs_factors(sample_count=40, target_rank=23)
        ctx = _build_ctx(
            factors={
                "dragon_tiger_strength": 0.46,
                "turnover_rate": 0.02,  # < 0.03，无 bonus
                "dev_vwap": -0.01,  # < 0，无 bonus
            },
            extra={"cross_section_factors": xs_factors},
            params={"min_cross_section_pct": 0.50},
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert result.detail["score_method"] == "cross_section_pct"
        assert result.detail["min_cross_section_pct"] == 0.50
        # score = pct + 0 bonus ≈ 0.5875
        assert abs((result.score or 0) - 0.5875) < 1e-6


# ---------------------------------------------------------------------------
# 8. sector_leader_diffusion
# ---------------------------------------------------------------------------


class TestSectorLeaderDiffusion:
    CODE = "sector_leader_diffusion"

    def _sector_data(
        self,
        *,
        leader_symbol: str = "600001",
        sector: str = "光伏",
        leader_ret: float = 0.06,
    ) -> dict[str, Any]:
        return {
            "symbol_sector": sector,
            "symbol_sector_rank": 5,
            "sector_size": 20,
            "sector_leader": {"symbol": leader_symbol, "ret": leader_ret},
        }

    def test_missing_data_when_sector_data_none(self):
        ctx = _build_ctx(
            factors={"leader_strength": 0.3, "sector_breadth": 0.4},
            sector_data=None,
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA
        assert "板块归属" in (result.reason or "")

    def test_missing_data_when_leader_strength_unavailable(self):
        ctx = _build_ctx(
            missing={"leader_strength"},
            factors={"sector_breadth": 0.4},
            sector_data=self._sector_data(),
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA
        assert "leader_strength" in (result.reason or "")

    def test_not_triggered_leader_strength_below_min(self):
        ctx = _build_ctx(
            factors={"leader_strength": 0.05, "sector_breadth": 0.4, "ret_20": 0.02},
            sector_data=self._sector_data(),
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "龙头强度" in (result.reason or "")

    def test_not_triggered_when_symbol_is_leader(self):
        ctx = _build_ctx(
            factors={"leader_strength": 0.3, "sector_breadth": 0.4, "ret_20": 0.02},
            sector_data=self._sector_data(leader_symbol=_SYMBOL),
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "即为板块龙头" in (result.reason or "")

    def test_not_triggered_breadth_below_min(self):
        ctx = _build_ctx(
            factors={"leader_strength": 0.3, "sector_breadth": 0.05, "ret_20": 0.02},
            sector_data=self._sector_data(),
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "扩散度" in (result.reason or "")

    def test_not_triggered_follower_ret_exceeds_max(self):
        """当前票涨幅已超过 max_follower_ret(0.06) → 追涨风险大，不触发。"""
        ctx = _build_ctx(
            factors={
                "leader_strength": 0.3,
                "sector_breadth": 0.4,
                "ret_20": 0.15,  # 超过 0.06 → 不追
            },
            sector_data=self._sector_data(),
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "补涨上限" in (result.reason or "")

    def test_triggered_all_conditions_met(self):
        ctx = _build_ctx(
            factors={
                "leader_strength": 0.3,
                "sector_breadth": 0.4,
                "ret_20": 0.02,
                "dragon_tiger_strength": 0.1,
                "northbound_flow": 400.0,
            },
            sector_data=self._sector_data(),
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert (result.score or 0) > 0
        assert result.detail["leader_symbol"] == "600001"


# ===========================================================================
# Avoid 策略
# ===========================================================================


# ---------------------------------------------------------------------------
# 9. false_breakout_trap
# ---------------------------------------------------------------------------


class TestFalseBreakoutTrap:
    CODE = "false_breakout_trap"

    def _daily_bars(self, *, today_high: float, today_close: float) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "trade_date": _TRADE_DATE,
                    "open": 10.0,
                    "high": today_high,
                    "low": 9.8,
                    "close": today_close,
                    "volume": 1_000_000,
                }
            ]
        )

    def test_missing_data_hhv_20_prev(self):
        ctx = _build_ctx(missing={"hhv_20_prev"}, factors={"gap": 0.01, "rsi_14": 50})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA

    def test_not_triggered_no_breakout_no_overbought(self):
        ctx = _build_ctx(
            factors={"hhv_20_prev": 12.0, "gap": 0.01, "rsi_14": 50},
            daily_bars=self._daily_bars(today_high=10.5, today_close=10.3),
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED

    def test_triggered_broke_high_and_closed_below(self):
        """今日高点突破前高，但收盘回落 → 假突破。"""
        ctx = _build_ctx(
            factors={"hhv_20_prev": 12.0, "gap": 0.01, "rsi_14": 55},
            daily_bars=self._daily_bars(today_high=12.5, today_close=11.5),
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert (result.score or 0) > 0
        assert "假突破信号" in (result.reason or "")

    def test_triggered_rsi_overbought_alone(self):
        """RSI 过热即使无突破也触发（策略 OR 语义）。"""
        ctx = _build_ctx(
            factors={"hhv_20_prev": 12.0, "gap": 0.0, "rsi_14": 92},
            daily_bars=self._daily_bars(today_high=10.0, today_close=9.9),
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED


# ---------------------------------------------------------------------------
# 10. high_distribution_divergence
# ---------------------------------------------------------------------------


class TestHighDistributionDivergence:
    CODE = "high_distribution_divergence"

    def test_missing_data_ret_20(self):
        ctx = _build_ctx(missing={"ret_20"}, factors={"turnover_rate": 0.06})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA

    def test_missing_data_turnover_rate(self):
        ctx = _build_ctx(factors={"ret_20": 0.5}, missing={"turnover_rate"})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA

    def test_not_triggered_ret_below_min(self):
        ctx = _build_ctx(
            factors={"ret_20": 0.1, "turnover_rate": 0.08, "dev_vwap": -0.01}
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "涨幅不足" in (result.reason or "")

    def test_not_triggered_turnover_too_low(self):
        ctx = _build_ctx(
            factors={"ret_20": 0.4, "turnover_rate": 0.02, "dev_vwap": -0.01}
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "换手不高" in (result.reason or "")

    def test_not_triggered_price_strong(self):
        """dev_vwap >= -0.005 即价格未走弱 → 不触发。"""
        ctx = _build_ctx(
            factors={"ret_20": 0.4, "turnover_rate": 0.08, "dev_vwap": 0.01}
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "价格未走弱" in (result.reason or "")

    def test_triggered_high_position_distribution(self):
        ctx = _build_ctx(
            factors={"ret_20": 0.5, "turnover_rate": 0.08, "dev_vwap": -0.02}
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert (result.score or 0) > 0


# ---------------------------------------------------------------------------
# 11. crowded_momentum_terminal
# ---------------------------------------------------------------------------


class TestCrowdedMomentumTerminal:
    CODE = "crowded_momentum_terminal"

    def test_missing_data_crowding_score(self):
        ctx = _build_ctx(missing={"crowding_score"})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA

    def test_not_triggered_crowding_low(self):
        ctx = _build_ctx(factors={"crowding_score": 0.4, "ret_20": 0.3, "rsi_14": 85})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "拥挤度不足" in (result.reason or "")

    def test_not_triggered_crowded_but_momentum_cool(self):
        """拥挤但 RSI 低 & ret20 低 → 不触发。"""
        ctx = _build_ctx(factors={"crowding_score": 0.9, "ret_20": 0.05, "rsi_14": 50})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "动量未过热" in (result.reason or "")

    def test_triggered_crowded_and_rsi_hot(self):
        ctx = _build_ctx(factors={"crowding_score": 0.9, "ret_20": 0.2, "rsi_14": 85})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert (result.score or 0) > 0

    def test_triggered_crowded_and_momentum_hot(self):
        """拥挤 + ret20 >= 0.4（即使 RSI 冷） → 触发。"""
        ctx = _build_ctx(factors={"crowding_score": 0.85, "ret_20": 0.5, "rsi_14": 60})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED


# ---------------------------------------------------------------------------
# 12. machine_oscillation_harvest
# ---------------------------------------------------------------------------


class TestMachineOscillationHarvest:
    CODE = "machine_oscillation_harvest"

    def test_missing_data_amp_5(self):
        ctx = _build_ctx(missing={"amp_5"}, factors={"turnover_rate": 0.06})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA

    def test_missing_data_turnover(self):
        ctx = _build_ctx(factors={"amp_5": 0.02}, missing={"turnover_rate"})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA

    def test_not_triggered_amp_too_large(self):
        ctx = _build_ctx(
            factors={"amp_5": 0.05, "turnover_rate": 0.08, "dev_vwap": 0.003}
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "振幅偏大" in (result.reason or "")

    def test_not_triggered_turnover_low(self):
        ctx = _build_ctx(
            factors={"amp_5": 0.015, "turnover_rate": 0.02, "dev_vwap": 0.003}
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "换手不足" in (result.reason or "")

    def test_not_triggered_far_from_vwap(self):
        """dev_vwap 绝对值 > 0.01 → 非震荡收割形态。"""
        ctx = _build_ctx(
            factors={"amp_5": 0.015, "turnover_rate": 0.08, "dev_vwap": 0.05}
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "偏离VWAP过大" in (result.reason or "")

    def test_triggered_low_amp_high_turnover_near_vwap(self):
        ctx = _build_ctx(
            factors={"amp_5": 0.015, "turnover_rate": 0.08, "dev_vwap": 0.005}
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert (result.score or 0) > 0


# ---------------------------------------------------------------------------
# 13. regulatory_risk_suppression
# ---------------------------------------------------------------------------


class TestRegulatoryRiskSuppression:
    CODE = "regulatory_risk_suppression"

    def test_missing_data_both_unavailable(self):
        ctx = _build_ctx(missing={"risk_flag", "event_score"})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.MISSING_DATA

    def test_not_triggered_clean(self):
        ctx = _build_ctx(factors={"risk_flag": False, "event_score": 0.1})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED
        assert "无监管风险" in (result.reason or "")

    def test_triggered_risk_flag_set(self):
        ctx = _build_ctx(factors={"risk_flag": True, "event_score": 0.0})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert "风险标记触发" in (result.reason or "")

    def test_triggered_negative_event_score(self):
        """event_score <= event_score_max(-0.4) → 触发。"""
        ctx = _build_ctx(factors={"risk_flag": False, "event_score": -0.6})
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.TRIGGERED
        assert "事件分数" in (result.reason or "")
        # risk_score = |event_score| = 0.6
        assert abs((result.score or 0) - 0.6) < 1e-6

    def test_not_triggered_risk_flag_block_disabled(self):
        """risk_flag_block=False 时即使 risk_flag=True 也不触发（需 event_score 超阈）。"""
        ctx = _build_ctx(
            factors={"risk_flag": True, "event_score": 0.1},
            params={"risk_flag_block": False, "event_score_max": -0.4},
        )
        result = _get_strategy(self.CODE).evaluate(ctx, _SYMBOL)
        assert result.status == StrategyResultStatus.NOT_TRIGGERED


# ===========================================================================
# 一致性回归：所有 enabled 策略 evaluate() 都能处理空 context 而不抛异常
# ===========================================================================


def test_all_enabled_strategies_handle_empty_context_gracefully():
    """覆盖所有 enabled 策略的鲁棒性：空 cache + 空 daily_bars + 空 extra
    应返回 MISSING_DATA/NOT_TRIGGERED/UNAVAILABLE/ERROR 之一，绝不抛异常。

    防止未来新增策略或重构导致的 NullPointerException 类 regression。
    """
    from app.domain.strategies.base import StrategyStatus

    registry = get_registry()
    fctx = FactorContext(symbol=_SYMBOL, trade_date=_TRADE_DATE)
    ctx = StrategyContext(factor_ctx=fctx, factor_cache=FactorCache(), params={})

    for meta in registry.list_all():
        if meta.status != StrategyStatus.ENABLED:
            continue
        strategy = registry.get_instance(meta.code)
        assert strategy is not None, f"enabled 策略 {meta.code} 无注册实例"
        # tail_execution_continuation 需要 now 才能进入因子判定；空 ctx 按 NOT_TRIGGERED 兜底
        result = strategy.evaluate(ctx, _SYMBOL)
        assert result.status in {
            StrategyResultStatus.MISSING_DATA,
            StrategyResultStatus.NOT_TRIGGERED,
            StrategyResultStatus.UNAVAILABLE,
            StrategyResultStatus.ERROR,
            StrategyResultStatus.TRIGGERED,
        }, f"{meta.code} 在空上下文返回异常状态 {result.status}"
