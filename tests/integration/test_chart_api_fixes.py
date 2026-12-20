"""Phase 3 review fixes on the chart API (indicator series, themes, body limit, settings)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.conftest import LoggedIn, create_admin, login_as
from tests.fixtures.fake_openalgo import FakeOpenAlgo, install_fakes
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last
from tests.integration.test_chart_api import BARS, SERIES, _headers, _one, _post


@pytest.fixture
def admin(settings: Settings, db_path: Any) -> Iterator[LoggedIn]:
    # The same app as test_chart_api.py: fake SDK, stubbed bars, fixed clock.
    app = create_app(settings)
    install_fakes(app, FakeOpenAlgo())
    with TestClient(app, base_url="http://127.0.0.1:8100", follow_redirects=False) as client:
        app.state.ohlcv_service = FakeOhlcv(BARS)
        app.state.copilot_clock = lambda: after_last(BARS)
        with app.state.session_factory() as db:
            user = create_admin(db, app.state.password_hasher)
        csrf = login_as(client, user.id)
        yield LoggedIn(client=client, user=user, csrf=csrf)


def _pin(admin: LoggedIn, name: str, params: dict[str, Any] | None = None) -> int:
    added = _post(admin, "/api/chart/indicators", {**SERIES, "name": name, "params": params or {}})
    assert added.status_code == 201, added.text
    return int(added.json()["id"])


def _series(admin: LoggedIn, indicator_id: int) -> dict[str, Any]:
    response = admin.client.get(
        f"/api/chart/indicators/{indicator_id}/series", params={"timeframe": "D"}
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


# Finding 2: nothing but prices on the price pane.


def test_supertrend_direction_is_a_state_not_a_price_line(admin: LoggedIn) -> None:
    body = _series(admin, _pin(admin, "supertrend", {"period": 10, "multiplier": 3}))
    names = {o["name"] for o in body["outputs"]}
    assert "direction" not in names
    assert [s["name"] for s in body["states"]] == ["direction"]
    low = min(b["low"] for b in BARS) * 0.5
    for output in body["outputs"]:
        assert output["pane"] == "overlay" and output["value_kind"] == "price"
        assert all(p["value"] > low for p in output["data"]), output["name"]


def test_fractal_signals_are_priced_at_the_bar_high_or_low(admin: LoggedIn) -> None:
    body = _series(admin, _pin(admin, "fractals"))
    by_time = {b["time"]: b for b in BARS}
    outputs = {o["name"]: o for o in body["outputs"]}
    up, down = outputs["fractal_up"], outputs["fractal_down"]
    assert up["kind"] == "markers" and up["position"] == "above"
    assert down["position"] == "below"
    assert up["data"] and down["data"]
    assert all(p["value"] == by_time[p["time"]]["high"] for p in up["data"])
    assert all(p["value"] == by_time[p["time"]]["low"] for p in down["data"])


# Findings 5 and 25: one mapping, theme-aware everywhere it is returned.


def test_conflict_bodies_carry_drawings_in_the_requested_theme(admin: LoggedIn) -> None:
    created = _one(admin, label="Swing low")
    path = f"/api/chart/annotations/{created['id']}/accept?theme=dark"
    first = _post(admin, path, {"version": 1})
    assert first.status_code == 200
    accepted = first.json()
    assert accepted["theme"] == "dark"
    assert accepted["native"] == accepted["native_themes"]["dark"]["native"]
    conflict = _post(admin, path, {"version": 1})
    assert conflict.status_code == 409
    annotation = conflict.json()["annotation"]
    assert annotation["theme"] == "dark"
    assert annotation["native"]["style"] == annotation["native_themes"]["dark"]["native"]["style"]
    assert (
        annotation["native_themes"]["dark"]["native"]["style"]["color"]
        != annotation["native_themes"]["light"]["native"]["style"]["color"]
    )


def test_swing_native_uses_the_semantic_as_a_string(admin: LoggedIn) -> None:
    bar = BARS[200]
    response = _post(
        admin,
        "/api/chart/annotations/propose",
        {
            **SERIES,
            "timeframe": "D",
            "annotations": [
                {
                    "tool": "swing",
                    "semantic": "LL",
                    "label": "Lower low after break",
                    "points": [{"time": bar["time"], "price": bar["low"]}],
                }
            ],
        },
    )
    assert response.status_code == 201, response.text
    listed = admin.client.get("/api/chart/annotations", params=SERIES).json()["annotations"]
    (swing,) = listed
    assert swing["native"]["props"]["swing"] == "LL"
    assert swing["native"]["props"]["ai"] is True


# Finding 31: the JSON body limit is enforced before the body is buffered.


def test_oversized_body_is_refused_from_its_content_length(admin: LoggedIn) -> None:
    response = admin.client.post(
        "/api/chart/annotations/propose",
        content=b"{" + b" " * (600 * 1024) + b"}",
        headers={**_headers(admin), "Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json()["error_type"] == "payload_too_large"


def test_oversized_chunked_body_is_abandoned_while_streaming(admin: LoggedIn) -> None:
    sent = {"chunks": 0}

    def chunks() -> Iterator[bytes]:
        yield b'{"symbol": "'
        for _ in range(100):
            sent["chunks"] += 1
            yield b"x" * 64 * 1024
        yield b'"}'

    response = admin.client.post(
        "/api/chart/annotations/propose",
        content=chunks(),
        headers={**_headers(admin), "Content-Type": "application/json"},
    )
    assert response.status_code == 413


# Finding 30: tolerances and demo parameters are editable through the app.


def test_chart_settings_read_and_validated_update(admin: LoggedIn) -> None:
    current = admin.client.get("/api/chart/settings").json()
    assert current["tolerances"]["price_tolerance_pct"] == 0.25
    updated = admin.client.put(
        "/api/chart/settings",
        json={"tolerances": {"price_tolerance_pct": 0.6}, "demo": {"lookback_bars": 90}},
        headers=_headers(admin),
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["tolerances"]["price_tolerance_pct"] == 0.6
    assert updated.json()["demo"]["lookback_bars"] == 90
    semantics = admin.client.get("/api/chart/semantics").json()
    assert semantics["tolerances"]["price_tolerance_pct"] == 0.6

    # One bad value: nothing is stored, from either section.
    bad = admin.client.put(
        "/api/chart/settings",
        json={"tolerances": {"price_tolerance_pct": 0.9}, "demo": {"lookback_bars": 1}},
        headers=_headers(admin),
    )
    assert bad.status_code == 400
    again = admin.client.get("/api/chart/settings").json()
    assert again["tolerances"]["price_tolerance_pct"] == 0.6
    assert again["demo"]["lookback_bars"] == 90
    unknown = admin.client.put(
        "/api/chart/settings", json={"tolerances": {"nope": 1}}, headers=_headers(admin)
    )
    assert unknown.status_code == 400
    # Writes need the CSRF header like every other change.
    no_csrf = admin.client.put("/api/chart/settings", json={"demo": {"lookback_bars": 60}})
    assert no_csrf.status_code == 403


def test_panel_row_title_is_a_keyboard_reachable_button(admin: LoggedIn) -> None:
    created = _one(admin, label="Swing low")
    text = admin.client.get(
        "/api/chart/annotations/panel", params={**SERIES, "timeframe": "D"}
    ).text
    assert f'data-focus-annotation="{created["id"]}"' in text
    assert 'type="button"' in text


def test_settings_page_edits_chart_tolerances(admin: LoggedIn) -> None:
    page = admin.client.get("/settings?tab=general")
    assert page.status_code == 200
    assert 'data-testid="chart-settings"' in page.text
    assert 'name="price_tolerance_pct"' in page.text
    fields = {
        "price_tolerance_pct": "0.4",
        "price_tolerance_ticks": "3",
        "zone_tolerance_pct": "0.5",
        "text_tolerance_pct": "5",
        "default_tick_size": "0.05",
        "max_anchor_span_bars": "2500",
        "max_fetch_windows": "24",
        "lookback_bars": "120",
        "pivot_left": "3",
        "pivot_right": "3",
    }
    saved = admin.client.post(
        "/settings/chart",
        data={**fields, "csrf_token": admin.csrf},
        headers={"HX-Request": "true"},
    )
    assert saved.status_code == 200, saved.text
    assert "Chart settings saved." in saved.text
    current = admin.client.get("/api/chart/settings").json()
    assert current["tolerances"]["price_tolerance_pct"] == 0.4
    assert current["tolerances"]["max_anchor_span_bars"] == 2500
    assert current["demo"]["lookback_bars"] == 120

    bad = admin.client.post(
        "/settings/chart",
        data={**fields, "price_tolerance_pct": "<script>", "csrf_token": admin.csrf},
        headers={"HX-Request": "true"},
    )
    assert bad.status_code == 400
    assert 'aria-invalid="true"' in bad.text and "<script>" not in bad.text
    assert (
        admin.client.get("/api/chart/settings").json()["tolerances"]["price_tolerance_pct"] == 0.4
    )
