"""默认策略组 main_money_flow 成员迁移（plan §5.7，幂等）。

背景：``main_money_flow``（主力资金趋势跟随）新增并 ENABLED 后，默认三个
生产策略组需要加入该成员才能真正进入候选池/评估链路（公平排序候选池只取
包含 main_money_flow 且成员 enabled 的策略组，plan §5.6）。

迁移动作（每个默认组一次，幂等）：
1. 已存在 ``main_money_flow`` 成员 → 跳过（含被手动禁用的成员，不重插，
   避免撞 (group_id, strategy_code) 唯一约束）；
2. 新增 ``main_money_flow`` 成员：初始 weight 沿用现有 ``northbound_flow``
   成员 weight（缺失时用方案 §5.3 初始值）；params_override 使用方案 §5.3
   各档覆盖参数（保守 500/0.90、均衡 300/0.80、激进 200/0.70，2026-08-03
   噪声地板裁决）；
3. 旧 ``northbound_flow`` 成员置 ``enabled=False, weight=0``（保留历史归因，
   不删除成员记录）。

只动 ``strategy_group_members`` 当前表，不触碰旧 session 的冻结 group_snapshot
（快照模式保证历史 session 不受影响）。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from app.db.engine import SessionLocal
from app.db.models import StrategyGroup, StrategyGroupMember
from app.services.strategy_group_service import (
    _normalize_params_override,
    _validate_params_override,
    _validate_strategy_enabled,
)

logger = logging.getLogger("stockdb_mcp_group_migration")

_MAIN_MONEY_FLOW_CODE = "main_money_flow"
_NORTHBOUND_FLOW_CODE = "northbound_flow"

# 默认生产策略组名称（与 docs/common/group-recommendations.md 推荐组一致）
_DEFAULT_MAIN_GROUP_NAMES = ("保守型主策略组", "均衡型主策略组", "激进型主策略组")

# plan §5.3 初始覆盖参数（2026-08-03 裁决：噪声地板 500/300/200，替代旧 2600/800/300）
_GROUP_MAIN_MONEY_FLOW_PARAMS: dict[str, dict[str, Any]] = {
    "保守型主策略组": {
        "main_net_inflow_min": 500,
        "cross_section_pct_min": 0.90,
        "weight": 1.4,
    },
    "均衡型主策略组": {
        "main_net_inflow_min": 300,
        "cross_section_pct_min": 0.80,
        "weight": 1.1,
    },
    "激进型主策略组": {
        "main_net_inflow_min": 200,
        "cross_section_pct_min": 0.70,
        "weight": 1.3,
    },
}

# 三组 action_policy.min_triggered_hunts_for_open 目标值（2026-08-03 裁决②：
# 靠 ≥2 拦住 main_money_flow 单策略独立开仓；均衡组 absolute_contribution 下取 2）
_GROUP_MIN_TRIGGERED_FOR_OPEN: dict[str, int] = {
    "保守型主策略组": 3,
    "均衡型主策略组": 2,
    "激进型主策略组": 2,
}


def _ensure_min_triggered_hunts_for_open(policy: dict[str, Any], target: int) -> bool:
    """幂等补 action_policy.min_triggered_hunts_for_open >= target；已满足返回 False。"""
    current = policy.get("min_triggered_hunts_for_open")
    try:
        if int(current) >= target:
            return False
    except (TypeError, ValueError):
        pass
    policy["min_triggered_hunts_for_open"] = target
    return True


def migrate_default_groups_add_main_money_flow(
    db: Session | None = None,
) -> dict[str, Any]:
    """幂等迁移默认三个生产策略组，新增 ``main_money_flow`` 成员。

    返回摘要：``{"migrated": [group_name...], "skipped": [...],
    "updated_policy": [group_name...], "errors": [...]}``。
    """
    owns_session = db is None
    session = db or SessionLocal()
    try:
        _validate_strategy_enabled(_MAIN_MONEY_FLOW_CODE)
    except ValueError as exc:
        if owns_session:
            session.close()
        return {
            "migrated": [],
            "skipped": [],
            "updated_policy": [],
            "errors": [str(exc)],
        }
    except Exception:
        # 评审修订 P2-2：非 ValueError 异常也必须关 session，不能泄漏
        if owns_session:
            session.close()
        raise

    migrated: list[str] = []
    skipped: list[str] = []
    updated_policy: list[str] = []
    errors: list[str] = []
    try:
        groups = (
            session.query(StrategyGroup)
            .filter(StrategyGroup.name.in_(_DEFAULT_MAIN_GROUP_NAMES))
            .all()
        )
        found_names = {g.name for g in groups}
        for expected in _DEFAULT_MAIN_GROUP_NAMES:
            if expected not in found_names:
                skipped.append(f"{expected}(组不存在，跳过)")
                logger.warning(
                    "策略组迁移：期望组 %s 不存在（可能已改名），policy 未补", expected
                )
        for group in groups:
            # 事务边界（评审修订 P1-E）：每组独立 commit；循环内失败只回滚本组，
            # 不把前几组已提交的更改一起丢掉，migrated 列表不再谎报
            try:
                # 裁决②（2026-08-03）：幂等补 min_triggered_hunts_for_open
                # （保守 3 / 均衡 2 / 激进 2），缺省或 < 该组 target 时补齐，
                # 已满足不降级；
                # 独立于成员迁移，任何路径（含成员已存在 continue）都执行。
                # 评审修订 P1-A：policy_changed 必须显式 commit——get_db 只 close
                # 不 commit，"仅 add 不 commit" 在重跑路径（nb 已禁用）会静默丢失
                policy = dict(group.action_policy or {})
                policy_changed = _ensure_min_triggered_hunts_for_open(
                    policy, _GROUP_MIN_TRIGGERED_FOR_OPEN.get(group.name, 2)
                )
                if policy_changed:
                    group.action_policy = policy
                    session.add(group)

                members = (
                    session.query(StrategyGroupMember)
                    .filter(StrategyGroupMember.group_id == group.id)
                    .all()
                )
                by_code = {m.strategy_code: m for m in members}

                existing = by_code.get(_MAIN_MONEY_FLOW_CODE)
                if existing is not None:
                    # 幂等（评审修订 P1-D）：成员存在即跳过（含被手动禁用的成员），
                    # 不重插避免撞 (group_id, strategy_code) 唯一约束；
                    # 评审修订 P2-1：即使成员已存在，迁移动作 3（禁用并清零
                    # northbound_flow）仍要执行，否则手工先插过成员的库 nb 永不禁用
                    nb_member = by_code.get(_NORTHBOUND_FLOW_CODE)
                    nb_changed = nb_member is not None and nb_member.enabled
                    if nb_changed:
                        nb_member.enabled = False
                        nb_member.weight = 0.0
                    if policy_changed or nb_changed:
                        session.commit()
                    if nb_changed:
                        skipped.append(
                            f"{group.name}(main_money_flow 已存在，已补禁 nb)"
                        )
                    elif existing.enabled:
                        skipped.append(f"{group.name}(main_money_flow 已存在)")
                    else:
                        skipped.append(
                            f"{group.name}(main_money_flow 存在但被禁用，跳过不重插)"
                        )
                    if policy_changed:
                        updated_policy.append(group.name)
                    continue

                # 初始 weight：沿用现有 northbound_flow 成员 weight（plan §5.7）
                nb_member = by_code.get(_NORTHBOUND_FLOW_CODE)
                fallback = _GROUP_MAIN_MONEY_FLOW_PARAMS.get(group.name, {})
                inherited_weight = (
                    float(getattr(nb_member, "weight", 0.0))
                    if nb_member is not None
                    else 0.0
                )
                weight = (
                    inherited_weight
                    if inherited_weight > 0
                    else float(fallback.get("weight", 1.0))
                )
                params = _normalize_params_override(
                    {
                        "main_net_inflow_min": fallback.get("main_net_inflow_min"),
                        "cross_section_pct_min": fallback.get("cross_section_pct_min"),
                    }
                )
                params = _validate_params_override(_MAIN_MONEY_FLOW_CODE, params)

                session.add(
                    StrategyGroupMember(
                        group_id=group.id,
                        strategy_code=_MAIN_MONEY_FLOW_CODE,
                        weight=weight,
                        params_override=params,
                        display_order=(max((m.display_order or 0) for m in members) + 1)
                        if members
                        else 0,
                        enabled=True,
                    )
                )
                # 旧 northbound_flow 成员：保留记录，禁用并清零权重
                if nb_member is not None:
                    nb_member.enabled = False
                    nb_member.weight = 0.0
                session.commit()
                migrated.append(group.name)
                if policy_changed:
                    updated_policy.append(group.name)
            except Exception as exc:  # noqa: BLE001
                session.rollback()
                errors.append(f"{group.name}: {type(exc).__name__}: {exc}")
                logger.warning("策略组迁移失败 | group=%s", group.name, exc_info=True)
        # 兜底（评审修订 P2-4/P2-2/P2-3 + 五轮裁决 a）：默认组改名后名称不匹配会连
        # policy 一起跳过——对任何含 main_money_flow 且该成员 enabled 的非默认名组也补
        # policy（target=2）。边界（裁决 a）：
        # 1) mmf 成员必须 enabled（用户自建组显式禁用 mmf 时不改写，避免误抬
        #    min_triggered_hunts_for_open 使其永不开仓，plan §5.7「自定义组不自动改写」）；
        # 2) 只在 key 缺省时补，不覆盖运维显式配置的值（含显式 1）；
        # 3) 改名后的保守组只能拿到 2（无法识别原类型），在 skipped 中显式说明。
        extra_groups = (
            session.query(StrategyGroup)
            .filter(~StrategyGroup.name.in_(_DEFAULT_MAIN_GROUP_NAMES))
            .all()
        )
        for extra in extra_groups:
            try:
                mmf_member = (
                    session.query(StrategyGroupMember)
                    .filter(
                        StrategyGroupMember.group_id == extra.id,
                        StrategyGroupMember.strategy_code == _MAIN_MONEY_FLOW_CODE,
                    )
                    .first()
                )
                if mmf_member is None or not mmf_member.enabled:
                    # 无 mmf 成员、或 mmf 被显式禁用：不自动改写（裁决 a）
                    continue
                extra_policy = dict(extra.action_policy or {})
                # 裁决 a：仅在 key 缺省时补（缺省=1 即裁决② 的兜底前提）；
                # 运维显式配置的 1 视为有意决策，不覆盖
                if extra_policy.get("min_triggered_hunts_for_open") is not None:
                    continue
                extra_policy["min_triggered_hunts_for_open"] = 2
                extra.action_policy = extra_policy
                session.add(extra)
                session.commit()
                updated_policy.append(extra.name)
                skipped.append(
                    f"{extra.name}(非默认名组，兜底补 policy "
                    "min_triggered_hunts_for_open=2；若该组原为保守型（target=3）"
                    "请人工确认，兜底无法识别原档位)"
                )
            except Exception as exc:  # noqa: BLE001
                session.rollback()
                errors.append(
                    f"{extra.name}(policy 补写失败): {type(exc).__name__}: {exc}"
                )
                logger.warning(
                    "策略组迁移：非默认组 policy 补写失败 | group=%s",
                    extra.name,
                    exc_info=True,
                )
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        errors.append(f"迁移整体失败: {type(exc).__name__}: {exc}")
        logger.error("策略组迁移整体失败", exc_info=True)
    finally:
        if owns_session:
            session.close()
    return {
        "migrated": migrated,
        "skipped": skipped,
        "updated_policy": updated_policy,
        "errors": errors,
    }
