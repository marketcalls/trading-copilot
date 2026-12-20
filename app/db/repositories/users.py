from __future__ import annotations

from datetime import datetime

from sqlalchemy import case, func, literal, select, update
from sqlalchemy.orm import Session

from app.db.base import UTCDateTime, utcnow
from app.db.models import User


def count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(User)) or 0


def any_exist(db: Session) -> bool:
    return db.scalar(select(User.id).limit(1)) is not None


def get(db: Session, user_id: int) -> User | None:
    return db.get(User, user_id)


def get_by_username(db: Session, username: str) -> User | None:
    return db.scalar(select(User).where(User.username == username))


def first(db: Session) -> User | None:
    return db.scalar(select(User).order_by(User.id).limit(1))


def create(db: Session, username: str, password_hash: str) -> User:
    user = User(username=username, password_hash=password_hash, failed_logins=0)
    db.add(user)
    db.flush()
    return user


def set_password_hash(db: Session, user: User, password_hash: str) -> None:
    user.password_hash = password_hash
    db.flush()


def record_login_success(db: Session, user: User, at: datetime | None = None) -> None:
    user.last_login_at = at or utcnow()
    user.failed_logins = 0
    user.locked_until = None
    db.flush()


def record_login_failure(
    db: Session, user_id: int, *, max_failures: int, lock_until: datetime
) -> tuple[int, datetime | None]:
    """Count one failed login atomically and lock once ``max_failures`` is reached.

    The increment and the lock decision happen in one UPDATE ... RETURNING,
    so concurrent attempts (sync routes run in a thread pool, and a second
    process could share the DB) can never read the same count and each write
    count + 1. Returns the new (failed_logins, locked_until).
    """
    stmt = (
        update(User)
        .where(User.id == user_id)
        .values(
            failed_logins=User.failed_logins + 1,
            locked_until=case(
                # Typed bind so the aware datetime is stored as naive UTC.
                (User.failed_logins + 1 >= max_failures, literal(lock_until, UTCDateTime())),
                else_=User.locked_until,
            ),
        )
        .returning(User.failed_logins, User.locked_until)
        .execution_options(synchronize_session=False)
    )
    row = db.execute(stmt).one()
    db.flush()
    return int(row[0]), row[1]


def clear_expired_lock(db: Session, user_id: int, now: datetime) -> bool:
    """Reset the counter once a lock has run out, so a new window starts at 0.

    Without this, one failure after expiry would lock again straight away and
    a guesser sending one wrong password per lock period would keep the owner
    out for good. Returns True if a lock was cleared.
    """
    stmt = (
        update(User)
        .where(User.id == user_id, User.locked_until.is_not(None), User.locked_until <= now)
        .values(failed_logins=0, locked_until=None)
        .execution_options(synchronize_session=False)
    )
    return bool(db.execute(stmt).rowcount)  # type: ignore[attr-defined]


def unlock(db: Session, username: str | None = None) -> int:
    """Clear failures and locks (all users, or one). For scripts/unlock_admin.py."""
    stmt = update(User).values(failed_logins=0, locked_until=None)
    if username is not None:
        stmt = stmt.where(User.username == username)
    return int(db.execute(stmt.execution_options(synchronize_session=False)).rowcount or 0)  # type: ignore[attr-defined]


def bump_session_epoch(db: Session, user_id: int) -> None:
    """Invalidate every session cookie issued to this user so far."""
    db.execute(
        update(User)
        .where(User.id == user_id)
        .values(session_epoch=User.session_epoch + 1)
        .execution_options(synchronize_session=False)
    )
