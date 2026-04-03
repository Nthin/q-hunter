"""BaoStock 分钟线数据 provider。

提供 5 分钟线历史数据，用于 dev_vwap / tail_volume_ratio 等因子计算。
查询链路：PostgreSQL 缓存 → BaoStock API → 写回缓存。
"""
from __future__ import annotations

import json
import logging
import threading

import pandas as pd

from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.baostock")


class BaostockProvider:
    """BaoStock 5 分钟线 provider，带 PostgreSQL 持久缓存。"""

    provider_name = "baostock"

    def __init__(self) -> None:
        self._logged_in = False
        self._login_lock = threading.Lock()

    def _ensure_login(self) -> None:
        if self._logged_in:
            return
        with self._login_lock:
            if self._logged_in:
                return
            import baostock as bs
            lg = bs.login()
            if lg.error_code != "0":
                logger.warning("BaoStock 登录失败: %s %s", lg.error_code, lg.error_msg)
            else:
                self._logged_in = True

    @staticmethod
    def _to_bs_code(symbol: str) -> str:
        """将 6 位代码转为 BaoStock 格式 (sh.600000 / sz.000001)。"""
        code = str(symbol).strip().zfill(6)
        if code.startswith("6"):
            return f"sh.{code}"
        return f"sz.{code}"

    def _read_cache(self, symbol: str, trade_date: str, freq: str) -> pd.DataFrame | None:
        """从 PostgreSQL 读取缓存的分钟线。"""
        try:
            from app.db.engine import SessionLocal
            from app.db.models import MinuteBarCache
            db = SessionLocal()
            try:
                row = (
                    db.query(MinuteBarCache)
                    .filter(
                        MinuteBarCache.symbol == symbol,
                        MinuteBarCache.trade_date == trade_date,
                        MinuteBarCache.freq == freq,
                    )
                    .first()
                )
                if row is not None and row.bar_data:
                    return pd.DataFrame(row.bar_data)
                return None
            finally:
                db.close()
        except Exception:
            logger.debug("分钟线缓存读取失败", exc_info=True)
            return None

    def _write_cache(self, symbol: str, trade_date: str, freq: str, df: pd.DataFrame) -> None:
        """将分钟线写入 PostgreSQL 缓存。"""
        try:
            from app.db.engine import SessionLocal
            from app.db.models import MinuteBarCache
            bar_data = json.loads(df.to_json(orient="records", date_format="iso"))
            db = SessionLocal()
            try:
                existing = (
                    db.query(MinuteBarCache)
                    .filter(
                        MinuteBarCache.symbol == symbol,
                        MinuteBarCache.trade_date == trade_date,
                        MinuteBarCache.freq == freq,
                    )
                    .first()
                )
                if existing is not None:
                    existing.bar_data = bar_data
                else:
                    db.add(MinuteBarCache(
                        symbol=symbol,
                        trade_date=trade_date,
                        freq=freq,
                        bar_data=bar_data,
                    ))
                db.commit()
            except Exception:
                db.rollback()
                logger.debug("分钟线缓存写入失败", exc_info=True)
            finally:
                db.close()
        except Exception:
            logger.debug("分钟线缓存写入异常", exc_info=True)

    def get_minute_bars(
            self,
            symbol: str,
            trade_date: str,
            freq: str = "5",
    ) -> ProviderResult:
        """获取历史分钟线数据（默认 5 分钟线）。

        Parameters
        ----------
        symbol : 6 位股票代码
        trade_date : YYYY-MM-DD
        freq : "5" / "15" / "30" / "60"
        """
        code6 = str(symbol).strip().zfill(6)
        query_info = {
            "provider": self.provider_name,
            "symbol": code6,
            "trade_date": trade_date,
            "freq": freq,
        }

        # 1. 查 PostgreSQL 缓存
        cached_df = self._read_cache(code6, trade_date, freq)
        if cached_df is not None and not cached_df.empty:
            return ProviderResult(
                status=ProviderStatus.OK,
                data=cached_df,
                query_info={**query_info, "source": "pg_cache"},
            )

        # 2. 调用 BaoStock API
        try:
            self._ensure_login()
            import baostock as bs

            bs_code = self._to_bs_code(code6)
            rs = bs.query_history_k_data_plus(
                bs_code,
                "date,time,code,open,high,low,close,volume,amount",
                start_date=trade_date,
                end_date=trade_date,
                frequency=freq,
                adjustflag="2",  # 前复权
            )
            if rs.error_code != "0":
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    query_info=query_info,
                    error_message=f"BaoStock 查询失败: {rs.error_code} {rs.error_msg}",
                )

            rows = []
            while rs.next():
                rows.append(rs.get_row_data())
            if not rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query_info,
                    degrade_reason=f"BaoStock 返回空数据: {code6} {trade_date}",
                )

            df = pd.DataFrame(rows, columns=rs.fields)
            # 转换数值类型
            for col in ["open", "high", "low", "close", "volume", "amount"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce")

            # 3. 写入 PostgreSQL 缓存
            self._write_cache(code6, trade_date, freq, df)

            return ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info={**query_info, "source": "baostock_api", "rows": len(df)},
            )
        except Exception as e:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query_info,
                error_message=f"BaoStock 调用异常: {e}",
            )
