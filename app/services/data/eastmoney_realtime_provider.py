"""Eastmoney 实时行情 HTTP provider。"""

from __future__ import annotations

import time
from typing import Any

import requests

from app.services.data.http_cooldown import HttpFailureCooldown
from app.services.data.provider_base import ProviderResult, ProviderStatus

_EASTMONEY_QUOTE_URL = "https://82.push2.eastmoney.com/api/qt/ulist.np/get"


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


class EastmoneyRealtimeProvider:
    provider_name = "eastmoney_realtime"

    def __init__(
        self,
        *,
        timeout: float = 4.0,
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
    def _to_secid(symbol_6: str) -> str | None:
        if symbol_6.startswith(("5", "6", "9")):
            return f"1.{symbol_6}"
        if symbol_6.startswith(("0", "3")):
            return f"0.{symbol_6}"
        return None

    def clear_prefetch_cache(self) -> None:
        self._cache.clear()

    def prefetch_snapshots(self, symbols: list[str]) -> None:
        self._cache = self.batch_get_quote_snapshots(symbols)

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://quote.eastmoney.com/",
            "Accept": "application/json,text/plain,*/*",
        }

    def _parse_response(self, payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
        data = payload.get("data") if isinstance(payload, dict) else None
        rows = data.get("diff") if isinstance(data, dict) else None
        result: dict[str, dict[str, Any]] = {}
        now_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if payload.get("rc") not in (0, None):
            return result
        if not isinstance(rows, list):
            return result
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("f12") or "").strip().zfill(6)
            if len(symbol) != 6 or not symbol.isdigit():
                continue
            volume_hand = _coerce_float(row.get("f5"))
            # f9 = PE 动态，f23 = PB；值为 "-" 时 _coerce_float 返回 None
            pe_raw = row.get("f9")
            pb_raw = row.get("f23")
            result[symbol] = {
                "symbol": symbol,
                "f12": row.get("f12"),
                "f13": row.get("f13"),
                "name": row.get("f14"),
                "last_price": _coerce_float(row.get("f2")),
                "change_percent": _coerce_float(row.get("f3")),
                "change_amount": _coerce_float(row.get("f4")),
                "open_price": _coerce_float(row.get("f17")),
                "prev_close": _coerce_float(row.get("f18")),
                "high_price": _coerce_float(row.get("f15")),
                "low_price": _coerce_float(row.get("f16")),
                "volume": volume_hand * 100.0 if volume_hand is not None else None,
                "amount": _coerce_float(row.get("f6")),
                "pe": None if pe_raw in ("-", None, "") else _coerce_float(pe_raw),
                "pb": None if pb_raw in ("-", None, "") else _coerce_float(pb_raw),
                "quote_ts": now_ts,
                "quote_source": self.provider_name,
            }
        return result

    def batch_get_quote_snapshots(
        self, symbols: list[str]
    ) -> dict[str, dict[str, Any]]:
        if not symbols or not self._cooldown.can_attempt_request():
            return {}
        secids: list[str] = []
        for symbol in symbols:
            secid = self._to_secid(self._to_symbol_6(symbol))
            if secid:
                secids.append(secid)
        if not secids:
            return {}

        params = {
            "pi": 0,
            "pz": len(secids),
            "po": 1,
            "np": 1,
            "ut": "bd1d9ddb04089700cf9c27f6f7426281",
            "fltt": 2,
            "fields": "f1,f2,f3,f4,f5,f6,f9,f12,f13,f14,f15,f16,f17,f18,f23",
            "secids": ",".join(secids),
        }
        try:
            response = requests.get(
                _EASTMONEY_QUOTE_URL,
                params=params,
                headers=self._headers(),
                timeout=self._timeout,
            )
            if response.status_code >= 400:
                self._cooldown.record_failure(response.status_code)
                return {}
            payload = response.json()
            parsed = self._parse_response(payload)
            if parsed:
                self._cooldown.record_success()
                return parsed
            self._cooldown.record_failure()
            return {}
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
                degrade_reason="Eastmoney 实时行情不可用",
            )
        if _coerce_float(payload.get("last_price")) is None:
            return ProviderResult(
                status=ProviderStatus.MISSING_DATA,
                query_info={"provider": self.provider_name, "symbol": code},
                degrade_reason="Eastmoney 实时行情缺少最新价",
            )
        return ProviderResult(
            status=ProviderStatus.OK,
            data=payload,
            query_info={"provider": self.provider_name, "symbol": code},
        )
