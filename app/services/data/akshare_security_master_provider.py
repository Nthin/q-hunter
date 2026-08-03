"""AkShare 证券基础信息 sub-provider。

包含：A 股列表、个股股本（多源 fallback）、业务基础信息、高管/股东变动、
业绩预测、daily_basic 估值批查。由原 ``AkshareProvider`` 拆出（Phase B-4）。
"""

from __future__ import annotations

import time
from datetime import date, datetime
from typing import Any

import akshare as ak
import pandas as pd
from sqlalchemy import bindparam, text

from app.core.config import settings
from app.db.engine import SessionLocal
from app.services.data.akshare_provider_base import (
    BaseAkshareProvider,
    _CST,
    _get_gm_provider,
    logger,
)
from app.services.data.provider_base import ProviderResult, ProviderStatus
from app.services.data.xueqiu_provider import XueqiuProvider

_stockdb_provider_instance = None


def _get_stockdb_provider():
    """延迟初始化 StockDBProvider，避免默认未启用时产生额外依赖。"""
    global _stockdb_provider_instance
    if _stockdb_provider_instance is None:
        from app.services.data.stockdb_provider import StockDBProvider

        _stockdb_provider_instance = StockDBProvider()
    return _stockdb_provider_instance


class SecurityMasterProvider(BaseAkshareProvider):
    """A 股列表 / 个股股本 / 业务信息 / 股东高管变动 / 业绩预测 / daily_basic。"""

    # ------------------------------------------------------------------
    # 全量 A 股列表 落库 + DataFrame 准备
    # ------------------------------------------------------------------

    def _persist_stock_list_to_security_instruments(
        self,
        df: pd.DataFrame | None,
        *,
        source: str | None = None,
    ) -> None:
        prepared = self._prepare_stock_list_df(df)
        if prepared.empty:
            return

        payload: list[dict[str, Any]] = []
        for _, row in prepared.iterrows():
            symbol = str(row.get("code") or "").strip().zfill(6)
            if len(symbol) != 6 or not symbol.isdigit():
                continue
            payload.append(
                {
                    "symbol": symbol,
                    "name": str(row.get("name") or "").strip() or None,
                    "exchange": str(row.get("exchange") or "").strip() or None,
                    "board": str(row.get("board") or "").strip() or None,
                    "listed_date": self._normalize_stock_list_date(
                        row.get("listed_date")
                    ),
                    "source": str(source or self.provider_name).strip()
                    or self.provider_name,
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
                        source
                    ) VALUES (
                        :symbol,
                        :name,
                        :exchange,
                        :board,
                        :listed_date,
                        :source
                    )
                    ON CONFLICT (symbol) DO UPDATE SET
                        name = COALESCE(EXCLUDED.name, security_instruments.name),
                        exchange = COALESCE(EXCLUDED.exchange, security_instruments.exchange),
                        board = COALESCE(EXCLUDED.board, security_instruments.board),
                        listed_date = COALESCE(EXCLUDED.listed_date, security_instruments.listed_date),
                        source = COALESCE(EXCLUDED.source, security_instruments.source),
                        cached_at = NOW(),
                        updated_at = NOW()
                    """
                ),
                payload,
            )
            db.commit()
        except Exception:
            db.rollback()
            logger.warning("security_instruments 基础信息落库失败", exc_info=True)
        finally:
            db.close()

    @staticmethod
    def _extract_share_info_rows(df: pd.DataFrame | None) -> dict[str, Any]:
        if df is None or df.empty:
            return {}

        key_col = None
        value_col = None
        for col in df.columns:
            lowered = str(col).strip().lower()
            if lowered in {"item", "name", "指标", "项目"}:
                key_col = col
            elif lowered in {"value", "val", "值", "最新值"}:
                value_col = col

        if key_col is None and len(df.columns) >= 1:
            key_col = df.columns[0]
        if value_col is None and len(df.columns) >= 2:
            value_col = df.columns[1]
        if key_col is None or value_col is None:
            return {}

        result: dict[str, Any] = {}
        for _, row in df.iterrows():
            key = str(row.get(key_col) if key_col else "").strip()
            if not key:
                continue
            result[key] = row.get(value_col)
        return result

    @classmethod
    def _prepare_stock_list_df(cls, df: pd.DataFrame | None) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame(
                columns=["code", "name", "exchange", "board", "listed_date"]
            )

        code_col = None
        name_col = None
        exchange_col = None
        board_col = None
        listed_date_col = None
        for col in df.columns:
            lower = str(col).strip().lower()
            if lower in {"code", "代码", "股票代码", "symbol", "证券代码"}:
                code_col = col
            elif lower in {
                "name",
                "名称",
                "股票名称",
                "sec_name",
                "symbol_name",
                "证券简称",
            }:
                name_col = col
            elif lower in {"exchange", "交易所"}:
                exchange_col = col
            elif lower in {"board", "板块"}:
                board_col = col
            elif lower in {"listed_date", "listeddate", "list_date", "上市日期"}:
                listed_date_col = col

        rows: list[dict[str, Any]] = []
        for _, row in df.iterrows():
            raw_code = str(row.get(code_col) if code_col else "").strip()
            if not raw_code:
                continue
            code = cls._to_symbol_6(raw_code).zfill(6)
            if len(code) != 6 or not code.isdigit():
                continue
            rows.append(
                {
                    "code": code,
                    "name": str(row.get(name_col) if name_col else "").strip(),
                    "exchange": str(
                        row.get(exchange_col) if exchange_col else ""
                    ).strip()
                    or None,
                    "board": str(row.get(board_col) if board_col else "")
                    .strip()
                    .lower()
                    or cls._classify_stock_board(code),
                    "listed_date": cls._normalize_stock_list_date(
                        row.get(listed_date_col) if listed_date_col else None
                    ),
                }
            )
        prepared = pd.DataFrame(rows)
        if prepared.empty:
            return pd.DataFrame(
                columns=["code", "name", "exchange", "board", "listed_date"]
            )
        prepared = prepared.drop_duplicates(subset=["code"], keep="last")
        return prepared.reset_index(drop=True)

    def _enrich_stock_list_from_db(self, df: pd.DataFrame | None) -> pd.DataFrame:
        prepared = self._prepare_stock_list_df(df)
        if prepared.empty:
            return prepared

        symbols = prepared["code"].astype(str).str.strip().tolist()
        if not symbols:
            return prepared

        db = SessionLocal()
        try:
            rows = db.execute(
                text(
                    """
                    SELECT
                        symbol AS code,
                        name,
                        exchange,
                        board,
                        listed_date
                    FROM security_instruments
                    WHERE symbol IN :symbols
                    """
                ).bindparams(bindparam("symbols", expanding=True)),
                {"symbols": symbols},
            ).mappings()
            snapshot = pd.DataFrame(list(rows))
        except Exception:
            db.rollback()
            logger.debug(
                "security_instruments 查询失败，股票列表按原始结果返回", exc_info=True
            )
            return prepared
        finally:
            db.close()

        if snapshot.empty:
            return prepared

        merged = prepared.merge(snapshot, on="code", how="left", suffixes=("", "_db"))
        for field in ("name", "exchange", "board", "listed_date"):
            db_field = f"{field}_db"
            if db_field not in merged.columns:
                continue
            merged[field] = merged[field].where(
                merged[field].notna() & (merged[field].astype(str).str.strip() != ""),
                merged[db_field],
            )
            merged = merged.drop(columns=[db_field])
        return self._prepare_stock_list_df(merged)

    # ------------------------------------------------------------------
    # 单股股本信息 - 多源 helper
    # ------------------------------------------------------------------

    def _get_individual_share_info_eastmoney(self, symbol_6: str) -> ProviderResult:
        query = {
            "provider": "eastmoney",
            "operation": "get_individual_share_info_eastmoney",
            "symbol_6": symbol_6,
        }
        return ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info=query,
            degrade_reason="该 Eastmoney 数据源已因 qh 不稳定验证从生产链路下线",
        )

    def _get_individual_share_info_xueqiu(self, symbol_6: str) -> ProviderResult:
        if self._xueqiu_provider is None:
            self._xueqiu_provider = XueqiuProvider()
        result = self._xueqiu_provider.get_company_profile(symbol=symbol_6)
        if result.status != ProviderStatus.OK or not isinstance(result.data, dict):
            return result
        listed_date = self._normalize_stock_list_date(result.data.get("listed_date"))
        if listed_date is None:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=result.query_info,
                degrade_reason="雪球 company_profile 缺少上市日期",
            )
        return ProviderResult(
            status=ProviderStatus.OK,
            data={
                "code": symbol_6,
                "listed_date": listed_date,
                "source": "xueqiu",
            },
            query_info=result.query_info,
        )

    def _get_individual_share_info_baostock(self, symbol_6: str) -> ProviderResult:
        query = {
            "provider": "baostock",
            "operation": "query_stock_basic",
            "symbol_6": symbol_6,
        }
        try:
            import baostock as bs

            with self._baostock_lock:
                login_result = bs.login()
                if login_result.error_code != "0":
                    return ProviderResult(
                        status=ProviderStatus.ERROR,
                        query_info=query,
                        error_message=(
                            "get_individual_share_info(query_stock_basic) 登录失败 | "
                            f"error: {login_result.error_code}: {login_result.error_msg}"
                        ),
                    )
                try:
                    rs = bs.query_stock_basic(code=self._to_baostock_code(symbol_6))
                    if rs.error_code != "0":
                        return ProviderResult(
                            status=ProviderStatus.ERROR,
                            query_info=query,
                            error_message=(
                                "get_individual_share_info(query_stock_basic) 查询失败 | "
                                f"error: {rs.error_code}: {rs.error_msg}"
                            ),
                        )
                    rows: list[list[Any]] = []
                    while rs.next():
                        rows.append(rs.get_row_data())
                    if not rows:
                        return ProviderResult(
                            status=ProviderStatus.MISSING_DATA,
                            query_info=query,
                            degrade_reason="BaoStock 未返回个股基础信息",
                        )

                    df = pd.DataFrame(rows, columns=rs.fields)
                    row = df.iloc[0].to_dict()
                    listed_date = self._normalize_stock_list_date(
                        self._pick_first_value(
                            row,
                            (
                                "ipoDate",
                                "上市时间",
                                "上市日期",
                            ),
                        )
                    )
                    if listed_date is None:
                        return ProviderResult(
                            status=ProviderStatus.MISSING_DATA,
                            query_info=query,
                            degrade_reason="BaoStock 个股基础信息缺少上市日期",
                        )
                    return ProviderResult(
                        status=ProviderStatus.OK,
                        data={
                            "code": symbol_6,
                            "total_shares": None,
                            "float_shares": None,
                            "listed_date": listed_date,
                            "source": "baostock",
                        },
                        query_info=query,
                    )
                finally:
                    try:
                        bs.logout()
                    except Exception:
                        logger.debug(
                            "BaoStock 登出失败 | symbol=%s", symbol_6, exc_info=True
                        )
        except Exception as exc:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query,
                error_message=self._build_error_message(
                    "get_individual_share_info(query_stock_basic)", query, exc
                ),
            )

    # ------------------------------------------------------------------
    # 业务基础信息（同花顺主营介绍）
    # ------------------------------------------------------------------

    def get_stock_business_info(self, symbol: str) -> ProviderResult:
        """获取同花顺主营介绍（最小字段规范）。"""
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "stock_zyjs_ths",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        cache_key = ("stock_business_info", symbol_6)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        api_func = getattr(ak, "stock_zyjs_ths", None)
        if not callable(api_func):
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message="ak.stock_zyjs_ths 不可用",
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        try:
            df = self._call_with_retry(api_func, symbol=symbol_6)
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stock_zyjs_ths 返回空数据",
                )
                self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
                return result

            row = df.iloc[0].to_dict()
            code = self._pick_first_value(
                row,
                ("股票代码", "代码", "证券代码", "symbol", "code"),
            )
            main_business = self._pick_first_value(
                row,
                ("主营业务", "主营", "主营范围"),
            )
            product_type = self._pick_first_value(row, ("产品类型", "业务类型"))
            product_name = self._pick_first_value(row, ("产品名称", "主要产品"))
            business_scope = self._pick_first_value(row, ("经营范围", "经营范围描述"))

            result = ProviderResult(
                status=ProviderStatus.OK,
                data={
                    "股票代码": str(code).strip() if code is not None else symbol_6,
                    "主营业务": None
                    if main_business is None
                    else str(main_business).strip(),
                    "产品类型": None
                    if product_type is None
                    else str(product_type).strip(),
                    "产品名称": None
                    if product_name is None
                    else str(product_name).strip(),
                    "经营范围": None
                    if business_scope is None
                    else str(business_scope).strip(),
                },
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            return result
        except Exception as e:
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_stock_business_info(stock_zyjs_ths)", query, e
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

    # ------------------------------------------------------------------
    # 股东 / 高管变动
    # ------------------------------------------------------------------

    def get_management_change(self, symbol: str) -> ProviderResult:
        """获取高管持股变动。"""
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "management_change",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        cache_key = ("management_change", symbol_6)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        api_func = getattr(ak, "stock_ggcg_em", None)
        if not callable(api_func):
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message="ak.stock_ggcg_em 不可用",
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        try:
            df = self._call_with_retry(api_func, symbol=symbol_6)
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stock_ggcg_em 返回空数据",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result

            result = ProviderResult(
                status=ProviderStatus.OK,
                data=df.reset_index(drop=True),
                query_info={**query, "source": "stock_ggcg_em"},
            )
            self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as e:
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_management_change(stock_ggcg_em)", query, e
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

    def get_shareholder_change(self, symbol: str) -> ProviderResult:
        """获取股东持股变动。"""
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "shareholder_change",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        cache_key = ("shareholder_change", symbol_6)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        api_func = getattr(ak, "stock_gdfx_holding_change_em", None)
        if not callable(api_func):
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message="ak.stock_gdfx_holding_change_em 不可用",
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        try:
            df = self._call_with_retry(api_func, symbol=symbol_6)
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stock_gdfx_holding_change_em 返回空数据",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result

            result = ProviderResult(
                status=ProviderStatus.OK,
                data=df.reset_index(drop=True),
                query_info={**query, "source": "stock_gdfx_holding_change_em"},
            )
            self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as e:
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_shareholder_change(stock_gdfx_holding_change_em)", query, e
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

    def get_profit_forecast(self, symbol: str, indicator: str) -> ProviderResult:
        """获取盈利预测数据。"""
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "profit_forecast",
            "symbol": symbol,
            "symbol_6": symbol_6,
            "indicator": indicator,
        }
        cache_key = ("profit_forecast", symbol_6, indicator)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        api_func = getattr(ak, "stock_profit_forecast_em", None)
        if not callable(api_func):
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message="ak.stock_profit_forecast_em 不可用",
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        try:
            try:
                df = self._call_with_retry(
                    api_func, symbol=symbol_6, indicator=indicator
                )
            except TypeError:
                logger.debug(
                    "get_profit_forecast indicator 参数不兼容，降级为 symbol-only 调用 | symbol=%s indicator=%s",
                    symbol_6,
                    indicator,
                )
                df = self._call_with_retry(api_func, symbol=symbol_6)

            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stock_profit_forecast_em 返回空数据",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result

            result = ProviderResult(
                status=ProviderStatus.OK,
                data=df.reset_index(drop=True),
                query_info={**query, "source": "stock_profit_forecast_em"},
            )
            self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as e:
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_profit_forecast(stock_profit_forecast_em)", query, e
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

    # ------------------------------------------------------------------
    # 单股静态基础信息（股本缺失回填）
    # ------------------------------------------------------------------

    def get_individual_share_info(
        self, symbol: str, *, use_stockdb: bool = True
    ) -> ProviderResult:
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "stock_individual_info_em",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        ak_error_message: str | None = None
        total_shares: float | None = None
        float_shares: float | None = None
        listed_date: str | None = None
        listed_date_source: str | None = None
        share_source: str | None = None
        eastmoney_result: ProviderResult | None = None
        xueqiu_result: ProviderResult | None = None

        if (
            use_stockdb
            and settings.stockdb_enabled
            and settings.stockdb_share_info_enabled
        ):
            stockdb_result = _get_stockdb_provider().get_share_info(
                symbol_6,
                datetime.now(_CST).date().isoformat(),
            )
            if stockdb_result.status == ProviderStatus.OK and isinstance(
                stockdb_result.data, dict
            ):
                total_shares = self._parse_share_value(
                    stockdb_result.data.get("total_shares")
                )
                float_shares = self._parse_share_value(
                    stockdb_result.data.get("float_shares")
                )
                if total_shares is not None or float_shares is not None:
                    share_source = "stockdb"

        eastmoney_result = self._get_individual_share_info_eastmoney(symbol_6)
        if eastmoney_result.status == ProviderStatus.OK and isinstance(
            eastmoney_result.data, dict
        ):
            listed_date = self._normalize_stock_list_date(
                eastmoney_result.data.get("listed_date")
            )
            if listed_date is not None:
                listed_date_source = str(
                    eastmoney_result.data.get("source") or "eastmoney"
                )

        if listed_date is None:
            xueqiu_result = self._get_individual_share_info_xueqiu(symbol_6)
            if xueqiu_result.status == ProviderStatus.OK and isinstance(
                xueqiu_result.data, dict
            ):
                listed_date = self._normalize_stock_list_date(
                    xueqiu_result.data.get("listed_date")
                )
                if listed_date is not None:
                    listed_date_source = str(
                        xueqiu_result.data.get("source") or "xueqiu"
                    )

        try:
            df = self._call_with_retry(ak.stock_individual_info_em, symbol=symbol_6)
            item_map = self._extract_share_info_rows(df)
            if item_map:
                total_raw = self._pick_first_value(
                    item_map,
                    (
                        "总股本",
                        "总股本(股)",
                        "A股总股本",
                        "总股本（股）",
                    ),
                )
                float_raw = self._pick_first_value(
                    item_map,
                    (
                        "流通股",
                        "流通股本",
                        "流通A股",
                        "A股流通股",
                        "流通股（股）",
                    ),
                )
                listed_date_raw = self._pick_first_value(
                    item_map,
                    (
                        "上市时间",
                        "上市日期",
                    ),
                )

                ak_total_shares = self._parse_share_value(total_raw)
                ak_float_shares = self._parse_share_value(float_raw)
                if total_shares is None and ak_total_shares is not None:
                    total_shares = ak_total_shares
                    share_source = self.provider_name
                if float_shares is None and ak_float_shares is not None:
                    float_shares = ak_float_shares
                    share_source = self.provider_name
                if listed_date is None:
                    listed_date = self._normalize_stock_list_date(listed_date_raw)
                    if listed_date is not None:
                        listed_date_source = self.provider_name
        except Exception as e:
            ak_error_message = self._build_error_message(
                "get_individual_share_info(stock_individual_info_em)", query, e
            )

        baostock_result: ProviderResult | None = None
        if listed_date is None:
            baostock_result = self._get_individual_share_info_baostock(symbol_6)
            if baostock_result.status == ProviderStatus.OK and isinstance(
                baostock_result.data, dict
            ):
                listed_date = self._normalize_stock_list_date(
                    baostock_result.data.get("listed_date")
                )
                if listed_date is not None:
                    listed_date_source = str(
                        baostock_result.data.get("source") or "baostock"
                    )

        if total_shares is None and float_shares is None and listed_date is None:
            if (
                ak_error_message
                and baostock_result is not None
                and baostock_result.status == ProviderStatus.ERROR
            ):
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    error_message=(
                        f"{ak_error_message} | fallback_baostock="
                        f"{baostock_result.error_message or baostock_result.degrade_reason or 'unknown_error'}"
                    ),
                    query_info=query,
                )
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="未提取到 total_shares/float_shares/listed_date",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data={
                "code": symbol_6,
                "total_shares": total_shares,
                "float_shares": float_shares,
                "listed_date": listed_date,
                "source": share_source or listed_date_source or self.provider_name,
            },
            query_info=query,
        )

    def upsert_security_instrument_shares(self, rows: list[dict[str, Any]]) -> int:
        payload: list[dict[str, Any]] = []
        for row in rows:
            symbol = self._to_symbol_6(
                str(row.get("code") or row.get("symbol") or "")
            ).zfill(6)
            if len(symbol) != 6 or not symbol.isdigit():
                continue

            total_shares = self._parse_share_value(row.get("total_shares"))
            float_shares = self._parse_share_value(row.get("float_shares"))
            listed_date = self._normalize_stock_list_date(row.get("listed_date"))
            if total_shares is None and float_shares is None and listed_date is None:
                continue

            payload.append(
                {
                    "symbol": symbol,
                    "total_shares": total_shares,
                    "float_shares": float_shares,
                    "listed_date": listed_date,
                    "source": str(row.get("source") or self.provider_name),
                }
            )

        if not payload:
            return 0

        db = SessionLocal()
        try:
            db.execute(
                text(
                    """
                    INSERT INTO security_instruments (
                        symbol,
                        total_shares,
                        float_shares,
                        listed_date,
                        source
                    ) VALUES (
                        :symbol,
                        :total_shares,
                        :float_shares,
                        :listed_date,
                        :source
                    )
                    ON CONFLICT (symbol) DO UPDATE SET
                        total_shares = COALESCE(EXCLUDED.total_shares, security_instruments.total_shares),
                        float_shares = COALESCE(EXCLUDED.float_shares, security_instruments.float_shares),
                        listed_date = COALESCE(EXCLUDED.listed_date, security_instruments.listed_date),
                        source = COALESCE(EXCLUDED.source, security_instruments.source),
                        cached_at = NOW(),
                        updated_at = NOW()
                    """
                ),
                payload,
            )
            db.commit()
            return len(payload)
        except Exception:
            db.rollback()
            logger.warning("security_instruments 股本回填落库失败", exc_info=True)
            return 0
        finally:
            db.close()

    def backfill_missing_share_fields(self, limit: int = 30) -> dict[str, Any]:
        hard_limit = max(1, min(int(limit), 200))
        summary: dict[str, Any] = {
            "requested_limit": int(limit),
            "hard_limit": hard_limit,
            "candidates": 0,
            "processed": 0,
            "updated": 0,
            "missing_data": 0,
            "failed": 0,
            "errors": [],
        }

        db = SessionLocal()
        try:
            rows = db.execute(
                text(
                    """
                    SELECT symbol, total_shares, float_shares, listed_date
                    FROM security_instruments
                    WHERE total_shares IS NULL
                       OR float_shares IS NULL
                       OR listed_date IS NULL
                    ORDER BY updated_at ASC
                    LIMIT :limit
                    """
                ),
                {"limit": hard_limit},
            ).mappings()
            missing_by_symbol = {
                str(row.get("symbol") or "").strip(): dict(row)
                for row in rows
                if str(row.get("symbol") or "").strip()
            }
        except Exception:
            db.rollback()
            summary["errors"].append("query_missing_symbols_failed")
            return summary
        finally:
            db.close()

        symbols = list(missing_by_symbol)
        summary["candidates"] = len(symbols)
        if not symbols:
            return summary

        upsert_rows: list[dict[str, Any]] = []
        stockdb_rows: dict[str, dict[str, Any]] = {}
        stockdb_batch_failed = False
        if settings.stockdb_enabled and settings.stockdb_share_info_enabled:
            try:
                stockdb_provider = _get_stockdb_provider()
                stockdb_rows = stockdb_provider.batch_get_share_info(
                    symbols,
                    datetime.now(_CST).date().isoformat(),
                )
                upsert_rows.extend(stockdb_rows.values())
                summary["stockdb_hits"] = len(stockdb_rows)
                metrics = getattr(stockdb_provider, "last_batch_metrics", None)
                if isinstance(metrics, dict):
                    summary["stockdb_mode"] = metrics.get("mode")
                    summary["stockdb_timed_out"] = bool(metrics.get("timed_out"))
                    requested = int(metrics.get("requested") or 0)
                    errors = int(metrics.get("error") or 0)
                    hits = int(metrics.get("hit") or 0)
                    missing = int(metrics.get("missing") or 0)
                    stockdb_batch_failed = bool(
                        metrics.get("batch_failed")
                        or metrics.get("mode") in {"batch_unavailable", "circuit_open"}
                        or (
                            requested > 0
                            and errors >= requested
                            and hits == 0
                            and missing == 0
                        )
                    )
            except Exception:
                logger.debug("StockDB 股本批量补源失败", exc_info=True)
                summary["stockdb_hits"] = 0
                stockdb_batch_failed = True
        summary["stockdb_batch_failed"] = stockdb_batch_failed
        if stockdb_batch_failed:
            logger.warning("StockDB 股本批量补源不可用，本轮逐票回填跳过 StockDB")

        for symbol in symbols:
            stockdb_rec = stockdb_rows.get(symbol)
            missing_row = missing_by_symbol.get(symbol, {})
            if stockdb_rec and missing_row.get("listed_date") is not None:
                total_ready = (
                    missing_row.get("total_shares") is not None
                    or stockdb_rec.get("total_shares") is not None
                )
                float_ready = (
                    missing_row.get("float_shares") is not None
                    or stockdb_rec.get("float_shares") is not None
                )
                if total_ready and float_ready:
                    summary["processed"] += 1
                    continue

            result = self.get_individual_share_info(
                symbol,
                use_stockdb=not stockdb_batch_failed,
            )
            summary["processed"] += 1
            if result.status == ProviderStatus.OK and isinstance(result.data, dict):
                upsert_rows.append(result.data)
            elif result.status == ProviderStatus.MISSING_DATA:
                summary["missing_data"] += 1
            else:
                summary["failed"] += 1
                message = (
                    result.error_message or result.degrade_reason or "unknown_error"
                )
                summary["errors"].append(f"{symbol}: {message}")
            time.sleep(0.25)

        summary["updated"] = self.upsert_security_instrument_shares(upsert_rows)
        if len(summary["errors"]) > 10:
            summary["errors"] = summary["errors"][:10]
            summary["errors_truncated"] = True
        return summary

    # ------------------------------------------------------------------
    # 全量 A 股列表
    # ------------------------------------------------------------------

    def get_stock_list(self) -> ProviderResult:
        """获取全部 A 股列表（含代码、名称等基础信息）。

        查询顺序：内存缓存 → 磁盘缓存 → AkShare API。
        """
        query = {"provider": self.provider_name}
        cache_key = ("stock_list",)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        # GM 前置：优先通过掘金 bridge 获取 A 股列表
        try:
            gm = _get_gm_provider()
            gm_result = gm.get_stock_list()
            if (
                gm_result.available
                and gm_result.data is not None
                and not gm_result.data.empty
            ):
                prepared_df = self._enrich_stock_list_from_db(gm_result.data)
                self._persist_stock_list_to_security_instruments(
                    prepared_df,
                    source=str(gm_result.query_info.get("source") or "gm_provider"),
                )
                result = ProviderResult(
                    status=ProviderStatus.OK,
                    data=prepared_df,
                    query_info={**query, "source": "gm_provider"},
                )
                self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
                try:
                    self._get_disk_cache().put_static(
                        "stock_list", prepared_df.to_dict(orient="records")
                    )
                except Exception:
                    logger.debug("股票列表磁盘缓存写入失败", exc_info=True)
                logger.info("get_stock_list GM 命中 | rows=%d", len(prepared_df))
                return result
        except Exception as exc:
            logger.debug("get_stock_list GM 前置失败，降级 AkShare | err=%s", exc)

        # 尝试磁盘缓存（TTL 24 小时）
        disk_cache = self._get_disk_cache()
        disk_data = disk_cache.get_static("stock_list", ttl_seconds=24 * 60 * 60)
        if disk_data is not None:
            try:
                df = self._enrich_stock_list_from_db(pd.DataFrame(disk_data))
                if not df.empty:
                    self._persist_stock_list_to_security_instruments(
                        df,
                        source="stock_list_disk_cache",
                    )
                    result = ProviderResult(
                        status=ProviderStatus.OK,
                        data=df,
                        query_info={**query, "source": "disk_cache"},
                    )
                    self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
                    try:
                        disk_cache.put_static(
                            "stock_list", df.to_dict(orient="records")
                        )
                    except Exception:
                        logger.debug("股票列表磁盘缓存写入失败", exc_info=True)
                    return result
            except Exception:
                logger.debug("股票列表磁盘缓存反序列化失败", exc_info=True)

        try:
            df = self._call_with_retry(ak.stock_info_a_code_name)
            if df is None or df.empty:
                raise ValueError("stock_info_a_code_name 返回空")
            df = self._enrich_stock_list_from_db(df)
            self._persist_stock_list_to_security_instruments(df, source="akshare")
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            # 写入磁盘缓存
            try:
                disk_cache.put_static("stock_list", df.to_dict(orient="records"))
            except Exception:
                logger.debug("股票列表磁盘缓存写入失败", exc_info=True)
            return result
        except Exception as e:
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_stock_list(stock_info_a_code_name)", query, e
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            return result

    # ------------------------------------------------------------------
    # P1-1: daily_basic 估值补源
    # ------------------------------------------------------------------

    def get_daily_basic_batch(
        self,
        symbols: list[str],
        *,
        trade_date: date | None = None,
        use_cache: bool = True,
    ) -> ProviderResult:
        """批量获取 daily_basic 估值快照（PE/PB/PS/股本）。

        路由顺序：
        1. DB 缓存（daily_basic_snapshots，当日已有则命中返回）
        2. 本地补源：StockDB（pe_ttm/pb/股本），写 DB 缓存
        3. 补充链路：雪球 Screener（pe_ttm/pb/ps_ttm/股本），写 DB 缓存
        任一来源成功即返回 OK；全失败返回 MISSING_DATA。

        所有字段 hard_filter_ready=False，仅作辅助信号。
        """
        query: dict[str, Any] = {
            "provider": self.provider_name,
            "operation": "get_daily_basic_batch",
            "symbols": symbols,
            "trade_date": str(trade_date) if trade_date else "latest",
        }
        if not symbols:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data={},
                query_info=query,
                degrade_reason="symbols 为空",
            )

        today = trade_date or datetime.now(_CST).date()
        result_map: dict[str, dict[str, Any]] = {}

        # 1. 查 DB 缓存
        if use_cache:
            try:
                with SessionLocal() as db:
                    from app.db.models import DailyBasicSnapshot

                    rows = (
                        db.query(DailyBasicSnapshot)
                        .filter(
                            DailyBasicSnapshot.trade_date == today,
                            DailyBasicSnapshot.symbol.in_(symbols),
                        )
                        .all()
                    )
                    for row in rows:
                        if str(row.source).strip() == "eastmoney_ulist":
                            continue
                        result_map[row.symbol] = {
                            "pe_ttm": row.pe_ttm,
                            "pb": row.pb,
                            "ps_ttm": row.ps_ttm,
                            "total_shares": row.total_shares,
                            "float_shares": row.float_shares,
                            "source": row.source,
                        }
            except Exception:
                logger.debug("get_daily_basic_batch DB 缓存查询失败", exc_info=True)

        missing = [s for s in symbols if s not in result_map]
        if not missing:
            return ProviderResult(
                status=ProviderStatus.OK,
                data=result_map,
                query_info={**query, "source": "db_cache"},
            )

        # 2. 本地补源：StockDB（PE/PB/股本）
        still_missing = [s for s in missing if s not in result_map]
        if (
            still_missing
            and settings.stockdb_enabled
            and settings.stockdb_share_info_enabled
        ):
            try:
                stockdb_rows = _get_stockdb_provider().batch_get_share_info(
                    still_missing,
                    today.isoformat(),
                )
                rows_to_write_stockdb: list[dict[str, Any]] = []
                for sym in still_missing:
                    stockdb_rec = stockdb_rows.get(sym)
                    if not stockdb_rec:
                        continue
                    entry = {
                        "pe_ttm": stockdb_rec.get("pe_ttm"),
                        "pb": stockdb_rec.get("pb"),
                        "ps_ttm": None,
                        "total_shares": stockdb_rec.get("total_shares"),
                        "float_shares": stockdb_rec.get("float_shares"),
                        "source": "stockdb",
                    }
                    if not any(
                        entry.get(field) is not None
                        for field in ("pe_ttm", "pb", "total_shares", "float_shares")
                    ):
                        continue
                    result_map[sym] = entry
                    rows_to_write_stockdb.append(
                        {**entry, "symbol": sym, "trade_date": today}
                    )
                if rows_to_write_stockdb:
                    try:
                        with SessionLocal() as db:
                            db.execute(
                                text(
                                    """
                                    INSERT INTO daily_basic_snapshots (
                                        symbol,
                                        trade_date,
                                        pe_ttm,
                                        pb,
                                        ps_ttm,
                                        total_shares,
                                        float_shares,
                                        source,
                                        fetched_at
                                    ) VALUES (
                                        :symbol,
                                        :trade_date,
                                        :pe_ttm,
                                        :pb,
                                        :ps_ttm,
                                        :total_shares,
                                        :float_shares,
                                        :source,
                                        CURRENT_TIMESTAMP
                                    )
                                    ON CONFLICT (symbol, trade_date) DO UPDATE SET
                                        pe_ttm = COALESCE(EXCLUDED.pe_ttm, daily_basic_snapshots.pe_ttm),
                                        pb = COALESCE(EXCLUDED.pb, daily_basic_snapshots.pb),
                                        ps_ttm = COALESCE(EXCLUDED.ps_ttm, daily_basic_snapshots.ps_ttm),
                                        total_shares = COALESCE(EXCLUDED.total_shares, daily_basic_snapshots.total_shares),
                                        float_shares = COALESCE(EXCLUDED.float_shares, daily_basic_snapshots.float_shares),
                                        source = EXCLUDED.source,
                                        fetched_at = NOW()
                                    """
                                ),
                                rows_to_write_stockdb,
                            )
                            db.commit()
                    except Exception:
                        logger.debug(
                            "get_daily_basic_batch StockDB 写 DB 失败", exc_info=True
                        )
            except Exception:
                logger.debug("get_daily_basic_batch StockDB 失败", exc_info=True)

        # 3. 补充链路（低频）：雪球 Screener
        still_missing = [s for s in missing if s not in result_map]
        xueqiu_provider = self._get_xueqiu_provider()
        if still_missing and xueqiu_provider is not None:
            try:
                xueqiu_page_size = 90
                xueqiu_max_pages = 80
                xq_result = xueqiu_provider.get_screener_share_records(
                    page_size=xueqiu_page_size,
                    max_pages=xueqiu_max_pages,
                    sleep_seconds=0.2,
                )
                if xq_result.status == ProviderStatus.OK and isinstance(
                    xq_result.data, dict
                ):
                    xq_records: list[dict[str, Any]] = xq_result.data.get("records", [])
                    xq_by_symbol = {
                        r["symbol"]: r for r in xq_records if r.get("symbol")
                    }
                    rows_to_write_xq: list[dict[str, Any]] = []
                    for sym in still_missing:
                        xq_rec = xq_by_symbol.get(sym)
                        if not xq_rec:
                            continue
                        entry = {
                            "pe_ttm": xq_rec.get("pe_ttm"),
                            "pb": xq_rec.get("pb"),
                            "ps_ttm": xq_rec.get("ps_ttm"),
                            "total_shares": xq_rec.get("total_shares"),
                            "float_shares": xq_rec.get("float_shares"),
                            "source": "xueqiu_screener",
                        }
                        result_map[sym] = entry
                        rows_to_write_xq.append(
                            {**entry, "symbol": sym, "trade_date": today}
                        )
                    # 写 DB 缓存
                    try:
                        with SessionLocal() as db:
                            from app.db.models import DailyBasicSnapshot

                            for row in rows_to_write_xq:
                                existing = (
                                    db.query(DailyBasicSnapshot)
                                    .filter(
                                        DailyBasicSnapshot.symbol == row["symbol"],
                                        DailyBasicSnapshot.trade_date
                                        == row["trade_date"],
                                    )
                                    .first()
                                )
                                if existing is None:
                                    db.add(
                                        DailyBasicSnapshot(
                                            symbol=row["symbol"],
                                            trade_date=row["trade_date"],
                                            pe_ttm=row.get("pe_ttm"),
                                            pb=row.get("pb"),
                                            ps_ttm=row.get("ps_ttm"),
                                            total_shares=row.get("total_shares"),
                                            float_shares=row.get("float_shares"),
                                            source=row.get("source", "xueqiu_screener"),
                                        )
                                    )
                                else:
                                    should_replace_source = (
                                        str(existing.source).strip()
                                        == "eastmoney_ulist"
                                    )
                                    for fld in (
                                        "pe_ttm",
                                        "pb",
                                        "ps_ttm",
                                        "total_shares",
                                        "float_shares",
                                    ):
                                        if should_replace_source:
                                            setattr(existing, fld, row[fld])
                                        elif (
                                            row.get(fld) is not None
                                            and getattr(existing, fld) is None
                                        ):
                                            setattr(existing, fld, row[fld])
                                    if should_replace_source:
                                        existing.source = "xueqiu_screener"
                            db.commit()
                    except Exception:
                        logger.debug(
                            "get_daily_basic_batch 雪球写 DB 失败", exc_info=True
                        )
            except Exception:
                logger.debug("get_daily_basic_batch 雪球 Screener 失败", exc_info=True)

        if not result_map:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data={},
                query_info=query,
                degrade_reason="DB 缓存、StockDB 和雪球 Screener 均未返回有效 daily_basic 数据",
            )

        sources = sorted(
            {
                str(entry.get("source") or "unknown")
                for entry in result_map.values()
                if isinstance(entry, dict)
            }
        )
        return ProviderResult(
            status=ProviderStatus.OK,
            data=result_map,
            query_info={**query, "source": " + ".join(sources) or "unknown"},
        )

    def _get_xueqiu_provider(self) -> XueqiuProvider | None:
        if self._xueqiu_provider is None:
            try:
                self._xueqiu_provider = XueqiuProvider()
            except Exception:
                logger.debug("XueqiuProvider 初始化失败", exc_info=True)
                return None
        return self._xueqiu_provider
