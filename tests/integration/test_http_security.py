"""Host allow-list, Origin checks, security headers and the cross-site fetch guard."""

from __future__ import annotations

import re
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.core.http_security import CONTENT_SECURITY_POLICY
from app.services.secrets_service import OPENALGO_API_KEY
from tests.conftest import TEST_ADMIN_PASSWORD, TEST_ADMIN_USERNAME, LoggedIn, create_admin
from tests.fixtures.fake_openalgo import FAKE_API_KEY, FakeOpenAlgo, install_fakes

_CSRF_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')
REBIND_URL = "http://rebind.attacker.example:8100"
SETUP_PASSWORD = "attacker-chosen-pass"  # throwaway, test-only


def _token(html: str) -> str:
    match = _CSRF_FIELD.search(html)
    assert match
    return match.group(1)


@pytest.fixture
def foreign(app: FastAPI) -> Iterator[TestClient]:
    """A client whose requests carry a rebinding attacker's Host name."""
    with TestClient(app, base_url=REBIND_URL, follow_redirects=False) as c:
        yield c


# Host header (DNS rebinding).


def test_foreign_host_refused_on_setup(app: FastAPI, foreign: TestClient) -> None:
    assert foreign.get("/setup").status_code == 400
    response = foreign.post(
        "/setup",
        data={"username": "mallory", "password": SETUP_PASSWORD, "confirm": SETUP_PASSWORD},
    )
    assert response.status_code == 400
    with app.state.session_factory() as db:
        from app.db.repositories import users as users_repo

        assert not users_repo.any_exist(db)  # no admin was created


def test_foreign_host_refused_on_login(app: FastAPI, foreign: TestClient) -> None:
    with app.state.session_factory() as db:
        create_admin(db, app.state.password_hasher)
    assert foreign.get("/login").status_code == 400
    response = foreign.post(
        "/login", data={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD}
    )
    assert response.status_code == 400


def test_foreign_host_refused_everywhere(foreign: TestClient) -> None:
    for path in ("/", "/healthz", "/static/js/app.js", "/api/bars"):
        assert foreign.get(path).status_code == 400, path


@pytest.mark.parametrize(
    "base_url", ["http://127.0.0.1:8100", "http://localhost:8100", "http://[::1]:8100"]
)
def test_loopback_names_are_accepted(app: FastAPI, base_url: str) -> None:
    with TestClient(app, base_url=base_url, follow_redirects=False) as c:
        assert c.get("/healthz").status_code == 200
        assert c.get("/setup").status_code == 200


# Origin and Referer on unsafe requests.


def _setup_form(client: TestClient) -> dict[str, str]:
    token = _token(client.get("/setup").text)
    return {
        "csrf_token": token,
        "username": "owner",
        "password": SETUP_PASSWORD,
        "confirm": SETUP_PASSWORD,
    }


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://attacker.example"},
        {"Origin": "http://127.0.0.1:5000"},  # another local tool: same site, other origin
        {"Origin": "null"},
        {"Referer": "http://attacker.example/page"},
        {"Referer": "http://localhost:3000/"},
    ],
)
def test_foreign_origin_rejected_even_with_valid_token(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = client.post("/setup", data=_setup_form(client), headers=headers)
    assert response.status_code == 403


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": "http://127.0.0.1:8100"},
        {"Origin": "http://localhost:8100"},
        {"Referer": "http://127.0.0.1:8100/setup"},
    ],
)
def test_own_origin_accepted(client: TestClient, headers: dict[str, str]) -> None:
    response = client.post("/setup", data=_setup_form(client), headers=headers)
    assert response.status_code == 303


# Security headers.


def test_security_headers_on_every_response(admin_client: LoggedIn) -> None:
    c = admin_client.client
    for path in ("/", "/settings?tab=secrets", "/static/css/app.css", "/no-such-page", "/healthz"):
        response = c.get(path)
        assert response.headers["x-frame-options"] == "DENY", path
        assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert response.headers["referrer-policy"] == "same-origin"
        assert response.headers["x-content-type-options"] == "nosniff"


def test_templates_have_no_inline_script_or_style(admin_client: LoggedIn) -> None:
    """script-src and style-src are 'self' only, so pages must not inline either."""
    for path in ("/", "/settings", "/settings?tab=secrets", "/data-check", "/timeframes"):
        html = admin_client.client.get(path).text
        assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html) is None, path
        assert " style=" not in html and "<style" not in html, path
        assert " onclick=" not in html and "hx-on" not in html, path


# Cross-site subresource requests to data endpoints.


@pytest.fixture
def fake() -> FakeOpenAlgo:
    return FakeOpenAlgo()


@pytest.fixture
def data_app(settings: Settings, db_path: object, fake: FakeOpenAlgo) -> FastAPI:
    from app.main import create_app

    application = create_app(settings)
    install_fakes(application, fake)
    return application


@pytest.fixture
def data_admin(data_app: FastAPI) -> Iterator[TestClient]:
    from tests.conftest import login_as

    with TestClient(data_app, base_url="http://127.0.0.1:8100", follow_redirects=False) as c:
        with data_app.state.session_factory() as db:
            user = create_admin(db, data_app.state.password_hasher)
            data_app.state.secrets_service.put(db, OPENALGO_API_KEY, FAKE_API_KEY)
        login_as(c, user.id)
        yield c


BARS = {"symbol": "RELIANCE", "exchange": "NSE", "interval": "D", "from": "2026-12-01"}


@pytest.mark.parametrize("site", ["same-site", "cross-site"])
@pytest.mark.parametrize("path", ["/api/bars", "/data-check/result", "/api/coverage"])
def test_cross_site_subresource_refused(
    data_admin: TestClient, fake: FakeOpenAlgo, site: str, path: str
) -> None:
    response = data_admin.get(path, params=BARS, headers={"Sec-Fetch-Site": site})
    assert response.status_code == 403
    assert response.json()["error_type"] == "cross_site"
    assert fake.history_calls == []


@pytest.mark.parametrize("site", ["same-origin", "none", None])
def test_own_pages_and_typed_urls_allowed(
    data_admin: TestClient, fake: FakeOpenAlgo, site: str | None
) -> None:
    headers = {"Sec-Fetch-Site": site} if site else {}
    response = data_admin.get("/api/bars", params=BARS, headers=headers)
    assert response.status_code == 200
    assert fake.history_calls


def test_fetch_guard_leaves_other_pages_alone(data_admin: TestClient) -> None:
    # Following a link from another local tool to a normal page is fine.
    response = data_admin.get("/settings", headers={"Sec-Fetch-Site": "same-site"})
    assert response.status_code == 200
