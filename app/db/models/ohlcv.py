"""OHLCV cache tables.

All timestamps are integer epoch seconds in UTC (``ts``, ``start_ts``,
``end_ts``), matching the chart's ``Bar.time`` so no conversion is needed on
the way out.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Float, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, utcnow


class OhlcvBar(Base):
    __tablename__ = "ohlcv_bars"

    symbol: Mapped[str] = mapped_column(String(64), primary_key=True)
    exchange: Mapped[str] = mapped_column(String(16), primary_key=True)
    interval: Mapped[str] = mapped_column(String(16), primary_key=True)
    ts: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    # Float because crypto volumes are fractional.
    volume: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    oi: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class OhlcvCoverage(Base):
    """A closed range [start_ts, end_ts] known to be fetched for one series.

    ``is_final`` is false for the tail (today and the last session), which is
    refetched once stale, and for an interior range that came back empty,
    which is retried after a day; final spans are not refetched (a sentinel
    overlap on refetches catches adjusted history instead).
    """

    __tablename__ = "ohlcv_coverage"
    __table_args__ = (
        CheckConstraint("end_ts >= start_ts", name="range_order"),
        Index("ix_ohlcv_coverage_key", "symbol", "exchange", "interval", "start_ts"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(64))
    exchange: Mapped[str] = mapped_column(String(16))
    interval: Mapped[str] = mapped_column(String(16))
    start_ts: Mapped[int] = mapped_column(BigInteger)
    end_ts: Mapped[int] = mapped_column(BigInteger)
    is_final: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    fetched_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class FetchLog(Base):
    """One row per OpenAlgo history call, for auditing.

    ``request_id`` is the server-generated id of the HTTP request that caused
    the call (also in the log lines), a deliberate addition to the design's
    table. ``status`` "adjusted" marks a refetch that found the broker had
    adjusted past prices and reset the instrument's cache.
    """

    __tablename__ = "fetch_log"
    __table_args__ = (
        Index("ix_fetch_log_at", "at"),
        Index("ix_fetch_log_request_id", "request_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    symbol: Mapped[str] = mapped_column(String(64))
    exchange: Mapped[str] = mapped_column(String(16))
    interval: Mapped[str] = mapped_column(String(16))
    start_ts: Mapped[int] = mapped_column(BigInteger)
    end_ts: Mapped[int] = mapped_column(BigInteger)
    rows: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # "ok", "no_data", "error" or "adjusted"; error_type carries the
    # GatewayError type.
    status: Mapped[str] = mapped_column(String(16))
    error_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
