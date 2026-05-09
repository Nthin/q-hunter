"""雪球低频增强数据 provider。"""

from __future__ import annotations

import threading
import time
from datetime import date
from typing import Any, Mapping

import requests

from app.services.data.provider_base import ProviderResult, ProviderStatus

_XUEQIU_REFERER = "https://xueqiu.com/hq"
_XUEQIU_WARMUP_URL = "https://xueqiu.com/hq"
_XUEQIU_HOT_STOCK_URL = "https://stock.xueqiu.com/v5/stock/hot_stock/list.json"
_XUEQIU_SCREENER_URL = "https://stock.xueqiu.com/v5/stock/screener/quote/list.json"
# 北向标的级候选接口（qh 实测前为待验证集合）：
# - /hsgt/top_list.json 为沪深港通标的持股列表（按 market 聚合），主候选；
# - /hsgt/sbjy_list.json 为沪/深股通每日统计总量，仅兜底补全 snapshot_date。
# 雪球接口非官方无 SLA，本 provider 只取标的级数据并严格按 stock_hsgt_hold_stock_em
# 契约产出（代码 → 净买入万元，value_unit="10000_cny"），schema 漂移 / 单位漂移
# 时立即返回 MISSING_DATA(schema_drift)，不做隐式单位换算。
_XUEQIU_HSGT_TOP_LIST_URL = "https://stock.xueqiu.com/v5/stock/hsgt/top_list.json"
_SCREENER_SHARE_FIELDS = (
    "total_shares",
    "float_shares",
    "float_market_capital",
    "current",
    "pe_ttm",
    "pb",
    "ps_ttm",
    "ps",  # 雪球 screener 实际字段名（API 返回 ps，不带 _ttm 后缀）
)


class XueqiuProvider:
    provider_name = "xueqiu"

    def __init__(
        self,
        *,
        timeout: float = 8.0,
        warm_ttl_seconds: int = 15 * 60,
        cache_ttl_seconds: int = 15 * 60,
        failure_threshold: int = 2,
        recovery_interval_seconds: int = 15 * 60,
    ) -> None:
        self._timeout = timeout
        self._warm_ttl_seconds = max(60, int(warm_ttl_seconds))
        self._cache_ttl_seconds = max(60, int(cache_ttl_seconds))
        self._failure_threshold = max(1, int(failure_threshold))
        self._recovery_interval_seconds = max(60, int(recovery_interval_seconds))
        self._session = requests.Session()
        self._lock = threading.Lock()
        self._cache: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
        self._failure_count = 0
        self._unhealthy = False
        self._last_health_check_at = 0.0
        self._warmed_until = 0.0

    @staticmethod
    def _default_headers() -> dict[str, str]:
        return {
            "User-Agent": "Mozilla/5.0",
            "Referer": _XUEQIU_REFERER,
            "Accept": "application/json,text/plain,*/*",
        }

    @staticmethod
    def _normalize_symbol(symbol: Any) -> str:
        raw = str(symbol or "").strip().upper()
        for prefix in ("SH", "SZ", "BJ"):
            raw = raw.replace(prefix, "")
        raw = raw.replace(".", "")
        digits = "".join(ch for ch in raw if ch.isdigit())
        if not digits:
            return ""
        return digits[-6:].zfill(6)

    @staticmethod
    def _build_rank_score_map(items: list[Mapping[str, Any]]) -> dict[str, float]:
        ranked_symbols: list[str] = []
        seen: set[str] = set()
        for item in items:
            symbol = XueqiuProvider._normalize_symbol(item.get("symbol"))
            if len(symbol) != 6 or not symbol.isdigit() or symbol in seen:
                continue
            seen.add(symbol)
            ranked_symbols.append(symbol)

        total = len(ranked_symbols)
        if total <= 0:
            return {}
        return {
            symbol: round((total - idx) / total, 4)
            for idx, symbol in enumerate(ranked_symbols)
        }

    @staticmethod
    def _safe_float(value: Any) -> float | None:
        if value is None:
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        if parsed != parsed:
            return None
        return parsed

    @classmethod
    def _normalize_screener_share_row(
        cls,
        item: Mapping[str, Any],
    ) -> tuple[dict[str, Any] | None, str | None]:
        symbol = cls._normalize_symbol(item.get("symbol"))
        if len(symbol) != 6 or not symbol.isdigit():
            return None, "invalid_symbol"

        total_shares = cls._safe_float(item.get("total_shares"))
        float_shares = cls._safe_float(item.get("float_shares"))
        if total_shares is None or total_shares <= 0:
            return None, "invalid_total_shares"
        if float_shares is None or float_shares <= 0:
            return None, "invalid_float_shares"
        if total_shares < float_shares:
            return None, "total_less_than_float"

        current = cls._safe_float(item.get("current"))
        float_market_capital = cls._safe_float(item.get("float_market_capital"))
        if current is not None and float_market_capital is not None:
            if current <= 0 or float_market_capital <= 0:
                return None, "invalid_float_market_capital"
            expected = float_shares * current
            relative_error = abs(expected - float_market_capital) / float_market_capital
            if relative_error > 0.03:
                return None, "float_market_capital_mismatch"

        pe_ttm = cls._safe_float(item.get("pe_ttm"))
        pb = cls._safe_float(item.get("pb"))
        # 雪球 screener API 实际返回字段名为 "ps"（非 "ps_ttm"），兼容两者
        ps_ttm = cls._safe_float(item.get("ps_ttm") or item.get("ps"))

        return {
            "symbol": symbol,
            "total_shares": total_shares,
            "float_shares": float_shares,
            "pe_ttm": pe_ttm if pe_ttm and pe_ttm > 0 else None,
            "pb": pb if pb and pb > 0 else None,
            "ps_ttm": ps_ttm if ps_ttm and ps_ttm > 0 else None,
            "source": cls.provider_name,
        }, None

    def _can_attempt_request(self) -> bool:
        if not self._unhealthy:
            return True
        return (
            time.monotonic() - self._last_health_check_at
        ) >= self._recovery_interval_seconds

    def _record_failure(self) -> None:
        self._failure_count += 1
        if self._failure_count >= self._failure_threshold:
            self._unhealthy = True
            self._last_health_check_at = time.monotonic()

    def _record_success(self) -> None:
        self._failure_count = 0
        self._unhealthy = False
        self._last_health_check_at = 0.0

    def _get_cached(self, cache_key: tuple[Any, ...]) -> dict[str, Any] | None:
        cached = self._cache.get(cache_key)
        if cached is None:
            return None
        expire_ts, payload = cached
        if time.time() >= expire_ts:
            self._cache.pop(cache_key, None)
            return None
        return payload

    def _set_cached(self, cache_key: tuple[Any, ...], payload: dict[str, Any]) -> None:
        self._cache[cache_key] = (time.time() + self._cache_ttl_seconds, payload)

    def _ensure_ready_session(self, *, force: bool = False) -> None:
        if not force and time.monotonic() < self._warmed_until:
            return
        response = self._session.get(
            _XUEQIU_WARMUP_URL,
            headers=self._default_headers(),
            timeout=self._timeout,
        )
        response.raise_for_status()
        if not self._session.cookies:
            raise RuntimeError("雪球 /hq 预热后未获得 cookie")
        self._warmed_until = time.monotonic() + self._warm_ttl_seconds

    def _request_json(
        self,
        url: str,
        *,
        params: Mapping[str, Any],
        force_rewarm: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self._ensure_ready_session(force=force_rewarm)
            response = self._session.get(
                url,
                params=dict(params),
                headers=self._default_headers(),
                timeout=self._timeout,
            )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("雪球响应不是 JSON object")
        return payload

    def _get_json(self, url: str, *, params: Mapping[str, Any]) -> dict[str, Any]:
        cache_key = (url, tuple(sorted((str(k), str(v)) for k, v in params.items())))
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached
        if not self._can_attempt_request():
            raise RuntimeError("雪球 provider 短熔断中")
        try:
            payload = self._request_json(url, params=params)
            if payload.get("error_code") == 400016:
                payload = self._request_json(url, params=params, force_rewarm=True)
            if payload.get("error_code") not in (0, None):
                raise RuntimeError(
                    f"雪球接口返回 error_code={payload.get('error_code')}"
                )
            self._record_success()
            self._set_cached(cache_key, payload)
            return payload
        except Exception:
            self._record_failure()
            raise

    def get_hot_stock_rank_map(
        self,
        *,
        size: int = 100,
        rank_type: int = 10,
    ) -> ProviderResult:
        query = {
            "provider": self.provider_name,
            "endpoint": "hot_stock",
            "size": size,
            "rank_type": rank_type,
        }
        try:
            payload = self._get_json(
                _XUEQIU_HOT_STOCK_URL,
                params={"size": size, "_type": rank_type, "type": rank_type},
            )
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message=str(exc),
                degrade_reason="雪球 hot_stock 不可用",
            )

        data = payload.get("data") if isinstance(payload, dict) else None
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="雪球 hot_stock 未返回榜单",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data={"items": items, "score_by_symbol": self._build_rank_score_map(items)},
            query_info=query,
        )

    def get_screener_rank_map(
        self,
        *,
        page: int = 1,
        size: int = 300,
        order: str = "desc",
        order_by: str = "percent",
        market: str = "CN",
        market_type: str = "sh_sz",
    ) -> ProviderResult:
        query = {
            "provider": self.provider_name,
            "endpoint": "screener",
            "page": page,
            "size": size,
            "order": order,
            "order_by": order_by,
            "market": market,
            "type": market_type,
        }
        try:
            payload = self._get_json(
                _XUEQIU_SCREENER_URL,
                params={
                    "page": page,
                    "size": size,
                    "order": order,
                    "order_by": order_by,
                    "market": market,
                    "type": market_type,
                },
            )
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message=str(exc),
                degrade_reason="雪球 screener 不可用",
            )

        data = payload.get("data") if isinstance(payload, dict) else None
        items = data.get("list") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="雪球 screener 未返回候选列表",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data={"items": items, "score_by_symbol": self._build_rank_score_map(items)},
            query_info=query,
        )

    def get_screener_share_records(
        self,
        *,
        page_size: int = 90,
        max_pages: int = 80,
        order: str = "asc",
        order_by: str = "symbol",
        market: str = "CN",
        market_type: str = "sh_sz",
        sleep_seconds: float = 0.2,
    ) -> ProviderResult:
        """分页获取雪球 screener 股本字段，返回已通过基本校验的记录。"""
        page_size = max(1, min(int(page_size), 300))
        max_pages = max(1, int(max_pages))
        query = {
            "provider": self.provider_name,
            "endpoint": "screener_share_records",
            "page_size": page_size,
            "max_pages": max_pages,
            "order": order,
            "order_by": order_by,
            "market": market,
            "type": market_type,
            "fields": list(_SCREENER_SHARE_FIELDS),
        }
        summary: dict[str, Any] = {
            "pages": 0,
            "fetched_rows": 0,
            "valid_records": 0,
            "skipped": 0,
            "errors": 0,
            "error_samples": [],
        }
        records_by_symbol: dict[str, dict[str, Any]] = {}

        try:
            for page in range(1, max_pages + 1):
                payload = self._get_json(
                    _XUEQIU_SCREENER_URL,
                    params={
                        "page": page,
                        "size": page_size,
                        "order": order,
                        "order_by": order_by,
                        "market": market,
                        "type": market_type,
                        "page_size": page_size,
                        "fields": ",".join(_SCREENER_SHARE_FIELDS),
                    },
                )
                data = payload.get("data") if isinstance(payload, dict) else None
                items = data.get("list") if isinstance(data, dict) else None
                if not isinstance(items, list) or not items:
                    break

                summary["pages"] += 1
                summary["fetched_rows"] += len(items)
                for item in items:
                    if not isinstance(item, Mapping):
                        summary["skipped"] += 1
                        continue
                    record, reason = self._normalize_screener_share_row(item)
                    if record is None:
                        summary["skipped"] += 1
                        if len(summary["error_samples"]) < 10:
                            summary["error_samples"].append(
                                {
                                    "symbol": item.get("symbol"),
                                    "reason": reason or "invalid_record",
                                }
                            )
                        continue
                    records_by_symbol[record["symbol"]] = record

                if len(items) < page_size:
                    break
                if sleep_seconds > 0:
                    time.sleep(sleep_seconds)
        except Exception as exc:
            summary["errors"] += 1
            summary["error_samples"].append(str(exc))
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                data={"records": list(records_by_symbol.values()), "summary": summary},
                query_info=query,
                error_message=str(exc),
                degrade_reason="雪球 screener 股本字段不可用",
            )

        summary["valid_records"] = len(records_by_symbol)
        if not records_by_symbol:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data={"records": [], "summary": summary},
                query_info=query,
                degrade_reason="雪球 screener 未返回有效股本字段",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data={"records": list(records_by_symbol.values()), "summary": summary},
            query_info=query,
        )

    def get_company_profile(self, *, symbol: str) -> ProviderResult:
        symbol_6 = self._normalize_symbol(symbol)
        if symbol_6.startswith(("6", "9")):
            prefixed_symbol = f"SH{symbol_6}"
        elif symbol_6.startswith(("0", "2", "3")):
            prefixed_symbol = f"SZ{symbol_6}"
        else:
            prefixed_symbol = symbol_6
        query = {
            "provider": self.provider_name,
            "endpoint": "company_profile",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        if not symbol_6:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="雪球 company_profile 未提供有效代码",
            )

        try:
            payload = self._get_json(
                "https://stock.xueqiu.com/v5/stock/f10/cn/company.json",
                params={"symbol": prefixed_symbol},
            )
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message=str(exc),
                degrade_reason="雪球 company_profile 不可用",
            )

        data = payload.get("data") if isinstance(payload, dict) else None
        company = data.get("company") if isinstance(data, dict) else None
        if not isinstance(company, dict):
            company = data if isinstance(data, dict) else None

        if not isinstance(company, dict):
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="雪球 company_profile 未返回公司信息",
            )

        listed_date = company.get("listed_date") or company.get("list_date")
        established_date = company.get("established_date") or company.get("found_date")
        if listed_date is None:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="雪球 company_profile 缺少上市日期",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data={
                "code": symbol_6,
                "listed_date": listed_date,
                "established_date": established_date,
                "source": self.provider_name,
            },
            query_info=query,
        )

    # ------------------------------------------------------------------
    # 北向标的级今日排行（P0 §2.1 a 整改，2026-05-09 新增）
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_hsgt_top_items(payload: Any) -> list[Mapping[str, Any]]:
        """从雪球 /hsgt/top_list.json 响应里抽取 item 列表。

        雪球该接口文档化程度低，observed 多种嵌套写法（``data.items`` /
        ``data.list`` / ``data.*_market.items``）。为最大兼容性，递归遍历
        ``data`` 节点，收集所有包含 ``symbol``（或 ``stock_symbol``）字段的
        mapping。实际 qh 实测后若 schema 稳定，可再精简。
        """

        def _walk(node: Any, acc: list[Mapping[str, Any]]) -> None:
            if isinstance(node, list):
                for child in node:
                    _walk(child, acc)
                return
            if isinstance(node, Mapping):
                if any(
                    isinstance(node.get(key), (str, int)) and node.get(key)
                    for key in ("symbol", "stock_symbol")
                ):
                    acc.append(node)
                    return
                for value in node.values():
                    _walk(value, acc)

        data = payload.get("data") if isinstance(payload, Mapping) else None
        collected: list[Mapping[str, Any]] = []
        _walk(data, collected)
        return collected

    @staticmethod
    def _extract_hsgt_net_buy_wan(item: Mapping[str, Any]) -> float | None:
        """从单条 hsgt top_list 记录里抽取 "今日净买入（万元）"。

        雪球实际字段名在 top_list 上下文里常见为：
        - ``net_amount``、``net_buy``、``net_inflow``（元 → 需换算万元）；
        - ``amount``（元 → 需换算万元）；
        - ``hold_value``（持仓市值，不是净买入，必须排除）。

        本方法仅取显式 "净" 字段；单位按雪球常用的 "元" 口径默认换算为万元
        （÷10000），qh 实测如发现单位已是万元则在 MarketFlowProvider 的 chain
        层通过 ``schema_drift`` 校验兜底，不在此处尝试自动嗅探单位。
        """
        for key in ("net_amount", "net_buy", "net_inflow"):
            if key not in item:
                continue
            raw = item.get(key)
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return None
            # 雪球 hsgt 接口净额惯例单位为元；换算为 AkShare stock_hsgt_hold_stock_em
            # 的 "10000_cny"（万元）契约。
            return value / 10000.0
        return None

    @staticmethod
    def _extract_hsgt_snapshot_date(
        payload: Any, items: list[Mapping[str, Any]]
    ) -> str | None:
        """抽取接口声明的 snapshot_date（ISO YYYY-MM-DD）。

        尝试顺序：``data.timestamp`` / ``data.date`` → 首条 item 的 ``date``
        / ``timestamp`` / ``trade_date`` 字段。失败返回 None，由上层按 lag 判定
        处理为 MISSING_DATA(snapshot_lag_too_large)。
        """

        def _to_iso(raw: Any) -> str | None:
            if raw is None:
                return None
            if isinstance(raw, (int, float)):
                try:
                    ts = float(raw)
                except (TypeError, ValueError):
                    return None
                # 判定毫秒 / 秒时间戳
                if ts > 1e12:
                    ts = ts / 1000.0
                try:
                    return date.fromtimestamp(ts).isoformat()
                except (OverflowError, OSError, ValueError):
                    return None
            text = str(raw).strip()
            if not text:
                return None
            if len(text) >= 10:
                head = text[:10].replace("/", "-")
                try:
                    return date.fromisoformat(head).isoformat()
                except ValueError:
                    pass
            digits = "".join(ch for ch in text if ch.isdigit())
            if len(digits) == 8:
                try:
                    return date(
                        int(digits[:4]), int(digits[4:6]), int(digits[6:8])
                    ).isoformat()
                except ValueError:
                    return None
            return None

        if isinstance(payload, Mapping):
            data = payload.get("data")
            if isinstance(data, Mapping):
                for key in ("timestamp", "date", "trade_date"):
                    candidate = _to_iso(data.get(key))
                    if candidate:
                        return candidate
        for item in items:
            for key in ("date", "trade_date", "timestamp"):
                candidate = _to_iso(item.get(key))
                if candidate:
                    return candidate
        return None

    def get_northbound_holdings_today_rank(
        self,
        *,
        max_lag_days: int = 7,
    ) -> ProviderResult:
        """获取北向资金标的级今日净买入（万元）。

        与 :meth:`MarketFlowProvider.get_northbound_holdings_today_rank` 契约
        完全一致：返回 ``data = dict[6位代码, float(净买入万元)]`` +
        ``query_info`` 含 ``snapshot_date / lag_days / row_count / value_unit`` /
        ``value_semantics``。

        失败分支与降级语义：
        - ``degrade_stage=circuit_breaker_open``：短熔断中，跳过本次请求；
        - ``degrade_stage=api_exception``：网络 / 401 / 400016 / JSON 解析失败；
        - ``degrade_stage=empty_response``：接口返回空响应体；
        - ``degrade_stage=schema_drift``：响应 shape 不符合预期（无 items / 字段
          全缺）；
        - ``degrade_stage=parsed_zero_rows``：items 存在但逐行解析后 0 行有效；
        - ``degrade_stage=snapshot_lag_too_large``：snapshot_date 与今日相差
          超过 ``max_lag_days``；未能解析 snapshot_date 亦按此处理（无法证明
          是今日数据，保守降级）。
        """
        query: dict[str, Any] = {
            "provider": self.provider_name,
            "endpoint": "hsgt_top_list",
            "value_unit": "10000_cny",
            "value_semantics": "today_net_buy_estimate",
            "max_lag_days": max_lag_days,
        }

        def _missing(
            *,
            stage: str,
            reason: str,
            extra: dict[str, Any] | None = None,
        ) -> ProviderResult:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={**query, "degrade_stage": stage, **(extra or {})},
                degrade_reason=reason,
            )

        if not self._can_attempt_request():
            return _missing(
                stage="circuit_breaker_open",
                reason="雪球 provider 短熔断中，跳过北向今日排行请求",
            )

        try:
            payload = self._get_json(
                _XUEQIU_HSGT_TOP_LIST_URL,
                params={"market": "北向", "type": "north", "size": 3000},
            )
        except Exception as exc:
            return _missing(
                stage="api_exception",
                reason=(
                    f"雪球北向 top_list 请求失败 | "
                    f"{type(exc).__name__}: {exc}"
                ),
                extra={
                    "exception_type": type(exc).__name__,
                    "exception_message": str(exc),
                },
            )

        if not isinstance(payload, Mapping) or not payload:
            return _missing(
                stage="empty_response",
                reason="雪球北向 top_list 返回空 / 非 JSON object",
            )

        items = self._extract_hsgt_top_items(payload)
        if not items:
            return _missing(
                stage="schema_drift",
                reason="雪球北向 top_list 响应无 items 节点 / 字段缺失",
                extra={
                    "payload_keys": sorted(
                        [str(k) for k in payload.keys()]
                    ),
                },
            )

        result_data: dict[str, float] = {}
        parsed_rows = 0
        for item in items:
            raw_code = item.get("symbol") or item.get("stock_symbol")
            code = self._normalize_symbol(raw_code)
            if len(code) != 6 or not code.isdigit():
                continue
            wan = self._extract_hsgt_net_buy_wan(item)
            if wan is None:
                continue
            parsed_rows += 1
            result_data[code] = float(wan)

        if not result_data:
            return _missing(
                stage="parsed_zero_rows",
                reason="雪球北向 top_list 解析 0 行有效记录",
                extra={
                    "item_count": len(items),
                    "parsed_rows": parsed_rows,
                },
            )

        snapshot_date = self._extract_hsgt_snapshot_date(payload, items)
        lag_days: int | None = None
        if snapshot_date:
            try:
                lag_days = (
                    date.today() - date.fromisoformat(snapshot_date)
                ).days
            except ValueError:
                lag_days = None
        if lag_days is None or lag_days > max_lag_days:
            return _missing(
                stage="snapshot_lag_too_large",
                reason=(
                    f"雪球北向 top_list snapshot_date={snapshot_date} "
                    f"lag_days={lag_days} 超过 {max_lag_days} 天"
                ),
                extra={
                    "snapshot_date": snapshot_date,
                    "lag_days": lag_days,
                    "row_count": len(items),
                    "stock_count": len(result_data),
                    "parsed_rows": parsed_rows,
                },
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data=result_data,
            query_info={
                **query,
                "snapshot_date": snapshot_date,
                "lag_days": lag_days,
                "row_count": len(items),
                "stock_count": len(result_data),
                "parsed_rows": parsed_rows,
            },
        )
