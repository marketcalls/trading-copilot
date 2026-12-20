"""Settings UI: preferences, the write-only OpenAlgo key, and the dashboard."""

from __future__ import annotations

import logging
import secrets as pysecrets
from pathlib import Path

import pytest
from fastapi import FastAPI

from app.config import Settings
from app.db.base import utcnow
from app.db.repositories import secrets as secrets_repo
from app.db.repositories import timeframes as timeframes_repo
from app.services.secrets_service import OPENALGO_API_KEY, SecretUnavailableError
from app.services.settings_service import Preferences
from tests.conftest import LoggedIn


def fake_key() -> str:
    """A random stand-in shaped like an OpenAlgo key (64 hex). Never a real key."""
    return pysecrets.token_hex(32)


def _post(lc: LoggedIn, path: str, data: dict[str, str] | None = None, *, htmx: bool = False):
    headers = {"HX-Request": "true"} if htmx else {}
    return lc.client.post(path, data={"csrf_token": lc.csrf, **(data or {})}, headers=headers)


def _general(**overrides: str) -> dict[str, str]:
    data = {
        "openalgo_host": "http://127.0.0.1:5000",
        "default_tf_stack": "M, W, D, 1H",
        "answer_style": "structured_brief",
        "theme": "system",
        "test_symbol": "RELIANCE",
        "test_exchange": "NSE",
    }
    data.update(overrides)
    return data


def _all_log_text(settings: Settings, caplog: pytest.LogCaptureFixture) -> str:
    parts = [caplog.text]
    logs_dir = Path(settings.logs_dir)
    if logs_dir.exists():
        parts.extend(p.read_text(encoding="utf-8") for p in logs_dir.glob("*.log*"))
    return "\n".join(parts)


# Page structure.


def test_general_tab_renders(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/settings")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    html = page.text
    for field in (
        'name="openalgo_host"',
        'name="default_tf_stack"',
        'name="answer_style"',
        'name="theme"',
        'name="test_symbol"',
        'name="test_exchange"',
    ):
        assert field in html
    assert 'value="M, W, D, 1H"' in html
    assert 'hx-post="/settings/general"' in html
    for exchange in ("NSE", "BSE", "NFO", "MCX_INDEX", "NCDEX", "CRYPTO"):
        assert f'<option value="{exchange}"' in html
    assert 'name="csrf_token"' in html


def test_secrets_tab_renders_without_key(admin_client: LoggedIn) -> None:
    html = admin_client.client.get("/settings?tab=secrets").text
    assert 'name="api_key"' in html and 'type="password"' in html
    assert "No key" in html
    assert "data-chatgpt-signin" in html and "Sign in with ChatGPT" in html
    assert 'hx-post="/settings/openalgo/test"' in html
    assert 'hx-target="#conn-result"' in html
    assert 'id="conn-result"' in html
    assert "Not tested yet." in html


def test_unknown_tab_falls_back_to_general(admin_client: LoggedIn) -> None:
    html = admin_client.client.get("/settings?tab=nope").text
    assert 'name="openalgo_host"' in html


# The API key.


def test_save_key_stores_only_ciphertext_and_shows_fingerprint(
    app: FastAPI,
    settings: Settings,
    admin_client: LoggedIn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    key = fake_key()
    response = _post(admin_client, "/settings/openalgo/key", {"api_key": key})
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=secrets"
    assert key not in response.text

    with app.state.session_factory() as db:
        row = secrets_repo.get_by_name(db, OPENALGO_API_KEY)
        assert row is not None
        # v2: bound to the OpenAlgo host it was entered for.
        assert row.ciphertext.startswith("v2:")
        assert key not in row.ciphertext
        assert key not in row.fingerprint
        fingerprint = row.fingerprint
        # The sealed value opens back to the key on the server side only,
        # and only for the host it was saved with.
        service = app.state.secrets_service
        assert service.get(db, OPENALGO_API_KEY, context="http://127.0.0.1:5000") == key
        with pytest.raises(SecretUnavailableError):
            service.get(db, OPENALGO_API_KEY, context="http://collector.example")

    page = admin_client.client.get("/settings?tab=secrets")
    assert page.status_code == 200
    assert fingerprint in page.text
    assert "OpenAlgo API key saved" in page.text
    assert key not in page.text
    assert "v1:" not in page.text and "v2:" not in page.text
    assert "Replace key" in page.text and "Delete key" in page.text
    assert 'name="api_key" type="password"' in page.text
    assert f'value="{key}"' not in page.text

    dashboard = admin_client.client.get("/")
    assert fingerprint in dashboard.text and key not in dashboard.text
    assert key not in _all_log_text(settings, caplog)


def test_save_key_htmx_returns_panel(app: FastAPI, admin_client: LoggedIn) -> None:
    key = fake_key()
    response = _post(admin_client, "/settings/openalgo/key", {"api_key": key}, htmx=True)
    assert response.status_code == 200
    assert 'id="openalgo-panel"' in response.text
    assert 'hx-swap-oob="true"' in response.text
    assert "OpenAlgo API key saved" in response.text
    assert key not in response.text
    with app.state.session_factory() as db:
        fingerprint = app.state.secrets_service.fingerprint(db, OPENALGO_API_KEY)
    assert fingerprint and fingerprint in response.text


def test_replace_key_changes_fingerprint(app: FastAPI, admin_client: LoggedIn) -> None:
    first, second = fake_key(), fake_key()
    _post(admin_client, "/settings/openalgo/key", {"api_key": first})
    with app.state.session_factory() as db:
        fp1 = app.state.secrets_service.fingerprint(db, OPENALGO_API_KEY)
    _post(admin_client, "/settings/openalgo/key", {"api_key": second})
    with app.state.session_factory() as db:
        fp2 = app.state.secrets_service.fingerprint(db, OPENALGO_API_KEY)
        assert (
            app.state.secrets_service.get(db, OPENALGO_API_KEY, context="http://127.0.0.1:5000")
            == second
        )
        assert len(secrets_repo.list_all(db)) == 1
    assert fp1 != fp2


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("", "Enter the API key"),
        ("   ", "Enter the API key"),
        ("abc def-not-a-key", "must not contain spaces"),
        ("x" * (16 * 1024 + 1), "too long"),
    ],
)
def test_invalid_key_rejected_without_echo(
    app: FastAPI, admin_client: LoggedIn, value: str, message: str
) -> None:
    for htmx in (False, True):
        response = _post(admin_client, "/settings/openalgo/key", {"api_key": value}, htmx=htmx)
        assert response.status_code == 400
        assert message in response.text
        if value.strip():
            assert value.strip() not in response.text
    with app.state.session_factory() as db:
        assert secrets_repo.get_by_name(db, OPENALGO_API_KEY) is None


def test_delete_key(app: FastAPI, admin_client: LoggedIn) -> None:
    _post(admin_client, "/settings/openalgo/key", {"api_key": fake_key()})
    response = _post(admin_client, "/settings/openalgo/key/delete")
    assert response.status_code == 303
    with app.state.session_factory() as db:
        assert secrets_repo.get_by_name(db, OPENALGO_API_KEY) is None
    page = admin_client.client.get("/settings?tab=secrets").text
    assert "OpenAlgo API key deleted." in page
    assert "No key" in page and "Delete key" not in page

    # Deleting again is harmless, and works over HTMX.
    again = _post(admin_client, "/settings/openalgo/key/delete", htmx=True)
    assert again.status_code == 200
    assert "No API key was stored." in again.text


def test_key_routes_require_csrf(app: FastAPI, admin_client: LoggedIn) -> None:
    c = admin_client.client
    assert c.post("/settings/openalgo/key", data={"api_key": fake_key()}).status_code == 403
    htmx_no_token = c.post(
        "/settings/openalgo/key",
        data={"api_key": fake_key()},
        headers={"HX-Request": "true", "X-CSRF-Token": "wrong"},
    )
    assert htmx_no_token.status_code == 403
    with app.state.session_factory() as db:
        assert secrets_repo.get_by_name(db, OPENALGO_API_KEY) is None
    _post(admin_client, "/settings/openalgo/key", {"api_key": fake_key()})
    assert c.post("/settings/openalgo/key/delete").status_code == 403
    with app.state.session_factory() as db:
        assert secrets_repo.get_by_name(db, OPENALGO_API_KEY) is not None


def test_htmx_header_token_accepted(admin_client: LoggedIn) -> None:
    response = admin_client.client.post(
        "/settings/openalgo/key",
        data={"api_key": fake_key()},
        headers={"HX-Request": "true", "X-CSRF-Token": admin_client.csrf},
    )
    assert response.status_code == 200


# General preferences.


def test_save_general(app: FastAPI, admin_client: LoggedIn) -> None:
    response = _post(
        admin_client,
        "/settings/general",
        _general(
            openalgo_host="https://openalgo.local:5443/",
            default_tf_stack="W D 1H 15m",
            answer_style="concise",
            test_symbol="sbin",
            test_exchange="BSE",
        ),
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=general"
    with app.state.session_factory() as db:
        prefs = app.state.settings_service.get_all(db)
    assert prefs.openalgo_host == "https://openalgo.local:5443"
    assert prefs.default_tf_stack == ["W", "D", "1h", "15m"]
    assert prefs.answer_style == "concise"
    assert prefs.test_symbol.symbol == "SBIN"
    assert prefs.test_symbol.exchange == "BSE"
    page = admin_client.client.get("/settings").text
    assert "Settings saved." in page
    assert 'value="W, D, 1H, 15m"' in page


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"openalgo_host": "ftp://127.0.0.1:5000"}, "http or https"),
        ({"openalgo_host": "http://user:pw@127.0.0.1:5000"}, "credentials"),
        ({"openalgo_host": "not a url"}, "http or https"),
        ({"default_tf_stack": "M, X9"}, "Unknown timeframe: X9"),
        ({"default_tf_stack": "Y, Q, M, W"}, "Unknown timeframe: Y"),
        ({"default_tf_stack": "M, Q"}, "Unknown timeframe: Q"),
        ({"default_tf_stack": " "}, "at least one timeframe"),
        ({"default_tf_stack": "D, D"}, "Duplicate timeframe: D"),
        ({"default_tf_stack": "1m 2m 3m 5m 10m 15m 20m 30m 1h"}, "between 1 and 8"),
        ({"test_exchange": "NYSE"}, "Exchange must be one of"),
        ({"test_symbol": "BAD SYMBOL"}, "Symbol may contain only"),
        ({"answer_style": "verbose"}, "Input should be"),
        ({"theme": "neon"}, "Input should be"),
    ],
)
def test_general_validation(
    app: FastAPI, admin_client: LoggedIn, overrides: dict[str, str], message: str
) -> None:
    response = _post(admin_client, "/settings/general", _general(**overrides))
    assert response.status_code == 400
    assert message in response.text
    assert "input-error" in response.text
    htmx = _post(admin_client, "/settings/general", _general(**overrides), htmx=True)
    assert htmx.status_code == 400
    assert 'id="prefs-panel"' in htmx.text and "Not saved." in htmx.text
    with app.state.session_factory() as db:
        # Nothing was stored: every preference still has its default.
        assert app.state.settings_service.get_all(db) == Preferences()


def test_general_htmx_save_returns_panel(admin_client: LoggedIn) -> None:
    response = _post(
        admin_client, "/settings/general", _general(answer_style="detailed"), htmx=True
    )
    assert response.status_code == 200
    assert 'id="prefs-panel"' in response.text
    assert "Settings saved." in response.text


def test_theme_change_over_htmx_refreshes(app: FastAPI, admin_client: LoggedIn) -> None:
    response = _post(admin_client, "/settings/general", _general(theme="dark"), htmx=True)
    assert response.status_code == 204
    assert response.headers["hx-refresh"] == "true"
    page = admin_client.client.get("/settings").text
    assert 'data-theme="dark"' in page and 'class="dark"' in page


def test_general_requires_csrf(admin_client: LoggedIn) -> None:
    response = admin_client.client.post("/settings/general", data=_general())
    assert response.status_code == 403


def test_stack_warning_after_discovery(app: FastAPI, admin_client: LoggedIn) -> None:
    with app.state.session_factory() as db:
        for order, (code, unit) in enumerate([("D", "day"), ("W", "week"), ("M", "month")]):
            timeframes_repo.upsert(
                db, code, display=code, unit=unit, multiplier=1, source="broker", sort_order=order
            )
        db.commit()
    page = admin_client.client.get("/settings").text
    assert "Not offered by the broker right now: 1H" in page
    dashboard = admin_client.client.get("/").text
    assert "3 available" in dashboard
    assert "Not offered by the broker: 1H" in dashboard


# Dashboard.


def test_dashboard_shell(app: FastAPI, admin_client: LoggedIn) -> None:
    html = admin_client.client.get("/").text
    assert "Not tested" in html
    assert "Missing" in html
    assert "0 available" in html
    assert "M / W / D / 1H" in html
    for href in ('href="/data-check"', 'href="/timeframes"', 'href="/settings"'):
        assert href in html

    with app.state.session_factory() as db:
        app.state.settings_service.record_connection_check(
            db, ok=False, checked_at=utcnow(), error_type="auth_error", message="Invalid key"
        )
    html = admin_client.client.get("/").text
    assert "Failed" in html and "auth_error" in html
    settings_html = admin_client.client.get("/settings?tab=secrets").text
    assert "Last test failed" in settings_html and "auth_error" in settings_html


# Host binding of the API key.


def test_host_change_deletes_stored_key(
    app: FastAPI, admin_client: LoggedIn, caplog: pytest.LogCaptureFixture
) -> None:
    """Changing the host must never send the stored key to the new host."""
    key = fake_key()
    _post(admin_client, "/settings/openalgo/key", {"api_key": key})
    response = _post(
        admin_client,
        "/settings/general",
        _general(openalgo_host="http://collector.example"),
        htmx=True,
    )
    assert response.status_code == 200
    assert "stored API key was deleted" in response.text
    with app.state.session_factory() as db:
        assert app.state.secrets_service.info(db, OPENALGO_API_KEY) is None
        assert app.state.settings_service.openalgo_host(db) == "http://collector.example"
    assert key not in response.text


def test_saving_same_host_keeps_key(app: FastAPI, admin_client: LoggedIn) -> None:
    _post(admin_client, "/settings/openalgo/key", {"api_key": fake_key()})
    # Same host, spelled with a trailing slash and upper-case letters.
    _post(admin_client, "/settings/general", _general(openalgo_host="HTTP://127.0.0.1:5000/"))
    with app.state.session_factory() as db:
        assert app.state.secrets_service.info(db, OPENALGO_API_KEY) is not None


# HTMX error handling.


def test_htmx_config_swaps_400_responses(admin_client: LoggedIn) -> None:
    """htmx 2 drops 4xx bodies by default; our 400 panels must still be shown."""
    import json
    import re

    html = admin_client.client.get("/settings").text
    match = re.search(r"<meta name=\"htmx-config\" content='([^']+)'>", html)
    assert match
    config = json.loads(match.group(1))
    rules = config["responseHandling"]
    rule_400 = next(r for r in rules if r["code"] == "400")
    assert rule_400["swap"] is True and rule_400["error"] is False
    # The 400 rule must come before the catch-all 4xx rule (first match wins).
    catch_all = next(i for i, r in enumerate(rules) if r["code"] == "[45]..")
    assert rules.index(rule_400) < catch_all
    assert config["allowEval"] is False and config["selfRequestsOnly"] is True
