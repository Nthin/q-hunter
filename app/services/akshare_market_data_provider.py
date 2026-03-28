from __future__ import annotations

import logging
from datetime import date

from app.core.config import settings
from app.services.historical_market_data_service import HistoricalBar

logger = logging.getLogger(__name__)


def _ensure_akshare():
    try:
        import akshare  # noqa: F811
        return akshare
    except ImportError as exc:
        raise RuntimeError(
            "akshare is not installed. Run: pip install akshare"
        ) from exc


def _strip_symbol_prefix(symbol: str) -> str:
    """Remove exchange prefix like 'sh' / 'sz' / 'bj' if present."""
    s = symbol.strip()
    for prefix in ("sh", "sz", "bj", "SH", "SZ", "BJ"):
        if s.startswith(prefix) and len(s) > len(prefix):
            return s[len(prefix):]
    return s


def fetch_daily_bars(
    symbol: str,
    start_date: str,
    end_date: str,
    *,
    adjust: str = "qfq",
) -> list[HistoricalBar]:
    """Fetch daily K-line bars from AkShare.

    Parameters
    ----------
    symbol : str
        Stock code, e.g. ``"000001"`` or ``"sh000001"``.
    start_date, end_date : str
        ISO date strings ``"YYYY-MM-DD"`` or ``"YYYYMMDD"``.
    adjust : str
        Price adjustment: ``"qfq"`` (forward), ``"hfq"`` (backward), ``""`` (none).
    """
    ak = _ensure_akshare()
    pure_code = _strip_symbol_prefix(symbol)
    sd = start_date.replace("-", "")
    ed = end_date.replace("-", "")

    try:
        df = ak.stock_zh_a_hist(
            symbol=pure_code,
            period="daily",
            start_date=sd,
            end_date=ed,
            adjust=adjust,
        )
    except Exception:
        logger.exception("AkShare fetch_daily_bars failed for %s", symbol)
        return []

    if df is None or df.empty:
        return []

    bars: list[HistoricalBar] = []
    for _, row in df.iterrows():
        trade_date_raw = row.get("日期") or row.get("date")
        if trade_date_raw is None:
            continue
        td = str(trade_date_raw)[:10]

        bars.append(
            HistoricalBar(
                symbol=pure_code,
                name=row.get("股票名称", "") or row.get("name", ""),
                trade_date=td,
                open=_safe_float(row.get("开盘") or row.get("open")),
                high=_safe_float(row.get("最高") or row.get("high")),
                low=_safe_float(row.get("最低") or row.get("low")),
                close=_safe_float(row.get("收盘") or row.get("close")),
                volume=_safe_float(row.get("成交量") or row.get("volume")),
                amount=_safe_float(row.get("成交额") or row.get("amount")),
                amplitude=_safe_float(row.get("振幅") or row.get("amplitude")),
                change_pct=_safe_float(row.get("涨跌幅") or row.get("change_pct")),
                change_amt=_safe_float(row.get("涨跌额") or row.get("change_amt")),
                turnover_rate=_safe_float(row.get("换手率") or row.get("turnover_rate")),
                market_cap=None,
                board=0,
            )
        )

    if bars and settings.akshare_cache_to_local:
        _cache_bars_to_local(bars)

    return bars


def fetch_minute_bars(
    symbol: str,
    start_date: str,
    end_date: str,
    *,
    period: str = "5",
    adjust: str = "qfq",
) -> list[HistoricalBar]:
    """Fetch minute-level K-line bars from AkShare.

    Parameters
    ----------
    period : str
        Minute period: ``"1"``, ``"5"``, ``"15"``, ``"30"``, ``"60"``.
    """
    ak = _ensure_akshare()
    pure_code = _strip_symbol_prefix(symbol)
    sd = start_date.replace("-", "")
    ed = end_date.replace("-", "")

    try:
        df = ak.stock_zh_a_hist_min_em(
            symbol=pure_code,
            period=period,
            start_date=f"{sd} 09:30:00",
            end_date=f"{ed} 15:00:00",
            adjust=adjust,
        )
    except Exception:
        logger.exception("AkShare fetch_minute_bars failed for %s", symbol)
        return []

    if df is None or df.empty:
        return []

    bars: list[HistoricalBar] = []
    for _, row in df.iterrows():
        trade_date_raw = row.get("时间") or row.get("date")
        if trade_date_raw is None:
            continue
        td = str(trade_date_raw)[:10]

        bars.append(
            HistoricalBar(
                symbol=pure_code,
                name="",
                trade_date=td,
                open=_safe_float(row.get("开盘") or row.get("open")),
                high=_safe_float(row.get("最高") or row.get("high")),
                low=_safe_float(row.get("最低") or row.get("low")),
                close=_safe_float(row.get("收盘") or row.get("close")),
                volume=_safe_float(row.get("成交量") or row.get("volume")),
                amount=_safe_float(row.get("成交额") or row.get("amount")),
                amplitude=None,
                change_pct=None,
                change_amt=None,
                turnover_rate=None,
                market_cap=None,
                board=0,
            )
        )
    return bars


def _safe_float(val) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _cache_bars_to_local(bars: list[HistoricalBar]) -> None:
    """Write fetched bars into the local ``daily_kline`` SQLite table."""
    try:
        from app.services.historical_market_data_service import (
            _get_daily_kline_table,
            _get_historical_engine,
        )

        engine = _get_historical_engine()
        table = _get_daily_kline_table()

        with engine.begin() as conn:
            for bar in bars:
                conn.execute(
                    table.insert().prefix_with("OR IGNORE"),
                    {
                        "code": bar.symbol,
                        "name": bar.name,
                        "trade_date": bar.trade_date,
                        "open": bar.open,
                        "high": bar.high,
                        "low": bar.low,
                        "close": bar.close,
                        "volume": bar.volume,
                        "amount": bar.amount,
                        "amplitude": bar.amplitude,
                        "change_pct": bar.change_pct,
                        "change_amt": bar.change_amt,
                        "turnover_rate": bar.turnover_rate,
                        "market_cap": bar.market_cap,
                        "board": bar.board,
                    },
                )
    except Exception:
        logger.exception("Failed to cache AkShare bars to local DB")
