"""POST /settings/openalgo/test and /settings/openalgo/probe with a fake SDK."""

from __future__ import annotations

import pytest
from fastapi import FastAPI

from app.config import Settings
from app.db.repositories import timeframes as timeframes_repo
from app.main import create_app
from app.services.secrets_service import OPENALGO_API_KEY
from tests.conftest import LoggedIn
from tests.fixtures.fake_openalgo import FAKE_API_KEY, FakeFactory, FakeOpenAlgo, install_fakes


@pytest.fixture
def fake() -> FakeOpenAlgo:
    return FakeOpenAlgo()


@pytest.fixture
def app(settings: Settings, db_path: object, fake: FakeOpenAlgo) -> FastAPI:
    application = create_app(settings)
    application.state.fake_factory = install_fakes(application, fake)
    return application


def save_key(app: FastAPI, value: str = FAKE_API_KEY) -> None:
    with app.state.session_factory() as db:
        app.state.secrets_service.put(db, OPENALGO_API_KEY, value)


def _post(admin: LoggedIn, path: str = "/settings/openalgo/test") -> str:
    response = admin.client.post(path, headers={"X-CSRF-Token": admin.csrf, "HX-Request": "true"})
    assert response.status_code == 200, response.text
    return response.text


def test_without_key_says_so_and_records(admin_client: LoggedIn, fake: FakeOpenAlgo) -> None:
    html = _post(admin_client)
    assert 'id="conn-result"' in html
    assert "No API key saved" in html and "not_configured" in html
    assert fake.intervals_calls == 0
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        check = app.state.settings_service.get(db, "last_connection_check")
    assert check is not None and check.ok is False and check.error_type == "not_configured"


def test_success_shows_groups_and_fills_timeframes(
    admin_client: LoggedIn, fake: FakeOpenAlgo
) -> None:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    save_key(app)
    html = _post(admin_client)
    assert "Connected to OpenAlgo" in html
    assert "1H" in html and "30m" in html
    assert "W and M resampled from D" in html
    assert FAKE_API_KEY not in html
    assert fake.intervals_calls == 1 and fake.history_calls == []

    with app.state.session_factory() as db:
        codes = {row.code: row.source for row in timeframes_repo.list_all(db)}
        check = app.state.settings_service.get(db, "last_connection_check")
    assert codes["1h"] == "broker" and codes["W"] == "resampled"
    assert check.ok and check.details["groups"]["days"] == ["D"]
    assert FAKE_API_KEY not in check.model_dump_json()


def test_failure_shows_error_type_and_message(admin_client: LoggedIn, fake: FakeOpenAlgo) -> None:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    save_key(app)
    fake.intervals_queue.append(
        {
            "status": "error",
            "message": "Failed to connect to the server. Please check if the server is running.",
            "error_type": "connection_error",
        }
    )
    html = _post(admin_client)
    assert "Connection failed" in html and "connection_error" in html
    assert "Is OpenAlgo running" in html
    with app.state.session_factory() as db:
        assert timeframes_repo.list_all(db) == []


def test_api_error_for_bad_key(admin_client: LoggedIn, fake: FakeOpenAlgo) -> None:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    save_key(app)
    fake.intervals_queue.append(
        {"status": "error", "message": "Invalid openalgo apikey", "error_type": "api_error"}
    )
    html = _post(admin_client)
    assert "api_error" in html and "Invalid openalgo apikey" in html


def test_history_probe_returns_last_ten_sessions(
    admin_client: LoggedIn, fake: FakeOpenAlgo
) -> None:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    save_key(app)
    html = _post(admin_client, "/settings/openalgo/probe")
    assert 'id="conn-probe"' in html and "History OK" in html
    assert html.count("<tr>") == 11  # header plus 10 sessions
    assert len(fake.history_calls) == 1 and fake.history_calls[0].interval == "D"
    assert fake.intervals_calls == 0


def test_history_probe_failure(admin_client: LoggedIn, fake: FakeOpenAlgo) -> None:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    save_key(app)
    fake.queue_error("api_error", "Symbol not found")
    html = _post(admin_client, "/settings/openalgo/probe")
    assert "History probe failed" in html and "Symbol not found" in html


def test_csrf_required(admin_client: LoggedIn, fake: FakeOpenAlgo) -> None:
    response = admin_client.client.post("/settings/openalgo/test")
    assert response.status_code == 403
    assert fake.intervals_calls == 0


def test_requires_login(client: object, fake: FakeOpenAlgo) -> None:
    response = client.post("/settings/openalgo/test")  # type: ignore[attr-defined]
    assert response.status_code in (303, 401, 403)
    assert fake.intervals_calls == 0


def test_key_or_host_change_rebuilds_client(admin_client: LoggedIn, fake: FakeOpenAlgo) -> None:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    factory: FakeFactory = app.state.fake_factory
    save_key(app)
    _post(admin_client)
    _post(admin_client)
    assert len(factory.builds) == 1

    save_key(app, "another-fake-key-for-tests")
    assert fake.closed == 1
    _post(admin_client)
    assert len(factory.builds) == 2 and factory.key_changes == 1

    with app.state.session_factory() as db:
        app.state.settings_service.set(db, "openalgo_host", "http://127.0.0.1:5055")
    # The stored key is bound to the old host, so it is not sent to the new one.
    html = _post(admin_client)
    assert "key_unavailable" in html
    assert factory.builds[-1] == "http://127.0.0.1:5000"

    with app.state.session_factory() as db:
        app.state.secrets_service.put(
            db, OPENALGO_API_KEY, FAKE_API_KEY, context="http://127.0.0.1:5055"
        )
    _post(admin_client)
    assert factory.builds[-1] == "http://127.0.0.1:5055"


def test_legacy_unbound_key_is_rebound_to_current_host(
    admin_client: LoggedIn, fake: FakeOpenAlgo
) -> None:
    """A v1 token from before host binding is read once and re-sealed as v2."""
    from app.db.repositories import secrets as secrets_repo

    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    save_key(app)  # no context: the pre-binding v1 format
    with app.state.session_factory() as db:
        row = secrets_repo.get_by_name(db, OPENALGO_API_KEY)
        assert row is not None and row.ciphertext.startswith("v1:")
    assert "Connected to OpenAlgo" in _post(admin_client)
    with app.state.session_factory() as db:
        row = secrets_repo.get_by_name(db, OPENALGO_API_KEY)
        assert row is not None and row.ciphertext.startswith("v2:")
        assert (
            app.state.secrets_service.get(db, OPENALGO_API_KEY, context="http://127.0.0.1:5000")
            == FAKE_API_KEY
        )
