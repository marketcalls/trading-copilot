"""Indicator routes: catalogue page and JSON, describe, compute (JSON and HTMX form).

get_bars is stubbed with tests.fixtures.indicator_fakes.FakeOhlcv, except in
the last test, which goes through the real cache with the fake SDK. Nothing
here talks to OpenAlgo.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from app.config import Settings
from app.db.models import Indicator
from app.main import create_app
from app.services.secrets_service import OPENALGO_API_KEY
from tests.conftest import LoggedIn
from tests.fixtures.fake_openalgo import FAKE_API_KEY, FakeOpenAlgo, install_fakes
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last, daily_bars

HTMX = {"HX-Request": "true"}
JSON = {"Accept": "application/json"}


@pytest.fixture
def bars() -> list[dict[str, Any]]:
    return daily_bars(400)


@pytest.fixture
def fake(admin_client: LoggedIn, bars: list[dict[str, Any]]) -> FakeOhlcv:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    stub = FakeOhlcv(bars)
    app.state.ohlcv_service = stub
    app.state.copilot_clock = lambda: after_last(bars)
    return stub


def _post_json(admin: LoggedIn, body: dict[str, Any]) -> Any:
    return admin.client.post(
        "/indicators/compute", json=body, headers={"X-CSRF-Token": admin.csrf, **JSON}
    )


# Catalogue.


def test_startup_mirrors_the_catalogue_into_the_table(admin_client: LoggedIn) -> None:
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    with app.state.session_factory() as db:
        count = db.scalar(select(func.count()).select_from(Indicator))
        rsi = db.scalar(select(Indicator).where(Indicator.name == "rsi"))
    assert count == len(app.state.indicator_catalog.specs) == 128
    assert rsi is not None and rsi.category == "momentum"


def test_page_requires_login(client: Any) -> None:
    response = client.get("/indicators")
    assert response.status_code == 303


def test_page_lists_indicators_and_has_nav_link(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/indicators")
    assert page.status_code == 200
    text = page.text
    assert '<h1 class="page-title">Indicators</h1>' in text
    assert 'href="/indicators"' in text and 'aria-current="page"' in text
    assert "Relative Strength Index" in text and "supertrend" in text
    assert 'name="p.period"' in text  # the default indicator's parameter fields
    assert "128 of 128 shown" in text


def test_catalogue_json(admin_client: LoggedIn) -> None:
    data = admin_client.client.get("/indicators", headers=JSON).json()
    assert len(data["indicators"]) == 128 and len(data["categories"]) == 9
    trend = admin_client.client.get("/indicators?format=json&category=trend").json()
    assert {i["category"] for i in trend["indicators"]} == {"trend"}
    found = admin_client.client.get("/indicators?format=json&q=bollinger").json()
    assert "bbands" in [i["name"] for i in found["indicators"]]
    bad = admin_client.client.get("/indicators?format=json&category=astrology")
    assert bad.status_code == 400 and bad.json()["error_type"] == "invalid_params"


def test_htmx_filter_returns_only_the_list(admin_client: LoggedIn) -> None:
    response = admin_client.client.get(
        "/indicators",
        params={"q": "stochastic", "category": "momentum"},
        headers={**HTMX, "HX-Target": "ind-list"},
    )
    assert response.status_code == 200
    assert "<html" not in response.text
    assert "stochastic" in response.text and "Simple Moving Average" not in response.text
    assert 'data-testid="ind-count"' in response.text


def test_describe_json_htmx_and_page(admin_client: LoggedIn) -> None:
    client = admin_client.client
    data = client.get("/indicators/rsi", headers=JSON).json()
    assert data["name"] == "rsi" and data["params"][1]["default"] == 14
    assert data["warmup"]["default_bars"] == 84
    fragment = client.get("/indicators/rsi", headers=HTMX)
    assert 'data-testid="ind-detail"' in fragment.text and "<html" not in fragment.text
    page = client.get("/indicators/supertrend")
    assert page.status_code == 200 and 'value="supertrend" selected' in page.text
    missing = client.get("/indicators/nope", headers=JSON)
    assert missing.status_code == 404 and missing.json()["error_type"] == "unknown_indicator"


def test_form_params_fragment(admin_client: LoggedIn) -> None:
    response = admin_client.client.get("/indicators/form-params", params={"name": "supertrend"})
    assert response.status_code == 200
    assert 'name="p.period"' in response.text and 'name="p.multiplier"' in response.text
    assert 'value="3.0"' in response.text
    enum = admin_client.client.get("/indicators/form-params", params={"name": "vwap"})
    assert '<option value="Week"' in enum.text and "(none)" in enum.text
    assert (
        admin_client.client.get("/indicators/form-params", params={"name": "zzz"}).status_code
        == 404
    )


def test_rebuild_json(admin_client: LoggedIn) -> None:
    response = admin_client.client.post(
        "/indicators/rebuild", headers={"X-CSRF-Token": admin_client.csrf, **JSON}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True and data["count"] == 128 and data["problems"] == []


# Compute: JSON.


def test_compute_json(admin_client: LoggedIn, fake: FakeOhlcv, bars: list[dict[str, Any]]) -> None:
    response = _post_json(
        admin_client,
        {
            "symbol": "reliance",
            "exchange": "NSE",
            "timeframe": "D",
            "name": "bbands",
            "params": {"period": 10},
            "bars": 30,
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["indicator"] == "bbands" and data["params"]["period"] == 10
    assert data["time"] == [b["time"] for b in bars[-30:]]
    assert list(data["outputs"]) == ["upper_band", "middle_band", "lower_band"]
    assert data["meta"]["warmup"] == 9 and data["meta"]["warmup_satisfied"] is True
    assert fake.calls[0]["interval"] == "D" and fake.calls[0]["warmup_bars"] == 39


def test_compute_json_with_dates_and_custom_timeframe(
    admin_client: LoggedIn, fake: FakeOhlcv
) -> None:
    response = _post_json(
        admin_client,
        {
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "interval": "75m",
            "name": "rsi",
            "from": "2023-06-01",
            "to": "2023-06-30",
        },
    )
    assert response.status_code == 200, response.text
    assert fake.calls[0]["interval"] == "75m"
    times = response.json()["time"]
    assert times and all(t >= fake.calls[0]["from_ts"] for t in times)


@pytest.mark.parametrize(
    ("body", "status", "error_type"),
    [
        ({"name": "rsi", "params": {"perod": 3}}, 400, "invalid_params"),
        ({"name": "rsi", "params": {"period": 0}}, 400, "invalid_params"),
        ({"name": "nope"}, 404, "unknown_indicator"),
        ({"name": "sma", "params": {"period": 1000}, "bars": 5}, 422, "compute_error"),
        ({"params": {}}, 400, "invalid_request"),
        ({"name": "rsi", "from": "yesterday"}, 400, "invalid_request"),
        ({"name": "rsi", "bars": 0}, 400, "invalid_params"),
    ],
)
def test_compute_json_errors(
    admin_client: LoggedIn, fake: FakeOhlcv, body: dict[str, Any], status: int, error_type: str
) -> None:
    response = _post_json(
        admin_client, {"symbol": "RELIANCE", "exchange": "NSE", "timeframe": "D", **body}
    )
    assert response.status_code == status, response.text
    assert response.json()["error_type"] == error_type


def test_compute_requires_csrf(admin_client: LoggedIn, fake: FakeOhlcv) -> None:
    response = admin_client.client.post(
        "/indicators/compute",
        json={"symbol": "X", "exchange": "NSE", "timeframe": "D", "name": "rsi"},
    )
    assert response.status_code == 403
    assert fake.calls == []


def test_compute_batch_json(admin_client: LoggedIn, fake: FakeOhlcv) -> None:
    response = _post_json(
        admin_client,
        {
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "timeframe": "D",
            "bars": 20,
            "specs": [
                {"id": "a", "name": "ema", "params": {"period": 9}},
                {
                    "id": "b",
                    "name": "crossover",
                    "params": {"series1": "close", "series2": "sma(period=20)"},
                },
            ],
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert len(data["time"]) == 20 and [r["id"] for r in data["results"]] == ["a", "b"]
    assert all(type(v) is bool for v in data["results"][1]["outputs"]["crossover"])
    assert len(fake.calls) == 1


# Compute: HTMX form.


def test_compute_form_shows_last_twenty_values(admin_client: LoggedIn, fake: FakeOhlcv) -> None:
    response = admin_client.client.post(
        "/indicators/compute",
        data={
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "timeframe": "D",
            "name": "macd",
            "bars": "60",
            "p.fast_period": "8",
            "p.slow_period": "",
            "csrf_token": admin_client.csrf,
        },
        headers=HTMX,
    )
    assert response.status_code == 200, response.text
    text = response.text
    assert 'data-testid="ind-values"' in text and "<html" not in text
    assert text.count("<tr>") == 21  # header plus 20 rows
    assert "macd_line" in text and "histogram" in text
    assert "fast_period=8" in text and "slow_period=26" in text


def test_compute_form_error_partial(admin_client: LoggedIn, fake: FakeOhlcv) -> None:
    response = admin_client.client.post(
        "/indicators/compute",
        data={
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "timeframe": "D",
            "name": "rsi",
            "p.period": "abc",
            "csrf_token": admin_client.csrf,
        },
        headers=HTMX,
    )
    assert response.status_code == 400
    assert 'data-testid="ind-error"' in response.text and "rsi.period" in response.text


# End to end through the real cache and gateway, with the fake SDK.


@pytest.fixture
def sdk_admin(settings: Settings, db_path: object) -> Iterator[tuple[LoggedIn, FakeOpenAlgo]]:
    from fastapi.testclient import TestClient

    from tests.conftest import create_admin, login_as

    fake_sdk = FakeOpenAlgo()
    app = create_app(settings)
    install_fakes(app, fake_sdk)
    with TestClient(app, base_url="http://127.0.0.1:8100", follow_redirects=False) as client:
        with app.state.session_factory() as db:
            user = create_admin(db, app.state.password_hasher)
            app.state.secrets_service.put(db, OPENALGO_API_KEY, FAKE_API_KEY)
        csrf = login_as(client, user.id)
        yield LoggedIn(client=client, user=user, csrf=csrf), fake_sdk


def test_compute_through_the_real_cache(sdk_admin: tuple[LoggedIn, FakeOpenAlgo]) -> None:
    admin, fake_sdk = sdk_admin
    body = {"symbol": "RELIANCE", "exchange": "NSE", "timeframe": "D", "name": "rsi", "bars": 20}
    first = _post_json(admin, body)
    assert first.status_code == 200, first.text
    data = first.json()
    assert len(data["time"]) == 20 and data["time"] == sorted(data["time"])
    assert data["meta"]["warmup"] == 84 and data["meta"]["warmup_satisfied"] is True
    assert all(v is not None and 0 <= v <= 100 for v in data["outputs"]["rsi"])
    assert fake_sdk.history_calls
    # A repeat is served from the cache.
    calls = len(fake_sdk.history_calls)
    again = _post_json(admin, body).json()
    assert again["outputs"] == data["outputs"]
    assert len(fake_sdk.history_calls) == calls


# Review findings 9, 11, 12, 15 and 16 through the routes.


def test_zero_volume_volosc_is_a_422_not_a_500(admin_client: LoggedIn, fake: FakeOhlcv) -> None:
    fake.bars = [dict(bar, volume=0) for bar in fake.bars]
    base = {"symbol": "NIFTY", "exchange": "NSE_INDEX", "timeframe": "D", "bars": 20}
    single = _post_json(admin_client, {**base, "name": "volosc"})
    assert single.status_code == 422 and single.json()["error_type"] == "compute_error"
    batch = _post_json(admin_client, {**base, "specs": [{"name": "volosc"}, {"name": "rsi"}]})
    assert batch.status_code == 200
    volosc, rsi = batch.json()["results"]
    assert volosc["error"]["error_type"] == "compute_error" and len(rsi["outputs"]["rsi"]) == 20
    form = admin_client.client.post(
        "/indicators/compute",
        data={**base, "name": "volosc", "bars": "20", "csrf_token": admin_client.csrf},
        headers=HTMX,
    )
    assert form.status_code == 400 and 'data-testid="ind-error"' in form.text


def test_oversized_numbers_are_400s(admin_client: LoggedIn, fake: FakeOhlcv) -> None:
    base = {"symbol": "RELIANCE", "exchange": "NSE", "timeframe": "D", "name": "rsi"}
    expression = {**base, "params": {"source": "sma(period=" + "9" * 320 + ")"}}
    response = _post_json(admin_client, expression)
    assert response.status_code == 400 and response.json()["error_type"] == "invalid_params"
    digits = _post_json(admin_client, {**base, "params": {"period": "9" * 4400}})
    assert digits.status_code == 400 and digits.json()["error_type"] == "invalid_params"
    form = admin_client.client.post(
        "/indicators/compute",
        data={
            **base,
            "p.source": "sma(period=" + "9" * 320 + ")",
            "csrf_token": admin_client.csrf,
        },
        headers=HTMX,
    )
    assert form.status_code == 400


def test_form_defaults_work_for_obv_smoothed_and_vwap_none(
    admin_client: LoggedIn, fake: FakeOhlcv
) -> None:
    fields = admin_client.client.get("/indicators/form-params?name=obv_smoothed").text
    assert '<option value="None" selected>None</option>' in fields
    base = {"symbol": "RELIANCE", "exchange": "NSE", "timeframe": "D", "bars": "30"}
    obv = admin_client.client.post(
        "/indicators/compute",
        data={**base, "name": "obv_smoothed", "p.ma_type": "None", "csrf_token": admin_client.csrf},
        headers=HTMX,
    )
    assert obv.status_code == 200, obv.text
    vwap = admin_client.client.post(
        "/indicators/compute",
        data={**base, "name": "vwap", "p.anchor": "", "csrf_token": admin_client.csrf},
        headers=HTMX,
    )
    assert vwap.status_code == 200, vwap.text
    assert "anchor=Session" not in vwap.text
    # The SDK itself warns that a Session anchor on D bars is degenerate.
    with pytest.warns(UserWarning, match="single bar"):
        session = admin_client.client.post(
            "/indicators/compute",
            data={**base, "name": "vwap", "p.anchor": "Session", "csrf_token": admin_client.csrf},
            headers=HTMX,
        )
    assert "anchor=Session" in session.text
