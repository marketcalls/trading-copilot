"""The Learning dashboard page and the metrics JSON API: login, filters, escaping, CSP rules."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from sqlalchemy.orm import Session

from tests.conftest import LoggedIn
from tests.fixtures import metrics_fakes as mf
from tests.fixtures.metrics_fakes import utc

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "app" / "templates"
STATIC_JS = ROOT / "app" / "static" / "js" / "metrics"
HOSTILE = '<script>alert("x")</script><img src=x onerror=alert(1)>'
RANGE = "from=2026-12-01&to=2026-12-10"


def _factory(logged: LoggedIn) -> Callable[[], Session]:
    app: FastAPI = logged.client.app  # type: ignore[assignment]
    return app.state.session_factory  # type: ignore[no-any-return]


def _seed(logged: LoggedIn) -> None:
    with _factory(logged)() as db:
        chat = mf.session(db, logged.user.id)
        drawing = mf.drawing(db, logged.user.id, status="rejected", reasons=[HOSTILE])
        mf.analysis(
            db,
            chat,
            at=utc(2026, 12, 2),
            slug=f"gpt-{HOSTILE}",
            annotation_ids=[drawing.id],
            metric={"proposed": 2, "accepted": 1, "rejected": 1},
            latency_ms=900,
        )
        skill = mf.skill(db, "hostile-skill", f"Skill {HOSTILE}")
        version = mf.skill_version(db, skill, 1)
        mf.replay(db, version, finished=utc(2026, 12, 3), pass_rate=0.5, passed=2)


def test_page_and_api_need_a_login(client) -> None:  # type: ignore[no-untyped-def]
    page = client.get("/learning/dashboard")
    assert page.status_code in (302, 303, 401)
    for url in ("/api/metrics/dashboard", "/api/metrics/models"):
        assert client.get(url).status_code in (302, 303, 401)


def test_empty_page_shows_empty_states(admin_client: LoggedIn) -> None:
    response = admin_client.client.get("/learning/dashboard")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    html = response.text
    assert 'data-testid="metrics-empty"' in html
    assert 'data-testid="metrics-models-empty"' in html
    assert 'data-testid="metrics-chart-empty-reviews"' in html
    assert "No data" in html
    # The nav entry is active and the module is loaded from a file.
    assert '<a href="/learning/dashboard" class="nav-link nav-link-active"' in html
    assert '/static/js/metrics/dashboard.js"></script>' in html


def test_page_renders_data_escaped(admin_client: LoggedIn) -> None:
    _seed(admin_client)
    html = admin_client.client.get(f"/learning/dashboard?{RANGE}").text
    assert "<script>alert" not in html
    assert "onerror=alert(1)>" not in html
    assert "&lt;script&gt;alert" in html
    assert 'data-testid="metrics-empty"' not in html
    assert 'data-metrics-chart="reviews"' in html
    assert 'data-testid="metrics-models-table"' in html
    assert "50.0%" in html  # acceptance rate tile and replay pass rate
    assert "Not known" in html  # cost is never invented
    # The API URLs carry the same filters.
    assert 'data-dashboard-url="/api/metrics/dashboard?from=2026-12-01&amp;to=2026-12-10' in html


def test_bad_filter_renders_defaults_with_a_message(admin_client: LoggedIn) -> None:
    response = admin_client.client.get("/learning/dashboard?bucket=month&symbol=x")
    assert response.status_code == 400
    assert 'data-testid="metrics-filter-error"' in response.text
    assert "The grouping must be hour, day or week." in response.text


def test_dashboard_api(admin_client: LoggedIn) -> None:
    _seed(admin_client)
    body = admin_client.client.get(f"/api/metrics/dashboard?{RANGE}&bucket=week").json()
    assert body["filters"]["bucket"] == "week"
    assert body["reviews"]["acceptance_rate"] == 0.5
    assert body["rejection_reasons"][0]["reason"] == HOSTILE  # raw in JSON, escaped on render
    assert {c["id"] for c in body["charts"]} >= {"reviews", "edit_atr", "replay_pass_rate"}
    assert body["options"]["symbols"] == ["RELIANCE"]
    assert body["replays"][0]["versions"][0]["pass_rate"] == 0.5


def test_models_api(admin_client: LoggedIn) -> None:
    _seed(admin_client)
    body = admin_client.client.get(f"/api/metrics/models?{RANGE}").json()
    rows = {m["slug"]: m for m in body["models"]}
    analyst = rows[f"gpt-{HOSTILE}"]
    assert analyst["analyses"] == 1 and analyst["avg_latency_ms"] == 900.0
    assert analyst["cost"] is None
    assert rows["gpt-b"]["replay_pass_rate"] == 0.5


@pytest.mark.parametrize("url", ["/api/metrics/dashboard", "/api/metrics/models"])
def test_api_refuses_bad_filters(admin_client: LoggedIn, url: str) -> None:
    response = admin_client.client.get(f"{url}?from=2026-12-10&to=2026-12-01")
    assert response.status_code == 400
    assert response.json() == {
        "detail": "The start date is after the end date.",
        "error_type": "invalid_filter",
    }


def test_learning_tabs_link_to_the_dashboard(admin_client: LoggedIn) -> None:
    html = admin_client.client.get("/learning").text
    assert 'href="/learning/dashboard"' in html


METRIC_TEMPLATES = [
    TEMPLATES / "learning_dashboard.html",
    *sorted((TEMPLATES / "partials" / "metrics").glob("*.html")),
]


@pytest.mark.parametrize("path", METRIC_TEMPLATES, ids=lambda p: p.name)
def test_templates_have_no_inline_code(path: Path) -> None:
    text = path.read_text("utf-8")
    assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text) is None
    assert re.search(r"\son[a-z]+=", text) is None
    assert " style=" not in text and "<style" not in text
    assert "hx-on" not in text and "javascript:" not in text
    assert "| safe" not in text and "|safe" not in text


def _sources() -> dict[str, str]:
    files = [
        *METRIC_TEMPLATES,
        *sorted(STATIC_JS.glob("*.js")),
        *sorted((ROOT / "app" / "services" / "metrics").glob("*.py")),
        ROOT / "app" / "api" / "routes" / "metrics.py",
        ROOT / "app" / "api" / "routes" / "dashboard_pages.py",
    ]
    return {p.name: p.read_text("utf-8") for p in files}


def test_no_dashes_or_native_dialogs_in_metrics_sources() -> None:
    for name, source in _sources().items():
        assert "\u2014" not in source and "\u2013" not in source, name
        if name.endswith(".js"):
            assert re.search(r"\b(alert|confirm|prompt)\(", source) is None, name
            assert "innerHTML" not in source, name


def test_built_css_has_the_chart_classes() -> None:
    css = (ROOT / "app" / "static" / "css" / "app.css").read_text("utf-8")
    for cls in (r"stroke-\[\#257de0\]", r"fill-slate-500", r"bg-\[\#f47230\]"):
        assert cls.replace("\\", "") in css.replace("\\", ""), cls


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_metrics_js_unit_tests_pass() -> None:
    node = shutil.which("node")
    assert node is not None
    result = subprocess.run(  # noqa: S603 (fixed arguments)
        [node, "--test", str(ROOT / "tests" / "js" / "metrics_dashboard.test.mjs")],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_hour_grouping_and_knowledge_filter_render(admin_client: LoggedIn) -> None:
    response = admin_client.client.get("/learning/dashboard?bucket=hour&applied=without")
    assert response.status_code == 200
    html = response.text
    assert '<option value="hour" selected>Hour</option>' in html
    assert 'id="mf-knowledge"' in html and 'id="mf-applied"' in html
    api = admin_client.client.get("/api/metrics/dashboard?bucket=hour")
    assert api.status_code == 200
    assert len(api.json()["buckets"]) == 48
    bad = admin_client.client.get("/api/metrics/dashboard?knowledge=skill:x")
    assert bad.status_code == 400 and bad.json()["error_type"] == "invalid_filter"


def test_a_version_less_knowledge_filter_shows_as_selected(admin_client: LoggedIn) -> None:
    """Acceptance fix D22: the select never shows 'Any' over filtered numbers."""
    bp = {"id": "bp-1", "version": 1, "title": "Weekly balance zones", "label": "[B1]"}
    with _factory(admin_client)() as db:
        chat = mf.session(db, admin_client.user.id)
        mf.analysis(
            db,
            chat,
            at=utc(2026, 12, 2),
            applied={"memories": [], "best_practices": [bp], "skills": []},
            metric={"proposed": 1, "accepted": 1},
        )
    html = admin_client.client.get(f"/learning/dashboard?{RANGE}&knowledge=best_practice:bp-1").text
    select = html.split('id="mf-knowledge"', 1)[1].split("</select>", 1)[0]
    assert '<option value="best_practice:bp-1" selected>' in select
    assert '<option value="">Any</option>' in select
    assert select.count(" selected>") == 1
