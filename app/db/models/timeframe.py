from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, CheckConstraint, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.markets import TIMEFRAME_SOURCES, TIMEFRAME_UNITS
from app.db.base import Base, UTCDateTime, utcnow


def _in_list(column: str, values: tuple[str, ...]) -> str:
    """SQL ``column IN ('a', 'b')`` from a constant list (values are fixed literals)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Timeframe(Base):
    """A chartable timeframe.

    ``source`` says where bars come from:
    - broker: fetched from OpenAlgo history as-is (``base_code`` is null);
    - resampled: built on our server from ``base_code`` bars (W and M from D);
    - custom: Phase 2 user-defined timeframes, built from ``base_code`` by the
      rule in ``rule_json`` and optionally anchored to a session start
      (``session_anchor``, for example "09:15").
    Codes follow the SDK spelling ("1h"); ``display`` is the UI label ("1H").
    """

    __tablename__ = "timeframes"
    __table_args__ = (
        # Built from app.core.markets so the allowed values live in one place.
        # Migration 0001 spells out the same lists, as migrations must stay
        # frozen snapshots.
        CheckConstraint(_in_list("source", TIMEFRAME_SOURCES), name="source"),
        CheckConstraint(_in_list("unit", TIMEFRAME_UNITS), name="unit"),
        CheckConstraint("multiplier > 0", name="multiplier_positive"),
        CheckConstraint("source = 'broker' OR base_code IS NOT NULL", name="derived_has_base"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(16), unique=True)
    display: Mapped[str] = mapped_column(String(32))
    unit: Mapped[str] = mapped_column(String(16))
    multiplier: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(16))
    base_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    rule_json: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    session_anchor: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    available: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    discovered_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return (
            f"Timeframe(code={self.code!r}, source={self.source!r}, available={self.available!r})"
        )
