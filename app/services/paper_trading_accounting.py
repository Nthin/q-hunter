"""掘金账户/持仓字段归一化。"""

from __future__ import annotations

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
