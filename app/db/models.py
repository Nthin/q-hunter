from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class EventType(Base):
    __tablename__ = "event_types"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    label: Mapped[str] = mapped_column(String(128), nullable=False)


class EventInstance(Base):
    __tablename__ = "event_instances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("event_types.code"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    sector: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    start_ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    end_ts: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    severity: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    baseline_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    lob_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lob_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    top_features: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True
    )
    weak_label_hit: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    data_quality_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
