from __future__ import annotations

import logging
import importlib
import math
import time
from datetime import date, datetime, timedelta
from typing import Any

from app.core.config import settings
from app.services.historical_market_data_service import HistoricalBar

logger = logging.getLogger(__name__)


def _ensure_akshare():
    try:
        return importlib.import_module("akshare")
    except ImportError as exc:
        raise RuntimeError(
            "akshare is not installed. Run: pip install akshare"
        ) from exc


def _get_pandas_module():
    try:
        return importlib.import_module("pandas")
    except ImportError:
        return None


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
        parsed = float(val)
        if math.isnan(parsed) or math.isinf(parsed):
            return None
        return parsed
    except (TypeError, ValueError):
        return None


def _safe_text(val: Any) -> str:
    if val is None:
        return ""
    text = str(val).strip()
    if not text or text.lower() in {"nan", "none", "null"}:
        return ""
    return text


def _pick_first_present(*values: Any) -> Any:
    for value in values:
        if value is None:
            continue
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            continue
        if isinstance(value, str) and not _safe_text(value):
            continue
        return value
    return None


def _normalize_date_key(value: Any) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    if " " in s:
        s = s.split(" ", 1)[0]
    if len(s) >= 10 and "-" in s:
        return s[:10].replace("-", "")
    s = s.replace("/", "").replace("-", "")
    return s[:8]


def _to_iso_date(value: Any) -> str:
    key = _normalize_date_key(value)
    if len(key) == 8 and key.isdigit():
        return f"{key[:4]}-{key[4:6]}-{key[6:8]}"
    return str(value)[:10] if value is not None else ""


def _empty_tabular(columns: list[str]) -> Any:
    pd_module = _get_pandas_module()
    if pd_module is not None:
        return pd_module.DataFrame(columns=columns)
    return []


def _records_to_tabular(records: list[dict[str, Any]], columns: list[str]) -> Any:
    pd_module = _get_pandas_module()
    if pd_module is not None:
        if not records:
            return pd_module.DataFrame(columns=columns)
        return pd_module.DataFrame(records, columns=columns)
    return records


def _date_in_range(value: Any, start_date: str, end_date: str) -> bool:
    d = _normalize_date_key(value)
    sd = _normalize_date_key(start_date)
    ed = _normalize_date_key(end_date)
    if not d or not sd or not ed:
        return False
    return sd <= d <= ed


def fetch_northbound_flow(start_date: str, end_date: str) -> Any:
    """获取北向资金历史流向（最小实现）"""
    columns = ["date", "net_buy_amount", "buy_amount", "sell_amount"]
    try:
        ak = _ensure_akshare()
        df = ak.stock_hsgt_hist_em(symbol="北向资金")
        if df is None or df.empty:
            return _empty_tabular(columns)

        records: list[dict[str, Any]] = []
        for _, row in df.iterrows():
            raw_date = row.get("日期") or row.get("date")
            if not _date_in_range(raw_date, start_date, end_date):
                continue
            records.append(
                {
                    "date": _to_iso_date(raw_date),
                    "net_buy_amount": _safe_float(
                        _pick_first_present(
                            row.get("当日成交净买额"), row.get("net_buy_amount")
                        )
                    ),
                    "buy_amount": _safe_float(
                        _pick_first_present(
                            row.get("买入成交额"), row.get("buy_amount")
                        )
                    ),
                    "sell_amount": _safe_float(
                        _pick_first_present(
                            row.get("卖出成交额"), row.get("sell_amount")
                        )
                    ),
                }
            )
        return _records_to_tabular(records, columns)
    except Exception:
        logger.exception("AkShare fetch_northbound_flow failed")
        return _empty_tabular(columns)


def fetch_dragon_tiger_details(
    symbol: str, start_date: str, end_date: str
) -> Any:
    """获取龙虎榜机构明细（最小实现）"""
    columns = [
        "date",
        "symbol",
        "institution_name",
        "institution_type",
        "buy_amount",
        "sell_amount",
        "net_amount",
    ]
    try:
        ak = _ensure_akshare()
        target_symbol = _strip_symbol_prefix(symbol)
        sd = _normalize_date_key(start_date)
        ed = _normalize_date_key(end_date)

        records: list[dict[str, Any]] = []
        try:
            date_df = ak.stock_lhb_stock_detail_date_em(symbol=target_symbol)
        except Exception:
            logger.exception(
                "AkShare stock_lhb_stock_detail_date_em failed: %s", target_symbol
            )
            return _empty_tabular(columns)

        if date_df is None or date_df.empty:
            return _empty_tabular(columns)

        for _, item in date_df.iterrows():
            raw_date = item.get("交易日") or item.get("日期") or item.get("date")
            date_key = _normalize_date_key(raw_date)
            if not date_key or not (sd <= date_key <= ed):
                continue

            detail_frames = []
            for flag in ("买入", "卖出"):
                try:
                    detail_df = ak.stock_lhb_stock_detail_em(
                        symbol=target_symbol,
                        date=date_key,
                        flag=flag,
                    )
                except Exception:
                    logger.exception(
                        "AkShare stock_lhb_stock_detail_em failed: %s %s %s",
                        target_symbol,
                        date_key,
                        flag,
                    )
                    continue
                if detail_df is None or detail_df.empty:
                    continue
                detail_frames.append(detail_df)

            if not detail_frames:
                continue

            merged_rows: dict[str, dict[str, Any]] = {}
            for detail_df in detail_frames:
                for _, row in detail_df.iterrows():
                    institution_type = _safe_text(
                        _pick_first_present(
                            row.get("类型"), row.get("institution_type")
                        )
                    )
                    institution_name = _safe_text(
                        _pick_first_present(
                            row.get("交易营业部名称"),
                            row.get("营业部名称"),
                            row.get("机构名称"),
                            row.get("institution_name"),
                        )
                    )
                    if not institution_name:
                        continue
                    if "机构" not in institution_type and "机构" not in institution_name:
                        continue

                    current = {
                        "date": _to_iso_date(
                            _pick_first_present(
                                row.get("交易日期"), row.get("日期"), date_key
                            )
                        ),
                        "symbol": target_symbol,
                        "institution_name": institution_name,
                        "institution_type": institution_type,
                        "buy_amount": _safe_float(
                            _pick_first_present(
                                row.get("买入金额"), row.get("buy_amount")
                            )
                        ) or 0.0,
                        "sell_amount": _safe_float(
                            _pick_first_present(
                                row.get("卖出金额"), row.get("sell_amount")
                            )
                        ) or 0.0,
                        "net_amount": _safe_float(
                            _pick_first_present(
                                row.get("净额"), row.get("净买额"), row.get("net_amount")
                            )
                        ) or 0.0,
                    }

                    existing = merged_rows.get(institution_name)
                    if existing is None:
                        merged_rows[institution_name] = current
                        continue

                    if not existing.get("institution_type") and current["institution_type"]:
                        existing["institution_type"] = current["institution_type"]
                    if not existing.get("buy_amount") and current["buy_amount"]:
                        existing["buy_amount"] = current["buy_amount"]
                    if not existing.get("sell_amount") and current["sell_amount"]:
                        existing["sell_amount"] = current["sell_amount"]
                    if not existing.get("net_amount") and current["net_amount"]:
                        existing["net_amount"] = current["net_amount"]

            records.extend(merged_rows.values())

        return _records_to_tabular(records, columns)
    except Exception:
        logger.exception("AkShare fetch_dragon_tiger_details failed: %s", symbol)
        return _empty_tabular(columns)


def fetch_announcement_items(symbol: str, start_date: str, end_date: str) -> Any:
    """获取公告列表（最小实现）"""
    columns = [
        "date",
        "title",
        "content",
        "source",
        "sentiment_score",
        "notice_code",
        "short_name",
        "notice_type",
    ]
    try:
        ak = _ensure_akshare()
        target_symbol = _strip_symbol_prefix(symbol)
        sd = datetime.strptime(_normalize_date_key(start_date), "%Y%m%d").date()
        ed = datetime.strptime(_normalize_date_key(end_date), "%Y%m%d").date()

        records: list[dict[str, Any]] = []
        current = sd
        while current <= ed:
            time.sleep(0.3)
            date_key = current.strftime("%Y%m%d")
            try:
                df = ak.stock_notice_report(symbol="全部", date=date_key)
            except Exception:
                logger.exception("AkShare stock_notice_report failed: %s", date_key)
                current += timedelta(days=1)
                continue

            if df is None or df.empty:
                current += timedelta(days=1)
                continue

            for _, row in df.iterrows():
                notice_code = _safe_text(
                    row.get("代码")
                    or row.get("公告代码")
                    or row.get("notice_code")
                )
                normalized_notice_code = _strip_symbol_prefix(notice_code)
                if target_symbol and normalized_notice_code and normalized_notice_code != target_symbol:
                    continue
                records.append(
                    {
                        "date": _to_iso_date(row.get("公告日期") or row.get("日期") or date_key),
                        "title": _safe_text(
                            row.get("公告标题")
                            or row.get("标题")
                            or row.get("title")
                        ),
                        "content": "",
                        "source": "东方财富公告",
                        "sentiment_score": None,
                        "notice_code": notice_code or None,
                        "short_name": _safe_text(row.get("简称") or row.get("short_name")) or None,
                        "notice_type": _safe_text(row.get("公告类型") or row.get("notice_type")) or None,
                    }
                )
            current += timedelta(days=1)

        pd_module = _get_pandas_module()
        if pd_module is not None:
            if not records:
                return pd_module.DataFrame(columns=columns)
            return pd_module.DataFrame(records)
        return records
    except Exception:
        logger.exception("AkShare fetch_announcement_items failed")
        return _empty_tabular(columns)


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
