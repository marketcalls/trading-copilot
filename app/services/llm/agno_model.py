"""Agno's OpenAIResponses wired to the guarded transports.

Agno caches one OpenAI client per model and reads its API key once
(docs/phase0-research.md b4), so there is no per-request key hook. Instead the
SDK gets a placeholder key and an httpx client whose transport injects the real
bearer on every request (app/services/llm/transport.py). Both the sync and the
async client are built here, because ``Agent.run`` uses the sync one and
``Agent.arun`` the async one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

import httpx
from agno.models.openai.responses import OpenAIResponses
from openai import AsyncOpenAI, OpenAI

from app.services.llm import endpoints
from app.services.llm.errors import PlanRequestError
from app.services.llm.transport import (
    AsyncGuardedTransport,
    Credential,
    GuardedTransport,
    ResponseTap,
    TransportPolicy,
)

# Sent by the SDK and always replaced by the transport. Not a credential.
PLACEHOLDER_KEY: Final = "copilot-placeholder"
# Reasoning models can pause between stream events for a long time.
CLIENT_TIMEOUT: Final = httpx.Timeout(connect=15.0, read=300.0, write=60.0, pool=15.0)
# 5xx and connection errors get one retry; 4xx are never retried by the SDK.
MAX_RETRIES: Final = 1


@dataclass
class Wiring:
    """Everything a model needs to build its clients.

    Shared by reference when Agno deep-copies a model: a copy must use the same
    credential source and report into the same tap.
    """

    credential: Credential
    policy: TransportPolicy
    tap: ResponseTap
    sync_inner: httpx.BaseTransport | None = None
    async_inner: httpx.AsyncBaseTransport | None = None

    def __deepcopy__(self, memo: dict[int, Any]) -> Wiring:
        return self


@dataclass
class GuardedResponses(OpenAIResponses):
    """OpenAIResponses whose every request goes through a guarded transport."""

    copilot_wiring: Wiring | None = None
    copilot_role: str | None = None

    def _wiring(self) -> Wiring:
        if self.copilot_wiring is None:
            raise RuntimeError("GuardedResponses was built without wiring")
        return self.copilot_wiring

    def get_client(self) -> OpenAI:
        if self.client and not self.client.is_closed():
            return self.client
        wiring = self._wiring()
        transport = GuardedTransport(
            wiring.credential, wiring.policy, tap=wiring.tap, inner=wiring.sync_inner
        )
        self.client = OpenAI(
            api_key=PLACEHOLDER_KEY,
            base_url=endpoints.api_base(),
            max_retries=MAX_RETRIES,
            http_client=httpx.Client(
                transport=transport, timeout=CLIENT_TIMEOUT, follow_redirects=False
            ),
        )
        return self.client

    def get_async_client(self) -> AsyncOpenAI:
        if self.async_client and not self.async_client.is_closed():
            return self.async_client
        wiring = self._wiring()
        transport = AsyncGuardedTransport(
            wiring.credential, wiring.policy, tap=wiring.tap, inner=wiring.async_inner
        )
        self.async_client = AsyncOpenAI(
            api_key=PLACEHOLDER_KEY,
            base_url=endpoints.api_base(),
            max_retries=MAX_RETRIES,
            http_client=httpx.AsyncClient(
                transport=transport, timeout=CLIENT_TIMEOUT, follow_redirects=False
            ),
        )
        return self.async_client

    # A streaming-only backend (the ChatGPT plan) refuses the non-streamed
    # paths here, before a request is even built; the transport refuses them
    # again as a second layer.

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        self._refuse_unstreamed()
        return super().invoke(*args, **kwargs)

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        self._refuse_unstreamed()
        return await super().ainvoke(*args, **kwargs)

    def _refuse_unstreamed(self) -> None:
        policy = self._wiring().policy
        if policy.streaming_only:
            raise PlanRequestError(policy.stream_only_message)


def build_guarded_model(
    *,
    slug: str,
    provider: str,
    label: str,
    wiring: Wiring,
    role: str | None,
) -> GuardedResponses:
    """A GuardedResponses for ``slug``. No network work, no credential read."""
    return GuardedResponses(
        id=slug,
        name=label,
        provider=provider,
        # Stateless on purpose: nothing is kept on OpenAI's side, and Agno then
        # sends prior turns in full instead of chaining previous_response_id.
        store=False,
        temperature=None,
        top_p=None,
        copilot_wiring=wiring,
        copilot_role=role,
    )
