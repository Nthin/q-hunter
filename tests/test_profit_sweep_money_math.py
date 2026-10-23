"""单元测试：浮盈落袋（Profit Sweep）资金数学的纯函数层。

这三组是资金安全的最小验证集，替代"新会话下已失效的影子期 diff"：

1. ``_floor_to_step``：锁定额必须按 ``sweep_step`` 向下取整，任何上取整都会
   锁定超过实际可支撑的利润。
2. ``estimate_sell_fees`` / ``estimate_net_proceeds``：Phase 2 成交对账采用
   "累计净额求差"。若按"数量增量 × 当前累计均价"计算会高估新增成交额
   （设计文档 §6.3 的经典错误：100股@10 后再 100股@8，累计均价 9，
   增量被算成 900 而实际只有 800），高估的保留额可能误触发 alarm_readonly。
   本测试直接锁死"求差 != 朴素乘法"这一性质，期望值由函数现算，
   不硬编码设计文档 §10 的示例金额（终审硬约束 4）。
3. ``compute_buy_quantity(capital_hold=...)``：``capital_hold=0`` 必须与历史
   行为逐位等价（这是台账未启用 / disabled 影子期的安全前提），且扣减必须
   同时作用于仓位上限与可用现金两条约束。
"""

from __future__ import annotations

from decimal import Decimal

from app.services.paper_trading_helpers import compute_buy_quantity
from app.services.paper_trading_realization import (
    estimate_net_proceeds,
    estimate_sell_fees,
)
from app.services.paper_trading_sweep import _floor_to_step, target_swept_amount


# ---------------------------------------------------------------------------
# 1. _floor_to_step：单向向下取整
# ---------------------------------------------------------------------------


def test_target_swept_amount_locks_full_profit_without_trigger_or_ratio():
    step = Decimal("1000")
    assert target_swept_amount(Decimal("0"), step) == Decimal("0.00")
    assert target_swept_amount(Decimal("-1"), step) == Decimal("0.00")
    assert target_swept_amount(Decimal("999.99"), step) == Decimal("0.00")
    assert target_swept_amount(Decimal("1000"), step) == Decimal("1000.00")
    # 2026-08-12 后卡住的现网高水位盈利。旧规则 50% 取整后是 6000，不得再回到这个数。
    assert target_swept_amount(Decimal("13026.03"), step) == Decimal("13000.00")
    assert target_swept_amount(Decimal("1999.99"), step) == Decimal("1000.00")


def test_floor_to_step_rounds_down_and_never_up():
    step = Decimal("1000")
    assert _floor_to_step(Decimal("0"), step) == Decimal("0")
    assert _floor_to_step(Decimal("999.99"), step) == Decimal("0")
    assert _floor_to_step(Decimal("1000"), step) == Decimal("1000")
    # 3500 → 3000：绝不能进位到 4000，否则锁定额超出可支撑利润
    assert _floor_to_step(Decimal("3500"), step) == Decimal("3000")
    assert _floor_to_step(Decimal("3999.99"), step) == Decimal("3000")


def test_floor_to_step_guards_non_positive_step():
    # step<=0 属配置异常；返回 0 表示"本轮不锁定"，而不是抛出或除零
    assert _floor_to_step(Decimal("5000"), Decimal("0")) == Decimal("0")
    assert _floor_to_step(Decimal("5000"), Decimal("-1000")) == Decimal("0")


# ---------------------------------------------------------------------------
# 2. 卖出费用与累计净额求差
# ---------------------------------------------------------------------------


def test_sell_fees_grow_with_gross_and_net_is_monotonic():
    """累计成交额增大时费用单增、净额单增——单调校验（硬约束 3）的前提。"""
    small = Decimal("1000")
    large = Decimal("10000")
    assert estimate_sell_fees(small) <= estimate_sell_fees(large)
    assert estimate_net_proceeds(small) < estimate_net_proceeds(large)
    assert estimate_net_proceeds(small) < small  # 净额必然小于毛额
    assert estimate_sell_fees(Decimal("0")) == Decimal("0")
    assert estimate_net_proceeds(Decimal("0")) == Decimal("0")


def test_min_commission_charged_once_on_cumulative_gross():
    """最低佣金作用于整笔累计额，不在部分成交之间重复收取。

    分两笔各 1000 元分别计费之和，必然大于按累计 2000 元一次计费。
    """
    once = estimate_sell_fees(Decimal("2000"))
    twice = estimate_sell_fees(Decimal("1000")) + estimate_sell_fees(Decimal("1000"))
    assert once < twice


def test_cumulative_net_delta_differs_from_naive_incremental_product():
    """设计文档 §6.3 的核心口径：增量 = 累计净额差值，而非增量数量 × 累计均价。

    场景：先成交 100 股 @10（累计均价 10），再成交 100 股 @8
    （累计 200 股、累计均价 9）。
    正确增量对应第二笔的 800 毛额，朴素算法会得出 100 × 9 = 900。
    """
    first_gross = Decimal("100") * Decimal("10")  # 1000
    second_cumulative_gross = Decimal("200") * Decimal("9")  # 1800，非 1000+900

    first_net = estimate_net_proceeds(first_gross)
    second_net = estimate_net_proceeds(second_cumulative_gross)
    delta = second_net - first_net

    naive_gross = Decimal("100") * Decimal("9")  # 900：被禁止的算法
    assert delta < estimate_net_proceeds(naive_gross)

    # delta 对应的毛额是 800，与"累计 1800 - 已确认 1000"一致
    assert second_cumulative_gross - first_gross == Decimal("800")
    # 期望值现算，不硬编码金额（硬约束 4）
    assert delta == second_net - first_net
    assert delta > Decimal("0")


def test_cumulative_net_never_regresses_across_partial_fills():
    """累计数量递增时累计净额必须递增，否则 §6.3 会判 monotonic_violation。"""
    nets = [
        estimate_net_proceeds(Decimal(qty) * Decimal("10"))
        for qty in (100, 200, 300, 500)
    ]
    assert nets == sorted(nets)
    assert len(set(nets)) == len(nets)


# ---------------------------------------------------------------------------
# 3. compute_buy_quantity 的 capital_hold 扣减
# ---------------------------------------------------------------------------


def _qty(*, capital_hold=0.0, portfolio_value=100_000.0, available_cash=100_000.0):
    return compute_buy_quantity(
        price=10.0,
        portfolio_value=portfolio_value,
        available_cash=available_cash,
        max_position_pct=0.2,
        reserved_cash=0.0,
        current_position_value=0.0,
        initial_size_fraction=1.0,
        lot_size=100,
        capital_hold=capital_hold,
    )


def test_capital_hold_zero_is_bit_equivalent_to_legacy_behavior():
    """台账不存在 / disabled 时 capital_hold=0，必须与不传该参数完全一致。"""
    legacy = compute_buy_quantity(
        price=10.0,
        portfolio_value=100_000.0,
        available_cash=100_000.0,
        max_position_pct=0.2,
        reserved_cash=0.0,
        current_position_value=0.0,
        initial_size_fraction=1.0,
        lot_size=100,
    )
    with_zero_hold = _qty(capital_hold=0.0)
    assert legacy["qty"] == with_zero_hold["qty"] == 2000
    assert legacy["base_max_invest"] == with_zero_hold["base_max_invest"]
    assert with_zero_hold["capital_hold"] == 0.0
    assert with_zero_hold["effective_portfolio"] == 100_000.0


def test_capital_hold_shrinks_position_cap():
    """锁定额从 portfolio 中扣除后，单票上限同比例下降。"""
    result = _qty(capital_hold=50_000.0)
    # effective_portfolio=50_000 → base_max_invest=10_000 → 1000 股
    assert result["effective_portfolio"] == 50_000.0
    assert result["base_max_invest"] == 10_000.0
    assert result["qty"] == 1000


def test_capital_hold_also_shrinks_spendable_cash():
    """扣减必须同时作用于现金约束，否则可用锁定资金买回。

    仓位上限允许 2000 股，但现金侧被锁定额压到只够 500 股。
    """
    result = _qty(
        capital_hold=5_000.0, portfolio_value=1_000_000.0, available_cash=10_000.0
    )
    assert result["max_by_pct"] > result["max_by_cash"]
    # spendable_cash = 10_000 - 0 - 5_000 = 5_000 → 500 股
    assert result["max_by_cash"] == 500
    assert result["qty"] == 500


def test_capital_hold_exceeding_portfolio_blocks_buying():
    """锁定额 >= 总资产时不得下单，且不能出现负数中间量。"""
    result = _qty(capital_hold=200_000.0)
    assert result["effective_portfolio"] == 0.0
    assert result["qty"] == 0
    assert result["max_by_cash"] == 0
