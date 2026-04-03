"""iTick 数据 provider（Phase 1 仅接口，全部占位 UNAVAILABLE）。

iTick 提供逐笔/L2 数据，Phase 1 不强制接入，但接口已固化，
T6/T9 阶段若需接入可直接实现此类中的方法。
"""
from __future__ import annotations

from app.services.data.provider_base import ProviderResult, ProviderStatus


class ITickProvider:
    """iTick 实时/历史 L2 数据 provider。Phase 1 全部返回 UNAVAILABLE。"""

    provider_name = "itick"

    def get_daily_bars(
            self,
            symbol: str,
            start_date: str,
            end_date: str,
            adjust: str = "hfq",
    ) -> ProviderResult:
        return self._unavailable("daily_bars")

    def get_minute_bars(
            self,
            symbol: str,
            trade_date: str,
            freq: str = "1min",
    ) -> ProviderResult:
        return self._unavailable("minute_bars")

    def get_tick_data(
            self,
            symbol: str,
            trade_date: str,
    ) -> ProviderResult:
        """逐笔数据，Phase 1 不可用。"""
        return self._unavailable("tick_data")

    def get_order_book_snapshot(
            self,
            symbol: str,
            trade_date: str,
    ) -> ProviderResult:
        """盘口快照，Phase 1 不可用。"""
        return self._unavailable("order_book_snapshot")

    def get_northbound_flow(
            self,
            trade_date: str,
    ) -> ProviderResult:
        return self._unavailable("northbound_flow")

    def get_dragon_tiger(
            self,
            trade_date: str,
    ) -> ProviderResult:
        return self._unavailable("dragon_tiger")

    def get_announcements(
            self,
            symbol: str,
            start_date: str,
            end_date: str,
    ) -> ProviderResult:
        return self._unavailable("announcements")

    def get_trade_calendar(
            self,
            start_date: str,
            end_date: str,
            exchange: str = "SSE",
    ) -> ProviderResult:
        return self._unavailable("trade_calendar")

    def get_sector_stocks(
            self,
            sector: str,
    ) -> ProviderResult:
        return self._unavailable("sector_stocks")

    # ------------------------------------------------------------------

    def _unavailable(self, method: str) -> ProviderResult:
        return ProviderResult(
            status=ProviderStatus.UNAVAILABLE,
            degrade_reason=f"iTick provider Phase 1 未接入，方法 {method} 不可用",
        )
