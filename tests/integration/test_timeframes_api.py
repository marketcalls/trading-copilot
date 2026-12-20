"""GET /timeframes (page and JSON) and POST /timeframes/rediscover."""

from __future__ import annotations

import pytest
from fastapi import FastAPI

from app.config import Settings
from app.main import create_app
from app.services.secrets_service import OPENALGO_API_KEY
from tests.conftest import LoggedIn
from tests.fixtures.fake_openalgo import FAKE_API_KEY, FakeOpenAlgo, install_fakes


@pytest.fixture
def fake() -> FakeOpenAlgo:
    return FakeOpenAlgo()


@pytest.fixture
def app(settings: Settings, db_path: object, fake: FakeOpenAlgo) -> FastAPI:
    application = create_app(settings)
    install_fakes(application, fake)
    return application


def _save_key(admin: LoggedIn) -> None:
    app: FastAPI = admin.client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        app.state.secrets_service.put(db, OPENALGO_API_KEY, FAKE_API_KEY)


def test_empty_page_explains_next_step(admin_client: LoggedIn) -> None:
    response = admin_client.client.get("/timeframes")
    assert response.status_code == 200
    assert "No timeframes yet" in response.text
    assert 'aria-current="page"' in response.text


def test_json_before_discovery(admin_client: LoggedIn) -> None:
    data = admin_client.client.get("/timeframes", headers={"Accept": "application/json"}).json()
    assert data["timeframes"] == []
    # Nothing is known before the first discovery, so nothing is reported
    # missing (the same rule as the dashboard and Settings).
    assert data["missing_from_stack"] == []
    assert all(e["available"] is False for e in data["default_stack"])
    assert [e["display"] for e in data["default_stack"]] == ["M", "W", "D", "1H"]


def test_rediscover_redirects_and_fills_page(admin_client: LoggedIn, fake: FakeOpenAlgo) -> None:
    _save_key(admin_client)
    client = admin_client.client
    response = client.post("/timeframes/rediscover", data={"csrf_token": admin_client.csrf})
    assert response.status_code == 303
    assert response.headers["location"] == "/timeframes"
    page = client.get("/timeframes").text
    assert "Discovered 8 broker timeframes; W and M resampled from D." in page
    assert "resampled" in page and "1H" in page

    data = client.get("/timeframes?format=json").json()
    by_code = {row["code"]: row for row in data["timeframes"]}
    assert by_code["W"]["source"] == "resampled" and by_code["W"]["base_code"] == "D"
    assert by_code["1h"]["display"] == "1H"
    assert {"rule_json", "session_anchor"} <= set(by_code["D"])
    assert data["missing_from_stack"] == []
    assert fake.intervals_calls == 1


def test_rediscover_json_and_failure(admin_client: LoggedIn, fake: FakeOpenAlgo) -> None:
    client = admin_client.client
    headers = {"X-CSRF-Token": admin_client.csrf, "Accept": "application/json"}
    missing = client.post("/timeframes/rediscover", headers=headers)
    assert missing.status_code == 502 and missing.json()["error_type"] == "not_configured"

    _save_key(admin_client)
    ok = client.post("/timeframes/rediscover", headers=headers).json()
    assert ok["ok"] and ok["resampled_codes"] == ["W", "M"]

    fake.intervals_queue.append(
        {"status": "error", "message": "timed out", "error_type": "timeout_error"}
    )
    client.post("/timeframes/rediscover", data={"csrf_token": admin_client.csrf})
    assert "Discovery failed (timeout_error)" in client.get("/timeframes").text


def test_rediscover_needs_csrf(admin_client: LoggedIn, fake: FakeOpenAlgo) -> None:
    assert admin_client.client.post("/timeframes/rediscover").status_code == 403
    assert fake.intervals_calls == 0
