"""BaoStock 分钟线数据 provider。

提供 5 分钟线历史数据，用于 dev_vwap / tail_volume_ratio 等因子计算。
查询链路：TimescaleDB minute_bars → 掘金 → BaoStock API → 写回 minute_bars。
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import text

from app.services import daily_perf_probe as perf
from app.services.data.provider_base import ProviderResult, ProviderStatus

logger = logging.getLogger("data.baostock")
_gm_provider_instance = None

# SDK 把登录与查询使用的 socket/user_id 存在模块全局；个股资料也使用同一 SDK。
BAOSTOCK_SDK_LOCK = threading.Lock()
_CONNECT_SECONDS = 3.0
_IO_SECONDS = 5.0
_REQUEST_SECONDS = 8.0
_COOLDOWN_SECONDS = 30.0


class _DeadlineSocket(socket.socket):
    """只限制分钟线的 BaoStock 连接，包含登录、查询和后续页。"""

    def __init__(self, deadline):
        super().__init__(socket.AF_INET, socket.SOCK_STREAM)
        self.deadline = deadline
        self.failure = None

    def _call(self, limit, operation, *args):
        try:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("BaoStock 请求已到期限")
            self.settimeout(min(limit, remaining))
            return operation(*args)
        except OSError as exc:
            self.failure = exc  # SDK 会吞掉 socket 异常，调用者在分页后仍能识别。
            raise

    def connect(self, address):
        return self._call(_CONNECT_SECONDS, super().connect, address)

    def send(self, data, flags=0):
        self._call(_IO_SECONDS, super().sendall, data, flags)
        return len(data)

    def recv(self, size, flags=0):
        data = self._call(_IO_SECONDS, super().recv, size, flags)
        if not data:
            self.failure = ConnectionError("BaoStock 对端关闭连接")
            raise self.failure  # 否则 SDK 等结束标记，会在 EOF 上反复 recv。
        return data


class _BaoStockFailure(RuntimeError):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


class _MinuteSession:
    def __init__(self):
        self.connection = None
        self.cooldown_until = 0.0

    @staticmethod
    def _check_transport(connection, timing):
        if connection.failure is not None:
            reason = (
                "transport_timeout"
                if isinstance(connection.failure, TimeoutError)
                else "transport_error"
            )
            timing["outcome"] = reason
            raise _BaoStockFailure(
                reason, str(connection.failure)
            ) from connection.failure

    def _login(self, bs, sdk, constants, deadline):
        connection = self.connection = _DeadlineSocket(deadline)
        original_connect = sdk.SocketUtil.connect

        def connect(_):
            connection.connect(
                (constants.BAOSTOCK_SERVER_IP, constants.BAOSTOCK_SERVER_PORT)
            )
            sdk.context.default_socket = connection

        # 仅在 SDK login 的连接创建点替换，退出时恢复原方法；不修改全局 socket 默认值。
        sdk.SocketUtil.connect = connect
        try:
            with perf.timed_call("minute_bars_baostock_login") as timing:
                try:
                    result = bs.login()
                except OSError:
                    self._check_transport(connection, timing)
                    raise
                self._check_transport(connection, timing)
                if result.error_code != "0":
                    timing["outcome"] = "login_failed"
                    raise _BaoStockFailure(
                        "login_failed", f"{result.error_code} {result.error_msg}"
                    )
                timing["outcome"] = "ok"
        finally:
            sdk.SocketUtil.connect = original_connect

    def fetch(self, code, trade_date, freq):
        started = time.monotonic()
        with perf.timed_call("minute_bars_baostock_lock_wait") as timing:
            acquired = BAOSTOCK_SDK_LOCK.acquire(timeout=_CONNECT_SECONDS)
            timing["outcome"] = "acquired" if acquired else "sdk_busy"
        if not acquired:
            raise _BaoStockFailure("sdk_busy", "BaoStock SDK 正忙，跳过本次兜底")
        try:
            if time.monotonic() < self.cooldown_until:
                raise _BaoStockFailure("cooldown", "BaoStock 连接处于短冷却")
            import baostock as bs
            from baostock.common import contants as constants
            from baostock.util import socketutil as sdk

            sdk_state = vars(sdk.context)
            saved = {
                key: sdk_state[key]
                for key in ("default_socket", "user_id")
                if key in sdk_state
            }
            deadline = started + _REQUEST_SECONDS
            try:
                if self.connection is None:
                    self._login(bs, sdk, constants, deadline)
                else:
                    self.connection.deadline = deadline
                    sdk_state.update(
                        default_socket=self.connection, user_id="anonymous"
                    )
                with perf.timed_call("minute_bars_baostock") as timing:
                    result = bs.query_history_k_data_plus(
                        code,
                        "date,time,code,open,high,low,close,volume,amount",
                        start_date=trade_date,
                        end_date=trade_date,
                        frequency=freq,
                        adjustflag="2",
                    )
                    rows = []
                    while result.error_code == "0" and result.next():
                        rows.append(result.get_row_data())
                    self._check_transport(self.connection, timing)
                    if result.error_code != "0":
                        reason = (
                            "transport_error"
                            if result.error_code.startswith("10002")
                            or result.error_code == constants.BSERR_NO_LOGIN
                            else "query_failed"
                        )
                        timing["outcome"] = reason
                        raise _BaoStockFailure(
                            reason, f"{result.error_code} {result.error_msg}"
                        )
                    timing["outcome"] = "ok" if rows else "missing_data"
                    return rows, result.fields
            except Exception as exc:
                if (
                    not isinstance(exc, _BaoStockFailure)
                    or exc.reason != "query_failed"
                ):
                    if self.connection is not None:
                        self.connection.close()
                        self.connection = None
                    self.cooldown_until = time.monotonic() + _COOLDOWN_SECONDS
                    logger.warning("BaoStock 分钟线兜底连接失败: %s", exc)
                if not isinstance(exc, _BaoStockFailure):
                    raise _BaoStockFailure("sdk_error", str(exc)) from exc
                raise
            finally:
                for key in ("default_socket", "user_id"):
                    if key in saved:
                        sdk_state[key] = saved[key]
                    else:
                        sdk_state.pop(key, None)
        finally:
            BAOSTOCK_SDK_LOCK.release()


_minute_session = _MinuteSession()


def _get_gm_provider():
    global _gm_provider_instance
    if _gm_provider_instance is None:
        from app.services.data.gm_provider import GmProvider

        _gm_provider_instance = GmProvider()
    return _gm_provider_instance


_CST = ZoneInfo("Asia/Shanghai")


def _result_source(result: ProviderResult | None) -> str:
    """把 ProviderResult 归一成日级埋点的 outcome 标签。"""
    if result is None:
        return "exception"
    source = str((result.query_info or {}).get("source") or "").strip()
    status = str(getattr(result.status, "value", result.status))
    if result.available:
        return source or status
    return f"{status}:{source}" if source else status


class BaostockProvider:
    """BaoStock 5 分钟线 provider，带 TimescaleDB 持久缓存。"""

    provider_name = "baostock"

    @staticmethod
    def _to_bs_code(symbol: str) -> str:
        """将 6 位代码转为 BaoStock 格式 (sh.600000 / sz.000001)。"""
        code = str(symbol).strip().zfill(6)
        if code.startswith("6"):
            return f"sh.{code}"
        return f"sz.{code}"

    @staticmethod
    def _parse_bar_time(value: object, trade_date: str) -> datetime:
        if isinstance(value, pd.Timestamp):
            dt = value.to_pydatetime()
            if dt.tzinfo is not None:
                return dt.astimezone(_CST).replace(tzinfo=None)
            return dt
        if isinstance(value, datetime):
            if value.tzinfo is not None:
                return value.astimezone(_CST).replace(tzinfo=None)
            return value
        raw = str(value or "").strip()
        if raw.isdigit() and len(raw) >= 14:
            raw = raw[:14]
            return datetime.strptime(raw, "%Y%m%d%H%M%S")
        if "-" in raw and len(raw) >= 16:
            normalized = raw.replace("T", " ")
            if len(normalized) == 16:
                normalized += ":00"
            return datetime.fromisoformat(normalized)
        hhmm = raw[:5] if ":" in raw else "00:00"
        return datetime.fromisoformat(f"{trade_date} {hhmm}:00")

    @staticmethod
    def _to_storage_bar_time(value: object, trade_date: str) -> datetime | None:
        if value is None or pd.isna(value):
            return None
        if isinstance(value, str):
            dt = BaostockProvider._parse_bar_time(value, trade_date)
        elif isinstance(value, pd.Timestamp):
            parsed_dt = value.to_pydatetime()
            if not isinstance(parsed_dt, datetime):
                return None
            dt = parsed_dt
        elif isinstance(value, datetime):
            dt = value
        else:
            parsed = pd.Timestamp(str(value))
            if pd.isna(parsed):
                return None
            parsed_dt = parsed.to_pydatetime()
            if not isinstance(parsed_dt, datetime):
                return None
            dt = parsed_dt
        if dt.tzinfo is None:
            return dt.replace(tzinfo=_CST)
        return dt.astimezone(_CST)

    def _normalize_df(
        self, df: pd.DataFrame, trade_date: str, symbol: str
    ) -> pd.DataFrame:
        normalized = df.copy()
        for col in ["open", "high", "low", "close", "volume", "amount"]:
            if col in normalized.columns:
                normalized[col] = pd.to_numeric(normalized[col], errors="coerce")
        if "time" in normalized.columns:
            normalized["time"] = [
                self._parse_bar_time(v, trade_date) for v in normalized["time"]
            ]
        elif "bar_time" in normalized.columns:
            normalized["time"] = [
                self._parse_bar_time(v, trade_date) for v in normalized["bar_time"]
            ]
        else:
            normalized["time"] = pd.NaT
        normalized["date"] = trade_date
        normalized["code"] = self._to_bs_code(symbol)
        normalized = normalized.sort_values("time").reset_index(drop=True)
        return normalized

    def _read_cache(
        self, symbol: str, trade_date: str, freq: str
    ) -> pd.DataFrame | None:
        """从 minute_bars 读取缓存的分钟线。"""
        try:
            from app.db.engine import SessionLocal

            db = SessionLocal()
            try:
                rows = (
                    db.execute(
                        text(
                            """
                        SELECT
                            trade_date AS date,
                            (bar_time AT TIME ZONE 'Asia/Shanghai') AS time,
                            open,
                            high,
                            low,
                            close,
                            volume,
                            amount
                        FROM minute_bars
                        WHERE symbol = :symbol
                          AND trade_date = :trade_date
                          AND freq = :freq
                        ORDER BY bar_time
                        """
                        ),
                        {"symbol": symbol, "trade_date": trade_date, "freq": freq},
                    )
                    .mappings()
                    .all()
                )
                if not rows:
                    return None
                return self._normalize_df(pd.DataFrame(rows), trade_date, symbol)
            finally:
                db.close()
        except Exception:
            logger.debug("分钟线缓存读取失败", exc_info=True)
            return None

    def _write_cache(
        self, symbol: str, trade_date: str, freq: str, df: pd.DataFrame
    ) -> None:
        """将分钟线写入 minute_bars。"""
        try:
            from app.db.engine import SessionLocal

            normalized = self._normalize_df(df, trade_date, symbol)
            if normalized.empty:
                return

            payload = []
            for _, row in normalized.iterrows():
                bar_time = row.get("time")
                storage_bar_time = self._to_storage_bar_time(bar_time, trade_date)
                if storage_bar_time is None:
                    continue
                payload.append(
                    {
                        "symbol": symbol,
                        "trade_date": trade_date,
                        "bar_time": storage_bar_time,
                        "freq": freq,
                        "open": None
                        if pd.isna(row.get("open"))
                        else float(row.get("open")),
                        "high": None
                        if pd.isna(row.get("high"))
                        else float(row.get("high")),
                        "low": None
                        if pd.isna(row.get("low"))
                        else float(row.get("low")),
                        "close": None
                        if pd.isna(row.get("close"))
                        else float(row.get("close")),
                        "volume": None
                        if pd.isna(row.get("volume"))
                        else int(float(row.get("volume"))),
                        "amount": None
                        if pd.isna(row.get("amount"))
                        else float(row.get("amount")),
                    }
                )
            if not payload:
                return

            db = SessionLocal()
            try:
                db.execute(
                    text(
                        """
                        INSERT INTO minute_bars (
                            symbol,
                            trade_date,
                            bar_time,
                            freq,
                            open,
                            high,
                            low,
                            close,
                            volume,
                            amount,
                            cached_at
                        ) VALUES (
                            :symbol,
                            :trade_date,
                            :bar_time,
                            :freq,
                            :open,
                            :high,
                            :low,
                            :close,
                            :volume,
                            :amount,
                            CURRENT_TIMESTAMP
                        )
                        ON CONFLICT (symbol, bar_time, freq) DO UPDATE SET
                            trade_date = EXCLUDED.trade_date,
                            open = EXCLUDED.open,
                            high = EXCLUDED.high,
                            low = EXCLUDED.low,
                            close = EXCLUDED.close,
                            volume = EXCLUDED.volume,
                            amount = EXCLUDED.amount,
                            cached_at = NOW()
                        """
                    ),
                    payload,
                )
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
        """获取历史分钟线数据（外层只负责日级 worker 耗时埋点）。"""
        started = time.perf_counter()
        result: ProviderResult | None = None
        try:
            result = self._get_minute_bars_impl(symbol, trade_date, freq=freq)
            return result
        finally:
            perf.observe_call(
                "minute_bars",
                time.perf_counter() - started,
                _result_source(result),
            )

    def _get_minute_bars_impl(
        self,
        symbol: str,
        trade_date: str,
        freq: str = "5",
    ) -> ProviderResult:
        """获取历史分钟线数据（默认 5 分钟线）。"""
        code6 = str(symbol).strip().zfill(6)
        query_info = {
            "provider": self.provider_name,
            "symbol": code6,
            "trade_date": trade_date,
            "freq": freq,
        }

        with perf.timed_call("minute_bars_read_cache"):
            cached_df = self._read_cache(code6, trade_date, freq)
        if cached_df is not None and not cached_df.empty:
            return ProviderResult(
                status=ProviderStatus.OK,
                data=cached_df,
                query_info={**query_info, "source": "minute_bars"},
            )

        # GM 前置：优先通过掘金 bridge 获取分钟线
        try:
            gm = _get_gm_provider()
            with perf.timed_call("minute_bars_gm"):
                gm_result = gm.get_minute_bars(code6, trade_date, freq=freq)
            if (
                gm_result.available
                and gm_result.data is not None
                and not gm_result.data.empty
            ):
                self._write_cache(code6, trade_date, freq, gm_result.data)
                return ProviderResult(
                    status=ProviderStatus.OK,
                    data=gm_result.data,
                    query_info={
                        **query_info,
                        "source": "gm_provider",
                        "rows": len(gm_result.data),
                    },
                )
        except Exception as exc:
            logger.debug(
                "get_minute_bars GM 前置失败，降级 BaoStock | symbol=%s err=%s",
                code6,
                exc,
            )

        try:
            rows, fields = _minute_session.fetch(
                self._to_bs_code(code6), trade_date, freq
            )
            if not rows:
                return ProviderResult(
                    status=ProviderStatus.MISSING_DATA,
                    query_info=query_info,
                    degrade_reason=f"BaoStock 返回空数据: {code6} {trade_date}",
                )

            df = pd.DataFrame(rows, columns=fields)
            df = self._normalize_df(df, trade_date, code6)
            self._write_cache(code6, trade_date, freq, df)

            return ProviderResult(
                status=ProviderStatus.OK,
                data=df,
                query_info={**query_info, "source": "baostock_api", "rows": len(df)},
            )
        except _BaoStockFailure as exc:
            if exc.reason in ("cooldown", "sdk_busy"):
                perf.incr(f"minute_bars_baostock_{exc.reason}")
                return ProviderResult(
                    status=ProviderStatus.UNAVAILABLE,
                    query_info={**query_info, "source": exc.reason},
                    degrade_reason=str(exc),
                )
            perf.incr(f"minute_bars_baostock_{exc.reason}")
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info={**query_info, "source": exc.reason},
                error_message=f"BaoStock 调用失败: {exc}",
            )
        except Exception as e:
            return ProviderResult(
                status=ProviderStatus.ERROR,
                query_info=query_info,
                error_message=f"BaoStock 调用异常: {e}",
            )

    def predownload_minute_bars(
        self, symbols: list[str], trade_date: str, freq: str = "5"
    ) -> None:
        """预下载当日候选池分钟线，写入 minute_bars。"""
        for symbol in symbols:
            try:
                self.get_minute_bars(symbol, trade_date, freq=freq)
            except Exception:
                logger.debug(
                    "分钟线预下载失败 | symbol=%s trade_date=%s",
                    symbol,
                    trade_date,
                    exc_info=True,
                )
