"""运行期健康度审计 API（差距报告 §2.1 a/b/c 运维自动化）。

对应 §2.1 三条治理路径的**可自动化的剩余运维动作**：

- ``GET /api/system/northbound-chain-health``
  北向 provider chain 进程内滚动观测；ready_for_switchback=true 即符合
  "连续 3 个独立交易日 lag ≤ 2" 验收条件，可单次 PR 切回 registry ENABLED。
- ``GET /api/system/runtime-health``
  汇总 dragon_tiger 触发分布（从 ``decision_snapshots``）+ event
  score_method 分布（从 ``event_score_snapshots``），取代人工"每周自助核查"。

两个接口都**只读**，不入库，不阻塞主链。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.dependencies import get_db
from app.db.models import DecisionSnapshot, EventScoreSnapshot
from app.services.data.northbound_chain_health import (
    get_northbound_chain_health_tracker,
)


router = APIRouter(prefix="/system", tags=["system-health"])


# ---------------------------------------------------------------------------
# §2.1 a：北向 chain 健康度
# ---------------------------------------------------------------------------


@router.get("/northbound-chain-health")
def get_northbound_chain_health(
    min_ok_days: int = Query(3, ge=1, le=30, description="连续独立交易日 OK 数下限"),
    max_lag_days: int = Query(2, ge=0, le=30, description="snapshot_date lag 上限"),
) -> dict[str, Any]:
    """北向 provider chain 进程内滚动健康度与"可切回 ENABLED"评估。

    差距报告 §2.1 a 末尾验收条件：qh 连续 ``min_ok_days`` 个独立交易日
    northbound chain 返回 OK 且 ``lag_days ≤ max_lag_days``。

    ready_for_switchback=true 时，运维执行单次 PR 完成 registry status
    回切（runbook 字段已在响应中给出）。
    """
    tracker = get_northbound_chain_health_tracker()
    return tracker.evaluate_for_status_switchback(
        min_ok_days=min_ok_days,
        max_lag_days=max_lag_days,
    )


# ---------------------------------------------------------------------------
# §2.1 b/c：runtime health 聚合（dragon_tiger / event score_method）
# ---------------------------------------------------------------------------


def _aggregate_dragon_tiger_triggers(
    db: Session,
    *,
    since_utc: datetime,
) -> dict[str, Any]:
    """统计最近 N 天 decision_snapshots 中 dragon_tiger 的触发分布。

    本接口不建表不加索引，只在现有 ``decision_snapshots`` 上按 JSON 字段
    扫描聚合；仅用于运维每周自助核查（慢也无妨），不接入决策链路。

    实现约束：
    - 不用 DB 特定 JSON 算子（SQLite / TimescaleDB / Postgres 都跑得过），
      改为拉回 Python 后遍历 hunt_signals 数组；
    - ``since_utc`` 设为 ~7 天窗口足以反映最近一周触发分布；
    - rows 用 LIMIT 2000 做安全上限，防止运行时窗口过大撑爆内存。
    """
    rows = (
        db.query(
            DecisionSnapshot.hunt_signals,
            DecisionSnapshot.final_action,
            DecisionSnapshot.final_score,
        )
        .filter(DecisionSnapshot.decision_time >= since_utc)
        .limit(2000)
        .all()
    )

    total_evaluations = 0
    triggered = 0
    score_method_counts: dict[str, int] = {}
    coverage_insufficient = 0
    max_score = 0.0

    for hunt_signals, _final_action, _final_score in rows:
        signals = hunt_signals or []
        if not isinstance(signals, list):
            continue
        for sig in signals:
            if not isinstance(sig, dict):
                continue
            if sig.get("strategy_code") != "dragon_tiger":
                continue
            total_evaluations += 1
            detail = sig.get("detail") or {}
            status = sig.get("status")
            if status == "triggered":
                triggered += 1
                score = sig.get("score")
                if isinstance(score, (int, float)):
                    max_score = max(max_score, float(score))
            method = detail.get("score_method")
            if isinstance(method, str):
                score_method_counts[method] = score_method_counts.get(method, 0) + 1
            if detail.get("coverage_insufficient"):
                coverage_insufficient += 1

    triggered_ratio = (
        triggered / total_evaluations if total_evaluations else 0.0
    )
    return {
        "since_utc": since_utc.isoformat(timespec="seconds"),
        "total_evaluations": total_evaluations,
        "triggered": triggered,
        "triggered_ratio": round(triggered_ratio, 4),
        "max_triggered_score": round(max_score, 4) if total_evaluations else None,
        "score_method_counts": score_method_counts,
        "coverage_insufficient_count": coverage_insufficient,
        "runbook": (
            "差距报告 §2.1 b 验收：triggered_ratio 从 ≈ 0 回到 '每日 top 5 ~ 15 只"
            "稀缺触发'。若 coverage_insufficient_count 占比高（xs 样本长期 < 30），"
            "需先修复龙虎榜上游覆盖率；若 triggered_ratio 仍低，可在 strategy group "
            "配置层下调 min_cross_section_pct 从 0.85 到 0.80 / 0.75。"
        ),
    }


def _aggregate_event_score_method(
    db: Session,
    *,
    since_utc: datetime,
) -> dict[str, Any]:
    """统计最近 N 天 event_score_snapshots 的 score_method 分布。

    score_method 存放在 ``llm_response["score_method"]``；用 Python 聚合
    而非 DB JSON 算子，跨 backend 兼容。
    """
    rows = (
        db.query(EventScoreSnapshot.llm_response, EventScoreSnapshot.event_type)
        .filter(EventScoreSnapshot.scored_at >= since_utc)
        .limit(5000)
        .all()
    )

    method_counts: dict[str, int] = {}
    event_type_counts: dict[str, int] = {}
    total = 0
    for llm_response, event_type in rows:
        total += 1
        payload = llm_response
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                payload = None
        method = None
        if isinstance(payload, dict):
            method = payload.get("score_method")
        method_str = method if isinstance(method, str) else "unknown"
        method_counts[method_str] = method_counts.get(method_str, 0) + 1
        if event_type:
            event_type_counts[event_type] = event_type_counts.get(event_type, 0) + 1

    llm_count = method_counts.get("llm", 0)
    llm_ratio = llm_count / total if total else 0.0

    # 将 score_method 5 枚举按 §2.1 c 语义分类
    fallback_keys = {
        "llm_disabled_keyword",
        "llm_budget_exceeded_keyword",
        "llm_call_failed_keyword",
    }
    fallback_count = sum(method_counts.get(k, 0) for k in fallback_keys)
    fallback_ratio = fallback_count / total if total else 0.0

    return {
        "since_utc": since_utc.isoformat(timespec="seconds"),
        "total_events": total,
        "score_method_counts": method_counts,
        "event_type_counts": event_type_counts,
        "llm_ratio": round(llm_ratio, 4),
        "legacy_fallback_ratio": round(fallback_ratio, 4),
        "runbook": (
            "差距报告 §2.1 c 验收：llm_ratio > 0.60（预期从 ~0.12 回升）。"
            "若 legacy_fallback_ratio 中 'llm_disabled_keyword' 占主导，请先确认 "
            ".env 的 LLM_PROVIDER_TYPE / LLM_API_KEY；若 'llm_budget_exceeded_keyword' "
            "占主导，考虑把 llm_call_budget_per_run 从 200 上调到 400。"
        ),
    }


@router.get("/runtime-health")
def get_runtime_health(
    days: int = Query(7, ge=1, le=30, description="聚合窗口天数（UTC）"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """运行期健康度聚合：dragon_tiger 触发分布 + event score_method 分布。

    代替差距报告 §2.1 b/c 末尾"运维每周自助核查"的手工动作，由代码层
    直接提供 REST 查询。纯只读，不入库，无副作用。
    """
    since_utc = datetime.now(timezone.utc) - timedelta(days=days)
    return {
        "window_days": days,
        "window_since_utc": since_utc.isoformat(timespec="seconds"),
        "dragon_tiger": _aggregate_dragon_tiger_triggers(db, since_utc=since_utc),
        "event_score_method": _aggregate_event_score_method(db, since_utc=since_utc),
    }
