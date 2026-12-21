"""What the ChatGPT plan and the OpenAI API key providers have in common.

Both are the Responses API behind a guarded transport; they differ only in
the credential, the transport policy (plan rules or none) and the shape of
the model list. Each concrete provider is a thin subclass.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any, Final

import httpx

from app.services.llm import endpoints, probe
from app.services.llm.agno_model import GuardedResponses, Wiring, build_guarded_model
from app.services.llm.base import PROVIDER_LABELS, ListedModel, ProbeOutcome, TestOutcome
from app.services.llm.errors import CredentialUnavailableError, ModelListError, ProviderAuthError
from app.services.llm.transport import (
    CODE_UNAVAILABLE,
    AsyncGuardedTransport,
    Credential,
    ResponseTap,
    TransportPolicy,
    describe_error,
)
from app.services.llm.usage_limit import UsageLimitState

logger = logging.getLogger(__name__)

LIST_TIMEOUT_SECONDS: Final = 15.0
MAX_LIST_BYTES: Final = 1_048_576

Parser = Callable[[Any], list[ListedModel]]


class ResponsesProvider:
    """A ModelProvider over the Responses API. Subclasses pass their parts in."""

    def __init__(
        self,
        *,
        name: str,
        credential: Credential,
        policy: TransportPolicy,
        parser: Parser,
        sync_inner: httpx.BaseTransport | None = None,
        async_inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._name = name
        self._credential = credential
        self._policy = policy
        self._parser = parser
        # Inner transports are injectable so tests can serve the network side
        # in memory; production leaves them None (real httpx transports).
        self._sync_inner = sync_inner
        self._async_inner = async_inner
        # The plan's usage limit, as the last requests of any agent saw it
        # (shown on Settings > Models); shared by every tap made here.
        self._usage_limit = UsageLimitState()

    @property
    def usage_limit(self) -> UsageLimitState:
        return self._usage_limit

    @property
    def name(self) -> str:
        return self._name

    @property
    def label(self) -> str:
        return PROVIDER_LABELS.get(self._name, self._name)

    @property
    def credential(self) -> Credential:
        return self._credential

    @property
    def policy(self) -> TransportPolicy:
        return self._policy

    async def available(self) -> bool:
        """True when a credential is set up.

        A credential source with ``apresent()`` (the plan) answers without
        renewing anything, so an issuer outage does not make the provider look
        absent. A credential that exists but is unusable right now still
        counts as available: its requests get a 503, never a silent fallback.
        """
        present = getattr(self._credential, "apresent", None)
        try:
            if present is not None:
                return bool(await present())
            token = await self._credential.aget()
        except CredentialUnavailableError:
            return True
        except Exception as exc:
            logger.warning("%s: availability check failed (%s)", self.label, type(exc).__name__)
            return False
        return bool(token)

    def new_tap(self) -> ResponseTap:
        return ResponseTap(auth_statuses=self._policy.auth_statuses, usage_limit=self._usage_limit)

    def guarded_client(self, tap: ResponseTap | None = None) -> httpx.AsyncClient:
        transport = AsyncGuardedTransport(
            self._credential,
            self._policy,
            tap=tap if tap is not None else self.new_tap(),
            inner=self._async_inner,
        )
        return httpx.AsyncClient(
            transport=transport, timeout=LIST_TIMEOUT_SECONDS, follow_redirects=False
        )

    async def list_models(self) -> list[ListedModel]:
        try:
            async with (
                self.guarded_client() as client,
                client.stream(
                    "GET", endpoints.models_url(), headers={"Accept": "application/json"}
                ) as response,
            ):
                if response.status_code != 200:
                    await response.aread()
                    detail = describe_error(response, plan=self._policy.plan_errors)
                    if response.headers.get("x-copilot-refused") == CODE_UNAVAILABLE:
                        raise ModelListError(f"{self.label} is unavailable right now ({detail}).")
                    if response.status_code in self._policy.auth_statuses:
                        raise ProviderAuthError(f"{self.label} refused the model list ({detail}).")
                    raise ModelListError(f"{self.label} model list failed ({detail}).")
                content = await _read_capped(response)
        except httpx.HTTPError as exc:
            logger.warning("%s: model list request failed (%s)", self.label, type(exc).__name__)
            raise ModelListError(f"{self.label} could not be reached for the model list.") from None
        try:
            body = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ModelListError(f"{self.label} answered the model list with bad JSON.") from None
        return self._parser(body)

    def build_agno_model(self, slug: str, role: str | None = None) -> GuardedResponses:
        wiring = Wiring(
            credential=self._credential,
            policy=self._policy,
            tap=self.new_tap(),
            sync_inner=self._sync_inner,
            async_inner=self._async_inner,
        )
        return build_guarded_model(
            slug=slug, provider=self._name, label=self.label, wiring=wiring, role=role
        )

    async def test_model(self, slug: str) -> TestOutcome:
        return await probe.run_text_test(self, slug)

    async def probe_image(
        self, slug: str, challenge: probe.Challenge | None = None
    ) -> ProbeOutcome:
        return await probe.run_image_probe(self, slug, challenge)

    async def probe_tools(self, slug: str) -> probe.ToolProbeOutcome:
        """Whether ``slug`` makes a function call when one is forced."""
        return await probe.run_tool_probe(self, slug)


async def _read_capped(response: httpx.Response) -> bytes:
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_LIST_BYTES:
        raise ModelListError("The model list answer is too large.")
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > MAX_LIST_BYTES:
            raise ModelListError("The model list answer is too large.")
        chunks.append(chunk)
    return b"".join(chunks)
