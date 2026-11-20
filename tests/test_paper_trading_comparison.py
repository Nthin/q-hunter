"""ComparisonService 单元测试（任务 #6 - B 部分）。

覆盖：
1. KPI 数值（cumulative_return / annualized / max_drawdown / current_drawdown
   / sharpe / win_day_rate / calmar）。
2. 共同期对齐（多 session 不同 started_at）。
3. 相对净值归一化（normalized_value[0] ≈ 1.0）。
4. baseline_equity = 0 fallback 到 initial_cash + warnings。
5. include_closed 行为（默认排除 + 显式包含）。
6. `compare_groups`：1 group 含 2 active + 1 closed，flag 切换返回 2 / 3。
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

import pytest

from app.services.paper_trading_comparison import (
    ComparisonService,
    compute_calmar,
    compute_cumulative_return,
    compute_current_drawdown,
    compute_daily_returns,
    compute_max_drawdown,
    compute_sharpe,
    compute_win_day_rate,
)

# ---------------------------------------------------------------------------
# 1. 纯函数 KPI 数值
# ---------------------------------------------------------------------------


class TestKPIPureFunctions:
    """对 7 个 KPI 纯函数做手算断言。"""

    def test_cumulative_return_basic(self):
        assert compute_cumulative_return([1.0, 1.1]) == pytest.approx(0.1)
        assert compute_cumulative_return([1.0, 0.9]) == pytest.approx(-0.1)

    def test_cumulative_return_edge_cases(self):
        assert compute_cumulative_return([]) is None
        assert compute_cumulative_return([1.0]) is None
        assert compute_cumulative_return([0.0, 1.0]) is None  # base=0

    def test_max_drawdown_basic(self):
        # 1.0 → 1.2 (peak) → 0.9 → 1.1：max_dd = (1.2 - 0.9) / 1.2 = 0.25
        assert compute_max_drawdown([1.0, 1.2, 0.9, 1.1]) == pytest.approx(0.25)

    def test_max_drawdown_zero_point_yields_full_drawdown(self):
        # 序列中混入 0 会直接产出 100% 回撤——上游必须过滤异常点
        assert compute_max_drawdown([1.0, 0.0, 1.0]) == pytest.approx(1.0)

    def test_max_drawdown_tiny_anomaly_point(self):
        # 0.113×peak 的异常点 → 0.887 回撤（session3 失真场景复现）
        assert compute_max_drawdown([1.0, 0.113, 0.954]) == pytest.approx(0.887)

    def test_current_drawdown_basic(self):
        # peak=1.2, last=1.1 → cur_dd = (1.2-1.1)/1.2
        assert compute_current_drawdown([1.0, 1.2, 0.9, 1.1]) == pytest.approx(
            (1.2 - 1.1) / 1.2
        )

    def test_daily_returns(self):
        assert compute_daily_returns([1.0, 1.1, 1.21]) == pytest.approx([0.1, 0.1])

    def test_sharpe_basic(self):
        # 等比序列 returns 完全相等（用 2 的幂避免浮点表示误差）
        # → std=0 → sharpe=None
        assert compute_sharpe([1.0, 2.0, 4.0]) is None
        # 简单序列：returns = [0.1, -0.05, 0.1]
        v = [1.0, 1.1, 1.045, 1.1495]
        sharpe = compute_sharpe(v)
        assert sharpe is not None
        returns = compute_daily_returns(v)
        mean = sum(returns) / len(returns)
        var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
        std = math.sqrt(var)
        expected = (mean - 0) / std * math.sqrt(252)
        assert sharpe == pytest.approx(expected)

    def test_win_day_rate(self):
        # returns: [0.1, -0.05, 0.1] → 2/3
        v = [1.0, 1.1, 1.045, 1.1495]
        assert compute_win_day_rate(v) == pytest.approx(2 / 3)

    def test_calmar_returns_none_when_mdd_zero(self):
        # 单调上升 → max_drawdown=0 → calmar=None
        v = [1.0, 1.1, 1.2]
        assert compute_calmar(v) is None


# ---------------------------------------------------------------------------
# 2-6. ComparisonService 端到端
# ---------------------------------------------------------------------------


class _StubFacade:
    """模拟 PaperTradingService facade，仅暴露 db 给 BasePaperSubService。"""

    def __init__(self, db):
        self.db = db


def _service_with_db(db) -> ComparisonService:
    return ComparisonService(_StubFacade(db))


def test_compare_sessions_relative_normalization_and_alignment(
    in_memory_db,
    make_session,
    make_daily_snapshots,
):
    # session A：2026-01-05 起步，5 天均匀上升
    s_a = make_session(initial_cash=100_000.0)
    make_daily_snapshots(
        s_a,
        [
            ("2026-01-05", 100_000),
            ("2026-01-06", 101_000),
            ("2026-01-07", 102_000),
            ("2026-01-08", 103_000),
            ("2026-01-09", 104_000),
        ],
    )
    # session B：started_at 晚一天 2026-01-06，4 天上升
    s_b = make_session(
        initial_cash=200_000.0,
        started_at=datetime(2026, 1, 6, tzinfo=timezone.utc),
    )
    make_daily_snapshots(
        s_b,
        [
            ("2026-01-06", 200_000),
            ("2026-01-07", 202_000),
            ("2026-01-08", 204_000),
            ("2026-01-09", 206_000),
        ],
    )

    svc = _service_with_db(in_memory_db)
    resp = svc.compare_sessions([s_a.id, s_b.id])

    # 共同期对齐：align_start = max(started_at) = 2026-01-06
    assert resp.align_start == "2026-01-06"
    assert resp.align_end == "2026-01-09"

    # 每条 series 长度都应该相同（对齐后均为 4 天）
    series_a = next(s for s in resp.series if s.session_id == s_a.id)
    series_b = next(s for s in resp.series if s.session_id == s_b.id)
    assert len(series_a.points) == 4
    assert len(series_b.points) == 4

    # 相对归一化：每条曲线第一个点的 normalized_value = portfolio_value / baseline
    assert series_a.points[0].normalized_value == pytest.approx(101_000 / 100_000)
    assert series_b.points[0].normalized_value == pytest.approx(200_000 / 200_000)

    # 默认 normalize='relative'
    assert resp.normalize == "relative"


def test_compare_sessions_kpis_match_manual(
    in_memory_db, make_session, make_daily_snapshots
):
    s = make_session(initial_cash=100_000.0)
    make_daily_snapshots(
        s,
        [
            ("2026-01-05", 100_000),
            ("2026-01-06", 110_000),
            ("2026-01-07", 99_000),
            ("2026-01-08", 121_000),
            ("2026-01-09", 110_000),
        ],
    )
    svc = _service_with_db(in_memory_db)
    resp = svc.compare_sessions([s.id])
    kpi = resp.kpis[0]
    # peak 序列：1.0, 1.1, 1.1, 1.21, 1.21；dd: 0, 0, (1.1-0.99)/1.1=0.1, 0, (1.21-1.10)/1.21≈0.0909
    assert kpi.max_drawdown == pytest.approx((1.1 - 0.99) / 1.1)
    assert kpi.current_drawdown == pytest.approx((1.21 - 1.10) / 1.21)
    # win_day_rate: returns=[+, -, +, -]，2 wins / 4 days = 0.5
    assert kpi.win_day_rate == pytest.approx(0.5)
    assert kpi.point_count == 5
    assert kpi.sharpe is not None  # 有变动序列，可计算


def test_zero_portfolio_value_snapshot_skipped_with_warning(
    in_memory_db, make_session, make_daily_snapshots
):
    s = make_session(initial_cash=100_000.0)
    make_daily_snapshots(
        s,
        [
            ("2026-01-05", 100_000),
            ("2026-01-06", 0),  # bridge 退化写入的异常快照
            ("2026-01-07", 98_000),
            ("2026-01-08", 95_400),
        ],
    )
    svc = _service_with_db(in_memory_db)
    resp = svc.compare_sessions([s.id])
    kpi = resp.kpis[0]
    series = resp.series[0]
    # 异常点被跳过：3 个有效点，max_dd 按有效序列计算而非 1.0
    assert kpi.point_count == 3
    assert len(series.points) == 3
    assert kpi.max_drawdown == pytest.approx((1.0 - 0.954) / 1.0)
    assert any("portfolio_value<=0" in w for w in resp.warnings)


def test_baseline_equity_zero_fallback_to_initial_cash(
    in_memory_db, make_session, make_daily_snapshots
):
    s = make_session(initial_cash=100_000.0, baseline_equity=0.0)
    make_daily_snapshots(
        s,
        [
            ("2026-01-05", 100_000),
            ("2026-01-06", 110_000),
        ],
    )
    svc = _service_with_db(in_memory_db)
    resp = svc.compare_sessions([s.id])
    series = resp.series[0]
    # baseline=0 fallback 到 initial_cash=100000
    assert series.points[0].normalized_value == pytest.approx(1.0)
    assert series.points[1].normalized_value == pytest.approx(1.1)
    # warnings 中应包含具体 session_id
    assert any(f"session_id={s.id}" in w for w in resp.warnings)


def test_baseline_zero_initial_zero_falls_back_to_absolute(
    in_memory_db, make_session, make_daily_snapshots
):
    s = make_session(initial_cash=0.0, baseline_equity=0.0)
    make_daily_snapshots(
        s,
        [
            ("2026-01-05", 100_000),
            ("2026-01-06", 110_000),
        ],
    )
    svc = _service_with_db(in_memory_db)
    resp = svc.compare_sessions([s.id])
    series = resp.series[0]
    # baseline 与 initial 都为 0 → 落到绝对值
    assert series.points[0].normalized_value == pytest.approx(100_000)
    assert series.points[1].normalized_value == pytest.approx(110_000)
    # warnings 包含「绝对值」或具体 session_id
    assert any(str(s.id) in w for w in resp.warnings)


def test_include_closed_default_excludes_and_warns(
    in_memory_db, make_session, make_daily_snapshots
):
    s_active = make_session(initial_cash=100_000.0)
    make_daily_snapshots(
        s_active,
        [("2026-01-05", 100_000), ("2026-01-06", 101_000)],
    )
    s_closed = make_session(
        initial_cash=100_000.0,
        status="closed",
        started_at=datetime(2026, 1, 5, tzinfo=timezone.utc),
    )
    make_daily_snapshots(s_closed, [("2026-01-05", 100_000), ("2026-01-06", 99_000)])

    svc = _service_with_db(in_memory_db)
    # 默认 include_closed=False → closed 被排除
    resp = svc.compare_sessions([s_active.id, s_closed.id])
    assert {ser.session_id for ser in resp.series} == {s_active.id}
    assert s_closed.id in resp.excluded_session_ids
    assert any("closed" in w for w in resp.warnings)

    # 开启后纳入
    resp2 = svc.compare_sessions([s_active.id, s_closed.id], include_closed=True)
    assert {ser.session_id for ser in resp2.series} == {s_active.id, s_closed.id}
    assert resp2.excluded_session_ids == []


def test_compare_groups_resolves_active_paused_only(
    in_memory_db, make_session, make_daily_snapshots, make_group
):
    g = make_group(name="grp-X")
    s_active = make_session(group=g, initial_cash=100_000.0)
    make_daily_snapshots(s_active, [("2026-01-05", 100_000)])
    s_paused = make_session(group=g, status="paused", initial_cash=100_000.0)
    make_daily_snapshots(s_paused, [("2026-01-05", 100_000)])
    s_closed = make_session(group=g, status="closed", initial_cash=100_000.0)
    make_daily_snapshots(s_closed, [("2026-01-05", 100_000)])

    svc = _service_with_db(in_memory_db)
    resp_default = svc.compare_groups([g.id])
    assert {ser.session_id for ser in resp_default.series} == {
        s_active.id,
        s_paused.id,
    }

    resp_with_closed = svc.compare_groups([g.id], include_closed=True)
    assert {ser.session_id for ser in resp_with_closed.series} == {
        s_active.id,
        s_paused.id,
        s_closed.id,
    }


def test_invalid_normalize_raises_value_error(in_memory_db, make_session):
    s = make_session()
    svc = _service_with_db(in_memory_db)
    with pytest.raises(ValueError):
        svc.compare_sessions([s.id], normalize="bogus")


def test_empty_session_ids_raises(in_memory_db):
    svc = _service_with_db(in_memory_db)
    with pytest.raises(ValueError):
        svc.compare_sessions([])


def test_all_closed_with_default_raises(
    in_memory_db, make_session, make_daily_snapshots
):
    s = make_session(status="closed", initial_cash=100_000.0)
    make_daily_snapshots(s, [("2026-01-05", 100_000)])
    svc = _service_with_db(in_memory_db)
    with pytest.raises(ValueError):
        svc.compare_sessions([s.id])


# 可比较样本必须冻结实际实现，不仅是配置标签。
def test_generation_separates_configuration_implementation_and_deployment(
    monkeypatch, in_memory_db, make_session
):
    from copy import deepcopy

    import app.services.paper_trading_generation as generation

    versions = {
        "implementation": {
            "status": "known",
            "behavior_source": {"sha256": "a" * 64},
            "data_source": {"sha256": "b" * 64},
        },
        "deployment": {"status": "known", "revision": "build-one"},
    }
    monkeypatch.setattr(generation, "runtime_versions", lambda: deepcopy(versions))
    session = make_session()
    first, changed = generation.ensure_session_config_generation(session)
    assert changed and first["schema_version"] == 2
    in_memory_db.commit()
    in_memory_db.expire_all()
    assert (
        generation.get_session_generation(session)["implementation"]
        == versions["implementation"]
    )
    assert generation.ensure_session_config_generation(session)[1] is False
    versions["deployment"]["revision"] = "build-two"
    same, _ = generation.ensure_session_config_generation(session)
    assert same["generation_id"] == first["generation_id"]
    assert (
        generation.generation_patch(session)["config_generation"]["deployment"][
            "revision"
        ]
        == "build-two"
    )
    versions["implementation"]["data_source"]["sha256"] = "c" * 64
    newer, changed = generation.ensure_session_config_generation(session)
    assert changed and newer["generation_id"] != first["generation_id"]
    assert newer["config_fingerprint"] == first["config_fingerprint"]
    in_memory_db.commit()
    in_memory_db.expire_all()
    assert (
        generation.get_session_generation(session)["fingerprint"]
        == newer["fingerprint"]
    )


def test_runtime_source_fingerprint_stable_across_independent_processes():
    import json
    import subprocess
    import sys

    code = "import json; from app.services.paper_trading_generation import runtime_versions; print(json.dumps(runtime_versions()['implementation'], sort_keys=True))"
    first = json.loads(subprocess.check_output([sys.executable, "-c", code], text=True))
    second = json.loads(
        subprocess.check_output([sys.executable, "-c", code], text=True)
    )
    assert first == second
    assert first["status"] == "known"
    assert first["behavior_source"]["file_count"] > 0
    assert first["data_source"]["file_count"] > 0


def test_runtime_versions_hashes_real_sources_and_reads_build_metadata(
    monkeypatch, tmp_path
):
    import json

    import app.services.paper_trading_generation as generation

    services = tmp_path / "app/services"
    data = services / "data"
    data.mkdir(parents=True)
    behavior = services / "paper_trading_intraday.py"
    behavior.write_text("behavior_v1 = True\n")
    data_file = data / "realtime_market.py"
    data_file.write_text("data_v1 = True\n")
    metadata = tmp_path / "app/build_metadata.json"
    metadata.write_text(
        json.dumps({"status": "known", "revision": "build-one", "dirty": False})
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            generation, "__file__", str(services / "paper_trading_generation.py")
        )
        generation.runtime_versions.cache_clear()
        try:
            first = generation.runtime_versions()
            assert first["implementation"]["status"] == "known"
            assert first["deployment"]["revision"] == "build-one"
            data_file.write_text("data_v2 = True\n")
            assert generation.runtime_versions() == first  # 单进程代码版本不随热改漂移
            generation.runtime_versions.cache_clear()  # 模拟重新初始化
            second = generation.runtime_versions()
            assert (
                first["implementation"]["behavior_source"]
                == second["implementation"]["behavior_source"]
            )
            assert (
                first["implementation"]["data_source"]
                != second["implementation"]["data_source"]
            )
            metadata.write_text(
                json.dumps({"status": "known", "revision": "build-two"})
            )
            generation.runtime_versions.cache_clear()
            third = generation.runtime_versions()
            assert third["implementation"] == second["implementation"]
            assert third["deployment"]["revision"] == "build-two"
        finally:
            generation.runtime_versions.cache_clear()


def test_daily_snapshot_and_comparison_with_registered_external_cash_flow(
    in_memory_db, make_group, make_session, make_daily_snapshots
):
    """已登记 +106,000 外部入金后：次日无交易快照不被误判退化、daily_return=0、drawdown 不跳变，
    历史行不改写，comparison 不把新本金 20 万套用旧历史曲线，close_session 不写伪收益率。
    """
    from types import SimpleNamespace
    from app.services.paper_trading_lifecycle import LifecycleService
    from app.services.paper_trading_snapshot import DecisionSnapshotService

    group = make_group("aggressive-cap-test")
    sess = make_session(
        group=group,
        status="active",
        baseline_equity=200_000.0,
        initial_cash=100_000.0,
        started_at=datetime(2026, 11, 12, 1, 30, tzinfo=timezone.utc),
    )
    sess.current_cash = 128_032.59
    sess.input_manifest = {
        "capital_events": [
            {
                "event_id": "QH-CAP-20261119",
                "effective_date": "2026-11-19",
                "applied_after_snapshot_trade_date": "2026-11-19",
                "effective_after_snapshot_trade_date": "2026-11-19",
                "new_principal_amount": 100_000.0,
                "reinvested_withdrawn_amount": 6_000.0,
                "total_cash_inflow": 106_000.0,
                "principal_before": 100_000.0,
                "principal_after": 200_000.0,
            }
        ]
    }
    snaps = make_daily_snapshots(
        sess,
        [("2026-11-18", 70_529.50), ("2026-11-19", 67_007.59)],
    )
    snap_18, snap_19 = snaps
    snap_18.drawdown = 0.8800
    snap_19.cash = 22_032.59
    snap_19.drawdown = 0.8860
    in_memory_db.commit()

    # 11-20 价格/持仓完全不变，仅含 +106,000 入金
    bridge_snap = {
        "total_assets": 173_007.59,
        "available_cash": 128_032.59,
        "market_value": 44_975.00,
        "positions": [
            {"symbol": "603859", "quantity": 100, "avg_cost": 34.44, "market_value": 44_975.00}
        ],
    }
    stub_svc = SimpleNamespace(
        db=in_memory_db,
        bridge=SimpleNamespace(get_account_snapshot=lambda: bridge_snap),
        reconciler=SimpleNamespace(load_local_positions=lambda _sid: {}),
        orders=SimpleNamespace(get_close_price=lambda _sym, _td: 10.0),
    )
    created = DecisionSnapshotService(stub_svc).create_daily_snapshot(sess, "2026-11-20")
    assert created["used_local_estimate"] is False
    assert created["net_external_cash_flow"] == pytest.approx(106_000.0)
    assert created["daily_return"] == pytest.approx(0.0, abs=1e-9)
    assert created["drawdown"] == pytest.approx(0.8860, abs=1e-6)

    # 再过一日 11-23 仍无交易：不重复加 106,000，daily_return 仍为 0，drawdown 仍为 0.8860
    created_23 = DecisionSnapshotService(stub_svc).create_daily_snapshot(
        sess, "2026-11-23"
    )
    assert created_23["used_local_estimate"] is False
    assert created_23["net_external_cash_flow"] == pytest.approx(0.0)
    assert created_23["daily_return"] == pytest.approx(0.0, abs=1e-9)
    assert created_23["drawdown"] == pytest.approx(0.8860, abs=1e-6)

    # 历史快照 11-19 原值未被改写
    in_memory_db.refresh(snap_19)
    assert snap_19.portfolio_value == pytest.approx(67_007.59)
    assert snap_19.drawdown == pytest.approx(0.8860)

    # comparison：11-18/11-19 使用历史本金 100,000（非 200,000），11-20 使用 200,000；
    # 跨现金流窗口标为 unadjusted_not_comparable 且百分比 KPI 置空。
    comp = ComparisonService(SimpleNamespace(db=in_memory_db)).compare_sessions(
        [sess.id], normalize="relative"
    )
    assert len(comp.series) == 1
    s_dto = comp.series[0]
    assert s_dto.comparable is False
    assert s_dto.cash_flow_status == "unadjusted_not_comparable"
    pts = {p.trade_date: p.normalized_value for p in s_dto.points}
    assert pts["2026-11-18"] == pytest.approx(70_529.50 / 100_000.0)
    assert pts["2026-11-19"] == pytest.approx(67_007.59 / 100_000.0)
    assert pts["2026-11-20"] == pytest.approx(173_007.59 / 200_000.0)
    assert comp.kpis[0].comparable is False
    assert comp.kpis[0].cumulative_return is None
    assert comp.kpis[0].max_drawdown is None
    assert any("QH-CAP-20261119" in w for w in comp.warnings)

    # close_session：存在外部现金流时不写入误导性 total_return / max_drawdown
    closed = LifecycleService(SimpleNamespace(db=in_memory_db)).close_session(sess.id)
    assert closed.status == "closed"
    assert closed.total_return is None
    assert closed.max_drawdown is None
