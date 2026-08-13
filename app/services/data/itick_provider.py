"""Tick / L2 数据 provider 门面。

历史接口名保留为 ``ITickProvider`` / ``provider_name=itick``，避免会话
``provider_manifest`` 与策略依赖声明大面积改名。

当前后端：StockDB 在线 MCP（``get_ticks`` / ``get_last_tick`` /
``get_call_auction``）。约束：
- 失败一律返回 ProviderResult，**永不抛异常**到调用方；
- 受 ``stockdb_mcp_enabled``、熔断、预算、限速护栏约束；
- **不**接入盘中实时主链 / RealtimeMarketDataProvider；
- 非 tick 类方法仍占位 UNAVAILABLE，避免伪接入；
- 成功结果必须通过时间新鲜度校验，陈旧数据清空 data 并返回
  MISSING_DATA（``available=False``），不得以 DEGRADED 冒充可消费。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.config import settings
from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.itick")


def tick_backend_enabled() -> bool:
    """任一 tick 后端开启即可；具体请求仍按 MCP 优先、东财仅当日兜底。"""
    return bool(
        (settings.stockdb_mcp_enabled and settings.stockdb_mcp_tick_enabled)
        or (settings.eastmoney_fallback_enabled and settings.eastmoney_tick_enabled)
    )


def _stockdb_tick_enabled() -> bool:
    return bool(settings.stockdb_mcp_enabled and settings.stockdb_mcp_tick_enabled)


def _eastmoney_tick_enabled() -> bool:
    return bool(settings.eastmoney_fallback_enabled and settings.eastmoney_tick_enabled)


_BACKEND = "stockdb_mcp"
_CST = ZoneInfo("Asia/Shanghai")
# last_tick / 无明确目标日时的最大可接受日历日滞后（含周末约等于 2 个交易日）
_MAX_LAST_TICK_CALENDAR_LAG_DAYS = 3
# 目标日=当日时，最新 tick 相对 CST now 的最大可接受滞后（秒）。
# 用户接受定期批量延迟，但不允许上午 tick 下午仍驱动 OPEN/ADD。
_MAX_INTRADAY_TICK_LAG_SECONDS = 15 * 60
# MCP tick 连续超时后短路，避免 4 个预取线程对每个标的各等待 4s；冷却到期
# 后仍由下一次请求优先探测 MCP，健康时不改变 MCP-first 顺序。
_MCP_TICK_FAILURE_COOLDOWN_SECONDS = 30.0


class ITickProvider:
    """Tick 数据门面：优先 StockDB MCP，失败/陈旧一律降级且 available=False。"""

    provider_name = "itick"

    def __init__(self, mcp_provider: Any | None = None) -> None:
        # 可注入 mock；默认懒加载，避免 import 期副作用。
        self._mcp = mcp_provider
        # 盘中短超时路径专用 provider（独立 client，永不改共享单例 timeout）
        self._tick_mcp: Any | None = None
        self._mcp_tick_state_lock = threading.Lock()
        self._mcp_tick_cooldown_until = 0.0
        self._mcp_tick_last_failure: str | None = None

    # -- 非 tick 能力：明确未接入，避免伪可用 ----------------------

    def get_daily_bars(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        adjust: str = "hfq",
    ) -> ProviderResult:
        return self._unavailable("daily_bars")

    def get_minute_bars(
        self,
        symbol: str,
        trade_date: str,
        freq: str = "1min",
    ) -> ProviderResult:
        return self._unavailable("minute_bars")

    def get_northbound_flow(self, trade_date: str) -> ProviderResult:
        return self._unavailable("northbound_flow")

    def get_dragon_tiger(self, trade_date: str) -> ProviderResult:
        return self._unavailable("dragon_tiger")

    def get_announcements(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
    ) -> ProviderResult:
        return self._unavailable("announcements")

    def get_trade_calendar(
        self,
        start_date: str,
        end_date: str,
        exchange: str = "SSE",
    ) -> ProviderResult:
        return self._unavailable("trade_calendar")

    def get_sector_stocks(self, sector: str) -> ProviderResult:
        return self._unavailable("sector_stocks")

    # -- tick 能力：StockDB MCP 后端 + 全路径降级 -------------------

    def get_tick_data(
        self,
        symbol: str,
        trade_date: str,
        *,
        count: int = 100,
        max_retries: int | None = None,
        request_timeout_seconds: float | None = None,
    ) -> ProviderResult:
        """历史/盘后逐笔快照。

        仅当载荷有效且 tick 日期落在 ``trade_date`` 当日时返回 DEGRADED；
        否则 MISSING_DATA/UNAVAILABLE 且 data=None（available=False）。

        盘中协调器应传 ``max_retries=0`` + 短 ``request_timeout_seconds``，
        避免默认 30s×4 重试拖死 60s 周期。
        """
        if not tick_backend_enabled():
            return self._unavailable(
                "tick_data",
                reason="StockDB MCP 与东财 tick 后端均未启用",
            )
        expected_day = self._parse_date(trade_date)
        today = datetime.now(_CST).date()
        mcp_result: ProviderResult | None = None
        mcp_short_circuited = (
            _stockdb_tick_enabled() and self._mcp_tick_short_circuit_active()
        )
        if expected_day != today and not _stockdb_tick_enabled():
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={
                    "provider": self.provider_name,
                    "backend": "eastmoney_details",
                    "method": "tick_data",
                    "symbol": symbol,
                    "historical_guard": True,
                },
                degrade_reason="目标日非今日（东财逐笔无历史）且 StockDB MCP tick 未启用",
            )
        if _stockdb_tick_enabled() and not mcp_short_circuited:
            try:
                provider = (
                    self._get_tick_mcp(request_timeout_seconds)
                    if request_timeout_seconds is not None
                    else self._get_mcp()
                )
                end_dt = self._as_end_dt(trade_date)
                result = provider.get_ticks(
                    str(symbol),
                    end_dt=end_dt,
                    count=int(count),
                    max_retries=max_retries,
                    request_timeout_seconds=request_timeout_seconds,
                )
                mcp_result = self._wrap_mcp_result(
                    result,
                    method="tick_data",
                    symbol=symbol,
                    expected_date=self._as_iso_date(trade_date),
                )
                if mcp_result.available:
                    self._record_mcp_tick_success()
                    return mcp_result
                if self._mcp_tick_result_is_timeout(mcp_result):
                    self._record_mcp_tick_failure(
                        mcp_result.error_message or mcp_result.degrade_reason
                    )
                else:
                    self._record_mcp_tick_success()
            except Exception as exc:  # noqa: BLE001 — 继续尝试兜底
                self._record_mcp_tick_failure(str(exc))
                logger.warning(
                    "itick MCP 降级 | symbol=%s trade_date=%s err=%s",
                    symbol,
                    trade_date,
                    exc,
                )
        if not _eastmoney_tick_enabled() or expected_day != today:
            if mcp_result is not None:
                return mcp_result
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={
                    "provider": self.provider_name,
                    "backend": _BACKEND,
                    "method": "tick_data",
                    "symbol": symbol,
                    "mcp_short_circuited": mcp_short_circuited,
                },
                degrade_reason=(
                    "东财逐笔未启用"
                    if not _eastmoney_tick_enabled()
                    else "目标日非今日，东财逐笔无历史能力"
                ),
            )
        try:
            from app.services.data.eastmoney_quote_client import (
                get_eastmoney_quote_client,
            )

            rows = get_eastmoney_quote_client().fetch_tick_details(
                symbol,
                trade_date=self._as_iso_date(trade_date),
                count=200,
                timeout=request_timeout_seconds,
            )
            eastmoney_result = ProviderResult(
                status=ProviderStatus.DEGRADED,
                data=rows,
                query_info={"backend": "eastmoney_details", "provider": "eastmoney"},
                degrade_reason="东财逐笔 fallback",
            )
            return self._wrap_mcp_result(
                eastmoney_result,
                method="tick_data",
                symbol=symbol,
                expected_date=self._as_iso_date(trade_date),
            )
        except Exception as exc:  # noqa: BLE001 — 门面必须吞掉一切后端异常
            logger.warning(
                "itick 东财逐笔降级 | symbol=%s trade_date=%s err=%s",
                symbol,
                trade_date,
                exc,
            )
            if mcp_result is not None and not mcp_short_circuited:
                return mcp_result
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={
                    "provider": self.provider_name,
                    "backend": "eastmoney_details",
                    "method": "tick_data",
                    "symbol": symbol,
                },
                degrade_reason=f"tick 后端异常已降级: {type(exc).__name__}",
                error_message=str(exc)[:300],
            )

    def get_last_tick(self, symbol: str, *, count: int = 1) -> ProviderResult:
        """最新 tick 快照；时间滞后超阈值则 MISSING_DATA，不进入实时主链。"""
        if not _stockdb_tick_enabled():
            return self._unavailable(
                "last_tick",
                reason="StockDB MCP tick 后端未启用，东财无 last_tick 能力",
            )
        try:
            provider = self._get_mcp()
            result = provider.get_last_tick(str(symbol), count=int(count))
            return self._wrap_mcp_result(
                result,
                method="last_tick",
                symbol=symbol,
                expected_date=None,
                max_calendar_lag_days=_MAX_LAST_TICK_CALENDAR_LAG_DAYS,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "itick.get_last_tick 降级 | symbol=%s err=%s",
                symbol,
                exc,
            )
            return self._fail_closed(
                method="last_tick",
                symbol=symbol,
                reason=f"last_tick 后端异常已降级: {type(exc).__name__}",
                error_message=str(exc)[:300],
            )

    def get_order_book_snapshot(
        self,
        symbol: str,
        trade_date: str,
    ) -> ProviderResult:
        """用集合竞价五档近似盘口快照；日期不匹配则清空 data 降级。"""
        if not _stockdb_tick_enabled():
            return self._unavailable(
                "order_book_snapshot",
                reason="StockDB MCP tick 后端未启用，东财无 order_book 能力",
            )
        try:
            provider = self._get_mcp()
            day = self._as_iso_date(trade_date)
            result = provider.get_call_auction(str(symbol), day, day)
            return self._wrap_mcp_result(
                result,
                method="order_book_snapshot",
                symbol=symbol,
                expected_date=day,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "itick.get_order_book_snapshot 降级 | symbol=%s trade_date=%s err=%s",
                symbol,
                trade_date,
                exc,
            )
            return self._fail_closed(
                method="order_book_snapshot",
                symbol=symbol,
                reason=f"order_book 后端异常已降级: {type(exc).__name__}",
                error_message=str(exc)[:300],
            )

    # ------------------------------------------------------------------

    def backend_status(self) -> str:
        """会话 manifest 用：只读配置，不发网络请求。"""
        if not tick_backend_enabled():
            return "unavailable"
        return "degraded"  # MCP tick 可用但非实时保证，不以 active 误导

    def _mcp_tick_short_circuit_active(self) -> bool:
        with self._mcp_tick_state_lock:
            if time.monotonic() >= self._mcp_tick_cooldown_until:
                return False
            return True

    def _record_mcp_tick_failure(self, reason: str | None) -> None:
        with self._mcp_tick_state_lock:
            self._mcp_tick_cooldown_until = max(
                self._mcp_tick_cooldown_until,
                time.monotonic() + _MCP_TICK_FAILURE_COOLDOWN_SECONDS,
            )
            self._mcp_tick_last_failure = str(reason or "MCP tick 超时")[:300]

    def _record_mcp_tick_success(self) -> None:
        with self._mcp_tick_state_lock:
            self._mcp_tick_cooldown_until = 0.0
            self._mcp_tick_last_failure = None

    @staticmethod
    def _mcp_tick_result_is_timeout(result: ProviderResult) -> bool:
        info = result.query_info or {}
        text = " ".join(
            str(value or "")
            for value in (
                result.error_message,
                result.degrade_reason,
                info.get("upstream_error"),
                info.get("last_upstream_error"),
                info.get("last_error_message"),
            )
        ).lower()
        return "timeout" in text or "timed out" in text or "超时" in text

    def _get_mcp(self) -> Any:
        if self._mcp is None:
            from app.services.data.stockdb_mcp_provider import get_stockdb_mcp_provider

            self._mcp = get_stockdb_mcp_provider()
        return self._mcp

    def _get_tick_mcp(self, request_timeout_seconds: float | None) -> Any:
        """盘中 tick 专用 provider：独立 client + failure_domain=tick。

        - 与 get_stockdb_mcp_provider() 单例隔离（timeout / session）；
        - 熔断与自适应 pacing 走 tick 失败域，不拖垮镜像 default 域；
        - tick 日预算独立计数（tick_daily_budget=2880，KD-5 分域），
          不占镜像 session 预算；最小串行间隔仍进程共享。
        """
        if self._tick_mcp is None:
            from app.services.data.stockdb_mcp_provider import (
                StockDBMcpClient,
                StockDBMcpProvider,
                _TICK_FAILURE_DOMAIN,
            )

            default_timeout = 4.0
            if request_timeout_seconds is not None:
                try:
                    default_timeout = max(0.5, float(request_timeout_seconds))
                except (TypeError, ValueError):
                    default_timeout = 4.0
            self._tick_mcp = StockDBMcpProvider(
                client=StockDBMcpClient(timeout=int(max(1, round(default_timeout)))),
                failure_domain=_TICK_FAILURE_DOMAIN,
            )
        return self._tick_mcp

    def _wrap_mcp_result(
        self,
        result: ProviderResult,
        *,
        method: str,
        symbol: str,
        expected_date: str | None = None,
        max_calendar_lag_days: int | None = None,
    ) -> ProviderResult:
        info = dict(result.query_info or {})
        info.update(
            {
                "provider": self.provider_name,
                "backend": info.get("backend") or _BACKEND,
                "method": method,
                "symbol": symbol,
            }
        )
        if result.status not in (ProviderStatus.OK, ProviderStatus.DEGRADED):
            return ProviderResult(
                status=result.status,
                data=None,
                query_info=info,
                degrade_reason=result.degrade_reason
                or result.error_message
                or f"tick 后端 {method} 不可用",
                error_message=result.error_message,
            )

        rows = self._coerce_rows(result.data)
        if not rows:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info=info,
                degrade_reason=f"tick 后端 {method} 无有效行",
            )

        # 逐行日期门禁：不可解析行直接丢弃；只保留通过新鲜度的行。
        dated_rows: list[tuple[date, dict[str, Any]]] = []
        dropped_unparseable = 0
        for row in rows:
            row_day = self._row_date(row)
            if row_day is None:
                dropped_unparseable += 1
                continue
            dated_rows.append((row_day, row))
        if not dated_rows:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={
                    **info,
                    "dropped_unparseable": dropped_unparseable,
                },
                degrade_reason=f"tick 后端 {method} 行缺少可解析时间",
            )

        latest_day = max(day for day, _ in dated_rows)
        info["data_asof_date"] = latest_day.isoformat()
        info["raw_row_count"] = len(rows)
        info["dropped_unparseable"] = dropped_unparseable

        if expected_date:
            exp = self._parse_date(expected_date)
            if exp is None:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    data=None,
                    query_info={**info, "expected_date": expected_date},
                    degrade_reason=f"tick 目标日期不可解析: {expected_date}",
                )
            kept = [row for day, row in dated_rows if day == exp]
            dropped_other_dates = len(dated_rows) - len(kept)
            info["expected_date"] = expected_date
            info["dropped_other_dates"] = dropped_other_dates
            if not kept:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    data=None,
                    query_info={**info, "freshness": "date_mismatch"},
                    degrade_reason=(
                        f"tick 无目标日行 expected={expected_date} "
                        f"latest={latest_day.isoformat()}"
                    ),
                )
            rows = kept
            info["data_asof_date"] = exp.isoformat()
            # 目标日=今日：额外做盘中秒级滞后门禁，防上午快照下午驱动下单。
            lag_reject = self._reject_intraday_lag(rows, expected_day=exp, info=info)
            if lag_reject is not None:
                return lag_reject
        elif max_calendar_lag_days is not None:
            today = datetime.now(_CST).date()
            lag = (today - latest_day).days
            info["calendar_lag_days"] = lag
            if lag < 0 or lag > int(max_calendar_lag_days):
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    data=None,
                    query_info={**info, "freshness": "stale"},
                    degrade_reason=(
                        f"tick 过期 asof={latest_day.isoformat()} "
                        f"lag_days={lag} max={max_calendar_lag_days}"
                    ),
                )
            # last_tick：只保留最终确认新鲜日期的行，剔除更旧混入行
            rows = [row for day, row in dated_rows if day == latest_day]
            info["dropped_other_dates"] = len(dated_rows) - len(rows)
        else:
            rows = [row for _, row in dated_rows]

        # 通过新鲜度后仍标 DEGRADED：源无实时 SLA，但 data 可被研究/显式消费
        try:
            frame = pd.DataFrame(rows)
        except Exception:  # noqa: BLE001
            frame = rows
        return ProviderResult(
            status=ProviderStatus.DEGRADED,
            data=frame,
            query_info={**info, "freshness": "ok", "row_count": len(rows)},
            degrade_reason=(
                result.degrade_reason
                or "stockdb_mcp tick 为在线快照/历史源，非盘中实时 SLA"
            ),
            error_message=result.error_message,
        )

    @staticmethod
    def _coerce_rows(data: Any) -> list[dict[str, Any]]:
        if isinstance(data, pd.DataFrame):
            if data.empty:
                return []
            return [dict(row) for row in data.to_dict(orient="records")]
        if isinstance(data, list):
            return [row for row in data if isinstance(row, dict)]
        if isinstance(data, dict):
            if data.get("error"):
                return []
            # 单行 dict
            if any(k in data for k in ("time", "date", "current", "volume")):
                return [data]
            for key in ("data", "rows", "items", "result"):
                inner = data.get(key)
                if isinstance(inner, list):
                    return [row for row in inner if isinstance(row, dict)]
        return []

    @classmethod
    def _latest_row_date(cls, rows: list[dict[str, Any]]) -> date | None:
        latest: date | None = None
        for row in rows:
            d = cls._row_date(row)
            if d is None:
                continue
            if latest is None or d > latest:
                latest = d
        return latest

    @classmethod
    def _reject_intraday_lag(
        cls,
        rows: list[dict[str, Any]],
        *,
        expected_day: date,
        info: dict[str, Any],
        max_lag_seconds: int = _MAX_INTRADAY_TICK_LAG_SECONDS,
    ) -> ProviderResult | None:
        """目标日为今日时，校验最新 tick 时刻相对 CST now 的滞后。

        返回 ProviderResult 表示拒绝；None 表示通过。
        非今日目标日不做秒级门禁（历史回放/日级研究允许）。
        """
        now = datetime.now(_CST)
        if expected_day != now.date():
            return None
        latest_ts: datetime | None = None
        for row in rows:
            ts = cls._row_datetime(row)
            if ts is None:
                continue
            if latest_ts is None or ts > latest_ts:
                latest_ts = ts
        if latest_ts is None:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={**info, "freshness": "intraday_lag", "lag_reason": "no_ts"},
                degrade_reason="tick 目标日为今日但无法解析行内时刻",
            )
        if latest_ts.tzinfo is None:
            latest_ts = latest_ts.replace(tzinfo=_CST)
        else:
            latest_ts = latest_ts.astimezone(_CST)
        lag_seconds = (now - latest_ts).total_seconds()
        info["latest_tick_ts"] = latest_ts.isoformat()
        info["intraday_lag_seconds"] = lag_seconds
        if lag_seconds < 0:
            # 未来时间戳视为契约异常
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={**info, "freshness": "intraday_lag"},
                degrade_reason=(
                    f"tick 时刻晚于当前 CST now={now.isoformat()} "
                    f"tick={latest_ts.isoformat()}"
                ),
            )
        if lag_seconds > float(max_lag_seconds):
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={**info, "freshness": "intraday_lag"},
                degrade_reason=(
                    f"tick 盘中滞后超限 lag_s={lag_seconds:.0f} "
                    f"max={max_lag_seconds} asof={latest_ts.isoformat()}"
                ),
            )
        return None

    @classmethod
    def _row_date(cls, row: dict[str, Any]) -> date | None:
        ts = cls._row_datetime(row)
        return ts.date() if ts is not None else None

    @classmethod
    def _row_datetime(cls, row: dict[str, Any]) -> datetime | None:
        for key in ("time", "date", "datetime", "ts"):
            if key in row and row[key] is not None:
                parsed = cls._parse_tick_datetime(row[key])
                if parsed is not None:
                    return parsed
        return None

    @classmethod
    def _parse_tick_timestamp(cls, value: Any) -> date | None:
        dt = cls._parse_tick_datetime(value)
        return dt.date() if dt is not None else None

    @classmethod
    def _parse_tick_datetime(cls, value: Any) -> datetime | None:
        """解析 tick 时刻为 naive/aware datetime（优先保留时分秒）。"""
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        if isinstance(value, date):
            return datetime(value.year, value.month, value.day)
        if isinstance(value, (int, float)):
            if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
                return None
            # MCP 常见：20260731152930.0 或 20260731
            try:
                text = str(int(value))
            except (TypeError, ValueError, OverflowError):
                return None
            return cls._parse_datetime_digits(text)
        text = str(value).strip()
        if not text:
            return None
        digits = "".join(ch for ch in text if ch.isdigit())
        if len(digits) >= 8:
            parsed = cls._parse_datetime_digits(digits)
            if parsed is not None:
                return parsed
        # ISO 形态
        normalized = text.replace("T", " ")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(normalized[:19], fmt)
            except ValueError:
                continue
        return None

    @staticmethod
    def _parse_datetime_digits(digits: str) -> datetime | None:
        if len(digits) < 8:
            return None
        try:
            year = int(digits[0:4])
            month = int(digits[4:6])
            day = int(digits[6:8])
            if len(digits) >= 14:
                hour = int(digits[8:10])
                minute = int(digits[10:12])
                second = int(digits[12:14])
                return datetime(year, month, day, hour, minute, second)
            if len(digits) >= 12:
                hour = int(digits[8:10])
                minute = int(digits[10:12])
                return datetime(year, month, day, hour, minute, 0)
            return datetime(year, month, day)
        except ValueError:
            return None

    @staticmethod
    def _parse_date(value: str | date | None) -> date | None:
        if value is None:
            return None
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        raw = str(value).strip()
        compact = "".join(ch for ch in raw if ch.isdigit())[:8]
        if len(compact) != 8:
            return None
        try:
            return date(int(compact[:4]), int(compact[4:6]), int(compact[6:8]))
        except ValueError:
            return None

    @staticmethod
    def _as_iso_date(trade_date: str) -> str:
        raw = str(trade_date or "").strip()
        compact = raw.replace("-", "")[:8]
        if len(compact) == 8 and compact.isdigit():
            return f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
        return raw[:10]

    @classmethod
    def _as_end_dt(cls, trade_date: str) -> str:
        return f"{cls._as_iso_date(trade_date)} 15:00:00"

    def _fail_closed(
        self,
        *,
        method: str,
        symbol: str,
        reason: str,
        error_message: str | None = None,
    ) -> ProviderResult:
        return ProviderResult(
            status=ProviderStatus.UNAVAILABLE,
            data=None,
            query_info={
                "provider": self.provider_name,
                "backend": _BACKEND,
                "method": method,
                "symbol": symbol,
            },
            degrade_reason=reason,
            error_message=error_message,
        )

    def _unavailable(
        self,
        method: str,
        *,
        reason: str | None = None,
    ) -> ProviderResult:
        return ProviderResult(
            status=ProviderStatus.UNAVAILABLE,
            data=None,
            query_info={
                "provider": self.provider_name,
                "backend": _BACKEND,
                "method": method,
            },
            degrade_reason=reason or f"iTick 门面方法 {method} 未接入真实后端",
        )
