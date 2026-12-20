"""The /settings/chatgpt/* routes: loopback refusal, CSRF, login gate, no token leaks."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from markupsafe import escape

from app.api.routes.llm_auth import valid_authorize_url
from app.db.repositories import users as users_repo
from app.services.llm import oauth
from app.services.llm.oauth import errors
from app.services.llm.oauth.record import parse_record
from tests.conftest import TEST_ADMIN_USERNAME, create_admin, login_as
from tests.fakes.fake_siwc import SyntheticIssuer, browser_get, running_issuer

BASE = "http://127.0.0.1:8100"


@pytest.fixture
def issuer(test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[SyntheticIssuer]:
    with running_issuer(monkeypatch) as instance:
        yield instance


def _client(app: FastAPI, peer: str) -> TestClient:
    return TestClient(app, base_url=BASE, follow_redirects=False, client=(peer, 50000))


class Session:
    def __init__(self, client: TestClient, csrf: str) -> None:
        self.client = client
        self.csrf = csrf

    def post(self, path: str, *, data: dict[str, str] | None = None, **headers: str):
        return self.client.post(
            path,
            data=data,
            headers={"X-CSRF-Token": self.csrf, "Accept": "application/json", **headers},
        )


@pytest.fixture
def make_session(app: FastAPI, issuer: SyntheticIssuer) -> Iterator[object]:
    opened: list[TestClient] = []

    def factory(peer: str = "127.0.0.1") -> Session:
        client = _client(app, peer)
        client.__enter__()
        opened.append(client)
        # The lifespan configured the service on port 1455; tests use an
        # ephemeral port so they never compete with a real sign-in.
        oauth.configure(app.state.session_factory, app.state.secrets_service, preferred_port=0)
        with app.state.session_factory() as db:
            user = users_repo.get_by_username(db, TEST_ADMIN_USERNAME)
            if user is None:
                user = create_admin(db, app.state.password_hasher)
        return Session(client, login_as(client, user.id))

    yield factory
    for client in opened:
        client.__exit__(None, None, None)


def store_record(app: FastAPI, record: dict[str, object]) -> None:
    from app.services.llm.oauth.constants import SECRET_NAME

    with app.state.session_factory() as db:
        app.state.secrets_service.put(db, SECRET_NAME, json.dumps(record))
    service = oauth.get_service()
    assert service is not None
    service.vault.forget_cache()


def wait_login(session: Session, *, seconds: float = 10.0) -> dict[str, object]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        status = session.client.get(
            "/settings/chatgpt/status", headers={"Accept": "application/json"}
        ).json()
        if status["login"]["state"] != "waiting":
            return status
        time.sleep(0.05)
    raise AssertionError("sign-in still waiting")


# Gates.


def test_routes_require_login(client: TestClient) -> None:
    for method, path in (
        ("get", "/settings/chatgpt/status"),
        ("post", "/settings/chatgpt/login"),
        ("post", "/settings/chatgpt/cancel"),
        ("post", "/settings/chatgpt/disconnect"),
    ):
        response = getattr(client, method)(path)
        assert response.status_code in (303, 403), path
        if response.status_code == 303:
            assert response.headers["location"].startswith(("/setup", "/login"))


@pytest.mark.parametrize(
    "path",
    [
        "/settings/chatgpt/login",
        "/settings/chatgpt/cancel",
        "/settings/chatgpt/disconnect",
    ],
)
def test_unsafe_routes_need_csrf(make_session: object, path: str) -> None:
    session = make_session()  # type: ignore[operator]
    response = session.client.post(path, headers={"Accept": "application/json"})
    assert response.status_code == 403
    assert "CSRF" in response.text
    wrong = session.client.post(path, headers={"X-CSRF-Token": "wrong"})
    assert wrong.status_code == 403


def test_login_refused_for_non_loopback_peer(make_session: object) -> None:
    session = make_session("192.168.1.20")  # type: ignore[operator]
    response = session.post("/settings/chatgpt/login")
    assert response.status_code == 403
    assert response.json() == {"error": errors.LOOPBACK_ONLY}
    assert oauth.status()["login"]["state"] == "idle"


def test_login_refused_for_testclient_name_peer(make_session: object) -> None:
    session = make_session("testclient")  # type: ignore[operator]
    assert session.post("/settings/chatgpt/login").status_code == 403


@pytest.mark.parametrize(
    "header",
    [
        "X-Forwarded-For",
        "Forwarded",
        "X-Real-IP",
        "X-Forwarded-Host",
        "CF-Connecting-IP",
        "True-Client-IP",
    ],
)
def test_login_refused_with_forwarding_header(make_session: object, header: str) -> None:
    session = make_session()  # type: ignore[operator]
    response = session.post("/settings/chatgpt/login", **{header: "127.0.0.1"})
    assert response.status_code == 403
    assert response.json()["error"] == errors.LOOPBACK_ONLY


@pytest.mark.parametrize("peer", ["127.0.0.1", "127.0.0.9", "::1", "::ffff:127.0.0.1"])
def test_login_allowed_for_loopback_peers(
    make_session: object, issuer: SyntheticIssuer, peer: str
) -> None:
    session = make_session(peer)  # type: ignore[operator]
    response = session.post("/settings/chatgpt/login")
    assert response.status_code == 200, response.text
    url = response.json()["authorize_url"]
    assert valid_authorize_url(url)
    assert url.startswith(f"{issuer.origin}/api/accounts/authorize?")
    assert response.headers["cache-control"] == "no-store"
    session.post("/settings/chatgpt/cancel")


# Full sign-in through the routes.


def test_sign_in_status_and_sign_out(
    make_session: object, issuer: SyntheticIssuer, app: FastAPI
) -> None:
    session = make_session()  # type: ignore[operator]
    url = session.post("/settings/chatgpt/login").json()["authorize_url"]

    waiting = session.client.get("/settings/chatgpt/status", headers={"HX-Request": "true"})
    assert 'hx-trigger="every 2s"' in waiting.text
    assert "Waiting for sign-in" in waiting.text
    assert url not in waiting.text
    state = parse_qs(urlsplit(url).query)["state"][0]
    assert state not in waiting.text

    status_code, _page = browser_get(issuer.approve(url))
    assert status_code == 200
    status = wait_login(session)
    assert status["login"]["state"] == "authorized"
    assert status["connected"] is True
    assert status["email"] == "t***r@example.com"

    panel = session.client.get("/settings/chatgpt/status", headers={"HX-Request": "true"})
    assert "Signed in" in panel.text and "t***r@example.com" in panel.text
    assert 'hx-trigger="every 2s"' not in panel.text
    assert "trader@example.com" not in panel.text

    out = session.client.post(
        "/settings/chatgpt/disconnect",
        headers={"X-CSRF-Token": session.csrf, "HX-Request": "true"},
    )
    assert out.status_code == 200
    assert escape(errors.REVOKED) in out.text
    assert 'hx-swap-oob="true"' in out.text
    assert len(issuer.revoked) == 1
    assert oauth.status()["connected"] is False


def test_status_never_leaks_tokens(
    make_session: object, issuer: SyntheticIssuer, app: FastAPI
) -> None:
    session = make_session()  # type: ignore[operator]
    record = issuer.stored_record()
    store_record(app, record)
    tokens = record["tokens"]
    assert isinstance(tokens, dict)
    secrets = [
        tokens["access"],
        tokens["refresh"],
        tokens["id"],
        str(record["subject"]),
        str(record["email"]),
        str(record["client_id"]),
    ]
    responses = [
        session.client.get("/settings/chatgpt/status", headers={"Accept": "application/json"}),
        session.client.get("/settings/chatgpt/status", headers={"HX-Request": "true"}),
        session.client.get("/settings/chatgpt/status"),
        session.client.get("/settings?tab=secrets"),
    ]
    for response in responses:
        assert response.status_code == 200
        for secret in secrets:
            assert secret not in response.text
    data = responses[0].json()
    assert data["connected"] is True
    assert set(data) >= {"connected", "email", "fingerprint", "expires_at", "login"}
    assert all(isinstance(data[k], bool) for k in ("connected", "signed_in", "plan_usage_allowed"))


def test_logs_never_carry_tokens(
    make_session: object,
    issuer: SyntheticIssuer,
    app: FastAPI,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    session = make_session()  # type: ignore[operator]
    url = session.post("/settings/chatgpt/login").json()["authorize_url"]
    browser_get(issuer.approve(url))
    wait_login(session)
    with app.state.session_factory() as db:
        from app.services.llm.oauth.constants import SECRET_NAME

        text = app.state.secrets_service.get(db, SECRET_NAME)
    record = parse_record(text)
    assert record is not None and record.tokens is not None
    session.post("/settings/chatgpt/disconnect")
    query = parse_qs(urlsplit(url).query)
    for secret in (
        record.tokens.access,
        record.tokens.refresh,
        record.tokens.id_token,
        query["state"][0],
        query["nonce"][0],
        query["code_challenge"][0],
    ):
        assert secret not in caplog.text


def test_cancel_route(make_session: object, issuer: SyntheticIssuer) -> None:
    session = make_session()  # type: ignore[operator]
    session.post("/settings/chatgpt/login")
    response = session.client.post(
        "/settings/chatgpt/cancel", headers={"X-CSRF-Token": session.csrf, "HX-Request": "true"}
    )
    assert response.status_code == 200
    assert errors.CANCELLED in response.text
    assert oauth.status()["login"]["state"] == "cancelled"


def test_plain_form_disconnect_redirects_with_flash(
    make_session: object, issuer: SyntheticIssuer, app: FastAPI
) -> None:
    session = make_session()  # type: ignore[operator]
    store_record(app, issuer.stored_record())
    response = session.client.post(
        "/settings/chatgpt/disconnect", data={"csrf_token": session.csrf, "forget_account": "1"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=secrets"
    page = session.client.get("/settings?tab=secrets")
    assert escape(errors.REVOKED) in page.text
    assert oauth.status()["account_saved"] is False


def test_settings_page_shows_sign_in_panel(make_session: object, issuer: SyntheticIssuer) -> None:
    session = make_session()  # type: ignore[operator]
    html = session.client.get("/settings?tab=secrets").text
    assert 'id="chatgpt-panel"' in html
    assert "data-chatgpt-signin" in html
    assert "js/chatgpt-signin.js" in html
    assert f'data-test-issuer="{issuer.origin}"' in html
    assert "<script>" not in html  # no inline scripts (CSP)


def test_settings_page_has_no_test_issuer_in_production(
    make_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = make_session()  # type: ignore[operator]
    monkeypatch.delenv("COPILOT_ENV")
    html = session.client.get("/settings?tab=secrets").text
    assert "data-test-issuer" not in html


def test_sign_in_script_is_served(client: TestClient) -> None:
    response = client.get("/static/js/chatgpt-signin.js")
    assert response.status_code == 200
    assert "noopener" in response.text and "https://auth.openai.com" in response.text


# Authorize URL validation.


def test_valid_authorize_url_rules(issuer: SyntheticIssuer) -> None:
    good = (
        f"{issuer.origin}/api/accounts/authorize?client_id=x&response_type=code"
        "&redirect_uri=http%3A%2F%2F127.0.0.1%3A1455%2Fauth%2Fcallback"
        "&scope=openid+chatgpt.tokens.use.direct&state=s&nonce=n"
        "&code_challenge_method=S256&code_challenge=c"
    )
    assert valid_authorize_url(good)
    bad = [
        good.replace(issuer.origin, "https://evil.example"),
        good.replace("/api/accounts/authorize", "/authorize"),
        good + "#frag",
        good.replace("S256", "plain"),
        good.replace("+chatgpt.tokens.use.direct", ""),
        good.replace("127.0.0.1%3A1455", "localhost%3A1455"),
        good.replace("http%3A%2F%2F127", "https%3A%2F%2F127"),
        good.replace("%2Fauth%2Fcallback", "%2Fother"),
        good.replace("127.0.0.1%3A1455", "127.0.0.1"),
        good + "&redirect_uri=http%3A%2F%2F127.0.0.1%3A9%2Fauth%2Fcallback",
        good.replace("&state=s", ""),
        good.replace("&nonce=n", ""),
        good.replace("://127.0.0.1", "://user@127.0.0.1"),
    ]
    for url in bad:
        assert not valid_authorize_url(url), url


def test_production_authorize_url_must_be_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COPILOT_ENV", raising=False)
    url = (
        "https://auth.openai.com/api/accounts/authorize?client_id=x"
        "&redirect_uri=http%3A%2F%2F127.0.0.1%3A1455%2Fauth%2Fcallback"
        "&scope=chatgpt.tokens.use.direct&state=s&nonce=n"
        "&code_challenge_method=S256&code_challenge=c"
    )
    assert valid_authorize_url(url)
    assert not valid_authorize_url(url.replace("auth.openai.com", "auth.openai.com.evil.example"))


# The panel while waiting: only a small state region polls (fix 20).


def test_waiting_panel_polls_only_its_state_region(
    make_session: object, issuer: SyntheticIssuer
) -> None:
    session = make_session()  # type: ignore[operator]
    session.post("/settings/chatgpt/login")
    panel = session.client.get("/settings/chatgpt/status", headers={"HX-Request": "true"})
    # The section itself does not poll; the buttons keep stable ids for focus.
    section = panel.text.split(">", 1)[0]
    assert "hx-trigger" not in section
    assert 'id="chatgpt-state"' in panel.text and 'aria-live="polite"' in panel.text
    assert 'hx-get="/settings/chatgpt/status?part=state"' in panel.text
    for button in ("chatgpt-cancel", "chatgpt-reopen", "chatgpt-start-over"):
        assert f'id="{button}"' in panel.text

    state = session.client.get(
        "/settings/chatgpt/status?part=state", headers={"HX-Request": "true"}
    )
    assert state.status_code == 200
    assert state.text.lstrip().startswith('<div id="chatgpt-state"')
    assert "chatgpt-cancel" not in state.text  # buttons are not replaced
    assert "HX-Retarget" not in state.headers
    session.post("/settings/chatgpt/cancel")


def test_state_poll_swaps_the_whole_panel_and_announces_when_done(
    make_session: object, issuer: SyntheticIssuer
) -> None:
    session = make_session()  # type: ignore[operator]
    url = session.post("/settings/chatgpt/login").json()["authorize_url"]
    browser_get(issuer.approve(url))
    wait_login(session)
    done = session.client.get(
        "/settings/chatgpt/status?part=state", headers={"HX-Request": "true"}
    )
    assert done.headers["HX-Retarget"] == "#chatgpt-panel"
    assert done.headers["HX-Reswap"] == "outerHTML"
    assert 'id="chatgpt-panel"' in done.text and "Signed in" in done.text
    # innerHTML keeps the live region (and its role) in place outside the panel.
    assert '<div id="chatgpt-announcer" hx-swap-oob="innerHTML">' in done.text
    assert 'id="chatgpt-state"' not in done.text


def test_the_error_and_announcer_live_outside_the_swapped_panel(
    make_session: object, issuer: SyntheticIssuer
) -> None:
    session = make_session()  # type: ignore[operator]
    html = session.client.get("/settings?tab=secrets").text
    panel_start = html.index('id="chatgpt-panel"')
    error_at = html.index('id="chatgpt-error"')
    announcer_at = html.index('id="chatgpt-announcer"')
    panel = session.client.get("/settings/chatgpt/status", headers={"HX-Request": "true"}).text
    assert "data-chatgpt-error" not in panel
    assert error_at > panel_start and announcer_at > panel_start
    assert 'role="alert"' in html[error_at - 200 : error_at + 200]


# A sign-in ended by OpenAI says why (fix 24).


def test_a_sign_in_ended_by_openai_is_explained(
    make_session: object, issuer: SyntheticIssuer, app: FastAPI
) -> None:
    session = make_session()  # type: ignore[operator]
    record = issuer.stored_record()
    record.pop("tokens")
    record["ended"] = "refused"
    store_record(app, record)
    status = session.client.get("/settings/chatgpt/status", headers={"Accept": "application/json"})
    body = status.json()
    assert body["signed_in"] is False and body["ended"] is True
    panel = session.client.get("/settings/chatgpt/status", headers={"HX-Request": "true"})
    assert 'data-testid="chatgpt-ended"' in panel.text
    assert str(escape(errors.SIGN_IN_AGAIN)) in panel.text


def test_a_foreign_issuer_record_is_explained(
    make_session: object, issuer: SyntheticIssuer, app: FastAPI
) -> None:
    session = make_session()  # type: ignore[operator]
    record = issuer.stored_record()
    record["issuer"] = "https://auth.openai.com"
    store_record(app, record)
    panel = session.client.get("/settings/chatgpt/status", headers={"HX-Request": "true"})
    assert str(escape(errors.FOREIGN_ISSUER)) in panel.text
    assert record["tokens"]["access"] not in panel.text  # type: ignore[index]


# The module docstring describes what the login response carries (fix 27).


def test_login_docstring_is_accurate() -> None:
    from app.api.routes import llm_auth

    doc = llm_auth.__doc__ or ""
    assert "no response ever carries the state" not in doc.lower()
    assert "authorize url" in doc.lower() or "authorize_url" in doc.lower()
