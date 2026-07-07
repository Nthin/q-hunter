from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import HTTPException  # type: ignore[import-not-found]


@dataclass(frozen=True)
class GmtradeBackend:
    get_gmtrade_api: Callable[..., dict[str, Any]]
    fetch_account_snapshot_with_relogin: Callable[[str, str], dict[str, Any]]
    normalized_endpoint: Callable[[], str]
    build_session_key: Callable[[str, str, str], str]
    peek_cached_session: Callable[..., dict[str, Any] | None]
    order_idempotency_key: Callable[[str, str | None], str | None]
    get_order_idempotency_inflight_lock: Callable[[str | None], Any]
    submit_order_locked: Callable[..., dict[str, Any]]
    load_order_rows: Callable[[dict[str, Any], str], list[dict[str, Any]]]
    load_execution_report_rows: Callable[[dict[str, Any], str], list[dict[str, Any]]]
    extract_provider_order_id: Callable[[dict[str, Any]], str | None]
    get_order_idempotency_record: Callable[[str | None], dict[str, Any] | None]
    find_order_idempotency_record_by_provider_order_id: Callable[[str, str | None], dict[str, Any] | None]
    build_order_query_item: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]]
    build_synthetic_order_query_item_from_record: Callable[..., dict[str, Any]]
    normalize_gm_symbol: Callable[[str], str]
    as_plain_object: Callable[[Any], dict[str, Any]]
    log_sdk_failure: Callable[..., None]
    mark_session_error: Callable[[str, str], None]
    gmtrade_call_lock: Any
    logger: Any

    def session_status(self, *, token: str, account_id: str) -> dict[str, Any]:
        endpoint = self.normalized_endpoint()
        session_key = self.build_session_key(endpoint, account_id, token)
        cached = self.peek_cached_session(session_key, time.time(), touch=True)
        if cached is None:
            raise HTTPException(
                status_code=404, detail=f"No active gmtrade session for {account_id}"
            )
        return {
            "account_id": account_id,
            "state": cached.get("state") or "unknown",
            "last_error": cached.get("last_error"),
            "last_synced_at": cached.get("last_synced_at"),
            "has_snapshot": bool(cached.get("last_snapshot")),
        }

    def get_account_snapshot(self, *, token: str, account_id: str) -> dict[str, Any]:
        snapshot = self.fetch_account_snapshot_with_relogin(token, account_id)
        return {
            **snapshot,
            "note": "来自 gmtrade HTTP bridge 账户同步。",
        }

    def place_order(
        self,
        *,
        token: str,
        payload: Any,
        config: Any,
        config_error: str | None,
        account_id: str,
        normalized_symbol: str,
    ) -> dict[str, Any]:
        session_payload = self.get_gmtrade_api(token, account_id)
        api = session_payload["api"]
        session_key = str(session_payload.get("session_key") or "")
        idempotency_key = self.order_idempotency_key(account_id, payload.client_order_id)
        idempotency_lock = self.get_order_idempotency_inflight_lock(idempotency_key)
        with idempotency_lock:
            return self.submit_order_locked(
                payload=payload,
                token=token,
                config=config,
                config_error=config_error,
                account_id=account_id,
                session_payload=session_payload,
                api=api,
                session_key=session_key,
                normalized_symbol=normalized_symbol,
                idempotency_key=idempotency_key,
            )

    def cancel_order(self, *, token: str, account_id: str, provider_order_id: str) -> dict[str, Any]:
        session_payload = self.get_gmtrade_api(token, account_id)
        api = session_payload["api"]
        session_key = str(session_payload.get("session_key") or "")
        cancel_api = api.get("order_cancel")
        if not callable(cancel_api):
            raise HTTPException(
                status_code=501, detail="gmtrade SDK missing order_cancel API"
            )

        cancel_payload = {
            "cl_ord_id": provider_order_id,
            "account_id": account_id,
        }
        with self.gmtrade_call_lock:
            start = time.monotonic()
            try:
                cancelled_orders = cancel_api(cancel_payload)
            except HTTPException:
                raise
            except Exception as exc:
                self.log_sdk_failure(
                    "order_cancel",
                    account_id,
                    exc,
                    elapsed_ms=round((time.monotonic() - start) * 1000),
                )
                if session_key:
                    self.mark_session_error(
                        session_key,
                        f"gmtrade order_cancel failed: {type(exc).__name__}: {exc}",
                    )
                raise HTTPException(
                    status_code=502,
                    detail=f"gmtrade order_cancel failed: {type(exc).__name__}: {exc}",
                ) from exc

        cancel_row = self.as_plain_object(
            cancelled_orders[0]
            if isinstance(cancelled_orders, list) and cancelled_orders
            else cancelled_orders
        )
        if not isinstance(cancel_row, dict):
            cancel_row = {}
        if not cancel_row or not (
            cancel_row.get("status") or cancel_row.get("order_status")
        ):
            for order_row in self.load_order_rows(api, account_id):
                if self.extract_provider_order_id(order_row) == provider_order_id:
                    cancel_row = order_row
                    break

        resolved_provider_order_id = (
            self.extract_provider_order_id(cancel_row) or provider_order_id
        )
        return {
            "provider_order_id": resolved_provider_order_id,
            "account_id": account_id,
            "order_status": cancel_row.get("status")
            or cancel_row.get("order_status")
            or "pending_cancel",
            "ord_rej_reason": cancel_row.get("ord_rej_reason"),
            "ord_rej_reason_detail": cancel_row.get("ord_rej_reason_detail"),
            "message": "gmtrade bridge 撤单请求已提交。",
            "raw_order": cancel_row,
        }

    def query_orders(
        self,
        *,
        token: str,
        account_id: str,
        provider_order_id: str | None,
        client_order_id: str | None,
        symbol: str | None,
    ) -> dict[str, Any]:
        session_payload = self.get_gmtrade_api(token, account_id)
        api = session_payload["api"]
        order_rows = self.load_order_rows(api, account_id)
        execution_report_rows = self.load_execution_report_rows(api, account_id)

        reports_by_order_id: dict[str, list[dict[str, Any]]] = {}
        for report in execution_report_rows:
            report_order_id = self.extract_provider_order_id(report)
            if not report_order_id:
                continue
            reports_by_order_id.setdefault(report_order_id, []).append(report)

        normalized_symbol = self.normalize_gm_symbol(symbol) if symbol else None
        resolved_provider_order_id = provider_order_id
        idempotency_record = self.get_order_idempotency_record(
            self.order_idempotency_key(account_id, client_order_id)
        )
        if idempotency_record is not None and not resolved_provider_order_id:
            resolved_provider_order_id = str(
                idempotency_record.get("provider_order_id") or ""
            ).strip()
        items = []
        for order_row in order_rows:
            current_provider_order_id = self.extract_provider_order_id(order_row)
            current_symbol = str(order_row.get("symbol") or "").strip()
            if (
                resolved_provider_order_id
                and current_provider_order_id != resolved_provider_order_id
            ):
                continue
            if normalized_symbol and current_symbol != normalized_symbol:
                continue
            item = self.build_order_query_item(
                order_row,
                reports_by_order_id.get(current_provider_order_id or "", []),
            )
            item_record = self.find_order_idempotency_record_by_provider_order_id(
                account_id, current_provider_order_id
            )
            if item_record is not None:
                item["client_order_id"] = item_record.get("client_order_id")
            items.append(item)

        if client_order_id and idempotency_record is not None and not items:
            items.append(
                self.build_synthetic_order_query_item_from_record(
                    idempotency_record,
                    client_order_id=client_order_id,
                )
            )

        if (provider_order_id or client_order_id) and not items:
            self.logger.warning(
                "gmtrade orders query not found account_id=%s provider_order_id=%s "
                "client_order_id=%s symbol=%s order_rows=%s execution_reports=%s",
                account_id,
                provider_order_id,
                client_order_id,
                symbol,
                len(order_rows),
                len(execution_report_rows),
            )
            raise HTTPException(
                status_code=404,
                detail=f"No gmtrade order found for provider_order_id={provider_order_id} client_order_id={client_order_id}",
            )

        return {
            "account_id": account_id,
            "provider_order_id": resolved_provider_order_id,
            "client_order_id": client_order_id,
            "symbol": symbol,
            "items": items,
        }
