"""盘中行情聚合。

优先级：gmtrade quote → PyTDX → AkShare spot。
"""

from __future__ import annotations

import logging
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
        if not self._pytdx.is_enabled():
            return
        codes = [str(s).strip().zfill(6) for s in symbols]
        self._pytdx_cache = self._pytdx.batch_get_quote_snapshots(codes)
        logger.info(
            "prefetch_snapshots: %d symbols requested, %d cached",
            len(codes),
            len(self._pytdx_cache),
        )

    def clear_prefetch_cache(self) -> None:
        """清除批量预取缓存。"""
        self._pytdx_cache.clear()

    def get_snapshot(
        self, symbol: str, *, include_bridge: bool = True
    ) -> RealtimeMarketSnapshot | None:
        code = str(symbol).strip().zfill(6)
        snapshot = RealtimeMarketSnapshot(symbol=code)

        if include_bridge:
            bridge_payload = self._bridge.get_quote_snapshot(code)
            snapshot.merge(bridge_payload, "bridge")

        if self._pytdx.is_enabled():
            if code in self._pytdx_cache:
                snapshot.merge(self._pytdx_cache[code], "pytdx")
            else:
                pytdx_result = self._pytdx.get_quote_snapshot(code)
                if pytdx_result.available and isinstance(pytdx_result.data, dict):
                    snapshot.merge(pytdx_result.data, "pytdx")

        if not snapshot.available:
            ak_payload = self._get_akshare_spot_snapshot(code)
            snapshot.merge(ak_payload, "akshare")

        return snapshot if snapshot.available else None

    def get_minute_bars(
        self, symbol: str, trade_date: str, freq: str = "5"
    ) -> ProviderResult:
        code = str(symbol).strip().zfill(6)
        if self._pytdx.is_enabled():
            pytdx_result = self._pytdx.get_minute_bars(code, trade_date, freq=freq)
            if pytdx_result.available:
                return pytdx_result
        return self._baostock_factory().get_minute_bars(code, trade_date, freq=freq)

    @staticmethod
    def _fetch_spot_with_timeout(timeout: int = 30) -> pd.DataFrame:
        """带超时保护的 AkShare 实时行情获取。"""
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(ak.stock_zh_a_spot_em)
            try:
                return future.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                future.cancel()
                raise TimeoutError(f"ak.stock_zh_a_spot_em 超时 ({timeout}s)")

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
