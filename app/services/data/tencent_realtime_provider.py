"""腾讯实时行情 HTTP provider。"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

import requests

from app.services.data.http_cooldown import HttpFailureCooldown
from app.services.data.provider_base import ProviderResult, ProviderStatus

_TENCENT_QUOTE_URL = "http://qt.gtimg.cn/q="
_TENCENT_LINE_RE = re.compile(r'^v_(?P<sid>[a-z]{2}\d{6})="(?P<body>.*)";?$')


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


class TencentRealtimeProvider:
    provider_name = "tencent_realtime"

    def __init__(
        self,
        *,
        timeout: float = 3.0,
        failure_threshold: int = 3,
        recovery_interval_seconds: float = 30.0,
    ) -> None:
        self._timeout = timeout
        self._cooldown = HttpFailureCooldown(
            failure_threshold=failure_threshold,
            recovery_interval_seconds=recovery_interval_seconds,
        )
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
    def _to_tencent_symbol(symbol_6: str) -> str | None:
        if symbol_6.startswith(("6", "9")):
            return f"sh{symbol_6}"
        if symbol_6.startswith(("0", "3")):
            return f"sz{symbol_6}"
        return None

    def clear_prefetch_cache(self) -> None:
        self._cache.clear()

    def prefetch_snapshots(self, symbols: list[str]) -> None:
        self._cache = self.batch_get_quote_snapshots(symbols)

    @staticmethod
    def _decode_text(response: requests.Response) -> str:
        for encoding in ("gbk", "gb18030", "utf-8"):
            try:
                return response.content.decode(encoding)
            except Exception:
                continue
        return response.content.decode("utf-8", errors="ignore")

    def _parse_response(self, text: str) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        now_ts = datetime.now(timezone.utc).isoformat()
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            match = _TENCENT_LINE_RE.match(line)
            if not match:
                continue
            sid = match.group("sid")
            body = match.group("body")
            if not body:
                continue
            parts = body.split("~")
            if len(parts) < 6:
                continue
            code = sid[2:]
            name = parts[1].strip() if len(parts) > 1 else ""
            last_price = _coerce_float(parts[3] if len(parts) > 3 else None)
            prev_close = _coerce_float(parts[4] if len(parts) > 4 else None)
            open_price = _coerce_float(parts[5] if len(parts) > 5 else None)
            volume_hand = _coerce_float(parts[6] if len(parts) > 6 else None)
            amount = None
            if len(parts) > 35 and parts[35]:
                tick_parts = parts[35].split("/")
                if len(tick_parts) >= 3:
                    amount = _coerce_float(tick_parts[2])
            if amount is None and len(parts) > 37:
                amount_wan = _coerce_float(parts[37])
                amount = amount_wan * 10000.0 if amount_wan is not None else None
            high_price = _coerce_float(parts[33] if len(parts) > 33 else None)
            low_price = _coerce_float(parts[34] if len(parts) > 34 else None)
            quote_ts = now_ts
            turnover_pct = None
            raw_quote_time = parts[30].strip() if len(parts) > 30 else ""
            if len(raw_quote_time) == 14 and raw_quote_time.isdigit():
                try:
                    quote_ts = datetime.strptime(
                        raw_quote_time, "%Y%m%d%H%M%S"
                    ).isoformat()
                    turnover_pct = _coerce_float(parts[38]) if len(parts) > 38 else None
                except ValueError:
                    quote_ts = now_ts

            result[code] = {
                "symbol": code,
                "name": name,
                "last_price": last_price,
                "open_price": open_price,
                "prev_close": prev_close,
                "high_price": high_price,
                "low_price": low_price,
                "volume": volume_hand * 100.0 if volume_hand is not None else None,
                "amount": amount,
                "turnover_rate": turnover_pct / 100
                if turnover_pct is not None
                else None,
                "quote_ts": quote_ts,
                "quote_source": self.provider_name,
            }
        return result

    def batch_get_quote_snapshots(
        self, symbols: list[str]
    ) -> dict[str, dict[str, Any]]:
        if not symbols or not self._cooldown.can_attempt_request():
            return {}
        symbol_map: dict[str, str] = {}
        for symbol in symbols:
            code = self._to_symbol_6(symbol)
            tencent_symbol = self._to_tencent_symbol(code)
            if tencent_symbol:
                symbol_map[code] = tencent_symbol
        if not symbol_map:
            return {}

        try:
            response = requests.get(
                _TENCENT_QUOTE_URL + ",".join(symbol_map.values()),
                headers={
                    "Referer": "https://gu.qq.com",
                    "User-Agent": "Mozilla/5.0",
                },
                timeout=self._timeout,
            )
            if response.status_code >= 400:
                self._cooldown.record_failure(response.status_code)
                return {}
            parsed = self._parse_response(self._decode_text(response))
            if parsed:
                self._cooldown.record_success()
                return parsed
            self._cooldown.record_failure()
            return parsed
        except Exception as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            self._cooldown.record_failure(status_code)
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
                degrade_reason="腾讯实时行情不可用",
            )
        if _coerce_float(payload.get("last_price")) is None:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={"provider": self.provider_name, "symbol": code},
                degrade_reason="腾讯实时行情缺少最新价",
            )
        return ProviderResult(
            status=ProviderStatus.OK,
            data=payload,
            query_info={"provider": self.provider_name, "symbol": code},
        )
