"""StockDB 升级影子评估：分钟线覆盖、批量性能、日线契约；默认不写库。"""
from __future__ import annotations

import logging
import statistics
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.services.bridge_adapter import STOCKDB_HEALTH_TIMEOUT
from app.services.data.provider_base import ProviderStatus
from app.services.data.stockdb_provider import StockDBProvider

logger = logging.getLogger("data.stockdb_shadow")
_CST = ZoneInfo("Asia/Shanghai")
_MINUTE_SHADOW_TOTAL_BUDGET_SECONDS = 45.0
_MINUTE_SHADOW_MAX_CONSECUTIVE_FAILURES = 1

# 缩短验证路径用的默认主板探针池（覆盖沪/深 + 高流动性）
_DEFAULT_SHADOW_SYMBOLS = [
    "600000",
    "600519",
    "600036",
    "601318",
    "601166",
    "600887",
    "601088",
    "600276",
    "601012",
    "600309",
    "000001",
    "000002",
    "000858",
    "000333",
    "002415",
    "000651",
    "002594",
    "000725",
    "002142",
    "300750",
    "601398",
    "601288",
    "600030",
    "601668",
    "600104",
    "000063",
    "002304",
    "601857",
    "600028",
    "601766",
    "000568",
    "002352",
    "600900",
    "601919",
    "600048",
    "000166",
    "601211",
    "600016",
    "601328",
    "600050",
    "601601",
    "600585",
    "601818",
    "000776",
    "002271",
    "600031",
    "601186",
    "000338",
    "601006",
    "600019",
]


def _compact(value: Any) -> str:
    return str(value or "").replace("-", "")[:8]


def _iso(value: Any) -> str | None:
    text = _compact(value)
    if len(text) != 8 or not text.isdigit():
        return None
    return f"{text[:4]}-{text[4:6]}-{text[6:8]}"


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 4)
    rank = (len(ordered) - 1) * pct
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return round(ordered[low] * (1 - weight) + ordered[high] * weight, 4)


def _is_trading_session_minute(dt: datetime) -> bool:
    minutes = dt.hour * 60 + dt.minute
    morning = 9 * 60 + 30 <= minutes <= 11 * 60 + 30
    afternoon = 13 * 60 <= minutes <= 15 * 60
    return morning or afternoon


def _completed_trade_dates(max_days: int) -> list[str]:
    """用工作日近似交易日；跳过当日未收盘。"""
    now = datetime.now(_CST)
    cursor = now.date()
    if now.hour < 16:
        cursor -= timedelta(days=1)
    out: list[str] = []
    guard = 0
    while len(out) < max_days and guard < max_days * 4:
        guard += 1
        if cursor.weekday() < 5:
            out.append(cursor.isoformat())
        cursor -= timedelta(days=1)
    return list(reversed(out))


class StockDBShadowService:
    """升级观察用影子评估服务。"""

    def __init__(self, provider: StockDBProvider | None = None) -> None:
        self._provider = provider or StockDBProvider()

    def enabled_snapshot(self) -> dict[str, Any]:
        return {
            "stockdb_enabled": settings.stockdb_enabled,
            "stockdb_daily_fallback_enabled": settings.stockdb_daily_fallback_enabled,
            "stockdb_share_info_enabled": settings.stockdb_share_info_enabled,
            "stockdb_realtime_turnover_helper_enabled": (
                settings.stockdb_realtime_turnover_helper_enabled
            ),
            "stockdb_minute_fallback_enabled": settings.stockdb_minute_fallback_enabled,
            "stockdb_cache_warmup_enabled": settings.stockdb_cache_warmup_enabled,
            "stockdb_minute_write_enabled": settings.stockdb_minute_write_enabled,
            "stockdb_bridge_timeout": settings.stockdb_bridge_timeout,
            "stockdb_circuit_breaker_cooldown_seconds": (
                settings.stockdb_circuit_breaker_cooldown_seconds
            ),
            "stockdb_shadow_max_symbols": settings.stockdb_shadow_max_symbols,
            "stockdb_shadow_max_days": settings.stockdb_shadow_max_days,
            "stockdb_cross_section_enabled": settings.stockdb_cross_section_enabled,
            "stockdb_cross_section_min_symbols": (
                settings.stockdb_cross_section_min_symbols
            ),
            "stockdb_adjust_factor_enabled": settings.stockdb_adjust_factor_enabled,
            "stockdb_daily_price_fallback_enabled": (
                settings.stockdb_daily_price_fallback_enabled
            ),
            "stockdb_boards_enabled": settings.stockdb_boards_enabled,
            "gmtrade_bridge_configured": bool(settings.gmtrade_bridge_base_url),
            "lane": "experimental/shadow"
            if not settings.stockdb_minute_write_enabled
            else "write_enabled",
        }

    def probe_daily_contract(self, symbol: str = "600633") -> dict[str, Any]:
        """P0 日线契约：actual_adjust=none，换手率小数，非价格字段可读。"""
        end = datetime.now(_CST).date()
        start = end - timedelta(days=10)
        started = time.perf_counter()
        result = self._provider.get_daily_bars(
            symbol,
            start.isoformat(),
            end.isoformat(),
            adjust="none",
        )
        seconds = round(time.perf_counter() - started, 4)
        query_info = result.query_info or {}
        sample: dict[str, Any] = {}
        turnover_ok = None
        if result.status == ProviderStatus.OK and result.data is not None:
            df = result.data
            if not df.empty:
                row = df.iloc[-1]
                sample = {
                    "date": str(row.get("date")),
                    "turnover_rate": row.get("turnover_rate"),
                    "amplitude": row.get("amplitude"),
                    "pct_change": row.get("pct_change"),
                    "close": row.get("close"),
                }
                tr = row.get("turnover_rate")
                try:
                    tr_f = float(tr) if tr is not None else None
                except (TypeError, ValueError):
                    tr_f = None
                # 小数比例：正常主板日换手通常 < 1.0（100%）；> 5 视为单位异常
                turnover_ok = tr_f is None or 0 <= tr_f <= 5
        qfq_request = self._provider.get_daily_bars(
            symbol, start.isoformat(), end.isoformat(), adjust="qfq"
        )
        return {
            "ok": result.status == ProviderStatus.OK,
            "status": str(result.status),
            "seconds": seconds,
            "actual_adjust": query_info.get("actual_adjust"),
            "source": query_info.get("source"),
            "rows": query_info.get("rows"),
            "sample": sample,
            "turnover_rate_unit_ok": turnover_ok,
            "non_price_fields_present": bool(
                sample.get("turnover_rate") is not None
                or sample.get("amplitude") is not None
                or sample.get("pct_change") is not None
            ),
            "qfq_request_status": str(qfq_request.status),
            "qfq_rejected": qfq_request.status == ProviderStatus.UNAVAILABLE,
            "degrade_reason": result.degrade_reason or result.error_message,
        }

    def benchmark_share_info_batch(
        self,
        symbols: list[str] | None = None,
        *,
        trade_date: str | None = None,
        sizes: list[int] | None = None,
    ) -> dict[str, Any]:
        """对比 batch 路径耗时（默认路径）；可选逐票并发对照小样本。"""
        pool = list(symbols or _DEFAULT_SHADOW_SYMBOLS)
        trade_date = trade_date or datetime.now(_CST).date().isoformat()
        sizes = sizes or [10, 20, min(50, len(pool))]
        runs: list[dict[str, Any]] = []
        for size in sizes:
            sample = pool[: max(1, min(size, len(pool)))]
            started = time.perf_counter()
            records = self._provider.batch_get_share_info(sample, trade_date)
            seconds = round(time.perf_counter() - started, 4)
            metrics = dict(self._provider.last_batch_metrics or {})
            runs.append(
                {
                    "size": len(sample),
                    "seconds": seconds,
                    "hit": len(records),
                    "metrics": metrics,
                    "mode": metrics.get("mode"),
                }
            )

        # 小样本 legacy 对照：最多 10 只，避免盘中放大 bridge 压力
        legacy_sample = pool[: min(10, len(pool))]

        def _legacy_one(sym: str) -> tuple[bool, float]:
            t0 = time.perf_counter()
            try:
                res = self._provider.get_share_info(sym, trade_date)
                ok = res.status == ProviderStatus.OK
            except Exception:
                ok = False
            return ok, time.perf_counter() - t0

        legacy_started = time.perf_counter()
        legacy_hit = 0
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(_legacy_one, sym) for sym in legacy_sample]
            for future in as_completed(futures):
                try:
                    ok, _ = future.result()
                    if ok:
                        legacy_hit += 1
                except Exception:
                    pass
        legacy_total = round(time.perf_counter() - legacy_started, 4)

        return {
            "trade_date": trade_date,
            "batch_runs": runs,
            "legacy_concurrent_10": {
                "size": len(legacy_sample),
                "seconds": legacy_total,
                "hit": legacy_hit,
                "max_workers": 4,
            },
            "batch_faster_than_legacy_10": bool(
                runs
                and any(r["size"] >= 10 for r in runs)
                and min(
                    (r["seconds"] for r in runs if r["size"] >= 10),
                    default=legacy_total,
                )
                <= legacy_total
            ),
        }

    def evaluate_minute_shadow(
        self,
        *,
        symbols: list[str] | None = None,
        trade_dates: list[str] | None = None,
        max_symbols: int | None = None,
        max_days: int | None = None,
    ) -> dict[str, Any]:
        """历史 1m shadow：量化可补缺口与性能，默认不写 minute_bars。"""
        if not settings.stockdb_enabled or not settings.stockdb_minute_fallback_enabled:
            return {
                "enabled": False,
                "skipped": True,
                "reason": "stockdb 或 minute fallback 未启用",
            }

        max_symbols = max_symbols or settings.stockdb_shadow_max_symbols
        max_days = max_days or settings.stockdb_shadow_max_days
        symbol_list = list(symbols or _DEFAULT_SHADOW_SYMBOLS)[:max_symbols]
        dates = list(trade_dates or _completed_trade_dates(max_days))[:max_days]
        expected = max(1, int(settings.stockdb_shadow_expected_1m_bars))

        samples: list[dict[str, Any]] = []
        latencies: list[float] = []
        ok_count = 0
        missing_count = 0
        error_count = 0
        total_rows = 0
        gap_if_empty_cache = 0
        lunch_pseudo_bars = 0
        duplicate_timestamps = 0
        coverage_ratios: list[float] = []
        shadow_started = time.perf_counter()
        attempted_pairs = 0
        consecutive_failures = 0
        aborted = False
        abort_reason: str | None = None

        for trade_date in dates:
            for symbol in symbol_list:
                elapsed = time.perf_counter() - shadow_started
                if elapsed >= _MINUTE_SHADOW_TOTAL_BUDGET_SECONDS:
                    aborted = True
                    abort_reason = (
                        "分钟 shadow 超过总时间预算 "
                        f"{_MINUTE_SHADOW_TOTAL_BUDGET_SECONDS:.0f}s"
                    )
                    break

                started = time.perf_counter()
                result = self._provider.get_minute_bars(
                    symbol, trade_date, trade_date, frequency="1m"
                )
                attempted_pairs += 1
                seconds = round(time.perf_counter() - started, 4)
                latencies.append(seconds)
                item: dict[str, Any] = {
                    "symbol": symbol,
                    "trade_date": trade_date,
                    "seconds": seconds,
                    "status": str(result.status),
                }
                if result.status == ProviderStatus.OK and result.data is not None:
                    df = result.data
                    rows = len(df)
                    total_rows += rows
                    ok_count += 1
                    coverage = min(1.0, rows / expected) if expected else 0.0
                    coverage_ratios.append(coverage)
                    # 假定当前 cache 为空时，这些 bar 即可补缺口（shadow 量化）
                    gap_if_empty_cache += rows
                    dups = 0
                    lunch = 0
                    if "bar_time" in df.columns:
                        times = [t for t in df["bar_time"].tolist() if t is not None]
                        if times:
                            dups = len(times) - len(set(times))
                            for t in times:
                                if isinstance(t, datetime) and not _is_trading_session_minute(
                                    t.astimezone(_CST)
                                    if t.tzinfo
                                    else t.replace(tzinfo=_CST)
                                ):
                                    lunch += 1
                    duplicate_timestamps += dups
                    lunch_pseudo_bars += lunch
                    item.update(
                        {
                            "rows": rows,
                            "coverage_vs_expected": round(coverage, 4),
                            "duplicate_timestamps": dups,
                            "off_session_bars": lunch,
                            "actual_adjust": (result.query_info or {}).get(
                                "actual_adjust"
                            ),
                            "lane": (result.query_info or {}).get("lane"),
                        }
                    )
                elif result.status in {
                    ProviderStatus.MISSING_DATA,
                    ProviderStatus.UNAVAILABLE,
                }:
                    missing_count += 1
                    item["reason"] = result.degrade_reason or result.error_message
                else:
                    error_count += 1
                    item["reason"] = result.degrade_reason or result.error_message
                samples.append(item)

                if result.status in {
                    ProviderStatus.ERROR,
                    ProviderStatus.UNAVAILABLE,
                }:
                    consecutive_failures += 1
                    if (
                        consecutive_failures
                        >= _MINUTE_SHADOW_MAX_CONSECUTIVE_FAILURES
                    ):
                        aborted = True
                        abort_reason = (
                            "分钟 shadow 遇到不可用响应，已熔断剩余请求 | "
                            f"symbol={symbol} trade_date={trade_date} "
                            f"status={result.status}"
                        )
                        break
                else:
                    consecutive_failures = 0
            if aborted:
                break

        requested = len(symbol_list) * len(dates)
        return {
            "enabled": True,
            "skipped": False,
            "lane": "experimental/shadow",
            "write_enabled": settings.stockdb_minute_write_enabled,
            "requested_pairs": requested,
            "attempted_pairs": attempted_pairs,
            "skipped_pairs": max(0, requested - attempted_pairs),
            "aborted": aborted,
            "abort_reason": abort_reason,
            "total_budget_seconds": _MINUTE_SHADOW_TOTAL_BUDGET_SECONDS,
            "symbols": symbol_list,
            "trade_dates": dates,
            "ok": ok_count,
            "missing": missing_count,
            "error": error_count,
            "total_rows": total_rows,
            "potential_gap_fill_rows_if_empty_cache": gap_if_empty_cache,
            "duplicate_timestamps": duplicate_timestamps,
            "off_session_bars": lunch_pseudo_bars,
            "coverage_avg": round(statistics.mean(coverage_ratios), 4)
            if coverage_ratios
            else None,
            "coverage_min": round(min(coverage_ratios), 4) if coverage_ratios else None,
            "latency_p50": _percentile(latencies, 0.50),
            "latency_p95": _percentile(latencies, 0.95),
            "failure_rate": round(
                (missing_count + error_count) / attempted_pairs, 4
            )
            if attempted_pairs
            else None,
            "bar_time_semantics": "raw_stockdb_timestamp_as_bar_time",
            "note": (
                "仅 shadow 计量；不写 minute_bars。"
                "写库需 stockdb_minute_write_enabled=true 且通过验收。"
            ),
            "samples": samples[:50],
            "samples_truncated": max(0, len(samples) - 50),
        }

    # ------------------------------------------------------------------
    # P3-A / P3-B / P3-C 探针
    # ------------------------------------------------------------------

    def probe_cross_section(self) -> dict[str, Any]:
        """P3-A：全市场单日截面可用性与字段覆盖。"""
        trade_dates = _completed_trade_dates(3)
        if not trade_dates:
            return {"ok": False, "skipped": True, "reason": "无已完成交易日"}
        trade_date = trade_dates[-1]
        started = time.perf_counter()
        result = self._provider.get_daily_cross_section(trade_date)
        seconds = round(time.perf_counter() - started, 3)
        query_info = result.query_info or {}
        rows = result.data if isinstance(result.data, dict) else {}
        coverage: dict[str, int] = {}
        for field in (
            "total_shares",
            "float_shares",
            "pe_ttm",
            "pb",
            "total_mv",
            "float_mv",
        ):
            coverage[field] = sum(
                1 for row in rows.values() if row.get(field) is not None
            )
        sample_symbol = next(iter(rows), None)
        return {
            "ok": result.status == ProviderStatus.OK,
            "status": str(result.status),
            "trade_date": trade_date,
            "seconds": seconds,
            "symbols": len(rows),
            "bridge_seconds": query_info.get("bridge_seconds"),
            "raw_rows": query_info.get("raw_rows"),
            "mismatched_date_rows": query_info.get("mismatched_date_rows"),
            "field_coverage": coverage,
            "sample": rows.get(sample_symbol) if sample_symbol else None,
            "http_status": query_info.get("http_status"),
            "degrade_reason": result.degrade_reason or result.error_message,
        }

    def probe_adjust_factors(
        self, symbols: list[str] | None = None
    ) -> dict[str, Any]:
        """P3-B：复权因子可读性 + hfq/raw 比例一致性。

        同一标的的 hfq/raw 应等于该日 cum；若比例在无除权区间内飘移，说明口径异常。
        """
        targets = symbols or ["600633", "600000", "000001"]
        end = datetime.now(_CST).date()
        start = end - timedelta(days=30)
        items: list[dict[str, Any]] = []
        ok_count = 0
        for symbol in targets:
            entry: dict[str, Any] = {"symbol": symbol}
            factor_result = self._provider.get_adjust_factors(symbol)
            entry["factor_status"] = str(factor_result.status)
            factors = (
                factor_result.data if isinstance(factor_result.data, list) else []
            )
            entry["factor_rows"] = len(factors)
            entry["latest_cum"] = (factor_result.query_info or {}).get("latest_cum")

            hfq_result = self._provider.get_daily_bars_hfq(
                symbol, start.isoformat(), end.isoformat()
            )
            entry["hfq_status"] = str(hfq_result.status)
            if hfq_result.status == ProviderStatus.OK and hfq_result.data is not None:
                hfq_df = hfq_result.data
                raw_result = self._provider.get_daily_bars(
                    symbol, start.isoformat(), end.isoformat(), adjust="none"
                )
                import bisect

                factor_dates = [str(item["date"]) for item in factors]
                factor_cums = [float(item["cum"]) for item in factors]
                ratios: list[float] = []
                rel_errors: list[float] = []
                if raw_result.status == ProviderStatus.OK and raw_result.data is not None:
                    raw_by_date = {
                        str(row["date"]): row["close"]
                        for _, row in raw_result.data.iterrows()
                        if row.get("close")
                    }
                    for _, row in hfq_df.iterrows():
                        raw_close = raw_by_date.get(str(row.get("date")))
                        hfq_close = row.get("close")
                        if not raw_close or not hfq_close:
                            continue
                        try:
                            ratio = float(hfq_close) / float(raw_close)
                        except (TypeError, ValueError, ZeroDivisionError):
                            continue
                        ratios.append(ratio)
                        # 区间内发生除权时比例本就会换档，因此逐日对照当日 cum，
                        # 而不是要求整段恒定。
                        date_key = str(row.get("date")).replace("-", "")[:8]
                        idx = bisect.bisect_right(factor_dates, date_key) - 1
                        expected = factor_cums[idx] if idx >= 0 else 1.0
                        if expected:
                            rel_errors.append(abs(ratio / expected - 1.0))
                entry["rows"] = int(len(hfq_df))
                entry["actual_adjust"] = (hfq_result.query_info or {}).get(
                    "actual_adjust"
                )
                if ratios:
                    entry["ratio_min"] = round(min(ratios), 6)
                    entry["ratio_max"] = round(max(ratios), 6)
                    entry["ratio_spread"] = round(max(ratios) - min(ratios), 6)
                    entry["distinct_ratio_levels"] = len(
                        {round(value, 4) for value in ratios}
                    )
                if rel_errors:
                    # 唯一正确性指标：每日 hfq/raw 是否等于当日 cum（容二位小数舍入误差）。
                    entry["max_cum_rel_error"] = round(max(rel_errors), 8)
                    entry["cum_mapping_ok"] = max(rel_errors) <= 0.005
                ok_count += 1
            else:
                entry["degrade_reason"] = (
                    hfq_result.degrade_reason or hfq_result.error_message
                )
            items.append(entry)
        return {
            "ok": ok_count > 0,
            "requested": len(targets),
            "hit": ok_count,
            "items": items,
        }

    def probe_boards(self) -> dict[str, Any]:
        """P3-C：THS 板块镜像可用性，以及 akshare THS 成分股链路当前状态。"""
        import akshare as ak

        started = time.perf_counter()
        result = self._provider.get_boards(sources=("ths",), types=("concept",))
        seconds = round(time.perf_counter() - started, 3)
        query_info = result.query_info or {}
        data = result.data if isinstance(result.data, dict) else {}
        sector_to_symbols = data.get("sector_to_symbols") or {}
        symbol_to_sectors = data.get("symbol_to_sectors") or {}
        sizes = sorted(len(v) for v in sector_to_symbols.values())
        # 每只股票的板块归属数；ths_sector_purity = 1 / 候选板块数，
        # 因此这组分位数直接决定因子取值分布。
        candidate_counts = sorted(len(v) for v in symbol_to_sectors.values())

        def _pct(values: list[int], pct: float) -> int | None:
            if not values:
                return None
            return values[min(len(values) - 1, int(len(values) * pct))]

        return {
            "ok": result.status == ProviderStatus.OK,
            "status": str(result.status),
            "seconds": seconds,
            "sector_count": len(sector_to_symbols),
            "symbol_count": len(data.get("symbol_to_sectors") or {}),
            "source_counts": query_info.get("source_counts"),
            "type_counts": query_info.get("type_counts"),
            "members_min": sizes[0] if sizes else None,
            "members_p50": sizes[len(sizes) // 2] if sizes else None,
            "members_max": sizes[-1] if sizes else None,
            "excluded_board_hits": query_info.get("excluded_board_hits"),
            "symbol_board_count_p50": _pct(candidate_counts, 0.5),
            "symbol_board_count_p90": _pct(candidate_counts, 0.9),
            "symbol_board_count_max": candidate_counts[-1] if candidate_counts else None,
            "purity_p50": (
                round(1.0 / _pct(candidate_counts, 0.5), 4)
                if _pct(candidate_counts, 0.5)
                else None
            ),
            "purity_p10": (
                round(1.0 / _pct(candidate_counts, 0.9), 4)
                if _pct(candidate_counts, 0.9)
                else None
            ),
            "sample_sectors": list(sector_to_symbols.keys())[:5],
            "akshare_name_api_available": callable(
                getattr(ak, "stock_board_concept_name_ths", None)
            ),
            "akshare_cons_api_available": callable(
                getattr(ak, "stock_board_concept_cons_ths", None)
            ),
            "akshare_version": getattr(ak, "__version__", None),
            "degrade_reason": result.degrade_reason or result.error_message,
        }

    def run_observe(
        self,
        *,
        include_minute_shadow: bool = True,
        include_batch_benchmark: bool = True,
        include_p3_probes: bool = True,
        include_cross_section: bool = False,
        max_symbols: int | None = None,
        max_days: int | None = None,
    ) -> dict[str, Any]:
        """一次聚合观察：配置 + 日线契约 + 批量性能 + 分钟 shadow。"""
        started = time.perf_counter()
        health = None
        try:
            health = self._provider._get_bridge().get_stockdb_health(
                timeout=max(settings.stockdb_bridge_timeout, STOCKDB_HEALTH_TIMEOUT)
            )
        except Exception as exc:
            health = {"error": str(exc)}
        if not isinstance(health, dict):
            health = {
                "available": None,
                "error": "bridge /stockdb/health 无响应或超时",
            }

        payload: dict[str, Any] = {
            "observed_at": datetime.now(_CST).isoformat(),
            "config": self.enabled_snapshot(),
            "health": health,
            "daily_contract": self.probe_daily_contract(),
        }
        if include_batch_benchmark and settings.stockdb_share_info_enabled:
            try:
                payload["batch_benchmark"] = self.benchmark_share_info_batch()
            except Exception as exc:
                payload["batch_benchmark"] = {"ok": False, "error": str(exc)}
        if include_minute_shadow:
            try:
                payload["minute_shadow"] = self.evaluate_minute_shadow(
                    max_symbols=max_symbols,
                    max_days=max_days,
                )
            except Exception as exc:
                payload["minute_shadow"] = {"ok": False, "error": str(exc)}
        if include_p3_probes:
            probes: list[tuple[str, Any]] = [
                ("adjust_factors", self.probe_adjust_factors),
                ("boards", self.probe_boards),
            ]
            if include_cross_section:
                # 全市场扫描是最重的 StockDB 操作（实测 31–37s，占住串行锁），
                # 且已观察到连续重扫后 stockdb 数据层假死；默认不自动跑。
                probes.insert(0, ("cross_section", self.probe_cross_section))
            else:
                payload["cross_section"] = {
                    "ok": None,
                    "skipped": True,
                    "reason": "默认不跑全市场扫描（重查询）；需传 include_cross_section=true",
                }
            for key, probe in probes:
                try:
                    payload[key] = probe()
                except Exception as exc:
                    payload[key] = {"ok": False, "error": str(exc)}

        payload["seconds"] = round(time.perf_counter() - started, 3)
        payload["verdict"] = self._build_verdict(payload)
        return payload

    @staticmethod
    def _build_verdict(payload: dict[str, Any]) -> dict[str, Any]:
        risks: list[str] = []
        passes: list[str] = []
        incomplete: list[str] = []
        config = payload.get("config") or {}
        health_value = payload.get("health")
        health: dict[str, Any] = health_value if isinstance(health_value, dict) else {}
        daily = payload.get("daily_contract") or {}
        batch = payload.get("batch_benchmark") or {}
        minute = payload.get("minute_shadow") or {}
        cross_section = payload.get("cross_section") or {}
        adjust_factors = payload.get("adjust_factors") or {}
        boards = payload.get("boards") or {}

        if not config.get("stockdb_enabled"):
            risks.append("STOCKDB_ENABLED=false，主补源未启用")
        else:
            passes.append("StockDB 总开关已启用")

        if health.get("available") is True:
            passes.append("StockDB 端口可达")
            statuses = [
                item.get("status") if isinstance(item, dict) else "unknown"
                for item in health.get("probe_results") or []
            ]
            probe_failed = health.get("data_probe_ok") is False or any(
                s != "ok" for s in statuses
            )
            if probe_failed:
                if statuses and all(s == "timeout" for s in statuses):
                    risks.append(
                        f"StockDB 近期日线 {len(statuses)} 个探针全部超时，需核查 Windows 数据服务"
                    )
                else:
                    risks.append(f"StockDB 近期日线未查全：{statuses or '缺少明细'}")
            elif health.get("data_probe_ok") is not True:
                incomplete.append("StockDB 近期日线查全状态未知")
            lag = health.get("trade_day_lag")
            if lag is not None:
                try:
                    if int(lag) > 2:
                        risks.append(f"数据陈旧 trade_day_lag={lag}")
                    elif not probe_failed and health.get("data_probe_ok") is True:
                        passes.append(f"新鲜度可接受 trade_day_lag={lag}")
                except (TypeError, ValueError):
                    pass
        elif health.get("available") is False:
            risks.append("StockDB health 不可用")
        else:
            risks.append(f"StockDB 健康探针不可读：{health.get('error') or '无响应'}")

        if daily.get("ok") and str(daily.get("actual_adjust") or "").lower() in {
            "none",
            "raw",
        }:
            passes.append("日线 actual_adjust=none 契约正确")
        else:
            risks.append("日线契约探针失败或 actual_adjust 异常")
        if daily.get("qfq_rejected"):
            passes.append("非 none/raw 请求已正确拒绝")
        if daily.get("turnover_rate_unit_ok") is False:
            risks.append("turnover_rate 单位疑似未 /100")

        if batch.get("batch_runs"):
            modes = {r.get("mode") for r in batch["batch_runs"]}
            if "batch" in modes:
                passes.append("股本补源走 bridge 批量路径")
            elif "legacy_concurrent" in modes:
                risks.append("批量接口回退 legacy 逐票，检查 bridge 是否已升级")

        coverage_threshold = 0.99
        minute_write_blockers: list[str] = []

        if minute.get("enabled") and not minute.get("skipped"):
            fr = minute.get("failure_rate")
            if minute.get("aborted"):
                risks.append(
                    "分钟 shadow 已提前熔断："
                    + str(minute.get("abort_reason") or "unknown")
                )
            if fr is not None and fr > 0.2:
                risks.append(f"分钟 shadow 失败率偏高 failure_rate={fr}")
            elif minute.get("ok", 0) > 0:
                passes.append(
                    f"分钟 shadow 可读 ok={minute.get('ok')} "
                    f"coverage_avg={minute.get('coverage_avg')} "
                    f"coverage_min={minute.get('coverage_min')}"
                )
            if minute.get("write_enabled"):
                risks.append("分钟写库已打开，但正式验收未完成时应保持 STOCKDB_MINUTE_WRITE_ENABLED=false")
            else:
                passes.append("分钟写库保持关闭（shadow only）")

            # 写库门槛：覆盖率 ≥99%、无重复/盘外 bar、失败率低；且必须另有连续 5 日证据
            cov_avg = minute.get("coverage_avg")
            cov_min = minute.get("coverage_min")
            try:
                if cov_avg is None or float(cov_avg) < coverage_threshold:
                    minute_write_blockers.append(
                        f"coverage_avg={cov_avg} < {coverage_threshold}（计划门槛 99%）"
                    )
            except (TypeError, ValueError):
                minute_write_blockers.append("coverage_avg 不可解析")
            try:
                if cov_min is None or float(cov_min) < coverage_threshold:
                    minute_write_blockers.append(
                        f"coverage_min={cov_min} < {coverage_threshold}（计划门槛 99%）"
                    )
            except (TypeError, ValueError):
                minute_write_blockers.append("coverage_min 不可解析")
            if int(minute.get("duplicate_timestamps") or 0) > 0:
                minute_write_blockers.append(
                    f"存在重复时间戳 duplicate_timestamps={minute.get('duplicate_timestamps')}"
                )
            if int(minute.get("off_session_bars") or 0) > 0:
                minute_write_blockers.append(
                    f"存在盘外 bar off_session_bars={minute.get('off_session_bars')}"
                )
            try:
                if fr is not None and float(fr) > 0.05:
                    minute_write_blockers.append(f"failure_rate={fr} > 0.05")
            except (TypeError, ValueError):
                pass
            if not minute.get("ok"):
                minute_write_blockers.append("分钟 shadow 无成功样本")
            # 单次 observe 不能代替连续 5 日证据；写库永远要求显式 5 日验收结论
            minute_write_blockers.append(
                "缺少连续 5 个交易日 shadow 验收证据（须由 /free-stockdb-upgrade-observe 累计）"
            )
            minute_write_blockers.append(
                "真实 minute_bars 缓存缺口统计与跨 GM/PyTDX/BaoStock 字段对齐尚未完成"
            )
        else:
            minute_write_blockers.append("未执行分钟 shadow 或已跳过")

        if minute_write_blockers:
            incomplete.append(
                "P2 写库未放行：" + "; ".join(minute_write_blockers[:3])
                + ("…" if len(minute_write_blockers) > 3 else "")
            )
        incomplete.append("P1 连续 5 个交易日观察未完成（须每日手动 skill）")

        # ---------------- P3-A 全市场截面 ----------------
        if cross_section:
            if cross_section.get("skipped"):
                incomplete.append("P3-A 截面未执行：" + str(cross_section.get("reason")))
            elif cross_section.get("ok") is None:
                incomplete.append("P3-A 截面未执行")
            elif cross_section.get("ok"):
                symbols = int(cross_section.get("symbols") or 0)
                if symbols < 4000:
                    risks.append(f"P3-A 截面标的数偏少 symbols={symbols}")
                else:
                    passes.append(
                        f"P3-A 全市场截面可用 symbols={symbols} "
                        f"seconds={cross_section.get('seconds')}"
                    )
                coverage = cross_section.get("field_coverage") or {}
                for field in ("total_shares", "float_shares", "total_mv"):
                    hit = int(coverage.get(field) or 0)
                    if symbols > 0 and hit / symbols < 0.9:
                        risks.append(
                            f"P3-A 字段覆盖不足 {field}={hit}/{symbols}"
                        )
            elif cross_section.get("http_status") == 409:
                incomplete.append("P3-A 截面处于交易时段护栏，本次未执行")
            else:
                risks.append(
                    f"P3-A 截面不可用 status={cross_section.get('status')} "
                    f"reason={cross_section.get('degrade_reason')}"
                )

        # ---------------- P3-B 复权因子 ----------------
        if adjust_factors:
            if adjust_factors.get("ok"):
                bad = [
                    (item.get("symbol"), item.get("max_cum_rel_error"))
                    for item in adjust_factors.get("items") or []
                    if item.get("cum_mapping_ok") is False
                ]
                unchecked = [
                    item.get("symbol")
                    for item in adjust_factors.get("items") or []
                    if item.get("cum_mapping_ok") is None
                ]
                if bad:
                    risks.append(f"P3-B hfq/raw 与当日 cum 不一致 {bad}")
                else:
                    max_err = max(
                        [
                            float(item.get("max_cum_rel_error") or 0)
                            for item in adjust_factors.get("items") or []
                            if item.get("max_cum_rel_error") is not None
                        ]
                        or [0.0]
                    )
                    passes.append(
                        "P3-B 复权因子可用且逐日 hfq/raw 匹配当日 cum "
                        f"max_rel_error={max_err:.2e} "
                        f"hit={adjust_factors.get('hit')}/{adjust_factors.get('requested')}"
                    )
                if unchecked:
                    incomplete.append(f"P3-B 未能校验 cum 映射的标的：{unchecked}")
            else:
                risks.append("P3-B 复权因子或 hfq 日线不可用")
            if config.get("stockdb_daily_price_fallback_enabled"):
                passes.append(
                    "P3-B 价格兜底已启用（仅 Sina+GM 双失败、不写缓存不落库）"
                )

        # ---------------- P3-C 板块镜像 ----------------
        if boards:
            if boards.get("ok"):
                sector_count = int(boards.get("sector_count") or 0)
                if sector_count < 100:
                    risks.append(f"P3-C THS 板块数偏少 sector_count={sector_count}")
                else:
                    passes.append(
                        f"P3-C THS 板块镜像可用 sectors={sector_count} "
                        f"symbols={boards.get('symbol_count')}"
                    )
            else:
                risks.append(
                    f"P3-C 板块镜像不可用 status={boards.get('status')}"
                )
            # ths_sector_purity = 1 / 候选板块数；归属数过大会把因子压到无区分度
            board_p90 = boards.get("symbol_board_count_p90")
            try:
                if board_p90 is not None and int(board_p90) > 40:
                    risks.append(
                        f"P3-C 板块归属数 p90={board_p90} > 40，"
                        "ths_sector_purity 失去区分度，检查非题材名单是否漏剔"
                    )
                elif board_p90 is not None:
                    passes.append(
                        f"P3-C 板块归属数 p50={boards.get('symbol_board_count_p50')} "
                        f"p90={board_p90}（purity p50={boards.get('purity_p50')}）"
                    )
            except (TypeError, ValueError):
                pass
            if boards.get("akshare_cons_api_available"):
                incomplete.append(
                    "akshare THS 成分股接口已恢复，需重新确认主备优先级"
                )
            else:
                passes.append(
                    "akshare THS 成分股接口仍不可用，StockDB 镜像为唯一 THS 来源"
                )

        status = "pass" if not risks else ("warn" if passes else "fail")
        if risks and passes:
            status = "warn"

        # 严格：任一 blocker 存在则 ready_for_minute_write=false
        ready_for_minute_write = (
            not minute_write_blockers
            and not minute.get("write_enabled")
            and status in {"pass", "warn"}
            and not any("陈旧" in r or "契约" in r for r in risks)
        )

        return {
            "status": status,
            "passes": passes,
            "risks": risks,
            "incomplete": incomplete,
            "ready_for_minute_write": ready_for_minute_write,
            "minute_write_blockers": minute_write_blockers,
            "minute_write_acceptance": {
                "coverage_threshold": coverage_threshold,
                "require_consecutive_trade_days": 5,
                "require_cross_source_alignment": True,
                "require_real_cache_gap_stats": True,
                "write_flag": "STOCKDB_MINUTE_WRITE_ENABLED",
            },
        }
