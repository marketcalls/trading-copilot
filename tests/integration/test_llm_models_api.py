"""Settings Models tab: routes, the write-only OpenAI key, notices, tests and probes.

The app's model service is swapped for one whose providers talk to the fake
Responses server in memory, so nothing reaches the network.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.db.repositories import llm_models as models_repo
from app.services.llm import discovery, openai_key, probe, selection
from app.services.llm.base import PROVIDER_KEY, PROVIDER_PLAN
from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from app.services.llm.openai_key import OpenAIKeyProvider
from app.services.llm.service import LlmService
from tests.conftest import LoggedIn
from tests.fakes.fake_responses import FakeResponses, Reply, StaticCredential, input_images, text

PLAN_TOKEN = "fake-plan-token-routes"
API_KEY = "fake-api-key-routes-1234567890"  # made up for tests
HX = {"HX-Request": "true"}


@pytest.fixture
def fake() -> FakeResponses:
    return FakeResponses()


@pytest.fixture
def plan_credential() -> StaticCredential:
    return StaticCredential(PLAN_TOKEN)


@pytest.fixture
def wired(
    admin_client: LoggedIn, fake: FakeResponses, plan_credential: StaticCredential
) -> LoggedIn:
    """The logged-in client, with the model service talking to the fake."""
    app: FastAPI = admin_client.client.app  # type: ignore[assignment]
    service = LlmService(
        app.state.session_factory,
        app.state.secrets_service,
        providers=[
            ChatGptPlanProvider(credential=plan_credential, async_inner=fake.async_transport()),
            OpenAIKeyProvider(
                app.state.session_factory,
                app.state.secrets_service,
                async_inner=fake.async_transport(),
            ),
        ],
    )
    app.state.llm_service = service
    return admin_client


def _post(logged: LoggedIn, url: str, data: dict[str, str] | None = None, **kw: Any) -> Any:
    headers = {"X-CSRF-Token": logged.csrf, **HX, **kw.pop("headers", {})}
    return logged.client.post(url, data=data or {}, headers=headers, **kw)


def _db(logged: LoggedIn) -> Any:
    app: FastAPI = logged.client.app  # type: ignore[assignment]
    return app.state.session_factory()


def _refresh(logged: LoggedIn) -> Any:
    response = _post(logged, "/settings/models/refresh")
    assert response.status_code == 200, response.text
    return response


def test_models_routes_need_a_login(client: TestClient) -> None:
    assert client.get("/settings/models").status_code in (303, 307)
    assert client.get("/settings/models/notice").status_code in (303, 307)


def test_settings_page_has_a_models_tab(wired: LoggedIn) -> None:
    page = wired.client.get("/settings?tab=models")
    assert page.status_code == 200
    assert 'href="/settings?tab=models"' in page.text
    assert 'hx-get="/settings/models"' in page.text
    assert "<script>" not in page.text  # no inline scripts (CSP)


def test_base_layout_loads_the_notice(wired: LoggedIn) -> None:
    page = wired.client.get("/")
    assert 'hx-get="/settings/models/notice"' in page.text


def test_panel_before_any_refresh(wired: LoggedIn) -> None:
    panel = wired.client.get("/settings/models")
    assert panel.status_code == 200
    assert "Refresh models" in panel.text
    assert "Using ChatGPT plan" in panel.text
    assert PLAN_TOKEN not in panel.text


def test_refresh_lists_models_with_capabilities(wired: LoggedIn, fake: FakeResponses) -> None:
    response = _refresh(wired)
    assert "Model list refreshed" in response.text
    assert "plan-alpha" in response.text and "plan-beta" in response.text
    assert "plan-hidden" not in response.text
    assert "Unknown" in response.text  # fake slugs are not in the curated table
    assert "Test image support" in response.text and "Test model" in response.text
    with _db(wired) as db:
        assert selection.default_for(db, PROVIDER_PLAN) is not None
    assert PLAN_TOKEN not in response.text


def test_refresh_without_any_provider(wired: LoggedIn, plan_credential: StaticCredential) -> None:
    plan_credential.token = None
    response = _refresh(wired)
    assert "No provider is set up" in response.text


def test_choose_default_and_reject_unknown(wired: LoggedIn) -> None:
    _refresh(wired)
    ok = _post(wired, "/settings/models/default", {"provider": PROVIDER_PLAN, "slug": "plan-beta"})
    assert ok.status_code == 200 and "is now the default model" in ok.text
    with _db(wired) as db:
        choice = selection.default_for(db, PROVIDER_PLAN)
        assert choice is not None and choice.slug == "plan-beta" and choice.auto is False
    bad = _post(wired, "/settings/models/default", {"provider": PROVIDER_PLAN, "slug": "nope"})
    assert bad.status_code == 400
    bad_provider = _post(wired, "/settings/models/default", {"provider": "x", "slug": "plan-beta"})
    assert bad_provider.status_code == 400


def test_plain_form_default_redirects_to_the_tab(wired: LoggedIn) -> None:
    _refresh(wired)
    response = wired.client.post(
        "/settings/models/default",
        data={"provider": PROVIDER_PLAN, "slug": "plan-alpha", "csrf_token": wired.csrf},
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?tab=models"


def test_override_by_json_and_form(wired: LoggedIn) -> None:
    _refresh(wired)
    headers = {"X-CSRF-Token": wired.csrf}
    ok = wired.client.post(
        "/settings/models/override", json={"role": "analyst", "slug": "plan-alpha"}, headers=headers
    )
    assert ok.status_code == 200
    assert ok.json() == {
        "ok": True,
        "role": "analyst",
        "provider": PROVIDER_PLAN,
        "slug": "plan-alpha",
    }
    with _db(wired) as db:
        assert selection.overrides(db)["analyst"].slug == "plan-alpha"
    cleared = wired.client.post(
        "/settings/models/override", json={"role": "analyst", "slug": None}, headers=headers
    )
    assert cleared.json()["slug"] is None
    with _db(wired) as db:
        assert "analyst" not in selection.overrides(db)
    bad_role = wired.client.post(
        "/settings/models/override", json={"role": "trader", "slug": "plan-alpha"}, headers=headers
    )
    assert bad_role.status_code == 400
    bad_slug = wired.client.post(
        "/settings/models/override", json={"role": "research", "slug": "nope"}, headers=headers
    )
    assert bad_slug.status_code == 400
    form = _post(wired, "/settings/models/override", {"role": "reflection", "slug": "plan-beta"})
    assert form.status_code == 200 and "Reflection now uses plan-beta" in form.text


def test_override_json_needs_csrf(wired: LoggedIn) -> None:
    response = wired.client.post(
        "/settings/models/override", json={"role": "analyst", "slug": "plan-alpha"}
    )
    assert response.status_code == 403


def test_test_model_records_the_result(wired: LoggedIn, fake: FakeResponses) -> None:
    _refresh(wired)
    fake.queue(text("ready"))
    response = _post(wired, "/settings/models/plan-alpha/test", {"provider": PROVIDER_PLAN})
    assert response.status_code == 200
    assert "plan-alpha answered in" in response.text and "ready" in response.text
    with _db(wired) as db:
        row = models_repo.get(db, PROVIDER_PLAN, "plan-alpha")
        assert row is not None and row.last_test_ok is True
    missing = _post(wired, "/settings/models/unknown-model/test", {"provider": PROVIDER_PLAN})
    # 400 so htmx swaps the panel and its flash (other 4xx bodies are dropped).
    assert missing.status_code == 400
    assert "not in the current model list" in missing.text
    assert 'id="models-panel"' in missing.text


def test_probe_image_pass_and_fail(
    wired: LoggedIn, fake: FakeResponses, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refresh(wired)
    monkeypatch.setattr(probe, "random_challenge", lambda: probe.Challenge("blue", 42))

    def sees(body: dict[str, Any]) -> Reply:
        assert input_images(body)
        return text("blue 42")

    fake.queue(sees, text("red 19"))
    passed = _post(wired, "/settings/models/plan-alpha/probe-image", {"provider": PROVIDER_PLAN})
    assert passed.status_code == 200 and "read the test image correctly" in passed.text
    failed = _post(wired, "/settings/models/plan-beta/probe-image", {"provider": PROVIDER_PLAN})
    assert "did not pass the image test" in failed.text
    with _db(wired) as db:
        alpha = models_repo.get(db, PROVIDER_PLAN, "plan-alpha")
        beta = models_repo.get(db, PROVIDER_PLAN, "plan-beta")
        assert alpha is not None and alpha.vision_probe == "passed" and alpha.probed_at
        assert beta is not None and beta.vision_probe == "failed"
        assert discovery.vision_gate(db, PROVIDER_PLAN, "plan-alpha").allowed
        assert not discovery.vision_gate(db, PROVIDER_PLAN, "plan-beta").allowed


def test_openai_key_is_write_only(wired: LoggedIn, fake: FakeResponses, caplog: Any) -> None:
    caplog.set_level("DEBUG")
    saved = _post(wired, "/settings/openai-key", {"api_key": API_KEY})
    assert saved.status_code == 200
    assert "OpenAI API key saved" in saved.text
    assert API_KEY not in saved.text
    with _db(wired) as db:
        info = openai_key.key_info(db, wired.client.app.state.secrets_service)  # type: ignore[attr-defined]
        assert info is not None
    assert info.fingerprint in saved.text
    assert not re.search(r'name="api_key"[^>]*value=', saved.text)
    panel = wired.client.get("/settings/models")
    assert API_KEY not in panel.text and info.fingerprint in panel.text
    assert API_KEY not in caplog.text


def test_openai_key_validation_never_echoes(wired: LoggedIn) -> None:
    bad = "short key"
    response = _post(wired, "/settings/openai-key", {"api_key": bad})
    assert response.status_code == 400
    assert bad not in response.text
    assert "OpenAI API key not saved" in response.text


def test_openai_key_delete(wired: LoggedIn) -> None:
    _post(wired, "/settings/openai-key", {"api_key": API_KEY})
    deleted = wired.client.delete(
        "/settings/openai-key", headers={"X-CSRF-Token": wired.csrf, **HX}
    )
    assert deleted.status_code == 200 and "OpenAI API key deleted" in deleted.text
    again = _post(wired, "/settings/openai-key/delete")
    assert "No API key was stored" in again.text


def test_api_key_models_are_listed_when_stored(
    wired: LoggedIn, fake: FakeResponses, plan_credential: StaticCredential
) -> None:
    plan_credential.token = None
    _post(wired, "/settings/openai-key", {"api_key": API_KEY})
    fake.models_shape = "api"
    response = _refresh(wired)
    assert "gpt-api-two" in response.text and "text-embedding-fake" not in response.text
    assert {r.bearer for r in fake.requests} == {API_KEY}
    with _db(wired) as db:
        assert selection.default_for(db, PROVIDER_KEY) is not None


def test_notice_switch_and_dismiss(wired: LoggedIn, fake: FakeResponses) -> None:
    _refresh(wired)
    empty = wired.client.get("/settings/models/notice")
    assert empty.status_code == 200 and "New model available" not in empty.text
    with _db(wired) as db:
        current = selection.default_for(db, PROVIDER_PLAN)
        assert current is not None
        other = "plan-alpha" if current.slug != "plan-alpha" else "plan-beta"
        from datetime import UTC, datetime

        selection.set_notice(
            db,
            selection.ModelNotice(
                provider=PROVIDER_PLAN,
                slug=other,
                display_name="<b>Shiny</b>",
                current_slug=current.slug,
                created_at=datetime.now(UTC),
            ),
        )
        db.commit()
    shown = wired.client.get("/settings/models/notice")
    assert "New model available" in shown.text and f"Switch to {other}" in shown.text
    assert "&lt;b&gt;Shiny&lt;/b&gt;" in shown.text and "<b>Shiny</b>" not in shown.text
    switched = _post(wired, "/settings/models/notice/switch")
    assert switched.status_code == 200 and "New model available" not in switched.text
    assert switched.headers.get("HX-Trigger") == "models-changed"
    with _db(wired) as db:
        assert selection.default_for(db, PROVIDER_PLAN).slug == other  # type: ignore[union-attr]
        assert selection.notice(db) is None
    dismissed = _post(wired, "/settings/models/notice/dismiss")
    assert dismissed.status_code == 200


def test_new_model_appears_after_refresh(wired: LoggedIn, fake: FakeResponses) -> None:
    from app.services.llm import capabilities

    _refresh(wired)
    table = {PROVIDER_PLAN: {"plan-new": capabilities.Capabilities(True, True, True, 1)}}
    original = capabilities.curated_table
    capabilities.curated_table = lambda: table  # type: ignore[method-assign]
    try:
        fake.models.append({"slug": "plan-new", "display_name": "Plan New", "visibility": "list"})
        response = _refresh(wired)
    finally:
        capabilities.curated_table = original  # type: ignore[method-assign]
    assert "New: plan-new" in response.text
    notice = wired.client.get("/settings/models/notice")
    assert "Switch to plan-new" in notice.text


def test_service_lifecycle_starts_and_stops(settings: Any, db_path: Any) -> None:
    from app.main import create_app

    app = create_app(settings)
    with TestClient(app, base_url="http://127.0.0.1:8100") as client:
        service = client.app.state.llm_service  # type: ignore[attr-defined]
        assert isinstance(service, LlmService)
        assert service.scheduler.running
    assert not service.scheduler.running


def test_refresh_all_is_single_flight(wired: LoggedIn) -> None:
    service: LlmService = wired.client.app.state.llm_service  # type: ignore[attr-defined]

    async def both() -> list[Any]:
        return await asyncio.gather(service.refresh_all(), service.refresh_all())

    first, second = asyncio.run(both())
    assert [r.provider for r in first] == [r.provider for r in second]
