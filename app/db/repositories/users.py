from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.base import utcnow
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


def record_login_failure(db: Session, user: User, locked_until: datetime | None = None) -> int:
    """Increment the failure counter and optionally lock. Returns the new count."""
    user.failed_logins = (user.failed_logins or 0) + 1
    if locked_until is not None:
        user.locked_until = locked_until
    db.flush()
    return user.failed_logins
