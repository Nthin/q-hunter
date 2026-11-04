"""Tick / L2 数据 provider 门面（StockDB MCP 退役后的纯东财后端）。

历史接口名保留为 ``ITickProvider`` / ``provider_name=itick``，避免会话
``provider_manifest`` 与策略依赖声明大面积改名。

当前后端（2026-08-20 起）：Eastmoney 直连（push2test/push2delay 的
``stock/details/get`` 逐笔明细）。约束：
- 失败一律返回 ProviderResult，**永不抛异常**到调用方；
- 受 ``eastmoney_fallback_enabled`` / ``eastmoney_tick_enabled`` 开关约束；
- 东财逐笔仅支持当日，目标日非今日一律 MISSING_DATA（无历史能力）；
- 成功结果必须通过时间新鲜度校验，陈旧数据清空 data 并返回
  MISSING_DATA（``available=False``），不得以 DEGRADED 冒充可消费。
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.config import settings
from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.itick")

_BACKEND = "eastmoney_details"
_CST = ZoneInfo("Asia/Shanghai")
# 目标日=当日时，最新 tick 相对 CST now 的最大可接受滞后（秒）。
# 用户接受定期批量延迟，但不允许上午 tick 下午仍驱动 OPEN/ADD。
_MAX_INTRADAY_TICK_LAG_SECONDS = 15 * 60


def tick_backend_enabled() -> bool:
    """东财 tick 后端开关。"""
    return bool(settings.eastmoney_fallback_enabled and settings.eastmoney_tick_enabled)


class ITickProvider:
    """Tick 数据门面：东财逐笔后端，失败/陈旧一律降级且 available=False。"""

    provider_name = "itick"

    def __init__(self, mcp_provider: Any | None = None) -> None:
        # 参数保留以兼容旧注入点；MCP 后端已退役，忽略该依赖。
        self._mcp = None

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

    def get_last_tick(self, symbol: str, *, count: int = 1) -> ProviderResult:
        """已退役（原 StockDB MCP 能力）；东财无 last_tick 通道。"""
        return self._unavailable(
            "last_tick",
            reason="StockDB MCP tick 后端已退役（2026-08-20），东财无 last_tick 能力",
        )

    def get_order_book_snapshot(
        self,
        symbol: str,
        trade_date: str,
    ) -> ProviderResult:
        """已退役（原 StockDB MCP 集合竞价近似）；无替代后端。"""
        return self._unavailable(
            "order_book_snapshot",
            reason="StockDB MCP tick 后端已退役（2026-08-20），无 order_book 后端",
        )

    # -- tick 能力：东财逐笔后端 + 全路径降级 -------------------

    def get_tick_data(
        self,
        symbol: str,
        trade_date: str,
        *,
        count: int = 100,
        max_retries: int | None = None,
        request_timeout_seconds: float | None = None,
    ) -> ProviderResult:
        """当日逐笔明细（东财）。

        仅当载荷有效且 tick 日期落在 ``trade_date`` 当日时返回 DEGRADED；
        否则 MISSING_DATA/UNAVAILABLE 且 data=None（available=False）。

        盘中协调器应传 ``max_retries=0`` + 短 ``request_timeout_seconds``，
        避免默认重试拖死 60s 周期。
        """
        if not tick_backend_enabled():
            return self._unavailable(
                "tick_data",
                reason="东财 tick 后端未启用（eastmoney_fallback/eastmoney_tick）",
            )
        expected_day = self._parse_date(trade_date)
        today = datetime.now(_CST).date()
        if expected_day != today:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={
                    "provider": self.provider_name,
                    "backend": _BACKEND,
                    "method": "tick_data",
                    "symbol": symbol,
                    "historical_guard": True,
                    "http_requests": 0,
                    "upstream_error_type": "historical_unavailable",
                },
                degrade_reason="东财逐笔无历史能力，目标日非今日",
            )
        request_info: dict[str, Any] = {"http_requests": 0, "failure_domain": "tick"}
        try:
            from app.services.data.eastmoney_quote_client import (
                get_eastmoney_quote_client,
            )

            rows = get_eastmoney_quote_client().fetch_tick_details(
                symbol,
                trade_date=self._as_iso_date(trade_date),
                count=200,
                timeout=request_timeout_seconds,
                request_info=request_info,
            )
            eastmoney_result = ProviderResult(
                status=ProviderStatus.DEGRADED,
                data=rows,
                query_info={
                    **request_info,
                    "backend": _BACKEND,
                    "provider": "eastmoney",
                },
                degrade_reason="东财逐笔为在线快照源，非盘中实时 SLA",
            )
            return self._wrap_result(
                eastmoney_result,
                method="tick_data",
                symbol=symbol,
                expected_date=self._as_iso_date(trade_date),
            )
        except Exception as exc:  # noqa: BLE001 — 门面保留结构化原因后降级
            error_type = getattr(exc, "reason", None) or type(exc).__name__
            request_info.update(
                upstream_error_type=error_type,
                upstream_error=str(exc)[:300],
                circuit_open=error_type == "breaker_open",
            )
            retry_after = getattr(exc, "retry_after_seconds", None)
            if retry_after is not None:
                request_info["retry_after_seconds"] = retry_after
            logger.warning(
                "itick 东财逐笔降级 | symbol=%s trade_date=%s err=%s",
                symbol,
                trade_date,
                exc,
            )
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                data=None,
                query_info={
                    "provider": self.provider_name,
                    "backend": _BACKEND,
                    "method": "tick_data",
                    "symbol": symbol,
                    **request_info,
                },
                degrade_reason=f"tick 后端异常已降级: {error_type}",
                error_message=str(exc)[:300],
            )

    # ------------------------------------------------------------------

    def backend_status(self) -> str:
        """会话 manifest 的能力启用标签：只读配置，不发网络请求。

        ``active`` 只表示东财 tick 能力已启用，不代表当前上游健康或实时
        SLA；实际数据质量仍由请求级状态、新鲜度及完成周期诊断表达。
        """
        if not tick_backend_enabled():
            return "unavailable"
        return "active"

    def _wrap_result(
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
            degrade_reason=result.degrade_reason,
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
                "http_requests": 0,
                "upstream_error_type": "capability_unavailable",
            },
            degrade_reason=reason or f"iTick 门面方法 {method} 未接入真实后端",
        )
