"""利弗莫尔数据接入（plan §5）：限速/熔断/有界子进程、GM qfq 适配、
交易日历、独立输入快照缓存、股票整段 Sina 回退。

不读写 daily_bars、不复用共享日线 Redis key、不改 _ADJUST_MAP；
GM 显式 adjust=1（前复权，2026-11-17 实测契约）。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from contextlib import contextmanager

from sqlalchemy import select, text

from app.core.config import settings
from app.db.engine import SessionLocal, engine
from app.db.models import LivermoreMarketSnapshot
from app.domain.livermore.contracts import FIELD_CONTRACT_VERSION
from app.domain.livermore.windows import (
    DATA_DAY_CUTOFF,
    iso_week_monday,
    last_closed_trading_day,
)
from app.services import livermore_limits as L
from app.services.bridge_adapter import BridgeAdapter
from app.services.livermore_redis import get_client
from app.services.livermore_schedule import (
    _iso_week_sunday,
    _only_weekends_after,
    calendar_is_internally_continuous,
    next_due,
)

logger = logging.getLogger("app.livermore.data")

BJ_TZ = ZoneInfo("Asia/Shanghai")
PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)

# 本模块跨进程共享上游请求门控键（与 worker 执行锁、CAPS 短事务锁独立，R2-05）
_UPSTREAM_LOCK_K1 = 0x4C495645  # "LIVE"
_UPSTREAM_LOCK_K2 = 0x55505354  # "UPST"
SHARED_LAST_LAUNCH_KEY = "livermore:upstream:last_launch"


def now_bj() -> datetime:
    return datetime.now(BJ_TZ)


class UpstreamLimiter:
    """全模块跨进程上游请求统一串行与速率控制（含多进程 HTTP 入口、后台 worker、目录、主源、回退、子进程分页；R2-05）。"""

    def __init__(self, min_interval: float = L.UPSTREAM_MIN_INTERVAL) -> None:
        self._gate = threading.Lock()
        self._state_lock = threading.Lock()
        self._last = 0.0
        self._min = min_interval
        self._pg_retry_after = 0.0
        self.starts = 0
        self.min_launch_gap: float | None = None
        self._in_flight = 0
        self.max_in_flight = 0
        self._events: list[dict[str, Any]] = []

    def _acquire_shared_gate(self) -> Any:
        if time.monotonic() < self._pg_retry_after:
            return None
        uconn = None
        try:
            uconn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
            uconn.execute(text("SET lock_timeout = '30s'"))
            uconn.execute(
                text("SELECT pg_advisory_lock(:k1, :k2)"),
                {"k1": _UPSTREAM_LOCK_K1, "k2": _UPSTREAM_LOCK_K2},
            )
            return uconn
        except Exception:
            self._pg_retry_after = time.monotonic() + 2.0
            if uconn is not None:
                try:
                    uconn.close()
                except Exception:
                    pass
            return None

    @staticmethod
    def _release_shared_gate(uconn: Any) -> None:
        if uconn is None:
            return
        try:
            if not getattr(uconn, "closed", False) and not getattr(
                uconn, "invalidated", False
            ):
                uconn.execute(
                    text("SELECT pg_advisory_unlock(:k1, :k2)"),
                    {"k1": _UPSTREAM_LOCK_K1, "k2": _UPSTREAM_LOCK_K2},
                )
        except Exception:
            pass
        try:
            uconn.close()
        except Exception:
            pass

    @staticmethod
    def _pg_epoch(uconn: Any) -> float | None:
        if uconn is None:
            return None
        try:
            val = uconn.execute(
                text("SELECT EXTRACT(EPOCH FROM clock_timestamp())")
            ).scalar()
            return float(val) if val is not None else None
        except Exception:
            return None

    @staticmethod
    def _read_shared_last_launch() -> float | None:
        c = get_client()
        if c is None:
            return None
        try:
            raw = c.get(SHARED_LAST_LAUNCH_KEY)
            return float(raw) if raw else None
        except Exception:
            return None

    @staticmethod
    def _write_shared_last_launch(pg_ts: float | None) -> bool:
        if pg_ts is None:
            return False
        c = get_client()
        if c is None:
            return False
        try:
            c.set(SHARED_LAST_LAUNCH_KEY, f"{pg_ts:.6f}", ex=120)
            return True
        except Exception:
            return False

    def _record_launch(self, ts: float, channel: str) -> None:
        with self._state_lock:
            prev = self._last
            if prev > 0:
                gap = ts - prev
                if self.min_launch_gap is None or gap < self.min_launch_gap:
                    self.min_launch_gap = round(gap, 6)
            self._last = max(self._last, ts)
            self.starts += 1
            self._events.append({"mono": round(ts, 6), "channel": channel})
            if len(self._events) > 2000:
                self._events = self._events[-1000:]

    @contextmanager
    def slot(self, channel: str = "upstream"):
        """跨进程 + 进程内上游调用互斥（在途峰值 ≤ 1）与全局客户端启动间隔 ≥ min_interval。"""
        with self._gate:
            uconn = self._acquire_shared_gate()
            with self._state_lock:
                prev = self._last
                self._in_flight += 1
                if self._in_flight > self.max_in_flight:
                    self.max_in_flight = self._in_flight
            launch_mono = 0.0
            redis_ok = False
            try:
                pg_now = self._pg_epoch(uconn)
                shared_last = (
                    self._read_shared_last_launch() if pg_now is not None else None
                )
                wait_local = (
                    (self._min + 0.003 - (time.monotonic() - prev)) if prev > 0 else 0.0
                )
                wait_shared = (
                    (self._min + 0.003 - (pg_now - shared_last))
                    if (
                        pg_now is not None
                        and shared_last is not None
                        and shared_last > 0
                    )
                    else 0.0
                )
                wait = max(0.0, wait_local, wait_shared)
                if wait > 0:
                    time.sleep(wait)
                pg_launch = self._pg_epoch(uconn)
                redis_ok = self._write_shared_last_launch(pg_launch)
                launch_mono = time.monotonic()
                self._record_launch(launch_mono, channel)
                yield
            finally:
                if uconn is not None and launch_mono > 0 and not redis_ok:
                    rem = self._min + 0.003 - (time.monotonic() - launch_mono)
                    if rem > 0:
                        time.sleep(rem)
                with self._state_lock:
                    self._in_flight -= 1
                self._release_shared_gate(uconn)

    def wait(self, channel: str = "direct") -> float:
        """兼容单点调用：受同一互斥门控保护。"""
        t0 = time.monotonic()
        with self.slot(channel):
            return max(time.monotonic() - t0, 0.0)

    @contextmanager
    def child_session(self, channel: str = "child") -> Any:
        """子进程全周期持有跨进程互斥门控，防止多进程 HTTP/worker 与子进程内部分页并发冲突。"""
        with self._gate:
            uconn = self._acquire_shared_gate()
            with self._state_lock:
                last_mono = self._last
                self._in_flight += 1
                if self._in_flight > self.max_in_flight:
                    self.max_in_flight = self._in_flight
            pg_now = self._pg_epoch(uconn)
            shared_last = (
                self._read_shared_last_launch() if pg_now is not None else None
            )
            wait_local = (
                (self._min + 0.003 - (time.monotonic() - last_mono))
                if last_mono > 0
                else 0.0
            )
            wait_shared = (
                (self._min + 0.003 - (pg_now - shared_last))
                if (pg_now is not None and shared_last is not None and shared_last > 0)
                else 0.0
            )
            not_before_mono = time.monotonic() + max(0.0, wait_local, wait_shared)
            state: dict[str, Any] = {
                "last_mono": last_mono,
                "not_before_mono": not_before_mono,
                "channel": channel,
            }
            try:
                yield state
            finally:
                child_launches = state.get("launch_times") or []
                if child_launches:
                    for ts in child_launches:
                        self._record_launch(float(ts), channel)
                    last_c_mono = float(child_launches[-1])
                    pg_end = self._pg_epoch(uconn)
                    ago = max(0.0, time.monotonic() - last_c_mono)
                    redis_ok = self._write_shared_last_launch(
                        (pg_end - ago) if pg_end is not None else None
                    )
                    if uconn is not None and not redis_ok:
                        rem = self._min + 0.003 - (time.monotonic() - last_c_mono)
                        if rem > 0:
                            time.sleep(rem)
                elif state.get("killed"):
                    # 子进程超时被强杀且未输出 JSON 时保守记录一次活动并将当前时刻作为冷却起点
                    kill_mono = time.monotonic()
                    self._record_launch(
                        max(kill_mono, last_mono + self._min), f"{channel}:killed"
                    )
                    pg_end = self._pg_epoch(uconn)
                    redis_ok = self._write_shared_last_launch(pg_end)
                    if uconn is not None and not redis_ok:
                        time.sleep(self._min + 0.003)
                with self._state_lock:
                    if state.get("killed"):
                        self._last = max(self._last, time.monotonic())
                    self._in_flight -= 1
                self._release_shared_gate(uconn)

    def recent_events(self) -> list[dict[str, Any]]:
        with self._state_lock:
            return list(self._events)


class SourceBreaker:
    """同源连续网络/服务失败 5 次冷却 5 分钟；历史不足/未更新不计入。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fails: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}

    def allow(self, source: str) -> bool:
        with self._lock:
            return time.monotonic() >= self._cooldown_until.get(source, 0.0)

    def record_failure(self, source: str) -> None:
        with self._lock:
            self._fails[source] = self._fails.get(source, 0) + 1
            if self._fails[source] >= L.SOURCE_FAIL_THRESHOLD:
                self._cooldown_until[source] = (
                    time.monotonic() + L.SOURCE_COOLDOWN_SECONDS
                )
                self._fails[source] = 0

    def record_success(self, source: str) -> None:
        with self._lock:
            self._fails[source] = 0

    def state(self) -> dict:
        with self._lock:
            return {
                "consecutive_failures": dict(self._fails),
                "cooldown_until_monotonic": dict(self._cooldown_until),
            }


class ChildRunner:
    """短生命周期隔离子进程；总预算到期终止并回收进程组，全周期受 UpstreamLimiter 互斥保护。"""

    def __init__(self, limiter: UpstreamLimiter) -> None:
        self._limiter = limiter

    def run(self, spec: dict, budget: float) -> dict[str, Any]:
        channel = f"child:{spec.get('kind', 'unknown')}"
        with self._limiter.child_session(channel) as cstate:
            env = dict(os.environ)
            env["LIVERMORE_CHILD_MIN_INTERVAL"] = str(L.UPSTREAM_MIN_INTERVAL)
            env["LIVERMORE_CHILD_HTTP_TIMEOUT"] = str(L.SINA_HTTP_TIMEOUT)
            env["LIVERMORE_CHILD_LAST_MONO"] = str(cstate["last_mono"])
            env["LIVERMORE_CHILD_NOT_BEFORE_MONO"] = str(
                cstate.get("not_before_mono", 0.0)
            )
            env["PYTHONPATH"] = PROJECT_ROOT + os.pathsep + env.get("PYTHONPATH", "")
            started = time.monotonic()
            proc = subprocess.Popen(
                [sys.executable, "-m", "app.services.livermore_child"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=PROJECT_ROOT,
                env=env,
                start_new_session=True,
                text=True,
            )
            try:
                out, err = proc.communicate(json.dumps(spec), timeout=budget)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                out, err = proc.communicate()
                cstate["killed"] = True
                return {
                    "ok": False,
                    "error": "budget_exceeded",
                    "requests": 0,
                    "elapsed": time.monotonic() - started,
                    "killed": True,
                }
            elapsed = time.monotonic() - started
            try:
                payload = json.loads(out)
            except Exception:
                cstate["killed"] = True
                return {
                    "ok": False,
                    "error": f"child_output_invalid: {err[-300:]}",
                    "requests": 0,
                    "elapsed": elapsed,
                }
            cstate["launch_times"] = payload.get("launch_times") or []
            payload["elapsed"] = elapsed
            return payload


class GmAdapter:
    """新模块专用 GM bridge 适配：显式 adjust=1，单请求 10s，全周期受 UpstreamLimiter 互斥保护。"""

    def __init__(self, limiter: UpstreamLimiter, breaker: SourceBreaker) -> None:
        self._limiter = limiter
        self._breaker = breaker
        self._bridge = BridgeAdapter(
            settings.gmtrade_bridge_base_url,
            bearer_token=settings.gmtrade_bridge_bearer_token or None,
            account_id=settings.gmtrade_bridge_account_id or "default",
        )

    def history(self, symbol: str, start_date: str, end_date: str) -> dict[str, Any]:
        """返回 {status: ok/empty/error, bars, last_date, http_status, network_called}。"""
        if not self._breaker.allow("gm"):
            return {
                "status": "error",
                "reason": "cooldown",
                "bars": [],
                "network_called": False,
            }
        with self._limiter.slot("gm_history"):
            data = self._bridge.get_market_history(
                symbol=symbol,
                frequency="1d",
                start_time=f"{start_date} 00:00:00",
                end_time=f"{end_date} 23:59:59",
                adjust=1,
                df=False,
                timeout=L.BRIDGE_TIMEOUT,
            )
        if data is None:
            self._breaker.record_failure("gm")
            return {
                "status": "error",
                "reason": "bridge_error",
                "http_status": self._bridge.last_error_status_code,
                "bars": [],
                "network_called": True,
            }
        self._breaker.record_success("gm")
        items = data.get("items") or []
        bars = normalize_gm_bars(items)
        if not bars:
            return {"status": "empty", "bars": [], "network_called": True}
        return {
            "status": "ok",
            "bars": bars,
            "last_date": bars[-1]["trade_date"],
            "network_called": True,
        }

    def history_batch(
        self, symbols: list[str], start_date: str, end_date: str
    ) -> dict[str, Any]:
        """一次请求取多只证券同窗口日线（qh 实测 symbol 支持逗号分隔，逐条带 symbol）。

        返回 {status: ok/error, by_symbol: {symbol: bars}, network_called}。未出现在返回中的证券
        不写入 by_symbol，由调用方改走逐只路径，不当作“无行情”。
        """
        if not symbols:
            return {"status": "ok", "by_symbol": {}, "network_called": False}
        if not self._breaker.allow("gm"):
            return {
                "status": "error",
                "reason": "cooldown",
                "by_symbol": {},
                "network_called": False,
            }
        with self._limiter.slot("gm_history_batch"):
            data = self._bridge.get_market_history(
                symbol=",".join(symbols),
                frequency="1d",
                start_time=f"{start_date} 00:00:00",
                end_time=f"{end_date} 23:59:59",
                adjust=1,
                df=False,
                timeout=L.GM_BATCH_TIMEOUT,
            )
        if data is None:
            self._breaker.record_failure("gm")
            return {
                "status": "error",
                "reason": "bridge_error",
                "by_symbol": {},
                "network_called": True,
            }
        self._breaker.record_success("gm")
        wanted = set(symbols)
        grouped: dict[str, list[dict]] = {}
        for item in data.get("items") or []:
            sym = item.get("symbol")
            if sym in wanted:
                grouped.setdefault(sym, []).append(item)
        by_symbol = {}
        for sym, items in grouped.items():
            bars = normalize_gm_bars(items)
            if bars:
                by_symbol[sym] = bars
        return {"status": "ok", "by_symbol": by_symbol, "network_called": True}

    def trading_dates(self, start_date: str, end_date: str) -> list[str] | None:
        if not self._breaker.allow("gm"):
            return None
        with self._limiter.slot("gm_calendar"):
            data = self._bridge.get_trading_dates(
                exchange="SHSE",
                start_date=start_date,
                end_date=end_date,
                timeout=L.BRIDGE_TIMEOUT,
            )
        if data is None:
            self._breaker.record_failure("gm")
            return None
        self._breaker.record_success("gm")
        items = data.get("items") or []
        days = [str(i.get("value"))[:10] for i in items if i.get("value")]
        return sorted(days) if days else None

    def instrumentinfos(
        self, symbols: list[str], *, deadline: float | None = None
    ) -> dict[str, dict] | None:
        """精确批量查询（不用通配）；每批 ≤50，逐批受限速与总预算约束。"""
        out: dict[str, dict] = {}
        for i in range(0, len(symbols), 50):
            if deadline is not None and time.monotonic() >= deadline:
                return None
            batch = symbols[i : i + 50]
            if not self._breaker.allow("gm"):
                return None
            with self._limiter.slot("gm_info"):
                req_timeout = L.BRIDGE_TIMEOUT
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return None
                    req_timeout = max(1, min(L.BRIDGE_TIMEOUT, int(rem) + 1))
                data = self._bridge.get_instrumentinfos(
                    symbols=",".join(batch),
                    df=False,
                    timeout=req_timeout,
                )
            if data is None:
                self._breaker.record_failure("gm")
                return None
            self._breaker.record_success("gm")
            for item in data.get("items") or []:
                sym = item.get("symbol") or ""
                if sym:
                    out[sym] = item
        return out


def normalize_gm_bars(items: list[dict]) -> list[dict[str, Any]]:
    """eob 带时区解析后映射到 Asia/Shanghai 交易日；单位：元/股(份)/元。"""
    bars = []
    for item in items:
        eob = item.get("eob") or item.get("bob") or ""
        try:
            dt = datetime.fromisoformat(str(eob))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=BJ_TZ)
            trade_date = dt.astimezone(BJ_TZ).date().isoformat()
        except Exception:
            continue
        bars.append(
            {
                "trade_date": trade_date,
                "open": _num(item.get("open")),
                "high": _num(item.get("high")),
                "low": _num(item.get("low")),
                "close": _num(item.get("close")),
                "volume": _num(item.get("volume")),
                "amount": _num(item.get("amount")),
            }
        )
    bars.sort(key=lambda b: b["trade_date"])
    return bars


def _num(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


# 沪深市场连续休市上限（含春节/国庆长假与前后周末）：正常不超过 12 天，取 18 天作完整性防截断上界
MAX_CALENDAR_GAP_DAYS = 18


def calendar_covers_range(
    days: list[str] | None,
    start_date: str,
    end_date: str,
    *,
    max_gap_days: int = MAX_CALENDAR_GAP_DAYS,
) -> bool:
    """校验交易日列表真实覆盖自然日区间 [start_date, end_date]，不要求首尾自然日自身为交易日。"""
    if not days or start_date > end_date:
        return False
    try:
        sd = date.fromisoformat(start_date)
        ed = date.fromisoformat(end_date)
        in_range = sorted({d for d in days if start_date <= d <= end_date})
        if not in_range:
            return False
        first_d = date.fromisoformat(in_range[0])
        last_d = date.fromisoformat(in_range[-1])
        if (first_d - sd).days > max_gap_days:
            return False
        if (ed - last_d).days > max_gap_days:
            return False
        prev = first_d
        for ds in in_range[1:]:
            cur = date.fromisoformat(ds)
            if (cur - prev).days > max_gap_days:
                return False
            prev = cur
        return True
    except Exception:
        return False


def calendar_brackets_date(
    days: list[str] | None,
    target_date: date,
    *,
    max_gap_days: int = MAX_CALENDAR_GAP_DAYS,
) -> bool:
    """校验日历在 target_date 前后均有已确认交易日夹逼，防止上游截断把历史末日倒推成目标日 D。"""
    if not days:
        return False
    t_str = target_date.isoformat()
    try:
        sdays = sorted(set(days))
        before = [d for d in sdays if d <= t_str]
        after = [d for d in sdays if d >= t_str]
        if not before or not after:
            return False
        b_last = date.fromisoformat(before[-1])
        a_first = date.fromisoformat(after[0])
        return (
            (target_date - b_last).days <= max_gap_days
            and (a_first - target_date).days <= max_gap_days
            and (a_first - b_last).days <= max_gap_days
        )
    except Exception:
        return False


def can_prove_d_and_week_for_dates(
    days: list[str] | None,
    r_date: date,
    d_date: date,
    *,
    max_gap_days: int = MAX_CALENDAR_GAP_DAYS,
) -> bool:
    """核验已确认交易日序列足以证明：
    1) 序列内部连续无断洞（<= 18 天）；
    2) 历史起点覆盖 R-500 所在周首个交易日所需窗口；
    3) 目标日 D 本身属于已确认交易日；
    4) D 所在 ISO 周的周界已被证明（同周后续已有交易日，或 D 后该周仅剩周末，或已有下一周交易日）。
    """
    if not days or not calendar_is_internally_continuous(
        days, max_gap_days=max_gap_days
    ):
        return False
    try:
        sdays = sorted(set(days))
        sdays_set = set(sdays)
        req_left = iso_week_monday(r_date - timedelta(days=500))
        if (date.fromisoformat(sdays[0]) - req_left).days > max_gap_days:
            return False
        d_str = d_date.isoformat()
        if d_str not in sdays_set:
            return False
        d_iso = d_date.isocalendar()[:2]
        d_sunday = _iso_week_sunday(d_date)
        has_later_same_week = any(
            x > d_str and date.fromisoformat(x).isocalendar()[:2] == d_iso
            for x in sdays
        )
        if has_later_same_week:
            return True
        if _only_weekends_after(d_date, d_sunday):
            return True
        return sdays[-1] > d_sunday.isoformat()
    except Exception:
        return False


def can_prove_run_calendar(
    days: list[str] | None,
    now: datetime,
    *,
    max_gap_days: int = MAX_CALENDAR_GAP_DAYS,
) -> bool:
    """核验已确认交易日序列足以唯一定位手动运行时刻 now 对应的最近已收盘日 D 及其周界（不强求 R+40 远期日历，R2-04）。"""
    if not days or not calendar_is_internally_continuous(
        days, max_gap_days=max_gap_days
    ):
        return False
    try:
        sdays = sorted(set(days))
        sdays_set = set(sdays)
        now_b = now.astimezone(BJ_TZ)
        r_date = now_b.date()
        r_str = r_date.isoformat()
        if r_str in sdays_set:
            if now_b.time() < DATA_DAY_CUTOFF and not any(x < r_str for x in sdays):
                return False
        else:
            before = [x for x in sdays if x < r_str]
            after = [x for x in sdays if x > r_str]
            if not before or not after:
                return False
            if (r_date - date.fromisoformat(before[-1])).days > max_gap_days:
                return False
            if (date.fromisoformat(after[0]) - r_date).days > max_gap_days:
                return False
            if (
                date.fromisoformat(after[0]) - date.fromisoformat(before[-1])
            ).days > max_gap_days:
                return False
        d_str = last_closed_trading_day(now_b, sdays)
        if not d_str:
            return False
        return can_prove_d_and_week_for_dates(
            sdays, r_date, date.fromisoformat(d_str), max_gap_days=max_gap_days
        )
    except Exception:
        return False


class CalendarService:
    """交易日历：进程内/Redis 真实已确认序列缓存 + GM 回源 + Sina 子进程回退；
    绝不把请求末端冒充已确认末端，拒绝截断数据，不用周一至周五替代（R2-04）。
    """

    MASTER_KEY = "livermore:calendar:v3"

    def __init__(self, gm: GmAdapter, runner: ChildRunner | None = None) -> None:
        self._gm = gm
        self._runner = runner
        self._mem_lock = threading.Lock()
        self._mem: dict[str, Any] | None = None

    def _read_cached_days(self) -> list[str] | None:
        with self._mem_lock:
            payload = self._mem
        if payload and time.time() - float(payload.get("fetched_at") or 0) <= 7 * 86400:
            days = payload.get("days") or []
            if calendar_is_internally_continuous(days):
                return list(days)
        c = get_client()
        if c is not None:
            try:
                raw = c.get(self.MASTER_KEY)
                if raw:
                    payload = json.loads(raw)
                    if time.time() - float(payload.get("fetched_at") or 0) <= 7 * 86400:
                        days = sorted(set(payload.get("days") or []))
                        if calendar_is_internally_continuous(days):
                            with self._mem_lock:
                                self._mem = {
                                    "days": days,
                                    "fetched_at": payload.get("fetched_at"),
                                }
                            return days
            except Exception:
                pass
        return None

    def _store_cached_days(self, days: list[str]) -> None:
        sdays = sorted(set(days))
        if not calendar_is_internally_continuous(sdays):
            return
        payload = {"days": sdays, "fetched_at": time.time()}
        with self._mem_lock:
            self._mem = payload
        c = get_client()
        if c is not None:
            try:
                c.set(self.MASTER_KEY, json.dumps(payload), ex=7 * 86400)
            except Exception:
                pass

    def _fetch_and_satisfy(self, anchor_date: date, predicate) -> list[str] | None:
        cached = self._read_cached_days()
        if cached is not None and predicate(cached):
            return cached

        fetch_start = (anchor_date - timedelta(days=820)).isoformat()
        fetch_end = (anchor_date + timedelta(days=100)).isoformat()
        gm_raw = self._gm.trading_dates(fetch_start, fetch_end)
        if gm_raw:
            gm_days = sorted(
                {str(d)[:10] for d in gm_raw if d and len(str(d)[:10]) == 10}
            )
            if calendar_is_internally_continuous(gm_days):
                self._store_cached_days(gm_days)
                if predicate(gm_days):
                    return gm_days

        if self._runner is not None:
            sina = self._runner.run(
                {"kind": "trade_calendar_sina"}, budget=L.SINA_TOTAL_BUDGET
            )
            if sina.get("ok"):
                all_days = sorted(
                    {
                        str(d)[:10]
                        for d in (sina.get("data", {}).get("days") or [])
                        if d and len(str(d)[:10]) == 10
                    }
                )
                s_min = (anchor_date - timedelta(days=850)).isoformat()
                s_max = (anchor_date + timedelta(days=400)).isoformat()
                s_slice = [d for d in all_days if s_min <= d <= s_max]
                if calendar_is_internally_continuous(s_slice):
                    self._store_cached_days(s_slice)
                    if predicate(s_slice):
                        return s_slice
        return None

    def get_for_run(self, now: datetime) -> list[str] | None:
        """获取足以证明手动/即时运行 D 与周界的真实交易日序列。"""
        now_b = now.astimezone(BJ_TZ)
        return self._fetch_and_satisfy(
            now_b.date(), lambda d: can_prove_run_calendar(d, now_b)
        )

    def get_for_run_dates(self, r_date: date, d_date: date) -> list[str] | None:
        """获取足以证明已冻结 (r_date, d_date) 窗口与周界的真实交易日序列。"""
        return self._fetch_and_satisfy(
            r_date, lambda d: can_prove_d_and_week_for_dates(d, r_date, d_date)
        )

    def get_for_schedule(
        self, cycle: str, run_time: str, after: datetime
    ) -> list[str] | None:
        """获取足以证明 after 之后下一个有效周期目标日的真实交易日序列。"""
        after_b = after.astimezone(BJ_TZ)
        return self._fetch_and_satisfy(
            after_b.date(), lambda d: next_due(cycle, run_time, after_b, d) is not None
        )

    def get(self, start_date: str, end_date: str) -> list[str] | None:
        """严格区间获取：仅当真实返回的已确认交易日覆盖 [start_date, end_date] 时返回。"""
        anchor = date.fromisoformat(end_date)
        res = self._fetch_and_satisfy(
            anchor,
            lambda d: calendar_covers_range(d, start_date, end_date),
        )
        if res is None:
            return None
        return [d for d in res if start_date <= d <= end_date]

    def invalidate_memory(self) -> None:
        with self._mem_lock:
            self._mem = None

    def covers(self, days: list[str] | None, start_date: str, end_date: str) -> bool:
        return calendar_covers_range(days, start_date, end_date)


def snapshot_hash(identity: dict, bars: list[dict]) -> str:
    payload = json.dumps(
        {"identity": identity, "bars": bars}, sort_keys=True, ensure_ascii=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class MarketGateway:
    """主路径：新模块 PG 快照缓存 → GM qfq 完整区间；股票可整段 Sina 回退。"""

    FAIL_PREFIX = "livermore:fail:"

    def __init__(
        self,
        gm: GmAdapter,
        limiter: UpstreamLimiter,
        breaker: SourceBreaker,
        runner: ChildRunner,
    ) -> None:
        self._gm = gm
        self._limiter = limiter
        self._breaker = breaker
        self._runner = runner

    def fetch_daily(
        self,
        *,
        exchange: str,
        code: str,
        asset_type: str,
        r_date: str,
        d_date: str,
        window_start: str,
        force: bool = False,
        session_factory: Any = None,
        prefetched_bars: list[dict] | None = None,
    ) -> dict[str, Any]:
        """prefetched_bars：本轮批量预取已取到的 GM 整段日线；提供时不再单只请求 GM，
        仍走同一目标日校验、股票整段回退和快照保存。"""
        counters = {
            "entered_fetch": 0,
            "cache_hits": 0,
            "network_requests": 0,
            "not_updated": 0,
            "failures": 0,
            "fallback_used": 0,
            "cooldown_skips": 0,
            "prefetch_used": 0,
        }
        symbol = f"{exchange}.{code}"
        identity = {
            "exchange": exchange,
            "code": code,
            "provider": "gm",
            "adjust": 1,
            "window_start": window_start,
            "window_end": d_date,
            "r_date": r_date,
            "d_date": d_date,
            "field_contract_version": FIELD_CONTRACT_VERSION,
        }
        counters["entered_fetch"] = 1

        if not force:
            cached = self._cached_snapshot(identity)
            if cached is None and asset_type == "stock":
                # 股票可能整段来自 Sina 回退；同窗口/R/D 的 sina 快照同样可复用
                cached = self._cached_snapshot({**identity, "provider": "sina"})
            if cached is not None:
                counters["cache_hits"] = 1
                return {
                    "status": "ok",
                    "bars": cached["bars"],
                    "provider": cached["provider"],
                    "snapshot_id": cached["id"],
                    "input_hash": cached["content_hash"],
                    "counters": counters,
                    "from_cache": True,
                }
            fail_key = (
                self.FAIL_PREFIX
                + hashlib.sha256(
                    json.dumps(identity, sort_keys=True).encode()
                ).hexdigest()
            )
            c = get_client()
            if c is not None:
                try:
                    raw_fail = c.get(fail_key)
                    if raw_fail:
                        f_reason = "recent_fetch_failure"
                        f_detail = "最近一次取数失败，60 秒内不重复请求"
                        try:
                            parsed_fail = json.loads(raw_fail)
                            if isinstance(parsed_fail, dict):
                                f_reason = parsed_fail.get("reason") or f_reason
                                if parsed_fail.get("detail"):
                                    f_detail = (
                                        f"{parsed_fail['detail']}（60 秒内不重复请求）"
                                    )
                        except Exception:
                            pass
                        return {
                            "status": "unavailable",
                            "reason": f_reason,
                            "detail": f_detail,
                            "counters": counters,
                        }
                except Exception:
                    pass

        bars, provider, reason = None, "gm", None
        if prefetched_bars:
            counters["prefetch_used"] = 1
            gm_result = {
                "status": "ok",
                "bars": prefetched_bars,
                "network_called": False,
            }
        else:
            gm_result = self._gm.history(symbol, window_start, d_date)
        if gm_result.get("network_called"):
            counters["network_requests"] += 1
        if gm_result["status"] == "error":
            reason = gm_result.get("reason", "bridge_error")
            if reason == "cooldown":
                counters["cooldown_skips"] += 1
            else:
                counters["failures"] += 1
        elif gm_result["status"] == "empty":
            reason = "no_data"
        else:
            bars = gm_result["bars"]
            if bars[-1]["trade_date"] < d_date:
                counters["not_updated"] += 1
                reason = "not_updated"
                bars = None

        if bars is None and asset_type == "stock":
            # 整段 Sina qfq 回退；禁止跨源拼接；受独立熔断保护
            if not self._breaker.allow("sina"):
                counters["cooldown_skips"] += 1
                reason = reason or "cooldown"
            else:
                counters["fallback_used"] = 1
                sina = self._sina_fallback(exchange, code, window_start, d_date)
                counters["network_requests"] += max(
                    1 if sina.get("killed") else 0, sina.get("requests", 0)
                )
                if sina["ok"]:
                    sbars = normalize_sina_bars(sina["data"]["rows"])
                    if sbars and sbars[-1]["trade_date"] == d_date:
                        bars, provider, reason = sbars, "sina", None
                        self._breaker.record_success("sina")
                    else:
                        self._breaker.record_success("sina")
                        counters["not_updated"] += 1
                        reason = reason or "not_updated"
                        if not sbars:
                            reason = "no_data"
                else:
                    counters["failures"] += 1
                    self._breaker.record_failure("sina")
                    reason = reason or "fetch_failed"

        if bars is None:
            detail = {
                "not_updated": f"当日数据尚未更新（目标 {d_date}）",
                "no_data": "数据源无该证券行情",
                "bridge_error": "行情服务请求失败",
                "cooldown": "行情源连续失败冷却中",
                "fetch_failed": "取数失败",
            }.get(reason, "取数失败")
            if reason != "cooldown":
                self._set_fail_cache(identity, reason=reason, detail=detail)
            return {
                "status": "unavailable",
                "reason": reason,
                "detail": detail,
                "counters": counters,
            }

        snap_id, content_hash = self._save_snapshot(
            identity, bars, provider, session_factory=session_factory
        )
        return {
            "status": "ok",
            "bars": bars,
            "provider": provider,
            "snapshot_id": snap_id,
            "input_hash": content_hash,
            "counters": counters,
            "from_cache": False,
        }

    def _sina_fallback(
        self, exchange: str, code: str, window_start: str, d_date: str
    ) -> dict:
        prefix = "sh" if exchange == "SHSE" else "sz"
        spec = {
            "kind": "sina_daily",
            "symbol": prefix + code,
            "start_date": window_start.replace("-", ""),
            "end_date": d_date.replace("-", ""),
        }
        return self._runner.run(spec, budget=L.SINA_TOTAL_BUDGET)

    @staticmethod
    def identity_for(
        exchange: str, code: str, r_date: str, d_date: str, window_start: str
    ) -> dict[str, Any]:
        """与 fetch_daily 内部完全相同的缓存身份（provider=gm）。"""
        return {
            "exchange": exchange,
            "code": code,
            "provider": "gm",
            "adjust": 1,
            "window_start": window_start,
            "window_end": d_date,
            "r_date": r_date,
            "d_date": d_date,
            "field_contract_version": FIELD_CONTRACT_VERSION,
        }

    def has_recent_failure(self, identity: dict) -> bool:
        """60 秒失败短缓存是否命中；命中的成员不进入批量预取，交由 fetch_daily 返回原失败说明。"""
        c = get_client()
        if c is None:
            return False
        try:
            key = (
                self.FAIL_PREFIX
                + hashlib.sha256(
                    json.dumps(identity, sort_keys=True).encode()
                ).hexdigest()
            )
            return bool(c.exists(key))
        except Exception:
            return False

    def fresh_snapshot_index(self, wanted: list[dict]) -> dict[tuple[str, str], dict]:
        """批量查询已存在的有效成功快照元信息（不解压正文）。

        wanted 为 identity 列表（provider 取 gm；股票同时接受 sina 整段快照）。
        返回 {(exchange, code): {id, content_hash, provider}}，与 _cached_snapshot 同一匹配口径。
        """
        if not wanted:
            return {}
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=L.SUCCESS_CACHE_TTL)
        r_date = date.fromisoformat(wanted[0]["r_date"])
        d_date = date.fromisoformat(wanted[0]["d_date"])
        want_map = {(w["exchange"], w["code"]): w for w in wanted}
        codes = sorted({w["code"] for w in wanted})
        out: dict[tuple[str, str], dict] = {}
        with SessionLocal() as db:
            rows = db.execute(
                select(
                    LivermoreMarketSnapshot.id,
                    LivermoreMarketSnapshot.exchange,
                    LivermoreMarketSnapshot.code,
                    LivermoreMarketSnapshot.provider,
                    LivermoreMarketSnapshot.window_start,
                    LivermoreMarketSnapshot.content_hash,
                    LivermoreMarketSnapshot.fetched_at,
                )
                .where(
                    LivermoreMarketSnapshot.code.in_(codes),
                    LivermoreMarketSnapshot.adjust == 1,
                    LivermoreMarketSnapshot.window_end == d_date,
                    LivermoreMarketSnapshot.r_date == r_date,
                    LivermoreMarketSnapshot.d_date == d_date,
                    LivermoreMarketSnapshot.field_contract_version
                    == FIELD_CONTRACT_VERSION,
                    LivermoreMarketSnapshot.fetched_at >= cutoff,
                    LivermoreMarketSnapshot.bars_body.is_not(None),
                )
                .order_by(LivermoreMarketSnapshot.fetched_at.desc())
            ).all()
        for sid, ex, code, prov, ws, chash, _ in rows:
            w = want_map.get((ex, code))
            if w is None or ws.isoformat() != w["window_start"]:
                continue
            if prov != "gm" and not (prov == "sina" and w.get("asset_type") == "stock"):
                continue
            cur = out.get((ex, code))
            # 与 _cached_snapshot 一致：优先 gm，其次 sina；同源取最新
            if cur is None or (cur["provider"] != "gm" and prov == "gm"):
                out[(ex, code)] = {"id": sid, "content_hash": chash, "provider": prov}
        return out

    def _cached_snapshot(self, identity: dict) -> dict | None:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=L.SUCCESS_CACHE_TTL)
        with SessionLocal() as db:
            row = db.execute(
                select(LivermoreMarketSnapshot)
                .where(
                    LivermoreMarketSnapshot.exchange == identity["exchange"],
                    LivermoreMarketSnapshot.code == identity["code"],
                    LivermoreMarketSnapshot.provider == identity["provider"],
                    LivermoreMarketSnapshot.adjust == identity["adjust"],
                    LivermoreMarketSnapshot.window_start
                    == date.fromisoformat(identity["window_start"]),
                    LivermoreMarketSnapshot.window_end
                    == date.fromisoformat(identity["window_end"]),
                    LivermoreMarketSnapshot.r_date
                    == date.fromisoformat(identity["r_date"]),
                    LivermoreMarketSnapshot.d_date
                    == date.fromisoformat(identity["d_date"]),
                    LivermoreMarketSnapshot.field_contract_version
                    == identity["field_contract_version"],
                    LivermoreMarketSnapshot.fetched_at >= cutoff,
                )
                .order_by(LivermoreMarketSnapshot.fetched_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            if row is None or row.bars_body is None:
                return None
            try:
                bars = json.loads(gzip.decompress(row.bars_body).decode("utf-8"))
            except Exception:
                return None
            return {
                "id": row.id,
                "content_hash": row.content_hash,
                "bars": bars,
                "provider": row.provider,
            }

    def _save_snapshot(
        self,
        identity: dict,
        bars: list[dict],
        provider: str,
        *,
        session_factory: Any = None,
    ) -> tuple[int, str]:
        ident = {**identity, "provider": provider}
        content_hash = snapshot_hash(ident, bars)
        body = gzip.compress(json.dumps(bars, ensure_ascii=False).encode("utf-8"))
        ctx = session_factory() if session_factory is not None else SessionLocal()
        with ctx as db:
            existing = db.execute(
                select(LivermoreMarketSnapshot).where(
                    LivermoreMarketSnapshot.content_hash == content_hash
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.bars_body = body
                existing.bar_count = len(bars)
                existing.fetched_at = datetime.now(timezone.utc)
                db.commit()
                return existing.id, content_hash
            row = LivermoreMarketSnapshot(
                content_hash=content_hash,
                exchange=identity["exchange"],
                code=identity["code"],
                provider=provider,
                adjust=1,
                window_start=date.fromisoformat(identity["window_start"]),
                window_end=date.fromisoformat(identity["window_end"]),
                r_date=date.fromisoformat(identity["r_date"]),
                d_date=date.fromisoformat(identity["d_date"]),
                field_contract_version=FIELD_CONTRACT_VERSION,
                bars_body=body,
                bar_count=len(bars),
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return row.id, content_hash

    def _set_fail_cache(
        self, identity: dict, *, reason: str | None = None, detail: str | None = None
    ) -> None:
        c = get_client()
        if c is None:
            return
        try:
            key = (
                self.FAIL_PREFIX
                + hashlib.sha256(
                    json.dumps(identity, sort_keys=True).encode()
                ).hexdigest()
            )
            val = json.dumps({"reason": reason, "detail": detail}, ensure_ascii=False)
            c.set(key, val, ex=L.FAIL_CACHE_TTL)
        except Exception:
            pass


def normalize_sina_bars(rows: list[dict]) -> list[dict[str, Any]]:
    """stock_zh_a_daily qfq 整段归一化；volume 股、amount 元（若提供）。"""
    bars = []
    for r in rows:
        d = str(r.get("date"))[:10]
        if len(d) != 10:
            continue
        bars.append(
            {
                "trade_date": d,
                "open": _num(r.get("open")),
                "high": _num(r.get("high")),
                "low": _num(r.get("low")),
                "close": _num(r.get("close")),
                "volume": _num(r.get("volume")),
                "amount": _num(r.get("amount")),
            }
        )
    bars.sort(key=lambda b: b["trade_date"])
    return bars
