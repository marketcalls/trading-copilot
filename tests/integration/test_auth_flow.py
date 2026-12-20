"""First-run setup, login, logout, lockout and the global access guard."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.routes import auth as auth_routes
from app.config import Settings
from app.core.guards import match_route
from app.core.security import PasswordHasher
from app.core.sessions import SESSION_COOKIE
from app.db.base import utcnow
from app.db.repositories import users as users_repo
from app.services import setup_service
from tests.conftest import TEST_ADMIN_PASSWORD, TEST_ADMIN_USERNAME, LoggedIn, create_admin

NEW_PASSWORD = "a-long-test-passphrase"  # throwaway, test-only
_CSRF_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')


def csrf_from(html: str) -> str:
    match = _CSRF_FIELD.search(html)
    assert match, "page has no CSRF field"
    return match.group(1)


def _admin(app: FastAPI) -> None:
    with app.state.session_factory() as db:
        create_admin(db, app.state.password_hasher)


def _login(client: TestClient, password: str = TEST_ADMIN_PASSWORD, **extra: str):
    token = csrf_from(client.get("/login").text)
    data = {"csrf_token": token, "username": TEST_ADMIN_USERNAME, "password": password, **extra}
    return client.post("/login", data=data)


def _served(app: FastAPI, method: str, path: str) -> bool:
    """Whether a route exists, without calling it (some routes reach OpenAlgo)."""
    scope = {"type": "http", "method": method, "path": path, "root_path": "", "app": app}
    matched, _ = match_route(app.router.routes, scope)
    return matched


# First run.


@pytest.mark.parametrize(
    "path", ["/", "/settings", "/settings?tab=secrets", "/login", "/data-check", "/timeframes"]
)
def test_first_run_redirects_everything_to_setup(client: TestClient, path: str) -> None:
    response = client.get(path)
    if response.status_code == 404:
        pytest.skip(f"{path} is not served yet (owned by another feature)")
    assert response.status_code == 303
    assert response.headers["location"] == "/setup"


def test_first_run_htmx_and_post_redirect_to_setup(client: TestClient) -> None:
    htmx = client.get("/settings", headers={"HX-Request": "true"})
    assert htmx.status_code == 204
    assert htmx.headers["hx-redirect"] == "/setup"
    post = client.post("/settings/general", data={"theme": "dark"})
    assert post.status_code == 303
    assert post.headers["location"] == "/setup"


def test_public_paths_work_before_setup(client: TestClient) -> None:
    assert client.get("/healthz").status_code == 200
    assert client.get("/static/css/app.css").status_code == 200
    page = client.get("/setup")
    assert page.status_code == 200
    assert "Create the admin account" in page.text
    assert 'name="csrf_token"' in page.text


def test_setup_requires_csrf(client: TestClient) -> None:
    client.get("/setup")
    response = client.post(
        "/setup",
        data={"username": "admin", "password": NEW_PASSWORD, "confirm": NEW_PASSWORD},
    )
    assert response.status_code == 403


@pytest.mark.parametrize(
    ("username", "password", "confirm", "field_message"),
    [
        ("admin", "elevenchars", "elevenchars", "at least 12 characters"),
        ("admin", NEW_PASSWORD, NEW_PASSWORD + "x", "do not match"),
        ("a", NEW_PASSWORD, NEW_PASSWORD, "Username must be"),
        ("bad name!", NEW_PASSWORD, NEW_PASSWORD, "Username must be"),
        ("admin", " " + NEW_PASSWORD, " " + NEW_PASSWORD, "whitespace"),
    ],
)
def test_setup_validation(
    app: FastAPI,
    client: TestClient,
    username: str,
    password: str,
    confirm: str,
    field_message: str,
) -> None:
    token = csrf_from(client.get("/setup").text)
    response = client.post(
        "/setup",
        data={"csrf_token": token, "username": username, "password": password, "confirm": confirm},
    )
    assert response.status_code == 400
    assert field_message in response.text
    assert password not in response.text  # passwords are never echoed
    with app.state.session_factory() as db:
        assert users_repo.count(db) == 0


def test_setup_creates_admin_once_then_404(app: FastAPI, client: TestClient) -> None:
    token = csrf_from(client.get("/setup").text)
    response = client.post(
        "/setup",
        data={
            "csrf_token": token,
            "username": "  owner  ",
            "password": NEW_PASSWORD,
            "confirm": NEW_PASSWORD,
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=secrets"

    with app.state.session_factory() as db:
        users = [users_repo.first(db)]
        assert users_repo.count(db) == 1
    user = users[0]
    assert user is not None and user.username == "owner"
    assert user.password_hash.startswith("$argon2id$")
    assert NEW_PASSWORD not in user.password_hash

    # The new session is logged in and lands on the settings page.
    page = client.get("/settings?tab=secrets")
    assert page.status_code == 200
    assert "Admin account created" in page.text

    # Setup is gone for everyone, logged in or not.
    assert client.get("/setup").status_code == 404
    token = csrf_from(page.text)
    replay = client.post(
        "/setup",
        data={
            "csrf_token": token,
            "username": "intruder",
            "password": NEW_PASSWORD,
            "confirm": NEW_PASSWORD,
        },
    )
    assert replay.status_code == 404
    client.cookies.clear()
    assert client.get("/setup").status_code == 404
    with app.state.session_factory() as db:
        assert users_repo.count(db) == 1


def test_setup_service_is_atomic(
    settings: Settings, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    hasher = PasswordHasher(settings.pepper_bytes)
    setup_service.create_admin(
        db, hasher, username="first", password=NEW_PASSWORD, confirm=NEW_PASSWORD
    )
    with pytest.raises(setup_service.SetupAlreadyDoneError):
        setup_service.create_admin(
            db, hasher, username="second", password=NEW_PASSWORD, confirm=NEW_PASSWORD
        )
    # Simulate the race: the pre-check passes, but the guarded INSERT must
    # still refuse because a row exists by the time it runs.
    monkeypatch.setattr(setup_service, "setup_pending", lambda _db: True)
    with pytest.raises(setup_service.SetupAlreadyDoneError):
        setup_service.create_admin(
            db, hasher, username="third", password=NEW_PASSWORD, confirm=NEW_PASSWORD
        )
    assert users_repo.count(db) == 1
    assert users_repo.get_by_username(db, "first") is not None


# Login and logout.


def test_login_page_and_success(app: FastAPI, client: TestClient) -> None:
    _admin(app)
    assert client.get("/").headers["location"] == "/login"
    page = client.get("/login")
    assert page.status_code == 200
    assert "Sign in" in page.text
    assert "Log out" not in page.text

    response = _login(client)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert "HttpOnly" in response.headers["set-cookie"]
    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert "Dashboard" in dashboard.text and "Log out" in dashboard.text

    with app.state.session_factory() as db:
        user = users_repo.get_by_username(db, TEST_ADMIN_USERNAME)
        assert user is not None and user.last_login_at is not None

    # Already logged in: /login bounces to the target.
    again = client.get("/login?next=/settings")
    assert again.status_code == 303
    assert again.headers["location"] == "/settings"


def test_login_changes_session_cookie(app: FastAPI, client: TestClient) -> None:
    _admin(app)
    client.get("/login")
    before = client.cookies.get(SESSION_COOKIE)
    _login(client)
    after = client.cookies.get(SESSION_COOKIE)
    assert before and after and before != after


def test_login_follows_safe_next_only(app: FastAPI, client: TestClient) -> None:
    _admin(app)
    redirect = client.get("/settings?tab=secrets")
    assert redirect.headers["location"] == "/login?next=/settings%3Ftab%3Dsecrets"
    ok = _login(client, next="/settings?tab=secrets")
    assert ok.headers["location"] == "/settings?tab=secrets"

    client.cookies.clear()
    for evil in ("//evil.example/x", "https://evil.example/", "/\\evil.example"):
        response = _login(client, next=evil)
        assert response.status_code == 303
        assert response.headers["location"] == "/"
        client.cookies.clear()


def test_login_failure_messages_do_not_reveal_username(app: FastAPI, client: TestClient) -> None:
    _admin(app)
    wrong = _login(client, password="not-the-password")
    assert wrong.status_code == 400
    assert "Invalid username or password." in wrong.text
    assert "not-the-password" not in wrong.text

    token = csrf_from(client.get("/login").text)
    unknown = client.post(
        "/login", data={"csrf_token": token, "username": "nobody", "password": "whatever-123"}
    )
    assert unknown.status_code == 400
    assert "Invalid username or password." in unknown.text
    assert client.get("/").status_code == 303  # still logged out


def test_login_requires_csrf(app: FastAPI, client: TestClient) -> None:
    _admin(app)
    client.get("/login")
    response = client.post(
        "/login", data={"username": TEST_ADMIN_USERNAME, "password": TEST_ADMIN_PASSWORD}
    )
    assert response.status_code == 403


def test_lockout_after_repeated_failures(app: FastAPI, client: TestClient) -> None:
    _admin(app)
    limit = auth_routes.MAX_FAILED_LOGINS
    for attempt in range(1, limit):
        response = _login(client, password=f"wrong-password-{attempt}")
        assert response.status_code == 400
    locked = _login(client, password="wrong-password-final")
    assert locked.status_code == 429
    assert "Too many failed attempts" in locked.text

    # Even the right password is refused while locked.
    refused = _login(client)
    assert refused.status_code == 429
    assert client.get("/").status_code == 303

    with app.state.session_factory() as db:
        user = users_repo.get_by_username(db, TEST_ADMIN_USERNAME)
        assert user is not None
        assert user.failed_logins == limit
        assert user.locked_until is not None and user.locked_until > utcnow()
        # Let the lock expire.
        user.locked_until = utcnow() - timedelta(seconds=1)
        db.commit()

    # After expiry the counter starts again at 0: one stray failure does not
    # relock, so one wrong attempt per lock period cannot keep the owner out.
    after = _login(client, password="wrong-again-1234")
    assert after.status_code == 400
    with app.state.session_factory() as db:
        user = users_repo.get_by_username(db, TEST_ADMIN_USERNAME)
        assert user is not None
        assert user.failed_logins == 1 and user.locked_until is None

    ok = _login(client)
    assert ok.status_code == 303
    with app.state.session_factory() as db:
        user = users_repo.get_by_username(db, TEST_ADMIN_USERNAME)
        assert user is not None
        assert user.failed_logins == 0 and user.locked_until is None


def test_concurrent_failures_are_all_counted(app: FastAPI, client: TestClient) -> None:
    """Parallel wrong passwords cannot slip past the lockout (atomic counting)."""
    from concurrent.futures import ThreadPoolExecutor

    _admin(app)
    hasher = app.state.password_hasher
    verified: list[int] = []
    real_verify = hasher.verify

    def counting_verify(password_hash: str, password: str) -> bool:
        verified.append(1)
        return bool(real_verify(password_hash, password))

    hasher.verify = counting_verify
    token = csrf_from(client.get("/login").text)

    def attempt(n: int) -> int:
        data = {"csrf_token": token, "username": TEST_ADMIN_USERNAME, "password": f"wrong-{n}"}
        return client.post("/login", data=data).status_code

    try:
        with ThreadPoolExecutor(max_workers=12) as pool:
            codes = list(pool.map(attempt, range(12)))
    finally:
        hasher.verify = real_verify

    limit = auth_routes.MAX_FAILED_LOGINS
    assert len(verified) == limit  # no more than the limit ever reached argon2
    assert codes.count(400) == limit - 1
    assert codes.count(429) == 12 - (limit - 1)
    with app.state.session_factory() as db:
        user = users_repo.get_by_username(db, TEST_ADMIN_USERNAME)
        assert user is not None
        assert user.failed_logins == limit
        assert user.locked_until is not None and user.locked_until > utcnow()


def test_record_login_failure_is_atomic_sql(app: FastAPI, client: TestClient) -> None:
    """The repo increments in SQL, so a stale ORM copy cannot overwrite the count."""
    _admin(app)
    lock_until = utcnow() + timedelta(minutes=15)
    with app.state.session_factory() as first, app.state.session_factory() as second:
        user_a = users_repo.get_by_username(first, TEST_ADMIN_USERNAME)
        user_b = users_repo.get_by_username(second, TEST_ADMIN_USERNAME)
        assert user_a is not None and user_b is not None
        # Both sessions loaded failed_logins == 0 before either wrote.
        count_a, _ = users_repo.record_login_failure(
            first, user_a.id, max_failures=2, lock_until=lock_until
        )
        first.commit()
        count_b, locked = users_repo.record_login_failure(
            second, user_b.id, max_failures=2, lock_until=lock_until
        )
        second.commit()
    assert (count_a, count_b) == (1, 2)
    assert locked is not None and abs((locked - lock_until).total_seconds()) < 1


def test_unlock_script_clears_lock(app: FastAPI, client: TestClient, settings: Settings) -> None:
    from scripts.unlock_admin import unlock_accounts

    _admin(app)
    with app.state.session_factory() as db:
        user = users_repo.get_by_username(db, TEST_ADMIN_USERNAME)
        assert user is not None
        user.failed_logins = 9
        user.locked_until = utcnow() + timedelta(minutes=10)
        db.commit()
    assert unlock_accounts(settings) == 1
    assert _login(client).status_code == 303


def test_logout_revokes_copied_cookie(admin_client: LoggedIn) -> None:
    """A cookie copied before logout stops working after logout (session epoch)."""
    c = admin_client.client
    c.cookies.clear()
    assert _login(c).status_code == 303  # a real login through the form
    assert c.get("/").status_code == 200
    copied = c.cookies.get(SESSION_COOKIE)
    assert copied
    token = csrf_from(c.get("/settings").text)
    assert c.post("/logout", data={"csrf_token": token}).status_code == 303

    # Replay the copy taken before logout, as someone holding it would.
    c.cookies.clear()
    c.cookies.set(SESSION_COOKIE, copied)
    response = c.get("/")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")
    # The stale cookie is dropped and a fresh login still works.
    assert _login(c).status_code == 303
    assert c.get("/").status_code == 200


def test_logout(admin_client: LoggedIn) -> None:
    c = admin_client.client
    assert c.get("/").status_code == 200
    assert c.post("/logout").status_code == 403  # CSRF applies to logout too
    response = c.post("/logout", data={"csrf_token": admin_client.csrf})
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    page = c.get("/login")
    assert "You have been logged out." in page.text
    assert c.get("/").status_code == 303
    assert c.get("/settings").headers["location"] == "/login?next=/settings"


# The guard.

PROTECTED_GETS = [
    "/",
    "/settings",
    "/settings?tab=secrets",
    "/data-check",
    "/data-check/result",
    "/timeframes",
]
PROTECTED_API = ["/api/bars", "/api/coverage"]
PROTECTED_POSTS = [
    "/settings/general",
    "/settings/openalgo/key",
    "/settings/openalgo/key/delete",
    "/settings/openalgo/test",
    "/settings/openalgo/probe",
    "/timeframes/rediscover",
    "/logout",
]


@pytest.mark.parametrize("path", PROTECTED_GETS)
def test_protected_pages_redirect_to_login(app: FastAPI, client: TestClient, path: str) -> None:
    _admin(app)
    if not _served(app, "GET", path.split("?", 1)[0]):
        pytest.skip(f"{path} is not served yet (owned by another feature)")
    response = client.get(path)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")
    htmx = client.get(path, headers={"HX-Request": "true"})
    assert htmx.status_code == 204
    assert htmx.headers["hx-redirect"].startswith("/login")


@pytest.mark.parametrize("path", PROTECTED_API)
def test_protected_api_returns_401(app: FastAPI, client: TestClient, path: str) -> None:
    _admin(app)
    if not _served(app, "GET", path):
        pytest.skip(f"{path} is not served yet (owned by another feature)")
    response = client.get(path, params={"symbol": "RELIANCE", "exchange": "NSE", "interval": "D"})
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}


@pytest.mark.parametrize("path", PROTECTED_POSTS)
def test_protected_posts_redirect_to_login(app: FastAPI, client: TestClient, path: str) -> None:
    _admin(app)
    if not _served(app, "POST", path):
        pytest.skip(f"{path} is not served yet (owned by another feature)")
    response = client.post(path, data={"x": "1"})
    # The guard runs before CSRF, so a stale tab is sent to /login.
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_guard_denies_routes_without_auth_dependency(app: FastAPI, client: TestClient) -> None:
    """Default deny: a route that forgot get_current_user is still protected."""
    router = APIRouter()

    @router.get("/_probe/unguarded")
    def unguarded() -> dict[str, bool]:
        return {"leaked": True}

    @router.get("/api/_probe/unguarded")
    def unguarded_api() -> dict[str, bool]:
        return {"leaked": True}

    app.include_router(router)
    assert client.get("/_probe/unguarded").headers["location"] == "/setup"
    _admin(app)
    response = client.get("/_probe/unguarded")
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=/_probe/unguarded"
    api = client.get("/api/_probe/unguarded")
    assert api.status_code == 401
    assert api.json() == {"detail": "Not authenticated"}


def test_unknown_paths_are_plain_404(app: FastAPI, client: TestClient) -> None:
    _admin(app)
    assert client.get("/no-such-page").status_code == 404
