"""掘金账户/持仓字段归一化。"""

from __future__ import annotations

from math import isfinite
from typing import Any


def _coerce_float(*values: Any) -> float | None:
    for value in values:
        if value is None or value == "":
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _coerce_optional_int(*values: Any) -> int | None:
    for value in values:
        if value is None or value == "":
            continue
        try:
            return int(float(value))
        except (TypeError, ValueError):
            continue
    return None


def _coerce_int(*values: Any) -> int:
    return _coerce_optional_int(*values) or 0


def _normalize_symbol(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    return text.zfill(6) if text.isdigit() else text


def normalize_bridge_position(raw_position: dict[str, Any]) -> dict[str, Any]:
    symbol = _normalize_symbol(raw_position.get("symbol"))
    has_position_balance_fields = any(
        raw_position.get(key) is not None
        for key in ("cost", "amount", "market_value", "fpnl", "unrealized_pnl")
    )
    quantity = _coerce_int(
        raw_position.get("volume"),
        raw_position.get("quantity"),
        raw_position.get("last_volume") if has_position_balance_fields else None,
    )
    volume_today = max(0, _coerce_int(raw_position.get("volume_today")))
    order_frozen = max(0, _coerce_int(raw_position.get("order_frozen")))
    # 掘金 Position.available 仅扣挂单冻结，不代表股票 T+1 可卖量；优先使用 available_now。
    available_now = _coerce_optional_int(raw_position.get("available_now"))
    explicit_sellable = _coerce_optional_int(
        raw_position.get("available_volume"),
        raw_position.get("available_quantity"),
        raw_position.get("available_qty"),
        raw_position.get("can_sell_volume"),
        raw_position.get("sellable_quantity"),
        raw_position.get("sellable_volume"),
    )
    if available_now is not None:
        sellable_quantity = max(0, min(quantity, available_now))
    elif "volume_today" in raw_position or "order_frozen" in raw_position:
        sellable_quantity = max(0, quantity - volume_today - order_frozen)
    elif explicit_sellable is not None:
        sellable_quantity = max(0, min(quantity, explicit_sellable))
    else:
        sellable_quantity = max(
            0,
            min(quantity, _coerce_int(raw_position.get("available"))),
        )
    latest_price = _coerce_float(
        raw_position.get("price"),
        raw_position.get("market_price"),
        raw_position.get("last_price"),
    )
    avg_cost = _coerce_float(raw_position.get("vwap"))
    cost_amount = _coerce_float(raw_position.get("cost"), raw_position.get("amount"))
    if avg_cost is None and quantity > 0 and cost_amount is not None:
        avg_cost = cost_amount / quantity
    if cost_amount is None and avg_cost is not None and quantity > 0:
        cost_amount = avg_cost * quantity

    market_value = _coerce_float(raw_position.get("market_value"))
    if (market_value is None or market_value <= 0) and quantity > 0 and latest_price:
        market_value = latest_price * quantity
    if market_value is None and cost_amount is not None:
        market_value = cost_amount

    unrealized_pnl = _coerce_float(
        raw_position.get("fpnl"),
        raw_position.get("unrealized_pnl"),
    )
    if unrealized_pnl is None and market_value is not None and cost_amount is not None:
        unrealized_pnl = market_value - cost_amount

    pnl_ratio = None
    if cost_amount is not None and cost_amount > 0 and unrealized_pnl is not None:
        pnl_ratio = round(unrealized_pnl / cost_amount, 6)

    return {
        "symbol": symbol,
        "quantity": quantity,
        "sellable_quantity": sellable_quantity,
        "volume_today": volume_today,
        "order_frozen": order_frozen,
        "available_now": available_now,
        "latest_price": None if latest_price is None else round(latest_price, 4),
        "avg_cost": None if avg_cost is None else round(avg_cost, 4),
        "cost_amount": None if cost_amount is None else round(cost_amount, 2),
        "market_value": None if market_value is None else round(market_value, 2),
        "unrealized_pnl": None if unrealized_pnl is None else round(unrealized_pnl, 2),
        "pnl_ratio": pnl_ratio,
        "raw": raw_position,
    }


def normalize_bridge_account_snapshot(
    snapshot: dict[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(snapshot, dict):
        return {
            "cash": 0.0,
            "available_cash": 0.0,
            "frozen_cash": 0.0,
            "total_assets": 0.0,
            "holding_market_value": 0.0,
            "floating_pnl": 0.0,
            "position_count": 0,
            "positions": [],
        }

    positions = [
        normalize_bridge_position(item)
        for item in (snapshot.get("positions") or [])
        if isinstance(item, dict)
    ]
    positions = [p for p in positions if p["symbol"] and p["quantity"] > 0]

    cash = _coerce_float(snapshot.get("cash"))
    available_cash = _coerce_float(
        snapshot.get("available_cash"), snapshot.get("available")
    )
    if available_cash is None:
        available_cash = cash or 0.0
    if cash is None:
        cash = available_cash

    holding_market_value = round(
        sum(float(item.get("market_value") or 0.0) for item in positions),
        2,
    )
    floating_pnl = round(
        sum(float(item.get("unrealized_pnl") or 0.0) for item in positions),
        2,
    )

    total_assets = _coerce_float(
        snapshot.get("total_equity"),
        snapshot.get("nav"),
        snapshot.get("total_asset"),
        snapshot.get("asset"),
    )
    if total_assets is None or total_assets <= 0:
        total_assets = (available_cash or 0.0) + holding_market_value

    if holding_market_value <= 0:
        bridge_market_value = _coerce_float(snapshot.get("market_value"))
        if bridge_market_value is not None and bridge_market_value > 0:
            holding_market_value = round(bridge_market_value, 2)
        else:
            derived_market_value = (total_assets or 0.0) - (available_cash or 0.0)
            if derived_market_value > 0:
                holding_market_value = round(derived_market_value, 2)

    frozen_cash = max((cash or 0.0) - (available_cash or 0.0), 0.0)
    return {
        "cash": cash or 0.0,
        "available_cash": available_cash or 0.0,
        "frozen_cash": frozen_cash,
        "total_assets": total_assets or 0.0,
        "holding_market_value": holding_market_value,
        "floating_pnl": floating_pnl,
        "position_count": len(positions),
        "positions": positions,
    }


# 执行费用契约：只接受 bridge/券商明确提供的字段，不从成交价或 PnL 反推费用。
FEE_STATUS_ACTUAL = "actual"
FEE_STATUS_ESTIMATED = "estimated"
FEE_STATUS_CONFIRMED_ZERO = "confirmed_zero"
FEE_STATUS_MISSING = "missing"
FEE_STATUS_NOT_APPLICABLE = "not_applicable"
_FEE_FIELDS = {
    "commission": ("commission", "commission_fee"),
    "stamp_duty": ("stamp_duty", "stamp_duty_fee"),
    "transfer_fee": ("transfer_fee", "transfer_fee_amount"),
    "other_fee": ("other_fee", "other_fee_amount"),
    # 掘金 Order.filled_commission 的官方语义是“已成手续费”，即该委托
    # 已成交部分的累计总手续费；不是仅佣金分项。必须优先落 total_fee，
    # 避免被 execution_reports[].commission=0 误判为零费用。
    "total_fee": (
        "total_fee",
        "total_fees",
        "filled_commission",
        "transaction_fee",
    ),
}


def _first_fee_value(
    containers: list[dict[str, Any]], names: tuple[str, ...]
) -> float | None:
    for container in containers:
        for name in names:
            if name not in container:
                continue
            value = _coerce_float(container.get(name))
            if value is not None and isfinite(value):
                return value
    return None


def normalize_execution_fees(
    payload: Any,
    *,
    filled_quantity: int | float | None = None,
    source: str = "bridge",
) -> dict[str, Any]:
    """归一化券商费用；缺字段时明确返回 missing，而不是假定费用为 0。"""
    if filled_quantity is not None and _coerce_int(filled_quantity) <= 0:
        return {
            "schema_version": 1,
            "status": FEE_STATUS_NOT_APPLICABLE,
            "source": source,
            "commission": None,
            "stamp_duty": None,
            "transfer_fee": None,
            "other_fee": None,
            "total_fee": None,
        }

    raw = payload if isinstance(payload, dict) else {}
    containers: list[dict[str, Any]] = []
    for key in ("execution_fees", "fee_breakdown", "fees"):
        value = raw.get(key)
        if isinstance(value, dict):
            containers.append(value)
    containers.append(raw)
    raw_order = raw.get("raw_order")
    if isinstance(raw_order, dict):
        containers.append(raw_order)
    # 掘金 execution_reports[].commission 实测恒为 0，而订单
    # raw_order.filled_commission 与终端手续费一致；成交回报不作为费用来源。

    values = {
        field: _first_fee_value(containers, names)
        for field, names in _FEE_FIELDS.items()
    }
    nested_status = None
    for container in containers:
        candidate = container.get("status") or container.get("fee_status")
        if candidate in {
            FEE_STATUS_ACTUAL,
            FEE_STATUS_ESTIMATED,
            FEE_STATUS_CONFIRMED_ZERO,
            FEE_STATUS_MISSING,
        }:
            nested_status = candidate
            break

    has_explicit_value = any(value is not None for value in values.values())
    if values["total_fee"] is None:
        components = [
            values[field]
            for field in ("commission", "stamp_duty", "transfer_fee", "other_fee")
        ]
        if has_explicit_value and all(value is not None for value in components):
            values["total_fee"] = sum(components)

    if nested_status == FEE_STATUS_CONFIRMED_ZERO:
        status = FEE_STATUS_CONFIRMED_ZERO
    elif values["total_fee"] is None:
        # 单个 commission（尤其 execution report 的 0）不能证明订单总费用；
        # 必须有累计总额或完整分项，否则保持 missing，禁止静默按零。
        status = FEE_STATUS_MISSING
    elif nested_status is not None:
        status = nested_status
    elif has_explicit_value:
        status = FEE_STATUS_ACTUAL
    else:
        status = FEE_STATUS_MISSING
    return {
        "schema_version": 1,
        "status": status,
        "source": source,
        **values,
    }


def merge_execution_fees(
    existing: Any,
    incoming: dict[str, Any],
) -> dict[str, Any]:
    """查询暂时缺费用时保留此前已确认的实际费用。"""
    old = existing if isinstance(existing, dict) else {}
    if incoming.get("status") in {FEE_STATUS_MISSING, FEE_STATUS_NOT_APPLICABLE}:
        if old.get("status") in {
            FEE_STATUS_ACTUAL,
            FEE_STATUS_ESTIMATED,
            FEE_STATUS_CONFIRMED_ZERO,
        }:
            return dict(old)
    return {**old, **incoming}


def get_trade_execution_fees(trade: Any) -> dict[str, Any]:
    extra = getattr(trade, "extra", None)
    if not isinstance(extra, dict):
        return normalize_execution_fees(
            {}, filled_quantity=1, source="missing_trade_extra"
        )
    return normalize_execution_fees(
        extra.get("execution_fees"),
        filled_quantity=getattr(trade, "filled_quantity", None),
        source="paper_trade.extra",
    )


def actual_execution_fee_total(fees: Any) -> float | None:
    """返回单笔委托已确认的累计总手续费；估算或缺失费用不采信。"""
    raw = fees if isinstance(fees, dict) else {}
    status = str(raw.get("status") or "").strip().lower()
    if status == FEE_STATUS_CONFIRMED_ZERO:
        return 0.0
    if status != FEE_STATUS_ACTUAL:
        return None
    value = _coerce_float(raw.get("total_fee"))
    return value if value is not None and isfinite(value) and value >= 0 else None


def actual_realized_pnl_fee_total(trade: Any) -> float | None:
    """返回能覆盖开仓和本次平仓的实际总费用。

    单个 sell 回报里的佣金只覆盖平仓腿，不能据此把 gross PnL 伪装成 net PnL。
    只有 bridge/券商明确标记全生命周期费用覆盖时才允许计算净收益。
    """
    extra = getattr(trade, "extra", None)
    if not isinstance(extra, dict):
        return None
    coverage = str(extra.get("realized_fee_coverage") or "").strip().lower()
    if coverage != "full_lifecycle":
        return None
    value = _coerce_float(extra.get("realized_pnl_fee_total"))
    return value if value is not None and isfinite(value) and value >= 0 else None
