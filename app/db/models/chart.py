"""Per-symbol chart state and the indicators pinned to a chart."""

from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, utcnow
from app.db.models.annotation import ANNOTATION_AUTHORS

# Frozen again in migration 0004.
CHART_LAYOUTS: tuple[str, ...] = ("single", "topdown_tabs", "topdown_grid")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    """SQL ``column IN ('a', 'b')`` from a constant list (values are fixed literals)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class ChartState(Base):
    """What the user last looked at for one symbol: timeframe, layout, visible range.

    ``version`` is the optimistic-concurrency token: two tabs saving at once
    cannot silently overwrite each other (the second gets a 409).
    """

    __tablename__ = "chart_states"
    __table_args__ = (
        UniqueConstraint("user_id", "symbol", "exchange", name="uq_chart_states_series"),
        CheckConstraint(_in_list("layout", CHART_LAYOUTS), name="layout"),
        CheckConstraint("version > 0", name="version_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    symbol: Mapped[str] = mapped_column(String(64))
    exchange: Mapped[str] = mapped_column(String(16))
    timeframe: Mapped[str] = mapped_column(String(16))
    layout: Mapped[str] = mapped_column(String(16), default="single", server_default="single")
    visible_from: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    visible_to: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    # Conditional UPDATE on the old version, bumped on every change.
    __mapper_args__: ClassVar[dict[str, Any]] = {"version_id_col": version}

    def __repr__(self) -> str:
        return f"ChartState(symbol={self.symbol!r}, exchange={self.exchange!r})"


class ChartIndicator(Base):
    """An SDK indicator pinned to a symbol's chart.

    ``scope_timeframe`` limits it to one timeframe (null: every timeframe).
    Values are always computed by the SDK on the server; the browser only
    plots them.
    """

    __tablename__ = "chart_indicators"
    __table_args__ = (
        CheckConstraint(_in_list("author", ANNOTATION_AUTHORS), name="author"),
        Index("ix_chart_indicators_series", "user_id", "symbol", "exchange"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    symbol: Mapped[str] = mapped_column(String(64))
    exchange: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(64))
    params: Mapped[Any] = mapped_column(JSON)
    scope_timeframe: Mapped[str | None] = mapped_column(String(16), nullable=True)
    author: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"ChartIndicator(name={self.name!r}, symbol={self.symbol!r})"
