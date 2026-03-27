from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import EventInstance, EventType
from app.services.data_ingest import (
    NormalizedWindow,
    build_tumbling_windows_from_ticks,
    ingest_csv_inputs,
)
from app.services.feature_pipeline import (
    EVENT_TYPE_LABELS,
    EventCandidate,
    generate_event_candidates,
)


def run_pipeline(
    inputs: Sequence[str],
    sector_map_path: str | None = None,
    window_size: int = 120,
) -> dict[str, int]:
    if window_size != 120:
        raise ValueError("window_size must be 120")

    # MVP 契约：后续 replay 以 120 秒全局时间线推进；updated_event_ids 当前固定为空。
    ingest_result = ingest_csv_inputs(inputs=inputs, window_size=window_size)
    candidates = generate_event_candidates(ingest_result.windows)

    sector_mapping = _load_sector_mapping(sector_map_path)

    with SessionLocal() as session:
        _upsert_event_types(session)
        inserted = len(
            _insert_event_instances(
            session=session,
            candidates=candidates,
            sector_mapping=sector_mapping,
        )
        )
        session.commit()

    return {
        "windows": len(ingest_result.windows),
        "candidates": len(candidates),
        "inserted": inserted,
        "missing_column_files": len(ingest_result.missing_column_files),
    }


def run_realtime_pipeline(
    windows: list[NormalizedWindow],
    sector_map_path: str | None = None,
) -> dict[str, object]:
    candidates = generate_event_candidates(windows)
    sector_mapping = _load_sector_mapping(sector_map_path)

    with SessionLocal() as session:
        _upsert_event_types(session)
        inserted_event_ids = _insert_event_instances(
            session=session,
            candidates=candidates,
            sector_mapping=sector_mapping,
        )
        session.commit()

    return {
        "windows": len(windows),
        "candidates": len(candidates),
        "inserted_events": len(inserted_event_ids),
        "inserted_event_ids": inserted_event_ids,
    }


def _upsert_event_types(session) -> None:
    for code, label in EVENT_TYPE_LABELS.items():
        existing = session.execute(
            select(EventType).where(EventType.code == code)
        ).scalar_one_or_none()
        if existing is None:
            session.add(EventType(code=code, label=label))
        elif existing.label != label:
            existing.label = label


def _insert_event_instances(
    session,
    candidates: list[EventCandidate],
    sector_mapping: dict[str, str],
) -> list[int]:
    inserted_event_ids: list[int] = []
    for candidate in candidates:
        event = EventInstance(
            event_type_code=candidate.event_type_code,
            symbol=candidate.symbol,
            sector=sector_mapping.get(candidate.symbol),
            start_ts=_ms_to_dt(candidate.start_ts),
            end_ts=_ms_to_dt(candidate.end_ts),
            severity=candidate.severity,
            baseline_score=candidate.baseline_score,
            lob_score=candidate.lob_score,
            baseline_status=candidate.baseline_status,
            lob_status=candidate.lob_status,
            top_features=candidate.top_features,
            weak_label_hit=candidate.weak_label_hit,
            data_quality_status=candidate.data_quality_status,
        )
        session.add(event)
        session.flush()
        if event.id is not None:
            inserted_event_ids.append(event.id)
    return inserted_event_ids


def _ms_to_dt(ts_ms: int) -> datetime:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)


def _load_sector_mapping(path: str | None) -> dict[str, str]:
    if not path:
        return {}

    mapping_path = Path(path)
    if not mapping_path.is_file():
        raise ValueError(f"sector map path not found: {path}")

    if mapping_path.suffix.lower() != ".csv":
        raise ValueError("sector map must be a csv file with columns symbol,sector")

    try:
        with mapping_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            fieldnames = set(reader.fieldnames or [])
            if not {"symbol", "sector"}.issubset(fieldnames):
                raise ValueError("sector map csv must include columns: symbol,sector")

            result: dict[str, str] = {}
            for row in reader:
                symbol = (row.get("symbol") or "").strip()
                sector = (row.get("sector") or "").strip()
                if symbol and sector:
                    result[symbol] = sector
            return result
    except OSError:
        raise ValueError(f"failed to read sector map file: {path}")
