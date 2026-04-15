"""新浪实时行情 HTTP provider。"""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any

import requests

from app.services.data.provider_base import ProviderResult, ProviderStatus

_SINA_QUOTE_URL = "http://hq.sinajs.cn/list="
_SINA_LINE_RE = re.compile(r"^var\s+hq_str_(?P<sid>[a-z]{2}\d{6})=\"(?P<body>.*)\";$")


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        value = text.replace(",", "")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class SinaRealtimeProvider:
    provider_name = "sina_realtime"

    def __init__(
        self,
        *,
        timeout: float = 3.0,
        failure_threshold: int = 3,
        recovery_interval_seconds: int = 60,
    ) -> None:
        self._timeout = timeout
        self._failure_threshold = max(1, int(failure_threshold))
        self._recovery_interval_seconds = max(1, int(recovery_interval_seconds))
        self._failure_count = 0
        self._unhealthy = False
        self._last_health_check_at = 0.0
        self._cache: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _to_symbol_6(symbol: str) -> str:
        s = str(symbol).strip().upper()
        if "." in s:
            s = s.split(".", 1)[0]
        if s.startswith(("SH", "SZ", "BJ")):
            s = s[2:]
        return s[-6:].zfill(6)

    @staticmethod
    def _to_sina_symbol(symbol_6: str) -> str | None:
        if symbol_6.startswith(("6", "9")):
            return f"sh{symbol_6}"
        if symbol_6.startswith(("0", "3")):
            return f"sz{symbol_6}"
        return None

    def _can_attempt_request(self) -> bool:
        if not self._unhealthy:
            return True
        return (
            time.monotonic() - self._last_health_check_at
        ) >= self._recovery_interval_seconds

    def _record_failure(self) -> None:
        self._failure_count += 1
        if self._failure_count >= self._failure_threshold:
            self._unhealthy = True
            self._last_health_check_at = time.monotonic()

    def _record_success(self) -> None:
        self._failure_count = 0
        self._unhealthy = False
        self._last_health_check_at = 0.0

    def clear_prefetch_cache(self) -> None:
        self._cache.clear()

    def prefetch_snapshots(self, symbols: list[str]) -> None:
        self._cache = self.batch_get_quote_snapshots(symbols)

    @property
    def is_healthy(self) -> bool:
        if self._unhealthy and self._can_attempt_request():
            return True
        return not self._unhealthy

    def _parse_response(self, text: str) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            match = _SINA_LINE_RE.match(line)
            if not match:
                continue
            sid = match.group("sid")
            body = match.group("body")
            parts = body.split(",")
            if len(parts) < 32:
                continue
            code = sid[2:]
            date_part = parts[30].strip() if len(parts) > 30 else ""
            time_part = parts[31].strip() if len(parts) > 31 else ""
            quote_ts = None
            if date_part and time_part:
                try:
                    quote_ts = datetime.fromisoformat(
                        f"{date_part} {time_part}"
                    ).isoformat()
                except ValueError:
                    quote_ts = f"{date_part} {time_part}"

            result[code] = {
                "symbol": code,
                "name": parts[0].strip(),
                "open_price": _coerce_float(parts[1]),
                "prev_close": _coerce_float(parts[2]),
                "last_price": _coerce_float(parts[3]),
                "high_price": _coerce_float(parts[4]),
                "low_price": _coerce_float(parts[5]),
                "best_bid_price": _coerce_float(parts[6]),
                "best_ask_price": _coerce_float(parts[7]),
                "volume": _coerce_float(parts[8]),
                "amount": _coerce_float(parts[9]),
                "best_bid_volume": _coerce_float(parts[10]),
                "best_ask_volume": _coerce_float(parts[20])
                if len(parts) > 20
                else None,
                "quote_ts": quote_ts,
                "quote_source": self.provider_name,
            }
        return result

    def batch_get_quote_snapshots(
        self, symbols: list[str]
    ) -> dict[str, dict[str, Any]]:
        if not symbols or not self._can_attempt_request():
            return {}
        symbol_map: dict[str, str] = {}
        for symbol in symbols:
            code = self._to_symbol_6(symbol)
            sid = self._to_sina_symbol(code)
            if sid:
                symbol_map[code] = sid
        if not symbol_map:
            return {}

        try:
            response = requests.get(
                _SINA_QUOTE_URL,
                params={"list": ",".join(symbol_map.values())},
                headers={
                    "Referer": "https://finance.sina.com.cn",
                    "User-Agent": "Mozilla/5.0",
                },
                timeout=self._timeout,
            )
            response.raise_for_status()
            parsed = self._parse_response(response.text)
            if parsed:
                self._record_success()
                return parsed
            self._record_failure()
            return {}
        except Exception:
            self._record_failure()
            return {}

    def get_quote_snapshot(self, symbol: str) -> ProviderResult:
        code = self._to_symbol_6(symbol)
        payload = self._cache.get(code)
        if payload is None:
            payload = self.batch_get_quote_snapshots([code]).get(code)
        if payload is None:
            return ProviderResult(
                status=ProviderStatus.UNAVAILABLE,
                query_info={"provider": self.provider_name, "symbol": code},
                degrade_reason="新浪实时行情不可用",
            )
        return ProviderResult(
            status=ProviderStatus.OK,
            data=payload,
            query_info={"provider": self.provider_name, "symbol": code},
        )
