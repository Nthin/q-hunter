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

    def run_observe(
        self,
        *,
        include_minute_shadow: bool = True,
        include_batch_benchmark: bool = True,
        max_symbols: int | None = None,
        max_days: int | None = None,
    ) -> dict[str, Any]:
        """一次聚合观察：配置 + 日线契约 + 批量性能 + 分钟 shadow。"""
        started = time.perf_counter()
        health = None
        try:
            health = self._provider._get_bridge().get_stockdb_health(
                timeout=settings.stockdb_bridge_timeout
            )
        except Exception as exc:
            health = {"error": str(exc)}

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

        if not config.get("stockdb_enabled"):
            risks.append("STOCKDB_ENABLED=false，主补源未启用")
        else:
            passes.append("StockDB 总开关已启用")

        if health.get("available") is True:
            passes.append("StockDB 服务可达")
            lag = health.get("trade_day_lag")
            if lag is not None:
                try:
                    if int(lag) > 2:
                        risks.append(f"数据陈旧 trade_day_lag={lag}")
                    else:
                        passes.append(f"新鲜度可接受 trade_day_lag={lag}")
                except (TypeError, ValueError):
                    pass
        elif health:
            risks.append("StockDB health 不可用")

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
