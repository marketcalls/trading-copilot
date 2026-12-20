"""Chart JSON API and the review panel partial.

Bars come from tests.fixtures.indicator_fakes.FakeOhlcv (no network); the
gateway is built with the fake SDK, so symbol_info never leaves the process.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.adapters.openalgo import exchanges
from app.config import Settings
from app.db.models import Symbol
from app.main import create_app
from tests.conftest import LoggedIn, create_admin, login_as
from tests.fixtures.fake_openalgo import FakeOpenAlgo, install_fakes
from tests.fixtures.indicator_fakes import FakeOhlcv, after_last, daily_bars

BARS = daily_bars(260)
SERIES = {"symbol": "RELIANCE", "exchange": "NSE"}
HTMX = {"HX-Request": "true"}


@pytest.fixture
def admin(settings: Settings, db_path: Any) -> Iterator[LoggedIn]:
    app = create_app(settings)
    install_fakes(app, FakeOpenAlgo())
    with TestClient(app, base_url="http://127.0.0.1:8100", follow_redirects=False) as client:
        app.state.ohlcv_service = FakeOhlcv(BARS)
        app.state.copilot_clock = lambda: after_last(BARS)
        with app.state.session_factory() as db:
            user = create_admin(db, app.state.password_hasher)
        csrf = login_as(client, user.id)
        yield LoggedIn(client=client, user=user, csrf=csrf)


def _headers(admin: LoggedIn, **extra: str) -> dict[str, str]:
    return {"X-CSRF-Token": admin.csrf, **extra}


def _post(admin: LoggedIn, path: str, body: dict[str, Any]) -> Any:
    return admin.client.post(path, json=body, headers=_headers(admin))


def _hline(index: int = 200, **extra: Any) -> dict[str, Any]:
    bar = BARS[index]
    return {
        "tool": "hline",
        "semantic": "support",
        "points": [{"time": bar["time"], "price": bar["low"]}],
        **extra,
    }


def _propose(admin: LoggedIn, items: list[dict[str, Any]], timeframe: str = "D") -> Any:
    return _post(
        admin,
        "/api/chart/annotations/propose",
        {**SERIES, "timeframe": timeframe, "annotations": items},
    )


def _one(admin: LoggedIn, **extra: Any) -> dict[str, Any]:
    response = _propose(admin, [_hline(**extra)])
    assert response.status_code == 201, response.text
    return response.json()["created"][0]


# Auth and CSRF.


def test_api_requires_login(client: TestClient) -> None:
    for path in ("/api/chart/state", "/api/chart/annotations", "/api/chart/indicators"):
        response = client.get(path, params=SERIES)
        assert response.status_code in (401, 303), path


def test_mutations_require_the_csrf_header(admin: LoggedIn) -> None:
    body = {**SERIES, "timeframe": "D", "annotations": [_hline()]}
    assert admin.client.post("/api/chart/annotations/propose", json=body).status_code == 403
    created = _one(admin)
    for method, path, payload in (
        ("POST", f"/api/chart/annotations/{created['id']}/accept", {"version": 1}),
        ("PUT", "/api/chart/state", {**SERIES, "version": 0}),
        ("DELETE", f"/api/chart/annotations/{created['id']}?version=1", None),
    ):
        response = admin.client.request(method, path, json=payload)
        assert response.status_code == 403, path
    # Nothing changed.
    current = admin.client.get(f"/api/chart/annotations/{created['id']}").json()
    assert current["version"] == 1 and current["status"] == "proposed"


def test_foreign_origin_is_refused_even_with_a_token(admin: LoggedIn) -> None:
    created = _one(admin)
    response = admin.client.post(
        f"/api/chart/annotations/{created['id']}/accept",
        json={"version": 1},
        headers=_headers(admin, Origin="http://127.0.0.1:9999"),
    )
    assert response.status_code == 403


# Proposals.


def test_propose_returns_created_with_native_drawings_on_list(admin: LoggedIn) -> None:
    created = _one(admin, label="Swing low")
    assert created["status"] == "proposed" and created["author"] == "agent"
    listed = admin.client.get("/api/chart/annotations", params={**SERIES, "timeframe": "D"}).json()
    (item,) = listed["annotations"]
    assert item["id"] == created["id"]
    assert item["native"]["id"] == created["id"]
    assert item["native"]["tool"] == "horizontal-line"
    assert item["native"]["props"]["copilot"]["status"] == "proposed"
    assert item["companions"][0]["id"] == f"{created['id']}:label"
    assert listed["theme"] in ("light", "dark")
    dark = admin.client.get("/api/chart/annotations", params={**SERIES, "theme": "dark"}).json()
    assert dark["theme"] == "dark"


def test_propose_rejections_carry_hints(admin: LoggedIn) -> None:
    bar = BARS[220]
    day = exchanges.ist_date(bar["time"])
    utc_midnight = int(datetime.combine(day, time(0, 0), tzinfo=UTC).timestamp())
    response = _propose(
        admin,
        [
            {
                "tool": "hline",
                "semantic": "support",
                "points": [{"time": utc_midnight, "price": bar["low"]}],
            },
            {"tool": "zone", "semantic": "resistance", "points": []},
        ],
    )
    assert response.status_code == 200
    data = response.json()
    assert data["created"] == []
    first, second = data["rejected"]
    assert first["index"] == 0 and first["error_type"] == "invalid_geometry"
    assert first["hints"]["nearest_bar_times"][0] == {"time": bar["time"], "label": day.isoformat()}
    assert second["index"] == 1 and "resistance" in second["error"]


def test_propose_validates_the_request(admin: LoggedIn) -> None:
    response = _post(admin, "/api/chart/annotations/propose", {**SERIES, "timeframe": "D"})
    assert response.status_code == 400 and response.json()["error_type"] == "invalid_request"
    bad_json = admin.client.post(
        "/api/chart/annotations/propose",
        content=b"{not json",
        headers=_headers(admin, **{"Content-Type": "application/json"}),
    )
    assert bad_json.status_code == 400


def test_demo_proposals_on_stubbed_bars(admin: LoggedIn) -> None:
    response = _post(admin, "/api/chart/annotations/demo", {**SERIES, "timeframe": "D"})
    assert response.status_code == 201, response.text
    created = response.json()["created"]
    assert {a["tool"] for a in created} >= {"hline", "trendline", "swing"}
    times = {b["time"] for b in BARS}
    assert all(p["time"] in times for a in created for p in a["points"])
    assert all(a["source"]["model"] == "demo" for a in created)


# Review and conflicts.


def test_accept_then_stale_reject_is_a_409_with_the_current_annotation(admin: LoggedIn) -> None:
    created = _one(admin)
    path = f"/api/chart/annotations/{created['id']}"
    accepted = _post(admin, f"{path}/accept", {"version": 1})
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "accepted" and accepted.json()["version"] == 2
    assert accepted.json()["native"]["style"]["lineStyle"] == "solid"

    stale = _post(admin, f"{path}/reject", {"version": 1, "reason": "no"})
    assert stale.status_code == 409
    body = stale.json()
    assert body["error_type"] == "version_conflict"
    assert body["annotation"]["version"] == 2
    assert body["annotation"]["native"]["id"] == created["id"]

    again = _post(admin, f"{path}/accept", {"version": 2})
    assert again.status_code == 409 and again.json()["error_type"] == "invalid_transition"


def test_reject_hides_unless_include_rejected(admin: LoggedIn) -> None:
    created = _one(admin)
    _post(
        admin,
        f"/api/chart/annotations/{created['id']}/reject",
        {"version": 1, "reason": "wrong low"},
    )
    hidden = admin.client.get("/api/chart/annotations", params=SERIES).json()["annotations"]
    assert hidden == []
    shown = admin.client.get(
        "/api/chart/annotations", params={**SERIES, "include_rejected": "1"}
    ).json()["annotations"]
    assert shown[0]["status"] == "rejected" and shown[0]["native"]["visible"] is True
    events = admin.client.get(f"/api/chart/annotations/{created['id']}/events").json()["events"]
    assert events[-1]["reason"] == "wrong low"


def test_edit_from_a_drag(admin: LoggedIn) -> None:
    created = _one(admin)
    target = BARS[203]
    response = _post(
        admin,
        f"/api/chart/annotations/{created['id']}/edit",
        {"version": 1, "points": [{"time": target["time"], "price": target["low"] - 3.02}]},
    )
    assert response.status_code == 200, response.text
    edited = response.json()
    assert edited["status"] == "edited" and edited["points"][0]["time"] == target["time"]
    event = admin.client.get(f"/api/chart/annotations/{created['id']}/events").json()["events"][-1]
    diff = event["diff"]["points"][0]
    assert diff["delta_time_bars"] == 3
    # ATR(14) through the real indicator service on the stubbed bars.
    assert diff["delta_atr"] is not None and diff["atr"] > 0


@pytest.mark.parametrize(
    "body",
    [
        {"version": 1, "points": [{"time": 1, "price": 1}], "space": "viewport"},
        {"version": 1, "points": [{"time": 1, "price": 1, "viewportPoints": []}]},
        {"version": 1, "drawing": {"id": "x", "tool": "text", "space": "viewport", "points": []}},
    ],
)
def test_edit_refuses_viewport_geometry(admin: LoggedIn, body: dict[str, Any]) -> None:
    created = _one(admin)
    response = _post(admin, f"/api/chart/annotations/{created['id']}/edit", body)
    assert response.status_code == 400
    assert admin.client.get(f"/api/chart/annotations/{created['id']}").json()["version"] == 1


def test_delete_needs_the_current_version(admin: LoggedIn) -> None:
    created = _one(admin)
    path = f"/api/chart/annotations/{created['id']}"
    stale = admin.client.delete(f"{path}?version=7", headers=_headers(admin))
    assert stale.status_code == 409 and stale.json()["annotation"]["version"] == 1
    gone = admin.client.delete(f"{path}?version=1", headers=_headers(admin))
    assert gone.status_code == 200 and gone.json()["deleted"] is True
    assert admin.client.get("/api/chart/annotations", params=SERIES).json()["annotations"] == []
    restored = _post(admin, f"{path}/restore", {"version": 2})
    assert restored.status_code == 200 and restored.json()["deleted"] is False


def test_unknown_annotation_is_404(admin: LoggedIn) -> None:
    response = _post(admin, "/api/chart/annotations/nope/accept", {"version": 1})
    assert response.status_code == 404


def test_clear_agent(admin: LoggedIn) -> None:
    keep = _one(admin)
    _post(admin, f"/api/chart/annotations/{keep['id']}/accept", {"version": 1})
    drop = _one(admin)
    response = _post(admin, "/api/chart/annotations/clear-agent", {**SERIES})
    assert response.json() == {"cleared": [drop["id"]]}


# Chart state.


def test_chart_state_carries_the_cached_tick_size(admin: LoggedIn) -> None:
    # Unknown until a proposal or edit has looked the instrument up; reading
    # the state never calls OpenAlgo itself.
    assert admin.client.get("/api/chart/state", params=SERIES).json()["tick_size"] is None
    app: Any = admin.client.app
    with app.state.session_factory() as db:
        db.add(
            Symbol(symbol="RELIANCE", exchange="NSE", tick_size=0.1, fetched_at=datetime.now(UTC))
        )
        db.commit()
    assert admin.client.get("/api/chart/state", params=SERIES).json()["tick_size"] == 0.1


def test_chart_state_round_trip_and_conflict(admin: LoggedIn) -> None:
    state = admin.client.get("/api/chart/state", params=SERIES).json()
    assert state["version"] == 0 and state["timeframe"] == "D" and state["layout"] == "single"
    assert state["topdown_stack"] == ["M", "W", "D", "1h"]
    assert state["annotations"] == [] and state["indicators"] == []

    saved = admin.client.put(
        "/api/chart/state",
        json={**SERIES, "timeframe": "1H", "layout": "topdown_tabs",
              "visible_range": {"from": 1700000000, "to": 1700500000}, "version": 0},
        headers=_headers(admin),
    )  # fmt: skip
    assert saved.status_code == 200, saved.text
    assert saved.json()["version"] == 1 and saved.json()["timeframe"] == "1h"

    stale = admin.client.put(
        "/api/chart/state",
        json={**SERIES, "layout": "single", "version": 0},
        headers=_headers(admin),
    )
    assert stale.status_code == 409
    assert stale.json()["state"]["layout"] == "topdown_tabs"

    bad = admin.client.put(
        "/api/chart/state",
        json={**SERIES, "layout": "spiral", "version": 1},
        headers=_headers(admin),
    )
    assert bad.status_code == 400

    _one(admin)
    full = admin.client.get("/api/chart/state", params=SERIES).json()
    assert full["visible_range"] == {"from": 1700000000, "to": 1700500000}
    assert len(full["annotations"]) == 1


def test_semantics_endpoint(admin: LoggedIn) -> None:
    data = admin.client.get("/api/chart/semantics").json()
    assert data["tools"]["zone"][:2] == ["consolidation", "balance"]
    assert data["tolerances"]["default_tick_size"] == 0.05
    assert "lookback_bars" in data["demo"]


# Pinned indicators.


def test_indicator_pin_series_and_delete(admin: LoggedIn) -> None:
    added = _post(
        admin, "/api/chart/indicators", {**SERIES, "name": "EMA", "params": {"period": 20}}
    )
    assert added.status_code == 201, added.text
    ema = added.json()
    assert ema["name"] == "ema" and ema["plot"] == "overlay"
    macd = _post(
        admin, "/api/chart/indicators", {**SERIES, "name": "macd", "scope_timeframe": "D"}
    ).json()

    listed = admin.client.get("/api/chart/indicators", params=SERIES).json()["indicators"]
    assert [i["name"] for i in listed] == ["ema", "macd"]
    on_weekly = admin.client.get(
        "/api/chart/indicators", params={**SERIES, "timeframe": "W"}
    ).json()
    assert [i["name"] for i in on_weekly["indicators"]] == ["ema"]

    series = admin.client.get(
        f"/api/chart/indicators/{ema['id']}/series", params={"timeframe": "D"}
    ).json()
    (output,) = series["outputs"]
    assert output["kind"] == "line" and output["pane"] == "overlay"
    assert output["data"] and {"time", "value"} == set(output["data"][0])

    macd_series = admin.client.get(f"/api/chart/indicators/{macd['id']}/series").json()
    kinds = {o["name"]: (o["kind"], o["pane"]) for o in macd_series["outputs"]}
    assert kinds["histogram"] == ("histogram", "pane")
    assert kinds["macd_line"] == ("line", "pane")

    wrong_scope = admin.client.get(
        f"/api/chart/indicators/{macd['id']}/series", params={"timeframe": "W"}
    )
    assert wrong_scope.status_code == 400
    no_tf = admin.client.get(f"/api/chart/indicators/{ema['id']}/series")
    assert no_tf.status_code == 400

    deleted = admin.client.delete(f"/api/chart/indicators/{ema['id']}", headers=_headers(admin))
    assert deleted.status_code == 200
    assert (
        admin.client.delete(
            f"/api/chart/indicators/{ema['id']}", headers=_headers(admin)
        ).status_code
        == 404
    )


def test_indicator_params_are_validated(admin: LoggedIn) -> None:
    unknown = _post(admin, "/api/chart/indicators", {**SERIES, "name": "astrology"})
    assert unknown.status_code == 400
    bad = _post(admin, "/api/chart/indicators", {**SERIES, "name": "ema", "params": {"bogus": 1}})
    assert bad.status_code == 400


# Panel partial.


def test_panel_escapes_labels_and_notes(admin: LoggedIn) -> None:
    hostile = '<script>alert("x")</script>'
    _one(admin, label=hostile, note='<img src=x onerror="alert(1)">')
    page = admin.client.get("/api/chart/annotations/panel", params={**SERIES, "timeframe": "D"})
    assert page.status_code == 200
    text = page.text
    assert "<script>alert" not in text and "<img src=x" not in text
    assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in text
    assert 'data-testid="annotation-item"' in text
    assert 'data-testid="accept"' in text and 'data-testid="reject"' in text
    assert "Demo proposals" in text


def test_htmx_accept_returns_the_panel_and_a_trigger(admin: LoggedIn) -> None:
    created = _one(admin, label="Swing low")
    response = admin.client.post(
        f"/api/chart/annotations/{created['id']}/accept",
        data={"version": "1", "panel_timeframe": "D", "csrf_token": admin.csrf},
        headers=HTMX,
    )
    assert response.status_code == 200
    assert 'id="annotation-panel"' in response.text
    assert 'data-status="accepted"' in response.text
    trigger = json.loads(response.headers["HX-Trigger"])
    # Only the charts listen for this event; the panel must not refresh
    # itself on its own answer (that would wipe the answer's message).
    assert "copilot:annotations-changed" not in trigger
    assert trigger["copilot:chart-reload"] == {
        "action": "accept", "id": created["id"], "status": "accepted",
    }  # fmt: skip


def test_htmx_conflict_shows_an_error_in_the_panel(admin: LoggedIn) -> None:
    created = _one(admin)
    response = admin.client.post(
        f"/api/chart/annotations/{created['id']}/reject",
        data={"version": "5", "csrf_token": admin.csrf},
        headers=HTMX,
    )
    assert response.status_code == 200
    assert "alert-error" in response.text and "version" in response.text


def test_htmx_demo_button(admin: LoggedIn) -> None:
    response = admin.client.post(
        "/api/chart/annotations/demo",
        data={**SERIES, "timeframe": "D", "csrf_token": admin.csrf},
        headers=HTMX,
    )
    assert response.status_code == 200
    assert "demo proposals created" in response.text
    assert json.loads(response.headers["HX-Trigger"])["copilot:chart-reload"]["action"] == "demo"


def test_responses_never_contain_the_api_key_or_secrets(admin: LoggedIn) -> None:
    from tests.fixtures.fake_openalgo import FAKE_API_KEY

    _one(admin)
    for path in ("/api/chart/state", "/api/chart/annotations", "/api/chart/indicators"):
        text = admin.client.get(path, params=SERIES).text
        assert FAKE_API_KEY not in text and "apikey" not in text.lower()
