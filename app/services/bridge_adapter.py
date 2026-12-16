"""gmtrade_bridge HTTP 适配器。

封装对 gmtrade_bridge 的所有 HTTP 调用，统一错误处理和符号转换。
bridge 是模拟交易执行与账户状态唯一事实源。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import requests

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OrderQueryResult:
    """订单查询严格契约：区分成功未找到与查询失败。

    success=False 时不得判订单静默、不得释放占用、不得同幂等键重发。
    仅 success and not found 允许同幂等键重发。
    """

    success: bool
    found: bool
    items: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


_REQUEST_TIMEOUT = 30  # seconds
_QUOTE_TIMEOUT = 5  # seconds
_STOCKDB_TIMEOUT = 10  # seconds
STOCKDB_HEALTH_TIMEOUT = (
    30  # 5 只近期日线串行探针，bridge 总预算 25s，单票数据请求不变。
)
# 全市场截面：bridge 进程内实测 31–55s；客户端超时必须大于 bridge 侧
# STOCKDB_HEAVY_TIMEOUT_SECONDS（默认 150），否则客户端会先断开而拿不到错误体。
_STOCKDB_HEAVY_TIMEOUT = 180  # seconds

# 掘金 SDK order status 整数枚举 → 可读字符串
_GM_ORDER_STATUS_MAP: dict[int, str] = {
    1: "submitted",
    2: "partially_filled",
    3: "filled",
    6: "cancelled",
    8: "rejected",
    9: "suspended",
    10: "pending_new",
    11: "pending",
    12: "expired",
    15: "pending_trigger",
    16: "triggered",
}

# 终态集合（不再需要对账更新）
_TERMINAL_STATUSES = frozenset(
    {
        "filled",
        "cancelled",
        "rejected",
        "expired",
        "partially_cancelled",
        "suspended",
    }
)


def _to_float(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return 0.0
        try:
            return float(stripped)
        except ValueError:
            return 0.0
    return 0.0


def _raw_order_status(payload: dict[str, Any]) -> Any:
    raw = payload.get("order_status")
    return payload.get("status") if raw is None else raw


def _normalize_order_status(raw: Any, payload: dict[str, Any] | None = None) -> str:
    """将掘金 SDK 原始 status/order_status 值标准化为可读字符串。"""
    status_code: int | None = None
    if isinstance(raw, int):
        status_code = raw
    elif isinstance(raw, str):
        # 已经是字符串，但可能是数字字符串
        if raw.isdigit():
            status_code = int(raw)
        else:
            return raw

    if status_code == 5:
        raw_order = payload.get("raw_order") if isinstance(payload, dict) else None
        filled_quantity = None
        if isinstance(payload, dict):
            filled_quantity = payload.get("filled_quantity")
            if filled_quantity is None:
                filled_quantity = payload.get("filled_volume")
        if filled_quantity is None and isinstance(raw_order, dict):
            filled_quantity = raw_order.get("filled_quantity")
            if filled_quantity is None:
                filled_quantity = raw_order.get("filled_volume")
        return "partially_cancelled" if _to_float(filled_quantity) > 0 else "cancelled"

    if status_code is not None:
        return _GM_ORDER_STATUS_MAP.get(status_code, f"unknown_{status_code}")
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

    所有写接口（place_order）失败时不抛异常；写请求超时按提交状态未知处理。
    读接口失败时返回空值或空列表。
    health_check 失败时抛异常。
    """

    def __init__(
        self,
        base_url: str,
        bearer_token: str | None = None,
        account_id: str = "default",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.account_id = account_id
        self._headers: dict[str, str] = {}
        self.last_error_status_code: int | None = None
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

        返回值 submission_status：
        - "accepted"         — bridge HTTP 成功且 broker 未拒绝
        - "broker_rejected"  — bridge HTTP 成功但 broker 拒绝了委托
        - "rejected"         — bridge HTTP 明确失败
        - "unknown"          — 写请求异常，订单可能已送达 broker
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
        try:
            resp = requests.post(
                f"{self.base_url}/orders",
                json=payload,
                headers=self._headers,
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code >= 400:
                error_detail = resp.text[:500]
                error_code: Any = None
                try:
                    err_json = resp.json()
                    if isinstance(err_json, dict):
                        error_code = err_json.get("error_code")
                except Exception:
                    error_code = None
                logger.warning(
                    "bridge place_order failed: status=%d body=%s",
                    resp.status_code,
                    error_detail,
                )
                submission_status = "unknown" if resp.status_code >= 500 else "rejected"
                order_status = (
                    "submission_unknown" if resp.status_code >= 500 else "bridge_error"
                )
                return {
                    "submission_status": submission_status,
                    "order_status": order_status,
                    "ord_rej_reason": None,
                    "ord_rej_reason_detail": None,
                    "error": f"HTTP {resp.status_code}: {error_detail}",
                    "error_code": error_code
                    if error_code is not None
                    else resp.status_code,
                }
            data = resp.json()
            if not isinstance(data, dict):
                data = {}

            # 标准化 order_status
            raw_status = _raw_order_status(data)
            normalized = (
                _normalize_order_status(raw_status, data)
                if raw_status is not None
                else None
            )
            data["order_status"] = normalized
            data["ord_rej_reason"] = data.get("ord_rej_reason")
            data["ord_rej_reason_detail"] = data.get("ord_rej_reason_detail")
            data["error"] = data.get("error")
            data["error_code"] = data.get("error_code")

            # 检测 broker 拒单（HTTP 200 但 broker 拒绝）
            reject_detail = data.get("ord_rej_reason_detail")
            reject_reason = data.get("ord_rej_reason")
            if normalized == "rejected" or data.get("ord_rej_reason"):
                data["submission_status"] = "broker_rejected"
                if data.get("error") is None:
                    data["error"] = reject_detail or reject_reason
                logger.warning(
                    "bridge place_order broker_rejected: symbol=%s reason=%s",
                    gm_symbol,
                    reject_detail or reject_reason,
                )
            elif normalized == "submission_unknown":
                data["submission_status"] = "unknown"
            else:
                data["submission_status"] = "accepted"

            return data
        except Exception as exc:
            logger.exception("bridge place_order exception: %s", exc)
            return {
                "submission_status": "unknown",
                "order_status": "submission_unknown",
                "ord_rej_reason": None,
                "ord_rej_reason_detail": None,
                "error": str(exc),
                "error_code": None,
            }

    def get_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """GET /orders/query — 查询订单列表，失败时返回空列表。"""
        params: dict[str, Any] = {"account_id": self.account_id}
        if symbol:
            params["symbol"] = _to_gm_symbol(symbol)
        try:
            resp = requests.get(
                f"{self.base_url}/orders/query",
                params=params,
                headers=self._headers,
                timeout=_REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
            items = data.get("items", []) if isinstance(data, dict) else []
            for item in items:
                if isinstance(item, dict):
                    item["order_status"] = _normalize_order_status(
                        _raw_order_status(item), item
                    )
            return [item for item in items if isinstance(item, dict)]
        except Exception as exc:
            logger.warning("bridge get_orders failed: %s", exc)
            return []

    def get_order_by_client_order_id(
        self, client_order_id: str
    ) -> dict[str, Any] | None:
        """GET /orders/query?client_order_id=X — 按客户端幂等键查询单笔订单。"""
        try:
            resp = requests.get(
                f"{self.base_url}/orders/query",
                params={
                    "account_id": self.account_id,
                    "client_order_id": client_order_id,
                },
                headers=self._headers,
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            data = resp.json()
            items = data.get("items", []) if isinstance(data, dict) else []
            matched_items = [
                item
                for item in items
                if isinstance(item, dict)
                and str(item.get("client_order_id") or "").strip() == client_order_id
            ]
            if not matched_items:
                return None
            item = matched_items[0]
            item["order_status"] = _normalize_order_status(
                _raw_order_status(item), item
            )
            return item
        except Exception as exc:
            logger.warning("bridge get_order_by_client_order_id failed: %s", exc)
            return None

    def query_orders_strict(self, symbol: str | None = None) -> OrderQueryResult:
        """GET /orders/query — 严格契约：失败不伪装成空列表。"""
        params: dict[str, Any] = {"account_id": self.account_id}
        if symbol:
            params["symbol"] = _to_gm_symbol(symbol)
        try:
            resp = requests.get(
                f"{self.base_url}/orders/query",
                params=params,
                headers=self._headers,
                timeout=_REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
            items = data.get("items", []) if isinstance(data, dict) else []
            normalized: list[dict[str, Any]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                item["order_status"] = _normalize_order_status(
                    _raw_order_status(item), item
                )
                normalized.append(item)
            return OrderQueryResult(
                success=True,
                found=bool(normalized),
                items=normalized,
                error=None,
            )
        except Exception as exc:
            logger.warning("bridge query_orders_strict failed: %s", exc)
            return OrderQueryResult(
                success=False, found=False, items=[], error=str(exc)
            )

    def get_order_by_client_order_id_strict(
        self, client_order_id: str
    ) -> OrderQueryResult:
        """GET /orders/query?client_order_id=X — 严格契约。"""
        try:
            resp = requests.get(
                f"{self.base_url}/orders/query",
                params={
                    "account_id": self.account_id,
                    "client_order_id": client_order_id,
                },
                headers=self._headers,
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code == 404:
                return OrderQueryResult(success=True, found=False, items=[], error=None)
            resp.raise_for_status()
            data = resp.json()
            items = data.get("items", []) if isinstance(data, dict) else []
            matched_items = [
                item
                for item in items
                if isinstance(item, dict)
                and str(item.get("client_order_id") or "").strip() == client_order_id
            ]
            for item in matched_items:
                item["order_status"] = _normalize_order_status(
                    _raw_order_status(item), item
                )
            return OrderQueryResult(
                success=True,
                found=bool(matched_items),
                items=matched_items,
                error=None,
            )
        except Exception as exc:
            logger.warning("bridge get_order_by_client_order_id_strict failed: %s", exc)
            return OrderQueryResult(
                success=False, found=False, items=[], error=str(exc)
            )

    def cancel_order(self, provider_order_id: str) -> dict[str, Any]:
        """POST /orders/cancel — 撤销单笔订单。"""
        payload = {
            "account_id": self.account_id,
            "provider_order_id": provider_order_id,
        }
        try:
            resp = requests.post(
                f"{self.base_url}/orders/cancel",
                json=payload,
                headers=self._headers,
                timeout=_REQUEST_TIMEOUT,
            )
            if resp.status_code in {404, 405, 501}:
                error_detail = resp.text[:500]
                logger.warning(
                    "bridge cancel_order unsupported: status=%d body=%s",
                    resp.status_code,
                    error_detail,
                )
                return {
                    "submission_status": "unsupported",
                    "provider_order_id": provider_order_id,
                    "order_status": "unknown",
                    "error": f"HTTP {resp.status_code}: {error_detail}",
                    "error_code": resp.status_code,
                }
            if resp.status_code >= 400:
                error_detail = resp.text[:500]
                error_code: Any = None
                try:
                    err_json = resp.json()
                    if isinstance(err_json, dict):
                        error_code = err_json.get("error_code")
                except Exception:
                    error_code = None
                logger.warning(
                    "bridge cancel_order failed: status=%d body=%s",
                    resp.status_code,
                    error_detail,
                )
                return {
                    "submission_status": "bridge_error",
                    "provider_order_id": provider_order_id,
                    "order_status": "bridge_error",
                    "error": f"HTTP {resp.status_code}: {error_detail}",
                    "error_code": error_code
                    if error_code is not None
                    else resp.status_code,
                }

            data = resp.json()
            if not isinstance(data, dict):
                data = {}

            normalized = _raw_order_status(data)
            data["order_status"] = (
                _normalize_order_status(normalized, data)
                if normalized is not None
                else "pending_cancel"
            )
            data["provider_order_id"] = (
                data.get("provider_order_id") or provider_order_id
            )
            data["ord_rej_reason"] = data.get("ord_rej_reason")
            data["ord_rej_reason_detail"] = data.get("ord_rej_reason_detail")
            data["error"] = data.get("error")
            data["error_code"] = data.get("error_code")

            if data["order_status"] == "rejected" or data.get("ord_rej_reason"):
                data["submission_status"] = "broker_rejected"
                if data.get("error") is None:
                    data["error"] = data.get("ord_rej_reason_detail") or data.get(
                        "ord_rej_reason"
                    )
            else:
                data["submission_status"] = "accepted"
            return data
        except Exception as exc:
            logger.warning("bridge cancel_order exception: %s", exc)
            return {
                "submission_status": "bridge_error",
                "provider_order_id": provider_order_id,
                "order_status": "bridge_error",
                "error": str(exc),
                "error_code": None,
            }

    # ------------------------------------------------------------------
    # 读接口
    # ------------------------------------------------------------------

    def _get_json(
        self,
        *,
        path: str,
        params: dict[str, Any] | None = None,
        timeout: int = _REQUEST_TIMEOUT,
        log_name: str,
        allow_404: bool = False,
    ) -> Any | None:
        self.last_error_status_code = None
        try:
            resp = requests.get(
                f"{self.base_url}{path}",
                params=params,
                headers=self._headers,
                timeout=timeout,
            )
            if allow_404 and resp.status_code == 404:
                return None
            if resp.status_code >= 400:
                self.last_error_status_code = resp.status_code
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code is not None:
                self.last_error_status_code = status_code
            logger.warning("bridge %s failed: %s", log_name, exc)
            return None

    def _post_json(
        self,
        *,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: int = _REQUEST_TIMEOUT,
        log_name: str,
        allow_404: bool = False,
    ) -> Any | None:
        self.last_error_status_code = None
        try:
            resp = requests.post(
                f"{self.base_url}{path}",
                json=payload or {},
                headers=self._headers,
                timeout=timeout,
            )
            if allow_404 and resp.status_code == 404:
                return None
            if resp.status_code >= 400:
                self.last_error_status_code = resp.status_code
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code is not None:
                self.last_error_status_code = status_code
            logger.warning("bridge %s failed: %s", log_name, exc)
            return None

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
                _raw_order_status(item), item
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
        data = self._get_json(
            path="/account",
            params={"account_id": self.account_id},
            timeout=_REQUEST_TIMEOUT,
            log_name="get_account_snapshot",
        )
        return data if isinstance(data, dict) else None

    def get_quote_snapshot(self, symbol: str) -> dict[str, Any] | None:
        """GET /quotes/snapshot?symbol=X — 获取单标的实时快照。"""
        data = self._get_json(
            path="/quotes/snapshot",
            params={"symbol": _to_gm_symbol(symbol)},
            timeout=_QUOTE_TIMEOUT,
            log_name="get_quote_snapshot",
        )
        return data if isinstance(data, dict) else None

    def batch_get_quote_snapshots(
        self, symbols: list[str]
    ) -> dict[str, dict[str, Any]]:
        """GET /quotes/snapshots?symbols=a,b,c — 批量快照（单次上限 50）。

        返回 {6位代码: snapshot}；端点不存在（旧 bridge，404）或请求失败时
        返回空 dict，由调用方回退单标的 get_quote_snapshot。
        """
        result: dict[str, dict[str, Any]] = {}
        codes = [str(s).strip().zfill(6) for s in symbols if str(s).strip()]
        codes = list(dict.fromkeys(codes))
        for i in range(0, len(codes), 50):
            chunk = codes[i : i + 50]
            data = self._get_json(
                path="/quotes/snapshots",
                params={"symbols": ",".join(chunk)},
                timeout=_QUOTE_TIMEOUT,
                log_name="batch_get_quote_snapshots",
                allow_404=True,
            )
            if not isinstance(data, dict):
                continue
            items = data.get("items")
            if not isinstance(items, dict):
                continue
            for raw_symbol, payload in items.items():
                if isinstance(payload, dict):
                    result[str(raw_symbol).strip().zfill(6)] = payload
        return result

    def get_market_current_price(self, symbol: str) -> Any | None:
        """GET /market/current-price?symbol=X — 获取当前价。"""
        return self._get_json(
            path="/market/current-price",
            params={"symbol": _to_gm_symbol(symbol)},
            timeout=_QUOTE_TIMEOUT,
            log_name="get_market_current_price",
        )

    def get_market_current(self, symbol: str) -> Any | None:
        """GET /market/current?symbol=X — 获取当前行情。"""
        return self._get_json(
            path="/market/current",
            params={"symbol": _to_gm_symbol(symbol)},
            timeout=_QUOTE_TIMEOUT,
            log_name="get_market_current",
        )

    def get_market_history(
        self,
        *,
        symbol: str,
        frequency: str,
        start_time: str,
        end_time: str,
        adjust: int | None = None,
        df: bool = False,
        timeout: int | None = None,
    ) -> Any | None:
        """GET /market/history — 获取历史行情区间。"""
        params: dict[str, Any] = {
            "symbol": _to_gm_symbol(symbol),
            "frequency": frequency,
            "start_time": start_time,
            "end_time": end_time,
            "df": df,
        }
        if adjust is not None:
            params["adjust"] = adjust
        return self._get_json(
            path="/market/history",
            params=params,
            timeout=_REQUEST_TIMEOUT if timeout is None else timeout,
            log_name="get_market_history",
        )

    def get_stockdb_health(
        self, *, timeout: int = STOCKDB_HEALTH_TIMEOUT
    ) -> Any | None:
        """GET /stockdb/health — 查询 Windows StockDB 可用性与数据新鲜度。"""
        return self._get_json(
            path="/stockdb/health",
            timeout=timeout,
            log_name="get_stockdb_health",
        )

    def get_stockdb_daily_bars(
        self,
        *,
        symbol: str,
        start_date: str,
        end_date: str,
        timeout: int = _STOCKDB_TIMEOUT,
    ) -> Any | None:
        """GET /stockdb/daily-bars — 获取 StockDB 原始日线（含元数据，兼容旧列表响应）。"""
        return self._get_json(
            path="/stockdb/daily-bars",
            params={"symbol": symbol, "start_date": start_date, "end_date": end_date},
            timeout=timeout,
            log_name="get_stockdb_daily_bars",
            allow_404=True,
        )

    def get_stockdb_minute_bars(
        self,
        *,
        symbol: str,
        start_date: str,
        end_date: str,
        timeout: int = _STOCKDB_TIMEOUT,
    ) -> Any | None:
        """GET /stockdb/minute-bars — 获取 StockDB 原始 1m（experimental/shadow）。"""
        return self._get_json(
            path="/stockdb/minute-bars",
            params={"symbol": symbol, "start_date": start_date, "end_date": end_date},
            timeout=timeout,
            log_name="get_stockdb_minute_bars",
            allow_404=True,
        )

    def get_stockdb_share_info(
        self,
        *,
        symbol: str,
        trade_date: str,
        timeout: int = _STOCKDB_TIMEOUT,
    ) -> Any | None:
        """GET /stockdb/share-info — 获取 StockDB 股本/估值截面字段。"""
        return self._get_json(
            path="/stockdb/share-info",
            params={"symbol": symbol, "trade_date": trade_date},
            timeout=timeout,
            log_name="get_stockdb_share_info",
            allow_404=True,
        )

    def batch_get_stockdb_share_info(
        self,
        *,
        symbols: list[str],
        trade_date: str,
        timeout: int = _STOCKDB_TIMEOUT,
    ) -> Any | None:
        """POST /stockdb/share-info/batch — 批量获取股本/估值；单票失败不影响整批。"""
        return self._post_json(
            path="/stockdb/share-info/batch",
            payload={"symbols": list(symbols), "trade_date": trade_date},
            timeout=timeout,
            log_name="batch_get_stockdb_share_info",
            allow_404=True,
        )

    def get_stockdb_daily_cross_section(
        self,
        *,
        trade_date: str,
        fields: str | None = None,
        allow_trading_hours: bool = False,
        timeout: int = _STOCKDB_HEAVY_TIMEOUT,
    ) -> Any | None:
        """GET /stockdb/daily-cross-section — 全市场单日截面（默认仅盘后可用）。"""
        params: dict[str, Any] = {"trade_date": trade_date}
        if fields:
            params["fields"] = fields
        if allow_trading_hours:
            params["allow_trading_hours"] = True
        return self._get_json(
            path="/stockdb/daily-cross-section",
            params=params,
            timeout=timeout,
            log_name="get_stockdb_daily_cross_section",
            allow_404=True,
        )

    def get_stockdb_adjust_factors(
        self,
        *,
        symbol: str,
        timeout: int = _STOCKDB_TIMEOUT,
    ) -> Any | None:
        """GET /stockdb/adjust-factors — 复权因子事件列表（不含价格换算）。"""
        return self._get_json(
            path="/stockdb/adjust-factors",
            params={"symbol": symbol},
            timeout=timeout,
            log_name="get_stockdb_adjust_factors",
            allow_404=True,
        )

    def get_stockdb_boards(
        self,
        *,
        timeout: int = _STOCKDB_TIMEOUT,
    ) -> Any | None:
        """GET /stockdb/boards — 板块镜像（申万 + 概念，含成分列表）。"""
        return self._get_json(
            path="/stockdb/boards",
            timeout=timeout,
            log_name="get_stockdb_boards",
            allow_404=True,
        )

    def get_market_history_n(
        self,
        *,
        symbol: str,
        frequency: str,
        count: int,
        end_time: str,
        adjust: int | None = None,
        df: bool = False,
    ) -> Any | None:
        """GET /market/history-n — 获取最近 N 条历史行情。"""
        params: dict[str, Any] = {
            "symbol": _to_gm_symbol(symbol),
            "frequency": frequency,
            "count": count,
            "end_time": end_time,
            "df": df,
        }
        if adjust is not None:
            params["adjust"] = adjust
        return self._get_json(
            path="/market/history-n",
            params=params,
            timeout=_REQUEST_TIMEOUT,
            log_name="get_market_history_n",
        )

    def get_history_symbol(
        self,
        *,
        symbol: str,
        start_date: str,
        end_date: str,
        df: bool = False,
    ) -> Any | None:
        """GET /instruments/history-symbol — 获取标的历史符号信息。"""
        return self._get_json(
            path="/instruments/history-symbol",
            params={
                "symbol": _to_gm_symbol(symbol),
                "start_date": start_date,
                "end_date": end_date,
                "df": df,
            },
            timeout=_REQUEST_TIMEOUT,
            log_name="get_history_symbol",
        )

    def get_trading_dates(
        self,
        *,
        exchange: str,
        start_date: str,
        end_date: str,
        timeout: int | None = None,
    ) -> Any | None:
        """GET /instruments/trading-dates — 获取交易日历。"""
        return self._get_json(
            path="/instruments/trading-dates",
            params={
                "exchange": exchange,
                "start_date": start_date,
                "end_date": end_date,
            },
            timeout=_REQUEST_TIMEOUT if timeout is None else timeout,
            log_name="get_trading_dates",
        )

    def get_instrumentinfos(self, *, symbols: str, df: bool = False, timeout: int | None = None) -> Any | None:
        """GET /instruments/info — 获取标的信息。"""
        return self._get_json(
            path="/instruments/info",
            params={"symbols": symbols, "df": df},
            timeout=_REQUEST_TIMEOUT if timeout is None else timeout,
            log_name="get_instrumentinfos",
        )

    def get_index_constituents(self, index_symbol: str) -> Any | None:
        """GET /indices/constituents?index_symbol=X — 获取指数成分股。"""
        return self._get_json(
            path="/indices/constituents",
            params={"index_symbol": _to_gm_symbol(index_symbol)},
            timeout=_REQUEST_TIMEOUT,
            log_name="get_index_constituents",
        )
