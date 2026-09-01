"""策略组完整 CRUD 接口（T7 实现）。

端点列表：
  GET    /strategy-groups             — 列表
  POST   /strategy-groups             — 创建（含初始成员）
  POST   /strategy-groups/migrate-main-money-flow
  POST   /strategy-groups/backfill-active-session-main-money-flow
  GET    /strategy-groups/{id}        — 详情（含成员）
  PUT    /strategy-groups/{id}        — 更新组级参数
  DELETE /strategy-groups/{id}        — 删除
  POST   /strategy-groups/{id}/members           — 添加成员
  PUT    /strategy-groups/{id}/members/{code}     — 更新成员
  DELETE /strategy-groups/{id}/members/{code}     — 移除成员
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.dependencies import get_db
from app.db.models import StrategyGroupMember
from app.schemas.strategy import (
    MarketUniverseBaseSnapshotDTO,
    StrategyGroupDTO,
    StrategyGroupCandidatePreviewDTO,
    StrategyGroupCandidateSummaryDTO,
    StrategyGroupCandidateSummaryResponse,
    StrategyGroupCoverageAuditDTO,
    StrategyGroupListResponse,
    StrategyGroupDetailDTO,
    StrategyGroupMemberDTO,
    StrategyGroupCreatePayload,
    StrategyGroupUpdatePayload,
    MemberAddPayload,
    MemberUpdatePayload,
)
from app.domain.strategies.registry import get_registry
from app.services.strategy_group_service import StrategyGroupService


def _enrich_member_dto(dto: StrategyGroupMemberDTO) -> StrategyGroupMemberDTO:
    """从策略注册表填充 strategy_name / strategy_category。"""
    meta = get_registry().get_meta(dto.strategy_code)
    if meta is not None:
        return dto.model_copy(
            update={
                "strategy_name": meta.name,
                "strategy_category": (
                    meta.category.value
                    if hasattr(meta.category, "value")
                    else str(meta.category)
                ),
            }
        )
    return dto


router = APIRouter(prefix="/strategy-groups", tags=["strategy-groups"])


@router.post(
    "/migrate-main-money-flow",
    response_model=dict[str, list[str]],
)
def migrate_default_groups_main_money_flow(
    db: Session = Depends(get_db),
) -> dict[str, list[str]]:
    """幂等迁移：默认三个生产策略组新增 ``main_money_flow`` 成员（plan §5.7）。

    - 成员存在即跳过（含被手动禁用的成员，不重插；评审修订 P2-9：
      与服务层“存在即跳过”一致，不再写“已存在 enabled”旧口径）；
    - 旧 ``northbound_flow`` 成员置 enabled=False、weight=0（成员已存在时
      也会补执行该动作，幂等）；
    - 顺带幂等补 ``action_policy.min_triggered_hunts_for_open``
      （缺省或 < 该组 target 时补齐：保守 3 / 均衡 2 / 激进 2，已满足不降级，
      裁决② 兜底）；非默认名组兜底边界（2026-08-03 裁决 a）：仅当组内
      ``main_money_flow`` 成员 enabled 且该 key 缺省时补 2，不覆盖运维显式配置值；
    - 只动 strategy_group_members / strategy_groups.action_policy，
      不触碰旧 session 冻结快照；
    - 若 errors 非空返回 500（评审修订 P2-9：失败不谎报 200）。
    """
    from app.services.stockdb_mcp_group_migration import (
        migrate_default_groups_add_main_money_flow,
    )

    result = migrate_default_groups_add_main_money_flow(db=db)
    if result.get("errors"):
        raise HTTPException(status_code=500, detail=result)
    return result


@router.post("/backfill-active-session-main-money-flow")
def backfill_active_session_main_money_flow_api(
    session_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """显式补齐 active session 冻结快照中缺失的 ``main_money_flow``。

    不在进程启动时自动执行。仅当日日级尚未执行的 active session 可追加缺失
    成员/指纹；缺失时才写入 ``min_triggered_hunts_for_open``，不覆盖已有门槛。
    调用即视为人工确认改写冻结快照。
    """
    from app.services.stockdb_mcp_group_migration import (
        backfill_active_session_main_money_flow,
    )

    result = backfill_active_session_main_money_flow(db=db, session_id=session_id)
    if result.get("errors"):
        raise HTTPException(status_code=500, detail=result)
    return result


@router.get("/candidate-summary", response_model=StrategyGroupCandidateSummaryResponse)
def get_strategy_group_candidate_summary(
    group_ids: str | None = None,
    trade_date: str | None = None,
    db: Session = Depends(get_db),
) -> StrategyGroupCandidateSummaryResponse:
    svc = StrategyGroupService(db)
    parsed_group_ids: list[int] | None = None
    if group_ids:
        try:
            parsed_group_ids = [
                int(part.strip()) for part in group_ids.split(",") if part.strip()
            ]
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="group_ids 必须为逗号分隔的整数列表"
            ) from exc
    try:
        items = [
            StrategyGroupCandidateSummaryDTO.model_validate(item)
            for item in svc.list_group_candidate_summaries(
                group_ids=parsed_group_ids, trade_date=trade_date
            )
        ]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return StrategyGroupCandidateSummaryResponse(items=items, total=len(items))


@router.get(
    "/{group_id}/execution-candidates/preview",
    response_model=StrategyGroupCandidatePreviewDTO,
)
def get_strategy_group_candidate_preview(
    group_id: int,
    trade_date: str | None = None,
    limit: int = 20,
    db: Session = Depends(get_db),
) -> StrategyGroupCandidatePreviewDTO:
    svc = StrategyGroupService(db)
    try:
        payload = svc.get_group_candidate_preview(
            group_id, trade_date=trade_date, limit=limit
        )
    except ValueError as exc:
        detail = str(exc)
        if "不存在" in detail:
            raise HTTPException(status_code=404, detail=detail) from exc
        raise HTTPException(status_code=400, detail=detail) from exc
    return StrategyGroupCandidatePreviewDTO.model_validate(payload)


@router.get(
    "/{group_id}/coverage-audit",
    response_model=StrategyGroupCoverageAuditDTO,
)
def get_strategy_group_coverage_audit(
    group_id: int,
    trade_date: str | None = None,
    db: Session = Depends(get_db),
) -> StrategyGroupCoverageAuditDTO:
    """Phase B-18（差距报告 3.11 止血）：逐条 selection_filter 的运行态与覆盖率审计。

    - ``selection_filter_status``：整体 ready / degraded 口径，与候选摘要 /
      preview 一致；
    - ``filters[]``：逐条 filter 的 ready / degraded / not_configured /
      unsupported 状态，含可视化的覆盖率与严格模式旗标；
    - 前端可在创建/编辑组前调用此接口，预览不同 ``min_market_cap_hard_filter_strict``
      组合下的真实筛选效果。
    """
    svc = StrategyGroupService(db)
    try:
        payload = svc.get_group_coverage_audit(group_id, trade_date=trade_date)
    except ValueError as exc:
        detail = str(exc)
        if "不存在" in detail:
            raise HTTPException(status_code=404, detail=detail) from exc
        raise HTTPException(status_code=400, detail=detail) from exc
    return StrategyGroupCoverageAuditDTO.model_validate(payload)


market_universe_router = APIRouter(prefix="/market-universe", tags=["market-universe"])


@market_universe_router.get(
    "/base-snapshot", response_model=MarketUniverseBaseSnapshotDTO
)
def get_market_universe_base_snapshot(
    trade_date: str | None = None,
    db: Session = Depends(get_db),
) -> MarketUniverseBaseSnapshotDTO:
    svc = StrategyGroupService(db)
    try:
        payload = svc.get_market_universe_base_snapshot(trade_date=trade_date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return MarketUniverseBaseSnapshotDTO.model_validate(payload)


# ------------------------------------------------------------------
# 策略组 CRUD
# ------------------------------------------------------------------


@router.get("", response_model=StrategyGroupListResponse)
def list_strategy_groups(
    enabled_only: bool = False,
    db: Session = Depends(get_db),
) -> StrategyGroupListResponse:
    """列出所有策略组，可通过 enabled_only=true 过滤。"""
    svc = StrategyGroupService(db)
    rows = svc.list_groups(enabled_only=enabled_only)
    items = []
    for r in rows:
        dto = StrategyGroupDTO.model_validate(r)
        codes = [
            m.strategy_code
            for m in db.query(StrategyGroupMember)
            .filter(StrategyGroupMember.group_id == r.id)
            .all()
        ]
        dto.member_codes = codes
        items.append(dto)
    return StrategyGroupListResponse(items=items, total=len(items))


@router.post("", response_model=StrategyGroupDTO, status_code=201)
def create_strategy_group(
    payload: StrategyGroupCreatePayload,
    db: Session = Depends(get_db),
) -> StrategyGroupDTO:
    """创建策略组（含初始成员列表）。成员策略必须均为 enabled 状态。"""
    svc = StrategyGroupService(db)
    try:
        group = svc.create_group(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return StrategyGroupDTO.model_validate(group)


@router.get("/{group_id}", response_model=StrategyGroupDetailDTO)
def get_strategy_group(
    group_id: int,
    db: Session = Depends(get_db),
) -> StrategyGroupDetailDTO:
    """获取策略组详情（含成员列表）。"""
    svc = StrategyGroupService(db)
    group = svc.get_group(group_id)
    if group is None:
        raise HTTPException(status_code=404, detail=f"策略组 {group_id} 不存在")
    members = svc.get_members(group_id)
    dto = StrategyGroupDetailDTO.model_validate(group)
    dto.members = [
        _enrich_member_dto(StrategyGroupMemberDTO.model_validate(m)) for m in members
    ]
    return dto


@router.put("/{group_id}", response_model=StrategyGroupDTO)
def update_strategy_group(
    group_id: int,
    payload: StrategyGroupUpdatePayload,
    db: Session = Depends(get_db),
) -> StrategyGroupDTO:
    """更新策略组组级参数（不含成员，成员管理走 /members 子路由）。"""
    svc = StrategyGroupService(db)
    try:
        group = svc.update_group(group_id, payload)
    except ValueError as exc:
        detail = str(exc)
        if "不存在" in detail:
            raise HTTPException(status_code=404, detail=detail) from exc
        raise HTTPException(status_code=400, detail=detail) from exc
    return StrategyGroupDTO.model_validate(group)


@router.delete("/{group_id}", status_code=204)
def delete_strategy_group(
    group_id: int,
    db: Session = Depends(get_db),
) -> None:
    """删除策略组（同时删除所有成员），返回 204 No Content。"""
    svc = StrategyGroupService(db)
    deleted = svc.delete_group(group_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"策略组 {group_id} 不存在")


# ------------------------------------------------------------------
# 成员管理子路由
# ------------------------------------------------------------------


@router.post(
    "/{group_id}/members", response_model=StrategyGroupMemberDTO, status_code=201
)
def add_member(
    group_id: int,
    payload: MemberAddPayload,
    db: Session = Depends(get_db),
) -> StrategyGroupMemberDTO:
    """向策略组添加成员。策略必须为 enabled 状态且在组内不重复。"""
    svc = StrategyGroupService(db)
    try:
        member = svc.add_member(group_id, payload)
    except ValueError as exc:
        detail = str(exc)
        if "不存在" in detail and "成员" not in detail:
            raise HTTPException(status_code=404, detail=detail) from exc
        raise HTTPException(status_code=400, detail=detail) from exc
    return _enrich_member_dto(StrategyGroupMemberDTO.model_validate(member))


@router.post("/{group_id}/backfill-active-session-mutex-groups")
def backfill_active_session_mutex_groups_api(
    group_id: int,
    session_id: int = Query(..., description="必须显式指定要回填的 session_id"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """把 live member 的 mutex_group 复制到指定 active/paused session 冻结快照。

    不在进程启动时自动执行。只改 mutex_group，不刷新 weight / params /
    action_policy。回执写入 session.input_manifest.migrations.abr_mutex_v1。
    """
    svc = StrategyGroupService(db)
    try:
        return svc.backfill_active_session_mutex_groups(group_id, session_id)
    except ValueError as exc:
        detail = str(exc)
        if "不存在" in detail:
            raise HTTPException(status_code=404, detail=detail) from exc
        raise HTTPException(status_code=400, detail=detail) from exc


@router.put(
    "/{group_id}/members/{strategy_code}",
    response_model=StrategyGroupMemberDTO,
)
def update_member(
    group_id: int,
    strategy_code: str,
    payload: MemberUpdatePayload,
    db: Session = Depends(get_db),
) -> StrategyGroupMemberDTO:
    """更新策略组成员属性（weight / enabled / role / notes / display_order）。"""
    svc = StrategyGroupService(db)
    try:
        member = svc.update_member(group_id, strategy_code, payload)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _enrich_member_dto(StrategyGroupMemberDTO.model_validate(member))


@router.delete("/{group_id}/members/{strategy_code}", status_code=204)
def remove_member(
    group_id: int,
    strategy_code: str,
    db: Session = Depends(get_db),
) -> None:
    """从策略组移除成员，返回 204 No Content。"""
    svc = StrategyGroupService(db)
    removed = svc.remove_member(group_id, strategy_code)
    if not removed:
        raise HTTPException(
            status_code=404,
            detail=f"策略组 {group_id} 中不存在成员 {strategy_code}",
        )
