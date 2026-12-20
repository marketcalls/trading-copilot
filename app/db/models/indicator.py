"""The indicator catalogue: one row per public method of ``openalgo.ta``.

Rows are rebuilt from the SDK (``inspect.signature``) plus the curated
app/data/indicator_meta.json by app/services/indicator_catalog.py at startup
and on demand. They are a cache of that build, not user data: a rebuild
replaces every row, and a method the SDK dropped is deleted.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Boolean, CheckConstraint, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, utcnow

# The nine groups of docs/phase0-research.md, section b2. Kept here (and
# frozen again in migration 0003) so the CHECK constraint and the catalogue
# builder agree on one list.
INDICATOR_CATEGORIES: tuple[str, ...] = (
    "trend",
    "momentum",
    "volatility",
    "volume",
    "oscillators",
    "directional",
    "statistics",
    "price_transform",
    "helpers",
)
INDICATOR_PLOTS: tuple[str, ...] = ("overlay", "pane")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    """SQL ``column IN ('a', 'b')`` from a constant list (values are fixed literals)."""
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Indicator(Base):
    """One catalogue entry.

    ``inputs_json`` maps SDK argument names to data roles (open, high, low,
    close, volume, time, close2 or series); ``params_json`` lists the
    parameters a caller may set, with type, default, bounds and enum;
    ``outputs_json`` names the returned series in order. ``meta_json`` holds
    the rest (warm-up expression, conditional outputs, notes, value range).
    ``available`` is the result of the startup self-test on synthetic data.
    """

    __tablename__ = "indicators"
    __table_args__ = (
        CheckConstraint(_in_list("category", INDICATOR_CATEGORIES), name="category"),
        CheckConstraint(_in_list("plot", INDICATOR_PLOTS), name="plot"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    category: Mapped[str] = mapped_column(String(32))
    display_name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(Text)
    plot: Mapped[str] = mapped_column(String(16))
    inputs_json: Mapped[Any] = mapped_column(JSON)
    params_json: Mapped[Any] = mapped_column(JSON)
    outputs_json: Mapped[Any] = mapped_column(JSON)
    meta_json: Mapped[Any] = mapped_column(JSON)
    warmup_default: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    available: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    unavailable_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    sdk_version: Mapped[str] = mapped_column(String(32))
    built_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)

    def __repr__(self) -> str:
        return f"Indicator(name={self.name!r}, available={self.available!r})"
