"""Phase B-8 测试：盘中可执行性下沉到 StrategyMeta。

覆盖 3 个层面：
1. 18 个策略 meta 的 `intraday_executable` / `intraday_required_lanes` 注解
   完全等价于拆分前 `paper_trading_intraday.py` 的 6 个硬编码 set 行为；
2. `strategy_runtime` 中 3 个新 helper 的语义：
   `intraday_strategies_need_lane` / `collect_intraday_strategies_blocked_by_disabled_lanes`
   / `filter_intraday_executable_strategy_codes`；
3. `paper_trading_intraday._load_intraday_strategies` / `_drop_strategies_for_disabled_lanes`
   等价于拆分前行为，包括 pytdx_enabled True/False 分支与 5 条 lane 的剖除组合。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.domain.strategies.base import StrategyStatus
from app.domain.strategies.registry import get_registry
from app.services.paper_trading_intraday import (
    _drop_strategies_for_disabled_lanes,
    _load_intraday_strategies,
)
from app.services.strategy_runtime import (
    collect_intraday_strategies_blocked_by_disabled_lanes,
    filter_intraday_executable_strategy_codes,
    intraday_strategies_need_lane,
)


# ---------------------------------------------------------------------------
# 1. 元数据注解层 ―― 锁死与拆分前 6 个硬编码 set 等价的并集语义
# ---------------------------------------------------------------------------

# 拆分前 paper_trading_intraday.py L54-76 的 6 个 set，作为黄金真值锁死注解。
# 注：index_rebalance 在拆分前同时通过 `_EVENT|_NORTHBOUND` 触发 events 拉取，
# 但仅按 northbound 进入剖除集合；新设计将其统一到 ("northbound","events")
# 双 lane 必需，是“事实更严格”但功能等价的清理。
_LEGACY_BASE = {"opening_auction_continuation", "false_breakout_trap"}
_LEGACY_EXTENDED = {
    "hidden_accumulation",
    "high_distribution_divergence",
    "machine_oscillation_harvest",
    # Phase B-12（2026-05-08）：tail_execution_continuation 升级为盘中策略，
    # intraday_executable=True + intraday_required_lanes=("minute_bars",)，
    # 加入 EXTENDED 集合（minute_bars lane 被禁用时一并剖除）。
    "tail_execution_continuation",
}
_LEGACY_EVENT = {"announcement_event", "regulatory_risk_suppression"}
_LEGACY_NORTHBOUND = {"index_rebalance", "northbound_flow"}
_LEGACY_DRAGON_TIGER = {"dragon_tiger"}
_LEGACY_SECTOR = {"sector_leader_diffusion"}

_LEGACY_INTRADAY_UNION = (
    _LEGACY_BASE
    | _LEGACY_EXTENDED
    | _LEGACY_EVENT
    | _LEGACY_NORTHBOUND
    | _LEGACY_DRAGON_TIGER
    | _LEGACY_SECTOR
)

# 2026-05-08 整改：index_rebalance 因数据源长期不可用，status 由 ENABLED 降级为
# EXPERIMENTAL；2026-07-26 northbound_flow 因双源上游硬下线正式退役为 DISABLED
# （详见 app/domain/strategies/registry.py 顶部 docstring）。
# 两者均保留 intraday_executable=True / intraday_required_lanes 注解，便于恢复时一行回滚；
# 但当前 enabled 集合需要从 _LEGACY_INTRADAY_UNION 中减去 _LEGACY_NORTHBOUND。
_DATA_SOURCE_UNAVAILABLE_INTRADAY = _LEGACY_NORTHBOUND
_RETIRED_INTRADAY = {"northbound_flow"}
_DEGRADED_INTRADAY = _DATA_SOURCE_UNAVAILABLE_INTRADAY - _RETIRED_INTRADAY
_CURRENT_ENABLED_INTRADAY_UNION = _LEGACY_INTRADAY_UNION - _DATA_SOURCE_UNAVAILABLE_INTRADAY


def test_intraday_executable_set_matches_legacy_union():
    """所有拆分前出现在任一 set 中的策略，新版 meta 必须 intraday_executable=True；
    其余 enabled 策略必须 intraday_executable=False（否则会引入新的盘中执行行为）。

    2026-05-08 整改后：northbound_flow / index_rebalance 已降级为 experimental，
    因此 enabled_intraday 集合 = _CURRENT_ENABLED_INTRADAY_UNION（= _LEGACY_INTRADAY_UNION - _DATA_SOURCE_UNAVAILABLE_INTRADAY），
    而 experimental_intraday 应等于 _DATA_SOURCE_UNAVAILABLE_INTRADAY（保留 intraday_executable=True 便于恢复）。
    """
    reg = get_registry()
    enabled_intraday: set[str] = set()
    enabled_not_intraday: set[str] = set()
    experimental_intraday: set[str] = set()
    for meta in reg.list_all():
        is_enabled = meta.status == StrategyStatus.ENABLED
        if is_enabled and meta.intraday_executable:
            enabled_intraday.add(meta.code)
        elif is_enabled and not meta.intraday_executable:
            enabled_not_intraday.add(meta.code)
        elif not is_enabled and meta.intraday_executable:
            experimental_intraday.add(meta.code)

    assert enabled_intraday == _CURRENT_ENABLED_INTRADAY_UNION, (
        f"intraday_executable enabled 集合与当前预期不一致：\n"
        f"  仅在实际中: {sorted(enabled_intraday - _CURRENT_ENABLED_INTRADAY_UNION)}\n"
        f"  仅在预期中: {sorted(_CURRENT_ENABLED_INTRADAY_UNION - enabled_intraday)}"
    )
    # 拆分前明确不参与盘中的 enabled 策略（现仅剩 crowded_momentum_terminal：1d 纯日线规避）。
    # tail_execution_continuation 从 2026-05-08 Phase B-12 起升级为盘中策略（intraday_executable=True）。
    assert enabled_not_intraday == {
        "crowded_momentum_terminal",
    }
    # experimental_intraday 仅允许 _DATA_SOURCE_UNAVAILABLE_INTRADAY（2026-05-08 整改保留 intraday_executable）；
    # 其他 tick/L2 类 experimental 默认 intraday_executable=False，避免误启用。
    assert experimental_intraday == _DATA_SOURCE_UNAVAILABLE_INTRADAY, (
        f"experimental_intraday 应等于 _DATA_SOURCE_UNAVAILABLE_INTRADAY，但实际：{sorted(experimental_intraday)}"
    )


def test_data_source_unavailable_strategies_are_experimental():
    """回归测试：northbound_flow / index_rebalance 都不得回到 ENABLED，
    避免重新引入"以 ENABLED 形态占用策略组合权重"的回归。

    - index_rebalance：2026-05-08 整改降级为 EXPERIMENTAL（data_source_unavailable），
      主链恢复后可恢复 ENABLED；
    - northbound_flow：2026-07-26 正式退役为 DISABLED（northbound_source_retired，
      雪球 / EM 双源均上游硬下线，实测不可恢复）。

    若数据源恢复并且决定恢复 ENABLED：
    1. 在 app/domain/strategies/registry.py 中将 status 改回 ENABLED；
    2. 同步更新 docs/common/architecture.md 顶部止血公告 2 / 13.2 节 / 6.1 节；
    3. 更新 docs/common/group-recommendations.md 三组 JSON 入参；
    4. 更新 docs/datasource/data-source-registry.md 顶部 banner 与第二节表格；
    5. 删除/更新本测试与 _DATA_SOURCE_UNAVAILABLE_INTRADAY 常量。
    """
    reg = get_registry()
    for code in _DATA_SOURCE_UNAVAILABLE_INTRADAY:
        meta = reg.get_meta(code)
        assert meta is not None, f"{code} 必须在注册表中"
        assert meta.status != StrategyStatus.ENABLED, (
            f"{code} 不得回到 ENABLED 状态；"
            f"恢复 ENABLED 前请按本测试 docstring 的 5 步同步全部上下游文档。"
        )
        if code in _RETIRED_INTRADAY:
            assert meta.status == StrategyStatus.DISABLED, (
                f"{code} 已正式退役，必须保持 DISABLED 状态。"
            )
            # description 必须明确标记退役原因，避免被静默改回。
            assert "northbound_source_retired" in meta.description.lower(), (
                f"{code} description 必须包含 'northbound_source_retired' 字样以标注退役原因。"
            )
        else:
            assert meta.status == StrategyStatus.EXPERIMENTAL, (
                f"{code} 必须保持 EXPERIMENTAL 状态（2026-05-08 整改：data_source_unavailable）。"
            )
            assert "data_source_unavailable" in meta.description.lower(), (
                f"{code} description 必须包含 'data_source_unavailable' 字样以标注下架原因。"
            )


def test_required_lane_annotation_matches_legacy_drop_semantics():
    """对每个 lane，新版按 `intraday_required_lanes` 计算的剖除集
    必须是“拆分前 set 剖除集合”的超集；index_rebalance 例外（事实更严格）。"""
    reg = get_registry()

    expected_drop_by_lane = {
        "events": _LEGACY_EVENT,
        "northbound": _LEGACY_NORTHBOUND,
        "dragon_tiger": _LEGACY_DRAGON_TIGER,
        "sector_data": _LEGACY_SECTOR,
        "minute_bars": _LEGACY_EXTENDED,
    }

    for lane, expected_subset in expected_drop_by_lane.items():
        new_drop_set = {
            m.code
            for m in reg.list_all()
            if lane in m.intraday_required_lanes
        }
        # 新集合必须包含拆分前对应集合（向后兼容）
        missing = expected_subset - new_drop_set
        assert not missing, f"lane={lane} 新集合缺失拆分前剖除策略: {sorted(missing)}"

    # events lane 的额外严格性：index_rebalance 现在也在 events drop 集合（事实清理）
    events_drop = {
        m.code for m in reg.list_all() if "events" in m.intraday_required_lanes
    }
    assert "index_rebalance" in events_drop


def test_required_lanes_subset_of_known_lanes():
    """所有声明的 lane 必须在已知 5 lane 列表内，避免拼写错误。"""
    reg = get_registry()
    known_lanes = {
        "minute_bars",
        "events",
        "northbound",
        "dragon_tiger",
        "sector_data",
    }
    for meta in reg.list_all():
        unknown = set(meta.intraday_required_lanes) - known_lanes
        assert not unknown, f"{meta.code} 含未知 lane: {sorted(unknown)}"


# ---------------------------------------------------------------------------
# 2. strategy_runtime helper 层
# ---------------------------------------------------------------------------


def test_intraday_strategies_need_lane_basic():
    reg = get_registry()
    # announcement_event 显式需要 events lane
    assert intraday_strategies_need_lane(reg, ["announcement_event"], "events") is True
    # northbound_flow 不直接需要 events
    assert (
        intraday_strategies_need_lane(reg, ["northbound_flow"], "events") is False
    )
    # index_rebalance 在新设计中同时需要 northbound + events
    assert intraday_strategies_need_lane(reg, ["index_rebalance"], "events") is True
    assert (
        intraday_strategies_need_lane(reg, ["index_rebalance"], "northbound") is True
    )
    # 非法 / 未知 code 应被静默跳过，不抛异常
    assert intraday_strategies_need_lane(reg, ["__nonexistent__"], "events") is False
    # 空 codes
    assert intraday_strategies_need_lane(reg, [], "events") is False


def test_intraday_strategies_need_lane_replaces_legacy_event_check():
    """模拟拆分前 `need_events = strategies & (_EVENT | _NORTHBOUND)` 的关键场景。"""
    reg = get_registry()
    # 仅 northbound_flow 加载：拆分前会触发 events 拉取（通过 _NORTHBOUND 集合误触发）；
    # 新版精确判定为 False（northbound_flow 不依赖 events）。
    assert (
        intraday_strategies_need_lane(reg, ["northbound_flow"], "events") is False
    )
    # 加上 index_rebalance：events 又重新被需要
    assert (
        intraday_strategies_need_lane(
            reg, ["northbound_flow", "index_rebalance"], "events"
        )
        is True
    )


def test_collect_blocked_by_disabled_lanes_single_lane():
    reg = get_registry()
    codes = list(_LEGACY_INTRADAY_UNION)
    # northbound 被禁：northbound_flow + index_rebalance 应被剖除
    blocked = collect_intraday_strategies_blocked_by_disabled_lanes(
        reg, codes, ["northbound"]
    )
    assert blocked == {"northbound_flow", "index_rebalance"}

    # events 被禁：announcement_event + regulatory_risk_suppression + index_rebalance 应被剖除
    blocked = collect_intraday_strategies_blocked_by_disabled_lanes(
        reg, codes, ["events"]
    )
    assert blocked == {
        "announcement_event",
        "regulatory_risk_suppression",
        "index_rebalance",
    }

    # dragon_tiger 被禁：仅 dragon_tiger 策略
    blocked = collect_intraday_strategies_blocked_by_disabled_lanes(
        reg, codes, ["dragon_tiger"]
    )
    assert blocked == {"dragon_tiger"}

    # sector_data 被禁：仅 sector_leader_diffusion
    blocked = collect_intraday_strategies_blocked_by_disabled_lanes(
        reg, codes, ["sector_data"]
    )
    assert blocked == {"sector_leader_diffusion"}

    # minute_bars 被禁：3 个 EXTENDED 策略（required_lanes 维度，data_dependencies 兜底
    # 在 _drop_strategies_for_disabled_lanes 处理）
    blocked = collect_intraday_strategies_blocked_by_disabled_lanes(
        reg, codes, ["minute_bars"]
    )
    assert blocked == _LEGACY_EXTENDED


def test_collect_blocked_by_disabled_lanes_multiple_lanes():
    reg = get_registry()
    codes = list(_LEGACY_INTRADAY_UNION)
    blocked = collect_intraday_strategies_blocked_by_disabled_lanes(
        reg, codes, ["northbound", "events"]
    )
    # 并集
    assert blocked == {
        "northbound_flow",
        "index_rebalance",  # 同时命中两条 lane
        "announcement_event",
        "regulatory_risk_suppression",
    }


def test_collect_blocked_by_disabled_lanes_empty_or_missing():
    reg = get_registry()
    # 空 disabled_lanes
    assert (
        collect_intraday_strategies_blocked_by_disabled_lanes(
            reg, ["announcement_event"], []
        )
        == set()
    )
    # 未知 lane（不该匹配任何策略）
    assert (
        collect_intraday_strategies_blocked_by_disabled_lanes(
            reg, ["announcement_event"], ["__nonexistent__"]
        )
        == set()
    )
    # 未知 code
    assert (
        collect_intraday_strategies_blocked_by_disabled_lanes(
            reg, ["__nonexistent__"], ["events"]
        )
        == set()
    )


def test_filter_intraday_executable_strategy_codes():
    reg = get_registry()
    all_enabled = [m.code for m in reg.list_all() if m.status == StrategyStatus.ENABLED]

    # 不施加 lane 约束：等价于过滤 intraday_executable=True。
    # 2026-05-08 整改后 all_enabled 已不含 northbound_flow / index_rebalance（status=EXPERIMENTAL），
    # 因此结果等于 _CURRENT_ENABLED_INTRADAY_UNION。
    result = filter_intraday_executable_strategy_codes(reg, all_enabled)
    assert set(result) == _CURRENT_ENABLED_INTRADAY_UNION

    # available_lanes={} 时只允许 BASE（无 required lane 的策略）
    result = filter_intraday_executable_strategy_codes(
        reg, all_enabled, available_lanes=[]
    )
    assert set(result) == _LEGACY_BASE

    # 仅 minute_bars 可用：BASE + EXTENDED
    result = filter_intraday_executable_strategy_codes(
        reg, all_enabled, available_lanes=["minute_bars"]
    )
    assert set(result) == _LEGACY_BASE | _LEGACY_EXTENDED

    # 全部 lane 可用：等价于 intraday_executable=True；同样按 _CURRENT_ENABLED_INTRADAY_UNION 期望。
    result = filter_intraday_executable_strategy_codes(
        reg,
        all_enabled,
        available_lanes=[
            "minute_bars",
            "events",
            "northbound",
            "dragon_tiger",
            "sector_data",
        ],
    )
    assert set(result) == _CURRENT_ENABLED_INTRADAY_UNION

    # 保留入参顺序
    # tail_execution_continuation 自 Phase B-12 起 intraday_executable=True + required_lanes=("minute_bars",)；
    # 未指定 available_lanes 时应通过过滤；保留入参顺序。
    ordered = filter_intraday_executable_strategy_codes(
        reg, ["false_breakout_trap", "tail_execution_continuation", "opening_auction_continuation"]
    )
    assert ordered == [
        "false_breakout_trap",
        "tail_execution_continuation",
        "opening_auction_continuation",
    ]


# ---------------------------------------------------------------------------
# 3. paper_trading_intraday._load_intraday_strategies / _drop_strategies_for_disabled_lanes
# ---------------------------------------------------------------------------


def _make_member(code: str, enabled: bool = True, weight: float = 1.0):
    return SimpleNamespace(
        strategy_code=code,
        enabled=enabled,
        weight=weight,
        params_override=None,
    )


def _make_service(*, pytdx_enabled: bool = True):
    """构造一个最小化 service stub（仅暴露 _load_intraday_strategies / _drop_strategies_for_disabled_lanes 用到的 API）。"""
    registry = get_registry()
    realtime_provider = SimpleNamespace(pytdx_enabled=pytdx_enabled)
    return SimpleNamespace(
        registry=registry,
        _get_realtime_market_provider=lambda: realtime_provider,
    )


def test_load_intraday_strategies_pytdx_enabled():
    """pytdx_enabled=True：所有 enabled 且 intraday-executable 的策略均允许加载。

    2026-05-08 整改后：传入 _LEGACY_INTRADAY_UNION（11 个，含 2 个被降级的策略）作为 members，
    `_load_intraday_strategies` 内通过 `meta.status == StrategyStatus.ENABLED` 自动剔除
    northbound_flow / index_rebalance，最终 strategies 为 _CURRENT_ENABLED_INTRADAY_UNION（9 个）。
    """
    service = _make_service(pytdx_enabled=True)
    members = [_make_member(c) for c in _LEGACY_INTRADAY_UNION]
    strategies, weights, params = _load_intraday_strategies(service, members)
    assert set(strategies.keys()) == _CURRENT_ENABLED_INTRADAY_UNION
    assert set(weights.keys()) == _CURRENT_ENABLED_INTRADAY_UNION
    assert set(params.keys()) == _CURRENT_ENABLED_INTRADAY_UNION
    # 显式校验两个 data_source_unavailable 策略未被加载（即使在 members 中）。
    assert _DATA_SOURCE_UNAVAILABLE_INTRADAY.isdisjoint(strategies.keys())


def test_load_intraday_strategies_pytdx_disabled():
    """pytdx_enabled=False：4 个 EXTENDED 策略（minute_bars required）被排除。

    2026-05-08 整改后：northbound_flow / index_rebalance 也因 status=EXPERIMENTAL 被剔除；
    Phase B-12 起 tail_execution_continuation 加入 EXTENDED 集合（intraday_required_lanes=("minute_bars",)）；
    因此 expected = _CURRENT_ENABLED_INTRADAY_UNION - _LEGACY_EXTENDED（4 个）。
    """
    service = _make_service(pytdx_enabled=False)
    members = [_make_member(c) for c in _LEGACY_INTRADAY_UNION]
    strategies, _, _ = _load_intraday_strategies(service, members)
    expected = _CURRENT_ENABLED_INTRADAY_UNION - _LEGACY_EXTENDED
    assert set(strategies.keys()) == expected


def test_load_intraday_strategies_excludes_non_intraday_and_disabled_members():
    """非 intraday_executable 策略（如 crowded_momentum_terminal）以及 enabled=False 的 member 都应被排除。

    注：Phase B-12 起 tail_execution_continuation 已升级为盘中策略（intraday_executable=True）。
    """
    service = _make_service(pytdx_enabled=True)
    members = [
        _make_member("opening_auction_continuation", enabled=True),
        _make_member("tail_execution_continuation", enabled=True),  # Phase B-12 后盘中可执行
        _make_member("crowded_momentum_terminal", enabled=True),  # intraday=False（1d 纯日线）
        _make_member("false_breakout_trap", enabled=False),  # member.enabled=False
        _make_member("impact_sweep_recovery", enabled=True),  # status!=ENABLED
        _make_member("__unknown__", enabled=True),
    ]
    strategies, _, _ = _load_intraday_strategies(service, members)
    assert set(strategies.keys()) == {
        "opening_auction_continuation",
        "tail_execution_continuation",
    }


def test_load_intraday_strategies_preserves_member_metadata():
    """member 元数据（weight / params_override）应在加载后保持原值。

    2026-05-08 整改前用 northbound_flow 演示；整改后 northbound_flow 已变 EXPERIMENTAL
    会被自动剔除，因此改用仍为 ENABLED 的 dragon_tiger。
    """
    service = _make_service(pytdx_enabled=True)
    member = SimpleNamespace(
        strategy_code="dragon_tiger",
        enabled=True,
        weight=0.42,
        params_override={"min_net_buy_m": 1234},
    )
    strategies, weights, params = _load_intraday_strategies(service, [member])
    assert "dragon_tiger" in strategies
    assert weights["dragon_tiger"] == pytest.approx(0.42)
    assert params["dragon_tiger"] == {"min_net_buy_m": 1234}


def test_load_intraday_strategies_skips_data_source_unavailable():
    """2026-05-08 整改回归：member 中含 data_source_unavailable 策略时，加载时应被自动跳过。

    与 `test_data_source_unavailable_strategies_are_experimental` 配对：前者守 meta，
    本测试守 paper_trading_intraday._load_intraday_strategies 的 status 过滤行为。
    """
    service = _make_service(pytdx_enabled=True)
    members = [
        _make_member("opening_auction_continuation", enabled=True, weight=1.0),
        _make_member("northbound_flow", enabled=True, weight=2.0),  # status=EXPERIMENTAL，应被跳过
        _make_member("index_rebalance", enabled=True, weight=3.0),  # status=EXPERIMENTAL，应被跳过
    ]
    strategies, weights, params = _load_intraday_strategies(service, members)
    assert set(strategies.keys()) == {"opening_auction_continuation"}
    assert "northbound_flow" not in weights
    assert "index_rebalance" not in weights


def _bootstrap_loaded(*, pytdx_enabled: bool = True):
    """一次性把所有 enabled & intraday-executable 策略都加载好，作为 drop 测试的输入。

    2026-05-08 整改后：northbound_flow / index_rebalance 在 _load_intraday_strategies 内
    被自动剔除（status=EXPERIMENTAL）；Phase B-12 起 tail_execution_continuation 加入
    enabled intraday 集合，最终 strategies 数量 = _CURRENT_ENABLED_INTRADAY_UNION（10 个）。
    """
    service = _make_service(pytdx_enabled=pytdx_enabled)
    members = [_make_member(c) for c in _LEGACY_INTRADAY_UNION]
    strategies, weights, params = _load_intraday_strategies(service, members)
    return service, strategies, weights, params


def test_drop_strategies_for_disabled_lanes_no_lanes():
    service, strategies, weights, params = _bootstrap_loaded()
    before = set(strategies.keys())
    removed = _drop_strategies_for_disabled_lanes(
        service, strategies, weights, params, ()
    )
    assert removed == set()
    assert set(strategies.keys()) == before


def test_drop_strategies_for_disabled_lanes_events():
    service, strategies, weights, params = _bootstrap_loaded()
    removed = _drop_strategies_for_disabled_lanes(
        service, strategies, weights, params, ("events",)
    )
    # events 剖除 = announcement_event + regulatory_risk_suppression。
    # 2026-05-08 整改前还包含 index_rebalance（双 lane 必需），但其已 EXPERIMENTAL 不会进入 strategies。
    assert removed == {
        "announcement_event",
        "regulatory_risk_suppression",
    }
    for code in removed:
        assert code not in strategies and code not in weights and code not in params


def test_drop_strategies_for_disabled_lanes_northbound():
    """2026-05-08 整改后：northbound_flow / index_rebalance 都已 EXPERIMENTAL，不会被加载到 strategies；
    因此 northbound lane 被禁后 removed 为空集（无可剖除策略）。"""
    service, strategies, weights, params = _bootstrap_loaded()
    removed = _drop_strategies_for_disabled_lanes(
        service, strategies, weights, params, ("northbound",)
    )
    assert removed == set()


def test_drop_strategies_for_disabled_lanes_dragon_tiger():
    service, strategies, weights, params = _bootstrap_loaded()
    removed = _drop_strategies_for_disabled_lanes(
        service, strategies, weights, params, ("dragon_tiger",)
    )
    assert removed == {"dragon_tiger"}


def test_drop_strategies_for_disabled_lanes_sector_data():
    service, strategies, weights, params = _bootstrap_loaded()
    removed = _drop_strategies_for_disabled_lanes(
        service, strategies, weights, params, ("sector_data",)
    )
    assert removed == {"sector_leader_diffusion"}


def test_drop_strategies_for_disabled_lanes_minute_bars():
    """minute_bars 剖除涵盖 EXTENDED 策略 + 任何 data_dependencies 包含 minute_bars 的策略。
    在当前注册表中，EXTENDED 集合（含 Phase B-12 加入的 tail_execution_continuation）
    的 data_dependencies 都包含 minute_bars，最终结果与 EXTENDED 集合一致。"""
    service, strategies, weights, params = _bootstrap_loaded(pytdx_enabled=True)
    removed = _drop_strategies_for_disabled_lanes(
        service, strategies, weights, params, ("minute_bars",)
    )
    assert removed == _LEGACY_EXTENDED


def test_drop_strategies_for_disabled_lanes_multiple_lanes_union():
    """events + dragon_tiger 双 lane 被禁。2026-05-08 整改后 index_rebalance 不在 strategies，
    因此 union 中只剩 events 类的 announcement_event / regulatory_risk_suppression + dragon_tiger 自身。"""
    service, strategies, weights, params = _bootstrap_loaded()
    removed = _drop_strategies_for_disabled_lanes(
        service, strategies, weights, params, ("events", "dragon_tiger")
    )
    assert removed == {
        "announcement_event",
        "regulatory_risk_suppression",
        "dragon_tiger",
    }


def test_drop_strategies_for_disabled_lanes_idempotent():
    """同一组 disabled lanes 二次调用应安全返回空集（已被剖除的策略不会再次出现）。

    2026-05-08 整改后 northbound lane 已无可剖除策略（两个策略都 EXPERIMENTAL，不在 strategies），
    本测试改用 events lane 演示幂等性（剖除 announcement_event + regulatory_risk_suppression）。
    """
    service, strategies, weights, params = _bootstrap_loaded()
    first = _drop_strategies_for_disabled_lanes(
        service, strategies, weights, params, ("events",)
    )
    second = _drop_strategies_for_disabled_lanes(
        service, strategies, weights, params, ("events",)
    )
    assert first == {"announcement_event", "regulatory_risk_suppression"}
    assert second == set()


def test_drop_strategies_for_disabled_lanes_pytdx_disabled_environment():
    """pytdx 关闭时 EXTENDED 不会被加载，minute_bars 被禁也不应试图剖除它们。"""
    service, strategies, weights, params = _bootstrap_loaded(pytdx_enabled=False)
    # 确认 EXTENDED 没被加载
    assert _LEGACY_EXTENDED.isdisjoint(strategies.keys())
    removed = _drop_strategies_for_disabled_lanes(
        service, strategies, weights, params, ("minute_bars",)
    )
    # 没有任何策略需要 minute_bars，所以 removed 为空
    assert removed == set()
