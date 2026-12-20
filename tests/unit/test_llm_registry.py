"""Provider selection and fallback, model use records, the sync bridge."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.services.llm import bridge, discovery, usage
from app.services.llm.base import PROVIDER_KEY, PROVIDER_PLAN, ModelProvider
from app.services.llm.chatgpt_plan import ChatGptPlanProvider, PlanCredential
from app.services.llm.errors import ProviderUnavailableError
from app.services.llm.openai_key import OpenAIKeyProvider, save_key
from app.services.llm.registry import BoundModel, ProviderRegistry, is_auth_error
from app.services.llm.transport import ResponseTap
from app.services.secrets_service import SecretsService
from tests.fakes.fake_responses import FakeResponses, StaticCredential, text

PLAN_TOKEN = "fake-plan-token-registry"
API_KEY = "fake-api-key-registry-000000"  # made up for tests


@pytest.fixture
def secrets(settings: Any) -> SecretsService:
    from app.core.crypto import DerivedKeys

    keys = DerivedKeys.from_master(settings.encryption_key_bytes, settings.salt_bytes)
    return SecretsService(keys.secret_box)


def _providers(
    fake: FakeResponses,
    session_factory: sessionmaker[Session],
    secrets: SecretsService,
    plan_token: str | None,
) -> list[ModelProvider]:
    return [
        ChatGptPlanProvider(
            credential=StaticCredential(plan_token), async_inner=fake.async_transport()
        ),
        OpenAIKeyProvider(session_factory, secrets, async_inner=fake.async_transport()),
    ]


def _seed_both(
    fake: FakeResponses, session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    with session_factory() as db:
        save_key(db, secrets, API_KEY)
    for provider in _providers(fake, session_factory, secrets, PLAN_TOKEN):
        fake.models_shape = "plan" if provider.name == PROVIDER_PLAN else "api"
        result = asyncio.run(discovery.refresh_provider(provider, session_factory))
        assert result.ok, result


def test_plan_first_when_signed_in(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    fake = FakeResponses()
    _seed_both(fake, session_factory, secrets)
    registry = ProviderRegistry(
        _providers(fake, session_factory, secrets, PLAN_TOKEN), session_factory
    )
    bound = asyncio.run(registry.model_for("analyst"))
    assert bound.provider == PROVIDER_PLAN and bound.slug.startswith("plan-")
    assert asyncio.run(registry.active()).name == PROVIDER_PLAN  # type: ignore[union-attr]


def test_api_key_when_the_plan_is_not_signed_in(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    fake = FakeResponses()
    _seed_both(fake, session_factory, secrets)
    registry = ProviderRegistry(_providers(fake, session_factory, secrets, None), session_factory)
    bound = asyncio.run(registry.model_for("analyst"))
    assert bound.provider == PROVIDER_KEY and bound.slug == "gpt-api-two"


def test_no_provider_raises(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    registry = ProviderRegistry(
        _providers(FakeResponses(), session_factory, secrets, None), session_factory
    )
    with pytest.raises(ProviderUnavailableError):
        asyncio.run(registry.model_for())


def _run_text(prompt: str) -> Any:
    from agno.agent import Agent

    async def run(bound: BoundModel) -> tuple[str, str]:
        agent = Agent(model=bound.model, stream=True, telemetry=False, store_media=False)
        parts = [
            e.content async for e in agent.arun(prompt, stream=True) if e.event == "RunContent"
        ]
        return bound.provider, "".join(p for p in parts if isinstance(p, str))

    return run


def test_falls_back_to_the_api_key_on_a_plan_auth_error(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    fake = FakeResponses()
    _seed_both(fake, session_factory, secrets)
    fake.tokens = {API_KEY}  # the plan token is now refused with 401
    fake.queue(text("from the key"))
    registry = ProviderRegistry(
        _providers(fake, session_factory, secrets, PLAN_TOKEN), session_factory
    )
    provider, content = asyncio.run(registry.run_with_fallback("analyst", _run_text("hi")))
    assert provider == PROVIDER_KEY and content == "from the key"
    bearers = [r.bearer for r in fake.requests if r.path.endswith("/responses")]
    assert bearers == [PLAN_TOKEN, API_KEY]


def test_no_fallback_on_other_plan_errors(
    session_factory: sessionmaker[Session], secrets: SecretsService
) -> None:
    from tests.fakes.fake_responses import error

    fake = FakeResponses()
    _seed_both(fake, session_factory, secrets)
    fake.queue(error(400, "bad_request"))
    registry = ProviderRegistry(
        _providers(fake, session_factory, secrets, PLAN_TOKEN), session_factory
    )
    provider, content = asyncio.run(registry.run_with_fallback("analyst", _run_text("hi")))
    assert provider == PROVIDER_PLAN and content == ""
    bearers = [r.bearer for r in fake.requests if r.path.endswith("/responses")]
    assert bearers == [PLAN_TOKEN]


def test_is_auth_error() -> None:
    class StatusError(Exception):
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

    assert is_auth_error(StatusError(401)) and is_auth_error(StatusError(403))
    assert not is_auth_error(StatusError(500)) and not is_auth_error(ValueError())


def test_tap_survives_deep_copy() -> None:
    import copy

    tap = ResponseTap()
    assert copy.deepcopy(tap) is tap


# Model use records.


def test_record_model_use_with_metrics_object(db: Session) -> None:
    class Metrics:
        input_tokens = 100
        output_tokens = 20
        total_tokens = 120
        reasoning_tokens = None

    row = usage.record_model_use(db, "analysis", 42, PROVIDER_PLAN, "plan-alpha", Metrics())
    assert (row.input_tokens, row.output_tokens, row.total_tokens, row.reasoning_tokens) == (
        100,
        20,
        120,
        None,
    )
    usage.record_model_use(db, "analysis", "42", PROVIDER_KEY, "gpt-api-two", {"input_tokens": 5})
    uses = usage.uses_for(db, "analysis", 42)
    assert [(u.provider, u.slug) for u in uses] == [
        (PROVIDER_PLAN, "plan-alpha"),
        (PROVIDER_KEY, "gpt-api-two"),
    ]
    assert uses[1].output_tokens is None


@pytest.mark.parametrize(
    ("kind", "output_id", "provider", "slug"),
    [
        ("", "1", PROVIDER_PLAN, "m"),
        ("x" * 33, "1", PROVIDER_PLAN, "m"),
        ("analysis", "", PROVIDER_PLAN, "m"),
        ("analysis", "1", "litellm", "m"),
        ("analysis", "1", PROVIDER_PLAN, "bad slug"),
    ],
)
def test_record_model_use_validates(
    db: Session, kind: str, output_id: str, provider: str, slug: str
) -> None:
    with pytest.raises(ValueError):
        usage.record_model_use(db, kind, output_id, provider, slug)


def test_bad_token_counts_are_stored_as_null(db: Session) -> None:
    row = usage.record_model_use(
        db, "skill", 1, PROVIDER_PLAN, "m", {"input_tokens": -1, "output_tokens": True}
    )
    assert row.input_tokens is None and row.output_tokens is None


# Bridge.


def test_bridge_without_a_loop_uses_a_private_one() -> None:
    async def value() -> str:
        return "ok"

    assert bridge.run_sync(value) == "ok"


def test_bridge_refuses_the_loop_thread() -> None:
    async def value() -> str:
        return "ok"

    async def inside() -> None:
        with pytest.raises(RuntimeError, match="event loop thread"):
            bridge.run_sync(value)

    asyncio.run(inside())


def test_bridge_runs_on_the_registered_app_loop() -> None:
    seen: list[int] = []

    async def where() -> int:
        seen.append(threading.get_ident())
        return 1

    async def main() -> int:
        loop_thread = threading.get_ident()
        bridge.set_main_loop(asyncio.get_running_loop())
        try:
            result = await asyncio.to_thread(bridge.run_sync, where)
        finally:
            bridge.set_main_loop(None)
        assert seen == [loop_thread]
        return result

    assert asyncio.run(main()) == 1


def test_plan_credential_is_none_without_a_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.llm import chatgpt_plan

    async def none() -> None:
        return None

    monkeypatch.setattr(chatgpt_plan, "plan_access_token", none)
    credential = PlanCredential()
    assert credential.get() is None
    assert asyncio.run(credential.aget()) is None
