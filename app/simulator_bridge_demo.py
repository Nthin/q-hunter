from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

router = APIRouter(prefix="/bridge-demo", tags=["simulator-bridge-demo"])


class BridgeDemoOrderRequest(BaseModel):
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


@router.get("/health")
def bridge_health() -> dict:
    return {
        "status": "ok",
        "provider": "bridge_demo",
        "message": "local bridge demo ready",
    }


@router.get("/account")
def bridge_account(account_id: str = Query(..., min_length=1)) -> dict:
    positions = [
        {
            "symbol": "600000.SH",
            "quantity": 200,
            "available_quantity": 200,
            "avg_cost": 9.82,
            "market_price": 10.05,
            "market_value": 2010.0,
        }
    ]
    return {
        "account_id": account_id,
        "cash": 100000.0,
        "available_cash": 98000.0,
        "market_value": 2010.0,
        "total_equity": 100010.0,
        "position_count": len(positions),
        "positions": positions,
        "note": "来自仓库内置本地 bridge demo。",
    }


@router.post("/orders")
def bridge_submit_order(payload: BridgeDemoOrderRequest) -> dict:
    if payload.requested_quantity <= 0:
        raise HTTPException(status_code=400, detail="requested_quantity 必须大于 0")
    if not payload.symbol:
        raise HTTPException(status_code=400, detail="symbol 不能为空")
    account_id = (payload.account_id or "paper-demo").strip() or "paper-demo"
    provider_order_id = (
        payload.client_order_id
        or f"bridge-{payload.event_id or 0}-{int(datetime.now(timezone.utc).timestamp())}"
    )
    account = bridge_account(account_id=account_id)
    return {
        "provider_order_id": provider_order_id,
        "order_side": payload.order_side,
        "order_type": payload.order_type,
        "requested_quantity": payload.requested_quantity,
        "limit_price": payload.limit_price,
        "order_status": "submitted",
        "filled_quantity": 0,
        "avg_fill_price": None,
        "message": "bridge demo 委托已受理。",
        "account": {
            **account,
            "account_id": account_id,
            "note": "bridge demo 已返回下单后账户快照。",
        },
    }
