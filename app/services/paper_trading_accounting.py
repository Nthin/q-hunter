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


def _extract_strict_float_field(
    mapping: dict[str, Any],
    keys: tuple[str, ...],
) -> tuple[str, str | None, float | None]:
    """严格提取非负有限浮点字段，区分 missing / invalid / ok（允许显式 0.0）。"""
    for key in keys:
        if key not in mapping:
            continue
        raw = mapping.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, bool):
            return "invalid", key, None
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return "invalid", key, None
        if not isfinite(val) or val < 0:
            return "invalid", key, None
        return "ok", key, val
    return "missing", None, None


def _extract_strict_int_field(
    mapping: dict[str, Any],
    keys: tuple[str, ...],
) -> tuple[str, str | None, int | None]:
    """严格提取非负整数计数字段，区分 missing / invalid / ok（允许显式 0）。"""
    for key in keys:
        if key not in mapping:
            continue
        raw = mapping.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, bool):
            return "invalid", key, None
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return "invalid", key, None
        if not isfinite(val) or val < 0 or val != int(val):
            return "invalid", key, None
        return "ok", key, int(val)
    return "missing", None, None


def validate_bridge_positions_snapshot(
    snapshot: dict[str, Any] | None,
) -> dict[str, Any]:
    """严格校验 broker 账户快照中的持仓明细。

    严禁把缺失 / None / 非列表 / 缺数量字段 / 与 position_count 或 market_value
    矛盾的 positions 当作空仓 [] 而清零本地已有持仓。
    真实空仓（positions=[] 且 position_count=0/缺省、market_value=0/缺省）合法通过。
    """
    if not isinstance(snapshot, dict):
        return {
            "ok": False,
            "reason": "broker_account_snapshot_unavailable",
            "detail": "broker 未返回账户快照",
        }
    if "positions" not in snapshot or not isinstance(snapshot.get("positions"), list):
        return {
            "ok": False,
            "reason": "broker_positions_missing",
            "detail": (
                "broker 账户快照缺少有效 positions 列表（禁止当空仓清零旧持仓，"
                f"raw_type={type(snapshot.get('positions')).__name__}）"
            ),
        }

    raw_positions = snapshot["positions"]
    normalized_positions: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_positions):
        if not isinstance(item, dict):
            return {
                "ok": False,
                "reason": "broker_position_item_invalid",
                "detail": f"broker positions[{idx}] 不是对象，禁止按空仓忽略",
            }
        symbol = _normalize_symbol(item.get("symbol"))
        if not symbol:
            return {
                "ok": False,
                "reason": "broker_position_item_invalid",
                "detail": f"broker positions[{idx}] 缺少有效 symbol，禁止按空仓忽略",
            }
        has_balance_fields = any(
            item.get(key) is not None
            for key in ("cost", "amount", "market_value", "fpnl", "unrealized_pnl")
        )
        qty_keys: tuple[str, ...] = (
            ("volume", "quantity", "last_volume")
            if has_balance_fields
            else ("volume", "quantity")
        )
        qty_status, qty_key, _ = _extract_strict_int_field(item, qty_keys)
        if qty_status == "invalid":
            return {
                "ok": False,
                "reason": "broker_position_quantity_invalid",
                "detail": (
                    f"broker 持仓 {symbol} 字段 {qty_key}={item.get(qty_key)!r} 非法，"
                    "禁止按零丢弃"
                ),
            }
        if qty_status == "missing":
            return {
                "ok": False,
                "reason": "broker_position_quantity_missing",
                "detail": f"broker 持仓 {symbol} 缺少 volume/quantity 数量字段，禁止当空仓丢弃",
            }
        normalized_positions.append(normalize_bridge_position(item))

    active_positions = [
        p for p in normalized_positions if p["symbol"] and int(p.get("quantity") or 0) > 0
    ]

    cnt_status, _, declared_count = _extract_strict_int_field(
        snapshot, ("position_count",)
    )
    if cnt_status == "invalid":
        return {
            "ok": False,
            "reason": "broker_position_count_invalid",
            "detail": f"broker position_count 非法（raw={snapshot.get('position_count')!r}）",
        }
    if cnt_status == "ok" and declared_count is not None:
        if declared_count != len(raw_positions) and declared_count != len(
            active_positions
        ):
            return {
                "ok": False,
                "reason": "broker_position_count_mismatch",
                "detail": (
                    f"broker position_count={declared_count} 与 positions 数量不一致"
                    f"（raw={len(raw_positions)}, active={len(active_positions)}），禁止清零旧持仓"
                ),
            }

    mv_status, mv_key, declared_mv = _extract_strict_float_field(
        snapshot, ("market_value", "holding_market_value")
    )
    if mv_status == "invalid":
        return {
            "ok": False,
            "reason": "broker_market_value_invalid",
            "detail": f"broker {mv_key} 非法（raw={snapshot.get(mv_key)!r}）",
        }
    if (
        mv_status == "ok"
        and declared_mv is not None
        and declared_mv > 0.01
        and len(active_positions) == 0
    ):
        return {
            "ok": False,
            "reason": "broker_positions_market_value_mismatch",
            "detail": (
                f"broker 快照 active_positions 为空但 {mv_key}={declared_mv} > 0，"
                "禁止按空仓清零旧持仓"
            ),
        }

    return {
        "ok": True,
        "reason": None,
        "detail": None,
        "positions": active_positions,
        "raw_position_count": len(raw_positions),
        "position_count": len(active_positions),
    }


def extract_trusted_account_capital(
    snapshot: dict[str, Any] | None,
    *,
    require_positions: bool = True,
) -> dict[str, Any]:
    """严格提取可信经纪商账户资金与持仓快照。

    强制不变量：
    1. 区分「查询失败/字段缺失/非法值」（ok=False，必须 fail-closed）与
       「明确返回 0」（ok=True，合法零现金/零权益/真实空仓）。
    2. 可用现金只接受显式 ``available_cash`` / ``available``，或同时提供可信
       ``cash`` 总额与显式冻结金额（``frozen_cash`` / ``order_frozen`` / ``frozen``）
       且 ``cash >= frozen`` 时验证得到的净额；严禁把孤立 ``cash`` 总额当作可用现金，
       也不假定未知冻结金额为 0。
    3. ``require_positions=True`` 时同步严格校验 ``positions`` 列表与
       ``position_count`` / ``market_value`` 一致性，严禁缺明细被当空仓清零旧持仓。
    """
    if not isinstance(snapshot, dict):
        return {
            "ok": False,
            "reason": "broker_account_snapshot_unavailable",
            "detail": "broker 未返回账户快照",
        }

    positions: list[dict[str, Any]] = []
    if require_positions:
        pos_check = validate_bridge_positions_snapshot(snapshot)
        if not pos_check.get("ok"):
            return pos_check
        positions = list(pos_check.get("positions") or [])
    elif isinstance(snapshot.get("positions"), list):
        pos_check = validate_bridge_positions_snapshot(snapshot)
        if not pos_check.get("ok"):
            return pos_check
        positions = list(pos_check.get("positions") or [])

    eq_status, eq_key, raw_total_equity = _extract_strict_float_field(
        snapshot,
        ("total_equity", "total_assets", "nav", "total_asset", "asset"),
    )
    if eq_status == "invalid":
        return {
            "ok": False,
            "reason": "broker_total_equity_invalid",
            "detail": f"broker 账户快照总权益字段 {eq_key}={snapshot.get(eq_key)!r} 非法",
        }
    if eq_status == "missing" or raw_total_equity is None:
        return {
            "ok": False,
            "reason": "broker_total_equity_missing",
            "detail": "broker 账户快照缺少有效总权益 total_equity/total_assets，禁止回退旧资金或按零放行",
        }

    avail_status, avail_key, explicit_available = _extract_strict_float_field(
        snapshot, ("available_cash", "available")
    )
    if avail_status == "invalid":
        return {
            "ok": False,
            "reason": "broker_available_cash_invalid",
            "detail": (
                f"broker 账户快照 {avail_key}={snapshot.get(avail_key)!r} 非法"
            ),
        }

    cash_status, cash_key, raw_cash = _extract_strict_float_field(snapshot, ("cash",))
    if cash_status == "invalid":
        return {
            "ok": False,
            "reason": "broker_cash_invalid",
            "detail": f"broker 账户快照 cash={snapshot.get('cash')!r} 非法",
        }

    frozen_status, frozen_key, explicit_frozen = _extract_strict_float_field(
        snapshot, ("frozen_cash", "order_frozen", "frozen")
    )
    if frozen_status == "invalid":
        return {
            "ok": False,
            "reason": "broker_frozen_cash_invalid",
            "detail": (
                f"broker 账户快照 {frozen_key}={snapshot.get(frozen_key)!r} 非法"
            ),
        }

    frozen_cash: float | None = None
    if avail_status == "ok" and explicit_available is not None:
        resolved_available = float(explicit_available)
        available_cash_source = str(avail_key)
        if cash_status == "ok" and raw_cash is not None:
            if raw_cash + 0.01 < resolved_available:
                return {
                    "ok": False,
                    "reason": "broker_cash_available_inconsistent",
                    "detail": (
                        f"broker 现金总额 cash={raw_cash} 小于可用现金 "
                        f"{avail_key}={resolved_available}"
                    ),
                }
        if frozen_status == "ok" and explicit_frozen is not None:
            frozen_cash = float(explicit_frozen)
        elif cash_status == "ok" and raw_cash is not None:
            frozen_cash = max(0.0, float(raw_cash) - resolved_available)
        else:
            # 既未提供显式冻结字段也未提供现金总额：冻结金额明确保持未知（None），不假定为 0
            frozen_cash = None
    else:
        # 无显式 available_cash/available：只有同时具备可信 cash 总额与显式冻结金额
        # 且 frozen <= cash 时才允许推导净可用现金；绝不把孤立 cash 总额当可用或假定冻结为 0。
        if (
            cash_status != "ok"
            or raw_cash is None
            or frozen_status != "ok"
            or explicit_frozen is None
        ):
            return {
                "ok": False,
                "reason": "broker_available_cash_missing",
                "detail": (
                    "broker 账户快照缺少显式 available_cash/available，"
                    "且未同时提供可验证的 cash 总额与显式 frozen_cash，"
                    "禁止把 cash 总额当作可用现金或假定冻结为 0"
                ),
            }
        if explicit_frozen > raw_cash + 1e-6:
            return {
                "ok": False,
                "reason": "broker_cash_frozen_inconsistent",
                "detail": (
                    f"broker 冻结资金 {frozen_key}={explicit_frozen} 大于现金总额 "
                    f"cash={raw_cash}，无法验证净可用现金"
                ),
            }
        resolved_available = max(0.0, float(raw_cash) - float(explicit_frozen))
        frozen_cash = float(explicit_frozen)
        available_cash_source = f"derived:{cash_key}-{frozen_key}"

    holding_market_value = round(
        sum(float(item.get("market_value") or 0.0) for item in positions),
        2,
    )
    floating_pnl = round(
        sum(float(item.get("unrealized_pnl") or 0.0) for item in positions),
        2,
    )
    if holding_market_value <= 0 and len(positions) > 0:
        mv_status, _, bridge_mv = _extract_strict_float_field(
            snapshot, ("market_value", "holding_market_value")
        )
        if mv_status == "ok" and bridge_mv is not None and bridge_mv > 0:
            holding_market_value = round(float(bridge_mv), 2)

    return {
        "ok": True,
        "reason": None,
        "detail": None,
        "total_equity": float(raw_total_equity),
        "total_assets": float(raw_total_equity),
        "available_cash": float(resolved_available),
        "available_cash_source": available_cash_source,
        "frozen_cash": frozen_cash,
        "frozen_cash_known": frozen_cash is not None,
        "cash": float(raw_cash) if cash_status == "ok" and raw_cash is not None else None,
        "holding_market_value": float(holding_market_value),
        "floating_pnl": float(floating_pnl),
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
