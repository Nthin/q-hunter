"""盘中行情聚合。

优先级：gmtrade quote → PyTDX → AkShare spot。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import akshare as ak
import pandas as pd

from app.core.config import settings
from app.services.bridge_adapter import BridgeAdapter
from app.services.data.akshare_provider import AkshareProvider
from app.services.data.provider_base import ProviderResult
from app.services.data.pytdx_provider import PytdxProvider

logger = logging.getLogger("data.realtime_market")
_gm_provider_instance = None


def _get_gm_provider():
    global _gm_provider_instance
    if _gm_provider_instance is None:
        from app.services.data.gm_provider import GmProvider
        _gm_provider_instance = GmProvider()
    return _gm_provider_instance


class _SpotEmCircuitBreaker:
    """stock_zh_a_spot_em 调用熔断器。连续失败超阈值后进入冷却期，避免重复超时。"""

    def __init__(self, failure_threshold: int = 3, cooldown_seconds: float = 300):
        self._failures = 0
        self._threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._last_failure_at = 0.0
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        """True 表示熔断中，应跳过调用。"""
        with self._lock:
            if self._failures < self._threshold:
                return False
            if time.monotonic() - self._last_failure_at > self._cooldown:
                # 冷却结束，半开状态允许一次探测
                return False
            return True

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            self._last_failure_at = time.monotonic()

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0


spot_em_breaker = _SpotEmCircuitBreaker()
bridge_quote_breaker = _SpotEmCircuitBreaker(failure_threshold=3, cooldown_seconds=60)
ulist_prefetch_breaker = _SpotEmCircuitBreaker(failure_threshold=3, cooldown_seconds=300)


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        value = text.replace(",", "")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass
class RealtimeMarketSnapshot:
    symbol: str
    sources: list[str] = field(default_factory=list)
    last_price: float | None = None
    open_price: float | None = None
    high_price: float | None = None
    low_price: float | None = None
    prev_close: float | None = None
    volume: float | None = None
    amount: float | None = None
    turnover_rate: float | None = None
    best_bid_price: float | None = None
    best_ask_price: float | None = None
    best_bid_volume: float | None = None
    best_ask_volume: float | None = None
    upper_limit_price: float | None = None
    lower_limit_price: float | None = None
    quote_ts: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def available(self) -> bool:
        return self.last_price is not None

    def merge(self, payload: dict[str, Any] | None, source: str) -> None:
        if not payload:
            return
        if source not in self.sources:
            self.sources.append(source)
        field_map = {
            "last_price": ("last_price", "last_px"),
            "open_price": ("open_price", "open_px"),
            "high_price": ("high_price", "high_px"),
            "low_price": ("low_price", "low_px"),
            "prev_close": ("prev_close", "prev_close_px"),
            "volume": ("volume", "total_volume"),
            "amount": ("amount", "total_amount"),
            "turnover_rate": ("turnover_rate",),
            "best_bid_price": ("best_bid_price", "bid_px_1"),
            "best_ask_price": ("best_ask_price", "ask_px_1"),
            "best_bid_volume": ("best_bid_volume", "bid_vol_1"),
            "best_ask_volume": ("best_ask_volume", "ask_vol_1"),
            "upper_limit_price": ("upper_limit_price", "upper_limit_px"),
            "lower_limit_price": ("lower_limit_price", "lower_limit_px"),
            "quote_ts": ("quote_ts", "ts"),
        }
        for attr, keys in field_map.items():
            if getattr(self, attr) is not None:
                continue
            for key in keys:
                if key not in payload:
                    continue
                value = payload.get(key)
                if attr == "quote_ts":
                    if value is not None:
                        setattr(self, attr, str(value))
                        break
                    continue
                float_value = _coerce_float(value)
                if float_value is None:
                    continue
                if attr == "turnover_rate" and float_value > 1:
                    float_value /= 100.0
                setattr(self, attr, float_value)
                break
        self.extra.update({f"{source}.{k}": v for k, v in payload.items()})


class RealtimeMarketDataProvider:
    def __init__(
        self,
        *,
        bridge: BridgeAdapter,
        akshare_provider: AkshareProvider,
        baostock_factory: Callable[[], Any],
    ) -> None:
        self._bridge = bridge
        self._akshare_provider = akshare_provider
        self._baostock_factory = baostock_factory
        self._pytdx = PytdxProvider()
        self._pytdx_cache: dict[str, dict[str, Any]] = {}
        self._spot_df: pd.DataFrame | None = None
        self._spot_expire_at: float = 0.0

    @property
    def pytdx_enabled(self) -> bool:
        return self._pytdx.is_enabled()

    def prefetch_snapshots(self, symbols: list[str]) -> None:
        """批量预加载 PyTDX 行情到缓存，避免逐只 RPC 调用。"""
        self._pytdx_cache.clear()
        codes = [str(s).strip().zfill(6) for s in symbols]

        if self._pytdx.is_enabled():
            self._pytdx_cache = self._pytdx.batch_get_quote_snapshots(codes)
            logger.info(
                "prefetch_snapshots: %d symbols requested, %d pytdx cached",
                len(codes),
                len(self._pytdx_cache),
            )
            # 预取流通股本，用于计算盘中换手率
            self._pytdx.batch_prefetch_float_shares(codes)
            # 为已有行情的股票计算 turnover_rate
            for code, data in self._pytdx_cache.items():
                if data.get("turnover_rate") is None and data.get("volume"):
                    float_shares = self._pytdx.get_float_shares(code)
                    if float_shares and float_shares > 0:
                        tr = data["volume"] / float_shares * 100.0
                        data["turnover_rate"] = round(tr, 4)

        # 通过 ulist.np/get 预取行情，作为 AkShare 实时行情的替代/兜底
        if not ulist_prefetch_breaker.is_open:
            try:
                df = self._fetch_spot_via_ulist(codes, timeout=15)
                if df is not None and not df.empty:
                    ulist_prefetch_breaker.record_success()
                    self._spot_df = df.copy()
                    self._spot_expire_at = time.monotonic() + max(
                        1, settings.paper_trading_intraday_quote_cache_seconds
                    )
                    logger.info("prefetch_snapshots: ulist 预取 %d 条行情", len(df))
                else:
                    ulist_prefetch_breaker.record_failure()
                    logger.warning("prefetch_snapshots: ulist 预取未返回有效数据")
            except Exception as exc:
                ulist_prefetch_breaker.record_failure()
                logger.warning("prefetch_snapshots: ulist 预取失败: %s", exc)

    def clear_prefetch_cache(self) -> None:
        """清除批量预取缓存。"""
        self._pytdx_cache.clear()

    def get_snapshot(
        self, symbol: str, *, include_bridge: bool = True
    ) -> RealtimeMarketSnapshot | None:
        code = str(symbol).strip().zfill(6)
        snapshot = RealtimeMarketSnapshot(symbol=code)

        if include_bridge:
            if not bridge_quote_breaker.is_open:
                bridge_payload = self._bridge.get_quote_snapshot(code)
                if bridge_payload:
                    bridge_quote_breaker.record_success()
                    snapshot.merge(bridge_payload, "bridge")
                else:
                    bridge_quote_breaker.record_failure()

        if self._pytdx.is_enabled():
            if code in self._pytdx_cache:
                snapshot.merge(self._pytdx_cache[code], "pytdx")
            else:
                pytdx_result = self._pytdx.get_quote_snapshot(code)
                if pytdx_result.available and isinstance(pytdx_result.data, dict):
                    snapshot.merge(pytdx_result.data, "pytdx")

            # 从 pytdx 流通股本计算盘中换手率
            if snapshot.turnover_rate is None and snapshot.volume is not None:
                float_shares = self._pytdx.get_float_shares(code)
                if float_shares and float_shares > 0:
                    tr = snapshot.volume / float_shares * 100.0
                    snapshot.turnover_rate = round(tr, 4)

        if snapshot.turnover_rate is None:
            ak_payload = self._get_akshare_spot_snapshot(code)
            snapshot.merge(ak_payload, "akshare")

        return snapshot if snapshot.available else None

    def get_minute_bars(
        self, symbol: str, trade_date: str, freq: str = "5"
    ) -> ProviderResult:
        code = str(symbol).strip().zfill(6)
        # GM 前置：优先通过掘金 bridge 获取分钟线
        try:
            gm = _get_gm_provider()
            gm_result = gm.get_minute_bars(code, trade_date, freq=freq)
            if gm_result.available:
                return gm_result
        except Exception:
            pass
        if self._pytdx.is_enabled():
            pytdx_result = self._pytdx.get_minute_bars(code, trade_date, freq=freq)
            if pytdx_result.available:
                return pytdx_result
        return self._baostock_factory().get_minute_bars(code, trade_date, freq=freq)

    @staticmethod
    def _fetch_spot_with_timeout(timeout: int = 30) -> pd.DataFrame:
        """带超时保护的 AkShare 实时行情获取。"""
        if spot_em_breaker.is_open:
            raise RuntimeError("stock_zh_a_spot_em 熔断中，跳过调用")
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(ak.stock_zh_a_spot_em)
            try:
                result = future.result(timeout=timeout)
                spot_em_breaker.record_success()
                return result
            except concurrent.futures.TimeoutError:
                future.cancel()
                spot_em_breaker.record_failure()
                raise TimeoutError(f"ak.stock_zh_a_spot_em 超时 ({timeout}s)")
            except Exception:
                spot_em_breaker.record_failure()
                raise

    @staticmethod
    def _fetch_spot_via_ulist(
        symbols: list[str], *, batch_size: int = 100, timeout: int = 15
    ) -> pd.DataFrame:
        """通过东方财富 ulist.np/get 接口批量获取指定股票的实时行情。

        此接口不受 clist/get 反爬封锁影响。
        """
        import requests as _requests

        if not symbols:
            return pd.DataFrame()

        secids: list[str] = []
        for s in symbols:
            code = str(s).strip().zfill(6)
            market = "1" if code.startswith("6") or code.startswith("9") else "0"
            secids.append(f"{market}.{code}")

        fields = "f12,f14,f2,f3,f5,f6,f8,f15,f16,f17,f18"
        all_rows: list[dict] = []
        failed_batches = 0
        last_error: str | None = None

        for i in range(0, len(secids), batch_size):
            batch = secids[i : i + batch_size]
            url = (
                "https://push2.eastmoney.com/api/qt/ulist.np/get"
                f"?fltt=2&secids={','.join(batch)}&fields={fields}"
            )
            try:
                resp = _requests.get(url, timeout=timeout)
                resp.raise_for_status()
                data = resp.json()
                diff = (data.get("data") or {}).get("diff") or []
                all_rows.extend(diff)
            except Exception as exc:
                failed_batches += 1
                last_error = str(exc)

        if failed_batches:
            logger.warning(
                "ulist.np/get 批次请求失败: failed_batches=%s total_batches=%s last_error=%s",
                failed_batches,
                (len(secids) + batch_size - 1) // batch_size,
                last_error,
            )

        if not all_rows:
            return pd.DataFrame()

        col_map = {
            "f12": "代码",
            "f14": "名称",
            "f2": "最新价",
            "f3": "涨跌幅",
            "f5": "成交量",
            "f6": "成交额",
            "f8": "换手率",
            "f15": "最高",
            "f16": "最低",
            "f17": "今开",
            "f18": "昨收",
        }
        df = pd.DataFrame(all_rows).rename(columns=col_map)
        return df

    def _get_akshare_spot_snapshot(self, symbol: str) -> dict[str, Any] | None:
        now = time.monotonic()
        if self._spot_df is None or now >= self._spot_expire_at:
            try:
                df = self._fetch_spot_with_timeout()
                if df is not None and not df.empty:
                    self._spot_df = df.copy()
                    self._spot_expire_at = now + max(
                        1, settings.paper_trading_intraday_quote_cache_seconds
                    )
            except Exception as exc:
                logger.warning("AkShare 实时行情获取失败: %s", exc)
                if self._spot_df is None:
                    self._spot_df = pd.DataFrame()
                self._spot_expire_at = now + max(
                    1, settings.paper_trading_intraday_quote_cache_seconds
                )
        if self._spot_df is None or self._spot_df.empty:
            return None

        code_col = self._find_col(self._spot_df, "代码")
        if code_col is None:
            return None
        rows = self._spot_df[self._spot_df[code_col].astype(str).str.zfill(6) == symbol]
        if rows.empty:
            return None
        row = rows.iloc[0]
        return {
            "last_price": row.get(self._find_col(self._spot_df, "最新价")),
            "open_price": row.get(
                self._find_col(self._spot_df, "今开")
                or self._find_col(self._spot_df, "开盘")
            ),
            "high_price": row.get(self._find_col(self._spot_df, "最高")),
            "low_price": row.get(self._find_col(self._spot_df, "最低")),
            "prev_close": row.get(self._find_col(self._spot_df, "昨收")),
            "volume": row.get(self._find_col(self._spot_df, "成交量")),
            "amount": row.get(self._find_col(self._spot_df, "成交额")),
            "turnover_rate": row.get(self._find_col(self._spot_df, "换手率")),
            "quote_source": "akshare.spot_em",
        }

    @staticmethod
    def _find_col(df: pd.DataFrame, keyword: str) -> str | None:
        for col in df.columns:
            if keyword in str(col):
                return str(col)
        return None
