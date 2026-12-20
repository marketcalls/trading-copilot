"""Persistence for the indicator catalogue (table ``indicators``)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import Indicator


def list_all(db: Session, *, category: str | None = None) -> list[Indicator]:
    stmt = select(Indicator).order_by(Indicator.category, Indicator.name)
    if category is not None:
        stmt = stmt.where(Indicator.category == category)
    return list(db.scalars(stmt))


def get_by_name(db: Session, name: str) -> Indicator | None:
    return db.scalar(select(Indicator).where(Indicator.name == name))


def replace_all(db: Session, rows: Iterable[Mapping[str, Any]]) -> int:
    """Upsert every row by name and delete rows whose name is not given.

    The caller commits. Returns the number of rows written.
    """
    existing = {row.name: row for row in db.scalars(select(Indicator))}
    now = utcnow()
    names: list[str] = []
    for values in rows:
        name = str(values["name"])
        names.append(name)
        row = existing.get(name)
        if row is None:
            row = Indicator(name=name)
            db.add(row)
        for key, value in values.items():
            if key != "name":
                setattr(row, key, value)
        row.built_at = now
    stale = set(existing) - set(names)
    if stale:
        # The SDK no longer offers these methods: keeping them would let the
        # agent pick an indicator that can only fail.
        db.execute(delete(Indicator).where(Indicator.name.in_(stale)))
    db.flush()
    return len(names)
