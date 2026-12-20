"""Per-symbol chart state: timeframe, layout and visible range, with a version.

A symbol never opened has a default state with version 0. A save must send
the version it last read; a stale one is a 409 that carries the current
state, so a second tab cannot silently undo the first tab's change.
"""

from __future__ import annotations

from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.db.base import utcnow
from app.db.models import ChartState
from app.db.models.chart import CHART_LAYOUTS
from app.services.chart.common import series_identity, timeframe_code, version_number
from app.services.chart.errors import ChartValidationError, VersionConflictError

DEFAULT_TIMEFRAME: Final = "D"
DEFAULT_LAYOUT: Final = "single"
MAX_EPOCH: Final = 4_102_444_800
# Marks "not given" so that an explicit null visible range can clear it.
_UNSET: Final = object()


def _row(db: Session, user_id: int, symbol: str, exchange: str) -> ChartState | None:
    return db.scalar(
        select(ChartState).where(
            ChartState.user_id == user_id,
            ChartState.symbol == symbol,
            ChartState.exchange == exchange,
        )
    )


def _to_dict(symbol: str, exchange: str, row: ChartState | None) -> dict[str, Any]:
    if row is None:
        return {
            "symbol": symbol,
            "exchange": exchange,
            "timeframe": DEFAULT_TIMEFRAME,
            "layout": DEFAULT_LAYOUT,
            "visible_range": {"from": None, "to": None},
            "version": 0,
            "updated_at": None,
        }
    return {
        "symbol": row.symbol,
        "exchange": row.exchange,
        "timeframe": row.timeframe,
        "layout": row.layout,
        "visible_range": {"from": row.visible_from, "to": row.visible_to},
        "version": row.version,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def get_state(db: Session, user_id: int, symbol: Any, exchange: Any) -> dict[str, Any]:
    sym, ex = series_identity(symbol, exchange)
    return _to_dict(sym, ex, _row(db, user_id, sym, ex))


def _bound(value: Any, what: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_EPOCH:
        raise ChartValidationError(f"visible_range.{what} must be epoch seconds or null")
    return value


def _visible_range(value: Any) -> tuple[int | None, int | None]:
    if value is None:
        return None, None
    if not isinstance(value, dict):
        raise ChartValidationError("visible_range must be an object {from, to} or null")
    start, end = _bound(value.get("from"), "from"), _bound(value.get("to"), "to")
    if start is not None and end is not None and start > end:
        raise ChartValidationError("visible_range.from must not be after visible_range.to")
    return start, end


def save_state(
    db: Session,
    user_id: int,
    symbol: Any,
    exchange: Any,
    *,
    version: Any,
    timeframe: Any = None,
    layout: Any = None,
    visible_range: Any = _UNSET,
) -> dict[str, Any]:
    """Store the fields given; raises VersionConflictError on a stale version."""
    sym, ex = series_identity(symbol, exchange)
    expected = version_number(version)
    tf = timeframe_code(timeframe) if timeframe is not None else None
    if layout is not None and layout not in CHART_LAYOUTS:
        raise ChartValidationError(f"layout must be one of {', '.join(CHART_LAYOUTS)}")
    bounds = _visible_range(visible_range) if visible_range is not _UNSET else None

    row = _row(db, user_id, sym, ex)
    current = row.version if row is not None else 0
    if expected != current:
        raise VersionConflictError(
            f"chart state changed (version {current}, request had {expected})",
            current=_to_dict(sym, ex, row),
        )
    if row is None:
        row = ChartState(
            user_id=user_id,
            symbol=sym,
            exchange=ex,
            timeframe=DEFAULT_TIMEFRAME,
            layout=DEFAULT_LAYOUT,
        )
        db.add(row)
    if tf is not None:
        row.timeframe = tf
    if layout is not None:
        row.layout = layout
    if bounds is not None:
        row.visible_from, row.visible_to = bounds
    row.updated_at = utcnow()
    try:
        db.commit()
    except (StaleDataError, IntegrityError):
        # Another tab saved first (an UPDATE on an old version, or a second
        # INSERT of the same symbol).
        db.rollback()
        raise VersionConflictError(
            "chart state changed while saving", current=get_state(db, user_id, sym, ex)
        ) from None
    return _to_dict(sym, ex, row)
