"""gmtrade_bridge HTTP 适配器。

封装对 gmtrade_bridge 的所有 HTTP 调用，统一错误处理和符号转换。
bridge 是模拟交易执行与账户状态唯一事实源。
"""
from __future__ import annotations

import logging
from typing import Any

import requests

logger = logging.getLogger(__name__)

_REQUEST_TIMEOUT = 30  # seconds
_QUOTE_TIMEOUT = 5  # seconds

# 掘金 SDK order status 整数枚举 → 可读字符串
_GM_ORDER_STATUS_MAP: dict[int, str] = {
    1: "submitted",
    2: "partially_filled",
    3: "filled",
    5: "partially_cancelled",
    6: "cancelled",
    8: "rejected",
    9: "suspended",
    10: "expired",
    11: "pending",
    12: "pending_cancel",
}

# 终态集合（不再需要对账更新）
_TERMINAL_STATUSES = frozenset({
    "filled", "cancelled", "rejected", "expired",
    "partially_cancelled", "suspended",
})


def _normalize_order_status(raw: Any) -> str:
    """将掘金 SDK 原始 order_status 值标准化为可读字符串。"""
    if isinstance(raw, int):
        return _GM_ORDER_STATUS_MAP.get(raw, f"unknown_{raw}")
    if isinstance(raw, str):
        # 已经是字符串，但可能是数字字符串
        if raw.isdigit():
            return _GM_ORDER_STATUS_MAP.get(int(raw), raw)
        return raw
    return str(raw) if raw is not None else "unknown"


def _to_gm_symbol(code: str) -> str:
    """将 6 位数字代码转换为 GM 格式 (SHSE.600000 / SZSE.000001)。"""
    code = code.strip().replace(" ", "")
    # 已经是 GM 格式
    if code.startswith("SHSE.") or code.startswith("SZSE."):
        return code
    # 带后缀格式
    if code.endswith(".SH"):
        return f"SHSE.{code[:-3]}"
    if code.endswith(".SZ"):
        return f"SZSE.{code[:-3]}"
    # 6 位纯数字
    digits = code.zfill(6)
    if digits.startswith("6") or digits.startswith("5") or digits.startswith("9"):
        return f"SHSE.{digits}"
    return f"SZSE.{digits}"


class BridgeAdapter:
    """gmtrade_bridge HTTP 适配器。

    所有写接口（place_order）失败时不抛异常，返回带 rejected 的 dict。
    读接口失败时返回空值或空列表。
    health_check 失败时抛异常。
    """

    def __init__(
            self,
            base_url: str,
            bearer_token: str | None = None,
            account_id: str = "default",
            strategy_id: str = "",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.account_id = account_id
        self.strategy_id = strategy_id
        self._headers: dict[str, str] = {}
        if bearer_token:
            self._headers["Authorization"] = f"Bearer {bearer_token}"

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------

    def health_check(self) -> dict[str, Any]:
        """GET /health — 失败时抛异常。"""
        resp = requests.get(
            f"{self.base_url}/health",
            headers=self._headers,
            timeout=_REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()

    def terminal_health(self) -> dict[str, Any] | None:
        """GET /terminal/health — 失败时返回 None。"""
        try:
            resp = requests.get(
                f"{self.base_url}/terminal/health",
                headers=self._headers,
                timeout=_QUOTE_TIMEOUT,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            logger.warning("bridge terminal_health failed: %s", exc)
            return None

    # ------------------------------------------------------------------
    # 写接口
    # ------------------------------------------------------------------

    def place_order(
            self,
            *,
            idempotency_key: str,
            symbol: str,
            side: str,
            quantity: int,
            price_mode: str = "LIMIT",
            limit_price: float | None = None,
            source_decision_id: int | None = None,
    ) -> dict[str, Any]:
        """POST /orders — 下单。

        返回值 submission_status 三种情况：
        - "accepted"         — bridge HTTP 成功且 broker 未拒绝
        - "broker_rejected"  — bridge HTTP 成功但 broker 拒绝了委托
        - "rejected"         — bridge HTTP 失败或网络异常
        """
        gm_symbol = _to_gm_symbol(symbol)
        payload: dict[str, Any] = {
            "client_order_id": idempotency_key,
            "account_id": self.account_id,
            "symbol": gm_symbol,
            "order_side": side.upper(),
            "order_type": price_mode.upper(),
            "requested_quantity": quantity,
            "limit_price": limit_price,
        }
        if self.strategy_id:
            payload["strategy_id"] = self.strategy_id
        try:
            resp = requests.post(
                f"{self.base_url}/orders",
                json=payload,
                headers=self._headers,
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code >= 400:
                error_detail = resp.text[:500]
                logger.warning(
                    "bridge place_order failed: status=%d body=%s",
                    resp.status_code,
                    error_detail,
                )
                return {
                    "submission_status": "rejected",
                    "order_status": "bridge_error",
                    "error": f"HTTP {resp.status_code}: {error_detail}",
                }
            data = resp.json()

            # 标准化 order_status
            raw_status = data.get("order_status")
            normalized = _normalize_order_status(raw_status)
            data["order_status"] = normalized

            # 检测 broker 拒单（HTTP 200 但 broker 拒绝）
            reject_detail = data.get("ord_rej_reason_detail") or ""
            if normalized == "rejected" or data.get("ord_rej_reason"):
                data["submission_status"] = "broker_rejected"
                data["error"] = reject_detail or f"broker rejected (status={raw_status})"
                logger.warning(
                    "bridge place_order broker_rejected: symbol=%s reason=%s",
                    gm_symbol,
                    reject_detail,
                )
            else:
                data["submission_status"] = "accepted"

            return data
        except Exception as exc:
            logger.exception("bridge place_order exception: %s", exc)
            return {
                "submission_status": "rejected",
                "order_status": "bridge_error",
                "error": str(exc),
            }

    # ------------------------------------------------------------------
    # 读接口
    # ------------------------------------------------------------------

    def get_order(self, provider_order_id: str) -> dict[str, Any] | None:
        """GET /orders/query?provider_order_id=X — 查询单笔订单。"""
        try:
            resp = requests.get(
                f"{self.base_url}/orders/query",
                params={
                    "account_id": self.account_id,
                    "provider_order_id": provider_order_id,
                },
                headers=self._headers,
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            data = resp.json()
            items = data.get("items", [])
            if not items:
                return None
            item = items[0]
            # 标准化 order_status
            item["order_status"] = _normalize_order_status(
                item.get("order_status")
            )
            return item
        except Exception as exc:
            logger.warning("bridge get_order failed: %s", exc)
            return None

    def list_positions(self) -> list[dict[str, Any]]:
        """GET /account → 提取 positions 列表。"""
        snapshot = self.get_account_snapshot()
        if snapshot is None:
            return []
        return snapshot.get("positions", [])

    def get_account_snapshot(self) -> dict[str, Any] | None:
        """GET /account?account_id=X — 完整账户快照。"""
        try:
            resp = requests.get(
                f"{self.base_url}/account",
                params={"account_id": self.account_id},
                headers=self._headers,
                timeout=_REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            logger.warning("bridge get_account_snapshot failed: %s", exc)
            return None

    def get_quote_snapshot(self, symbol: str) -> dict[str, Any] | None:
        """GET /quotes/snapshot?symbol=X — 获取单标的实时快照。"""
        try:
            resp = requests.get(
                f"{self.base_url}/quotes/snapshot",
                params={"symbol": _to_gm_symbol(symbol)},
                headers=self._headers,
                timeout=_QUOTE_TIMEOUT,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            logger.warning("bridge get_quote_snapshot failed: %s", exc)
            return None
