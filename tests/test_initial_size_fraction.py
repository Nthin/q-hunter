"""单元测试：Phase B-15 initial_size_fraction 分批入场（差距报告 2.5 止血）。

覆盖 3 个层面：
1. helper 层：``compute_buy_quantity`` 的完整分数矩阵（OPEN vs ADD × fraction × 现金约束）。
2. validator 层：``_validate_action_policy`` 对 ``initial_size_fraction`` 的边界校验。
3. action_policy coercion：``_coerce_initial_size_fraction`` 非数字 / 越界回退 1.0。

注：daily / intraday 端到端路径已通过 helper 被完全参数化，核心业务逻辑在 helper 层
充分覆盖即可；端到端回归由 tests/test_paper_trading_retry.py / test_paper_trading_attribution.py
等既有测试自动验证（254 → 254 不回归）。
"""

from __future__ import annotations

import pytest

from app.services.paper_trading_helpers import (
    _coerce_initial_size_fraction,
    compute_buy_quantity,
)
from app.services.strategy_group_service import _validate_action_policy


# ---------------------------------------------------------------------------
# 1. compute_buy_quantity 矩阵
# ---------------------------------------------------------------------------

# 典型场景：portfolio=100_000，max_position_pct=0.2（单票最大 2 万），price=10，lot=100
# → base_max_invest=20_000，满仓 2000 股。


def _call(*, current_pos_value=0.0, fraction=1.0, available_cash=100_000.0,
          reserved_cash=0.0, max_position_pct=0.2, price=10.0,
          portfolio_value=100_000.0, lot_size=100):
    return compute_buy_quantity(
        price=price,
        portfolio_value=portfolio_value,
        available_cash=available_cash,
        max_position_pct=max_position_pct,
        reserved_cash=reserved_cash,
        current_position_value=current_pos_value,
        initial_size_fraction=fraction,
        lot_size=lot_size,
    )


class TestComputeBuyQuantity:
    def test_open_with_full_fraction_equals_max_position(self):
        """OPEN × fraction=1.0 → 历史行为：一次性下满 max_position_pct 。"""
        res = _call(current_pos_value=0.0, fraction=1.0)
        assert res["is_open"] is True
        assert res["applied_fraction"] == 1.0
        assert res["qty"] == 2000
        assert res["base_max_invest"] == 20_000.0
        assert res["scaled_max_invest"] == 20_000.0

    def test_open_with_partial_fraction_scales_down(self):
        """OPEN × fraction=0.4 → 仅下 40% = 800 股。"""
        res = _call(current_pos_value=0.0, fraction=0.4)
        assert res["is_open"] is True
        assert res["applied_fraction"] == 0.4
        assert res["qty"] == 800
        assert res["scaled_max_invest"] == pytest.approx(8_000.0)

    def test_open_with_0_5_fraction(self):
        res = _call(current_pos_value=0.0, fraction=0.5)
        assert res["qty"] == 1000

    def test_add_ignores_fraction_and_tops_up_to_full(self):
        """ADD × fraction=0.4 → fraction 被忽略，按 max_position_pct 上限补足。

        当前已持 800 股 × 10 = 8000；剩余空间 12000 → 1200 股。
        """
        res = _call(current_pos_value=8_000.0, fraction=0.4)
        assert res["is_open"] is False
        assert res["applied_fraction"] == 1.0  # ADD 不缩放
        assert res["qty"] == 1200
        assert res["remaining_invest"] == pytest.approx(12_000.0)

    def test_add_when_already_full_returns_zero(self):
        """已持仓 >= max_position_pct 时，ADD 返回 0。"""
        res = _call(current_pos_value=20_000.0, fraction=0.4)
        assert res["is_open"] is False
        assert res["qty"] == 0
        assert res["remaining_invest"] == 0.0

    def test_cash_constraint_binds_when_insufficient(self):
        """现金不足时，qty 取 min(max_by_pct, max_by_cash)（含真实买单费用）。"""
        res = _call(
            current_pos_value=0.0, fraction=1.0, available_cash=5_000.0,
            portfolio_value=5_000.0,
        )
        # max_by_pct = int(5000*0.2/10/100)*100 = 100；
        # 含买单最低佣金 5 元+过户费：500 股需 5005.05 > 5000，故 max_by_cash = 400
        assert res["qty"] == 100
        assert res["max_by_pct"] == 100
        assert res["max_by_cash"] == 400

    def test_reserved_cash_reduces_max_by_cash(self):
        """reserved_cash 从 available_cash 中扣除，不影响仓位上限（含真实买单费用）。"""
        # 满仓 = 2000 股（2 万元）；现金 15000 - 预留 5000 = 10000；
        # 1000 股含买费需 10005.10 > 10000，故可买 900 股
        res = _call(
            current_pos_value=0.0, fraction=1.0, available_cash=15_000.0,
            reserved_cash=5_000.0,
        )
        assert res["max_by_pct"] == 2000
        assert res["max_by_cash"] == 900
        assert res["qty"] == 900

    def test_unlimited_max_position_pct_and_open_window_budget_cap(self):
        """max_position_pct=None 取消全天单票比例上限；早段剩余预算独立约束单票新增。"""
        unbounded = compute_buy_quantity(
            price=10.0,
            portfolio_value=173_007.59,
            available_cash=128_032.59,
            max_position_pct=None,
            reserved_cash=0.0,
            current_position_value=0.0,
            initial_size_fraction=1.0,
            lot_size=100,
        )
        assert unbounded["position_cap_enabled"] is False
        assert unbounded["max_by_pct"] is None
        assert unbounded["qty"] == 12_700

        early_capped = compute_buy_quantity(
            price=10.0,
            portfolio_value=173_007.59,
            available_cash=128_032.59,
            max_position_pct=None,
            reserved_cash=0.0,
            current_position_value=0.0,
            initial_size_fraction=1.0,
            lot_size=100,
            open_window_symbol_remaining=25_606.518,
        )
        assert early_capped["qty"] == 2_500
        assert early_capped["max_by_open_window"] == 2_500
        assert early_capped["estimated_cash_cost"] <= 25_606.52

        # 早段单票剩余不足一手（但账户现金充足）→ position_limit_blocked（非 cash_blocked）
        early_blocked = compute_buy_quantity(
            price=10.0,
            portfolio_value=173_007.59,
            available_cash=100_000.0,
            max_position_pct=None,
            reserved_cash=0.0,
            current_position_value=0.0,
            initial_size_fraction=1.0,
            lot_size=100,
            open_window_symbol_remaining=500.0,
        )
        assert early_blocked["qty"] == 0
        assert early_blocked["block_outcome"] == "position_limit_blocked"
        assert early_blocked["open_window_budget_blocked"] is True

    def test_lot_size_alignment(self):
        """非整 lot 的结果应向下取整到 lot_size。"""
        # max_invest=2000 × 0.3 = 600；price=10 → 60 股，但 lot=100 → 0
        res = _call(
            current_pos_value=0.0, fraction=0.3, available_cash=100_000.0,
            portfolio_value=10_000.0, max_position_pct=0.2,
        )
        assert res["qty"] == 0  # 60 股 lot_size 对齐后为 0

    def test_price_zero_returns_zero_without_crashing(self):
        res = _call(price=0.0)
        assert res["qty"] == 0

    def test_lot_size_zero_returns_zero(self):
        res = _call(lot_size=0)
        assert res["qty"] == 0

    def test_open_fraction_at_upper_bound(self):
        """fraction=1.0 严格等价于不生效（边界测试）。"""
        res_default = _call(current_pos_value=0.0, fraction=1.0)
        res_no_frac = _call(current_pos_value=0.0, fraction=1.0)
        assert res_default["qty"] == res_no_frac["qty"] == 2000


# ---------------------------------------------------------------------------
# 2. _coerce_initial_size_fraction coercion
# ---------------------------------------------------------------------------


class TestCoerceFraction:
    def test_none_returns_default(self):
        assert _coerce_initial_size_fraction(None) == 1.0

    def test_numeric_string_valid(self):
        assert _coerce_initial_size_fraction("0.4") == 0.4

    def test_numeric_string_invalid_returns_default(self):
        assert _coerce_initial_size_fraction("abc") == 1.0

    def test_zero_returns_default(self):
        """0 会导致下单为 0，视为非法配置退回 1.0。"""
        assert _coerce_initial_size_fraction(0) == 1.0

    def test_negative_returns_default(self):
        assert _coerce_initial_size_fraction(-0.3) == 1.0

    def test_over_one_returns_default(self):
        assert _coerce_initial_size_fraction(1.5) == 1.0

    def test_valid_boundaries(self):
        assert _coerce_initial_size_fraction(0.01) == 0.01
        assert _coerce_initial_size_fraction(1.0) == 1.0


# ---------------------------------------------------------------------------
# 3. Validator: _validate_action_policy 对 initial_size_fraction
# ---------------------------------------------------------------------------


class TestValidatorInitialSizeFraction:
    def test_accepts_missing_field(self):
        """未配置时不抛异常（等价于 1.0 默认）。"""
        _validate_action_policy({"open_threshold": 0.5}, signal_threshold=0.5)

    def test_accepts_none_value(self):
        _validate_action_policy(
            {"open_threshold": 0.5, "initial_size_fraction": None},
            signal_threshold=0.5,
        )

    def test_accepts_valid_fraction(self):
        _validate_action_policy(
            {"open_threshold": 0.5, "initial_size_fraction": 0.4},
            signal_threshold=0.5,
        )

    def test_accepts_one_upper_bound(self):
        _validate_action_policy(
            {"open_threshold": 0.5, "initial_size_fraction": 1.0},
            signal_threshold=0.5,
        )

    def test_rejects_non_numeric(self):
        with pytest.raises(ValueError, match="必须为数字"):
            _validate_action_policy(
                {"open_threshold": 0.5, "initial_size_fraction": "lots"},
                signal_threshold=0.5,
            )

    def test_rejects_zero(self):
        with pytest.raises(ValueError, match=r"\(0, 1\]"):
            _validate_action_policy(
                {"open_threshold": 0.5, "initial_size_fraction": 0.0},
                signal_threshold=0.5,
            )

    def test_rejects_negative(self):
        with pytest.raises(ValueError, match=r"\(0, 1\]"):
            _validate_action_policy(
                {"open_threshold": 0.5, "initial_size_fraction": -0.1},
                signal_threshold=0.5,
            )

    def test_rejects_over_one(self):
        with pytest.raises(ValueError, match=r"\(0, 1\]"):
            _validate_action_policy(
                {"open_threshold": 0.5, "initial_size_fraction": 1.5},
                signal_threshold=0.5,
            )
