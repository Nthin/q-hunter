from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Any
from urllib import error, parse, request

from app.core.config import settings
from app.services.data_ingest import NormalizedTick


class RealtimeProviderConfigError(RuntimeError):
    pass


class RealtimeProviderPayloadError(RuntimeError):
    pass


class RealtimeProviderRecordError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class RealtimeQuoteSnapshot:
    quote_validation_status: str
    quote_warning: str | None
    quote_source: str
    symbol: str
    ts: int | None
    bid_px_1: float | None
    bid_vol_1: float | None
    ask_px_1: float | None
    ask_vol_1: float | None
    last_px: float | None
    last_vol: float | None


def _normalize_symbols_csv(raw: str | None) -> list[str]:
    if raw is None:
        raise RealtimeProviderConfigError("realtime_symbols is missing")
    symbols: list[str] = []
    seen: set[str] = set()
    for item in raw.split(","):
        symbol = item.strip()
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        symbols.append(symbol)
    if not symbols:
        raise RealtimeProviderConfigError("realtime_symbols is empty")
    return symbols


def _ensure_realtime_provider_config() -> tuple[str, str, list[str], int, int]:
    if settings.realtime_source_type != "bridge_quote":
        raise RealtimeProviderConfigError("realtime_source_type must be bridge_quote")

    base_url = (settings.realtime_bridge_base_url or "").strip()
    if not base_url:
        raise RealtimeProviderConfigError("realtime_bridge_base_url is missing")

    bearer_token = (settings.realtime_bridge_bearer_token or "").strip()
    if not bearer_token:
        raise RealtimeProviderConfigError("realtime_bridge_bearer_token is missing")

    symbols = _normalize_symbols_csv(settings.realtime_symbols)

    if settings.realtime_poll_interval_seconds <= 0:
        raise RealtimeProviderConfigError(
            "realtime_poll_interval_seconds must be positive"
        )
    if settings.realtime_quote_staleness_seconds <= 0:
        raise RealtimeProviderConfigError(
            "realtime_quote_staleness_seconds must be positive"
        )

    return (
        base_url.rstrip("/"),
        bearer_token,
        symbols,
        settings.realtime_poll_interval_seconds,
        settings.realtime_quote_staleness_seconds,
    )


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _require_positive_float(value: float | None, field_name: str) -> float:
    if value is None or value <= 0:
        raise RealtimeProviderRecordError(f"{field_name} is invalid")
    return value


def _coerce_ts_millis(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            numeric = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp() * 1000)
        if numeric <= 0:
            return None
        return int(numeric * 1000) if numeric < 1_000_000_000_000 else int(numeric)
    if isinstance(value, (int, float)):
        numeric = float(value)
        if numeric <= 0:
            return None
        return int(numeric * 1000) if numeric < 1_000_000_000_000 else int(numeric)
    return None


def _extract_snapshot_field(snapshot: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = snapshot.get(key)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


class RealtimeMarketDataService:
    def __init__(self) -> None:
        base_url, bearer_token, symbols, poll_interval_seconds, quote_staleness_seconds = (
            _ensure_realtime_provider_config()
        )
        self._base_url = base_url
        self._bearer_token = bearer_token
        self._symbols = symbols
        self._poll_interval_seconds = poll_interval_seconds
        self._quote_staleness_seconds = quote_staleness_seconds

    @property
    def symbols(self) -> list[str]:
        return list(self._symbols)

    def fetch_quote_snapshot(self, symbol: str) -> RealtimeQuoteSnapshot:
        normalized_symbol = symbol.strip()
        if not normalized_symbol:
            raise RealtimeProviderPayloadError("symbol is required")

        url = f"{self._base_url}/quotes/snapshot?{parse.urlencode({'symbol': normalized_symbol})}"
        status_code = 200
        try:
            req = request.Request(
                url,
                headers={"Authorization": f"Bearer {self._bearer_token}"},
                method="GET",
            )
            with request.urlopen(req, timeout=max(1, self._poll_interval_seconds)) as resp:
                status_code = getattr(resp, "status", 200)
                body = resp.read().decode("utf-8")
        except error.HTTPError as exc:
            raise RealtimeProviderPayloadError(
                f"unexpected status code: {exc.code}"
            ) from exc
        except error.URLError as exc:
            raise RealtimeProviderPayloadError(str(exc)) from exc

        if status_code < 200 or status_code >= 300:
            raise RealtimeProviderPayloadError(f"unexpected status code: {status_code}")

        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise RealtimeProviderPayloadError("response is not valid JSON") from exc

        if not isinstance(payload, dict):
            raise RealtimeProviderPayloadError("response payload must be a JSON object")

        required_keys = (
            "quote_validation_status",
            "quote_warning",
            "quote_source",
            "symbol",
            "ts",
            "bid_px_1",
            "bid_vol_1",
            "ask_px_1",
            "ask_vol_1",
            "last_px",
            "last_vol",
        )
        missing = [key for key in required_keys if key not in payload]
        if missing:
            raise RealtimeProviderPayloadError(
                f"missing required fields: {', '.join(missing)}"
            )

        return RealtimeQuoteSnapshot(
            quote_validation_status=str(payload.get("quote_validation_status")),
            quote_warning=_extract_snapshot_field(payload, "quote_warning"),
            quote_source=str(payload.get("quote_source")),
            symbol=str(payload.get("symbol")),
            ts=_coerce_ts_millis(payload.get("ts")),
            bid_px_1=_coerce_float(payload.get("bid_px_1")),
            bid_vol_1=_coerce_float(payload.get("bid_vol_1")),
            ask_px_1=_coerce_float(payload.get("ask_px_1")),
            ask_vol_1=_coerce_float(payload.get("ask_vol_1")),
            last_px=_coerce_float(payload.get("last_px")),
            last_vol=_coerce_float(payload.get("last_vol")),
        )

    def to_normalized_tick(self, snapshot: RealtimeQuoteSnapshot) -> NormalizedTick:
        if snapshot.ts is None:
            raise RealtimeProviderRecordError("ts is invalid")

        bid_px_1 = _require_positive_float(snapshot.bid_px_1, "bid_px_1")
        bid_vol_1 = _require_positive_float(snapshot.bid_vol_1, "bid_vol_1")
        ask_px_1 = _require_positive_float(snapshot.ask_px_1, "ask_px_1")
        ask_vol_1 = _require_positive_float(snapshot.ask_vol_1, "ask_vol_1")
        last_px = _require_positive_float(snapshot.last_px, "last_px")
        last_vol = _require_positive_float(snapshot.last_vol, "last_vol")

        if self._quote_staleness_seconds > 0:
            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            if now_ms - snapshot.ts > self._quote_staleness_seconds * 1000:
                raise RealtimeProviderRecordError("quote snapshot is stale")

        return NormalizedTick(
            ts=snapshot.ts,
            symbol=snapshot.symbol,
            bid_px_1=bid_px_1,
            bid_vol_1=bid_vol_1,
            ask_px_1=ask_px_1,
            ask_vol_1=ask_vol_1,
            last_px=last_px,
            last_vol=last_vol,
        )
