"""模拟盘行为配置代际与可追溯指纹。

该模块只负责把已经冻结的运行输入转换为可比较的 generation 元数据；
它不修改交易决策，也不负责决定某次配置变更是否获批。
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

GENERATION_SCHEMA_VERSION = 2
BEHAVIOR_VERSION = "paper_trading_behavior_v1"
UNKNOWN_GENERATION_ID = "generation_unknown"

# 这些字段会影响候选集合、评分、派单、持仓和退出行为。名称/展示字段不纳入，
# 避免仅改 UI 文案就把交易样本错误切代。
_BEHAVIOR_GROUP_KEYS = (
    "universe_scope",
    "selection_filters",
    "signal_threshold",
    "weight_mode",
    "risk_budget",
    "max_positions",
    "max_position_pct",
    "cooldown_days",
    "avoid_policy",
    "rebalance_schedule",
    "execution_constraints",
    "action_policy",
    "members",
)


def _now_iso(value: datetime | None = None) -> str:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.isoformat()


def _canonical_json(value: Any) -> str:
    """生成稳定 JSON；不接受 NaN/Infinity，防止同一配置产生不可比较指纹。"""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


@lru_cache(maxsize=1)
def runtime_versions() -> dict[str, Any]:
    """每个独立进程从实际源码计算一次；不依赖手填环境变量或手动版本号。

    不散列展示/API/文档。交易行为、数据计算分别留证；部署标识不参与行为
    指纹（仅重建镜像不应把同一实现伪装成策略变化）。源码变化后必须重启进程。
    """
    root = Path(__file__).resolve().parents[2]
    scopes = {
        "behavior_source": (
            "app/domain/strategies/**/*.py",
            "app/domain/trading_constants.py",
            "app/core/config.py",
            "app/services/paper_trading*.py",
            "app/services/strategy_runtime.py",
            "app/services/intraday_load_guard.py",
            "app/services/intraday_cache.py",
        ),
        "data_source": (
            "app/domain/factors/**/*.py",
            "app/services/data/**/*.py",
            "app/services/bridge_adapter.py",
            "app/services/event*.py",
            "app/services/market_data*.py",
            "app/services/stock_selection*.py",
        ),
    }
    implementation: dict[str, Any] = {}
    for name, patterns in scopes.items():
        files = sorted(
            {p for pattern in patterns for p in root.glob(pattern) if p.is_file()}
        )
        digest = hashlib.sha256()
        errors = []
        for path in files:
            try:
                digest.update(path.relative_to(root).as_posix().encode() + b"\0")
                digest.update(hashlib.sha256(path.read_bytes()).digest())
            except OSError:
                errors.append(path.relative_to(root).as_posix())
        implementation[name] = {
            "sha256": digest.hexdigest() if files and not errors else None,
            "file_count": len(files),
            "unreadable_files": errors,
        }
    implementation["status"] = (
        "known" if all(implementation[k]["sha256"] for k in scopes) else "unknown"
    )
    try:
        deployment = json.loads((root / "app/build_metadata.json").read_text())
        if not isinstance(deployment, dict):
            deployment = {"status": "unknown"}
    except (OSError, ValueError):
        deployment = {"status": "unknown", "reason": "build_metadata_not_available"}
    return {"implementation": implementation, "deployment": deployment}


def build_behavior_config_payload(
    *,
    group_snapshot: dict[str, Any] | None,
    strategy_fingerprints: dict[str, Any] | None,
    action_policy_snapshot: dict[str, Any] | None,
    max_loss_budget: float | int | None,
    baseline_equity: float | int | None,
    behavior_version: str = BEHAVIOR_VERSION,
) -> dict[str, Any]:
    """提取实际执行所需配置，返回可用于指纹和审计的原值快照。"""
    group = group_snapshot if isinstance(group_snapshot, dict) else {}
    selected_group = {
        key: deepcopy(group.get(key)) for key in _BEHAVIOR_GROUP_KEYS if key in group
    }
    # session 的 action_policy_snapshot 是执行时真正使用的覆盖值；即使 group
    # snapshot 同时保留 action_policy，也保留独立副本以便审计来源。
    return {
        "behavior_version": behavior_version,
        "implementation": deepcopy(runtime_versions()["implementation"]),
        "group": selected_group,
        "action_policy_snapshot": deepcopy(
            action_policy_snapshot if isinstance(action_policy_snapshot, dict) else {}
        ),
        "strategy_fingerprints": {
            str(key): value
            for key, value in sorted((strategy_fingerprints or {}).items())
        },
        "risk_execution": {
            "max_loss_budget": (
                float(max_loss_budget) if max_loss_budget is not None else 0.0
            ),
            "baseline_equity": (
                float(baseline_equity) if baseline_equity is not None else 0.0
            ),
        },
    }


def fingerprint_behavior_config(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _generation_sequence(values: list[Any]) -> int:
    sequence = 0
    for value in values:
        if not isinstance(value, dict):
            continue
        try:
            sequence = max(sequence, int(value.get("sequence") or 0))
        except (TypeError, ValueError):
            continue
    return sequence


def build_generation(
    *,
    payload: dict[str, Any],
    sequence: int,
    effective_from: datetime | None = None,
    reason: str = "session_created",
    previous_fingerprint: str | None = None,
) -> dict[str, Any]:
    fingerprint = fingerprint_behavior_config(payload)
    return {
        "schema_version": GENERATION_SCHEMA_VERSION,
        "generation_id": f"gen-{sequence:04d}-{fingerprint[:16]}",
        "sequence": sequence,
        "fingerprint_algorithm": "sha256",
        "fingerprint": fingerprint,
        "config_fingerprint": fingerprint_behavior_config(
            {k: v for k, v in payload.items() if k != "implementation"}
        ),
        "implementation": deepcopy(payload.get("implementation")),
        "deployment": deepcopy(runtime_versions()["deployment"]),
        "behavior_version": payload.get("behavior_version", BEHAVIOR_VERSION),
        "effective_from": _now_iso(effective_from),
        "source": "session_frozen_snapshot",
        "reason": reason,
        "previous_fingerprint": previous_fingerprint,
        # 保存可解释原值；fingerprint 只用于比较，不能替代审计输入。
        "config": deepcopy(payload),
    }


def _diff_values(old: Any, new: Any, path: str = "") -> list[dict[str, Any]]:
    if isinstance(old, dict) and isinstance(new, dict):
        changes: list[dict[str, Any]] = []
        for key in sorted(set(old) | set(new)):
            child = f"{path}.{key}" if path else str(key)
            if key not in old:
                changes.append(
                    {"path": child, "before": None, "after": deepcopy(new[key])}
                )
            elif key not in new:
                changes.append(
                    {"path": child, "before": deepcopy(old[key]), "after": None}
                )
            else:
                changes.extend(_diff_values(old[key], new[key], child))
        return changes
    if old != new:
        return [{"path": path or "$", "before": deepcopy(old), "after": deepcopy(new)}]
    return []


def ensure_session_config_generation(
    session: Any,
    *,
    now: datetime | None = None,
    reason: str = "effective_config_changed",
) -> tuple[dict[str, Any], bool]:
    """确保 session 有当前代际；仅更新 manifest 内的观测元数据。

    同一配置恢复后仍会分配新 sequence，避免把不连续的交易时段重新拼成一个
    同质样本。调用方负责在自己的事务中 commit。
    """
    manifest = dict(getattr(session, "input_manifest", None) or {})
    versions = runtime_versions()
    versions_changed = manifest.get("runtime_versions") != versions
    manifest["runtime_versions"] = deepcopy(versions)
    payload = build_behavior_config_payload(
        group_snapshot=getattr(session, "group_snapshot", None),
        strategy_fingerprints=getattr(session, "strategy_fingerprints", None),
        action_policy_snapshot=getattr(session, "action_policy_snapshot", None),
        max_loss_budget=getattr(session, "max_loss_budget", 0.0),
        baseline_equity=getattr(session, "baseline_equity", 0.0),
    )
    fingerprint = fingerprint_behavior_config(payload)
    current = manifest.get("config_generation")
    if (
        isinstance(current, dict)
        and current.get("fingerprint") == fingerprint
        and current.get("config") == payload
    ):
        if versions_changed:
            session.input_manifest = manifest
        return current, versions_changed

    history = [
        item
        for item in (manifest.get("config_generation_history") or [])
        if isinstance(item, dict)
    ]
    previous_fingerprint = None
    change_reason = "session_created"
    if isinstance(current, dict):
        previous_fingerprint = current.get("fingerprint")
        sealed = deepcopy(current)
        sealed["sealed_at"] = _now_iso(now)
        sealed["sealed_reason"] = reason
        history.append(sealed)
        change_reason = reason

    sequence = _generation_sequence([*history, current]) + 1
    generation = build_generation(
        payload=payload,
        sequence=sequence,
        effective_from=now,
        reason=change_reason,
        previous_fingerprint=previous_fingerprint,
    )
    manifest["config_generation"] = generation
    manifest["config_generation_history"] = history
    if isinstance(current, dict):
        manifest["config_generation_last_diff"] = _diff_values(
            current.get("config"), payload
        )
    else:
        manifest.pop("config_generation_last_diff", None)
    session.input_manifest = manifest
    return generation, True


def get_session_generation(session: Any) -> dict[str, Any]:
    manifest = getattr(session, "input_manifest", None)
    generation = (
        manifest.get("config_generation") if isinstance(manifest, dict) else None
    )
    if isinstance(generation, dict) and generation.get("generation_id"):
        result = deepcopy(generation)
        # 同一源码重部署不切代，但每次决策应冻结当时的部署标识。
        versions = manifest.get("runtime_versions") or {}
        if versions.get("deployment"):
            result["deployment"] = deepcopy(versions["deployment"])
        return result
    return {
        "schema_version": GENERATION_SCHEMA_VERSION,
        "generation_id": UNKNOWN_GENERATION_ID,
        "fingerprint_algorithm": "sha256",
        "fingerprint": None,
        "behavior_version": None,
        "effective_from": None,
        "source": "missing_session_manifest",
    }


def generation_patch(session: Any) -> dict[str, Any]:
    return {"config_generation": get_session_generation(session)}


__all__ = [
    "BEHAVIOR_VERSION",
    "GENERATION_SCHEMA_VERSION",
    "UNKNOWN_GENERATION_ID",
    "build_behavior_config_payload",
    "build_generation",
    "ensure_session_config_generation",
    "fingerprint_behavior_config",
    "generation_patch",
    "get_session_generation",
    "runtime_versions",
]
