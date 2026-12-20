"""Raw access to sealed secrets. Use app.services.secrets_service instead.

This module only moves ciphertext around; it never sees plaintext.
"""

from __future__ import annotations

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.db.base import utcnow
from app.db.models import Secret


def get_by_name(db: Session, name: str) -> Secret | None:
    return db.scalar(select(Secret).where(Secret.name == name))


def list_all(db: Session) -> list[Secret]:
    return list(db.scalars(select(Secret).order_by(Secret.name)))


def upsert(db: Session, name: str, *, ciphertext: str, kid: str, fingerprint: str) -> Secret:
    row = get_by_name(db, name)
    if row is None:
        row = Secret(name=name, ciphertext=ciphertext, kid=kid, fingerprint=fingerprint)
        db.add(row)
    else:
        row.ciphertext = ciphertext
        row.kid = kid
        row.fingerprint = fingerprint
        row.updated_at = utcnow()
        # A replaced key has never been used yet.
        row.last_used_at = None
    db.flush()
    return row


def replace_if(
    db: Session, name: str, *, expected: str, ciphertext: str, kid: str, fingerprint: str
) -> bool:
    """Replace the row's ciphertext only while it still holds ``expected``.

    One UPDATE statement, so another writer that changed the row since it was
    read is never overwritten (compare-and-swap). Does not commit.
    """
    result = db.execute(
        update(Secret)
        .where(Secret.name == name, Secret.ciphertext == expected)
        .values(
            ciphertext=ciphertext,
            kid=kid,
            fingerprint=fingerprint,
            updated_at=utcnow(),
            last_used_at=None,
        )
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


def delete_if(db: Session, name: str, *, expected: str) -> bool:
    """Delete the row only while it still holds ``expected``. Does not commit."""
    result = db.execute(
        delete(Secret).where(Secret.name == name, Secret.ciphertext == expected)
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


def delete_by_name(db: Session, name: str) -> bool:
    result = db.execute(delete(Secret).where(Secret.name == name))
    return bool(result.rowcount)  # type: ignore[attr-defined]


def touch_last_used(db: Session, name: str) -> None:
    row = get_by_name(db, name)
    if row is not None:
        row.last_used_at = utcnow()
        db.flush()
