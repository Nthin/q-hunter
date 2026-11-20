"""策略组 CRUD 服务层。

T7 阶段实现：策略组的创建、查询、更新、删除及成员管理。
校验逻辑：仅 enabled 状态的策略可加入策略组（Phase 1 冻结）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db.models import (
    StrategyGroup,
    StrategyGroupMember,
    StrategyGroupCandidateSnapshot,
    PaperTradingSession,
    PaperTrade,
    PaperPosition,
    PaperDailySnapshot,
    DecisionSnapshot,
    RunQueryRecord,
    EventScoreSnapshot,
    StrategyGroupAuditLog,
)
from app.domain.strategies.registry import get_registry
from app.domain.strategies.base import StrategyStatus
from app.domain.strategies.signal_aggregator import SUPPORTED_MISSING_DATA_POLICIES
from app.schemas.strategy import (
    StrategyGroupCreatePayload,
    StrategyGroupUpdatePayload,
    MemberAddPayload,
    MemberUpdatePayload,
)
from app.services.data.akshare_provider import AkshareProvider
from app.services.paper_trading_service import build_selection_filter_hash
from app.services.strategy_runtime import (
    MAIN_BOARD_ALLOWLIST,
    MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY,
    build_trade_calendar_window_start,
    classify_board,
    extract_stock_entries,
    resolve_selection_filters_with_contracts,
)


logger = logging.getLogger("strategy_group_service")

_SUPPORTED_WEIGHT_MODES = {"triggered_relative", "absolute_contribution"}
_SUPPORTED_MISSING_DATA_POLICIES = SUPPORTED_MISSING_DATA_POLICIES
_PHASE_A_CACHE_TTL_SECONDS = 300
_MARKET_UNIVERSE_EXECUTION_PREFILTER_STATUS = "main_board_non_st_snapshot"
_MARKET_UNIVERSE_NOTES = [
    "本接口仅描述沪深主板与非 ST 基础市场范围，不代表任何策略组的执行候选池。",
    "策略组执行候选、运行池、筛选字段契约与快照日期统一以 candidate-summary 为准。",
]
_PHASE_A_RUNTIME_CACHE: dict[str, dict[str, Any]] = {}


def _get_phase_a_cache(key: str) -> Any | None:
    entry = _PHASE_A_RUNTIME_CACHE.get(key)
    if not entry:
        return None
    if float(entry.get("expires_at", 0)) <= time.time():
        _PHASE_A_RUNTIME_CACHE.pop(key, None)
        return None
    return entry.get("value")


def _set_phase_a_cache(
    key: str, value: Any, ttl_seconds: int = _PHASE_A_CACHE_TTL_SECONDS
) -> Any:
    _PHASE_A_RUNTIME_CACHE[key] = {
        "value": value,
        "expires_at": time.time() + ttl_seconds,
    }
    return value


def _build_market_universe_base_snapshot(
    stock_df: Any, trade_date: str | None = None
) -> dict[str, Any]:
    entries = extract_stock_entries(stock_df)
    main_board = [
        (code, name)
        for code, name in entries
        if classify_board(code) in MAIN_BOARD_ALLOWLIST
    ]
    non_st = [code for code, name in main_board if "ST" not in str(name or "").upper()]
    return {
        "trade_date": trade_date,
        "main_board_total": len({code for code, _ in main_board}),
        "non_st_total": len(set(non_st)),
        "allowed_boards": sorted(MAIN_BOARD_ALLOWLIST),
        "execution_prefilter_status": _MARKET_UNIVERSE_EXECUTION_PREFILTER_STATUS,
        "notes": list(_MARKET_UNIVERSE_NOTES),
    }


def _normalize_snapshot_json(value: Any, factory):
    if value is None:
        return factory()
    template = factory()
    expected_type = type(template)
    if isinstance(value, expected_type):
        return value
    if isinstance(value, str):
        try:
            loaded = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return factory()
        return loaded if isinstance(loaded, expected_type) else factory()
    return factory()


def _manifest_has_candidate_counts(manifest: dict[str, Any]) -> bool:
    return all(
        key in manifest
        for key in (
            "base_coarse_count",
            "execution_candidate_count",
            "runtime_candidate_count",
        )
    )


def _manifest_matches_trade_date(
    manifest: dict[str, Any], target_trade_date: str
) -> bool:
    candidate_trade_date = (
        manifest.get("candidate_trade_date")
        or manifest.get("used_snapshot_trade_date")
        or manifest.get("trade_date")
    )
    if not candidate_trade_date:
        return False
    return str(candidate_trade_date)[:10] == target_trade_date


def _normalize_trade_date(trade_date: str | None) -> str:
    return (trade_date or "")[:10] or datetime.now(
        ZoneInfo("Asia/Shanghai")
    ).date().isoformat()


def _build_empty_group_candidate_snapshot(
    *,
    group_id: int,
    group_name: str,
    trade_date: str | None,
    active_session_id: int | None,
    held_symbols: list[str],
) -> dict[str, Any]:
    target_trade_date = _normalize_trade_date(trade_date)
    held = sorted(
        {str(symbol).strip() for symbol in held_symbols if str(symbol).strip()}
    )
    return {
        "group_id": group_id,
        "group_name": group_name,
        "trade_date": target_trade_date,
        "candidate_trade_date": None,
        "used_snapshot_trade_date": None,
        "stale_snapshot": False,
        "base_coarse_count": 0,
        "execution_candidate_count": 0,
        "runtime_candidate_count": len(held),
        "active_session_id": active_session_id,
        "held_symbol_count": len(held),
        "execution_prefilter_status": "snapshot_missing",
        "selection_filter_status": "snapshot_missing",
        "market_cap_coverage_summary": {},
        "contract_violation_count": 0,
        "field_contract_summary": {},
        "contract_violation_audit_summary": {},
        "contract_violation_audit_matrix": {},
        "notes": ["暂无近 3 个交易日候选快照；请等待盘前/盘后预热或手动刷新。"],
        "field_contracts": [],
        "candidate_symbols": [],
        "held_symbols": held,
    }


def _build_group_snapshot_from_manifest(
    *,
    group_id: int,
    group_name: str,
    trade_date: str | None,
    active_session_id: int,
    held_symbols: list[str],
    manifest: dict[str, Any],
) -> dict[str, Any]:
    notes = _normalize_snapshot_json(manifest.get("selection_filter_notes"), list)
    field_contracts = _normalize_snapshot_json(manifest.get("field_contracts"), list)
    return {
        "group_id": group_id,
        "group_name": group_name,
        "trade_date": trade_date,
        "candidate_trade_date": manifest.get("candidate_trade_date") or trade_date,
        "used_snapshot_trade_date": manifest.get("used_snapshot_trade_date")
        or trade_date,
        "stale_snapshot": bool(manifest.get("stale_snapshot", False)),
        "base_coarse_count": int(manifest.get("base_coarse_count") or 0),
        "execution_candidate_count": int(
            manifest.get("execution_candidate_count") or 0
        ),
        "runtime_candidate_count": int(manifest.get("runtime_candidate_count") or 0),
        "active_session_id": active_session_id,
        "held_symbol_count": len(held_symbols),
        "execution_prefilter_status": str(
            manifest.get("execution_prefilter_status") or "selection_filters_only"
        ),
        "selection_filter_status": manifest.get("selection_filter_status"),
        "market_cap_coverage_summary": _normalize_snapshot_json(
            manifest.get("market_cap_coverage_summary"), dict
        ),
        "contract_violation_count": int(manifest.get("contract_violation_count") or 0),
        "field_contract_summary": _normalize_snapshot_json(
            manifest.get("field_contract_summary"), dict
        ),
        "contract_violation_audit_summary": _normalize_snapshot_json(
            manifest.get("contract_violation_audit_summary"), dict
        ),
        "contract_violation_audit_matrix": _normalize_snapshot_json(
            manifest.get("contract_violation_audit_matrix"), dict
        ),
        "notes": notes,
        "field_contracts": field_contracts,
        "candidate_symbols": [],
        "held_symbols": held_symbols,
    }


def _build_group_snapshot_from_persisted_snapshot(
    snapshot: StrategyGroupCandidateSnapshot,
    *,
    group_name: str,
    active_session_id: int | None = None,
    requested_trade_date: str | None = None,
) -> dict[str, Any]:
    candidate_symbols = _normalize_snapshot_json(snapshot.candidate_symbols, list)
    held_symbols = _normalize_snapshot_json(snapshot.held_symbols, list)
    stale_snapshot = bool(
        requested_trade_date and snapshot.trade_date != requested_trade_date
    )
    notes = _normalize_snapshot_json(snapshot.selection_filter_notes, list)
    if stale_snapshot:
        notes.append(
            f"只读回退：使用 {snapshot.trade_date} 候选快照，目标交易日 {requested_trade_date} 暂无当日快照。"
        )
    return {
        "group_id": snapshot.group_id,
        "group_name": group_name,
        "trade_date": requested_trade_date or snapshot.trade_date,
        "candidate_trade_date": snapshot.trade_date,
        "used_snapshot_trade_date": snapshot.trade_date,
        "stale_snapshot": stale_snapshot,
        "base_coarse_count": int(snapshot.base_coarse_count or 0),
        "execution_candidate_count": int(snapshot.execution_candidate_count or 0),
        "runtime_candidate_count": int(snapshot.runtime_candidate_count or 0),
        "active_session_id": active_session_id,
        "held_symbol_count": int(snapshot.held_symbol_count or 0),
        "execution_prefilter_status": str(
            snapshot.execution_prefilter_status or "selection_filters_only"
        ),
        "selection_filter_status": snapshot.selection_filter_status,
        "market_cap_coverage_summary": _normalize_snapshot_json(
            snapshot.market_cap_coverage_summary, dict
        ),
        "contract_violation_count": int(snapshot.contract_violation_count or 0),
        "field_contract_summary": _normalize_snapshot_json(
            snapshot.field_contract_summary, dict
        ),
        "contract_violation_audit_summary": _normalize_snapshot_json(
            snapshot.contract_violation_audit_summary, dict
        ),
        "contract_violation_audit_matrix": _normalize_snapshot_json(
            snapshot.contract_violation_audit_matrix, dict
        ),
        "notes": notes,
        "field_contracts": _normalize_snapshot_json(snapshot.field_contracts, list),
        "candidate_symbols": candidate_symbols,
        "held_symbols": held_symbols,
    }


def _build_member_signature_from_inputs(members: list[Any]) -> str:
    """基于排序后的成员 code 与 params_override 计算签名。"""
    sorted_members = sorted(
        members,
        key=lambda m: m.strategy_code,
    )
    sorted_codes = [m.strategy_code for m in sorted_members]
    params_payload = {
        m.strategy_code: _normalize_params_override(getattr(m, "params_override", None))
        for m in sorted_members
    }

    # 独立信号族（mutex_group）纳入签名：仅改 mutex 也必须让签名变化，
    # 否则冻结快照 / 候选快照无法区分"改过族配置"与"完全没动"。
    mutex_payload = {
        m.strategy_code: _normalize_mutex_group(getattr(m, "mutex_group", None))
        for m in sorted_members
    }

    codes_hash = hashlib.sha256("|".join(sorted_codes).encode("utf-8")).hexdigest()
    params_hash = hashlib.sha256(
        json.dumps(
            params_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    mutex_hash = hashlib.sha256(
        json.dumps(
            mutex_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return f"{codes_hash}{params_hash}{mutex_hash}"


def _validate_strategy_enabled(code: str) -> None:
    """校验策略 code 在注册表中存在且状态为 enabled，否则抛出 ValueError。"""
    registry = get_registry()
    meta = registry.get_meta(code)
    if meta is None or meta.status != StrategyStatus.ENABLED:
        raise ValueError(f"策略 {code} 不存在或未启用，仅 enabled 策略可加入策略组")


def _normalize_params_override(value: dict | None) -> dict:
    """规范化成员级参数覆盖，避免 None 落库。"""
    if not value:
        return {}
    return dict(value)


def _normalize_mutex_group(value: Any) -> str | None:
    """规范化 mutex_group：空白串视为未配置（None）。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_json_config(value: BaseModel | dict[str, Any] | None) -> dict[str, Any]:
    """将结构化配置统一序列化为可落库的 JSON dict。"""
    if value is None:
        return {}
    if isinstance(value, BaseModel):
        return value.model_dump(mode="python", exclude_none=True)
    if isinstance(value, dict):
        return dict(value)
    return {}


def _validate_params_override(code: str, params_override: dict | None) -> dict:
    """校验成员参数覆盖只能覆写策略已定义的 default_params。"""
    normalized = _normalize_params_override(params_override)
    if not normalized:
        return {}

    registry = get_registry()
    meta = registry.get_meta(code)
    if meta is None:
        raise ValueError(f"策略 {code} 不存在")

    allowed_keys = set(meta.default_params.keys())
    invalid_keys = sorted(set(normalized.keys()) - allowed_keys)
    if invalid_keys:
        raise ValueError(f"策略 {code} 不支持以下参数覆盖: {', '.join(invalid_keys)}")

    coerced: dict[str, object] = {}
    for key, value in normalized.items():
        default_value = meta.default_params[key]
        try:
            if isinstance(default_value, bool):
                if isinstance(value, bool):
                    coerced[key] = value
                elif isinstance(value, str) and value.lower() in {
                    "true",
                    "false",
                    "1",
                    "0",
                }:
                    coerced[key] = value.lower() in {"true", "1"}
                else:
                    raise ValueError
            elif isinstance(default_value, int) and not isinstance(default_value, bool):
                if value is None or isinstance(value, bool):
                    raise ValueError
                if isinstance(value, int):
                    coerced[key] = value
                elif isinstance(value, float):
                    if not value.is_integer():
                        raise ValueError
                    coerced[key] = int(value)
                elif isinstance(value, str):
                    stripped = value.strip()
                    if not stripped:
                        raise ValueError
                    if stripped.startswith(("+", "-")):
                        sign = stripped[0]
                        digits = stripped[1:]
                    else:
                        sign = ""
                        digits = stripped
                    if not digits.isdigit():
                        raise ValueError
                    coerced[key] = int(f"{sign}{digits}")
                else:
                    raise ValueError
            elif isinstance(default_value, float):
                if value is None:
                    raise ValueError
                coerced[key] = float(value)
            else:
                if value is None:
                    raise ValueError
                coerced[key] = value
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"策略 {code} 的参数 {key} 值无效，应与默认参数类型一致"
            ) from exc
    return coerced


def _validate_weight_mode(weight_mode: str) -> None:
    if weight_mode not in _SUPPORTED_WEIGHT_MODES:
        raise ValueError(
            f"不支持的 weight_mode={weight_mode}，仅支持: {', '.join(sorted(_SUPPORTED_WEIGHT_MODES))}"
        )


def _validate_capacity_params(
    *,
    max_positions: int,
    max_position_pct: float | None,
    cooldown_days: int,
) -> None:
    if not isinstance(max_positions, int) or isinstance(max_positions, bool) or max_positions < 1:
        raise ValueError(f"max_positions 必须为 >= 1 的整数，当前值={max_positions!r}")
    if max_position_pct is not None:
        if isinstance(max_position_pct, bool):
            raise ValueError("max_position_pct 不能为布尔值")
        try:
            pct = float(max_position_pct)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"max_position_pct 必须为 (0, 1] 之间的数字或 null，当前值={max_position_pct!r}"
            ) from exc
        if not (0.0 < pct <= 1.0):
            raise ValueError(
                f"max_position_pct 必须在 (0, 1] 之间或设为 null（取消单票比例上限），当前值={pct}"
            )
    if not isinstance(cooldown_days, int) or isinstance(cooldown_days, bool) or cooldown_days < 0:
        raise ValueError(f"cooldown_days 必须为 >= 0 的整数，当前值={cooldown_days!r}")


def _validate_selection_filters(selection_filters: Any | None) -> None:
    """Phase B-18（差距报告 3.11 止血）：校验 selection_filters 新增字段。

    当前仅校验 ``min_market_cap_hard_filter_strict``：必须为 bool 或 None；
    int/float/字符串一律拒绝落库，避免 runtime helper 吞错。
    其余字段沿用 ``SelectionFilters(extra='allow')`` 透传。
    """
    if selection_filters is None:
        return
    if isinstance(selection_filters, BaseModel):
        data = selection_filters.model_dump(mode="python", exclude_none=False)
    elif isinstance(selection_filters, dict):
        data = selection_filters
    else:
        return

    if MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY in data:
        raw = data[MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY]
        if raw is None:
            return
        if not isinstance(raw, bool):
            raise ValueError(
                "selection_filters.min_market_cap_hard_filter_strict 必须为布尔值"
            )


def _validate_action_policy(
    action_policy: dict | None,
    signal_threshold: float,
) -> None:
    policy = dict(action_policy or {})
    threshold_fields = [
        "open_threshold",
        "add_threshold",
        "reduce_threshold",
        "exit_threshold",
        "reduce_fraction",
    ]
    for field in threshold_fields:
        if field not in policy:
            continue
        try:
            policy[field] = float(policy[field])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"action_policy.{field} 必须为数字") from exc

    open_threshold = float(policy.get("open_threshold", signal_threshold))
    add_threshold = policy.get("add_threshold")
    reduce_threshold = policy.get("reduce_threshold")
    exit_threshold = policy.get("exit_threshold")
    reduce_fraction = policy.get("reduce_fraction")

    for name, value in {
        "open_threshold": open_threshold,
        "add_threshold": add_threshold,
        "reduce_threshold": reduce_threshold,
        "exit_threshold": exit_threshold,
    }.items():
        if value is None:
            continue
        if not 0.0 <= float(value) <= 1.0:
            raise ValueError(f"action_policy.{name} 必须在 0~1 之间")

    if add_threshold is not None and float(add_threshold) < open_threshold:
        raise ValueError("action_policy.add_threshold 不得小于 open_threshold")
    if reduce_threshold is not None and float(reduce_threshold) >= open_threshold:
        raise ValueError("action_policy.reduce_threshold 必须小于 open_threshold")
    if (
        reduce_threshold is not None
        and exit_threshold is not None
        and float(exit_threshold) > float(reduce_threshold)
    ):
        raise ValueError("action_policy.exit_threshold 不得大于 reduce_threshold")
    if reduce_fraction is not None and not 0.0 < float(reduce_fraction) < 1.0:
        raise ValueError("action_policy.reduce_fraction 必须在 0~1 之间（不含端点）")

    # Phase B-15（差距报告 2.5 "分批入场"止血）：initial_size_fraction 必须在 (0, 1]。
    # 未配置 / None → 视为默认 1.0 不生效。
    if "initial_size_fraction" in policy:
        raw_frac = policy["initial_size_fraction"]
        if raw_frac is not None:
            try:
                frac = float(raw_frac)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "action_policy.initial_size_fraction 必须为数字"
                ) from exc
            if not (0.0 < frac <= 1.0):
                raise ValueError(
                    "action_policy.initial_size_fraction 必须在 (0, 1] 区间（含 1.0 表示一次性满仓）"
                )

    # Phase B-13：最小触发数门槛（差距报告 2.3 "单 hunt 触发陷阱"）。
    # 仅做类型和下界校验；默认 1 保持向后兼容，>=2 强制多信号共振。
    for name in ("min_triggered_hunts_for_open", "min_triggered_hunts_for_add"):
        if name not in policy:
            continue
        raw = policy[name]
        try:
            value = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"action_policy.{name} 必须为整数") from exc
        if value < 1:
            raise ValueError(f"action_policy.{name} 必须 >= 1")

    # Phase B-17：MISSING_DATA 处理策略（差距报告 3.6 "aggregator 的 MISSING_DATA 行为单一"止血）。
    # None / 缺省 → aggregator 默认 "tolerant"，此处不强制写入 policy 字典，
    # 让底层 ``_coerce_missing_data_policy`` 统一解释（行为保持向后兼容）。
    if "missing_data_policy" in policy:
        raw_policy = policy["missing_data_policy"]
        if raw_policy is not None:
            if not isinstance(raw_policy, str):
                raise ValueError("action_policy.missing_data_policy 必须为字符串")
            if raw_policy not in _SUPPORTED_MISSING_DATA_POLICIES:
                raise ValueError(
                    "action_policy.missing_data_policy 仅支持: "
                    + ", ".join(sorted(_SUPPORTED_MISSING_DATA_POLICIES))
                )

    if "open_window_buy_budget" in policy:
        raw_ow = policy["open_window_buy_budget"]
        if raw_ow is not None:
            if not isinstance(raw_ow, dict):
                raise ValueError("action_policy.open_window_buy_budget 必须为对象或 null")
            enabled = raw_ow.get("enabled", False)
            if not isinstance(enabled, bool):
                raise ValueError(
                    "action_policy.open_window_buy_budget.enabled 必须为布尔值"
                )
            end_time = raw_ow.get("end_time", "10:00")
            if not isinstance(end_time, str) or ":" not in end_time:
                raise ValueError(
                    "action_policy.open_window_buy_budget.end_time 必须为 HH:MM 格式"
                )
            parts = end_time.strip().split(":")
            if len(parts) != 2 or not all(p.isdigit() for p in parts):
                raise ValueError(
                    f"action_policy.open_window_buy_budget.end_time 非法: {end_time!r}"
                )
            hh, mm = int(parts[0]), int(parts[1])
            if not (0 <= hh <= 23 and 0 <= mm <= 59) or (hh == 0 and mm == 0):
                raise ValueError(
                    f"action_policy.open_window_buy_budget.end_time 超出范围: {end_time!r}"
                )
            divisor = raw_ow.get("divisor")
            if divisor is not None:
                if isinstance(divisor, bool) or not isinstance(divisor, int) or divisor < 1:
                    raise ValueError(
                        "action_policy.open_window_buy_budget.divisor 必须为 >= 1 的整数或 null"
                    )


class StrategyGroupService:
    """策略组 CRUD 服务。"""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.provider = AkshareProvider()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def list_groups(self, enabled_only: bool = False) -> list[StrategyGroup]:
        """列出所有策略组，可按 enabled 过滤。"""
        q = self.db.query(StrategyGroup)
        if enabled_only:
            q = q.filter(StrategyGroup.enabled.is_(True))
        return q.order_by(StrategyGroup.created_at.desc()).all()

    def get_group(self, group_id: int) -> StrategyGroup | None:
        """按 ID 获取策略组，不存在返回 None。"""
        return self.db.get(StrategyGroup, group_id)

    def _load_stock_df(self) -> Any:
        cached = _get_phase_a_cache("phase_a_stock_list")
        if cached is not None:
            return cached
        result = self.provider.security_master.get_stock_list()
        if not result.available or result.data is None:
            detail = (
                result.error_message
                or result.degrade_reason
                or "股票列表 provider 不可用"
            )
            raise ValueError(f"股票池统计加载失败：{detail}")
        return _set_phase_a_cache("phase_a_stock_list", result.data)

    def _get_active_group_session_context(
        self, group_id: int
    ) -> tuple[int | None, list[str], dict[str, Any]]:
        session = (
            self.db.query(PaperTradingSession)
            .filter(
                PaperTradingSession.group_id == group_id,
                PaperTradingSession.status == "active",
            )
            .order_by(PaperTradingSession.created_at.desc())
            .first()
        )
        if session is None:
            return None, [], {}
        rows = (
            self.db.query(PaperPosition.symbol)
            .filter(
                PaperPosition.session_id == session.id,
                PaperPosition.quantity > 0,
            )
            .all()
        )
        return (
            session.id,
            [row[0] for row in rows if row and row[0]],
            dict(session.input_manifest or {}),
        )

    def _load_selection_trade_dates(
        self,
        selection_filters: dict[str, Any] | None,
        *,
        trade_date: str | None,
    ) -> list[str] | None:
        threshold_raw = (selection_filters or {}).get("exclude_new_listing_days_lt")
        if threshold_raw in (None, "", False):
            return None
        try:
            threshold = int(threshold_raw)
        except (TypeError, ValueError):
            return None
        if threshold <= 0:
            return None

        end_date = (trade_date or "")[:10] or datetime.now(
            ZoneInfo("Asia/Shanghai")
        ).date().isoformat()
        start_date = build_trade_calendar_window_start(end_date, threshold)
        result = self.provider.bars.get_trade_calendar(start_date, end_date)
        if not result.available or not result.data:
            return None
        return [str(item)[:10] for item in result.data if str(item).strip()]

    def _get_latest_group_candidate_snapshot(
        self,
        group_id: int,
        *,
        trade_date: str | None = None,
        selection_filter_hash: str | None = None,
    ) -> StrategyGroupCandidateSnapshot | None:
        requested_trade_date = _normalize_trade_date(trade_date)
        query = self.db.query(StrategyGroupCandidateSnapshot).filter(
            StrategyGroupCandidateSnapshot.group_id == group_id,
            StrategyGroupCandidateSnapshot.trade_date <= requested_trade_date,
        )
        if selection_filter_hash:
            query = query.filter(
                StrategyGroupCandidateSnapshot.selection_filter_hash
                == selection_filter_hash
            )
        window_start = self._resolve_snapshot_window_start(requested_trade_date)
        if window_start:
            query = query.filter(
                StrategyGroupCandidateSnapshot.trade_date >= window_start
            )
        return query.order_by(StrategyGroupCandidateSnapshot.trade_date.desc()).first()

    def _resolve_snapshot_window_start(self, trade_date: str) -> str | None:
        try:
            end_dt = datetime.fromisoformat(trade_date[:10]).date()
        except ValueError:
            return None
        calendar_start = (end_dt - timedelta(days=12)).isoformat()
        try:
            result = self.provider.bars.get_trade_calendar(
                calendar_start, trade_date[:10]
            )
        except Exception:
            result = None
        if result is not None and result.available and result.data:
            dates = [
                str(item)[:10]
                for item in result.data
                if str(item)[:10] <= trade_date[:10]
            ]
            if dates:
                return dates[-min(3, len(dates))]
        return (end_dt - timedelta(days=6)).isoformat()

    def get_market_universe_base_snapshot(
        self, trade_date: str | None = None
    ) -> dict[str, Any]:
        stock_df = self._load_stock_df()
        return _build_market_universe_base_snapshot(
            stock_df,
            trade_date=_normalize_trade_date(trade_date),
        )

    def get_group_coverage_audit(
        self,
        group_id: int,
        *,
        trade_date: str | None = None,
    ) -> dict[str, Any]:
        """Phase B-18（差距报告 3.11 P2 止血）：每策略组 selection_filter 级的 ready/degraded + 覆盖率审计。

        - 重新调用 ``resolve_selection_filters_with_contracts``，以当前 stock 列表 + daily_bars
          动态计算每条 filter 的运行态；
        - 按 ``selection_filters`` 中实际配置的 key 生成审计项（未配置的硬过滤不列出，
          未支持的配置值以 ``unsupported`` 透出）；
        - ``market_cap_coverage_summary`` 与 ``filter=min_market_cap`` 的覆盖率共享同一来源，
          确保前端在创建/编辑组前能看到"严格 / best-effort 两种模式下的真实效果"。
        """
        group = self.get_group(group_id)
        if group is None:
            raise ValueError(f"策略组 {group_id} 不存在")

        target_trade_date = _normalize_trade_date(trade_date)
        selection_filters: dict[str, Any] = dict(group.selection_filters or {})

        stock_df = self._load_stock_df()
        selection_trade_dates = self._load_selection_trade_dates(
            selection_filters,
            trade_date=target_trade_date,
        )
        resolution = resolve_selection_filters_with_contracts(
            stock_df,
            selection_filters,
            db=self.db,
            trade_dates=selection_trade_dates,
            trade_date=target_trade_date,
        )

        effective_filters = dict(resolution.effective_filters)
        notes = list(resolution.notes)
        coverage_summary = dict(resolution.market_cap_coverage_summary)

        filters: list[dict[str, Any]] = []

        # 1. boards（硬约束；始终 ready）——若显式配置则透出，否则透出 default main-board
        raw_boards = selection_filters.get("boards")
        if raw_boards is not None:
            filters.append(
                {
                    "filter_key": "boards",
                    "configured_value": raw_boards,
                    "status": "ready",
                    "reason": None,
                    "coverage_ratio": None,
                    "scope_total": None,
                    "covered_count": None,
                    "strict_mode": None,
                }
            )

        # 2. exclude_st
        if "exclude_st" in selection_filters:
            filters.append(
                {
                    "filter_key": "exclude_st",
                    "configured_value": selection_filters.get("exclude_st"),
                    "status": "ready",
                    "reason": None,
                    "coverage_ratio": None,
                    "scope_total": None,
                    "covered_count": None,
                    "strict_mode": None,
                }
            )

        # 3. exclude_new_listing_days_lt
        listing_threshold_raw = selection_filters.get("exclude_new_listing_days_lt")
        if listing_threshold_raw not in (None, "", False):
            listed_cutoff = str(
                effective_filters.get("__new_listing_cutoff_trade_date") or ""
            ).strip()
            if listed_cutoff:
                listing_status = "ready"
                listing_reason = f"已按交易日口径执行上市天数过滤（cutoff_trade_date={listed_cutoff}）。"
            else:
                listing_status = "degraded"
                listing_reason = "交易日历或 listed_date 覆盖不足，已按字段契约降级跳过上市天数过滤。"
            filters.append(
                {
                    "filter_key": "exclude_new_listing_days_lt",
                    "configured_value": listing_threshold_raw,
                    "status": listing_status,
                    "reason": listing_reason,
                    "coverage_ratio": None,
                    "scope_total": None,
                    "covered_count": None,
                    "strict_mode": None,
                }
            )

        # 4. min_market_cap + 严格模式旗标
        min_mc_raw = selection_filters.get("min_market_cap")
        if min_mc_raw not in (None, "", False):
            try:
                min_mc_value = float(min_mc_raw)
            except (TypeError, ValueError):
                min_mc_value = 0.0
            mc_status = (
                "ready" if coverage_summary.get("status") == "ready" else "degraded"
            )
            scope_total = coverage_summary.get("candidate_total")
            covered_count = coverage_summary.get("derived_count")
            coverage_ratio = coverage_summary.get("coverage_ratio")
            strict_mode = bool(
                selection_filters.get(MIN_MARKET_CAP_HARD_FILTER_STRICT_KEY, False)
            )
            if mc_status == "ready":
                reason_parts = [
                    (
                        f"已按亿元口径执行硬过滤，派生来源 daily_bars.close × "
                        f"security_instruments.total_shares（截至 "
                        f"{coverage_summary.get('asof_trade_date') or target_trade_date}）。"
                    )
                ]
                if covered_count is not None and scope_total is not None:
                    reason_parts.append(f"市值派生覆盖 {covered_count}/{scope_total}")
                if (
                    scope_total
                    and covered_count is not None
                    and covered_count < scope_total
                ):
                    if strict_mode:
                        reason_parts.append(
                            "；严格模式下未派生出市值的标的会被剔除，口径不会被动放宽。"
                        )
                    else:
                        reason_parts.append(
                            "；best-effort 模式下未派生标的跳过市值比较，实际筛选口径可能放宽。"
                        )
                mc_reason = "".join(reason_parts)
            else:
                mc_reason = (
                    "市值派生链路不可用（daily_bars 或 security_instruments 缺失），"
                    "已按字段契约降级跳过 min_market_cap 硬过滤。"
                )
            filters.append(
                {
                    "filter_key": "min_market_cap",
                    "configured_value": min_mc_value,
                    "status": mc_status,
                    "reason": mc_reason,
                    "coverage_ratio": coverage_ratio,
                    "scope_total": scope_total,
                    "covered_count": covered_count,
                    "strict_mode": strict_mode,
                }
            )

        # 5. min_turnover_rate —— 当前属 "配置保留项"，始终降级
        if selection_filters.get("min_turnover_rate") not in (None, "", False):
            filters.append(
                {
                    "filter_key": "min_turnover_rate",
                    "configured_value": selection_filters.get("min_turnover_rate"),
                    "status": "degraded",
                    "reason": (
                        "selection_filters.min_turnover_rate 当前未实现硬过滤，已降级跳过；"
                        "换手率筛选仅由 Phase A execution_prefilter 按其内置阈值独立生效。"
                    ),
                    "coverage_ratio": None,
                    "scope_total": None,
                    "covered_count": None,
                    "strict_mode": None,
                }
            )

        return {
            "group_id": group.id,
            "group_name": group.name,
            "trade_date": target_trade_date,
            "asof_trade_date": coverage_summary.get("asof_trade_date"),
            "selection_filter_status": resolution.status,
            "filters": filters,
            "market_cap_coverage_summary": coverage_summary,
            "notes": notes,
        }

    def list_group_candidate_summaries(
        self,
        *,
        group_ids: list[int] | None = None,
        trade_date: str | None = None,
    ) -> list[dict[str, Any]]:
        target_trade_date = _normalize_trade_date(trade_date)
        query = self.db.query(StrategyGroup).order_by(StrategyGroup.id.asc())
        if group_ids:
            query = query.filter(StrategyGroup.id.in_(group_ids))
        groups = query.all()
        items: list[dict[str, Any]] = []
        for group in groups:
            active_session_id, held_symbols, active_session_manifest = (
                self._get_active_group_session_context(group.id)
            )
            if (
                active_session_id
                and _manifest_has_candidate_counts(active_session_manifest)
                and _manifest_matches_trade_date(
                    active_session_manifest, target_trade_date
                )
            ):
                items.append(
                    _build_group_snapshot_from_manifest(
                        group_id=group.id,
                        group_name=group.name,
                        trade_date=target_trade_date,
                        active_session_id=active_session_id,
                        held_symbols=held_symbols,
                        manifest=active_session_manifest,
                    )
                )
                continue
            persisted_snapshot = self._get_latest_group_candidate_snapshot(
                group.id,
                trade_date=target_trade_date,
                selection_filter_hash=build_selection_filter_hash(
                    group.selection_filters, universe_scope=group.universe_scope
                ),
            )
            if persisted_snapshot is not None:
                items.append(
                    _build_group_snapshot_from_persisted_snapshot(
                        persisted_snapshot,
                        group_name=group.name,
                        active_session_id=active_session_id,
                        requested_trade_date=target_trade_date,
                    )
                )
                continue
            items.append(
                _build_empty_group_candidate_snapshot(
                    group_id=group.id,
                    group_name=group.name,
                    trade_date=target_trade_date,
                    active_session_id=active_session_id,
                    held_symbols=held_symbols,
                )
            )
        return items

    def get_group_candidate_preview(
        self,
        group_id: int,
        *,
        trade_date: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        group = self.get_group(group_id)
        if group is None:
            raise ValueError(f"策略组 {group_id} 不存在")
        active_session_id, held_symbols, _ = self._get_active_group_session_context(
            group_id
        )
        target_trade_date = _normalize_trade_date(trade_date)
        persisted_snapshot = self._get_latest_group_candidate_snapshot(
            group_id,
            trade_date=target_trade_date,
            selection_filter_hash=build_selection_filter_hash(
                group.selection_filters, universe_scope=group.universe_scope
            ),
        )
        if persisted_snapshot is not None:
            snapshot = _build_group_snapshot_from_persisted_snapshot(
                persisted_snapshot,
                group_name=group.name,
                active_session_id=active_session_id,
                requested_trade_date=target_trade_date,
            )
            preview_limit = max(1, min(int(limit), 200))
            snapshot["candidate_symbols"] = snapshot["candidate_symbols"][
                :preview_limit
            ]
            return snapshot
        snapshot = _build_empty_group_candidate_snapshot(
            group_id=group.id,
            group_name=group.name,
            trade_date=target_trade_date,
            active_session_id=active_session_id,
            held_symbols=held_symbols,
        )
        preview_limit = max(1, min(int(limit), 200))
        snapshot["candidate_symbols"] = snapshot["candidate_symbols"][:preview_limit]
        return snapshot

    def _refresh_member_signature(self, group_id: int) -> str:
        members = (
            self.db.query(StrategyGroupMember)
            .filter(StrategyGroupMember.group_id == group_id)
            .all()
        )
        signature = _build_member_signature_from_inputs(members)
        group = self.get_group(group_id)
        if group is not None:
            group.member_signature = signature
        return signature

    def _build_group_snapshot(self, group_id: int) -> dict[str, Any] | None:
        group = self.get_group(group_id)
        if group is None:
            return None

        members = (
            self.db.query(StrategyGroupMember)
            .filter(StrategyGroupMember.group_id == group_id)
            .order_by(StrategyGroupMember.display_order, StrategyGroupMember.id)
            .all()
        )
        return {
            "group": {
                "id": group.id,
                "name": group.name,
                "description": group.description,
                "enabled": group.enabled,
                "universe_scope": group.universe_scope,
                "selection_filters": group.selection_filters,
                "rebalance_schedule": group.rebalance_schedule,
                "signal_threshold": group.signal_threshold,
                "weight_mode": group.weight_mode,
                "risk_budget": group.risk_budget,
                "max_positions": group.max_positions,
                "max_position_pct": group.max_position_pct,
                "cooldown_days": group.cooldown_days,
                "avoid_policy": group.avoid_policy,
                "execution_constraints": group.execution_constraints,
                "action_policy": group.action_policy,
                "member_signature": group.member_signature,
            },
            "members": [
                {
                    "id": m.id,
                    "strategy_code": m.strategy_code,
                    "weight": m.weight,
                    "params_override": _normalize_params_override(m.params_override),
                    "role": m.role,
                    "notes": m.notes,
                    "display_order": m.display_order,
                    "enabled": m.enabled,
                    "mutex_group": m.mutex_group,
                }
                for m in members
            ],
        }

    def _write_audit_log(self, group_id: int, action: str) -> None:
        self.db.add(
            StrategyGroupAuditLog(
                group_id=group_id,
                action=action,
                snapshot_json=self._build_group_snapshot(group_id),
                changed_by=None,
            )
        )

    # ------------------------------------------------------------------
    # 重复检测
    # ------------------------------------------------------------------

    def _check_duplicate_group(self, payload: StrategyGroupCreatePayload) -> None:
        """检查是否存在策略成员和核心参数完全相同的策略组，存在则抛出 ValueError。"""
        if not payload.members:
            return

        new_member_signature = _build_member_signature_from_inputs(payload.members)

        groups = (
            self.db.query(StrategyGroup)
            .filter(StrategyGroup.member_signature == new_member_signature)
            .all()
        )
        for group in groups:
            # 成员相同，再比较核心参数
            if (
                group.signal_threshold == payload.signal_threshold
                and group.weight_mode == payload.weight_mode
                and group.max_positions == payload.max_positions
                and group.max_position_pct == payload.max_position_pct
                and group.avoid_policy == payload.avoid_policy
                and (group.action_policy or {}) == (payload.action_policy or {})
            ):
                raise ValueError(
                    f"已存在相同配置的策略组 '{group.name}'（相同的策略成员和核心参数），请修改后重试"
                )

    # ------------------------------------------------------------------
    # 创建
    # ------------------------------------------------------------------

    def create_group(self, payload: StrategyGroupCreatePayload) -> StrategyGroup:
        """
        创建策略组。
        - 校验 name 唯一
        - 校验 members 中每个 strategy_code 必须在注册表中存在且 status=enabled
        - 写入 strategy_groups + strategy_group_members
        """
        # 校验 name 唯一
        existing = (
            self.db.query(StrategyGroup)
            .filter(StrategyGroup.name == payload.name)
            .first()
        )
        if existing is not None:
            raise ValueError(f"策略组名称 '{payload.name}' 已存在")

        _validate_weight_mode(payload.weight_mode)
        _validate_action_policy(payload.action_policy, payload.signal_threshold)
        _validate_selection_filters(payload.selection_filters)
        _validate_capacity_params(
            max_positions=payload.max_positions,
            max_position_pct=payload.max_position_pct,
            cooldown_days=payload.cooldown_days,
        )

        # 校验所有成员策略均为 enabled
        for member_input in payload.members:
            _validate_strategy_enabled(member_input.strategy_code)
            member_input.params_override = _validate_params_override(
                member_input.strategy_code,
                member_input.params_override,
            )

        # 校验成员+参数完全相同的策略组是否已存在
        self._check_duplicate_group(payload)

        # 创建策略组主记录
        group = StrategyGroup(
            name=payload.name,
            description=payload.description,
            enabled=payload.enabled,
            universe_scope=payload.universe_scope,
            selection_filters=_normalize_json_config(payload.selection_filters),
            rebalance_schedule=payload.rebalance_schedule,
            signal_threshold=payload.signal_threshold,
            weight_mode=payload.weight_mode,
            risk_budget=_normalize_json_config(payload.risk_budget),
            max_positions=payload.max_positions,
            max_position_pct=payload.max_position_pct,
            cooldown_days=payload.cooldown_days,
            avoid_policy=payload.avoid_policy,
            execution_constraints=_normalize_json_config(payload.execution_constraints),
            action_policy=payload.action_policy,
            member_signature=_build_member_signature_from_inputs(payload.members),
        )
        self.db.add(group)
        self.db.flush()  # 获取 group.id

        # 写入初始成员
        for member_input in payload.members:
            member = StrategyGroupMember(
                group_id=group.id,
                strategy_code=member_input.strategy_code,
                weight=member_input.weight,
                params_override=_normalize_params_override(
                    member_input.params_override
                ),
                role=member_input.role,
                notes=member_input.notes,
                display_order=member_input.display_order,
                mutex_group=_normalize_mutex_group(member_input.mutex_group),
                enabled=member_input.enabled,
            )
            self.db.add(member)

        self._write_audit_log(group.id, "create")

        self.db.commit()
        self.db.refresh(group)
        return group

    # ------------------------------------------------------------------
    # 更新
    # ------------------------------------------------------------------

    def update_group(
        self, group_id: int, payload: StrategyGroupUpdatePayload
    ) -> StrategyGroup:
        """
        更新策略组组级运行参数。
        不允许更新 members（走 add_member / remove_member）。
        """
        group = self.get_group(group_id)
        if group is None:
            raise ValueError(f"策略组 {group_id} 不存在")

        # 仅更新 payload 中非 None 的字段；max_position_pct 显式传 null 时允许取消单票上限
        update_fields = payload.model_dump(mode="python", exclude_none=True)
        if "max_position_pct" in payload.model_fields_set and payload.max_position_pct is None:
            update_fields["max_position_pct"] = None
        for json_field in (
            "selection_filters",
            "risk_budget",
            "execution_constraints",
        ):
            if json_field in update_fields:
                update_fields[json_field] = _normalize_json_config(
                    update_fields[json_field]
                )

        effective_weight_mode = update_fields.get("weight_mode", group.weight_mode)
        effective_signal_threshold = update_fields.get(
            "signal_threshold", group.signal_threshold
        )
        effective_action_policy = update_fields.get(
            "action_policy", group.action_policy
        )
        effective_max_positions = update_fields.get(
            "max_positions", group.max_positions
        )
        effective_max_position_pct = (
            update_fields["max_position_pct"]
            if "max_position_pct" in update_fields
            else group.max_position_pct
        )
        effective_cooldown_days = update_fields.get(
            "cooldown_days", group.cooldown_days
        )
        _validate_weight_mode(effective_weight_mode)
        _validate_action_policy(effective_action_policy, effective_signal_threshold)
        _validate_capacity_params(
            max_positions=effective_max_positions,
            max_position_pct=effective_max_position_pct,
            cooldown_days=effective_cooldown_days,
        )
        if "selection_filters" in update_fields:
            _validate_selection_filters(update_fields["selection_filters"])

        # 如果更新 name，校验唯一性
        if "name" in update_fields and update_fields["name"] != group.name:
            existing = (
                self.db.query(StrategyGroup)
                .filter(StrategyGroup.name == update_fields["name"])
                .first()
            )
            if existing is not None:
                raise ValueError(f"策略组名称 '{update_fields['name']}' 已存在")

        for field_name, value in update_fields.items():
            setattr(group, field_name, value)

        self._refresh_member_signature(group.id)
        self._write_audit_log(group.id, "update")

        self.db.commit()
        self.db.refresh(group)
        return group

    # ------------------------------------------------------------------
    # 删除
    # ------------------------------------------------------------------

    def delete_group(self, group_id: int) -> bool:
        """删除策略组（同时删除所有成员）。返回是否成功删除。"""
        group = self.get_group(group_id)
        if group is None:
            return False

        self._write_audit_log(group_id, "delete")

        # 1) 删除关联 paper_trading 会话及其子表
        paper_session_ids = [
            session_id
            for (session_id,) in self.db.query(PaperTradingSession.id)
            .filter(PaperTradingSession.group_id == group_id)
            .all()
        ]
        if paper_session_ids:
            self.db.query(PaperTrade).filter(
                PaperTrade.session_id.in_(paper_session_ids)
            ).delete(synchronize_session=False)
            self.db.query(PaperPosition).filter(
                PaperPosition.session_id.in_(paper_session_ids)
            ).delete(synchronize_session=False)
            self.db.query(PaperDailySnapshot).filter(
                PaperDailySnapshot.session_id.in_(paper_session_ids)
            ).delete(synchronize_session=False)
            self.db.query(DecisionSnapshot).filter(
                DecisionSnapshot.context_type == "paper_trading",
                DecisionSnapshot.context_id.in_(paper_session_ids),
            ).delete(synchronize_session=False)
            self.db.query(RunQueryRecord).filter(
                RunQueryRecord.context_type == "paper_trading",
                RunQueryRecord.context_id.in_(paper_session_ids),
            ).delete(synchronize_session=False)
            self.db.query(EventScoreSnapshot).filter(
                EventScoreSnapshot.context_type == "paper_trading",
                EventScoreSnapshot.context_id.in_(paper_session_ids),
            ).delete(synchronize_session=False)
            self.db.query(PaperTradingSession).filter(
                PaperTradingSession.id.in_(paper_session_ids)
            ).delete(synchronize_session=False)

        # 2) 删除成员与策略组
        # 审计日志随策略组删除，兼容未执行 ondelete 迁移的历史库
        self.db.query(StrategyGroupAuditLog).filter(
            StrategyGroupAuditLog.group_id == group_id
        ).delete(synchronize_session=False)
        self.db.query(StrategyGroupCandidateSnapshot).filter(
            StrategyGroupCandidateSnapshot.group_id == group_id
        ).delete(synchronize_session=False)

        self.db.query(StrategyGroupMember).filter(
            StrategyGroupMember.group_id == group_id
        ).delete(synchronize_session=False)

        self.db.delete(group)
        self.db.commit()
        return True

    # ------------------------------------------------------------------
    # 成员管理
    # ------------------------------------------------------------------

    def get_members(self, group_id: int) -> list[StrategyGroupMember]:
        """获取策略组所有成员列表，按 display_order 排序。"""
        return (
            self.db.query(StrategyGroupMember)
            .filter(StrategyGroupMember.group_id == group_id)
            .order_by(StrategyGroupMember.display_order, StrategyGroupMember.id)
            .all()
        )

    def add_member(
        self, group_id: int, payload: MemberAddPayload
    ) -> StrategyGroupMember:
        """
        向策略组添加成员。
        - 校验 strategy_code 是 enabled
        - 校验组内不重复
        - 校验策略组存在
        """
        # 校验策略组存在
        group = self.get_group(group_id)
        if group is None:
            raise ValueError(f"策略组 {group_id} 不存在")

        # 校验策略为 enabled
        _validate_strategy_enabled(payload.strategy_code)
        params_override = _validate_params_override(
            payload.strategy_code,
            payload.params_override,
        )

        # 校验组内不重复
        existing_member = (
            self.db.query(StrategyGroupMember)
            .filter(
                StrategyGroupMember.group_id == group_id,
                StrategyGroupMember.strategy_code == payload.strategy_code,
            )
            .first()
        )
        if existing_member is not None:
            raise ValueError(
                f"策略 {payload.strategy_code} 已在策略组 {group_id} 中，不可重复添加"
            )

        member = StrategyGroupMember(
            group_id=group_id,
            strategy_code=payload.strategy_code,
            weight=payload.weight,
            params_override=params_override,
            role=payload.role,
            notes=payload.notes,
            display_order=payload.display_order,
            mutex_group=_normalize_mutex_group(payload.mutex_group),
            enabled=payload.enabled,
        )
        self.db.add(member)
        self.db.flush()
        self._refresh_member_signature(group_id)
        self._write_audit_log(group_id, "update")
        self.db.commit()
        self.db.refresh(member)
        return member

    def remove_member(self, group_id: int, strategy_code: str) -> bool:
        """从策略组移除成员。返回是否成功移除。"""
        member = (
            self.db.query(StrategyGroupMember)
            .filter(
                StrategyGroupMember.group_id == group_id,
                StrategyGroupMember.strategy_code == strategy_code,
            )
            .first()
        )
        if member is None:
            return False

        self.db.delete(member)
        self.db.flush()
        self._refresh_member_signature(group_id)
        self._write_audit_log(group_id, "update")
        self.db.commit()
        return True

    def update_member(
        self,
        group_id: int,
        strategy_code: str,
        payload: MemberUpdatePayload,
    ) -> StrategyGroupMember:
        """
        更新成员属性。
        仅允许更新 weight / enabled / role / notes / display_order / mutex_group。
        """
        member = (
            self.db.query(StrategyGroupMember)
            .filter(
                StrategyGroupMember.group_id == group_id,
                StrategyGroupMember.strategy_code == strategy_code,
            )
            .first()
        )
        if member is None:
            raise ValueError(f"策略组 {group_id} 中不存在策略成员 {strategy_code}")

        update_fields = payload.model_dump(exclude_none=True)
        if "params_override" in update_fields:
            update_fields["params_override"] = _validate_params_override(
                strategy_code,
                update_fields["params_override"],
            )
        if "mutex_group" in update_fields:
            update_fields["mutex_group"] = _normalize_mutex_group(
                update_fields["mutex_group"]
            )
        for field_name, value in update_fields.items():
            setattr(member, field_name, value)

        self._refresh_member_signature(group_id)
        self._write_audit_log(group_id, "update")
        self.db.commit()
        self.db.refresh(member)
        return member

    def backfill_active_session_mutex_groups(
        self, group_id: int, session_id: int
    ) -> dict[str, Any]:
        """把 live member 的 mutex_group 复制到指定 active/paused session 冻结快照。

        只改同 code 成员的 mutex_group，不刷新 weight / params / action_policy。
        必须由管理端点显式调用，禁止启动时自动执行。
        """
        group = self.get_group(group_id)
        if group is None:
            raise ValueError(f"策略组 {group_id} 不存在")
        session = self.db.get(PaperTradingSession, session_id)
        if session is None:
            raise ValueError(f"模拟交易会话 {session_id} 不存在")
        if session.group_id != group_id:
            raise ValueError(
                f"会话 {session_id} 属于策略组 {session.group_id}，不是 {group_id}"
            )
        if session.status not in ("active", "paused"):
            raise ValueError(
                f"会话 {session_id} 当前状态为 {session.status}，仅 active/paused 可回填"
            )

        live_members = self.get_members(group_id)
        live_mutex = {
            m.strategy_code: _normalize_mutex_group(m.mutex_group) for m in live_members
        }
        snapshot = dict(session.group_snapshot or {})
        members = list(snapshot.get("members") or [])
        before: dict[str, str | None] = {}
        after: dict[str, str | None] = {}
        changed = False
        updated_members: list[dict[str, Any]] = []
        for item in members:
            if not isinstance(item, dict):
                updated_members.append(item)
                continue
            code = str(item.get("strategy_code") or "")
            before[code] = item.get("mutex_group")
            if code in live_mutex:
                new_value = live_mutex[code]
                if item.get("mutex_group") != new_value:
                    item = dict(item)
                    item["mutex_group"] = new_value
                    changed = True
            after[code] = item.get("mutex_group")
            updated_members.append(item)

        if changed:
            snapshot["members"] = updated_members
            session.group_snapshot = snapshot
        manifest = dict(session.input_manifest or {})
        migrations = dict(manifest.get("migrations") or {})
        receipt = {
            "version": "abr_mutex_v1",
            "applied_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(
                timespec="seconds"
            ),
            "session_id": session_id,
            "group_id": group_id,
            "changed": changed,
            "before": before,
            "after": after,
        }
        migrations["abr_mutex_v1"] = receipt
        manifest["migrations"] = migrations
        session.input_manifest = manifest
        self.db.commit()
        self.db.refresh(session)
        return {
            "session_id": session_id,
            "group_id": group_id,
            "changed": changed,
            "before": before,
            "after": after,
            "receipt": receipt,
        }
