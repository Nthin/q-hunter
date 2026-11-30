"""掘金量化 (GM) 数据 provider。

通过 gmtrade_bridge HTTP 适配器获取行情/标的/日历数据，
作为 AkShare / BaoStock 的上游优先数据源，规避免费源并发限制和 IP 封锁。
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import pandas as pd
from sqlalchemy import text

from app.core.config import settings
from app.db.engine import SessionLocal
from app.services.bridge_adapter import BridgeAdapter
from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.gm_provider")

# 复权参数映射：akshare 惯例 → 掘金 adjust 整数
_ADJUST_MAP = {
    "hfq": 2,  # ADJUST_POST；价格基准不同于新浪后复权
    "qfq": 1,  # ADJUST_PREV
    "": 0,  # 不复权
    "none": 0,
    "raw": 0,
}

# 频率映射：项目内部惯例 → 掘金 frequency 字符串
_FREQ_MAP = {
    "1d": "1d",
    "1min": "60s",
    "5min": "300s",
    "15min": "900s",
    "30min": "1800s",
    "60min": "3600s",
    "1": "60s",
    "5": "300s",
    "15": "900s",
    "30": "1800s",
    "60": "3600s",
}


def _make_bridge() -> BridgeAdapter:
    return BridgeAdapter(
        base_url=settings.gmtrade_bridge_base_url,
        bearer_token=settings.gmtrade_bridge_bearer_token,
        account_id=settings.gmtrade_bridge_account_id,
    )


def _is_enabled() -> bool:
    return settings.gm_provider_enabled and bool(settings.gmtrade_bridge_base_url)


def _normalize_date_string(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text_value = str(value).strip()
    if not text_value or text_value.lower() in {"none", "nan", "nat"}:
        return None
    text_value = text_value.replace("/", "-")
    if len(text_value) >= 10:
        candidate = text_value[:10]
        try:
            return date.fromisoformat(candidate).isoformat()
        except ValueError:
            pass
    digits = "".join(ch for ch in text_value if ch.isdigit())
    if len(digits) == 8:
        try:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8])).isoformat()
        except ValueError:
            return None
    return None


def _classify_board(code: str) -> str | None:
    if code.startswith("688"):
        return "star"
    if code.startswith("300") or code.startswith("301"):
        return "chinext"
    if code.startswith("8") or code.startswith("4") or code.startswith("92"):
        return "bse"
    if code.startswith("60"):
        return "sh_main"
    if code.startswith("00") or code.startswith("001") or code.startswith("002"):
        return "sz_main"
    return None


def _pick_first_share_value(
    item: dict[str, Any], keys: tuple[str, ...]
) -> float | None:
    for key in keys:
        if key not in item:
            continue
        value = _safe_float(item.get(key))
        if value is not None:
            return value
    return None


class GmProvider:
    """掘金量化数据 provider，封装 BridgeAdapter 为统一 ProviderResult。"""

    provider_name = "gm_provider"

    def __init__(self) -> None:
        self._bridge: BridgeAdapter | None = None

    def _get_bridge(self) -> BridgeAdapter:
        if self._bridge is None:
            self._bridge = _make_bridge()
        return self._bridge

    def _persist_security_instruments(self, rows: list[dict[str, Any]]) -> None:
        payload = []
        for row in rows:
            symbol = str(row.get("code") or "").strip()
            if not symbol:
                continue
            payload.append(
                {
                    "symbol": symbol,
                    "name": str(row.get("name") or "").strip() or None,
                    "exchange": str(row.get("exchange") or "").strip() or None,
                    "board": str(row.get("board") or "").strip() or None,
                    "listed_date": _normalize_date_string(row.get("listed_date")),
                    "total_shares": _safe_float(row.get("total_shares")),
                    "float_shares": _safe_float(row.get("float_shares")),
                    "source": self.provider_name,
                }
            )
        if not payload:
            return

        db = SessionLocal()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO security_instruments (
                        symbol,
                        name,
                        exchange,
                        board,
                        listed_date,
                        total_shares,
                        float_shares,
                        source
                    ) VALUES (
                        :symbol,
                        :name,
                        :exchange,
                        :board,
                        :listed_date,
                        :total_shares,
                        :float_shares,
                        :source
                    )
                    ON CONFLICT (symbol) DO UPDATE SET
                        name = EXCLUDED.name,
                        exchange = EXCLUDED.exchange,
                        board = EXCLUDED.board,
                        listed_date = EXCLUDED.listed_date,
                        total_shares = EXCLUDED.total_shares,
                        float_shares = EXCLUDED.float_shares,
                        source = EXCLUDED.source,
                        cached_at = NOW(),
                        updated_at = NOW()
                    """
                ),
                payload,
            )
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("security_instruments 落库失败", exc_info=True)
        finally:
            db.close()

    # ------------------------------------------------------------------
    # 历史日线
    # ------------------------------------------------------------------

    def get_daily_bars(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        adjust: str = "hfq",
    ) -> ProviderResult:
        if not _is_enabled():
            return self._unavailable("get_daily_bars")

        def _norm_date(value: str) -> str:
            text_val = value.strip()
            if len(text_val) == 8 and text_val.isdigit():
                return f"{text_val[:4]}-{text_val[4:6]}-{text_val[6:]}"
            return text_val[:10]

        query = {
            "provider": self.provider_name,
            "symbol": symbol,
            "start_date": start_date,
            "end_date": end_date,
            "adjust": adjust,
        }
        try:
            sd = _norm_date(start_date)
            ed = _norm_date(end_date)
            query["start_date"] = sd
            query["end_date"] = ed
            bridge = self._get_bridge()
            adjust_key = str(adjust or "").strip().lower()
            gm_adjust = _ADJUST_MAP[adjust_key]
            query["gm_adjust"] = gm_adjust
            # 掘金 start_time/end_time 格式 YYYY-MM-DD HH:MM:SS
            st = f"{sd} 00:00:00"
            et = f"{ed} 23:59:59"
            data = bridge.get_market_history(
                symbol=symbol,
                frequency="1d",
                start_time=st,
                end_time=et,
                adjust=gm_adjust,
            )
            if data is None:
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info=query,
                    error_message="gm_provider get_daily_bars: bridge 返回 None",
                )
            items = data.get("items") or []
            if not items:
                item = data.get("item")
                if item:
                    items = [item]
            if not items:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="gm_provider get_daily_bars: 无数据",
                )
            df = self._items_to_daily_df(items)
            if df.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="gm_provider get_daily_bars: 转换后为空",
                )
            return ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info={**query, "source": self.provider_name, "rows": len(df)},
            )
        except Exception as exc:
            logger.debug("gm_provider get_daily_bars 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"gm_provider get_daily_bars 异常: {exc}",
            )

    @staticmethod
    def _items_to_daily_df(items: list[dict[str, Any]]) -> pd.DataFrame:
        """将 bridge 返回的 items 转换为与 AkShare 日线契约兼容的 DataFrame。"""
        rows = []
        for item in items:
            # 掘金字段: eob/bob (时间), open, high, low, close, volume, amount, pre_close
            eob = item.get("eob") or item.get("bob") or ""
            date_str = str(eob)[:10]
            if not date_str or date_str == "None":
                continue
            rows.append(
                {
                    "date": date_str,
                    "open": _safe_float(item.get("open")),
                    "high": _safe_float(item.get("high")),
                    "low": _safe_float(item.get("low")),
                    "close": _safe_float(item.get("close")),
                    "volume": _safe_float(item.get("volume")),
                    "amount": _safe_float(item.get("amount")),
                    "turnover_rate": _safe_float(item.get("turnover_rate")),
                    "amplitude": None,
                    "pct_change": None,
                    "change": None,
                }
            )
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows)
        df["__bt_date_key"] = df["date"]
        return df.sort_values("date").reset_index(drop=True)

    # ------------------------------------------------------------------
    # 分钟线
    # ------------------------------------------------------------------

    def get_minute_bars(
        self,
        symbol: str,
        trade_date: str,
        freq: str = "1min",
    ) -> ProviderResult:
        if not _is_enabled():
            return self._unavailable("get_minute_bars")

        query = {
            "provider": self.provider_name,
            "symbol": symbol,
            "trade_date": trade_date,
            "freq": freq,
        }
        gm_freq = _FREQ_MAP.get(str(freq).lower())
        if gm_freq is None:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                degrade_reason=f"gm_provider 不支持频率 freq={freq}",
            )
        try:
            bridge = self._get_bridge()
            st = f"{trade_date[:10]} 09:00:00"
            et = f"{trade_date[:10]} 16:00:00"
            data = bridge.get_market_history(
                symbol=symbol,
                frequency=gm_freq,
                start_time=st,
                end_time=et,
            )
            if data is None:
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info=query,
                    error_message="gm_provider get_minute_bars: bridge 返回 None",
                )
            items = data.get("items") or []
            if not items:
                item = data.get("item")
                if item:
                    items = [item]
            if not items:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="gm_provider get_minute_bars: 无数据",
                )
            df = self._items_to_minute_df(items, trade_date)
            if df.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="gm_provider get_minute_bars: 转换后为空",
                )
            return ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info={**query, "source": self.provider_name, "rows": len(df)},
            )
        except Exception as exc:
            logger.debug("gm_provider get_minute_bars 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"gm_provider get_minute_bars 异常: {exc}",
            )

    @staticmethod
    def _items_to_minute_df(
        items: list[dict[str, Any]], trade_date: str
    ) -> pd.DataFrame:
        rows = []
        for item in items:
            eob = item.get("eob") or item.get("bob") or ""
            time_str = str(eob)[:19]  # YYYY-MM-DD HH:MM:SS
            if not time_str or time_str == "None":
                continue
            rows.append(
                {
                    "time": time_str,
                    "date": trade_date[:10],
                    "open": _safe_float(item.get("open")),
                    "high": _safe_float(item.get("high")),
                    "low": _safe_float(item.get("low")),
                    "close": _safe_float(item.get("close")),
                    "volume": _safe_float(item.get("volume")),
                    "amount": _safe_float(item.get("amount")),
                }
            )
        if not rows:
            return pd.DataFrame()
        df = pd.DataFrame(rows)
        df["time"] = pd.to_datetime(df["time"])
        return df.sort_values("time").reset_index(drop=True)

    # ------------------------------------------------------------------
    # 交易日历
    # ------------------------------------------------------------------

    def get_trade_calendar(
        self,
        start_date: str,
        end_date: str,
        exchange: str = "SSE",
    ) -> ProviderResult:
        if not _is_enabled():
            return self._unavailable("get_trade_calendar")

        query = {
            "provider": self.provider_name,
            "start_date": start_date,
            "end_date": end_date,
            "exchange": exchange,
        }
        # 掘金 exchange 格式: SHSE / SZSE
        gm_exchange = "SHSE" if exchange.upper() in ("SSE", "SHSE", "SH") else "SZSE"
        try:
            bridge = self._get_bridge()
            data = bridge.get_trading_dates(
                exchange=gm_exchange,
                start_date=start_date[:10],
                end_date=end_date[:10],
            )
            if data is None:
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info=query,
                    error_message="gm_provider get_trade_calendar: bridge 返回 None",
                )
            items = data.get("items") or []
            if not items:
                item = data.get("item")
                if item:
                    items = [item]
            # items 可能是日期字符串列表，也可能是 dict 列表
            dates: list[str] = []
            for item in items:
                if isinstance(item, str):
                    dates.append(item[:10])
                elif isinstance(item, dict):
                    val = (
                        item.get("trade_date") or item.get("date") or item.get("value")
                    )
                    if val:
                        dates.append(str(val)[:10])
            if not dates:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="gm_provider get_trade_calendar: 无数据",
                )
            dates.sort()
            return ProviderResult(
                status=ProviderStatus.OK,
                data=dates,
                query_info={**query, "source": self.provider_name, "count": len(dates)},
            )
        except Exception as exc:
            logger.debug("gm_provider get_trade_calendar 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"gm_provider get_trade_calendar 异常: {exc}",
            )

    # ------------------------------------------------------------------
    # 指数成分股
    # ------------------------------------------------------------------

    def get_index_constituents(
        self,
        index_code: str = "000300",
    ) -> ProviderResult:
        if not _is_enabled():
            return self._unavailable("get_index_constituents")

        query = {"provider": self.provider_name, "index_code": index_code}
        try:
            bridge = self._get_bridge()
            data = bridge.get_index_constituents(index_code)
            if data is None:
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info=query,
                    error_message="gm_provider get_index_constituents: bridge 返回 None",
                )
            items = data.get("items") or []
            if not items:
                item = data.get("item")
                if item:
                    items = [item]
            if not items:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="gm_provider get_index_constituents: 无数据",
                )
            df = pd.DataFrame(items)
            return ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info={**query, "source": self.provider_name, "rows": len(df)},
            )
        except Exception as exc:
            logger.debug("gm_provider get_index_constituents 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"gm_provider get_index_constituents 异常: {exc}",
            )

    # ------------------------------------------------------------------
    # A 股列表
    # ------------------------------------------------------------------

    def get_stock_list(self) -> ProviderResult:
        if not _is_enabled():
            return self._unavailable("get_stock_list")

        query = {"provider": self.provider_name}
        try:
            bridge = self._get_bridge()
            # 通过 instrumentinfos 获取全量 A 股
            data = bridge.get_instrumentinfos(symbols="SHSE.*, SZSE.*")
            if data is None:
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info=query,
                    error_message="gm_provider get_stock_list: bridge 返回 None",
                )
            items = data.get("items") or []
            if not items:
                item = data.get("item")
                if item:
                    items = [item]
            if not items:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="gm_provider get_stock_list: 无数据",
                )
            # 转为与 AkShare stock_info_a_code_name 兼容的格式
            rows = []
            for item in items:
                symbol = item.get("symbol") or item.get("sec_id") or ""
                # 提取 6 位代码
                code = symbol.split(".")[-1] if "." in symbol else symbol
                if not code or len(code) < 6:
                    continue
                name = item.get("sec_name") or item.get("symbol_name") or ""
                exchange = item.get("exchange") or (
                    symbol.split(".")[0] if "." in symbol else None
                )
                rows.append(
                    {
                        "code": code,
                        "name": name,
                        "exchange": exchange,
                        "board": item.get("board") or _classify_board(code),
                        "listed_date": _normalize_date_string(
                            item.get("listed_date") or item.get("list_date")
                        ),
                        "total_shares": _pick_first_share_value(
                            item,
                            (
                                "total_shares",
                                "total_share",
                                "shares_total",
                            ),
                        ),
                        "float_shares": _pick_first_share_value(
                            item,
                            (
                                "float_shares",
                                "float_share",
                                "circulating_shares",
                                "shares_float",
                            ),
                        ),
                    }
                )
            if not rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="gm_provider get_stock_list: 解析后为空",
                )
            self._persist_security_instruments(rows)
            df = pd.DataFrame(rows)
            return ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info={**query, "source": self.provider_name, "rows": len(df)},
            )
        except Exception as exc:
            logger.debug("gm_provider get_stock_list 失败: %s", exc)
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=f"gm_provider get_stock_list 异常: {exc}",
            )

    # ------------------------------------------------------------------

    @staticmethod
    def _unavailable(method: str) -> ProviderResult:
        return ProviderResult(
            status=ProviderStatus.UNAVAILABLE,
            degrade_reason=f"gm_provider 未启用，方法 {method} 不可用",
        )


def _safe_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
