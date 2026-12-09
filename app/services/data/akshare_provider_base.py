"""AkShare provider 共享基础设施。

抽离自原 ``akshare_provider.py``：

* ``_ApiCircuitBreaker`` 与模块级熔断器（北向今日排行 / 龙虎榜 / Eastmoney 数据中心）；
* ``_get_gm_provider`` 延迟单例；
* ``_ProviderCache`` —— facade 内 4 个 sub-provider 共享的内存 + 磁盘缓存容器；
* ``BaseAkshareProvider`` —— 提供缓存 / 重试 / 超时 / HTTP / symbol 转换 / DataFrame helper 等共享方法。

各 sub-provider（bars / market_flow / security_master / sector）继承 ``BaseAkshareProvider``，
通过同一份 ``_ProviderCache`` 实例共享缓存语义，与拆分前的 ``AkshareProvider`` 单实例行为一致。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from app.services import daily_perf_probe as perf
from app.services.data.provider_base import ProviderResult
from app.services.data.rate_limiter import rate_limited

logger = logging.getLogger("data.akshare")

# 确定性异常短路表（2026-08-13 symbol_supplement 事故后）：
# 接口签名/返回结构漂移（TypeError/KeyError/ValueError）对 N 标的逐票调用会放大成
# N×3×2s 的空耗（4635 次注定失败 × 重试 ≈ 1550s，且抢占全进程共享的 5 QPS 令牌桶）。
# 当日首次确定性失败即短路该接口剩余调用，fail-fast 不再消耗令牌桶额度。
# 网络临时错误（ConnectionError/TimeoutError 等）仍走重试路径。
_DETERMINISTIC_FAILURES_LOCK = threading.Lock()
_DETERMINISTIC_FAILURES: dict[tuple[str, str], BaseException] = {}
_DETERMINISTIC_EXCEPTION_TYPES: tuple[type[BaseException], ...] = (
    TypeError,
    KeyError,
    ValueError,
)

_gm_provider_instance = None


def _get_gm_provider():
    """延迟初始化 GmProvider 单例（避免子进程 import 时连接掘金）。"""
    global _gm_provider_instance
    if _gm_provider_instance is None:
        from app.services.data.gm_provider import GmProvider

        _gm_provider_instance = GmProvider()
    return _gm_provider_instance


_CST = ZoneInfo("Asia/Shanghai")


class _ApiCircuitBreaker:
    """通用短熔断器，避免对不稳定上游重复失败。"""

    def __init__(self, failure_threshold: int = 2, cooldown_seconds: float = 1800):
        self._failures = 0
        self._threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._last_failure_at = 0.0
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        with self._lock:
            if self._failures < self._threshold:
                return False
            if time.monotonic() - self._last_failure_at > self._cooldown:
                return False
            return True

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            self._last_failure_at = time.monotonic()

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0

    def snapshot(self) -> dict[str, float | int | bool]:
        """返回只读状态，避免调用方依赖内部字段。"""
        with self._lock:
            now = time.monotonic()
            remaining = max(0.0, self._last_failure_at + self._cooldown - now)
            return {
                "open": bool(self._failures >= self._threshold and remaining > 0),
                "cooldown_remaining_seconds": round(remaining, 1),
                "failures": self._failures,
            }


# 模块级熔断器（保留同名导出，下游可继续 from akshare_provider_base import xxx）
northbound_holdings_today_breaker = _ApiCircuitBreaker()
dragon_tiger_breaker = _ApiCircuitBreaker()
dragon_tiger_eastmoney_breaker = _ApiCircuitBreaker(
    failure_threshold=2,
    cooldown_seconds=15 * 60,
)
p0_datacenter_breaker = _ApiCircuitBreaker(
    failure_threshold=2,
    cooldown_seconds=15 * 60,
)


class _ProviderCache:
    """facade 级共享缓存容器：内存缓存（dict）+ 延迟初始化的磁盘缓存。

    保证一个 ``AkshareProvider`` facade 内 4 个 sub-provider 共享同一份缓存语义，
    跨 facade 实例不共享（与拆分前单实例 ``self._cache`` 行为一致）。
    """

    def __init__(self) -> None:
        self.memory: dict[tuple[Any, ...], tuple[float, ProviderResult]] = {}
        # _disk: None=未初始化, False=禁用, 否则=DiskProviderCache 实例
        self._disk: Any = None

    def get_disk(self) -> Any | None:
        if self._disk is None:
            try:
                from app.services.data.cache import get_market_cache

                self._disk = get_market_cache()
            except Exception:
                logger.debug("磁盘缓存初始化失败，已禁用", exc_info=True)
                self._disk = False
        return self._disk if self._disk else None


class BaseAkshareProvider:
    """所有 akshare sub-provider 的基类，提供共享基础设施。

    通过 ``__init__(cache: _ProviderCache)`` 注入 facade 级缓存容器，
    确保同一 facade 下不同 sub-provider 共享缓存。
    """

    provider_name = "akshare"

    def __init__(self, cache: _ProviderCache) -> None:
        self._provider_cache = cache
        self._xueqiu_provider: Any = None  # XueqiuProvider，懒加载

    # 兼容旧字段：直接暴露内存缓存 dict（旧调用方 / 测试可能 introspect）
    @property
    def _cache(self) -> dict[tuple[Any, ...], tuple[float, ProviderResult]]:
        return self._provider_cache.memory

    # ------------------------------------------------------------------
    # 缓存 helper
    # ------------------------------------------------------------------

    def _get_cache(self, cache_key: tuple[Any, ...]) -> ProviderResult | None:
        cached = self._provider_cache.memory.get(cache_key)
        if cached is None:
            return None
        expire_ts, result = cached
        if time.time() >= expire_ts:
            self._provider_cache.memory.pop(cache_key, None)
            return None
        return result

    def _set_cache(
        self,
        cache_key: tuple[Any, ...],
        ttl_seconds: int,
        result: ProviderResult,
    ) -> None:
        self._provider_cache.memory[cache_key] = (
            time.time() + ttl_seconds,
            result,
        )

    def _get_disk_cache(self) -> Any:
        """延迟获取磁盘缓存单例。"""
        return self._provider_cache.get_disk()

    # ------------------------------------------------------------------
    # 调用 / 重试 / 超时
    # ------------------------------------------------------------------

    @rate_limited(perf_bucket="akshare_rate_limit")
    def _call_with_retry(
        self, func: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        """调用 AkShare 接口，失败重试 2 次（总尝试 3 次），单次超时 30s。

        确定性异常（TypeError/KeyError/ValueError = 接口签名或返回结构漂移）
        不重试，且该接口当日首次确定性失败即短路剩余调用，避免 N 标的逐票
        扇出重复注定失败的空耗（2026-08-13 symbol_supplement 事故根因）。
        """
        total_attempts = 3
        per_call_timeout = 30
        func_name = getattr(func, "__name__", repr(func))

        # 当日已确定性失败？短路，不再消耗令牌桶额度
        day_key = date.today().isoformat()
        prior = _DETERMINISTIC_FAILURES.get((func_name, day_key))
        if prior is not None:
            raise RuntimeError(
                f"AkShare 接口当日已确定性失败，短路 | func={func_name} | "
                f"last_error={type(prior).__name__}: {prior}"
            ) from prior

        last_error: Exception | None = None
        for attempt in range(total_attempts):
            try:
                with perf.timed_call("akshare_attempt." + func_name) as timing:
                    try:
                        result = self._invoke_with_timeout(
                            func, per_call_timeout, *args, **kwargs
                        )
                    except Exception as exc:
                        timing["outcome"] = type(exc).__name__
                        raise
                    timing["outcome"] = "returned"
                    return result
            except _DETERMINISTIC_EXCEPTION_TYPES as exc:
                # 确定性异常：记录短路并立即抛出，不重试（保留原异常类型）
                with _DETERMINISTIC_FAILURES_LOCK:
                    _DETERMINISTIC_FAILURES[(func_name, day_key)] = exc
                raise
            except Exception as exc:  # noqa: PERF203
                last_error = exc
                if attempt < total_attempts - 1:
                    with perf.timed_call("akshare_retry_wait." + func_name, "retry"):
                        time.sleep(1)
        if last_error is None:
            raise RuntimeError(
                f"AkShare 接口调用失败 | func={func_name} | attempts={total_attempts}"
            )
        raise RuntimeError(
            "AkShare 接口调用失败 | "
            f"func={func_name} | attempts={total_attempts} | "
            f"args={self._safe_repr(args)} | kwargs={self._safe_repr(kwargs)} | "
            f"last_error={type(last_error).__name__}: {last_error}"
        ) from last_error

    @staticmethod
    def _invoke_with_timeout(
        func: Callable[..., Any], timeout: int, *args: Any, **kwargs: Any
    ) -> Any:
        """在独立线程中执行函数并限时，防止网络请求无限阻塞。"""
        import queue

        result_queue: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

        def _runner() -> None:
            try:
                result_queue.put((True, func(*args, **kwargs)))
            except BaseException as exc:  # noqa: BLE001
                result_queue.put((False, exc))

        worker = threading.Thread(
            target=_runner,
            name=f"akshare-timeout-{getattr(func, '__name__', 'call')}",
            daemon=True,
        )
        worker.start()
        try:
            ok, payload = result_queue.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError(
                f"{getattr(func, '__name__', repr(func))} 超时 ({timeout}s)"
            ) from exc
        if ok:
            return payload
        raise payload

    # ------------------------------------------------------------------
    # HTTP helper（Eastmoney 直连）
    # ------------------------------------------------------------------

    @staticmethod
    def _default_http_headers(referer: str) -> dict[str, str]:
        return {
            "User-Agent": "Mozilla/5.0",
            "Referer": referer,
            "Accept": "*/*",
        }

    @rate_limited()
    def _eastmoney_get_json(
        self,
        url: str,
        *,
        params: dict[str, Any],
        referer: str,
        timeout: int = 15,
    ) -> dict[str, Any]:
        response = requests.get(
            url,
            params=params,
            headers=self._default_http_headers(referer),
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("Eastmoney 响应不是 JSON object")
        return payload

    # ------------------------------------------------------------------
    # symbol 格式转换
    # ------------------------------------------------------------------

    @staticmethod
    def _to_symbol_6(symbol: str) -> str:
        """将带交易所前缀的代码（如 SH600000）转为 6 位纯数字代码。"""
        # 支持 "SH000001"、"000001.SH"、"000001" 三种格式
        s = symbol.strip().upper()
        for prefix in ("SH", "SZ", "BJ"):
            s = s.replace(prefix, "")
        s = s.replace(".", "")
        return s[-6:] if len(s) >= 6 else s

    @staticmethod
    def _to_sina_symbol(symbol_6: str) -> str:
        """将 6 位纯数字代码转为新浪格式（sh600519 / sz000858）。"""
        if symbol_6.startswith("6") or symbol_6.startswith("9"):
            return f"sh{symbol_6}"
        return f"sz{symbol_6}"

    @staticmethod
    def _to_eastmoney_secid(symbol_6: str) -> str:
        """将 6 位纯数字代码转为 Eastmoney secid（1.600519 / 0.000001）。"""
        market = "1" if symbol_6.startswith(("5", "6", "9")) else "0"
        return f"{market}.{symbol_6}"

    @staticmethod
    def _to_baostock_code(symbol_6: str) -> str:
        normalized = str(symbol_6).strip().zfill(6)
        if normalized.startswith("6"):
            return f"sh.{normalized}"
        return f"sz.{normalized}"

    # ------------------------------------------------------------------
    # 数值 / 字符串解析
    # ------------------------------------------------------------------

    @staticmethod
    def _safe_float(value: Any) -> float | None:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _parse_share_value(cls, value: Any) -> float | None:
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return float(value)
        text_value = str(value).strip()
        if not text_value:
            return None
        lowered = text_value.lower()
        if lowered in {"none", "nan", "nat", "-", "--", ""}:
            return None

        normalized = (
            text_value.replace(",", "")
            .replace("，", "")
            .replace(" ", "")
            .replace("股", "")
        )
        unit_multiplier = 1.0
        if normalized.endswith("万亿"):
            unit_multiplier = 1e12
            normalized = normalized[:-2]
        elif normalized.endswith("亿"):
            unit_multiplier = 1e8
            normalized = normalized[:-1]
        elif normalized.endswith("万"):
            unit_multiplier = 1e4
            normalized = normalized[:-1]

        number = cls._safe_float(normalized)
        if number is None:
            return None
        return number * unit_multiplier

    @staticmethod
    def _pick_first_value(item: dict[str, Any], keys: tuple[str, ...]) -> Any:
        for key in keys:
            if key in item:
                value = item.get(key)
                if value is None:
                    continue
                text_value = str(value).strip()
                if text_value and text_value.lower() not in {
                    "none",
                    "nan",
                    "nat",
                    "-",
                    "--",
                }:
                    return value
        return None

    @staticmethod
    def _pick_df_column(df: pd.DataFrame, candidates: tuple[str, ...]) -> str | None:
        if df is None or df.empty:
            return None
        lowered_map = {str(col).strip().lower(): col for col in df.columns}
        for candidate in candidates:
            col = lowered_map.get(candidate.lower())
            if col is not None:
                return col
        return None

    @staticmethod
    def _classify_stock_board(symbol_6: str) -> str | None:
        if symbol_6.startswith("688"):
            return "star"
        if symbol_6.startswith(("300", "301")):
            return "chinext"
        if symbol_6.startswith(("8", "4", "92")):
            return "bse"
        if symbol_6.startswith("60"):
            return "sh_main"
        if symbol_6.startswith(("00", "001", "002")):
            return "sz_main"
        return None

    # ------------------------------------------------------------------
    # 错误信息 / 日志辅助
    # ------------------------------------------------------------------

    @staticmethod
    def _safe_repr(value: Any, limit: int = 180) -> str:
        text = repr(value)
        if len(text) <= limit:
            return text
        return f"{text[: limit - 3]}..."

    def _format_query(self, query: dict[str, Any]) -> str:
        return ", ".join(
            f"{key}={self._safe_repr(value)}" for key, value in query.items()
        )

    def _build_error_message(
        self,
        operation: str,
        query: dict[str, Any],
        exc: Exception,
    ) -> str:
        return (
            f"{operation} 失败 | "
            f"query: {self._format_query(query)} | "
            f"error: {type(exc).__name__}: {exc}"
        )

    # ------------------------------------------------------------------
    # 通用静态：上市日期归一化（多个 sub-provider 都会用到）
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_stock_list_date(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        text_value = str(value).strip()
        if not text_value or text_value.lower() in {"none", "nan", "nat"}:
            return None
        text_value = text_value.replace("/", "-")
        if len(text_value) >= 10:
            candidate = text_value[:10]
            try:
                return date.fromisoformat(candidate).isoformat()
            except ValueError:
                pass
        digits = "".join(ch for ch in text_value if ch.isdigit())
        if len(digits) == 8:
            try:
                return date(
                    int(digits[:4]), int(digits[4:6]), int(digits[6:8])
                ).isoformat()
            except ValueError:
                return None
        return None
