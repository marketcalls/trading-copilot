"""Shared fixtures.

Every test runs against a temp data dir with throwaway random keys injected
through the environment; the real .env is never read (``_env_file=None``).
A migrated template database is built once per session and copied for each
test, so tests get a fresh schema without paying for Alembic every time.
"""

from __future__ import annotations

import base64
import os
import shutil
import socket
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.core.csrf import new_csrf_token
from app.core.security import PasswordHasher
from app.core.sessions import KEY_CSRF, KEY_EPOCH, KEY_ISSUED_AT, KEY_USER_ID, SESSION_COOKIE
from app.db import migrations
from app.db.models import User
from app.db.repositories import users as users_repo
from app.db.session import make_engine, make_session_factory
from app.main import create_app

TEST_ADMIN_USERNAME = "admin"
TEST_ADMIN_PASSWORD = "correct-horse-battery"  # throwaway, test-only


def _random_b64(num_bytes: int = 32) -> str:
    return base64.b64encode(os.urandom(num_bytes)).decode("ascii")


# One set of random keys per test session: never real, never written to disk.
_TEST_KEYS = {
    "COPILOT_ENCRYPTION_KEY": _random_b64(32),
    "COPILOT_PEPPER": _random_b64(32),
    "COPILOT_SALT": _random_b64(32),
}


# Names a test may resolve. "0.0.0.0" is resolved (never bound) when a local
# server asks for the wildcard address; it cannot reach another machine.
_LOCAL_NAMES = frozenset({"127.0.0.1", "::1", "localhost", "0.0.0.0", ""})  # noqa: S104


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse to resolve any host but this computer.

    Tests must never reach the network; background work (a model list
    refresh after a key is saved or a sign-in finishes) makes an accident
    easy, so the resolver itself refuses. In-memory transports and respx
    never resolve names and are unaffected.
    """
    real = socket.getaddrinfo

    def guarded(host: object, *args: object, **kwargs: object) -> object:
        name = host.decode() if isinstance(host, bytes) else str(host or "")
        if name.lower() not in _LOCAL_NAMES:
            raise OSError(f"tests must not reach the network (tried to resolve {name})")
        return real(host, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", guarded)


@pytest.fixture
def test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Inject COPILOT_* variables for a temp data dir; returns them."""
    for name in list(os.environ):
        if name.startswith("COPILOT_"):
            monkeypatch.delenv(name, raising=False)
    env = {
        **_TEST_KEYS,
        "COPILOT_HOST": "127.0.0.1",
        "COPILOT_PORT": "8100",
        "COPILOT_DATA_DIR": str(tmp_path / "data"),
        "COPILOT_LOG_LEVEL": "WARNING",
        "COPILOT_AUTO_MIGRATE": "false",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return env


@pytest.fixture
def settings(test_env: dict[str, str]) -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.fixture(scope="session")
def template_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A database migrated to head once per session."""
    path = tmp_path_factory.mktemp("template") / "copilot.db"
    engine = make_engine(path)
    try:
        migrations.upgrade(engine)
        # Fold the WAL into the main file so a plain file copy is complete.
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        engine.dispose()
    return path


@pytest.fixture
def db_path(settings: Settings, template_db: Path) -> Path:
    settings.resolved_data_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(template_db, settings.db_path)
    return settings.db_path


@pytest.fixture
def engine(db_path: Path) -> Iterator[Engine]:
    eng = make_engine(db_path)
    yield eng
    eng.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(engine)


@pytest.fixture
def db(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def app(settings: Settings, db_path: Path) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    # base_url uses 127.0.0.1 so cookies behave as on the real loopback bind.
    with TestClient(app, base_url="http://127.0.0.1:8100", follow_redirects=False) as c:
        yield c


@pytest.fixture
def make_client(settings: Settings, db_path: Path) -> Iterator[object]:
    """Factory for extra clients (for example to test with a fresh cookie jar)."""
    clients: list[TestClient] = []

    def factory(app: FastAPI | None = None) -> TestClient:
        c = TestClient(
            app or create_app(settings), base_url="http://127.0.0.1:8100", follow_redirects=False
        )
        c.__enter__()
        clients.append(c)
        return c

    yield factory
    for c in clients:
        c.__exit__(None, None, None)


def create_admin(
    db: Session,
    hasher: PasswordHasher,
    username: str = TEST_ADMIN_USERNAME,
    password: str = TEST_ADMIN_PASSWORD,
) -> User:
    user = users_repo.create(db, username, hasher.hash(password))
    db.commit()
    return user


def login_as(client: TestClient, user_id: int, epoch: int = 0) -> str:
    """Give ``client`` an authenticated session cookie; returns its CSRF token.

    This bypasses the /login route on purpose so foundation tests do not
    depend on the auth feature. Auth tests should exercise the real form.
    """
    app: FastAPI = client.app  # type: ignore[assignment]
    csrf = new_csrf_token()
    cookie = app.state.session_serializer.dumps(
        {KEY_USER_ID: user_id, KEY_EPOCH: epoch, KEY_ISSUED_AT: int(time.time()), KEY_CSRF: csrf}
    )
    client.cookies.set(SESSION_COOKIE, cookie)
    return csrf


@dataclass(frozen=True)
class LoggedIn:
    client: TestClient
    user: User
    csrf: str


@pytest.fixture
def admin_client(client: TestClient) -> LoggedIn:
    """A client logged in as a freshly created admin."""
    app: FastAPI = client.app  # type: ignore[assignment]
    with app.state.session_factory() as session:
        user = create_admin(session, app.state.password_hasher)
    csrf = login_as(client, user.id)
    return LoggedIn(client=client, user=user, csrf=csrf)
