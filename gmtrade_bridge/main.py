from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Header
from pydantic import BaseModel

app = FastAPI(title="gmtrade HTTP bridge", version="0.1.0")


class OrderRequest(BaseModel):
    client_order_id: str | None = None
    event_id: int | None = None
    account_id: str | None = None
    symbol: str = ""
    order_side: str = "BUY"
    order_type: str = "LIMIT"
    requested_quantity: int = 0
    limit_price: float | None = None
    policy_hint: str | None = None
    operation_profile: str | None = None
    strategy_template: str | None = None
    strategy_action: str | None = None
    planned_holding_minutes: int | None = None


def _import_gmtrade():
    """Try multiple import paths for gmtrade SDK compatibility."""
    from importlib import import_module
    for module_path in ("gm.api", "gmtrade.api", "gmtrade"):
        try:
            return import_module(module_path)
        except ImportError:
            continue
    raise ImportError("No gmtrade/gm module found")


def _get_gmtrade_api(token: str, account_id: str) -> dict[str, Any]:
    """Return a dict of gmtrade API functions, mimicking GmTradeSimulatorAdapter._login."""
    try:
        gm_api = _import_gmtrade()
    except ImportError as exc:
        raise HTTPException(
            status_code=500,
            detail="gmtrade SDK not installed in bridge environment",
        ) from exc

    endpoint = os.getenv("GMTRADE_ENDPOINT", "api.myquant.cn:9000")
    # Normalize endpoint: strip http(s):// prefix to match GmTradeSimulatorAdapter behavior
    if endpoint.startswith("http://"):
        endpoint = endpoint[len("http://"):]
    elif endpoint.startswith("https://"):
        endpoint = endpoint[len("https://"):]

    try:
        gm_api.set_token(token)
    except Exception as exc:
        raise HTTPException(
            status_code=401,
            detail=f"gmtrade set_token failed: {exc}",
        ) from exc

    try:
        gm_api.set_endpoint(endpoint)
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"gmtrade set_endpoint failed: {exc}",
        ) from exc

    try:
        account = gm_api.account(account_id=account_id, account_alias="")
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"gmtrade account lookup failed for {account_id}: {exc}",
        ) from exc

    try:
        gm_api.login(account)
    except Exception as exc:
        raise HTTPException(
            status_code=401,
            detail=f"gmtrade login failed for {account_id}: {exc}",
        ) from exc

    return {
        "get_cash": gm_api.get_cash,
        "get_position": gm_api.get_position,
        "order_volume": gm_api.order_volume,
        "OrderSide_Buy": gm_api.OrderSide_Buy,
        "OrderSide_Sell": gm_api.OrderSide_Sell,
        "OrderType_Limit": gm_api.OrderType_Limit,
        "OrderType_Market": gm_api.OrderType_Market,
        "PositionEffect_Open": gm_api.PositionEffect_Open,
        "PositionEffect_Close": gm_api.PositionEffect_Close,
    }


def _as_plain_object(value: Any) -> dict:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if hasattr(value, "__dict__"):
        return {
            key: val
            for key, val in vars(value).items()
            if not key.startswith("_") and not callable(val)
        }
    return {}


def _coerce_float(value: Any, fallback: float | None = 0.0) -> float:
    candidate = value if value is not None else fallback
    if candidate is None:
        return 0.0
    return float(candidate)


def _normalize_gm_symbol(value: str) -> str:
    if value.endswith(".SH"):
        return f"SHSE.{value[:-3]}"
    if value.endswith(".SZ"):
        return f"SZSE.{value[:-3]}"
    return value


def _extract_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(status_code=401, detail="Invalid Authorization header format")
    return parts[1]


def _fetch_account_snapshot(api: dict[str, Any], account_id: str) -> dict[str, Any]:
    try:
        cash = _as_plain_object(api["get_cash"](account_id=account_id))
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"gmtrade get_cash failed for {account_id}: {exc}",
        ) from exc
    try:
        positions = [
            _as_plain_object(item)
            for item in (api["get_position"](account_id=account_id) or [])
        ]
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"gmtrade get_position failed for {account_id}: {exc}",
        ) from exc

    market_value = _coerce_float(
        cash.get("market_value"),
        cash.get("sec_value", 0.0),
    )
    total_equity = _coerce_float(
        cash.get("nav"),
        cash.get("total_asset", cash.get("asset", cash.get("cash", 0.0))),
    )
    available_cash = _coerce_float(
        cash.get("available"),
        cash.get("available_cash", cash.get("cash", 0.0)),
    )
    account_cash = _coerce_float(cash.get("cash"), available_cash)
    return {
        "account_id": account_id,
        "cash": account_cash,
        "available_cash": available_cash,
        "market_value": market_value,
        "total_equity": total_equity,
        "position_count": len(positions),
        "positions": positions,
    }


@app.get("/health")
def health():
    try:
        _import_gmtrade()
    except ImportError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"gmtrade SDK unavailable: {exc}",
        ) from exc
    return {
        "status": "ok",
        "provider": "gmtrade_bridge",
        "message": "gmtrade HTTP bridge ready",
    }


@app.get("/account")
def account(
    account_id: str = Query(..., min_length=1),
    authorization: str | None = Header(None),
):
    token = _extract_token(authorization)
    api = _get_gmtrade_api(token, account_id)
    snapshot = _fetch_account_snapshot(api, account_id)
    return {
        **snapshot,
        "note": "来自 gmtrade HTTP bridge 账户同步。",
    }


@app.post("/orders")
def submit_order(
    payload: OrderRequest,
    authorization: str | None = Header(None),
):
    token = _extract_token(authorization)
    if payload.requested_quantity <= 0:
        raise HTTPException(status_code=400, detail="requested_quantity 必须大于 0")
    if not payload.symbol:
        raise HTTPException(status_code=400, detail="symbol 不能为空")
    account_id = (payload.account_id or "").strip()
    if not account_id:
        raise HTTPException(status_code=400, detail="account_id 不能为空")

    api = _get_gmtrade_api(token, account_id)
    try:
        orders = api["order_volume"](
            symbol=_normalize_gm_symbol(payload.symbol),
            volume=payload.requested_quantity,
            side=api["OrderSide_Buy"] if payload.order_side.upper() == "BUY" else api["OrderSide_Sell"],
            order_type=api["OrderType_Limit"] if payload.order_type.upper() == "LIMIT" else api["OrderType_Market"],
            position_effect=api["PositionEffect_Open"] if payload.order_side.upper() == "BUY" else api["PositionEffect_Close"],
            price=float(payload.limit_price or 0),
            account=account_id,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"gmtrade order_volume failed: {exc}",
        ) from exc
    order = _as_plain_object(orders[0] if isinstance(orders, list) and orders else orders)

    snapshot = _fetch_account_snapshot(api, account_id)

    provider_order_id = (
        order.get("cl_ord_id") or order.get("order_id") or order.get("ord_no")
    )
    if not provider_order_id and payload.client_order_id:
        provider_order_id = payload.client_order_id
    if not provider_order_id:
        provider_order_id = f"bridge-{payload.event_id or 0}-{int(datetime.now(timezone.utc).timestamp())}"

    return {
        "provider_order_id": provider_order_id,
        "order_side": payload.order_side,
        "order_type": payload.order_type,
        "requested_quantity": order.get("volume") or payload.requested_quantity,
        "limit_price": order.get("price") or payload.limit_price,
        "order_status": order.get("status") or order.get("order_status") or "submitted",
        "filled_quantity": order.get("filled_volume") or order.get("filled_quantity") or 0,
        "avg_fill_price": order.get("filled_vwap") or order.get("avg_fill_price"),
        "message": "gmtrade bridge 委托已受理。",
        "account": {
            **snapshot,
            "note": "gmtrade bridge 已返回下单后账户快照。",
        },
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=44000)
