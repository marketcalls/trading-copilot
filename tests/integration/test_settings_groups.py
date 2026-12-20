"""Settings groups with a UI (Phase 9): analysis preferences, replay tolerance,
Analyst limits and context budgets, upload limits, lesson capture and chart
review. For every group: the current values are shown, a valid save is
stored, an out-of-range value is refused with nothing saved, reset brings
the defaults back, and every POST needs a login and the CSRF token.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agents.env import DEFAULT_MAX_TOOL_CALLS, TurnLimits
from app.db.repositories import settings as settings_repo
from app.services import agent_limits
from app.services.analysis import prefs as prefs_mod
from app.services.attachments.limits import load_limits
from app.services.chart import chart_settings
from app.services.lessons.settings import load_capture_settings
from app.services.skills import replay
from tests.conftest import LoggedIn

HX = {"HX-Request": "true"}


def _post(lc: LoggedIn, path: str, data: dict[str, Any] | None = None, *, htmx: bool = True):
    headers = HX if htmx else {}
    return lc.client.post(path, data={"csrf_token": lc.csrf, **(data or {})}, headers=headers)


def _db(app: FastAPI) -> Any:
    return app.state.session_factory()


def _form(path: str, values: dict[str, Any]) -> dict[str, Any]:
    """A full form post: every field of the panel, overridden by ``values``."""
    from app.api.routes.settings_limits import PANELS_BY_KEY

    key = path.rsplit("/", 1)[-1]
    panel = PANELS_BY_KEY[key]
    defaults = panel.model().model_dump()
    data: dict[str, Any] = {}
    for name, _label, _hint in panel.fields:
        value = defaults[name]
        if name in panel.codecs:
            data[name] = panel.codecs[name].to_text(value)
        elif isinstance(value, bool):
            if value:
                data[name] = "1"
        else:
            data[name] = str(value)
    for name, value in values.items():
        if value is None:
            data.pop(name, None)
        else:
            data[name] = value
    return data


# Tabs and current values.


@pytest.mark.parametrize(
    ("tab", "markers"),
    [
        (
            "analysis",
            [
                'data-testid="analysis-settings"',
                'data-testid="replay-settings"',
                'hx-post="/settings/analysis"',
                'hx-post="/settings/replay"',
                'name="balance_min_touches"',
                'name="pivot_left"',
                'name="topdown_stack"',
                'value="ema(period=20), ema(period=50), rsi(period=14)"',
                'data-testid="analysis-reset"',
            ],
        ),
        (
            "agents",
            [
                'data-testid="agents-settings"',
                'hx-post="/settings/agents"',
                f'value="{DEFAULT_MAX_TOOL_CALLS}"',
                'name="knowledge_token_budget"',
                'data-testid="agents-reset"',
            ],
        ),
        (
            "general",
            [
                'data-testid="chart-settings"',
                'data-testid="uploads-settings"',
                'data-testid="lessons-settings"',
                'data-testid="chart-reset"',
                'data-testid="uploads-reset"',
                'name="diff_atr_period"',
                'name="max_swing_markers"',
            ],
        ),
    ],
)
def test_tabs_show_the_groups(admin_client: LoggedIn, tab: str, markers: list[str]) -> None:
    page = admin_client.client.get(f"/settings?tab={tab}")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    for marker in markers:
        assert marker in page.text, marker
    # Each reset asks in the in-page modal first.
    assert "hx-confirm=" in page.text
    assert "Default:" in page.text and "Allowed:" in page.text


def test_saved_values_are_shown(app: FastAPI, admin_client: LoggedIn) -> None:
    with _db(app) as db:
        prefs_mod.save_analysis_prefs(db, {"pivot_left": 7, "topdown_stack": ["W", "D"]})
        agent_limits.save_agent_limits(db, {"max_tool_calls": 12})
        replay.save_tolerance(db, {"price_atr": 0.75, "time_bars": 4})
    analysis = admin_client.client.get("/settings?tab=analysis").text
    assert 'id="analysis-pivot_left" name="pivot_left" type="text" inputmode="decimal"' in analysis
    assert 'value="7"' in analysis and 'value="W, D"' in analysis
    assert 'value="0.75"' in analysis and 'value="4"' in analysis
    agents = admin_client.client.get("/settings?tab=agents").text
    assert 'value="12"' in agents


# Analysis preferences.


def test_analysis_save_validates_and_stores(app: FastAPI, admin_client: LoggedIn) -> None:
    ok = _post(
        admin_client,
        "/settings/analysis",
        _form(
            "/settings/analysis",
            {
                "balance_min_touches": "3",
                "balance_min_bars": "12",
                "pivot_left": "5",
                "pivot_alternate": None,  # unchecked
                "swing_method": "zigzag",
                "topdown_stack": "W, D, 1h",
                "preferred_indicators": "ema(period=21), rsi(period=9, source=close)",
            },
        ),
    )
    assert ok.status_code == 200, ok.text
    assert "Analysis preferences saved." in ok.text
    with _db(app) as db:
        saved = prefs_mod.get_analysis_prefs(db)
    assert saved.balance_min_touches == 3 and saved.balance_min_bars == 12
    assert saved.pivot_left == 5 and saved.pivot_alternate is False
    assert saved.swing_method == "zigzag"
    assert saved.topdown_stack == ["W", "D", "1h"]
    assert [(i.name, dict(i.params)) for i in saved.preferred_indicators] == [
        ("ema", {"period": 21}),
        ("rsi", {"period": 9, "source": "close"}),
    ]


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("balance_min_touches", "500", "less than or equal to 50"),
        ("pivot_left", "0", "greater than or equal to 1"),
        ("pivot_left", "abc", "valid integer"),
        ("zigzag_pct", "0", "greater than 0"),
        ("swing_method", "magic", "pivot"),
        ("topdown_stack", "W, W", "duplicate timeframe"),
        ("topdown_stack", "Q", "local database"),
        ("preferred_indicators", "ema(period=20", "not closed"),
        ("preferred_indicators", "ema(period 20)", "name=value"),
        ("adx_strong_threshold", "10", "above adx_trend_threshold"),
    ],
)
def test_analysis_refuses_bad_values(
    app: FastAPI, admin_client: LoggedIn, field: str, value: str, message: str
) -> None:
    response = _post(
        admin_client, "/settings/analysis", _form("/settings/analysis", {field: value})
    )
    assert response.status_code == 400
    assert "not saved" in response.text
    assert message.lower() in response.text.lower()
    with _db(app) as db:
        assert settings_repo.get_value(db, prefs_mod.PREFS_KEY) is None


def test_analysis_reset(app: FastAPI, admin_client: LoggedIn) -> None:
    with _db(app) as db:
        prefs_mod.save_analysis_prefs(db, {"balance_min_touches": 4})
    response = _post(admin_client, "/settings/analysis/reset")
    assert response.status_code == 200
    assert "Analysis preferences reset to the defaults." in response.text
    with _db(app) as db:
        assert settings_repo.get_value(db, prefs_mod.PREFS_KEY) is None
        assert prefs_mod.get_analysis_prefs(db).balance_min_touches == 2


# Replay tolerance.


def test_replay_tolerance_save_bounds_and_reset(app: FastAPI, admin_client: LoggedIn) -> None:
    ok = _post(admin_client, "/settings/replay", {"price_atr": "0.4", "time_bars": "3"})
    assert ok.status_code == 200 and "Skill replay tolerance saved." in ok.text
    with _db(app) as db:
        tol = replay.load_tolerance(db)
    assert (tol.price_atr, tol.time_bars) == (0.4, 3)
    # The JSON API reads the same setting.
    assert admin_client.client.get("/api/skills/replay-tolerance").json()["price_atr"] == 0.4

    for data in (
        {"price_atr": "0", "time_bars": "3"},
        {"price_atr": "9", "time_bars": "3"},
        {"price_atr": "0.4", "time_bars": "51"},
        {"price_atr": "0.4", "time_bars": "1.5"},
        {"price_atr": "nan", "time_bars": "3"},
    ):
        bad = _post(admin_client, "/settings/replay", data)
        assert bad.status_code == 400, data
    with _db(app) as db:
        tol = replay.load_tolerance(db)
    assert (tol.price_atr, tol.time_bars) == (0.4, 3)

    reset = _post(admin_client, "/settings/replay/reset")
    assert reset.status_code == 200
    with _db(app) as db:
        assert replay.load_tolerance(db) == replay.DEFAULT_TOLERANCE
        assert settings_repo.get_value(db, replay.TOLERANCE_KEY) is None


# Analyst limits and context budgets.


def test_agent_limits_save_bounds_and_reset(app: FastAPI, admin_client: LoggedIn) -> None:
    ok = _post(
        admin_client,
        "/settings/agents",
        _form("/settings/agents", {"max_tool_calls": "12", "skills_token_budget": "0"}),
    )
    assert ok.status_code == 200, ok.text
    with _db(app) as db:
        saved = agent_limits.load_agent_limits(db)
    assert saved.max_tool_calls == 12 and saved.skills_token_budget == 0

    for field, value in (
        ("max_tool_calls", "0"),
        ("max_tool_calls", "101"),
        ("max_turn_seconds", "10"),
        ("knowledge_token_budget", "9000"),
        ("max_model_requests", "5"),  # not above the tool calls
    ):
        bad = _post(admin_client, "/settings/agents", _form("/settings/agents", {field: value}))
        assert bad.status_code == 400, field
    with _db(app) as db:
        assert agent_limits.load_agent_limits(db).max_tool_calls == 12

    reset = _post(admin_client, "/settings/agents/reset")
    assert reset.status_code == 200
    with _db(app) as db:
        assert agent_limits.load_agent_limits(db) == agent_limits.AgentLimits()


def test_agent_limits_reach_the_runner(app: FastAPI, admin_client: LoggedIn) -> None:
    from app.api.routes.chat import _turn_limits

    assert _turn_limits(app.state) == TurnLimits()
    with _db(app) as db:
        agent_limits.save_agent_limits(db, {"max_tool_calls": 9, "max_turn_seconds": 120})
    limits = _turn_limits(app.state)
    assert limits.max_tool_calls == 9 and limits.max_turn_seconds == 120.0


def test_invalid_stored_limits_fall_back_to_the_defaults(db: Any) -> None:
    settings_repo.set_value(db, agent_limits.LIMITS_KEY, {"max_tool_calls": -4})
    db.commit()
    assert agent_limits.load_agent_limits(db) == agent_limits.AgentLimits()


# Upload limits and lesson capture (existing panels, now with reset).


def test_uploads_and_lessons_reset(app: FastAPI, admin_client: LoggedIn) -> None:
    ok = _post(admin_client, "/settings/uploads", _form("/settings/uploads", {"max_file_mb": "3"}))
    assert ok.status_code == 200, ok.text
    bad = _post(
        admin_client, "/settings/uploads", _form("/settings/uploads", {"max_file_mb": "99999"})
    )
    assert bad.status_code == 400
    with _db(app) as db:
        assert load_limits(db).max_file_mb == 3
    assert _post(admin_client, "/settings/uploads/reset").status_code == 200
    with _db(app) as db:
        assert load_limits(db).max_file_mb == type(load_limits(db))().max_file_mb

    ok = _post(
        admin_client, "/settings/lessons", _form("/settings/lessons", {"window_seconds": "200"})
    )
    assert ok.status_code == 200, ok.text
    assert _post(admin_client, "/settings/lessons/reset").status_code == 200
    with _db(app) as db:
        assert load_capture_settings(db) == type(load_capture_settings(db))()


# Chart review.


def test_chart_reset_and_partial_post(app: FastAPI, admin_client: LoggedIn) -> None:
    # An older page that posts only some fields keeps the others.
    ok = _post(admin_client, "/settings/chart", {"price_tolerance_pct": "0.4"})
    assert ok.status_code == 200, ok.text
    with _db(app) as db:
        assert chart_settings.load_tolerances(db).price_tolerance_pct == 0.4
        assert chart_settings.load_demo(db) == chart_settings.DemoSettings()
    bad = _post(admin_client, "/settings/chart", {"max_swing_markers": "99"})
    assert bad.status_code == 400
    reset = _post(admin_client, "/settings/chart/reset")
    assert reset.status_code == 200 and "Chart settings reset to the defaults." in reset.text
    with _db(app) as db:
        assert chart_settings.load_tolerances(db) == chart_settings.ChartTolerances()


# Plain forms, unknown groups, login and CSRF.


def test_plain_form_posts_redirect_to_their_tab(admin_client: LoggedIn) -> None:
    saved = _post(
        admin_client,
        "/settings/agents",
        _form("/settings/agents", {"max_tool_calls": "11"}),
        htmx=False,
    )
    assert saved.status_code == 303 and saved.headers["location"] == "/settings?tab=agents"
    reset = _post(admin_client, "/settings/replay/reset", htmx=False)
    assert reset.status_code == 303 and reset.headers["location"] == "/settings?tab=analysis"
    bad = _post(admin_client, "/settings/analysis", {"pivot_left": "0"}, htmx=False)
    assert bad.status_code == 303 and bad.headers["location"] == "/settings?tab=analysis"


def test_unknown_group_reset_is_404(admin_client: LoggedIn) -> None:
    assert _post(admin_client, "/settings/nope/reset").status_code == 404


GROUP_POSTS = [
    "/settings/analysis",
    "/settings/agents",
    "/settings/replay",
    "/settings/uploads",
    "/settings/lessons",
    "/settings/analysis/reset",
    "/settings/agents/reset",
    "/settings/replay/reset",
    "/settings/uploads/reset",
    "/settings/lessons/reset",
    "/settings/chart/reset",
]


@pytest.mark.parametrize("path", GROUP_POSTS)
def test_group_posts_need_csrf(app: FastAPI, admin_client: LoggedIn, path: str) -> None:
    with _db(app) as db:
        agent_limits.save_agent_limits(db, {"max_tool_calls": 13})
    c = admin_client.client
    assert c.post(path, data={"max_tool_calls": "1"}).status_code == 403
    assert c.post(path, headers=HX).status_code == 403
    with _db(app) as db:
        assert agent_limits.load_agent_limits(db).max_tool_calls == 13


@pytest.mark.parametrize("path", GROUP_POSTS)
def test_group_posts_need_login(client: TestClient, path: str) -> None:
    response = client.post(path, data={})
    assert response.status_code in (303, 401, 403)
