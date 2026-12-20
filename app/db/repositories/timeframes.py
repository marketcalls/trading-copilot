from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import Timeframe


def list_all(db: Session, *, available_only: bool = False) -> list[Timeframe]:
    stmt = select(Timeframe).order_by(Timeframe.sort_order, Timeframe.id)
    if available_only:
        stmt = stmt.where(Timeframe.available.is_(True))
    return list(db.scalars(stmt))


def get_by_code(db: Session, code: str) -> Timeframe | None:
    return db.scalar(select(Timeframe).where(Timeframe.code == code))


def upsert(
    db: Session,
    code: str,
    *,
    display: str,
    unit: str,
    multiplier: int,
    source: str,
    base_code: str | None = None,
    rule_json: Any | None = None,
    session_anchor: str | None = None,
    sort_order: int = 0,
    available: bool = True,
) -> Timeframe:
    """Insert or update the row for ``code``. ``discovered_at`` is refreshed."""
    row = get_by_code(db, code)
    if row is None:
        row = Timeframe(code=code)
        db.add(row)
    row.display = display
    row.unit = unit
    row.multiplier = multiplier
    row.source = source
    row.base_code = base_code
    row.rule_json = rule_json
    row.session_anchor = session_anchor
    row.sort_order = sort_order
    row.available = available
    row.discovered_at = utcnow()
    db.flush()
    return row


def mark_unavailable_except(db: Session, source: str, keep_codes: Iterable[str]) -> int:
    """Mark rows of ``source`` whose code is not in ``keep_codes`` unavailable.

    Rows are kept rather than deleted so cached bars and saved stacks that
    reference them still resolve to a label. Returns the number of rows changed.
    """
    keep = list(keep_codes)
    stmt = (
        update(Timeframe)
        .where(Timeframe.source == source, Timeframe.available.is_(True))
        .values(available=False)
    )
    if keep:
        stmt = stmt.where(Timeframe.code.not_in(keep))
    result = db.execute(stmt)
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
