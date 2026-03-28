from __future__ import annotations

import json
from datetime import datetime, timezone
from enum import Enum
from importlib import import_module
from urllib import error, parse, request

from sqlalchemy import delete, desc, or_, select

from app.db.base import Base, SessionLocal, engine
from app.db.models import (
    BrokerSimulatorAccountSnapshot,
    BrokerSimulatorConfig,
    BrokerSimulatorConnectionLog,
    BrokerSimulatorOrder,
    EventInstance,
    PaperTrade,
    TRADING_MODE_AUTO,
    TRADING_MODE_MANUAL,
    TRADING_MODE_PAPER,
    TRADING_MODES,
)
from app.schemas.simulator import (
    SimulatorAccountSnapshotResponse,
    SimulatorActionResponse,
    SimulatorConnectionLogListResponse,
    SimulatorConnectionLogResponse,
    SimulatorConfigRequest,
    SimulatorConfigResponse,
    SimulatorEventOrderResponse,
    SimulatorOrderHistoryResponse,
    SimulatorOrderSnapshotResponse,
    SimulatorPendingOrderListResponse,
    SimulatorPendingOrderResponse,
    SimulatorStateResponse,
    TradingModeRequest,
)
from app.services.execution_sync_service import ExecutionSyncService


_HTTP_TIMEOUT_SECONDS = 8.0
_SIMULATOR_PROVIDER = "gmtrade_simulator"
# 历史内置模拟接入遗留标记：仅用于清理旧配置与旧记录。
_LEGACY_SIMULATOR_ACCOUNT_IDS = frozenset({"paper-demo"})
_LEGACY_SIMULATOR_BASE_URL_PATTERNS = ("%/bridge-demo%",)
_ORDER_STATUS_MAP = {
    "1": "submitted",
    "2": "partially_filled",
    "3": "filled",
    "5": "cancelled",
    "6": "pending_cancel",
    "8": "rejected",
    "10": "pending_new",
    "12": "expired",
    "15": "pending_trigger",
    "16": "triggered",
}


class SimulatorIntegrationService:
    def __init__(self) -> None:
        Base.metadata.create_all(bind=engine)
        from app.db.base import ensure_runtime_schema
        ensure_runtime_schema()
        self._execution_sync_service = ExecutionSyncService()
        with SessionLocal() as session:
            _purge_legacy_simulator_data(session)
            _normalize_historical_order_statuses(session)
            session.commit()

    def get_state(self) -> SimulatorStateResponse:
        with SessionLocal() as session:
            return _build_state(session)

    def get_connection_logs(
        self, limit: int = 10
    ) -> SimulatorConnectionLogListResponse:
        with SessionLocal() as session:
            items = _list_connection_logs(session, limit)
            return SimulatorConnectionLogListResponse(
                items=[_to_connection_log_response(item) for item in items]
            )

    def get_pending_orders(self) -> SimulatorPendingOrderListResponse:
        """Return paper trades eligible for manual submission to the external simulator."""
        with SessionLocal() as session:
            config = _get_preferred_config(session)
            trading_mode = config.trading_mode if config else TRADING_MODE_MANUAL
            if trading_mode != TRADING_MODE_MANUAL:
                return SimulatorPendingOrderListResponse(items=[])

            # Find closed PaperTrades that have NOT been submitted to BrokerSimulatorOrder
            submitted_event_ids_subq = (
                select(BrokerSimulatorOrder.event_id).distinct().scalar_subquery()
            )
            pending_trades = (
                session.execute(
                    select(PaperTrade)
                    .where(
                        PaperTrade.trade_status == "closed",
                        PaperTrade.quantity > 0,
                        PaperTrade.entry_price.isnot(None),
                        PaperTrade.event_id.notin_(submitted_event_ids_subq),
                    )
                    .order_by(PaperTrade.id.desc())
                    .limit(50)
                )
                .scalars()
                .all()
            )
            items = [
                SimulatorPendingOrderResponse(
                    event_id=t.event_id,
                    symbol=t.symbol,
                    strategy_name=t.strategy_name,
                    order_side="BUY",
                    requested_quantity=t.quantity,
                    limit_price=t.entry_price,
                    trigger_event_type=t.policy_hint,
                    created_at=t.entry_ts.isoformat() if t.entry_ts else None,
                )
                for t in pending_trades
            ]
            return SimulatorPendingOrderListResponse(items=items)

    def get_order_history(self, limit: int = 10) -> SimulatorOrderHistoryResponse:
        with SessionLocal() as session:
            items = _list_order_history(session, limit)
            return SimulatorOrderHistoryResponse(
                items=[_to_order_response(item) for item in items if item is not None]
            )

    def configure(self, payload: SimulatorConfigRequest) -> SimulatorActionResponse:
        with SessionLocal() as session:
            _purge_legacy_simulator_data(session)
            provider = _normalize_provider(payload.provider)
            normalized_base_url = _normalize_simulator_base_url(payload.base_url)
            normalized_account_id = payload.account_id.strip()
            normalized_api_token = (
                payload.api_token.strip() if payload.api_token else None
            )

            if payload.enabled:
                if not normalized_base_url:
                    raise ValueError("开启仿真交易接入前，请先填写服务器地址。")
                if not normalized_account_id:
                    raise ValueError("开启仿真交易接入前，请先填写账户 ID。")
                if not normalized_api_token:
                    raise ValueError("开启仿真交易接入前，请先填写 API Token。")

            config = _get_or_create_config(session, provider)
            config.base_url = normalized_base_url
            config.account_id = normalized_account_id
            config.api_token = normalized_api_token
            config.enabled = payload.enabled
            config.connection_status = None
            config.connection_error = None
            config.last_checked_at = None
            _record_connection_log(
                session,
                config,
                action="configure",
                status="success",
                message=(
                    "仿真交易接入已开启并保存配置。"
                    if payload.enabled
                    else "仿真交易接入已关闭。"
                ),
            )
            session.commit()
            return SimulatorActionResponse(
                message=(
                    "仿真交易接入已开启并保存配置。"
                    if payload.enabled
                    else "仿真交易接入已关闭。"
                ),
                state=_build_state(session),
            )

    def test_connection(self) -> SimulatorActionResponse:
        # 兼容保留旧对外接口语义；内部已经统一收口为真实同步。
        return self.sync_account()

    def sync_account(self) -> SimulatorActionResponse:
        with SessionLocal() as session:
            config = _require_enabled_config(session)
            adapter = _build_adapter(config)
            payload = _run_simulator_action(
                session=session,
                config=config,
                action_name="sync_account",
                action_fn=adapter.sync_account,
                fallback_message="外部模拟盘账户同步失败。",
            )
            snapshot = BrokerSimulatorAccountSnapshot(
                provider=config.provider,
                account_id=config.account_id,
                synced_at=_utcnow(),
                cash=_coerce_float(payload.get("cash")),
                available_cash=_coerce_float(
                    payload.get("available_cash"), payload.get("cash")
                ),
                market_value=_coerce_float(payload.get("market_value")),
                total_equity=_coerce_float(
                    payload.get("total_equity"), payload.get("cash")
                ),
                position_count=int(
                    payload.get("position_count") or len(payload.get("positions") or [])
                ),
                positions=list(payload.get("positions") or []),
                note=str(payload.get("note"))
                if payload.get("note") is not None
                else None,
            )
            session.add(snapshot)
            config.connection_status = "ok"
            config.connection_error = None
            config.last_checked_at = _utcnow()
            _record_connection_log(
                session,
                config,
                action="sync_account",
                status="success",
                message="外部模拟盘账户已同步。",
            )
            session.commit()
            return SimulatorActionResponse(
                message="外部模拟盘账户已同步。",
                state=_build_state(session),
            )

    def submit_event(self, event_id: int) -> SimulatorActionResponse:
        execution_bundle = self._execution_sync_service.get_event_execution_bundle(
            event_id=event_id
        )
        if execution_bundle is not None:
            intent = execution_bundle.get("intent")
            if intent is not None:
                if getattr(intent, "route_target", "") != "simulator":
                    raise ValueError("当前事件 ExecutionIntent 未路由到 simulator。")
                if getattr(intent, "intent_status", "") in {"blocked", "pending"}:
                    raise ValueError("当前事件 ExecutionIntent 尚未达到可提交状态。")

        with SessionLocal() as session:
            config = _require_enabled_config(session)
            event = session.get(EventInstance, event_id)
            if event is None:
                raise ValueError("事件不存在，无法提交到外部模拟盘。")
            trade = session.execute(
                select(PaperTrade).where(PaperTrade.event_id == event_id)
            ).scalar_one_or_none()
            if trade is None:
                raise ValueError("当前事件暂无历史策略快照，无法提交到外部模拟盘。")
            if (
                trade.trade_status != "closed"
                or trade.quantity <= 0
                or trade.entry_price is None
            ):
                raise ValueError("当前事件未形成可提交的模拟盘委托。")

            order_request = {
                "client_order_id": f"qos-{event_id}-{int(_utcnow().timestamp())}",
                "event_id": event_id,
                "account_id": config.account_id,
                "symbol": trade.symbol,
                "order_side": "BUY",
                "order_type": "LIMIT",
                "requested_quantity": trade.quantity,
                "limit_price": trade.entry_price,
                "policy_hint": trade.policy_hint,
                "operation_profile": trade.operation_profile,
                "strategy_template": trade.strategy_template or trade.strategy_name,
                "strategy_action": trade.strategy_action,
                "planned_holding_minutes": trade.planned_holding_minutes,
            }
            adapter = _build_adapter(config)
            payload = _run_simulator_action(
                session=session,
                config=config,
                action_name="submit_event",
                action_fn=lambda: adapter.submit_order(order_request),
                fallback_message="外部模拟盘委托提交失败。",
            )
            now = _utcnow()
            order = BrokerSimulatorOrder(
                event_id=event_id,
                provider=config.provider,
                account_id=config.account_id,
                provider_order_id=_coerce_optional_str(
                    payload.get("provider_order_id")
                ),
                symbol=trade.symbol,
                strategy_template=trade.strategy_template or trade.strategy_name,
                operation_profile=trade.operation_profile,
                order_side=str(
                    payload.get("order_side") or order_request["order_side"]
                ),
                order_type=str(
                    payload.get("order_type") or order_request["order_type"]
                ),
                requested_quantity=int(
                    payload.get("requested_quantity")
                    or order_request["requested_quantity"]
                ),
                limit_price=_coerce_float(
                    payload.get("limit_price"), order_request["limit_price"]
                ),
                order_status=_normalize_order_status(
                    payload.get("order_status") or "submitted"
                ),
                filled_quantity=int(payload.get("filled_quantity") or 0),
                avg_fill_price=_coerce_optional_float(payload.get("avg_fill_price")),
                submitted_at=now,
                updated_at=now,
                note=_coerce_optional_str(
                    payload.get("note") or payload.get("message")
                ),
                raw_request=order_request,
                raw_response=payload,
            )
            session.add(order)
            config.connection_status = "ok"
            config.connection_error = None
            config.last_checked_at = now
            _record_connection_log(
                session,
                config,
                action="submit_event",
                status="success",
                message=f"事件 {event_id} 已提交到外部模拟盘。",
                created_at=now,
            )

            account_payload = payload.get("account")
            if isinstance(account_payload, dict):
                session.add(
                    BrokerSimulatorAccountSnapshot(
                        provider=config.provider,
                        account_id=config.account_id,
                        synced_at=now,
                        cash=_coerce_float(account_payload.get("cash")),
                        available_cash=_coerce_float(
                            account_payload.get("available_cash"),
                            account_payload.get("cash"),
                        ),
                        market_value=_coerce_float(account_payload.get("market_value")),
                        total_equity=_coerce_float(
                            account_payload.get("total_equity"),
                            account_payload.get("cash"),
                        ),
                        position_count=int(
                            account_payload.get("position_count")
                            or len(account_payload.get("positions") or [])
                        ),
                        positions=list(account_payload.get("positions") or []),
                        note=_coerce_optional_str(account_payload.get("note")),
                    )
                )

            session.commit()
            return SimulatorActionResponse(
                message="当前事件已提交到外部模拟盘。",
                state=_build_state(session),
                order=_to_order_response(order),
            )

    def set_trading_mode(self, payload: TradingModeRequest) -> SimulatorActionResponse:
        mode = payload.trading_mode.strip().lower()
        if mode not in TRADING_MODES:
            raise ValueError(f"不支持的交易模式：{mode}，可选值：{', '.join(TRADING_MODES)}")
        with SessionLocal() as session:
            config = _get_preferred_config(session)
            if config is None:
                config = _get_or_create_config(session, _SIMULATOR_PROVIDER)
            if mode == TRADING_MODE_AUTO:
                if not config.enabled:
                    raise ValueError("切换到自动模式前，请先启用仿真交易接入并配置 MyQuant 连接。")
                if not config.api_token:
                    raise ValueError("切换到自动模式前，请先配置 API Token。")
            config.trading_mode = mode
            if payload.auto_max_amount is not None:
                config.auto_max_amount = payload.auto_max_amount
            if payload.auto_max_daily_trades is not None:
                config.auto_max_daily_trades = payload.auto_max_daily_trades
            if payload.auto_max_position_pct is not None:
                config.auto_max_position_pct = payload.auto_max_position_pct
            _record_connection_log(
                session,
                config,
                action="set_trading_mode",
                status="success",
                message=f"交易模式已切换为：{mode}。",
            )
            session.commit()
            return SimulatorActionResponse(
                message=f"交易模式已切换为：{mode}。",
                state=_build_state(session),
            )

    def get_event_order(self, event_id: int) -> SimulatorEventOrderResponse:
        with SessionLocal() as session:
            order = _get_latest_event_order(session, event_id)
            config = _get_preferred_config(session)
            if config is not None:
                order = _refresh_order_from_adapter(session, config, order)
                if session.dirty:
                    session.commit()
            return SimulatorEventOrderResponse(
                event_id=event_id, order=_to_order_response(order)
            )


class HttpSimulatorAdapter:
    def __init__(self, config: BrokerSimulatorConfig) -> None:
        self._config = config

    def sync_account(self) -> dict:
        return self.fetch_account()

    def fetch_account(self) -> dict:
        query = parse.urlencode({"account_id": self._config.account_id})
        return self._request_json("GET", f"/account?{query}")

    def fetch_session(self) -> dict | None:
        query = parse.urlencode({"account_id": self._config.account_id})
        try:
            return self._request_json("GET", f"/session?{query}")
        except ValueError as exc:
            message = str(exc)
            if "404" in message or "No active gmtrade session" in message:
                return None
            return {
                "state": "error",
                "last_error": message,
                "last_synced_at": None,
                "has_snapshot": None,
            }

    def submit_order(self, payload: dict) -> dict:
        return self._request_json("POST", "/orders", payload)

    def query_order(
        self,
        *,
        provider_order_id: str | None = None,
        symbol: str | None = None,
    ) -> dict | None:
        query_payload = {"account_id": self._config.account_id}
        if provider_order_id:
            query_payload["provider_order_id"] = provider_order_id
        if symbol:
            query_payload["symbol"] = symbol
        query = parse.urlencode(query_payload)
        try:
            payload = self._request_json("GET", f"/orders/query?{query}")
        except ValueError as exc:
            message = str(exc)
            if "404" in message or "No gmtrade order found" in message:
                return None
            raise
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list) or not items:
            return None
        return items[0] if isinstance(items[0], dict) else None

    def _request_json(
        self, method: str, path: str, payload: dict | None = None
    ) -> dict:
        base_url = _normalize_simulator_base_url(self._config.base_url)
        url = f"{base_url}{path}"
        headers = {"Accept": "application/json"}
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        if self._config.api_token:
            headers["Authorization"] = f"Bearer {self._config.api_token}"

        req = request.Request(url, data=data, headers=headers, method=method)
        try:
            with request.urlopen(req, timeout=_HTTP_TIMEOUT_SECONDS) as response:
                body = response.read().decode("utf-8")
                if not body:
                    return {}
                return json.loads(body)
        except error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="ignore")
            raise ValueError(detail or f"外部模拟盘请求失败: {exc.code}") from exc
        except error.URLError as exc:
            raise ValueError(f"外部模拟盘连接失败: {exc.reason}") from exc
        except json.JSONDecodeError as exc:
            raise ValueError("外部模拟盘返回了无法解析的 JSON。") from exc


class GmTradeSimulatorAdapter:
    def __init__(self, config: BrokerSimulatorConfig) -> None:
        self._config = config

    def sync_account(self) -> dict:
        return self.fetch_account()

    def fetch_account(self) -> dict:
        api = self._login()
        cash = _as_plain_object(api["get_cash"](api["account"]))
        positions = [
            _as_plain_object(item)
            for item in (api["get_positions"](api["account"]) or [])
        ]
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
            "account_id": self._config.account_id,
            "cash": account_cash,
            "available_cash": available_cash,
            "market_value": market_value,
            "total_equity": total_equity,
            "position_count": len(positions),
            "positions": positions,
            "note": "来自掘金仿真 gmtrade 账户同步。",
        }

    def submit_order(self, payload: dict) -> dict:
        api = self._login()
        orders = api["order_volume"](
            symbol=_normalize_gm_symbol(str(payload.get("symbol") or "")),
            volume=int(payload.get("requested_quantity") or 0),
            side=api["OrderSide_Buy"]
            if str(payload.get("order_side", "BUY")).upper() == "BUY"
            else api["OrderSide_Sell"],
            order_type=api["OrderType_Limit"]
            if str(payload.get("order_type", "LIMIT")).upper() == "LIMIT"
            else api["OrderType_Market"],
            position_effect=api["PositionEffect_Open"]
            if str(payload.get("order_side", "BUY")).upper() == "BUY"
            else api["PositionEffect_Close"],
            price=float(payload.get("limit_price") or 0),
            account=api["account"],
        )
        order = _as_plain_object(
            orders[0] if isinstance(orders, list) and orders else orders
        )
        account = self.fetch_account()
        return {
            "provider_order_id": order.get("cl_ord_id")
            or order.get("order_id")
            or order.get("ord_no"),
            "order_side": payload.get("order_side", "BUY"),
            "order_type": payload.get("order_type", "LIMIT"),
            "requested_quantity": order.get("volume")
            or payload.get("requested_quantity", 0),
            "limit_price": order.get("price") or payload.get("limit_price"),
            "order_status": order.get("status")
            or order.get("order_status")
            or "submitted",
            "filled_quantity": order.get("filled_volume")
            or order.get("filled_quantity")
            or 0,
            "avg_fill_price": order.get("filled_vwap") or order.get("avg_fill_price"),
            "message": "gmtrade 仿真委托已提交。",
            "account": account,
        }

    def query_order(
        self,
        *,
        provider_order_id: str | None = None,
        symbol: str | None = None,
    ) -> dict | None:
        return None

    def _login(self) -> dict:
        if not self._config.api_token:
            raise ValueError("掘金仿真需要先配置 API Token。")
        try:
            gm_api = import_module("gmtrade.api")
        except ImportError as exc:
            raise ValueError(
                "当前环境未安装 gmtrade；且其官方 wheel 目前仅覆盖到 Python 3.10。"
                "当前主项目是 Python 3.13，建议把 gmtrade 跑在独立 bridge/兼容环境中，"
                "或切换到通用 HTTP 模拟盘适配器。"
            ) from exc

        get_positions = getattr(gm_api, "get_positions", None)
        if get_positions is None:
            get_positions = getattr(gm_api, "get_position", None)
        if get_positions is None:
            raise ValueError("当前 gmtrade SDK 缺少 get_positions/get_position 接口。")

        endpoint = _normalize_gm_endpoint(
            _normalize_simulator_base_url(self._config.base_url)
        )
        gm_api.set_token(self._config.api_token)
        gm_api.set_endpoint(endpoint)
        account = gm_api.account(account_id=self._config.account_id, account_alias="")
        gm_api.login(account)
        return {
            "account": account,
            "get_cash": gm_api.get_cash,
            "get_positions": get_positions,
            "order_volume": gm_api.order_volume,
            "OrderSide_Buy": gm_api.OrderSide_Buy,
            "OrderSide_Sell": gm_api.OrderSide_Sell,
            "OrderType_Limit": gm_api.OrderType_Limit,
            "OrderType_Market": gm_api.OrderType_Market,
            "PositionEffect_Open": gm_api.PositionEffect_Open,
            "PositionEffect_Close": gm_api.PositionEffect_Close,
        }


def _get_or_create_config(session, provider: str) -> BrokerSimulatorConfig:
    config = session.execute(
        select(BrokerSimulatorConfig)
        .where(BrokerSimulatorConfig.provider == provider)
        .order_by(desc(BrokerSimulatorConfig.id))
        .limit(1)
    ).scalar_one_or_none()
    if config is None:
        config = BrokerSimulatorConfig(
            provider=provider,
            base_url="",
            account_id="",
            enabled=False,
        )
        session.add(config)
        session.flush()
    return config


def _require_enabled_config(session) -> BrokerSimulatorConfig:
    _purge_legacy_simulator_data(session)
    config = session.execute(
        select(BrokerSimulatorConfig)
        .where(BrokerSimulatorConfig.enabled.is_(True))
        .order_by(desc(BrokerSimulatorConfig.id))
        .limit(1)
    ).scalar_one_or_none()
    if config is None or not config.enabled:
        raise ValueError("仿真交易接入未开启。")
    if not config.account_id:
        raise ValueError("仿真交易接入未开启：缺少账户 ID。")
    if not _normalize_simulator_base_url(config.base_url):
        raise ValueError("仿真交易接入未开启：缺少服务器地址。")
    if not config.api_token:
        raise ValueError("仿真交易接入未开启：缺少 API Token。")
    return config


def _get_preferred_config(session) -> BrokerSimulatorConfig | None:
    return session.execute(
        select(BrokerSimulatorConfig)
        .order_by(desc(BrokerSimulatorConfig.enabled), desc(BrokerSimulatorConfig.id))
        .limit(1)
    ).scalar_one_or_none()


def _build_adapter(config: BrokerSimulatorConfig):
    if config.provider == _SIMULATOR_PROVIDER:
        if _should_use_http_bridge_for_gmtrade(config):
            return HttpSimulatorAdapter(config)
        return GmTradeSimulatorAdapter(config)
    return HttpSimulatorAdapter(config)


def _should_use_http_bridge_for_gmtrade(config: BrokerSimulatorConfig) -> bool:
    base_url = _normalize_simulator_base_url(config.base_url)
    if not _is_http_base_url(base_url):
        return False
    return not _is_gmtrade_available()


def _is_http_base_url(value: str) -> bool:
    normalized = value.strip().lower()
    return normalized.startswith("http://") or normalized.startswith("https://")


def _is_gmtrade_available() -> bool:
    try:
        import_module("gmtrade.api")
        return True
    except ImportError:
        return False


def _build_state(session) -> SimulatorStateResponse:
    _purge_legacy_simulator_data(session)
    config = _get_preferred_config(session)
    account = None
    bridge_session = None
    if config is not None:
        account = session.execute(
            select(BrokerSimulatorAccountSnapshot)
            .where(
                BrokerSimulatorAccountSnapshot.provider == config.provider,
                BrokerSimulatorAccountSnapshot.account_id == config.account_id,
            )
            .order_by(
                desc(BrokerSimulatorAccountSnapshot.synced_at),
                desc(BrokerSimulatorAccountSnapshot.id),
            )
            .limit(1)
        ).scalar_one_or_none()
        if config.enabled and _should_use_http_bridge_for_gmtrade(config):
            try:
                bridge_session = HttpSimulatorAdapter(config).fetch_session()
            except Exception:
                bridge_session = {
                    "state": "error",
                    "last_error": "bridge session 状态读取失败。",
                    "last_synced_at": None,
                    "has_snapshot": None,
                }
    trading_mode = config.trading_mode if config is not None else TRADING_MODE_MANUAL
    return SimulatorStateResponse(
        config=_to_config_response(config, bridge_session=bridge_session),
        account=_to_account_response(account),
        trading_mode=trading_mode,
    )


def _get_latest_event_order(session, event_id: int) -> BrokerSimulatorOrder | None:
    return session.execute(
        select(BrokerSimulatorOrder)
        .where(BrokerSimulatorOrder.event_id == event_id)
        .order_by(
            desc(BrokerSimulatorOrder.submitted_at), desc(BrokerSimulatorOrder.id)
        )
        .limit(1)
    ).scalar_one_or_none()


def _can_refresh_order_status(order: BrokerSimulatorOrder | None) -> bool:
    if order is None:
        return False
    status = _normalize_order_status(order.order_status)
    return status in {
        "submitted",
        "pending_new",
        "partially_filled",
        "pending_cancel",
        "pending_trigger",
        "triggered",
    }


def _refresh_order_from_adapter(
    session,
    config: BrokerSimulatorConfig,
    order: BrokerSimulatorOrder | None,
) -> BrokerSimulatorOrder | None:
    if not config.enabled or not _should_use_http_bridge_for_gmtrade(config):
        return order
    if not _can_refresh_order_status(order):
        return order
    if not order or not order.provider_order_id:
        return order

    adapter = HttpSimulatorAdapter(config)
    try:
        payload = adapter.query_order(
            provider_order_id=order.provider_order_id,
            symbol=order.symbol,
        )
    except Exception:
        return order
    if not isinstance(payload, dict):
        raw_response = dict(order.raw_response or {})
        quote_validation_status = _coerce_optional_str(
            raw_response.get("quote_validation_status")
        )
        if (
            quote_validation_status == "warning_only"
            and not _normalize_order_status(order.order_status) == "rejected"
        ):
            fallback_note = (
                "当前委托提交时未完成合法价校验；外部交易端当前也未返回可追溯的委托记录，"
                "请以本地已落库结果为准。"
            )
            if order.note != fallback_note:
                order.note = fallback_note[:255]
                order.updated_at = _utcnow()
        return order

    next_status = _normalize_order_status(
        payload.get("order_status") or order.order_status
    )
    next_filled_quantity = int(
        payload.get("filled_quantity")
        or payload.get("filled_volume")
        or order.filled_quantity
        or 0
    )
    next_avg_fill_price = _coerce_optional_float(
        payload.get("avg_fill_price") or payload.get("filled_vwap")
    )
    next_limit_price = _coerce_optional_float(payload.get("limit_price"))
    next_note = _coerce_optional_str(
        payload.get("note") or payload.get("ord_rej_reason_detail") or order.note
    )

    changed = False
    if order.order_status != next_status:
        order.order_status = next_status
        changed = True
    if order.filled_quantity != next_filled_quantity:
        order.filled_quantity = next_filled_quantity
        changed = True
    if next_avg_fill_price is not None and order.avg_fill_price != next_avg_fill_price:
        order.avg_fill_price = next_avg_fill_price
        changed = True
    if next_limit_price is not None and order.limit_price != next_limit_price:
        order.limit_price = next_limit_price
        changed = True
    if next_note and order.note != next_note:
        order.note = next_note[:255]
        changed = True

    if changed:
        raw_response = dict(order.raw_response or {})
        raw_response["status_query"] = payload
        order.raw_response = raw_response
        order.updated_at = _utcnow()
    return order


def _list_connection_logs(session, limit: int) -> list[BrokerSimulatorConnectionLog]:
    normalized_limit = _normalize_limit(limit)
    config = _get_preferred_config(session)
    query = select(BrokerSimulatorConnectionLog)
    if config is not None:
        query = query.where(BrokerSimulatorConnectionLog.provider == config.provider)
        if config.account_id:
            query = query.where(
                BrokerSimulatorConnectionLog.account_id == config.account_id
            )
    return (
        session.execute(
            query.order_by(
                desc(BrokerSimulatorConnectionLog.created_at),
                desc(BrokerSimulatorConnectionLog.id),
            ).limit(normalized_limit)
        )
        .scalars()
        .all()
    )


def _list_order_history(session, limit: int) -> list[BrokerSimulatorOrder]:
    normalized_limit = _normalize_limit(limit)
    config = _get_preferred_config(session)
    query = select(BrokerSimulatorOrder)
    if config is not None:
        query = query.where(BrokerSimulatorOrder.provider == config.provider)
        if config.account_id:
            query = query.where(BrokerSimulatorOrder.account_id == config.account_id)
    items = (
        session.execute(
            query.order_by(
                desc(BrokerSimulatorOrder.submitted_at),
                desc(BrokerSimulatorOrder.id),
            ).limit(normalized_limit)
        )
        .scalars()
        .all()
    )
    if config is None:
        return items
    refreshed_items = []
    for item in items:
        refreshed = _refresh_order_from_adapter(session, config, item)
        refreshed_items.append(refreshed)
    if session.dirty:
        session.commit()
    return refreshed_items


def _to_config_response(
    config: BrokerSimulatorConfig | None,
    bridge_session: dict | None = None,
) -> SimulatorConfigResponse | None:
    if config is None:
        return None
    base_url = _normalize_simulator_base_url(config.base_url)
    token_mask = None
    if config.api_token:
        token_mask = (
            f"***{config.api_token[-4:]}" if len(config.api_token) >= 4 else "***"
        )
    return SimulatorConfigResponse(
        provider=config.provider,
        base_url=base_url,
        account_id=config.account_id,
        enabled=config.enabled,
        trading_mode=config.trading_mode or TRADING_MODE_MANUAL,
        auto_max_amount=config.auto_max_amount,
        auto_max_daily_trades=config.auto_max_daily_trades,
        auto_max_position_pct=config.auto_max_position_pct,
        api_token_masked=token_mask,
        connection_status=config.connection_status,
        connection_error=config.connection_error,
        last_checked_at=_format_dt(config.last_checked_at),
        bridge_session_state=_coerce_optional_str(
            bridge_session.get("state") if bridge_session else None
        ),
        bridge_session_error=_coerce_optional_str(
            bridge_session.get("last_error") if bridge_session else None
        ),
        bridge_session_last_synced_at=_format_dt(
            _parse_bridge_datetime(
                bridge_session.get("last_synced_at") if bridge_session else None
            )
        ),
        bridge_session_has_snapshot=(
            bool(bridge_session.get("has_snapshot"))
            if bridge_session and bridge_session.get("has_snapshot") is not None
            else None
        ),
    )


def _to_account_response(
    snapshot: BrokerSimulatorAccountSnapshot | None,
) -> SimulatorAccountSnapshotResponse | None:
    if snapshot is None:
        return None
    return SimulatorAccountSnapshotResponse(
        provider=snapshot.provider,
        account_id=snapshot.account_id,
        synced_at=_format_dt(snapshot.synced_at) or "",
        cash=snapshot.cash,
        available_cash=snapshot.available_cash,
        market_value=snapshot.market_value,
        total_equity=snapshot.total_equity,
        position_count=snapshot.position_count,
        positions=list(snapshot.positions or []),
        note=snapshot.note,
    )


def _to_order_response(
    order: BrokerSimulatorOrder | None,
) -> SimulatorOrderSnapshotResponse | None:
    if order is None:
        return None
    raw_response = dict(order.raw_response or {})
    return SimulatorOrderSnapshotResponse(
        event_id=order.event_id,
        symbol=order.symbol,
        strategy_template=order.strategy_template,
        operation_profile=order.operation_profile,
        strategy_id=order.strategy_id,
        trigger_event_type=order.trigger_event_type,
        order_side=order.order_side,
        order_type=order.order_type,
        requested_quantity=order.requested_quantity,
        limit_price=order.limit_price,
        order_status=_normalize_order_status(order.order_status),
        provider_order_id=order.provider_order_id,
        filled_quantity=order.filled_quantity,
        avg_fill_price=order.avg_fill_price,
        submitted_at=_format_dt(order.submitted_at) or "",
        updated_at=_format_dt(order.updated_at),
        note=order.note,
        quote_validation_status=_coerce_optional_str(
            raw_response.get("quote_validation_status")
        ),
        quote_warning=_coerce_optional_str(raw_response.get("quote_warning")),
    )


def _to_connection_log_response(
    log: BrokerSimulatorConnectionLog,
) -> SimulatorConnectionLogResponse:
    return SimulatorConnectionLogResponse(
        provider=log.provider,
        account_id=log.account_id,
        action=log.action,
        status=log.status,
        message=log.message,
        created_at=_format_dt(log.created_at) or "",
    )


def _coerce_float(value, fallback: float | None = 0.0) -> float:
    candidate = value if value is not None else fallback
    if candidate is None:
        return 0.0
    return float(candidate)


def _coerce_optional_float(value) -> float | None:
    if value is None:
        return None
    return float(value)


def _coerce_optional_str(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_order_status(value) -> str:
    text = str(value or "").strip()
    if not text:
        return "submitted"

    normalized = text.lower().replace("-", "_").replace(" ", "_")
    if normalized in _ORDER_STATUS_MAP.values():
        return normalized
    return _ORDER_STATUS_MAP.get(normalized, text)


def _normalize_historical_order_statuses(session) -> None:
    orders = session.execute(select(BrokerSimulatorOrder)).scalars().all()
    for order in orders:
        normalized = _normalize_order_status(order.order_status)
        if order.order_status != normalized:
            order.order_status = normalized


def _normalize_provider(_: str | None) -> str:
    return _SIMULATOR_PROVIDER


def _normalize_simulator_base_url(value: str | None) -> str:
    return str(value or "").strip().rstrip("/")


def _purge_legacy_simulator_data(session) -> None:
    legacy_config_filters = [
        BrokerSimulatorConfig.account_id.in_(_LEGACY_SIMULATOR_ACCOUNT_IDS),
        *[
            BrokerSimulatorConfig.base_url.ilike(pattern)
            for pattern in _LEGACY_SIMULATOR_BASE_URL_PATTERNS
        ],
    ]

    legacy_configs = (
        session.execute(
            select(BrokerSimulatorConfig).where(or_(*legacy_config_filters))
        )
        .scalars()
        .all()
    )

    if not legacy_configs:
        return

    legacy_accounts = {
        config.account_id
        for config in legacy_configs
        if config.account_id and config.account_id.strip()
    }
    legacy_providers = {config.provider for config in legacy_configs if config.provider}
    legacy_accounts.update(_LEGACY_SIMULATOR_ACCOUNT_IDS)

    session.execute(
        delete(BrokerSimulatorConnectionLog).where(
            or_(
                BrokerSimulatorConnectionLog.account_id.in_(legacy_accounts),
                BrokerSimulatorConnectionLog.provider.in_(legacy_providers),
            )
        )
    )
    session.execute(
        delete(BrokerSimulatorAccountSnapshot).where(
            or_(
                BrokerSimulatorAccountSnapshot.account_id.in_(legacy_accounts),
                BrokerSimulatorAccountSnapshot.provider.in_(legacy_providers),
            )
        )
    )
    session.execute(
        delete(BrokerSimulatorOrder).where(
            or_(
                BrokerSimulatorOrder.account_id.in_(legacy_accounts),
                BrokerSimulatorOrder.provider.in_(legacy_providers),
            )
        )
    )
    for config in legacy_configs:
        session.delete(config)


def _normalize_limit(value: int, default: int = 10, max_limit: int = 50) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(number, max_limit))


def _record_connection_log(
    session,
    config: BrokerSimulatorConfig,
    action: str,
    status: str,
    message: str,
    created_at: datetime | None = None,
) -> None:
    session.add(
        BrokerSimulatorConnectionLog(
            provider=config.provider,
            account_id=config.account_id or None,
            action=action,
            status=status,
            message=message[:255],
            created_at=created_at or _utcnow(),
        )
    )


def _record_connection_failure(
    session, config: BrokerSimulatorConfig, action_name: str, message: str
) -> None:
    config.connection_status = "error"
    config.connection_error = _coerce_optional_str(message[:255])
    config.last_checked_at = _utcnow()
    _record_connection_log(
        session,
        config,
        action=action_name,
        status="error",
        message=message,
        created_at=config.last_checked_at,
    )
    session.commit()


def _run_simulator_action(
    session,
    config: BrokerSimulatorConfig,
    action_name: str,
    action_fn,
    fallback_message: str,
):
    try:
        return action_fn()
    except ValueError as exc:
        _record_connection_failure(session, config, action_name, str(exc))
        raise ValueError(str(exc)) from exc
    except Exception as exc:
        message = _coerce_optional_str(str(exc)) or fallback_message
        _record_connection_failure(session, config, action_name, message)
        raise ValueError(message) from exc


def _to_json_safe(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return _to_json_safe(value.value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {str(key): _to_json_safe(val) for key, val in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_json_safe(item) for item in value]
    if hasattr(value, "ListFields") and hasattr(value, "DESCRIPTOR"):
        fields = {}
        for descriptor, field_value in value.ListFields():
            fields[str(descriptor.name)] = _to_json_safe(field_value)
        return fields
    if hasattr(value, "__dict__"):
        return {
            str(key): _to_json_safe(val)
            for key, val in vars(value).items()
            if not key.startswith("_") and not callable(val)
        }
    return str(value)


def _as_plain_object(value):
    if value is None:
        return {}
    if isinstance(value, dict):
        normalized = _to_json_safe(value)
        return normalized if isinstance(normalized, dict) else {}
    if hasattr(value, "ListFields") and hasattr(value, "DESCRIPTOR"):
        normalized = _to_json_safe(value)
        return normalized if isinstance(normalized, dict) else {}
    if hasattr(value, "__dict__"):
        normalized = _to_json_safe(value)
        return normalized if isinstance(normalized, dict) else {}
    return {}


def _normalize_gm_endpoint(value: str) -> str:
    endpoint = value.strip()
    if endpoint.startswith("http://"):
        return endpoint[len("http://") :]
    if endpoint.startswith("https://"):
        return endpoint[len("https://") :]
    return endpoint


def _normalize_gm_symbol(value: str) -> str:
    if value.endswith(".SH"):
        return f"SHSE.{value[:-3]}"
    if value.endswith(".SZ"):
        return f"SZSE.{value[:-3]}"
    return value


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _format_dt(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _parse_bridge_datetime(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None
