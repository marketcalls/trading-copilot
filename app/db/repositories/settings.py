from __future__ import annotations

from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import AppSetting


def get_value(db: Session, key: str) -> Any | None:
    """Raw JSON value for ``key``, or None if unset."""
    row = db.get(AppSetting, key)
    return None if row is None else row.value_json


def get_row(db: Session, key: str) -> AppSetting | None:
    return db.get(AppSetting, key)


def all_values(db: Session) -> dict[str, Any]:
    return {row.key: row.value_json for row in db.scalars(select(AppSetting))}


def set_value(db: Session, key: str, value: Any) -> AppSetting:
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key, value_json=value)
        db.add(row)
    else:
        row.value_json = value
        # JSON columns do not track in-place mutation; set updated_at
        # explicitly so an equal-looking value still bumps the timestamp.
        row.updated_at = utcnow()
    db.flush()
    return row


def delete_value(db: Session, key: str) -> bool:
    result = db.execute(delete(AppSetting).where(AppSetting.key == key))
    return bool(result.rowcount)  # type: ignore[attr-defined]
