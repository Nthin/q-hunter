"""MyQuant Status Poller — periodically syncs order status from gmtrade bridge."""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select, update

from app.db.base import SessionLocal
from app.db.models import BrokerSimulatorConfig, BrokerSimulatorOrder

logger = logging.getLogger(__name__)

_ORDER_STATUS_MAP = {
    "1": "submitted",
    "2": "partially_filled",
    "3": "filled",
    "5": "cancelled",
    "8": "rejected",
}


def _normalize_status(raw: str | int | None) -> str:
    if raw is None:
        return "unknown"
    key = str(raw).strip()
    return _ORDER_STATUS_MAP.get(key, key)


def poll_once() -> dict:
    """Sync order statuses from bridge. Returns summary of updates."""
    result = {"checked": 0, "updated": 0, "errors": []}

    with SessionLocal() as session:
        config = session.execute(
            select(BrokerSimulatorConfig).limit(1)
        ).scalar_one_or_none()

        if config is None or not config.enabled:
            result["errors"].append("simulator not configured or disabled")
            return result

        base_url = (config.base_url or "").rstrip("/")
        account_id = config.account_id or ""
        if not base_url or not account_id:
            result["errors"].append("missing base_url or account_id")
            return result

        pending_orders = (
            session.execute(
                select(BrokerSimulatorOrder).where(
                    BrokerSimulatorOrder.order_status.in_(
                        ["submitted", "partially_filled", "1", "2"]
                    )
                )
            )
            .scalars()
            .all()
        )

        if not pending_orders:
            return result

    import httpx

    for order in pending_orders:
        result["checked"] += 1
        provider_id = order.provider_order_id
        if not provider_id:
            continue
        try:
            url = f"{base_url}/orders?account_id={account_id}&order_id={provider_id}"
            resp = httpx.get(url, timeout=10)
            if resp.status_code != 200:
                result["errors"].append(f"order {provider_id}: HTTP {resp.status_code}")
                continue
            data = resp.json()
            if isinstance(data, list) and data:
                order_data = data[0]
            elif isinstance(data, dict):
                order_data = data
            else:
                continue

            new_status = _normalize_status(order_data.get("status") or order_data.get("order_status"))
            filled_qty = order_data.get("filled_quantity") or order_data.get("filled_volume") or 0
            avg_price = order_data.get("avg_fill_price") or order_data.get("price") or 0

            if new_status != order.order_status or int(filled_qty) != order.filled_quantity:
                with SessionLocal() as session:
                    session.execute(
                        update(BrokerSimulatorOrder)
                        .where(BrokerSimulatorOrder.id == order.id)
                        .values(
                            order_status=new_status,
                            filled_quantity=int(filled_qty),
                            avg_fill_price=float(avg_price) if avg_price else order.avg_fill_price,
                        )
                    )
                    session.commit()
                result["updated"] += 1
        except Exception as exc:
            result["errors"].append(f"order {provider_id}: {exc}")

    return result


async def start_polling(interval: int = 30) -> None:
    """Async loop that calls poll_once() every `interval` seconds."""
    logger.info("MyQuant status poller started (interval=%ds)", interval)
    while True:
        try:
            summary = poll_once()
            if summary["updated"] > 0:
                logger.info("MyQuant poll: updated %d orders", summary["updated"])
            if summary["errors"]:
                for err in summary["errors"][:3]:
                    logger.warning("MyQuant poll error: %s", err)
        except Exception:
            logger.exception("MyQuant poll_once failed")
        await asyncio.sleep(interval)
