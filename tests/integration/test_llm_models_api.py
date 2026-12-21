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


# Fix 19: a not-listed slug answers 400 so htmx swaps the error in.


def test_probe_image_on_a_not_listed_slug_is_a_swappable_400(wired: LoggedIn) -> None:
    _refresh(wired)
    response = _post(wired, "/settings/models/gone-model/probe-image", {"provider": PROVIDER_PLAN})
    assert response.status_code == 400
    assert 'id="models-panel"' in response.text
    assert "not in the current model list" in response.text


# Fix 9: Test model also checks tool calling when it is unknown.


def test_test_model_runs_the_tool_probe_for_unknown_tool_support(
    wired: LoggedIn, fake: FakeResponses
) -> None:
    from tests.fakes.fake_responses import tool_call

    _refresh(wired)
    fake.queue(text("ready"), tool_call(probe.TOOL_NAME, number=123))
    response = _post(wired, "/settings/models/plan-alpha/test", {"provider": PROVIDER_PLAN})
    assert response.status_code == 200
    assert "tool calling" in response.text.lower()
    with _db(wired) as db:
        row = models_repo.get(db, PROVIDER_PLAN, "plan-alpha")
        assert row is not None and row.supports_tools is True
        assert row.capability_source == "probe"
    # A second test does not probe again: tool support is now known.
    fake.queue(text("ready"))
    _post(wired, "/settings/models/plan-alpha/test", {"provider": PROVIDER_PLAN})
    assert len(fake.bodies()) == 3


def test_new_slugs_from_the_last_refresh_are_listed_in_the_panel(
    wired: LoggedIn, fake: FakeResponses
) -> None:
    _refresh(wired)
    fake.models.append({"slug": "plan-fresh", "display_name": "Fresh", "visibility": "list"})
    _refresh(wired)
    panel = wired.client.get("/settings/models")
    assert 'data-testid="models-new-slugs"' in panel.text
    assert "plan-fresh" in panel.text.split('data-testid="models-new-slugs"', 1)[1][:600]


def test_a_new_unknown_model_gets_a_notice_with_test_advice(
    wired: LoggedIn, fake: FakeResponses
) -> None:
    _refresh(wired)
    with _db(wired) as db:
        from datetime import UTC, datetime, timedelta

        # The existing rows were first seen earlier than the new one will be.
        for row in models_repo.list_for(db, PROVIDER_PLAN):
            row.first_seen = datetime.now(UTC) - timedelta(days=3)
        db.commit()
    fake.models.insert(0, {"slug": "plan-next", "display_name": "Next", "visibility": "list"})
    _refresh(wired)
    notice = wired.client.get("/settings/models/notice")
    assert "Switch to plan-next" in notice.text
    assert "capabilities unknown" in notice.text.lower()
    assert "Test model" in notice.text and "Test image support" in notice.text


# Fix 23: notice changes are broadcast so the banner updates.


def test_default_switch_and_refresh_send_the_notice_trigger(
    wired: LoggedIn, fake: FakeResponses
) -> None:
    refreshed = _refresh(wired)
    assert "model-notice-changed" in refreshed.headers.get("HX-Trigger", "")
    switched = _post(
        wired, "/settings/models/default", {"provider": PROVIDER_PLAN, "slug": "plan-beta"}
    )
    assert switched.status_code == 200
    assert "model-notice-changed" in switched.headers.get("HX-Trigger", "")


def test_the_banner_listens_for_notice_changes(wired: LoggedIn) -> None:
    page = wired.client.get("/")
    assert 'hx-trigger="load, model-notice-changed from:body"' in page.text


def test_switching_in_the_panel_clears_that_providers_notice(
    wired: LoggedIn, fake: FakeResponses
) -> None:
    from datetime import UTC, datetime

    _refresh(wired)
    with _db(wired) as db:
        selection.set_notice(
            db,
            selection.ModelNotice(
                provider=PROVIDER_PLAN,
                slug="plan-beta",
                display_name="Beta",
                current_slug="plan-alpha",
                created_at=datetime.now(UTC),
            ),
        )
        db.commit()
    _post(wired, "/settings/models/default", {"provider": PROVIDER_PLAN, "slug": "plan-beta"})
    with _db(wired) as db:
        assert selection.notice(db, PROVIDER_PLAN) is None
    banner = wired.client.get("/settings/models/notice")
    assert "New model available" not in banner.text


# Fix 14: the banner shows the active provider's notice; others stay in the tab.


def test_banner_shows_only_the_active_providers_notice(
    wired: LoggedIn, fake: FakeResponses
) -> None:
    from datetime import UTC, datetime

    _refresh(wired)
    with _db(wired) as db:
        for provider, slug in ((PROVIDER_PLAN, "plan-beta"), (PROVIDER_KEY, "gpt-api-two")):
            selection.set_notice(
                db,
                selection.ModelNotice(
                    provider=provider,
                    slug=slug,
                    display_name=slug,
                    current_slug="old",
                    created_at=datetime.now(UTC),
                ),
            )
        db.commit()
    banner = wired.client.get("/settings/models/notice")
    assert "Switch to plan-beta" in banner.text and "gpt-api-two" not in banner.text
    assert f'value="{PROVIDER_PLAN}"' in banner.text
    panel = wired.client.get("/settings/models")
    assert "plan-beta" in panel.text and "gpt-api-two" in panel.text
    # Switching the key provider's notice from the tab leaves the plan's alone.
    _post(wired, "/settings/models/notice/dismiss", {"provider": PROVIDER_KEY})
    with _db(wired) as db:
        assert selection.notice(db, PROVIDER_KEY) is None
        assert selection.notice(db, PROVIDER_PLAN) is not None


# Fix 8 and 18: saving a key asks for a model list refresh.


def test_saving_a_key_requests_a_refresh(wired: LoggedIn, monkeypatch: pytest.MonkeyPatch) -> None:
    service = wired.client.app.state.llm_service  # type: ignore[attr-defined]
    asked: list[str | None] = []
    monkeypatch.setattr(service, "request_refresh", lambda name=None: asked.append(name) or True)
    _post(wired, "/settings/openai-key", {"api_key": API_KEY})
    assert asked == [PROVIDER_KEY]


def test_request_refresh_runs_in_the_background(
    session_factory: Any, settings: Any, fake: FakeResponses
) -> None:
    from app.core.crypto import DerivedKeys
    from app.services.secrets_service import SecretsService

    keys = DerivedKeys.from_master(settings.encryption_key_bytes, settings.salt_bytes)
    service = LlmService(
        session_factory,
        SecretsService(keys.secret_box),
        providers=[
            ChatGptPlanProvider(
                credential=StaticCredential(PLAN_TOKEN), async_inner=fake.async_transport()
            )
        ],
    )

    async def main() -> int:
        assert service.request_refresh(PROVIDER_PLAN) is False  # not running yet
        await service.start()
        try:
            assert service.request_refresh(PROVIDER_PLAN) is True
            for _ in range(200):
                await asyncio.sleep(0.01)
                with session_factory() as db:
                    if models_repo.list_for(db, PROVIDER_PLAN):
                        break
            with session_factory() as db:
                return len(models_repo.list_for(db, PROVIDER_PLAN, listed_only=True))
        finally:
            await service.stop()

    assert asyncio.run(main()) >= 2


def test_a_finished_sign_in_requests_a_plan_refresh(
    session_factory: Any, settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.crypto import DerivedKeys
    from app.services.llm import oauth
    from app.services.secrets_service import SecretsService

    keys = DerivedKeys.from_master(settings.encryption_key_bytes, settings.salt_bytes)
    service = LlmService(session_factory, SecretsService(keys.secret_box), providers=[])
    asked: list[str | None] = []
    monkeypatch.setattr(service, "request_refresh", lambda name=None: asked.append(name) or True)

    async def main() -> None:
        await service.start()
        try:
            oauth._notify_signed_in()
        finally:
            await service.stop()
        oauth._notify_signed_in()  # after stop: no longer listening

    asyncio.run(main())
    assert asked == [PROVIDER_PLAN]


# Fix 25 and 26: accessible buttons, a progress indicator, no CSRF token in URLs.


def test_row_buttons_name_their_model_and_show_progress(
    wired: LoggedIn, fake: FakeResponses
) -> None:
    panel = _refresh(wired).text
    for slug in ("plan-alpha", "plan-beta"):
        assert f'aria-label="Test model {slug}"' in panel
        assert f'aria-label="Test image support of {slug}"' in panel
    # The default row has no Make default button; the other row names its model.
    assert any(f'aria-label="Make {slug} the default model"' in panel
               for slug in ("plan-alpha", "plan-beta"))  # fmt: skip
    assert "htmx-indicator" in panel and 'hx-indicator="find .htmx-indicator"' in panel


def test_delete_key_form_never_puts_the_csrf_token_in_the_url(wired: LoggedIn) -> None:
    _post(wired, "/settings/openai-key", {"api_key": API_KEY})
    panel = wired.client.get("/settings/models").text
    assert "hx-delete" not in panel
    assert 'hx-post="/settings/openai-key/delete"' in panel


def test_test_model_on_a_plan_limit_shows_the_limit_and_the_key_offer(
    wired: LoggedIn, fake: FakeResponses
) -> None:
    from tests.fakes.fake_responses import plan_limit

    _refresh(wired)
    fake.queue(plan_limit(resets_in_seconds=3600))
    response = _post(wired, "/settings/models/plan-alpha/test", {"provider": PROVIDER_PLAN})
    assert response.status_code == 200
    assert "reached its usage limit" in response.text
    assert "Ask the user" not in response.text
    assert "Limit reached until" in response.text
    assert 'data-testid="add-api-key"' in response.text
    assert 'href="#openai-key-panel"' in response.text
    with _db(wired) as db:
        row = models_repo.get(db, PROVIDER_PLAN, "plan-alpha")
        assert row is not None and row.last_test_ok is False
        assert row.last_test_note and "usage limit" in row.last_test_note


def test_limit_fallback_is_off_by_default_and_saved_by_the_form(wired: LoggedIn) -> None:
    from app.services.llm import selection

    panel = wired.client.get("/settings/models", headers=HX)
    assert 'data-testid="limit-fallback"' in panel.text
    assert "checked" not in panel.text.split('data-testid="limit-fallback"')[0][-200:]
    with _db(wired) as db:
        assert selection.limit_fallback(db) is False
    response = _post(wired, "/settings/models/limit-fallback", {"enabled": "on"})
    assert response.status_code == 200
    assert "will be used while the ChatGPT plan" in response.text
    with _db(wired) as db:
        assert selection.limit_fallback(db) is True
    off = _post(wired, "/settings/models/limit-fallback", {})
    assert off.status_code == 200
    with _db(wired) as db:
        assert selection.limit_fallback(db) is False
    no_csrf = wired.client.post("/settings/models/limit-fallback", data={"enabled": "on"})
    assert no_csrf.status_code in (400, 403)
