"""AttributionService 单元测试（任务 #6 - A）。

覆盖 6 个核心 case：
1. score_weighted 权重计算（多 ok 信号）。
2. unattributed 落桶（无信号 / 全 status≠ok / score 全 0）。
3. PnL 分摊一致性（sum(net_pnl_share) == net_pnl）。
4. sell FIFO 沿用 buy 权重。
5. upsert 幂等（重复调用不产生重复行）。
6. 写入容错（trade 不存在 → logger.warning，不抛异常）。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.db.models import (
    DecisionSnapshot,
    PaperTrade,
    PaperTradeAttribution,
)
from app.services.paper_trading_accounting import (
    actual_execution_fee_total,
    normalize_execution_fees,
)
from app.services.paper_trading_attribution import (
    ATTRIBUTION_METHOD_SCORE_WEIGHTED,
    AttributionService,
    UNATTRIBUTED_STRATEGY_CODE,
)
from app.services.paper_trading_reconciler import OrderReconcilerService


class _StubRegistry:
    def get_meta(self, code):
        # 简化：测试中不依赖 strategy 名称
        return None


class _StubFacade:
    """构造一个轻量 facade，只暴露 db 与 registry，避开掘金 bridge 等真实依赖。"""

    def __init__(self, db):
        self.db = db
        self.registry = _StubRegistry()


def _service(db) -> AttributionService:
    return AttributionService(_StubFacade(db))


# ---------------------------------------------------------------------------
# 1-2. 权重计算
# ---------------------------------------------------------------------------


def test_score_weighted_weights_basic(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    s = make_session()
    trade = make_trade(session=s, symbol="SHSE.600000", direction="buy")
    # 链接到 buy trade
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        linked_trade_id=trade.id,
        hunt_signals=[
            {"strategy_code": "A", "status": "triggered", "score": 0.6},
            {"strategy_code": "B", "status": "triggered", "score": 0.4},
            {"strategy_code": "C", "status": "blocked", "score": 0.5},  # 应忽略
            {"strategy_code": "D", "status": "triggered", "score": 0.0},  # score=0 忽略
        ],
    )
    svc = _service(in_memory_db)
    rows = svc.upsert_trade_attribution(trade.id)

    by_code = {r.strategy_code: r for r in rows}
    assert set(by_code) == {"A", "B"}
    assert by_code["A"].weight == pytest.approx(0.6)
    assert by_code["B"].weight == pytest.approx(0.4)
    # 总权重 = 1
    assert sum(r.weight for r in rows) == pytest.approx(1.0)
    # 所有行的 attribution_method = score_weighted
    assert all(r.attribution_method == ATTRIBUTION_METHOD_SCORE_WEIGHTED for r in rows)


def test_no_signals_falls_back_to_unattributed(in_memory_db, make_session, make_trade):
    s = make_session()
    trade = make_trade(session=s, direction="buy")
    # 不创建 DecisionSnapshot
    svc = _service(in_memory_db)
    rows = svc.upsert_trade_attribution(trade.id)
    assert len(rows) == 1
    assert rows[0].strategy_code == UNATTRIBUTED_STRATEGY_CODE
    assert rows[0].weight == pytest.approx(1.0)


def test_all_blocked_signals_falls_back_to_unattributed(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    s = make_session()
    trade = make_trade(session=s, symbol="SHSE.600000", direction="buy")
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        linked_trade_id=trade.id,
        hunt_signals=[
            {"strategy_code": "A", "status": "blocked", "score": 0.6},
            {"strategy_code": "B", "status": "blocked", "score": 0.4},
        ],
    )
    svc = _service(in_memory_db)
    rows = svc.upsert_trade_attribution(trade.id)
    assert len(rows) == 1
    assert rows[0].strategy_code == UNATTRIBUTED_STRATEGY_CODE


def test_zero_scores_falls_back_to_unattributed(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    s = make_session()
    trade = make_trade(session=s, symbol="SHSE.600000", direction="buy")
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        linked_trade_id=trade.id,
        hunt_signals=[
            {"strategy_code": "A", "status": "triggered", "score": 0.0},
            {"strategy_code": "B", "status": "triggered", "score": 0.0},
        ],
    )
    svc = _service(in_memory_db)
    rows = svc.upsert_trade_attribution(trade.id)
    assert len(rows) == 1
    assert rows[0].strategy_code == UNATTRIBUTED_STRATEGY_CODE


# ---------------------------------------------------------------------------
# 3. PnL 分摊一致性
# ---------------------------------------------------------------------------


def test_pnl_share_sums_to_trade_pnl(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    s = make_session()
    # buy trade (PnL 通常 None；测试中模拟一个有 PnL 的 trade)
    trade = make_trade(
        session=s,
        symbol="SHSE.600000",
        direction="buy",
        gross_pnl=120.0,
        net_pnl=100.0,
    )
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        linked_trade_id=trade.id,
        hunt_signals=[
            {"strategy_code": "A", "status": "triggered", "score": 0.6},
            {"strategy_code": "B", "status": "triggered", "score": 0.4},
        ],
    )
    svc = _service(in_memory_db)
    rows = svc.upsert_trade_attribution(trade.id)
    by_code = {r.strategy_code: r for r in rows}

    assert by_code["A"].net_pnl_share == pytest.approx(60.0)
    assert by_code["B"].net_pnl_share == pytest.approx(40.0)
    # 累计 = 100
    assert sum(r.net_pnl_share for r in rows) == pytest.approx(100.0)
    # gross 同理
    assert sum(r.gross_pnl_share for r in rows) == pytest.approx(120.0)


# ---------------------------------------------------------------------------
# 4. sell FIFO 沿用 buy 权重
# ---------------------------------------------------------------------------


def test_sell_inherits_weights_from_prior_buy(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    s = make_session()
    buy = make_trade(
        session=s,
        symbol="SHSE.600000",
        direction="buy",
        filled_at=datetime(2026, 1, 5, 9, 30, tzinfo=timezone.utc),
    )
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        linked_trade_id=buy.id,
        hunt_signals=[
            {"strategy_code": "A", "status": "triggered", "score": 0.7},
            {"strategy_code": "B", "status": "triggered", "score": 0.3},
        ],
    )
    svc = _service(in_memory_db)
    svc.upsert_trade_attribution(buy.id)

    # sell trade，PnL=200
    sell = make_trade(
        session=s,
        symbol="SHSE.600000",
        direction="sell",
        gross_pnl=240.0,
        net_pnl=200.0,
        filled_at=datetime(2026, 1, 6, 14, tzinfo=timezone.utc),
    )
    rows = svc.upsert_trade_attribution(sell.id)
    by_code = {r.strategy_code: r for r in rows}

    assert set(by_code) == {"A", "B"}
    assert by_code["A"].weight == pytest.approx(0.7)
    assert by_code["B"].weight == pytest.approx(0.3)
    assert by_code["A"].net_pnl_share == pytest.approx(140.0)
    assert by_code["B"].net_pnl_share == pytest.approx(60.0)


def test_sell_with_no_prior_buy_lots_lands_unattributed(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    s = make_session()
    sell = make_trade(
        session=s,
        symbol="SHSE.600000",
        direction="sell",
        gross_pnl=100.0,
        net_pnl=80.0,
    )
    # sell 路径**只**按 FIFO 入场 lot 继承权重；无前置买单时不回退到卖单自身的
    # 决策快照，而是如实落 ``unattributed`` / ``no_fifo_buy_lots``。
    # （生产 10-19 归因守恒的 unattributed 原因分布里 ``no_fifo_buy_lots=250``，
    # 即该回退路径在现网确实不存在；旧测试名与断言描述的是已废弃行为。）
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        linked_trade_id=sell.id,
        hunt_signals=[{"strategy_code": "Z", "status": "triggered", "score": 1.0}],
    )
    svc = _service(in_memory_db)
    rows = svc.upsert_trade_attribution(sell.id)
    assert len(rows) == 1
    assert rows[0].strategy_code == UNATTRIBUTED_STRATEGY_CODE
    assert rows[0].weight == 1.0
    extra = sell.extra if isinstance(sell.extra, dict) else {}
    assert extra["attribution_v2"]["status"] == "unattributed"
    assert extra["attribution_v2"]["unattributed_reason"] == "no_fifo_buy_lots"


# ---------------------------------------------------------------------------
# 5. upsert 幂等
# ---------------------------------------------------------------------------


def test_upsert_idempotent(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    s = make_session()
    trade = make_trade(session=s, symbol="SHSE.600000", direction="buy")
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        linked_trade_id=trade.id,
        hunt_signals=[
            {"strategy_code": "A", "status": "triggered", "score": 0.6},
            {"strategy_code": "B", "status": "triggered", "score": 0.4},
        ],
    )
    svc = _service(in_memory_db)
    rows1 = svc.upsert_trade_attribution(trade.id)
    rows2 = svc.upsert_trade_attribution(trade.id)
    rows3 = svc.upsert_trade_attribution(trade.id)
    # 行数不应变化
    count = (
        in_memory_db.query(PaperTradeAttribution)
        .filter(PaperTradeAttribution.trade_id == trade.id)
        .count()
    )
    assert count == 2
    # 权重保持
    by_code = {
        r.strategy_code: r
        for r in in_memory_db.query(PaperTradeAttribution)
        .filter(PaperTradeAttribution.trade_id == trade.id)
        .all()
    }
    assert by_code["A"].weight == pytest.approx(0.6)
    assert by_code["B"].weight == pytest.approx(0.4)


# ---------------------------------------------------------------------------
# 6. 写入容错
# ---------------------------------------------------------------------------


def test_missing_trade_logs_warning(in_memory_db, caplog):
    svc = _service(in_memory_db)
    with caplog.at_level("WARNING"):
        rows = svc.upsert_trade_attribution(99999)
    assert rows == []
    assert any("not found" in r.message for r in caplog.records)


def test_apply_trade_pnl_attribution_idempotent_and_safe(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    s = make_session()
    trade = make_trade(
        session=s,
        symbol="SHSE.600000",
        direction="buy",
    )
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        linked_trade_id=trade.id,
        hunt_signals=[
            {"strategy_code": "A", "status": "triggered", "score": 1.0},
        ],
    )
    svc = _service(in_memory_db)
    svc.upsert_trade_attribution(trade.id)

    # 此时 trade.gross_pnl == None → share 也应是 None
    rows = (
        in_memory_db.query(PaperTradeAttribution)
        .filter(PaperTradeAttribution.trade_id == trade.id)
        .all()
    )
    assert all(r.net_pnl_share is None for r in rows)

    # 模拟 reconciler 写入 PnL 后调用 apply_trade_pnl_attribution
    trade.gross_pnl = 50.0
    trade.net_pnl = 40.0
    in_memory_db.commit()
    svc.apply_trade_pnl_attribution(trade)

    rows = (
        in_memory_db.query(PaperTradeAttribution)
        .filter(PaperTradeAttribution.trade_id == trade.id)
        .all()
    )
    assert rows[0].net_pnl_share == pytest.approx(40.0)
    assert rows[0].gross_pnl_share == pytest.approx(50.0)

    # 重复调用 apply：share 不变
    svc.apply_trade_pnl_attribution(trade)
    rows = (
        in_memory_db.query(PaperTradeAttribution)
        .filter(PaperTradeAttribution.trade_id == trade.id)
        .all()
    )
    assert rows[0].net_pnl_share == pytest.approx(40.0)


# ---------------------------------------------------------------------------
# 额外：fallback 时使用 symbol+date fuzzy 匹配（无 linked_trade_id）
# ---------------------------------------------------------------------------


def test_fallback_to_symbol_date_match_when_no_linked_trade_id(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    s = make_session()
    # 创建 DecisionSnapshot 不带 linked_trade_id
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        decision_time=datetime(2026, 1, 5, 9, 30, tzinfo=timezone.utc),
        hunt_signals=[
            {"strategy_code": "X", "status": "triggered", "score": 1.0},
        ],
        linked_trade_id=None,
    )
    # trade 在同日同 symbol，应该通过 fuzzy 匹配命中
    trade = make_trade(
        session=s,
        symbol="SHSE.600000",
        direction="buy",
        filled_at=datetime(2026, 1, 5, 14, tzinfo=timezone.utc),
    )
    svc = _service(in_memory_db)
    rows = svc.upsert_trade_attribution(trade.id)
    assert len(rows) == 1
    assert rows[0].strategy_code == "X"


# ---------------------------------------------------------------------------
# Step 4：聚合 API（compute_session_attribution / compute_session_daily_attribution）
# ---------------------------------------------------------------------------


def test_compute_session_attribution_aggregates_kpis(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    """3 个 trade × 2 个策略：手算 cumulative_pnl / win_rate / max_single_*。"""
    s = make_session()
    # trade 1：A 60% / B 40%，net_pnl=100 → A=60, B=40
    t1 = make_trade(
        session=s,
        symbol="SHSE.600000",
        direction="buy",
        gross_pnl=120.0,
        net_pnl=100.0,
        filled_at=datetime(2026, 1, 5, 14, tzinfo=timezone.utc),
    )
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        linked_trade_id=t1.id,
        hunt_signals=[
            {"strategy_code": "A", "status": "triggered", "score": 0.6},
            {"strategy_code": "B", "status": "triggered", "score": 0.4},
        ],
    )
    # trade 2：A 100%，net_pnl=-50 → A=-50
    t2 = make_trade(
        session=s,
        symbol="SHSE.600001",
        direction="buy",
        gross_pnl=-40.0,
        net_pnl=-50.0,
        filled_at=datetime(2026, 1, 6, 14, tzinfo=timezone.utc),
    )
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600001",
        linked_trade_id=t2.id,
        hunt_signals=[
            {"strategy_code": "A", "status": "triggered", "score": 1.0},
        ],
    )
    # trade 3：B 100%，net_pnl=200 → B=200
    t3 = make_trade(
        session=s,
        symbol="SHSE.600002",
        direction="buy",
        gross_pnl=240.0,
        net_pnl=200.0,
        filled_at=datetime(2026, 1, 7, 14, tzinfo=timezone.utc),
    )
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600002",
        linked_trade_id=t3.id,
        hunt_signals=[
            {"strategy_code": "B", "status": "triggered", "score": 1.0},
        ],
    )

    svc = _service(in_memory_db)
    svc.upsert_trade_attribution(t1.id)
    svc.upsert_trade_attribution(t2.id)
    svc.upsert_trade_attribution(t3.id)

    rows = svc.compute_session_attribution(s.id)
    by_code = {row["strategy_code"]: row for row in rows}

    # A: net_pnl_share = [60, -50] → cumulative=10, count=2, win=1/2=0.5
    assert by_code["A"]["cumulative_net_pnl"] == pytest.approx(10.0)
    assert by_code["A"]["trade_count"] == 2
    assert by_code["A"]["win_rate"] == pytest.approx(0.5)
    assert by_code["A"]["max_single_gain"] == pytest.approx(60.0)
    assert by_code["A"]["max_single_loss"] == pytest.approx(-50.0)

    # B: net_pnl_share = [40, 200] → cumulative=240, count=2, win=2/2=1.0
    assert by_code["B"]["cumulative_net_pnl"] == pytest.approx(240.0)
    assert by_code["B"]["trade_count"] == 2
    assert by_code["B"]["win_rate"] == pytest.approx(1.0)


def test_compute_session_daily_attribution_matrix(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    s = make_session()
    # 同一天 2 个 trade，A 100%
    t1 = make_trade(
        session=s,
        symbol="SHSE.600000",
        direction="buy",
        gross_pnl=80.0,
        net_pnl=100.0,
        filled_at=datetime(2026, 1, 5, 14, tzinfo=timezone.utc),
    )
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        linked_trade_id=t1.id,
        hunt_signals=[{"strategy_code": "A", "status": "triggered", "score": 1.0}],
    )
    t2 = make_trade(
        session=s,
        symbol="SHSE.600001",
        direction="buy",
        gross_pnl=20.0,
        net_pnl=50.0,
        filled_at=datetime(2026, 1, 5, 15, tzinfo=timezone.utc),
    )
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600001",
        linked_trade_id=t2.id,
        hunt_signals=[{"strategy_code": "A", "status": "triggered", "score": 1.0}],
    )
    # 第二天 1 个 trade，B 100%
    t3 = make_trade(
        session=s,
        symbol="SHSE.600002",
        direction="buy",
        gross_pnl=30.0,
        net_pnl=40.0,
        filled_at=datetime(2026, 1, 6, 14, tzinfo=timezone.utc),
    )
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600002",
        linked_trade_id=t3.id,
        hunt_signals=[{"strategy_code": "B", "status": "triggered", "score": 1.0}],
    )

    svc = _service(in_memory_db)
    svc.upsert_trade_attribution(t1.id)
    svc.upsert_trade_attribution(t2.id)
    svc.upsert_trade_attribution(t3.id)

    rows = svc.compute_session_daily_attribution(s.id)
    by_key = {(r["trade_date"], r["strategy_code"]): r for r in rows}

    # 2026-01-05 / A：net=100+50=150, trade_count=2
    assert by_key[("2026-01-05", "A")]["net_pnl"] == pytest.approx(150.0)
    assert by_key[("2026-01-05", "A")]["gross_pnl"] == pytest.approx(100.0)
    assert by_key[("2026-01-05", "A")]["trade_count"] == 2
    # 2026-01-06 / B：net=40
    assert by_key[("2026-01-06", "B")]["net_pnl"] == pytest.approx(40.0)
    assert by_key[("2026-01-06", "B")]["trade_count"] == 1


def test_trades_filter_by_strategy_code_with_distinct(
    in_memory_db, make_session, make_trade, make_decision_snapshot
):
    """list_trades 通过 paper_trade_attribution JOIN 过滤 + DISTINCT。

    多策略命中同一 trade 时，JOIN 不去重会重复返回 → 必须 DISTINCT。
    """
    from app.db.models import PaperTrade
    from app.db.models import PaperTradeAttribution

    s = make_session()
    # trade 1: A + B（两条归因行）
    t1 = make_trade(session=s, symbol="SHSE.600000", direction="buy", net_pnl=100.0)
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600000",
        linked_trade_id=t1.id,
        hunt_signals=[
            {"strategy_code": "A", "status": "triggered", "score": 0.5},
            {"strategy_code": "B", "status": "triggered", "score": 0.5},
        ],
    )
    # trade 2: A only
    t2 = make_trade(session=s, symbol="SHSE.600001", direction="buy", net_pnl=50.0)
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600001",
        linked_trade_id=t2.id,
        hunt_signals=[{"strategy_code": "A", "status": "triggered", "score": 1.0}],
    )
    # trade 3: B only
    t3 = make_trade(session=s, symbol="SHSE.600002", direction="buy", net_pnl=20.0)
    make_decision_snapshot(
        session=s,
        symbol="SHSE.600002",
        linked_trade_id=t3.id,
        hunt_signals=[{"strategy_code": "B", "status": "triggered", "score": 1.0}],
    )

    svc = _service(in_memory_db)
    svc.upsert_trade_attribution(t1.id)
    svc.upsert_trade_attribution(t2.id)
    svc.upsert_trade_attribution(t3.id)

    # 模拟 list_trades 的查询逻辑（DISTINCT 后应当只返回 2 笔包含 A 的 trade）
    a_trades = (
        in_memory_db.query(PaperTrade)
        .join(
            PaperTradeAttribution,
            PaperTradeAttribution.trade_id == PaperTrade.id,
        )
        .filter(
            PaperTrade.session_id == s.id,
            PaperTradeAttribution.strategy_code == "A",
        )
        .distinct()
        .all()
    )
    a_trade_ids = sorted(t.id for t in a_trades)
    # t1（A+B 中 A）+ t2（A only） = 2 笔，且不重复
    assert a_trade_ids == sorted([t1.id, t2.id])
    assert len(a_trades) == 2

    b_trades = (
        in_memory_db.query(PaperTrade)
        .join(
            PaperTradeAttribution,
            PaperTradeAttribution.trade_id == PaperTrade.id,
        )
        .filter(
            PaperTrade.session_id == s.id,
            PaperTradeAttribution.strategy_code == "B",
        )
        .distinct()
        .all()
    )
    b_trade_ids = sorted(t.id for t in b_trades)
    # t1（A+B 中 B）+ t3（B only） = 2 笔
    assert b_trade_ids == sorted([t1.id, t3.id])


# ---------------------------------------------------------------------------
# 7. 真实手续费与 full-lifecycle PnL
# ---------------------------------------------------------------------------


def test_filled_commission_wins_over_zero_execution_report_commission():
    fees = normalize_execution_fees(
        {
            "raw_order": {"filled_commission": 9.8833},
            "execution_reports": [{"commission": 0.0}],
        },
        filled_quantity=200,
        source="bridge_order_query",
    )

    assert fees["status"] == "actual"
    assert fees["commission"] is None
    assert fees["total_fee"] == pytest.approx(9.8833)
    assert actual_execution_fee_total(fees) == pytest.approx(9.8833)

    zero_report_only = normalize_execution_fees(
        {"execution_reports": [{"commission": 0.0}]},
        filled_quantity=200,
        source="bridge_order_query",
    )
    assert zero_report_only["status"] == "missing"
    assert actual_execution_fee_total(zero_report_only) is None


def test_sell_net_pnl_combines_fifo_allocated_buy_and_sell_fees(
    in_memory_db, make_session, make_trade
):
    session = make_session()
    buy = make_trade(
        session=session,
        symbol="SHSE.600000",
        direction="buy",
        quantity=1000,
        filled_quantity=1000,
        filled_price=10.0,
        filled_at=datetime(2026, 1, 5, 9, 30, tzinfo=timezone.utc),
    )
    buy.extra = {
        "execution_fees": {
            "schema_version": 1,
            "status": "actual",
            "source": "bridge_order_query",
            "total_fee": 5.0,
        }
    }
    first_sell = make_trade(
        session=session,
        symbol="SHSE.600000",
        direction="sell",
        quantity=400,
        filled_quantity=400,
        filled_price=11.0,
        filled_at=datetime(2026, 1, 6, 9, 30, tzinfo=timezone.utc),
    )
    first_sell.extra = {
        "cost_basis_at_fill": 10.0,
        "execution_fees": {
            "schema_version": 1,
            "status": "actual",
            "source": "bridge_order_query",
            "total_fee": 4.0,
        },
    }
    second_sell = make_trade(
        session=session,
        symbol="SHSE.600000",
        direction="sell",
        quantity=600,
        filled_quantity=600,
        filled_price=12.0,
        filled_at=datetime(2026, 1, 7, 9, 30, tzinfo=timezone.utc),
    )
    second_sell.extra = {
        "cost_basis_at_fill": 10.0,
        "execution_fees": {
            "schema_version": 1,
            "status": "actual",
            "source": "bridge_order_query",
            "total_fee": 6.0,
        },
    }
    in_memory_db.commit()

    facade = _StubFacade(in_memory_db)
    facade.attribution = AttributionService(facade)
    reconciler = OrderReconcilerService(facade)
    reconciler.apply_trade_pnl_if_possible(first_sell)
    reconciler.apply_trade_pnl_if_possible(second_sell)

    assert first_sell.extra["realized_fee_coverage"] == "full_lifecycle"
    assert first_sell.extra["realized_pnl_fee_total"] == pytest.approx(6.0)
    assert first_sell.gross_pnl == pytest.approx(400.0)
    assert first_sell.net_pnl == pytest.approx(394.0)
    assert first_sell.extra["realized_fee_detail"]["fifo_entry_allocations"] == [
        {
            "buy_trade_id": buy.id,
            "quantity": 400,
            "buy_filled_quantity": 1000,
            "buy_order_fee_total": 5.0,
            "allocated_fee": 2.0,
        }
    ]

    assert second_sell.extra["realized_fee_coverage"] == "full_lifecycle"
    assert second_sell.extra["realized_pnl_fee_total"] == pytest.approx(9.0)
    assert second_sell.gross_pnl == pytest.approx(1200.0)
    assert second_sell.net_pnl == pytest.approx(1191.0)


def test_sell_net_pnl_stays_null_when_buy_fee_is_missing(
    in_memory_db, make_session, make_trade
):
    session = make_session()
    make_trade(
        session=session,
        symbol="SHSE.600001",
        direction="buy",
        quantity=100,
        filled_quantity=100,
        filled_price=10.0,
        filled_at=datetime(2026, 1, 5, 9, 30, tzinfo=timezone.utc),
    )
    sell = make_trade(
        session=session,
        symbol="SHSE.600001",
        direction="sell",
        quantity=100,
        filled_quantity=100,
        filled_price=11.0,
        filled_at=datetime(2026, 1, 6, 9, 30, tzinfo=timezone.utc),
    )
    sell.extra = {
        "cost_basis_at_fill": 10.0,
        "execution_fees": {
            "schema_version": 1,
            "status": "actual",
            "source": "bridge_order_query",
            "total_fee": 5.0,
        },
    }
    in_memory_db.commit()

    facade = _StubFacade(in_memory_db)
    facade.attribution = AttributionService(facade)
    OrderReconcilerService(facade).apply_trade_pnl_if_possible(sell)

    assert sell.gross_pnl == pytest.approx(100.0)
    assert sell.net_pnl is None
    assert "realized_fee_coverage" not in sell.extra
