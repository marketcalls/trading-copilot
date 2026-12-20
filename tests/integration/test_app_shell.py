"""App factory, middleware order, auth gates, sessions and CSRF."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from app.api.deps import get_current_user, require_setup_done, require_setup_pending
from app.core.sessions import KEY_CSRF, KEY_ISSUED_AT, KEY_USER_ID, SESSION_COOKIE
from app.db.models import User
from app.templating import render
from tests.conftest import LoggedIn, create_admin, login_as


def _add_probe_routes(app: FastAPI) -> None:
    router = APIRouter()

    @router.get("/_probe/page", response_class=HTMLResponse)
    def page(request: Request, user: User = Depends(get_current_user)) -> HTMLResponse:
        return render(request, "base.html", active_nav="dashboard")

    @router.post("/_probe/echo")
    async def echo(request: Request, user: User = Depends(get_current_user)) -> dict[str, str]:
        form = await request.form()
        return {"user": user.username, "value": str(form.get("value", ""))}

    @router.get("/api/_probe")
    def api(user: User = Depends(get_current_user)) -> dict[str, int]:
        return {"uid": user.id}

    @router.get("/_probe/login", dependencies=[Depends(require_setup_done)])
    def login_page() -> dict[str, bool]:
        return {"login": True}

    @router.get("/_probe/setup", dependencies=[Depends(require_setup_pending)])
    def setup_page() -> dict[str, bool]:
        return {"setup": True}

    app.include_router(router)


def test_healthz(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["x-request-id"]


def test_request_id_is_always_generated_server_side(client: TestClient) -> None:
    """A client id is ignored, so fetch_log rows of two requests never share one."""
    first = client.get("/healthz", headers={"X-Request-ID": "abc-123"}).headers["x-request-id"]
    second = client.get("/healthz", headers={"X-Request-ID": "abc-123"}).headers["x-request-id"]
    assert "abc-123" not in (first, second)
    assert first != second and len(first) == 16


def test_static_assets_served(client: TestClient) -> None:
    for path in ("/static/css/app.css", "/static/js/htmx.min.js", "/static/js/app.js"):
        assert client.get(path).status_code == 200, path


def test_no_openapi_docs(client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_routes_registered(app: FastAPI) -> None:
    from app.api import routes

    names = {m.__name__.rsplit(".", 1)[-1] for m in routes.ROUTE_MODULES}
    assert names == {
        "setup", "auth", "pages", "settings", "connection", "timeframes", "bars", "health",
        "indicators", "chart", "llm_auth", "llm_models", "chat", "attachments", "lessons",
        "settings_limits", "settings_analysis", "learning_pages", "learning_reflect", "learning",
        "skills", "skills_build", "skills_pages", "metrics", "dashboard_pages", "personas",
    }  # fmt: skip


def test_fresh_db_redirects_to_setup(app: FastAPI, client: TestClient) -> None:
    _add_probe_routes(app)
    response = client.get("/_probe/page")
    assert response.status_code == 303
    assert response.headers["location"] == "/setup"
    assert client.get("/_probe/login").headers["location"] == "/setup"
    assert client.get("/_probe/setup").json() == {"setup": True}


def test_login_redirect_keeps_next(app: FastAPI, client: TestClient) -> None:
    _add_probe_routes(app)
    with app.state.session_factory() as db:
        create_admin(db, app.state.password_hasher)
    response = client.get("/_probe/page?x=1")
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=/_probe/page%3Fx%3D1"
    assert client.get("/_probe/setup").status_code == 404
    assert client.get("/_probe/login").json() == {"login": True}


def test_htmx_and_api_unauthenticated(app: FastAPI, client: TestClient) -> None:
    _add_probe_routes(app)
    with app.state.session_factory() as db:
        create_admin(db, app.state.password_hasher)
    htmx = client.get("/_probe/page", headers={"HX-Request": "true"})
    assert htmx.status_code == 204
    assert htmx.headers["hx-redirect"].startswith("/login")
    api = client.get("/api/_probe")
    assert api.status_code == 401


def test_logged_in_page_renders_shell(app: FastAPI, admin_client: LoggedIn) -> None:
    _add_probe_routes(app)
    response = admin_client.client.get("/_probe/page")
    assert response.status_code == 200
    html = response.text
    assert '<meta name="csrf-token" content="' in html
    assert admin_client.csrf in html
    assert "X-CSRF-Token" in html
    for label in ("Dashboard", "Data check", "Timeframes", "Settings", "Log out"):
        assert label in html
    assert 'aria-current="page"' in html
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Path=/" in cookie


def test_csrf_required_for_post(app: FastAPI, admin_client: LoggedIn) -> None:
    _add_probe_routes(app)
    c = admin_client.client
    assert c.post("/_probe/echo", data={"value": "1"}).status_code == 403
    assert c.post("/_probe/echo", data={"value": "1", "csrf_token": "wrong"}).status_code == 403
    assert c.post("/_probe/echo", headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert c.post("/_probe/echo", json={"value": "1"}).status_code == 403


def test_csrf_form_field_accepted(app: FastAPI, admin_client: LoggedIn) -> None:
    _add_probe_routes(app)
    response = admin_client.client.post(
        "/_probe/echo", data={"value": "hello", "csrf_token": admin_client.csrf}
    )
    assert response.status_code == 200
    # The body was buffered for the CSRF check and replayed to the route.
    assert response.json() == {"user": "admin", "value": "hello"}


def test_csrf_multipart_accepted(app: FastAPI, admin_client: LoggedIn) -> None:
    _add_probe_routes(app)
    response = admin_client.client.post(
        "/_probe/echo",
        data={"value": "m", "csrf_token": admin_client.csrf},
        files={"upload": ("a.txt", b"abc", "text/plain")},
    )
    assert response.status_code == 200
    assert response.json()["value"] == "m"


def test_csrf_header_accepted(app: FastAPI, admin_client: LoggedIn) -> None:
    _add_probe_routes(app)
    response = admin_client.client.post(
        "/_probe/echo",
        data={"value": "hx"},
        headers={"X-CSRF-Token": admin_client.csrf, "HX-Request": "true"},
    )
    assert response.status_code == 200
    assert response.json()["value"] == "hx"


def test_tampered_session_cookie_ignored(app: FastAPI, client: TestClient) -> None:
    _add_probe_routes(app)
    with app.state.session_factory() as db:
        user = create_admin(db, app.state.password_hasher)
    login_as(client, user.id)
    good = client.cookies.get(SESSION_COOKIE)
    assert good
    client.cookies.set(SESSION_COOKIE, good[:-2] + ("AA" if good[-2:] != "AA" else "BB"))
    assert client.get("/_probe/page").status_code == 303


def test_absolute_session_lifetime(app: FastAPI, client: TestClient) -> None:
    _add_probe_routes(app)
    with app.state.session_factory() as db:
        user = create_admin(db, app.state.password_hasher)
    old = int(time.time()) - app.state.session_serializer.max_age_seconds - 10
    cookie = app.state.session_serializer.dumps(
        {KEY_USER_ID: user.id, KEY_ISSUED_AT: old, KEY_CSRF: "t"}
    )
    client.cookies.set(SESSION_COOKIE, cookie)
    assert client.get("/_probe/page").status_code == 303


def test_idle_timeout(app: FastAPI) -> None:
    serializer = app.state.session_serializer
    cookie = serializer.dumps({KEY_USER_ID: 1})
    assert serializer.loads(cookie) == {KEY_USER_ID: 1}
    serializer.idle_seconds = -1  # every signature is now older than the idle limit
    assert serializer.loads(cookie) == {}


def test_session_cookie_not_set_for_static(client: TestClient) -> None:
    assert "set-cookie" not in client.get("/static/js/app.js").headers


def test_anonymous_session_gets_csrf_for_login_forms(app: FastAPI, client: TestClient) -> None:
    router = APIRouter()

    # The access guard sends every undeclared route to /setup while no user
    # exists, so the probe opts out the same way the real /setup page does.
    @router.get(
        "/_probe/anon",
        response_class=HTMLResponse,
        dependencies=[Depends(require_setup_pending)],
    )
    def anon(request: Request) -> HTMLResponse:
        return render(request, "base.html")

    app.include_router(router)
    response = client.get("/_probe/anon")
    assert response.status_code == 200
    assert "Log out" not in response.text  # no nav without a user
    assert SESSION_COOKIE in response.headers["set-cookie"]
