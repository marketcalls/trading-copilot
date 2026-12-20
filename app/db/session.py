"""SQLite engine and session factory.

Pragmas are applied on every new connection because SQLite does not persist
foreign_keys or busy_timeout across connections:
- WAL lets the web request threads read while a fetch job writes.
- foreign_keys=ON makes declared foreign keys actually enforced.
- busy_timeout makes a writer wait briefly instead of failing at once with
  "database is locked" when two requests write together.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

BUSY_TIMEOUT_MS = 5000


def _apply_pragmas(dbapi_connection: Any, _record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        # NORMAL is durable across app crashes in WAL mode and much faster
        # than FULL for bulk bar upserts.
        cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


def sqlite_url(db_path: Path) -> str:
    return f"sqlite:///{db_path.as_posix()}"


def make_engine(db_path: Path, *, echo: bool = False) -> Engine:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        sqlite_url(db_path),
        echo=echo,
        # FastAPI runs sync dependencies in a threadpool, so a connection may
        # be used from a thread other than the one that opened it.
        connect_args={"check_same_thread": False, "timeout": BUSY_TIMEOUT_MS / 1000},
    )
    event.listen(engine, "connect", _apply_pragmas)
    return engine


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    # expire_on_commit=False lets routes keep using loaded objects (for
    # rendering) after a service commits.
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
