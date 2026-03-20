from __future__ import annotations

import csv
from pathlib import Path
from typing import Literal, Sequence

from pydantic import BaseModel, Field

REQUIRED_COLUMNS: tuple[str, ...] = (
    "ts",
    "symbol",
    "bid_px_1",
    "bid_vol_1",
    "ask_px_1",
    "ask_vol_1",
    "last_px",
    "last_vol",
)

DataQualityStatus = Literal["ok", "bad_tick", "missing_column", "sparse_window"]


class NormalizedTick(BaseModel):
    ts: int
    symbol: str
    bid_px_1: float
    bid_vol_1: float
    ask_px_1: float
    ask_vol_1: float
    last_px: float
    last_vol: float
    parse_error: bool = False

    def is_bad_tick(self) -> bool:
        return (
            self.parse_error
            or self.bid_px_1 <= 0
            or self.bid_vol_1 <= 0
            or self.ask_px_1 <= 0
            or self.ask_vol_1 <= 0
            or self.last_px <= 0
            or self.last_vol <= 0
        )


class NormalizedWindow(BaseModel):
    symbol: str
    start_ts: int
    end_ts: int
    ticks: list[NormalizedTick] = Field(default_factory=list)
    data_quality_status: DataQualityStatus = "ok"


class IngestResult(BaseModel):
    windows: list[NormalizedWindow] = Field(default_factory=list)
    missing_column_files: list[str] = Field(default_factory=list)


def resolve_csv_files(inputs: Sequence[str | Path]) -> list[Path]:
    files: dict[str, Path] = {}
    for raw_path in inputs:
        path = Path(raw_path).expanduser()
        if not path.exists():
            raise ValueError(f"input path not found: {path}")

        if path.is_dir():
            csv_paths = sorted(path.rglob("*.csv"))
            if not csv_paths:
                raise ValueError(f"input directory has no csv files: {path}")

            for csv_path in csv_paths:
                resolved = csv_path.resolve()
                files[str(resolved)] = resolved
            continue

        if path.is_file() and path.suffix.lower() == ".csv":
            resolved = path.resolve()
            files[str(resolved)] = resolved
            continue

        raise ValueError(f"input file must be csv: {path}")
    return [files[key] for key in sorted(files)]


def ingest_csv_inputs(
    inputs: Sequence[str | Path], window_size: int = 120
) -> IngestResult:
    if window_size != 120:
        raise ValueError("window_size must be 120")

    csv_files = resolve_csv_files(inputs)
    if not csv_files:
        raise ValueError("no valid csv input files found")

    all_ticks: list[NormalizedTick] = []
    missing_column_files: list[str] = []

    for csv_file in csv_files:
        ticks, status = _read_csv_ticks(csv_file)
        if status == "missing_column":
            missing_column_files.append(str(csv_file))
            continue
        all_ticks.extend(ticks)

    all_ticks.sort(key=lambda item: (item.symbol, item.ts))
    windows = _build_tumbling_windows(all_ticks=all_ticks, window_size=window_size)
    windows.sort(key=lambda item: (item.start_ts, item.symbol))

    return IngestResult(windows=windows, missing_column_files=missing_column_files)


def _read_csv_ticks(
    file_path: Path,
) -> tuple[list[NormalizedTick], DataQualityStatus | None]:
    with file_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = set(reader.fieldnames or [])
        if not set(REQUIRED_COLUMNS).issubset(fieldnames):
            return [], "missing_column"

        ticks: list[NormalizedTick] = []
        for row in reader:
            tick = _parse_tick_row(row)
            if tick is not None:
                ticks.append(tick)
        return ticks, None


def _parse_tick_row(row: dict[str, str | None]) -> NormalizedTick | None:
    symbol = (row.get("symbol") or "").strip()
    if not symbol:
        return None

    ts, ts_parse_error = _parse_ts(row.get("ts"))
    bid_px_1, bid_px_parse_error = _parse_float(row.get("bid_px_1"))
    bid_vol_1, bid_vol_parse_error = _parse_float(row.get("bid_vol_1"))
    ask_px_1, ask_px_parse_error = _parse_float(row.get("ask_px_1"))
    ask_vol_1, ask_vol_parse_error = _parse_float(row.get("ask_vol_1"))
    last_px, last_px_parse_error = _parse_float(row.get("last_px"))
    last_vol, last_vol_parse_error = _parse_float(row.get("last_vol"))

    return NormalizedTick(
        ts=ts,
        symbol=symbol,
        bid_px_1=bid_px_1,
        bid_vol_1=bid_vol_1,
        ask_px_1=ask_px_1,
        ask_vol_1=ask_vol_1,
        last_px=last_px,
        last_vol=last_vol,
        parse_error=(
            ts_parse_error
            or bid_px_parse_error
            or bid_vol_parse_error
            or ask_px_parse_error
            or ask_vol_parse_error
            or last_px_parse_error
            or last_vol_parse_error
        ),
    )


def _parse_ts(raw_value: str | None) -> tuple[int, bool]:
    if raw_value is None:
        return 0, True
    try:
        return int(float(raw_value)), False
    except (TypeError, ValueError):
        return 0, True


def _parse_float(raw_value: str | None) -> tuple[float, bool]:
    if raw_value is None:
        return 0.0, True
    try:
        return float(raw_value), False
    except (TypeError, ValueError):
        return 0.0, True


def _build_tumbling_windows(
    all_ticks: list[NormalizedTick],
    window_size: int,
) -> list[NormalizedWindow]:
    if window_size <= 0:
        raise ValueError("window_size must be positive")

    window_ms = window_size * 1000
    windows: list[NormalizedWindow] = []

    current_symbol: str | None = None
    symbol_ticks: list[NormalizedTick] = []

    for tick in all_ticks:
        if current_symbol is None:
            current_symbol = tick.symbol

        if tick.symbol != current_symbol:
            windows.extend(
                _build_symbol_windows(symbol_ticks=symbol_ticks, window_ms=window_ms)
            )
            symbol_ticks = [tick]
            current_symbol = tick.symbol
        else:
            symbol_ticks.append(tick)

    if symbol_ticks:
        windows.extend(
            _build_symbol_windows(symbol_ticks=symbol_ticks, window_ms=window_ms)
        )

    return windows


def _build_symbol_windows(
    symbol_ticks: list[NormalizedTick],
    window_ms: int,
) -> list[NormalizedWindow]:
    if not symbol_ticks:
        return []

    max_ts = symbol_ticks[-1].ts
    grouped: dict[int, list[NormalizedTick]] = {}
    for tick in symbol_ticks:
        window_start = (tick.ts // window_ms) * window_ms
        grouped.setdefault(window_start, []).append(tick)

    windows: list[NormalizedWindow] = []
    for start_ts in sorted(grouped):
        end_ts = start_ts + window_ms

        # 丢弃尾部不足 120 秒（或给定 window_size）的残缺窗口。
        if end_ts > max_ts:
            continue

        ticks = grouped[start_ts]
        status: DataQualityStatus = "ok"
        if any(tick.is_bad_tick() for tick in ticks):
            status = "bad_tick"
        elif len(ticks) < 10:
            status = "sparse_window"

        windows.append(
            NormalizedWindow(
                symbol=symbol_ticks[0].symbol,
                start_ts=start_ts,
                end_ts=end_ts,
                ticks=ticks,
                data_quality_status=status,
            )
        )

    return windows
