"""模拟盘盘后观测契约的共享纯函数与持久化入口。

这里集中维护 entry funnel、风险状态和费用状态的分析口径，供运行时 manifest
与只读盘后检查器共同使用，避免 daily/intraday/skill 各自复制一套统计语义。
"""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from math import isfinite
from typing import Any, Iterable, Mapping

OBSERVABILITY_SCHEMA_VERSION = 1
FEE_STATUS_ACTUAL = "actual"
FEE_STATUS_ESTIMATED = "estimated"
FEE_STATUS_CONFIRMED_ZERO = "confirmed_zero"
FEE_STATUS_MISSING = "missing"
FEE_STATUS_NOT_APPLICABLE = "not_applicable"


def _value(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _number(*values: Any) -> float | None:
    for value in values:
        if value is None or value == "":
            continue
        try:
            result = float(value)
        except (TypeError, ValueError):
            continue
        if isfinite(result):
            return result
    return None


def _generation_id(item: Any) -> str:
    extra = _dict(_value(item, "extra"))
    generation = extra.get("config_generation")
    if isinstance(generation, Mapping) and generation.get("generation_id"):
        return str(generation["generation_id"])
    # export_decision_snapshots 将 extra 映射为 detail；支持该只读格式，
    # 使检查器与运行时共用同一统计入口。
    detail = _dict(_value(item, "detail"))
    generation = detail.get("config_generation")
    if isinstance(generation, Mapping) and generation.get("generation_id"):
        return str(generation["generation_id"])
    return "generation_unknown"


def _snapshot_detail(snapshot: Any) -> dict[str, Any]:
    extra = _dict(_value(snapshot, "extra"))
    detail = _dict(_value(snapshot, "detail"))
    return {**extra, **detail}


def _primary_trigger(snapshot: Any) -> str:
    detail = _snapshot_detail(snapshot)
    thesis = _dict(detail.get("entry_thesis"))
    return str(
        thesis.get("primary_trigger")
        or detail.get("primary_trigger")
        or detail.get("top_hunt_code")
        or "unknown"
    )


def _dispatch_outcome(snapshot: Any) -> str:
    detail = _snapshot_detail(snapshot)
    dispatch = detail.get("dispatch")
    if isinstance(dispatch, Mapping) and dispatch.get("outcome"):
        return str(dispatch["outcome"])
    if _value(snapshot, "linked_trade_id") or _value(snapshot, "trade_id"):
        return "linked_trade"
    return "missing"


def _inc_nested(target: dict[str, dict[str, int]], first: str, second: str) -> None:
    bucket = target.setdefault(first, {})
    bucket[second] = bucket.get(second, 0) + 1


def summarize_entry_funnel(
    decisions: Iterable[Any], trades: Iterable[Any] = ()
) -> dict[str, Any]:
    """按 OPEN/ADD、outcome、primary 和 generation 汇总一个观测窗口。

    ``decision_count`` 保留每次决策；``unique_opportunities`` 以同一窗口内的
    ``symbol/action/primary`` 去重，避免一分钟重复 ADD 放大机会分母。
    """
    rows = list(decisions)
    trade_map = {
        str(_value(trade, "id")): trade
        for trade in trades
        if _value(trade, "id") is not None
    }
    by_action_outcome: dict[str, dict[str, int]] = {}
    by_primary_outcome: dict[str, dict[str, int]] = {}
    by_generation: dict[str, dict[str, int]] = {}
    opportunities: set[tuple[str, str, str]] = set()
    symbols: set[str] = set()
    ordered_count = 0
    ordered_filled_count = 0
    ordered_filled_quantity = 0
    actionable_count = 0

    for snapshot in rows:
        action = str(_value(snapshot, "final_action") or "unknown")
        if action not in {"open", "add"}:
            continue
        actionable_count += 1
        symbol = str(_value(snapshot, "symbol") or "unknown")
        primary = _primary_trigger(snapshot)
        outcome = _dispatch_outcome(snapshot)
        generation = _generation_id(snapshot)
        symbols.add(symbol)
        opportunities.add((symbol, action, primary))
        _inc_nested(by_action_outcome, action, outcome)
        _inc_nested(by_primary_outcome, primary, outcome)
        _inc_nested(by_generation, generation, outcome)

        if outcome == "ordered":
            ordered_count += 1
            linked_id = _value(snapshot, "linked_trade_id") or _value(
                snapshot, "trade_id"
            )
            trade = trade_map.get(str(linked_id)) if linked_id is not None else None
            filled_quantity = int(_number(_value(trade, "filled_quantity")) or 0)
            if filled_quantity > 0:
                ordered_filled_count += 1
                ordered_filled_quantity += filled_quantity

    return {
        "schema_version": OBSERVABILITY_SCHEMA_VERSION,
        "decision_count": len(rows),
        "actionable_count": actionable_count,
        "unique_symbol_count": len(symbols),
        "unique_opportunity_count": len(opportunities),
        "by_action_outcome": by_action_outcome,
        "by_primary_outcome": by_primary_outcome,
        "by_generation": by_generation,
        "ordered_count": ordered_count,
        "ordered_filled_count": ordered_filled_count,
        "ordered_filled_quantity": ordered_filled_quantity,
    }


def _sum_nested_by_date(
    by_date: Mapping[str, Any], key: str
) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = defaultdict(dict)
    for value in by_date.values():
        nested = value.get(key) if isinstance(value, Mapping) else None
        if not isinstance(nested, Mapping):
            continue
        for first, second_values in nested.items():
            if not isinstance(second_values, Mapping):
                continue
            bucket = result[first]
            for second, count in second_values.items():
                bucket[second] = bucket.get(second, 0) + int(count or 0)
    return {key: dict(value) for key, value in result.items()}


def merge_entry_funnel_manifest(
    manifest: Mapping[str, Any] | None,
    *,
    trade_date: str,
    summary: Mapping[str, Any],
    generated_at: datetime | None = None,
) -> dict[str, Any]:
    """幂等替换单日 funnel，并从单日视图重建累计视图。"""
    result = dict(manifest or {})
    funnel = _dict(result.get("entry_funnel"))
    by_date = {
        str(key): dict(value)
        for key, value in (funnel.get("by_date") or {}).items()
        if isinstance(value, Mapping)
    }
    day = dict(summary)
    day["trade_date"] = trade_date
    day["generated_at"] = (generated_at or datetime.now(timezone.utc)).isoformat()
    by_date[trade_date] = day
    cumulative = {
        "schema_version": OBSERVABILITY_SCHEMA_VERSION,
        "trade_days": len(by_date),
        "decision_count": sum(
            int(v.get("decision_count") or 0) for v in by_date.values()
        ),
        "actionable_count": sum(
            int(v.get("actionable_count") or 0) for v in by_date.values()
        ),
        "unique_opportunity_count": sum(
            int(v.get("unique_opportunity_count") or 0) for v in by_date.values()
        ),
        "ordered_count": sum(
            int(v.get("ordered_count") or 0) for v in by_date.values()
        ),
        "ordered_filled_count": sum(
            int(v.get("ordered_filled_count") or 0) for v in by_date.values()
        ),
        "ordered_filled_quantity": sum(
            int(v.get("ordered_filled_quantity") or 0) for v in by_date.values()
        ),
        "by_action_outcome": _sum_nested_by_date(by_date, "by_action_outcome"),
        "by_primary_outcome": _sum_nested_by_date(by_date, "by_primary_outcome"),
        "by_generation": _sum_nested_by_date(by_date, "by_generation"),
    }
    result["entry_funnel"] = {
        "schema_version": OBSERVABILITY_SCHEMA_VERSION,
        "latest_trade_date": trade_date,
        "latest": day,
        "by_date": by_date,
        "cumulative": cumulative,
    }
    return result


def build_risk_state(
    session: Any,
    *,
    account_snapshot: Mapping[str, Any] | None = None,
    observed_at: datetime | None = None,
    ledger: Any = None,
) -> dict[str, Any]:
    """生成风险执行观测，不修改风险配置也不触发暂停。

    若传入账户级 ``ledger``，按 ``net_withdrawn_total = withdrawn_total - reinvested_withdrawn_total``
    计算资金流调整权益与经济损益，避免已返投金额被重复加回。
    """
    manifest = _dict(_value(session, "input_manifest"))
    group_snapshot = _dict(_value(session, "group_snapshot"))
    risk_budget = _dict(group_snapshot.get("risk_budget"))
    budget = _number(_value(session, "max_loss_budget")) or 0.0
    baseline = _number(_value(session, "baseline_equity")) or 0.0

    source = "argument"
    account = dict(account_snapshot or {})
    if not account:
        metrics = _dict(_value(session, "metrics_json"))
        account = _dict(metrics.get("terminal_account"))
        source = "session.metrics_json" if account else "unavailable"
    current_equity = _number(
        account.get("total_equity"),
    )
    if current_equity is None:
        current_equity = _number(
            account.get("total_assets"), account.get("current_equity")
        )
    if current_equity is None:
        current_equity = _number(_value(session, "current_equity"))
        if current_equity is not None:
            source = "session_projection"

    gross_withdrawn: float | None = None
    reinvested_withdrawn: float | None = None
    net_withdrawn: float = 0.0
    cash_flow_adjustment = "not_available"
    if ledger is not None:
        gross_withdrawn = _number(_value(ledger, "withdrawn_total")) or 0.0
        reinvested_withdrawn = (
            _number(_value(ledger, "reinvested_withdrawn_total")) or 0.0
        )
        net_withdrawn = max(0.0, round(gross_withdrawn - reinvested_withdrawn, 2))
        ledger_principal = _number(_value(ledger, "principal"))
        if ledger_principal is not None and ledger_principal > 0:
            baseline = ledger_principal
        cash_flow_adjustment = "net_withdrawn_adjusted"

    adjusted_equity = (
        round(current_equity + net_withdrawn, 2) if current_equity is not None else None
    )
    economic_pnl = (
        round(adjusted_equity - baseline, 2)
        if adjusted_equity is not None and baseline > 0
        else None
    )
    loss = (
        max(0.0, round(baseline - adjusted_equity, 2))
        if adjusted_equity is not None
        else None
    )

    if budget <= 0:
        status = "disabled"
    elif adjusted_equity is None or baseline <= 0:
        status = "unavailable"
    elif loss is not None and loss >= budget:
        status = "triggered"
    else:
        status = "active"

    declared_drawdown_keys = {
        key: risk_budget.get(key)
        for key in ("max_daily_drawdown", "max_total_drawdown")
        if key in risk_budget
    }
    risk_control = group_snapshot.get("risk_control")
    return {
        "schema_version": OBSERVABILITY_SCHEMA_VERSION,
        "observed_at": (observed_at or datetime.now(timezone.utc)).isoformat(),
        "status": status,
        "account_source": source,
        "account_snapshot_at": account.get("synced_at"),
        "baseline_equity": baseline,
        "current_equity": current_equity,
        "adjusted_equity": adjusted_equity,
        "gross_withdrawn_total": gross_withdrawn,
        "reinvested_withdrawn_total": reinvested_withdrawn,
        "net_withdrawn_total": net_withdrawn if ledger is not None else None,
        "economic_pnl": economic_pnl,
        "baseline_loss": loss,
        "max_loss_budget": budget,
        "triggered": status == "triggered",
        "trigger_action": "pause_session_before_exit" if budget > 0 else "disabled",
        "open_position_protection_after_trigger": "not_provided_by_pause",
        "risk_budget_declared": declared_drawdown_keys,
        "risk_budget_enforcement": (
            "not_verified"
            if declared_drawdown_keys and risk_control is None
            else "declared"
        ),
        "risk_control_declared": risk_control,
        "cash_flow_adjustment": cash_flow_adjustment,
        "source_manifest_generation": (
            _dict(manifest.get("config_generation")).get("generation_id")
        ),
    }


def merge_risk_state(
    manifest: Mapping[str, Any] | None,
    risk_state: Mapping[str, Any],
) -> dict[str, Any]:
    result = dict(manifest or {})
    result["risk_state"] = deepcopy(dict(risk_state))
    return result


def refresh_session_observability(
    db: Any,
    session: Any,
    trade_date: str,
    *,
    account_snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """从持久化快照重算当日 funnel，并写入 session manifest。

    该函数不 commit；调用方把它放在现有 daily/intraday finalize 事务中。
    """
    from sqlalchemy import and_, func, select

    from app.db.models import DecisionSnapshot as D, PaperTrade
    from app.services.decision_snapshot_helper import trade_datetime_cst

    day_start = trade_datetime_cst(trade_date, 0, 0, 0)
    day_end = trade_datetime_cst(trade_date, 23, 59, 59) + timedelta(seconds=1)
    window = (
        D.context_type == "paper_trading",
        D.context_id == session.id,
        D.decision_time >= day_start,
        D.decision_time < day_end,
    )
    # 一条语句共享同一数据库快照。没有入场信号也保留全量计数行；不传输
    # 持有/退出决策或整份策略 JSON，也不依赖旧 ORM 对象里的成交状态。
    total = select(func.count().label("n")).select_from(D).where(*window).subquery()
    stmt = (
        select(
            total.c.n,
            D.symbol,
            D.final_action,
            D.linked_trade_id,
            D.extra["entry_thesis", "primary_trigger"].label("thesis_primary"),
            D.extra["primary_trigger"].label("primary_trigger"),
            D.extra["top_hunt_code"].label("top_hunt_code"),
            D.extra["dispatch", "outcome"].label("outcome"),
            D.extra["config_generation", "generation_id"].label("generation_id"),
            PaperTrade.filled_quantity,
        )
        .select_from(total)
        .outerjoin(D, and_(*window, D.final_action.in_(("open", "add"))))
        .outerjoin(PaperTrade, PaperTrade.id == D.linked_trade_id)
    )
    decisions, trades = [], []
    decision_count = 0
    for row in db.execute(stmt):
        decision_count = row.n
        if row.final_action is None:
            continue
        decisions.append(
            {
                "symbol": row.symbol,
                "final_action": row.final_action,
                "linked_trade_id": row.linked_trade_id,
                "extra": {
                    "entry_thesis": {"primary_trigger": row.thesis_primary},
                    "primary_trigger": row.primary_trigger,
                    "top_hunt_code": row.top_hunt_code,
                    "dispatch": {"outcome": row.outcome},
                    "config_generation": {"generation_id": row.generation_id},
                },
            }
        )
        if row.linked_trade_id is not None:
            trades.append(
                {"id": row.linked_trade_id, "filled_quantity": row.filled_quantity}
            )
    summary = summarize_entry_funnel(decisions, trades)
    summary["decision_count"] = decision_count
    manifest = merge_entry_funnel_manifest(
        session.input_manifest,
        trade_date=trade_date,
        summary=summary,
    )
    ledger = None
    try:
        from app.services.paper_trading_sweep import ProfitSweepService

        ledger = ProfitSweepService(db).get_ledger()
    except Exception:  # noqa: BLE001 — 无台账或精简测试表时降级为 None
        ledger = None
    risk_state = build_risk_state(
        session,
        account_snapshot=account_snapshot,
        ledger=ledger,
    )
    session.input_manifest = merge_risk_state(manifest, risk_state)
    return {"entry_funnel": summary, "risk_state": risk_state}


__all__ = [
    "FEE_STATUS_ACTUAL",
    "FEE_STATUS_CONFIRMED_ZERO",
    "FEE_STATUS_ESTIMATED",
    "FEE_STATUS_MISSING",
    "FEE_STATUS_NOT_APPLICABLE",
    "OBSERVABILITY_SCHEMA_VERSION",
    "build_risk_state",
    "merge_entry_funnel_manifest",
    "merge_risk_state",
    "refresh_session_observability",
    "summarize_entry_funnel",
]
