"""First-run setup: create the single admin account, exactly once.

The insert is a single ``INSERT ... SELECT ... WHERE NOT EXISTS`` statement,
so two setup requests racing each other cannot both create an admin: SQLite
runs the existence check and the insert under one write lock.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from sqlalchemy import exists, insert, literal, select
from sqlalchemy.orm import Session

from app.core.security import PasswordHasher, validate_new_password
from app.db.base import UTCDateTime, utcnow
from app.db.models import User
from app.db.repositories import users as users_repo

logger = logging.getLogger(__name__)

# Stricter than the generic validate_new_password floor: the admin account
# guards a stored broker API key.
SETUP_MIN_PASSWORD_LENGTH = 12
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{3,64}$")


class SetupAlreadyDoneError(Exception):
    """An admin already exists; setup is closed."""


@dataclass
class SetupValidationError(Exception):
    """Field-level problems with the submitted form (field name -> message)."""

    errors: dict[str, str] = field(default_factory=dict)

    def __str__(self) -> str:
        return "; ".join(f"{name}: {message}" for name, message in self.errors.items())


def validate_username(username: str) -> str | None:
    if not USERNAME_PATTERN.match(username):
        return "Username must be 3 to 64 characters: letters, digits, dot, dash or underscore."
    return None


def validate_setup_password(password: str) -> str | None:
    if len(password) < SETUP_MIN_PASSWORD_LENGTH:
        return f"Password must be at least {SETUP_MIN_PASSWORD_LENGTH} characters."
    return validate_new_password(password)


def validate_setup_form(username: str, password: str, confirm: str) -> dict[str, str]:
    errors: dict[str, str] = {}
    if message := validate_username(username):
        errors["username"] = message
    if message := validate_setup_password(password):
        errors["password"] = message
    elif password != confirm:
        errors["confirm"] = "Passwords do not match."
    return errors


def setup_pending(db: Session) -> bool:
    return not users_repo.any_exist(db)


def create_admin(
    db: Session, hasher: PasswordHasher, *, username: str, password: str, confirm: str
) -> User:
    """Validate the form and create the admin. Commits on success.

    Raises SetupValidationError for bad input and SetupAlreadyDoneError when
    an admin exists already (including one created by a concurrent request).
    """
    username = username.strip()
    errors = validate_setup_form(username, password, confirm)
    if errors:
        raise SetupValidationError(errors)
    if not setup_pending(db):
        raise SetupAlreadyDoneError

    # Hash before taking the write lock: argon2 is deliberately slow.
    password_hash = hasher.hash(password)
    now = utcnow()
    stmt = insert(User).from_select(
        ["username", "password_hash", "created_at", "failed_logins"],
        select(
            literal(username),
            literal(password_hash),
            literal(now, UTCDateTime()),
            literal(0),
        ).where(~exists(select(User.id))),
    )
    result = db.execute(stmt)
    if result.rowcount != 1:
        db.rollback()
        raise SetupAlreadyDoneError
    db.commit()
    user = users_repo.get_by_username(db, username)
    if user is None:  # pragma: no cover - the row was just committed
        raise RuntimeError("admin row missing after insert")
    logger.info("Admin account %s created", user.username)
    return user
