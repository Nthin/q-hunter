"""AkShare 市场资金流 / 热度 sub-provider。

包含：北向资金 / 龙虎榜 / 公告 / 行业板块映射 / 板块成分 / 资金流（已下线）/ 市场宽度（已下线）。
由原 ``AkshareProvider`` 拆出（Phase B-4）。
"""

from __future__ import annotations

import math
import re
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import akshare as ak
import pandas as pd

from app.core.config import settings
from app.services.data.akshare_provider_base import (
    BaseAkshareProvider,
    dragon_tiger_breaker,
    dragon_tiger_eastmoney_breaker,
    logger,
    northbound_holdings_today_breaker,
)
from app.services.data.eastmoney_quote_client import (
    EastmoneyDataMissing,
    EastmoneyUnavailable,
    get_eastmoney_quote_client,
)
from app.services.data.northbound_chain_health import (
    _record_northbound_chain_observation,
)
from app.services.data.provider_base import ProviderResult, ProviderStatus

_stockdb_provider_instance = None


def _get_stockdb_provider():
    global _stockdb_provider_instance
    if _stockdb_provider_instance is None:
        from app.services.data.stockdb_provider import StockDBProvider

        _stockdb_provider_instance = StockDBProvider()
    return _stockdb_provider_instance


class MarketFlowProvider(BaseAkshareProvider):
    """北向 / 龙虎榜 / 公告 / 行业板块 / 资金流（下线）/ 市场宽度（下线）。"""

    # 键名带 sw_l1 口径标记：换分类口径必须换键，避免读到上一套口径的旧映射。
    INDUSTRY_BOARD_MAP_STOCKDB_DISK_KEY = "industry_board_map_stockdb_sw_l1_v1"
    # 行业映射已无兜底源；StockDB 板块不可用时短负缓存，避免盘中逐票重打 bridge。
    INDUSTRY_BOARD_MAP_EMPTY_TTL_SECONDS = 30 * 60
    DRAGON_TIGER_REPORT = "RPT_DAILYBILLBOARD_DETAILSNEW"

    @staticmethod
    def _dragon_tiger_cache_rechecked(
        trade_date: str, provenance: dict[str, Any]
    ) -> bool:
        """当日榜单允许预热；历史榜单必须有跨日源端复核，不能锁住发布中的快照。"""
        cst = ZoneInfo("Asia/Shanghai")
        day = date.fromisoformat(trade_date)
        if day >= datetime.now(cst).date():
            return True
        try:
            fetched = datetime.fromisoformat(str(provenance.get("fetched_at") or ""))
            return fetched.tzinfo is not None and fetched.astimezone(cst).date() > day
        except (TypeError, ValueError):
            return False

    def _cache_dragon_tiger_frame(
        self,
        df: pd.DataFrame,
        cache_key: tuple[str, str],
        disk_key: str,
        query: dict[str, Any],
        *,
        source: str,
    ) -> ProviderResult:
        rows = df.to_dict(orient="records")
        code_column = "代码" if "代码" in df.columns else "code"
        symbols = {str(row.get(code_column, "")).strip() for row in rows}
        info = {
            **query,
            "source": source,
            "report_name": self.DRAGON_TIGER_REPORT,
            "fetched_at": datetime.now(UTC).isoformat(),
            "source_row_count": len(rows),
            "source_unique_symbol_count": len(symbols - {""}),
            "pagination": query.get("pagination", {"pagination_verified": None}),
        }
        try:
            cache = self._get_disk_cache()
            if cache is not None:
                cache.put_static(
                    disk_key,
                    {"rows": rows, "provenance": info},
                    ttl_seconds=7 * 24 * 60 * 60,
                )
        except Exception:
            logger.warning(
                "龙虎榜缓存写入失败 | trade_date=%s",
                query.get("trade_date"),
                exc_info=True,
            )
        result = ProviderResult(status=ProviderStatus.OK, data=df, query_info=info)
        self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
        return result

    # ------------------------------------------------------------------
    # 北向资金（历史日序列）
    # ------------------------------------------------------------------

    def get_northbound_flow(
        self,
        trade_date: str,
    ) -> ProviderResult:
        """获取北向资金净买入历史数据，过滤指定交易日。

        调用 ak.stock_hsgt_hist_em(symbol='北向资金')。
        """
        query = {"provider": self.provider_name, "trade_date": trade_date}
        td_norm = trade_date.replace("/", "-")
        if len(td_norm) == 8 and "-" not in td_norm:
            td_norm = f"{td_norm[:4]}-{td_norm[4:6]}-{td_norm[6:]}"
        cache_key = ("northbound_flow", td_norm)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        try:
            df = self._call_with_retry(ak.stock_hsgt_hist_em, symbol="北向资金")
            if df is None or df.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="akshare 北向资金返回空数据",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result
            # 统一日期格式后过滤
            date_col = df.columns[0]  # 第一列通常为日期
            df[date_col] = df[date_col].astype(str).str.replace("/", "-")
            row = df[df[date_col] == td_norm]
            if row.empty:
                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=f"北向资金数据中未找到 {trade_date} 对应行",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=row.reset_index(drop=True),
                query_info=query,
            )
            self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
            return result
        except Exception as e:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_northbound_flow(stock_hsgt_hist_em)",
                    query,
                    e,
                ),
                query_info=query,
            )

    # ------------------------------------------------------------------
    # 北向标的级今日排行（provider chain：xueqiu → akshare → eastmoney）
    # ------------------------------------------------------------------

    # 合法的 chain 源名单（与 settings.northbound_provider_chain 取值集合一致）
    _NORTHBOUND_CHAIN_SOURCES: tuple[str, ...] = ("xueqiu", "akshare", "eastmoney")

    def get_northbound_holdings_today_rank(self) -> ProviderResult:
        """按 provider chain 获取北向资金标的级今日排行。

        契约（与拆分前单源版本完全一致）：

        - ``data = dict[6位代码, float(净买入万元)]``；
        - ``query_info`` 必须包含 ``snapshot_date / lag_days / row_count /
          value_unit="10000_cny" / value_semantics="today_net_buy_estimate"``，
          失败分支必含 ``degrade_stage``；
        - snapshot_date 与今日相差 > 7 天的源不会被采纳为 OK（各 sub-provider
          内部判定；chain 层只做顺序尝试与审计）。

        chain 顺序由 ``settings.northbound_provider_chain`` 配置（默认
        ``"xueqiu,akshare"``）。任一节点返回 OK 立即返回；全部失败时最终
        返回 MISSING_DATA，``query_info.provider_chain_attempted`` 为本次
        实际尝试的源列表审计。
        """
        from app.core.config import settings

        raw_chain = (settings.northbound_provider_chain or "").strip()
        chain: list[str] = []
        for token in raw_chain.split(","):
            name = token.strip().lower()
            if not name:
                continue
            if name in self._NORTHBOUND_CHAIN_SOURCES and name not in chain:
                chain.append(name)
        if not chain:
            chain = ["xueqiu", "akshare"]

        cache_key = ("northbound_holdings_today_rank",)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        chain_query = {
            "provider": self.provider_name,
            "operation": "northbound_holdings_today_rank",
            "value_unit": "10000_cny",
            "value_semantics": "today_net_buy_estimate",
            "provider_chain": list(chain),
        }

        attempts: list[dict[str, Any]] = []
        last_result: ProviderResult | None = None

        for source in chain:
            if source == "xueqiu":
                candidate = self._get_northbound_from_xueqiu()
            elif source == "akshare":
                candidate = self._get_northbound_from_akshare()
            elif source == "eastmoney":
                candidate = self._get_northbound_from_eastmoney()
            else:  # pragma: no cover - 已由前置过滤保证
                continue

            attempts.append(
                {
                    "source": source,
                    "status": candidate.status.value,
                    "degrade_stage": candidate.query_info.get("degrade_stage")
                    if isinstance(candidate.query_info, dict)
                    else None,
                    "degrade_reason": candidate.degrade_reason,
                    "snapshot_date": candidate.query_info.get("snapshot_date")
                    if isinstance(candidate.query_info, dict)
                    else None,
                    "lag_days": candidate.query_info.get("lag_days")
                    if isinstance(candidate.query_info, dict)
                    else None,
                    "stock_count": candidate.query_info.get("stock_count")
                    if isinstance(candidate.query_info, dict)
                    else None,
                }
            )
            last_result = candidate

            if candidate.status == ProviderStatus.OK:
                merged_query: dict[str, Any] = {}
                if isinstance(candidate.query_info, dict):
                    merged_query.update(candidate.query_info)
                merged_query.update(
                    {
                        **chain_query,
                        "provider_chain_attempted": attempts,
                        "provider_chain_selected": source,
                    }
                )
                result = ProviderResult(
                    status=ProviderStatus.OK,
                    data=candidate.data,
                    query_info=merged_query,
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                _record_northbound_chain_observation(result)
                return result

        final_query = {
            **chain_query,
            "provider_chain_attempted": attempts,
            "degrade_stage": "all_sources_missing",
        }
        last_reason = last_result.degrade_reason if last_result else None
        last_stage = (
            last_result.query_info.get("degrade_stage")
            if last_result and isinstance(last_result.query_info, dict)
            else None
        )
        last_source = attempts[-1]["source"] if attempts else None
        degrade_reason = (
            "北向 provider chain 全部源失败 | "
            f"chain={chain} | "
            f"last_source={last_source} | "
            f"last_stage={last_stage} | "
            f"last_reason={last_reason}"
        )
        final = ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info=final_query,
            degrade_reason=degrade_reason,
        )
        self._set_cache(cache_key, ttl_seconds=15 * 60, result=final)
        _record_northbound_chain_observation(final)
        return final

    # ------------------------------------------------------------------
    # 北向 chain：雪球源（P0 §2.1 a 整改）
    # ------------------------------------------------------------------

    def _get_northbound_from_xueqiu(self) -> ProviderResult:
        """调用 XueqiuProvider.get_northbound_holdings_today_rank。

        MarketFlowProvider 不持有 XueqiuProvider 实例，按需懒加载（与
        ``akshare_security_master_provider.py`` 已有模式保持一致）；失败
        统一包裹为 MISSING_DATA 并带 ``degrade_stage``，不抛异常以避免
        阻断 chain 后续源的尝试。
        """
        xueqiu = getattr(self, "_xueqiu_provider", None)
        if xueqiu is None:
            try:
                from app.services.data.xueqiu_provider import XueqiuProvider

                xueqiu = XueqiuProvider()
                self._xueqiu_provider = xueqiu
            except Exception as exc:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={
                        "source": "xueqiu",
                        "degrade_stage": "provider_init_failed",
                        "exception_type": type(exc).__name__,
                    },
                    degrade_reason=(
                        f"XueqiuProvider 初始化失败 | {type(exc).__name__}: {exc}"
                    ),
                )

        try:
            return xueqiu.get_northbound_holdings_today_rank()
        except Exception as exc:  # XueqiuProvider 内部已 try/except，外层再兜底
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={
                    "source": "xueqiu",
                    "degrade_stage": "api_exception",
                    "exception_type": type(exc).__name__,
                },
                degrade_reason=(
                    f"XueqiuProvider.get_northbound_holdings_today_rank 抛异常 | "
                    f"{type(exc).__name__}: {exc}"
                ),
            )

    # ------------------------------------------------------------------
    # 北向 chain：东财源（暂留空以避免过度工程；雪球验真失败后再启动接入）
    # ------------------------------------------------------------------

    def _get_northbound_from_eastmoney(self) -> ProviderResult:
        """Eastmoney 北向源占位。

        当前不接入（雪球优先，AkShare 兜底已覆盖主要路径）。若 qh 实测雪球
        连续 3 天仍不可用，再补 ``eastmoney_northbound_provider.py``（抓包后
        实现 push2.eastmoney.com / datacenter-web.eastmoney.com 两条候选路径）。
        """
        return ProviderResult(
            status=ProviderStatus.UNAVAILABLE,
            query_info={
                "source": "eastmoney",
                "degrade_stage": "source_not_implemented",
            },
            degrade_reason=(
                "Eastmoney 北向源尚未接入（雪球失败后再启动；见 P0 §2.1 a）"
            ),
        )

    # ------------------------------------------------------------------
    # 北向 chain：AkShare 源（原主链，保留完整代码路径）
    # ------------------------------------------------------------------

    def _get_northbound_from_akshare(self) -> ProviderResult:
        """调用 ak.stock_hsgt_hold_stock_em(market='北向', indicator='今日排行')。

        AkShare 返回 16 列 × ~2700 行，本方法只抽取关键字段：
        - 代码（6 位 zfill）
        - 日期
        - 今日增持估计-市值（万元；正数=北向净买入估算，负数=净卖出）

        AkShare 该接口返回的 "日期" 长期滞后于真实 trade_date（实测固定返回历史快照）；
        本方法在 provider 内部判定 snapshot_date 与今日相差 > 7 天即降级为 MISSING_DATA，
        避免陈旧数据进入 northbound_flow 因子。
        注：本方法不再承担 4h 成功缓存职责（已由上层 chain 的 cache_key 统一缓存），
        仅保留失败分支的内部判定逻辑。
        """
        query = {
            "provider": self.provider_name,
            "source": "akshare",
            "akshare_func": "stock_hsgt_hold_stock_em",
            "akshare_market": "北向",
            "akshare_indicator": "今日排行",
            "value_unit": "10000_cny",
            "value_semantics": "today_net_buy_estimate",
        }

        def _missing_result(
            *,
            degrade_reason: str,
            stage: str,
            extra_query_info: dict[str, Any] | None = None,
        ) -> ProviderResult:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={
                    **query,
                    "degrade_stage": stage,
                    **(extra_query_info or {}),
                },
                degrade_reason=degrade_reason,
            )

        if northbound_holdings_today_breaker.is_open:
            return _missing_result(
                degrade_reason="北向今日排行接口短时熔断中，跳过 AkShare 请求",
                stage="circuit_breaker_open",
            )

        df: pd.DataFrame | None = None
        try:
            df = self._call_with_retry(
                ak.stock_hsgt_hold_stock_em,
                market="北向",
                indicator="今日排行",
            )
        except Exception as exc:
            northbound_holdings_today_breaker.record_failure()
            logger.debug("北向今日排行接口异常", exc_info=True)
            return _missing_result(
                degrade_reason=(
                    f"AkShare 北向今日排行接口异常 | {type(exc).__name__}: {exc}"
                ),
                stage="api_exception",
                extra_query_info={
                    "exception_type": type(exc).__name__,
                    "exception_message": str(exc),
                },
            )

        if df is None or df.empty:
            return _missing_result(
                degrade_reason="AkShare 北向今日排行接口返回空",
                stage="empty_response",
                extra_query_info={
                    "rows": 0 if df is None else len(df),
                    "columns": [] if df is None else [str(c) for c in df.columns],
                },
            )

        code_col = self._pick_df_column(df, ("代码", "code", "股票代码"))
        value_col = self._pick_df_column(df, ("今日增持估计-市值",))
        date_col = self._pick_df_column(df, ("日期", "date"))
        if code_col is None or value_col is None:
            return _missing_result(
                degrade_reason=(
                    f"AkShare 北向今日排行接口列缺失 | "
                    f"code_col={code_col} value_col={value_col}"
                ),
                stage="schema_drift",
                extra_query_info={
                    "rows": len(df),
                    "columns": [str(c) for c in df.columns],
                },
            )

        snapshot_date: str | None = None
        if date_col is not None:
            try:
                raw_date = str(df.iloc[0][date_col]).strip()
                if len(raw_date) >= 10:
                    snapshot_date = raw_date[:10]
            except Exception:
                snapshot_date = None

        result_data: dict[str, float] = {}
        parsed_rows = 0
        for _, row in df.iterrows():
            raw_code = str(row[code_col]).strip()
            digits = "".join(ch for ch in raw_code if ch.isdigit())
            if len(digits) < 6:
                continue
            code = digits[:6].zfill(6)
            val = self._parse_share_value(row[value_col])
            if val is None:
                continue
            parsed_rows += 1
            result_data[code] = float(val)

        northbound_holdings_today_breaker.record_success()

        if not result_data:
            return _missing_result(
                degrade_reason="AkShare 北向今日排行接口解析 0 行有效记录",
                stage="parsed_zero_rows",
                extra_query_info={
                    "rows": len(df),
                    "code_column": str(code_col),
                    "value_column": str(value_col),
                    "parsed_rows": parsed_rows,
                },
            )

        # snapshot_date 与今日相差超过阈值则视为不可用：AkShare 该接口长期返回历史快照，
        # 用陈旧数据驱动 northbound_flow 因子等同噪声。7 天兼顾长假，留接口偶尔恢复时复用空间。
        lag_days: int | None = None
        if snapshot_date:
            try:
                lag_days = (date.today() - date.fromisoformat(snapshot_date)).days
            except ValueError:
                lag_days = None
        if lag_days is None or lag_days > 7:
            return _missing_result(
                degrade_reason=(
                    f"AkShare 北向今日排行 snapshot_date={snapshot_date} "
                    f"lag_days={lag_days} 超过 7 天，数据陈旧不采纳"
                ),
                stage="snapshot_lag_too_large",
                extra_query_info={
                    "snapshot_date": snapshot_date,
                    "lag_days": lag_days,
                    "row_count": len(df),
                    "stock_count": len(result_data),
                },
            )

        return ProviderResult(
            status=ProviderStatus.OK,
            data=result_data,
            query_info={
                **query,
                "snapshot_date": snapshot_date,
                "lag_days": lag_days,
                "row_count": len(df),
                "stock_count": len(result_data),
                "code_column": str(code_col),
                "value_column": str(value_col),
                "parsed_rows": parsed_rows,
            },
        )

    # ------------------------------------------------------------------
    # 龙虎榜
    # ------------------------------------------------------------------

    def _fetch_dragon_tiger_eastmoney(
        self,
        td_plain: str,
        cache_key: tuple[str, str],
        disk_key: str,
        query: dict[str, Any],
    ) -> ProviderResult | None:
        """Eastmoney 龙虎榜同源直连兜底，统一复用分页客户端。"""
        if dragon_tiger_eastmoney_breaker.is_open:
            logger.debug(
                "龙虎榜 Eastmoney 兜底跳过一次（熔断中） | trade_date=%s", td_plain
            )
            return None

        trade_date_dashed = f"{td_plain[:4]}-{td_plain[4:6]}-{td_plain[6:8]}"
        try:
            pagination: dict[str, Any] = {}
            rows = get_eastmoney_quote_client().fetch_datacenter_report(
                self.DRAGON_TIGER_REPORT,
                trade_date=trade_date_dashed,
                domain="billboard_intraday",
                request_info=pagination,
            )
            dragon_tiger_eastmoney_breaker.record_success()
            if not rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, "source": "eastmoney_billboard_fallback"},
                    degrade_reason=f"{td_plain} Eastmoney 龙虎榜兜底无数据",
                )

            mapped_rows: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                # EXPLAIN 是席位解读，不是统计期间或上榜原因。
                explanation = row.get("EXPLANATION") or ""
                mapped_rows.append(
                    {
                        "代码": str(row.get("SECURITY_CODE", "")).strip(),
                        "名称": str(row.get("SECURITY_NAME_ABBR", "")).strip(),
                        "买入额": row.get("BILLBOARD_BUY_AMT"),
                        "卖出额": row.get("BILLBOARD_SELL_AMT"),
                        "净买额": row.get("BILLBOARD_NET_AMT"),
                        "上榜原因": explanation,
                        "日期": str(row.get("TRADE_DATE", "")).strip(),
                    }
                )

            if not mapped_rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, "source": "eastmoney_billboard_fallback"},
                    degrade_reason=f"{td_plain} Eastmoney 龙虎榜兜底映射后无有效行",
                )

            df = pd.DataFrame(mapped_rows)
            result = self._cache_dragon_tiger_frame(
                df,
                cache_key,
                disk_key,
                {**query, "pagination": pagination},
                source="eastmoney_billboard_fallback",
            )
            logger.info(
                "龙虎榜 Eastmoney 兜底成功 | trade_date=%s rows=%d",
                td_plain,
                len(df),
            )
            return result
        except (EastmoneyDataMissing, EastmoneyUnavailable) as exc:
            if isinstance(exc, EastmoneyDataMissing):
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info={**query, "source": "eastmoney_billboard_fallback"},
                    degrade_reason=str(exc)[:500],
                )
            dragon_tiger_eastmoney_breaker.record_failure()
            logger.debug(
                "龙虎榜 Eastmoney 兜底请求失败 | trade_date=%s err=%s",
                td_plain,
                exc,
                exc_info=True,
            )
            return None
        except Exception as exc:
            dragon_tiger_eastmoney_breaker.record_failure()
            logger.debug(
                "龙虎榜 Eastmoney 兜底请求失败 | trade_date=%s err=%s",
                td_plain,
                exc,
                exc_info=True,
            )
            return None

    def get_dragon_tiger(
        self,
        trade_date: str,
        *,
        force_refresh: bool = False,
    ) -> ProviderResult:
        """获取龙虎榜明细。

        调用 ak.stock_lhb_detail_em(start_date, end_date)。
        日期格式需为 YYYYMMDD。
        查询顺序：内存缓存 → 磁盘缓存 → AkShare API → Eastmoney 同源直连兜底。
        """
        query = {
            "provider": self.provider_name,
            "trade_date": trade_date,
            "force_refresh": force_refresh,
            "report_name": self.DRAGON_TIGER_REPORT,
        }
        td_plain = trade_date.replace("-", "")
        cache_key = ("dragon_tiger", td_plain)
        cached = self._get_cache(cache_key)
        if (
            not force_refresh
            and cached is not None
            and (
                not cached.available
                or self._dragon_tiger_cache_rechecked(
                    trade_date, cached.query_info or {}
                )
            )
        ):
            return cached

        # 兼容旧list，但历史早期/无采集时点的快照须源端复核，覆盖错过盘前窗口的重启。
        disk_cache = self._get_disk_cache()
        disk_key = f"dragon_tiger_{td_plain}"
        disk_data = None
        if not force_refresh and disk_cache is not None:
            disk_data = disk_cache.get_static(disk_key, ttl_seconds=7 * 24 * 60 * 60)
        if disk_data is not None:
            try:
                provenance = (
                    disk_data.get("provenance", {})
                    if isinstance(disk_data, dict)
                    else {}
                )
                rows = (
                    disk_data.get("rows") if isinstance(disk_data, dict) else disk_data
                )
                df = pd.DataFrame(rows) if isinstance(rows, list) else pd.DataFrame()
                if not df.empty and self._dragon_tiger_cache_rechecked(
                    trade_date, provenance
                ):
                    result = ProviderResult(
                        status=ProviderStatus.OK,
                        data=df,
                        query_info={**query, **provenance, "cache_layer": "redis"},
                    )
                    self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                    return result
            except Exception:
                logger.warning(
                    "龙虎榜缓存反序列化失败 | trade_date=%s", trade_date, exc_info=True
                )

        # 分支 1：AkShare 龙虎榜熔断 → 尝试 Eastmoney 同源兜底
        if dragon_tiger_breaker.is_open:
            fallback = self._fetch_dragon_tiger_eastmoney(
                td_plain, cache_key, disk_key, query
            )
            if fallback is not None and fallback.status == ProviderStatus.OK:
                return fallback
            if fallback is not None and fallback.status == ProviderStatus.MISSING_DATA:
                # 兜底返回空也缓存（避免反复请求）
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=fallback)
                return fallback

            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="龙虎榜接口短时熔断中，Eastmoney 兜底也未成功",
            )
            self._set_cache(cache_key, ttl_seconds=15 * 60, result=result)
            return result

        try:
            df = self._call_with_retry(
                ak.stock_lhb_detail_em,
                start_date=td_plain,
                end_date=td_plain,
            )
            dragon_tiger_breaker.record_success()
            # 分支 2：AkShare 返回空 → 尝试 Eastmoney 同源兜底
            if df is None or df.empty:
                fallback = self._fetch_dragon_tiger_eastmoney(
                    td_plain, cache_key, disk_key, query
                )
                if fallback is not None and fallback.status == ProviderStatus.OK:
                    return fallback
                if (
                    fallback is not None
                    and fallback.status == ProviderStatus.MISSING_DATA
                ):
                    self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=fallback)
                    return fallback

                result = ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=f"{trade_date} 无龙虎榜数据",
                )
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=result)
                return result
            return self._cache_dragon_tiger_frame(
                df, cache_key, disk_key, query, source="akshare"
            )
        except Exception as e:
            dragon_tiger_breaker.record_failure()
            # 分支 3：AkShare 调用异常 → 尝试 Eastmoney 同源兜底
            fallback = self._fetch_dragon_tiger_eastmoney(
                td_plain, cache_key, disk_key, query
            )
            if fallback is not None and fallback.status == ProviderStatus.OK:
                logger.info(
                    "龙虎榜 AkShare 异常，Eastmoney 兜底成功 | trade_date=%s",
                    td_plain,
                )
                return fallback
            if fallback is not None and fallback.status == ProviderStatus.MISSING_DATA:
                self._set_cache(cache_key, ttl_seconds=4 * 60 * 60, result=fallback)
                return fallback

            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=self._build_error_message(
                    "get_dragon_tiger(stock_lhb_detail_em)",
                    query,
                    e,
                ),
                query_info=query,
            )

    def get_dragon_tiger_standardized(
        self,
        trade_date: str,
        *,
        force_refresh: bool = False,
    ) -> ProviderResult:
        """获取龙虎榜数据并标准化为 list[dict] 格式。

        每个 dict 包含: symbol, code, name, net_buy, net_buy_amount 等字段。

        消费链（plan §6.3）：
        - AkShare/Eastmoney 主源；StockDB MCP 镜像已于 2026-08-20 退役，无镜像 fallback。
        """
        raw_result = self.get_dragon_tiger(trade_date, force_refresh=force_refresh)
        if not raw_result.available:
            return raw_result
        data, audit = self._standardize_dragon_tiger_df(raw_result.data)
        uncertain = (
            audit["unknown_period_rows"]
            or audit["invalid_rows"]
            or audit["conflicting_symbols"]
        )
        return ProviderResult(
            status=(ProviderStatus.DEGRADED if data else ProviderStatus.MISSING_DATA)
            if uncertain
            else raw_result.status,
            data=data,
            query_info={
                **raw_result.query_info,
                "standardized_count": len(data),
                "single_day_audit": audit,
            },
            degrade_reason="部分龙虎榜行无法确认单日金额"
            if uncertain
            else raw_result.degrade_reason,
        )

    @staticmethod
    def _standardize_dragon_tiger_df(
        df: pd.DataFrame | None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """同一报表的证券级单日总额。多个原因不是多个席位，不能相加。"""
        audit = {
            "raw_rows": 0,
            "multi_day_rows": 0,
            "unknown_period_rows": 0,
            "duplicate_rows": 0,
            "invalid_rows": 0,
            "conflicting_symbols": [],
        }
        by_symbol: dict[str, dict[str, Any]] = {}
        conflicts: set[str] = set()

        def amount(row, *names):
            for name in names:
                try:
                    value = float(row[name])
                    if math.isfinite(value):
                        return value
                except (KeyError, ValueError, TypeError):
                    continue
            return None

        for row in df.to_dict(orient="records") if df is not None else []:
            audit["raw_rows"] += 1
            reason = str(row.get("上榜原因") or "").strip()
            if any(word in reason for word in ("连续", "累计", "期间")) or re.search(
                r"(?:[2-9]\d*|[二三四五六七八九十]+)个?(?:交易)?日", reason
            ):
                audit["multi_day_rows"] += 1
                continue
            if not re.search(
                r"当日|首日|单日|日(?:收盘|涨|跌|价格|振幅|换手|成交)", reason
            ):
                audit["unknown_period_rows"] += 1
                continue
            code = str(row.get("代码", row.get("code", ""))).strip()
            buy = amount(row, "龙虎榜买入额", "买入额")
            sell = amount(row, "龙虎榜卖出额", "卖出额")
            net = amount(row, "龙虎榜净买额", "净买额")
            if net is None and buy is not None and sell is not None:
                net = buy - sell
            if not code.isdigit() or len(code) > 6 or net is None:
                audit["invalid_rows"] += 1
                continue
            code = code.zfill(6)
            old = by_symbol.get(code)
            if old is not None:
                if (old["buy_amount"], old["sell_amount"], old["net_buy"]) != (
                    buy,
                    sell,
                    net,
                ):
                    conflicts.add(code)
                else:
                    audit["duplicate_rows"] += 1
                    if reason not in old["listing_reasons"]:
                        old["listing_reasons"].append(reason)
                continue
            by_symbol[code] = {
                "symbol": code,
                "code": code,
                "name": str(row.get("名称", row.get("name", ""))),
                "net_buy": net,
                "net_buy_amount": net,
                "buy_amount": buy,
                "sell_amount": sell,
                "period": "single_day",
                "listing_reasons": [reason],
            }
        audit["conflicting_symbols"] = sorted(conflicts)
        return [v for k, v in by_symbol.items() if k not in conflicts], audit

    # ------------------------------------------------------------------
    # 公告
    # ------------------------------------------------------------------

    def get_announcements(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
    ) -> ProviderResult:
        """获取个股公告列表。

        akshare 公告接口功能有限，此处使用 ak.stock_notice_report 尝试获取。
        若接口不稳定，返回 MISSING_DATA 并说明降级原因；
        后续详细公告解析由 event_provider.py 负责。
        """
        symbol_6 = self._to_symbol_6(symbol)
        query = {
            "provider": self.provider_name,
            "symbol": symbol,
            "symbol_6": symbol_6,
            "start_date": start_date,
            "end_date": end_date,
        }
        try:
            df = self._call_with_retry(ak.stock_notice_report, symbol=symbol_6)
            if df is None or df.empty:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason="akshare 公告接口返回空数据",
                )
            # 尝试按日期过滤（列名因版本而异，容错处理）
            date_cols = [
                c for c in df.columns if "日期" in str(c) or "date" in str(c).lower()
            ]
            if date_cols:
                dc = date_cols[0]
                df[dc] = df[dc].astype(str)
                df = df[
                    (df[dc] >= start_date.replace("-", ""))
                    & (df[dc] <= end_date.replace("-", ""))
                ]
            return ProviderResult(
                status=ProviderStatus.OK,
                data=df.reset_index(drop=True),
                query_info=query,
            )
        except Exception as e:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason=(
                    f"{self._build_error_message('get_announcements(stock_notice_report)', query, e)} "
                    "| 建议由 event_provider 补充"
                ),
            )

    # ------------------------------------------------------------------
    # 行业板块映射
    # ------------------------------------------------------------------

    def get_industry_board_map(self) -> ProviderResult:
        """构建行业板块双向映射：symbol→industry / industry→[symbols]。

        唯一来源是 StockDB 板块镜像的申万一级（`type=sw_1`），成功结果缓存 24 小时。
        返回 data = {"symbol_to_industry": dict, "industry_to_symbols": dict,
        "taxonomy": str, "source": str}
        """
        query = {"provider": self.provider_name, "operation": "industry_board_map"}
        cache_key = ("industry_board_map",)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached

        disk_cache = self._get_disk_cache()
        sw_disk_data = disk_cache.get_static(
            self.INDUSTRY_BOARD_MAP_STOCKDB_DISK_KEY,
            ttl_seconds=24 * 60 * 60,
        )
        if isinstance(sw_disk_data, dict) and sw_disk_data.get("industry_to_symbols"):
            result = ProviderResult(
                status=ProviderStatus.OK,
                data=sw_disk_data,
                query_info={
                    **query,
                    "source": "stockdb_boards_disk_cache",
                    "taxonomy": sw_disk_data.get("taxonomy"),
                    "board_count": len(sw_disk_data.get("industry_to_symbols") or {}),
                    "symbol_count": len(sw_disk_data.get("symbol_to_industry") or {}),
                    "multi_assigned_count": sw_disk_data.get("multi_assigned_count"),
                },
            )
            self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
            return result

        stockdb_data = self._get_industry_board_map_stockdb()
        if stockdb_data is None:
            # 无兜底：BaoStock `query_stock_industry` 2026-07-30 qh 实测单次失败要耗
            # 131s，而本方法也在盘中链路被调用，兜底反而是更大的风险。缺失按缺失处理。
            result = ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info=query,
                degrade_reason="StockDB 申万一级板块不可用，行业映射按缺失处理",
            )
            # 短负缓存：StockDB 板块故障时不让盘中逐票重打 bridge。
            self._set_cache(
                cache_key,
                ttl_seconds=self.INDUSTRY_BOARD_MAP_EMPTY_TTL_SECONDS,
                result=result,
            )
            return result

        try:
            disk_cache.put_static(
                self.INDUSTRY_BOARD_MAP_STOCKDB_DISK_KEY, stockdb_data
            )
        except Exception:
            logger.debug("行业板块映射（StockDB 申万）磁盘缓存写入失败", exc_info=True)
        result = ProviderResult(
            status=ProviderStatus.OK,
            data=stockdb_data,
            query_info={
                **query,
                "source": "stockdb_boards",
                "taxonomy": stockdb_data.get("taxonomy"),
                "board_count": len(stockdb_data.get("industry_to_symbols", {})),
                "symbol_count": len(stockdb_data.get("symbol_to_industry", {})),
                "multi_assigned_count": stockdb_data.get("multi_assigned_count"),
            },
        )
        self._set_cache(cache_key, ttl_seconds=24 * 60 * 60, result=result)
        return result

    @staticmethod
    def _get_industry_board_map_stockdb() -> dict[str, Any] | None:
        """通过 StockDB 板块镜像构建申万一级行业映射（主路径）。

        `/stockdb/boards` 返回的同一份 `板块*` 镜像里已含申万一/二/三级，
        因此不额外增加上游请求；非题材名单是概念口径的过滤器，行业口径不适用。
        """
        if not settings.stockdb_enabled or not settings.stockdb_boards_enabled:
            return None
        try:
            board_result = _get_stockdb_provider().get_boards(
                types=("sw_1",), exclude_names=frozenset()
            )
        except Exception:
            logger.debug("StockDB 申万行业映射异常", exc_info=True)
            return None
        if not board_result.available or not isinstance(board_result.data, dict):
            return None

        industry_to_symbols = {
            str(name): list(symbols)
            for name, symbols in (
                board_result.data.get("sector_to_symbols") or {}
            ).items()
            if symbols
        }
        if not industry_to_symbols:
            return None

        # 申万一级理论上互斥，但 qh 实测有少数标的同时挂在两个一级板块（均涉及
        # “采掘”）。按名称排序取首个而非上游行序，保证同一份镜像多次构建结果一致，
        # 否则回测会因归属漂移而不可复现。
        symbol_to_industry: dict[str, str] = {}
        multi_assigned: list[str] = []
        for symbol, industries in (
            board_result.data.get("symbol_to_sectors") or {}
        ).items():
            if not industries:
                continue
            names = sorted(str(item) for item in industries)
            symbol_to_industry[str(symbol)] = names[0]
            if len(names) > 1:
                multi_assigned.append(str(symbol))
        if not symbol_to_industry:
            return None

        return {
            "symbol_to_industry": symbol_to_industry,
            "industry_to_symbols": industry_to_symbols,
            "taxonomy": "sw_l1",
            "source": "stockdb_sw_l1",
            "multi_assigned_count": len(multi_assigned),
        }

    # ------------------------------------------------------------------
    # 板块成分
    # ------------------------------------------------------------------

    def get_sector_stocks(
        self,
        sector: str,
    ) -> ProviderResult:
        """获取板块/行业成分股列表。

        优先使用申万一级行业映射，失败后降级到概念板块接口。
        """
        query = {"provider": self.provider_name, "sector": sector}
        try:
            industry_result = self.get_industry_board_map()
            if industry_result.available and isinstance(industry_result.data, dict):
                codes = (industry_result.data.get("industry_to_symbols") or {}).get(
                    sector
                ) or []
                if codes:
                    df = pd.DataFrame({"code": list(dict.fromkeys(codes))})
                    return ProviderResult(
                        status=ProviderStatus.OK,
                        data=df,
                        query_info={**query, "source": "industry_board_map"},
                    )
        except Exception as e:
            industry_error = e
        else:
            industry_error = None

        try:
            df = self._call_with_retry(ak.stock_board_concept_cons_em, symbol=sector)
            if df is None or df.empty:
                reason = f"行业/概念板块 '{sector}' 无成分股数据"
                if industry_error is not None:
                    reason = f"{reason} | industry_map_error: {type(industry_error).__name__}: {industry_error}"
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query,
                    degrade_reason=reason,
                )
            return ProviderResult(
                status=ProviderStatus.DEGRADED,
                data=df,
                query_info={**query, "source": "stock_board_concept_cons_em"},
                degrade_reason=(
                    "get_sector_stocks 降级成功 | "
                    f"query: {self._format_query(query)} | "
                    + (
                        f"industry_map_error: {type(industry_error).__name__}: {industry_error} | "
                        if industry_error is not None
                        else ""
                    )
                    + "fallback=stock_board_concept_cons_em"
                ),
            )
        except Exception as e2:
            if industry_error is None:
                return ProviderResult(
                    status=ProviderStatus.ERROR,
                    error_message=self._build_error_message(
                        "get_sector_stocks(stock_board_concept_cons_em)", query, e2
                    ),
                    query_info=query,
                )
            return ProviderResult(
                status=ProviderStatus.ERROR,
                error_message=(
                    f"{self._build_error_message('get_sector_stocks(industry_board_map)', query, industry_error)} | "
                    f"fallback_error: {type(e2).__name__}: {e2}"
                ),
                query_info=query,
            )

    # ------------------------------------------------------------------
    # 资金流（已下线，保留签名兼容调用方）
    # ------------------------------------------------------------------

    def get_stock_money_flow(
        self,
        symbol: str,
        *,
        klt: int = 15,
        lmt: int = 5,
    ) -> ProviderResult:
        """个股资金流向 K 线已从生产链路下线，保留签名兼容调用方。"""
        symbol_6 = self._to_symbol_6(symbol)
        secid = self._to_eastmoney_secid(symbol_6)
        query = {
            "provider": self.provider_name,
            "symbol": symbol_6,
            "secid": secid,
            "klt": klt,
            "lmt": lmt,
        }
        return ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info=query,
            degrade_reason="该 Eastmoney 数据源已因 qh 不稳定验证从生产链路下线",
        )

    def get_stock_money_flow_daily(
        self,
        symbol: str,
        *,
        limit: int = 60,
        use_cache: bool = True,
    ) -> ProviderResult:
        """获取个股日频资金流；MCP 镜像缺口使用东财直连兜底。

        ``use_cache`` 仅为门面签名兼容，本路径不读不写缓存。
        """
        _ = use_cache
        symbol_6 = self._to_symbol_6(symbol)
        secid = self._to_eastmoney_secid(symbol_6)
        query = {
            "provider": self.provider_name,
            "operation": "stock_money_flow_daily",
            "symbol": symbol_6,
            "secid": secid,
            "limit": limit,
            "source": "eastmoney_fflow",
        }
        if not (
            settings.eastmoney_fallback_enabled
            and settings.eastmoney_money_flow_fallback_enabled
        ):
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={**query, "disabled": True},
                degrade_reason="东财资金流兜底开关关闭",
            )
        try:
            rows = get_eastmoney_quote_client().fetch_money_flow_daily(
                symbol_6,
                limit=max(1, int(limit)),
            )
            return ProviderResult(
                status=ProviderStatus.OK,
                data=rows,
                query_info={**query, "row_count": len(rows)},
            )
        except EastmoneyDataMissing as exc:
            reason = getattr(exc, "reason", "data_none")
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={
                    **query,
                    "data_missing": reason == "data_none",
                    "empty_rows": reason == "empty_rows",
                    "data_missing_reason": reason,
                },
                degrade_reason=f"东财资金流标的无数据: {str(exc)[:300]}",
            )
        except EastmoneyUnavailable as exc:
            message = str(exc)[:500]
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={
                    **query,
                    "failure_domain": "money_flow",
                    "last_upstream_error": message,
                    "circuit_open": message == "breaker_open",
                },
                degrade_reason=f"东财资金流兜底不可用: {message}",
            )
        except Exception as exc:  # noqa: BLE001 — provider 门面 fail-closed
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={
                    **query,
                    "failure_domain": "money_flow",
                    "last_upstream_error": f"{type(exc).__name__}: {exc}"[:500],
                },
                degrade_reason=f"东财资金流兜底异常: {type(exc).__name__}",
                error_message=str(exc)[:300],
            )

    def get_concept_money_flow(
        self,
        *,
        page_size: int = 200,
        use_cache: bool = True,
    ) -> ProviderResult:
        """概念板块资金流已从生产链路下线，保留签名兼容调用方。"""
        query = {
            "provider": self.provider_name,
            "operation": "concept_money_flow",
            "page_size": page_size,
        }
        return ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info=query,
            degrade_reason="该 Eastmoney 数据源已因 qh 不稳定验证从生产链路下线",
        )

    def get_market_breadth(self, *, use_cache: bool = True) -> ProviderResult:
        """市场宽度 Eastmoney 路径已从生产链路下线，保留签名兼容调用方。"""
        query = {
            "provider": self.provider_name,
            "operation": "market_breadth",
        }
        return ProviderResult(
            status=ProviderStatus.MISSING_DATA,
            query_info=query,
            degrade_reason="该 Eastmoney 数据源已因 qh 不稳定验证从生产链路下线",
        )
