"""PyTDX 行情 provider。

作为盘中行情的备选数据源，提供：
- L1 快照
- 最近 1/5 分钟 K 线
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

import pandas as pd

from app.core.config import settings
from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.pytdx")

_MARKET_SH = 1
_MARKET_SZ = 0
_FREQ_TO_CATEGORY = {
    "1": 8,
    "1min": 8,
    "5": 0,
    "5min": 0,
}


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        value = text
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _market_for_symbol(symbol: str) -> int:
    code = str(symbol).strip().zfill(6)
    if code.startswith(("5", "6", "9")):
        return _MARKET_SH
    return _MARKET_SZ


class PytdxProvider:
    provider_name = "pytdx"

    def __init__(self) -> None:
        self._api = None
        self._connected_host: tuple[str, int] | None = None
        self._hosts: list[tuple[str, int]] | None = None
        self._failed_hosts: set[tuple[str, int]] = set()
        self._cooldown_until: float = 0.0
        self._cooldown_reason: str | None = None
        # 流通股本缓存: symbol -> (float_shares, expire_monotonic)
        self._float_shares_cache: dict[str, tuple[float, float]] = {}

    def is_enabled(self) -> bool:
        return settings.pytdx_enabled and bool(settings.pytdx_hosts.strip())

    def _all_hosts(self) -> list[tuple[str, int]]:
        """合并配置 hosts（优先）+ pytdx 内置 hosts，去重。"""
        seen: set[tuple[str, int]] = set()
        result: list[tuple[str, int]] = []
        for raw in settings.pytdx_hosts.split(","):
            item = raw.strip()
            if not item or ":" not in item:
                continue
            host, port_str = item.rsplit(":", 1)
            try:
                pair = (host.strip(), int(port_str.strip()))
                if pair not in seen:
                    seen.add(pair)
                    result.append(pair)
            except ValueError:
                pass
        try:
            from pytdx.config.hosts import hq_hosts

            for _name, host, port in hq_hosts:
                pair = (host, int(port))
                if pair not in seen:
                    seen.add(pair)
                    result.append(pair)
        except Exception:
            pass
        return result

    def _get_hosts(self) -> list[tuple[str, int]]:
        if self._hosts is None:
            self._hosts = self._all_hosts()
        return self._hosts

    def _cooldown_seconds(self) -> int:
        return 60

    def _in_cooldown(self) -> bool:
        return time.monotonic() < self._cooldown_until

    def _trip_cooldown(self, reason: str) -> None:
        self._api = None
        self._connected_host = None
        self._cooldown_reason = reason
        self._cooldown_until = time.monotonic() + self._cooldown_seconds()

    def _clear_cooldown(self) -> None:
        self._cooldown_until = 0.0
        self._cooldown_reason = None

    def _reconnect_next(self, reason: str) -> bool:
        """当前连接失败后尝试切换到其他服务器。全部失败才进冷却。"""
        if self._connected_host:
            self._failed_hosts.add(self._connected_host)
        if self._api is not None:
            try:
                self._api.disconnect()
            except Exception:
                pass
        self._api = None
        self._connected_host = None

        hosts = self._get_hosts()
        available = [h for h in hosts if h not in self._failed_hosts]
        if not available:
            self._failed_hosts.clear()
            self._trip_cooldown(f"所有 {len(hosts)} 台服务器均不可用: {reason}")
            return False

        try:
            from pytdx.hq import TdxHq_API
        except Exception:
            self._trip_cooldown("导入 pytdx 失败")
            return False

        for host, port in available:
            api = TdxHq_API(heartbeat=True, auto_retry=True, raise_exception=False)
            try:
                if api.connect(host, port, time_out=3):
                    self._api = api
                    self._connected_host = (host, port)
                    self._clear_cooldown()
                    logger.info("PyTDX 切换至 %s:%s (原因: %s)", host, port, reason)
                    return True
                else:
                    self._failed_hosts.add((host, port))
            except Exception:
                self._failed_hosts.add((host, port))

        self._failed_hosts.clear()
        self._trip_cooldown(f"所有服务器均不可用: {reason}")
        return False

    def _cooldown_message(self) -> str:
        if self._cooldown_reason:
            return f"PyTDX 冷却中: {self._cooldown_reason}"
        return "PyTDX 冷却中"

    def _ensure_client(self):
        if not self.is_enabled():
            return None
        if self._in_cooldown():
            return None
        if self._api is not None:
            return self._api
        try:
            from pytdx.hq import TdxHq_API
        except Exception as exc:
            logger.warning("导入 pytdx 失败: %s", exc)
            return None

        for host, port in self._get_hosts():
            api = TdxHq_API(heartbeat=True, auto_retry=True, raise_exception=False)
            try:
                if api.connect(host, port, time_out=3):
                    self._api = api
                    self._connected_host = (host, port)
                    self._failed_hosts.clear()
                    self._clear_cooldown()
                    return self._api
            except Exception as exc:
                logger.warning("连接 PyTDX 失败 %s:%s err=%s", host, port, exc)
        self._trip_cooldown("PyTDX 连接失败")
        return None

    def _normalize_quote_row(self, row: dict[str, Any], symbol: str) -> dict[str, Any]:
        return {
            "symbol": str(symbol).strip().zfill(6),
            "last_price": _coerce_float(row.get("price") or row.get("last_price")),
            "open_price": _coerce_float(row.get("open") or row.get("open_price")),
            "high_price": _coerce_float(row.get("high") or row.get("high_price")),
            "low_price": _coerce_float(row.get("low") or row.get("low_price")),
            "prev_close": _coerce_float(
                row.get("last_close") or row.get("prev_close") or row.get("pre_close")
            ),
            "best_bid_price": _coerce_float(row.get("bid1") or row.get("bid_price1")),
            "best_ask_price": _coerce_float(row.get("ask1") or row.get("ask_price1")),
            "best_bid_volume": _coerce_float(
                row.get("bid_vol1") or row.get("bid1_vol")
            ),
            "best_ask_volume": _coerce_float(
                row.get("ask_vol1") or row.get("ask1_vol")
            ),
            "volume": _coerce_float(row.get("vol") or row.get("volume")),
            "amount": _coerce_float(row.get("amount") or row.get("turnover")),
            "quote_ts": datetime.now(timezone.utc).isoformat(),
            "quote_source": self.provider_name,
        }

    def get_float_shares(self, symbol: str) -> float | None:
        """获取流通股本（股），24h 缓存。用于计算实时换手率。"""
        code = str(symbol).strip().zfill(6)
        cached = self._float_shares_cache.get(code)
        if cached and time.monotonic() < cached[1]:
            return cached[0]
        api = self._ensure_client()
        if api is None:
            return cached[0] if cached else None
        market = _market_for_symbol(code)
        try:
            info = api.get_finance_info(market, code)
            if info:
                row = dict(info) if not isinstance(info, dict) else info
                shares = _coerce_float(row.get("liutongguben"))
                if shares and shares > 0:
                    self._float_shares_cache[code] = (shares, time.monotonic() + 86400)
                    return shares
        except Exception as exc:
            logger.debug("PyTDX get_finance_info 失败 %s: %s", code, exc)
        return cached[0] if cached else None

    def get_cached_float_shares(self, symbol: str) -> float | None:
        """只读取已缓存的流通股本，不触发网络请求。"""
        code = str(symbol).strip().zfill(6)
        cached = self._float_shares_cache.get(code)
        if cached and time.monotonic() < cached[1]:
            return cached[0]
        return None

    def batch_prefetch_float_shares(
        self, symbols: list[str], *, deadline_monotonic: float | None = None
    ) -> None:
        """批量预取流通股本到缓存（逐只查询，但有 24h 缓存命中）。"""
        if not symbols:
            return
        api = self._ensure_client()
        if api is None:
            return
        now = time.monotonic()
        uncached = [
            str(s).strip().zfill(6)
            for s in symbols
            if str(s).strip().zfill(6) not in self._float_shares_cache
            or now >= self._float_shares_cache[str(s).strip().zfill(6)][1]
        ]
        if not uncached:
            return
        fetched = 0
        for code in uncached:
            if (
                deadline_monotonic is not None
                and time.monotonic() >= deadline_monotonic
            ):
                logger.warning(
                    "PyTDX 批量预取流通股本超时，已缓存 %d/%d",
                    fetched,
                    len(uncached),
                )
                break
            market = _market_for_symbol(code)
            try:
                info = api.get_finance_info(market, code)
                if info:
                    row = dict(info) if not isinstance(info, dict) else info
                    shares = _coerce_float(row.get("liutongguben"))
                    if shares and shares > 0:
                        self._float_shares_cache[code] = (shares, now + 86400)
                        fetched += 1
            except Exception as exc:
                logger.debug("PyTDX batch finance_info 失败 %s: %s", code, exc)
                self._reconnect_next(f"批量预取流通股本失败: {exc}")
                break  # 连接断开则停止
        if fetched:
            logger.info(
                "batch_prefetch_float_shares: %d/%d 已缓存", fetched, len(uncached)
            )

    def get_quote_snapshot(self, symbol: str) -> ProviderResult:
        query_info = {
            "provider": self.provider_name,
            "symbol": str(symbol).strip().zfill(6),
        }
        if self._in_cooldown():
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query_info,
                degrade_reason=self._cooldown_message(),
            )
        api = self._ensure_client()
        if api is None:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query_info,
                degrade_reason=(
                    self._cooldown_message()
                    if self.is_enabled()
                    else "PyTDX 未启用或不可连接"
                ),
            )

        market = _market_for_symbol(symbol)
        code = str(symbol).strip().zfill(6)
        try:
            rows = api.get_security_quotes([(market, code)])
            if not rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query_info,
                    degrade_reason="PyTDX 未返回 quote 数据",
                )
            row = dict(rows[0])
            return ProviderResult(
                status=ProviderStatus.OK,
                data=self._normalize_quote_row(row, code),
                query_info={
                    **query_info,
                    "host": f"{self._connected_host[0]}:{self._connected_host[1]}"
                    if self._connected_host
                    else None,
                },
            )
        except Exception as exc:
            self._reconnect_next(f"PyTDX 获取 quote 失败: {exc}")
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query_info,
                error_message=f"PyTDX 获取 quote 失败: {exc}",
            )

    def batch_get_quote_snapshots(
        self, symbols: list[str], *, deadline_monotonic: float | None = None
    ) -> dict[str, dict[str, Any]]:
        """批量获取多只股票 L1 快照，一次 RPC 传多只，大幅减少网络往返。"""
        if not symbols:
            return {}
        if self._in_cooldown():
            return {}
        api = self._ensure_client()
        if api is None:
            return {}

        requests: list[tuple[int, str]] = []
        for sym in symbols:
            code = str(sym).strip().zfill(6)
            requests.append((_market_for_symbol(code), code))

        result: dict[str, dict[str, Any]] = {}
        chunk_size = 50
        for i in range(0, len(requests), chunk_size):
            if (
                deadline_monotonic is not None
                and time.monotonic() >= deadline_monotonic
            ):
                logger.warning(
                    "PyTDX 批量获取 quote 超时，已缓存 %d/%d",
                    len(result),
                    len(requests),
                )
                break
            chunk = requests[i : i + chunk_size]
            try:
                rows = api.get_security_quotes(chunk)
                if rows:
                    for row in rows:
                        row_dict = dict(row)
                        code = str(row_dict.get("code", "")).zfill(6)
                        result[code] = self._normalize_quote_row(row_dict, code)
            except Exception as exc:
                logger.warning("PyTDX 批量获取 quote 失败(chunk %d): %s", i, exc)
                if not self._reconnect_next(f"批量获取 quote 失败: {exc}"):
                    break
                api = self._api
                if api is None:
                    break
        return result

    def get_minute_bars(
        self,
        symbol: str,
        trade_date: str,
        freq: str = "5",
        count: int = 120,
    ) -> ProviderResult:
        query_info = {
            "provider": self.provider_name,
            "symbol": str(symbol).strip().zfill(6),
            "trade_date": trade_date,
            "freq": freq,
        }
        if self._in_cooldown():
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query_info,
                degrade_reason=self._cooldown_message(),
            )
        api = self._ensure_client()
        if api is None:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query_info,
                degrade_reason=(
                    self._cooldown_message()
                    if self.is_enabled()
                    else "PyTDX 未启用或不可连接"
                ),
            )

        category = _FREQ_TO_CATEGORY.get(str(freq).lower())
        if category is None:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query_info,
                degrade_reason=f"PyTDX 暂不支持 freq={freq}",
            )

        market = _market_for_symbol(symbol)
        code = str(symbol).strip().zfill(6)
        try:
            rows = api.get_security_bars(category, market, code, 0, count)
            if not rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query_info,
                    degrade_reason="PyTDX 未返回分钟线数据",
                )
            df = api.to_df(rows) if hasattr(api, "to_df") else pd.DataFrame(rows)
            if df is None or df.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query_info,
                    degrade_reason="PyTDX 分钟线结果为空",
                )
            normalized = df.copy()
            if "vol" in normalized.columns and "volume" not in normalized.columns:
                normalized = normalized.rename(columns={"vol": "volume"})
            if "datetime" in normalized.columns:
                normalized["time"] = pd.to_datetime(normalized["datetime"])
            elif "time" in normalized.columns:
                normalized["time"] = pd.to_datetime(normalized["time"])
            if "time" in normalized.columns:
                normalized = normalized[
                    normalized["time"].dt.strftime("%Y-%m-%d") == trade_date
                ]
                normalized = normalized.sort_values("time").reset_index(drop=True)
            if normalized.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query_info,
                    degrade_reason=f"PyTDX 分钟线不含交易日 {trade_date}",
                )
            normalized["trade_date"] = trade_date
            return ProviderResult(
                status=ProviderStatus.OK,
                data=normalized,
                query_info={
                    **query_info,
                    "rows": len(normalized),
                    "host": f"{self._connected_host[0]}:{self._connected_host[1]}"
                    if self._connected_host
                    else None,
                },
            )
        except Exception as exc:
            self._reconnect_next(f"PyTDX 获取分钟线失败: {exc}")
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query_info,
                error_message=f"PyTDX 获取分钟线失败: {exc}",
            )
