"""Fallback policy and plan rules: when the app may move to the paid API key.

Covers: a transient plan renewal failure is a local 503 and never a fallback;
a plan 403 is a model refusal, not an auth failure; an empty model list is
refreshed once and then reported, never skipped; plan error codes are
explained; OpenAI-* identity headers are stripped; and the enforce()
decision on include and reasoning items.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.services.llm import bridge, discovery
from app.services.llm.base import PROVIDER_KEY, PROVIDER_PLAN, ModelProvider
from app.services.llm.bridge import SyncOnLoopError
from app.services.llm.chatgpt_plan import PLAN_POLICY, ChatGptPlanProvider, enforce
from app.services.llm.errors import (
    PLAN_FORBIDDEN_SENTENCE,
    CredentialUnavailableError,
    PlanRequestError,
    ProviderUnavailableError,
    explain_failure,
    plan_error_sentence,
)
from app.services.llm.openai_key import KEY_POLICY, OpenAIKeyProvider, save_key
from app.services.llm.registry import BoundModel, ProviderRegistry, is_auth_error
from app.services.llm.transport import (
    CODE_UNAVAILABLE,
    AsyncGuardedTransport,
    GuardedTransport,
    ResponseTap,
    describe_error,
)
from app.services.secrets_service import SecretsService
from tests.fakes.fake_responses import FakeResponses, StaticCredential, error, text

PLAN_TOKEN = "fake-plan-token-policy"
API_KEY = "fake-api-key-policy-0000000"  # made up for tests
BASE = "https://api.openai.com/v1"


@pytest.fixture(autouse=True)
def _production_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.llm import endpoints

    monkeypatch.delenv(endpoints.ENV_MODE, raising=False)
    monkeypatch.delenv(endpoints.TEST_API_BASE_ENV, raising=False)


@pytest.fixture
def secrets(settings: Any) -> SecretsService:
    from app.core.crypto import DerivedKeys

    keys = DerivedKeys.from_master(settings.encryption_key_bytes, settings.salt_bytes)
    return SecretsService(keys.secret_box)


class FlakyCredential(StaticCredential):
    """Signed in, but the token cannot be renewed right now."""

    def get(self) -> str | None:
        raise CredentialUnavailableError("ChatGPT could not renew the sign-in. Try again soon.")

    async def aget(self) -> str | None:
        raise CredentialUnavailableError("ChatGPT could not renew the sign-in. Try again soon.")

    async def apresent(self) -> bool:
        return True


def _providers(
    fake: FakeResponses,
    session_factory: sessionmaker[Session],
    secrets: SecretsService,
    credential: StaticCredential,
) -> list[ModelProvider]:
    return [
        ChatGptPlanProvider(credential=credential, async_inner=fake.async_transport()),
        OpenAIKeyProvider(session_factory, secrets, async_inner=fake.async_transport()),
    ]


def _seed_both(
    fake: FakeResponses, session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    with session_factory() as db:
        save_key(db, secrets, API_KEY)
    for provider in _providers(fake, session_factory, secrets, StaticCredential(PLAN_TOKEN)):
        fake.models_shape = "plan" if provider.name == PROVIDER_PLAN else "api"
        result = asyncio.run(discovery.refresh_provider(provider, session_factory))
        assert result.ok, result


def _run_text(prompt: str) -> Any:
    from agno.agent import Agent

    async def run(bound: BoundModel) -> tuple[str, str, str | None]:
        agent = Agent(model=bound.model, stream=True, telemetry=False, store_media=False)
        parts = [
            e.content async for e in agent.arun(prompt, stream=True) if e.event == "RunContent"
        ]
        content = "".join(p for p in parts if isinstance(p, str))
        return bound.provider, content, bound.failure_sentence()

    return run


def _responses_bearers(fake: FakeResponses) -> list[str | None]:
    return [r.bearer for r in fake.requests if r.path.endswith("/responses")]


# 6. Transient renewal trouble.


def test_transient_renewal_failure_is_a_local_503_without_fallback(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    fake = FakeResponses()
    _seed_both(fake, session_factory, secrets)
    fake.requests.clear()
    registry = ProviderRegistry(
        _providers(fake, session_factory, secrets, FlakyCredential(None)), session_factory
    )
    candidates = asyncio.run(registry.candidates())
    assert [p.name for p in candidates] == [PROVIDER_PLAN, PROVIDER_KEY]  # the plan stays
    provider, content, sentence = asyncio.run(
        registry.run_with_fallback("analyst", _run_text("hi"))
    )
    assert provider == PROVIDER_PLAN and content == ""
    assert _responses_bearers(fake) == []  # nothing reached the network, nothing fell back
    assert sentence and "HTTP 503" in sentence


def test_the_guard_answers_a_transient_failure_with_copilot_plan_unavailable() -> None:
    fake = FakeResponses()
    transport = GuardedTransport(FlakyCredential(None), PLAN_POLICY, inner=fake.sync_transport())
    with httpx.Client(transport=transport) as client:
        response = client.post(
            f"{BASE}/responses", json={"model": "m", "input": "x", "stream": True}
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == CODE_UNAVAILABLE
    assert response.headers.get("x-should-retry") == "false"
    assert not transport._guard.tap.auth_failed
    assert fake.requests == []


def test_async_guard_answers_a_transient_failure_the_same_way() -> None:
    fake = FakeResponses()
    transport = AsyncGuardedTransport(
        FlakyCredential(None), PLAN_POLICY, inner=fake.async_transport()
    )

    async def run() -> httpx.Response:
        async with httpx.AsyncClient(transport=transport) as client:
            return await client.post(
                f"{BASE}/responses", json={"model": "m", "input": "x", "stream": True}
            )

    response = asyncio.run(run())
    assert response.status_code == 503 and response.json()["error"]["code"] == CODE_UNAVAILABLE


def test_a_sync_call_on_the_loop_thread_raises_instead_of_falling_back() -> None:
    class LoopCredential(StaticCredential):
        def get(self) -> str | None:
            raise SyncOnLoopError("sync call on the loop")

    transport = GuardedTransport(
        LoopCredential(None), PLAN_POLICY, inner=FakeResponses().sync_transport()
    )
    with httpx.Client(transport=transport) as client, pytest.raises(SyncOnLoopError):
        client.post(f"{BASE}/responses", json={"model": "m", "input": "x", "stream": True})


def test_bridge_raises_sync_on_loop_error_on_the_loop_thread() -> None:
    async def main() -> None:
        async def coro() -> int:
            return 1

        bridge.set_main_loop(asyncio.get_running_loop())
        try:
            with pytest.raises(SyncOnLoopError):
                bridge.run_sync(coro)
        finally:
            bridge.set_main_loop(None)

    asyncio.run(main())
    assert issubclass(SyncOnLoopError, RuntimeError)


def test_plan_credential_turns_a_transient_oauth_error_into_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.llm import chatgpt_plan, oauth

    async def transient() -> str | None:
        raise oauth.TransientAuthError("ChatGPT is busy")

    monkeypatch.setattr(oauth, "get_access_token", transient)
    with pytest.raises(CredentialUnavailableError):
        asyncio.run(chatgpt_plan.plan_access_token())


def test_the_plan_is_available_while_a_sign_in_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.llm import chatgpt_plan

    monkeypatch.setattr(chatgpt_plan, "plan_ready", lambda: True)
    provider = ChatGptPlanProvider()
    assert asyncio.run(provider.available()) is True
    monkeypatch.setattr(chatgpt_plan, "plan_ready", lambda: False)
    assert asyncio.run(provider.available()) is False


# 7. A plan 403 is a model refusal.


def test_plan_403_does_not_fall_back_and_says_choose_another_model(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    fake = FakeResponses()
    _seed_both(fake, session_factory, secrets)
    fake.queue(error(403, "model_not_allowed", "Forbidden"))
    registry = ProviderRegistry(
        _providers(fake, session_factory, secrets, StaticCredential(PLAN_TOKEN)), session_factory
    )
    provider, _content, sentence = asyncio.run(
        registry.run_with_fallback("analyst", _run_text("hi"))
    )
    assert provider == PROVIDER_PLAN
    assert _responses_bearers(fake) == [PLAN_TOKEN]
    assert sentence and PLAN_FORBIDDEN_SENTENCE in sentence


def test_auth_statuses_are_policy_driven() -> None:
    assert PLAN_POLICY.auth_statuses == frozenset({401})
    assert KEY_POLICY.auth_statuses == frozenset({401, 403})
    plan_tap = ResponseTap(auth_statuses=PLAN_POLICY.auth_statuses)
    plan_tap.record(403, "x")
    assert not plan_tap.auth_failed
    plan_tap.record(401, None)
    assert plan_tap.auth_failed
    key_tap = ResponseTap(auth_statuses=KEY_POLICY.auth_statuses)
    key_tap.record(403, None)
    assert key_tap.auth_failed


def test_is_auth_error_with_statuses() -> None:
    class StatusError(Exception):
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

    assert not is_auth_error(StatusError(403), PLAN_POLICY.auth_statuses)
    assert is_auth_error(StatusError(401), PLAN_POLICY.auth_statuses)
    assert is_auth_error(StatusError(403), KEY_POLICY.auth_statuses)


def test_plan_401_still_falls_back(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    fake = FakeResponses()
    _seed_both(fake, session_factory, secrets)
    fake.tokens = {API_KEY}
    fake.queue(text("from the key"))
    registry = ProviderRegistry(
        _providers(fake, session_factory, secrets, StaticCredential(PLAN_TOKEN)), session_factory
    )
    provider, content, _ = asyncio.run(registry.run_with_fallback("analyst", _run_text("hi")))
    assert provider == PROVIDER_KEY and content == "from the key"


# 8 and 18. An empty list is refreshed once, then reported.


def test_an_empty_list_is_refreshed_once_before_running(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    fake = FakeResponses()
    with session_factory() as db:
        save_key(db, secrets, API_KEY)
    providers = _providers(fake, session_factory, secrets, StaticCredential(PLAN_TOKEN))
    refreshed: list[str] = []

    async def refresh(provider: ModelProvider) -> None:
        refreshed.append(provider.name)
        fake.models_shape = "plan" if provider.name == PROVIDER_PLAN else "api"
        await discovery.refresh_provider(provider, session_factory)

    registry = ProviderRegistry(providers, session_factory, refresh=refresh)
    bound = asyncio.run(registry.model_for("analyst"))
    assert bound.provider == PROVIDER_PLAN and refreshed == [PROVIDER_PLAN]


def test_a_still_empty_list_raises_refresh_models_and_never_falls_back(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    fake = FakeResponses()
    with session_factory() as db:
        save_key(db, secrets, API_KEY)
    fake.models_shape = "api"
    providers = _providers(fake, session_factory, secrets, StaticCredential(PLAN_TOKEN))
    asyncio.run(discovery.refresh_provider(providers[1], session_factory))  # only the key
    calls: list[str] = []

    async def failing_refresh(provider: ModelProvider) -> None:
        calls.append(provider.name)
        raise RuntimeError("the network is down")

    registry = ProviderRegistry(providers, session_factory, refresh=failing_refresh)
    with pytest.raises(ProviderUnavailableError) as caught:
        asyncio.run(registry.run_with_fallback("analyst", _run_text("hi")))
    assert "Refresh models" in str(caught.value) and "ChatGPT" in str(caught.value)
    assert calls == [PROVIDER_PLAN]
    assert _responses_bearers(fake) == []


# 12. Plan error codes are explained.


@pytest.mark.parametrize(
    ("code", "words"),
    [
        ("subscription_sharing_usage_limit_exceeded", "usage limit"),
        ("subscription_sharing_unsupported_capability", "choose another model"),
        ("subscription_sharing_user_not_eligible", "cannot be used"),
        ("chatpass_v2_scope_not_authorized", "sign in"),
    ],
)
def test_plan_error_sentence(code: str, words: str) -> None:
    sentence = plan_error_sentence(code)
    assert sentence and words in sentence.lower()


def test_unknown_codes_have_no_sentence() -> None:
    assert plan_error_sentence("something_else") is None
    assert plan_error_sentence(None) is None


def test_explain_failure_keeps_the_code_and_adds_advice() -> None:
    line = explain_failure(429, "subscription_sharing_usage_limit_exceeded", "Slow down", plan=True)
    assert line.startswith("HTTP 429")
    # The code is kept; its advice replaces the generic upstream text.
    assert "subscription_sharing_usage_limit_exceeded" in line
    assert "usage limit" in line.lower()
    # Without a known code the upstream text is kept.
    assert "Slow down" in explain_failure(429, "other_code", "Slow down", plan=True)


def test_describe_error_reads_the_code_from_the_body() -> None:
    body = {"error": {"code": "subscription_sharing_unsupported_capability", "message": "No."}}
    response = httpx.Response(400, json=body)
    line = describe_error(response, plan=True)
    assert "subscription_sharing_unsupported_capability" in line and "HTTP 400" in line
    assert describe_error(httpx.Response(403, json={"error": {"message": "x"}}), plan=True).count(
        "Choose another model"
    )


def test_failure_sentence_reads_the_tap_when_agno_dropped_the_code() -> None:
    provider = ChatGptPlanProvider(
        credential=StaticCredential(PLAN_TOKEN), async_inner=FakeResponses().async_transport()
    )
    model = provider.build_agno_model("plan-alpha")
    bound = BoundModel(provider=PROVIDER_PLAN, slug="plan-alpha", source="default", model=model)
    assert bound.failure_sentence() is None
    assert model.copilot_wiring is not None
    model.copilot_wiring.tap.record(429, "subscription_sharing_usage_limit_exceeded")
    sentence = bound.failure_sentence()
    assert sentence and "usage limit" in sentence.lower()


# 13. Identity headers.


def test_openai_identity_headers_from_the_environment_are_stripped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agno.agent import Agent

    monkeypatch.setenv("OPENAI_ORG_ID", "org-fake-test")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "proj-fake-test")
    fake = FakeResponses()
    fake.queue(text("ready"))
    provider = ChatGptPlanProvider(
        credential=StaticCredential(PLAN_TOKEN),
        sync_inner=fake.sync_transport(),
        async_inner=fake.async_transport(),
    )
    agent = Agent(model=provider.build_agno_model("plan-alpha"), telemetry=False, stream=True)
    list(agent.run("hi", stream=True))
    headers = fake.requests[0].headers
    assert "openai-project" not in headers and "openai-organization" not in headers
    assert headers["authorization"] == f"Bearer {PLAN_TOKEN}"


def test_a_project_header_set_by_hand_is_stripped() -> None:
    fake = FakeResponses()
    transport = GuardedTransport(
        StaticCredential(PLAN_TOKEN), PLAN_POLICY, inner=fake.sync_transport()
    )
    with httpx.Client(transport=transport) as client:
        client.post(
            f"{BASE}/responses",
            json={"model": "m", "input": "x", "stream": True},
            headers={"OpenAI-Project": "proj-x", "OpenAI-Organization": "org-x"},
        )
    headers = fake.requests[0].headers
    assert "openai-project" not in headers and "openai-organization" not in headers


# 15. enforce() and the reasoning fields Agno sends for gpt-5 slugs.


def _body(**extra: Any) -> dict[str, Any]:
    return {"model": "gpt-5.5", "input": "hi", "stream": True, **extra}


def test_enforce_keeps_the_encrypted_reasoning_include() -> None:
    sent = enforce(_body(include=["reasoning.encrypted_content"]))
    assert sent["include"] == ["reasoning.encrypted_content"]


def test_enforce_drops_other_includes() -> None:
    sent = enforce(_body(include=["file_search_call.results", "reasoning.encrypted_content"]))
    assert sent["include"] == ["reasoning.encrypted_content"]
    assert "include" not in enforce(_body(include=["message.output_text.logprobs"]))
    with pytest.raises(PlanRequestError):
        enforce(_body(include="reasoning.encrypted_content"))


def test_enforce_keeps_reasoning_items_with_encrypted_content_only() -> None:
    items = [
        {"role": "user", "content": "q"},
        {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "enc"},
        {"type": "reasoning", "id": "rs_2", "summary": []},
        {"type": "reasoning", "id": "rs_3", "summary": [], "encrypted_content": ""},
    ]
    sent = enforce(_body(input=items))
    reasoning = [i for i in sent["input"] if i.get("type") == "reasoning"]
    assert [r["id"] for r in reasoning] == ["rs_1"]
    assert sent["store"] is False and "previous_response_id" not in sent
