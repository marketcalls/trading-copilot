"""The plan's usage limit in the Skill builder, Reflection and Settings (acceptance fix D26).

A Skill builder run routed from chat ended with the upstream sentence
("The ChatGPT user has reached their Subscription Sharing usage limit. Ask
the user ...") as a model_error, and Settings > Models showed "Ready" next
to it. Every runner now maps it as the Analyst runner does: the app's
PLAN_LIMIT sentence, the reset time when known, the key action, and the
provider's limit state set so the badge reads "Limit reached".
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.agents import runner
from app.api.routes import llm_models
from app.services.learning import reflection_runs
from app.services.llm import discovery, selection
from app.services.llm.base import PROVIDER_PLAN
from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from app.services.llm.errors import (
    PLAN_LIMIT_SENTENCE,
    LLMError,
    limit_message,
    plan_failure,
)
from app.services.llm.registry import BoundModel
from app.services.secrets_service import SecretsService
from app.services.skills import builder_runs
from tests.fakes.fake_responses import PLAN_LIMIT_MESSAGE, FakeResponses, StaticCredential

PLAN_TOKEN = "fake-plan-token-runs"


def _bound() -> tuple[ChatGptPlanProvider, BoundModel]:
    provider = ChatGptPlanProvider(
        credential=StaticCredential(PLAN_TOKEN), async_inner=FakeResponses().async_transport()
    )
    model = provider.build_agno_model("plan-alpha")
    return provider, BoundModel(
        provider=PROVIDER_PLAN, slug="plan-alpha", source="default", model=model
    )


def test_builder_and_reflection_share_the_mapping() -> None:
    assert builder_runs._error_for is reflection_runs._error_for


def test_the_bare_limit_text_becomes_the_plan_limit_sentence_and_sets_the_badge() -> None:
    provider, bound = _bound()
    assert provider.usage_limit.active() is None
    payload = reflection_runs._error_for(reflection_runs._RunFailedError(PLAN_LIMIT_MESSAGE), bound)
    assert payload["code"] == "plan_error"
    assert PLAN_LIMIT_SENTENCE in payload["text"]
    assert "Ask the user" not in payload["text"]
    assert payload["action_label"] == "Add an OpenAI API key"
    # Settings > Models now shows "Limit reached", not "Ready".
    assert provider.usage_limit.active() is not None


def test_the_reset_time_known_to_the_provider_is_given() -> None:
    provider, bound = _bound()
    reset = datetime.now(UTC) + timedelta(hours=2)
    provider.usage_limit.hit(reset)
    payload = reflection_runs._error_for(reflection_runs._RunFailedError(PLAN_LIMIT_MESSAGE), bound)
    assert "You can try again after" in payload["text"]
    assert payload["retry_at"] == reset.isoformat()


def test_without_a_bound_model_the_text_is_still_mapped() -> None:
    payload = reflection_runs._error_for(reflection_runs._RunFailedError(PLAN_LIMIT_MESSAGE), None)
    assert payload["code"] == "plan_error" and payload["text"].endswith(PLAN_LIMIT_SENTENCE)


def test_other_failures_keep_their_text() -> None:
    payload = reflection_runs._error_for(RuntimeError("socket closed"), None)
    assert payload == {"code": "model_error", "text": "socket closed"}
    assert plan_failure("socket closed") is None


def test_the_analyst_runner_uses_the_same_mapping() -> None:
    a = runner._error_for(runner._RunFailedError(PLAN_LIMIT_MESSAGE), None)
    b = reflection_runs._error_for(reflection_runs._RunFailedError(PLAN_LIMIT_MESSAGE), None)
    assert a == b


class _LimitedProvider(ChatGptPlanProvider):
    async def available(self) -> bool:
        return True

    async def list_models(self) -> Any:
        raise LLMError(PLAN_LIMIT_MESSAGE)


def test_a_model_list_refresh_on_the_limit_stores_the_app_sentence(
    session_factory: sessionmaker[Session],
) -> None:
    provider = _LimitedProvider(
        credential=StaticCredential(PLAN_TOKEN), async_inner=FakeResponses().async_transport()
    )
    result = asyncio.run(discovery.refresh_provider(provider, session_factory))
    assert result.ok is False
    assert result.message is not None and result.message.startswith(PLAN_LIMIT_SENTENCE)
    assert "Ask the user" not in result.message
    assert provider.usage_limit.active() is not None


@pytest.fixture
def secrets(settings: Any) -> SecretsService:
    from app.core.crypto import DerivedKeys

    keys = DerivedKeys.from_master(settings.encryption_key_bytes, settings.salt_bytes)
    return SecretsService(keys.secret_box)


def test_settings_never_shows_ready_next_to_a_stored_limit_error(
    db: Session, secrets: SecretsService
) -> None:
    selection.set_refresh_status(
        db,
        PROVIDER_PLAN,
        selection.RefreshStatus(at=datetime.now(UTC), ok=False, message=PLAN_LIMIT_MESSAGE),
    )
    db.commit()
    context = llm_models._panel_context(db, secrets, {PROVIDER_PLAN: True})
    (plan,) = [p for p in context["providers"] if p["name"] == PROVIDER_PLAN]
    assert plan["limit_error"] is True
    assert plan["status_message"].startswith(PLAN_LIMIT_SENTENCE)
    assert limit_message(PLAN_LIMIT_MESSAGE) == PLAN_LIMIT_SENTENCE
    assert limit_message("socket closed") is None
    # The template reads limit_error before it would print "Ready".
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    template = (root / "app/templates/settings/_models.html").read_text(encoding="utf-8")
    assert template.index("p.limit_error") < template.index(">Ready<")


def test_an_old_stored_limit_error_does_not_hold_the_badge() -> None:
    """Review of D26: the stored refresh status stays until the next refresh.

    "Limit reached" from it holds only as long as a limit without a reset
    time does (UNKNOWN_RESET_HOLD), so the badge reads "Ready" again later.
    """
    from app.services.llm.usage_limit import UNKNOWN_RESET_HOLD

    now = datetime.now(UTC)
    recent = selection.RefreshStatus(
        at=now - timedelta(minutes=5), ok=False, message=PLAN_LIMIT_MESSAGE
    )
    old = selection.RefreshStatus(
        at=now - UNKNOWN_RESET_HOLD - timedelta(minutes=1), ok=False, message=PLAN_LIMIT_MESSAGE
    )
    naive = selection.RefreshStatus(
        at=(now - timedelta(minutes=5)).replace(tzinfo=None), ok=False, message=PLAN_LIMIT_MESSAGE
    )
    other = selection.RefreshStatus(at=now, ok=False, message="socket closed")
    assert llm_models._limit_error(recent, now) is True
    assert llm_models._limit_error(naive, now) is True
    assert llm_models._limit_error(old, now) is False
    assert llm_models._limit_error(other, now) is False
    assert llm_models._limit_error(None, now) is False
