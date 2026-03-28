from __future__ import annotations

import logging

from app.core.config import settings
from app.services.historical_market_data_service import HistoricalBar

logger = logging.getLogger(__name__)


class MarketDataRouter:
    """Route market data requests to the configured provider.

    When ``settings.market_data_source == "akshare"``, delegates to the AkShare
    provider with graceful fallback to local data on failure.  Otherwise uses
    the local SQLite-backed provider directly.
    """

    def load_bars(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        board: int | None = None,
    ) -> list[HistoricalBar]:
        if settings.market_data_source == "akshare":
            return self._load_via_akshare_with_fallback(
                symbol, start_date, end_date, board=board
            )
        return self._load_local(symbol, start_date, end_date, board=board)

    def _load_via_akshare_with_fallback(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        board: int | None = None,
    ) -> list[HistoricalBar]:
        from app.services import akshare_market_data_provider as akp

        bars = akp.fetch_daily_bars(symbol, start_date, end_date)
        if bars:
            return bars

        logger.warning(
            "AkShare returned no data for %s [%s ~ %s], falling back to local",
            symbol,
            start_date,
            end_date,
        )
        return self._load_local(symbol, start_date, end_date, board=board)

    @staticmethod
    def _load_local(
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        board: int | None = None,
    ) -> list[HistoricalBar]:
        from app.services.historical_market_data_service import _load_symbol_bars

        return _load_symbol_bars(
            symbol, start_date=start_date, end_date=end_date, board=board
        )


market_data_router = MarketDataRouter()
