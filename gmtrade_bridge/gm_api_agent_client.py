from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException  # type: ignore[import-not-found]

from .gm_api_agent_store import AgentCommand, AgentStore, utcnow_iso

logger = logging.getLogger("gmtrade_bridge.agent_client")


class GmApiAgentClient:
    def __init__(
        self,
        *,
        db_path: str,
        command_timeout_seconds: float = 8.0,
        command_poll_interval_ms: int = 50,
        snapshot_ttl_seconds: float = 3.0,
        heartbeat_stale_seconds: float = 20.0,
        max_command_age_seconds: float = 120.0,
        max_running_seconds: float = 20.0,
        max_attempts: int = 3,
    ) -> None:
        self.store = AgentStore(db_path)
        self.command_timeout_seconds = float(command_timeout_seconds)
        self.command_poll_interval_seconds = max(float(command_poll_interval_ms) / 1000.0, 0.01)
        self.snapshot_ttl_seconds = float(snapshot_ttl_seconds)
        self.heartbeat_stale_seconds = float(heartbeat_stale_seconds)
        self.max_command_age_seconds = float(max_command_age_seconds)
        self.max_running_seconds = float(max_running_seconds)
        self.max_attempts = int(max_attempts)

    def is_healthy(self) -> bool:
        return not self.store.is_heartbeat_stale(self.heartbeat_stale_seconds)

    def health(self) -> dict[str, Any]:
        state = self.store.get_state()
        return {
            "backend": "gm_api_agent",
            "healthy": self.is_healthy(),
            "heartbeat_stale_seconds": self.heartbeat_stale_seconds,
            "state": state,
        }

    def account_snapshot(self, *, account_id: str) -> dict[str, Any]:
        self._require_agent_health(action="account_snapshot")
        command = self._enqueue_bucketed_command(
            action="account_snapshot",
            account_id=account_id,
            payload={"account_id": account_id},
            bucket_seconds=max(self.snapshot_ttl_seconds, 1.0),
        )
        completed = self._wait_or_502(command, action="account_snapshot")
        result = completed.result or {}
        if not isinstance(result, dict):
            raise HTTPException(status_code=502, detail="gm.api agent account_snapshot returned invalid result")
        result.setdefault("account_id", account_id)
        return result

    def place_order(
        self,
        *,
        payload: Any,
        account_id: str,
        normalized_symbol: str,
        price_context: dict[str, Any],
        config_error: str | None = None,
    ) -> dict[str, Any]:
        client_order_id = str(getattr(payload, "client_order_id", None) or "").strip()
        if not client_order_id:
            raise HTTPException(
                status_code=400,
                detail="gm_api_agent 后端要求 client_order_id 非空以保证下单幂等",
            )
        if not self.is_healthy():
            return self._build_submit_response(
                payload=payload,
                provider_order_id=None,
                order={"order_status": "submission_unknown"},
                price_context=price_context,
                config_error=config_error,
                message="gm.api agent 心跳不可用，未提交新下单命令。",
                command_id=None,
            )

        command_key = f"place_order:{account_id}:{client_order_id}"
        existing_map = self.store.find_order_map(
            account_id=account_id, client_order_id=client_order_id
        )
        if existing_map and existing_map.get("provider_order_id"):
            return self._build_submit_response(
                payload=payload,
                provider_order_id=str(existing_map.get("provider_order_id") or ""),
                order=existing_map.get("raw_order") or existing_map.get("last_result") or {},
                price_context=price_context,
                config_error=config_error,
                idempotent_replay=True,
                message="gm.api agent 返回已存在的幂等委托。",
                command_id=existing_map.get("command_id"),
            )

        command = self.store.enqueue_command(
            command_key=command_key,
            action="place_order",
            account_id=account_id,
            payload={
                "account_id": account_id,
                "client_order_id": client_order_id,
                "symbol": normalized_symbol,
                "order_side": getattr(payload, "order_side"),
                "order_type": getattr(payload, "order_type"),
                "requested_quantity": int(getattr(payload, "requested_quantity")),
                "limit_price": price_context.get("limit_price"),
            },
            priority=10,
            max_attempts=self.max_attempts,
            hard_timeout_seconds=self.max_running_seconds,
            expires_at=self._expires_at(),
        )
        self.store.insert_order_map_if_absent(
            account_id=account_id,
            client_order_id=client_order_id,
            command_id=command.id,
            symbol=normalized_symbol,
            order_side=str(getattr(payload, "order_side")),
            requested_quantity=int(getattr(payload, "requested_quantity")),
            limit_price=price_context.get("limit_price"),
            status="pending",
        )
        completed = self.store.wait_for_command(
            command.id,
            timeout_seconds=self.command_timeout_seconds,
            poll_interval_seconds=self.command_poll_interval_seconds,
        )
        if completed is None or completed.status not in {"succeeded", "failed", "expired"}:
            logger.warning(
                "gm.api agent place_order wait timeout account_id=%s command_id=%s client_order_id=%s",
                account_id,
                command.id,
                client_order_id,
            )
            return self._build_submit_response(
                payload=payload,
                provider_order_id=None,
                order={"order_status": "submission_unknown"},
                price_context=price_context,
                config_error=config_error,
                message="gm.api agent 下单命令仍在处理中，返回 submission_unknown 供后续按 client_order_id 找回。",
                command_id=command.id,
            )
        result = completed.result or {}
        if completed.status != "succeeded":
            return self._build_submit_response(
                payload=payload,
                provider_order_id=None,
                order={
                    "order_status": "submission_unknown",
                    "ord_rej_reason_detail": completed.error_message,
                },
                price_context=price_context,
                config_error=config_error,
                message="gm.api agent 下单命令执行异常，返回 submission_unknown 供后续对账。",
                command_id=completed.id,
            )
        raw_order = result.get("raw_order")
        order = raw_order if isinstance(raw_order, dict) else result
        provider_order_id = result.get("provider_order_id") or order.get("provider_order_id")
        return self._build_submit_response(
            payload=payload,
            provider_order_id=provider_order_id,
            order=order,
            price_context=price_context,
            config_error=config_error,
            message=result.get("message"),
            command_id=completed.id,
        )

    def cancel_order(self, *, account_id: str, provider_order_id: str) -> dict[str, Any]:
        self._require_agent_health(action="cancel_order")
        command = self.store.enqueue_command(
            command_key=f"cancel_order:{account_id}:{provider_order_id}",
            action="cancel_order",
            account_id=account_id,
            payload={"account_id": account_id, "provider_order_id": provider_order_id},
            priority=20,
            max_attempts=self.max_attempts,
            hard_timeout_seconds=self.max_running_seconds,
            expires_at=self._expires_at(),
        )
        completed = self.store.wait_for_command(
            command.id,
            timeout_seconds=self.command_timeout_seconds,
            poll_interval_seconds=self.command_poll_interval_seconds,
        )
        if completed is None or completed.status not in {"succeeded", "failed", "expired"}:
            return self._cancel_fallback(account_id, provider_order_id, command.id, "gm.api agent 撤单命令仍在处理中。")
        if completed.status != "succeeded":
            return self._cancel_fallback(account_id, provider_order_id, completed.id, completed.error_message or "gm.api agent 撤单失败。")
        result = completed.result or {}
        result.setdefault("provider_order_id", provider_order_id)
        result.setdefault("account_id", account_id)
        result.setdefault("order_status", "pending_cancel")
        result.setdefault("message", "gm.api agent 撤单请求已提交。")
        result.setdefault("raw_order", {})
        result["command_id"] = completed.id
        return result

    def query_orders(
        self,
        *,
        account_id: str,
        provider_order_id: str | None = None,
        client_order_id: str | None = None,
        symbol: str | None = None,
    ) -> dict[str, Any]:
        self._require_agent_health(action="query_orders")
        command_key_filter = provider_order_id or client_order_id or symbol or "all"
        command = self._enqueue_bucketed_command(
            action="query_orders",
            account_id=account_id,
            payload={
                "account_id": account_id,
                "provider_order_id": provider_order_id,
                "client_order_id": client_order_id,
                "symbol": symbol,
            },
            bucket_seconds=max(self.snapshot_ttl_seconds, 1.0),
            key_suffix=str(command_key_filter),
        )
        completed = self._wait_or_502(command, action="query_orders")
        result = completed.result or {}
        items = result.get("items") if isinstance(result, dict) else None
        if not isinstance(items, list):
            raise HTTPException(status_code=502, detail="gm.api agent query_orders returned invalid result")
        if (provider_order_id or client_order_id) and not items:
            synthetic = self._synthetic_item_from_order_map(
                account_id=account_id,
                provider_order_id=provider_order_id,
                client_order_id=client_order_id,
            )
            if synthetic is not None:
                items = [synthetic]
        if (provider_order_id or client_order_id) and not items:
            raise HTTPException(
                status_code=404,
                detail=f"No gm.api agent order found for provider_order_id={provider_order_id} client_order_id={client_order_id}",
            )
        return {
            "account_id": account_id,
            "provider_order_id": provider_order_id,
            "client_order_id": client_order_id,
            "symbol": symbol,
            "items": items,
            "command_id": completed.id,
        }

    def list_commands(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self.store.list_commands(status=status, limit=limit)

    def list_orders(
        self,
        *,
        account_id: str | None = None,
        client_order_id: str | None = None,
        provider_order_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self.store.list_order_maps(
            account_id=account_id,
            client_order_id=client_order_id,
            provider_order_id=provider_order_id,
            limit=limit,
        )

    def _enqueue_bucketed_command(
        self,
        *,
        action: str,
        account_id: str,
        payload: dict[str, Any],
        bucket_seconds: float,
        key_suffix: str | None = None,
    ) -> AgentCommand:
        bucket = int(datetime.now(timezone.utc).timestamp() // max(bucket_seconds, 1.0))
        if key_suffix is None:
            command_key = f"{action}:{account_id}:{bucket}"
        else:
            command_key = f"{action}:{account_id}:{key_suffix}:{bucket}"
        return self.store.enqueue_command(
            command_key=command_key,
            action=action,
            account_id=account_id,
            payload=payload,
            max_attempts=self.max_attempts,
            hard_timeout_seconds=self.max_running_seconds,
            expires_at=self._expires_at(),
        )

    def _wait_or_502(self, command: AgentCommand, *, action: str) -> AgentCommand:
        completed = self.store.wait_for_command(
            command.id,
            timeout_seconds=self.command_timeout_seconds,
            poll_interval_seconds=self.command_poll_interval_seconds,
        )
        if completed is None:
            raise HTTPException(status_code=502, detail=f"gm.api agent {action} command disappeared")
        if completed.status not in {"succeeded", "failed", "expired"}:
            raise HTTPException(status_code=502, detail=f"gm.api agent {action} command timed out")
        if completed.status != "succeeded":
            raise HTTPException(
                status_code=502,
                detail=f"gm.api agent {action} failed: {completed.error_code or 'failed'}: {completed.error_message or ''}",
            )
        return completed

    def _require_agent_health(self, *, action: str) -> None:
        if not self.is_healthy():
            raise HTTPException(status_code=502, detail=f"gm.api agent heartbeat stale for {action}")

    def _expires_at(self) -> str:
        return (datetime.now(timezone.utc) + timedelta(seconds=self.max_command_age_seconds)).isoformat()

    def _synthetic_item_from_order_map(
        self,
        *,
        account_id: str,
        provider_order_id: str | None,
        client_order_id: str | None,
    ) -> dict[str, Any] | None:
        order_map = self.store.find_order_map(
            account_id=account_id,
            client_order_id=client_order_id,
            provider_order_id=provider_order_id,
        )
        if not order_map:
            return None
        raw_order = order_map.get("raw_order") or {}
        return {
            "provider_order_id": provider_order_id or order_map.get("provider_order_id"),
            "client_order_id": client_order_id or order_map.get("client_order_id"),
            "symbol": order_map.get("symbol"),
            "order_side": order_map.get("order_side"),
            "requested_quantity": order_map.get("requested_quantity"),
            "limit_price": order_map.get("limit_price"),
            "order_status": raw_order.get("status") or raw_order.get("order_status") or order_map.get("status") or "submission_unknown",
            "filled_quantity": raw_order.get("filled_quantity") or raw_order.get("filled_volume") or 0,
            "filled_volume": raw_order.get("filled_volume") or raw_order.get("filled_quantity") or 0,
            "avg_fill_price": raw_order.get("avg_fill_price") or raw_order.get("filled_vwap"),
            "ord_rej_reason": raw_order.get("ord_rej_reason"),
            "ord_rej_reason_detail": raw_order.get("ord_rej_reason_detail"),
            "note": "agent_order_map 存在，但 broker 查询暂未返回该委托。",
            "raw_order": raw_order,
        }

    @staticmethod
    def _build_submit_response(
        *,
        payload: Any,
        provider_order_id: str | None,
        order: dict[str, Any],
        price_context: dict[str, Any],
        config_error: str | None,
        message: str | None = None,
        idempotent_replay: bool = False,
        command_id: int | None = None,
    ) -> dict[str, Any]:
        resolved_message = message or "gm.api agent 委托已受理。"
        if not message:
            if idempotent_replay:
                resolved_message = "gm.api agent 返回已存在的幂等委托。"
            elif config_error:
                resolved_message = f"gm.api agent 委托已受理，但桥接配置异常：{config_error}"
            elif price_context.get("quote_validation_status") != "validated":
                resolved_message = "gm.api agent 委托已受理，但本次未完成合法价校验，已按 warning-only 策略继续下单。"
        response = {
            "provider_order_id": provider_order_id,
            "client_order_id": getattr(payload, "client_order_id", None),
            "command_id": command_id,
            "idempotent_replay": idempotent_replay,
            "order_side": getattr(payload, "order_side", None),
            "order_type": getattr(payload, "order_type", None),
            "requested_quantity": order.get("volume") or order.get("requested_quantity") or getattr(payload, "requested_quantity", None),
            "limit_price": order.get("price") or price_context.get("limit_price"),
            "requested_limit_price": price_context.get("requested_limit_price"),
            "quote_validation_status": price_context.get("quote_validation_status"),
            "quote_warning": price_context.get("quote_warning") or config_error,
            "quote_source": price_context.get("quote_source"),
            "quote_context": price_context.get("quote_context"),
            "price_adjusted": price_context.get("price_adjusted"),
            "adjust_reason": price_context.get("adjust_reason"),
            "adjust_reference": price_context.get("adjust_reference"),
            "last_price": price_context.get("last_price"),
            "best_bid_price": price_context.get("best_bid_price"),
            "best_ask_price": price_context.get("best_ask_price"),
            "upper_limit_price": price_context.get("upper_limit_price"),
            "lower_limit_price": price_context.get("lower_limit_price"),
            "order_status": order.get("status") or order.get("order_status") or "submission_unknown",
            "filled_quantity": order.get("filled_volume") or order.get("filled_quantity") or 0,
            "avg_fill_price": order.get("filled_vwap") or order.get("avg_fill_price"),
            "ord_rej_reason": order.get("ord_rej_reason"),
            "ord_rej_reason_detail": order.get("ord_rej_reason_detail"),
            "raw_order": order,
            "message": resolved_message,
        }
        return response

    @staticmethod
    def _cancel_fallback(
        account_id: str,
        provider_order_id: str,
        command_id: int | None,
        message: str,
    ) -> dict[str, Any]:
        return {
            "provider_order_id": provider_order_id,
            "account_id": account_id,
            "command_id": command_id,
            "order_status": "pending_cancel",
            "ord_rej_reason": None,
            "ord_rej_reason_detail": None,
            "message": message,
            "raw_order": {},
        }


def build_agent_client_from_config(config: Any, *, config_path: str | None = None) -> GmApiAgentClient:
    raw_agent_config = getattr(config, "gm_api_agent", None)
    if raw_agent_config is None:
        raw_agent_config = {}
    if isinstance(raw_agent_config, dict):
        agent_config = raw_agent_config
    elif hasattr(raw_agent_config, "model_dump"):
        agent_config = raw_agent_config.model_dump()
    else:
        agent_config = {}
    db_path = str(agent_config.get("db_path") or "runtime/gm_api_agent.sqlite3")
    if not os.path.isabs(db_path):
        base_dir = os.path.dirname(os.path.abspath(config_path or __file__))
        db_path = os.path.join(base_dir, db_path)
    return GmApiAgentClient(
        db_path=db_path,
        command_timeout_seconds=float(agent_config.get("command_timeout_seconds", 8.0)),
        command_poll_interval_ms=int(agent_config.get("command_poll_interval_ms", 50)),
        snapshot_ttl_seconds=float(agent_config.get("snapshot_ttl_seconds", 3.0)),
        heartbeat_stale_seconds=float(agent_config.get("heartbeat_stale_seconds", 20.0)),
        max_command_age_seconds=float(agent_config.get("max_command_age_seconds", 120.0)),
        max_running_seconds=float(agent_config.get("max_running_seconds", 20.0)),
        max_attempts=int(agent_config.get("max_attempts", 3)),
    )
