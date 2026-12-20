"""GET /api/bars, GET /api/coverage and the Data check page, with a fake SDK."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.adapters.openalgo.exchanges import ist_date
from app.config import Settings
from app.db.models import FetchLog
from app.main import create_app
from app.services.secrets_service import OPENALGO_API_KEY
from tests.conftest import LoggedIn
from tests.fixtures.fake_openalgo import FAKE_API_KEY, FakeOpenAlgo, install_fakes

PARAMS = {
    "symbol": "RELIANCE",
    "exchange": "NSE",
    "interval": "D",
    "from": "2026-11-02",
    "to": "2026-12-16",
}


@pytest.fixture
def fake() -> FakeOpenAlgo:
    return FakeOpenAlgo()


@pytest.fixture
def app(settings: Settings, db_path: object, fake: FakeOpenAlgo) -> FastAPI:
    application = create_app(settings)
    install_fakes(application, fake)
    return application


@pytest.fixture
def admin(admin_client: LoggedIn) -> LoggedIn:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        app.state.secrets_service.put(db, OPENALGO_API_KEY, FAKE_API_KEY)
    return admin_client


def _stats(header: str) -> dict[str, int]:
    return {k.strip(): int(v) for k, v in (part.split("=") for part in header.split(";"))}


def test_bars_then_repeat_makes_zero_sdk_calls(admin: LoggedIn, fake: FakeOpenAlgo) -> None:
    first = admin.client.get("/api/bars", params=PARAMS)
    assert first.status_code == 200
    bars = first.json()
    assert bars and set(bars[0]) == {"time", "open", "high", "low", "close", "volume", "oi"}
    times = [b["time"] for b in bars]
    assert times == sorted(set(times)) and all(isinstance(t, int) for t in times)
    assert _stats(first.headers["x-cache-stats"])["calls"] == 1

    second = admin.client.get("/api/bars", params=PARAMS)
    assert second.json() == bars
    stats = _stats(second.headers["x-cache-stats"])
    assert stats["calls"] == 0 and stats["hits"] == len(bars)
    assert len(fake.history_calls) == 1


def test_wider_range_fetches_only_missing_part(admin: LoggedIn, fake: FakeOpenAlgo) -> None:
    admin.client.get("/api/bars", params=PARAMS)
    wider = admin.client.get("/api/bars", params={**PARAMS, "from": "2026-10-01"})
    assert _stats(wider.headers["x-cache-stats"])["calls"] == 1
    last = fake.history_calls[-1]
    assert (last.start_date, last.end_date) == (date(2026, 10, 1), date(2026, 11, 1))


def test_epoch_bounds_and_weekly_resampled(admin: LoggedIn, fake: FakeOpenAlgo) -> None:
    response = admin.client.get(
        "/api/bars",
        params={
            "symbol": "reliance",
            "exchange": "NSE",
            "interval": "W",
            "from": "1764700000",
            "to": "1765900000",
        },
    )
    assert response.status_code == 200
    assert response.headers["x-bars-source"] == "resampled"
    assert all(ist_date(b["time"]).weekday() == 0 for b in response.json())
    assert {c.interval for c in fake.history_calls} == {"D"}


def test_no_data_gap_recorded(admin: LoggedIn, fake: FakeOpenAlgo) -> None:
    weekend = {**PARAMS, "from": "2026-12-12", "to": "2026-12-13"}
    assert admin.client.get("/api/bars", params=weekend).json() == []
    again = admin.client.get("/api/bars", params=weekend)
    assert _stats(again.headers["x-cache-stats"])["calls"] == 0
    coverage = admin.client.get("/api/coverage", params=PARAMS).json()
    assert coverage["spans"][0]["start_date"] == "2026-12-12"
    assert coverage["spans"][0]["is_final"] is True


def test_429_and_busy_are_retried(admin: LoggedIn, fake: FakeOpenAlgo) -> None:
    fake.queue_error("http_error", "HTTP 429: Too Many Requests", code=429)
    fake.queue_error("api_error", "Broker is busy, try again")
    response = admin.client.get("/api/bars", params=PARAMS)
    assert response.status_code == 200 and response.json()
    assert len(fake.history_calls) == 3
    assert _stats(response.headers["x-cache-stats"])["calls"] == 1


def test_gateway_failure_is_502_and_logged(admin: LoggedIn, fake: FakeOpenAlgo) -> None:
    fake.queue_error("connection_error", "Failed to connect to the server.")
    response = admin.client.get("/api/bars", params=PARAMS)
    assert response.status_code == 502
    assert response.json()["error_type"] == "connection_error"
    app: FastAPI = admin.client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        entry = db.scalars(select(FetchLog)).one()
    assert entry.status == "error" and entry.request_id


def test_without_key_is_502_not_configured(admin_client: LoggedIn, fake: FakeOpenAlgo) -> None:
    response = admin_client.client.get("/api/bars", params=PARAMS)
    assert response.status_code == 502
    assert response.json()["error_type"] == "not_configured"


@pytest.mark.parametrize(
    "override",
    [
        {"exchange": "NASDAQ"},
        {"interval": "7m"},
        {"symbol": "BAD SYMBOL"},
        {"from": "2026-13-01"},
        {"from": "yesterday"},
        {"from": "2026-12-16", "to": "2026-12-01"},
    ],
)
def test_invalid_requests_are_400(
    admin: LoggedIn, fake: FakeOpenAlgo, override: dict[str, Any]
) -> None:
    response = admin.client.get("/api/bars", params={**PARAMS, **override})
    assert response.status_code == 400
    assert response.json()["error_type"] == "invalid_request"
    assert fake.history_calls == []


def test_api_requires_login(client: Any, fake: FakeOpenAlgo) -> None:
    from tests.conftest import create_admin

    app: FastAPI = client.app
    with app.state.session_factory() as db:
        create_admin(db, app.state.password_hasher)
    response = client.get("/api/bars", params=PARAMS)
    assert response.status_code in (401, 303)
    assert fake.history_calls == []
    assert client.get("/api/coverage", params=PARAMS).status_code in (401, 303)


def test_coverage_endpoint(admin: LoggedIn) -> None:
    admin.client.get("/api/bars", params=PARAMS)
    data = admin.client.get("/api/coverage", params=PARAMS).json()
    assert data["symbol"] == "RELIANCE" and data["interval"] == "D"
    assert data["bar_count"] > 0
    assert [s["is_final"] for s in data["spans"]] == [True, False]
    assert data["spans"][-1]["end_date"] == "2026-12-16"


def test_data_check_page_and_counters(admin: LoggedIn, fake: FakeOpenAlgo) -> None:
    page = admin.client.get("/data-check")
    assert page.status_code == 200
    assert 'hx-get="/data-check/result"' in page.text and "RELIANCE" in page.text

    query = {"symbol": "RELIANCE", "exchange": "NSE", "interval": "D", "preset": "3mo"}
    first = admin.client.get("/data-check/result", params=query, headers={"HX-Request": "true"})
    assert first.status_code == 200
    assert "OpenAlgo calls: 1, cache hits: 0" in first.text
    assert "Coverage (D)" in first.text and "tail" in first.text

    second = admin.client.get("/data-check/result", params=query, headers={"HX-Request": "true"})
    assert "OpenAlgo calls: 0, cache hits: " in second.text
    assert "OpenAlgo calls: 0, cache hits: 0" not in second.text
    assert second.text.count("<tr>") <= 50 + 1 + 10  # 50 bars, a header, a few spans


def test_data_check_result_shows_errors(admin: LoggedIn) -> None:
    bad = admin.client.get(
        "/data-check/result", params={"symbol": "RELIANCE", "exchange": "XX", "interval": "D"}
    )
    assert bad.status_code == 200
    assert "Request failed" in bad.text and "invalid_request" in bad.text


def test_data_check_custom_dates_and_weekly(admin: LoggedIn) -> None:
    result = admin.client.get(
        "/data-check/result",
        params={
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "interval": "W",
            "from": "2026-11-01",
            "to": "2026-12-16",
        },
    )
    assert "built from D" in result.text
    assert "Coverage (D)" in result.text


@pytest.mark.parametrize(
    "override",
    [
        {"to": "999999999999"},  # 12 digits: past datetime's range on Windows
        {"from": "4102444801", "to": "4102444802"},  # just past the 2100-01-01 cap
        {"to": "9999-12-31"},  # ist_day_end overflows on the day after
        {"from": "9999-12-31"},
    ],
)
def test_out_of_range_bounds_are_400_not_500(
    admin: LoggedIn, fake: FakeOpenAlgo, override: dict[str, str]
) -> None:
    response = admin.client.get("/api/bars", params={**PARAMS, **override})
    assert response.status_code == 400
    assert response.json()["error_type"] == "invalid_request"
    query = {"symbol": "RELIANCE", "exchange": "NSE", "interval": "D", **override}
    page = admin.client.get("/data-check/result", params=query)
    assert page.status_code == 200
    assert "Request failed" in page.text and "invalid_request" in page.text
    assert fake.history_calls == []


def test_counter_ignores_a_reused_request_id(admin: LoggedIn, fake: FakeOpenAlgo) -> None:
    """The page counter is this request's own count, whatever X-Request-ID says."""
    query = {"symbol": "RELIANCE", "exchange": "NSE", "interval": "D", "preset": "3mo"}
    headers = {"HX-Request": "true", "X-Request-ID": "constant-id"}
    first = admin.client.get("/data-check/result", params=query, headers=headers)
    assert "OpenAlgo calls: 1," in first.text
    second = admin.client.get("/data-check/result", params=query, headers=headers)
    assert "OpenAlgo calls: 0," in second.text


def test_partial_result_is_flagged(admin: LoggedIn, fake: FakeOpenAlgo) -> None:
    """When a chunk fails but others succeed, the response says it is partial."""
    fake.queue_error("api_error", "gap in history")  # the newest chunk fails
    response = admin.client.get(
        "/api/bars", params={**PARAMS, "from": "2024-12-01", "interval": "D"}
    )
    assert response.status_code == 200 and response.json()
    assert response.headers["x-bars-partial"] == "true"
    again = admin.client.get("/api/bars", params={**PARAMS, "from": "2024-12-01"})
    assert again.headers["x-bars-partial"] == "false"
