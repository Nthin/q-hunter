"""AkShare 板块 / 财报预约 / 业绩预告 sub-provider。

包含：THS 同花顺概念板块映射 + 反查、业绩预告（Eastmoney 数据中心）、财报预约。
由原 ``AkshareProvider`` 拆出（Phase B-4）。
"""

from __future__ import annotations

import time
from typing import Any

import akshare as ak

from app.services.data.akshare_provider_base import (
    BaseAkshareProvider,
    logger,
    p0_datacenter_breaker,
)
from app.core.config import settings
from app.services.data.provider_base import ProviderResult, ProviderStatus

_stockdb_provider_instance = None


def _get_stockdb_provider():
    global _stockdb_provider_instance
    if _stockdb_provider_instance is None:
        from app.services.data.stockdb_provider import StockDBProvider

        _stockdb_provider_instance = StockDBProvider()
    return _stockdb_provider_instance


class SectorProvider(BaseAkshareProvider):
    """THS 概念板块 / 业绩预告 / 财报预约。"""

    THS_SECTOR_MAP_TTL_SECONDS = 12 * 60 * 60
    THS_SECTOR_MAP_EMPTY_TTL_SECONDS = 2 * 60 * 60
    THS_SECTOR_MAP_CONSECUTIVE_FAILURE_THRESHOLD = 3
    THS_SECTOR_MAP_BUILD_TIME_BUDGET_SECONDS = 8.0

    # StockDB 兑底使用独立磁盘键，不污染 akshare 路径的 ths_sector_map_v1，
    # 保证“映射到底来自哪条链路”可追溯。
    THS_SECTOR_MAP_STOCKDB_DISK_KEY = "ths_sector_map_stockdb_v1"

    def _ths_sector_map_from_stockdb(
        self,
        query: dict[str, Any],
        cache_key: tuple[Any, ...],
        *,
        akshare_reason: str,
    ) -> ProviderResult | None:
        """StockDB 板块镜像兑底（source=ths, type=concept）。

        akshare 1.18.53 已移除 `stock_board_concept_cons_ths`，THS 映射无法再从
        akshare 构建；改用 Windows StockDB 本地镜像（上游同为同花顺）。
        """
        if not settings.stockdb_enabled or not settings.stockdb_boards_enabled:
            return None

        disk_cache = self._get_disk_cache()
        payload: dict[str, Any] | None = None
        query_extra: dict[str, Any] = {}
        cached = disk_cache.get_static(
            self.THS_SECTOR_MAP_STOCKDB_DISK_KEY,
            ttl_seconds=self.THS_SECTOR_MAP_TTL_SECONDS,
        )
        if isinstance(cached, dict) and cached.get("sector_to_symbols"):
            payload = {
                "symbol_to_sectors": cached.get("symbol_to_sectors") or {},
                "sector_to_symbols": cached.get("sector_to_symbols") or {},
            }
            query_extra = {"source": "stockdb_boards_disk_cache"}
        else:
            try:
                board_result = _get_stockdb_provider().get_boards(
                    sources=("ths",), types=("concept",)
                )
            except Exception:
                logger.debug("StockDB 板块兑底异常", exc_info=True)
                return None
            if not board_result.available or not isinstance(board_result.data, dict):
                return None
            candidate = {
                "symbol_to_sectors": board_result.data.get("symbol_to_sectors") or {},
                "sector_to_symbols": board_result.data.get("sector_to_symbols") or {},
            }
            if not candidate["sector_to_symbols"]:
                return None
            payload = candidate
            query_extra = {
                "source": "stockdb_boards",
                "stockdb_query": board_result.query_info,
            }
            try:
                disk_cache.put_static(self.THS_SECTOR_MAP_STOCKDB_DISK_KEY, payload)
            except Exception:
                logger.debug(
                    "THS 板块映射（StockDB 兑底）磁盘缓存写入失败", exc_info=True
                )
            logger.warning(
                "THS 板块映射改由 StockDB 镜像构建 | akshare_reason=%s | sectors=%s symbols=%s",
                akshare_reason,
                len(payload["sector_to_symbols"]),
                len(payload["symbol_to_sectors"]),
            )

        result = ProviderResult(
            status=ProviderStatus.DEGRADED,
            data=payload,
            query_info={
                **query,
                **query_extra,
                "board_source": "ths",
                "sector_count": len(payload["sector_to_symbols"]),
                "symbol_count": len(payload["symbol_to_sectors"]),
                "akshare_reason": akshare_reason,
            },
            degrade_reason=(
                f"akshare THS 成分股链路不可用（{akshare_reason}），"
                "已改用 StockDB 本地 THS 板块镜像"
            ),
        )
        self._set_cache(
            cache_key,
            ttl_seconds=self.THS_SECTOR_MAP_TTL_SECONDS,
            result=result,
        )
        return result

    # ------------------------------------------------------------------
    # THS 概念板块映射
    # ------------------------------------------------------------------

    def get_ths_sector_map(self) -> ProviderResult:
        """最小 THS 板块映射：symbol→[sectors] / sector→[symbols]。"""
        query = {"provider": self.provider_name, "operation": "ths_sector_map"}
        cache_key = ("ths_sector_map",)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        disk_cache = self._get_disk_cache()
        disk_key = "ths_sector_map_v1"
        disk_data = disk_cache.get_static(disk_key, ttl_seconds=12 * 60 * 60)
        if isinstance(disk_data, dict):
            s2s = disk_data.get("symbol_to_sectors")
            s2m = disk_data.get("sector_to_symbols")
            if isinstance(s2s, dict) and isinstance(s2m, dict) and s2m:
                result = ProviderResult(
                    status=ProviderStatus.OK,
                    data=disk_data,
                    query_info={
                        **query,
                        "source": "disk_cache",
                        "sector_count": len(s2m),
                        "symbol_count": len(s2s),
                    },
                )
                self._set_cache(
                    cache_key,
                    ttl_seconds=self.THS_SECTOR_MAP_TTL_SECONDS,
                    result=result,
                )
                return result

        name_api_func = getattr(ak, "stock_board_concept_name_ths", None)
        if not callable(name_api_func):
            reason = "ak.stock_board_concept_name_ths 不可用"
            fallback = self._ths_sector_map_from_stockdb(
                query, cache_key, akshare_reason=reason
            )
            if fallback is not None:
                return fallback
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message=reason,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        cons_api_func = getattr(ak, "stock_board_concept_cons_ths", None)
        if not callable(cons_api_func):
            # akshare 1.18.53 已移除该接口，这是现网实际命中的分支。
            reason = "ak.stock_board_concept_cons_ths 不可用"
            fallback = self._ths_sector_map_from_stockdb(
                query, cache_key, akshare_reason=reason
            )
            if fallback is not None:
                return fallback
            result = ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info=query,
                error_message=reason,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

        try:
            sector_df = self._call_with_retry(name_api_func)
            if sector_df is None or sector_df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="stock_board_concept_name_ths 返回空数据",
                )
                self._set_cache(
                    cache_key,
                    ttl_seconds=self.THS_SECTOR_MAP_EMPTY_TTL_SECONDS,
                    result=result,
                )
                return result

            sector_col = self._pick_df_column(
                sector_df,
                ("概念名称", "板块名称", "name", "概念", "symbol"),
            )
            if sector_col is None:
                sector_col = sector_df.columns[0]

            sector_to_symbols: dict[str, list[str]] = {}
            symbol_to_sectors: dict[str, list[str]] = {}
            failed_sectors: list[str] = []
            consecutive_failures = 0
            build_started = time.monotonic()
            terminated_reason: str | None = None

            for raw_sector in sector_df[sector_col].tolist():
                if (
                    time.monotonic() - build_started
                    >= self.THS_SECTOR_MAP_BUILD_TIME_BUDGET_SECONDS
                ):
                    terminated_reason = "THS 板块映射构建达到时间预算，提前终止"
                    break

                sector = str(raw_sector).strip()
                if not sector:
                    continue
                try:
                    cons_df = self._call_with_retry(
                        cons_api_func,
                        symbol=sector,
                    )
                except Exception:
                    failed_sectors.append(sector)
                    consecutive_failures += 1
                    if (
                        consecutive_failures
                        >= self.THS_SECTOR_MAP_CONSECUTIVE_FAILURE_THRESHOLD
                    ):
                        terminated_reason = "THS 板块映射构建连续失败达到阈值，提前终止"
                        break
                    continue

                consecutive_failures = 0

                if cons_df is None or cons_df.empty:
                    continue

                code_col = self._pick_df_column(
                    cons_df,
                    ("代码", "股票代码", "证券代码", "code", "symbol"),
                )
                if code_col is None:
                    code_col = cons_df.columns[0]

                symbols: list[str] = []
                for raw_code in cons_df[code_col].tolist():
                    symbol_6 = self._to_symbol_6(str(raw_code)).zfill(6)
                    if len(symbol_6) != 6 or not symbol_6.isdigit():
                        continue
                    symbols.append(symbol_6)
                    symbol_to_sectors.setdefault(symbol_6, [])
                    if sector not in symbol_to_sectors[symbol_6]:
                        symbol_to_sectors[symbol_6].append(sector)
                if symbols:
                    sector_to_symbols[sector] = list(dict.fromkeys(symbols))

            if not sector_to_symbols:
                reasons = ["未构建出有效 THS 板块映射"]
                if terminated_reason:
                    reasons.append(terminated_reason)
                fallback = self._ths_sector_map_from_stockdb(
                    query, cache_key, akshare_reason=" | ".join(reasons)
                )
                if fallback is not None:
                    return fallback
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=" | ".join(reasons),
                )
                self._set_cache(
                    cache_key,
                    ttl_seconds=self.THS_SECTOR_MAP_EMPTY_TTL_SECONDS,
                    result=result,
                )
                return result

            payload = {
                "symbol_to_sectors": symbol_to_sectors,
                "sector_to_symbols": sector_to_symbols,
            }
            try:
                disk_cache.put_static(disk_key, payload)
            except Exception:
                logger.debug("THS 板块映射磁盘缓存写入失败", exc_info=True)

            status = (
                ProviderStatus.OK
                if (not failed_sectors and terminated_reason is None)
                else ProviderStatus.DEGRADED
            )
            degrade_reasons: list[str] = []
            if failed_sectors:
                degrade_reasons.append(
                    f"部分 THS 板块请求失败，failed_count={len(failed_sectors)}"
                )
            if terminated_reason:
                degrade_reasons.append(terminated_reason)
            result = ProviderResult(
                status=status,
                data=payload,
                query_info={
                    **query,
                    "source": "akshare_ths",
                    "sector_count": len(sector_to_symbols),
                    "symbol_count": len(symbol_to_sectors),
                },
                degrade_reason=(
                    None if not degrade_reasons else " | ".join(degrade_reasons)
                ),
            )
            self._set_cache(
                cache_key,
                ttl_seconds=self.THS_SECTOR_MAP_TTL_SECONDS,
                result=result,
            )
            return result
        except Exception as e:
            fallback = self._ths_sector_map_from_stockdb(
                query,
                cache_key,
                akshare_reason=f"{type(e).__name__}: {e}",
            )
            if fallback is not None:
                return fallback
            result = ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_ths_sector_map(stock_board_concept_name_ths/cons_ths)",
                    query,
                    e,
                ),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=60 * 60, result=result)
            return result

    def get_ths_sectors_by_symbol(self, symbol: str) -> ProviderResult:
        """symbol -> THS sectors。"""
        symbol_6 = self._to_symbol_6(symbol).zfill(6)
        query = {
            "provider": self.provider_name,
            "operation": "ths_sectors_by_symbol",
            "symbol": symbol,
            "symbol_6": symbol_6,
        }
        map_result = self.get_ths_sector_map()
        if not map_result.available:
            return ProviderResult(
                status=map_result.status,
                query_info=query,
                error_message=map_result.error_message,
                degrade_reason=map_result.degrade_reason,
            )

        symbol_to_sectors = (map_result.data or {}).get("symbol_to_sectors") or {}
        sectors = symbol_to_sectors.get(symbol_6) or []
        if not sectors:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason=f"symbol={symbol_6} 无 THS 板块映射",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data=sectors,
            query_info=query,
        )

    def get_ths_sector_symbols(self, sector: str) -> ProviderResult:
        """THS sector -> symbols。"""
        query = {
            "provider": self.provider_name,
            "operation": "ths_sector_symbols",
            "sector": sector,
        }
        map_result = self.get_ths_sector_map()
        if not map_result.available:
            return ProviderResult(
                status=map_result.status,
                query_info=query,
                error_message=map_result.error_message,
                degrade_reason=map_result.degrade_reason,
            )

        sector_to_symbols = (map_result.data or {}).get("sector_to_symbols") or {}
        symbols = sector_to_symbols.get(sector) or []
        if not symbols:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason=f"THS 板块 '{sector}' 无成分股",
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data=symbols,
            query_info=query,
        )

    def get_ths_sector_summary(self, sector: str) -> ProviderResult:
        """THS 板块最小摘要信息。"""
        result = self.get_ths_sector_symbols(sector)
        if not result.available:
            return result
        symbols = result.data or []
        return ProviderResult(
            status=ProviderStatus.OK,
            data={
                "sector": sector,
                "symbol_count": len(symbols),
            },
            query_info={**result.query_info, "operation": "ths_sector_summary"},
        )

    # ------------------------------------------------------------------
    # 业绩预告（Eastmoney 数据中心）
    # ------------------------------------------------------------------

    def get_performance_forecast(
        self,
        symbol: str,
        *,
        page_size: int = 20,
        use_cache: bool = True,
    ) -> ProviderResult:
        """获取业绩预告数据。"""
        symbol_6 = self._to_symbol_6(symbol)
        query = {
            "provider": self.provider_name,
            "operation": "performance_forecast",
            "symbol": symbol_6,
            "page_size": page_size,
        }
        cache_key = ("performance_forecast", symbol_6, page_size)
        if use_cache:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

        if p0_datacenter_breaker.is_open:
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="业绩预告接口短时熔断中，跳过 Eastmoney 请求",
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result

        try:
            rows: list[dict[str, Any]] = []
            page_no = 1
            total_count: int | None = None
            while True:
                payload = self._eastmoney_get_json(
                    "https://datacenter-web.eastmoney.com/api/data/v1/get",
                    params={
                        "reportName": "RPT_PUBLIC_OP_NEWPREDICT",
                        "columns": (
                            "SECURITY_CODE,SECURITY_NAME_ABBR,NOTICE_DATE,"
                            "REPORT_DATE,PREDICT_TYPE,PREDICT_FINANCE_CODE,"
                            "PREDICT_FINANCE,PREDICT_AMT_LOWER,PREDICT_AMT_UPPER,"
                            "CHANGE_REASON_EXPLAIN"
                        ),
                        "quoteColumns": "",
                        "filter": f'(SECURITY_CODE="{symbol_6}")',
                        "pageNumber": str(page_no),
                        "pageSize": str(page_size),
                        "sortTypes": "-1",
                        "sortColumns": "NOTICE_DATE",
                        "source": "WEB",
                        "client": "WEB",
                        "v": "1",
                    },
                    referer="https://data.eastmoney.com/",
                )
                p0_datacenter_breaker.record_success()
                if int(payload.get("rc", 0)) != 0:
                    result = ProviderResult(
                        status=ProviderStatus.MISSING_DATA,
                        query_info={**query, "rc": payload.get("rc")},
                        degrade_reason=f"Eastmoney 业绩预告返回 rc={payload.get('rc')}",
                    )
                    if use_cache:
                        self._set_cache(
                            cache_key, ttl_seconds=4 * 60 * 60, result=result
                        )
                    return result

                data = payload.get("result") or {}
                if total_count is None:
                    total_value = data.get("count") or data.get("total")
                    try:
                        total_count = (
                            int(total_value) if total_value is not None else None
                        )
                    except (TypeError, ValueError):
                        total_count = None
                data_rows = data.get("data") or []
                if not isinstance(data_rows, list):
                    data_rows = []
                for row in data_rows:
                    if isinstance(row, dict):
                        rows.append(row)
                if total_count is None or len(rows) >= total_count or not data_rows:
                    break
                page_no += 1

            if not rows:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="业绩预告无可用数据",
                )
                if use_cache:
                    self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result

            items: list[dict[str, Any]] = []
            for row in rows:
                items.append(
                    {
                        "symbol": row.get("SECURITY_CODE"),
                        "security_name_abbr": row.get("SECURITY_NAME_ABBR"),
                        "notice_date": row.get("NOTICE_DATE"),
                        "report_date": row.get("REPORT_DATE"),
                        "predict_type": row.get("PREDICT_TYPE"),
                        "predict_finance_code": row.get("PREDICT_FINANCE_CODE"),
                        "predict_finance": row.get("PREDICT_FINANCE"),
                        "predict_amt_lower": row.get("PREDICT_AMT_LOWER"),
                        "predict_amt_upper": row.get("PREDICT_AMT_UPPER"),
                        "change_reason_explain": row.get("CHANGE_REASON_EXPLAIN"),
                    }
                )

            result = ProviderResult(
                status=ProviderStatus.OK,
                data=items,
                query_info={
                    **query,
                    "source": "eastmoney_datacenter_web",
                    "row_count": len(items),
                },
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as exc:
            p0_datacenter_breaker.record_failure()
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_performance_forecast(RPT_PUBLIC_OP_NEWPREDICT)",
                    query,
                    exc,
                ),
                query_info=query,
            )

    # ------------------------------------------------------------------
    # 财报预约
    # ------------------------------------------------------------------

    def get_report_appointment(
        self,
        *,
        symbol: str | None = None,
        first_appoint_date_from: str | None = None,
        first_appoint_date_to: str | None = None,
        use_cache: bool = True,
    ) -> ProviderResult:
        """获取财报预约数据。"""
        symbol_6 = self._to_symbol_6(symbol) if symbol else None
        if not symbol_6 and not first_appoint_date_from and not first_appoint_date_to:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={
                    "provider": self.provider_name,
                    "operation": "report_appointment",
                    "symbol": symbol,
                    "first_appoint_date_from": first_appoint_date_from,
                    "first_appoint_date_to": first_appoint_date_to,
                },
                degrade_reason="report_appointment 需要 symbol 或 FIRST_APPOINT_DATE 范围至少一个条件",
            )

        query = {
            "provider": self.provider_name,
            "operation": "report_appointment",
            "symbol": symbol_6,
            "first_appoint_date_from": first_appoint_date_from,
            "first_appoint_date_to": first_appoint_date_to,
        }
        cache_key = (
            "report_appointment",
            symbol_6,
            first_appoint_date_from,
            first_appoint_date_to,
        )
        if use_cache:
            cached = self._get_cache(cache_key)
            if cached is not None:
                return cached

        if p0_datacenter_breaker.is_open:
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="财报预约接口短时熔断中，跳过 Eastmoney 请求",
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result

        try:
            filters: list[str] = []
            if symbol_6:
                filters.append(f'(SECURITY_CODE="{symbol_6}")')
            if first_appoint_date_from:
                filters.append(f"(FIRST_APPOINT_DATE>='{first_appoint_date_from}')")
            if first_appoint_date_to:
                filters.append(f"(FIRST_APPOINT_DATE<='{first_appoint_date_to}')")
            filter_expr = "".join(filters)

            rows: list[dict[str, Any]] = []
            page_no = 1
            page_size = 200
            total_count: int | None = None
            while True:
                payload = self._eastmoney_get_json(
                    "https://datacenter-web.eastmoney.com/api/data/v1/get",
                    params={
                        "reportName": "RPT_PUBLIC_BS_APPOIN",
                        "columns": (
                            "SECURITY_CODE,SECURITY_NAME_ABBR,FIRST_APPOINT_DATE,"
                            "FIRST_CHANGE_DATE,SECOND_CHANGE_DATE,THIRD_CHANGE_DATE,"
                            "ACTUAL_PUBLISH_DATE,IS_PUBLISH,REPORT_DATE"
                        ),
                        "quoteColumns": "",
                        "filter": filter_expr,
                        "pageNumber": str(page_no),
                        "pageSize": str(page_size),
                        "sortTypes": "-1",
                        "sortColumns": "FIRST_APPOINT_DATE",
                        "source": "WEB",
                        "client": "WEB",
                        "v": "1",
                    },
                    referer="https://data.eastmoney.com/",
                )
                p0_datacenter_breaker.record_success()
                if int(payload.get("rc", 0)) != 0:
                    result = ProviderResult(
                        status=ProviderStatus.MISSING_DATA,
                        query_info={**query, "rc": payload.get("rc")},
                        degrade_reason=f"Eastmoney 财报预约返回 rc={payload.get('rc')}",
                    )
                    if use_cache:
                        self._set_cache(
                            cache_key, ttl_seconds=4 * 60 * 60, result=result
                        )
                    return result

                data = payload.get("result") or {}
                if total_count is None:
                    total_value = data.get("count") or data.get("total")
                    try:
                        total_count = (
                            int(total_value) if total_value is not None else None
                        )
                    except (TypeError, ValueError):
                        total_count = None
                data_rows = data.get("data") or []
                if not isinstance(data_rows, list):
                    data_rows = []
                for row in data_rows:
                    if isinstance(row, dict):
                        rows.append(row)
                if total_count is None or len(rows) >= total_count or not data_rows:
                    break
                page_no += 1

            if not rows:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="财报预约无可用数据",
                )
                if use_cache:
                    self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result

            items: list[dict[str, Any]] = []
            for row in rows:
                items.append(
                    {
                        "symbol": row.get("SECURITY_CODE"),
                        "security_name_abbr": row.get("SECURITY_NAME_ABBR"),
                        "report_date": row.get("REPORT_DATE"),
                        "first_appoint_date": row.get("FIRST_APPOINT_DATE"),
                        "first_change_date": row.get("FIRST_CHANGE_DATE"),
                        "second_change_date": row.get("SECOND_CHANGE_DATE"),
                        "third_change_date": row.get("THIRD_CHANGE_DATE"),
                        "actual_publish_date": row.get("ACTUAL_PUBLISH_DATE"),
                        "is_publish": row.get("IS_PUBLISH"),
                    }
                )

            result = ProviderResult(
                status=ProviderStatus.OK,
                data=items,
                query_info={
                    **query,
                    "source": "eastmoney_datacenter_web",
                    "row_count": len(items),
                },
            )
            if use_cache:
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as exc:
            p0_datacenter_breaker.record_failure()
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_report_appointment(RPT_PUBLIC_BS_APPOIN)",
                    query,
                    exc,
                ),
                query_info=query,
            )
