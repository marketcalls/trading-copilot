"""The chart workspace page: rendering, CSP compatibility and static assets.

These tests cover only the page shell and the files it loads. The JSON chart
API the page calls is tested with the backend that implements it.
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.http_security import CONTENT_SECURITY_POLICY
from app.services import timeframe_service
from app.services.settings_service import SettingsService
from tests.conftest import LoggedIn, create_admin
from tests.fixtures.fake_openalgo import load_fixture

STATIC = Path(__file__).resolve().parents[2] / "app" / "static"
VENDOR = "/static/vendor/openalgo-charts/2.7.5"
WORKSPACE_JS = STATIC / "js" / "workspace"
JS_TYPES = ("text/javascript", "application/javascript")


def _attr(page: str, name: str) -> str:
    match = re.search(rf'id="ws-root"[^>]*\s{name}="([^"]*)"', page, re.S)
    assert match, name
    return html.unescape(match.group(1))


def test_workspace_needs_login(app: FastAPI, client: TestClient) -> None:
    with app.state.session_factory() as db:
        create_admin(db, app.state.password_hasher)
    response = client.get("/workspace")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


def test_workspace_renders_shell(admin_client: LoggedIn) -> None:
    response = admin_client.client.get("/workspace")
    assert response.status_code == 200
    page = response.text
    for marker in (
        'id="ws-root"',
        'id="ws-charts"',
        'id="ws-symbol"',
        'id="ws-exchange"',
        'id="ws-timeframe"',
        'data-layout="single"',
        'data-layout="topdown_tabs"',
        'data-layout="topdown_grid"',
        'id="ws-ind-picker"',
        'id="ws-show-rejected"',
        "Demo proposals",
        "Clear agent proposals",
        'id="chat-root"',
        'hx-get="/api/chart/annotations/panel"',
        "copilot:annotations-changed from:body",
    ):
        assert marker in page, marker
    # Nav link, marked active on this page.
    assert re.search(r'<a href="/workspace" class="nav-link nav-link-active"', page)
    # Page defaults: the saved test symbol and the default top-down stack.
    assert _attr(page, "data-symbol") == "RELIANCE"
    assert _attr(page, "data-exchange") == "NSE"
    assert json.loads(_attr(page, "data-stack")) == ["M", "W", "D", "1h"]
    assert _attr(page, "data-tf-explicit") == "false"


def test_workspace_loads_its_modules_and_no_inline_script(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/workspace").text
    modules = re.findall(r'<script type="module" src="([^"]+)"></script>', page)
    # The shared confirmation modal (base.html, Phase 9), the workspace module
    # and, since Phase 5, the chat panel module.
    assert len(modules) == 3
    assert modules[0].endswith("/static/js/modal.js")
    assert modules[1].endswith("/static/js/workspace/workspace.js")
    assert modules[2].endswith("/static/js/chat/chat.js")
    assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page) is None
    assert " style=" not in page and "<style" not in page
    assert " onclick=" not in page and "hx-on" not in page
    assert "javascript:" not in page


def test_workspace_csp_header(admin_client: LoggedIn) -> None:
    response = admin_client.client.get("/workspace")
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert "script-src 'self'" in CONTENT_SECURITY_POLICY


def test_workspace_query_parameters(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/workspace?symbol=infy&exchange=bse&tf=W").text
    assert _attr(page, "data-symbol") == "INFY"
    assert _attr(page, "data-exchange") == "BSE"
    assert _attr(page, "data-tf") == "W"
    assert _attr(page, "data-tf-explicit") == "true"


def test_workspace_rejects_bad_parameters_quietly(admin_client: LoggedIn) -> None:
    page = admin_client.client.get(
        "/workspace",
        params={"symbol": '"><script>x</script>', "exchange": "NOPE", "tf": "17q"},
    ).text
    assert "<script>x" not in page
    assert _attr(page, "data-symbol") == "RELIANCE"
    assert _attr(page, "data-exchange") == "NSE"
    assert _attr(page, "data-tf-explicit") == "false"


def test_timeframe_switcher_lists_custom_timeframes(admin_client: LoggedIn, app: FastAPI) -> None:
    with app.state.session_factory() as db:
        timeframe_service.apply_discovery(
            db, load_fixture("intervals_sample.json")["data"], SettingsService()
        )
        timeframe_service.create_custom_timeframe(db, "75m")
        timeframe_service.create_custom_timeframe(db, "Quarterly")
        db.commit()
    page = admin_client.client.get("/workspace?tf=75m").text
    select = page.split('<select id="ws-timeframe"')[1].split("</select>")[0]
    options = re.findall(r'<option value="([^"]+)"', select)
    assert "75m" in options and "Q" in options
    # Sorted by bar length: 75m sits after 1h, Q after M.
    assert options.index("75m") > options.index("1h")
    assert options.index("Q") > options.index("M")
    codes = [code for code, _label in json.loads(_attr(page, "data-timeframes"))]
    assert codes == options
    assert _attr(page, "data-tf") == "75m"
    assert _attr(page, "data-tf-explicit") == "true"


@pytest.mark.parametrize("name", ["openalgo-charts.mjs", "openalgo-charts.draw.mjs"])
def test_vendor_modules_served_as_javascript(admin_client: LoggedIn, name: str) -> None:
    response = admin_client.client.get(f"{VENDOR}/{name}")
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] in JS_TYPES
    # nosniff is on, so a wrong MIME type would stop the module from running.
    assert response.headers["x-content-type-options"] == "nosniff"


def test_vendor_licence_and_readme_present(admin_client: LoggedIn) -> None:
    for name in ("LICENSE", "NOTICE", "README.md"):
        assert admin_client.client.get(f"{VENDOR}/{name}").status_code == 200, name
    readme = (STATIC / "vendor" / "openalgo-charts" / "2.7.5" / "README.md").read_text("utf-8")
    assert "2.7.5" in readme


def test_draw_tier_imports_the_vendored_base_by_relative_path() -> None:
    draw = (STATIC / "vendor" / "openalgo-charts" / "2.7.5" / "openalgo-charts.draw.mjs").read_text(
        "utf-8"
    )
    # Minified: import{...}from"./openalgo-charts.mjs". No dynamic imports.
    specifiers = set(re.findall(r'from\s*"(\.{1,2}/[^"]+)"', draw))
    assert specifiers == {"./openalgo-charts.mjs"}
    assert "import(" not in draw


@pytest.mark.parametrize("path", sorted(p.name for p in WORKSPACE_JS.glob("*.js")))
def test_workspace_modules_served_as_javascript(admin_client: LoggedIn, path: str) -> None:
    response = admin_client.client.get(f"/static/js/workspace/{path}")
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] in JS_TYPES
