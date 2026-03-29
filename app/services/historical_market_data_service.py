from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Mapping, Sequence, cast

from sqlalchemy import MetaData, Table, create_engine, func, select
from sqlalchemy.engine import Engine

from app.core.config import settings


class HistoricalEvalConfigError(RuntimeError):
    pass


class HistoricalEvalValidationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class HistoricalBar:
    symbol: str
    name: str
    trade_date: str
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    volume: float | None
    amount: float | None
    amplitude: float | None
    change_pct: float | None
    change_amt: float | None
    turnover_rate: float | None
    market_cap: float | None
    board: int


@dataclass(frozen=True, slots=True)
class HistoricalQueryScope:
    start_date: str
    end_date: str
    as_of_date: str
    symbols: list[str] | None
    event_type: str | None
    event_subtype: str | None
    board: int | None
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class HistoricalDateBoundaryContext:
    lookback_start_date: str | None
    observed_last_date: str | None
    entry_date: str | None
    planned_exit_date: str | None
    fingerprint_end_date: str | None


_HISTORICAL_ENGINE: Engine | None = None
_DAILY_KLINE_TABLE: Table | None = None

_ALLOWED_EVENT_TYPES = {
    "daily_kline",
}
_LEGACY_EVENT_TYPE_TO_SUBTYPE = {
    "daily_breakout": "breakout",
    "daily_reversal": "reversal",
    "daily_volume_surge": "volume_surge",
}
_ALLOWED_EVENT_SUBTYPES = {
    "breakout",
    "reversal",
    "volume_surge",
    "panic_oversold",
    "stat_arb_lag",
}

_ALLOWED_BOARDS = {0, 1, 2}
_LOOKBACK_DAYS = 20
_PLANNED_HOLDING_DAYS = 5


def _parse_iso_date(raw: str, *, field_name: str) -> date:
    try:
        return date.fromisoformat(raw)
    except (TypeError, ValueError) as exc:
        raise HistoricalEvalValidationError(f"invalid {field_name}: {raw!r}") from exc


def _format_iso_date(value: date) -> str:
    return value.isoformat()


def _normalize_trade_date_value(raw: object) -> str:
    if isinstance(raw, date):
        return raw.isoformat()
    if raw is None:
        raise HistoricalEvalValidationError("missing trade_date")
    text = str(raw).strip()
    if not text:
        raise HistoricalEvalValidationError("missing trade_date")
    _parse_iso_date(text, field_name="trade_date")
    return text


def _to_float_or_none(raw: object) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if not isinstance(raw, (int, float, str, Decimal)):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _to_int_or_none(raw: object) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if not isinstance(raw, (float, str, Decimal)):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _normalize_row_symbol(raw: object) -> str:
    symbol = normalize_symbol(str(raw))
    return symbol


def _execute_rows(stmt):
    engine = _get_historical_engine()
    try:
        with engine.connect() as connection:
            return list(connection.execute(stmt))
    except HistoricalEvalConfigError:
        raise
    except Exception as exc:  # pragma: no cover - defensive wrapping
        raise HistoricalEvalConfigError("historical query failed") from exc


def _normalize_trading_dates(trading_dates: Sequence[str]) -> list[str]:
    normalized = {
        _format_iso_date(_parse_iso_date(item, field_name="trading_date"))
        for item in trading_dates
    }
    return sorted(normalized)


def _build_boundary_context_from_calendar(
    trading_dates: Sequence[str],
    *,
    trade_date: str,
    as_of_date: str,
    holding_trading_days: int = _PLANNED_HOLDING_DAYS,
    lookback_days: int = _LOOKBACK_DAYS,
) -> HistoricalDateBoundaryContext:
    normalized_dates = _normalize_trading_dates(trading_dates)
    lookback_start_date = get_lookback_start_date(
        normalized_dates,
        anchor_date=trade_date,
        lookback_days=lookback_days,
    )
    observed_last_date = resolve_observed_last_date(
        normalized_dates,
        trade_date=trade_date,
        as_of_date=as_of_date,
    )
    entry_date = resolve_entry_date(
        normalized_dates,
        trade_date=trade_date,
        as_of_date=as_of_date,
    )
    planned_exit_date = resolve_planned_exit_date(
        normalized_dates,
        entry_date=entry_date,
        holding_trading_days=holding_trading_days,
    )
    fingerprint_end_date = resolve_fingerprint_end_date(
        observed_last_date=observed_last_date,
        planned_exit_date=planned_exit_date,
    )
    return HistoricalDateBoundaryContext(
        lookback_start_date=lookback_start_date,
        observed_last_date=observed_last_date,
        entry_date=entry_date,
        planned_exit_date=planned_exit_date,
        fingerprint_end_date=fingerprint_end_date,
    )


def _ensure_configured() -> str:
    if not settings.historical_eval_enabled:
        raise HistoricalEvalConfigError("historical eval is disabled")
    database_url = settings.historical_eval_database_url
    if not database_url:
        raise HistoricalEvalConfigError("historical eval database url is missing")
    return database_url


def _get_historical_engine() -> Engine:
    global _HISTORICAL_ENGINE
    if _HISTORICAL_ENGINE is not None:
        return _HISTORICAL_ENGINE

    database_url = _ensure_configured()
    try:
        _HISTORICAL_ENGINE = create_engine(database_url, pool_pre_ping=True)
    except Exception as exc:  # pragma: no cover - defensive wrapping
        raise HistoricalEvalConfigError("failed to initialize historical engine") from exc
    return _HISTORICAL_ENGINE


def _get_daily_kline_table() -> Table:
    global _DAILY_KLINE_TABLE
    if _DAILY_KLINE_TABLE is not None:
        return _DAILY_KLINE_TABLE

    engine = _get_historical_engine()
    metadata = MetaData()
    try:
        _DAILY_KLINE_TABLE = Table(
            "daily_kline",
            metadata,
            autoload_with=engine,
        )
    except Exception as exc:  # pragma: no cover - defensive wrapping
        raise HistoricalEvalConfigError("failed to reflect daily_kline table") from exc
    return _DAILY_KLINE_TABLE


def normalize_symbol(raw: str) -> str:
    if raw is None:
        raise HistoricalEvalValidationError("symbol is required")

    text = raw.strip().upper()
    if not text:
        raise HistoricalEvalValidationError("symbol is required")

    for suffix in (".SH", ".SZ", ".BJ", ".HK", ".US"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break

    for prefix in ("SH", "SZ", "BJ", "HK", "US"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
            break

    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 6:
        return digits[-6:]
    raise HistoricalEvalValidationError(f"invalid symbol: {raw!r}")


def parse_symbols_csv(raw: str | None) -> list[str] | None:
    if raw is None:
        return None

    stripped = raw.strip()
    if not stripped:
        raise HistoricalEvalValidationError("symbols csv is empty")

    normalized: set[str] = set()
    for part in stripped.split(","):
        item = part.strip()
        if not item:
            continue
        normalized.add(normalize_symbol(item))

    if not normalized:
        raise HistoricalEvalValidationError("symbols csv is empty")
    return sorted(normalized)


def _normalize_event_scope(
    *,
    event_type: str | None,
    event_subtype: str | None,
) -> tuple[str | None, str | None]:
    mapped_subtype = _LEGACY_EVENT_TYPE_TO_SUBTYPE.get(event_type) if event_type is not None else None
    if mapped_subtype is not None:
        if event_subtype is not None and event_subtype != mapped_subtype:
            raise HistoricalEvalValidationError("event_subtype does not match legacy event_type")
        return "daily_kline", mapped_subtype

    if event_type is None:
        if event_subtype is not None:
            raise HistoricalEvalValidationError("event_subtype requires event_type='daily_kline'")
        return None, None

    if event_type not in _ALLOWED_EVENT_TYPES:
        raise HistoricalEvalValidationError(f"invalid event_type: {event_type!r}")
    if event_subtype is not None and event_subtype not in _ALLOWED_EVENT_SUBTYPES:
        raise HistoricalEvalValidationError(f"invalid event_subtype: {event_subtype!r}")
    return event_type, event_subtype


def build_query_scope(
    *,
    start_date: str,
    end_date: str,
    as_of_date: str | None = None,
    symbols: str | None = None,
    event_type: str | None = None,
    event_subtype: str | None = None,
    board: int | None = None,
    limit: int,
    offset: int,
) -> HistoricalQueryScope:
    start = _parse_iso_date(start_date, field_name="start_date")
    end = _parse_iso_date(end_date, field_name="end_date")
    as_of = _parse_iso_date(as_of_date, field_name="as_of_date") if as_of_date else end

    if start > end:
        raise HistoricalEvalValidationError("start_date must be <= end_date")
    if end > as_of:
        raise HistoricalEvalValidationError("end_date must be <= as_of_date")
    if limit <= 0:
        raise HistoricalEvalValidationError("limit must be positive")
    if limit > settings.historical_eval_max_limit:
        raise HistoricalEvalValidationError("limit exceeds historical_eval_max_limit")
    if offset < 0:
        raise HistoricalEvalValidationError("offset must be non-negative")
    if (end - start).days > settings.historical_eval_max_date_span_days:
        raise HistoricalEvalValidationError("date span exceeds historical_eval_max_date_span_days")

    parsed_symbols = parse_symbols_csv(symbols)
    if parsed_symbols is not None and len(parsed_symbols) > settings.historical_eval_max_symbols_per_request:
        raise HistoricalEvalValidationError("symbols exceed historical_eval_max_symbols_per_request")

    normalized_event_type, normalized_event_subtype = _normalize_event_scope(
        event_type=event_type,
        event_subtype=event_subtype,
    )

    if board is not None and board not in _ALLOWED_BOARDS:
        raise HistoricalEvalValidationError(f"invalid board: {board!r}")

    return HistoricalQueryScope(
        start_date=_format_iso_date(start),
        end_date=_format_iso_date(end),
        as_of_date=_format_iso_date(as_of),
        symbols=parsed_symbols,
        event_type=normalized_event_type,
        event_subtype=normalized_event_subtype,
        board=board,
        limit=limit,
        offset=offset,
    )


def get_recent_trading_days(
    trading_dates: Sequence[str],
    *,
    before_date: str,
    count: int,
) -> list[str]:
    if count <= 0:
        raise HistoricalEvalValidationError("count must be positive")

    pivot = _parse_iso_date(before_date, field_name="before_date")
    normalized_dates = _normalize_trading_dates(trading_dates)
    result = [item for item in normalized_dates if _parse_iso_date(item, field_name="trading_date") < pivot]
    return result[-count:]


def get_lookback_start_date(
    trading_dates: Sequence[str],
    *,
    anchor_date: str,
    lookback_days: int = _LOOKBACK_DAYS,
) -> str | None:
    if lookback_days <= 0:
        raise HistoricalEvalValidationError("lookback_days must be positive")

    anchor = _parse_iso_date(anchor_date, field_name="anchor_date")
    normalized_dates = _normalize_trading_dates(trading_dates)
    if not normalized_dates:
        return None

    anchor_index = None
    for idx, item in enumerate(normalized_dates):
        if _parse_iso_date(item, field_name="trading_date") == anchor:
            anchor_index = idx
            break

    if anchor_index is None:
        raise HistoricalEvalValidationError(f"anchor_date not found in trading dates: {anchor_date!r}")

    start_index = anchor_index - lookback_days
    if start_index < 0:
        start_index = 0
    return normalized_dates[start_index]


def resolve_observed_last_date(
    trading_dates: Sequence[str],
    *,
    trade_date: str,
    as_of_date: str,
) -> str | None:
    trade = _parse_iso_date(trade_date, field_name="trade_date")
    as_of = _parse_iso_date(as_of_date, field_name="as_of_date")
    normalized_dates = _normalize_trading_dates(trading_dates)
    visible = [item for item in normalized_dates if trade <= _parse_iso_date(item, field_name="trading_date") <= as_of]
    return visible[-1] if visible else None


def resolve_entry_date(
    trading_dates: Sequence[str],
    *,
    trade_date: str,
    as_of_date: str,
) -> str | None:
    trade = _parse_iso_date(trade_date, field_name="trade_date")
    as_of = _parse_iso_date(as_of_date, field_name="as_of_date")
    normalized_dates = _normalize_trading_dates(trading_dates)
    for item in normalized_dates:
        current = _parse_iso_date(item, field_name="trading_date")
        if trade < current <= as_of:
            return item
    return None


def resolve_planned_exit_date(
    trading_dates: Sequence[str],
    *,
    entry_date: str | None,
    holding_trading_days: int = _PLANNED_HOLDING_DAYS,
) -> str | None:
    if entry_date is None:
        return None
    if holding_trading_days <= 0:
        raise HistoricalEvalValidationError("holding_trading_days must be positive")

    entry = _parse_iso_date(entry_date, field_name="entry_date")
    normalized_dates = _normalize_trading_dates(trading_dates)
    for idx, item in enumerate(normalized_dates):
        if _parse_iso_date(item, field_name="trading_date") == entry:
            target_index = idx + holding_trading_days - 1
            if target_index >= len(normalized_dates):
                return None
            return normalized_dates[target_index]
    raise HistoricalEvalValidationError(f"entry_date not found in trading dates: {entry_date!r}")


def resolve_fingerprint_end_date(
    *,
    observed_last_date: str | None,
    planned_exit_date: str | None,
) -> str | None:
    return planned_exit_date or observed_last_date


def build_date_boundary_context(
    trading_dates: Sequence[str],
    *,
    trade_date: str,
    as_of_date: str,
    holding_trading_days: int = _PLANNED_HOLDING_DAYS,
    lookback_days: int = _LOOKBACK_DAYS,
) -> HistoricalDateBoundaryContext:
    return _build_boundary_context_from_calendar(
        trading_dates,
        trade_date=trade_date,
        as_of_date=as_of_date,
        holding_trading_days=holding_trading_days,
        lookback_days=lookback_days,
    )


def _row_to_bar(row: object) -> HistoricalBar:
    mapping = cast(Mapping[str, object], getattr(row, "_mapping", row))
    symbol = _normalize_row_symbol(mapping["code"])
    board = _to_int_or_none(mapping.get("board"))
    if board is None:
        raise HistoricalEvalValidationError(f"invalid board for symbol {symbol!r}")
    if board not in _ALLOWED_BOARDS:
        raise HistoricalEvalValidationError(f"invalid board for symbol {symbol!r}: {board!r}")

    return HistoricalBar(
        symbol=symbol,
        name=str(mapping.get("name") or ""),
        trade_date=_normalize_trade_date_value(mapping.get("trade_date")),
        open=_to_float_or_none(mapping.get("open")),
        high=_to_float_or_none(mapping.get("high")),
        low=_to_float_or_none(mapping.get("low")),
        close=_to_float_or_none(mapping.get("close")),
        volume=_to_float_or_none(mapping.get("volume")),
        amount=_to_float_or_none(mapping.get("amount")),
        amplitude=_to_float_or_none(mapping.get("amplitude")),
        change_pct=_to_float_or_none(mapping.get("change_pct")),
        change_amt=_to_float_or_none(mapping.get("change_amt")),
        turnover_rate=_to_float_or_none(mapping.get("turnover_rate")),
        market_cap=_to_float_or_none(mapping.get("market_cap")),
        board=board,
    )


def _row_to_calendar_trade_date(row: object) -> str:
    mapping = cast(Mapping[str, object], getattr(row, "_mapping", row))
    return _normalize_trade_date_value(mapping["trade_date"])


def _calendar_rows_for_scope(scope: HistoricalQueryScope) -> dict[str, list[str]]:
    table = _get_daily_kline_table()
    stmt = (
        select(table.c.code, table.c.trade_date, table.c.board)
        .where(table.c.trade_date >= scope.start_date)
        .where(table.c.trade_date <= scope.end_date)
        .order_by(table.c.code.asc(), table.c.trade_date.asc())
    )
    if scope.symbols:
        stmt = stmt.where(table.c.code.in_(scope.symbols))
    if scope.board is not None:
        stmt = stmt.where(table.c.board == scope.board)

    calendar: dict[str, list[str]] = {}
    for row in _execute_rows(stmt):
        row_mapping = cast(Mapping[str, object], row._mapping)
        symbol = _normalize_row_symbol(row_mapping["code"])
        board = _to_int_or_none(row_mapping["board"])
        if board is None or board not in _ALLOWED_BOARDS:
            continue
        if scope.board is not None and board != scope.board:
            continue
        calendar.setdefault(symbol, []).append(_normalize_trade_date_value(row_mapping["trade_date"]))
    return calendar


def _symbol_trading_dates_for_scope(symbol: str, *, as_of_date: str, board: int | None) -> list[str]:
    table = _get_daily_kline_table()
    stmt = (
        select(table.c.trade_date)
        .where(table.c.code == symbol)
        .where(table.c.trade_date <= as_of_date)
        .order_by(table.c.trade_date.asc())
    )
    if board is not None:
        stmt = stmt.where(table.c.board == board)

    return [_row_to_calendar_trade_date(row) for row in _execute_rows(stmt)]


def _batch_load_start_rows(scope: HistoricalQueryScope) -> list[Mapping[str, object]]:
    load_start_subquery = _build_load_start_subquery(scope)
    rows = _execute_rows(
        select(
            load_start_subquery.c.code,
            load_start_subquery.c.load_start_date,
        ).select_from(load_start_subquery)
    )
    return [cast(Mapping[str, object], row._mapping) for row in rows]


def _build_load_start_subquery(scope: HistoricalQueryScope):
    table = _get_daily_kline_table()
    visible_stmt = (
        select(
            table.c.code.label("code"),
            func.min(table.c.trade_date).label("first_visible_date"),
        )
        .where(table.c.trade_date >= scope.start_date)
        .where(table.c.trade_date <= scope.end_date)
    )
    if scope.symbols:
        visible_stmt = visible_stmt.where(table.c.code.in_(scope.symbols))
    if scope.board is not None:
        visible_stmt = visible_stmt.where(table.c.board == scope.board)

    visible_subquery = visible_stmt.group_by(table.c.code).subquery()

    prior_stmt = select(
        table.c.code.label("code"),
        table.c.trade_date.label("trade_date"),
        visible_subquery.c.first_visible_date.label("first_visible_date"),
        func.row_number()
        .over(
            partition_by=table.c.code,
            order_by=table.c.trade_date.desc(),
        )
        .label("rn"),
    ).select_from(
        table.join(
            visible_subquery,
            table.c.code == visible_subquery.c.code,
        )
    )
    if scope.board is not None:
        prior_stmt = prior_stmt.where(table.c.board == scope.board)
    prior_ranked_subquery = (
        prior_stmt.where(table.c.trade_date < visible_subquery.c.first_visible_date)
        .where(table.c.trade_date <= scope.as_of_date)
        .subquery()
    )

    load_start_subquery = (
        select(
            visible_subquery.c.code.label("code"),
            func.coalesce(
                func.min(prior_ranked_subquery.c.trade_date),
                visible_subquery.c.first_visible_date,
            ).label("load_start_date"),
        )
        .select_from(
            visible_subquery.outerjoin(
                prior_ranked_subquery,
                (visible_subquery.c.code == prior_ranked_subquery.c.code)
                & (prior_ranked_subquery.c.rn <= _LOOKBACK_DAYS),
            )
        )
        .group_by(
            visible_subquery.c.code,
            visible_subquery.c.first_visible_date,
        )
    ).subquery()

    return load_start_subquery


def _load_symbol_bars(
    symbol: str,
    *,
    start_date: str,
    end_date: str,
    board: int | None,
) -> list[HistoricalBar]:
    table = _get_daily_kline_table()
    stmt = (
        select(table)
        .where(table.c.code == symbol)
        .where(table.c.trade_date >= start_date)
        .where(table.c.trade_date <= end_date)
        .order_by(table.c.trade_date.asc())
    )
    if board is not None:
        stmt = stmt.where(table.c.board == board)

    return [_row_to_bar(row) for row in _execute_rows(stmt)]


def load_bars_by_symbol_for_scope(scope: HistoricalQueryScope) -> dict[str, list[HistoricalBar]]:
    if settings.market_data_source == "akshare" and scope.symbols:
        from app.services.market_data_router import market_data_router

        result: dict[str, list[HistoricalBar]] = {}
        for sym in scope.symbols:
            bars = market_data_router.load_bars(
                sym, scope.start_date, scope.end_date, board=scope.board
            )
            if bars:
                result[sym] = bars
        if result:
            return result

    load_start_subquery = _build_load_start_subquery(scope)
    table = _get_daily_kline_table()

    bars_stmt = (
        select(table)
        .select_from(
            table.join(
                load_start_subquery,
                table.c.code == load_start_subquery.c.code,
            )
        )
        .where(table.c.trade_date >= load_start_subquery.c.load_start_date)
        .where(table.c.trade_date <= scope.as_of_date)
        .order_by(table.c.code.asc(), table.c.trade_date.asc())
    )
    if scope.board is not None:
        bars_stmt = bars_stmt.where(table.c.board == scope.board)

    result: dict[str, list[HistoricalBar]] = {}
    rows = _execute_rows(bars_stmt)
    if not rows:
        return {}

    for row in rows:
        bar = _row_to_bar(row)
        result.setdefault(bar.symbol, []).append(bar)

    return result


def load_symbol_date_boundary_context(
    symbol: str,
    *,
    trade_date: str,
    as_of_date: str,
    board: int | None = None,
) -> HistoricalDateBoundaryContext:
    canonical_symbol = normalize_symbol(symbol)
    if board is not None and board not in _ALLOWED_BOARDS:
        raise HistoricalEvalValidationError(f"invalid board: {board!r}")

    trading_dates = _symbol_trading_dates_for_scope(
        canonical_symbol,
        as_of_date=as_of_date,
        board=board,
    )

    if not trading_dates:
        return HistoricalDateBoundaryContext(None, None, None, None, None)
    return build_date_boundary_context(
        trading_dates,
        trade_date=trade_date,
        as_of_date=as_of_date,
    )


def load_symbol_bars_with_boundaries(
    symbol: str,
    *,
    trade_date: str,
    as_of_date: str,
    board: int | None = None,
) -> tuple[HistoricalDateBoundaryContext, list[HistoricalBar]]:
    boundary = load_symbol_date_boundary_context(
        symbol,
        trade_date=trade_date,
        as_of_date=as_of_date,
        board=board,
    )
    if boundary.lookback_start_date is None or boundary.fingerprint_end_date is None:
        return boundary, []

    canonical_symbol = normalize_symbol(symbol)
    bars = _load_symbol_bars(
        canonical_symbol,
        start_date=boundary.lookback_start_date,
        end_date=boundary.fingerprint_end_date,
        board=board,
    )
    return boundary, bars
